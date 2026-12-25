import asyncio
import dataclasses
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from beanie import PydanticObjectId

from registry_pkgs.database.leased_job import Lease
from registry_pkgs.models import ScheduleDisabledReason
from registry_pkgs.models.enums import WorkflowRunStatus
from registry_pkgs.workflows import run_lease
from registry_pkgs.workflows.run_access import RunAccessDenialReason, RunAccessDeniedError
from registry_pkgs.workflows.types import WorkflowConfigError
from registry_pkgs.workflows.versions import PreparedWorkflowRunDefinition, WorkflowVersionNotFoundError
from workflow_worker import executor


def _claimed_schedule(**overrides: object) -> SimpleNamespace:
    creator = PydanticObjectId()
    defaults: dict[str, object] = {
        "id": PydanticObjectId(),
        "workflow_definition_id": PydanticObjectId(),
        "workflow_version": 3,
        "run_as_user_id": PydanticObjectId(),
        "lease_token": "lease-1",
        "cron_expression": "0 2 * * *",
        "timezone": "UTC",
        "initial_input": {"user_text": "generate report"},
        "created_by": creator,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _definition(**overrides: object) -> SimpleNamespace:
    defaults: dict[str, object] = {
        "id": PydanticObjectId(),
        "version": 3,
        "enabled": True,
        "model_dump": lambda mode="json": {"name": "wf"},
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _prepared(
    definition: SimpleNamespace | None = None, *, version: int | None = None
) -> PreparedWorkflowRunDefinition:
    defn = definition or _definition()
    return PreparedWorkflowRunDefinition(
        workflow_id=defn.id,
        definition=defn,
        snapshot=defn.model_dump(mode="json"),
        version=version if version is not None else defn.version,
    )


@pytest.fixture(autouse=True)
def _workflow_run_settings_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    """WorkflowRun() calls get_pymongo_collection() in Beanie's __init__; stub settings so
    constructing one in tests doesn't require a real Beanie/Mongo connection."""
    monkeypatch.setattr(executor.WorkflowRun, "get_settings", lambda: SimpleNamespace(pymongo_collection=None))


@pytest.mark.asyncio
async def test_run_bounded_renews_lease_while_executing(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    runner = SimpleNamespace()
    repository = object()
    execute = AsyncMock()
    renew = AsyncMock()
    monkeypatch.setattr(executor, "_execute_schedule", execute)
    monkeypatch.setattr(executor, "_renew_lease", renew)
    semaphore = asyncio.Semaphore(1)
    executing: set[asyncio.Task[None]] = set()

    await executor.run_bounded(schedule, semaphore, runner, repository, "owner-1", executing, lease_seconds=120)

    execute.assert_awaited_once_with(schedule, runner, repository, "owner-1")
    renew.assert_awaited_once()
    assert renew.await_args.args[:4] == (repository, schedule.id, "lease-1", 120)
    assert semaphore._value == 1
    assert executing == set()


@pytest.mark.asyncio
async def test_run_bounded_rejects_claim_without_lease_token(monkeypatch: pytest.MonkeyPatch) -> None:
    execute = AsyncMock()
    monkeypatch.setattr(executor, "_execute_schedule", execute)

    await executor.run_bounded(
        SimpleNamespace(id=PydanticObjectId(), lease_token=None),
        asyncio.Semaphore(1),
        SimpleNamespace(),
        object(),
        "owner-1",
        set(),
    )

    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_bounded_releases_claim_when_cancelled_while_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    """A task cancelled before entering the semaphore releases its schedule claim and never executes."""
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    execute = AsyncMock()
    monkeypatch.setattr(executor, "_execute_schedule", execute)
    monkeypatch.setattr(executor, "_renew_lease", AsyncMock())
    release = AsyncMock(return_value=True)
    repository = SimpleNamespace(release_claim=release)
    # Semaphore already exhausted, so run_bounded blocks on `async with semaphore`.
    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()
    executing: set[asyncio.Task[None]] = set()

    task = asyncio.create_task(
        executor.run_bounded(schedule, semaphore, SimpleNamespace(), repository, "owner-1", executing)
    )
    await asyncio.sleep(0)  # let it reach the semaphore wait
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    release.assert_awaited_once_with(schedule.id, "lease-1")
    execute.assert_not_awaited()
    assert executing == set()


@pytest.mark.asyncio
async def test_run_bounded_does_not_release_claim_when_cancelled_while_executing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation while executing is owned by execute_leased_run/_finish_schedule, not release_claim."""
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    monkeypatch.setattr(executor, "_renew_lease", AsyncMock())
    release = AsyncMock()
    repository = SimpleNamespace(release_claim=release)
    started = asyncio.Event()

    async def blocking_execute(*_args: object, **_kwargs: object) -> None:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "_execute_schedule", blocking_execute)
    executing: set[asyncio.Task[None]] = set()

    task = asyncio.create_task(
        executor.run_bounded(schedule, asyncio.Semaphore(1), SimpleNamespace(), repository, "owner-1", executing)
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    assert len(executing) == 1  # entered the semaphore → registered as executing

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    release.assert_not_awaited()
    assert executing == set()


def _lease(run_id: PydanticObjectId) -> SimpleNamespace:
    return SimpleNamespace(doc_id=run_id, owner="workflow-worker-x", token="run-token", expires_at=None)


@pytest.mark.asyncio
async def test_execute_schedule_runs_under_lease_and_finishes_with_runner_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    prepared_def = _prepared()
    run = SimpleNamespace(id=PydanticObjectId())
    lease = _lease(run.id)
    run_as = PydanticObjectId()
    claimed = SimpleNamespace(
        initial_input={"user_text": "generate report"},
        created_by=PydanticObjectId(),
        run_as_user_id=run_as,
    )
    monkeypatch.setattr(
        executor,
        "_prepare_scheduled_run",
        AsyncMock(return_value=(claimed, prepared_def, run, lease)),
    )
    finish = AsyncMock()
    monkeypatch.setattr(executor, "_finish_schedule", finish)
    completed_run = SimpleNamespace(status=WorkflowRunStatus.COMPLETED)
    # execute_leased_run swallows runner.run (a coroutine), so give the runner a real coroutine
    # and have the patched execute_leased_run close it and return the completed run.
    runner = SimpleNamespace(run=AsyncMock(return_value=(completed_run, None)))

    async def fake_execute_leased_run(lease_arg: object, coro: object, *, interrupted_reason: str) -> object:
        assert lease_arg is lease
        assert interrupted_reason == executor._WORKER_SHUTDOWN_REASON
        return await coro

    monkeypatch.setattr(executor, "execute_leased_run", fake_execute_leased_run)
    repository = object()

    await executor._execute_schedule(schedule, runner, repository, "owner-1")

    _args, kwargs = runner.run.await_args
    assert kwargs["definition_id"] == str(prepared_def.workflow_id)
    assert kwargs["user_text"] == "generate report"
    assert kwargs["auth_context"]["user_id"] == str(run_as)
    assert kwargs["existing_run_id"] == str(run.id)
    assert isinstance(kwargs["run_writer"], executor.LeasedRunStateWriter)
    finish.assert_awaited_once_with(schedule, run, WorkflowRunStatus.COMPLETED, repository)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        WorkflowRunStatus.AWAITING_APPROVAL,
        WorkflowRunStatus.COMPLETED,
        WorkflowRunStatus.FAILED,
        WorkflowRunStatus.CANCELLED,
    ],
)
async def test_execute_schedule_reads_status_when_lease_lost(
    monkeypatch: pytest.MonkeyPatch,
    status: WorkflowRunStatus,
) -> None:
    """When execute_leased_run returns None (lease lost), the final status is read back from Mongo."""
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    definition = _prepared()
    run = SimpleNamespace(id=PydanticObjectId())
    lease = _lease(run.id)
    claimed = SimpleNamespace(
        initial_input={"user_text": "x"},
        created_by=PydanticObjectId(),
        run_as_user_id=PydanticObjectId(),
    )
    monkeypatch.setattr(
        executor,
        "_prepare_scheduled_run",
        AsyncMock(return_value=(claimed, definition, run, lease)),
    )
    finish = AsyncMock()
    monkeypatch.setattr(executor, "_finish_schedule", finish)

    async def fake_execute_leased_run(_lease: object, coro: object, *, interrupted_reason: str) -> None:
        coro.close()  # lease lost before the coroutine ran
        return None

    monkeypatch.setattr(executor, "execute_leased_run", fake_execute_leased_run)
    monkeypatch.setattr(executor, "_read_run_status", AsyncMock(return_value=status))
    runner = SimpleNamespace(run=AsyncMock(return_value=(SimpleNamespace(), None)))

    await executor._execute_schedule(schedule, runner, repository := object(), "owner-1")

    finish.assert_awaited_once_with(schedule, run, status, repository)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [WorkflowRunStatus.PENDING, WorkflowRunStatus.RUNNING, WorkflowRunStatus.PAUSED],
)
async def test_execute_schedule_maps_leased_status_to_failed_when_lease_lost(
    monkeypatch: pytest.MonkeyPatch,
    status: WorkflowRunStatus,
) -> None:
    """When execute_leased_run returns None and the run is still leased, finish with FAILED."""
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    definition = _prepared()
    run = SimpleNamespace(id=PydanticObjectId())
    lease = _lease(run.id)
    claimed = SimpleNamespace(
        initial_input={"user_text": "x"},
        created_by=PydanticObjectId(),
        run_as_user_id=PydanticObjectId(),
    )
    monkeypatch.setattr(
        executor,
        "_prepare_scheduled_run",
        AsyncMock(return_value=(claimed, definition, run, lease)),
    )
    finish = AsyncMock()
    monkeypatch.setattr(executor, "_finish_schedule", finish)

    async def fake_execute_leased_run(_lease: object, coro: object, *, interrupted_reason: str) -> None:
        coro.close()
        return None

    monkeypatch.setattr(executor, "execute_leased_run", fake_execute_leased_run)
    monkeypatch.setattr(executor, "_read_run_status", AsyncMock(return_value=status))
    runner = SimpleNamespace(run=AsyncMock(return_value=(SimpleNamespace(), None)))

    await executor._execute_schedule(schedule, runner, repository := object(), "owner-1")

    finish.assert_awaited_once_with(schedule, run, WorkflowRunStatus.FAILED, repository)


@pytest.mark.asyncio
async def test_execute_schedule_renews_run_lease_and_cancels_run_when_token_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real execute_leased_run: the run lease keeps advancing while the run executes; once the token is
    replaced the runner coroutine is cancelled and no further WorkflowRun write lands.
    """
    repo = run_lease.workflow_run_lease_repository
    monkeypatch.setattr(
        repo,
        "_spec",
        dataclasses.replace(
            repo.spec,
            heartbeat_interval=timedelta(milliseconds=10),
            self_fence_margin=timedelta(milliseconds=5),
        ),
    )
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    definition = _prepared()
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id)
    lease = repo.new_lease("workflow-worker-x", doc_id=run_id)
    claimed = SimpleNamespace(
        initial_input={"user_text": "x"},
        created_by=PydanticObjectId(),
        run_as_user_id=PydanticObjectId(),
    )
    monkeypatch.setattr(
        executor,
        "_prepare_scheduled_run",
        AsyncMock(return_value=(claimed, definition, run, lease)),
    )
    finish = AsyncMock()
    monkeypatch.setattr(executor, "_finish_schedule", finish)
    monkeypatch.setattr(executor, "_read_run_status", AsyncMock(return_value=WorkflowRunStatus.RUNNING))
    monkeypatch.setattr(
        run_lease.WorkflowRun, "get", AsyncMock(return_value=SimpleNamespace(status=WorkflowRunStatus.RUNNING))
    )

    renewals_before_replacement = 2
    heartbeats: list[Lease] = []

    async def heartbeat(current: Lease) -> Lease | None:
        heartbeats.append(current)
        if len(heartbeats) > renewals_before_replacement:
            return None  # another owner replaced the token
        return dataclasses.replace(current, expires_at=current.expires_at + timedelta(seconds=30))

    transition = AsyncMock(return_value=True)
    monkeypatch.setattr(repo, "heartbeat", heartbeat)
    monkeypatch.setattr(repo, "transition", transition)

    run_kwargs: dict[str, object] = {}
    cancelled = asyncio.Event()

    async def blocking_run(**kwargs: object) -> tuple[object, object]:
        run_kwargs.update(kwargs)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    await asyncio.wait_for(
        executor._execute_schedule(schedule, SimpleNamespace(run=blocking_run), repository := object(), "owner-1"),
        timeout=1,
    )

    # The heartbeat renewed this run's lease, and each renewal pushed lease_expires_at forward.
    assert [h.token for h in heartbeats] == [lease.token] * (renewals_before_replacement + 1)
    assert all(h.doc_id == run_id for h in heartbeats)
    expiries = [h.expires_at for h in heartbeats]
    assert expiries == sorted(expiries) and len(set(expiries)) == len(expiries)
    # The runner wrote through a writer fenced on this run's lease.
    writer = run_kwargs["run_writer"]
    assert isinstance(writer, executor.LeasedRunStateWriter)
    assert writer._extra_filter() == {"lease_token": lease.token}
    # Token replaced → the runner was cancelled and this worker wrote nothing more to the run.
    assert cancelled.is_set()
    transition.assert_not_awaited()
    finish.assert_awaited_once_with(schedule, run, WorkflowRunStatus.FAILED, repository)


@pytest.mark.asyncio
async def test_execute_schedule_shutdown_cancel_fails_run_and_finishes_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end (real execute_leased_run): cancelling an in-flight run writes FAILED with the
    worker shutdown reason, fails open NodeRuns, and finishes the schedule with last_run_status=FAILED.
    """
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    definition = _prepared()
    run_id = PydanticObjectId()
    run = SimpleNamespace(id=run_id)
    lease = run_lease.workflow_run_lease_repository.new_lease("workflow-worker-x", doc_id=run_id)
    claimed = SimpleNamespace(
        initial_input={"user_text": "x"},
        created_by=PydanticObjectId(),
        run_as_user_id=PydanticObjectId(),
    )
    monkeypatch.setattr(
        executor,
        "_prepare_scheduled_run",
        AsyncMock(return_value=(claimed, definition, run, lease)),
    )
    finish = AsyncMock()
    monkeypatch.setattr(executor, "_finish_schedule", finish)

    # Stub the lease repository's fenced writes and NodeRun fail-open so no real Mongo is touched.
    transition = AsyncMock(return_value=True)
    fail_open = AsyncMock(return_value=0)
    monkeypatch.setattr(run_lease.workflow_run_lease_repository, "transition", transition)
    monkeypatch.setattr(run_lease, "fail_open_node_runs", fail_open)

    started = asyncio.Event()

    async def blocking_run(**_kwargs: object) -> tuple[object, object]:
        started.set()
        await asyncio.Event().wait()  # never completes on its own
        raise AssertionError("unreachable")

    runner = SimpleNamespace(run=blocking_run)
    repository = object()

    task = asyncio.create_task(executor._execute_schedule(schedule, runner, repository, "owner-1"))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # on_cancelled wrote FAILED with the worker reason, fenced + releasing the run lease.
    transition.assert_awaited_once()
    _lease_arg, set_fields = transition.await_args.args
    assert set_fields["status"] == WorkflowRunStatus.FAILED.value
    assert set_fields["error_summary"] == executor._WORKER_SHUTDOWN_REASON
    assert transition.await_args.kwargs["release"] is True
    fail_open.assert_awaited_once_with(run_id, executor._WORKER_SHUTDOWN_REASON)
    # Schedule is finished with FAILED (claim released via finish_claim inside _finish_schedule).
    finish.assert_awaited_once_with(schedule, run, WorkflowRunStatus.FAILED, repository)


@pytest.mark.asyncio
async def test_execute_schedule_releases_claim_when_cancelled_while_preparing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown cancelling _prepare (before any run executes) releases the schedule claim."""
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    monkeypatch.setattr(executor, "_prepare_scheduled_run", AsyncMock(side_effect=asyncio.CancelledError))
    finish = AsyncMock()
    monkeypatch.setattr(executor, "_finish_schedule", finish)
    release = AsyncMock(return_value=True)
    repository = SimpleNamespace(release_claim=release)

    with pytest.raises(asyncio.CancelledError):
        await executor._execute_schedule(schedule, SimpleNamespace(), repository, "owner-1")

    release.assert_awaited_once_with(schedule.id, "lease-1")
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_schedule_skips_when_workflow_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor, "_prepare_scheduled_run", AsyncMock(return_value=None))
    finish = AsyncMock()
    monkeypatch.setattr(executor, "_finish_schedule", finish)
    execute_leased = AsyncMock()
    monkeypatch.setattr(executor, "execute_leased_run", execute_leased)
    runner = SimpleNamespace(run=AsyncMock())
    repository = object()

    await executor._execute_schedule(
        SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1"),
        runner,
        repository,
        "owner-1",
    )

    execute_leased.assert_not_awaited()
    finish.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "level", "has_traceback"),
    [
        (RuntimeError("runner failed"), logging.ERROR, True),
        (WorkflowConfigError("Step 'fetch' needs a model. Select one on the Models page."), logging.WARNING, False),
    ],
)
async def test_execute_schedule_finishes_failed_when_runner_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    level: int,
    has_traceback: bool,
) -> None:
    """execute_leased_run already wrote FAILED (fenced) and re-raised; _execute_schedule just finishes.

    An expected configuration error logs a warning without a traceback; anything else logs an error with one.
    """
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    definition = _prepared()
    run = SimpleNamespace(id=PydanticObjectId())
    lease = _lease(run.id)
    claimed = SimpleNamespace(
        initial_input={"user_text": "x"},
        created_by=PydanticObjectId(),
        run_as_user_id=PydanticObjectId(),
    )
    monkeypatch.setattr(
        executor,
        "_prepare_scheduled_run",
        AsyncMock(return_value=(claimed, definition, run, lease)),
    )
    finish = AsyncMock()
    monkeypatch.setattr(executor, "_finish_schedule", finish)

    async def fake_execute_leased_run(_lease: object, coro: object, *, interrupted_reason: str) -> object:
        coro.close()  # don't actually run it
        raise error

    monkeypatch.setattr(executor, "execute_leased_run", fake_execute_leased_run)
    runner = SimpleNamespace(run=AsyncMock(return_value=(SimpleNamespace(), None)))
    repository = object()

    with caplog.at_level(logging.WARNING, logger=executor.logger.name):
        await executor._execute_schedule(schedule, runner, repository, "owner-1")

    finish.assert_awaited_once_with(schedule, run, WorkflowRunStatus.FAILED, repository)
    [record] = [r for r in caplog.records if r.name == executor.logger.name]
    assert record.levelno == level
    assert (record.exc_info is not None) is has_traceback
    if not has_traceback:
        assert str(error) in record.getMessage()


