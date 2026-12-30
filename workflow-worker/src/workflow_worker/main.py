import asyncio
import logging
import signal
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

from agno.run.cancel import set_cancellation_manager
from redis.asyncio import Redis

from registry_pkgs.core import a2a_http
from registry_pkgs.core.egress import configure_egress_policy, guarded_a2a_transport, per_call_a2a_client
from registry_pkgs.core.structured_logging import configure_structured_logging
from registry_pkgs.database.leased_job import interruptible_sleep
from registry_pkgs.database.mongodb import MongoDB, close_mongodb, init_mongodb
from registry_pkgs.database.redis_client import close_async_redis_client, create_async_redis_client
from registry_pkgs.federation.azure_foundry_client_cache import AzureFoundryClientCache
from registry_pkgs.oauth.flow_state_manager import FlowStateManager
from registry_pkgs.oauth.headers import HeaderBuildConfig
from registry_pkgs.oauth.oauth_service import MCPOAuthService
from registry_pkgs.oauth.token_service import TokenService
from registry_pkgs.oauth.user_service import UserService
from registry_pkgs.telemetry import setup_metrics, setup_tracing, shutdown_telemetry
from registry_pkgs.telemetry.workflow_metrics import initialize_workflow_metrics
from registry_pkgs.workflows.a2a_executor import A2AClientFactory
from registry_pkgs.workflows.a2a_headers_provider import make_a2a_headers_provider
from registry_pkgs.workflows.control import DirectiveQueue
from registry_pkgs.workflows.hitl import MongoBackedCancellationManager
from registry_pkgs.workflows.mcp_headers_provider import McpHeadersProvider, make_mcp_headers_provider
from registry_pkgs.workflows.model_resolution import AzureModelCredential
from registry_pkgs.workflows.runner import WorkflowRunner
from registry_pkgs.workflows.schedule_repository import WorkflowScheduleRepository
from workflow_worker.config import settings
from workflow_worker.executor import run_bounded
from workflow_worker.scheduler import calculate_sleep_seconds

logger = logging.getLogger("workflow_worker.main")

_SERVICE_NAME = "workflow-worker"
# Each failed MongoDB poll has already waited out the 10s serverSelectionTimeoutMS, so a 5s retry
# delay settles at roughly one attempt every 15s: quiet logs during outages, fast recovery after.
_POLL_ERROR_RETRY_SECONDS = 5.0


def _initialize_telemetry() -> None:
    """Best-effort telemetry setup that should not block the worker from starting."""
    try:
        settings.configure_logging("workflow_worker")
    except Exception:
        # Emergency fallback: if even baseline logging config fails, install a root handler so
        # startup/shutdown diagnostics are not silently dropped when nothing else configures one.
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s,p%(process)s,{%(filename)s:%(lineno)d},%(levelname)s,%(message)s",
        )
        logger.warning("Failed to configure baseline logging", exc_info=True)
    try:
        configure_structured_logging(
            "workflow_worker",
            "registry_pkgs",
            service_name=_SERVICE_NAME,
            service_version=settings.telemetry_config.build_version,
        )
    except Exception:
        logger.warning("Failed to configure structured logging", exc_info=True)
    try:
        setup_metrics(_SERVICE_NAME, settings.telemetry_config)
        initialize_workflow_metrics(settings.telemetry_config)
    except Exception:
        logger.warning("Failed to initialize metrics", exc_info=True)
    try:
        setup_tracing(_SERVICE_NAME, settings.telemetry_config)
    except Exception:
        logger.warning("Failed to initialize tracing", exc_info=True)


def _shutdown_telemetry_safe() -> None:
    """Best-effort telemetry shutdown that never raises."""
    try:
        shutdown_telemetry()
    except Exception:
        logger.warning("Failed to shutdown telemetry", exc_info=True)


def _handle_task_done(task: asyncio.Task[None], in_flight: set[asyncio.Task[None]]) -> None:
    """Remove a completed task and surface unexpected executor failures."""
    in_flight.discard(task)
    try:
        task.result()
    except asyncio.CancelledError:
        logger.info("Scheduled workflow execution task was cancelled")
    except Exception:
        logger.exception("Scheduled workflow execution task failed unexpectedly")


async def _wait_for_claim_capacity(
    stop_event: asyncio.Event,
    in_flight: set[asyncio.Task[None]],
    max_claimed_runs: int,
) -> None:
    """Apply backpressure when this worker already owns its maximum number of claims."""
    if len(in_flight) < max_claimed_runs:
        return

    stop_waiter = asyncio.create_task(stop_event.wait())
    try:
        await asyncio.wait({*in_flight, stop_waiter}, return_when=asyncio.FIRST_COMPLETED)
        # Let task done callbacks remove completed executions from in_flight.
        await asyncio.sleep(0)
    finally:
        if not stop_waiter.done():
            stop_waiter.cancel()
        await asyncio.gather(stop_waiter, return_exceptions=True)


