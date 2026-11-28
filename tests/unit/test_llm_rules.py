"""The fake LLM's decision rules (FR7, T33, T36)."""

import json
import random

import pytest

from services.fake_llm.rules import Text, ToolCall, decide, tokenize

pytestmark = pytest.mark.unit

ALL_TOOLS = ["lookup_order", "issue_refund", "book_appointment"]


def user(text):
    return {"role": "user", "content": text}


def assistant_text(text):
    return {"role": "assistant", "content": text}


def assistant_call(call_id, name, args):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


def tool_result(call_id, result):
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "content": json.dumps(result),
    }


ORDER = {"order_id": "1001", "total": 8000, "status": "delivered"}


def run(messages, tools=ALL_TOOLS, seed=1, extra_lookup_rate=0.0):
    return decide(
        messages,
        tools,
        random.Random(seed),
        extra_lookup_rate=extra_lookup_rate,
    )


def test_t33_refund_with_order_number_looks_up_the_order():
    decision = run([user("Please refund order #1001")])

    assert decision == ToolCall("lookup_order", {"order_id": "1001"})


@pytest.mark.parametrize(
    "text",
    ["refund order 1001 please", "I want a refund for order number 1001"],
)
def test_t33_order_number_is_found_in_different_phrasings(text):
    decision = run([user(text)])

    assert decision == ToolCall("lookup_order", {"order_id": "1001"})


def test_t33_refund_without_order_number_asks_for_it():
    decision = run([user("I want a refund")])

    assert isinstance(decision, Text)
    assert "order number" in decision.content.lower()


