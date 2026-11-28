"""Structured JSON logs that join traces (FR10, D25)."""

import io
import json
import logging

import pytest
from opentelemetry import trace

from app.logs import JsonFormatter, configure_logging, run_context

pytestmark = pytest.mark.unit


def capture(service="worker"):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(service))
    logger = logging.getLogger(f"test.{service}")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger, stream


def lines(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_a_log_line_is_one_json_object_with_the_basics():
    logger, stream = capture("api")

    logger.info("message received", extra={"conversation_id": "c1"})

    [entry] = lines(stream)
    assert entry["message"] == "message received"
    assert entry["level"] == "info"
    assert entry["service"] == "api"
    assert entry["logger"] == "test.api"
    assert entry["conversation_id"] == "c1"
    assert entry["ts"].endswith("+00:00")


def test_inside_a_span_the_line_carries_trace_and_span_ids(spans):
    logger, stream = capture()

    with trace.get_tracer("t").start_as_current_span("x") as span:
        logger.info("inside")
    logger.info("outside")

    inside, outside = lines(stream)
    context = span.get_span_context()
    assert inside["trace_id"] == format(context.trace_id, "032x")
    assert inside["span_id"] == format(context.span_id, "016x")
    assert "trace_id" not in outside


def test_the_current_run_id_is_added_automatically():
    logger, stream = capture()

    with run_context("run-42"):
        logger.info("step")
    logger.info("no run")

    with_run, without = lines(stream)
    assert with_run["run_id"] == "run-42"
    assert "run_id" not in without


def test_exceptions_are_kept_in_the_line():
    logger, stream = capture()

    try:
        raise ValueError("boom")
    except ValueError:
        logger.exception("failed")

    [entry] = lines(stream)
    assert entry["level"] == "error"
    assert "ValueError: boom" in entry["error"]


def test_configure_logging_installs_one_json_handler_on_root():
    configure_logging("worker")
    configure_logging("worker")  # idempotent

    json_handlers = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h.formatter, JsonFormatter)
    ]
    assert len(json_handlers) == 1
    assert logging.getLogger().level == logging.INFO
    logging.getLogger().removeHandler(json_handlers[0])


def test_http_client_chatter_is_kept_out_of_the_logs():
    configure_logging("worker")

    assert logging.getLogger("httpx").level == logging.WARNING
    for handler in list(logging.getLogger().handlers):
        if isinstance(handler.formatter, JsonFormatter):
            logging.getLogger().removeHandler(handler)
