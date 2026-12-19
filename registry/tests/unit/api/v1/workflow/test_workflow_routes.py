from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException

from registry.api.v1.workflow import workflow_routes
from registry.schemas.acl_schema import ResourcePermissions
from registry.schemas.workflow_api_schemas import WorkflowCreateRequest, WorkflowUpdateRequest
from registry.services.background_task_tracker import TrackerShutdownError
from registry.services.workflow_service import PreparedWorkflowRunDefinition, WorkflowRunStats


def _fake_launcher() -> MagicMock:
    """A stand-in WorkflowRunLauncher for the trigger route: mints a lease, records launch_run."""
    launcher = MagicMock()
    launcher.new_lease = MagicMock(return_value=MagicMock())
    launcher.launch_run = AsyncMock()
    return launcher


def _canvas() -> dict[str, dict[str, float]]:
    return {"viewport": {"x": 0, "y": 0, "zoom": 1}}


def test_workflow_create_request_deserializes_motivating_example_from_json():
    """Simulates FastAPI's JSON body parsing for the AS-1606 motivating example
    (A → B[CONDITION] true: C→E→G, false: D→F→H). Confirms camelCase field names
    (trueSteps/falseSteps) survive the HTTP-body deserialization layer intact."""
    json_body = {
        "name": "Tree-Shaped Workflow",
        "canvas": _canvas(),
        "nodes": [
            {"name": "A", "nodeType": "step", "executorKey": "tool-a"},
            {
                "name": "B",
                "nodeType": "condition",
                "conditionCel": "input.routeToTrue == true",
                "trueSteps": [
                    {"name": "C", "nodeType": "step", "executorKey": "tool-c"},
                    {"name": "E", "nodeType": "step", "executorKey": "tool-e"},
                    {"name": "G", "nodeType": "step", "executorKey": "tool-g"},
                ],
                "falseSteps": [
                    {"name": "D", "nodeType": "step", "executorKey": "tool-d"},
                    {"name": "F", "nodeType": "step", "executorKey": "tool-f"},
                    {"name": "H", "nodeType": "step", "executorKey": "tool-h"},
                ],
            },
        ],
    }

    request = WorkflowCreateRequest.model_validate(json_body)

    assert len(request.nodes) == 2
    assert request.nodes[0].name == "A"
    cond = request.nodes[1]
    assert cond.nodeType == "condition"
    assert cond.conditionCel == "input.routeToTrue == true"
    assert [n.name for n in cond.trueSteps] == ["C", "E", "G"]
    assert [n.name for n in cond.falseSteps] == ["D", "F", "H"]


def test_workflow_create_request_deserializes_router_with_named_choices_from_json():
    json_body = {
        "name": "Router Workflow",
        "canvas": _canvas(),
        "nodes": [
            {
                "name": "research-router",
                "nodeType": "router",
                "conditionCel": "input.strategy",
                "choices": [
                    {
                        "name": "tech",
                        "steps": [
                            {"name": "hn", "nodeType": "step", "executorKey": "hn-tool"},
                            {"name": "deep", "nodeType": "step", "executorKey": "deep-tool"},
                        ],
                    },
                    {
                        "name": "general",
                        "steps": [
                            {"name": "web", "nodeType": "step", "executorKey": "web-tool"},
                        ],
                    },
                ],
            }
        ],
    }

    request = WorkflowCreateRequest.model_validate(json_body)

    router = request.nodes[0]
    assert router.nodeType == "router"
    assert [c.name for c in router.choices] == ["tech", "general"]
    assert [s.name for s in router.choices[0].steps] == ["hn", "deep"]
    assert [s.name for s in router.choices[1].steps] == ["web"]


