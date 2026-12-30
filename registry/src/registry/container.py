from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from datetime import timedelta
from functools import cached_property, partial
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx2
from beanie import PydanticObjectId
from mcp.client.caching import InMemoryResponseCacheStore
from redis.asyncio import Redis

from registry_pkgs.core import a2a_http
from registry_pkgs.core.consent_store import ConsentStore, PendingConsentStore
from registry_pkgs.core.egress import (
    guarded_a2a_transport,
    guarded_httpx2_transport,
    per_call_a2a_client,
    per_call_httpx2_client,
)
from registry_pkgs.core.oauth_state_store import DownstreamOAuthStateStore, OAuthClientStore, OAuthStateStore
from registry_pkgs.database.mongodb import MongoDB
from registry_pkgs.directory import (
    GroupService,
    IdPGroupDirectoryClient,
    UserAuthorizationResolver,
    build_directory_clients,
    close_directory_clients,
    sync_enabled_clients,
)
from registry_pkgs.federation.azure_foundry_client_cache import AzureFoundryClientCache
from registry_pkgs.google.cloud_identity_client import CloudIdentityGroupsClient
from registry_pkgs.models import ExtendedGroupSource
from registry_pkgs.oauth.flow_state_manager import FlowStateManager
from registry_pkgs.oauth.oauth_service import MCPOAuthService
from registry_pkgs.oauth.token_service import TokenService
from registry_pkgs.oauth.user_service import UserService
from registry_pkgs.vector.client import DatabaseClient
from registry_pkgs.vector.repositories.a2a_agent_repository import A2AAgentRepository
from registry_pkgs.vector.repositories.mcp_server_repository import MCPServerRepository
from registry_pkgs.workflows.a2a_headers_provider import A2aHeadersProvider, make_a2a_headers_provider
from registry_pkgs.workflows.control import DirectiveQueue
from registry_pkgs.workflows.mcp_headers_provider import McpHeadersProvider, make_mcp_headers_provider
from registry_pkgs.workflows.model_resolution import AzureModelCredential
from registry_pkgs.workflows.run_lease import reap_expired_runs
from registry_pkgs.workflows.runner import WorkflowRunner
from registry_pkgs.workflows.schedule_repository import WorkflowScheduleRepository

from .auth.dependencies import effective_scopes_from_context
from .core.a2a_proxy import A2AProxyClientRegistry
from .core.mcp_config import MCPClientConfig
from .core.mcp_downstream import _RESPONSE_CACHE_MAX_ENTRIES, DownstreamEraCache
from .core.mcp_transport import MethodRoutedTransport
from .mcpgw.core.client_info_store import ClientInfoStore
from .services.a2a_agent_service import A2AAgentService
from .services.access_control_service import ACLService, load_role_cache
from .services.background_task_tracker import BackgroundTaskTracker
from .services.consent_management_service import ConsentManagementService
from .services.embedding_maintenance_watcher import EmbeddingMaintenanceWatcher, gc_stale_embedding_generations
from .services.embedding_reindex_execution_service import EmbeddingReindexExecutionService
from .services.embedding_reindex_job_runner import EmbeddingReindexJobRunner
from .services.embedding_reindex_job_service import EmbeddingReindexJobService
from .services.federation.a2a_client_registry import A2AClientRegistry
from .services.federation_crud_service import FederationCrudService
from .services.federation_job_service import FederationJobService
from .services.federation_sync_service import FederationSyncService
from .services.lease_reaper import LeaseReaper
from .services.model_gateway_selection_service import ModelGatewaySelectionService
from .services.model_source_crud_service import ModelSourceCrudService
from .services.oauth.mcp_service import MCPService
from .services.oauth.status_resolver import ConnectionStatusResolver
from .services.resource_recapture_reconciler import ResourceRecaptureReconciler
from .services.search.base import VectorSearchService
from .services.search.service import SearchService
from .services.server_service import ServerServiceV1
from .services.skill_scan_service import SkillScanService
from .services.skill_service import SkillService
from .services.skill_sync_apply_service import SkillSyncApplyService
from .services.skill_sync_discovery_service import SkillSyncDiscoveryService
from .services.skill_sync_execution_service import SkillSyncExecutionService
from .services.skill_sync_github_service import SkillSyncGitHubService
from .services.skill_sync_job_runner import SkillSyncJobRunner
from .services.skill_sync_job_service import SkillSyncJobService
from .services.skill_sync_oauth_service import SkillSyncOAuthService
from .services.skill_sync_service import SkillSyncService
from .services.skill_sync_source_crud_service import SkillSyncSourceCrudService
from .services.skill_sync_token_service import SkillSyncTokenService
from .services.user_offboarding_service import UserOffboardingService
from .services.vector_orphan_sweeper import VectorOrphanSweeper
from .services.vector_sync_reconciler import VectorSyncReconciler
from .services.workflow_control_service import WorkflowControlService
from .services.workflow_run_launcher import WorkflowRunLauncher
from .services.workflow_schedule_service import WorkflowScheduleService
from .services.workflow_service import WorkflowService
from .utils.mcp_headers import get_header_build_config

