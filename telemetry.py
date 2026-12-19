"""One isolated span buffer per request, with optional local OTLP/HTTP export."""

import os
from contextlib import contextmanager
from urllib.parse import urlsplit

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


def collector_url():
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    if not endpoint:
        base = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
        endpoint = base.rstrip("/") + "/v1/traces"
    url = urlsplit(endpoint)
    if (url.scheme != "http" or url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or url.username is not None or url.query or url.fragment):
        raise ValueError("Expected a local HTTP collector endpoint")
    return endpoint


@contextmanager
def capture(otlp):
    memory = InMemorySpanExporter()
    provider = TracerProvider(
        resource=Resource({"service.name": "inventory-timeout-tracing"}),
        sampler=ALWAYS_ON,
        shutdown_on_exit=False,
    )
    provider.add_span_processor(SimpleSpanProcessor(memory))
    try:
        yield provider.get_tracer("store_support"), memory
    finally:
        try:
            if otlp:
                exporter = OTLPSpanExporter(endpoint=collector_url(), timeout=4)
                try:
                    result = exporter.export(memory.get_finished_spans())
                    if result != SpanExportResult.SUCCESS:
                        raise RuntimeError("Trace export failed. Check the local OTLP collector.")
                finally:
                    exporter.shutdown()
        finally:
            provider.shutdown()


def summarize(memory):
    # The root and its first tool can start on the same clock tick.
    spans = sorted(memory.get_finished_spans(), key=lambda s: (s.parent is not None, s.start_time))
    if not spans:
        raise RuntimeError("No spans recorded. Check OTEL_SDK_DISABLED.")
    return {
        "trace_id": f"{spans[0].context.trace_id:032x}",
        "status": spans[0].status.status_code.name,
        "spans": [{
            "name": span.name,
            "id": f"{span.context.span_id:016x}",
            "parent": f"{span.parent.span_id:016x}" if span.parent else None,
            "duration_ms": round((span.end_time - span.start_time) / 1e6, 2),
            "status": span.status.status_code.name,
            "result": span.attributes.get("output.value"),
        } for span in spans],
    }
