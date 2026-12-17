from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agno.workflow import Condition, Loop, Parallel, Router, Step, StepOutput, Steps, Workflow
from beanie import PydanticObjectId
from opentelemetry import baggage

from registry_pkgs.models.enums import NodeRunStatus, WorkflowDirective, WorkflowRunStatus
from registry_pkgs.models.workflow import StepConfig, WorkflowDefinition, WorkflowNode
from registry_pkgs.telemetry.trace_propagation import (
    BAGGAGE_KEY_ATTEMPT,
    BAGGAGE_KEY_NODE_ID,
    BAGGAGE_KEY_WORKFLOW_RUN_ID,
)
from registry_pkgs.workflows.control import DirectiveQueue
from registry_pkgs.workflows.control import wrapper as wrapper_module
from registry_pkgs.workflows.control.wrapper import WorkflowCancelledError, _record_attempt_result, with_control
from registry_pkgs.workflows.persistence import _flatten_step_results, _resolve_workflow_run_status
from registry_pkgs.workflows.types import is_skip_tolerated_failure


class _NodeRunField:
    def __eq__(self, other: object) -> tuple[str, object]:
        return ("eq", other)


class _FakeNodeRun:
    workflow_run_id = _NodeRunField()
    node_id = _NodeRunField()
    existing: _FakeNodeRun | None = None
    events: list[str] = []
    save_error: Exception | None = None

    def __init__(self, **kwargs: object) -> None:
        self.__dict__.update(kwargs)
        self.status = NodeRunStatus.PENDING
        self.finished_at = None
        self.error = None

    @classmethod
    async def find_one(cls, *args: object, **kwargs: object) -> _FakeNodeRun | None:
        return cls.existing

    async def save(self) -> None:
        if self.save_error is not None:
            raise self.save_error
        self.events.append("terminal-saved")


def _configure_fake_node_run() -> _FakeNodeRun:
    node_run = _FakeNodeRun()
    _FakeNodeRun.existing = node_run
    _FakeNodeRun.events = []
    _FakeNodeRun.save_error = None
    return node_run


# A builtin-only definition: the RESUME access re-check is skipped, so tests that don't
# exercise it need no principal or ACL stubs.
_BUILTIN_DEFINITION = WorkflowDefinition.model_construct(
    id=PydanticObjectId(),
    name="builtin-wf",
    nodes=[WorkflowNode(name="echo", executor_key="echo", step_objective="echo")],
)


def _fake_writer() -> SimpleNamespace:
    """A stand-in RunStateWriter: directive acks/writes succeed and are recorded for assertions."""
    return SimpleNamespace(
        ack_directive=AsyncMock(return_value=True),
        write=AsyncMock(return_value=True),
    )


