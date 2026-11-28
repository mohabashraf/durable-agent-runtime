"""Postgres pool and schema bootstrap."""

import json
from pathlib import Path

import asyncpg

ACTIVE_RUN_STATUSES = ("queued", "running", "waiting_approval")

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SEED_PATH = Path(__file__).with_name("seed.sql")

# Any constant works; all processes must agree on it.
_SCHEMA_LOCK_ID = 7_242_001

# Child tables first is not needed: TRUNCATE ... CASCADE handles order.
_TABLES = (
    "appointments",
    "refunds",
    "approvals",
    "run_steps",
    "messages",
    "runs",
    "conversations",
    "orders",
    "tenants",
)


async def _init_connection(conn: asyncpg.Connection) -> None:
    # jsonb in and out as plain Python dicts and lists.
    await conn.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
    )


async def create_pool(dsn: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        dsn, min_size=1, max_size=10, init=_init_connection
    )


async def apply_schema(pool: asyncpg.Pool) -> None:
    """Create tables and indexes if missing.

    The api and every worker call this on startup at the same moment.
    Concurrent ``CREATE ... IF NOT EXISTS`` can still collide in the
    catalog, so a transaction-scoped advisory lock serialises them.
    """
    schema = SCHEMA_PATH.read_text()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1)", _SCHEMA_LOCK_ID
            )
            await conn.execute(schema)


async def apply_seed(pool: asyncpg.Pool) -> None:
    """Demo tenant and orders (FR11); safe to run on every start."""
    await pool.execute(SEED_PATH.read_text())


async def truncate_all(pool: asyncpg.Pool) -> None:
    """Empty every table. Used by tests only."""
    await pool.execute(f"TRUNCATE {', '.join(_TABLES)} CASCADE")
