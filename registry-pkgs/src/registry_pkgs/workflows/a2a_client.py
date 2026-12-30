from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from time import monotonic
from typing import Any

from a2a.client import ClientConfig, ClientFactory
from a2a.client.base_client import BaseClient
from a2a.client.middleware import ClientCallContext
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.types import (
    AgentCard,
    Message,
    Part,
    Role,
    Task,
    TaskQueryParams,
    TaskState,
    TextPart,
    TransportProtocol,
)
from a2a.utils.artifact import get_artifact_text
from a2a.utils.message import get_message_text
from opentelemetry import baggage, trace

from registry_pkgs.core import a2a_http
from registry_pkgs.core.agentcore_jwt import mint_agentcore_runtime_jwt
from registry_pkgs.core.config import JwtSigningConfig
from registry_pkgs.core.egress import guarded_a2a_client
from registry_pkgs.federation.provider_endpoints import require_agentcore_runtime_url, require_foundry_request_url
from registry_pkgs.models.a2a_agent import TRANSPORT_HTTP_JSON, TRANSPORT_JSONRPC, A2AAgent, pin_interface_urls
from registry_pkgs.models.federation_metadata import (
    AgentCoreA2AFederationMetadata,
    AzureFoundryFederationMetadata,
)
from registry_pkgs.telemetry import get_trace_environment
from registry_pkgs.telemetry.trace_propagation import inject_trace_context

logger = logging.getLogger(__name__)

# Every timeout below derives from _A2A_TASK_BUDGET_SECONDS rather than being set independently:
# each bounds a different layer: credential lifetime, transport read, hard cancellation. The shortest becomes
# the real ceiling, failing in that layer's terms rather than as a clean task timeout. Retune via budget.
_A2A_TASK_BUDGET_SECONDS = 3600
_A2A_JWT_TTL_SECONDS = _A2A_TASK_BUDGET_SECONDS + 300
_A2A_HTTP_TIMEOUT = a2a_http.Timeout(30.0, read=_A2A_TASK_BUDGET_SECONDS)
# Preemptive backstop: a still-streaming send never reaches the poll loop's own check.
_A2A_HARD_TIMEOUT_SECONDS = _A2A_TASK_BUDGET_SECONDS + 60
_LANGFUSE_ENVIRONMENT_BAGGAGE_KEY = "langfuse.environment"
_LANGFUSE_TRACE_NAME_BAGGAGE_KEY = "langfuse.trace.name"
_LANGFUSE_TRACE_TAGS_BAGGAGE_KEY = "langfuse.trace.tags"

HeadersProvider = Callable[[A2AAgent], Awaitable[dict[str, str]]]
ClientProvider = Callable[[A2AAgent], Awaitable[a2a_http.AsyncClient]]
_IN_PROGRESS_STATES: frozenset[TaskState] = frozenset({TaskState.submitted, TaskState.working})

_AGENTCORE_IAM_UNSUPPORTED_MSG = (
    "IAM-authenticated AgentCore A2A runtime is not supported for direct invocation. "
    "Please configure JWT auth on the AgentCore runtime (or use a proxy path that handles SigV4)."
)

_PROTOCOL_MAP: dict[str, TransportProtocol] = {
    TRANSPORT_JSONRPC: TransportProtocol.jsonrpc,
    TRANSPORT_HTTP_JSON: TransportProtocol.http_json,
}


@dataclass
class A2ACallResult:
    """
        Result of a call_a2a invocation.

    message: parts[] Part(RootModel[TextPart | FilePart | DataPart])
    task: list[Artifact] Artifact list[Part]
    """

    message: Message | None = None
    task: Task | None = None
    success: bool = True
    error: str | None = None

    @property
    def task_state(self) -> TaskState | None:
        return self.task.status.state if self.task else None

    def render_text(self) -> str:
        """Flatten the agent response to a single string for non-MCP consumers.

        Order matches the a2a-samples host_agent pattern:
          1. `task.status.message` (agent's status commentary), if present
          2. Each `task.artifact` rendered as `[<name>]\\n<text>`
        Blocks join with blank lines. Files and structured data are omitted —
        callers needing them should inspect `message`/`task` directly.
        """
        if self.message is not None:
            return get_message_text(self.message)
        if self.task is None:
            return ""
        blocks: list[str] = []
        if self.task.status.message is not None:
            status_text = get_message_text(self.task.status.message)
            if status_text:
                blocks.append(status_text)
        for a in self.task.artifacts or []:
            text = get_artifact_text(a, delimiter="")
            if not text:
                continue
            blocks.append(f"[{a.name}]\n{text}" if a.name else text)
        return "\n\n".join(blocks)