@pytest.mark.unit
class TestControlWrapper:
    @pytest.mark.asyncio
    async def test_resume_from_pause_continues_same_step(self, monkeypatch: pytest.MonkeyPatch):
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        queue.put(run_id, WorkflowDirective.PAUSE)
        queue.put(run_id, WorkflowDirective.RESUME)
        fake_run = SimpleNamespace(
            pause_timeout_seconds=60,
            paused_at=None,
            status=WorkflowRunStatus.RUNNING,
            pending_directive=WorkflowDirective.PAUSE,
            save=AsyncMock(),
        )

        writer = _fake_writer()
        executor = AsyncMock(return_value=SimpleNamespace(success=True, content="ok", error=None))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="fetch",
            step_config=None,
            directive_queue=queue,
            writer=writer,
            definition=_BUILTIN_DEFINITION,
        )

        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._read_mongodb_directive",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._record_attempt_start",
            AsyncMock(),
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._record_attempt_result",
            AsyncMock(),
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper.WorkflowRun.get",
            AsyncMock(return_value=fake_run),
        )

        result = await wrapped(SimpleNamespace(input="hello"), {})

        assert result.success is True
        assert result.content == "ok"
        # Pause then resume are acknowledged by compare-and-set, not a whole-document save.
        acked = [call.args[0] for call in writer.ack_directive.await_args_list]
        assert acked == [WorkflowDirective.PAUSE, WorkflowDirective.RESUME]
        executor.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_pause_entry_race_with_cancel_aborts_without_pausing(self, monkeypatch: pytest.MonkeyPatch):
        """If PAUSE is superseded by CANCEL before the pause-entry ack lands, the wrapper
        must abort with the cancellation reason and never write status=PAUSED."""
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        queue.put(run_id, WorkflowDirective.PAUSE)

        writer = _fake_writer()
        # The PAUSE-entry ack is rejected (directive changed underneath); the subsequent
        # CANCEL ack succeeds.
        writer.ack_directive = AsyncMock(side_effect=[False, True])

        executor = AsyncMock(return_value=SimpleNamespace(success=True, content="ok", error=None))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="fetch",
            step_config=None,
            directive_queue=queue,
            writer=writer,
            definition=_BUILTIN_DEFINITION,
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._read_mongodb_directive",
            AsyncMock(return_value=WorkflowDirective.CANCEL),
        )
        monkeypatch.setattr("registry_pkgs.workflows.control.wrapper._record_attempt_start", AsyncMock())
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper.WorkflowRun.get",
            AsyncMock(return_value=SimpleNamespace(pause_timeout_seconds=60, paused_at=None, save=AsyncMock())),
        )

        with pytest.raises(WorkflowCancelledError, match="Workflow cancelled by user"):
            await wrapped(SimpleNamespace(input="hello"), {})

        executor.assert_not_awaited()
        acked = [call.args[0] for call in writer.ack_directive.await_args_list]
        assert acked == [WorkflowDirective.PAUSE, WorkflowDirective.CANCEL]
        # Never a plain status=PAUSED write via write().
        writer.write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resume_superseded_by_cancel_aborts_without_executing(self, monkeypatch: pytest.MonkeyPatch):
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        queue.put(run_id, WorkflowDirective.PAUSE)
        queue.put(run_id, WorkflowDirective.RESUME)

        writer = _fake_writer()
        # PAUSE-entry ack ok; RESUME ack rejected (CANCEL landed first); CANCEL ack ok.
        writer.ack_directive = AsyncMock(side_effect=[True, False, True])

        executor = AsyncMock(return_value=SimpleNamespace(success=True, content="ok", error=None))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="fetch",
            step_config=None,
            directive_queue=queue,
            writer=writer,
            definition=_BUILTIN_DEFINITION,
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._read_mongodb_directive",
            AsyncMock(return_value=WorkflowDirective.CANCEL),
        )
        monkeypatch.setattr("registry_pkgs.workflows.control.wrapper._record_attempt_start", AsyncMock())
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper.WorkflowRun.get",
            AsyncMock(return_value=SimpleNamespace(pause_timeout_seconds=60, paused_at=None, save=AsyncMock())),
        )

        with pytest.raises(WorkflowCancelledError, match="Workflow cancelled by user"):
            await wrapped(SimpleNamespace(input="hello"), {})

        executor.assert_not_awaited()
        acked = [call.args[0] for call in writer.ack_directive.await_args_list]
        assert acked == [WorkflowDirective.PAUSE, WorkflowDirective.RESUME, WorkflowDirective.CANCEL]

    @pytest.mark.asyncio
    async def test_cancel_before_attempt_raises_cancelled_error(self, monkeypatch: pytest.MonkeyPatch):
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        queue.put(run_id, WorkflowDirective.CANCEL)

        writer = _fake_writer()
        executor = AsyncMock(return_value=SimpleNamespace(success=True, content="ok", error=None))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="fetch",
            step_config=None,
            directive_queue=queue,
            writer=writer,
            definition=_BUILTIN_DEFINITION,
        )

        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._read_mongodb_directive",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._record_attempt_start",
            AsyncMock(),
        )

        with pytest.raises(WorkflowCancelledError, match="Workflow cancelled by user"):
            await wrapped(SimpleNamespace(input="hello"), {})

        executor.assert_not_awaited()
        assert writer.ack_directive.await_args.args[0] == WorkflowDirective.CANCEL

    @pytest.mark.asyncio
    async def test_executor_exception_converted_to_failed_step_output(self, monkeypatch: pytest.MonkeyPatch):
        """An executor that raises should yield StepOutput(success=False) instead of propagating."""
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)

        executor = AsyncMock(side_effect=RuntimeError("RuntimeError: downstream server exploded"))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="github",
            step_config=None,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )

        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._read_mongodb_directive",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._record_attempt_start",
            AsyncMock(),
        )
        record_attempt_result = AsyncMock()
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._record_attempt_result",
            record_attempt_result,
        )

        result = await wrapped(SimpleNamespace(input="hello"), {})

        assert result.success is False
        assert result.error == "RuntimeError: downstream server exploded"
        assert result.content == ""
        assert result.stop is True
        executor.assert_awaited_once()
        record_attempt_result.assert_awaited_once_with(
            run_id,
            "node-1",
            "github",
            None,
            result,
        )

    @pytest.mark.asyncio
    async def test_executor_exception_triggers_retry(self, monkeypatch: pytest.MonkeyPatch):
        """When on_error=retry, a raising executor should be retried like a failed StepOutput."""
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)

        success_output = StepOutput(success=True, content="done")
        executor = AsyncMock(side_effect=[RuntimeError("transient"), success_output])

        step_config = StepConfig(on_error="retry", max_retries=2, backoff_base_seconds=0.01, backoff_max_seconds=0.01)
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="github",
            step_config=step_config,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )

        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._read_mongodb_directive",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._record_attempt_start",
            AsyncMock(),
        )
        record_attempt_result = AsyncMock()
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._record_attempt_result",
            record_attempt_result,
        )
        monkeypatch.setattr("registry_pkgs.workflows.control.wrapper.asyncio.sleep", AsyncMock())

        result = await wrapped(SimpleNamespace(input="hello"), {})

        assert result.success is True
        assert result.content == "done"
        assert result.stop is False
        assert executor.await_count == 2
        record_attempt_result.assert_awaited_once_with(
            run_id,
            "node-1",
            "github",
            step_config,
            success_output,
        )

    @pytest.mark.asyncio
    async def test_exhausted_retries_persist_only_final_failure(self, monkeypatch: pytest.MonkeyPatch):
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        failures = [
            StepOutput(content="", success=False, error="attempt 1"),
            StepOutput(content="", success=False, error="attempt 2"),
            StepOutput(content="", success=False, error="attempt 3"),
        ]
        executor = AsyncMock(side_effect=failures)
        step_config = StepConfig(on_error="retry", max_retries=2, backoff_base_seconds=0.01, backoff_max_seconds=0.01)
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="github",
            step_config=step_config,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())
        record_attempt_result = AsyncMock()
        monkeypatch.setattr(wrapper_module, "_record_attempt_result", record_attempt_result)
        monkeypatch.setattr(wrapper_module.asyncio, "sleep", AsyncMock())

        result = await wrapped(SimpleNamespace(input="hello"), {})

        assert result is failures[-1]
        assert result.stop is True
        assert executor.await_count == 3
        record_attempt_result.assert_awaited_once_with(
            run_id,
            "node-1",
            "github",
            step_config,
            failures[-1],
        )

    @pytest.mark.asyncio
    async def test_skip_tolerated_failure_does_not_request_workflow_stop(self, monkeypatch: pytest.MonkeyPatch):
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        failure = StepOutput(content="", success=False, error="optional step failed")
        step_config = StepConfig(on_error="skip")
        wrapped = with_control(
            AsyncMock(return_value=failure),
            run_id=run_id,
            node_id="node-1",
            node_name="optional",
            step_config=step_config,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())
        monkeypatch.setattr(wrapper_module, "_record_attempt_result", AsyncMock())

        result = await wrapped(SimpleNamespace(input="hello"), {})

        assert result is failure
        assert result.stop is False

    @pytest.mark.asyncio
    async def test_terminal_failure_is_persisted_before_stop_is_set(self, monkeypatch: pytest.MonkeyPatch):
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        failure = StepOutput(content="", success=False, error="boom")
        stop_values_at_persistence: list[bool] = []

        async def record_result(*args: object) -> None:
            stop_values_at_persistence.append(args[-1].stop)  # type: ignore[union-attr]

        wrapped = with_control(
            AsyncMock(return_value=failure),
            run_id=run_id,
            node_id="node-1",
            node_name="critical",
            step_config=None,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())
        monkeypatch.setattr(wrapper_module, "_record_attempt_result", record_result)

        result = await wrapped(SimpleNamespace(input="hello"), {})

        assert stop_values_at_persistence == [False]
        assert result.stop is True


