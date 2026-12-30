"""Unit tests for RegistryContainer service wiring and lifecycle."""

import asyncio
import hashlib
from contextlib import nullcontext
from threading import Barrier
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from beanie import PydanticObjectId
from fakeredis import FakeAsyncRedis, FakeRedis, FakeServer

from registry.container import RegistryContainer
from registry.deps import get_authorization_resolver, get_mcp_proxy_client, get_redis_client
from registry_pkgs.core import a2a_http
from registry_pkgs.directory import EntraIdGroupDirectoryClient, UserAuthorizationResolver
from registry_pkgs.models import ExtendedGroupSource


def _make_settings() -> MagicMock:
    settings = MagicMock()
    settings.aws_region = "us-east-1"
    settings.aws_access_key_id = None
    settings.aws_secret_access_key = None
    settings.aws_session_token = None
    settings.jwt_signing_config = MagicMock()
    settings.embedding_reindex_catch_up_min_delay_seconds = None
    return settings


def _make_container(settings: MagicMock) -> RegistryContainer:
    container = RegistryContainer(
        settings=settings,
        db_client=MagicMock(),
        redis_client=AsyncMock(),
    )
    container.__dict__["azure_model_credential"] = MagicMock(token_provider=object())
    return container


@pytest.mark.asyncio
async def test_registry_caches_read_values_written_by_sync_clients() -> None:
    server = FakeServer()
    settings = _make_settings()
    settings.redis_key_prefix = "registry"
    with FakeRedis(server=server, decode_responses=True) as sync_client:
        async with FakeAsyncRedis(server=server, decode_responses=True) as async_client:
            container = RegistryContainer(settings, db_client=MagicMock(), redis_client=async_client)
            assert get_redis_client(container) is async_client
            sync_client.set("registry:mcp_era:server", "legacy")
            assert await container.downstream_era_cache.get("server") == "legacy"

            state = container.flow_state_manager.encode_state("flow")
            state_hash = hashlib.sha256(state.encode()).hexdigest()
            sync_client.set("registry:skill_sync:oauth_completed:flow", f"{state_hash}:source")
            completed = await container.skill_sync_oauth_service.resolve_completed_source_id(state)
            assert completed == "source"


_BACKGROUND_RUNNERS = (
    "lease_reaper",
    "skill_sync_job_runner",
    "embedding_reindex_job_runner",
    "vector_sync_reconciler",
    "resource_recapture_reconciler",
    "vector_orphan_sweeper",
    "embedding_maintenance_watcher",
)


