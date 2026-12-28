import logging
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError, OperationFailure

from registry.schemas.acl_schema import ResourcePermissions
from registry.schemas.workflow_api_schemas import (
    RouterChoiceInput,
    WorkflowCreateRequest,
    WorkflowNodeInput,
    WorkflowUpdateRequest,
)
from registry.services import workflow_service
from registry.services.workflow_service import (
    ExecutorRefResolution,
    PreparedWorkflowRunDefinition,
    WorkflowRunStats,
    WorkflowService,
)
from registry_pkgs.database.mongodb import MongoDB
from registry_pkgs.models.enums import ModelSourceMode
from registry_pkgs.models.extended_access_role import RegistryResourceType
from registry_pkgs.models.workflow import WorkflowNode


class _WorkflowFindQuery:
    def __init__(self, *, total: int = 0, workflows: list | None = None):
        self._total = total
        self._workflows = workflows or []

    async def count(self):
        return self._total

    def sort(self, *_args, **_kwargs):
        return self

    def skip(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    async def to_list(self):
        return self._workflows


class _ListQuery:
    def __init__(self, items: list):
        self._items = items

    async def to_list(self):
        return self._items


def _patch_executor_ref_queries(
    monkeypatch: pytest.MonkeyPatch,
    *,
    mcp_names: set[str] | None = None,
    a2a_paths: set[str] | None = None,
) -> list[tuple[str, dict]]:
    captured_queries: list[tuple[str, dict]] = []
    mcp_names = mcp_names or set()
    a2a_paths = a2a_paths or set()

    def fake_mcp_find(query: dict, **_kwargs):
        captured_queries.append(("mcp", query))
        requested = set(query["serverName"]["$in"])
        return _ListQuery(
            [SimpleNamespace(serverName=name, id=PydanticObjectId()) for name in sorted(mcp_names & requested)]
        )

    def fake_a2a_find(query: dict, **_kwargs):
        captured_queries.append(("a2a", query))
        requested = set(query["path"]["$in"])
        return _ListQuery([SimpleNamespace(path=path, id=PydanticObjectId()) for path in sorted(a2a_paths & requested)])

    monkeypatch.setattr(workflow_service.ExtendedMCPServer, "find", fake_mcp_find)
    monkeypatch.setattr(workflow_service.A2AAgent, "find", fake_a2a_find)
    return captured_queries


@pytest.mark.asyncio
async def test_list_workflows_escapes_regex_query(monkeypatch: pytest.MonkeyPatch):
    captured_filters = []

    def fake_find(filters):
        captured_filters.append(filters)
        return _WorkflowFindQuery()

    monkeypatch.setattr(workflow_service.WorkflowDefinition, "find", fake_find)

    await WorkflowService(acl_service=AsyncMock()).list_workflows(query="a.b[")

    search_pattern = captured_filters[0]["$or"][0]["name"]
    assert search_pattern == {"$regex": re.escape("a.b["), "$options": "i"}


@pytest.mark.asyncio
async def test_get_run_stats_empty_ids_does_not_query(monkeypatch: pytest.MonkeyPatch):
    aggregate = MagicMock()
    monkeypatch.setattr(workflow_service.WorkflowRun, "aggregate", aggregate)

    result = await WorkflowService(acl_service=AsyncMock()).get_run_stats([])

    assert result == {}
    aggregate.assert_not_called()


@pytest.mark.asyncio
async def test_get_run_stats_includes_default_for_workflow_without_runs(monkeypatch: pytest.MonkeyPatch):
    workflow_id = PydanticObjectId()
    aggregate = MagicMock(return_value=_ListQuery([]))
    monkeypatch.setattr(workflow_service.WorkflowRun, "aggregate", aggregate)

    result = await WorkflowService(acl_service=AsyncMock()).get_run_stats([workflow_id])

    assert result == {workflow_id: WorkflowRunStats(run_count=0, last_run_at=None)}
    aggregate.assert_called_once()


@pytest.mark.asyncio
async def test_get_run_stats_maps_batched_aggregation_results(monkeypatch: pytest.MonkeyPatch):
    workflow_with_runs_id = PydanticObjectId()
    workflow_without_runs_id = PydanticObjectId()
    last_run_at = datetime(2026, 8, 18, 19, 32, 56, tzinfo=UTC)
    aggregate = MagicMock(
        return_value=_ListQuery(
            [
                {
                    "_id": workflow_with_runs_id,
                    "runCount": 19,
                    "lastRunAt": last_run_at,
                }
            ]
        )
    )
    monkeypatch.setattr(workflow_service.WorkflowRun, "aggregate", aggregate)

    result = await WorkflowService(acl_service=AsyncMock()).get_run_stats(
        [workflow_with_runs_id, workflow_without_runs_id]
    )

    assert result[workflow_with_runs_id] == WorkflowRunStats(run_count=19, last_run_at=last_run_at)
    assert result[workflow_without_runs_id] == WorkflowRunStats(run_count=0, last_run_at=None)
    aggregate.assert_called_once_with(
        [
            {"$match": {"workflow_definition_id": {"$in": [workflow_with_runs_id, workflow_without_runs_id]}}},
            {
                "$group": {
                    "_id": "$workflow_definition_id",
                    "runCount": {"$sum": 1},
                    "lastRunAt": {"$max": "$started_at"},
                }
            },
        ]
    )


@pytest.mark.asyncio
async def test_create_workflow_does_not_convert_unexpected_errors_to_value_error(monkeypatch: pytest.MonkeyPatch):
    class FailingWorkflowDefinition:
        def __init__(self, **_kwargs):
            pass

        async def insert(self, **_kwargs):
            raise RuntimeError("database unavailable")

    monkeypatch.setattr(workflow_service, "WorkflowDefinition", FailingWorkflowDefinition)
    monkeypatch.setattr(
        WorkflowService, "_validate_executor_refs", AsyncMock(return_value=ExecutorRefResolution({}, {}))
    )
    monkeypatch.setattr(WorkflowService, "_authorize_executor_refs", AsyncMock(return_value=None))

    request = WorkflowCreateRequest(
        name="Demo workflow",
        canvas={"viewport": {"x": 0, "y": 0, "zoom": 1}},
        nodes=[WorkflowNodeInput(name="Fetch", nodeType="step", executorKey="tool", stepObjective="fetch data")],
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await WorkflowService(acl_service=AsyncMock()).create_workflow(request, user_id=PydanticObjectId())


@pytest.mark.asyncio
async def test_create_workflow_unknown_referenced_node_name_raises_before_executor_check(
    monkeypatch: pytest.MonkeyPatch,
):
    """The cross-node referenced_node_names check runs when WorkflowDefinition is
    constructed, before _validate_executor_refs or any DB write."""
    monkeypatch.setattr(WorkflowService, "_validate_executor_refs", AsyncMock(side_effect=AssertionError))

    request = WorkflowCreateRequest(
        name="Demo workflow",
        canvas={"viewport": {"x": 0, "y": 0, "zoom": 1}},
        nodes=[
            WorkflowNodeInput(
                name="echo",
                nodeType="step",
                executorKey="tool",
                stepObjective="echo typo",
                referencedNodeNames=["Typo Name"],
            ),
        ],
    )

    with pytest.raises(ValueError, match="references unknown node names"):
        await WorkflowService(acl_service=AsyncMock()).create_workflow(request, user_id=PydanticObjectId())


@pytest.mark.asyncio
async def test_validate_executor_refs_passes_for_valid_mcp_server_and_a2a_agent(monkeypatch: pytest.MonkeyPatch):
    service = WorkflowService(acl_service=AsyncMock())
    captured_queries = _patch_executor_ref_queries(
        monkeypatch,
        mcp_names={"github"},
        a2a_paths={"deep-intel", "researcher"},
    )
    nodes = [
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="mcp", nodeType="step", executorKey="github", stepObjective="run mcp")
        ),
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="a2a", nodeType="step", executorKey="deep-intel", stepObjective="run a2a")
        ),
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="pool", nodeType="step", a2aPool=["researcher"], stepObjective="run pool")
        ),
    ]

    await service._validate_executor_refs(nodes)

    assert captured_queries[0] == (
        "mcp",
        {"serverName": {"$in": ["deep-intel", "github"]}, "config.enabled": True},
    )
    assert captured_queries[1] == ("a2a", {"path": {"$in": ["deep-intel"]}, "config.enabled": True})
    assert captured_queries[2] == ("a2a", {"path": {"$in": ["researcher"]}, "config.enabled": True})


