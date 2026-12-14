from beanie import PydanticObjectId
from bson import ObjectId
from fastapi import HTTPException, status

from registry_pkgs.models import ExtendedMCPServer, ResourceType

from .access_control_service import ACLService
from .server_service import ServerServiceV1

_SERVER_NOT_FOUND = "Server not found"


async def get_viewable_server(
    *,
    server_id: str,
    user_id: str,
    acl_service: ACLService,
    server_service: ServerServiceV1,
) -> ExtendedMCPServer:
    """Check VIEW before loading the server so a denial never reveals whether it exists."""
    if not ObjectId.is_valid(server_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, _SERVER_NOT_FOUND)

    await acl_service.check_user_permission(
        user_id=PydanticObjectId(user_id),
        resource_type=ResourceType.MCPSERVER.value,
        resource_id=PydanticObjectId(server_id),
        required_permission="VIEW",
    )

    server = await server_service.get_server_by_id(server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _SERVER_NOT_FOUND)
    return server
