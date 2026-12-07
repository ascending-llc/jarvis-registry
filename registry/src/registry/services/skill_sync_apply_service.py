"""Persistence operations for applying discovered GitHub skills."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Literal

from beanie import PydanticObjectId
from pymongo.asynchronous.client_session import AsyncClientSession

from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.database.guarded_write import guarded_set
from registry_pkgs.database.mongodb import MongoDB
from registry_pkgs.models import ExtendedSkill as Skill
from registry_pkgs.models import ExtendedSkillFile as SkillFile
from registry_pkgs.models import PrincipalType, SkillSource
from registry_pkgs.models.enums import (
    RoleBits,
    SkillScanTriggerType,
    SkillSyncSkillErrorCode,
    SkillSyncSkillErrorPhase,
)
from registry_pkgs.models.extended_access_role import RegistryAccessRole, RegistryResourceType
from registry_pkgs.models.extended_acl_entry import RegistryAclEntry
from registry_pkgs.models.extended_skill_file import REGISTRY_SKILL_FILE_SOURCE
from registry_pkgs.models.skill_sync_job import (
    SkillSyncApplySummary,
    SkillSyncFullRequestSnapshot,
    SkillSyncJob,
    SkillSyncSkillError,
)
from registry_pkgs.models.skill_sync_source import SkillSyncSource, SkillSyncSourceStats
from registry_pkgs.oauth.user_service import UserService
from registry_pkgs.skill_scan.enqueue import enqueue_skill_scan
from registry_pkgs.skill_scan.plan import delete_skill_scan_state

from ..core.config import settings
from ..utils.concurrency import run_bounded
from ..utils.skill_files import guess_mime_type, is_text_content
from .access_control_service import ACLService
from .skill_sync_discovery_service import DiscoveredSkill, DiscoveryResult
from .skill_sync_github_service import ExtractedAuxFile

logger = logging.getLogger(__name__)

# Author name for a new skill when the syncing user has neither a name nor a username.
_FALLBACK_AUTHOR_NAME = "GitHub Sync"
_ACL_INHERIT_BATCH_SIZE = 500


class SkillSyncApplyService:
    """Reconcile discovered repository content with live Skill persistence.

    This service computes create, update, and stale-delete operations by upstream identity,
    applies each Skill and its files in an isolated transaction, manages Skill ACL changes,
    and returns an apply summary while allowing sibling items to continue after failure.
    It does not own job leases, execution phases, credentials, or GitHub I/O.

    Transactions run through ``with_transaction``, which retries transient errors (e.g. a
    WriteConflict with a concurrent writer) for up to 120 seconds. Each transaction body
    must therefore be safe to rerun: it re-reads the skill and its files, computes the
    next version from the committed document, and builds new documents on every attempt.
    """

    def __init__(self, acl_service: ACLService, user_service: UserService) -> None:
        self._acl_service = acl_service
        self._user_service = user_service

    async def _resolve_author_name(self, user_id: str) -> str:
        """Display name of the syncing user: name, else username, the same preference a manual skill create uses."""
        user = await self._user_service.get_user_by_user_id(user_id)
        author_name = ((user.name or "").strip() or (user.username or "").strip()) if user else ""
        if author_name:
            return author_name
        logger.warning("User %s has no name or username; new synced skills use a fallback author name", user_id)
        return _FALLBACK_AUTHOR_NAME

    async def apply_discovered_skills(
        self,
        *,
        source: SkillSyncSource,
        job: SkillSyncJob,
        discovery: DiscoveryResult,
        user_id: str,
        commit_sha: str,
        request_snapshot: SkillSyncFullRequestSnapshot,
    ) -> SkillSyncApplySummary:
        """Apply the repository snapshot as an item-isolated diff against live skills.

        A failed item is recorded and does not roll back successful siblings. Discovery
        errors with an upstream ID count as present, preventing parser failures from being
        misinterpreted as upstream deletion.
        """
        source_id_str = str(source.id)
        author_id = PydanticObjectId(user_id)
        author_name = await self._resolve_author_name(user_id)
        summary = SkillSyncApplySummary()
        existing_skills = await self.list_live_skills(source.id)
        existing_by_upstream: dict[str, Skill] = {}
        for skill in existing_skills:
            upstream_id = (skill.sourceMetadata or {}).get("upstreamId")
            if not upstream_id:
                logger.warning("Skill %s missing upstreamId in sourceMetadata, skipping from sync matching", skill.id)
                continue
            existing_by_upstream[upstream_id] = skill

        present_upstream_ids = {f"{source_id_str}:{skill.upstream_id}" for skill in discovery.skills}
        # Preserve a previously synced skill when this run found it but could not parse it.
        present_upstream_ids.update(
            f"{source_id_str}:{error.upstreamId}" for error in discovery.errors if error.upstreamId
        )
        now = datetime.now(UTC)

        stale_skills = [
            (upstream_id, existing_skill)
            for upstream_id, existing_skill in existing_by_upstream.items()
            if upstream_id not in present_upstream_ids
        ]
        await self._delete_stale_skills(stale_skills, summary, job)
        await self._apply_skill_changes(
            discovered_skills=discovery.skills,
            existing_by_upstream=existing_by_upstream,
            source_id_str=source_id_str,
            source=source,
            commit_sha=commit_sha,
            request_snapshot=request_snapshot,
            author_id=author_id,
            author_name=author_name,
            now=now,
            summary=summary,
            job=job,
        )
        return summary

    async def delete_source_skills(self, source: SkillSyncSource) -> SkillSyncApplySummary:
        """Delete every live child skill together with its files and ACL atomically."""
        summary = SkillSyncApplySummary()
        skills = await self.list_live_skills(source.id)
        outcomes = await run_bounded(
            skills,
            self._delete_skill,
            limit=settings.skill_sync_apply_max_concurrency,
        )
        failures: list[Exception] = []
        for outcome in outcomes:
            if outcome.ok:
                summary.skillsDeleted += 1
                summary.filesDeleted += outcome.result or 0
                continue
            logger.error(
                "Failed to delete source skill %s: %s",
                outcome.item.id,
                outcome.error,
                exc_info=outcome.exc_info,
            )
            if outcome.error is not None:
                failures.append(outcome.error)
        if failures:
            raise failures[0]
        return summary

    async def _delete_stale_skills(
        self,
        stale_skills: list[tuple[str, Skill]],
        summary: SkillSyncApplySummary,
        job: SkillSyncJob,
    ) -> None:
        async def _delete_one(item: tuple[str, Skill]) -> int:
            return await self._delete_skill(item[1])

        outcomes = await run_bounded(
            stale_skills,
            _delete_one,
            limit=settings.skill_sync_apply_max_concurrency,
        )
        for outcome in outcomes:
            upstream_id, skill = outcome.item
            if outcome.ok:
                summary.skillsDeleted += 1
                continue
            logger.error("Failed to delete skill %s: %s", skill.id, outcome.error, exc_info=outcome.exc_info)
            summary.skillsFailed += 1
            metadata = skill.sourceMetadata or {}
            job.skillErrors.append(
                SkillSyncSkillError(
                    skillPath=metadata.get("skillPath", upstream_id),
                    upstreamId=metadata.get("upstreamId", upstream_id),
                    errorCode=SkillSyncSkillErrorCode.DELETE_FAILED,
                    errorMessage=str(outcome.error),
                    phase=SkillSyncSkillErrorPhase.DELETE,
                )
            )

    async def _apply_skill_changes(
        self,
        *,
        discovered_skills: list[DiscoveredSkill],
        existing_by_upstream: dict[str, Skill],
        source_id_str: str,
        source: SkillSyncSource,
        commit_sha: str,
        request_snapshot: SkillSyncFullRequestSnapshot,
        author_id: PydanticObjectId,
        author_name: str,
        now: datetime,
        summary: SkillSyncApplySummary,
        job: SkillSyncJob,
    ) -> None:
        async def _apply_one(
            discovered: DiscoveredSkill,
        ) -> tuple[Literal["created", "updated", "deleted"], tuple[int, int, int]]:
            existing = existing_by_upstream.get(f"{source_id_str}:{discovered.upstream_id}")
            return await self._apply_discovered_skill(
                existing=existing,
                discovered=discovered,
                source=source,
                commit_sha=commit_sha,
                request_snapshot=request_snapshot,
                author_id=author_id,
                author_name=author_name,
                now=now,
            )

        outcomes = await run_bounded(
            discovered_skills,
            _apply_one,
            limit=settings.skill_sync_apply_max_concurrency,
        )
        for outcome in outcomes:
            discovered = outcome.item
            if not outcome.ok or outcome.result is None:
                logger.error(
                    "Failed to apply skill %s: %s",
                    discovered.upstream_id,
                    outcome.error,
                    exc_info=outcome.exc_info,
                )
                summary.skillsFailed += 1
                job.skillErrors.append(
                    SkillSyncSkillError(
                        skillPath=discovered.upstream_id,
                        upstreamId=discovered.upstream_id,
                        errorCode=SkillSyncSkillErrorCode.WRITE_FAILED,
                        errorMessage=str(outcome.error),
                        phase=SkillSyncSkillErrorPhase.APPLY,
                    )
                )
                continue

            outcome_kind, file_counts = outcome.result
            if outcome_kind == "deleted":
                summary.skillsSkippedDeleted += 1
            elif outcome_kind == "created":
                summary.skillsCreated += 1
                summary.filesCreated += file_counts[0] + file_counts[1]
            else:
                summary.skillsUpdated += 1
                summary.filesUpdated += file_counts[0]
                summary.filesCreated += file_counts[1]
                summary.filesDeleted += file_counts[2]

    @staticmethod
    async def list_live_skills(source_id: PydanticObjectId) -> list[Skill]:
        return await Skill.find({"source": SkillSource.GITHUB, "sourceMetadata.sourceId": str(source_id)}).to_list()

    @staticmethod
    async def build_source_stats(live_skills: list[Skill]) -> SkillSyncSourceStats:
        skill_ids = [skill.id for skill in live_skills]
        file_count = await SkillFile.find({"skillId": {"$in": skill_ids}}).count() if skill_ids else 0
        return SkillSyncSourceStats(skillCount=len(live_skills), fileCount=file_count)

    async def inherit_source_acl_to_skills(
        self,
        source: SkillSyncSource,
        skill_ids: list[PydanticObjectId],
    ) -> None:
        """Insert missing source ACL grants for child skills without overwriting grants."""
        if not skill_ids:
            return
        source_acl_entries = await RegistryAclEntry.find(
            {
                "resourceType": RegistryResourceType.SKILL_SYNC_SOURCE,
                "resourceId": source.id,
                "principalType": {"$ne": PrincipalType.PUBLIC},
                "principalId": {"$ne": None},
            }
        ).to_list()
        if not source_acl_entries:
            return
        existing_acl_entries = await RegistryAclEntry.find(
            {"resourceType": RegistryResourceType.SKILL, "resourceId": {"$in": skill_ids}}
        ).to_list()
        existing_index = {(str(entry.resourceId), str(entry.principalId)) for entry in existing_acl_entries}
        skill_roles = await RegistryAccessRole.find({"resourceType": RegistryResourceType.SKILL}).to_list()
        role_by_bits = {role.permBits: role.id for role in skill_roles}
        now = datetime.now(UTC)
        new_entries = []
        for skill_id in skill_ids:
            for source_entry in source_acl_entries:
                key = (str(skill_id), str(source_entry.principalId))
                if not source_entry.principalId or key in existing_index:
                    continue
                new_entries.append(
                    RegistryAclEntry(
                        principalType=source_entry.principalType,
                        principalId=source_entry.principalId,
                        resourceType=RegistryResourceType.SKILL,
                        resourceId=skill_id,
                        roleId=role_by_bits.get(source_entry.permBits),
                        permBits=source_entry.permBits,
                        grantedAt=now,
                        createdAt=now,
                        updatedAt=now,
                    )
                )
        for offset in range(0, len(new_entries), _ACL_INHERIT_BATCH_SIZE):
            await RegistryAclEntry.insert_many(new_entries[offset : offset + _ACL_INHERIT_BATCH_SIZE], ordered=False)

    async def _delete_skill(self, skill: Skill) -> int:
        """Remove one skill together with its files and ACL in one transaction.

        Hard delete matches how federation reconciles stale children and how a manual skill
        delete behaves, so no reader can resurrect a tombstone by forgetting a filter. Safe
        because an empty discovery never reaches apply and a skill this run failed to parse
        is never treated as stale.
        """

        async def _delete(session: AsyncClientSession) -> int:
            result = await SkillFile.find({"skillId": skill.id}).delete(session=session)
            await delete_skill_scan_state(skill.id, session=session)
            await skill.delete(session=session)
            await self._acl_service.delete_acl_entries_for_resource(
                resource_type=RegistryResourceType.SKILL.value,
                resource_id=skill.id,
                session=session,
            )
            return result.deleted_count if result else 0

        async with MongoDB.get_client().start_session() as session:
            return await session.with_transaction(_delete)

    async def _apply_discovered_skill(
        self,
        *,
        existing: Skill | None,
        discovered: DiscoveredSkill,
        source: SkillSyncSource,
        commit_sha: str,
        request_snapshot: SkillSyncFullRequestSnapshot,
        author_id: PydanticObjectId,
        author_name: str,
        now: datetime,
    ) -> tuple[Literal["created", "updated", "deleted"], tuple[int, int, int]]:
        """Create or update one skill and synchronize all auxiliary files atomically."""

        async def _write(
            session: AsyncClientSession,
        ) -> tuple[Literal["created", "updated", "deleted"], tuple[int, int, int]]:
            if existing is None:
                skill = await self._create_skill(
                    discovered,
                    source,
                    commit_sha,
                    request_snapshot,
                    author_id,
                    author_name,
                    now,
                    session=session,
                )
                outcome_kind: Literal["created", "updated"] = "created"
            else:
                fresh = await Skill.find_one({"_id": existing.id}, session=session)
                if fresh is None:
                    return "deleted", (0, 0, 0)
                await self._update_skill(
                    fresh,
                    discovered,
                    commit_sha,
                    request_snapshot,
                    now,
                    version=(fresh.version or 0) + 1,
                    session=session,
                )
                skill = fresh
                outcome_kind = "updated"
            file_counts = await self._sync_skill_files(skill.id, discovered, now, session=session)
            await enqueue_skill_scan(
                skill.id,
                trigger=SkillScanTriggerType.AUTO,
                requested_by=None,
                session=session,
            )
            return outcome_kind, file_counts

        async with MongoDB.get_client().start_session() as session:
            return await session.with_transaction(_write)

    async def _create_skill(
        self,
        discovered: DiscoveredSkill,
        source: SkillSyncSource,
        commit_sha: str,
        request_snapshot: SkillSyncFullRequestSnapshot,
        author_id: PydanticObjectId,
        author_name: str,
        now: datetime,
        *,
        session: AsyncClientSession,
    ) -> Skill:
        skill = Skill(
            name=discovered.name,
            description=discovered.description,
            body=discovered.body,
            frontmatter=discovered.frontmatter,
            userInvocable=discovered.user_invocable,
            disableModelInvocation=discovered.disable_model_invocation,
            allowedTools=discovered.allowed_tools,
            author=author_id,
            authorName=author_name,
            source=SkillSource.GITHUB,
            sourceMetadata={
                "provider": "github",
                "sourceId": str(source.id),
                "upstreamId": f"{source.id}:{discovered.upstream_id}",
                "skillPath": discovered.upstream_id,
                "owner": request_snapshot.owner,
                "repo": request_snapshot.repo,
                "ref": request_snapshot.ref,
                "commitSha": commit_sha,
                "syncedAt": now.isoformat(),
                "syncStatus": "synced",
            },
            enabled=True,
            createdByRegistry=True,
            fileCount=len(discovered.files),
            version=1,
            createdAt=now,
            updatedAt=now,
        )
        await skill.insert(session=session)
        await self._acl_service.grant_permission(
            principal_type=PrincipalType.USER,
            principal_id=author_id,
            resource_type=RegistryResourceType.SKILL.value,
            resource_id=skill.id,
            perm_bits=RoleBits.OWNER,
            session=session,
        )
        return skill

    @staticmethod
    async def _update_skill(
        existing: Skill,
        discovered: DiscoveredSkill,
        commit_sha: str,
        request_snapshot: SkillSyncFullRequestSnapshot,
        now: datetime,
        *,
        version: int,
        session: AsyncClientSession,
    ) -> None:
        snapshot = existing.updatedAt
        existing.description = discovered.description
        existing.body = discovered.body
        existing.frontmatter = discovered.frontmatter
        existing.userInvocable = discovered.user_invocable
        existing.disableModelInvocation = discovered.disable_model_invocation
        existing.allowedTools = discovered.allowed_tools
        existing.fileCount = len(discovered.files)
        existing.sourceMetadata = {
            **(existing.sourceMetadata or {}),
            "commitSha": commit_sha,
            "owner": request_snapshot.owner,
            "repo": request_snapshot.repo,
            "ref": request_snapshot.ref,
            "syncedAt": now.isoformat(),
            "syncStatus": "synced",
        }
        existing.version = version
        existing.updatedAt = now
        written = await guarded_set(existing, expected={"updatedAt": snapshot}, session=session)
        if not written:
            raise ConcurrentModificationException(f"Skill {existing.id} was modified concurrently")

    @staticmethod
    def _new_skill_file(
        skill_id: PydanticObjectId,
        auxiliary_file: ExtractedAuxFile,
        raw: bytes,
        now: datetime,
    ) -> SkillFile:
        """Build a SkillFile stored the way Registry stores its own files: raw bytes inline in `body`."""
        return SkillFile(
            skillId=skill_id,
            relativePath=auxiliary_file.relative_path,
            source=REGISTRY_SKILL_FILE_SOURCE,
            mimeType=guess_mime_type(auxiliary_file.relative_path),
            bytes=auxiliary_file.size,
            content=None,
            body=raw,
            isBinary=not is_text_content(raw),
            isExecutable=auxiliary_file.is_executable,
            createdAt=now,
            updatedAt=now,
        )

    @staticmethod
    async def _sync_skill_files(
        skill_id: PydanticObjectId,
        discovered: DiscoveredSkill,
        now: datetime,
        *,
        session: AsyncClientSession,
    ) -> tuple[int, int, int]:
        existing_files = await SkillFile.find({"skillId": skill_id}, session=session).to_list()
        existing_by_path = {skill_file.relativePath: skill_file for skill_file in existing_files}
        discovered_paths: set[str] = set()
        updated = created = deleted = 0
        for auxiliary_file in discovered.files:
            relative_path = auxiliary_file.relative_path
            discovered_paths.add(relative_path)
            raw = auxiliary_file.absolute_path.read_bytes()
            existing_file = existing_by_path.get(relative_path)
            if existing_file is None:
                await SkillSyncApplyService._new_skill_file(skill_id, auxiliary_file, raw, now).insert(session=session)
                created += 1
                continue
            if existing_file.source != REGISTRY_SKILL_FILE_SOURCE:
                # Written by an earlier build (source "github-sync", text in `content`). Replace it rather
                # than update in place: save() skips None fields, so the old `content` would stay behind.
                await existing_file.delete(session=session)
                await SkillSyncApplyService._new_skill_file(skill_id, auxiliary_file, raw, now).insert(session=session)
                updated += 1
                continue
            existing_file.body = raw
            existing_file.mimeType = guess_mime_type(relative_path)
            existing_file.bytes = auxiliary_file.size
            existing_file.isBinary = not is_text_content(raw)
            existing_file.isExecutable = auxiliary_file.is_executable
            existing_file.updatedAt = now
            await existing_file.save(session=session)
            updated += 1
        for path, existing_file in existing_by_path.items():
            if path not in discovered_paths:
                await existing_file.delete(session=session)
                deleted += 1
        return updated, created, deleted
