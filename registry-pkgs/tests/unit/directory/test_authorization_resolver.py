"""Unit tests for UserAuthorizationResolver and directory client builders."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from beanie import PydanticObjectId
from pymongo.errors import DuplicateKeyError

from registry_pkgs.core.config import JarvisBaseSettings
from registry_pkgs.core.scopes import map_groups_to_scopes
from registry_pkgs.directory import (
    AuthorizationLookupUnavailableError,
    DirectoryGroup,
    DirectoryLookupError,
    DirectoryUserNotFoundError,
    EntraIdGroupDirectoryClient,
    GoogleGroupDirectoryClient,
    GroupService,
    IdPGroupDirectoryClient,
    UserAuthorizationResolver,
    UserNoLongerAuthorizedError,
    build_directory_clients,
    sync_enabled_clients,
)
from registry_pkgs.models import ExtendedGroupSource, User
from registry_pkgs.testing.fixtures import TEST_SCOPE_GROUP_OBJECT_IDS


def _make_settings(**overrides) -> JarvisBaseSettings:
    defaults = {
        "x_jarvis_registry_import_checks": "disabled",
        **TEST_SCOPE_GROUP_OBJECT_IDS,
        "entra_tenant_id": "tenant-1",
        "entra_client_id": "client-1",
        "entra_client_secret": "secret-1",
        "entra_group_sync_enabled": True,
        "google_group_sync_enabled": True,
        "google_allowed_hd": "example.com",
    }
    defaults.update(overrides)
    return JarvisBaseSettings(_env_file=None, **defaults)


def _make_user(
    *,
    provider: str = "openid",
    oid: str | None = "oid-123",
    email: str | None = "alice@example.com",
) -> MagicMock:
    user = MagicMock(spec=User)
    user.id = PydanticObjectId()
    user.provider = provider
    user.idOnTheSource = oid
    user.email = email
    return user


def _make_client(groups: list[DirectoryGroup] | None = None, *, side_effect=None) -> MagicMock:
    client = MagicMock(spec=IdPGroupDirectoryClient)
    if side_effect is not None:
        client.get_user_groups = AsyncMock(side_effect=side_effect)
    else:
        client.get_user_groups = AsyncMock(return_value=groups or [])
    return client


@pytest.mark.asyncio
async def test_resolve_invalid_user_id_raises_unauthorized():
    resolver = UserAuthorizationResolver(_make_settings(), {}, MagicMock(spec=GroupService))

    with pytest.raises(UserNoLongerAuthorizedError):
        await resolver.resolve("not-an-object-id")


@pytest.mark.asyncio
async def test_resolve_missing_user_doc_raises_unauthorized():
    resolver = UserAuthorizationResolver(_make_settings(), {}, MagicMock(spec=GroupService))

    with patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls:
        mock_user_cls.get = AsyncMock(return_value=None)
        with pytest.raises(UserNoLongerAuthorizedError):
            await resolver.resolve(str(PydanticObjectId()))


@pytest.mark.asyncio
async def test_resolve_missing_member_id_raises_unauthorized():
    user = _make_user(provider="openid", oid=None)
    resolver = UserAuthorizationResolver(_make_settings(), {}, MagicMock(spec=GroupService))

    with patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls:
        mock_user_cls.get = AsyncMock(return_value=user)
        with pytest.raises(UserNoLongerAuthorizedError):
            await resolver.resolve(str(user.id))


@pytest.mark.asyncio
async def test_resolve_missing_client_raises_unavailable_and_logs_error(caplog):
    user = _make_user(provider="openid", oid="oid-123")
    resolver = UserAuthorizationResolver(_make_settings(), {}, MagicMock(spec=GroupService))

    with patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls:
        mock_user_cls.get = AsyncMock(return_value=user)
        with pytest.raises(AuthorizationLookupUnavailableError):
            await resolver.resolve(str(user.id))

    assert "No directory client configured" in caplog.text


@pytest.mark.asyncio
async def test_resolve_entra_maps_scope_groups_and_syncs_memberships():
    admin_gid = TEST_SCOPE_GROUP_OBJECT_IDS["jarvis_registry_admin_group_object_id"]
    groups = [DirectoryGroup(id=admin_gid), DirectoryGroup(id="00000000-0000-4000-8000-999999999999")]
    entra_client = _make_client(groups=groups)
    group_service = MagicMock(spec=GroupService)
    group_service.sync_memberships = AsyncMock()
    user = _make_user(provider="openid", oid="oid-123")
    resolver = UserAuthorizationResolver(_make_settings(), {ExtendedGroupSource.ENTRA: entra_client}, group_service)

    with patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls:
        mock_user_cls.get = AsyncMock(return_value=user)
        result = await resolver.resolve(str(user.id))

    assert result.user is user
    assert result.scope_groups == ["jarvis-registry-admin"]
    assert result.scopes == map_groups_to_scopes(["jarvis-registry-admin"])
    entra_client.get_user_groups.assert_awaited_once_with("oid-123")
    group_service.sync_memberships.assert_awaited_once_with(user, ExtendedGroupSource.ENTRA, groups)


@pytest.mark.asyncio
async def test_resolve_entra_recomputes_scopes_without_writing_when_sync_disabled():
    user_gid = TEST_SCOPE_GROUP_OBJECT_IDS["jarvis_registry_user_group_object_id"]
    groups = [DirectoryGroup(id=user_gid)]
    entra_client = _make_client(groups=groups)
    group_service = MagicMock(spec=GroupService)
    group_service.sync_memberships = AsyncMock()
    user = _make_user(provider="openid", oid="oid-123")
    settings = _make_settings(entra_group_sync_enabled=False)
    resolver = UserAuthorizationResolver(settings, {ExtendedGroupSource.ENTRA: entra_client}, group_service)

    with patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls:
        mock_user_cls.get = AsyncMock(return_value=user)
        result = await resolver.resolve(str(user.id))

    assert result.scope_groups == ["jarvis-registry-user"]
    assert result.scopes == map_groups_to_scopes(["jarvis-registry-user"])
    group_service.sync_memberships.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_google_uses_email_and_allowed_hd():
    groups = [
        DirectoryGroup(id="groups/1", email="jarvis-registry-power-user@example.com"),
        DirectoryGroup(id="groups/2", email="jarvis-registry-admin@evil.com"),
    ]
    google_client = _make_client(groups=groups)
    group_service = MagicMock(spec=GroupService)
    group_service.sync_memberships = AsyncMock()
    user = _make_user(provider="google", oid=None, email="alice@example.com")
    resolver = UserAuthorizationResolver(_make_settings(), {ExtendedGroupSource.GOOGLE: google_client}, group_service)

    with patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls:
        mock_user_cls.get = AsyncMock(return_value=user)
        result = await resolver.resolve(str(user.id))

    assert result.scope_groups == ["jarvis-registry-power-user"]
    assert result.scopes == map_groups_to_scopes(["jarvis-registry-power-user"])
    google_client.get_user_groups.assert_awaited_once_with("alice@example.com")
    group_service.sync_memberships.assert_awaited_once_with(user, ExtendedGroupSource.GOOGLE, groups)


@pytest.mark.asyncio
async def test_resolve_sync_failure_is_logged_and_still_returns_authorization(caplog):
    user_gid = TEST_SCOPE_GROUP_OBJECT_IDS["jarvis_registry_user_group_object_id"]
    entra_client = _make_client(groups=[DirectoryGroup(id=user_gid)])
    group_service = MagicMock(spec=GroupService)
    group_service.sync_memberships = AsyncMock(side_effect=DuplicateKeyError("duplicate group"))
    user = _make_user(provider="openid", oid="oid-123")
    resolver = UserAuthorizationResolver(_make_settings(), {ExtendedGroupSource.ENTRA: entra_client}, group_service)

    with patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls:
        mock_user_cls.get = AsyncMock(return_value=user)
        result = await resolver.resolve(str(user.id))

    assert result.scope_groups == ["jarvis-registry-user"]
    assert "Group membership sync failed" in caplog.text


@pytest.mark.asyncio
async def test_resolve_sync_timeout_is_logged_and_still_returns_authorization(caplog):
    user_gid = TEST_SCOPE_GROUP_OBJECT_IDS["jarvis_registry_user_group_object_id"]
    entra_client = _make_client(groups=[DirectoryGroup(id=user_gid)])
    group_service = MagicMock(spec=GroupService)
    sync_cancelled = asyncio.Event()

    async def _slow_sync(*_args: object) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            sync_cancelled.set()
            raise

    group_service.sync_memberships = AsyncMock(side_effect=_slow_sync)
    user = _make_user(provider="openid", oid="oid-123")
    resolver = UserAuthorizationResolver(_make_settings(), {ExtendedGroupSource.ENTRA: entra_client}, group_service)

    with (
        patch("registry_pkgs.directory.authorization_resolver._SYNC_TIMEOUT_SECONDS", 0.01),
        patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls,
    ):
        mock_user_cls.get = AsyncMock(return_value=user)
        result = await resolver.resolve(str(user.id))

    assert result.scope_groups == ["jarvis-registry-user"]
    assert result.scopes == map_groups_to_scopes(["jarvis-registry-user"])
    assert sync_cancelled.is_set()
    assert "Group membership sync timed out" in caplog.text


@pytest.mark.asyncio
async def test_resolve_directory_not_found_clears_memberships_and_raises_unauthorized():
    entra_client = _make_client(side_effect=DirectoryUserNotFoundError("404"))
    group_service = MagicMock(spec=GroupService)
    group_service.sync_memberships = AsyncMock()
    user = _make_user(provider="openid", oid="oid-gone")
    resolver = UserAuthorizationResolver(_make_settings(), {ExtendedGroupSource.ENTRA: entra_client}, group_service)

    with patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls:
        mock_user_cls.get = AsyncMock(return_value=user)
        with pytest.raises(UserNoLongerAuthorizedError):
            await resolver.resolve(str(user.id))

    group_service.sync_memberships.assert_awaited_once_with(user, ExtendedGroupSource.ENTRA, [])


@pytest.mark.asyncio
async def test_resolve_directory_not_found_skips_sync_when_disabled():
    entra_client = _make_client(side_effect=DirectoryUserNotFoundError("404"))
    group_service = MagicMock(spec=GroupService)
    group_service.sync_memberships = AsyncMock()
    user = _make_user(provider="openid", oid="oid-gone")
    settings = _make_settings(entra_group_sync_enabled=False)
    resolver = UserAuthorizationResolver(settings, {ExtendedGroupSource.ENTRA: entra_client}, group_service)

    with patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls:
        mock_user_cls.get = AsyncMock(return_value=user)
        with pytest.raises(UserNoLongerAuthorizedError):
            await resolver.resolve(str(user.id))

    group_service.sync_memberships.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_directory_lookup_error_raises_unavailable_without_sync():
    entra_client = _make_client(side_effect=DirectoryLookupError("503"))
    group_service = MagicMock(spec=GroupService)
    group_service.sync_memberships = AsyncMock()
    user = _make_user(provider="openid", oid="oid-123")
    resolver = UserAuthorizationResolver(_make_settings(), {ExtendedGroupSource.ENTRA: entra_client}, group_service)

    with patch("registry_pkgs.directory.authorization_resolver.User") as mock_user_cls:
        mock_user_cls.get = AsyncMock(return_value=user)
        with pytest.raises(AuthorizationLookupUnavailableError):
            await resolver.resolve(str(user.id))

    group_service.sync_memberships.assert_not_called()


def test_build_directory_clients_omits_entra_when_credentials_absent():
    settings = _make_settings(
        auth_provider="google",
        entra_tenant_id=None,
        entra_client_id=None,
        entra_client_secret=None,
    )
    cig = MagicMock()

    clients = build_directory_clients(settings, cig)

    assert ExtendedGroupSource.ENTRA not in clients
    assert isinstance(clients[ExtendedGroupSource.GOOGLE], GoogleGroupDirectoryClient)


def test_build_and_sync_enabled_clients_separate_lookup_from_sync():
    settings = _make_settings(entra_group_sync_enabled=False, google_group_sync_enabled=True)
    cig = MagicMock()

    clients = build_directory_clients(settings, cig)
    sync_clients = sync_enabled_clients(settings, clients)

    assert isinstance(clients[ExtendedGroupSource.ENTRA], EntraIdGroupDirectoryClient)
    assert ExtendedGroupSource.ENTRA not in sync_clients
    assert ExtendedGroupSource.GOOGLE in sync_clients