@pytest.fixture
def lifecycle_container() -> RegistryContainer:
    """Exercise real container startup and shutdown without external services."""
    container = _make_container(_make_settings())
    container.__dict__.update({name: AsyncMock() for name in _BACKGROUND_RUNNERS})
    container.__dict__.update(
        vector_service=AsyncMock(is_initialized=True),
        mcp_service=AsyncMock(),
        background_task_tracker=AsyncMock(),
        a2a_client_registry=AsyncMock(),
        directory_clients={},
        cloud_identity_client=AsyncMock(),
    )
    return container


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("vector_initialized", [True, False])
async def test_startup_warms_services_and_starts_background_runners(
    lifecycle_container: RegistryContainer, monkeypatch: pytest.MonkeyPatch, vector_initialized: bool
) -> None:
    container = lifecycle_container
    old_role = ("old-role", 1)
    roles = {("mcpServer", 1): PydanticObjectId()}
    container.role_cache[old_role] = PydanticObjectId()
    role_cache = container.role_cache
    load_roles = AsyncMock(return_value=roles)
    gc_generations = AsyncMock()
    monkeypatch.setattr("registry.container.load_role_cache", load_roles)
    monkeypatch.setattr("registry.container.gc_stale_embedding_generations", gc_generations)
    container.vector_service.is_initialized = vector_initialized

    with (
        patch("registry.container.WorkflowRunner") as workflow_runner,
        patch("registry.container.MongoDB"),
        patch("registry.container.guarded_httpx2_transport") as build_pool,
    ):
        await container.startup()
        build_pool.assert_called_once()
        assert container.mcp_proxy_transport is build_pool.return_value
        workflow_runner.assert_called_once()
        assert container.workflow_runner is workflow_runner.return_value

    load_roles.assert_awaited_once_with()
    assert container.role_cache is role_cache
    assert container.role_cache == roles
    container.vector_service.initialize.assert_awaited_once_with()
    container.mcp_service.initialize.assert_awaited_once_with()
    gc_generations.assert_awaited_once_with(container.db_client)
    for name in _BACKGROUND_RUNNERS:
        getattr(container, name).start.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_concurrent_mcp_requests_share_one_transport(lifecycle_container: RegistryContainer) -> None:
    container = lifecycle_container
    container.__dict__["workflow_runner"] = MagicMock()
    pool = AsyncMock(spec=httpx2.AsyncHTTPTransport)
    ready = Barrier(4, timeout=5)

    def first_request() -> httpx2.AsyncClient:
        ready.wait()
        return get_mcp_proxy_client(container)

    with (
        patch("registry.container.load_role_cache", return_value={}),
        patch("registry.container.gc_stale_embedding_generations"),
        patch("registry.container.guarded_httpx2_transport", return_value=pool) as build_pool,
    ):
        await container.startup()
        # Do not read the cached property here. Only startup may warm it before requests arrive.
        build_pool.assert_called_once()
        clients = await asyncio.gather(*(asyncio.to_thread(first_request) for _ in range(ready.parties)))
        assert len(set(clients)) == ready.parties
        assert all(client._transport.transport is pool for client in clients)
        for client in clients:
            await client.aclose()
        pool.aclose.assert_not_awaited()
        await container.shutdown()

    build_pool.assert_called_once()
    pool.aclose.assert_awaited_once_with()


@pytest.mark.unit
@patch("registry.container.WorkflowRunner")
@patch("registry.container.MongoDB")
def test_workflow_runner_uses_gateway_without_fallback(mock_mongodb: MagicMock, mock_runner: MagicMock) -> None:
    container = _make_container(_make_settings())

    assert container.workflow_runner is mock_runner.return_value

    captured = mock_runner.call_args.kwargs
    assert "fallback_model" not in captured
    assert captured["encryption_key"] is container.settings.encryption_key
    assert captured["azure_ad_token_provider"] is container.azure_model_credential.token_provider
    assert captured["db_client"] is mock_mongodb.get_client.return_value
    assert captured["jwt_config"] is container.settings.jwt_signing_config
    assert captured["a2a_client_factory"] == container.new_a2a_client


@pytest.mark.unit
@patch("registry.container.guarded_a2a_transport")
def test_workflow_a2a_pool_limits_come_from_settings(build_pool: MagicMock) -> None:
    """Long A2A reads hold pooled connections for the whole call, so the pool size must
    stay settings-tunable rather than hardcoded."""
    settings = _make_settings()
    settings.a2a_max_connections = 777  # sentinels, not the defaults, so pass-through is unambiguous
    settings.a2a_max_keepalive_connections = 13
    container = RegistryContainer(
        settings=settings,
        db_client=MagicMock(),
        redis_client=AsyncMock(),
    )

    first, second = container.new_a2a_client(), container.new_a2a_client()
    assert first is not second
    assert first._transport.transport is second._transport.transport is container.a2a_transport
    assert first.timeout == a2a_http.Timeout(connect=30.0, read=None, write=60.0, pool=30.0)
    build_pool.assert_called_once()
    limits = build_pool.call_args.kwargs["limits"]
    assert limits.max_connections == 777
    assert limits.max_keepalive_connections == 13


