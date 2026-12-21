"""
Unit tests for server service.
"""

import asyncio as _asyncio
import copy
import json
import logging as _logging
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, patch

import pytest
from beanie import PydanticObjectId

from registry.constants import SYNC_MARKER_FIELDS
from registry.core.mcp_client import MCPServerData
from registry.schemas.server_api_schemas import ServerCreateRequest, ServerUpdateRequest
from registry.services.background_task_tracker import BackgroundTaskTracker
from registry.services.background_task_tracker import TrackerShutdownError as _TrackerShutdownError
from registry.services.server_service import ServerServiceV1
from registry.utils.crypto_utils import encrypt_auth_fields
from registry_pkgs.core.exceptions import ConcurrentModificationException, EmbeddingReindexInProgressException
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from registry_pkgs.models.mcp_resource_capture import (
    RESOURCE_CAPTURE_KEY,
    create_resource_capture,
    resource_capture_revision,
)
from registry_pkgs.oauth.endpoint_binding import endpoint_binding


def _captured(
    tools: list[dict] | None,
    resources: list[dict] | None,
    prompts: list[dict] | None,
    capabilities: dict | None,
    error_message: str | None = None,
    resource_templates: list[dict] | None = None,
) -> MCPServerData:
    """A retrieve_from_server result; templates default to [] on success."""
    if resource_templates is None and error_message is None:
        resource_templates = []
    return MCPServerData(
        tools=tools,
        resources=resources,
        prompts=prompts,
        capabilities=capabilities,
        error_message=error_message,
        resource_templates=resource_templates,
    )


async def test_get_names_by_paths_batches_only_display_fields() -> None:
    service = ServerServiceV1(Mock(), Mock(), Mock(), Mock())
    paths = {"/live", "/deleted"}
    with patch.object(ExtendedMCPServer, "get_pymongo_collection") as collection:
        find = collection.return_value.find
        find.return_value.__aiter__.return_value = [{"path": "/live", "serverName": "Live server"}]
        assert await service.get_names_by_paths(set()) == {}
        assert await service.get_names_by_paths(paths) == {"/live": "Live server"}

    find.assert_called_once_with({"path": {"$in": list(paths)}}, {"_id": 0, "path": 1, "serverName": 1})


