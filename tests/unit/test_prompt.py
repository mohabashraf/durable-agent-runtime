"""Building the LLM prompt from stored messages and the journal (D10)."""

import json
import uuid

import pytest

from app.agent.prompt import SYSTEM_PROMPT, build_messages, tool_specs
from app.worker.journal import Step

pytestmark = pytest.mark.unit


def msg(seq, content, role="customer"):
    return {"seq": seq, "role": role, "content": content}


def llm_step(seq, seen_up_to, output, status="completed"):
    return Step(seq, "llm", status, {}, output, seen_up_to)


def tool_step(seq, call_id, output, status="completed", name="lookup_order"):
    return Step(
        seq,
        "tool",
        status,
        {"tool_call_id": call_id, "name": name, "arguments": "{}"},
        output,
        None,
    )


LOOKUP_CALL = {
    "tool_call": {
        "id": "c1",
        "name": "lookup_order",
        "arguments": '{"order_id": "1001"}',
    }
}


def test_starts_with_the_system_prompt_then_the_conversation():
    prompt, newest = build_messages([msg(1, "hi"), msg(2, "refund?")], [])

    assert prompt == [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "hi"},
        {"role": "user", "content": "refund?"},
    ]
    assert newest == 2


def test_earlier_assistant_replies_keep_their_role():
    prompt, _ = build_messages(
        [msg(1, "hi"), msg(2, "Hello!", role="assistant"), msg(3, "bye")], []
    )

    assert [m["role"] for m in prompt[1:]] == ["user", "assistant", "user"]


def test_tool_call_and_result_follow_the_messages_the_llm_had_seen():
    history = [msg(1, "Refund order #1001"), msg(2, "only the shoes")]
    steps = [
        llm_step(1, seen_up_to=1, output=LOOKUP_CALL),
        tool_step(2, "c1", {"order_id": "1001", "total": 8000}),
    ]

    prompt, newest = build_messages(history, steps)

    assert prompt[1] == {"role": "user", "content": "Refund order #1001"}
    assert prompt[2] == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {
                    "name": "lookup_order",
                    "arguments": '{"order_id": "1001"}',
                },
            }
        ],
    }
    assert prompt[3] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": json.dumps({"order_id": "1001", "total": 8000}),
    }
    # The message that arrived after the LLM decided comes last (A11).
    assert prompt[4] == {"role": "user", "content": "only the shoes"}
    assert newest == 2


def test_superseded_and_unfinished_steps_are_left_out():
    history = [msg(1, "Refund order #1001")]
    steps = [
        llm_step(1, 1, LOOKUP_CALL, status="superseded"),
        llm_step(2, 1, LOOKUP_CALL, status="started"),
        tool_step(3, "c1", None, status="started"),
    ]

    prompt, _ = build_messages(history, steps)

    assert prompt == [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "Refund order #1001"},
    ]


def test_approval_steps_add_nothing_to_the_prompt():
    history = [msg(1, "hi")]
    steps = [
        Step(1, "approval", "completed", {}, {"decision": "approved"}, None)
    ]

    prompt, _ = build_messages(history, steps)

    assert len(prompt) == 2


RUN = uuid.uuid4()


def test_a_reply_sits_where_it_was_generated_not_where_it_was_saved():
    # A11: the reply was generated after message 1 but saved (seq 3)
    # after the customer's next message (seq 2). The prompt must show
    # the reply before message 2, so the model answers message 2.
    history = [
        msg(1, "hi"),
        msg(2, "and refund order #1001"),
        {**msg(3, "Hello!", role="assistant"), "run_id": RUN, "step_seq": 1},
    ]
    steps = [llm_step(1, 1, {"text": "Hello!"})]

    prompt, newest = build_messages(history, steps, run_id=RUN)

    assert prompt[1:] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "Hello!"},
        {"role": "user", "content": "and refund order #1001"},
    ]
    assert newest == 3


def test_replies_from_earlier_runs_stay_in_message_order():
    earlier = uuid.uuid4()
    history = [
        msg(1, "hi"),
        {
            **msg(2, "Hello!", role="assistant"),
            "run_id": earlier,
            "step_seq": 1,
        },
        msg(3, "bye"),
    ]

    prompt, _ = build_messages(history, [], run_id=RUN)

    assert [m["content"] for m in prompt[1:]] == ["hi", "Hello!", "bye"]


def test_empty_history_includes_nothing_but_the_system_prompt():
    prompt, newest = build_messages([], [])

    assert prompt == [{"role": "system", "content": SYSTEM_PROMPT}]
    assert newest == 0


def test_tool_specs_only_offer_the_tenants_tools_in_openai_format():
    specs = tool_specs(frozenset({"lookup_order", "issue_refund"}))

    assert [s["function"]["name"] for s in specs] == [
        "issue_refund",
        "lookup_order",
    ]
    assert all(s["type"] == "function" for s in specs)
    refund = specs[0]["function"]["parameters"]
    assert refund["required"] == ["order_id", "amount"]
    assert refund["properties"]["amount"]["type"] == "integer"


def test_tool_specs_ignore_unknown_tool_names():
    assert tool_specs(frozenset({"delete_database"})) == []