def test_mcp_and_skill_sync_have_distinct_pools_and_per_call_clients() -> None:
    container = _make_container(_make_settings())
    with patch("registry.container.guarded_httpx2_transport", side_effect=[MagicMock(), MagicMock()]) as build_pool:
        for factory, pool in (
            (container.new_mcp_proxy_client, container.mcp_proxy_transport),
            (container.new_skill_sync_client, container.skill_sync_transport),
        ):
            first, second = factory(), factory()
            assert first is not second
            assert first._transport.transport is second._transport.transport is pool
            assert first.timeout == httpx2.Timeout(30.0, read=60.0)
        assert container.mcp_proxy_transport is not container.skill_sync_transport
        assert build_pool.call_count == 2
        for call in build_pool.call_args_list:
            assert call.kwargs["limits"] == httpx2.Limits(max_connections=100, max_keepalive_connections=20)


@pytest.mark.unit
def test_proxy_and_azure_pools_use_their_own_settings():
    """The proxy pool is per target agent and the Azure pool is per federation, so they are
    sized independently. Distinct sentinels catch a cross-wired setting."""
    settings = _make_settings()
    settings.a2a_proxy_max_connections = 111
    settings.a2a_proxy_max_keepalive_connections = 11
    settings.azure_foundry_max_connections = 333
    settings.azure_foundry_max_keepalive_connections = 33
    container = RegistryContainer(
        settings=settings,
        db_client=MagicMock(),
        redis_client=AsyncMock(),
    )

    registry = container.a2a_client_registry

    assert registry._agentcore_registry._limits.max_connections == 111
    assert registry._agentcore_registry._limits.max_keepalive_connections == 11
    assert registry._azure_client_cache._limits.max_connections == 333
    assert registry._azure_client_cache._limits.max_keepalive_connections == 33


@pytest.mark.unit
def test_skill_service_is_app_scoped_and_uses_shared_acl_service():
    container = _make_container(_make_settings())

    skill_service = container.skill_service

    assert skill_service is container.skill_service
    assert skill_service.acl_service is container.acl_service
    assert skill_service.user_service is container.user_service


@pytest.mark.asyncio
async def test_shutdown_includes_pools_created_while_draining_and_skips_unused_pools(
    lifecycle_container: RegistryContainer,
) -> None:
    container = lifecycle_container
    pool = AsyncMock(spec=httpx2.AsyncHTTPTransport)

    async def finish_sync() -> None:
        async with container.new_skill_sync_client():
            pass

    container.skill_sync_job_runner.shutdown.side_effect = finish_sync
    with (
        patch("registry.container.guarded_httpx2_transport", return_value=pool) as build_pool,
        patch("registry.container.guarded_a2a_transport") as build_a2a_pool,
    ):
        await container.shutdown()

    build_pool.assert_called_once()
    build_a2a_pool.assert_not_called()
    pool.aclose.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [None, "lease_reaper", "mcp_proxy_transport", "skill_sync_transport", "a2a_client_registry"]
)
async def test_shutdown_releases_resources_in_order_even_on_failure(
    lifecycle_container: RegistryContainer, failure: str | None
) -> None:
    container = lifecycle_container
    pools = ("mcp_proxy_transport", "skill_sync_transport", "mcpgw_downstream_transport", "a2a_transport")
    container.__dict__.update({name: AsyncMock() for name in pools})
    steps = {
        **{name: getattr(container, name).shutdown for name in _BACKGROUND_RUNNERS},
        "background_task_tracker": container.background_task_tracker.shutdown,
        **{name: getattr(container, name).aclose for name in pools},
        "a2a_client_registry": container.a2a_client_registry.close,
        "cloud_identity_client": container.cloud_identity_client.aclose,
    }
    calls = MagicMock()
    for name, close in steps.items():
        calls.attach_mock(close, name)
    if failure:
        steps[failure].side_effect = OSError("cleanup failed")
    expected = pytest.raises(OSError, match="cleanup failed") if failure else nullcontext()
    with patch("registry.container.close_directory_clients") as close_directory, expected:
        await container.shutdown()

    assert [name for name, _, _ in calls.mock_calls] == list(steps)
    for close in steps.values():
        close.assert_awaited_once_with()
    container.azure_model_credential.close.assert_called_once_with()
    close_directory.assert_awaited_once_with(container.directory_clients)


