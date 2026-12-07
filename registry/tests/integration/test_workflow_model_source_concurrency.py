"""Real-Mongo concurrency tests for WorkflowDefinition toggle and ModelSource writes (AS-2066).

Gated on ``MONGO_INTEGRATION_URI`` (a replica-set MongoDB URI, since the workflow disable path opens a
multi-document transaction).
"""

import os
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from beanie import PydanticObjectId, init_beanie
from pymongo import AsyncMongoClient

from registry.schemas.workflow_api_schemas import WorkflowNodeInput, WorkflowUpdateRequest
from registry.services import model_source_crud_service as crud_module
from registry.services import workflow_service as workflow_service_module
from registry.services.model_source_crud_service import ModelSourceCrudService
from registry.services.workflow_service import WorkflowService
from registry_pkgs.core.exceptions import ConcurrentModificationException
from registry_pkgs.models.enums import ModelSourceMode
from registry_pkgs.models.model_source import AwsBedrockModelConfig, ModelSource
from registry_pkgs.models.workflow import (
    WorkflowDefinition,
    WorkflowNode,
    WorkflowSchedule,
    WorkflowVersion,
)
from registry_pkgs.workflows.types import BUILTIN_ECHO_EXECUTOR_KEY

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def mongo_db(monkeypatch: pytest.MonkeyPatch):
    """Init Beanie against a throwaway database on the integration MongoDB instance."""
    uri = os.environ.get("MONGO_INTEGRATION_URI")
    if not uri:
        pytest.skip("Set MONGO_INTEGRATION_URI to run real-Mongo workflow/model-source concurrency tests")
    database_name = f"wf_ms_concurrency_test_{uuid4().hex}"
    client = AsyncMongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000)
    db = client[database_name]
    await init_beanie(
        database=db,
        document_models=[WorkflowDefinition, WorkflowVersion, WorkflowSchedule, ModelSource],
    )
    monkeypatch.setattr(workflow_service_module.MongoDB, "get_client", classmethod(lambda cls: client))
    monkeypatch.setattr(workflow_service_module.MongoDB, "get_database", classmethod(lambda cls: db))
    monkeypatch.setattr(crud_module, "get_active_embedding_reindex_job", AsyncMock(return_value=None))
    try:
        yield client, db
    finally:
        await client.drop_database(database_name)
        await client.close()


def _make_workflow(*, version: int = 5, enabled: bool = False, node_name: str = "step-v5") -> WorkflowDefinition:
    return WorkflowDefinition(
        name="Concurrency Workflow",
        enabled=enabled,
        version=version,
        nodes=[
            WorkflowNode(
                name=node_name,
                executor_key=BUILTIN_ECHO_EXECUTOR_KEY,
                step_objective="initial objective",
            )
        ],
    )


def _make_workflow_service() -> WorkflowService:
    acl_service = MagicMock()
    return WorkflowService(acl_service=acl_service)


def _make_model_source(*, display_name: str = "Bedrock Source") -> ModelSource:
    return ModelSource(
        displayName=display_name,
        description="initial description",
        tags=["v1"],
        mode=ModelSourceMode.CHAT,
        providerConfig=AwsBedrockModelConfig(
            awsRegion="us-east-1",
            modelIdOrArn="anthropic.claude-3-5-sonnet",
            baseModelId="anthropic.claude-3-5-sonnet",
        ),
    )


def _make_crud_service() -> ModelSourceCrudService:
    selection_service = MagicMock()
    selection_service.get_selection_or_none = AsyncMock(return_value=None)
    return ModelSourceCrudService(model_gateway_selection_service=selection_service)


