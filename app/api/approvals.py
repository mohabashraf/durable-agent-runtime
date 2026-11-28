"""Human approval of refunds above the tenant limit (FR4)."""

import logging
import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.api.deps import Pool, Tenant

log = logging.getLogger(__name__)

router = APIRouter()

ApprovalStatus = Literal["pending", "approved", "rejected"]


class DecisionIn(BaseModel):
    decision: Literal["approve", "reject"]


@router.get("/approvals")
async def list_approvals(
    pool: Pool, tenant: Tenant, status: ApprovalStatus | None = None
) -> dict:
    rows = await pool.fetch(
        "SELECT id, run_id, step_seq, order_id, amount, status "
        "FROM approvals "
        "WHERE tenant_id = $1 AND ($2::text IS NULL OR status = $2) "
        "ORDER BY created_at",
        tenant,
        status,
    )
    return {
        "approvals": [
            {
                **dict(row),
                "id": str(row["id"]),
                "run_id": str(row["run_id"]),
            }
            for row in rows
        ]
    }


@router.post("/approvals/{approval_id}")
async def decide(
    approval_id: uuid.UUID, body: DecisionIn, pool: Pool, tenant: Tenant
) -> dict:
    """Record the decision and hand the run back to the workers.

    The row lock makes concurrent decisions take turns: the first wins,
    the second sees a decided approval and gets 409.
    """
    new_status = "approved" if body.decision == "approve" else "rejected"
    async with pool.acquire() as conn, conn.transaction():
        approval = await conn.fetchrow(
            "SELECT run_id, status FROM approvals "
            "WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
            approval_id,
            tenant,
        )
        if approval is None:
            raise HTTPException(404, "approval not found")
        if approval["status"] != "pending":
            raise HTTPException(409, f"approval already {approval['status']}")
        await conn.execute(
            "UPDATE approvals SET status = $1, decided_at = now() "
            "WHERE id = $2",
            new_status,
            approval_id,
        )
        await conn.execute(
            "UPDATE runs SET status = 'queued', updated_at = now() "
            "WHERE id = $1 AND status = 'waiting_approval'",
            approval["run_id"],
        )
    log.info(
        "approval decided",
        extra={
            "approval_id": str(approval_id),
            "run_id": str(approval["run_id"]),
            "decision": new_status,
        },
    )
    return {"id": str(approval_id), "status": new_status}
