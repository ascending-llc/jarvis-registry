import logging
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx2 import Response
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send
from tests.oauth_callback_support import full_length_callback

from registry.constants import MAX_RETURN_PATH_LENGTH
from registry.core.config import settings
from registry.core.cookies import SESSION_COOKIE_NAME
from registry.middleware.auth import UnifiedAuthMiddleware
from registry.utils.crypto_utils import generate_access_token
from registry_pkgs.core.jwt_tokens import mint_crud_session_token, mint_managed_agent_token, verify_managed_agent_token

USER_A = "507f1f77bcf86cd799439011"
USER_B = "507f1f77bcf86cd799439012"
CALLBACK_PATHS = ("/api/v1/mcp/github/oauth/callback", "/api/v1/skill-sync-sources/oauth/callback")


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(UnifiedAuthMiddleware)

    @app.get("/api/identity")
    @app.get("/proxy/identity")
    @app.get("/api/v1/mcp/{server_path}/oauth/callback")
    @app.get("/api/v1/skill-sync-sources/oauth/callback")
    async def identity_ep(request: Request) -> JSONResponse:
        return JSONResponse(request.state.user)

    @app.get("/proxy/mcpgw/mcp")
    async def proxy_ep():  # pragma: no cover - body trivial
        return JSONResponse({"ok": "proxy"})

    @app.get("/proxy/mcpgw/echo-user")
    async def echo_user_ep(request: Request):
        return JSONResponse({"jti": request.state.user.get("jti")})

    @app.get("/api/v1/skills")
    async def skills_ep():
        return JSONResponse({"ok": "skills"})

    @app.get("/api/v1/skills/{skill_id}/content")
    async def skill_content_ep(skill_id: str):
        return JSONResponse({"ok": "skill-content", "skill_id": skill_id})

    @app.get("/api/v1/skills/{skill_id}")
    async def skill_detail_ep(skill_id: str):
        return JSONResponse({"ok": "skill-detail", "skill_id": skill_id})

    @app.get("/api/v1/skills/{skill_id}/files/{file_path:path}")
    async def skill_file_ep(skill_id: str, file_path: str):
        return JSONResponse({"ok": "skill-file", "skill_id": skill_id, "file_path": file_path})

    @app.post("/api/v1/skills")
    async def create_skill_ep():
        return JSONResponse({"ok": "create-skill"})

    @app.get("/proxy/a2a/test-agent")
    async def a2a_ep():
        return JSONResponse({"ok": "a2a"})

    @app.get("/proxy/server/{user_id}/{server_path:path}")
    async def direct_connect_ep(user_id: str, server_path: str):
        return JSONResponse({"ok": "direct", "user_id": user_id, "server_path": server_path})

    @app.get("/proxy/a2a/{agent_path}/agent-card.json")
    async def managed_agent_card_ep(agent_path: str):
        return JSONResponse({"ok": "managed-card", "agent_path": agent_path})

    @app.get("/proxy/a2a/{agent_path}/.well-known/agent-card.json")
    async def managed_agent_card_alias_ep(agent_path: str):
        return JSONResponse({"ok": "managed-card-alias", "agent_path": agent_path})

    @app.api_route("/proxy/a2a/{agent_path}", methods=["GET", "POST"])
    async def direct_a2a_ep(agent_path: str):
        return JSONResponse({"ok": "a2a", "agent_path": agent_path})

    @app.get("/proxy/a2a/{agent_path}/{suffix:path}")
    async def direct_a2a_suffix_ep(agent_path: str, suffix: str):
        return JSONResponse({"ok": "a2a-suffix", "agent_path": agent_path, "suffix": suffix})

    @app.get("/api/v1/servers")
    async def crud_ep():
        return JSONResponse({"ok": "crud"})

    @app.get("/api/v1/mcp/downstream/oauth/authorize/{user_id}/{server_path:path}")
    async def ds_authorize_ep(user_id: str, server_path: str):
        return JSONResponse({"ok": "authorize"})

    @app.post("/api/v1/mcp/downstream/oauth/token/{user_id}/{server_path:path}")
    async def ds_token_ep(user_id: str, server_path: str):
        return JSONResponse({"ok": "token"})

    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(_build_app())


