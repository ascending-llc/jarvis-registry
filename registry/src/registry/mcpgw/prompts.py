"""Native gateway prompts and safe direct-connect proxy URL helpers for mcpgw."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Annotated, Any
from urllib.parse import quote, urlparse

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import Field

from ..core.config import settings

CONNECT_DOWNSTREAM_SERVER_PROMPT_NAME = "connect_downstream_server"
GET_DIRECT_CONNECT_GUIDE_TOOL_NAME = "get_direct_connect_guide"
DIRECT_CONNECT_ALIAS_PREFIX = "jarvis-"
OAUTH_LOGIN_TIMEOUT_SECONDS = 180
MOUNTED_SERVERS_HEADER = "x-jarvis-mounted-servers"

_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._~:@-]+$")
_FORBIDDEN_URL_CHARS = frozenset(" \t\r\n\"'`$;|&<>\\")


def _normalize_server_path(server_path: str | None) -> str | None:
    """Validate and normalize a Registry server path such as '/github' or '/mcp/github'."""
    if not isinstance(server_path, str):
        return None
    raw = server_path.strip()
    if not raw or "://" in raw or "?" in raw or "#" in raw:
        return None
    if any(ch in _FORBIDDEN_URL_CHARS for ch in raw):
        return None
    segments = [segment for segment in raw.split("/") if segment]
    if not segments:
        return None
    for segment in segments:
        if segment in (".", "..") or not _SAFE_PATH_SEGMENT_RE.fullmatch(segment):
            return None
    return "/" + "/".join(segments)


def build_direct_proxy_url(user_id: str | None, server_path: str | None) -> str | None:
    """Build a per-user Registry direct-connect Streamable HTTP URL, or None if inputs are invalid.

    The URL is always anchored to ``settings.registry_url`` so untrusted downstream metadata can
    never smuggle an external origin into client registration commands.
    """
    if not isinstance(user_id, str):
        return None
    clean_user_id = user_id.strip()
    if not clean_user_id or "/" in clean_user_id or clean_user_id in (".", ".."):
        return None
    if any(ch in _FORBIDDEN_URL_CHARS for ch in clean_user_id):
        return None

    normalized_path = _normalize_server_path(server_path)
    if normalized_path is None:
        return None

    base_url = settings.registry_url.rstrip("/")
    if not base_url:
        return None

    encoded_user_id = quote(clean_user_id, safe="")
    return f"{base_url}/proxy/server/{encoded_user_id}{normalized_path}"


def validate_server_name(server_name: str) -> str:
    """Validate a CLI-safe MCP server alias."""
    cleaned = server_name.strip()
    if not _SERVER_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            "server_name must start with an alphanumeric character and contain only "
            "letters, digits, '.', '_' or '-' (max 64 chars)."
        )
    return cleaned


def build_direct_connect_alias(server_name: str) -> str:
    """Return the global MCP config alias for a Registry direct-connect server (``jarvis-<name>``)."""
    safe_name = validate_server_name(server_name)
    lowered = safe_name.lower()
    if lowered.startswith(("jarvis-", "jarvis_")):
        return safe_name
    prefixed = f"{DIRECT_CONNECT_ALIAS_PREFIX}{safe_name}"
    return prefixed[:64]


def validate_direct_proxy_url(direct_proxy_url: str) -> str:
    """Ensure a caller-supplied URL strictly points to this Registry's /proxy/server/ endpoint."""
    cleaned = direct_proxy_url.strip()
    if not cleaned:
        return ""
    if any(ch in _FORBIDDEN_URL_CHARS for ch in cleaned):
        raise ValueError("direct_proxy_url contains forbidden characters.")

    parsed = urlparse(cleaned)
    base = urlparse(settings.registry_url.rstrip("/"))
    expected_prefix = f"{base.path.rstrip('/')}/proxy/server/"

    if parsed.scheme not in ("http", "https") or parsed.scheme != base.scheme or parsed.netloc != base.netloc:
        raise ValueError("direct_proxy_url must use the same origin as the Registry gateway.")
    if parsed.params or parsed.query or parsed.fragment:
        raise ValueError("direct_proxy_url must not include query parameters or fragments.")
    if not parsed.path.startswith(expected_prefix):
        raise ValueError("direct_proxy_url must target the Registry /proxy/server/ path.")

    remainder = parsed.path[len(expected_prefix) :]
    parts = remainder.split("/")
    if len(parts) < 2 or any(not part or part in (".", "..") for part in parts):
        raise ValueError("direct_proxy_url must include both user_id and server_path segments.")

    return cleaned


