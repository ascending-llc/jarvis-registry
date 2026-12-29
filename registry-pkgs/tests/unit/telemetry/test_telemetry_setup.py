from unittest.mock import MagicMock, patch

import pytest
from opentelemetry import trace
from opentelemetry.metrics import Histogram
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider

from registry_pkgs.core.config import TelemetryConfig
from registry_pkgs.telemetry import (
    LATENCY_BUCKETS,
    SSE_FIRST_BYTE_BUCKETS,
    SSE_STREAM_BUCKETS,
    _metric_views,
    get_trace_environment,
    setup_metrics,
    setup_tracing,
    shutdown_telemetry,
)


@pytest.mark.unit
@pytest.mark.telemetry
def test_metric_views_give_each_sse_histogram_its_own_buckets():
    """Through a real provider: each SSE histogram gets the buckets meant for it, from one view only."""
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader], views=_metric_views())
    meter = provider.get_meter("sse-test")

    try:
        meter.create_histogram("mcp_proxy_sse_stream_seconds", unit="s").record(45.0)
        meter.create_histogram("mcp_proxy_sse_first_byte_seconds", unit="s").record(15.0)
        meter.create_histogram("mcp_proxy_request_duration_seconds", unit="s").record(0.5)

        metrics = [
            metric
            for resource_metrics in reader.get_metrics_data().resource_metrics
            for scope_metrics in resource_metrics.scope_metrics
            for metric in scope_metrics.metrics
        ]
        assert [metric.name for metric in metrics] == [
            "mcp_proxy_sse_stream_seconds",
            "mcp_proxy_sse_first_byte_seconds",
            "mcp_proxy_request_duration_seconds",
        ]
        assert metrics[0].data.data_points[0].explicit_bounds == tuple(SSE_STREAM_BUCKETS)
        assert metrics[2].data.data_points[0].explicit_bounds == tuple(LATENCY_BUCKETS)

        # A first byte after 15s has a bucket of its own instead of landing in the overflow.
        first_byte = metrics[1].data.data_points[0]
        assert first_byte.explicit_bounds == tuple(SSE_FIRST_BYTE_BUCKETS)
        assert first_byte.bucket_counts[SSE_FIRST_BYTE_BUCKETS.index(10.0) + 1] == 1
    finally:
        provider.shutdown()


