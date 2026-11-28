"""Ways the fake LLM misbehaves, like a real provider does."""

import enum
import random

from services.fake_llm.config import LLMConfig


class LLMFault(enum.Enum):
    RATE_LIMIT = "rate_limit"  # 429 with Retry-After
    TIMEOUT = "timeout"  # stalls, then 504
    SLOW = "slow"  # stalls, then answers
    BAD_JSON = "bad_json"  # tool-call arguments are malformed JSON


def choose_fault(
    header: str | None, config: LLMConfig, rng: random.Random
) -> LLMFault | None:
    """Pick a fault: the X-Fault header wins, else the configured rates."""
    if header is not None:
        if header == "none":
            return None
        try:
            return LLMFault(header)
        except ValueError:
            raise ValueError(f"unknown fault {header!r}") from None
    for fault, rate in (
        (LLMFault.RATE_LIMIT, config.rate_limit_rate),
        (LLMFault.TIMEOUT, config.timeout_rate),
        (LLMFault.SLOW, config.slow_rate),
        (LLMFault.BAD_JSON, config.bad_json_rate),
    ):
        if rng.random() < rate:
            return fault
    return None


def corrupt_json(arguments: str) -> str:
    """Truncate JSON so it no longer parses, as real models sometimes do."""
    return arguments[: max(1, len(arguments) // 2)]