@pytest.mark.asyncio
async def test_validate_model_source_refs_accepts_active_chat_source(monkeypatch: pytest.MonkeyPatch):
    source_id = PydanticObjectId()
    source = SimpleNamespace(id=source_id, deletedAt=None, mode=ModelSourceMode.CHAT)
    monkeypatch.setattr(workflow_service.ModelSource, "find", lambda *_a, **_kw: _ListQuery([source]))
    node = WorkflowNode(name="step", executor_key="tool", model_source_id=str(source_id), step_objective="run")

    await WorkflowService._validate_model_source_refs([node])


@pytest.mark.asyncio
async def test_validate_model_source_refs_accepts_uppercase_object_id(monkeypatch: pytest.MonkeyPatch):
    source_id = PydanticObjectId("abcdefabcdefabcdefabcdef")
    source = SimpleNamespace(id=source_id, deletedAt=None, mode=ModelSourceMode.CHAT)
    monkeypatch.setattr(workflow_service.ModelSource, "find", lambda *_a, **_kw: _ListQuery([source]))
    node = WorkflowNode(
        name="step",
        executor_key="tool",
        model_source_id=str(source_id).upper(),
        step_objective="run",
    )

    await WorkflowService._validate_model_source_refs([node])


@pytest.mark.asyncio
async def test_validate_model_source_refs_rejects_invalid_id() -> None:
    node = WorkflowNode(name="step", executor_key="tool", model_source_id="invalid", step_objective="run")

    with pytest.raises(HTTPException, match="Unknown model source") as exc_info:
        await WorkflowService._validate_model_source_refs([node])
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [False, True])
async def test_validate_model_source_refs_rejects_missing_or_deleted(
    monkeypatch: pytest.MonkeyPatch,
    deleted: bool,
) -> None:
    source_id = PydanticObjectId()
    sources = [SimpleNamespace(id=source_id, deletedAt=datetime.now(UTC), mode=ModelSourceMode.CHAT)] if deleted else []
    monkeypatch.setattr(workflow_service.ModelSource, "find", lambda *_a, **_kw: _ListQuery(sources))
    node = WorkflowNode(name="step", executor_key="tool", model_source_id=str(source_id), step_objective="run")

    with pytest.raises(HTTPException, match="Unknown model source") as exc_info:
        await WorkflowService._validate_model_source_refs([node])
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_validate_model_source_refs_rejects_embedding_source(monkeypatch: pytest.MonkeyPatch):
    source_id = PydanticObjectId()
    source = SimpleNamespace(id=source_id, deletedAt=None, mode=ModelSourceMode.EMBEDDING)
    monkeypatch.setattr(workflow_service.ModelSource, "find", lambda *_a, **_kw: _ListQuery([source]))
    node = WorkflowNode(name="step", executor_key="tool", model_source_id=str(source_id), step_objective="run")

    with pytest.raises(HTTPException, match="must have mode 'chat'") as exc_info:
        await WorkflowService._validate_model_source_refs([node])
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_source", ["missing", "deleted", "embedding"])
async def test_create_workflow_returns_400_for_invalid_model_source(
    monkeypatch: pytest.MonkeyPatch,
    invalid_source: str,
) -> None:
    """Exercise the workflow save boundary, not only the private reference validator."""

    class UnpersistedWorkflow:
        def __init__(self, **kwargs):
            self.id = PydanticObjectId()
            self.name = kwargs["name"]
            self.nodes = kwargs["nodes"]
            self.insert = AsyncMock()

    monkeypatch.setattr(workflow_service, "WorkflowDefinition", UnpersistedWorkflow)
    source_id = PydanticObjectId()
    sources = []
    if invalid_source == "deleted":
        sources = [SimpleNamespace(id=source_id, deletedAt=datetime.now(UTC), mode=ModelSourceMode.CHAT)]
    elif invalid_source == "embedding":
        sources = [SimpleNamespace(id=source_id, deletedAt=None, mode=ModelSourceMode.EMBEDDING)]
    monkeypatch.setattr(workflow_service.ModelSource, "find", lambda *_a, **_kw: _ListQuery(sources))
    request = WorkflowCreateRequest(
        name="Invalid model workflow",
        canvas={"viewport": {"x": 0, "y": 0, "zoom": 1}},
        nodes=[
            WorkflowNodeInput(
                name="step",
                nodeType="step",
                executorKey="tool",
                modelSourceId=str(source_id),
                stepObjective="run",
            )
        ],
    )

    with pytest.raises(HTTPException) as exc_info:
        await WorkflowService(acl_service=AsyncMock()).create_workflow(
            request,
            user_id=PydanticObjectId(),
        )

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_validate_executor_refs_returns_400_for_unknown_executor_key(monkeypatch: pytest.MonkeyPatch):
    service = WorkflowService(acl_service=AsyncMock())
    _patch_executor_ref_queries(monkeypatch, mcp_names=set(), a2a_paths=set())
    nodes = [
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="bad", nodeType="step", executorKey="typo", stepObjective="run bad")
        )
    ]

    with pytest.raises(HTTPException) as exc_info:
        await service._validate_executor_refs(nodes)

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Unknown executor key: 'typo'"


@pytest.mark.asyncio
async def test_validate_executor_refs_returns_400_for_unknown_a2a_pool_path(monkeypatch: pytest.MonkeyPatch):
    service = WorkflowService(acl_service=AsyncMock())
    _patch_executor_ref_queries(monkeypatch, a2a_paths=set())
    nodes = [
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="pool", nodeType="step", a2aPool=["missing"], stepObjective="run pool")
        )
    ]

    with pytest.raises(HTTPException) as exc_info:
        await service._validate_executor_refs(nodes)

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Unknown a2aPool agent path: 'missing'"


@pytest.mark.asyncio
async def test_validate_executor_refs_finds_bad_key_in_nested_step(monkeypatch: pytest.MonkeyPatch):
    service = WorkflowService(acl_service=AsyncMock())
    _patch_executor_ref_queries(monkeypatch, mcp_names=set(), a2a_paths=set())
    parallel = service._convert_api_node_to_model(
        WorkflowNodeInput(
            name="par",
            nodeType="parallel",
            children=[
                WorkflowNodeInput(name="ok", nodeType="step", executorKey="echo", stepObjective="run ok"),
                WorkflowNodeInput(name="bad", nodeType="step", executorKey="missing", stepObjective="run bad"),
            ],
        )
    )

    with pytest.raises(HTTPException) as exc_info:
        await service._validate_executor_refs([parallel])

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Unknown executor key: 'missing'"


