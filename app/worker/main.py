"""The worker process: claims runs into free slots and drives them (D14).

One asyncio loop drives many runs at once, because runs mostly wait on
the LLM, tools and the database. The worker:

* claims only as many runs as it has free slots (back-pressure),
* renews all its leases with one heartbeat query,
* cancels a run the moment its lease turns out to be lost.

If the driver crashes, the run is left as-is: its lease expires and
another worker resumes it from the journal, exactly like a process
crash.
"""

import asyncio
import logging
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable

import asyncpg

from app import metrics
from app.config import Settings
from app.worker.lease import Claim, LeaseLostError, claim_runs, heartbeat

log = logging.getLogger(__name__)

Driver = Callable[[Claim], Awaitable[None]]


class Worker:
    def __init__(
        self,
        pool: asyncpg.Pool,
        settings: Settings,
        driver: Driver,
        worker_id: str | None = None,
    ):
        self.pool = pool
        self.settings = settings
        self.worker_id = worker_id or (
            f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        )
        self._driver = driver
        self._running: dict[uuid.UUID, tuple[Claim, asyncio.Task]] = {}

    @property
    def free_slots(self) -> int:
        return self.settings.worker_slots - len(self._running)

    async def claim_once(self) -> list[Claim]:
        claims = await claim_runs(
            self.pool,
            self.worker_id,
            limit=self.free_slots,
            lease_seconds=self.settings.lease_seconds,
        )
        for claim in claims:
            task = asyncio.create_task(self._drive(claim))
            self._running[claim.run_id] = (claim, task)
            resumed = "true" if claim.epoch > 1 else "false"
            metrics.RUNS_CLAIMED.labels(resumed).inc()
            log.info(
                "run claimed",
                extra={
                    "run_id": str(claim.run_id),
                    "epoch": claim.epoch,
                    "resumed": claim.epoch > 1,
                    "worker": self.worker_id,
                },
            )
        metrics.ACTIVE_RUNS.set(len(self._running))
        return claims

    async def heartbeat_once(self) -> set[uuid.UUID]:
        """Renew all leases; cancel runs whose lease was lost."""
        claims = [claim for claim, _ in self._running.values()]
        if not claims:
            return set()
        held = await heartbeat(
            self.pool,
            self.worker_id,
            claims,
            lease_seconds=self.settings.lease_seconds,
        )
        lost = {claim.run_id for claim in claims} - held
        metrics.LEASES_LOST.inc(len(lost))
        for run_id in lost:
            entry = self._running.get(run_id)
            if entry is None:
                # Finished while the heartbeat was in flight: nothing to
                # cancel (and not a lost lease from our point of view).
                continue
            log.warning("lost lease on run %s, cancelling", run_id)
            entry[1].cancel()
        return lost

    async def run(self, stop: asyncio.Event) -> None:
        """Claim and heartbeat until ``stop`` is set, then shut down."""
        poll = self.settings.poll_interval_ms / 1000
        next_beat = time.monotonic()
        try:
            while not stop.is_set():
                if time.monotonic() >= next_beat:
                    await self.heartbeat_once()
                    next_beat = time.monotonic() + (
                        self.settings.heartbeat_seconds
                    )
                await self.claim_once()
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll)
                except TimeoutError:
                    pass
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        """Cancel runs in flight; their leases expire and others resume."""
        tasks = [task for _, task in self._running.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _drive(self, claim: Claim) -> None:
        try:
            await self._driver(claim)
        except LeaseLostError:
            log.warning(
                "run %s was taken over by another worker", claim.run_id
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("driver failed on run %s", claim.run_id)
        finally:
            self._running.pop(claim.run_id, None)
            metrics.ACTIVE_RUNS.set(len(self._running))