@pytest.mark.unit
@pytest.mark.telemetry
class TestTelemetrySetup:
    """Test suite for OpenTelemetry setup configuration."""

    @pytest.fixture(autouse=True)
    def reset_otel_state(self):
        """Reset OTel global state before and after each test."""
        yield

        # Clean up after test to prevent background thread issues
        try:
            from opentelemetry import metrics

            provider = metrics.get_meter_provider()
            if hasattr(provider, "shutdown"):
                provider.shutdown(timeout_millis=100)
        except Exception as e:
            print(e)
            pass

    @pytest.fixture
    def mock_otel_deps(self):
        """
        Fixture to mock all OpenTelemetry dependencies to prevent actual
        network calls, port binding, or global state modification.
        """
        module_path = "registry_pkgs.telemetry"

        with (
            patch(f"{module_path}.metrics") as mock_metrics,
            patch(f"{module_path}.Resource") as mock_resource,
            patch(f"{module_path}.MeterProvider") as mock_meter_provider,
            patch(f"{module_path}.PeriodicExportingMetricReader") as mock_periodic_reader,
            patch(f"{module_path}.SafeOTLPMetricExporter") as mock_safe_exporter,
            patch(f"{module_path}.trace") as mock_trace,
            patch(f"{module_path}.OTLPSpanExporter") as mock_span_exporter,
            patch(f"{module_path}.TracerProvider") as mock_tracer_provider,
            patch(f"{module_path}.BatchSpanProcessor") as mock_span_processor,
        ):
            mock_resource_instance = MagicMock()
            mock_resource.create.return_value = mock_resource_instance

            mock_safe_exporter_instance = MagicMock()
            mock_safe_exporter.return_value = mock_safe_exporter_instance

            # Ensure periodic reader mock doesn't spawn real threads
            mock_periodic_reader_instance = MagicMock()
            mock_periodic_reader.return_value = mock_periodic_reader_instance

            # Ensure meter provider mock doesn't do real work
            mock_meter_provider_instance = MagicMock()
            mock_meter_provider.return_value = mock_meter_provider_instance

            yield {
                "metrics": mock_metrics,
                "resource": mock_resource,
                "meter_provider": mock_meter_provider,
                "periodic_reader": mock_periodic_reader,
                "safe_exporter": mock_safe_exporter,
                "trace": mock_trace,
                "span_exporter": mock_span_exporter,
                "tracer_provider": mock_tracer_provider,
                "span_processor": mock_span_processor,
            }

    def test_setup_metrics_defaults(self, mock_otel_deps):
        """Test setup with default arguments (metrics=True)."""
        service_name = "test-service"
        otlp_endpoint = "http://localhost:4318"

        setup_metrics(service_name, TelemetryConfig(), otlp_endpoint=otlp_endpoint)

        mock_otel_deps["resource"].create.assert_called_once()
        _, kwargs = mock_otel_deps["resource"].create.call_args
        assert kwargs["attributes"]["service.name"] == service_name

        mock_otel_deps["safe_exporter"].assert_called_once_with(
            endpoint=f"{otlp_endpoint}/v1/metrics",
            timeout=5,
            headers=None,
        )
        mock_otel_deps["metrics"].set_meter_provider.assert_called_once()

    def test_setup_metrics_identifies_deployment_environment(self, mock_otel_deps):
        setup_metrics(
            "test-service",
            TelemetryConfig(deployment_environment="demo"),
            enable_metrics=False,
        )

        _, kwargs = mock_otel_deps["resource"].create.call_args
        assert kwargs["attributes"]["deployment.environment.name"] == "demo"

    def test_setup_metrics_strips_deployment_environment_whitespace(self, mock_otel_deps):
        setup_metrics(
            "test-service",
            TelemetryConfig(deployment_environment="  demo  "),
            enable_metrics=False,
        )

        _, kwargs = mock_otel_deps["resource"].create.call_args
        assert kwargs["attributes"]["deployment.environment.name"] == "demo"

    def test_setup_metrics_omits_deployment_environment_when_blank_after_strip(self, mock_otel_deps):
        setup_metrics(
            "test-service",
            TelemetryConfig(deployment_environment="   "),
            enable_metrics=False,
        )

        _, kwargs = mock_otel_deps["resource"].create.call_args
        assert "deployment.environment.name" not in kwargs["attributes"]

    def test_setup_metrics_disabled(self, mock_otel_deps):
        """Test setup with metrics disabled."""
        setup_metrics("test-service", TelemetryConfig(), enable_metrics=False)

        mock_otel_deps["metrics"].set_meter_provider.assert_not_called()

    def test_workflow_bucket_view_only_matches_histograms(self, mock_otel_deps):
        setup_metrics("test-service", TelemetryConfig())

        views = mock_otel_deps["meter_provider"].call_args.kwargs["views"]
        workflow_view = views[0]
        assert workflow_view._instrument_type is Histogram

    def test_setup_metrics_gives_the_provider_the_metric_views(self, mock_otel_deps):
        setup_metrics("test-service", TelemetryConfig())

        views = mock_otel_deps["meter_provider"].call_args.kwargs["views"]
        assert views[1]._instrument_type is Histogram
        assert [view._instrument_name for view in views] == [
            "workflow_*",
            "mcp_proxy_sse_stream_seconds",
            "mcp_proxy_sse_first_byte_seconds",
            "*duration*",
        ]

    def test_setup_prometheus_enabled(self, mock_otel_deps):
        """Test that Prometheus reader is added when env var is set."""
        with (
            patch("opentelemetry.exporter.prometheus.PrometheusMetricReader") as _mock_prom_reader,
            patch("prometheus_client.start_http_server") as mock_start_server,
        ):
            # Suppress unused variable warning - we just need to mock it
            _ = _mock_prom_reader

            setup_metrics("test-service", TelemetryConfig(otel_prometheus_enabled=True))

            mock_start_server.assert_called_once_with(port=9464, addr="0.0.0.0")

            mock_otel_deps["meter_provider"].assert_called_once()

    def test_setup_no_endpoint_env_fallback(self, mock_otel_deps):
        """Test that it falls back to env var if no endpoint provided."""
        env_endpoint = "http://env-collector:4318"
        setup_metrics("test-service", TelemetryConfig(otel_exporter_otlp_endpoint=env_endpoint), otlp_endpoint=None)
        mock_otel_deps["safe_exporter"].assert_called_with(
            endpoint=f"{env_endpoint}/v1/metrics",
            timeout=5,
            headers=None,
        )

    def test_setup_metrics_passes_gateway_bearer_token(self, mock_otel_deps):
        config = TelemetryConfig(otel_gateway_token="secret-token")

        setup_metrics("test-service", config, otlp_endpoint="http://collector:4318")

        mock_otel_deps["safe_exporter"].assert_called_once_with(
            endpoint="http://collector:4318/v1/metrics",
            timeout=5,
            headers={"Authorization": "Bearer secret-token"},
        )

    def test_setup_handles_initialization_failure(self, mock_otel_deps):
        """Test that initialization failure is caught and logged."""
        mock_otel_deps["meter_provider"].side_effect = Exception("Init Failed")

        # Should not raise - errors are suppressed
        setup_metrics("test-service", TelemetryConfig(), enable_metrics=True)

        # set_meter_provider should not be called since MeterProvider failed
        mock_otel_deps["metrics"].set_meter_provider.assert_not_called()


