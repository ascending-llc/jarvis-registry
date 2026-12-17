"""Unit tests for OAuth token grant dispatch and request validation."""

import json
import logging
import time
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.responses import JSONResponse
from tests.support.oauth_state_store import InMemoryOAuthStateStore

from auth_server.core.config import settings
from auth_server.models.token_grants import (
    AuthorizationCodeTokenRequest,
    DeviceCodeTokenRequest,
    OAuthTokenRequest,
    RefreshTokenRequest,
)
from auth_server.services.token_grant_service import TokenGrantService, validate_token_grant_request
from registry_pkgs.core.client_categories import (
    AUTHORIZATION_CODE_GRANT_TYPE,
    DEVICE_CODE_GRANT_TYPE,
    REFRESH_TOKEN_GRANT_TYPE,
    REGISTRY_CLI_CLIENT_ID,
)
from registry_pkgs.core.consent_store import LEGACY_CONSENT_GRANT_ID, ConsentStore
from registry_pkgs.core.jwt_tokens import MintedManagedAgentToken, verify_managed_agent_token
from registry_pkgs.directory import (
    AuthorizationLookupUnavailableError,
    CurrentAuthorization,
    UserAuthorizationResolver,
    UserNoLongerAuthorizedError,
)


def _stub_resolver(
    *,
    scope_groups: list[str] | None = None,
    scopes: list[str] | None = None,
    side_effect: Exception | None = None,
) -> Mock:
    resolver = Mock(spec=UserAuthorizationResolver)
    if side_effect is not None:
        resolver.resolve = AsyncMock(side_effect=side_effect)
    else:
        resolver.resolve = AsyncMock(
            return_value=CurrentAuthorization(
                user=Mock(id="user-123"),
                scope_groups=[] if scope_groups is None else scope_groups,
                scopes=["mcp-proxy-ops"] if scopes is None else scopes,
            )
        )
    return resolver


@pytest.fixture
def service() -> TokenGrantService:
    return TokenGrantService(
        store=InMemoryOAuthStateStore(),
        consent_store=Mock(spec=ConsentStore),
        resolver=_stub_resolver(),
    )


@pytest.mark.parametrize(
    "params, expected_description",
    [
        ({"client_id": "mcp-client-test"}, "grant_type is required"),
        ({"grant_type": AUTHORIZATION_CODE_GRANT_TYPE}, "client_id is required"),
    ],
)
def test_validate_request_rejects_missing_required_parameters(
    params: dict[str, str],
    expected_description: str,
) -> None:
    response = validate_token_grant_request(params)

    assert not isinstance(response, OAuthTokenRequest)
    assert response.status_code == 400
    assert expected_description.encode() in response.body


async def test_exchange_rejects_unsupported_grant(
    service: TokenGrantService,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="auth_server.services.token_grant_service")

    response = await service.exchange(OAuthTokenRequest(grant_type="password", client_id="mcp-client-test"))

    assert response.status_code == 400
    assert b"unsupported_grant_type" in response.body
    assert "client_id: mcp-client-test" in caplog.text


@pytest.mark.parametrize(
    "grant_request, method_name",
    [
        (
            AuthorizationCodeTokenRequest(
                grant_type=AUTHORIZATION_CODE_GRANT_TYPE,
                client_id="mcp-client-test",
                code="code",
                redirect_uri="https://example.com/callback",
            ),
            "_exchange_authorization_code",
        ),
        (
            DeviceCodeTokenRequest(
                grant_type=DEVICE_CODE_GRANT_TYPE,
                client_id="mcp-client-test",
                device_code="device-code",
            ),
            "_exchange_device_code",
        ),
        (
            RefreshTokenRequest(
                grant_type=REFRESH_TOKEN_GRANT_TYPE,
                client_id="mcp-client-test",
                refresh_token="refresh-token",
            ),
            "_exchange_refresh_token",
        ),
    ],
)
async def test_exchange_dispatches_supported_grant(
    service: TokenGrantService,
    grant_request: AuthorizationCodeTokenRequest | DeviceCodeTokenRequest | RefreshTokenRequest,
    method_name: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="auth_server.services.token_grant_service")
    expected = Mock()
    with patch.object(service, method_name, new=AsyncMock(return_value=expected)) as grant_method:
        response = await service.exchange(grant_request)

    assert response is expected
    grant_method.assert_awaited_once_with(grant_request)
    assert "client_id: mcp-client-test" in caplog.text


