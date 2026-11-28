"""Demo-only helpers, enabled with SEED_DEMO_DATA=1 (FR11).

Postman creates a fresh order per run so the collection can be run
again and again: a refunded order can't be refunded twice (FR9), so
reusing the seeded orders would make a second run fail.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.api.deps import Pool, Tenant

router = APIRouter(prefix="/demo")


class OrderIn(BaseModel):
    customer: str = Field(min_length=1)
    total: Annotated[int, Field(strict=True, gt=0)]  # minor units (A10)


@router.post("/orders", status_code=201)
async def create_order(body: OrderIn, pool: Pool, tenant: Tenant) -> dict:
    order_id = f"demo-{uuid.uuid4().hex[:8]}"
    await pool.execute(
        "INSERT INTO orders (id, tenant_id, customer, total) "
        "VALUES ($1, $2, $3, $4)",
        order_id,
        tenant,
        body.customer,
        body.total,
    )
    return {"id": order_id, "customer": body.customer, "total": body.total}
