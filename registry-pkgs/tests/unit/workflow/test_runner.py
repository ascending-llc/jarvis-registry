import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from agno.db.in_memory import InMemoryDb
from agno.db.mongo.async_mongo import AsyncMongoDb
from agno.run.base import RunStatus
from agno.run.workflow import WorkflowRunOutput
from agno.workflow import Router, Step, StepOutput, Steps, Workflow
from agno.workflow.types import HumanReview
from beanie import PydanticObjectId
from pymongo.errors import AutoReconnect

from registry_pkgs.models.enums import NodeRunStatus, WorkflowRunStatus
from registry_pkgs.models.workflow import (
    HumanReviewSpec,
    StepConfig,
    WorkflowDefinition,
    WorkflowNode,
    WorkflowRun,
)
from registry_pkgs.workflows import runner
from registry_pkgs.workflows.control.wrapper import WorkflowCancelledError
from registry_pkgs.workflows.persistence import WorkflowRunSyncer, _flatten_step_results


class _FieldExpr:
    def __init__(self, name: str):
        self.name = name

    def __eq__(self, other):
        return (self.name, "==", other)


class _AsyncIter:
    """Async iterable wrapper for testing Beanie find() results."""

    def __init__(self, items: list):
        self._items = items

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


def _definition() -> WorkflowDefinition:
    return WorkflowDefinition.model_construct(
        id=PydanticObjectId(),
        name="demo-workflow",
        nodes=[WorkflowNode(name="fetch", executor_key="tool", step_objective="fetch data")],
    )


def _run() -> WorkflowRun:
    return WorkflowRun.model_construct(
        id=PydanticObjectId(),
        workflow_definition_id=PydanticObjectId(),
        status=WorkflowRunStatus.RUNNING,
        finished_at=None,
    )


def _writer() -> SimpleNamespace:
    """A stand-in RunStateWriter whose guarded writes/acks succeed and are recorded."""
    return SimpleNamespace(write=AsyncMock(return_value=True), ack_directive=AsyncMock(return_value=True))


