"""Ordered, idempotent admin offboarding cascade for a Registry user."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from beanie import PydanticObjectId
from fastapi import HTTPException
from pymongo.asynchronous.client_session import AsyncClientSession

from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.database.mongodb import MongoDB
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


def _advance_updated_at(previous: datetime | None, now: datetime) -> datetime:
    """Return a UTC timestamp strictly ahead of ``previous`` at BSON millisecond precision."""
    if previous is None:
        return now
    prev_utc = previous if previous.tzinfo is not None else previous.replace(tzinfo=UTC)
    return max(now, prev_utc + timedelta(milliseconds=1))


@dataclass(frozen=True)
class SoleOwnedResourceRef:
    """A Registry resource whose only non-PUBLIC OWNER is the user being offboarded."""

    resource_type: RegistryResourceType
    resource_id: PydanticObjectId


class OffboardingInputError(Exception):
    """Raised before any write when the request's user IDs are not acceptable.

    Deliberately not a ``ValueError``: Pydantic's ``ValidationError`` is one, and a stored document that
    fails validation is a server-side failure, not bad input.
    """


class SoleOwnerConflictError(Exception):
    """Raised when the user is the sole non-PUBLIC OWNER of one or more resources and no transfer target was given.

    Normally raised before any write. The step 4 recheck can also raise it, after execution was stopped
    and credentials were revoked, if a co-owner was removed in the meantime.
    """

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
            raise OffboardingInputError("Admins cannot offboard themselves")
        if transfer_to is not None:
            if transfer_to == user_id:
                raise OffboardingInputError("transfer_to cannot be the user being offboarded")
            if await User.get(transfer_to) is None:
                raise OffboardingInputError("transfer_to user not found")

        # Step 1: Fast pre-write sole-owner check so a normal 409 performs zero writes.
        sole_owned, _ = await self._find_ownership_state(user_id)
        if sole_owned and transfer_to is None:
            raise SoleOwnerConflictError(sole_owned)

        # Step 2: Stop execution. Disable schedules first so none can start a run the cancel query misses.
        schedules_disabled = await self._disable_user_schedules(user_id)
        runs_cancelled = await self._cancel_active_runs(user_id)
        logger.info(
            "Offboarding user_id=%s step=stop_execution schedules_disabled=%d runs_cancelled=%d",
            user_id,
            schedules_disabled,
            runs_cancelled,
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

        # Step 4: Revalidate ownership, transfer sole ownerships, fence co-owners, and delete
        # all USER ACL entries (Registry + Chat) atomically in one MongoDB transaction.
        ownerships_transferred, acl_entries_deleted = await self._transfer_and_delete_acls(
            user_id,
            transfer_to=transfer_to,
        )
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

    async def _transfer_and_delete_acls(
        self,
        user_id: PydanticObjectId,
        *,
        transfer_to: PydanticObjectId | None,
    ) -> tuple[int, int]:
        """Atomically revalidate ownership, transfer sole-owned resources, fence co-owners, and delete ACLs.

        Touching one surviving non-PUBLIC OWNER ACL entry per co-owned resource inside the
        transaction materializes a document-level write conflict under MongoDB snapshot
        isolation, preventing two concurrent offboardings (or an offboarding racing with
        ``PUT /permissions``) from removing the last two owners simultaneously.
        """
        acl_collection = RegistryAclEntry.get_pymongo_collection()
        async with MongoDB.get_client().start_session() as mongo_session:
            async with await mongo_session.start_transaction():
                sole_owned, witness_entries = await self._find_ownership_state(user_id, session=mongo_session)
                if sole_owned and transfer_to is None:
                    raise SoleOwnerConflictError(sole_owned)

                ownerships_transferred = 0
                for ref in sole_owned:
                    await self._acl_service.grant_permission(
                        principal_type=PrincipalType.USER.value,
                        principal_id=transfer_to,
                        resource_type=ref.resource_type.value,
                        resource_id=ref.resource_id,
                        perm_bits=RoleBits.OWNER,
                        session=mongo_session,
                    )
                    ownerships_transferred += 1

                now = datetime.now(UTC)
                for witness in witness_entries:
                    next_ts = _advance_updated_at(getattr(witness, "updatedAt", None), now)
                    witness_result = await acl_collection.update_one(
                        {"_id": witness.id, "permBits": RoleBits.OWNER},
                        {"$set": {"updatedAt": next_ts}},
                        session=mongo_session,
                    )
                    if witness_result.matched_count == 0:
                        raise ConcurrentModificationException(
                            "Resource ownership changed concurrently; reload and retry"
                        )

                acl_result = await acl_collection.delete_many(
                    {
                        "principalType": PrincipalType.USER.value,
                        "principalId": user_id,
                    },
                    session=mongo_session,
                )
                return ownerships_transferred, acl_result.deleted_count

    async def _find_ownership_state(
        self,
        user_id: PydanticObjectId,
        *,
        session: AsyncClientSession | None = None,
    ) -> tuple[list[SoleOwnedResourceRef], list[RegistryAclEntry]]:
        """Return ``(sole_owned_resources, co_owner_witness_entries)`` for Registry resources.

        ``co_owner_witness_entries`` holds one surviving non-PUBLIC OWNER entry per co-owned
        resource, sorted deterministically by ``_id`` for deadlock-free write-conflict fencing.
        """
        owner_entries = await RegistryAclEntry.find(
            {
                "principalType": PrincipalType.USER.value,
                "principalId": user_id,
                "resourceType": {"$in": _REGISTRY_RESOURCE_TYPES},
                "permBits": RoleBits.OWNER,
            },
            session=session,
        ).to_list()
        if not owner_entries:
            return [], []

        owned_pairs = {(entry.resourceType, entry.resourceId) for entry in owner_entries}
        other_owner_entries = await RegistryAclEntry.find(
            {
                "$or": [{"resourceType": rt.value, "resourceId": rid} for rt, rid in owned_pairs],
                "permBits": RoleBits.OWNER,
                "principalType": {"$ne": PrincipalType.PUBLIC.value},
            },
            session=session,
        ).to_list()

        witness_by_resource: dict[tuple[RegistryResourceType, PydanticObjectId], RegistryAclEntry] = {}
        for entry in other_owner_entries:
            if entry.principalType == PrincipalType.USER and entry.principalId == user_id:
                continue
            pair = (entry.resourceType, entry.resourceId)
            existing = witness_by_resource.get(pair)
            if existing is None or str(entry.id) < str(existing.id):
                witness_by_resource[pair] = entry

        sole_owned = sorted(
            (
                SoleOwnedResourceRef(resource_type=rt, resource_id=rid)
                for rt, rid in owned_pairs - witness_by_resource.keys()
            ),
            key=lambda ref: (ref.resource_type.value, str(ref.resource_id)),
        )
        witness_entries = sorted(
            {entry.id: entry for entry in witness_by_resource.values()}.values(),
            key=lambda entry: str(entry.id),
        )
        return sole_owned, witness_entries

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