@pytest.mark.unit
@pytest.mark.telemetry
class TestSafeOTLPMetricExporter:
    """Test suite for SafeOTLPMetricExporter wrapper."""

    def test_safe_exporter_suppresses_export_errors(self):
        """Test that export errors are suppressed."""
        from registry_pkgs.telemetry import SafeOTLPMetricExporter

        with patch("opentelemetry.exporter.otlp.proto.http.metric_exporter.OTLPMetricExporter") as mock_exporter_class:
            mock_exporter = MagicMock()
            mock_exporter.export.side_effect = Exception("Export failed")
            mock_exporter_class.return_value = mock_exporter

            safe_exporter = SafeOTLPMetricExporter(endpoint="http://localhost:4318/v1/metrics")

            # Should not raise
            result = safe_exporter.export(MagicMock())
            assert result is None

    def test_safe_exporter_returns_value_on_success(self):
        """Test that export returns value when successful."""
        from registry_pkgs.telemetry import SafeOTLPMetricExporter

        with patch("opentelemetry.exporter.otlp.proto.http.metric_exporter.OTLPMetricExporter") as mock_exporter_class:
            mock_exporter = MagicMock()
            mock_exporter.export.return_value = "success"
            mock_exporter_class.return_value = mock_exporter

            safe_exporter = SafeOTLPMetricExporter(endpoint="http://localhost:4318/v1/metrics")

            result = safe_exporter.export(MagicMock())
            assert result == "success"

    def test_safe_exporter_handles_creation_failure(self):
        """Test that exporter creation failure is handled gracefully."""
        from registry_pkgs.telemetry import SafeOTLPMetricExporter

        with patch("opentelemetry.exporter.otlp.proto.http.metric_exporter.OTLPMetricExporter") as mock_exporter_class:
            mock_exporter_class.side_effect = Exception("Connection refused")

            safe_exporter = SafeOTLPMetricExporter(endpoint="http://localhost:4318/v1/metrics")

            # Should not raise, and export should be a no-op
            result = safe_exporter.export(MagicMock())
            assert result is None

    def test_safe_exporter_shutdown_suppresses_errors(self):
        """Test that shutdown errors are suppressed."""
        from registry_pkgs.telemetry import SafeOTLPMetricExporter

        with patch("opentelemetry.exporter.otlp.proto.http.metric_exporter.OTLPMetricExporter") as mock_exporter_class:
            mock_exporter = MagicMock()
            mock_exporter.shutdown.side_effect = Exception("Shutdown failed")
            mock_exporter_class.return_value = mock_exporter

            safe_exporter = SafeOTLPMetricExporter(endpoint="http://localhost:4318/v1/metrics")

            # Should not raise
            safe_exporter.shutdown()


