"""Shared ACL principal resolution used by registry services and workflows."""

import logging
from typing import Any

from beanie import PydanticObjectId
from pydantic import BaseModel

from registry_pkgs.models import ExtendedGroup, ExtendedGroupSource, PrincipalType, RegistryAclEntry, User
from registry_pkgs.models.enums import PermissionBits

logger = logging.getLogger(__name__)


class ResourcePermissions(BaseModel):
    """Permission flags for a resource (used internally)."""

    VIEW: bool = False
    EDIT: bool = False
    DELETE: bool = False
    SHARE: bool = False


def group_source_for_user(user: User) -> ExtendedGroupSource:
    """Return the IdP group directory source for ``user``."""
    return ExtendedGroupSource.GOOGLE if user.provider == "google" else ExtendedGroupSource.ENTRA


def group_member_id_for_user(user: User) -> str | None:
    """Return the value that identifies this user in ``groups.memberIds``, or None.

    Google users are matched on their current primary ``email`` (Cloud Identity group
    ``memberIds`` are emails, and ``email`` stays current on every login); ``idOnTheSource``
    is not consulted for them. Every other provider keeps ``idOnTheSource`` as the key.
    """
    if user.provider == "google":
        return user.email or None
    return user.idOnTheSource or None


def build_acl_principal_or_clause(
    user_id: PydanticObjectId,
    group_ids: list[PydanticObjectId],
) -> list[dict[str, Any]]:
    """Build a USER/GROUP/PUBLIC principal clause with stable semantics."""
    clauses: list[dict[str, Any]] = [
        {"principalType": PrincipalType.USER.value, "principalId": user_id},
        {"principalType": PrincipalType.PUBLIC.value, "principalId": None},
    ]
    if group_ids:
        clauses.append({"principalType": PrincipalType.GROUP.value, "principalId": {"$in": group_ids}})
    return clauses


async def resolve_group_ids_for_loaded_user(
    user: User,
    *,
    session: Any | None = None,
) -> list[PydanticObjectId]:
    """Return current MongoDB group IDs for an already-loaded ``User`` document."""
    member_id = group_member_id_for_user(user)
    if member_id is None:
        return []
    groups = await ExtendedGroup.find({"memberIds": member_id}, session=session).to_list()
    return [group.id for group in groups]


async def resolve_group_ids_for_user(
    user_id: PydanticObjectId,
    *,
    session: Any | None = None,
) -> list[PydanticObjectId]:
    """Return current MongoDB group IDs for a user."""
    user = await User.get(user_id, session=session)
    if user is None:
        return []
    return await resolve_group_ids_for_loaded_user(user, session=session)


async def get_user_permissions_for_resources(
    user_id: PydanticObjectId,
    resource_type: str,
    resource_ids: list[PydanticObjectId],
    *,
    session: Any | None = None,
    group_ids: list[PydanticObjectId] | None = None,
) -> dict[PydanticObjectId, ResourcePermissions]:
    """Batch-fetch a user's effective permissions across many resources of one type.

    Single ``$in`` MongoDB query covers every requested ``resource_id``,
    eliminating N+1 round-trips when callers (e.g. list endpoints or workflow
    runtime checks) need per-resource permissions for many resources at once.

    Resources with no matching ACL entry are returned with an empty
    ``ResourcePermissions`` so callers can index without ``KeyError`` checks.

    Raises:
        RuntimeError: If the underlying ACL lookup fails (e.g. DB outage).
            Callers must not treat this as "no permissions for all resources"
            — doing so would silently deny access instead of surfacing the
            failure.
    """
    result: dict[PydanticObjectId, ResourcePermissions] = {rid: ResourcePermissions() for rid in resource_ids}
    if not resource_ids:
        return result
    try:
        resolved_group_ids = (
            group_ids if group_ids is not None else await resolve_group_ids_for_user(user_id, session=session)
        )
        or_clause = build_acl_principal_or_clause(user_id, resolved_group_ids)

        acl_entries = (
            await RegistryAclEntry.find(
                {
                    "resourceType": resource_type,
                    "resourceId": {"$in": resource_ids},
                    "$or": or_clause,
                },
                session=session,
            )
            .sort([("permBits", -1)])
            .to_list()
        )
    except Exception as e:
        logger.exception(
            "Error batch-fetching permissions for user %s on %s",
            user_id,
            resource_type,
        )
        raise RuntimeError(f"Failed to batch-fetch permissions for {resource_type}") from e

    # Entries are sorted by permBits desc → the first one we see per
    # resource is the winner (matches single-resource precedence).
    for entry in acl_entries:
        rid = entry.resourceId
        if rid in result and not any((result[rid].VIEW, result[rid].EDIT, result[rid].DELETE, result[rid].SHARE)):
            bits = int(entry.permBits)
            result[rid] = ResourcePermissions(
                VIEW=bool(bits & PermissionBits.VIEW),
                EDIT=bool(bits & PermissionBits.EDIT),
                DELETE=bool(bits & PermissionBits.DELETE),
                SHARE=bool(bits & PermissionBits.SHARE),
            )
    return result
