from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from registry.services import workflow_control_service as wcs
from registry.services.background_task_tracker import TrackerShutdownError
from registry.services.workflow_control_service import WorkflowControlService
from registry_pkgs.core.scope_groups import SCOPE_GROUP_OBJECT_ID_FIELDS
from registry_pkgs.models.enums import RequirementResolution, WorkflowDirective, WorkflowRunStatus
from registry_pkgs.models.workflow import WorkflowNode
from registry_pkgs.workflows.control import DirectiveQueue
from registry_pkgs.workflows.run_lease import workflow_run_lease_repository


class _FakeLauncher:
    """Stand-in WorkflowRunLauncher: records launches and mints real leases."""

    def __init__(self) -> None:
        self.launch_run = AsyncMock()
        self.continue_run_ids: list = []
        self.prepared: list = []

    def new_lease(self, run_id):
        return workflow_run_lease_repository.new_lease("test-owner", doc_id=run_id)

    async def launch_continue(self, *, run_id, prepare):
        self.continue_run_ids.append(run_id)
        self.prepared.append(await prepare())


def _control_service() -> WorkflowControlService:
    return WorkflowControlService(directive_queue=DirectiveQueue(), auth_context_refresher=AsyncMock())


def _patch_collection(monkeypatch: pytest.MonkeyPatch, modified_count: int) -> AsyncMock:
    collection = AsyncMock()
    collection.update_one.return_value = SimpleNamespace(modified_count=modified_count)
    monkeypatch.setattr(wcs.WorkflowRun, "get_pymongo_collection", classmethod(lambda cls: collection))
    return collection


@pytest.mark.asyncio
async def test_send_cancel_already_cancelled_is_idempotent(monkeypatch: pytest.MonkeyPatch):
    run = SimpleNamespace(
        id=PydanticObjectId(),
        status=WorkflowRunStatus.RUNNING,
        pending_directive=WorkflowDirective.CANCEL,
    )
    collection = _patch_collection(monkeypatch, 0)
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    result = await service.send_cancel("wf-1", str(run.id))

    assert result is run
    collection.update_one.assert_not_awaited()  # already CANCEL → no write at all


@pytest.mark.asyncio
async def test_send_cancel_conflict_returns_409(monkeypatch: pytest.MonkeyPatch):
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=None)
    _patch_collection(monkeypatch, 0)  # run finished concurrently → nothing matched
    reloaded = SimpleNamespace(id=run_id, status=WorkflowRunStatus.COMPLETED, pending_directive=None)
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=reloaded))
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    with pytest.raises(HTTPException) as exc:
        await service.send_cancel("wf-1", str(run_id))
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_send_cancel_concurrent_cancel_is_idempotent_on_reload(monkeypatch: pytest.MonkeyPatch):
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=None)
    _patch_collection(monkeypatch, 0)  # another request armed CANCEL first
    reloaded = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=WorkflowDirective.CANCEL)
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=reloaded))
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    result = await service.send_cancel("wf-1", str(run_id))

    assert result is reloaded  # 200, idempotent


@pytest.mark.asyncio
async def test_send_pause_conflict_returns_409(monkeypatch: pytest.MonkeyPatch):
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=None)
    _patch_collection(monkeypatch, 0)
    reloaded = SimpleNamespace(id=run_id, status=WorkflowRunStatus.COMPLETED, pending_directive=None)
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=reloaded))
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    with pytest.raises(HTTPException) as exc:
        await service.send_pause("wf-1", str(run_id))
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_send_pause_already_paused_on_reload_is_idempotent(monkeypatch: pytest.MonkeyPatch):
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=None)
    _patch_collection(monkeypatch, 0)
    reloaded = SimpleNamespace(id=run_id, status=WorkflowRunStatus.PAUSED, pending_directive=WorkflowDirective.PAUSE)
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=reloaded))
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    result = await service.send_pause("wf-1", str(run_id))

    assert result is reloaded  # 200, already paused


@pytest.mark.asyncio
async def test_send_pause_concurrent_duplicate_is_idempotent(monkeypatch: pytest.MonkeyPatch):
    # Loaded before another request armed PAUSE; the executor hasn't entered the pause yet.
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=None)
    _patch_collection(monkeypatch, 0)
    reloaded = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=WorkflowDirective.PAUSE)
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=reloaded))
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)
    put = Mock()
    monkeypatch.setattr(service._queue, "put", put)

    result = await service.send_pause("wf-1", str(run_id))

    assert result is reloaded
    put.assert_not_called()


@pytest.mark.asyncio
async def test_send_pause_terminal_run_with_leftover_pause_on_reload_is_409(monkeypatch: pytest.MonkeyPatch):
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=None)
    _patch_collection(monkeypatch, 0)
    reloaded = SimpleNamespace(id=run_id, status=WorkflowRunStatus.COMPLETED, pending_directive=WorkflowDirective.PAUSE)
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=reloaded))
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    with pytest.raises(HTTPException) as exc_info:
        await service.send_pause("wf-1", str(run_id))

    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_send_resume_success_writes_only_pending_directive(monkeypatch: pytest.MonkeyPatch):
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id, status=WorkflowRunStatus.PAUSED, pending_directive=None)
    collection = _patch_collection(monkeypatch, 1)
    reloaded = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=WorkflowDirective.RESUME)
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=reloaded))
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    result = await service.send_resume("wf-1", str(run_id))

    assert result is reloaded
    flt, update = collection.update_one.await_args.args
    # Guarded on PAUSED; only pending_directive is set.
    assert flt["status"] == WorkflowRunStatus.PAUSED.value
    assert update == {"$set": {"pending_directive": WorkflowDirective.RESUME.value}}


