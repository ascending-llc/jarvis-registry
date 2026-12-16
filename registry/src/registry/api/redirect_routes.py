import base64
import binascii
import json
import logging
import secrets
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import quote, urlencode, urlparse

import httpx2
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from fastapi import APIRouter, Cookie, Depends, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse, Response

from registry_pkgs.core.client_categories import resolve_granted_scopes
from registry_pkgs.core.egress import internal_httpx2_client
from registry_pkgs.core.jwt_utils import decode_jwt
from registry_pkgs.core.scopes import filter_known_groups
from registry_pkgs.directory import (
    AuthorizationLookupUnavailableError,
    UserAuthorizationResolver,
    UserNoLongerAuthorizedError,
)
from registry_pkgs.oauth.user_service import UserService

from ..constants import MAX_RETURN_PATH_LENGTH
from ..core.config import settings
from ..deps import check_if_https, get_authorization_resolver, get_user_service
from ..utils.crypto_utils import (
    ABSOLUTE_SESSION_EXPIRES_SECONDS,
    REFRESH_TOKEN_EXPIRES_SECONDS,
    decrypt_value,
    encrypt_value,
    generate_access_token,
    generate_refresh_token,
    generate_token_pair,
    identity_from_claims,
    verify_refresh_token,
)
from ..utils.csrf import compute_csrf_token

logger = logging.getLogger(__name__)

router = APIRouter()

ACCESS_TOKEN_COOKIE_MAX_AGE_SECONDS = 86400
SESSION_STARTED_AT_CLOCK_SKEW_SECONDS = 300


def _set_csrf_cookie(response: Response, access_token: str, cookie_secure: bool) -> None:
    response.set_cookie(
        key=settings.csrf_cookie_name,
        value=compute_csrf_token(access_token),
        max_age=ACCESS_TOKEN_COOKIE_MAX_AGE_SECONDS,
        httponly=False,
        samesite="lax",
        secure=cookie_secure,
        path="/",
    )


def _delete_auth_cookies(response: Response) -> None:
    response.delete_cookie(key=settings.session_cookie_name, path="/")
    response.delete_cookie(key=settings.refresh_cookie_name, path="/")
    response.delete_cookie(key=settings.csrf_cookie_name, path="/")


def _delete_oauth2_login_cookies(response: Response) -> None:
    response.delete_cookie(settings.oauth2_code_verifier_cookie_name)
    response.delete_cookie(settings.oauth2_state_nonce_cookie_name)


def _oauth2_login_error_response(
    error_code: str,
    clear_oauth2_login_cookies: bool = False,
    quote_error: bool = False,
) -> RedirectResponse:
    error_value = quote(error_code) if quote_error else error_code
    response = RedirectResponse(url=f"{settings.registry_client_url}/login?error={error_value}", status_code=302)
    if clear_oauth2_login_cookies:
        _delete_oauth2_login_cookies(response)
    return response


def _parse_session_started_at(raw_value: object, now: int) -> int | None:
    """Parse session_started_at from refresh token claims.

    None is grandfathered for pre-deploy refresh tokens. Invalid non-null values
    are rejected by returning None so the caller can fail closed with 401.
    """
    if raw_value is None:
        return now
    if isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, int):
        ts = raw_value
    elif isinstance(raw_value, str) and raw_value.strip().isdecimal():
        ts = int(raw_value)
    else:
        return None
    if ts > now + SESSION_STARTED_AT_CLOCK_SKEW_SECONDS:
        return None
    return min(ts, now)


def _get_required_string_claim(claims: dict[str, Any], claim_name: str) -> str | None:
    value = claims.get(claim_name)
    if isinstance(value, str) and value.strip():
        return value
    return None


