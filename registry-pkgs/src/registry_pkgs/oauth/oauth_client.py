"""OAuth client using Authlib for OAuth 2.0 operations with PKCE support."""

import logging
import re
import secrets
from collections.abc import Callable
from typing import Any

import httpx2
from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.oauth2.rfc7636 import create_s256_code_challenge

from registry_pkgs.core.egress import guarded_httpx2_client, guarded_httpx2_transport
from registry_pkgs.core.upstream_errors import loggable_upstream_body

from .endpoint_binding import RESERVED_AUTHORIZATION_PARAMS
from .errors import OAuthTokenEndpointError
from .schemas import (
    MCPOAuthFlowMetadata,
    OAuthClientInformation,
    OAuthMetadata,
    OAuthProtectedResourceMetadata,
    OAuthTokens,
)

logger = logging.getLogger(__name__)

INVALID_CLIENT_ERROR = "invalid_client"
INVALID_GRANT_ERROR = "invalid_grant"
BAD_REFRESH_TOKEN_ERROR = "bad_refresh_token"

_RFC6749_ERROR_CODE_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _safe_error_code(error: str, *credentials: object) -> str | None:
    if not _RFC6749_ERROR_CODE_RE.fullmatch(error) or error in credentials:
        return None

    # A short credential like "grant" can overlap a fixed code that drives recovery.
    if error in (INVALID_CLIENT_ERROR, INVALID_GRANT_ERROR, BAD_REFRESH_TOKEN_ERROR):
        return error
    if any(isinstance(value, str) and value and value in error for value in credentials):
        return None
    return error


def _token_response_hook(*request_secrets: str | None) -> Callable[[httpx2.Response], httpx2.Response]:
    """Bind credentials to this request without exposing them in the callback's repr."""
    return lambda resp: _raise_for_token_endpoint_error(resp, request_secrets)


def _raise_for_token_endpoint_error(
    resp: httpx2.Response, request_secrets: tuple[str | None, ...] = ()
) -> httpx2.Response:
    """Raise on a 4xx or a 2xx carrying an OAuth error without an access token."""
    if not (resp.is_success or resp.is_client_error):
        return resp

    try:
        body = resp.json()
    except ValueError:
        body = None

    payload = body if isinstance(body, dict) else {}
    raw_error = payload.get("error")
    error = raw_error if isinstance(raw_error, str) else ""

    # A provider returning both fields may already have rotated the credentials.
    has_access_token = payload.get("access_token") not in (None, "")
    if resp.is_success and (not error or has_access_token):
        return resp

    error_code = _safe_error_code(
        error, *request_secrets, payload.get("access_token"), payload.get("refresh_token"), payload.get("id_token")
    )
    raise OAuthTokenEndpointError(
        f"Token endpoint returned {resp.status_code} ({error_code or 'no error code'})",
        error_code=error_code,
        status_code=resp.status_code,
    )