@pytest.mark.unit
class TestWithControlHaltsAgnoWorkflow:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("container_kind", ["sequential", "loop", "parallel", "router", "condition"])
    async def test_non_skip_failure_stops_following_top_level_step(
        self,
        monkeypatch: pytest.MonkeyPatch,
        container_kind: str,
    ) -> None:
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        executed: list[str] = []

        async def fail_executor(step_input: object, session_state: dict | None = None) -> StepOutput:
            executed.append("failure")
            raise RuntimeError("terminal failure")

        async def inner_after_executor(step_input: object) -> StepOutput:
            executed.append("inner-after")
            return StepOutput(content="inner-after")

        async def sibling_executor(step_input: object) -> StepOutput:
            executed.append("parallel-sibling")
            return StepOutput(content="parallel-sibling")

        async def downstream_executor(step_input: object) -> StepOutput:
            executed.append("downstream")
            return StepOutput(content="downstream")

        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())
        monkeypatch.setattr(wrapper_module, "_record_attempt_result", AsyncMock())
        wrapped = with_control(
            fail_executor,
            run_id=run_id,
            node_id="failure-id",
            node_name="failure",
            step_config=None,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )
        failure = Step(name="failure", executor=wrapped, max_retries=0)
        inner_after = Step(name="inner-after", executor=inner_after_executor, max_retries=0)

        if container_kind == "sequential":
            first = failure
        elif container_kind == "loop":
            first = Loop(name="container", steps=[failure, inner_after], max_iterations=2)
        elif container_kind == "parallel":
            first = Parallel(
                failure,
                Step(name="parallel-sibling", executor=sibling_executor, max_retries=0),
                name="container",
            )
        elif container_kind == "router":
            first = Router(
                name="container",
                selector=lambda _: "selected",
                choices=[Steps(name="selected", steps=[failure, inner_after])],
            )
        else:
            first = Condition(name="container", evaluator=lambda _: True, steps=[failure, inner_after])

        workflow = Workflow(
            name=f"halt-{container_kind}",
            steps=[first, Step(name="downstream", executor=downstream_executor, max_retries=0)],
            telemetry=False,
        )

        result = await workflow.arun(input="hello")

        assert executed.count("failure") == 1
        assert "downstream" not in executed
        if container_kind != "parallel":
            assert "inner-after" not in executed
        assert result.step_results[-1].stop is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("container_kind", ["parallel", "router", "condition", "loop"])
    async def test_skip_failure_inside_container_completes_workflow(
        self,
        monkeypatch: pytest.MonkeyPatch,
        container_kind: str,
    ) -> None:
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        executed: list[str] = []

        async def fail_executor(step_input: object, session_state: dict | None = None) -> StepOutput:
            executed.append("optional")
            return StepOutput(success=False, error="optional error")

        async def succeed(step_input: object) -> StepOutput:
            executed.append("downstream")
            return StepOutput(content="done")

        async def sibling(step_input: object) -> StepOutput:
            executed.append("parallel-sibling")
            return StepOutput(content="sibling done")

        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())
        monkeypatch.setattr(wrapper_module, "_record_attempt_result", AsyncMock())
        wrapped = with_control(
            fail_executor,
            run_id=run_id,
            node_id="optional-id",
            node_name="optional",
            step_config=StepConfig(on_error="skip"),
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )
        optional = Step(name="optional", executor=wrapped, max_retries=0)
        if container_kind == "parallel":
            first = Parallel(optional, Step(name="sibling", executor=sibling), name="container")
        elif container_kind == "router":
            first = Router(
                name="container", selector=lambda _: "selected", choices=[Steps(name="selected", steps=[optional])]
            )
        elif container_kind == "condition":
            first = Condition(name="container", evaluator=lambda _: True, steps=[optional])
        else:
            first = Loop(name="container", steps=[optional], max_iterations=1)

        workflow = Workflow(
            name=f"skip-{container_kind}",
            steps=[first, Step(name="downstream", executor=succeed)],
            telemetry=False,
        )
        result = await workflow.arun(input="hello")
        skipped_node = SimpleNamespace(step_config=StepConfig(on_error="skip"))

        assert result.status.value == "COMPLETED"
        assert executed.count("downstream") == 1
        if container_kind == "parallel":
            assert executed.count("parallel-sibling") == 1
        assert all(output.stop is False for output in _flatten_step_results(result.step_results))
        assert (
            _resolve_workflow_run_status(
                result,
                _flatten_step_results(result.step_results),
                {"optional": skipped_node},
            )
            == WorkflowRunStatus.COMPLETED
        )

    @pytest.mark.asyncio
    async def test_terminal_result_persisted_before_success_returns(self, monkeypatch: pytest.MonkeyPatch):
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        node_run = _configure_fake_node_run()
        monkeypatch.setattr(wrapper_module, "NodeRun", _FakeNodeRun)
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())

        async def executor(step_input: object, session_state: dict | None = None) -> StepOutput:
            return StepOutput(content="done", success=True)

        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="github",
            step_config=None,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )

        result = await wrapped(SimpleNamespace(input="hello"), {})
        _FakeNodeRun.events.append("wrapper-returned")

        assert result.success is True
        assert _FakeNodeRun.events == ["terminal-saved", "wrapper-returned"]
        assert node_run.status == NodeRunStatus.COMPLETED
        assert node_run.finished_at is not None
        assert node_run.error is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("step_config", "expected_status"),
        [
            (None, NodeRunStatus.FAILED),
            (StepConfig(on_error="skip"), NodeRunStatus.SKIPPED),
        ],
    )
    async def test_record_attempt_result_maps_terminal_failure_status(
        self,
        monkeypatch: pytest.MonkeyPatch,
        step_config: StepConfig | None,
        expected_status: NodeRunStatus,
    ):
        node_run = _configure_fake_node_run()
        monkeypatch.setattr(wrapper_module, "NodeRun", _FakeNodeRun)

        await _record_attempt_result(
            str(PydanticObjectId()),
            "node-1",
            "github",
            step_config,
            StepOutput(content="", success=False, error="boom"),
        )

        assert node_run.status == expected_status
        assert node_run.finished_at is not None
        assert node_run.error == "boom"

    @pytest.mark.asyncio
    async def test_wrapper_returns_result_when_terminal_persistence_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        _configure_fake_node_run()
        _FakeNodeRun.save_error = RuntimeError("mongo unavailable")
        monkeypatch.setattr(wrapper_module, "NodeRun", _FakeNodeRun)
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())
        output = StepOutput(content="done", success=True)
        executor = AsyncMock(return_value=output)
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="github",
            step_config=None,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )

        result = await wrapped(SimpleNamespace(input="hello"), {})

        assert result is output
        executor.assert_awaited_once()
        assert "batch sync will retry" in caplog.text

    @pytest.mark.parametrize(
        ("success", "step_config", "expected"),
        [
            (True, StepConfig(on_error="skip"), False),
            (False, None, False),
            (False, StepConfig(on_error="fail"), False),
            (False, StepConfig(on_error="skip"), True),
        ],
    )
    def test_is_skip_tolerated_failure(
        self,
        success: bool,
        step_config: StepConfig | None,
        expected: bool,
    ):
        assert is_skip_tolerated_failure(success, step_config) is expected

    @pytest.mark.asyncio
    async def test_cancelled_error_not_swallowed_by_exception_handler(self, monkeypatch: pytest.MonkeyPatch):
        """WorkflowCancelledError raised by the executor must propagate — the try/except must not catch it."""
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)

        executor = AsyncMock(side_effect=WorkflowCancelledError("cancelled"))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="github",
            step_config=None,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )

        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._read_mongodb_directive",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._record_attempt_start",
            AsyncMock(),
        )

        with pytest.raises(WorkflowCancelledError):
            await wrapped(SimpleNamespace(input="hello"), {})

    @pytest.mark.asyncio
    async def test_pause_timeout_raises_cancelled_error(self, monkeypatch: pytest.MonkeyPatch):
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        queue.put(run_id, WorkflowDirective.PAUSE)

        writer = _fake_writer()
        executor = AsyncMock(return_value=SimpleNamespace(success=True, content="ok", error=None))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="fetch",
            step_config=None,
            directive_queue=queue,
            writer=writer,
            definition=_BUILTIN_DEFINITION,
        )

        monkeypatch.setattr("registry_pkgs.workflows.control.wrapper.PAUSE_POLL_INTERVAL", 0.0)
        monkeypatch.setattr("registry_pkgs.workflows.control.wrapper.MONGO_POLL_EVERY_N", 1)
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._read_mongodb_directive",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper._record_attempt_start",
            AsyncMock(),
        )
        monkeypatch.setattr(
            "registry_pkgs.workflows.control.wrapper.WorkflowRun.get",
            AsyncMock(return_value=SimpleNamespace(pause_timeout_seconds=0, paused_at=None, save=AsyncMock())),
        )

        with pytest.raises(WorkflowCancelledError, match="pause timeout"):
            await wrapped(SimpleNamespace(input="hello"), {})

        executor.assert_not_awaited()
        # On timeout we clear paused_at but leave pending_directive for the cancel path.
        assert writer.write.await_args.args[0] == {"paused_at": None}

    @pytest.mark.asyncio
    async def test_identity_baggage_visible_to_executor_and_attempt_varies(self, monkeypatch: pytest.MonkeyPatch):
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        seen: list[dict[str, str | None]] = []

        async def executor(step_input: object, session_state: dict | None = None) -> StepOutput:
            seen.append(
                {
                    "run_id": baggage.get_baggage(BAGGAGE_KEY_WORKFLOW_RUN_ID),
                    "node_id": baggage.get_baggage(BAGGAGE_KEY_NODE_ID),
                    "attempt": baggage.get_baggage(BAGGAGE_KEY_ATTEMPT),
                }
            )
            if len(seen) == 1:
                return StepOutput(content="", success=False, error="transient")
            return StepOutput(content="done", success=True)

        step_config = StepConfig(on_error="retry", max_retries=2, backoff_base_seconds=0.01, backoff_max_seconds=0.01)
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="github",
            step_config=step_config,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())
        monkeypatch.setattr(wrapper_module, "_record_attempt_result", AsyncMock())
        monkeypatch.setattr(wrapper_module.asyncio, "sleep", AsyncMock())

        result = await wrapped(SimpleNamespace(input="hello"), {})

        assert result.success is True
        assert len(seen) == 2
        assert seen[0]["attempt"] == "1"
        assert seen[1]["attempt"] == "2"
        assert seen[0]["run_id"] == run_id == seen[1]["run_id"]
        assert seen[0]["node_id"] == "node-1" == seen[1]["node_id"]

    @pytest.mark.asyncio
    async def test_no_baggage_leak_after_success(self, monkeypatch: pytest.MonkeyPatch):
        await self._assert_no_leak(monkeypatch, AsyncMock(return_value=StepOutput(content="ok", success=True)))

    @pytest.mark.asyncio
    async def test_no_baggage_leak_after_exception(self, monkeypatch: pytest.MonkeyPatch):
        await self._assert_no_leak(monkeypatch, AsyncMock(side_effect=RuntimeError("boom")))

    @pytest.mark.asyncio
    async def test_no_baggage_leak_after_cancelled(self, monkeypatch: pytest.MonkeyPatch):
        await self._assert_no_leak(
            monkeypatch,
            AsyncMock(side_effect=WorkflowCancelledError("cancelled")),
            expect_cancel=True,
        )

    @pytest.mark.asyncio
    async def test_awaited_inner_task_sees_baggage_and_no_leak_after(self, monkeypatch: pytest.MonkeyPatch):
        """An inner task the executor awaits sees the baggage; nothing leaks once wrapped() returns.

        Guards the realistic case (executor awaits its work). A fire-and-forget task that outlives
        executor() is a documented, unfixable OTEL+asyncio ceiling — see wrapper.py.
        """
        import asyncio

        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        inner_seen: dict[str, str | None] = {}

        async def inner() -> None:
            inner_seen["attempt"] = baggage.get_baggage(BAGGAGE_KEY_ATTEMPT)
            inner_seen["run_id"] = baggage.get_baggage(BAGGAGE_KEY_WORKFLOW_RUN_ID)

        async def executor(step_input: object, session_state: dict | None = None) -> StepOutput:
            await asyncio.create_task(inner())
            return StepOutput(content="ok", success=True)

        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="github",
            step_config=None,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())
        monkeypatch.setattr(wrapper_module, "_record_attempt_result", AsyncMock())

        await wrapped(SimpleNamespace(input="hello"), {})

        # Inner awaited task inherited the baggage...
        assert inner_seen["attempt"] == "1"
        assert inner_seen["run_id"] == run_id
        # ...and nothing leaked into the enclosing context afterward.
        assert baggage.get_baggage(BAGGAGE_KEY_ATTEMPT) is None
        assert baggage.get_baggage(BAGGAGE_KEY_WORKFLOW_RUN_ID) is None

    async def _assert_no_leak(
        self,
        monkeypatch: pytest.MonkeyPatch,
        executor: AsyncMock,
        *,
        expect_cancel: bool = False,
    ) -> None:
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="github",
            step_config=None,
            directive_queue=queue,
            definition=_BUILTIN_DEFINITION,
        )
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())
        monkeypatch.setattr(wrapper_module, "_record_attempt_result", AsyncMock())

        assert baggage.get_baggage(BAGGAGE_KEY_ATTEMPT) is None
        if expect_cancel:
            with pytest.raises(WorkflowCancelledError):
                await wrapped(SimpleNamespace(input="hello"), {})
        else:
            await wrapped(SimpleNamespace(input="hello"), {})
        # Baggage attached around executor() must not leak into a sibling call in this task.
        assert baggage.get_baggage(BAGGAGE_KEY_ATTEMPT) is None
        assert baggage.get_baggage(BAGGAGE_KEY_WORKFLOW_RUN_ID) is None
        assert baggage.get_baggage(BAGGAGE_KEY_NODE_ID) is None


