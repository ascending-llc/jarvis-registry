from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from beanie import PydanticObjectId

from registry_pkgs import access_control


def _group(gid, source):
    g = MagicMock()
    g.id = gid
    g.source = source
    return g


def _user(provider: str, *, email: str | None = None, idOnTheSource: str | None = None) -> MagicMock:
    user = MagicMock()
    user.id = PydanticObjectId()
    user.provider = provider
    user.email = email
    user.idOnTheSource = idOnTheSource
    return user


def test_group_member_id_prefers_email_for_google():
    # email wins regardless of idOnTheSource being missing, equal, or a stale different value.
    assert access_control.group_member_id_for_user(_user("google", email="ada@example.com")) == "ada@example.com"
    assert (
        access_control.group_member_id_for_user(
            _user("google", email="ada@example.com", idOnTheSource="old@example.com")
        )
        == "ada@example.com"
    )


def test_group_member_id_uses_idonthesource_for_other_providers():
    assert access_control.group_member_id_for_user(_user("openid", idOnTheSource="object-1")) == "object-1"


def test_group_member_id_none_when_selected_field_empty():
    # Google must not fall back to idOnTheSource when email is empty.
    google = _user("google", email="", idOnTheSource="should-not-be-used")
    assert access_control.group_member_id_for_user(google) is None
    assert access_control.group_member_id_for_user(_user("openid", idOnTheSource=None)) is None


@pytest.mark.asyncio
async def test_returns_empty_when_user_missing():
    with patch.object(access_control.User, "get", AsyncMock(return_value=None)):
        result = await access_control.resolve_group_ids_for_user(PydanticObjectId())
    assert result == []


@pytest.mark.asyncio
async def test_returns_empty_when_user_has_no_source_id():
    user = _user("openid", idOnTheSource=None)
    with patch.object(access_control.User, "get", AsyncMock(return_value=user)):
        result = await access_control.resolve_group_ids_for_user(PydanticObjectId())
    assert result == []


async def _resolve(user: MagicMock) -> tuple[list, list, MagicMock]:
    g1, g2 = PydanticObjectId(), PydanticObjectId()
    query = MagicMock()
    query.to_list = AsyncMock(return_value=[_group(g1, "google"), _group(g2, "entra")])
    with (
        patch.object(access_control.User, "get", AsyncMock(return_value=user)),
        patch.object(access_control.ExtendedGroup, "find", MagicMock(return_value=query)) as find,
    ):
        result = await access_control.resolve_group_ids_for_user(user.id)
    return result, [g1, g2], find


@pytest.mark.asyncio
async def test_resolves_group_ids_including_google_source():
    # A Google user with no idOnTheSource resolves by email.
    user = _user("google", email="ada@example.com")
    result, expected, find = await _resolve(user)
    assert result == expected
    find.assert_called_once()
    assert find.call_args.args[0] == {"memberIds": "ada@example.com"}


@pytest.mark.asyncio
async def test_google_user_resolves_by_email_not_stale_source_id():
    user = _user("google", email="ada@example.com", idOnTheSource="old@example.com")
    result, expected, find = await _resolve(user)
    assert result == expected
    assert find.call_args.args[0] == {"memberIds": "ada@example.com"}


@pytest.mark.asyncio
async def test_entra_user_resolves_by_idonthesource():
    user = _user("openid", idOnTheSource="object-1")
    result, expected, find = await _resolve(user)
    assert result == expected
    assert find.call_args.args[0] == {"memberIds": "object-1"}


@pytest.mark.asyncio
async def test_entra_user_without_source_id_returns_empty():
    user = _user("openid", idOnTheSource=None)
    with patch.object(access_control.User, "get", AsyncMock(return_value=user)):
        result = await access_control.resolve_group_ids_for_user(user.id)
    assert result == []


