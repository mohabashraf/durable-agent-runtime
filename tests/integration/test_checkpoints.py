"""New customer messages while the agent works (A11, D20).

Checkpoint 1: every LLM call sees all messages so far.
Checkpoint 2: a side effect decided before a newer message is dropped
              and the LLM asked again.
Checkpoint 3: a reply is not the end if messages arrived meanwhile.
"""

import asyncio

import pytest

from tests.integration.agent_env import (
    LOOKUP_1001,
    add_step,
    claim,
    replies,
    run_status,
    start_run,
    steps,
    tool_call,
    tool_input,
)

pytestmark = pytest.mark.integration


async def customer_says(pool, conversation_id, text):
    """What the API does, minus HTTP: next seq under the lock."""
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "SELECT 1 FROM conversations WHERE id = $1 FOR UPDATE",
            conversation_id,
        )
        seq = await conn.fetchval(
            "UPDATE conversations SET last_seq = last_seq + 1 "
            "WHERE id = $1 RETURNING last_seq",
            conversation_id,
        )
        await conn.execute(
            "INSERT INTO messages (conversation_id, seq, role, content) "
            "VALUES ($1, $2, 'customer', $3)",
            conversation_id,
            seq,
            text,
        )
    return seq


async def looked_up_and_decided(pool, decision, first="Refund order #1001"):
    """Journal: lookup done, LLM decided ``decision`` having seen msg 1."""
    run_id, conversation_id = await start_run(pool, first)
    await add_step(
        pool,
        run_id,
        1,
        "llm",
        "completed",
        {},
        tool_call("c1", "lookup_order", order_id="1001"),
    )
    await add_step(
        pool,
        run_id,
        2,
        "tool",
        "completed",
        tool_input("c1", "lookup_order", order_id="1001"),
        LOOKUP_1001,
    )
    await add_step(pool, run_id, 3, "llm", "completed", {}, decision)
    return run_id, conversation_id


# --- checkpoint 1 ---------------------------------------------------------


async def test_t46_message_before_the_next_llm_call_is_included(env):
    run_id, conversation_id = await start_run(env.pool, "Refund order #1001")
    await add_step(
        env.pool,
        run_id,
        1,
        "llm",
        "completed",
        {},
        tool_call("c1", "lookup_order", order_id="1001"),
    )
    await add_step(
        env.pool,
        run_id,
        2,
        "tool",
        "completed",
        tool_input("c1", "lookup_order", order_id="1001"),
        LOOKUP_1001,
    )
    await customer_says(env.pool, conversation_id, "actually only $30 please")

    await env.loop().drive(await claim(env.pool, run_id))

    assert [r["amount"] for r in await env.ledger()] == [3000]


# --- checkpoint 2 ---------------------------------------------------------


async def test_t47_never_mind_after_the_decision_prevents_the_refund(env):
    run_id, conversation_id = await looked_up_and_decided(
        env.pool, tool_call("c2", "issue_refund", order_id="1001", amount=8000)
    )
    await customer_says(env.pool, conversation_id, "never mind, found it")

    await env.loop().drive(await claim(env.pool, run_id))

    journal = await steps(env.pool, run_id)
    assert journal[2]["status"] == "superseded"
    assert await env.ledger() == []
    assert await env.pool.fetchval("SELECT count(*) FROM refunds") == 0
    assert await run_status(env.pool, run_id) == "completed"
    assert len(await replies(env.pool, conversation_id)) == 1


async def test_t47_a_correction_is_applied_instead_of_the_old_decision(env):
    run_id, conversation_id = await looked_up_and_decided(
        env.pool, tool_call("c2", "issue_refund", order_id="1001", amount=8000)
    )
    await customer_says(env.pool, conversation_id, "only refund $30")

    await env.loop().drive(await claim(env.pool, run_id))

    assert [r["amount"] for r in await env.ledger()] == [3000]


async def test_t47_a_booking_decided_before_cancel_is_not_made(env):
    run_id, conversation_id = await start_run(
        env.pool, "Book an appointment on 2026-12-03"
    )
    await add_step(
        env.pool,
        run_id,
        1,
        "llm",
        "completed",
        {},
        tool_call("c1", "book_appointment", slot="2026-12-03T10:00:00Z"),
    )
    await customer_says(env.pool, conversation_id, "cancel that")

    await env.loop().drive(await claim(env.pool, run_id))

    assert await env.pool.fetchval("SELECT count(*) FROM appointments") == 0
    assert (await steps(env.pool, run_id))[0]["status"] == "superseded"


async def test_a_lookup_is_not_held_back_by_new_messages(env):
    # Read-only: nothing to undo, so no checkpoint needed.
    run_id, conversation_id = await start_run(
        env.pool, "Where is order #1001?"
    )
    await add_step(
        env.pool,
        run_id,
        1,
        "llm",
        "completed",
        {},
        tool_call("c1", "lookup_order", order_id="1001"),
    )
    await customer_says(env.pool, conversation_id, "thanks in advance")

    await env.loop().drive(await claim(env.pool, run_id))

    journal = await steps(env.pool, run_id)
    assert (journal[0]["status"], journal[1]["input"]["name"]) == (
        "completed",
        "lookup_order",
    )


