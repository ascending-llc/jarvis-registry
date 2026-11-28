from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from agno.workflow import StepInput
from beanie import PydanticObjectId
from opentelemetry import baggage
from opentelemetry import context as context_api
from opentelemetry.sdk.trace import TracerProvider

from registry_pkgs.core.config import JwtSigningConfig
from registry_pkgs.core.egress import GuardedNetworkBackend
from registry_pkgs.core.jwt_utils import decode_jwt_unverified
from registry_pkgs.federation.provider_endpoints import AgentCoreHostNotAllowedError
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from registry_pkgs.telemetry.trace_propagation import (
    BAGGAGE_KEY_ATTEMPT,
    BAGGAGE_KEY_NODE_ID,
    BAGGAGE_KEY_WORKFLOW_RUN_ID,
)
from registry_pkgs.workflows.mcp_executor import MCP_REQUEST_TIMEOUT_SECONDS, McpExecutorError, make_mcp_executor
from registry_pkgs.workflows.types import WorkflowConfigError

_TRACER = TracerProvider().get_tracer("test")
_RUNTIME_URL = "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/test/invocations?qualifier=DEFAULT"


def _attach_workflow_baggage(run_id: str = "run-1", node_id: str = "node-1", attempt: str = "2"):
    """Attach workflow-identity baggage under an active span (mimics with_control)."""
    ctx = baggage.set_baggage(BAGGAGE_KEY_WORKFLOW_RUN_ID, run_id)
    ctx = baggage.set_baggage(BAGGAGE_KEY_NODE_ID, node_id, context=ctx)
    ctx = baggage.set_baggage(BAGGAGE_KEY_ATTEMPT, attempt, context=ctx)
    return context_api.attach(ctx)


def _jwt_config(**overrides) -> JwtSigningConfig:
    defaults = {
        "jwt_private_key": "fake-pem",
        "jwt_issuer": "https://jarvis.example.com",
        "jwt_self_signed_kid": "kid-v1",
        "jwt_audience": "jarvis-services",
        "registry_app_name": "jarvis-registry-client",
    }
    defaults.update(overrides)
    return JwtSigningConfig(**defaults)


def _mcp_server(name: str = "github", runtime_access: dict | None = None) -> ExtendedMCPServer:
    config = {"description": "server description", "url": f"https://{name}.example.com/mcp"}
    if runtime_access is not None:
        config["runtimeAccess"] = runtime_access
        config["url"] = _RUNTIME_URL
    return ExtendedMCPServer.model_construct(
        id=PydanticObjectId(),
        serverName=name,
        config=config,
        author=PydanticObjectId(),
    )


