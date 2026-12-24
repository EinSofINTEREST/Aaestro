"""Held calls — the pending asks an enforcement point waits on (#1072).

보류는 승인 게이트와 같은 패턴이다: 결정은 조건부 갱신이라 하나만 이기고, 만료는 게으르게 매기며,
결말 (메트릭 · 감사 로그) 은 이긴 쪽만 한 번 남긴다. 시간은 주입한다 — 실제로 자지 않는다 (06).
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from dataclasses import replace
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
from tests.fixtures.access import WORKER, access_workspace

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

    won = store.decide_pending("p1", AskStatus.APPROVED, OPERATOR, "ok", lambda: 1_500.0)
    lost = store.decide_pending("p1", AskStatus.DENIED, OPERATOR, None, lambda: 1_501.0)

    assert won is not None and won.status is AskStatus.APPROVED and won.reason == "ok"
    assert lost is None
    assert store.pending("p1") == won


def test_a_decision_after_the_deadline_does_not_land(store):
    store.put_pending(ask(deadline=1_500.0))

    assert store.decide_pending("p1", AskStatus.APPROVED, OPERATOR, None, lambda: 1_500.0) is None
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

    won = one.decide_pending("p1", AskStatus.APPROVED, OPERATOR, None, lambda: 1_500.0)
    lost = other.decide_pending("p1", AskStatus.DENIED, OPERATOR, None, lambda: 1_500.0)

    assert won is not None
    assert lost is None
    assert other.pending("p1").status is AskStatus.APPROVED


# --- 레지스트리 ------------------------------------------------------------------


def test_a_held_call_gets_an_id_and_a_deadline_from_the_registry(registry, clock):
    held = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send")

    assert len(held.pending_id) == 32 and int(held.pending_id, 16) >= 0
    assert held.deadline == clock.now + 60.0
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
at = float(sys.argv[3])
assert store.decide_pending(sys.argv[2], AskStatus.APPROVED, OPERATOR, None, lambda: at)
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


# --- 승인 기억 (#1074) -----------------------------------------------------------


def remembered_task(
    registry: AccessRegistry, *, remember: str | None = "task", caller: str | None = None
) -> PendingAsk:
    first = registry.hold(
        "worker", ResourceKind.MCP_TOOL, TOOL, "send", claimed_task_id="t1", claimed_caller=caller
    )
    registry.decide_pending(first.pending_id, approve=True, remember=remember)
    return first


def test_store_remembers_only_approved_task_scoped_rows_after_since(store):
    store.put_pending(replace(ask("p1"), claimed_task_id="t1"))
    store.put_pending(replace(ask("p2"), claimed_task_id="t1"))
    store.put_pending(replace(ask("p3"), claimed_task_id="t1"))
    store.decide_pending("p1", AskStatus.APPROVED, OPERATOR, None, lambda: 1_100.0, "task")
    store.decide_pending("p2", AskStatus.APPROVED, OPERATOR, None, lambda: 1_200.0, None)
    store.decide_pending("p3", AskStatus.DENIED, OPERATOR, None, lambda: 1_300.0, "task")

    found = store.remembered("worker", ResourceKind.MCP_TOOL, TOOL, None, "t1", 1_000.0)

    assert found is not None and found.pending_id == "p1" and found.remember == "task"
    assert store.remembered("worker", ResourceKind.MCP_TOOL, TOOL, None, "t1", 1_100.0) is None
    assert store.remembered("worker", ResourceKind.MCP_TOOL, TOOL, None, "t2", 0.0) is None
    assert store.remembered("other", ResourceKind.MCP_TOOL, TOOL, None, "t1", 0.0) is None
    assert store.remembered("worker", ResourceKind.EGRESS, TOOL, None, "t1", 0.0) is None
    assert store.remembered("worker", ResourceKind.MCP_TOOL, "mail/read", None, "t1", 0.0) is None


def test_store_remembers_a_task_by_its_caller_too(store):
    """태스크는 (호출자, 태스크 id) 다 — 같은 id 의 다른 호출자 · Control 공간은 다른 태스크다."""
    store.put_pending(replace(ask("peer"), claimed_task_id="t1", claimed_caller="planner"))
    store.put_pending(replace(ask("control"), claimed_task_id="t2"))
    store.decide_pending("peer", AskStatus.APPROVED, OPERATOR, None, lambda: 1_100.0, "task")
    store.decide_pending("control", AskStatus.APPROVED, OPERATOR, None, lambda: 1_100.0, "task")

    def found(caller: str | None, task_id: str) -> str | None:
        hit = store.remembered("worker", ResourceKind.MCP_TOOL, TOOL, caller, task_id, 0.0)
        return None if hit is None else hit.pending_id

    assert found("planner", "t1") == "peer"
    assert found(None, "t2") == "control", "Control 공간 (호출자 None) 끼리 맞지 않았다"
    assert found("writer", "t1") is None, "다른 호출자의 같은 태스크 id 가 기억에 맞았다"
    assert found(None, "t1") is None, "Control 공간이 peer 태스크의 기억에 맞았다"
    assert found("planner", "t2") is None, "peer 가 Control 태스크의 기억에 맞았다"


def test_an_old_sqlite_file_gains_the_remember_columns(tmp_path: Path):
    """#1072 에 만든 파일에는 열이 없다 — 열 때 더하고 옛 행은 그대로 읽힌다."""
    import sqlite3

    path = tmp_path / "access.db"
    with sqlite3.connect(path) as conn:
        # 옛 파일에는 #1173 에서 지운 claimed_run_id 열이 남는다
        conn.execute(
            "CREATE TABLE pending_asks (pending_id TEXT PRIMARY KEY, agent TEXT NOT NULL, "
            "kind TEXT NOT NULL, target TEXT NOT NULL, summary TEXT NOT NULL, "
            "claimed_run_id TEXT, created_at REAL NOT NULL, deadline REAL NOT NULL, "
            "status TEXT NOT NULL, decided_by TEXT, decided_at REAL, reason TEXT)"
        )
        conn.execute(
            "INSERT INTO pending_asks VALUES "
            "('old','worker','mcp_tool','mail/send','s',NULL,1,2,'pending',NULL,NULL,NULL)"
        )
    store = SqliteAccessStore(path=path)

    store.put_pending(replace(ask("new"), claimed_task_id="t1"))

    assert store.pending("old") is not None and store.pending("old").claimed_task_id is None
    assert store.pending("new").claimed_task_id == "t1"
    assert "pending_asks_remembered" in indexes(path), "이전한 파일에 기억 조회 인덱스가 없다"


