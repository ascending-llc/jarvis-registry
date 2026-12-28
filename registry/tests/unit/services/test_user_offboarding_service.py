"""Unit tests for UserOffboardingService."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from registry.services import user_offboarding_service as module
from registry.services.user_offboarding_service import (
    OffboardingInputError,
    OffboardingResult,
    SoleOwnedResourceRef,
    SoleOwnerConflictError,
    UserOffboardingService,
    _advance_updated_at,
)
from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.models import PrincipalType, ScheduleDisabledReason
from registry_pkgs.models.enums import RoleBits, WorkflowDirective, WorkflowRunStateMachine
from registry_pkgs.models.extended_access_role import RegistryResourceType

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

ACTOR_ID = PydanticObjectId("000000000000000000000001")
TARGET_ID = PydanticObjectId("000000000000000000000002")
TRANSFER_ID = PydanticObjectId("000000000000000000000003")
OTHER_USER_ID = PydanticObjectId("000000000000000000000004")
GROUP_ID = PydanticObjectId("000000000000000000000005")


def _acl_entry(
    *,
    principal_type: PrincipalType,
    principal_id: PydanticObjectId | None,
    resource_type: RegistryResourceType,
    resource_id: PydanticObjectId,
    perm_bits: int = RoleBits.OWNER,
    entry_id: PydanticObjectId | None = None,
    updated_at: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=entry_id or PydanticObjectId(),
        principalType=principal_type,
        principalId=principal_id,
        resourceType=resource_type,
        resourceId=resource_id,
        permBits=perm_bits,
        updatedAt=updated_at,
    )


class _AsyncCtx:
    def __init__(self, value=None) -> None:
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *_args):
        return False


def _find_cursor(items: list) -> MagicMock:
    cursor = MagicMock()
    cursor.to_list = AsyncMock(return_value=items)
    return cursor


def _wire_collections(
    monkeypatch: pytest.MonkeyPatch,
    *,
    acl_find_results: list[list[SimpleNamespace]] | None = None,
    runs: list[SimpleNamespace] | None = None,
    schedules_modified: int = 0,
    tokens_deleted: int = 0,
    keys_deleted: int = 0,
    acls_deleted: int = 0,
    witness_matched: int = 1,
    users_deleted: int = 1,
    transfer_user_exists: bool = True,
    call_log: list[str] | None = None,
) -> dict[str, MagicMock]:
    log = call_log if call_log is not None else []

    # Default to empty lists for both Step 1 and Step 4 ownership checks.
    acl_results_iter = iter(acl_find_results if acl_find_results is not None else [[], []])

    def _acl_find(query: dict, *, session=None):
        log.append("acl_find")
        return _find_cursor(next(acl_results_iter))

    acl_collection = MagicMock()

    async def _acl_update_one(query: dict, update: dict, *, session=None):
        log.append("acl_witness_update")
        return SimpleNamespace(matched_count=witness_matched, modified_count=witness_matched)

    async def _acl_delete_many(query: dict, *, session=None):
        log.append("acl_delete_many")
        return SimpleNamespace(deleted_count=acls_deleted)

    acl_collection.update_one = AsyncMock(side_effect=_acl_update_one)
    acl_collection.delete_many = AsyncMock(side_effect=_acl_delete_many)
    monkeypatch.setattr(module.RegistryAclEntry, "find", MagicMock(side_effect=_acl_find))
    monkeypatch.setattr(module.RegistryAclEntry, "get_pymongo_collection", MagicMock(return_value=acl_collection))

    mongo_session = MagicMock()
    mongo_session.start_transaction = AsyncMock(return_value=_AsyncCtx())
    mongo_client = MagicMock()
    mongo_client.start_session.return_value = _AsyncCtx(mongo_session)
    monkeypatch.setattr(module.MongoDB, "get_client", classmethod(lambda cls: mongo_client))

    def _run_find(query: dict):
        log.append("run_find")
        return _find_cursor(runs or [])

    run_find_mock = MagicMock(side_effect=_run_find)
    monkeypatch.setattr(module.WorkflowRun, "find", run_find_mock)

    schedule_collection = MagicMock()

    async def _schedule_update_many(query: dict, update: dict):
        log.append("schedule_update_many")
        return SimpleNamespace(modified_count=schedules_modified)

    schedule_collection.update_many = AsyncMock(side_effect=_schedule_update_many)
    monkeypatch.setattr(module.WorkflowSchedule, "get_pymongo_collection", MagicMock(return_value=schedule_collection))

    token_collection = MagicMock()

    async def _token_delete_many(query: dict):
        log.append("token_delete_many")
        return SimpleNamespace(deleted_count=tokens_deleted)

    token_collection.delete_many = AsyncMock(side_effect=_token_delete_many)
    monkeypatch.setattr(module.Token, "get_pymongo_collection", MagicMock(return_value=token_collection))

    key_collection = MagicMock()

    async def _key_delete_many(query: dict):
        log.append("key_delete_many")
        return SimpleNamespace(deleted_count=keys_deleted)

    key_collection.delete_many = AsyncMock(side_effect=_key_delete_many)
    monkeypatch.setattr(module.Key, "get_pymongo_collection", MagicMock(return_value=key_collection))

    user_collection = MagicMock()

    async def _user_delete_one(query: dict):
        log.append("user_delete_one")
        return SimpleNamespace(deleted_count=users_deleted)

    user_collection.delete_one = AsyncMock(side_effect=_user_delete_one)
    monkeypatch.setattr(module.User, "get_pymongo_collection", MagicMock(return_value=user_collection))
    user_get_mock = AsyncMock(return_value=SimpleNamespace(id=TRANSFER_ID) if transfer_user_exists else None)
    monkeypatch.setattr(module.User, "get", user_get_mock)

    return {
        "acl_find": module.RegistryAclEntry.find,
        "acl_collection": acl_collection,
        "mongo_session": mongo_session,
        "run_find": run_find_mock,
        "schedule_collection": schedule_collection,
        "token_collection": token_collection,
        "key_collection": key_collection,
        "user_collection": user_collection,
        "user_get": user_get_mock,
    }


def _make_service(call_log: list[str] | None = None) -> tuple[UserOffboardingService, dict[str, MagicMock]]:
    log = call_log if call_log is not None else []
    acl_service = MagicMock()

    async def _grant_permission(**kwargs):
        log.append("grant_permission")

    acl_service.grant_permission = AsyncMock(side_effect=_grant_permission)

    consent_service = MagicMock()

    async def _purge_user(uid: str) -> int:
        log.append("purge_user")
        return 2

    consent_service.purge_user = AsyncMock(side_effect=_purge_user)

    workflow_control = MagicMock()

    async def _send_cancel(wf_id: str, run_id: str):
        log.append("send_cancel")

    workflow_control.send_cancel = AsyncMock(side_effect=_send_cancel)

    service = UserOffboardingService(
        acl_service=acl_service,
        consent_management_service=consent_service,
        workflow_control_service=workflow_control,
    )
    return service, {
        "acl_service": acl_service,
        "consent_service": consent_service,
        "workflow_control": workflow_control,
    }


async def test_offboard_rejects_self_offboarding(monkeypatch: pytest.MonkeyPatch) -> None:
    mocks = _wire_collections(monkeypatch)
    service, deps = _make_service()

    with pytest.raises(OffboardingInputError, match="cannot offboard themselves"):
        await service.offboard_user(ACTOR_ID, actor_user_id=ACTOR_ID)

    mocks["acl_find"].assert_not_called()
    deps["workflow_control"].send_cancel.assert_not_awaited()


async def test_offboard_rejects_transfer_to_same_user(monkeypatch: pytest.MonkeyPatch) -> None:
    mocks = _wire_collections(monkeypatch)
    service, _ = _make_service()

    with pytest.raises(OffboardingInputError, match="transfer_to cannot be the user"):
        await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID, transfer_to=TARGET_ID)

    mocks["user_get"].assert_not_awaited()


async def test_offboard_rejects_missing_transfer_to_user(monkeypatch: pytest.MonkeyPatch) -> None:
    mocks = _wire_collections(monkeypatch, transfer_user_exists=False)
    service, _ = _make_service()

    with pytest.raises(OffboardingInputError, match="transfer_to user not found"):
        await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID, transfer_to=TRANSFER_ID)

    mocks["user_get"].assert_awaited_once_with(TRANSFER_ID)
    mocks["acl_find"].assert_not_called()


async def test_sole_owner_conflict_aborts_before_any_write(monkeypatch: pytest.MonkeyPatch) -> None:
    res_wf = PydanticObjectId("000000000000000000000012")
    res_mcp = PydanticObjectId("000000000000000000000011")
    res_co_user = PydanticObjectId("000000000000000000000013")
    res_co_group = PydanticObjectId("000000000000000000000014")

    target_owned = [
        _acl_entry(
            principal_type=PrincipalType.USER,
            principal_id=TARGET_ID,
            resource_type=RegistryResourceType.WORKFLOW,
            resource_id=res_wf,
        ),
        _acl_entry(
            principal_type=PrincipalType.USER,
            principal_id=TARGET_ID,
            resource_type=RegistryResourceType.MCP_SERVER,
            resource_id=res_mcp,
        ),
        _acl_entry(
            principal_type=PrincipalType.USER,
            principal_id=TARGET_ID,
            resource_type=RegistryResourceType.REMOTE_AGENT,
            resource_id=res_co_user,
        ),
        _acl_entry(
            principal_type=PrincipalType.USER,
            principal_id=TARGET_ID,
            resource_type=RegistryResourceType.SKILL,
            resource_id=res_co_group,
        ),
    ]
    # Co-owners: another user on res_co_user, a group on res_co_group, and only target itself on res_wf/res_mcp.
    other_owners = [
        target_owned[0],
        target_owned[1],
        _acl_entry(
            principal_type=PrincipalType.USER,
            principal_id=OTHER_USER_ID,
            resource_type=RegistryResourceType.REMOTE_AGENT,
            resource_id=res_co_user,
        ),
        _acl_entry(
            principal_type=PrincipalType.GROUP,
            principal_id=GROUP_ID,
            resource_type=RegistryResourceType.SKILL,
            resource_id=res_co_group,
        ),
    ]
    mocks = _wire_collections(monkeypatch, acl_find_results=[target_owned, other_owners])
    service, deps = _make_service()

    with pytest.raises(SoleOwnerConflictError) as exc_info:
        await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID)

    # Sorted deterministically by (resource_type, resource_id).
    assert exc_info.value.resources == [
        SoleOwnedResourceRef(RegistryResourceType.MCP_SERVER, res_mcp),
        SoleOwnedResourceRef(RegistryResourceType.WORKFLOW, res_wf),
    ]
    # Verify batched second query excludes PUBLIC and checks OWNER bits.
    assert mocks["acl_find"].call_count == 2
    second_query = mocks["acl_find"].call_args_list[1].args[0]
    assert second_query["permBits"] == RoleBits.OWNER
    assert second_query["principalType"] == {"$ne": PrincipalType.PUBLIC.value}
    assert len(second_query["$or"]) == 4
    # Zero writes performed anywhere.
    mocks["run_find"].assert_not_called()
    deps["workflow_control"].send_cancel.assert_not_awaited()
    mocks["schedule_collection"].update_many.assert_not_awaited()
    mocks["token_collection"].delete_many.assert_not_awaited()
    mocks["key_collection"].delete_many.assert_not_awaited()
    deps["consent_service"].purge_user.assert_not_awaited()
    deps["acl_service"].grant_permission.assert_not_awaited()
    mocks["acl_collection"].delete_many.assert_not_awaited()
    mocks["user_collection"].delete_one.assert_not_awaited()


async def test_full_cascade_order_exact_filters_and_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    call_log: list[str] = []
    res_mcp = PydanticObjectId("000000000000000000000021")
    wf_id = PydanticObjectId("000000000000000000000030")
    run_id = PydanticObjectId("000000000000000000000031")

    owned = [
        _acl_entry(
            principal_type=PrincipalType.USER,
            principal_id=TARGET_ID,
            resource_type=RegistryResourceType.MCP_SERVER,
            resource_id=res_mcp,
        )
    ]
    mocks = _wire_collections(
        monkeypatch,
        # Step 1 (2 queries) + Step 4 transactional revalidation (2 queries)
        acl_find_results=[owned, owned, owned, owned],
        runs=[SimpleNamespace(id=run_id, workflow_definition_id=wf_id)],
        schedules_modified=2,
        tokens_deleted=3,
        keys_deleted=1,
        acls_deleted=5,
        users_deleted=1,
        call_log=call_log,
    )
    service, deps = _make_service(call_log=call_log)

    result = await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID, transfer_to=TRANSFER_ID)

    assert result == OffboardingResult(
        runs_cancelled=1,
        schedules_disabled=2,
        tokens_deleted=3,
        keys_deleted=1,
        consent_clients_revoked=2,
        ownerships_transferred=1,
        acl_entries_deleted=5,
        user_deleted=True,
    )

    # Exact cascade order: sole-owner check -> stop execution -> revoke credentials ->
    # transactional revalidate + transfer + delete ACL -> delete user last.
    assert call_log == [
        "acl_find",
        "acl_find",
        "schedule_update_many",
        "run_find",
        "send_cancel",
        "token_delete_many",
        "key_delete_many",
        "purge_user",
        "acl_find",
        "acl_find",
        "grant_permission",
        "acl_delete_many",
        "user_delete_one",
    ]

    # Exact MongoDB filters (guard against cross-user wipes).
    run_query = mocks["run_find"].call_args.args[0]
    assert run_query["triggering_user_id"] == str(TARGET_ID)
    assert set(run_query["status"]["$in"]) == {s.value for s in WorkflowRunStateMachine.ACTIVE_STATUSES}
    assert run_query["pending_directive"] == {"$ne": WorkflowDirective.CANCEL.value}
    deps["workflow_control"].send_cancel.assert_awaited_once_with(str(wf_id), str(run_id))

    sched_filter, sched_update = mocks["schedule_collection"].update_many.call_args.args
    assert sched_filter == {"run_as_user_id": TARGET_ID, "enabled": True}
    sched_set = sched_update["$set"]
    assert sched_set["enabled"] is False
    assert sched_set["next_run_at"] is None
    assert sched_set["locked_until"] is None
    assert sched_set["lease_token"] is None
    assert sched_set["disabled_reason"] == ScheduleDisabledReason.USER_OFFBOARDED.value
    assert sched_set["updated_at"] is not None

    mocks["token_collection"].delete_many.assert_awaited_once_with({"userId": TARGET_ID})
    mocks["key_collection"].delete_many.assert_awaited_once_with({"userId": TARGET_ID})
    deps["consent_service"].purge_user.assert_awaited_once_with(str(TARGET_ID))
    deps["acl_service"].grant_permission.assert_awaited_once_with(
        principal_type=PrincipalType.USER.value,
        principal_id=TRANSFER_ID,
        resource_type=RegistryResourceType.MCP_SERVER.value,
        resource_id=res_mcp,
        perm_bits=RoleBits.OWNER,
        session=mocks["mongo_session"],
    )
    mocks["acl_collection"].delete_many.assert_awaited_once_with(
        {"principalType": PrincipalType.USER.value, "principalId": TARGET_ID},
        session=mocks["mongo_session"],
    )
    mocks["user_collection"].delete_one.assert_awaited_once_with({"_id": TARGET_ID})


@pytest.mark.parametrize("status_code", [400, 404, 409])
async def test_tolerates_concurrent_run_cancel_errors(monkeypatch: pytest.MonkeyPatch, status_code: int) -> None:
    wf_id = PydanticObjectId("000000000000000000000030")
    run_1 = SimpleNamespace(id=PydanticObjectId("000000000000000000000031"), workflow_definition_id=wf_id)
    run_2 = SimpleNamespace(id=PydanticObjectId("000000000000000000000032"), workflow_definition_id=wf_id)
    _wire_collections(monkeypatch, runs=[run_1, run_2])
    service, deps = _make_service()
    deps["workflow_control"].send_cancel = AsyncMock(
        side_effect=[HTTPException(status_code=status_code, detail="race"), None]
    )

    result = await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID)

    assert result.runs_cancelled == 1
    assert result.user_deleted is True


async def test_unexpected_http_error_from_send_cancel_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    wf_id = PydanticObjectId("000000000000000000000030")
    run_1 = SimpleNamespace(id=PydanticObjectId("000000000000000000000031"), workflow_definition_id=wf_id)
    mocks = _wire_collections(monkeypatch, runs=[run_1])
    service, deps = _make_service()
    deps["workflow_control"].send_cancel = AsyncMock(side_effect=HTTPException(status_code=503, detail="shutting down"))

    with pytest.raises(HTTPException) as exc_info:
        await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID)

    assert exc_info.value.status_code == 503
    mocks["user_collection"].delete_one.assert_not_awaited()


async def test_idempotent_second_call_returns_zero_counts_and_user_deleted_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire_collections(monkeypatch, users_deleted=0)
    service, deps = _make_service()
    deps["consent_service"].purge_user = AsyncMock(return_value=0)

    result = await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID)

    assert result == OffboardingResult(
        runs_cancelled=0,
        schedules_disabled=0,
        tokens_deleted=0,
        keys_deleted=0,
        consent_clients_revoked=0,
        ownerships_transferred=0,
        acl_entries_deleted=0,
        user_deleted=False,
    )


async def test_retry_after_partial_failure_completes_remaining_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    # First attempt fails at step 3 (purge_user raises), leaving steps 4 and 5 undone.
    mocks_1 = _wire_collections(monkeypatch, tokens_deleted=2, keys_deleted=1, acls_deleted=4, users_deleted=1)
    service, deps = _make_service()
    deps["consent_service"].purge_user = AsyncMock(side_effect=RuntimeError("redis down"))

    with pytest.raises(RuntimeError, match="redis down"):
        await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID)

    mocks_1["acl_collection"].delete_many.assert_not_awaited()
    mocks_1["user_collection"].delete_one.assert_not_awaited()

    # Retry succeeds and finishes steps 3b, 4, and 5.
    mocks_2 = _wire_collections(monkeypatch, tokens_deleted=0, keys_deleted=0, acls_deleted=4, users_deleted=1)
    deps["consent_service"].purge_user = AsyncMock(return_value=1)

    result = await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID)

    assert result == OffboardingResult(
        runs_cancelled=0,
        schedules_disabled=0,
        tokens_deleted=0,
        keys_deleted=0,
        consent_clients_revoked=1,
        ownerships_transferred=0,
        acl_entries_deleted=4,
        user_deleted=True,
    )
    mocks_2["acl_collection"].delete_many.assert_awaited_once()
    mocks_2["user_collection"].delete_one.assert_awaited_once()


async def test_step4_revalidates_ownership_in_transaction_and_aborts_if_coowner_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the co-owner is removed between Step 1 and Step 4, Step 4 aborts with 409 instead of orphaning the resource."""
    res_wf = PydanticObjectId("000000000000000000000041")
    target_entry = _acl_entry(
        principal_type=PrincipalType.USER,
        principal_id=TARGET_ID,
        resource_type=RegistryResourceType.WORKFLOW,
        resource_id=res_wf,
    )
    other_entry = _acl_entry(
        principal_type=PrincipalType.USER,
        principal_id=OTHER_USER_ID,
        resource_type=RegistryResourceType.WORKFLOW,
        resource_id=res_wf,
    )
    # Step 1 sees co-owner; by Step 4's transaction, only target remains as owner.
    mocks = _wire_collections(
        monkeypatch,
        acl_find_results=[
            [target_entry],
            [target_entry, other_entry],
            [target_entry],
            [target_entry],
        ],
    )
    service, _ = _make_service()

    with pytest.raises(SoleOwnerConflictError) as exc_info:
        await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID)

    assert exc_info.value.resources == [SoleOwnedResourceRef(RegistryResourceType.WORKFLOW, res_wf)]
    mocks["acl_collection"].delete_many.assert_not_awaited()
    mocks["user_collection"].delete_one.assert_not_awaited()


