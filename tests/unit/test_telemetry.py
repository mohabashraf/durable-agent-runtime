"""Trace context helpers (D25)."""

import pytest
from opentelemetry import trace

from app.telemetry import (
    context_from,
    current_carrier,
    setup_tracing,
    trace_id,
)

pytestmark = pytest.mark.unit


def test_carrier_holds_the_current_trace_as_traceparent(spans):
    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("request") as span:
        carrier = current_carrier()

    assert carrier["traceparent"].split("-")[1] == trace_id(span)


def test_a_stored_carrier_continues_the_same_trace(spans):
    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("api") as api_span:
        carrier = current_carrier()
    with tracer.start_as_current_span(
        "worker", context=context_from(carrier)
    ) as worker_span:
        pass

    assert trace_id(worker_span) == trace_id(api_span)
    assert worker_span.parent.span_id == api_span.get_span_context().span_id


def test_no_carrier_starts_a_fresh_trace(spans):
    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("x", context=context_from(None)) as span:
        assert span.parent is None


def test_without_an_endpoint_tracing_is_not_configured():
    assert setup_tracing("api", endpoint="") is None


def test_with_an_endpoint_a_provider_exporting_to_it_is_built():
    provider = setup_tracing(
        "api", endpoint="http://tempo:4318", install=False
    )

    assert provider.resource.attributes["service.name"] == "api"
    provider.shutdown()


def test_installing_a_second_provider_is_refused_but_harmless(spans):
    # OpenTelemetry allows one global provider per process; the tests'
    # in-memory one stays in charge, so spans are still captured.
    provider = setup_tracing("api", endpoint="http://tempo:4318")
    with trace.get_tracer("test").start_as_current_span("still-captured"):
        pass

    assert provider is not None
    assert [s.name for s in spans.get_finished_spans()] == ["still-captured"]
    provider.shutdown()


def test_exemplar_carries_the_current_trace_id(spans):
    from app.telemetry import exemplar

    with trace.get_tracer("test").start_as_current_span("x") as span:
        inside = exemplar()

    assert inside == {"trace_id": trace_id(span)}
    assert exemplar() is None  # no span, no exemplar
