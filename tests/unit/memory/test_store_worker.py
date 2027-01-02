"""The Memory Service runs store, index and queue work on one worker thread (#1039 · #1032).

저장소 · 색인 · 색인 큐를 만지는 호출은 전용 단일 스레드에서 돈다 — 이벤트 루프는 기다리기만 한다.
그래서 저장소나 drain 이 막혀 있어도 ``/v1/health`` 가 답하고, drain 도중의 append 가 큐 교체에
덮이지 않는다. 막기 · 풀기는 ``threading.Event`` 로 한다 (실제 sleep 없음).
"""

from __future__ import annotations

import asyncio
import gc
import threading

import httpx
import pytest

from aaestro.memory import __main__ as entry
from aaestro.memory.bootstrap import MemoryDeployment
from aaestro.memory.client import HttpMemoryAccess
from aaestro.memory.embedding import HashEmbedder
from aaestro.memory.http import TokenRegistry, create_app, on_worker, store_worker
from aaestro.memory.index import IndexRegistry
from aaestro.memory.recall import Recall
from aaestro.memory.service import MemoryService, build_token
from aaestro.memory.store import SqliteMemoryStore
from aaestro.modules.memoryset import MemoryKind

BASE_URL = "http://memory.test"
ADMIN = "operator-secret-for-tests"  # noqa: S105 — 테스트 대역 값
WAIT_S = 5.0
"""막힌 쪽이 풀리기를 기다리는 상한 — 배선이 빠져 교착하면 테스트가 끝나게 하는 안전판이다."""


class Gate:
    """한 번만 막는 관문 — 무장하면 다음 호출이 ``entered`` 를 켜고 ``release`` 를 기다린다."""

    def __init__(self) -> None:
        self.armed = False
        self.entered = threading.Event()
        self.release = threading.Event()

    def pass_through(self) -> None:
        if not self.armed:
            return
        self.armed = False
        self.entered.set()
        self.release.wait(WAIT_S)

    async def wait_entered(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, WAIT_S), "blocked call never started"


class BlockingStore(SqliteMemoryStore):
    """append · space_of 가 관문을 지나는 실제 SQLite 저장소."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = Gate()
        self.threads: set[str] = set()

    def append(self, entry):  # type: ignore[no-untyped-def]
        self.threads.add(threading.current_thread().name)
        self.gate.pass_through()
        return super().append(entry)

    def space_of(self, entry_id):  # type: ignore[no-untyped-def]
        self.gate.pass_through()
        return super().space_of(entry_id)


class BlockingEmbedder(HashEmbedder):
    """drain 이 항목을 색인하는 도중 (큐를 떠낸 뒤) 에 막는 임베더."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = Gate()

    def embed(self, texts):  # type: ignore[no-untyped-def]
        self.gate.pass_through()
        return super().embed(texts)