def _patch_writer(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Make runner.RunStateWriter(run_id) return a single fake writer, and return it."""
    fake = _writer()
    monkeypatch.setattr(runner, "RunStateWriter", lambda _run_id: fake)
    return fake


def _make_runner(**kwargs) -> runner.WorkflowRunner:
    """Return a WorkflowRunner with sensible test defaults."""
    from registry_pkgs.core.config import JwtSigningConfig

    defaults = {
        "encryption_key": b"test-key",
        "azure_ad_token_provider": None,
        "db_client": object(),
        "db_name": "jarvis",
        "jwt_config": JwtSigningConfig(
            jwt_private_key="fake-pem",
            jwt_issuer="https://jarvis.example.com",
            jwt_self_signed_kid="kid-v1",
            jwt_audience="jarvis-services",
            registry_app_name="jarvis-registry-client",
        ),
    }
    defaults.update(kwargs)
    return runner.WorkflowRunner(**defaults)


@pytest.mark.unit
class TestWorkflowRunnerInit:
    def test_requires_db_client(self):
        with pytest.raises(ValueError, match="db_client"):
            _make_runner(db_client=None)

    def test_requires_db_name(self):
        with pytest.raises(ValueError, match="db_name"):
            _make_runner(db_name="")

    def test_stores_encryption_key(self):
        r = _make_runner()
        assert r._encryption_key == b"test-key"


@pytest.mark.unit
class TestWorkflowRunnerRun:
    @pytest.mark.asyncio
    async def test_raises_when_definition_not_found(self, monkeypatch: pytest.MonkeyPatch):
        run_doc = SimpleNamespace(id=PydanticObjectId(), definition_snapshot=None)
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
        monkeypatch.setattr(runner.WorkflowDefinition, "get", AsyncMock(return_value=None))
        r = _make_runner()

        with pytest.raises(ValueError, match="not found"):
            await r.run(str(PydanticObjectId()), "hello", auth_context=None, existing_run_id="any-id")

    @pytest.mark.asyncio
    async def test_orchestrates_build_registry_execute_and_returns_node_runs(self, monkeypatch: pytest.MonkeyPatch):
        """run() must load existing run, call _build_registry → _execute in order."""
        definition = _definition()
        run_doc = SimpleNamespace(
            id=PydanticObjectId(),
            status=WorkflowRunStatus.PENDING,
            definition_snapshot=None,
            save=AsyncMock(),
        )
        node_runs = [SimpleNamespace(node_name="fetch")]
        fake_registry = {"tool": object()}
        auth_context = {"user_id": "user-1"}

        monkeypatch.setattr(runner.WorkflowDefinition, "get", AsyncMock(return_value=definition))
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
        monkeypatch.setattr(runner.WorkflowRunner, "_build_registry", AsyncMock(return_value=fake_registry))
        monkeypatch.setattr(runner.WorkflowRunner, "_execute", AsyncMock())
        fw = _patch_writer(monkeypatch)

        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        find_query = SimpleNamespace(to_list=AsyncMock(return_value=node_runs))
        monkeypatch.setattr(runner.NodeRun, "find", lambda *args, **kwargs: find_query)

        r = _make_runner()
        run_id = str(run_doc.id)
        actual_run, actual_nodes = await r.run(
            str(definition.id),
            "hello",
            auth_context=auth_context,
            existing_run_id=run_id,
        )

        assert actual_run is run_doc
        assert actual_nodes == node_runs
        runner.WorkflowRunner._build_registry.assert_awaited_once_with(definition, auth_context)
        runner.WorkflowRunner._execute.assert_awaited_once_with(
            run_doc, definition, "hello", fake_registry, fw, None, None
        )

    @pytest.mark.asyncio
    async def test_run_uses_existing_definition_snapshot_instead_of_live_definition(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """run() must honor a pre-created run snapshot for deterministic replay."""
        snapshot_definition = _definition()
        run_doc = SimpleNamespace(
            id=PydanticObjectId(),
            status=WorkflowRunStatus.PENDING,
            definition_snapshot=snapshot_definition.model_dump(mode="json"),
            save=AsyncMock(),
        )
        node_runs = [SimpleNamespace(node_name="fetch")]
        fake_registry = {"tool": object()}

        get_live_definition = AsyncMock(side_effect=AssertionError("live definition should not be loaded"))
        monkeypatch.setattr(runner.WorkflowDefinition, "get", get_live_definition)
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
        monkeypatch.setattr(runner.WorkflowRunner, "_build_registry", AsyncMock(return_value=fake_registry))
        monkeypatch.setattr(runner.WorkflowRunner, "_execute", AsyncMock())
        _patch_writer(monkeypatch)

        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        find_query = SimpleNamespace(to_list=AsyncMock(return_value=node_runs))
        monkeypatch.setattr(runner.NodeRun, "find", lambda *args, **kwargs: find_query)

        r = _make_runner()
        await r.run(
            str(snapshot_definition.id),
            "hello",
            auth_context=None,
            existing_run_id=str(run_doc.id),
        )

        get_live_definition.assert_not_awaited()
        built_definition = runner.WorkflowRunner._build_registry.await_args.args[0]
        assert built_definition.name == snapshot_definition.name
        assert built_definition.nodes[0].id == snapshot_definition.nodes[0].id

    @pytest.mark.asyncio
    async def test_run_executes_existing_run_without_creating_new_run(self, monkeypatch: pytest.MonkeyPatch):
        definition = _definition()
        existing_run = SimpleNamespace(
            id=PydanticObjectId(),
            workflow_definition_id=definition.id,
            status=WorkflowRunStatus.PENDING,
            error_summary="old error",
            finished_at=datetime.now(UTC),
            initial_input=None,
            definition_snapshot=None,
            save=AsyncMock(),
        )
        node_runs = [SimpleNamespace(node_name="fetch")]
        fake_registry = {"tool": object()}
        auth_context = {"user_id": "user-1"}

        monkeypatch.setattr(runner.WorkflowDefinition, "get", AsyncMock(return_value=definition))
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=existing_run))
        monkeypatch.setattr(runner.WorkflowRunner, "_build_registry", AsyncMock(return_value=fake_registry))
        monkeypatch.setattr(runner.WorkflowRunner, "_execute", AsyncMock())
        fw = _patch_writer(monkeypatch)

        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        find_query = SimpleNamespace(to_list=AsyncMock(return_value=node_runs))
        monkeypatch.setattr(runner.NodeRun, "find", lambda *args, **kwargs: find_query)

        r = _make_runner()
        actual_run, actual_nodes = await r.run(
            str(definition.id),
            "hello",
            auth_context=auth_context,
            existing_run_id=str(existing_run.id),
        )

        assert actual_run is existing_run
        assert actual_nodes == node_runs
        assert existing_run.status == WorkflowRunStatus.RUNNING
        assert existing_run.definition_snapshot["name"] == definition.name
        # The PENDING→RUNNING transition is now a guarded write, not a whole-document save.
        fw.write.assert_awaited_once()
        existing_run.save.assert_not_awaited()
        runner.WorkflowRunner._build_registry.assert_awaited_once_with(
            definition,
            auth_context,
        )
        runner.WorkflowRunner._execute.assert_awaited_once_with(
            existing_run, definition, "hello", fake_registry, fw, None, None
        )


@pytest.mark.unit
class TestBuildRegistry:
    @pytest.mark.asyncio
    async def test_extracts_keys_and_pool_nodes_from_definition(self, monkeypatch: pytest.MonkeyPatch):
        """_build_registry must forward executor_keys + pool_nodes to build_executor_registry."""
        from registry_pkgs.models.workflow import WorkflowNode

        definition = WorkflowDefinition.model_construct(
            id=PydanticObjectId(),
            name="test",
            nodes=[
                WorkflowNode(name="mcp-step", executor_key="mcp-tool", step_objective="run MCP step"),
                WorkflowNode(name="pool-step", a2a_pool=["agent-a", "agent-b"], step_objective="run pool step"),
            ],
        )

        captured = {}
        auth_context = {"user_id": "user-1"}

        async def fake_build(
            nodes,
            *,
            auth_context,
            jwt_config,
            encryption_key,
            azure_ad_token_provider,
            pool_nodes,
            a2a_httpx_client=None,
            headers_provider=None,
            mcp_headers_provider=None,
        ):
            captured["nodes"] = nodes
            captured["pool_nodes"] = [n.name for n in pool_nodes]
            captured["auth_context"] = auth_context
            captured["mcp_headers_provider"] = mcp_headers_provider
            return {}

        monkeypatch.setattr(runner, "check_run_principal_access", AsyncMock())
        monkeypatch.setattr(runner, "build_executor_registry", fake_build)

        r = _make_runner(
            mcp_headers_provider=lambda *args, **kwargs: {},
        )
        await r._build_registry(definition, auth_context)

        assert [node.executor_key for node in captured["nodes"]] == ["mcp-tool"]
        assert captured["pool_nodes"] == ["pool-step"]
        assert captured["auth_context"] is auth_context
        assert captured["mcp_headers_provider"] is r._mcp_headers_provider

    @pytest.mark.asyncio
    async def test_resolves_changed_default_for_each_registry_build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A changed gateway default must affect the next run without rebuilding the runner."""
        from registry_pkgs.workflows import executor_resolver

        definition = _definition()
        resolve_default = AsyncMock(side_effect=["model-a", "model-b"])
        captured_llms: list[object] = []

        async def fake_resolve_executor(key: str, *, get_default_model, **_kwargs):
            captured_llms.append(await get_default_model())
            return AsyncMock()

        monkeypatch.setattr(runner, "check_run_principal_access", AsyncMock())
        monkeypatch.setattr(executor_resolver, "resolve_default_workflow_model", resolve_default)
        monkeypatch.setattr(executor_resolver, "_resolve_executor", fake_resolve_executor)
        workflow_runner = _make_runner()

        await workflow_runner._build_registry(definition, None)
        await workflow_runner._build_registry(definition, None)

        assert resolve_default.await_count == 2
        assert captured_llms == ["model-a", "model-b"]


@pytest.mark.unit
class TestRunSetsRunningStatus:
    @pytest.mark.asyncio
    async def test_transitions_pending_run_to_running_and_stamps_snapshot(self, monkeypatch: pytest.MonkeyPatch):
        """run() must set status=RUNNING and definition_snapshot before executing."""
        definition = _definition()
        run_doc = SimpleNamespace(
            id=PydanticObjectId(),
            status=WorkflowRunStatus.PENDING,
            definition_snapshot=None,
            save=AsyncMock(),
        )

        monkeypatch.setattr(runner.WorkflowDefinition, "get", AsyncMock(return_value=definition))
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
        monkeypatch.setattr(runner.WorkflowRunner, "_build_registry", AsyncMock(return_value={}))
        monkeypatch.setattr(runner.WorkflowRunner, "_execute", AsyncMock())
        fw = _patch_writer(monkeypatch)
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        find_query = SimpleNamespace(to_list=AsyncMock(return_value=[]))
        monkeypatch.setattr(runner.NodeRun, "find", lambda *args, **kwargs: find_query)

        r = _make_runner()
        await r.run(str(definition.id), "hello", auth_context=None, existing_run_id=str(run_doc.id))

        assert run_doc.status == WorkflowRunStatus.RUNNING
        assert run_doc.definition_snapshot["name"] == definition.name
        # Guarded PENDING→RUNNING write carries status + snapshot.
        set_fields = fw.write.await_args.args[0]
        assert set_fields["status"] == WorkflowRunStatus.RUNNING
        assert set_fields["definition_snapshot"]["name"] == definition.name

    @pytest.mark.asyncio
    async def test_non_pending_run_does_not_execute_or_write(self, monkeypatch: pytest.MonkeyPatch):
        """A run that is no longer PENDING (already started or cancelled) must not execute:
        the start CAS is rejected, _execute is never called, and no further write happens."""
        definition = _definition()
        run_doc = SimpleNamespace(
            id=PydanticObjectId(),
            status=WorkflowRunStatus.CANCELLED,
            definition_snapshot=None,
            sync=AsyncMock(),
            save=AsyncMock(),
        )
        monkeypatch.setattr(runner.WorkflowDefinition, "get", AsyncMock(return_value=definition))
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
        monkeypatch.setattr(runner.WorkflowRunner, "_build_registry", AsyncMock())
        monkeypatch.setattr(runner.WorkflowRunner, "_execute", AsyncMock())
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "find", lambda *a, **k: SimpleNamespace(to_list=AsyncMock(return_value=[])))
        fw = _writer()
        fw.write = AsyncMock(return_value=False)  # CAS loses: run not PENDING
        monkeypatch.setattr(runner, "RunStateWriter", lambda _id: fw)

        actual_run, nodes = await _make_runner().run(
            str(definition.id), "hello", auth_context=None, existing_run_id=str(run_doc.id)
        )

        assert actual_run is run_doc
        assert nodes == []
        runner.WorkflowRunner._build_registry.assert_not_awaited()
        runner.WorkflowRunner._execute.assert_not_awaited()
        # The only write attempted was the rejected start CAS; nothing else.
        assert fw.write.await_count == 1