async def test_w1_toggle_racing_update_raises_and_next_update_succeeds(mongo_db, monkeypatch: pytest.MonkeyPatch):
    """W1: toggle loads v5, update_workflow commits v6, then toggle writes -> ConcurrentModificationException;
    stored version stays v6 with new nodes, and a subsequent update_workflow succeeds without 409."""
    wf = _make_workflow(version=5, enabled=False, node_name="step-v5")
    await wf.insert()
    user_id = PydanticObjectId()
    service = _make_workflow_service()

    stale_copy = await WorkflowDefinition.get(wf.id)
    assert stale_copy is not None and stale_copy.version == 5

    # Concurrent update commits v6 with new nodes while toggle holds v5.
    v6 = await service.update_workflow(
        str(wf.id),
        WorkflowUpdateRequest(
            nodes=[
                WorkflowNodeInput(
                    name="step-v6",
                    nodeType="step",
                    executorKey=BUILTIN_ECHO_EXECUTOR_KEY,
                    stepObjective="v6 objective",
                )
            ]
        ),
        user_id=user_id,
    )
    assert v6.version == 6
    assert [n.name for n in v6.nodes] == ["step-v6"]

    # Toggle writes using the stale v5 snapshot loaded before the update.
    with monkeypatch.context() as m:
        m.setattr(service, "get_workflow_by_id", AsyncMock(return_value=stale_copy))
        with pytest.raises(ConcurrentModificationException):
            await service.toggle_workflow_status(str(wf.id), enabled=True)

    stored = await WorkflowDefinition.get(wf.id)
    assert stored is not None
    assert stored.version == 6
    assert stored.enabled is False
    assert [n.name for n in stored.nodes] == ["step-v6"]

    # Verify the next update_workflow succeeds (no duplicate archive 409).
    v7 = await service.update_workflow(
        str(wf.id),
        WorkflowUpdateRequest(description="updated to v7"),
        user_id=user_id,
    )
    assert v7.version == 7
    assert v7.description == "updated to v7"


async def test_disable_toggle_racing_update_aborts_and_leaves_schedules_enabled(
    mongo_db, monkeypatch: pytest.MonkeyPatch
):
    """A disable toggle that loses the version race aborts its transaction, leaving enabled schedules enabled."""
    wf = _make_workflow(version=5, enabled=True)
    await wf.insert()
    schedule = WorkflowSchedule(
        workflow_definition_id=wf.id,
        cron_expression="0 * * * *",
        enabled=True,
        created_by=PydanticObjectId(),
    )
    await schedule.insert()

    service = _make_workflow_service()
    stale_copy = await WorkflowDefinition.get(wf.id)
    assert stale_copy is not None

    await service.update_workflow(
        str(wf.id),
        WorkflowUpdateRequest(description="bumped to v6"),
        user_id=PydanticObjectId(),
    )

    monkeypatch.setattr(service, "get_workflow_by_id", AsyncMock(return_value=stale_copy))
    with pytest.raises(ConcurrentModificationException):
        await service.toggle_workflow_status(str(wf.id), enabled=False)

    refreshed_schedule = await WorkflowSchedule.get(schedule.id)
    assert refreshed_schedule is not None
    assert refreshed_schedule.enabled is True


async def test_toggle_racing_delete_raises_and_workflow_stays_deleted(mongo_db, monkeypatch: pytest.MonkeyPatch):
    """A toggle that races a delete must raise ConcurrentModificationException and never resurrect the document."""
    wf = _make_workflow(version=1, enabled=False)
    await wf.insert()

    service = _make_workflow_service()
    stale_copy = await WorkflowDefinition.get(wf.id)
    assert stale_copy is not None

    await wf.delete()

    monkeypatch.setattr(service, "get_workflow_by_id", AsyncMock(return_value=stale_copy))
    with pytest.raises(ConcurrentModificationException):
        await service.toggle_workflow_status(str(wf.id), enabled=True)

    assert await WorkflowDefinition.get(wf.id) is None