@pytest.mark.asyncio
async def test_validate_executor_refs_warns_on_model_override_for_direct_a2a_node(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A modelSourceId on a direct A2A node is kept but warned about; MCP and pool nodes stay silent."""
    service = WorkflowService(acl_service=AsyncMock())
    _patch_executor_ref_queries(monkeypatch, mcp_names={"github"}, a2a_paths={"deep-intel", "researcher"})
    monkeypatch.setattr(WorkflowService, "_validate_model_source_refs", AsyncMock())
    source_id = str(PydanticObjectId())
    parallel = service._convert_api_node_to_model(
        WorkflowNodeInput(
            name="par",
            nodeType="parallel",
            children=[
                WorkflowNodeInput(
                    name="a2a-node",
                    nodeType="step",
                    executorKey="/deep-intel",
                    modelSourceId=source_id,
                    stepObjective="run a2a",
                ),
                WorkflowNodeInput(
                    name="mcp-node",
                    nodeType="step",
                    executorKey="github",
                    modelSourceId=source_id,
                    stepObjective="run mcp",
                ),
                WorkflowNodeInput(
                    name="pool-node",
                    nodeType="step",
                    a2aPool=["researcher"],
                    modelSourceId=source_id,
                    stepObjective="run pool",
                ),
            ],
        )
    )

    with caplog.at_level(logging.WARNING, logger=workflow_service.__name__):
        await service._validate_executor_refs([parallel])

    assert "'a2a-node'" in caplog.text and "ignored" in caplog.text
    assert "mcp-node" not in caplog.text
    assert "pool-node" not in caplog.text
    # The override is kept on the node, not stripped.
    assert parallel.children[0].model_source_id == source_id


def test_convert_step_node_preserves_executor_key():
    api_node = WorkflowNodeInput(
        name="fetch",
        nodeType="step",
        executorKey="tool-fetch",
        stepObjective="fetch data",
    )
    model = WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)
    assert model.name == "fetch"
    assert model.node_type == "step"
    assert model.executor_key == "tool-fetch"
    assert model.step_objective == "fetch data"
    assert model.children == []
    assert model.true_steps == []
    assert model.false_steps == []
    assert model.choices == []


def test_convert_condition_node_maps_true_and_false_steps_recursively():
    """AS-1606 motivating shape: CONDITION with multi-step true & false branches."""
    api_node = WorkflowNodeInput(
        name="B",
        nodeType="condition",
        conditionCel="input.routeToTrue == true",
        trueSteps=[
            WorkflowNodeInput(name="C", nodeType="step", executorKey="tool-c", stepObjective="run C"),
            WorkflowNodeInput(name="E", nodeType="step", executorKey="tool-e", stepObjective="run E"),
            WorkflowNodeInput(name="G", nodeType="step", executorKey="tool-g", stepObjective="run G"),
        ],
        falseSteps=[
            WorkflowNodeInput(name="D", nodeType="step", executorKey="tool-d", stepObjective="run D"),
            WorkflowNodeInput(name="F", nodeType="step", executorKey="tool-f", stepObjective="run F"),
            WorkflowNodeInput(name="H", nodeType="step", executorKey="tool-h", stepObjective="run H"),
        ],
    )

    model = WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)

    assert model.node_type == "condition"
    assert model.condition_cel == "input.routeToTrue == true"
    assert [n.name for n in model.true_steps] == ["C", "E", "G"]
    assert [n.executor_key for n in model.true_steps] == ["tool-c", "tool-e", "tool-g"]
    assert [n.name for n in model.false_steps] == ["D", "F", "H"]
    assert model.children == []
    assert model.choices == []


def test_convert_router_node_maps_choices_with_multi_step_pipelines():
    api_node = WorkflowNodeInput(
        name="research-router",
        nodeType="router",
        conditionCel="input.strategy",
        choices=[
            RouterChoiceInput(
                name="tech",
                steps=[
                    WorkflowNodeInput(name="hn", nodeType="step", executorKey="hn-tool", stepObjective="run hn"),
                    WorkflowNodeInput(name="deep", nodeType="step", executorKey="deep-tool", stepObjective="run deep"),
                ],
            ),
            RouterChoiceInput(
                name="general",
                steps=[WorkflowNodeInput(name="web", nodeType="step", executorKey="web-tool", stepObjective="run web")],
            ),
        ],
    )

    model = WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)

    assert model.node_type == "router"
    assert model.condition_cel == "input.strategy"
    assert model.children == []
    assert model.true_steps == []
    assert model.false_steps == []
    assert [c.name for c in model.choices] == ["tech", "general"]
    assert [s.name for s in model.choices[0].steps] == ["hn", "deep"]
    assert [s.executor_key for s in model.choices[0].steps] == ["hn-tool", "deep-tool"]
    assert [s.name for s in model.choices[1].steps] == ["web"]


def test_convert_condition_node_with_nested_router_recursively_converts():
    """Recursion must reach into router.choices[*].steps inside a condition branch."""
    api_node = WorkflowNodeInput(
        name="outer",
        nodeType="condition",
        conditionCel="x",
        trueSteps=[
            WorkflowNodeInput(
                name="inner-router",
                nodeType="router",
                conditionCel="step_choices[0]",
                choices=[
                    RouterChoiceInput(
                        name="a",
                        steps=[
                            WorkflowNodeInput(
                                name="a1", nodeType="step", executorKey="tool-a1", stepObjective="run a1"
                            ),
                            WorkflowNodeInput(
                                name="a2", nodeType="step", executorKey="tool-a2", stepObjective="run a2"
                            ),
                        ],
                    ),
                    RouterChoiceInput(
                        name="b",
                        steps=[
                            WorkflowNodeInput(name="b1", nodeType="step", executorKey="tool-b1", stepObjective="run b1")
                        ],
                    ),
                ],
            ),
        ],
    )

    model = WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)

    assert model.node_type == "condition"
    assert len(model.true_steps) == 1
    inner = model.true_steps[0]
    assert inner.node_type == "router"
    assert [c.name for c in inner.choices] == ["a", "b"]
    assert [s.name for s in inner.choices[0].steps] == ["a1", "a2"]
    assert [s.name for s in inner.choices[1].steps] == ["b1"]


def test_convert_api_node_generates_id_when_missing():
    api_node = WorkflowNodeInput(name="x", nodeType="step", executorKey="tool", stepObjective="run x")
    model = WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)
    assert isinstance(model.id, str) and len(model.id) > 0


def test_convert_api_node_preserves_explicit_id():
    api_node = WorkflowNodeInput(
        id="custom-id",
        name="x",
        nodeType="step",
        executorKey="tool",
        stepObjective="run x",
    )
    model = WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)
    assert model.id == "custom-id"


def test_convert_api_node_preserves_referenced_node_names():
    api_node = WorkflowNodeInput(
        name="echo",
        nodeType="step",
        executorKey="tool",
        stepObjective="echo weather",
        referencedNodeNames=["Weather Agent"],
    )
    model = WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)
    assert model.referenced_node_names == ["Weather Agent"]
    assert model.step_objective == "echo weather"


def test_convert_api_node_defaults_referenced_node_names_to_empty_list():
    api_node = WorkflowNodeInput(name="echo", nodeType="step", executorKey="tool", stepObjective="echo input")
    model = WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)
    assert model.referenced_node_names == []


def test_convert_api_node_rejects_step_without_step_objective():
    api_node = WorkflowNodeInput(name="echo", nodeType="step", executorKey="tool")
    with pytest.raises(ValueError, match="step node requires step_objective"):
        WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)


def test_convert_api_node_rejects_step_objective_on_non_step_node():
    api_node = WorkflowNodeInput(
        name="par",
        nodeType="parallel",
        stepObjective="not allowed",
        children=[
            WorkflowNodeInput(name="a", nodeType="step", executorKey="tool-a", stepObjective="run a"),
            WorkflowNodeInput(name="b", nodeType="step", executorKey="tool-b", stepObjective="run b"),
        ],
    )
    with pytest.raises(ValueError, match="step_objective is only valid on step nodes"):
        WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)


def test_convert_api_node_rejects_referenced_node_names_on_non_step_node():
    api_node = WorkflowNodeInput(
        name="par",
        nodeType="parallel",
        referencedNodeNames=["x"],
        children=[
            WorkflowNodeInput(name="a", nodeType="step", executorKey="tool-a", stepObjective="run a"),
            WorkflowNodeInput(name="b", nodeType="step", executorKey="tool-b", stepObjective="run b"),
        ],
    )
    with pytest.raises(ValueError, match="referenced_node_names is only supported on step nodes"):
        WorkflowService(acl_service=AsyncMock())._convert_api_node_to_model(api_node)


@pytest.mark.asyncio
async def test_create_workflow_rejects_duplicate_node_names_before_executor_check(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(WorkflowService, "_validate_executor_refs", AsyncMock(side_effect=AssertionError))

    request = WorkflowCreateRequest(
        name="Demo workflow",
        canvas={"viewport": {"x": 0, "y": 0, "zoom": 1}},
        nodes=[
            WorkflowNodeInput(name="dup", nodeType="step", executorKey="tool-a", stepObjective="run first"),
            WorkflowNodeInput(name="dup", nodeType="step", executorKey="tool-b", stepObjective="run second"),
        ],
    )

    with pytest.raises(ValueError, match="duplicates found: \\['dup'\\]"):
        await WorkflowService(acl_service=AsyncMock()).create_workflow(request, user_id=PydanticObjectId())


# ---------------------------------------------------------------------------
# Versioning
# ---------------------------------------------------------------------------
class _FakeWorkflow:
    """Stand-in for a loaded WorkflowDefinition supporting version + save."""

    def __init__(self, version: int = 1):
        from datetime import UTC, datetime

        from beanie import PydanticObjectId

        self.id = PydanticObjectId()
        self.name = "old-name"
        self.description = None
        self.version = version
        self.updated_at = datetime.now(UTC)
        self.saved = False
        self.enabled = True

    def model_dump(self, mode: str | None = None):
        return {"name": self.name, "version": self.version}

    def model_dump_json(self):
        return f'{{"name": "{self.name}", "version": {self.version}}}'

    async def save(self, **_kwargs):
        self.saved = True


def _historical_snapshot(workflow_id: PydanticObjectId, *, version: int = 2, executor_key: str = "old-tool") -> dict:
    return {
        "id": str(workflow_id),
        "name": "historical-workflow",
        "description": None,
        "nodes": [
            {
                "name": "historical-step",
                "node_type": "step",
                "executor_key": executor_key,
                "step_objective": "Run the historical step",
            }
        ],
        "enabled": True,
        "version": version,
        "created_at": datetime.now(UTC).isoformat(),
        "updated_at": datetime.now(UTC).isoformat(),
    }


# ── Transaction + collection mocks for update_workflow ─────────────────────────


class _FakeTxnCtx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeTxnSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def start_transaction(self):
        return _FakeTxnCtx()


class _FakeTxnClient:
    def start_session(self):
        return _FakeTxnSession()


def _patch_update_transaction(monkeypatch, *, found_doc, refreshed=None, insert_exc=None):
    """Patch the transaction + collection machinery used by update_workflow.

    Args:
        found_doc:   What ``find_one_and_update`` returns (None simulates a lost
                     optimistic-lock race → 409).
        refreshed:   Object returned by the final ``WorkflowDefinition.get`` re-fetch.
        insert_exc:  Exception raised by ``WorkflowVersion.insert`` (e.g. DuplicateKeyError).

    Returns ``(collection, inserted)`` where ``collection.find_one_and_update`` is an
    AsyncMock and ``inserted`` collects archived WorkflowVersion kwargs.
    """
    from registry.services.workflow_service import WorkflowDefinition

    monkeypatch.setattr(MongoDB, "get_client", lambda: _FakeTxnClient())
    collection = SimpleNamespace(find_one_and_update=AsyncMock(return_value=found_doc))
    fake_db = SimpleNamespace(get_collection=lambda _name: collection)
    monkeypatch.setattr(MongoDB, "get_database", lambda: fake_db)
    monkeypatch.setattr(
        WorkflowDefinition,
        "get_settings",
        lambda: SimpleNamespace(name="workflow_definitions", pymongo_collection=AsyncMock()),
    )
    monkeypatch.setattr(WorkflowDefinition, "get", AsyncMock(return_value=refreshed))

    inserted: list[dict] = []

    class _FakeWorkflowVersion:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def insert(self, session=None):
            if insert_exc is not None:
                raise insert_exc
            inserted.append(self.kwargs)

    monkeypatch.setattr(workflow_service, "WorkflowVersion", _FakeWorkflowVersion)
    return collection, inserted


@pytest.mark.asyncio
async def test_update_workflow_bumps_version_and_snapshots_history(monkeypatch: pytest.MonkeyPatch):
    from registry.schemas.workflow_api_schemas import WorkflowUpdateRequest

    fake_wf = _FakeWorkflow(version=4)

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)

    refreshed = SimpleNamespace(id=fake_wf.id, version=5, name="new-name")
    collection, inserted = _patch_update_transaction(
        monkeypatch, found_doc={"_id": fake_wf.id, "version": 5}, refreshed=refreshed
    )

    result = await WorkflowService(acl_service=AsyncMock()).update_workflow(
        workflow_id=str(fake_wf.id),
        data=WorkflowUpdateRequest(name="new-name"),
        user_id=PydanticObjectId(),
    )

    # Returned the re-fetched, version-bumped document.
    assert result.version == 5
    assert result.name == "new-name"

    # The bump used an optimistic conditional filter (version == previous_version).
    call = collection.find_one_and_update.await_args
    assert call.args[0] == {"_id": fake_wf.id, "version": 4}
    assert call.args[1]["$set"]["version"] == 5

    # Prior version (4) archived into history with a checksum.
    assert len(inserted) == 1
    assert inserted[0]["version"] == 4
    assert inserted[0]["workflow_id"] == fake_wf.id
    assert isinstance(inserted[0]["checksum"], str) and len(inserted[0]["checksum"]) == 64


@pytest.mark.asyncio
async def test_update_workflow_returns_409_on_concurrent_modification(monkeypatch: pytest.MonkeyPatch):
    """When a concurrent writer bumped the version first, the conditional update
    matches nothing → 409 (lost-update prevention), and no history row is written."""
    from registry.schemas.workflow_api_schemas import WorkflowUpdateRequest

    fake_wf = _FakeWorkflow(version=4)

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)
    _collection, inserted = _patch_update_transaction(monkeypatch, found_doc=None)

    with pytest.raises(HTTPException) as exc_info:
        await WorkflowService(acl_service=AsyncMock()).update_workflow(
            workflow_id=str(fake_wf.id), data=WorkflowUpdateRequest(name="new-name"), user_id=PydanticObjectId()
        )

    assert exc_info.value.status_code == 409
    assert inserted == []  # no version archived when the bump lost the race


@pytest.mark.asyncio
async def test_update_workflow_returns_409_on_duplicate_version(monkeypatch: pytest.MonkeyPatch):
    """A racing archive of the same (workflow_id, version) violates the unique index;
    the DuplicateKeyError is mapped to 409 rather than bubbling up as a 500."""
    from registry.schemas.workflow_api_schemas import WorkflowUpdateRequest

    fake_wf = _FakeWorkflow(version=4)

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)
    _patch_update_transaction(
        monkeypatch,
        found_doc={"_id": fake_wf.id, "version": 5},
        insert_exc=DuplicateKeyError("E11000 duplicate key"),
    )

    with pytest.raises(HTTPException) as exc_info:
        await WorkflowService(acl_service=AsyncMock()).update_workflow(
            workflow_id=str(fake_wf.id), data=WorkflowUpdateRequest(name="new-name"), user_id=PydanticObjectId()
        )

    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_update_workflow_invalid_nodes_writes_nothing(monkeypatch: pytest.MonkeyPatch):
    """A model-validation failure mid-update must not bump the version or leave an
    orphan version-history row (validation runs before any DB write)."""
    from registry.schemas.workflow_api_schemas import WorkflowNodeInput, WorkflowUpdateRequest

    fake_wf = _FakeWorkflow(version=4)

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)
    collection, inserted = _patch_update_transaction(monkeypatch, found_doc={"_id": fake_wf.id, "version": 5})

    # A parallel node with no children fails WorkflowNode shape validation during conversion.
    bad_update = WorkflowUpdateRequest(nodes=[WorkflowNodeInput(name="p", nodeType="parallel")])

    with pytest.raises(ValueError, match="parallel node requires at least 2 children"):
        await WorkflowService(acl_service=AsyncMock()).update_workflow(
            workflow_id=str(fake_wf.id), data=bad_update, user_id=PydanticObjectId()
        )

    # Validation raised before the conditional update or any history write.
    collection.find_one_and_update.assert_not_awaited()
    assert inserted == []


@pytest.mark.asyncio
async def test_update_workflow_unknown_referenced_node_name_writes_nothing(monkeypatch: pytest.MonkeyPatch):
    """referenced_node_names pointing at a name absent from the definition fails the
    cross-node WorkflowDefinition validator during update, before any DB write."""
    from registry.schemas.workflow_api_schemas import WorkflowNodeInput, WorkflowUpdateRequest

    fake_wf = _FakeWorkflow(version=4)

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)
    collection, inserted = _patch_update_transaction(monkeypatch, found_doc={"_id": fake_wf.id, "version": 5})

    bad_update = WorkflowUpdateRequest(
        nodes=[
            WorkflowNodeInput(
                name="echo",
                nodeType="step",
                executorKey="tool",
                stepObjective="echo typo",
                referencedNodeNames=["Typo Name"],
            ),
        ]
    )

    with pytest.raises(ValueError, match="references unknown node names"):
        await WorkflowService(acl_service=AsyncMock()).update_workflow(
            workflow_id=str(fake_wf.id), data=bad_update, user_id=PydanticObjectId()
        )

    collection.find_one_and_update.assert_not_awaited()
    assert inserted == []


@pytest.mark.asyncio
async def test_list_versions_includes_history_and_current(monkeypatch: pytest.MonkeyPatch):
    fake_wf = _FakeWorkflow(version=3)

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)

    from datetime import UTC, datetime
    from types import SimpleNamespace

    history = [
        SimpleNamespace(version=1, created_at=datetime.now(UTC), checksum="c1"),
        SimpleNamespace(version=2, created_at=datetime.now(UTC), checksum="c2"),
    ]

    class _Query:
        def sort(self, *_a, **_k):
            return self

        async def to_list(self):
            return history

    monkeypatch.setattr(workflow_service.WorkflowVersion, "find", lambda *_a, **_k: _Query())

    versions = await WorkflowService(acl_service=AsyncMock()).list_versions(str(fake_wf.id))

    assert [v["version"] for v in versions] == [1, 2, 3]  # history + current
    assert versions[-1]["version"] == 3  # current appended last


@pytest.mark.asyncio
async def test_trigger_run_resolves_requested_historical_version(monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace

    fake_wf = _FakeWorkflow(version=3)

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)

    historical = SimpleNamespace(version=2, definition=_historical_snapshot(fake_wf.id))

    async def fake_find_one(*_a, **_k):
        return historical

    monkeypatch.setattr(workflow_service.WorkflowVersion, "find_one", fake_find_one)

    captured: dict = {}

    class _FakeRun:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            from beanie import PydanticObjectId

            self.id = PydanticObjectId()
            self.status = kwargs.get("status")
            self.trigger_source = kwargs.get("trigger_source")
            self.workflow_definition_id = kwargs.get("workflow_definition_id")

        async def insert(self):
            return None

    monkeypatch.setattr(workflow_service, "WorkflowRun", _FakeRun)

    await WorkflowService(acl_service=AsyncMock()).trigger_workflow_run(workflow_id=str(fake_wf.id), version=2)

    assert captured["workflow_version"] == 2
    assert captured["definition_snapshot"] is historical.definition


@pytest.mark.asyncio
async def test_trigger_run_inserts_lease_fields_when_lease_supplied(monkeypatch: pytest.MonkeyPatch):
    """When the route passes a lease, the run is inserted already leased (id + lease fields)."""
    from datetime import UTC, datetime, timedelta

    from beanie import PydanticObjectId

    from registry_pkgs.database.leased_job import Lease

    fake_wf = _FakeWorkflow(version=1)

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)

    captured: dict = {}

    class _FakeRun:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.id = kwargs.get("id") or PydanticObjectId()

        async def insert(self):
            return None

    monkeypatch.setattr(workflow_service, "WorkflowRun", _FakeRun)

    run_id = PydanticObjectId()
    lease = Lease(doc_id=run_id, owner="registry-1", token="tok-1", expires_at=datetime.now(UTC) + timedelta(minutes=2))

    await WorkflowService(acl_service=AsyncMock()).trigger_workflow_run(workflow_id=str(fake_wf.id), lease=lease)

    assert captured["id"] == run_id
    assert captured["lease_token"] == "tok-1"
    assert captured["lease_owner"] == "registry-1"
    assert captured["lease_expires_at"] == lease.expires_at


@pytest.mark.asyncio
async def test_prepare_workflow_run_definition_resolves_historical_definition(monkeypatch: pytest.MonkeyPatch):
    workflow = _FakeWorkflow(version=3)
    snapshot = _historical_snapshot(workflow.id, executor_key="historical-oauth")
    find_one = AsyncMock(return_value=SimpleNamespace(version=2, definition=snapshot))
    monkeypatch.setattr(workflow_service.WorkflowVersion, "find_one", find_one)

    prepared = await WorkflowService(acl_service=AsyncMock()).prepare_workflow_run_definition(workflow, 2)

    find_one.assert_awaited_once_with({"workflow_id": workflow.id, "version": 2})
    assert prepared.workflow_id == workflow.id
    assert prepared.version == 2
    assert prepared.snapshot is snapshot
    assert prepared.definition.id == workflow.id
    assert prepared.definition.nodes[0].executor_key == "historical-oauth"


@pytest.mark.asyncio
async def test_prepare_workflow_run_definition_reuses_current_definition(monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = _FakeWorkflow(version=3)
    find_one = AsyncMock()
    monkeypatch.setattr(workflow_service.WorkflowVersion, "find_one", find_one)

    prepared = await WorkflowService(acl_service=AsyncMock()).prepare_workflow_run_definition(workflow, None)

    find_one.assert_not_awaited()
    assert prepared.workflow_id == workflow.id
    assert prepared.version == 3
    assert prepared.definition is workflow
    assert prepared.snapshot == workflow.model_dump(mode="json")


@pytest.mark.asyncio
async def test_prepare_workflow_run_definition_rejects_disabled_before_version_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _FakeWorkflow(version=3)
    workflow.enabled = False
    find_one = AsyncMock()
    monkeypatch.setattr(workflow_service.WorkflowVersion, "find_one", find_one)

    with pytest.raises(ValueError, match="disabled"):
        await WorkflowService(acl_service=AsyncMock()).prepare_workflow_run_definition(workflow, 2)

    find_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_prepare_workflow_run_definition_rejects_unknown_version(monkeypatch: pytest.MonkeyPatch) -> None:
    workflow = _FakeWorkflow(version=3)
    find_one = AsyncMock(return_value=None)
    monkeypatch.setattr(workflow_service.WorkflowVersion, "find_one", find_one)

    with pytest.raises(ValueError, match=f"Workflow {workflow.id} version 2 not found"):
        await WorkflowService(acl_service=AsyncMock()).prepare_workflow_run_definition(workflow, 2)


@pytest.mark.asyncio
async def test_trigger_workflow_run_reuses_prepared_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    workflow_id = PydanticObjectId()
    definition = SimpleNamespace()
    snapshot = _historical_snapshot(workflow_id)
    prepared = PreparedWorkflowRunDefinition(
        workflow_id=workflow_id,
        definition=definition,
        snapshot=snapshot,
        version=2,
    )
    get_workflow = AsyncMock(side_effect=AssertionError("prepared run must not reload workflow"))
    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", get_workflow)
    captured: dict = {}

    class _FakeRun:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.id = PydanticObjectId()

        async def insert(self):
            return None

    monkeypatch.setattr(workflow_service, "WorkflowRun", _FakeRun)

    await WorkflowService(acl_service=AsyncMock()).trigger_workflow_run(
        workflow_id=str(workflow_id),
        version=2,
        prepared_definition=prepared,
    )

    get_workflow.assert_not_awaited()
    assert captured["workflow_definition_id"] == workflow_id
    assert captured["workflow_version"] == 2
    assert captured["definition_snapshot"] is snapshot


@pytest.mark.asyncio
async def test_delete_workflow_cascades_agno_sessions(monkeypatch: pytest.MonkeyPatch):
    """delete_workflow must purge agno_workflow_sessions keyed by run id (GC + PII cleanup)."""
    workflow_oid = PydanticObjectId()
    run_ids = [PydanticObjectId(), PydanticObjectId()]
    deleted_session_query = {}
    workflow_deleted = []

    async def _wf_delete():
        workflow_deleted.append(True)

    workflow = SimpleNamespace(id=workflow_oid, name="wf", delete=_wf_delete)
    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", AsyncMock(return_value=workflow))

    runs = [SimpleNamespace(id=rid) for rid in run_ids]

    class _RunQuery:
        async def to_list(self):
            return runs

        async def delete(self):
            return None

    class _DeleteQuery:
        async def delete(self):
            return None

    # Replace the whole Beanie classes: ``delete_workflow`` evaluates
    # ``WorkflowRun.workflow_definition_id == ...`` at class level, which is a
    # field descriptor only available once Beanie is initialized.
    class _FakeWorkflowRun:
        workflow_definition_id = "workflow_definition_id"

        @staticmethod
        def find(*_a, **_k):
            return _RunQuery()

    class _FakeNodeRun:
        @staticmethod
        def find(*_a, **_k):
            return _DeleteQuery()

    class _FakeWorkflowVersion:
        @staticmethod
        def find(*_a, **_k):
            return _DeleteQuery()

    class _EmptyScheduleQuery(_DeleteQuery):
        async def to_list(self):
            return []

    class _FakeWorkflowSchedule:
        @staticmethod
        def find(*_a, **_k):
            return _EmptyScheduleQuery()

    monkeypatch.setattr(workflow_service, "WorkflowRun", _FakeWorkflowRun)
    monkeypatch.setattr(workflow_service, "NodeRun", _FakeNodeRun)
    monkeypatch.setattr(workflow_service, "WorkflowVersion", _FakeWorkflowVersion)
    monkeypatch.setattr(workflow_service, "WorkflowSchedule", _FakeWorkflowSchedule)

    deleted_queries_by_collection: dict[str, dict] = {}

    class _Collection:
        def __init__(self, name):
            self._name = name

        async def delete_many(self, query):
            deleted_queries_by_collection[self._name] = query
            deleted_session_query.update(query)
            return SimpleNamespace(deleted_count=len(run_ids))

    class _Db:
        def get_collection(self, name):
            assert name in ("agno_workflow_sessions", "agno_workflow_sessions_runs")
            return _Collection(name)

    monkeypatch.setattr(workflow_service.MongoDB, "get_database", staticmethod(lambda: _Db()))

    await WorkflowService(acl_service=AsyncMock()).delete_workflow(str(workflow_oid))

    assert workflow_deleted == [True]
    expected_query = {"session_id": {"$in": [str(rid) for rid in run_ids]}}
    # Both the session collection and agno 3's per-run collection are purged.
    assert deleted_queries_by_collection["agno_workflow_sessions"] == expected_query
    assert deleted_queries_by_collection["agno_workflow_sessions_runs"] == expected_query


@pytest.mark.asyncio
async def test_trigger_workflow_run_persists_triggering_identity(monkeypatch: pytest.MonkeyPatch):
    """The live trigger path must persist the triggering user's non-sensitive
    identity (user_id / username / scopes) so an HITL resume can re-mint a
    service JWT on their behalf."""
    fake_wf = _FakeWorkflow(version=3)

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)

    historical = SimpleNamespace(version=2, definition=_historical_snapshot(fake_wf.id))

    async def fake_find_one(*_a, **_k):
        return historical

    monkeypatch.setattr(workflow_service.WorkflowVersion, "find_one", fake_find_one)

    captured: dict = {}

    class _FakeRun:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.id = PydanticObjectId()

        async def insert(self):
            return None

    monkeypatch.setattr(workflow_service, "WorkflowRun", _FakeRun)

    await WorkflowService(acl_service=AsyncMock()).trigger_workflow_run(
        workflow_id=str(fake_wf.id),
        version=2,
        triggering_user_id="user-42",
        triggering_username="alice",
        triggering_scopes=["workflows-read", "workflows-control"],
    )

    assert captured["triggering_user_id"] == "user-42"
    assert captured["triggering_username"] == "alice"
    assert captured["triggering_scopes"] == ["workflows-read", "workflows-control"]


class _ChildRunQuery:
    """Chainable stand-in for ``WorkflowRun.find(...)`` in list_child_runs."""

    def __init__(self, runs: list, captured_filters: list):
        self._runs = runs
        self._captured = captured_filters

    async def count(self):
        return len(self._runs)

    def sort(self, *_a, **_k):
        return self

    def skip(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    async def to_list(self):
        return self._runs


@pytest.mark.asyncio
async def test_list_child_runs_filters_by_parent_run_id(monkeypatch: pytest.MonkeyPatch):
    """list_child_runs must scope the query to the parent's workflow AND parent_run_id."""
    workflow_oid = PydanticObjectId()
    parent_oid = PydanticObjectId()
    child = SimpleNamespace(id=PydanticObjectId(), workflow_definition_id=workflow_oid)

    workflow = SimpleNamespace(id=workflow_oid, name="wf")
    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", AsyncMock(return_value=workflow))

    captured_filters: list = []

    class _FakeWorkflowRun:
        id = "id"
        workflow_definition_id = "workflow_definition_id"

        @staticmethod
        async def find_one(*_a, **_k):
            return SimpleNamespace(id=parent_oid, workflow_definition_id=workflow_oid)

        @staticmethod
        def find(filters, *_a, **_k):
            captured_filters.append(filters)
            return _ChildRunQuery([child], captured_filters)

    class _FakeNodeRun:
        @staticmethod
        def find(*_a, **_k):
            return _ChildRunQuery([], captured_filters)

    monkeypatch.setattr(workflow_service, "WorkflowRun", _FakeWorkflowRun)
    monkeypatch.setattr(workflow_service, "NodeRun", _FakeNodeRun)

    runs_with_nodes, total = await WorkflowService(acl_service=AsyncMock()).list_child_runs(
        workflow_id=str(workflow_oid),
        parent_run_id=str(parent_oid),
    )

    assert total == 1
    assert runs_with_nodes[0][0] is child
    # Both the count and the page query must carry the parent_run_id filter.
    assert all(f["parent_run_id"] == parent_oid for f in captured_filters)
    assert all(f["workflow_definition_id"] == workflow_oid for f in captured_filters)


@pytest.mark.asyncio
async def test_list_child_runs_raises_when_parent_missing(monkeypatch: pytest.MonkeyPatch):
    """A non-existent parent run must raise ValueError (mapped to 404 by the route)."""
    workflow_oid = PydanticObjectId()
    parent_oid = PydanticObjectId()

    workflow = SimpleNamespace(id=workflow_oid, name="wf")
    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", AsyncMock(return_value=workflow))

    class _FakeWorkflowRun:
        id = "id"
        workflow_definition_id = "workflow_definition_id"

        @staticmethod
        async def find_one(*_a, **_k):
            return None

    monkeypatch.setattr(workflow_service, "WorkflowRun", _FakeWorkflowRun)

    with pytest.raises(ValueError, match="not found"):
        await WorkflowService(acl_service=AsyncMock()).list_child_runs(
            workflow_id=str(workflow_oid),
            parent_run_id=str(parent_oid),
        )


@pytest.mark.asyncio
async def test_get_workflow_run_doc_returns_run_without_node_runs(monkeypatch: pytest.MonkeyPatch):
    """get_workflow_run_doc must load the run and verify ownership without fetching NodeRuns."""
    workflow_oid = PydanticObjectId()
    run_oid = PydanticObjectId()

    workflow = SimpleNamespace(id=workflow_oid, name="wf")
    run = SimpleNamespace(id=run_oid, workflow_definition_id=workflow_oid)

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", AsyncMock(return_value=workflow))
    monkeypatch.setattr(workflow_service.WorkflowRun, "get", AsyncMock(return_value=run))

    result = await WorkflowService(acl_service=AsyncMock()).get_workflow_run_doc(
        workflow_id=str(workflow_oid),
        run_id=str(run_oid),
    )

    assert result is run


@pytest.mark.asyncio
async def test_get_workflow_run_doc_raises_when_run_not_found(monkeypatch: pytest.MonkeyPatch):
    """get_workflow_run_doc must raise ValueError when the run does not exist."""
    workflow_oid = PydanticObjectId()
    run_oid = PydanticObjectId()

    workflow = SimpleNamespace(id=workflow_oid, name="wf")

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", AsyncMock(return_value=workflow))
    monkeypatch.setattr(workflow_service.WorkflowRun, "get", AsyncMock(return_value=None))

    with pytest.raises(ValueError, match="Workflow run .* not found"):
        await WorkflowService(acl_service=AsyncMock()).get_workflow_run_doc(
            workflow_id=str(workflow_oid),
            run_id=str(run_oid),
        )


@pytest.mark.asyncio
async def test_get_workflow_run_doc_raises_when_run_belongs_to_other_workflow(
    monkeypatch: pytest.MonkeyPatch,
):
    """get_workflow_run_doc must raise ValueError when the run belongs to a different workflow."""
    workflow_oid = PydanticObjectId()
    other_workflow_oid = PydanticObjectId()
    run_oid = PydanticObjectId()

    workflow = SimpleNamespace(id=workflow_oid, name="wf")
    run = SimpleNamespace(id=run_oid, workflow_definition_id=other_workflow_oid)

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", AsyncMock(return_value=workflow))
    monkeypatch.setattr(workflow_service.WorkflowRun, "get", AsyncMock(return_value=run))

    with pytest.raises(ValueError, match="does not belong to workflow"):
        await WorkflowService(acl_service=AsyncMock()).get_workflow_run_doc(
            workflow_id=str(workflow_oid),
            run_id=str(run_oid),
        )


# ---------------------------------------------------------------------------
# ACL authorization for executor references
# ---------------------------------------------------------------------------


def _make_acl_service(*, grant_all: bool = True) -> AsyncMock:
    from registry.services.access_control_service import ACLService

    acl = AsyncMock(spec=ACLService)

    async def _perms(user_id, resource_type, resource_ids, session=None):
        if grant_all:
            return {rid: ResourcePermissions(VIEW=True) for rid in resource_ids}
        return {rid: ResourcePermissions() for rid in resource_ids}

    acl.get_user_permissions_for_resources.side_effect = _perms
    return acl


@pytest.mark.asyncio
async def test_create_workflow_403_when_user_lacks_view_on_mcp_server(monkeypatch: pytest.MonkeyPatch):
    acl = _make_acl_service(grant_all=False)
    service = WorkflowService(acl_service=acl)
    _patch_executor_ref_queries(monkeypatch, mcp_names={"github"})

    nodes = [
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="s", nodeType="step", executorKey="github", stepObjective="run")
        ),
    ]

    resolution = await service._validate_executor_refs(nodes)

    with pytest.raises(HTTPException) as exc_info:
        await service._authorize_executor_refs(PydanticObjectId(), resolution)

    assert exc_info.value.status_code == 403
    assert "github" in exc_info.value.detail


