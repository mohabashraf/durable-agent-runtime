"""fake-llm over HTTP: OpenAI format, streaming, faults (FR7, T34, T35)."""

import json

import httpx
import pytest

from services.fake_llm.config import LLMConfig
from services.fake_llm.main import create_app

pytestmark = pytest.mark.integration

TOOLS = [
    {"type": "function", "function": {"name": name, "parameters": {}}}
    for name in ("lookup_order", "issue_refund", "book_appointment")
]
REFUND = [{"role": "user", "content": "Refund order #1001"}]
HELLO = [{"role": "user", "content": "hello"}]


class RecordingSleep:
    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
def sleep():
    return RecordingSleep()


def _app_client(config, sleep):
    app = create_app(config, sleep=sleep)
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://llm")


@pytest.fixture
async def client(sleep):
    config = LLMConfig(seed=1, token_delay_ms=20, extra_lookup_rate=0.0)
    async with _app_client(config, sleep) as client:
        yield client


async def _complete(client, messages, stream=False, fault=None):
    headers = {"X-Fault": fault} if fault else {}
    return await client.post(
        "/v1/chat/completions",
        json={
            "model": "fake",
            "messages": messages,
            "tools": TOOLS,
            "stream": stream,
        },
        headers=headers,
    )


def _sse_chunks(response) -> list:
    """Parse an SSE body into JSON chunks plus the final [DONE] marker."""
    chunks = []
    for line in response.text.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line.removeprefix("data: ")
        chunks.append(payload if payload == "[DONE]" else json.loads(payload))
    return chunks


async def test_text_reply_in_openai_format(client):
    response = await _complete(client, HELLO)

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    choice = body["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert choice["message"]["role"] == "assistant"
    assert choice["message"]["content"]


async def test_tool_call_in_openai_format(client):
    response = await _complete(client, REFUND)

    choice = response.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["type"] == "function"
    assert call["id"].startswith("call_")
    assert call["function"]["name"] == "lookup_order"
    # OpenAI sends arguments as a JSON *string*.
    assert json.loads(call["function"]["arguments"]) == {"order_id": "1001"}


async def test_t34_text_streams_token_by_token_with_a_delay(client, sleep):
    response = await _complete(client, HELLO, stream=True)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    chunks = _sse_chunks(response)
    assert chunks[-1] == "[DONE]"
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant"}
    pieces = [
        c["choices"][0]["delta"]["content"]
        for c in chunks[1:-1]
        if "content" in c["choices"][0]["delta"]
    ]
    assert len(pieces) > 1
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert sleep.calls == [0.02] * len(pieces)


async def test_t34_streamed_text_matches_the_non_streamed_text(sleep):
    config = LLMConfig(seed=9, token_delay_ms=0)
    async with _app_client(config, sleep) as client:
        plain = await _complete(client, HELLO)
    async with _app_client(config, sleep) as client:
        streamed = await _complete(client, HELLO, stream=True)

    text = "".join(
        c["choices"][0]["delta"].get("content", "")
        for c in _sse_chunks(streamed)[:-1]
    )
    assert text == plain.json()["choices"][0]["message"]["content"]


async def test_t34_tool_call_streams_as_one_delta(client):
    response = await _complete(client, REFUND, stream=True)

    chunks = _sse_chunks(response)
    calls = [
        c["choices"][0]["delta"]["tool_calls"][0]
        for c in chunks[:-1]
        if "tool_calls" in c["choices"][0]["delta"]
    ]
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "lookup_order"
    assert chunks[-2]["choices"][0]["finish_reason"] == "tool_calls"
    assert chunks[-1] == "[DONE]"


async def test_t35_rate_limit_returns_429_with_retry_after(client):
    response = await _complete(client, HELLO, fault="rate_limit")

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "1"
    assert response.json()["error"]["type"] == "rate_limit_error"


async def test_t35_timeout_stalls_then_returns_504(client, sleep):
    response = await _complete(client, HELLO, fault="timeout")

    assert sleep.calls == [60.0]
    assert response.status_code == 504


async def test_t35_slow_response_delays_then_answers(client, sleep):
    response = await _complete(client, HELLO, fault="slow")

    assert sleep.calls == [5.0]
    assert response.status_code == 200


async def test_t35_bad_json_corrupts_tool_call_arguments(client):
    response = await _complete(client, REFUND, fault="bad_json")

    call = response.json()["choices"][0]["message"]["tool_calls"][0]
    with pytest.raises(json.JSONDecodeError):
        json.loads(call["function"]["arguments"])


async def test_t35_bad_json_corrupts_streamed_tool_calls_too(client):
    response = await _complete(client, REFUND, stream=True, fault="bad_json")

    call = next(
        c["choices"][0]["delta"]["tool_calls"][0]
        for c in _sse_chunks(response)[:-1]
        if "tool_calls" in c["choices"][0]["delta"]
    )
    with pytest.raises(json.JSONDecodeError):
        json.loads(call["function"]["arguments"])


async def test_t35_bad_json_leaves_text_replies_alone(client):
    response = await _complete(client, HELLO, fault="bad_json")

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"]


async def test_t35_configured_rate_injects_faults_without_a_header(sleep):
    config = LLMConfig(seed=1, rate_limit_rate=1.0)
    async with _app_client(config, sleep) as client:
        response = await _complete(client, HELLO)

    assert response.status_code == 429


async def test_unknown_fault_header_is_a_bad_request(client):
    response = await _complete(client, HELLO, fault="explode")

    assert response.status_code == 400


async def test_empty_messages_are_rejected(client):
    response = await _complete(client, [])

    assert response.status_code == 422


async def test_healthz(client):
    response = await client.get("/healthz")

    assert response.json() == {"status": "ok"}
