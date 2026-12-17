"""Unit tests for workflow run-principal executor ACL enforcement."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from beanie import PydanticObjectId

from registry_pkgs.access_control import ResourcePermissions
from registry_pkgs.models.enums import WorkflowNodeType
from registry_pkgs.models.extended_access_role import RegistryResourceType
from registry_pkgs.models.workflow import WorkflowDefinition, WorkflowNode
from registry_pkgs.workflows import run_access
from registry_pkgs.workflows.run_access import (
    RunAccessDenialReason,
    RunAccessDeniedError,
    check_run_principal_access,
    collect_run_executor_refs,
)


def _definition(nodes: list[WorkflowNode], *, wf_id: PydanticObjectId | None = None) -> WorkflowDefinition:
    return WorkflowDefinition.model_construct(
        id=wf_id if wf_id is not None else PydanticObjectId(),
        name="test-wf",
        nodes=nodes,
    )


def _find_returning(items: list[object]) -> MagicMock:
    query = MagicMock()
    query.to_list = AsyncMock(return_value=items)
    return MagicMock(return_value=query)


def _fake_user(oid: PydanticObjectId) -> SimpleNamespace:
    return SimpleNamespace(id=oid, provider="openid", email="u@example.com", idOnTheSource="sub-1")


def test_collect_run_executor_refs_excludes_builtins_and_keeps_pool_groups():
    wf = _definition(
        [
            WorkflowNode(name="s1", executor_key="echo", step_objective="builtin"),
            WorkflowNode(name="s2", executor_key="set_value", step_objective="builtin"),
            WorkflowNode(name="s3", executor_key="/mcp-a", step_objective="mcp"),
            WorkflowNode(name="s4", a2a_pool=["/agent-1", "agent-2"], step_objective="pool1"),
            WorkflowNode(name="s5", a2a_pool=["agent-3"], step_objective="pool2"),
            # Non-STEP node with executor_key is still collected because _build_registry resolves it.
            WorkflowNode.model_construct(
                id="n-cond",
                name="cond",
                node_type=WorkflowNodeType.CONDITION,
                executor_key="direct-agent",
                true_steps=[],
                false_steps=[],
                children=[],
                choices=[],
                a2a_pool=[],
            ),
        ]
    )

    refs = collect_run_executor_refs(wf)
    assert refs.executor_keys == frozenset({"/mcp-a", "direct-agent"})
    assert refs.pool_groups == (("agent-1", "agent-2"), ("agent-3",))
    assert not refs.is_empty


@pytest.mark.asyncio
async def test_denies_none_and_invalid_principal():
    wf = _definition([WorkflowNode(name="s1", executor_key="mcp-a", step_objective="run")])

    with pytest.raises(RunAccessDeniedError) as exc_none:
        await check_run_principal_access(None, wf)
    assert exc_none.value.reason == RunAccessDenialReason.NO_PRINCIPAL
    assert exc_none.value.key is None

    with pytest.raises(RunAccessDeniedError) as exc_bad:
        await check_run_principal_access("not-an-objectid", wf)
    assert exc_bad.value.reason == RunAccessDenialReason.NO_PRINCIPAL


@pytest.mark.asyncio
async def test_denies_missing_user_even_when_executor_is_public():
    """A deleted user must be denied before ACL lookup (which always matches PUBLIC)."""
    wf = _definition([WorkflowNode(name="s1", executor_key="public-mcp", step_objective="run")])
    user_oid = PydanticObjectId()

    with (
        patch.object(run_access.User, "get", AsyncMock(return_value=None)),
        patch.object(run_access, "get_user_permissions_for_resources", AsyncMock()) as mock_perms,
    ):
        with pytest.raises(RunAccessDeniedError) as caught:
            await check_run_principal_access(str(user_oid), wf)

    assert caught.value.reason == RunAccessDenialReason.USER_NOT_FOUND
    mock_perms.assert_not_awaited()


@pytest.mark.asyncio
async def test_workflow_permission_check_denies_when_missing():
    wf_id = PydanticObjectId()
    user_oid = PydanticObjectId()
    wf = _definition([WorkflowNode(name="s1", executor_key="echo", step_objective="builtin")], wf_id=wf_id)

    with (
        patch.object(run_access.User, "get", AsyncMock(return_value=_fake_user(user_oid))),
        patch.object(run_access, "resolve_group_ids_for_loaded_user", AsyncMock(return_value=[])),
        patch.object(
            run_access,
            "get_user_permissions_for_resources",
            AsyncMock(return_value={wf_id: ResourcePermissions(VIEW=False)}),
        ),
    ):
        with pytest.raises(RunAccessDeniedError) as caught:
            await check_run_principal_access(str(user_oid), wf, workflow_permission="VIEW")

    assert caught.value.reason == RunAccessDenialReason.WORKFLOW_PERMISSION


@pytest.mark.asyncio
async def test_denies_missing_view_on_mcp_direct_a2a_and_pool_member():
    user_oid = PydanticObjectId()
    mcp_id = PydanticObjectId()
    direct_id = PydanticObjectId()
    pool_ok_id = PydanticObjectId()
    pool_denied_id = PydanticObjectId()

    wf = _definition(
        [
            WorkflowNode(name="s1", executor_key="github-mcp", step_objective="mcp"),
            WorkflowNode(name="s2", executor_key="/direct-agent", step_objective="a2a"),
            WorkflowNode(name="s3", a2a_pool=["/pool-ok", "pool-denied"], step_objective="pool"),
        ]
    )

    async def fake_perms(_uid, resource_type, resource_ids, **_kwargs):
        if resource_type == RegistryResourceType.MCP_SERVER.value:
            return {mcp_id: ResourcePermissions(VIEW=True)}
        return {
            direct_id: ResourcePermissions(VIEW=True),
            pool_ok_id: ResourcePermissions(VIEW=True),
            pool_denied_id: ResourcePermissions(VIEW=False),
        }

    with (
        patch.object(run_access.User, "get", AsyncMock(return_value=_fake_user(user_oid))),
        patch.object(run_access, "resolve_group_ids_for_loaded_user", AsyncMock(return_value=[])),
        patch.object(
            run_access.ExtendedMCPServer,
            "find",
            _find_returning([SimpleNamespace(id=mcp_id, serverName="github-mcp")]),
        ),
        patch.object(
            run_access.A2AAgent,
            "find",
            _find_returning(
                [
                    SimpleNamespace(id=direct_id, path="direct-agent"),
                    SimpleNamespace(id=pool_ok_id, path="pool-ok"),
                    SimpleNamespace(id=pool_denied_id, path="pool-denied"),
                ]
            ),
        ),
        patch.object(run_access, "get_user_permissions_for_resources", AsyncMock(side_effect=fake_perms)),
    ):
        with pytest.raises(RunAccessDeniedError) as caught:
            await check_run_principal_access(str(user_oid), wf)

    assert caught.value.reason == RunAccessDenialReason.EXECUTOR
    assert caught.value.key == "pool-denied"
    assert "pool-denied" in str(caught.value)


@pytest.mark.asyncio
async def test_denies_unresolvable_executor_key():
    user_oid = PydanticObjectId()
    wf = _definition([WorkflowNode(name="s1", executor_key="ghost-server", step_objective="run")])

    with (
        patch.object(run_access.User, "get", AsyncMock(return_value=_fake_user(user_oid))),
        patch.object(run_access, "resolve_group_ids_for_loaded_user", AsyncMock(return_value=[])),
        patch.object(run_access.ExtendedMCPServer, "find", _find_returning([])),
        patch.object(run_access.A2AAgent, "find", _find_returning([])),
    ):
        with pytest.raises(RunAccessDeniedError) as caught:
            await check_run_principal_access(str(user_oid), wf)

    assert caught.value.reason == RunAccessDenialReason.EXECUTOR
    assert caught.value.key == "ghost-server"
    assert "not found" in str(caught.value).lower()


@pytest.mark.asyncio
async def test_pool_with_one_disabled_member_passes_when_remaining_viewable():
    user_oid = PydanticObjectId()
    enabled_id = PydanticObjectId()
    wf = _definition([WorkflowNode(name="s1", a2a_pool=["disabled-agent", "enabled-agent"], step_objective="pool")])

    with (
        patch.object(run_access.User, "get", AsyncMock(return_value=_fake_user(user_oid))),
        patch.object(run_access, "resolve_group_ids_for_loaded_user", AsyncMock(return_value=[])),
        patch.object(
            run_access.A2AAgent,
            "find",
            _find_returning([SimpleNamespace(id=enabled_id, path="enabled-agent")]),
        ),
        patch.object(
            run_access,
            "get_user_permissions_for_resources",
            AsyncMock(return_value={enabled_id: ResourcePermissions(VIEW=True)}),
        ),
    ):
        await check_run_principal_access(str(user_oid), wf)


@pytest.mark.asyncio
async def test_denies_when_any_pool_node_has_no_enabled_members_even_if_another_pool_succeeds():
    """Multi-pool regression guard: an empty pool on node 1 must not be masked by node 2."""
    user_oid = PydanticObjectId()
    enabled_id = PydanticObjectId()
    wf = _definition(
        [
            WorkflowNode(name="empty-pool", a2a_pool=["dead-a", "dead-b"], step_objective="pool1"),
            WorkflowNode(name="live-pool", a2a_pool=["live-c"], step_objective="pool2"),
        ]
    )

    with (
        patch.object(run_access.User, "get", AsyncMock(return_value=_fake_user(user_oid))),
        patch.object(run_access, "resolve_group_ids_for_loaded_user", AsyncMock(return_value=[])),
        patch.object(
            run_access.A2AAgent,
            "find",
            _find_returning([SimpleNamespace(id=enabled_id, path="live-c")]),
        ),
    ):
        with pytest.raises(RunAccessDeniedError) as caught:
            await check_run_principal_access(str(user_oid), wf)

    assert caught.value.reason == RunAccessDenialReason.EXECUTOR
    assert caught.value.key == "dead-a"


@pytest.mark.asyncio
async def test_batches_acl_queries_to_one_per_resource_type_for_many_nodes():
    """12 nodes referencing 3 executors must still issue only 1 ACL call per resource type."""
    user_oid = PydanticObjectId()
    mcp_id = PydanticObjectId()
    agent_1_id = PydanticObjectId()
    agent_2_id = PydanticObjectId()

    nodes = (
        [WorkflowNode(name=f"mcp-{i}", executor_key="shared-mcp", step_objective="m") for i in range(6)]
        + [WorkflowNode(name=f"a2a-{i}", executor_key="direct-a2a", step_objective="a") for i in range(3)]
        + [WorkflowNode(name=f"pool-{i}", a2a_pool=["pool-a2a"], step_objective="p") for i in range(3)]
    )
    wf = _definition(nodes)

    async def fake_perms(_uid, resource_type, resource_ids, **_kwargs):
        return {rid: ResourcePermissions(VIEW=True) for rid in resource_ids}

    perms_mock = AsyncMock(side_effect=fake_perms)
    with (
        patch.object(run_access.User, "get", AsyncMock(return_value=_fake_user(user_oid))),
        patch.object(run_access, "resolve_group_ids_for_loaded_user", AsyncMock(return_value=[])),
        patch.object(
            run_access.ExtendedMCPServer,
            "find",
            _find_returning([SimpleNamespace(id=mcp_id, serverName="shared-mcp")]),
        ) as mcp_find,
        patch.object(
            run_access.A2AAgent,
            "find",
            _find_returning(
                [
                    SimpleNamespace(id=agent_1_id, path="direct-a2a"),
                    SimpleNamespace(id=agent_2_id, path="pool-a2a"),
                ]
            ),
        ) as agent_find,
        patch.object(run_access, "get_user_permissions_for_resources", perms_mock),
    ):
        await check_run_principal_access(str(user_oid), wf)

    assert mcp_find.call_count == 1
    assert agent_find.call_count == 1
    assert perms_mock.await_count == 2
    called_types = [call.args[1] for call in perms_mock.await_args_list]
    assert called_types == [
        RegistryResourceType.MCP_SERVER.value,
        RegistryResourceType.REMOTE_AGENT.value,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_stage", ["user", "groups", "mcp", "a2a", "acl"])
async def test_lookup_failures_raise_runtime_error(failing_stage: str):
    """Any database or ACL lookup failure must surface as RuntimeError (never allowed)."""
    user_oid = PydanticObjectId()
    mcp_id = PydanticObjectId()
    wf = _definition(
        [
            WorkflowNode(name="s1", executor_key="mcp-a", step_objective="m"),
            WorkflowNode(name="s2", executor_key="a2a-b", step_objective="a"),
        ]
    )

    user_mock = (
        AsyncMock(side_effect=OSError("mongo down"))
        if failing_stage == "user"
        else AsyncMock(return_value=_fake_user(user_oid))
    )
    groups_mock = (
        AsyncMock(side_effect=OSError("groups down")) if failing_stage == "groups" else AsyncMock(return_value=[])
    )

    if failing_stage == "mcp":
        mcp_find = MagicMock(side_effect=OSError("mcp down"))
    else:
        mcp_find = _find_returning([SimpleNamespace(id=mcp_id, serverName="mcp-a")])

    if failing_stage == "a2a":
        a2a_find = MagicMock(side_effect=OSError("a2a down"))
    else:
        a2a_find = _find_returning([SimpleNamespace(id=PydanticObjectId(), path="a2a-b")])

    if failing_stage == "acl":
        perms_mock = AsyncMock(side_effect=RuntimeError("acl outage"))
    else:
        perms_mock = AsyncMock(return_value={mcp_id: ResourcePermissions(VIEW=True)})

    with (
        patch.object(run_access.User, "get", user_mock),
        patch.object(run_access, "resolve_group_ids_for_loaded_user", groups_mock),
        patch.object(run_access.ExtendedMCPServer, "find", mcp_find),
        patch.object(run_access.A2AAgent, "find", a2a_find),
        patch.object(run_access, "get_user_permissions_for_resources", perms_mock),
        pytest.raises(RuntimeError),
    ):
        await check_run_principal_access(str(user_oid), wf)


@pytest.mark.asyncio
async def test_denies_missing_view_on_mcp_and_direct_a2a_independently():
    user_oid = PydanticObjectId()
    mcp_id = PydanticObjectId()
    agent_id = PydanticObjectId()

    mcp_wf = _definition([WorkflowNode(name="s1", executor_key="/mcp-only", step_objective="mcp")])
    with (
        patch.object(run_access.User, "get", AsyncMock(return_value=_fake_user(user_oid))),
        patch.object(run_access, "resolve_group_ids_for_loaded_user", AsyncMock(return_value=[])),
        patch.object(
            run_access.ExtendedMCPServer,
            "find",
            _find_returning([SimpleNamespace(id=mcp_id, serverName="/mcp-only")]),
        ),
        patch.object(run_access.A2AAgent, "find", _find_returning([])) as a2a_find,
        patch.object(
            run_access,
            "get_user_permissions_for_resources",
            AsyncMock(return_value={mcp_id: ResourcePermissions(VIEW=False)}),
        ),
        pytest.raises(RunAccessDeniedError) as mcp_exc,
    ):
        await check_run_principal_access(str(user_oid), mcp_wf)
    assert mcp_exc.value.reason == RunAccessDenialReason.EXECUTOR
    assert mcp_exc.value.key == "/mcp-only"
    a2a_find.assert_not_called()

    a2a_wf = _definition([WorkflowNode(name="s1", executor_key="/direct-only", step_objective="a2a")])
    with (
        patch.object(run_access.User, "get", AsyncMock(return_value=_fake_user(user_oid))),
        patch.object(run_access, "resolve_group_ids_for_loaded_user", AsyncMock(return_value=[])),
        patch.object(run_access.ExtendedMCPServer, "find", _find_returning([])),
        patch.object(
            run_access.A2AAgent,
            "find",
            _find_returning([SimpleNamespace(id=agent_id, path="direct-only")]),
        ),
        patch.object(
            run_access,
            "get_user_permissions_for_resources",
            AsyncMock(return_value={agent_id: ResourcePermissions(VIEW=False)}),
        ),
        pytest.raises(RunAccessDeniedError) as a2a_exc,
    ):
        await check_run_principal_access(str(user_oid), a2a_wf)
    assert a2a_exc.value.reason == RunAccessDenialReason.EXECUTOR
    assert a2a_exc.value.key == "/direct-only"


@pytest.mark.asyncio
async def test_workflow_permission_passes_for_builtin_only_workflow():
    """AS-2096 preflight path: builtin-only workflow still verifies user existence and workflow VIEW."""
    wf_id = PydanticObjectId()
    user_oid = PydanticObjectId()
    wf = _definition([WorkflowNode(name="s1", executor_key="echo", step_objective="builtin")], wf_id=wf_id)

    perms_mock = AsyncMock(return_value={wf_id: ResourcePermissions(VIEW=True)})
    with (
        patch.object(run_access.User, "get", AsyncMock(return_value=_fake_user(user_oid))),
        patch.object(run_access, "resolve_group_ids_for_loaded_user", AsyncMock(return_value=[])),
        patch.object(run_access, "get_user_permissions_for_resources", perms_mock),
    ):
        await check_run_principal_access(str(user_oid), wf, workflow_permission="VIEW")

    perms_mock.assert_awaited_once()
    assert perms_mock.await_args.args[1] == RegistryResourceType.WORKFLOW.value
