"""Client for an OpenAI-compatible chat completions API (FR7, D21).

Streams the reply, reporting each token, and retries what a real
provider gets wrong: 429s (honouring Retry-After), 5xx, timeouts and
dropped connections, with exponential backoff and full jitter.
"""

import asyncio
import json
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from app.telemetry import current_carrier


@dataclass(frozen=True)
class ToolCallOut:
    id: str
    name: str
    arguments: str  # raw JSON text, judged later by policy (A12)


@dataclass(frozen=True)
class LLMReply:
    text: str | None = None
    tool_call: ToolCallOut | None = None


class LLMUnavailableError(Exception):
    """The provider could not produce an answer within the attempts."""


class _RetryableError(Exception):
    def __init__(self, reason: str, retry_after: float | None = None):
        super().__init__(reason)
        self.retry_after = retry_after


class LLMClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        max_attempts: int = 3,
        base_delay: float = 0.5,
        sleep=asyncio.sleep,
        rng: random.Random | None = None,
    ):
        self.http = http
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self._sleep = sleep
        self._rng = rng or random.Random()

    async def complete(
        self,
        messages: list[dict],
        tools: list[dict],
        on_token: Callable[[str], Awaitable[None]] | None = None,
        on_retry: Callable[[], Awaitable[None]] | None = None,
    ) -> LLMReply:
        """Ask for one reply. ``on_token`` gets each text token as it
        arrives; ``on_retry`` is told before a retry, so text already
        streamed from a failed attempt can be discarded."""
        attempt = 1
        while True:
            try:
                return await self._attempt(messages, tools, on_token)
            except _RetryableError as exc:
                if attempt == self.max_attempts:
                    raise LLMUnavailableError(str(exc)) from exc
                if on_retry:
                    await on_retry()
                await self._sleep(self._delay(attempt, exc.retry_after))
                attempt += 1

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return retry_after
        # Full jitter: spreads retries so clients don't stampede.
        return self._rng.uniform(0, self.base_delay * 2 ** (attempt - 1))

    async def _attempt(self, messages, tools, on_token) -> LLMReply:
        body = {"messages": messages, "tools": tools, "stream": True}
        try:
            async with self.http.stream(
                "POST",
                "/v1/chat/completions",
                json=body,
                headers=current_carrier(),  # traceparent (D25)
            ) as response:
                _raise_for_status(response)
                return await _read_stream(response, on_token)
        except httpx.TransportError as exc:  # timeouts, refused, dropped
            raise _RetryableError(f"transport error: {exc!r}") from exc


def _raise_for_status(response: httpx.Response) -> None:
    status = response.status_code
    if status == 429:
        header = response.headers.get("Retry-After")
        raise _RetryableError(
            "rate limited", float(header) if header else None
        )
    if status >= 500:
        raise _RetryableError(f"provider error {status}")
    if status >= 400:
        raise LLMUnavailableError(f"request rejected with {status}")


async def _read_stream(response: httpx.Response, on_token) -> LLMReply:
    text_parts: list[str] = []
    tool_call = None
    async for line in response.aiter_lines():
        if not line.startswith("data: "):
            continue
        payload = line.removeprefix("data: ")
        if payload == "[DONE]":
            break
        delta = json.loads(payload)["choices"][0]["delta"]
        if "content" in delta:
            text_parts.append(delta["content"])
            if on_token:
                await on_token(delta["content"])
        for call in delta.get("tool_calls") or []:
            tool_call = ToolCallOut(
                id=call["id"],
                name=call["function"]["name"],
                arguments=call["function"]["arguments"],
            )
    if tool_call:
        return LLMReply(tool_call=tool_call)
    if text_parts:
        return LLMReply(text="".join(text_parts))
    raise _RetryableError("stream ended without an answer")
