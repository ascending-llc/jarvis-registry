import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from a2a.types import AgentCard

from registry.core.mcp_client import MCPServerData
from registry.services.federation.agentcore_clients import AgentCoreClientProvider
from registry.services.federation.agentcore_runtime import AgentCoreRuntimeInvoker, McpJsonRpcMethodError
from registry_pkgs.federation.provider_endpoints import AgentCoreHostNotAllowedError
from registry_pkgs.models import A2AAgent
from registry_pkgs.models.a2a_agent import AgentConfig
from registry_pkgs.testing.federation_metadata import make_agentcore_a2a_metadata, make_azure_foundry_metadata

_RUNTIME_URL = "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/demo/invocations"
_JWT_METADATA = {
    "runtimeArn": "arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/demo",
    "authorizerConfiguration": {"authorizerType": "JWT"},
}


def _build_invoker() -> AgentCoreRuntimeInvoker:
    class _FakeProvider(AgentCoreClientProvider):
        async def get_runtime_client(self, _region: str, assume_role_arn: str | None = None):
            return object()

        async def get_runtime_credentials_provider(self, _region: str, assume_role_arn: str | None = None):
            return lambda: None

    return AgentCoreRuntimeInvoker(
        client_provider=_FakeProvider(),
        extract_region_from_arn=lambda arn: arn.split(":")[3],
    )


def _build_fake_a2a_agent(*, runtime_arn: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        card=SimpleNamespace(
            name="demo-a2a",
            version="1",
            model_dump=lambda mode="json": {
                "name": "demo-a2a",
                "description": "demo",
                "url": "https://example.com",
                "version": "1",
            },
        ),
        path="/demo",
        config=AgentConfig(title="demo-a2a", description="demo", enabled=True, type="http_json"),
        author="user_demo_id",
        tags=[],
        registeredBy="tester",
        registeredAt=None,
        federationRefId=None,
        federationMetadata=make_agentcore_a2a_metadata(runtime_arn=runtime_arn or ""),
        wellKnown=SimpleNamespace(
            lastSyncStatus=None,
            syncError=None,
            lastSyncAt=None,
            lastSyncVersion=None,
            model_dump=lambda mode="json": {},
        ),
    )


