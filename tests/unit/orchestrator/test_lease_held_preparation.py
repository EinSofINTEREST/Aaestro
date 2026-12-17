"""Preparation work stops at the next write once the run's lease is lost (#1065).

재개 준비 · fork 준비 (`RunSubmitter._lease_held`) 는 구동 (`leased`) 처럼 임대를 잃으면
준비 태스크를 취소한다 — 끝난 뒤에야 확인하면 fork 는 checkpoint 복사를 끝까지 하고, 막힌 읽기는
끝나지 않는다.
잃는 길은 셋이다: 갱신 거절 (남이 가져갔다) · 정지 시각 도달 · 예상 밖 갱신 예외 (#813).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator import run as run_module
from aaestro.orchestrator.run import DEFAULT_RUN_LEASE_S, RunLease, RunManager
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from aaestro.orchestrator.submit import ForkPoint, RunSubmitter
from tests.unit.orchestrator.test_run_lease import T0, Clock, never, owned, topology

ALIVE = T0 + DEFAULT_RUN_LEASE_S
SOURCE = "source-run"


class RenewExplodes(InMemoryRunStore):
    """갱신이 예상 밖 예외로 터진다 — 놓기는 조용히 지나간다 (정리 경로를 가리지 않게)."""

    def renew(self, run_id: str, owner: str, lease_until: float) -> bool:
        raise RuntimeError("store exploded")

    def release(self, run_id: str, owner: str, lease_until: float) -> None:
        return None


def _lost_store(how: str) -> tuple[InMemoryRunStore, float]:
    """``how`` 의 길로 임대를 잃을 저장소와, 준비가 넘겨받은 만료."""
    store: InMemoryRunStore = RenewExplodes() if how == "exception" else InMemoryRunStore()
    store.upsert(owned(owner="a", lease_until=ALIVE))
    if how == "refused":
        # upsert 는 소유자를 못 바꾼다 — 남이 가져간 기록으로 직접 바꾼다
        record = store.get("svc")
        store._records["svc"] = RunRecord(**{**record.__dict__, "owner": "b"})
    # 정지 시각: 넘겨받은 만료가 이미 지금 (시계 T0) 이다
    return store, T0 if how == "deadline" else ALIVE


class Recording(MemorySaver):
    """읽기는 몇 번 양보하거나 (``hang`` 이면 영원히) 기다리고, 쓰기를 센다."""

    def __init__(self, *, hang: bool = False) -> None:
        super().__init__()
        self.hang = hang
        self.writes = 0

    async def aget_tuple(self, config: Any) -> Any:
        if self.hang:
            await asyncio.Event().wait()
        for _ in range(3):
            await asyncio.sleep(0)  # 임대 갱신 태스크가 돌 틈 — 실제 저장소 왕복처럼
        return await super().aget_tuple(config)

    async def aput(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
        self.writes += 1
        return await super().aput(config, checkpoint, metadata, new_versions)


def _submitter(store: InMemoryRunStore, saver: MemorySaver) -> RunSubmitter:
    return RunSubmitter(
        runtime=None,  # type: ignore[arg-type] — 준비는 런타임을 부르지 않는다
        manager=RunManager(store=store, lease=RunLease(owner="a", clock=Clock(), sleep=never)),
        checkpointer=saver,
    )


async def _seeded(saver: Recording) -> str:
    """fork 할 원본 checkpoint 하나 — 쓰기 횟수는 0 에서 시작한다."""
    config = {"configurable": {"thread_id": SOURCE, "checkpoint_ns": ""}}
    stored = await saver.aput(config, empty_checkpoint(), {}, {})
    saver.writes = 0
    return str(stored["configurable"]["checkpoint_id"])


@pytest.mark.parametrize("how", ["refused", "deadline", "exception"])
async def test_prepare_fork_stops_before_copying_once_the_lease_is_lost(how):
    store, lease_until = _lost_store(how)
    saver = Recording()
    point = ForkPoint(thread=SOURCE, checkpoint=await _seeded(saver), iteration=None, patch={})

    with pytest.raises(AaestroError) as caught:
        await asyncio.wait_for(
            _submitter(store, saver).prepare_fork(
                topology(), point, run_id="svc", lease_until=lease_until
            ),
            5,
        )

    assert caught.value.code == ErrorCode.GRAPH_006
    assert caught.value.message == run_module.run_refused("svc", "x").message
    assert caught.value.details == {"run_id": "svc", "graph": topology().metadata.name}
    assert saver.writes == 0  # 복사 전에 멈췄다
    assert asyncio.current_task().cancelling() == 0  # 임대 취소가 호출자에게 남지 않는다


@pytest.mark.parametrize("how", ["refused", "deadline", "exception"])
async def test_resume_stops_a_stalled_read_once_the_lease_is_lost(how):
    store, lease_until = _lost_store(how)
    submitter = _submitter(store, Recording(hang=True))

    with pytest.raises(AaestroError) as caught:
        await asyncio.wait_for(submitter.resume(topology(), "svc", lease_until=lease_until), 5)

    assert caught.value.code == ErrorCode.GRAPH_006
    assert caught.value.details == {"run_id": "svc", "graph": topology().metadata.name}
    assert submitter.manager.runs == {}  # 구동을 띄우지 않았다
    assert asyncio.current_task().cancelling() == 0


async def test_prepare_fork_refuses_when_entered_with_a_pending_cancel_count():
    # 앞선 취소를 거두고도 uncancel 하지 않은 호출자 — 계수 1 로 들어온다
    task = asyncio.current_task()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.sleep(0)
    assert task.cancelling() == 1
    store, lease_until = _lost_store("refused")
    saver = Recording()
    point = ForkPoint(thread=SOURCE, checkpoint=await _seeded(saver), iteration=None, patch={})

    try:
        with pytest.raises(AaestroError) as caught:
            await _submitter(store, saver).prepare_fork(
                topology(), point, run_id="svc", lease_until=lease_until
            )
        assert caught.value.code == ErrorCode.GRAPH_006
        assert saver.writes == 0
        assert task.cancelling() == 1  # 진입 값으로 돌아왔다
    finally:
        while task.cancelling():
            task.uncancel()


async def test_lease_held_lets_an_outer_cancel_through():
    store = InMemoryRunStore()
    store.upsert(owned(owner="a", lease_until=ALIVE))
    submitter = _submitter(store, MemorySaver())
    handle = run_module.RunHandle(
        run_id="svc", graph="feed-monitor", mode=topology().mode, lease_until=ALIVE
    )
    entered = asyncio.Event()

    async def prepare() -> None:
        async with submitter._lease_held(handle):
            entered.set()
            await asyncio.Event().wait()

    preparing = asyncio.create_task(prepare())
    await asyncio.wait_for(entered.wait(), 5)
    preparing.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(preparing, 5)
    assert not handle.lease_lost