@pytest.mark.asyncio
async def test_create_workflow_route_forwards_condition_request_to_service():
    """End-to-end route → service contract: the create_workflow handler must hand
    the parsed WorkflowCreateRequest (with new trueSteps/falseSteps fields intact)
    to workflow_service.create_workflow, then return the converted detail response."""
    request = WorkflowCreateRequest.model_validate(
        {
            "name": "Demo",
            "canvas": _canvas(),
            "nodes": [
                {
                    "name": "B",
                    "nodeType": "condition",
                    "conditionCel": "input.x",
                    "trueSteps": [{"name": "C", "nodeType": "step", "executorKey": "tool-c"}],
                    "falseSteps": [{"name": "D", "nodeType": "step", "executorKey": "tool-d"}],
                }
            ],
        }
    )

    # Fake WorkflowDefinition stand-in for convert_to_detail
    from datetime import UTC, datetime

    from registry_pkgs.models.workflow import WorkflowCanvas, WorkflowDefinition, WorkflowNode

    fake_workflow = WorkflowDefinition.model_construct(
        id="wf-demo-id",
        name="Demo",
        description=None,
        canvas=WorkflowCanvas.model_validate(_canvas()),
        nodes=[
            WorkflowNode(
                name="B",
                node_type="condition",
                condition_cel="input.x",
                true_steps=[WorkflowNode(name="C", node_type="step", executor_key="tool-c", step_objective="run C")],
                false_steps=[WorkflowNode(name="D", node_type="step", executor_key="tool-d", step_objective="run D")],
            )
        ],
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    mock_service = MagicMock()
    mock_service.create_workflow = AsyncMock(return_value=fake_workflow)

    mock_acl = MagicMock()
    mock_acl.grant_permission = AsyncMock()

    user_context = {
        "user_id": str(PydanticObjectId()),
        "username": "tester",
        "groups": [],
        "scopes": ["workflow:create"],
    }

    mock_session = AsyncMock()
    mock_client = MagicMock()
    mock_client.start_session.return_value.__aenter__.return_value = mock_session
    mock_session.start_transaction.return_value.__aenter__.return_value = None

    with patch("registry.api.v1.workflow.workflow_routes.MongoDB.get_client", return_value=mock_client):
        response = await workflow_routes.create_workflow(
            data=request,
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    mock_service.create_workflow.assert_awaited_once()
    mock_acl.grant_permission.assert_awaited_once()
    grant_kwargs = mock_acl.grant_permission.await_args.kwargs
    assert grant_kwargs["resource_type"].value == "workflow"
    assert grant_kwargs["perm_bits"] == 15  # OWNER
    forwarded = mock_service.create_workflow.await_args.kwargs["data"]
    cond = forwarded.nodes[0]
    assert cond.nodeType == "condition"
    assert [n.name for n in cond.trueSteps] == ["C"]
    assert [n.name for n in cond.falseSteps] == ["D"]

    # Response is the converted detail; verify the new fields round-trip
    assert response.name == "Demo"
    detail_cond = response.nodes[0]
    assert detail_cond.nodeType == "condition"
    assert [n.name for n in detail_cond.trueSteps] == ["C"]
    assert [n.name for n in detail_cond.falseSteps] == ["D"]


@pytest.mark.asyncio
@pytest.mark.parametrize("user_context", [{}, {"username": "x"}, {"user_id": ""}, {"user_id": None}])
async def test_create_workflow_returns_403_when_user_id_missing(user_context):
    """create_workflow must return 403 (not 401) when user_context lacks a truthy user_id.

    403 avoids tripping the frontend's blanket 401-triggers-token-refresh interceptor
    for a condition that isn't actually about token expiry.
    """
    request = WorkflowCreateRequest.model_validate(
        {
            "name": "Demo",
            "canvas": _canvas(),
            "nodes": [{"name": "A", "nodeType": "step", "executorKey": "tool-a"}],
        }
    )

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.create_workflow(
            data=request,
            user_context=user_context,
            workflow_service=MagicMock(),
            acl_service=MagicMock(),
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("user_context", [{}, {"username": "x"}, {"user_id": ""}, {"user_id": None}])
async def test_update_workflow_returns_403_when_user_id_missing(user_context):
    """update_workflow must return 403 (not 401) when user_context lacks a truthy user_id."""
    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.update_workflow(
            workflow_id=str(PydanticObjectId()),
            data=WorkflowUpdateRequest(name="Updated"),
            user_context=user_context,
            workflow_service=MagicMock(),
            acl_service=MagicMock(),
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_update_workflow_passes_session_to_service(monkeypatch: pytest.MonkeyPatch):
    """update_workflow must open an explicit transaction and pass session=mongo_session
    to workflow_service.update_workflow."""
    workflow_id = str(PydanticObjectId())
    mock_updated_workflow = MagicMock()

    workflow_service = MagicMock()
    workflow_service.update_workflow = AsyncMock(return_value=mock_updated_workflow)
    acl_service = MagicMock()

    user_context = {"user_id": str(PydanticObjectId()), "username": "tester"}

    monkeypatch.setattr(
        workflow_routes,
        "_authorize_workflow",
        AsyncMock(return_value=(MagicMock(), MagicMock())),
    )

    mock_session = AsyncMock()
    mock_client = MagicMock()
    mock_client.start_session.return_value.__aenter__.return_value = mock_session
    mock_session.start_transaction.return_value.__aenter__.return_value = None

    data = WorkflowUpdateRequest(name="Updated")

    with (
        patch("registry.api.v1.workflow.workflow_routes.MongoDB.get_client", return_value=mock_client),
        patch("registry.api.v1.workflow.workflow_routes.convert_to_detail", return_value=MagicMock()),
    ):
        await workflow_routes.update_workflow(
            workflow_id=workflow_id,
            data=data,
            user_context=user_context,
            workflow_service=workflow_service,
            acl_service=acl_service,
        )

    workflow_service.update_workflow.assert_awaited_once_with(
        workflow_id=workflow_id,
        data=data,
        user_id=PydanticObjectId(user_context["user_id"]),
        session=mock_session,
    )


def _fake_workflow(name: str = "wf", version: int = 1):
    from registry_pkgs.models.workflow import WorkflowDefinition, WorkflowNode

    return WorkflowDefinition.model_construct(
        id=PydanticObjectId(),
        name=name,
        description=None,
        nodes=[WorkflowNode(name="s", node_type="step", executor_key="tool", step_objective="run s")],
        enabled=True,
        version=version,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_list_workflows_filters_by_accessible_ids():
    """List_workflows must restrict results to the caller's ACL-accessible IDs."""
    wf = _fake_workflow()
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    mock_service = MagicMock()
    mock_service.list_workflows = AsyncMock(return_value=([wf], 1))
    mock_service.get_run_stats = AsyncMock(return_value={wf.id: WorkflowRunStats(run_count=0, last_run_at=None)})

    mock_acl = MagicMock()
    mock_acl.get_accessible_resource_ids = AsyncMock(return_value=[str(wf.id)])
    mock_acl.get_user_permissions_for_resources = AsyncMock(return_value={wf.id: ResourcePermissions(VIEW=True)})

    response = await workflow_routes.list_workflows(
        user_context=user_context,
        workflow_service=mock_service,
        acl_service=mock_acl,
    )

    mock_acl.get_accessible_resource_ids.assert_awaited_once()
    # Permissions resolved via a single batch query (no N+1).
    mock_acl.get_user_permissions_for_resources.assert_awaited_once()
    batch_kwargs = mock_acl.get_user_permissions_for_resources.await_args.kwargs
    assert batch_kwargs["resource_ids"] == [wf.id]
    forwarded = mock_service.list_workflows.await_args.kwargs
    assert forwarded["accessible_workflow_ids"] == [str(wf.id)]
    mock_service.get_run_stats.assert_awaited_once_with(workflow_ids=[wf.id])
    assert len(response.workflows) == 1
    assert response.workflows[0].aclPermission.VIEW is True
    assert response.workflows[0].runCount == 0
    assert response.workflows[0].lastRunAt is None


@pytest.mark.asyncio
async def test_list_workflows_threads_nonzero_run_stats_to_response():
    wf = _fake_workflow()
    last_run_at = datetime(2026, 8, 18, 19, 32, 56, tzinfo=UTC)
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    mock_service = MagicMock()
    mock_service.list_workflows = AsyncMock(return_value=([wf], 1))
    mock_service.get_run_stats = AsyncMock(
        return_value={wf.id: WorkflowRunStats(run_count=19, last_run_at=last_run_at)}
    )

    mock_acl = MagicMock()
    mock_acl.get_accessible_resource_ids = AsyncMock(return_value=[str(wf.id)])
    mock_acl.get_user_permissions_for_resources = AsyncMock(return_value={wf.id: ResourcePermissions(VIEW=True)})

    response = await workflow_routes.list_workflows(
        user_context=user_context,
        workflow_service=mock_service,
        acl_service=mock_acl,
    )

    mock_service.get_run_stats.assert_awaited_once_with(workflow_ids=[wf.id])
    assert response.workflows[0].runCount == 19
    assert response.workflows[0].lastRunAt == last_run_at


@pytest.mark.asyncio
async def test_list_workflows_maps_acl_runtime_error_to_503():
    """An ACL/DB outage (RuntimeError from get_accessible_resource_ids) must surface as 503, not 500."""
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    mock_acl = MagicMock()
    mock_acl.get_accessible_resource_ids = AsyncMock(side_effect=RuntimeError("Failed to fetch accessible resources"))

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.list_workflows(
            user_context=user_context,
            workflow_service=MagicMock(),
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_list_workflows_maps_batch_permission_runtime_error_to_503():
    """A batch workflow permission lookup outage must surface as 503, not empty permissions."""
    wf = _fake_workflow()
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    mock_service = MagicMock()
    mock_service.list_workflows = AsyncMock(return_value=([wf], 1))

    mock_acl = MagicMock()
    mock_acl.get_accessible_resource_ids = AsyncMock(return_value=[str(wf.id)])
    mock_acl.get_user_permissions_for_resources = AsyncMock(side_effect=RuntimeError("acl unavailable"))

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.list_workflows(
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_get_workflow_propagates_403_without_view():
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=_fake_workflow())

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(side_effect=HTTPException(status_code=403, detail="no view"))

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.get_workflow(
            workflow_id=str(PydanticObjectId()),
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_list_workflow_versions_returns_history():
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=_fake_workflow())
    mock_service.list_versions = AsyncMock(
        return_value=[
            {"version": 1, "created_at": datetime.now(UTC), "checksum": "aaa"},
            {"version": 2, "created_at": datetime.now(UTC), "checksum": "bbb"},
        ]
    )

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=ResourcePermissions(VIEW=True))

    response = await workflow_routes.list_workflow_versions(
        workflow_id=str(PydanticObjectId()),
        user_context=user_context,
        workflow_service=mock_service,
        acl_service=mock_acl,
    )

    assert [v.version for v in response.versions] == [1, 2]
    assert response.versions[1].checksum == "bbb"


@pytest.mark.asyncio
async def test_get_workflow_version_returns_live_archived_and_404(monkeypatch):
    from registry_pkgs.workflows.versions import PreparedWorkflowRunDefinition, WorkflowVersionNotFoundError

    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}
    live_wf = _fake_workflow(version=3)
    archived_wf = _fake_workflow(name="Archived v1", version=1)
    archived_wf.id = live_wf.id

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=live_wf)
    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=ResourcePermissions(VIEW=True))

    async def _fake_resolve(workflow, version):
        if version == 3:
            return PreparedWorkflowRunDefinition(workflow.id, live_wf, {}, 3)
        if version == 1:
            return PreparedWorkflowRunDefinition(workflow.id, archived_wf, {}, 1)
        raise WorkflowVersionNotFoundError(f"Workflow {workflow.id} version {version} not found")

    monkeypatch.setattr(workflow_routes, "resolve_workflow_version", _fake_resolve)

    live_resp = await workflow_routes.get_workflow_version(
        workflow_id=str(live_wf.id),
        version=3,
        user_context=user_context,
        workflow_service=mock_service,
        acl_service=mock_acl,
    )
    assert live_resp.version == 3
    assert live_resp.aclPermission == ResourcePermissions(VIEW=True)

    archived_resp = await workflow_routes.get_workflow_version(
        workflow_id=str(live_wf.id),
        version=1,
        user_context=user_context,
        workflow_service=mock_service,
        acl_service=mock_acl,
    )
    assert archived_resp.version == 1
    assert archived_resp.name == "Archived v1"

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.get_workflow_version(
            workflow_id=str(live_wf.id),
            version=99,
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )
    assert exc_info.value.status_code == 404

    mock_acl.check_user_permission = AsyncMock(side_effect=HTTPException(status_code=403, detail="denied"))
    with pytest.raises(HTTPException) as denied_exc:
        await workflow_routes.get_workflow_version(
            workflow_id=str(live_wf.id),
            version=1,
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )
    assert denied_exc.value.status_code == 403


@pytest.mark.asyncio
async def test_trigger_run_preflights_and_runs_requested_historical_version(monkeypatch):
    from types import SimpleNamespace

    from registry.schemas.workflow_api_schemas import WorkflowRunTriggerRequest
    from registry_pkgs.models.enums import WorkflowRunStatus

    user_context = {
        "user_id": str(PydanticObjectId()),
        "client_id": "client-1",
        "username": "u",
        "groups": [],
        "scopes": [],
        "auth_method": "jwt",
        "provider": "jwt",
        "auth_source": "jwt_auth",
    }

    run = SimpleNamespace(
        id=PydanticObjectId(),
        workflow_definition_id=PydanticObjectId(),
        status=WorkflowRunStatus.PENDING,
        trigger_source="api",
        started_at=datetime.now(UTC),
        initial_input={"user_text": "hi"},
        definition_snapshot=None,
    )

    current_workflow = _fake_workflow(version=3)
    current_workflow.nodes[0].executor_key = "latest-oauth"
    historical_workflow = _fake_workflow(version=2)
    historical_workflow.id = current_workflow.id
    historical_workflow.nodes[0].executor_key = "historical-no-oauth"
    historical_snapshot = historical_workflow.model_dump(mode="json")
    prepared_definition = PreparedWorkflowRunDefinition(
        workflow_id=current_workflow.id,
        definition=historical_workflow,
        snapshot=historical_snapshot,
        version=2,
    )

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=current_workflow)
    mock_service.prepare_workflow_run_definition = AsyncMock(return_value=prepared_definition)
    mock_service.trigger_workflow_run = AsyncMock(return_value=run)

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=ResourcePermissions(VIEW=True))

    launcher = _fake_launcher()
    oauth_service = MagicMock()
    collect_pending = AsyncMock(return_value=[])
    monkeypatch.setattr(workflow_routes, "enforce_run_principal_access", AsyncMock())
    monkeypatch.setattr(workflow_routes, "collect_pending_oauth_authorizations", collect_pending)

    response = await workflow_routes.trigger_workflow_run(
        workflow_id=str(current_workflow.id),
        data=WorkflowRunTriggerRequest(version=2),
        user_context=user_context,
        workflow_service=mock_service,
        launcher=launcher,
        acl_service=mock_acl,
        oauth_service=oauth_service,
    )

    assert mock_service.trigger_workflow_run.await_args.kwargs["version"] == 2
    assert mock_service.trigger_workflow_run.await_args.kwargs["prepared_definition"] is prepared_definition
    # The run is inserted already leased, then launched through the launcher (not BackgroundTasks).
    assert mock_service.trigger_workflow_run.await_args.kwargs["lease"] is launcher.new_lease.return_value
    mock_service.prepare_workflow_run_definition.assert_awaited_once_with(current_workflow, 2)
    collect_pending.assert_awaited_once_with(
        historical_workflow,
        user_id=user_context["user_id"],
        oauth_service=oauth_service,
    )
    launcher.launch_run.assert_awaited_once()
    assert launcher.launch_run.await_args.kwargs["auth_context"] is user_context
    assert response.requiresReauth is False
    assert response.pendingAuthorizations == []
    assert response.runId == str(run.id)


