import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from beanie import PydanticObjectId
from pymongo.errors import ServerSelectionTimeoutError

from workflow_worker import executor, main


def test_handle_task_done_removes_and_observes_completed_task() -> None:
    task = MagicMock(spec=asyncio.Task)
    in_flight = {task}

    main._handle_task_done(task, in_flight)

    assert not in_flight
    task.result.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runner_error", [None, RuntimeError, asyncio.CancelledError], ids=["success", "startup-error", "cancelled"]
)
async def test_main_initializes_and_closes_shared_resources(
    monkeypatch: pytest.MonkeyPatch,
    runner_error: type[BaseException] | None,
) -> None:
    mock_settings = SimpleNamespace(
        mongo_config=object(),
        redis_config=object(),
        redis_key_prefix="worker-prefix",
        encryption_key=b"0" * 32,
        egress_policy=object(),
    )
    redis_client = object()
    directive_queue = object()
    cancellation_manager = object()
    a2a_transport = SimpleNamespace(aclose=AsyncMock())
    azure_client_cache = SimpleNamespace(close=AsyncMock())
    azure_model_credential = SimpleNamespace(token_provider=object(), close=MagicMock())
    runner = object()
    repository = object()
    loop = SimpleNamespace(add_signal_handler=MagicMock())
    init_mongodb = AsyncMock()
    run_scheduler_loop = AsyncMock()
    close_mongodb = AsyncMock()
    create_redis = AsyncMock(return_value=redis_client)
    close_redis = AsyncMock()
    initialize_telemetry = MagicMock()
    shutdown_telemetry_safe = MagicMock()

    async def build_runner(
        queue: object, redis: object, client_factory: main.A2AClientFactory, cache: object, credential: object
    ) -> object:
        assert queue is directive_queue and redis is redis_client
        assert cache is azure_client_cache and credential is azure_model_credential
        async with client_factory() as first, client_factory() as second:
            assert first is not second
            assert first._transport.transport is second._transport.transport is a2a_transport
            assert first.timeout == main.a2a_http.Timeout(connect=30.0, read=None, write=60.0, pool=30.0)
        a2a_transport.aclose.assert_not_awaited()
        if runner_error is not None:
            raise runner_error
        return runner

    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main, "_initialize_telemetry", initialize_telemetry)
    monkeypatch.setattr(main, "_shutdown_telemetry_safe", shutdown_telemetry_safe)
    monkeypatch.setattr(main, "init_mongodb", init_mongodb)
    monkeypatch.setattr(main.MongoDB, "get_database", object)
    monkeypatch.setattr(main, "WorkflowScheduleRepository", lambda _database: repository)
    monkeypatch.setattr(main, "create_async_redis_client", create_redis)
    monkeypatch.setattr(main, "DirectiveQueue", lambda: directive_queue)
    monkeypatch.setattr(main, "MongoBackedCancellationManager", lambda **_kwargs: cancellation_manager)
    monkeypatch.setattr(main, "set_cancellation_manager", MagicMock())
    monkeypatch.setattr(main, "guarded_a2a_transport", lambda: a2a_transport)
    monkeypatch.setattr(main, "AzureFoundryClientCache", lambda **_kwargs: azure_client_cache)
    monkeypatch.setattr(main, "AzureModelCredential", lambda: azure_model_credential)
    monkeypatch.setattr(main, "_build_runner", build_runner)
    monkeypatch.setattr(main.asyncio, "get_running_loop", lambda: loop)
    monkeypatch.setattr(main, "_run_scheduler_loop", run_scheduler_loop)
    monkeypatch.setattr(main, "close_async_redis_client", close_redis)
    monkeypatch.setattr(main, "close_mongodb", close_mongodb)

    if runner_error is None:
        await main.main()
        run_scheduler_loop.assert_awaited_once()
        assert run_scheduler_loop.await_args.args[1] is runner
        assert run_scheduler_loop.await_args.args[2] is repository
        assert loop.add_signal_handler.call_count == 2
    else:
        with pytest.raises(runner_error):
            await main.main()
        run_scheduler_loop.assert_not_awaited()

    init_mongodb.assert_awaited_once_with(mock_settings.mongo_config)
    create_redis.assert_awaited_once_with(mock_settings.redis_config)
    a2a_transport.aclose.assert_awaited_once_with()
    azure_client_cache.close.assert_awaited_once_with()
    azure_model_credential.close.assert_called_once_with()
    close_redis.assert_awaited_once_with(redis_client)
    close_mongodb.assert_awaited_once_with()
    initialize_telemetry.assert_called_once_with()
    shutdown_telemetry_safe.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("owns_mongodb", [True, False])
