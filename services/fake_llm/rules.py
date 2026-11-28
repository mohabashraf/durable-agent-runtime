"""Keyword rules that stand in for a model's judgement (FR7).

The input is an OpenAI-style message list. The output is either a text
reply or one tool call. Only the current turn matters: everything after
the last assistant *text* reply.
"""

import json
import random
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Text:
    content: str


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict


_ORDER_RE = re.compile(
    r"#\s*([A-Za-z0-9][A-Za-z0-9-]*)"
    r"|\border\s+(?:number\s+)?([A-Za-z0-9-]*\d[A-Za-z0-9-]*)",
    re.IGNORECASE,
)
_AMOUNT_RE = re.compile(r"\$(\d+)(?:\.(\d{1,2}))?")
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_CANCEL_WORDS = (
    "never mind",
    "nevermind",
    "cancel",
    "forget it",
    "don't refund",
    "do not refund",
)
_MAX_LOOKUPS = 2

_TEMPLATES = {
    "greeting": [
        "Hi! How can I help you today?",
        "Hello! What can I do for you?",
        "Hey there, how can I help?",
    ],
    "ask_order": [
        "Sure, I can help with a refund. What is your order number?",
        "Happy to help. Could you share the order number?",
    ],
    "ask_date": [
        "Of course. Which date would suit you for the appointment?",
        "Sure, what date would you like to book?",
    ],
    "no_tool": [
        "Sorry, I can't do that from here.",
        "Unfortunately that isn't something I can help with right now.",
    ],
    "status": [
        "Order {order_id} is {status}.",
        "I checked: order {order_id} is currently {status}.",
    ],
    "refunded": [
        "Done! Your refund of {amount} is on its way.",
        "I've issued a refund of {amount}. You'll see it shortly.",
    ],
    "booked": [
        "You're booked for {slot}.",
        "All set, your appointment is on {slot}.",
    ],
    "tool_error": [
        "Sorry, I couldn't complete that: {error}.",
        "That didn't work: {error}. Is there anything else I can do?",
    ],
    "cancelled": [
        "Okay, I won't go ahead with that.",
        "No problem, I've stopped there.",
    ],
    "already_refunded": [
        "The refund of {amount} was already issued before your message.",
        "I'm sorry, the refund of {amount} had already gone through.",
    ],
}


def tokenize(text: str) -> list[str]:
    """Split text into streamable pieces; joining them gives it back."""
    return re.findall(r"\S+\s*", text)


def decide(
    messages: list[dict],
    tools: list[str],
    rng: random.Random,
    extra_lookup_rate: float = 0.0,
) -> Text | ToolCall:
    offered = set(tools)
    turn = _current_turn(messages)
    customer = [m.get("content") or "" for m in turn if m["role"] == "user"]
    said = " ".join(customer)
    wants_refund = "refund" in said.lower()
    results = _tool_results(turn, _call_names(messages))
    refunds = [r for name, r in results if name == "issue_refund"]
    issued = [r for r in refunds if "error" not in r]
    last = messages[-1]

    def say(kind: str, **values) -> Text:
        return Text(rng.choice(_TEMPLATES[kind]).format(**values))

    if last["role"] == "user":
        latest = (last.get("content") or "").lower()
        if any(word in latest for word in _CANCEL_WORDS):
            if issued:
                return say("already_refunded", amount=_money(issued[-1]))
            return say("cancelled")

    if last["role"] == "tool":
        name, result = results[-1]
        if "error" in result:
            return say("tool_error", error=result["error"])
        if name == "lookup_order" and "order_id" not in result:
            return say("tool_error", error="order details missing")
        if name == "lookup_order":
            if wants_refund and "issue_refund" in offered and not refunds:
                lookups = sum(1 for n, _ in results if n == "lookup_order")
                if lookups < _MAX_LOOKUPS and rng.random() < extra_lookup_rate:
                    return ToolCall(
                        "lookup_order", {"order_id": result["order_id"]}
                    )
                amount = _requested_amount(said) or result["total"]
                return ToolCall(
                    "issue_refund",
                    {"order_id": result["order_id"], "amount": amount},
                )
            return say(
                "status",
                order_id=result["order_id"],
                status=result.get("status", "being processed"),
            )
        if name == "issue_refund":
            return say("refunded", amount=_money(result))
        if name == "book_appointment":
            return say("booked", slot=result["slot"])

    order_id = _order_id(said)
    if wants_refund:
        if not order_id:
            return say("ask_order")
        if "lookup_order" in offered:
            return ToolCall("lookup_order", {"order_id": order_id})
        return say("no_tool")
    if "appointment" in said.lower() or "book" in said.lower():
        date = _DATE_RE.search(said)
        if not date:
            return say("ask_date")
        if "book_appointment" in offered:
            return ToolCall(
                "book_appointment", {"slot": f"{date.group(1)}T10:00:00Z"}
            )
        return say("no_tool")
    if order_id and "lookup_order" in offered:
        return ToolCall("lookup_order", {"order_id": order_id})
    return say("greeting")


def _current_turn(messages: list[dict]) -> list[dict]:
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if (
            message["role"] == "assistant"
            and message.get("content")
            and not message.get("tool_calls")
        ):
            return messages[index + 1 :]
    return messages


def _call_names(messages: list[dict]) -> dict[str, str]:
    names = {}
    for message in messages:
        for call in message.get("tool_calls") or []:
            names[call["id"]] = call["function"]["name"]
    return names


def _tool_results(
    turn: list[dict], names: dict[str, str]
) -> list[tuple[str, dict]]:
    results = []
    for message in turn:
        if message["role"] == "tool":
            name = names.get(message.get("tool_call_id"), "unknown")
            results.append((name, _parse(message.get("content"))))
    return results


def _parse(content: str | None) -> dict:
    try:
        value = json.loads(content or "{}")
    except json.JSONDecodeError:
        return {"error": "unreadable tool result"}
    if not isinstance(value, dict):
        return {"error": "unreadable tool result"}
    return value


def _order_id(text: str) -> str | None:
    match = _ORDER_RE.search(text)
    if not match:
        return None
    return match.group(1) or match.group(2)


def _requested_amount(text: str) -> int | None:
    match = _AMOUNT_RE.search(text)
    if not match:
        return None
    dollars, cents = match.group(1), (match.group(2) or "0").ljust(2, "0")
    return int(dollars) * 100 + int(cents)


def _money(result: dict) -> str:
    minor = int(result.get("amount", 0))
    return f"${minor // 100}.{minor % 100:02d}"