@pytest.mark.asyncio
async def test_trigger_run_returns_pending_authorizations_without_creating_run(monkeypatch):
    from registry.schemas.workflow_api_schemas import PendingAuthorization, WorkflowRunTriggerRequest

    workflow = _fake_workflow(version=3)
    workflow.nodes[0].executor_key = "latest-no-oauth"
    historical_workflow = _fake_workflow(version=2)
    historical_workflow.id = workflow.id
    historical_workflow.nodes[0].executor_key = "historical-oauth"
    user_context = {
        "user_id": str(PydanticObjectId()),
        "username": "u",
        "groups": [],
        "scopes": [],
    }
    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=workflow)
    prepared_definition = PreparedWorkflowRunDefinition(
        workflow_id=workflow.id,
        definition=historical_workflow,
        snapshot=historical_workflow.model_dump(mode="json"),
        version=2,
    )
    mock_service.prepare_workflow_run_definition = AsyncMock(return_value=prepared_definition)
    mock_service.trigger_workflow_run = AsyncMock()
    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=ResourcePermissions(VIEW=True))
    pending = [
        PendingAuthorization(
            serverId=str(PydanticObjectId()),
            serverName="oauth-server",
            authUrl="https://issuer.example/authorize",
            flowId=f"{user_context['user_id']}:{PydanticObjectId()}",
        )
    ]
    collect_pending = AsyncMock(return_value=pending)
    monkeypatch.setattr(workflow_routes, "enforce_run_principal_access", AsyncMock())
    monkeypatch.setattr(workflow_routes, "collect_pending_oauth_authorizations", collect_pending)
    launcher = _fake_launcher()
    oauth_service = MagicMock()

    response = await workflow_routes.trigger_workflow_run(
        workflow_id=str(workflow.id),
        data=WorkflowRunTriggerRequest(version=2),
        user_context=user_context,
        workflow_service=mock_service,
        launcher=launcher,
        acl_service=mock_acl,
        oauth_service=oauth_service,
    )

    collect_pending.assert_awaited_once_with(
        historical_workflow,
        user_id=user_context["user_id"],
        oauth_service=oauth_service,
    )
    mock_service.prepare_workflow_run_definition.assert_awaited_once_with(workflow, 2)
    mock_service.trigger_workflow_run.assert_not_awaited()
    launcher.launch_run.assert_not_awaited()
    assert response.requiresReauth is True
    assert response.pendingAuthorizations == pending
    assert response.runId is None
    assert response.workflowDefinitionId is None
    assert response.status is None
    assert response.startedAt is None