@pytest.mark.unit
@pytest.mark.telemetry
class TestShutdownTelemetry:
    """Test suite for shutdown_telemetry function."""

    def test_shutdown_telemetry_calls_provider_shutdown(self):
        """Test that shutdown calls the meter provider's shutdown method."""
        with patch("registry_pkgs.telemetry.metrics.get_meter_provider") as mock_get_provider:
            mock_provider = MagicMock()
            mock_get_provider.return_value = mock_provider

            shutdown_telemetry()

            mock_provider.shutdown.assert_called_once_with(timeout_millis=1000)

    def test_shutdown_telemetry_handles_missing_shutdown(self):
        """Test that shutdown handles providers without shutdown method."""
        with patch("registry_pkgs.telemetry.metrics.get_meter_provider") as mock_get_provider:
            mock_provider = MagicMock(spec=[])  # No shutdown method
            mock_get_provider.return_value = mock_provider

            # Should not raise
            shutdown_telemetry()

    def test_shutdown_telemetry_suppresses_errors(self):
        """Test that shutdown errors are suppressed."""
        with patch("registry_pkgs.telemetry.metrics.get_meter_provider") as mock_get_provider:
            mock_provider = MagicMock()
            mock_provider.shutdown.side_effect = Exception("Shutdown error")
            mock_get_provider.return_value = mock_provider

            # Should not raise
            shutdown_telemetry()

    def test_shutdown_telemetry_shuts_down_trace_provider(self):
        mock_tracer_provider = MagicMock(spec=TracerProvider)
        with (
            patch("registry_pkgs.telemetry.trace.get_tracer_provider", return_value=mock_tracer_provider),
            patch("registry_pkgs.telemetry.metrics.get_meter_provider") as mock_get_provider,
        ):
            shutdown_telemetry()

        mock_tracer_provider.shutdown.assert_called_once_with()
        mock_get_provider.return_value.shutdown.assert_called_once_with(timeout_millis=1000)

    def test_shutdown_telemetry_logs_tracer_shutdown_failure(self, caplog):
        """Test that tracer shutdown errors are suppressed but still logged (unlike metrics, this used to be silent)."""
        mock_tracer_provider = MagicMock(spec=TracerProvider)
        mock_tracer_provider.shutdown.side_effect = Exception("tracer shutdown error")
        with (
            patch("registry_pkgs.telemetry.trace.get_tracer_provider", return_value=mock_tracer_provider),
            patch("registry_pkgs.telemetry.metrics.get_meter_provider"),
        ):
            # Should not raise
            shutdown_telemetry()

        assert "Failed to shutdown tracer" in caplog.text


