"""The crash failpoint used by the chaos test (D16)."""

import random

import pytest

from app.worker.loop import maybe_crash

pytestmark = pytest.mark.unit


def test_probability_zero_never_exits():
    exits = []

    for _ in range(100):
        maybe_crash(0.0, random.Random(1), exit=exits.append)

    assert exits == []


def test_probability_one_always_exits_with_status_1():
    exits = []

    maybe_crash(1.0, random.Random(1), exit=exits.append)

    assert exits == [1]


def test_probability_is_respected_roughly():
    exits = []
    rng = random.Random(7)

    for _ in range(1000):
        maybe_crash(0.1, rng, exit=exits.append)

    assert 60 < len(exits) < 140
