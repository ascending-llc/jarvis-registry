"""Unit tests for SkillService business rules."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException
from pymongo.errors import OperationFailure

from registry.schemas.acl_schema import ResourcePermissions
from registry.schemas.skill_api_schemas import (
    SkillCreateRequest,
    SkillFileInput,
    SkillFileUpsertRequest,
    SkillUpdateRequest,
)
from registry.services.skill_service import (
    SkillService,
    _build_skill_origin,
    _prepare_inline_file,
    _validate_files_batch,
    _validate_relative_path,
)
from registry_pkgs.models import SkillSource
from registry_pkgs.models.enums import SkillScanTriggerType, SkillSyncSourceStatus

_USER_ID = "000000000000000000000001"
_OTHER_USER_ID = "000000000000000000000002"
_THIRD_USER_ID = "000000000000000000000003"


def _make_skill(*, created_by_registry: bool = True) -> MagicMock:
    skill = MagicMock()
    skill.id = PydanticObjectId()
    skill.name = "test-skill"
    skill.displayTitle = "Test Skill"
    skill.description = "description"
    skill.body = "# Test"
    skill.frontmatter = {"license": "Apache-2.0"}
    skill.disableModelInvocation = False
    skill.userInvocable = True
    skill.allowedTools = None
    skill.version = 1
    skill.author = PydanticObjectId(_USER_ID)
    skill.source = SkillSource.INLINE
    skill.createdByRegistry = created_by_registry
    skill.enabled = True
    skill.updatedAt = None
    return skill


@pytest.fixture(autouse=True)
def guarded_set_stub(monkeypatch):
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr("registry.services.skill_service.guarded_set", mock)
    return mock


def _async_context(value: object) -> MagicMock:
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=value)
    context.__aexit__ = AsyncMock(return_value=False)
    return context


def _configure_transaction(mock_mongodb: MagicMock) -> MagicMock:
    session = MagicMock()
    session.start_transaction = AsyncMock(return_value=_async_context(None))
    client = MagicMock()
    client.start_session.return_value = _async_context(session)
    mock_mongodb.get_client.return_value = client
    return session


@pytest.fixture(autouse=True)
def _stub_scan_helpers():
    """Default: no-op the scan enqueue/cleanup so write-path tests don't touch the real scan models.

    Tests that assert on these calls patch them explicitly, which overrides this stub for their scope.
    """
    with (
        patch("registry.services.skill_service.enqueue_skill_scan", new=AsyncMock()),
        patch("registry.services.skill_service.delete_skill_scan_state", new=AsyncMock()),
    ):
        yield


@pytest.fixture
def acl_service() -> MagicMock:
    acl = MagicMock()
    acl.get_accessible_resource_ids = AsyncMock()
    acl.get_user_permissions_for_resources = AsyncMock()
    acl.get_user_permissions_for_resource = AsyncMock()
    acl.check_user_permission = AsyncMock(return_value=ResourcePermissions(VIEW=True, EDIT=True, DELETE=True))
    acl.grant_permission = AsyncMock()
    acl.delete_acl_entries_for_resource = AsyncMock(return_value=1)
    return acl


@pytest.fixture
def user_service() -> MagicMock:
    service = MagicMock()
    service.get_user_by_user_id = AsyncMock(
        return_value=SimpleNamespace(name="Database User", username="database-user")
    )
    return service


@pytest.mark.asyncio
@patch("registry.services.skill_service.Skill")
async def test_list_skills_filters_by_acl_status_and_file_count(mock_skill_cls, acl_service, user_service):
    skill = _make_skill()
    query = MagicMock()
    query.sort.return_value = query
    query.to_list = AsyncMock(return_value=[skill])
    mock_skill_cls.find.return_value = query
    acl_service.get_accessible_resource_ids.return_value = [str(skill.id)]
    permissions = ResourcePermissions(VIEW=True)
    acl_service.get_user_permissions_for_resources.return_value = {skill.id: permissions}

    result = await SkillService(acl_service, user_service).list_skills(_USER_ID, enabled=True, file_count=0)

    assert result == [(skill, permissions)]
    mock_skill_cls.find.assert_called_once_with({"_id": {"$in": [skill.id]}, "enabled": True, "fileCount": 0})


@pytest.mark.asyncio
async def test_list_skills_short_circuits_when_acl_has_no_resources(acl_service, user_service):
    acl_service.get_accessible_resource_ids.return_value = []

    assert await SkillService(acl_service, user_service).list_skills(_USER_ID) == []


@pytest.mark.asyncio
@patch("registry.services.skill_service.SkillFile")
async def test_chat_file_content_returns_available_false(mock_file_cls, acl_service, user_service):
    skill = _make_skill()
    skill_file = MagicMock(
        relativePath="references/guide.md",
        mimeType="text/markdown",
        isBinary=False,
        source="s3",
    )
    mock_file_cls.find_one = AsyncMock(return_value=skill_file)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)

    result = await service.get_skill_file_content(skill.id, skill_file.relativePath, _USER_ID)

    assert result.available is False
    assert result.content is None
    assert "Jarvis Chat" in result.unavailableReason


@pytest.mark.asyncio
@patch("registry.services.skill_service.SkillFile")
async def test_registry_binary_file_content_is_base64_encoded(mock_file_cls, acl_service, user_service):
    skill = _make_skill()
    skill_file = MagicMock(
        relativePath="assets/data.bin",
        mimeType="application/octet-stream",
        isBinary=True,
        source="registry-inline",
        body=b"\x00\xff",
    )
    mock_file_cls.find_one = AsyncMock(return_value=skill_file)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)

    result = await service.get_skill_file_content(skill.id, skill_file.relativePath, _USER_ID)

    assert result.available is True
    assert result.body == "AP8="
    assert result.content is None


@pytest.mark.asyncio
@patch("registry.services.skill_service.SkillFile")
async def test_unknown_binary_state_falls_back_to_base64_for_invalid_utf8(mock_file_cls, acl_service, user_service):
    skill = _make_skill()
    skill_file = MagicMock(
        relativePath="assets/data.bin",
        mimeType="application/octet-stream",
        isBinary=None,
        source="registry-inline",
        body=b"\xff",
    )
    mock_file_cls.find_one = AsyncMock(return_value=skill_file)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)

    result = await service.get_skill_file_content(skill.id, skill_file.relativePath, _USER_ID)

    assert result.body == "/w=="
    assert result.content is None


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
async def test_delete_rejects_chat_created_skill(mock_mongodb, acl_service, user_service):
    skill = _make_skill(created_by_registry=False)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)
    session = MagicMock()
    session.start_transaction = AsyncMock(return_value=_async_context(None))
    client = MagicMock()
    client.start_session.return_value = _async_context(session)
    mock_mongodb.get_client.return_value = client

    with pytest.raises(HTTPException) as exc_info:
        await service.delete_skill(skill.id, _USER_ID)

    assert exc_info.value.status_code == 409
    acl_service.check_user_permission.assert_awaited_once()


@pytest.mark.asyncio
async def test_toggle_requires_edit_and_saves(acl_service, user_service, guarded_set_stub):
    skill = _make_skill()
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)

    result = await service.toggle_skill(skill.id, False, _USER_ID)

    assert result.enabled is False
    acl_service.check_user_permission.assert_awaited_once()
    guarded_set_stub.assert_awaited_once_with(skill, expected={"updatedAt": None})


@pytest.mark.asyncio
async def test_toggle_guard_miss_returns_409_concurrent_modification(acl_service, user_service, guarded_set_stub):
    guarded_set_stub.return_value = False
    skill = _make_skill()
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)

    with pytest.raises(HTTPException) as exc:
        await service.toggle_skill(skill.id, False, _USER_ID)

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "concurrent_modification"


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.Skill")
async def test_create_inserts_skill_and_grants_owner(mock_skill_cls, mock_mongodb, acl_service, user_service):
    skill = _make_skill()
    skill.insert = AsyncMock()
    mock_skill_cls.return_value = skill
    mock_skill_cls.find_one = AsyncMock(return_value=None)
    session = _configure_transaction(mock_mongodb)
    data = SkillCreateRequest(
        name="test-skill",
        description="description",
        body="# Test",
        frontmatter={
            "allowed-tools": ["Read"],
            "disable-model-invocation": True,
            "user-invocable": False,
            "license": "MIT",
            "custom": "value",
            "displayTitle": "Nested title",
            "category": "Nested category",
            "alwaysApply": True,
            "tags": ["nested"],
        },
    )

    result, files, permissions = await SkillService(acl_service, user_service).create_skill(
        data, _USER_ID, "Token User"
    )

    assert result is skill
    assert files == []
    assert permissions.SHARE is True
    skill.insert.assert_awaited_once_with(session=session)
    acl_service.grant_permission.assert_awaited_once()
    assert mock_skill_cls.call_args.kwargs["source"] == SkillSource.INLINE
    assert mock_skill_cls.call_args.kwargs["createdByRegistry"] is True
    assert mock_skill_cls.call_args.kwargs["authorName"] == "Database User"
    assert mock_skill_cls.call_args.kwargs["fileCount"] == 0
    assert mock_skill_cls.call_args.kwargs["frontmatter"] == {
        "allowedTools": ["Read"],
        "license": "MIT",
        "custom": "value",
        "disableModelInvocation": True,
        "userInvocable": False,
    }
    assert mock_skill_cls.call_args.kwargs["disableModelInvocation"] is True
    assert mock_skill_cls.call_args.kwargs["userInvocable"] is False
    assert mock_skill_cls.call_args.kwargs["allowedTools"] == ["Read"]
    mock_skill_cls.find_one.assert_awaited_once_with({"name": "test-skill", "author": PydanticObjectId(_USER_ID)})


@pytest.mark.asyncio
@patch("registry.services.skill_service.Skill")
async def test_create_invalid_frontmatter_returns_422_without_inserting(
    mock_skill_cls,
    acl_service,
    user_service,
):
    mock_skill_cls.find_one = AsyncMock(return_value=None)
    data = SkillCreateRequest(
        name="test-skill",
        description="description",
        frontmatter={"allowed-tools": {"tool": "Read"}},
    )

    with pytest.raises(HTTPException) as exc_info:
        await SkillService(acl_service, user_service).create_skill(data, _USER_ID, "Token User")

    assert exc_info.value.status_code == 422
    assert "Invalid frontmatter" in exc_info.value.detail
    mock_skill_cls.assert_not_called()


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
async def test_update_accepts_frontmatter_only_and_replaces_existing_value(
    mock_mongodb,
    acl_service,
    user_service,
    guarded_set_stub,
):
    skill = _make_skill()
    session = _configure_transaction(mock_mongodb)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)
    service._list_skill_files = AsyncMock(return_value=[])
    data = SkillUpdateRequest(
        frontmatter={
            "allowed-tools": "Read, Grep",
            "foo": "bar",
            "alwaysApply": True,
            "tags": ["nested"],
        }
    )

    result, files, _ = await service.update_skill(skill.id, data, _USER_ID)

    assert result is skill
    assert files == []
    assert skill.frontmatter == {
        "allowedTools": ["Read", "Grep"],
        "foo": "bar",
        "disableModelInvocation": False,
        "userInvocable": True,
    }
    assert skill.allowedTools == ["Read", "Grep"]
    assert skill.version == 2
    guarded_set_stub.assert_awaited_once_with(skill, expected={"updatedAt": None}, session=session)


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
async def test_update_invalid_frontmatter_returns_422_without_saving(
    mock_mongodb,
    acl_service,
    user_service,
    guarded_set_stub,
):
    skill = _make_skill()
    _configure_transaction(mock_mongodb)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)
    data = SkillUpdateRequest(
        description="Must not be applied",
        frontmatter={"allowedTools": 123},
    )

    with pytest.raises(HTTPException) as exc_info:
        await service.update_skill(skill.id, data, _USER_ID)

    assert exc_info.value.status_code == 422
    assert "Invalid frontmatter" in exc_info.value.detail
    assert skill.description == "description"
    assert skill.frontmatter == {"license": "Apache-2.0"}
    assert skill.version == 1
    guarded_set_stub.assert_not_awaited()


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
async def test_update_without_frontmatter_preserves_existing_frontmatter(
    mock_mongodb,
    acl_service,
    user_service,
    guarded_set_stub,
):
    skill = _make_skill()
    session = _configure_transaction(mock_mongodb)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)
    service._list_skill_files = AsyncMock(return_value=[])

    await service.update_skill(skill.id, SkillUpdateRequest(description="Updated"), _USER_ID)

    assert skill.description == "Updated"
    assert skill.frontmatter == {"license": "Apache-2.0"}
    guarded_set_stub.assert_awaited_once_with(skill, expected={"updatedAt": None}, session=session)


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
async def test_update_guard_miss_returns_409_concurrent_modification(
    mock_mongodb,
    acl_service,
    user_service,
    guarded_set_stub,
):
    guarded_set_stub.return_value = False
    skill = _make_skill()
    _configure_transaction(mock_mongodb)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)
    service._list_skill_files = AsyncMock(return_value=[])

    with pytest.raises(HTTPException) as exc:
        await service.update_skill(skill.id, SkillUpdateRequest(description="Updated"), _USER_ID)

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "concurrent_modification"


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.Skill")
async def test_update_name_and_frontmatter_uses_new_identity_and_preserves_uniqueness_check(
    mock_skill_cls,
    mock_mongodb,
    acl_service,
    user_service,
):
    skill = _make_skill()
    session = _configure_transaction(mock_mongodb)
    mock_skill_cls.find_one = AsyncMock(return_value=None)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)
    service._list_skill_files = AsyncMock(return_value=[])
    data = SkillUpdateRequest(
        name="renamed-skill",
        description="Renamed description",
        frontmatter={
            "name": "stale-name",
            "description": "Stale description",
            "license": "MIT",
        },
    )

    await service.update_skill(skill.id, data, _USER_ID)

    assert skill.name == "renamed-skill"
    assert skill.description == "Renamed description"
    assert skill.frontmatter == {
        "license": "MIT",
        "disableModelInvocation": False,
        "userInvocable": True,
    }
    mock_skill_cls.find_one.assert_awaited_once_with(
        {
            "_id": {"$ne": skill.id},
            "name": "renamed-skill",
            "author": skill.author,
        },
        session=session,
    )


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.Skill")
async def test_update_duplicate_name_returns_409_without_saving(
    mock_skill_cls,
    mock_mongodb,
    acl_service,
    user_service,
    guarded_set_stub,
):
    skill = _make_skill()
    _configure_transaction(mock_mongodb)
    mock_skill_cls.find_one = AsyncMock(return_value=_make_named_skill("existing-skill"))
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)

    with pytest.raises(HTTPException) as exc_info:
        await service.update_skill(skill.id, SkillUpdateRequest(name="existing-skill"), _USER_ID)

    assert exc_info.value.status_code == 409
    guarded_set_stub.assert_not_awaited()


def _make_named_skill(name: str, author_id: str = _USER_ID) -> MagicMock:
    skill = MagicMock()
    skill.id = PydanticObjectId()
    skill.name = name
    skill.author = PydanticObjectId(author_id)
    return skill


_VIEW = ResourcePermissions(VIEW=True)


def test_dedup_no_duplicates():
    s1 = _make_named_skill("alpha")
    s2 = _make_named_skill("beta")
    items = [(s1, _VIEW), (s2, _VIEW)]

    result = SkillService._deduplicate_by_name(items, PydanticObjectId(_USER_ID))

    assert len(result) == 2
    assert result[0][0] is s1
    assert result[1][0] is s2


def test_dedup_author_match_wins(caplog):
    owned = _make_named_skill("dup", author_id=_USER_ID)
    other = _make_named_skill("dup", author_id=_OTHER_USER_ID)
    items = [(other, _VIEW), (owned, _VIEW)]

    import logging

    with caplog.at_level(logging.WARNING, logger="registry.services.skill_service"):
        result = SkillService._deduplicate_by_name(items, PydanticObjectId(_USER_ID))

    assert len(result) == 1
    assert result[0][0] is owned
    assert "WARNING" in caplog.text or any(r.levelno == logging.WARNING for r in caplog.records)


def test_dedup_no_author_match_excludes_all(caplog):
    s1 = _make_named_skill("dup", author_id=_OTHER_USER_ID)
    s2 = _make_named_skill("dup", author_id=_THIRD_USER_ID)
    items = [(s1, _VIEW), (s2, _VIEW)]

    import logging

    with caplog.at_level(logging.ERROR, logger="registry.services.skill_service"):
        result = SkillService._deduplicate_by_name(items, PydanticObjectId(_USER_ID))

    assert len(result) == 0
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_dedup_mixed_unique_and_duplicate(caplog):
    unique_a = _make_named_skill("alpha")
    owned_dup = _make_named_skill("beta", author_id=_USER_ID)
    other_dup = _make_named_skill("beta", author_id=_OTHER_USER_ID)
    unique_c = _make_named_skill("gamma")
    items = [(unique_a, _VIEW), (other_dup, _VIEW), (owned_dup, _VIEW), (unique_c, _VIEW)]

    import logging

    with caplog.at_level(logging.WARNING, logger="registry.services.skill_service"):
        result = SkillService._deduplicate_by_name(items, PydanticObjectId(_USER_ID))

    assert len(result) == 3
    assert result[0][0] is unique_a
    assert result[1][0] is owned_dup
    assert result[2][0] is unique_c


def test_dedup_preserves_order():
    s1 = _make_named_skill("alpha", author_id=_USER_ID)
    s2 = _make_named_skill("beta", author_id=_USER_ID)
    s3 = _make_named_skill("gamma", author_id=_USER_ID)
    items = [(s1, _VIEW), (s2, _VIEW), (s3, _VIEW)]

    result = SkillService._deduplicate_by_name(items, PydanticObjectId(_USER_ID))

    assert [r[0].name for r in result] == ["alpha", "beta", "gamma"]


def test_dedup_three_same_name_one_owned(caplog):
    owned = _make_named_skill("dup", author_id=_USER_ID)
    other1 = _make_named_skill("dup", author_id=_OTHER_USER_ID)
    other2 = _make_named_skill("dup", author_id=_THIRD_USER_ID)
    items = [(other1, _VIEW), (owned, _VIEW), (other2, _VIEW)]

    import logging

    with caplog.at_level(logging.WARNING, logger="registry.services.skill_service"):
        result = SkillService._deduplicate_by_name(items, PydanticObjectId(_USER_ID))

    assert len(result) == 1
    assert result[0][0] is owned
    assert any(r.levelno == logging.WARNING for r in caplog.records)


# -----------------------------
# File validation helpers
# -----------------------------


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        "/etc/passwd",
        "..",
        "../scripts/run.sh",
        "scripts/../../run.sh",
        "./run.sh",
        "scripts//run.sh",
        "scripts/",
        "scripts\\run.sh",
        "SKILL.md",
        "skill.md",
        "foo\x00bar",
        "foo\nbar",
        "foo\tbar",
        "foo\x7fbar",
    ],
)
def test_validate_relative_path_rejects_bad_paths(bad_path):
    with pytest.raises(HTTPException) as exc:
        _validate_relative_path(bad_path)
    assert exc.value.status_code == 422


def test_validate_relative_path_rejects_over_length_paths():
    from registry.constants import MAX_SKILL_FILE_RELATIVE_PATH_LENGTH

    over_length = "a" * (MAX_SKILL_FILE_RELATIVE_PATH_LENGTH + 1)
    with pytest.raises(HTTPException) as exc:
        _validate_relative_path(over_length)
    assert exc.value.status_code == 422
    # error detail must NOT echo the whole oversized path back
    assert over_length not in exc.value.detail


@pytest.mark.parametrize("good_path", ["scripts/run.sh", "references/guide.md", "a", "a/b/c.txt"])
def test_validate_relative_path_accepts_good_paths(good_path):
    _validate_relative_path(good_path)


def test_prepare_inline_file_text_detects_actual_binary_flag():
    prepared = _prepare_inline_file("scripts/run.sh", SkillFileUpsertRequest(content="#!/bin/sh\n"))
    assert prepared.is_binary is False
    assert prepared.raw == b"#!/bin/sh\n"
    assert prepared.mime_type.startswith("text/") or prepared.mime_type == "application/x-sh"


def test_prepare_inline_file_binary_via_base64():
    import base64 as _b64

    payload = _b64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
    prepared = _prepare_inline_file(
        "assets/logo.png",
        SkillFileUpsertRequest(body=payload, mimeType="image/png"),
    )
    assert prepared.is_binary is True
    assert prepared.mime_type == "image/png"


def test_prepare_inline_file_rejects_invalid_base64():
    with pytest.raises(HTTPException) as exc:
        _prepare_inline_file("assets/logo.png", SkillFileUpsertRequest(body="!!!not-base64!!!"))
    assert exc.value.status_code == 422


def test_prepare_inline_file_rejects_isbinary_conflict():
    with pytest.raises(HTTPException) as exc:
        _prepare_inline_file(
            "scripts/run.sh",
            SkillFileUpsertRequest(content="plain text", isBinary=True),
        )
    assert exc.value.status_code == 422


def test_prepare_inline_file_rejects_text_field_with_binary_content():
    # UTF-8 string that when encoded contains a NUL byte -> should be flagged binary and rejected as text.
    with pytest.raises(HTTPException) as exc:
        _prepare_inline_file("bad.txt", SkillFileUpsertRequest(content="ok\x00nope"))
    assert exc.value.status_code == 422


def test_prepare_inline_file_rejects_oversize():
    from registry.constants import MAX_SKILL_FILE_SIZE

    big = "a" * (MAX_SKILL_FILE_SIZE + 1)
    with pytest.raises(HTTPException) as exc:
        _prepare_inline_file("big.txt", SkillFileUpsertRequest(content=big))
    assert exc.value.status_code == 422


def test_validate_files_batch_rejects_duplicates():
    files = [
        SkillFileInput(relativePath="a.txt", content="a"),
        SkillFileInput(relativePath="a.txt", content="b"),
    ]
    with pytest.raises(HTTPException) as exc:
        _validate_files_batch(files)
    assert exc.value.status_code == 422


def test_validate_files_batch_rejects_over_count():
    from registry.constants import MAX_SKILL_FILE_COUNT

    files = [SkillFileInput(relativePath=f"f{i}.txt", content="x") for i in range(MAX_SKILL_FILE_COUNT + 1)]
    with pytest.raises(HTTPException) as exc:
        _validate_files_batch(files)
    assert exc.value.status_code == 422


def test_validate_files_batch_rejects_over_total_size():
    from registry.constants import MAX_SKILL_FILE_SIZE, MAX_SKILL_FILES_TOTAL_SIZE

    per_file = "a" * MAX_SKILL_FILE_SIZE
    count = MAX_SKILL_FILES_TOTAL_SIZE // MAX_SKILL_FILE_SIZE + 1
    files = [SkillFileInput(relativePath=f"f{i}.txt", content=per_file) for i in range(count)]
    with pytest.raises(HTTPException) as exc:
        _validate_files_batch(files)
    assert exc.value.status_code == 422


def test_validate_files_batch_accepts_valid_files():
    prepared = _validate_files_batch(
        [
            SkillFileInput(relativePath="scripts/run.sh", content="#!/bin/sh\n", isExecutable=True),
            SkillFileInput(relativePath="refs/guide.md", content="# Guide\n"),
        ]
    )
    assert [p.relative_path for p in prepared] == ["scripts/run.sh", "refs/guide.md"]
    assert prepared[0].is_executable is True


# -----------------------------
# create_skill with files
# -----------------------------


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_create_skill_inserts_files_and_sets_file_count(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service
):
    skill = _make_skill()
    skill.insert = AsyncMock()
    mock_skill_cls.return_value = skill
    mock_skill_cls.find_one = AsyncMock(return_value=None)
    session = _configure_transaction(mock_mongodb)

    inserted_files: list[MagicMock] = []

    def _new_file(**kwargs):
        instance = MagicMock()
        instance.relativePath = kwargs["relativePath"]
        instance.mimeType = kwargs["mimeType"]
        instance.bytes = kwargs["bytes"]
        instance.isBinary = kwargs["isBinary"]
        instance.isExecutable = kwargs["isExecutable"]
        instance.source = kwargs["source"]
        inserted_files.append(instance)
        return instance

    mock_skillfile_cls.side_effect = _new_file
    mock_skillfile_cls.insert_many = AsyncMock(
        return_value=SimpleNamespace(inserted_ids=[PydanticObjectId(), PydanticObjectId()])
    )

    data = SkillCreateRequest(
        name="test-skill",
        description="description",
        files=[
            SkillFileInput(relativePath="scripts/run.sh", content="#!/bin/sh\n", isExecutable=True),
            SkillFileInput(relativePath="refs/guide.md", content="# Guide\n"),
        ],
    )

    result_skill, result_files, _permissions = await SkillService(acl_service, user_service).create_skill(
        data, _USER_ID, "Token User"
    )

    assert result_skill is skill
    assert len(result_files) == 2
    assert [f.relativePath for f in result_files] == ["scripts/run.sh", "refs/guide.md"]
    assert result_files[0].isExecutable is True
    assert result_files[0].source == "registry-inline"
    assert mock_skill_cls.call_args.kwargs["fileCount"] == 2
    mock_skillfile_cls.insert_many.assert_awaited_once_with(inserted_files, session=session)


@pytest.mark.asyncio
@patch("registry.services.skill_service.Skill")
async def test_create_skill_rejects_invalid_file_before_db(mock_skill_cls, acl_service, user_service):
    mock_skill_cls.find_one = AsyncMock(return_value=None)
    data = SkillCreateRequest(
        name="test-skill",
        description="description",
        files=[SkillFileInput(relativePath="../escape.sh", content="x")],
    )

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).create_skill(data, _USER_ID, "Token User")

    assert exc.value.status_code == 422
    mock_skill_cls.assert_not_called()


# -----------------------------
# upsert_skill_file / delete_skill_file
# -----------------------------


def _find_query(files, session=None):
    class _Q:
        def __init__(self, files):
            self._files = files

        async def to_list(self):
            return self._files

        async def count(self):
            return len(self._files)

    return _Q(files)


def _agg_query(result):
    """Mock for `SkillFile.aggregate(pipeline, session=...)`, whose result is awaited via `.to_list()`."""
    query = MagicMock()
    query.to_list = AsyncMock(return_value=result)
    return query


@pytest.mark.asyncio
@patch("registry.services.skill_service.enqueue_skill_scan", new_callable=AsyncMock)
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_upsert_skill_file_creates_new_file(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, mock_enqueue, acl_service, user_service, guarded_set_stub
):
    skill = _make_skill(created_by_registry=True)
    skill.fileCount = 0
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    session = _configure_transaction(mock_mongodb)

    mock_skillfile_cls.find_one = AsyncMock(return_value=None)
    mock_skillfile_cls.aggregate = MagicMock(return_value=_agg_query([]))

    new_files: list[MagicMock] = []

    def _new_file(**kwargs):
        instance = MagicMock()
        instance.id = PydanticObjectId()
        instance.relativePath = kwargs["relativePath"]
        instance.mimeType = kwargs["mimeType"]
        instance.bytes = kwargs["bytes"]
        instance.isBinary = kwargs["isBinary"]
        instance.isExecutable = kwargs["isExecutable"]
        instance.source = kwargs["source"]
        instance.insert = AsyncMock()
        new_files.append(instance)
        return instance

    mock_skillfile_cls.side_effect = _new_file

    metadata, created = await SkillService(acl_service, user_service).upsert_skill_file(
        skill.id,
        "scripts/run.sh",
        SkillFileUpsertRequest(content="#!/bin/sh\n", isExecutable=True),
        _USER_ID,
    )

    assert created is True
    assert metadata.relativePath == "scripts/run.sh"
    assert metadata.isExecutable is True
    assert skill.fileCount == 1
    assert skill.version == 2
    guarded_set_stub.assert_awaited_once_with(skill, expected={"updatedAt": None}, session=session)
    mock_enqueue.assert_awaited_once_with(
        skill.id, trigger=SkillScanTriggerType.AUTO, requested_by=_USER_ID, session=session
    )


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_upsert_skill_file_replaces_existing(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service
):
    skill = _make_skill(created_by_registry=True)
    skill.fileCount = 1
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)

    existing = MagicMock()
    existing.id = PydanticObjectId()
    existing.relativePath = "scripts/run.sh"
    existing.source = "registry-inline"
    existing.bytes = 5
    existing.save = AsyncMock()
    mock_skillfile_cls.find_one = AsyncMock(return_value=existing)
    mock_skillfile_cls.aggregate = MagicMock(return_value=_agg_query([{"count": 1, "otherTotal": 0}]))

    metadata, created = await SkillService(acl_service, user_service).upsert_skill_file(
        skill.id, "scripts/run.sh", SkillFileUpsertRequest(content="#!/bin/sh\nupdated\n"), _USER_ID
    )

    assert created is False
    assert metadata.relativePath == "scripts/run.sh"
    assert existing.body == b"#!/bin/sh\nupdated\n"
    assert existing.isBinary is False
    assert skill.fileCount == 1
    existing.save.assert_awaited_once()


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_upsert_skill_file_rejects_chat_skill(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service
):
    skill = _make_skill(created_by_registry=False)
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).upsert_skill_file(
            skill.id, "scripts/run.sh", SkillFileUpsertRequest(content="x"), _USER_ID
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_upsert_skill_file_rejects_non_inline_target(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service
):
    skill = _make_skill(created_by_registry=True)
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)

    chat_file = MagicMock()
    chat_file.relativePath = "scripts/run.sh"
    chat_file.source = "chat"
    chat_file.bytes = 5
    mock_skillfile_cls.find_one = AsyncMock(return_value=chat_file)

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).upsert_skill_file(
            skill.id, "scripts/run.sh", SkillFileUpsertRequest(content="x"), _USER_ID
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_upsert_skill_file_rejects_count_limit_for_new_file(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service
):
    from registry.constants import MAX_SKILL_FILE_COUNT

    skill = _make_skill(created_by_registry=True)
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)

    mock_skillfile_cls.find_one = AsyncMock(return_value=None)
    mock_skillfile_cls.aggregate = MagicMock(
        return_value=_agg_query([{"count": MAX_SKILL_FILE_COUNT, "otherTotal": 0}])
    )

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).upsert_skill_file(
            skill.id, "scripts/new.sh", SkillFileUpsertRequest(content="x"), _USER_ID
        )
    assert exc.value.status_code == 422
    assert str(MAX_SKILL_FILE_COUNT) in exc.value.detail


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_upsert_skill_file_rejects_total_size_limit(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service
):
    from registry.constants import MAX_SKILL_FILES_TOTAL_SIZE

    skill = _make_skill(created_by_registry=True)
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)

    existing = MagicMock()
    existing.relativePath = "scripts/run.sh"
    existing.source = "registry-inline"
    mock_skillfile_cls.find_one = AsyncMock(return_value=existing)
    # otherTotal already sits 1 byte under the cap; any non-empty replacement content pushes it over.
    mock_skillfile_cls.aggregate = MagicMock(
        return_value=_agg_query([{"count": 1, "otherTotal": MAX_SKILL_FILES_TOTAL_SIZE - 1}])
    )

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).upsert_skill_file(
            skill.id, "scripts/run.sh", SkillFileUpsertRequest(content="too big"), _USER_ID
        )
    assert exc.value.status_code == 422
    assert str(MAX_SKILL_FILES_TOTAL_SIZE) in exc.value.detail


@pytest.mark.asyncio
@patch("registry.services.skill_service.enqueue_skill_scan", new_callable=AsyncMock)
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_delete_skill_file_removes_file_and_updates_skill(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, mock_enqueue, acl_service, user_service
):
    skill = _make_skill(created_by_registry=True)
    skill.fileCount = 1
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    session = _configure_transaction(mock_mongodb)

    existing = MagicMock()
    existing.relativePath = "scripts/run.sh"
    existing.source = "registry-inline"
    existing.delete = AsyncMock()
    mock_skillfile_cls.find_one = AsyncMock(return_value=existing)
    remaining: list[MagicMock] = []
    mock_skillfile_cls.find = MagicMock(side_effect=lambda *a, **kw: _find_query(remaining))

    await SkillService(acl_service, user_service).delete_skill_file(skill.id, "scripts/run.sh", _USER_ID)

    existing.delete.assert_awaited_once_with(session=session)
    assert skill.fileCount == 0
    assert skill.version == 2
    mock_enqueue.assert_awaited_once_with(
        skill.id, trigger=SkillScanTriggerType.AUTO, requested_by=_USER_ID, session=session
    )


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_delete_skill_file_missing_returns_404(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service
):
    skill = _make_skill(created_by_registry=True)
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)
    mock_skillfile_cls.find_one = AsyncMock(return_value=None)

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).delete_skill_file(skill.id, "scripts/run.sh", _USER_ID)

    assert exc.value.status_code == 404


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_delete_skill_file_rejects_chat_skill(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service
):
    skill = _make_skill(created_by_registry=False)
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).delete_skill_file(skill.id, "scripts/run.sh", _USER_ID)

    assert exc.value.status_code == 409


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_delete_skill_file_rejects_non_inline_target(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service
):
    skill = _make_skill(created_by_registry=True)
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)

    chat_file = MagicMock()
    chat_file.relativePath = "scripts/run.sh"
    chat_file.source = "chat"
    mock_skillfile_cls.find_one = AsyncMock(return_value=chat_file)

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).delete_skill_file(skill.id, "scripts/run.sh", _USER_ID)

    assert exc.value.status_code == 409


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_upsert_skill_file_write_conflict_returns_409(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service, guarded_set_stub
):
    from pymongo.errors import OperationFailure

    skill = _make_skill(created_by_registry=True)
    skill.fileCount = 0
    guarded_set_stub.side_effect = OperationFailure("WriteConflict", code=112)
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)
    mock_skillfile_cls.find_one = AsyncMock(return_value=None)
    mock_skillfile_cls.aggregate = MagicMock(return_value=_agg_query([]))

    def _new_file(**kwargs):
        instance = MagicMock()
        instance.id = PydanticObjectId()
        instance.relativePath = kwargs["relativePath"]
        instance.bytes = kwargs["bytes"]
        instance.insert = AsyncMock()
        return instance

    mock_skillfile_cls.side_effect = _new_file

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).upsert_skill_file(
            skill.id, "scripts/run.sh", SkillFileUpsertRequest(content="x"), _USER_ID
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "concurrent_modification"
    assert "concurrent" in exc.value.detail["message"].lower()


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.Skill")
async def test_upsert_skill_file_missing_skill_returns_404(mock_skill_cls, mock_mongodb, acl_service, user_service):
    # Skill fetched INSIDE the transaction; concurrent delete before we enter surfaces as 404, not orphan.
    mock_skill_cls.find_one = AsyncMock(return_value=None)
    _configure_transaction(mock_mongodb)

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).upsert_skill_file(
            PydanticObjectId(), "scripts/run.sh", SkillFileUpsertRequest(content="x"), _USER_ID
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.Skill")
async def test_delete_skill_file_missing_skill_returns_404(mock_skill_cls, mock_mongodb, acl_service, user_service):
    # Skill fetched INSIDE the transaction; concurrent delete before we enter surfaces as 404, not orphan.
    mock_skill_cls.find_one = AsyncMock(return_value=None)
    _configure_transaction(mock_mongodb)

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).delete_skill_file(PydanticObjectId(), "scripts/run.sh", _USER_ID)

    assert exc.value.status_code == 404


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_delete_skill_file_write_conflict_returns_409(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service, guarded_set_stub
):
    from pymongo.errors import OperationFailure

    skill = _make_skill(created_by_registry=True)
    skill.fileCount = 1
    guarded_set_stub.side_effect = OperationFailure("WriteConflict", code=112)
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)

    existing = MagicMock()
    existing.relativePath = "scripts/run.sh"
    existing.source = "registry-inline"
    existing.delete = AsyncMock()
    mock_skillfile_cls.find_one = AsyncMock(return_value=existing)
    mock_skillfile_cls.find = MagicMock(side_effect=lambda *a, **kw: _find_query([]))

    with pytest.raises(HTTPException) as exc:
        await SkillService(acl_service, user_service).delete_skill_file(skill.id, "scripts/run.sh", _USER_ID)

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "concurrent_modification"
    assert "concurrent" in exc.value.detail["message"].lower()


# -----------------------------
# Transaction rollback: a mid-transaction failure must not leave partial state
# (asserted at the code level as "later steps in the same transaction body never ran";
# actually aborting the write is MongoDB's job once the exception leaves the `async with`
# transaction block, which these mocked-session unit tests cannot exercise directly).
# -----------------------------


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_create_skill_file_insert_failure_skips_acl_grant(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service
):
    from pymongo.errors import OperationFailure

    skill = _make_skill()
    skill.insert = AsyncMock()
    mock_skill_cls.return_value = skill
    mock_skill_cls.find_one = AsyncMock(return_value=None)
    _configure_transaction(mock_mongodb)
    mock_skillfile_cls.insert_many = AsyncMock(side_effect=OperationFailure("simulated failure"))

    data = SkillCreateRequest(
        name="test-skill",
        description="description",
        files=[SkillFileInput(relativePath="refs/guide.md", content="# Guide\n")],
    )

    with pytest.raises(OperationFailure):
        await SkillService(acl_service, user_service).create_skill(data, _USER_ID, "Token User")

    acl_service.grant_permission.assert_not_awaited()


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_upsert_skill_file_insert_failure_skips_skill_update(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service, guarded_set_stub
):
    skill = _make_skill(created_by_registry=True)
    skill.fileCount = 0
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)
    mock_skillfile_cls.find_one = AsyncMock(return_value=None)
    mock_skillfile_cls.aggregate = MagicMock(return_value=_agg_query([]))

    def _new_file(**kwargs):
        instance = MagicMock()
        instance.insert = AsyncMock(side_effect=RuntimeError("disk full"))
        return instance

    mock_skillfile_cls.side_effect = _new_file

    with pytest.raises(RuntimeError):
        await SkillService(acl_service, user_service).upsert_skill_file(
            skill.id, "scripts/run.sh", SkillFileUpsertRequest(content="x"), _USER_ID
        )

    guarded_set_stub.assert_not_awaited()


@pytest.mark.asyncio
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
@patch("registry.services.skill_service.Skill")
async def test_delete_skill_file_delete_failure_skips_skill_update(
    mock_skill_cls, mock_skillfile_cls, mock_mongodb, acl_service, user_service, guarded_set_stub
):
    skill = _make_skill(created_by_registry=True)
    skill.fileCount = 1
    mock_skill_cls.find_one = AsyncMock(return_value=skill)
    _configure_transaction(mock_mongodb)

    existing = MagicMock()
    existing.relativePath = "scripts/run.sh"
    existing.source = "registry-inline"
    existing.delete = AsyncMock(side_effect=RuntimeError("disk full"))
    mock_skillfile_cls.find_one = AsyncMock(return_value=existing)

    with pytest.raises(RuntimeError):
        await SkillService(acl_service, user_service).delete_skill_file(skill.id, "scripts/run.sh", _USER_ID)

    guarded_set_stub.assert_not_awaited()


# --- AS-1890: origin classification and resolution ---


def _make_external_skill(*, source_id="0000000000000000000000a1", owner="acme", repo="skills", ref="main"):
    skill = MagicMock()
    skill.id = PydanticObjectId()
    skill.source = SkillSource.GITHUB
    skill.createdByRegistry = True
    metadata = {"sourceId": source_id, "owner": owner, "repo": repo, "ref": ref}
    skill.sourceMetadata = {k: v for k, v in metadata.items() if v is not None}
    return skill


def _make_sync_source(source_id, display_name, *, status=SkillSyncSourceStatus.ACTIVE, deleted_at=None):
    source = MagicMock()
    source.id = PydanticObjectId(source_id)
    source.displayName = display_name
    source.status = status
    source.deletedAt = deleted_at
    return source


def _patch_sync_source_find(sources):
    query = MagicMock()
    query.to_list = AsyncMock(return_value=sources)
    find = MagicMock(return_value=query)
    return patch("registry.services.skill_service.SkillSyncSource.find", find), find


def test_build_origin_chat_when_not_created_by_registry():
    skill = _make_skill(created_by_registry=False)
    skill.source = SkillSource.GITHUB  # Chat can also write source=github
    origin = _build_skill_origin(skill, {})
    assert origin.kind == "chat"
    assert origin.provider is None


def test_build_origin_registry_when_inline():
    origin = _build_skill_origin(_make_skill(created_by_registry=True), {})
    assert origin.kind == "registry"
    assert origin.provider is None


def test_build_origin_external_provider_full_metadata():
    skill = _make_external_skill(source_id="0000000000000000000000a1")
    origin = _build_skill_origin(skill, {"0000000000000000000000a1": "Acme Skills"})
    assert origin.kind == "external_provider"
    assert origin.provider.id == "0000000000000000000000a1"
    assert origin.provider.name == "Acme Skills"
    assert origin.provider.type == SkillSource.GITHUB
    assert origin.provider.repo == "acme/skills"
    assert origin.provider.ref == "main"


def test_build_origin_external_name_none_when_unresolved():
    origin = _build_skill_origin(_make_external_skill(), {})
    assert origin.provider.name is None


@pytest.mark.parametrize(
    ("owner", "repo"),
    [(None, "skills"), ("acme", None), (None, None)],
)
def test_build_origin_external_repo_none_when_owner_or_repo_missing(owner, repo):
    skill = _make_external_skill(owner=owner, repo=repo)
    origin = _build_skill_origin(skill, {})
    assert origin.provider.repo is None


def test_build_origin_external_ref_none():
    skill = _make_external_skill(ref=None)
    origin = _build_skill_origin(skill, {})
    assert origin.provider.ref is None


def test_build_origin_external_missing_source_metadata_does_not_raise():
    skill = MagicMock()
    skill.source = SkillSource.GITHUB
    skill.createdByRegistry = True
    skill.sourceMetadata = None
    origin = _build_skill_origin(skill, {})
    assert origin.kind == "external_provider"
    assert origin.provider.id == ""
    assert origin.provider.repo is None
    assert origin.provider.ref is None


async def test_resolve_origins_no_query_when_no_external(acl_service, user_service):
    skills = [_make_skill(created_by_registry=True), _make_skill(created_by_registry=False)]
    patcher, find = _patch_sync_source_find([])
    with patcher:
        result = await SkillService(acl_service, user_service).resolve_origins(skills)
    find.assert_not_called()
    assert set(result) == {s.id for s in skills}
    assert result[skills[0].id].kind == "registry"
    assert result[skills[1].id].kind == "chat"


async def test_resolve_origins_single_query_dedups_providers(acl_service, user_service):
    id_a = "0000000000000000000000a1"
    id_b = "0000000000000000000000a2"
    skills = [
        _make_external_skill(source_id=id_a),
        _make_external_skill(source_id=id_a),  # duplicate provider
        _make_external_skill(source_id=id_b),
    ]
    sources = [_make_sync_source(id_a, "Alpha"), _make_sync_source(id_b, "Beta")]
    patcher, find = _patch_sync_source_find(sources)
    with patcher:
        result = await SkillService(acl_service, user_service).resolve_origins(skills)
    find.assert_called_once()
    queried_ids = find.call_args.args[0]["_id"]["$in"]
    assert len(queried_ids) == 2
    assert result[skills[0].id].provider.name == "Alpha"
    assert result[skills[2].id].provider.name == "Beta"


async def test_resolve_origins_deleting_source_still_resolves(acl_service, user_service):
    source_id = "0000000000000000000000a1"
    skill = _make_external_skill(source_id=source_id)
    source = _make_sync_source(source_id, "Deleting One", status=SkillSyncSourceStatus.DELETING)
    patcher, _ = _patch_sync_source_find([source])
    with patcher:
        result = await SkillService(acl_service, user_service).resolve_origins([skill])
    assert result[skill.id].provider.name == "Deleting One"


@pytest.mark.parametrize(
    "source",
    [
        _make_sync_source("0000000000000000000000a1", "Gone", status=SkillSyncSourceStatus.DELETED),
        _make_sync_source("0000000000000000000000a1", "Gone", deleted_at="2026-01-01T00:00:00Z"),
    ],
)
async def test_resolve_origins_deleted_source_name_none(acl_service, user_service, source):
    skill = _make_external_skill(source_id="0000000000000000000000a1")
    patcher, _ = _patch_sync_source_find([source])
    with patcher:
        result = await SkillService(acl_service, user_service).resolve_origins([skill])
    assert result[skill.id].provider.name is None


async def test_resolve_origins_invalid_object_id_skipped(acl_service, user_service):
    skill = _make_external_skill(source_id="not-an-object-id")
    patcher, find = _patch_sync_source_find([])
    with patcher:
        result = await SkillService(acl_service, user_service).resolve_origins([skill])
    find.assert_not_called()
    assert result[skill.id].kind == "external_provider"
    assert result[skill.id].provider.name is None


# -----------------------------
# enqueue_skill_scan / delete_skill_scan_state wiring
# -----------------------------


@pytest.mark.asyncio
@patch("registry.services.skill_service.enqueue_skill_scan", new_callable=AsyncMock)
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.Skill")
async def test_create_skill_enqueues_auto_scan(mock_skill_cls, mock_mongodb, mock_enqueue, acl_service, user_service):
    skill = _make_skill()
    skill.insert = AsyncMock()
    mock_skill_cls.return_value = skill
    mock_skill_cls.find_one = AsyncMock(return_value=None)
    session = _configure_transaction(mock_mongodb)

    await SkillService(acl_service, user_service).create_skill(
        SkillCreateRequest(name="test-skill", description="description"), _USER_ID, "Token User"
    )

    mock_enqueue.assert_awaited_once()
    assert mock_enqueue.await_args.args[0] == skill.id
    assert mock_enqueue.await_args.kwargs["trigger"] == SkillScanTriggerType.AUTO
    assert mock_enqueue.await_args.kwargs["requested_by"] == _USER_ID
    assert mock_enqueue.await_args.kwargs["session"] is session


@pytest.mark.asyncio
@patch("registry.services.skill_service.enqueue_skill_scan", new_callable=AsyncMock)
@patch("registry.services.skill_service.MongoDB")
async def test_update_skill_enqueues_auto_scan(mock_mongodb, mock_enqueue, acl_service, user_service):
    skill = _make_skill()
    session = _configure_transaction(mock_mongodb)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)
    service._list_skill_files = AsyncMock(return_value=[])

    await service.update_skill(skill.id, SkillUpdateRequest(description="Updated"), _USER_ID)

    mock_enqueue.assert_awaited_once()
    assert mock_enqueue.await_args.args[0] == skill.id
    assert mock_enqueue.await_args.kwargs["trigger"] == SkillScanTriggerType.AUTO
    assert mock_enqueue.await_args.kwargs["requested_by"] == _USER_ID
    assert mock_enqueue.await_args.kwargs["session"] is session


@pytest.mark.asyncio
@patch("registry.services.skill_service.enqueue_skill_scan", new_callable=AsyncMock)
@patch("registry.services.skill_service.MongoDB")
async def test_update_skill_write_conflict_returns_409(mock_mongodb, mock_enqueue, acl_service, user_service):
    # The in-transaction enqueue writes skill_scan_jobs; a concurrent heartbeat/manual scan aborts the
    # edit with a WriteConflict, which must surface as a retryable 409, not a generic 500.
    skill = _make_skill()
    _configure_transaction(mock_mongodb)
    mock_enqueue.side_effect = OperationFailure("WriteConflict", code=112)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)
    service._list_skill_files = AsyncMock(return_value=[])

    with pytest.raises(HTTPException) as exc:
        await service.update_skill(skill.id, SkillUpdateRequest(description="Updated"), _USER_ID)

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "concurrent_modification"
    assert "concurrent" in exc.value.detail["message"].lower()


@pytest.mark.asyncio
@patch("registry.services.skill_service.enqueue_skill_scan", new_callable=AsyncMock)
@patch("registry.services.skill_service.MongoDB")
async def test_update_skill_noop_does_not_enqueue(
    mock_mongodb, mock_enqueue, acl_service, user_service, guarded_set_stub
):
    skill = _make_skill()
    _configure_transaction(mock_mongodb)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)
    service._list_skill_files = AsyncMock(return_value=[])

    await service.update_skill(skill.id, SkillUpdateRequest(), _USER_ID)

    mock_enqueue.assert_not_awaited()
    guarded_set_stub.assert_not_awaited()


@pytest.mark.asyncio
@patch("registry.services.skill_service.enqueue_skill_scan", new_callable=AsyncMock)
async def test_toggle_skill_does_not_enqueue(mock_enqueue, acl_service, user_service):
    skill = _make_skill()
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)

    await service.toggle_skill(skill.id, False, _USER_ID)

    mock_enqueue.assert_not_awaited()


@pytest.mark.asyncio
@patch("registry.services.skill_service.delete_skill_scan_state", new_callable=AsyncMock)
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
async def test_delete_skill_deletes_scan_state(
    mock_skillfile_cls, mock_mongodb, mock_delete_state, acl_service, user_service
):
    skill = _make_skill()
    skill.delete = AsyncMock()
    session = _configure_transaction(mock_mongodb)
    delete_query = MagicMock()
    delete_query.delete = AsyncMock()
    mock_skillfile_cls.find.return_value = delete_query
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)

    await service.delete_skill(skill.id, _USER_ID)

    mock_delete_state.assert_awaited_once_with(skill.id, session=session)
    skill.delete.assert_awaited_once_with(session=session)


@pytest.mark.asyncio
@patch("registry.services.skill_service.delete_skill_scan_state", new_callable=AsyncMock)
@patch("registry.services.skill_service.MongoDB")
@patch("registry.services.skill_service.SkillFile")
async def test_delete_skill_write_conflict_returns_409(
    mock_skillfile_cls, mock_mongodb, mock_delete_state, acl_service, user_service
):
    # delete_skill_scan_state writes skill_scan_jobs; a concurrent heartbeat/manual scan aborts the
    # deletion with a WriteConflict, which must surface as a retryable 409, not a generic 500.
    from pymongo.errors import OperationFailure

    skill = _make_skill()
    _configure_transaction(mock_mongodb)
    delete_query = MagicMock()
    delete_query.delete = AsyncMock()
    mock_skillfile_cls.find.return_value = delete_query
    mock_delete_state.side_effect = OperationFailure("WriteConflict", code=112)
    service = SkillService(acl_service, user_service)
    service._get_existing_skill = AsyncMock(return_value=skill)

    with pytest.raises(HTTPException) as exc:
        await service.delete_skill(skill.id, _USER_ID)

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "concurrent_modification"
    assert "concurrent" in exc.value.detail["message"].lower()
