"""
Server Management API Routes V1

RESTful API endpoints for managing MCP servers using MongoDB.
This is a complete rewrite independent of the legacy server_routes.py.
"""

import logging
import math
from typing import Any

from beanie import PydanticObjectId
from fastapi import APIRouter, Depends, HTTPException
from fastapi import status as http_status

from registry_pkgs.core.egress import EgressDeniedError, validate_egress_url
from registry_pkgs.core.exceptions import (
    ConcurrentModificationException,
    CredentialReentryRequiredException,
    EmbeddingReindexInProgressException,
    EndpointChangeForbiddenException,
    FederatedResourceReadOnlyException,
)
from registry_pkgs.database.mongodb import MongoDB
from registry_pkgs.models import PrincipalType, ResourceType
from registry_pkgs.models.enums import RoleBits
from registry_pkgs.oauth.errors import OAuthReAuthRequiredError

from ....auth.dependencies import CurrentUser
from ....core.mcp_client import perform_health_check
from ....core.mcp_config import MCPTransport
from ....core.telemetry_decorators import track_registry_operation
from ....deps import get_acl_service, get_mcp_service, get_server_service, get_status_resolver
from ....schemas.acl_schema import ResourcePermissions
from ....schemas.enums import ConnectionState
from ....schemas.errors import (
    ErrorCode,
    concurrent_modification_error,
    create_error_detail,
    credential_reentry_required_error,
    endpoint_change_forbidden_error,
    federated_resource_read_only_error,
    is_transient_transaction_error,
    reindex_in_progress_error,
)
from ....schemas.server_api_schemas import (
    PaginationMetadata,
    ServerConnectionTestRequest,
    ServerConnectionTestResponse,
    ServerCreateRequest,
    ServerDetailResponse,
    ServerListResponse,
    ServerStatsResponse,
    ServerToggleRequest,
    ServerToolsUpdateRequest,
    ServerUpdateRequest,
    convert_to_detail,
    convert_to_list_item,
)
from ....services.access_control_service import ACLService
from ....services.oauth.connection_status_service import (
    get_servers_connection_status,
    get_single_server_connection_status,
)
from ....services.oauth.mcp_service import MCPService
from ....services.oauth.status_resolver import ConnectionStatusResolver
from ....services.server_service import ServerServiceV1

logger = logging.getLogger(__name__)

router = APIRouter()

_TRANSACTION_CONFLICT_MESSAGE = "The MCP server was modified concurrently; reload and retry"


def get_user_context(user_context: CurrentUser):
    """Extract user context from authentication dependency"""
    return user_context


def _oauth_required_error(exc: OAuthReAuthRequiredError) -> HTTPException:
    """Build the 400 oauth_required response for a per-user missing/unrefreshable OAuth token.

    Must stay 400: the frontend treats any 401 as an expired Jarvis session. The message is
    URL-free; the client starts the OAuth flow itself via /oauth/initiate.
    """
    server_name = exc.server_name or "this server"
    return HTTPException(
        status_code=http_status.HTTP_400_BAD_REQUEST,
        detail=create_error_detail(
            ErrorCode.OAUTH_REQUIRED,
            f"Authorization required: connect your account to '{server_name}' first.",
        ),
    )


def apply_connection_status_to_server(
    server_item, status: dict[str, Any] | None, fallback_requires_oauth: bool = False
) -> None:
    """
    Apply connection status to a server response object.
    """
    if status:
        server_item.connectionState = status.get("connection_state")
        server_item.requiresOauth = status.get("requires_oauth", False)
        server_item.error = status.get("error")
    else:
        # Fallback if status not found
        server_item.connectionState = ConnectionState.ERROR.value
        server_item.requiresOauth = fallback_requires_oauth
        server_item.error = "Connection status not available"


# ==================== Endpoints ====================


