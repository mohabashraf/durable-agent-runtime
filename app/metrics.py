"""Prometheus metrics for the api and the workers (FR10, D25)."""

from prometheus_client import Counter, Gauge, Histogram

# Latency buckets from 5 ms to 10 min: LLM calls, payments and whole
# runs (which may wait for a human) share them.
_SECONDS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1,
    2.5,
    5,
    10,
    30,
    60,
    120,
    300,
    600,
)

# --- api -------------------------------------------------------------------
HTTP_REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests",
    ["service", "route", "method", "status"],
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["service", "route", "method"],
    buckets=_SECONDS,
)
MESSAGES_RECEIVED = Counter(
    "messages_received_total", "Customer messages", ["duplicate"]
)
RUNS_CREATED = Counter("runs_created_total", "Runs created")
RUNS_BY_STATUS = Gauge("runs_by_status", "Runs per status", ["status"])
APPROVALS_PENDING = Gauge("approvals_pending", "Refunds awaiting a human")

# --- worker ----------------------------------------------------------------
RUNS_CLAIMED = Counter("runs_claimed_total", "Runs claimed", ["resumed"])
LEASES_LOST = Counter("leases_lost_total", "Runs taken over from this worker")
ACTIVE_RUNS = Gauge("worker_active_runs", "Runs this worker is driving")
RUNS_FINISHED = Counter("runs_finished_total", "Runs ended", ["status"])
RUN_DURATION = Histogram(
    "run_duration_seconds",
    "From run creation to completion, failure or parking",
    ["status"],
    buckets=_SECONDS,
)
LLM_DURATION = Histogram(
    "llm_call_duration_seconds", "LLM calls", ["outcome"], buckets=_SECONDS
)
LLM_TTFT = Histogram(
    "llm_time_to_first_token_seconds",
    "From LLM request to first streamed token",
    buckets=_SECONDS,
)
LLM_RETRIES = Counter("llm_retries_total", "LLM attempts retried")
TOOL_CALLS = Counter("tool_calls_total", "Tool calls", ["tool", "outcome"])
TOOL_DURATION = Histogram(
    "tool_duration_seconds", "Tool calls", ["tool"], buckets=_SECONDS
)
REFUNDS = Counter("refunds_total", "Refund decisions and results", ["outcome"])
PAYMENT_DURATION = Histogram(
    "payment_call_duration_seconds",
    "Calls to the payment provider",
    ["outcome"],
    buckets=_SECONDS,
)
SUPERSEDED = Counter(
    "decisions_superseded_total", "Decisions overtaken by a new message"
)
STREAM_ERRORS = Counter(
    "stream_publish_errors_total", "Reply stream events lost to Redis errors"
)


def _preset() -> None:
    """Create every known label combination at 0 at process start.

    A counter first seen at 4 has no earlier sample, so rate() and
    increase() can't count it; zero-valued series fix that.
    """
    for resumed in ("true", "false"):
        RUNS_CLAIMED.labels(resumed)
    for status in ("completed", "failed", "waiting_approval"):
        RUNS_FINISHED.labels(status)
        RUN_DURATION.labels(status)
    for outcome in ("text", "tool_call", "unavailable"):
        LLM_DURATION.labels(outcome)
    for tool in ("lookup_order", "book_appointment"):
        TOOL_DURATION.labels(tool)
        for outcome in ("ok", "error", "rejected"):
            TOOL_CALLS.labels(tool, outcome)
    for outcome in (
        "issued",
        "parked",
        "rejected_by_policy",
        "rejected_by_human",
        "released",
    ):
        REFUNDS.labels(outcome)
    for outcome in ("ok", "rejected", "unavailable"):
        PAYMENT_DURATION.labels(outcome)
    for duplicate in ("true", "false"):
        MESSAGES_RECEIVED.labels(duplicate)


_preset()