def _get_string_list_claim(claims: dict[str, Any], claim_name: str) -> list[str]:
    value = claims.get(claim_name)
    if value is None:
        return []
    if not isinstance(value, list):
        logger.warning("Ignoring non-list %s claim from OAuth token", claim_name)
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _decode_client_state(raw: str | None) -> dict[str, Any]:
    """Decode base64-JSON client state round-tripped through auth-server."""
    if not raw:
        return {}
    try:
        padded = raw + "=" * (-len(raw) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded))
    except (binascii.Error, json.JSONDecodeError, TypeError, UnicodeDecodeError):
        logger.warning("Failed to decode OAuth2 client_state")
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _sanitize_return_path(raw: object) -> str:
    """Return a safe same-origin SPA path, or an empty string if absent or unsafe."""
    if not isinstance(raw, str) or not raw:
        return ""
    if any(ord(c) < 0x20 for c in raw):
        return ""
    if not raw.startswith("/") or raw[1:2] in ("/", "\\"):
        return ""

    parsed = urlparse(raw)
    if parsed.scheme or parsed.netloc:
        return ""

    return raw


def _prepare_return_path_for_state(raw: str | None) -> str | None:
    """Return a bounded safe return path for OAuth state, or None if unusable."""
    sanitized = _sanitize_return_path(raw)
    if not sanitized or len(sanitized) > MAX_RETURN_PATH_LENGTH:
        return None
    return sanitized


def _is_valid_oauth2_state(client_state: dict[str, Any], expected_nonce: str | None) -> bool:
    nonce = client_state.get("nonce")
    return isinstance(nonce, str) and bool(expected_nonce) and secrets.compare_digest(nonce, expected_nonce)


async def get_oauth2_providers():
    """Fetch available OAuth2 providers from auth server"""
    try:
        async with internal_httpx2_client() as client:
            logger.info(f"Fetching OAuth2 providers from {settings.auth_server_url}/oauth2/providers")
            response = await client.get(f"{settings.auth_server_url}/oauth2/providers", timeout=5.0)
            logger.info(f"OAuth2 providers response: status={response.status_code}")
            if response.status_code == 200:
                data = response.json()
                providers = data.get("providers", [])
                logger.info(f"Successfully fetched {len(providers)} OAuth2 providers: {providers}")
                return providers
            else:
                logger.warning(f"Auth server returned non-200 status: {response.status_code}, body: {response.text}")
    except Exception as e:
        logger.warning(f"Failed to fetch OAuth2 providers from auth server: {e}", exc_info=True)
    return []


# OAuth2 login redirect avoid /auth/ route collision with auth server
@router.get("/redirect/{provider}")
async def oauth2_login_redirect(
    provider: str,
    next_path: Annotated[str | None, Query(alias="next")] = None,
    is_https: bool = Depends(check_if_https),
):
    """Redirect to auth server for OAuth2 login"""
    try:
        # Registry backend receives `code` from auth-server, and calls the /token endpoint of auth-server.
        # Therefore the redirect URI should be a route on Registry backend.
        registry_url = settings.registry_url
        auth_external_url = settings.auth_server_external_url
        state_nonce = secrets.token_urlsafe(24)
        state_data = {"nonce": state_nonce, "next": _prepare_return_path_for_state(next_path)}
        client_state = base64.urlsafe_b64encode(json.dumps(state_data).encode()).decode().rstrip("=")
        code_verifier = secrets.token_urlsafe(32)
        code_challenge = create_s256_code_challenge(code_verifier)
        auth_params = {
            "response_type": "code",
            "client_id": settings.registry_app_name,
            "redirect_uri": settings.registry_redirect_uri,
            "state": client_state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "resource": registry_url,
        }
        auth_url = f"{auth_external_url}/oauth2/login/{provider}?{urlencode(auth_params)}"
        logger.info(f"registry_url: {registry_url}, auth_external_url: {auth_external_url}, auth_url: {auth_url}")
        logger.info(f"Redirecting to OAuth2 login for provider {provider}: {auth_url}")
        resp = RedirectResponse(url=auth_url, status_code=302)
        resp.set_cookie(
            key=settings.oauth2_code_verifier_cookie_name,
            value=encrypt_value(code_verifier),
            max_age=settings.oauth_session_ttl_seconds,
            httponly=True,
            secure=settings.session_cookie_secure and is_https,
            samesite="lax",
        )
        resp.set_cookie(
            key=settings.oauth2_state_nonce_cookie_name,
            value=state_nonce,
            max_age=settings.oauth_session_ttl_seconds,
            httponly=True,
            secure=settings.session_cookie_secure and is_https,
            samesite="lax",
        )
        return resp
    except Exception as e:
        logger.error(f"Error redirecting to OAuth2 login for {provider}: {e}")
        return RedirectResponse(url="/login?error=oauth2_redirect_failed", status_code=302)


