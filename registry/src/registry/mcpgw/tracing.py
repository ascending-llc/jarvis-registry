"""Semantic OpenTelemetry tracing for MCP Gateway executions."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from enum import Enum
from functools import wraps
from typing import Any, Concatenate, Literal

from a2a.types import DataPart, FilePart, FileWithBytes, FileWithUri, TextPart
from mcp.server.mcpserver import Context
from mcp.types import (
    Annotations,
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    GetPromptResult,
    ImageContent,
    InputRequiredResult,
    PromptMessage,
    ReadResourceResult,
    ResourceLink,
    TextContent,
    TextResourceContents,
)
from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode
from pydantic import AnyUrl, BaseModel

from registry_pkgs.telemetry.span_attributes import TRACE_APP, clean_span_attributes, set_span_attributes

from ..constants import ExecutionOutcome
from ..core.mcp_downstream import DownstreamOperation, PromptGet, ResourceRead, ToolCall
from .core.types import McpAppContext
from .tools.utils import get_client_params

logger = logging.getLogger(__name__)

DiscoveryKind = Literal["mcp", "a2a"]

_TOOL_SPAN_NAME = "mcp.tool.execute"
_TOOL_TRACE_NAME = "McpRun"
_AGENT_SPAN_NAME = "a2a.agent.execute"
_AGENT_TRACE_NAME = "AgentRun"
_DISCOVERY_OPERATIONS = {
    "mcp": ("mcp.discovery", "McpDiscovery", "discover_servers", "mcp"),
    "a2a": ("a2a.discovery", "AgentDiscovery", "discover_agents", "agent"),
}
_SERVER_OPERATIONS = {
    ToolCall: (_TOOL_SPAN_NAME, _TOOL_TRACE_NAME, "mcp_tool"),
    ResourceRead: ("mcp.resource.read", "McpResourceRead", "mcp_resource"),
    PromptGet: ("mcp.prompt.get", "McpPromptGet", "mcp_prompt"),
}
_TRACER = trace.get_tracer("registry.mcpgw")
_RAW_PYTHON_BYTES_OMITTED = "[RAW PYTHON BYTES OMITTED]"
_TRACE_MODEL_FIELDS: dict[type[BaseModel], tuple[str, ...]] = {
    Annotations: ("audience", "priority"),
    AudioContent: ("type", "mime_type", "annotations"),
    BlobResourceContents: ("uri", "mime_type"),
    CallToolResult: ("content", "structured_content", "is_error"),
    DataPart: ("kind", "data"),
    EmbeddedResource: ("type", "resource", "annotations"),
    FilePart: ("kind", "file"),
    FileWithBytes: ("name", "mime_type"),
    FileWithUri: ("name", "mime_type", "uri"),
    GetPromptResult: ("description", "messages"),
    ImageContent: ("type", "mime_type", "annotations"),
    InputRequiredResult: ("result_type",),
    PromptMessage: ("role", "content"),
    ReadResourceResult: ("contents",),
    ResourceLink: ("type", "name", "title", "uri", "description", "mime_type", "size", "annotations"),
    TextContent: ("type", "text", "annotations"),
    TextPart: ("kind", "text"),
    TextResourceContents: ("uri", "mime_type", "text"),
}


def _project_model_fields(value: BaseModel) -> dict[str, Any]:
    fields = _TRACE_MODEL_FIELDS.get(type(value))
    if fields is None:
        raise TypeError(f"Unsupported trace model type: {type(value).__name__}")
    projected: dict[str, Any] = {}
    for field_name in fields:
        field_value = getattr(value, field_name)
        if field_value is None:
            continue
        field_info = type(value).model_fields[field_name]
        alias = field_info.serialization_alias or field_info.alias
        key = alias if isinstance(alias, str) else field_name
        projected[key] = _project_trace_value(field_value)
    return projected


def _build_agent_trace_input(agent_id: str, message: Any) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "message": {"parts": message.parts},
    }


def _build_tool_trace_input(tool_name: str, server_id: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "arguments": arguments,
        "server_id": server_id,
        "tool_name": tool_name,
    }


def _project_trace_value(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _project_model_fields(value)

    if isinstance(value, dict):
        return {str(key): _project_trace_value(item) for key, item in value.items()}

    if isinstance(value, (list, tuple)):
        return [_project_trace_value(item) for item in value]

    if isinstance(value, bytes):
        # This is an unexpected in-process Python value inside selected business data,
        # not one of the protocol-defined base64 string fields omitted above.
        return _RAW_PYTHON_BYTES_OMITTED

    if isinstance(value, AnyUrl):
        return str(value)

    if isinstance(value, Enum):
        return _project_trace_value(value.value)

    if isinstance(value, str):
        return value

    if value is None or isinstance(value, (bool, int, float)):
        return value

    raise TypeError(f"Unsupported trace value type: {type(value).__name__}")


def _serialize_trace_value(value: Any) -> str:
    serialized = _project_trace_value(value)
    return json.dumps(serialized, ensure_ascii=False, separators=(",", ":"))


async def _extract_caller_identity(ctx: Context[McpAppContext]) -> dict[str, Any]:
    try:
        request_context = getattr(ctx, "request_context", None)
        request = getattr(request_context, "request", None)
        state = getattr(request, "state", None)
        user_context = getattr(state, "user", None)
        identity: dict[str, Any] = {
            "authenticated": isinstance(user_context, dict) and bool(user_context.get("user_id")),
            "request_id": getattr(ctx, "request_id", None),
        }
        if isinstance(user_context, dict):
            identity.update(
                {
                    "auth_method": user_context.get("auth_method"),
                    "auth_provider": user_context.get("provider"),
                    "auth_source": user_context.get("auth_source"),
                    "oauth_client_id": user_context.get("client_id"),
                    "user_id": user_context.get("user_id"),
                    "username": user_context.get("username"),
                }
            )

        client_params = await get_client_params(ctx)
        if client_params is not None:
            identity["mcp_client_name"] = client_params.client_info.name
            identity["mcp_client_version"] = client_params.client_info.version

        return clean_span_attributes(identity)
    except Exception:
        logger.warning("Failed to extract caller identity for tracing", exc_info=True)
        return {}


async def _caller_attributes(ctx: Context[McpAppContext]) -> dict[str, Any]:
    identity = await _extract_caller_identity(ctx)
    return clean_span_attributes(
        {
            "langfuse.user.id": identity.get("user_id"),
            "langfuse.trace.metadata.username": identity.get("username"),
            "langfuse.trace.metadata.oauthClientId": identity.get("oauth_client_id"),
            "langfuse.trace.metadata.mcpClientName": identity.get("mcp_client_name"),
            "langfuse.trace.metadata.mcpClientVersion": identity.get("mcp_client_version"),
            "langfuse.trace.metadata.authMethod": identity.get("auth_method"),
            "langfuse.trace.metadata.authProvider": identity.get("auth_provider"),
            "langfuse.trace.metadata.authSource": identity.get("auth_source"),
            "langfuse.trace.metadata.requestId": identity.get("request_id"),
            "registry.caller.authenticated": identity.get("authenticated"),
        }
    )


async def _build_trace_attributes(
    ctx: Context[McpAppContext],
    *,
    observation_type: str,
    trace_name: str,
    tags: list[str],
    operation_type: str,
) -> dict[str, Any]:
    return {
        **await _caller_attributes(ctx),
        "langfuse.observation.type": observation_type,
        "langfuse.trace.name": trace_name,
        "langfuse.trace.tags": tags,
        "langfuse.trace.metadata.app": TRACE_APP,
        "langfuse.trace.metadata.operationType": operation_type,
        "registry.operation.type": operation_type,
    }


def _trace_tags(operation: str) -> list[str]:
    return [TRACE_APP, operation]


def _set_serialized_attribute(
    span: Span,
    key: str,
    value: Any = None,
    *,
    projection: Callable[[], Any] | None = None,
) -> None:
    try:
        if span.is_recording():
            trace_value = projection() if projection is not None else value
            span.set_attribute(key, _serialize_trace_value(trace_value))
    except Exception as exc:
        logger.warning("Failed to project, serialize, or set trace attribute %s", key, exc_info=True)
        try:
            if span.is_recording():
                span.add_event(
                    "registry.tracing.attribute.error",
                    attributes={
                        "exception.type": type(exc).__name__,
                        "registry.tracing.attribute": key,
                    },
                )
        except Exception:
            logger.warning("Failed to record trace attribute error event for %s", key, exc_info=True)


def _record_result(
    span: Span,
    result: CallToolResult | InputRequiredResult | ReadResourceResult | GetPromptResult,
) -> ExecutionOutcome:
    _set_serialized_attribute(span, "langfuse.observation.output", result)
    # A URL elicitation delivered as an input_required tool result is neither a success nor an error: the
    # call is paused awaiting the client's retry. Record it as not successful without an ERROR span status.
    if isinstance(result, InputRequiredResult):
        return ExecutionOutcome.INPUT_REQUIRED
    if isinstance(result, (ReadResourceResult, GetPromptResult)):
        return ExecutionOutcome.SUCCESS
    success = result.is_error is not True
    if success:
        return ExecutionOutcome.SUCCESS
    try:
        span.set_status(Status(StatusCode.ERROR, "MCP operation returned an error result"))
    except Exception:
        logger.error("failed to set OTEL span status to ERROR when MCP operation returned an error result")
    return ExecutionOutcome.FAILURE


def trace_discovery(
    func: Callable[
        [Context[McpAppContext], str, int, str, list[str], DiscoveryKind],
        Awaitable[list[dict[str, Any]]],
    ],
) -> Callable[
    [Context[McpAppContext], str, int, str, list[str], DiscoveryKind],
    Awaitable[list[dict[str, Any]]],
]:
    """Trace one Registry MCP or A2A capability discovery operation."""

    @wraps(func)
    async def wrapper(
        ctx: Context[McpAppContext],
        query: str,
        top_n: int,
        search_type: str,
        type_list: list[str],
        discovery_kind: DiscoveryKind,
    ) -> list[dict[str, Any]]:
        span_name, trace_name, tool_name, tag = _DISCOVERY_OPERATIONS[discovery_kind]
        operation_type = f"{discovery_kind}_discovery"
        attributes = {
            **await _build_trace_attributes(
                ctx,
                observation_type="tool",
                trace_name=trace_name,
                tags=[*_trace_tags(tag), "discovery"],
                operation_type=operation_type,
            ),
            "mcp.tool.name": tool_name,
        }
        trace_input = {
            "query": query,
            "search_type": search_type,
            "top_n": top_n,
            "type_list": type_list,
        }
        with _TRACER.start_as_current_span(span_name, attributes=clean_span_attributes(attributes)) as span:
            _set_serialized_attribute(span, "langfuse.observation.input", trace_input)
            success = False
            try:
                results = await func(ctx, query, top_n, search_type, type_list, discovery_kind)
                _set_serialized_attribute(span, "langfuse.observation.output", results)
                success = True
                return results
            finally:
                set_span_attributes(span, {"registry.operation.success": success})

    return wrapper


def _build_server_trace_input(operation: DownstreamOperation, server_id: str) -> dict[str, Any]:
    if isinstance(operation, ToolCall):
        return _build_tool_trace_input(operation.tool_name, server_id, operation.arguments)
    if isinstance(operation, ResourceRead):
        return {"server_id": server_id, "resource_uri": operation.uri}
    return {"server_id": server_id, "prompt_name": operation.name, "arguments": operation.arguments}


def trace_server_operation[**P](
    func: Callable[
        Concatenate[Context[McpAppContext], DownstreamOperation, str, P],
        Awaitable[CallToolResult | InputRequiredResult],
    ],
) -> Callable[
    Concatenate[Context[McpAppContext], DownstreamOperation, str, P],
    Awaitable[CallToolResult | InputRequiredResult],
]:
    """Trace the shared pipeline without changing its arguments, return values or exceptions.

    Rendering happens inside the decorated function, so _record_result sees only gateway
    CallToolResult / InputRequiredResult objects, never native resource or prompt results.
    """

    @wraps(func)
    async def wrapper(
        ctx: Context[McpAppContext],
        operation: DownstreamOperation,
        server_id: str,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> CallToolResult | InputRequiredResult:
        # 1. Select stable span settings from the operation type, preserving the tool contract.
        span_name, trace_name, operation_type = _SERVER_OPERATIONS[type(operation)]
        attributes = {
            **await _build_trace_attributes(
                ctx,
                observation_type="tool",
                trace_name=trace_name,
                tags=_trace_tags("mcp"),
                operation_type=operation_type,
            ),
            "mcp.server.id": server_id,
        }
        # 2. Add operation identifiers; keep resource URIs and prompt arguments in serialized input.
        if isinstance(operation, ToolCall):
            attributes["mcp.tool.name"] = operation.tool_name
        elif isinstance(operation, PromptGet):
            attributes["mcp.prompt.name"] = operation.name
        with _TRACER.start_as_current_span(span_name, attributes=clean_span_attributes(attributes)) as span:
            # 3. Project input lazily through the existing safe serialization boundary.
            _set_serialized_attribute(
                span,
                "langfuse.observation.input",
                projection=lambda: _build_server_trace_input(operation, server_id),
            )
            outcome = ExecutionOutcome.FAILURE
            try:
                # 4. Forward metrics/render kwargs unchanged and record the final gateway result.
                result = await func(ctx, operation, server_id, *args, **kwargs)
                outcome = _record_result(span, result)
                return result
            finally:
                # 5. Record failure on exceptions/cancellation without intercepting their propagation.
                set_span_attributes(
                    span,
                    {
                        "registry.operation.success": outcome is ExecutionOutcome.SUCCESS,
                        "registry.operation.outcome": outcome.value,
                    },
                )

    return wrapper


def trace_agent_execution[AgentMessageT](
    func: Callable[
        [str, AgentMessageT, Context[McpAppContext]],
        Awaitable[CallToolResult | InputRequiredResult],
    ],
) -> Callable[
    [str, AgentMessageT, Context[McpAppContext]],
    Awaitable[CallToolResult | InputRequiredResult],
]:
    """Trace one downstream A2A agent execution with trace-relevant input and output."""

    @wraps(func)
    async def wrapper(
        agent_id: str,
        message: AgentMessageT,
        ctx: Context[McpAppContext],
    ) -> CallToolResult | InputRequiredResult:
        attributes = {
            **await _build_trace_attributes(
                ctx,
                observation_type="agent",
                trace_name=_AGENT_TRACE_NAME,
                tags=_trace_tags("agent"),
                operation_type="a2a_agent",
            ),
            "a2a.agent.id": agent_id,
        }
        with _TRACER.start_as_current_span(_AGENT_SPAN_NAME, attributes=clean_span_attributes(attributes)) as span:
            _set_serialized_attribute(
                span,
                "langfuse.observation.input",
                projection=lambda: _build_agent_trace_input(agent_id, message),
            )
            outcome = ExecutionOutcome.FAILURE
            try:
                result = await func(agent_id, message, ctx)
                outcome = _record_result(span, result)
                return result
            finally:
                set_span_attributes(
                    span,
                    {
                        "registry.operation.success": outcome is ExecutionOutcome.SUCCESS,
                        "registry.operation.outcome": outcome.value,
                    },
                )

    return wrapper