@router.get(
    "/servers",
    response_model=ServerListResponse,
    response_model_by_alias=True,  # Use camelCase in API responses
    summary="List Servers",
    description="List all servers with filtering, searching, and pagination. Includes connection status for each server.",
)
@track_registry_operation("list", resource_type="server")
async def list_servers(
    query: str | None = None,
    page: int = 1,
    per_page: int = 20,
    user_context: dict = Depends(get_user_context),
    acl_service: ACLService = Depends(get_acl_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
    mcp_service: MCPService = Depends(get_mcp_service),
    status_resolver: ConnectionStatusResolver = Depends(get_status_resolver),
):
    """
    List servers with optional filtering and pagination.
    Includes connection status (connection_state, requires_oauth, error) for each server.

    Query Parameters:
    - query: Free-text search across server_name, description, tags
    - page: Page number (default: 1, min: 1)
    - per_page: Items per page (default: 20, min: 1, max: 100)
    """
    try:
        user_id = user_context.get("user_id")
        accessible_ids = await acl_service.get_accessible_resource_ids(
            user_id=PydanticObjectId(user_id),
            resource_type=ResourceType.MCPSERVER.value,
        )

        servers, total = await server_service.list_servers(
            query=query,
            enabled_only=False,
            page=page,
            per_page=per_page,
            user_id=None,
            accessible_server_ids=accessible_ids,
        )

        server_items = []
        for server in servers:
            perms = await acl_service.get_user_permissions_for_resource(
                user_id=PydanticObjectId(user_id),
                resource_type=ResourceType.MCPSERVER.value,
                resource_id=server.id,
            )
            server_items.append(convert_to_list_item(server, acl_permission=perms))

        # Get connection status and enrich server items
        try:
            user_id = user_context.get("user_id")
            connection_status = await get_servers_connection_status(
                user_id=user_id,
                servers=servers,
                mcp_service=mcp_service,
                status_resolver=status_resolver,
            )
            # Enrich each server item with connection status
            for server_item in server_items:
                status = connection_status.get(str(server_item.id))
                apply_connection_status_to_server(server_item, status, fallback_requires_oauth=False)

        except Exception as e:
            logger.warning(f"Error getting connection status: {e}", exc_info=True)

        # Calculate pagination metadata
        total_pages = math.ceil(total / per_page) if total > 0 else 0

        return ServerListResponse(
            servers=server_items,
            pagination=PaginationMetadata(
                total=total,
                page=page,
                perPage=per_page,
                totalPages=total_pages,
            ),
        )

    except HTTPException:
        raise
    except RuntimeError as e:
        logger.error(f"ACL lookup failed while listing servers: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=create_error_detail(
                ErrorCode.SERVICE_UNAVAILABLE, "Server listing is temporarily unavailable. Please try again later."
            ),
        ) from e
    except Exception as e:
        logger.error(f"Error listing servers: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error while listing servers"
        )


@router.get(
    "/servers/stats",
    response_model=ServerStatsResponse,
    summary="Get System Statistics",
    description="Get system-wide statistics (Admin only). Includes server, token, and user metrics using MongoDB aggregation pipelines.",
)
@track_registry_operation("read", resource_type="stats")
async def get_server_stats(
    user_context: dict = Depends(get_user_context),
    server_service: ServerServiceV1 = Depends(get_server_service),
):
    """
    Get system-wide statistics.

    **Admin Only Endpoint**

    Returns comprehensive statistics about:
    - Total servers and breakdown by scope, status, and transport
    - Total tokens and breakdown by type, expiry status
    - Active users count
    - Total tools across all servers

    Note: This endpoint uses MongoDB aggregation pipelines and is only
    available when using MongoDB storage backend. File-based storage
    will return a simplified version or 501 Not Implemented.

    Authorization is enforced by ScopePermissionMiddleware based on scopes.yml configuration.
    """
    try:
        # Get statistics from service
        stats = await server_service.get_stats()

        return ServerStatsResponse(
            totalServers=stats["total_servers"],
            serversByTransport=stats["servers_by_transport"],
            totalTokens=stats["total_tokens"],
            tokensByType=stats["tokens_by_type"],
            activeTokens=stats["active_tokens"],
            expiredTokens=stats["expired_tokens"],
            activeUsers=stats["active_users"],
            totalTools=stats["total_tools"],
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting server statistics: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error while getting statistics",
        )