@pytest.mark.asyncio
async def test_get_user_permissions_for_resources_empty_skips_query():
    with patch.object(access_control.RegistryAclEntry, "find") as mock_find:
        result = await access_control.get_user_permissions_for_resources(
            PydanticObjectId(),
            "mcpServer",
            [],
        )
    assert result == {}
    mock_find.assert_not_called()


@pytest.mark.asyncio
async def test_get_user_permissions_for_resources_precedence_and_public():
    """Highest permBits wins per resource across USER, GROUP, and PUBLIC entries."""
    from registry_pkgs.models.enums import PermissionBits

    user_id = PydanticObjectId()
    group_id = PydanticObjectId()
    rid_user_beats_public = PydanticObjectId()
    rid_group_only = PydanticObjectId()
    rid_public_only = PydanticObjectId()
    rid_none = PydanticObjectId()

    # Entries returned sorted by permBits descending (matching .sort([("permBits", -1)]))
    entries = [
        MagicMock(resourceId=rid_user_beats_public, permBits=PermissionBits.VIEW | PermissionBits.EDIT),
        MagicMock(resourceId=rid_user_beats_public, permBits=PermissionBits.VIEW),
        MagicMock(resourceId=rid_group_only, permBits=PermissionBits.VIEW),
        MagicMock(resourceId=rid_public_only, permBits=PermissionBits.VIEW),
    ]
    sort_mock = MagicMock()
    sort_mock.to_list = AsyncMock(return_value=entries)
    find_mock = MagicMock()
    find_mock.sort = MagicMock(return_value=sort_mock)

    with (
        patch.object(access_control, "resolve_group_ids_for_user", AsyncMock(return_value=[group_id])) as mock_groups,
        patch.object(access_control.RegistryAclEntry, "find", MagicMock(return_value=find_mock)) as mock_find,
    ):
        result = await access_control.get_user_permissions_for_resources(
            user_id,
            "mcpServer",
            [rid_user_beats_public, rid_group_only, rid_public_only, rid_none],
        )

    mock_groups.assert_awaited_once_with(user_id, session=None)
    mock_find.assert_called_once()
    find_mock.sort.assert_called_once_with([("permBits", -1)])
    assert result[rid_user_beats_public] == access_control.ResourcePermissions(VIEW=True, EDIT=True)
    assert result[rid_group_only] == access_control.ResourcePermissions(VIEW=True)
    assert result[rid_public_only] == access_control.ResourcePermissions(VIEW=True)
    assert result[rid_none] == access_control.ResourcePermissions()


@pytest.mark.asyncio
async def test_get_user_permissions_for_resources_reuses_explicit_group_ids():
    """Passing group_ids avoids a redundant resolve_group_ids_for_user query."""
    user_id = PydanticObjectId()
    group_id = PydanticObjectId()
    rid = PydanticObjectId()

    sort_mock = MagicMock()
    sort_mock.to_list = AsyncMock(return_value=[])
    find_mock = MagicMock()
    find_mock.sort = MagicMock(return_value=sort_mock)

    with (
        patch.object(access_control, "resolve_group_ids_for_user", AsyncMock()) as mock_groups,
        patch.object(access_control.RegistryAclEntry, "find", MagicMock(return_value=find_mock)) as mock_find,
    ):
        result = await access_control.get_user_permissions_for_resources(
            user_id,
            "mcpServer",
            [rid],
            group_ids=[group_id],
        )

    mock_groups.assert_not_called()
    query_filter = mock_find.call_args.args[0]
    assert {"principalType": "group", "principalId": {"$in": [group_id]}} in query_filter["$or"]
    assert result[rid] == access_control.ResourcePermissions()


@pytest.mark.asyncio
async def test_get_user_permissions_for_resources_raises_runtime_error_on_failure():
    with (
        patch.object(access_control, "resolve_group_ids_for_user", AsyncMock(side_effect=OSError("db down"))),
        pytest.raises(RuntimeError, match="Failed to batch-fetch permissions"),
    ):
        await access_control.get_user_permissions_for_resources(
            PydanticObjectId(),
            "mcpServer",
            [PydanticObjectId()],
        )