def test_validate_request_rejects_non_string_fields() -> None:
    response = validate_token_grant_request(
        {
            "grant_type": AUTHORIZATION_CODE_GRANT_TYPE,
            "client_id": ["mcp-client-test"],
            "code": "code",
            "redirect_uri": "https://example.com/callback",
        }
    )

    assert not isinstance(response, OAuthTokenRequest)
    assert response.status_code == 400
    assert b"invalid_request" in response.body


async def test_refresh_exchange_returns_invalid_grant_when_rotation_loses_race() -> None:
    store = InMemoryOAuthStateStore()
    await store.save_client(
        "mcp-client-race",
        {"grant_types": [REFRESH_TOKEN_GRANT_TYPE], "token_endpoint_auth_method": "none"},
    )
    await store.save_refresh_token(
        "old-refresh-token",
        {
            "client_id": "mcp-client-race",
            "user_info": {"username": "race-user", "groups": [], "user_id": "user-123"},
            "scope": "mcp-proxy-ops",
        },
    )
    service = TokenGrantService(
        store=store,
        consent_store=Mock(spec=ConsentStore, **{"get_client_grant_id.return_value": LEGACY_CONSENT_GRANT_ID}),
        resolver=_stub_resolver(),
    )
    grant_request = RefreshTokenRequest(
        grant_type=REFRESH_TOKEN_GRANT_TYPE,
        client_id="mcp-client-race",
        refresh_token="old-refresh-token",
    )

    with (
        patch.object(store, "rotate_refresh_token", return_value=None) as rotate,
        patch(
            "auth_server.services.token_grant_service.mint_managed_agent_token_with_scope",
            return_value=MintedManagedAgentToken("unused-token", "mcp-proxy-ops"),
        ) as mint,
    ):
        response = await service.exchange(grant_request)

    assert response.status_code == 400
    assert b"refresh token already used" in response.body
    mint.assert_called_once()
    rotate.assert_awaited_once()


async def test_refresh_exchange_propagates_unexpected_store_failure() -> None:
    store = Mock(spec=InMemoryOAuthStateStore)
    store.get_refresh_token.side_effect = RuntimeError("store unavailable")
    service = TokenGrantService(store=store, consent_store=Mock(spec=ConsentStore), resolver=_stub_resolver())
    grant_request = RefreshTokenRequest(
        grant_type=REFRESH_TOKEN_GRANT_TYPE,
        client_id="mcp-client-test",
        refresh_token="refresh-token",
    )

    with pytest.raises(RuntimeError, match="store unavailable"):
        await service.exchange(grant_request)


async def _prepare_grant(
    kind: str,
    user_info: dict,
    *,
    stored_grant_id: str | None = LEGACY_CONSENT_GRANT_ID,
    presented_grant_id: str | None = None,
    client_id: str | None = None,
) -> tuple[TokenGrantService, OAuthTokenRequest]:
    if client_id is None:
        client_id = REGISTRY_CLI_CLIENT_ID if kind == DEVICE_CODE_GRANT_TYPE else "mcp-client-identity"
    store = InMemoryOAuthStateStore()
    await store.save_client(client_id, {"grant_types": [kind], "token_endpoint_auth_method": "none"})
    context = {"client_id": client_id, "expires_at": int(time.time()) + 600}
    if presented_grant_id is not None:
        context["consent_grant_id"] = presented_grant_id
    if kind == AUTHORIZATION_CODE_GRANT_TYPE:
        await store.save_authcode(
            "code",
            {
                **context,
                "user_info": user_info,
                "redirect_uri": "https://client.example/callback",
                "resolved_scope": ["mcp-proxy-ops"],
            },
        )
        request = AuthorizationCodeTokenRequest(
            grant_type=kind,
            client_id=client_id,
            code="code",
            redirect_uri="https://client.example/callback",
        )
    elif kind == DEVICE_CODE_GRANT_TYPE:
        await store.save_device_code(
            "device",
            {
                **context,
                "mapped_user": user_info,
                "resolved_scope": ["skills-read"],
                "status": "approved",
                "user_code": "USER-CODE",
            },
            600,
        )
        request = DeviceCodeTokenRequest(grant_type=kind, client_id=client_id, device_code="device")
    else:
        await store.save_refresh_token("refresh", {**context, "user_info": user_info, "scope": "mcp-proxy-ops"})
        request = RefreshTokenRequest(grant_type=kind, client_id=client_id, refresh_token="refresh")
    default_scopes = ["skills-read"] if client_id == REGISTRY_CLI_CLIENT_ID else ["mcp-proxy-ops"]
    return TokenGrantService(
        store,
        Mock(spec=ConsentStore, **{"get_client_grant_id.return_value": stored_grant_id}),
        _stub_resolver(scopes=default_scopes),
    ), request