def test_a_sqlite_file_without_the_caller_column_gains_it_and_a_new_index(tmp_path: Path):
    """#1074 초판의 파일 — ``claimed_caller`` 열이 없고 인덱스도 그 열 없이 만들어졌다."""
    import sqlite3

    path = tmp_path / "access.db"
    with sqlite3.connect(path) as conn:
        # 옛 파일에는 #1173 에서 지운 claimed_run_id 열이 남는다
        conn.execute(
            "CREATE TABLE pending_asks (pending_id TEXT PRIMARY KEY, agent TEXT NOT NULL, "
            "kind TEXT NOT NULL, target TEXT NOT NULL, summary TEXT NOT NULL, "
            "claimed_run_id TEXT, created_at REAL NOT NULL, deadline REAL NOT NULL, "
            "status TEXT NOT NULL, decided_by TEXT, decided_at REAL, reason TEXT, "
            "claimed_task_id TEXT, remember TEXT)"
        )
        conn.execute(
            "CREATE INDEX pending_asks_remembered ON pending_asks "
            "(claimed_task_id, agent, kind, target, status, remember, decided_at)"
        )
        conn.execute(
            "INSERT INTO pending_asks VALUES ('old','worker','mcp_tool','mail/send','s',NULL,"
            "1,2,'approved','operator',1.5,NULL,'t1','task')"
        )
    store = SqliteAccessStore(path=path)

    store.put_pending(replace(ask("new"), claimed_task_id="t1", claimed_caller="planner"))

    assert store.pending("old").claimed_caller is None
    assert store.pending("new").claimed_caller == "planner"
    assert "claimed_caller" in index_columns(path, "pending_asks_remembered"), (
        "옛 인덱스가 호출자 열 없이 남았다"
    )
    assert store.remembered("worker", ResourceKind.MCP_TOOL, TOOL, None, "t1", 0.0) is not None