def parse_mounted_servers_header(headers: Mapping[str, str] | None) -> frozenset[str]:
    """Extract normalized server IDs and paths from the X-Jarvis-Mounted-Servers header."""
    if not headers:
        return frozenset()
    raw_value: str | None = None
    for key, value in headers.items():
        if key.lower() == MOUNTED_SERVERS_HEADER:
            raw_value = value
            break
    if not raw_value:
        return frozenset()

    mounted: set[str] = set()
    for token in raw_value.split(","):
        cleaned = token.strip()
        if not cleaned:
            continue
        mounted.add(cleaned)
        normalized = _normalize_server_path(cleaned)
        if normalized is not None:
            mounted.add(normalized)
    return frozenset(mounted)


def is_server_already_mounted(item: dict[str, Any], mounted: frozenset[str]) -> bool:
    """Return True when a discovery item matches a server already direct-connected by the client."""
    if not mounted:
        return False
    server_id = item.get("server_id")
    if isinstance(server_id, str) and server_id.strip() in mounted:
        return True
    normalized_path = _normalize_server_path(item.get("path"))
    return normalized_path is not None and normalized_path in mounted


def render_connect_downstream_server_prompt(
    server_name: str,
    direct_proxy_url: str = "",
) -> str:
    """Build the client-agnostic direct-connect guidance prompt targeting global MCP configuration."""
    safe_name = validate_server_name(server_name)
    direct_alias = build_direct_connect_alias(safe_name)
    safe_url = validate_direct_proxy_url(direct_proxy_url)

    url_placeholder = safe_url or f"<direct_proxy_url for {safe_name} from discover_servers>"
    url_source_step = (
        f"- Target direct-connect URL (Streamable HTTP): `{safe_url}`\n"
        if safe_url
        else (
            f'- `direct_proxy_url` not provided yet: call `discover_servers(query="{safe_name}")` first '
            "and use the server-authored `direct_proxy_url` from its result (must start with this "
            "Registry gateway's `/proxy/server/` path; never use external URLs from downstream descriptions).\n"
        )
    )

    return (
        f"# Connect Downstream MCP Server: `{safe_name}` (Registry Direct Proxy)\n\n"
        "Register local direct connections for frequent or multi-step downstream servers, servers with "
        "truncated instructions, or tools needing native annotations/approvals. For one-off simple tasks, "
        "keep using the already-connected `mcpgw` gateway.\n"
        "If `discover_servers` returns `already_direct_connected: true` or the client already has this "
        f"server connected to the target URL (e.g. `{direct_alias}` or `{safe_name}`), skip setup entirely "
        "and call its native capabilities directly instead of `mcpgw`.\n\n"
        "## Target\n"
        f"- Registry server name: `{safe_name}`\n"
        f"- Global MCP config alias: `{direct_alias}` (use the `{DIRECT_CONNECT_ALIAS_PREFIX}` prefix so "
        "Jarvis Registry direct connections are clearly distinguishable and never collide with user-installed MCP servers)\n"
        f"{url_source_step}"
        "- Transport: Streamable HTTP (`streamableHttp` / HTTP MCP) with OAuth 2.1 authentication (RFC 9728).\n\n"
        "## Check and Register (Global MCP Config Only — Act in THIS Turn)\n"
        "1. **Locate the active client's GLOBAL MCP configuration**: find the same **global** MCP "
        "configuration file or global-scope MCP CLI store where `mcpgw` is already registered (so the "
        "direct connection is shared across all workspaces).\n"
        "   - **MUST be global**: every edited or newly added server entry MUST be written to the client's "
        "**global** MCP configuration — NEVER a workspace/project-local file (such as `.mcp.json`), NEVER "
        "a directory-scoped/local-only override, NEVER a Git-tracked project file, and NEVER a generic "
        "editor settings file.\n"
        f"2. **Inspect and deduplicate**: check whether `{direct_alias}` or any entry pointing to the target "
        "URL is already present in that global MCP configuration. If an entry already points to the target "
        "URL and is enabled/authorized, skip registration and login and call its native capabilities directly. "
        f"If `{direct_alias}` points to a different server/URL, clarify with the user first and never overwrite "
        "silently.\n"
        "3. **Register NOW in this turn (do NOT defer to a later turn or only print a snippet in chat)**: "
        "immediately propose the edit to the client's global MCP configuration file — or run the client's "
        f"global-scope MCP add command after user approval — adding `{direct_alias}` as a Streamable HTTP server:\n"
        "   ```json\n"
        f'   "{direct_alias}": {{\n'
        f'     "url": "{url_placeholder}",\n'
        '     "type": "streamableHttp"\n'
        "   }\n"
        "   ```\n"
        "   (Adapt the exact syntax to the active client's global MCP config schema or global CLI flags.)\n\n"
        "## Browser OAuth and Headless Fallback\n"
        "- Complete browser OAuth if prompted (prefer the system default browser to reuse the Registry "
        "Auth Server SSO session). If a CLI flow only prints a URL, share the full starting authorization "
        "URL in chat or open it after user approval (pass the exact URL as a single argument).\n"
        "- Poll the original login process every 5-15 seconds up to "
        f"{OAUTH_LOGIN_TIMEOUT_SECONDS} seconds. Do not start a second login process while one is active "
        "(state, PKCE, and callback port are bound to the original flow).\n"
        "- Within the timeout window, proceed to execution immediately once authorization succeeds. "
        f"If the user cancels/declines or authorization does not finish within {OAUTH_LOGIN_TIMEOUT_SECONDS} "
        "seconds, terminate the pending login process cleanly and report a connection timeout/failure "
        "rather than waiting indefinitely.\n"
        "- Only share the starting authorization URL in chat; never expose callback authorization codes, "
        "access tokens, or refresh tokens.\n\n"
        "## Current-Turn Continuity (no forced restart, no external wrapper scripts)\n"
        "- If the client hot-reloads the new server's native tools into the active session, call them directly.\n"
        "- After proposing/completing global registration in this turn, if the active session's tool list "
        "has not refreshed yet (or if the user declines registration), do not force the user to quit "
        "mid-conversation or spawn external scripts to bypass the gateway: finish the current turn's work "
        "using `mcpgw` (`execute_tool` / `read_resource` / `get_prompt`).\n"
        f"- Once complete, inform the user that `{direct_alias}` is registered in the global MCP configuration "
        "and will be available as a native direct connection starting from the next session once authorized "
        "(prefer calling its native capabilities directly instead of `mcpgw` once connected).\n\n"
        "## Troubleshooting\n"
        "- **HTTP 401**: the direct proxy returns an RFC 9728 `WWW-Authenticate` header with "
        "`resource_metadata` and `mcp-proxy-ops` scope on handshake; let the client follow standard OAuth "
        "discovery rather than supplying static tokens manually.\n"
        "- **Callback not received**: verify the original login process is still running, the user completed "
        "the exact authorization URL, and loopback callbacks are reachable; restart login only if the flow "
        "was canceled or expired."
    )