def test_scheduled_run_auth_context_uses_creator_as_user_id() -> None:
    created_by = PydanticObjectId()

    ctx = executor._scheduled_run_auth_context(created_by)

    assert ctx["user_id"] == str(created_by)
    assert ctx["client_id"] == "workflow-worker"
    assert ctx["groups"] == []
    assert ctx["scopes"] == []
    assert ctx["auth_source"] == "workflow_schedule"


@pytest.mark.asyncio
async def test_create_scheduled_run_maps_fields_and_inserts_leased_run(monkeypatch: pytest.MonkeyPatch) -> None:
    claimed = _claimed_schedule()
    prepared = _prepared()
    next_run_at = datetime.now(UTC) + timedelta(days=1)
    monkeypatch.setattr(executor, "calculate_next_run_at", lambda cron, tz: next_run_at)
    repository = SimpleNamespace(advance_and_insert_run=AsyncMock(return_value=True))

    created = await executor._create_scheduled_run(claimed, prepared, repository, "workflow-worker-abc")

    assert created is not None
    run, lease = created
    assert run.workflow_definition_id == prepared.workflow_id
    assert run.workflow_version == prepared.version
    assert run.status == WorkflowRunStatus.PENDING
    assert run.trigger_source == "schedule"
    assert run.initial_input == claimed.initial_input
    assert run.definition_snapshot == {"name": "wf"}
    assert run.triggering_user_id == str(claimed.run_as_user_id)
    # Born already leased: owner starts with the worker prefix, non-null token, future expiry.
    assert run.id == lease.doc_id
    assert run.lease_owner == "workflow-worker-abc"
    assert run.lease_token == lease.token
    assert run.lease_token is not None
    assert run.lease_expires_at == lease.expires_at
    assert run.lease_expires_at > datetime.now(UTC)
    repository.advance_and_insert_run.assert_awaited_once_with(claimed, run, next_run_at)


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [True, False])
async def test_create_scheduled_run_fails_run_when_insert_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
    committed: bool,
) -> None:
    """A cancelled insert may have committed: fail the run (lease-fenced) and finish the claim only if it did."""
    claimed = _claimed_schedule()
    monkeypatch.setattr(executor, "calculate_next_run_at", lambda cron, tz: datetime.now(UTC))
    finish_claim = AsyncMock(return_value=True)
    repository = SimpleNamespace(
        advance_and_insert_run=AsyncMock(side_effect=asyncio.CancelledError),
        finish_claim=finish_claim,
    )
    transition = AsyncMock(return_value=committed)
    monkeypatch.setattr(run_lease.workflow_run_lease_repository, "transition", transition)

    with pytest.raises(asyncio.CancelledError):
        await executor._create_scheduled_run(claimed, _prepared(), repository, "workflow-worker-abc")

    transition.assert_awaited_once()
    lease, set_fields = transition.await_args.args
    assert lease.owner == "workflow-worker-abc"
    assert set_fields["status"] == WorkflowRunStatus.FAILED.value
    assert set_fields["error_summary"] == executor._WORKER_SHUTDOWN_REASON
    assert transition.await_args.kwargs["release"] is True
    if committed:
        finish_claim.assert_awaited_once_with(claimed.id, "lease-1", lease.doc_id, WorkflowRunStatus.FAILED)
    else:
        finish_claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_scheduled_run_returns_none_when_fencing_check_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    claimed = _claimed_schedule()
    prepared = _prepared()
    monkeypatch.setattr(executor, "calculate_next_run_at", lambda cron, tz: datetime.now(UTC))
    repository = SimpleNamespace(advance_and_insert_run=AsyncMock(return_value=False))

    created = await executor._create_scheduled_run(claimed, prepared, repository, "workflow-worker-abc")

    assert created is None


