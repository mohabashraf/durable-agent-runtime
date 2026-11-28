"""Killing and restarting workers through the Docker Engine API."""

import json
import random

import httpx
import pytest

from chaos.docker import WorkerKiller

pytestmark = pytest.mark.unit

CONTAINERS = [
    {"Id": "w1", "State": "running", "Names": ["/hamis-worker-1"]},
    {"Id": "w2", "State": "running", "Names": ["/hamis-worker-2"]},
    {"Id": "w3", "State": "exited", "Names": ["/hamis-worker-3"]},
]


class FakeDocker:
    def __init__(self):
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(
            (request.method, request.url.path, dict(request.url.params))
        )
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=CONTAINERS)
        if request.url.path.startswith("/containers/self"):
            return httpx.Response(
                200,
                json={
                    "Config": {
                        "Labels": {"com.docker.compose.project": "hamis"}
                    }
                },
            )
        return httpx.Response(204)


async def no_sleep(seconds):
    pass


def killer(fake) -> WorkerKiller:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(fake), base_url="http://docker"
    )
    return WorkerKiller(
        http, project="hamis", rng=random.Random(1), sleep=no_sleep
    )


async def test_lists_only_running_workers_of_this_project():
    fake = FakeDocker()

    ids = await killer(fake).running_workers()

    assert ids == ["w1", "w2"]
    method, path, params = fake.calls[0]
    filters = json.loads(params["filters"])
    assert filters["label"] == [
        "com.docker.compose.project=hamis",
        "com.docker.compose.service=worker",
    ]


async def test_kill_once_sigkills_a_worker_then_starts_it_again():
    fake = FakeDocker()
    k = killer(fake)

    victim = await k.kill_once(down_seconds=1.0)

    assert victim in ("w1", "w2")
    actions = [(m, p, q) for m, p, q in fake.calls if m == "POST"]
    assert actions == [
        ("POST", f"/containers/{victim}/kill", {"signal": "SIGKILL"}),
        ("POST", f"/containers/{victim}/start", {}),
    ]
    assert k.kills == 1


async def test_kill_once_with_no_running_worker_does_nothing():
    fake = FakeDocker()
    backup = list(CONTAINERS)
    CONTAINERS[:] = [c for c in CONTAINERS if c["State"] != "running"]
    try:
        assert await killer(fake).kill_once(down_seconds=1.0) is None
    finally:
        CONTAINERS[:] = backup
    assert not [c for c in fake.calls if c[0] == "POST"]


async def test_project_can_be_read_from_the_chaos_containers_own_labels():
    fake = FakeDocker()
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(fake), base_url="http://docker"
    )

    project = await WorkerKiller.own_project(http, container_id="self")

    assert project == "hamis"
