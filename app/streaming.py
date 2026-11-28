"""Reply streaming through Redis Streams (D4, D13).

The worker appends events to ``run:{run_id}`` as the LLM writes; the API
reads them and forwards them over SSE. Redis entry ids double as SSE
event ids, so a reconnecting client resumes exactly where it stopped.

Events: ``token`` (a piece of reply text), ``reset`` (discard the text
shown so far for that step: it is being regenerated), ``done`` (the
reply is saved in Postgres), ``end`` (stop reading; carries the run
status). Nothing here is durable: Postgres holds every reply.
"""

import json
import uuid

import redis.asyncio as redis

# Streams of runs that never end (or crashed workers) still go away.
SAFETY_TTL_SECONDS = 3600


class ReplyStream:
    def __init__(self, client: redis.Redis, ttl_seconds: int = 300):
        self.redis = client
        self.ttl_seconds = ttl_seconds  # after the run ends

    @staticmethod
    def key(run_id: uuid.UUID) -> str:
        return f"run:{run_id}"

    async def token(self, run_id, step: int, text: str) -> None:
        await self._add(run_id, {"type": "token", "step": step, "text": text})

    async def reset(self, run_id, step: int) -> None:
        await self._add(run_id, {"type": "reset", "step": step})

    async def done(
        self, run_id, step: int | None, message_id: int, text: str
    ) -> None:
        fields = {"type": "done"}
        if step is not None:
            fields["step"] = step
        fields |= {"message_id": message_id, "text": text}
        await self._add(run_id, fields)

    async def end(self, run_id, status: str) -> None:
        await self._add(
            run_id, {"type": "end", "status": status}, self.ttl_seconds
        )

    async def read(
        self, run_id, after: str, block_ms: int
    ) -> list[tuple[str, dict]]:
        """Entries after ``after``; waits up to ``block_ms`` for new ones."""
        result = await self.redis.xread(
            {self.key(run_id): after}, block=block_ms
        )
        if not result:
            return []
        [(_, entries)] = result
        return [
            (
                _text(entry_id),
                {_text(k): json.loads(_text(v)) for k, v in fields.items()},
            )
            for entry_id, fields in entries
        ]

    async def _add(
        self, run_id, fields: dict, ttl: int = SAFETY_TTL_SECONDS
    ) -> None:
        key = self.key(run_id)
        async with self.redis.pipeline(transaction=False) as pipe:
            # Values are JSON so numbers come back as numbers.
            pipe.xadd(key, {k: json.dumps(v) for k, v in fields.items()})
            pipe.expire(key, ttl)
            await pipe.execute()


def format_sse(entry_id: str | None, fields: dict) -> str:
    """One SSE event. A synthesized event (no Redis entry) has no id."""
    data = {k: v for k, v in fields.items() if k != "type"}
    lines = [f"id: {entry_id}"] if entry_id else []
    lines += [f"event: {fields['type']}", f"data: {json.dumps(data)}"]
    return "\n".join(lines) + "\n\n"


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else value
