"""
Dynamic MCP server proxy routes.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from time import perf_counter
from typing import Any
from uuid import uuid4

import httpx2
from beanie import PydanticObjectId
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from httpx2._decoders import SUPPORTED_DECODERS
from mcp_types.methods import SPEC_CLIENT_METHODS
from opentelemetry import baggage, trace
from redis.exceptions import RedisError

from registry.constants import (
    JSONRPC_INTERNAL_ERROR,
    JSONRPC_INVALID_PARAMS,
    JSONRPC_INVALID_REQUEST,
    ProxyOutcome,
    SseStreamEnd,
    UrlElicitationInputKey,
)
from registry.core.a2a_proxy import (
    A2AProxyPathError,
    _validate_http_json_path,
    build_http_json_target_url,
)
from registry.core.mcp_config import MCPClientConfig
from registry.core.proxy_call import HANDSHAKE_METHODS, ProxyCall, ProxyProtocolEra
from registry.core.proxy_responses import (
    authorization_declined_response,
    build_jsonrpc_error,
    build_method_error,
    server_consent_response,
    url_elicitation_response,
)
from registry.utils.otel_metrics import (
    record_proxy_request,
    record_proxy_tool_call,
    record_server_request,
    record_sse_stream_closed,
    record_sse_stream_first_byte,
    record_sse_stream_opened,
)
from registry_pkgs.core import a2a_http
from registry_pkgs.core.consent_store import ConsentStore, PendingConsentStore
from registry_pkgs.core.exceptions import (
    DownstreamAuthRejectedException,
    InternalServerException,
    UrlElicitationRequiredException,
)
from registry_pkgs.core.upstream_errors import loggable_upstream_body
from registry_pkgs.models import ResourceType
from registry_pkgs.models.a2a_agent import NoSupportedTransportError
from registry_pkgs.models.enums import AgentCoreRuntimeAccessMode, McpAuthMode
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer
from registry_pkgs.oauth.oauth_service import MCPOAuthService
from registry_pkgs.oauth.types import ClientBranding
from registry_pkgs.telemetry.trace_propagation import (
    BAGGAGE_KEY_MCP_METHOD,
    BAGGAGE_KEY_MCP_SERVER_ID,
    BAGGAGE_KEY_MCP_TOOL_NAME,
    bounded_baggage_value,
    inject_trace_context,
)

from ..auth.dependencies import CurrentUser, UserContextDict
from ..core.config import settings
from ..deps import (
    get_a2a_agent_service,
    get_a2a_client_registry,
    get_acl_service,
    get_consent_store,
    get_mcp_proxy_client,
    get_oauth_service,
    get_pending_consent_store,
    get_server_service,
)
from ..mcpgw.tools.utils import get_target_url, parse_elicitation_id
from ..services.a2a_agent_service import A2AAgentService
from ..services.access_control_service import ACLService
from ..services.direct_proxy_consent import get_proxy_consent_url
from ..services.federation.a2a_client_registry import A2AClientRegistry
from ..services.server_service import ServerServiceV1
from ..utils.mcp_headers import build_authenticated_headers

logger = logging.getLogger(__name__)

_TRACER = trace.get_tracer("registry.proxy")

router = APIRouter(tags=["MCP Proxy"])

_MANAGED_AGENT_CARD_NOT_FOUND_DETAIL = "A2A agent not found"
_INVALID_A2A_PATH_ERROR = "Invalid A2A path"

# A2A v0.3.x reserves -32001 through -32006 for its own error types (TaskNotFoundError,
# TaskNotCancelableError, PushNotificationNotSupportedError, UnsupportedOperationError,
# ContentTypeNotSupportedError, InvalidAgentResponseError) -- none of which mean "access
# denied". This is a Jarvis-Registry-specific denial code within JSON-RPC 2.0's
# implementation-defined server-error range (-32000 to -32099), chosen to avoid colliding
# with any A2A-reserved type.
_A2A_ACCESS_DENIED_ERROR_CODE = -32007

# JSON-RPC methods the direct proxy counts on mcp_server_requests_total. It mirrors where the
# gateway counts an operation on a server (execute_tool, read_resource, execute_prompt), which is
# deliberately not INPUT_REQUIRED_METHODS: the two sets happen to match today but answer
# different questions.
_SERVER_REQUEST_METHODS = frozenset({"tools/call", "resources/read", "prompts/get"})

# Metric label placeholders for client-controlled values that are not one of a known set.
_UNRECOGNIZED_LABEL = "other"
_NO_MCP_METHOD_LABEL = "none"


async def _parse_json_rpc_body(request: Request) -> dict[str, Any] | None:
    """
    Parse the JSON RPC message body and returns a dictionary. If parsing fails, return None.

    Raises: Nothing.
    """
    try:
        body = await request.body()

        json_body = json.loads(body)

        if not isinstance(json_body, dict):
            logger.error("The JSON RPC message body is not a JSON object.")

            return None

        return json_body
    except Exception:
        logger.exception("failed to parse JSON RPC message body")

        return None


def _is_notification(msg_dict: dict[str, Any]) -> bool:
    if "id" in msg_dict:
        # Notifications are not allowed to have "id".
        return False
    elif "method" not in msg_dict or not isinstance(msg_dict["method"], str):
        # Notifications must have the "method" field and it's a string.
        return False
    else:
        # If the message is a notification, its "method" field must start with "notifications/"
        return msg_dict["method"].startswith("notifications/")


def _extract_request_id(request_dict: dict[str, Any]) -> str | int | None:
    """Extract JSON-RPC request ID from request body."""
    try:
        id_ = request_dict["id"]

        if not isinstance(id_, str) and not isinstance(id_, int):
            return None

        return id_
    except Exception:
        logger.exception("failed to extract MCP request ID")

        return None


# Hop-by-hop headers defined by RFC 2616 §13.5.1 that proxies MUST strip.
# Date is also excluded to avoid duplicate-header warnings when upstream sets it too.
# Content-Length is intentionally absent — it is popped explicitly at each forward branch
# because the correct treatment differs: buffered (Response) branches let Starlette
# recalculate it from the actual de-chunked bytes; streaming (StreamingResponse) branches
# must not set it at all because the total length is indeterminate.
_HOP_BY_HOP_HEADERS = frozenset(
    [
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "date",
    ]
)


# Downstreams must not set cookies on the Registry domain. Inbound cookies are
# already filtered, and headers.items() would fold multiple Set-Cookie values.
_BLOCKED_RESPONSE_HEADERS = _HOP_BY_HOP_HEADERS | {"set-cookie"}


def _sanitize_response_headers(headers: httpx2.Headers | a2a_http.Headers) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in _BLOCKED_RESPONSE_HEADERS}


_MCP_FORWARDED_REQUEST_HEADERS = frozenset(
    {"accept", "content-type", "mcp-protocol-version", "mcp-session-id", "last-event-id"}
)
# `content-encoding` is A2A-only: `_forward_a2a` relays the request body byte-for-byte, so the
# header describing those bytes must travel with them. The MCP POST route parses the body as
# JSON before forwarding, so an encoded MCP body never reaches the downstream.
_A2A_FORWARDED_REQUEST_HEADERS = frozenset(
    {
        "accept",
        "content-type",
        "content-encoding",
        "a2a-version",
        "a2a-extensions",
        "x-a2a-extensions",
        "last-event-id",
    }
)


def _forwardable_request_headers(request: Request, allowed: frozenset[str]) -> dict[str, str]:
    """Return only allowlisted request headers, lower-cased and comma-joined on duplicates."""
    forwarded: dict[str, str] = {}
    for name in request.headers:
        lower = name.lower()
        if lower in allowed and lower not in forwarded:
            forwarded[lower] = ", ".join(request.headers.getlist(lower))
    return forwarded


# Content-codings the MCP proxy client's automatic response decoding (`Response.aread`/`aiter_bytes`)
# is actually able to reverse *in this process*. A2A responses are read by a different client
# library (classic httpx via `registry_pkgs.core.a2a_http`) and are checked against that library's
# own set, `a2a_http.DECODABLE_CONTENT_ENCODINGS`: the two sets can diverge (e.g. `zstd` support is
# probed independently by each library), so each response must be checked against the decoder set
# of the client that read it. Derived directly from the library's own decoder registry rather than
# a hand-maintained list, because the real answer is environment-dependent: `br` (Brotli) and
# `zstd` only decode if the optional `brotli`/`brotlicffi` or `zstandard` packages happen to be
# installed -- `httpx2/_decoders.py` builds `SUPPORTED_DECODERS` by probing those imports at module
# load time and popping the entry when the import fails. A hardcoded list would silently drift from
# that reality the moment an optional codec dependency is added or removed (e.g. this repo
# currently has `zstandard` but not `brotli`) -- exactly the class of bug this check exists to
# prevent. `SUPPORTED_DECODERS` is a private ("_"-prefixed) module, so this is a deliberate, narrow
# coupling to non-public API: if a future version restructures or removes it, this import fails
# loudly at process start-up rather than silently going stale. See
# `test_httpx2_decoders_supported_decoders_is_accessible` in the test suite for a canary that fails
# the moment CI's httpx2 version breaks this assumption, before it could surface as a prod bug.
_HTTPX_DECODABLE_CONTENT_ENCODINGS = frozenset(SUPPORTED_DECODERS.keys())


def _pop_content_encoding_if_fully_decoded(
    response_headers: dict[str, str],
    backend_headers: httpx2.Headers | a2a_http.Headers,
    decodable_encodings: frozenset[str],
) -> None:
    """
    Strip `Content-Encoding` from the outgoing response headers, but only when every coding it
    lists is in the supplied decoder set of the client that read the response.

    The caller read the backend response body via `aread()`/`aiter_bytes()`, which auto-decompresses
    it according to `Content-Encoding` -- but only for codings that client library recognizes, which
    the caller passes as `decodable_encodings` (`_HTTPX_DECODABLE_CONTENT_ENCODINGS` for MCP
    responses, `a2a_http.DECODABLE_CONTENT_ENCODINGS` for A2A responses). Any other content-coding
    token -- a legitimate one the library doesn't support (e.g. the RFC 8188 `aes128gcm` encryption
    coding), or plain Brotli/Zstandard in a deployment missing the optional codec package -- is
    silently left alone: the library drops the unrecognized token and decodes nothing for it, with
    no error raised. The bytes we're holding are then still in their original encoded form even
    though nothing looks wrong.

    If we always stripped `Content-Encoding` regardless, we would forward those still-encoded bytes
    to our client while the header tells it no further decoding is needed -- a correctness bug, not
    a cosmetic one (the client would try to parse ciphertext/compressed bytes as plain JSON). So we
    only strip the header when every listed coding is one we can confirm was actually reversed;
    otherwise we leave both the header and the (untouched) body exactly as received from upstream,
    which keeps the two consistent with each other.
    """
    encodings = backend_headers.get_list("content-encoding", split_commas=True)

    if encodings and all(value.strip().lower() in decodable_encodings for value in encodings):
        response_headers.pop("content-encoding", None)


def _get_elicitation_id(auth_url: str) -> str:
    """Parse elicitation ID from auth URL, or generate a new UUID if one doesn't exist."""
    id_ = parse_elicitation_id(auth_url)

    if id_ is None:
        return str(uuid4())

    return id_


