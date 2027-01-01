"""이그레스 프록시의 본문 상한 (#1243) — 자격 확인 뒤, 넘친 본문은 한도까지 버리고 413."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from aaestro import body_limit
from aaestro.access.model import ResourceKind
from aaestro.egress import providers
from aaestro.egress.providers import (
    ANTHROPIC_ENDPOINTS,
    DECISION_ENDPOINTS,
    EGRESS_ERROR_CODE_HEADER,
    Upstream,
    create_provider_app,
)
from tests.fixtures import body_cap
from tests.fixtures.body_cap import SOCKET_LIMIT, send_sized, serve
from tests.unit.egress.test_mcp import PUBLIC, Identities, Server, termination, tool_call

LIMIT = 200
CHUNK = b"x" * (LIMIT // 4)
CREDENTIAL = "cred-researcher"
SURFACES = ["/anthropic/v1/messages", "/decision/jev/v1/systemone", "/mcp/corp"]
CAPS = ((providers, "EGRESS_PROVIDER_BODY_MAX_BYTES"), (providers, "EGRESS_MCP_BODY_MAX_BYTES"))
# 아래 fixture 가 덮기 전의 선언 값
DECLARED = tuple(getattr(module, name) for module, name in CAPS)


@pytest.fixture(autouse=True)
def small_limit(monkeypatch):
    for module, name in CAPS:
        monkeypatch.setattr(module, name, LIMIT)


@pytest.fixture
def upstream():
    return Server()


@pytest.fixture
def app(tmp_path, upstream):
    registry = Identities()
    registry.allowed |= {"anthropic", "jev"}

    async def resolver(host, port):
        return [PUBLIC]

    return create_provider_app(
        registry,
        {
            "anthropic": Upstream(
                base_url="https://api.example",
                target="anthropic",
                api_key="k",
                endpoints=ANTHROPIC_ENDPOINTS,
            )
        },
        decision_upstreams={
            "jev": Upstream(
                base_url="https://jev.example",
                target="jev",
                api_key="k",
                endpoints=DECISION_ENDPOINTS["jev"],
                resource=ResourceKind.DECISION,
            )
        },
        http=httpx.AsyncClient(transport=httpx.MockTransport(upstream.handle)),
        resolver=resolver,
        routers=[termination(tmp_path, registry, upstream).router()],
    )


async def call(app, path, chunks, *, credential=CREDENTIAL, **options):
    headers = {"authorization": f"Bearer {credential}"} if credential else {}
    return await body_cap.call(app, path, chunks, headers=headers, **options)


def sized(size: int) -> bytes:
    # JSON 뒤의 공백은 유효하다 — 세 창구 모두에 통하는 본문
    return json.dumps(tool_call("search")).encode().ljust(size)


def assert_too_large(answer: httpx.Response) -> None:
    assert answer.status_code == 413
    assert answer.json()["error"]["code"] == "VAL_002"
    assert answer.headers["connection"] == "close"
    assert EGRESS_ERROR_CODE_HEADER not in answer.headers


def test_the_declared_limits():
    assert DECLARED == (16 * 1024 * 1024, 4 * 1024 * 1024)


@pytest.mark.parametrize("path", SURFACES)
@pytest.mark.parametrize("declared", [LIMIT + 1, LIMIT * 2])
async def test_declared_oversize_is_drained_before_the_refusal(app, upstream, path, declared):
    answer, read = await call(app, path, [b"x"] * declared, declared=declared)

    assert_too_large(answer)
    assert (read.chunks, upstream.seen) == (declared, [])


@pytest.mark.parametrize("path", SURFACES)
async def test_declared_past_the_drain_limit_is_refused_without_reading(app, upstream, path):
    answer, read = await call(app, path, [b"x"], declared=LIMIT * 2 + 1)

    assert_too_large(answer)
    assert (read.chunks, upstream.seen) == (0, [])


@pytest.mark.parametrize("path", SURFACES)
@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ([CHUNK] * 8, 8),  # 정확히 2배 — 끝까지
        ([CHUNK] * 12, 9),  # 2배를 넘기는 청크에서 멈춘다
        ([CHUNK * 9, CHUNK], 1),  # 첫 청크가 이미 2배를 넘었다
    ],
)
async def test_an_undeclared_stream_is_drained_up_to_twice_the_limit(
    app, upstream, path, chunks, expected
):
    answer, read = await call(app, path, chunks)

    assert_too_large(answer)
    assert (read.chunks, upstream.seen) == (expected, [])


@pytest.mark.parametrize("path", SURFACES)
@pytest.mark.parametrize(
    ("declared", "stall_after"),
    [(None, 5), (LIMIT + 1, 1)],  # 선언이 넘으면 첫 청크부터 버리기다
)
async def test_a_stalled_drain_is_refused_after_the_time_limit(
    app, path, declared, stall_after, monkeypatch
):
    monkeypatch.setattr(body_limit, "DRAIN_TIMEOUT_S", 0.01)

    async with asyncio.timeout(10):
        answer, read = await call(
            app, path, [CHUNK] * 8, declared=declared, stall_after=stall_after
        )

    assert_too_large(answer)
    assert read.chunks == stall_after


async def test_a_cancellation_during_the_drain_is_not_turned_into_a_refusal(app):
    stalled = asyncio.Event()
    task = asyncio.create_task(
        call(app, SURFACES[0], [CHUNK] * 8, declared=LIMIT + 1, stall_after=1, stalled=stalled)
    )
    async with asyncio.timeout(10):
        await stalled.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_the_time_limit_does_not_cover_a_body_within_the_limit(app, upstream, monkeypatch):
    monkeypatch.setattr(body_limit, "DRAIN_TIMEOUT_S", 0.0)

    answer, _ = await call(app, SURFACES[0], [b"{", b"}"], declared=2)

    assert (answer.status_code, len(upstream.seen)) == (200, 1)


async def test_drained_chunks_are_not_kept(app):
    alive = 0
    held = []

    class Tracked(bytes):
        def __del__(self):
            nonlocal alive
            alive -= 1

    class Chunks:
        """꺼낼 때마다 그때까지 살아 있는 조각 수를 적는다."""

        def __iter__(self):
            nonlocal alive
            for _ in range(8):
                held.append(alive)
                alive += 1
                yield Tracked(CHUNK)

    answer, _ = await call(app, SURFACES[0], Chunks(), total=8)

    assert_too_large(answer)
    assert held[4] >= 4  # 상한까지는 모은다 — 계수가 실제로 조각을 본다
    assert max(held[5:]) <= 5  # 넘긴 조각까지만 — 버린 조각은 쌓이지 않는다


@pytest.mark.parametrize("path", SURFACES)
async def test_a_body_at_the_limit_reaches_the_upstream_unchanged(app, upstream, path):
    body = sized(LIMIT)

    answer, _ = await call(app, path, [body], declared=LIMIT)

    assert answer.status_code == 200
    [sent] = upstream.seen
    assert sent.content == body


@pytest.mark.parametrize("path", SURFACES)
async def test_one_byte_over_the_limit_sends_nothing_upstream(app, upstream, path):
    answer, _ = await call(app, path, [sized(LIMIT + 1)])

    assert_too_large(answer)
    assert upstream.seen == []


@pytest.mark.parametrize("credential", [None, "stolen"])
@pytest.mark.parametrize("path", SURFACES)
async def test_the_credential_is_refused_before_the_body_is_read(app, path, credential):
    answer, read = await call(app, path, [b"x"], declared=LIMIT * 10, credential=credential)

    assert (answer.status_code, answer.json()["error"]["code"], read.calls) == (401, "ACC_001", 0)


@pytest.mark.parametrize("path", SURFACES)
@pytest.mark.parametrize("disconnect_after", [1, 5])  # 읽는 중, 버리는 중
async def test_a_client_that_disconnects_mid_body_is_400(app, path, disconnect_after):
    answer, _ = await call(app, path, [CHUNK] * 8, disconnect_after=disconnect_after)

    assert (answer.status_code, answer.json()["error"]["code"]) == (400, "VAL_002")


@pytest.fixture
def socket_limit(monkeypatch, small_limit):
    for module, name in CAPS:
        monkeypatch.setattr(module, name, SOCKET_LIMIT)


@pytest.mark.usefixtures("socket_limit")
@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("path", SURFACES)
async def test_a_real_client_receives_the_413(app, upstream, path, chunked):
    headers = {"authorization": f"Bearer {CREDENTIAL}"}
    async with serve(app) as base:
        for size in [SOCKET_LIMIT + 1, SOCKET_LIMIT * 3 // 2, SOCKET_LIMIT * 2] * 5:
            assert_too_large(await send_sized(base + path, size, chunked=chunked, headers=headers))

    assert upstream.seen == []


@pytest.mark.usefixtures("socket_limit")
@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("path", SURFACES)
async def test_a_real_client_far_past_the_limit_is_cut_off(app, upstream, path, chunked):
    headers = {"authorization": f"Bearer {CREDENTIAL}"}
    async with serve(app) as base:
        with pytest.raises(httpx.TransportError):
            await send_sized(base + path, SOCKET_LIMIT * 8, chunked=chunked, headers=headers)

    assert upstream.seen == []


@pytest.mark.parametrize(
    ("path", "limit"), [(SURFACES[0], LIMIT), (SURFACES[1], LIMIT), (SURFACES[2], LIMIT // 2)]
)
async def test_each_surface_has_its_own_limit(app, monkeypatch, path, limit):
    monkeypatch.setattr(providers, "EGRESS_MCP_BODY_MAX_BYTES", LIMIT // 2)

    at, _ = await call(app, path, [sized(limit)])
    over, _ = await call(app, path, [sized(limit + 1)])

    assert at.status_code == 200
    assert_too_large(over)
