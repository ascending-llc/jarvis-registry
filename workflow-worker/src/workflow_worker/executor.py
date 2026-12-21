import asyncio
import logging
from datetime import UTC, datetime, timedelta

from beanie import PydanticObjectId

from registry_pkgs.database.leased_job import Lease, interruptible_sleep
from registry_pkgs.models import ScheduleDisabledReason, WorkflowDefinition, WorkflowRun, WorkflowSchedule
from registry_pkgs.models.enums import WorkflowRunStatus
from registry_pkgs.types import UserContextDict
from registry_pkgs.workflows.helpers import extract_user_text
from registry_pkgs.workflows.run_access import (
    RunAccessDenialReason,
    RunAccessDeniedError,
    check_run_principal_access,
)
from registry_pkgs.workflows.run_lease import (
    LEASED_RUN_STATUSES,
    LeasedRunStateWriter,
    execute_leased_run,
    workflow_run_lease_repository,
)
from registry_pkgs.workflows.runner import WorkflowRunner
from registry_pkgs.workflows.schedule_repository import WorkflowScheduleRepository
from registry_pkgs.workflows.scheduling import calculate_next_run_at
from registry_pkgs.workflows.types import WorkflowConfigError
from registry_pkgs.workflows.versions import (
    PreparedWorkflowRunDefinition,
    WorkflowVersionNotFoundError,
    resolve_workflow_version,
)

logger = logging.getLogger(__name__)

_MINIMUM_HEARTBEAT_INTERVAL_SECONDS = 1.0
_WORKER_SHUTDOWN_REASON = "Interrupted by workflow-worker shutdown; retry the run"
_DENIAL_TO_DISABLED_REASON: dict[RunAccessDenialReason, ScheduleDisabledReason] = {
    RunAccessDenialReason.NO_PRINCIPAL: ScheduleDisabledReason.RUN_AS_USER_NOT_FOUND,
    RunAccessDenialReason.USER_NOT_FOUND: ScheduleDisabledReason.RUN_AS_USER_NOT_FOUND,
    RunAccessDenialReason.WORKFLOW_PERMISSION: ScheduleDisabledReason.WORKFLOW_ACCESS_REVOKED,
    RunAccessDenialReason.EXECUTOR: ScheduleDisabledReason.EXECUTOR_ACCESS_REVOKED,
}


async def _renew_lease(
    repository: WorkflowScheduleRepository,
    schedule_id: PydanticObjectId,
    lease_token: str,
    lease_seconds: int,
    stop_event: asyncio.Event,
) -> None:
    """Heartbeat loop that extends locked_until every lease/3 seconds.

    Runs outside the semaphore so the lease stays alive while waiting for concurrency capacity.

    Tolerant of transient Mongo errors: a failed ``renew_claim`` is logged and retried next
    interval rather than abandoning the claim. Only two things end the loop early:
      * the fencing token no longer matches (``matched == 0``): another worker took over;
      * ``last_renewed_until`` has passed: every renewal since the last success failed long enough
        that the schedule lock has actually lapsed, so the next occurrence may overlap this run.

    Either way the run keeps executing — losing the *schedule* claim only risks one overlapping
    occurrence (nothing enforces non-overlap); the run itself is protected by its own run lease.
    """
    interval = max(_MINIMUM_HEARTBEAT_INTERVAL_SECONDS, lease_seconds / 3)
    last_renewed_until = datetime.now(UTC) + timedelta(seconds=lease_seconds)
    while not stop_event.is_set():
        if await interruptible_sleep(stop_event, interval):
            return
        now = datetime.now(UTC)
        if now >= last_renewed_until:
            logger.warning(
                "Schedule claim %s lapsed while renewing; the next occurrence may overlap this run",
                schedule_id,
            )
            return
        try:
            matched = await repository.renew_claim(schedule_id, lease_token, lease_seconds)
        except Exception:
            logger.warning("Failed to renew lease for workflow schedule %s; retrying", schedule_id, exc_info=True)
            continue
        if not matched:
            logger.warning("Lease lost while renewing workflow schedule %s", schedule_id)
            return
        last_renewed_until = now + timedelta(seconds=lease_seconds)