UnauthorizedCallback = Callable[[dict[str, str], str | None, bool], Awaitable[dict[str, str] | Response]]


def _bearer_token(headers: dict[str, str]) -> str:
    """The bearer value of the Authorization header a request carried ("" when absent)."""
    for key, value in headers.items():
        if key.lower() == "authorization" and value.lower().startswith("bearer "):
            return value[len("bearer ") :]
    return ""


def _downstream_token_problem_response(detail: str) -> JSONResponse:
    """Registry-realm RFC 9457 problem+json 401 for the GET stream (never the downstream's challenge)."""
    return JSONResponse(
        status_code=401,
        headers={
            "Content-Type": "application/problem+json",
            "WWW-Authenticate": f'Bearer realm="{settings.jarvis_realm}", error="invalid_token"',
        },
        content={
            "type": f"{settings.registry_client_url.rstrip('/')}/errors/token-expired",
            "title": "Both access and refresh tokens of downstream MCP server have expired",
            "status": 401,
            "detail": detail,
        },
    )


def _handle_url_elicitation_required(
    exc: UrlElicitationRequiredException,
    *,
    call: ProxyCall,
    request: Request,
) -> Response:
    """Turn a downstream re-auth requirement into the right client-facing response.

    Handshake methods (initialize / server/discover / tools/list) fire before the client has a tool-call context,
    so most MCP clients cannot process a URL mode elicitation and treat it as a failed handshake.
    Those get an HTTP 401 with an RFC 9728 resource_metadata challenge so the client starts standard
    downstream OAuth discovery; other methods use the request protocol to deliver URL elicitation.
    """
    if call.method in HANDSHAKE_METHODS:
        user_id = request.path_params.get("user_id", "")
        server_path = request.path_params.get("server_path", "")
        resource_metadata_url = (
            f"{settings.jwt_issuer}/.well-known/oauth-protected-resource"
            f"{settings.service_base_path}/proxy/server/{user_id}/{server_path}"
        )
        return JSONResponse(
            status_code=401,
            headers={
                "WWW-Authenticate": (
                    f'Bearer realm="{settings.jarvis_realm}", '
                    f'resource_metadata="{resource_metadata_url}", '
                    'scope="mcp-proxy-ops"'
                ),
            },
            content={
                "detail": (
                    f"Downstream MCP server '{exc.server_name}' requires authorization. "
                    "Complete authorization via the OAuth discovery flow."
                )
            },
        )

    llm_msg = (
        f"In order to make tool calls to the '{exc.server_name}' MCP server, the client must first perform "
        "out-of-band re-authorization in a browser window. Please direct the client to open the provided URL "
        "in a browser window, finish re-authorization, and come back to retry the same tool call again."
    )
    user_msg = (
        f"The tokens for the '{exc.server_name}' MCP server managed by Jarvis Registry have expired. "
        "Please follow the URL to perform re-authorization in a browser window and come back again."
    )
    return url_elicitation_response(
        call,
        input_key=UrlElicitationInputKey.AUTHORIZATION,
        auth_url=exc.auth_url,
        llm_msg=llm_msg,
        user_msg=user_msg,
        legacy_elicitation_id=_get_elicitation_id(exc.auth_url)
        if call.protocol_era == ProxyProtocolEra.LEGACY
        else None,
    )


def _relayed_outcome(status_code: int) -> ProxyOutcome:
    """Outcome of a response relayed from the server as-is."""
    return ProxyOutcome.SUCCESS if status_code < HTTPStatus.BAD_REQUEST else ProxyOutcome.FAILURE


def _has_event_stream_media_type(content_type: str) -> bool:
    return content_type.split(";", 1)[0].strip().lower() == "text/event-stream"


def _is_event_stream(status_code: int, content_type: str) -> bool:
    """Relay SSE bodies regardless of status, but count only successful streams in the metrics."""
    return HTTPStatus.OK <= status_code < HTTPStatus.MULTIPLE_CHOICES and _has_event_stream_media_type(content_type)


def _bounded_mcp_method(mcp_method: str) -> str:
    """The JSON-RPC method as a label, kept to the request methods the MCP spec defines."""
    return mcp_method if mcp_method in SPEC_CLIENT_METHODS else _UNRECOGNIZED_LABEL


