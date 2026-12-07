"""Integration tests for Skill CRUD route contracts."""

from collections.abc import Generator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from beanie import PydanticObjectId
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from registry.api.v1.skill.skill_routes import router as skill_router
from registry.auth.dependencies import get_current_user
from registry.deps import get_skill_scan_service, get_skill_service
from registry.schemas.acl_schema import ResourcePermissions
from registry.schemas.skill_api_schemas import (
    SkillFileContentResponse,
    SkillFileMetadataResponse,
    SkillFileResponse,
    SkillOriginResponse,
)

pytestmark = pytest.mark.integration

_USER_ID = "000000000000000000000001"
_PERMISSIONS = ResourcePermissions(VIEW=True, EDIT=True, DELETE=True, SHARE=True)


def _make_skill(skill_id: PydanticObjectId | None = None) -> MagicMock:
    skill = MagicMock()
    skill.id = skill_id or PydanticObjectId()
    skill.name = "test-skill"
    skill.displayTitle = "Test Skill"
    skill.description = "A test skill"
    skill.body = "# Test"
    skill.frontmatter = {"name": "test-skill"}
    skill.category = "testing"
    skill.tags = ["python"]
    skill.version = 1
    skill.fileCount = 0
    skill.enabled = True
    skill.alwaysApply = False
    skill.userInvocable = True
    skill.disableModelInvocation = False
    skill.allowedTools = None
    skill.author = PydanticObjectId(_USER_ID)
    skill.authorName = "Integration User"
    skill.source = "inline"
    skill.sourceMetadata = None
    skill.createdByRegistry = True
    skill.createdAt = datetime(2026, 8, 1, tzinfo=UTC)
    skill.updatedAt = datetime(2026, 8, 2, tzinfo=UTC)
    return skill


def _make_file() -> MagicMock:
    skill_file = MagicMock()
    skill_file.id = PydanticObjectId()
    skill_file.relativePath = "references/guide.md"
    skill_file.mimeType = "text/markdown"
    skill_file.bytes = 7
    skill_file.isBinary = False
    skill_file.isExecutable = False
    skill_file.source = "registry-inline"
    return skill_file


@pytest.fixture
def skill_app() -> Generator[SimpleNamespace, None, None]:
    service = MagicMock()
    service.list_skills = AsyncMock()
    service.create_skill = AsyncMock()
    service.get_skill = AsyncMock()
    service.get_skill_with_files = AsyncMock()
    service.get_skill_file_content = AsyncMock()
    service.update_skill = AsyncMock()
    service.resolve_origins = AsyncMock(
        side_effect=lambda skills: {skill.id: SkillOriginResponse(kind="registry") for skill in skills}
    )
    service.delete_skill = AsyncMock()
    service.toggle_skill = AsyncMock()
    service.upsert_skill_file = AsyncMock()
    service.delete_skill_file = AsyncMock()

    scan_service = MagicMock()
    scan_service.summaries_for = AsyncMock(return_value={})
    scan_service.get_scan = AsyncMock()
    scan_service.request_scan = AsyncMock()

    app = FastAPI()
    app.include_router(skill_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": _USER_ID,
        "client_id": "browser",
        "username": "Integration User",
        "groups": [],
        "scopes": ["skills-read", "skills-write"],
        "auth_method": "oauth2",
        "provider": "entra",
        "auth_source": "jwt_session_auth",
    }
    app.dependency_overrides[get_skill_service] = lambda: service
    app.dependency_overrides[get_skill_scan_service] = lambda: scan_service

    with TestClient(app) as client:
        yield SimpleNamespace(client=client, service=service, scan_service=scan_service)


def test_list_skills_returns_acl_metadata_and_forwards_filters(skill_app):
    skill = _make_skill()
    skill_app.service.list_skills.return_value = [(skill, _PERMISSIONS)]

    response = skill_app.client.get("/api/v1/skills?enabled=true&fileCount=0")

    assert response.status_code == 200
    item = response.json()["skills"][0]
    assert item["name"] == "test-skill"
    assert item["enabled"] is True
    assert item["permissions"]["EDIT"] is True
    assert item["origin"] == {"kind": "registry", "provider": None}
    assert "path" not in item
    skill_app.service.list_skills.assert_awaited_once_with(user_id=_USER_ID, enabled=True, file_count=0)
    skill_app.service.resolve_origins.assert_awaited_once()


