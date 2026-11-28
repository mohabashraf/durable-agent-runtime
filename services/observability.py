"""Metrics shared by the fake services (FR10, D25)."""

from fastapi import Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest

FAKE_REQUESTS = Counter(
    "fake_requests_total", "Requests to a fake service", ["service", "outcome"]
)
FAULTS = Counter(
    "faults_injected_total",
    "Faults a fake service injected",
    ["service", "fault"],
)


def metrics_response() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
