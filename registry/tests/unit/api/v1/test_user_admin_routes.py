"""Unit tests for admin user offboarding routes."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from beanie import PydanticObjectId
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError
from starlette.types import Receive, Scope, Send

from registry.api.v1.user_admin_routes import router as user_admin_router
from registry.auth.dependencies import get_current_user
from registry.deps import get_user_offboarding_service
from registry.middleware.rbac import ScopePermissionMiddleware
from registry.services.user_offboarding_service import (
    OffboardingInputError,
    OffboardingResult,
    SoleOwnedResourceRef,
    SoleOwnerConflictError,
)
from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.core.scopes import map_groups_to_scopes
from registry_pkgs.models.extended_access_role import RegistryResourceType

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def mock_rbac_for_tests():
    """Disable conftest's global RBAC bypass so scope enforcement tests run the real middleware."""
    yield


ACTOR_ID = "000000000000000000000001"
TARGET_ID = "000000000000000000000002"
TRANSFER_ID = "000000000000000000000003"


def _make_client(
    *,
    service: MagicMock,
    user_context: dict[str, Any] | None = None,
    with_rbac_groups: list[str] | None = None,
) -> TestClient:
    app = FastAPI()
    app.include_router(user_admin_router, prefix="/api/v1")

    ctx = user_context if user_context is not None else {"user_id": ACTOR_ID, "scopes": ["users-admin"]}
    app.dependency_overrides[get_current_user] = lambda: ctx
    app.dependency_overrides[get_user_offboarding_service] = lambda: service

    if with_rbac_groups is not None:
        granted_scopes = map_groups_to_scopes(with_rbac_groups)

        class _AuthMiddleware:
            def __init__(self, inner_app: Any) -> None:
                self.app = inner_app

            async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
                scope.setdefault("state", {})
                scope["state"]["user"] = {"user_id": ACTOR_ID, "scopes": granted_scopes}
                scope["state"]["is_authenticated"] = True
                await self.app(scope, receive, send)

        app.add_middleware(ScopePermissionMiddleware)
        app.add_middleware(_AuthMiddleware)

    return TestClient(app)


def test_offboard_user_returns_200_with_counts() -> None:
    service = MagicMock()
    service.offboard_user = AsyncMock(
        return_value=OffboardingResult(
            runs_cancelled=2,
            schedules_disabled=1,
            tokens_deleted=4,
            keys_deleted=1,
            consent_clients_revoked=3,
            ownerships_transferred=2,
            acl_entries_deleted=6,
            user_deleted=True,
        )
    )
    client = _make_client(service=service)

    response = client.delete(f"/api/v1/users/{TARGET_ID}", params={"transfer_to": TRANSFER_ID})

    assert response.status_code == 200
    assert response.json() == {
        "runsCancelled": 2,
        "schedulesDisabled": 1,
        "tokensDeleted": 4,
        "keysDeleted": 1,
        "consentClientsRevoked": 3,
        "ownershipsTransferred": 2,
        "aclEntriesDeleted": 6,
        "userDeleted": True,
    }
    service.offboard_user.assert_awaited_once_with(
        PydanticObjectId(TARGET_ID),
        actor_user_id=PydanticObjectId(ACTOR_ID),
        transfer_to=PydanticObjectId(TRANSFER_ID),
    )


def test_offboard_already_deleted_user_returns_200_with_user_deleted_false() -> None:
    service = MagicMock()
    service.offboard_user = AsyncMock(
        return_value=OffboardingResult(
            runs_cancelled=0,
            schedules_disabled=0,
            tokens_deleted=0,
            keys_deleted=0,
            consent_clients_revoked=0,
            ownerships_transferred=0,
            acl_entries_deleted=0,
            user_deleted=False,
        )
    )
    client = _make_client(service=service)

    response = client.delete(f"/api/v1/users/{TARGET_ID}")

    assert response.status_code == 200
    assert response.json()["userDeleted"] is False


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/api/v1/users/not-an-object-id", None),
        (f"/api/v1/users/{TARGET_ID}", {"transfer_to": "bad-id"}),
        (f"/api/v1/users/{TARGET_ID}", {"transfer_to": ""}),
    ],
)
def test_malformed_object_ids_return_400(path: str, params: dict[str, str] | None) -> None:
    service = MagicMock()
    service.offboard_user = AsyncMock()
    client = _make_client(service=service)

    response = client.delete(path, params=params)

    assert response.status_code == 400
    service.offboard_user.assert_not_awaited()