@router.post(
    "/servers/connection",
    response_model=ServerConnectionTestResponse,
    summary="Check MCP Server Connection",
    description="Check connection and handshake to an MCP server URL without creating a server entry. Returns initialization result. Requires `servers-write`.",
)
@track_registry_operation("check", resource_type="connection")
async def check_server_connection(
    data: ServerConnectionTestRequest,
):
    """
    Test connection to an MCP server URL.

    This endpoint allows you to verify connectivity and handshake with an MCP server
    before registering it. It performs an MCP initialization request and returns:
    - Connection success/failure
    - Server name and protocol version (if successful)
    - Response time
    - Server capabilities
    - Error details (if failed)

    **Use this before creating a server to validate the URL and configuration.**
    Requires `servers-write`.
    """
    try:
        # Validate URL
        if not data.url:
            return ServerConnectionTestResponse(
                success=False,
                message="URL is required",
                serverName=None,
                protocolVersion=None,
                responseTimeMs=None,
                capabilities=None,
                error="URL is required",
            )

        await validate_egress_url(data.url)

        # Perform health check
        is_healthy, status_msg, response_time_ms, init_result = await perform_health_check(
            url=data.url,
            transport=data.transport or MCPTransport.STREAMABLE_HTTP,
        )

        if not is_healthy:
            return ServerConnectionTestResponse(
                success=False,
                message=f"Connection failed: {status_msg}",
                serverName=None,
                protocolVersion=None,
                responseTimeMs=response_time_ms,
                capabilities=None,
                error=status_msg,
            )

        # Extract details from init_result
        server_name = None
        protocol_version = None
        capabilities = None

        if init_result:
            if hasattr(init_result, "server_info") and hasattr(init_result.server_info, "name"):
                server_name = init_result.server_info.name
            if hasattr(init_result, "protocol_version"):
                protocol_version = init_result.protocol_version
            if hasattr(init_result, "capabilities"):
                capabilities = init_result.capabilities

        if "initialize requires authentication" in status_msg.lower():
            message = "Connected successfully, initialize requires authentication"
        elif "initialize handshake successful" in status_msg.lower():
            message = "Initialize handshake successful"
            if server_name:
                message = f"Initialize handshake successful - {server_name}"
        else:
            message = f"Successfully connected to {server_name or 'server'}"

        return ServerConnectionTestResponse(
            success=True,
            message=message,
            serverName=server_name,
            protocolVersion=protocol_version,
            responseTimeMs=response_time_ms,
            capabilities=capabilities,
            error=None,
        )

    except EgressDeniedError as e:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except Exception as e:
        logger.error(f"Error testing connection to {data.url}: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error while testing connection",
        )


@router.get(
    "/servers/{server_id}",
    response_model=ServerDetailResponse,
    response_model_by_alias=True,  # Use camelCase in API responses
    summary="Get Server Details",
    description="Get detailed information about a specific server, including connection status",
)
@track_registry_operation("read", resource_type="server")
async def get_server(
    server_id: str,
    user_context: dict = Depends(get_user_context),
    acl_service: ACLService = Depends(get_acl_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
    mcp_service: MCPService = Depends(get_mcp_service),
    status_resolver: ConnectionStatusResolver = Depends(get_status_resolver),
):
    """Get detailed information about a server by ID, including connection status"""
    try:
        user_id = user_context.get("user_id")
        permissions = await acl_service.check_user_permission(
            user_id=PydanticObjectId(user_id),
            resource_type=ResourceType.MCPSERVER.value,
            resource_id=PydanticObjectId(server_id),
            required_permission="VIEW",
        )

        server = await server_service.get_server_by_id(
            server_id=server_id,
            user_id=None,
        )
        if not server:
            raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="Server not found")

        # Convert to response model
        server_detail = convert_to_detail(server, acl_permission=permissions)
        try:
            server_status = await get_single_server_connection_status(
                user_id=user_id,
                server_id=server.id,
                mcp_service=mcp_service,
                server_service=server_service,
                status_resolver=status_resolver,
            )
            apply_connection_status_to_server(server_detail, server_status)

        except Exception as e:
            logger.warning(f"Error getting connection status for {server.serverName}: {e}", exc_info=True)
            # Apply error state with custom error message
            fallback_requires_oauth = server.config.get("requiresOAuth", False)
            apply_connection_status_to_server(server_detail, None, fallback_requires_oauth)
            server_detail.error = f"Failed to get connection status: {str(e)}"

        return server_detail

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting server {server_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error while getting server"
        )