async def test_model_source_patch_racing_soft_delete_keeps_deleted_at(mongo_db):
    """A PATCH racing a soft delete must raise ConcurrentModificationException and leave deletedAt set."""
    source = _make_model_source()
    await source.insert()

    patch_copy = await ModelSource.get(source.id)
    delete_copy = await ModelSource.get(source.id)
    assert patch_copy is not None and delete_copy is not None

    service = _make_crud_service()
    deleted = await service.soft_delete(delete_copy)
    assert deleted.deletedAt is not None

    with pytest.raises(ConcurrentModificationException):
        await service.update_source(patch_copy, {"displayName": "Resurrected"}, updated_by="editor")

    stored = await ModelSource.get(source.id)
    assert stored is not None
    assert stored.deletedAt is not None
    assert stored.displayName == "Bedrock Source"


async def test_model_source_two_concurrent_patches_second_raises(mongo_db):
    """Two PATCHes loaded from the same snapshot: first wins, second raises ConcurrentModificationException."""
    source = _make_model_source()
    await source.insert()

    first_copy = await ModelSource.get(source.id)
    second_copy = await ModelSource.get(source.id)
    assert first_copy is not None and second_copy is not None

    service = _make_crud_service()
    updated_first = await service.update_source(first_copy, {"displayName": "First Name"}, updated_by="u1")
    assert updated_first.displayName == "First Name"

    with pytest.raises(ConcurrentModificationException):
        await service.update_source(second_copy, {"description": "Second Description"}, updated_by="u2")

    stored = await ModelSource.get(source.id)
    assert stored is not None
    assert stored.displayName == "First Name"
    assert stored.description == "initial description"
    assert stored.updatedBy == "u1"


async def test_model_source_same_millisecond_patches_second_raises(mongo_db, monkeypatch: pytest.MonkeyPatch):
    """Regression: even when the clock is frozen within the same BSON millisecond, the second stale PATCH gets 409."""
    from datetime import datetime

    from registry_pkgs.models import model_source as model_source_module

    source = _make_model_source()
    await source.insert()

    first_copy = await ModelSource.get(source.id)
    second_copy = await ModelSource.get(source.id)
    assert first_copy is not None and second_copy is not None
    loaded_ts = first_copy.updatedAt

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return loaded_ts if tz is None else loaded_ts.astimezone(tz)

    monkeypatch.setattr(model_source_module, "datetime", _FrozenDatetime)

    service = _make_crud_service()
    updated_first = await service.update_source(first_copy, {"displayName": "First Same-Ms"}, updated_by="u1")
    assert updated_first.updatedAt > loaded_ts

    with pytest.raises(ConcurrentModificationException):
        await service.update_source(second_copy, {"displayName": "Stale Overwrite"}, updated_by="u2")

    stored = await ModelSource.get(source.id)
    assert stored is not None
    assert stored.displayName == "First Same-Ms"
    assert stored.updatedBy == "u1"


async def test_model_source_single_patch_preserves_unmodified_provider_config_sibling_key(mongo_db):
    """Changing only displayName writes only changed fields, leaving a raw-written providerConfig sibling untouched."""
    _, db = mongo_db
    source = _make_model_source()
    await source.insert()

    # Load fresh, then simulate a raw writer adding a sibling key under providerConfig without touching updatedAt.
    loaded = await ModelSource.get(source.id)
    assert loaded is not None
    loaded_updated_at = loaded.updatedAt

    collection = db[ModelSource.get_settings().name]
    await collection.update_one(
        {"_id": source.id},
        {"$set": {"providerConfig.rawSiblingKey": "keep-me"}},
    )

    service = _make_crud_service()
    updated = await service.update_source(loaded, {"displayName": "Renamed Source"}, updated_by="u1")
    assert updated.displayName == "Renamed Source"
    assert updated.updatedAt > loaded_updated_at

    raw_doc = await collection.find_one({"_id": source.id})
    assert raw_doc is not None
    assert raw_doc["displayName"] == "Renamed Source"
    assert raw_doc["providerConfig"]["rawSiblingKey"] == "keep-me"
