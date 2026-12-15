"""Group management service: search and per-provider IdP group membership sync."""

import logging

from beanie import BulkWriter, PydanticObjectId

from registry_pkgs.access_control import group_member_id_for_user, group_source_for_user
from registry_pkgs.models import ExtendedGroup, ExtendedGroupSource, User

from .group_directory_client import DirectoryGroup, DirectoryUserNotFoundError, IdPGroupDirectoryClient

logger = logging.getLogger(__name__)


class GroupService:
    def __init__(self, directory_clients: dict[ExtendedGroupSource, IdPGroupDirectoryClient]) -> None:
        self._clients = directory_clients

    async def search_groups(self, query: str, limit: int = 30) -> list[ExtendedGroup]:
        """Search groups by name or email (case-insensitive substring match)."""
        search_query = {
            "$or": [
                {"name": {"$regex": query, "$options": "i"}},
                {"email": {"$regex": query, "$options": "i"}},
            ]
        }
        try:
            return await ExtendedGroup.find(search_query, projection_model=ExtendedGroup).limit(limit).to_list()
        except Exception as e:
            logger.error("Error searching groups with query '%s': %s", query, e)
            return []

    async def sync_memberships(
        self,
        user: User,
        source: ExtendedGroupSource,
        groups: list[DirectoryGroup],
    ) -> None:
        """Apply an already-fetched directory group list to MongoDB ExtendedGroup documents.

        An empty ``groups`` list removes the member from every group of ``source``.
        """
        client = self._clients.get(source)
        member_id = group_member_id_for_user(user)
        if client is None or member_id is None:
            return

        group_ids = [g.id for g in groups]
        if group_ids:
            await self._add_user_to_known_groups(source, member_id, group_ids)
            await self._upsert_new_groups_and_enroll_user(source, client, member_id, group_ids)
        await self._remove_user_from_stale_groups(source, member_id, group_ids)

    async def sync_user_group_memberships(self, user: User) -> None:
        """Fetch IdP group membership for the given user and sync into MongoDB ExtendedGroup documents.

        The directory client and enablement are resolved per-user from ``user.provider``.
        Port of PermissionService.syncUserEntraGroupMemberships from jarvis-api.
        """
        source = group_source_for_user(user)
        client = self._clients.get(source)
        member_id = group_member_id_for_user(user)
        if client is None or member_id is None:
            return

        try:
            groups = await client.get_user_groups(member_id)
        except DirectoryUserNotFoundError:
            await self._remove_user_from_stale_groups(source, member_id, [])
            raise

        await self.sync_memberships(user, source, groups)

    async def _add_user_to_known_groups(
        self, source: ExtendedGroupSource, member_id: str, group_ids: list[str]
    ) -> None:
        """$addToSet the user into groups that already exist in the DB."""
        await ExtendedGroup.find(
            {
                "idOnTheSource": {"$in": group_ids},
                "source": source,
                "memberIds": {"$ne": member_id},
            }
        ).update_many({"$addToSet": {"memberIds": member_id}})

    async def _upsert_new_groups_and_enroll_user(
        self, source: ExtendedGroupSource, client: IdPGroupDirectoryClient, member_id: str, group_ids: list[str]
    ) -> None:
        """Fetch details for groups absent from the DB, upsert them, then enroll the user."""
        existing = await ExtendedGroup.find({"idOnTheSource": {"$in": group_ids}, "source": source}).to_list()
        existing_source_ids = {g.idOnTheSource for g in existing}
        missing_ids = [gid for gid in group_ids if gid not in existing_source_ids]
        if not missing_ids:
            return

        details = await client.get_group_details_batch(missing_ids)
        if len(details) < len(missing_ids):
            logger.warning(
                "get_group_details_batch resolved %d/%d groups; remaining will retry on next sync.",
                len(details),
                len(missing_ids),
            )

        detail_ids: list[str] = []
        async with BulkWriter() as bulk_writer:
            for detail in details:
                detail_ids.append(detail["id"])
                await ExtendedGroup.find({"idOnTheSource": detail["id"], "source": source}).update_many(
                    {
                        "$setOnInsert": {
                            "name": detail["name"],
                            "email": detail.get("email"),
                            "description": detail.get("description"),
                            "source": source,
                            "idOnTheSource": detail["id"],
                            "memberIds": [],
                        }
                    },
                    upsert=True,
                    bulk_writer=bulk_writer,
                )

        if detail_ids:
            await ExtendedGroup.find({"idOnTheSource": {"$in": detail_ids}, "source": source}).update_many(
                {"$addToSet": {"memberIds": member_id}}
            )

    async def _remove_user_from_stale_groups(
        self, source: ExtendedGroupSource, member_id: str, group_ids: list[str]
    ) -> None:
        """$pullAll the user from groups they no longer belong to."""
        await ExtendedGroup.find(
            {
                "source": source,
                "memberIds": member_id,
                "idOnTheSource": {"$nin": group_ids},
            }
        ).update_many({"$pullAll": {"memberIds": [member_id]}})

    async def ensure_group_principal_exists(self, group_id: str) -> None:
        """Snapshot all transitive group members into ExtendedGroup.memberIds before ACL grant.

        Dispatch is based on the group's own ``source`` field. LOCAL (or any source without a
        configured/enabled client) is a no-op. Port of PermissionService.ensureGroupPrincipalExists.
        Errors from the directory client are re-raised so the ACL grant route returns 500.
        """
        group = await ExtendedGroup.get(PydanticObjectId(group_id))
        if group is None:
            return
        client = self._clients.get(group.source)
        if client is None or not group.idOnTheSource:
            return

        try:
            member_oids = await client.get_group_members(group.idOnTheSource)
        except Exception:
            logger.error(
                "Failed to fetch group members for group %s (idOnTheSource=%s); ACL grant aborted.",
                group_id,
                group.idOnTheSource,
                exc_info=True,
            )
            raise
        await group.set({"memberIds": member_oids})
