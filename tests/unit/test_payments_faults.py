import random

import pytest

from services.fake_payments.config import PaymentsConfig
from services.fake_payments.faults import Fault, choose_fault

pytestmark = pytest.mark.unit


def _config(**overrides) -> PaymentsConfig:
    return PaymentsConfig(**overrides)


def test_no_fault_when_rates_are_zero():
    rng = random.Random(1)

    faults = [choose_fault(None, _config(), rng) for _ in range(100)]

    assert faults == [None] * 100


def test_before_commit_rate_of_one_always_fails_before_commit():
    config = _config(fail_before_commit_rate=1.0)

    assert choose_fault(None, config, random.Random(1)) is Fault.BEFORE_COMMIT


def test_after_commit_rate_of_one_picks_an_after_commit_fault():
    config = _config(fail_after_commit_rate=1.0)
    rng = random.Random(7)

    faults = {choose_fault(None, config, rng) for _ in range(50)}

    assert faults == {Fault.AFTER_COMMIT_500, Fault.AFTER_COMMIT_HANG}


def test_same_seed_gives_same_faults():
    config = _config(fail_before_commit_rate=0.3, fail_after_commit_rate=0.3)

    first = [choose_fault(None, config, random.Random(42)) for _ in range(20)]
    second = [choose_fault(None, config, random.Random(42)) for _ in range(20)]

    assert first == second


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("before_commit", Fault.BEFORE_COMMIT),
        ("after_commit_500", Fault.AFTER_COMMIT_500),
        ("after_commit_hang", Fault.AFTER_COMMIT_HANG),
        ("none", None),
    ],
)
def test_header_overrides_configured_rates(header, expected):
    config = _config(fail_before_commit_rate=1.0)

    assert choose_fault(header, config, random.Random(1)) is expected


def test_unknown_header_value_is_rejected():
    with pytest.raises(ValueError, match="explode"):
        choose_fault("explode", _config(), random.Random(1))


def test_config_from_env_reads_all_settings():
    config = PaymentsConfig.from_env(
        {
            "PAYMENTS_DB_PATH": "/tmp/x.db",
            "LATENCY_MS": "25",
            "FAIL_BEFORE_COMMIT_RATE": "0.1",
            "FAIL_AFTER_COMMIT_RATE": "0.2",
            "HANG_SECONDS": "3",
            "SEED": "9",
        }
    )

    assert config == PaymentsConfig(
        db_path="/tmp/x.db",
        latency_ms=25,
        fail_before_commit_rate=0.1,
        fail_after_commit_rate=0.2,
        hang_seconds=3.0,
        seed=9,
    )


def test_config_defaults_inject_no_faults():
    config = PaymentsConfig.from_env({})

    assert config.fail_before_commit_rate == 0.0
    assert config.fail_after_commit_rate == 0.0
    assert config.latency_ms == 0
    assert config.seed is None


@pytest.mark.parametrize(
    "name", ["FAIL_BEFORE_COMMIT_RATE", "FAIL_AFTER_COMMIT_RATE"]
)
def test_config_rejects_rates_outside_zero_to_one(name):
    with pytest.raises(ValueError, match=name):
        PaymentsConfig.from_env({name: "1.5"})


def test_config_rejects_negative_latency():
    with pytest.raises(ValueError, match="LATENCY_MS"):
        PaymentsConfig.from_env({"LATENCY_MS": "-1"})