def _registered_tool_name(call: ProxyCall, server: ExtendedMCPServer) -> str | None:
    """The called tool as a label: its name if the server has it registered, else "other".

    The direct proxy forwards params.name without checking it against the server's tools, so the
    raw value is whatever the client sent.
    """
    if call.tool_name is None:
        return None
    tool_functions = (server.config or {}).get("toolFunctions")
    if isinstance(tool_functions, dict):
        for key, tool in tool_functions.items():
            if isinstance(tool, dict) and call.tool_name == tool.get("mcpToolName", key):
                return call.tool_name
    return _UNRECOGNIZED_LABEL


class _ProxyRequestMetrics:
    """Metrics for one request the direct proxy sends to a server.

    The handler creates it and passes it down to the code that talks to the server, because only
    there can a relayed response be told from an error the proxy itself produced: both come back
    as HTTP 200. An SSE response is not finished when the handler returns; ``stream_sse`` finishes
    it once the body has been read.
    """

    def __init__(self, *, server_name: str, http_method: str, mcp_method: str, tool_name: str | None = None) -> None:
        self._server_name = server_name
        self._http_method = http_method
        self._mcp_method = mcp_method
        self._tool_name = tool_name
        self._started = perf_counter()
        self._finished = False

    def finish(self, outcome: ProxyOutcome | None) -> None:
        """Record the request under ``outcome``; ``None`` leaves it uncounted. Only the first call records."""
        if self._finished:
            return
        self._finished = True
        if outcome is None:
            return
        duration = perf_counter() - self._started
        record_proxy_request(self._server_name, self._http_method, self._mcp_method, outcome, duration)
        if self._tool_name is not None:
            record_proxy_tool_call(self._tool_name, self._server_name, outcome)

    def sse_stream(self) -> "_SseStreamMetrics":
        """A tracker for the SSE response this request turns into, under the request's labels."""
        return _SseStreamMetrics(
            server_name=self._server_name, http_method=self._http_method, mcp_method=self._mcp_method
        )


class _SseStreamMetrics:
    """Metrics for one SSE response the direct proxy relays: a POST's answer, or the GET event stream.

    Created when the request is sent, so first byte and duration count from there. The response only
    counts as a stream once the proxy has begun relaying it and it is a successful event stream
    (``opened``): a buffered response, or an error the server sent in place of a stream, never
    does. ``stream_sse`` closes it again on every exit.
    """

    def __init__(self, *, server_name: str, http_method: str, mcp_method: str) -> None:
        self._server_name = server_name
        self._http_method = http_method
        self._mcp_method = mcp_method
        self._sent_at = perf_counter()
        self._is_stream = False
        self._first_byte_seen = False
        self._response_bytes = 0

    def opened(self, status_code: int, content_type: str) -> None:
        """The proxy has begun relaying the response; it counts as a stream from here on if it is one."""
        self._is_stream = _is_event_stream(status_code, content_type)
        if self._is_stream:
            record_sse_stream_opened(self._server_name, self._http_method, self._mcp_method)

    def relayed(self, chunk: bytes) -> None:
        """A chunk is on its way to the client. The first byte is observed as it arrives, not at the
        close, which can be minutes away."""
        if not self._is_stream:
            return
        if chunk and not self._first_byte_seen:
            self._first_byte_seen = True
            record_sse_stream_first_byte(
                self._server_name, self._http_method, self._mcp_method, perf_counter() - self._sent_at
            )
        self._response_bytes += len(chunk)

    def closed(self, end: SseStreamEnd) -> None:
        """Record the stream under ``end``; it no longer counts as active."""
        if not self._is_stream:
            return
        record_sse_stream_closed(
            self._server_name,
            self._http_method,
            self._mcp_method,
            end,
            perf_counter() - self._sent_at,
            self._response_bytes,
        )


async def _prepare_proxy_headers(
    *,
    call: ProxyCall,
    request: Request,
    auth_context: UserContextDict,
    server: ExtendedMCPServer,
    oauth_service: MCPOAuthService,
    metrics: _ProxyRequestMetrics,
) -> dict[str, str] | Response:
    """Build authenticated outbound headers, or return an early client-facing error Response.

    Also replaces any client-supplied trace headers with our own freshly-injected trace context —
    on this external-facing path we never trust/parent on client-sent trace headers.
    """
    headers = _forwardable_request_headers(request, _MCP_FORWARDED_REQUEST_HEADERS)

    # Add context headers for tracing/logging.
    context_headers: dict[str, str] = {
        "X-Auth-Method": auth_context["auth_method"],
        "X-Server-Name": server.serverName,
        "X-Original-URL": str(request.url),
    }
    headers.update({k: v for k, v in context_headers.items() if v})

    try:
        headers = await build_authenticated_headers(
            oauth_service=oauth_service,
            server=server,
            auth_context=auth_context,
            additional_headers=headers,
            state_metadata={"client_branding": ClientBranding.UNRECOGNIZED},
        )
    except UrlElicitationRequiredException as exc:
        # The user has to authorize before this call can go out: a URL elicitation, or Registry's
        # own 401 challenge for handshake methods.
        metrics.finish(ProxyOutcome.INPUT_REQUIRED)
        return _handle_url_elicitation_required(exc, call=call, request=request)
    except InternalServerException:
        logger.exception("Internal server exception")
        metrics.finish(ProxyOutcome.FAILURE)
        return JSONResponse(
            status_code=200, content=build_jsonrpc_error(call.request_id, -32603, "Internal server error")
        )

    # call.method and call.tool_name are both parsed from client-controlled JSON-RPC body content, so
    # bound them before they become baggage values — an unbounded value risks tripping downstream
    # header-size limits (commonly ~8KB) and breaking otherwise-valid calls.
    ctx_baggage = baggage.set_baggage(BAGGAGE_KEY_MCP_SERVER_ID, str(server.id))
    ctx_baggage = baggage.set_baggage(
        BAGGAGE_KEY_MCP_METHOD, bounded_baggage_value(call.method or ""), context=ctx_baggage
    )
    if call.tool_name:
        ctx_baggage = baggage.set_baggage(
            BAGGAGE_KEY_MCP_TOOL_NAME, bounded_baggage_value(call.tool_name), context=ctx_baggage
        )
    return inject_trace_context(headers, context=ctx_baggage)