async def run_bounded(
    schedule: WorkflowSchedule,
    semaphore: asyncio.Semaphore,
    runner: WorkflowRunner,
    repository: WorkflowScheduleRepository,
    lease_owner: str,
    executing: set[asyncio.Task[None]],
    lease_seconds: int = 300,
) -> None:
    """Entry point for executing a claimed schedule with concurrency control.

    Starts the heartbeat BEFORE acquiring the semaphore so the lease stays alive while queued for
    capacity. The semaphore gates actual execution; the heartbeat is stopped in finally to
    guarantee cleanup.

    Registers this task in ``executing`` only once past the semaphore, so shutdown drain can tell a
    running task from one still queued. A task cancelled *while queued* releases its schedule claim
    (``next_run_at`` untouched) so a peer worker picks the occurrence up immediately.
    """
    if not schedule.lease_token:
        logger.error("Claimed workflow schedule %s has no lease token", schedule.id)
        return
    stop_event = asyncio.Event()
    heartbeat = asyncio.create_task(
        _renew_lease(repository, schedule.id, schedule.lease_token, lease_seconds, stop_event),
    )
    entered = False
    current = asyncio.current_task()
    try:
        async with semaphore:
            entered = True
            if current is not None:
                executing.add(current)
            try:
                await _execute_schedule(schedule, runner, repository, lease_owner)
            finally:
                if current is not None:
                    executing.discard(current)
    except asyncio.CancelledError:
        if not entered:
            # Cancelled while still queued on the semaphore (never executed): release the claim so
            # another worker can run this occurrence now instead of waiting for the lock to expire.
            await repository.release_claim(schedule.id, schedule.lease_token)
        raise
    finally:
        stop_event.set()
        await asyncio.gather(heartbeat, return_exceptions=True)


async def _load_current_claim(
    schedule: WorkflowSchedule,
    repository: WorkflowScheduleRepository,
) -> WorkflowSchedule | None:
    """Re-read the schedule with lease_token + enabled check before execution.

    Guards against the window between claim and execution where the schedule
    could have been disabled or its lease stolen by another worker.
    """
    return await repository.load_claim(schedule.id, schedule.lease_token)


async def _create_scheduled_run(
    claimed: WorkflowSchedule,
    prepared: PreparedWorkflowRunDefinition,
    repository: WorkflowScheduleRepository,
    lease_owner: str,
) -> tuple[WorkflowRun, Lease] | None:
    """Atomically advance next_run_at and insert a run that is born already leased by this worker.

    The run is minted with lease fields (owner/token/expires_at) so it has an owner the instant it
    is inserted — AS-1909's reaper never treats a worker-executed run as an unowned orphan. The
    fenced update also checks cron_expression, timezone, workflow_version, run_as_user_id, and
    initial_input haven't changed since claim, preventing a stale next_run_at or wrong identity
    from being written if the user updated the schedule concurrently.

    If shutdown cancels the insert transaction, it may still have committed. The run is then failed
    (fenced by its lease, so a no-op when it was never inserted) and recorded on the schedule, which
    also releases the claim.

    Returns ``(run, lease)``, or None if the fencing check fails.
    """
    next_run_at = calculate_next_run_at(claimed.cron_expression, claimed.timezone)
    run_id = PydanticObjectId()
    lease = workflow_run_lease_repository.new_lease(lease_owner, doc_id=run_id)
    run = WorkflowRun(
        id=run_id,
        **workflow_run_lease_repository.insert_fields(lease),
        workflow_definition_id=PydanticObjectId(prepared.workflow_id),
        workflow_version=prepared.version,
        status=WorkflowRunStatus.PENDING,
        trigger_source="schedule",
        initial_input=claimed.initial_input,
        definition_snapshot=prepared.snapshot,
        triggering_user_id=str(claimed.run_as_user_id),
    )
    try:
        inserted = await repository.advance_and_insert_run(claimed, run, next_run_at)
    except asyncio.CancelledError:
        failed = await workflow_run_lease_repository.transition(
            lease,
            {
                "status": WorkflowRunStatus.FAILED.value,
                "error_summary": _WORKER_SHUTDOWN_REASON,
                "finished_at": datetime.now(UTC),
            },
            release=True,
        )
        if failed:
            await repository.finish_claim(claimed.id, claimed.lease_token, run_id, WorkflowRunStatus.FAILED)
        raise
    return (run, lease) if inserted else None


