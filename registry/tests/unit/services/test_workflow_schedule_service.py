from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from registry.schemas.acl_schema import ResourcePermissions
from registry.schemas.workflow_schedule_schemas import ScheduleCreateRequest, ScheduleUpdateRequest
from registry.services import workflow_schedule_service
from registry.services.workflow_schedule_service import ScheduleAccess, WorkflowScheduleService
from registry_pkgs.models import ScheduleDisabledReason
from registry_pkgs.workflows.run_access import RunAccessDenialReason, RunAccessDeniedError
from registry_pkgs.workflows.schedule_repository import WorkflowScheduleRepository
from registry_pkgs.workflows.versions import PreparedWorkflowRunDefinition, WorkflowVersionNotFoundError


class _AsyncContext:
    def __init__(self, value=None) -> None:
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *_args):
        return False


class _Session:
    async def start_transaction(self):
        return _AsyncContext()


def _patch_transaction(monkeypatch: pytest.MonkeyPatch) -> _Session:
    session = _Session()
    client = SimpleNamespace(start_session=lambda: _AsyncContext(session))
    monkeypatch.setattr(workflow_schedule_service.MongoDB, "get_client", lambda: client)
    return session


def _access(schedule: SimpleNamespace) -> ScheduleAccess:
    return ScheduleAccess(
        schedule=schedule,
        permissions=ResourcePermissions(VIEW=True, EDIT=True, DELETE=True, SHARE=False),
    )


def _service(
    acl_service: AsyncMock,
    schedule_repository: AsyncMock | None = None,
) -> WorkflowScheduleService:
    repository = schedule_repository or AsyncMock(spec=WorkflowScheduleRepository)
    return WorkflowScheduleService(
        acl_service=acl_service,
        schedule_repository=repository,
    )


@pytest.mark.asyncio
async def test_create_schedule_grants_owner_in_same_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _patch_transaction(monkeypatch)
    workflow_id = PydanticObjectId()
    user_id = PydanticObjectId()
    acl_service = AsyncMock()
    service = _service(acl_service)
    workflow = SimpleNamespace(id=workflow_id, enabled=True, version=2)
    service._require_workflow_permission = AsyncMock(return_value=workflow)
    monkeypatch.setattr(
        workflow_schedule_service,
        "resolve_workflow_version",
        AsyncMock(return_value=PreparedWorkflowRunDefinition(workflow_id, workflow, {}, 2)),
    )
    monkeypatch.setattr(workflow_schedule_service, "check_run_principal_access", AsyncMock())
    service._lookup_usernames = AsyncMock(return_value={user_id: "alice"})

    class _FakeSchedule:
        def __init__(self, **kwargs) -> None:
            self.id = PydanticObjectId()
            self.insert = AsyncMock()
            for key, value in kwargs.items():
                setattr(self, key, value)

    monkeypatch.setattr(workflow_schedule_service, "WorkflowSchedule", _FakeSchedule)

    access = await service.create_schedule(
        str(workflow_id),
        ScheduleCreateRequest(workflow_version=2, cron_expression="0 2 * * *"),
        str(user_id),
    )

    access.schedule.insert.assert_awaited_once_with(session=session)
    assert access.schedule.workflow_version == 2
    assert access.schedule.run_as_user_id == user_id
    assert access.run_as_username == "alice"
    acl_service.grant_permission.assert_awaited_once()
    assert acl_service.grant_permission.await_args.kwargs["session"] is session
    assert acl_service.grant_permission.await_args.kwargs["resource_id"] == access.schedule.id
    assert access.permissions == ResourcePermissions(VIEW=True, EDIT=True, DELETE=True, SHARE=True)