@router.get("/redirect")
async def oauth2_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    details: str | None = None,
    registry_oauth2_code_verifier: str | None = Cookie(None, alias=settings.oauth2_code_verifier_cookie_name),
    registry_oauth2_state_nonce: str | None = Cookie(None, alias=settings.oauth2_state_nonce_cookie_name),
    user_service: UserService = Depends(get_user_service),
    is_https: bool = Depends(check_if_https),
):
    """Handle OAuth2 callback from auth server
    This endpoint receives an authorization code and exchanges it for a JWT access token.
    The user_id has already been resolved by auth_server from MongoDB and included in the JWT.
    """
    state_verified = False
    try:
        client_state = _decode_client_state(state)
        if not _is_valid_oauth2_state(client_state, registry_oauth2_state_nonce):
            logger.warning("OAuth2 callback received invalid or missing state nonce")
            return _oauth2_login_error_response("oauth2_invalid_state", clear_oauth2_login_cookies=True)
        state_verified = True

        if error:
            logger.warning(f"OAuth2 callback received error: {error}, details: {details}")
            error_message = "Authentication failed"
            if error == "oauth2_error":
                error_message = f"OAuth2 provider error: {details}"
            elif error == "oauth2_init_failed":
                error_message = "Failed to initiate OAuth2 login"
            elif error == "oauth2_callback_failed":
                error_message = "OAuth2 authentication failed"

            return _oauth2_login_error_response(
                error_message,
                clear_oauth2_login_cookies=True,
                quote_error=True,
            )

        if not code:
            logger.error("Missing authorization code in OAuth2 callback")
            return _oauth2_login_error_response("oauth2_missing_code", clear_oauth2_login_cookies=True)

        if registry_oauth2_code_verifier is None:
            return _oauth2_login_error_response(
                "oauth2_missing_code_verifier",
                clear_oauth2_login_cookies=True,
            )

        try:
            code_verifier = decrypt_value(registry_oauth2_code_verifier)
        except Exception:
            logger.exception("failed to decrypt registry_oauth2_code_verifier cookie.")

            return _oauth2_login_error_response(
                "oauth2_missing_code_verifier",
                clear_oauth2_login_cookies=True,
            )

        # Exchange authorization code for JWT access token (standard OAuth2 flow)
        try:
            async with internal_httpx2_client() as client:
                response = await client.post(
                    f"{settings.auth_server_url}/oauth2/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": settings.registry_redirect_uri,
                        "client_id": settings.registry_app_name,
                        "client_secret": settings.registry_client_secret,
                        "code_verifier": code_verifier,
                    },
                    timeout=10.0,
                )

                if response.status_code != 200:
                    logger.error(f"Failed to exchange code for token: {response.status_code} - {response.text}")
                    return _oauth2_login_error_response(
                        "oauth2_token_exchange_failed",
                        clear_oauth2_login_cookies=True,
                    )

                token_response = response.json()
                access_token = token_response.get("access_token")

                if not access_token:
                    logger.error("No access_token returned from auth server")
                    return _oauth2_login_error_response(
                        "oauth2_invalid_response",
                        clear_oauth2_login_cookies=True,
                    )

                user_claims = decode_jwt(access_token, settings.jwt_public_key, settings.jwt_issuer)

                logger.info("OAuth2 callback exchanged code for JWT token for user ID %s", user_claims.get("sub"))

        except httpx2.TimeoutException:
            logger.error("Timeout exchanging authorization code with auth server")
            return _oauth2_login_error_response("oauth2_timeout", clear_oauth2_login_cookies=True)
        except Exception:
            logger.exception("Failed to exchange authorization code for token")

            return _oauth2_login_error_response("oauth2_exchange_error", clear_oauth2_login_cookies=True)

        if not user_claims.get("user_id"):
            logger.error("Auth-server token is missing user_id")
            return _oauth2_login_error_response(
                "User+not+found+in+registry",
                clear_oauth2_login_cookies=True,
            )

        user_obj = await user_service.get_user_by_user_id(user_claims["user_id"])

        if not user_obj:
            logger.error("Auth-server user_id does not resolve to a Registry user")
            return _oauth2_login_error_response(
                "User+not+found+in+registry",
                clear_oauth2_login_cookies=True,
            )

        # Merge OAuth claims with user object data
        # OAuth claims take precedence except for email and role which come from database
        groups = _get_string_list_claim(user_claims, "groups")
        user_info = {
            "user_id": str(user_obj.id),
            "username": user_obj.username,
            "email": user_obj.email or user_claims.get("email", ""),
            "groups": filter_known_groups(groups),
            "scopes": user_claims.get("scope", []),
            "role": user_obj.role,
            "auth_method": "oauth2",
            "provider": user_claims.get("auth_provider", "unknown"),
            "idp_id": user_claims.get("idp_id"),
            "iat": user_claims.get("iat"),
            "exp": user_claims.get("exp"),
        }

        # Generate JWT access and refresh tokens, honoring OAuth token timing
        access_token, refresh_token = generate_token_pair(**user_info)

        next_path = _sanitize_return_path(client_state.get("next"))
        resp = RedirectResponse(url=f"{settings.registry_client_url.rstrip('/')}{next_path}", status_code=302)

        # Delete ephemeral cookies that bind this OAuth login attempt.
        _delete_oauth2_login_cookies(resp)

        # Determine cookie security settings
        cookie_secure = settings.session_cookie_secure and is_https

        # Set access token cookie (1 day)
        resp.set_cookie(
            key=settings.session_cookie_name,  # jarvis_registry_session
            value=access_token,
            max_age=ACCESS_TOKEN_COOKIE_MAX_AGE_SECONDS,  # 1 day in seconds
            httponly=True,
            samesite="lax",
            secure=cookie_secure,
            path="/",
        )
        _set_csrf_cookie(resp, access_token, cookie_secure)

        # Set refresh token cookie (48 hours sliding)
        resp.set_cookie(
            key=settings.refresh_cookie_name,
            value=refresh_token,
            max_age=REFRESH_TOKEN_EXPIRES_SECONDS,
            httponly=True,
            samesite="lax",
            secure=cookie_secure,
            path="/",
        )

        logger.info(f"OAuth2 login successful for user {user_obj.username}, JWT tokens set in httpOnly cookies")
        return resp

    except Exception as e:
        logger.error(f"Error in OAuth2 callback: {e}")
        return _oauth2_login_error_response(
            "oauth2_callback_error",
            clear_oauth2_login_cookies=state_verified,
        )