@pytest.mark.asyncio
async def test_create_workflow_403_when_user_lacks_view_on_a2a_agent(monkeypatch: pytest.MonkeyPatch):
    acl = _make_acl_service(grant_all=False)
    service = WorkflowService(acl_service=acl)
    _patch_executor_ref_queries(monkeypatch, mcp_names=set(), a2a_paths={"deep-intel"})

    nodes = [
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="s", nodeType="step", executorKey="deep-intel", stepObjective="run")
        ),
    ]

    resolution = await service._validate_executor_refs(nodes)
    with pytest.raises(HTTPException) as exc_info:
        await service._authorize_executor_refs(PydanticObjectId(), resolution)

    assert exc_info.value.status_code == 403
    assert "deep-intel" in exc_info.value.detail


@pytest.mark.asyncio
async def test_create_workflow_403_when_user_lacks_view_on_a2a_pool(monkeypatch: pytest.MonkeyPatch):
    acl = _make_acl_service(grant_all=False)
    service = WorkflowService(acl_service=acl)
    _patch_executor_ref_queries(monkeypatch, a2a_paths={"researcher"})

    nodes = [
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="s", nodeType="step", a2aPool=["researcher"], stepObjective="run")
        ),
    ]

    resolution = await service._validate_executor_refs(nodes)
    with pytest.raises(HTTPException) as exc_info:
        await service._authorize_executor_refs(PydanticObjectId(), resolution)

    assert exc_info.value.status_code == 403
    assert "researcher" in exc_info.value.detail