def test_all_endpoints_include_origin(skill_app):
    skill = _make_skill()
    skill_app.service.list_skills.return_value = [(skill, _PERMISSIONS)]
    skill_app.service.create_skill.return_value = (skill, [], _PERMISSIONS)
    skill_app.service.get_skill.return_value = (skill, [], _PERMISSIONS)
    skill_app.service.update_skill.return_value = (skill, [], _PERMISSIONS)

    create_body = {"name": "test-skill", "description": "A test skill", "body": "# Test"}
    responses = {
        "list": skill_app.client.get("/api/v1/skills").json()["skills"][0],
        "create": skill_app.client.post("/api/v1/skills", json=create_body).json(),
        "get": skill_app.client.get(f"/api/v1/skills/{skill.id}").json(),
        "update": skill_app.client.patch(f"/api/v1/skills/{skill.id}", json={"description": "x"}).json(),
    }
    for name, payload in responses.items():
        assert payload["origin"] == {"kind": "registry", "provider": None}, name


def test_list_skills_db_error_in_resolve_origins_returns_500(skill_app):
    skill = _make_skill()
    skill_app.service.list_skills.return_value = [(skill, _PERMISSIONS)]
    skill_app.service.resolve_origins.side_effect = RuntimeError("mongo down")

    response = skill_app.client.get("/api/v1/skills")

    assert response.status_code == 500
    assert response.json()["detail"]["message"] == "Internal server error"


def test_create_skill_returns_201(skill_app):
    skill = _make_skill()
    skill_app.service.create_skill.return_value = (skill, [], _PERMISSIONS)

    response = skill_app.client.post(
        "/api/v1/skills",
        json={
            "name": "test-skill",
            "description": "A test skill",
            "body": "# Test",
            "frontmatter": {"allowed-tools": ["Read"], "license": "MIT"},
        },
    )

    assert response.status_code == 201
    assert response.json()["source"] == "inline"
    assert response.json()["displayTitle"] == "Test Skill"
    skill_app.service.create_skill.assert_awaited_once()
    request = skill_app.service.create_skill.await_args.kwargs["data"]
    assert request.frontmatter == {"allowed-tools": ["Read"], "license": "MIT"}
    assert request.files == []


def test_create_skill_with_files_forwards_them_to_service(skill_app):
    skill = _make_skill()
    skill.fileCount = 1
    skill_app.service.create_skill.return_value = (skill, [_make_file()], _PERMISSIONS)

    response = skill_app.client.post(
        "/api/v1/skills",
        json={
            "name": "test-skill",
            "description": "A test skill",
            "files": [
                {"relativePath": "scripts/run.sh", "content": "#!/bin/sh\n", "isExecutable": True},
            ],
        },
    )

    assert response.status_code == 201
    assert response.json()["files"][0]["relativePath"] == "references/guide.md"
    request = skill_app.service.create_skill.await_args.kwargs["data"]
    assert len(request.files) == 1
    assert request.files[0].relativePath == "scripts/run.sh"
    assert request.files[0].isExecutable is True


def test_get_skill_returns_file_metadata_without_content(skill_app):
    skill = _make_skill()
    skill_app.service.get_skill.return_value = (skill, [_make_file()], _PERMISSIONS)

    response = skill_app.client.get(f"/api/v1/skills/{skill.id}")

    assert response.status_code == 200
    assert response.json()["files"][0]["relativePath"] == "references/guide.md"
    assert "content" not in response.json()["files"][0]


