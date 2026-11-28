"""The run journal: one row per LLM call, tool call or approval (D10).

A step is written as ``started`` before its effect and ``completed``
with its output after. On resume, completed steps are replayed from
their recorded output and never executed again.
"""

import uuid
from dataclasses import dataclass

import asyncpg


@dataclass(frozen=True)
class Step:
    seq: int
    kind: str  # llm | tool | approval
    status: str  # started | completed | failed | superseded
    input: dict
    output: dict | None
    seen_up_to: int | None  # newest message seq the LLM saw (A11)


async def load_steps(executor, run_id: uuid.UUID) -> list[Step]:
    rows = await executor.fetch(
        "SELECT seq, kind, status, input, output, seen_up_to "
        "FROM run_steps WHERE run_id = $1 ORDER BY seq",
        run_id,
    )
    return [Step(**dict(row)) for row in rows]


def next_seq(steps: list[Step]) -> int:
    return max((step.seq for step in steps), default=0) + 1


async def insert_step(
    conn: asyncpg.Connection,
    run_id: uuid.UUID,
    seq: int,
    kind: str,
    status: str,
    input: dict,
    output: dict | None = None,
    seen_up_to: int | None = None,
) -> None:
    await conn.execute(
        "INSERT INTO run_steps "
        "(run_id, seq, kind, status, input, output, seen_up_to, "
        " completed_at) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, "
        "        CASE WHEN $4 = 'completed' THEN now() END)",
        run_id,
        seq,
        kind,
        status,
        input,
        output,
        seen_up_to,
    )


async def complete_step(
    conn: asyncpg.Connection,
    run_id: uuid.UUID,
    seq: int,
    output: dict,
    seen_up_to: int | None = None,
) -> None:
    await conn.execute(
        "UPDATE run_steps SET status = 'completed', output = $3, "
        "seen_up_to = COALESCE($4, seen_up_to), completed_at = now() "
        "WHERE run_id = $1 AND seq = $2",
        run_id,
        seq,
        output,
        seen_up_to,
    )


async def supersede_step(
    conn: asyncpg.Connection, run_id: uuid.UUID, seq: int
) -> None:
    """Drop a decision made before a newer customer message (A11)."""
    await conn.execute(
        "UPDATE run_steps SET status = 'superseded' "
        "WHERE run_id = $1 AND seq = $2",
        run_id,
        seq,
    )
