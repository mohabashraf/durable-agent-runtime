"""Chaos runner end to end, in-process: traffic, faults, settle, audit."""

import asyncio
import dataclasses
import os
import random

import httpx
import pytest

from app.api.main import create_app
from app.config import Settings
from app.worker.main import Worker
from chaos.runner import ChaosConfig, run_chaos, wait_quiet
from services.fake_llm.config import LLMConfig
from services.fake_payments.config import PaymentsConfig
from tests.integration.agent_env import EnvContext, start_run

pytestmark = pytest.mark.integration


class FakeKiller:
    """Stands in for Docker: counts kills, crashes nothing."""

    def __init__(self):
        self.kills = 0

    async def kill_once(self, down_seconds):
        self.kills += 1
        return "w-fake"


async def test_chaos_lite_with_faults_passes_the_audit(
    pool, test_database_url, tmp_path
):
    faulty_llm = LLMConfig(
        seed=3,
        token_delay_ms=0,
        extra_lookup_rate=0.1,
        rate_limit_rate=0.1,
        bad_json_rate=0.05,
    )
    faulty_payments = PaymentsConfig(
        db_path=str(tmp_path / "payments.db"),
        seed=3,
        fail_before_commit_rate=0.1,
        fail_after_commit_rate=0.1,
        hang_seconds=0,
    )
    settings = dataclasses.replace(
        Settings.from_env(os.environ),
        database_url=test_database_url,
        lease_seconds=2,
        heartbeat_seconds=1,
        poll_interval_ms=20,
    )
    api_app = create_app(settings)
    async with (
        EnvContext(
            pool,
            tmp_path,
            llm_config=faulty_llm,
            payments_config=faulty_payments,
        ) as env,
        api_app.router.lifespan_context(api_app),
    ):
        stop = asyncio.Event()
        workers = [
            asyncio.create_task(
                Worker(
                    pool,
                    settings,
                    env.loop(lease_seconds=2, heartbeat_seconds=1).drive,
                    worker_id=f"w{i}",
                ).run(stop)
            )
            for i in range(2)
        ]
        api = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app),
            base_url="http://api",
            headers={"X-Tenant-Id": "chaos"},
        )
        killer = FakeKiller()
        try:
            report, stats = await run_chaos(
                ChaosConfig(
                    conversations=16,
                    seed=3,
                    batch="t",
                    kill_interval=0.2,
                    storm_seconds=0.6,
                    settle_timeout=60,
                    poll_seconds=0.1,
                ),
                api=api,
                payments=env.payments_http,
                pool=pool,
                killer=killer,
            )
        finally:
            stop.set()
            await asyncio.gather(*workers)

    print(report.render())
    assert report.passed, report.render()
    assert stats["conversations"] == 16
    assert stats["runs"] >= 16
    assert stats["refunds_paid"] >= 1
    assert stats["kills"] == killer.kills >= 1
    assert stats["approvals_decided"] >= 1
    taken_over = await pool.fetchval(
        "SELECT count(*) FROM runs WHERE lease_epoch > 1"
    )
    assert stats["runs_reclaimed"] == taken_over


async def test_wait_quiet_gives_up_when_a_run_never_finishes(pool, shop):
    _, conversation_id = await start_run(pool, "hello")  # nobody drives it

    settled = await wait_quiet(
        pool, [conversation_id], timeout=0.3, poll_seconds=0.05
    )

    assert settled is False


async def test_wait_quiet_returns_once_everything_is_finished(pool, shop):
    run_id, conversation_id = await start_run(pool, "hello")
    await pool.execute(
        "UPDATE runs SET status = 'completed' WHERE id = $1", run_id
    )

    settled = await wait_quiet(
        pool, [conversation_id], timeout=5, poll_seconds=0.05
    )

    assert settled is True


def test_config_reads_its_settings_from_the_environment():
    config = ChaosConfig.from_env(
        {
            "CHAOS_CONVERSATIONS": "40",
            "CHAOS_SEED": "9",
            "CHAOS_KILL_INTERVAL": "1.5",
            "CHAOS_SETTLE_TIMEOUT": "90",
            "CHAOS_STORM_SECONDS": "12",
        }
    )

    assert (config.conversations, config.seed) == (40, 9)
    assert (config.kill_interval, config.settle_timeout) == (1.5, 90.0)
    assert config.storm_seconds == 12.0
    assert config.batch  # unique per run so repeated runs do not collide


def test_default_batch_differs_between_runs():
    random.seed()
    assert ChaosConfig.from_env({}).batch != ChaosConfig.from_env({}).batch


async def test_chaos_without_a_killer_still_audits(pool, tmp_path):
    async with EnvContext(pool, tmp_path) as env:
        settings = dataclasses.replace(
            Settings.from_env(os.environ), poll_interval_ms=20
        )
        api_app = create_app(
            dataclasses.replace(settings, database_url=env_database(pool))
        )
        async with api_app.router.lifespan_context(api_app):
            stop = asyncio.Event()
            worker = asyncio.create_task(
                Worker(pool, settings, env.loop().drive, "w1").run(stop)
            )
            api = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api_app),
                base_url="http://api",
                headers={"X-Tenant-Id": "chaos"},
            )
            try:
                report, stats = await run_chaos(
                    ChaosConfig(
                        conversations=4,
                        seed=5,
                        batch="nk",
                        poll_seconds=0.05,
                        settle_timeout=30,
                    ),
                    api=api,
                    payments=env.payments_http,
                    pool=pool,
                )
            finally:
                stop.set()
                await worker

    assert report.passed, report.render()
    assert stats["kills"] == 0


def env_database(pool) -> str:
    return os.environ["DATABASE_URL"].rsplit("/", 1)[0] + "/agent_test"


async def test_the_storm_outlasts_the_sending_of_messages(pool, tmp_path):
    # Sending is fast; the work happens afterwards. Kills must continue
    # while runs are in flight, for at least storm_seconds.
    slow = LLMConfig(seed=2, token_delay_ms=30, extra_lookup_rate=0)
    async with EnvContext(pool, tmp_path, llm_config=slow) as env:
        settings = dataclasses.replace(
            Settings.from_env(os.environ),
            database_url=env_database(pool),
            poll_interval_ms=20,
        )
        api_app = create_app(settings)
        async with api_app.router.lifespan_context(api_app):
            stop = asyncio.Event()
            worker = asyncio.create_task(
                Worker(pool, settings, env.loop().drive, "w1").run(stop)
            )
            api = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api_app),
                base_url="http://api",
                headers={"X-Tenant-Id": "chaos"},
            )
            killer = FakeKiller()
            try:
                report, stats = await run_chaos(
                    ChaosConfig(
                        conversations=6,
                        seed=2,
                        batch="st",
                        kill_interval=0.1,
                        storm_seconds=0.6,
                        poll_seconds=0.05,
                        settle_timeout=30,
                    ),
                    api=api,
                    payments=env.payments_http,
                    pool=pool,
                    killer=killer,
                )
            finally:
                stop.set()
                await worker

    assert report.passed, report.render()
    assert killer.kills >= 4  # ~0.6 s of storm at one kill per 0.1 s