@pytest.mark.unit
class TestExecute:
    @pytest.mark.asyncio
    async def test_compiles_workflow_and_syncs_run_after_success(self, monkeypatch: pytest.MonkeyPatch):
        workflow = SimpleNamespace(
            arun=AsyncMock(return_value=WorkflowRunOutput(content="done", status=RunStatus.completed, step_results=[]))
        )
        run_doc = SimpleNamespace(
            sync=AsyncMock(),
            save=AsyncMock(),
            id="run-1",
            status=WorkflowRunStatus.RUNNING,
            error_summary=None,
            final_output=None,
            finished_at=None,
        )
        fake_registry = {"tool": object()}

        monkeypatch.setattr(runner, "compile_workflow", lambda *args, **kwargs: workflow)
        r = _make_runner()

        await r._execute(run_doc, _definition(), "hello", fake_registry, _writer())

        workflow.arun.assert_awaited_once_with(
            input="hello",
            session_id="run-1",
            session_state={"user_text": "hello", "_workflow_run_id": "run-1"},
        )
        run_doc.sync.assert_awaited_once()
        run_doc.save.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_paused_output_is_not_overwritten_as_awaiting_approval(self):
        run_doc = SimpleNamespace(
            id="run-1",
            status=WorkflowRunStatus.RUNNING,
            pending_requirements=[],
            agno_run_id=None,
            save=AsyncMock(),
        )

        async def sync_failed_status() -> None:
            run_doc.status = WorkflowRunStatus.FAILED

        run_doc.sync = AsyncMock(side_effect=sync_failed_status)
        result = SimpleNamespace(
            is_paused=True,
            step_requirements=[SimpleNamespace(step_id="failed-step")],
            run_id="agno-run-1",
        )

        w = _writer()
        await _make_runner()._handle_run_output(run_doc, result, w)

        assert run_doc.status == WorkflowRunStatus.FAILED
        assert run_doc.pending_requirements == []
        run_doc.sync.assert_awaited_once()
        # Terminal status already synced → no pause write happens.
        w.write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_successful_output_review_still_transitions_to_awaiting_approval(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        run_doc = SimpleNamespace(
            id="run-1",
            status=WorkflowRunStatus.RUNNING,
            pending_requirements=[],
            agno_run_id=None,
            save=AsyncMock(),
        )

        async def sync_paused_status() -> None:
            run_doc.status = WorkflowRunStatus.PAUSED

        run_doc.sync = AsyncMock(side_effect=sync_paused_status)
        requirement = SimpleNamespace(step_id="review-step")
        result = SimpleNamespace(
            is_paused=True,
            step_requirements=[requirement],
            run_id="agno-run-1",
        )
        monkeypatch.setattr(runner, "serialize_requirement", lambda req: {"step_id": req.step_id})

        w = _writer()
        await _make_runner()._handle_run_output(run_doc, result, w)

        assert run_doc.status == WorkflowRunStatus.AWAITING_APPROVAL
        assert run_doc.pending_requirements == [{"step_id": "review-step"}]
        assert run_doc.agno_run_id == "agno-run-1"
        run_doc.sync.assert_awaited_once()
        # The pause transition is a guarded write, not a whole-document save.
        w.write.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("review_target", ["step", "router"])
    @pytest.mark.parametrize("sync_failure", [False, True])
    async def test_real_agno_output_review_cannot_reopen_stopped_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        review_target: str,
        sync_failure: bool,
    ) -> None:
        executed: list[str] = []

        async def fail(step_input: object) -> StepOutput:
            executed.append("failure")
            return StepOutput(success=False, stop=True, error="original auth error")

        async def downstream(step_input: object) -> StepOutput:
            executed.append("downstream")
            return StepOutput(content="done")

        review = HumanReview(requires_output_review=True)
        inner = Step(name="failure", executor=fail, human_review=review if review_target == "step" else None)
        first = (
            inner
            if review_target == "step"
            else Router(
                name="router",
                choices=[Steps(name="choice", steps=[inner])],
                selector=lambda _: "choice",
                human_review=review,
            )
        )
        workflow = Workflow(
            name=f"review-{review_target}",
            db=InMemoryDb(),
            steps=[first, Step(name="downstream", executor=downstream)],
            telemetry=False,
        )
        result = await workflow.arun(input="hello")
        run_doc = SimpleNamespace(
            id=PydanticObjectId(),
            status=WorkflowRunStatus.RUNNING,
            error_summary=None,
            pending_requirements=[],
            finished_at=None,
            final_output=None,
            definition_snapshot=_definition().model_dump(mode="json"),
            sync=AsyncMock(),
            save=AsyncMock(),
        )
        # One writer shared by the syncer and _handle_run_output: in the no-sync-failure
        # branch the syncer persists FAILED through it; in the sync-failure branch the
        # stopped-failure fallback in _handle_run_output does.
        w = _writer()
        syncer = object.__new__(WorkflowRunSyncer)
        syncer._workflow_run = run_doc
        syncer._node_by_name = {}
        syncer._run_writer = w

        if sync_failure:
            # The agno session was saved, but the Beanie transaction failed.
            # Reload must discard any in-memory changes from that transaction.
            async def fail_mirror(*args: object, **kwargs: object) -> None:
                run_doc.status = WorkflowRunStatus.FAILED
                run_doc.error_summary = "uncommitted error"
                raise AutoReconnect("transient transaction failure")

            async def reload_stale_run() -> None:
                run_doc.status = WorkflowRunStatus.RUNNING
                run_doc.error_summary = None

            session = await workflow.aget_session(session_id=result.session_id)
            monkeypatch.setattr(AsyncMongoDb, "upsert_session", AsyncMock(return_value=session))
            syncer._sync_to_beanie = AsyncMock(side_effect=fail_mirror)
            run_doc.sync = AsyncMock(side_effect=reload_stale_run)
            await syncer.upsert_session(session)
            syncer._sync_to_beanie.assert_awaited_once()
        else:
            await syncer._update_workflow_run(result, _flatten_step_results(result.step_results))
        await _make_runner()._handle_run_output(run_doc, result, w)

        assert result.is_paused
        assert run_doc.status == WorkflowRunStatus.FAILED
        assert run_doc.error_summary == "original auth error"
        assert run_doc.pending_requirements == []
        assert run_doc.finished_at is not None
        # The terminal FAILED state is persisted through the guarded writer, not save().
        w.write.assert_awaited()
        assert executed == ["failure"]

    @pytest.mark.asyncio
    async def test_marks_run_failed_and_reraises_when_workflow_raises(self, monkeypatch: pytest.MonkeyPatch):
        workflow = SimpleNamespace(arun=AsyncMock(side_effect=RuntimeError("boom")))
        run_doc = SimpleNamespace(
            status=WorkflowRunStatus.RUNNING,
            error_summary=None,
            finished_at=None,
            save=AsyncMock(),
            id="run-1",
        )

        monkeypatch.setattr(runner, "compile_workflow", lambda *args, **kwargs: workflow)
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "status", _FieldExpr("status"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "find", lambda *args, **kwargs: _AsyncIter([]))
        r = _make_runner()

        w = _writer()
        with pytest.raises(RuntimeError, match="boom"):
            await r._execute(run_doc, _definition(), "hello", {}, w)

        assert run_doc.status == WorkflowRunStatus.FAILED
        assert run_doc.error_summary == "boom"
        assert isinstance(run_doc.finished_at, datetime)
        assert run_doc.finished_at.tzinfo == UTC
        w.write.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_marks_run_cancelled_when_workflow_is_cancelled(self, monkeypatch: pytest.MonkeyPatch):
        workflow = SimpleNamespace(arun=AsyncMock(side_effect=WorkflowCancelledError("Workflow cancelled by user")))
        run_doc = SimpleNamespace(
            status=WorkflowRunStatus.RUNNING,
            error_summary=None,
            finished_at=None,
            save=AsyncMock(),
            sync=AsyncMock(),
            id="run-1",
        )

        monkeypatch.setattr(runner, "compile_workflow", lambda *args, **kwargs: workflow)
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "status", _FieldExpr("status"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "find", lambda *args, **kwargs: _AsyncIter([]))
        r = _make_runner()

        w = _writer()
        await r._execute(run_doc, _definition(), "hello", {}, w)

        assert run_doc.status == WorkflowRunStatus.CANCELLED
        assert run_doc.error_summary == "Workflow cancelled by user"
        assert isinstance(run_doc.finished_at, datetime)
        assert run_doc.finished_at.tzinfo == UTC
        w.write.assert_awaited_once()
        run_doc.sync.assert_not_called()

    @pytest.mark.asyncio
    async def test_finalize_failure_transitions_dangling_node_runs(self, monkeypatch: pytest.MonkeyPatch):
        """When _execute fails, any NodeRun still RUNNING/AWAITING_APPROVAL
        must be transitioned to FAILED with error and finished_at set."""
        workflow = SimpleNamespace(arun=AsyncMock(side_effect=RuntimeError("llm broke")))
        run_oid = PydanticObjectId()
        run_doc = SimpleNamespace(
            status=WorkflowRunStatus.RUNNING,
            error_summary=None,
            finished_at=None,
            save=AsyncMock(),
            id=run_oid,
        )

        dangling_running = SimpleNamespace(
            status=NodeRunStatus.RUNNING,
            error=None,
            finished_at=None,
            node_id="step-1",
            save=AsyncMock(),
        )
        dangling_awaiting = SimpleNamespace(
            status=NodeRunStatus.AWAITING_APPROVAL,
            error=None,
            finished_at=None,
            node_id="step-2",
            save=AsyncMock(),
        )

        monkeypatch.setattr(runner, "compile_workflow", lambda *args, **kwargs: workflow)
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "status", _FieldExpr("status"), raising=False)
        monkeypatch.setattr(
            runner.NodeRun, "find", lambda *args, **kwargs: _AsyncIter([dangling_running, dangling_awaiting])
        )

        r = _make_runner()
        with pytest.raises(RuntimeError, match="llm broke"):
            await r._execute(run_doc, _definition(), "hello", {}, _writer())

        assert dangling_running.status == NodeRunStatus.FAILED
        assert dangling_running.error == "llm broke"
        assert isinstance(dangling_running.finished_at, datetime)
        dangling_running.save.assert_awaited_once()

        assert dangling_awaiting.status == NodeRunStatus.FAILED
        assert dangling_awaiting.error == "llm broke"
        assert isinstance(dangling_awaiting.finished_at, datetime)
        dangling_awaiting.save.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_finalize_cancel_transitions_dangling_node_runs_to_cancelled(self, monkeypatch: pytest.MonkeyPatch):
        """When _execute is cancelled, dangling NodeRuns must transition to CANCELLED, not FAILED."""
        workflow = SimpleNamespace(arun=AsyncMock(side_effect=WorkflowCancelledError("user cancelled")))
        run_oid = PydanticObjectId()
        run_doc = SimpleNamespace(
            status=WorkflowRunStatus.RUNNING,
            error_summary=None,
            finished_at=None,
            save=AsyncMock(),
            sync=AsyncMock(),
            id=run_oid,
        )

        dangling_node = SimpleNamespace(
            status=NodeRunStatus.RUNNING,
            error=None,
            finished_at=None,
            node_id="step-1",
            save=AsyncMock(),
        )

        monkeypatch.setattr(runner, "compile_workflow", lambda *args, **kwargs: workflow)
        monkeypatch.setattr(runner, "agno_acancel_run", AsyncMock())
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "status", _FieldExpr("status"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "find", lambda *args, **kwargs: _AsyncIter([dangling_node]))

        r = _make_runner()
        await r._execute(run_doc, _definition(), "hello", {}, _writer())

        assert dangling_node.status == NodeRunStatus.CANCELLED
        assert dangling_node.error == "user cancelled"
        assert isinstance(dangling_node.finished_at, datetime)
        dangling_node.save.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_finalize_failure_reraises_original_exception_when_cleanup_fails(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        """If _finalize_dangling_node_runs itself raises, the failure must be swallowed/logged —
        the original workflow exception still propagates and the WorkflowRun's own FAILED state
        is still persisted."""
        workflow = SimpleNamespace(arun=AsyncMock(side_effect=RuntimeError("llm broke")))
        run_oid = PydanticObjectId()
        run_doc = SimpleNamespace(
            status=WorkflowRunStatus.RUNNING,
            error_summary=None,
            finished_at=None,
            save=AsyncMock(),
            id=run_oid,
        )

        dangling_node = SimpleNamespace(
            status=NodeRunStatus.RUNNING,
            error=None,
            finished_at=None,
            node_id="step-1",
            save=AsyncMock(side_effect=RuntimeError("mongo down")),
        )

        monkeypatch.setattr(runner, "compile_workflow", lambda *args, **kwargs: workflow)
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "status", _FieldExpr("status"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "find", lambda *args, **kwargs: _AsyncIter([dangling_node]))

        r = _make_runner()
        w = _writer()
        with caplog.at_level(logging.WARNING, logger="registry_pkgs.workflows.runner"):
            with pytest.raises(RuntimeError, match="llm broke"):
                await r._execute(run_doc, _definition(), "hello", {}, w)

        assert run_doc.status == WorkflowRunStatus.FAILED
        assert run_doc.error_summary == "llm broke"
        w.write.assert_awaited_once()
        assert any("failed to clean up dangling NodeRuns" in record.message for record in caplog.records)

    @pytest.mark.asyncio
    async def test_finalize_cancel_does_not_raise_when_cleanup_fails(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        """If _finalize_dangling_node_runs raises during cancellation, the failure must be
        swallowed/logged — _execute must not raise and the WorkflowRun's own CANCELLED state
        must still be persisted."""
        workflow = SimpleNamespace(arun=AsyncMock(side_effect=WorkflowCancelledError("user cancelled")))
        run_oid = PydanticObjectId()
        run_doc = SimpleNamespace(
            status=WorkflowRunStatus.RUNNING,
            error_summary=None,
            finished_at=None,
            save=AsyncMock(),
            sync=AsyncMock(),
            id=run_oid,
        )

        dangling_node = SimpleNamespace(
            status=NodeRunStatus.RUNNING,
            error=None,
            finished_at=None,
            node_id="step-1",
            save=AsyncMock(side_effect=RuntimeError("mongo down")),
        )

        monkeypatch.setattr(runner, "compile_workflow", lambda *args, **kwargs: workflow)
        monkeypatch.setattr(runner, "agno_acancel_run", AsyncMock())
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "status", _FieldExpr("status"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "find", lambda *args, **kwargs: _AsyncIter([dangling_node]))

        r = _make_runner()
        w = _writer()
        with caplog.at_level(logging.WARNING, logger="registry_pkgs.workflows.runner"):
            await r._execute(run_doc, _definition(), "hello", {}, w)

        assert run_doc.status == WorkflowRunStatus.CANCELLED
        assert run_doc.error_summary == "user cancelled"
        w.write.assert_awaited_once()
        assert any("failed to clean up dangling NodeRuns" in record.message for record in caplog.records)


@pytest.mark.unit
class TestStoppedFailureFallback:
    @pytest.fixture
    def stale_run(self) -> SimpleNamespace:
        return SimpleNamespace(
            id=PydanticObjectId(),
            status=WorkflowRunStatus.RUNNING,
            error_summary=None,
            pending_requirements=[{"step_id": "old-review"}],
            finished_at=None,
            definition_snapshot=_definition().model_dump(mode="json"),
            sync=AsyncMock(),
            save=AsyncMock(),
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", ["original auth error", None])
    async def test_non_paused_stopped_failure_is_persisted(
        self,
        stale_run: SimpleNamespace,
        error: str | None,
    ) -> None:
        failed = StepOutput(step_name="fetch", success=False, stop=True, error=error)
        container = StepOutput(step_name="parallel", success=False, stop=True, steps=[failed])
        result = WorkflowRunOutput(status=RunStatus.completed, step_results=[container])

        w = _writer()
        await _make_runner()._handle_run_output(stale_run, result, w)

        assert stale_run.status == WorkflowRunStatus.FAILED
        assert stale_run.error_summary == (error or "Step 'fetch' failed")
        assert stale_run.pending_requirements == []
        assert stale_run.finished_at is not None
        w.write.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("success", [False, True])
    async def test_tolerated_failure_and_success_still_allow_review(
        self,
        stale_run: SimpleNamespace,
        success: bool,
    ) -> None:
        definition = _definition()
        definition.nodes[0].step_config = StepConfig(on_error="skip")
        stale_run.definition_snapshot = definition.model_dump(mode="json")
        # Even an explicit stop signal must not turn a skip-tolerated failure
        # or a successful early stop into FAILED.
        output = StepOutput(step_name="fetch", success=success, stop=True, error=None if success else "ignored")
        result = WorkflowRunOutput(status=RunStatus.paused, step_results=[output])

        w = _writer()
        await _make_runner()._handle_run_output(stale_run, result, w)

        assert stale_run.status == WorkflowRunStatus.AWAITING_APPROVAL
        assert stale_run.error_summary is None
        assert stale_run.finished_at is None
        w.write.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("with_hitl", [False, True])
    async def test_on_error_fail_ends_run_failed_with_or_without_hitl(
        self,
        stale_run: SimpleNamespace,
        with_hitl: bool,
    ) -> None:
        # In agno 3 the error policy lives on the step's HumanReview, so a failing
        # on_error="fail" step must fail the run whether or not the node also
        # configures HITL.
        definition = _definition()
        definition.nodes[0].step_config = StepConfig(on_error="fail")
        if with_hitl:
            definition.nodes[0].human_review = HumanReviewSpec(requires_confirmation=True)
        stale_run.definition_snapshot = definition.model_dump(mode="json")
        output = StepOutput(step_name="fetch", success=False, stop=True, error="boom")
        result = WorkflowRunOutput(status=RunStatus.completed, step_results=[output])

        w = _writer()
        await _make_runner()._handle_run_output(stale_run, result, w)

        assert stale_run.status == WorkflowRunStatus.FAILED
        assert stale_run.error_summary == "boom"
        assert stale_run.finished_at is not None
        w.write.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancellation_source", ["database", "agno"])
    async def test_cancellation_takes_precedence_over_stopped_failure(
        self,
        stale_run: SimpleNamespace,
        cancellation_source: str,
    ) -> None:
        if cancellation_source == "database":
            stale_run.status = WorkflowRunStatus.CANCELLED
        result = WorkflowRunOutput(
            status=RunStatus.cancelled if cancellation_source == "agno" else RunStatus.paused,
            step_results=[StepOutput(step_name="fetch", success=False, stop=True, error="auth error")],
        )
        original_status = stale_run.status

        w = _writer()
        await _make_runner()._handle_run_output(stale_run, result, w)

        assert stale_run.status == original_status
        assert stale_run.error_summary is None
        w.write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fallback_save_error_propagates_without_publishing_approval(
        self,
        stale_run: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        serialize = Mock()
        monkeypatch.setattr(runner, "serialize_requirement", serialize)
        result = WorkflowRunOutput(
            status=RunStatus.paused,
            step_results=[StepOutput(step_name="fetch", success=False, stop=True, error="auth error")],
        )
        w = _writer()
        w.write.side_effect = AutoReconnect("database still unavailable")

        with pytest.raises(AutoReconnect, match="database still unavailable"):
            await _make_runner()._handle_run_output(stale_run, result, w)

        assert stale_run.status == WorkflowRunStatus.FAILED
        assert stale_run.pending_requirements == []
        assert stale_run.error_summary == "auth error"
        w.write.assert_awaited_once()
        serialize.assert_not_called()


@pytest.mark.unit
class TestContinueRunTerminalGuard:
    @pytest.mark.asyncio
    async def test_failed_run_cannot_resume_even_with_stale_requirements(self, monkeypatch: pytest.MonkeyPatch):
        run_doc = SimpleNamespace(
            id=PydanticObjectId(),
            status=WorkflowRunStatus.FAILED,
            pending_requirements=[{"step_id": "failed-router"}],
        )
        collection = SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(modified_count=0)))
        # Use the same client indexing contract as production without connecting to MongoDB.
        client = {"jarvis": SimpleNamespace(get_collection=lambda name: collection)}
        compile_mock = Mock()
        monkeypatch.setattr(runner.WorkflowRun, "get_settings", lambda: SimpleNamespace(name="workflow_runs"))
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(
            runner.NodeRun, "find", lambda *args, **kwargs: SimpleNamespace(to_list=AsyncMock(return_value=[]))
        )
        monkeypatch.setattr(runner, "compile_workflow", compile_mock)

        result, nodes = await _make_runner(db_client=client).continue_run(
            existing_run_id=str(run_doc.id), auth_context=None
        )

        assert result is run_doc
        assert nodes == []
        assert result.status == WorkflowRunStatus.FAILED
        assert collection.update_one.call_args.args[0]["status"] == WorkflowRunStatus.AWAITING_APPROVAL.value
        compile_mock.assert_not_called()


@pytest.mark.unit
class TestContinueRunHydrationFailure:
    @pytest.mark.asyncio
    async def test_hydration_failure_preserves_pending_and_marks_failed(self, monkeypatch: pytest.MonkeyPatch):
        """If hydrate_requirement fails, pending_requirements must survive and the run
        must be finalized FAILED — never wiped and stranded as RUNNING."""
        from unittest.mock import Mock

        run_oid = PydanticObjectId()
        original_pending = [{"step_id": "s1", "schema_version": 1}]
        run_doc = SimpleNamespace(
            id=run_oid,
            status=WorkflowRunStatus.RUNNING,
            definition_snapshot={"name": "demo"},
            pending_requirements=original_pending,
            agno_run_id=None,
            error_summary=None,
            finished_at=None,
            save=AsyncMock(),
        )

        collection = SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(modified_count=1)))
        fake_db = SimpleNamespace(get_collection=lambda name: collection)

        class _FakeClient:
            def __getitem__(self, name):
                return fake_db

        monkeypatch.setattr(runner.WorkflowRun, "get_settings", lambda: SimpleNamespace(name="workflow_runs"))
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
        monkeypatch.setattr(runner, "definition_from_snapshot", lambda snapshot: SimpleNamespace())
        monkeypatch.setattr(runner, "hydrate_requirement", Mock(side_effect=RuntimeError("schema drift")))
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "status", _FieldExpr("status"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "find", lambda *args, **kwargs: _AsyncIter([]))
        fw = _patch_writer(monkeypatch)

        r = _make_runner(db_client=_FakeClient())

        with pytest.raises(RuntimeError, match="schema drift"):
            await r.continue_run(existing_run_id=str(run_oid), auth_context=None)

        # The persisted pending requirements were NOT cleared (still recoverable).
        assert run_doc.pending_requirements == original_pending
        # The run was finalized FAILED rather than left stranded as RUNNING.
        assert run_doc.status == WorkflowRunStatus.FAILED
        fw.write.assert_awaited()


