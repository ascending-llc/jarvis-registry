from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from beanie import PydanticObjectId
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient, Response

from registry.api.v1.skill_sync.skill_sync_source_routes import router
from registry.app_factory import _configure_middleware
from registry.auth.dependencies import get_current_user
from registry.container import RegistryContainer
from registry.core.config import settings
from registry.deps import (
    get_acl_service,
    get_skill_sync_job_service,
    get_skill_sync_oauth_service,
    get_skill_sync_service,
    get_skill_sync_source_crud_service,
    get_skill_sync_token_service,
)
from registry.schemas.acl_schema import ResourcePermissions
from registry.services.skill_sync_oauth_service import SkillSyncFlow
from registry.services.skill_sync_service import ConnectionCheckResult, SkillSyncService, SyncTriggerResult
from registry.services.skill_sync_source_crud_service import SkillSyncSourceCrudService
from registry.services.skill_sync_token_service import SkillSyncTokenService
from registry.utils.crypto_utils import encrypt_value
from registry_pkgs.models.enums import (
    SkillSyncJobPhase,
    SkillSyncJobStatus,
    SkillSyncJobType,
    SkillSyncProviderType,
    SkillSyncSkillErrorCode,
    SkillSyncSourceStatus,
    SkillSyncStatus,
    SkillSyncTriggerType,
)
from registry_pkgs.models.extended_access_role import RegistryResourceType
from registry_pkgs.models.skill_sync_job import (
    SkillSyncApplySummary,
    SkillSyncDiscoverySummary,
    SkillSyncFullRequestSnapshot,
    SkillSyncSkillError,
)
from registry_pkgs.models.skill_sync_source import SkillSyncSourceStats
from registry_pkgs.oauth.schemas import OAuthFlowStatus
from tests.oauth_callback_support import sign_in

USER_ID = "000000000000000000000111"
OTHER_USER_ID = "000000000000000000000222"
_VIEW_PERMS = ResourcePermissions(VIEW=True)


