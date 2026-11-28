"""fake-llm settings, read from environment variables."""

import os
from collections.abc import Mapping
from dataclasses import dataclass

_RATES = {
    "rate_limit_rate": "FAULT_RATE_RATE_LIMIT",
    "timeout_rate": "FAULT_RATE_TIMEOUT",
    "slow_rate": "FAULT_RATE_SLOW",
    "bad_json_rate": "FAULT_RATE_BAD_JSON",
    "extra_lookup_rate": "EXTRA_LOOKUP_RATE",
}


@dataclass(frozen=True)
class LLMConfig:
    seed: int | None = None
    token_delay_ms: int = 20
    slow_seconds: float = 5.0
    timeout_seconds: float = 60.0
    retry_after_seconds: int = 1
    extra_lookup_rate: float = 0.1  # "doesn't always answer the same"
    rate_limit_rate: float = 0.0
    timeout_rate: float = 0.0
    slow_rate: float = 0.0
    bad_json_rate: float = 0.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "LLMConfig":
        env = os.environ if env is None else env
        defaults = cls()
        seed = env.get("SEED")
        rates = {
            field: float(env.get(name, getattr(defaults, field)))
            for field, name in _RATES.items()
        }
        config = cls(
            seed=int(seed) if seed is not None else None,
            token_delay_ms=int(
                env.get("TOKEN_DELAY_MS", defaults.token_delay_ms)
            ),
            slow_seconds=float(env.get("SLOW_SECONDS", defaults.slow_seconds)),
            timeout_seconds=float(
                env.get("TIMEOUT_SECONDS", defaults.timeout_seconds)
            ),
            retry_after_seconds=int(
                env.get("RETRY_AFTER_SECONDS", defaults.retry_after_seconds)
            ),
            **rates,
        )
        config._validate()
        return config

    def _validate(self) -> None:
        for field, name in _RATES.items():
            if not 0.0 <= getattr(self, field) <= 1.0:
                raise ValueError(f"{name} must be between 0 and 1")
