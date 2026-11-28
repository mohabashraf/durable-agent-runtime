"""Worker process entry point: ``python -m app.worker``.

Builds the pool and HTTP clients, then runs a Worker driving the agent
loop until SIGTERM or SIGINT. If anything fatal happens the process
exits; Docker restarts it and other workers pick up its runs (D11).
"""

import asyncio
import logging
import signal

import httpx
import redis.asyncio as redis
from prometheus_client import start_http_server

from app import db
from app.agent.llm_client import LLMClient
from app.agent.payments_client import PaymentsClient
from app.config import Settings
from app.logs import configure_logging
from app.streaming import ReplyStream
from app.telemetry import setup_tracing
from app.worker.loop import AgentLoop
from app.worker.main import Worker


async def serve(
    settings: Settings,
    stop: asyncio.Event,
    llm_http: httpx.AsyncClient | None = None,
    payments_http: httpx.AsyncClient | None = None,
) -> None:
    llm_http = llm_http or httpx.AsyncClient(
        base_url=settings.llm_url, timeout=30.0
    )
    payments_http = payments_http or httpx.AsyncClient(
        base_url=settings.payments_url, timeout=10.0
    )
    setup_tracing("worker", settings.otel_endpoint)
    if settings.log_json:
        configure_logging("worker")
    if settings.metrics_port:
        start_http_server(settings.metrics_port)  # scraped by Prometheus
    pool = await db.create_pool(settings.database_url)
    redis_client = redis.from_url(settings.redis_url)
    try:
        await db.apply_schema(pool)
        loop = AgentLoop(
            pool,
            settings,
            LLMClient(llm_http, max_attempts=settings.llm_max_attempts),
            PaymentsClient(payments_http),
            stream=ReplyStream(redis_client, settings.stream_ttl_seconds),
        )
        await Worker(pool, settings, loop.drive).run(stop)
    finally:
        await pool.close()
        await redis_client.aclose()
        await llm_http.aclose()
        await payments_http.aclose()


def main() -> None:  # pragma: no cover - process wiring, see serve()
    settings = Settings.from_env()
    if not settings.log_json:  # JSON logs are set up in serve()
        logging.basicConfig(level=logging.INFO)

    async def run() -> None:
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        await serve(settings, stop)

    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    main()