async def _prepare_scheduled_run(
    schedule: WorkflowSchedule,
    repository: WorkflowScheduleRepository,
    lease_owner: str,
) -> tuple[WorkflowSchedule, PreparedWorkflowRunDefinition, WorkflowRun, Lease] | None:
    """Validate the claim, resolve the pinned workflow version, check run-as access, and create the leased run.

    Returns None (skip, no error) when:
    1. Lease was lost or schedule disabled between claim and execution
    2. Workflow definition is missing or disabled — auto-disables with WORKFLOW_UNAVAILABLE
    3. Schedule has no pinned version or run_as_user_id — fail-closed auto-disable with VERSION_NOT_PINNED
    4. Pinned workflow version no longer exists — auto-disables with VERSION_NOT_FOUND
    5. Run-as user is missing or lacks workflow/executor VIEW — auto-disables with the mapped reason
    6. Transient user/executor/ACL lookup outage — skips this occurrence and advances next_run_at
    7. Schedule was concurrently modified (cron/tz/version/run_as/input changed) — skip this cycle
    """
    claimed = await _load_current_claim(schedule, repository)
    if claimed is None:
        return None
    definition = await WorkflowDefinition.get(claimed.workflow_definition_id)
    if definition is None or not definition.enabled:
        await repository.disable_claim(
            claimed.id,
            claimed.lease_token,
            ScheduleDisabledReason.WORKFLOW_UNAVAILABLE,
        )
        logger.warning(
            "Schedule %s skipped: workflow %s is missing or disabled",
            claimed.id,
            claimed.workflow_definition_id,
        )
        return None
    if claimed.workflow_version is None or claimed.run_as_user_id is None:
        disabled = await repository.disable_claim(
            claimed.id,
            claimed.lease_token,
            ScheduleDisabledReason.VERSION_NOT_PINNED,
            extra_filter={
                "workflow_version": claimed.workflow_version,
                "run_as_user_id": claimed.run_as_user_id,
            },
        )
        if disabled:
            logger.warning(
                "Schedule %s has no pinned version; re-confirm required",
                claimed.id,
            )
        else:
            logger.info("Schedule %s was modified before disable; skipping this cycle", claimed.id)
        return None
    try:
        prepared = await resolve_workflow_version(definition, claimed.workflow_version)
    except WorkflowVersionNotFoundError:
        disabled = await repository.disable_claim(
            claimed.id,
            claimed.lease_token,
            ScheduleDisabledReason.VERSION_NOT_FOUND,
            extra_filter={"workflow_version": claimed.workflow_version},
        )
        if disabled:
            logger.warning(
                "Schedule %s skipped: pinned version %s of workflow %s not found",
                claimed.id,
                claimed.workflow_version,
                claimed.workflow_definition_id,
            )
        else:
            logger.info("Schedule %s was modified before disable; skipping this cycle", claimed.id)
        return None
    try:
        await check_run_principal_access(
            str(claimed.run_as_user_id),
            prepared.definition,
            workflow_permission="VIEW",
        )
    except RunAccessDeniedError as exc:
        disabled_reason = _DENIAL_TO_DISABLED_REASON[exc.reason]
        disabled = await repository.disable_claim(
            claimed.id,
            claimed.lease_token,
            disabled_reason,
            extra_filter={
                "workflow_version": claimed.workflow_version,
                "run_as_user_id": claimed.run_as_user_id,
            },
        )
        if disabled:
            logger.warning(
                "Schedule %s disabled during preflight: reason=%s key=%s",
                claimed.id,
                disabled_reason.value,
                exc.key,
            )
        else:
            logger.info("Schedule %s was modified before disable; skipping this cycle", claimed.id)
        return None
    except RuntimeError as exc:
        next_run_at = calculate_next_run_at(claimed.cron_expression, claimed.timezone)
        skipped = await repository.skip_occurrence(
            claimed.id,
            claimed.lease_token,
            next_run_at,
            extra_filter={
                "cron_expression": claimed.cron_expression,
                "timezone": claimed.timezone,
            },
        )
        if not skipped:
            # A concurrent cron/timezone edit recalculated next_run_at while keeping lease_token;
            # release the claim without touching the new deadline (no-op if lease was cleared).
            await repository.release_claim(claimed.id, claimed.lease_token)
        logger.warning(
            "Schedule %s skipped occurrence due to transient access-check outage: %s",
            claimed.id,
            exc,
        )
        return None
    created = await _create_scheduled_run(claimed, prepared, repository, lease_owner)
    if created is None:
        logger.info("Schedule %s was modified during claim; skipping this cycle", claimed.id)
        return None
    run, lease = created
    return claimed, prepared, run, lease


