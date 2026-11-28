"""Conversations and messages API (FR1, A3, A7, D18, D20)."""

import asyncio
import uuid

import pytest

from tests.integration.conftest import new_conversation, send

pytestmark = pytest.mark.integration


async def _runs(pool, conversation_id):
    return await pool.fetch(
        "SELECT id, status FROM runs WHERE conversation_id = $1 "
        "ORDER BY created_at",
        uuid.UUID(conversation_id),
    )


async def _messages(pool, conversation_id):
    return await pool.fetch(
        "SELECT seq, role, content FROM messages "
        "WHERE conversation_id = $1 ORDER BY seq",
        uuid.UUID(conversation_id),
    )


async def test_create_conversation(api, seeded):
    response = await api.post("/conversations")

    assert response.status_code == 201
    row = await seeded.fetchrow(
        "SELECT tenant_id, last_seq FROM conversations WHERE id = $1",
        uuid.UUID(response.json()["id"]),
    )
    assert dict(row) == {"tenant_id": "shop-a", "last_seq": 0}


async def test_t01_message_creates_message_and_queued_run(api, seeded):
    conversation_id = await new_conversation(api)

    response = await send(api, conversation_id, "Refund order #1001")

    assert response.status_code == 201
    body = response.json()
    assert body["message"]["seq"] == 1
    assert body["message"]["content"] == "Refund order #1001"
    assert body["run_created"] is True
    runs = await _runs(seeded, conversation_id)
    assert [(str(r["id"]), r["status"]) for r in runs] == [
        (body["run_id"], "queued")
    ]


async def test_t02_same_client_message_id_five_times_is_one_message(
    api, seeded
):
    conversation_id = await new_conversation(api)

    responses = [
        await send(api, conversation_id, "hi", client_id="client-1")
        for _ in range(5)
    ]

    assert [r.status_code for r in responses] == [201, 200, 200, 200, 200]
    assert len({r.json()["message"]["id"] for r in responses}) == 1
    assert len(await _messages(seeded, conversation_id)) == 1
    assert len(await _runs(seeded, conversation_id)) == 1


async def test_t02_concurrent_duplicates_still_make_one_message(api, seeded):
    conversation_id = await new_conversation(api)

    responses = await asyncio.gather(
        *(send(api, conversation_id, "hi", client_id="c1") for _ in range(5))
    )

    assert sorted(r.status_code for r in responses) == [
        200,
        200,
        200,
        200,
        201,
    ]
    assert len(await _messages(seeded, conversation_id)) == 1
    assert len(await _runs(seeded, conversation_id)) == 1


async def test_t03_message_during_active_run_creates_no_second_run(
    api, seeded
):
    conversation_id = await new_conversation(api)
    first = await send(api, conversation_id, "Refund order #1001")

    second = await send(api, conversation_id, "actually only the shoes")

    assert second.status_code == 201
    assert second.json()["run_created"] is False
    assert second.json()["run_id"] == first.json()["run_id"]
    assert len(await _runs(seeded, conversation_id)) == 1


@pytest.mark.parametrize("status", ["running", "waiting_approval"])
async def test_t03_any_active_status_blocks_a_second_run(api, seeded, status):
    conversation_id = await new_conversation(api)
    first = await send(api, conversation_id)
    await seeded.execute(
        "UPDATE runs SET status = $1 WHERE id = $2",
        status,
        uuid.UUID(first.json()["run_id"]),
    )

    second = await send(api, conversation_id)

    assert second.json()["run_created"] is False


@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_t57_message_after_run_finished_starts_a_new_run(
    api, seeded, status
):
    conversation_id = await new_conversation(api)
    first = await send(api, conversation_id)
    await seeded.execute(
        "UPDATE runs SET status = $1 WHERE id = $2",
        status,
        uuid.UUID(first.json()["run_id"]),
    )

    second = await send(api, conversation_id, "one more question")

    assert second.json()["run_created"] is True
    assert second.json()["run_id"] != first.json()["run_id"]