@pytest.mark.unit
class TestWorkflowRunStateMachine:
    def test_retry_rejects_cancelled_runs(self):
        from registry_pkgs.models.enums import WorkflowDirective, WorkflowRunStateMachine

        with pytest.raises(ValueError, match="Cannot retry"):
            WorkflowRunStateMachine.apply_directive(WorkflowRunStatus.CANCELLED, WorkflowDirective.RETRY)


@pytest.mark.unit
class TestHumanReviewModelValidation:
    """``WorkflowNode._validate_shape`` enforces agno's per-primitive HumanReview rules."""

    def test_step_accepts_full_human_review(self):
        from registry_pkgs.models.enums import OnRejectPolicy
        from registry_pkgs.models.workflow import HumanReviewSpec, WorkflowNode

        step = WorkflowNode(
            name="s",
            node_type="step",
            executor_key="tool",
            step_objective="run step",
            human_review=HumanReviewSpec(
                requires_confirmation=True,
                requires_user_input=True,
                requires_output_review=True,
                on_reject=OnRejectPolicy.SKIP,
                timeout_seconds=60,
            ),
        )
        assert step.human_review is not None
        assert step.human_review.requires_confirmation is True

    def test_parallel_rejects_any_hitl_field(self):
        from registry_pkgs.models.workflow import HumanReviewSpec, WorkflowNode

        with pytest.raises(ValueError, match="parallel node does not support any HITL"):
            WorkflowNode(
                name="p",
                node_type="parallel",
                children=[
                    WorkflowNode(name="a", executor_key="x", step_objective="run a"),
                    WorkflowNode(name="b", executor_key="y", step_objective="run b"),
                ],
                human_review=HumanReviewSpec(requires_confirmation=True),
            )

    def test_loop_rejects_user_input_and_output_review(self):
        from registry_pkgs.models.workflow import HumanReviewSpec, LoopConfig, WorkflowNode

        # Iteration review IS allowed on loop
        loop_ok = WorkflowNode(
            name="loop_ok",
            node_type="loop",
            loop_config=LoopConfig(max_iterations=3),
            children=[WorkflowNode(name="c", executor_key="x", step_objective="run c")],
            human_review=HumanReviewSpec(requires_iteration_review=True),
        )
        assert loop_ok.human_review.requires_iteration_review is True

        # But user_input + output_review are not
        with pytest.raises(ValueError, match="requires_user_input is not supported on loop"):
            WorkflowNode(
                name="loop_bad",
                node_type="loop",
                loop_config=LoopConfig(max_iterations=3),
                children=[WorkflowNode(name="c", executor_key="x", step_objective="run c")],
                human_review=HumanReviewSpec(requires_user_input=True),
            )

    def test_condition_rejects_user_input(self):
        from registry_pkgs.models.workflow import HumanReviewSpec, WorkflowNode

        with pytest.raises(ValueError, match="requires_user_input is not supported on condition"):
            WorkflowNode(
                name="c",
                node_type="condition",
                condition_cel="true",
                true_steps=[WorkflowNode(name="t", executor_key="x", step_objective="run t")],
                human_review=HumanReviewSpec(requires_user_input=True),
            )

    def test_step_rejects_iteration_review(self):
        from registry_pkgs.models.workflow import HumanReviewSpec, WorkflowNode

        with pytest.raises(ValueError, match="requires_iteration_review is not supported on step"):
            WorkflowNode(
                name="s",
                node_type="step",
                executor_key="tool",
                step_objective="run step",
                human_review=HumanReviewSpec(requires_iteration_review=True),
            )