def test_trigger_run_route_returns_200() -> None:
    route = next(route for route in workflow_routes.router.routes if route.path == "/workflows/{workflow_id}/runs")

    assert route.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prepare_error", "expected_status"),
    [
        ("Workflow 'wf' is disabled. Please enable the workflow before triggering a run.", 400),
        ("Workflow workflow-id version 2 not found", 404),
    ],
)
async def test_trigger_run_validates_definition_before_oauth_preflight(
    monkeypatch: pytest.MonkeyPatch,
    prepare_error: str,
    expected_status: int,
) -> None:
    from registry.schemas.workflow_api_schemas import WorkflowRunTriggerRequest

    workflow = _fake_workflow(version=3)
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}
    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=workflow)
    mock_service.prepare_workflow_run_definition = AsyncMock(side_effect=ValueError(prepare_error))
    mock_service.trigger_workflow_run = AsyncMock()
    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=ResourcePermissions(VIEW=True))
    collect_pending = AsyncMock()
    monkeypatch.setattr(workflow_routes, "collect_pending_oauth_authorizations", collect_pending)
    oauth_service = MagicMock()

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.trigger_workflow_run(
            workflow_id=str(workflow.id),
            data=WorkflowRunTriggerRequest(version=2),
            user_context=user_context,
            workflow_service=mock_service,
            launcher=_fake_launcher(),
            acl_service=mock_acl,
            oauth_service=oauth_service,
        )

    assert exc_info.value.status_code == expected_status
    collect_pending.assert_not_awaited()
    oauth_service.get_valid_access_token.assert_not_called()
    mock_service.trigger_workflow_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_trigger_run_forbidden_without_view():
    """POST /runs requires VIEWER on the workflow; missing VIEW → 403 before triggering."""
    from registry.schemas.workflow_api_schemas import WorkflowRunTriggerRequest

    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=_fake_workflow())
    mock_service.trigger_workflow_run = AsyncMock()

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(side_effect=HTTPException(status_code=403, detail="no view"))

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.trigger_workflow_run(
            workflow_id=str(PydanticObjectId()),
            data=WorkflowRunTriggerRequest(),
            user_context=user_context,
            workflow_service=mock_service,
            launcher=_fake_launcher(),
            acl_service=mock_acl,
            oauth_service=MagicMock(),
        )

    assert exc_info.value.status_code == 403
    mock_service.trigger_workflow_run.assert_not_awaited()


