"""Approvals API (FR1, FR4, T07, T08)."""

import asyncio
import uuid

import pytest

from tests.integration.conftest import new_conversation, send

pytestmark = pytest.mark.integration


async def _waiting_approval(api, pool, tenant="shop-a", amount=15000):
    """A run parked in waiting_approval with a pending approval."""
    conversation_id = await new_conversation(api, tenant=tenant)
    sent = await api.post(
        f"/conversations/{conversation_id}/messages",
        json={"content": "refund", "client_message_id": str(uuid.uuid4())},
        headers={"X-Tenant-Id": tenant},
    )
    run_id = uuid.UUID(sent.json()["run_id"])
    approval_id = uuid.uuid4()
    await pool.execute(
        "UPDATE runs SET status = 'waiting_approval' WHERE id = $1", run_id
    )
    await pool.execute(
        "INSERT INTO approvals "
        "(id, run_id, step_seq, tenant_id, order_id, amount, status) "
        "VALUES ($1, $2, 3, $3, '1001', $4, 'pending')",
        approval_id,
        run_id,
        tenant,
        amount,
    )
    return approval_id, run_id


async def _run_status(pool, run_id) -> str:
    return await pool.fetchval("SELECT status FROM runs WHERE id = $1", run_id)


async def test_t07_lists_pending_approvals_for_the_tenant_only(api, seeded):
    mine, _ = await _waiting_approval(api, seeded, tenant="shop-a")
    await _waiting_approval(api, seeded, tenant="shop-b")

    response = await api.get("/approvals", params={"status": "pending"})

    assert response.status_code == 200
    items = response.json()["approvals"]
    assert [item["id"] for item in items] == [str(mine)]
    assert items[0]["amount"] == 15000
    assert items[0]["order_id"] == "1001"
    assert items[0]["status"] == "pending"


async def test_t07_status_filter_and_no_filter(api, seeded):
    decided, _ = await _waiting_approval(api, seeded)
    pending, _ = await _waiting_approval(api, seeded)
    await api.post(f"/approvals/{decided}", json={"decision": "approve"})

    only_pending = await api.get("/approvals", params={"status": "pending"})
    everything = await api.get("/approvals")

    assert [a["id"] for a in only_pending.json()["approvals"]] == [
        str(pending)
    ]
    assert {a["id"] for a in everything.json()["approvals"]} == {
        str(decided),
        str(pending),
    }


async def test_t07_invalid_status_filter_is_rejected(api):
    response = await api.get("/approvals", params={"status": "maybe"})

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("decision", "status"), [("approve", "approved"), ("reject", "rejected")]
)
async def test_deciding_records_it_and_requeues_the_run(
    api, seeded, decision, status
):
    approval_id, run_id = await _waiting_approval(api, seeded)

    response = await api.post(
        f"/approvals/{approval_id}", json={"decision": decision}
    )

    assert response.status_code == 200
    assert response.json() == {"id": str(approval_id), "status": status}
    row = await seeded.fetchrow(
        "SELECT status, decided_at FROM approvals WHERE id = $1", approval_id
    )
    assert row["status"] == status
    assert row["decided_at"] is not None
    assert await _run_status(seeded, run_id) == "queued"


async def test_t08_deciding_twice_is_a_conflict(api, seeded):
    approval_id, _ = await _waiting_approval(api, seeded)
    await api.post(f"/approvals/{approval_id}", json={"decision": "approve"})

    again = await api.post(
        f"/approvals/{approval_id}", json={"decision": "reject"}
    )

    assert again.status_code == 409
    status = await seeded.fetchval(
        "SELECT status FROM approvals WHERE id = $1", approval_id
    )
    assert status == "approved"


async def test_t08_concurrent_decisions_only_one_wins(api, seeded):
    # 20 staff click at once (more than the pool's 10 connections, so the
    # requests genuinely overlap in Postgres). Exactly one may win.
    approval_id, _ = await _waiting_approval(api, seeded)
    decisions = ["approve", "reject"] * 10

    responses = await asyncio.gather(
        *(
            api.post(f"/approvals/{approval_id}", json={"decision": d})
            for d in decisions
        )
    )

    codes = sorted(r.status_code for r in responses)
    assert codes == [200] + [409] * 19
    winner = next(r for r in responses if r.status_code == 200)
    stored = await seeded.fetchval(
        "SELECT status FROM approvals WHERE id = $1", approval_id
    )
    assert stored == winner.json()["status"]


async def test_t08_other_tenants_approval_is_404(api, seeded):
    theirs, run_id = await _waiting_approval(api, seeded, tenant="shop-b")

    response = await api.post(
        f"/approvals/{theirs}", json={"decision": "approve"}
    )

    assert response.status_code == 404
    assert await _run_status(seeded, run_id) == "waiting_approval"


async def test_unknown_approval_is_404(api):
    response = await api.post(
        f"/approvals/{uuid.uuid4()}", json={"decision": "approve"}
    )

    assert response.status_code == 404


async def test_invalid_decision_is_rejected(api, seeded):
    approval_id, _ = await _waiting_approval(api, seeded)

    response = await api.post(
        f"/approvals/{approval_id}", json={"decision": "maybe"}
    )

    assert response.status_code == 422


async def test_approvals_require_a_tenant(api):
    response = await api.get("/approvals", headers={"X-Tenant-Id": ""})

    assert response.status_code == 401


async def test_messages_still_work_after_approvals_listed(api):
    # Guards against routers clobbering each other's dependencies.
    conversation_id = await new_conversation(api)
    await api.get("/approvals")

    assert (await send(api, conversation_id)).status_code == 201