def _managed_agent_token(
    client_id: str = "mcp-client-abc",
    user_id: str | None = USER_A,
    server_path: str | None = None,
    token_scope: str = "mcp-proxy-ops",
    groups: list[str] | None = None,
    subject: str = USER_A,
    preferred_username: str | None = "alice",
    jti: str | None = None,
) -> str:
    extra: dict = {}
    if user_id is not None:
        extra["user_id"] = user_id
    if preferred_username is not None:
        extra["preferred_username"] = preferred_username
    if server_path is not None:
        extra["server_path"] = server_path
    if groups is not None:
        extra["groups"] = groups
    if jti is not None:
        extra["jti"] = jti
    return mint_managed_agent_token(
        settings.jwt_token_config,
        subject=subject,
        client_id=client_id,
        requested_scopes=token_scope,
        expires_in_seconds=3600,
        extra_claims=extra or None,
    )


def _crud_cookie_token() -> str:
    return generate_access_token(
        user_id=USER_A,
        username="alice",
        email="alice@example.com",
        groups=["g1"],
        scopes=["servers-read"],
        role="user",
        auth_method="oauth2",
        provider="entra",
    )


def _request_with_identity(client: TestClient, token_kind: str, subject: str, claims: dict[str, str]) -> Response:
    """Exercise the real signature verifier before the middleware reads identity claims."""
    if token_kind == "managed-agent":
        token = mint_managed_agent_token(
            settings.jwt_token_config,
            subject=subject,
            client_id="mcp-client-abc",
            requested_scopes="mcp-proxy-ops",
            expires_in_seconds=3600,
            extra_claims=claims,
        )
        return client.get("/proxy/identity", headers={"Authorization": f"Bearer {token}"})

    token = mint_crud_session_token(
        settings.jwt_token_config,
        subject=subject,
        token_type="access_token",
        expires_in_seconds=3600,
        extra_claims={"scope": "servers-read", **claims},
    )
    client.cookies.set(SESSION_COOKIE_NAME, token)
    return client.get("/api/identity")


@pytest.mark.parametrize("token_kind", ["managed-agent", "session"])
@pytest.mark.parametrize("subject", ["alice@corp.com", "alice"])
def test_signed_legacy_subject_is_rejected(client: TestClient, token_kind: str, subject: str) -> None:
    response = _request_with_identity(client, token_kind, subject, {"user_id": USER_A, "preferred_username": "alice"})

    assert response.status_code == 401


@pytest.mark.parametrize("token_kind", ["managed-agent", "session"])
@pytest.mark.parametrize("custom_user_id", [USER_A, USER_B, None])
def test_context_uses_subject_for_identity_and_preferred_username_for_display(
    client: TestClient, token_kind: str, custom_user_id: str | None
) -> None:
    claims = {"preferred_username": "alice"}
    if custom_user_id is not None:
        claims["user_id"] = custom_user_id

    response = _request_with_identity(client, token_kind, USER_A, claims)

    assert response.status_code == 200
    assert response.json()["user_id"] == USER_A
    assert response.json()["username"] == "alice"