class OAuthClient:
    """OAuth client using Authlib for RFC-compliant OAuth 2.0 operations."""

    def __init__(self, registry_app_name: str):
        """Initialize OAuth client.

        Args:
            registry_app_name: Client name advertised during dynamic client registration
                (caller-supplied; e.g. settings.registry_app_name).
        """
        self._clients: dict[str, AsyncOAuth2Client] = {}
        self._registry_app_name = registry_app_name

    def generate_code_verifier(self) -> str:
        """Generate PKCE code_verifier using secure random generator."""
        return secrets.token_urlsafe(32)

    def generate_code_challenge(self, code_verifier: str) -> str:
        """Generate PKCE code_challenge from code_verifier using S256 method."""
        return create_s256_code_challenge(code_verifier)

    @staticmethod
    def _select_auth_method(supported_methods: list[str] | None) -> str:
        """
        Select the token endpoint auth method from the server's advertised list.

        Prefers client_secret_post over client_secret_basic for maximum compatibility
        with third-party MCP servers (e.g. HubSpot) that only accept POST body credentials.
        Defaults to client_secret_post when no methods are advertised. A list containing only
        ``none`` (a public client registered through DCR) selects ``none``.
        """
        methods = supported_methods or []
        if "client_secret_post" in methods:
            return "client_secret_post"
        if "client_secret_basic" in methods:
            return "client_secret_basic"
        if methods == ["none"]:
            return "none"
        return "client_secret_post"  # safe default when server does not advertise methods

    def _get_client(self, flow_metadata: MCPOAuthFlowMetadata, code_verifier: str | None = None) -> AsyncOAuth2Client:
        """
        Create Authlib OAuth2 client for the flow.

        Args:
            flow_metadata: OAuth flow metadata
            code_verifier: PKCE code verifier (required for token exchange)

        Returns:
            AsyncOAuth2Client configured for the flow
        """
        client_info = flow_metadata.client_info
        metadata = flow_metadata.metadata

        supported_methods = metadata.token_endpoint_auth_methods_supported
        auth_method = self._select_auth_method(supported_methods)
        logger.debug(f"Token endpoint auth method selected: {auth_method} (supported: {supported_methods})")

        # Create Authlib client
        client = AsyncOAuth2Client(
            client_id=client_info.client_id,
            client_secret=client_info.client_secret,
            redirect_uri=client_info.redirect_uris[0] if client_info.redirect_uris else None,
            scope=client_info.scope,
            token_endpoint=metadata.token_endpoint,
            token_endpoint_auth_method=auth_method,
            code_challenge_method="S256",
            timeout=30.0,
            transport=guarded_httpx2_transport(),
            trust_env=False,
        )

        # Store code_verifier for token exchange
        if code_verifier:
            client.code_verifier = code_verifier

        return client

    async def build_authorization_url(
        self, flow_metadata: MCPOAuthFlowMetadata, code_challenge: str, flow_id: str
    ) -> str:
        """
        Build OAuth authorization URL with PKCE.

        Args:
            flow_metadata: OAuth flow metadata
            code_challenge: PKCE code challenge
            flow_id: Flow identifier (for logging)

        Returns:
            Authorization URL with all required parameters
        """
        client_info = flow_metadata.client_info
        metadata = flow_metadata.metadata
        state = flow_metadata.state

        # Create temporary client for URL generation
        client = self._get_client(flow_metadata)

        # Prepare authorization URL parameters: drop reserved keys from additional_params
        # and apply security parameters last so they always win.
        params: dict[str, Any] = {}

        if client_info.additional_params:
            for key, value in client_info.additional_params.items():
                if isinstance(key, str) and key.lower() in RESERVED_AUTHORIZATION_PARAMS:
                    logger.warning("Ignoring reserved OAuth authorization parameter '%s' in additional_params", key)
                    continue
                params[key] = value

        # Add resource parameter for RFC 8707 Resource Indicator support
        if flow_metadata.resource_metadata and flow_metadata.resource_metadata.resource:
            params["resource"] = flow_metadata.resource_metadata.resource

        params["state"] = state
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"

        # Build authorization URL using Authlib
        authorization_url, _ = client.create_authorization_url(
            metadata.authorization_endpoint,
            **params,
        )

        return authorization_url

    async def exchange_code_for_tokens(
        self, flow_metadata: MCPOAuthFlowMetadata, authorization_code: str
    ) -> OAuthTokens | None:
        """
        Exchange authorization code for access tokens using PKCE.

        Args:
            flow_metadata: OAuth flow metadata with code_verifier
            authorization_code: Authorization code from OAuth provider

        Returns:
            OAuthTokens on success, or None if the exchange failed without a clear rejection.

        Raises:
            OAuthTokenEndpointError: The endpoint returned a 4xx or a 2xx with an error and no access token.
        """
        if not flow_metadata.metadata or not flow_metadata.client_info:
            logger.error("Missing metadata or client info for token exchange")
            return None

        token_url = flow_metadata.metadata.token_endpoint
        if not token_url:
            logger.error("No token endpoint in metadata")
            return None

        logger.debug(f"Exchanging code for tokens at {token_url}")

        # Create client with code_verifier for PKCE
        client = self._get_client(flow_metadata, flow_metadata.code_verifier)
        client.register_compliance_hook(
            "access_token_response",
            _token_response_hook(
                authorization_code, flow_metadata.code_verifier, flow_metadata.client_info.client_secret
            ),
        )
        try:
            # Additional parameters from config
            extra_params = {}
            if flow_metadata.client_info.additional_params:
                extra_params.update(flow_metadata.client_info.additional_params)

            # Add resource parameter for RFC 8707 Resource Indicator support
            if flow_metadata.resource_metadata and flow_metadata.resource_metadata.resource:
                extra_params["resource"] = flow_metadata.resource_metadata.resource

            # Exchange code for tokens using Authlib
            # Authlib automatically handles PKCE, client authentication, and token response parsing
            token_response = await client.fetch_token(
                token_url,
                code=authorization_code,
                code_verifier=flow_metadata.code_verifier,
                **extra_params,
            )

            logger.info("Token exchange successful")

            return OAuthTokens(
                access_token=token_response.get("access_token"),
                token_type=token_response.get("token_type", "Bearer"),
                expires_in=token_response.get("expires_in"),
                refresh_token=token_response.get("refresh_token"),
                scope=token_response.get("scope"),
                expires_at=token_response.get("expires_at"),  # Authlib calculates this automatically
            )

        except OAuthTokenEndpointError as e:
            logger.error(f"Token endpoint rejected the code exchange: {e}")
            raise
        except Exception as e:
            logger.error(f"Failed to exchange code for tokens: {e}", exc_info=True)
            return None
        finally:
            await client.aclose()

    async def refresh_tokens(
        self, oauth_config: dict[str, Any], refresh_token: str, *, resource: str | None = None
    ) -> OAuthTokens | None:
        """
        Refresh OAuth tokens using refresh token.

        No ``scope`` is sent, so the original grant's scopes are kept (RFC 6749 §6).

        Args:
            oauth_config: Client and endpoint configuration (client_id, client_secret, token_url,
                token_endpoint_auth_methods_supported)
            refresh_token: Current refresh token
            resource: RFC 8707 resource indicator, sent when not None

        Returns:
            New OAuthTokens on success, or None if the refresh failed without a clear rejection.

        Raises:
            OAuthTokenEndpointError: The endpoint returned a 4xx or a 2xx with an error and no access token.
        """
        token_url = oauth_config.get("token_url")
        if not token_url:
            logger.error("No token URL for refresh")
            return None

        # Determine client authentication method
        auth_methods = oauth_config.get("token_endpoint_auth_methods_supported")
        auth_method = self._select_auth_method(auth_methods)

        # No scope: Authlib adds the client's scope to the refresh body when one is set.
        client = AsyncOAuth2Client(
            client_id=oauth_config.get("client_id", ""),
            client_secret=oauth_config.get("client_secret"),
            token_endpoint=token_url,
            token_endpoint_auth_method=auth_method,
            timeout=30.0,
            transport=guarded_httpx2_transport(),
            trust_env=False,
        )
        client.register_compliance_hook(
            "refresh_token_response", _token_response_hook(refresh_token, oauth_config.get("client_secret"))
        )
        try:
            logger.debug(f"Refreshing tokens at {token_url}")

            extra_params: dict[str, str] = {}
            if resource is not None:
                extra_params["resource"] = resource

            token_response = await client.refresh_token(token_url, refresh_token=refresh_token, **extra_params)

            logger.info("Token refresh successful")

            return OAuthTokens(
                access_token=token_response.get("access_token"),
                token_type=token_response.get("token_type", "Bearer"),
                expires_in=token_response.get("expires_in"),
                refresh_token=token_response.get("refresh_token", refresh_token),  # Keep old if not rotated
                scope=token_response.get("scope"),
                expires_at=token_response.get("expires_at"),  # Authlib calculates this automatically
            )

        except OAuthTokenEndpointError as e:
            logger.warning(f"Token endpoint rejected the refresh: {e}")
            raise
        except Exception as e:
            logger.error(f"Failed to refresh tokens: {e}", exc_info=True)
            return None
        finally:
            await client.aclose()

    async def close(self):
        """Close all HTTP clients."""
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()

    async def register_client(
        self,
        server_url: str,
        metadata: OAuthMetadata,
        resource_metadata: OAuthProtectedResourceMetadata | None = None,
        redirect_uri: str | None = None,
        token_exchange_method: str | None = None,
        *,
        scope: str | None,
    ) -> OAuthClientInformation:
        """
        Dynamically register OAuth client (RFC 7591).

        Args:
            server_url: Authorization server URL
            metadata: OAuth server metadata
            resource_metadata: Protected resource metadata (optional)
            redirect_uri: Redirect URI for callbacks
            token_exchange_method: Preferred token endpoint auth method
            scope: Scope to register, chosen by discovery (``DiscoveryResult.scope``); omitted when None

        Returns:
            OAuthClientInformation with registered client_id and client_secret

        Raises:
            ValueError: If registration_endpoint is not available
            httpx2.HTTPError: If registration request fails
        """
        if not metadata.registration_endpoint:
            raise ValueError(f"Server {server_url} does not support dynamic client registration")

        logger.info(f"[DCR] Registering OAuth client for {server_url}")

        # Build client metadata
        client_metadata = {
            "client_name": self._registry_app_name,
            "redirect_uris": [redirect_uri] if redirect_uri else [],
            "grant_types": self._negotiate_grant_types(metadata),
            "response_types": metadata.response_types_supported or ["code"],
            "token_endpoint_auth_method": self._negotiate_auth_method(metadata, token_exchange_method),
        }
        if scope is not None:
            client_metadata["scope"] = scope

        logger.debug(f"[DCR] Client metadata: {client_metadata}")

        # Make registration request
        async with guarded_httpx2_client(timeout=30.0) as client:
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
            }

            response = await client.post(
                metadata.registration_endpoint,
                json=client_metadata,
                headers=headers,
            )

            if not response.is_success:
                logger.error(
                    "[DCR] Registration failed: %s - %s",
                    response.status_code,
                    loggable_upstream_body(response.text),
                )
                raise httpx2.HTTPError(f"Client registration failed: upstream returned HTTP {response.status_code}")

        # Parse response
        registration_response = response.json()

        client_info = OAuthClientInformation(
            client_id=registration_response["client_id"],
            client_secret=registration_response.get("client_secret"),
            redirect_uris=registration_response.get("redirect_uris", [redirect_uri] if redirect_uri else []),
            scope=registration_response.get("scope", client_metadata.get("scope")),
            grant_types=registration_response.get("grant_types", client_metadata["grant_types"]),
            token_endpoint_auth_method=registration_response.get(
                "token_endpoint_auth_method", client_metadata["token_endpoint_auth_method"]
            ),
            client_secret_expires_at=registration_response.get("client_secret_expires_at"),
        )

        logger.info(
            f"[DCR] Client registered successfully: client_id={client_info.client_id}, "
            f"has_secret={bool(client_info.client_secret)}"
        )

        return client_info

    def _negotiate_grant_types(self, metadata: OAuthMetadata) -> list[str]:
        """
        Negotiate grant types based on server support.

        Args:
            metadata: OAuth server metadata

        Returns:
            List of grant types to request
        """
        supported_grants = metadata.grant_types_supported or ["authorization_code"]
        requested_grants = ["authorization_code"]

        if "refresh_token" in supported_grants:
            requested_grants.append("refresh_token")
            logger.debug("[DCR] Server supports refresh_token grant")

        return requested_grants

    def _negotiate_auth_method(self, metadata: OAuthMetadata, preferred_method: str | None = None) -> str:
        """
        Negotiate token endpoint authentication method.

        Priority:
        1. Use preferred_method if specified and supported
        2. Prefer client_secret_basic (most secure)
        3. Fallback to client_secret_post
        4. Last resort: none (public client)

        Args:
            metadata: OAuth server metadata
            preferred_method: Preferred authentication method

        Returns:
            Token endpoint authentication method
        """
        supported = metadata.token_endpoint_auth_methods_supported or []

        if preferred_method and preferred_method in supported:
            return preferred_method

        if "client_secret_basic" in supported:
            return "client_secret_basic"
        if "client_secret_post" in supported:
            return "client_secret_post"
        if "none" in supported:
            return "none"

        # Default if server doesn't advertise methods
        return "client_secret_basic"