@router.post(
    "/servers",
    response_model=ServerDetailResponse,
    response_model_by_alias=True,  # Use camelCase in API responses
    status_code=http_status.HTTP_201_CREATED,
    summary="Register Server",
    description="Register a new MCP server",
)
@track_registry_operation("create", resource_type="server")
async def create_server(
    data: ServerCreateRequest,
    user_context: dict = Depends(get_user_context),
    server_service: ServerServiceV1 = Depends(get_server_service),
    acl_service: ACLService = Depends(get_acl_service),
):
    """Create a new server"""
    try:
        user_id = user_context.get("user_id")

        if data.url is not None:
            await validate_egress_url(data.url)

        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                server = await server_service.create_server(
                    data=data,
                    user_id=user_id,
                    session=mongo_session,
                    url_validated=True,
                )

                await acl_service.grant_permission(
                    principal_type=PrincipalType.USER,
                    principal_id=PydanticObjectId(user_id),
                    resource_type=ResourceType.MCPSERVER,
                    resource_id=server.id,
                    perm_bits=RoleBits.OWNER,
                    session=mongo_session,
                )

        logger.info(f"Granted user {user_id} {RoleBits.OWNER} permissions for server Id {server.id}")

        server_service.schedule_registration_capabilities(server, user_id)

        perms = ResourcePermissions(
            VIEW=True,
            EDIT=True,
            DELETE=True,
            SHARE=True,
        )
        return convert_to_detail(server, acl_permission=perms)

    except EmbeddingReindexInProgressException as exc:
        raise reindex_in_progress_error() from exc
    except ValueError as e:
        error_msg = str(e)

        # Check if authentication error
        if "Authentication required" in error_msg or "not found" in error_msg:
            raise HTTPException(
                status_code=http_status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": "unauthorized",
                    "message": error_msg,
                },
            )

        # Business logic errors (e.g., duplicate path, duplicate tags)
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Error creating server: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error while creating server"
        )


@router.patch(
    "/servers/{server_id}",
    response_model=ServerDetailResponse,
    response_model_by_alias=True,  # Use camelCase in API responses
    summary="Update Server",
    description="Update server configuration",
)
@track_registry_operation("update", resource_type="server")
async def update_server(
    server_id: str,
    data: ServerUpdateRequest,
    user_context: dict = Depends(get_user_context),
    acl_service: ACLService = Depends(get_acl_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
):
    """Update a server with partial data"""
    try:
        user_id = user_context.get("user_id")
        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                permissions = await acl_service.check_user_permission(
                    user_id=PydanticObjectId(user_id),
                    resource_type=ResourceType.MCPSERVER.value,
                    resource_id=PydanticObjectId(server_id),
                    required_permission="EDIT",
                    session=mongo_session,
                )

                server, vector_plan = await server_service.update_server(
                    server_id=server_id,
                    data=data,
                    user_id=user_id,
                    session=mongo_session,
                    can_change_endpoints=permissions.SHARE,
                )

        # Schedule the vector sync only after the transaction has committed, so the immediate task
        # never lands before the marker it must clear and a rolled-back update leaves no stale vectors.
        server_service.schedule_vector_sync(vector_plan)
        return convert_to_detail(server, acl_permission=permissions)

    except EmbeddingReindexInProgressException as exc:
        raise reindex_in_progress_error() from exc
    except FederatedResourceReadOnlyException as exc:
        raise federated_resource_read_only_error(exc) from exc
    except EndpointChangeForbiddenException as exc:
        raise endpoint_change_forbidden_error(exc) from exc
    except CredentialReentryRequiredException as exc:
        raise credential_reentry_required_error(exc) from exc
    except ConcurrentModificationException as exc:
        raise concurrent_modification_error(exc) from exc
    except ValueError as e:
        error_msg = str(e)

        # Check if server not found
        if "not found" in error_msg.lower():
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail={
                    "error": "not_found",
                    "message": error_msg,
                },
            )

        # Other validation errors
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=error_msg)

    except HTTPException:
        raise
    except Exception as e:
        if is_transient_transaction_error(e):
            raise concurrent_modification_error(ConcurrentModificationException(_TRANSACTION_CONFLICT_MESSAGE)) from e
        logger.error(f"Error updating server {server_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error while updating server"
        )