async def _read_run_status(run_id: PydanticObjectId) -> WorkflowRunStatus:
    """Projected read of a run's current status, for when execute_leased_run reports no result.

    After lease loss, the persisted status may still be non-terminal until the reaper finalizes
    the run. Defaults to FAILED if the run has vanished.
    """
    document = await WorkflowRun.get_pymongo_collection().find_one({"_id": run_id}, {"status": 1})
    if document is None:
        return WorkflowRunStatus.FAILED
    return WorkflowRunStatus(document["status"])


async def _finish_schedule(
    schedule: WorkflowSchedule,
    run: WorkflowRun | None,
    final_status: WorkflowRunStatus,
    repository: WorkflowScheduleRepository,
) -> None:
    """Release the lease and record last_run metadata, fenced by lease_token.

    If matched_count == 0 the lease was already superseded — log and move on.
    """
    matched = await repository.finish_claim(
        schedule.id,
        schedule.lease_token,
        run.id if run is not None else None,
        final_status,
    )
    if not matched:
        logger.info("Schedule %s was deleted or its lease was superseded before completion", schedule.id)


def _scheduled_run_auth_context(run_as_user_id: PydanticObjectId) -> UserContextDict:
    """Build the auth_context a scheduled run presents to mcp_headers_provider.

    There is no live user session for a schedule-triggered run; user_id (the only field
    build_authenticated_headers requires) is the WorkflowSchedule's ``run_as_user_id`` (the last
    confirmer). The remaining fields are placeholders — a scheduled run has no scopes/groups to
    contribute, and the provider's OAuth path keys solely off user_id.
    """
    return UserContextDict(
        user_id=str(run_as_user_id),
        client_id="workflow-worker",
        username=None,
        groups=[],
        scopes=[],
        auth_method="schedule",
        provider="workflow-worker",
        auth_source="workflow_schedule",
    )


async def _execute_schedule(
    schedule: WorkflowSchedule,
    runner: WorkflowRunner,
    repository: WorkflowScheduleRepository,
    lease_owner: str,
) -> None:
    """Orchestrate the full lifecycle: prepare → run under the run lease → finish.

    If _prepare returns None (workflow gone, lease lost, etc.) exits silently without calling
    _finish_schedule — no run was created, nothing to clean up. If shutdown cancels _prepare, the
    claim is released so a peer worker picks the occurrence up now (a no-op when
    _create_scheduled_run already finished the claim for a run it inserted).

    The run executes under ``execute_leased_run``, which heartbeats the run lease, and on shutdown
    or an escaped error writes FAILED (fenced by the lease) and fails open NodeRuns before
    re-raising — so this function never writes the run's failure itself.
    """
    try:
        prepared = await _prepare_scheduled_run(schedule, repository, lease_owner)
    except asyncio.CancelledError:
        await repository.release_claim(schedule.id, schedule.lease_token)
        raise
    if prepared is None:
        return
    claimed, prepared_def, run, lease = prepared
    final_status = WorkflowRunStatus.FAILED
    try:
        result = await execute_leased_run(
            lease,
            runner.run(
                definition_id=str(prepared_def.workflow_id),
                user_text=extract_user_text(claimed.initial_input),
                auth_context=_scheduled_run_auth_context(claimed.run_as_user_id),
                existing_run_id=str(run.id),
                run_writer=LeasedRunStateWriter(lease),
            ),
            interrupted_reason=_WORKER_SHUTDOWN_REASON,
        )
        if result is None:
            final_status = await _read_run_status(run.id)
            # execute_leased_run returns None when this worker self-fenced out of the run lease.
            # The persisted run may still be PENDING/RUNNING/PAUSED before the reaper finalizes it
            # to FAILED. The reaper does not update schedules, so recording that status would leave
            # last_run_status stale until a later schedule execution overwrites it.
            if final_status in LEASED_RUN_STATUSES:
                final_status = WorkflowRunStatus.FAILED
        else:
            updated_run, _ = result
            final_status = updated_run.status
    except WorkflowConfigError as exc:
        # Expected misconfiguration (e.g. no usable default workflow model); the run is already
        # FAILED with the message, so log it without a traceback, matching BackgroundTaskTracker.
        logger.warning("Scheduled workflow for schedule %s aborted — configuration error: %s", schedule.id, exc)
    except Exception:
        # execute_leased_run already wrote FAILED (fenced) before re-raising; just log here.
        logger.exception("Scheduled workflow execution failed for schedule %s", schedule.id)
    finally:
        await _finish_schedule(schedule, run, final_status, repository)