@pytest.mark.unit
class TestAgentCoreRuntimeInvoker:
    def test_next_request_id_returns_unique_strings(self):
        invoker = _build_invoker()
        request_id_1 = invoker._next_request_id()
        request_id_2 = invoker._next_request_id()

        assert isinstance(request_id_1, str)
        assert isinstance(request_id_2, str)
        assert request_id_1 != request_id_2

    def test_detect_agentcore_data_plane_auth_mode_defaults_to_iam(self):
        invoker = _build_invoker()
        assert invoker.detect_agentcore_data_plane_auth_mode(metadata={}) == "IAM"

    def test_detect_agentcore_data_plane_auth_mode_detects_jwt(self):
        invoker = _build_invoker()
        mode = invoker.detect_agentcore_data_plane_auth_mode(
            metadata={"authorizerConfiguration": {"customJWTAuthorizerConfiguration": {"discoveryUrl": "x"}}}
        )
        assert mode == "JWT"

    def test_extract_json_payload_supports_sse_data_line(self):
        payload = 'event: message\ndata: {"jsonrpc":"2.0","result":{"ok":true}}\n\n'
        parsed = AgentCoreRuntimeInvoker._extract_json_payload(payload)
        assert parsed["result"]["ok"] is True

    def test_set_enrichment_error_does_not_add_agentcore_timestamp_to_azure_metadata(self):
        metadata = make_azure_foundry_metadata()

        AgentCoreRuntimeInvoker._set_enrichment_error(metadata, "a2a enrichment failed: boom")

        assert metadata.enrichmentError == "a2a enrichment failed: boom"
        assert "enrichedAt" not in metadata.model_dump(mode="json")

    def test_set_enrichment_error_updates_agentcore_timestamp(self):
        metadata = make_agentcore_a2a_metadata()

        AgentCoreRuntimeInvoker._set_enrichment_error(metadata, "a2a enrichment failed: boom")

        assert metadata.enrichmentError == "a2a enrichment failed: boom"
        assert metadata.enrichedAt is not None

    @pytest.mark.asyncio
    async def test_call_with_runtime_init_retry_async_retries(self):
        invoker = _build_invoker()
        invoker._invoke_runtime_retry_attempts = 2
        invoker._invoke_runtime_retry_delay_seconds = 0
        calls = {"n": 0}

        async def _operation():
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("Runtime initialization time exceeded")
            return {"ok": True}

        result = await invoker._call_with_runtime_init_retry_async(_operation)
        assert result == {"ok": True}
        assert calls["n"] == 2

    @pytest.mark.asyncio
    async def test_initialize_mcp_session_uses_initialize_then_initialized(self, monkeypatch):
        invoker = _build_invoker()
        invoke_mock = AsyncMock(
            return_value=(
                {"protocolVersion": "2025-11-05"},
                "runtime-session-1",
                "mcp-session-1",
                None,
            )
        )
        notification_mock = AsyncMock()
        monkeypatch.setattr(invoker, "_invoke_mcp_jsonrpc", invoke_mock)
        monkeypatch.setattr(invoker, "_send_mcp_notification", notification_mock)

        runtime_session_id, mcp_session_id, protocol_version = await invoker._initialize_mcp_session(
            client=object(),
            runtime_arn="arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo-1",
        )

        assert runtime_session_id == "runtime-session-1"
        assert mcp_session_id == "mcp-session-1"
        assert protocol_version == "2025-11-05"
        invoke_mock.assert_awaited_once()
        assert invoke_mock.await_args.kwargs["method"] == "initialize"
        assert invoke_mock.await_args.kwargs["params"]["clientInfo"]["name"] == "mcp-gateway-registry"
        assert invoke_mock.await_args.kwargs["params"]["protocolVersion"] == "2025-11-25"
        notification_mock.assert_awaited_once()
        assert notification_mock.await_args.kwargs["method"] == "notifications/initialized"
        assert notification_mock.await_args.kwargs["mcp_session_id"] == "mcp-session-1"

    @pytest.mark.asyncio
    async def test_invoke_mcp_runtime_via_sdk_initializes_before_list_calls(self, monkeypatch):
        invoker = _build_invoker()

        class _FakeClient:
            pass

        runtime_client = _FakeClient()
        initialize_mock = AsyncMock(return_value=("runtime-session-1", "mcp-session-1", "2025-11-05"))
        invoked_methods: list[tuple[str, str | None, str | None, str | None]] = []

        async def _fake_invoke_mcp_jsonrpc(**kwargs):
            invoked_methods.append(
                (
                    kwargs["method"],
                    kwargs["runtime_session_id"],
                    kwargs["mcp_session_id"],
                    kwargs["protocol_version"],
                )
            )
            method = kwargs["method"]
            if method == "tools/list":
                return {"tools": []}, "runtime-session-1", "mcp-session-1", "2025-11-05"
            if method == "resources/list":
                return {"resources": []}, "runtime-session-1", "mcp-session-1", "2025-11-05"
            if method == "prompts/list":
                return {"prompts": []}, "runtime-session-1", "mcp-session-1", "2025-11-05"
            if method == "resources/templates/list":
                return {"resourceTemplates": []}, "runtime-session-1", "mcp-session-1", "2025-11-05"
            raise AssertionError(f"unexpected method {method}")

        async def _get_runtime_client(region, assume_role_arn=None):
            assert region == "us-east-1"
            assert assume_role_arn is None
            return runtime_client

        monkeypatch.setattr(invoker, "_get_runtime_client", _get_runtime_client)
        monkeypatch.setattr(invoker, "_initialize_mcp_session", initialize_mock)
        monkeypatch.setattr(invoker, "_invoke_mcp_jsonrpc", _fake_invoke_mcp_jsonrpc)

        result = await invoker._invoke_mcp_runtime_via_sdk(
            metadata={"runtimeArn": "arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo-1"},
            region="us-east-1",
            runtime_detail=None,
        )

        assert result.error_message is None
        initialize_mock.assert_awaited_once_with(
            client=runtime_client,
            runtime_arn="arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo-1",
        )
        assert invoked_methods == [
            ("tools/list", "runtime-session-1", "mcp-session-1", "2025-11-05"),
            ("resources/list", "runtime-session-1", "mcp-session-1", "2025-11-05"),
            ("prompts/list", "runtime-session-1", "mcp-session-1", "2025-11-05"),
            ("resources/templates/list", "runtime-session-1", "mcp-session-1", "2025-11-05"),
        ]
        assert result.resource_templates == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("templates_outcome", "expected"),
        [
            (
                {"resourceTemplates": [{"uriTemplate": "repo://{name}", "name": "repo", "mimeType": "text/plain"}]},
                [
                    {
                        "uriTemplate": "repo://{name}",
                        "name": "repo",
                        "description": None,
                        "mimeType": "text/plain",
                        "annotations": None,
                    }
                ],
            ),
            (McpJsonRpcMethodError("MCP method failed (method=resources/templates/list)", code=-32603), None),
            (McpJsonRpcMethodError("MCP method failed (method=resources/templates/list)", code=-32601), []),
            (ValueError("non-JSON response"), None),
        ],
    )
    async def test_invoke_mcp_runtime_via_sdk_captures_templates_and_tolerates_errors(
        self, monkeypatch, templates_outcome, expected
    ):
        invoker = _build_invoker()

        async def _fake_invoke_mcp_jsonrpc(**kwargs):
            method = kwargs["method"]
            if method == "resources/templates/list":
                if isinstance(templates_outcome, Exception):
                    raise templates_outcome
                return templates_outcome, "rs", "ms", "2025-11-25"
            key = method.split("/")[0]
            return {key: []}, "rs", "ms", "2025-11-25"

        monkeypatch.setattr(invoker, "_get_runtime_client", AsyncMock(return_value=object()))
        monkeypatch.setattr(invoker, "_initialize_mcp_session", AsyncMock(return_value=("rs", "ms", "2025-11-25")))
        monkeypatch.setattr(invoker, "_invoke_mcp_jsonrpc", _fake_invoke_mcp_jsonrpc)

        result = await invoker._invoke_mcp_runtime_via_sdk(
            metadata={"runtimeArn": "arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo-1"},
            region="us-east-1",
            runtime_detail=None,
        )

        assert result.error_message is None
        assert result.tools == []
        assert result.resource_templates == expected

    @pytest.mark.asyncio
    async def test_fetch_mcp_runtime_capabilities_iam_prefers_sdk_success(self, monkeypatch):
        invoker = _build_invoker()
        sdk = MCPServerData(tools=[], resources=[], prompts=[], capabilities={}, error_message=None)
        sdk_mock = AsyncMock(return_value=sdk)
        http_mock = AsyncMock()
        monkeypatch.setattr(invoker, "_invoke_mcp_runtime_via_sdk", sdk_mock)
        monkeypatch.setattr(invoker, "_fetch_mcp_runtime_capabilities_via_http_with_retry", http_mock)

        result = await invoker.fetch_mcp_runtime_capabilities(
            runtime_url="https://example.com/invocations",
            transport_type="streamable-http",
            metadata={"runtimeArn": "arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo"},
            region="us-east-1",
            runtime_detail={"authorizerConfiguration": None},
        )

        assert result is sdk
        sdk_mock.assert_awaited_once()
        http_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fetch_mcp_runtime_capabilities_iam_falls_back_to_http(self, monkeypatch):
        invoker = _build_invoker()
        sdk = MCPServerData(tools=None, resources=None, prompts=None, capabilities=None, error_message="sdk failed")
        http = MCPServerData(tools=[], resources=[], prompts=[], capabilities={}, error_message=None)
        sdk_mock = AsyncMock(return_value=sdk)
        http_mock = AsyncMock(return_value=http)
        monkeypatch.setattr(invoker, "_invoke_mcp_runtime_via_sdk", sdk_mock)
        monkeypatch.setattr(invoker, "_fetch_mcp_runtime_capabilities_via_http_with_retry", http_mock)

        result = await invoker.fetch_mcp_runtime_capabilities(
            runtime_url="https://example.com/invocations",
            transport_type="streamable-http",
            metadata={"runtimeArn": "arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo"},
            region="us-east-1",
            runtime_detail={"authorizerConfiguration": None},
        )

        assert result is http
        sdk_mock.assert_awaited_once()
        http_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_enrich_a2a_agent_uses_runtime_arn_from_metadata(self, monkeypatch):
        invoker = _build_invoker()
        agent = _build_fake_a2a_agent(runtime_arn="arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo")
        monkeypatch.setattr(
            invoker, "fetch_a2a_agent_card", AsyncMock(return_value={"name": "demo-a2a", "version": "2"})
        )
        monkeypatch.setattr(
            A2AAgent,
            "from_a2a_agent_card",
            lambda **_kwargs: SimpleNamespace(
                card=SimpleNamespace(name="demo-a2a", version="2", additional_interfaces=None)
            ),
        )

        await invoker.enrich_a2a_agent(
            agent=agent,
            runtime_detail=agent.federationMetadata.model_dump(mode="json"),
            region="us-east-1",
        )

        assert agent.card.version == "2"
        assert agent.wellKnown is not None
        assert agent.wellKnown.lastSyncStatus == "success"

    @pytest.mark.asyncio
    async def test_enrich_a2a_agent_normalizes_structured_skill_examples(self, monkeypatch):
        invoker = _build_invoker()
        agent = _build_fake_a2a_agent(runtime_arn="arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo")
        monkeypatch.setattr(
            invoker,
            "fetch_a2a_agent_card",
            AsyncMock(
                return_value={
                    "name": "demo-a2a",
                    "version": "2",
                    "skills": [
                        {
                            "id": "fraud-detection",
                            "name": "Fraud Detection",
                            "description": "Scores suspicious traffic",
                            "examples": [
                                {
                                    "input": "Run fraud detection on these URLs",
                                    "output": "Flagged URLs and risk scores",
                                }
                            ],
                        }
                    ],
                }
            ),
        )

        captured: dict[str, object] = {}

        def _fake_from_a2a_agent_card(**kwargs):
            captured["card_data"] = kwargs["card_data"]
            return SimpleNamespace(card=SimpleNamespace(name="demo-a2a", version="2", additional_interfaces=None))

        monkeypatch.setattr(A2AAgent, "from_a2a_agent_card", _fake_from_a2a_agent_card)

        await invoker.enrich_a2a_agent(
            agent=agent,
            runtime_detail=agent.federationMetadata.model_dump(mode="json"),
            region="us-east-1",
        )

        assert captured["card_data"]["skills"][0]["examples"] == [
            "Input: Run fraud detection on these URLs\nOutput: Flagged URLs and risk scores"
        ]

    @pytest.mark.asyncio
    async def test_enrich_a2a_agent_passes_existing_registry_config(self, monkeypatch):
        invoker = _build_invoker()
        agent = _build_fake_a2a_agent(runtime_arn="arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo")
        monkeypatch.setattr(
            invoker, "fetch_a2a_agent_card", AsyncMock(return_value={"name": "demo-a2a", "version": "2"})
        )

        captured: dict[str, object] = {}

        def _fake_from_a2a_agent_card(**kwargs):
            captured["config"] = kwargs["config"]
            return SimpleNamespace(card=SimpleNamespace(name="demo-a2a", version="2", additional_interfaces=None))

        monkeypatch.setattr(A2AAgent, "from_a2a_agent_card", _fake_from_a2a_agent_card)

        await invoker.enrich_a2a_agent(
            agent=agent,
            runtime_detail=agent.federationMetadata.model_dump(mode="json"),
            region="us-east-1",
        )

        assert captured["config"] == agent.config

    @pytest.mark.asyncio
    async def test_enrich_a2a_agent_routes_card_interfaces_to_the_runtime_url(self, monkeypatch):
        invoker = _build_invoker()
        agent = _build_fake_a2a_agent(runtime_arn="arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo")
        runtime_url = "https://example.com"
        monkeypatch.setattr(
            invoker,
            "fetch_a2a_agent_card",
            AsyncMock(
                return_value={
                    "name": "demo-a2a",
                    "description": "demo",
                    "url": "http://127.0.0.1:9000/",
                    "version": "2",
                    "capabilities": {},
                    "defaultInputModes": ["text"],
                    "defaultOutputModes": ["text"],
                    "skills": [],
                    "additionalInterfaces": [
                        {"url": "http://127.0.0.1:9000/", "transport": "JSONRPC"},
                        {"url": "http://127.0.0.1:9000/rest", "transport": "HTTP+JSON"},
                    ],
                }
            ),
        )

        monkeypatch.setattr(
            A2AAgent,
            "from_a2a_agent_card",
            lambda **kwargs: SimpleNamespace(card=AgentCard.model_validate(kwargs["card_data"])),
        )

        await invoker.enrich_a2a_agent(
            agent=agent,
            runtime_detail=agent.federationMetadata.model_dump(mode="json"),
            region="us-east-1",
        )

        assert str(agent.card.url) == runtime_url
        assert [(i.url, i.transport) for i in agent.card.additional_interfaces] == [
            (runtime_url, "JSONRPC"),
            (runtime_url, "HTTP+JSON"),
        ]

    @pytest.mark.asyncio
    async def test_enrich_a2a_agent_skips_when_runtime_arn_missing(self):
        invoker = _build_invoker()
        agent = _build_fake_a2a_agent(runtime_arn=None)

        await invoker.enrich_a2a_agent(agent=agent, runtime_detail={}, region="us-east-1")

        assert agent.wellKnown is not None
        assert agent.wellKnown.lastSyncStatus == "failed"
        assert agent.wellKnown.syncError == "missing runtime ARN for A2A enrichment"
        assert agent.federationMetadata is not None
        assert agent.federationMetadata.enrichmentError == "a2a enrichment failed: missing runtime ARN"

    @pytest.mark.asyncio
    async def test_fetch_mcp_runtime_capabilities_jwt_uses_http_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        invoker = _build_invoker()
        sdk = AsyncMock()
        fetch = AsyncMock(return_value=MCPServerData(tools=[], resources=[], prompts=[], capabilities={}))
        monkeypatch.setattr(invoker, "_invoke_mcp_runtime_via_sdk", sdk)
        monkeypatch.setattr(
            "registry.services.federation.agentcore_runtime.get_tools_and_capabilities_from_server", fetch
        )
        monkeypatch.setattr(
            "registry.services.federation.agentcore_runtime_auth.mint_agentcore_runtime_jwt",
            Mock(return_value="test-token"),
        )

        result = await invoker.fetch_mcp_runtime_capabilities(
            runtime_url=_RUNTIME_URL,
            transport_type="streamable-http",
            metadata=_JWT_METADATA,
            region="us-east-1",
        )

        assert result is fetch.return_value
        sdk.assert_not_awaited()
        fetch.assert_awaited_once()
        assert fetch.await_args.args == (_RUNTIME_URL,)
        assert fetch.await_args.kwargs["headers"] == {"Authorization": "Bearer test-token"}

    @pytest.mark.asyncio
    async def test_call_with_a2a_card_retry_retries_on_retryable_error(self, monkeypatch):
        invoker = _build_invoker()
        invoker._get_agent_card_retry_attempts = 2
        invoker._get_agent_card_retry_delay_seconds = 0

        calls = {"n": 0}

        async def _fake_to_thread(op):
            return op()

        def _operation():
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("GetAgentCard operation returned (502)")
            return {"agentCard": {"name": "ok"}}

        monkeypatch.setattr("registry.services.federation.agentcore_runtime.asyncio.to_thread", _fake_to_thread)

        result = await invoker._call_with_a2a_card_retry(_operation)
        assert result["agentCard"]["name"] == "ok"
        assert calls["n"] == 2

    @pytest.mark.asyncio
    async def test_fetch_a2a_agent_card_uses_runtime_jwt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        card_url = f"{_RUNTIME_URL}/.well-known/agent-card.json"
        http = MagicMock()
        client = http.return_value.__aenter__.return_value
        client.get = AsyncMock(return_value=Mock())
        client.get.return_value.json.return_value = {"name": "demo"}
        monkeypatch.setattr("registry.services.federation.agentcore_runtime.internal_httpx2_client", http)
        monkeypatch.setattr(
            "registry.services.federation.agentcore_runtime_auth.mint_agentcore_runtime_jwt",
            Mock(return_value="test-token"),
        )

        card = await _build_invoker().fetch_a2a_agent_card(
            card_url=card_url, metadata=_JWT_METADATA, region="us-east-1"
        )

        assert card == {"name": "demo"}
        assert http.call_args.kwargs["headers"] == {"Authorization": "Bearer test-token"}
        client.get.assert_awaited_once_with(card_url)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("protocol", ["a2a", "mcp"])
    async def test_jwt_enrichment_requires_provider_host(self, monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
        invoker = _build_invoker()
        sign = Mock()
        http = Mock()
        mcp = AsyncMock()
        monkeypatch.setattr("registry.services.federation.agentcore_runtime_auth.mint_agentcore_runtime_jwt", sign)
        monkeypatch.setattr("registry.services.federation.agentcore_runtime.internal_httpx2_client", http)
        monkeypatch.setattr(
            "registry.services.federation.agentcore_runtime.get_tools_and_capabilities_from_server", mcp
        )

        target = "https://example.test/"
        with pytest.raises(AgentCoreHostNotAllowedError):
            if protocol == "a2a":
                await invoker.fetch_a2a_agent_card(card_url=target, metadata=_JWT_METADATA, region="us-east-1")
            else:
                await invoker.fetch_mcp_runtime_capabilities(
                    runtime_url=target, transport_type="streamable-http", metadata=_JWT_METADATA, region="us-east-1"
                )

        sign.assert_not_called()
        http.assert_not_called()
        mcp.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "code"), [({"code": -32601, "message": "Method not found"}, -32601), ("boom", None)])
