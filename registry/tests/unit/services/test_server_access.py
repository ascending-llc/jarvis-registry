from unittest.mock import AsyncMock, Mock

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from registry.schemas.acl_schema import ResourcePermissions
from registry.services.access_control_service import ACLService
from registry.services.server_access import get_viewable_server
from registry.services.server_service import ServerServiceV1
from registry_pkgs.models import ExtendedMCPServer, ResourceType

USER_ID = PydanticObjectId()
SERVER_ID = PydanticObjectId()


@pytest.fixture
def acl_service() -> Mock:
    acl = Mock(spec=ACLService)
    acl.check_user_permission.return_value = ResourcePermissions(VIEW=True)
    return acl


@pytest.fixture
def server_service() -> Mock:
    return Mock(spec=ServerServiceV1)


async def test_invalid_id_skips_acl_and_server_lookup(acl_service: Mock, server_service: Mock) -> None:
    with pytest.raises(HTTPException) as exc:
        await get_viewable_server(
            server_id="invalid", user_id=str(USER_ID), acl_service=acl_service, server_service=server_service
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Server not found"
    acl_service.check_user_permission.assert_not_awaited()
    server_service.get_server_by_id.assert_not_awaited()


@pytest.mark.parametrize(
    ("permissions", "status_code"),
    [(ResourcePermissions(), 403), (RuntimeError("ACL unavailable"), 503)],
)
async def test_acl_failure_stops_before_lookup(
    permissions: ResourcePermissions | RuntimeError, status_code: int, server_service: Mock
) -> None:
    acl = ACLService(user_service=Mock(), group_service=Mock(), role_cache={})
    acl.get_user_permissions_for_resource = AsyncMock(side_effect=[permissions])

    with pytest.raises(HTTPException) as exc:
        await get_viewable_server(
            server_id=str(SERVER_ID), user_id=str(USER_ID), acl_service=acl, server_service=server_service
        )

    assert exc.value.status_code == status_code
    acl.get_user_permissions_for_resource.assert_awaited_once()
    server_service.get_server_by_id.assert_not_awaited()


async def test_missing_server_after_view_check(acl_service: Mock, server_service: Mock) -> None:
    server_service.get_server_by_id.return_value = None

    with pytest.raises(HTTPException) as exc:
        await get_viewable_server(
            server_id=str(SERVER_ID), user_id=str(USER_ID), acl_service=acl_service, server_service=server_service
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Server not found"
    acl_service.check_user_permission.assert_awaited_once()
    server_service.get_server_by_id.assert_awaited_once_with(str(SERVER_ID))


async def test_returns_server_with_view(acl_service: Mock, server_service: Mock) -> None:
    server = Mock(spec=ExtendedMCPServer)
    server_service.get_server_by_id.return_value = server

    result = await get_viewable_server(
        server_id=str(SERVER_ID), user_id=str(USER_ID), acl_service=acl_service, server_service=server_service
    )

    assert result is server
    acl_service.check_user_permission.assert_awaited_once_with(
        user_id=USER_ID, resource_type=ResourceType.MCPSERVER.value, resource_id=SERVER_ID, required_permission="VIEW"
    )
    server_service.get_server_by_id.assert_awaited_once_with(str(SERVER_ID))