@pytest.mark.unit
def test_entra_slot_is_real_client_even_when_auth_provider_is_google():
    """The ENTRA slot is controlled only by entra_group_sync_enabled, not by AUTH_PROVIDER."""
    settings = _make_settings()
    settings.auth_provider = "google"
    settings.entra_group_sync_enabled = True
    settings.google_group_sync_enabled = False
    settings.entra_tenant_id = "tenant-id"
    settings.entra_client_id = "client-id"
    settings.entra_client_secret = "client-secret"
    settings.entra_graph_url = "https://graph.microsoft.com"
    container = _make_container(settings)

    clients = container.group_service._clients

    assert isinstance(clients[ExtendedGroupSource.ENTRA], EntraIdGroupDirectoryClient)


@pytest.mark.unit
def test_entra_slot_absent_when_sync_disabled():
    settings = _make_settings()
    settings.entra_group_sync_enabled = False
    settings.google_group_sync_enabled = False
    settings.entra_tenant_id = "tenant-id"
    settings.entra_client_id = "client-id"
    settings.entra_client_secret = "client-secret"
    settings.entra_graph_url = "https://graph.microsoft.com"
    container = _make_container(settings)

    clients = container.group_service._clients

    assert ExtendedGroupSource.ENTRA not in clients
    assert ExtendedGroupSource.GOOGLE not in clients


@pytest.mark.unit
def test_authorization_resolver_uses_all_directory_clients_even_when_sync_disabled():
    settings = _make_settings()
    settings.entra_group_sync_enabled = False
    settings.google_group_sync_enabled = False
    settings.entra_tenant_id = "tenant-id"
    settings.entra_client_id = "client-id"
    settings.entra_client_secret = "client-secret"
    settings.entra_graph_url = "https://graph.microsoft.com"
    container = _make_container(settings)

    resolver = container.authorization_resolver

    assert isinstance(resolver, UserAuthorizationResolver)
    assert get_authorization_resolver(container) is resolver
    assert resolver._clients is container.directory_clients
    assert isinstance(resolver._clients[ExtendedGroupSource.ENTRA], EntraIdGroupDirectoryClient)
    assert resolver._group_service is container.group_service


@pytest.mark.unit
def test_cloud_identity_client_is_scoped_to_google_customer_id():
    settings = _make_settings()
    settings.google_service_account_key_json = "{}"
    settings.google_customer_id = "C046psxkn"

    client = _make_container(settings).cloud_identity_client

    assert client._key_json == "{}"
    assert client._customer_id == "C046psxkn"


@pytest.mark.unit
def test_container_user_steerable_clients_use_guarded_network_backend():
    from registry_pkgs.core.egress import GuardedNetworkBackend

    settings = _make_settings()
    settings.a2a_max_connections = 100
    settings.a2a_max_keepalive_connections = 20
    settings.a2a_proxy_max_connections = 100
    settings.a2a_proxy_max_keepalive_connections = 20
    container = RegistryContainer(
        settings=settings,
        db_client=MagicMock(),
        redis_client=AsyncMock(),
    )

    assert isinstance(container.mcp_proxy_transport._pool._network_backend, GuardedNetworkBackend)
    assert isinstance(container.skill_sync_transport._pool._network_backend, GuardedNetworkBackend)
    assert isinstance(container.mcpgw_downstream_transport.request_pool._pool._network_backend, GuardedNetworkBackend)
    assert isinstance(container.mcpgw_downstream_transport.stream_pool._pool._network_backend, GuardedNetworkBackend)
    assert isinstance(container.a2a_transport._pool._network_backend, GuardedNetworkBackend)
    proxy_a2a_client = container.a2a_proxy_client_registry.get("example-agent")
    assert isinstance(proxy_a2a_client._transport.transport._pool._network_backend, GuardedNetworkBackend)
