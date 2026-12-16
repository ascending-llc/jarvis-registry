import json
import logging
import secrets
import time
from typing import Any, NamedTuple, TypeGuard
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from authlib.oauth2.rfc7636 import create_s256_code_challenge
from bson import ObjectId
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from redis.asyncio import Redis

from registry_pkgs.core.consent_store import (
    ConsentStore,
    PendingConsentStore,
    consent_grant_matches,
    effective_consent_grant_id,
)
from registry_pkgs.core.downstream_oauth import (
    DEVICE_CODE_GRANT_TYPE,
    DeviceCodeResponse,
    downstream_mcp_code_key,
    oauth_error_payload,
)
from registry_pkgs.core.egress import EgressDeniedError, validate_egress_url
from registry_pkgs.core.jwt_tokens import mint_managed_agent_token
from registry_pkgs.core.oauth_state_store import DownstreamOAuthStoreProtocol
from registry_pkgs.core.redirect_uri import (
    VENDOR_BROKER_REDIRECT_URIS,
    build_oauth_error_redirect_url,
    is_safe_unverified_redirect_target,
    redirect_uri_matches,
    validate_registration_redirect_uri,
)
from registry_pkgs.directory import (
    AuthorizationLookupUnavailableError,
    UserAuthorizationResolver,
    UserNoLongerAuthorizedError,
)
from registry_pkgs.oauth.errors import OAuthCoordinationError
from registry_pkgs.oauth.flow_state_manager import FlowStateManager
from registry_pkgs.oauth.schemas import (
    MCPClientContext,
    OAuthFlow,
    OAuthFlowStatus,
    OAuthFlowStatusResponse,
)
from registry_pkgs.oauth.token_service import TokenService
from registry_pkgs.oauth.types import ClientBranding

from ....auth.dependencies import CurrentUser
from ....constants import PENDING_CONSENT_FLOW_FIELD, DownstreamOAuthConstants, PendingConsentFlow
from ....core.config import settings
from ....core.mcp_client import get_oauth_metadata_from_server
from ....deps import (
    get_acl_service,
    get_authorization_resolver,
    get_consent_store,
    get_mcp_service,
    get_oauth_state_store,
    get_pending_consent_store,
    get_redis_client,
    get_server_service,
    get_token_service,
)
from ....schemas.common_api_schemas import (
    OAuthInitiateResponse,
    OAuthMetadataDiscoverResponse,
    OAuthOperationResponse,
    OAuthTokensResponse,
)
from ....services.access_control_service import ACLService
from ....services.oauth.downstream_device_service import (
    DeviceAuthorizationError,
    create_device_authorization,
    mark_device_approved,
)
from ....services.oauth.mcp_service import MCPService
from ....services.server_access import get_viewable_server
from ....services.server_service import ServerServiceV1
from ....utils.schema_converter import convert_dict_keys_to_camel
from ..oauth_callback_openapi import CALLBACK_OPENAPI, CALLBACK_STATE_DESCRIPTION, LOGIN_REDIRECT, callback_responses

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/mcp", tags=["oauth"])

_DOWNSTREAM_ERROR_FLOW_TYPE = "downstream_error"


class _RedirectValidationError(NamedTuple):
    error: str
    error_description: str


def _trusted_error_redirect_uris() -> frozenset[str]:
    """Return exact-match redirect targets trusted for unverified-client error relay."""
    return VENDOR_BROKER_REDIRECT_URIS


@router.get("/oauth/discover", response_model=OAuthMetadataDiscoverResponse, response_model_by_alias=True)
async def discover_oauth_metadata(
    url: str = Query(..., description="MCP server URL to discover OAuth metadata from"),
) -> OAuthMetadataDiscoverResponse:
    """
    Discover OAuth metadata from MCP server's well-known endpoints.

    This endpoint is used during the pre-server creation process to fetch OAuth metadata
    before registering a server in the system.

    Fetches OAuth server metadata using RFC 8414 and OIDC Discovery standards:
    - /.well-known/oauth-authorization-server (RFC 8414)
    - /.well-known/openid-configuration (OIDC Discovery)

    Args:
        url: The MCP server URL to discover OAuth metadata from

    Returns:
        Always returns 200 OK with:
        - server_url: The requested server URL
        - metadata: OAuth metadata dict (if found) or None (if not found)
        - message: Success or failure message

        When metadata is found, includes:
        - issuer: OAuth issuer URL
        - authorization_endpoint: URL for authorization requests
        - token_endpoint: URL for token exchange
        - response_types_supported: Supported OAuth response types
        - grant_types_supported: Supported OAuth grant types
        - scopes_supported: Supported OAuth scopes (if available)
    """
    try:
        if not url:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Server URL is required")

        await validate_egress_url(url)

        logger.info(f"[OAuth Discovery] Discovering OAuth metadata for URL {url}")

        # Discover OAuth metadata
        metadata = await get_oauth_metadata_from_server(url)

        if not metadata:
            logger.info(
                f"[OAuth Discovery] No OAuth metadata found for {url} - server may not support OAuth autodiscovery"
            )
            return OAuthMetadataDiscoverResponse(
                serverUrl=url,
                metadata=None,
                message="OAuth metadata could not be discovered. This server may not support OAuth autodiscovery or does not expose well-known endpoints.",
            )

        logger.info(
            f"[OAuth Discovery] Successfully discovered OAuth metadata for {url}: "
            f"authorization_endpoint={metadata.get('authorization_endpoint', 'N/A')}, "
            f"token_endpoint={metadata.get('token_endpoint', 'N/A')}"
        )

        return OAuthMetadataDiscoverResponse(
            serverUrl=url,
            metadata=convert_dict_keys_to_camel(metadata),
            message="OAuth metadata discovered successfully.",
        )

    except EgressDeniedError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    except HTTPException:
        # Re-raise HTTP exceptions with their original status code
        raise
    except Exception as e:
        logger.error(f"[OAuth Discovery] Failed to discover OAuth metadata: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


@router.get("/{server_id}/oauth/initiate", response_model=OAuthInitiateResponse, response_model_by_alias=True)
async def initiate_oauth_flow(
    server_id: str,
    user_context: CurrentUser,
    acl_service: ACLService = Depends(get_acl_service),
    mcp_service: MCPService = Depends(get_mcp_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
) -> OAuthInitiateResponse:
    """
    Initialize OAuth flow

    Notes: GET /:serverName/oauth/initiate
    TypeScript implementation: Directly call MCPOAuthHandler.initiateOAuthFlow()
    """
    try:
        user_id = user_context.get("user_id")
        server = await get_viewable_server(
            server_id=server_id,
            user_id=user_id,
            acl_service=acl_service,
            server_service=server_service,
        )

        flow_id, auth_url, error = await mcp_service.oauth_service.initiate_oauth_flow(user_id=user_id, server=server)
        if error:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)

        if not flow_id or not auth_url:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to initiate OAuth flow"
            )

        return OAuthInitiateResponse(
            flowId=flow_id,
            authorizationUrl=auth_url,
            serverId=server_id,
            userId=user_id,
            serverName=server.serverName,
        )
    except HTTPException:
        # Re-raise HTTP exceptions with their original status code
        raise
    except Exception as e:
        logger.error(f"Failed to initialize OAuth flow: {str(e)}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error")