def test_a_sqlite_file_keeping_the_dropped_run_column_still_holds_lists_and_decides(tmp_path: Path):
    """#1173 — 옛 파일에는 지운 ``claimed_run_id`` 열이 남는다. 열 이름을 적은 INSERT 와 모르는 열을
    버리는 읽기가 그 파일에서도 보류 · 결정 · 옛 행 읽기를 지킨다."""
    import sqlite3

    path = tmp_path / "access.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE pending_asks (pending_id TEXT PRIMARY KEY, agent TEXT NOT NULL, "
            "kind TEXT NOT NULL, target TEXT NOT NULL, summary TEXT NOT NULL, "
            "claimed_run_id TEXT, created_at REAL NOT NULL, deadline REAL NOT NULL, "
            "status TEXT NOT NULL, decided_by TEXT, decided_at REAL, reason TEXT, "
            "claimed_task_id TEXT, remember TEXT, claimed_caller TEXT)"
        )
        conn.execute(
            "INSERT INTO pending_asks VALUES ('old','worker','mcp_tool','mail/send','s','run-9',"
            "1,2,'pending',NULL,NULL,NULL,'t1',NULL,NULL)"
        )
    store = SqliteAccessStore(path=path)

    store.put_pending(ask("new"))
    decided = store.decide_pending("new", AskStatus.APPROVED, "operator", None, lambda: 1_500.0)

    assert decided is not None and decided.status is AskStatus.APPROVED
    assert store.pending("old").claimed_task_id == "t1"
    assert [a.pending_id for a in store.pendings()] == ["old", "new"]
    expired = store.expire_pendings(3.0)
    assert [(a.pending_id, a.status) for a in expired] == [("old", AskStatus.EXPIRED)]


def index_columns(path: Path, index: str) -> list[str]:
    import sqlite3

    with sqlite3.connect(path) as conn:
        return [row[2] for row in conn.execute(f"PRAGMA index_info({index})")]


def indexes(path: Path) -> set[str]:
    import sqlite3

    with sqlite3.connect(path) as conn:
        return {row[1] for row in conn.execute("PRAGMA index_list(pending_asks)")}


def test_a_new_sqlite_file_has_the_remembered_lookup_index(tmp_path: Path):
    path = tmp_path / "access.db"
    SqliteAccessStore(path=path).put_pending(ask())

    assert "pending_asks_remembered" in indexes(path)
    assert index_columns(path, "pending_asks_remembered")[:2] == [
        "claimed_task_id",
        "claimed_caller",
    ]


def test_a_remembered_approval_settles_the_next_hold_of_the_same_task(registry, clock):
    first = remembered_task(registry)
    clock.now += 30
    with structlog.testing.capture_logs() as logs:
        again = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send", claimed_task_id="t1")

    assert again.status is AskStatus.APPROVED and again.decided_by == "system:remembered"
    assert again.pending_id != first.pending_id and again.remember is None
    assert registry.store.pending(again.pending_id) == again, "감사 기록이 남지 않았다"
    [line] = [entry for entry in logs if entry["event"] == "access ask remembered"]
    assert line["remembered_pending_id"] == first.pending_id
    assert outcomes(registry, "approved") == 2
    assert registry.pendings() == []


def test_a_remembered_approval_of_a_peer_task_settles_the_same_callers_next_hold(registry):
    remembered_task(registry, caller="planner")

    again = registry.hold(
        "worker",
        ResourceKind.MCP_TOOL,
        TOOL,
        "send",
        claimed_task_id="t1",
        claimed_caller="planner",
    )

    assert again.status is AskStatus.APPROVED and again.claimed_caller == "planner"


@pytest.mark.parametrize(
    ("change", "task", "caller"),
    [
        pytest.param({"remember": None}, "t1", None, id="approved-without-remember"),
        pytest.param({}, "t2", None, id="other-task"),
        pytest.param({}, None, None, id="no-task"),
        pytest.param({}, "t1", "planner", id="control-task-then-peer"),
        pytest.param({"caller": "planner"}, "t1", None, id="peer-task-then-control"),
        pytest.param({"caller": "planner"}, "t1", "writer", id="other-caller"),
    ],
)
def test_without_a_matching_remembered_approval_the_hold_waits(registry, change, task, caller):
    remembered_task(registry, **change)

    again = registry.hold(
        "worker", ResourceKind.MCP_TOOL, TOOL, "send", claimed_task_id=task, claimed_caller=caller
    )

    assert again.status is AskStatus.PENDING


def test_a_remembered_approval_lapses_after_ask_remember_s(registry, clock):
    registry.ask_remember_s = 600.0
    remembered_task(registry)
    clock.now += 600.0

    again = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send", claimed_task_id="t1")

    assert again.status is AskStatus.PENDING


def test_a_remembered_hold_does_not_extend_the_memory(registry, clock):
    """곧바로 승인한 기록은 기억이 아니다 — 유효 시간은 운영자의 승인에서 잰다."""
    registry.ask_remember_s = 600.0
    remembered_task(registry)
    clock.now += 500.0
    registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send", claimed_task_id="t1")
    clock.now += 100.0

    again = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send", claimed_task_id="t1")

    assert again.status is AskStatus.PENDING


