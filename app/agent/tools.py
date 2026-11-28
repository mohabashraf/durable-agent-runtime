"""Local tools and order facts. Refunds go through the payments client.

Local side effects (bookings) commit in the same transaction as the
journal step that records them, so they happen exactly once.
"""

import uuid
from datetime import datetime

import asyncpg

from app.agent.policy import OrderFacts


async def lookup_order(
    conn: asyncpg.Connection, tenant_id: str, order_id: str
) -> dict:
    """Read-only, scoped to the tenant: other shops' orders don't exist."""
    row = await conn.fetchrow(
        "SELECT id, customer, total, tenant_id FROM orders "
        "WHERE id = $1 AND tenant_id = $2",
        order_id,
        tenant_id,
    )
    if row is None:
        return {"error": "order not found"}
    return {
        "order_id": row["id"],
        "customer": row["customer"],
        "total": row["total"],
        "tenant_id": row["tenant_id"],
    }


async def book_appointment(
    conn: asyncpg.Connection,
    run_id: uuid.UUID,
    step_seq: int,
    tenant_id: str,
    slot: str,
) -> dict:
    """Idempotent by (run_id, step_seq): re-running books nothing new."""
    await conn.execute(
        "INSERT INTO appointments (run_id, step_seq, tenant_id, slot) "
        "VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
        run_id,
        step_seq,
        tenant_id,
        datetime.fromisoformat(slot),
    )
    return {"slot": slot, "booked": True}


async def order_facts(
    conn: asyncpg.Connection, order_ids: list[str]
) -> dict[str, OrderFacts]:
    """Lock the orders and read what is already refunded (D19).

    Rows are locked in id order so two runs can't deadlock. The lock is
    held until the caller's transaction commits its reservation.
    """
    if not order_ids:
        return {}
    orders = await conn.fetch(
        "SELECT id, tenant_id, total FROM orders WHERE id = ANY($1) "
        "ORDER BY id FOR UPDATE",
        order_ids,
    )
    refunded = dict(
        await conn.fetch(
            "SELECT order_id, sum(amount) FROM refunds "
            "WHERE order_id = ANY($1) AND status IN ('reserved', 'issued') "
            "GROUP BY order_id",
            order_ids,
        )
    )
    return {
        row["id"]: OrderFacts(
            order_id=row["id"],
            tenant_id=row["tenant_id"],
            total=row["total"],
            refunded=refunded.get(row["id"], 0),
        )
        for row in orders
    }