@pytest.mark.asyncio
async def test_create_workflow_succeeds_when_user_has_view(monkeypatch: pytest.MonkeyPatch):
    acl = _make_acl_service(grant_all=True)
    service = WorkflowService(acl_service=acl)
    _patch_executor_ref_queries(monkeypatch, mcp_names={"github"}, a2a_paths={"researcher"})

    nodes = [
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="m", nodeType="step", executorKey="github", stepObjective="run mcp")
        ),
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="p", nodeType="step", a2aPool=["researcher"], stepObjective="run pool")
        ),
    ]

    resolution = await service._validate_executor_refs(nodes)
    await service._authorize_executor_refs(PydanticObjectId(), resolution)
    # No exception — success


@pytest.mark.asyncio
async def test_authorize_checks_all_keys(monkeypatch: pytest.MonkeyPatch):
    acl = _make_acl_service(grant_all=True)
    service = WorkflowService(acl_service=acl)
    _patch_executor_ref_queries(monkeypatch, mcp_names={"github", "new-tool"})

    nodes = [
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="old", nodeType="step", executorKey="github", stepObjective="run old")
        ),
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="new", nodeType="step", executorKey="new-tool", stepObjective="run new")
        ),
    ]

    resolution = await service._validate_executor_refs(nodes)
    await service._authorize_executor_refs(PydanticObjectId(), resolution)

    call_args = acl.get_user_permissions_for_resources.call_args
    resource_ids = call_args.kwargs.get("resource_ids", call_args[1].get("resource_ids"))
    assert len(resource_ids) == 2


