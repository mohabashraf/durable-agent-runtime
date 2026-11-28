import pytest

from app.config import Settings

pytestmark = pytest.mark.unit


def test_defaults_match_the_architecture():
    settings = Settings.from_env({})

    assert settings.lease_seconds == 15
    assert settings.heartbeat_seconds == 5
    assert settings.worker_slots == 50
    assert settings.max_steps == 10
    assert settings.llm_max_attempts == 3
    assert settings.crash_after_tool_call == 0.0
    assert settings.poll_interval_ms == 200
    assert settings.llm_url == "http://fake-llm:8002"
    assert settings.payments_url == "http://fake-payments:8001"
    assert settings.stream_ttl_seconds == 300
    assert settings.stream_block_ms == 5000
    assert settings.otel_endpoint == ""
    assert settings.seed_demo_data is False
    assert settings.metrics_port == 0  # off unless configured


def test_environment_overrides_defaults():
    settings = Settings.from_env(
        {
            "DATABASE_URL": "postgresql://u:p@db:5432/x",
            "REDIS_URL": "redis://cache:6379/1",
            "LEASE_SECONDS": "30",
            "HEARTBEAT_SECONDS": "10",
            "WORKER_SLOTS": "7",
            "CRASH_AFTER_TOOL_CALL": "0.25",
            "POLL_INTERVAL_MS": "50",
            "LLM_URL": "http://llm:9",
            "PAYMENTS_URL": "http://pay:9",
            "STREAM_TTL_SECONDS": "60",
            "STREAM_BLOCK_MS": "250",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://tempo:4318",
            "SEED_DEMO_DATA": "1",
            "METRICS_PORT": "9100",
        }
    )

    assert settings.database_url == "postgresql://u:p@db:5432/x"
    assert settings.redis_url == "redis://cache:6379/1"
    assert settings.lease_seconds == 30
    assert settings.heartbeat_seconds == 10
    assert settings.worker_slots == 7
    assert settings.crash_after_tool_call == 0.25
    assert settings.poll_interval_ms == 50
    assert settings.llm_url == "http://llm:9"
    assert settings.payments_url == "http://pay:9"
    assert settings.stream_ttl_seconds == 60
    assert settings.stream_block_ms == 250
    assert settings.otel_endpoint == "http://tempo:4318"
    assert settings.seed_demo_data is True
    assert settings.metrics_port == 9100


def test_non_integer_value_names_the_variable():
    with pytest.raises(ValueError, match="WORKER_SLOTS"):
        Settings.from_env({"WORKER_SLOTS": "many"})


def test_non_number_probability_names_the_variable():
    with pytest.raises(ValueError, match="CRASH_AFTER_TOOL_CALL"):
        Settings.from_env({"CRASH_AFTER_TOOL_CALL": "often"})


def test_heartbeat_must_be_shorter_than_lease():
    with pytest.raises(ValueError, match="HEARTBEAT_SECONDS"):
        Settings.from_env({"LEASE_SECONDS": "10", "HEARTBEAT_SECONDS": "10"})


@pytest.mark.parametrize("value", ["-0.1", "1.5"])
def test_crash_probability_must_be_between_zero_and_one(value):
    with pytest.raises(ValueError, match="CRASH_AFTER_TOOL_CALL"):
        Settings.from_env({"CRASH_AFTER_TOOL_CALL": value})


@pytest.mark.parametrize(
    "name",
    [
        "WORKER_SLOTS",
        "MAX_STEPS",
        "LLM_MAX_ATTEMPTS",
        "POLL_INTERVAL_MS",
        "STREAM_TTL_SECONDS",
        "STREAM_BLOCK_MS",
    ],
)
def test_counts_must_be_positive(name):
    with pytest.raises(ValueError, match=name):
        Settings.from_env({name: "0"})
