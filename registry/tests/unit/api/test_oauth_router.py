import json
import logging
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from beanie import PydanticObjectId
from bson import ObjectId
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from redis.asyncio import Redis

from registry.api.v1.mcp.oauth_router import _client_branding_from_meta, router
from registry.api.v1.skill_sync.skill_sync_source_routes import router as skill_sync_router
from registry.app_factory import _customize_openapi
from registry.core.config import settings
from registry.deps import get_container, get_redis_client
from registry.schemas.acl_schema import ResourcePermissions
from registry.services.oauth.mcp_service import MCPService
from registry_pkgs.core.oauth_state_store import DownstreamOAuthStoreProtocol
from registry_pkgs.models import ResourceType
from registry_pkgs.oauth.errors import OAuthCoordinationError
from registry_pkgs.oauth.refresh_lock import REFRESH_IN_PROGRESS_MESSAGE
from registry_pkgs.oauth.schemas import OAuthFlowStatus, OAuthFlowStatusResponse
from registry_pkgs.oauth.types import ClientBranding
from tests.conftest import make_container_factory

TEST_SERVER_ID = "000000000000000000000001"
TEST_USER_ID = "000000000000000000000002"
OTHER_USER_ID = "000000000000000000000003"
TEST_FLOW_ID = f"{TEST_USER_ID}:{TEST_SERVER_ID}"

# Create a mock MCP service
mock_mcp_service = Mock(spec=MCPService)

# Create a mock OAuth service and attach it to MCP service
mock_oauth_service = Mock()
mock_mcp_service.oauth_service = mock_oauth_service

# Create a mock Connection service and attach it to MCP service
mock_connection_service = Mock()
mock_mcp_service.connection_service = mock_connection_service

mock_oauth_state_store = Mock(spec=DownstreamOAuthStoreProtocol)
mock_container = Mock()
mock_container.reconnection_manager = Mock()


# Wrap all mock methods to make them async
def make_async(func):
    async def async_func(*args, **kwargs):
        return func(*args, **kwargs)

    return async_func


def _layer_b_flow(state: str = "valid-state") -> Mock:
    flow = Mock()
    flow.user_id = TEST_USER_ID
    flow.flow_id = TEST_FLOW_ID
    flow.server_id = TEST_SERVER_ID
    flow.status = OAuthFlowStatus.PENDING
    flow.state = state
    flow.metadata.mcp_client_context = {
        "redirect_uri": "http://localhost:33418/cb?existing=1",
        "client_id": "claude",
        "code_challenge": "cc",
        "state": "client-state",
        "server_path": "github",
    }
    flow.metadata.device_code = None
    return flow


def _layer_a_flow(state: str = "valid-state") -> Mock:
    flow = _layer_b_flow(state)
    flow.metadata.mcp_client_context = None
    return flow


# Make all mock methods async for oauth_service
for attr in dir(mock_oauth_service):
    if attr.startswith("mock_") or attr in [
        "initiate_oauth_flow",
        "get_tokens_by_flow_id",
        "get_flow_status",
        "cancel_oauth_flow",
        "refresh_tokens",
        "complete_oauth_flow",
        "flow_manager",
    ]:
        continue

    method = getattr(mock_oauth_service, attr, None)
    if callable(method) and not attr.startswith("_"):
        setattr(mock_oauth_service, attr, make_async(method))

mock_connection_service.update_connection_state = AsyncMock()
mock_connection_service.get_connection = AsyncMock()
mock_connection_service.create_user_connection = AsyncMock()
mock_connection_service.disconnect_user_connection = AsyncMock(return_value=True)

# Also mock the flow_manager methods
mock_flow_manager = Mock()
mock_oauth_service.flow_manager = mock_flow_manager

# Make flow_manager methods async if any
for attr in dir(mock_flow_manager):
    method = getattr(mock_flow_manager, attr, None)
    if callable(method) and not attr.startswith("_"):
        setattr(mock_flow_manager, attr, make_async(method))


