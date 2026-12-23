"""Held calls — the pending asks an enforcement point waits on (#1072).

보류는 승인 게이트와 같은 패턴이다: 결정은 조건부 갱신이라 하나만 이기고, 만료는 게으르게 매기며,
결말 (메트릭 · 감사 로그) 은 이긴 쪽만 한 번 남긴다. 시간은 주입한다 — 실제로 자지 않는다 (06).
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
import structlog.testing

from aaestro.access.model import (
    MAX_ASK_SUMMARY_CHARS,
    OPERATOR,
    SYSTEM_TIMEOUT,
    AskStatus,
    PendingAsk,
    ResourceKind,
)
from aaestro.access.registry import PENDING_POLL_S, AccessRegistry
from aaestro.access.store import InMemoryAccessStore, SqliteAccessStore
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.observability.metrics import Metrics
from tests.fixtures.access import access_workspace

TOOL = "mail/send"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def ask(pending_id: str = "p1", *, deadline: float = 2_000.0) -> PendingAsk:
    return PendingAsk(
        pending_id=pending_id,
        agent="worker",
        kind=ResourceKind.MCP_TOOL,
        target=TOOL,
        summary="send",
        claimed_run_id=None,
        created_at=1_000.0,
        deadline=deadline,
    )


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path: Path):
    if request.param == "memory":
        return InMemoryAccessStore()
    return SqliteAccessStore(path=tmp_path / "access.db")


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def registry(tmp_path: Path, clock: Clock) -> AccessRegistry:
    return AccessRegistry(
        store=InMemoryAccessStore(),
        catalog=Catalog.under(access_workspace(tmp_path)),
        clock=clock,
        metrics=Metrics(),
        ask_timeout_s=60.0,
    )


def outcomes(registry: AccessRegistry, outcome: str) -> float | None:
    assert registry.metrics is not None
    return registry.metrics.registry.get_sample_value(
        "aaestro_access_asks_total", {"resource": "mcp_tool", "outcome": outcome}
    )


# --- 저장소 --------------------------------------------------------------------


def test_only_the_first_decision_wins(store):
    store.put_pending(ask())

    won = store.decide_pending("p1", AskStatus.APPROVED, OPERATOR, "ok", 1_500.0)
    lost = store.decide_pending("p1", AskStatus.DENIED, OPERATOR, None, 1_501.0)

    assert won is not None and won.status is AskStatus.APPROVED and won.reason == "ok"
    assert lost is None
    assert store.pending("p1") == won


def test_a_decision_after_the_deadline_does_not_land(store):
    store.put_pending(ask(deadline=1_500.0))

    assert store.decide_pending("p1", AskStatus.APPROVED, OPERATOR, None, 1_500.0) is None
    assert store.pending("p1").status is AskStatus.PENDING


def test_expiry_returns_only_the_rows_it_changed(store):
    store.put_pending(ask("late", deadline=1_100.0))
    store.put_pending(ask("live", deadline=9_000.0))

    first = store.expire_pendings(1_200.0)
    again = store.expire_pendings(1_300.0)

    assert [(a.pending_id, a.status, a.decided_by) for a in first] == [
        ("late", AskStatus.EXPIRED, SYSTEM_TIMEOUT)
    ]
    assert again == []
    assert [a.pending_id for a in store.pendings(AskStatus.PENDING)] == ["live"]


def test_two_sqlite_stores_on_one_file_let_one_decision_win(tmp_path: Path):
    path = tmp_path / "access.db"
    one, other = SqliteAccessStore(path=path), SqliteAccessStore(path=path)
    one.put_pending(ask())

    won = one.decide_pending("p1", AskStatus.APPROVED, OPERATOR, None, 1_500.0)
    lost = other.decide_pending("p1", AskStatus.DENIED, OPERATOR, None, 1_500.0)

    assert won is not None
    assert lost is None
    assert other.pending("p1").status is AskStatus.APPROVED


# --- 레지스트리 ------------------------------------------------------------------


def test_a_held_call_gets_an_id_and_a_deadline_from_the_registry(registry, clock):
    held = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send", claimed_run_id="run-1")

    assert len(held.pending_id) == 32 and int(held.pending_id, 16) >= 0
    assert held.deadline == clock.now + 60.0
    assert held.claimed_run_id == "run-1"
    assert registry.pending(held.pending_id) == held


def test_only_askable_kinds_can_be_held(registry):
    with pytest.raises(AaestroError) as caught:
        registry.hold("worker", ResourceKind.MEMORY, "space", "x")

    assert caught.value.code == ErrorCode.VAL_002


def test_the_summary_is_masked_cut_and_never_logged(registry):
    secret = "token=s3cr3t-value-123"
    summary = f"{secret} {'x' * 5_000} \ud800"

    with structlog.testing.capture_logs() as logs:
        held = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, summary)
        registry.decide_pending(held.pending_id, approve=True, reason="ok")

    assert "s3cr3t-value-123" not in held.summary
    assert len(held.summary) <= MAX_ASK_SUMMARY_CHARS
    held.summary.encode()  # 짝 없는 surrogate 가 남으면 인코딩이 터진다
    assert "s3cr3t" not in repr(logs) and "xxxx" not in repr(logs)
    assert [e["event"] for e in logs] == ["access ask pending", "access ask decided"]


def test_a_decision_is_counted_and_logged_once(registry):
    held = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send")

    with structlog.testing.capture_logs() as logs:
        settled = registry.decide_pending(held.pending_id, approve=False)
        with pytest.raises(AaestroError) as caught:
            registry.decide_pending(held.pending_id, approve=True)

    assert settled.status is AskStatus.DENIED and settled.decided_by == OPERATOR
    assert caught.value.code == ErrorCode.ACC_004
    assert caught.value.category is ErrorCategory.FORBIDDEN and not caught.value.retryable
    assert outcomes(registry, "denied") == 1.0
    decided = [e for e in logs if e["event"] == "access ask decided"]
    assert decided == [
        {
            "event": "access ask decided",
            "log_level": "info",
            "agent": "worker",
            "resource": "mcp_tool",
            "target": TOOL,
            "pending_id": held.pending_id,
            "decided_by": OPERATOR,
            "outcome": "denied",
        }
    ]


def test_an_unknown_id_is_nf_001(registry):
    with pytest.raises(AaestroError) as caught:
        registry.decide_pending("nope", approve=True)

    assert caught.value.code == ErrorCode.NF_001


def test_past_its_deadline_a_call_stays_expired_and_counts_once(registry, clock):
    held = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send")
    clock.now = held.deadline

    with structlog.testing.capture_logs() as logs:
        listed = registry.pendings()
        registry.pendings()
        with pytest.raises(AaestroError) as caught:
            registry.decide_pending(held.pending_id, approve=True)

    assert listed == []  # 만료된 것은 목록에서 빠진다
    assert caught.value.code == ErrorCode.ACC_004
    assert registry.pending(held.pending_id).status is AskStatus.EXPIRED
    assert outcomes(registry, "expired") == 1.0
    assert outcomes(registry, "approved") is None
    assert [e["outcome"] for e in logs if e["event"] == "access ask decided"] == ["expired"]


async def test_the_wait_wakes_on_a_decision_in_the_same_process(registry):
    never = asyncio.Event()

    async def sleep(_s: float) -> None:
        await never.wait()  # 폴링으로는 깨지 않는다 — 이벤트만 깨운다

    registry.sleep = sleep
    held = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send")
    waiting = asyncio.create_task(registry.wait_pending(held.pending_id, 30.0))
    await asyncio.sleep(0)

    registry.decide_pending(held.pending_id, approve=True)

    answered = await asyncio.wait_for(waiting, timeout=5)
    assert answered.status is AskStatus.APPROVED


DECIDE_ELSEWHERE = """
import sys
from aaestro.access.model import OPERATOR, AskStatus
from aaestro.access.store import SqliteAccessStore

