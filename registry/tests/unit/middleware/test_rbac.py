"""
Unit tests for RBAC middleware (registry/src/registry/middleware/rbac.py).

Tests cover:
- Path normalization (_normalize_path)
- Rule specificity sorting
- Rule matching logic
- Permission checking (first match wins)
- Integration scenarios with FastAPI
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Receive, Scope, Send

from registry.middleware.rbac import (
    ScopePermissionMiddleware,
    _normalize_endpoint_pattern,
    _normalize_path,
    _parse_methods,
)

# Store the original _has_permission method at module level
_original_has_permission = ScopePermissionMiddleware._has_permission


def _action_config(config: dict[str, Any]) -> dict[str, Any]:
    """Wrap synthetic scope action lists in the production scopes.yml shape."""
    return {
        name: value if name == "group_mappings" else {"description": "", "actions": value}
        for name, value in config.items()
    }


@pytest.fixture(autouse=True)
def restore_rbac_for_rbac_tests(monkeypatch):
    """Restore original RBAC behavior for these specific tests."""
    # Restore the original _has_permission method
    monkeypatch.setattr(ScopePermissionMiddleware, "_has_permission", _original_has_permission)
    yield


def test_lifespan_scope_passes_through_without_error():
    app = FastAPI()
    app.add_middleware(ScopePermissionMiddleware)

    with TestClient(app):
        pass


async def test_non_http_scope_forwarded_to_app_unchanged():
    calls: list[Scope] = []

    async def stub_app(scope: Scope, receive: Receive, send: Send) -> None:
        del receive, send
        calls.append(scope)

    middleware = ScopePermissionMiddleware(stub_app)
    scope: Scope = {"type": "websocket", "path": "/ws"}

    await middleware(scope, AsyncMock(), AsyncMock())

    assert calls == [scope]


@pytest.mark.unit
class TestPathNormalization:
    """Test path normalization logic."""

    def test_strips_api_v1_prefix(self, monkeypatch):
        """Strips /api/v1 prefix from paths."""
        from registry.core import config as config_module

        monkeypatch.setattr(config_module.settings, "api_version", "v1")
        assert _normalize_path("/api/v1/servers") == "/servers"

    def test_strips_api_prefix(self, monkeypatch):
        """Strips /api prefix from paths."""
        from registry.core import config as config_module

        monkeypatch.setattr(config_module.settings, "api_version", "v1")
        assert _normalize_path("/api/servers") == "/servers"

    def test_returns_original_without_prefix(self, monkeypatch):
        """Returns original path when no prefix to strip."""
        from registry.core import config as config_module

        monkeypatch.setattr(config_module.settings, "api_version", "v1")
        assert _normalize_path("/servers") == "/servers"

    def test_strips_api_v2_prefix(self, monkeypatch):
        """Strips /api/v2 prefix when api_version is v2."""
        from registry.core import config as config_module

        monkeypatch.setattr(config_module.settings, "api_version", "v2")
        assert _normalize_path("/api/v2/agents") == "/agents"

    def test_nested_path_with_api_v1(self, monkeypatch):
        """Handles nested paths with /api/v1 prefix."""
        from registry.core import config as config_module

        monkeypatch.setattr(config_module.settings, "api_version", "v1")
        assert _normalize_path("/api/v1/auth/me") == "/auth/me"

    def test_path_with_id_parameter(self, monkeypatch):
        """Handles paths with ID parameters."""
        from registry.core import config as config_module

        monkeypatch.setattr(config_module.settings, "api_version", "v1")
        assert _normalize_path("/api/v1/servers/abc123") == "/servers/abc123"


@pytest.mark.unit
class TestEndpointPatternNormalization:
    """Test endpoint pattern normalization for compilation."""

    def test_converts_path_wildcard(self):
        """Converts {path} to {path:path} for slash support."""
        assert _normalize_endpoint_pattern("/agents/{path}") == "/agents/{path:path}"

    def test_strips_whitespace(self):
        """Strips leading/trailing whitespace."""
        assert _normalize_endpoint_pattern("  /servers  ") == "/servers"

    def test_handles_mixed_params(self):
        """Handles endpoints with both regular and path params."""
        result = _normalize_endpoint_pattern("/servers/{server_id}/agents/{path}")
        assert result == "/servers/{server_id}/agents/{path:path}"


@pytest.mark.unit
class TestMethodParsing:
    """Test HTTP method parsing from scopes.yml."""

    def test_wildcard_returns_none(self):
        """Wildcard * returns None (matches all methods)."""
        assert _parse_methods("*") is None

    def test_single_method(self):
        """Parses single method to set."""
        assert _parse_methods("GET") == {"GET"}

    def test_comma_separated_methods(self):
        """Parses comma-separated methods to set."""
        assert _parse_methods("GET,POST,PUT") == {"GET", "POST", "PUT"}

    def test_comma_separated_methods_with_options(self):
        """Parses comma-separated methods with OPTIONS."""
        assert _parse_methods("GET,POST,PUT,DELETE,PATCH,OPTIONS") == {
            "GET",
            "POST",
            "PUT",
            "DELETE",
            "PATCH",
            "OPTIONS",
        }

    def test_case_normalization(self):
        """Normalizes methods to uppercase."""
        assert _parse_methods("get,post") == {"GET", "POST"}

    def test_strips_whitespace(self):
        """Strips whitespace around methods."""
        assert _parse_methods(" GET , POST ") == {"GET", "POST"}

    def test_empty_string(self):
        """Returns empty set for empty string."""
        assert _parse_methods("") == set()


@pytest.mark.unit
class TestRuleSpecificity:
    """Test rule specificity sorting logic."""

    def test_static_path_before_parameterized(self, monkeypatch):
        """Static paths rank higher than parameterized paths."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "test-scope": [
                    {"endpoint": "/servers/{server_id}", "method": "GET"},
                    {"endpoint": "/servers/stats", "method": "GET"},
                ]
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        # After sorting, /servers/stats should come before /servers/{server_id}
        assert middleware._rules[0]["endpoint"] == "/servers/stats"
        assert middleware._rules[1]["endpoint"] == "/servers/{server_id}"

    def test_fewer_params_before_more_params(self, monkeypatch):
        """Endpoints with fewer params rank higher."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "test-scope": [
                    {"endpoint": "/a/{x}/{y}/{z}", "method": "GET"},
                    {"endpoint": "/a/{x}", "method": "GET"},
                    {"endpoint": "/a/{x}/{y}", "method": "GET"},
                ]
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        # Should sort by param count: 1 param, 2 params, 3 params
        param_counts = [rule["endpoint"].count("{") for rule in middleware._rules]
        assert param_counts == [1, 2, 3]

    def test_longer_path_before_shorter(self, monkeypatch):
        """For same param count, longer paths (more segments) rank higher."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "test-scope": [
                    {"endpoint": "/a", "method": "GET"},
                    {"endpoint": "/a/b/c", "method": "GET"},
                    {"endpoint": "/a/b", "method": "GET"},
                ]
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        # Should sort by segment count descending: /a/b/c, /a/b, /a
        endpoints = [rule["endpoint"] for rule in middleware._rules]
        assert endpoints == ["/a/b/c", "/a/b", "/a"]


