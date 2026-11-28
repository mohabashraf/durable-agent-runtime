"""fake-llm: an OpenAI-compatible chat completions API (FR7, D21).

Answers come from keyword rules, stream token by token, vary with a
seeded RNG, and can be told to misbehave like a real provider.
"""

import asyncio
import json
import random
import time
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Literal

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from services.fake_llm.config import LLMConfig
from services.fake_llm.faults import LLMFault, choose_fault, corrupt_json
from services.fake_llm.rules import Text, ToolCall, decide, tokenize

MODEL = "fake-llm"


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = None
    tool_calls: list[dict] | None = None
    tool_call_id: str | None = None


class ChatRequest(BaseModel):
    model: str = MODEL
    messages: list[ChatMessage] = Field(min_length=1)
    tools: list[dict] = []
    stream: bool = False


def create_app(config: LLMConfig | None = None, sleep=asyncio.sleep):
    config = config or LLMConfig.from_env()
    rng = random.Random(config.seed)
    app = FastAPI(title="fake-llm")

    @app.post("/v1/chat/completions")
    async def chat_completions(
        request: ChatRequest,
        x_fault: Annotated[str | None, Header()] = None,
    ):
        try:
            fault = choose_fault(x_fault, config, rng)
        except ValueError as exc:
            return _error(400, str(exc), "invalid_request_error")

        if fault is LLMFault.RATE_LIMIT:
            return _error(
                429,
                "Rate limit reached",
                "rate_limit_error",
                headers={"Retry-After": str(config.retry_after_seconds)},
            )
        if fault is LLMFault.TIMEOUT:
            await sleep(config.timeout_seconds)
            return _error(504, "Upstream timed out", "timeout")
        if fault is LLMFault.SLOW:
            await sleep(config.slow_seconds)

        decision = decide(
            [m.model_dump(exclude_none=True) for m in request.messages],
            _tool_names(request.tools),
            rng,
            extra_lookup_rate=config.extra_lookup_rate,
        )
        tool_call = None
        if isinstance(decision, ToolCall):
            arguments = json.dumps(decision.arguments)
            if fault is LLMFault.BAD_JSON:
                arguments = corrupt_json(arguments)
            tool_call = {
                "id": f"call_{uuid.uuid4().hex[:12]}",
                "type": "function",
                "function": {"name": decision.name, "arguments": arguments},
            }

        completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        if request.stream:
            return StreamingResponse(
                _stream(completion_id, decision, tool_call, config, sleep),
                media_type="text/event-stream",
            )
        return _completion(completion_id, decision, tool_call)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    return app


def _tool_names(tools: list[dict]) -> list[str]:
    return [
        tool["function"]["name"]
        for tool in tools
        if tool.get("type") == "function"
    ]


def _completion(completion_id: str, decision, tool_call) -> dict:
    if isinstance(decision, Text):
        message = {"role": "assistant", "content": decision.content}
        finish = "stop"
    else:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [tool_call],
        }
        finish = "tool_calls"
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": MODEL,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }


async def _stream(
    completion_id: str, decision, tool_call, config: LLMConfig, sleep
) -> AsyncIterator[str]:
    def chunk(delta: dict, finish: str | None = None) -> str:
        body = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": MODEL,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return f"data: {json.dumps(body)}\n\n"

    yield chunk({"role": "assistant"})
    if isinstance(decision, Text):
        for token in tokenize(decision.content):
            if config.token_delay_ms:
                await sleep(config.token_delay_ms / 1000)
            yield chunk({"content": token})
        yield chunk({}, "stop")
    else:
        yield chunk({"tool_calls": [{"index": 0, **tool_call}]})
        yield chunk({}, "tool_calls")
    yield "data: [DONE]\n\n"


def _error(
    status: int, message: str, kind: str, headers: dict | None = None
) -> JSONResponse:
    return JSONResponse(
        {"error": {"message": message, "type": kind}},
        status_code=status,
        headers=headers,
    )


app = create_app()
