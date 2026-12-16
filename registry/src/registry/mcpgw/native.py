"""Native MCP request handlers for the registry gateway."""

import logging
from functools import partial

from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    CallToolResult,
    GetPromptRequestParams,
    GetPromptResult,
    InputRequiredResult,
    ListPromptsResult,
    PaginatedRequestParams,
    ReadResourceRequestParams,
    ReadResourceResult,
    TextContent,
)
from pymongo.errors import PyMongoError

from registry_pkgs.core.exceptions import McpGatewayException
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer

from ..constants import McpEntryPoint
from ..core.mcp_downstream import PromptGet, ResourceRead
from ..core.telemetry_decorators import PromptGetMetricsContext, ResourceAccessMetricsContext
from .core.gateway_uri import parse_gateway_resource_uri, rewrite_resource_links
from .core.types import McpAppContext
from .native_prompts import load_prompt_name_map
from .tools.server import execute_server_operation
from .tools.types import build_provenance_meta
from .tools.utils import _extract_authenticated_user_context

logger = logging.getLogger(__name__)

_INVALID_PARAMS_ERROR_TYPES = frozenset({"server_not_found", "access_denied", "server_disabled"})
_DEFAULT_GATEWAY_ERROR_MESSAGE = "Gateway request failed"
_MISSING_USER_CONTEXT_MESSAGE = "Authentication required: missing user context."
_SERVICE_UNAVAILABLE_MESSAGE = "Service temporarily unavailable. Please try again later."


def gateway_error_to_mcp_error(result: CallToolResult, error_type: str) -> MCPError:
    code = INVALID_PARAMS if error_type in _INVALID_PARAMS_ERROR_TYPES else INTERNAL_ERROR
    message = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
    return MCPError(code=code, message=message or _DEFAULT_GATEWAY_ERROR_MESSAGE)


def _render_native_resource(result: ReadResourceResult, server: ExtendedMCPServer) -> ReadResourceResult:
    meta = build_provenance_meta(result.meta, str(server.id), server.path)
    return result.model_copy(update={"meta": meta})


def _render_native_prompt(result: GetPromptResult, server: ExtendedMCPServer) -> GetPromptResult:
    server_id = str(server.id)
    messages = [
        message.model_copy(update={"content": rewrite_resource_links([message.content], server_id)[0]})
        for message in result.messages
    ]
    meta = build_provenance_meta(result.meta, server_id, server.path)
    return result.model_copy(update={"messages": messages, "meta": meta})


async def _read_resource(
    ctx: ServerRequestContext[McpAppContext],
    params: ReadResourceRequestParams,
    *,
    mcp: MCPServer[McpAppContext],
) -> ReadResourceResult | InputRequiredResult:
    try:
        async with ResourceAccessMetricsContext() as metrics:
            parsed = parse_gateway_resource_uri(params.uri)
            if parsed is None:
                metrics.set_error_type("invalid_gateway_uri")
                raise MCPError(
                    code=INVALID_PARAMS,
                    message="Jarvis Registry reads only resource links it returned (jarvis://server/...). "
                    "To read a resource found by discover_servers, call the read_resource tool with its server_id.",
                    data={"uri": params.uri},
                )
            server_id, inner_uri = parsed
            context = Context(request_context=ctx, mcp_server=mcp, input_params=params)
            result = await execute_server_operation(
                context,
                ResourceRead(inner_uri),
                server_id,
                metrics_ctx=metrics,
                render=_render_native_resource,
                entry_point=McpEntryPoint.NATIVE,
            )
            if isinstance(result, CallToolResult):
                raise gateway_error_to_mcp_error(result, metrics.error_type)
            return result
    except McpGatewayException as exc:
        raise MCPError(code=INTERNAL_ERROR, message=str(exc)) from exc


async def _list_prompts(
    ctx: ServerRequestContext[McpAppContext],
    params: PaginatedRequestParams | None,
    *,
    mcp: MCPServer[McpAppContext],
) -> ListPromptsResult:
    if params is not None and params.cursor is not None:
        raise MCPError(code=INVALID_PARAMS, message="Invalid cursor")

    context = Context(request_context=ctx, mcp_server=mcp, input_params=params)
    user_context = _extract_authenticated_user_context(context)
    if user_context is None:
        logger.warning("prompts/list: missing or invalid authenticated user context")
        return ListPromptsResult(prompts=[])

    try:
        prompt_map = await load_prompt_name_map(context, user_context)
    except (RuntimeError, PyMongoError):
        logger.exception("prompts/list: failed to load prompt catalog for user_id=%s", user_context["user_id"])
        return ListPromptsResult(prompts=[])

    prompts = [entry.prompt for entry in prompt_map.values()]
    logger.info("prompts/list: user_id=%s prompt_count=%d", user_context["user_id"], len(prompts))
    return ListPromptsResult(prompts=prompts)


async def _get_prompt(
    ctx: ServerRequestContext[McpAppContext],
    params: GetPromptRequestParams,
    *,
    mcp: MCPServer[McpAppContext],
) -> GetPromptResult | InputRequiredResult:
    context = Context(request_context=ctx, mcp_server=mcp, input_params=params)
    user_context = _extract_authenticated_user_context(context)
    if user_context is None:
        raise MCPError(code=INTERNAL_ERROR, message=_MISSING_USER_CONTEXT_MESSAGE)

    try:
        prompt_map = await load_prompt_name_map(context, user_context)
    except (RuntimeError, PyMongoError) as exc:
        logger.exception("prompts/get: failed to load prompt catalog for user_id=%s", user_context["user_id"])
        raise MCPError(code=INTERNAL_ERROR, message=_SERVICE_UNAVAILABLE_MESSAGE) from exc

    entry = prompt_map.get(params.name)
    if entry is None:
        raise MCPError(
            code=INVALID_PARAMS,
            message=(
                f"Unknown prompt {params.name!r}. "
                "Prompts added or granted after this session started appear after the session is restarted."
            ),
        )

    try:
        async with PromptGetMetricsContext(prompt_name=entry.prompt_name) as metrics:
            result = await execute_server_operation(
                context,
                PromptGet(entry.prompt_name, params.arguments),
                entry.server_id,
                metrics_ctx=metrics,
                render=_render_native_prompt,
                entry_point=McpEntryPoint.NATIVE,
            )
            if isinstance(result, CallToolResult):
                raise gateway_error_to_mcp_error(result, metrics.error_type)
            return result
    except McpGatewayException as exc:
        raise MCPError(code=INTERNAL_ERROR, message=str(exc)) from exc


def register_native_handlers(mcp: MCPServer[McpAppContext]) -> None:
    # The high-level resource API unwraps contents and loses result-level metadata.
    mcp._lowlevel_server.add_request_handler(
        "resources/read", ReadResourceRequestParams, partial(_read_resource, mcp=mcp)
    )
    mcp._lowlevel_server.add_request_handler("prompts/list", PaginatedRequestParams, partial(_list_prompts, mcp=mcp))
    mcp._lowlevel_server.add_request_handler("prompts/get", GetPromptRequestParams, partial(_get_prompt, mcp=mcp))