async def _forward_to_downstream(
    *,
    call: ProxyCall,
    request: Request,
    target_url: str,
    proxy_client: httpx2.AsyncClient,
    headers: dict[str, str],
    metrics: _ProxyRequestMetrics,
    server_name: str = "",
    on_unauthorized: UnauthorizedCallback | None = None,
) -> Response:
    """Send the proxied request downstream and relay the response (buffered JSON or SSE stream).

    Owns the whole ``stream_context`` lifecycle: the buffered path closes it via the ``finally``
    here, the SSE path hands it to ``stream_sse`` which closes it once the client drains the stream.

    With ``on_unauthorized`` (OAuth servers), a downstream 401 is never relayed: the callback gets
    the rejected headers, the downstream ``WWW-Authenticate`` and ``is_retry``, and returns either
    headers to resend with (once) or the final response. Headers returned for the retry's 401 are
    not sent; the client gets a "changed during this call" error instead of a third send.

    Records the outcome of the send on ``metrics`` at each exit, except for an SSE response, whose
    outcome is only known once ``stream_sse`` has read the body.
    """
    body = call.body

    try:
        accept_header = request.headers.get("accept", "")
        # We only support directly reaching streamable-http downstream servers anyway.
        if "text/event-stream" not in accept_header:
            logger.error(f"Accept header: '{accept_header}' from a client of a streamable-http MCP server")
            metrics.finish(None)  # refused before any send
            return JSONResponse(
                status_code=200,
                content=build_method_error(
                    call.request_id,
                    "The client is trying to communicate with an MCP server on Streamable HTTP transport, so its "
                    f"Accept header MUST include 'text/event-stream'. However, the Accept header is '{accept_header}'.",
                    method=call.method,
                    code=JSONRPC_INVALID_REQUEST,
                ),
            )

        is_retry = False
        while True:
            headers = {key: value for key, value in headers.items() if key.lower() != "content-length"}
            # Timed from the send, so created here; only an SSE response goes on to use it.
            stream = metrics.sse_stream()
            stream_context = proxy_client.stream(request.method, target_url, headers=headers, content=body)
            backend_response = await stream_context.__aenter__()
            if backend_response.status_code != HTTPStatus.UNAUTHORIZED or on_unauthorized is None:
                break

            # Never relay the downstream challenge: it names the downstream's own PRM, and the
            # client would try to authorize with the downstream server against our proxy URL.
            www_authenticate = backend_response.headers.get("WWW-Authenticate")
            await stream_context.__aexit__(None, None, None)
            outcome = await on_unauthorized(headers, www_authenticate, is_retry)
            if isinstance(outcome, Response):
                return outcome  # already recorded by the callback
            if is_retry:
                metrics.finish(ProxyOutcome.FAILURE)
                return JSONResponse(
                    status_code=200,
                    content=build_method_error(
                        call.request_id,
                        f"Authorization for {server_name} changed during this call; retry it.",
                        method=call.method,
                    ),
                )
            headers = outcome
            is_retry = True

        backend_content_type = backend_response.headers.get("content-type", "")
        is_stream = _has_event_stream_media_type(backend_content_type)

        try:
            logger.debug(f"Backend: status={backend_response.status_code}, content-type={backend_content_type}")

            if not is_stream:
                content_bytes = await backend_response.aread()

                if backend_response.status_code >= 400:
                    logger.error(
                        "Backend error response (%s): %s",
                        backend_response.status_code,
                        loggable_upstream_body(content_bytes),
                    )

                response_headers = _sanitize_response_headers(backend_response.headers)
                # Starlette recalculates Content-Length from the buffered body; the upstream's
                # value may be stale or wrong (e.g. when upstream mis-reports under chunked encoding).
                response_headers.pop("content-length", None)
                # `content_bytes` above came from `aread()`, which already reversed the backend's
                # Content-Encoding whenever httpx2 knows how to (see
                # `_pop_content_encoding_if_fully_decoded`). Forwarding the original header
                # unchanged in that case would tell our client to decode an already-decoded body.
                _pop_content_encoding_if_fully_decoded(
                    response_headers, backend_response.headers, _HTTPX_DECODABLE_CONTENT_ENCODINGS
                )
                metrics.finish(_relayed_outcome(backend_response.status_code))
                return Response(
                    content=content_bytes,
                    status_code=backend_response.status_code,
                    headers=response_headers,
                    media_type=backend_content_type or "application/json",
                )

            logger.info("Streaming SSE from backend")

            response_headers = _sanitize_response_headers(backend_response.headers)
            # Content-Length cannot be set for a stream of indeterminate length.
            response_headers.pop("content-length", None)
            # `stream_sse()` below yields from `aiter_bytes()`, which decodes each chunk the same
            # way `aread()` does above -- so the same Content-Encoding caveat applies here too.
            _pop_content_encoding_if_fully_decoded(
                response_headers, backend_response.headers, _HTTPX_DECODABLE_CONTENT_ENCODINGS
            )
            response_headers.update(
                {
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    "Connection": "keep-alive",  # hop-by-hop header re-added intentionally for the outbound leg
                    "Content-Type": backend_content_type or "text/event-stream",
                }
            )

            async def stream_sse():
                # Reading the body failed unless the loop below runs to the end. A client
                # disconnect is told apart from a read error because it is not an Exception.
                outcome = ProxyOutcome.FAILURE
                end = SseStreamEnd.ERROR
                try:
                    stream.opened(backend_response.status_code, backend_content_type)
                    async for chunk in backend_response.aiter_bytes():
                        stream.relayed(chunk)
                        yield chunk
                    outcome = _relayed_outcome(backend_response.status_code)
                    end = SseStreamEnd.EOF
                except (asyncio.CancelledError, GeneratorExit):
                    outcome = ProxyOutcome.CANCELLED
                    end = SseStreamEnd.CLIENT_DISCONNECT
                    raise
                except httpx2.TimeoutException:
                    # The server went silent until the proxy's read timeout. Expected often enough
                    # not to be logged as an error; mcp_proxy_sse_streams_total counts it.
                    end = SseStreamEnd.IDLE_TIMEOUT
                    logger.info("No data from downstream before the read timeout. Disconnecting.")
                    raise
                except Exception:
                    logger.exception("SSE streaming error")

                    raise
                finally:
                    metrics.finish(outcome)
                    stream.closed(end)
                    await stream_context.__aexit__(None, None, None)

            return StreamingResponse(
                stream_sse(),
                status_code=backend_response.status_code,
                media_type=backend_content_type or "text/event-stream",
                headers=response_headers,
            )

        finally:
            if not is_stream:
                await stream_context.__aexit__(None, None, None)

    except httpx2.TimeoutException:
        logger.error(f"Timeout proxying to {target_url}")
        metrics.finish(ProxyOutcome.FAILURE)
        return JSONResponse(status_code=200, content=build_jsonrpc_error(call.request_id, -32603, "gateway timeout"))
    except Exception:
        logger.exception(f"Error proxying to {target_url}")
        metrics.finish(ProxyOutcome.FAILURE)
        return JSONResponse(
            status_code=200, content=build_jsonrpc_error(call.request_id, -32603, "gateway internal error")
        )


async def proxy_to_mcp_server(
    call: ProxyCall,
    request: Request,
    target_url: str,
    auth_context: UserContextDict,
    server: ExtendedMCPServer,
    oauth_service: MCPOAuthService,
    proxy_client: httpx2.AsyncClient,
    metrics: _ProxyRequestMetrics,
) -> Response:
    """
    Proxy request to MCP server with auth headers.
    Handles both regular HTTP and SSE streaming, including OAuth token injection.

    The call carries validated protocol context and the body shared by both sends.
    """
    # ponytail: span ends when this function returns, so for the SSE path it does not cover the
    # streaming duration (the StreamingResponse body drains after we return). It still covers auth,
    # trace-context injection and the downstream connect/first-response, which is what correlation needs.
    with _TRACER.start_as_current_span(
        "proxy.dynamic_mcp_post_proxy",
        # call.method is client-controlled; bound it so a hostile value can't bloat span attributes.
        attributes={"mcp.server.id": str(server.id), "mcp.method": bounded_baggage_value(call.method or "")},
    ):
        headers = await _prepare_proxy_headers(
            call=call,
            request=request,
            auth_context=auth_context,
            server=server,
            oauth_service=oauth_service,
            metrics=metrics,
        )
        if isinstance(headers, Response):
            return headers  # early auth / elicitation error, already recorded

        on_unauthorized: UnauthorizedCallback | None = None
        if server.mcp_auth_mode is McpAuthMode.OAUTH:

            async def on_unauthorized(
                rejected_headers: dict[str, str], www_authenticate: str | None, is_retry: bool
            ) -> dict[str, str] | Response:
                try:
                    await oauth_service.recover_from_unauthorized(
                        auth_context["user_id"],
                        server,
                        rejected_access_token=_bearer_token(rejected_headers),
                        www_authenticate=www_authenticate,
                        is_retry=is_retry,
                    )
                except DownstreamAuthRejectedException as exc:
                    # Even for handshake methods: a 401 challenge here would restart the login loop.
                    metrics.finish(ProxyOutcome.FAILURE)
                    return JSONResponse(
                        status_code=200,
                        content=build_method_error(call.request_id, str(exc), method=call.method),
                    )
                # Headers when a token is available (resend), else Registry's own 401 challenge for
                # handshake methods or the URL elicitation for the rest.
                return await _prepare_proxy_headers(
                    call=call,
                    request=request,
                    auth_context=auth_context,
                    server=server,
                    oauth_service=oauth_service,
                    metrics=metrics,
                )

        return await _forward_to_downstream(
            call=call,
            request=request,
            target_url=target_url,
            proxy_client=proxy_client,
            headers=headers,
            metrics=metrics,
            server_name=server.serverName,
            on_unauthorized=on_unauthorized,
        )


