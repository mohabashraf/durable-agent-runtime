"""fake-payments behaves like an external payment API (FR8, D3, D15)."""

import asyncio
import dataclasses

import httpx
import pytest

from services.fake_payments.config import PaymentsConfig
from services.fake_payments.main import create_app
from services.fake_payments.store import RefundStore

pytestmark = pytest.mark.integration


class RecordingSleep:
    """Stands in for asyncio.sleep so hang and latency tests are instant."""

    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
def config(tmp_path) -> PaymentsConfig:
    return PaymentsConfig(db_path=str(tmp_path / "payments.db"), seed=1)


@pytest.fixture
def sleep() -> RecordingSleep:
    return RecordingSleep()


@pytest.fixture
async def client(config, sleep):
    app = create_app(config, sleep=sleep)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://payments"
        ) as client:
            yield client


async def _refund(client, key="run-1:4", order_id="o-1", amount=8000, **kw):
    headers = {"Idempotency-Key": key} if key else {}
    headers.update(kw.pop("headers", {}))
    return await client.post(
        "/refunds",
        json={"order_id": order_id, "amount": amount},
        headers=headers,
    )


async def _ledger(client) -> list[dict]:
    response = await client.get("/ledger")
    assert response.status_code == 200
    return response.json()["refunds"]


async def test_refund_succeeds_and_returns_a_refund_id(client):
    response = await _refund(client)

    assert response.status_code == 201
    body = response.json()
    assert body["refund_id"].startswith("re_")
    assert body["order_id"] == "o-1"
    assert body["amount"] == 8000
    assert body["status"] == "succeeded"


async def test_t37_same_idempotency_key_returns_same_refund_once(client):
    first = await _refund(client)
    second = await _refund(client)

    assert second.status_code == 201
    assert second.json() == first.json()
    assert second.headers["Idempotent-Replayed"] == "true"
    assert len(await _ledger(client)) == 1


async def test_different_keys_are_different_refunds(client):
    await _refund(client, key="run-1:4")
    await _refund(client, key="run-2:4")

    assert len(await _ledger(client)) == 2


async def test_t38_fail_before_commit_leaves_no_refund(client):
    response = await _refund(client, headers={"X-Fault": "before_commit"})

    assert response.status_code == 503
    assert await _ledger(client) == []


async def test_t38_retry_after_fail_before_commit_pays_once(client):
    await _refund(client, headers={"X-Fault": "before_commit"})
    retry = await _refund(client)

    assert retry.status_code == 201
    assert len(await _ledger(client)) == 1


async def test_t38_fail_after_commit_pays_but_returns_500(client):
    response = await _refund(client, headers={"X-Fault": "after_commit_500"})

    assert response.status_code == 500
    assert len(await _ledger(client)) == 1


async def test_t38_retry_after_fail_after_commit_does_not_pay_again(client):
    failed = await _refund(client, headers={"X-Fault": "after_commit_500"})
    retry = await _refund(client)

    assert failed.status_code == 500
    assert retry.status_code == 201
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert len(await _ledger(client)) == 1


async def test_t38_hang_after_commit_pays_then_stalls(client, config, sleep):
    response = await _refund(client, headers={"X-Fault": "after_commit_hang"})

    assert sleep.calls == [config.hang_seconds]
    assert response.status_code == 500
    assert len(await _ledger(client)) == 1


async def test_t39_ledger_lists_every_refund_with_its_key(client):
    await _refund(client, key="run-1:4", order_id="o-1", amount=100)
    await _refund(client, key="run-2:6", order_id="o-2", amount=250)

    ledger = await _ledger(client)

    rows = [(r["idempotency_key"], r["order_id"], r["amount"]) for r in ledger]
    assert rows == [("run-1:4", "o-1", 100), ("run-2:6", "o-2", 250)]


async def test_t58_missing_idempotency_key_is_rejected(client):
    response = await _refund(client, key=None)

    assert response.status_code == 400
    assert await _ledger(client) == []


@pytest.mark.parametrize("amount", [80.5, 0, -100, "80"])
async def test_t59_amount_must_be_positive_integer_minor_units(client, amount):
    response = await _refund(client, amount=amount)

    assert response.status_code == 422
    assert await _ledger(client) == []


async def test_t60_same_key_with_different_body_is_a_conflict(client):
    await _refund(client, amount=8000)
    response = await _refund(client, amount=9000)

    assert response.status_code == 409
    ledger = await _ledger(client)
    assert [r["amount"] for r in ledger] == [8000]


async def test_t61_concurrent_retries_with_same_key_pay_once(client):
    responses = await asyncio.gather(*(_refund(client) for _ in range(10)))

    refund_ids = {r.json()["refund_id"] for r in responses}
    assert {r.status_code for r in responses} == {201}
    assert len(refund_ids) == 1
    assert len(await _ledger(client)) == 1


async def test_t62_refunds_survive_a_restart(config, sleep):
    for _ in range(2):  # second pass = the service restarted
        app = create_app(config, sleep=sleep)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://payments"
            ) as client:
                await _refund(client)
                ledger = await _ledger(client)

    assert len(ledger) == 1


async def test_unknown_fault_header_is_a_bad_request(client):
    response = await _refund(client, headers={"X-Fault": "explode"})

    assert response.status_code == 400


async def test_latency_is_applied_before_processing(config, sleep):
    slow = dataclasses.replace(config, latency_ms=250)
    app = create_app(slow, sleep=sleep)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://payments"
        ) as client:
            response = await _refund(client)

    assert response.status_code == 201
    assert sleep.calls == [0.25]


async def test_configured_rate_injects_faults_without_a_header(config, sleep):
    always_fail = dataclasses.replace(config, fail_before_commit_rate=1.0)
    app = create_app(always_fail, sleep=sleep)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://payments"
        ) as client:
            response = await _refund(client)
            ledger = await _ledger(client)

    assert response.status_code == 503
    assert ledger == []


async def test_healthz(client):
    response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_store_get_returns_none_for_unknown_key(tmp_path):
    store = RefundStore(str(tmp_path / "p.db"))
    try:
        assert store.get("nope") is None
    finally:
        store.close()