def test_downstream_subject_without_preferred_username_remains_usable(client: TestClient) -> None:
    token = _managed_agent_token(preferred_username=None)

    response = client.get("/proxy/identity", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert response.json()["user_id"] == response.json()["username"] == USER_A


def test_proxy_accepts_managed_agent_bearer(client):
    resp = client.get("/proxy/mcpgw/mcp", headers={"Authorization": f"Bearer {_managed_agent_token()}"})
    assert resp.status_code == 200


def test_managed_agent_jwt_puts_jti_in_user_context(client):
    """The JWT (managed-agent) auth path must thread the token's jti into the user context so the
    gateway can key its client-info cache per token for shared client ids."""
    token = mint_managed_agent_token(
        settings.jwt_token_config,
        subject=USER_A,
        client_id="mcp-client-abc",
        requested_scopes="mcp-proxy-ops",
        expires_in_seconds=3600,
        extra_claims={"preferred_username": "alice", "jti": "jti-xyz"},
    )

    resp = client.get("/proxy/mcpgw/echo-user", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 200
    assert resp.json()["jti"] == "jti-xyz"


def test_proxy_rejects_crud_token_as_bearer(client):
    # CRUD-session token presented as a Bearer must not work on proxy routes.
    resp = client.get("/proxy/mcpgw/mcp", headers={"Authorization": f"Bearer {_crud_cookie_token()}"})
    assert resp.status_code == 401


def test_proxy_ignores_cookie(client):
    # A valid CRUD cookie must not authenticate a proxy route.
    client.cookies.set(SESSION_COOKIE_NAME, _crud_cookie_token())
    resp = client.get("/proxy/mcpgw/mcp")
    assert resp.status_code == 401


def test_proxy_rejects_registry_client_id_token(client):
    token = _managed_agent_token(client_id=settings.registry_app_name)
    resp = client.get("/proxy/mcpgw/mcp", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


def test_proxy_rejects_non_bearer_scheme(client):
    resp = client.get("/proxy/mcpgw/mcp", headers={"Authorization": f"Basic {_managed_agent_token()}"})
    assert resp.status_code == 401


def test_proxy_accepts_bearer_scheme_case_insensitively(client):
    resp = client.get("/proxy/mcpgw/mcp", headers={"Authorization": f"bearer {_managed_agent_token()}"})
    assert resp.status_code == 200


def test_crud_accepts_only_the_configured_session_cookie(client: TestClient) -> None:
    token = _crud_cookie_token()
    other_name = "jarvis_registry_session" if settings.session_cookie_secure else "__Host-jarvis_registry_session"

    client.cookies.set(other_name, token)
    assert client.get("/api/v1/servers").status_code == 401

    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, token)
    assert client.get("/api/v1/servers").status_code == 200


def test_crud_rejects_managed_agent_token_in_cookie(client):
    # Epic regression: leaked managed-agent token replayed as session cookie must fail.
    client.cookies.set(SESSION_COOKIE_NAME, _managed_agent_token())
    resp = client.get("/api/v1/servers")
    assert resp.status_code == 401


def test_crud_ignores_bearer_header(client):
    resp = client.get("/api/v1/servers", headers={"Authorization": f"Bearer {_managed_agent_token()}"})
    assert resp.status_code == 401


def test_crud_401_advertises_no_bearer_challenge(client):
    resp = client.get("/api/v1/servers")
    assert resp.status_code == 401
    assert "WWW-Authenticate" not in resp.headers


def test_proxy_401_advertises_bearer_challenge(client):
    resp = client.get("/proxy/mcpgw/mcp")
    assert resp.status_code == 401
    assert resp.headers.get("WWW-Authenticate", "").startswith("Bearer")


def test_skills_sync_401_advertises_skills_scope(client):
    resp = client.get("/api/v1/skills")

    assert resp.status_code == 401
    assert 'scope="skills-read"' in resp.headers["WWW-Authenticate"]


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/skills",
        f"/api/v1/skills/{USER_A}/content",
    ],
)
def test_skill_sync_reads_accept_managed_agent_bearer(client, path):
    token = _managed_agent_token(client_id="jarvis-registry-cli", user_id=USER_A, token_scope="skills-read")

    resp = client.get(path, headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 200


def test_skill_sync_read_accepts_session_cookie(client):
    client.cookies.set(SESSION_COOKIE_NAME, _crud_cookie_token())

    resp = client.get("/api/v1/skills")

    assert resp.status_code == 200


def test_skill_write_rejects_managed_agent_bearer(client):
    token = _managed_agent_token(client_id="jarvis-registry-cli", user_id=USER_A, token_scope="skills-read")

    resp = client.post("/api/v1/skills", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401
    assert "WWW-Authenticate" not in resp.headers


def _empty_scope_token_with_admin_groups() -> str:
    # The mint helpers can't write scope="" directly; requesting a scope outside the client's
    # ceiling produces it.
    token = _managed_agent_token(
        client_id="mcp-client-abc",
        user_id=USER_A,
        token_scope="servers-read",
        groups=["jarvis-registry-admin"],
    )
    assert verify_managed_agent_token(settings.jwt_token_config, token)["scope"] == ""
    return token


@pytest.mark.parametrize(
    "path",
    [
        f"/proxy/server/{USER_A}/github",
        "/api/v1/skills",
    ],
)
def test_empty_scope_managed_agent_token_is_rejected_despite_groups(client, caplog, path):
    token = _empty_scope_token_with_admin_groups()

    with caplog.at_level(logging.WARNING, logger="registry.middleware.auth"):
        resp = client.get(path, headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401
    assert resp.headers.get("WWW-Authenticate", "").startswith("Bearer")
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("empty scope" in message and "client_id=mcp-client-abc" in message for message in warnings)
    assert not any("alice" in message for message in warnings)


def test_a2a_proxy_401_advertises_a2a_scope(client):
    resp = client.get("/proxy/a2a/test-agent")

    assert resp.status_code == 401
    assert 'scope="a2a-proxy-ops"' in resp.headers["WWW-Authenticate"]


def test_direct_connect_accepts_matching_user_id(client):
    token = _managed_agent_token(user_id=USER_A, server_path="github")
    resp = client.get(f"/proxy/server/{USER_A}/github", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200


def test_direct_connect_rejects_user_id_mismatch(client):
    # User A's managed-agent token on user B's direct-connect URL must be rejected.
    token = _managed_agent_token(user_id=USER_A, server_path="github")
    resp = client.get(f"/proxy/server/{USER_B}/github", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


def test_direct_connect_accepts_token_without_custom_user_id(client):
    # The stable subject satisfies the binding without the compatibility user_id claim.
    token = _managed_agent_token(user_id=None, server_path="github")
    resp = client.get(f"/proxy/server/{USER_A}/github", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200


@pytest.mark.parametrize(("url_user_id", "expected_status"), [(USER_A, 200), (USER_B, 401)])
def test_direct_connect_uses_subject_despite_different_custom_user_id(
    client: TestClient, url_user_id: str, expected_status: int
) -> None:
    token = _managed_agent_token(subject=USER_A, user_id=USER_B, server_path="github")

    response = client.get(f"/proxy/server/{url_user_id}/github", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == expected_status


def test_direct_connect_rejects_server_path_mismatch(client):
    token = _managed_agent_token(user_id=USER_A, server_path="github")
    resp = client.get(f"/proxy/server/{USER_A}/slack", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


def test_direct_connect_accepts_root_as_token_without_server_path(client):
    # Root-AS tokens (issued for requiresOAuth=False servers) carry no server_path claim.
    # The middleware should accept them on any direct-connect URL provided the user_id matches.
    token = _managed_agent_token(user_id=USER_A)
    resp = client.get(f"/proxy/server/{USER_A}/github", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200


def test_direct_connect_token_rejected_on_gateway(client, caplog):
    token = _managed_agent_token(user_id=USER_A, server_path="github", jti="tok-jti-123")
    with caplog.at_level(logging.WARNING, logger="registry.middleware.auth"):
        resp = client.get("/proxy/mcpgw/mcp", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401
    warnings = [r.message for r in caplog.records if "Rejecting direct-connect token" in r.message]
    assert len(warnings) == 1
    assert "mcp-client-abc" in warnings[0]
    assert "jti=tok-jti-123" in warnings[0]
    assert USER_A not in warnings[0]
    assert token not in warnings[0]


def test_direct_connect_token_rejected_on_a2a_proxy(client, caplog):
    token = _managed_agent_token(
        client_id="a2a-client-abc", user_id=USER_A, server_path="github", token_scope="a2a-proxy-ops"
    )
    assert verify_managed_agent_token(settings.jwt_token_config, token)["scope"] == "a2a-proxy-ops"
    with caplog.at_level(logging.WARNING, logger="registry.middleware.auth"):
        resp = client.get("/proxy/a2a/test-agent", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401
    assert any("Rejecting direct-connect token" in r.message for r in caplog.records)


def test_direct_connect_token_rejected_on_dual_auth_skill_read(client, caplog):
    token = _managed_agent_token(
        client_id="jarvis-registry-cli", user_id=USER_A, server_path="github", token_scope="skills-read"
    )
    assert verify_managed_agent_token(settings.jwt_token_config, token)["scope"] == "skills-read"
    with caplog.at_level(logging.WARNING, logger="registry.middleware.auth"):
        resp = client.get("/api/v1/skills", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401
    assert any("Rejecting direct-connect token" in r.message for r in caplog.records)


def test_root_as_token_without_server_path_accepted_on_gateway(client):
    token = _managed_agent_token(user_id=USER_A)
    resp = client.get("/proxy/mcpgw/mcp", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200


def test_downstream_token_endpoint_is_public(client):
    # The PKCE-protected /token exchange carries no registry credential, so it must be public.
    resp = client.post(f"/api/v1/mcp/downstream/oauth/token/{USER_A}/github")
    assert resp.status_code == 200


def test_removed_downstream_device_paths_require_auth(client):
    assert client.post(f"/api/v1/mcp/downstream/oauth/device/{USER_A}/github").status_code == 401
    assert client.get("/api/v1/mcp/consent/device/resolve").status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/proxy/a2a/weather/agent-card.json",
        "/proxy/a2a/weather/.well-known/agent-card.json",
    ],
)
def test_managed_agent_card_paths_are_public(client: TestClient, path: str) -> None:
    resp = client.get(path)
    assert resp.status_code == 200


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/proxy/a2a/weather"),
        ("GET", "/proxy/a2a/weather/tasks/1"),
        ("GET", "/proxy/a2a/weather/not-agent-card.json"),
    ],
)
def test_other_a2a_paths_still_require_bearer(
    client: TestClient,
    method: str,
    path: str,
) -> None:
    resp = client.request(method, path)
    assert resp.status_code == 401


def test_downstream_authorize_get_without_session_redirects_to_login(client):
    authorize_path = f"/api/v1/mcp/downstream/oauth/authorize/{USER_A}/github"
    resp = client.get(
        authorize_path,
        params={"client_id": "claude", "redirect_uri": "http://localhost:33418/cb", "state": "state-1"},
        follow_redirects=False,
    )

    assert resp.status_code == 302
    location = urlsplit(resp.headers["location"])
    assert location.path.endswith("/login")
    assert parse_qs(location.query)["next"] == [
        f"{authorize_path}?client_id=claude&redirect_uri=http%3A%2F%2Flocalhost%3A33418%2Fcb&state=state-1"
    ]


def test_downstream_authorize_non_get_without_session_still_returns_401(client):
    resp = client.post(f"/api/v1/mcp/downstream/oauth/authorize/{USER_A}/github")

    assert resp.status_code == 401


def test_downstream_authorize_oversized_return_url_is_rejected(client):
    resp = client.get(
        f"/api/v1/mcp/downstream/oauth/authorize/{USER_A}/github",
        params={"state": "x" * MAX_RETURN_PATH_LENGTH},
        follow_redirects=False,
    )

    assert resp.status_code == 414
    assert resp.json() == {"detail": "OAuth authorize return URL is too long"}
    assert "location" not in resp.headers


def test_downstream_authorize_get_with_session_reaches_route(client):
    client.cookies.set(SESSION_COOKIE_NAME, _crud_cookie_token())
    resp = client.get(f"/api/v1/mcp/downstream/oauth/authorize/{USER_A}/github")

    assert resp.status_code == 200


@pytest.mark.parametrize("path", CALLBACK_PATHS)
@pytest.mark.parametrize("credential", ["none", "expired", "bearer"])
def test_callback_requires_session_and_preserves_query(path: str, credential: str) -> None:
    with TestClient(_build_app(), root_path="/gateway") as client:
        if credential == "expired":
            token = mint_crud_session_token(
                settings.jwt_token_config, subject=USER_A, token_type="access_token", expires_in_seconds=-300
            )
            client.cookies.set(SESSION_COOKIE_NAME, token)
        elif credential == "bearer":
            client.headers["Authorization"] = f"Bearer {_managed_agent_token()}"

        target = f"{path}?code=abc%2B123%3D&state=keep%26this%25"
        response = client.get(f"/gateway{target}", follow_redirects=False)

    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert location._replace(query="").geturl() == f"{settings.registry_client_url}/login"
    assert parse_qs(location.query) == {"next": [target]}


@pytest.mark.parametrize("root_path", ["", "/gateway"])
def test_callback_preserves_encoded_server_path_and_raw_query(root_path: str) -> None:
    target = "/api/v1/mcp/a%23b%3fc%25%26d/oauth/callback?code=x%2By&state=one%26two&extra=&extra=%23"
    with TestClient(_build_app(), root_path=root_path) as client:
        response = client.get(f"{root_path}{target}", follow_redirects=False)

    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert location._replace(query="").geturl() == f"{settings.registry_client_url}/login"
    assert parse_qs(location.query) == {"next": [target]}


@pytest.mark.parametrize("raw_path", [None, b"//other.example/callback"])
def test_callback_rebuilds_missing_or_inconsistent_raw_path(raw_path: bytes | None) -> None:
    path = "/api/v1/mcp/a#b?c%/oauth/callback"
    request = Request({"type": "http", "path": path, "raw_path": raw_path, "query_string": b"state=a%2Bb"})
    response = UnifiedAuthMiddleware(FastAPI())._build_soft_auth_response(request, path)

    assert parse_qs(urlsplit(response.headers["location"]).query) == {
        "next": ["/api/v1/mcp/a%23b%3Fc%25/oauth/callback?state=a%2Bb"]
    }


@pytest.mark.parametrize("path", CALLBACK_PATHS)
def test_callback_with_session_skips_login_even_with_long_query(client: TestClient, path: str) -> None:
    client.cookies.set(SESSION_COOKIE_NAME, _crud_cookie_token())
    response = client.get(path, params={"state": "x" * MAX_RETURN_PATH_LENGTH}, follow_redirects=False)

    assert response.status_code == 200
    assert response.json()["user_id"] == USER_A


@pytest.mark.parametrize(
    ("path", "error_page"),
    [
        ("/api/v1/mcp/a&b/oauth/callback", "/oauth-callback?type=error&serverPath=a%26b&error=login_required"),
        ("/api/v1/mcp/a%23b/oauth/callback", "/oauth-callback?type=error&serverPath=a%23b&error=login_required"),
        ("/api/v1/skill-sync-sources/oauth/callback", "/skill-sync-sources?error=login_required"),
    ],
)
def test_callback_return_path_length_boundary(client: TestClient, path: str, error_page: str) -> None:
    target = full_length_callback(path)
    allowed = client.get(target, follow_redirects=False)
    assert allowed.status_code == 302
    assert parse_qs(urlsplit(allowed.headers["location"]).query) == {"next": [target]}

    oversized = client.get(target + "x", follow_redirects=False)
    assert oversized.status_code == 302
    assert oversized.headers["location"] == f"{settings.registry_client_url}{error_page}"


def test_skill_sync_oauth_initiate_is_not_public():
    mw = UnifiedAuthMiddleware(FastAPI())
    initiate_path = f"/api/{settings.api_version}/skill-sync-sources/abc123/oauth/initiate"
    assert mw._match_path(initiate_path, mw.public_paths_compiled) is False


def test_all_proxy_router_paths_classify_as_proxy():
    from registry.api.proxy_routes import router as proxy_router

    mw = UnifiedAuthMiddleware(FastAPI())
    proxy_paths = [r.path for r in proxy_router.routes if getattr(r, "path", None) is not None]
    assert proxy_paths, "expected proxy_router to expose routes"
    for path in proxy_paths:
        assert mw._is_proxy_route(f"/proxy{path}") is True


@pytest.mark.parametrize(
    "path",
    ["/api/v1/servers", "/api/v1/agents", "/api/auth/me", "/api/v1/tokens/generate", "/api/v1/search"],
)
def test_crud_paths_classify_as_non_proxy(path):
    mw = UnifiedAuthMiddleware(FastAPI())
    assert mw._is_proxy_route(path) is False


def test_lifespan_scope_passes_through_without_error():
    with TestClient(_build_app()):
        pass


@pytest.mark.parametrize(
    "path",
    [
        f"/api/v1/skills/{USER_A}",
        f"/api/v1/skills/{USER_A}/files/scripts/parse.sh",
    ],
)
def test_skill_non_sync_reads_reject_bearer(client, path):
    token = _managed_agent_token(client_id="jarvis-registry-cli", user_id=USER_A, token_scope="skills-read")

    resp = client.get(path, headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401
    assert "WWW-Authenticate" not in resp.headers


@pytest.mark.parametrize(
    "path",
    [
        f"/api/v1/skills/{USER_A}",
        f"/api/v1/skills/{USER_A}/files/scripts/parse.sh",
    ],
)
def test_skill_non_sync_reads_accept_session_cookie(client, path):
    client.cookies.set(SESSION_COOKIE_NAME, _crud_cookie_token())

    resp = client.get(path)

    assert resp.status_code == 200


async def test_non_http_scope_forwarded_to_app_unchanged():
    calls: list[Scope] = []

    async def stub_app(scope: Scope, receive: Receive, send: Send) -> None:
        del receive, send
        calls.append(scope)

    middleware = UnifiedAuthMiddleware(stub_app)
    scope: Scope = {"type": "websocket", "path": "/ws"}

    await middleware(scope, AsyncMock(), AsyncMock())

    assert calls == [scope]