@pytest.mark.parametrize("kind", [AUTHORIZATION_CODE_GRANT_TYPE, DEVICE_CODE_GRANT_TYPE, REFRESH_TOKEN_GRANT_TYPE])
@pytest.mark.parametrize(
    "stored_grant_id, presented_grant_id, accepted",
    [
        pytest.param(LEGACY_CONSENT_GRANT_ID, None, True, id="legacy"),
        pytest.param("grant-1", "grant-1", True, id="matching"),
        pytest.param(None, "grant-1", False, id="revoked"),
        pytest.param("grant-2", "grant-1", False, id="reapproved"),
    ],
)
async def test_grants_require_the_original_consent_grant(
    kind: str, stored_grant_id: str | None, presented_grant_id: str | None, accepted: bool
) -> None:
    service, request = await _prepare_grant(
        kind,
        {"user_id": "user-123", "username": "user"},
        stored_grant_id=stored_grant_id,
        presented_grant_id=presented_grant_id,
    )
    with (
        patch.object(service, "_mint_response", wraps=service._mint_response) as mint,
        patch.object(service._store, "rotate_refresh_token", wraps=service._store.rotate_refresh_token) as rotate,
    ):
        response = await service.exchange(request)

    service._consent_store.get_client_grant_id.assert_awaited_once_with("user-123", request.client_id)
    if accepted:
        assert not isinstance(response, JSONResponse)
        mint.assert_called_once()
        assert (await service._store.get_refresh_token(response.refresh_token))["consent_grant_id"] == stored_grant_id
        claims = verify_managed_agent_token(service._token_config, response.access_token)
        assert "consent_grant_id" not in claims
        if kind == REFRESH_TOKEN_GRANT_TYPE:
            rotate.assert_awaited_once()
            assert await service._store.get_refresh_token("refresh") is None
    else:
        assert response.status_code == 400
        assert json.loads(response.body) == {
            "error": "invalid_grant",
            "error_description": "User consent is required. Restart the authorization flow.",
        }
        mint.assert_not_called()
        rotate.assert_not_awaited()
        assert set(service._store.refresh_tokens_storage) == (
            {"refresh"} if kind == REFRESH_TOKEN_GRANT_TYPE else set()
        )


@pytest.mark.parametrize("presented_grant_id", [None, "grant-1"])
async def test_refresh_rotations_preserve_consent_grant(presented_grant_id: str | None) -> None:
    expected_grant_id = presented_grant_id if presented_grant_id is not None else LEGACY_CONSENT_GRANT_ID
    service, request = await _prepare_grant(
        REFRESH_TOKEN_GRANT_TYPE,
        {"user_id": "user-123", "username": "user"},
        stored_grant_id=expected_grant_id,
        presented_grant_id=presented_grant_id,
    )

    for _ in range(2):
        previous_token = request.refresh_token
        response = await service.exchange(request)
        assert not isinstance(response, JSONResponse)
        assert await service._store.get_refresh_token(previous_token) is None
        assert (await service._store.get_refresh_token(response.refresh_token))["consent_grant_id"] == expected_grant_id
        request = RefreshTokenRequest(
            grant_type=REFRESH_TOKEN_GRANT_TYPE,
            client_id=request.client_id,
            refresh_token=response.refresh_token,
        )


