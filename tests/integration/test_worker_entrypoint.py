"""The worker process entry point wires real clients to the loop."""

import asyncio
import dataclasses
import os

import httpx
import pytest

from app.config import Settings
from app.worker.__main__ import serve
from services.fake_llm.config import LLMConfig
from services.fake_llm.main import create_app as create_llm
from services.fake_payments.config import PaymentsConfig
from services.fake_payments.main import create_app as create_payments
from tests.integration.agent_env import replies, start_run

pytestmark = pytest.mark.integration


async def test_serve_answers_queued_runs_until_stopped(
    pool, test_database_url, tmp_path
):
    await pool.execute(
        "INSERT INTO tenants (id, refund_approval_limit, allowed_tools) "
        "VALUES ('shop-a', 10000, ARRAY['lookup_order'])"
    )
    _, conversation_id = await start_run(pool, "hello")
    settings = dataclasses.replace(
        Settings.from_env(os.environ),
        database_url=test_database_url,
        poll_interval_ms=10,
    )
    llm = httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=create_llm(LLMConfig(seed=1, token_delay_ms=0))
        ),
        base_url="http://llm",
    )
    payments_app = create_payments(
        PaymentsConfig(db_path=str(tmp_path / "p.db"))
    )
    payments = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=payments_app),
        base_url="http://payments",
    )
    stop = asyncio.Event()

    worker = asyncio.create_task(
        serve(settings, stop, llm_http=llm, payments_http=payments)
    )
    async with asyncio.timeout(5):
        while not await replies(pool, conversation_id):
            await asyncio.sleep(0.01)
    stop.set()
    await worker

    assert len(await replies(pool, conversation_id)) == 1


async def test_serve_builds_its_own_http_clients_from_settings(
    test_database_url,
):
    settings = dataclasses.replace(
        Settings.from_env(os.environ), database_url=test_database_url
    )
    stop = asyncio.Event()
    stop.set()  # start and stop at once: proves the wiring, not the work

    await serve(settings, stop)


async def test_serve_exposes_worker_metrics_when_a_port_is_set(
    test_database_url,
):
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    settings = dataclasses.replace(
        Settings.from_env(os.environ),
        database_url=test_database_url,
        metrics_port=port,
    )
    stop = asyncio.Event()
    worker = asyncio.create_task(serve(settings, stop))
    async with asyncio.timeout(5):
        while True:
            try:
                async with httpx.AsyncClient() as client:
                    response = await client.get(
                        f"http://127.0.0.1:{port}/metrics"
                    )
                break
            except httpx.ConnectError:
                await asyncio.sleep(0.05)
    stop.set()
    await worker

    assert "runs_claimed_total" in response.text