def _jsonrpc_a2a_error_response(code: int, message: str) -> JSONResponse:
    """Return a A2A-spec-compliant JSON-RPC error response (HTTP 200)."""
    return JSONResponse(
        status_code=200,
        content=build_jsonrpc_error(None, code, message),
    )


async def _serve_managed_agent_card(
    agent_path: str,
    a2a_agent_service: A2AAgentService,
) -> JSONResponse:
    """Return the public Registry-managed Agent Card for an enabled agent."""
    try:
        agent = await a2a_agent_service.get_agent_by_path(agent_path)
        if agent is None or agent.config is None or not agent.config.enabled:
            return JSONResponse(
                status_code=404,
                content={"detail": _MANAGED_AGENT_CARD_NOT_FOUND_DETAIL},
            )

        return JSONResponse(
            status_code=200,
            content=a2a_agent_service.build_managed_agent_card(agent),
        )
    except NoSupportedTransportError:
        logger.exception("Managed Agent Card has no supported transport: agent=%s", agent_path)
    except Exception:
        logger.exception("Failed to serve managed Agent Card: agent=%s", agent_path)

    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )


async def _forward_a2a(
    request: Request,
    target_url: str,
    proxy_client: a2a_http.AsyncClient,
    agent_path: str,
    is_jsonrpc: bool = False,
) -> Response:
    """Forward only protocol headers. The caller's credential is never forwarded:
    federated AgentCore and Foundry clients attach their own, and plain agents receive none.
    """

    with _TRACER.start_as_current_span(
        "proxy.forward_a2a",
        attributes={"a2a.agent.path": agent_path, "http.request.method": request.method},
    ):
        headers = _forwardable_request_headers(request, _A2A_FORWARDED_REQUEST_HEADERS)
        # Replace any client-supplied trace headers with our own freshly-injected context
        # (external-facing A2A passthrough: never forward client-sent trace headers downstream).
        headers = inject_trace_context(headers)

        body = await request.body()
        params = request.query_params

        try:
            # Use 5 min timeout when forwarding GET stream.
            # NOTE: This applies to one read operation, i.e. one async loop in the `backend_response.aiter_bytes()` below.
            stream_context = proxy_client.stream(
                request.method, target_url, headers=headers, content=body, params=params, timeout=a2a_http.Timeout(300)
            )
            backend_response = await stream_context.__aenter__()

            backend_content_type = backend_response.headers.get("content-type", "")
            is_stream = "text/event-stream" in backend_content_type

            try:
                logger.debug(
                    f"A2A backend [{agent_path}]: status={backend_response.status_code}, content-type={backend_content_type}"
                )

                if not is_stream:
                    content_bytes = await backend_response.aread()

                    if backend_response.status_code >= 400:
                        logger.error(
                            "A2A backend [%s] error (%s): %s",
                            agent_path,
                            backend_response.status_code,
                            loggable_upstream_body(content_bytes),
                        )

                    response_headers = _sanitize_response_headers(backend_response.headers)
                    # Starlette recalculates Content-Length from the buffered body; the upstream's
                    # value may be stale or wrong (e.g. AgentCore adds Transfer-Encoding: chunked
                    # to complete JSON responses, causing the reported Content-Length to be unreliable).
                    response_headers.pop("content-length", None)
                    # `content_bytes` above came from `aread()`, which already reversed the backend's
                    # Content-Encoding whenever the A2A client knows how to (see
                    # `_pop_content_encoding_if_fully_decoded`). Forwarding the original header
                    # unchanged in that case would tell our client to decode an already-decoded body.
                    _pop_content_encoding_if_fully_decoded(
                        response_headers, backend_response.headers, a2a_http.DECODABLE_CONTENT_ENCODINGS
                    )
                    return Response(
                        content=content_bytes,
                        status_code=backend_response.status_code,
                        headers=response_headers,
                        media_type=backend_content_type or "application/json",
                    )

                logger.info(f"Streaming SSE from A2A agent [{agent_path}]")

                response_headers = _sanitize_response_headers(backend_response.headers)
                # Content-Length cannot be set for a stream of indeterminate length.
                response_headers.pop("content-length", None)
                # `stream_sse()` below yields from `aiter_bytes()`, which decodes each chunk the same
                # way `aread()` does above -- so the same Content-Encoding caveat applies here too.
                _pop_content_encoding_if_fully_decoded(
                    response_headers, backend_response.headers, a2a_http.DECODABLE_CONTENT_ENCODINGS
                )
                response_headers.update(
                    {
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                        "Connection": "keep-alive",  # hop-by-hop header re-added intentionally for the outbound leg
                        "Content-Type": backend_content_type or "text/event-stream",
                    }
                )

                async def stream_sse():
                    try:
                        async for chunk in backend_response.aiter_bytes():
                            yield chunk
                    except Exception:
                        logger.exception(f"A2A SSE streaming error [{agent_path}]")
                        raise
                    finally:
                        await stream_context.__aexit__(None, None, None)

                return StreamingResponse(
                    stream_sse(),
                    status_code=backend_response.status_code,
                    media_type=backend_content_type or "text/event-stream",
                    headers=response_headers,
                )

            finally:
                if not is_stream:
                    await stream_context.__aexit__(None, None, None)

        except a2a_http.TimeoutException:
            logger.error(f"A2A proxy timeout for agent [{agent_path}] {target_url}")
            if is_jsonrpc:
                return _jsonrpc_a2a_error_response(-32603, "Gateway timeout communicating with agent")
            return JSONResponse(status_code=504, content={"error": "Gateway timeout communicating with agent"})
        except Exception as e:
            logger.error(f"A2A proxy error for agent [{agent_path}] {target_url}: {e}", exc_info=True)
            if is_jsonrpc:
                return _jsonrpc_a2a_error_response(-32603, "Failed to communicate with agent")
            return JSONResponse(status_code=502, content={"error": "Failed to communicate with agent"})

    # Route 1: JSON-RPC binding — bare base path, POST only


@router.post("/a2a/{agent_path}")
async def jsonrpc_proxy(
    request: Request,
    agent_path: str,
    user_context: CurrentUser,
    a2a_agent_service: A2AAgentService = Depends(get_a2a_agent_service),
    acl_service: ACLService = Depends(get_acl_service),
    a2a_client_registry: A2AClientRegistry = Depends(get_a2a_client_registry),
):
    try:
        user_id = user_context.get("user_id")
        agent = await a2a_agent_service.get_agent_by_path(agent_path)
        if agent is None:
            return _jsonrpc_a2a_error_response(-32603, f"A2A agent with path '{agent_path}' not found")

        try:
            await acl_service.check_user_permission(
                user_id=PydanticObjectId(user_id),
                resource_type=ResourceType.REMOTE_AGENT.value,
                resource_id=agent.id,
                required_permission="VIEW",
            )
        except HTTPException:
            return _jsonrpc_a2a_error_response(
                _A2A_ACCESS_DENIED_ERROR_CODE, f"Access denied to A2A agent '{agent_path}'"
            )

        if not (agent.config and agent.config.enabled):
            return _jsonrpc_a2a_error_response(-32004, f"A2A agent '{agent_path}' is disabled")

        if (
            agent.config
            and agent.config.runtimeAccess
            and agent.config.runtimeAccess.mode == AgentCoreRuntimeAccessMode.IAM
        ):
            return _jsonrpc_a2a_error_response(
                -32004,
                f"A2A agent '{agent_path}' uses IAM inbound auth which is not supported by this gateway",
            )
        # card.url is the spec-defined invocation endpoint
        if agent.card and agent.card.url:
            base_url = str(agent.card.url)
        elif agent.config and agent.config.url:
            base_url = str(agent.config.url)
            logger.warning(
                f"Agent {agent_path} has no fetched card; falling back to config.url for invocation: "  # nosec B608
                f"{base_url}. Card may not have been synced yet."
            )
        else:
            return _jsonrpc_a2a_error_response(-32603, f"No invocation URL available for agent '{agent_path}'")

        proxy_client = await a2a_client_registry.get_client(agent)

        provider = getattr(agent.federationMetadata, "providerType", "plain")
        logger.info(f"A2A JSON-RPC proxy: agent={agent_path} provider={provider} {base_url}")

        return await _forward_a2a(request, base_url, proxy_client, agent_path, is_jsonrpc=True)
    except Exception:
        logger.exception(f"Unexpected error in jsonrpc_proxy for agent [{agent_path}]")
        return _jsonrpc_a2a_error_response(-32603, "Internal server error")