@router.post("/redirect/logout")
async def logout_post():
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _delete_auth_cookies(response)

    return response


@router.post("/redirect/refresh")
async def refresh_token(
    request: Request,
    refresh: Annotated[str | None, Cookie(alias=settings.refresh_cookie_name)] = None,
    is_https: bool = Depends(check_if_https),
    resolver: UserAuthorizationResolver = Depends(get_authorization_resolver),
):
    """
    Refresh access token using refresh token from cookie.

    This endpoint is called by the frontend when it detects a 401 error.
    It validates the refresh token and generates a new access token if valid.
    """

    try:
        if not refresh:
            logger.debug("No refresh token in cookie")
            response = JSONResponse(status_code=401, content={"detail": "No refresh token available"})
            # Clear cookies when no refresh token
            _delete_auth_cookies(response)
            return response

        # Verify refresh token
        refresh_claims = verify_refresh_token(refresh)
        if not refresh_claims:
            logger.debug("Refresh token invalid or expired")
            response = JSONResponse(status_code=401, content={"detail": "Invalid or expired refresh token"})
            # Clear cookies when refresh token is invalid or expired
            _delete_auth_cookies(response)
            return response

        # Enforce 14-day absolute session cap regardless of refresh-token reissue activity
        now = int(datetime.now(UTC).timestamp())
        session_started_at = _parse_session_started_at(refresh_claims.get("session_started_at"), now)
        if session_started_at is None:
            logger.warning("Refresh token has invalid session_started_at claim")
            response = JSONResponse(status_code=401, content={"detail": "Invalid refresh token session"})
            _delete_auth_cookies(response)
            return response
        if now - session_started_at > ABSOLUTE_SESSION_EXPIRES_SECONDS:
            logger.info("Absolute session cap exceeded for refresh token; forcing re-login")
            response = JSONResponse(status_code=401, content={"detail": "Session expired, please log in again"})
            _delete_auth_cookies(response)
            return response

        # Extract user info from refresh token claims
        identity = identity_from_claims(refresh_claims)
        auth_method = _get_required_string_claim(refresh_claims, "auth_method")
        provider = _get_required_string_claim(refresh_claims, "provider")

        if identity is None or not auth_method or not provider:
            logger.warning("Refresh token missing required identity claims (sub/auth_method/provider)")
            response = JSONResponse(
                status_code=401, content={"detail": "Refresh token missing required identity claims"}
            )
            _delete_auth_cookies(response)
            return response

        user_id, username = identity

        try:
            current = await resolver.resolve(user_id)
        except UserNoLongerAuthorizedError:
            logger.info("User %s is no longer authorized during dashboard refresh; clearing session", user_id)
            response = JSONResponse(status_code=401, content={"detail": "Session expired, please log in again"})
            _delete_auth_cookies(response)
            return response
        except AuthorizationLookupUnavailableError:
            logger.warning("Authorization lookup unavailable during dashboard refresh for user %s", user_id)
            return JSONResponse(status_code=503, content={"detail": "Identity provider is temporarily unavailable"})

        groups = current.scope_groups
        scopes = resolve_granted_scopes(
            settings.jwt_token_config.registry_client_id,
            current.scopes,
            settings.jwt_token_config,
        )
        role = current.user.role
        email = current.user.email or ""

        logger.info("Refresh token valid for user %s (%s), generating new access token", username, auth_method)
        logger.debug("Recomputed user groups for refresh: %s, scopes: %s", groups, scopes)

        # Validate that we have the required information
        if not scopes:
            logger.warning(
                "Recomputed authorization for user %s has no scopes (groups: %s), cannot refresh",
                username,
                groups,
            )
            response = JSONResponse(
                status_code=401, content={"detail": "No permissions are currently assigned to this account"}
            )
            # Clear cookies when the user has no assigned permissions
            _delete_auth_cookies(response)
            return response

        # Generate new access and refresh tokens using information from refresh token.
        # Refresh tokens are stateless JWTs, so the previous token remains valid until its exp.
        try:
            new_access_token = generate_access_token(
                user_id=user_id,
                username=username,
                email=email,
                groups=groups,
                scopes=scopes,
                role=role,
                auth_method=auth_method,
                provider=provider,
            )

            new_refresh_token = generate_refresh_token(
                user_id=user_id,
                username=username,
                auth_method=auth_method,
                provider=provider,
                groups=groups,
                scopes=scopes,
                role=role,
                email=email,
                session_started_at=session_started_at,
            )

            # Determine cookie security settings
            cookie_secure = settings.session_cookie_secure and is_https

            # Create response with new tokens
            response = JSONResponse(status_code=200, content={"detail": "Token refreshed successfully"})

            # Update access token cookie (1 day)
            response.set_cookie(
                key=settings.session_cookie_name,  # jarvis_registry_session
                value=new_access_token,
                max_age=ACCESS_TOKEN_COOKIE_MAX_AGE_SECONDS,  # 1 day in seconds
                httponly=True,
                samesite="lax",
                secure=cookie_secure,
                path="/",
            )
            _set_csrf_cookie(response, new_access_token, cookie_secure)

            # Reissue refresh token cookie (48 hours sliding)
            response.set_cookie(
                key=settings.refresh_cookie_name,
                value=new_refresh_token,
                max_age=REFRESH_TOKEN_EXPIRES_SECONDS,
                httponly=True,
                samesite="lax",
                secure=cookie_secure,
                path="/",
            )

            logger.info(f"Successfully refreshed tokens for user {username}")
            return response

        except Exception as e:
            logger.error(f"Error generating new tokens during refresh: {e}")
            return JSONResponse(status_code=500, content={"detail": "Failed to complete token refresh"})

    except Exception as e:
        logger.error(f"Error during token refresh: {e}")
        return JSONResponse(status_code=500, content={"detail": "Token refresh failed"})
