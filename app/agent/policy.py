"""Guardrails on tool calls (D12, FR9).

The LLM only proposes a tool call. These pure functions decide whether
it runs, waits for a human, or goes back to the LLM as an error.
Customer text never reaches this module; only the proposed call does.
"""

import enum
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime


class RejectReason(enum.Enum):
    # The model produced something unusable (A12): counts as a failure.
    INVALID_JSON = "invalid_json"
    INVALID_ARGUMENTS = "invalid_arguments"
    UNKNOWN_TOOL = "unknown_tool"
    TOOL_NOT_ALLOWED = "tool_not_allowed"
    # The call was well formed but policy says no: a valid outcome.
    ORDER_NOT_LOOKED_UP = "order_not_looked_up"
    WRONG_TENANT = "wrong_tenant"
    AMOUNT_EXCEEDS_REMAINING = "amount_exceeds_remaining"
    STEP_LIMIT = "step_limit"


_LLM_FAILURES = frozenset(
    {
        RejectReason.INVALID_JSON,
        RejectReason.INVALID_ARGUMENTS,
        RejectReason.UNKNOWN_TOOL,
        RejectReason.TOOL_NOT_ALLOWED,
    }
)
# As stored in a journal step's output, so the loop can count them.
LLM_FAILURE_REASONS = frozenset(reason.value for reason in _LLM_FAILURES)


@dataclass(frozen=True)
class TenantPolicy:
    tenant_id: str
    refund_approval_limit: int  # minor units; strictly above needs a human
    allowed_tools: frozenset[str]


@dataclass(frozen=True)
class OrderFacts:
    """An order seen in a completed lookup_order step of this run."""

    order_id: str
    tenant_id: str
    total: int
    refunded: int = 0  # issued + reserved, read under the order lock (D19)


@dataclass(frozen=True)
class Allowed:
    tool: str
    arguments: dict


@dataclass(frozen=True)
class NeedsApproval:
    tool: str
    arguments: dict
    amount: int


@dataclass(frozen=True)
class Rejected:
    reason: RejectReason
    detail: str

    @property
    def counts_as_llm_failure(self) -> bool:
        return self.reason in _LLM_FAILURES

    def as_tool_result(self) -> dict:
        """What the LLM sees on its next turn instead of a tool result."""
        return {"error": self.detail, "reason": self.reason.value}


Decision = Allowed | NeedsApproval | Rejected


def _non_empty_str(value) -> bool:
    return isinstance(value, str) and value != ""


def _positive_int(value) -> bool:
    # type() not isinstance(): True is an int in Python but not money.
    return type(value) is int and value > 0


def _iso_datetime(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


_SCHEMAS: dict[str, dict[str, Callable[[object], bool]]] = {
    "lookup_order": {"order_id": _non_empty_str},
    "issue_refund": {"order_id": _non_empty_str, "amount": _positive_int},
    "book_appointment": {"slot": _iso_datetime},
}


def evaluate(
    tool: str,
    raw_arguments: str,
    tenant: TenantPolicy,
    looked_up: Mapping[str, OrderFacts],
) -> Decision:
    """Decide what happens to one proposed tool call."""
    if tool not in _SCHEMAS:
        return Rejected(RejectReason.UNKNOWN_TOOL, f"unknown tool {tool!r}")
    if tool not in tenant.allowed_tools:
        return Rejected(
            RejectReason.TOOL_NOT_ALLOWED,
            f"tool {tool!r} is not enabled for this tenant",
        )
    try:
        arguments = json.loads(raw_arguments)
    except json.JSONDecodeError:
        return Rejected(
            RejectReason.INVALID_JSON, "tool arguments are not valid JSON"
        )
    problem = _schema_problem(tool, arguments)
    if problem:
        return Rejected(RejectReason.INVALID_ARGUMENTS, problem)
    if tool == "issue_refund":
        return _check_refund(arguments, tenant, looked_up)
    return Allowed(tool, arguments)


def check_step_budget(steps_taken: int, max_steps: int) -> Rejected | None:
    """A8: a run may take at most ``max_steps`` steps."""
    if steps_taken >= max_steps:
        return Rejected(
            RejectReason.STEP_LIMIT, f"step limit of {max_steps} reached"
        )
    return None


def _schema_problem(tool: str, arguments) -> str | None:
    if not isinstance(arguments, dict):
        return "tool arguments must be a JSON object"
    schema = _SCHEMAS[tool]
    unexpected = sorted(set(arguments) - set(schema))
    if unexpected:
        return f"unexpected argument(s): {', '.join(unexpected)}"
    for field, is_valid in schema.items():
        if field not in arguments:
            return f"missing argument: {field}"
        if not is_valid(arguments[field]):
            return f"invalid argument: {field}"
    return None


def _check_refund(
    arguments: dict,
    tenant: TenantPolicy,
    looked_up: Mapping[str, OrderFacts],
) -> Decision:
    order_id, amount = arguments["order_id"], arguments["amount"]
    order = looked_up.get(order_id)
    if order is None:
        return Rejected(
            RejectReason.ORDER_NOT_LOOKED_UP,
            f"order {order_id} was not looked up in this conversation",
        )
    if order.tenant_id != tenant.tenant_id:
        return Rejected(
            RejectReason.WRONG_TENANT,
            f"order {order_id} does not belong to this shop",
        )
    remaining = order.total - order.refunded
    if amount > remaining:
        return Rejected(
            RejectReason.AMOUNT_EXCEEDS_REMAINING,
            f"only {remaining} can still be refunded on order {order_id}",
        )
    if amount > tenant.refund_approval_limit:
        return NeedsApproval("issue_refund", arguments, amount)
    return Allowed("issue_refund", arguments)
