from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from registry.api.v1.workflow.control_routes import (
    approve_run,
    cancel_run,
    pause_run,
    replay_run,
    rerun_node,
    resume_run,
    retry_run,
)
from registry.schemas.workflow_schemas import ResolveRequirementRequest, RetryRequest
from registry.services.workflow_control_service import WorkflowControlService
from registry_pkgs.models.enums import RequirementResolution, WorkflowRunStatus


@pytest.fixture
def wf_id() -> str:
    """A valid ObjectId string for the workflow path parameter (ACL helper parses it)."""
    return str(PydanticObjectId())


@pytest.fixture
def sample_user_context():
    return {
        "user_id": str(PydanticObjectId()),
        "client_id": "registry-client",
        "username": "testuser",
        "groups": [],
        "scopes": ["registry-admin"],
        "auth_method": "jwt",
        "provider": "jwt",
        "auth_source": "jwt_auth",
    }


@pytest.fixture
def mock_acl():
    """ACL service whose VIEW check always passes."""
    acl = MagicMock()
    acl.check_user_permission = AsyncMock()
    return acl


@pytest.fixture
def mock_service(sample_user_context):
    """Return a WorkflowControlService with all directive methods mocked."""
    service = MagicMock(spec=WorkflowControlService)
    service.load_run = AsyncMock(
        return_value=_make_run(
            WorkflowRunStatus.RUNNING,
            triggering_user_id=sample_user_context["user_id"],
        )
    )
    service.send_pause = AsyncMock()
    service.send_resume = AsyncMock()
    service.send_cancel = AsyncMock()
    service.send_retry = AsyncMock()
    service.resolve_requirement = AsyncMock()
    service.rerun_single_node = AsyncMock()
    service.replay_run = AsyncMock()
    return service


def _make_run(
    status: WorkflowRunStatus = WorkflowRunStatus.RUNNING,
    *,
    triggering_user_id: str | None = None,
) -> SimpleNamespace:
    """Build a lightweight fake WorkflowRun."""
    return SimpleNamespace(
        id=PydanticObjectId(),
        status=status,
        triggering_user_id=triggering_user_id,
    )


@pytest.mark.asyncio
async def test_pause_run_success(wf_id, sample_user_context, mock_service, mock_acl):
    run = _make_run(WorkflowRunStatus.PAUSED)
    mock_service.send_pause.return_value = run

    result = await pause_run(
        workflow_id=wf_id,
        run_id="run-1",
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )

    mock_acl.check_user_permission.assert_awaited_once()
    mock_service.send_pause.assert_awaited_once_with(wf_id, "run-1")
    assert result.run_id == str(run.id)
    assert result.status == WorkflowRunStatus.PAUSED
    assert result.message == "Pause directive sent"