@pytest.mark.asyncio
async def test_authorize_403_when_any_key_lacks_view(monkeypatch: pytest.MonkeyPatch):
    acl = _make_acl_service(grant_all=False)
    service = WorkflowService(acl_service=acl)
    _patch_executor_ref_queries(monkeypatch, mcp_names={"github", "secret-tool"})

    nodes = [
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="old", nodeType="step", executorKey="github", stepObjective="run old")
        ),
        service._convert_api_node_to_model(
            WorkflowNodeInput(name="new", nodeType="step", executorKey="secret-tool", stepObjective="run new")
        ),
    ]

    resolution = await service._validate_executor_refs(nodes)

    with pytest.raises(HTTPException) as exc_info:
        await service._authorize_executor_refs(PydanticObjectId(), resolution)

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_authorize_skips_when_no_executors():
    acl = _make_acl_service(grant_all=True)
    service = WorkflowService(acl_service=acl)

    resolution = ExecutorRefResolution(mcp_server_ids={}, agent_ids={})
    await service._authorize_executor_refs(PydanticObjectId(), resolution)

    acl.get_user_permissions_for_resources.assert_not_called()


@pytest.mark.asyncio
async def test_authorize_403_reports_first_denied_key_alphabetically():
    acl = _make_acl_service(grant_all=False)
    service = WorkflowService(acl_service=acl)

    resolution = ExecutorRefResolution(
        mcp_server_ids={"beta-tool": PydanticObjectId(), "alpha-tool": PydanticObjectId()},
        agent_ids={},
    )

    with pytest.raises(HTTPException) as exc_info:
        await service._authorize_executor_refs(PydanticObjectId(), resolution)

    assert exc_info.value.status_code == 403
    assert "alpha-tool" in exc_info.value.detail