@pytest.mark.asyncio
async def test_prepare_scheduled_run_returns_none_when_claim_is_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    repository = SimpleNamespace(load_claim=AsyncMock(return_value=None))
    definition_get = AsyncMock()
    monkeypatch.setattr(executor.WorkflowDefinition, "get", definition_get)

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is None
    repository.load_claim.assert_awaited_once_with(schedule.id, schedule.lease_token)
    definition_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_scheduled_run_disables_schedule_when_definition_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    claimed = _claimed_schedule()
    repository = SimpleNamespace(
        load_claim=AsyncMock(return_value=claimed),
        disable_claim=AsyncMock(return_value=True),
        advance_and_insert_run=AsyncMock(),
    )
    monkeypatch.setattr(executor.WorkflowDefinition, "get", AsyncMock(return_value=None))

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is None
    repository.disable_claim.assert_awaited_once_with(
        claimed.id,
        claimed.lease_token,
        ScheduleDisabledReason.WORKFLOW_UNAVAILABLE,
    )
    repository.advance_and_insert_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_scheduled_run_disables_schedule_when_definition_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    claimed = _claimed_schedule()
    definition = _definition(enabled=False)
    repository = SimpleNamespace(
        load_claim=AsyncMock(return_value=claimed),
        disable_claim=AsyncMock(return_value=True),
        advance_and_insert_run=AsyncMock(),
    )
    monkeypatch.setattr(executor.WorkflowDefinition, "get", AsyncMock(return_value=definition))

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is None
    repository.disable_claim.assert_awaited_once_with(
        claimed.id,
        claimed.lease_token,
        ScheduleDisabledReason.WORKFLOW_UNAVAILABLE,
    )
    repository.advance_and_insert_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_scheduled_run_skips_when_fencing_check_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    claimed = _claimed_schedule()
    definition = _definition()
    prepared = _prepared(definition)
    repository = SimpleNamespace(
        load_claim=AsyncMock(return_value=claimed),
        disable_claim=AsyncMock(),
        advance_and_insert_run=AsyncMock(return_value=False),
    )
    monkeypatch.setattr(executor.WorkflowDefinition, "get", AsyncMock(return_value=definition))
    monkeypatch.setattr(executor, "resolve_workflow_version", AsyncMock(return_value=prepared))
    monkeypatch.setattr(executor, "check_run_principal_access", AsyncMock())
    monkeypatch.setattr(executor, "calculate_next_run_at", lambda cron, tz: datetime.now(UTC))

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is None
    repository.disable_claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_scheduled_run_returns_claim_definition_and_run_on_happy_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    claimed = _claimed_schedule(workflow_version=1)
    definition = _definition(version=3)
    archived_snapshot = {"name": "wf-v1"}
    prepared = PreparedWorkflowRunDefinition(definition.id, definition, archived_snapshot, 1)
    repository = SimpleNamespace(
        load_claim=AsyncMock(return_value=claimed),
        disable_claim=AsyncMock(),
        advance_and_insert_run=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(executor.WorkflowDefinition, "get", AsyncMock(return_value=definition))
    resolve_mock = AsyncMock(return_value=prepared)
    access_mock = AsyncMock()
    monkeypatch.setattr(executor, "resolve_workflow_version", resolve_mock)
    monkeypatch.setattr(executor, "check_run_principal_access", access_mock)
    monkeypatch.setattr(executor, "calculate_next_run_at", lambda cron, tz: datetime.now(UTC))

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is not None
    result_claimed, result_prepared, result_run, result_lease = result
    assert result_claimed is claimed
    assert result_prepared is prepared
    assert result_run.workflow_definition_id == definition.id
    assert result_run.workflow_version == 1
    assert result_run.definition_snapshot == archived_snapshot
    assert result_run.triggering_user_id == str(claimed.run_as_user_id)
    assert result_run.id == result_lease.doc_id
    assert result_run.lease_owner == "owner-1"
    resolve_mock.assert_awaited_once_with(definition, 1)
    access_mock.assert_awaited_once_with(
        str(claimed.run_as_user_id),
        prepared.definition,
        workflow_permission="VIEW",
    )
    repository.disable_claim.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"workflow_version": None},
        {"run_as_user_id": None},
    ],
)
async def test_prepare_scheduled_run_disables_unpinned_or_unbound_schedule(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, object],
) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    claimed = _claimed_schedule(**overrides)
    definition = _definition()
    repository = SimpleNamespace(
        load_claim=AsyncMock(return_value=claimed),
        disable_claim=AsyncMock(return_value=True),
        advance_and_insert_run=AsyncMock(),
    )
    monkeypatch.setattr(executor.WorkflowDefinition, "get", AsyncMock(return_value=definition))

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is None
    repository.disable_claim.assert_awaited_once_with(
        claimed.id,
        claimed.lease_token,
        ScheduleDisabledReason.VERSION_NOT_PINNED,
        extra_filter={
            "workflow_version": claimed.workflow_version,
            "run_as_user_id": claimed.run_as_user_id,
        },
    )
    repository.advance_and_insert_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_scheduled_run_disables_schedule_when_pinned_version_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    claimed = _claimed_schedule(workflow_version=99)
    definition = _definition(version=3)
    repository = SimpleNamespace(
        load_claim=AsyncMock(return_value=claimed),
        disable_claim=AsyncMock(return_value=True),
        advance_and_insert_run=AsyncMock(),
    )
    monkeypatch.setattr(executor.WorkflowDefinition, "get", AsyncMock(return_value=definition))
    monkeypatch.setattr(
        executor,
        "resolve_workflow_version",
        AsyncMock(side_effect=WorkflowVersionNotFoundError("not found")),
    )

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is None
    repository.disable_claim.assert_awaited_once_with(
        claimed.id,
        claimed.lease_token,
        ScheduleDisabledReason.VERSION_NOT_FOUND,
        extra_filter={"workflow_version": 99},
    )
    repository.advance_and_insert_run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("denial_reason", "key", "expected_disabled_reason"),
    [
        (RunAccessDenialReason.NO_PRINCIPAL, None, ScheduleDisabledReason.RUN_AS_USER_NOT_FOUND),
        (RunAccessDenialReason.USER_NOT_FOUND, None, ScheduleDisabledReason.RUN_AS_USER_NOT_FOUND),
        (RunAccessDenialReason.WORKFLOW_PERMISSION, None, ScheduleDisabledReason.WORKFLOW_ACCESS_REVOKED),
        (RunAccessDenialReason.EXECUTOR, "github-mcp", ScheduleDisabledReason.EXECUTOR_ACCESS_REVOKED),
    ],
)
async def test_prepare_scheduled_run_disables_schedule_on_preflight_denial(
    monkeypatch: pytest.MonkeyPatch,
    denial_reason: RunAccessDenialReason,
    key: str | None,
    expected_disabled_reason: ScheduleDisabledReason,
) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    claimed = _claimed_schedule(workflow_version=2)
    definition = _definition(version=2)
    prepared = _prepared(definition)
    repository = SimpleNamespace(
        load_claim=AsyncMock(return_value=claimed),
        disable_claim=AsyncMock(return_value=True),
        skip_occurrence=AsyncMock(),
        advance_and_insert_run=AsyncMock(),
    )
    monkeypatch.setattr(executor.WorkflowDefinition, "get", AsyncMock(return_value=definition))
    monkeypatch.setattr(executor, "resolve_workflow_version", AsyncMock(return_value=prepared))
    monkeypatch.setattr(
        executor,
        "check_run_principal_access",
        AsyncMock(side_effect=RunAccessDeniedError("denied", reason=denial_reason, key=key)),
    )

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is None
    repository.disable_claim.assert_awaited_once_with(
        claimed.id,
        claimed.lease_token,
        expected_disabled_reason,
        extra_filter={
            "workflow_version": claimed.workflow_version,
            "run_as_user_id": claimed.run_as_user_id,
        },
    )
    repository.skip_occurrence.assert_not_awaited()
    repository.advance_and_insert_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_scheduled_run_fires_when_user_lost_edit_but_kept_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from registry_pkgs.access_control import ResourcePermissions
    from registry_pkgs.workflows import run_access

    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    claimed = _claimed_schedule(workflow_version=2)
    definition = _definition(version=2)
    definition.nodes = []
    prepared = _prepared(definition)
    repository = SimpleNamespace(
        load_claim=AsyncMock(return_value=claimed),
        disable_claim=AsyncMock(),
        skip_occurrence=AsyncMock(),
        advance_and_insert_run=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(executor.WorkflowDefinition, "get", AsyncMock(return_value=definition))
    monkeypatch.setattr(executor, "resolve_workflow_version", AsyncMock(return_value=prepared))
    monkeypatch.setattr(executor, "calculate_next_run_at", lambda cron, tz: datetime.now(UTC))
    monkeypatch.setattr(
        run_access.User,
        "get",
        AsyncMock(return_value=SimpleNamespace(id=claimed.run_as_user_id)),
    )
    monkeypatch.setattr(run_access, "resolve_group_ids_for_loaded_user", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        run_access,
        "get_user_permissions_for_resources",
        AsyncMock(return_value={definition.id: ResourcePermissions(VIEW=True, EDIT=False)}),
    )

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is not None
    repository.disable_claim.assert_not_awaited()
    repository.skip_occurrence.assert_not_awaited()
    repository.advance_and_insert_run.assert_awaited_once()


@pytest.mark.asyncio
async def test_prepare_scheduled_run_skips_occurrence_on_transient_access_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    claimed = _claimed_schedule(workflow_version=2)
    definition = _definition(version=2)
    prepared = _prepared(definition)
    next_run_at = datetime.now(UTC) + timedelta(minutes=30)
    repository = SimpleNamespace(
        load_claim=AsyncMock(return_value=claimed),
        disable_claim=AsyncMock(),
        skip_occurrence=AsyncMock(return_value=True),
        release_claim=AsyncMock(),
        advance_and_insert_run=AsyncMock(),
    )
    monkeypatch.setattr(executor.WorkflowDefinition, "get", AsyncMock(return_value=definition))
    monkeypatch.setattr(executor, "resolve_workflow_version", AsyncMock(return_value=prepared))
    monkeypatch.setattr(
        executor,
        "check_run_principal_access",
        AsyncMock(side_effect=RuntimeError("ACL outage")),
    )
    monkeypatch.setattr(executor, "calculate_next_run_at", lambda cron, tz: next_run_at)

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is None
    repository.skip_occurrence.assert_awaited_once_with(
        claimed.id,
        claimed.lease_token,
        next_run_at,
        extra_filter={
            "cron_expression": claimed.cron_expression,
            "timezone": claimed.timezone,
        },
    )
    repository.release_claim.assert_not_awaited()
    repository.disable_claim.assert_not_awaited()
    repository.advance_and_insert_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_scheduled_run_releases_claim_when_skip_fencing_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    claimed = _claimed_schedule(workflow_version=2)
    definition = _definition(version=2)
    prepared = _prepared(definition)
    next_run_at = datetime.now(UTC) + timedelta(minutes=30)
    repository = SimpleNamespace(
        load_claim=AsyncMock(return_value=claimed),
        disable_claim=AsyncMock(),
        skip_occurrence=AsyncMock(return_value=False),
        release_claim=AsyncMock(return_value=True),
        advance_and_insert_run=AsyncMock(),
    )
    monkeypatch.setattr(executor.WorkflowDefinition, "get", AsyncMock(return_value=definition))
    monkeypatch.setattr(executor, "resolve_workflow_version", AsyncMock(return_value=prepared))
    monkeypatch.setattr(
        executor,
        "check_run_principal_access",
        AsyncMock(side_effect=RuntimeError("ACL outage")),
    )
    monkeypatch.setattr(executor, "calculate_next_run_at", lambda cron, tz: next_run_at)

    result = await executor._prepare_scheduled_run(schedule, repository, "owner-1")

    assert result is None
    repository.skip_occurrence.assert_awaited_once_with(
        claimed.id,
        claimed.lease_token,
        next_run_at,
        extra_filter={
            "cron_expression": claimed.cron_expression,
            "timezone": claimed.timezone,
        },
    )
    repository.release_claim.assert_awaited_once_with(claimed.id, claimed.lease_token)
    repository.disable_claim.assert_not_awaited()
    repository.advance_and_insert_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_run_status_projects_status(monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = PydanticObjectId()
    collection = SimpleNamespace(find_one=AsyncMock(return_value={"status": WorkflowRunStatus.COMPLETED.value}))
    monkeypatch.setattr(executor.WorkflowRun, "get_pymongo_collection", classmethod(lambda cls: collection))

    status = await executor._read_run_status(run_id)

    assert status == WorkflowRunStatus.COMPLETED
    flt, projection = collection.find_one.await_args.args
    assert flt == {"_id": run_id}
    assert projection == {"status": 1}


@pytest.mark.asyncio
async def test_read_run_status_defaults_to_failed_when_run_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    collection = SimpleNamespace(find_one=AsyncMock(return_value=None))
    monkeypatch.setattr(executor.WorkflowRun, "get_pymongo_collection", classmethod(lambda cls: collection))

    assert await executor._read_run_status(PydanticObjectId()) == WorkflowRunStatus.FAILED


@pytest.mark.asyncio
async def test_finish_schedule_uses_fencing_token(monkeypatch: pytest.MonkeyPatch) -> None:
    repository = SimpleNamespace(finish_claim=AsyncMock(return_value=False))
    schedule = SimpleNamespace(id=PydanticObjectId(), lease_token="lease-1")
    run = SimpleNamespace(id=PydanticObjectId())

    await executor._finish_schedule(schedule, run, WorkflowRunStatus.COMPLETED, repository)

    repository.finish_claim.assert_awaited_once_with(
        schedule.id,
        "lease-1",
        run.id,
        WorkflowRunStatus.COMPLETED,
    )


@pytest.mark.asyncio
async def test_renew_lease_stops_when_claim_is_superseded(monkeypatch: pytest.MonkeyPatch) -> None:
    repository = SimpleNamespace(renew_claim=AsyncMock(return_value=False))

    async def no_sleep(_stop: asyncio.Event, _timeout: float) -> bool:
        return False

    monkeypatch.setattr(executor, "interruptible_sleep", no_sleep)

    # lease_seconds large so the lapse check doesn't fire before the first renew.
    await executor._renew_lease(repository, PydanticObjectId(), "lease-1", 120, asyncio.Event())

    repository.renew_claim.assert_awaited_once()


@pytest.mark.asyncio
async def test_renew_lease_tolerates_transient_errors_and_keeps_renewing(monkeypatch: pytest.MonkeyPatch) -> None:
    stop_event = asyncio.Event()
    calls = 0

    async def renew(*_args: object) -> bool:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise RuntimeError("mongo blip")
        if calls >= 4:
            stop_event.set()  # end the loop after proving it kept renewing past the errors
        return True

    repository = SimpleNamespace(renew_claim=renew)

    async def fake_sleep(ev: asyncio.Event, _timeout: float) -> bool:
        return ev.is_set()

    monkeypatch.setattr(executor, "interruptible_sleep", fake_sleep)

    await asyncio.wait_for(
        executor._renew_lease(repository, PydanticObjectId(), "lease-1", 120, stop_event),
        timeout=1,
    )

    assert calls == 4  # two exceptions survived, then two successful renewals


@pytest.mark.asyncio
async def test_renew_lease_returns_once_claim_lapses(monkeypatch: pytest.MonkeyPatch) -> None:
    """When renew_claim keeps failing long enough that locked_until passes, the loop gives up."""
    renew = AsyncMock(side_effect=RuntimeError("mongo down"))
    repository = SimpleNamespace(renew_claim=renew)

    async def tick(_stop: asyncio.Event, _timeout: float) -> bool:
        await asyncio.sleep(0.02)
        return False

    monkeypatch.setattr(executor, "interruptible_sleep", tick)

    # lease_seconds 0.05: after ~3 ticks of 0.02s, now passes last_renewed_until and the loop returns.
    await asyncio.wait_for(
        executor._renew_lease(repository, PydanticObjectId(), "lease-1", 0.05, stop_event=asyncio.Event()),
        timeout=1,
    )

    assert renew.await_count >= 1