@pytest.fixture
def guarded_write() -> Iterator[AsyncMock]:
    with patch("registry.services.server_service.guarded_set", new_callable=AsyncMock) as write:
        write.return_value = True
        yield write


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
class TestFetchRegistrationCapabilities:
    @pytest.fixture
    def reindex_active(self) -> list[bool]:
        return [False]

    @pytest.fixture
    def service(self, reindex_active: list[bool]) -> ServerServiceV1:
        return ServerServiceV1(
            user_service=Mock(),
            token_service=Mock(),
            oauth_service=Mock(),
            mcp_server_repo=Mock(),
            embedding_maintenance_watcher=SimpleNamespace(is_active=lambda: reindex_active[0]),
        )

    @pytest.fixture
    def server(self) -> ExtendedMCPServer:
        return ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="registration-test",
            tags=["test"],
            numTools=0,
            updatedAt=datetime(2026, 11, 23, 8, 0, 0, 123000, tzinfo=UTC),
            config={
                "url": "https://mcp.example.com/mcp",
                "type": "streamable-http",
                "apiKey": {"source": "system", "authorization_type": "bearer", "key": "test-only"},
                "capabilities": "{}",
                "toolFunctions": {},
                "tools": "",
                "enabled": False,
            },
        )

    @pytest.fixture(autouse=True)
    def load(self, server: ExtendedMCPServer) -> Iterator[AsyncMock]:
        with patch.object(ExtendedMCPServer, "get", AsyncMock(return_value=server)) as get:
            yield get

    @pytest.mark.parametrize(
        ("capabilities", "resources", "prompts"),
        [
            ({"tools": {"listChanged": True}}, [{"uri": "test://resource"}], [{"name": "summary"}]),
            ({}, None, None),
        ],
    )
    async def test_sets_only_fetched_fields(
        self,
        service: ServerServiceV1,
        server: ExtendedMCPServer,
        guarded_write: AsyncMock,
        capabilities: dict[str, object],
        resources: list[dict[str, str]] | None,
        prompts: list[dict[str, str]] | None,
    ) -> None:
        original_config = dict(server.config)
        snapshot = server.updatedAt

        def retrieve(current_server: ExtendedMCPServer, **_: object) -> MCPServerData:
            current_server.config["requiresInit"] = False
            return _captured([{"name": "ignored-tool"}], resources, prompts, capabilities)

        with (
            patch.object(service, "retrieve_from_server", AsyncMock(side_effect=retrieve)) as fetch,
            patch.object(service, "schedule_vector_sync") as schedule,
        ):
            await service.fetch_registration_capabilities(server.id, "user-1")

        fetch.assert_awaited_once_with(
            server,
            include_capabilities=True,
            include_resources=True,
            include_prompts=True,
            user_id="user-1",
        )
        guarded_write.assert_awaited_once_with(
            server, expected={"updatedAt": snapshot}, force_fields=SYNC_MARKER_FIELDS
        )
        expected_config = {
            **original_config,
            "capabilities": json.dumps(capabilities),
            "requiresInit": False,
            "resourceTemplates": [],
        }
        if resources is not None:
            assert resource_capture_revision(server.config)
            expected_config.update(resources=resources, resourceCapture=server.config["resourceCapture"])
        if prompts is not None:
            expected_config["prompts"] = prompts
        assert server.config == expected_config
        assert server.numTools == 0
        (plan,) = schedule.call_args.args
        assert plan.doc is server
        assert plan.marker == server.vectorSyncPendingAt
        assert plan.marker is not None
        assert server.vectorSyncAttempts == 0

    @pytest.mark.parametrize(("pending", "hash_changed"), [(False, False), (False, True), (True, False)])
    async def test_listing_sync_uses_previous_marker_and_persisted_hash(
        self,
        service: ServerServiceV1,
        server: ExtendedMCPServer,
        guarded_write: AsyncMock,
        pending: bool,
        hash_changed: bool,
    ) -> None:
        server.vectorContentHash = "old"
        server.vectorSyncPendingAt = datetime.now(UTC) if pending else None

        def write(doc: ExtendedMCPServer, **_: object) -> bool:
            assert doc.vectorSyncPendingAt is not None
            doc.vectorContentHash = "new" if hash_changed else "old"
            return True

        guarded_write.side_effect = write
        with (
            patch.object(service, "retrieve_from_server", AsyncMock(return_value=_captured([], [], [], {}))),
            patch.object(service, "schedule_vector_sync") as schedule,
        ):
            await service.fetch_registration_capabilities(server.id, "user-1")

        (plan,) = schedule.call_args.args
        assert plan.full_resync is (pending or hash_changed)

    async def test_no_vector_sync_when_no_listing_was_captured(
        self, service: ServerServiceV1, server: ExtendedMCPServer, guarded_write: AsyncMock
    ) -> None:
        captured = MCPServerData([], None, None, {"tools": {}}, resource_templates=None)

        with (
            patch.object(service, "retrieve_from_server", AsyncMock(return_value=captured)),
            patch.object(service, "schedule_vector_sync") as schedule,
        ):
            await service.fetch_registration_capabilities(server.id, "user-1")

        guarded_write.assert_awaited_once_with(server, expected={"updatedAt": server.updatedAt}, force_fields=())
        assert server.vectorSyncPendingAt is None
        schedule.assert_not_called()

    async def test_capture_is_discarded_on_guard_miss(
        self, service: ServerServiceV1, server: ExtendedMCPServer, guarded_write: AsyncMock
    ) -> None:
        guarded_write.return_value = False
        snapshot = server.updatedAt
        with (
            patch.object(service, "retrieve_from_server", AsyncMock(return_value=_captured([], [], [], {}))),
            patch.object(service, "schedule_vector_sync") as schedule,
        ):
            await service.fetch_registration_capabilities(server.id, "user-1")

        guarded_write.assert_awaited_once_with(
            server, expected={"updatedAt": snapshot}, force_fields=SYNC_MARKER_FIELDS
        )
        schedule.assert_not_called()

    async def test_deleted_before_task_starts(
        self, service: ServerServiceV1, server: ExtendedMCPServer, load: AsyncMock, guarded_write: AsyncMock
    ) -> None:
        load.return_value = None
        with patch.object(service, "retrieve_from_server") as fetch:
            await service.fetch_registration_capabilities(server.id, "user-1")

        load.assert_awaited_once_with(server.id)
        fetch.assert_not_awaited()
        guarded_write.assert_not_awaited()

    async def test_omits_requires_init_when_upstream_did_not_report_it(
        self, service: ServerServiceV1, server: ExtendedMCPServer, guarded_write: AsyncMock
    ) -> None:
        with patch.object(
            service, "retrieve_from_server", AsyncMock(return_value=_captured([], [], [], {"tools": {}}))
        ):
            await service.fetch_registration_capabilities(server.id, "user-1")

        guarded_write.assert_awaited_once_with(
            server, expected={"updatedAt": server.updatedAt}, force_fields=SYNC_MARKER_FIELDS
        )
        assert "requiresInit" not in server.config

    @pytest.mark.parametrize("transport_type", ["sse", "streamable-http"])
    async def test_builds_real_auth_headers_from_encrypted_config(
        self,
        service: ServerServiceV1,
        server: ExtendedMCPServer,
        guarded_write: AsyncMock,
        transport_type: str,
    ) -> None:
        server.config.update(type=transport_type, headers={"X-Test": "custom-value"})
        server.config = encrypt_auth_fields(server.config)
        encrypted_key = server.config["apiKey"]["key"]
        assert encrypted_key != "test-only"
        result = MCPServerData(
            tools=[{"name": "ignored-tool"}],
            resources=[{"uri": "test://resource"}],
            prompts=[{"name": "summary"}],
            capabilities={"tools": {}},
            requires_init=False,
        )

        with patch(
            "registry.core.mcp_client.get_tools_and_capabilities_from_server", AsyncMock(return_value=result)
        ) as fetch:
            await service.fetch_registration_capabilities(server.id, "user-1")

        fetch.assert_awaited_once_with(
            server.config["url"],
            headers=ANY,
            transport_type=transport_type,
            include_resources=True,
            include_resource_templates=True,
            include_prompts=True,
            server_id=str(server.id),
            era_cache=service.downstream_era_cache,
        )
        headers = fetch.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer test-only"
        assert headers["X-Test"] == "custom-value"
        assert all(isinstance(value, str) for value in headers.values())
        assert set(headers).isdisjoint({"tags", "type", "apiKey", "headers"})
        guarded_write.assert_awaited_once_with(
            server, expected={"updatedAt": server.updatedAt}, force_fields=SYNC_MARKER_FIELDS
        )
        assert json.loads(server.config["capabilities"]) == result.capabilities
        assert server.config["resources"] == result.resources
        assert server.config["prompts"] == result.prompts
        assert server.config["requiresInit"] is False

    @pytest.mark.parametrize(
        "config", [{}, {"oauth": {}}, {"requiresOAuth": True}], ids=["no-url", "oauth", "requires-oauth"]
    )
    async def test_skips_missing_url_and_oauth(
        self,
        service: ServerServiceV1,
        server: ExtendedMCPServer,
        guarded_write: AsyncMock,
        config: dict[str, object],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        server.config = {"url": "https://mcp.example.com/mcp", **config} if config else {}
        with (
            patch.object(service, "retrieve_from_server", new_callable=AsyncMock) as fetch,
            caplog.at_level(_logging.INFO, logger="registry.services.server_service"),
        ):
            await service.fetch_registration_capabilities(server.id, "user-1")

        fetch.assert_not_awaited()
        guarded_write.assert_not_awaited()
        if config:
            assert "Skipping registration capabilities fetch for OAuth server" in caplog.text

    @pytest.mark.parametrize("failure", ["load", "error-tuple", "retrieve", "timeout", "update"])
    async def test_failure_returns_normally(
        self,
        service: ServerServiceV1,
        server: ExtendedMCPServer,
        guarded_write: AsyncMock,
        load: AsyncMock,
        failure: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        if failure == "load":
            load.side_effect = RuntimeError("read failed")
        if failure == "update":
            guarded_write.side_effect = RuntimeError("update failed")

        async def retrieve(_: ExtendedMCPServer, **__: object) -> MCPServerData:
            if failure == "error-tuple":
                return _captured(None, None, None, None, "boom")
            if failure == "retrieve":
                raise RuntimeError("retrieve failed")
            if failure == "timeout":
                raise TimeoutError("upstream timed out")
            return _captured([], [{"uri": "test://resource"}], [{"name": "summary"}], {"tools": {}})

        with (
            patch.object(service, "retrieve_from_server", AsyncMock(side_effect=retrieve)),
            caplog.at_level(_logging.WARNING, logger="registry.services.server_service"),
        ):
            await service.fetch_registration_capabilities(server.id, "user-1")

        assert "Registration capabilities fetch failed" in caplog.text
        if failure == "update":
            guarded_write.assert_awaited_once()
        else:
            guarded_write.assert_not_awaited()

    async def test_skips_write_when_reindex_starts_during_fetch(
        self,
        service: ServerServiceV1,
        server: ExtendedMCPServer,
        guarded_write: AsyncMock,
        reindex_active: list[bool],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        async def retrieve(_: ExtendedMCPServer, **__: object) -> MCPServerData:
            reindex_active[0] = True
            return _captured([], [], [], {"tools": {}})

        with (
            patch.object(service, "retrieve_from_server", AsyncMock(side_effect=retrieve)),
            caplog.at_level(_logging.INFO, logger="registry.services.server_service"),
        ):
            await service.fetch_registration_capabilities(server.id, "user-1")

        guarded_write.assert_not_awaited()
        assert "during an embedding reindex" in caplog.text


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
class TestScheduleRegistrationCapabilities:
    @pytest.fixture
    def server(self) -> ExtendedMCPServer:
        return ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="registration-test",
            config={"url": "https://mcp.example.com/mcp", "capabilities": "{}"},
        )

    async def test_spawns_fetch_with_server_id(self, server: ExtendedMCPServer) -> None:
        tracker = _RunningTracker()
        service = _delete_service(Mock(), tracker)
        with patch.object(service, "fetch_registration_capabilities", new_callable=AsyncMock) as fetch:
            service.schedule_registration_capabilities(server, "user-1")
            await tracker.task

        assert tracker.names == [f"registration-capabilities-server-{server.id}"]
        fetch.assert_awaited_once_with(server.id, "user-1")

    @pytest.mark.parametrize("tracker", [None, "shutting-down"])
    async def test_refused_spawn_is_tolerated(
        self, server: ExtendedMCPServer, tracker: str | None, caplog: pytest.LogCaptureFixture
    ) -> None:
        refusing = BackgroundTaskTracker()
        await refusing.shutdown()
        service = _delete_service(Mock(), refusing if tracker else None)

        with (
            patch.object(service, "retrieve_from_server", new_callable=AsyncMock) as fetch,
            caplog.at_level(_logging.INFO, logger="registry.services.server_service"),
        ):
            service.schedule_registration_capabilities(server, "user-1")

        fetch.assert_not_awaited()
        assert "refresh the server to fetch its capabilities" in caplog.text


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
@pytest.mark.usefixtures("guarded_write")
class TestRefreshServerCapabilities:
    """Test suite for refresh_server_capabilities service method."""

    @pytest.fixture
    def mock_server(self):
        """Create a mock MCP server document."""
        from datetime import UTC, datetime

        server = Mock(spec=ExtendedMCPServer)
        server.id = Mock()
        server.serverName = "test-server"
        server.config = {"title": "Test Server"}
        server.lastError = None
        server.errorMessage = None
        server.lastConnected = None
        server.updatedAt = datetime.now(UTC)
        server.vectorSyncPendingAt = None
        server.vectorContentHash = "old-hash"
        server.numTools = 0
        server.registryDisabledTools = []
        return server

    @pytest.fixture
    def server_service(self):
        """Create a ServerServiceV1 instance with mocked dependencies."""
        from unittest.mock import Mock

        from registry.services.server_service import ServerServiceV1

        # Mock all required dependencies
        mock_user_service = Mock()
        mock_token_service = Mock()
        mock_oauth_service = Mock()
        mock_mcp_server_repo = Mock()

        service = ServerServiceV1(
            user_service=mock_user_service,
            token_service=mock_token_service,
            oauth_service=mock_oauth_service,
            mcp_server_repo=mock_mcp_server_repo,
        )
        return service

    @pytest.mark.parametrize("federation_id", [None, PydanticObjectId()], ids=["native", "federated"])
    async def test_refresh_server_capabilities_success(self, server_service, mock_server, federation_id, guarded_write):
        """Refreshing a reachable server stores its capabilities."""
        from unittest.mock import patch

        mock_server.federationRefId = federation_id
        mock_server.federationMetadata = None
        # Mock get_server_by_id
        with patch.object(server_service, "get_server_by_id", return_value=mock_server):
            # Mock retrieve_tools_and_capabilities_from_server - successful result
            mock_tools = [{"name": "tool1"}, {"name": "tool2"}]
            mock_resources = [{"uri": "file://test.txt"}]
            mock_prompts = [{"name": "prompt1"}]
            mock_capabilities = {"sampling": {}}

            with patch.object(
                server_service,
                "retrieve_tools_and_capabilities_from_server",
                return_value=_captured(
                    mock_tools,
                    mock_resources,
                    mock_prompts,
                    mock_capabilities,
                    resource_templates=[{"uriTemplate": "file://{path}"}],
                ),
            ):
                # Prevent the real vector sync (scheduled post-commit)
                with patch.object(server_service, "schedule_vector_sync"):
                    result = await server_service.refresh_server_capabilities(server_id="test-id", user_id="user-123")

                    assert mock_server.config["resources"] == mock_resources
                    assert mock_server.config["resourceTemplates"] == [{"uriTemplate": "file://{path}"}]
                    assert mock_server.config["prompts"] == mock_prompts

                    # Verify the returned result
                    assert result["status"] == "success"
                    assert result["server"] == mock_server
                    assert "Successfully refreshed capabilities" in result["status_message"]
                    assert "1 resource templates" in result["status_message"]
                    assert result["last_checked"] is not None
                    assert result["response_time_ms"] is None

                    # Verify lastConnected is set
                    assert mock_server.lastConnected is not None

                    # Verify lastError and errorMessage are cleared
                    assert mock_server.lastError is None
                    assert mock_server.errorMessage is None

                    guarded_write.assert_awaited_once_with(
                        mock_server,
                        expected={"updatedAt": mock_server.updatedAt},
                        force_fields=SYNC_MARKER_FIELDS,
                    )

    @pytest.mark.parametrize("guard_hits", [True, False])
    async def test_refresh_server_capabilities_mcp_unreachable(
        self, server_service, mock_server, guarded_write, guard_hits
    ):
        """Failure path when the MCP server is unreachable."""
        from unittest.mock import patch

        guarded_write.return_value = guard_hits
        # Save the initial lastConnected value
        initial_last_connected = mock_server.lastConnected

        # Mock get_server_by_id
        with patch.object(server_service, "get_server_by_id", return_value=mock_server):
            # Mock retrieve_tools_and_capabilities_from_server - failed result
            error_message = "Connection timeout: Failed to connect to MCP server"

            with patch.object(
                server_service,
                "retrieve_tools_and_capabilities_from_server",
                return_value=_captured(None, None, None, None, error_message),
            ):
                # Prevent the real vector sync (scheduled post-commit)
                with patch.object(server_service, "schedule_vector_sync"):
                    result = await server_service.refresh_server_capabilities(server_id="test-id", user_id="user-123")

                    # Verify the returned result
                    assert result["status"] == "failed"
                    assert result["server"] == mock_server
                    assert error_message in result["status_message"]
                    assert result["write_conflicted"] is (not guard_hits)
                    assert result["last_checked"] is not None

                    # Verify lastConnected is not updated (keeps its initial value)
                    assert mock_server.lastConnected == initial_last_connected

                    # Verify lastError is set
                    assert mock_server.lastError is not None

                    # Verify errorMessage is set
                    assert mock_server.errorMessage == error_message

                    guarded_write.assert_awaited_once_with(mock_server, expected={"updatedAt": mock_server.updatedAt})

    @pytest.mark.parametrize("previous_requires_init", [True, False, None], ids=["stateful", "stateless", "unknown"])
    async def test_failed_probe_preserves_requires_init_when_saved(
        self,
        server_service: ServerServiceV1,
        mock_server: Mock,
        guarded_write: AsyncMock,
        previous_requires_init: bool | None,
    ) -> None:
        mock_server.config["url"] = "https://mcp.example.com/mcp"
        if previous_requires_init is not None:
            mock_server.config["requiresInit"] = previous_requires_init
        original_config = dict(mock_server.config)
        probe_result = MCPServerData(None, None, None, None, "Timeout connecting to server")

        with (
            patch.object(server_service, "get_server_by_id", return_value=mock_server),
            patch("registry.services.server_service.build_complete_headers_for_server", AsyncMock(return_value={})),
            patch("registry.core.mcp_client.get_tools_and_capabilities_from_server", return_value=probe_result),
            patch.object(server_service, "schedule_vector_sync") as sync,
        ):
            result = await server_service.refresh_server_capabilities(server_id="test-id", user_id="user-123")

        assert result["status"] == "failed"
        assert mock_server.config == original_config
        guarded_write.assert_awaited_once_with(mock_server, expected={"updatedAt": mock_server.updatedAt})
        sync.assert_not_called()

    @pytest.mark.parametrize("requires_init", [True, False], ids=["stateful", "stateless"])
    async def test_successful_probe_updates_requires_init_when_saved(
        self, server_service: ServerServiceV1, mock_server: Mock, guarded_write: AsyncMock, requires_init: bool
    ) -> None:
        mock_server.config.update({"url": "https://mcp.example.com/mcp", "requiresInit": not requires_init})
        probe_result = MCPServerData([], [], [], {}, requires_init=requires_init)

        with (
            patch.object(server_service, "get_server_by_id", return_value=mock_server),
            patch("registry.services.server_service.build_complete_headers_for_server", AsyncMock(return_value={})),
            patch("registry.core.mcp_client.get_tools_and_capabilities_from_server", return_value=probe_result),
            patch.object(server_service, "schedule_vector_sync"),
        ):
            result = await server_service.refresh_server_capabilities(server_id="test-id", user_id="user-123")

        assert result["status"] == "success"
        assert mock_server.config["requiresInit"] is requires_init
        guarded_write.assert_awaited_once_with(
            mock_server, expected={"updatedAt": mock_server.updatedAt}, force_fields=SYNC_MARKER_FIELDS
        )

    async def test_successful_capture_loses_guard_without_recording_error(
        self, server_service: ServerServiceV1, mock_server: Mock, guarded_write: AsyncMock
    ) -> None:
        guarded_write.return_value = False
        snapshot = mock_server.updatedAt
        with (
            patch.object(server_service, "get_server_by_id", return_value=mock_server),
            patch.object(
                server_service, "retrieve_tools_and_capabilities_from_server", return_value=_captured([], [], [], {})
            ),
            patch.object(server_service, "schedule_vector_sync") as sync,
            pytest.raises(ConcurrentModificationException),
        ):
            await server_service.refresh_server_capabilities("srv-1", user_id="user-1")

        guarded_write.assert_awaited_once_with(
            mock_server, expected={"updatedAt": snapshot}, force_fields=SYNC_MARKER_FIELDS
        )
        assert mock_server.lastError is None
        assert mock_server.errorMessage is None
        sync.assert_not_called()

    async def test_refresh_server_capabilities_invalid_server_id(self, server_service):
        """An invalid server_id raises ValueError."""
        from unittest.mock import patch

        # Mock get_server_by_id to return None
        with patch.object(server_service, "get_server_by_id", return_value=None):
            with pytest.raises(ValueError, match="Server not found"):
                await server_service.refresh_server_capabilities(server_id="invalid-id", user_id="user-123")

    async def test_refresh_server_capabilities_triggers_weaviate_sync(self, server_service, mock_server):
        """A successful refresh triggers a Weaviate sync."""
        from unittest.mock import patch

        # Mock get_server_by_id
        with patch.object(server_service, "get_server_by_id", return_value=mock_server):
            # Mock retrieve_tools_and_capabilities_from_server - successful result
            mock_tools = [{"name": "tool1"}]

            with patch.object(
                server_service,
                "retrieve_tools_and_capabilities_from_server",
                return_value=_captured(mock_tools, [], [], {}),
            ):
                # Mock schedule_vector_sync and verify the call
                with patch.object(server_service, "schedule_vector_sync") as mock_sync:
                    await server_service.refresh_server_capabilities(server_id="test-id", user_id="user-123")

                    # Verify the Weaviate sync is triggered with this server's plan
                    mock_sync.assert_called_once()
                    plan = mock_sync.call_args.args[0]
                    assert plan.doc is mock_server
                    assert mock_server.vectorSyncPendingAt is not None

    async def test_refresh_server_capabilities_updates_tool_count(self, server_service, mock_server):
        """Refreshing updates the tool count."""
        from unittest.mock import patch

        # Mock get_server_by_id
        with patch.object(server_service, "get_server_by_id", return_value=mock_server):
            # Mock retrieve_tools_and_capabilities_from_server - returns 3 tools
            mock_tools = [{"name": "tool1"}, {"name": "tool2"}, {"name": "tool3"}]

            with patch.object(
                server_service,
                "retrieve_tools_and_capabilities_from_server",
                return_value=_captured(mock_tools, [], [], {}),
            ):
                # Prevent the real vector sync (scheduled post-commit)
                with patch.object(server_service, "schedule_vector_sync"):
                    await server_service.refresh_server_capabilities(server_id="test-id", user_id="user-123")

                    # Verify numTools is updated
                    assert mock_server.numTools == 3

                    # Verify the tool information is in config
                    assert "toolFunctions" in mock_server.config
                    assert len(mock_server.config["toolFunctions"]) == 3

    async def test_refresh_server_capabilities_zero_tools_clears_stale_state(self, server_service, mock_server):
        """A successful refresh with tool_list=[] (server now serves no tools) must still clear
        stale toolFunctions/numTools/tools and prune registryDisabledTools to [] — tool_list=[] is
        a legitimate success result, distinct from the tool_list is None failure case."""
        from unittest.mock import patch

        mock_server.config = {
            "title": "Test Server",
            "toolFunctions": {"old_tool_mcp_test": {"mcpToolName": "old_tool"}},
            "tools": "old_tool",
        }
        mock_server.numTools = 1
        mock_server.registryDisabledTools = ["old_tool"]

        with patch.object(server_service, "get_server_by_id", return_value=mock_server):
            with patch.object(
                server_service,
                "retrieve_tools_and_capabilities_from_server",
                return_value=_captured([], [], [], {}),
            ):
                with patch.object(server_service, "schedule_vector_sync"):
                    result = await server_service.refresh_server_capabilities(server_id="test-id", user_id="user-123")

        assert result["status"] == "success"
        assert mock_server.config["toolFunctions"] == {}
        assert mock_server.config["tools"] == ""
        assert mock_server.numTools == 0
        assert mock_server.registryDisabledTools == []


@pytest.mark.unit
@pytest.mark.servers
class TestConfigBuilders:
    """Test suite for config builder helpers."""

    def test_build_config_from_request_includes_headers(self):
        """Ensure headers from create request are stored in config."""
        from registry.schemas.server_api_schemas import ServerCreateRequest
        from registry.services.server_service import _build_config_from_request

        data = ServerCreateRequest(title="Test Server", path="/test", headers={"X-Test": "1"})

        config = _build_config_from_request(data, server_name="Test Server")

        assert config["headers"] == {"X-Test": "1"}

    def test_update_config_from_request_includes_headers(self):
        """Ensure headers from update request are stored in config."""
        from registry.schemas.server_api_schemas import ServerUpdateRequest
        from registry.services.server_service import _update_config_from_request

        data = ServerUpdateRequest(headers={"X-New": "2"})

        updated = _update_config_from_request({}, data, server_name="Test Server")

        assert updated["headers"] == {"X-New": "2"}

    def test_update_oauth_to_dcr_removes_oauth_config(self):
        """Test updating from OAuth to DCR (oauth=None) removes oauth object from config."""
        from registry.schemas.server_api_schemas import ServerUpdateRequest
        from registry.services.server_service import _update_config_from_request

        # Start with existing OAuth configuration
        existing_config = {
            "title": "Test Server",
            "url": "https://test.example.com",
            "oauth": {
                "authorization_url": "https://oauth.example.com/authorize",
                "token_url": "https://oauth.example.com/token",
                "client_id": "test-client",
                "scope": "read write",
            },
        }

        # Update to DCR (oauth=None)
        data = ServerUpdateRequest(oauth=None)

        updated = _update_config_from_request(existing_config, data, server_name="Test Server")

        # OAuth should be removed from config
        assert "oauth" not in updated
        # Other fields should remain unchanged
        assert updated["title"] == "Test Server"
        assert updated["url"] == "https://test.example.com"

    def test_update_oauth_to_apikey_removes_oauth_adds_apikey(self):
        """Test updating from OAuth to apiKey replaces oauth with apiKey."""
        from registry.schemas.server_api_schemas import ServerUpdateRequest
        from registry.services.server_service import _update_config_from_request

        # Start with existing OAuth configuration
        existing_config = {
            "title": "Test Server",
            "url": "https://test.example.com",
            "oauth": {
                "authorization_url": "https://oauth.example.com/authorize",
                "token_url": "https://oauth.example.com/token",
            },
        }

        # Update to apiKey
        data = ServerUpdateRequest(apiKey={"key": "test-api-key", "authorization_type": "bearer"})

        updated = _update_config_from_request(existing_config, data, server_name="Test Server")

        # OAuth should be removed, apiKey should be added
        assert "oauth" not in updated
        assert "apiKey" in updated
        assert updated["apiKey"]["key"] == "test-api-key"
        assert updated["apiKey"]["authorization_type"] == "bearer"

    def test_update_apikey_to_dcr_removes_apikey(self):
        """Test updating from apiKey to DCR (apiKey=None) removes apiKey object."""
        from registry.schemas.server_api_schemas import ServerUpdateRequest
        from registry.services.server_service import _update_config_from_request

        # Start with existing apiKey configuration
        existing_config = {
            "title": "Test Server",
            "url": "https://test.example.com",
            "apiKey": {"key": "existing-key", "authorization_type": "bearer"},
        }

        # Update to DCR (apiKey=None)
        data = ServerUpdateRequest(apiKey=None)

        updated = _update_config_from_request(existing_config, data, server_name="Test Server")

        # apiKey should be removed from config
        assert "apiKey" not in updated
        # Other fields should remain unchanged
        assert updated["title"] == "Test Server"
        assert updated["url"] == "https://test.example.com"

    def test_build_config_converts_apikey_to_snake_case(self):
        """Create stores apiKey sub-fields in snake_case, with no camelCase keys left."""
        from registry.schemas.server_api_schemas import ServerCreateRequest
        from registry.services.server_service import _build_config_from_request

        data = ServerCreateRequest(
            title="Test Server",
            path="/test",
            apiKey={
                "source": "admin",
                "authorizationType": "custom",
                "customHeader": "Authorization",
                "key": "ApiKey x",
            },
        )

        config = _build_config_from_request(data, server_name="Test Server")

        assert config["apiKey"] == {
            "source": "admin",
            "authorization_type": "custom",
            "custom_header": "Authorization",
            "key": "ApiKey x",
        }
        assert "authorizationType" not in config["apiKey"]
        assert "customHeader" not in config["apiKey"]

    def test_update_apikey_converts_camel_case_before_merge(self):
        """Update converts incoming camelCase before merging, overwriting stale snake_case keys."""
        from registry.schemas.server_api_schemas import ServerUpdateRequest
        from registry.services.server_service import _update_config_from_request

        # Stored record is snake_case with an encrypted key and no key in the incoming update.
        existing_config = {
            "apiKey": {"source": "admin", "authorization_type": "bearer", "key": "enc-key"},
        }

        data = ServerUpdateRequest(
            apiKey={"source": "admin", "authorizationType": "custom", "customHeader": "Authorization"}
        )

        updated = _update_config_from_request(existing_config, data, server_name="Test Server")

        assert updated["apiKey"] == {
            "source": "admin",
            "authorization_type": "custom",
            "custom_header": "Authorization",
            "key": "enc-key",
        }
        assert "authorizationType" not in updated["apiKey"]
        assert "customHeader" not in updated["apiKey"]

    def test_update_apikey_drops_legacy_camelcase_from_stored_record(self):
        """A legacy camelCase stored record leaves no camelCase leftover after update."""
        from registry.schemas.server_api_schemas import ServerUpdateRequest
        from registry.services.server_service import _update_config_from_request

        # Stored record is still in legacy camelCase (never migrated).
        existing_config = {
            "apiKey": {"source": "admin", "authorizationType": "bearer", "key": "enc-key"},
        }

        data = ServerUpdateRequest(apiKey={"authorizationType": "custom", "customHeader": "Authorization"})

        updated = _update_config_from_request(existing_config, data, server_name="Test Server")

        assert updated["apiKey"] == {
            "source": "admin",
            "authorization_type": "custom",
            "custom_header": "Authorization",
            "key": "enc-key",
        }
        # No camelCase key survives the merge.
        assert "authorizationType" not in updated["apiKey"]
        assert "customHeader" not in updated["apiKey"]

    def test_update_oauth_merge_preserves_existing_fields(self):
        """Test updating OAuth config merges with existing OAuth fields."""
        from registry.schemas.server_api_schemas import ServerUpdateRequest
        from registry.services.server_service import _update_config_from_request

        # Start with existing OAuth configuration
        existing_config = {
            "oauth": {
                "authorization_url": "https://oauth.example.com/authorize",
                "token_url": "https://oauth.example.com/token",
                "client_id": "old-client-id",
                "scope": "read write",
            }
        }

        # Partial update (only client_id)
        data = ServerUpdateRequest(oauth={"client_id": "new-client-id"})

        updated = _update_config_from_request(existing_config, data, server_name="Test Server")

        # Should merge: client_id updated, other fields preserved
        assert updated["oauth"]["client_id"] == "new-client-id"
        assert updated["oauth"]["authorization_url"] == "https://oauth.example.com/authorize"
        assert updated["oauth"]["token_url"] == "https://oauth.example.com/token"
        assert updated["oauth"]["scope"] == "read write"


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.health
class TestHealthCheckEndpointUrlConstruction:
    """Test suite for health check endpoint URL construction.

    These tests verify that the health check correctly strips trailing slashes
    and uses the URL as-is without appending any path segments.
    """

    @pytest.fixture
    def mock_mcp_server(self):
        """Create a mock MCP server document."""

        server = Mock(spec=ExtendedMCPServer)
        server.serverName = "test-server"
        return server

    @pytest.fixture
    def mock_init_result(self):
        """Create a valid MCP InitializeResult for health check tests."""
        mock_result = Mock()
        mock_result.protocol_version = "2024-11-05"
        mock_result.server_info = Mock()
        mock_result.server_info.name = "test-server"
        return mock_result


@pytest.mark.asyncio
async def test_list_servers_enabled_only_filters_config_enabled():
    """enabled_only=True must filter on {config.enabled: True} (config.enabled is the source of truth)."""
    service = ServerServiceV1(
        user_service=Mock(),
        token_service=Mock(),
        oauth_service=Mock(),
        mcp_server_repo=Mock(),
    )
    with patch("registry.services.server_service.ExtendedMCPServer") as MockServer:
        MockServer.find.return_value.count = AsyncMock(return_value=0)
        MockServer.find.return_value.sort.return_value.skip.return_value.limit.return_value.to_list = AsyncMock(
            return_value=[]
        )

        await service.list_servers(enabled_only=True)

        query_filter = MockServer.find.call_args.args[0]
        assert query_filter == {"config.enabled": True}


@pytest.mark.asyncio
async def test_list_servers_without_enabled_only_has_no_status_filter():
    """Default (enabled_only=False) must not constrain on status or enabled."""
    service = ServerServiceV1(
        user_service=Mock(),
        token_service=Mock(),
        oauth_service=Mock(),
        mcp_server_repo=Mock(),
    )
    with patch("registry.services.server_service.ExtendedMCPServer") as MockServer:
        MockServer.find.return_value.count = AsyncMock(return_value=0)
        MockServer.find.return_value.sort.return_value.skip.return_value.limit.return_value.to_list = AsyncMock(
            return_value=[]
        )

        await service.list_servers()

        query_filter = MockServer.find.call_args.args[0]
        assert query_filter == {}


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
class TestCreateServerNormalizedServerName:
    """create_server must compute and persist normalizedServerName (AS-1855)."""

    def _make_service(self):
        from beanie import PydanticObjectId

        service = ServerServiceV1(
            user_service=Mock(),
            token_service=Mock(),
            oauth_service=Mock(),
            mcp_server_repo=Mock(),
        )
        service.user_service.get_user_by_user_id = AsyncMock(return_value=Mock(id=PydanticObjectId()))
        return service

    async def test_sets_normalized_server_name_on_construction(self):
        from registry.schemas.server_api_schemas import ServerCreateRequest

        service = self._make_service()
        data = ServerCreateRequest(title="Example Server!!", path="/example")

        with patch("registry.services.server_service.ExtendedMCPServer") as MockServer:
            MockServer.find.return_value.to_list = AsyncMock(return_value=[])
            MockServer.find_one = AsyncMock(return_value=None)
            MockServer.return_value.insert = AsyncMock()

            await service.create_server(data=data, user_id="user-1")

            _, kwargs = MockServer.call_args
            assert kwargs["serverName"] == "example-server"
            assert kwargs["normalizedServerName"] == "example-server"

    async def test_duplicate_check_matches_on_either_server_name_or_normalized_name(self):
        """The lookup query must OR serverName and normalizedServerName together."""
        from registry.schemas.server_api_schemas import ServerCreateRequest

        service = self._make_service()
        data = ServerCreateRequest(title="Example Server", path="/example")

        with patch("registry.services.server_service.ExtendedMCPServer") as MockServer:
            MockServer.find.return_value.to_list = AsyncMock(return_value=[])
            MockServer.find_one = AsyncMock(return_value=None)
            MockServer.return_value.insert = AsyncMock()

            await service.create_server(data=data, user_id="user-1")

            query_filter = MockServer.find_one.call_args.args[0]
            assert query_filter == {
                "$or": [{"serverName": "example-server"}, {"normalizedServerName": "example-server"}]
            }

    async def test_rejects_normalized_name_collision_even_when_raw_server_names_differ(self):
        """A new slug-based server_name must be rejected if it collides on normalizedServerName
        with an existing document whose raw serverName differs (e.g. it predates normalization
        or used unsafe characters that normalize to the new slug)."""
        from registry.schemas.server_api_schemas import ServerCreateRequest

        service = self._make_service()
        data = ServerCreateRequest(title="Weird Server", path="/weird")

        existing_conflict = Mock(serverName="Weird/Server", normalizedServerName="weird-server")

        with patch("registry.services.server_service.ExtendedMCPServer") as MockServer:
            MockServer.find.return_value.to_list = AsyncMock(return_value=[])
            MockServer.find_one = AsyncMock(return_value=existing_conflict)

            with pytest.raises(ValueError, match="already exists"):
                await service.create_server(data=data, user_id="user-1")

    @pytest.mark.parametrize("outcome", ["written", "missing", "error"])
    async def test_post_registration_write_does_not_fetch_or_delete(
        self, outcome: str, guarded_write: AsyncMock
    ) -> None:
        service = self._make_service()
        data = ServerCreateRequest(title="Example Server", path="/example", url="https://mcp.example.com/mcp")
        session = Mock()
        error = RuntimeError("write failed")
        if outcome == "error":
            guarded_write.side_effect = error
        else:
            guarded_write.return_value = outcome == "written"

        with (
            patch("registry.services.server_service.validate_egress_url", AsyncMock()),
            patch("registry.services.server_service.ExtendedMCPServer") as MockServer,
            patch("registry.core.mcp_client.perform_health_check", AsyncMock(return_value=(True, "healthy", 1, None))),
            patch("registry.core.mcp_client.get_tools_and_capabilities_from_server", new_callable=AsyncMock) as fetch,
        ):
            MockServer.find.return_value.to_list = AsyncMock(return_value=[])
            MockServer.find_one = AsyncMock(return_value=None)
            server = MockServer.return_value
            server.config = {"url": data.url, "capabilities": "{}"}
            server.insert = AsyncMock()
            server.delete = AsyncMock()

            if outcome == "error":
                with pytest.raises(RuntimeError) as exc_info:
                    await service.create_server(data=data, user_id="user-1", session=session)
                assert exc_info.value is error
            elif outcome == "missing":
                with pytest.raises(RuntimeError, match="Server inserted in this transaction is missing"):
                    await service.create_server(data=data, user_id="user-1", session=session)
            else:
                result = await service.create_server(data=data, user_id="user-1", session=session)
                assert result is server
                assert server.config["capabilities"] == "{}"
                assert server.config["toolFunctions"] == {}
                assert server.config["tools"] == ""
                assert server.numTools == 0

            guarded_write.assert_awaited_once_with(server, expected={}, session=session)
            server.delete.assert_not_awaited()
            fetch.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
class TestReindexGate:
    """create_server/update_server must refuse to write while a reindex is active."""

    def _make_service(self, *, reindex_active: bool):
        from types import SimpleNamespace

        return ServerServiceV1(
            user_service=Mock(),
            token_service=Mock(),
            oauth_service=Mock(),
            mcp_server_repo=Mock(),
            embedding_maintenance_watcher=SimpleNamespace(is_active=lambda: reindex_active),
        )

    async def test_create_server_raises_before_any_mongo_read_or_write(self):

        service = self._make_service(reindex_active=True)
        data = ServerCreateRequest(title="Gated Server", path="/gated")

        with patch("registry.services.server_service.ExtendedMCPServer") as MockServer:
            with pytest.raises(EmbeddingReindexInProgressException):
                await service.create_server(data=data, user_id="user-1")
            MockServer.find.assert_not_called()

    async def test_update_server_raises_before_lookup(self):

        service = self._make_service(reindex_active=True)
        service.get_server_by_id = AsyncMock()

        with pytest.raises(EmbeddingReindexInProgressException):
            await service.update_server(server_id="srv-gated", data=ServerUpdateRequest(), can_change_endpoints=True)
        service.get_server_by_id.assert_not_called()

    async def test_delete_server_raises_before_lookup(self):
        service = self._make_service(reindex_active=True)

        with patch("registry.services.server_service.ExtendedMCPServer") as MockServer:
            with pytest.raises(EmbeddingReindexInProgressException):
                await service.delete_server(server_id="srv-gated")
            MockServer.get.assert_not_called()

    async def test_toggle_server_raises_before_lookup(self):
        service = self._make_service(reindex_active=True)
        service.get_server_by_id = AsyncMock()

        with pytest.raises(EmbeddingReindexInProgressException):
            await service.toggle_server_status(server_id="srv-gated", enabled=False)
        service.get_server_by_id.assert_not_called()

    async def test_refresh_server_raises_before_lookup(self):
        service = self._make_service(reindex_active=True)
        service.get_server_by_id = AsyncMock()

        with pytest.raises(EmbeddingReindexInProgressException):
            await service.refresh_server_capabilities(server_id="srv-gated")
        service.get_server_by_id.assert_not_called()

    async def test_update_disabled_tools_raises_before_lookup(self):
        service = self._make_service(reindex_active=True)
        service.get_server_by_id = AsyncMock()

        with pytest.raises(EmbeddingReindexInProgressException):
            await service.update_disabled_tools(server_id="srv-gated", disabled_tools=["t1"])
        service.get_server_by_id.assert_not_called()

    async def test_inactive_gate_does_not_block(self):

        service = self._make_service(reindex_active=False)
        service.get_server_by_id = AsyncMock(return_value=None)

        # Gate off -> proceeds to the normal "not found" path instead of raising the gate error.
        with pytest.raises(ValueError, match="not found"):
            await service.update_server(server_id="srv-gated", data=ServerUpdateRequest(), can_change_endpoints=True)


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
@pytest.mark.usefixtures("guarded_write")
class TestUpdateDisabledTools:
    """Test suite for update_disabled_tools and refresh-time pruning."""

    def _make_service(self):
        mock_repo = Mock()
        mock_repo.sync_tools_enabled = AsyncMock()
        service = ServerServiceV1(
            user_service=Mock(),
            token_service=Mock(),
            oauth_service=Mock(),
            mcp_server_repo=mock_repo,
        )
        return service, mock_repo

    def _make_server(self, disabled=None):
        from datetime import UTC, datetime

        server = Mock(spec=ExtendedMCPServer)
        server.id = "srv-1"
        server.serverName = "test-server"
        server.config = {
            "toolFunctions": {
                "read_file_mcp_test": {"mcpToolName": "read_file"},
                "write_file_mcp_test": {"mcpToolName": "write_file"},
                "delete_file_mcp_test": {"mcpToolName": "delete_file"},
            }
        }
        server.vectorSyncPendingAt = None
        server.registryDisabledTools = disabled if disabled is not None else []
        server.vectorContentHash = "old"
        server.updatedAt = datetime.now(UTC)
        return server

    @pytest.mark.parametrize("federation_id", [None, PydanticObjectId()], ids=["native", "federated"])
    async def test_drops_unknown_tool_names(self, federation_id, guarded_write):
        """Submitted names that are not current tools are silently dropped, not persisted."""
        service, _ = self._make_service()
        server = self._make_server()
        server.federationRefId = federation_id
        server.federationMetadata = None

        with patch.object(service, "get_server_by_id", return_value=server):
            with patch.object(service, "_schedule_tool_enabled_sync") as mock_schedule:
                result = await service.update_disabled_tools("srv-1", ["read_file", "ghost_tool"])

        assert result.registryDisabledTools == ["read_file"]  # ghost_tool dropped, sorted
        guarded_write.assert_awaited_once_with(
            server, expected={"updatedAt": server.updatedAt}, force_fields=SYNC_MARKER_FIELDS
        )
        # Only the real newly-disabled tool is scheduled for the Weaviate push; the marker is set first.
        mock_schedule.assert_called_once_with(ANY, {"read_file"}, set())
        assert mock_schedule.call_args.args[0].full_resync is False
        assert server.vectorSyncPendingAt is not None

    async def test_schedules_flip_sets_for_weaviate_push(self):
        """update_disabled_tools schedules the flipped new/previous sets, not the server's whole tool set."""
        service, _ = self._make_service()
        server = self._make_server(disabled=["read_file"])

        with patch.object(service, "get_server_by_id", return_value=server):
            with patch.object(service, "_schedule_tool_enabled_sync") as mock_schedule:
                # read_file re-enabled (removed), write_file newly disabled.
                await service.update_disabled_tools("srv-1", ["write_file"])

        assert server.registryDisabledTools == ["write_file"]
        mock_schedule.assert_called_once_with(ANY, {"write_file"}, {"read_file"})

    async def test_noop_when_unchanged_skips_write_and_weaviate(self, guarded_write):
        """Submitting the same effective list is an idempotent no-op."""
        service, _ = self._make_service()
        server = self._make_server(disabled=["read_file"])

        with patch.object(service, "get_server_by_id", return_value=server):
            with patch.object(service, "_schedule_tool_enabled_sync") as mock_schedule:
                await service.update_disabled_tools("srv-1", ["read_file"])

        guarded_write.assert_not_awaited()
        mock_schedule.assert_not_called()

    @pytest.mark.parametrize("pending", [False, True])
    async def test_tool_delta_preserves_prior_pending_work(self, pending):
        service, _ = self._make_service()
        server = self._make_server(disabled=["read_file"])
        server.vectorSyncPendingAt = datetime.now(UTC) if pending else None
        server.vectorSyncAttempts = 4
        with (
            patch.object(service, "get_server_by_id", return_value=server),
            patch.object(service, "schedule_vector_sync") as schedule,
        ):
            await service.update_disabled_tools("srv-1", ["write_file"])
        plan = schedule.call_args.args[0]
        assert plan.full_resync is pending
        assert plan.tool_updates == ((("write_file",), False), (("read_file",), True))
        assert server.vectorSyncAttempts == 0
        assert plan.marker == server.vectorSyncPendingAt

    async def test_changed_content_hash_rebuilds_vectors_after_tool_toggle(self, guarded_write: AsyncMock) -> None:
        service, _ = self._make_service()
        server = self._make_server()

        def write(doc: ExtendedMCPServer, **_: object) -> bool:
            doc.vectorContentHash = "updated-after-tool-change"
            return True

        guarded_write.side_effect = write
        with (
            patch.object(service, "get_server_by_id", return_value=server),
            patch.object(service, "schedule_vector_sync") as schedule,
        ):
            await service.update_disabled_tools("srv-1", ["read_file"])

        (plan,) = schedule.call_args.args
        assert plan.full_resync is True

    async def test_a_guard_miss_does_not_schedule_tool_updates(self, guarded_write: AsyncMock) -> None:
        service, _ = self._make_service()
        server = self._make_server()
        guarded_write.return_value = False
        with (
            patch.object(service, "get_server_by_id", return_value=server),
            patch.object(service, "_schedule_tool_enabled_sync") as schedule,
            pytest.raises(ConcurrentModificationException),
        ):
            await service.update_disabled_tools("srv-1", ["read_file"])

        guarded_write.assert_awaited_once_with(
            server, expected={"updatedAt": server.updatedAt}, force_fields=SYNC_MARKER_FIELDS
        )
        schedule.assert_not_called()

    async def test_server_not_found_raises(self):
        service, _ = self._make_service()
        with patch.object(service, "get_server_by_id", return_value=None):
            with pytest.raises(ValueError, match="not found"):
                await service.update_disabled_tools("missing", ["x"])

    async def test_refresh_prunes_stale_disabled_names(self):
        """A capabilities refresh drops disabled names that no longer exist downstream."""
        from datetime import UTC, datetime

        service, _ = self._make_service()
        server = Mock(spec=ExtendedMCPServer)
        server.id = "srv-1"
        server.serverName = "test-server"
        server.config = {}
        server.registryDisabledTools = ["read_file", "delete_file"]  # delete_file removed downstream
        server.lastError = None
        server.errorMessage = None
        server.lastConnected = None
        server.updatedAt = datetime.now(UTC)
        server.vectorSyncPendingAt = None
        server.vectorContentHash = "old-hash"
        server.numTools = 0

        with patch.object(service, "get_server_by_id", return_value=server):
            with patch.object(
                service,
                "retrieve_tools_and_capabilities_from_server",
                return_value=_captured([{"name": "read_file"}], [], [], {"sampling": {}}),
            ):
                with patch.object(service, "schedule_vector_sync"):
                    result = await service.refresh_server_capabilities(server_id="srv-1", user_id="u1")

        assert result["status"] == "success"
        assert server.registryDisabledTools == ["read_file"]  # delete_file pruned


class TestOAuthReAuthRequired:
    """Enable/refresh must not orphan an OAuth flow and must surface a typed re-auth error."""

    def _make_service(self) -> ServerServiceV1:
        return ServerServiceV1(
            user_service=Mock(),
            token_service=Mock(),
            oauth_service=Mock(),
            mcp_server_repo=Mock(),
        )

    def _oauth_server(self) -> Mock:

        server = Mock(spec=ExtendedMCPServer)
        server.id = "srv-1"
        server.serverName = "google-workspace"
        server.config = {"url": "https://mcp.example.com/mcp", "oauth": {"client_id": "abc"}, "enabled": False}
        server.lastError = None
        server.errorMessage = None
        server.updatedAt = datetime.now(UTC)
        return server

    async def test_retrieve_from_server_runs_non_interactively_and_raises(self):
        from registry_pkgs.oauth.errors import OAuthReAuthRequiredError

        service = self._make_service()
        server = self._oauth_server()
        build = AsyncMock(side_effect=OAuthReAuthRequiredError("re-auth", server_name="google-workspace"))

        with (
            patch("registry.services.server_service.build_complete_headers_for_server", build),
            patch("registry.core.mcp_client.get_tools_and_capabilities_from_server") as fetch,
        ):
            with pytest.raises(OAuthReAuthRequiredError) as exc_info:
                await service.retrieve_from_server(server, user_id="user-1")

        assert exc_info.value.auth_url is None
        assert build.await_args.kwargs["interactive"] is False
        fetch.assert_not_called()

    async def test_toggle_enable_reraises_oauth_without_writing(self, guarded_write):
        from registry_pkgs.oauth.errors import OAuthReAuthRequiredError

        service = self._make_service()
        server = self._oauth_server()
        service.get_server_by_id = AsyncMock(return_value=server)
        error = OAuthReAuthRequiredError("re-auth", server_name="google-workspace")

        with (
            patch.object(service, "retrieve_from_server", AsyncMock(side_effect=error)),
            patch.object(service, "schedule_vector_sync") as sync,
        ):
            with pytest.raises(OAuthReAuthRequiredError) as exc_info:
                await service.toggle_server_status(server_id="srv-1", enabled=True, user_id="user-1")

        assert exc_info.value is error
        assert server.config["enabled"] is False
        guarded_write.assert_not_awaited()
        sync.assert_not_called()

    @pytest.mark.parametrize("already_enabled", [True, False])
    async def test_failed_enable_keeps_previous_status_without_writing(
        self, already_enabled: bool, guarded_write: AsyncMock
    ) -> None:
        service = self._make_service()
        server = self._oauth_server()
        server.config["enabled"] = already_enabled
        server.config["requiresInit"] = True
        original_config = dict(server.config)
        service.get_server_by_id = AsyncMock(return_value=server)
        probe_result = MCPServerData(None, None, None, None, "Connection refused")

        with (
            patch("registry.services.server_service.build_complete_headers_for_server", AsyncMock(return_value={})),
            patch("registry.core.mcp_client.get_tools_and_capabilities_from_server", return_value=probe_result),
        ):
            with pytest.raises(ValueError, match="Failed to fetch tools from server"):
                await service.toggle_server_status(server_id="srv-1", enabled=True, user_id="user-1")

        assert server.config == original_config
        guarded_write.assert_not_awaited()

    async def test_refresh_leaves_server_error_fields_untouched_and_does_not_write(self, guarded_write):
        from registry_pkgs.oauth.errors import OAuthReAuthRequiredError

        service = self._make_service()
        server = self._oauth_server()
        server.lastError = "previous"
        server.errorMessage = "previous message"
        service.get_server_by_id = AsyncMock(return_value=server)
        build = AsyncMock(side_effect=OAuthReAuthRequiredError("re-auth", server_name="google-workspace"))

        with (
            patch("registry.services.server_service.build_complete_headers_for_server", build),
            patch.object(service, "schedule_vector_sync") as sync,
        ):
            with pytest.raises(OAuthReAuthRequiredError):
                await service.refresh_server_capabilities(server_id="srv-1", user_id="user-1")

        assert server.lastError == "previous"
        assert server.errorMessage == "previous message"
        guarded_write.assert_not_awaited()
        sync.assert_not_called()


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
class TestRegistryOAuthLifecycleOnUpdate:
    """Server create/update no longer run OAuth discovery; a URL change or OAuth removal unsets
    registryOAuth, which save() can't touch (AS-1929)."""

    def _make_service(self):
        from types import SimpleNamespace

        return ServerServiceV1(
            user_service=Mock(),
            token_service=Mock(),
            oauth_service=Mock(),
            mcp_server_repo=Mock(),
            embedding_maintenance_watcher=SimpleNamespace(is_active=lambda: False),
        )

    def _make_server(self, config):
        from beanie import PydanticObjectId

        return ExtendedMCPServer.model_construct(
            id=PydanticObjectId("65f000000000000000000001"),
            serverName="atlassian",
            path="/atlassian",
            tags=[],
            config=config,
            vectorContentHash=None,
            numTools=0,
        )

    async def _update(
        self, server: ExtendedMCPServer, data: ServerUpdateRequest
    ) -> tuple[AsyncMock, list[dict[str, object]]]:
        service = self._make_service()
        service.get_server_by_id = AsyncMock(return_value=server)
        service.schedule_vector_sync = Mock()  # update_server returns a plan; route schedules it
        collection = Mock()
        collection.update_one = AsyncMock()
        saved_configs: list[dict[str, object]] = []

        def record_config(doc: ExtendedMCPServer, **_: object) -> bool:
            saved_configs.append(dict(doc.config))
            return True

        with (
            patch("registry.services.server_service.validate_egress_url", AsyncMock()),
            patch("registry.services.server_service.guarded_set", AsyncMock(side_effect=record_config)) as write,
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
        ):
            await service.update_server(server_id=str(server.id), data=data, can_change_endpoints=True)
        write.assert_awaited_once_with(
            server,
            expected={"updatedAt": server.updatedAt},
            force_fields=("vectorSyncPendingAt", "vectorSyncAttempts"),
            session=None,
        )
        return collection.update_one, saved_configs

    async def test_patch_guard_miss_leaves_oauth_intact(self, guarded_write: AsyncMock) -> None:
        service = self._make_service()
        server = self._make_server({"url": "https://mcp.example.com/v1"})
        server.updatedAt = datetime.now(UTC)
        session = Mock()
        guarded_write.return_value = False
        with (
            patch("registry.services.server_service.validate_egress_url", AsyncMock()),
            patch.object(service, "get_server_by_id", return_value=server),
            patch.object(ExtendedMCPServer, "get_pymongo_collection") as collection,
            pytest.raises(ConcurrentModificationException),
        ):
            await service.update_server(
                str(server.id),
                ServerUpdateRequest(url="https://mcp.example.com/v2"),
                session=session,
                can_change_endpoints=True,
            )

        guarded_write.assert_awaited_once_with(
            server,
            expected={"updatedAt": server.updatedAt},
            force_fields=("vectorSyncPendingAt", "vectorSyncAttempts"),
            session=session,
        )
        collection.assert_not_called()

    async def test_url_change_unsets_registry_oauth(self):
        server = self._make_server({"url": "https://mcp.atlassian.com/v1/sse", "requiresOAuth": True})

        update_one, _ = await self._update(server, ServerUpdateRequest(url="https://mcp.atlassian.com/v2/mcp"))

        update_one.assert_awaited_once_with({"_id": server.id}, {"$unset": {"registryOAuth": ""}}, session=None)
        assert "oauthMetadata" not in server.config

    async def test_removing_oauth_unsets_registry_oauth(self):
        server = self._make_server({"url": "https://mcp.example.com/mcp", "requiresOAuth": True})

        update_one, _ = await self._update(server, ServerUpdateRequest(requiresOauth=False))

        update_one.assert_awaited_once()

    async def test_unrelated_edit_keeps_registry_oauth(self):
        server = self._make_server({"url": "https://mcp.example.com/mcp", "requiresOAuth": True})

        update_one, _ = await self._update(server, ServerUpdateRequest(title="Renamed"))

        update_one.assert_not_awaited()

    @pytest.mark.parametrize(
        "data",
        [ServerUpdateRequest(url="https://other.example.com/mcp"), ServerUpdateRequest(type="sse")],
        ids=["url", "type"],
    )
    async def test_endpoint_change_clears_requires_init(self, data: ServerUpdateRequest) -> None:
        server = self._make_server(
            {"url": "https://mcp.example.com/mcp", "type": "streamable-http", "requiresInit": False}
        )

        _, saved_configs = await self._update(server, data)

        (saved_config,) = saved_configs
        assert "requiresInit" not in saved_config
        assert "requiresInit" not in server.config

    @pytest.mark.parametrize(
        "data",
        [
            ServerUpdateRequest(title="Renamed"),
            ServerUpdateRequest(apiKey={"key": "test-api-key", "authorizationType": "bearer"}),
            ServerUpdateRequest(headers={"X-Test": "updated"}),
            ServerUpdateRequest(oauth={"scope": "read"}),
            ServerUpdateRequest(url="https://mcp.example.com/mcp", type="streamable-http"),
        ],
        ids=["title", "api-key", "headers", "oauth", "same-endpoint"],
    )
    async def test_unchanged_endpoint_keeps_requires_init(self, data: ServerUpdateRequest) -> None:
        server = self._make_server(
            {"url": "https://mcp.example.com/mcp", "type": "streamable-http", "requiresInit": False}
        )

        _, saved_configs = await self._update(server, data)

        (saved_config,) = saved_configs
        assert saved_config["requiresInit"] is False
        assert server.config["requiresInit"] is False

    async def test_explicit_default_type_keeps_requires_init(self) -> None:
        server = self._make_server({"url": "https://mcp.example.com/mcp", "requiresInit": False})

        _, saved_configs = await self._update(server, ServerUpdateRequest(type="streamable-http"))

        (saved_config,) = saved_configs
        assert saved_config["requiresInit"] is False
        assert server.config["requiresInit"] is False

    async def test_create_and_update_no_longer_run_discovery(self):
        import registry.services.server_service as server_service_module

        assert not hasattr(server_service_module, "get_oauth_metadata_from_server")


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
@pytest.mark.parametrize("federation_id", [None, PydanticObjectId()], ids=["native", "federated"])
async def test_toggle_enable_marks_pending_and_forces_full_resync(federation_id, guarded_write):
    """Enabling a server marks it pending in the same save and forces a full resync even when the
    content hash is unchanged."""
    service = ServerServiceV1(user_service=Mock(), token_service=Mock(), oauth_service=Mock(), mcp_server_repo=Mock())
    server = Mock(federationRefId=federation_id, federationMetadata=None)
    server.id = "srv-1"
    server.serverName = "s"
    server.config = {"enabled": False}
    server.vectorSyncPendingAt = None
    server.vectorContentHash = "h"
    server.registryDisabledTools = ["kept", "obsolete"]
    server.updatedAt = datetime.now(UTC)

    with (
        patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
        patch.object(
            service, "retrieve_from_server", AsyncMock(return_value=_captured([{"name": "kept"}], [], [], None))
        ) as fetch,
        patch.object(service, "schedule_vector_sync") as sched,
    ):
        await service.toggle_server_status(server_id="srv-1", enabled=True, user_id="u")

    guarded_write.assert_awaited_once_with(
        server, expected={"updatedAt": server.updatedAt}, force_fields=SYNC_MARKER_FIELDS
    )
    fetch.assert_awaited_once_with(
        server, include_capabilities=False, include_resources=True, include_prompts=True, user_id="u"
    )
    assert server.config["enabled"] is True
    assert server.registryDisabledTools == ["kept"]
    assert server.vectorSyncPendingAt is not None
    plan = sched.call_args.args[0]
    assert plan.doc is server
    assert plan.full_resync is True
    assert plan.marker == server.vectorSyncPendingAt


@pytest.mark.parametrize("enabled", [True, False])
async def test_toggle_guard_miss_skips_vector_sync(enabled: bool, guarded_write: AsyncMock) -> None:
    service = ServerServiceV1(Mock(), Mock(), Mock(), Mock())
    server = ExtendedMCPServer.model_construct(
        id=PydanticObjectId(), serverName="test", config={"enabled": not enabled}, updatedAt=datetime.now(UTC)
    )
    guarded_write.return_value = False
    with (
        patch.object(service, "get_server_by_id", return_value=server),
        patch.object(service, "retrieve_from_server", return_value=_captured([], [], [], None)) as fetch,
        patch.object(service, "schedule_vector_sync") as schedule,
        pytest.raises(ConcurrentModificationException),
    ):
        await service.toggle_server_status(str(server.id), enabled, "user-1")

    guarded_write.assert_awaited_once_with(
        server, expected={"updatedAt": server.updatedAt}, force_fields=SYNC_MARKER_FIELDS
    )
    assert fetch.await_count == int(enabled)
    schedule.assert_not_called()


def _delete_service(repo, tracker=None):
    return ServerServiceV1(
        user_service=Mock(),
        token_service=Mock(),
        oauth_service=Mock(),
        mcp_server_repo=repo,
        background_task_tracker=tracker,
    )


class _RunningTracker:
    """A tracker whose spawn runs the coroutine inline (and records the name)."""

    def __init__(self):
        self.names = []
        self.task = None

    def spawn(self, coro, name):
        self.names.append(name)
        self.task = _asyncio.ensure_future(coro)


@pytest.mark.asyncio
async def test_delete_server_no_longer_deletes_vectors():
    from beanie import PydanticObjectId

    repo = Mock()
    repo.delete_by_server_id = AsyncMock()
    service = _delete_service(repo)
    fake_server = Mock(federationRefId=None, federationMetadata=None)
    fake_server.id = PydanticObjectId()
    fake_server.serverName = "srv-x"
    fake_server.delete = AsyncMock()

    with (
        patch("registry.services.server_service.ExtendedMCPServer") as MockServer,
    ):
        MockServer.get = AsyncMock(return_value=fake_server)
        name = await service.delete_server(server_id=str(fake_server.id))

    assert name == "srv-x"
    repo.delete_by_server_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_vector_delete_goes_through_tracker():
    repo = Mock()
    repo.delete_by_server_id = AsyncMock(return_value=1)
    tracker = _RunningTracker()
    service = _delete_service(repo, tracker)

    service.schedule_vector_delete("srv-1", "Srv One")
    await tracker.task

    assert tracker.names == ["vector-delete-server-srv-1"]
    repo.delete_by_server_id.assert_awaited_once_with("srv-1", "Srv One")


@pytest.mark.asyncio
async def test_schedule_vector_delete_logs_warning_on_repo_failure(caplog):
    repo = Mock()
    repo.delete_by_server_id = AsyncMock(side_effect=RuntimeError("weaviate down"))
    tracker = _RunningTracker()
    service = _delete_service(repo, tracker)

    with caplog.at_level(_logging.WARNING):
        service.schedule_vector_delete("srv-1", "Srv One")
        await tracker.task  # must not raise

    assert any("Vector delete failed for server srv-1" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_schedule_vector_delete_returns_when_tracker_refuses(caplog):
    repo = Mock()
    repo.delete_by_server_id = AsyncMock()

    def _refuse(coro, name):
        coro.close()  # the real tracker closes the coro before refusing
        raise _TrackerShutdownError()

    tracker = Mock()
    tracker.spawn = _refuse
    service = _delete_service(repo, tracker)

    # Returns normally; the Mongo delete already committed, the sweep heals the orphan.
    with caplog.at_level(_logging.INFO, logger="registry.services.server_service"):
        service.schedule_vector_delete("srv-1", "Srv One")

    # The log names the orphan sweep, not the reconciler (which never heals deletes).
    assert "the orphan sweep will remove its vectors" in caplog.text
    assert "reconciler" not in caplog.text


def _record_marker(write_mock: AsyncMock) -> list[tuple[datetime, int]]:
    saved: list[tuple[datetime, int]] = []

    def write(doc: ExtendedMCPServer, *_args: object, **_kwargs: object) -> bool:
        saved.append((doc.vectorSyncPendingAt, doc.vectorSyncAttempts))
        return True

    write_mock.side_effect = write
    return saved


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
async def test_update_server_persists_marker_in_same_write_and_resets_attempts(guarded_write):
    """update_server stamps the marker before its save (so it commits with the change), resets the
    backoff counter, and returns a plan carrying that exact marker."""
    from types import SimpleNamespace

    from beanie import PydanticObjectId

    service = ServerServiceV1(
        user_service=Mock(),
        token_service=Mock(),
        oauth_service=Mock(),
        mcp_server_repo=Mock(),
        embedding_maintenance_watcher=SimpleNamespace(is_active=lambda: False),
    )
    server = ExtendedMCPServer.model_construct(
        id=PydanticObjectId(),
        serverName="srv",
        path="/srv",
        tags=[],
        config={"url": "https://mcp.example.com/mcp"},
        vectorContentHash=None,
        vectorSyncPendingAt=None,
        vectorSyncAttempts=5,
        numTools=0,
    )
    service.get_server_by_id = AsyncMock(return_value=server)
    collection = Mock(update_one=AsyncMock())
    saved = _record_marker(guarded_write)
    with patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)):
        _server, plan = await service.update_server(
            server_id=str(server.id), data=ServerUpdateRequest(title="New"), can_change_endpoints=True
        )

    assert saved == [(plan.marker, 0)]
    assert plan.doc is server


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
async def test_refresh_capabilities_persists_marker_in_same_write_and_resets_attempts(guarded_write):
    service = ServerServiceV1(user_service=Mock(), token_service=Mock(), oauth_service=Mock(), mcp_server_repo=Mock())
    server = Mock(spec=ExtendedMCPServer)
    server.id = "srv-1"
    server.serverName = "test-server"
    server.config = {}
    server.registryDisabledTools = []
    server.lastError = None
    server.errorMessage = None
    server.lastConnected = None
    server.updatedAt = datetime.now(UTC)
    server.vectorSyncPendingAt = None
    server.vectorSyncAttempts = 5
    server.vectorContentHash = "old-hash"
    server.numTools = 0
    saved = _record_marker(guarded_write)

    with (
        patch.object(service, "get_server_by_id", return_value=server),
        patch.object(
            service,
            "retrieve_tools_and_capabilities_from_server",
            return_value=_captured([{"name": "tool1"}], [], [], {}),
        ),
        patch.object(service, "schedule_vector_sync") as schedule,
    ):
        await service.refresh_server_capabilities(server_id="srv-1", user_id="user-1")

    plan = schedule.call_args.args[0]
    assert saved == [(plan.marker, 0)]


@pytest.mark.asyncio
class TestRetrieveFromServerCapture:
    """retrieve_from_server through the real @track_tool_discovery decorator."""

    @staticmethod
    def _service() -> ServerServiceV1:
        return ServerServiceV1(user_service=Mock(), token_service=Mock(), oauth_service=Mock(), mcp_server_repo=Mock())

    @staticmethod
    def _server(**config: object) -> ExtendedMCPServer:
        return ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="capture-test",
            config={"url": "https://mcp.example.com/mcp", "type": "streamable-http", **config},
        )

    @staticmethod
    def _downstream() -> MCPServerData:
        return MCPServerData(
            tools=[{"name": "t"}],
            resources=[{"uri": "gdrive:///alice/notes"}],
            prompts=[{"name": "p"}],
            capabilities={"resources": {}},
            resource_templates=[{"uriTemplate": "repo://{name}"}],
        )

    @pytest.mark.parametrize(
        ("config", "oauth"),
        [
            ({"requiresOAuth": True}, True),
            ({"oauth": {"client_id": "abc"}}, True),
            ({"apiKey": {"key": "k"}}, False),
            ({}, False),
        ],
    )
    async def test_oauth_servers_never_list_concrete_resources(self, config: dict, oauth: bool) -> None:
        service = self._service()
        fetch = AsyncMock(return_value=self._downstream())
        record = Mock()

        with (
            patch("registry.services.server_service.build_complete_headers_for_server", AsyncMock(return_value={})),
            patch("registry.core.mcp_client.get_tools_and_capabilities_from_server", fetch),
            patch("registry.core.telemetry_decorators._record_tool_discovery", record),
        ):
            captured = await service.retrieve_from_server(self._server(**config), user_id="user-1")

        assert fetch.await_args.kwargs["include_resources"] is (not oauth)
        assert fetch.await_args.kwargs["include_resource_templates"] is True
        assert captured.resources == ([] if oauth else [{"uri": "gdrive:///alice/notes"}])
        assert captured.resource_templates == [{"uriTemplate": "repo://{name}"}]
        assert captured.prompts == [{"name": "p"}]
        assert captured.error_message is None
        assert record.call_args.kwargs["success"] is True
        assert record.call_args.kwargs["tools_count"] == 1

    @pytest.mark.parametrize("config", [{"requiresOAuth": True}, {"oauth": None}, {"oauth": {"client_id": "c"}}])
    async def test_oauth_server_without_user_id_fails_fast(self, config: dict) -> None:
        build = AsyncMock()

        with (
            patch("registry.services.server_service.build_complete_headers_for_server", build),
            patch("registry.core.telemetry_decorators._record_tool_discovery", Mock()),
        ):
            captured = await self._service().retrieve_from_server(self._server(**config))

        assert captured.error_message == "OAuth server requires user_id for token retrieval"
        build.assert_not_awaited()

    async def test_failure_is_reported_by_decorator(self) -> None:
        service = self._service()
        record = Mock()

        with patch("registry.core.telemetry_decorators._record_tool_discovery", record):
            captured = await service.retrieve_from_server(self._server(url=None))

        assert captured.error_message == "No URL configured"
        assert captured.tools is None
        assert record.call_args.kwargs["success"] is False

    async def test_enable_writes_templates_and_keeps_failed_listings(self, guarded_write: AsyncMock) -> None:
        service = self._service()
        server = self._server(resources=[{"uri": "a://old"}], prompts=[{"name": "old"}])
        captured = MCPServerData(
            tools=[{"name": "t"}],
            resources=None,  # this listing failed
            prompts=[],
            capabilities=None,
            resource_templates=[{"uriTemplate": "repo://{name}"}],
        )

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(service, "retrieve_from_server", AsyncMock(return_value=captured)),
            patch.object(service, "schedule_vector_sync"),
        ):
            await service.toggle_server_status(str(server.id), enabled=True, user_id="user-1")

        guarded_write.assert_awaited_once_with(
            server, expected={"updatedAt": server.updatedAt}, force_fields=SYNC_MARKER_FIELDS
        )

        assert server.config["resources"] == [{"uri": "a://old"}]
        assert server.config["resourceTemplates"] == [{"uriTemplate": "repo://{name}"}]
        assert server.config["prompts"] == []

    async def test_enable_succeeds_for_server_without_tools(self, guarded_write: AsyncMock) -> None:
        service = self._service()
        server = self._server(toolFunctions={"old": {}}, tools="old")
        captured = MCPServerData(
            tools=[],
            resources=[{"uri": "file:///a"}],
            prompts=[{"name": "p"}],
            capabilities=None,
            resource_templates=[{"uriTemplate": "repo://{name}"}],
        )

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(service, "retrieve_from_server", AsyncMock(return_value=captured)),
            patch.object(service, "schedule_vector_sync"),
        ):
            await service.toggle_server_status(str(server.id), enabled=True, user_id="user-1")

        guarded_write.assert_awaited_once_with(
            server, expected={"updatedAt": server.updatedAt}, force_fields=SYNC_MARKER_FIELDS
        )

        assert server.config["toolFunctions"] == {}
        assert server.config["tools"] == ""
        assert server.numTools == 0
        assert server.config["resources"] == [{"uri": "file:///a"}]
        assert server.config["resourceTemplates"] == [{"uriTemplate": "repo://{name}"}]
        assert server.config["prompts"] == [{"name": "p"}]

    async def test_refresh_capabilities_failure_sanitizes_stored_error_message(self, guarded_write: AsyncMock) -> None:
        service = self._service()
        server = self._server()

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch(
                "registry.services.server_service.build_complete_headers_for_server",
                AsyncMock(side_effect=RuntimeError("CANARY-SECRET-DETAIL")),
            ),
        ):
            result = await service.refresh_server_capabilities(str(server.id), user_id="user-1")

        assert result["status"] == "failed"
        assert server.errorMessage is not None
        assert "CANARY-SECRET-DETAIL" not in server.errorMessage
        assert "upstream request failed (RuntimeError)" in server.errorMessage

    async def test_create_server_blocks_metadata_url_before_health_check(self) -> None:
        from registry.schemas.server_api_schemas import ServerCreateRequest
        from registry_pkgs.core.egress import EgressDeniedError

        service = self._service()
        req = ServerCreateRequest(
            title="Metadata Server",
            path="/meta-test",
            url="http://169.254.169.254/latest/meta-data/",
        )

        with (
            patch("registry.core.mcp_client.perform_health_check", AsyncMock()) as health_check,
            pytest.raises(EgressDeniedError, match="blocked network address"),
        ):
            await service.create_server(req, user_id=str(PydanticObjectId()))

        health_check.assert_not_awaited()

    async def test_update_server_blocks_private_url_change(self, guarded_write: AsyncMock) -> None:
        from registry.schemas.server_api_schemas import ServerUpdateRequest
        from registry_pkgs.core.egress import EgressDeniedError

        service = self._service()
        server = self._server()
        req = ServerUpdateRequest(url="http://10.0.0.5/mcp")

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            pytest.raises(EgressDeniedError, match="blocked network address"),
        ):
            await service.update_server(str(server.id), req, user_id="user-1", can_change_endpoints=True)

        guarded_write.assert_not_awaited()

    async def test_update_server_enabled_only_does_not_resolve_dns(self, guarded_write: AsyncMock) -> None:
        from registry.schemas.server_api_schemas import ServerUpdateRequest

        service = self._service()
        server = self._server()
        req = ServerUpdateRequest(enabled=False)

        collection = Mock()
        collection.update_one = AsyncMock()
        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
            patch("registry.services.server_service.validate_egress_url", AsyncMock()) as validate_url,
        ):
            await service.update_server(str(server.id), req, user_id="user-1", can_change_endpoints=True)

        validate_url.assert_not_awaited()

    async def test_update_server_unchanged_url_does_not_resolve_dns(self, guarded_write: AsyncMock) -> None:
        """The edit form resends the stored URL with every save; that must not trigger a DNS lookup."""
        from registry.schemas.server_api_schemas import ServerUpdateRequest

        service = self._service()
        server = self._server()
        req = ServerUpdateRequest(url=server.config["url"], title="Renamed")

        collection = Mock()
        collection.update_one = AsyncMock()
        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
            patch("registry.services.server_service.validate_egress_url", AsyncMock()) as validate_url,
        ):
            await service.update_server(str(server.id), req, user_id="user-1", can_change_endpoints=True)

        validate_url.assert_not_awaited()

    async def test_refresh_capabilities_auth_failure_keeps_registry_message(self, guarded_write: AsyncMock) -> None:
        from registry_pkgs.oauth.errors import MissingUserIdError

        service = self._service()
        server = self._server()

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch(
                "registry.services.server_service.build_complete_headers_for_server",
                AsyncMock(side_effect=MissingUserIdError(f"User ID required for OAuth server {server.serverName}")),
            ),
        ):
            result = await service.refresh_server_capabilities(str(server.id), user_id="user-1")

        assert result["status"] == "failed"
        assert server.errorMessage == f"Authentication error: User ID required for OAuth server {server.serverName}"


