"""Claiming, leases, heartbeats and fencing (D9, D11, FR2, FR3)."""

import asyncio
import uuid

import pytest

from app import db
from app.worker.lease import (
    Claim,
    LeaseLostError,
    claim_runs,
    fenced,
    heartbeat,
)

pytestmark = pytest.mark.integration

LEASE = 15


async def make_runs(pool, count, status="queued"):
    """``count`` runs, each in its own conversation, oldest first."""
    await pool.execute(
        "INSERT INTO tenants (id, refund_approval_limit, allowed_tools) "
        "VALUES ('t', 10000, ARRAY['lookup_order']) ON CONFLICT DO NOTHING"
    )
    run_ids = []
    for index in range(count):
        conversation_id, run_id = uuid.uuid4(), uuid.uuid4()
        await pool.execute(
            "INSERT INTO conversations (id, tenant_id) VALUES ($1, 't')",
            conversation_id,
        )
        await pool.execute(
            "INSERT INTO runs (id, conversation_id, status, created_at) "
            "VALUES ($1, $2, $3, now() - make_interval(secs => $4))",
            run_id,
            conversation_id,
            status,
            float(count - index),
        )
        run_ids.append(run_id)
    return run_ids


async def run_row(pool, run_id):
    return await pool.fetchrow(
        "SELECT status, lease_owner, lease_epoch, "
        "lease_expires_at - now() AS remaining FROM runs WHERE id = $1",
        run_id,
    )


async def expire(pool, run_id):
    await pool.execute(
        "UPDATE runs SET lease_expires_at = now() - interval '1 second' "
        "WHERE id = $1",
        run_id,
    )


# --- claiming -------------------------------------------------------------


async def test_claim_takes_a_queued_run_and_leases_it(pool):
    [run_id] = await make_runs(pool, 1)

    claims = await claim_runs(pool, "w1", limit=5, lease_seconds=LEASE)

    assert [c.run_id for c in claims] == [run_id]
    assert claims[0].epoch == 1
    row = await run_row(pool, run_id)
    assert row["status"] == "running"
    assert row["lease_owner"] == "w1"
    assert row["lease_epoch"] == 1
    assert 14 <= row["remaining"].total_seconds() <= 15


async def test_claim_returns_the_conversation_id(pool):
    [run_id] = await make_runs(pool, 1)

    [claim] = await claim_runs(pool, "w1", limit=1, lease_seconds=LEASE)

    conversation_id = await pool.fetchval(
        "SELECT conversation_id FROM runs WHERE id = $1", run_id
    )
    assert claim.conversation_id == conversation_id


async def test_claim_takes_oldest_runs_first_up_to_the_limit(pool):
    run_ids = await make_runs(pool, 5)

    claims = await claim_runs(pool, "w1", limit=2, lease_seconds=LEASE)

    assert [c.run_id for c in claims] == run_ids[:2]


async def test_claim_with_no_free_slots_claims_nothing(pool):
    await make_runs(pool, 3)

    assert await claim_runs(pool, "w1", limit=0, lease_seconds=LEASE) == []
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM runs WHERE status = 'running'"
        )
        == 0
    )


@pytest.mark.parametrize("status", ["waiting_approval", "completed", "failed"])
async def test_claim_ignores_runs_that_are_not_claimable(pool, status):
    await make_runs(pool, 1, status=status)

    assert await claim_runs(pool, "w1", limit=5, lease_seconds=LEASE) == []


async def test_claim_ignores_runs_with_a_live_lease(pool):
    await make_runs(pool, 1)
    await claim_runs(pool, "w1", limit=1, lease_seconds=LEASE)

    assert await claim_runs(pool, "w2", limit=1, lease_seconds=LEASE) == []


async def test_t17_expired_lease_is_reclaimed_with_a_higher_epoch(pool):
    [run_id] = await make_runs(pool, 1)
    [first] = await claim_runs(pool, "w1", limit=1, lease_seconds=LEASE)
    await expire(pool, run_id)  # w1 died: its heartbeats stopped

    [second] = await claim_runs(pool, "w2", limit=1, lease_seconds=LEASE)

    assert second.run_id == run_id
    assert second.epoch == first.epoch + 1
    row = await run_row(pool, run_id)
    assert row["lease_owner"] == "w2"
    assert row["lease_epoch"] == 2


async def test_t12_concurrent_workers_never_claim_the_same_run(
    test_database_url, pool
):
    # Five worker processes (separate pools) race for 50 runs.
    run_ids = await make_runs(pool, 50)
    pools = [await db.create_pool(test_database_url) for _ in range(5)]
    try:
        batches = await asyncio.gather(
            *(
                claim_runs(p, f"w{i}", limit=20, lease_seconds=LEASE)
                for i, p in enumerate(pools)
                for _ in range(2)
            )
        )
    finally:
        for p in pools:
            await p.close()

    claimed = [c.run_id for batch in batches for c in batch]
    assert len(claimed) == len(set(claimed)), "a run was claimed twice"
    assert set(claimed) == set(run_ids)
    epochs = await pool.fetch("SELECT DISTINCT lease_epoch FROM runs")
    assert [r["lease_epoch"] for r in epochs] == [1]


