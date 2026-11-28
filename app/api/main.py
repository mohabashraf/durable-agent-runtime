"""HTTP API entry point."""

import logging
import time
from contextlib import asynccontextmanager

import redis.asyncio as redis
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import REGISTRY
from prometheus_client.exposition import choose_encoder

from app import db, metrics
from app.api import approvals, conversations, demo
from app.config import Settings
from app.logs import configure_logging
from app.streaming import ReplyStream
from app.telemetry import context_from, exemplar, setup_tracing, tracer

log = logging.getLogger(__name__)

# Scrapes and probes: counted, but not worth a trace each.
_UNTRACED = ("/metrics", "/healthz")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    setup_tracing("api", settings.otel_endpoint)
    if settings.log_json:
        configure_logging("api")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.pool = await db.create_pool(settings.database_url)
        await db.apply_schema(app.state.pool)
        if settings.seed_demo_data:
            await db.apply_seed(app.state.pool)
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
    if settings.seed_demo_data:
        app.include_router(demo.router)  # demo mode only (FR11)

    @app.middleware("http")
    async def observe(request: Request, call_next):
        """One span and one latency sample per request (FR10).

        The span continues an incoming ``traceparent``, so a client (or
        Postman) can choose the trace id it will look up later.
        """
        started = time.perf_counter()
        link = None
        if request.url.path in _UNTRACED:
            response = await call_next(request)
        else:
            with tracer.start_as_current_span(
                f"{request.method} {request.url.path}",
                context=context_from(dict(request.headers)),
            ) as span:
                response = await call_next(request)
                route = _route(request)
                span.update_name(f"{request.method} {route}")
                span.set_attribute("http.route", route)
                span.set_attribute("http.status_code", response.status_code)
                link = exemplar()  # latency sample -> this trace
                log.info(
                    "request",
                    extra={
                        "method": request.method,
                        "route": route,
                        "status": response.status_code,
                        "duration_ms": round(
                            (time.perf_counter() - started) * 1000, 2
                        ),
                    },
                )
        route = _route(request)
        metrics.HTTP_REQUESTS.labels(
            "api", route, request.method, str(response.status_code)
        ).inc()
        metrics.HTTP_LATENCY.labels("api", route, request.method).observe(
            time.perf_counter() - started, exemplar=link
        )
        return response

    @app.get("/metrics")
    async def prometheus_metrics(request: Request) -> Response:
        """Prometheus scrape; queue gauges are read from Postgres now."""
        pool = app.state.pool
        for status in (
            "queued",
            "running",
            "waiting_approval",
            "completed",
            "failed",
        ):
            metrics.RUNS_BY_STATUS.labels(status).set(0)
        for row in await pool.fetch(
            "SELECT status, count(*) AS n FROM runs GROUP BY status"
        ):
            metrics.RUNS_BY_STATUS.labels(row["status"]).set(row["n"])
        metrics.APPROVALS_PENDING.set(
            await pool.fetchval(
                "SELECT count(*) FROM approvals WHERE status = 'pending'"
            )
        )
        # OpenMetrics (asked for by Prometheus) carries exemplars.
        encoder, content_type = choose_encoder(
            request.headers.get("accept", "")
        )
        return Response(encoder(REGISTRY), media_type=content_type)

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


def _route(request: Request) -> str:
    """The route template, so ids don't explode label cardinality."""
    route = request.scope.get("route")
    return route.path if route else "unmatched"


async def _check(probe) -> str:
    # A health check reports any failure instead of raising it.
    try:
        await probe
    except Exception:
        return "error"
    return "ok"


app = create_app()