async def _build_runner(
    directive_queue: DirectiveQueue,
    redis_client: Redis,
    a2a_client_factory: A2AClientFactory,
    azure_client_cache: AzureFoundryClientCache,
    azure_model_credential: AzureModelCredential,
) -> WorkflowRunner:
    """Construct the workflow runner and its A2A authentication provider."""
    headers_provider = make_a2a_headers_provider(
        jwt_config=settings.jwt_signing_config,
        azure_client_cache=azure_client_cache,
    )
    return WorkflowRunner(
        encryption_key=settings.encryption_key,
        azure_ad_token_provider=azure_model_credential.token_provider,
        db_client=MongoDB.get_client(),
        db_name=MongoDB.database_name,
        jwt_config=settings.jwt_signing_config,
        directive_queue=directive_queue,
        a2a_client_factory=a2a_client_factory,
        headers_provider=headers_provider,
        mcp_headers_provider=await _build_mcp_headers_provider(redis_client),
    )


async def _build_mcp_headers_provider(redis_client: Redis) -> McpHeadersProvider:
    """Build the non-interactive MCP OAuth headers provider for scheduled runs."""
    user_service = UserService()
    token_service = TokenService(user_service=user_service, encryption_key=settings.encryption_key)
    flow_state_manager = FlowStateManager(
        redis_client=redis_client,
        redis_key_prefix=settings.redis_key_prefix,
    )
    await flow_state_manager.initialize()
    oauth_service = MCPOAuthService(
        flow_manager=flow_state_manager,
        token_service_instance=token_service,
        registry_app_name=settings.registry_app_name,
        base_redirect_url=settings.registry_client_url,
        encryption_key=settings.encryption_key,
        redis_client=redis_client,
        redis_key_prefix=settings.redis_key_prefix,
    )
    cfg = HeaderBuildConfig(
        registry_app_name=settings.registry_app_name,
        jwt_signing_config=settings.jwt_signing_config,
        encryption_key=settings.encryption_key,
    )
    return make_mcp_headers_provider(
        oauth_service=oauth_service,
        cfg=cfg,
        scope_resolver=lambda ctx: list(ctx.get("scopes") or []),
        interactive=False,
    )


async def _drain_in_flight(
    in_flight: set[asyncio.Task[None]],
    executing: set[asyncio.Task[None]],
    drain_seconds: float,
    finalize_seconds: float,
) -> None:
    """Bounded graceful drain on shutdown, so the pod finalizes before K8s SIGKILLs it.

    1. Queued tasks (claimed but not past the semaphore) are cancelled; each releases its schedule
       claim so a peer worker runs the occurrence now. ``in_flight - executing`` is computed with no
       await in between, so no queued task can slip into executing before it is cancelled.
    2. Running tasks get up to ``drain_seconds`` to finish on their own. The cancelled queued tasks
       are awaited in the same window, so their ``release_claim`` round trip is not cut short by
       step 3 when the running tasks finish first.
    3. Whatever is still alive is cancelled and given ``finalize_seconds`` to write FAILED + release
       its leases (run and schedule). Anything still unfinished is logged; AS-1909's reaper finalizes
       those runs within one lease duration.
    """
    queued = in_flight - executing
    for task in queued:
        task.cancel()

    draining = {task for task in in_flight if not task.done()}
    if draining:
        await asyncio.wait(draining, timeout=drain_seconds)

    pending = {task for task in in_flight if not task.done()}
    for task in pending:
        task.cancel()
    if pending:
        _done, not_done = await asyncio.wait(pending, timeout=finalize_seconds)
        if not_done:
            logger.warning(
                "%d scheduled workflow task(s) did not finish within the shutdown window; "
                "the reaper will finalize them",
                len(not_done),
            )


