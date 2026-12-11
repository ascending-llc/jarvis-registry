"""Native MCP request handlers for the registry gateway."""

from functools import partial

from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    CallToolResult,
    InputRequiredResult,
    ReadResourceRequestParams,
    ReadResourceResult,
    TextContent,
)

from registry_pkgs.core.exceptions import McpGatewayException
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer

from ..constants import McpEntryPoint
from ..core.mcp_downstream import ResourceRead
from ..core.telemetry_decorators import ResourceAccessMetricsContext
from .core.gateway_uri import parse_gateway_resource_uri
from .core.types import McpAppContext
from .tools.server import execute_server_operation
from .tools.types import build_provenance_meta

_INVALID_PARAMS_ERROR_TYPES = frozenset({"server_not_found", "access_denied"})
_DEFAULT_GATEWAY_ERROR_MESSAGE = "Gateway request failed"


def gateway_error_to_mcp_error(result: CallToolResult, error_type: str) -> MCPError:
    code = INVALID_PARAMS if error_type in _INVALID_PARAMS_ERROR_TYPES else INTERNAL_ERROR
    message = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
    return MCPError(code=code, message=message or _DEFAULT_GATEWAY_ERROR_MESSAGE)


def _render_native_resource(result: ReadResourceResult, server: ExtendedMCPServer) -> ReadResourceResult:
    meta = build_provenance_meta(result.meta, str(server.id), server.path)
    return result.model_copy(update={"meta": meta})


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


def register_native_handlers(mcp: MCPServer[McpAppContext]) -> None:
    # The high-level resource API unwraps contents and loses result-level metadata.
    mcp._lowlevel_server.add_request_handler(
        "resources/read", ReadResourceRequestParams, partial(_read_resource, mcp=mcp)
    )