def is_agentcore_runtime(agent: A2AAgent) -> bool:
    """Return True when the agent is a federated AWS Bedrock AgentCore runtime."""
    return isinstance(agent.federationMetadata, AgentCoreA2AFederationMetadata)


def is_azure_foundry_runtime(agent: A2AAgent) -> bool:
    """Return True when the agent is a federated Azure AI Foundry hosted agent."""
    return isinstance(agent.federationMetadata, AzureFoundryFederationMetadata)


def _resolve_call_card(agent: A2AAgent) -> AgentCard:
    """Return the card to call: a federated agent is reached only at its provider endpoint."""
    if is_agentcore_runtime(agent):
        require_agentcore_runtime_url(str(agent.card.url))
    elif is_azure_foundry_runtime(agent):
        require_foundry_request_url(str(agent.card.url))
    else:
        return agent.card
    return pin_interface_urls(agent.card)


def get_agentcore_auth_mode(agent: A2AAgent) -> str:
    """Detect AgentCore data-plane auth mode from agent config or metadata."""
    if agent.config and agent.config.runtimeAccess:
        mode = agent.config.runtimeAccess.mode
        return str(mode.value if hasattr(mode, "value") else mode).upper()

    metadata = agent.federationMetadata
    if not isinstance(metadata, AgentCoreA2AFederationMetadata):
        return "IAM"

    config = metadata.authorizerConfiguration or {}
    if not isinstance(config, dict) or not config:
        return "IAM"

    authorizer_type = str(config.get("authorizerType") or config.get("type") or "").strip().upper()
    if authorizer_type in ("JWT", "OAUTH"):
        return "JWT"

    for key in ("customJWTAuthorizerConfiguration", "jwtAuthorizerConfiguration"):
        candidate = config.get(key)
        if isinstance(candidate, dict) and any(v not in (None, "", [], {}, ()) for v in candidate.values()):
            return "JWT"

    return "IAM"


def _make_agentcore_jwt(
    agent: A2AAgent,
    *,
    jwt_config: JwtSigningConfig,
    expires_in_seconds: int = _A2A_JWT_TTL_SECONDS,
) -> str:
    runtime_jwt = None
    if agent.config and agent.config.runtimeAccess and agent.config.runtimeAccess.jwt:
        runtime_jwt = agent.config.runtimeAccess.jwt

    return mint_agentcore_runtime_jwt(
        runtime_jwt,
        subject="jarvis-workflow",
        signing=jwt_config,
        expires_in_seconds=expires_in_seconds,
    )


def agent_base_url(agent: A2AAgent) -> str:
    """Return the agent's base URL from its A2A card."""
    return str(agent.card.url).rstrip("/") if agent.card else "unknown"


def raise_if_iam_unsupported(agent: A2AAgent) -> None:
    """Raise NotImplementedError if the agent uses unsupported IAM auth."""
    if is_agentcore_runtime(agent) and get_agentcore_auth_mode(agent) == "IAM":
        raise NotImplementedError(_AGENTCORE_IAM_UNSUPPORTED_MSG)


def build_headers(agent: A2AAgent, *, jwt_config: JwtSigningConfig) -> dict[str, str]:
    """Build per-call HTTP auth headers for an A2A invocation.

    Only AgentCore-federated runtimes are provisioned to accept our self-signed JWT.
    Other agents have no relationship with our signing key, so we send no unsolicited
    bearer token.
    """
    if is_agentcore_runtime(agent):
        return {
            "Authorization": f"Bearer {_make_agentcore_jwt(agent, jwt_config=jwt_config)}",
            "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": str(uuid.uuid4()),
        }
    return {}


def _extra_call_headers(agent: A2AAgent) -> dict[str, str]:
    """Build per-invocation headers that must stay stable throughout one call_a2a call."""
    if is_agentcore_runtime(agent):
        return {"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": str(uuid.uuid4())}
    return {}


