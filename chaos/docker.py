"""Kill and restart worker containers via the Docker Engine API.

The chaos container mounts the Docker socket, so nothing runs on the
host. SIGKILL is a real crash: no cleanup, leases left to expire. The
worker is started again after a short outage. Crash-failpoint exits
(exit 1) are restarted by the compose restart policy instead.
"""

import asyncio
import json
import random

import httpx


class WorkerKiller:
    def __init__(
        self,
        http: httpx.AsyncClient,
        project: str,
        rng: random.Random | None = None,
        sleep=asyncio.sleep,
    ):
        self.http = http
        self.project = project
        self.rng = rng or random.Random()
        self._sleep = sleep
        self.kills = 0

    @staticmethod
    async def own_project(http: httpx.AsyncClient, container_id: str) -> str:
        """The compose project of the container we run in."""
        info = (await http.get(f"/containers/{container_id}/json")).json()
        return info["Config"]["Labels"]["com.docker.compose.project"]

    async def running_workers(self) -> list[str]:
        filters = {
            "label": [
                f"com.docker.compose.project={self.project}",
                "com.docker.compose.service=worker",
            ]
        }
        response = await self.http.get(
            "/containers/json", params={"filters": json.dumps(filters)}
        )
        return [c["Id"] for c in response.json() if c["State"] == "running"]

    async def kill_once(self, down_seconds: float) -> str | None:
        workers = await self.running_workers()
        if not workers:
            return None
        victim = self.rng.choice(workers)
        await self.http.post(
            f"/containers/{victim}/kill", params={"signal": "SIGKILL"}
        )
        self.kills += 1
        await self._sleep(down_seconds)
        await self.http.post(f"/containers/{victim}/start")
        return victim