@router.delete(
    "/servers/{server_id}",
    status_code=http_status.HTTP_204_NO_CONTENT,
    summary="Delete Server",
    description="Delete a server",
)
@track_registry_operation("delete", resource_type="server")
async def delete_server(
    server_id: str,
    user_context: dict = Depends(get_user_context),
    acl_service: ACLService = Depends(get_acl_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
):
    """Delete a server"""
    try:
        user_id = user_context.get("user_id")
        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                await acl_service.check_user_permission(
                    user_id=PydanticObjectId(user_id),
                    resource_type=ResourceType.MCPSERVER.value,
                    resource_id=PydanticObjectId(server_id),
                    required_permission="DELETE",
                    session=mongo_session,
                )

                server_name = await server_service.delete_server(
                    server_id=server_id,
                    user_id=None,
                    session=mongo_session,
                )

                deleted_count = await acl_service.delete_acl_entries_for_resource(
                    resource_type=ResourceType.MCPSERVER,
                    resource_id=PydanticObjectId(server_id),
                    session=mongo_session,
                )
                logger.info(f"Removed {deleted_count} ACL permissions for server Id {server_id}")

        # Remove vectors only after the transaction has committed, so a rolled-back delete (an ACL
        # or commit failure) leaves the vectors in place. A lost delete leaves an orphan for the sweep.
        server_service.schedule_vector_delete(server_id, server_name)
        return None  # 204 No Content

    except EmbeddingReindexInProgressException as exc:
        raise reindex_in_progress_error() from exc
    except FederatedResourceReadOnlyException as exc:
        raise federated_resource_read_only_error(exc) from exc
    except ValueError as e:
        error_msg = str(e)

        # Not found
        if "not found" in error_msg.lower():
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail={
                    "error": "not_found",
                    "message": "Server not found",
                },
            )

        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=error_msg)

    except HTTPException:
        raise
    except Exception as e:
        if is_transient_transaction_error(e):
            raise concurrent_modification_error(ConcurrentModificationException(_TRANSACTION_CONFLICT_MESSAGE)) from e
        logger.error(f"Error deleting server {server_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error while deleting server"
        )


@router.post(
    "/servers/{server_id}/toggle",
    response_model=ServerDetailResponse,
    response_model_by_alias=True,  # Use camelCase in API responses
    summary="Toggle Server Status",
    description="Enable or disable a server",
)
@track_registry_operation("update", resource_type="server")
async def toggle_server(
    server_id: str,
    data: ServerToggleRequest,
    user_context: dict = Depends(get_user_context),
    acl_service: ACLService = Depends(get_acl_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
):
    """Toggle server enabled/disabled status. When enabling, fetches tools from server."""
    try:
        user_id = user_context.get("user_id")
        permissions = await acl_service.check_user_permission(
            user_id=PydanticObjectId(user_id),
            resource_type=ResourceType.MCPSERVER.value,
            resource_id=PydanticObjectId(server_id),
            required_permission="EDIT",
        )

        server = await server_service.toggle_server_status(
            server_id=server_id,
            enabled=data.enabled,
            user_id=user_id,
        )

        return convert_to_detail(server, acl_permission=permissions)

    except EmbeddingReindexInProgressException as exc:
        raise reindex_in_progress_error() from exc
    except ConcurrentModificationException as exc:
        raise concurrent_modification_error(exc) from exc
    except ValueError as e:
        error_msg = str(e)

        if "not found" in error_msg.lower():
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail={
                    "error": "not_found",
                    "message": "Server not found",
                },
            )

        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=error_msg)

    except HTTPException:
        raise
    except OAuthReAuthRequiredError as exc:
        logger.info(f"OAuth authorization required to enable server {server_id}: {exc}")
        raise _oauth_required_error(exc) from exc
    except Exception as e:
        logger.error(f"Error toggling server {server_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal server error while toggling server"
        )


