"""HTTP API entry point."""

from contextlib import asynccontextmanager

import redis.asyncio as redis
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app import db
from app.api import approvals, conversations
from app.config import Settings
from app.streaming import ReplyStream


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.pool = await db.create_pool(settings.database_url)
        await db.apply_schema(app.state.pool)
        app.state.redis = redis.from_url(
            settings.redis_url, socket_connect_timeout=1
        )
        app.state.stream = ReplyStream(
            app.state.redis, settings.stream_ttl_seconds
        )
        try:
            yield
        finally:
            await app.state.redis.aclose()
            await app.state.pool.close()

    app = FastAPI(title="Durable agent runtime", lifespan=lifespan)
    app.state.settings = settings
    app.include_router(conversations.router)
    app.include_router(approvals.router)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        checks = {
            "postgres": await _check(app.state.pool.fetchval("SELECT 1")),
            "redis": await _check(app.state.redis.ping()),
        }
        healthy = all(value == "ok" for value in checks.values())
        body = {"status": "ok" if healthy else "error", **checks}
        return JSONResponse(body, status_code=200 if healthy else 503)

    return app


async def _check(probe) -> str:
    # A health check reports any failure instead of raising it.
    try:
        await probe
    except Exception:
        return "error"
    return "ok"


app = create_app()
