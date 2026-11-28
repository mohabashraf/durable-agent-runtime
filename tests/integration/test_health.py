import dataclasses
import os

import httpx
import pytest

from app.api.main import create_app
from app.config import Settings

pytestmark = pytest.mark.integration


@pytest.fixture
def settings(test_database_url) -> Settings:
    return dataclasses.replace(
        Settings.from_env(os.environ), database_url=test_database_url
    )


async def _get_health(app) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        return await client.get("/healthz")


async def test_healthz_ok_when_postgres_and_redis_are_up(settings):
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        response = await _get_health(app)

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "postgres": "ok",
        "redis": "ok",
    }


async def test_healthz_503_when_redis_is_down(settings):
    unreachable = dataclasses.replace(settings, redis_url="redis://redis:1/0")
    app = create_app(unreachable)

    async with app.router.lifespan_context(app):
        response = await _get_health(app)

    assert response.status_code == 503
    assert response.json()["redis"] == "error"
    assert response.json()["postgres"] == "ok"


async def test_healthz_503_when_postgres_is_down(settings):
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        await app.state.pool.close()
        response = await _get_health(app)

    assert response.status_code == 503
    assert response.json()["postgres"] == "error"


async def test_startup_applies_the_schema(settings):
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        exists = await app.state.pool.fetchval(
            "SELECT to_regclass('public.runs') IS NOT NULL"
        )

    assert exists is True