def _client_branding_from_meta(meta: dict[str, Any] | None) -> ClientBranding | None:
    """Return the client branding carried in a flow's ``meta`` bag, used to deep-link the user back to
    their AI app after an out-of-band OAuth/consent step.

    ``meta`` is the ``{elicitation_id, client_branding, ...}`` bag carried by whichever flow raised the
    URL mode elicitation (OAuth-expired flow state's ``meta``, or the server-consent flow's
    pending-consent payload). Returns None when ``meta`` is falsy or lacks ``elicitation_id``.

    The stateless gateway holds no live session, so no ``elicitation/complete`` notification is sent;
    the client retries the tool call by hand after authorizing. A pre-deploy ``meta`` that still carries
    the dropped notification-flag key is accepted and ignored.
    """
    if not meta or "elicitation_id" not in meta:
        return None
    return meta.get("client_branding")


async def _build_downstream_client_redirect(
    flow: OAuthFlow | None,
    redis_client: Redis,
) -> RedirectResponse | None:
    """For an MCP-client-initiated (Layer B) flow, stash the PKCE/binding context under a fresh
    authorization code and build the redirect back to the client's ``redirect_uri``. Returns None
    for registry-frontend flows.

    The access/refresh tokens are NOT minted here — they are issued at ``/token`` exchange time once
    the client redeems this code with its PKCE verifier.
    """
    ctx = flow.metadata.mcp_client_context if (flow and flow.metadata) else None
    if ctx is None or not (flow and flow.user_id):
        return None

    b_code = secrets.token_urlsafe(32)
    code_data = {
        "code_challenge": ctx["code_challenge"],
        "client_id": ctx["client_id"],
        "redirect_uri": ctx["redirect_uri"],
        "user_id": flow.user_id,
        "server_path": ctx["server_path"],
    }
    grant_id = ctx.get("consent_grant_id")
    if grant_id is not None:
        code_data["consent_grant_id"] = grant_id

    await redis_client.setex(
        downstream_mcp_code_key(b_code),
        DownstreamOAuthConstants.CODE_TTL_SECONDS,
        json.dumps(code_data),
    )
    return RedirectResponse(url=_append_query_params(ctx["redirect_uri"], code=b_code, state=ctx["state"]))


def _is_account_mismatch(flow: OAuthFlow | None, user_id: str, server_path: str) -> bool:
    if flow is None or flow.user_id == user_id:
        return False
    logger.warning(
        "[MCP OAuth] Callback account mismatch: user_id=%s owner_id=%s flow_id=%s server_path=%s",
        quote(user_id, safe=""),
        quote(flow.user_id, safe=""),
        quote(flow.flow_id, safe=":"),
        quote(server_path, safe=""),
    )
    return True


def _is_verified_pending_callback_flow(
    flow: OAuthFlow | None,
    state: str,
    flow_manager: FlowStateManager,
) -> TypeGuard[OAuthFlow]:
    """Return whether ``flow`` is active and bound to the exact callback state."""
    if flow is None or flow.status != OAuthFlowStatus.PENDING or flow_manager.is_flow_expired(flow):
        return False
    return isinstance(flow.state, str) and secrets.compare_digest(flow.state, state)


async def _relay_callback_error(
    request: Request,
    server_path: str,
    page_error_msg: str,
    client_error: str,
    client_error_description: str,
    *,
    flow_manager: FlowStateManager,
    flow: OAuthFlow | None,
    callback_state: str,
) -> RedirectResponse:
    """Persist a verified Layer-A failure or atomically relay a verified Layer-B failure."""
    if not _is_verified_pending_callback_flow(flow, callback_state, flow_manager):
        return _redirect_to_page(request, server_path, error_msg=page_error_msg)

    ctx = flow.metadata.mcp_client_context if flow.metadata else None
    if ctx is None:
        await flow_manager.fail_flow(flow.flow_id, page_error_msg)
        return _redirect_to_page(request, server_path, error_msg=page_error_msg)

    consumed_flow = await flow_manager.consume_flow(flow.flow_id, callback_state)
    if _is_account_mismatch(consumed_flow, flow.user_id, server_path):
        return _redirect_to_page(request, server_path, error_msg="account_mismatch")
    consumed_ctx = _get_verified_mcp_client_context(consumed_flow, callback_state, flow_manager)
    if consumed_ctx is None:
        return _redirect_to_page(request, server_path, error_msg=page_error_msg)

    redirect_url = build_oauth_error_redirect_url(
        consumed_ctx["redirect_uri"],
        client_error,
        client_error_description,
        consumed_ctx.get("state"),
    )
    return RedirectResponse(url=redirect_url, status_code=status.HTTP_302_FOUND)


def _get_verified_mcp_client_context(
    flow: OAuthFlow | None,
    state: str,
    flow_manager: FlowStateManager,
) -> MCPClientContext | None:
    """Return Layer-B context only for an active flow carrying the exact CSRF-bound state."""
    if not _is_verified_pending_callback_flow(flow, state, flow_manager):
        return None
    return flow.metadata.mcp_client_context if flow.metadata else None