def test_list_runs_status_filter_covers_all_run_statuses():
    """The list_workflow_runs status filter must accept every WorkflowRunStatus
    value (including awaiting_approval) so runs in any state can be filtered."""
    import inspect
    import typing

    from registry_pkgs.models.enums import WorkflowRunStatus

    annotation = inspect.signature(workflow_routes.list_workflow_runs).parameters["status"].annotation
    # Annotated[Literal[...] | None, Query()] → first arg is the `Literal[...] | None` union
    union = typing.get_args(annotation)[0]
    literal_values: set[str] = set()
    for member in typing.get_args(union):
        literal_values |= set(typing.get_args(member))  # Literal members; NoneType yields ()

    assert {s.value for s in WorkflowRunStatus} <= literal_values


def test_workflow_create_request_parses_human_review():
    """``humanReview`` embedded object mirrors agno's HumanReview dataclass 1:1.

    See ``registry_pkgs.models.workflow.HumanReviewSpec``.
    """
    request = WorkflowCreateRequest.model_validate(
        {
            "name": "Approval Demo",
            "canvas": _canvas(),
            "nodes": [
                {
                    "name": "gate",
                    "nodeType": "step",
                    "executorKey": "tool",
                    "humanReview": {
                        "requiresConfirmation": True,
                        "confirmationMessage": "Proceed?",
                        "onReject": "skip",
                        "timeoutSeconds": 120,
                        "onTimeout": "cancel",
                    },
                }
            ],
        }
    )

    node = request.nodes[0]
    assert node.humanReview is not None
    assert node.humanReview.requiresConfirmation is True
    assert node.humanReview.timeoutSeconds == 120
    assert node.humanReview.onReject.value == "skip"
    assert node.humanReview.onTimeout.value == "cancel"


@pytest.mark.asyncio
async def test_get_workflow_run_status_returns_run_status_response():
    """GET /runs/{run_id}/status must return a RunStatusResponse with per-node summary."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from registry.api.v1.workflow.workflow_routes import get_workflow_run_status
    from registry.schemas.workflow_schemas import RunStatusResponse
    from registry_pkgs.models.enums import WorkflowRunStatus

    wf_id = str(PydanticObjectId())
    run_id = str(PydanticObjectId())
    user_id = str(PydanticObjectId())

    run = SimpleNamespace(
        id=PydanticObjectId(run_id),
        workflow_definition_id=PydanticObjectId(wf_id),
        status=WorkflowRunStatus.RUNNING,
        trigger_source="api",
        started_at=datetime.now(UTC),
        finished_at=None,
        paused_at=None,
        error_summary=None,
        parent_run_id=None,
        triggering_user_id=user_id,
        triggering_username="alice",
        pending_requirements=[],
    )

    node_run = SimpleNamespace(
        node_id="n1",
        node_name="step-1",
        status=WorkflowRunStatus.COMPLETED,
        attempt=1,
        started_at=datetime.now(UTC),
        finished_at=datetime.now(UTC),
        error=None,
    )

    mock_control = MagicMock()
    mock_control.get_run_status = AsyncMock(return_value=(run, [node_run]))

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=None)

    user_context = {"user_id": user_id, "username": "u", "groups": [], "scopes": []}

    response = await get_workflow_run_status(
        workflow_id=wf_id,
        run_id=run_id,
        user_context=user_context,
        workflow_control_service=mock_control,
        acl_service=mock_acl,
    )

    assert isinstance(response, RunStatusResponse)
    assert response.run_id == run_id
    assert response.workflow_id == wf_id
    assert response.status == WorkflowRunStatus.RUNNING.value
    assert response.triggering_user_id == user_id
    assert response.triggering_username == "alice"
    assert len(response.node_runs) == 1
    assert response.node_runs[0].node_id == "n1"
    mock_control.get_run_status.assert_awaited_once_with(wf_id, run_id, auth_context=user_context)


def test_convert_to_run_detail_includes_triggering_user_fields():
    from datetime import UTC, datetime

    from registry.schemas.workflow_api_schemas import convert_to_run_detail
    from registry_pkgs.models.enums import WorkflowRunStatus
    from registry_pkgs.models.workflow import WorkflowRun

    wf_oid = PydanticObjectId()
    run_oid = PydanticObjectId()
    user_oid = str(PydanticObjectId())
    run = WorkflowRun.model_construct(
        id=run_oid,
        workflow_definition_id=wf_oid,
        workflow_version=1,
        status=WorkflowRunStatus.AWAITING_APPROVAL,
        trigger_source="manual",
        started_at=datetime.now(UTC),
        finished_at=None,
        initial_input={"user_text": "hello"},
        final_output=None,
        error_summary=None,
        definition_snapshot=None,
        parent_run_id=None,
        triggering_user_id=user_oid,
        triggering_username="alice",
        resolved_dependencies=[],
        pending_requirements=[],
    )

    detail = convert_to_run_detail(run, [])
    assert detail.triggeringUserId == user_oid
    assert detail.triggeringUsername == "alice"


@pytest.mark.asyncio
async def test_get_workflow_run_status_nudges_continue_run_on_expired_requirement(monkeypatch):
    """The status endpoint must trigger the lazy timeout nudge when a pending
    requirement has passed its deadline."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from registry.api.v1.workflow.workflow_routes import get_workflow_run_status
    from registry.services import workflow_control_service as wcs_module
    from registry_pkgs.models.enums import WorkflowRunStatus
    from registry_pkgs.workflows.control import DirectiveQueue

    wf_id = str(PydanticObjectId())
    run_id = str(PydanticObjectId())
    user_id = str(PydanticObjectId())
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()

    run = SimpleNamespace(
        id=PydanticObjectId(run_id),
        workflow_definition_id=PydanticObjectId(wf_id),
        status=WorkflowRunStatus.AWAITING_APPROVAL,
        trigger_source="api",
        started_at=datetime.now(UTC),
        finished_at=None,
        paused_at=None,
        error_summary=None,
        parent_run_id=None,
        pending_requirements=[{"step_id": "s1", "confirmed": None, "timeout_at": past}],
        triggering_user_id="user-1",
        triggering_username="u",
        triggering_scopes=[],
        triggering_client_id="client-1",
    )

    fake_node_run = MagicMock()
    fake_node_run.find.return_value.to_list = AsyncMock(return_value=[])
    monkeypatch.setattr(wcs_module, "NodeRun", fake_node_run)

    refreshed_context = {
        "user_id": "user-1",
        "client_id": "client-1",
        "username": "u",
        "groups": [],
        "scopes": [],
        "auth_method": "service",
        "provider": "workflow",
        "auth_source": "workflow_resume",
    }

    class _Launcher:
        def __init__(self) -> None:
            self.continue_run_ids: list = []
            self.prepared: list = []

        async def launch_continue(self, *, run_id, prepare):
            self.continue_run_ids.append(run_id)
            self.prepared.append(await prepare())

    launcher = _Launcher()
    service = wcs_module.WorkflowControlService(
        directive_queue=DirectiveQueue(),
        launcher=launcher,
        auth_context_refresher=AsyncMock(return_value=refreshed_context),
    )
    service._load_run = AsyncMock(return_value=run)

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=None)

    user_context = {
        "user_id": user_id,
        "client_id": "client-2",
        "username": "u",
        "groups": [],
        "scopes": [],
        "auth_method": "jwt",
        "provider": "jwt",
        "auth_source": "jwt_auth",
    }

    await get_workflow_run_status(
        workflow_id=wf_id,
        run_id=run_id,
        user_context=user_context,
        workflow_control_service=service,
        acl_service=mock_acl,
    )

    assert launcher.continue_run_ids == [PydanticObjectId(run_id)]
    assert launcher.prepared == [refreshed_context]


