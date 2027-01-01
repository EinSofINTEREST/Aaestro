"""The shared body cap middleware (#1263) — every HTTP surface reads its body through it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from typing import Any

import fastapi
import pytest

from aaestro import body_limit
from aaestro.body_limit import BodyCap, BodyCutOff, BodyTooLarge, declared_over

LIMIT = 10
MIB = 1024 * 1024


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


def test_the_drain_limits() -> None:
    assert (body_limit.DRAIN_MAX_BYTES, body_limit.DRAIN_TIMEOUT_S) == (16 * MIB, 5.0)


class Client:
    """ASGI ``receive`` 대역 — 조각을 다 내면 끊긴 것으로 답한다."""

    def __init__(
        self, sizes: Iterable[int], *, more: bool = False, stall_after: int | None = None
    ) -> None:
        self.sizes = list(sizes)
        self.more = more
        self.stall_after = stall_after
        self.stalled = asyncio.Event()
        self.calls = 0

    async def __call__(self) -> dict[str, Any]:
        self.calls += 1
        if self.stall_after is not None and self.calls > self.stall_after:
            self.stalled.set()
            await asyncio.Event().wait()
        if self.calls > len(self.sizes):
            return {"type": "http.disconnect"}
        more = self.more or self.calls < len(self.sizes)
        return {
            "type": "http.request",
            "body": b"x" * self.sizes[self.calls - 1],
            "more_body": more,
        }


async def read(
    client: Client,
    *,
    declared: int | None = None,
    limit: int | Callable[[Any], int] = LIMIT,
    drain_if: Any = None,
    times: int = 1,
) -> list[Any]:
    """본문을 끝까지 읽기를 ``times`` 번 — 메시지 또는 예외 종류를 차례로 돌려준다."""
    seen: list[Any] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        scope["route"] = "matched"
        for _ in range(times):
            try:
                while True:
                    message = await receive()
                    seen.append(len(message["body"]) if "body" in message else message["type"])
                    if not message.get("more_body"):
                        break
            except fastapi.HTTPException as err:  # FastAPI 가 본문을 읽다 그대로 올리는 종류
                seen.append(type(err))

    headers = [] if declared is None else [(b"content-length", str(declared).encode())]
    scope = {"type": "http", "headers": headers}
    await BodyCap(app, limit=limit, drain_if=drain_if)(scope, client, None)  # type: ignore[arg-type]
    return seen


async def test_a_body_at_the_limit_passes_and_later_receives_reach_the_server() -> None:
    client = Client([4, 6])

    assert await read(client, times=2) == [4, 6, "http.disconnect"]  # 끊김 감시는 그대로 흐른다


async def test_the_limit_is_asked_at_the_first_read_once() -> None:
    asked = []

    def limit(scope: Any) -> int:
        asked.append(scope["route"])
        return LIMIT

    await read(Client([1, 1]), limit=limit)

    assert asked == ["matched"]


@pytest.mark.parametrize(
    ("declared", "sizes", "calls"),
    [
        (11, [11], 1),
        (20, [5] * 4, 4),  # 한도와 같다 — 끝까지
        (21, [21], 0),  # 한도를 넘는 선언 — 손대지 않는다
        (None, [5] * 4, 4),
        (None, [5] * 9, 5),  # 한도를 넘긴 청크에서 멈춘다
        (None, [21, 5], 1),  # 첫 청크가 이미 한도를 넘었다
    ],
)
async def test_an_oversized_body_is_drained_within_the_ceiling(
    declared: int | None, sizes: list[int], calls: int
) -> None:
    client = Client(sizes)

    assert (await read(client, declared=declared))[-1] is BodyTooLarge
    assert client.calls == calls


@pytest.mark.parametrize(("declared", "calls"), [(13, 1), (14, 0)])
async def test_the_ceiling_adds_at_most_the_drain_maximum(
    monkeypatch: pytest.MonkeyPatch, declared: int, calls: int
) -> None:
    monkeypatch.setattr(body_limit, "DRAIN_MAX_BYTES", 3)
    client = Client([declared])

    assert await read(client, declared=declared) == [BodyTooLarge]
    assert client.calls == calls


async def test_a_refused_request_is_refused_again_without_reading() -> None:
    client = Client([11], more=True)

    assert await read(client, declared=21, times=2) == [BodyTooLarge, BodyTooLarge]
    assert client.calls == 0


@pytest.mark.parametrize("sizes", [[], [5], [5, 6]])  # 첫 읽기 · 읽는 중 · 버리는 중
async def test_a_client_gone_mid_body_is_a_cut_off_body(sizes: list[int]) -> None:
    assert (await read(Client(sizes, more=True)))[-1] is BodyCutOff


@pytest.mark.parametrize(
    ("declared", "sizes", "asked", "calls"),
    [
        (10, [10], 0, 1),
        (11, [5] * 3, 1, 0),
        (21, [5] * 3, 0, 0),  # 어차피 버리지 않는다
        (None, [5] * 4, 1, 3),
        (None, [5, 6], 0, 2),  # 다 받았다
    ],
)
async def test_drain_if_is_asked_only_when_there_is_something_to_drain(
    declared: int | None, sizes: list[int], asked: int, calls: int
) -> None:
    questions = []

    async def no(scope: Any) -> bool:
        questions.append(scope)
        return False

    client = Client(sizes)
    await read(client, declared=declared, drain_if=no)

    assert (len(questions), client.calls) == (asked, calls)


@pytest.mark.parametrize(("declared", "stall_after"), [(None, 3), (11, 1)])
async def test_a_stalled_drain_ends_at_the_time_limit(
    monkeypatch: pytest.MonkeyPatch, declared: int | None, stall_after: int
) -> None:
    monkeypatch.setattr(body_limit, "DRAIN_TIMEOUT_S", 0.01)
    client = Client([5] * 4, stall_after=stall_after)

    async with asyncio.timeout(10):
        assert (await read(client, declared=declared))[-1] is BodyTooLarge

    assert client.calls == stall_after + 1


async def test_a_cancellation_during_the_drain_propagates() -> None:
    client = Client([5] * 4, stall_after=1)
    task = asyncio.create_task(read(client, declared=11))
    async with asyncio.timeout(10):
        await client.stalled.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_other_scopes_pass_through_untouched() -> None:
    client = Client([])
    given = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        given.append(receive)

    await BodyCap(app, limit=0)({"type": "lifespan"}, client, None)  # type: ignore[arg-type]

    assert given == [client]
