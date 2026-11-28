"""Payments client against the real fake-payments service (D3, D15)."""

import random

import httpx
import pytest

from app.agent.payments_client import (
    PaymentRejectedError,
    PaymentsClient,
    PaymentUnavailableError,
)
from services.fake_payments.config import PaymentsConfig
from services.fake_payments.main import create_app

pytestmark = pytest.mark.integration


class NoSleep:
    def __init__(self):
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)


@pytest.fixture
def payments_db(tmp_path):
    return str(tmp_path / "payments.db")


async def _client(payments_db, sleep, **config):
    app = create_app(
        PaymentsConfig(db_path=payments_db, seed=1, **config), sleep=NoSleep()
    )
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://payments"
    )
    client = PaymentsClient(http, sleep=sleep, rng=random.Random(1))
    return client, http, app, lifespan


async def _ledger(http):
    return (await http.get("/ledger")).json()["refunds"]


async def test_refund_returns_the_refund(payments_db):
    client, http, _, lifespan = await _client(payments_db, NoSleep())
    try:
        refund = await client.refund("run:4", "1001", 8000)
        assert refund["refund_id"].startswith("re_")
        assert refund["amount"] == 8000
    finally:
        await lifespan.__aexit__(None, None, None)


async def test_retrying_with_the_same_key_returns_the_same_refund(payments_db):
    client, http, _, lifespan = await _client(payments_db, NoSleep())
    try:
        first = await client.refund("run:4", "1001", 8000)
        second = await client.refund("run:4", "1001", 8000)
        assert first == second
        assert len(await _ledger(http)) == 1
    finally:
        await lifespan.__aexit__(None, None, None)


async def test_commit_then_500_is_retried_without_paying_twice(payments_db):
    # The nasty case: the provider paid, then failed to answer.
    sleep = NoSleep()
    client, http, _, lifespan = await _client(
        payments_db, sleep, fail_after_commit_rate=1.0, hang_seconds=0
    )
    try:
        with pytest.raises(PaymentUnavailableError):
            await client.refund("run:4", "1001", 8000)
        assert len(await _ledger(http)) == 1
        assert len(sleep.calls) == 2  # three attempts, two waits
    finally:
        await lifespan.__aexit__(None, None, None)

    healthy, http, _, lifespan = await _client(payments_db, NoSleep())
    try:
        refund = await healthy.refund("run:4", "1001", 8000)
        assert refund["amount"] == 8000
        assert len(await _ledger(http)) == 1
    finally:
        await lifespan.__aexit__(None, None, None)


async def test_transient_failure_before_commit_is_retried(payments_db):
    def flaky_then_ok():
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(503, json={"error": "busy"})
            return httpx.Response(201, json={"refund_id": "re_x"})

        return httpx.MockTransport(handler), calls

    transport, calls = flaky_then_ok()
    sleep = NoSleep()
    client = PaymentsClient(
        httpx.AsyncClient(transport=transport, base_url="http://p"),
        sleep=sleep,
        rng=random.Random(1),
    )

    refund = await client.refund("run:4", "1001", 8000)

    assert refund == {"refund_id": "re_x"}
    assert calls["n"] == 2
    assert len(sleep.calls) == 1


async def test_timeouts_and_connection_errors_are_retried():
    attempts = []

    def handler(request):
        attempts.append(request.headers["Idempotency-Key"])
        raise httpx.ConnectError("down")

    client = PaymentsClient(
        httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://p"
        ),
        sleep=NoSleep(),
        rng=random.Random(1),
    )

    with pytest.raises(PaymentUnavailableError):
        await client.refund("run:4", "1001", 8000)

    assert attempts == ["run:4"] * 3  # every attempt carries the same key


@pytest.mark.parametrize("status", [400, 409, 422])
async def test_client_errors_are_permanent(status):
    sleep = NoSleep()
    client = PaymentsClient(
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(status, json={"error": "nope"})
            ),
            base_url="http://p",
        ),
        sleep=sleep,
        rng=random.Random(1),
    )

    with pytest.raises(PaymentRejectedError, match="nope"):
        await client.refund("run:4", "1001", 8000)

    assert sleep.calls == []


async def test_non_json_error_body_is_still_reported():
    client = PaymentsClient(
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(422, text="bad amount")
            ),
            base_url="http://p",
        ),
        sleep=NoSleep(),
        rng=random.Random(1),
    )

    with pytest.raises(PaymentRejectedError, match="bad amount"):
        await client.refund("run:4", "1001", 8000)
