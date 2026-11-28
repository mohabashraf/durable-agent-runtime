import json
import random

import pytest

from services.fake_llm.config import LLMConfig
from services.fake_llm.faults import LLMFault, choose_fault, corrupt_json

pytestmark = pytest.mark.unit


def test_no_fault_when_rates_are_zero():
    rng = random.Random(1)

    assert {choose_fault(None, LLMConfig(), rng) for _ in range(100)} == {None}


@pytest.mark.parametrize(
    ("field", "fault"),
    [
        ("rate_limit_rate", LLMFault.RATE_LIMIT),
        ("timeout_rate", LLMFault.TIMEOUT),
        ("slow_rate", LLMFault.SLOW),
        ("bad_json_rate", LLMFault.BAD_JSON),
    ],
)
def test_rate_of_one_always_injects_that_fault(field, fault):
    config = LLMConfig(**{field: 1.0})

    assert choose_fault(None, config, random.Random(1)) is fault


@pytest.mark.parametrize(
    ("header", "fault"),
    [
        ("rate_limit", LLMFault.RATE_LIMIT),
        ("timeout", LLMFault.TIMEOUT),
        ("slow", LLMFault.SLOW),
        ("bad_json", LLMFault.BAD_JSON),
        ("none", None),
    ],
)
def test_header_overrides_rates(header, fault):
    config = LLMConfig(rate_limit_rate=1.0)

    assert choose_fault(header, config, random.Random(1)) is fault


def test_unknown_header_is_rejected():
    with pytest.raises(ValueError, match="explode"):
        choose_fault("explode", LLMConfig(), random.Random(1))


def test_same_seed_same_faults():
    config = LLMConfig(rate_limit_rate=0.2, slow_rate=0.2, bad_json_rate=0.2)

    first = [choose_fault(None, config, random.Random(3)) for _ in range(30)]
    second = [choose_fault(None, config, random.Random(3)) for _ in range(30)]

    assert first == second


@pytest.mark.parametrize(
    "arguments",
    ['{"order_id": "1001", "amount": 8000}', '{"slot": "2026-12-03"}', "{}"],
)
def test_corrupt_json_is_really_invalid(arguments):
    with pytest.raises(json.JSONDecodeError):
        json.loads(corrupt_json(arguments))


def test_config_from_env():
    config = LLMConfig.from_env(
        {
            "SEED": "4",
            "TOKEN_DELAY_MS": "5",
            "SLOW_SECONDS": "2",
            "TIMEOUT_SECONDS": "9",
            "RETRY_AFTER_SECONDS": "3",
            "EXTRA_LOOKUP_RATE": "0.5",
            "FAULT_RATE_RATE_LIMIT": "0.1",
            "FAULT_RATE_TIMEOUT": "0.2",
            "FAULT_RATE_SLOW": "0.3",
            "FAULT_RATE_BAD_JSON": "0.4",
        }
    )

    assert config == LLMConfig(
        seed=4,
        token_delay_ms=5,
        slow_seconds=2.0,
        timeout_seconds=9.0,
        retry_after_seconds=3,
        extra_lookup_rate=0.5,
        rate_limit_rate=0.1,
        timeout_rate=0.2,
        slow_rate=0.3,
        bad_json_rate=0.4,
    )


def test_config_defaults_have_no_faults():
    config = LLMConfig.from_env({})

    assert config.seed is None
    assert config.rate_limit_rate == config.timeout_rate == 0.0
    assert config.slow_rate == config.bad_json_rate == 0.0


@pytest.mark.parametrize(
    "name",
    [
        "FAULT_RATE_RATE_LIMIT",
        "FAULT_RATE_TIMEOUT",
        "FAULT_RATE_SLOW",
        "FAULT_RATE_BAD_JSON",
        "EXTRA_LOOKUP_RATE",
    ],
)
def test_config_rejects_rates_outside_zero_to_one(name):
    with pytest.raises(ValueError, match=name):
        LLMConfig.from_env({name: "2"})