def _inject_traceparent(headers: dict[str, str]) -> dict[str, str]:
    """Return copied headers with the current trace and controlled Langfuse baggage.

    A2A policy (clear inherited baggage, set only the curated Langfuse keys) stays
    local here; the propagation mechanics are shared via ``inject_trace_context``.
    """
    try:
        outbound_context = baggage.clear()
        environment = get_trace_environment()
        if environment is not None:
            outbound_context = baggage.set_baggage(
                _LANGFUSE_ENVIRONMENT_BAGGAGE_KEY,
                environment,
                context=outbound_context,
            )
        span_attributes = getattr(trace.get_current_span(), "attributes", None)
        if isinstance(span_attributes, Mapping):
            trace_name = span_attributes.get(_LANGFUSE_TRACE_NAME_BAGGAGE_KEY)
            if isinstance(trace_name, str) and trace_name:
                outbound_context = baggage.set_baggage(
                    _LANGFUSE_TRACE_NAME_BAGGAGE_KEY,
                    trace_name,
                    context=outbound_context,
                )
            trace_tags = span_attributes.get(_LANGFUSE_TRACE_TAGS_BAGGAGE_KEY)
            if isinstance(trace_tags, (list, tuple)) and trace_tags:
                outbound_context = baggage.set_baggage(
                    _LANGFUSE_TRACE_TAGS_BAGGAGE_KEY,
                    json.dumps(trace_tags, separators=(",", ":")),
                    context=outbound_context,
                )
    except Exception:
        logger.warning("Failed to build A2A Langfuse baggage; sending without it", exc_info=True)
        outbound_context = baggage.clear()
    return inject_trace_context(headers, context=outbound_context)


def _create_message(text: str) -> Message:
    return Message(
        kind="message",
        role=Role.user,
        parts=[Part(root=TextPart(kind="text", text=text))],
        message_id=uuid.uuid4().hex,
    )


def _ensure_a2a_result_fields(result: Any) -> None:
    """Patch common A2A response omissions in-place so a2a-sdk validation passes.

    Azure AI Foundry hosted agents return Task objects whose artifacts omit the
    required ``artifact_id`` field. The a2a-sdk models enforce the field, so we
    synthesize a UUID for any artifact that lacks one. This is a defensive,
    idempotent workaround for a server-side spec deviation.
    """
    if not isinstance(result, dict) or result.get("kind") != "task":
        return
    for artifact in result.get("artifacts") or []:
        # Accept both the camelCase wire alias and the snake_case field name;
        # a2a-sdk models validate either (validate_by_name + validate_by_alias).
        if isinstance(artifact, dict) and not (artifact.get("artifactId") or artifact.get("artifact_id")):
            artifact["artifact_id"] = str(uuid.uuid4())