async def test_t49_message_after_the_refund_went_through_cannot_undo_it(env):
    run_id, conversation_id = await looked_up_and_decided(
        env.pool, tool_call("c2", "issue_refund", order_id="1001", amount=8000)
    )
    await add_step(
        env.pool,
        run_id,
        4,
        "tool",
        "completed",
        tool_input("c2", "issue_refund", order_id="1001", amount=8000),
        {"refund_id": "re_1", "order_id": "1001", "amount": 8000},
    )
    await customer_says(env.pool, conversation_id, "actually never mind")

    await env.loop().drive(await claim(env.pool, run_id))

    [reply] = await replies(env.pool, conversation_id)
    assert "already" in reply.lower()
    journal = await steps(env.pool, run_id)
    assert journal[3]["status"] == "completed"  # the refund stands


# --- checkpoint 3 ---------------------------------------------------------


async def test_t48_message_during_the_final_reply_gets_its_own_answer(env):
    run_id, conversation_id = await start_run(env.pool, "hi")
    await add_step(
        env.pool, run_id, 1, "llm", "completed", {}, {"text": "Hello!"}
    )
    await customer_says(env.pool, conversation_id, "and refund order #1001")

    await env.loop().drive(await claim(env.pool, run_id))

    answers = await replies(env.pool, conversation_id)
    assert answers[0] == "Hello!"
    assert "$80.00" in answers[1]
    assert len(answers) == 2
    assert await run_status(env.pool, run_id) == "completed"
    runs = await env.pool.fetchval(
        "SELECT count(*) FROM runs WHERE conversation_id = $1",
        conversation_id,
    )
    assert runs == 1


async def test_t48_reply_already_saved_is_not_saved_twice_on_resume(env):
    # Crash after saving the reply but before the next turn finished.
    run_id, conversation_id = await start_run(env.pool, "hi")
    await add_step(
        env.pool, run_id, 1, "llm", "completed", {}, {"text": "Hello!"}
    )
    await customer_says(env.pool, conversation_id, "thanks, bye")
    await env.pool.execute(
        "UPDATE conversations SET last_seq = 3 WHERE id = $1", conversation_id
    )
    await env.pool.execute(
        "INSERT INTO messages "
        "(conversation_id, seq, role, content, run_id, step_seq) "
        "VALUES ($1, 3, 'assistant', 'Hello!', $2, 1)",
        conversation_id,
        run_id,
    )

    await env.loop().drive(await claim(env.pool, run_id))

    answers = await replies(env.pool, conversation_id)
    assert answers.count("Hello!") == 1
    assert len(answers) == 2


async def test_t57_message_racing_the_completion_is_always_answered(env):
    """Force the race: the message commits exactly while the worker tries
    to complete. With the conversation lock the worker waits, sees the
    message and answers it. Without the lock it would complete without
    seeing it, and the API (which saw an active run) would create no new
    run: the message would never be answered."""
    run_id, conversation_id = await start_run(env.pool, "hi")
    await add_step(
        env.pool, run_id, 1, "llm", "completed", {}, {"text": "Hello!"}
    )
    worker_claim = await claim(env.pool, run_id)

    async with env.pool.acquire() as api, api.transaction():
        await api.execute(
            "SELECT 1 FROM conversations WHERE id = $1 FOR UPDATE",
            conversation_id,
        )
        await api.execute(
            "UPDATE conversations SET last_seq = 2 WHERE id = $1",
            conversation_id,
        )
        await api.execute(
            "INSERT INTO messages (conversation_id, seq, role, content) "
            "VALUES ($1, 2, 'customer', 'and refund order #1001')",
            conversation_id,
        )
        active = await api.fetchval(
            "SELECT count(*) FROM runs WHERE conversation_id = $1 "
            "AND status IN ('queued', 'running', 'waiting_approval')",
            conversation_id,
        )
        assert active == 1  # so the API creates no new run

        drive = asyncio.create_task(env.loop().drive(worker_claim))
        async with asyncio.timeout(5):
            while not (
                drive.done()
                or await env.pool.fetchval(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock'"
                )
            ):
                await asyncio.sleep(0.01)
    await drive

    answers = await replies(env.pool, conversation_id)
    assert len(answers) == 2, "the racing message was never answered"
    assert "$80.00" in answers[1]


async def test_failing_run_queues_a_new_run_for_messages_it_never_saw(env):
    # The run hits its step cap, but a message arrived it never read.
    # Failing must not drop that message: a new run is queued for it.
    run_id, conversation_id = await start_run(env.pool, "Refund order #1001")
    await add_step(
        env.pool,
        run_id,
        1,
        "llm",
        "completed",
        {},
        tool_call("c1", "lookup_order", order_id="1001"),
    )
    await add_step(
        env.pool,
        run_id,
        2,
        "tool",
        "completed",
        tool_input("c1", "lookup_order", order_id="1001"),
        LOOKUP_1001,
    )
    await customer_says(env.pool, conversation_id, "are you still there?")

    await env.loop(max_steps=2).drive(await claim(env.pool, run_id))

    assert await run_status(env.pool, run_id) == "failed"
    queued = await env.pool.fetch(
        "SELECT id FROM runs WHERE conversation_id = $1 AND status = 'queued'",
        conversation_id,
    )
    assert len(queued) == 1


async def test_failing_run_with_nothing_unseen_queues_nothing(env):
    run_id, conversation_id = await start_run(env.pool, "Refund order #1001")

    await env.loop(max_steps=1).drive(await claim(env.pool, run_id))

    assert await run_status(env.pool, run_id) == "failed"
    runs = await env.pool.fetchval(
        "SELECT count(*) FROM runs WHERE conversation_id = $1",
        conversation_id,
    )
    assert runs == 1
