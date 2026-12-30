import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from a2a.types import AgentCapabilities, AgentCard
from agno.workflow import StepInput
from beanie import PydanticObjectId
from pydantic import HttpUrl

from registry_pkgs.core import a2a_http, agentcore_jwt
from registry_pkgs.core.config import JwtSigningConfig
from registry_pkgs.core.egress import per_call_a2a_client
from registry_pkgs.models.a2a_agent import A2AAgent, AgentConfig
from registry_pkgs.models.enums import AgentCoreRuntimeAccessMode, ModelSourceMode
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from registry_pkgs.models.federation import AgentCoreRuntimeAccessConfig, AgentCoreRuntimeJwtConfig
from registry_pkgs.models.model_source import AwsBedrockModelConfig, ModelSource
from registry_pkgs.models.workflow import WorkflowNode
from registry_pkgs.workflows import a2a_client, executor_resolver, model_resolution
from registry_pkgs.workflows import a2a_executor as a2a_exec
from registry_pkgs.workflows.helpers import build_prompt
from registry_pkgs.workflows.types import BUILTIN_EXECUTOR_KEYS, POOL_KEY_PREFIX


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
    return ExtendedMCPServer.model_construct(
        id=PydanticObjectId(),
        serverName=name,
        config=config,
        author=PydanticObjectId(),
    )


def _a2a_agent(
    path: str = "deep-intel",  # Updated: path is now in slug format (no slashes)
    transport: str = "jsonrpc",
    config_url: str = "https://config.example.com/agent",
) -> A2AAgent:
    return A2AAgent.model_construct(
        id=PydanticObjectId(),
        path=path,
        card=AgentCard.model_construct(
            name="Deep Intel",
            description="desc",
            url="https://card.example.com/agent",
            version="1.0.0",
            protocol_version="0.3.0",
            capabilities=AgentCapabilities(),
            defaultInputModes=["text/plain"],
            defaultOutputModes=["text/plain"],
            skills=[],
        ),
        config=AgentConfig(
            title="Configured Agent",
            description="desc",
            url=HttpUrl(config_url),
            enabled=True,
            type=transport,
        ),
        author=PydanticObjectId(),
    )


class _FieldExpr:
    def __init__(self, name: str):
        self.name = name

    def __eq__(self, other):
        return (self.name, "==", other)


