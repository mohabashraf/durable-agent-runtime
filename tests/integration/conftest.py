"""Fixtures for API tests: a running app on the test database."""

import dataclasses
import os
import uuid

import httpx
import pytest

from app.api.main import create_app
from app.config import Settings
from tests.integration.agent_env import EnvContext


@pytest.fixture
async def seeded(pool):
    """Two tenants, so isolation can be tested."""
    await pool.execute(
        "INSERT INTO tenants (id, refund_approval_limit, allowed_tools) "
        "VALUES ('shop-a', 10000, ARRAY['lookup_order', 'issue_refund']), "
        "       ('shop-b', 10000, ARRAY['lookup_order'])"
    )
    return pool


@pytest.fixture
async def api(seeded, test_database_url):
    """An HTTP client for the api, acting as tenant shop-a by default."""
    settings = dataclasses.replace(
        Settings.from_env(os.environ), database_url=test_database_url
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://api",
            headers={"X-Tenant-Id": "shop-a"},
        ) as client:
            yield client


async def new_conversation(api, tenant="shop-a") -> str:
    response = await api.post(
        "/conversations", headers={"X-Tenant-Id": tenant}
    )
    assert response.status_code == 201
    return response.json()["id"]


async def send(api, conversation_id, content="hello", client_id=None):
    return await api.post(
        f"/conversations/{conversation_id}/messages",
        json={
            "content": content,
            "client_message_id": client_id or str(uuid.uuid4()),
        },
    )


# --- agent loop fixtures -------------------------------------------


@pytest.fixture
async def shop(pool):
    await pool.execute(
        "INSERT INTO tenants (id, refund_approval_limit, allowed_tools) "
        "VALUES ('shop-a', 10000, "
        "        ARRAY['lookup_order', 'issue_refund', 'book_appointment']),"
        "       ('shop-b', 10000, ARRAY['lookup_order', 'issue_refund'])"
    )
    await pool.execute(
        "INSERT INTO orders (id, tenant_id, customer, total) VALUES "
        "('1001', 'shop-a', 'Ana', 8000), "
        "('2002', 'shop-a', 'Ben', 50000), "
        "('3003', 'shop-b', 'Cy', 4000)"
    )
    return pool


@pytest.fixture
async def env(shop, tmp_path):
    async with EnvContext(shop, tmp_path) as environment:
        yield environment