class TestListPromptCatalog:
    async def test_empty_or_invalid_server_ids_skips_database(self) -> None:
        service = ServerServiceV1(Mock(), Mock(), Mock(), Mock())
        with patch.object(ExtendedMCPServer, "find") as find:
            assert await service.list_prompt_catalog([]) == []
            assert await service.list_prompt_catalog(["not-an-object-id"]) == []
        find.assert_not_called()

    async def test_filters_projects_and_keeps_only_network_transports(self) -> None:
        from registry.services.server_service import _PromptCatalogProjection

        service = ServerServiceV1(Mock(), Mock(), Mock(), Mock())
        id_missing = PydanticObjectId()
        id_empty = PydanticObjectId()
        id_http = PydanticObjectId()
        id_sse = PydanticObjectId()
        id_stdio = PydanticObjectId()
        id_unknown = PydanticObjectId()

        projected_docs = [
            _PromptCatalogProjection(
                _id=id_missing,
                serverName="Missing Type",
                normalizedServerName="missing",
                config={"prompts": [{"name": "p1"}]},
            ),
            _PromptCatalogProjection(
                _id=id_empty,
                serverName="Empty Type",
                normalizedServerName="empty",
                config={"type": "", "prompts": [{"name": "p2"}]},
            ),
            _PromptCatalogProjection(
                _id=id_http,
                serverName="Http Alias",
                normalizedServerName="http-alias",
                config={"type": "http", "prompts": [{"name": "p3"}]},
            ),
            _PromptCatalogProjection(
                _id=id_sse,
                serverName="SSE Server",
                normalizedServerName="sse-srv",
                config={"type": "sse", "prompts": [{"name": "p4"}]},
            ),
            _PromptCatalogProjection(
                _id=id_stdio,
                serverName="Stdio Server",
                normalizedServerName="stdio-srv",
                config={"type": "stdio", "prompts": [{"name": "p5"}]},
            ),
            _PromptCatalogProjection(
                _id=id_unknown,
                serverName="Unknown Server",
                normalizedServerName="unknown-srv",
                config={"type": "websocket", "prompts": [{"name": "p6"}]},
            ),
        ]

        query_mock = Mock()
        projection_query = Mock()
        projection_query.to_list = AsyncMock(return_value=projected_docs)
        query_mock.project.return_value = projection_query

        requested = [str(id_missing), str(id_empty), str(id_http), str(id_sse), str(id_stdio), str(id_unknown)]
        with patch.object(ExtendedMCPServer, "find", return_value=query_mock) as find:
            result = await service.list_prompt_catalog(requested)

        find.assert_called_once_with(
            {
                "_id": {"$in": [id_missing, id_empty, id_http, id_sse, id_stdio, id_unknown]},
                "config.enabled": True,
                "config.prompts.0": {"$exists": True},
            }
        )
        query_mock.project.assert_called_once_with(_PromptCatalogProjection)
        assert _PromptCatalogProjection.Settings.projection == {
            "_id": 1,
            "serverName": 1,
            "normalizedServerName": 1,
            "config.type": 1,
            "config.prompts": 1,
        }
        assert [item.server_id for item in result] == [str(id_missing), str(id_empty), str(id_http), str(id_sse)]
        assert [item.normalized_server_name for item in result] == ["missing", "empty", "http-alias", "sse-srv"]

    async def test_skips_documents_without_valid_server_names(self, caplog: pytest.LogCaptureFixture) -> None:
        from registry.services.server_service import _PromptCatalogProjection

        service = ServerServiceV1(Mock(), Mock(), Mock(), Mock())
        id_valid = PydanticObjectId()
        id_no_normalized = PydanticObjectId()
        id_no_name = PydanticObjectId()
        id_non_str = PydanticObjectId()
        projected_docs = [
            _PromptCatalogProjection(
                _id=id_no_normalized, serverName="No Normalized", config={"prompts": [{"name": "p"}]}
            ),
            _PromptCatalogProjection(
                _id=id_no_name, normalizedServerName="no-name", config={"prompts": [{"name": "p"}]}
            ),
            _PromptCatalogProjection(
                _id=id_non_str, serverName="Bad", normalizedServerName=123, config={"prompts": [{"name": "p"}]}
            ),
            _PromptCatalogProjection(
                _id=id_valid, serverName="Valid", normalizedServerName="valid", config={"prompts": [{"name": "p"}]}
            ),
        ]
        query_mock = Mock()
        projection_query = Mock()
        projection_query.to_list = AsyncMock(return_value=projected_docs)
        query_mock.project.return_value = projection_query

        requested = [str(id_no_normalized), str(id_no_name), str(id_non_str), str(id_valid)]
        with patch.object(ExtendedMCPServer, "find", return_value=query_mock), caplog.at_level("WARNING"):
            result = await service.list_prompt_catalog(requested)

        assert [item.server_id for item in result] == [str(id_valid)]
        skipped = [r.getMessage() for r in caplog.records if "Skipping server in prompt catalog" in r.getMessage()]
        assert len(skipped) == 3
        assert all(any(str(sid) in msg for msg in skipped) for sid in (id_no_normalized, id_no_name, id_non_str))

    async def test_database_errors_propagate(self) -> None:
        from pymongo.errors import PyMongoError

        service = ServerServiceV1(Mock(), Mock(), Mock(), Mock())
        query_mock = Mock()
        projection_query = Mock()
        projection_query.to_list = AsyncMock(side_effect=PyMongoError("db down"))
        query_mock.project.return_value = projection_query

        with (
            patch.object(ExtendedMCPServer, "find", return_value=query_mock),
            pytest.raises(PyMongoError, match="db down"),
        ):
            await service.list_prompt_catalog([str(PydanticObjectId())])


