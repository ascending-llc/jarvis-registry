"""Shared user authorization resolver backed by live app-only IdP directory lookups."""

import asyncio
import logging
from dataclasses import dataclass

from beanie import PydanticObjectId
from bson.errors import InvalidId

from registry_pkgs.access_control import group_member_id_for_user, group_source_for_user
from registry_pkgs.core.config import JarvisBaseSettings
from registry_pkgs.core.scope_groups import (
    entra_scope_group_ids,
    scope_group_for_google_email,
    scope_groups_for_entra_ids,
)
from registry_pkgs.core.scopes import map_groups_to_scopes
from registry_pkgs.models import ExtendedGroupSource, User

from .group_directory_client import (
    DirectoryGroup,
    DirectoryLookupError,
    DirectoryUserNotFoundError,
    IdPGroupDirectoryClient,
)
from .group_service import GroupService

logger = logging.getLogger(__name__)

# Upper bound on the best-effort membership sync, so a slow or throttled IdP (Graph honors an
# uncapped Retry-After) can't hold the token response. Each sync step is idempotent, and the
# next resolve or login re-runs the full sync, so cancelling partway through is safe.
_SYNC_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class CurrentAuthorization:
    user: User
    scope_groups: list[str]
    scopes: list[str]


class UserNoLongerAuthorizedError(Exception):
    """Raised when the user document is missing, lacks a directory ID, or the IdP says the user is gone."""


class AuthorizationLookupUnavailableError(Exception):
    """Raised on transient IdP lookup failures or missing client configuration; callers return 503."""


class UserAuthorizationResolver:
    """Re-resolve a user's current role groups, scopes, and MongoDB group memberships."""

    def __init__(
        self,
        settings: JarvisBaseSettings,
        clients: dict[ExtendedGroupSource, IdPGroupDirectoryClient],
        group_service: GroupService,
    ) -> None:
        self._settings = settings
        self._clients = clients
        self._group_service = group_service

    def _is_sync_enabled(self, source: ExtendedGroupSource) -> bool:
        if source == ExtendedGroupSource.GOOGLE:
            return self._settings.google_group_sync_enabled
        if source == ExtendedGroupSource.ENTRA:
            return self._settings.entra_group_sync_enabled
        return False

    async def _best_effort_sync(
        self,
        user: User,
        source: ExtendedGroupSource,
        groups: list[DirectoryGroup],
    ) -> None:
        if not self._is_sync_enabled(source):
            return
        try:
            await asyncio.wait_for(
                self._group_service.sync_memberships(user, source, groups),
                timeout=_SYNC_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "Group membership sync timed out after %.1fs during authorization resolve for user %s; continuing.",
                _SYNC_TIMEOUT_SECONDS,
                user.id,
            )
        except Exception:
            logger.warning(
                "Group membership sync failed during authorization resolve for user %s; continuing.",
                user.id,
                exc_info=True,
            )

    def _compute_scope_groups(
        self,
        source: ExtendedGroupSource,
        groups: list[DirectoryGroup],
    ) -> list[str]:
        if source == ExtendedGroupSource.GOOGLE:
            return [
                scope_group
                for g in groups
                if (scope_group := scope_group_for_google_email(g.email, self._settings.google_allowed_hd))
            ]
        return scope_groups_for_entra_ids(
            [g.id for g in groups],
            entra_scope_group_ids(self._settings),
        )

    async def resolve(self, user_id: str) -> CurrentAuthorization:
        try:
            object_id = PydanticObjectId(user_id)
        except (InvalidId, ValueError) as e:
            raise UserNoLongerAuthorizedError(f"Invalid user_id: {user_id}") from e

        user = await User.get(object_id)
        if user is None:
            raise UserNoLongerAuthorizedError(f"User not found: {user_id}")

        source = group_source_for_user(user)
        member_id = group_member_id_for_user(user)
        if member_id is None:
            raise UserNoLongerAuthorizedError(f"User {user_id} has no directory member ID for {source.value}")

        client = self._clients.get(source)
        if client is None:
            logger.error(
                "No directory client configured for source=%s while resolving authorization for user_id=%s",
                source.value,
                user_id,
            )
            raise AuthorizationLookupUnavailableError(f"Directory client not configured for {source.value}")

        try:
            groups = await client.get_user_groups(member_id)
        except DirectoryUserNotFoundError as e:
            await self._best_effort_sync(user, source, [])
            raise UserNoLongerAuthorizedError(f"User {user_id} not found in {source.value} directory") from e
        except DirectoryLookupError as e:
            raise AuthorizationLookupUnavailableError(f"Directory lookup failed for {source.value}") from e

        scope_groups = self._compute_scope_groups(source, groups)
        scopes = map_groups_to_scopes(scope_groups)
        await self._best_effort_sync(user, source, groups)
        return CurrentAuthorization(user=user, scope_groups=scope_groups, scopes=scopes)