@pytest.mark.parametrize("kind", [AUTHORIZATION_CODE_GRANT_TYPE, DEVICE_CODE_GRANT_TYPE])
async def test_grants_check_consent_from_consumed_context(kind: str) -> None:
    service, request = await _prepare_grant(
        kind,
        {"user_id": "user-123", "username": "user"},
        stored_grant_id="current-grant",
        presented_grant_id="current-grant",
    )
    if kind == AUTHORIZATION_CODE_GRANT_TYPE:
        consumed = {**await service._store.get_authcode("code"), "consent_grant_id": "old-grant"}
        consume_method = "consume_authcode"
    else:
        consumed = {**await service._store.get_device_code("device"), "consent_grant_id": "old-grant"}
        consume_method = "consume_device_code"
    with (
        patch.object(service._store, consume_method, return_value=consumed),
        patch.object(service, "_mint_response") as mint,
    ):
        response = await service.exchange(request)

    assert response.status_code == 400
    assert json.loads(response.body)["error"] == "invalid_grant"
    mint.assert_not_called()
    assert service._store.refresh_tokens_storage == {}


@pytest.mark.parametrize("kind", [AUTHORIZATION_CODE_GRANT_TYPE, DEVICE_CODE_GRANT_TYPE, REFRESH_TOKEN_GRANT_TYPE])
async def test_registry_client_grants_skip_consent_and_omit_grant_id(kind: str) -> None:
    service, request = await _prepare_grant(
        kind,
        {"user_id": "user-123", "username": "user"},
        stored_grant_id=None,
        client_id=settings.registry_app_name,
    )
    request.client_secret = settings.registry_client_secret

    response = await service.exchange(request)

    assert not isinstance(response, JSONResponse)
    service._consent_store.get_client_grant_id.assert_not_awaited()
    assert "consent_grant_id" not in await service._store.get_refresh_token(response.refresh_token)


@pytest.mark.parametrize("kind", [AUTHORIZATION_CODE_GRANT_TYPE, DEVICE_CODE_GRANT_TYPE, REFRESH_TOKEN_GRANT_TYPE])
@pytest.mark.parametrize("user_id", [None, "", "   ", 123])
async def test_grants_reject_missing_or_invalid_stored_user_id(kind: str, user_id: object) -> None:
    user_info = {"username": "same-name", "email": "person@example.com", "groups": []}
    if user_id is not None:
        user_info["user_id"] = user_id
    service, request = await _prepare_grant(kind, user_info)
    with patch.object(service, "_mint_response") as mint:
        response = await service.exchange(request)
    assert response.status_code == 400
    assert b'"error":"invalid_grant"' in response.body
    assert b"Please sign in again." in response.body
    mint.assert_not_called()
    assert set(service._store.refresh_tokens_storage) == ({"refresh"} if kind == REFRESH_TOKEN_GRANT_TYPE else set())


@pytest.mark.parametrize("kind", [AUTHORIZATION_CODE_GRANT_TYPE, DEVICE_CODE_GRANT_TYPE, REFRESH_TOKEN_GRANT_TYPE])
@pytest.mark.parametrize("email", ["person@example.com", None])
async def test_grants_preserve_stored_identity_in_access_and_refresh_tokens(kind: str, email: str | None) -> None:
    user_info = {
        "user_id": "507f1f77bcf86cd799439011",
        "username": "display-name",
        "name": "Display Name",
        "idp_id": "provider-subject",
        "groups": [],
        "provider": "entra",
    }
    if email is not None:
        user_info["email"] = email
    service, request = await _prepare_grant(kind, user_info)
    response = await service.exchange(request)

    claims = verify_managed_agent_token(service._token_config, response.access_token)
    assert claims["sub"] == claims["user_id"] == user_info["user_id"]
    assert claims["preferred_username"] == user_info["username"]
    assert claims["email"] == email
    expected_scope = "skills-read" if kind == DEVICE_CODE_GRANT_TYPE else "mcp-proxy-ops"
    assert claims["scope"] == response.scope == expected_scope
    if kind == REFRESH_TOKEN_GRANT_TYPE:
        assert "name" not in claims
        assert "idp_id" not in claims
    else:
        assert claims["name"] == user_info["name"]
        assert claims["idp_id"] == user_info["idp_id"]
    assert (await service._store.get_refresh_token(response.refresh_token))["user_info"] == user_info