async def test_invoke_mcp_jsonrpc_error_carries_jsonrpc_code(error, code):
    invoker = _build_invoker()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "error": error}).encode()
    client = SimpleNamespace(
        invoke_agent_runtime=lambda **_: {"response": body, "statusCode": 200, "contentType": "application/json"}
    )

    with pytest.raises(McpJsonRpcMethodError) as exc_info:
        await invoker._invoke_mcp_jsonrpc(
            client=client,
            runtime_arn="arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo-1",
            method="resources/templates/list",
            params={},
            request_id=1,
            runtime_session_id=None,
            mcp_session_id=None,
            protocol_version=None,
        )

    assert exc_info.value.code == code
    assert isinstance(exc_info.value, ValueError)  # existing callers catch ValueError


_RUNTIME_ARN = "arn:aws:bedrock-agentcore:us-east-1:account-id:runtime/runtime-demo-1"
_ITEM_KEYS = {"resources/list": "resources", "prompts/list": "prompts", "resources/templates/list": "resourceTemplates"}


def _paged_runtime(monkeypatch, invoker, pages: dict[str, list]):
    """Fake the SDK JSON-RPC calls. ``pages[method]`` is a list of page bodies or exceptions, served in order."""
    calls: list[tuple[str, dict]] = []
    served = {method: iter(bodies) for method, bodies in pages.items()}

    async def _fake_invoke_mcp_jsonrpc(**kwargs):
        method = kwargs["method"]
        calls.append((method, kwargs["params"]))
        if method == "tools/list":
            return {"tools": []}, "rs", "ms", "2025-11-25"
        body = next(served[method]) if method in served else {_ITEM_KEYS[method]: []}
        if isinstance(body, Exception):
            raise body
        return body, "rs", "ms", "2025-11-25"

    monkeypatch.setattr(invoker, "_get_runtime_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(invoker, "_initialize_mcp_session", AsyncMock(return_value=("rs", "ms", "2025-11-25")))
    monkeypatch.setattr(invoker, "_invoke_mcp_jsonrpc", _fake_invoke_mcp_jsonrpc)
    return calls


async def _invoke_sdk(invoker) -> MCPServerData:
    return await invoker._invoke_mcp_runtime_via_sdk(metadata={"runtimeArn": _RUNTIME_ARN}, region="us-east-1")


@pytest.mark.asyncio
async def test_sdk_listings_follow_every_page_and_echo_the_cursor(monkeypatch):
    invoker = _build_invoker()
    calls = _paged_runtime(
        monkeypatch,
        invoker,
        {
            "resources/list": [
                {"resources": [{"uri": "a://1"}], "nextCursor": "r/2?x=é"},
                {"resources": [{"uri": "a://2"}]},
            ],
            "prompts/list": [{"prompts": [{"name": "p1"}], "nextCursor": "p2"}, {"prompts": [{"name": "p2"}]}],
            "resources/templates/list": [
                {"resourceTemplates": [{"uriTemplate": "a://{x}"}], "nextCursor": "t2"},
                {"resourceTemplates": [{"uriTemplate": "b://{y}"}]},
            ],
        },
    )

    result = await _invoke_sdk(invoker)

    assert result.error_message is None
    assert [r["uri"] for r in result.resources] == ["a://1", "a://2"]
    assert [p["name"] for p in result.prompts] == ["p1", "p2"]
    assert [t["uriTemplate"] for t in result.resource_templates] == ["a://{x}", "b://{y}"]
    assert [(m, p) for m, p in calls if m != "tools/list"] == [
        ("resources/list", {}),
        ("resources/list", {"cursor": "r/2?x=é"}),
        ("prompts/list", {}),
        ("prompts/list", {"cursor": "p2"}),
        ("resources/templates/list", {}),
        ("resources/templates/list", {"cursor": "t2"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "template_pages",
    [
        # A repeated cursor never loops and never stores a partial listing.
        [{"resourceTemplates": [{"uriTemplate": "a://{x}"}], "nextCursor": "same"}] * 3,
        # A later page failing (even "method not found") keeps the stored templates instead of truncating them.
        [
            {"resourceTemplates": [{"uriTemplate": "a://{x}"}], "nextCursor": "t2"},
            McpJsonRpcMethodError("MCP method failed", code=-32601),
        ],
        [
            {"resourceTemplates": [{"uriTemplate": "a://{x}"}], "nextCursor": "t2"},
            McpJsonRpcMethodError("MCP method failed", code=-32603),
        ],
    ],
)
async def test_sdk_template_listing_failure_after_first_page_keeps_stored_value(monkeypatch, template_pages):
    invoker = _build_invoker()
    _paged_runtime(monkeypatch, invoker, {"resources/templates/list": template_pages})

    result = await _invoke_sdk(invoker)

    assert result.error_message is None
    assert result.resource_templates is None


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["resources/list", "prompts/list"])
async def test_sdk_resource_or_prompt_page_failure_fails_invocation_for_http_fallback(monkeypatch, method):
    invoker = _build_invoker()
    key = _ITEM_KEYS[method]
    _paged_runtime(
        monkeypatch,
        invoker,
        {method: [{key: [{"name": "x", "uri": "a://x"}], "nextCursor": "c2"}, ValueError("boom")]},
    )

    result = await _invoke_sdk(invoker)

    assert result.error_message is not None and result.error_message.startswith("SDK MCP invocation failed")


@pytest.mark.asyncio
async def test_sdk_listing_not_offered_is_a_definite_empty_listing(monkeypatch):
    invoker = _build_invoker()
    not_found = McpJsonRpcMethodError("MCP method failed", code=-32601)
    _paged_runtime(
        monkeypatch,
        invoker,
        {"resources/list": [not_found], "prompts/list": [not_found], "resources/templates/list": [not_found]},
    )

    result = await _invoke_sdk(invoker)

    assert result.error_message is None
    assert result.resources == [] and result.prompts == [] and result.resource_templates == []


@pytest.mark.asyncio
async def test_sdk_listing_uses_one_deadline_for_all_pages(monkeypatch):
    invoker = _build_invoker()
    monkeypatch.setattr("registry.services.federation.agentcore_runtime.MCPClientConfig.TOOLS_TIMEOUT", 0.05)
    _paged_runtime(monkeypatch, invoker, {})
    fake = invoker._invoke_mcp_jsonrpc

    async def _slow_templates(**kwargs):
        if kwargs["method"] == "resources/templates/list":
            await asyncio.sleep(0.03)  # each page fits the deadline; the listing as a whole does not
            return (
                {"resourceTemplates": [{"uriTemplate": "a://{x}"}], "nextCursor": str(uuid.uuid4())},
                "rs",
                None,
                None,
            )
        return await fake(**kwargs)

    monkeypatch.setattr(invoker, "_invoke_mcp_jsonrpc", _slow_templates)

    result = await _invoke_sdk(invoker)

    assert result.error_message is None
    assert result.resource_templates is None