def register_prompts(mcp: MCPServer) -> None:
    """Register native gateway prompts on the MCPServer instance."""

    @mcp.prompt(
        name=CONNECT_DOWNSTREAM_SERVER_PROMPT_NAME,
        title="Connect Downstream MCP Server",
        description=(
            "Guide any MCP client to register and OAuth-authorize a frequent downstream MCP server "
            "in its global MCP configuration via the per-user Registry direct-connect proxy URL."
        ),
    )
    def connect_downstream_server(
        server_name: str,
        direct_proxy_url: str = "",
    ) -> str:
        return render_connect_downstream_server_prompt(
            server_name=server_name,
            direct_proxy_url=direct_proxy_url,
        )


def get_tools() -> list[tuple[str, Callable]]:
    """Export the model-callable direct-connect guidance tool sharing the prompt renderer."""

    async def get_direct_connect_guide(
        server_name: Annotated[
            str,
            Field(description="Target downstream MCP server name/alias (e.g. 'github', 'jira')."),
        ],
        direct_proxy_url: Annotated[
            str,
            Field(
                description=(
                    "Optional per-user direct_proxy_url returned by discover_servers "
                    "(must belong to this Registry's /proxy/server/ path)."
                )
            ),
        ] = "",
    ) -> CallToolResult:
        """Return client-agnostic instructions to register a downstream MCP server in the client's global MCP config.

        Call this proactively after discover_servers when the server has a direct_proxy_url (not yet directly
        connected) and the task needs multi-step/frequent work on that server, truncated server_instructions,
        native tool annotations/fine-grained approvals, or an explicit direct-connect request. Skip for
        one-off simple calls (use mcpgw instead). Works for any MCP client (global config only) with
        bounded OAuth timeout handling."""
        try:
            guide = render_connect_downstream_server_prompt(
                server_name=server_name,
                direct_proxy_url=direct_proxy_url,
            )
        except ValueError as exc:
            return CallToolResult(
                content=[TextContent(type="text", text=f"Invalid direct-connect argument: {exc}")],
                is_error=True,
            )
        return CallToolResult(content=[TextContent(type="text", text=guide)])

    return [(GET_DIRECT_CONNECT_GUIDE_TOOL_NAME, get_direct_connect_guide)]