@pytest.mark.parametrize("kind", [AUTHORIZATION_CODE_GRANT_TYPE, DEVICE_CODE_GRANT_TYPE])
async def test_grants_validate_identity_from_consumed_context(kind: str) -> None:
    service, request = await _prepare_grant(kind, {"user_id": "user-123", "username": "user"})
    if kind == AUTHORIZATION_CODE_GRANT_TYPE:
        consumed = {**await service._store.get_authcode("code"), "user_info": {"username": "user"}}
        consume_method = "consume_authcode"
    else:
        consumed = {**await service._store.get_device_code("device"), "mapped_user": {"username": "user"}}
        consume_method = "consume_device_code"
    with (
        patch.object(service._store, consume_method, return_value=consumed),
        patch.object(service, "_mint_response") as mint,
    ):
        response = await service.exchange(request)
    assert response.status_code == 400
    assert b"Please sign in again." in response.body
    mint.assert_not_called()


async def test_refresh_without_consent_does_not_mint_or_rotate() -> None:
    service, request = await _prepare_grant(REFRESH_TOKEN_GRANT_TYPE, {"user_id": "user-123", "username": "user"})
    service._consent_store.get_client_grant_id.return_value = None
    with patch.object(service, "_mint_response") as mint:
        response = await service.exchange(request)
    assert response.status_code == 400
    assert b"User consent is required" in response.body
    service._consent_store.get_client_grant_id.assert_awaited_once_with("user-123", request.client_id)
    mint.assert_not_called()
    assert await service._store.get_refresh_token("refresh") is not None


@pytest.mark.parametrize("kind", [AUTHORIZATION_CODE_GRANT_TYPE, DEVICE_CODE_GRANT_TYPE, REFRESH_TOKEN_GRANT_TYPE])
async def test_grants_reject_wrong_client_without_minting(kind: str) -> None:
    service, request = await _prepare_grant(kind, {"user_id": "user-123", "username": "user"})
    if kind == DEVICE_CODE_GRANT_TYPE:
        service._store.device_codes_storage["device"]["client_id"] = "other-client"
    else:
        request.client_id = "other-client"
    with patch.object(service, "_mint_response") as mint:
        response = await service.exchange(request)
    assert response.status_code == 400
    assert b"client_id mismatch" in response.body
    mint.assert_not_called()


def _mint_kwargs(service: TokenGrantService, user_info: dict) -> dict:
    with patch(
        "auth_server.services.token_grant_service.mint_managed_agent_token_with_scope",
        return_value=MintedManagedAgentToken("token", "scope"),
    ) as mint:
        service._mint_response(
            client_id="mcp-client",
            user_info=user_info,
            user_id="user-1",
            requested_scopes="scope",
            issued_at=int(time.time()),
            refresh_token="refresh",
            include_identity_claims=False,
        )
    _, kwargs = mint.call_args
    return kwargs["extra_claims"]


def test_mint_response_uses_per_login_provider(service: TokenGrantService) -> None:
    claims = _mint_kwargs(service, {"username": "u", "groups": [], "provider": "google"})
    assert claims["auth_provider"] == "google"


def test_mint_response_falls_back_to_settings_provider(service: TokenGrantService) -> None:
    from auth_server.services.token_grant_service import settings

    claims = _mint_kwargs(service, {"username": "u", "groups": []})
    assert claims["auth_provider"] == settings.auth_provider


async def test_refresh_rejects_deleted_user_without_rotating() -> None:
    service, request = await _prepare_grant(
        REFRESH_TOKEN_GRANT_TYPE,
        {"user_id": "507f1f77bcf86cd799439011", "username": "alice", "groups": ["jarvis-registry-admin"]},
    )
    service._resolver = _stub_resolver(side_effect=UserNoLongerAuthorizedError("deleted"))

    response = await service.exchange(request)

    assert response.status_code == 400
    assert json.loads(response.body) == {"error": "invalid_grant", "error_description": "Please sign in again."}
    assert await service._store.get_refresh_token("refresh") is not None