@pytest.mark.asyncio
async def test_authorized_loader_checks_parent_and_child_acl(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = _schedule()
    permissions = ResourcePermissions(VIEW=True)
    acl_service = AsyncMock()
    acl_service.check_user_permission.return_value = permissions
    service = _service(acl_service)
    service._require_workflow_permission = AsyncMock(return_value=SimpleNamespace(enabled=True))
    service._load_schedule = AsyncMock(return_value=schedule)

    access = await service._load_authorized_schedule(
        str(schedule.workflow_definition_id),
        str(schedule.id),
        str(schedule.created_by),
        workflow_permission="VIEW",
        schedule_permission="VIEW",
    )

    assert access == ScheduleAccess(schedule=schedule, permissions=permissions)
    service._require_workflow_permission.assert_awaited_once()
    assert service._require_workflow_permission.await_args.args[2] == "VIEW"
    acl_service.check_user_permission.assert_awaited_once()
    assert acl_service.check_user_permission.await_args.kwargs["required_permission"] == "VIEW"


@pytest.mark.asyncio
async def test_list_schedules_filters_by_child_schedule_acl(monkeypatch: pytest.MonkeyPatch) -> None:
    visible = _schedule()
    hidden = _schedule()
    hidden.workflow_definition_id = visible.workflow_definition_id
    user_id = visible.created_by
    acl_service = AsyncMock()
    acl_service.get_accessible_resource_ids.return_value = [str(visible.id), str(hidden.id)]
    acl_service.get_user_permissions_for_resources.return_value = {
        visible.id: ResourcePermissions(VIEW=True),
        hidden.id: ResourcePermissions(EDIT=True),
    }
    service = _service(acl_service)
    service._require_workflow_permission = AsyncMock(return_value=SimpleNamespace(enabled=True))

    class _Query:
        def sort(self, *_args):
            return self

        async def to_list(self):
            return [visible, hidden]

    monkeypatch.setattr(workflow_schedule_service.WorkflowSchedule, "find", lambda *_args: _Query())
    service._lookup_usernames = AsyncMock(return_value={visible.run_as_user_id: "alice"})

    result = await service.list_schedules(str(visible.workflow_definition_id), str(user_id))

    assert result == [
        ScheduleAccess(schedule=visible, permissions=ResourcePermissions(VIEW=True), run_as_username="alice")
    ]
    acl_service.get_user_permissions_for_resources.assert_awaited_once()


def _schedule(
    *,
    enabled: bool = False,
    workflow_version: int | None = 1,
    disabled_reason: ScheduleDisabledReason | None = None,
) -> SimpleNamespace:
    creator = PydanticObjectId()
    return SimpleNamespace(
        id=PydanticObjectId(),
        workflow_definition_id=PydanticObjectId(),
        workflow_version=workflow_version,
        run_as_user_id=creator,
        cron_expression="0 2 * * *",
        timezone="UTC",
        initial_input=None,
        enabled=enabled,
        disabled_reason=disabled_reason,
        created_by=creator,
        created_at=None,
        next_run_at=None,
        locked_until=None,
        save=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_get_schedule_reuses_authorized_loader() -> None:
    schedule = _schedule()
    service = _service(AsyncMock())
    access = _access(schedule)
    service._load_authorized_schedule = AsyncMock(return_value=access)
    service._lookup_usernames = AsyncMock(return_value={schedule.run_as_user_id: "alice"})

    result = await service.get_schedule(
        str(schedule.workflow_definition_id),
        str(schedule.id),
        str(schedule.created_by),
    )

    assert result == ScheduleAccess(schedule=schedule, permissions=access.permissions, run_as_username="alice")
    service._load_authorized_schedule.assert_awaited_once_with(
        str(schedule.workflow_definition_id),
        str(schedule.id),
        str(schedule.created_by),
        workflow_permission="VIEW",
        schedule_permission="VIEW",
    )


@pytest.mark.asyncio
async def test_update_schedule_rejects_explicit_null_cron(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = _schedule()
    _patch_transaction(monkeypatch)
    service = _service(AsyncMock())
    service._load_authorized_schedule = AsyncMock(return_value=_access(schedule))

    with pytest.raises(HTTPException) as exc_info:
        await service.update_schedule(
            str(schedule.workflow_definition_id),
            str(schedule.id),
            ScheduleUpdateRequest(cron_expression=None),
            str(schedule.created_by),
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == {
        "error": "invalid_parameter",
        "message": "cron_expression cannot be null",
    }


@pytest.mark.asyncio
async def test_update_enabled_schedule_recalculates_next_run(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = _schedule(enabled=True)
    _patch_transaction(monkeypatch)
    repository = AsyncMock(spec=WorkflowScheduleRepository)
    service = _service(AsyncMock(), repository)
    service._load_authorized_schedule = AsyncMock(return_value=_access(schedule))
    service._lookup_usernames = AsyncMock(return_value={})
    expected_next_run = object()
    monkeypatch.setattr(
        "registry.services.workflow_schedule_service.calculate_next_run_at",
        lambda *_args: expected_next_run,
    )

    async def _update_schedule(_schedule_id, _workflow_id, updates, _session):
        for key, value in updates.items():
            setattr(schedule, key, value)
        return schedule

    repository.update_schedule.side_effect = _update_schedule

    updated = await service.update_schedule(
        str(schedule.workflow_definition_id),
        str(schedule.id),
        ScheduleUpdateRequest(cron_expression="15 2 * * *"),
        str(schedule.created_by),
    )

    assert updated.schedule.cron_expression == "15 2 * * *"
    assert updated.schedule.next_run_at is expected_next_run
    update = repository.update_schedule.await_args.args[2]
    assert "locked_until" not in update
    assert "last_run_status" not in update


@pytest.mark.asyncio
async def test_disabling_schedule_clears_next_run_and_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = _schedule(enabled=True)
    schedule.next_run_at = object()
    schedule.locked_until = object()
    schedule.lease_token = "lease-1"
    _patch_transaction(monkeypatch)
    repository = AsyncMock(spec=WorkflowScheduleRepository)
    service = _service(AsyncMock(), repository)
    service._load_authorized_schedule = AsyncMock(return_value=_access(schedule))
    service._lookup_usernames = AsyncMock(return_value={})

    async def _update_schedule(_schedule_id, _workflow_id, updates, _session):
        for key, value in updates.items():
            setattr(schedule, key, value)
        return schedule

    repository.update_schedule.side_effect = _update_schedule
    original_run_as = schedule.run_as_user_id

    # A different user disables it: disabling must never rebind the run-as user.
    updated = await service.toggle_schedule(
        str(schedule.workflow_definition_id),
        str(schedule.id),
        False,
        str(PydanticObjectId()),
    )

    assert updated.schedule.enabled is False
    assert updated.schedule.next_run_at is None
    assert updated.schedule.locked_until is None
    assert updated.schedule.lease_token is None
    assert "run_as_user_id" not in repository.update_schedule.await_args.args[2]
    assert updated.schedule.run_as_user_id == original_run_as


@pytest.mark.asyncio
async def test_delete_schedule_rolls_back_when_acl_cleanup_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = _schedule()
    session = _patch_transaction(monkeypatch)
    acl_service = AsyncMock()
    acl_service.delete_acl_entries_for_resource.return_value = 0
    service = _service(acl_service)
    service._load_authorized_schedule = AsyncMock(return_value=_access(schedule))
    schedule.delete = AsyncMock()

    with pytest.raises(RuntimeError, match="ACL cleanup failed"):
        await service.delete_schedule(
            str(schedule.workflow_definition_id),
            str(schedule.id),
            str(schedule.created_by),
        )

    schedule.delete.assert_awaited_once_with(session=session)
    acl_service.delete_acl_entries_for_resource.assert_awaited_once_with(
        resource_type="workflowSchedule",
        resource_id=schedule.id,
        session=session,
    )


@pytest.mark.asyncio
async def test_update_schedule_skips_next_run_recalc_when_cron_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Updating fields other than cron/timezone must NOT recalculate next_run_at."""
    schedule = _schedule(enabled=True)
    schedule.initial_input = {"old": True}
    _patch_transaction(monkeypatch)
    repository = AsyncMock(spec=WorkflowScheduleRepository)
    repository.update_schedule.return_value = schedule
    service = _service(AsyncMock(), repository)
    service._load_authorized_schedule = AsyncMock(return_value=_access(schedule))
    service._lookup_usernames = AsyncMock(return_value={})
    workflow = SimpleNamespace(id=schedule.workflow_definition_id, enabled=True, version=1)
    monkeypatch.setattr(workflow_schedule_service.WorkflowDefinition, "get", AsyncMock(return_value=workflow))
    monkeypatch.setattr(
        workflow_schedule_service,
        "resolve_workflow_version",
        AsyncMock(return_value=PreparedWorkflowRunDefinition(workflow.id, workflow, {}, 1)),
    )
    monkeypatch.setattr(workflow_schedule_service, "check_run_principal_access", AsyncMock())

    recalc_called = []
    monkeypatch.setattr(
        "registry.services.workflow_schedule_service.calculate_next_run_at",
        lambda *_args: recalc_called.append(True) or object(),
    )

    await service.update_schedule(
        str(schedule.workflow_definition_id),
        str(schedule.id),
        ScheduleUpdateRequest(initial_input={"new": True}),
        str(schedule.created_by),
    )

    assert recalc_called == [], "next_run_at should not be recalculated when cron/timezone unchanged"
    update_set = repository.update_schedule.await_args.args[2]
    assert "next_run_at" not in update_set
    assert update_set["run_as_user_id"] == schedule.created_by


@pytest.mark.asyncio
async def test_toggle_schedule_idempotent_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Toggling to the current state must return without DB update."""
    schedule = _schedule(enabled=False)
    _patch_transaction(monkeypatch)
    repository = AsyncMock(spec=WorkflowScheduleRepository)
    service = _service(AsyncMock(), repository)
    service._load_authorized_schedule = AsyncMock(return_value=_access(schedule))
    service._lookup_usernames = AsyncMock(return_value={})

    result = await service.toggle_schedule(
        str(schedule.workflow_definition_id),
        str(schedule.id),
        False,
        str(schedule.created_by),
    )

    assert result.schedule is schedule
    repository.update_schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_schedule_rejects_missing_version_and_denied_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transaction(monkeypatch)
    workflow_id = PydanticObjectId()
    user_id = PydanticObjectId()
    service = _service(AsyncMock())
    workflow = SimpleNamespace(id=workflow_id, enabled=True, version=2)
    service._require_workflow_permission = AsyncMock(return_value=workflow)

    monkeypatch.setattr(
        workflow_schedule_service,
        "resolve_workflow_version",
        AsyncMock(side_effect=WorkflowVersionNotFoundError("not found")),
    )
    with pytest.raises(HTTPException) as missing_exc:
        await service.create_schedule(
            str(workflow_id),
            ScheduleCreateRequest(workflow_version=99, cron_expression="0 2 * * *"),
            str(user_id),
        )
    assert missing_exc.value.status_code == 422

    monkeypatch.setattr(
        workflow_schedule_service,
        "resolve_workflow_version",
        AsyncMock(return_value=PreparedWorkflowRunDefinition(workflow_id, workflow, {}, 2)),
    )
    monkeypatch.setattr(
        workflow_schedule_service,
        "check_run_principal_access",
        AsyncMock(
            side_effect=RunAccessDeniedError(
                "You do not have VIEW permission on executor: 'secret-mcp'",
                reason=RunAccessDenialReason.EXECUTOR,
                key="secret-mcp",
            )
        ),
    )
    with pytest.raises(HTTPException) as denied_exc:
        await service.create_schedule(
            str(workflow_id),
            ScheduleCreateRequest(workflow_version=2, cron_expression="0 2 * * *"),
            str(user_id),
        )
    assert denied_exc.value.status_code == 403
    assert "secret-mcp" in denied_exc.value.detail["message"]

    monkeypatch.setattr(
        workflow_schedule_service,
        "check_run_principal_access",
        AsyncMock(side_effect=RuntimeError("ACL outage")),
    )
    with pytest.raises(HTTPException) as outage_exc:
        await service.create_schedule(
            str(workflow_id),
            ScheduleCreateRequest(workflow_version=2, cron_expression="0 2 * * *"),
            str(user_id),
        )
    assert outage_exc.value.status_code == 503


@pytest.mark.asyncio
async def test_update_schedule_rebinding_rules_and_null_or_unpinned_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transaction(monkeypatch)
    repository = AsyncMock(spec=WorkflowScheduleRepository)
    service = _service(AsyncMock(), repository)
    service._lookup_usernames = AsyncMock(return_value={})
    caller = PydanticObjectId()

    # 1. Explicit workflow_version: null -> 422
    schedule = _schedule(workflow_version=2)
    service._load_authorized_schedule = AsyncMock(return_value=_access(schedule))
    with pytest.raises(HTTPException) as null_exc:
        await service.update_schedule(
            str(schedule.workflow_definition_id),
            str(schedule.id),
            ScheduleUpdateRequest(workflow_version=None),
            str(caller),
        )
    assert null_exc.value.status_code == 422

    # 2. Cron-only change does NOT rebind run_as_user_id
    repository.update_schedule.return_value = schedule
    await service.update_schedule(
        str(schedule.workflow_definition_id),
        str(schedule.id),
        ScheduleUpdateRequest(timezone="Asia/Shanghai"),
        str(caller),
    )
    assert "run_as_user_id" not in repository.update_schedule.await_args.args[2]

    # 3. Rollback to older version (2 -> 1) rebinds run_as_user_id to caller
    workflow = SimpleNamespace(id=schedule.workflow_definition_id, enabled=True, version=2)
    monkeypatch.setattr(workflow_schedule_service.WorkflowDefinition, "get", AsyncMock(return_value=workflow))
    monkeypatch.setattr(
        workflow_schedule_service,
        "resolve_workflow_version",
        AsyncMock(return_value=PreparedWorkflowRunDefinition(workflow.id, workflow, {}, 1)),
    )
    monkeypatch.setattr(workflow_schedule_service, "check_run_principal_access", AsyncMock())
    await service.update_schedule(
        str(schedule.workflow_definition_id),
        str(schedule.id),
        ScheduleUpdateRequest(workflow_version=1),
        str(caller),
    )
    update_payload = repository.update_schedule.await_args.args[2]
    assert update_payload["workflow_version"] == 1
    assert update_payload["run_as_user_id"] == caller

    # 4. initial_input change on unpinned schedule without workflow_version -> 409
    unpinned = _schedule(workflow_version=None)
    service._load_authorized_schedule = AsyncMock(return_value=_access(unpinned))
    with pytest.raises(HTTPException) as conflict_exc:
        await service.update_schedule(
            str(unpinned.workflow_definition_id),
            str(unpinned.id),
            ScheduleUpdateRequest(initial_input={"x": 1}),
            str(caller),
        )
    assert conflict_exc.value.status_code == 409


@pytest.mark.asyncio
async def test_toggle_schedule_enabling_rebinds_and_blocks_unpinned(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transaction(monkeypatch)
    repository = AsyncMock(spec=WorkflowScheduleRepository)
    service = _service(AsyncMock(), repository)
    service._lookup_usernames = AsyncMock(return_value={})
    caller = PydanticObjectId()

    # 1. Unpinned schedule -> 409 on enable
    unpinned = _schedule(enabled=False, workflow_version=None)
    service._load_authorized_schedule = AsyncMock(return_value=_access(unpinned))
    with pytest.raises(HTTPException) as exc_info:
        await service.toggle_schedule(
            str(unpinned.workflow_definition_id),
            str(unpinned.id),
            True,
            str(caller),
        )
    assert exc_info.value.status_code == 409

    # 2. Pinned schedule -> checks executor access and rebinds run_as_user_id on enable
    pinned = _schedule(enabled=False, workflow_version=2)
    service._load_authorized_schedule = AsyncMock(return_value=_access(pinned))
    workflow = SimpleNamespace(id=pinned.workflow_definition_id, enabled=True, version=3)
    monkeypatch.setattr(workflow_schedule_service.WorkflowDefinition, "get", AsyncMock(return_value=workflow))
    monkeypatch.setattr(
        workflow_schedule_service,
        "resolve_workflow_version",
        AsyncMock(return_value=PreparedWorkflowRunDefinition(workflow.id, workflow, {}, 2)),
    )
    access_check = AsyncMock()
    monkeypatch.setattr(workflow_schedule_service, "check_run_principal_access", access_check)
    repository.update_schedule.return_value = pinned

    await service.toggle_schedule(
        str(pinned.workflow_definition_id),
        str(pinned.id),
        True,
        str(caller),
    )

    access_check.assert_awaited_once()
    update_payload = repository.update_schedule.await_args.args[2]
    assert update_payload["enabled"] is True
    assert update_payload["disabled_reason"] is None
    assert update_payload["run_as_user_id"] == caller

    # 3. Disabling an enabled schedule clears disabled_reason and does not rebind run_as_user_id
    enabled_schedule = _schedule(enabled=True, workflow_version=2)
    service._load_authorized_schedule = AsyncMock(return_value=_access(enabled_schedule))
    repository.update_schedule.return_value = enabled_schedule

    await service.toggle_schedule(
        str(enabled_schedule.workflow_definition_id),
        str(enabled_schedule.id),
        False,
        str(caller),
    )

    disable_payload = repository.update_schedule.await_args.args[2]
    assert disable_payload["enabled"] is False
    assert disable_payload["disabled_reason"] is None
    assert "run_as_user_id" not in disable_payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("side_effect", "expected_status"),
    [
        (
            RunAccessDeniedError(
                "You do not have VIEW permission on executor: 'secret-mcp'",
                reason=RunAccessDenialReason.EXECUTOR,
                key="secret-mcp",
            ),
            403,
        ),
        (RuntimeError("ACL outage"), 503),
    ],
)
async def test_toggle_schedule_enable_access_failure_does_not_write(
    monkeypatch: pytest.MonkeyPatch,
    side_effect: Exception,
    expected_status: int,
) -> None:
    _patch_transaction(monkeypatch)
    repository = AsyncMock(spec=WorkflowScheduleRepository)
    service = _service(AsyncMock(), repository)
    schedule = _schedule(enabled=False, workflow_version=2)
    service._load_authorized_schedule = AsyncMock(return_value=_access(schedule))
    workflow = SimpleNamespace(id=schedule.workflow_definition_id, enabled=True, version=2)
    monkeypatch.setattr(workflow_schedule_service.WorkflowDefinition, "get", AsyncMock(return_value=workflow))
    monkeypatch.setattr(
        workflow_schedule_service,
        "resolve_workflow_version",
        AsyncMock(return_value=PreparedWorkflowRunDefinition(workflow.id, workflow, {}, 2)),
    )
    monkeypatch.setattr(workflow_schedule_service, "check_run_principal_access", AsyncMock(side_effect=side_effect))

    with pytest.raises(HTTPException) as exc_info:
        await service.toggle_schedule(
            str(schedule.workflow_definition_id),
            str(schedule.id),
            True,
            str(PydanticObjectId()),
        )

    assert exc_info.value.status_code == expected_status
    repository.update_schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_toggle_enable_on_already_enabled_unpinned_schedule_is_409(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transaction(monkeypatch)
    repository = AsyncMock(spec=WorkflowScheduleRepository)
    service = _service(AsyncMock(), repository)
    schedule = _schedule(enabled=True, workflow_version=None)
    service._load_authorized_schedule = AsyncMock(return_value=_access(schedule))

    with pytest.raises(HTTPException) as exc_info:
        await service.toggle_schedule(
            str(schedule.workflow_definition_id),
            str(schedule.id),
            True,
            str(PydanticObjectId()),
        )

    assert exc_info.value.status_code == 409
    repository.update_schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_lookup_usernames_never_falls_back_to_email(monkeypatch: pytest.MonkeyPatch) -> None:
    named, display, email_only = PydanticObjectId(), PydanticObjectId(), PydanticObjectId()
    users = [
        SimpleNamespace(id=named, username="alice", name="Alice A", email="alice@example.com"),
        SimpleNamespace(id=display, username=None, name="Bob B", email="bob@example.com"),
        SimpleNamespace(id=email_only, username=None, name=None, email="carol@example.com"),
    ]
    monkeypatch.setattr(
        workflow_schedule_service.User,
        "find",
        lambda *_args: SimpleNamespace(to_list=AsyncMock(return_value=users)),
    )

    result = await _service(AsyncMock())._lookup_usernames([named, display, email_only])

    assert result == {named: "alice", display: "Bob B", email_only: None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_reason", "should_clear"),
    [
        (ScheduleDisabledReason.USER_OFFBOARDED, True),
        (ScheduleDisabledReason.EXECUTOR_ACCESS_REVOKED, True),
        (ScheduleDisabledReason.VERSION_NOT_PINNED, True),
        (ScheduleDisabledReason.RUN_AS_USER_NOT_FOUND, True),
        (ScheduleDisabledReason.WORKFLOW_UNAVAILABLE, False),
    ],
)
async def test_update_schedule_rebind_clears_stale_disabled_reason(
    monkeypatch: pytest.MonkeyPatch,
    initial_reason: ScheduleDisabledReason,
    should_clear: bool,
) -> None:
    schedule = _schedule(enabled=False, workflow_version=1, disabled_reason=initial_reason)
    workflow = SimpleNamespace(id=schedule.workflow_definition_id, version=2, enabled=True)
    _patch_transaction(monkeypatch)
    repository = AsyncMock(spec=WorkflowScheduleRepository)
    service = _service(AsyncMock(), repository)
    service._load_authorized_schedule = AsyncMock(return_value=_access(schedule))
    service._lookup_usernames = AsyncMock(return_value={})
    monkeypatch.setattr(workflow_schedule_service.WorkflowDefinition, "get", AsyncMock(return_value=workflow))
    monkeypatch.setattr(
        workflow_schedule_service,
        "resolve_workflow_version",
        AsyncMock(return_value=PreparedWorkflowRunDefinition(workflow.id, workflow, {}, 2)),
    )
    monkeypatch.setattr(workflow_schedule_service, "check_run_principal_access", AsyncMock())

    async def _update_schedule(_schedule_id, _workflow_id, updates, _session):
        for key, value in updates.items():
            setattr(schedule, key, value)
        return schedule

    repository.update_schedule.side_effect = _update_schedule

    await service.update_schedule(
        str(schedule.workflow_definition_id),
        str(schedule.id),
        ScheduleUpdateRequest(workflow_version=2),
        str(PydanticObjectId()),
    )

    written = repository.update_schedule.await_args.args[2]
    if should_clear:
        assert written["disabled_reason"] is None
        assert schedule.disabled_reason is None
    else:
        assert "disabled_reason" not in written
        assert schedule.disabled_reason == initial_reason