@pytest.mark.unit
class TestInjectedRunWriter:
    """run()/continue_run() take an injected writer; continue skips its own CAS then."""

    @pytest.mark.asyncio
    async def test_run_uses_injected_writer_for_start_cas(self, monkeypatch: pytest.MonkeyPatch):
        definition = _definition()
        run_doc = SimpleNamespace(
            id=PydanticObjectId(),
            status=WorkflowRunStatus.PENDING,
            definition_snapshot=None,
            sync=AsyncMock(),
            save=AsyncMock(),
        )
        monkeypatch.setattr(runner.WorkflowDefinition, "get", AsyncMock(return_value=definition))
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
        monkeypatch.setattr(runner.WorkflowRunner, "_build_registry", AsyncMock())
        monkeypatch.setattr(runner.WorkflowRunner, "_execute", AsyncMock())
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(runner.NodeRun, "find", lambda *a, **k: SimpleNamespace(to_list=AsyncMock(return_value=[])))

        # If the injected writer is used, runner.RunStateWriter must never be constructed.
        def _boom(_id):
            raise AssertionError("run() built its own RunStateWriter instead of using the injected one")

        monkeypatch.setattr(runner, "RunStateWriter", _boom)

        injected = _writer()
        injected.write = AsyncMock(return_value=False)  # CAS loses → stop early, no execute

        actual_run, nodes = await _make_runner().run(
            str(definition.id),
            "hello",
            auth_context=None,
            existing_run_id=str(run_doc.id),
            run_writer=injected,
        )

        assert actual_run is run_doc
        injected.write.assert_awaited_once()
        runner.WorkflowRunner._execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_continue_run_skips_cas_when_writer_injected(self, monkeypatch: pytest.MonkeyPatch):
        run_oid = PydanticObjectId()
        # No definition_snapshot → continue_run raises right after the (skipped) CAS,
        # which is enough to prove the CAS update_one was never issued.
        run_doc = SimpleNamespace(id=run_oid, status=WorkflowRunStatus.RUNNING, definition_snapshot=None)
        collection = SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(modified_count=1)))
        client = {"jarvis": SimpleNamespace(get_collection=lambda name: collection)}
        monkeypatch.setattr(runner.WorkflowRun, "get_settings", lambda: SimpleNamespace(name="workflow_runs"))
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))

        def _boom(_id):
            raise AssertionError("continue_run built its own RunStateWriter instead of using the injected one")

        monkeypatch.setattr(runner, "RunStateWriter", _boom)

        with pytest.raises(RuntimeError, match="no definition_snapshot"):
            await _make_runner(db_client=client).continue_run(
                existing_run_id=str(run_oid), auth_context=None, run_writer=_writer()
            )

        collection.update_one.assert_not_called()


