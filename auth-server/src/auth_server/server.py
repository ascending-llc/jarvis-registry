"""
Jarvis Auth Server: OAuth2/OIDC authentication against Microsoft Entra ID and Google.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from starlette.middleware.base import RequestResponseEndpoint

# Import database utilities
from registry_pkgs.core.structured_logging import configure_structured_logging
from registry_pkgs.database.mongodb import MongoDB, close_mongodb, init_mongodb
from registry_pkgs.database.redis_client import close_async_redis_client, create_async_redis_client
from registry_pkgs.telemetry import setup_metrics, shutdown_telemetry

from .container import AuthContainer
from .core.config import settings

# Import consolidated OAuth routes (device flow + auth code PKCE)
from .routes.oauth_flow import router as oauth_flow_router

# Import .well-known routes
from .routes.well_known import router as well_known_router

# Configure logging
settings.configure_logging("auth_server")

logger = logging.getLogger(__name__)

# Configuration for token generation (from settings)
JWT_ISSUER = settings.jwt_issuer
JWT_SELF_SIGNED_KID = settings.jwt_self_signed_kid
MAX_TOKEN_LIFETIME_HOURS = settings.max_token_lifetime_hours
DEFAULT_TOKEN_LIFETIME_HOURS = settings.default_token_lifetime_hours

FRAME_ANCESTORS_POLICY = "frame-ancestors 'none'"
X_FRAME_OPTIONS = "DENY"
X_CONTENT_TYPE_OPTIONS = "nosniff"
REFERRER_POLICY = "strict-origin-when-cross-origin"
SECURITY_HEADERS = {
    "Content-Security-Policy": FRAME_ANCESTORS_POLICY,
    "X-Frame-Options": X_FRAME_OPTIONS,
    "X-Content-Type-Options": X_CONTENT_TYPE_OPTIONS,
    "Referrer-Policy": REFERRER_POLICY,
}


def _initialize_telemetry() -> None:
    """Best-effort telemetry setup that should not block the application from starting."""
    logger.info("🔭 Initializing Telemetry...")
    try:
        setup_metrics("auth-server", settings.telemetry_config)
    except Exception as exc:
        logger.warning(f"Failed to initialize metrics: {exc}")
    try:
        configure_structured_logging(
            "auth_server",
            "registry_pkgs",
            service_name="auth-server",
            service_version=settings.telemetry_config.build_version,
        )
    except Exception as exc:
        logger.warning(f"Failed to configure structured logging: {exc}")


def _shutdown_telemetry_safe() -> None:
    """Best-effort telemetry shutdown that never raises."""
    try:
        shutdown_telemetry()
    except Exception as exc:
        logger.warning(f"Failed to shutdown telemetry: {exc}")


async def _close_container(app: FastAPI, container: AuthContainer) -> None:
    try:
        await container.aclose()
    finally:
        del app.state.container


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Own the auth-server container and release acquired clients on every exit path."""
    logging.getLogger().setLevel(logging.WARNING)
    resources = AsyncExitStack()
    try:
        try:
            _initialize_telemetry()
            if MongoDB.client is None:
                resources.push_async_callback(close_mongodb)
            await init_mongodb(settings.mongo_config)

            redis_client = await create_async_redis_client(settings.redis_config)
            resources.push_async_callback(close_async_redis_client, redis_client)
            container = AuthContainer(settings=settings, redis_client=redis_client)
            app.state.container = container
            resources.push_async_callback(_close_container, app, container)
            logger.info("Auth server initialized successfully")
        except Exception:
            logger.exception("Failed to initialize auth server")
            raise
        yield
    finally:
        try:
            await resources.aclose()
        except Exception:
            logger.exception("Error during auth-server shutdown")
        finally:
            _shutdown_telemetry_safe()


# Create FastAPI app
api_prefix = settings.auth_server_api_prefix.rstrip("/") if settings.auth_server_api_prefix else ""
logger.info(f"Auth server API prefix: '{api_prefix}'")

app = FastAPI(
    title="Jarvis Auth Server",
    description="Authentication server to integrate with Identity Providers like Microsoft Entra ID and Google",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=f"{api_prefix}/docs" if api_prefix else "/docs",
    redoc_url=f"{api_prefix}/redoc" if api_prefix else "/redoc",
    openapi_url=f"{api_prefix}/openapi.json" if api_prefix else "/openapi.json",
)

# Add CORS middleware to support browser-based OAuth clients (like Claude Desktop)
# Parse CORS origins from settings (comma-separated list or "*")
cors_origins_list = (
    [origin.strip() for origin in settings.cors_origins.split(",")] if settings.cors_origins != "*" else ["*"]
)
logger.info(f"CORS origins configured: {cors_origins_list}")

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["WWW-Authenticate", "X-User-Id", "X-Username", "X-Client-Id", "X-Scopes"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
    """Apply baseline security headers, including to responses generated by CORS."""
    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    return response


@app.exception_handler(status.HTTP_500_INTERNAL_SERVER_ERROR)
async def internal_server_error(_request: Request, _exc: Exception) -> Response:
    # Starlette generates unhandled 500 responses outside the user middleware stack.
    return PlainTextResponse(
        "Internal Server Error", status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, headers=SECURITY_HEADERS
    )


# Include .well-known routes at root level (for mcp-remote RFC 8414 compliance)
# mcp-remote strips path when building /.well-known/oauth-authorization-server URL /authorize
app.include_router(well_known_router, prefix="", tags=["well-known-root"])

# Include consolidated OAuth routes with prefix
app.include_router(oauth_flow_router, prefix=api_prefix)


@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {"status": "healthy", "service": "simplified-auth-server"}
