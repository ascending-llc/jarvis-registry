from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient, MockTransport, Response

from registry.api.v1.mcp.oauth_router import router
from registry.app_factory import _configure_middleware
from registry.container import RegistryContainer
from registry.core.config import settings
from registry_pkgs.oauth.schemas import OAuthFlowStatus
from registry_pkgs.oauth.types import ClientBranding
from tests.oauth_callback_support import sign_in

OWNER = "507f1f77bcf86cd799439011"
OTHER_USER = "507f1f77bcf86cd799439012"
SERVER_ID = "507f1f77bcf86cd799439013"


@pytest.fixture
def mock_rbac_for_tests() -> None:
    """Keep real scope checks instead of the suite-wide bypass."""


async def test_gateway_callback_resumes_only_for_initiator(monkeypatch: pytest.MonkeyPatch) -> None:
    container = RegistryContainer(settings, db_client=Mock(), redis_client=FakeAsyncRedis(decode_responses=True))
    exchange = AsyncMock(return_value=Response(200, json={"access_token": "test-token", "token_type": "Bearer"}))
    monkeypatch.setattr("registry_pkgs.oauth.oauth_client.guarded_httpx2_transport", lambda: MockTransport(exchange))
    store = AsyncMock()
    monkeypatch.setattr(container.oauth_service, "_store_login_tokens", store)

    app = FastAPI()
    app.state.container = container
    _configure_middleware(app)
    app.include_router(router, prefix=f"/api/{settings.api_version}")
    callback = str(app.url_path_for("oauth_callback", server_path="demo"))
    page = f"{settings.registry_client_url}/oauth-callback"
    manager = container.flow_state_manager
    flow_id = manager.generate_flow_id(OWNER, SERVER_ID)
    verifier = container.oauth_service.oauth_client.generate_code_verifier()
    metadata = manager.create_flow_metadata(
        server_name="Demo",
        server_path="/demo",
        server_id=SERVER_ID,
        user_id=OWNER,
        authorization_url="https://provider.invalid/authorize",
        code_verifier=verifier,
        oauth_config={"client_id": "demo", "token_url": "https://provider.invalid/token"},
        flow_id=flow_id,
        redirect_uri=f"{settings.registry_url}{callback}",
        state_metadata={"client_branding": ClientBranding.VSCODE},
        endpoint_binding="test-binding",
    )
    async with (
        container.redis_client,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
    ):
        pending = await manager.create_flow(flow_id, SERVER_ID, OWNER, verifier, metadata)
        query = urlencode({"code": "test+code&=", "state": pending.state})
        anonymous = await client.get(f"{callback}?{query}")
        assert anonymous.status_code == 302
        login = urlsplit(anonymous.headers["location"])
        assert login._replace(query="").geturl() == f"{settings.registry_client_url}/login"
        next_path = parse_qs(login.query)["next"][0]
        assert next_path == f"{callback}?{query}"

        sign_in(client, OWNER, "skills-read")
        assert (await client.get(next_path)).status_code == 403
        sign_in(client, OTHER_USER, "user-read")
        denied = await client.get(next_path)
        assert denied.status_code == 307
        assert denied.headers["location"] == f"{page}?type=error&serverPath=demo&error=account_mismatch"
        assert await manager.get_flow(flow_id) == pending
        exchange.assert_not_awaited()
        store.assert_not_awaited()

        sign_in(client, OWNER, "user-read")
        success = await client.get(next_path)
        assert success.status_code == 307
        assert success.headers["location"] == f"{page}?type=success&serverPath=demo&clientBranding=vscode"
        completed = await manager.get_flow(flow_id)
        assert completed is not None and completed.status == OAuthFlowStatus.COMPLETED
        replay = await client.get(next_path)
        assert replay.status_code == 307
        assert replay.headers["location"] == f"{page}?type=success&serverPath=demo"
        exchange.assert_awaited_once()
        form = parse_qs(exchange.await_args.args[0].content.decode())
        assert form["code"] == ["test+code&="]
        assert form["code_verifier"] == [verifier]
        store.assert_awaited_once()
        assert store.await_args.args[:2] == (OWNER, SERVER_ID)