# Set up the TestClient with the necessary dependencies overridden
@pytest.fixture
async def client():
    mock_flow_manager.decode_state = Mock(return_value={"flow_id": TEST_FLOW_ID})
    mock_flow_manager.get_flow = AsyncMock(return_value=None)
    mock_flow_manager.is_flow_expired = Mock(return_value=False)
    mock_oauth_service.complete_oauth_flow = AsyncMock(return_value=(True, None))
    mock_oauth_state_store.reset_mock()

    async def consume(flow_id, _state):
        return await mock_flow_manager.get_flow(flow_id)

    mock_flow_manager.consume_flow = AsyncMock(side_effect=consume)
    mock_flow_manager.fail_flow = AsyncMock()

    app = FastAPI()

    app.include_router(router)

    @app.middleware("http")
    async def mock_authenticated_middleware(request: Request, call_next):
        # Set up authenticated user context
        request.state.user = {
            "username": "test_user",
            "user_id": TEST_USER_ID,
            "id": "test_user_id",
            "groups": ["jarvis-registry-read-only"],
            "scopes": ["user-read"],
            "is_admin": False,
        }
        request.state.is_authenticated = True
        response = await call_next(request)
        return response

    # Mock server config
    mock_server = Mock()
    mock_server.id = ObjectId(TEST_SERVER_ID)
    mock_server.serverName = "test_server"
    mock_server.path = "/test_server"  # Path stored in DB includes leading slash
    mock_server.config = {"oauth": {"provider": "github", "client_id": "test_client_id"}}

    mock_server_service = Mock()
    mock_server_service.get_server_by_id = AsyncMock(return_value=mock_server)
    mock_container.server_service = mock_server_service
    mock_container.acl_service = Mock(check_user_permission=AsyncMock(return_value=ResourcePermissions(VIEW=True)))
    mock_container.token_service = AsyncMock()
    mock_container.token_service.delete_oauth_tokens = AsyncMock(return_value=True)
    mock_container.mcp_service = mock_mcp_service
    app.dependency_overrides[get_container] = make_container_factory(
        reconnection_manager=mock_container.reconnection_manager,
        acl_service=mock_container.acl_service,
        server_service=mock_container.server_service,
        token_service=mock_container.token_service,
        mcp_service=mock_container.mcp_service,
        redis_client=Mock(spec=Redis),
        oauth_state_store=mock_oauth_state_store,
    )
    yield TestClient(app)


def _assert_server_view_checked() -> None:
    mock_container.acl_service.check_user_permission.assert_awaited_once_with(
        user_id=PydanticObjectId(TEST_USER_ID),
        resource_type=ResourceType.MCPSERVER.value,
        resource_id=PydanticObjectId(TEST_SERVER_ID),
        required_permission="VIEW",
    )


def _assert_mismatch_warning(caplog: pytest.LogCaptureFixture, server_path: str) -> None:
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "registry.api.v1.mcp.oauth_router" and record.levelno == logging.WARNING
    ]
    assert warnings == [
        f"[MCP OAuth] Callback account mismatch: user_id={TEST_USER_ID} owner_id={OTHER_USER_ID} "
        f"flow_id={TEST_FLOW_ID} server_path={server_path}"
    ]