async def _run_scheduler_loop(
    stop_event: asyncio.Event,
    runner: WorkflowRunner,
    schedule_repository: WorkflowScheduleRepository,
    lease_owner: str,
) -> None:
    """Main polling loop: claim → spawn task → continue, or sleep until next deadline.

    On claim success, immediately loops back to try claiming another (greedy).
    On claim failure, uses adaptive sleep capped at max_sleep_seconds to avoid
    busy-waiting. A failed MongoDB poll is logged and retried after
    _POLL_ERROR_RETRY_SECONDS, rather than ending the loop, because ending it
    would cancel every running workflow through the shutdown drain. On
    SIGTERM/SIGINT the stop_event breaks the loop and the finally block runs a
    bounded drain of in-flight tasks before returning.
    """
    in_flight: set[asyncio.Task[None]] = set()
    # Tasks that have entered the semaphore and are actually executing (vs. still queued). Shutdown
    # drain uses this to cancel queued tasks first and give running ones time to finish.
    executing: set[asyncio.Task[None]] = set()
    # Per-pod concurrency gate: at most N workflows execute simultaneously
    semaphore = asyncio.Semaphore(settings.max_concurrent_runs)
    try:
        while not stop_event.is_set():
            # Bound claimed + running work per pod. Without this guard, the greedy
            # claim loop can lock every due schedule while executions queue behind
            # the semaphore, starving peer workers and creating unbounded heartbeats.
            await _wait_for_claim_capacity(stop_event, in_flight, settings.max_claimed_runs)
            if stop_event.is_set():
                break

            # Step 1: Try to atomically claim the most urgent due schedule, or peek
            # the nearest future deadline when nothing is due.
            try:
                schedule = await schedule_repository.claim_due(settings.lease_duration_seconds)
                next_due = None if schedule is not None else await schedule_repository.peek_next_deadline()
            except Exception:
                logger.exception("Workflow schedule poll failed; retrying in %.1fs", _POLL_ERROR_RETRY_SECONDS)
                await interruptible_sleep(stop_event, _POLL_ERROR_RETRY_SECONDS)
                continue

            if schedule is not None:
                # Claimed — fire off execution in background, then immediately
                # loop back to claim the next one (greedy: drain all due work)
                task = asyncio.create_task(
                    run_bounded(
                        schedule,
                        semaphore,
                        runner,
                        schedule_repository,
                        lease_owner,
                        executing,
                        lease_seconds=settings.lease_duration_seconds,
                    )
                )
                in_flight.add(task)
                task.add_done_callback(lambda completed: _handle_task_done(completed, in_flight))
                continue

            # Step 2: Nothing due — sleep until the nearest future deadline, capped
            # at max_sleep_seconds so newly created/toggled schedules are discovered
            # within a bounded window
            sleep_seconds = calculate_sleep_seconds(
                next_due=next_due,
                now=datetime.now(UTC),
                max_sleep_seconds=settings.max_sleep_seconds,
            )
            logger.debug("No due workflow schedule; sleeping %.3fs", sleep_seconds)
            # interruptible_sleep: the sleep is cut short by SIGTERM/SIGINT setting stop_event.
            await interruptible_sleep(stop_event, sleep_seconds)
    finally:
        # Graceful shutdown: bounded drain so the pod finalizes its runs before SIGKILL.
        await _drain_in_flight(
            in_flight,
            executing,
            settings.shutdown_drain_seconds,
            settings.shutdown_finalize_seconds,
        )


async def main() -> None:
    """Worker entrypoint: init shared resources → run scheduler loop → graceful shutdown."""
    configure_egress_policy(settings.egress_policy)
    _initialize_telemetry()
    logger.info("Starting workflow worker")

    async with AsyncExitStack() as resources:
        resources.callback(_shutdown_telemetry_safe)
        if MongoDB.client is None:
            resources.push_async_callback(close_mongodb)
        await init_mongodb(settings.mongo_config)
        schedule_repository = WorkflowScheduleRepository(MongoDB.get_database())
        redis_client = await create_async_redis_client(settings.redis_config)
        resources.push_async_callback(close_async_redis_client, redis_client)

        # DirectiveQueue: in-process (per-run asyncio.Queue) fast path for control signals
        # (pause/resume/cancel). The cross-replica channel is the WorkflowRun.pending_directive field in
        # Mongo, which the executor wrapper falls back to reading when the in-process queue is empty.
        directive_queue = DirectiveQueue()
        # Global cancellation manager: runner checks for cancel directives during execution
        set_cancellation_manager(MongoBackedCancellationManager(directive_queue=directive_queue))
        # One owner id per worker process: stamped onto every WorkflowRun this pod leases, so the reaper
        # can tell this pod's runs from another's and its runs are never seen as unowned orphans.
        lease_owner = f"workflow-worker-{uuid4()}"

        azure_model_credential = AzureModelCredential()
        resources.callback(azure_model_credential.close)
        azure_client_cache = AzureFoundryClientCache(encryption_key=settings.encryption_key)
        resources.push_async_callback(azure_client_cache.close)
        a2a_transport = guarded_a2a_transport()
        resources.push_async_callback(a2a_transport.aclose)
        # Long-running steps share connections, but each execution needs an empty cookie jar.
        a2a_client_factory = partial(
            per_call_a2a_client, a2a_transport, timeout=a2a_http.Timeout(connect=30.0, read=None, write=60.0, pool=30.0)
        )
        runner = await _build_runner(
            directive_queue,
            redis_client,
            a2a_client_factory,
            azure_client_cache,
            azure_model_credential,
        )

        # -- Register OS signals for graceful shutdown --
        # get_running_loop: obtain the event loop created by asyncio.run()
        # add_signal_handler: on SIGTERM (Docker/K8s stop) or SIGINT (Ctrl+C),
        # set stop_event so the main loop exits and drains all in-flight tasks
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop_event.set)

        await _run_scheduler_loop(stop_event, runner, schedule_repository, lease_owner)


if __name__ == "__main__":
    asyncio.run(main())