async def test_refresh_returns_503_without_rotation_and_recovers_on_retry() -> None:
    service, request = await _prepare_grant(
        REFRESH_TOKEN_GRANT_TYPE,
        {"user_id": "507f1f77bcf86cd799439011", "username": "alice", "groups": ["jarvis-registry-user"]},
    )
    service._resolver = _stub_resolver(side_effect=AuthorizationLookupUnavailableError("graph 503"))

    first = await service.exchange(request)

    assert first.status_code == 503
    assert json.loads(first.body)["error"] == "temporarily_unavailable"
    assert await service._store.get_refresh_token("refresh") is not None

    service._resolver = _stub_resolver(scope_groups=["jarvis-registry-user"], scopes=["mcp-proxy-ops"])
    second = await service.exchange(request)

    assert not isinstance(second, JSONResponse)
    assert second.scope == "mcp-proxy-ops"
    assert await service._store.get_refresh_token("refresh") is None


async def test_refresh_demotion_drops_removed_scope_and_updates_groups_claim(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="auth_server.services.token_grant_service")
    service, request = await _prepare_grant(
        REFRESH_TOKEN_GRANT_TYPE,
        {
            "user_id": "507f1f77bcf86cd799439011",
            "username": "alice@example.com",
            "email": "alice@example.com",
            "provider": "entra",
            "groups": ["jarvis-registry-admin"],
        },
        client_id=REGISTRY_CLI_CLIENT_ID,
    )
    stored = await service._store.get_refresh_token("refresh")
    stored["scope"] = "mcp-proxy-ops skills-read"
    await service._store.save_refresh_token("refresh", stored)
    service._resolver = _stub_resolver(
        scope_groups=["jarvis-registry-read-only"],
        scopes=["skills-read"],
    )

    response = await service.exchange(request)

    assert not isinstance(response, JSONResponse)
    assert response.scope == "skills-read"
    claims = verify_managed_agent_token(service._token_config, response.access_token)
    assert claims["scope"] == "skills-read"
    assert claims["groups"] == ["jarvis-registry-read-only"]
    assert claims["preferred_username"] == "alice@example.com"
    next_stored = await service._store.get_refresh_token(response.refresh_token)
    assert next_stored["user_info"]["groups"] == ["jarvis-registry-read-only"]
    assert next_stored["user_info"]["username"] == "alice@example.com"
    assert "dropped_scopes=['mcp-proxy-ops']" in caplog.text


async def test_refresh_rejects_when_no_granted_scopes_remain() -> None:
    service, request = await _prepare_grant(
        REFRESH_TOKEN_GRANT_TYPE,
        {"user_id": "507f1f77bcf86cd799439011", "username": "alice", "groups": ["jarvis-registry-user"]},
    )
    service._resolver = _stub_resolver(scope_groups=[], scopes=[])

    response = await service.exchange(request)

    assert response.status_code == 400
    assert json.loads(response.body) == {
        "error": "invalid_grant",
        "error_description": "No permissions are currently assigned to this account. Please sign in again.",
    }
    assert await service._store.get_refresh_token("refresh") is not None


async def test_refresh_never_widens_scopes_after_promotion() -> None:
    service, request = await _prepare_grant(
        REFRESH_TOKEN_GRANT_TYPE,
        {"user_id": "507f1f77bcf86cd799439011", "username": "alice", "groups": ["jarvis-registry-user"]},
    )
    service._resolver = _stub_resolver(
        scope_groups=["jarvis-registry-admin"],
        scopes=["mcp-proxy-ops", "mcp-servers-read", "mcp-servers-write"],
    )

    response = await service.exchange(request)

    assert not isinstance(response, JSONResponse)
    assert response.scope == "mcp-proxy-ops"
    claims = verify_managed_agent_token(service._token_config, response.access_token)
    assert claims["groups"] == ["jarvis-registry-admin"]


@pytest.mark.parametrize("client_id", ["mcp-client-legacy", "a2a-client-legacy"])
async def test_device_code_grant_rejects_dcr_client_even_when_registered(client_id: str) -> None:
    service, request = await _prepare_grant(
        DEVICE_CODE_GRANT_TYPE,
        {"user_id": "user-123", "username": "user"},
        client_id=client_id,
    )

    response = await service.exchange(request)

    assert isinstance(response, JSONResponse)
    assert response.status_code == 400
    assert json.loads(response.body)["error"] == "unauthorized_client"