@pytest.mark.asyncio
async def test_authorize_batched_queries():
    acl = _make_acl_service(grant_all=True)
    service = WorkflowService(acl_service=acl)

    resolution = ExecutorRefResolution(
        mcp_server_ids={"mcp-a": PydanticObjectId(), "mcp-b": PydanticObjectId()},
        agent_ids={"agent-x": PydanticObjectId(), "agent-y": PydanticObjectId()},
    )

    await service._authorize_executor_refs(PydanticObjectId(), resolution)

    assert acl.get_user_permissions_for_resources.call_count == 2


@pytest.mark.asyncio
async def test_authorize_raises_503_on_acl_db_failure():
    acl = _make_acl_service(grant_all=True)
    acl.get_user_permissions_for_resources.side_effect = RuntimeError("DB down")
    service = WorkflowService(acl_service=acl)

    resolution = ExecutorRefResolution(
        mcp_server_ids={"tool": PydanticObjectId()},
        agent_ids={},
    )

    with pytest.raises(HTTPException) as exc_info:
        await service._authorize_executor_refs(PydanticObjectId(), resolution)

    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_authorize_skips_previous_keys():
    """Update path: executors already in the workflow should NOT be re-checked."""
    acl = _make_acl_service(grant_all=True)
    service = WorkflowService(acl_service=acl)

    resolution = ExecutorRefResolution(
        mcp_server_ids={"old-mcp": PydanticObjectId(), "new-mcp": PydanticObjectId()},
        agent_ids={"old-agent": PydanticObjectId()},
    )

    await service._authorize_executor_refs(PydanticObjectId(), resolution, previous_keys={"old-mcp", "old-agent"})

    assert acl.get_user_permissions_for_resources.call_count == 1
    call_args = acl.get_user_permissions_for_resources.call_args
    assert call_args.kwargs["resource_type"] == RegistryResourceType.MCP_SERVER.value
    resource_ids = call_args.kwargs.get("resource_ids", call_args[1].get("resource_ids"))
    assert len(resource_ids) == 1


@pytest.mark.asyncio
async def test_authorize_previous_keys_all_old_skips_acl():
    """When every executor in the resolution is already in previous_keys, no ACL call at all."""
    acl = _make_acl_service(grant_all=True)
    service = WorkflowService(acl_service=acl)

    resolution = ExecutorRefResolution(
        mcp_server_ids={"kept-mcp": PydanticObjectId()},
        agent_ids={"kept-agent": PydanticObjectId()},
    )

    await service._authorize_executor_refs(PydanticObjectId(), resolution, previous_keys={"kept-mcp", "kept-agent"})

    acl.get_user_permissions_for_resources.assert_not_called()


@pytest.mark.asyncio
async def test_authorize_403_only_on_new_key_not_old():
    """A denied OLD key should pass; a denied NEW key should 403."""
    acl = _make_acl_service(grant_all=False)
    service = WorkflowService(acl_service=acl)

    old_id = PydanticObjectId()
    new_id = PydanticObjectId()
    resolution = ExecutorRefResolution(
        mcp_server_ids={"old-tool": old_id, "new-tool": new_id},
        agent_ids={},
    )

    with pytest.raises(HTTPException) as exc_info:
        await service._authorize_executor_refs(PydanticObjectId(), resolution, previous_keys={"old-tool"})

    assert exc_info.value.status_code == 403
    assert "new-tool" in exc_info.value.detail