async def _mark_completed_device_flow_approved(
    flow: OAuthFlow | None,
    store: DownstreamOAuthStoreProtocol,
) -> None:
    """Best-effort: idempotently finalize device state, including retries of an already-completed
    callback. Layer A has already succeeded by the time this runs, so a stale/expired device_code
    must not fail the browser redirect — the device_code's own TTL is what tells the polling
    client to give up, not this bookkeeping step.
    """
    if not (flow and flow.metadata and flow.metadata.device_code):
        return
    if not await mark_device_approved(flow.metadata.device_code, flow.user_id, store):
        logger.warning("[MCP OAuth] Device authorization expired before callback for flow_id=%s", flow.flow_id)


@router.get(
    "/{server_path}/oauth/callback",
    response_class=RedirectResponse,
    status_code=status.HTTP_307_TEMPORARY_REDIRECT,
    responses=callback_responses(
        "user-read",
        found=f"{LOGIN_REDIRECT} A verified downstream flow may also relay an error to the client.",
        result="Redirect to the Registry result page or the registered downstream client.",
    ),
    openapi_extra=CALLBACK_OPENAPI,
)
async def oauth_callback(
    server_path: str,
    request: Request,
    user_context: CurrentUser,
    code: str | None = Query(None, description="OAuth authorization code"),
    state: str | None = Query(None, description=CALLBACK_STATE_DESCRIPTION),
    error: str | None = Query(None, description="OAuth error message"),
    mcp_service: MCPService = Depends(get_mcp_service),
    redis_client: Redis = Depends(get_redis_client),
    store: DownstreamOAuthStoreProtocol = Depends(get_oauth_state_store),
) -> RedirectResponse:
    """Only the initiating Registry user may complete, retry or fail an OAuth flow."""
    try:
        if not state or not isinstance(state, str):
            logger.error("[MCP OAuth] Missing or invalid state parameter")
            return _redirect_to_page(request, server_path, error_msg="missing_state")

        try:
            flow_manager = mcp_service.oauth_service.flow_manager
            state_dict = flow_manager.decode_state(state)
            flow_id = state_dict["flow_id"]
        except ValueError:
            logger.error("[MCP OAuth] Failed to decode state")
            return _redirect_to_page(request, server_path, error_msg="invalid_state_format")
        logger.info(
            "[MCP OAuth] Callback received: server=%s, flow_id=%s", quote(server_path), quote(flow_id, safe=":")
        )

        user_id = str(user_context["user_id"])
        flow = await flow_manager.get_flow(flow_id)
        if _is_account_mismatch(flow, user_id, server_path):
            return _redirect_to_page(request, server_path, error_msg="account_mismatch")

        if error:
            logger.error("[MCP OAuth] OAuth error received from provider for flow_id=%s", flow_id)
            return await _relay_callback_error(
                request,
                server_path,
                error,
                error,
                "Upstream OAuth provider returned an error",
                flow_manager=flow_manager,
                flow=flow,
                callback_state=state,
            )
        if not code or not isinstance(code, str):
            logger.error("[MCP OAuth] Missing or invalid authorization code")
            return await _relay_callback_error(
                request,
                server_path,
                "missing_code",
                "invalid_request",
                "missing authorization code",
                flow_manager=flow_manager,
                flow=flow,
                callback_state=state,
            )

        if flow and flow.status == OAuthFlowStatus.COMPLETED:
            logger.warning(f"[MCP OAuth] Flow already completed, preventing duplicate token exchange: {flow_id}")
            await _mark_completed_device_flow_approved(flow, store)
            return _redirect_to_page(request, server_path, flag="success")

        success, error_msg = await mcp_service.oauth_service.complete_oauth_flow(
            flow_id=flow_id, authorization_code=code, state=state, user_id=user_id
        )
        # The upstream exchange may have changed the flow before we relay an error or approve a device.
        flow = await flow_manager.get_flow(flow_id)
        if _is_account_mismatch(flow, user_id, server_path):
            return _redirect_to_page(request, server_path, error_msg="account_mismatch")

        if not success:
            logger.error("[MCP OAuth] Failed to complete OAuth flow_id=%s", flow_id)
            return await _relay_callback_error(
                request,
                server_path,
                error_msg or "unknown_error",
                "server_error",
                "Downstream OAuth flow failed",
                flow_manager=flow_manager,
                flow=flow,
                callback_state=state,
            )
        logger.info(f"[MCP OAuth] OAuth flow completed successfully for {server_path}")

        client_branding = _client_branding_from_meta(state_dict.get("meta"))

        await _mark_completed_device_flow_approved(flow, store)

        downstream_redirect = await _build_downstream_client_redirect(flow, redis_client)
        if downstream_redirect is not None:
            logger.info(f"[MCP OAuth] Downstream MCP-client flow complete for {server_path}; redirecting to client")
            return downstream_redirect

        return _redirect_to_page(request, server_path, flag="success", client_branding=client_branding)

    except Exception as e:
        logger.error("[MCP OAuth] OAuth callback error for server=%s: %s", server_path, type(e).__name__)
        return _redirect_to_page(request, server_path, error_msg="callback_failed")