@pytest.mark.unit
class TestPermissionChecking:
    """Test permission checking logic (first match wins)."""

    def test_first_match_wins_allows_access(self, monkeypatch):
        """When first matching rule grants access, allows request."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "system-ops": [{"endpoint": "/servers/stats", "method": "GET"}],
                "servers-read": [{"endpoint": "/servers/{server_id}", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        # User has system-ops scope
        result = middleware._has_permission(["system-ops"], "/servers/stats", "GET")
        assert result is True

    def test_first_match_wins_denies_access(self, monkeypatch):
        """When first matching rule denies access, denies request."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "system-ops": [{"endpoint": "/servers/stats", "method": "GET"}],
                "servers-read": [{"endpoint": "/servers/{server_id}", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        # User only has servers-read scope, not system-ops
        result = middleware._has_permission(["servers-read"], "/servers/stats", "GET")
        assert result is False

    def test_stops_at_first_match_does_not_check_later_rules(self, monkeypatch):
        """Does not check subsequent rules after first match."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "system-ops": [{"endpoint": "/servers/stats", "method": "GET"}],
                "servers-read": [{"endpoint": "/servers/{server_id}", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        # /servers/stats matches system-ops first (more specific)
        # Even though user has servers-read which could match via {server_id}
        # it should stop at first match and deny
        result = middleware._has_permission(["servers-read"], "/servers/stats", "GET")
        assert result is False

    def test_parameterized_path_matches_when_no_static_match(self, monkeypatch):
        """Parameterized paths match when no static path matches first."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "system-ops": [{"endpoint": "/servers/stats", "method": "GET"}],
                "servers-read": [{"endpoint": "/servers/{server_id}", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        # /servers/abc123 should match servers-read {server_id} rule
        result = middleware._has_permission(["servers-read"], "/servers/abc123", "GET")
        assert result is True

    def test_no_rules_match_denies_access(self, monkeypatch):
        """Denies access when no rules match the request."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "servers-read": [{"endpoint": "/servers", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        # /agents path doesn't match any rules
        result = middleware._has_permission(["servers-read"], "/agents", "GET")
        assert result is False

    def test_method_mismatch_denies_access(self, monkeypatch):
        """Denies access when method doesn't match."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "servers-read": [{"endpoint": "/servers", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        # POST doesn't match GET rule
        result = middleware._has_permission(["servers-read"], "/servers", "POST")
        assert result is False

    def test_wildcard_method_matches_any(self, monkeypatch):
        """Wildcard method matches any HTTP verb."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "servers-write": [{"endpoint": "/servers", "method": "*"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        assert middleware._has_permission(["servers-write"], "/servers", "GET") is True
        assert middleware._has_permission(["servers-write"], "/servers", "POST") is True
        assert middleware._has_permission(["servers-write"], "/servers", "DELETE") is True

    def test_comma_methods_match_any_in_list(self, monkeypatch):
        """Comma-separated methods allow any listed method."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "mcp-proxy-ops": [
                    {"endpoint": "/proxy/{full_path:path}", "method": "GET,POST,PUT,DELETE,PATCH,OPTIONS"}
                ],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        middleware = ScopePermissionMiddleware(app=MagicMock())
        assert middleware._has_permission(["mcp-proxy-ops"], "/proxy/knowledgebase", "GET") is True
        assert middleware._has_permission(["mcp-proxy-ops"], "/proxy/knowledgebase", "POST") is True
        assert middleware._has_permission(["mcp-proxy-ops"], "/proxy/knowledgebase", "PATCH") is True
        assert middleware._has_permission(["mcp-proxy-ops"], "/proxy/knowledgebase", "OPTIONS") is True


@pytest.mark.unit
class TestIntegrationScenarios:
    """Test RBAC middleware with FastAPI integration."""

    def _build_app(self):
        """Build test FastAPI app."""
        app = FastAPI()

        @app.get("/servers/stats")
        def stats():
            return {"stats": "data"}

        @app.get("/servers/{server_id}")
        def get_server(server_id: str):
            return {"id": server_id}

        @app.get("/servers")
        def list_servers():
            return {"servers": []}

        @app.get("/agents")
        def list_agents():
            return {"agents": []}

        @app.post("/agents")
        def create_agent():
            return {"ok": True}

        @app.get("/auth/me")
        def auth_me():
            return {"user": "test"}

        return app

    def _auth_middleware_factory(self, user_context: dict[str, Any]):
        """Mock auth middleware that sets user context."""

        class _AuthMiddleware:
            def __init__(self, app):
                self.app = app

            async def __call__(self, scope, receive, send):
                if scope["type"] == "http":
                    scope.setdefault("state", {})
                    scope["state"]["user"] = user_context
                    scope["state"]["is_authenticated"] = True
                await self.app(scope, receive, send)

        return _AuthMiddleware

    @pytest.mark.parametrize("role, expected", [("user", 403), ("power-user", 403), ("admin", 200)])
    def test_federation_management_uses_admin_scope(self, role, expected):
        app = FastAPI()

        @app.api_route("/api/v1/{path:path}", methods=["POST", "PUT", "DELETE", "GET"])
        def reached_handler(path: str):
            return {"path": path}

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"groups": [f"jarvis-registry-{role}"]}))
        with TestClient(app) as client:
            assert client.get("/api/v1/federations").status_code == 200
            for method, path in (
                ("POST", "/federations"),
                ("PUT", "/federations/id"),
                ("DELETE", "/federations/id"),
                ("POST", "/federations/id/sync"),
                ("PUT", "/permissions/federation/id"),
            ):
                assert client.request(method, f"/api/v1{path}").status_code == expected, (role, method, path)

    def test_static_path_matches_before_parameterized(self, monkeypatch):
        """/servers/stats should match system-ops not servers-read."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "system-ops": [{"endpoint": "/servers/stats", "method": "GET"}],
                "servers-read": [{"endpoint": "/servers/{server_id}", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()
        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["system-ops"]}))

        client = TestClient(app)
        # User with system-ops can access /servers/stats
        resp = client.get("/servers/stats")
        assert resp.status_code == 200

    def test_user_without_system_ops_cannot_access_stats(self, monkeypatch):
        """User with only servers-read cannot access /servers/stats."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "system-ops": [{"endpoint": "/servers/stats", "method": "GET"}],
                "servers-read": [{"endpoint": "/servers/{server_id}", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()
        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["servers-read"]}))

        client = TestClient(app)
        # User with servers-read cannot access /servers/stats
        resp = client.get("/servers/stats")
        assert resp.status_code == 403

    def test_parameterized_path_works_with_servers_read(self, monkeypatch):
        """User with servers-read can access /servers/{server_id}."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "system-ops": [{"endpoint": "/servers/stats", "method": "GET"}],
                "servers-read": [{"endpoint": "/servers/{server_id}", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()
        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["servers-read"]}))

        client = TestClient(app)
        # User with servers-read can access /servers/abc123
        resp = client.get("/servers/abc123")
        assert resp.status_code == 200

    def test_unauthenticated_request_passes_through(self, monkeypatch):
        """Unauthenticated requests (public routes) pass through."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "servers-read": [{"endpoint": "/servers", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        # Don't add auth middleware - request won't be authenticated
        app = self._build_app()
        app.add_middleware(ScopePermissionMiddleware)

        client = TestClient(app)
        # Without auth middleware, requests pass through (auth middleware handles public paths)
        resp = client.get("/servers")
        assert resp.status_code == 200

    def test_user_without_scopes_gets_403(self, monkeypatch):
        """Authenticated user with no scopes gets 403."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "servers-read": [{"endpoint": "/servers", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()
        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": []}))

        client = TestClient(app)
        # User with no scopes gets 403
        resp = client.get("/servers")
        assert resp.status_code == 403

    def test_managed_agent_context_with_empty_scopes_ignores_groups(self, monkeypatch):
        """A jwt_auth context with empty scopes gets 403 even when its groups map to the needed scope."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "servers-read": [{"endpoint": "/servers", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()
        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(
            self._auth_middleware_factory(
                {"scopes": [], "groups": ["jarvis-registry-admin"], "auth_source": "jwt_auth"}
            )
        )

        client = TestClient(app)
        resp = client.get("/servers")
        assert resp.status_code == 403

    def test_multiple_scopes_any_match_grants_access(self, monkeypatch):
        """User with multiple scopes - any matching scope grants access."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "servers-read": [{"endpoint": "/servers", "method": "GET"}],
                "agents-read": [{"endpoint": "/agents", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()
        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["servers-read", "agents-read"]}))

        client = TestClient(app)
        # User can access both endpoints
        assert client.get("/servers").status_code == 200
        assert client.get("/agents").status_code == 200

    def test_wildcard_endpoint_matches_all_paths(self, monkeypatch):
        """Endpoint wildcard '*' matches any path."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "servers-read": [{"endpoint": "*", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()
        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["servers-read"]}))

        client = TestClient(app)
        # Endpoint wildcard should match any path
        assert client.get("/servers").status_code == 200
        assert client.get("/servers/abc123").status_code == 200
        assert client.get("/auth/me").status_code == 200

    def test_path_wildcard_matches_nested_paths(self, monkeypatch):
        """Path parameter {path} matches nested paths with slashes."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "agents-read": [{"endpoint": "/agents/{path}", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()

        # Add route that accepts nested paths
        @app.get("/agents/{path:path}")
        def get_agent_nested(path: str):
            return {"path": path}

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["agents-read"]}))

        client = TestClient(app)
        # {path} should match nested paths with slashes
        resp = client.get("/agents/foo/bar/baz")
        assert resp.status_code == 200
        assert resp.json()["path"] == "foo/bar/baz"

    def test_share_server_permissions(self, monkeypatch):
        """servers-share scope allows sharing MCP server ACLs."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "servers-share": [{"endpoint": "/permissions/mcpServer/{resource_id}", "method": "PUT"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()

        # Add permissions endpoint
        @app.put("/permissions/mcpServer/{resource_id}")
        def share_server(resource_id: str):
            return {"shared": resource_id}

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["servers-share"]}))

        client = TestClient(app)
        # servers-share should allow PUT on mcpServer ACL endpoint
        resp = client.put("/permissions/mcpServer/abc123")
        assert resp.status_code == 200

    def test_share_agent_permissions(self, monkeypatch):
        """agents-share scope allows sharing agent ACLs."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "agents-share": [{"endpoint": "/permissions/agent/{resource_id}", "method": "PUT"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()

        # Add permissions endpoint
        @app.put("/permissions/agent/{resource_id}")
        def share_agent(resource_id: str):
            return {"shared": resource_id}

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["agents-share"]}))

        client = TestClient(app)
        # agents-share should allow PUT on agent ACL endpoint
        resp = client.put("/permissions/agent/xyz789")
        assert resp.status_code == 200

    def test_share_federation_permissions(self, monkeypatch):
        """federations-share scope allows sharing federation ACLs only."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "federations-share": [{"endpoint": "/permissions/federation/{resource_id}", "method": "PUT"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()

        @app.put("/permissions/federation/{resource_id}")
        def share_federation(resource_id: str):
            return {"shared": resource_id}

        @app.put("/permissions/mcpServer/{resource_id}")
        def share_server(resource_id: str):
            return {"shared": resource_id}

        @app.put("/permissions/agent/{resource_id}")
        def share_agent(resource_id: str):
            return {"shared": resource_id}

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["federations-share"]}))

        client = TestClient(app)

        assert client.put("/permissions/federation/fed123").status_code == 200
        assert client.put("/permissions/mcpServer/server123").status_code == 403
        assert client.put("/permissions/agent/agent123").status_code == 403

    def test_group_to_scope_mapping(self, monkeypatch):
        """Maps groups to scopes when explicit scopes missing."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "group_mappings": {"jarvis-registry-user": ["servers-read"]},
                "servers-read": [{"endpoint": "/servers", "method": "GET"}],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        # Mock the group mapping function
        from registry.auth import dependencies as deps_module

        def mock_map_groups(groups):
            mappings = mock_settings.scopes_config.get("group_mappings", {})
            scopes = []
            for group in groups:
                scopes.extend(mappings.get(group, []))
            return scopes

        monkeypatch.setattr(deps_module, "map_groups_to_scopes", mock_map_groups)

        app = self._build_app()
        app.add_middleware(ScopePermissionMiddleware)
        # User has no explicit scopes, only groups
        app.add_middleware(self._auth_middleware_factory({"scopes": [], "groups": ["jarvis-registry-user"]}))

        client = TestClient(app)
        # Group should be mapped to servers-read scope
        resp = client.get("/servers")
        assert resp.status_code == 200

    def test_workflows_read_allows_get_workflows(self, monkeypatch):
        """workflows-read scope allows listing and reading workflows."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "workflows-read": [
                    {"endpoint": "/workflows", "method": "GET"},
                    {"endpoint": "/workflows/{workflow_id}", "method": "GET"},
                    {"endpoint": "/workflows/{workflow_id}/runs", "method": "GET"},
                    {"endpoint": "/workflows/{workflow_id}/runs/{run_id}", "method": "GET"},
                    {"endpoint": "/workflows/{workflow_id}/runs/{run_id}/status", "method": "GET"},
                    {"endpoint": "/workflows/{workflow_id}/versions", "method": "GET"},
                ],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()

        @app.get("/workflows")
        def list_workflows():
            return {"workflows": []}

        @app.get("/workflows/{workflow_id}")
        def get_workflow(workflow_id: str):
            return {"id": workflow_id}

        @app.get("/workflows/{workflow_id}/runs/{run_id}/status")
        def get_run_status(workflow_id: str, run_id: str):
            return {"run_id": run_id}

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["workflows-read"]}))

        client = TestClient(app)
        assert client.get("/workflows").status_code == 200
        assert client.get("/workflows/abc").status_code == 200
        assert client.get("/workflows/abc/runs/123/status").status_code == 200

    def test_workflows_read_denies_write_operations(self, monkeypatch):
        """workflows-read scope does not allow creating, updating, or deleting workflows."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "workflows-read": [
                    {"endpoint": "/workflows", "method": "GET"},
                    {"endpoint": "/workflows/{workflow_id}", "method": "GET"},
                ],
                "workflows-write": [
                    {"endpoint": "/workflows", "method": "POST"},
                    {"endpoint": "/workflows/{workflow_id}", "method": "PUT,DELETE"},
                ],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()

        @app.get("/workflows")
        def list_workflows():
            return {"workflows": []}

        @app.post("/workflows")
        def create_workflow():
            return {"ok": True}

        @app.put("/workflows/{workflow_id}")
        def update_workflow(workflow_id: str):
            return {"id": workflow_id}

        @app.delete("/workflows/{workflow_id}")
        def delete_workflow(workflow_id: str):
            return {"deleted": workflow_id}

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["workflows-read"]}))

        client = TestClient(app)
        assert client.get("/workflows").status_code == 200
        assert client.post("/workflows").status_code == 403
        assert client.put("/workflows/abc").status_code == 403
        delete_response = client.delete("/workflows/abc")
        assert delete_response.status_code == 403

    def test_workflows_control_allows_run_directives(self, monkeypatch):
        """workflows-control scope allows triggering and controlling workflow runs."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "workflows-read": [
                    {"endpoint": "/workflows/{workflow_id}", "method": "GET"},
                ],
                "workflows-control": [
                    {"endpoint": "/workflows/{workflow_id}/runs", "method": "POST"},
                    {"endpoint": "/workflows/{workflow_id}/runs/{run_id}/pause", "method": "POST"},
                    {"endpoint": "/workflows/{workflow_id}/runs/{run_id}/resume", "method": "POST"},
                    {"endpoint": "/workflows/{workflow_id}/runs/{run_id}/cancel", "method": "POST"},
                    {"endpoint": "/workflows/{workflow_id}/runs/{run_id}/retry", "method": "POST"},
                    {"endpoint": "/workflows/{workflow_id}/runs/{run_id}/approve", "method": "POST"},
                ],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()

        @app.get("/workflows/{workflow_id}")
        def get_workflow(workflow_id: str):
            return {"id": workflow_id}

        @app.post("/workflows/{workflow_id}/runs")
        def trigger_run(workflow_id: str):
            return {"run_id": "r1"}

        @app.post("/workflows/{workflow_id}/runs/{run_id}/approve")
        def approve_run(workflow_id: str, run_id: str):
            return {"ok": True}

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["workflows-read", "workflows-control"]}))

        client = TestClient(app)
        assert client.get("/workflows/abc").status_code == 200
        assert client.post("/workflows/abc/runs").status_code == 200
        assert client.post("/workflows/abc/runs/123/approve").status_code == 200

    def test_workflows_control_denied_without_scope(self, monkeypatch):
        """A user with only workflows-read cannot trigger or control runs."""
        from registry.middleware import rbac as rbac_module

        mock_settings = MagicMock()
        mock_settings.api_version = "v1"
        mock_settings.scopes_config = _action_config(
            {
                "workflows-read": [
                    {"endpoint": "/workflows/{workflow_id}", "method": "GET"},
                ],
                "workflows-control": [
                    {"endpoint": "/workflows/{workflow_id}/runs", "method": "POST"},
                    {"endpoint": "/workflows/{workflow_id}/runs/{run_id}/approve", "method": "POST"},
                ],
            }
        )
        monkeypatch.setattr(rbac_module, "settings", mock_settings)

        app = self._build_app()

        @app.get("/workflows/{workflow_id}")
        def get_workflow(workflow_id: str):
            return {"id": workflow_id}

        @app.post("/workflows/{workflow_id}/runs")
        def trigger_run(workflow_id: str):
            return {"run_id": "r1"}

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(self._auth_middleware_factory({"scopes": ["workflows-read"]}))

        client = TestClient(app)
        assert client.get("/workflows/abc").status_code == 200
        assert client.post("/workflows/abc/runs").status_code == 403