@pytest.mark.asyncio
async def test_send_resume_conflict_returns_409(monkeypatch: pytest.MonkeyPatch):
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id, status=WorkflowRunStatus.PAUSED, pending_directive=None)
    _patch_collection(monkeypatch, 0)  # no longer PAUSED when the write ran
    reloaded = SimpleNamespace(id=run_id, status=WorkflowRunStatus.COMPLETED, pending_directive=None)
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=reloaded))
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    with pytest.raises(HTTPException) as exc:
        await service.send_resume("wf-1", str(run_id))
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_send_pause_already_pending_is_idempotent_without_write(monkeypatch: pytest.MonkeyPatch):
    # A duplicate pause before the executor enters the loop (still RUNNING, PAUSE already
    # pending) must return 200 without a write — not a spurious 409.
    run = SimpleNamespace(
        id=PydanticObjectId(), status=WorkflowRunStatus.RUNNING, pending_directive=WorkflowDirective.PAUSE
    )
    collection = _patch_collection(monkeypatch, 0)
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    result = await service.send_pause("wf-1", str(run.id))

    assert result is run
    collection.update_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_pause_terminal_run_with_stale_pause_is_rejected(monkeypatch: pytest.MonkeyPatch):
    run = SimpleNamespace(
        id=PydanticObjectId(), status=WorkflowRunStatus.COMPLETED, pending_directive=WorkflowDirective.PAUSE
    )
    collection = _patch_collection(monkeypatch, 0)
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    with pytest.raises(HTTPException) as exc:
        await service.send_pause("wf-1", str(run.id))
    assert exc.value.status_code == 400
    collection.update_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_resume_terminal_run_with_stale_resume_is_rejected(monkeypatch: pytest.MonkeyPatch):
    run = SimpleNamespace(
        id=PydanticObjectId(), status=WorkflowRunStatus.COMPLETED, pending_directive=WorkflowDirective.RESUME
    )
    collection = _patch_collection(monkeypatch, 0)
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    with pytest.raises(HTTPException) as exc:
        await service.send_resume("wf-1", str(run.id))
    assert exc.value.status_code == 400
    collection.update_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_pause_success_writes_only_pending_directive(monkeypatch: pytest.MonkeyPatch):
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=None)
    collection = _patch_collection(monkeypatch, 1)
    reloaded = SimpleNamespace(id=run_id, status=WorkflowRunStatus.RUNNING, pending_directive=WorkflowDirective.PAUSE)
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=reloaded))
    service = _control_service()
    service._load_run = AsyncMock(return_value=run)

    result = await service.send_pause("wf-1", str(run_id))

    assert result is reloaded
    flt, update = collection.update_one.await_args.args
    # Guarded on RUNNING; only pending_directive is set — never a whole-document save.
    assert flt["status"] == WorkflowRunStatus.RUNNING.value
    assert update == {"$set": {"pending_directive": WorkflowDirective.PAUSE.value}}


@pytest.mark.asyncio
async def test_send_retry_child_inherits_workflow_version(monkeypatch: pytest.MonkeyPatch):
    """A retry child run must inherit the parent's workflow_version so the replay
    stays tied to the same definition version (deterministic replay)."""
    parent_run = SimpleNamespace(
        id=PydanticObjectId(),
        workflow_definition_id=PydanticObjectId(),
        workflow_version=2,
        status=WorkflowRunStatus.FAILED,
        initial_input={"user_text": "hi"},
        definition_snapshot={
            "name": "wf",
            "version": 2,
            "nodes": [
                {
                    "id": "n1",
                    "name": "s",
                    "node_type": "step",
                    "executor_key": "tool",
                    "step_objective": "run s",
                }
            ],
        },
    )

    captured: dict = {}

    class _FakeRun:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.id = PydanticObjectId()

        async def insert(self):
            return None

    monkeypatch.setattr(wcs, "check_run_principal_access", AsyncMock())
    monkeypatch.setattr(wcs, "WorkflowRun", _FakeRun)

    from registry_pkgs.models.workflow import WorkflowNode

    class _FakeDefinition:
        def __init__(self, **kwargs):
            self.nodes = [WorkflowNode(**n) for n in kwargs.get("nodes", [])]

    monkeypatch.setattr("registry_pkgs.models.workflow.WorkflowDefinition", _FakeDefinition)

    fake_node_run = MagicMock()
    fake_node_run.find.return_value.sort.return_value.to_list = AsyncMock(return_value=[])
    monkeypatch.setattr(wcs, "NodeRun", fake_node_run)

    launcher = _FakeLauncher()
    service = WorkflowControlService(directive_queue=DirectiveQueue(), launcher=launcher)
    service._load_run = AsyncMock(return_value=parent_run)

    await service.send_retry(
        str(parent_run.workflow_definition_id),
        str(parent_run.id),
        "n1",
        auth_context={"user_id": "user-1"},
        user_id="user-1",
    )

    assert captured["workflow_version"] == 2
    assert captured["parent_run_id"] == parent_run.id
    assert captured["triggering_user_id"] == "user-1"
    assert captured["definition_snapshot"] == parent_run.definition_snapshot
    # The child run is inserted already leased.
    assert captured["lease_token"] is not None
    assert launcher.launch_run.await_args.kwargs["definition_snapshot"] == parent_run.definition_snapshot


@pytest.mark.asyncio
async def test_refresh_triggering_auth_context_uses_current_groups_not_persisted_scopes(
    monkeypatch: pytest.MonkeyPatch,
):
    """Resume derives authorization from current group state, not its stored audit snapshot."""
    user_id = "666666666666666666666666"
    run = SimpleNamespace(
        triggering_user_id=user_id,
        triggering_username="alice",
        triggering_scopes=["workflows-read", "workflows-control"],
        triggering_client_id="client-1",
    )

    monkeypatch.setattr(
        wcs.User,
        "get",
        AsyncMock(
            return_value=SimpleNamespace(
                username="alice-current", provider="openid", email=None, idOnTheSource="source-user-1"
            )
        ),
    )
    monkeypatch.setattr(
        wcs.ExtendedGroup,
        "find",
        lambda query: SimpleNamespace(
            to_list=AsyncMock(
                return_value=[
                    SimpleNamespace(
                        name="renamed-directory-group",
                        source="entra",
                        email=None,
                        idOnTheSource=wcs.settings.jarvis_registry_user_group_object_id,
                    )
                ]
            )
        ),
    )
    monkeypatch.setattr(wcs, "map_groups_to_scopes", MagicMock(return_value=["workflows-read"]))

    ctx = await wcs._refresh_triggering_auth_context(run)

    assert ctx == {
        "user_id": user_id,
        "client_id": "client-1",
        "username": "alice-current",
        "groups": ["jarvis-registry-user"],
        "scopes": ["workflows-read"],
        "auth_method": "service",
        "provider": "workflow",
        "auth_source": "workflow_resume",
    }


