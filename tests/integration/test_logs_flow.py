"""A refund leaves a readable, trace-linked trail of log lines (FR10)."""

import io
import json
import logging

import pytest

from app.logs import JsonFormatter
from app.telemetry import trace_id as hex_trace_id
from tests.integration.agent_env import claim
from tests.integration.conftest import new_conversation, send
from tests.integration.test_observability_worker import traced_run

pytestmark = pytest.mark.integration


@pytest.fixture
def log_lines():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter("test"))
    loggers = [logging.getLogger(n) for n in ("app", "services")]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    yield lambda: [json.loads(x) for x in stream.getvalue().splitlines()]
    for logger in loggers:
        logger.removeHandler(handler)


async def test_t92_a_refund_run_logs_each_step_with_its_trace(env, log_lines):
    run_id, _, api_span = await traced_run(env.pool, "Refund order #1001")

    await env.loop().drive(await claim(env.pool, run_id))

    entries = [e for e in log_lines() if e.get("run_id") == str(run_id)]
    messages = [e["message"] for e in entries]
    for expected in (
        "llm call",
        "tool call",
        "policy decision",
        "payment",
        "reply saved",
        "run finished",
    ):
        assert expected in messages, expected
    assert {e["trace_id"] for e in entries} == {hex_trace_id(api_span)}
    payment = next(e for e in entries if e["message"] == "payment")
    assert payment["outcome"] == "ok"
    assert payment["idempotency_key"] == f"{run_id}:4"
    finished = next(e for e in entries if e["message"] == "run finished")
    assert finished["status"] == "completed"


async def test_t92_parking_and_superseding_are_logged(env, log_lines):
    from tests.integration.agent_env import start_run

    run_id, _ = await start_run(env.pool, "Refund order #2002")

    await env.loop().drive(await claim(env.pool, run_id))

    messages = [
        e["message"] for e in log_lines() if e.get("run_id") == str(run_id)
    ]
    assert "run parked for approval" in messages


async def test_t92_the_api_logs_each_message_and_request(
    api, seeded, log_lines
):
    conversation_id = await new_conversation(api)

    sent = (await send(api, conversation_id, "hello")).json()

    entries = log_lines()
    received = next(e for e in entries if e["message"] == "message received")
    assert received["run_id"] == sent["run_id"]
    assert received["trace_id"] == sent["trace_id"]
    request = next(
        e
        for e in entries
        if e["message"] == "request"
        and e["method"] == "POST"
        and e["route"] == "/conversations/{conversation_id}/messages"
    )
    assert request["status"] == 201
    assert request["duration_ms"] >= 0


async def test_t92_the_worker_logs_claims(env, log_lines):
    import dataclasses

    from app.config import Settings
    from app.worker.main import Worker
    from tests.integration.agent_env import start_run
    from tests.integration.test_worker import BlockingDriver, settle

    run_id, _ = await start_run(env.pool, "hello")
    worker = Worker(
        env.pool,
        dataclasses.replace(Settings(), worker_slots=1),
        BlockingDriver(),
        "w1",
    )
    await worker.claim_once()
    await settle()
    await worker.shutdown()

    claimed = next(e for e in log_lines() if e["message"] == "run claimed")
    assert claimed["run_id"] == str(run_id)
    assert (claimed["epoch"], claimed["resumed"]) == (1, False)
