"""The chaos audit must pass clean data and catch every corruption."""

import dataclasses

import pytest

from chaos.audit import AuditData, audit

pytestmark = pytest.mark.unit


def clean() -> AuditData:
    """Two runs: a $80 refund that completed, a booking run that failed."""
    return AuditData(
        ledger=[
            {
                "refund_id": "re_1",
                "idempotency_key": "r1:4",
                "order_id": "o1",
                "amount": 8000,
            },
        ],
        order_totals={"o1": 8000, "o2": 50000},
        runs=[
            {"id": "r1", "status": "completed", "conversation_id": "c1"},
            {"id": "r2", "status": "failed", "conversation_id": "c2"},
        ],
        refunds=[
            {
                "run_id": "r1",
                "step_seq": 4,
                "order_id": "o1",
                "amount": 8000,
                "status": "issued",
                "payment_ref": "re_1",
            },
        ],
        reply_steps=[("r1", 5)],
        replies=[("r1", 5), ("r2", None)],
        last_roles={"c1": "assistant", "c2": "assistant"},
        booking_steps=[("r2", 2)],
        appointments=[("r2", 2)],
        pending_approvals=0,
    )


def failing(report) -> list[str]:
    return [check.name for check in report.checks if not check.passed]


def test_clean_data_passes_every_check():
    report = audit(clean())

    assert report.passed
    assert failing(report) == []
    assert len(report.checks) == 10


def test_report_renders_one_line_per_check():
    text = audit(clean()).render()

    assert sum(line.startswith("PASS") for line in text.splitlines()) == 10
    assert "RESULT: PASS" in text


def corrupt(**changes) -> AuditData:
    return dataclasses.replace(clean(), **changes)


@pytest.mark.parametrize(
    ("data", "check"),
    [
        (
            corrupt(ledger=clean().ledger * 2),
            "each payment key used once",
        ),
        (
            corrupt(
                ledger=clean().ledger
                + [
                    {
                        "refund_id": "re_9",
                        "idempotency_key": "r9:4",
                        "order_id": "o2",
                        "amount": 100,
                    }
                ]
            ),
            "every payment recorded as issued",
        ),
        (
            corrupt(ledger=[]),
            "every issued refund was paid",
        ),
        (
            corrupt(
                refunds=[
                    {
                        **clean().refunds[0],
                        "status": "reserved",
                        "payment_ref": None,
                    }
                ],
                ledger=[],
            ),
            "no refund left reserved",
        ),
        (
            corrupt(order_totals={"o1": 5000, "o2": 50000}),
            "no order refunded beyond its total",
        ),
        (
            corrupt(
                runs=[
                    {"id": "r1", "status": "running", "conversation_id": "c1"}
                ]
            ),
            "no run left unfinished",
        ),
        (
            corrupt(pending_approvals=1),
            "no run left unfinished",
        ),
        (
            corrupt(replies=[("r2", None)]),
            "every reply saved exactly once",
        ),
        (
            corrupt(replies=[("r1", 5), ("r1", 5), ("r2", None)]),
            "every reply saved exactly once",
        ),
        (
            corrupt(replies=[("r1", 5)]),
            "every failed run has one apology",
        ),
        (
            corrupt(replies=[("r1", 5), ("r2", None), ("r2", None)]),
            "every failed run has one apology",
        ),
        (
            corrupt(last_roles={"c1": "assistant", "c2": "customer"}),
            "no customer message left unanswered",
        ),
        (
            corrupt(appointments=[("r2", 2), ("r2", 2)]),
            "every booking made exactly once",
        ),
        (
            corrupt(appointments=[]),
            "every booking made exactly once",
        ),
    ],
)
def test_each_corruption_fails_its_own_check(data, check):
    report = audit(data)

    assert not report.passed
    assert failing(report) == [check]
    assert "RESULT: FAIL" in report.render()


def test_failure_detail_names_the_offenders():
    report = audit(corrupt(ledger=clean().ledger * 2))

    [check] = [c for c in report.checks if not c.passed]
    assert "r1:4" in check.detail
