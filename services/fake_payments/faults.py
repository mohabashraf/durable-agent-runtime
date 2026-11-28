"""Which failure, if any, a refund request suffers."""

import enum
import random

from services.fake_payments.config import PaymentsConfig


class Fault(enum.Enum):
    BEFORE_COMMIT = "before_commit"  # nothing paid, error returned
    AFTER_COMMIT_500 = "after_commit_500"  # paid, then error returned
    AFTER_COMMIT_HANG = "after_commit_hang"  # paid, then no timely answer


def choose_fault(
    header: str | None, config: PaymentsConfig, rng: random.Random
) -> Fault | None:
    """Pick a fault: the X-Fault header wins, else the configured rates."""
    if header is not None:
        if header == "none":
            return None
        try:
            return Fault(header)
        except ValueError:
            raise ValueError(f"unknown fault {header!r}") from None
    if rng.random() < config.fail_before_commit_rate:
        return Fault.BEFORE_COMMIT
    if rng.random() < config.fail_after_commit_rate:
        return rng.choice([Fault.AFTER_COMMIT_500, Fault.AFTER_COMMIT_HANG])
    return None