def test_workflow_create_request_parses_human_review_with_retry():
    """``onReject: 'retry'`` must round-trip through the create request schema."""
    request = WorkflowCreateRequest.model_validate(
        {
            "name": "Retry Demo",
            "canvas": _canvas(),
            "nodes": [
                {
                    "name": "gate",
                    "nodeType": "step",
                    "executorKey": "tool",
                    "humanReview": {
                        "requiresConfirmation": True,
                        "confirmationMessage": "Proceed?",
                        "onReject": "retry",
                        "timeoutSeconds": 60,
                        "onTimeout": "cancel",
                    },
                }
            ],
        }
    )

    node = request.nodes[0]
    assert node.humanReview is not None
    assert node.humanReview.onReject.value == "retry"


@pytest.mark.asyncio
async def test_list_node_runs_returns_node_run_details():
    from types import SimpleNamespace

    from registry.api.v1.workflow.workflow_routes import list_node_runs
    from registry.schemas.workflow_schemas import NodeRunListResponse
    from registry_pkgs.models.enums import WorkflowRunStatus

    wf_id = str(PydanticObjectId())
    run_id = str(PydanticObjectId())
    nr_id = PydanticObjectId()

    fake_run = SimpleNamespace(id=PydanticObjectId(run_id))
    fake_nr = SimpleNamespace(
        id=nr_id,
        node_id="n1",
        node_name="step-1",
        workflow_run_id=PydanticObjectId(run_id),
        status=WorkflowRunStatus.COMPLETED,
        attempt=1,
        input_snapshot={"x": 1},
        output_snapshot={"y": 2},
        error=None,
        started_at=None,
        finished_at=None,
    )

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=MagicMock(id=PydanticObjectId(wf_id)))
    mock_service.get_workflow_run = AsyncMock(return_value=(fake_run, [fake_nr]))

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=None)

    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    response = await list_node_runs(
        workflow_id=wf_id,
        run_id=run_id,
        user_context=user_context,
        workflow_service=mock_service,
        acl_service=mock_acl,
    )

    assert isinstance(response, NodeRunListResponse)
    assert response.runId == run_id
    assert response.workflowId == wf_id
    assert len(response.nodeRuns) == 1
    assert response.nodeRuns[0].id == str(nr_id)
    assert response.nodeRuns[0].nodeId == "n1"
    assert response.nodeRuns[0].inputSnapshot == {"x": 1}
    assert response.nodeRuns[0].outputSnapshot == {"y": 2}
    mock_service.get_workflow_run.assert_awaited_once_with(workflow_id=wf_id, run_id=run_id)


