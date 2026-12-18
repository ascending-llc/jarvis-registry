"""Unit tests for Auth Server response headers, telemetry and lifespan wiring."""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response

from auth_server.deps import get_pending_consent_store
from auth_server.server import _initialize_telemetry, api_prefix, lifespan


def _assert_security_headers(response: Response) -> None:
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


@pytest.mark.unit
class TestSecurityHeaders:
    @pytest.mark.parametrize(
        ("path", "status_code", "content_type"),
        [
            (f"{api_prefix}/oauth2/consent", 400, "text/html"),
            (f"{api_prefix}/oauth2/redirect-error-consent", 400, "text/html"),
            (f"{api_prefix}/oauth2/device/verify", 200, "text/html"),
            ("/health", 200, "application/json"),
            ("/missing", 404, "application/json"),
        ],
    )
    def test_responses(self, auth_server_app: FastAPI, path: str, status_code: int, content_type: str) -> None:
        response = TestClient(auth_server_app).get(path)

        assert response.status_code == status_code
        assert response.headers["content-type"].startswith(content_type)
        _assert_security_headers(response)

    def test_cors_preflight(self, auth_server_app: FastAPI) -> None:
        response = TestClient(auth_server_app).options(
            "/health",
            headers={"Origin": "https://client.example", "Access-Control-Request-Method": "GET"},
        )

        assert "GET" in response.headers["Access-Control-Allow-Methods"]
        _assert_security_headers(response)

    def test_unhandled_error(self, auth_server_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
        def unavailable_store() -> None:
            raise RuntimeError("store unavailable")

        monkeypatch.setitem(auth_server_app.dependency_overrides, get_pending_consent_store, unavailable_store)
        client = TestClient(auth_server_app, raise_server_exceptions=False)
        response = client.get(f"{api_prefix}/oauth2/consent")

        assert response.status_code == 500
        assert response.text == "Internal Server Error"
        _assert_security_headers(response)


@pytest.mark.unit
class TestInitializeTelemetry:
    """Verify _initialize_telemetry() wires up metrics and structured logging, best-effort."""

    def test_calls_setup_metrics_and_structured_logging(self):
        with (
            patch("auth_server.server.setup_metrics") as mock_setup_metrics,
            patch("auth_server.server.configure_structured_logging") as mock_configure_logging,
        ):
            _initialize_telemetry()

        mock_setup_metrics.assert_called_once()
        mock_configure_logging.assert_called_once()

    def test_setup_metrics_failure_does_not_raise(self):
        with (
            patch("auth_server.server.setup_metrics", side_effect=RuntimeError("boom")),
            patch("auth_server.server.configure_structured_logging"),
        ):
            _initialize_telemetry()

    def test_structured_logging_failure_does_not_raise(self):
        with (
            patch("auth_server.server.setup_metrics"),
            patch("auth_server.server.configure_structured_logging", side_effect=RuntimeError("boom")),
        ):
            _initialize_telemetry()


@pytest.mark.unit
class TestLifespanTelemetryShutdown:
    """Verify _shutdown_telemetry_safe() is called on all lifespan exit paths."""

    @pytest.fixture(autouse=True)
    def mock_auth_container(self):
        container = Mock()
        container.aclose = AsyncMock()
        with patch("auth_server.server.AuthContainer", return_value=container) as mock_cls:
            yield mock_cls

    @pytest.mark.asyncio
    async def test_normal_exit_releases_resources(self, mock_redis_client: Mock) -> None:
        test_app = FastAPI()

        with (
            patch("auth_server.server.create_async_redis_client", return_value=mock_redis_client) as create_redis,
            patch("auth_server.server.close_async_redis_client") as close_redis,
            patch("auth_server.server.close_mongodb") as close_mongo,
            patch("auth_server.server._shutdown_telemetry_safe") as mock_shutdown,
        ):
            async with lifespan(test_app):
                container = test_app.state.container

        create_redis.assert_awaited_once()
        close_redis.assert_awaited_once_with(mock_redis_client)
        close_mongo.assert_awaited_once_with()
        container.aclose.assert_awaited_once_with()
        assert not hasattr(test_app.state, "container")
        mock_shutdown.assert_called_once()

    async def test_cancelled_redis_startup_closes_mongo(self) -> None:
        with (
            patch("auth_server.server.create_async_redis_client", side_effect=asyncio.CancelledError),
            patch("auth_server.server.close_mongodb") as close_mongo,
            patch("auth_server.server.close_async_redis_client") as close_redis,
            pytest.raises(asyncio.CancelledError),
        ):
            async with lifespan(FastAPI()):
                pytest.fail("startup was cancelled")

        close_redis.assert_not_awaited()
        close_mongo.assert_awaited_once_with()

    async def test_failed_container_startup_releases_redis_and_mongo(self, mock_redis_client: Mock) -> None:
        with (
            patch("auth_server.server.AuthContainer", side_effect=ValueError("invalid auth config")),
            patch("auth_server.server.close_async_redis_client") as close_redis,
            patch("auth_server.server.close_mongodb") as close_mongo,
            pytest.raises(ValueError, match="invalid auth config"),
        ):
            async with lifespan(FastAPI()):
                pytest.fail("container construction failed")

        close_redis.assert_awaited_once_with(mock_redis_client)
        close_mongo.assert_awaited_once_with()

    async def test_cancelled_identity_client_close_still_releases_infrastructure(self, mock_redis_client: Mock) -> None:
        test_app = FastAPI()
        with (
            patch("auth_server.server.close_async_redis_client") as close_redis,
            patch("auth_server.server.close_mongodb") as close_mongo,
            pytest.raises(asyncio.CancelledError),
        ):
            async with lifespan(test_app):
                test_app.state.container.aclose.side_effect = asyncio.CancelledError

        assert not hasattr(test_app.state, "container")
        close_redis.assert_awaited_once_with(mock_redis_client)
        close_mongo.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_startup_failure_calls_shutdown_telemetry(self):
        test_app = FastAPI()

        with (
            patch("auth_server.server.init_mongodb", new=AsyncMock(side_effect=RuntimeError("db down"))),
            patch("auth_server.server._shutdown_telemetry_safe") as mock_shutdown,
        ):
            with pytest.raises(RuntimeError, match="db down"):
                async with lifespan(test_app):
                    pass

            mock_shutdown.assert_called_once()

    @pytest.mark.asyncio
    async def test_shutdown_error_does_not_mask_telemetry_shutdown(self):
        test_app = FastAPI()

        with (
            patch("auth_server.server.close_async_redis_client", side_effect=RuntimeError("shutdown boom")),
            patch("auth_server.server.close_mongodb") as close_mongo,
            patch("auth_server.server._shutdown_telemetry_safe") as mock_shutdown,
        ):
            async with lifespan(test_app):
                pass

            mock_shutdown.assert_called()
            close_mongo.assert_awaited_once_with()