class TestOAuthRouter:
    """Test cases for the OAuth router endpoints"""

    @pytest.mark.parametrize(
        ("method", "path"),
        [("GET", "/mcp/{server_id}/oauth/initiate"), ("POST", "/mcp/oauth/refresh/{server_id}")],
    )
    @pytest.mark.parametrize(
        ("server_id", "status_code", "detail"),
        [
            ("invalid-id", 404, "Server not found"),
            (TEST_SERVER_ID, 403, "VIEW denied"),
            (TEST_SERVER_ID, 503, "ACL unavailable"),
        ],
    )
    def test_oauth_stops_on_server_access_error(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        method: str,
        path: str,
        server_id: str,
        status_code: int,
        detail: str,
    ) -> None:
        if status_code != 404:
            mock_container.acl_service.check_user_permission.side_effect = HTTPException(status_code, detail)
        oauth_service = AsyncMock()
        monkeypatch.setattr(mock_mcp_service, "oauth_service", oauth_service)

        response = client.request(method, path.format(server_id=server_id))

        assert response.status_code == status_code
        assert response.json() == {"detail": detail}
        if status_code == 404:
            mock_container.acl_service.check_user_permission.assert_not_called()
        else:
            _assert_server_view_checked()
        mock_container.server_service.get_server_by_id.assert_not_called()
        oauth_service.initiate_oauth_flow.assert_not_called()
        oauth_service.validate_and_refresh_tokens.assert_not_called()
        oauth_service.handle_reinitialize_auth.assert_not_called()

    def test_initiate_oauth_flow_success(self, client):
        """Test successful initiation of OAuth flow"""
        # Mock the MCP service to return a valid response
        mock_mcp_service.oauth_service.initiate_oauth_flow = make_async(
            lambda *args, **kwargs: (TEST_FLOW_ID, "https://example.com/auth", None)
        )

        response = client.get(f"/mcp/{TEST_SERVER_ID}/oauth/initiate")

        assert response.status_code == 200
        _assert_server_view_checked()
        response_data = response.json()
        assert response_data["flowId"] == TEST_FLOW_ID
        assert response_data["authorizationUrl"] == "https://example.com/auth"
        assert response_data["serverId"] == TEST_SERVER_ID
        assert response_data["userId"] == TEST_USER_ID

    def test_initiate_oauth_flow_failure(self, client):
        """Test initiation of OAuth flow with error"""
        # Mock the MCP service to return an error
        mock_mcp_service.oauth_service.initiate_oauth_flow = make_async(
            lambda *args, **kwargs: (None, None, "Failed to initiate OAuth flow")
        )

        response = client.get(f"/mcp/{TEST_SERVER_ID}/oauth/initiate")

        assert response.status_code == 400
        assert "Failed to initiate OAuth flow" in response.json()["detail"]
        _assert_server_view_checked()

    def test_get_oauth_tokens_success(self, client):
        """Test successful retrieval of OAuth tokens"""
        # Mock token response
        mock_token = Mock()
        mock_token.model_dump.return_value = {
            "access_token": "test_access_token",
            "refresh_token": "test_refresh_token",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
        mock_mcp_service.oauth_service.get_tokens_by_flow_id = make_async(lambda *args, **kwargs: mock_token)

        response = client.get(f"/mcp/oauth/tokens/{TEST_FLOW_ID}")

        assert response.status_code == 200
        response_data = response.json()
        assert "tokens" in response_data
        assert response_data["tokens"]["access_token"] == "test_access_token"

    def test_get_oauth_tokens_unauthorized(self, client):
        """Test retrieval of OAuth tokens for a different user"""
        # Flow ID doesn't match the current user
        flow_id = "other_user-1234567890"

        response = client.get(f"/mcp/oauth/tokens/{flow_id}")

        assert response.status_code == 403

    def test_get_oauth_status_success(self, client):
        """Test successful retrieval of OAuth status"""
        mock_status = OAuthFlowStatusResponse(
            status=OAuthFlowStatus.COMPLETED,
            completed=True,
            failed=False,
            server_id=TEST_SERVER_ID,
            user_id=TEST_USER_ID,
            created_at=100.0,
            completed_at=120.0,
        )
        mock_mcp_service.oauth_service.get_flow_status = make_async(lambda *args, **kwargs: mock_status)

        response = client.get(f"/mcp/oauth/status/{TEST_FLOW_ID}")

        assert response.status_code == 200
        assert response.json() == mock_status.model_dump(mode="json")

    def test_get_oauth_status_not_found_has_uniform_shape(self, client):
        mock_status = OAuthFlowStatusResponse(status="not_found", completed=False, failed=False)
        mock_mcp_service.oauth_service.get_flow_status = make_async(lambda *args, **kwargs: mock_status)

        response = client.get(f"/mcp/oauth/status/{TEST_FLOW_ID}")

        assert response.status_code == 200
        assert response.json() == mock_status.model_dump(mode="json")
        assert response.json()["completed"] is False
        assert response.json()["failed"] is False

    def test_get_oauth_status_unauthorized(self, client):
        """Test OAuth status retrieval for another user's flow."""
        response = client.get(f"/mcp/oauth/status/other_user:{TEST_SERVER_ID}")

        assert response.status_code == 403

    def test_get_oauth_status_rejects_user_id_prefix_collision(self, client):
        """A user ID prefix without the flow separator must not grant ownership."""
        response = client.get(f"/mcp/oauth/status/{TEST_USER_ID}_suffix:{TEST_SERVER_ID}")

        assert response.status_code == 403

    def test_cancel_own_oauth_flow_without_view(self, client: TestClient) -> None:
        mock_container.acl_service.check_user_permission.side_effect = HTTPException(403, "VIEW denied")
        mock_mcp_service.oauth_service.cancel_oauth_flow = AsyncMock(return_value=(True, None))

        response = client.post(f"/mcp/oauth/cancel/{TEST_SERVER_ID}")

        assert response.status_code == 200
        assert response.json()["success"]
        assert response.json()["serverId"] == TEST_SERVER_ID
        assert "cancelled successfully" in response.json()["message"]
        mock_container.acl_service.check_user_permission.assert_not_called()
        mock_mcp_service.oauth_service.cancel_oauth_flow.assert_awaited_once_with(TEST_USER_ID, TEST_SERVER_ID)

    def test_cancel_oauth_flow_failure(self, client):
        """Test failed cancellation of OAuth flow"""
        # Mock failed cancellation
        mock_mcp_service.oauth_service.cancel_oauth_flow = make_async(
            lambda *args, **kwargs: (False, "Failed to cancel flow")
        )

        response = client.post(f"/mcp/oauth/cancel/{TEST_SERVER_ID}")

        assert response.status_code == 400
        assert "Failed to cancel flow" in response.json()["detail"]

    def test_refresh_oauth_tokens_success(self, client):
        """Test successful refresh of OAuth tokens"""
        # Mock successful validation and refresh
        mock_mcp_service.oauth_service.validate_and_refresh_tokens = make_async(lambda *args, **kwargs: (True, None))

        mock_connection = Mock()
        mock_mcp_service.connection_service.get_connection = AsyncMock(return_value=mock_connection)
        mock_mcp_service.connection_service.update_connection_state = AsyncMock(return_value=None)

        response = client.post(f"/mcp/oauth/refresh/{TEST_SERVER_ID}")

        assert response.status_code == 200
        assert response.json()["success"]
        assert response.json()["serverId"] == TEST_SERVER_ID
        assert "refreshed successfully" in response.json()["message"]
        _assert_server_view_checked()

    def test_refresh_oauth_tokens_for_dcr_server(self, client, monkeypatch):
        """A DCR server (no config.oauth) refreshes through the real service instead of failing early."""
        from registry_pkgs.oauth.oauth_service import MCPOAuthService

        dcr_server = Mock()
        dcr_server.id = ObjectId(TEST_SERVER_ID)
        dcr_server.serverName = "atlassian"
        dcr_server.config = {"url": "https://mcp.atlassian.com/v2/mcp", "requiresOAuth": True}
        mock_container.server_service.get_server_by_id = AsyncMock(return_value=dcr_server)

        token_service = Mock()
        token_service.has_refresh_token = AsyncMock(return_value=True)
        service = MCPOAuthService(
            flow_manager=Mock(uses_redis=False),
            token_service_instance=token_service,
            registry_app_name="jarvis-registry",
            base_redirect_url="http://localhost",
            encryption_key=bytes(16),
            redis_client=Mock(),
            redis_key_prefix="test",
        )
        refresh = AsyncMock(return_value=(True, None))
        monkeypatch.setattr(service, "_refresh_with_lock", refresh)
        monkeypatch.setattr(mock_mcp_service, "oauth_service", service)
        mock_mcp_service.connection_service.get_connection = AsyncMock(return_value=Mock())

        response = client.post(f"/mcp/oauth/refresh/{TEST_SERVER_ID}")

        assert response.status_code == 200
        _assert_server_view_checked()
        refresh.assert_awaited_once_with(TEST_USER_ID, dcr_server)

    def test_refresh_oauth_tokens_failure(self, client):
        """Test failed refresh of OAuth tokens"""
        # Mock failed validation and refresh
        mock_mcp_service.oauth_service.validate_and_refresh_tokens = make_async(
            lambda *args, **kwargs: (False, "Failed to refresh tokens")
        )

        response = client.post(f"/mcp/oauth/refresh/{TEST_SERVER_ID}")

        assert response.status_code == 400
        assert "Failed to refresh tokens" in response.json()["detail"]
        _assert_server_view_checked()

    def test_refresh_oauth_tokens_coordination_error_is_retryable(self, client, monkeypatch):
        """A transient coordination failure (e.g. a double-clicked refresh) is a 503 with the retry message."""
        monkeypatch.setattr(
            mock_mcp_service.oauth_service,
            "validate_and_refresh_tokens",
            AsyncMock(side_effect=OAuthCoordinationError(REFRESH_IN_PROGRESS_MESSAGE)),
        )

        response = client.post(f"/mcp/oauth/refresh/{TEST_SERVER_ID}")

        assert response.status_code == 503
        assert response.json()["detail"] == REFRESH_IN_PROGRESS_MESSAGE
        _assert_server_view_checked()

    def test_callback_openapi_describes_browser_session_and_redirects(self) -> None:
        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.include_router(skill_sync_router, prefix="/api/v1")
        paths = _customize_openapi(app)()["paths"]

        for path, scope in (
            ("/api/v1/mcp/{server_path}/oauth/callback", "user-read"),
            ("/api/v1/skill-sync-sources/oauth/callback", "skill-sync-write"),
        ):
            operation = paths[path]["get"]
            assert operation["security"] == [{"SessionCookie": []}]
            state = next(param for param in operation["parameters"] if param["name"] == "state")
            assert "opaque" in state["description"].lower()
            responses = operation["responses"]
            assert "200" not in responses
            assert "422" in responses
            assert scope in responses["403"]["description"]
            for status_code in ("302", "307"):
                assert "Location" in responses[status_code]["headers"]
                assert "content" not in responses[status_code]

    def test_oauth_callback_success(self, client: TestClient) -> None:
        mock_flow_manager.get_flow.return_value = _layer_a_flow()
        response = client.get(
            "/mcp/test_server/oauth/callback?code=auth_code&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=success" in response.headers["location"]
        assert "serverPath=test_server" in response.headers["location"]
        mock_oauth_service.complete_oauth_flow.assert_awaited_once_with(
            flow_id=TEST_FLOW_ID, authorization_code="auth_code", state="valid-state", user_id=TEST_USER_ID
        )

    @pytest.mark.parametrize(
        ("params", "status", "completion"),
        [
            pytest.param({"code": "private-code"}, OAuthFlowStatus.PENDING, None, id="pending"),
            pytest.param({"code": "private-code"}, OAuthFlowStatus.COMPLETED, None, id="completed-device"),
            pytest.param({"error": "access_denied"}, OAuthFlowStatus.PENDING, None, id="provider-error"),
            pytest.param({}, OAuthFlowStatus.PENDING, None, id="missing-code"),
            pytest.param({"code": "private-code"}, OAuthFlowStatus.COMPLETED, (True, None), id="after-success"),
            pytest.param({"code": "private-code"}, OAuthFlowStatus.PENDING, (False, "failed"), id="after-failure"),
        ],
    )
    def test_oauth_callback_rejects_foreign_flow_before_any_side_effect(
        self,
        client: TestClient,
        caplog: pytest.LogCaptureFixture,
        params: dict[str, str],
        status: OAuthFlowStatus,
        completion: tuple[bool, str | None] | None,
    ) -> None:
        router_logger = "registry.api.v1.mcp.oauth_router"
        caplog.set_level(logging.INFO, logger=router_logger)
        foreign = _layer_b_flow()
        foreign.user_id = OTHER_USER_ID
        foreign.status = status
        foreign.metadata.device_code = "private-device-code"
        if completion is None:
            mock_flow_manager.get_flow.return_value = foreign
        else:
            # The first read belongs to the signed-in user, the post-exchange read does not.
            mock_flow_manager.get_flow.side_effect = [_layer_b_flow(), foreign]
            mock_oauth_service.complete_oauth_flow.return_value = completion
        redis = Mock(spec=Redis, setex=AsyncMock())
        client.app.dependency_overrides[get_redis_client] = lambda: redis

        with patch("registry.api.v1.mcp.oauth_router._relay_callback_error") as relay:
            response = client.get(
                "/mcp/github/oauth/callback", params={"state": "valid-state", **params}, follow_redirects=False
            )

        assert response.status_code == 307
        assert response.headers["location"] == (
            f"{settings.registry_client_url}/oauth-callback?type=error&serverPath=github&error=account_mismatch"
        )
        if completion is None:
            mock_flow_manager.get_flow.assert_awaited_once_with(TEST_FLOW_ID)
            mock_oauth_service.complete_oauth_flow.assert_not_awaited()
        else:
            mock_oauth_service.complete_oauth_flow.assert_awaited_once()
        relay.assert_not_awaited()
        mock_flow_manager.consume_flow.assert_not_awaited()
        mock_flow_manager.fail_flow.assert_not_awaited()
        mock_oauth_state_store.get_device_code.assert_not_awaited()
        mock_oauth_state_store.update_device_code.assert_not_awaited()
        redis.setex.assert_not_awaited()
        _assert_mismatch_warning(caplog, "github")
        logs = "\n".join(record.getMessage() for record in caplog.records if record.name == router_logger)
        for secret in ("private-code", "valid-state", "private-device-code", response.headers["location"]):
            assert secret not in logs

    def test_oauth_callback_marks_device_code_approved(self, client):
        mock_flow = _layer_a_flow()
        mock_flow.metadata.device_code = "device-1"
        mock_flow_manager.get_flow.return_value = mock_flow
        mock_oauth_state_store.get_device_code.return_value = {
            "status": "pending",
            "user_id": TEST_USER_ID,
            "client_id": "claude",
            "server_path": "github",
            "consent_grant_id": "grant-1",
        }

        response = client.get(
            "/mcp/github/oauth/callback?code=GHCODE&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=success" in response.headers["location"]
        mock_oauth_state_store.update_device_code.assert_awaited_once_with(
            "device-1",
            {
                "status": "approved",
                "user_id": TEST_USER_ID,
                "client_id": "claude",
                "server_path": "github",
                "consent_grant_id": "grant-1",
            },
        )

    def test_oauth_callback_succeeds_when_device_code_already_expired(self, client):
        """Layer A already succeeded by the time the callback runs; a device_code that expired in
        the meantime must not turn the browser redirect into a failure."""
        mock_flow = _layer_a_flow()
        mock_flow.metadata.device_code = "device-1"
        mock_flow_manager.get_flow.return_value = mock_flow
        mock_oauth_state_store.get_device_code.return_value = None

        response = client.get(
            "/mcp/github/oauth/callback?code=GHCODE&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=success" in response.headers["location"]
        mock_oauth_state_store.update_device_code.assert_not_called()

    @pytest.mark.parametrize(
        ("client_id", "grant_id"),
        [("claude", "grant-1"), ("claude", None), (settings.jwt_token_config.registry_client_id, None)],
    )
    def test_oauth_callback_mcp_client_redirect(self, client: TestClient, client_id: str, grant_id: str | None) -> None:
        """MCP-client-initiated (Layer B) flow: callback redirects to the client's redirect_uri
        with a code + state instead of the registry success page."""

        mock_flow = _layer_b_flow()
        mock_flow.metadata.mcp_client_context["client_id"] = client_id
        if grant_id is not None:
            mock_flow.metadata.mcp_client_context["consent_grant_id"] = grant_id
        redis_mock = Mock(spec=Redis, setex=AsyncMock())
        client.app.dependency_overrides[get_redis_client] = lambda: redis_mock
        mock_flow_manager.get_flow.return_value = mock_flow

        response = client.get(
            "/mcp/github/oauth/callback?code=GHCODE&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        location = response.headers["location"]
        assert location.startswith("http://localhost:33418/cb")
        query = parse_qs(urlsplit(location).query)
        assert query["state"] == ["client-state"]
        assert query["code"][0] and query["code"][0] != "GHCODE"
        assert "GHCODE" not in location
        # Must NOT fall through to the registry success page.
        assert "oauth-callback?type=success" not in location
        redis_mock.setex.assert_awaited_once()
        code_data = json.loads(redis_mock.setex.await_args.args[2])
        assert code_data["user_id"] == TEST_USER_ID
        if grant_id is None:
            assert "consent_grant_id" not in code_data
        else:
            assert code_data["consent_grant_id"] == grant_id

    def test_oauth_callback_missing_code(self, client):
        """Test OAuth callback with missing code parameter"""
        response = client.get("/mcp/test_server/oauth/callback?state=valid-state", follow_redirects=False)

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert "serverPath=test_server" in response.headers["location"]
        assert "error=missing_code" in response.headers["location"]
        mock_flow_manager.fail_flow.assert_not_called()

    def test_oauth_callback_missing_code_marks_verified_layer_a_flow_failed(self, client):
        flow = _layer_a_flow()
        mock_flow_manager.get_flow.return_value = flow

        response = client.get("/mcp/test_server/oauth/callback?state=valid-state", follow_redirects=False)

        assert response.status_code == 307
        assert "error=missing_code" in response.headers["location"]
        mock_flow_manager.get_flow.assert_awaited_once_with(TEST_FLOW_ID)
        mock_flow_manager.fail_flow.assert_called_once_with(TEST_FLOW_ID, "missing_code")

    def test_oauth_callback_missing_state(self, client):
        """Test OAuth callback with missing state parameter"""
        response = client.get("/mcp/test_server/oauth/callback?code=auth_code", follow_redirects=False)

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert "serverPath=test_server" in response.headers["location"]
        assert "error=missing_state" in response.headers["location"]
        mock_flow_manager.fail_flow.assert_not_called()
        mock_flow_manager.get_flow.assert_not_awaited()

    def test_oauth_callback_provider_error_does_not_mutate_missing_flow(self, client):
        response = client.get(
            "/mcp/test_server/oauth/callback?error=access_denied&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "error=access_denied" in response.headers["location"]
        mock_flow_manager.fail_flow.assert_not_called()

    def test_oauth_callback_provider_error(self, client):
        """Test OAuth callback with error from provider"""
        flow = _layer_a_flow()

        def fail_flow(_flow_id: str, error: str) -> None:
            flow.status = OAuthFlowStatus.FAILED
            flow.error = error

        mock_flow_manager.get_flow.return_value = flow
        mock_flow_manager.fail_flow.side_effect = fail_flow
        response = client.get(
            "/mcp/test_server/oauth/callback?error=access_denied&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert "serverPath=test_server" in response.headers["location"]
        assert "error=access_denied" in response.headers["location"]
        mock_flow_manager.fail_flow.assert_called_once_with(TEST_FLOW_ID, "access_denied")
        assert flow.status == OAuthFlowStatus.FAILED
        assert flow.error == "access_denied"

    @pytest.mark.parametrize(
        ("callback_query", "expected_error", "expected_description"),
        [
            (
                "error=access_denied&state=valid-state",
                "access_denied",
                "Upstream OAuth provider returned an error",
            ),
            (
                "state=valid-state",
                "invalid_request",
                "missing authorization code",
            ),
        ],
    )
    def test_oauth_callback_relays_layer_b_failures_to_client(
        self,
        client,
        callback_query,
        expected_error,
        expected_description,
    ):
        mock_flow_manager.get_flow.return_value = _layer_b_flow()

        response = client.get(f"/mcp/github/oauth/callback?{callback_query}", follow_redirects=False)

        assert response.status_code == 302
        location = response.headers["location"]
        assert location.startswith("http://localhost:33418/cb")
        query = parse_qs(urlsplit(location).query)
        assert query == {
            "existing": ["1"],
            "error": [expected_error],
            "error_description": [expected_description],
            "state": ["client-state"],
        }
        mock_flow_manager.consume_flow.assert_called_once_with(TEST_FLOW_ID, "valid-state")
        mock_flow_manager.fail_flow.assert_not_called()

    def test_oauth_callback_relays_sanitized_complete_failure_to_layer_b_client(self, client):
        mock_flow_manager.get_flow.return_value = _layer_b_flow()
        mock_oauth_service.complete_oauth_flow.return_value = (False, "provider secret: token exchange failed")

        response = client.get(
            "/mcp/github/oauth/callback?code=code-1&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 302
        query = parse_qs(urlsplit(response.headers["location"]).query)
        assert query["error"] == ["server_error"]
        assert query["error_description"] == ["Downstream OAuth flow failed"]
        assert query["state"] == ["client-state"]
        assert "provider secret" not in response.headers["location"]
        mock_flow_manager.consume_flow.assert_called_once_with(TEST_FLOW_ID, "valid-state")
        mock_flow_manager.fail_flow.assert_not_called()

    def test_oauth_callback_does_not_relay_provider_error_for_completed_layer_b_flow(self, client):
        flow = _layer_b_flow()
        flow.status = OAuthFlowStatus.COMPLETED
        mock_flow_manager.get_flow.return_value = flow

        response = client.get(
            "/mcp/github/oauth/callback?error=access_denied&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert not response.headers["location"].startswith("http://localhost:33418/cb")
        mock_flow_manager.consume_flow.assert_not_called()
        mock_flow_manager.fail_flow.assert_not_called()

    def test_oauth_callback_does_not_relay_provider_error_for_expired_layer_b_flow(self, client):
        mock_flow_manager.get_flow.return_value = _layer_b_flow()
        mock_flow_manager.is_flow_expired.return_value = True

        response = client.get(
            "/mcp/github/oauth/callback?error=access_denied&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert not response.headers["location"].startswith("http://localhost:33418/cb")
        mock_flow_manager.consume_flow.assert_not_called()
        mock_flow_manager.fail_flow.assert_not_called()

    def test_oauth_callback_layer_b_error_state_is_consumed_after_first_relay(self, client):
        flow_holder = {"flow": _layer_b_flow()}
        mock_flow_manager.get_flow = AsyncMock(side_effect=lambda _: flow_holder.get("flow"))
        mock_flow_manager.consume_flow.side_effect = lambda _flow_id, _state: flow_holder.pop("flow", None)

        first_response = client.get(
            "/mcp/github/oauth/callback?error=access_denied&state=valid-state",
            follow_redirects=False,
        )
        replay_response = client.get(
            "/mcp/github/oauth/callback?error=access_denied&state=valid-state",
            follow_redirects=False,
        )

        assert first_response.status_code == 302
        assert first_response.headers["location"].startswith("http://localhost:33418/cb")
        assert replay_response.status_code == 307
        assert "oauth-callback?type=error" in replay_response.headers["location"]
        assert not replay_response.headers["location"].startswith("http://localhost:33418/cb")
        mock_flow_manager.consume_flow.assert_called_once_with(TEST_FLOW_ID, "valid-state")

    def test_oauth_callback_does_not_relay_when_atomic_consume_fails(self, client):
        mock_flow_manager.get_flow.return_value = _layer_b_flow()
        mock_flow_manager.consume_flow.side_effect = None
        mock_flow_manager.consume_flow.return_value = None

        response = client.get(
            "/mcp/github/oauth/callback?error=access_denied&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert not response.headers["location"].startswith("http://localhost:33418/cb")
        mock_flow_manager.consume_flow.assert_called_once_with(TEST_FLOW_ID, "valid-state")

    def test_oauth_callback_does_not_relay_if_consumed_flow_has_different_owner(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_flow_manager.get_flow.return_value = _layer_b_flow()
        consumed = _layer_b_flow()
        consumed.user_id = OTHER_USER_ID
        mock_flow_manager.consume_flow = AsyncMock(return_value=consumed)

        response = client.get(
            "/mcp/git%0D%0Ahub/oauth/callback?error=access_denied&state=valid-state", follow_redirects=False
        )

        assert response.status_code == 307
        assert response.headers["location"] == (
            f"{settings.registry_client_url}/oauth-callback?type=error&serverPath=git%0D%0Ahub&error=account_mismatch"
        )
        _assert_mismatch_warning(caplog, "git%0D%0Ahub")
        mock_flow_manager.consume_flow.assert_awaited_once_with(TEST_FLOW_ID, "valid-state")
        mock_flow_manager.fail_flow.assert_not_awaited()

    @pytest.mark.parametrize(
        "callback_query",
        [
            "error=access_denied&state=forged-state",
            "state=forged-state",
        ],
    )
    def test_oauth_callback_does_not_relay_error_for_state_mismatch(self, client, callback_query):
        mock_flow_manager.get_flow.return_value = _layer_b_flow(state="expected-state")

        response = client.get(f"/mcp/github/oauth/callback?{callback_query}", follow_redirects=False)

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert not response.headers["location"].startswith("http://localhost:33418/cb")
        mock_flow_manager.fail_flow.assert_not_called()

    def test_oauth_callback_does_not_relay_complete_failure_for_state_mismatch(self, client):
        mock_flow_manager.get_flow.return_value = _layer_b_flow(state="expected-state")
        mock_oauth_service.complete_oauth_flow.return_value = (False, "Invalid state parameter")

        response = client.get(
            "/mcp/github/oauth/callback?code=code-1&state=forged-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert not response.headers["location"].startswith("http://localhost:33418/cb")
        mock_flow_manager.fail_flow.assert_not_called()

    def test_oauth_callback_complete_failure_without_layer_b_context_keeps_page_redirect(self, client):
        flow = _layer_a_flow()
        mock_flow_manager.get_flow.return_value = flow
        mock_oauth_service.complete_oauth_flow.return_value = (False, "upstream_failed")

        response = client.get(
            "/mcp/test_server/oauth/callback?code=code-1&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert "error=upstream_failed" in response.headers["location"]
        mock_flow_manager.fail_flow.assert_called_once_with(TEST_FLOW_ID, "upstream_failed")

    def test_oauth_callback_unexpected_exception_keeps_page_redirect(self, client):
        mock_flow_manager.decode_state = Mock(side_effect=RuntimeError("unexpected"))

        response = client.get(
            "/mcp/test_server/oauth/callback?code=code-1&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert "error=callback_failed" in response.headers["location"]

    def test_oauth_callback_invalid_state_format(self, client):
        """Test OAuth callback with invalid state format"""
        # Mock decode_state to raise ValueError - note: decode_state is NOT async in the actual code
        mock_flow_manager.decode_state = Mock(side_effect=ValueError("Invalid state format"))
        response = client.get(
            "/mcp/test_server/oauth/callback?code=auth_code&state=invalid_state", follow_redirects=False
        )

        assert response.status_code == 307
        assert "oauth-callback?type=error" in response.headers["location"]
        assert "serverPath=test_server" in response.headers["location"]
        assert "error=invalid_state_format" in response.headers["location"]
        mock_flow_manager.get_flow.assert_not_awaited()

    def test_oauth_callback_already_completed(self, client: TestClient) -> None:
        flow = _layer_a_flow()
        flow.status = OAuthFlowStatus.COMPLETED
        mock_flow_manager.get_flow.return_value = flow

        response = client.get(
            "/mcp/test_server/oauth/callback?code=auth_code&state=valid-state",
            follow_redirects=False,
        )

        mock_oauth_service.complete_oauth_flow.assert_not_awaited()
        assert response.status_code == 307
        assert "oauth-callback?type=success" in response.headers["location"]
        assert "serverPath=test_server" in response.headers["location"]

    def test_completed_device_callback_repairs_device_state_without_reexchange(self, client):
        """A retry must finalize device state if the first callback completed before Redis failed."""
        mock_flow = _layer_a_flow()
        mock_flow.status = OAuthFlowStatus.COMPLETED
        mock_flow.metadata.device_code = "device-1"
        mock_flow_manager.get_flow.return_value = mock_flow
        mock_oauth_state_store.get_device_code.return_value = {
            "status": "pending",
            "user_id": TEST_USER_ID,
            "client_id": "claude",
            "server_path": "github",
        }

        response = client.get(
            "/mcp/github/oauth/callback?code=GHCODE&state=valid-state",
            follow_redirects=False,
        )

        assert response.status_code == 307
        assert "oauth-callback?type=success" in response.headers["location"]
        mock_oauth_service.complete_oauth_flow.assert_not_awaited()
        mock_oauth_state_store.update_device_code.assert_awaited_once_with(
            "device-1",
            {
                "status": "approved",
                "user_id": TEST_USER_ID,
                "client_id": "claude",
                "server_path": "github",
            },
        )

    def test_delete_own_oauth_tokens_without_view(self, client: TestClient) -> None:
        mock_container.acl_service.check_user_permission.side_effect = HTTPException(403, "VIEW denied")

        response = client.delete(f"/mcp/oauth/token/{TEST_SERVER_ID}")

        assert response.status_code == 200
        response_data = response.json()
        assert response_data["success"]
        assert response_data["serverId"] == TEST_SERVER_ID
        assert response_data["userId"] == TEST_USER_ID
        assert "oauth delete successfully" in response_data["message"]
        mock_container.acl_service.check_user_permission.assert_not_called()
        mock_container.token_service.delete_oauth_tokens.assert_awaited_once_with(TEST_USER_ID, "test_server")

    def test_delete_oauth_tokens_failure(self, client):
        """Test failed deletion of OAuth tokens"""

        mock_mcp_service.connection_service.disconnect_user_connection = AsyncMock(return_value=False)
        mock_container.token_service.delete_oauth_tokens = AsyncMock(return_value=False)

        response = client.delete(f"/mcp/oauth/token/{TEST_SERVER_ID}")

        assert response.status_code == 200  # Note: The endpoint returns 200 even when delete returns False
        response_data = response.json()
        assert not response_data["success"]
        assert response_data["serverId"] == TEST_SERVER_ID
        assert response_data["userId"] == TEST_USER_ID
        assert "oauth delete failed" in response_data["message"]


class TestClientBrandingFromMeta:
    """AS-1914: the branding helper replaced the old elicitation-complete notifier. It must keep the
    exact return contract and tolerate pre-deploy flow metadata that still carries the dropped flag."""

    def test_returns_none_when_meta_is_falsy(self):
        assert _client_branding_from_meta(None) is None
        assert _client_branding_from_meta({}) is None

    def test_returns_none_without_elicitation_id(self):
        assert _client_branding_from_meta({"client_branding": ClientBranding.VSCODE}) is None

    def test_returns_branding_with_elicitation_id(self):
        meta = {"elicitation_id": "e-1", "client_branding": ClientBranding.VSCODE}
        assert _client_branding_from_meta(meta) == ClientBranding.VSCODE

    def test_accepts_pre_deploy_meta_with_dropped_notify_flag(self):
        """Flow metadata written before the deploy still carries the removed notification flag; the
        helper must ignore the extra key, not choke on it."""
        meta = {
            "elicitation_id": "e-1",
            "client_branding": ClientBranding.CURSOR,
            "notify_elicitation_complete": True,
        }
        assert _client_branding_from_meta(meta) == ClientBranding.CURSOR


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
