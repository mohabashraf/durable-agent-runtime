"""API metrics, trace ids and demo seed data (FR10, FR11, D25)."""

import dataclasses
import os
import uuid

import httpx
import pytest

from app.api.main import create_app
from app.config import Settings
from tests.integration.conftest import new_conversation, send

pytestmark = pytest.mark.integration

INCOMING = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


async def test_t79_metrics_cover_requests_and_queue_state(api, seeded):
    conversation_id = await new_conversation(api)
    await send(api, conversation_id, "hello")

    response = await api.get("/metrics")

    assert response.status_code == 200
    text = response.text
    assert (
        'http_requests_total{method="POST",'
        'route="/conversations/{conversation_id}/messages",'
        'service="api",status="201"}'
    ) in text
    assert "http_request_duration_seconds_bucket" in text
    assert 'runs_by_status{status="queued"} 1.0' in text
    assert "approvals_pending 0.0" in text
    assert 'messages_received_total{duplicate="false"}' in text


async def test_t79_metrics_need_no_tenant(api):
    response = await api.get("/metrics", headers={"X-Tenant-Id": ""})

    assert response.status_code == 200


async def test_t80_message_returns_a_trace_id_stored_on_the_run(
    api, seeded, spans
):
    conversation_id = await new_conversation(api)

    body = (await send(api, conversation_id, "hello")).json()

    assert len(body["trace_id"]) == 32
    context = await seeded.fetchval(
        "SELECT trace_context FROM runs WHERE id = $1",
        uuid.UUID(body["run_id"]),
    )
    assert context["traceparent"].split("-")[1] == body["trace_id"]
    names = [s.name for s in spans.get_finished_spans()]
    assert "POST /conversations/{conversation_id}/messages" in names


async def test_t80_an_incoming_traceparent_is_honoured(api, seeded):
    conversation_id = await new_conversation(api)

    response = await api.post(
        f"/conversations/{conversation_id}/messages",
        json={"content": "hello", "client_message_id": "tp-1"},
        headers={"traceparent": INCOMING},
    )

    assert response.json()["trace_id"] == INCOMING.split("-")[1]


async def test_t80_health_and_metrics_are_not_traced(api, spans):
    await api.get("/healthz")
    await api.get("/metrics")

    assert spans.get_finished_spans() == ()


async def test_t86_demo_data_is_seeded_idempotently(pool, test_database_url):
    settings = dataclasses.replace(
        Settings.from_env(os.environ),
        database_url=test_database_url,
        seed_demo_data=True,
    )
    for _ in range(2):  # a restarted api seeds again without errors
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            pass

    tenants = await pool.fetch("SELECT id, refund_approval_limit FROM tenants")
    assert {r["id"]: r["refund_approval_limit"] for r in tenants} == {
        "demo": 10000,
        "other": 10000,
    }
    totals = dict(await pool.fetch("SELECT id, total FROM orders"))
    assert totals["1001"] <= 10000 < totals["2002"]
    assert "9001" in totals  # another tenant's order, for isolation demos


async def test_unknown_route_is_counted_as_unmatched(api):
    await api.get("/no/such/thing")

    text = (await api.get("/metrics")).text
    assert 'route="unmatched"' in text


async def demo_app(test_database_url, seed: bool):
    settings = dataclasses.replace(
        Settings.from_env(os.environ),
        database_url=test_database_url,
        seed_demo_data=seed,
    )
    return create_app(settings)


async def test_t90_demo_orders_can_be_created_when_demo_mode_is_on(
    pool, test_database_url
):
    app = await demo_app(test_database_url, seed=True)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://api",
            headers={"X-Tenant-Id": "demo"},
        ) as client:
            first = await client.post(
                "/demo/orders", json={"customer": "Zed", "total": 8000}
            )
            second = await client.post(
                "/demo/orders", json={"customer": "Zed", "total": 8000}
            )

    assert first.status_code == 201
    assert first.json()["id"] != second.json()["id"]  # fresh every time
    row = await pool.fetchrow(
        "SELECT tenant_id, total FROM orders WHERE id = $1", first.json()["id"]
    )
    assert dict(row) == {"tenant_id": "demo", "total": 8000}


async def test_t90_demo_orders_do_not_exist_outside_demo_mode(
    pool, test_database_url
):
    app = await demo_app(test_database_url, seed=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://api"
        ) as client:
            response = await client.post(
                "/demo/orders", json={"customer": "Zed", "total": 8000}
            )

    assert response.status_code == 404


@pytest.mark.parametrize("total", [0, -5, 80.5, "80"])
async def test_t90_demo_order_totals_are_positive_minor_units(
    pool, test_database_url, total
):
    app = await demo_app(test_database_url, seed=True)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://api",
            headers={"X-Tenant-Id": "demo"},
        ) as client:
            response = await client.post(
                "/demo/orders", json={"customer": "Zed", "total": total}
            )

    assert response.status_code == 422


OPENMETRICS = "application/openmetrics-text; version=1.0.0"


async def test_t91_metrics_carry_trace_exemplars_in_openmetrics(api, seeded):
    conversation_id = await new_conversation(api)
    sent = (await send(api, conversation_id, "hello")).json()

    response = await api.get("/metrics", headers={"Accept": OPENMETRICS})

    assert response.headers["content-type"].startswith(
        "application/openmetrics-text"
    )
    exemplar_lines = [
        line
        for line in response.text.splitlines()
        if line.startswith("http_request_duration_seconds_bucket")
        and f'trace_id="{sent["trace_id"]}"' in line
    ]
    assert exemplar_lines, "no exemplar links the latency to the trace"


async def test_t91_plain_scrapes_still_get_the_text_format(api):
    response = await api.get("/metrics")

    assert response.headers["content-type"].startswith("text/plain")
    assert " # {" not in response.text  # exemplars only in OpenMetrics