def test_get_sync_content_preserves_cli_shape(skill_app):
    skill = _make_skill()
    skill.frontmatter = {
        "allowedTools": ["Bash(git add *)", "Bash(git status *)"],
        "disallowedTools": "Write",
        "argumentHint": "[pull-request]",
        "arguments": ["subcommand"],
        "future-field": {"enabled": True},
    }
    skill.allowedTools = ["Bash(git add *)", "Bash(git status *)"]
    file_response = SkillFileResponse(
        relativePath="references/guide.md",
        content="# Guide",
        mimeType="text/markdown",
        bytes=7,
        isBinary=False,
        source="registry-inline",
    )
    skill_app.service.get_skill_with_files.return_value = (skill, [file_response])

    response = skill_app.client.get(f"/api/v1/skills/{skill.id}/content")

    assert response.status_code == 200
    assert response.json()["body"] == "# Test"
    assert response.json()["frontmatter"] == skill.frontmatter
    assert response.json()["allowedTools"] == skill.allowedTools
    assert response.json()["files"][0]["content"] == "# Guide"


def test_get_chat_file_returns_200_with_available_false(skill_app):
    skill = _make_skill()
    skill_app.service.get_skill_file_content.return_value = SkillFileContentResponse(
        relativePath="references/guide.md",
        mimeType="text/markdown",
        available=False,
        unavailableReason="File content is not available in Registry.",
    )

    response = skill_app.client.get(f"/api/v1/skills/{skill.id}/files/references/guide.md")

    assert response.status_code == 200
    assert response.json()["available"] is False


def test_update_skill_returns_incremented_version(skill_app):
    skill = _make_skill()
    skill.version = 2
    skill.description = "Updated"
    skill_app.service.update_skill.return_value = (skill, [], _PERMISSIONS)

    response = skill_app.client.patch(f"/api/v1/skills/{skill.id}", json={"description": "Updated"})

    assert response.status_code == 200
    assert response.json()["version"] == 2


def test_update_skill_accepts_frontmatter_only(skill_app):
    skill = _make_skill()
    skill.frontmatter = {"license": "MIT"}
    skill_app.service.update_skill.return_value = (skill, [], _PERMISSIONS)

    response = skill_app.client.patch(
        f"/api/v1/skills/{skill.id}",
        json={"frontmatter": {"license": "MIT"}},
    )

    assert response.status_code == 200
    request = skill_app.service.update_skill.await_args.kwargs["data"]
    assert request.frontmatter == {"license": "MIT"}


def test_delete_skill_returns_204(skill_app):
    skill_id = PydanticObjectId()

    response = skill_app.client.delete(f"/api/v1/skills/{skill_id}")

    assert response.status_code == 204
    skill_app.service.delete_skill.assert_awaited_once_with(skill_id, _USER_ID)


def test_toggle_skill_returns_new_state(skill_app):
    skill = _make_skill()
    skill.enabled = False
    skill_app.service.toggle_skill.return_value = skill

    response = skill_app.client.post(f"/api/v1/skills/{skill.id}/toggle", json={"enabled": False})

    assert response.status_code == 200
    assert response.json() == {"id": str(skill.id), "enabled": False}


def test_service_http_error_is_preserved(skill_app):
    skill_app.service.get_skill.side_effect = HTTPException(status_code=403, detail="forbidden")

    response = skill_app.client.get(f"/api/v1/skills/{PydanticObjectId()}")

    assert response.status_code == 403
    assert response.json() == {"detail": "forbidden"}


def test_create_duplicate_returns_409(skill_app):
    skill_app.service.create_skill.side_effect = HTTPException(
        status_code=409, detail="A skill with this name already exists"
    )

    response = skill_app.client.post(
        "/api/v1/skills",
        json={"name": "existing-skill", "description": "dup"},
    )

    assert response.status_code == 409


def test_delete_chat_skill_returns_409(skill_app):
    skill_app.service.delete_skill.side_effect = HTTPException(
        status_code=409, detail="Only skills created in Registry can be deleted from Registry"
    )

    response = skill_app.client.delete(f"/api/v1/skills/{PydanticObjectId()}")

    assert response.status_code == 409


def test_list_skills_returns_empty_list(skill_app):
    skill_app.service.list_skills.return_value = []

    response = skill_app.client.get("/api/v1/skills")

    assert response.status_code == 200
    assert response.json() == {"skills": []}


