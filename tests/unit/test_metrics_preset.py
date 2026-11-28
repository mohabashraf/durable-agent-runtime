"""Known label combinations exist at 0 from process start (FR10).

Prometheus can't compute rate()/increase() for a series whose first
sample is already 4, so a counter born on first use reads as 0 on the
dashboard. Checked in a fresh process: this test session's own
counters would hide the bug.
"""

import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit

FRESH = """
import app.metrics, services.observability
from services.observability import preset_faults
preset_faults("fake-payments", ["before_commit"])
from prometheus_client import generate_latest
print(generate_latest().decode())
"""


def test_every_known_series_is_exported_at_zero_in_a_fresh_process():
    text = subprocess.run(
        [sys.executable, "-c", FRESH],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    for series in (
        'refunds_total{outcome="issued"} 0.0',
        'refunds_total{outcome="rejected_by_human"} 0.0',
        'runs_finished_total{status="failed"} 0.0',
        'runs_claimed_total{resumed="true"} 0.0',
        'llm_call_duration_seconds_count{outcome="unavailable"} 0.0',
        'tool_calls_total{outcome="error",tool="lookup_order"} 0.0',
        'payment_call_duration_seconds_count{outcome="rejected"} 0.0',
        'run_duration_seconds_count{status="completed"} 0.0',
        'messages_received_total{duplicate="true"} 0.0',
        'faults_injected_total{fault="before_commit",'
        'service="fake-payments"} 0.0',
    ):
        assert series in text, series
