"""Structured JSON logs that join traces (FR10, D25).

Each line is one JSON object with the service, level and message, any
``extra`` fields, and, when emitted inside a span, the ``trace_id`` and
``span_id``. While a worker drives a run, ``run_id`` is added too. Alloy
ships stdout to Loki; Grafana links a line's trace_id to Tempo.
"""

import contextlib
import contextvars
import json
import logging
import sys
from datetime import UTC, datetime

from opentelemetry import trace

_RUN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "run_id", default=None
)
_STANDARD = set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
    "taskName",
}


@contextlib.contextmanager
def run_context(run_id: str):
    """Every log line inside carries this run id."""
    token = _RUN_ID.set(run_id)
    try:
        yield
    finally:
        _RUN_ID.reset(token)


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname.lower(),
            "service": self.service,
            "logger": record.name,
            "message": record.getMessage(),
        }
        context = trace.get_current_span().get_span_context()
        if context.is_valid:
            entry["trace_id"] = format(context.trace_id, "032x")
            entry["span_id"] = format(context.span_id, "016x")
        if _RUN_ID.get():
            entry["run_id"] = _RUN_ID.get()
        entry.update(
            {k: v for k, v in vars(record).items() if k not in _STANDARD}
        )
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging(service: str, level: int = logging.INFO) -> None:
    """One JSON handler on stdout for the whole process (idempotent)."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler.formatter, JsonFormatter):
            root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    root.addHandler(handler)
    root.setLevel(level)
    # Every outgoing request would log a line; our spans and "llm call" /
    # "payment" lines already say it with more context.
    logging.getLogger("httpx").setLevel(logging.WARNING)
