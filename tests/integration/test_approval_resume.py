"""Resuming a run after a human decides on a refund (FR4, A11, D12)."""

import dataclasses
import os
import uuid

import httpx
import pytest

from app.api.main import create_app
from app.config import Settings
from tests.integration.agent_env import (
    SimulatedCrashError,
    claim,
    expire,
    replies,
    run_status,
    start_run,
    steps,
)
from tests.integration.test_checkpoints import customer_says

pytestmark = pytest.mark.integration


async def parked(env, text="Refund order #2002"):
    """Drive a $500 refund until it waits for approval (limit is $100)."""
    run_id, conversation_id = await start_run(env.pool, text)
    await env.loop().drive(await claim(env.pool, run_id))
    assert await run_status(env.pool, run_id) == "waiting_approval"
    approval_id = await env.pool.fetchval(
        "SELECT id FROM approvals WHERE run_id = $1", run_id
    )
    return run_id, conversation_id, approval_id


async def decide(pool, approval_id, status):
    """What POST /approvals/{id} does (tested in test_api_approvals)."""
    async with pool.acquire() as conn, conn.transaction():
        run_id = await conn.fetchval(
            "UPDATE approvals SET status = $2, decided_at = now() "
            "WHERE id = $1 RETURNING run_id",
            approval_id,
            status,
        )
        await conn.execute(
            "UPDATE runs SET status = 'queued' WHERE id = $1", run_id
        )


def kinds(journal):
    return [(s["kind"], s["status"]) for s in journal]


async def test_t22_approved_through_the_api_pays_once_and_replies(
    env, test_database_url
):
    run_id, conversation_id, approval_id = await parked(env)
    settings = dataclasses.replace(
        Settings.from_env(os.environ), database_url=test_database_url
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://api",
            headers={"X-Tenant-Id": "shop-a"},
        ) as api:
            response = await api.post(
                f"/approvals/{approval_id}", json={"decision": "approve"}
            )
    assert response.status_code == 200

    await env.loop().drive(await claim(env.pool, run_id, worker="w2"))

    ledger = await env.ledger()
    assert [(r["idempotency_key"], r["amount"]) for r in ledger] == [
        (f"{run_id}:5", 50000)
    ]
    journal = await steps(env.pool, run_id)
    assert kinds(journal)[3:] == [
        ("approval", "completed"),
        ("tool", "completed"),
        ("llm", "completed"),
    ]
    assert journal[3]["output"] == {"decision": "approved"}
    [reply] = await replies(env.pool, conversation_id)
    assert "$500.00" in reply
    assert await run_status(env.pool, run_id) == "completed"
    refund = await env.pool.fetchrow("SELECT status, amount FROM refunds")
    assert dict(refund) == {"status": "issued", "amount": 50000}


async def test_t22_crash_after_approved_payment_still_pays_once(env):
    run_id, conversation_id, approval_id = await parked(env)
    await decide(env.pool, approval_id, "approved")

    def crash():
        raise SimulatedCrashError

    with pytest.raises(SimulatedCrashError):
        await env.loop(crash=crash).drive(await claim(env.pool, run_id))
    await expire(env.pool, run_id)
    await env.loop().drive(await claim(env.pool, run_id, worker="w2"))

    assert len(await env.ledger()) == 1
    assert await run_status(env.pool, run_id) == "completed"
    assert len(await replies(env.pool, conversation_id)) == 1


async def test_t23_rejected_refund_is_not_paid_and_the_customer_is_told(env):
    run_id, conversation_id, approval_id = await parked(env)
    await decide(env.pool, approval_id, "rejected")

    await env.loop().drive(await claim(env.pool, run_id))

    assert await env.ledger() == []
    assert await env.pool.fetchval("SELECT count(*) FROM refunds") == 0
    journal = await steps(env.pool, run_id)
    assert journal[3]["output"] == {"decision": "rejected"}
    assert journal[4]["output"]["reason"] == "rejected_by_human"
    [reply] = await replies(env.pool, conversation_id)
    assert "reject" in reply.lower()
    assert await run_status(env.pool, run_id) == "completed"


async def test_t24_never_mind_while_waiting_wins_over_the_approval(env):
    run_id, conversation_id, approval_id = await parked(env)
    await customer_says(env.pool, conversation_id, "never mind, keep it")
    await decide(env.pool, approval_id, "approved")

    await env.loop().drive(await claim(env.pool, run_id))

    assert await env.ledger() == []
    assert await env.pool.fetchval("SELECT count(*) FROM refunds") == 0
    journal = await steps(env.pool, run_id)
    assert journal[2]["status"] == "superseded"  # the refund decision
    assert journal[3]["output"] == {
        "decision": "approved",
        "superseded": True,
    }
    assert await run_status(env.pool, run_id) == "completed"
    assert len(await replies(env.pool, conversation_id)) == 1


async def test_t24_policy_is_rechecked_after_a_long_wait(env):
    # While the run waited, $450 of the $500 order was refunded elsewhere.
    run_id, conversation_id, approval_id = await parked(env)
    other_run, _ = await start_run(env.pool, "hi")
    await env.pool.execute(
        "INSERT INTO refunds (run_id, step_seq, order_id, amount, status) "
        "VALUES ($1, 9, '2002', 45000, 'issued')",
        other_run,
    )
    await decide(env.pool, approval_id, "approved")

    await env.loop().drive(await claim(env.pool, run_id))

    assert await env.ledger() == []
    journal = await steps(env.pool, run_id)
    assert journal[4]["output"]["reason"] == "amount_exceeds_remaining"
    assert await run_status(env.pool, run_id) == "completed"


async def test_run_claimed_while_still_pending_goes_back_to_waiting(env):
    run_id, _, _ = await parked(env)
    await env.pool.execute(
        "UPDATE runs SET status = 'queued' WHERE id = $1", run_id
    )

    await env.loop().drive(await claim(env.pool, run_id))

    row = await env.pool.fetchrow(
        "SELECT status, lease_owner FROM runs WHERE id = $1", run_id
    )
    assert dict(row) == {"status": "waiting_approval", "lease_owner": None}
    assert await env.ledger() == []
    journal = await steps(env.pool, run_id)
    assert journal[-1]["kind"] == "approval"
    assert journal[-1]["status"] == "started"


async def test_each_approval_belongs_to_one_decision(env):
    # Two parked runs: deciding one leaves the other untouched.
    first, _, first_approval = await parked(env)
    second, _, _ = await parked(env)
    await decide(env.pool, first_approval, "approved")

    await env.loop().drive(await claim(env.pool, first))

    assert await run_status(env.pool, first) == "completed"
    assert await run_status(env.pool, second) == "waiting_approval"
    assert len(await env.ledger()) == 1


async def test_unknown_approval_id_has_no_effect(env):
    # Sanity: the decide helper only touches the given approval.
    run_id, _, _ = await parked(env)

    await decide(env.pool, uuid.uuid4(), "approved")

    assert await run_status(env.pool, run_id) == "waiting_approval"
