"""
Tests for registry/core/telemetry_decorators.py

Tests for registry-specific telemetry decorators that provide automatic
metrics collection for API operations.
"""

from unittest.mock import Mock, patch

import pytest

from registry.core.mcp_client import MCPServerData
from registry.core.telemetry_decorators import (
    AuthMetricsContext,
    ExecutionMetricsContext,
    PromptGetMetricsContext,
    ResourceAccessMetricsContext,
    ToolExecutionMetricsContext,
    track_registry_operation,
    track_tool_discovery,
)
from registry.utils.otel_metrics import record_tool_execution

# Module path for mocking domain functions
DOMAIN_FUNCS_PATH = "registry.core.telemetry_decorators"


@pytest.mark.unit
@pytest.mark.metrics
class TestTrackRegistryOperation:
    """Test suite for track_registry_operation decorator."""

    @pytest.mark.asyncio
    async def test_tracks_successful_operation(self):
        """Test decorator tracks successful registry operations."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_registry_operation") as mock_record:

            @track_registry_operation("create", resource_type="server")
            async def create_server():
                return {"id": "123"}

            result = await create_server()

            assert result == {"id": "123"}
            mock_record.assert_called_once()
            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["operation"] == "create"
            assert call_kwargs["resource_type"] == "server"
            assert call_kwargs["success"] is True
            assert call_kwargs["duration_seconds"] >= 0

    @pytest.mark.asyncio
    async def test_tracks_failed_operation(self):
        """Test decorator tracks failed registry operations."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_registry_operation") as mock_record:

            @track_registry_operation("delete", resource_type="server")
            async def delete_server():
                raise ValueError("Server not found")

            with pytest.raises(ValueError, match="Server not found"):
                await delete_server()

            mock_record.assert_called_once()
            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["operation"] == "delete"
            assert call_kwargs["success"] is False

    @pytest.mark.asyncio
    async def test_extracts_resource_dynamically(self):
        """Test decorator extracts resource type from args."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_registry_operation") as mock_record:

            def extract_resource(query, **kwargs):
                return query.get("entity_type", "unknown")

            @track_registry_operation("search", extract_resource=extract_resource)
            async def search(query):
                return []

            await search({"entity_type": "tool", "q": "test"})

            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["resource_type"] == "tool"

    @pytest.mark.asyncio
    async def test_handles_extract_resource_error(self):
        """Test decorator handles extract_resource errors gracefully."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_registry_operation") as mock_record:

            def failing_extract(*args, **kwargs):
                raise RuntimeError("Extraction failed")

            @track_registry_operation("list", extract_resource=failing_extract)
            async def list_items():
                return []

            await list_items()

            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["resource_type"] == "unknown"

    @pytest.mark.asyncio
    async def test_uses_function_name_as_fallback(self):
        """Test decorator uses function name when no resource_type."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_registry_operation") as mock_record:

            @track_registry_operation("read")
            async def get_config():
                return {}

            await get_config()

            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["resource_type"] == "get_config"


@pytest.mark.unit
@pytest.mark.metrics
class TestAuthMetricsContext:
    """Test suite for AuthMetricsContext context manager."""

    @pytest.mark.asyncio
    async def test_records_metrics_on_exit(self):
        """Test context manager records auth metrics on exit."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_auth_request") as mock_record:
            async with AuthMetricsContext() as ctx:
                ctx.set_mechanism("jwt")
                ctx.set_success(True)

            mock_record.assert_called_once()
            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["mechanism"] == "jwt"
            assert call_kwargs["success"] is True
            assert call_kwargs["duration_seconds"] >= 0

    @pytest.mark.asyncio
    async def test_records_failure_on_exception(self):
        """Test context manager records failure on exception."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_auth_request") as mock_record:
            with pytest.raises(ValueError):
                async with AuthMetricsContext(default_mechanism="session"):
                    raise ValueError("Auth error")

            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["success"] is False
            assert call_kwargs["mechanism"] == "session"

    @pytest.mark.asyncio
    async def test_uses_default_mechanism(self):
        """Test context manager uses default mechanism."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_auth_request") as mock_record:
            async with AuthMetricsContext(default_mechanism="api_key"):
                pass

            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["mechanism"] == "api_key"


