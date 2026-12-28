from __future__ import annotations

import logging

from beanie import PydanticObjectId
from fastapi import APIRouter, Depends, HTTPException

from registry.auth.dependencies import CurrentUser, UserContextDict
from registry.deps import get_acl_service, get_workflow_control_service
from registry.schemas.workflow_schemas import (
    DirectiveResponse,
    NodeRerunRequest,
    ResolveRequirementRequest,
    ResolveRequirementResponse,
    RetryRequest,
)
from registry.services.access_control_service import ACLService
from registry.services.workflow_control_service import WorkflowControlService
from registry_pkgs.models.extended_access_role import RegistryResourceType

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/workflows/{workflow_id}/runs/{run_id}",
    tags=["Workflow Control"],
)


async def _require_workflow_view(
    acl_service: ACLService,
    user_context: UserContextDict,
    workflow_id: str,
) -> None:
    """Enforce VIEWER (VIEW) permission on the parent workflow for run directives.

    Raises HTTPException(403) if the caller lacks VIEW; HTTPException(404) if the
    workflow_id is malformed.
    """
    try:
        workflow_oid = PydanticObjectId(workflow_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"Workflow {workflow_id!r} not found") from exc
    caller_user_id = user_context.get("user_id")
    if not caller_user_id:
        raise HTTPException(status_code=403, detail="User ID required")
    try:
        caller_oid = PydanticObjectId(caller_user_id)
    except Exception as exc:
        raise HTTPException(status_code=403, detail="User ID required") from exc
    await acl_service.check_user_permission(
        user_id=caller_oid,
        resource_type=RegistryResourceType.WORKFLOW,
        resource_id=workflow_oid,
        required_permission="VIEW",
    )


async def _require_run_actor(
    acl_service: ACLService,
    service: WorkflowControlService,
    user_context: UserContextDict,
    workflow_id: str,
    run_id: str,
    *,
    allow_workflow_editor: bool,
) -> None:
    """Authorize a caller to act on a specific workflow run.

    - The triggering user (matching ``run.triggering_user_id``) is always allowed.
    - When ``allow_workflow_editor`` is True, a caller with EDIT permission on the
      parent workflow is also allowed (raises 403 if denied, 503 if ACL is unavailable).
    - Otherwise raises 403. Runs with ``triggering_user_id is None`` match no caller.
    """
    run = await service.load_run(workflow_id, run_id)
    caller_user_id = user_context.get("user_id")
    if caller_user_id and run.triggering_user_id and run.triggering_user_id == caller_user_id:
        return
    if allow_workflow_editor:
        # workflow_id and user_id were already parsed by _require_workflow_view. The guard
        # stays because PydanticObjectId(None) mints a random id instead of raising.
        if not caller_user_id:
            raise HTTPException(
                status_code=403,
                detail="You do not have EDIT permissions for this resource.",
            )
        await acl_service.check_user_permission(
            user_id=PydanticObjectId(caller_user_id),
            resource_type=RegistryResourceType.WORKFLOW,
            resource_id=PydanticObjectId(workflow_id),
            required_permission="EDIT",
        )
        return
    raise HTTPException(
        status_code=403,
        detail="Only the user who triggered this run can resolve its approval gates",
    )