def _make_source(source_id=None, **overrides):
    now = datetime.now(UTC)
    defaults = {
        "id": source_id or PydanticObjectId(),
        "providerType": SkillSyncProviderType.GITHUB,
        "displayName": "Skills",
        "description": None,
        "tags": [],
        "owner": "octocat",
        "repo": "skills",
        "ref": "main",
        "paths": ["skills"],
        "configRevision": 1,
        "githubAppClientId": "client",
        "githubAppClientSecretEncrypted": "encrypted",
        "status": SkillSyncSourceStatus.ACTIVE,
        "syncStatus": SkillSyncStatus.IDLE,
        "syncMessage": None,
        "stats": SkillSyncSourceStats(),
        "lastSync": None,
        "createdBy": USER_ID,
        "updatedBy": USER_ID,
        "createdAt": now,
        "updatedAt": now,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _make_job(source_id, **overrides):
    now = datetime.now(UTC)
    defaults = {
        "id": PydanticObjectId(),
        "sourceId": source_id,
        "jobType": SkillSyncJobType.FULL_SYNC,
        "triggerType": SkillSyncTriggerType.MANUAL,
        "status": SkillSyncJobStatus.PENDING,
        "phase": SkillSyncJobPhase.QUEUED,
        "requestSnapshot": SkillSyncFullRequestSnapshot(
            owner="octocat",
            repo="skills",
            ref="main",
            paths=["skills"],
            configRevision=1,
        ),
        "discoverySummary": SkillSyncDiscoverySummary(),
        "applySummary": SkillSyncApplySummary(),
        "skillErrors": [],
        "errorCode": None,
        "error": None,
        "startedAt": None,
        "finishedAt": None,
        "createdAt": now,
        "updatedAt": now,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _assert_permission_checked(ctx: SimpleNamespace, required_permission: str) -> None:
    ctx.acl_service.check_user_permission.assert_awaited_once_with(
        user_id=PydanticObjectId(USER_ID),
        resource_type=RegistryResourceType.SKILL_SYNC_SOURCE,
        resource_id=ctx.source.id,
        required_permission=required_permission,
    )


@pytest.fixture
def skill_sync_route_context():
    app = FastAPI()
    app.include_router(router)
    source = _make_source()
    job = _make_job(source.id)
    source_service = MagicMock()
    source_service.get_source = AsyncMock(return_value=source)
    source_service.get_recent_jobs = AsyncMock(return_value=[])
    source_service.list_sources = AsyncMock(return_value=([source], 1))
    source_service.update_source = AsyncMock(return_value=(source, {"displayName"}))
    source_service.mark_sync_pending = AsyncMock(return_value=source)
    source_service.mark_sync_failed = AsyncMock(return_value=source)
    source_service.mark_deleting = AsyncMock(return_value=source)
    source_service.restore_after_delete_failure = AsyncMock(return_value=source)
    job_service = MagicMock()
    job_service.get_job = AsyncMock(return_value=job)
    job_service.get_active_job = AsyncMock(return_value=None)
    job_service.create_job = AsyncMock(return_value=job)
    token_service = MagicMock()
    token_service.resolve_access_token = AsyncMock(return_value=None)
    token_service.delete_source_tokens = AsyncMock()
    token_service.is_connected = AsyncMock(return_value=False)
    oauth_service = MagicMock()
    oauth_service.create_authorization_url = AsyncMock()
    oauth_service.resolve_flow = AsyncMock(return_value=SkillSyncFlow(source_id=str(source.id), user_id=USER_ID))
    oauth_service.resolve_completed_source_id = AsyncMock(return_value=None)
    oauth_service.exchange_callback = AsyncMock(return_value=USER_ID)
    oauth_service.create_authorization_url.return_value = "https://github.com/login/oauth/authorize?state=test"
    acl_service = MagicMock()
    acl_service.check_user_permission = AsyncMock(return_value=_VIEW_PERMS)
    acl_service.get_accessible_resource_ids = AsyncMock(return_value=[str(source.id)])
    acl_service.get_user_permissions_for_resource = AsyncMock(return_value=None)
    acl_service.get_user_permissions_for_resources = AsyncMock(return_value={source.id: ResourcePermissions(VIEW=True)})
    skill_sync_service = MagicMock()
    skill_sync_service.create_source_with_owner_acl = AsyncMock(return_value=source)

    app.dependency_overrides[get_current_user] = lambda: {"user_id": USER_ID}
    app.dependency_overrides[get_skill_sync_source_crud_service] = lambda: source_service
    app.dependency_overrides[get_skill_sync_job_service] = lambda: job_service
    app.dependency_overrides[get_skill_sync_token_service] = lambda: token_service
    app.dependency_overrides[get_skill_sync_oauth_service] = lambda: oauth_service
    app.dependency_overrides[get_skill_sync_service] = lambda: skill_sync_service
    app.dependency_overrides[get_acl_service] = lambda: acl_service

    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            source=source,
            job=job,
            source_service=source_service,
            job_service=job_service,
            token_service=token_service,
            oauth_service=oauth_service,
            skill_sync_service=skill_sync_service,
            acl_service=acl_service,
        )


def test_sync_triggers_sync_needs_auth(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.skill_sync_service.trigger_sync = AsyncMock(return_value=SyncTriggerResult())
    response = ctx.client.post(f"/skill-sync-sources/{ctx.source.id}/sync")
    assert response.status_code == 200
    body = response.json()
    assert body["needsAuthorization"] is True
    _assert_permission_checked(ctx, "EDIT")
    ctx.skill_sync_service.trigger_sync.assert_awaited_once()


def test_sync_triggers_sync_returns_job(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.skill_sync_service.trigger_sync = AsyncMock(return_value=SyncTriggerResult(job=ctx.job))
    response = ctx.client.post(f"/skill-sync-sources/{ctx.source.id}/sync")
    assert response.status_code == 200
    body = response.json()
    assert body["job"]["id"] == str(ctx.job.id)
    _assert_permission_checked(ctx, "EDIT")


def test_sync_dry_run_returns_ok_without_triggering(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.skill_sync_service.test_connection = AsyncMock(return_value=ConnectionCheckResult(ok=True))
    ctx.skill_sync_service.trigger_sync = AsyncMock()
    response = ctx.client.post(f"/skill-sync-sources/{ctx.source.id}/sync", json={"dryRun": True})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["needsAuthorization"] is False
    _assert_permission_checked(ctx, "EDIT")
    ctx.skill_sync_service.test_connection.assert_awaited_once()
    ctx.skill_sync_service.trigger_sync.assert_not_awaited()


def test_sync_dry_run_needs_authorization(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.skill_sync_service.test_connection = AsyncMock(return_value=ConnectionCheckResult(needs_authorization=True))
    response = ctx.client.post(f"/skill-sync-sources/{ctx.source.id}/sync", json={"dryRun": True})
    assert response.status_code == 200
    assert response.json()["needsAuthorization"] is True


def test_sync_dry_run_reports_detail_on_failure(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.skill_sync_service.test_connection = AsyncMock(
        return_value=ConnectionCheckResult(ok=False, detail="Repository octocat/skills ref main not found")
    )
    response = ctx.client.post(f"/skill-sync-sources/{ctx.source.id}/sync", json={"dryRun": True})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "not found" in body["detail"]


def test_sync_dry_run_returns_429_when_github_rate_limited(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.skill_sync_service.test_connection = AsyncMock(
        side_effect=HTTPException(429, detail={"error": "rate_limited", "message": "GitHub API rate limit exceeded"})
    )
    response = ctx.client.post(f"/skill-sync-sources/{ctx.source.id}/sync", json={"dryRun": True})
    assert response.status_code == 429


def test_sync_dry_run_returns_502_on_other_download_failure(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.skill_sync_service.test_connection = AsyncMock(
        side_effect=HTTPException(
            502, detail={"error": "external_service_error", "message": "GitHub API returned HTTP 500"}
        )
    )
    response = ctx.client.post(f"/skill-sync-sources/{ctx.source.id}/sync", json={"dryRun": True})
    assert response.status_code == 502


def test_sync_dry_run_not_blocked_by_in_progress_sync(skill_sync_route_context) -> None:
    # dryRun must skip the can_start_sync 409 guard: it neither enqueues nor mutates.
    ctx = skill_sync_route_context
    ctx.source.syncStatus = SkillSyncStatus.SYNCING
    ctx.skill_sync_service.test_connection = AsyncMock(return_value=ConnectionCheckResult(ok=True))
    response = ctx.client.post(f"/skill-sync-sources/{ctx.source.id}/sync", json={"dryRun": True})
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_sync_dry_run_rejected_when_source_deleting(skill_sync_route_context) -> None:
    # dryRun still requires an ACTIVE source: never probe one being deleted.
    ctx = skill_sync_route_context
    ctx.source.status = SkillSyncSourceStatus.DELETING
    ctx.skill_sync_service.test_connection = AsyncMock(return_value=ConnectionCheckResult(ok=True))
    response = ctx.client.post(f"/skill-sync-sources/{ctx.source.id}/sync", json={"dryRun": True})
    assert response.status_code == 409
    ctx.skill_sync_service.test_connection.assert_not_awaited()


def test_job_polling_is_scoped_to_source(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    response = ctx.client.get(f"/skill-sync-sources/{ctx.source.id}/jobs/{ctx.job.id}")
    assert response.status_code == 200
    assert response.json()["sourceId"] == str(ctx.source.id)
    assert response.json()["status"] == "pending"


def test_job_response_serializes_skill_errors(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.job.skillErrors = [
        SkillSyncSkillError(
            skillPath="skills/claude-api",
            upstreamId="skills/claude-api",
            errorCode=SkillSyncSkillErrorCode.SKILL_PARSE_FAILED,
            errorMessage="SKILL.md frontmatter validation failed",
            phase="discovery",
        )
    ]

    response = ctx.client.get(f"/skill-sync-sources/{ctx.source.id}/jobs/{ctx.job.id}")

    assert response.status_code == 200
    assert response.json()["skillErrors"] == [
        {
            "skillPath": "skills/claude-api",
            "upstreamId": "skills/claude-api",
            "errorCode": "skill_parse_failed",
            "errorMessage": "SKILL.md frontmatter validation failed",
            "phase": "discovery",
        }
    ]


def test_job_response_serializes_summaries(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.job.discoverySummary = SkillSyncDiscoverySummary(
        discoveredSkillCount=2,
        discoveredFileCount=5,
        skippedPaths=["skills/README.md"],
    )
    ctx.job.applySummary = SkillSyncApplySummary(skillsCreated=1, skillsUpdated=1, filesCreated=3)

    response = ctx.client.get(f"/skill-sync-sources/{ctx.source.id}/jobs/{ctx.job.id}")

    assert response.status_code == 200
    body = response.json()
    assert body["discoverySummary"] == {
        "discoveredSkillCount": 2,
        "discoveredFileCount": 5,
        "skippedPaths": ["skills/README.md"],
    }
    assert body["applySummary"] == {
        "skillsCreated": 1,
        "skillsUpdated": 1,
        "skillsDeleted": 0,
        "skillsSkippedDeleted": 0,
        "skillsFailed": 0,
        "filesCreated": 3,
        "filesUpdated": 0,
        "filesDeleted": 0,
    }


def test_get_source_returns_detail(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    response = ctx.client.get(f"/skill-sync-sources/{ctx.source.id}")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(ctx.source.id)
    assert body["displayName"] == "Skills"
    assert body["githubAppClientId"] == "client"
    assert body["hasClientSecret"] is True
    assert body["authorization"] == {"connected": False}
    ctx.token_service.is_connected.assert_awaited_once_with(user_id=USER_ID, source_id=ctx.source.id)


def test_get_source_reports_connected_user(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.token_service.is_connected = AsyncMock(return_value=True)
    response = ctx.client.get(f"/skill-sync-sources/{ctx.source.id}")
    assert response.status_code == 200
    assert response.json()["authorization"] == {"connected": True}


def test_get_source_not_found(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.source_service.get_source = AsyncMock(return_value=None)
    response = ctx.client.get(f"/skill-sync-sources/{PydanticObjectId()}")
    assert response.status_code == 404


def test_list_sources_returns_paged(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    response = ctx.client.get("/skill-sync-sources")
    assert response.status_code == 200
    body = response.json()
    assert body["pagination"]["total"] == 1
    assert len(body["sources"]) == 1
    assert body["sources"][0]["owner"] == "octocat"
    ctx.acl_service.get_user_permissions_for_resources.assert_awaited_once()
    ctx.acl_service.get_user_permissions_for_resource.assert_not_awaited()


def test_list_sources_empty(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.source_service.list_sources = AsyncMock(return_value=([], 0))
    response = ctx.client.get("/skill-sync-sources")
    assert response.status_code == 200
    assert response.json()["pagination"]["total"] == 0
    assert response.json()["sources"] == []


def test_get_job_not_found(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.job_service.get_job = AsyncMock(return_value=None)
    response = ctx.client.get(f"/skill-sync-sources/{ctx.source.id}/jobs/{PydanticObjectId()}")
    assert response.status_code == 404


def test_oauth_initiate_redirects_to_github(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    response = ctx.client.get(
        f"/skill-sync-sources/{ctx.source.id}/oauth/initiate",
        follow_redirects=False,
    )
    assert response.status_code == 307
    assert "github.com/login/oauth/authorize" in response.headers["location"]
    _assert_permission_checked(ctx, "EDIT")


_PUBLIC_REGISTRY_URL = "https://jarvis.example.com/gateway"
_EXPECTED_CALLBACK_URL = f"{_PUBLIC_REGISTRY_URL}/skill-sync-sources/oauth/callback"


@pytest.fixture
def proxied_client(skill_sync_route_context, monkeypatch):
    """Client that mimics the deployed hop: plain http from a TLS-terminating proxy, under a root path."""
    monkeypatch.setattr(settings, "registry_url", _PUBLIC_REGISTRY_URL)
    with TestClient(
        skill_sync_route_context.client.app,
        base_url="http://registry-internal:7860",
        root_path="/gateway",
    ) as client:
        yield client


def test_oauth_initiate_uses_public_registry_url_for_redirect_uri(skill_sync_route_context, proxied_client) -> None:
    ctx = skill_sync_route_context
    response = proxied_client.get(
        f"/gateway/skill-sync-sources/{ctx.source.id}/oauth/initiate",
        follow_redirects=False,
    )
    assert response.status_code == 307
    assert ctx.oauth_service.create_authorization_url.call_args.kwargs["redirect_uri"] == _EXPECTED_CALLBACK_URL


def test_oauth_callback_uses_public_registry_url_for_redirect_uri(skill_sync_route_context, proxied_client) -> None:
    ctx = skill_sync_route_context
    ctx.oauth_service.exchange_callback = AsyncMock(return_value=USER_ID)
    response = proxied_client.get(
        "/gateway/skill-sync-sources/oauth/callback?code=code&state=state",
        follow_redirects=False,
    )
    assert response.status_code == 307
    assert "status=connected" in response.headers["location"]
    assert ctx.oauth_service.exchange_callback.call_args.kwargs["redirect_uri"] == _EXPECTED_CALLBACK_URL
    assert ctx.oauth_service.exchange_callback.await_args.kwargs["user_id"] == USER_ID


def test_oauth_initiate_and_callback_send_identical_redirect_uri(skill_sync_route_context, proxied_client) -> None:
    # GitHub rejects the token exchange unless redirect_uri matches the one sent to /authorize exactly.
    ctx = skill_sync_route_context
    ctx.oauth_service.exchange_callback = AsyncMock(return_value=USER_ID)
    proxied_client.get(f"/gateway/skill-sync-sources/{ctx.source.id}/oauth/initiate", follow_redirects=False)
    proxied_client.get("/gateway/skill-sync-sources/oauth/callback?code=code&state=state", follow_redirects=False)
    initiate_uri = ctx.oauth_service.create_authorization_url.call_args.kwargs["redirect_uri"]
    callback_uri = ctx.oauth_service.exchange_callback.call_args.kwargs["redirect_uri"]
    assert initiate_uri == callback_uri


@pytest.mark.parametrize("params", [{"code": "private-code"}, {"error": "access_denied"}, {}])
def test_oauth_callback_rejects_another_user_before_branching(
    skill_sync_route_context: SimpleNamespace, params: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    ctx = skill_sync_route_context
    ctx.oauth_service.resolve_flow.return_value = SkillSyncFlow(source_id=str(ctx.source.id), user_id=OTHER_USER_ID)
    response = ctx.client.get(
        "/skill-sync-sources/oauth/callback", params={"state": "private-state", **params}, follow_redirects=False
    )

    assert response.status_code == 307
    assert response.headers["location"] == f"{settings.registry_client_url}/skill-sync-sources?error=account_mismatch"
    ctx.oauth_service.resolve_completed_source_id.assert_not_awaited()
    ctx.oauth_service.exchange_callback.assert_not_awaited()
    ctx.source_service.get_source.assert_not_awaited()
    registry_logs = "\n".join(record.getMessage() for record in caplog.records if record.name.startswith("registry."))
    assert "GitHub OAuth account mismatch" in registry_logs
    assert "private-code" not in registry_logs
    assert "private-state" not in registry_logs


class TestSkillSyncCallbackSession:
    @pytest.fixture
    def mock_rbac_for_tests(self) -> None:
        """Use real scope checks for the callback instead of the suite-wide bypass."""

    async def test_only_initiator_with_sync_scope_can_consume_flow(self) -> None:
        source = _make_source(githubAppClientSecretEncrypted=encrypt_value("test-secret"))
        container = RegistryContainer(
            settings, db_client=MagicMock(), redis_client=FakeAsyncRedis(decode_responses=True)
        )
        container.skill_sync_source_crud_service = MagicMock(spec=SkillSyncSourceCrudService)
        container.skill_sync_source_crud_service.get_source.return_value = source
        container.skill_sync_service = MagicMock(spec=SkillSyncService)
        container.skill_sync_token_service = MagicMock(spec=SkillSyncTokenService)
        container.skill_sync_token_service.store_tokens.return_value = True
        github = MagicMock(spec=AsyncClient)
        github.__aenter__.return_value = github
        container.new_skill_sync_client = MagicMock(return_value=github)
        github.post.return_value = Response(200, json={"access_token": "test"}, request=MagicMock())

        app = FastAPI()
        app.state.container = container
        _configure_middleware(app)
        app.include_router(router, prefix=f"/api/{settings.api_version}")
        callback = str(app.url_path_for("skill_sync_oauth_callback"))
        sources_url = f"{settings.registry_client_url}/skill-sync-sources"

        async with (
            container.redis_client,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
        ):
            url = await container.skill_sync_oauth_service.create_authorization_url(
                source=source, user_id=USER_ID, redirect_uri=f"{settings.registry_url}{callback}"
            )
            state = parse_qs(urlsplit(url).query)["state"][0]
            flow_id = container.flow_state_manager.decode_state(state)["flow_id"]
            params = {"state": state, "code": "test-code"}

            anonymous = await client.get(callback, params=params)
            assert anonymous.status_code == 302
            assert urlsplit(anonymous.headers["location"]).path.endswith("/login")
            sign_in(client, USER_ID, "skills-write")
            assert (await client.get(callback, params=params)).status_code == 403

            sign_in(client, OTHER_USER_ID, "skill-sync-write")
            mismatch = await client.get(callback, params=params)
            assert mismatch.status_code == 307
            assert mismatch.headers["location"] == f"{sources_url}?error=account_mismatch"
            flow = await container.flow_state_manager.get_flow(flow_id)
            assert flow is not None and flow.status == OAuthFlowStatus.PENDING
            container.skill_sync_source_crud_service.get_source.assert_not_awaited()
            github.post.assert_not_awaited()
            container.skill_sync_token_service.store_tokens.assert_not_awaited()

            sign_in(client, USER_ID, "skill-sync-write")
            connected = await client.get(callback, params=params)
            assert connected.status_code == 307
            assert connected.headers["location"] == f"{sources_url}/{source.id}?status=connected"
            assert await container.flow_state_manager.get_flow(flow_id) is None
            replay = await client.get(callback, params=params)
            assert replay.headers["location"] == f"{sources_url}/{source.id}"
            github.post.assert_awaited_once()
            store = container.skill_sync_token_service.store_tokens
            store.assert_awaited_once()
            assert store.await_args.kwargs["user_id"] == USER_ID
            assert store.await_args.kwargs["source_id"] == source.id
            container.skill_sync_service.trigger_sync.assert_not_awaited()


@pytest.mark.parametrize("params", [{"code": "new"}, {"error": "access_denied"}, {}])
def test_oauth_completed_replay_redirects_without_exchanging_tokens(skill_sync_route_context, params) -> None:
    ctx = skill_sync_route_context
    ctx.oauth_service.resolve_flow.side_effect = ValueError("Consumed flow")
    ctx.oauth_service.resolve_completed_source_id.return_value = str(ctx.source.id)

    response = ctx.client.get(
        "/skill-sync-sources/oauth/callback", params={"state": "state", **params}, follow_redirects=False
    )

    assert response.status_code == 307
    assert response.headers["location"] == f"{settings.registry_client_url}/skill-sync-sources/{ctx.source.id}"
    ctx.oauth_service.resolve_completed_source_id.assert_awaited_once_with("state")
    ctx.oauth_service.exchange_callback.assert_not_awaited()
    ctx.source_service.get_source.assert_not_awaited()


def test_oauth_unknown_state_remains_invalid_callback(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.oauth_service.resolve_flow.side_effect = ValueError("Unknown flow")

    response = ctx.client.get("/skill-sync-sources/oauth/callback?code=new&state=garbage", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == f"{settings.registry_client_url}/skill-sync-sources?error=invalid_callback"
    ctx.oauth_service.resolve_completed_source_id.assert_awaited_once_with("garbage")
    ctx.oauth_service.exchange_callback.assert_not_awaited()


def test_oauth_missing_state_does_not_read_completed_marker(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context

    response = ctx.client.get("/skill-sync-sources/oauth/callback?code=new", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == f"{settings.registry_client_url}/skill-sync-sources?error=invalid_callback"
    ctx.oauth_service.resolve_flow.assert_not_awaited()
    ctx.oauth_service.resolve_completed_source_id.assert_not_awaited()
    ctx.oauth_service.exchange_callback.assert_not_awaited()


def test_oauth_failed_first_exchange_remains_auth_failed(
    skill_sync_route_context: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    ctx = skill_sync_route_context
    ctx.oauth_service.exchange_callback.side_effect = ValueError("Token exchange failed: private-code private-state")

    response = ctx.client.get("/skill-sync-sources/oauth/callback?code=bad&state=state", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == (
        f"{settings.registry_client_url}/skill-sync-sources/{ctx.source.id}?error=auth_failed"
    )
    ctx.oauth_service.resolve_completed_source_id.assert_not_awaited()
    ctx.oauth_service.exchange_callback.assert_awaited_once()
    assert f"GitHub OAuth callback failed for skill sync source {ctx.source.id}: ValueError" in caplog.text
    assert "private-code" not in caplog.text
    assert "private-state" not in caplog.text


def test_oauth_callback_path_on_registered_app() -> None:
    # Guards the helper's reliance on url_path_for returning the full public path under the real router wiring.
    from registry.routers import register_routers

    app = FastAPI()
    register_routers(app)
    assert app.url_path_for("skill_sync_oauth_callback") == (
        f"/api/{settings.api_version}/skill-sync-sources/oauth/callback"
    )


def test_create_source_delegates_transaction_to_service(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    payload = {
        "displayName": "Skills",
        "owner": "octocat",
        "repo": "skills",
        "paths": ["skills"],
        "githubAppClientId": "client",
        "githubAppClientSecret": "secret",
    }
    response = ctx.client.post("/skill-sync-sources", json=payload)
    assert response.status_code == 201
    ctx.skill_sync_service.create_source_with_owner_acl.assert_awaited_once()
    ctx.source_service.create_source.assert_not_called()


def test_delete_returns_202_with_job(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.skill_sync_service.delete_source_with_skills = AsyncMock(return_value=(ctx.job, ctx.source))
    response = ctx.client.delete(f"/skill-sync-sources/{ctx.source.id}")
    assert response.status_code == 202
    body = response.json()
    assert body["sourceId"] == str(ctx.source.id)
    assert body["jobId"] == str(ctx.job.id)
    assert body["status"] == "deleting"
    _assert_permission_checked(ctx, "DELETE")


def test_update_with_sync_triggers_sync(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.skill_sync_service.trigger_sync = AsyncMock(return_value=SyncTriggerResult(job=ctx.job))
    response = ctx.client.put(
        f"/skill-sync-sources/{ctx.source.id}",
        json={"displayName": "Renamed", "syncAfterUpdate": True},
    )
    assert response.status_code == 200
    assert response.json()["job"]["id"] == str(ctx.job.id)
    ctx.source_service.update_source.assert_awaited_once()
    ctx.skill_sync_service.trigger_sync.assert_awaited_once()


def test_update_with_sync_returns_needs_auth(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.skill_sync_service.trigger_sync = AsyncMock(return_value=SyncTriggerResult())
    response = ctx.client.put(
        f"/skill-sync-sources/{ctx.source.id}",
        json={"displayName": "Renamed", "syncAfterUpdate": True},
    )
    assert response.status_code == 200
    assert response.json()["needsAuthorization"] is True


def test_list_sources_maps_acl_runtime_error_to_500(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.acl_service.get_user_permissions_for_resources = AsyncMock(side_effect=RuntimeError("acl unavailable"))
    response = ctx.client.get("/skill-sync-sources")
    assert response.status_code == 500


def test_oauth_callback_stores_token_and_redirects_without_syncing(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.oauth_service.exchange_callback = AsyncMock(return_value=USER_ID)
    ctx.skill_sync_service.trigger_sync = AsyncMock()
    response = ctx.client.get(
        "/skill-sync-sources/oauth/callback?code=code&state=state",
        follow_redirects=False,
    )
    assert response.status_code == 307
    location = response.headers["location"]
    assert f"/skill-sync-sources/{ctx.source.id}?" in location
    assert "status=connected" in location
    ctx.oauth_service.exchange_callback.assert_awaited_once()
    # Option A: authorizing stores the token only; it must NOT auto-trigger a sync.
    ctx.skill_sync_service.trigger_sync.assert_not_awaited()


def test_oauth_callback_resolvable_state_with_error_redirects_to_source(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    response = ctx.client.get(
        "/skill-sync-sources/oauth/callback?state=state&error=access_denied",
        follow_redirects=False,
    )
    assert response.status_code == 307
    location = response.headers["location"]
    assert f"/skill-sync-sources/{ctx.source.id}?" in location
    assert "error=auth_failed" in location


def test_oauth_callback_without_state_redirects_to_generic_error(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    response = ctx.client.get(
        "/skill-sync-sources/oauth/callback?code=code",
        follow_redirects=False,
    )
    assert response.status_code == 307
    location = response.headers["location"]
    assert "error=invalid_callback" in location
    assert "/skill-sync-sources?" in location


def test_oauth_callback_unresolvable_state_redirects_to_generic_error(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.oauth_service.resolve_flow.side_effect = ValueError("bad state")
    response = ctx.client.get(
        "/skill-sync-sources/oauth/callback?code=code&state=bogus",
        follow_redirects=False,
    )
    assert response.status_code == 307
    assert "error=invalid_callback" in response.headers["location"]


def test_acl_forbidden_returns_403(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    ctx.acl_service.check_user_permission = AsyncMock(side_effect=HTTPException(status_code=403, detail="Forbidden"))
    response = ctx.client.get(f"/skill-sync-sources/{ctx.source.id}")
    assert response.status_code == 403


def test_update_display_name_only_keeps_tokens(skill_sync_route_context) -> None:
    ctx = skill_sync_route_context
    response = ctx.client.put(f"/skill-sync-sources/{ctx.source.id}", json={"displayName": "Renamed"})
    assert response.status_code == 200
    ctx.token_service.delete_source_tokens.assert_not_awaited()


@pytest.mark.parametrize("field", ["githubAppClientId", "githubAppClientSecret"])
def test_update_real_credential_change_deletes_tokens(skill_sync_route_context, field) -> None:
    ctx = skill_sync_route_context
    ctx.source_service.update_source = AsyncMock(return_value=(ctx.source, {field}))
    response = ctx.client.put(f"/skill-sync-sources/{ctx.source.id}", json={field: "new-value"})
    assert response.status_code == 200
    ctx.token_service.delete_source_tokens.assert_awaited_once_with(ctx.source.id)


def test_update_full_unchanged_payload_keeps_tokens_and_revision(skill_sync_route_context, monkeypatch) -> None:
    """Regression for C1: resending every current value (as the old edit form did) must not wipe tokens."""
    ctx = skill_sync_route_context
    monkeypatch.setattr(
        "registry.services.skill_sync_source_crud_service.decrypt_value",
        lambda _value: "secret",
    )
    guarded_mock = AsyncMock(return_value=True)
    monkeypatch.setattr("registry.services.skill_sync_source_crud_service.guarded_set", guarded_mock)
    ctx.source_service.update_source = SkillSyncSourceCrudService().update_source
    payload = {
        "displayName": "Skills",
        "tags": [],
        "owner": "octocat",
        "repo": "skills",
        "ref": "main",
        "paths": ["skills"],
        "githubAppClientId": "client",
        "githubAppClientSecret": "secret",
    }
    response = ctx.client.put(f"/skill-sync-sources/{ctx.source.id}", json=payload)
    assert response.status_code == 200
    ctx.token_service.delete_source_tokens.assert_not_awaited()
    guarded_mock.assert_not_awaited()
    assert ctx.source.configRevision == 1


@pytest.mark.parametrize(
    ("method", "path_suffix", "json_body", "service_attr", "method_name"),
    [
        ("put", "", {"displayName": "Renamed"}, "source_service", "update_source"),
        ("delete", "", None, "skill_sync_service", "delete_source_with_skills"),
        ("post", "/sync", None, "skill_sync_service", "trigger_sync"),
    ],
)
def test_source_routes_map_concurrent_modification_to_409(
    skill_sync_route_context,
    method: str,
    path_suffix: str,
    json_body: dict | None,
    service_attr: str,
    method_name: str,
) -> None:
    from registry_pkgs.core.exceptions import ConcurrentModificationException

    ctx = skill_sync_route_context
    setattr(
        getattr(ctx, service_attr),
        method_name,
        AsyncMock(side_effect=ConcurrentModificationException("source changed")),
    )

    request_kwargs = {"json": json_body} if json_body is not None else {}
    response = getattr(ctx.client, method)(f"/skill-sync-sources/{ctx.source.id}{path_suffix}", **request_kwargs)

    assert response.status_code == 409
    assert response.json()["detail"] == {"error": "concurrent_modification", "message": "source changed"}


@pytest.mark.parametrize(
    ("method", "path_suffix", "json_body", "service_attr", "method_name"),
    [
        ("put", "", {"displayName": "Renamed"}, "source_service", "update_source"),
        ("delete", "", None, "skill_sync_service", "delete_source_with_skills"),
        ("post", "/sync", None, "skill_sync_service", "trigger_sync"),
    ],
)
def test_source_routes_map_transient_transaction_error_to_409_and_plain_pymongo_error_to_500(
    skill_sync_route_context,
    method: str,
    path_suffix: str,
    json_body: dict | None,
    service_attr: str,
    method_name: str,
) -> None:
    from pymongo.errors import PyMongoError

    ctx = skill_sync_route_context
    transient = PyMongoError("WriteConflict")
    transient._add_error_label("TransientTransactionError")
    setattr(getattr(ctx, service_attr), method_name, AsyncMock(side_effect=transient))

    request_kwargs = {"json": json_body} if json_body is not None else {}
    response = getattr(ctx.client, method)(f"/skill-sync-sources/{ctx.source.id}{path_suffix}", **request_kwargs)

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "concurrent_modification"

    non_transient = PyMongoError("network blip")
    setattr(getattr(ctx, service_attr), method_name, AsyncMock(side_effect=non_transient))

    response_500 = getattr(ctx.client, method)(f"/skill-sync-sources/{ctx.source.id}{path_suffix}", **request_kwargs)

    assert response_500.status_code == 500
    assert response_500.json()["detail"]["error"] == "internal_error"
