"""Settings read from environment variables, validated at startup."""

import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str = "postgresql://agent:agent@postgres:5432/agent"
    redis_url: str = "redis://redis:6379/0"
    llm_url: str = "http://fake-llm:8002"
    payments_url: str = "http://fake-payments:8001"
    lease_seconds: int = 15
    heartbeat_seconds: int = 5
    worker_slots: int = 50
    max_steps: int = 10
    llm_max_attempts: int = 3
    crash_after_tool_call: float = 0.0
    poll_interval_ms: int = 200  # how often an idle worker looks for runs
    stream_ttl_seconds: int = 300  # reply stream lifetime after the run
    stream_block_ms: int = 5000  # SSE wait for new events before a check
    otel_endpoint: str = ""  # OTLP/HTTP base URL; empty = no export
    seed_demo_data: bool = False  # demo tenant and orders (FR11)
    metrics_port: int = 0  # worker /metrics port; 0 = not served
    log_json: bool = False  # JSON logs on stdout for Loki (D25)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        defaults = cls()
        settings = cls(
            database_url=env.get("DATABASE_URL", defaults.database_url),
            redis_url=env.get("REDIS_URL", defaults.redis_url),
            llm_url=env.get("LLM_URL", defaults.llm_url),
            payments_url=env.get("PAYMENTS_URL", defaults.payments_url),
            lease_seconds=_int(env, "LEASE_SECONDS", defaults.lease_seconds),
            heartbeat_seconds=_int(
                env, "HEARTBEAT_SECONDS", defaults.heartbeat_seconds
            ),
            worker_slots=_int(env, "WORKER_SLOTS", defaults.worker_slots),
            max_steps=_int(env, "MAX_STEPS", defaults.max_steps),
            llm_max_attempts=_int(
                env, "LLM_MAX_ATTEMPTS", defaults.llm_max_attempts
            ),
            crash_after_tool_call=_float(
                env, "CRASH_AFTER_TOOL_CALL", defaults.crash_after_tool_call
            ),
            poll_interval_ms=_int(
                env, "POLL_INTERVAL_MS", defaults.poll_interval_ms
            ),
            stream_ttl_seconds=_int(
                env, "STREAM_TTL_SECONDS", defaults.stream_ttl_seconds
            ),
            stream_block_ms=_int(
                env, "STREAM_BLOCK_MS", defaults.stream_block_ms
            ),
            otel_endpoint=env.get(
                "OTEL_EXPORTER_OTLP_ENDPOINT", defaults.otel_endpoint
            ),
            seed_demo_data=env.get("SEED_DEMO_DATA", "").lower()
            in ("1", "true", "yes"),
            metrics_port=_int(env, "METRICS_PORT", defaults.metrics_port),
            log_json=env.get("LOG_JSON", "").lower() in ("1", "true", "yes"),
        )
        settings._validate()
        return settings

    def _validate(self) -> None:
        if self.heartbeat_seconds >= self.lease_seconds:
            raise ValueError(
                "HEARTBEAT_SECONDS must be shorter than LEASE_SECONDS"
            )
        for name, value in (
            ("WORKER_SLOTS", self.worker_slots),
            ("MAX_STEPS", self.max_steps),
            ("LLM_MAX_ATTEMPTS", self.llm_max_attempts),
            ("POLL_INTERVAL_MS", self.poll_interval_ms),
            ("STREAM_TTL_SECONDS", self.stream_ttl_seconds),
            ("STREAM_BLOCK_MS", self.stream_block_ms),
        ):
            if value < 1:
                raise ValueError(f"{name} must be at least 1")
        if not 0.0 <= self.crash_after_tool_call <= 1.0:
            raise ValueError("CRASH_AFTER_TOOL_CALL must be between 0 and 1")


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None