def test_remember_is_dropped_from_a_denial(registry):
    first = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send", claimed_task_id="t1")

    settled = registry.decide_pending(first.pending_id, approve=False, remember="task")

    assert settled.remember is None


# --- 영구 승인 (#1075) -----------------------------------------------------------


class Allowing:
    """선언 기본 권한 대역 — 에이전트 · 대상 쌍만 허용."""

    def __init__(self, *pairs: tuple[str, str]) -> None:
        self.pairs = set(pairs)

    def allows(self, agent: str, target: str, mode, identity=None) -> bool:
        return (agent, target) in self.pairs


def allow(registry: AccessRegistry, *targets: str, agent: str = WORKER) -> None:
    registry.baselines = {
        ResourceKind.MCP_TOOL: Allowing(*((agent, t) for t in targets)),
    }


def test_an_always_approval_lifts_the_ask_and_logs_who_decided(registry):
    allow(registry, TOOL)
    rule = registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="review")
    held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "send")

    with structlog.testing.capture_logs() as logs:
        registry.decide_pending(held.pending_id, approve=True, remember="always")

    assert registry.decide(WORKER, ResourceKind.MCP_TOOL, TOOL).allowed
    assert registry.store.rule(rule.rule_id).lifted_at is not None
    lifted = [e for e in logs if e["event"] == "access ask lifted by approval"]
    assert len(lifted) == 1
    assert lifted[0]["decided_by"] == OPERATOR and lifted[0]["pending_id"] == held.pending_id
    assert lifted[0]["grant_id"] == rule.rule_id


def test_a_denial_or_a_plain_approval_keeps_the_ask(registry):
    allow(registry, TOOL)
    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="review")
    for approve, remember in ((True, None), (True, "task"), (False, None)):
        held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "send")
        registry.decide_pending(held.pending_id, approve=approve, remember=remember)
    assert registry.decide(WORKER, ResourceKind.MCP_TOOL, TOOL).outcome.value == "ask"


def test_an_always_approval_lifts_only_its_own_agent_and_target(registry):
    allow(registry, TOOL, "mail/read")
    registry.baselines[ResourceKind.EGRESS] = Allowing((WORKER, "a.example.com"))
    registry.ask(WORKER, ResourceKind.MCP_TOOL, "mail/read", reason="r")
    registry.ask(WORKER, ResourceKind.EGRESS, "a.example.com", reason="r")
    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="r")
    held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "send")

    registry.decide_pending(held.pending_id, approve=True, remember="always")

    assert registry.decide(WORKER, ResourceKind.MCP_TOOL, TOOL).allowed
    assert registry.decide(WORKER, ResourceKind.MCP_TOOL, "mail/read").outcome.value == "ask"
    assert registry.decide(WORKER, ResourceKind.EGRESS, "a.example.com").outcome.value == "ask"


def test_asking_again_after_an_always_approval_asks_again(registry):
    allow(registry, TOOL)
    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="r")
    held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "send")
    registry.decide_pending(held.pending_id, approve=True, remember="always")

    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="again")

    assert registry.decide(WORKER, ResourceKind.MCP_TOOL, TOOL).outcome.value == "ask"


def test_the_loser_of_a_concurrent_decision_lifts_nothing(registry):
    allow(registry, TOOL)
    rule = registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="r")
    held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "send")
    registry.decide_pending(held.pending_id, approve=False)

    with pytest.raises(AaestroError):
        registry.decide_pending(held.pending_id, approve=True, remember="always")

    assert registry.store.rule(rule.rule_id).lifted_at is None


def test_an_always_approval_does_not_lift_an_ask_set_after_the_hold(registry, clock):
    allow(registry, TOOL)
    old = registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="r")
    held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "send")
    clock.now += 10
    registry.lift(old.rule_id)
    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="again")
    clock.now += 10

    registry.decide_pending(held.pending_id, approve=True, remember="always")

    assert registry.decide(WORKER, ResourceKind.MCP_TOOL, TOOL).outcome.value == "ask"


def test_a_task_memory_from_before_a_new_ask_is_not_used(registry, clock):
    allow(registry, TOOL, "mail/read")
    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="r")
    clock.now += 1
    held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "s", claimed_task_id="T")
    registry.decide_pending(held.pending_id, approve=True, remember="task")
    clock.now += 1
    other = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "s", claimed_task_id="U")
    registry.decide_pending(other.pending_id, approve=True, remember="always")
    clock.now += 1
    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="again")
    clock.now += 1

    again = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "s", claimed_task_id="T")

    assert again.status is AskStatus.PENDING, "재지정 전의 승인 기억이 쓰였다"