def test_input_error_from_service_returns_400() -> None:
    service = MagicMock()
    service.offboard_user = AsyncMock(side_effect=OffboardingInputError("Admins cannot offboard themselves"))
    client = _make_client(service=service)

    response = client.delete(f"/api/v1/users/{ACTOR_ID}")

    assert response.status_code == 400
    assert response.json() == {"detail": "Admins cannot offboard themselves"}


def test_missing_actor_user_id_returns_403() -> None:
    service = MagicMock()
    service.offboard_user = AsyncMock()
    client = _make_client(service=service, user_context={"user_id": "", "scopes": ["users-admin"]})

    response = client.delete(f"/api/v1/users/{TARGET_ID}")

    assert response.status_code == 403
    assert response.json() == {"detail": "User ID required"}
    service.offboard_user.assert_not_awaited()


def test_sole_owner_conflict_returns_409_with_resource_list() -> None:
    res_id = PydanticObjectId("000000000000000000000011")
    service = MagicMock()
    service.offboard_user = AsyncMock(
        side_effect=SoleOwnerConflictError([SoleOwnedResourceRef(RegistryResourceType.WORKFLOW, res_id)])
    )
    client = _make_client(service=service)

    response = client.delete(f"/api/v1/users/{TARGET_ID}")

    assert response.status_code == 409
    body = response.json()
    assert body["detail"]["soleOwnedResources"] == [
        {"resourceType": "workflow", "resourceId": str(res_id)},
    ]
    assert "transfer_to" in body["detail"]["message"]


def _stored_data_validation_error() -> ValidationError:
    with pytest.raises(ValidationError) as exc_info:
        TypeAdapter(int).validate_python("stored-value")
    return exc_info.value


@pytest.mark.parametrize(
    "error",
    [RuntimeError("boom"), ValueError("No role found"), _stored_data_validation_error()],
    ids=["runtime", "value", "pydantic-validation"],
)
def test_server_side_failure_is_logged_and_returns_500(error: Exception, caplog: pytest.LogCaptureFixture) -> None:
    service = MagicMock()
    service.offboard_user = AsyncMock(side_effect=error)
    client = _make_client(service=service)

    response = client.delete(f"/api/v1/users/{TARGET_ID}")

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}
    assert "Failed to offboard" in caplog.text


def test_http_exception_from_service_is_reraised_unchanged() -> None:
    service = MagicMock()
    service.offboard_user = AsyncMock(side_effect=HTTPException(status_code=503, detail="shutting down"))
    client = _make_client(service=service)

    response = client.delete(f"/api/v1/users/{TARGET_ID}")

    assert response.status_code == 503
    assert response.json() == {"detail": "shutting down"}


def test_concurrent_modification_and_transient_transaction_error_return_409() -> None:
    from pymongo.errors import OperationFailure

    service = MagicMock()
    service.offboard_user = AsyncMock(side_effect=ConcurrentModificationException("ownership changed"))
    client = _make_client(service=service)

    resp1 = client.delete(f"/api/v1/users/{TARGET_ID}")
    assert resp1.status_code == 409
    assert resp1.json()["detail"]["error"] == "concurrent_modification"

    transient = OperationFailure("WriteConflict", code=112)
    transient._add_error_label("TransientTransactionError")
    service.offboard_user = AsyncMock(side_effect=transient)

    resp2 = client.delete(f"/api/v1/users/{TARGET_ID}")
    assert resp2.status_code == 409
    assert resp2.json()["detail"]["error"] == "concurrent_modification"


def test_power_user_gets_403_from_scope_middleware_and_admin_succeeds() -> None:
    service = MagicMock()
    service.offboard_user = AsyncMock(
        return_value=OffboardingResult(
            runs_cancelled=0,
            schedules_disabled=0,
            tokens_deleted=0,
            keys_deleted=0,
            consent_clients_revoked=0,
            ownerships_transferred=0,
            acl_entries_deleted=0,
            user_deleted=True,
        )
    )

    power_client = _make_client(service=service, with_rbac_groups=["jarvis-registry-power-user"])
    assert power_client.delete(f"/api/v1/users/{TARGET_ID}").status_code == 403
    service.offboard_user.assert_not_awaited()

    admin_client = _make_client(service=service, with_rbac_groups=["jarvis-registry-admin"])
    assert admin_client.delete(f"/api/v1/users/{TARGET_ID}").status_code == 200
    service.offboard_user.assert_awaited_once()
