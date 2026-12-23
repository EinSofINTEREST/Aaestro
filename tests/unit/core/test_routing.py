"""Rendezvous scoring — fixed vectors pin the bytes across the move to core (#853).

값은 launcher 의 옛 ``_rendezvous`` 로 옮기기 전에 계산했다 — 바뀌면 재개의 레플리카 고정이 깨진다.
"""

from __future__ import annotations

import pytest

from aaestro.core.routing import rendezvous


@pytest.mark.parametrize(
    ("key", "member", "expected"),
    [
        ("task-a", 0, "95390db84e3f7ab8"),
        ("task-a", 1, "e66e9665c7e16764"),
        ("task-b", 2, "f41e64bdedec1a8e"),
        ("t", "10.0.0.1:9100", "8f4687131a9d4b3b"),
    ],
)
def test_rendezvous_known_inputs_returns_pinned_scores(key, member, expected):
    assert rendezvous(key, member).hex() == expected