@pytest.mark.unit
@pytest.mark.metrics
class TestToolExecutionMetricsContext:
    """Test suite for ToolExecutionMetricsContext context manager."""

    @pytest.mark.asyncio
    async def test_records_metrics_on_exit(self):
        """Test context manager records tool execution metrics on exit."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_tool_execution") as mock_record:
            async with ToolExecutionMetricsContext(
                tool_name="calculator", server_name="math-server", method="POST"
            ) as ctx:
                ctx.set_success(True)

            mock_record.assert_called_once()
            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["tool_name"] == "calculator"
            assert call_kwargs["server_name"] == "math-server"
            assert call_kwargs["method"] == "POST"
            assert call_kwargs["success"] is True
            assert call_kwargs["error_type"] == "none"

    @pytest.mark.asyncio
    async def test_allows_dynamic_updates(self):
        """Test context manager allows updating values dynamically."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_tool_execution") as mock_record:
            async with ToolExecutionMetricsContext() as ctx:
                ctx.set_tool_name("weather")
                ctx.set_server_name("weather-server")
                ctx.set_method("GET")
                ctx.set_success(True)

            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["tool_name"] == "weather"
            assert call_kwargs["server_name"] == "weather-server"
            assert call_kwargs["method"] == "GET"

    @pytest.mark.asyncio
    async def test_records_failure_on_exception(self):
        """Test context manager records failure on exception."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_tool_execution") as mock_record:
            with pytest.raises(TimeoutError):
                async with ToolExecutionMetricsContext(tool_name="slow-tool", server_name="slow-server"):
                    raise TimeoutError("Timeout")

            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["success"] is False
            assert call_kwargs["tool_name"] == "slow-tool"
            # error_type auto-captured from the propagating exception class
            assert call_kwargs["error_type"] == "TimeoutError"

    @pytest.mark.asyncio
    async def test_explicit_error_type_takes_precedence(self):
        """Test an explicitly set error_type is not overwritten by the exception class."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_tool_execution") as mock_record:
            async with ToolExecutionMetricsContext(tool_name="t", server_name="s") as ctx:
                ctx.set_error_type("server_not_found")
                ctx.set_success(False)

            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["success"] is False
            assert call_kwargs["error_type"] == "server_not_found"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("terminal_state", ["input_required", "success", "failure", "exception"])
    async def test_input_required_metric_status(
        self, terminal_state: str, monkeypatch: pytest.MonkeyPatch, mock_telemetry_metrics: Mock
    ) -> None:
        """Exercise the real recorder: only an unfinished input round gets the third status."""
        monkeypatch.setattr(f"{DOMAIN_FUNCS_PATH}._record_tool_execution", record_tool_execution)

        async def execute() -> None:
            async with ToolExecutionMetricsContext(tool_name="t", server_name="s") as ctx:
                ctx.set_error_type("consent_required")
                ctx.set_input_required()
                if terminal_state == "exception":
                    raise TimeoutError("failed after prompting")
                if terminal_state in {"success", "failure"}:
                    ctx.set_success(terminal_state == "success")

        if terminal_state == "exception":
            with pytest.raises(TimeoutError, match="failed after prompting"):
                await execute()
        else:
            await execute()

        expected = "failure" if terminal_state == "exception" else terminal_state
        mock_telemetry_metrics.record_counter.assert_called_once()
        name, count, attributes = mock_telemetry_metrics.record_counter.call_args.args
        assert name == "mcp_tool_execution_total"
        assert count == 1
        assert attributes["status"] == expected
        assert attributes["error_type"] == "consent_required"
        mock_telemetry_metrics.record_histogram.assert_called_once()
        assert mock_telemetry_metrics.record_histogram.call_args.args[2] == attributes


