import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse

from registry_pkgs.oauth.errors import OAuthCoordinationError

from ....auth.dependencies import CurrentUser
from ....deps import get_acl_service, get_mcp_service, get_server_service, get_status_resolver
from ....schemas.common_api_schemas import (
    ConnectionStatusMapResponse,
    ServerConnectionStatusResponse,
)
from ....services.access_control_service import ACLService
from ....services.oauth.connection_status_service import get_servers_connection_status
from ....services.oauth.mcp_service import MCPService
from ....services.oauth.status_resolver import ConnectionStatusResolver
from ....services.server_access import get_viewable_server
from ....services.server_service import ServerServiceV1

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/mcp", tags=["connection"])


@router.post("/{server_id}/reinitialize")
async def reinitialize_server(
    server_id: str,
    current_user: CurrentUser,
    acl_service: ACLService = Depends(get_acl_service),
    mcp_service: MCPService = Depends(get_mcp_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
) -> JSONResponse:
    """Check the caller's credentials, refreshing them or indicating that OAuth is required."""
    try:
        user_id = current_user.get("user_id")
        server = await get_viewable_server(
            server_id=server_id,
            user_id=user_id,
            acl_service=acl_service,
            server_service=server_service,
        )
        if not server.config:
            logger.info(f"[Reinitialize] Server {server_id} config not found")
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server config not found")

        _needs_connection, response_data = await mcp_service.oauth_service.handle_reinitialize_auth(
            user_id=user_id, server=server
        )

        return JSONResponse(status_code=status.HTTP_200_OK, content=response_data)

    except HTTPException:
        raise
    except OAuthCoordinationError as e:
        # Transient (refresh in progress, Redis unavailable, write conflict): the client should retry.
        logger.warning(f"[Reinitialize] Coordination failure for {server_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e)) from e
    except Exception as e:
        logger.error(f"[Reinitialize] Unexpected error for {server_id}: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error")


@router.get(
    "/connection/status", response_model=ConnectionStatusMapResponse, response_model_by_alias=True, deprecated=True
)
async def get_all_connection_status(
    current_user: CurrentUser,
    mcp_service: MCPService = Depends(get_mcp_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
    status_resolver: ConnectionStatusResolver = Depends(get_status_resolver),
) -> ConnectionStatusMapResponse:
    """
    Get connection status for all MCP servers

    Returns comprehensive connection status for all configured servers.

    Notes: GET /connection/status (TypeScript reference)
    """
    try:
        user_id = current_user.get("user_id")
        logger.debug(f"Fetching connection status for all servers (user: {user_id})")

        # Get all enabled servers
        all_services, _ = await server_service.list_servers(per_page=1000, enabled_only=True)
        logger.info(f"Found {len(all_services)} servers")

        connection_status = await get_servers_connection_status(
            user_id=user_id,
            servers=all_services,
            mcp_service=mcp_service,
            status_resolver=status_resolver,
        )
        return ConnectionStatusMapResponse(success=True, connectionStatus=connection_status)

    except Exception as e:
        logger.error(f"Failed to get connection status: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to get connection status")


@router.get(
    "/connection/status/{server_id}", response_model=ServerConnectionStatusResponse, response_model_by_alias=True
)
async def get_server_connection_status(
    server_id: str,
    current_user: CurrentUser,
    acl_service: ACLService = Depends(get_acl_service),
    mcp_service: MCPService = Depends(get_mcp_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
    status_resolver: ConnectionStatusResolver = Depends(get_status_resolver),
) -> ServerConnectionStatusResponse:
    """
    Get connection status for a specific MCP server by server ID

    Returns detailed connection status including state, OAuth requirement, and details.
    Uses the same logic as /connection/status to ensure consistency.
    """
    try:
        user_id = current_user.get("user_id")
        server = await get_viewable_server(
            server_id=server_id,
            user_id=user_id,
            acl_service=acl_service,
            server_service=server_service,
        )

        statuses = await get_servers_connection_status(
            user_id=user_id,
            servers=[server],
            mcp_service=mcp_service,
            status_resolver=status_resolver,
        )
        server_status = statuses[str(server.id)]
        return ServerConnectionStatusResponse(
            success=True,
            serverName=server.serverName,
            connectionState=server_status["connection_state"],
            requiresOAuth=server_status["requires_oauth"],
            serverId=server_id,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get status for {server_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to get connection status for {server_id}"
        )


@DeprecationWarning
@router.get("/{server_name}/auth-values")
async def check_auth_values(
    server_name: str, current_user: CurrentUser, mcp_service: MCPService = Depends(get_mcp_service)
) -> dict[str, Any]:
    """
    Check which authentication values are set for an MCP server

    Returns boolean flags indicating which auth variables have values set,
    without exposing the actual credential values.

    Notes: GET /:serverName/auth-values (TypeScript reference)

    Security: Only returns boolean flags, never actual credential values
    """
    try:
        user_id = current_user.get("user_id")
        logger.debug(f"Checking auth values for {server_name} (user: {user_id})")

        # Check if OAuth tokens exist
        tokens = await mcp_service.oauth_service.get_tokens(user_id, server_name)

        auth_value_flags = {"oauth_tokens": tokens is not None}

        # TODO: Check custom user vars from config if needed
        # For now, just return OAuth token status
        return {"success": True, "server_name": server_name, "auth_value_flags": auth_value_flags}

    except Exception as e:
        logger.error(f"Failed to check auth values for {server_name}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to check auth values for {server_name}"
        )