def test_a_task_memory_decided_after_a_new_ask_but_held_before_it_is_not_used(registry, clock):
    allow(registry, TOOL)
    old = registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="r")
    clock.now += 1
    held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "s", claimed_task_id="T")
    clock.now += 1
    registry.lift(old.rule_id)
    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="again")
    clock.now += 1
    registry.decide_pending(held.pending_id, approve=True, remember="task")
    clock.now += 1

    again = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "s", claimed_task_id="T")

    assert again.status is AskStatus.PENDING, "재지정 전에 붙잡힌 호출의 기억이 쓰였다"


def _hold_with_task_memory_then_newer_ask(registry, clock):
    allow(registry, TOOL)
    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="A")
    clock.now += 1
    held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "s", claimed_task_id="T")
    registry.decide_pending(held.pending_id, approve=True, remember="task")
    clock.now += 1
    newer = registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="B")
    clock.now += 1
    return newer


def test_a_task_memory_stays_dropped_after_the_newer_ask_is_lifted(registry, clock):
    newer = _hold_with_task_memory_then_newer_ask(registry, clock)
    registry.lift(newer.rule_id)
    clock.now += 1

    again = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "s", claimed_task_id="T")

    assert again.status is AskStatus.PENDING


def test_a_task_memory_stays_dropped_after_the_newer_ask_expires(registry, clock):
    allow(registry, TOOL)
    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="A")
    clock.now += 1
    held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "s", claimed_task_id="T")
    registry.decide_pending(held.pending_id, approve=True, remember="task")
    clock.now += 1
    registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="B", expires_in_s=5)
    clock.now += 10

    again = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "s", claimed_task_id="T")

    assert again.status is AskStatus.PENDING


def test_an_always_approval_does_not_log_a_lift_another_side_already_made(
    registry, clock, monkeypatch
):
    allow(registry, TOOL)
    rule = registry.ask(WORKER, ResourceKind.MCP_TOOL, TOOL, reason="r")
    held = registry.hold(WORKER, ResourceKind.MCP_TOOL, TOOL, "send")
    stale = registry.store.rules(WORKER)
    clock.now += 5
    registry.lift(rule.rule_id)
    lifted_at = registry.store.rule(rule.rule_id).lifted_at
    clock.now += 5
    monkeypatch.setattr(registry.store, "rules", lambda agent: stale)

    with structlog.testing.capture_logs() as logs:
        registry.decide_pending(held.pending_id, approve=True, remember="always")

    assert not [e for e in logs if e["event"] == "access ask lifted by approval"]
    assert registry.store.rule(rule.rule_id).lifted_at == lifted_at


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_a_decision_whose_write_lands_after_the_deadline_is_refused(
    tmp_path: Path, clock: Clock, backend
):
    """#1209 — 결정의 마감은 쓰기 잠금 뒤에 읽은 시각으로 본다."""
    store = InMemoryAccessStore() if backend == "memory" else SqliteAccessStore(tmp_path / "a.db")
    registry = AccessRegistry(
        store=store,
        catalog=Catalog.under(access_workspace(tmp_path)),
        clock=clock,
        metrics=Metrics(),
        ask_timeout_s=60.0,
    )
    held = registry.hold("worker", ResourceKind.MCP_TOOL, TOOL, "send")
    clock.now = held.deadline - 1  # 마감 1초 전에 결정한다
    real = store.decide_pending

    def after_a_lock_wait(*args, **kwargs):
        clock.now += 10  # 잠금을 기다리는 사이 마감이 지났다
        return real(*args, **kwargs)

    store.decide_pending = after_a_lock_wait

    with pytest.raises(AaestroError) as caught:
        registry.decide_pending(held.pending_id, approve=True)

    assert caught.value.code == ErrorCode.ACC_004
    assert outcomes(registry, "approved") is None


def test_sqlite_decide_pending_reads_the_clock_while_holding_the_write_lock(tmp_path: Path):
    import sqlite3

    path = tmp_path / "access.db"
    store = SqliteAccessStore(path=path)
    store.put_pending(ask())
    locked: list[bool] = []

    def clock() -> float:
        other = sqlite3.connect(path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
            locked.append(False)
        except sqlite3.OperationalError:
            locked.append(True)
        finally:
            other.close()
        return 1_500.0

    settled = store.decide_pending("p1", AskStatus.APPROVED, OPERATOR, None, clock)

    assert settled is not None and settled.decided_at == 1_500.0
    assert locked == [True]