@pytest.mark.unit
class TestRealScopesConfigDownstreamOAuth:
    """Validate the REAL scopes.yml (not a synthetic config) covers the Layer B /authorize endpoint."""

    _USER_ID = "507f1f77bcf86cd799439011"

    def test_authorize_granted_with_user_read(self):
        mw = ScopePermissionMiddleware(FastAPI())
        path = f"/mcp/downstream/oauth/authorize/{self._USER_ID}/github"
        assert mw._has_permission(["user-read"], path, "GET") is True

    def test_authorize_denied_without_user_read(self):
        mw = ScopePermissionMiddleware(FastAPI())
        path = f"/mcp/downstream/oauth/authorize/{self._USER_ID}/github"
        assert mw._has_permission(["servers-read"], path, "GET") is False

    def test_authorize_rule_matches_nested_server_path(self):
        # server_path is a catch-all, so the rule's {path} must match slashes too.
        mw = ScopePermissionMiddleware(FastAPI())
        path = f"/mcp/downstream/oauth/authorize/{self._USER_ID}/github/sub/path"
        assert mw._has_permission(["user-read"], path, "GET") is True


@pytest.mark.unit
class TestRealScopesConfigDownstreamErrorConsent:
    """Validate the real scopes.yml permits the complete downstream error consent flow."""

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("/mcp/consent/downstream-error", "GET"),
            ("/mcp/consent/downstream-error", "POST"),
            ("/mcp/consent/downstream-error/deny", "POST"),
        ],
    )
    def test_downstream_error_consent_granted_with_user_read(self, path: str, method: str) -> None:
        mw = ScopePermissionMiddleware(FastAPI())

        assert mw._has_permission(["user-read"], path, method) is True

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("/mcp/consent/downstream-error", "GET"),
            ("/mcp/consent/downstream-error", "POST"),
            ("/mcp/consent/downstream-error/deny", "POST"),
        ],
    )
    def test_downstream_error_consent_denied_without_user_read(self, path: str, method: str) -> None:
        mw = ScopePermissionMiddleware(FastAPI())

        assert mw._has_permission(["servers-read"], path, method) is False


