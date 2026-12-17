"""Executor wrapper that injects directive checking and retry backoff into every step.

``with_control`` wraps any StepExecutor and adds:

1. **Directive check** — before each attempt, inspect the in-process
   :class:`~registry_pkgs.workflows.control.queue.DirectiveQueue` (fast path) and
   fall back to reading ``WorkflowRun.pending_directive`` from MongoDB (slow
   path for service-restart / multi-replica scenarios).

2. **Pause handling** — when a PAUSE directive is received, block in a polling
   loop until RESUME or CANCEL arrives, or until ``WorkflowRun.pause_timeout_seconds``
   is exceeded (auto-cancel on timeout).

3. **Exponential-backoff retry** — when ``StepConfig.on_error == "retry"``, retry
   up to ``max_retries`` additional times with ``backoff_base_seconds * 2^attempt``
   wait between attempts, capped at ``backoff_max_seconds``.  Directives are
   checked before every attempt so the run can be paused or cancelled mid-retry.

4. **Attempt/result persistence** — ``NodeRun.attempt`` is written at the start
   of each attempt, and the terminal outcome is written as soon as the final
   attempt finishes so later steps never leave a completed node looking active.

5. **Workflow-level halting** — a terminal failure not tolerated by
   ``on_error="skip"`` sets agno's ``StepOutput.stop`` signal. Containers
   propagate the signal so no later sequential step starts; already-running
   branches inside a ``Parallel`` are not cancelled.

Node-level HITL (confirmation / user_input / output_review / iteration review)
is handled by agno's native ``HumanReview`` configuration — agno's execution
loop detects and pauses on its own, and we surface the pause via
``WorkflowRunner._handle_run_output`` for runs without a terminal failure.
This wrapper covers what agno does not: ad-hoc pause/resume, exponential-backoff
retry, and per-attempt persistence.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import UTC, datetime

from agno.workflow import StepInput, StepOutput
from agno.workflow.step import StepExecutor
from beanie import PydanticObjectId
from opentelemetry import baggage
from opentelemetry import context as context_api

from registry_pkgs.models.enums import NodeRunStatus, WorkflowDirective, WorkflowRunStatus
from registry_pkgs.models.workflow import NodeRun, StepConfig, WorkflowDefinition, WorkflowRun
from registry_pkgs.telemetry.trace_propagation import (
    BAGGAGE_KEY_ATTEMPT,
    BAGGAGE_KEY_NODE_ID,
    BAGGAGE_KEY_WORKFLOW_RUN_ID,
    bounded_baggage_value,
)
from registry_pkgs.workflows.control.queue import DirectiveQueue
from registry_pkgs.workflows.hitl import PendingDirectiveProjection
from registry_pkgs.workflows.run_access import (
    RunAccessDeniedError,
    check_run_principal_access,
    collect_run_executor_refs,
)
from registry_pkgs.workflows.run_repository import NON_TERMINAL_RUN_STATUSES, RunStateWriter
from registry_pkgs.workflows.types import is_skip_tolerated_failure

logger = logging.getLogger(__name__)

# How often (seconds) the pause-wait loop polls the in-process queue.
PAUSE_POLL_INTERVAL: float = 2.0

# Read MongoDB every N queue-poll iterations (≈ every 60 s at default interval).
# Pod restart is the primary scenario for the DB fallback; once-per-minute is
# more than frequent enough to recover a lost directive after a crash.
MONGO_POLL_EVERY_N: int = 30


class WorkflowCancelledError(Exception):
    """Raised when a workflow run is cancelled by a user directive or timeout."""


class ResumeAccessCheckUnavailableError(RuntimeError):
    """Raised when the run-principal ACL re-check before a RESUME cannot complete (lookup outage).

    A dedicated type so ``with_control`` can fail the run on this outage without also
    catching unrelated ``RuntimeError``s raised while handling directives.
    """


def with_control(
    executor: StepExecutor,
    *,
    run_id: str,
    node_id: str,
    node_name: str,
    step_config: StepConfig | None,
    directive_queue: DirectiveQueue,
    writer: RunStateWriter | None = None,
    definition: WorkflowDefinition,
) -> StepExecutor:
    """Wrap *executor* with directive checking and retry-backoff logic.

    Args:
        executor:        The underlying step executor to wrap.
        run_id:          String form of the WorkflowRun ObjectId.
        node_id:         Unique node ID within the workflow definition tree.
        node_name:       Human-readable step name (used in log messages).
        step_config:     Per-step retry / error-handling policy, or ``None`` for
                         the safe production default (no retry, fail-fast).
        directive_queue: The shared in-process DirectiveQueue.
        writer:          Shared run-write path; directive acknowledgements go through
                         its compare-and-set so they never clobber other fields. The
                         compiler hands one in; a default keeps standalone callers working.
        definition:      The definition the run executes; its executors are re-checked
                         against the run principal's ACLs before a paused run resumes.

    Returns:
        A new async callable with the same signature as *executor*.
    """
    run_writer = writer or RunStateWriter(PydanticObjectId(run_id))
    if step_config and step_config.on_error == "retry":
        max_attempts = 1 + max(step_config.max_retries, 0)
        backoff_base = step_config.backoff_base_seconds
        backoff_cap = step_config.backoff_max_seconds
    else:
        max_attempts = 1
        backoff_base = 1.0
        backoff_cap = 60.0

    async def wrapped(step_input: StepInput, session_state: dict | None = None) -> StepOutput:
        for attempt in range(max_attempts):
            # 1. Check for a pending directive before starting the attempt
            try:
                cancel_reason = await _check_and_handle_directive(
                    run_id=run_id,
                    node_name=node_name,
                    directive_queue=directive_queue,
                    writer=run_writer,
                    definition=definition,
                )
            except (RunAccessDeniedError, ResumeAccessCheckUnavailableError) as exc:
                if is_skip_tolerated_failure(False, step_config):
                    # agno swallows step exceptions when skip_on_failure=True and would
                    # advance to subsequent steps. Persist terminal FAILED first
                    # (first-terminal-wins) and return stop=True to halt the run immediately.
                    await run_writer.write(
                        {
                            "status": WorkflowRunStatus.FAILED,
                            "error_summary": str(exc),
                            "finished_at": datetime.now(UTC),
                        },
                        from_statuses=NON_TERMINAL_RUN_STATUSES,
                    )
                    if isinstance(exc, RunAccessDeniedError):
                        logger.warning("[run=%s] ✗ resume denied for node %r: %s", run_id, node_name, exc)
                    else:
                        logger.error(
                            "[run=%s] ✗ resume permission check failed for node %r: %s",
                            run_id,
                            node_name,
                            exc,
                            exc_info=True,
                        )
                    return StepOutput(content="", success=False, error=str(exc), stop=True)
                raise
            if cancel_reason is not None:
                raise WorkflowCancelledError(cancel_reason)

            # 2. Record this attempt in NodeRun
            await _record_attempt_start(run_id, node_id, node_name, attempt)

            # 3. Execute the underlying step
            logger.info(
                "[run=%s] ▶ step %r attempt %d/%d — starting",
                run_id,
                node_name,
                attempt + 1,
                max_attempts,
            )
            # Attach workflow identity as OTEL baggage for the executor() call only (ambient context
            # is the only channel across agno's fixed StepExecutor signature); detach on every exit.
            ctx = baggage.set_baggage(BAGGAGE_KEY_WORKFLOW_RUN_ID, bounded_baggage_value(run_id))
            ctx = baggage.set_baggage(BAGGAGE_KEY_NODE_ID, bounded_baggage_value(node_id), context=ctx)
            ctx = baggage.set_baggage(
                BAGGAGE_KEY_ATTEMPT, str(attempt + 1), context=ctx
            )  # 1-based, matches NodeRun.attempt
            token = context_api.attach(ctx)
            try:
                result: StepOutput = await executor(step_input, session_state)
            except WorkflowCancelledError:
                raise
            except Exception as exc:
                logger.exception("[run=%s] step %r executor raised", run_id, node_name)
                result = StepOutput(content="", success=False, error=str(exc))
            finally:
                context_api.detach(token)

            if result.success:
                preview = (result.content or "")[:300]
                logger.info(
                    "[run=%s] ✓ step %r — completed  output=%r",
                    run_id,
                    node_name,
                    preview,
                )
                await _record_attempt_result(run_id, node_id, node_name, step_config, result)
                return result

            # 4. Handle failure
            if attempt < max_attempts - 1:
                wait_secs = min(backoff_base * math.pow(2, attempt), backoff_cap)
                logger.info(
                    "Node %r attempt %d/%d failed (%s), retrying in %.1fs",
                    node_name,
                    attempt + 1,
                    max_attempts,
                    result.error,
                    wait_secs,
                )
                await asyncio.sleep(wait_secs)
                continue

            logger.warning("Node %r: all %d attempt(s) failed, last error: %s", node_name, max_attempts, result.error)
            await _record_attempt_result(run_id, node_id, node_name, step_config, result)
            if not is_skip_tolerated_failure(result.success, step_config):
                result.stop = True
            return result

        return StepOutput(content="", success=False, error="Max retries exceeded")

    return wrapped


async def _check_and_handle_directive(
    *,
    run_id: str,
    node_name: str,
    directive_queue: DirectiveQueue,
    writer: RunStateWriter,
    definition: WorkflowDefinition,
) -> str | None:
    """Inspect the directive queue and block if paused.

    Returns a human-readable cancellation reason if the run should be
    cancelled (step must not proceed), otherwise ``None``.
    """
    directive = directive_queue.get_nowait(run_id)

    # Queue fast-path missed — fall back to MongoDB for multi-replica / restart resilience.
    if directive is None:
        directive = await _read_mongodb_directive(run_id)

    if directive is None:
        return None

    if directive == WorkflowDirective.CANCEL:
        # Compare-and-set on the CANCEL we consumed: clears only that directive, never a
        # newer one written underneath, and leaves every other field untouched.
        await writer.ack_directive(
            WorkflowDirective.CANCEL,
            from_statuses={WorkflowRunStatus.RUNNING, WorkflowRunStatus.PAUSED},
        )
        logger.info("Node %r: CANCEL directive received, aborting step", node_name)
        return "Workflow cancelled by user"

    if directive == WorkflowDirective.PAUSE:
        return await _wait_while_paused(
            run_id=run_id,
            node_name=node_name,
            directive_queue=directive_queue,
            writer=writer,
            definition=definition,
        )

    return None


async def _read_mongodb_directive(run_id: str) -> WorkflowDirective | None:
    """Read ``WorkflowRun.pending_directive`` from MongoDB.

    Slow-path fallback used when the in-process Queue is empty — primarily to
    recover a lost directive after a pod restart.  Only ``pending_directive`` is
    projected so the full document (with definition_snapshot, outputs, etc.) is
    never transferred over the wire.

    The projection model is shared with ``MongoBackedCancellationManager`` via
    ``registry_pkgs.workflows.hitl.projections`` so both consumers stay in sync.
    """
    run = await WorkflowRun.find_one(
        WorkflowRun.id == PydanticObjectId(run_id),
        projection_model=PendingDirectiveProjection,
    )
    return run.pending_directive if run is not None else None


async def _revalidate_run_access_before_resume(
    run: WorkflowRun,
    definition: WorkflowDefinition,
) -> None:
    """Re-verify the run principal's executor ACLs before releasing a directive pause.

    Raises:
        RunAccessDeniedError: The principal may no longer run this definition.
        ResumeAccessCheckUnavailableError: An ACL or document lookup failed.
    """
    if collect_run_executor_refs(definition).is_empty:
        return
    try:
        await check_run_principal_access(run.triggering_user_id, definition)
    except RuntimeError as exc:
        raise ResumeAccessCheckUnavailableError(f"Resume permission check unavailable: {exc}") from exc


async def _wait_while_paused(
    *,
    run_id: str,
    node_name: str,
    directive_queue: DirectiveQueue,
    writer: RunStateWriter,
    definition: WorkflowDefinition,
) -> str | None:
    """Block in a polling loop until RESUME or CANCEL, or until timeout.

    Returns a human-readable cancellation reason if the run was cancelled (or
    timed out), otherwise ``None`` if it was successfully resumed.
    """
    logger.info("Node %r: PAUSE directive received, waiting for RESUME or CANCEL", node_name)

    run = await WorkflowRun.get(PydanticObjectId(run_id))
    if run is None:
        raise RuntimeError(f"WorkflowRun {run_id!r} not found while entering pause — data integrity error")

    paused_at = datetime.now(UTC)
    entered = await writer.ack_directive(
        WorkflowDirective.PAUSE,
        {"status": WorkflowRunStatus.PAUSED, "paused_at": paused_at},
        from_statuses={WorkflowRunStatus.RUNNING},
    )
    if not entered:
        # The directive changed underneath us between the queue read and this write —
        # typically PAUSE was replaced by CANCEL. Re-read and act on the current directive
        # instead of entering the pause loop on stale information.
        current = await _read_mongodb_directive(run_id)
        if current == WorkflowDirective.CANCEL:
            await writer.ack_directive(
                WorkflowDirective.CANCEL,
                from_statuses={WorkflowRunStatus.RUNNING, WorkflowRunStatus.PAUSED},
            )
            logger.info("Node %r: CANCEL superseded PAUSE before entering pause, aborting", node_name)
            return "Workflow cancelled by user"
        logger.info("Node %r: PAUSE no longer applies (directive=%s), continuing", node_name, current)
        return None

    timeout_secs = float(run.pause_timeout_seconds)

    poll_count = 0
    while True:
        next_directive = await directive_queue.wait_for_directive(run_id, timeout=PAUSE_POLL_INTERVAL)

        poll_count += 1
        if next_directive is None and poll_count % MONGO_POLL_EVERY_N == 0:
            next_directive = await _read_mongodb_directive(run_id)

        if next_directive == WorkflowDirective.RESUME:
            await _revalidate_run_access_before_resume(run, definition)
            resumed = await writer.ack_directive(
                WorkflowDirective.RESUME,
                {"status": WorkflowRunStatus.RUNNING, "paused_at": None},
                from_statuses={WorkflowRunStatus.PAUSED},
            )
            if resumed:
                logger.info("Node %r: RESUME received, continuing execution", node_name)
                return None
            current = await _read_mongodb_directive(run_id)
            if current == WorkflowDirective.CANCEL:
                await writer.ack_directive(
                    WorkflowDirective.CANCEL,
                    from_statuses={WorkflowRunStatus.RUNNING, WorkflowRunStatus.PAUSED},
                )
                logger.info("Node %r: CANCEL superseded RESUME, aborting", node_name)
                return "Workflow cancelled by user"
            logger.info("Node %r: RESUME already applied (directive=%s), continuing", node_name, current)
            return None

        if next_directive == WorkflowDirective.CANCEL:
            await writer.ack_directive(WorkflowDirective.CANCEL, from_statuses={WorkflowRunStatus.PAUSED})
            logger.info("Node %r: CANCEL received while paused, aborting", node_name)
            return "Workflow cancelled by user"

        elapsed = (datetime.now(UTC) - paused_at).total_seconds()
        if elapsed >= timeout_secs:
            # Leave pending_directive alone — the run is cancelled through the returned reason.
            await writer.write({"paused_at": None}, from_statuses={WorkflowRunStatus.PAUSED})
            logger.warning(
                "Node %r: pause timeout (%.0fs) exceeded, auto-cancelling",
                node_name,
                timeout_secs,
            )
            return f"Workflow cancelled after pause timeout ({int(timeout_secs)}s)"


async def _record_attempt_start(
    run_id: str,
    node_id: str,
    node_name: str,
    attempt: int,
) -> None:
    """Upsert a NodeRun to record that a new attempt is starting.

    Sets ``attempt`` to the current zero-based index and stamps ``started_at``
    on the first attempt only.
    """
    run_oid = PydanticObjectId(run_id)
    node_run = await NodeRun.find_one(
        NodeRun.workflow_run_id == run_oid,
        NodeRun.node_id == node_id,
    )
    if node_run is None:
        node_run = NodeRun(
            workflow_run_id=run_oid,
            node_id=node_id,
            node_name=node_name,
            started_at=datetime.now(UTC),
        )
    node_run.attempt = attempt + 1
    node_run.status = NodeRunStatus.RUNNING
    if attempt == 0:
        node_run.started_at = datetime.now(UTC)
    await node_run.save()
    logger.debug("NodeRun %s (%r) attempt=%d recorded", node_id, node_name, attempt)


async def _record_attempt_result(
    run_id: str,
    node_id: str,
    node_name: str,
    step_config: StepConfig | None,
    result: StepOutput,
) -> None:
    """Best-effort persistence of a node's terminal outcome when execution finishes.

    The later WorkflowRunSyncer pass enriches the same record with snapshots and
    media. A write failure here must not turn an already-completed external
    executor call into a workflow failure; the batch sync remains the fallback.
    """
    try:
        run_oid = PydanticObjectId(run_id)
        node_run = await NodeRun.find_one(
            NodeRun.workflow_run_id == run_oid,
            NodeRun.node_id == node_id,
        )
        if node_run is None:
            node_run = NodeRun(workflow_run_id=run_oid, node_id=node_id, node_name=node_name)

        if result.success:
            node_run.status = NodeRunStatus.COMPLETED
        elif is_skip_tolerated_failure(result.success, step_config):
            node_run.status = NodeRunStatus.SKIPPED
        else:
            node_run.status = NodeRunStatus.FAILED
        node_run.finished_at = datetime.now(UTC)
        node_run.error = result.error
        await node_run.save()
        logger.debug("NodeRun %s (%r) finished eagerly → %s", node_id, node_name, node_run.status)
    except Exception:
        logger.exception(
            "[run=%s] failed to persist eager terminal status for node %s (%r); batch sync will retry",
            run_id,
            node_id,
            node_name,
        )