@pytest.mark.unit
class TestResumePermissionRevalidation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("error_kind", ["denied", "outage"])
    async def test_resume_from_pause_revalidates_and_blocks_on_denial_or_outage(
        self,
        monkeypatch: pytest.MonkeyPatch,
        error_kind: str,
    ):
        from registry_pkgs.models.workflow import WorkflowDefinition, WorkflowNode
        from registry_pkgs.workflows.run_access import RunAccessDenialReason, RunAccessDeniedError

        run_id = str(PydanticObjectId())
        user_id = str(PydanticObjectId())
        definition = WorkflowDefinition.model_construct(
            id=PydanticObjectId(),
            name="paused-wf",
            nodes=[WorkflowNode(name="fetch", executor_key="restricted-mcp", step_objective="run")],
        )
        queue = DirectiveQueue()
        queue.register(run_id)
        queue.put(run_id, WorkflowDirective.PAUSE)
        queue.put(run_id, WorkflowDirective.RESUME)
        fake_run = SimpleNamespace(
            pause_timeout_seconds=60,
            paused_at=None,
            status=WorkflowRunStatus.RUNNING,
            pending_directive=WorkflowDirective.PAUSE,
            triggering_user_id=user_id,
        )

        writer = _fake_writer()
        executor = AsyncMock(return_value=StepOutput(content="should not run", success=True))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="fetch",
            step_config=None,
            directive_queue=queue,
            writer=writer,
            definition=definition,
        )

        side_effect: Exception = (
            RunAccessDeniedError(
                "You do not have VIEW permission on executor: 'restricted-mcp'",
                reason=RunAccessDenialReason.EXECUTOR,
                key="restricted-mcp",
            )
            if error_kind == "denied"
            else RuntimeError("acl outage")
        )
        check_mock = AsyncMock(side_effect=side_effect)
        monkeypatch.setattr(wrapper_module, "check_run_principal_access", check_mock)
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module.WorkflowRun, "get", AsyncMock(return_value=fake_run))

        expected_exc = RunAccessDeniedError if error_kind == "denied" else RuntimeError
        with pytest.raises(expected_exc):
            await wrapped(SimpleNamespace(input="hello"), {})

        check_mock.assert_awaited_once_with(user_id, definition)
        executor.assert_not_awaited()
        acked = [call.args[0] for call in writer.ack_directive.await_args_list]
        assert acked == [WorkflowDirective.PAUSE]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error_kind", ["denied", "outage"])
    async def test_resume_denial_halts_skip_tolerated_step_without_running_next_step(
        self,
        monkeypatch: pytest.MonkeyPatch,
        error_kind: str,
    ):
        """Even on an on_error='skip' step, a failed resume permission check must write terminal FAILED and stop."""
        from registry_pkgs.models.workflow import WorkflowDefinition, WorkflowNode
        from registry_pkgs.workflows.run_access import RunAccessDenialReason, RunAccessDeniedError

        run_id = str(PydanticObjectId())
        user_id = str(PydanticObjectId())
        definition = WorkflowDefinition.model_construct(
            id=PydanticObjectId(),
            name="skip-wf",
            nodes=[WorkflowNode(name="fetch", executor_key="restricted-mcp", step_objective="run")],
        )
        queue = DirectiveQueue()
        queue.register(run_id)
        queue.put(run_id, WorkflowDirective.PAUSE)
        queue.put(run_id, WorkflowDirective.RESUME)
        fake_run = SimpleNamespace(
            pause_timeout_seconds=60,
            paused_at=None,
            status=WorkflowRunStatus.RUNNING,
            pending_directive=WorkflowDirective.PAUSE,
            triggering_user_id=user_id,
        )

        writer = _fake_writer()
        executor = AsyncMock(return_value=StepOutput(content="should not run", success=True))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="fetch",
            step_config=StepConfig(on_error="skip"),
            directive_queue=queue,
            writer=writer,
            definition=definition,
        )

        side_effect: Exception = (
            RunAccessDeniedError(
                "You do not have VIEW permission on executor: 'restricted-mcp'",
                reason=RunAccessDenialReason.EXECUTOR,
                key="restricted-mcp",
            )
            if error_kind == "denied"
            else RuntimeError("Failed to look up MCP server executors: 'restricted-mcp'")
        )
        monkeypatch.setattr(wrapper_module, "check_run_principal_access", AsyncMock(side_effect=side_effect))
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module.WorkflowRun, "get", AsyncMock(return_value=fake_run))

        result = await wrapped(SimpleNamespace(input="hello"), {})

        assert result.success is False
        assert result.stop is True
        assert "restricted-mcp" in (result.error or "")
        executor.assert_not_awaited()
        writer.write.assert_awaited_once()
        written_fields = writer.write.await_args.args[0]
        assert written_fields["status"] == WorkflowRunStatus.FAILED
        assert "restricted-mcp" in written_fields["error_summary"]

    @pytest.mark.asyncio
    async def test_unrelated_directive_runtime_error_on_skip_step_is_not_turned_into_run_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Only resume-access failures fail the run; other directive errors keep agno's skip semantics."""
        run_id = str(PydanticObjectId())
        queue = DirectiveQueue()
        queue.register(run_id)
        queue.put(run_id, WorkflowDirective.PAUSE)

        writer = _fake_writer()
        executor = AsyncMock(return_value=StepOutput(content="should not run", success=True))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="fetch",
            step_config=StepConfig(on_error="skip"),
            directive_queue=queue,
            writer=writer,
            definition=_BUILTIN_DEFINITION,
        )
        # A missing run document while entering the pause raises a plain RuntimeError.
        monkeypatch.setattr(wrapper_module.WorkflowRun, "get", AsyncMock(return_value=None))

        with pytest.raises(RuntimeError, match="not found while entering pause"):
            await wrapped(SimpleNamespace(input="hello"), {})

        executor.assert_not_awaited()
        writer.write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resume_skips_principal_check_for_builtin_only_workflow(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        from registry_pkgs.models.workflow import WorkflowDefinition, WorkflowNode

        run_id = str(PydanticObjectId())
        definition = WorkflowDefinition.model_construct(
            id=PydanticObjectId(),
            name="builtin-wf",
            nodes=[WorkflowNode(name="echo", executor_key="echo", step_objective="echo")],
        )
        queue = DirectiveQueue()
        queue.register(run_id)
        queue.put(run_id, WorkflowDirective.PAUSE)
        queue.put(run_id, WorkflowDirective.RESUME)
        fake_run = SimpleNamespace(
            pause_timeout_seconds=60,
            paused_at=None,
            status=WorkflowRunStatus.RUNNING,
            pending_directive=WorkflowDirective.PAUSE,
            triggering_user_id=None,
        )

        writer = _fake_writer()
        executor = AsyncMock(return_value=StepOutput(content="ok", success=True))
        wrapped = with_control(
            executor,
            run_id=run_id,
            node_id="node-1",
            node_name="echo",
            step_config=None,
            directive_queue=queue,
            writer=writer,
            definition=definition,
        )

        check_mock = AsyncMock()
        monkeypatch.setattr(wrapper_module, "check_run_principal_access", check_mock)
        monkeypatch.setattr(wrapper_module, "_read_mongodb_directive", AsyncMock(return_value=None))
        monkeypatch.setattr(wrapper_module, "_record_attempt_start", AsyncMock())
        monkeypatch.setattr(wrapper_module, "_record_attempt_result", AsyncMock())
        monkeypatch.setattr(wrapper_module.WorkflowRun, "get", AsyncMock(return_value=fake_run))

        result = await wrapped(SimpleNamespace(input="hello"), {})

        assert result.success is True
        check_mock.assert_not_awaited()
        executor.assert_awaited_once()
