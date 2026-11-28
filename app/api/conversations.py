"""Conversations and customer messages (FR1)."""

import logging
import uuid
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from app import metrics
from app.api.deps import Pool, Tenant
from app.db import ACTIVE_RUN_STATUSES
from app.streaming import format_sse
from app.telemetry import current_carrier, trace_id

log = logging.getLogger(__name__)

router = APIRouter()


class MessageIn(BaseModel):
    content: str = Field(min_length=1)
    client_message_id: str = Field(min_length=1)  # dedupe key (A7)


@router.post("/conversations", status_code=201)
async def create_conversation(pool: Pool, tenant: Tenant) -> dict:
    conversation_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO conversations (id, tenant_id) VALUES ($1, $2)",
        conversation_id,
        tenant,
    )
    return {"id": str(conversation_id)}


@router.post("/conversations/{conversation_id}/messages")
async def post_message(
    conversation_id: uuid.UUID, body: MessageIn, pool: Pool, tenant: Tenant
) -> JSONResponse:
    """Store a customer message and make sure a run will answer it.

    Everything happens under the conversation row lock (D18, D20):
    duplicates, sequence numbers and run creation can't interleave with
    another message or with a worker completing the run.
    """
    async with pool.acquire() as conn, conn.transaction():
        await _lock_conversation(conn, conversation_id, tenant)

        existing = await conn.fetchrow(
            "SELECT id, seq, role, content, created_at FROM messages "
            "WHERE conversation_id = $1 AND client_message_id = $2",
            conversation_id,
            body.client_message_id,
        )
        if existing:
            metrics.MESSAGES_RECEIVED.labels("true").inc()
            log.info(
                "message received",
                extra={
                    "conversation_id": str(conversation_id),
                    "duplicate": True,
                },
            )
            run_id = await _latest_run_id(conn, conversation_id)
            return _message_response(existing, run_id, False, status=200)

        seq = await conn.fetchval(
            "UPDATE conversations SET last_seq = last_seq + 1 "
            "WHERE id = $1 RETURNING last_seq",
            conversation_id,
        )
        message = await conn.fetchrow(
            "INSERT INTO messages "
            "(conversation_id, seq, role, content, client_message_id) "
            "VALUES ($1, $2, 'customer', $3, $4) "
            "RETURNING id, seq, role, content, created_at",
            conversation_id,
            seq,
            body.content,
            body.client_message_id,
        )
        run_id = await conn.fetchval(
            "SELECT id FROM runs "
            "WHERE conversation_id = $1 AND status = ANY($2::text[])",
            conversation_id,
            list(ACTIVE_RUN_STATUSES),
        )
        metrics.MESSAGES_RECEIVED.labels("false").inc()
        created = run_id is None
        if created:
            run_id = uuid.uuid4()
            # The worker continues this request's trace (D25).
            await conn.execute(
                "INSERT INTO runs (id, conversation_id, status, "
                "trace_context) VALUES ($1, $2, 'queued', $3)",
                run_id,
                conversation_id,
                current_carrier(),
            )
            metrics.RUNS_CREATED.inc()
        log.info(
            "message received",
            extra={
                "conversation_id": str(conversation_id),
                "run_id": str(run_id),
                "run_created": created,
                "duplicate": False,
            },
        )
        return _message_response(message, run_id, created, status=201)


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: uuid.UUID, pool: Pool, tenant: Tenant
) -> dict:
    owner = await pool.fetchval(
        "SELECT tenant_id FROM conversations WHERE id = $1", conversation_id
    )
    if owner != tenant:
        raise HTTPException(404, "conversation not found")

    messages = await pool.fetch(
        "SELECT id, seq, role, content, created_at FROM messages "
        "WHERE conversation_id = $1 ORDER BY seq",
        conversation_id,
    )
    run = await pool.fetchrow(
        "SELECT id, status FROM runs WHERE conversation_id = $1 "
        "ORDER BY created_at DESC LIMIT 1",
        conversation_id,
    )
    run_body = None
    if run:
        steps = await pool.fetch(
            "SELECT seq, kind, status, input, output FROM run_steps "
            "WHERE run_id = $1 ORDER BY seq",
            run["id"],
        )
        run_body = {
            "id": str(run["id"]),
            "status": run["status"],
            "steps": [dict(step) for step in steps],
        }
    return {
        "id": str(conversation_id),
        "messages": [_message_body(m) for m in messages],
        "run": run_body,
    }


@router.get("/conversations/{conversation_id}/stream")
async def stream_reply(
    conversation_id: uuid.UUID,
    request: Request,
    pool: Pool,
    tenant: Tenant,
    run_id: uuid.UUID | None = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    """SSE stream of a run's reply (FR5, D13).

    Replays from ``Last-Event-ID`` (browsers send it on reconnect), then
    follows live events until ``end``. If Redis has nothing new and the
    run has ended, or Redis is unreachable, the stream ends with the
    status from Postgres; the reply itself is always in Postgres (D4).
    """
    owner = await pool.fetchval(
        "SELECT tenant_id FROM conversations WHERE id = $1", conversation_id
    )
    if owner != tenant:
        raise HTTPException(404, "conversation not found")
    run = await pool.fetchval(
        "SELECT id FROM runs WHERE conversation_id = $1 "
        "AND ($2::uuid IS NULL OR id = $2) ORDER BY created_at DESC LIMIT 1",
        conversation_id,
        run_id,
    )
    if run is None:
        raise HTTPException(404, "no run to stream")
    stream = request.app.state.stream
    block_ms = request.app.state.settings.stream_block_ms

    async def events():
        after = last_event_id or "0"
        while True:
            try:
                entries = await stream.read(run, after, block_ms)
            except RedisError:
                status = await _run_status(pool, run)
                yield format_sse(
                    None,
                    {
                        "type": "end",
                        "status": status,
                        "stream_unavailable": True,
                    },
                )
                return
            for entry_id, fields in entries:
                yield format_sse(entry_id, fields)
                after = entry_id
                if fields["type"] == "end":
                    return
            if not entries:
                status = await _run_status(pool, run)
                if status in _STREAM_STOPS:
                    yield format_sse(None, {"type": "end", "status": status})
                    return

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


# A client stops listening once the run ends or waits for a human.
_STREAM_STOPS = ("completed", "failed", "waiting_approval")


async def _run_status(pool, run_id: uuid.UUID) -> str:
    return await pool.fetchval("SELECT status FROM runs WHERE id = $1", run_id)


async def _lock_conversation(
    conn: asyncpg.Connection, conversation_id: uuid.UUID, tenant: str
) -> None:
    found = await conn.fetchval(
        "SELECT 1 FROM conversations "
        "WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
        conversation_id,
        tenant,
    )
    if not found:
        raise HTTPException(404, "conversation not found")


async def _latest_run_id(
    conn: asyncpg.Connection, conversation_id: uuid.UUID
) -> uuid.UUID | None:
    return await conn.fetchval(
        "SELECT id FROM runs WHERE conversation_id = $1 "
        "ORDER BY created_at DESC LIMIT 1",
        conversation_id,
    )


def _message_body(row) -> dict:
    return {
        "id": row["id"],
        "seq": row["seq"],
        "role": row["role"],
        "content": row["content"],
        "created_at": row["created_at"].isoformat(),
    }


def _message_response(message, run_id, created: bool, status: int):
    return JSONResponse(
        {
            "message": _message_body(message),
            "run_id": str(run_id) if run_id else None,
            "run_created": created,
            "trace_id": trace_id(),  # look it up in Grafana / Tempo
        },
        status_code=status,
    )