@pytest.mark.unit
class TestRealScopesConfigAgentConsent:
    """Validate the real scopes.yml permits the complete Agent consent decision flow."""

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("/mcp/consent/agent", "GET"),
            ("/mcp/consent/agent", "POST"),
            ("/mcp/consent/agent/deny", "POST"),
        ],
    )
    def test_agent_consent_granted_with_user_read(self, path: str, method: str) -> None:
        mw = ScopePermissionMiddleware(FastAPI())

        assert mw._has_permission(["user-read"], path, method) is True

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("/mcp/consent/agent", "GET"),
            ("/mcp/consent/agent", "POST"),
            ("/mcp/consent/agent/deny", "POST"),
        ],
    )
    def test_agent_consent_denied_without_user_read(self, path: str, method: str) -> None:
        mw = ScopePermissionMiddleware(FastAPI())

        assert mw._has_permission(["agents-read"], path, method) is False


@pytest.mark.unit
class TestRealScopesConfigSkills:
    """Validate read/write separation for the real Skill scope rules."""

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/skill-sync-sources"),
            ("PUT", "/skill-sync-sources/source"),
            ("DELETE", "/skill-sync-sources/source"),
            ("POST", "/skill-sync-sources/source/sync"),
            ("GET", "/skill-sync-sources/source/oauth/initiate"),
            ("GET", "/skill-sync-sources/oauth/callback"),
            ("PUT", "/permissions/skillSyncSource/source"),
        ],
    )
    def test_skill_sync_management_requires_its_own_scope(self, method: str, path: str) -> None:
        middleware = ScopePermissionMiddleware(FastAPI())
        assert middleware._has_permission(["skill-sync-write"], path, method)
        assert not middleware._has_permission(["skills-write"], path, method)
        assert not middleware._has_permission(["skills-read", "user-read"], path, method)

    def test_generic_acl_write_cannot_share_skill_sync_source(self) -> None:
        middleware = ScopePermissionMiddleware(FastAPI())
        assert not middleware._has_permission(["acl-write"], "/permissions/skillSyncSource/source", "PUT")
        assert middleware._has_permission(["acl-write"], "/permissions/skill/source", "PUT")
        assert middleware._has_permission(["acl-read"], "/permissions/skillSyncSource/source", "GET")

    def test_mcp_callback_keeps_user_read_scope(self) -> None:
        middleware = ScopePermissionMiddleware(FastAPI())
        assert middleware._has_permission(["user-read"], "/mcp/github/oauth/callback", "GET")
        assert not middleware._has_permission(["skill-sync-write"], "/mcp/github/oauth/callback", "GET")

    @pytest.mark.parametrize(
        "path",
        [
            "/skill-sync-sources",
            "/skill-sync-sources/source",
            "/skill-sync-sources/source/jobs/job",
            "/skills",
            "/skills/507f1f77bcf86cd799439011",
            "/skills/507f1f77bcf86cd799439011/content",
            "/skills/507f1f77bcf86cd799439011/files/references/guide.md",
        ],
    )
    def test_skill_and_source_reads_require_skills_read(self, path: str) -> None:
        middleware = ScopePermissionMiddleware(FastAPI())

        assert middleware._has_permission(["skills-read"], path, "GET") is True
        assert not middleware._has_permission(["skill-sync-write"], path, "GET")

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/skills"),
            ("PATCH", "/skills/507f1f77bcf86cd799439011"),
            ("DELETE", "/skills/507f1f77bcf86cd799439011"),
            ("POST", "/skills/507f1f77bcf86cd799439011/toggle"),
            ("PUT", "/skills/507f1f77bcf86cd799439011/files/references/guide.md"),
            ("DELETE", "/skills/507f1f77bcf86cd799439011/files/references/guide.md"),
        ],
    )
    def test_skill_writes_require_write_scope(self, method: str, path: str) -> None:
        middleware = ScopePermissionMiddleware(FastAPI())

        assert middleware._has_permission(["skills-write"], path, method) is True
        assert middleware._has_permission(["skills-read"], path, method) is False
        assert not middleware._has_permission(["skill-sync-write"], path, method)