@pytest.mark.unit
@pytest.mark.metrics
class TestResourceAccessMetricsContext:
    """Test suite for ResourceAccessMetricsContext context manager."""

    async def test_classified_error_is_readable_during_request(self) -> None:
        with patch(f"{DOMAIN_FUNCS_PATH}._record_resource_access") as record:
            async with ResourceAccessMetricsContext() as ctx:
                assert ctx.error_type == "none"
                ctx.set_error_type("access_denied")
                assert ctx.error_type == "access_denied"
            assert record.call_args.kwargs["error_type"] == ctx.error_type

    @pytest.mark.asyncio
    async def test_records_success_without_resource_uri_label(self):
        """Success path records server_name/status/error_type and never a resource_uri label."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_resource_access") as mock_record:
            async with ResourceAccessMetricsContext() as ctx:
                ctx.set_server_name("docs-server")
                ctx.set_success(True)

            mock_record.assert_called_once()
            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["server_name"] == "docs-server"
            assert call_kwargs["success"] is True
            assert call_kwargs["error_type"] == "none"
            # resource_uri is unbounded cardinality and must not be a metric label.
            assert "resource_uri" not in call_kwargs

    @pytest.mark.asyncio
    async def test_records_failure_on_exception(self):
        """Exception path records failure and captures the exception class as error_type."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_resource_access") as mock_record:
            with pytest.raises(ValueError):
                async with ResourceAccessMetricsContext() as ctx:
                    ctx.set_server_name("docs-server")
                    raise ValueError("boom")

            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["success"] is False
            assert call_kwargs["error_type"] == "ValueError"


@pytest.mark.unit
@pytest.mark.metrics
class TestPromptGetMetricsContext:
    """Test suite for PromptGetMetricsContext context manager."""

    @pytest.mark.asyncio
    async def test_records_success(self):
        """Success path records prompt_name/server_name/status/error_type."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_prompt_get") as mock_record:
            async with PromptGetMetricsContext(prompt_name="summarize") as ctx:
                ctx.set_server_name("prompt-server")
                ctx.set_success(True)

            mock_record.assert_called_once()
            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["prompt_name"] == "summarize"
            assert call_kwargs["server_name"] == "prompt-server"
            assert call_kwargs["success"] is True
            assert call_kwargs["error_type"] == "none"

    @pytest.mark.asyncio
    async def test_handled_failure_sets_error_type(self):
        """A handled failure (no exception) records the explicit error_type."""
        with patch(f"{DOMAIN_FUNCS_PATH}._record_prompt_get") as mock_record:
            async with PromptGetMetricsContext(prompt_name="p") as ctx:
                ctx.set_error_type("server_not_found")
                ctx.set_success(False)

            call_kwargs = mock_record.call_args[1]
            assert call_kwargs["success"] is False
            assert call_kwargs["error_type"] == "server_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "success", "tools_count"),
    [
        (MCPServerData([{"name": "a"}, {"name": "b"}], [], [], {}, None), True, 2),
        (MCPServerData(None, None, None, None, "boom"), False, 0),
    ],
)
async def test_track_tool_discovery_reads_mcp_server_data(result, success, tools_count) -> None:
    @track_tool_discovery
    async def retrieve_from_server(self, server):
        return result

    server = Mock(serverName="srv", config={"type": "sse"})
    with patch("registry.core.telemetry_decorators._record_tool_discovery") as record:
        assert await retrieve_from_server(object(), server) is result

    record.assert_called_once()
    kwargs = record.call_args.kwargs
    assert kwargs["server_name"] == "srv"
    assert kwargs["transport_type"] == "sse"
    assert kwargs["success"] is success
    assert kwargs["tools_count"] == tools_count


@pytest.mark.parametrize(
    "context_type,record_name",
    [
        (ResourceAccessMetricsContext, "_record_resource_access"),
        (PromptGetMetricsContext, "_record_prompt_get"),
    ],
)
@pytest.mark.parametrize("raises", [False, True])
async def test_non_tool_input_required_and_exception_override(
    context_type: type[ExecutionMetricsContext], record_name: str, raises: bool
) -> None:
    with patch(f"{DOMAIN_FUNCS_PATH}.{record_name}") as record:
        ctx = context_type()
        if raises:
            with pytest.raises(ValueError):
                async with ctx:
                    ctx.set_input_required()
                    ctx.set_error_type("consent_required")
                    raise ValueError("failed after pending input")
        else:
            async with ctx:
                ctx.set_input_required()
                ctx.set_error_type("consent_required")
        assert record.call_args.kwargs["success"] is False
        assert record.call_args.kwargs["error_type"] == "consent_required"
        assert "input_required" not in record.call_args.kwargs
        assert "resource_uri" not in record.call_args.kwargs
        assert ctx._outcome.value == ("failure" if raises else "input_required")
