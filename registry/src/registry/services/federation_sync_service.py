import asyncio
import logging
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, auto
from typing import Any

from beanie import PydanticObjectId
from pydantic import ValidationError
from pymongo import ReturnDocument
from pymongo.asynchronous.client_session import AsyncClientSession

from registry_pkgs.database.guarded_write import guarded_set
from registry_pkgs.database.leased_job import Lease, LeaseLostError, run_with_lease
from registry_pkgs.database.mongodb import MongoDB
from registry_pkgs.federation.azure_foundry_client_cache import AzureFoundryClientCache
from registry_pkgs.models import A2AAgent, ExtendedMCPServer, PrincipalType, RegistryAccessRole, ResourceType
from registry_pkgs.models.a2a_agent import AgentConfig
from registry_pkgs.models.enums import (
    FederationJobPhase,
    FederationJobStatus,
    FederationJobType,
    FederationProviderType,
    FederationStatus,
    FederationSyncStatus,
    FederationTriggerType,
)
from registry_pkgs.models.extended_access_role import RegistryResourceType
from registry_pkgs.models.extended_acl_entry import RegistryAclEntry
from registry_pkgs.models.extended_mcp_server import normalize_server_name
from registry_pkgs.models.federation import (
    AgentCoreRuntimeAccessConfig,
    Federation,
    FederationLastSync,
    FederationLastSyncSummary,
    FederationStats,
)
from registry_pkgs.models.federation_metadata import (
    AgentCoreFederationMetadata,
    AzureFoundryFederationMetadata,
    FederationMetadata,
    detect_runtime_version_change,
    extract_enrichment_error,
    extract_runtime_arn,
)
from registry_pkgs.models.federation_sync_job import (
    FederationApplySummary,
    FederationDiscoverySummary,
    FederationSyncJob,
)
from registry_pkgs.models.mcp_resource_capture import RESOURCE_CAPTURE_KEY, resource_capture_revision

from ..constants import SYNC_MARKER_FIELDS
from ..core.config import settings
from ..utils.concurrency import run_bounded
from .background_task_tracker import BackgroundTaskTracker, TrackerShutdownError
from .embedding_maintenance_watcher import EmbeddingMaintenanceWatcher, raise_if_reindex_active
from .federation.federation_handlers import (
    AwsAgentCoreSyncHandler,
    AzureAiFoundrySyncHandler,
    BaseFederationSyncHandler,
)
from .federation_crud_service import FEDERATION_CONCURRENT_CHANGE_MSG, FederationCrudService
from .federation_job_service import (
    _ACTIVE_STATUSES,
    _LEGACY_JOB_LIVE_WINDOW,
    FEDERATION_SYNC_LEASE,
    FederationJobService,
    _live_active_filter,
    federation_sync_lease_repository,
)
from .vector_sync_helpers import sync_pending_vectors

logger = logging.getLogger(__name__)

ACL_INHERITANCE_BATCH_SIZE = 500
_STALE_PROTECTED_SKIP_REASONS = frozenset({"agent_fetch_failed", "detail_fetch_failed", "tag_fetch_failed"})
# MCP capability listings that enrichment can leave out when one of them fails to list.
_MCP_CAPTURED_LISTING_KEYS = ("resources", "resourceTemplates", "prompts")

# Written to a job's error (and used to repair its federation) when a running job is interrupted by a
# registry shutdown.
_INTERRUPTED_REASON = "Interrupted by registry shutdown; run the sync again"
_REAP_LEASE_EXPIRED = "Executor lost: lease expired"
_REAP_LEGACY = "Executor lost: job predates job leasing"
_REAP_STUCK = "Executor lost: federation left mid-sync with no live job"

# A federation whose sync status is still in flight this long after its last write, with no live job,
# is a repair candidate. The most recent terminal job must also be this old: a long sync can leave
# the parent untouched for hours, then release its lease just before writing its final parent status.
_STUCK_FEDERATION_AGE = FEDERATION_SYNC_LEASE.duration
_STUCK_FEDERATION_BATCH_SIZE = 100


def _enum_value(value):
    return value.value if hasattr(value, "value") else value


def _acl_key_part(value: Any) -> str:
    return str(_enum_value(value))


def _protected_runtime_arns(discovered: dict[str, list[Any]]) -> set[str]:
    """Return transiently failed runtime ARNs that must not be treated as stale."""
    return {
        str(runtime_arn)
        for skipped in discovered.get("skipped_runtimes", [])
        if skipped.get("reason") in _STALE_PROTECTED_SKIP_REASONS and (runtime_arn := skipped.get("runtimeArn"))
    }


def _normalize_runtime_access(
    config: AgentConfig | dict[str, Any] | None,
) -> AgentCoreRuntimeAccessConfig | None:
    """Extract and parse a resource's config.runtimeAccess into a canonical model.

    ExtendedMCPServer.config is an untyped dict (inherited from the codegen'd MCPServer base),
    so its runtimeAccess arrives as a plain dict; A2AAgent.config is the typed AgentConfig, so
    its runtimeAccess is already an AgentCoreRuntimeAccessConfig instance. Parsing both
    representations into the same model type here means equality comparison covers every JWT
    field (audiences, discoveryUrl, allowedClients, allowedScopes, customClaims) instead of just
    mode, and is immune to default-key drift between differently-aged stored dicts.
    """
    if not config:
        return None

    if isinstance(config, dict):
        raw_runtime_access = config.get("runtimeAccess")
    else:
        raw_runtime_access = getattr(config, "runtimeAccess", None)

    if raw_runtime_access is None:
        return None

    if isinstance(raw_runtime_access, AgentCoreRuntimeAccessConfig):
        return raw_runtime_access

    return AgentCoreRuntimeAccessConfig(**raw_runtime_access)


def _runtime_access_changed(
    existing_config: AgentConfig | dict[str, Any] | None,
    new_config: AgentConfig | dict[str, Any] | None,
) -> bool:
    try:
        existing_runtime_access = _normalize_runtime_access(existing_config)
        new_runtime_access = _normalize_runtime_access(new_config)
    except (TypeError, ValidationError):
        logger.warning(
            "Failed to parse stored runtimeAccess for change detection; treating as changed",
            exc_info=True,
        )
        return True
    return existing_runtime_access != new_runtime_access


class _ConflictOutcome(Enum):
    """Result of a unique-key conflict check in _build_sync_plan."""

    NO_CONFLICT = auto()
    SKIP_SILENT = auto()
    SKIP_WITH_ERROR = auto()


class _UpdateOutcome(Enum):
    UPDATED = auto()
    CONFLICT_SKIPPED = auto()
    DELETED_SKIPPED = auto()


@dataclass
class VectorSyncOutcome:
    """Per-ARN vector sync results, split by whether the ARN was part of this sync's changes."""

    failed_changed_mcp_runtime_arns: set[str] = field(default_factory=set)
    failed_changed_a2a_runtime_arns: set[str] = field(default_factory=set)
    failed_repair_only_runtime_arns: set[str] = field(default_factory=set)
    error_messages: list[str] = field(default_factory=list)


@dataclass
class FederationSyncMutationResult:
    """Capture Mongo apply results that drive post-commit vector repair."""

    summary: FederationApplySummary
    changed_mcp_runtime_arns: set[str] = field(default_factory=set)
    changed_a2a_runtime_arns: set[str] = field(default_factory=set)
    deleted_mcp_runtime_arns: set[str] = field(default_factory=set)
    deleted_a2a_runtime_arns: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class _DeleteItem:
    kind: str
    document: Any
    runtime_arn: str | None


@dataclass(frozen=True, slots=True)
class _CreateItem:
    kind: str
    document: Any
    remote_id: str


@dataclass(frozen=True, slots=True)
class _UpdateItem:
    kind: str
    existing: Any
    discovered: Any
    remote_id: str


@dataclass(frozen=True, slots=True)
class _VectorItem:
    kind: str
    runtime_arn: str


@dataclass
class FederationSyncPlan:
    """Read-only diff plan shared by dry-run preview and real apply."""

    summary: FederationApplySummary
    federation_id: Any
    provider_type: Any
    discovered_mcp_count: int
    discovered_a2a_count: int
    # The six operational fields below (mcp, a2a) * (creates, updates, pre_existing_acl_targets)
    # are all collected into resources_for_acl_inheritance during _apply_sync_plan.
    # Creates and updates are considered for ACL inheritance after their write outcome is known.
    mcp_creates: list[tuple[Any, str]] = field(default_factory=list)
    mcp_updates: list[tuple[Any, Any, str]] = field(default_factory=list)
    mcp_deletes: list[tuple[Any, str | None]] = field(default_factory=list)
    mcp_pre_existing_acl_targets: list[Any] = field(default_factory=list)
    a2a_creates: list[tuple[Any, str]] = field(default_factory=list)
    a2a_updates: list[tuple[Any, Any, str]] = field(default_factory=list)
    a2a_deletes: list[tuple[Any, str | None]] = field(default_factory=list)
    a2a_pre_existing_acl_targets: list[Any] = field(default_factory=list)


@dataclass
class FederationSyncPreviewResult:
    provider_type: Any
    provider_config: dict[str, Any]
    summary: FederationApplySummary
    discovered_mcp_count: int
    discovered_a2a_count: int
    message: str | None = None


async def run_federation_sync_background(
    *,
    federation_sync_service: "FederationSyncService",
    federation: Federation,
    job: FederationSyncJob,
    author_id: PydanticObjectId,
    lease: Lease,
    embedding_maintenance_watcher: EmbeddingMaintenanceWatcher | None = None,
) -> None:
    """Run a federation sync after the triggering response has been sent.

    Federation sync bypasses the gated service methods (it drives the repos
    directly and commits Mongo before rebuilding vectors), so it is gated here at
    the top instead. A skip finalizes BOTH the federation and the job as FAILED
    via the same helpers the normal failure path uses, so neither is left stuck
    reporting a sync in progress; the existing retry cadence is unchanged.
    """
    if embedding_maintenance_watcher is not None and embedding_maintenance_watcher.is_active():
        error = "Skipped: embedding reindex in progress, will retry on next sync"
        await federation_sync_lease_repository.assert_owned(lease)
        await federation_sync_service.federation_crud_service.mark_sync_failed(
            federation,
            error,
            last_sync=federation_sync_service._build_failed_last_sync(job, error),
            job_id=job.id,
        )
        await federation_sync_service.federation_job_service.mark_failed(
            job,
            FederationJobPhase.FAILED,
            error,
            lease,
        )
        logger.info(
            "Federation sync skipped (embedding reindex in progress): federation_id=%s job_id=%s",
            federation.id,
            job.id,
        )
        return
    await federation_sync_service.run_sync(
        federation=federation,
        job=job,
        author_id=author_id,
        lease=lease,
    )


class FederationSyncShuttingDownError(RuntimeError):
    """The task tracker rejected a sync because registry shutdown has begun."""