async def test_step4_fences_coowner_witness_entry_before_deleting_acls(monkeypatch: pytest.MonkeyPatch) -> None:
    """For co-owned resources, Step 4 touches a surviving OWNER entry inside the transaction before deleting target ACLs."""
    call_log: list[str] = []
    res_wf = PydanticObjectId("000000000000000000000042")
    target_entry = _acl_entry(
        principal_type=PrincipalType.USER,
        principal_id=TARGET_ID,
        resource_type=RegistryResourceType.WORKFLOW,
        resource_id=res_wf,
    )
    witness_entry = _acl_entry(
        entry_id=PydanticObjectId("000000000000000000000051"),
        principal_type=PrincipalType.USER,
        principal_id=OTHER_USER_ID,
        resource_type=RegistryResourceType.WORKFLOW,
        resource_id=res_wf,
        updated_at=datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC),
    )
    mocks = _wire_collections(
        monkeypatch,
        acl_find_results=[
            [target_entry],
            [target_entry, witness_entry],
            [target_entry],
            [target_entry, witness_entry],
        ],
        acls_deleted=1,
        call_log=call_log,
    )
    service, _ = _make_service(call_log=call_log)

    result = await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID)

    assert result.acl_entries_deleted == 1
    assert call_log.index("acl_witness_update") < call_log.index("acl_delete_many")
    mocks["acl_collection"].update_one.assert_awaited_once()
    witness_filter, witness_update = mocks["acl_collection"].update_one.await_args.args
    assert witness_filter == {"_id": witness_entry.id, "permBits": RoleBits.OWNER}
    assert witness_update["$set"]["updatedAt"] > witness_entry.updatedAt
    assert mocks["acl_collection"].update_one.await_args.kwargs["session"] is mocks["mongo_session"]


