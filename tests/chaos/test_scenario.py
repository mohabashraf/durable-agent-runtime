"""The chaos traffic plan: a seeded, realistic mix."""

import collections

import pytest

from chaos.scenario import Conversation, plan

pytestmark = pytest.mark.unit


def test_plan_is_reproducible_with_a_seed():
    assert plan(50, seed=7) == plan(50, seed=7)
    assert plan(50, seed=7) != plan(50, seed=8)


def test_plan_has_the_requested_number_of_conversations():
    conversations = plan(200, seed=1)

    assert len(conversations) == 200
    assert all(isinstance(c, Conversation) for c in conversations)


def test_plan_covers_every_kind_of_conversation():
    kinds = collections.Counter(c.kind for c in plan(200, seed=1))

    assert set(kinds) == {
        "refund",
        "partial_refund",
        "over_limit",
        "booking",
        "hello",
    }
    assert kinds["refund"] > kinds["hello"]  # money paths dominate


def test_several_conversations_compete_for_the_same_order():
    orders = collections.Counter(
        c.order_id for c in plan(200, seed=1) if c.order_id
    )

    assert max(orders.values()) >= 3  # exercises the reservation race


def test_over_limit_orders_exceed_the_limit_and_others_do_not():
    from chaos.scenario import APPROVAL_LIMIT, orders_for

    conversations = plan(200, seed=1)
    totals = orders_for(conversations)
    for c in conversations:
        if c.kind == "over_limit":
            assert totals[c.order_id] > APPROVAL_LIMIT
        elif c.order_id:
            assert totals[c.order_id] <= APPROVAL_LIMIT


def test_over_limit_conversations_carry_an_approval_decision():
    decisions = {
        c.decision for c in plan(200, seed=1) if c.kind == "over_limit"
    }

    assert decisions == {"approve", "reject"}


def test_some_conversations_send_a_follow_up_while_the_agent_works():
    follow_ups = [c for c in plan(200, seed=1) if c.follow_up]

    assert 0 < len(follow_ups) < 200
    assert {c.follow_up for c in follow_ups} <= {"never mind", "thanks!"}
    assert all(0 <= c.follow_up_after <= 1.5 for c in follow_ups)


def test_messages_match_what_the_fake_llm_understands():
    for c in plan(200, seed=1):
        if c.kind in ("refund", "over_limit"):
            assert c.first_message == f"Refund order #{c.order_id}"
        elif c.kind == "partial_refund":
            assert c.first_message.startswith("Please refund $")
            assert c.first_message.endswith(f"on order #{c.order_id}")
        elif c.kind == "booking":
            assert c.first_message.startswith(
                "Book an appointment on 2026-12-"
            )
        else:
            assert c.first_message == "hello"