@pytest.mark.asyncio
async def test_refresh_triggering_auth_context_google_user_resolves_by_email(
    monkeypatch: pytest.MonkeyPatch,
):
    """A Chat-created Google user (no idOnTheSource) builds groups from groups keyed by their email."""
    run = SimpleNamespace(
        triggering_user_id="666666666666666666666666",
        triggering_username="ada",
        triggering_scopes=["workflows-read"],
        triggering_client_id="client-1",
    )
    monkeypatch.setattr(
        wcs.User,
        "get",
        AsyncMock(
            return_value=SimpleNamespace(username="ada", provider="google", email="ada@example.com", idOnTheSource=None)
        ),
    )
    captured: dict = {}

    def _find(query):
        captured["query"] = query
        return SimpleNamespace(
            to_list=AsyncMock(
                return_value=[
                    SimpleNamespace(
                        name="g",
                        source="google",
                        email="jarvis-registry-user@example.com",
                        idOnTheSource=None,
                    )
                ]
            )
        )

    monkeypatch.setattr(wcs.settings, "google_allowed_hd", "example.com")
    monkeypatch.setattr(wcs.ExtendedGroup, "find", _find)
    monkeypatch.setattr(wcs, "_scope_groups_from_current_groups", MagicMock(return_value=["jarvis-registry-user"]))
    monkeypatch.setattr(wcs, "map_groups_to_scopes", MagicMock(return_value=["workflows-read"]))

    ctx = await wcs._refresh_triggering_auth_context(run)

    assert captured["query"] == {"memberIds": "ada@example.com"}
    assert ctx["groups"] == ["jarvis-registry-user"]
    assert ctx["scopes"] == ["workflows-read"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "source_id", "email", "grants_admin"),
    [
        ("entra", "configured", None, True),
        ("entra", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", None, False),
        ("entra", None, None, False),
        ("google", None, "jarvis-registry-admin@EXAMPLE.COM", True),
        ("google", None, "jarvis-registry-admin@evil.com", False),
        ("google", None, None, False),
        ("local", "configured", "jarvis-registry-admin@example.com", False),
    ],
)
async def test_workflow_resume_grants_scopes_only_from_trusted_group_identity(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    source_id: str | None,
    email: str | None,
    grants_admin: bool,
) -> None:
    run = SimpleNamespace(
        triggering_user_id="666666666666666666666666",
        triggering_username="user",
        triggering_client_id="client",
        triggering_scopes=["servers-write"],
    )
    monkeypatch.setattr(wcs.settings, "google_allowed_hd", "example.com")
    if source_id == "configured":
        source_id = wcs.settings.jarvis_registry_admin_group_object_id.upper()
    group = SimpleNamespace(name="jarvis-registry-admin", source=source, idOnTheSource=source_id, email=email)
    monkeypatch.setattr(
        wcs.User,
        "get",
        AsyncMock(return_value=SimpleNamespace(username="user", provider="openid", email=None, idOnTheSource="oid")),
    )
    monkeypatch.setattr(
        wcs.ExtendedGroup, "find", lambda query: SimpleNamespace(to_list=AsyncMock(return_value=[group]))
    )

    context = await wcs._refresh_triggering_auth_context(run)

    assert ("servers-write" in context["scopes"]) is grants_admin
    assert context["groups"] == (["jarvis-registry-admin"] if grants_admin else [])


def test_workflow_google_groups_grant_nothing_without_allowed_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wcs.settings, "google_allowed_hd", "")
    group = SimpleNamespace(source="google", email="jarvis-registry-admin@example.com", idOnTheSource=None)
    assert wcs._scope_groups_from_current_groups([group]) == []


def test_workflow_group_resolution_deduplicates_mixed_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wcs.settings, "google_allowed_hd", "example.com")
    groups = [
        SimpleNamespace(source="entra", idOnTheSource=wcs.settings.jarvis_registry_admin_group_object_id),
        SimpleNamespace(source="google", email="jarvis-registry-admin@example.com"),
    ]
    assert wcs._scope_groups_from_current_groups(groups) == ["jarvis-registry-admin"]