@pytest.mark.unit
@pytest.mark.telemetry
class TestSetupTracing:
    """Test suite for setup_tracing"""

    @pytest.fixture(autouse=True)
    def reset_otel_trace_state(self):
        yield
        try:
            provider = trace.get_tracer_provider()
            if isinstance(provider, TracerProvider):
                provider.shutdown()
        except Exception as e:
            print(f"e: {e}")
        try:
            from openinference.instrumentation.agno import AgnoInstrumentor

            instrumentor = AgnoInstrumentor()
            if instrumentor.is_instrumented_by_opentelemetry:
                instrumentor.uninstrument()
        except Exception as e:
            print(f"e: {e}")

    def test_setup_tracing_installs_tracer_provider(self):
        """After setup_tracing(), global TracerProvider is a real TracerProvider."""
        from opentelemetry.sdk.trace import TracerProvider

        mock_instrumentor_type = MagicMock()
        mock_instrumentor_type.return_value.is_instrumented_by_opentelemetry = False
        mock_trace_config_type = MagicMock()
        with (
            patch("opentelemetry.trace.get_tracer_provider", return_value=MagicMock()),
            patch("opentelemetry.trace.set_tracer_provider") as mock_set,
            patch("registry_pkgs.telemetry.ensure_langfuse_trace_attribute_processor") as mock_ensure_processor,
            patch(
                "registry_pkgs.telemetry._load_agno_instrumentation",
                return_value=(mock_instrumentor_type, mock_trace_config_type),
            ),
            patch("registry_pkgs.telemetry.OTLPSpanExporter"),
            patch("registry_pkgs.telemetry.BatchSpanProcessor"),
        ):
            setup_tracing("test-service", TelemetryConfig(), otlp_endpoint="http://localhost:4318")

            mock_set.assert_called_once()
            tp_arg = mock_set.call_args[0][0]
            assert isinstance(tp_arg, TracerProvider)
            mock_ensure_processor.assert_called_once_with(tp_arg)
            mock_instrumentor_type.return_value.instrument.assert_called_once()
            _, instrument_kwargs = mock_instrumentor_type.return_value.instrument.call_args
            assert instrument_kwargs["tracer_provider"] is tp_arg
            assert instrument_kwargs["config"] is mock_trace_config_type.return_value
            mock_trace_config_type.assert_called_once_with(
                hide_inputs=True,
                hide_outputs=True,
                hide_llm_tools=True,
                hide_llm_invocation_parameters=True,
            )

    def test_setup_tracing_is_idempotent(self):
        """Second call is a no-op when already instrumented and TracerProvider already set."""
        from opentelemetry.sdk.trace import TracerProvider

        existing_provider = TracerProvider()
        mock_instrumentor_type = MagicMock()
        mock_instrumentor_type.return_value.is_instrumented_by_opentelemetry = True
        with (
            patch("opentelemetry.trace.get_tracer_provider", return_value=existing_provider),
            patch("opentelemetry.trace.set_tracer_provider") as mock_set,
            patch(
                "registry_pkgs.telemetry._load_agno_instrumentation",
                return_value=(mock_instrumentor_type, MagicMock()),
            ),
            patch("registry_pkgs.telemetry.OTLPSpanExporter"),
            patch("registry_pkgs.telemetry.BatchSpanProcessor"),
        ):
            setup_tracing("test-service", TelemetryConfig())

            mock_set.assert_not_called()
            mock_instrumentor_type.return_value.instrument.assert_not_called()

        existing_provider.shutdown()

    def test_setup_tracing_graceful_without_openinference(self):
        """When openinference not installed, logs warning and returns."""
        with (
            patch("registry_pkgs.telemetry._load_agno_instrumentation", side_effect=ImportError("missing")),
            patch("opentelemetry.trace.set_tracer_provider") as mock_set,
        ):
            setup_tracing("test-service", TelemetryConfig())
            mock_set.assert_not_called()

    def test_setup_tracing_configures_outbound_environment_before_instrumentation(self):
        """A2A propagation remains configured even if optional instrumentation is unavailable."""
        with (
            patch("registry_pkgs.telemetry._trace_environment", None),
            patch("registry_pkgs.telemetry._load_agno_instrumentation", side_effect=ImportError("missing")),
        ):
            setup_tracing(
                "test-service",
                TelemetryConfig(deployment_environment="demo"),
            )
            assert get_trace_environment() == "demo"

    def test_setup_tracing_normalizes_deployment_environment_like_setup_metrics(self):
        """setup_tracing()'s outbound environment matches _build_resource()'s normalization."""
        with (
            patch("registry_pkgs.telemetry._trace_environment", None),
            patch("registry_pkgs.telemetry._load_agno_instrumentation", side_effect=ImportError("missing")),
        ):
            setup_tracing(
                "test-service",
                TelemetryConfig(deployment_environment="  demo  "),
            )
            assert get_trace_environment() == "demo"

        with (
            patch("registry_pkgs.telemetry._trace_environment", None),
            patch("registry_pkgs.telemetry._load_agno_instrumentation", side_effect=ImportError("missing")),
        ):
            setup_tracing(
                "test-service",
                TelemetryConfig(deployment_environment="   "),
            )
            assert get_trace_environment() is None

    def test_setup_tracing_uses_same_resource_as_metrics(self):
        """setup_tracing() uses _build_resource() with same args pattern as setup_metrics()."""
        with (
            patch("registry_pkgs.telemetry._build_resource") as mock_build,
            patch("opentelemetry.trace.get_tracer_provider", return_value=MagicMock()),
            patch("opentelemetry.trace.set_tracer_provider"),
            patch("registry_pkgs.telemetry._load_agno_instrumentation", return_value=(MagicMock(), MagicMock())),
            patch("registry_pkgs.telemetry.OTLPSpanExporter"),
            patch("registry_pkgs.telemetry.BatchSpanProcessor"),
        ):
            mock_build.return_value = MagicMock()
            config = TelemetryConfig(build_version="v1.2.3")
            setup_tracing("my-service", config)

            mock_build.assert_called_once_with("my-service", config)
