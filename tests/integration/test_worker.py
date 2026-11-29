"""The worker process: slots, heartbeats, lost leases (D11, D14, FR2)."""

import asyncio
import dataclasses

import pytest

from app.config import Settings
from app.worker.lease import LeaseLostError, claim_runs, fenced
from app.worker.main import Worker
from tests.integration.test_lease import expire, make_runs

pytestmark = pytest.mark.integration


class BlockingDriver:
    """Holds each run until the test releases it."""

    def __init__(self):
        self.started: list = []
        self.release = asyncio.Event()
        self.cancelled: list = []

    async def __call__(self, claim) -> None:
        self.started.append(claim.run_id)
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.append(claim.run_id)
            raise


def settings(**overrides) -> Settings:
    values = {"worker_slots": 3, "poll_interval_ms": 10, **overrides}
    return dataclasses.replace(Settings(), **values)


async def settle():
    """Let started tasks run up to their first await."""
    for _ in range(5):
        await asyncio.sleep(0)


async def test_t13_claims_only_up_to_its_free_slots(pool):
    await make_runs(pool, 5)
    driver = BlockingDriver()
    worker = Worker(pool, settings(), driver, worker_id="w1")

    first = await worker.claim_once()
    await settle()
    second = await worker.claim_once()

    assert len(first) == 3
    assert second == []
    assert worker.free_slots == 0
    assert len(driver.started) == 3
    await worker.shutdown()


async def test_t13_a_finished_run_frees_its_slot(pool):
    await make_runs(pool, 5)
    driver = BlockingDriver()
    worker = Worker(pool, settings(), driver, worker_id="w1")
    await worker.claim_once()
    await settle()

    driver.release.set()
    await settle()

    assert worker.free_slots == 3
    assert len(await worker.claim_once()) == 2
    await worker.shutdown()


async def test_heartbeat_keeps_every_held_lease_alive(pool):
    run_ids = await make_runs(pool, 2)
    worker = Worker(pool, settings(), BlockingDriver(), worker_id="w1")
    await worker.claim_once()
    await pool.execute(
        "UPDATE runs SET lease_expires_at = now() + interval '1 second'"
    )

    lost = await worker.heartbeat_once()

    assert lost == set()
    rows = await pool.fetch(
        "SELECT lease_expires_at - now() AS left FROM runs WHERE id = ANY($1)",
        run_ids,
    )
    assert all(r["left"].total_seconds() > 14 for r in rows)
    await worker.shutdown()


async def test_lost_lease_cancels_the_run_and_frees_the_slot(pool):
    [run_id] = await make_runs(pool, 1)
    driver = BlockingDriver()
    worker = Worker(pool, settings(), driver, worker_id="w1")
    await worker.claim_once()
    await settle()
    await expire(pool, run_id)
    await claim_runs(pool, "w2", limit=1, lease_seconds=15)  # takeover

    lost = await worker.heartbeat_once()
    await settle()

    assert lost == {run_id}
    assert driver.cancelled == [run_id]
    assert worker.free_slots == 3
    await worker.shutdown()


async def test_heartbeat_with_no_runs_does_nothing(pool):
    worker = Worker(pool, settings(), BlockingDriver(), worker_id="w1")

    assert await worker.heartbeat_once() == set()


@pytest.mark.parametrize(
    "error", [LeaseLostError("taken over"), RuntimeError("bug in driver")]
)
async def test_a_failing_driver_frees_its_slot_and_worker_carries_on(
    pool, error
):
    await make_runs(pool, 2)

    async def failing(claim):
        raise error

    worker = Worker(pool, settings(worker_slots=1), failing, worker_id="w1")

    await worker.claim_once()
    await settle()
    await worker.claim_once()
    await settle()

    assert worker.free_slots == 1
    running = await pool.fetchval(
        "SELECT count(*) FROM runs WHERE status = 'running'"
    )
    assert running == 2  # left for lease expiry, like a crash
    await worker.shutdown()


async def test_shutdown_cancels_runs_in_flight(pool):
    await make_runs(pool, 2)
    driver = BlockingDriver()
    worker = Worker(pool, settings(), driver, worker_id="w1")
    await worker.claim_once()
    await settle()

    await worker.shutdown()

    assert sorted(driver.cancelled) == sorted(driver.started)
    assert worker.free_slots == 3


async def test_run_loop_drives_all_queued_runs_to_completion(pool):
    run_ids = await make_runs(pool, 7)
    done = []

    async def completing(claim):
        async with fenced(pool, claim) as conn:
            await conn.execute(
                "UPDATE runs SET status = 'completed' WHERE id = $1",
                claim.run_id,
            )
        done.append(claim.run_id)

    worker = Worker(pool, settings(), completing, worker_id="w1")
    stop = asyncio.Event()
    loop = asyncio.create_task(worker.run(stop))

    async with asyncio.timeout(5):
        while len(done) < len(run_ids):
            await asyncio.sleep(0.01)
    stop.set()
    await loop

    assert sorted(done) == sorted(run_ids)
    statuses = await pool.fetch("SELECT DISTINCT status FROM runs")
    assert [r["status"] for r in statuses] == ["completed"]


async def test_default_worker_id_is_unique_per_worker(pool):
    first = Worker(pool, settings(), BlockingDriver())
    second = Worker(pool, settings(), BlockingDriver())

    assert first.worker_id != second.worker_id


async def test_run_finishing_during_the_heartbeat_does_not_crash_it(
    pool, monkeypatch
):
    # Race found in CI: a run completes (and leaves the worker's table)
    # while the heartbeat query is in flight. The heartbeat then sees it
    # as "not held" and must not trip over the missing entry.
    import app.worker.main as worker_main

    [run_id] = await make_runs(pool, 1)
    finish = asyncio.Event()

    async def completes_on_signal(claim):
        await finish.wait()
        async with fenced(pool, claim) as conn:
            await conn.execute(
                "UPDATE runs SET status = 'completed' WHERE id = $1",
                claim.run_id,
            )

    real_heartbeat = worker_main.heartbeat

    async def heartbeat_while_run_finishes(*args, **kwargs):
        finish.set()  # the run completes during the heartbeat ...
        for _ in range(50):
            await asyncio.sleep(0)
        return await real_heartbeat(*args, **kwargs)  # ... and is gone

    monkeypatch.setattr(worker_main, "heartbeat", heartbeat_while_run_finishes)
    worker = Worker(pool, settings(), completes_on_signal, worker_id="w1")
    await worker.claim_once()
    await settle()

    lost = await worker.heartbeat_once()

    assert lost == {run_id}  # reported, but nothing left to cancel
    assert worker.free_slots == 3
    await worker.shutdown()
