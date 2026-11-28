"""The chaos traffic plan: a seeded mix of realistic conversations.

Several conversations ask to refund the same order, so the reservation
race (D19) is exercised under fire, and some customers write again while
the agent works (A11).
"""

import random
from dataclasses import dataclass

APPROVAL_LIMIT = 10_000  # $100, the chaos tenant's limit
UNDER_TOTAL = 8_000
OVER_TOTAL = 50_000

_KINDS = ["refund", "partial_refund", "over_limit", "booking", "hello"]
_WEIGHTS = [0.35, 0.15, 0.15, 0.20, 0.15]


@dataclass(frozen=True)
class Conversation:
    kind: str
    first_message: str
    order_id: str | None = None
    decision: str | None = None  # for over_limit: approve | reject
    follow_up: str | None = None
    follow_up_after: float = 0.0  # seconds after the first message


def plan(count: int, seed: int, prefix: str = "") -> list[Conversation]:
    rng = random.Random(seed)
    under = [f"{prefix}u{i}" for i in range(max(1, count // 8))]
    over = [f"{prefix}x{i}" for i in range(max(1, count // 20))]
    conversations = []
    for _ in range(count):
        kind = rng.choices(_KINDS, _WEIGHTS)[0]
        order_id = decision = None
        if kind == "refund":
            order_id = rng.choice(under)
            first = f"Refund order #{order_id}"
        elif kind == "partial_refund":
            order_id = rng.choice(under)
            first = (
                f"Please refund ${rng.randint(10, 40)} on order #{order_id}"
            )
        elif kind == "over_limit":
            order_id = rng.choice(over)
            first = f"Refund order #{order_id}"
            decision = "approve" if rng.random() < 0.7 else "reject"
        elif kind == "booking":
            first = f"Book an appointment on 2026-12-{rng.randint(1, 28):02d}"
        else:
            first = "hello"
        follow_up, after = None, 0.0
        if rng.random() < 0.25:
            follow_up = rng.choice(["never mind", "thanks!"])
            after = round(rng.uniform(0, 1.5), 2)
        conversations.append(
            Conversation(kind, first, order_id, decision, follow_up, after)
        )
    return conversations


def orders_for(conversations: list[Conversation]) -> dict[str, int]:
    """Order id -> total, for every order the plan mentions."""
    totals = {}
    for c in conversations:
        if c.order_id:
            over = c.kind == "over_limit"
            totals[c.order_id] = OVER_TOTAL if over else UNDER_TOTAL
    return totals
