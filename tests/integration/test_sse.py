"""Reply streaming to the client over SSE (FR5, D4, D13)."""

import asyncio
import dataclasses
import json
import os
import time
import uuid

import httpx
import pytest

from app.api.main import create_app
from app.config import Settings
from app.streaming import ReplyStream
from services.fake_llm.config import LLMConfig
from services.fake_llm.main import create_app as create_llm
from tests.integration.agent_env import (
    EnvContext,
    SimulatedCrashError,
    claim,
    expire,
    live_server,
    replies,
    start_run,
)

pytestmark = pytest.mark.integration


def api_settings(test_database_url) -> Settings:
    return dataclasses.replace(
        Settings.from_env(os.environ),
        database_url=test_database_url,
        stream_block_ms=100,
    )


def parse_sse(text: str) -> list[dict]:
    """SSE text -> [{"id", "event", "data"}], in order."""
    events = []
    for block in text.strip().split("\n\n"):
        event = {}
        for line in block.splitlines():
            field, _, value = line.partition(": ")
            event[field] = json.loads(value) if field == "data" else value
        events.append(event)
    return events


async def get_stream(app, conversation_id, tenant="shop-a", **kwargs):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://api"
    ) as client:
        return await client.get(
            f"/conversations/{conversation_id}/stream",
            headers={"X-Tenant-Id": tenant, **kwargs.pop("headers", {})},
            **kwargs,
        )


@pytest.fixture
async def app(test_database_url, shop):
    application = create_app(api_settings(test_database_url))
    async with application.router.lifespan_context(application):
        yield application


async def finished_run(env, text="hello"):
    run_id, conversation_id = await start_run(env.pool, text)
    await env.loop().drive(await claim(env.pool, run_id))
    return run_id, conversation_id


# --- replay of a finished run --------------------------------------------


async def test_t27_stream_replays_tokens_then_done_with_message_id(env, app):
    run_id, conversation_id = await finished_run(env)

    response = await get_stream(app, conversation_id)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)
    kinds = [e["event"] for e in events]
    assert kinds[-2:] == ["done", "end"]
    assert set(kinds[:-2]) == {"token"}
    text = "".join(e["data"]["text"] for e in events if e["event"] == "token")
    done = events[-2]["data"]
    [reply] = await replies(env.pool, conversation_id)
    assert text == reply == done["text"]
    saved_id = await env.pool.fetchval(
        "SELECT id FROM messages WHERE role = 'assistant' AND run_id = $1",
        run_id,
    )
    assert done["message_id"] == saved_id
    assert events[-1]["data"] == {"status": "completed"}


async def test_t28_reconnect_with_last_event_id_has_no_duplicates(env, app):
    _, conversation_id = await finished_run(env)
    full = parse_sse((await get_stream(app, conversation_id)).text)
    cut = full[2]["id"]  # the client saw three events, then dropped

    resumed = parse_sse(
        (
            await get_stream(
                app, conversation_id, headers={"Last-Event-ID": cut}
            )
        ).text
    )

    assert [e["id"] for e in resumed] == [e["id"] for e in full[3:]]


async def test_run_id_selects_which_run_to_stream(env, app):
    first_run, conversation_id = await finished_run(env)
    await env.pool.execute(
        "INSERT INTO runs (id, conversation_id, status) "
        "VALUES ($1, $2, 'completed')",
        uuid.uuid4(),
        conversation_id,
    )

    response = await get_stream(
        app, conversation_id, params={"run_id": str(first_run)}
    )

    assert parse_sse(response.text)[-1]["event"] == "end"
    assert any(e["event"] == "token" for e in parse_sse(response.text))


async def test_t31_missing_stream_falls_back_to_postgres(env, app):
    run_id, conversation_id = await finished_run(env)
    await env.stream.redis.delete(env.stream.key(run_id))  # Redis lost it

    response = await get_stream(app, conversation_id)

    assert parse_sse(response.text) == [
        {"event": "end", "data": {"status": "completed"}}
    ]
    assert len(await replies(env.pool, conversation_id)) == 1


async def test_t31_worker_without_redis_still_saves_the_reply(shop, tmp_path):
    async with EnvContext(shop, tmp_path) as env:
        import redis.asyncio as redis

        broken = redis.from_url(
            "redis://redis:1/0", socket_connect_timeout=0.2
        )
        run_id, conversation_id = await start_run(shop, "hello")

        await env.loop(stream=ReplyStream(broken)).drive(
            await claim(shop, run_id)
        )
        await broken.aclose()

    assert len(await replies(shop, conversation_id)) == 1


async def test_parked_run_stream_ends_with_waiting_approval(env, app):
    _, conversation_id = await finished_run(env, "Refund order #2002")

    events = parse_sse((await get_stream(app, conversation_id)).text)

    assert events[-1]["data"] == {"status": "waiting_approval"}


async def test_failed_run_streams_the_canned_reply_in_done(env, app):
    run_id, conversation_id = await start_run(env.pool, "Refund order #1001")
    await env.loop(max_steps=1).drive(await claim(env.pool, run_id))

    events = parse_sse((await get_stream(app, conversation_id)).text)

    assert [e["event"] for e in events] == ["done", "end"]
    assert events[0]["data"]["text"].startswith("Sorry")
    assert events[1]["data"] == {"status": "failed"}


# --- access and errors ----------------------------------------------------


async def test_stream_of_another_tenants_conversation_is_404(env, app):
    _, conversation_id = await finished_run(env)

    response = await get_stream(app, conversation_id, tenant="shop-b")

    assert response.status_code == 404


