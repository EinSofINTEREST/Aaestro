"""Shared body-cap judgments (#807) — used by the control plane, agentd and the A2A port."""

from __future__ import annotations

import pytest

from aaestro.body_limit import BodyTooLarge, collect_capped, declared_over


async def _gen(*parts: bytes):
    for part in parts:
        yield part


@pytest.mark.parametrize(
    ("declared", "over"),
    [
        ("10", False),
        ("11", True),
        ("0" * 50 + "10", False),
        ("9" * 40, True),
        ("", False),
        ("abc", False),
        ("²", False),
        ("-1", False),
    ],
)
def test_declared_over_judges_ascii_digits_only(declared: str, over: bool) -> None:
    assert declared_over(declared, 10) is over


async def test_collect_capped_joins_up_to_the_limit() -> None:
    assert await collect_capped(_gen(b"ab", b"cd"), 4) == b"abcd"


async def test_collect_capped_stops_at_the_chunk_that_crosses_the_limit() -> None:
    with pytest.raises(BodyTooLarge):
        await collect_capped(_gen(b"abc", b"de"), 4)


async def test_collect_capped_of_nothing_is_empty() -> None:
    assert await collect_capped(_gen(), 4) == b""


async def test_collect_capped_propagates_the_source_error_unwrapped() -> None:
    from starlette.requests import ClientDisconnect

    async def broken():
        yield b"ab"
        raise ClientDisconnect

    with pytest.raises(ClientDisconnect):
        await collect_capped(broken(), 4)
