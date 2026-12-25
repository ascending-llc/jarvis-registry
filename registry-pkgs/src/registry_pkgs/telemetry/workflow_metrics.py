from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, NamedTuple, Protocol

from registry_pkgs.core.config import TelemetryConfig
from registry_pkgs.telemetry.metrics_client import OTelMetricsClient, create_metrics_client, load_metrics_config

logger = logging.getLogger(__name__)

metrics = create_metrics_client("workflow")


class ModelPricing(NamedTuple):
    """List price of one input and one output token, in USD."""

    input: float
    output: float

    def cost_of(self, input_tokens: int, output_tokens: int) -> float:
        return input_tokens * self.input + output_tokens * self.output


class _ToolMetrics(Protocol):
    duration: float | None


class _ToolExecution(Protocol):
    tool_name: str | None
    tool_call_error: bool | None
    metrics: _ToolMetrics | None


def _workflow_only(config: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return only workflow-owned metric definitions from the shared registry config."""
    if config is None:
        return None
    return {
        metric_type: [item for item in config.get(metric_type, []) if item.get("name", "").startswith("workflow_")]
        for metric_type in ("counters", "histograms")
    }


def initialize_workflow_metrics(
    telemetry_config: TelemetryConfig,
    config_path: str = "",
) -> OTelMetricsClient:
    """Load and register workflow instruments after the MeterProvider is configured."""
    global metrics

    config = load_metrics_config("registry", telemetry_config, config_path=config_path)
    metrics = create_metrics_client("workflow", config=_workflow_only(config))
    return metrics


def record_agent_invocation(
    agent_type: str,
    executor_key: str,
    success: bool,
    duration_seconds: float,
    error_type: str = "none",
) -> None:
    attrs = {
        "agent_type": agent_type,
        "executor_key": executor_key,
        "status": "success" if success else "failure",
        "error_type": error_type,
    }
    metrics.record_counter("workflow_agent_invocations_total", 1, attrs)
    metrics.record_histogram("workflow_agent_call_seconds", duration_seconds, attrs)


def record_workflow_run(
    workflow_name: str,
    status: str,
    duration_seconds: float,
) -> None:
    attrs = {
        "workflow_name": workflow_name,
        "status": status,
    }
    metrics.record_counter("workflow_runs_total", 1, attrs)
    metrics.record_histogram("workflow_run_seconds", duration_seconds, attrs)


def record_tool_calls(
    executor_key: str,
    tool_executions: Sequence[_ToolExecution],
) -> None:
    """Extract and emit per-tool metrics from agno RunOutput.tools."""
    for tool_execution in tool_executions:
        tool_name = getattr(tool_execution, "tool_name", None) or "unknown"
        is_error = getattr(tool_execution, "tool_call_error", False) or False
        attrs = {
            "executor_key": executor_key,
            "tool_name": tool_name,
            "status": "error" if is_error else "success",
        }
        metrics.record_counter("workflow_tool_calls_total", 1, attrs)

        tool_metrics = getattr(tool_execution, "metrics", None)
        if tool_metrics is not None:
            duration = getattr(tool_metrics, "duration", None)
            if duration is not None:
                metrics.record_histogram("workflow_tool_call_seconds", duration, attrs)


def record_llm_usage(
    usage: Any,
    *,
    agent_type: str,
    executor_key: str,
    model: Any,
) -> None:
    """Record the tokens one agent run used, and what they cost at list price.

    ``usage`` is agno's ``RunOutput.metrics``. ``model`` is the agno model the agent ran with. It is
    labelled by ``metadata_key``, the canonical model model_resolution looked up: the route the model
    is called by can be the same for two different models (an Azure deployment name) or carry an
    account id (a Bedrock inference profile ARN). The model's ``pricing`` is that model's list price,
    so the cost is left out for a model LiteLLM has no price for. A run that reports no tokens, such
    as one whose model call failed, is not recorded; a run that fails after using tokens still is.
    """
    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    if input_tokens + output_tokens == 0:
        return

    attrs = {
        "agent_type": agent_type,
        "executor_key": executor_key,
        "model": getattr(model, "metadata_key", None) or "unknown",
    }
    metrics.record_counter("workflow_llm_tokens_total", input_tokens, {**attrs, "direction": "input"})
    metrics.record_counter("workflow_llm_tokens_total", output_tokens, {**attrs, "direction": "output"})

    pricing = getattr(model, "pricing", None)
    if pricing is not None:
        metrics.record_counter("workflow_llm_cost_usd_total", pricing.cost_of(input_tokens, output_tokens), attrs)
