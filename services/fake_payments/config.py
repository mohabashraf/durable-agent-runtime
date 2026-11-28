"""fake-payments settings, read from environment variables."""

import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class PaymentsConfig:
    db_path: str = "/data/payments.db"
    latency_ms: int = 0
    fail_before_commit_rate: float = 0.0
    fail_after_commit_rate: float = 0.0
    hang_seconds: float = 30.0
    seed: int | None = None

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None
    ) -> "PaymentsConfig":
        env = os.environ if env is None else env
        defaults = cls()
        seed = env.get("SEED")
        config = cls(
            db_path=env.get("PAYMENTS_DB_PATH", defaults.db_path),
            latency_ms=int(env.get("LATENCY_MS", defaults.latency_ms)),
            fail_before_commit_rate=float(
                env.get(
                    "FAIL_BEFORE_COMMIT_RATE", defaults.fail_before_commit_rate
                )
            ),
            fail_after_commit_rate=float(
                env.get(
                    "FAIL_AFTER_COMMIT_RATE", defaults.fail_after_commit_rate
                )
            ),
            hang_seconds=float(env.get("HANG_SECONDS", defaults.hang_seconds)),
            seed=int(seed) if seed is not None else None,
        )
        config._validate()
        return config

    def _validate(self) -> None:
        for name, rate in (
            ("FAIL_BEFORE_COMMIT_RATE", self.fail_before_commit_rate),
            ("FAIL_AFTER_COMMIT_RATE", self.fail_after_commit_rate),
        ):
            if not 0.0 <= rate <= 1.0:
                raise ValueError(f"{name} must be between 0 and 1")
        if self.latency_ms < 0:
            raise ValueError("LATENCY_MS must not be negative")
