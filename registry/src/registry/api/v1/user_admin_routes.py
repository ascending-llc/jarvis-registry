"""Admin user-management routes (offboarding)."""

import logging

from beanie import PydanticObjectId
from fastapi import APIRouter, Depends, HTTPException, Query

from registry_pkgs.core.exceptions import ConcurrentModificationException

from ...auth.dependencies import CurrentUser
from ...deps import get_user_offboarding_service
from ...schemas.errors import (
    CONCURRENT_MODIFICATION_MESSAGE,
    APIErrorResponse,
    concurrent_modification_error,
    is_transient_transaction_error,
)
from ...schemas.user_admin_schemas import (
    OffboardUserResponse,
    SoleOwnedResource,
    SoleOwnerConflictDetail,
    SoleOwnerConflictResponse,
)
from ...services.user_offboarding_service import (
    OffboardingInputError,
    SoleOwnerConflictError,
    UserOffboardingService,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/users", tags=["User Administration"])


def _parse_object_id(raw: str, field_name: str) -> PydanticObjectId:
    try:
        return PydanticObjectId(raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}") from exc


@router.delete(
    "/{user_id}",
    response_model=OffboardUserResponse,
    responses={
        400: {"description": "Invalid ObjectId, self-offboarding attempt, or invalid transfer_to user."},
        403: {"description": "Caller lacks the users-admin scope or has no user ID."},
        409: {
            "model": SoleOwnerConflictResponse | APIErrorResponse,
            "description": (
                "Either the target user is the sole non-PUBLIC OWNER of one or more Registry resources "
                "(`detail.soleOwnedResources`; retry with `transfer_to`), or ownership changed concurrently "
                "(`detail.error` is `concurrent_modification`; retry the same request)."
            ),
        },
    },
)
async def offboard_user(
    user_id: str,
    user_context: CurrentUser,
    transfer_to: str | None = Query(
        default=None,
        description="Optional user ObjectId to receive OWNER on every sole-owned Registry resource.",
    ),
    service: UserOffboardingService = Depends(get_user_offboarding_service),
) -> OffboardUserResponse:
    """Fully offboard a user: stop execution, revoke credentials/consents, clean ACLs, and delete the user."""
    actor_id_raw = user_context.get("user_id")
    if not actor_id_raw:
        raise HTTPException(status_code=403, detail="User ID required")

    try:
        target_oid = _parse_object_id(user_id, "user_id")
        actor_oid = _parse_object_id(actor_id_raw, "actor_user_id")
        transfer_oid = _parse_object_id(transfer_to, "transfer_to") if transfer_to is not None else None
        result = await service.offboard_user(
            target_oid,
            actor_user_id=actor_oid,
            transfer_to=transfer_oid,
        )
    except SoleOwnerConflictError as exc:
        detail = SoleOwnerConflictDetail(
            message=str(exc),
            soleOwnedResources=[
                SoleOwnedResource(
                    resourceType=ref.resource_type.value,
                    resourceId=str(ref.resource_id),
                )
                for ref in exc.resources
            ],
        )
        raise HTTPException(status_code=409, detail=detail.model_dump()) from exc
    except ConcurrentModificationException as exc:
        raise concurrent_modification_error(exc) from exc
    except HTTPException:
        raise
    except OffboardingInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        if is_transient_transaction_error(exc):
            raise concurrent_modification_error(
                ConcurrentModificationException(CONCURRENT_MODIFICATION_MESSAGE)
            ) from exc
        logger.exception("Failed to offboard user_id=%s", user_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc

    return OffboardUserResponse(
        runsCancelled=result.runs_cancelled,
        schedulesDisabled=result.schedules_disabled,
        tokensDeleted=result.tokens_deleted,
        keysDeleted=result.keys_deleted,
        consentClientsRevoked=result.consent_clients_revoked,
        ownershipsTransferred=result.ownerships_transferred,
        aclEntriesDeleted=result.acl_entries_deleted,
        userDeleted=result.user_deleted,
    )
