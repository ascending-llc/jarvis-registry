from collections.abc import Iterator
from unittest.mock import ANY, AsyncMock, Mock, call

import pytest
from beanie import PydanticObjectId
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from registry.api.v1.mcp import connection_router
from registry.auth.dependencies import get_current_user
from registry.deps import get_container
from registry.schemas.acl_schema import ResourcePermissions
from registry.schemas.enums import ConnectionState
from registry.services.access_control_service import ACLService
from registry.services.oauth.mcp_service import MCPService
from registry.services.server_service import ServerServiceV1
from registry_pkgs.models import ResourceType
from registry_pkgs.oauth.errors import OAuthCoordinationError
from registry_pkgs.oauth.oauth_service import MCPOAuthService
from registry_pkgs.oauth.refresh_lock import REFRESH_IN_PROGRESS_MESSAGE
from tests.conftest import make_container_factory

# The status map uses the canonical ObjectId even for uppercase input.
TEST_SERVER_ID = "00000000000000000000000A"
TEST_USER_ID = "000000000000000000000002"
TEST_SERVER_NAME = "test_server"
REINITIALIZE_URL = f"/mcp/{TEST_SERVER_ID}/reinitialize"
STATUS_URL = f"/mcp/connection/status/{TEST_SERVER_ID}"
SERVER_REQUESTS = [("POST", REINITIALIZE_URL), ("GET", STATUS_URL)]
VIEW_ARGS = {
    "user_id": PydanticObjectId(TEST_USER_ID),
    "resource_type": ResourceType.MCPSERVER.value,
    "resource_id": PydanticObjectId(TEST_SERVER_ID),
    "required_permission": "VIEW",
}