@pytest.mark.asyncio
async def test_list_node_runs_forbidden_without_view():
    from registry.api.v1.workflow.workflow_routes import list_node_runs

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(side_effect=HTTPException(status_code=403, detail="Forbidden"))

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=MagicMock())

    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    with pytest.raises(HTTPException) as exc_info:
        await list_node_runs(
            workflow_id=str(PydanticObjectId()),
            run_id=str(PydanticObjectId()),
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_list_node_runs_run_not_found_returns_404():
    from registry.api.v1.workflow.workflow_routes import list_node_runs

    wf_id = str(PydanticObjectId())
    run_id = str(PydanticObjectId())

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=MagicMock(id=PydanticObjectId(wf_id)))
    mock_service.get_workflow_run = AsyncMock(side_effect=ValueError(f"Workflow run {run_id} not found"))

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=None)

    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    with pytest.raises(HTTPException) as exc_info:
        await list_node_runs(
            workflow_id=wf_id,
            run_id=run_id,
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_list_node_runs_run_wrong_workflow_returns_400():
    from registry.api.v1.workflow.workflow_routes import list_node_runs

    wf_id = str(PydanticObjectId())
    run_id = str(PydanticObjectId())

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=MagicMock(id=PydanticObjectId(wf_id)))
    mock_service.get_workflow_run = AsyncMock(
        side_effect=ValueError(f"Workflow run {run_id} does not belong to workflow {wf_id}")
    )

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=None)

    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    with pytest.raises(HTTPException) as exc_info:
        await list_node_runs(
            workflow_id=wf_id,
            run_id=run_id,
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# get_node_run: GET /workflows/{workflow_id}/runs/{run_id}/nodes/{node_run_id}
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_get_node_run_returns_detail():
    from types import SimpleNamespace

    from registry.api.v1.workflow.workflow_routes import get_node_run
    from registry.schemas.workflow_api_schemas import NodeRunOutput
    from registry_pkgs.models.enums import WorkflowRunStatus

    wf_id = str(PydanticObjectId())
    run_id = str(PydanticObjectId())
    nr_id = str(PydanticObjectId())

    fake_run = SimpleNamespace(id=PydanticObjectId(run_id))
    fake_nr = SimpleNamespace(
        id=PydanticObjectId(nr_id),
        node_id="n1",
        node_name="step-1",
        workflow_run_id=PydanticObjectId(run_id),
        status=WorkflowRunStatus.COMPLETED,
        attempt=1,
        input_snapshot={"a": 1},
        output_snapshot={"b": 2},
        error=None,
        started_at=None,
        finished_at=None,
    )

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=MagicMock(id=PydanticObjectId(wf_id)))
    mock_service.get_workflow_run_doc = AsyncMock(return_value=fake_run)
    mock_service.get_node_run = AsyncMock(return_value=fake_nr)

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=None)

    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    response = await get_node_run(
        workflow_id=wf_id,
        run_id=run_id,
        node_run_id=nr_id,
        user_context=user_context,
        workflow_service=mock_service,
        acl_service=mock_acl,
    )

    assert isinstance(response, NodeRunOutput)
    assert response.id == nr_id
    assert response.nodeId == "n1"
    assert response.inputSnapshot == {"a": 1}
    assert response.outputSnapshot == {"b": 2}
    mock_service.get_workflow_run_doc.assert_awaited_once_with(workflow_id=wf_id, run_id=run_id)
    mock_service.get_node_run.assert_awaited_once_with(run_id, nr_id)


@pytest.mark.asyncio
async def test_get_node_run_forbidden_without_view():
    from registry.api.v1.workflow.workflow_routes import get_node_run

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(side_effect=HTTPException(status_code=403, detail="Forbidden"))

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=MagicMock())

    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    with pytest.raises(HTTPException) as exc_info:
        await get_node_run(
            workflow_id=str(PydanticObjectId()),
            run_id=str(PydanticObjectId()),
            node_run_id=str(PydanticObjectId()),
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_get_node_run_node_not_found_returns_404():
    from types import SimpleNamespace

    from registry.api.v1.workflow.workflow_routes import get_node_run

    wf_id = str(PydanticObjectId())
    run_id = str(PydanticObjectId())
    nr_id = str(PydanticObjectId())

    fake_run = SimpleNamespace(id=PydanticObjectId(run_id))

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=MagicMock(id=PydanticObjectId(wf_id)))
    mock_service.get_workflow_run_doc = AsyncMock(return_value=fake_run)
    mock_service.get_node_run = AsyncMock(side_effect=ValueError(f"NodeRun {nr_id!r} not found"))

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=None)

    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    with pytest.raises(HTTPException) as exc_info:
        await get_node_run(
            workflow_id=wf_id,
            run_id=run_id,
            node_run_id=nr_id,
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_get_node_run_node_wrong_run_returns_400():
    from types import SimpleNamespace

    from registry.api.v1.workflow.workflow_routes import get_node_run

    wf_id = str(PydanticObjectId())
    run_id = str(PydanticObjectId())
    nr_id = str(PydanticObjectId())

    fake_run = SimpleNamespace(id=PydanticObjectId(run_id))

    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=MagicMock(id=PydanticObjectId(wf_id)))
    mock_service.get_workflow_run_doc = AsyncMock(return_value=fake_run)
    mock_service.get_node_run = AsyncMock(
        side_effect=ValueError(f"NodeRun {nr_id!r} does not belong to run {run_id!r}")
    )

    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=None)

    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}

    with pytest.raises(HTTPException) as exc_info:
        await get_node_run(
            workflow_id=wf_id,
            run_id=run_id,
            node_run_id=nr_id,
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("launch_error", "expected_status", "expected_code"),
    [
        (TrackerShutdownError("tracker is shutting down"), 503, "service_unavailable"),
        # Any other RuntimeError is an unexpected failure, not a shutdown, so it must not become a 503.
        (RuntimeError("unrelated failure"), 500, "internal_error"),
    ],
)
async def test_trigger_run_maps_only_tracker_shutdown_to_503(monkeypatch, launch_error, expected_status, expected_code):
    """After the background-task tracker has begun shutting down, launch_run raises TrackerShutdownError;
    the route must surface it as 503 (not 500). The run it inserted is failed by the launcher."""
    from types import SimpleNamespace

    from registry.schemas.workflow_api_schemas import WorkflowRunTriggerRequest
    from registry_pkgs.models.enums import WorkflowRunStatus

    user_context = {"user_id": str(PydanticObjectId()), "client_id": "c", "username": "u", "groups": [], "scopes": []}
    workflow = _fake_workflow(version=1)
    prepared = PreparedWorkflowRunDefinition(
        workflow_id=workflow.id, definition=workflow, snapshot=workflow.model_dump(mode="json"), version=1
    )
    run = SimpleNamespace(
        id=PydanticObjectId(),
        workflow_definition_id=workflow.id,
        status=WorkflowRunStatus.PENDING,
        initial_input={"user_text": "hi"},
        definition_snapshot=None,
    )
    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=workflow)
    mock_service.prepare_workflow_run_definition = AsyncMock(return_value=prepared)
    mock_service.trigger_workflow_run = AsyncMock(return_value=run)
    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=ResourcePermissions(VIEW=True))
    monkeypatch.setattr(workflow_routes, "enforce_run_principal_access", AsyncMock())
    monkeypatch.setattr(workflow_routes, "collect_pending_oauth_authorizations", AsyncMock(return_value=[]))

    launcher = _fake_launcher()
    launcher.launch_run = AsyncMock(side_effect=launch_error)

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.trigger_workflow_run(
            workflow_id=str(workflow.id),
            data=WorkflowRunTriggerRequest(),
            user_context=user_context,
            workflow_service=mock_service,
            launcher=launcher,
            acl_service=mock_acl,
            oauth_service=MagicMock(),
        )

    assert exc_info.value.status_code == expected_status
    assert exc_info.value.detail["error"] == expected_code