async def test_cancelled_redis_startup_only_closes_owned_mongodb(
    monkeypatch: pytest.MonkeyPatch, owns_mongodb: bool
) -> None:
    monkeypatch.setattr(main, "_initialize_telemetry", MagicMock())
    monkeypatch.setattr(main, "_shutdown_telemetry_safe", MagicMock())
    monkeypatch.setattr(main.MongoDB, "client", None if owns_mongodb else object())
    monkeypatch.setattr(main.MongoDB, "get_database", object)
    monkeypatch.setattr(main, "init_mongodb", AsyncMock())
    monkeypatch.setattr(main, "WorkflowScheduleRepository", MagicMock())
    monkeypatch.setattr(main, "create_async_redis_client", AsyncMock(side_effect=asyncio.CancelledError))
    close_mongo = AsyncMock()
    close_redis = AsyncMock()
    monkeypatch.setattr(main, "close_mongodb", close_mongo)
    monkeypatch.setattr(main, "close_async_redis_client", close_redis)

    with pytest.raises(asyncio.CancelledError):
        await main.main()

    assert close_mongo.await_count == int(owns_mongodb)
    close_redis.assert_not_awaited()


def test_initialize_telemetry_is_best_effort_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every telemetry setup call may fail without crashing the worker startup."""

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("collector unreachable")

    mock_settings = SimpleNamespace(
        telemetry_config=SimpleNamespace(build_version="1.2.3"),
        configure_logging=boom,
    )

    basic_config = MagicMock()
    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main.logging, "basicConfig", basic_config)
    monkeypatch.setattr(main, "configure_structured_logging", boom)
    monkeypatch.setattr(main, "setup_metrics", boom)
    monkeypatch.setattr(main, "initialize_workflow_metrics", boom)
    monkeypatch.setattr(main, "setup_tracing", boom)

    # Must not raise even though every underlying call blows up.
    main._initialize_telemetry()

    basic_config.assert_called_once()


def test_initialize_telemetry_wires_setup_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    telemetry_config = SimpleNamespace(build_version="9.9.9")
    baseline_logging = MagicMock()
    mock_settings = SimpleNamespace(telemetry_config=telemetry_config, configure_logging=baseline_logging)
    configure_logging = MagicMock()
    setup_metrics = MagicMock()
    init_metrics = MagicMock()
    setup_tracing = MagicMock()

    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main, "configure_structured_logging", configure_logging)
    monkeypatch.setattr(main, "setup_metrics", setup_metrics)
    monkeypatch.setattr(main, "initialize_workflow_metrics", init_metrics)
    monkeypatch.setattr(main, "setup_tracing", setup_tracing)

    main._initialize_telemetry()

    baseline_logging.assert_called_once_with("workflow_worker")
    configure_logging.assert_called_once_with(
        "workflow_worker",
        "registry_pkgs",
        service_name="workflow-worker",
        service_version="9.9.9",
    )
    setup_metrics.assert_called_once_with("workflow-worker", telemetry_config)
    init_metrics.assert_called_once_with(telemetry_config)
    setup_tracing.assert_called_once_with("workflow-worker", telemetry_config)


def test_shutdown_telemetry_safe_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> None:
        raise RuntimeError("shutdown failed")

    monkeypatch.setattr(main, "shutdown_telemetry", boom)

    # Must swallow the failure so graceful shutdown always completes.
    main._shutdown_telemetry_safe()


@pytest.mark.asyncio
async def test_main_closes_redis_and_telemetry_after_scheduler_drains(monkeypatch: pytest.MonkeyPatch) -> None:
    """Redis and telemetry shutdown must run only after the scheduler loop (which drains in-flight runs) returns."""
    call_order: list[str] = []
    mock_settings = SimpleNamespace(
        mongo_config=object(),
        redis_config=object(),
        redis_key_prefix="worker-prefix",
        encryption_key=b"0" * 32,
        egress_policy=object(),
    )

    async def scheduler_loop(*_args: object) -> None:
        call_order.append("scheduler")

    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main, "_initialize_telemetry", MagicMock())
    monkeypatch.setattr(main, "_shutdown_telemetry_safe", lambda: call_order.append("shutdown"))
    monkeypatch.setattr(main, "init_mongodb", AsyncMock())
    monkeypatch.setattr(main.MongoDB, "get_database", object)
    monkeypatch.setattr(main, "WorkflowScheduleRepository", lambda _database: object())
    monkeypatch.setattr(main, "create_async_redis_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(main, "DirectiveQueue", object)
    monkeypatch.setattr(main, "MongoBackedCancellationManager", lambda **_kwargs: object())
    monkeypatch.setattr(main, "set_cancellation_manager", MagicMock())
    transport = SimpleNamespace(aclose=AsyncMock(side_effect=lambda: call_order.append("transport")))
    monkeypatch.setattr(main, "guarded_a2a_transport", lambda: transport)
    monkeypatch.setattr(main, "AzureFoundryClientCache", lambda **_kwargs: SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(
        main,
        "AzureModelCredential",
        lambda: SimpleNamespace(token_provider=object(), close=MagicMock()),
    )
    monkeypatch.setattr(main, "_build_runner", AsyncMock(return_value=object()))
    monkeypatch.setattr(main.asyncio, "get_running_loop", lambda: SimpleNamespace(add_signal_handler=MagicMock()))
    monkeypatch.setattr(main, "_run_scheduler_loop", scheduler_loop)
    monkeypatch.setattr(
        main, "close_async_redis_client", AsyncMock(side_effect=lambda _client: call_order.append("redis"))
    )
    monkeypatch.setattr(main, "close_mongodb", AsyncMock())

    await main.main()

    assert call_order == ["scheduler", "transport", "redis", "shutdown"]


@pytest.mark.asyncio
async def test_build_runner_supplies_a2a_headers_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_settings = SimpleNamespace(
        aws_region="us-east-1",
        aws_access_key_id=None,
        aws_secret_access_key=None,
        aws_session_token=None,
        encryption_key=b"test-key",
        jwt_signing_config=object(),
    )
    headers_provider = object()
    mcp_headers_provider = object()
    captured: dict[str, object] = {}

    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main.MongoDB, "get_client", lambda: object())
    monkeypatch.setattr(main.MongoDB, "database_name", "jarvis", raising=False)
    monkeypatch.setattr(main, "make_a2a_headers_provider", lambda **kwargs: headers_provider)
    monkeypatch.setattr(main, "_build_mcp_headers_provider", AsyncMock(return_value=mcp_headers_provider))
    monkeypatch.setattr(main, "WorkflowRunner", lambda **kwargs: captured.update(kwargs) or object())

    azure_client_cache = object()
    azure_model_credential = SimpleNamespace(token_provider=object())
    client_factory = MagicMock()
    await main._build_runner(object(), object(), client_factory, azure_client_cache, azure_model_credential)

    assert captured["a2a_client_factory"] is client_factory
    client_factory.assert_not_called()
    assert captured["headers_provider"] is headers_provider
    assert "fallback_model" not in captured
    assert captured["encryption_key"] == b"test-key"
    assert captured["mcp_headers_provider"] is mcp_headers_provider
    assert captured["azure_ad_token_provider"] is azure_model_credential.token_provider


@pytest.mark.asyncio
async def test_build_mcp_headers_provider_is_non_interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_settings = SimpleNamespace(
        encryption_key=b"0" * 32,
        registry_app_name="jarvis-registry",
        registry_client_url="http://localhost:5173",
        redis_key_prefix="worker-prefix",
        jwt_signing_config=object(),
    )
    captured: dict[str, object] = {}

    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main, "UserService", object)
    monkeypatch.setattr(main, "TokenService", lambda **_kwargs: object())
    flow_state_manager = MagicMock(return_value=SimpleNamespace(initialize=AsyncMock()))
    oauth_service = MagicMock()
    monkeypatch.setattr(main, "FlowStateManager", flow_state_manager)
    monkeypatch.setattr(main, "MCPOAuthService", oauth_service)
    monkeypatch.setattr(main, "make_mcp_headers_provider", lambda **kwargs: captured.update(kwargs) or object())

    redis_client = object()
    await main._build_mcp_headers_provider(redis_client)
    flow_state_manager.assert_called_once_with(redis_client=redis_client, redis_key_prefix="worker-prefix")
    assert oauth_service.call_args.kwargs["redis_client"] is redis_client

    # Scheduled runs must be non-interactive so no Redis OAuth flow is minted.
    assert captured["interactive"] is False
    assert captured["scope_resolver"]({"scopes": ["servers-read"]}) == ["servers-read"]


def _loop_settings(**overrides: object) -> SimpleNamespace:
    defaults: dict[str, object] = {
        "lease_duration_seconds": 300,
        "max_concurrent_runs": 2,
        "max_claimed_runs": 4,
        "max_sleep_seconds": 30.0,
        "shutdown_drain_seconds": 40.0,
        "shutdown_finalize_seconds": 10.0,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.mark.asyncio
async def test_scheduler_loop_sleeps_until_next_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    stop_event = asyncio.Event()
    mock_settings = _loop_settings()
    deadline = datetime.now(UTC) + timedelta(seconds=5)
    claim = AsyncMock(return_value=None)
    peek = AsyncMock(return_value=deadline)
    repository = SimpleNamespace(claim_due=claim, peek_next_deadline=peek)

    async def fake_sleep(ev: asyncio.Event, timeout: float) -> bool:
        assert 0 < timeout <= 5
        ev.set()
        return True

    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main, "interruptible_sleep", fake_sleep)

    await main._run_scheduler_loop(stop_event, SimpleNamespace(), repository, "owner-1")

    claim.assert_awaited_once_with(300)
    peek.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_scheduler_loop_immediately_continues_after_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    stop_event = asyncio.Event()
    mock_settings = _loop_settings(lease_duration_seconds=120, max_concurrent_runs=1, max_claimed_runs=2)
    schedule = SimpleNamespace()

    async def claim_once(_lease_seconds: int) -> object:
        stop_event.set()
        return schedule

    execute = AsyncMock()
    peek = AsyncMock()
    repository = SimpleNamespace(claim_due=claim_once, peek_next_deadline=peek)
    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main, "run_bounded", execute)

    await main._run_scheduler_loop(stop_event, SimpleNamespace(), repository, "owner-1")

    # Called (coroutine built + task created); the task is cancelled by the shutdown drain before it
    # runs, so assert on the call args rather than the await.
    execute.assert_called_once()
    assert execute.call_args.args[0] is schedule
    assert execute.call_args.args[4] == "owner-1"
    assert execute.call_args.kwargs["lease_seconds"] == 120
    peek.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduler_loop_stops_claiming_at_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    stop_event = asyncio.Event()
    release_runs = asyncio.Event()
    two_runs_started = asyncio.Event()
    claimed_count = 0
    started_count = 0
    mock_settings = _loop_settings(lease_duration_seconds=120, max_concurrent_runs=1, max_claimed_runs=2)

    async def claim_schedule(_lease_seconds: int) -> object | None:
        nonlocal claimed_count
        claimed_count += 1
        if claimed_count <= 3:
            return SimpleNamespace(id=claimed_count)
        stop_event.set()
        return None

    async def execute(*_args: object, **_kwargs: object) -> None:
        nonlocal started_count
        started_count += 1
        if started_count == 2:
            two_runs_started.set()
        await release_runs.wait()

    repository = SimpleNamespace(
        claim_due=claim_schedule,
        peek_next_deadline=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main, "run_bounded", execute)

    scheduler_task = asyncio.create_task(main._run_scheduler_loop(stop_event, SimpleNamespace(), repository, "owner-1"))
    await asyncio.wait_for(two_runs_started.wait(), timeout=1)

    assert claimed_count == 2

    release_runs.set()
    await asyncio.wait_for(scheduler_task, timeout=1)
    assert claimed_count == 4


@pytest.mark.asyncio
async def test_wait_for_claim_capacity_is_interrupted_by_stop_signal() -> None:
    stop_event = asyncio.Event()
    run_blocker = asyncio.Event()
    in_flight = {asyncio.create_task(run_blocker.wait())}

    capacity_waiter = asyncio.create_task(main._wait_for_claim_capacity(stop_event, in_flight, max_claimed_runs=1))
    await asyncio.sleep(0)
    stop_event.set()

    await asyncio.wait_for(capacity_waiter, timeout=1)
    assert not next(iter(in_flight)).done()

    run_blocker.set()
    await asyncio.gather(*in_flight)


@pytest.mark.asyncio
async def test_drain_in_flight_lets_running_task_finish_within_drain() -> None:
    done_flag = asyncio.Event()

    async def quick() -> None:
        await asyncio.sleep(0.01)
        done_flag.set()

    task: asyncio.Task[None] = asyncio.create_task(quick())
    await asyncio.sleep(0)

    await main._drain_in_flight({task}, {task}, drain_seconds=1.0, finalize_seconds=0.05)

    assert task.done() and not task.cancelled()
    assert done_flag.is_set()


@pytest.mark.asyncio
async def test_drain_in_flight_cancels_queued_and_finalizes_running() -> None:
    async def forever() -> None:
        await asyncio.Event().wait()

    queued: asyncio.Task[None] = asyncio.create_task(forever())
    running: asyncio.Task[None] = asyncio.create_task(forever())
    await asyncio.sleep(0)

    # queued is NOT in executing → cancelled immediately; running is → cancelled only after the drain.
    await main._drain_in_flight({queued, running}, {running}, drain_seconds=0.05, finalize_seconds=0.1)

    assert queued.cancelled()
    assert running.cancelled()


@pytest.mark.asyncio
async def test_drain_in_flight_waits_for_queued_release_when_running_finishes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queued task's release_claim must complete even when the running task finishes before it."""
    released: list[str] = []

    async def slow_release(_schedule_id: object, lease_token: str) -> bool:
        await asyncio.sleep(0.05)  # Mongo round trip outlasts the running task
        released.append(lease_token)
        return True

    async def renew(*args: object) -> None:
        await args[-1].wait()  # stop_event

    async def quick_execute(*_args: object) -> None:
        await asyncio.sleep(0.01)

    monkeypatch.setattr(executor, "_renew_lease", renew)
    monkeypatch.setattr(executor, "_execute_schedule", quick_execute)
    repository = SimpleNamespace(release_claim=slow_release)
    semaphore = asyncio.Semaphore(1)
    executing: set[asyncio.Task[None]] = set()
    in_flight = {
        asyncio.create_task(
            main.run_bounded(
                SimpleNamespace(id=PydanticObjectId(), lease_token=f"lease-{i}"),
                semaphore,
                SimpleNamespace(),
                repository,
                "owner-1",
                executing,
            )
        )
        for i in range(2)
    }
    await asyncio.sleep(0)  # first task enters the semaphore, second queues behind it
    assert len(executing) == 1

    await main._drain_in_flight(in_flight, executing, drain_seconds=1.0, finalize_seconds=0.1)

    assert len(released) == 1


