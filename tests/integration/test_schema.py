import asyncio
import uuid

import asyncpg
import pytest

from app import db

pytestmark = pytest.mark.integration

EXPECTED_TABLES = {
    "tenants",
    "orders",
    "conversations",
    "messages",
    "runs",
    "run_steps",
    "approvals",
    "refunds",
    "appointments",
}


async def _seed_conversation(pool) -> uuid.UUID:
    conversation_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO tenants (id, refund_approval_limit, allowed_tools) "
        "VALUES ('t1', 10000, ARRAY['lookup_order'])"
    )
    await pool.execute(
        "INSERT INTO conversations (id, tenant_id) VALUES ($1, 't1')",
        conversation_id,
    )
    return conversation_id


async def _insert_run(pool, conversation_id, status) -> uuid.UUID:
    run_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO runs (id, conversation_id, status) VALUES ($1, $2, $3)",
        run_id,
        conversation_id,
        status,
    )
    return run_id


async def test_all_tables_exist(pool):
    rows = await pool.fetch(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'public'"
    )

    assert EXPECTED_TABLES <= {r["table_name"] for r in rows}


async def test_apply_schema_twice_is_harmless(pool):
    await db.apply_schema(pool)
    await db.apply_schema(pool)


async def test_concurrent_schema_apply_on_empty_database(fresh_database_url):
    # The api and three workers boot together against an EMPTY database
    # and all apply the schema at once. Separate pools = separate
    # processes. Without the advisory lock this collides in the catalog.
    for _ in range(5):
        pools = [await db.create_pool(fresh_database_url) for _ in range(4)]
        try:
            await asyncio.gather(*(db.apply_schema(p) for p in pools))
        finally:
            for p in pools:
                await p.close()
        await _drop_all_tables(fresh_database_url)


async def _drop_all_tables(dsn: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    finally:
        await conn.close()


async def test_truncate_all_empties_every_table(pool):
    await _seed_conversation(pool)

    await db.truncate_all(pool)

    assert await pool.fetchval("SELECT count(*) FROM tenants") == 0
    assert await pool.fetchval("SELECT count(*) FROM conversations") == 0


@pytest.mark.parametrize("active", ["queued", "running", "waiting_approval"])
async def test_second_active_run_per_conversation_is_rejected(pool, active):
    conversation_id = await _seed_conversation(pool)
    await _insert_run(pool, conversation_id, active)

    with pytest.raises(asyncpg.UniqueViolationError):
        await _insert_run(pool, conversation_id, "queued")


@pytest.mark.parametrize("finished", ["completed", "failed"])
async def test_new_run_allowed_after_previous_finished(pool, finished):
    conversation_id = await _seed_conversation(pool)
    await _insert_run(pool, conversation_id, finished)

    await _insert_run(pool, conversation_id, "queued")


async def test_unknown_run_status_is_rejected(pool):
    conversation_id = await _seed_conversation(pool)

    with pytest.raises(asyncpg.CheckViolationError):
        await _insert_run(pool, conversation_id, "paused")


async def test_duplicate_client_message_id_is_rejected(pool):
    conversation_id = await _seed_conversation(pool)
    insert = (
        "INSERT INTO messages "
        "(conversation_id, seq, role, content, client_message_id) "
        "VALUES ($1, $2, 'customer', 'hi', 'client-1')"
    )
    await pool.execute(insert, conversation_id, 1)

    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(insert, conversation_id, 2)


async def test_one_persisted_reply_per_run_step(pool):
    conversation_id = await _seed_conversation(pool)
    run_id = await _insert_run(pool, conversation_id, "running")
    insert = (
        "INSERT INTO messages "
        "(conversation_id, seq, role, content, run_id, step_seq) "
        "VALUES ($1, $2, 'assistant', 'done', $3, 4)"
    )
    await pool.execute(insert, conversation_id, 1, run_id)

    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(insert, conversation_id, 2, run_id)


async def test_negative_money_is_rejected(pool):
    with pytest.raises(asyncpg.CheckViolationError):
        await pool.execute(
            "INSERT INTO tenants (id, refund_approval_limit, allowed_tools) "
            "VALUES ('bad', -1, ARRAY[]::text[])"
        )
