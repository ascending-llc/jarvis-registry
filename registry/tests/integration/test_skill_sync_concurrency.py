"""Real-Mongo concurrency tests for AS-2065 conditional writes in the skills domain."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from beanie import PydanticObjectId, init_beanie
from fakeredis import FakeAsyncRedis
from fastapi import HTTPException
from httpx2 import Response
from pymongo import AsyncMongoClient

from registry.schemas.acl_schema import ResourcePermissions
from registry.schemas.skill_api_schemas import SkillUpdateRequest
from registry.services.skill_service import SkillService
from registry.services.skill_sync_apply_service import SkillSyncApplyService
from registry.services.skill_sync_discovery_service import DiscoveredSkill, DiscoveryResult
from registry.services.skill_sync_execution_service import SkillSyncExecutionService
from registry.services.skill_sync_github_service import ExtractedAuxFile
from registry.services.skill_sync_job_service import SkillSyncJobService
from registry.services.skill_sync_oauth_service import SkillSyncOAuthService
from registry.services.skill_sync_service import SkillSyncService
from registry.services.skill_sync_source_crud_service import SkillSyncSourceCrudService
from registry.services.skill_sync_token_service import (
    SkillSyncTokenService,
    build_skill_sync_token_identifier,
)
from registry.utils.crypto_utils import encrypt_value
from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.database.leased_job import Lease
from registry_pkgs.database.mongodb import MongoDB
from registry_pkgs.models import (
    ExtendedSkill,
    ExtendedSkillFile,
    SkillSource,
    Token,
)
from registry_pkgs.models.enums import (
    SkillSyncJobPhase,
    SkillSyncJobStatus,
    SkillSyncJobType,
    SkillSyncSourceStatus,
    SkillSyncStatus,
    SkillSyncTriggerType,
)
from registry_pkgs.models.skill_scan_job import SkillScanJob
from registry_pkgs.models.skill_scan_result import SkillScanResult
from registry_pkgs.models.skill_sync_job import (
    SkillSyncDiscoverySummary,
    SkillSyncFullRequestSnapshot,
    SkillSyncJob,
)
from registry_pkgs.models.skill_sync_source import SkillSyncSource
from registry_pkgs.models.token_type import TokenType
from registry_pkgs.oauth.flow_state_manager import FlowStateManager
from registry_pkgs.oauth.schemas import OAuthTokens

_BEANIE_MODELS = [
    SkillSyncSource,
    ExtendedSkill,
    ExtendedSkillFile,
    SkillSyncJob,
    SkillScanJob,
    SkillScanResult,
    Token,
]


@asynccontextmanager
async def _mongo_database(monkeypatch) -> AsyncIterator[tuple[AsyncMongoClient, object]]:
    uri = os.environ.get("MONGO_INTEGRATION_URI")
    if not uri:
        pytest.skip("Set MONGO_INTEGRATION_URI to run real-Mongo concurrency tests")

    database_name = f"skill_sync_concurrency_test_{uuid4().hex}"
    client = AsyncMongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000)
    database = client[database_name]
    await init_beanie(database=database, document_models=_BEANIE_MODELS)
    monkeypatch.setattr(MongoDB, "get_client", lambda: client)
    try:
        yield client, database
    finally:
        await client.drop_database(database_name)
        await client.close()


async def _seed_source(
    *,
    sync_status: SkillSyncStatus = SkillSyncStatus.IDLE,
    config_revision: int = 1,
) -> SkillSyncSource:
    source = SkillSyncSource(
        displayName="Initial Source",
        owner="acme",
        repo="skills",
        ref="main",
        paths=["skills"],
        configRevision=config_revision,
        githubAppClientId="client-id",
        githubAppClientSecretEncrypted=encrypt_value("client-secret"),
        status=SkillSyncSourceStatus.ACTIVE,
        syncStatus=sync_status,
    )
    await source.insert()
    return source


async def _seed_full_sync_job(source: SkillSyncSource, *, user_id: str) -> tuple[SkillSyncJob, Lease]:
    now = datetime.now(UTC)
    lease_token = f"tok-{uuid4().hex}"
    job = SkillSyncJob(
        sourceId=source.id,
        jobType=SkillSyncJobType.FULL_SYNC,
        triggerType=SkillSyncTriggerType.MANUAL,
        triggeredBy=user_id,
        status=SkillSyncJobStatus.SYNCING,
        phase=SkillSyncJobPhase.QUEUED,
        requestSnapshot=SkillSyncFullRequestSnapshot(
            owner=source.owner,
            repo=source.repo,
            ref=source.ref,
            paths=source.paths,
            configRevision=source.configRevision,
        ),
        leaseOwner="worker-1",
        leaseToken=lease_token,
        leaseExpiresAt=now + timedelta(minutes=5),
        heartbeatAt=now,
        attemptCount=1,
    )
    await job.insert()
    lease = Lease(doc_id=job.id, owner="worker-1", token=lease_token, expires_at=job.leaseExpiresAt)
    return job, lease


def _discovered_skill(
    tmp_path: Path, *, name: str = "demo-skill", description: str = "Synced description"
) -> DiscoveredSkill:
    aux_path = tmp_path / "helper.txt"
    aux_path.write_text("helper-content", encoding="utf-8")
    return DiscoveredSkill(
        upstream_id=f"skills/{name}",
        name=name,
        description=description,
        body="# Synced body",
        frontmatter={"license": "MIT"},
        user_invocable=True,
        disable_model_invocation=False,
        allowed_tools=["Read"],
        files=[
            ExtractedAuxFile(
                relative_path="helper.txt",
                absolute_path=aux_path,
                size=len("helper-content"),
                is_executable=False,
            )
        ],
    )


def _noop_acl_service() -> MagicMock:
    acl = MagicMock()
    acl.check_user_permission = AsyncMock(
        return_value=ResourcePermissions(VIEW=True, EDIT=True, DELETE=True, SHARE=True)
    )
    acl.grant_permission = AsyncMock()
    acl.delete_acl_entries_for_resource = AsyncMock()
    return acl


def _stub_user_service() -> MagicMock:
    user_service = MagicMock()
    user_service.get_user_by_user_id = AsyncMock(return_value=SimpleNamespace(name="Sync User", username="syncuser"))
    return user_service


@pytest.mark.asyncio
async def test_problem_1_job_finalize_preserves_concurrent_source_put(monkeypatch, tmp_path: Path) -> None:
    async with _mongo_database(monkeypatch) as (_client, database):
        user_id = str(PydanticObjectId())
        source = await _seed_source(sync_status=SkillSyncStatus.PENDING, config_revision=1)
        job, lease = await _seed_full_sync_job(source, user_id=user_id)

        async def download_with_competing_edit(**_kwargs) -> str:
            await database.skill_sync_sources.update_one(
                {"_id": source.id},
                {"$set": {"displayName": "Edited During Sync", "ref": "release", "configRevision": 2}},
            )
            return "a" * 40

        discovered = _discovered_skill(tmp_path)
        discovery_service = MagicMock()
        discovery_service.discover_skills.return_value = DiscoveryResult(
            skills=[discovered],
            errors=[],
            summary=SkillSyncDiscoverySummary(discoveredSkillCount=1, discoveredFileCount=1),
        )
        github_service = MagicMock(
            download_tarball=AsyncMock(side_effect=download_with_competing_edit),
            extract_skill_folders=MagicMock(return_value=MagicMock()),
        )
        apply_service = SkillSyncApplyService(acl_service=_noop_acl_service(), user_service=_stub_user_service())
        apply_service.inherit_source_acl_to_skills = AsyncMock()
        execution = SkillSyncExecutionService(
            source_crud_service=SkillSyncSourceCrudService(),
            token_service=MagicMock(
                resolve_access_token=AsyncMock(return_value="gh-token"),
                delete_user_access_token=AsyncMock(),
                delete_source_tokens=AsyncMock(),
            ),
            github_service=github_service,
            discovery_service=discovery_service,
            apply_service=apply_service,
            acl_service=_noop_acl_service(),
        )

        await execution.run_claimed_job(job, lease)

        stored = await SkillSyncSource.get(source.id)
        assert stored is not None
        assert stored.syncStatus == SkillSyncStatus.SUCCESS.value
        assert stored.lastSync is not None
        assert stored.lastSync.commitSha == "a" * 40
        assert stored.displayName == "Edited During Sync"
        assert stored.ref == "release"
        assert stored.configRevision == 2


@pytest.mark.asyncio
async def test_problem_2_put_loaded_while_syncing_does_not_overwrite_success(monkeypatch) -> None:
    async with _mongo_database(monkeypatch) as (_client, database):
        source = await _seed_source(sync_status=SkillSyncStatus.SYNCING, config_revision=1)
        crud = SkillSyncSourceCrudService()
        loaded_for_put = await crud.get_source(str(source.id))
        assert loaded_for_put is not None

        # Simulate the sync job finalizing to SUCCESS while PUT is in flight.
        await database.skill_sync_sources.update_one(
            {"_id": source.id},
            {"$set": {"syncStatus": SkillSyncStatus.SUCCESS.value}},
        )

        await crud.update_source(loaded_for_put, {"displayName": "Renamed During Finalize"}, updated_by="user-1")

        stored = await SkillSyncSource.get(source.id)
        assert stored is not None
        assert stored.displayName == "Renamed During Finalize"
        assert stored.syncStatus == SkillSyncStatus.SUCCESS.value


@pytest.mark.asyncio
async def test_sync_start_after_config_change_fails_job_and_does_not_mark_syncing(monkeypatch) -> None:
    async with _mongo_database(monkeypatch) as (_client, database):
        user_id = str(PydanticObjectId())
        source = await _seed_source(sync_status=SkillSyncStatus.PENDING, config_revision=1)
        job, lease = await _seed_full_sync_job(source, user_id=user_id)

        async def resolve_token_with_config_change(**_kwargs) -> str:
            await database.skill_sync_sources.update_one(
                {"_id": source.id},
                {"$set": {"configRevision": 2, "ref": "new-branch"}},
            )
            return "gh-token"

        github_service = MagicMock(download_tarball=AsyncMock())
        execution = SkillSyncExecutionService(
            source_crud_service=SkillSyncSourceCrudService(),
            token_service=MagicMock(resolve_access_token=AsyncMock(side_effect=resolve_token_with_config_change)),
            github_service=github_service,
            discovery_service=MagicMock(),
            apply_service=MagicMock(),
            acl_service=_noop_acl_service(),
        )

        await execution.run_claimed_job(job, lease)

        stored_job = await SkillSyncJob.get(job.id)
        stored_source = await SkillSyncSource.get(source.id)
        assert stored_job is not None
        assert stored_job.status == SkillSyncJobStatus.FAILED.value
        assert stored_job.error == "Source configuration changed before execution"
        assert stored_source is not None
        assert stored_source.syncStatus == SkillSyncStatus.FAILED.value
        assert stored_source.syncMessage == "Source configuration changed before execution"
        assert stored_source.ref == "new-branch"
        github_service.download_tarball.assert_not_awaited()


@pytest.mark.asyncio
async def test_reclaimed_job_whose_source_is_already_syncing_starts_normally(monkeypatch, tmp_path: Path) -> None:
    async with _mongo_database(monkeypatch):
        user_id = str(PydanticObjectId())
        source = await _seed_source(sync_status=SkillSyncStatus.SYNCING, config_revision=1)
        job, lease = await _seed_full_sync_job(source, user_id=user_id)

        discovered = _discovered_skill(tmp_path)
        discovery_service = MagicMock()
        discovery_service.discover_skills.return_value = DiscoveryResult(
            skills=[discovered],
            errors=[],
            summary=SkillSyncDiscoverySummary(discoveredSkillCount=1, discoveredFileCount=1),
        )
        github_service = MagicMock(
            download_tarball=AsyncMock(return_value="b" * 40),
            extract_skill_folders=MagicMock(return_value=MagicMock()),
        )
        apply_service = SkillSyncApplyService(acl_service=_noop_acl_service(), user_service=_stub_user_service())
        apply_service.inherit_source_acl_to_skills = AsyncMock()
        execution = SkillSyncExecutionService(
            source_crud_service=SkillSyncSourceCrudService(),
            token_service=MagicMock(resolve_access_token=AsyncMock(return_value="gh-token")),
            github_service=github_service,
            discovery_service=discovery_service,
            apply_service=apply_service,
            acl_service=_noop_acl_service(),
        )

        await execution.run_claimed_job(job, lease)

        stored_source = await SkillSyncSource.get(source.id)
        assert stored_source is not None
        assert stored_source.syncStatus == SkillSyncStatus.SUCCESS.value


@pytest.mark.asyncio
async def test_trigger_sync_with_put_after_token_resolution_raises_and_creates_no_job(monkeypatch) -> None:
    async with _mongo_database(monkeypatch) as (_client, database):
        user_id = str(PydanticObjectId())
        source = await _seed_source(sync_status=SkillSyncStatus.IDLE, config_revision=1)
        crud = SkillSyncSourceCrudService()
        loaded = await crud.get_source(str(source.id))
        assert loaded is not None

        async def resolve_with_competing_put(**_kwargs) -> str:
            await database.skill_sync_sources.update_one(
                {"_id": source.id},
                {"$set": {"configRevision": 2, "ref": "updated"}},
            )
            return "gh-token"

        sync_service = SkillSyncService(
            source_crud_service=crud,
            job_service=SkillSyncJobService(),
            token_service=MagicMock(resolve_access_token=AsyncMock(side_effect=resolve_with_competing_put)),
            github_service=MagicMock(),
        )

        with pytest.raises(ConcurrentModificationException):
            await sync_service.trigger_sync(source=loaded, user_id=user_id, trigger_type=SkillSyncTriggerType.MANUAL)

        assert await SkillSyncJob.find({"sourceId": source.id}).count() == 0


@pytest.mark.asyncio
async def test_problem_3_apply_preserves_user_fields_and_computes_version_from_stored(
    monkeypatch, tmp_path: Path
) -> None:
    async with _mongo_database(monkeypatch) as (_client, database):
        user_id = str(PydanticObjectId())
        source = await _seed_source()
        skill = ExtendedSkill(
            name="demo-skill",
            description="old description",
            body="old body",
            author=PydanticObjectId(user_id),
            authorName="User",
            source=SkillSource.GITHUB,
            sourceMetadata={"sourceId": str(source.id), "upstreamId": f"{source.id}:skills/demo-skill"},
            enabled=True,
            createdByRegistry=True,
            version=2,
            createdAt=datetime.now(UTC),
            updatedAt=datetime.now(UTC),
        )
        await skill.insert()

        apply_service = SkillSyncApplyService(acl_service=_noop_acl_service(), user_service=_stub_user_service())
        original_list = apply_service.list_live_skills

        async def list_then_compete(source_id: PydanticObjectId) -> list[ExtendedSkill]:
            skills = await original_list(source_id)
            await database.skills.update_one(
                {"_id": skill.id},
                {"$set": {"enabled": False, "name": "renamed", "version": 5, "updatedAt": datetime.now(UTC)}},
            )
            return skills

        monkeypatch.setattr(apply_service, "list_live_skills", list_then_compete)
        job = SkillSyncJob(
            sourceId=source.id,
            jobType=SkillSyncJobType.FULL_SYNC,
            triggeredBy=user_id,
            requestSnapshot=SkillSyncFullRequestSnapshot(
                owner=source.owner, repo=source.repo, ref=source.ref, paths=source.paths, configRevision=1
            ),
        )
        summary = await apply_service.apply_discovered_skills(
            source=source,
            job=job,
            discovery=DiscoveryResult(
                skills=[_discovered_skill(tmp_path, description="new synced description")],
                errors=[],
                summary=SkillSyncDiscoverySummary(discoveredSkillCount=1),
            ),
            user_id=user_id,
            commit_sha="c" * 40,
            request_snapshot=job.requestSnapshot,
        )

        stored = await ExtendedSkill.get(skill.id)
        assert stored is not None
        assert summary.skillsUpdated == 1
        assert stored.description == "new synced description"
        assert stored.enabled is False
        assert stored.name == "renamed"
        assert stored.version == 6


@pytest.mark.asyncio
async def test_problem_3_deleted_skill_is_skipped_not_reinserted(monkeypatch, tmp_path: Path) -> None:
    async with _mongo_database(monkeypatch) as (_client, database):
        user_id = str(PydanticObjectId())
        source = await _seed_source()
        skill = ExtendedSkill(
            name="demo-skill",
            description="old",
            body="old",
            author=PydanticObjectId(user_id),
            authorName="User",
            source=SkillSource.GITHUB,
            sourceMetadata={"sourceId": str(source.id), "upstreamId": f"{source.id}:skills/demo-skill"},
            enabled=True,
            createdByRegistry=True,
            version=1,
            createdAt=datetime.now(UTC),
            updatedAt=datetime.now(UTC),
        )
        await skill.insert()

        apply_service = SkillSyncApplyService(acl_service=_noop_acl_service(), user_service=_stub_user_service())
        original_list = apply_service.list_live_skills

        async def list_then_delete(source_id: PydanticObjectId) -> list[ExtendedSkill]:
            skills = await original_list(source_id)
            await database.skills.delete_one({"_id": skill.id})
            return skills

        monkeypatch.setattr(apply_service, "list_live_skills", list_then_delete)
        job = SkillSyncJob(
            sourceId=source.id,
            jobType=SkillSyncJobType.FULL_SYNC,
            triggeredBy=user_id,
            requestSnapshot=SkillSyncFullRequestSnapshot(
                owner=source.owner, repo=source.repo, ref=source.ref, paths=source.paths, configRevision=1
            ),
        )
        summary = await apply_service.apply_discovered_skills(
            source=source,
            job=job,
            discovery=DiscoveryResult(
                skills=[_discovered_skill(tmp_path)],
                errors=[],
                summary=SkillSyncDiscoverySummary(discoveredSkillCount=1),
            ),
            user_id=user_id,
            commit_sha="d" * 40,
            request_snapshot=job.requestSnapshot,
        )

        assert summary.skillsSkippedDeleted == 1
        assert summary.skillsFailed == 0
        assert await ExtendedSkill.get(skill.id) is None
        assert await ExtendedSkillFile.find({"skillId": skill.id}).count() == 0


@pytest.mark.asyncio
async def test_toggle_and_update_skill_raise_409_against_competing_write(monkeypatch) -> None:
    async with _mongo_database(monkeypatch) as (_client, database):
        user_id = str(PydanticObjectId())
        skill = ExtendedSkill(
            name="race-skill",
            description="initial",
            body="# body",
            author=PydanticObjectId(user_id),
            authorName="User",
            source=SkillSource.INLINE,
            enabled=True,
            createdByRegistry=True,
            version=1,
            createdAt=datetime.now(UTC),
            updatedAt=datetime.now(UTC) - timedelta(seconds=10),
        )
        await skill.insert()

        # Race toggle_skill
        acl_toggle = _noop_acl_service()

        async def compete_during_toggle(**_kwargs):
            await database.skills.update_one(
                {"_id": skill.id},
                {"$set": {"description": "competing-toggle-write", "updatedAt": datetime.now(UTC)}},
            )
            return ResourcePermissions(VIEW=True, EDIT=True, DELETE=True, SHARE=True)

        acl_toggle.check_user_permission = AsyncMock(side_effect=compete_during_toggle)
        service_toggle = SkillService(acl_toggle, _stub_user_service())
        with pytest.raises(HTTPException) as toggle_exc:
            await service_toggle.toggle_skill(skill.id, False, user_id)
        assert toggle_exc.value.status_code == 409
        assert toggle_exc.value.detail["error"] == "concurrent_modification"
        stored = await ExtendedSkill.get(skill.id)
        assert stored is not None
        assert stored.enabled is True
        assert stored.description == "competing-toggle-write"

        # Race update_skill
        acl_update = _noop_acl_service()

        async def compete_during_update(**_kwargs):
            await database.skills.update_one(
                {"_id": skill.id},
                {
                    "$set": {
                        "description": "competing-update-write",
                        "updatedAt": datetime.now(UTC) + timedelta(seconds=1),
                    }
                },
            )
            return ResourcePermissions(VIEW=True, EDIT=True, DELETE=True, SHARE=True)

        acl_update.check_user_permission = AsyncMock(side_effect=compete_during_update)
        service_update = SkillService(acl_update, _stub_user_service())
        with pytest.raises(HTTPException) as update_exc:
            await service_update.update_skill(skill.id, SkillUpdateRequest(description="stale-edit"), user_id)
        assert update_exc.value.status_code == 409
        assert update_exc.value.detail["error"] == "concurrent_modification"
        stored_after_update = await ExtendedSkill.get(skill.id)
        assert stored_after_update is not None
        assert stored_after_update.description == "competing-update-write"


@pytest.mark.asyncio
async def test_problem_4_stale_token_refresh_and_oauth_callback_store_no_tokens(monkeypatch) -> None:
    async with _mongo_database(monkeypatch) as (_client, database):
        user_id = str(PydanticObjectId())
        source = await _seed_source(config_revision=1)
        identifier = build_skill_sync_token_identifier(source.id)

        # Seed an expired access token and a valid refresh token.
        await Token(
            userId=PydanticObjectId(user_id),
            type=TokenType.SKILL_SYNC_GITHUB_ACCESS.value,
            identifier=identifier,
            token=encrypt_value("old-access"),
            expiresAt=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=5),
        ).insert()
        await Token(
            userId=PydanticObjectId(user_id),
            type=TokenType.SKILL_SYNC_GITHUB_REFRESH.value,
            identifier=identifier,
            token=encrypt_value("old-refresh"),
            expiresAt=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1),
        ).insert()

        token_service = SkillSyncTokenService(client_factory=MagicMock())

        async def refresh_while_credentials_rotate(**_kwargs) -> OAuthTokens:
            await database.skill_sync_sources.update_one({"_id": source.id}, {"$set": {"configRevision": 2}})
            await token_service.delete_source_tokens(source.id)
            return OAuthTokens(access_token="new-access", refresh_token="new-refresh", expires_in=3600)

        monkeypatch.setattr(token_service, "refresh_tokens", AsyncMock(side_effect=refresh_while_credentials_rotate))

        resolved = await token_service.resolve_access_token(
            user_id=user_id,
            source_id=source.id,
            client_id=source.githubAppClientId,
            client_secret="client-secret",
            expected_config_revision=1,
        )
        assert resolved is None
        assert await Token.find({"identifier": identifier}).count() == 0

        # Same scenario via SkillSyncOAuthService.exchange_callback.
        flow_manager = MagicMock(spec=FlowStateManager)
        flow_manager.decode_state.side_effect = FlowStateManager.decode_state
        state = FlowStateManager.encode_state("flow-1", "sec-token")
        flow_manager.consume_flow = AsyncMock(
            return_value=SimpleNamespace(server_id=str(source.id), user_id=user_id, code_verifier="verifier")
        )
        http_client = MagicMock()
        http_client.__aenter__.return_value = http_client
        http_client.post = AsyncMock(
            return_value=Response(200, json={"access_token": "oauth-access"}, request=MagicMock())
        )
        oauth_service = SkillSyncOAuthService(
            flow_state_manager=flow_manager,
            token_service=token_service,
            client_factory=lambda: http_client,
            redis_client=FakeAsyncRedis(decode_responses=True),
            redis_key_prefix="test",
        )
        # `source` still carries configRevision=1 while DB has configRevision=2.
        with pytest.raises(ValueError, match="configuration changed during authorization"):
            await oauth_service.exchange_callback(
                source=source,
                user_id=user_id,
                code="code",
                state=state,
                redirect_uri="https://registry.example/callback",
            )
        assert await Token.find({"identifier": identifier}).count() == 0