@pytest.mark.asyncio
async def test_create_workflow_403_prevents_db_write(monkeypatch: pytest.MonkeyPatch):
    """ACL denial during create_workflow must raise 403 and never call insert."""
    acl = _make_acl_service(grant_all=False)
    _patch_executor_ref_queries(monkeypatch, mcp_names={"github"})

    insert_mock = AsyncMock()

    class _TrackingWorkflowDefinition:
        def __init__(self, **_kwargs):
            pass

        async def insert(self, **kwargs):
            await insert_mock(**kwargs)

    monkeypatch.setattr(workflow_service, "WorkflowDefinition", _TrackingWorkflowDefinition)

    request = WorkflowCreateRequest(
        name="wf",
        canvas={"viewport": {"x": 0, "y": 0, "zoom": 1}},
        nodes=[WorkflowNodeInput(name="s", nodeType="step", executorKey="github", stepObjective="fetch")],
    )

    with pytest.raises(HTTPException) as exc_info:
        await WorkflowService(acl_service=acl).create_workflow(request, user_id=PydanticObjectId())

    assert exc_info.value.status_code == 403
    insert_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_workflow_403_on_new_executor_prevents_db_write(monkeypatch: pytest.MonkeyPatch):
    """Adding a new executor the user lacks VIEW on must 403 without writing.

    The fake workflow already references 'old-tool' in its nodes.  The update
    adds 'new-tool' which the ACL denies.  Because of the delta-only check
    ([C1]), 'old-tool' is NOT re-checked — only 'new-tool' triggers the 403.

    Asserts both find_one_and_update and WorkflowVersion.insert are never called.
    """

    old_node = WorkflowNode(name="old", executor_key="old-tool", step_objective="run")
    fake_wf = _FakeWorkflow(version=3)
    fake_wf.nodes = [old_node]

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)

    _patch_executor_ref_queries(monkeypatch, mcp_names={"old-tool", "new-tool"})

    acl = _make_acl_service(grant_all=False)

    collection, inserted = _patch_update_transaction(monkeypatch, found_doc={"_id": fake_wf.id, "version": 4})

    update = WorkflowUpdateRequest(
        nodes=[
            WorkflowNodeInput(name="old", nodeType="step", executorKey="old-tool", stepObjective="run"),
            WorkflowNodeInput(name="new", nodeType="step", executorKey="new-tool", stepObjective="run"),
        ],
    )

    with pytest.raises(HTTPException) as exc_info:
        await WorkflowService(acl_service=acl).update_workflow(
            workflow_id=str(fake_wf.id), data=update, user_id=PydanticObjectId()
        )

    assert exc_info.value.status_code == 403
    assert "new-tool" in exc_info.value.detail
    collection.find_one_and_update.assert_not_awaited()
    assert inserted == []


@pytest.mark.asyncio
async def test_toggle_workflow_status_cascade_disables_schedules(monkeypatch: pytest.MonkeyPatch):
    """Disabling a workflow must use guarded_set on version and cascade-disable all its enabled schedules."""
    fake_wf = _FakeWorkflow()
    fake_wf.enabled = True
    fake_wf.version = 5

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)

    guarded_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(workflow_service, "guarded_set", guarded_mock)

    cascade_called = {}

    async def fake_cascade(workflow_id, session=None):
        cascade_called["workflow_id"] = workflow_id
        cascade_called["has_session"] = session is not None

    monkeypatch.setattr(WorkflowService, "_cascade_disable_schedules", staticmethod(fake_cascade))
    monkeypatch.setattr(workflow_service.MongoDB, "get_client", _FakeTxnClient)

    result = await WorkflowService(acl_service=AsyncMock()).toggle_workflow_status(
        workflow_id=str(fake_wf.id), enabled=False
    )

    assert result.enabled is False
    guarded_mock.assert_awaited_once()
    args, kwargs = guarded_mock.await_args
    assert args == (fake_wf,)
    assert kwargs["fields"] == {"enabled", "updated_at"}
    assert kwargs["expected"] == {"version": 5}
    assert kwargs["session"] is not None
    assert cascade_called["workflow_id"] == fake_wf.id
    assert cascade_called["has_session"] is True


@pytest.mark.asyncio
async def test_toggle_workflow_status_disable_conflict_skips_cascade(monkeypatch: pytest.MonkeyPatch):
    """When guarded_set returns False on disable, raise ConcurrentModificationException and do not cascade."""
    from registry_pkgs.core.exceptions import ConcurrentModificationException

    fake_wf = _FakeWorkflow()
    fake_wf.enabled = True
    fake_wf.version = 5

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)
    guarded_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(workflow_service, "guarded_set", guarded_mock)

    cascade_mock = AsyncMock()
    monkeypatch.setattr(WorkflowService, "_cascade_disable_schedules", staticmethod(cascade_mock))
    monkeypatch.setattr(workflow_service.MongoDB, "get_client", _FakeTxnClient)

    with pytest.raises(ConcurrentModificationException):
        await WorkflowService(acl_service=AsyncMock()).toggle_workflow_status(
            workflow_id=str(fake_wf.id), enabled=False
        )

    guarded_mock.assert_awaited_once()
    cascade_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "expect_logged"),
    [
        pytest.param(
            OperationFailure("WriteConflict", code=112, details={"errorLabels": ["TransientTransactionError"]}),
            False,
            id="transient-not-logged",
        ),
        pytest.param(OperationFailure("boom", code=2), True, id="non-transient-logged"),
    ],
)
@pytest.mark.asyncio
async def test_toggle_workflow_status_logs_only_non_transient_mongo_errors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: OperationFailure, expect_logged: bool
):
    """A transient write conflict in the disable transaction is re-raised without an error log (the route maps it
    to 409); any other Mongo error is still logged."""
    fake_wf = _FakeWorkflow()
    fake_wf.enabled = True
    fake_wf.version = 5

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)
    monkeypatch.setattr(workflow_service, "guarded_set", AsyncMock(side_effect=error))
    monkeypatch.setattr(workflow_service.MongoDB, "get_client", _FakeTxnClient)

    with caplog.at_level(logging.ERROR, logger=workflow_service.__name__), pytest.raises(OperationFailure) as exc_info:
        await WorkflowService(acl_service=AsyncMock()).toggle_workflow_status(
            workflow_id=str(fake_wf.id), enabled=False
        )

    assert exc_info.value is error
    logged = any("Error toggling workflow" in r.getMessage() for r in caplog.records)
    assert logged is expect_logged


@pytest.mark.asyncio
async def test_toggle_workflow_status_enable_does_not_cascade(monkeypatch: pytest.MonkeyPatch):
    """Enabling a workflow must use guarded_set without a session and NOT call _cascade_disable_schedules."""
    fake_wf = _FakeWorkflow()
    fake_wf.enabled = False
    fake_wf.version = 3

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)

    guarded_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(workflow_service, "guarded_set", guarded_mock)

    cascade_called = []

    async def fake_cascade(workflow_id, session=None):
        cascade_called.append(True)

    monkeypatch.setattr(WorkflowService, "_cascade_disable_schedules", staticmethod(fake_cascade))

    result = await WorkflowService(acl_service=AsyncMock()).toggle_workflow_status(
        workflow_id=str(fake_wf.id), enabled=True
    )

    assert result.enabled is True
    guarded_mock.assert_awaited_once_with(
        fake_wf,
        fields={"enabled", "updated_at"},
        expected={"version": 3},
        session=None,
    )
    assert cascade_called == []


@pytest.mark.asyncio
async def test_toggle_workflow_status_enable_conflict_raises(monkeypatch: pytest.MonkeyPatch):
    """When guarded_set returns False on enable, raise ConcurrentModificationException."""
    from registry_pkgs.core.exceptions import ConcurrentModificationException

    fake_wf = _FakeWorkflow()
    fake_wf.enabled = False
    fake_wf.version = 3

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)
    monkeypatch.setattr(workflow_service, "guarded_set", AsyncMock(return_value=False))

    with pytest.raises(ConcurrentModificationException):
        await WorkflowService(acl_service=AsyncMock()).toggle_workflow_status(workflow_id=str(fake_wf.id), enabled=True)


@pytest.mark.asyncio
async def test_cascade_disable_schedules_uses_guarded_bulk_update(monkeypatch: pytest.MonkeyPatch):
    """The cascade bulk-update runs through the raw collection (concrete UpdateResult) and
    targets only the workflow's enabled schedules, disabling them and clearing lease fields."""
    workflow_id = PydanticObjectId()
    collection = AsyncMock()
    collection.update_many.return_value = SimpleNamespace(modified_count=2)
    monkeypatch.setattr(
        workflow_service.WorkflowSchedule, "get_pymongo_collection", classmethod(lambda cls: collection)
    )
    session = object()

    await WorkflowService._cascade_disable_schedules(workflow_id, session=session)

    flt, update = collection.update_many.await_args.args
    assert flt == {"workflow_definition_id": workflow_id, "enabled": True}
    assert update["$set"]["enabled"] is False
    assert update["$set"]["disabled_reason"] is None
    assert update["$set"]["lease_token"] is None
    assert collection.update_many.await_args.kwargs["session"] is session


@pytest.mark.asyncio
async def test_toggle_workflow_status_idempotent_skip(monkeypatch: pytest.MonkeyPatch):
    """Toggling to the current state must return immediately without DB write."""
    fake_wf = _FakeWorkflow()
    fake_wf.enabled = True

    async def fake_get(self, workflow_id, session=None):
        return fake_wf

    monkeypatch.setattr(WorkflowService, "get_workflow_by_id", fake_get)
    guarded_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(workflow_service, "guarded_set", guarded_mock)

    result = await WorkflowService(acl_service=AsyncMock()).toggle_workflow_status(
        workflow_id=str(fake_wf.id), enabled=True
    )

    assert result is fake_wf
    guarded_mock.assert_not_awaited()
