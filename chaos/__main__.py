"""Entry point: ``python -m chaos`` (run by the compose ``chaos`` service).

Talks to the stack over HTTP, to Postgres for the audit, and to the
Docker Engine API (mounted socket) to kill workers. Exits 1 on failure.
"""

import asyncio
import json
import os
import socket
import sys

import asyncpg
import httpx

from app import db
from chaos.docker import WorkerKiller
from chaos.runner import TENANT, ChaosConfig, run_chaos


async def main() -> int:  # pragma: no cover - wiring, see run_chaos()
    config = ChaosConfig.from_env()
    docker = httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds="/var/run/docker.sock"),
        base_url="http://docker",
    )
    project = await WorkerKiller.own_project(docker, socket.gethostname())
    pool: asyncpg.Pool = await db.create_pool(os.environ["DATABASE_URL"])
    api = httpx.AsyncClient(
        base_url=os.environ["API_URL"],
        headers={"X-Tenant-Id": TENANT},
        timeout=30,
    )
    payments = httpx.AsyncClient(base_url=os.environ["PAYMENTS_URL"])
    try:
        report, stats = await run_chaos(
            config, api, payments, pool, WorkerKiller(docker, project)
        )
    finally:
        await pool.close()
    print(report.render())
    print(json.dumps(stats, indent=2))
    return 0 if report.passed else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(asyncio.run(main()))