@pytest.mark.asyncio
async def test_toggle_workflow_maps_concurrent_modification_to_409():
    from registry.schemas.workflow_api_schemas import WorkflowToggleRequest
    from registry_pkgs.core.exceptions import ConcurrentModificationException

    wf_id = str(PydanticObjectId())
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}
    mock_service = MagicMock()
    mock_service.toggle_workflow_status = AsyncMock(
        side_effect=ConcurrentModificationException("Workflow was modified or deleted concurrently; reload and retry")
    )
    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=None)

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.toggle_workflow(
            workflow_id=wf_id,
            data=WorkflowToggleRequest(enabled=False),
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"] == "concurrent_modification"


@pytest.mark.asyncio
async def test_toggle_workflow_maps_transient_transaction_error_to_409():
    from pymongo.errors import OperationFailure

    from registry.schemas.workflow_api_schemas import WorkflowToggleRequest

    wf_id = str(PydanticObjectId())
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}
    write_conflict = OperationFailure("WriteConflict", code=112, details={"errorLabels": ["TransientTransactionError"]})
    mock_service = MagicMock()
    mock_service.toggle_workflow_status = AsyncMock(side_effect=write_conflict)
    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=None)

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.toggle_workflow(
            workflow_id=wf_id,
            data=WorkflowToggleRequest(enabled=False),
            user_context=user_context,
            workflow_service=mock_service,
            acl_service=mock_acl,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"] == "concurrent_modification"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_status", "expected_substring"),
    [
        (
            "You do not have VIEW permission on executor: 'secret-mcp'",
            403,
            "secret-mcp",
        ),
        (
            "Executor not found or disabled: 'missing-mcp'",
            403,
            "missing-mcp",
        ),
    ],
)
async def test_trigger_run_executor_acl_denied_returns_403_before_oauth_preflight(
    monkeypatch, error, expected_status, expected_substring
):
    """Executor ACL denial returns 403 (even when message contains 'not found'),
    inserts no run, and never calls collect_pending_oauth_authorizations."""
    from registry.schemas.workflow_api_schemas import WorkflowRunTriggerRequest
    from registry.services import workflow_control_service as wcs
    from registry_pkgs.workflows.run_access import RunAccessDenialReason, RunAccessDeniedError

    workflow = _fake_workflow(version=1)
    prepared = PreparedWorkflowRunDefinition(
        workflow_id=workflow.id,
        definition=workflow,
        snapshot=workflow.model_dump(mode="json"),
        version=1,
    )
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}
    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=workflow)
    mock_service.prepare_workflow_run_definition = AsyncMock(return_value=prepared)
    mock_service.trigger_workflow_run = AsyncMock()
    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=ResourcePermissions(VIEW=True))
    collect_pending = AsyncMock(return_value=[])
    monkeypatch.setattr(workflow_routes, "collect_pending_oauth_authorizations", collect_pending)
    monkeypatch.setattr(
        wcs,
        "check_run_principal_access",
        AsyncMock(side_effect=RunAccessDeniedError(error, reason=RunAccessDenialReason.EXECUTOR, key="k")),
    )
    launcher = _fake_launcher()

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.trigger_workflow_run(
            workflow_id=str(workflow.id),
            data=WorkflowRunTriggerRequest(),
            user_context=user_context,
            workflow_service=mock_service,
            launcher=launcher,
            acl_service=mock_acl,
            oauth_service=MagicMock(),
        )

    assert exc_info.value.status_code == expected_status
    assert expected_substring in str(exc_info.value.detail)
    collect_pending.assert_not_awaited()
    mock_service.trigger_workflow_run.assert_not_awaited()
    launcher.launch_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_trigger_run_executor_acl_outage_returns_503(monkeypatch):
    from registry.schemas.workflow_api_schemas import WorkflowRunTriggerRequest
    from registry.services import workflow_control_service as wcs

    workflow = _fake_workflow(version=1)
    prepared = PreparedWorkflowRunDefinition(
        workflow_id=workflow.id,
        definition=workflow,
        snapshot=workflow.model_dump(mode="json"),
        version=1,
    )
    user_context = {"user_id": str(PydanticObjectId()), "username": "u", "groups": [], "scopes": []}
    mock_service = MagicMock()
    mock_service.get_workflow_by_id = AsyncMock(return_value=workflow)
    mock_service.prepare_workflow_run_definition = AsyncMock(return_value=prepared)
    mock_service.trigger_workflow_run = AsyncMock()
    mock_acl = MagicMock()
    mock_acl.check_user_permission = AsyncMock(return_value=ResourcePermissions(VIEW=True))
    collect_pending = AsyncMock(return_value=[])
    monkeypatch.setattr(workflow_routes, "collect_pending_oauth_authorizations", collect_pending)
    monkeypatch.setattr(wcs, "check_run_principal_access", AsyncMock(side_effect=RuntimeError("acl outage")))
    launcher = _fake_launcher()

    with pytest.raises(HTTPException) as exc_info:
        await workflow_routes.trigger_workflow_run(
            workflow_id=str(workflow.id),
            data=WorkflowRunTriggerRequest(),
            user_context=user_context,
            workflow_service=mock_service,
            launcher=launcher,
            acl_service=mock_acl,
            oauth_service=MagicMock(),
        )

    assert exc_info.value.status_code == 503
    collect_pending.assert_not_awaited()
    mock_service.trigger_workflow_run.assert_not_awaited()