@pytest.mark.unit
class TestAgentCoreMcpExecutor:
    """Case 1: AgentCore-federated MCP server uses sync header_provider."""

    def test_requires_agentcore_runtime_url(self, monkeypatch):
        server = _mcp_server("agentcore-server", runtime_access={"mode": "jwt", "jwt": {}})
        server.config["url"] = "https://other.example.com/mcp"
        signer = MagicMock()
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.sign_agentcore_jwt", signer)
        with pytest.raises(AgentCoreHostNotAllowedError, match="other.example.com"):
            make_mcp_executor(
                server, llm=SimpleNamespace(), auth_context=None, jwt_config=_jwt_config(), mcp_headers_provider=None
            )
        signer.assert_not_called()

    @pytest.mark.asyncio
    async def test_header_provider_returns_bearer_token(self, monkeypatch: pytest.MonkeyPatch):
        fake_agent_instance = SimpleNamespace(arun=AsyncMock(return_value=SimpleNamespace(content="done")))
        fake_mcp_tools = SimpleNamespace(initialized=True, connect=AsyncMock())
        captured_tools_kwargs: dict = {}

        def fake_mcp_tools_cls(*args, **kwargs):
            captured_tools_kwargs.update(kwargs)
            return fake_mcp_tools

        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.MCPTools", fake_mcp_tools_cls)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.Agent", lambda **kwargs: fake_agent_instance)

        signer = MagicMock(return_value="test-token")
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.sign_agentcore_jwt", signer)
        auth_context = {"user_id": "user-1", "client_id": "client-1"}
        server = _mcp_server("agentcore-server", runtime_access={"mode": "jwt", "jwt": {"audiences": ["agentcore"]}})

        executor = make_mcp_executor(
            server,
            llm=SimpleNamespace(),
            auth_context=auth_context,
            jwt_config=_jwt_config(),
            mcp_headers_provider=None,
        )

        output = await executor(StepInput(input="hello", previous_step_content="ctx"), {})

        assert output.success is True
        assert output.content == "done"
        assert captured_tools_kwargs.get("header_provider") is not None
        assert captured_tools_kwargs.get("refresh_connection") is False
        assert captured_tools_kwargs["server_params"].url == _RUNTIME_URL

        header_provider = captured_tools_kwargs["header_provider"]
        headers = header_provider()
        assert headers == {"Authorization": "Bearer test-token"}
        signer.assert_called_once()
        assert signer.call_args.kwargs["server_id"] == str(server.id)

    @pytest.mark.asyncio
    async def test_header_provider_signs_the_runtime_jwt(self, monkeypatch: pytest.MonkeyPatch):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private_key = rsa_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")

        jwt_config = _jwt_config(jwt_private_key=private_key)

        fake_agent_instance = SimpleNamespace(arun=AsyncMock(return_value=SimpleNamespace(content="done")))
        fake_mcp_tools = SimpleNamespace(initialized=True, connect=AsyncMock())
        captured_tools_kwargs: dict = {}

        def fake_mcp_tools_cls(*args, **kwargs):
            captured_tools_kwargs.update(kwargs)
            return fake_mcp_tools

        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.MCPTools", fake_mcp_tools_cls)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.Agent", lambda **kwargs: fake_agent_instance)

        executor = make_mcp_executor(
            _mcp_server("agentcore-server", runtime_access={"mode": "jwt", "jwt": {}}),
            llm=SimpleNamespace(),
            auth_context=None,
            jwt_config=jwt_config,
            mcp_headers_provider=None,
        )

        await executor(StepInput(input="hello", previous_step_content="ctx"), {})

        header_provider = captured_tools_kwargs["header_provider"]
        headers = header_provider()

        assert headers["Authorization"].startswith("Bearer ")
        claims = decode_jwt_unverified(headers["Authorization"].removeprefix("Bearer "))
        assert claims["sub"] == jwt_config.registry_app_name
        assert claims["aud"] == jwt_config.jwt_audience

    @pytest.mark.asyncio
    async def test_header_provider_injects_trace_context(self, monkeypatch: pytest.MonkeyPatch):
        fake_agent_instance = SimpleNamespace(arun=AsyncMock(return_value=SimpleNamespace(content="done")))
        fake_mcp_tools = SimpleNamespace(initialized=True, connect=AsyncMock())
        captured_tools_kwargs: dict = {}

        def fake_mcp_tools_cls(*args, **kwargs):
            captured_tools_kwargs.update(kwargs)
            return fake_mcp_tools

        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.MCPTools", fake_mcp_tools_cls)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.Agent", lambda **kwargs: fake_agent_instance)

        monkeypatch.setattr(
            "registry_pkgs.workflows.mcp_executor.sign_agentcore_jwt", lambda *args, **kwargs: "test-token"
        )

        executor = make_mcp_executor(
            _mcp_server("agentcore-server", runtime_access={"mode": "jwt", "jwt": {"audiences": ["agentcore"]}}),
            llm=SimpleNamespace(),
            auth_context={"user_id": "user-1", "client_id": "client-1"},
            jwt_config=_jwt_config(),
            mcp_headers_provider=None,
        )

        await executor(StepInput(input="hello", previous_step_content="ctx"), {})
        header_provider = captured_tools_kwargs["header_provider"]

        with _TRACER.start_as_current_span("wf"):
            token = _attach_workflow_baggage()
            try:
                headers = header_provider()
            finally:
                context_api.detach(token)

        assert headers["Authorization"] == "Bearer test-token"
        assert "traceparent" in headers
        assert BAGGAGE_KEY_WORKFLOW_RUN_ID in headers["baggage"]
        assert "run-1" in headers["baggage"]
        assert BAGGAGE_KEY_ATTEMPT in headers["baggage"]

    def test_rejects_agentcore_iam_mode(self):
        with pytest.raises(NotImplementedError, match="IAM authentication is not supported"):
            make_mcp_executor(
                _mcp_server("agentcore-server", runtime_access={"mode": "iam"}),
                llm=SimpleNamespace(),
                auth_context=None,
                jwt_config=_jwt_config(),
                mcp_headers_provider=None,
            )


