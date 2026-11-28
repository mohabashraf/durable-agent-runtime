"""LLM client: OpenAI streaming, retries and backoff (FR7, T50, A8)."""

import json
import random

import httpx
import pytest

from app.agent.llm_client import LLMClient, LLMUnavailableError

pytestmark = pytest.mark.unit

MESSAGES = [{"role": "user", "content": "hello"}]


class RecordingSleep:
    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def sse(*chunks) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    return ("".join(lines) + "data: [DONE]\n\n").encode()


def text_stream(*tokens) -> httpx.Response:
    chunks = [{"choices": [{"delta": {"role": "assistant"}}]}]
    chunks += [{"choices": [{"delta": {"content": t}}]} for t in tokens]
    chunks += [{"choices": [{"delta": {}, "finish_reason": "stop"}]}]
    return httpx.Response(
        200,
        content=sse(*chunks),
        headers={"content-type": "text/event-stream"},
    )


def tool_stream(name, arguments) -> httpx.Response:
    call = {
        "index": 0,
        "id": "call_1",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }
    return httpx.Response(
        200,
        content=sse(
            {"choices": [{"delta": {"role": "assistant"}}]},
            {"choices": [{"delta": {"tool_calls": [call]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ),
    )


def scripted(*responses):
    """A transport replaying responses (or raising exceptions) in order."""
    queue = list(responses)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return httpx.MockTransport(handler), seen


def client(transport, sleep=None, **kw) -> LLMClient:
    http = httpx.AsyncClient(transport=transport, base_url="http://llm")
    return LLMClient(
        http, sleep=sleep or RecordingSleep(), rng=random.Random(1), **kw
    )


async def test_text_reply_is_collected_and_each_token_reported():
    transport, _ = scripted(text_stream("Hi ", "there"))
    tokens = []

    async def on_token(token):
        tokens.append(token)

    reply = await client(transport).complete(MESSAGES, [], on_token=on_token)

    assert reply.text == "Hi there"
    assert reply.tool_call is None
    assert tokens == ["Hi ", "there"]


async def test_tool_call_is_returned_with_raw_arguments():
    transport, _ = scripted(tool_stream("lookup_order", '{"order_id": "1"}'))

    reply = await client(transport).complete(MESSAGES, [])

    assert reply.text is None
    assert reply.tool_call.name == "lookup_order"
    assert reply.tool_call.id == "call_1"
    assert reply.tool_call.arguments == '{"order_id": "1"}'


async def test_malformed_arguments_are_passed_through_for_policy_to_judge():
    transport, _ = scripted(tool_stream("lookup_order", '{"order_id": '))

    reply = await client(transport).complete(MESSAGES, [])

    assert reply.tool_call.arguments == '{"order_id": '


async def test_request_is_openai_shaped_and_streams():
    transport, seen = scripted(text_stream("ok"))
    tools = [{"type": "function", "function": {"name": "lookup_order"}}]

    await client(transport).complete(MESSAGES, tools)

    assert seen == [{"messages": MESSAGES, "tools": tools, "stream": True}]


async def test_t50_rate_limit_waits_for_retry_after_then_succeeds():
    sleep = RecordingSleep()
    limited = httpx.Response(429, headers={"Retry-After": "2"})
    transport, _ = scripted(limited, text_stream("ok"))

    reply = await client(transport, sleep).complete(MESSAGES, [])

    assert reply.text == "ok"
    assert sleep.calls == [2.0]


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(500),
        httpx.Response(504),
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("down"),
        httpx.Response(429),  # no Retry-After header
    ],
)
async def test_t50_transient_failures_back_off_with_jitter(failure):
    sleep = RecordingSleep()
    transport, _ = scripted(failure, failure, text_stream("ok"))

    reply = await client(transport, sleep, base_delay=0.5).complete(
        MESSAGES, []
    )

    assert reply.text == "ok"
    first, second = sleep.calls
    assert 0 <= first <= 0.5  # full jitter: uniform(0, base * 2^0)
    assert 0 <= second <= 1.0  # uniform(0, base * 2^1)


async def test_t50_gives_up_after_max_attempts():
    sleep = RecordingSleep()
    transport, seen = scripted(*[httpx.Response(503)] * 3)

    with pytest.raises(LLMUnavailableError):
        await client(transport, sleep, max_attempts=3).complete(MESSAGES, [])

    assert len(seen) == 3
    assert len(sleep.calls) == 2  # no pointless wait after the last try


async def test_client_errors_are_not_retried():
    sleep = RecordingSleep()
    transport, seen = scripted(httpx.Response(400))

    with pytest.raises(LLMUnavailableError):
        await client(transport, sleep).complete(MESSAGES, [])

    assert len(seen) == 1
    assert sleep.calls == []


async def test_stream_that_ends_without_an_answer_is_retried():
    sleep = RecordingSleep()
    empty = httpx.Response(200, content=b"data: [DONE]\n\n")
    transport, _ = scripted(empty, text_stream("ok"))

    reply = await client(transport, sleep).complete(MESSAGES, [])

    assert reply.text == "ok"
    assert len(sleep.calls) == 1


async def test_stream_closed_without_done_marker_still_returns_the_text():
    chunk = {"choices": [{"delta": {"content": "partial answer"}}]}
    cut = httpx.Response(
        200, content=f"data: {json.dumps(chunk)}\n\n".encode()
    )
    transport, _ = scripted(cut)

    reply = await client(transport).complete(MESSAGES, [])

    assert reply.text == "partial answer"


class DroppedMidStream(httpx.AsyncByteStream):
    """Sends one token, then the connection drops."""

    async def __aiter__(self):
        chunk = {"choices": [{"delta": {"content": "Hel"}}]}
        yield f"data: {json.dumps(chunk)}\n\n".encode()
        raise httpx.ReadError("connection dropped")


async def test_retry_after_tokens_were_streamed_reports_a_reset():
    transport, _ = scripted(
        httpx.Response(200, stream=DroppedMidStream()), text_stream("Hello")
    )
    events = []

    async def on_token(token):
        events.append(("token", token))

    async def on_retry():
        events.append(("retry", None))

    reply = await client(transport).complete(
        MESSAGES, [], on_token=on_token, on_retry=on_retry
    )

    assert reply.text == "Hello"
    assert events == [("token", "Hel"), ("retry", None), ("token", "Hello")]


async def test_retry_without_callbacks_still_works():
    transport, _ = scripted(httpx.Response(503), text_stream("ok"))

    assert (await client(transport).complete(MESSAGES, [])).text == "ok"