@router.get("/oauth/tokens/{flow_id}", response_model=OAuthTokensResponse, response_model_by_alias=True)
async def get_oauth_tokens(
    flow_id: str, current_user: CurrentUser, mcp_service: MCPService = Depends(get_mcp_service)
) -> OAuthTokensResponse:
    """
    Get OAuth tokens

    Notes: GET /oauth/tokens/:flowId
    TypeScript implementation: Get tokens via flowManager.getFlowState()

    Parameters:
    - flow_id: Flow ID
    - current_user: Current user information

    Returns:
    - OAuth tokens
    """
    try:
        user_id = current_user.get("user_id")

        # 1. Verify flow_id belongs to current user
        if not flow_id.startswith(f"{user_id}") and not flow_id.startswith("system:"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No permission to access this flow")

        # 2. Get tokens by flow ID
        tokens = await mcp_service.oauth_service.get_tokens_by_flow_id(flow_id)
        if not tokens:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tokens not found or flow not completed")

        # 3. Return tokens
        return OAuthTokensResponse(tokens=tokens.model_dump() if hasattr(tokens, "model_dump") else tokens)
    except HTTPException:
        # Re-raise HTTP exceptions with their original status code
        raise
    except Exception as e:
        logger.error(f"Failed to get OAuth tokens: {str(e)}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error")


@router.get(
    "/oauth/status/{flow_id}",
    response_model=OAuthFlowStatusResponse,
    response_model_by_alias=True,
)
async def get_oauth_status(
    flow_id: str,
    current_user: CurrentUser,
    mcp_service: MCPService = Depends(get_mcp_service),
) -> OAuthFlowStatusResponse:
    """
    Check OAuth flow status

    Notes: GET /oauth/status/:flowId
    TypeScript implementation: Get status via flowManager.getFlowState()

    """
    try:
        user_id = current_user.get("user_id")
        if not flow_id.startswith(f"{user_id}:") and not flow_id.startswith("system:"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No permission to access this flow")

        # Get flow status
        flow_status = await mcp_service.oauth_service.get_flow_status(flow_id)

        return flow_status

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to check OAuth flow status: {str(e)}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error")


@router.post("/oauth/cancel/{server_id}", response_model=OAuthOperationResponse, response_model_by_alias=True)
async def cancel_oauth_flow(
    server_id: str,
    current_user: CurrentUser,
    mcp_service: MCPService = Depends(get_mcp_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
) -> OAuthOperationResponse:
    """
    Cancel OAuth flow

    Notes: POST /oauth/cancel/:serverName
    TypeScript implementation: Directly call flowManager.failFlow()

    Process:
    1. Cancel the OAuth flow
    2. Update user connection state to DISCONNECTED
    """
    try:
        user_id = str(current_user.get("user_id"))
        logger.info(f"[OAuth Cancel] Cancelling OAuth flow for {server_id} by user {user_id}")

        mcp_server = await server_service.get_server_by_id(server_id)
        if not mcp_server:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")

        # 1. Cancel the OAuth flow
        success, error_msg = await mcp_service.oauth_service.cancel_oauth_flow(user_id, server_id)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg or "Failed to cancel OAuth flow"
            )

        return OAuthOperationResponse(
            success=True,
            message=f"OAuth flow for {mcp_server.serverName} cancelled successfully",
            serverId=server_id,
            userId=user_id,
            serverName=mcp_server.serverName,
        )
    except HTTPException:
        # Re-raise HTTP exceptions with their original status code
        raise
    except Exception as e:
        logger.error(f"Failed to cancel OAuth flow: {str(e)}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error")


@router.post("/oauth/refresh/{server_id}", response_model=OAuthOperationResponse, response_model_by_alias=True)
async def refresh_oauth_tokens(
    server_id: str,
    current_user: CurrentUser,
    acl_service: ACLService = Depends(get_acl_service),
    mcp_service: MCPService = Depends(get_mcp_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
) -> OAuthOperationResponse:
    """
    Refresh OAuth tokens

    Notes: POST /oauth/refresh/:serverName
    TypeScript implementation: Call MCPOAuthHandler.refreshOAuthTokens()

    Process:
    1. Refresh OAuth tokens
    2. Update user connection state to CONNECTED
    3. Clear any reconnection attempts
    """
    try:
        user_id = current_user.get("user_id")
        mcp_server = await get_viewable_server(
            server_id=server_id,
            user_id=user_id,
            acl_service=acl_service,
            server_service=server_service,
        )

        # 1. Refresh OAuth tokens
        success, error_msg = await mcp_service.oauth_service.validate_and_refresh_tokens(user_id, mcp_server)
        if not success:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg or "Failed to refresh tokens")

        logger.info(f"[OAuth Refresh] Successfully refreshed tokens for {server_id}")

        return OAuthOperationResponse(
            success=True,
            message=f"Tokens refreshed successfully for {mcp_server.serverName}",
            serverId=server_id,
            userId=user_id,
            serverName=mcp_server.serverName,
        )
    except HTTPException:
        # Re-raise HTTP exceptions with their original status code
        raise
    except OAuthCoordinationError as e:
        # Transient (refresh in progress, Redis unavailable, write conflict): the client should retry.
        logger.warning(f"[OAuth Refresh] Coordination failure for {server_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to refresh OAuth tokens: {str(e)}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error")


@router.delete("/oauth/token/{server_id}", response_model=OAuthOperationResponse, response_model_by_alias=True)
async def delete_oauth_tokens(
    server_id: str,
    current_user: CurrentUser,
    mcp_service: MCPService = Depends(get_mcp_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
    token_service: TokenService = Depends(get_token_service),
) -> OAuthOperationResponse:
    """
    Delete the OAuth token for this user

    """
    server = await server_service.get_server_by_id(server_id)
    if not server:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")
    user_id = str(current_user.get("user_id"))
    try:
        results = await token_service.delete_oauth_tokens(user_id, server.serverName)
        logger.info(f"[Delete OAuth Tokens] Deleted OAuth tokens for {server_id}, results: {results}")
        message = "successfully" if results else "failed"
        return OAuthOperationResponse(
            success=results,
            message=f"oauth delete {message} for {server_id}",
            serverId=server_id,
            userId=user_id,
        )
    except HTTPException as e:
        logger.error(f"Failed to delete OAuth tokens: {str(e)}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error")


def _append_query_params(url: str, **params: str) -> str:
    """Append query params to a URL, preserving any query string it already carries."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update(params)
    return str(urlunsplit(parts._replace(query=urlencode(query))))


def _validate_downstream_authorize_params(
    response_type: str,
    code_challenge_method: str,
    redirect_uri: str,
) -> None:
    """Reject unsupported OAuth params before the captured ``redirect_uri`` becomes a redirect sink.

    The registry only ever drives a ``code`` + S256 PKCE flow and later 302-redirects the browser to
    ``redirect_uri`` with the authorization code attached, so reject dangerous browser-executing
    schemes (``javascript:``, ``data:``) and malformed values before they reach that sink. Native-app
    private-use schemes (RFC 8252 §7.1, e.g. ``vscode://``) are allowed structurally — cross-client
    abuse is then prevented because ``_validate_registered_redirect_uri`` requires the value to match a
    redirect_uri the client already registered via DCR, which also enforces host allowlisting.
    """
    if response_type != DownstreamOAuthConstants.SUPPORTED_RESPONSE_TYPE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"unsupported response_type: {response_type}",
        )

    if code_challenge_method != DownstreamOAuthConstants.SUPPORTED_CODE_CHALLENGE_METHOD:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"unsupported code_challenge_method: {code_challenge_method}",
        )

    try:
        validate_registration_redirect_uri(redirect_uri)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e


def _validate_registered_redirect_uri(
    client_metadata: dict[str, Any] | None,
    redirect_uri: str,
) -> _RedirectValidationError | None:
    """Describe client/redirect validation failures without choosing their delivery mechanism."""
    if client_metadata is None:
        return _RedirectValidationError("invalid_client", "unknown client_id")

    registered = client_metadata.get("redirect_uris") or []
    if not any(redirect_uri_matches(redirect_uri, candidate) for candidate in registered):
        return _RedirectValidationError(
            "invalid_request",
            "redirect_uri is not registered for this client",
        )
    return None


_MISSING_PROXY_OPS_DETAIL = "Your account does not have MCP proxy access (mcp-proxy-ops)."


async def _build_downstream_authorize_redirect(
    *,
    user_id: str,
    server_path: str,
    user_context: CurrentUser,
    response_type: str,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    code_challenge_method: str,
    state: str,
    mcp_service: MCPService,
    server_service: ServerServiceV1,
    store: DownstreamOAuthStoreProtocol,
    consent_store: ConsentStore,
    pending_store: PendingConsentStore,
) -> RedirectResponse:
    """Validate and initiate the per-server downstream authorization flow."""
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid user_id: {user_id}")

    if user_context["user_id"] != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="user_id does not match the authenticated session",
        )

    _validate_downstream_authorize_params(response_type, code_challenge_method, redirect_uri)

    registered_path = await server_service.extract_server_path(f"/{server_path}")
    server = await server_service.get_server_by_path(registered_path) if registered_path else None
    if not server:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Server not found for path '{server_path}'")

    client_metadata = await store.get_client(client_id)
    redirect_error = _validate_registered_redirect_uri(client_metadata, redirect_uri)
    if redirect_error is not None:
        if is_safe_unverified_redirect_target(redirect_uri, _trusted_error_redirect_uris()):
            nonce = secrets.token_urlsafe(32)
            await pending_store.save(
                nonce,
                {
                    "flow_type": _DOWNSTREAM_ERROR_FLOW_TYPE,
                    "user_id": user_id,
                    "server_path": server_path,
                    "redirect_uri": redirect_uri,
                    "error": redirect_error.error,
                    "error_description": redirect_error.error_description,
                    "client_state": state,
                },
            )
            consent_url = f"{settings.registry_client_url}/consent/downstream-error?nonce={nonce}"
            return RedirectResponse(url=consent_url, status_code=status.HTTP_302_FOUND)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=redirect_error.error_description,
        )

    grant_id = None
    if client_id != settings.jwt_token_config.registry_client_id:
        grant_id = await consent_store.get_client_grant_id(user_id, client_id)
    if client_id != settings.jwt_token_config.registry_client_id and grant_id is None:
        nonce = secrets.token_urlsafe(32)
        await pending_store.save(
            nonce,
            {
                PENDING_CONSENT_FLOW_FIELD: PendingConsentFlow.DOWNSTREAM,
                "user_id": user_id,
                "server_path": server_path,
                "response_type": response_type,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "state": state,
            },
        )
        consent_url = f"{settings.registry_client_url}/consent/downstream?nonce={nonce}"
        return RedirectResponse(url=consent_url)

    ctx: MCPClientContext = {
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_challenge": code_challenge,
        "state": state,
        "server_path": server_path,
    }
    if grant_id is not None:
        ctx["consent_grant_id"] = grant_id
    flow_id, auth_url, error = await mcp_service.oauth_service.initiate_oauth_flow(
        user_id=user_id,
        server=server,
        mcp_client_context=ctx,
    )
    if error or not auth_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=error or "Failed to initiate downstream OAuth flow",
        )

    logger.info(f"[Downstream OAuth] authorize: user={user_id} server={server_path} flow={flow_id}")
    return RedirectResponse(url=auth_url)


@router.post(
    "/downstream/oauth/device/{user_id}/{server_path:path}",
    response_model=DeviceCodeResponse,
)
async def downstream_device_authorization(
    user_id: str,
    server_path: str,
    client_id: str = Form(...),
    scope: str | None = Form(None),
    server_service: ServerServiceV1 = Depends(get_server_service),
    store: DownstreamOAuthStoreProtocol = Depends(get_oauth_state_store),
    pending_store: PendingConsentStore = Depends(get_pending_consent_store),
) -> DeviceCodeResponse | JSONResponse:
    """Create a per-server device authorization without trusting the path user identity."""
    try:
        return await create_device_authorization(
            user_id=user_id,
            server_path=server_path,
            client_id=client_id,
            scope=scope,
            server_service=server_service,
            store=store,
            pending_store=pending_store,
        )
    except DeviceAuthorizationError as e:
        return _oauth_token_error(
            e.error,
            e.description,
            e.status_code,
        )
    except Exception:
        logger.exception(f"[Downstream OAuth] device authorization failed: user={user_id} server={server_path}")
        return _oauth_token_error("server_error", "internal server error", status.HTTP_500_INTERNAL_SERVER_ERROR)


@router.get("/downstream/oauth/authorize/{user_id}/{server_path:path}")
async def downstream_oauth_authorize(
    user_id: str,
    server_path: str,
    user_context: CurrentUser,
    response_type: str = Query("code"),
    client_id: str = Query(...),
    redirect_uri: str = Query(...),
    code_challenge: str = Query(...),
    code_challenge_method: str = Query("S256"),
    state: str = Query(""),
    mcp_service: MCPService = Depends(get_mcp_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
    store: DownstreamOAuthStoreProtocol = Depends(get_oauth_state_store),
    consent_store: ConsentStore = Depends(get_consent_store),
    pending_store: PendingConsentStore = Depends(get_pending_consent_store),
    authorization_resolver: UserAuthorizationResolver = Depends(get_authorization_resolver),
) -> RedirectResponse:
    """Per-server downstream OAuth authorization endpoint (Layer B: registry-as-AS).

    Captures the client's PKCE/redirect context, kicks off the Layer A flow against the upstream
    provider, and 302-redirects the browser there.
    """
    try:
        # Live lookup on the session's user_id: dashboard sessions never carry mcp-proxy-ops
        # (the registry_app client's scope limit removes it).
        await _require_browser_proxy_ops(authorization_resolver, user_context["user_id"])
        return await _build_downstream_authorize_redirect(
            user_id=user_id,
            server_path=server_path,
            user_context=user_context,
            response_type=response_type,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            state=state,
            mcp_service=mcp_service,
            server_service=server_service,
            store=store,
            consent_store=consent_store,
            pending_store=pending_store,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"[Downstream OAuth] authorize failed: user={user_id} server={server_path}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error") from e


def _oauth_token_error(error: str, description: str, status_code: int = status.HTTP_400_BAD_REQUEST) -> JSONResponse:
    """Build an RFC 6749 §5.2 token-endpoint error response.

    OAuth clients (e.g. VS Code, Claude) branch on the machine-readable ``error`` code — notably
    ``invalid_grant`` tells them to drop a stale refresh token and re-authorize — so token-endpoint
    failures MUST use this shape rather than the generic ``{"detail": ...}``.
    """
    return JSONResponse(status_code=status_code, content=oauth_error_payload(error, description))


def _downstream_refresh_data(
    client_id: str, user_id: str, server_path: str, consent_grant_id: str | None
) -> dict[str, str]:
    """Build the refresh-token payload persisted for a direct-connect ``(user_id, server_path)``.

    All three grants persist the same shape; keep it in one place so the bound fields cannot drift.
    """
    data = {
        "client_id": client_id,
        "user_id": user_id,
        "server_path": server_path,
        "scope": DownstreamOAuthConstants.PROXY_OPS_SCOPE,
    }
    if consent_grant_id is not None:
        data["consent_grant_id"] = consent_grant_id
    return data


async def _resolve_downstream_consent_grant(
    consent_store: ConsentStore,
    user_id: str,
    client_id: str,
    presented: str | None,
) -> tuple[str | None, JSONResponse | None]:
    """Return ``(grant_id_to_carry, error)``; the registry app is consent-exempt and carries none."""
    if client_id == settings.jwt_token_config.registry_client_id:
        return None, None
    if not consent_grant_matches(await consent_store.get_client_grant_id(user_id, client_id), presented):
        return None, _oauth_token_error("invalid_grant", "User consent is required. Restart the authorization flow.")
    return effective_consent_grant_id(presented), None


_MISSING_PROXY_OPS_GRANT_DESCRIPTION = (
    "No MCP proxy permission is currently assigned to this account. Please sign in again."
)
_IDP_UNAVAILABLE_DETAIL = "Identity provider is temporarily unavailable; retry later."


async def _require_current_proxy_ops(
    resolver: UserAuthorizationResolver,
    user_id: str,
) -> JSONResponse | None:
    """Verify via live IdP lookup that ``user_id`` currently holds ``mcp-proxy-ops``."""
    try:
        current = await resolver.resolve(user_id)
    except UserNoLongerAuthorizedError:
        logger.warning("[Downstream OAuth] rejecting token grant: user_id=%s no longer authorized", user_id)
        return _oauth_token_error("invalid_grant", _MISSING_PROXY_OPS_GRANT_DESCRIPTION)
    except AuthorizationLookupUnavailableError:
        logger.warning("[Downstream OAuth] IdP lookup unavailable during token grant: user_id=%s", user_id)
        return _oauth_token_error(
            "temporarily_unavailable",
            _IDP_UNAVAILABLE_DETAIL,
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    if DownstreamOAuthConstants.PROXY_OPS_SCOPE not in current.scopes:
        logger.warning("[Downstream OAuth] rejecting token grant: user_id=%s lacks mcp-proxy-ops", user_id)
        return _oauth_token_error("invalid_grant", _MISSING_PROXY_OPS_GRANT_DESCRIPTION)
    return None


async def _require_browser_proxy_ops(resolver: UserAuthorizationResolver, user_id: str) -> None:
    """Verify via live IdP lookup that ``user_id`` currently holds ``mcp-proxy-ops``.

    Browser-route counterpart of ``_require_current_proxy_ops``: raises ``HTTPException`` with the
    Registry's ``{"detail": ...}`` shape (403 when the scope is missing, 503 when the IdP is down)
    instead of returning an RFC 6749 token error.
    """
    try:
        current = await resolver.resolve(user_id)
    except UserNoLongerAuthorizedError as e:
        logger.warning("[Downstream OAuth] rejecting browser request: user_id=%s no longer authorized", user_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_MISSING_PROXY_OPS_DETAIL) from e
    except AuthorizationLookupUnavailableError as e:
        logger.warning("[Downstream OAuth] IdP lookup unavailable during browser request: user_id=%s", user_id)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_IDP_UNAVAILABLE_DETAIL) from e

    if DownstreamOAuthConstants.PROXY_OPS_SCOPE not in current.scopes:
        logger.warning("[Downstream OAuth] rejecting browser request: user_id=%s lacks mcp-proxy-ops", user_id)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_MISSING_PROXY_OPS_DETAIL)


def _mint_downstream_access_token(user_id: str, client_id: str, server_path: str) -> str:
    """Mint a managed-agent access token scoped to one direct-connect ``(user_id, server_path)``."""
    return mint_managed_agent_token(
        settings.jwt_token_config,
        subject=user_id,
        client_id=client_id,
        requested_scopes=[DownstreamOAuthConstants.PROXY_OPS_SCOPE],
        expires_in_seconds=DownstreamOAuthConstants.ACCESS_TOKEN_TTL_SECONDS,
        iat=int(time.time()),
        extra_claims={
            "user_id": user_id,
            "server_path": server_path,
        },
    )


def _downstream_token_response(access_token: str, refresh_token: str) -> JSONResponse:
    return JSONResponse(
        status_code=200,
        content={
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": DownstreamOAuthConstants.ACCESS_TOKEN_TTL_SECONDS,
            "refresh_token": refresh_token,
            "scope": DownstreamOAuthConstants.PROXY_OPS_SCOPE,
        },
    )


async def _downstream_authorization_code_grant(
    *,
    store: DownstreamOAuthStoreProtocol,
    consent_store: ConsentStore,
    authorization_resolver: UserAuthorizationResolver,
    redis_client: Redis,
    user_id: str,
    server_path: str,
    code: str | None,
    client_id: str,
    client_secret: str | None,
    code_verifier: str | None,
    redirect_uri: str | None,
) -> JSONResponse:
    """Exchange a Layer B authorization code + PKCE verifier for an access + refresh token pair."""
    if not code or not code_verifier or not redirect_uri:
        return _oauth_token_error("invalid_request", "code, code_verifier and redirect_uri are required")

    if not await store.validate_client_credentials(client_id, client_secret):
        return _oauth_token_error("invalid_client", "invalid client credentials")

    raw = await redis_client.getdel(downstream_mcp_code_key(code))
    if not raw:
        return _oauth_token_error("invalid_grant", "invalid or expired code")

    try:
        entry = json.loads(raw)
        stored_challenge = entry["code_challenge"]
        stored_client_id = entry["client_id"]
        stored_redirect_uri = entry["redirect_uri"]
        bound_user_id = entry["user_id"]
        bound_server_path = entry["server_path"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        logger.error(f"[Downstream OAuth] corrupt code entry for code exchange: {e}")
        return _oauth_token_error("invalid_grant", "invalid or expired code")

    if create_s256_code_challenge(code_verifier) != stored_challenge:
        return _oauth_token_error("invalid_grant", "PKCE verification failed")

    if client_id != stored_client_id:
        return _oauth_token_error("invalid_client", "client_id mismatch")

    if redirect_uri != stored_redirect_uri:
        return _oauth_token_error("invalid_grant", "redirect_uri mismatch")

    # Bind the code to the (user_id, server_path) it was issued for, so a leaked code cannot be
    # redeemed under a different token endpoint URL.
    if user_id != bound_user_id or server_path != bound_server_path:
        return _oauth_token_error("invalid_grant", "code does not match this endpoint")

    effective_grant_id, consent_error = await _resolve_downstream_consent_grant(
        consent_store, user_id, client_id, entry.get("consent_grant_id")
    )
    if consent_error is not None:
        return consent_error

    # Run the live IdP gate after getdel + code validation rather than before getdel, so an
    # unauthenticated caller cannot trigger IdP lookups for arbitrary user_ids without a valid code.
    # On 503 the code is already consumed and the client must restart authorization.
    scope_error = await _require_current_proxy_ops(authorization_resolver, bound_user_id)
    if scope_error is not None:
        return scope_error

    access_token = _mint_downstream_access_token(bound_user_id, client_id, bound_server_path)
    refresh_token = secrets.token_urlsafe(32)
    await store.save_refresh_token(
        refresh_token,
        _downstream_refresh_data(client_id, bound_user_id, bound_server_path, effective_grant_id),
    )

    logger.info(f"[Downstream OAuth] token issued: user={user_id} server={server_path}")
    return _downstream_token_response(access_token, refresh_token)


async def _downstream_refresh_token_grant(
    *,
    store: DownstreamOAuthStoreProtocol,
    consent_store: ConsentStore,
    authorization_resolver: UserAuthorizationResolver,
    user_id: str,
    server_path: str,
    client_id: str,
    client_secret: str | None,
    refresh_token: str | None,
) -> JSONResponse:
    """Rotate a direct-connect refresh token and mint a fresh access token.

    The refresh token is bound to its issuing ``(user_id, server_path)`` so it cannot be redeemed
    under another endpoint URL. Rotation is atomic: a replayed token loses the race and is rejected.
    """
    if not refresh_token:
        return _oauth_token_error("invalid_request", "refresh_token is required")

    token_data = await store.get_refresh_token(refresh_token)
    if token_data is None:
        return _oauth_token_error("invalid_grant", "invalid or expired refresh_token")

    if token_data.get("client_id") != client_id:
        return _oauth_token_error("invalid_client", "client_id mismatch")

    if not await store.validate_client_credentials(client_id, client_secret):
        return _oauth_token_error("invalid_client", "invalid client credentials")

    if token_data.get("user_id") != user_id or token_data.get("server_path") != server_path:
        return _oauth_token_error("invalid_grant", "refresh_token does not match this endpoint")

    effective_grant_id, consent_error = await _resolve_downstream_consent_grant(
        consent_store, user_id, client_id, token_data.get("consent_grant_id")
    )
    if consent_error is not None:
        return consent_error

    scope_error = await _require_current_proxy_ops(authorization_resolver, user_id)
    if scope_error is not None:
        return scope_error

    new_refresh_token = secrets.token_urlsafe(32)
    rotated = await store.rotate_refresh_token(
        old_token=refresh_token,
        new_token=new_refresh_token,
        new_data=_downstream_refresh_data(client_id, user_id, server_path, effective_grant_id),
    )
    if rotated is None:
        return _oauth_token_error("invalid_grant", "refresh token already used")

    access_token = _mint_downstream_access_token(user_id, client_id, server_path)
    logger.info(f"[Downstream OAuth] refresh rotated: user={user_id} server={server_path}")
    return _downstream_token_response(access_token, new_refresh_token)


async def _downstream_device_code_grant(
    *,
    store: DownstreamOAuthStoreProtocol,
    consent_store: ConsentStore,
    authorization_resolver: UserAuthorizationResolver,
    user_id: str,
    server_path: str,
    device_code: str | None,
    client_id: str,
    client_secret: str | None,
) -> JSONResponse:
    """Exchange one approved device code for a downstream access/refresh token pair."""
    if not device_code:
        return _oauth_token_error("invalid_request", "device_code is required")

    if not await store.validate_client_credentials(client_id, client_secret):
        return _oauth_token_error("invalid_client", "invalid client credentials")

    device_data = await store.get_device_code(device_code)
    if device_data is None:
        return _oauth_token_error("invalid_grant", "device_code not found")

    if (
        device_data.get("client_id") != client_id
        or device_data.get("user_id") != user_id
        or device_data.get("server_path") != server_path
    ):
        return _oauth_token_error("invalid_grant", "device_code does not match this endpoint")

    if int(time.time()) > device_data.get("expires_at", 0):
        return _oauth_token_error("expired_token", "device_code has expired")

    device_status = device_data.get("status")
    if device_status == "pending":
        return _oauth_token_error("authorization_pending", "user has not yet authorized this request")
    if device_status == "denied":
        return _oauth_token_error("access_denied", "user denied authorization")
    if device_status == "failed":
        return _oauth_token_error(
            "server_error",
            "downstream authorization failed",
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    if device_status != "approved":
        return _oauth_token_error(
            "server_error",
            "unexpected server state",
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    effective_grant_id, consent_error = await _resolve_downstream_consent_grant(
        consent_store, user_id, client_id, device_data.get("consent_grant_id")
    )
    if consent_error is not None:
        return consent_error

    scope_error = await _require_current_proxy_ops(authorization_resolver, user_id)
    if scope_error is not None:
        return scope_error

    access_token = _mint_downstream_access_token(user_id, client_id, server_path)
    refresh_token = secrets.token_urlsafe(32)

    # Atomically validate/consume the device code and persist the refresh token. A Redis failure
    # leaves the approved device code intact so the client can safely retry.
    consumed_data = await store.consume_device_code_and_save_refresh_token(
        device_code,
        refresh_token,
        _downstream_refresh_data(client_id, user_id, server_path, effective_grant_id),
        expected_client_id=client_id,
        expected_user_id=user_id,
        expected_server_path=server_path,
    )
    if consumed_data is None:
        return _oauth_token_error("invalid_grant", "device_code state changed")

    logger.info(f"[Downstream OAuth] device token issued: user={user_id} server={server_path}")
    return _downstream_token_response(access_token, refresh_token)


@router.post("/downstream/oauth/token/{user_id}/{server_path:path}")
async def downstream_oauth_token(
    user_id: str,
    server_path: str,
    grant_type: str = Form(...),
    client_id: str = Form(...),
    client_secret: str | None = Form(None),
    code: str | None = Form(None),
    code_verifier: str | None = Form(None),
    redirect_uri: str | None = Form(None),
    refresh_token: str | None = Form(None),
    device_code: str | None = Form(None),
    redis_client: Redis = Depends(get_redis_client),
    store: DownstreamOAuthStoreProtocol = Depends(get_oauth_state_store),
    consent_store: ConsentStore = Depends(get_consent_store),
    authorization_resolver: UserAuthorizationResolver = Depends(get_authorization_resolver),
) -> JSONResponse:
    """Per-server downstream OAuth token endpoint (Layer B: registry-as-AS).

    Supports ``authorization_code``, ``refresh_token``, and the RFC 8628 ``device_code`` grant.
    All mint a managed-agent access token scoped to this ``(user_id, server_path)`` direct-connect
    proxy. No registry Bearer token is required.
    """
    try:
        if grant_type == "authorization_code":
            return await _downstream_authorization_code_grant(
                store=store,
                consent_store=consent_store,
                authorization_resolver=authorization_resolver,
                redis_client=redis_client,
                user_id=user_id,
                server_path=server_path,
                code=code,
                client_id=client_id,
                client_secret=client_secret,
                code_verifier=code_verifier,
                redirect_uri=redirect_uri,
            )

        if grant_type == "refresh_token":
            return await _downstream_refresh_token_grant(
                store=store,
                consent_store=consent_store,
                authorization_resolver=authorization_resolver,
                user_id=user_id,
                server_path=server_path,
                client_id=client_id,
                client_secret=client_secret,
                refresh_token=refresh_token,
            )

        if grant_type == DEVICE_CODE_GRANT_TYPE:
            return await _downstream_device_code_grant(
                store=store,
                consent_store=consent_store,
                authorization_resolver=authorization_resolver,
                user_id=user_id,
                server_path=server_path,
                device_code=device_code,
                client_id=client_id,
                client_secret=client_secret,
            )

        return _oauth_token_error("unsupported_grant_type", f"grant_type '{grant_type}' is not supported")
    except Exception:
        # A dependency failure (e.g. Redis) must still return the RFC 6749 §5.2 error shape, not a
        # bare FastAPI 500 — OAuth clients branch on the JSON ``error`` code, not on ``{"detail"}``.
        logger.exception(f"[Downstream OAuth] token endpoint failed: user={user_id} server={server_path}")
        return _oauth_token_error("server_error", "internal server error", status.HTTP_500_INTERNAL_SERVER_ERROR)


# ==================== Helper Functions ====================


def _redirect_to_page(
    request: Request,
    server_path: str,
    flag: str = "error",
    error_msg: str | None = None,
    *,
    client_branding: ClientBranding | None = None,
) -> RedirectResponse:
    """
    Generate a response that redirects to frontend OAuth callback page.
        /oauth-callback?type=success&serverPath=value
        /oauth-callback?type=error&serverPath=value&error=value
    """
    host = settings.registry_client_url
    encoded_path = quote(str(server_path))

    # Build full URL with host if request is provided
    redirect_url = f"{host}/oauth-callback?type={flag}&serverPath={encoded_path}"

    if error_msg and flag == "error":
        encoded_error = quote(str(error_msg))
        redirect_url += f"&error={encoded_error}"

    if client_branding is not None:
        redirect_url += f"&clientBranding={quote(client_branding)}"

    logger.info("[OAuth Redirect] Redirecting to %s page for server=%s", flag, encoded_path)
    return RedirectResponse(url=redirect_url)