@router.get(
    "/servers/{server_id}/tools",
    response_model=ServerDetailResponse,
    response_model_by_alias=True,  # Use camelCase in API responses
    summary="Get Server Tools",
    description="Get the list of tools provided by a server",
)
@track_registry_operation("read", resource_type="tool")
async def get_server_tools(
    server_id: str,
    user_context: dict = Depends(get_user_context),
    acl_service: ACLService = Depends(get_acl_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
):
    """Get server tools"""
    try:
        user_id = user_context.get("user_id")
        permissions = await acl_service.check_user_permission(
            user_id=PydanticObjectId(user_id),
            resource_type=ResourceType.MCPSERVER.value,
            resource_id=PydanticObjectId(server_id),
            required_permission="VIEW",
        )

        server, tools = await server_service.get_server_tools(
            server_id=server_id,
            user_id=None,
        )

        return convert_to_detail(server, acl_permission=permissions)

    except ValueError as e:
        error_msg = str(e)

        if "access denied" in error_msg.lower():
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "forbidden",
                    "message": error_msg,
                },
            )

        if "not found" in error_msg.lower():
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail={
                    "error": "not_found",
                    "message": "Server not found",
                },
            )

        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=error_msg)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting tools for server {server_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error while getting server tools",
        )


@router.patch(
    "/servers/{server_id}/tools",
    response_model=ServerDetailResponse,
    response_model_by_alias=True,
    summary="Update Server Disabled Tools",
    description="Replace the set of disabled tools on a server (OWNER only)",
)
@track_registry_operation("update", resource_type="tool")
async def update_server_tools(
    server_id: str,
    data: ServerToolsUpdateRequest,
    user_context: dict = Depends(get_user_context),
    acl_service: ACLService = Depends(get_acl_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
):
    """Replace a server's disabled-tools list. OWNER only."""
    try:
        user_id = user_context.get("user_id")
        permissions = await acl_service.check_user_permission(
            user_id=PydanticObjectId(user_id),
            resource_type=ResourceType.MCPSERVER.value,
            resource_id=PydanticObjectId(server_id),
            required_permission="SHARE",
        )

        server = await server_service.update_disabled_tools(
            server_id=server_id,
            disabled_tools=data.disabledTools,
            user_id=user_id,
        )

        return convert_to_detail(server, acl_permission=permissions)

    except EmbeddingReindexInProgressException as exc:
        raise reindex_in_progress_error() from exc
    except ConcurrentModificationException as exc:
        raise concurrent_modification_error(exc) from exc
    except ValueError as e:
        error_msg = str(e)
        if "not found" in error_msg.lower():
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail={"error": "not_found", "message": "Server not found"},
            )
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=error_msg)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating tools for server {server_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error while updating server tools",
        )


@router.post(
    "/servers/{server_id}/refresh",
    response_model=ServerDetailResponse,
    response_model_by_alias=True,  # Use camelCase in API responses
    summary="Refresh Server Capabilities",
    description="Refresh server capabilities (prompts, resources, tools) and sync to vector database",
)
@track_registry_operation("refresh", resource_type="capabilities")
async def refresh_server_capabilities(
    server_id: str,
    user_context: dict = Depends(get_user_context),
    acl_service: ACLService = Depends(get_acl_service),
    server_service: ServerServiceV1 = Depends(get_server_service),
):
    """Refresh server capabilities by fetching latest prompts, resources, and tools from the MCP server."""
    try:
        user_id = user_context.get("user_id")

        permissions = await acl_service.check_user_permission(
            user_id=PydanticObjectId(user_id),
            resource_type=ResourceType.MCPSERVER.value,
            resource_id=PydanticObjectId(server_id),
            required_permission="EDIT",
        )

        capabilities_info = await server_service.refresh_server_capabilities(
            server_id=server_id,
            user_id=user_id,
        )

        # Check if capabilities refresh failed
        if capabilities_info["status"] == "failed":
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": "capabilities_refresh_failed",
                    "message": capabilities_info.get("status_message", "Failed to retrieve capabilities from server"),
                },
            )

        server = capabilities_info["server"]

        return convert_to_detail(server, acl_permission=permissions)

    except EmbeddingReindexInProgressException as exc:
        raise reindex_in_progress_error() from exc
    except ConcurrentModificationException as exc:
        raise concurrent_modification_error(exc) from exc
    except ValueError as e:
        error_msg = str(e)

        if "not found" in error_msg.lower():
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail={
                    "error": "not_found",
                    "message": "Server not found",
                },
            )

        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=error_msg)

    except HTTPException:
        raise
    except OAuthReAuthRequiredError as exc:
        logger.info(f"OAuth authorization required to refresh server {server_id}: {exc}")
        raise _oauth_required_error(exc) from exc
    except Exception as e:
        logger.error(f"Error refreshing capabilities for server {server_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error while refreshing server capabilities",
        )
