"""The chaos verdict: pure checks over the data left after the storm.

Each check is one guarantee from the PRD. The audit only reads what the
system recorded (the provider's ledger and the runtime's tables), so a
bug anywhere shows up as a failed check, not as a crash in the test.
"""

import collections
from dataclasses import dataclass, field


@dataclass(frozen=True)
class AuditData:
    ledger: list[dict]  # provider side: refund_id, idempotency_key, ...
    order_totals: dict[str, int]
    runs: list[dict]  # id, status, conversation_id
    refunds: list[dict]  # runtime side: run_id, step_seq, status, ...
    reply_steps: list[tuple]  # (run_id, seq) of completed text decisions
    replies: list[tuple]  # (run_id, step_seq) of saved assistant messages
    last_roles: dict[str, str]  # conversation_id -> role of last message
    booking_steps: list[tuple]  # (run_id, seq) of completed bookings
    appointments: list[tuple]  # (run_id, step_seq)
    pending_approvals: int


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)

    def render(self) -> str:
        lines = []
        for check in self.checks:
            mark = "PASS" if check.passed else "FAIL"
            suffix = f" - {check.detail}" if check.detail else ""
            lines.append(f"{mark}  {check.name}{suffix}")
        lines.append(f"RESULT: {'PASS' if self.passed else 'FAIL'}")
        return "\n".join(lines)


def audit(data: AuditData) -> Report:
    report = Report()

    def check(name: str, offenders) -> None:
        offenders = sorted(map(str, offenders))
        shown = ", ".join(offenders[:5])
        more = f" (+{len(offenders) - 5} more)" if len(offenders) > 5 else ""
        detail = f"{len(offenders)}: {shown}{more}" if offenders else ""
        report.checks.append(Check(name, not offenders, detail))

    keys = collections.Counter(r["idempotency_key"] for r in data.ledger)
    check("each payment key used once", [k for k, n in keys.items() if n > 1])

    issued = [r for r in data.refunds if r["status"] == "issued"]
    issued_refs = {r["payment_ref"] for r in issued}
    paid_ids = {r["refund_id"] for r in data.ledger}
    check(
        "every payment recorded as issued",
        [
            r["refund_id"]
            for r in data.ledger
            if r["refund_id"] not in issued_refs
        ],
    )
    check(
        "every issued refund was paid",
        [r["payment_ref"] for r in issued if r["payment_ref"] not in paid_ids],
    )
    check(
        "no refund left reserved",
        [
            f"{r['run_id']}:{r['step_seq']}"
            for r in data.refunds
            if r["status"] == "reserved"
        ],
    )

    paid_per_order = collections.Counter()
    for refund in {r["refund_id"]: r for r in data.ledger}.values():
        paid_per_order[refund["order_id"]] += refund["amount"]
    check(
        "no order refunded beyond its total",
        [
            f"{order}: {paid} > {data.order_totals.get(order, 0)}"
            for order, paid in paid_per_order.items()
            if paid > data.order_totals.get(order, 0)
        ],
    )

    unfinished = [
        f"{r['id']} ({r['status']})"
        for r in data.runs
        if r["status"] not in ("completed", "failed")
    ]
    if data.pending_approvals:
        unfinished.append(f"{data.pending_approvals} pending approval(s)")
    check("no run left unfinished", unfinished)

    saved = collections.Counter(data.replies)
    missing = [
        f"{run}:{seq} missing"
        for run, seq in data.reply_steps
        if (run, seq) not in saved
    ]
    doubled = [
        f"{run}:{seq} x{n}"
        for (run, seq), n in saved.items()
        if seq is not None and n > 1
    ]
    check("every reply saved exactly once", missing + doubled)

    check(
        "every failed run has one apology",
        [
            f"{r['id']} x{saved[(r['id'], None)]}"
            for r in data.runs
            if r["status"] == "failed" and saved[(r["id"], None)] != 1
        ],
    )
    check(
        "no customer message left unanswered",
        [c for c, role in data.last_roles.items() if role != "assistant"],
    )

    booked = collections.Counter(data.appointments)
    check(
        "every booking made exactly once",
        [
            f"{run}:{seq} x{booked[(run, seq)]}"
            for run, seq in data.booking_steps
            if booked[(run, seq)] != 1
        ]
        + [
            f"{run}:{seq} x{n}"
            for (run, seq), n in booked.items()
            if n > 1 and (run, seq) not in data.booking_steps
        ],
    )
    return report