@pytest.mark.unit
class TestRealScopesConfigServerTools:
    """Validate the real scopes.yml covers both verbs on the per-server tools endpoint."""

    _PATH = "/servers/507f1f77bcf86cd799439011/tools"

    def test_get_tools_granted_with_servers_read(self) -> None:
        middleware = ScopePermissionMiddleware(FastAPI())

        assert middleware._has_permission(["servers-read"], self._PATH, "GET") is True

    def test_update_tools_granted_with_servers_write(self) -> None:
        middleware = ScopePermissionMiddleware(FastAPI())

        assert middleware._has_permission(["servers-write"], self._PATH, "PATCH") is True

    @pytest.mark.parametrize("scopes", [["servers-read"], ["servers-share"]])
    def test_update_tools_denied_without_servers_write(self, scopes: list[str]) -> None:
        middleware = ScopePermissionMiddleware(FastAPI())

        assert middleware._has_permission(scopes, self._PATH, "PATCH") is False

    def test_update_tools_request_reaches_route_with_servers_write(self) -> None:
        """A PATCH through the real middleware and real rules reaches the route handler."""
        app = FastAPI()

        @app.patch("/api/v1/servers/{server_id}/tools")
        def update_server_tools(server_id: str) -> dict[str, str]:
            return {"id": server_id}

        class _AuthMiddleware:
            def __init__(self, inner_app: Any) -> None:
                self.app = inner_app

            async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
                scope.setdefault("state", {})
                scope["state"]["user"] = {"scopes": ["servers-write"]}
                scope["state"]["is_authenticated"] = True
                await self.app(scope, receive, send)

        # Middleware added last runs first, so auth sets the user before the scope check.
        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(_AuthMiddleware)

        response = TestClient(app).patch(f"/api/v1{self._PATH}", json={"disabledTools": []})

        assert response.status_code == 200
        assert response.json() == {"id": "507f1f77bcf86cd799439011"}