@router.get("/a2a/{agent_path}/agent-card.json")
async def managed_agent_card(
    agent_path: str,
    a2a_agent_service: A2AAgentService = Depends(get_a2a_agent_service),
) -> JSONResponse:
    """Serve the primary public managed Agent Card endpoint."""
    return await _serve_managed_agent_card(agent_path, a2a_agent_service)


@router.get("/a2a/{agent_path}/.well-known/agent-card.json")
async def managed_agent_card_well_known_alias(
    agent_path: str,
    a2a_agent_service: A2AAgentService = Depends(get_a2a_agent_service),
) -> JSONResponse:
    """Serve the SDK-compatible managed Agent Card alias."""
    return await _serve_managed_agent_card(agent_path, a2a_agent_service)


def _reject_invalid_a2a_path(
    user_id: str | None,
    request: Request,
    agent_path: str,
    http_json_path: str,
) -> JSONResponse:
    logger.warning(
        "Rejected A2A HTTP+JSON path: user=%s method=%s agent=%s path=%s",
        user_id,
        request.method,
        repr(agent_path)[:200],
        repr(http_json_path)[:200],
    )
    return JSONResponse(status_code=400, content={"error": _INVALID_A2A_PATH_ERROR})


# Route 2: HTTP+JSON binding — all paths with at least one segment
@router.api_route("/a2a/{agent_path}/{http_json_path:path}", methods=["GET", "POST", "DELETE"])
async def http_json_proxy(
    request: Request,
    agent_path: str,
    http_json_path: str,
    user_context: CurrentUser,
    a2a_agent_service: A2AAgentService = Depends(get_a2a_agent_service),
    acl_service: ACLService = Depends(get_acl_service),
    a2a_client_registry: A2AClientRegistry = Depends(get_a2a_client_registry),
):
    try:
        user_id = user_context.get("user_id")
        try:
            _validate_http_json_path(http_json_path)
        except A2AProxyPathError:
            return _reject_invalid_a2a_path(user_id, request, agent_path, http_json_path)

        agent = await a2a_agent_service.get_agent_by_path(agent_path)
        if agent is None:
            return JSONResponse(status_code=404, content={"error": f"A2A agent with path '{agent_path}' not found"})

        try:
            await acl_service.check_user_permission(
                user_id=PydanticObjectId(user_id),
                resource_type=ResourceType.REMOTE_AGENT.value,
                resource_id=agent.id,
                required_permission="VIEW",
            )
        except HTTPException:
            return JSONResponse(status_code=403, content={"error": f"Access denied to A2A agent '{agent_path}'"})

        if not (agent.config and agent.config.enabled):
            return JSONResponse(status_code=403, content={"error": f"A2A agent '{agent_path}' is disabled"})

        if (
            agent.config
            and agent.config.runtimeAccess
            and agent.config.runtimeAccess.mode == AgentCoreRuntimeAccessMode.IAM
        ):
            return JSONResponse(
                status_code=501,
                content={"error": f"A2A agent '{agent_path}' uses IAM inbound auth which is not supported"},
            )

        if agent.card and agent.card.url:
            base_url = str(agent.card.url)
        elif agent.config and agent.config.url:
            base_url = str(agent.config.url)
            logger.warning(
                f"Agent {agent_path} has no fetched card; falling back to config.url for invocation: "  # nosec B608
                f"{base_url}. Card may not have been synced yet."
            )
        else:
            return JSONResponse(
                status_code=500,
                content={"error": f"No invocation URL available for agent '{agent_path}'"},
            )

        try:
            target_url = build_http_json_target_url(base_url, http_json_path)
        except A2AProxyPathError:
            return _reject_invalid_a2a_path(user_id, request, agent_path, http_json_path)

        proxy_client = await a2a_client_registry.get_client(agent)

        provider = getattr(agent.federationMetadata, "providerType", "plain")
        logger.info(f"A2A HTTP+JSON proxy: agent={agent_path} provider={provider} path=/{http_json_path} {target_url}")

        return await _forward_a2a(request, target_url, proxy_client, agent_path)
    except Exception:
        logger.exception(f"Unexpected error in http_json_proxy for agent [{agent_path}]")
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


async def _load_direct_proxy_server(
    server_path: str, request_id: str | int, server_service: ServerServiceV1
) -> ExtendedMCPServer | JSONResponse:
    matched_path = await server_service.extract_server_path(f"/{server_path}")
    server = await server_service.get_server_by_path(matched_path) if matched_path is not None else None
    if server is None:
        return JSONResponse(
            content=build_jsonrpc_error(
                request_id,
                JSONRPC_INVALID_REQUEST,
                "The path portion of the MCP server URL is misconfigured. Prompt user to re-configure it.",
            )
        )
    return server


async def _prepare_direct_proxy_call(
    request: Request, msg_body: dict[str, Any], request_id: str | int
) -> ProxyCall | JSONResponse:
    mcp_method = msg_body.get("method")
    # A JSON-RPC request MUST carry a string "method". Reject a missing/non-string method with a
    # clean protocol error here rather than letting a truthy non-string (e.g. an int) reach the
    # downstream bounded_baggage_value() string-slice and blow up as an unhandled 500.
    if not isinstance(mcp_method, str):
        return JSONResponse(
            status_code=200,
            content=build_jsonrpc_error(
                request_id,
                JSONRPC_INVALID_REQUEST,
                "The JSON-RPC request body is malformed. The 'method' field is missing or not a string.",
            ),
        )
    try:
        return ProxyCall.from_message(
            request_id, mcp_method, msg_body, await request.body(), request.headers.get("mcp-protocol-version")
        )
    except ValueError:
        return JSONResponse(
            content=build_jsonrpc_error(request_id, JSONRPC_INVALID_PARAMS, "Invalid MCP proxy request parameters.")
        )


def _resolve_direct_proxy_target(call: ProxyCall, server: ExtendedMCPServer) -> str | JSONResponse:
    # Check if server is enabled
    config = server.config or {}
    if not server.is_enabled:
        return JSONResponse(
            status_code=200,
            content=build_method_error(
                call.request_id, f"Server '{server.serverName}' is disabled", method=call.method
            ),
        )
    elif config.get("type", "") != MCPClientConfig.TRANSPORT_HTTP:
        configured_transport = config.get("type") or "unknown"
        return JSONResponse(
            status_code=200,
            content=build_method_error(
                call.request_id,
                f"MCP server '{server.serverName}' is registered with the '{configured_transport}' transport, which "
                "cannot be reached through this direct Streamable HTTP proxy. Reach it through the Jarvis Registry MCP "
                "Gateway instead, or, if its endpoint supports Streamable HTTP, update the server's transport to "
                "'streamable-http' (and its URL to the Streamable HTTP endpoint) in the registry.",
                method=call.method,
            ),
        )

    # Get target URL
    try:
        return get_target_url(server)
    except InternalServerException:
        # POST requests use JSON-RPC. There is no problem at the HTTP layer, so use status code 200 for HTTP
        # and embed a JSON-RPC error in the response body.
        return JSONResponse(
            status_code=200,
            content=build_jsonrpc_error(
                call.request_id,
                JSONRPC_INTERNAL_ERROR,
                "Server URL is not configured. The MCP server is not reachable.",
            ),
        )


