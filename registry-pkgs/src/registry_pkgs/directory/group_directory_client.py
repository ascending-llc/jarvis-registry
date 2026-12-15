"""IdP group directory clients for resolving user groups and syncing membership into MongoDB."""

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

import httpx2

from registry_pkgs.core.egress import internal_httpx2_client
from registry_pkgs.google.cloud_identity_client import CloudIdentityGroupsClient

logger = logging.getLogger(__name__)

_GOOGLE_GROUP_DETAIL_CONCURRENCY = 10


@dataclass(frozen=True)
class DirectoryGroup:
    id: str
    email: str | None = None


class DirectoryUserNotFoundError(Exception):
    """Raised when the IdP directory confirms the user does not exist."""


class DirectoryLookupError(Exception):
    """Raised on any transient or configuration error querying the IdP directory."""


class IdPGroupDirectoryClient(ABC):
    @abstractmethod
    async def get_user_groups(self, member_id: str) -> list[DirectoryGroup]:
        """Return transitive groups the user is a member of."""

    @abstractmethod
    async def get_group_members(self, group_oid: str) -> list[str]:
        """Return OIDs of all transitive members of the given group."""

    @abstractmethod
    async def get_group_details_batch(self, group_ids: list[str]) -> list[dict]:
        """Return name/email/description dicts for the given group GUIDs."""


class GoogleGroupDirectoryClient(IdPGroupDirectoryClient):
    """Wraps the shared CloudIdentityGroupsClient. Group identity is the Cloud Identity
    resource name (``groups/{id}``) throughout — stable, and directly usable by every endpoint.
    """

    def __init__(self, client: CloudIdentityGroupsClient) -> None:
        self._client = client

    async def get_user_groups(self, member_id: str) -> list[DirectoryGroup]:
        # member_id is the Workspace member email for a Google-authenticated user.
        try:
            groups = await self._client.list_transitive_groups_for_member(member_id)
        except httpx2.HTTPStatusError as e:
            # Unverified against a real deleted Workspace member: Cloud Identity may instead return an
            # empty list (handled as "no groups") or a 403/400 (surfaced as DirectoryLookupError).
            if e.response is not None and e.response.status_code == 404:
                raise DirectoryUserNotFoundError(f"Cloud Identity member not found: {member_id}") from e
            raise DirectoryLookupError(f"Cloud Identity lookup failed for {member_id}: {e}") from e
        except Exception as e:
            raise DirectoryLookupError(f"Cloud Identity lookup failed for {member_id}: {e}") from e
        return [DirectoryGroup(id=g.resource_name, email=g.email) for g in groups]

    async def get_group_members(self, group_oid: str) -> list[str]:
        # group_oid is a "groups/{id}" resource name.
        return await self._client.list_transitive_members_of_group(group_oid)

    async def get_group_details_batch(self, group_ids: list[str]) -> list[dict]:
        semaphore = asyncio.Semaphore(_GOOGLE_GROUP_DETAIL_CONCURRENCY)

        async def _one(resource_name: str) -> dict | None:
            async with semaphore:
                try:
                    data = await self._client.get_group(resource_name)
                except Exception:
                    logger.warning("Cloud Identity groups.get failed for %s; skipping.", resource_name, exc_info=True)
                    return None
            return {
                "id": data.get("name"),
                "name": data.get("displayName"),
                "email": (data.get("groupKey") or {}).get("id"),
                "description": data.get("description"),
            }

        results = await asyncio.gather(*(_one(gid) for gid in group_ids))
        return [r for r in results if r is not None]