@pytest.mark.unit
class TestReindexJobsScope:
    """The new read-only reindex-jobs endpoint is covered by models-read (real scopes.yml)."""

    _ENDPOINT = "/model-gateway/selection/embedding-model/reindex-jobs"

    def test_models_read_grants_get(self):
        middleware = ScopePermissionMiddleware(app=MagicMock())
        assert middleware._has_permission(["models-read"], self._ENDPOINT, "GET") is True

    def test_no_scope_denied(self):
        middleware = ScopePermissionMiddleware(app=MagicMock())
        assert middleware._has_permission([], self._ENDPOINT, "GET") is False


@pytest.mark.unit
class TestRegistrationProbeScopes:
    """Pre-registration probes require write scopes; read-only users get 403."""

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/api/v1/servers/connection"),
            ("GET", "/api/v1/mcp/oauth/discover"),
            ("GET", "/api/v1/agents/.well-known/agent-cards"),
        ],
    )
    @pytest.mark.parametrize(
        ("group", "expected_status"),
        [
            ("jarvis-registry-read-only", 403),
            ("jarvis-registry-user", 200),
        ],
    )
    def test_probe_route_access_by_group(self, method: str, path: str, group: str, expected_status: int) -> None:
        from registry_pkgs.core.scopes import map_groups_to_scopes

        app = FastAPI()

        @app.post("/api/v1/servers/connection")
        def check_connection() -> dict[str, bool]:
            return {"ok": True}

        @app.get("/api/v1/mcp/oauth/discover")
        def discover_oauth() -> dict[str, bool]:
            return {"ok": True}

        @app.get("/api/v1/agents/.well-known/agent-cards")
        def fetch_card() -> dict[str, bool]:
            return {"ok": True}

        granted_scopes = map_groups_to_scopes([group])

        class _AuthMiddleware:
            def __init__(self, inner_app: Any) -> None:
                self.app = inner_app

            async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
                scope.setdefault("state", {})
                scope["state"]["user"] = {"scopes": granted_scopes}
                scope["state"]["is_authenticated"] = True
                await self.app(scope, receive, send)

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(_AuthMiddleware)

        response = TestClient(app).request(method, path)
        assert response.status_code == expected_status


@pytest.mark.unit
class TestUsersAdminScope:
    """DELETE /api/v1/users/{id} is enforced as admin-only by the real scopes.yml."""

    @pytest.mark.parametrize(
        ("group", "expected_status"),
        [
            ("jarvis-registry-admin", 200),
            ("jarvis-registry-power-user", 403),
            ("jarvis-registry-user", 403),
            ("jarvis-registry-read-only", 403),
        ],
    )
    def test_offboard_user_route_access_by_group(self, group: str, expected_status: int) -> None:
        from registry_pkgs.core.scopes import map_groups_to_scopes

        app = FastAPI()

        @app.delete("/api/v1/users/{user_id}")
        def offboard(user_id: str) -> dict[str, str]:
            return {"userId": user_id}

        granted_scopes = map_groups_to_scopes([group])

        class _AuthMiddleware:
            def __init__(self, inner_app: Any) -> None:
                self.app = inner_app

            async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
                scope.setdefault("state", {})
                scope["state"]["user"] = {"scopes": granted_scopes}
                scope["state"]["is_authenticated"] = True
                await self.app(scope, receive, send)

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(_AuthMiddleware)

        response = TestClient(app).delete("/api/v1/users/507f1f77bcf86cd799439011")
        assert response.status_code == expected_status
