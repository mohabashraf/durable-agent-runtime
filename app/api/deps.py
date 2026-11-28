"""Shared request dependencies: the pool and the calling tenant."""

from typing import Annotated

import asyncpg
from fastapi import Depends, Header, HTTPException, Request


def get_pool(request: Request) -> asyncpg.Pool:
    return request.app.state.pool


Pool = Annotated[asyncpg.Pool, Depends(get_pool)]


async def current_tenant(
    pool: Pool,
    x_tenant_id: Annotated[str | None, Header()] = None,
) -> str:
    """A1: the tenant comes from X-Tenant-Id and must exist."""
    if not x_tenant_id:
        raise HTTPException(401, "X-Tenant-Id header is required")
    exists = await pool.fetchval(
        "SELECT 1 FROM tenants WHERE id = $1", x_tenant_id
    )
    if not exists:
        raise HTTPException(401, "unknown tenant")
    return x_tenant_id


Tenant = Annotated[str, Depends(current_tenant)]