async def test_step4_raises_concurrent_modification_when_witness_vanishes(monkeypatch: pytest.MonkeyPatch) -> None:
    res_wf = PydanticObjectId("000000000000000000000043")
    target_entry = _acl_entry(
        principal_type=PrincipalType.USER,
        principal_id=TARGET_ID,
        resource_type=RegistryResourceType.WORKFLOW,
        resource_id=res_wf,
    )
    witness_entry = _acl_entry(
        entry_id=PydanticObjectId("000000000000000000000052"),
        principal_type=PrincipalType.USER,
        principal_id=OTHER_USER_ID,
        resource_type=RegistryResourceType.WORKFLOW,
        resource_id=res_wf,
    )
    mocks = _wire_collections(
        monkeypatch,
        acl_find_results=[
            [target_entry],
            [target_entry, witness_entry],
            [target_entry],
            [target_entry, witness_entry],
        ],
        witness_matched=0,
    )
    service, _ = _make_service()

    with pytest.raises(ConcurrentModificationException):
        await service.offboard_user(TARGET_ID, actor_user_id=ACTOR_ID)

    mocks["acl_collection"].delete_many.assert_not_awaited()
    mocks["user_collection"].delete_one.assert_not_awaited()


async def test_advance_updated_at_strictly_advances_bson_millisecond() -> None:
    base = datetime(2026, 12, 21, 10, 0, 0, 123000, tzinfo=UTC)
    same_ms = datetime(2026, 12, 21, 10, 0, 0, 123456, tzinfo=UTC)
    assert _advance_updated_at(base, same_ms) == base + timedelta(milliseconds=1)
    assert _advance_updated_at(base.replace(tzinfo=None), same_ms) == base + timedelta(milliseconds=1)
    assert _advance_updated_at(None, same_ms) == same_ms