@pytest.mark.parametrize(
    "name",
    [
        "Test Skill",
        "test--skill",
        "test-skill-",
        "-test-skill",
        "UPPER",
        "has space",
    ],
)
def test_create_name_validation_rejects_invalid_pattern(skill_app, name):
    response = skill_app.client.post(
        "/api/v1/skills",
        json={"name": name, "description": "test"},
    )

    assert response.status_code == 422


def _make_file_metadata(relative_path: str = "scripts/run.sh") -> SkillFileMetadataResponse:
    return SkillFileMetadataResponse(
        id=str(PydanticObjectId()),
        relativePath=relative_path,
        mimeType="text/x-shellscript",
        bytes=10,
        isBinary=False,
        isExecutable=True,
        source="registry-inline",
    )


def test_upsert_skill_file_new_returns_201(skill_app):
    skill_id = PydanticObjectId()
    skill_app.service.upsert_skill_file.return_value = (_make_file_metadata(), True)

    response = skill_app.client.put(
        f"/api/v1/skills/{skill_id}/files/scripts/run.sh",
        json={"content": "#!/bin/sh\n", "isExecutable": True},
    )

    assert response.status_code == 201
    assert response.json()["relativePath"] == "scripts/run.sh"
    assert response.json()["isExecutable"] is True
    skill_app.service.upsert_skill_file.assert_awaited_once()
    args = skill_app.service.upsert_skill_file.await_args
    assert args.args[0] == skill_id
    assert args.args[1] == "scripts/run.sh"
    assert args.args[2].content == "#!/bin/sh\n"


def test_upsert_skill_file_existing_returns_200(skill_app):
    skill_id = PydanticObjectId()
    skill_app.service.upsert_skill_file.return_value = (_make_file_metadata(), False)

    response = skill_app.client.put(
        f"/api/v1/skills/{skill_id}/files/scripts/run.sh",
        json={"content": "#!/bin/sh\nupdated\n"},
    )

    assert response.status_code == 200


def test_upsert_skill_file_requires_exactly_one_content_field(skill_app):
    response = skill_app.client.put(
        f"/api/v1/skills/{PydanticObjectId()}/files/scripts/run.sh",
        json={"content": "a", "body": "Yg=="},
    )

    assert response.status_code == 422


def test_upsert_skill_file_conflict_on_chat_skill(skill_app):
    skill_app.service.upsert_skill_file.side_effect = HTTPException(
        status_code=409, detail="Only skills created in Registry can have their files modified"
    )

    response = skill_app.client.put(
        f"/api/v1/skills/{PydanticObjectId()}/files/scripts/run.sh",
        json={"content": "a"},
    )

    assert response.status_code == 409


def test_delete_skill_file_returns_204(skill_app):
    skill_id = PydanticObjectId()

    response = skill_app.client.delete(f"/api/v1/skills/{skill_id}/files/scripts/run.sh")

    assert response.status_code == 204
    skill_app.service.delete_skill_file.assert_awaited_once_with(skill_id, "scripts/run.sh", _USER_ID)


def test_delete_skill_file_missing_returns_404(skill_app):
    skill_app.service.delete_skill_file.side_effect = HTTPException(status_code=404, detail="Skill file not found")

    response = skill_app.client.delete(f"/api/v1/skills/{PydanticObjectId()}/files/scripts/run.sh")

    assert response.status_code == 404


# -----------------------------
# scan routes + list scanSummary
# -----------------------------


def _scan_response(skill_id: str, *, scan_status: str = "not_scanned") -> dict:
    return {
        "skillId": skill_id,
        "skillVersion": 1,
        "scanStatus": scan_status,
        "stale": False,
        "outdatedTool": False,
        "job": None,
        "summary": None,
        "results": [],
    }


def test_get_skill_scan_returns_payload(skill_app):
    skill_id = str(PydanticObjectId())
    from registry.schemas.skill_api_schemas import SkillScanResponse

    skill_app.scan_service.get_scan.return_value = SkillScanResponse(**_scan_response(skill_id))

    response = skill_app.client.get(f"/api/v1/skills/{skill_id}/scan")

    assert response.status_code == 200
    assert response.json()["scanStatus"] == "not_scanned"
    skill_app.scan_service.get_scan.assert_awaited_once()