store = SqliteAccessStore(path=sys.argv[1])
assert store.decide_pending(sys.argv[2], AskStatus.APPROVED, OPERATOR, None, float(sys.argv[3]))
"""


async def test_the_wait_polls_a_decision_made_by_another_process(tmp_path, clock):
    catalog = Catalog.under(access_workspace(tmp_path))
    path = tmp_path / "access.db"
    waiter = AccessRegistry(store=SqliteAccessStore(path=path), catalog=catalog, clock=clock)
    held = waiter.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send")
    naps: list[float] = []

    async def sleep(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) == 1:
            # 실제 별도 프로세스가 같은 sqlite 파일에서 결정한다 — 이 프로세스의 이벤트는 모른다
            await asyncio.to_thread(
                subprocess.run,  # 고정 인자 · 테스트 인터프리터
                [
                    sys.executable,
                    "-c",
                    DECIDE_ELSEWHERE,
                    str(path),
                    held.pending_id,
                    str(clock.now),
                ],
                check=True,
                timeout=60,
            )
        clock.now += seconds

    waiter.sleep = sleep

    # 별도 프로세스 기동이 든다 — 부하 아래에서는 5초가 모자랐다
    answered = await asyncio.wait_for(waiter.wait_pending(held.pending_id, 30.0), timeout=90)

    assert answered.status is AskStatus.APPROVED
    assert naps == [PENDING_POLL_S]


async def test_the_wait_ends_at_the_deadline_with_expired(registry, clock):
    async def sleep(seconds: float) -> None:
        clock.now += seconds

    registry.sleep = sleep
    registry.ask_timeout_s = 5.0
    held = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send")

    answered = await asyncio.wait_for(registry.wait_pending(held.pending_id, 30.0), timeout=5)

    assert answered.status is AskStatus.EXPIRED and answered.decided_by == SYSTEM_TIMEOUT
    assert clock.now == held.deadline


async def test_the_wait_returns_still_pending_when_wait_s_runs_out(registry, clock):
    async def sleep(seconds: float) -> None:
        clock.now += seconds

    registry.sleep = sleep
    held = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send")

    answered = await asyncio.wait_for(registry.wait_pending(held.pending_id, 2.5), timeout=5)

    assert answered.status is AskStatus.PENDING
    assert clock.now == 1_002.5


async def test_a_wait_ending_on_the_deadline_returns_expired(registry):
    """만료 기준과 반환 판정이 다른 시각이면 마감에 깬 대기가 pending 을 돌려줬다 (qa 재현)."""
    registry.store.put_pending(
        PendingAsk(
            pending_id="p1",
            agent="worker",
            kind=ResourceKind.MCP_TOOL,
            target=TOOL,
            summary="send",
            claimed_run_id=None,
            created_at=1.0,
            deadline=1.5,
        )
    )
    ticks = iter([1.0, 1.4, 1.5])
    registry.clock = lambda: next(ticks, 1.5)

    async def sleep(_seconds: float) -> None:
        await asyncio.sleep(0)

    registry.sleep = sleep

    answered = await asyncio.wait_for(registry.wait_pending("p1", 0.5), timeout=5)

    assert answered.status is AskStatus.EXPIRED
    assert registry.store.pending("p1").status is AskStatus.EXPIRED
