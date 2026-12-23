"""ULID issuance and format check (#1131)."""

from __future__ import annotations

import pytest

from aaestro.core import identifiers
from aaestro.core.identifiers import identifier_problem, is_ulid, new_ulid
from aaestro.core.manifest import NAME_PATTERN
from aaestro.runtime.control import is_path_segment


def test_new_ulid_value_is_a_valid_identifier_everywhere():
    value = new_ulid()

    assert is_ulid(value)
    assert identifier_problem(value) is None
    assert is_path_segment(value)
    assert NAME_PATTERN.fullmatch(value)


def test_new_ulid_ten_thousand_issues_do_not_collide():
    values = [new_ulid() for _ in range(10_000)]

    assert len(set(values)) == 10_000
    assert all(is_ulid(v) for v in values)


def test_new_ulid_zero_clock_gives_zero_time_prefix():
    assert new_ulid(clock=lambda: 0.0)[:10] == "0000000000"


def test_new_ulid_encodes_a_fixed_time():
    # 1_000_000 ms (= 0xF4240) 을 50비트로 5비트씩 끊어 Crockford 로 옮긴 값
    assert new_ulid(clock=lambda: 1000.0)[:10] == "000000ygj0"


def test_new_ulid_uses_eighty_random_bits(monkeypatch):
    asked: list[int] = []

    def randbits(bits: int) -> int:
        asked.append(bits)
        return (1 << 80) - 1

    monkeypatch.setattr(identifiers.secrets, "randbits", randbits)

    assert new_ulid(clock=lambda: 0.0)[10:] == "z" * 16
    assert asked == [80]


@pytest.mark.parametrize("seconds", [-1.0, -0.0001, 2**48 / 1000 + 1])
def test_new_ulid_time_out_of_range_raises(seconds):
    with pytest.raises(ValueError):
        new_ulid(clock=lambda: seconds)


@pytest.mark.parametrize(
    "value",
    [
        "0" * 25,
        "0" * 27,
        "0" * 25 + "A",
        "0" * 25 + "i",
        "0" * 25 + "l",
        "0" * 25 + "o",
        "0" * 25 + "u",
        "8" + "0" * 25,
        None,
        12,
    ],
)
def test_is_ulid_rejects_malformed(value):
    assert not is_ulid(value)


def test_is_ulid_accepts_the_largest_first_character():
    assert is_ulid("7" + "z" * 25)
