from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.staticfiles import StaticFiles

from .constants import OPENAPI_SESSION_COOKIE_SCHEME
from .core.config import settings
from .core.cookies import SESSION_COOKIE_NAME
from .core.exception_handler import register_validation_exception_handler
from .mcpgw.core.client_info_store import ClientInfoCaptureMiddleware, ClientInfoStore
from .mcpgw.core.protocol_gate import ModernProtocolGate
from .mcpgw.server import build_transport_security_settings
from .middleware import CSRFMiddleware, ScopePermissionMiddleware, UnifiedAuthMiddleware
from .routers import register_routers

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

    from .container import RegistryContainer
    from .mcpgw.core.types import McpAppContext

logger = logging.getLogger(__name__)

OPENAPI_TAGS = [
    {"name": "Authentication", "description": "OAuth2 and session-based authentication endpoints"},
    {
        "name": "Server Management",
        "description": "MCP server registration and management. Requires JWT Bearer token authentication.",
    },
    {
        "name": "A2A Agent Management V1",
        "description": "A2A agent registration and management API v1. Requires JWT Bearer token authentication.",
    },
    {
        "name": "Management API",
        "description": "IAM and user management operations. Requires JWT Bearer token with admin permissions.",
    },
    {
        "name": "Semantic Search",
        "description": "Vector-based semantic search for agents. Requires JWT Bearer token authentication.",
    },
    {
        "name": "Skills Sync",
        "description": "Bearer-authenticated skill metadata and content sync endpoints.",
    },
]


def create_app(
    *,
    lifespan,
    gateway_mcp_app: MCPServer[McpAppContext],
    container_provider: Callable[[], RegistryContainer | None],
) -> FastAPI:
    """Create and configure the FastAPI application."""
    app_version = settings.build_version or "0.0.0"
    app = FastAPI(
        title="MCP Gateway Registry",
        description="A registry and management system for Model Context Protocol (MCP) servers",
        version=app_version,
        lifespan=lifespan,
        swagger_ui_parameters={"persistAuthorization": True},
        generate_unique_id_function=lambda route: f"{route.tags[0]}-{route.name}" if route.tags else route.name,
        openapi_tags=OPENAPI_TAGS,
    )

    register_validation_exception_handler(app)
    _configure_middleware(app)
    _mount_static_files(app)

    # MCP app must be mounted before including any FastAPI router. This is so that requests to
    # `/proxy/mcpgw/mcp` will be routed to the MCP app instead of `proxy_router`, which has a catch-all route.
    # The capture middleware persists each `initialize`'s client info to Redis for the stateless gateway.
    def _client_info_store() -> ClientInfoStore | None:
        container = container_provider()
        return container.client_info_store if container is not None else None

    # Transport settings moved off the v2 server constructor onto streamable_http_app(...). Keep
    # json_response=False so downstream progress/log/list-changed notifications ride the POST's own SSE
    # stream (the JSON path drops them). The ModernProtocolGate is outermost so a rejected 2026-07-28
    # request is never captured; it applies only to /proxy/mcpgw.
    streamable_app = gateway_mcp_app.streamable_http_app(
        stateless_http=True,
        json_response=False,
        transport_security=build_transport_security_settings(),
    )
    mcp_asgi_app = ModernProtocolGate(
        ClientInfoCaptureMiddleware(streamable_app, _client_info_store),
        lambda: settings.mcpgw_modern_protocol_enabled,
    )
    app.mount("/proxy/mcpgw", mcp_asgi_app)
    register_routers(app)
    app.openapi = _customize_openapi(app)  # type: ignore[method-assign]  # FastAPI recommendation

    return app


def _configure_middleware(app: FastAPI) -> None:
    app.add_middleware(ScopePermissionMiddleware)
    app.add_middleware(UnifiedAuthMiddleware)
    app.add_middleware(CSRFMiddleware)

    # CORSMiddleware should be added late so that it executes first on incoming requests.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.registry_client_origin],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
    )


def _mount_static_files(app: FastAPI) -> None:
    if hasattr(settings, "static_dir") and Path(settings.static_dir).exists():
        app.mount("/static", StaticFiles(directory=settings.static_dir), name="static")
        logger.info("Static files mounted from %s", settings.static_dir)
    else:
        logger.warning("Static files directory not found, skipping static files mount")


def _customize_openapi(app: FastAPI):
    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema

        openapi_schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
            tags=app.openapi_tags,
        )

        openapi_schema["components"]["securitySchemes"] = {
            OPENAPI_SESSION_COOKIE_SCHEME: {
                "type": "apiKey",
                "in": "cookie",
                "name": SESSION_COOKIE_NAME,
            },
            "Bearer": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT",
                "description": "JWT Bearer token obtained from the configured OAuth2 provider. "
                "Include in Authorization header as: `Authorization: Bearer <token>`",
            },
        }

        for path, path_item in openapi_schema["paths"].items():
            if path.startswith("/api/auth/") or path == "/health" or path.startswith("/.well-known/"):
                continue

            for method in path_item:
                if method in ["get", "post", "put", "delete", "patch"] and "security" not in path_item[method]:
                    path_item[method]["security"] = [{"Bearer": []}]

        app.openapi_schema = openapi_schema
        return app.openapi_schema

    return custom_openapi
