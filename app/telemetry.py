"""Tracing set-up and W3C trace-context helpers (D25).

Spans are written by hand where the design has steps (request, run, LLM
call, policy, tool, payment, reply). The context of the request that
created a run is stored on the run, so any worker that claims it, even
after a crash, continues the same trace.
"""

from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
    OTLPSpanExporter,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

tracer = trace.get_tracer("agent-runtime")


def setup_tracing(
    service_name: str, endpoint: str, install: bool = True
) -> TracerProvider | None:
    """Export spans over OTLP/HTTP to ``endpoint`` (e.g. Tempo)."""
    if not endpoint:
        return None
    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name})
    )
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces"))
    )
    if install:
        trace.set_tracer_provider(provider)
    return provider


def current_carrier() -> dict:
    """The current trace context as headers (``traceparent``)."""
    carrier: dict = {}
    propagate.inject(carrier)
    return carrier


def context_from(carrier: dict | None) -> Context:
    """A context continuing the trace in ``carrier`` (or a fresh one)."""
    return propagate.extract(carrier or {})


def trace_id(span=None) -> str:
    span = span or trace.get_current_span()
    return format(span.get_span_context().trace_id, "032x")


def exemplar() -> dict | None:
    """Link a metric sample to the current trace (Grafana exemplars)."""
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None
    return {"trace_id": format(context.trace_id, "032x")}