class TestRunnerWritesAgainstPersistedState:
    """Drive runner paths through the real RunStateWriter against a fake run document."""

    @pytest.mark.asyncio
    async def test_finalize_failure_does_not_overwrite_completed_run(
        self, monkeypatch: pytest.MonkeyPatch, fake_run_collection
    ):
        run_oid = PydanticObjectId()
        # The syncer already persisted COMPLETED; this runner's in-memory copy is stale.
        collection = fake_run_collection({"_id": run_oid, "status": "completed"})
        run_doc = SimpleNamespace(
            id=run_oid,
            status=WorkflowRunStatus.RUNNING,
            error_summary=None,
            finished_at=None,
            pending_requirements=[],
        )
        r = _make_runner()
        monkeypatch.setattr(r, "_finalize_dangling_node_runs", AsyncMock())

        await r._finalize_failure(run_doc, RuntimeError("late failure"), runner.RunStateWriter(run_oid))

        assert collection.doc == {"_id": run_oid, "status": "completed"}

    @pytest.mark.asyncio
    async def test_continue_run_that_completes_clears_decided_requirements(
        self, monkeypatch: pytest.MonkeyPatch, fake_run_collection
    ):
        run_oid = PydanticObjectId()
        decided = [{"step_id": "review", "confirmed": True}]
        collection = fake_run_collection(
            {"_id": run_oid, "status": WorkflowRunStatus.AWAITING_APPROVAL.value, "pending_requirements": decided}
        )

        async def _reload() -> None:
            run_doc.status = WorkflowRunStatus(collection.doc["status"])
            run_doc.pending_requirements = collection.doc["pending_requirements"]

        run_doc = SimpleNamespace(
            id=run_oid,
            status=WorkflowRunStatus.RUNNING,
            definition_snapshot={"name": "demo"},
            pending_requirements=list(decided),
            agno_run_id="agno-run-1",
            error_summary=None,
            finished_at=None,
            started_at=datetime.now(UTC),
            final_output=None,
            sync=_reload,
        )

        def _compile(*_args, run_writer, **_kwargs):
            # Stand in for agno: the continuation completes and the real syncer persists it.
            syncer = object.__new__(WorkflowRunSyncer)
            syncer._workflow_run = run_doc
            syncer._node_by_name = {}
            syncer._run_writer = run_writer

            async def _acontinue_run(**_kw):
                output = WorkflowRunOutput(content="done", status=RunStatus.completed)
                await syncer._update_workflow_run(output)
                return output

            return SimpleNamespace(acontinue_run=_acontinue_run)

        client = {"jarvis": SimpleNamespace(get_collection=lambda name: collection)}
        monkeypatch.setattr(runner.WorkflowRun, "get_settings", lambda: SimpleNamespace(name="workflow_runs"))
        monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
        monkeypatch.setattr(runner, "definition_from_snapshot", lambda snapshot: SimpleNamespace(name="demo"))
        monkeypatch.setattr(runner, "hydrate_requirement", lambda item: item)
        monkeypatch.setattr(runner, "compile_workflow", _compile)
        monkeypatch.setattr(runner.NodeRun, "workflow_run_id", _FieldExpr("workflow_run_id"), raising=False)
        monkeypatch.setattr(
            runner.NodeRun, "find", lambda *args, **kwargs: SimpleNamespace(to_list=AsyncMock(return_value=[]))
        )
        r = _make_runner(db_client=client)
        monkeypatch.setattr(r, "_build_registry", AsyncMock(return_value={}))

        await r.continue_run(existing_run_id=str(run_oid), auth_context=None)

        assert collection.doc["status"] == WorkflowRunStatus.COMPLETED.value
        assert collection.doc["pending_requirements"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
async def test_registry_configuration_error_persists_failed_before_execution(
    monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    from registry_pkgs.workflows.types import WorkflowConfigError

    definition = _definition()
    pending = [{"step_id": "s1"}] if resume else []
    run_doc = SimpleNamespace(
        id=PydanticObjectId(),
        status=WorkflowRunStatus.RUNNING if resume else WorkflowRunStatus.PENDING,
        definition_snapshot=definition.model_dump(mode="json"),
        pending_requirements=pending,
        error_summary=None,
        finished_at=None,
    )
    error = WorkflowConfigError("Step 'fetch' needs a model. Select one on the Models page.")
    queue = Mock()
    workflow_runner = _make_runner(directive_queue=queue)
    writer = _patch_writer(monkeypatch)
    monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
    monkeypatch.setattr(runner, "hydrate_requirement", lambda value: value)
    monkeypatch.setattr(workflow_runner, "_build_registry", AsyncMock(side_effect=error))
    execute = AsyncMock()
    compile_mock = Mock()
    monkeypatch.setattr(workflow_runner, "_execute", execute)
    monkeypatch.setattr(runner, "compile_workflow", compile_mock)
    monkeypatch.setattr(workflow_runner, "_finalize_dangling_node_runs", AsyncMock())
    with pytest.raises(WorkflowConfigError) as caught:
        if resume:
            await workflow_runner.continue_run(existing_run_id=str(run_doc.id), auth_context=None, run_writer=writer)
        else:
            await workflow_runner.run(
                str(definition.id), "hello", existing_run_id=str(run_doc.id), auth_context=None, run_writer=writer
            )
    assert caught.value is error
    assert run_doc.status == WorkflowRunStatus.FAILED
    assert run_doc.error_summary == str(error)
    assert any(
        call.args[0].get("status") == WorkflowRunStatus.FAILED and call.args[0].get("error_summary") == str(error)
        for call in writer.write.await_args_list
    )
    execute.assert_not_awaited()
    compile_mock.assert_not_called()
    queue.unregister.assert_called_once_with(str(run_doc.id))
    if resume:
        assert run_doc.pending_requirements == pending


@pytest.mark.asyncio
async def test_build_registry_skips_principal_check_for_builtin_only_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A builtin-only workflow still runs when auth_context is None."""
    from registry_pkgs.models.workflow import WorkflowNode

    definition = WorkflowDefinition.model_construct(
        id=PydanticObjectId(),
        name="builtin-only",
        nodes=[WorkflowNode(name="s1", executor_key="echo", step_objective="echo")],
    )
    check_mock = AsyncMock()
    monkeypatch.setattr(runner, "check_run_principal_access", check_mock)
    monkeypatch.setattr(runner, "build_executor_registry", AsyncMock(return_value={"s1": AsyncMock()}))

    workflow_runner = _make_runner()
    registry = await workflow_runner._build_registry(definition, None)

    assert "s1" in registry
    check_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_registry_denies_non_builtin_with_no_principal() -> None:
    """A non-builtin workflow with auth_context=None must fail at _build_registry."""
    from registry_pkgs.workflows.run_access import RunAccessDenialReason, RunAccessDeniedError

    definition = _definition()
    workflow_runner = _make_runner()

    with pytest.raises(RunAccessDeniedError) as caught:
        await workflow_runner._build_registry(definition, None)

    assert caught.value.reason == RunAccessDenialReason.NO_PRINCIPAL


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
async def test_run_and_continue_run_fail_when_executor_acl_revoked(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    resume: bool,
) -> None:
    """Revoking executor VIEW between trigger/start or during HITL pause marks run FAILED."""
    import logging

    from registry_pkgs.workflows.run_access import RunAccessDenialReason, RunAccessDeniedError

    definition = _definition()
    pending = [{"step_id": "s1"}] if resume else []
    run_doc = SimpleNamespace(
        id=PydanticObjectId(),
        status=WorkflowRunStatus.RUNNING if resume else WorkflowRunStatus.PENDING,
        definition_snapshot=definition.model_dump(mode="json"),
        pending_requirements=pending,
        error_summary=None,
        finished_at=None,
    )
    denial = RunAccessDeniedError(
        "You do not have VIEW permission on executor: 'restricted-mcp'",
        reason=RunAccessDenialReason.EXECUTOR,
        key="restricted-mcp",
    )
    workflow_runner = _make_runner()
    writer = _patch_writer(monkeypatch)
    monkeypatch.setattr(runner.WorkflowRun, "get", AsyncMock(return_value=run_doc))
    monkeypatch.setattr(runner, "hydrate_requirement", lambda value: value)
    monkeypatch.setattr(runner, "check_run_principal_access", AsyncMock(side_effect=denial))
    execute = AsyncMock()
    compile_mock = Mock()
    finalize_dangling = AsyncMock()
    monkeypatch.setattr(workflow_runner, "_execute", execute)
    monkeypatch.setattr(runner, "compile_workflow", compile_mock)
    monkeypatch.setattr(workflow_runner, "_finalize_dangling_node_runs", finalize_dangling)

    with caplog.at_level(logging.WARNING), pytest.raises(RunAccessDeniedError):
        if resume:
            await workflow_runner.continue_run(
                existing_run_id=str(run_doc.id),
                auth_context={"user_id": str(PydanticObjectId())},
                run_writer=writer,
            )
        else:
            await workflow_runner.run(
                str(definition.id),
                "hello",
                existing_run_id=str(run_doc.id),
                auth_context={"user_id": str(PydanticObjectId())},
                run_writer=writer,
            )

    assert run_doc.status == WorkflowRunStatus.FAILED
    assert "restricted-mcp" in (run_doc.error_summary or "")
    execute.assert_not_awaited()
    compile_mock.assert_not_called()
    if resume:
        finalize_dangling.assert_awaited_once()
        assert not any(r.levelno >= logging.ERROR for r in caplog.records)
