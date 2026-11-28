"""Metrics shared by the fake services (FR10, D25)."""

from fastapi import Request, Response
from prometheus_client import REGISTRY, Counter
from prometheus_client.exposition import choose_encoder

FAKE_REQUESTS = Counter(
    "fake_requests_total", "Requests to a fake service", ["service", "outcome"]
)
FAULTS = Counter(
    "faults_injected_total",
    "Faults a fake service injected",
    ["service", "fault"],
)


def metrics_response(request: Request) -> Response:
    encoder, content_type = choose_encoder(request.headers.get("accept", ""))
    return Response(encoder(REGISTRY), media_type=content_type)


def preset_faults(service: str, faults) -> None:
    """Zero-valued fault series, so rates work from the first fault."""
    for fault in faults:
        FAULTS.labels(service, fault)
