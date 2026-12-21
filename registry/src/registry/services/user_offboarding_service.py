"""Ordered, idempotent admin offboarding cascade for a Registry user."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from beanie import PydanticObjectId
from fastapi import HTTPException

from registry_pkgs.models import (
    Key,
    PrincipalType,
    RegistryAclEntry,
    ScheduleDisabledReason,
    Token,
    User,
    WorkflowRun,
    WorkflowSchedule,
)
from registry_pkgs.models.enums import RoleBits, WorkflowDirective, WorkflowRunStateMachine
from registry_pkgs.models.extended_access_role import RegistryResourceType

from .access_control_service import ACLService
from .consent_management_service import ConsentManagementService
from .workflow_control_service import WorkflowControlService

logger = logging.getLogger(__name__)

_REGISTRY_RESOURCE_TYPES: list[str] = [rt.value for rt in RegistryResourceType]
_ACTIVE_RUN_STATUS_VALUES: list[str] = [status.value for status in WorkflowRunStateMachine.ACTIVE_STATUSES]
_IGNORED_CANCEL_STATUS_CODES = frozenset({400, 404, 409})


@dataclass(frozen=True)
class SoleOwnedResourceRef:
    """A Registry resource whose only non-PUBLIC OWNER is the user being offboarded."""

    resource_type: RegistryResourceType
    resource_id: PydanticObjectId


class SoleOwnerConflictError(Exception):
    """Raised before any write when the user is the sole non-PUBLIC OWNER of one or more resources."""

    def __init__(self, resources: list[SoleOwnedResourceRef]) -> None:
        self.resources = resources
        super().__init__(
            f"User is the sole owner of {len(resources)} resource(s); specify transfer_to to transfer ownership"
        )


@dataclass(frozen=True)
class OffboardingResult:
    """Per-step counts produced by ``UserOffboardingService.offboard_user``."""

    runs_cancelled: int
    schedules_disabled: int
    tokens_deleted: int
    keys_deleted: int
    consent_clients_revoked: int
    ownerships_transferred: int
    acl_entries_deleted: int
    user_deleted: bool


class UserOffboardingService:
    """Fully offboard a user by cancelling execution, purging credentials/ACLs, and deleting the user document."""

    def __init__(
        self,
        *,
        acl_service: ACLService,
        consent_management_service: ConsentManagementService,
        workflow_control_service: WorkflowControlService,
    ) -> None:
        self._acl_service = acl_service
        self._consent_management_service = consent_management_service
        self._workflow_control_service = workflow_control_service

    async def offboard_user(
        self,
        user_id: PydanticObjectId,
        *,
        actor_user_id: PydanticObjectId,
        transfer_to: PydanticObjectId | None = None,
    ) -> OffboardingResult:
        """Execute the idempotent offboarding cascade for ``user_id``.

        Step order ensures execution stops before credentials disappear and the shared
        ``users`` document is deleted last so retries after a partial failure can complete
        remaining steps cleanly.
        """
        # Step 0: Validate inputs before touching any state.
        if user_id == actor_user_id:
            raise ValueError("Admins cannot offboard themselves")
        if transfer_to is not None:
            if transfer_to == user_id:
                raise ValueError("transfer_to cannot be the user being offboarded")
            if await User.get(transfer_to) is None:
                raise ValueError("transfer_to user not found")

        # Step 1: Sole-owner check, before any write.
        sole_owned = await self._find_sole_owned_resources(user_id)
        if sole_owned and transfer_to is None:
            raise SoleOwnerConflictError(sole_owned)

        # Step 2: Stop execution (active runs and enabled schedules).
        runs_cancelled = await self._cancel_active_runs(user_id)
        schedules_disabled = await self._disable_user_schedules(user_id)
        logger.info(
            "Offboarding user_id=%s step=stop_execution runs_cancelled=%d schedules_disabled=%d",
            user_id,
            runs_cancelled,
            schedules_disabled,
        )

        # Step 3: Revoke credentials and Redis consents/client-info.
        tokens_result = await Token.get_pymongo_collection().delete_many({"userId": user_id})
        tokens_deleted = tokens_result.deleted_count
        keys_result = await Key.get_pymongo_collection().delete_many({"userId": user_id})
        keys_deleted = keys_result.deleted_count
        consent_clients_revoked = await self._consent_management_service.purge_user(str(user_id))
        logger.info(
            "Offboarding user_id=%s step=credentials tokens_deleted=%d keys_deleted=%d consent_clients_revoked=%d",
            user_id,
            tokens_deleted,
            keys_deleted,
            consent_clients_revoked,
        )

        # Step 4: Transfer sole ownerships, then delete all USER ACL entries (Registry + Chat).
        ownerships_transferred = 0
        if sole_owned:
            if transfer_to is None:
                raise SoleOwnerConflictError(sole_owned)
            for ref in sole_owned:
                await self._acl_service.grant_permission(
                    principal_type=PrincipalType.USER.value,
                    principal_id=transfer_to,
                    resource_type=ref.resource_type.value,
                    resource_id=ref.resource_id,
                    perm_bits=RoleBits.OWNER,
                )
                ownerships_transferred += 1

        acl_result = await RegistryAclEntry.get_pymongo_collection().delete_many(
            {
                "principalType": PrincipalType.USER.value,
                "principalId": user_id,
            }
        )
        acl_entries_deleted = acl_result.deleted_count
        logger.info(
            "Offboarding user_id=%s step=acl ownerships_transferred=%d acl_entries_deleted=%d",
            user_id,
            ownerships_transferred,
            acl_entries_deleted,
        )

        # Step 5: Delete the shared users document last (atomic, avoids Pydantic validation drift).
        user_result = await User.get_pymongo_collection().delete_one({"_id": user_id})
        user_deleted = user_result.deleted_count > 0
        logger.info(
            "Offboarding user_id=%s step=user_document user_deleted=%s",
            user_id,
            user_deleted,
        )

        return OffboardingResult(
            runs_cancelled=runs_cancelled,
            schedules_disabled=schedules_disabled,
            tokens_deleted=tokens_deleted,
            keys_deleted=keys_deleted,
            consent_clients_revoked=consent_clients_revoked,
            ownerships_transferred=ownerships_transferred,
            acl_entries_deleted=acl_entries_deleted,
            user_deleted=user_deleted,
        )

    async def _find_sole_owned_resources(self, user_id: PydanticObjectId) -> list[SoleOwnedResourceRef]:
        """Return Registry resources where ``user_id`` is the sole non-PUBLIC OWNER."""
        owner_entries = await RegistryAclEntry.find(
            {
                "principalType": PrincipalType.USER.value,
                "principalId": user_id,
                "resourceType": {"$in": _REGISTRY_RESOURCE_TYPES},
                "permBits": RoleBits.OWNER,
            }
        ).to_list()
        if not owner_entries:
            return []

        owned_pairs = {(entry.resourceType, entry.resourceId) for entry in owner_entries}
        other_owner_entries = await RegistryAclEntry.find(
            {
                "$or": [{"resourceType": rt.value, "resourceId": rid} for rt, rid in owned_pairs],
                "permBits": RoleBits.OWNER,
                "principalType": {"$ne": PrincipalType.PUBLIC.value},
            }
        ).to_list()

        co_owned = {
            (entry.resourceType, entry.resourceId)
            for entry in other_owner_entries
            if not (entry.principalType == PrincipalType.USER and entry.principalId == user_id)
        }
        return sorted(
            (SoleOwnedResourceRef(resource_type=rt, resource_id=rid) for rt, rid in owned_pairs - co_owned),
            key=lambda ref: (ref.resource_type.value, str(ref.resource_id)),
        )

    async def _cancel_active_runs(self, user_id: PydanticObjectId) -> int:
        """Arm CANCEL on every active run triggered by ``user_id`` that is not already cancelling."""
        active_runs = await WorkflowRun.find(
            {
                "triggering_user_id": str(user_id),
                "status": {"$in": _ACTIVE_RUN_STATUS_VALUES},
                "pending_directive": {"$ne": WorkflowDirective.CANCEL.value},
            }
        ).to_list()
        cancelled = 0
        for run in active_runs:
            try:
                await self._workflow_control_service.send_cancel(
                    str(run.workflow_definition_id),
                    str(run.id),
                )
                cancelled += 1
            except HTTPException as exc:
                if exc.status_code not in _IGNORED_CANCEL_STATUS_CODES:
                    raise
        return cancelled

    async def _disable_user_schedules(self, user_id: PydanticObjectId) -> int:
        """Disable all enabled schedules running as ``user_id`` and clear their lease fences."""
        now = datetime.now(UTC)
        result = await WorkflowSchedule.get_pymongo_collection().update_many(
            {"run_as_user_id": user_id, "enabled": True},
            {
                "$set": {
                    "enabled": False,
                    "next_run_at": None,
                    "locked_until": None,
                    # MongoDB field name, clearing the schedule lease fence (not a credential).
                    "lease_token": None,  # nosec B105
                    "disabled_reason": ScheduleDisabledReason.USER_OFFBOARDED.value,
                    "updated_at": now,
                }
            },
        )
        return result.modified_count