class _AzureTolerantJsonRpcTransport(JsonRpcTransport):
    """JSON-RPC transport that tolerates Azure Foundry A2A response omissions.

    Overrides the raw request sender so the response body can be sanitized
    before the a2a-sdk strict Pydantic models validate it.
    """

    async def _send_request(
        self,
        rpc_request_payload: dict[str, Any],
        http_kwargs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response_data = await super()._send_request(rpc_request_payload, http_kwargs)
        if isinstance(response_data, dict):
            _ensure_a2a_result_fields(response_data.get("result"))
        return response_data


async def _consume_stream(
    client: BaseClient,
    message: Message,
    *,
    context: ClientCallContext,
) -> Message | Task | None:
    """Drain client.send_message events. Returns the first Message reply,
    the last seen Task, or None if no events were produced.

    Modeled after a2a-samples `RemoteAgentConnections.send_message`. The SDK
    aggregates streaming artifacts onto the yielded Task via ClientTaskManager,
    so `latest_task.artifacts` at the end already reflects the merged state —
    no manual merge needed here.
    """
    latest_task: Task | None = None
    async for event in client.send_message(message, context=context):
        if isinstance(event, Message):
            return event
        task, _ = event
        latest_task = task
    return latest_task


async def _poll_until_terminal(
    client: BaseClient,
    task_id: str,
    *,
    context: ClientCallContext,
    deadline: float,
) -> Task:
    """Poll `client.get_task` until the task leaves the in-progress states.

    `blocking=True` is only a hint; servers may ignore it and return a
    `submitted`/`working` Task immediately. Caller-side polling is the
    documented workaround (see a2a-send-message-1.md, Bug 2). Returns the
    final Task, or raises TimeoutError at `deadline` — an absolute `monotonic()`
    value seeded before the send, so sending and polling share one budget.
    """
    back_offs = (0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
    delay_iter = iter(back_offs)
    while True:
        try:
            delay = next(delay_iter)
        except StopIteration:
            delay = back_offs[-1]

        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError(f"polling timed out after the {_A2A_TASK_BUDGET_SECONDS}s budget for task {task_id!r}")
        await asyncio.sleep(min(delay, remaining))

        task = await client.get_task(TaskQueryParams(id=task_id), context=context)
        if task.status.state not in _IN_PROGRESS_STATES:
            return task


def _result_from_task(task: Task) -> A2ACallResult:
    """Build A2ACallResult from a non-pollable Task.

    Per the A2A spec, both `task.artifacts` and `task.status.message` carry
    content (status.message is the agent's lifecycle commentary; artifacts
    are the deliverables). Either counts toward "has content".

    `success=True` requires `state==completed` AND content present. Other
    shapes return success=False while still surfacing the Task so callers
    can inspect what came back; the error message distinguishes interrupted
    (awaiting input/auth) from terminal-but-not-completed failures.
    """
    state = task.status.state
    has_content = bool(task.artifacts) or task.status.message is not None

    if not has_content:
        return A2ACallResult(
            task=task,
            success=False,
            error=f"A2A agent returned no content (task_state={state.value})",
        )

    if state == TaskState.completed:
        return A2ACallResult(task=task, success=True)

    if state == TaskState.input_required:
        return A2ACallResult(
            task=task,
            success=False,
            error=f"agent paused awaiting additional user input (task_state={state.value}); start a new conversation to provide it",
        )
    if state == TaskState.auth_required:
        return A2ACallResult(
            task=task,
            success=False,
            error=f"agent paused awaiting authentication (task_state={state.value}); start a new conversation to provide it",
        )

    # Remaining: failed / canceled / rejected / unknown.
    detail = get_message_text(task.status.message) if task.status.message is not None else ""
    base = f"task terminated in non-completed state: {state.value}"
    return A2ACallResult(
        task=task,
        success=False,
        error=f"{base} — {detail}" if detail else base,
    )


async def _call_with_open_client(
    client: BaseClient,
    agent_name: str,
    text: str | Message,
    context: ClientCallContext,
) -> A2ACallResult:
    """Run the three-phase consume/poll/build pipeline against an already-open client."""
    deadline = monotonic() + _A2A_TASK_BUDGET_SECONDS

    # 1. drain the event stream.
    msg = text if isinstance(text, Message) else _create_message(text)
    outcome = await _consume_stream(client, msg, context=context)

    if isinstance(outcome, Message):
        logger.debug("← A2A agent %r responded with Message", agent_name)
        return A2ACallResult(message=outcome, success=True)
    if outcome is None:
        logger.warning("← A2A agent %r returned no events", agent_name)
        return A2ACallResult(success=False, error="A2A agent returned no events")

    task = outcome

    # 2. — poll if the agent is still working
    if task.status.state in _IN_PROGRESS_STATES:
        logger.debug("polling task %r from state=%s", task.id, task.status.state.value)
        try:
            task = await _poll_until_terminal(client, task.id, context=context, deadline=deadline)
        except TimeoutError as exc:
            logger.warning("A2A call to %r: %s", agent_name, exc)
            return A2ACallResult(task=task, success=False, error=str(exc))

    # 3. classify the final Task
    result = _result_from_task(task)
    logger.debug(
        "← A2A agent %r finished (state=%s, success=%s)",
        agent_name,
        task.status.state.value,
        result.success,
    )
    return result


async def call_a2a(
    agent: A2AAgent,
    text: str | Message,
    *,
    jwt_config: JwtSigningConfig | None = None,
    httpx_client: a2a_http.AsyncClient | None = None,
    headers_provider: HeadersProvider | None = None,
) -> A2ACallResult:
    """Invoke an A2A agent via the a2a-sdk ClientFactory.

    Transport (jsonrpc / http_json) is selected from agent.config.type.
    Auth headers come from one of two paths:

    * **Workflow path** — caller supplies ``headers_provider`` (and optionally
      ``jwt_config``); headers are built per-call by the provider callback.
    * **Proxy / MCP gateway path** — caller supplies a pre-authenticated
      ``httpx_client`` obtained from ``A2AClientRegistry``; only non-credential
      per-invocation headers are added here.

    Args:
        agent:            A2AAgent document from MongoDB.
        text:             User message string or pre-parsed A2A Message to send.
        jwt_config:       JWT signing config for service-to-agent auth (workflow path).
        httpx_client:     Optional caller-owned client for this invocation, including polling.
        headers_provider: Optional callback that returns auth headers per-call.

    Returns:
        A2ACallResult. ``success=True`` requires content present AND (for the
        Task path) ``task.status.state == completed``.
    """
    agent_name = agent.config.title if agent.config else agent.card.name
    transport_type = (agent.config.type if agent.config else TRANSPORT_JSONRPC).lower()

    if transport_type not in _PROTOCOL_MAP:
        return A2ACallResult(
            success=False,
            error=f"Unsupported transport type '{transport_type}' for agent {agent_name!r}. Supported: {sorted(_PROTOCOL_MAP)}",
        )

    if (
        httpx_client is None
        and headers_provider is None
        and (is_agentcore_runtime(agent) or is_azure_foundry_runtime(agent))
    ):
        provider = getattr(agent.federationMetadata, "providerType", "unknown")
        provider_value = provider.value if hasattr(provider, "value") else provider
        raise ValueError(
            f"call_a2a: httpx_client or headers_provider is required for federated agent {agent.path!r} "
            f"(providerType={provider_value!r})."
        )

    agent_card = _resolve_call_card(agent)
    logger.debug(
        "→ calling A2A agent %r  transport=%s  url=%s  prompt=%r",
        agent_name,
        transport_type,
        str(agent.card.url),
        text[:120] if isinstance(text, str) else f"<Message parts={len(text.parts)}>",
    )

    configured = _PROTOCOL_MAP.get(transport_type, TransportProtocol.jsonrpc)
    # Prefer the admin-configured transport; fall back to the other standard binding
    # so the SDK can negotiate when the card advertises a different transport.
    ordered: list[TransportProtocol] = [configured] + [
        t for t in (TransportProtocol.jsonrpc, TransportProtocol.http_json) if t != configured
    ]

    if headers_provider is not None:
        headers = await headers_provider(agent)
    elif jwt_config is not None:
        headers = build_headers(agent, jwt_config=jwt_config)
    else:
        headers = _extra_call_headers(agent)
    headers = _inject_traceparent(headers)
    context = ClientCallContext(
        state={
            "http_kwargs": {
                "headers": headers,
                "timeout": _A2A_HTTP_TIMEOUT,
            }
        }
    )

    try:
        config = ClientConfig(
            supported_transports=ordered,
            use_client_preference=True,
            httpx_client=httpx_client,
        )

        factory = ClientFactory(config)
        if is_azure_foundry_runtime(agent):
            # Azure AI Foundry agents omit required artifact_id on Task artifacts.
            # Register a tolerant JSON-RPC transport that patches the raw response
            # before the a2a-sdk strict Pydantic models validate it. Only the
            # jsonrpc transport is covered: federation sync always registers
            # Foundry agents with type=jsonrpc, so http_json is unreachable here.
            factory.register(
                TransportProtocol.jsonrpc,
                lambda card, url, cfg, interceptors: _AzureTolerantJsonRpcTransport(
                    cfg.httpx_client or guarded_a2a_client(),
                    card,
                    url,
                    interceptors,
                    cfg.extensions or None,
                ),
            )

        # ClientFactory.create() is annotated -> Client, but always returns BaseClient in a2a-sdk==0.3.24.
        client: BaseClient = factory.create(agent_card)  # type: ignore[assignment]
        try:
            async with asyncio.timeout(_A2A_HARD_TIMEOUT_SECONDS) as hard_timeout:
                if httpx_client is None:
                    async with client:
                        return await _call_with_open_client(client, agent_name, text, context)
                return await _call_with_open_client(client, agent_name, text, context)
        except TimeoutError:
            if not hard_timeout.expired():
                raise  # unrelated TimeoutError; report it as itself, not as our ceiling
            # asyncio.timeout's TimeoutError carries no message; supply one so it isn't empty.
            logger.warning("A2A call to %r hit the %ss hard timeout", agent_name, _A2A_HARD_TIMEOUT_SECONDS)
            return A2ACallResult(
                success=False,
                error=f"A2A invocation cancelled at the {_A2A_HARD_TIMEOUT_SECONDS}s hard timeout",
            )

    except Exception as exc:
        logger.exception("A2A call to %r failed", agent_name)
        return A2ACallResult(success=False, error=str(exc))
