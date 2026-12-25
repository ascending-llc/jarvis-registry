from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from beanie import PydanticObjectId

from registry_pkgs.models.workflow import WorkflowDefinition
from registry_pkgs.workflows import versions


def _live_workflow(version: int = 3) -> WorkflowDefinition:
    now = datetime.now(UTC)
    wf = WorkflowDefinition.model_construct(
        id=PydanticObjectId(),
        name="live-wf",
        description="live",
        nodes=[],
        enabled=True,
        version=version,
        created_at=now,
        updated_at=now,
    )
    return wf


@pytest.mark.asyncio
async def test_resolve_workflow_version_returns_live_when_current(monkeypatch: pytest.MonkeyPatch) -> None:
    wf = _live_workflow(version=3)
    find_one = AsyncMock()
    monkeypatch.setattr(versions.WorkflowVersion, "find_one", find_one)

    prepared = await versions.resolve_workflow_version(wf, 3)

    assert prepared.workflow_id == wf.id
    assert prepared.definition is wf
    assert prepared.version == 3
    assert prepared.snapshot["name"] == "live-wf"
    find_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_workflow_version_returns_archived_snapshot_with_workflow_id_and_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wf = _live_workflow(version=3)
    archived_snapshot = {
        "name": "archived-v1",
        "description": "old",
        "nodes": [],
        "enabled": True,
        "created_at": datetime.now(UTC).isoformat(),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    find_one = AsyncMock(return_value=SimpleNamespace(definition=archived_snapshot))
    monkeypatch.setattr(versions.WorkflowVersion, "find_one", find_one)
    session = object()

    prepared = await versions.resolve_workflow_version(wf, 1, session=session)

    find_one.assert_awaited_once_with({"workflow_id": wf.id, "version": 1}, session=session)
    assert prepared.workflow_id == wf.id
    assert prepared.version == 1
    assert prepared.snapshot is archived_snapshot
    assert prepared.definition.id == wf.id
    assert prepared.definition.version == 1
    assert prepared.definition.name == "archived-v1"


@pytest.mark.asyncio
async def test_resolve_workflow_version_overrides_mismatched_snapshot_id(monkeypatch: pytest.MonkeyPatch) -> None:
    wf = _live_workflow(version=3)
    archived_snapshot = {
        "id": str(PydanticObjectId()),
        "name": "archived-v1",
        "description": "old",
        "nodes": [],
        "enabled": True,
        "version": 7,
        "created_at": datetime.now(UTC).isoformat(),
        "updated_at": datetime.now(UTC).isoformat(),
    }
    monkeypatch.setattr(
        versions.WorkflowVersion,
        "find_one",
        AsyncMock(return_value=SimpleNamespace(definition=archived_snapshot)),
    )

    prepared = await versions.resolve_workflow_version(wf, 1)

    assert prepared.definition.id == wf.id
    assert prepared.definition.version == 1


@pytest.mark.asyncio
async def test_resolve_workflow_version_raises_not_found_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    wf = _live_workflow(version=3)
    find_one = AsyncMock(return_value=None)
    monkeypatch.setattr(versions.WorkflowVersion, "find_one", find_one)

    with pytest.raises(versions.WorkflowVersionNotFoundError, match="version 2 not found"):
        await versions.resolve_workflow_version(wf, 2)
