"""Unit tests for AuthContainer."""

from unittest.mock import MagicMock, patch

import pytest

from auth_server.container import AuthContainer
from registry_pkgs.directory import (
    EntraIdGroupDirectoryClient,
    GoogleGroupDirectoryClient,
    UserAuthorizationResolver,
)
from registry_pkgs.models import ExtendedGroupSource


def _make_settings(**overrides) -> MagicMock:
    settings = MagicMock()
    settings.google_service_account_key_json = "{}"
    settings.google_customer_id = "C046psxkn"
    settings.entra_tenant_id = "tenant-id"
    settings.entra_client_id = "client-id"
    settings.entra_client_secret = "client-secret"
    settings.entra_graph_url = "https://graph.microsoft.com"
    settings.entra_group_sync_enabled = True
    settings.google_group_sync_enabled = True
    settings.auth_server_redis_key_prefix = "jarvis-auth-server"
    settings.secret_key = "test-secret"
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


@pytest.mark.unit
@patch("auth_server.container.OAuth2ConfigLoader")
def test_cloud_identity_client_is_scoped_to_google_customer_id(_mock_config_loader):
    settings = _make_settings()

    client = AuthContainer(settings, redis_client=MagicMock()).cloud_identity_client

    assert client._key_json == "{}"
    assert client._customer_id == "C046psxkn"


@pytest.mark.unit
@patch("auth_server.container.OAuth2ConfigLoader")
def test_resolver_and_group_service_wiring(_mock_config_loader):
    settings = _make_settings(entra_group_sync_enabled=False, google_group_sync_enabled=True)
    container = AuthContainer(settings, redis_client=MagicMock())

    resolver = container.authorization_resolver
    group_service = container.group_service
    token_grant_service = container.token_grant_service

    assert isinstance(resolver, UserAuthorizationResolver)
    assert token_grant_service._resolver is resolver
    assert isinstance(resolver._clients[ExtendedGroupSource.ENTRA], EntraIdGroupDirectoryClient)
    assert isinstance(resolver._clients[ExtendedGroupSource.GOOGLE], GoogleGroupDirectoryClient)
    assert ExtendedGroupSource.ENTRA not in group_service._clients
    assert ExtendedGroupSource.GOOGLE in group_service._clients
    # Shared CloudIdentityGroupsClient instance across container and directory client
    assert resolver._clients[ExtendedGroupSource.GOOGLE]._client is container.cloud_identity_client