class FederationSyncService:
    def __init__(
        self,
        federation_crud_service: FederationCrudService,
        federation_job_service: FederationJobService,
        mcp_server_repo,
        a2a_agent_repo,
        acl_service,
        user_service,
        azure_client_cache: AzureFoundryClientCache,
        embedding_maintenance_watcher: EmbeddingMaintenanceWatcher | None = None,
        lease_owner: str = "registry-unowned",
        background_task_tracker: BackgroundTaskTracker | None = None,
    ):
        self.federation_crud_service = federation_crud_service
        self.federation_job_service = federation_job_service
        self.mcp_server_repo = mcp_server_repo
        self.a2a_agent_repo = a2a_agent_repo
        self.acl_service = acl_service
        self.user_service = user_service
        self._embedding_maintenance_watcher = embedding_maintenance_watcher
        self._lease_owner = lease_owner
        self._background_task_tracker = background_task_tracker

        self.sync_handlers: dict[FederationProviderType, BaseFederationSyncHandler] = {
            FederationProviderType.AWS_AGENTCORE: AwsAgentCoreSyncHandler(),
            FederationProviderType.AZURE_AI_FOUNDRY: AzureAiFoundrySyncHandler(azure_client_cache=azure_client_cache),
        }

    def get_sync_handler(self, provider_type: FederationProviderType) -> BaseFederationSyncHandler:
        handler = self.sync_handlers.get(provider_type)
        if handler is None:
            raise ValueError(f"Unsupported federation provider type: {provider_type}")
        return handler

    async def _discover_entities(
        self,
        federation: Federation,
        *,
        author_id: PydanticObjectId,
    ) -> dict[str, list[Any]]:
        # Provider dispatch happens here. The federation already owns the
        # provider type and normalized provider config, so the sync service only
        # needs to select the correct handler and delegate discovery.
        handler = self.get_sync_handler(federation.providerType)
        logger.info("Dispatching federation %s sync to provider handler %s", federation.id, handler.__class__.__name__)
        return await handler.discover_entities(federation, author_id=author_id)

    async def _resolve_author_id(self, user_id: str | None) -> PydanticObjectId:
        # Defense in depth: route-layer ACL has already validated the caller,
        # but every code path that writes federated entities must also confirm
        # the user exists. This prevents a fabricated/stale user_id (or any
        # internal caller that bypasses the route) from landing a phantom
        # author ObjectId on persisted resources.
        if not user_id:
            raise ValueError("federation sync requires a user_id")
        user = await self.user_service.get_user_by_user_id(user_id)
        if user is None or user.id is None:
            raise ValueError(f"federation sync user not found: {user_id}")
        return user.id

    @staticmethod
    def _resolve_job_started_at(job: FederationSyncJob) -> datetime:
        started_at = getattr(job, "startedAt", None)
        if started_at is not None:
            return started_at
        created_at = getattr(job, "createdAt", None)
        if created_at is not None:
            return created_at
        return datetime.now(UTC)

    @classmethod
    def _build_pending_last_sync(cls, job: FederationSyncJob) -> FederationLastSync:
        return FederationLastSync(
            jobId=job.id,
            jobType=job.jobType,
            status=FederationSyncStatus.PENDING,
            startedAt=cls._resolve_job_started_at(job),
            finishedAt=None,
        )

    @classmethod
    def _build_syncing_last_sync(cls, job: FederationSyncJob) -> FederationLastSync:
        return FederationLastSync(
            jobId=job.id,
            jobType=job.jobType,
            status=FederationSyncStatus.SYNCING,
            startedAt=cls._resolve_job_started_at(job),
            finishedAt=None,
        )

    @classmethod
    def _build_failed_last_sync(cls, job: FederationSyncJob, error_message: str) -> FederationLastSync:
        return FederationLastSync(
            jobId=job.id,
            jobType=job.jobType,
            status=FederationSyncStatus.FAILED,
            startedAt=cls._resolve_job_started_at(job),
            finishedAt=datetime.now(UTC),
            summary=FederationLastSyncSummary(
                errors=1,
                errorMessages=[error_message],
            ),
        )

    @staticmethod
    def _complete_last_sync(last_sync: FederationLastSync, *, failed: bool) -> None:
        """Finalize the denormalized sync snapshot after vector work finishes."""
        last_sync.status = FederationSyncStatus.FAILED if failed else FederationSyncStatus.SUCCESS
        last_sync.finishedAt = datetime.now(UTC)

    async def run_sync(
        self,
        federation: Federation,
        job: FederationSyncJob,
        author_id: PydanticObjectId,
        lease: Lease,
    ) -> FederationSyncJob:
        """
        Sync execution follows a fixed flow:
            1. discover remote resources
            2. bookkeeping (phase markers, discovery summary, sync plan) — atomic transaction
            3. apply per-resource writes — outside the transaction, failures isolated
            4. rebuild vector indexes — best-effort, per-resource
            5. finalize federation/job stats, lastSync, and status

        The Mongo transaction only covers bookkeeping (step 2) so that a single
        resource's write failure in step 3 does not roll back the entire batch.
        Each resource write is individually atomic (single-document).  Per-resource
        failures are captured in ``FederationApplySummary`` counters and the loop
        continues.  Vector sync (step 4) already isolates failures via
        ``VectorSyncOutcome``.  Finalization counts updates skipped due to conflicts
        toward ``importedTotal``, so a run can succeed even if every update was skipped.
        """
        # Guard before any Mongo/vector write: a federation sync mid-reindex would re-embed with the
        # old model / leave orphan vectors the sweep won't clean up. Direct callers (update/manual
        # sync) get a 503; run_federation_sync_background already skips earlier, so this is a backstop.
        raise_if_reindex_active(self._embedding_maintenance_watcher)
        try:
            discovered = await self._discover_entities(federation, author_id=author_id)

            async with MongoDB.get_client().start_session() as mongo_session:
                async with await mongo_session.start_transaction():
                    sync_plan = await self._commit_bookkeeping_transaction(
                        federation=federation,
                        job=job,
                        discovered=discovered,
                        lease=lease,
                        session=mongo_session,
                    )

            mutation_result = await self._apply_sync_plan(sync_plan)

            await self.federation_job_service.update_apply_summary(job, mutation_result.summary, lease)
            await self.federation_job_service.mark_syncing(job, FederationJobPhase.SYNCING_VECTORS, lease)

            try:
                vector_sync_outcome = await self._sync_vector_index_after_commit(
                    federation=federation,
                    job=job,
                    mutation_result=mutation_result,
                )
            except Exception as exc:
                logger.exception(
                    "Federation vector sync failed after Mongo commit: federation_id=%s job_id=%s",
                    federation.id,
                    job.id,
                )
                vector_sync_outcome = VectorSyncOutcome(
                    failed_changed_mcp_runtime_arns=set(mutation_result.changed_mcp_runtime_arns),
                    failed_changed_a2a_runtime_arns=set(mutation_result.changed_a2a_runtime_arns),
                    error_messages=[f"vector sync failed after Mongo commit:{federation.id}:{exc}"],
                )
            await self._finalize_sync_status(federation, job, mutation_result, vector_sync_outcome, lease)
            return job

        except LeaseLostError:
            raise
        except Exception as exc:
            logger.exception("Failed to run federation sync")
            # Finalize best-effort; if any of these raise, the original exception still propagates and
            # execute_leased_federation_job fence-finalizes the still-leased job.
            try:
                await federation_sync_lease_repository.assert_owned(lease)
                await self.federation_crud_service.mark_sync_failed(
                    federation,
                    str(exc),
                    last_sync=self._build_failed_last_sync(job, str(exc)),
                    job_id=job.id,
                )
                await self.federation_job_service.mark_failed(job, FederationJobPhase.FAILED, str(exc), lease)
            except Exception:
                logger.exception("Failed to finalize failed federation sync; executor will fence-finalize")
            raise

    async def _finalize_sync_status(
        self,
        federation: Federation,
        job: FederationSyncJob,
        mutation_result: FederationSyncMutationResult,
        vector_sync_outcome: VectorSyncOutcome,
        lease: Lease,
    ) -> None:
        """
        Determine the final federation/job status after both the Mongo commit
        and vector sync have completed (or attempted).

        This is the only place that writes a terminal status for a committed
        apply, so the job remains active throughout the vector-sync tail.
        """
        apply_summary = mutation_result.summary
        apply_summary.vectorSyncFailedMcpServers = len(vector_sync_outcome.failed_changed_mcp_runtime_arns)
        apply_summary.vectorSyncFailedAgents = len(vector_sync_outcome.failed_changed_a2a_runtime_arns)
        apply_summary.errorMessages.extend(vector_sync_outcome.error_messages)
        apply_summary.errors += len(vector_sync_outcome.error_messages)

        stats = await self._build_federation_stats(
            federation.id,
            job.discoverySummary,
            apply_summary,
            session=None,
        )
        message = self._summarize_sync_errors(apply_summary.errorMessages) if apply_summary.errorMessages else None
        total_discovered = job.discoverySummary.discoveredMcpServers + job.discoverySummary.discoveredAgents
        sync_failed = total_discovered > 0 and stats.importedTotal == 0

        last_sync = self._build_last_sync(job, apply_summary)
        self._complete_last_sync(last_sync, failed=sync_failed)

        # The terminal job write releases the lease, so it must be the last write: the heartbeat
        # keeps running until this coroutine returns, and a renewal against a released lease raises
        # LeaseLostError and cancels whatever write is still in flight. Prove ownership first so a
        # stale executor does not touch the parent; the parent guards (lastSync.jobId plus an
        # in-flight syncStatus) keep a write that races a reaper repair from overwriting it.
        await federation_sync_lease_repository.assert_owned(lease)
        if sync_failed:
            await self.federation_crud_service.mark_sync_failed(
                federation,
                message or "Federation sync failed",
                last_sync=last_sync,
                stats=stats,
                job_id=job.id,
            )
            await self.federation_job_service.mark_failed(
                job,
                FederationJobPhase.FAILED,
                message or "Federation sync failed",
                lease,
            )
            return

        await self.federation_crud_service.mark_sync_success(
            federation, last_sync, stats, job_id=job.id, message=message
        )
        await self.federation_job_service.mark_success(job, lease, message=message)

    async def preview_manual_sync(
        self,
        *,
        federation: Federation,
        reason: str | None,
        triggered_by: str | None,
    ) -> FederationSyncPreviewResult:
        """Run provider discovery and local diff without mutating persisted state."""
        del reason
        author_id = await self._resolve_author_id(triggered_by)
        discovered = await self._discover_entities(federation, author_id=author_id)
        sync_plan = await self._build_sync_plan(
            federation=federation,
            discovered_mcp=discovered.get("mcp_servers", []),
            discovered_a2a=discovered.get("a2a_agents", []),
            protected_runtime_arns=_protected_runtime_arns(discovered),
            session=None,
        )
        message = None
        if sync_plan.summary.errorMessages:
            message = self._summarize_sync_errors(sync_plan.summary.errorMessages)
        return FederationSyncPreviewResult(
            provider_type=federation.providerType,
            provider_config=dict(federation.providerConfig or {}),
            summary=sync_plan.summary,
            discovered_mcp_count=sync_plan.discovered_mcp_count,
            discovered_a2a_count=sync_plan.discovered_a2a_count,
            message=message,
        )

    async def update_federation_with_optional_resync(
        self,
        *,
        federation: Federation,
        display_name: str,
        description: str | None,
        tags: list[str],
        provider_config: dict[str, Any],
        updated_by: str | None,
        sync_after_update: bool,
    ) -> tuple[Federation, FederationSyncJob | None]:
        """Update federation metadata and optionally run a config-driven resync.

        A plain update remains a single federation write. When provider config
        changes and the caller requests a resync, we first commit the updated
        federation definition plus a pending resync job, then execute the sync
        as a separate phase.
        """

        normalized_provider_config = self.federation_crud_service.validate_provider_config(
            federation.providerType,
            provider_config,
        )
        need_resync = bool(sync_after_update and dict(federation.providerConfig or {}) != normalized_provider_config)

        if not need_resync:
            updated = await self.federation_crud_service.update_federation(
                federation=federation,
                display_name=display_name,
                description=description,
                tags=tags,
                provider_config=provider_config,
                updated_by=updated_by,
            )
            return updated, None

        # Config resync writes vectors — block it (503) during a reindex before creating the job,
        # so no resync job is left stuck. (A metadata-only update above is not gated.)
        raise_if_reindex_active(self._embedding_maintenance_watcher)

        # Resolve the author up front so an unknown user fails before we create a
        # job; otherwise a phantom resync job would be left behind.
        author_id = await self._resolve_author_id(updated_by)
        active_job = await self.federation_job_service.get_active_job(federation.id)
        if active_job:
            raise ValueError("Federation already has an active sync job")

        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                federation, job, lease = await self.update_federation_and_create_resync_job(
                    federation=federation,
                    display_name=display_name,
                    description=description,
                    tags=tags,
                    normalized_provider_config=normalized_provider_config,
                    updated_by=updated_by,
                    session=mongo_session,
                )
        await self.execute_leased_federation_job(
            lease=lease,
            job=job,
            coro=self.run_sync(federation=federation, job=job, author_id=author_id, lease=lease),
            interrupted_reason=_INTERRUPTED_REASON,
        )
        return federation, job

    async def _commit_bookkeeping_transaction(
        self,
        *,
        federation: Federation,
        job: FederationSyncJob,
        discovered: dict[str, list[Any]],
        lease: Lease,
        session: AsyncClientSession,
    ) -> FederationSyncPlan:
        """Run bookkeeping updates and build the sync plan inside a Mongo transaction.

        The transaction ensures that the Federation and FederationSyncJob documents
        stay mutually consistent (phase markers, discovery summary).  The actual
        per-resource writes happen *outside* this transaction so that individual
        failures can be isolated without rolling back the entire batch.
        """
        discovered_mcp = discovered.get("mcp_servers", [])
        discovered_a2a = discovered.get("a2a_agents", [])

        await self.federation_job_service.mark_syncing(job, FederationJobPhase.DISCOVERING, lease, session=session)
        await self.federation_crud_service.mark_syncing(
            federation,
            job_id=job.id,
            last_sync=self._build_syncing_last_sync(job),
            session=session,
        )
        await self.federation_job_service.update_discovery_summary(
            job,
            discovered_mcp_servers=len(discovered_mcp),
            discovered_agents=len(discovered_a2a),
            lease=lease,
            session=session,
        )
        await self.federation_job_service.mark_syncing(job, FederationJobPhase.APPLYING, lease, session=session)
        sync_plan = await self._build_sync_plan(
            federation=federation,
            discovered_mcp=discovered_mcp,
            discovered_a2a=discovered_a2a,
            protected_runtime_arns=_protected_runtime_arns(discovered),
            session=session,
        )
        return sync_plan

    async def update_federation_and_create_resync_job(
        self,
        *,
        federation: Federation,
        display_name: str,
        description: str | None,
        tags: list[str],
        normalized_provider_config: dict[str, Any],
        updated_by: str | None,
        session: AsyncClientSession,
    ) -> tuple[Federation, FederationSyncJob, Lease]:
        """Persist the new federation definition and its pending resync job (born leased) together."""
        federation = await self.federation_crud_service.update_federation(
            federation=federation,
            display_name=display_name,
            description=description,
            tags=tags,
            provider_config=normalized_provider_config,
            updated_by=updated_by,
            session=session,
        )
        job, lease = await self.federation_job_service.create_job(
            federation_id=federation.id,
            job_type=FederationJobType.CONFIG_RESYNC,
            trigger_type=FederationTriggerType.API,
            triggered_by=updated_by,
            request_snapshot={
                "providerType": _enum_value(federation.providerType),
                "providerConfig": federation.providerConfig,
            },
            lease_owner=self._lease_owner,
            session=session,
        )
        await self.federation_crud_service.mark_sync_pending(
            federation,
            last_sync=self._build_pending_last_sync(job),
            session=session,
        )
        return federation, job, lease

    async def create_sync_job_and_mark_pending(
        self,
        *,
        federation: Federation,
        job_type: FederationJobType,
        trigger_type: FederationTriggerType,
        triggered_by: str | None,
        request_snapshot: dict[str, Any],
        session: AsyncClientSession,
    ) -> tuple[FederationSyncJob, Lease]:
        """Create the sync job (born leased) and move the federation into pending in one transaction."""
        job, lease = await self.federation_job_service.create_job(
            federation_id=federation.id,
            job_type=job_type,
            trigger_type=trigger_type,
            triggered_by=triggered_by,
            request_snapshot=request_snapshot,
            lease_owner=self._lease_owner,
            session=session,
        )
        await self.federation_crud_service.mark_sync_pending(
            federation,
            last_sync=self._build_pending_last_sync(job),
            session=session,
        )
        return job, lease

    async def create_manual_sync_job(
        self,
        *,
        federation: Federation,
        reason: str | None,
        triggered_by: str | None,
    ) -> tuple[FederationSyncJob, Lease, PydanticObjectId]:
        """Create a pending manual-sync job (born leased) without running the sync inline."""
        author_id = await self._resolve_author_id(triggered_by)
        active_job = await self.federation_job_service.get_active_job(federation.id)
        if active_job:
            raise ValueError("Federation already has an active sync job")

        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                job, lease = await self.create_sync_job_and_mark_pending(
                    federation=federation,
                    job_type=FederationJobType.FULL_SYNC,
                    trigger_type=FederationTriggerType.MANUAL,
                    triggered_by=triggered_by,
                    request_snapshot={
                        "providerType": _enum_value(federation.providerType),
                        "providerConfig": federation.providerConfig,
                        "reason": reason,
                    },
                    session=mongo_session,
                )
        return job, lease, author_id

    async def start_manual_sync(
        self,
        *,
        federation: Federation,
        reason: str | None,
        triggered_by: str | None,
    ) -> FederationSyncJob:
        """Run a manual sync inline for compatibility with non-HTTP callers."""
        # Block (503) before creating the job so a reindex leaves no stuck sync job behind.
        raise_if_reindex_active(self._embedding_maintenance_watcher)
        job, lease, author_id = await self.create_manual_sync_job(
            federation=federation,
            reason=reason,
            triggered_by=triggered_by,
        )
        await self.execute_leased_federation_job(
            lease=lease,
            job=job,
            coro=self.run_sync(federation=federation, job=job, author_id=author_id, lease=lease),
            interrupted_reason=_INTERRUPTED_REASON,
        )
        return job

    async def start_manual_sync_background(
        self,
        *,
        federation: Federation,
        reason: str | None,
        triggered_by: str | None,
    ) -> FederationSyncJob:
        """Create a leased manual-sync job and spawn it through the shared background task tracker.

        The job is already inserted (leased) before the spawn, so if the spawn fails we fail the job
        here (fenced + released) and repair its federation. A tracker refusal because shutdown has
        begun is re-raised as ``FederationSyncShuttingDownError`` for the route to map to 503; any
        other spawn error propagates unchanged.
        """
        if self._background_task_tracker is None:
            raise RuntimeError("background_task_tracker is required for POST /sync")
        job, lease, author_id = await self.create_manual_sync_job(
            federation=federation,
            reason=reason,
            triggered_by=triggered_by,
        )

        async def _job() -> None:
            await self.execute_leased_federation_job(
                lease=lease,
                job=job,
                coro=run_federation_sync_background(
                    federation_sync_service=self,
                    federation=federation,
                    job=job,
                    author_id=author_id,
                    lease=lease,
                    embedding_maintenance_watcher=self._embedding_maintenance_watcher,
                ),
                interrupted_reason=_INTERRUPTED_REASON,
            )

        try:
            self._background_task_tracker.spawn(_job(), name=f"federation-sync-{job.id}")
        except Exception as exc:
            shutting_down = isinstance(exc, TrackerShutdownError)
            reason = _INTERRUPTED_REASON if shutting_down else str(exc)
            matched = await federation_sync_lease_repository.transition(
                lease,
                {
                    "status": FederationJobStatus.FAILED.value,
                    "phase": FederationJobPhase.FAILED.value,
                    "error": reason,
                    "finishedAt": datetime.now(UTC),
                },
                release=True,
            )
            if matched:
                await self._finalize_abandoned_job(federation.id, job, reason=reason)
            if shutting_down:
                raise FederationSyncShuttingDownError(str(exc)) from exc
            raise
        return job

    async def start_delete(
        self,
        *,
        federation: Federation,
        triggered_by: str | None,
    ) -> FederationSyncJob:
        """Register the delete job and then execute the delete apply phase."""
        # Block (503) before marking-deleting/creating the job so a reindex leaves no wedged state.
        raise_if_reindex_active(self._embedding_maintenance_watcher)
        active_job = await self.federation_job_service.get_active_job(federation.id)
        if active_job:
            raise ValueError("Federation already has an active job")

        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                job, lease = await self.federation_job_service.create_job(
                    federation_id=federation.id,
                    job_type=FederationJobType.DELETE_SYNC,
                    trigger_type=FederationTriggerType.MANUAL,
                    triggered_by=triggered_by,
                    request_snapshot={
                        "providerType": _enum_value(federation.providerType),
                        "providerConfig": federation.providerConfig,
                    },
                    lease_owner=self._lease_owner,
                    session=mongo_session,
                )
                await self.federation_crud_service.mark_deleting(federation, job_id=job.id, session=mongo_session)
        await self.execute_leased_federation_job(
            lease=lease,
            job=job,
            coro=self.run_delete(federation=federation, job=job, lease=lease),
            interrupted_reason=_INTERRUPTED_REASON,
        )
        return job

    async def execute_leased_federation_job[T](
        self,
        *,
        lease: Lease,
        job: FederationSyncJob,
        coro: Awaitable[T],
        interrupted_reason: str,
    ) -> T:
        """Run a federation job coroutine under the lease heartbeat, finalizing it on shutdown or escape.

        * ``LeaseLostError`` (heartbeat self-fenced out): log and re-raise; the new owner finalizes.
        * Cancellation (graceful-shutdown): ``on_cancelled`` writes the job FAILED + releases while the
          execution still runs; once the execution has stopped, if that write matched, repair the
          federation (after the execution stopped so the sync can't overwrite the repair). Re-raise.
        * Any other escaped exception (e.g. mark_sync_failed raising before mark_failed): the same
          fenced FAILED transition, then repair the federation if it matched, then re-raise the
          original. The fence makes this a no-op when the sync already finalized the job.
        """
        cancel_write_matched = False

        async def on_cancelled() -> None:
            nonlocal cancel_write_matched
            cancel_write_matched = await federation_sync_lease_repository.transition(
                lease,
                {
                    "status": FederationJobStatus.FAILED.value,
                    "phase": FederationJobPhase.FAILED.value,
                    "error": interrupted_reason,
                    "finishedAt": datetime.now(UTC),
                },
                release=True,
            )

        try:
            return await run_with_lease(federation_sync_lease_repository, lease, coro, on_cancelled=on_cancelled)
        except LeaseLostError:
            logger.warning("federation job %s lost its lease; another owner will finalize", lease.doc_id)
            raise
        except asyncio.CancelledError:
            if cancel_write_matched:
                try:
                    await self._finalize_abandoned_job(job.federationId, job, reason=interrupted_reason)
                except Exception:
                    logger.exception("federation job %s shutdown finalization failed", lease.doc_id)
            raise
        except Exception as exc:
            try:
                matched = await federation_sync_lease_repository.transition(
                    lease,
                    {
                        "status": FederationJobStatus.FAILED.value,
                        "phase": FederationJobPhase.FAILED.value,
                        "error": str(exc),
                        "finishedAt": datetime.now(UTC),
                    },
                    release=True,
                )
                if matched:
                    await self._finalize_abandoned_job(job.federationId, job, reason=str(exc))
            except Exception:
                logger.exception("federation job %s failure finalization failed", lease.doc_id)
            raise

    async def _finalize_abandoned_job(
        self,
        federation_id: PydanticObjectId,
        job_doc: FederationSyncJob | None,
        *,
        reason: str,
        scanned_delete_job_id: PydanticObjectId | None = None,
        scanned_updated_at: datetime | None = None,
        from_stuck_scan: bool = False,
    ) -> bool:
        """Repair the parent federation of a job that is already FAILED (or gone).

        The job itself is finalized by the caller (reaper, shutdown, or the stuck pass) — this only
        unwedges the federation, idempotently, guarded so a newer job's state is never clobbered.
        Returns whether the federation was changed.
        """
        federation = await Federation.get(federation_id)
        if federation is None:
            # The DELETE transaction committed (children/ACLs gone) but the job was abandoned after;
            # the federation is already hard-deleted. AS-1916 sweeps any leftover vectors.
            logger.warning(
                "abandoned job: federation %s already deleted; vectors may remain (job=%s)",
                federation_id,
                getattr(job_doc, "id", None),
            )
            return False

        if _enum_value(federation.status) == FederationStatus.DELETING.value:
            owner_id = federation.deletingJobId
            if from_stuck_scan and owner_id != scanned_delete_job_id:
                return False
            if job_doc is not None and _enum_value(job_doc.jobType) != FederationJobType.DELETE_SYNC.value:
                return False
            if job_doc is not None and owner_id is not None and owner_id != job_doc.id:
                return False
            # Legacy deletions have no owner marker. The guarded write also prevents an old
            # finalizer from restoring a newer deletion that installed a different owner ID.
            return await self.federation_crud_service.mark_delete_failed(federation, reason, expected_job_id=owner_id)

        if _enum_value(federation.syncStatus) not in {
            FederationSyncStatus.PENDING.value,
            FederationSyncStatus.SYNCING.value,
        }:
            # The executor wrote the parent's terminal status before it stopped (the parent write
            # precedes the terminal job write); nothing is wedged.
            return False

        if job_doc is not None:
            return await self.federation_crud_service.mark_sync_failed(
                federation,
                reason,
                last_sync=self._build_failed_last_sync(job_doc, reason),
                job_id=job_doc.id,
            )
        # The scan may race another pod repairing this parent and admitting a new job.
        return await self.federation_crud_service.mark_sync_failed(
            federation, reason, expected_updated_at=scanned_updated_at
        )

    async def _repair_abandoned_parent(
        self,
        federation_id: PydanticObjectId,
        job_doc: FederationSyncJob | None,
        **kwargs: Any,
    ) -> bool:
        """Reaper wrapper around ``_finalize_abandoned_job`` that logs a failure instead of raising.

        One parent whose repair raises must not end the tick: the remaining jobs and federations still
        need their repair, and a federation that raises on every tick would otherwise block every
        federation after it in the stuck scan.
        """
        try:
            return await self._finalize_abandoned_job(federation_id, job_doc, **kwargs)
        except Exception:
            logger.exception(
                "federation reaper: failed to repair federation %s (job=%s)",
                federation_id,
                getattr(job_doc, "id", None),
            )
            return False

    async def reap_expired_federation_jobs(self) -> int:
        """Finalize abandoned federation jobs and unwedge federations left behind.

        Returns the number of jobs failed (passes 1 and 2) plus federations repaired (pass 3).

        Pass 1 — expired leases: ``reap_one`` each leased job whose ``leaseExpiresAt`` passed → FAILED,
        then repair its federation.
        Pass 2 — legacy jobs with no lease fields (pre-leasing), older than the legacy window → FAILED,
        then repair.
        Pass 3 — stuck federations: passes 1/2 repair the federation only once; if that repair was
        lost, nothing selects the job again and the federation can never sync. Find federations still
        PENDING/SYNCING (or DELETING) with no live job, older than one lease duration, and repair each
        with its most recent job (or none). The guards keep this idempotent.
        """
        reaped = 0

        while True:
            job = await federation_sync_lease_repository.reap_one(
                extra_filter={},
                set_fields={
                    "status": FederationJobStatus.FAILED.value,
                    "phase": FederationJobPhase.FAILED.value,
                    "error": _REAP_LEASE_EXPIRED,
                    "finishedAt": datetime.now(UTC),
                },
            )
            if job is None:
                break
            await self._repair_abandoned_parent(job.federationId, job, reason=_REAP_LEASE_EXPIRED)
            reaped += 1

        collection = FederationSyncJob.get_pymongo_collection()
        while True:
            now = datetime.now(UTC)
            document = await collection.find_one_and_update(
                {
                    "status": {"$in": _ACTIVE_STATUSES},
                    "leaseToken": {"$exists": False},
                    "updatedAt": {"$lte": now - _LEGACY_JOB_LIVE_WINDOW},
                },
                {
                    "$set": {
                        "status": FederationJobStatus.FAILED.value,
                        "phase": FederationJobPhase.FAILED.value,
                        "error": _REAP_LEGACY,
                        "finishedAt": now,
                        "updatedAt": now,
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            if document is None:
                break
            job = FederationSyncJob.model_validate(document)
            await self._repair_abandoned_parent(job.federationId, job, reason=_REAP_LEGACY)
            reaped += 1

        now = datetime.now(UTC)
        stuck_cutoff = now - _STUCK_FEDERATION_AGE
        federation_collection = Federation.get_pymongo_collection()
        job_collection = FederationSyncJob.get_pymongo_collection()
        last_id: PydanticObjectId | None = None
        while True:
            query: dict[str, Any] = {
                "$or": [
                    {"syncStatus": {"$in": [FederationSyncStatus.PENDING.value, FederationSyncStatus.SYNCING.value]}},
                    {"status": FederationStatus.DELETING.value},
                ],
                "updatedAt": {"$lte": stuck_cutoff},
            }
            if last_id is not None:
                query["_id"] = {"$gt": last_id}
            batch = (
                await federation_collection.find(query, projection={"_id": 1, "deletingJobId": 1, "updatedAt": 1})
                .sort([("_id", 1)])
                .to_list(length=_STUCK_FEDERATION_BATCH_SIZE)
            )
            if not batch:
                break
            last_id = batch[-1]["_id"]
            federation_ids = [doc["_id"] for doc in batch]
            live_ids = set(
                await job_collection.distinct(
                    "federationId", {"federationId": {"$in": federation_ids}, **_live_active_filter(now)}
                )
            )
            orphan_ids = [federation_id for federation_id in federation_ids if federation_id not in live_ids]
            if orphan_ids:
                recent_cursor = await job_collection.aggregate(
                    [
                        {"$match": {"federationId": {"$in": orphan_ids}}},
                        {"$sort": {"federationId": 1, "createdAt": -1}},
                        {"$group": {"_id": "$federationId", "job": {"$first": "$$ROOT"}}},
                    ]
                )
                recent_documents = await recent_cursor.to_list(length=None)
            else:
                recent_documents = []
            recent_by_federation = {
                doc["_id"]: FederationSyncJob.model_validate(doc["job"]) for doc in recent_documents
            }
            for fed_doc in batch:
                federation_id = fed_doc["_id"]
                if federation_id in live_ids:
                    continue
                recent_job = recent_by_federation.get(federation_id)
                # A terminal job may have just released its lease; allow its parent write to finish.
                if recent_job is not None and recent_job.updatedAt > stuck_cutoff:
                    continue
                # Count only parents actually changed, so a federation the guards never let this
                # pass repair is not reported as finalized on every tick.
                if await self._repair_abandoned_parent(
                    federation_id,
                    recent_job,
                    reason=_REAP_STUCK,
                    scanned_delete_job_id=fed_doc.get("deletingJobId"),
                    scanned_updated_at=fed_doc["updatedAt"],
                    from_stuck_scan=True,
                ):
                    reaped += 1
            if len(batch) < _STUCK_FEDERATION_BATCH_SIZE:
                break

        return reaped

    async def _build_sync_plan(
        self,
        *,
        federation: Federation,
        discovered_mcp: list[Any],
        discovered_a2a: list[Any],
        protected_runtime_arns: set[str] | None = None,
        session: AsyncClientSession | None = None,
    ) -> FederationSyncPlan:
        """Compare discovered resources against Mongo state without mutating it."""
        apply_summary = FederationApplySummary()
        sync_plan = FederationSyncPlan(
            summary=apply_summary,
            federation_id=federation.id,
            provider_type=federation.providerType,
            discovered_mcp_count=len(discovered_mcp),
            discovered_a2a_count=len(discovered_a2a),
        )

        existing_mcp, existing_mcp_by_remote = await self._load_existing_by_remote(
            ExtendedMCPServer, federation.id, session
        )
        existing_a2a, existing_a2a_by_remote = await self._load_existing_by_remote(A2AAgent, federation.id, session)

        existing_mcp_by_normalized_name = await self._prefetch_unique_key_owners(
            ExtendedMCPServer,
            "normalizedServerName",
            sorted({item.normalizedServerName for item in discovered_mcp if item.normalizedServerName}),
            session,
        )
        existing_a2a_by_path = await self._prefetch_unique_key_owners(
            A2AAgent,
            "path",
            sorted({item.path for item in discovered_a2a if getattr(item, "path", None)}),
            session,
        )

        discovered_mcp_ids = self._classify_mcp_items(
            federation,
            discovered_mcp,
            existing_mcp_by_remote,
            existing_mcp_by_normalized_name,
            apply_summary,
            sync_plan,
        )
        discovered_mcp_ids.update(protected_runtime_arns or set())
        self._collect_stale_items(
            existing_mcp, discovered_mcp_ids, apply_summary, sync_plan.mcp_deletes, "deletedMcpServers"
        )

        discovered_a2a_ids = self._classify_a2a_items(
            federation, discovered_a2a, existing_a2a_by_remote, existing_a2a_by_path, apply_summary, sync_plan
        )
        discovered_a2a_ids.update(protected_runtime_arns or set())
        self._collect_stale_items(
            existing_a2a, discovered_a2a_ids, apply_summary, sync_plan.a2a_deletes, "deletedAgents"
        )

        return sync_plan

    async def _load_existing_by_remote(
        self,
        model_cls: type,
        federation_id: Any,
        session: AsyncClientSession | None,
    ) -> tuple[list[Any], dict[str, Any]]:
        """Load all documents owned by this federation, indexed by runtime ARN.

        Returns (full_list, by_remote_dict). The full list is needed later to detect
        stale items; the dict enables O(1) lookup when matching discovered items.
        """
        docs = await model_cls.find({"federationRefId": federation_id}, session=session).to_list()
        by_remote = {
            self._extract_runtime_arn(item.federationMetadata): item
            for item in docs
            if self._extract_runtime_arn(item.federationMetadata)
        }
        return docs, by_remote

    @staticmethod
    async def _prefetch_unique_key_owners(
        model_cls: type,
        key_field: str,
        values: list[str],
        session: AsyncClientSession | None,
    ) -> dict[str, Any]:
        """Batch-query persisted documents by a globally-unique key (serverName or path).

        The returned dict is a read-only snapshot of Mongo state — nothing writes into it
        during the classification loop. Same-batch collision detection uses separate
        planned_* dicts instead.
        """
        if not values:
            return {}
        return {
            getattr(doc, key_field): doc
            for doc in await model_cls.find({key_field: {"$in": values}}, session=session).to_list()
        }

    @staticmethod
    def _check_persisted_conflict(
        conflict_doc: Any | None,
        federation_id: Any,
        existing_self_id: Any | None = None,
    ) -> _ConflictOutcome:
        """Check a persisted document that owns the target unique key.

        Args:
            conflict_doc: The persisted document that holds the target key, or None.
            federation_id: The current federation's id.
            existing_self_id: When checking a rename, the id of the item being renamed —
                              a conflict with itself is not a real conflict.
        """
        if conflict_doc is None:
            return _ConflictOutcome.NO_CONFLICT
        conflict_id = getattr(conflict_doc, "id", None)
        if existing_self_id is not None and conflict_id is not None and conflict_id == existing_self_id:
            return _ConflictOutcome.NO_CONFLICT
        if conflict_doc.federationRefId is None:
            return _ConflictOutcome.SKIP_WITH_ERROR
        if conflict_doc.federationRefId != federation_id:
            return _ConflictOutcome.SKIP_SILENT
        return _ConflictOutcome.NO_CONFLICT

    @staticmethod
    def _check_batch_conflict(key_value: str, planned_keys: dict[str, Any]) -> bool:
        """Return True if another item in this same sync batch already claimed the key."""
        return key_value in planned_keys

    def _skip_on_provider_mismatch(
        self,
        summary: FederationApplySummary,
        expected_provider: FederationProviderType,
        metadata: FederationMetadata | None,
        resource_label: str,
    ) -> bool:
        """Record and skip metadata whose discriminator disagrees with its federation."""
        actual_provider = metadata.providerType if metadata is not None else None
        if actual_provider == expected_provider:
            return False

        self._record_apply_error(
            summary,
            f"{resource_label}: federationMetadata.providerType '{_enum_value(actual_provider) or '<missing>'}' "
            f"does not match federation provider '{_enum_value(expected_provider)}'",
        )
        return True

    def _classify_mcp_items(
        self,
        federation: Federation,
        discovered_mcp: list[Any],
        existing_by_remote: dict[str, Any],
        existing_by_normalized_name: dict[str, Any],
        summary: FederationApplySummary,
        plan: FederationSyncPlan,
    ) -> set[str]:
        """Classify each discovered MCP server as create, update, unchanged, or skip.

        For new items (no existing doc matched by runtime ARN), checks normalizedServerName
        against persisted owners and the current batch. For existing items whose
        normalizedServerName changed (rename), applies the same conflict checks before allowing
        the update.

        Returns the set of discovered runtime ARNs (used to detect stale items afterward).
        """
        discovered_ids: set[str] = set()
        planned_normalized_names: dict[str, Any] = {}

        for item in discovered_mcp:
            remote_id = self._extract_runtime_arn(item.federationMetadata)
            if not remote_id:
                self._record_apply_error(
                    summary,
                    f"MCP server {getattr(item, 'serverName', '<unknown>')}: "
                    "missing a stable remote identifier and cannot be synced",
                )
                continue

            discovered_ids.add(remote_id)
            if self._skip_on_provider_mismatch(
                summary,
                federation.providerType,
                item.federationMetadata,
                f"MCP server {getattr(item, 'serverName', remote_id)}",
            ):
                summary.skippedMcpServers += 1
                continue

            existing = existing_by_remote.get(remote_id)

            if existing is None:
                if self._skip_on_conflict(
                    summary,
                    federation.id,
                    item.normalizedServerName,
                    "MCP server",
                    existing_by_normalized_name.get(item.normalizedServerName),
                    planned_normalized_names,
                    key_label="normalizedServerName",
                    discovered_remote_id=remote_id,
                ):
                    summary.skippedMcpServers += 1
                    continue

            error_message = self._extract_resource_error(item)
            if error_message:
                self._record_apply_error(
                    summary, f"MCP server {getattr(item, 'serverName', remote_id)}: {error_message}"
                )
                continue

            if existing is None:
                summary.createdMcpServers += 1
                plan.mcp_creates.append((item, remote_id))
                planned_normalized_names[item.normalizedServerName] = item
            else:
                if existing.normalizedServerName != item.normalizedServerName:
                    if self._skip_on_conflict(
                        summary,
                        federation.id,
                        item.normalizedServerName,
                        "MCP server",
                        existing_by_normalized_name.get(item.normalizedServerName),
                        planned_normalized_names,
                        existing_self_id=getattr(existing, "id", None),
                        key_label="normalizedServerName",
                        discovered_remote_id=remote_id,
                    ):
                        summary.skippedMcpServers += 1
                        continue
                    planned_normalized_names[item.normalizedServerName] = existing

                if self._is_resource_unchanged(existing, item):
                    summary.unchangedMcpServers += 1
                    plan.mcp_pre_existing_acl_targets.append(existing.id)
                else:
                    summary.updatedMcpServers += 1
                    plan.mcp_updates.append((existing, item, remote_id))

        return discovered_ids

    def _classify_a2a_items(
        self,
        federation: Federation,
        discovered_a2a: list[Any],
        existing_by_remote: dict[str, Any],
        existing_by_path: dict[str, A2AAgent],
        summary: FederationApplySummary,
        plan: FederationSyncPlan,
    ) -> set[str]:
        """Classify each discovered A2A agent as create, update, unchanged, or skip.

        For new items, checks path against persisted owners and the current batch.
        The A2A create branch has a separate sibling batch-collision check because
        both colliding items may be new discoveries with no persisted conflict.
        For existing items whose path changed (rename), delegates to _skip_on_conflict
        with existing_self_id to avoid self-conflict false positives.

        Returns the set of discovered runtime ARNs (used to detect stale items afterward).
        """
        discovered_ids: set[str] = set()
        planned_by_remote: dict[str, A2AAgent] = {}
        planned_paths: dict[str, Any] = {}

        for item in discovered_a2a:
            remote_id = self._extract_runtime_arn(item.federationMetadata)
            if not remote_id:
                agent_name = getattr(getattr(item, "card", None), "name", None) or "<unknown>"
                self._record_apply_error(
                    summary, f"A2A agent {agent_name}: missing a stable remote identifier and cannot be synced"
                )
                continue

            discovered_ids.add(remote_id)
            agent_name = getattr(getattr(item, "card", None), "name", None) or remote_id
            if self._skip_on_provider_mismatch(
                summary,
                federation.providerType,
                item.federationMetadata,
                f"A2A agent {agent_name}",
            ):
                summary.skippedAgents += 1
                continue

            existing = existing_by_remote.get(remote_id) or planned_by_remote.get(remote_id)
            item_path = getattr(item, "path", None)
            path_conflict = existing_by_path.get(item.path) if item_path else None

            if existing is None and path_conflict is not None:
                if self._skip_on_conflict(
                    summary,
                    federation.id,
                    item.path,
                    f"A2A agent {agent_name}",
                    path_conflict,
                    planned_paths,
                    key_label="path",
                    discovered_remote_id=remote_id,
                ):
                    summary.skippedAgents += 1
                    continue

            if existing is None and self._check_batch_conflict(item.path, planned_paths):
                self._record_apply_error(
                    summary,
                    f"A2A agent {agent_name}: path '{item.path}' collides with another resource "
                    "discovered in this same sync",
                )
                summary.skippedAgents += 1
                continue

            error_message = self._extract_resource_error(item)
            if error_message:
                self._record_apply_error(summary, f"A2A agent {agent_name}: {error_message}")
                continue

            if existing is None:
                summary.createdAgents += 1
                plan.a2a_creates.append((item, remote_id))
                planned_by_remote[remote_id] = item
                if item_path:
                    planned_paths[item.path] = item
            else:
                if existing.path != item.path:
                    if self._skip_on_conflict(
                        summary,
                        federation.id,
                        item.path,
                        f"A2A agent {agent_name}",
                        path_conflict,
                        planned_paths,
                        existing_self_id=getattr(existing, "id", None),
                        key_label="path",
                        discovered_remote_id=remote_id,
                    ):
                        summary.skippedAgents += 1
                        continue

                if self._is_resource_unchanged(existing, item):
                    summary.unchangedAgents += 1
                    plan.a2a_pre_existing_acl_targets.append(existing.id)
                else:
                    summary.updatedAgents += 1
                    plan.a2a_updates.append((existing, item, remote_id))
                    if item_path:
                        planned_paths[item.path] = existing

        return discovered_ids

    def _skip_on_conflict(
        self,
        summary: FederationApplySummary,
        federation_id: Any,
        key_value: str,
        resource_label: str,
        persisted_conflict: Any | None,
        planned_keys: dict[str, Any],
        *,
        existing_self_id: Any | None = None,
        key_label: str = "serverName",
        discovered_remote_id: str | None = None,
    ) -> bool:
        """Run the full persisted + batch conflict check chain for a unique key.

        Checks in order:
        1. Persisted conflict — orphaned (federationRefId is None) records an error;
           cross-federation (different real owner) is a silent skip.
        2. Batch conflict — another item in this same sync already claimed the key.

        Returns True if the item should be skipped (caller must increment the skip
        counter and continue). Records the appropriate error or log before returning.
        """
        outcome = self._check_persisted_conflict(persisted_conflict, federation_id, existing_self_id)
        if outcome == _ConflictOutcome.SKIP_WITH_ERROR:
            self._record_apply_error(
                summary,
                f"{resource_label}: {key_label} '{key_value}' already exists and is not owned by any federation",
            )
            return True
        if outcome == _ConflictOutcome.SKIP_SILENT:
            logger.warning(
                "Skipping %s due to %s conflict: %s=%s owner_federation=%s conflicting_id=%s runtime_arn=%s",
                resource_label,
                key_label,
                key_label,
                key_value,
                getattr(persisted_conflict, "federationRefId", None),
                getattr(persisted_conflict, "id", None),
                discovered_remote_id,
            )
            return True
        if self._check_batch_conflict(key_value, planned_keys):
            self._record_apply_error(
                summary,
                f"{resource_label}: {key_label} '{key_value}' collides with another resource "
                "discovered in this same sync",
            )
            return True
        return False

    def _is_resource_unchanged(self, existing: Any, item: Any) -> bool:
        """Return True if neither federation metadata nor runtime access config changed."""
        runtime_access_changed = _runtime_access_changed(
            getattr(existing, "config", None),
            getattr(item, "config", None),
        )
        return (
            not self._runtime_metadata_changed(existing.federationMetadata, item.federationMetadata)
            and not runtime_access_changed
        )

    def _collect_stale_items(
        self,
        existing_docs: list[Any],
        discovered_ids: set[str],
        summary: FederationApplySummary,
        delete_list: list[tuple[Any, str | None]],
        counter_attr: str,
    ) -> None:
        """Find resources this federation owns that were not re-discovered, marking them for deletion."""
        for doc in existing_docs:
            arn = self._extract_runtime_arn(doc.federationMetadata)
            if arn and arn not in discovered_ids:
                setattr(summary, counter_attr, getattr(summary, counter_attr) + 1)
                delete_list.append((doc, arn))

    async def _apply_sync_plan(
        self,
        sync_plan: FederationSyncPlan,
    ) -> FederationSyncMutationResult:
        """Apply a previously computed sync plan with per-resource failure isolation.

        Each resource write runs outside any multi-document transaction so that a
        single failure does not roll back the entire batch.  Failures are recorded
        in the plan's ``FederationApplySummary`` and the loop continues.
        """
        summary = sync_plan.summary
        mutation_result = FederationSyncMutationResult(summary=summary)

        # Query Federation ACL entries once for batch inheritance.
        # Degrade gracefully if the query fails — resources are still written.
        federation_acl_entries, acl_query_success = await self._get_federation_acl_entries(
            sync_plan.federation_id,
        )

        if not acl_query_success:
            logger.error(
                "Failed to query Federation ACL entries for federation %s — "
                "resources will be written without ACL inheritance",
                sync_plan.federation_id,
            )
            self._record_apply_error(
                summary,
                f"ACL query failed for federation {sync_plan.federation_id}: resources written without ACL inheritance",
            )
            federation_acl_entries = []

        # Track all resources that need ACL inheritance
        resources_for_acl_inheritance: list[tuple[str, Any]] = []
        resources_for_acl_inheritance.extend(
            (ResourceType.MCPSERVER, resource_id) for resource_id in sync_plan.mcp_pre_existing_acl_targets
        )
        resources_for_acl_inheritance.extend(
            (ResourceType.REMOTE_AGENT, resource_id) for resource_id in sync_plan.a2a_pre_existing_acl_targets
        )

        # Fully await each phase before starting the next. Deletes must free
        # unique-indexed names/paths before replacement documents are inserted.
        await self._apply_delete_phase(sync_plan, mutation_result)
        await self._apply_create_phase(sync_plan, mutation_result, resources_for_acl_inheritance)
        await self._apply_update_phase(sync_plan, mutation_result, resources_for_acl_inheritance)

        # --- ACL inheritance ---
        # Degrade gracefully if ACL inheritance fails — resources are already
        # persisted and ACL can be re-applied on the next sync (INSERT-only idempotent).
        if federation_acl_entries and resources_for_acl_inheritance:
            try:
                await self._batch_inherit_federation_acl(
                    federation_acl_entries=federation_acl_entries,
                    resources=resources_for_acl_inheritance,
                )
            except Exception as exc:
                logger.exception(
                    "ACL inheritance failed, continuing without ACL: federation_id=%s",
                    sync_plan.federation_id,
                )
                self._record_apply_error(
                    summary,
                    f"ACL inheritance failed for {len(resources_for_acl_inheritance)} resources: {exc}",
                )
        elif not federation_acl_entries and resources_for_acl_inheritance:
            logger.info(
                "No ACL entries found on Federation %s, skipping ACL inheritance for %d resources",
                sync_plan.federation_id,
                len(resources_for_acl_inheritance),
            )

        return mutation_result

    async def _apply_delete_phase(
        self,
        sync_plan: FederationSyncPlan,
        mutation_result: FederationSyncMutationResult,
    ) -> None:
        items = [
            *(_DeleteItem("mcp", document, runtime_arn) for document, runtime_arn in sync_plan.mcp_deletes),
            *(_DeleteItem("a2a", document, runtime_arn) for document, runtime_arn in sync_plan.a2a_deletes),
        ]

        async def _delete_one(item: _DeleteItem) -> None:
            await item.document.delete()

        outcomes = await run_bounded(
            items,
            _delete_one,
            limit=settings.federation_mongo_apply_max_concurrency,
        )
        for outcome in outcomes:
            item = outcome.item
            if outcome.ok:
                if item.runtime_arn:
                    changed = (
                        mutation_result.changed_mcp_runtime_arns
                        if item.kind == "mcp"
                        else mutation_result.changed_a2a_runtime_arns
                    )
                    deleted = (
                        mutation_result.deleted_mcp_runtime_arns
                        if item.kind == "mcp"
                        else mutation_result.deleted_a2a_runtime_arns
                    )
                    changed.add(item.runtime_arn)
                    deleted.add(item.runtime_arn)
                continue

            label = "MCP server" if item.kind == "mcp" else "A2A agent"
            logger.error(
                "Failed to delete %s: federation_id=%s runtime_arn=%s error=%s",
                label,
                sync_plan.federation_id,
                item.runtime_arn,
                outcome.error,
                exc_info=outcome.exc_info,
            )
            self._record_apply_error(
                mutation_result.summary,
                f"{label} delete failed (runtime_arn={item.runtime_arn}): {outcome.error}",
            )

    async def _apply_create_phase(
        self,
        sync_plan: FederationSyncPlan,
        mutation_result: FederationSyncMutationResult,
        resources_for_acl_inheritance: list[tuple[str, Any]],
    ) -> None:
        items = [
            *(_CreateItem("mcp", document, remote_id) for document, remote_id in sync_plan.mcp_creates),
            *(_CreateItem("a2a", document, remote_id) for document, remote_id in sync_plan.a2a_creates),
        ]

        async def _create_one(item: _CreateItem) -> None:
            item.document.federationRefId = sync_plan.federation_id
            # Mark pending in the same insert; the post-commit vector step clears it on success, and
            # an item whose vector rebuild fails keeps the marker for the reconciler to heal.
            item.document.vectorSyncPendingAt = datetime.now(UTC)
            item.document.vectorSyncAttempts = 0
            await item.document.insert()

        outcomes = await run_bounded(
            items,
            _create_one,
            limit=settings.federation_mongo_apply_max_concurrency,
        )
        for outcome in outcomes:
            item = outcome.item
            if outcome.ok:
                changed = (
                    mutation_result.changed_mcp_runtime_arns
                    if item.kind == "mcp"
                    else mutation_result.changed_a2a_runtime_arns
                )
                resource_type = ResourceType.MCPSERVER if item.kind == "mcp" else ResourceType.REMOTE_AGENT
                changed.add(item.remote_id)
                resources_for_acl_inheritance.append((resource_type, item.document.id))
                continue

            self._record_write_failure(
                summary=mutation_result.summary,
                kind=item.kind,
                operation="create",
                remote_id=item.remote_id,
                federation_id=sync_plan.federation_id,
                error=outcome.error,
            )

    async def _apply_update_phase(
        self,
        sync_plan: FederationSyncPlan,
        mutation_result: FederationSyncMutationResult,
        resources_for_acl_inheritance: list[tuple[str, Any]],
    ) -> None:
        items = [
            *(
                _UpdateItem("mcp", existing, discovered, remote_id)
                for existing, discovered, remote_id in sync_plan.mcp_updates
            ),
            *(
                _UpdateItem("a2a", existing, discovered, remote_id)
                for existing, discovered, remote_id in sync_plan.a2a_updates
            ),
        ]

        outcomes = await run_bounded(
            items,
            self._update_one,
            limit=settings.federation_mongo_apply_max_concurrency,
        )
        summary = mutation_result.summary
        for outcome in outcomes:
            item = outcome.item
            if not outcome.ok:
                self._record_write_failure(
                    summary=summary,
                    kind=item.kind,
                    operation="update",
                    remote_id=item.remote_id,
                    federation_id=sync_plan.federation_id,
                    error=outcome.error,
                )
                continue

            if outcome.result is _UpdateOutcome.UPDATED:
                changed = (
                    mutation_result.changed_mcp_runtime_arns
                    if item.kind == "mcp"
                    else mutation_result.changed_a2a_runtime_arns
                )
                changed.add(item.remote_id)
            else:
                if item.kind == "mcp":
                    summary.updatedMcpServers -= 1
                    summary.conflictSkippedMcpServers += 1
                else:
                    summary.updatedAgents -= 1
                    summary.conflictSkippedAgents += 1
                logger.info(
                    "Skipped concurrent federation update: federation_id=%s runtime_arn=%s outcome=%s",
                    sync_plan.federation_id,
                    item.remote_id,
                    outcome.result.name,
                )
            if outcome.result is not _UpdateOutcome.DELETED_SKIPPED:
                resource_type = ResourceType.MCPSERVER if item.kind == "mcp" else ResourceType.REMOTE_AGENT
                resources_for_acl_inheritance.append((resource_type, item.existing.id))

    async def _update_one(self, item: _UpdateItem) -> _UpdateOutcome:
        async def try_update(target: ExtendedMCPServer | A2AAgent) -> bool:
            snapshot = target.updatedAt
            if isinstance(target, A2AAgent):
                self._copy_a2a_update_fields(target, item.discovered)
            else:
                self._copy_mcp_update_fields(target, item.discovered)
            target.vectorSyncPendingAt = datetime.now(UTC)
            target.vectorSyncAttempts = 0
            return await guarded_set(target, expected={"updatedAt": snapshot}, force_fields=SYNC_MARKER_FIELDS)

        if await try_update(item.existing):
            return _UpdateOutcome.UPDATED

        model = type(item.existing)
        resource_id = item.existing.id
        fresh = await model.get(resource_id)
        if fresh is None:
            return _UpdateOutcome.DELETED_SKIPPED
        if await try_update(fresh):
            return _UpdateOutcome.UPDATED

        # A deletion after the re-read also misses the guard. Only surviving resources inherit ACLs.
        remaining = await model.get_pymongo_collection().find_one({"_id": resource_id}, {"_id": 1})
        return _UpdateOutcome.DELETED_SKIPPED if remaining is None else _UpdateOutcome.CONFLICT_SKIPPED

    @staticmethod
    def _runtime_ready(metadata: FederationMetadata | None) -> bool | None:
        if isinstance(metadata, AgentCoreFederationMetadata):
            return metadata.runtimeStatus == "READY"
        if isinstance(metadata, AzureFoundryFederationMetadata):
            return (metadata.status or "active").lower() == "active"
        return None

    @classmethod
    def _resolved_enabled(
        cls, previous: bool, old_metadata: FederationMetadata | None, new_metadata: FederationMetadata | None
    ) -> bool:
        if cls._runtime_ready(old_metadata) is True and cls._runtime_ready(new_metadata) is False:
            return False
        return previous

    @classmethod
    def _copy_mcp_update_fields(cls, existing: ExtendedMCPServer, discovered: ExtendedMCPServer) -> None:
        existing.serverName = discovered.serverName
        existing.normalizedServerName = normalize_server_name(discovered.serverName)
        existing.path = discovered.path
        existing.tags = list(discovered.tags or [])
        previous = existing.config or {}
        config = dict(discovered.config or {})
        if (enabled := previous.get("enabled")) is not None:
            config["enabled"] = cls._resolved_enabled(
                enabled, existing.federationMetadata, discovered.federationMetadata
            )
        # Enrichment leaves out a listing that failed this time; keep the stored one rather than wiping it.
        for key in _MCP_CAPTURED_LISTING_KEYS:
            if key not in config and key in previous:
                config[key] = previous[key]
        if "resources" not in (discovered.config or {}) and RESOURCE_CAPTURE_KEY in previous:
            config[RESOURCE_CAPTURE_KEY] = previous[RESOURCE_CAPTURE_KEY]
        if "resources" in config and not resource_capture_revision(config):
            config["resources"] = []
            config.pop(RESOURCE_CAPTURE_KEY, None)
        existing.config = config
        existing.numTools = discovered.numTools
        existing.federationMetadata = discovered.federationMetadata

    @classmethod
    def _copy_a2a_update_fields(cls, existing: A2AAgent, discovered: A2AAgent) -> None:
        existing.path = discovered.path
        existing.card = discovered.card
        existing.tags = list(discovered.tags or [])
        existing.wellKnown = discovered.wellKnown
        config = existing.config
        if discovered.config and config:
            config.type = discovered.config.type
            config.runtimeAccess = discovered.config.runtimeAccess
            if "enabled" in config.model_fields_set:
                config.enabled = cls._resolved_enabled(
                    config.enabled, existing.federationMetadata, discovered.federationMetadata
                )
            else:
                # Beanie puts the model default False in the baseline even when BSON lacks the field.
                # Restore its absence so the diff writes the discovered value, including False.
                # This edits Beanie's live baseline, which guarded_set diffs against; pinned by
                # test_pin_saved_state_is_live_baseline in registry-pkgs/tests/unit/database/test_guarded_write.py.
                if (baseline := existing.get_saved_state()) is not None:
                    baseline["config"].pop("enabled", None)
                config.enabled = discovered.config.enabled
        elif discovered.config:
            existing.config = discovered.config
        existing.federationMetadata = discovered.federationMetadata

    def _record_write_failure(
        self,
        *,
        summary: FederationApplySummary,
        kind: str,
        operation: str,
        remote_id: str,
        federation_id: Any,
        error: Exception | None,
    ) -> None:
        label = "MCP server" if kind == "mcp" else "A2A agent"
        logger.error(
            "Failed to %s %s: federation_id=%s remote_id=%s error=%s",
            operation,
            label,
            federation_id,
            remote_id,
            error,
            exc_info=(type(error), error, error.__traceback__) if error is not None else None,
        )
        self._record_apply_error(summary, f"{label} {operation} failed (remote_id={remote_id}): {error}")
        if kind == "mcp":
            summary.mongoApplyFailedMcpServers += 1
        else:
            summary.mongoApplyFailedAgents += 1

    async def _get_federation_acl_entries(
        self,
        federation_id: Any,
    ) -> tuple[list[RegistryAclEntry], bool]:
        """
        Get all ACL entries for a Federation (query once, use multiple times).

        Only called from ``_apply_sync_plan``, which runs with no active Mongo
        transaction — this never participates in one.

        Returns:
            Tuple of (entries, query_success):
                - entries: List of RegistryAclEntry for the Federation, excluding PUBLIC entries
                - query_success: True if query succeeded, False if query failed
        """
        try:
            entries = await RegistryAclEntry.find(
                {
                    "resourceType": RegistryResourceType.FEDERATION,
                    "resourceId": federation_id,
                    "principalType": {"$ne": PrincipalType.PUBLIC.value},
                    "principalId": {"$ne": None},
                },
            ).to_list()

            logger.debug("Found %d ACL entries for federation %s", len(entries), federation_id)
            return entries, True
        except Exception as e:
            logger.exception(
                "Failed to query Federation ACL entries: federation_id=%s error=%s",
                federation_id,
                str(e),
            )
            return [], False

    async def _batch_inherit_federation_acl(
        self,
        federation_acl_entries: list[RegistryAclEntry],
        resources: list[tuple[str, Any]],
    ) -> None:
        """
        Batch inherit Federation ACL to multiple resources using INSERT-only logic.

        This method is optimized for performance:
        1. Query Federation ACL once (passed as parameter)
        2. Batch query existing ACL entries for all resources (with resourceType filter)
        3. Compute INSERT operations with principalId validation
        4. Batch insert new ACL entries in chunks (500 per batch)

        INSERT-only semantics:
        - For each user in Federation ACL, check if they have ACL on the resource
        - If NOT exists → INSERT new ACL entry with same permission
        - If EXISTS → DO NOTHING (keep existing permission, never UPDATE)
        - Users not in Federation ACL are not affected

        Only called from ``_apply_sync_plan``, which runs with no active Mongo
        transaction — this never participates in one.

        Args:
            federation_acl_entries: Pre-fetched Federation ACL entries (excluding PUBLIC)
            resources: List of (resource_type, resource_id) tuples
        """
        if not federation_acl_entries or not resources:
            return

        # Initialize statistics
        stats = {
            "federation_acl_count": len(federation_acl_entries),
            "resource_count": len(resources),
            "existing_acl_count": 0,
            "new_acl_count": 0,
            "skipped_count": 0,
            "invalid_principal_count": 0,
            "inserted_count": 0,
        }

        try:
            # Step 1: Batch query existing ACL entries for all resources using $in over resourceId
            # Build lookup set for post-query filtering on resourceType
            resource_lookup: set[tuple[str, str]] = {
                (_acl_key_part(resource_type), str(resource_id)) for resource_type, resource_id in resources
            }
            resource_types_in_scope = sorted({_acl_key_part(resource_type) for resource_type, _ in resources})
            all_acl_entries = await RegistryAclEntry.find(
                {
                    "resourceType": {"$in": resource_types_in_scope},
                    "resourceId": {"$in": [resource_id for _, resource_id in resources]},
                },
            ).to_list()
            # The MongoDB query above pre-filters by resourceType and resourceId using separate
            # $in clauses, but those are evaluated independently — it can return an entry whose
            # resourceType is in scope but whose resourceId belongs to a *different* resource type
            # (e.g., a remoteAgent entry whose resourceId happens to equal an mcpServer id).
            # The Python filter below checks the exact (resourceType, resourceId) pair against
            # resource_lookup to eliminate those false positives.  ObjectId collisions across
            # resource types are negligible in practice, so this is purely a correctness guard.
            existing_acl_entries = [
                entry
                for entry in all_acl_entries
                if (_acl_key_part(entry.resourceType), str(entry.resourceId)) in resource_lookup
            ]

            stats["existing_acl_count"] = len(existing_acl_entries)

            # Build index: (resource_type, resource_id, principal_type, principal_id) -> exists
            existing_acl_index: set[tuple[str, str, str, str]] = {
                (
                    _acl_key_part(entry.resourceType),
                    str(entry.resourceId),
                    _acl_key_part(entry.principalType),
                    str(entry.principalId),
                )
                for entry in existing_acl_entries
            }

            # Pre-fetch target-scoped roles so inherited ACL entries do not
            # keep federation roleIds on mcpServer/remoteAgent resources.
            target_resource_types = {_acl_key_part(resource_type) for resource_type, _ in resources}
            target_roles = await RegistryAccessRole.find(
                {"resourceType": {"$in": sorted(target_resource_types)}},
            ).to_list()
            role_id_lookup: dict[tuple[str, int], PydanticObjectId] = {
                (_acl_key_part(role.resourceType), role.permBits): role.id for role in target_roles
            }

            # Step 2: Compute new ACL entries to INSERT
            now = datetime.now(UTC)
            new_acl_entries: list[RegistryAclEntry] = []

            for resource_type, resource_id in resources:
                for fed_entry in federation_acl_entries:
                    # Validate principalId
                    if not fed_entry.principalId:
                        stats["invalid_principal_count"] += 1
                        logger.warning(
                            "Skipping ACL entry with null principalId: type=%s resource=%s/%s",
                            fed_entry.principalType,
                            resource_type,
                            resource_id,
                        )
                        continue

                    # Check if this principal already has ACL on this resource
                    acl_key = (
                        _acl_key_part(resource_type),
                        str(resource_id),
                        _acl_key_part(fed_entry.principalType),
                        str(fed_entry.principalId),
                    )

                    if acl_key in existing_acl_index:
                        # INSERT-only: skip if ACL already exists
                        stats["skipped_count"] += 1
                        continue

                    # Create new ACL entry to INSERT
                    new_entry = RegistryAclEntry(
                        principalType=fed_entry.principalType,
                        principalId=fed_entry.principalId,
                        resourceType=RegistryResourceType(resource_type),
                        resourceId=resource_id,
                        roleId=role_id_lookup.get((_acl_key_part(resource_type), fed_entry.permBits)),
                        permBits=fed_entry.permBits,
                        grantedAt=now,
                        createdAt=now,
                        updatedAt=now,
                    )
                    new_acl_entries.append(new_entry)

            stats["new_acl_count"] = len(new_acl_entries)

            # Step 3: Batch insert new ACL entries in chunks
            if new_acl_entries:
                for i in range(0, len(new_acl_entries), ACL_INHERITANCE_BATCH_SIZE):
                    batch = new_acl_entries[i : i + ACL_INHERITANCE_BATCH_SIZE]
                    await RegistryAclEntry.insert_many(batch, ordered=False)
                    stats["inserted_count"] += len(batch)

                logger.info(
                    "ACL inheritance completed: federation_acl=%d resources=%d existing_acl=%d "
                    "new_acl=%d skipped=%d invalid_principal=%d inserted=%d",
                    stats["federation_acl_count"],
                    stats["resource_count"],
                    stats["existing_acl_count"],
                    stats["new_acl_count"],
                    stats["skipped_count"],
                    stats["invalid_principal_count"],
                    stats["inserted_count"],
                )
            else:
                logger.debug(
                    "No new ACL entries to inherit: federation_acl=%d resources=%d existing_acl=%d skipped=%d",
                    stats["federation_acl_count"],
                    stats["resource_count"],
                    stats["existing_acl_count"],
                    stats["skipped_count"],
                )

        except Exception as e:
            logger.exception(
                "Failed to batch inherit Federation ACL: resources_count=%d error=%s stats=%s",
                len(resources),
                str(e),
                stats,
            )
            raise RuntimeError(f"ACL inheritance failed for {len(resources)} synced resources: {e}") from e

    async def _sync_vector_index_after_commit(
        self,
        *,
        federation: Federation,
        job: FederationSyncJob,
        mutation_result: FederationSyncMutationResult,
    ) -> VectorSyncOutcome:
        """Refresh only the changed runtime docs in Weaviate after Mongo commit.

        This runs outside the transaction on purpose: vector storage is a
        secondary index, not the source of truth. Replaying this step is safe
        because vector docs are deleted and rebuilt from persisted Mongo state
        after commit.
        """
        outcome = VectorSyncOutcome()
        current_mcp_runtime_arns = {
            runtime_arn for runtime_arn in await self._current_mcp_runtime_arns(federation.id) if runtime_arn
        }
        current_a2a_runtime_arns = {
            runtime_arn for runtime_arn in await self._current_a2a_runtime_arns(federation.id) if runtime_arn
        }
        missing_mcp_runtime_arns = {
            runtime_arn
            for runtime_arn in current_mcp_runtime_arns
            if not self.mcp_server_repo.has_runtime_identity(str(federation.id), runtime_arn)
        }
        missing_a2a_runtime_arns = {
            runtime_arn
            for runtime_arn in current_a2a_runtime_arns
            if not self.a2a_agent_repo.has_runtime_identity(str(federation.id), runtime_arn)
        }
        mcp_runtime_arns_to_rebuild = mutation_result.changed_mcp_runtime_arns | missing_mcp_runtime_arns
        a2a_runtime_arns_to_rebuild = mutation_result.changed_a2a_runtime_arns | missing_a2a_runtime_arns

        logger.info(
            "Federation vector sync plan: federation_id=%s job_id=%s "
            "mcp_checked=%d mcp_changed=%d mcp_missing=%d mcp_rebuild=%d collection=%s "
            "a2a_checked=%d a2a_changed=%d a2a_missing=%d a2a_rebuild=%d collection=%s",
            federation.id,
            job.id,
            len(current_mcp_runtime_arns),
            len(mutation_result.changed_mcp_runtime_arns),
            len(missing_mcp_runtime_arns),
            len(mcp_runtime_arns_to_rebuild),
            getattr(self.mcp_server_repo, "collection", "MCP_Servers"),
            len(current_a2a_runtime_arns),
            len(mutation_result.changed_a2a_runtime_arns),
            len(missing_a2a_runtime_arns),
            len(a2a_runtime_arns_to_rebuild),
            getattr(self.a2a_agent_repo, "collection", "A2a_agents"),
        )

        def _record_failure(item: _VectorItem, error: Exception) -> None:
            logger.error(
                "%s runtime vector rebuild failed: federation_id=%s job_id=%s runtime_arn=%s error=%s",
                item.kind.upper(),
                federation.id,
                job.id,
                item.runtime_arn,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )
            outcome.error_messages.append(
                f"{item.kind} runtime rebuild failed:{federation.id}:{item.runtime_arn}:{error}"
            )
            changed_arns = (
                mutation_result.changed_mcp_runtime_arns
                if item.kind == "mcp"
                else mutation_result.changed_a2a_runtime_arns
            )
            deleted_arns = (
                mutation_result.deleted_mcp_runtime_arns
                if item.kind == "mcp"
                else mutation_result.deleted_a2a_runtime_arns
            )
            if item.runtime_arn in changed_arns and item.runtime_arn not in deleted_arns:
                failed_changed = (
                    outcome.failed_changed_mcp_runtime_arns
                    if item.kind == "mcp"
                    else outcome.failed_changed_a2a_runtime_arns
                )
                failed_changed.add(item.runtime_arn)
                return
            outcome.failed_repair_only_runtime_arns.add(item.runtime_arn)

        vector_items: list[_VectorItem] = []
        collection_plans = (
            ("mcp", self.mcp_server_repo, sorted(mcp_runtime_arns_to_rebuild)),
            ("a2a", self.a2a_agent_repo, sorted(a2a_runtime_arns_to_rebuild)),
        )
        for kind, repository, runtime_arns in collection_plans:
            if not runtime_arns:
                continue
            try:
                await repository.ensure_collection()
            except Exception as exc:
                for runtime_arn in runtime_arns:
                    _record_failure(_VectorItem(kind, runtime_arn), exc)
                continue
            vector_items.extend(_VectorItem(kind, runtime_arn) for runtime_arn in runtime_arns)

        async def _sync_one(item: _VectorItem) -> None:
            if item.kind == "mcp":
                await self._sync_mcp_vectors_for_runtime(federation.id, item.runtime_arn)
                return
            await self._sync_a2a_vectors_for_runtime(federation.id, item.runtime_arn)

        fan_out_results = await run_bounded(
            vector_items,
            _sync_one,
            limit=settings.federation_vector_sync_max_concurrency,
        )
        for fan_out_result in fan_out_results:
            if fan_out_result.ok:
                continue
            item = fan_out_result.item
            error = fan_out_result.error
            if error is None:
                logger.error("Vector fan-out returned a failed result without an exception: item=%s", item)
                continue
            _record_failure(item, error)

        if not outcome.error_messages:
            logger.info(
                "Federation vector sync completed: federation_id=%s job_id=%s "
                "mcp_rebuilt=%d collection=%s a2a_rebuilt=%d collection=%s",
                federation.id,
                job.id,
                len(mcp_runtime_arns_to_rebuild),
                getattr(self.mcp_server_repo, "collection", "MCP_Servers"),
                len(a2a_runtime_arns_to_rebuild),
                getattr(self.a2a_agent_repo, "collection", "A2a_agents"),
            )
        else:
            logger.warning(
                "Federation vector sync completed with errors: federation_id=%s job_id=%s error_count=%d first_error=%s",
                federation.id,
                job.id,
                len(outcome.error_messages),
                outcome.error_messages[0],
            )

        return outcome

    async def run_delete(
        self,
        federation: Federation,
        job: FederationSyncJob,
        lease: Lease,
    ) -> FederationSyncJob:
        # Guard before any write: a delete mid-reindex leaves orphan vectors the sweep won't clean up.
        raise_if_reindex_active(self._embedding_maintenance_watcher)
        await self.federation_job_service.mark_syncing(job, FederationJobPhase.APPLYING, lease)

        committed = False
        try:
            federation_id_str = str(federation.id)
            async with MongoDB.get_client().start_session() as mongo_session:
                async with await mongo_session.start_transaction():
                    mcp_arns, a2a_arns = await self._delete_transaction(
                        federation,
                        current_job_id=job.id,
                        session=mongo_session,
                    )
            committed = True

            # Post-commit: the federation (and children/ACLs) are gone. Vector cleanup failures are
            # recorded on the job, never on the federation — it must stay deleted, not be resurrected.
            try:
                vector_errors = await self._delete_vectors_for_federation(federation_id_str, mcp_arns, a2a_arns)
            except Exception as exc:
                logger.exception("Federation vector cleanup failed after delete commit: %s", federation.id)
                vector_errors = [f"vector cleanup failed after delete commit:{federation.id}:{exc}"]
            if vector_errors:
                job.applySummary.errorMessages.extend(vector_errors)

            await self.federation_job_service.mark_success(job, lease)
            return job
        except LeaseLostError:
            raise
        except Exception as exc:
            if not committed:
                # Pre-commit failure: nothing was deleted, so restore the federation (guarded, no
                # upsert) and fail the job.
                await federation_sync_lease_repository.assert_owned(lease)
                await self.federation_crud_service.mark_delete_failed(federation, str(exc), expected_job_id=job.id)
            await self.federation_job_service.mark_failed(job, FederationJobPhase.FAILED, str(exc), lease)
            raise

    async def _build_federation_stats(
        self,
        federation_id,
        discovery_summary: FederationDiscoverySummary,
        apply_summary: FederationApplySummary,
        session: AsyncClientSession | None = None,
    ) -> FederationStats:
        mcp_servers = await ExtendedMCPServer.find(
            {"federationRefId": federation_id},
            session=session,
        ).to_list()
        tool_count = sum(int(server.numTools or 0) for server in mcp_servers)

        mcp_server_count = discovery_summary.discoveredMcpServers
        agent_count = discovery_summary.discoveredAgents

        imported_total = (
            apply_summary.createdMcpServers
            + apply_summary.updatedMcpServers
            + apply_summary.unchangedMcpServers
            + apply_summary.conflictSkippedMcpServers
            - apply_summary.vectorSyncFailedMcpServers
            - apply_summary.mongoApplyFailedMcpServers
            + apply_summary.createdAgents
            + apply_summary.updatedAgents
            + apply_summary.unchangedAgents
            + apply_summary.conflictSkippedAgents
            - apply_summary.vectorSyncFailedAgents
            - apply_summary.mongoApplyFailedAgents
        )
        unimported_total = (mcp_server_count + agent_count) - imported_total

        return FederationStats(
            mcpServerCount=mcp_server_count,
            agentCount=agent_count,
            toolCount=tool_count,
            importedTotal=imported_total,
            unimportedTotal=unimported_total,
        )

    async def _sync_mcp_vectors_for_runtime(self, federation_id, runtime_arn: str) -> None:
        federation_id_str = str(federation_id)
        # Delete and rebuild one MCP runtime at a time. runtimeArn identifies the
        # concrete remote resource; federation_id prevents cross-federation deletes.
        current_server = await ExtendedMCPServer.find_one(
            {
                "federationRefId": federation_id,
                "federationMetadata.runtimeArn": runtime_arn,
            }
        )
        if current_server is None:
            await self.mcp_server_repo.delete_by_runtime_identity(federation_id_str, runtime_arn)
            return
        await sync_pending_vectors(
            ExtendedMCPServer,
            self.mcp_server_repo,
            current_server.id,
            owner=self._lease_owner,
            runtime_identity=(federation_id_str, runtime_arn),
        )

    async def _sync_a2a_vectors_for_runtime(self, federation_id, runtime_arn: str) -> None:
        federation_id_str = str(federation_id)
        current_agent = await A2AAgent.find_one(
            {
                "federationRefId": federation_id,
                "federationMetadata.runtimeArn": runtime_arn,
            }
        )
        if current_agent is None:
            await self.a2a_agent_repo.delete_by_runtime_identity(federation_id_str, runtime_arn)
            return
        await sync_pending_vectors(
            A2AAgent,
            self.a2a_agent_repo,
            current_agent.id,
            owner=self._lease_owner,
            runtime_identity=(federation_id_str, runtime_arn),
        )

    async def _current_mcp_runtime_arns(self, federation_id) -> list[str]:
        current_servers = await ExtendedMCPServer.find({"federationRefId": federation_id}).to_list()
        return [
            runtime_arn
            for runtime_arn in (self._extract_runtime_arn(server.federationMetadata) for server in current_servers)
            if runtime_arn
        ]

    async def _current_a2a_runtime_arns(self, federation_id) -> list[str]:
        current_agents = await A2AAgent.find({"federationRefId": federation_id}).to_list()
        return [
            runtime_arn
            for runtime_arn in (self._extract_runtime_arn(agent.federationMetadata) for agent in current_agents)
            if runtime_arn
        ]

    async def _delete_vectors_for_federation(
        self,
        federation_id_str: str,
        mcp_runtime_arns: list[str],
        a2a_runtime_arns: list[str],
    ) -> list[str]:
        """Remove Weaviate vector records for all MCP and A2A runtimes belonging to a deleted federation.

        Returns a list of error messages for any ARNs that could not be cleaned up.
        Failures are non-fatal — MongoDB is the source of truth and the resources are
        already gone; orphaned vector records are a cosmetic issue that can be repaired
        by a future rebuild.
        """
        errors: list[str] = []
        errors.extend(
            await self._delete_vectors_for_resource_kind(
                federation_id_str=federation_id_str,
                kind="mcp",
                repository=self.mcp_server_repo,
                runtime_arns=mcp_runtime_arns,
            )
        )
        errors.extend(
            await self._delete_vectors_for_resource_kind(
                federation_id_str=federation_id_str,
                kind="a2a",
                repository=self.a2a_agent_repo,
                runtime_arns=a2a_runtime_arns,
            )
        )
        return errors

    async def _delete_vectors_for_resource_kind(
        self,
        *,
        federation_id_str: str,
        kind: str,
        repository: Any,
        runtime_arns: list[str],
    ) -> list[str]:
        if not runtime_arns:
            return []

        await repository.ensure_collection()

        async def _delete_one(runtime_arn: str) -> None:
            await repository.delete_by_runtime_identity(federation_id_str, runtime_arn)

        outcomes = await run_bounded(
            runtime_arns,
            _delete_one,
            limit=settings.federation_vector_sync_max_concurrency,
        )
        errors: list[str] = []
        for outcome in outcomes:
            if outcome.ok:
                continue
            logger.error(
                "Failed to delete %s vector records for runtime %s: %s",
                kind.upper(),
                outcome.item,
                outcome.error,
                exc_info=outcome.exc_info,
            )
            errors.append(f"{kind} vector cleanup failed for {outcome.item}")
        return errors

    @staticmethod
    def _build_last_sync(job: FederationSyncJob, apply_summary: FederationApplySummary) -> FederationLastSync:
        return FederationLastSync(
            jobId=job.id,
            jobType=job.jobType,
            status=FederationSyncStatus.SUCCESS,
            startedAt=job.startedAt,
            summary=FederationLastSyncSummary(
                discoveredMcpServers=job.discoverySummary.discoveredMcpServers,
                discoveredAgents=job.discoverySummary.discoveredAgents,
                createdMcpServers=apply_summary.createdMcpServers,
                updatedMcpServers=apply_summary.updatedMcpServers,
                deletedMcpServers=apply_summary.deletedMcpServers,
                unchangedMcpServers=apply_summary.unchangedMcpServers,
                skippedMcpServers=apply_summary.skippedMcpServers,
                conflictSkippedMcpServers=apply_summary.conflictSkippedMcpServers,
                createdAgents=apply_summary.createdAgents,
                updatedAgents=apply_summary.updatedAgents,
                deletedAgents=apply_summary.deletedAgents,
                unchangedAgents=apply_summary.unchangedAgents,
                skippedAgents=apply_summary.skippedAgents,
                conflictSkippedAgents=apply_summary.conflictSkippedAgents,
                vectorSyncFailedMcpServers=apply_summary.vectorSyncFailedMcpServers,
                vectorSyncFailedAgents=apply_summary.vectorSyncFailedAgents,
                mongoApplyFailedMcpServers=apply_summary.mongoApplyFailedMcpServers,
                mongoApplyFailedAgents=apply_summary.mongoApplyFailedAgents,
                errors=apply_summary.errors,
                errorMessages=list(apply_summary.errorMessages or []),
            ),
        )

    @staticmethod
    def _extract_resource_error(item: Any) -> str | None:
        metadata = getattr(item, "federationMetadata", None)
        error_message = extract_enrichment_error(metadata)
        if error_message:
            return str(error_message)

        well_known = getattr(item, "wellKnown", None)
        if well_known is not None and getattr(well_known, "lastSyncStatus", None) == "failed":
            sync_error = getattr(well_known, "syncError", None)
            if sync_error:
                return str(sync_error)
            return "resource sync failed"

        return None

    @staticmethod
    def _record_apply_error(
        apply_summary: FederationApplySummary,
        error_message: str,
    ) -> None:
        apply_summary.errors += 1
        apply_summary.errorMessages.append(error_message)

    @staticmethod
    def _summarize_sync_errors(error_messages: list[str]) -> str:
        if not error_messages:
            return "Federation sync failed"
        if len(error_messages) == 1:
            return error_messages[0]
        return f"{len(error_messages)} resource sync failures. First error: {error_messages[0]}"

    async def _delete_transaction(
        self,
        federation: Federation,
        *,
        current_job_id,
        session: AsyncClientSession,
    ) -> tuple[list[str], list[str]]:
        """
        Atomically removes every MongoDB document owned by this federation.

        Returns (mcp_runtime_arns, a2a_runtime_arns) so the caller can clean up
        Weaviate vector records outside the transaction.
        """
        mcp_list = await ExtendedMCPServer.find({"federationRefId": federation.id}, session=session).to_list()
        mcp_runtime_arns = [arn for item in mcp_list if (arn := self._extract_runtime_arn(item.federationMetadata))]
        for item in mcp_list:
            await self.acl_service.delete_acl_entries_for_resource(
                resource_type=ResourceType.MCPSERVER,
                resource_id=item.id,
                session=session,
            )
            await item.delete(session=session)

        a2a_list = await A2AAgent.find({"federationRefId": federation.id}, session=session).to_list()
        a2a_runtime_arns = [arn for item in a2a_list if (arn := self._extract_runtime_arn(item.federationMetadata))]
        for item in a2a_list:
            await self.acl_service.delete_acl_entries_for_resource(
                resource_type=ResourceType.REMOTE_AGENT,
                resource_id=item.id,
                session=session,
            )
            await item.delete(session=session)

        # Delete all sync job history except the in-progress DELETE job.
        old_jobs = await FederationSyncJob.find(
            {"federationId": federation.id, "_id": {"$ne": current_job_id}},
            session=session,
        ).to_list()
        for old_job in old_jobs:
            await old_job.delete(session=session)

        # Delete the federation's own ACL entries.
        await self.acl_service.delete_acl_entries_for_resource(
            resource_type=RegistryResourceType.FEDERATION,
            resource_id=federation.id,
            session=session,
        )
        result = await Federation.get_pymongo_collection().delete_one(
            {
                "_id": federation.id,
                "status": FederationStatus.DELETING.value,
                "deletingJobId": current_job_id,
            },
            session=session,
        )
        if result.deleted_count != 1:
            raise ValueError(FEDERATION_CONCURRENT_CHANGE_MSG)
        return mcp_runtime_arns, a2a_runtime_arns

    @staticmethod
    def _extract_runtime_arn(metadata: FederationMetadata | None) -> str | None:
        return extract_runtime_arn(metadata)

    @classmethod
    def _runtime_metadata_changed(
        cls,
        existing_metadata: FederationMetadata | None,
        new_metadata: FederationMetadata | None,
    ) -> bool:
        # Federation sync currently treats runtime version drift as the canonical
        # signal that a discovered resource should overwrite the persisted one.
        return bool(detect_runtime_version_change(existing_metadata, new_metadata))