@router.post("/server/{user_id}/{server_path:path}")
async def dynamic_mcp_post_proxy(
    request: Request,
    user_id: str,
    server_path: str,
    auth_context: CurrentUser,
    server_service: ServerServiceV1 = Depends(get_server_service),
    oauth_service: MCPOAuthService = Depends(get_oauth_service),
    proxy_client: httpx2.AsyncClient = Depends(get_mcp_proxy_client),
    acl_service: ACLService = Depends(get_acl_service),
    consent_store: ConsentStore = Depends(get_consent_store),
    pending_store: PendingConsentStore = Depends(get_pending_consent_store),
) -> Response:
    """Proxy direct MCP POSTs after identity, ACL, consent and target validation.

    Keep this catch-all after the specific POST routes. The URL user identity is
    bound to the authenticated principal by UnifiedAuthMiddleware.
    """
    if not ObjectId.is_valid(user_id):
        return JSONResponse(
            status_code=400,
            content={
                "detail": "The URL contains an invalid user ID. Ensure the user ID segment matches your account identifier."
            },
        )

    msg_body = await _parse_json_rpc_body(request)
    if msg_body is None:
        # Bad request body. Just return 400.
        return Response(status_code=400)

    if _is_notification(msg_body):
        # On notification (e.g. `notifications/initialized`), MCP spec requires 202 with empty body.
        return Response(status_code=202)

    request_id = _extract_request_id(msg_body)
    if request_id is None:
        return JSONResponse(
            status_code=200,
            content=build_jsonrpc_error(
                request_id,
                JSONRPC_INVALID_REQUEST,
                "The JSON-RPC request body is malformed. The 'id' field doesn't exist or is not of the right type.",
            ),
        )

    server = await _load_direct_proxy_server(server_path, request_id, server_service)
    if isinstance(server, Response):
        return server

    try:
        await acl_service.check_user_permission(
            user_id=PydanticObjectId(auth_context["user_id"]),
            resource_type=ResourceType.MCPSERVER.value,
            resource_id=server.id,
            required_permission="VIEW",
        )
    except HTTPException:
        return JSONResponse(
            status_code=200,
            content=build_method_error(request_id, "Access denied to this MCP server.", method=msg_body.get("method")),
        )

    call = await _prepare_direct_proxy_call(request, msg_body, request_id)
    if isinstance(call, Response):
        return call
    if call.authorization_declined:
        return authorization_declined_response(call)
    # Tool disabling is a registry policy, so it must hold on the direct proxy the same way it
    # already does in the gateway's execute_tool: a tool the server owner disabled in the
    # registry never reaches the downstream server. Handshake methods (initialize, tools/list)
    # carry no tool_name and stay unaffected. Checked before the consent gate, as on the gateway,
    # so the user is not sent through authorization for a call that cannot succeed.
    if call.tool_name is not None and server.is_tool_disabled(call.tool_name):
        return JSONResponse(
            status_code=200,
            content=build_method_error(
                call.request_id,
                f"Tool '{call.tool_name}' is currently disabled on server '{server.serverName}'. It was disabled in "
                "Jarvis Registry — do not retry this tool until it is re-enabled there.",
                method=call.method,
            ),
        )
    try:
        consent_url = await get_proxy_consent_url(
            call,
            auth_context=auth_context,
            server_path=server.path,
            consent_store=consent_store,
            pending_store=pending_store,
        )
    except RedisError:
        logger.error("Direct MCP proxy consent storage failed")
        return JSONResponse(
            content=build_jsonrpc_error(call.request_id, JSONRPC_INTERNAL_ERROR, "Internal server error")
        )
    if consent_url is not None:
        return server_consent_response(call, auth_url=consent_url, server_name=server.serverName)

    target_url = _resolve_direct_proxy_target(call, server)
    if isinstance(target_url, Response):
        return target_url

    # Proxy the request. At this point, auth_context must exist as UserContextDict. Otherwise the UnifiedAuthMiddleware
    # would have responded with protected resource metadata doc according to RFC 9728.
    logger.info(f"Proxying {request.method} /{server_path} → {target_url}")

    # Counted where the gateway counts an operation on a server: after every check, right before
    # the downstream call, whatever its outcome.
    if call.method in _SERVER_REQUEST_METHODS:
        record_server_request(server.serverName, "proxy")

    # Both method and tool name come from the client, so they are narrowed here to values that
    # cannot grow the number of series.
    metrics = _ProxyRequestMetrics(
        server_name=server.serverName,
        http_method=request.method,
        mcp_method=_bounded_mcp_method(call.method),
        tool_name=_registered_tool_name(call, server),
    )
    return await proxy_to_mcp_server(
        call,
        request=request,
        target_url=target_url,
        auth_context=auth_context,
        server=server,
        oauth_service=oauth_service,
        proxy_client=proxy_client,
        metrics=metrics,
    )