def test_workflow_entra_groups_without_bindings_grant_nothing_and_warn(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Dual-provider pods (AUTH_PROVIDER=google) may lack bindings; resume fails closed, loudly."""
    admin_id = wcs.settings.jarvis_registry_admin_group_object_id
    for field in SCOPE_GROUP_OBJECT_ID_FIELDS.values():
        monkeypatch.setattr(wcs.settings, field, None)
    group = SimpleNamespace(source="entra", idOnTheSource=admin_id, email=None)

    assert wcs._scope_groups_from_current_groups([group]) == []
    assert "no Entra scope-group bindings are configured" in caplog.text


@pytest.mark.asyncio
async def test_refresh_triggering_auth_context_without_user_id_returns_none():
    """Script-driven runs with no triggering_user_id resume with no auth context."""
    run = SimpleNamespace(
        triggering_user_id=None,
        triggering_username=None,
        triggering_scopes=None,
        triggering_client_id=None,
    )

    assert await wcs._refresh_triggering_auth_context(run) is None


@pytest.mark.asyncio
async def test_refresh_triggering_auth_context_deleted_user_returns_none(monkeypatch: pytest.MonkeyPatch):
    run = SimpleNamespace(
        triggering_user_id="666666666666666666666666",
        triggering_username="alice",
        triggering_scopes=["stale-scope"],
        triggering_client_id="client-1",
    )
    monkeypatch.setattr(wcs.User, "get", AsyncMock(return_value=None))

    assert await wcs._refresh_triggering_auth_context(run) is None


@pytest.mark.asyncio
async def test_refresh_triggering_auth_context_preserves_current_explicit_scopes(monkeypatch: pytest.MonkeyPatch):
    """A same-user approval uses the request's current effective authorization context when the user exists."""
    uid = "666666666666666666666666"
    run = SimpleNamespace(triggering_user_id=uid)
    current = {
        "user_id": uid,
        "client_id": "client-1",
        "username": "alice",
        "groups": ["workflow-users"],
        "scopes": ["explicit-scope"],
        "auth_method": "jwt",
        "provider": "keycloak",
        "auth_source": "request",
    }
    monkeypatch.setattr(wcs.User, "get", AsyncMock(return_value=SimpleNamespace(id=PydanticObjectId(uid))))
    monkeypatch.setattr(wcs, "effective_scopes_from_context", MagicMock(return_value=["effective-scope"]))

    ctx = await wcs._refresh_triggering_auth_context(run, current)

    assert ctx is not current
    assert ctx["scopes"] == ["effective-scope"]
    assert ctx["client_id"] == "client-1"


@pytest.mark.asyncio
async def test_refresh_triggering_auth_context_same_user_deleted_returns_none(monkeypatch: pytest.MonkeyPatch):
    """Even when current_auth_context matches triggering_user_id, a deleted User returns None."""
    uid = "666666666666666666666666"
    run = SimpleNamespace(triggering_user_id=uid)
    current = {"user_id": uid, "client_id": "client-1", "scopes": ["workflows-control"]}
    monkeypatch.setattr(wcs.User, "get", AsyncMock(return_value=None))

    assert await wcs._refresh_triggering_auth_context(run, current) is None


@pytest.mark.asyncio
async def test_refresh_triggering_auth_context_does_not_reuse_different_approver_identity(
    monkeypatch: pytest.MonkeyPatch,
):
    """An approver cannot lend their client identity or scopes to another user's run."""
    triggering_user_id = "666666666666666666666666"
    run = SimpleNamespace(
        triggering_user_id=triggering_user_id,
        triggering_client_id="trigger-client",
        triggering_username="trigger-user",
    )
    approver_context = {
        "user_id": "approver-user",
        "client_id": "approver-client",
        "username": "admin",
        "groups": ["admins"],
        "scopes": ["admin-scope"],
    }
    monkeypatch.setattr(
        wcs.User,
        "get",
        AsyncMock(
            return_value=SimpleNamespace(
                username="current-trigger-user", provider="openid", email=None, idOnTheSource=None
            )
        ),
    )
    effective_scopes = MagicMock(return_value=["must-not-be-used"])
    monkeypatch.setattr(wcs, "effective_scopes_from_context", effective_scopes)

    ctx = await wcs._refresh_triggering_auth_context(run, approver_context)

    assert ctx["user_id"] == triggering_user_id
    assert ctx["client_id"] == "trigger-client"
    assert ctx["scopes"] == []
    effective_scopes.assert_not_called()


@pytest.mark.asyncio
async def test_resolve_standard_requirement_dispatches_continue(monkeypatch: pytest.MonkeyPatch):
    run = SimpleNamespace(
        id=PydanticObjectId(),
        status=WorkflowRunStatus.AWAITING_APPROVAL,
        pending_requirements=[{"step_id": "review-1", "confirmed": None}],
    )
    refreshed_run = SimpleNamespace(id=run.id, status=WorkflowRunStatus.AWAITING_APPROVAL)
    auth_context = {"user_id": "user-1", "client_id": "client-1", "scopes": []}
    service = WorkflowControlService(directive_queue=DirectiveQueue())
    service._load_run = AsyncMock(side_effect=[run, refreshed_run])
    service._trigger_resume = AsyncMock()
    atomic_write = AsyncMock()
    monkeypatch.setattr(wcs, "_atomic_write_decision", atomic_write)

    result = await service.resolve_requirement(
        "workflow-1",
        str(run.id),
        step_id="review-1",
        resolution=RequirementResolution.CONFIRM,
        auth_context=auth_context,
    )

    assert result is refreshed_run
    atomic_write.assert_awaited_once_with(run, "review-1", {"confirmed": True})
    service._trigger_resume.assert_awaited_once_with(run, auth_context)


@pytest.mark.asyncio
async def test_resolve_requirement_rejects_cancelled_run(monkeypatch: pytest.MonkeyPatch):
    run = SimpleNamespace(
        id=PydanticObjectId(),
        status=WorkflowRunStatus.AWAITING_APPROVAL,
        pending_directive=WorkflowDirective.CANCEL,
        triggering_user_id="666666666666666666666666",
        pending_requirements=[{"step_id": "review-1", "confirmed": None}],
    )
    service = WorkflowControlService(directive_queue=DirectiveQueue())
    service._load_run = AsyncMock(return_value=run)
    service._trigger_resume = AsyncMock()
    atomic_write = AsyncMock()
    monkeypatch.setattr(wcs, "_atomic_write_decision", atomic_write)

    with pytest.raises(HTTPException) as exc_info:
        await service.resolve_requirement(
            "workflow-1",
            str(run.id),
            step_id="review-1",
            resolution=RequirementResolution.CONFIRM,
        )

    assert exc_info.value.status_code == 409
    atomic_write.assert_not_awaited()
    service._trigger_resume.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_requirement_rejects_deleted_triggering_user(monkeypatch: pytest.MonkeyPatch):
    run = SimpleNamespace(
        id=PydanticObjectId(),
        status=WorkflowRunStatus.AWAITING_APPROVAL,
        pending_directive=None,
        triggering_user_id="666666666666666666666666",
        pending_requirements=[{"step_id": "review-1", "confirmed": None}],
    )
    service = WorkflowControlService(directive_queue=DirectiveQueue())
    service._load_run = AsyncMock(return_value=run)
    service._trigger_resume = AsyncMock()
    atomic_write = AsyncMock()
    monkeypatch.setattr(wcs, "_atomic_write_decision", atomic_write)
    monkeypatch.setattr(wcs.User, "get", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as exc_info:
        await service.resolve_requirement(
            "workflow-1",
            str(run.id),
            step_id="review-1",
            resolution=RequirementResolution.CONFIRM,
        )

    assert exc_info.value.status_code == 403
    atomic_write.assert_not_awaited()
    service._trigger_resume.assert_not_awaited()


@pytest.mark.asyncio
async def test_atomic_write_decision_excludes_cancelled_runs(monkeypatch: pytest.MonkeyPatch):
    run = SimpleNamespace(id=PydanticObjectId())
    collection = MagicMock()
    collection.update_one = AsyncMock(return_value=SimpleNamespace(modified_count=1))
    db = MagicMock()
    db.get_collection.return_value = collection
    monkeypatch.setattr(wcs.MongoDB, "get_database", classmethod(lambda cls: db))
    monkeypatch.setattr(wcs.WorkflowRun, "get_settings", classmethod(lambda cls: SimpleNamespace(name="workflow_runs")))

    await wcs._atomic_write_decision(run, "step-1", {"confirmed": True})

    filter_doc = collection.update_one.await_args.args[0]
    assert filter_doc == {
        "_id": run.id,
        "status": WorkflowRunStatus.AWAITING_APPROVAL.value,
        "pending_directive": {"$ne": WorkflowDirective.CANCEL.value},
    }


@pytest.mark.asyncio
async def test_continue_old_run_without_client_id_fails_safely(monkeypatch: pytest.MonkeyPatch):
    run = SimpleNamespace(
        id=PydanticObjectId(),
        triggering_user_id="user-1",
        status=WorkflowRunStatus.AWAITING_APPROVAL,
        pending_requirements=[{"step_id": "s1"}],
        error_summary=None,
        finished_at=None,
        save=AsyncMock(),
    )
    collection = AsyncMock()
    collection.update_one.return_value = SimpleNamespace(modified_count=1)
    monkeypatch.setattr(wcs.WorkflowRun, "get_pymongo_collection", classmethod(lambda cls: collection))
    service = WorkflowControlService(
        directive_queue=DirectiveQueue(),
        auth_context_refresher=AsyncMock(return_value={"user_id": "user-1", "scopes": []}),
    )

    # _prepare_continue fails the run and aborts the resume (no client_id to reauth with).
    prepared = await service._prepare_continue(run)

    assert prepared is wcs.ABORT_CONTINUE
    assert run.status == WorkflowRunStatus.FAILED
    assert run.pending_requirements == []
    assert "Reauthentication required" in run.error_summary
    assert run.finished_at is not None
    # Terminal write is a guarded update_one on an AWAITING_APPROVAL run, not a whole save().
    flt, update = collection.update_one.await_args.args
    assert flt["status"] == WorkflowRunStatus.AWAITING_APPROVAL.value
    assert update["$set"]["status"] == WorkflowRunStatus.FAILED.value
    run.save.assert_not_awaited()


def _req(*, confirmed=None, timeout_at=None, step_id="s1"):
    """Build a serialized pending-requirement dict like agno's StepRequirement.to_dict()."""
    return {"step_id": step_id, "confirmed": confirmed, "timeout_at": timeout_at}


class TestHasTimedOutRequirement:
    """_has_timed_out_requirement detects unresolved requirements past timeout_at."""

    def test_past_deadline_returns_true(self):
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        run = SimpleNamespace(pending_requirements=[_req(timeout_at=past)])
        assert wcs._has_timed_out_requirement(run) is True

    def test_future_deadline_returns_false(self):
        future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        run = SimpleNamespace(pending_requirements=[_req(timeout_at=future)])
        assert wcs._has_timed_out_requirement(run) is False

    def test_no_timeout_at_returns_false(self):
        run = SimpleNamespace(pending_requirements=[_req(timeout_at=None)])
        assert wcs._has_timed_out_requirement(run) is False

    def test_already_resolved_requirement_is_ignored(self):
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        run = SimpleNamespace(pending_requirements=[_req(confirmed=True, timeout_at=past)])
        assert wcs._has_timed_out_requirement(run) is False

    def test_naive_datetime_is_treated_as_utc(self):
        past_naive = (datetime.now(UTC) - timedelta(minutes=1)).replace(tzinfo=None).isoformat()
        run = SimpleNamespace(pending_requirements=[_req(timeout_at=past_naive)])
        assert wcs._has_timed_out_requirement(run) is True


@pytest.mark.asyncio
async def test_get_run_status_nudges_continue_run_when_requirement_timed_out(monkeypatch: pytest.MonkeyPatch):
    """A polled AWAITING_APPROVAL run with an expired requirement triggers continue_run
    so agno can apply the gate's on_timeout policy."""
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    run = SimpleNamespace(
        id=PydanticObjectId(),
        status=WorkflowRunStatus.AWAITING_APPROVAL,
        pending_requirements=[_req(timeout_at=past)],
        triggering_user_id="user-1",
        triggering_username="u",
        triggering_scopes=[],
        triggering_client_id="client-1",
    )

    fake_node_run = MagicMock()
    fake_node_run.find.return_value.to_list = AsyncMock(return_value=[])
    monkeypatch.setattr(wcs, "NodeRun", fake_node_run)

    refreshed_context = {
        "user_id": "user-1",
        "client_id": "client-1",
        "username": "u",
        "groups": [],
        "scopes": [],
        "auth_method": "service",
        "provider": "workflow",
        "auth_source": "workflow_resume",
    }
    launcher = _FakeLauncher()
    service = WorkflowControlService(
        directive_queue=DirectiveQueue(),
        launcher=launcher,
        auth_context_refresher=AsyncMock(return_value=refreshed_context),
    )
    service._load_run = AsyncMock(return_value=run)

    await service.get_run_status(str(PydanticObjectId()), str(run.id))

    # The launcher is asked to resume the run, and prepare() yields the refreshed auth context.
    assert launcher.continue_run_ids == [PydanticObjectId(run.id)]
    assert launcher.prepared == [refreshed_context]


@pytest.mark.asyncio
async def test_get_run_status_does_not_nudge_when_not_timed_out(monkeypatch: pytest.MonkeyPatch):
    """No expired requirement → no continue_run side effect on a status poll."""
    future = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    run = SimpleNamespace(
        id=PydanticObjectId(),
        status=WorkflowRunStatus.AWAITING_APPROVAL,
        pending_requirements=[_req(timeout_at=future)],
        triggering_user_id="user-1",
    )

    fake_node_run = MagicMock()
    fake_node_run.find.return_value.to_list = AsyncMock(return_value=[])
    monkeypatch.setattr(wcs, "NodeRun", fake_node_run)

    launcher = _FakeLauncher()
    service = WorkflowControlService(directive_queue=DirectiveQueue(), launcher=launcher)
    service._load_run = AsyncMock(return_value=run)

    await service.get_run_status(str(PydanticObjectId()), str(run.id))

    assert launcher.continue_run_ids == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "non_terminal_status",
    [
        WorkflowRunStatus.RUNNING,
        WorkflowRunStatus.PAUSED,
        WorkflowRunStatus.AWAITING_APPROVAL,
        WorkflowRunStatus.PENDING,
    ],
)
async def test_rerun_single_node_rejects_non_terminal_run(non_terminal_status: WorkflowRunStatus):
    """rerun_single_node must reject runs that are not completed or failed."""
    from fastapi import HTTPException

    run = SimpleNamespace(
        id=PydanticObjectId(),
        workflow_definition_id=PydanticObjectId(),
        status=non_terminal_status,
        definition_snapshot=None,
    )

    service = WorkflowControlService(
        directive_queue=DirectiveQueue(),
        launcher=MagicMock(),
    )
    service._load_run = AsyncMock(return_value=run)

    with pytest.raises(HTTPException) as exc_info:
        await service.rerun_single_node(
            str(run.workflow_definition_id),
            str(run.id),
            node_id="node-1",
            auth_context={"user_id": "user-1"},
            user_id="user-1",
        )

    assert exc_info.value.status_code == 400
    assert "terminal" in exc_info.value.detail


@pytest.mark.asyncio
async def test_rerun_single_node_rejects_missing_upstream_snapshot(monkeypatch: pytest.MonkeyPatch):
    """rerun_single_node must fail with 409 when an upstream node has no output_snapshot."""
    wf_id = PydanticObjectId()
    run_id = PydanticObjectId()

    parent_run = SimpleNamespace(
        id=run_id,
        workflow_definition_id=wf_id,
        status=WorkflowRunStatus.FAILED,
        workflow_version=1,
        initial_input={},
        definition_snapshot={
            "name": "test-workflow",
            "nodes": [
                {
                    "id": "node-1",
                    "name": "step-1",
                    "node_type": "step",
                    "executor_key": "tool",
                    "step_objective": "run step 1",
                },
                {
                    "id": "node-2",
                    "name": "step-2",
                    "node_type": "step",
                    "executor_key": "tool",
                    "step_objective": "run step 2",
                },
            ],
        },
    )

    class _FakeDefinition:
        def __init__(self, **kwargs):
            self.nodes = [WorkflowNode(**n) for n in kwargs.get("nodes", [])]

    monkeypatch.setattr("registry_pkgs.models.workflow.WorkflowDefinition", _FakeDefinition)

    upstream_nr = SimpleNamespace(
        id=PydanticObjectId(),
        node_id="node-1",
        workflow_run_id=run_id,
        output_snapshot=None,
    )

    fake_node_run_model = MagicMock()
    fake_node_run_model.find.return_value.sort.return_value.to_list = AsyncMock(return_value=[upstream_nr])
    monkeypatch.setattr(wcs, "check_run_principal_access", AsyncMock())
    monkeypatch.setattr(wcs, "NodeRun", fake_node_run_model)

    service = WorkflowControlService(
        directive_queue=DirectiveQueue(),
        launcher=MagicMock(),
    )
    service._load_run = AsyncMock(return_value=parent_run)

    with pytest.raises(HTTPException) as exc_info:
        await service.rerun_single_node(
            str(wf_id),
            str(run_id),
            node_id="node-2",
            auth_context={"user_id": "user-1"},
            user_id="user-1",
        )

    assert exc_info.value.status_code == 409
    assert "node-1" in exc_info.value.detail
    assert "output_snapshot" in exc_info.value.detail


@pytest.mark.asyncio
async def test_rerun_single_node_uses_highest_attempt_output_on_retry(monkeypatch: pytest.MonkeyPatch):
    """When a node was retried, rerun_single_node must use the highest-attempt
    NodeRun's output_snapshot — not an earlier failed attempt's record."""
    from registry_pkgs.models.workflow import WorkflowNode

    wf_id = PydanticObjectId()
    run_id = PydanticObjectId()

    parent_run = SimpleNamespace(
        id=run_id,
        workflow_definition_id=wf_id,
        status=WorkflowRunStatus.COMPLETED,
        workflow_version=1,
        initial_input={"user_text": "hi"},
        definition_snapshot={
            "name": "wf",
            "nodes": [
                {
                    "id": "node-1",
                    "name": "step-1",
                    "node_type": "step",
                    "executor_key": "tool",
                    "step_objective": "run step 1",
                },
                {
                    "id": "node-2",
                    "name": "step-2",
                    "node_type": "step",
                    "executor_key": "tool",
                    "step_objective": "run step 2",
                },
            ],
        },
    )

    class _FakeDefinition:
        def __init__(self, **kwargs):
            self.nodes = [WorkflowNode(**n) for n in kwargs.get("nodes", [])]

    monkeypatch.setattr("registry_pkgs.models.workflow.WorkflowDefinition", _FakeDefinition)

    # node-1 was retried: attempt=1 failed (no output), attempt=2 succeeded.
    # Sort ascending by attempt → attempt=2 is last → wins the dict.
    failed_nr = SimpleNamespace(
        id=PydanticObjectId(),
        node_id="node-1",
        attempt=1,
        output_snapshot=None,
        session_state_snapshot=None,
    )
    success_nr = SimpleNamespace(
        id=PydanticObjectId(),
        node_id="node-1",
        attempt=2,
        output_snapshot={"content": "ok"},
        session_state_snapshot=None,
    )

    captured_injected: dict = {}
    captured_child: dict = {}

    class _FakeChildRun:
        def __init__(self, **kwargs):
            captured_child.update(kwargs)
            self.id = PydanticObjectId()
            self.status = WorkflowRunStatus.PENDING

        async def insert(self):
            return None

    monkeypatch.setattr(wcs, "check_run_principal_access", AsyncMock())
    monkeypatch.setattr(wcs, "WorkflowRun", _FakeChildRun)

    fake_node_run_model = MagicMock()
    # sorted ascending: failed_nr (attempt=1) first, success_nr (attempt=2) last
    fake_node_run_model.find.return_value.sort.return_value.to_list = AsyncMock(return_value=[failed_nr, success_nr])
    monkeypatch.setattr(wcs, "NodeRun", fake_node_run_model)

    launcher = _FakeLauncher()
    service = WorkflowControlService(directive_queue=DirectiveQueue(), launcher=launcher)
    service._load_run = AsyncMock(return_value=parent_run)

    # Should succeed — highest attempt of node-1 has output_snapshot
    child = await service.rerun_single_node(
        str(wf_id),
        str(run_id),
        node_id="node-2",
        auth_context={"user_id": "user-1"},
        user_id="user-1",
    )
    assert captured_child["triggering_user_id"] == "user-1"
    captured_injected.update(launcher.launch_run.await_args.kwargs.get("injected_outputs") or {})

    assert child is not None
    assert "node-1" in captured_injected
    assert captured_injected["node-1"]["content"] == "ok"
    # The node-rerun child run is inserted already leased (same contract as trigger/retry/replay).
    assert captured_child.get("lease_token") is not None


@pytest.mark.asyncio
async def test_rerun_single_node_injects_nested_step_outputs_for_container_nodes(
    monkeypatch: pytest.MonkeyPatch,
):
    """Non-STEP top-level nodes (CONDITION/PARALLEL/LOOP/ROUTER) before the target
    must have their descendant STEP outputs injected so those child steps don't
    execute for real during the node rerun."""
    from registry_pkgs.models.workflow import WorkflowNode

    wf_id = PydanticObjectId()
    run_id = PydanticObjectId()

    # Workflow: [condition-block (CONDITION with child step-A), target-step (STEP)]
    step_a_id = "step-a"
    target_id = "target"

    parent_run = SimpleNamespace(
        id=run_id,
        workflow_definition_id=wf_id,
        status=WorkflowRunStatus.COMPLETED,
        workflow_version=1,
        initial_input={"user_text": "hi"},
        definition_snapshot={
            "name": "wf",
            "nodes": [
                {
                    "id": "cond-1",
                    "name": "condition-block",
                    "node_type": "condition",
                    "condition_cel": "true",
                    "true_steps": [
                        {
                            "id": step_a_id,
                            "name": "step-a",
                            "node_type": "step",
                            "executor_key": "tool",
                            "step_objective": "run step a",
                        }
                    ],
                },
                {
                    "id": target_id,
                    "name": "target-step",
                    "node_type": "step",
                    "executor_key": "tool",
                    "step_objective": "run target step",
                },
            ],
        },
    )

    class _FakeDefinition:
        def __init__(self, **kwargs):
            self.nodes = [WorkflowNode(**n) for n in kwargs.get("nodes", [])]

    monkeypatch.setattr("registry_pkgs.models.workflow.WorkflowDefinition", _FakeDefinition)

    # step-a ran and produced output
    step_a_nr = SimpleNamespace(
        id=PydanticObjectId(),
        node_id=step_a_id,
        attempt=1,
        output_snapshot={"content": "branch-result"},
        session_state_snapshot=None,
    )

    captured_injected: dict = {}

    class _FakeChildRun:
        def __init__(self, **kwargs):
            self.id = PydanticObjectId()
            self.status = WorkflowRunStatus.PENDING

        async def insert(self):
            return None

    monkeypatch.setattr(wcs, "check_run_principal_access", AsyncMock())
    monkeypatch.setattr(wcs, "WorkflowRun", _FakeChildRun)

    fake_node_run_model = MagicMock()
    fake_node_run_model.find.return_value.sort.return_value.to_list = AsyncMock(return_value=[step_a_nr])
    monkeypatch.setattr(wcs, "NodeRun", fake_node_run_model)

    launcher = _FakeLauncher()
    service = WorkflowControlService(directive_queue=DirectiveQueue(), launcher=launcher)
    service._load_run = AsyncMock(return_value=parent_run)

    child = await service.rerun_single_node(
        str(wf_id),
        str(run_id),
        node_id=target_id,
        auth_context={"user_id": "user-1"},
        user_id="user-1",
    )
    captured_injected.update(launcher.launch_run.await_args.kwargs.get("injected_outputs") or {})

    assert child is not None
    # Nested step-a inside condition-block must have its output injected
    assert step_a_id in captured_injected, "Expected nested step-a output to be injected"
    assert captured_injected[step_a_id]["content"] == "branch-result"
    # Target node must NOT be in injected_outputs (it runs for real)
    assert target_id not in captured_injected


@pytest.mark.asyncio
async def test_replay_run_sets_parent_run_id(monkeypatch: pytest.MonkeyPatch):
    """replay_run must set parent_run_id on the new WorkflowRun so the lineage
    is traceable in the UI."""
    source_run = SimpleNamespace(
        id=PydanticObjectId(),
        workflow_definition_id=PydanticObjectId(),
        status=WorkflowRunStatus.COMPLETED,
        initial_input={"user_text": "hi"},
    )

    captured: dict = {}

    class _FakeRun:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.id = PydanticObjectId()
            self.status = WorkflowRunStatus.PENDING

        async def insert(self):
            return None

    monkeypatch.setattr(wcs, "check_run_principal_access", AsyncMock())
    monkeypatch.setattr(wcs, "WorkflowRun", _FakeRun)
    monkeypatch.setattr(
        "registry_pkgs.models.workflow.WorkflowDefinition.get",
        AsyncMock(return_value=SimpleNamespace(version=1)),
    )

    launcher = _FakeLauncher()
    service = WorkflowControlService(directive_queue=DirectiveQueue(), launcher=launcher)
    service._load_run = AsyncMock(return_value=source_run)

    new_run = await service.replay_run(
        str(source_run.workflow_definition_id),
        str(source_run.id),
        auth_context={"user_id": "user-1"},
        user_id="user-1",
    )

    assert new_run is not None
    assert captured.get("parent_run_id") == source_run.id, (
        f"replay_run must forward parent_run_id so the lineage is traceable; got {captured.get('parent_run_id')!r}"
    )
    assert captured.get("triggering_user_id") == "user-1"
    assert captured.get("trigger_source") == "replay"
    assert captured.get("initial_input") == {"user_text": "hi"}
    # The replay run is inserted already leased (same contract as trigger/retry/rerun).
    assert captured.get("lease_token") is not None
    assert captured.get("lease_expires_at") is not None


async def test_replay_run_forwards_json_fallback_for_non_user_text_input(monkeypatch: pytest.MonkeyPatch):
    """Regression guard (bug AS-1656): when the source run's initial_input has no
    ``user_text`` key, replay must still forward the whole payload as JSON to the
    runner — not an empty string — so the replayed first node receives the same
    input as the original run.
    """
    payload = {"foo": "bar", "n": 3}
    source_run = SimpleNamespace(
        id=PydanticObjectId(),
        workflow_definition_id=PydanticObjectId(),
        status=WorkflowRunStatus.COMPLETED,
        initial_input=payload,
    )

    class _FakeRun:
        def __init__(self, **kwargs):
            self.id = PydanticObjectId()
            self.status = WorkflowRunStatus.PENDING

        async def insert(self):
            return None

    monkeypatch.setattr(wcs, "check_run_principal_access", AsyncMock())
    monkeypatch.setattr(wcs, "WorkflowRun", _FakeRun)
    monkeypatch.setattr(
        "registry_pkgs.models.workflow.WorkflowDefinition.get",
        AsyncMock(return_value=SimpleNamespace(version=1)),
    )

    launcher = _FakeLauncher()
    service = WorkflowControlService(directive_queue=DirectiveQueue(), launcher=launcher)
    service._load_run = AsyncMock(return_value=source_run)

    await service.replay_run(
        str(source_run.workflow_definition_id),
        str(source_run.id),
        auth_context={"user_id": "user-1"},
        user_id="user-1",
    )

    launcher.launch_run.assert_awaited_once()
    forwarded_user_text = launcher.launch_run.await_args.kwargs["user_text"]
    assert json.loads(forwarded_user_text) == payload, (
        f"replay must forward the full payload as JSON, not drop it; got {forwarded_user_text!r}"
    )


class TestInjectedOutputFromNodeRun:
    """P2: media metadata from output_snapshot must flow into injected_outputs."""

    def test_carries_content_and_media_keys(self):
        node_run = SimpleNamespace(
            output_snapshot={
                "content": "made a picture",
                "images": [{"id": "pic.jpg", "mime_type": "image/jpeg"}],
                "files": [{"id": "doc.pdf", "filename": "doc.pdf"}],
            },
            session_state_snapshot={"step": "done"},
        )

        injected = wcs._injected_output_from_node_run(node_run)

        assert injected == {
            "content": "made a picture",
            "session_state": {"step": "done"},
            "images": [{"id": "pic.jpg", "mime_type": "image/jpeg"}],
            "files": [{"id": "doc.pdf", "filename": "doc.pdf"}],
        }

    def test_text_only_snapshot_has_no_media_keys(self):
        node_run = SimpleNamespace(
            output_snapshot={"content": "ok"},
            session_state_snapshot=None,
        )

        injected = wcs._injected_output_from_node_run(node_run)

        assert injected == {"content": "ok", "session_state": {}}

    def test_empty_media_lists_are_not_injected(self):
        node_run = SimpleNamespace(
            output_snapshot={"content": "ok", "images": [], "videos": []},
            session_state_snapshot={},
        )

        injected = wcs._injected_output_from_node_run(node_run)

        assert injected == {"content": "ok", "session_state": {}}

    def test_missing_snapshot_defaults_to_empty_content(self):
        node_run = SimpleNamespace(output_snapshot=None, session_state_snapshot=None)

        injected = wcs._injected_output_from_node_run(node_run)

        assert injected == {"content": "", "session_state": {}}


@pytest.mark.asyncio
async def test_trigger_resume_maps_tracker_shutdown_to_503():
    """A refused spawn during shutdown surfaces as 503 from the resume path."""

    launcher = _FakeLauncher()
    launcher.launch_continue = AsyncMock(side_effect=TrackerShutdownError("tracker is shutting down"))
    service = WorkflowControlService(directive_queue=DirectiveQueue(), launcher=launcher)
    run = SimpleNamespace(id=PydanticObjectId())

    with pytest.raises(HTTPException) as exc_info:
        await service._trigger_resume(run)

    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_trigger_resume_does_not_mask_unrelated_runtime_error_as_shutdown():
    """prepare() runs inline on the request path; its own RuntimeError must not be reported as a 503."""
    launcher = _FakeLauncher()
    service = WorkflowControlService(
        directive_queue=DirectiveQueue(),
        launcher=launcher,
        auth_context_refresher=AsyncMock(side_effect=RuntimeError("group lookup failed")),
    )
    run = SimpleNamespace(id=PydanticObjectId(), triggering_user_id="user-1")

    with pytest.raises(RuntimeError, match="group lookup failed"):
        await service._trigger_resume(run)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        ("denied", 403),
        ("outage", 503),
    ],
)
async def test_retry_rerun_and_replay_gate_executor_acl_without_inserting_child_run(
    monkeypatch: pytest.MonkeyPatch,
    error: str,
    expected_status: int,
):
    """Retry, rerun_single_node, and replay_run must return 403/503 and insert no child run."""
    from registry_pkgs.workflows.run_access import RunAccessDenialReason, RunAccessDeniedError

    wf_id = PydanticObjectId()
    run_id = PydanticObjectId()
    snapshot = {
        "name": "wf",
        "version": 1,
        "nodes": [
            {
                "id": "n1",
                "name": "s1",
                "node_type": "step",
                "executor_key": "restricted-mcp",
                "step_objective": "run",
            }
        ],
    }
    parent_run = SimpleNamespace(
        id=run_id,
        workflow_definition_id=wf_id,
        workflow_version=1,
        status=WorkflowRunStatus.FAILED,
        initial_input={"user_text": "hi"},
        definition_snapshot=snapshot,
    )

    inserted = []

    class _RecordingRun:
        def __init__(self, **kwargs):
            self.id = PydanticObjectId()

        async def insert(self):
            inserted.append(self.id)

    monkeypatch.setattr(wcs, "WorkflowRun", _RecordingRun)
    monkeypatch.setattr(
        wcs.WorkflowDefinition,
        "get",
        AsyncMock(return_value=SimpleNamespace(id=wf_id, version=1, nodes=[])),
    )

    side_effect: Exception
    if error == "denied":
        side_effect = RunAccessDeniedError(
            "You do not have VIEW permission on executor: 'restricted-mcp'",
            reason=RunAccessDenialReason.EXECUTOR,
            key="restricted-mcp",
        )
    else:
        side_effect = RuntimeError("acl outage")

    monkeypatch.setattr(wcs, "check_run_principal_access", AsyncMock(side_effect=side_effect))

    launcher = _FakeLauncher()
    service = WorkflowControlService(directive_queue=DirectiveQueue(), launcher=launcher)
    service._load_run = AsyncMock(return_value=parent_run)
    user_id = str(PydanticObjectId())
    auth_ctx = {"user_id": user_id}

    with pytest.raises(HTTPException) as retry_exc:
        await service.send_retry(str(wf_id), str(run_id), "n1", auth_context=auth_ctx, user_id=user_id)
    assert retry_exc.value.status_code == expected_status

    with pytest.raises(HTTPException) as rerun_exc:
        await service.rerun_single_node(str(wf_id), str(run_id), "n1", auth_context=auth_ctx, user_id=user_id)
    assert rerun_exc.value.status_code == expected_status

    with pytest.raises(HTTPException) as replay_exc:
        await service.replay_run(str(wf_id), str(run_id), auth_context=auth_ctx, user_id=user_id)
    assert replay_exc.value.status_code == expected_status

    if error == "denied":
        assert "restricted-mcp" in str(retry_exc.value.detail)
        assert "restricted-mcp" in str(rerun_exc.value.detail)
        assert "restricted-mcp" in str(replay_exc.value.detail)

    assert inserted == []
    launcher.launch_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_load_run_returns_matching_run_and_raises_404_on_invalid_or_missing(monkeypatch: pytest.MonkeyPatch):
    wf_id = PydanticObjectId()
    run_id = PydanticObjectId()
    matching_run = SimpleNamespace(id=run_id, workflow_definition_id=wf_id)

    service = WorkflowControlService(directive_queue=DirectiveQueue())

    # Invalid run_id → 404
    with pytest.raises(HTTPException) as invalid_exc:
        await service.load_run(str(wf_id), "not-an-object-id")
    assert invalid_exc.value.status_code == 404

    # Missing run → 404
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as missing_exc:
        await service.load_run(str(wf_id), str(run_id))
    assert missing_exc.value.status_code == 404

    # Wrong workflow_definition_id → 404
    monkeypatch.setattr(wcs.WorkflowRun, "get", AsyncMock(return_value=matching_run))
    with pytest.raises(HTTPException) as mismatch_exc:
        await service.load_run(str(PydanticObjectId()), str(run_id))
    assert mismatch_exc.value.status_code == 404

    # Matching run → returned as-is
    loaded = await service.load_run(str(wf_id), str(run_id))
    assert loaded is matching_run