def _app(store: SqliteMemoryStore, indexer: IndexRegistry, **worker):  # type: ignore[no-untyped-def]
    """worker 를 넘기지 않으면 앱이 자기 worker 를 만든다 — 실제 조립과 같다."""
    tokens = TokenRegistry()
    token = build_token(agent="researcher", group=None, local=[("longterm", "researcher")])
    app = create_app(
        MemoryService(store=store),
        Recall(indexes=indexer.indexes, store=store),
        tokens,
        indexer=indexer,
        admin_token=ADMIN,
        **worker,
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    access = HttpMemoryAccess(base_url=BASE_URL, token=tokens.issue(token), client=client)
    return app, access, token.resolve("local::longterm").space_id  # type: ignore[union-attr]


def _stack(store: SqliteMemoryStore, indexer: IndexRegistry):
    worker = store_worker()
    _app_, access, space_id = _app(store, indexer, worker=worker)
    return access, worker, space_id


@pytest.fixture
def stack():
    store = BlockingStore()
    indexer = IndexRegistry(embedder=BlockingEmbedder())
    access, worker, space_id = _stack(store, indexer)
    try:
        yield access, worker, store, indexer, space_id
    finally:
        store.gate.release.set()
        indexer.embedder.gate.release.set()  # type: ignore[attr-defined]
        worker.shutdown(wait=True)
        store.close()


async def _until_queued_or_done(worker, task: asyncio.Task[object]) -> None:
    """핸들러를 돌려 worker 에 줄을 세운다 — worker 를 거치지 않는 배선이면 그 자리에서 끝난다."""
    for _ in range(200):
        if worker._work_queue.qsize() or task.done():  # noqa: SLF001 — 줄을 섰는지만 본다
            return
        await asyncio.sleep(0)
    raise AssertionError("the request neither queued on the worker nor finished")


async def _health_while(blocked: asyncio.Task[object], access: HttpMemoryAccess) -> None:
    """막힌 호출이 끝나기 **전에** health 가 답한다 — 루프가 저장소를 기다리며 서 있지 않다."""
    response = await access.client.get("/v1/health")
    assert response.status_code == 200
    assert not blocked.done(), "health answered only after the blocked call finished"


async def test_health_answers_while_an_agent_route_is_blocked_in_the_store(stack):
    access, _worker, store, _indexer, _space_id = stack
    store.gate.armed = True
    appending = asyncio.create_task(
        access.append("local::longterm", kind=MemoryKind.FACT, content="waits in the store")
    )
    await store.gate.wait_entered()

    await _health_while(appending, access)

    store.gate.release.set()
    stored = await appending
    assert stored.content == "waits in the store"


async def test_health_answers_while_an_operator_route_is_blocked_in_the_store(stack):
    access, _worker, store, _indexer, _space_id = stack
    stored = await access.append("local::longterm", kind=MemoryKind.FACT, content="to deactivate")
    store.gate.armed = True
    operating = asyncio.create_task(
        access.client.post(
            f"/v1/admin/entries/{stored.entry_id}/deactivate",
            json={"reason": "cleanup"},
            headers={"authorization": f"Bearer {ADMIN}"},
        )
    )
    await store.gate.wait_entered()

    await _health_while(operating, access)

    store.gate.release.set()
    assert (await operating).status_code == 200


async def test_health_answers_while_the_index_loop_drains():
    """색인 루프의 drain 이 worker 에서 돈다 (#1032) — 임베딩 동안 루프가 서지 않는다."""
    store = BlockingStore()
    embedder = BlockingEmbedder()
    indexer = IndexRegistry(embedder=embedder)
    access, worker, _space_id = _stack(store, indexer)
    await access.append("local::longterm", kind=MemoryKind.FACT, content="slow to embed")
    embedder.gate.armed = True
    indexing = asyncio.create_task(entry._index_loop(indexer, 0, worker))  # noqa: SLF001
    try:
        await embedder.gate.wait_entered()

        response = await access.client.get("/v1/health")

        assert response.status_code == 200
        # drain 은 끝에서야 큐를 갈아 끼운다 — 아직 1 이면 health 가 drain 도중에 답한 것이다
        assert indexer.queue.lag == 1, "health answered only after the drain finished"
    finally:
        embedder.gate.release.set()
        indexing.cancel()
        await asyncio.gather(indexing, return_exceptions=True)
        worker.shutdown(wait=True)
        store.close()


async def test_an_append_during_a_drain_is_indexed_by_the_next_drain(stack):
    """drain 은 큐를 떠낸 뒤 끝에서 남은 것으로 갈아 끼운다.

    그 사이 넣은 항목이 덮이면 영원히 검색되지 않는다.
    """
    access, worker, _store, indexer, space_id = stack
    await access.append("local::longterm", kind=MemoryKind.FACT, content="first, being indexed")
    indexer.embedder.gate.armed = True  # type: ignore[attr-defined]
    draining = asyncio.create_task(on_worker(worker, indexer.drain))
    await indexer.embedder.gate.wait_entered()  # type: ignore[attr-defined]

    appending = asyncio.create_task(
        access.append("local::longterm", kind=MemoryKind.FACT, content="second, sent mid drain")
    )
    await _until_queued_or_done(worker, appending)
    indexer.embedder.gate.release.set()  # type: ignore[attr-defined]
    assert await draining == 1
    second = await appending

    assert await on_worker(worker, indexer.drain) == 1
    assert second.entry_id in indexer.indexes[space_id].entry_ids


async def test_shutdown_waits_for_the_running_drain_then_drains_once_more(monkeypatch):
    calls: list[str] = []
    started, release = threading.Event(), threading.Event()

    class Indexer:
        def drain(self) -> int:
            if not calls:
                started.set()
                release.wait(WAIT_S)
                calls.append("running drain finished")
            else:
                calls.append("final drain")
            return 0

    async def serve(self) -> None:
        assert await asyncio.to_thread(started.wait, WAIT_S)
        release.set()

    monkeypatch.setattr(entry.uvicorn.Server, "serve", serve)
    store = SqliteMemoryStore()
    app, _access, _space_id = _app(store, IndexRegistry(embedder=HashEmbedder()))
    deployment = MemoryDeployment(app=app, indexer=Indexer())  # type: ignore[arg-type]

    await entry._run(deployment, 0, interval_s=0)  # noqa: SLF001

    assert calls[0] == "running drain finished" and calls[-1] == "final drain"
    with pytest.raises(RuntimeError):
        deployment.worker.submit(print)  # 종료가 worker 를 닫았다
    store.close()


async def test_routes_and_the_index_loop_share_the_app_worker_however_assembled(monkeypatch):
    """worker 를 넘기지 않은 앱도 색인 루프와 같은 스레드를 쓴다 — 갈리면 drain 과 쓰기가 겹친다."""
    drained_on: list[threading.Thread] = []

    class Indexer(IndexRegistry):
        def drain(self) -> int:
            drained_on.append(threading.current_thread())
            return super().drain()

    store = BlockingStore()
    indexer = Indexer(embedder=HashEmbedder())
    app, access, _space_id = _app(store, indexer)
    appended_on: list[threading.Thread] = []
    original = store.append

    def append(entry):  # type: ignore[no-untyped-def]
        appended_on.append(threading.current_thread())
        return original(entry)

    store.append = append  # type: ignore[method-assign]

    async def serve(self) -> None:
        await access.append("local::longterm", kind=MemoryKind.FACT, content="written during serve")

    monkeypatch.setattr(entry.uvicorn.Server, "serve", serve)
    deployment = MemoryDeployment(app=app, indexer=indexer)

    assert deployment.worker is app.state.memory_worker
    await entry._run(deployment, 0, interval_s=60)  # noqa: SLF001

    assert appended_on and drained_on  # 종료의 마지막 drain 이 늘 하나 있다
    assert set(drained_on) == set(appended_on)
    store.close()


async def test_a_cancelled_handler_still_finishes_its_store_write(stack):
    """호출자가 끊겨 핸들러가 취소돼도, worker 에 줄을 선 쓰기는 버려지지 않는다."""
    access, worker, store, _indexer, space_id = stack
    busy, free = threading.Event(), threading.Event()
    occupying = asyncio.create_task(on_worker(worker, lambda: (busy.set(), free.wait(WAIT_S))))
    assert await asyncio.to_thread(busy.wait, WAIT_S)

    request = asyncio.create_task(
        access.append(
            "local::longterm", kind=MemoryKind.FACT, content="written after the caller left"
        )
    )
    await _until_queued_or_done(worker, request)
    request.cancel()
    await asyncio.gather(request, return_exceptions=True)
    free.set()
    await occupying

    await on_worker(worker, lambda: None)  # worker 는 직렬이다 — 앞선 쓰기가 끝났다
    stored = store.list_space(space_id, limit=None)
    assert [item.content for item in stored] == ["written after the caller left"]


async def test_a_failing_job_whose_caller_was_cancelled_leaves_no_unretrieved_error():
    """호출자가 떠난 뒤 실패한 worker 작업의 예외는 거둬진다 — 루프에 경고가 남지 않는다."""
    loop = asyncio.get_running_loop()
    reported: list[dict[str, object]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reported.append(context))
    worker = store_worker()
    busy, free = threading.Event(), threading.Event()

    def fail() -> None:
        raise RuntimeError("store failed after the caller left")

    try:
        occupying = asyncio.create_task(on_worker(worker, lambda: (busy.set(), free.wait(WAIT_S))))
        assert await asyncio.to_thread(busy.wait, WAIT_S)
        failing = asyncio.create_task(on_worker(worker, fail))
        await _until_queued_or_done(worker, failing)
        failing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await failing
        free.set()
        await occupying
        await on_worker(worker, lambda: None)  # 실패한 작업까지 끝났다
        del failing
        gc.collect()
        for _ in range(3):
            await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
        free.set()
        worker.shutdown(wait=True)

    assert reported == []


async def test_a_real_sqlite_store_is_used_from_the_worker_thread(stack):
    """기동 스레드에서 연 SQLite 연결을 worker 스레드가 쓴다 — ``check_same_thread`` 면 실패한다."""
    access, _worker, store, _indexer, _space_id = stack
    stored = await access.append("local::longterm", kind=MemoryKind.FACT, content="crosses threads")
    read = await access.read("local::longterm")

    assert [item.entry_id for item in read] == [stored.entry_id]
    assert store.threads and threading.current_thread().name not in store.threads
