"""Labels of the metric recorders shared by the gateway and the direct proxy."""

from unittest.mock import call

import pytest

from registry.constants import ProxyOutcome, SseStreamEnd
from registry.utils import otel_metrics


@pytest.mark.parametrize("mode", ["gateway", "proxy"])
def test_record_server_request_labels_the_mode(mock_telemetry_metrics, mode):
    otel_metrics.record_server_request("github", mode)

    mock_telemetry_metrics.record_counter.assert_called_once_with(
        "mcp_server_requests_total", 1, {"server_name": "github", "mode": mode}
    )


def test_record_proxy_request_labels_both_methods_and_the_outcome(mock_telemetry_metrics):
    otel_metrics.record_proxy_request("github", "GET", "none", ProxyOutcome.CANCELLED, 1.5)

    labels = {"server_name": "github", "http_method": "GET", "mcp_method": "none", "status": "cancelled"}
    mock_telemetry_metrics.record_counter.assert_called_once_with("mcp_proxy_requests_total", 1, labels)
    mock_telemetry_metrics.record_histogram.assert_called_once_with("mcp_proxy_request_duration_seconds", 1.5, labels)


def test_record_proxy_tool_call_labels_the_outcome(mock_telemetry_metrics):
    otel_metrics.record_proxy_tool_call("other", "github", ProxyOutcome.INPUT_REQUIRED)

    mock_telemetry_metrics.record_counter.assert_called_once_with(
        "mcp_proxy_tool_calls_total", 1, {"tool_name": "other", "server_name": "github", "status": "input_required"}
    )


def test_record_sse_stream_opened_counts_the_stream_active(mock_telemetry_metrics):
    otel_metrics.record_sse_stream_opened("github", "POST", "tools/call")

    mock_telemetry_metrics.record_up_down_counter.assert_called_once_with(
        "mcp_proxy_sse_streams_active",
        1,
        {"server_name": "github", "http_method": "POST", "mcp_method": "tools/call"},
    )


def test_record_sse_stream_closed_labels_how_it_ended(mock_telemetry_metrics):
    otel_metrics.record_sse_stream_closed("github", "GET", "none", SseStreamEnd.IDLE_TIMEOUT, 300.0, 2.0, 120)

    labels = {"server_name": "github", "http_method": "GET", "mcp_method": "none"}
    mock_telemetry_metrics.record_up_down_counter.assert_called_once_with("mcp_proxy_sse_streams_active", -1, labels)
    assert mock_telemetry_metrics.record_counter.call_args_list == [
        call("mcp_proxy_sse_streams_total", 1, {**labels, "end": "idle_timeout"}),
        call("mcp_proxy_sse_response_bytes_total", 120, labels),
    ]
    mock_telemetry_metrics.record_histogram.assert_any_call(
        "mcp_proxy_sse_stream_seconds", 300.0, {**labels, "end": "idle_timeout"}
    )
    mock_telemetry_metrics.record_histogram.assert_any_call("mcp_proxy_sse_first_byte_duration_seconds", 2.0, labels)


def test_record_sse_stream_closed_leaves_out_the_first_byte_when_none_arrived(mock_telemetry_metrics):
    otel_metrics.record_sse_stream_closed("github", "GET", "none", SseStreamEnd.IDLE_TIMEOUT, 300.0, None, 0)

    recorded = [call.args[0] for call in mock_telemetry_metrics.record_histogram.call_args_list]
    assert recorded == ["mcp_proxy_sse_stream_seconds"]
