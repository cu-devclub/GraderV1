"""OpenTelemetry tracing, only active when OTEL_ENABLED=true.

When disabled nothing from opentelemetry is imported, so there is no exporter,
no background thread and nothing that could try to reach the collector.
"""
import logging
import os

log = logging.getLogger(__name__)

_enabled = False


def is_enabled():
    return os.environ.get("OTEL_ENABLED", "false").strip().lower() == "true"


def _sample_ratio():
    try:
        return min(max(float(os.environ.get("OTEL_SAMPLE_RATIO") or 1.0), 0.0), 1.0)
    except ValueError:
        return 1.0


def init_tracing(app):
    """Set up export and instrument Flask, requests and PyMySQL. Never raises."""
    global _enabled
    if _enabled or not is_enabled():
        return
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.instrumentation.flask import FlaskInstrumentor
        from opentelemetry.instrumentation.pymysql import PyMySQLInstrumentor
        from opentelemetry.instrumentation.requests import RequestsInstrumentor
        from opentelemetry.propagate import set_global_textmap
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        # Resource.create also merges OTEL_RESOURCE_ATTRIBUTES
        provider = TracerProvider(
            resource=Resource.create(
                {"service.name": os.environ.get("OTEL_SERVICE_NAME") or "grader-backend"}),
            sampler=ParentBased(TraceIdRatioBased(_sample_ratio())),
        )
        # the endpoint comes from OTEL_EXPORTER_OTLP_ENDPOINT, export is asynchronous
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)
        # no baggage: nothing uses it and the backend is reachable by the public
        set_global_textmap(TraceContextTextMapPropagator())

        FlaskInstrumentor().instrument_app(app)
        RequestsInstrumentor().instrument()
        PyMySQLInstrumentor().instrument()
        _enabled = True
    except Exception as e:
        log.warning("tracing not started: %s", type(e).__name__)


def inject_traceparent(message):
    """The message plus the current W3C traceparent, or unchanged if there is none."""
    if not _enabled:
        return message
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    carrier = {}
    TraceContextTextMapPropagator().inject(carrier)
    if "traceparent" not in carrier:
        return message
    return {**message, "traceparent": carrier["traceparent"]}