@router.get("/server/{user_id}/{server_path:path}")
async def dynamic_mcp_get_proxy(
    request: Request,
    user_id: str,
    server_path: str,
    auth_context: CurrentUser,
    server_service: ServerServiceV1 = Depends(get_server_service),
    oauth_service: MCPOAuthService = Depends(get_oauth_service),
    proxy_client: httpx2.AsyncClient = Depends(get_mcp_proxy_client),
    acl_service: ACLService = Depends(get_acl_service),
):
    """
    Dynamic catch-all route for MCP server proxying, but only works for GET, i.e. the event stream.
    Enables developers to connect directly to all MCP servers through the registry.

    The URL carries the connecting user's MongoDB ObjectId as `{user_id}` (see the POST handler).

    CRITICAL: This catch-all route matches ANY path pattern, so it must be defined LAST.
    FastAPI matches routes in order, so this will capture all unmatched routes.

    MCP protocol only uses GET and POST methods.

    Not consent-gated: this route carries no JSON-RPC method (it only opens the transport-level
    channel MCP servers push notifications through), so unlike the POST handler it has no way to
    exempt handshake calls from a consent check by method name. MCP clients such as VS Code
    Copilot open this GET concurrently with the POST `initialize`, so gating it produces a 403
    before consent could possibly exist yet — perceived by the client as a second, spurious
    re-auth prompt alongside the correctly-gated one from the first real `tools/call` over POST.
    The ACL check above remains the access-control boundary for this route.
    """
    if not ObjectId.is_valid(user_id):
        return JSONResponse(
            status_code=400,
            content={
                "detail": "The URL contains an invalid user ID. Ensure the user ID segment matches your account identifier."
            },
        )

    # Extract registered server path from request URL. The `user_id` prefix is never part of a
    # registered server path in MongoDB, so only the server's path segment is matched here.
    path = f"/{server_path}"
    matched_server_path = await server_service.extract_server_path(path)
    if matched_server_path is None:
        return JSONResponse(
            status_code=404,
            content={"detail": f"No MCP server is registered at path '{path}'. Verify the server path and try again."},
        )

    # Get server by the extracted path
    server = await server_service.get_server_by_path(matched_server_path)
    if server is None:
        return JSONResponse(
            status_code=404,
            content={
                "detail": f"No MCP server is registered at path '{server_path}'. Verify the server path and try again."
            },
        )

    try:
        await acl_service.check_user_permission(
            user_id=PydanticObjectId(auth_context["user_id"]),
            resource_type=ResourceType.MCPSERVER.value,
            resource_id=server.id,
            required_permission="VIEW",
        )
    except HTTPException:
        return JSONResponse(
            status_code=403,
            content={"detail": "Access denied to this MCP server."},
        )

    # Check if server is enabled
    config = server.config or {}
    if not server.is_enabled:
        return JSONResponse(
            status_code=404,
            content={
                "detail": f"The MCP server at '{server_path}' is currently disabled. Contact the server owner to enable it."
            },
        )
    elif config.get("type", "") != "streamable-http":
        return JSONResponse(
            status_code=404,
            content={
                "detail": f"The MCP server at '{server_path}' does not support the streamable-http transport required for direct connections."
            },
        )

    # Get target URL
    try:
        target_url = get_target_url(server)
    except InternalServerException:
        # GET requests doesn't use JSON-RPC, so use HTTP status code 500.
        return JSONResponse(
            status_code=500,
            content={
                "detail": "The MCP server's backend URL is not configured and cannot be reached. Contact the administrator."
            },
        )

    # Proxy the request. At this point, auth_context must exist as UserContextDict. Otherwise the UnifiedAuthMiddleware
    # would have responded with protected resource metadata doc according to RFC 9728.
    logger.info(f"Proxying {request.method} /{server_path} → {target_url}")

    # A GET stream carries no JSON-RPC method. Everything above refused the request before any
    # send and is not recorded; from here on the stream opens, fails to open, or waits on the user.
    metrics = _ProxyRequestMetrics(
        server_name=server.serverName, http_method=request.method, mcp_method=_NO_MCP_METHOD_LABEL
    )

    # ponytail: span ends on return; the SSE body drains afterward (same trade-off as the POST
    # proxy). It still covers auth, trace injection and the downstream connect/first-response.
    with _TRACER.start_as_current_span(
        "proxy.dynamic_mcp_get_proxy",
        attributes={"mcp.server.id": str(server.id)},
    ):
        # Build proxy headers from the MCP protocol allowlist
        headers = _forwardable_request_headers(request, _MCP_FORWARDED_REQUEST_HEADERS)

        # Add context headers for tracing/logging
        context_headers: dict[str, str] = {
            "X-Auth-Method": auth_context["auth_method"],
            "X-Server-Name": server.serverName,
            "X-Original-URL": str(request.url),
        }
        headers.update({k: v for k, v in context_headers.items() if v})

        # Build complete authentication headers using shared utility
        try:
            headers = await build_authenticated_headers(
                oauth_service=oauth_service,
                server=server,
                auth_context=auth_context,
                additional_headers=headers,
                state_metadata={"client_branding": ClientBranding.UNRECOGNIZED},
            )
        except UrlElicitationRequiredException as exc:
            metrics.finish(ProxyOutcome.INPUT_REQUIRED)
            # If token expired for a GET request, follow RFC 9457 and RFC 7807.
            return _downstream_token_problem_response(
                f"Tokens of downstream MCP server have expired. Please re-authenticate at {exc.auth_url}."
            )
        except InternalServerException:
            logger.exception("Internal server exception")
            metrics.finish(ProxyOutcome.FAILURE)

            return JSONResponse(
                status_code=500,
                content={
                    "detail": "An internal server error occurred. Please try again or contact support if the problem persists."
                },
            )

        # Replace any client-supplied trace headers with our own freshly-injected context
        # (external-facing GET channel: never forward client-sent trace headers downstream).
        ctx_baggage = baggage.set_baggage(BAGGAGE_KEY_MCP_SERVER_ID, str(server.id))
        headers = inject_trace_context(headers, context=ctx_baggage)

        body = await request.body()

        accept_header = request.headers.get("accept", "")
        client_accepts_sse = "text/event-stream" in accept_header

        if not client_accepts_sse:
            logger.error(f"Accept header: '{accept_header}' from a client of a streamable-http MCP server")

            return JSONResponse(
                status_code=406,
                content={
                    "type": f"{settings.registry_client_url.rstrip('/')}/errors/not-acceptable",
                    "title": "Not Acceptable",
                    "status": 406,
                    "detail": "GET requests must include 'text/event-stream' in the Accept header.",
                },
            )

        try:
            # Use 5 min timeout when forwarding GET stream.
            # NOTE: This applies to one read operation, i.e. one async loop in the `backend_response.aiter_bytes()` below.
            stream = metrics.sse_stream()
            stream_context = proxy_client.stream(
                request.method, target_url, headers=headers, content=body, timeout=httpx2.Timeout(300)
            )
            backend_response = await stream_context.__aenter__()

            if backend_response.status_code == HTTPStatus.UNAUTHORIZED and server.mcp_auth_mode is McpAuthMode.OAUTH:
                # No refresh or resend for the long-lived GET stream: drop the rejected token so the
                # next POST refreshes, and answer with our own challenge instead of the downstream's.
                await stream_context.__aexit__(None, None, None)
                await oauth_service.token_service.delete_access_token_if_matches(
                    auth_context["user_id"], server.serverName, _bearer_token(headers)
                )
                metrics.finish(ProxyOutcome.INPUT_REQUIRED)
                return _downstream_token_problem_response(
                    "The downstream MCP server rejected its access token. Reconnect to obtain a new one."
                )

            logger.info("Streaming SSE from backend")
            # Recorded now, when the stream opens: it can then stay open for minutes. The
            # Streamable HTTP transport has servers that offer no GET stream answer 405, and the
            # proxy relays it, so that status means the open worked.
            opened = backend_response.status_code
            metrics.finish(
                ProxyOutcome.SUCCESS
                if opened < HTTPStatus.BAD_REQUEST or opened == HTTPStatus.METHOD_NOT_ALLOWED
                else ProxyOutcome.FAILURE
            )

            response_headers = _sanitize_response_headers(backend_response.headers)
            # Content-Length cannot be set for a stream of indeterminate length.
            response_headers.pop("content-length", None)
            # `stream_sse()` below yields from `aiter_bytes()`, which decodes each chunk -- see
            # `_pop_content_encoding_if_fully_decoded`.
            _pop_content_encoding_if_fully_decoded(
                response_headers, backend_response.headers, _HTTPX_DECODABLE_CONTENT_ENCODINGS
            )
            response_headers.update(
                {
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    "Connection": "keep-alive",  # hop-by-hop header re-added intentionally for the outbound leg
                }
            )

            async def stream_sse():
                end = SseStreamEnd.ERROR
                try:
                    # Whatever the server answered is relayed as is; only an actual event stream counts.
                    stream.opened(backend_response.status_code, backend_response.headers.get("content-type", ""))
                    # NOTE: Every chunk-reading has a 5 min timeout.
                    async for chunk in backend_response.aiter_bytes():
                        stream.relayed(chunk)
                        yield chunk
                    end = SseStreamEnd.EOF
                except (asyncio.CancelledError, GeneratorExit):
                    end = SseStreamEnd.CLIENT_DISCONNECT
                    raise
                except httpx2.TimeoutException:
                    end = SseStreamEnd.IDLE_TIMEOUT
                    logger.info("No event from downstream for 5 min. Disconnecting.")

                    raise
                except Exception:
                    logger.exception("SSE streaming error")

                    raise
                finally:
                    stream.closed(end)
                    await stream_context.__aexit__(None, None, None)

            return StreamingResponse(
                stream_sse(),
                status_code=backend_response.status_code,
                media_type=backend_response.headers.get("content-type", "text/event-stream"),
                headers=response_headers,
            )
        except Exception:
            logger.exception(f"Error proxying to {target_url}")
            metrics.finish(ProxyOutcome.FAILURE)

            return JSONResponse(
                status_code=500,
                content={
                    "detail": "An internal server error occurred. Please try again or contact support if the problem persists."
                },
            )