class EntraIdGroupDirectoryClient(IdPGroupDirectoryClient):
    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        graph_url: str = "https://graph.microsoft.com",
    ) -> None:
        self._tenant_id = tenant_id
        self._client_id = client_id
        self._client_secret = client_secret
        self._graph_url = graph_url.rstrip("/")
        self._access_token: str | None = None
        self._token_expiry: float = 0.0
        self._token_lock = asyncio.Lock()
        self._http: httpx2.AsyncClient | None = None

    def _client(self) -> httpx2.AsyncClient:
        if self._http is None:
            self._http = internal_httpx2_client(timeout=30.0)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _get_token(self) -> str:
        if self._access_token and time.monotonic() < self._token_expiry - 60:
            return self._access_token
        async with self._token_lock:
            if self._access_token and time.monotonic() < self._token_expiry - 60:
                return self._access_token
            url = f"https://login.microsoftonline.com/{self._tenant_id}/oauth2/v2.0/token"
            resp = await self._client().post(
                url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "scope": "https://graph.microsoft.com/.default",
                },
            )
            if resp.status_code != 200:
                raise ValueError(f"Failed to acquire Graph API token: {resp.status_code} {resp.text}")
            data = resp.json()
            self._access_token = data["access_token"]
            self._token_expiry = time.monotonic() + data.get("expires_in", 3600)
            return self._access_token

    async def get_user_groups(self, member_id: str) -> list[DirectoryGroup]:
        try:
            token = await self._get_token()
            headers = {"Authorization": f"Bearer {token}"}
            resp = await self._client().post(
                f"{self._graph_url}/v1.0/users/{member_id}/getMemberGroups",
                json={"securityEnabledOnly": False},
                headers=headers,
            )
        except Exception as e:
            raise DirectoryLookupError(f"Entra Graph lookup failed for {member_id}: {e}") from e

        if resp.status_code == 404:
            logger.warning("Graph API: user %s not found.", member_id)
            raise DirectoryUserNotFoundError(f"Entra user not found: {member_id}")

        if resp.status_code == 401:
            self._access_token = None
            self._token_expiry = 0.0

        try:
            resp.raise_for_status()
            group_ids = resp.json().get("value") or []
        except Exception as e:
            raise DirectoryLookupError(f"Entra Graph lookup failed for {member_id}: {e}") from e

        return [DirectoryGroup(id=gid, email=None) for gid in group_ids]

    async def get_group_members(self, group_oid: str) -> list[str]:
        token = await self._get_token()
        headers = {"Authorization": f"Bearer {token}"}
        url: str | None = f"{self._graph_url}/v1.0/groups/{group_oid}/transitiveMembers?$select=id&$top=999"
        members: list[str] = []

        while url:
            resp = await self._client().get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            for item in data.get("value", []):
                if item.get("@odata.type") == "#microsoft.graph.user":
                    members.append(item["id"])
            url = data.get("@odata.nextLink")

        return members

    async def get_group_details_batch(self, group_ids: list[str]) -> list[dict]:
        token = await self._get_token()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        results: list[dict] = []
        chunk_size = 20

        for i in range(0, len(group_ids), chunk_size):
            chunk = group_ids[i : i + chunk_size]
            requests_payload = [
                {
                    "id": gid,
                    "method": "GET",
                    "url": f"/groups/{gid}?$select=id,displayName,mail,description",
                }
                for gid in chunk
            ]
            resp = await self._client().post(
                f"{self._graph_url}/v1.0/$batch",
                json={"requests": requests_payload},
                headers=headers,
            )
            resp.raise_for_status()
            throttled: list[dict] = []
            retry_delay = 1

            for sub in resp.json().get("responses", []):
                status = sub.get("status")
                if status == 429:
                    retry_delay = int((sub.get("headers") or {}).get("Retry-After", 1))
                    throttled.append(
                        {
                            "id": sub.get("id"),
                            "method": "GET",
                            "url": f"/groups/{sub.get('id')}?$select=id,displayName,mail,description",
                        }
                    )
                elif status == 200:
                    body = sub.get("body") or {}
                    results.append(
                        {
                            "id": body.get("id"),
                            "name": body.get("displayName"),
                            "email": body.get("mail"),
                            "description": body.get("description"),
                        }
                    )
                else:
                    logger.warning(
                        "Graph batch group details request failed: id=%s status=%s",
                        sub.get("id"),
                        status,
                    )

            if throttled:
                await asyncio.sleep(retry_delay)
                retry_resp = await self._client().post(
                    f"{self._graph_url}/v1.0/$batch",
                    json={"requests": throttled},
                    headers=headers,
                )
                retry_resp.raise_for_status()
                for sub in retry_resp.json().get("responses", []):
                    status = sub.get("status")
                    if status == 200:
                        body = sub.get("body") or {}
                        results.append(
                            {
                                "id": body.get("id"),
                                "name": body.get("displayName"),
                                "email": body.get("mail"),
                                "description": body.get("description"),
                            }
                        )
                    else:
                        logger.warning(
                            "Graph batch group details retry failed: id=%s status=%s",
                            sub.get("id"),
                            status,
                        )

        return results