class TestConnectionRouter:
    @pytest.fixture
    def client(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
        self.acl = Mock(spec=ACLService)
        self.acl.check_user_permission.return_value = ResourcePermissions(VIEW=True)
        self.oauth = Mock(spec=MCPOAuthService)
        self.servers = Mock(spec=ServerServiceV1)
        self.server = Mock(
            id=PydanticObjectId(TEST_SERVER_ID), serverName=TEST_SERVER_NAME, config={"oauth": {"provider": "github"}}
        )
        self.servers.get_server_by_id.return_value = self.server
        self.get_statuses = AsyncMock()
        monkeypatch.setattr(connection_router, "get_servers_connection_status", self.get_statuses)

        app = FastAPI()
        app.include_router(connection_router.router)
        app.dependency_overrides[get_current_user] = lambda: {"user_id": TEST_USER_ID}
        app.dependency_overrides[get_container] = make_container_factory(
            acl_service=self.acl,
            server_service=self.servers,
            mcp_service=MCPService(oauth_service=self.oauth),
            status_resolver=Mock(),
        )
        with TestClient(app) as client:
            yield client

    def _assert_no_server_work(self) -> None:
        self.servers.get_server_by_id.assert_not_called()
        self.oauth.initiate_oauth_flow.assert_not_called()
        self.oauth.validate_and_refresh_tokens.assert_not_called()
        self.oauth.handle_reinitialize_auth.assert_not_called()
        self.get_statuses.assert_not_called()

    @pytest.mark.parametrize(("method", "url"), SERVER_REQUESTS)
    def test_invalid_server_id_skips_acl(self, client: TestClient, method: str, url: str) -> None:
        response = client.request(method, url.replace(TEST_SERVER_ID, "invalid-id"))

        assert response.status_code == 404
        assert response.json() == {"detail": "Server not found"}
        self.acl.check_user_permission.assert_not_called()
        self._assert_no_server_work()

    @pytest.mark.parametrize(("method", "url"), SERVER_REQUESTS)
    @pytest.mark.parametrize(("status_code", "detail"), [(403, "VIEW denied"), (503, "ACL unavailable")])
    def test_acl_error_stops_request(
        self, client: TestClient, method: str, url: str, status_code: int, detail: str
    ) -> None:
        self.acl.check_user_permission.side_effect = HTTPException(status_code, detail)

        response = client.request(method, url)

        assert response.status_code == status_code
        assert response.json() == {"detail": detail}
        self.acl.check_user_permission.assert_awaited_once_with(**VIEW_ARGS)
        self._assert_no_server_work()

    @pytest.mark.parametrize(("method", "url"), SERVER_REQUESTS)
    def test_server_not_found_after_view_granted(self, client: TestClient, method: str, url: str) -> None:
        self.servers.get_server_by_id.return_value = None

        response = client.request(method, url)

        assert response.status_code == 404
        assert response.json() == {"detail": "Server not found"}
        self.acl.check_user_permission.assert_awaited_once_with(**VIEW_ARGS)
        self.servers.get_server_by_id.assert_awaited_once_with(TEST_SERVER_ID)
        self.oauth.handle_reinitialize_auth.assert_not_awaited()
        self.get_statuses.assert_not_awaited()

    @pytest.mark.parametrize(
        ("needs_connection", "payload"),
        [(True, {"status": "success"}), (False, {"success": True, "oauth_required": True})],
    )
    def test_reinitialize_server_success(
        self, client: TestClient, needs_connection: bool, payload: dict[str, bool | str]
    ) -> None:
        self.oauth.handle_reinitialize_auth.return_value = (needs_connection, payload)

        response = client.post(REINITIALIZE_URL)

        assert response.status_code == 200
        assert response.json() == payload
        self.acl.check_user_permission.assert_awaited_once_with(**VIEW_ARGS)
        self.servers.get_server_by_id.assert_awaited_once_with(TEST_SERVER_ID)
        self.oauth.handle_reinitialize_auth.assert_awaited_once_with(user_id=TEST_USER_ID, server=self.server)

    def test_reinitialize_server_missing_config(self, client: TestClient) -> None:
        self.server.config = None

        response = client.post(REINITIALIZE_URL)

        assert response.status_code == 404
        assert response.json() == {"detail": "Server config not found"}
        self.acl.check_user_permission.assert_awaited_once_with(**VIEW_ARGS)
        self.oauth.handle_reinitialize_auth.assert_not_awaited()

    def test_reinitialize_server_oauth_failure(self, client: TestClient) -> None:
        self.oauth.handle_reinitialize_auth.side_effect = RuntimeError("OAuth error")

        response = client.post(REINITIALIZE_URL)

        assert response.status_code == 500
        assert response.json() == {"detail": "Internal server error"}
        self.acl.check_user_permission.assert_awaited_once_with(**VIEW_ARGS)

    def test_reinitialize_server_coordination_error_is_retryable(self, client: TestClient) -> None:
        self.oauth.handle_reinitialize_auth.side_effect = OAuthCoordinationError(REFRESH_IN_PROGRESS_MESSAGE)

        response = client.post(REINITIALIZE_URL)

        assert response.status_code == 503
        assert response.json() == {"detail": REFRESH_IN_PROGRESS_MESSAGE}
        self.acl.check_user_permission.assert_awaited_once_with(**VIEW_ARGS)

    def test_get_server_connection_status_rechecks_view_on_each_poll(self, client: TestClient) -> None:
        self.get_statuses.return_value = {
            str(self.server.id): {"connection_state": ConnectionState.CONNECTED, "requires_oauth": True}
        }

        response = client.get(STATUS_URL)

        assert response.status_code == 200
        assert response.json() == {
            "success": True,
            "serverName": TEST_SERVER_NAME,
            "serverId": TEST_SERVER_ID,
            "connectionState": ConnectionState.CONNECTED,
            "requiresOAuth": True,
        }
        self.acl.check_user_permission.assert_awaited_once_with(**VIEW_ARGS)
        self.servers.get_server_by_id.assert_awaited_once_with(TEST_SERVER_ID)
        self.get_statuses.assert_awaited_once_with(
            user_id=TEST_USER_ID,
            servers=[self.server],
            mcp_service=ANY,
            status_resolver=ANY,
        )

        self.acl.check_user_permission.side_effect = HTTPException(403, "VIEW revoked")
        response = client.get(STATUS_URL)

        assert response.status_code == 403
        assert response.json() == {"detail": "VIEW revoked"}
        assert self.acl.check_user_permission.await_args_list == [call(**VIEW_ARGS)] * 2
        self.servers.get_server_by_id.assert_awaited_once_with(TEST_SERVER_ID)
        self.get_statuses.assert_awaited_once()

    def test_get_server_connection_status_failure(self, client: TestClient) -> None:
        self.get_statuses.side_effect = RuntimeError("Status error")

        response = client.get(STATUS_URL)

        assert response.status_code == 500
        assert response.json() == {"detail": f"Failed to get connection status for {TEST_SERVER_ID}"}
        self.acl.check_user_permission.assert_awaited_once_with(**VIEW_ARGS)

    def test_get_all_connection_status_success(self, client: TestClient) -> None:
        self.servers.list_servers.return_value = ([self.server], 1)
        statuses = {TEST_SERVER_ID: {"connection_state": ConnectionState.CONNECTED, "requires_oauth": True}}
        self.get_statuses.return_value = statuses

        response = client.get("/mcp/connection/status")

        assert response.status_code == 200
        assert response.json() == {"success": True, "connectionStatus": statuses}
        assert self.servers.list_servers.await_args.kwargs["enabled_only"] is True

    def test_get_all_connection_status_empty(self, client: TestClient) -> None:
        self.servers.list_servers.return_value = ([], 0)
        self.get_statuses.return_value = {}

        response = client.get("/mcp/connection/status")

        assert response.status_code == 200
        assert response.json() == {"success": True, "connectionStatus": {}}

    def test_get_all_connection_status_failure(self, client: TestClient) -> None:
        self.servers.list_servers.side_effect = RuntimeError("Database error")

        response = client.get("/mcp/connection/status")

        assert response.status_code == 500
        assert response.json() == {"detail": "Failed to get connection status"}

    @pytest.mark.parametrize("has_tokens", [True, False])
    def test_check_auth_values(self, client: TestClient, has_tokens: bool) -> None:
        self.oauth.get_tokens.return_value = Mock() if has_tokens else None

        response = client.get(f"/mcp/{TEST_SERVER_NAME}/auth-values")

        assert response.status_code == 200
        assert response.json() == {
            "success": True,
            "server_name": TEST_SERVER_NAME,
            "auth_value_flags": {"oauth_tokens": has_tokens},
        }

    def test_check_auth_values_failure(self, client: TestClient) -> None:
        self.oauth.get_tokens.side_effect = RuntimeError("Token error")

        response = client.get(f"/mcp/{TEST_SERVER_NAME}/auth-values")

        assert response.status_code == 500
        assert response.json() == {"detail": f"Failed to check auth values for {TEST_SERVER_NAME}"}
