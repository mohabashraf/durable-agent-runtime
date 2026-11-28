"""The Redis reply stream (D4): ordering, events, replay, expiry."""

import os
import uuid

import pytest
import redis.asyncio as redis

from app.streaming import ReplyStream, format_sse

pytestmark = pytest.mark.integration


@pytest.fixture
async def stream():
    client = redis.from_url(os.environ["REDIS_URL"])
    yield ReplyStream(client, ttl_seconds=300)
    await client.aclose()


async def test_t25_tokens_are_appended_in_order(stream):
    run_id = uuid.uuid4()
    for word in ["Your ", "refund ", "is ", "done."]:
        await stream.token(run_id, 3, word)

    entries = await stream.read(run_id, after="0", block_ms=10)

    assert [fields["text"] for _, fields in entries] == [
        "Your ",
        "refund ",
        "is ",
        "done.",
    ]
    assert all(fields["type"] == "token" for _, fields in entries)
    assert all(fields["step"] == 3 for _, fields in entries)


async def test_reset_done_and_end_carry_their_data(stream):
    run_id = uuid.uuid4()
    await stream.reset(run_id, 5)
    await stream.done(run_id, 5, message_id=42, text="Hello!")
    await stream.end(run_id, "completed")

    entries = await stream.read(run_id, after="0", block_ms=10)

    assert [fields for _, fields in entries] == [
        {"type": "reset", "step": 5},
        {"type": "done", "step": 5, "message_id": 42, "text": "Hello!"},
        {"type": "end", "status": "completed"},
    ]


async def test_done_without_a_step_for_the_canned_failure_reply(stream):
    run_id = uuid.uuid4()
    await stream.done(run_id, None, message_id=7, text="Sorry")

    [(_, fields)] = await stream.read(run_id, after="0", block_ms=10)

    assert fields == {"type": "done", "message_id": 7, "text": "Sorry"}


async def test_t28_reading_after_an_id_returns_only_newer_entries(stream):
    run_id = uuid.uuid4()
    await stream.token(run_id, 1, "a")
    await stream.token(run_id, 1, "b")
    first_two = await stream.read(run_id, after="0", block_ms=10)
    await stream.token(run_id, 1, "c")

    rest = await stream.read(run_id, after=first_two[-1][0], block_ms=10)

    assert [fields["text"] for _, fields in rest] == ["c"]


async def test_reading_a_missing_stream_waits_then_returns_nothing(stream):
    assert await stream.read(uuid.uuid4(), after="0", block_ms=10) == []


async def test_t30_stream_expires_after_the_run_ends(stream):
    run_id = uuid.uuid4()
    await stream.token(run_id, 1, "hi")
    long_ttl = await stream.redis.ttl(stream.key(run_id))

    await stream.end(run_id, "completed")
    short_ttl = await stream.redis.ttl(stream.key(run_id))

    assert long_ttl > 300  # abandoned streams still expire eventually
    assert 0 < short_ttl <= 300


def test_format_sse_uses_the_entry_id_and_event_type():
    text = format_sse("1700-0", {"type": "token", "step": 3, "text": "Hi"})

    assert (
        text == 'id: 1700-0\nevent: token\ndata: {"step": 3, "text": "Hi"}\n\n'
    )
