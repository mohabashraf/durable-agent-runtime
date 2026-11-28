"""Shared setup for agent loop tests: real Postgres, fake LLM and
fake payments wired together through in-process HTTP."""

import asyncio
import contextlib
import dataclasses
import json
import os
import random
import uuid

import httpx
import redis.asyncio as redis
import uvicorn

from app.agent.llm_client import LLMClient
from app.agent.payments_client import PaymentsClient
from app.config import Settings
from app.streaming import ReplyStream
from app.worker.lease import claim_runs
from app.worker.loop import AgentLoop
from services.fake_llm.config import LLMConfig
from services.fake_llm.main import create_app as create_llm
from services.fake_payments.config import PaymentsConfig
from services.fake_payments.main import create_app as create_payments


class NoSleep:
    async def __call__(self, seconds):
        pass


class SimulatedCrashError(Exception):
    """Stands in for os._exit in tests."""


class CountingTransport(httpx.AsyncBaseTransport):
    """Counts LLM calls; can start failing after ``fail_after`` calls."""

    def __init__(self, inner, fail_after=None):
        self.inner = inner
        self.calls = 0
        self.fail_after = fail_after

    async def handle_async_request(self, request):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            return httpx.Response(503)
        return await self.inner.handle_async_request(request)


@dataclasses.dataclass
class Env:
    pool: object
    settings: Settings
    llm_transport: CountingTransport
    payments_http: httpx.AsyncClient
    payments_db: str
    stream: ReplyStream | None = None
    llm_base_url: str = "http://llm"

    def loop(
        self, crash=None, payments=None, stream=None, **settings_overrides
    ):
        settings = dataclasses.replace(self.settings, **settings_overrides)
        llm = LLMClient(
            httpx.AsyncClient(
                transport=self.llm_transport, base_url=self.llm_base_url
            ),
            max_attempts=settings.llm_max_attempts,
            sleep=NoSleep(),
            rng=random.Random(1),
        )
        payments = payments or PaymentsClient(
            self.payments_http, sleep=NoSleep(), rng=random.Random(1)
        )
        return AgentLoop(
            self.pool,
            settings,
            llm,
            payments,
            crash_after_tool_call=crash,
            stream=stream or self.stream,
        )

    async def ledger(self):
        return (await self.payments_http.get("/ledger")).json()["refunds"]


async def make_env(pool, tmp_path, llm_config=None, payments_config=None):
    llm_app = create_llm(
        llm_config or LLMConfig(seed=1, token_delay_ms=0, extra_lookup_rate=0)
    )
    payments_db = str(tmp_path / "payments.db")
    payments_app = create_payments(
        payments_config or PaymentsConfig(db_path=payments_db, seed=1),
        sleep=NoSleep(),
    )
    return llm_app, payments_app, payments_db


class EnvContext:
    def __init__(self, pool, tmp_path, llm_config=None, payments_config=None):
        self.args = (pool, tmp_path, llm_config, payments_config)

    async def __aenter__(self):
        pool, tmp_path, llm_config, payments_config = self.args
        llm_app, payments_app, payments_db = await make_env(
            pool, tmp_path, llm_config, payments_config
        )
        self.lifespan = payments_app.router.lifespan_context(payments_app)
        await self.lifespan.__aenter__()
        payments_http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=payments_app),
            base_url="http://payments",
        )
        self.redis = redis.from_url(os.environ["REDIS_URL"])
        return Env(
            pool=pool,
            stream=ReplyStream(self.redis),
            settings=Settings(),
            llm_transport=CountingTransport(httpx.ASGITransport(app=llm_app)),
            payments_http=payments_http,
            payments_db=payments_db,
        )

    async def __aexit__(self, *exc):
        await self.redis.aclose()
        await self.lifespan.__aexit__(*exc)


async def start_run(pool, text, tenant="shop-a"):
    conversation_id, run_id = uuid.uuid4(), uuid.uuid4()
    await pool.execute(
        "INSERT INTO conversations (id, tenant_id, last_seq) "
        "VALUES ($1, $2, 1)",
        conversation_id,
        tenant,
    )
    await pool.execute(
        "INSERT INTO messages (conversation_id, seq, role, content) "
        "VALUES ($1, 1, 'customer', $2)",
        conversation_id,
        text,
    )
    await pool.execute(
        "INSERT INTO runs (id, conversation_id, status) "
        "VALUES ($1, $2, 'queued')",
        run_id,
        conversation_id,
    )
    return run_id, conversation_id


async def claim(pool, run_id, worker="w1"):
    claims = await claim_runs(pool, worker, limit=50, lease_seconds=15)
    return next(c for c in claims if c.run_id == run_id)


async def expire(pool, run_id):
    await pool.execute(
        "UPDATE runs SET lease_expires_at = now() - interval '1 second' "
        "WHERE id = $1",
        run_id,
    )


async def run_status(pool, run_id):
    return await pool.fetchval("SELECT status FROM runs WHERE id = $1", run_id)


async def replies(pool, conversation_id):
    rows = await pool.fetch(
        "SELECT content FROM messages "
        "WHERE conversation_id = $1 AND role = 'assistant' ORDER BY seq",
        conversation_id,
    )
    return [r["content"] for r in rows]


async def steps(pool, run_id):
    return await pool.fetch(
        "SELECT seq, kind, status, input, output FROM run_steps "
        "WHERE run_id = $1 ORDER BY seq",
        run_id,
    )


async def add_step(pool, run_id, seq, kind, status, input, output, seen=1):
    await pool.execute(
        "INSERT INTO run_steps "
        "(run_id, seq, kind, status, input, output, seen_up_to) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7)",
        run_id,
        seq,
        kind,
        status,
        input,
        output,
        seen,
    )


def tool_call(call_id, name, **args):
    return {
        "tool_call": {
            "id": call_id,
            "name": name,
            "arguments": json.dumps(args),
        }
    }


def tool_input(call_id, name, **args):
    return {
        "tool_call_id": call_id,
        "name": name,
        "arguments": json.dumps(args),
    }


LOOKUP_1001 = {
    "order_id": "1001",
    "customer": "Ana",
    "total": 8000,
    "tenant_id": "shop-a",
}


@contextlib.asynccontextmanager
async def live_server(app):
    """Serve an ASGI app over real HTTP on a free port.

    httpx.ASGITransport buffers whole responses, which hides streaming;
    tests about *when* bytes arrive need a real socket.
    """
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task