async def test_t04_get_conversation_returns_messages_run_and_steps(
    api, seeded
):
    conversation_id = await new_conversation(api)
    sent = await send(api, conversation_id, "Refund order #1001")
    run_id = uuid.UUID(sent.json()["run_id"])
    await seeded.execute(
        "INSERT INTO run_steps (run_id, seq, kind, status, input, output) "
        "VALUES ($1, 1, 'llm', 'completed', $2, $3)",
        run_id,
        {"messages": 1},
        {"tool": "lookup_order"},
    )

    response = await api.get(f"/conversations/{conversation_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == conversation_id
    assert [(m["seq"], m["role"], m["content"]) for m in body["messages"]] == [
        (1, "customer", "Refund order #1001")
    ]
    assert body["run"]["id"] == str(run_id)
    assert body["run"]["status"] == "queued"
    assert body["run"]["steps"] == [
        {
            "seq": 1,
            "kind": "llm",
            "status": "completed",
            "input": {"messages": 1},
            "output": {"tool": "lookup_order"},
        }
    ]


async def test_t04_new_conversation_has_no_run_yet(api):
    conversation_id = await new_conversation(api)

    body = (await api.get(f"/conversations/{conversation_id}")).json()

    assert body["messages"] == []
    assert body["run"] is None


async def test_t04_shows_the_latest_run(api, seeded):
    conversation_id = await new_conversation(api)
    first = await send(api, conversation_id)
    await seeded.execute(
        "UPDATE runs SET status = 'completed' WHERE id = $1",
        uuid.UUID(first.json()["run_id"]),
    )
    second = await send(api, conversation_id)

    body = (await api.get(f"/conversations/{conversation_id}")).json()

    assert body["run"]["id"] == second.json()["run_id"]


async def test_t05_other_tenant_cannot_see_or_write_a_conversation(api):
    conversation_id = await new_conversation(api, tenant="shop-a")
    as_b = {"X-Tenant-Id": "shop-b"}

    read = await api.get(f"/conversations/{conversation_id}", headers=as_b)
    write = await api.post(
        f"/conversations/{conversation_id}/messages",
        json={"content": "hi", "client_message_id": "x"},
        headers=as_b,
    )

    assert read.status_code == 404
    assert write.status_code == 404


async def test_unknown_conversation_is_404(api):
    missing = uuid.uuid4()

    assert (await api.get(f"/conversations/{missing}")).status_code == 404
    assert (await send(api, str(missing))).status_code == 404


async def test_t06_missing_tenant_header_is_rejected(api):
    response = await api.post("/conversations", headers={"X-Tenant-Id": ""})

    assert response.status_code == 401


async def test_t06_unknown_tenant_is_rejected(api):
    response = await api.post(
        "/conversations", headers={"X-Tenant-Id": "shop-zzz"}
    )

    assert response.status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        {"content": "", "client_message_id": "c1"},
        {"content": "hi", "client_message_id": ""},
        {"content": "hi"},
        {"client_message_id": "c1"},
    ],
)
async def test_message_requires_content_and_client_message_id(api, body):
    conversation_id = await new_conversation(api)

    response = await api.post(
        f"/conversations/{conversation_id}/messages", json=body
    )

    assert response.status_code == 422


async def test_t54_concurrent_messages_get_gap_free_ordered_seq(api, seeded):
    conversation_id = await new_conversation(api)

    responses = await asyncio.gather(
        *(send(api, conversation_id, f"m{i}") for i in range(20))
    )

    assert {r.status_code for r in responses} == {201}
    seqs = sorted(r.json()["message"]["seq"] for r in responses)
    assert seqs == list(range(1, 21))
    stored = [m["seq"] for m in await _messages(seeded, conversation_id)]
    assert stored == list(range(1, 21))
    runs = await _runs(seeded, conversation_id)
    assert len(runs) == 1
