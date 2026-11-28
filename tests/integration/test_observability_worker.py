"""Worker traces and metrics, and provider-side spans (FR10, D25)."""

import dataclasses

import pytest
from opentelemetry import trace
from prometheus_client import REGISTRY

from app.telemetry import current_carrier
from app.telemetry import trace_id as hex_trace_id
from app.worker.main import Worker
from tests.integration.agent_env import (
    SimulatedCrashError,
    add_step,
    claim,
    expire,
    start_run,
    tool_call,
)
from tests.integration.test_checkpoints import (
    customer_says,
    looked_up_and_decided,
)

pytestmark = pytest.mark.integration


def sample(name, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


class Delta:
    """Prometheus samples before/after a block."""

    def __init__(self, *keys):
        self.keys = keys

    def __enter__(self):
        self.before = {k: sample(k[0], **dict(k[1])) for k in self.keys}
        return self

    def __exit__(self, *exc):
        self.after = {k: sample(k[0], **dict(k[1])) for k in self.keys}

    def __getitem__(self, key):
        return self.after[key] - self.before[key]


def key(name, **labels):
    return (name, tuple(sorted(labels.items())))


async def traced_run(pool, text):
    """A run created inside an 'api' span, like the real API does."""
    run_id, conversation_id = await start_run(pool, text)
    with trace.get_tracer("test").start_as_current_span("api") as api_span:
        await pool.execute(
            "UPDATE runs SET trace_context = $1 WHERE id = $2",
            current_carrier(),
            run_id,
        )
    return run_id, conversation_id, api_span


def by_trace(spans, trace_id):
    return [
        s
        for s in spans.get_finished_spans()
        if format(s.context.trace_id, "032x") == trace_id
    ]


async def test_t81_one_trace_spans_the_whole_refund_run(env, spans):
    run_id, _, api_span = await traced_run(env.pool, "Refund order #1001")

    await env.loop().drive(await claim(env.pool, run_id))

    trace_spans = by_trace(spans, hex_trace_id(api_span))
    names = [s.name for s in trace_spans]
    [run_span] = [s for s in trace_spans if s.name == "run"]
    assert run_span.parent.span_id == api_span.get_span_context().span_id
    assert run_span.attributes["run.id"] == str(run_id)
    assert run_span.attributes["run.epoch"] == 1
    for expected in (
        "llm.call",
        "policy.evaluate",
        "tool.lookup_order",
        "payment.refund",
        "reply.save",
    ):
        assert expected in names, f"missing span {expected}"
    llm_calls = [s for s in trace_spans if s.name == "llm.call"]
    assert len(llm_calls) == 3
    assert all(s.parent.span_id == run_span.context.span_id for s in llm_calls)
    payment = next(s for s in trace_spans if s.name == "payment.refund")
    assert payment.attributes["payment.idempotency_key"] == f"{run_id}:4"
    assert payment.attributes["payment.outcome"] == "ok"
    policy = [s for s in trace_spans if s.name == "policy.evaluate"]
    assert {s.attributes["policy.decision"] for s in policy} == {"allowed"}


async def test_t82_a_resumed_run_continues_the_same_trace(env, spans):
    run_id, _, api_span = await traced_run(env.pool, "Refund order #1001")

    def crash():
        raise SimulatedCrashError

    with pytest.raises(SimulatedCrashError):
        await env.loop(crash=crash).drive(await claim(env.pool, run_id))
    await expire(env.pool, run_id)
    await env.loop().drive(await claim(env.pool, run_id, worker="w2"))

    runs = [
        s for s in by_trace(spans, hex_trace_id(api_span)) if s.name == "run"
    ]
    assert sorted(s.attributes["run.epoch"] for s in runs) == [1, 2]
    crashed = next(s for s in runs if s.attributes["run.epoch"] == 1)
    assert not crashed.status.is_ok  # the crash is visible in the trace


async def test_t83_provider_side_spans_join_the_trace(env, spans):
    run_id, _, api_span = await traced_run(env.pool, "Refund order #1001")

    await env.loop().drive(await claim(env.pool, run_id))

    trace_spans = by_trace(spans, hex_trace_id(api_span))
    by_id = {s.context.span_id: s for s in trace_spans}
    llm_server = [
        s for s in trace_spans if s.name == "fake-llm chat.completions"
    ]
    pay_server = [s for s in trace_spans if s.name == "fake-payments refund"]
    assert len(llm_server) == 3
    assert len(pay_server) == 1
    assert all(by_id[s.parent.span_id].name == "llm.call" for s in llm_server)
    assert by_id[pay_server[0].parent.span_id].name == "payment.refund"


async def test_t84_run_metrics_move_for_a_refund(env):
    keys = [
        key("runs_finished_total", status="completed"),
        key("run_duration_seconds_count", status="completed"),
        key("llm_call_duration_seconds_count", outcome="tool_call"),
        key("llm_call_duration_seconds_count", outcome="text"),
        key("llm_time_to_first_token_seconds_count"),
        key("tool_calls_total", tool="lookup_order", outcome="ok"),
        key("tool_duration_seconds_count", tool="lookup_order"),
        key("refunds_total", outcome="issued"),
        key("payment_call_duration_seconds_count", outcome="ok"),
    ]
    run_id, _ = await start_run(env.pool, "Refund order #1001")
    with Delta(*keys) as delta:
        await env.loop().drive(await claim(env.pool, run_id))

    for k in keys:
        assert delta[k] >= 1, k


async def test_t84_refund_outcomes_are_counted(env):
    parked = key("refunds_total", outcome="parked")
    finished_parked = key("runs_finished_total", status="waiting_approval")
    rejected = key("refunds_total", outcome="rejected_by_policy")
    with Delta(parked, finished_parked, rejected) as delta:
        run_id, _ = await start_run(env.pool, "Refund order #2002")
        await env.loop().drive(await claim(env.pool, run_id))
        other, _ = await start_run(env.pool, "hi")
        await add_step(
            env.pool,
            other,
            1,
            "llm",
            "completed",
            {},
            tool_call("c1", "issue_refund", order_id="1001", amount=100),
        )
        await env.loop().drive(await claim(env.pool, other))

    assert delta[parked] == 1
    assert delta[finished_parked] == 1
    assert delta[rejected] == 1


async def test_t84_superseded_decisions_are_counted(env):
    superseded = key("decisions_superseded_total")
    with Delta(superseded) as delta:
        run_id, conversation_id = await looked_up_and_decided(
            env.pool,
            tool_call("c2", "issue_refund", order_id="1001", amount=8000),
        )
        await customer_says(env.pool, conversation_id, "never mind")
        await env.loop().drive(await claim(env.pool, run_id))

    assert delta[superseded] == 1


async def test_t84_failed_runs_and_llm_retries_are_counted(env):
    failed = key("runs_finished_total", status="failed")
    retries = key("llm_retries_total")
    unavailable = key("llm_call_duration_seconds_count", outcome="unavailable")
    env.llm_transport.fail_after = 0
    with Delta(failed, retries, unavailable) as delta:
        run_id, _ = await start_run(env.pool, "hello")
        await env.loop().drive(await claim(env.pool, run_id))

    assert delta[failed] == 1
    assert delta[retries] == 2  # 3 attempts, 2 retries
    assert delta[unavailable] == 1


async def test_t84_worker_counts_claims_resumes_and_lost_leases(env):
    from app.config import Settings
    from tests.integration.test_worker import BlockingDriver, settle

    fresh = key("runs_claimed_total", resumed="false")
    resumed = key("runs_claimed_total", resumed="true")
    lost = key("leases_lost_total")
    run_id, _ = await start_run(env.pool, "hello")
    settings = dataclasses.replace(Settings(), worker_slots=2)
    with Delta(fresh, resumed, lost) as delta:
        first = Worker(env.pool, settings, BlockingDriver(), "w1")
        await first.claim_once()
        await settle()
        await expire(env.pool, run_id)
        second = Worker(env.pool, settings, BlockingDriver(), "w2")
        await second.claim_once()
        await first.heartbeat_once()
        await settle()
        await second.shutdown()
        await first.shutdown()

    assert (delta[fresh], delta[resumed], delta[lost]) == (1, 1, 1)
    assert sample("worker_active_runs") >= 0


async def test_fake_services_expose_metrics_with_faults(env):
    import httpx

    from services.fake_llm.config import LLMConfig
    from services.fake_llm.main import create_app as create_llm

    llm = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_llm(LLMConfig(seed=1))),
        base_url="http://llm",
    )
    await llm.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers={"X-Fault": "rate_limit"},
    )
    await env.payments_http.post(
        "/refunds",
        json={"order_id": "1001", "amount": 100},
        headers={"Idempotency-Key": "m-1", "X-Fault": "before_commit"},
    )

    llm_text = (await llm.get("/metrics")).text
    pay_text = (await env.payments_http.get("/metrics")).text
    assert (
        'faults_injected_total{fault="rate_limit",service="fake-llm"}'
        in llm_text
    )
    assert (
        'faults_injected_total{fault="before_commit",service="fake-payments"}'
        in pay_text
    )
    assert "fake_requests_total" in llm_text


async def test_t91_run_latency_samples_link_to_their_trace(env, spans):
    from prometheus_client.openmetrics.exposition import generate_latest

    run_id, _, api_span = await traced_run(env.pool, "Refund order #1001")

    await env.loop().drive(await claim(env.pool, run_id))

    text = generate_latest(REGISTRY).decode()
    wanted = f'trace_id="{hex_trace_id(api_span)}"'
    for metric in (
        "run_duration_seconds_bucket",
        "llm_call_duration_seconds_bucket",
        "payment_call_duration_seconds_bucket",
    ):
        assert any(
            line.startswith(metric) and wanted in line
            for line in text.splitlines()
        ), metric