@router.post("/pause", response_model=DirectiveResponse)
async def pause_run(
    workflow_id: str,
    run_id: str,
    current_user: CurrentUser,
    service: WorkflowControlService = Depends(get_workflow_control_service),
    acl_service: ACLService = Depends(get_acl_service),
) -> DirectiveResponse:
    """Pause a running workflow run.

    Requires workflow VIEW plus being the run's triggering user or a workflow EDIT holder
    (returns 403 if denied, 503 if the EDIT ACL lookup is unavailable).

    The pause takes effect at the next step boundary — any step currently
    in-flight will complete before the run enters the PAUSED state in MongoDB.
    Idempotent: pausing an already-paused run returns 200.
    """
    try:
        await _require_workflow_view(acl_service, current_user, workflow_id)
        await _require_run_actor(
            acl_service,
            service,
            current_user,
            workflow_id,
            run_id,
            allow_workflow_editor=True,
        )
        run = await service.send_pause(workflow_id, run_id)
        return DirectiveResponse(run_id=str(run.id), status=run.status, message="Pause directive sent")
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Pause request failed for run %s", run_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post("/resume", response_model=DirectiveResponse)
async def resume_run(
    workflow_id: str,
    run_id: str,
    current_user: CurrentUser,
    service: WorkflowControlService = Depends(get_workflow_control_service),
    acl_service: ACLService = Depends(get_acl_service),
) -> DirectiveResponse:
    """Resume a paused workflow run.

    Requires workflow VIEW plus being the run's triggering user or a workflow EDIT holder
    (returns 403 if denied, 503 if the EDIT ACL lookup is unavailable).
    Returns 400 if the run is not currently in PAUSED status.
    """
    try:
        await _require_workflow_view(acl_service, current_user, workflow_id)
        await _require_run_actor(
            acl_service,
            service,
            current_user,
            workflow_id,
            run_id,
            allow_workflow_editor=True,
        )
        run = await service.send_resume(workflow_id, run_id)
        return DirectiveResponse(run_id=str(run.id), status=run.status, message="Resume directive sent")
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Resume request failed for run %s", run_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post("/cancel", response_model=DirectiveResponse)
async def cancel_run(
    workflow_id: str,
    run_id: str,
    current_user: CurrentUser,
    service: WorkflowControlService = Depends(get_workflow_control_service),
    acl_service: ACLService = Depends(get_acl_service),
) -> DirectiveResponse:
    """Cancel a running or paused workflow run.

    Requires workflow VIEW plus being the run's triggering user or a workflow EDIT holder
    (returns 403 if denied, 503 if the EDIT ACL lookup is unavailable).
    Idempotent: cancelling an already-cancelled run returns 200.
    Returns 400 if the run has already reached a terminal state (completed or failed).
    """
    try:
        await _require_workflow_view(acl_service, current_user, workflow_id)
        await _require_run_actor(
            acl_service,
            service,
            current_user,
            workflow_id,
            run_id,
            allow_workflow_editor=True,
        )
        run = await service.send_cancel(workflow_id, run_id)
        return DirectiveResponse(run_id=str(run.id), status=run.status, message="Cancel directive sent")
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Cancel request failed for run %s", run_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post("/retry", response_model=DirectiveResponse)
async def retry_run(
    workflow_id: str,
    run_id: str,
    body: RetryRequest,
    current_user: CurrentUser,
    service: WorkflowControlService = Depends(get_workflow_control_service),
    acl_service: ACLService = Depends(get_acl_service),
) -> DirectiveResponse:
    """Retry a finished workflow run from a specific node.

    Creates a child WorkflowRun that replays cached outputs for all nodes
    that completed successfully before *from_node_id*, then re-executes
    *from_node_id* and every subsequent node.

    Returns 400 if the run has not yet finished (still RUNNING or PAUSED).
    Returns 400 if *from_node_id* does not exist in the workflow definition.
    """
    user_id = current_user.get("user_id")

    try:
        await _require_workflow_view(acl_service, current_user, workflow_id)
        child_run = await service.send_retry(
            workflow_id,
            run_id,
            body.from_node_id,
            auth_context=current_user,
            user_id=user_id,
        )
        return DirectiveResponse(
            run_id=str(child_run.id),
            status=child_run.status,
            message=f"Retry run created from node {body.from_node_id!r}",
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Retry request failed for run %s", run_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post("/approve", response_model=ResolveRequirementResponse)
async def approve_run(
    workflow_id: str,
    run_id: str,
    body: ResolveRequirementRequest,
    current_user: CurrentUser,
    service: WorkflowControlService = Depends(get_workflow_control_service),
    acl_service: ACLService = Depends(get_acl_service),
) -> ResolveRequirementResponse:
    """Resolve a pending requirement on a run holding at an HITL gate.

    Carries a rich decision: confirm / reject / edit / user_input /
    route_select — mirroring agno's ``StepRequirement`` methods 1:1.

    Status codes:
    - ``200``  decision accepted; ``continue_run`` triggered in the background
    - ``400``  resolution / requirement type mismatch (e.g. EDIT on a non-output-review
               requirement); missing required field (editedOutput / userInput / selectedChoices)
    - ``403``  caller lacks ``workflows-control`` scope, lacks VIEW permission on the
               workflow, or is not the run's triggering user
    - ``404``  workflow, run, or step_id not found (incl. already-resolved requirement)
    - ``409``  run not in ``awaiting_approval`` (already resolved by someone else, timed out, completed)
    """
    try:
        await _require_workflow_view(acl_service, current_user, workflow_id)
        await _require_run_actor(
            acl_service,
            service,
            current_user,
            workflow_id,
            run_id,
            allow_workflow_editor=False,
        )
        run = await service.resolve_requirement(
            workflow_id,
            run_id,
            step_id=body.stepId,
            resolution=body.resolution,
            feedback=body.feedback,
            edited_output=body.editedOutput,
            user_input=body.userInput,
            selected_choices=body.selectedChoices,
            auth_context=current_user,
        )
        return ResolveRequirementResponse(
            runId=str(run.id),
            status=run.status,
            resolvedStepId=body.stepId,
            message=f"Requirement resolved as {body.resolution.value}; run resuming",
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Approve request failed for run %s", run_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post(
    "/nodes/{node_id}/rerun",
    response_model=DirectiveResponse,
    summary="Rerun Single Node",
    description=(
        "Rerun a single workflow node in isolation. Upstream nodes are replayed from cache; "
        "downstream nodes do NOT run. Creates a new child WorkflowRun."
    ),
    status_code=202,
)
async def rerun_node(
    workflow_id: str,
    run_id: str,
    node_id: str,
    current_user: CurrentUser,
    body: NodeRerunRequest | None = None,
    service: WorkflowControlService = Depends(get_workflow_control_service),
    acl_service: ACLService = Depends(get_acl_service),
) -> DirectiveResponse:
    """Rerun a single node of a completed/failed run (requires VIEW on the workflow).

    - Only top-level STEP nodes are supported.
    - Input to the target node comes from the previous node's last output_snapshot.
    - A new child WorkflowRun (trigger_source="node_rerun") is returned immediately.
    """
    user_id = current_user.get("user_id")

    try:
        await _require_workflow_view(acl_service, current_user, workflow_id)
        child_run = await service.rerun_single_node(
            workflow_id,
            run_id,
            node_id,
            auth_context=current_user,
            user_id=user_id,
        )
        return DirectiveResponse(
            run_id=str(child_run.id),
            status=child_run.status,
            message=f"Node {node_id!r} rerun queued as run {child_run.id}",
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Node rerun request failed for run %s node %s", run_id, node_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


@router.post(
    "/replay",
    response_model=DirectiveResponse,
    summary="Replay Workflow Run",
    description=(
        "Replay a workflow run from scratch using the same initial input. Creates a new child WorkflowRun linked to the source run via parent_run_id."
    ),
    status_code=202,
)
async def replay_run(
    workflow_id: str,
    run_id: str,
    current_user: CurrentUser,
    service: WorkflowControlService = Depends(get_workflow_control_service),
    acl_service: ACLService = Depends(get_acl_service),
) -> DirectiveResponse:
    """Replay a workflow run (requires VIEW on the workflow).

    Uses the same initial_input as the source run. Runs the current live workflow
    definition (not the snapshot), so definition updates are picked up.
    """
    user_id = current_user.get("user_id")

    try:
        await _require_workflow_view(acl_service, current_user, workflow_id)
        new_run = await service.replay_run(
            workflow_id,
            run_id,
            auth_context=current_user,
            user_id=user_id,
        )
        return DirectiveResponse(
            run_id=str(new_run.id),
            status=new_run.status,
            message=f"Replay queued as run {new_run.id}",
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Replay request failed for run %s", run_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc
