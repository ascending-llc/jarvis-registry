"""Native MCP resources/*, prompts/* handlers and URI/name codecs for mcpgw.

Exposes downstream snapshot catalogs for resources, resource templates, and prompts directly
over native MCP protocol methods, while executing resources/read and prompts/get through the
gateway's shared ACL, consent, and OAuth pipeline with verbatim native results.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from beanie import PydanticObjectId
from mcp.server.lowlevel.server import ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import MCPError, UrlElicitationRequiredError
from mcp.types import (
    INVALID_PARAMS,
    CallToolResult,
    GetPromptRequestParams,
    GetPromptResult,
    InputRequiredResult,
    ListPromptsResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    PaginatedRequestParams,
    Prompt,
    PromptArgument,
    ReadResourceRequestParams,
    ReadResourceResult,
    Resource,
    ResourceLink,
    ResourceTemplate,
    TextContent,
)

from registry_pkgs.models.extended_access_role import RegistryResourceType
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer, resource_capture_revision

from ..core.mcp_downstream import PromptGet, ResourceRead
from .core.types import McpAppContext
from .prompts import (
    CONNECT_DOWNSTREAM_SERVER_PROMPT_NAME,
    is_server_already_mounted,
    parse_mounted_servers_header,
)
from .skills_extension import (
    SKILL_URI_PREFIX,
    read_gateway_skill_resource,
    register_skills_extension_handlers,
)

logger = logging.getLogger(__name__)

GATEWAY_RESOURCE_PREFIX = "jarvis://server/"
GATEWAY_PROMPT_SEPARATOR = "__"
_PATH_SLASH_TOKEN = "~"
_SAFE_SERVER_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MAX_NATIVE_SERVERS = 100
_MAX_NATIVE_PROMPTS = 100
_MAX_INSTRUCTIONS_SUMMARY_CHARS = 500


def encode_gateway_resource_uri(server_id: str, downstream_uri: str) -> str:
    """Wrap a downstream resource URI or RFC 6570 template under the gateway namespace."""
    if downstream_uri.startswith(GATEWAY_RESOURCE_PREFIX):
        return downstream_uri
    return f"{GATEWAY_RESOURCE_PREFIX}{server_id}/{downstream_uri}"


def decode_gateway_resource_uri(uri: str) -> tuple[str, str] | None:
    """Decode ``jarvis://server/<server_id>/<downstream_uri>`` into ``(server_id, downstream_uri)``."""
    if not uri.startswith(GATEWAY_RESOURCE_PREFIX):
        return None
    remainder = uri[len(GATEWAY_RESOURCE_PREFIX) :]
    server_id, sep, downstream_uri = remainder.partition("/")
    if not sep or not server_id or not downstream_uri:
        return None
    if server_id in (".", "..") or not _SAFE_SERVER_ID_RE.fullmatch(server_id):
        return None
    return server_id, downstream_uri


def encode_gateway_prompt_name(server_path: str, prompt_name: str) -> str:
    """Namespace a downstream prompt name using the server's unique registry path."""
    slug = server_path.strip("/").replace("/", _PATH_SLASH_TOKEN)
    return f"{slug}{GATEWAY_PROMPT_SEPARATOR}{prompt_name}"


def decode_gateway_prompt_name(name: str) -> tuple[str, str] | None:
    """Decode ``<path_slug>__<prompt_name>`` back into ``(server_path, prompt_name)``."""
    slug, sep, prompt_name = name.partition(GATEWAY_PROMPT_SEPARATOR)
    if not sep or not slug or not prompt_name:
        return None
    segments = [seg for seg in slug.split(_PATH_SLASH_TOKEN) if seg]
    if not segments or any(seg in (".", "..") for seg in segments):
        return None
    return "/" + "/".join(segments), prompt_name


def summarize_server_instructions(raw_instructions: Any) -> str | None:
    """Return a trimmed instructions summary bounded to _MAX_INSTRUCTIONS_SUMMARY_CHARS."""
    if not isinstance(raw_instructions, str):
        return None
    cleaned = raw_instructions.strip()
    if not cleaned:
        return None
    if len(cleaned) <= _MAX_INSTRUCTIONS_SUMMARY_CHARS:
        return cleaned
    return cleaned[: _MAX_INSTRUCTIONS_SUMMARY_CHARS - 3].rstrip() + "..."


def rewrite_tool_result_resource_links(result: CallToolResult, server_id: str) -> CallToolResult:
    """Rewrite downstream ResourceLink content blocks so clients can read them via mcpgw resources/read."""
    if not result.content:
        return result
    changed = False
    new_content = []
    for block in result.content:
        if isinstance(block, ResourceLink):
            rewritten = encode_gateway_resource_uri(server_id, str(block.uri))
            if rewritten != str(block.uri):
                changed = True
                new_content.append(block.model_copy(update={"uri": rewritten}))
                continue
        new_content.append(block)
    return result.model_copy(update={"content": new_content}) if changed else result


async def _load_accessible_enabled_servers(
    ctx: ServerRequestContext[McpAppContext],
) -> list[ExtendedMCPServer]:
    """Load enabled MCP servers the caller can VIEW, excluding client-mounted direct servers."""
    request = getattr(ctx, "request", None)
    state = getattr(request, "state", None)
    user_context = getattr(state, "user", None)
    if not isinstance(user_context, dict):
        return []

    lifespan = ctx.lifespan_context
    raw_user_id = user_context.get("user_id")
    try:
        user_id = PydanticObjectId(raw_user_id) if raw_user_id else None
    except (ValueError, TypeError):
        user_id = None

    allowed_ids = await lifespan.acl_service.get_accessible_resource_ids(
        user_id=user_id,
        resource_type=RegistryResourceType.MCP_SERVER.value,
    )
    if not allowed_ids:
        return []

    servers, _ = await lifespan.server_service.list_servers(
        enabled_only=True,
        page=1,
        per_page=_MAX_NATIVE_SERVERS,
        accessible_server_ids=list(allowed_ids),
    )
    mounted = parse_mounted_servers_header(getattr(request, "headers", None))
    if not mounted:
        return servers

    return [
        srv for srv in servers if not is_server_already_mounted({"server_id": str(srv.id), "path": srv.path}, mounted)
    ]


def _extract_error_text(result: CallToolResult) -> str:
    for block in result.content or []:
        if isinstance(block, TextContent) and block.text:
            return block.text
    return "Downstream operation failed"


async def _execute_native_resource_read(
    mcp: MCPServer[McpAppContext],
    ctx: ServerRequestContext[McpAppContext],
    params: ReadResourceRequestParams,
) -> ReadResourceResult | InputRequiredResult:
    from .tools.server import execute_native_resource_read_impl

    uri_str = str(params.uri)
    if uri_str.startswith(SKILL_URI_PREFIX):
        servers = await _load_accessible_enabled_servers(ctx)
        return await read_gateway_skill_resource(servers, uri_str)

    decoded = decode_gateway_resource_uri(uri_str)
    if decoded is None:
        raise MCPError(code=INVALID_PARAMS, message=f"Unknown resource: {params.uri}")
    server_id, downstream_uri = decoded
    context = Context(request_context=ctx, mcp_server=mcp, input_params=params, subscriptions=mcp._subscriptions)
    try:
        result = await execute_native_resource_read_impl(context, server_id, downstream_uri)
    except UrlElicitationRequiredError:
        raise
    if isinstance(result, CallToolResult):
        raise MCPError(code=INVALID_PARAMS, message=_extract_error_text(result))
    return result


async def _execute_native_prompt_get(
    mcp: MCPServer[McpAppContext],
    ctx: ServerRequestContext[McpAppContext],
    params: GetPromptRequestParams,
) -> GetPromptResult | InputRequiredResult:
    from .tools.server import execute_native_prompt_get_impl

    context = Context(request_context=ctx, mcp_server=mcp, input_params=params, subscriptions=mcp._subscriptions)
    if params.name == CONNECT_DOWNSTREAM_SERVER_PROMPT_NAME:
        return await mcp.get_prompt(params.name, params.arguments, context)

    decoded = decode_gateway_prompt_name(params.name)
    if decoded is None:
        raise MCPError(code=INVALID_PARAMS, message=f"Unknown prompt: {params.name}")
    server_path, downstream_prompt_name = decoded

    server = await ctx.lifespan_context.server_service.get_server_by_path(server_path)
    if server is None or not server.id:
        raise MCPError(code=INVALID_PARAMS, message=f"Unknown prompt: {params.name}")

    try:
        result = await execute_native_prompt_get_impl(context, str(server.id), downstream_prompt_name, params.arguments)
    except UrlElicitationRequiredError:
        raise
    if isinstance(result, CallToolResult):
        raise MCPError(code=INVALID_PARAMS, message=_extract_error_text(result))
    return result


def register_native_primitive_handlers(mcp: MCPServer[McpAppContext]) -> None:
    """Register stateless native resources/* and prompts/* handlers on mcpgw."""

    async def handle_list_resources(
        ctx: ServerRequestContext[McpAppContext],
        _params: PaginatedRequestParams | None,
    ) -> ListResourcesResult:
        servers = await _load_accessible_enabled_servers(ctx)
        items: list[Resource] = []
        for srv in servers:
            config = srv.config or {}
            # OAuth servers' concrete resources are per-user and never exposed from shared snapshots.
            if not resource_capture_revision(config):
                continue
            server_id = str(srv.id)
            for raw in config.get("resources") or []:
                uri = raw.get("uri") if isinstance(raw, dict) else None
                if not isinstance(uri, str) or not uri:
                    continue
                items.append(
                    Resource(
                        uri=encode_gateway_resource_uri(server_id, uri),
                        name=str(raw.get("name") or uri),
                        description=raw.get("description"),
                        mimeType=raw.get("mimeType") or raw.get("mime_type"),
                    )
                )
        return ListResourcesResult(resources=items)

    async def handle_list_resource_templates(
        ctx: ServerRequestContext[McpAppContext],
        _params: PaginatedRequestParams | None,
    ) -> ListResourceTemplatesResult:
        servers = await _load_accessible_enabled_servers(ctx)
        items: list[ResourceTemplate] = []
        for srv in servers:
            config = srv.config or {}
            server_id = str(srv.id)
            for raw in config.get("resourceTemplates") or []:
                uri_template = raw.get("uriTemplate") or raw.get("uri_template") if isinstance(raw, dict) else None
                if not isinstance(uri_template, str) or not uri_template:
                    continue
                items.append(
                    ResourceTemplate(
                        uriTemplate=encode_gateway_resource_uri(server_id, uri_template),
                        name=str(raw.get("name") or uri_template),
                        description=raw.get("description"),
                        mimeType=raw.get("mimeType") or raw.get("mime_type"),
                    )
                )
        return ListResourceTemplatesResult(resourceTemplates=items)

    async def handle_read_resource(
        ctx: ServerRequestContext[McpAppContext],
        params: ReadResourceRequestParams,
    ) -> ReadResourceResult | InputRequiredResult:
        return await _execute_native_resource_read(mcp, ctx, params)

    async def handle_list_prompts(
        ctx: ServerRequestContext[McpAppContext],
        _params: PaginatedRequestParams | None,
    ) -> ListPromptsResult:
        items: list[Prompt] = list(await mcp.list_prompts())
        servers = await _load_accessible_enabled_servers(ctx)
        for srv in servers:
            config = srv.config or {}
            for raw in config.get("prompts") or []:
                if len(items) >= _MAX_NATIVE_PROMPTS:
                    break
                name = raw.get("name") if isinstance(raw, dict) else None
                if not isinstance(name, str) or not name:
                    continue
                raw_args = raw.get("arguments") or []
                arguments = [
                    PromptArgument(
                        name=str(arg["name"]),
                        description=arg.get("description"),
                        required=bool(arg.get("required", False)),
                    )
                    for arg in raw_args
                    if isinstance(arg, dict) and arg.get("name")
                ]
                items.append(
                    Prompt(
                        name=encode_gateway_prompt_name(srv.path, name),
                        description=raw.get("description"),
                        arguments=arguments or None,
                    )
                )
            if len(items) >= _MAX_NATIVE_PROMPTS:
                break
        return ListPromptsResult(prompts=items)

    async def handle_get_prompt(
        ctx: ServerRequestContext[McpAppContext],
        params: GetPromptRequestParams,
    ) -> GetPromptResult | InputRequiredResult:
        return await _execute_native_prompt_get(mcp, ctx, params)

    lowlevel = mcp._lowlevel_server
    lowlevel.add_request_handler("resources/list", PaginatedRequestParams, handle_list_resources)
    lowlevel.add_request_handler("resources/templates/list", PaginatedRequestParams, handle_list_resource_templates)
    lowlevel.add_request_handler("resources/read", ReadResourceRequestParams, handle_read_resource)
    lowlevel.add_request_handler("prompts/list", PaginatedRequestParams, handle_list_prompts)
    lowlevel.add_request_handler("prompts/get", GetPromptRequestParams, handle_get_prompt)
    register_skills_extension_handlers(mcp, load_accessible_servers=_load_accessible_enabled_servers)


__all__ = [
    "GATEWAY_PROMPT_SEPARATOR",
    "GATEWAY_RESOURCE_PREFIX",
    "PromptGet",
    "ResourceRead",
    "decode_gateway_prompt_name",
    "decode_gateway_resource_uri",
    "encode_gateway_prompt_name",
    "encode_gateway_resource_uri",
    "register_native_primitive_handlers",
    "rewrite_tool_result_resource_links",
    "summarize_server_instructions",
]