if TYPE_CHECKING:
    from .core.config import Settings

logger = logging.getLogger(__name__)

_HTTPX2_LIMITS = httpx2.Limits(max_connections=100, max_keepalive_connections=20)
_HTTPX2_TIMEOUT = httpx2.Timeout(30.0, read=60.0)


class RegistryContainer:
    """App-scoped container for registry infrastructure and domain services.

    This container owns services for MCP server records managed by the registry.
    It is distinct from the mounted FastMCP gateway application configured in
    ``app_factory.py``.
    """

    def __init__(self, settings: Settings, *, db_client: DatabaseClient, redis_client: Redis) -> None:
        """Store shared infra clients and expose lazily-built app-scoped services."""
        self.settings = settings
        self.db_client = db_client
        self.redis_client = redis_client
        self.directive_queue = DirectiveQueue()
        # Pod-wide lease owner, so a run's lease (and the job runners' leases) names the pod in logs.
        self.lease_owner = f"registry-{uuid4()}"
        self.role_cache: dict[tuple[str, int], PydanticObjectId] = {}
        # Write chokepoint: all vector writes resolve db_client.write_adapter, so this one wiring
        # blocks every writer during a reindex. Reads (db_client.adapter) are never blocked.
        self.db_client.set_reindex_active_check(self.embedding_maintenance_watcher.is_active)

    @cached_property
    def embedding_maintenance_watcher(self) -> EmbeddingMaintenanceWatcher:
        # Needs the shared client + settings to build and swap in the new-generation adapter.
        return EmbeddingMaintenanceWatcher(db_client=self.db_client, settings=self.settings)

    @cached_property
    def mcp_server_repo(self) -> MCPServerRepository:
        return MCPServerRepository(self.db_client)

    @cached_property
    def a2a_agent_repo(self) -> A2AAgentRepository:
        return A2AAgentRepository(self.db_client)

    @cached_property
    def client_info_store(self) -> ClientInfoStore:
        """Redis cache of MCP clients' `initialize` params, for the stateless gateway."""
        return ClientInfoStore(
            redis_client=self.redis_client,
            key_prefix=self.settings.redis_key_prefix,
            jwt_config=self.settings.jwt_token_config,
        )

    @cached_property
    def vector_service(self) -> VectorSearchService:
        """Build the single vector-search implementation used by routes and MCP tools.

        This property now owns the selection logic that used to live in
        ``create_vector_search_service(...)``.
        """
        if self.settings.use_external_discovery:
            from .services.search.external_service import ExternalVectorSearchService

            logger.info("Initializing Weaviate-based vector search service for MCP tools")
            return ExternalVectorSearchService(
                mcp_server_repo=self.mcp_server_repo,
                enable_rerank=self.settings.rerank_enabled,
            )

        from .services.search.embedded_service import EmbeddedFaissService

        logger.info("Initializing embedded FAISS vector search service")
        return EmbeddedFaissService(self.settings)

    @cached_property
    def search_service(self) -> SearchService:
        """Search orchestration shared by the HTTP /search route and mcpgw tools."""
        return SearchService(
            vector_service=self.vector_service,
            mcp_server_repo=self.mcp_server_repo,
            a2a_agent_repo=self.a2a_agent_repo,
            acl_service=self.acl_service,
        )

    @cached_property
    def user_service(self) -> UserService:
        return UserService()

    @cached_property
    def cloud_identity_client(self) -> CloudIdentityGroupsClient:
        return CloudIdentityGroupsClient(
            self.settings.google_service_account_key_json, customer_id=self.settings.google_customer_id
        )

    @cached_property
    def directory_clients(self) -> dict[ExtendedGroupSource, IdPGroupDirectoryClient]:
        return build_directory_clients(self.settings, self.cloud_identity_client)

    @cached_property
    def group_service(self) -> GroupService:
        return GroupService(directory_clients=sync_enabled_clients(self.settings, self.directory_clients))

    @cached_property
    def authorization_resolver(self) -> UserAuthorizationResolver:
        return UserAuthorizationResolver(
            settings=self.settings,
            clients=self.directory_clients,
            group_service=self.group_service,
        )

    @cached_property
    def acl_service(self) -> ACLService:
        return ACLService(
            user_service=self.user_service,
            group_service=self.group_service,
            role_cache=self.role_cache,
            reload_role_cache=load_role_cache,
        )

    @cached_property
    def skill_service(self) -> SkillService:
        return SkillService(acl_service=self.acl_service, user_service=self.user_service)

    @cached_property
    def skill_scan_service(self) -> SkillScanService:
        return SkillScanService(acl_service=self.acl_service)

    @cached_property
    def token_service(self) -> TokenService:
        return TokenService(user_service=self.user_service, encryption_key=self.settings.encryption_key)

    @cached_property
    def flow_state_manager(self) -> FlowStateManager:
        return FlowStateManager(
            redis_client=self.redis_client,
            redis_key_prefix=self.settings.redis_key_prefix,
        )

    @cached_property
    def oauth_client_store(self) -> OAuthClientStore:
        """Read DCR client metadata from auth-server's Redis namespace."""
        return OAuthClientStore(
            redis_client=self.redis_client,
            key_prefix=self.settings.auth_server_redis_key_prefix,
            client_secret_hash_key=self.settings.secret_key,
        )

    @cached_property
    def consent_store(self) -> ConsentStore:
        """Share auth-server's consent namespace for cross-service OAuth flows."""
        return ConsentStore(
            redis_client=self.redis_client,
            key_prefix=self.settings.auth_server_redis_key_prefix,
        )

    @cached_property
    def consent_management_service(self) -> ConsentManagementService:
        return ConsentManagementService(
            consent_store=self.consent_store,
            oauth_client_store=self.oauth_client_store,
            client_info_store=self.client_info_store,
            jwt_config=self.settings.jwt_token_config,
            server_service=self.server_service,
            a2a_agent_service=self.a2a_agent_service,
        )

    @cached_property
    def pending_consent_store(self) -> PendingConsentStore:
        return PendingConsentStore(
            redis_client=self.redis_client,
            key_prefix=self.settings.auth_server_redis_key_prefix,
        )

    @cached_property
    def downstream_refresh_token_store(self) -> OAuthStateStore:
        """Persist registry-owned direct-connect refresh tokens under registry's Redis namespace."""
        return OAuthStateStore(
            redis_client=self.redis_client,
            key_prefix=self.settings.redis_key_prefix,
            client_secret_hash_key=self.settings.secret_key,
        )

    @cached_property
    def oauth_state_store(self) -> DownstreamOAuthStateStore:
        """Redis-backed OAuth state for the direct-connect downstream flow.

        Direct-connect refresh tokens live under registry's own ``redis_key_prefix``; DCR client
        records are read through an explicit client facade over auth-server's namespace.
        """
        return DownstreamOAuthStateStore(
            client_store=self.oauth_client_store,
            refresh_token_store=self.downstream_refresh_token_store,
        )

    @cached_property
    def oauth_service(self) -> MCPOAuthService:
        return MCPOAuthService(
            flow_manager=self.flow_state_manager,
            token_service_instance=self.token_service,
            registry_app_name=self.settings.registry_app_name,
            base_redirect_url=self.settings.registry_client_url,
            encryption_key=self.settings.encryption_key,
            redis_client=self.redis_client,
            redis_key_prefix=self.settings.redis_key_prefix,
        )

    @cached_property
    def mcp_service(self) -> MCPService:
        return MCPService(oauth_service=self.oauth_service)

    @cached_property
    def status_resolver(self) -> ConnectionStatusResolver:
        return ConnectionStatusResolver(flow_state_manager=self.flow_state_manager)

    @cached_property
    def server_service(self) -> ServerServiceV1:
        return ServerServiceV1(
            user_service=self.user_service,
            token_service=self.token_service,
            oauth_service=self.oauth_service,
            mcp_server_repo=self.mcp_server_repo,
            downstream_era_cache=self.downstream_era_cache,
            embedding_maintenance_watcher=self.embedding_maintenance_watcher,
            background_task_tracker=self.background_task_tracker,
            lease_owner=self.lease_owner,
        )

    @cached_property
    def a2a_agent_service(self) -> A2AAgentService:
        return A2AAgentService(
            a2a_agent_repo=self.a2a_agent_repo,
            embedding_maintenance_watcher=self.embedding_maintenance_watcher,
            background_task_tracker=self.background_task_tracker,
            lease_owner=self.lease_owner,
        )

    @cached_property
    def model_gateway_selection_service(self) -> ModelGatewaySelectionService:
        return ModelGatewaySelectionService()

    @cached_property
    def model_source_crud_service(self) -> ModelSourceCrudService:
        return ModelSourceCrudService(model_gateway_selection_service=self.model_gateway_selection_service)

    @cached_property
    def workflow_service(self) -> WorkflowService:
        return WorkflowService(acl_service=self.acl_service)

    @cached_property
    def workflow_schedule_repository(self) -> WorkflowScheduleRepository:
        return WorkflowScheduleRepository(MongoDB.get_database())

    @cached_property
    def workflow_schedule_service(self) -> WorkflowScheduleService:
        return WorkflowScheduleService(
            acl_service=self.acl_service,
            schedule_repository=self.workflow_schedule_repository,
        )

    @cached_property
    def azure_foundry_client_cache(self) -> AzureFoundryClientCache:
        """Process-wide Azure Foundry credential and transport cache.

        Single source of Azure Entra credentials for every consumer (A2A headers,
        federation sync, agent-card re-discovery, direct-proxy clients).
        """
        return AzureFoundryClientCache(
            encryption_key=self.settings.encryption_key,
            max_connections=self.settings.azure_foundry_max_connections,
            max_keepalive_connections=self.settings.azure_foundry_max_keepalive_connections,
        )

    @cached_property
    def a2a_client_registry(self) -> A2AClientRegistry:
        return A2AClientRegistry(
            agentcore_registry=self.a2a_proxy_client_registry,
            azure_client_cache=self.azure_foundry_client_cache,
        )

    @cached_property
    def a2a_headers_provider(self) -> A2aHeadersProvider:
        """App-scoped A2A headers provider; resolves Azure Entra credentials via the shared cache."""
        return make_a2a_headers_provider(
            jwt_config=self.settings.jwt_signing_config,
            azure_client_cache=self.azure_foundry_client_cache,
        )

    @cached_property
    def mcp_headers_provider(self) -> McpHeadersProvider:
        """App-scoped MCP headers provider for manually-registered workflow MCP servers."""
        return make_mcp_headers_provider(
            oauth_service=self.oauth_service,
            cfg=get_header_build_config(),
            scope_resolver=effective_scopes_from_context,
            interactive=True,
        )

    @cached_property
    def azure_model_credential(self) -> AzureModelCredential:
        """Own the process-wide Azure credential used by workflow LiteLLM models."""
        return AzureModelCredential()

    @cached_property
    def workflow_runner(self) -> WorkflowRunner:
        """Build the app-scoped WorkflowRunner used by API-triggered runs."""
        try:
            return WorkflowRunner(
                encryption_key=self.settings.encryption_key,
                azure_ad_token_provider=self.azure_model_credential.token_provider,
                db_client=MongoDB.get_client(),
                db_name=MongoDB.database_name,
                jwt_config=self.settings.jwt_signing_config,
                directive_queue=self.directive_queue,
                a2a_client_factory=self.new_a2a_client,
                headers_provider=self.a2a_headers_provider,
                mcp_headers_provider=self.mcp_headers_provider,
            )

        except Exception:
            logger.exception("Failed to initialize WorkflowRunner")
            raise

    @cached_property
    def background_task_tracker(self) -> BackgroundTaskTracker:
        """One shared tracker for all background tasks; a single shutdown covers them all."""
        return BackgroundTaskTracker()

    @cached_property
    def workflow_run_launcher(self) -> WorkflowRunLauncher:
        return WorkflowRunLauncher(
            runner=self.workflow_runner,
            lease_owner=self.lease_owner,
            tracker=self.background_task_tracker,
        )

    @cached_property
    def lease_reaper(self) -> LeaseReaper:
        return LeaseReaper(
            [
                ("workflow_runs", partial(reap_expired_runs, legacy_cutover_age=timedelta(seconds=300))),
                ("federation_sync_jobs", self.federation_sync_service.reap_expired_federation_jobs),
            ],
        )

    @cached_property
    def workflow_control_service(self) -> WorkflowControlService:
        return WorkflowControlService(
            directive_queue=self.directive_queue,
            launcher=self.workflow_run_launcher,
        )

    @cached_property
    def user_offboarding_service(self) -> UserOffboardingService:
        return UserOffboardingService(
            acl_service=self.acl_service,
            consent_management_service=self.consent_management_service,
            workflow_control_service=self.workflow_control_service,
        )

    @cached_property
    def mcp_proxy_transport(self) -> httpx2.AsyncHTTPTransport:
        return guarded_httpx2_transport(limits=_HTTPX2_LIMITS)

    def new_mcp_proxy_client(self) -> httpx2.AsyncClient:
        return per_call_httpx2_client(self.mcp_proxy_transport, timeout=_HTTPX2_TIMEOUT)

    @cached_property
    def skill_sync_transport(self) -> httpx2.AsyncHTTPTransport:
        """Keep GitHub downloads independent of long-lived MCP streams."""
        return guarded_httpx2_transport(limits=_HTTPX2_LIMITS)

    def new_skill_sync_client(self) -> httpx2.AsyncClient:
        # Only fixed GitHub endpoints use this factory. Tarballs redirect to a different host.
        return per_call_httpx2_client(
            self.skill_sync_transport, timeout=_HTTPX2_TIMEOUT, allow_cross_origin_redirects=True
        )

    @cached_property
    def mcpgw_downstream_transport(self) -> MethodRoutedTransport:
        """Gateway-only connection pools (GET streams apart from requests), independent of direct-proxy traffic."""

        def pool(max_connections: int) -> httpx2.AsyncHTTPTransport:
            return guarded_httpx2_transport(
                limits=httpx2.Limits(
                    max_connections=max_connections,
                    max_keepalive_connections=MCPClientConfig.DOWNSTREAM_MAX_KEEPALIVE_CONNECTIONS,
                )
            )

        return MethodRoutedTransport(
            request_pool=pool(MCPClientConfig.DOWNSTREAM_REQUEST_MAX_CONNECTIONS),
            stream_pool=pool(MCPClientConfig.DOWNSTREAM_STREAM_MAX_CONNECTIONS),
        )

    @cached_property
    def mcpgw_downstream_response_cache(self) -> InMemoryResponseCacheStore:
        return InMemoryResponseCacheStore(max_entries=_RESPONSE_CACHE_MAX_ENTRIES)

    @cached_property
    def downstream_era_cache(self) -> DownstreamEraCache:
        return DownstreamEraCache(self.redis_client, self.settings.redis_key_prefix)

    @cached_property
    def a2a_transport(self) -> a2a_http.AsyncHTTPTransport:
        """Connection pool for A2A steps in API-triggered workflows."""
        return guarded_a2a_transport(
            limits=a2a_http.Limits(
                max_connections=self.settings.a2a_max_connections,
                max_keepalive_connections=self.settings.a2a_max_keepalive_connections,
            ),
        )

    def new_a2a_client(self) -> a2a_http.AsyncClient:
        return per_call_a2a_client(
            self.a2a_transport, timeout=a2a_http.Timeout(connect=30.0, read=None, write=60.0, pool=30.0)
        )

    @cached_property
    def federation_crud_service(self) -> FederationCrudService:
        return FederationCrudService()

    @cached_property
    def federation_job_service(self) -> FederationJobService:
        return FederationJobService()

    @cached_property
    def skill_sync_source_crud_service(self) -> SkillSyncSourceCrudService:
        return SkillSyncSourceCrudService()

    @cached_property
    def skill_sync_github_service(self) -> SkillSyncGitHubService:
        return SkillSyncGitHubService(self.new_skill_sync_client)

    @cached_property
    def skill_sync_discovery_service(self) -> SkillSyncDiscoveryService:
        return SkillSyncDiscoveryService()

    @cached_property
    def skill_sync_service(self) -> SkillSyncService:
        return SkillSyncService(
            source_crud_service=self.skill_sync_source_crud_service,
            job_service=self.skill_sync_job_service,
            token_service=self.skill_sync_token_service,
            github_service=self.skill_sync_github_service,
        )

    @cached_property
    def skill_sync_apply_service(self) -> SkillSyncApplyService:
        return SkillSyncApplyService(acl_service=self.acl_service, user_service=self.user_service)

    @cached_property
    def skill_sync_execution_service(self) -> SkillSyncExecutionService:
        return SkillSyncExecutionService(
            source_crud_service=self.skill_sync_source_crud_service,
            token_service=self.skill_sync_token_service,
            github_service=self.skill_sync_github_service,
            discovery_service=self.skill_sync_discovery_service,
            apply_service=self.skill_sync_apply_service,
            acl_service=self.acl_service,
        )

    @cached_property
    def skill_sync_job_service(self) -> SkillSyncJobService:
        return SkillSyncJobService()

    @cached_property
    def skill_sync_job_runner(self) -> SkillSyncJobRunner:
        return SkillSyncJobRunner(
            job_service=self.skill_sync_job_service,
            execution_service=self.skill_sync_execution_service,
            lease_owner=self.lease_owner,
        )

    @cached_property
    def embedding_reindex_job_service(self) -> EmbeddingReindexJobService:
        return EmbeddingReindexJobService(
            settings=self.settings,
            selection_service=self.model_gateway_selection_service,
            federation_job_service=self.federation_job_service,
        )

    @cached_property
    def embedding_reindex_execution_service(self) -> EmbeddingReindexExecutionService:
        return EmbeddingReindexExecutionService(
            db_client=self.db_client,
            settings=self.settings,
            federation_job_service=self.federation_job_service,
        )

    @cached_property
    def embedding_reindex_job_runner(self) -> EmbeddingReindexJobRunner:
        return EmbeddingReindexJobRunner(
            job_service=self.embedding_reindex_job_service,
            execution_service=self.embedding_reindex_execution_service,
            lease_owner=self.lease_owner,
        )

    @cached_property
    def vector_sync_reconciler(self) -> VectorSyncReconciler:
        return VectorSyncReconciler(
            mcp_server_repo=self.mcp_server_repo,
            a2a_agent_repo=self.a2a_agent_repo,
            embedding_maintenance_watcher=self.embedding_maintenance_watcher,
            lease_owner=self.lease_owner,
        )

    @cached_property
    def resource_recapture_reconciler(self) -> ResourceRecaptureReconciler:
        return ResourceRecaptureReconciler(
            server_service=self.server_service,
            embedding_maintenance_watcher=self.embedding_maintenance_watcher,
            lease_owner=self.lease_owner,
        )

    @cached_property
    def vector_orphan_sweeper(self) -> VectorOrphanSweeper:
        return VectorOrphanSweeper(
            mcp_server_repo=self.mcp_server_repo,
            a2a_agent_repo=self.a2a_agent_repo,
            embedding_maintenance_watcher=self.embedding_maintenance_watcher,
            lease_owner=self.lease_owner,
        )

    @cached_property
    def skill_sync_token_service(self) -> SkillSyncTokenService:
        return SkillSyncTokenService(self.new_skill_sync_client)

    @cached_property
    def skill_sync_oauth_service(self) -> SkillSyncOAuthService:
        return SkillSyncOAuthService(
            flow_state_manager=self.flow_state_manager,
            token_service=self.skill_sync_token_service,
            client_factory=self.new_skill_sync_client,
            redis_client=self.redis_client,
            redis_key_prefix=self.settings.redis_key_prefix,
        )

    @cached_property
    def federation_sync_service(self) -> FederationSyncService:
        return FederationSyncService(
            federation_crud_service=self.federation_crud_service,
            federation_job_service=self.federation_job_service,
            mcp_server_repo=self.mcp_server_repo,
            a2a_agent_repo=self.a2a_agent_repo,
            acl_service=self.acl_service,
            user_service=self.user_service,
            azure_client_cache=self.azure_foundry_client_cache,
            embedding_maintenance_watcher=self.embedding_maintenance_watcher,
            lease_owner=self.lease_owner,
            background_task_tracker=self.background_task_tracker,
        )

    @cached_property
    def a2a_proxy_client_registry(self) -> A2AProxyClientRegistry:
        return A2AProxyClientRegistry(
            jwt_signing_config=self.settings.jwt_signing_config,
            jwt_subject=self.settings.registry_app_name,
            jwt_expires_in_seconds=3600,
            max_connections=self.settings.a2a_proxy_max_connections,
            max_keepalive_connections=self.settings.a2a_proxy_max_keepalive_connections,
        )

    async def startup(self) -> None:
        """Warm services that need async initialization before the app can serve traffic."""
        logger.info("Initializing services via registry container...")

        logger.info("Loading ACL role cache...")
        loaded = await load_role_cache()
        self.role_cache.clear()
        self.role_cache.update(loaded)
        logger.info("ACL role cache loaded: %d roles", len(self.role_cache))

        logger.info("Initializing vector search service...")
        await self.vector_service.initialize()
        if self.vector_service.is_initialized:
            logger.info("Vector search service initialized successfully")
        else:
            logger.warning("Vector search service not initialized - index update skipped")
            logger.info("App will continue without vector search features")

        logger.info("Initializing MCP service (OAuth flow state storage)...")
        await self.mcp_service.initialize()

        # Sync FastAPI dependencies run in parallel threads. Warm the pool before they can
        # race on cached_property's first access, and load TLS certificates off the event loop.
        await asyncio.to_thread(lambda: self.mcp_proxy_transport)

        logger.info("Initializing workflow runner...")
        workflow_runner = self.workflow_runner
        logger.info("Workflow runner initialized successfully: %s", type(workflow_runner).__name__)

        logger.info("Starting durable skill sync job runner...")
        await self.skill_sync_job_runner.start()

        logger.info("Garbage-collecting stale embedding generation collections...")
        await gc_stale_embedding_generations(self.db_client)

        logger.info("Starting embedding maintenance watcher...")
        await self.embedding_maintenance_watcher.start()

        logger.info("Starting embedding reindex job runner...")
        await self.embedding_reindex_job_runner.start()

        logger.info("Starting vector sync reconciler...")
        await self.vector_sync_reconciler.start()

        logger.info("Starting resource recapture reconciler...")
        await self.resource_recapture_reconciler.start()

        logger.info("Starting vector orphan sweeper...")
        await self.vector_orphan_sweeper.start()

        logger.info("Starting lease reaper...")
        await self.lease_reaper.start()

    async def shutdown(self) -> None:
        """Stop background work before releasing the resources it borrows, even on failure."""
        async with AsyncExitStack() as cleanup:
            # Callbacks run in reverse. Stop the reaper first so it cannot race run finalization.
            cleanup.push_async_callback(self._close_clients)
            cleanup.push_async_callback(self.background_task_tracker.shutdown)
            cleanup.push_async_callback(self.embedding_maintenance_watcher.shutdown)
            cleanup.push_async_callback(self.vector_orphan_sweeper.shutdown)
            cleanup.push_async_callback(self.resource_recapture_reconciler.shutdown)
            cleanup.push_async_callback(self.vector_sync_reconciler.shutdown)
            cleanup.push_async_callback(self.embedding_reindex_job_runner.shutdown)
            cleanup.push_async_callback(self.skill_sync_job_runner.shutdown)
            cleanup.push_async_callback(self.lease_reaper.shutdown)

    async def _close_clients(self) -> None:
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self.cloud_identity_client.aclose)
            cleanup.push_async_callback(close_directory_clients, self.directory_clients)
            cleanup.callback(self.azure_model_credential.close)
            cleanup.push_async_callback(self.a2a_client_registry.close)
            # Inspect cached properties only after draining tasks. Never build an idle pool just to close it.
            for name in ("a2a_transport", "mcpgw_downstream_transport", "skill_sync_transport", "mcp_proxy_transport"):
                if (pool := vars(self).get(name)) is not None:
                    cleanup.push_async_callback(pool.aclose)