@pytest.mark.unit
class TestManualMcpExecutor:
    """Case 2: manually-registered MCP server builds headers fresh per step on a guarded session."""

    @staticmethod
    def _stub_streamable_session(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict], object]:
        captured_transport_calls: list[dict] = []
        fake_session = SimpleNamespace(name="fake-client-session")

        @asynccontextmanager
        async def fake_streamable_http_client(url: str, *, http_client=None, **kwargs):
            captured_transport_calls.append({"url": url, "http_client": http_client})
            yield object(), object()

        @asynccontextmanager
        async def fake_client_session(read_stream, write_stream, **kwargs):
            fake_session.init_kwargs = kwargs
            yield fake_session

        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.streamable_http_client", fake_streamable_http_client)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.ClientSession", fake_client_session)
        return captured_transport_calls, fake_session

    @pytest.mark.asyncio
    async def test_rebuilds_tools_and_headers_per_executor_call(self, monkeypatch: pytest.MonkeyPatch):
        fake_agent_instance = SimpleNamespace(arun=AsyncMock(return_value=SimpleNamespace(content="done")))
        fake_mcp_tools = SimpleNamespace(initialized=True, connect=AsyncMock())
        tools_calls: list[dict] = []

        def fake_mcp_tools_cls(*args, **kwargs):
            tools_calls.append(kwargs)
            return fake_mcp_tools

        transport_calls, fake_session = self._stub_streamable_session(monkeypatch)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.MCPTools", fake_mcp_tools_cls)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.Agent", lambda **kwargs: fake_agent_instance)

        async def fake_headers_provider(server, auth_context):
            return {"Authorization": "Bearer oauth-token", "X-User-Id": auth_context["user_id"]}

        auth_context = {"user_id": "user-42"}
        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(),
            auth_context=auth_context,
            jwt_config=_jwt_config(),
            mcp_headers_provider=fake_headers_provider,
        )

        output = await executor(StepInput(input="hello", previous_step_content="ctx"), {})

        assert output.success is True
        assert output.content == "done"
        assert len(tools_calls) == 1
        assert tools_calls[0]["session"] is fake_session
        assert "server_params" not in tools_calls[0]
        assert len(transport_calls) == 1
        http_client = transport_calls[0]["http_client"]
        assert isinstance(http_client._transport._pool._network_backend, GuardedNetworkBackend)
        assert http_client.headers["Authorization"] == "Bearer oauth-token"
        assert http_client.headers["X-User-Id"] == "user-42"
        assert fake_session.init_kwargs == {"read_timeout_seconds": MCP_REQUEST_TIMEOUT_SECONDS}

    @pytest.mark.asyncio
    async def test_injects_trace_context_into_static_headers(self, monkeypatch: pytest.MonkeyPatch):
        fake_agent_instance = SimpleNamespace(arun=AsyncMock(return_value=SimpleNamespace(content="done")))
        fake_mcp_tools = SimpleNamespace(initialized=True, connect=AsyncMock())
        tools_calls: list[dict] = []

        def fake_mcp_tools_cls(*args, **kwargs):
            tools_calls.append(kwargs)
            return fake_mcp_tools

        transport_calls, _ = self._stub_streamable_session(monkeypatch)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.MCPTools", fake_mcp_tools_cls)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.Agent", lambda **kwargs: fake_agent_instance)

        async def fake_headers_provider(server, auth_context):
            return {"Authorization": "Bearer oauth-token"}

        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(),
            auth_context={"user_id": "user-42"},
            jwt_config=_jwt_config(),
            mcp_headers_provider=fake_headers_provider,
        )

        with _TRACER.start_as_current_span("wf"):
            token = _attach_workflow_baggage(run_id="run-9")
            try:
                await executor(StepInput(input="hello", previous_step_content="ctx"), {})
            finally:
                context_api.detach(token)

        headers = transport_calls[0]["http_client"].headers
        assert headers["Authorization"] == "Bearer oauth-token"
        assert "traceparent" in headers
        assert BAGGAGE_KEY_WORKFLOW_RUN_ID in headers["baggage"]
        assert "run-9" in headers["baggage"]

    @pytest.mark.asyncio
    async def test_raises_workflow_config_error_when_auth_context_missing(self):
        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(),
            auth_context=None,
            jwt_config=_jwt_config(),
            mcp_headers_provider=lambda *args, **kwargs: {},
        )

        with pytest.raises(WorkflowConfigError, match="No auth context available"):
            await executor(StepInput(input="hello", previous_step_content="ctx"), {})

    @pytest.mark.asyncio
    async def test_does_not_call_provider_when_auth_context_missing(self):
        provider_called = False

        async def fake_headers_provider(server, auth_context):
            nonlocal provider_called
            provider_called = True
            return {}

        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(),
            auth_context=None,
            jwt_config=_jwt_config(),
            mcp_headers_provider=fake_headers_provider,
        )

        with pytest.raises(WorkflowConfigError, match="No auth context available"):
            await executor(StepInput(input="hello", previous_step_content="ctx"), {})

        assert provider_called is False

    @pytest.mark.asyncio
    async def test_raises_workflow_config_error_when_provider_missing(self):
        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(),
            auth_context={"user_id": "user-42"},
            jwt_config=_jwt_config(),
            mcp_headers_provider=None,
        )

        with pytest.raises(WorkflowConfigError, match="No headers provider configured"):
            await executor(StepInput(input="hello", previous_step_content="ctx"), {})

    @pytest.mark.asyncio
    async def test_reraises_agent_failures(self, monkeypatch: pytest.MonkeyPatch):
        fake_agent_instance = SimpleNamespace(arun=AsyncMock(side_effect=RuntimeError("init failed")))
        fake_mcp_tools = SimpleNamespace(initialized=True, connect=AsyncMock())

        self._stub_streamable_session(monkeypatch)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.MCPTools", lambda *args, **kwargs: fake_mcp_tools)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.Agent", lambda **kwargs: fake_agent_instance)

        async def fake_headers_provider(server, auth_context):
            return {"Authorization": "Bearer token"}

        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(),
            auth_context={"user_id": "user-42"},
            jwt_config=_jwt_config(),
            mcp_headers_provider=fake_headers_provider,
        )

        with pytest.raises(RuntimeError, match="MCP executor 'oauth-server' failed: init failed"):
            await executor(StepInput(input="hello", previous_step_content="ctx"), {})

    @pytest.mark.asyncio
    async def test_failure_inside_real_mcp_session_keeps_its_cause(self, monkeypatch: pytest.MonkeyPatch):
        """The real transport and ClientSession wrap a body error in task-group ExceptionGroups; unwrap it."""
        fake_mcp_tools = SimpleNamespace(initialized=False, connect=AsyncMock())
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.MCPTools", lambda *args, **kwargs: fake_mcp_tools)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.Agent", lambda **kwargs: SimpleNamespace())

        async def fake_headers_provider(server, auth_context):
            return {"Authorization": "Bearer token"}

        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(),
            auth_context={"user_id": "user-42"},
            jwt_config=_jwt_config(),
            mcp_headers_provider=fake_headers_provider,
        )

        with pytest.raises(McpExecutorError) as excinfo:
            await executor(StepInput(input="hello", previous_step_content="ctx"), {})

        assert str(excinfo.value) == (
            "MCP executor 'oauth-server' failed: Failed to initialize MCP toolkit at https://oauth-server.example.com/mcp"
        )

    @pytest.mark.asyncio
    async def test_transport_error_group_is_reported_by_its_cause(self, monkeypatch: pytest.MonkeyPatch):
        @asynccontextmanager
        async def failing_streamable_http_client(url: str, *, http_client=None, **kwargs):
            raise ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("connection refused")])
            yield  # pragma: no cover

        monkeypatch.setattr(
            "registry_pkgs.workflows.mcp_executor.streamable_http_client", failing_streamable_http_client
        )

        async def fake_headers_provider(server, auth_context):
            return {"Authorization": "Bearer token"}

        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(),
            auth_context={"user_id": "user-42"},
            jwt_config=_jwt_config(),
            mcp_headers_provider=fake_headers_provider,
        )

        with pytest.raises(McpExecutorError, match="^MCP executor 'oauth-server' failed: connection refused$"):
            await executor(StepInput(input="hello", previous_step_content="ctx"), {})

    @pytest.mark.asyncio
    async def test_raises_when_agent_returns_error_status(self, monkeypatch: pytest.MonkeyPatch):
        tool_execution = SimpleNamespace(tool_name="failed_tool", tool_call_error=True, metrics=None)
        fake_agent_instance = SimpleNamespace(
            arun=AsyncMock(
                return_value=SimpleNamespace(
                    content="Unable to locate credentials",
                    status="error",
                    tools=[tool_execution],
                )
            )
        )
        fake_mcp_tools = SimpleNamespace(initialized=True, connect=AsyncMock())

        self._stub_streamable_session(monkeypatch)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.MCPTools", lambda *args, **kwargs: fake_mcp_tools)
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.Agent", lambda **kwargs: fake_agent_instance)
        record_tool_calls = MagicMock()
        monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.record_tool_calls", record_tool_calls)

        async def fake_headers_provider(server, auth_context):
            return {"Authorization": "Bearer token"}

        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(),
            auth_context={"user_id": "user-42"},
            jwt_config=_jwt_config(),
            mcp_headers_provider=fake_headers_provider,
        )

        with pytest.raises(RuntimeError, match="Unable to locate credentials"):
            await executor(StepInput(input="hello", previous_step_content="ctx"), {})

        record_tool_calls.assert_called_once_with("oauth-server", [tool_execution])

    @pytest.mark.asyncio
    async def test_records_the_llm_usage_of_the_agent_run(self, monkeypatch: pytest.MonkeyPatch):
        usage = SimpleNamespace(input_tokens=3000, output_tokens=150)
        record_llm_usage = _patch_agent_and_metrics(monkeypatch, SimpleNamespace(content="done", metrics=usage))
        llm = SimpleNamespace(id="openai/gpt-4o-mini")
        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=llm,
            auth_context={"user_id": "user-42"},
            jwt_config=_jwt_config(),
            mcp_headers_provider=_bearer_headers,
        )

        await executor(StepInput(input="hello", previous_step_content="ctx"), {})

        record_llm_usage.assert_called_once_with(usage, agent_type="mcp", executor_key="oauth-server", model=llm)

    @pytest.mark.asyncio
    async def test_records_llm_usage_before_raising_on_error_status(self, monkeypatch: pytest.MonkeyPatch):
        # The model was reached, so its tokens were used even though the step fails.
        usage = SimpleNamespace(input_tokens=7, output_tokens=1)
        record_llm_usage = _patch_agent_and_metrics(
            monkeypatch, SimpleNamespace(content="Unable to locate credentials", status="error", metrics=usage)
        )
        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(id="openai/gpt-4o-mini"),
            auth_context={"user_id": "user-42"},
            jwt_config=_jwt_config(),
            mcp_headers_provider=_bearer_headers,
        )

        with pytest.raises(RuntimeError, match="Unable to locate credentials"):
            await executor(StepInput(input="hello", previous_step_content="ctx"), {})

        record_llm_usage.assert_called_once()

    @pytest.mark.asyncio
    async def test_failed_llm_usage_record_does_not_fail_the_step(self, monkeypatch: pytest.MonkeyPatch):
        record_llm_usage = _patch_agent_and_metrics(monkeypatch, SimpleNamespace(content="done"))
        record_llm_usage.side_effect = RuntimeError("metrics down")
        executor = make_mcp_executor(
            _mcp_server("oauth-server"),
            llm=SimpleNamespace(id="openai/gpt-4o-mini"),
            auth_context={"user_id": "user-42"},
            jwt_config=_jwt_config(),
            mcp_headers_provider=_bearer_headers,
        )

        output = await executor(StepInput(input="hello", previous_step_content="ctx"), {})

        assert output.success is True
        assert output.content == "done"


async def _bearer_headers(server, auth_context):
    return {"Authorization": "Bearer token"}


def _patch_agent_and_metrics(monkeypatch: pytest.MonkeyPatch, agent_response: SimpleNamespace) -> MagicMock:
    """Patch MCPTools, Agent and the usage recorder; a manual executor then needs nothing else."""
    fake_mcp_tools = SimpleNamespace(initialized=True, connect=AsyncMock())
    fake_agent_instance = SimpleNamespace(arun=AsyncMock(return_value=agent_response))
    monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.MCPTools", lambda *args, **kwargs: fake_mcp_tools)
    monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.Agent", lambda **kwargs: fake_agent_instance)
    record_llm_usage = MagicMock()
    monkeypatch.setattr("registry_pkgs.workflows.mcp_executor.record_llm_usage", record_llm_usage)
    return record_llm_usage