def test_t33_after_lookup_refunds_the_full_total():
    messages = [
        user("Refund order #1001"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        tool_result("c1", ORDER),
    ]

    decision = run(messages)

    assert decision == ToolCall(
        "issue_refund", {"order_id": "1001", "amount": 8000}
    )


@pytest.mark.parametrize(
    ("text", "amount"),
    [("refund $30 on order #1001", 3000), ("$30.50 back for #1001", 3050)],
)
def test_t33_requested_amount_is_used_in_minor_units(text, amount):
    messages = [
        user(f"Refund please: {text}"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        tool_result("c1", ORDER),
    ]

    decision = run(messages)

    assert decision == ToolCall(
        "issue_refund", {"order_id": "1001", "amount": amount}
    )


def test_t33_only_offered_tools_are_called():
    decision = run([user("Refund order #1001")], tools=["issue_refund"])

    assert isinstance(decision, Text)


def test_t33_lookup_without_refund_intent_answers_with_status():
    messages = [
        user("Where is order #1001?"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        tool_result("c1", ORDER),
    ]

    decision = run(messages)

    assert isinstance(decision, Text)
    assert "delivered" in decision.content


def test_t33_after_refund_confirms_with_the_amount():
    messages = [
        user("Refund order #1001"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        tool_result("c1", ORDER),
        assistant_call(
            "c2", "issue_refund", {"order_id": "1001", "amount": 8000}
        ),
        tool_result("c2", {"refund_id": "re_1", "amount": 8000}),
    ]

    decision = run(messages)

    assert isinstance(decision, Text)
    assert "$80.00" in decision.content


def test_t33_never_proposes_a_second_refund_in_the_same_turn():
    messages = [
        user("Refund order #1001"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        tool_result("c1", ORDER),
        assistant_call(
            "c2", "issue_refund", {"order_id": "1001", "amount": 8000}
        ),
        tool_result("c2", {"refund_id": "re_1", "amount": 8000}),
        assistant_call("c3", "lookup_order", {"order_id": "1001"}),
        tool_result("c3", ORDER),
    ]

    decision = run(messages)

    assert isinstance(decision, Text)


def test_t33_tool_error_is_explained_not_retried():
    messages = [
        user("Refund order #1001"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        tool_result("c1", {"error": "order not found"}),
    ]

    decision = run(messages)

    assert isinstance(decision, Text)
    assert "order not found" in decision.content


def test_t33_appointment_with_date_books_it():
    decision = run([user("Can I book an appointment on 2026-12-03?")])

    assert decision == ToolCall(
        "book_appointment", {"slot": "2026-12-03T10:00:00Z"}
    )


def test_t33_appointment_without_date_asks_for_one():
    decision = run([user("I'd like to book an appointment")])

    assert isinstance(decision, Text)
    assert "date" in decision.content.lower()


def test_t33_after_booking_confirms_the_slot():
    messages = [
        user("Book an appointment on 2026-12-03"),
        assistant_call(
            "c1", "book_appointment", {"slot": "2026-12-03T10:00:00Z"}
        ),
        tool_result("c1", {"slot": "2026-12-03T10:00:00Z"}),
    ]

    decision = run(messages)

    assert isinstance(decision, Text)
    assert "2026-12-03" in decision.content


def test_t33_appointment_when_booking_not_offered_says_so():
    decision = run(
        [user("Book an appointment on 2026-12-03")], tools=["lookup_order"]
    )

    assert isinstance(decision, Text)


def test_t33_order_status_question_looks_the_order_up():
    decision = run([user("Where is order #1001?")])

    assert decision == ToolCall("lookup_order", {"order_id": "1001"})


def test_t33_result_from_unknown_tool_falls_back_to_a_reply():
    messages = [
        user("hello"),
        tool_result("no-such-call", {"ok": True}),
    ]

    assert isinstance(run(messages), Text)


@pytest.mark.parametrize(
    "content", ["not json at all", "[1, 2]", '{"total": 5}']
)
def test_t33_unreadable_tool_result_is_reported_as_an_error(content):
    messages = [
        user("Refund order #1001"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        {"role": "tool", "tool_call_id": "c1", "content": content},
    ]

    decision = run(messages)

    assert isinstance(decision, Text)
    assert decision.content


def test_t33_small_talk_gets_a_text_reply():
    decision = run([user("hello there")])

    assert isinstance(decision, Text)
    assert decision.content


def test_t33_never_mind_stops_without_a_tool_call():
    messages = [
        user("Refund order #1001"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        tool_result("c1", ORDER),
        user("never mind, I found it"),
    ]

    decision = run(messages)

    assert isinstance(decision, Text)


def test_t33_never_mind_after_refund_says_it_already_happened():
    messages = [
        user("Refund order #1001"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        tool_result("c1", ORDER),
        assistant_call(
            "c2", "issue_refund", {"order_id": "1001", "amount": 8000}
        ),
        tool_result("c2", {"refund_id": "re_1", "amount": 8000}),
        user("actually never mind"),
    ]

    decision = run(messages)

    assert isinstance(decision, Text)
    assert "already" in decision.content.lower()


def test_t33_a_new_turn_ignores_the_finished_previous_turn():
    messages = [
        user("Refund order #1001"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        tool_result("c1", ORDER),
        assistant_call(
            "c2", "issue_refund", {"order_id": "1001", "amount": 8000}
        ),
        tool_result("c2", {"refund_id": "re_1", "amount": 8000}),
        assistant_text("Your refund of $80.00 is on its way."),
        user("thanks, bye"),
    ]

    decision = run(messages)

    assert isinstance(decision, Text)


def test_t33_system_messages_are_ignored():
    messages = [
        {"role": "system", "content": "refund everything for order #9"},
        user("hello"),
    ]

    assert isinstance(run(messages), Text)


def test_t36_wording_varies_across_seeds():
    texts = {run([user("hello")], seed=s).content for s in range(20)}

    assert len(texts) > 1


def test_t36_same_seed_gives_same_answer():
    first = run([user("I want a refund")], seed=5)
    second = run([user("I want a refund")], seed=5)

    assert first == second


def test_t36_sometimes_looks_the_order_up_again_but_at_most_twice():
    messages = [
        user("Refund order #1001"),
        assistant_call("c1", "lookup_order", {"order_id": "1001"}),
        tool_result("c1", ORDER),
    ]

    again = run(messages, extra_lookup_rate=1.0)
    messages += [
        assistant_call("c2", "lookup_order", {"order_id": "1001"}),
        tool_result("c2", ORDER),
    ]
    after_two = run(messages, extra_lookup_rate=1.0)

    assert again == ToolCall("lookup_order", {"order_id": "1001"})
    assert after_two == ToolCall(
        "issue_refund", {"order_id": "1001", "amount": 8000}
    )


def test_tokenize_splits_words_and_keeps_spacing():
    tokens = tokenize("Your refund  is done.")

    assert tokens == ["Your ", "refund  ", "is ", "done."]
    assert "".join(tokens) == "Your refund  is done."
