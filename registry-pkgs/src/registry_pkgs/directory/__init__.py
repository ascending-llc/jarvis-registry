"""Shared IdP group directory clients, membership sync, and authorization resolution."""

import logging
from collections.abc import Mapping

from registry_pkgs.core.config import JarvisBaseSettings
from registry_pkgs.google.cloud_identity_client import CloudIdentityGroupsClient
from registry_pkgs.models import ExtendedGroupSource

from .authorization_resolver import (
    AuthorizationLookupUnavailableError,
    CurrentAuthorization,
    UserAuthorizationResolver,
    UserNoLongerAuthorizedError,
)
from .group_directory_client import (
    DirectoryGroup,
    DirectoryLookupError,
    DirectoryUserNotFoundError,
    EntraIdGroupDirectoryClient,
    GoogleGroupDirectoryClient,
    IdPGroupDirectoryClient,
)
from .group_service import GroupService

logger = logging.getLogger(__name__)


def build_directory_clients(
    settings: JarvisBaseSettings,
    cloud_identity_client: CloudIdentityGroupsClient,
) -> dict[ExtendedGroupSource, IdPGroupDirectoryClient]:
    """Build every directory client whose credentials are present, for authorization resolution."""
    clients: dict[ExtendedGroupSource, IdPGroupDirectoryClient] = {
        ExtendedGroupSource.GOOGLE: GoogleGroupDirectoryClient(cloud_identity_client),
    }

    tenant_id = (settings.entra_tenant_id or "").strip()
    client_id = (settings.entra_client_id or "").strip()
    client_secret = (settings.entra_client_secret or "").strip()
    if tenant_id and client_id and client_secret:
        clients[ExtendedGroupSource.ENTRA] = EntraIdGroupDirectoryClient(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
            graph_url=settings.entra_graph_url,
        )
    else:
        logger.info("Entra group directory client disabled because Entra credentials are absent.")

    return clients


def sync_enabled_clients(
    settings: JarvisBaseSettings,
    clients: dict[ExtendedGroupSource, IdPGroupDirectoryClient],
) -> dict[ExtendedGroupSource, IdPGroupDirectoryClient]:
    """Filter directory clients down to sources whose MongoDB group sync flag is enabled."""
    enabled: dict[ExtendedGroupSource, IdPGroupDirectoryClient] = {}
    if settings.entra_group_sync_enabled and ExtendedGroupSource.ENTRA in clients:
        enabled[ExtendedGroupSource.ENTRA] = clients[ExtendedGroupSource.ENTRA]
    if settings.google_group_sync_enabled and ExtendedGroupSource.GOOGLE in clients:
        enabled[ExtendedGroupSource.GOOGLE] = clients[ExtendedGroupSource.GOOGLE]
    return enabled


async def close_directory_clients(
    clients: Mapping[ExtendedGroupSource, IdPGroupDirectoryClient],
) -> None:
    """Close any directory clients that own an outbound HTTP client."""
    for client in clients.values():
        if isinstance(client, EntraIdGroupDirectoryClient):
            await client.aclose()


__all__ = [
    "AuthorizationLookupUnavailableError",
    "CurrentAuthorization",
    "DirectoryGroup",
    "DirectoryLookupError",
    "DirectoryUserNotFoundError",
    "EntraIdGroupDirectoryClient",
    "GoogleGroupDirectoryClient",
    "GroupService",
    "IdPGroupDirectoryClient",
    "UserAuthorizationResolver",
    "UserNoLongerAuthorizedError",
    "build_directory_clients",
    "close_directory_clients",
    "sync_enabled_clients",
]