@pytest.mark.unit
class TestExecutorResolver:
    """Tests for the orchestration layer"""

    def test_builtin_executor_keys_match_supported_builtins(self) -> None:
        assert frozenset({"echo", "set_value"}) == BUILTIN_EXECUTOR_KEYS

    @staticmethod
    def _patch_beanie_filters(monkeypatch: pytest.MonkeyPatch) -> None:
        """Patch Beanie field expressions used in find_one() calls."""
        monkeypatch.setattr(executor_resolver.ExtendedMCPServer, "serverName", _FieldExpr("serverName"), raising=False)
        monkeypatch.setattr(executor_resolver.A2AAgent, "path", _FieldExpr("path"), raising=False)

    @pytest.mark.asyncio
    async def test_build_executor_registry_deduplicates_model_combinations(self, monkeypatch: pytest.MonkeyPatch):
        seen: list[str] = []

        async def fake_resolve(key: str, **kwargs):
            seen.append(key)
            return f"executor:{key}"

        monkeypatch.setattr(executor_resolver, "_resolve_executor", fake_resolve)
        nodes = [
            WorkflowNode(id="node-a", name="a", executor_key="alpha", step_objective="a"),
            WorkflowNode(id="node-b", name="b", executor_key="beta", step_objective="b"),
            WorkflowNode(id="node-c", name="c", executor_key="alpha", step_objective="c"),
        ]

        registry = await executor_resolver.build_executor_registry(
            nodes,
            auth_context=None,
            jwt_config=_jwt_config(),
            encryption_key=b"key",
            azure_ad_token_provider=None,
        )

        assert seen == ["alpha", "beta"]
        assert set(registry.keys()) == {"node-a", "node-b", "node-c"}
        assert registry["node-a"] is registry["node-c"]
        for key in ("node-a", "node-b", "node-c"):
            assert callable(registry[key])

    @pytest.mark.asyncio
    async def test_build_executor_registry_separates_same_key_with_different_models(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        resolved_with: list[object] = []

        async def fake_resolve(key: str, *, model_source_id, get_default_model, **_kwargs):
            resolved_with.append(model_source_id or await get_default_model())
            return f"executor:{key}:{model_source_id}"

        monkeypatch.setattr(executor_resolver, "_resolve_executor", fake_resolve)
        monkeypatch.setattr(executor_resolver, "resolve_default_workflow_model", AsyncMock(return_value="default"))
        nodes = [
            WorkflowNode(id="default", name="default", executor_key="tool", step_objective="run"),
            WorkflowNode(
                id="override",
                name="override",
                executor_key="tool",
                model_source_id="0" * 24,
                step_objective="run",
            ),
        ]

        registry = await executor_resolver.build_executor_registry(
            nodes,
            auth_context=None,
            jwt_config=_jwt_config(),
            encryption_key=b"key",
            azure_ad_token_provider=None,
        )

        assert resolved_with == ["default", "0" * 24]
        assert registry["default"] is not registry["override"]

    @pytest.mark.asyncio
    async def test_mcp_node_override_threads_resolved_model_into_make_mcp_executor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:

        self._patch_beanie_filters(monkeypatch)
        monkeypatch.setattr(
            executor_resolver.ExtendedMCPServer, "find_one", AsyncMock(return_value=_mcp_server("tool"))
        )
        captured: dict[str, object] = {}

        def fake_make_mcp(mcp_server, *, llm, **kwargs):
            captured["llm"] = llm
            return "mcp-executor"

        monkeypatch.setattr(executor_resolver, "make_mcp_executor", fake_make_mcp)
        override = ModelSource.model_construct(
            id=PydanticObjectId("0" * 24),
            mode=ModelSourceMode.CHAT,
            deletedAt=None,
            providerConfig=AwsBedrockModelConfig(
                awsRegion="us-east-1", modelIdOrArn="override-model", baseModelId="override-model"
            ),
        )
        monkeypatch.setattr(model_resolution.ModelSource, "get", AsyncMock(return_value=override))

        registry = await executor_resolver.build_executor_registry(
            [WorkflowNode(id="n1", name="n", executor_key="tool", model_source_id="0" * 24, step_objective="run")],
            auth_context=None,
            jwt_config=_jwt_config(),
            encryption_key=b"key",
            azure_ad_token_provider=None,
        )

        assert callable(registry["n1"])
        # The MCP executor received the per-node override model, not the default.
        assert captured["llm"].id == "bedrock/override-model"

    @pytest.mark.asyncio
    async def test_pool_node_override_threads_resolved_model_into_selector_llm(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An A2A-pool node's model_source_id must become the pool's selector_llm, not the default."""
        captured: dict[str, object] = {}

        def fake_make_pool(*, node_name, pool_keys, selector_llm, **kwargs):
            captured["selector_llm"] = selector_llm
            return "pool-executor"

        monkeypatch.setattr(executor_resolver, "make_a2a_pool_executor", fake_make_pool)
        override = ModelSource.model_construct(
            id=PydanticObjectId("0" * 24),
            mode=ModelSourceMode.CHAT,
            deletedAt=None,
            providerConfig=AwsBedrockModelConfig(
                awsRegion="us-east-1", modelIdOrArn="override-model", baseModelId="override-model"
            ),
        )
        monkeypatch.setattr(model_resolution.ModelSource, "get", AsyncMock(return_value=override))

        pool_node = WorkflowNode(
            id="p1", name="pool", a2a_pool=["agent-a", "agent-b"], model_source_id="0" * 24, step_objective="run"
        )
        registry = await executor_resolver.build_executor_registry(
            [],
            auth_context=None,
            jwt_config=_jwt_config(),
            encryption_key=b"key",
            azure_ad_token_provider=None,
            pool_nodes=[pool_node],
        )

        # The pool selector LLM is the per-node override, not the default model.
        assert set(registry) == {f"{POOL_KEY_PREFIX}p1"}
        assert captured["selector_llm"].id == "bedrock/override-model"

    @pytest.mark.asyncio
    async def test_resolve_executor_prefers_active_mcp_server(self, monkeypatch: pytest.MonkeyPatch):
        self._patch_beanie_filters(monkeypatch)
        monkeypatch.setattr(
            executor_resolver.ExtendedMCPServer, "find_one", AsyncMock(return_value=_mcp_server("github"))
        )
        monkeypatch.setattr(executor_resolver.A2AAgent, "find_one", AsyncMock(return_value=_a2a_agent("github")))
        monkeypatch.setattr(executor_resolver, "make_mcp_executor", lambda *args, **kwargs: "mcp-executor")
        monkeypatch.setattr(executor_resolver, "make_a2a_executor", lambda *args, **kwargs: "a2a-executor")

        resolved = await executor_resolver._resolve_executor(
            "github",
            node_name="step",
            model_source_id=None,
            get_default_model=AsyncMock(return_value=SimpleNamespace()),
            encryption_key=b"key",
            azure_ad_token_provider=None,
            auth_context=None,
            jwt_config=_jwt_config(),
        )

        assert resolved == "mcp-executor"

    @pytest.mark.asyncio
    async def test_resolve_executor_supports_builtin_echo_without_db_lookup(self, monkeypatch: pytest.MonkeyPatch):
        mcp_find_one = AsyncMock()
        a2a_find_one = AsyncMock()
        monkeypatch.setattr(executor_resolver.ExtendedMCPServer, "find_one", mcp_find_one)
        monkeypatch.setattr(executor_resolver.A2AAgent, "find_one", a2a_find_one)

        resolved = await executor_resolver._resolve_executor(
            "echo",
            node_name="step",
            model_source_id=None,
            get_default_model=AsyncMock(return_value=SimpleNamespace()),
            encryption_key=b"key",
            azure_ad_token_provider=None,
            auth_context=None,
            jwt_config=_jwt_config(),
        )

        output = await resolved(StepInput(input="hello", previous_step_content="ctx"), {"echo_count": 0})

        assert output.success is True
        assert output.content == "hello"
        mcp_find_one.assert_not_awaited()
        a2a_find_one.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resolve_executor_falls_back_to_a2a_agent(self, monkeypatch: pytest.MonkeyPatch):
        self._patch_beanie_filters(monkeypatch)
        find_one = AsyncMock(return_value=_a2a_agent("deep-intel"))
        monkeypatch.setattr(executor_resolver.ExtendedMCPServer, "find_one", AsyncMock(return_value=None))
        monkeypatch.setattr(executor_resolver.A2AAgent, "find_one", find_one)
        captured_agents: list = []

        def fake_make_a2a_executor(agent, *, jwt_config, client_factory=None, headers_provider=None):
            captured_agents.append(agent)
            return "a2a-executor"

        monkeypatch.setattr(executor_resolver, "make_a2a_executor", fake_make_a2a_executor)

        resolved = await executor_resolver._resolve_executor(
            "deep-intel",
            node_name="step",
            model_source_id=None,
            get_default_model=AsyncMock(return_value=SimpleNamespace()),
            encryption_key=b"key",
            azure_ad_token_provider=None,
            auth_context=None,
            jwt_config=_jwt_config(),
        )

        assert resolved == "a2a-executor"
        assert len(captured_agents) == 1
        assert captured_agents[0].path == "deep-intel"  # Path is now normalized (no slashes)
        find_one.assert_awaited_once_with(("path", "==", "deep-intel"), {"config.enabled": True})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["direct", f"{POOL_KEY_PREFIX}pool"])
    async def test_a2a_cookie_is_kept_for_polling_but_not_the_next_execution(
        self, monkeypatch: pytest.MonkeyPatch, key: str
    ) -> None:
        self._patch_beanie_filters(monkeypatch)
        agent = _a2a_agent()
        monkeypatch.setattr(ExtendedMCPServer, "find_one", AsyncMock(return_value=None))
        monkeypatch.setattr(A2AAgent, "find_one", AsyncMock(return_value=agent))
        monkeypatch.setattr(executor_resolver, "resolve_default_workflow_model", AsyncMock(return_value=object()))
        monkeypatch.setattr(a2a_exec, "Agent", MagicMock())
        monkeypatch.setattr(a2a_client.asyncio, "sleep", AsyncMock())
        requests: list[tuple[str, str | None]] = []

        def respond(request: a2a_http.Request) -> a2a_http.Response:
            rpc = json.loads(request.content)
            requests.append((rpc["method"], request.headers.get("cookie")))
            task: dict[str, object] = {"id": "task", "contextId": "ctx", "kind": "task"}
            headers = {}
            if rpc["method"] == "message/send":
                task["status"] = {"state": "submitted"}
                headers["Set-Cookie"] = "session=step; Path=/"
            else:
                task["status"] = {"state": "completed"}
                task["artifacts"] = [{"artifactId": "result", "parts": [{"kind": "text", "text": "done"}]}]
            return a2a_http.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": task}, headers=headers)

        transport = a2a_http.MockTransport(respond)
        factory = MagicMock(side_effect=lambda: per_call_a2a_client(transport))
        registry = await executor_resolver.build_executor_registry(
            [WorkflowNode(id="direct", name="direct", executor_key=agent.path, step_objective="run")],
            pool_nodes=[WorkflowNode(id="pool", name="pool", a2a_pool=[agent.path], step_objective="run")],
            auth_context=None,
            jwt_config=_jwt_config(),
            encryption_key=b"key",
            azure_ad_token_provider=None,
            a2a_client_factory=factory,
        )
        factory.assert_not_called()

        # A retry may reuse the chosen agent and executor, but must start a new HTTP session.
        state = {"a2a_target_pool": agent.path}
        for _ in range(2):
            result = await registry[key](StepInput(input="hello"), state)
            assert result.success, result.error

        assert factory.call_count == 2
        assert requests == [("message/send", None), ("tasks/get", "session=step")] * 2

    @pytest.mark.asyncio
    async def test_single_a2a_executor_ignores_model_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Single-agent A2A construction must not receive or depend on the resolved model."""
        self._patch_beanie_filters(monkeypatch)
        agent = _a2a_agent("deep-intel")
        monkeypatch.setattr(executor_resolver.ExtendedMCPServer, "find_one", AsyncMock(return_value=None))
        monkeypatch.setattr(executor_resolver.A2AAgent, "find_one", AsyncMock(return_value=agent))
        make_a2a = MagicMock(return_value="a2a-executor")
        monkeypatch.setattr(executor_resolver, "make_a2a_executor", make_a2a)

        resolve_override = AsyncMock()
        monkeypatch.setattr(executor_resolver, "resolve_model", resolve_override)
        get_default = AsyncMock(return_value="default-model")

        without_override = await executor_resolver._resolve_executor(
            "deep-intel",
            node_name="step",
            model_source_id=None,
            get_default_model=get_default,
            encryption_key=b"key",
            azure_ad_token_provider=None,
            auth_context=None,
            jwt_config=_jwt_config(),
        )
        with_override = await executor_resolver._resolve_executor(
            "deep-intel",
            node_name="step",
            model_source_id="override-id",
            get_default_model=get_default,
            encryption_key=b"key",
            azure_ad_token_provider=None,
            auth_context=None,
            jwt_config=_jwt_config(),
        )

        assert without_override == with_override == "a2a-executor"
        assert make_a2a.call_count == 2
        assert all("llm" not in call.kwargs for call in make_a2a.call_args_list)
        resolve_override.assert_not_awaited()
        get_default.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resolve_executor_raises_when_key_is_unknown(self, monkeypatch: pytest.MonkeyPatch):
        self._patch_beanie_filters(monkeypatch)
        monkeypatch.setattr(executor_resolver.ExtendedMCPServer, "find_one", AsyncMock(return_value=None))
        monkeypatch.setattr(executor_resolver.A2AAgent, "find_one", AsyncMock(return_value=None))

        with pytest.raises(KeyError, match="executor_key 'unknown' not resolved"):
            await executor_resolver._resolve_executor(
                "unknown",
                node_name="step",
                model_source_id=None,
                get_default_model=AsyncMock(return_value=SimpleNamespace()),
                encryption_key=b"key",
                azure_ad_token_provider=None,
                auth_context=None,
                jwt_config=_jwt_config(),
            )


@pytest.mark.unit
class TestA2AExecutor:
    """Tests for a2a_executor.make_a2a_executor and helpers."""

    def test_make_agentcore_jwt_strips_whitespace_in_config_claims(self, monkeypatch: pytest.MonkeyPatch):
        built_payloads: list[dict] = []

        def fake_build_payload(subject, issuer, audience, expires_in_seconds, extra_claims=None):
            built_payloads.append(
                {
                    "sub": subject,
                    "iss": issuer,
                    "aud": audience,
                    "exp": expires_in_seconds,
                    "extra_claims": extra_claims,
                }
            )
            return {"sub": subject}

        monkeypatch.setattr(agentcore_jwt, "build_jwt_payload", fake_build_payload)
        monkeypatch.setattr(agentcore_jwt, "encode_jwt", lambda *args, **kwargs: "signed-jwt")

        agent = _a2a_agent()
        agent.config.runtimeAccess = AgentCoreRuntimeAccessConfig(
            mode=AgentCoreRuntimeAccessMode.JWT,
            jwt=AgentCoreRuntimeJwtConfig(
                discoveryUrl="https://issuer.example.com/.well-known/openid-configuration",
                audiences=[" jarvis-agentcore "],
                allowedClients=[" Deep Intel "],
                allowedScopes=[" workflows.read ", " workflows.write "],
                customClaims={"agent_name": " Deep Intel "},
            ),
        )

        token = a2a_client._make_agentcore_jwt(agent, jwt_config=_jwt_config(), expires_in_seconds=90)

        assert token == "signed-jwt"
        payload = built_payloads[0]
        assert payload["iss"] == "https://issuer.example.com"
        assert payload["aud"] == "jarvis-agentcore"
        assert payload["exp"] == 90
        assert payload["extra_claims"] == {
            "client_id": "Deep Intel",
            "scope": "workflows.read workflows.write",
            "agent_name": "Deep Intel",
        }

    @pytest.mark.asyncio
    async def test_make_a2a_executor_preserves_message_files_and_data(self, monkeypatch: pytest.MonkeyPatch):
        from a2a.types import DataPart, FilePart, FileWithBytes, Message, Part, Role, TextPart

        from registry_pkgs.workflows.a2a_client import A2ACallResult
        from registry_pkgs.workflows.a2a_executor import make_a2a_executor

        msg = Message(
            kind="message",
            role=Role.agent,
            message_id="m",
            parts=[
                Part(root=TextPart(kind="text", text="done")),
                Part(
                    root=FilePart(
                        kind="file",
                        file=FileWithBytes(
                            bytes="aW1hZ2U=",
                            mimeType="image/jpeg",
                            name="result.jpg",
                        ),
                    )
                ),
                Part(
                    root=FilePart(
                        kind="file",
                        file=FileWithBytes(
                            bytes="dmlkZW8=",
                            mimeType="video/mp4",
                            name="clip.mp4",
                        ),
                    )
                ),
                Part(
                    root=FilePart(
                        kind="file",
                        file=FileWithBytes(
                            bytes="YXVkaW8=",
                            mimeType="audio/mpeg",
                            name="sound.mp3",
                        ),
                    )
                ),
                Part(root=DataPart(kind="data", data={"title": "Result"})),
            ],
        )

        async def fake_call_a2a(*args, **kwargs):
            assert kwargs["httpx_client"] is None
            return A2ACallResult(message=msg, success=True)

        monkeypatch.setattr(a2a_exec, "call_a2a", fake_call_a2a)

        output = await make_a2a_executor(_a2a_agent(), jwt_config=_jwt_config())(StepInput(input="hello"))

        assert output.content == "done"
        assert output.images and output.images[0].mime_type == "image/jpeg"
        assert output.videos and output.videos[0].mime_type == "video/mp4"
        assert output.audio and output.audio[0].mime_type == "audio/mpeg"
        assert output.files and output.files[0].mime_type == "application/json"
        assert '"title": "Result"' in output.files[0].content

    @pytest.mark.asyncio
    async def test_make_a2a_executor_preserves_task_artifact_files_and_data(self, monkeypatch: pytest.MonkeyPatch):
        from a2a.types import Artifact, DataPart, FilePart, FileWithBytes, Part, Task, TaskState, TaskStatus

        from registry_pkgs.workflows.a2a_client import A2ACallResult
        from registry_pkgs.workflows.a2a_executor import make_a2a_executor

        task = Task(
            id="task",
            context_id="ctx",
            kind="task",
            status=TaskStatus(state=TaskState.completed),
            artifacts=[
                Artifact(
                    artifact_id="a1",
                    name="report",
                    parts=[
                        Part(root=DataPart(kind="data", data={"rows": 2})),
                        Part(
                            root=FilePart(
                                kind="file",
                                file=FileWithBytes(
                                    bytes="eyJvayI6IHRydWV9",
                                    mimeType="application/json",
                                    name="report.json",
                                ),
                            )
                        ),
                    ],
                )
            ],
        )

        async def fake_call_a2a(*args, **kwargs):
            return A2ACallResult(task=task, success=True)

        monkeypatch.setattr(a2a_exec, "call_a2a", fake_call_a2a)

        output = await make_a2a_executor(_a2a_agent(), jwt_config=_jwt_config())(StepInput(input="hello"))

        assert output.files and len(output.files) == 2
        data_file = next(f for f in output.files if f.filename == "report-data-1.json")
        assert '"rows": 2' in data_file.content
        report_file = next(f for f in output.files if f.filename == "report.json")
        assert report_file.mime_type == "application/json"

    @pytest.mark.asyncio
    async def test_make_a2a_executor_keeps_unsupported_file_mime_metadata(self, monkeypatch: pytest.MonkeyPatch):
        from a2a.types import FilePart, FileWithBytes, Message, Part, Role

        from registry_pkgs.workflows.a2a_client import A2ACallResult
        from registry_pkgs.workflows.a2a_executor import make_a2a_executor

        msg = Message(
            kind="message",
            role=Role.agent,
            message_id="m",
            parts=[
                Part(
                    root=FilePart(
                        kind="file",
                        file=FileWithBytes(
                            bytes="emlw",
                            # application/x-tar is not in agno 3.1.12's File.valid_mime_types(), so the
                            # executor keeps it in file_type rather than mime_type. (agno 3.1.12 added
                            # application/zip to the valid set, so it would pass straight through.)
                            mimeType="application/x-tar",
                            name="bundle.tar",
                        ),
                    )
                ),
            ],
        )

        async def fake_call_a2a(*args, **kwargs):
            return A2ACallResult(message=msg, success=True)

        monkeypatch.setattr(a2a_exec, "call_a2a", fake_call_a2a)

        output = await make_a2a_executor(_a2a_agent(), jwt_config=_jwt_config())(StepInput(input="hello"))

        assert output.files and output.files[0].filename == "bundle.tar"
        assert output.files[0].mime_type is None
        assert output.files[0].file_type == "application/x-tar"


@pytest.mark.unit
class TestHelpers:
    """Tests for shared workflow helper utilities."""

    def test_build_prompt_falls_back_to_raw_input_without_intention_data(self):
        prompt = build_prompt(StepInput(previous_step_content="ctx", input="hello"))
        empty_prompt = build_prompt(StepInput(previous_step_content=None, input=""))

        assert prompt == "hello"
        assert empty_prompt == "(no input)"


@pytest.mark.unit
class TestA2APoolExecutorQueries:
    """Ensure make_a2a_pool_executor queries use config.enabled."""

    @pytest.mark.asyncio
    async def test_pool_initial_selection_queries_by_config_enabled(self, monkeypatch: pytest.MonkeyPatch):
        """Initial pool query must filter on config.enabled=True."""
        captured_queries: list = []

        async def fake_to_list():
            return []

        class FakeFind:
            def __init__(self, query):
                captured_queries.append(query)

            def to_list(self):
                return fake_to_list()

        # Patch Agent so make_a2a_pool_executor doesn't validate the model arg
        monkeypatch.setattr(a2a_exec, "Agent", lambda **kwargs: SimpleNamespace())
        monkeypatch.setattr(a2a_exec.A2AAgent, "find", FakeFind)

        client_factory = MagicMock()
        executor = a2a_exec.make_a2a_pool_executor(
            node_name="test-pool",
            pool_keys=["agent-a", "agent-b"],
            selector_llm=SimpleNamespace(),
            executor_key=f"{POOL_KEY_PREFIX}test-pool",
            jwt_config=_jwt_config(),
            client_factory=client_factory,
        )

        result = await executor(StepInput(input="hello"), {})

        assert result.success is False  # no agents found → pool resolution failed
        client_factory.assert_not_called()
        assert len(captured_queries) == 1, "expected exactly one find() call"
        query = captured_queries[0]
        assert "status" not in query, f"status filter found in pool query: {query}"
        assert query.get("config.enabled") is True, f"config.enabled=True not in pool query: {query}"
        assert query.get("path") == {"$in": ["agent-a", "agent-b"]}

    @pytest.mark.asyncio
    async def test_pool_retry_path_queries_by_config_enabled(self, monkeypatch: pytest.MonkeyPatch):
        """Retry path (selected_path already cached) must filter on config.enabled=True."""
        captured_args: list = []

        async def fake_find_one(*args, **kwargs):
            captured_args.extend(args)
            return None  # agent gone → triggers error StepOutput

        # Patch Agent so make_a2a_pool_executor doesn't validate the model arg
        monkeypatch.setattr(a2a_exec, "Agent", lambda **kwargs: SimpleNamespace())
        monkeypatch.setattr(a2a_exec.A2AAgent, "find_one", fake_find_one)

        executor = a2a_exec.make_a2a_pool_executor(
            node_name="retry-pool",
            pool_keys=["agent-a"],
            selector_llm=SimpleNamespace(),
            executor_key=f"{POOL_KEY_PREFIX}retry-pool",
            jwt_config=_jwt_config(),
        )

        # Pre-fill cache to simulate retry path
        state = {"a2a_target_retry-pool": "agent-a"}
        result = await executor(StepInput(input="hello"), state)

        assert result.success is False
        assert "not found or disabled" in result.error
        assert len(captured_args) >= 1
        args_str = str(captured_args)
        assert "status" not in args_str, f"status filter found in retry query: {captured_args}"
        assert "config.enabled" in args_str, f"config.enabled not in retry query: {captured_args}"
        assert captured_args[0] == {"path": "agent-a", "config.enabled": True}


@pytest.mark.unit
class TestA2APoolSelectorUsage:
    """The selector's LLM run is recorded under the same executor_key as the pool's invocations."""

    @pytest.mark.asyncio
    async def test_records_the_selector_run_under_the_pool_key(self, monkeypatch: pytest.MonkeyPatch):
        usage = SimpleNamespace(input_tokens=40, output_tokens=2)
        selector_agent = SimpleNamespace(arun=AsyncMock(return_value=SimpleNamespace(content="agent-b", metrics=usage)))
        selector_llm = SimpleNamespace(id="bedrock/override-model")
        record_llm_usage = MagicMock()
        monkeypatch.setattr(a2a_exec, "Agent", lambda **kwargs: selector_agent)
        monkeypatch.setattr(a2a_exec, "record_llm_usage", record_llm_usage)
        monkeypatch.setattr(
            a2a_exec.A2AAgent,
            "find",
            lambda *args, **kwargs: SimpleNamespace(
                to_list=AsyncMock(return_value=[_a2a_agent("agent-a"), _a2a_agent("agent-b")])
            ),
        )
        call_a2a = AsyncMock(return_value=a2a_client.A2ACallResult())
        monkeypatch.setattr(a2a_exec, "call_a2a", call_a2a)
        executor = a2a_exec.make_a2a_pool_executor(
            node_name="pool",
            pool_keys=["agent-a", "agent-b"],
            selector_llm=selector_llm,
            executor_key=f"{POOL_KEY_PREFIX}p1",
            jwt_config=_jwt_config(),
        )

        await executor(StepInput(input="hello"), {})

        record_llm_usage.assert_called_once_with(
            usage, agent_type="a2a_pool", executor_key=f"{POOL_KEY_PREFIX}p1", model=selector_llm
        )
        assert call_a2a.await_args.args[0].path == "agent-b"
        assert call_a2a.await_args.kwargs["httpx_client"] is None

    @pytest.mark.asyncio
    async def test_failed_usage_record_does_not_fail_the_step(self, monkeypatch: pytest.MonkeyPatch):
        selector_agent = SimpleNamespace(
            arun=AsyncMock(return_value=SimpleNamespace(content="agent-a", metrics=SimpleNamespace()))
        )
        monkeypatch.setattr(a2a_exec, "Agent", lambda **kwargs: selector_agent)
        monkeypatch.setattr(a2a_exec, "record_llm_usage", MagicMock(side_effect=RuntimeError("metrics down")))
        monkeypatch.setattr(
            a2a_exec.A2AAgent,
            "find",
            lambda *args, **kwargs: SimpleNamespace(to_list=AsyncMock(return_value=[_a2a_agent("agent-a")])),
        )
        call_a2a = AsyncMock(return_value=a2a_client.A2ACallResult())
        monkeypatch.setattr(a2a_exec, "call_a2a", call_a2a)
        executor = a2a_exec.make_a2a_pool_executor(
            node_name="pool",
            pool_keys=["agent-a"],
            selector_llm=SimpleNamespace(id="bedrock/override-model"),
            executor_key=f"{POOL_KEY_PREFIX}p1",
            jwt_config=_jwt_config(),
        )

        result = await executor(StepInput(input="hello"), {})

        assert result.success is True
        call_a2a.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_retry_on_the_cached_agent_runs_no_selector(self, monkeypatch: pytest.MonkeyPatch):
        selector_agent = SimpleNamespace(arun=AsyncMock())
        record_llm_usage = MagicMock()
        monkeypatch.setattr(a2a_exec, "Agent", lambda **kwargs: selector_agent)
        monkeypatch.setattr(a2a_exec, "record_llm_usage", record_llm_usage)
        monkeypatch.setattr(a2a_exec.A2AAgent, "find_one", AsyncMock(return_value=_a2a_agent("agent-a")))
        monkeypatch.setattr(a2a_exec, "call_a2a", AsyncMock(return_value=a2a_client.A2ACallResult()))
        executor = a2a_exec.make_a2a_pool_executor(
            node_name="pool",
            pool_keys=["agent-a"],
            selector_llm=SimpleNamespace(id="bedrock/override-model"),
            executor_key=f"{POOL_KEY_PREFIX}p1",
            jwt_config=_jwt_config(),
        )

        result = await executor(StepInput(input="hello"), {"a2a_target_pool": "agent-a"})

        assert result.success is True
        selector_agent.arun.assert_not_awaited()
        record_llm_usage.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_default", [False, True])
@pytest.mark.parametrize("kind", ["builtin", "a2a", "mcp", "pool"])
@pytest.mark.parametrize("override", [None, "", "invalid", "missing", "deleted", "embedding", "valid"])
async def test_registry_model_requirements_follow_executor_type(
    monkeypatch: pytest.MonkeyPatch, kind: str, override: str | None, has_default: bool
) -> None:
    from datetime import UTC, datetime

    from registry_pkgs.workflows.types import WorkflowConfigError

    TestExecutorResolver._patch_beanie_filters(monkeypatch)
    monkeypatch.setattr(
        executor_resolver.ExtendedMCPServer,
        "find_one",
        AsyncMock(return_value=_mcp_server("tool") if kind == "mcp" else None),
    )
    monkeypatch.setattr(executor_resolver.A2AAgent, "find_one", AsyncMock(return_value=_a2a_agent("agent")))
    make_mcp = MagicMock(return_value="mcp-executor")
    make_pool = MagicMock(return_value="pool-executor")
    monkeypatch.setattr(executor_resolver, "make_mcp_executor", make_mcp)
    monkeypatch.setattr(executor_resolver, "make_a2a_pool_executor", make_pool)
    monkeypatch.setattr(executor_resolver, "make_a2a_executor", MagicMock(return_value="a2a-executor"))
    source = ModelSource.model_construct(
        id=PydanticObjectId(),
        mode=ModelSourceMode.EMBEDDING if override == "embedding" else ModelSourceMode.CHAT,
        deletedAt=datetime.now(UTC) if override == "deleted" else None,
        providerConfig=AwsBedrockModelConfig(awsRegion="us-east-1", modelIdOrArn="override", baseModelId="override"),
    )
    get_source = AsyncMock(return_value=None if override == "missing" else source)
    monkeypatch.setattr(model_resolution.ModelSource, "get", get_source)
    resolve = AsyncMock(wraps=model_resolution.resolve_model)
    monkeypatch.setattr(executor_resolver, "resolve_model", resolve)
    source_id = override if override in [None, "", "invalid"] else str(source.id)
    node = WorkflowNode(
        id="n1",
        name="model-step",
        executor_key=None if kind == "pool" else ("echo" if kind == "builtin" else "tool"),
        a2a_pool=["agent"] if kind == "pool" else [],
        model_source_id=source_id,
        step_objective="run",
    )
    default_model = SimpleNamespace(id="default-model") if has_default else None
    resolve_default = AsyncMock(return_value=default_model)
    monkeypatch.setattr(executor_resolver, "resolve_default_workflow_model", resolve_default)
    kwargs = {
        "auth_context": None,
        "jwt_config": _jwt_config(),
        "encryption_key": b"key",
        "azure_ad_token_provider": None,
    }

    async def build() -> dict[str, object]:
        return await executor_resolver.build_executor_registry(
            [] if kind == "pool" else [node], pool_nodes=[node] if kind == "pool" else [], **kwargs
        )

    if kind in ["mcp", "pool"] and override != "valid" and not (override is None and has_default):
        with pytest.raises(WorkflowConfigError, match="model-step") as caught:
            await build()
        if source_id is None:
            assert "Select one on the Models page" in str(caught.value)
        else:
            assert source_id in str(caught.value)
            assert isinstance(caught.value.__cause__, WorkflowConfigError)
        make_mcp.assert_not_called()
        make_pool.assert_not_called()
    else:
        registry = await build()
        assert len(registry) == 1
        if kind in ["mcp", "pool"]:
            factory, arg = (make_mcp, "llm") if kind == "mcp" else (make_pool, "selector_llm")
            assert factory.call_args.kwargs[arg].id == ("default-model" if override is None else "bedrock/override")
    if kind in ["builtin", "a2a"]:
        resolve.assert_not_awaited()
        get_source.assert_not_awaited()
        resolve_default.assert_not_awaited()
    elif override is not None:
        resolve_default.assert_not_awaited()
    else:
        resolve_default.assert_awaited_once_with(encryption_key=b"key", azure_ad_token_provider=None)


@pytest.mark.asyncio
async def test_build_executor_registry_caches_default_model_lookup_across_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multiple MCP/pool nodes without overrides must resolve the gateway default only once per build."""
    TestExecutorResolver._patch_beanie_filters(monkeypatch)
    monkeypatch.setattr(
        executor_resolver.ExtendedMCPServer,
        "find_one",
        AsyncMock(side_effect=[_mcp_server("tool-a"), _mcp_server("tool-b")]),
    )
    make_mcp = MagicMock(return_value="mcp-executor")
    make_pool = MagicMock(return_value="pool-executor")
    monkeypatch.setattr(executor_resolver, "make_mcp_executor", make_mcp)
    monkeypatch.setattr(executor_resolver, "make_a2a_pool_executor", make_pool)
    default_model = SimpleNamespace(id="default-model")
    resolve_default = AsyncMock(return_value=default_model)
    monkeypatch.setattr(executor_resolver, "resolve_default_workflow_model", resolve_default)

    registry = await executor_resolver.build_executor_registry(
        [
            WorkflowNode(id="m1", name="mcp-1", executor_key="tool-a", step_objective="run"),
            WorkflowNode(id="m2", name="mcp-2", executor_key="tool-b", step_objective="run"),
        ],
        pool_nodes=[WorkflowNode(id="p1", name="pool-1", a2a_pool=["agent-a"], step_objective="run")],
        auth_context=None,
        jwt_config=_jwt_config(),
        encryption_key=b"key",
        azure_ad_token_provider=None,
    )

    assert len(registry) == 3
    resolve_default.assert_awaited_once_with(encryption_key=b"key", azure_ad_token_provider=None)
    assert all(call.kwargs["llm"] is default_model for call in make_mcp.call_args_list)
    assert make_pool.call_args.kwargs["selector_llm"] is default_model
    # The pool's usage metrics must carry the key its invocations are recorded under.
    assert make_pool.call_args.kwargs["executor_key"] == f"{POOL_KEY_PREFIX}p1"
