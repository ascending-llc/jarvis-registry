"""Unit tests for IdPGroupDirectoryClient implementations."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest

from registry_pkgs.directory.group_directory_client import (
    DirectoryGroup,
    DirectoryLookupError,
    DirectoryUserNotFoundError,
    EntraIdGroupDirectoryClient,
    GoogleGroupDirectoryClient,
)
from registry_pkgs.google.cloud_identity_client import GoogleWorkspaceGroupInfo

pytestmark = pytest.mark.asyncio

# ---------------------------------------------------------------------------
# GoogleGroupDirectoryClient
# ---------------------------------------------------------------------------


def _make_google_client() -> tuple[GoogleGroupDirectoryClient, AsyncMock]:
    cig = AsyncMock()
    return GoogleGroupDirectoryClient(cig), cig


async def test_google_get_user_groups_returns_resource_names_and_emails():
    client, cig = _make_google_client()
    cig.list_transitive_groups_for_member.return_value = [
        GoogleWorkspaceGroupInfo(email="a@corp.com", display_name="A", resource_name="groups/1"),
        GoogleWorkspaceGroupInfo(email="b@corp.com", display_name="B", resource_name="groups/2"),
    ]

    result = await client.get_user_groups("member@corp.com")

    assert result == [
        DirectoryGroup(id="groups/1", email="a@corp.com"),
        DirectoryGroup(id="groups/2", email="b@corp.com"),
    ]
    cig.list_transitive_groups_for_member.assert_awaited_once_with("member@corp.com")


async def test_google_get_user_groups_raises_not_found_on_404():
    client, cig = _make_google_client()
    request = httpx2.Request(
        "GET", "https://cloudidentity.googleapis.com/v1/groups/-/memberships:searchTransitiveGroups"
    )
    response = httpx2.Response(404, request=request)
    cig.list_transitive_groups_for_member.side_effect = httpx2.HTTPStatusError(
        "not found", request=request, response=response
    )

    with pytest.raises(DirectoryUserNotFoundError):
        await client.get_user_groups("deleted@corp.com")


async def test_google_get_user_groups_wraps_non_404_http_status_as_lookup_error():
    client, cig = _make_google_client()
    request = httpx2.Request(
        "GET", "https://cloudidentity.googleapis.com/v1/groups/-/memberships:searchTransitiveGroups"
    )
    response = httpx2.Response(503, request=request)
    cig.list_transitive_groups_for_member.side_effect = httpx2.HTTPStatusError(
        "service unavailable", request=request, response=response
    )

    with pytest.raises(DirectoryLookupError):
        await client.get_user_groups("member@corp.com")


async def test_google_get_user_groups_wraps_token_or_transport_error_as_lookup_error():
    client, cig = _make_google_client()
    cig.list_transitive_groups_for_member.side_effect = ValueError("google_service_account_key_json is not configured")

    with pytest.raises(DirectoryLookupError):
        await client.get_user_groups("member@corp.com")


async def test_google_get_group_members_delegates_to_transitive_members():
    client, cig = _make_google_client()
    cig.list_transitive_members_of_group.return_value = ["u1@corp.com", "u2@corp.com"]

    result = await client.get_group_members("groups/42")

    assert result == ["u1@corp.com", "u2@corp.com"]
    cig.list_transitive_members_of_group.assert_awaited_once_with("groups/42")


async def test_google_get_group_details_batch_maps_fields():
    client, cig = _make_google_client()
    cig.get_group.side_effect = [
        {"name": "groups/1", "displayName": "Eng", "groupKey": {"id": "eng@corp.com"}, "description": "desc"},
        {"name": "groups/2", "displayName": "Ops", "groupKey": {"id": "ops@corp.com"}, "description": None},
    ]

    result = await client.get_group_details_batch(["groups/1", "groups/2"])

    assert {"id": "groups/1", "name": "Eng", "email": "eng@corp.com", "description": "desc"} in result
    assert {"id": "groups/2", "name": "Ops", "email": "ops@corp.com", "description": None} in result
    assert len(result) == 2


async def test_google_get_group_details_batch_skips_failed_lookups():
    """A single groups.get failure is skipped, not fatal for the whole batch."""
    client, cig = _make_google_client()
    cig.get_group.side_effect = [
        {"name": "groups/1", "displayName": "Eng", "groupKey": {"id": "eng@corp.com"}, "description": None},
        RuntimeError("boom"),
    ]

    result = await client.get_group_details_batch(["groups/1", "groups/2"])

    assert result == [{"id": "groups/1", "name": "Eng", "email": "eng@corp.com", "description": None}]


# ---------------------------------------------------------------------------
# EntraIdGroupDirectoryClient
# ---------------------------------------------------------------------------


def _make_entra_client() -> EntraIdGroupDirectoryClient:
    return EntraIdGroupDirectoryClient(
        tenant_id="tenant-id",
        client_id="client-id",
        client_secret="client-secret",
        graph_url="https://graph.microsoft.com",
    )


def _make_entra_client_with_token() -> EntraIdGroupDirectoryClient:
    """Return a client with a pre-seeded valid token (skips token acquisition)."""
    client = _make_entra_client()
    client._access_token = "pre-seeded-tok"
    client._token_expiry = time.monotonic() + 3600
    return client


def _mock_http(*, post=None, get=None) -> AsyncMock:
    """Return a mock httpx.AsyncClient with pre-configured methods."""
    mock_http = AsyncMock()
    if post is not None:
        mock_http.post = post
    if get is not None:
        mock_http.get = get
    return mock_http


def _json_resp(status: int, payload: dict) -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload
    r.raise_for_status = MagicMock()
    r.text = ""
    return r


async def test_entra_token_is_cached():
    """A valid cached token must not trigger a second /token POST."""
    client = _make_entra_client()
    token_resp = _json_resp(200, {"access_token": "tok", "expires_in": 3600})
    member_resp = _json_resp(200, {"value": ["g1"]})
    client._http = _mock_http(post=AsyncMock(side_effect=[token_resp, member_resp, member_resp]))

    await client.get_user_groups("oid-1")
    await client.get_user_groups("oid-1")

    assert client._http.post.call_count == 3
    first_call_url = client._http.post.call_args_list[0].args[0]
    assert "oauth2" in first_call_url


async def test_entra_token_refreshed_when_expired():
    """An expired token must trigger a fresh /token POST."""
    client = _make_entra_client()
    client._access_token = "old-tok"
    client._token_expiry = time.monotonic() - 10  # expired

    fresh_token_resp = _json_resp(200, {"access_token": "new-tok", "expires_in": 3600})
    member_resp = _json_resp(200, {"value": []})
    client._http = _mock_http(post=AsyncMock(side_effect=[fresh_token_resp, member_resp]))

    await client.get_user_groups("oid-1")

    assert client._access_token == "new-tok"


async def test_entra_token_acquisition_failure_raises_lookup_error():
    client = _make_entra_client()
    fail_resp = MagicMock()
    fail_resp.status_code = 401
    fail_resp.text = "unauthorized"
    client._http = _mock_http(post=AsyncMock(return_value=fail_resp))

    with pytest.raises(DirectoryLookupError, match="Failed to acquire Graph API token"):
        await client.get_user_groups("oid-1")


async def test_entra_get_user_groups_happy_path():
    client = _make_entra_client_with_token()
    resp = _json_resp(200, {"value": ["g1", "g2"]})
    client._http = _mock_http(post=AsyncMock(return_value=resp))

    result = await client.get_user_groups("oid-user")

    assert result == [DirectoryGroup(id="g1", email=None), DirectoryGroup(id="g2", email=None)]


async def test_entra_get_user_groups_raises_not_found_on_404():
    client = _make_entra_client_with_token()
    resp = MagicMock()
    resp.status_code = 404
    client._http = _mock_http(post=AsyncMock(return_value=resp))

    with pytest.raises(DirectoryUserNotFoundError):
        await client.get_user_groups("ghost-oid")


async def test_entra_get_user_groups_raises_lookup_error_on_429_or_500():
    client = _make_entra_client_with_token()
    request = httpx2.Request("POST", "https://graph.microsoft.com/v1.0/users/oid-user/getMemberGroups")
    resp = httpx2.Response(429, request=request)
    client._http = _mock_http(post=AsyncMock(return_value=resp))

    with pytest.raises(DirectoryLookupError):
        await client.get_user_groups("oid-user")


async def test_entra_get_user_groups_raises_lookup_error_on_transport_error():
    client = _make_entra_client_with_token()
    client._http = _mock_http(post=AsyncMock(side_effect=httpx2.ConnectError("timeout")))

    with pytest.raises(DirectoryLookupError):
        await client.get_user_groups("oid-user")


async def test_entra_get_group_members_happy_path_with_pagination():
    client = _make_entra_client_with_token()

    page1 = _json_resp(
        200,
        {
            "value": [
                {"@odata.type": "#microsoft.graph.user", "id": "u1"},
                {"@odata.type": "#microsoft.graph.group", "id": "nested"},  # filtered out
            ],
            "@odata.nextLink": "https://graph.microsoft.com/v1.0/groups/gid/transitiveMembers?$skiptoken=abc",
        },
    )
    page2 = _json_resp(200, {"value": [{"@odata.type": "#microsoft.graph.user", "id": "u2"}]})
    client._http = _mock_http(get=AsyncMock(side_effect=[page1, page2]))

    result = await client.get_group_members("gid")

    assert result == ["u1", "u2"]


async def test_entra_get_group_details_batch_splits_into_chunks_of_20():
    client = _make_entra_client_with_token()
    group_ids = [f"g{i}" for i in range(25)]

    def _batch_resp(ids: list[str]) -> MagicMock:
        return _json_resp(
            200,
            {
                "responses": [
                    {
                        "id": gid,
                        "status": 200,
                        "body": {"id": gid, "displayName": f"Group {gid}", "mail": None, "description": None},
                    }
                    for gid in ids
                ]
            },
        )

    client._http = _mock_http(
        post=AsyncMock(side_effect=[_batch_resp(group_ids[:20]), _batch_resp(group_ids[20:])]),
    )
    result = await client.get_group_details_batch(group_ids)

    assert len(result) == 25
    assert client._http.post.call_count == 2


async def test_entra_get_group_details_batch_retries_on_429():
    client = _make_entra_client_with_token()

    throttle_resp = _json_resp(
        200,
        {
            "responses": [
                {"id": "g1", "status": 429, "headers": {"Retry-After": "0"}, "body": {}},
            ]
        },
    )
    retry_resp = _json_resp(
        200,
        {
            "responses": [
                {
                    "id": "g1",
                    "status": 200,
                    "body": {"id": "g1", "displayName": "G1", "mail": None, "description": None},
                }
            ]
        },
    )

    client._http = _mock_http(post=AsyncMock(side_effect=[throttle_resp, retry_resp]))
    with patch("registry_pkgs.directory.group_directory_client.asyncio.sleep", new_callable=AsyncMock):
        result = await client.get_group_details_batch(["g1"])

    assert result == [{"id": "g1", "name": "G1", "email": None, "description": None}]


async def test_entra_401_invalidates_cached_token_for_next_retry():
    client = _make_entra_client_with_token()
    request = httpx2.Request("POST", "https://graph.microsoft.com/v1.0/users/oid-user/getMemberGroups")
    resp_401 = httpx2.Response(401, request=request)
    client._http = _mock_http(post=AsyncMock(return_value=resp_401))

    with pytest.raises(DirectoryLookupError):
        await client.get_user_groups("oid-user")

    assert client._access_token is None
    assert client._token_expiry == 0.0


async def test_entra_null_value_field_returns_empty_list():
    client = _make_entra_client_with_token()
    client._http = _mock_http(post=AsyncMock(return_value=_json_resp(200, {"value": None})))

    assert await client.get_user_groups("oid-user") == []


async def test_entra_concurrent_token_refresh_calls_token_endpoint_once():
    client = _make_entra_client()
    token_calls = 0

    async def fake_post(url: str, **kwargs):
        nonlocal token_calls
        if "oauth2" in url:
            token_calls += 1
            await asyncio.sleep(0.01)
            return _json_resp(200, {"access_token": "shared-tok", "expires_in": 3600})
        return _json_resp(200, {"value": ["g1"]})

    client._http = _mock_http(post=AsyncMock(side_effect=fake_post))

    results = await asyncio.gather(
        client.get_user_groups("oid-1"),
        client.get_user_groups("oid-2"),
        client.get_user_groups("oid-3"),
    )

    assert token_calls == 1
    assert all(r == [DirectoryGroup(id="g1", email=None)] for r in results)


async def test_entra_aclose_closes_lazy_http_client_and_is_idempotent():
    client = _make_entra_client()
    assert client._http is None
    await client.aclose()  # no-op when never created

    mock_http = _mock_http()
    mock_http.aclose = AsyncMock()
    client._http = mock_http

    await client.aclose()
    mock_http.aclose.assert_awaited_once()
    assert client._http is None