def test_get_skill_scan_404_for_unknown_skill(skill_app):
    skill_app.scan_service.get_scan.side_effect = HTTPException(status_code=404, detail="Skill not found")
    response = skill_app.client.get(f"/api/v1/skills/{PydanticObjectId()}/scan")
    assert response.status_code == 404


def test_get_skill_scan_403_without_view(skill_app):
    skill_app.scan_service.get_scan.side_effect = HTTPException(status_code=403, detail="forbidden")
    response = skill_app.client.get(f"/api/v1/skills/{PydanticObjectId()}/scan")
    assert response.status_code == 403


def test_request_skill_scan_202_when_queued(skill_app):
    skill_id = str(PydanticObjectId())
    from registry.schemas.skill_api_schemas import SkillScanResponse

    skill_app.scan_service.request_scan.return_value = (
        SkillScanResponse(**_scan_response(skill_id, scan_status="pending")),
        True,
    )

    response = skill_app.client.post(f"/api/v1/skills/{skill_id}/scan")

    assert response.status_code == 202
    assert response.json()["scanStatus"] == "pending"


def test_request_skill_scan_200_when_nothing_queued(skill_app):
    skill_id = str(PydanticObjectId())
    from registry.schemas.skill_api_schemas import SkillScanResponse

    skill_app.scan_service.request_scan.return_value = (
        SkillScanResponse(**_scan_response(skill_id, scan_status="completed")),
        False,
    )

    response = skill_app.client.post(f"/api/v1/skills/{skill_id}/scan")

    assert response.status_code == 200


def test_request_skill_scan_403_without_edit(skill_app):
    skill_app.scan_service.request_scan.side_effect = HTTPException(status_code=403, detail="forbidden")
    response = skill_app.client.post(f"/api/v1/skills/{PydanticObjectId()}/scan")
    assert response.status_code == 403


def test_list_skills_includes_scan_summary(skill_app):
    from registry.schemas.skill_api_schemas import SkillScanBriefResponse

    skill = _make_skill()
    skill_app.service.list_skills.return_value = [(skill, _PERMISSIONS)]
    skill_app.scan_service.summaries_for.return_value = {
        skill.id: SkillScanBriefResponse(scanStatus="completed", stale=True)
    }

    response = skill_app.client.get("/api/v1/skills")

    assert response.status_code == 200
    item = response.json()["skills"][0]
    assert item["scanSummary"]["scanStatus"] == "completed"
    assert item["scanSummary"]["stale"] is True
    skill_app.scan_service.summaries_for.assert_awaited_once()


@pytest.mark.parametrize(
    ("method", "path_template", "json_body", "service_method"),
    [
        ("post", "/api/v1/skills/{skill_id}/toggle", {"enabled": False}, "toggle_skill"),
        ("patch", "/api/v1/skills/{skill_id}", {"description": "updated"}, "update_skill"),
        ("put", "/api/v1/skills/{skill_id}/files/scripts/run.sh", {"content": "echo hi"}, "upsert_skill_file"),
        ("delete", "/api/v1/skills/{skill_id}/files/scripts/run.sh", None, "delete_skill_file"),
        ("delete", "/api/v1/skills/{skill_id}", None, "delete_skill"),
    ],
)
def test_skill_routes_return_structured_409_on_concurrent_modification(
    skill_app,
    method: str,
    path_template: str,
    json_body: dict | None,
    service_method: str,
):
    from registry.schemas.errors import concurrent_modification_error
    from registry_pkgs.core.exceptions import ConcurrentModificationException

    getattr(skill_app.service, service_method).side_effect = concurrent_modification_error(
        ConcurrentModificationException("Skill was modified concurrently; reload and retry")
    )

    request_kwargs = {"json": json_body} if json_body is not None else {}
    response = getattr(skill_app.client, method)(
        path_template.format(skill_id=PydanticObjectId()),
        **request_kwargs,
    )

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "error": "concurrent_modification",
        "message": "Skill was modified concurrently; reload and retry",
    }