async def test_conversation_without_a_run_is_404(env, app):
    conversation_id = uuid.uuid4()
    await env.pool.execute(
        "INSERT INTO conversations (id, tenant_id) VALUES ($1, 'shop-a')",
        conversation_id,
    )

    assert (await get_stream(app, conversation_id)).status_code == 404


async def test_run_id_from_another_conversation_is_404(env, app):
    other_run, _ = await finished_run(env)
    _, conversation_id = await finished_run(env)

    response = await get_stream(
        app, conversation_id, params={"run_id": str(other_run)}
    )

    assert response.status_code == 404


async def test_redis_down_in_the_api_ends_the_stream_gracefully(
    env, test_database_url
):
    _, conversation_id = await finished_run(env)
    settings = dataclasses.replace(
        api_settings(test_database_url), redis_url="redis://redis:1/0"
    )
    broken_app = create_app(settings)
    async with broken_app.router.lifespan_context(broken_app):
        response = await get_stream(broken_app, conversation_id)

    assert parse_sse(response.text) == [
        {
            "event": "end",
            "data": {"status": "completed", "stream_unavailable": True},
        }
    ]


# --- live: tokens arrive while the reply is being written ----------------


async def test_t26_first_token_arrives_before_the_reply_is_complete(
    shop, tmp_path, test_database_url
):
    # Every hop is real HTTP here: worker -> fake LLM and API -> client.
    slow = LLMConfig(seed=1, token_delay_ms=40, extra_lookup_rate=0)
    api_app = create_app(api_settings(test_database_url))
    async with (
        EnvContext(shop, tmp_path, llm_config=slow) as env,
        live_server(create_llm(slow)) as llm_url,
        live_server(api_app) as api_url,
    ):
        env.llm_transport.inner = httpx.AsyncHTTPTransport()
        env.llm_base_url = llm_url
        run_id, conversation_id = await start_run(shop, "hello")
        seen = []

        async def listen():
            async with httpx.AsyncClient(base_url=api_url) as client:
                async with client.stream(
                    "GET",
                    f"/conversations/{conversation_id}/stream",
                    headers={"X-Tenant-Id": "shop-a"},
                ) as response:
                    async for line in response.aiter_lines():
                        if line.startswith("event: "):
                            seen.append((line[7:], time.monotonic()))
                            if line == "event: end":
                                return

        listener = asyncio.create_task(listen())
        await env.loop().drive(await claim(shop, run_id))
        async with asyncio.timeout(5):
            await listener

    tokens = [t for kind, t in seen if kind == "token"]
    done_at = next(t for kind, t in seen if kind == "done")
    assert len(tokens) > 1
    assert tokens[0] < done_at - 0.05  # streamed, not delivered at the end


class DroppedMidStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        chunk = {"choices": [{"delta": {"content": "Hel"}}]}
        yield f"data: {json.dumps(chunk)}\n\n".encode()
        raise httpx.ReadError("connection dropped")


async def test_llm_retry_mid_stream_resets_the_partial_text(env, app):
    real = env.llm_transport.inner
    attempts = {"n": 0}

    class FirstAttemptDrops(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return httpx.Response(200, stream=DroppedMidStream())
            return await real.handle_async_request(request)

    env.llm_transport.inner = FirstAttemptDrops()
    run_id, conversation_id = await start_run(env.pool, "hello")

    await env.loop().drive(await claim(env.pool, run_id))

    events = parse_sse((await get_stream(app, conversation_id)).text)
    assert [e["event"] for e in events][:2] == ["token", "reset"]
    assert events[0]["data"]["text"] == "Hel"
    text = "".join(
        e["data"]["text"] for e in events[2:] if e["event"] == "token"
    )
    [reply] = await replies(env.pool, conversation_id)
    assert text == reply


# --- crash mid-stream ------------------------------------------------------


class CrashingStream(ReplyStream):
    """Publishes two tokens, then the worker 'dies'."""

    def __init__(self, inner):
        super().__init__(inner.redis, inner.ttl_seconds)
        self.tokens = 0

    async def token(self, run_id, step, text):
        self.tokens += 1
        if self.tokens > 2:
            raise SimulatedCrashError
        await super().token(run_id, step, text)


async def test_t29_crash_mid_stream_sends_reset_then_the_new_reply(env, app):
    run_id, conversation_id = await start_run(env.pool, "hello")

    with pytest.raises(SimulatedCrashError):
        await env.loop(stream=CrashingStream(env.stream)).drive(
            await claim(env.pool, run_id)
        )
    await expire(env.pool, run_id)
    await env.loop().drive(await claim(env.pool, run_id, worker="w2"))

    events = parse_sse((await get_stream(app, conversation_id)).text)
    kinds = [e["event"] for e in events]
    assert kinds[:3] == ["token", "token", "reset"]
    after_reset = events[3:]
    text = "".join(
        e["data"]["text"] for e in after_reset if e["event"] == "token"
    )
    [reply] = await replies(env.pool, conversation_id)
    assert text == reply
    assert kinds[-2:] == ["done", "end"]


async def test_stream_keeps_waiting_while_the_run_is_still_working(env, app):
    # The client usually connects before the first token exists.
    run_id, conversation_id = await start_run(env.pool, "hello")
    request = asyncio.create_task(get_stream(app, conversation_id))
    await asyncio.sleep(0.3)  # several empty waits of stream_block_ms
    assert not request.done()

    await env.loop().drive(await claim(env.pool, run_id))
    async with asyncio.timeout(5):
        response = await request

    events = parse_sse(response.text)
    assert events[-1]["data"] == {"status": "completed"}
    assert any(e["event"] == "token" for e in events)