@pytest.mark.asyncio
async def test_scheduler_loop_returns_within_shutdown_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run that never finishes on its own must not block shutdown past drain + finalize (+1s)."""
    stop_event = asyncio.Event()
    mock_settings = _loop_settings(
        lease_duration_seconds=120,
        max_concurrent_runs=1,
        max_claimed_runs=2,
        shutdown_drain_seconds=0.1,
        shutdown_finalize_seconds=0.1,
    )
    never = asyncio.Event()
    claimed = False

    async def claim(_lease_seconds: int) -> object | None:
        nonlocal claimed
        if not claimed:
            claimed = True
            return SimpleNamespace(id=1, lease_token="lease-1")
        stop_event.set()
        return None

    async def run_forever(
        _schedule: object,
        _semaphore: object,
        _runner: object,
        _repository: object,
        _lease_owner: str,
        executing: set[asyncio.Task[None]],
        lease_seconds: int = 300,
    ) -> None:
        current = asyncio.current_task()
        assert current is not None
        executing.add(current)
        try:
            await never.wait()
        finally:
            executing.discard(current)

    repository = SimpleNamespace(claim_due=claim, peek_next_deadline=AsyncMock(return_value=None))
    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main, "run_bounded", run_forever)

    start = asyncio.get_event_loop().time()
    await asyncio.wait_for(
        main._run_scheduler_loop(stop_event, SimpleNamespace(), repository, "owner-1"),
        timeout=0.1 + 0.1 + 1,
    )
    assert asyncio.get_event_loop().time() - start < 0.1 + 0.1 + 1


@pytest.mark.asyncio
async def test_scheduler_loop_retries_after_claim_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    stop_event = asyncio.Event()
    claim = AsyncMock(side_effect=[ServerSelectionTimeoutError("boom"), None])
    peek = AsyncMock(return_value=None)
    repository = SimpleNamespace(claim_due=claim, peek_next_deadline=peek)
    sleeps: list[float] = []

    async def fake_sleep(ev: asyncio.Event, timeout: float) -> bool:
        sleeps.append(timeout)
        if len(sleeps) == 1:
            return False
        ev.set()
        return True

    monkeypatch.setattr(main, "settings", _loop_settings())
    monkeypatch.setattr(main, "interruptible_sleep", fake_sleep)

    with caplog.at_level(logging.ERROR, logger=main.logger.name):
        await main._run_scheduler_loop(stop_event, SimpleNamespace(), repository, "owner-1")

    assert claim.await_count == 2
    assert sleeps[0] == main._POLL_ERROR_RETRY_SECONDS
    peek.assert_awaited_once_with()
    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert "Workflow schedule poll failed" in error_records[0].getMessage()
    assert error_records[0].exc_info is not None


@pytest.mark.asyncio
async def test_scheduler_loop_retries_after_peek_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    stop_event = asyncio.Event()
    claim = AsyncMock(return_value=None)
    peek = AsyncMock(side_effect=[ServerSelectionTimeoutError("boom"), None])
    repository = SimpleNamespace(claim_due=claim, peek_next_deadline=peek)
    sleeps: list[float] = []

    async def fake_sleep(ev: asyncio.Event, timeout: float) -> bool:
        sleeps.append(timeout)
        if len(sleeps) == 1:
            return False
        ev.set()
        return True

    monkeypatch.setattr(main, "settings", _loop_settings())
    monkeypatch.setattr(main, "interruptible_sleep", fake_sleep)

    with caplog.at_level(logging.ERROR, logger=main.logger.name):
        await main._run_scheduler_loop(stop_event, SimpleNamespace(), repository, "owner-1")

    assert claim.await_count == 2
    assert peek.await_count == 2
    assert sleeps[0] == main._POLL_ERROR_RETRY_SECONDS
    error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert "Workflow schedule poll failed" in error_records[0].getMessage()
    assert error_records[0].exc_info is not None


@pytest.mark.asyncio
async def test_scheduler_loop_error_retry_keeps_in_flight_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    stop_event = asyncio.Event()
    mock_settings = _loop_settings(shutdown_drain_seconds=0.1, shutdown_finalize_seconds=0.1)
    started = asyncio.Event()
    never = asyncio.Event()
    run_task: asyncio.Task[None] | None = None
    alive_during_retry: bool | None = None
    sleeps: list[float] = []

    claim = AsyncMock(
        side_effect=[
            SimpleNamespace(id=1, lease_token="lease-1"),
            ServerSelectionTimeoutError("boom"),
        ]
    )

    async def run_forever(
        _schedule: object,
        _semaphore: object,
        _runner: object,
        _repository: object,
        _lease_owner: str,
        executing: set[asyncio.Task[None]],
        lease_seconds: int = 300,
    ) -> None:
        nonlocal run_task
        current = asyncio.current_task()
        assert current is not None
        run_task = current
        executing.add(current)
        started.set()
        try:
            await never.wait()
        finally:
            executing.discard(current)

    async def fake_sleep(ev: asyncio.Event, timeout: float) -> bool:
        nonlocal alive_during_retry
        sleeps.append(timeout)
        await started.wait()
        assert run_task is not None
        alive_during_retry = not run_task.done() and run_task.cancelling() == 0
        ev.set()
        return True

    repository = SimpleNamespace(claim_due=claim, peek_next_deadline=AsyncMock(return_value=None))
    monkeypatch.setattr(main, "settings", mock_settings)
    monkeypatch.setattr(main, "run_bounded", run_forever)
    monkeypatch.setattr(main, "interruptible_sleep", fake_sleep)

    await asyncio.wait_for(
        main._run_scheduler_loop(stop_event, SimpleNamespace(), repository, "owner-1"),
        timeout=0.1 + 0.1 + 1,
    )

    assert sleeps == [main._POLL_ERROR_RETRY_SECONDS]
    assert alive_during_retry is True
    assert run_task is not None
    assert run_task.cancelled()


@pytest.mark.asyncio
async def test_scheduler_loop_propagates_cancellation_from_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    stop_event = asyncio.Event()
    claim = AsyncMock(side_effect=asyncio.CancelledError())
    peek = AsyncMock(return_value=None)
    sleep = AsyncMock()
    repository = SimpleNamespace(claim_due=claim, peek_next_deadline=peek)

    monkeypatch.setattr(main, "settings", _loop_settings())
    monkeypatch.setattr(main, "interruptible_sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await main._run_scheduler_loop(stop_event, SimpleNamespace(), repository, "owner-1")

    sleep.assert_not_awaited()
