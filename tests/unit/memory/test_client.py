"""The agent-side Memory Service client keeps one connection pool (#321).

auto-recall 과 ``memory_search`` 는 태스크마다 서비스를 부른다 — 요청마다 클라이언트를 만들고
닫으면 호출마다 커넥션을 새로 맺는다.
"""

from __future__ import annotations

import httpx
import pytest

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.memory import client as memory_client
from aaestro.memory.client import HttpMemoryAccess


@pytest.fixture
def created(monkeypatch) -> list[httpx.AsyncClient]:
    """이 모듈이 만드는 클라이언트를 기록한다 — 응답은 MockTransport 가 준다."""
    clients: list[httpx.AsyncClient] = []
    real = httpx.AsyncClient

    def factory(**kwargs):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
        client = real(transport=transport, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(memory_client.httpx, "AsyncClient", factory)
    return clients


async def test_consecutive_calls_share_one_client(created):
    access = HttpMemoryAccess(base_url="http://memory:8090", token="t")

    await access.search("first")
    await access.search("second")

    assert len(created) == 1
    assert not created[0].is_closed
    await access.aclose()


async def test_closing_releases_the_client_it_created(created):
    access = HttpMemoryAccess(base_url="http://memory:8090", token="t")
    await access.search("q")

    await access.aclose()

    assert created[0].is_closed


async def test_an_injected_client_stays_with_its_owner():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
    async with httpx.AsyncClient(transport=transport) as injected:
        access = HttpMemoryAccess(base_url="http://memory:8090", token="t", client=injected)
        await access.search("q")

        await access.aclose()

        assert not injected.is_closed


async def test_the_run_header_is_carried_per_call_only():
    """run 은 호출 인자다 — 넘기지 않은 호출에는 헤더가 없고, direct- run 도 싣지 않는다 (#610)."""
    seen: list[str | None] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get(memory_client.MEMORY_RUN_HEADER))
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        access = HttpMemoryAccess(base_url="http://memory:8090", token="t", client=http)
        await access.search("q", run_id="run-1")
        await access.search("q")
        await access.search("q", run_id="direct-9")
        await access.spaces(run_id="run-2")
        await access.search("q", run_id="실행 1/%")

    assert seen == ["run-1", None, None, "run-2", "%EC%8B%A4%ED%96%89%201%2F%25"]


def test_the_client_holds_no_run():
    """run 기본값을 쥐는 클라이언트는 동시 태스크의 run 을 섞는다 — 생성자가 run 을 받지 않는다."""
    with pytest.raises(TypeError):
        HttpMemoryAccess(base_url="http://memory:8090", token="t", run_id="run-1")  # type: ignore[call-arg]


# --- 회상 필터 자리 (#596) --------------------------------------------------------


def _hit(content: str, score: float) -> dict:
    from aaestro.memory.entry import MemoryEntry, MemoryKind, MemorySource

    entry = MemoryEntry(
        space="local::longterm",
        kind=MemoryKind.FACT,
        content=content,
        source=MemorySource(agent="a"),
    )
    return {"entry": entry.model_dump(mode="json"), "score": score, "space": "local::longterm"}


HITS = [_hit("above one", 0.9), _hit("below", 0.1), _hit("above two", 0.8)]


async def _recall(budget_tokens: int = 2000, **kwargs) -> str:
    from aaestro.modules.memoryset import RecallSpec

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=HITS))
    policy = RecallSpec(auto=True, k=5, min_score=0.5, budget_tokens=budget_tokens)
    async with httpx.AsyncClient(transport=transport) as http:
        access = HttpMemoryAccess(base_url="http://memory:8090", token="t", client=http)
        return await access.recall_for_task("q", policy=policy, **kwargs)


async def test_recall_for_task_identity_refine_renders_the_same_bytes():
    seen: list[list[str]] = []

    async def identity(hits):
        seen.append([hit.entry.content for hit in hits])
        return hits

    assert await _recall(refine=identity) == await _recall()
    # 문턱 뒤에 선다 — 문턱 밑의 기억은 결정 모델에 보내지 않는다
    assert seen == [["above one", "above two"]]


async def test_recall_for_task_refine_drops_before_the_budget():
    """예산이 한 항목뿐이다 — 필터가 예산 앞이면 뺀 자리에 다음 항목이 들어온다 (09 Rule 1)."""
    from aaestro.memory.entry import MemoryEntry
    from aaestro.memory.recall import ScoredEntry

    def tokens(hit: dict) -> int:
        entry = MemoryEntry.model_validate(hit["entry"])
        return ScoredEntry(entry=entry, score=hit["score"], space=hit["space"]).estimated_tokens()

    one = tokens(HITS[0])
    assert tokens(HITS[2]) == one
    assert "above two" not in await _recall(budget_tokens=one)  # 필터 없으면 첫 항목이 차지

    async def drop_first(hits):
        return [hit for hit in hits if hit.entry.content != "above one"]

    context = await _recall(budget_tokens=one, refine=drop_first)

    assert "above two" in context
    assert "above one" not in context


async def test_a_run_id_that_cannot_be_encoded_is_val_002_before_any_request():
    """짝 없는 surrogate 는 전송 전에 VAL_002 — 값 · 원인 체인 없이, 요청도 가지 않는다 (#1177)."""
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        access = HttpMemoryAccess(base_url="http://memory:8090", token="t", client=http)
        with pytest.raises(AaestroError) as exc_info:
            await access.search("q", run_id="\ud800")

    error = exc_info.value
    assert error.code == ErrorCode.VAL_002
    assert not error.retryable
    assert error.details == {"kind": "not_encodable", "field": memory_client.MEMORY_RUN_HEADER}
    assert error.__cause__ is None and error.__context__ is None
    assert sent == []


@pytest.mark.parametrize(
    "call",
    [
        lambda access: access.search("\ud800"),
        lambda access: access.search("q", spaces=["local::\ud800"]),
        lambda access: access.append("\ud800", kind="fact", content="c"),
        lambda access: access.read("\ud800"),
        lambda access: access.read("s", kinds=["\ud800"]),
        lambda access: access.latest("\ud800", "e"),
        lambda access: access.latest("s", "\ud800"),
    ],
    ids=["query", "spaces", "append-space", "read-space", "read-kinds", "latest-space", "entry-id"],
)
async def test_a_body_that_cannot_be_encoded_is_val_002_before_any_request(call):
    """본문의 짝 없는 surrogate 도 날 UnicodeEncodeError 가 아니라 전송 전 VAL_002 다 (#1328)."""
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        access = HttpMemoryAccess(base_url="http://memory:8090", token="t", client=http, agent="a")
        with pytest.raises(AaestroError) as exc_info:
            await call(access)

    error = exc_info.value
    assert error.code == ErrorCode.VAL_002
    assert error.agent == "a"
    assert not error.retryable
    assert error.details == {"kind": "not_encodable"}
    assert error.__cause__ is None and error.__context__ is None
    assert sent == []