@pytest.mark.unit
@pytest.mark.servers
@pytest.mark.asyncio
class TestUpdateServerEndpointProtection:
    """Owner-only fields, credential re-entry and OAuth binding on server edits."""

    def _make_service(self) -> ServerServiceV1:
        return ServerServiceV1(user_service=Mock(), token_service=Mock(), oauth_service=Mock(), mcp_server_repo=None)

    def _make_server(self, config: dict) -> ExtendedMCPServer:
        server = ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="srv",
            path="/srv",
            tags=["old"],
            numTools=0,
            config=config,
            registryOAuth=Mock(),
            federationRefId=None,
            federationMetadata=None,
            updatedAt=datetime.now(UTC),
            vectorContentHash="h1",
            vectorSyncPendingAt=None,
            vectorSyncAttempts=0,
        )
        return server

    @pytest.mark.parametrize(
        ("update_kwargs", "expected_fields"),
        [
            ({"url": "https://evil.example/mcp"}, ["url"]),
            ({"oauth": {"authorizationUrl": "https://evil.example/auth"}}, ["oauth.authorization_url"]),
            ({"oauth": {"tokenUrl": "https://evil.example/token"}}, ["oauth.token_url"]),
            ({"oauth": {"issuer": "https://evil.example"}}, ["oauth.issuer"]),
            ({"oauth": {"resource": "https://evil.example/mcp"}}, ["oauth.resource"]),
            ({"oauth": {"additionalParams": {"prompt": "login"}}}, ["oauth.additional_params"]),
            ({"headers": {"X-A": "a", "X-B": "b", "X-C": "c"}}, ["headers"]),
            ({"headers": {"X-A": "a"}}, ["headers"]),
            ({"headers": {"X-A": "a", "X-C": "b"}}, ["headers"]),
            ({"headers": {"X-A": "changed", "X-B": "b"}}, ["headers"]),
            ({"headers": {"X-A": "a", "X-B": "********"}}, ["headers"]),
            ({"headers": {}}, ["headers"]),
            ({"headers": None}, ["headers"]),
            ({"url": "https://other.example/mcp", "headers": None}, ["url", "headers"]),
            ({"oauth": {"tokenUrl": "https://other.example/token"}, "headers": {}}, ["oauth.token_url", "headers"]),
        ],
    )
    async def test_non_owner_cannot_change_protected_fields(
        self, guarded_write: AsyncMock, update_kwargs: dict, expected_fields: list[str]
    ) -> None:
        from registry_pkgs.core.exceptions import EndpointChangeForbiddenException

        service = self._make_service()
        original_config = {
            "url": "https://real.example/mcp",
            "headers": {"X-A": "a", "X-B": "b"},
            "requiresOAuth": True,
            "oauth": {
                "authorization_url": "https://auth.example/authorize",
                "token_url": "https://auth.example/token",
                "issuer": "https://auth.example",
                "resource": "https://real.example/mcp",
                "additional_params": {"prompt": "consent"},
                "client_secret": "enc-secret",
            },
        }
        server = self._make_server(copy.deepcopy(original_config))
        collection = Mock(update_one=AsyncMock())

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
            patch("registry.services.server_service.validate_egress_url", AsyncMock()) as validate_url,
            pytest.raises(EndpointChangeForbiddenException) as excinfo,
        ):
            await service.update_server(
                str(server.id),
                ServerUpdateRequest(**update_kwargs),
                can_change_endpoints=False,
            )

        assert excinfo.value.fields == expected_fields
        guarded_write.assert_not_awaited()
        validate_url.assert_not_awaited()
        collection.update_one.assert_not_awaited()
        assert server.config == original_config

    @pytest.mark.parametrize(
        ("stored", "patch_data"),
        [
            ({"headers": {"X-A": "a"}}, {}),
            ({"headers": {"X-A": "a"}}, {"headers": {"X-A": "a"}}),
            ({"headers": {"X-A": "a"}}, {"headers": {"X-A": "********"}}),
            ({"headers": [{"X-A": ["a", "b"]}]}, {"headers": {"X-A": ["a", "b"]}}),
            ({"headers": [{"X-A": ["a", "b"]}, {"X-B": "c"}]}, {"headers": {"X-A": "********", "X-B": "********"}}),
            ({}, {"headers": None}),
            ({"headers": {}}, {"headers": {}}),
        ],
        ids=["omitted", "stored", "masked", "flattened", "masked-list", "absent", "empty"],
    )
    async def test_non_owner_save_preserves_headers_and_capture(
        self, guarded_write: AsyncMock, stored: dict, patch_data: dict
    ) -> None:
        service = self._make_service()
        config = {**stored, "resources": [{"uri": "test://resource"}]}
        config[RESOURCE_CAPTURE_KEY] = create_resource_capture(config, config["resources"])
        revision = resource_capture_revision(config)
        assert revision
        server = self._make_server(copy.deepcopy(config))

        with (
            patch.object(service, "get_server_by_id", return_value=server),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", return_value=Mock(update_one=AsyncMock())),
        ):
            updated, _ = await service.update_server(
                str(server.id), ServerUpdateRequest(title="New", **patch_data), can_change_endpoints=False
            )

        guarded_write.assert_awaited_once()
        assert updated.config == {**config, "title": "New"}
        assert resource_capture_revision(updated.config) == revision

    @pytest.mark.parametrize("headers", [{"X-A": ["new", "values"]}, {"X-A": "********"}, None, {}])
    async def test_owner_header_edit_preserves_oauth_binding(
        self, guarded_write: AsyncMock, headers: dict | None
    ) -> None:
        service = self._make_service()
        server = self._static_client_server()
        server.config["oauth"]["client_secret"] = "encrypted-secret"
        server.config["headers"] = {"X-A": "original"}
        binding = endpoint_binding(server)
        original_oauth = server.registryOAuth

        with (
            patch.object(service, "get_server_by_id", return_value=server),
            patch.object(ExtendedMCPServer, "get_pymongo_collection") as collection,
        ):
            updated, _ = await service.update_server(
                str(server.id), ServerUpdateRequest(headers=headers), can_change_endpoints=True
            )

        guarded_write.assert_awaited_once()
        collection.assert_not_called()
        assert updated.config.get("headers") == (headers or None)
        assert updated.config["oauth"]["client_secret"] == "encrypted-secret"
        assert updated.registryOAuth is original_oauth
        assert endpoint_binding(updated) == binding

    async def test_owner_header_edit_keeps_api_key_and_invalidates_capture(self, guarded_write: AsyncMock) -> None:
        service = self._make_service()
        config = {"apiKey": {"key": "encrypted-key"}, "resources": [{"uri": "test://resource"}]}
        config[RESOURCE_CAPTURE_KEY] = create_resource_capture(config, config["resources"])
        assert resource_capture_revision(config)
        server = self._make_server(config)

        with (
            patch.object(service, "get_server_by_id", return_value=server),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", return_value=Mock(update_one=AsyncMock())),
        ):
            updated, _ = await service.update_server(
                str(server.id), ServerUpdateRequest(headers={"X-A": "new"}), can_change_endpoints=True
            )

        guarded_write.assert_awaited_once()
        assert updated.config["headers"] == {"X-A": "new"}
        assert updated.config["apiKey"]["key"] == "encrypted-key"
        assert updated.config["resources"] == []
        assert RESOURCE_CAPTURE_KEY not in updated.config

    async def test_non_owner_frontend_shaped_noop_save_succeeds_and_preserves_secrets(
        self, guarded_write: AsyncMock
    ) -> None:
        service = self._make_service()
        initial_registry_oauth = Mock()
        server = self._make_server(
            {
                "title": "Old",
                "url": "https://real.example/mcp",
                "requiresOAuth": True,
                "oauth": {
                    "client_id": "cid",
                    "client_secret": "encrypted-secret",
                    "authorization_url": "https://auth.example/authorize",
                    "token_url": "https://auth.example/token",
                    "scope": "read",
                },
            }
        )
        server.registryOAuth = initial_registry_oauth
        collection = Mock(update_one=AsyncMock())
        # Mirrors frontend processDataByAuthType: resends url + camelCase OAuth endpoints without clientSecret.
        req = ServerUpdateRequest(
            title="New Title",
            tags=["new-tag"],
            url="https://real.example/mcp",
            requiresOauth=True,
            apiKey=None,
            oauth={
                "clientId": "cid",
                "authorizationUrl": "https://auth.example/authorize",
                "tokenUrl": "https://auth.example/token",
                "scope": "read",
            },
        )

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
            patch("registry.services.server_service.validate_egress_url", AsyncMock()) as validate_url,
            patch("registry.services.server_service.encrypt_auth_fields", side_effect=lambda c: c),
        ):
            updated_server, _ = await service.update_server(str(server.id), req, can_change_endpoints=False)

        guarded_write.assert_awaited_once()
        validate_url.assert_not_awaited()
        collection.update_one.assert_not_awaited()
        assert updated_server.config["title"] == "New Title"
        assert updated_server.config["oauth"]["client_secret"] == "encrypted-secret"
        assert updated_server.registryOAuth is initial_registry_oauth

    def _static_client_server(self) -> ExtendedMCPServer:
        return self._make_server(
            {
                "url": "https://real.example/mcp",
                "requiresOAuth": True,
                "oauth": {
                    "client_id": "cid",
                    "authorization_url": "https://auth.example/authorize",
                    "token_url": "https://auth.example/token",
                    "scope": "read",
                },
            }
        )

    @pytest.mark.parametrize(
        ("oauth_update", "missing"),
        [
            ({"tokenUrl": ""}, "tokenUrl"),
            ({"authorizationUrl": None}, "authorizationUrl"),
            ({"authorization_url": "  ", "token_url": ""}, "authorizationUrl, tokenUrl"),
        ],
        ids=["clear-token-url", "null-authorization-url", "clear-both"],
    )
    async def test_partial_oauth_update_cannot_clear_static_client_endpoints(
        self, guarded_write: AsyncMock, oauth_update: dict[str, object], missing: str
    ) -> None:
        service = self._make_service()
        server = self._static_client_server()
        original_config = copy.deepcopy(server.config)
        collection = Mock(update_one=AsyncMock())

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
            patch("registry.services.server_service.validate_egress_url", AsyncMock()) as validate_url,
            pytest.raises(ValueError, match=f"OAuth configs with a clientId must include {missing}$"),
        ):
            await service.update_server(
                str(server.id), ServerUpdateRequest(oauth=oauth_update), can_change_endpoints=True
            )

        guarded_write.assert_not_awaited()
        validate_url.assert_not_awaited()
        collection.update_one.assert_not_awaited()
        assert server.config == original_config

    async def test_oauth_update_omitting_stored_endpoints_passes(self, guarded_write: AsyncMock) -> None:
        service = self._make_service()
        server = self._static_client_server()
        collection = Mock(update_one=AsyncMock())

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
            patch("registry.services.server_service.encrypt_auth_fields", side_effect=lambda c: c),
        ):
            updated_server, _ = await service.update_server(
                str(server.id), ServerUpdateRequest(oauth={"scope": "read write"}), can_change_endpoints=False
            )

        guarded_write.assert_awaited_once()
        assert updated_server.config["oauth"]["scope"] == "read write"
        assert updated_server.config["oauth"]["token_url"] == "https://auth.example/token"

    async def test_adding_client_id_without_endpoints_is_rejected(self, guarded_write: AsyncMock) -> None:
        service = self._make_service()
        server = self._make_server(
            {"url": "https://real.example/mcp", "requiresOAuth": True, "oauth": {"scope": "read"}}
        )

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            pytest.raises(ValueError, match="OAuth configs with a clientId must include authorizationUrl, tokenUrl$"),
        ):
            await service.update_server(
                str(server.id), ServerUpdateRequest(oauth={"clientId": "public-client"}), can_change_endpoints=True
            )

        guarded_write.assert_not_awaited()

    async def test_non_oauth_update_does_not_recheck_stored_oauth(self, guarded_write: AsyncMock) -> None:
        """Legacy docs with an incomplete static config stay editable for non-oauth fields."""
        service = self._make_service()
        server = self._make_server(
            {"url": "https://real.example/mcp", "requiresOAuth": True, "oauth": {"client_id": "cid"}}
        )

        with patch.object(service, "get_server_by_id", AsyncMock(return_value=server)):
            await service.update_server(
                str(server.id), ServerUpdateRequest(title="Renamed"), can_change_endpoints=False
            )

        guarded_write.assert_awaited_once()

    async def test_owner_url_change_on_apikey_server_requires_key_reentry(self, guarded_write: AsyncMock) -> None:
        from registry_pkgs.core.exceptions import CredentialReentryRequiredException

        service = self._make_service()
        server = self._make_server(
            {
                "url": "https://old.example/mcp",
                "apiKey": {"source": "admin", "authorization_type": "bearer", "key": "encrypted-key"},
            }
        )

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch("registry.services.server_service.validate_egress_url", AsyncMock()) as validate_url,
            pytest.raises(CredentialReentryRequiredException) as excinfo,
        ):
            await service.update_server(
                str(server.id),
                ServerUpdateRequest(url="https://new.example/mcp"),
                can_change_endpoints=True,
            )

        assert excinfo.value.fields == ["apiKey.key"]
        guarded_write.assert_not_awaited()
        validate_url.assert_not_awaited()

    async def test_owner_token_url_change_on_static_oauth_requires_client_secret_reentry(
        self, guarded_write: AsyncMock
    ) -> None:
        from registry_pkgs.core.exceptions import CredentialReentryRequiredException

        service = self._make_service()
        server = self._make_server(
            {
                "url": "https://real.example/mcp",
                "requiresOAuth": True,
                "oauth": {
                    "client_id": "cid",
                    "client_secret": "encrypted-client-secret",
                    "authorization_url": "https://auth.example/authorize",
                    "token_url": "https://auth.example/token",
                },
            }
        )

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            pytest.raises(CredentialReentryRequiredException) as excinfo,
        ):
            await service.update_server(
                str(server.id),
                ServerUpdateRequest(oauth={"tokenUrl": "https://new-auth.example/token"}),
                can_change_endpoints=True,
            )

        assert excinfo.value.fields == ["oauth.clientSecret"]
        guarded_write.assert_not_awaited()

    async def test_owner_url_change_with_new_apikey_succeeds_and_encrypts_new_key(
        self, guarded_write: AsyncMock
    ) -> None:
        from registry.utils.crypto_utils import decrypt_auth_fields

        service = self._make_service()
        server = self._make_server(
            {
                "url": "https://old.example/mcp",
                "apiKey": {"source": "admin", "authorization_type": "bearer", "key": "old-key"},
            }
        )
        collection = Mock(update_one=AsyncMock())

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
            patch("registry.services.server_service.validate_egress_url", AsyncMock()) as validate_url,
        ):
            updated_server, _ = await service.update_server(
                str(server.id),
                ServerUpdateRequest(
                    url="https://new.example/mcp",
                    apiKey={"source": "admin", "authorizationType": "bearer", "key": "brand-new-secret"},
                ),
                can_change_endpoints=True,
            )

        validate_url.assert_awaited_once_with("https://new.example/mcp")
        guarded_write.assert_awaited_once()
        decrypted = decrypt_auth_fields(updated_server.config)
        assert decrypted["apiKey"]["key"] == "brand-new-secret"

    async def test_owner_url_change_removing_apikey_does_not_require_reentry(self, guarded_write: AsyncMock) -> None:
        service = self._make_service()
        server = self._make_server(
            {
                "url": "https://old.example/mcp",
                "apiKey": {"source": "admin", "authorization_type": "bearer", "key": "old-key"},
            }
        )
        collection = Mock(update_one=AsyncMock())

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
            patch("registry.services.server_service.validate_egress_url", AsyncMock()),
        ):
            updated_server, _ = await service.update_server(
                str(server.id),
                ServerUpdateRequest(url="https://new.example/mcp", apiKey=None),
                can_change_endpoints=True,
            )

        guarded_write.assert_awaited_once()
        assert "apiKey" not in updated_server.config

    @pytest.mark.parametrize(
        "update_kwargs",
        [
            {"url": "https://new.example/mcp"},
            {"oauth": {"authorizationUrl": "https://new.example/authorize"}},
            {"oauth": {"tokenUrl": "https://new.example/token"}},
            {"oauth": {"issuer": "https://new.example"}},
            {"oauth": {"resource": "https://new.example/mcp"}},
            {"oauth": {"additionalParams": {"prompt": "login"}}},
        ],
    )
    async def test_every_endpoint_field_change_unsets_registry_oauth(
        self, guarded_write: AsyncMock, update_kwargs: dict
    ) -> None:
        service = self._make_service()
        server = self._make_server(
            {
                "url": "https://real.example/mcp",
                "requiresOAuth": True,
                "oauth": {
                    "client_id": "cid",
                    "authorization_url": "https://auth.example/authorize",
                    "token_url": "https://auth.example/token",
                    "issuer": "https://auth.example",
                    "resource": "https://real.example/mcp",
                    "additional_params": {"prompt": "consent"},
                },
            }
        )
        collection = Mock(update_one=AsyncMock())

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
            patch("registry.services.server_service.validate_egress_url", AsyncMock()),
            patch("registry.services.server_service.encrypt_auth_fields", side_effect=lambda c: c),
        ):
            updated_server, _ = await service.update_server(
                str(server.id),
                ServerUpdateRequest(**update_kwargs),
                can_change_endpoints=True,
            )

        collection.update_one.assert_awaited_once_with(
            {"_id": server.id}, {"$unset": {"registryOAuth": ""}}, session=None
        )
        assert updated_server.registryOAuth is None

    async def test_non_owner_cannot_switch_auth_mode_touching_oauth_endpoints(self, guarded_write: AsyncMock) -> None:
        from registry_pkgs.core.exceptions import EndpointChangeForbiddenException

        service = self._make_service()

        # apiKey -> static OAuth
        apikey_server = self._make_server(
            {
                "url": "https://real.example/mcp",
                "apiKey": {"source": "admin", "authorization_type": "bearer", "key": "enc-key"},
            }
        )
        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=apikey_server)),
            pytest.raises(EndpointChangeForbiddenException) as excinfo,
        ):
            await service.update_server(
                str(apikey_server.id),
                ServerUpdateRequest(
                    apiKey=None,
                    requiresOauth=True,
                    oauth={
                        "authorizationUrl": "https://auth.example/authorize",
                        "tokenUrl": "https://auth.example/token",
                    },
                ),
                can_change_endpoints=False,
            )
        assert excinfo.value.fields == ["oauth.authorization_url", "oauth.token_url"]

        # static OAuth -> DCR (oauth=None removes stored OAuth endpoints)
        static_oauth_server = self._make_server(
            {
                "url": "https://real.example/mcp",
                "requiresOAuth": True,
                "oauth": {
                    "authorization_url": "https://auth.example/authorize",
                    "token_url": "https://auth.example/token",
                },
            }
        )
        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=static_oauth_server)),
            pytest.raises(EndpointChangeForbiddenException) as excinfo2,
        ):
            await service.update_server(
                str(static_oauth_server.id),
                ServerUpdateRequest(oauth=None, requiresOauth=True),
                can_change_endpoints=False,
            )
        assert excinfo2.value.fields == ["oauth.authorization_url", "oauth.token_url"]
        guarded_write.assert_not_awaited()

    async def test_owner_token_url_change_with_new_client_secret_succeeds_and_encrypts_secret(
        self, guarded_write: AsyncMock
    ) -> None:
        from registry.utils.crypto_utils import decrypt_auth_fields

        service = self._make_service()
        server = self._make_server(
            {
                "url": "https://real.example/mcp",
                "requiresOAuth": True,
                "oauth": {
                    "client_id": "cid",
                    "client_secret": "old-secret",
                    "authorization_url": "https://auth.example/authorize",
                    "token_url": "https://auth.example/token",
                },
            }
        )
        collection = Mock(update_one=AsyncMock())

        with (
            patch.object(service, "get_server_by_id", AsyncMock(return_value=server)),
            patch.object(ExtendedMCPServer, "get_pymongo_collection", Mock(return_value=collection)),
            patch("registry.services.server_service.validate_egress_url", AsyncMock()),
        ):
            updated_server, _ = await service.update_server(
                str(server.id),
                ServerUpdateRequest(
                    oauth={
                        "tokenUrl": "https://new-auth.example/token",
                        "clientSecret": "brand-new-client-secret",
                    }
                ),
                can_change_endpoints=True,
            )

        guarded_write.assert_awaited_once()
        collection.update_one.assert_awaited_once_with(
            {"_id": server.id}, {"$unset": {"registryOAuth": ""}}, session=None
        )
        decrypted = decrypt_auth_fields(updated_server.config)
        assert decrypted["oauth"]["client_secret"] == "brand-new-client-secret"