# --- heartbeat ------------------------------------------------------------


async def test_t53_one_heartbeat_renews_every_lease_of_the_worker(pool):
    run_ids = await make_runs(pool, 3)
    claims = await claim_runs(pool, "w1", limit=3, lease_seconds=LEASE)
    await pool.execute(
        "UPDATE runs SET lease_expires_at = now() + interval '2 seconds'"
    )

    held = await heartbeat(pool, "w1", claims, lease_seconds=LEASE)

    assert held == set(run_ids)
    for run_id in run_ids:
        remaining = (await run_row(pool, run_id))["remaining"]
        assert remaining.total_seconds() > 14


async def test_heartbeat_reports_runs_taken_over_by_another_worker(pool):
    [run_id] = await make_runs(pool, 1)
    claims = await claim_runs(pool, "w1", limit=1, lease_seconds=LEASE)
    await expire(pool, run_id)
    await claim_runs(pool, "w2", limit=1, lease_seconds=LEASE)

    held = await heartbeat(pool, "w1", claims, lease_seconds=LEASE)

    assert held == set()
    assert (await run_row(pool, run_id))["lease_owner"] == "w2"


async def test_heartbeat_does_not_renew_runs_no_longer_running(pool):
    [run_id] = await make_runs(pool, 1)
    claims = await claim_runs(pool, "w1", limit=1, lease_seconds=LEASE)
    await pool.execute(
        "UPDATE runs SET status = 'waiting_approval' WHERE id = $1", run_id
    )

    assert await heartbeat(pool, "w1", claims, lease_seconds=LEASE) == set()


async def test_heartbeat_with_nothing_held_is_a_no_op(pool):
    assert await heartbeat(pool, "w1", [], lease_seconds=LEASE) == set()


# --- fencing --------------------------------------------------------------


async def test_fenced_write_with_current_epoch_commits(pool):
    [run_id] = await make_runs(pool, 1)
    [claim] = await claim_runs(pool, "w1", limit=1, lease_seconds=LEASE)

    async with fenced(pool, claim) as conn:
        await conn.execute(
            "UPDATE runs SET updated_at = 'epoch' WHERE id = $1", run_id
        )

    stamp = await pool.fetchval(
        "SELECT extract(epoch FROM updated_at) FROM runs WHERE id = $1",
        run_id,
    )
    assert stamp == 0


async def test_t18_zombie_write_with_stale_epoch_is_rejected(pool):
    [run_id] = await make_runs(pool, 1)
    [zombie] = await claim_runs(pool, "w1", limit=1, lease_seconds=LEASE)
    await expire(pool, run_id)  # w1 froze longer than its lease
    [current] = await claim_runs(pool, "w2", limit=1, lease_seconds=LEASE)

    with pytest.raises(LeaseLostError):
        async with fenced(pool, zombie) as conn:
            await conn.execute(
                "INSERT INTO run_steps (run_id, seq, kind, status, input) "
                "VALUES ($1, 1, 'llm', 'started', '{}')",
                run_id,
            )

    async with fenced(pool, current) as conn:
        await conn.execute("SELECT 1")
    assert await pool.fetchval("SELECT count(*) FROM run_steps") == 0


async def test_fenced_rejects_a_run_that_is_no_longer_running(pool):
    [run_id] = await make_runs(pool, 1)
    [claim] = await claim_runs(pool, "w1", limit=1, lease_seconds=LEASE)
    await pool.execute(
        "UPDATE runs SET status = 'completed' WHERE id = $1", run_id
    )

    with pytest.raises(LeaseLostError):
        async with fenced(pool, claim):
            pass


async def test_fenced_rolls_back_when_the_body_fails(pool):
    [run_id] = await make_runs(pool, 1)
    [claim] = await claim_runs(pool, "w1", limit=1, lease_seconds=LEASE)

    with pytest.raises(RuntimeError):
        async with fenced(pool, claim) as conn:
            await conn.execute(
                "UPDATE runs SET lease_owner = 'tampered' WHERE id = $1",
                run_id,
            )
            raise RuntimeError("boom")

    assert (await run_row(pool, run_id))["lease_owner"] == "w1"


async def test_fenced_holds_the_run_row_lock_until_commit(pool):
    # A takeover can't slip in between the fence check and the write:
    # while the fenced transaction holds the row, claims skip it.
    [run_id] = await make_runs(pool, 1)
    [claim] = await claim_runs(pool, "w1", limit=1, lease_seconds=LEASE)
    await expire(pool, run_id)

    async with fenced(pool, claim):
        during = await claim_runs(pool, "w2", limit=1, lease_seconds=LEASE)
    after = await claim_runs(pool, "w2", limit=1, lease_seconds=LEASE)

    assert during == []
    assert after == [Claim(run_id, 2, claim.conversation_id)]
