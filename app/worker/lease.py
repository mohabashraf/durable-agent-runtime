"""Claiming runs, renewing leases, and fenced writes (D9, D11).

A worker *claims* a run by putting its name on it with a lease that
expires unless renewed by heartbeats. Each claim bumps ``lease_epoch``,
the fencing token: every write a worker makes goes through ``fenced()``,
which refuses if another worker has claimed the run since.
"""

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass

import asyncpg


@dataclass(frozen=True)
class Claim:
    run_id: uuid.UUID
    epoch: int  # the fencing token this worker must show on every write
    conversation_id: uuid.UUID


class LeaseLostError(Exception):
    """Another worker owns the run now; stop working on it."""


_CLAIM = """
UPDATE runs
SET status = 'running',
    lease_owner = $1,
    lease_epoch = lease_epoch + 1,
    lease_expires_at = now() + make_interval(secs => $3),
    updated_at = now()
WHERE id IN (
    SELECT id FROM runs
    WHERE status = 'queued'
       OR (status = 'running' AND lease_expires_at < now())
    ORDER BY created_at
    LIMIT $2
    FOR UPDATE SKIP LOCKED
)
RETURNING id, lease_epoch, conversation_id, created_at
"""

_HEARTBEAT = """
UPDATE runs
SET lease_expires_at = now() + make_interval(secs => $4)
WHERE lease_owner = $1
  AND status = 'running'
  AND (id, lease_epoch) IN (
      SELECT * FROM unnest($2::uuid[], $3::bigint[])
  )
RETURNING id
"""


async def claim_runs(
    pool: asyncpg.Pool, worker_id: str, limit: int, lease_seconds: int
) -> list[Claim]:
    """Claim up to ``limit`` runs: queued ones, or ones whose lease expired.

    ``SKIP LOCKED`` lets concurrent workers pass over rows another
    worker is claiming right now, so no run is ever claimed twice.
    """
    if limit <= 0:
        return []
    rows = await pool.fetch(_CLAIM, worker_id, limit, float(lease_seconds))
    rows = sorted(rows, key=lambda row: row["created_at"])
    return [
        Claim(row["id"], row["lease_epoch"], row["conversation_id"])
        for row in rows
    ]


async def heartbeat(
    pool: asyncpg.Pool,
    worker_id: str,
    claims: Sequence[Claim],
    lease_seconds: int,
) -> set[uuid.UUID]:
    """Renew every lease in one query. Returns the runs still held."""
    if not claims:
        return set()
    rows = await pool.fetch(
        _HEARTBEAT,
        worker_id,
        [claim.run_id for claim in claims],
        [claim.epoch for claim in claims],
        float(lease_seconds),
    )
    return {row["id"] for row in rows}


@asynccontextmanager
async def fenced(
    pool: asyncpg.Pool, claim: Claim
) -> AsyncIterator[asyncpg.Connection]:
    """A transaction that only proceeds if this claim still owns the run.

    The run row stays locked until commit, so a takeover can't slip in
    between the check and the writes.
    """
    async with pool.acquire() as conn, conn.transaction():
        owned = await conn.fetchval(
            "SELECT 1 FROM runs WHERE id = $1 AND lease_epoch = $2 "
            "AND status = 'running' FOR UPDATE",
            claim.run_id,
            claim.epoch,
        )
        if not owned:
            raise LeaseLostError(
                f"run {claim.run_id} is no longer held at epoch {claim.epoch}"
            )
        yield conn