@pytest.mark.asyncio
async def test_pause_run_raises_http_exception(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.send_pause.side_effect = HTTPException(status_code=400, detail="bad state")

    with pytest.raises(HTTPException) as exc_info:
        await pause_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "bad state"


@pytest.mark.asyncio
async def test_pause_run_propagates_409_conflict(wf_id, sample_user_context, mock_service, mock_acl):
    # A concurrent state change surfaces as 409 from the service; the route must pass it
    # through unchanged (not re-wrap it as a 500).
    mock_service.send_pause.side_effect = HTTPException(
        status_code=409, detail="Run state changed concurrently; refresh and retry"
    )

    with pytest.raises(HTTPException) as exc_info:
        await pause_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 409
    assert "concurrently" in exc_info.value.detail


@pytest.mark.asyncio
async def test_cancel_run_propagates_409_conflict(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.send_cancel.side_effect = HTTPException(
        status_code=409, detail="Run state changed concurrently; refresh and retry"
    )

    with pytest.raises(HTTPException) as exc_info:
        await cancel_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_pause_run_wraps_unexpected_exception(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.send_pause.side_effect = RuntimeError("boom")

    with pytest.raises(HTTPException) as exc_info:
        await pause_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Internal server error"


@pytest.mark.asyncio
async def test_pause_run_forbidden_without_view(wf_id, sample_user_context, mock_service, mock_acl):
    """A caller lacking VIEW on the workflow is rejected before the directive is sent."""
    mock_acl.check_user_permission.side_effect = HTTPException(status_code=403, detail="no view")

    with pytest.raises(HTTPException) as exc_info:
        await pause_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403
    mock_service.send_pause.assert_not_awaited()


@pytest.mark.asyncio
async def test_resume_run_success(wf_id, sample_user_context, mock_service, mock_acl):
    run = _make_run(WorkflowRunStatus.RUNNING)
    mock_service.send_resume.return_value = run

    result = await resume_run(
        workflow_id=wf_id,
        run_id="run-1",
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )

    mock_service.send_resume.assert_awaited_once_with(wf_id, "run-1")
    assert result.run_id == str(run.id)
    assert result.status == WorkflowRunStatus.RUNNING
    assert result.message == "Resume directive sent"


@pytest.mark.asyncio
async def test_resume_run_raises_http_exception(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.send_resume.side_effect = HTTPException(status_code=400, detail="not paused")

    with pytest.raises(HTTPException) as exc_info:
        await resume_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_resume_run_wraps_unexpected_exception(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.send_resume.side_effect = ValueError("unexpected")

    with pytest.raises(HTTPException) as exc_info:
        await resume_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 500


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cancel_run_success(wf_id, sample_user_context, mock_service, mock_acl):
    run = _make_run(WorkflowRunStatus.CANCELLED)
    mock_service.send_cancel.return_value = run

    result = await cancel_run(
        workflow_id=wf_id,
        run_id="run-1",
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )

    mock_service.send_cancel.assert_awaited_once_with(wf_id, "run-1")
    assert result.run_id == str(run.id)
    assert result.status == WorkflowRunStatus.CANCELLED
    assert result.message == "Cancel directive sent"


@pytest.mark.asyncio
async def test_cancel_run_raises_http_exception(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.send_cancel.side_effect = HTTPException(status_code=400, detail="already terminal")

    with pytest.raises(HTTPException) as exc_info:
        await cancel_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_cancel_run_wraps_unexpected_exception(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.send_cancel.side_effect = ConnectionError("network fail")

    with pytest.raises(HTTPException) as exc_info:
        await cancel_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 500


# ---------------------------------------------------------------------------
# Retry
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_retry_run_success(wf_id, sample_user_context, mock_service, mock_acl):
    child_run = _make_run(WorkflowRunStatus.PENDING)
    mock_service.send_retry.return_value = child_run

    body = RetryRequest(from_node_id="node-2")

    result = await retry_run(
        workflow_id=wf_id,
        run_id="run-1",
        body=body,
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )

    mock_service.send_retry.assert_awaited_once_with(
        wf_id,
        "run-1",
        "node-2",
        auth_context=sample_user_context,
        user_id=sample_user_context["user_id"],
    )
    assert result.run_id == str(child_run.id)
    assert result.status == WorkflowRunStatus.PENDING
    assert "node-2" in result.message


@pytest.mark.asyncio
async def test_retry_run_raises_http_exception(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.send_retry.side_effect = HTTPException(status_code=400, detail="not finished")

    body = RetryRequest(from_node_id="node-1")

    with pytest.raises(HTTPException) as exc_info:
        await retry_run(
            workflow_id=wf_id,
            run_id="run-1",
            body=body,
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_retry_run_wraps_unexpected_exception(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.send_retry.side_effect = OSError("disk full")

    body = RetryRequest(from_node_id="node-1")

    with pytest.raises(HTTPException) as exc_info:
        await retry_run(
            workflow_id=wf_id,
            run_id="run-1",
            body=body,
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 500


# ---------------------------------------------------------------------------
# Approve (HITL): /approve → resolve_requirement with 5-way resolution
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_approve_run_confirm_calls_resolve_requirement(wf_id, sample_user_context, mock_service, mock_acl):
    run = _make_run(WorkflowRunStatus.RUNNING)
    mock_service.resolve_requirement.return_value = run

    result = await approve_run(
        workflow_id=wf_id,
        run_id="run-1",
        body=ResolveRequirementRequest(stepId="node-1", resolution=RequirementResolution.CONFIRM),
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )

    mock_service.resolve_requirement.assert_awaited_once_with(
        wf_id,
        "run-1",
        step_id="node-1",
        resolution=RequirementResolution.CONFIRM,
        feedback=None,
        edited_output=None,
        user_input=None,
        selected_choices=None,
        auth_context=sample_user_context,
    )
    assert result.resolvedStepId == "node-1"
    assert "confirm" in result.message


@pytest.mark.asyncio
async def test_approve_run_edit_passes_edited_output(wf_id, sample_user_context, mock_service, mock_acl):
    run = _make_run(WorkflowRunStatus.RUNNING)
    mock_service.resolve_requirement.return_value = run

    await approve_run(
        workflow_id=wf_id,
        run_id="run-1",
        body=ResolveRequirementRequest(
            stepId="node-1",
            resolution=RequirementResolution.EDIT,
            editedOutput={"content": "human-edited content"},
        ),
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )
    call_kwargs = mock_service.resolve_requirement.await_args.kwargs
    assert call_kwargs["resolution"] == RequirementResolution.EDIT
    assert call_kwargs["edited_output"] == {"content": "human-edited content"}


@pytest.mark.asyncio
async def test_approve_run_user_input_passes_form_data(wf_id, sample_user_context, mock_service, mock_acl):
    run = _make_run(WorkflowRunStatus.RUNNING)
    mock_service.resolve_requirement.return_value = run

    await approve_run(
        workflow_id=wf_id,
        run_id="run-1",
        body=ResolveRequirementRequest(
            stepId="node-2",
            resolution=RequirementResolution.USER_INPUT,
            userInput={"discount_pct": 15},
        ),
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )
    call_kwargs = mock_service.resolve_requirement.await_args.kwargs
    assert call_kwargs["resolution"] == RequirementResolution.USER_INPUT
    assert call_kwargs["user_input"] == {"discount_pct": 15}


@pytest.mark.asyncio
async def test_approve_run_forbidden_without_view(wf_id, sample_user_context, mock_service, mock_acl):
    mock_acl.check_user_permission.side_effect = HTTPException(status_code=403, detail="no view")

    with pytest.raises(HTTPException) as exc_info:
        await approve_run(
            workflow_id=wf_id,
            run_id="run-1",
            body=ResolveRequirementRequest(stepId="node-1", resolution=RequirementResolution.CONFIRM),
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403
    mock_service.resolve_requirement.assert_not_awaited()


@pytest.mark.asyncio
async def test_approve_run_conflict_returns_409(wf_id, sample_user_context, mock_service, mock_acl):
    """Run not in awaiting_approval → 409 from service propagates."""
    mock_service.resolve_requirement.side_effect = HTTPException(status_code=409, detail="state changed")

    with pytest.raises(HTTPException) as exc_info:
        await approve_run(
            workflow_id=wf_id,
            run_id="run-1",
            body=ResolveRequirementRequest(stepId="node-1", resolution=RequirementResolution.CONFIRM),
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_approve_run_reject_calls_resolve_requirement(wf_id, sample_user_context, mock_service, mock_acl):
    """Reject resolution must forward feedback to the service layer."""
    run = _make_run(WorkflowRunStatus.RUNNING)
    mock_service.resolve_requirement.return_value = run

    await approve_run(
        workflow_id=wf_id,
        run_id="run-1",
        body=ResolveRequirementRequest(
            stepId="node-1",
            resolution=RequirementResolution.REJECT,
            feedback="Try again with more context",
        ),
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )

    call_kwargs = mock_service.resolve_requirement.await_args.kwargs
    assert call_kwargs["resolution"] == RequirementResolution.REJECT
    assert call_kwargs["feedback"] == "Try again with more context"


@pytest.mark.asyncio
async def test_approve_run_reject_with_retry_policy(wf_id, sample_user_context, mock_service, mock_acl):
    """When the gate is configured with on_reject=retry, a reject decision must set
    confirmed=False so agno's continue_run can re-execute the step (bounded by
    max_retries)."""
    run = _make_run(WorkflowRunStatus.RUNNING)
    mock_service.resolve_requirement.return_value = run

    result = await approve_run(
        workflow_id=wf_id,
        run_id="run-1",
        body=ResolveRequirementRequest(stepId="node-1", resolution=RequirementResolution.REJECT),
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )

    mock_service.resolve_requirement.assert_awaited_once_with(
        wf_id,
        "run-1",
        step_id="node-1",
        resolution=RequirementResolution.REJECT,
        feedback=None,
        edited_output=None,
        user_input=None,
        selected_choices=None,
        auth_context=sample_user_context,
    )
    assert result.resolvedStepId == "node-1"
    assert "reject" in result.message


@pytest.mark.asyncio
async def test_rerun_node_success(wf_id, sample_user_context, mock_service, mock_acl):
    child_run = _make_run(WorkflowRunStatus.PENDING)
    mock_service.rerun_single_node = AsyncMock(return_value=child_run)

    result = await rerun_node(
        workflow_id=wf_id,
        run_id="run-1",
        node_id="node-3",
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )

    mock_service.rerun_single_node.assert_awaited_once_with(
        wf_id,
        "run-1",
        "node-3",
        auth_context=sample_user_context,
        user_id=sample_user_context["user_id"],
    )
    assert result.run_id == str(child_run.id)
    assert result.status == WorkflowRunStatus.PENDING
    assert "node-3" in result.message


@pytest.mark.asyncio
async def test_rerun_node_forbidden_without_view(wf_id, sample_user_context, mock_service, mock_acl):
    mock_acl.check_user_permission.side_effect = HTTPException(status_code=403, detail="Forbidden")

    with pytest.raises(HTTPException) as exc_info:
        await rerun_node(
            workflow_id=wf_id,
            run_id="run-1",
            node_id="node-3",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_rerun_node_wraps_unexpected_exception(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.rerun_single_node = AsyncMock(side_effect=OSError("disk full"))

    with pytest.raises(HTTPException) as exc_info:
        await rerun_node(
            workflow_id=wf_id,
            run_id="run-1",
            node_id="node-3",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 500


# ---------------------------------------------------------------------------
# replay_run: POST /replay
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_replay_run_success(wf_id, sample_user_context, mock_service, mock_acl):
    new_run = _make_run(WorkflowRunStatus.PENDING)
    mock_service.replay_run = AsyncMock(return_value=new_run)

    result = await replay_run(
        workflow_id=wf_id,
        run_id="run-1",
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )

    mock_service.replay_run.assert_awaited_once_with(
        wf_id,
        "run-1",
        auth_context=sample_user_context,
        user_id=sample_user_context["user_id"],
    )
    assert result.run_id == str(new_run.id)
    assert result.status == WorkflowRunStatus.PENDING
    assert str(new_run.id) in result.message


@pytest.mark.asyncio
async def test_replay_run_forbidden_without_view(wf_id, sample_user_context, mock_service, mock_acl):
    mock_acl.check_user_permission.side_effect = HTTPException(status_code=403, detail="Forbidden")

    with pytest.raises(HTTPException) as exc_info:
        await replay_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_replay_run_wraps_unexpected_exception(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.replay_run = AsyncMock(side_effect=RuntimeError("boom"))

    with pytest.raises(HTTPException) as exc_info:
        await replay_run(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 500


# ---------------------------------------------------------------------------
# AS-2094: Run actor authorization (approve / pause / resume / cancel)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_approve_run_forbidden_for_non_triggering_viewer(wf_id, sample_user_context, mock_service, mock_acl):
    other_user_id = str(PydanticObjectId())
    mock_service.load_run.return_value = _make_run(
        WorkflowRunStatus.AWAITING_APPROVAL,
        triggering_user_id=other_user_id,
    )

    with pytest.raises(HTTPException) as exc_info:
        await approve_run(
            workflow_id=wf_id,
            run_id="run-1",
            body=ResolveRequirementRequest(stepId="node-1", resolution=RequirementResolution.CONFIRM),
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403
    assert "triggered this run" in exc_info.value.detail
    mock_service.resolve_requirement.assert_not_awaited()
    # Must NOT fall back to an EDIT check on approve
    mock_acl.check_user_permission.assert_awaited_once()
    assert mock_acl.check_user_permission.await_args.kwargs["required_permission"] == "VIEW"


@pytest.mark.asyncio
async def test_approve_run_forbidden_for_non_triggering_editor_or_owner(
    wf_id, sample_user_context, mock_service, mock_acl
):
    """Even workflow EDIT/OWNER holders cannot resolve another user's HITL gate."""
    from registry_pkgs.access_control import ResourcePermissions

    other_user_id = str(PydanticObjectId())
    mock_acl.check_user_permission.return_value = ResourcePermissions(VIEW=True, EDIT=True, DELETE=True, SHARE=True)
    mock_service.load_run.return_value = _make_run(
        WorkflowRunStatus.AWAITING_APPROVAL,
        triggering_user_id=other_user_id,
    )

    with pytest.raises(HTTPException) as exc_info:
        await approve_run(
            workflow_id=wf_id,
            run_id="run-1",
            body=ResolveRequirementRequest(stepId="node-1", resolution=RequirementResolution.CONFIRM),
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403
    mock_service.resolve_requirement.assert_not_awaited()


@pytest.mark.asyncio
async def test_approve_run_forbidden_when_triggering_user_id_is_none(
    wf_id, sample_user_context, mock_service, mock_acl
):
    mock_service.load_run.return_value = _make_run(
        WorkflowRunStatus.AWAITING_APPROVAL,
        triggering_user_id=None,
    )

    with pytest.raises(HTTPException) as exc_info:
        await approve_run(
            workflow_id=wf_id,
            run_id="run-1",
            body=ResolveRequirementRequest(stepId="node-1", resolution=RequirementResolution.CONFIRM),
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403
    mock_service.resolve_requirement.assert_not_awaited()


@pytest.mark.asyncio
async def test_approve_run_propagates_404_when_run_missing(wf_id, sample_user_context, mock_service, mock_acl):
    mock_service.load_run.side_effect = HTTPException(status_code=404, detail="WorkflowRun 'run-1' not found")

    with pytest.raises(HTTPException) as exc_info:
        await approve_run(
            workflow_id=wf_id,
            run_id="run-1",
            body=ResolveRequirementRequest(stepId="node-1", resolution=RequirementResolution.CONFIRM),
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 404
    mock_service.resolve_requirement.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route_fn", "service_method", "result_status"),
    [
        (pause_run, "send_pause", WorkflowRunStatus.PAUSED),
        (resume_run, "send_resume", WorkflowRunStatus.RUNNING),
        (cancel_run, "send_cancel", WorkflowRunStatus.CANCELLED),
    ],
)
async def test_directives_allow_non_triggering_workflow_editor(
    wf_id,
    sample_user_context,
    mock_service,
    mock_acl,
    route_fn,
    service_method,
    result_status,
):
    other_user_id = str(PydanticObjectId())
    mock_service.load_run.return_value = _make_run(WorkflowRunStatus.RUNNING, triggering_user_id=other_user_id)
    getattr(mock_service, service_method).return_value = _make_run(result_status, triggering_user_id=other_user_id)

    result = await route_fn(
        workflow_id=wf_id,
        run_id="run-1",
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )

    assert result.status == result_status
    assert mock_acl.check_user_permission.await_count == 2
    perms = [call.kwargs["required_permission"] for call in mock_acl.check_user_permission.await_args_list]
    assert perms == ["VIEW", "EDIT"]
    getattr(mock_service, service_method).assert_awaited_once_with(wf_id, "run-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route_fn", "service_method", "edit_error_status"),
    [
        (pause_run, "send_pause", 403),
        (resume_run, "send_resume", 403),
        (cancel_run, "send_cancel", 403),
        (pause_run, "send_pause", 503),
        (resume_run, "send_resume", 503),
        (cancel_run, "send_cancel", 503),
    ],
)
async def test_directives_reject_non_triggering_viewer_or_unavailable_edit_acl(
    wf_id,
    sample_user_context,
    mock_service,
    mock_acl,
    route_fn,
    service_method,
    edit_error_status,
):
    other_user_id = str(PydanticObjectId())
    mock_service.load_run.return_value = _make_run(WorkflowRunStatus.RUNNING, triggering_user_id=other_user_id)
    mock_acl.check_user_permission.side_effect = [
        None,  # VIEW passes
        HTTPException(status_code=edit_error_status, detail="edit check failed"),
    ]

    with pytest.raises(HTTPException) as exc_info:
        await route_fn(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == edit_error_status
    getattr(mock_service, service_method).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        ResolveRequirementRequest(stepId="node-1", resolution=RequirementResolution.CONFIRM),
        ResolveRequirementRequest(stepId="node-1", resolution=RequirementResolution.REJECT, feedback="nope"),
        ResolveRequirementRequest(
            stepId="node-1",
            resolution=RequirementResolution.EDIT,
            editedOutput={"content": "injected"},
        ),
        ResolveRequirementRequest(
            stepId="node-1",
            resolution=RequirementResolution.USER_INPUT,
            userInput={"key": "injected"},
        ),
        ResolveRequirementRequest(
            stepId="node-1",
            resolution=RequirementResolution.ROUTE_SELECT,
            selectedChoices=["branch-b"],
        ),
    ],
)
async def test_approve_run_blocks_all_five_resolutions_for_non_triggering_user(
    wf_id,
    sample_user_context,
    mock_service,
    mock_acl,
    body,
):
    other_user_id = str(PydanticObjectId())
    mock_service.load_run.return_value = _make_run(
        WorkflowRunStatus.AWAITING_APPROVAL,
        triggering_user_id=other_user_id,
    )

    with pytest.raises(HTTPException) as exc_info:
        await approve_run(
            workflow_id=wf_id,
            run_id="run-1",
            body=body,
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403
    mock_service.resolve_requirement.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route_fn", "service_method", "result_status"),
    [
        (pause_run, "send_pause", WorkflowRunStatus.PAUSED),
        (resume_run, "send_resume", WorkflowRunStatus.RUNNING),
        (cancel_run, "send_cancel", WorkflowRunStatus.CANCELLED),
    ],
)
async def test_directives_on_orphan_run_allow_editor_and_reject_viewer(
    wf_id,
    sample_user_context,
    mock_service,
    mock_acl,
    route_fn,
    service_method,
    result_status,
):
    """Runs with triggering_user_id=None can still be paused/resumed/cancelled by EDIT holders, not VIEW-only callers."""
    mock_service.load_run.return_value = _make_run(WorkflowRunStatus.RUNNING, triggering_user_id=None)
    getattr(mock_service, service_method).return_value = _make_run(result_status, triggering_user_id=None)

    # EDIT holder succeeds
    result = await route_fn(
        workflow_id=wf_id,
        run_id="run-1",
        current_user=sample_user_context,
        service=mock_service,
        acl_service=mock_acl,
    )
    assert result.status == result_status

    # VIEW-only caller fails with 403
    mock_acl.check_user_permission.reset_mock()
    getattr(mock_service, service_method).reset_mock()
    mock_acl.check_user_permission.side_effect = [
        None,
        HTTPException(status_code=403, detail="no edit"),
    ]
    with pytest.raises(HTTPException) as exc_info:
        await route_fn(
            workflow_id=wf_id,
            run_id="run-1",
            current_user=sample_user_context,
            service=mock_service,
            acl_service=mock_acl,
        )
    assert exc_info.value.status_code == 403
    getattr(mock_service, service_method).assert_not_awaited()


@pytest.mark.asyncio
async def test_require_run_actor_never_matches_none_caller_to_none_triggering_user(wf_id, mock_service, mock_acl):
    from registry.api.v1.workflow.control_routes import _require_run_actor

    mock_service.load_run.return_value = _make_run(WorkflowRunStatus.AWAITING_APPROVAL, triggering_user_id=None)
    user_without_id = {"user_id": None, "username": "anon", "scopes": ["workflows-control"]}

    with pytest.raises(HTTPException) as approve_exc:
        await _require_run_actor(
            mock_acl,
            mock_service,
            user_without_id,
            wf_id,
            "run-1",
            allow_workflow_editor=False,
        )
    assert approve_exc.value.status_code == 403

    with pytest.raises(HTTPException) as directive_exc:
        await _require_run_actor(
            mock_acl,
            mock_service,
            user_without_id,
            wf_id,
            "run-1",
            allow_workflow_editor=True,
        )
    assert directive_exc.value.status_code == 403
    mock_acl.check_user_permission.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_user_id", [None, "", "not-an-oid"])
async def test_require_workflow_view_rejects_missing_or_invalid_user_id(wf_id, mock_acl, bad_user_id):
    from registry.api.v1.workflow.control_routes import _require_workflow_view

    with pytest.raises(HTTPException) as exc_info:
        await _require_workflow_view(mock_acl, {"user_id": bad_user_id}, wf_id)

    assert exc_info.value.status_code == 403
    mock_acl.check_user_permission.assert_not_awaited()
