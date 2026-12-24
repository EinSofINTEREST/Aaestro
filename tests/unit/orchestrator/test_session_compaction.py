"""Idle session carry-over and conversation summaries (#1165).

조용한 세션은 닫히고 새 세션이 이어받는다. 닫힌 세션은 요약 에이전트가 접고
(요약 전 · 실패 · 선언 없음은 마지막 몇 턴의 발췌), 열린 세션은 창을 넘는 턴을 요약 한 건으로
접는다. 시계는 주입하고 요약 에이전트는 대역이다 — 실제 sleep · LLM 호출은 없다.
"""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.compaction import (
    SUMMARY_ITEM_MAX_CHARS,
    SUMMARY_PROMPT_MAX_CHARS,
    summary_items,
)
from aaestro.orchestrator.session_runs import (
    CARRY_EXCERPT_TURNS,
    SessionService,
    SessionTarget,
    _fold_plan,
    carry_id,
)
from aaestro.orchestrator.sessions import (
    InMemorySessionStore,
    SessionCreator,
    SessionRecord,
    SessionStatus,
    SessionTurn,
    SqliteSessionStore,
    TurnRole,
    TurnState,
)
from tests.fixtures.keys import ECHO, RESEARCH_PIPELINE
from tests.unit.orchestrator.test_session_runs import (
    SECRET,
    ChatRuntime,
    Clock,
    history_of,
    message,
    runs_for,
    settle,
    until,
)

IDLE_S = 60.0

COMPACTING = SessionTarget(
    graph=RESEARCH_PIPELINE,
    input_key="message",
    history_key="history",
    result_key="reply",
    idle_close_s=IDLE_S,
    compactor=ECHO,
    compactor_template="summarize",
)


class SummaryDirect:
    """요약 에이전트 대역 — 요약 태스크를 기록하고 ``mode`` 대로 답한다. ``gate`` 가 붙잡는다."""

    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.calls: list[Any] = []
        self.prepared: list[tuple[str, str | None]] = []
        self.gate = asyncio.Event()
        self.gate.set()

    def prepare(self, agent, task_input, config, *, deployment=None) -> Any:
        self.prepared.append((agent, deployment))
        return SimpleNamespace(client=self)

    async def invoke(self, task: Any) -> TaskResult:
        self.calls.append(task)
        await self.gate.wait()
        if self.mode == "failed":
            error = AaestroError(category=ErrorCategory.MODEL, code=ErrorCode.LLM_003, message="x")
            return TaskResult.failed(task, error)
        if self.mode == "timeout":
            raise TimeoutError
        if self.mode == "malformed":
            return TaskResult.completed(task, output={"reply": SECRET})
        return TaskResult.completed(task, output={"summary": f"S{len(self.calls)}"})


def service(runtime, run_store, store, clock, direct) -> SessionService:
    runs = runs_for(runtime, run_store)
    sessions = SessionService(store=store, runs=runs, direct=direct, clock=clock)
    runs.on_run_ended = sessions.run_ended
    return sessions


async def summaries_done(*services: SessionService) -> None:
    for _ in range(200):
        pending = [t for s in services for t in s.summaries.values()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)
    raise AssertionError("summaries did not finish")


@pytest.fixture
def run_store(tmp_path):
    from aaestro.orchestrator.runstore import SqliteRunStore

    store = SqliteRunStore(path=str(tmp_path / "runs.db"))
    yield store
    store.close()


async def opened(run_store, *, target=COMPACTING, direct=None, runtime=None):
    clock = Clock()
    store = InMemorySessionStore(clock=clock)
    runtime = runtime or ChatRuntime()
    direct = direct if direct is not None else SummaryDirect()
    sessions = service(runtime, run_store, store, clock, direct)
    session = await sessions.create(target)
    await sessions.post(session.session_id, message("hello"))
    await settle(sessions)
    return sessions, session, runtime, direct, clock


# --- 1 · 2: 넘기기 · 요약 전 발췌 · 요약 뒤 요약만 --------------------------------------


async def test_a_message_after_idle_closes_the_session_and_runs_in_its_successor(run_store):
    direct = SummaryDirect()
    direct.gate.clear()
    sessions, old, runtime, _, clock = await opened(run_store, direct=direct)
    clock.now += IDLE_S

    first = await sessions.post(old.session_id, message("again"))
    await settle(sessions)

    new_id = carry_id(old.session_id)
    assert first.session_id == new_id
    assert (await sessions.get(old.session_id)).status == SessionStatus.CLOSED
    successor = await sessions.get(new_id)
    assert successor.carried_from == old.session_id
    assert (successor.owner, successor.created_by) == (old.owner, old.created_by)
    assert dict(successor.target) == dict((await sessions.get(old.session_id)).target)
    # 요약이 끝나기 전의 첫 메시지는 기다리지 않고 발췌로 간다
    assert history_of(runtime.inputs[-1]) == [("user", "hello"), ("assistant", "echo:hello")]

    direct.gate.set()
    await summaries_done(sessions)
    second = await sessions.post(old.session_id, message("third"))
    await settle(sessions)

    assert (await sessions.get(old.session_id)).status == SessionStatus.COMPACTED
    assert second.session_id == new_id  # 닫힌 세션에 온 메시지는 이어받은 세션으로 간다
    # 요약 뒤의 run 은 요약만 싣는다 — 발췌와 겹치지 않는다
    assert history_of(runtime.inputs[-1]) == [
        ("summary", "S1"),
        ("user", "again"),
        ("assistant", "echo:again"),
    ]
    [task] = direct.calls
    assert task.node_id == "summarize" and task.run_id.startswith("direct-")
    assert set(task.input) == {"items"}
    assert direct.prepared == [(ECHO, "dep-1")]


async def test_without_a_compactor_the_successor_carries_the_last_turns(run_store):
    target = COMPACTING.model_copy(update={"compactor": None, "compactor_template": None})
    sessions, old, runtime, direct, clock = await opened(run_store, target=target)
    for text in ("b", "c", "d"):
        await sessions.post(old.session_id, message(text))
        await settle(sessions)
    clock.now += IDLE_S

    await sessions.post(old.session_id, message("later"))
    await settle(sessions)

    assert (await sessions.get(old.session_id)).status == SessionStatus.CLOSED
    carried = history_of(runtime.inputs[-1])
    assert len(carried) == CARRY_EXCERPT_TURNS
    assert carried[-1] == ("assistant", "echo:d")
    assert direct.calls == [] and sessions.summaries == {}


async def test_a_session_with_a_run_in_flight_is_not_closed(run_store):
    sessions, old, runtime, _, clock = await opened(run_store)
    runtime.gate.clear()
    await sessions.post(old.session_id, message("slow"))
    await until(lambda: len(runtime.inputs) == 2)
    clock.now += IDLE_S

    queued = await sessions.post(old.session_id, message("waits"))
    runtime.gate.set()
    await settle(sessions)

    assert queued.session_id == old.session_id and queued.result == "queued"
    assert (await sessions.get(old.session_id)).status == SessionStatus.OPEN


async def test_a_refused_carry_delivers_to_the_same_session(run_store):
    # 조용하다고 읽은 뒤 다른 프로세스가 큐에 넣은 것과 같다 — 닫지 않고 그 세션에 넣는다
    sessions, old, _, _, clock = await opened(run_store)
    sessions.store.append_turn(old.session_id, TurnRole.USER, "elsewhere", state=TurnState.QUEUED)
    clock.now += IDLE_S

    outcome = await sessions.post(old.session_id, message("mine"))

    assert outcome.session_id == old.session_id
    assert (await sessions.get(old.session_id)).status == SessionStatus.OPEN
    assert sessions.store.get(carry_id(old.session_id)) is None


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_close_and_carry_refuses_a_session_with_a_queued_turn_or_a_run(backend, tmp_path):
    store = (
        InMemorySessionStore()
        if backend == "memory"
        else SqliteSessionStore(path=str(tmp_path / "s.db"))
    )

    def record(sid: str) -> SessionRecord:
        return SessionRecord(
            session_id=sid,
            owner="operator",
            created_by=SessionCreator.OPERATOR,
            target={"agent": ECHO, "input_key": "q"},
            created_at=1.0,
            last_activity=1.0,
        )

    store.create(record("queued"))
    store.append_turn("queued", TurnRole.USER, "x", state=TurnState.QUEUED)
    store.create(record("busy"))
    store.claim_active("busy", "run-1", now=1.0)

    assert not store.close_and_carry("queued", record("n1"), now=2.0)
    assert not store.close_and_carry("busy", record("n2"), now=2.0)
    assert store.get("n1") is None and store.get("n2") is None
    assert store.get("queued").status == SessionStatus.OPEN


# --- 3: 요약 실패 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "code"),
    [("failed", "GRAPH_002"), ("timeout", "TO_003"), ("malformed", "GRAPH_003")],
)
async def test_a_failed_summary_records_compaction_failed_and_the_run_goes_on(
    run_store, mode, code
):
    sessions, old, runtime, _, clock = await opened(run_store, direct=SummaryDirect(mode))
    await sessions.post(old.session_id, message(SECRET))
    await settle(sessions)
    clock.now += IDLE_S

    with capture_logs() as logs:
        outcome = await sessions.post(old.session_id, message("next"))
        await settle(sessions)
        await summaries_done(sessions)
        after = await sessions.post(old.session_id, message("after"))
        await settle(sessions)

    assert (await sessions.get(old.session_id)).status == SessionStatus.COMPACTION_FAILED
    [warning] = [e for e in logs if e["event"] == "session summary failed"]
    assert warning["error_code"] == code and warning["session_id"] == old.session_id
    assert SECRET not in repr(logs)
    assert outcome.result == "submitted" and after.result == "submitted"
    # 실패한 요약은 발췌로 넘어간다
    assert ("user", SECRET) in history_of(runtime.inputs[-1])


# --- 4: 창 요약 -----------------------------------------------------------------------


async def test_turns_past_the_window_fold_into_one_summary_without_oscillating(run_store):
    target = COMPACTING.model_copy(update={"history_turns": 2})
    sessions, old, runtime, direct, _ = await opened(run_store, target=target)
    sid = old.session_id

    await sessions.post(sid, message("b"))
    await settle(sessions)
    await summaries_done(sessions)
    assert direct.calls == []  # 창 밖이 비었다 — 접을 것이 없다

    await sessions.post(sid, message("c"))
    await settle(sessions)
    await summaries_done(sessions)
    assert history_of(runtime.inputs[-1]) == [("user", "b"), ("assistant", "echo:b")]
    [first] = direct.calls
    assert len(first.input["items"]) == 2  # hello 와 그 답

    await sessions.post(sid, message("d"))
    await settle(sessions)
    await summaries_done(sessions)

    assert history_of(runtime.inputs[-1]) == [
        ("summary", "S1"),
        ("user", "c"),
        ("assistant", "echo:c"),
    ]
    assert len(direct.calls) == 2
    assert len(direct.calls[1].input["items"]) == 3  # 앞선 창 요약 + b 와 그 답
    summaries = await asyncio.to_thread(sessions.store.turns, sid)
    assert sum(1 for t in summaries if t.role == TurnRole.SUMMARY) == 2


async def test_without_a_compactor_turns_past_the_window_are_cut(run_store):
    target = COMPACTING.model_copy(
        update={"history_turns": 2, "compactor": None, "compactor_template": None}
    )
    sessions, old, runtime, direct, _ = await opened(run_store, target=target)
    for text in ("b", "c"):
        await sessions.post(old.session_id, message(text))
        await settle(sessions)

    assert history_of(runtime.inputs[-1]) == [("user", "b"), ("assistant", "echo:b")]
    assert direct.calls == []


# --- 5: 요약 입력 상한 ------------------------------------------------------------------


async def test_the_summary_input_holds_only_items_within_the_caps(run_store):
    sessions, old, runtime, direct, clock = await opened(run_store)
    store = sessions.store
    sid = old.session_id
    for i in range(20):
        store.append_turn(sid, TurnRole.USER, f"u{i}" + "x" * 5000, run_id=f"r{i}")
        store.append_turn(sid, TurnRole.ASSISTANT, f"a{i}" + "y" * 5000, run_id=f"r{i}")
    clock.now += IDLE_S

    await sessions.post(sid, message("next"))
    await settle(sessions)
    await summaries_done(sessions)

    [task] = direct.calls
    items = task.input["items"]
    assert set(task.input) == {"items"}
    assert all(isinstance(item, str) and len(item) <= SUMMARY_ITEM_MAX_CHARS for item in items)
    assert sum(map(len, items)) <= SUMMARY_PROMPT_MAX_CHARS
    assert len(items) < 40 and "a19" in items[-1]  # 상한 안의 최신 쪽


# --- 6: 동시성 -------------------------------------------------------------------------


async def test_two_messages_at_once_carry_over_into_one_successor(run_store):
    sessions, old, runtime, direct, clock = await opened(run_store)
    clock.now += IDLE_S

    a, b = await asyncio.gather(
        sessions.post(old.session_id, message("one")),
        sessions.post(old.session_id, message("two")),
    )
    await settle(sessions)
    await summaries_done(sessions)

    new_id = carry_id(old.session_id)
    assert a.session_id == b.session_id == new_id
    assert len(sessions.store.list()) == 2
    users = [t.text for t in sessions.store.turns(new_id) if t.role == TurnRole.USER]
    assert sorted(users) == ["one", "two"]
    assert len(direct.calls) == 1
    assert (await sessions.get(old.session_id)).status == SessionStatus.COMPACTED


async def test_two_services_on_one_sqlite_store_carry_over_into_one_successor(run_store, tmp_path):
    clock = Clock()
    path = str(tmp_path / "sessions.db")
    stores = [SqliteSessionStore(path=path, clock=clock) for _ in range(2)]
    directs = [SummaryDirect(), SummaryDirect()]
    runtime = ChatRuntime()
    one, two = (
        service(runtime, run_store, store, clock, direct)
        for store, direct in zip(stores, directs, strict=True)
    )
    try:
        old = await one.create(COMPACTING)
        await one.post(old.session_id, message("hello"))
        await settle(one)
        clock.now += IDLE_S

        a, b = await asyncio.gather(
            one.post(old.session_id, message("one")),
            two.post(old.session_id, message("two")),
        )
        await settle(one, two)
        await summaries_done(one, two)

        new_id = carry_id(old.session_id)
        assert a.session_id == b.session_id == new_id
        assert len(stores[0].list()) == 2
        users = [t.text for t in stores[0].turns(new_id) if t.role == TurnRole.USER]
        assert sorted(users) == ["one", "two"]
        assert sum(len(d.calls) for d in directs) == 1
        closed = stores[1].get(old.session_id)
        assert closed.status == SessionStatus.COMPACTED and closed.summary == "S1"
    finally:
        await one.close()
        await two.close()
        for store in stores:
            store.close()


async def test_the_sweep_summarizes_a_carried_session_nobody_summarized(run_store):
    sessions, old, _, direct, clock = await opened(run_store)
    direct.gate.clear()
    clock.now += IDLE_S
    await sessions.post(old.session_id, message("next"))
    await settle(sessions)
    await sessions.close()  # 닫은 프로세스가 요약 중에 죽은 것과 같다
    assert (await sessions.get(old.session_id)).status == SessionStatus.CLOSED

    direct.gate.set()
    later = service(ChatRuntime(), run_store, sessions.store, clock, direct)
    await later.sweep()
    # 닫은 프로세스가 아직 요약 중일 수 있다 — 유예 안에서는 띄우지 않는다
    assert later.summaries == {}
    clock.now += 600
    await later.sweep()
    await summaries_done(later)

    assert (await later.get(old.session_id)).status == SessionStatus.COMPACTED


# --- 8: close ---------------------------------------------------------------------------


async def test_close_cancels_and_waits_for_a_running_summary(run_store):
    direct = SummaryDirect()
    direct.gate.clear()
    sessions, old, _, _, clock = await opened(run_store, direct=direct)
    clock.now += IDLE_S
    await sessions.post(old.session_id, message("next"))
    await settle(sessions)
    await until(lambda: len(direct.calls) == 1)
    [task] = sessions.summaries.values()

    await sessions.close()

    assert task.cancelled() and sessions.summaries == {}
    assert (await sessions.get(old.session_id)).status == SessionStatus.CLOSED


# --- 9: target 검증 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"idle_close_s": 0},
        {"idle_close_s": -1},
        {"idle_close_s": "60"},
        {"idle_close_s": float("inf")},
        {"history_turns": 0},
        {"history_turns": 1001},
        {"history_turns": True},
        {"compactor": ECHO},
        {"compactor_template": "summarize"},
        {"compactor": "Bad Name", "compactor_template": "summarize"},
    ],
)
def test_malformed_compaction_fields_are_refused(extra):
    base = {"graph": RESEARCH_PIPELINE, "input_key": "message", "history_key": "history"}
    with pytest.raises(ValueError, match="validation"):
        SessionTarget(**base, **extra)


@pytest.mark.parametrize(
    "extra", [{"history_turns": 3}, {"compactor": ECHO, "compactor_template": "summarize"}]
)
def test_window_and_compactor_need_a_history_key(extra):
    with pytest.raises(ValueError, match="history_key"):
        SessionTarget(graph=RESEARCH_PIPELINE, input_key="message", **extra)


async def test_a_compactor_outside_the_deployment_is_refused(run_store):
    sessions = service(ChatRuntime(), run_store, InMemorySessionStore(), Clock(), SummaryDirect())
    target = COMPACTING.model_copy(update={"compactor": "other-agent"})

    with pytest.raises(AaestroError) as caught:
        await sessions.create(target)

    assert caught.value.code == ErrorCode.VAL_002
    assert caught.value.details["field"] == "target.compactor"


async def test_a_graph_compactor_without_the_direct_surface_is_refused(run_store):
    sessions = SessionService(
        store=InMemorySessionStore(), runs=runs_for(ChatRuntime(), run_store), clock=Clock()
    )

    with pytest.raises(AaestroError) as caught:
        await sessions.create(COMPACTING)

    assert caught.value.code == ErrorCode.NF_001
    assert caught.value.details["field"] == "target.compactor"


async def test_an_agent_compactor_that_is_not_deployed_is_refused():
    class Undeployed(SummaryDirect):
        def prepare(self, agent, task_input, config, *, deployment=None) -> Any:
            if agent == "summarizer":
                raise AaestroError(
                    category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="x"
                )
            return super().prepare(agent, task_input, config, deployment=deployment)

    sessions = SessionService(store=InMemorySessionStore(), direct=Undeployed())  # type: ignore[arg-type]
    target = SessionTarget(
        agent=ECHO,
        input_key="q",
        history_key="past",
        compactor="summarizer",
        compactor_template="summarize",
    )

    with pytest.raises(AaestroError) as caught:
        await sessions.create(target)

    assert caught.value.code == ErrorCode.NF_001
    assert caught.value.details["field"] == "target.compactor"


# --- 검수 1회차 -------------------------------------------------------------------------


def _store(backend: str, tmp_path, clock: Clock):
    if backend == "memory":
        return InMemorySessionStore(clock=clock)
    return SqliteSessionStore(path=str(tmp_path / "s.db"), clock=clock)


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
async def test_activity_after_the_quiet_check_keeps_the_session_open(backend, run_store, tmp_path):
    # 조용하다고 판정한 뒤 다른 프로세스의 메시지가 처리돼 끝난 것과 같다 (run · 큐 없음)
    clock = Clock()
    store = _store(backend, tmp_path, clock)
    sessions = service(ChatRuntime(), run_store, store, clock, SummaryDirect())
    old = await sessions.create(COMPACTING)
    await sessions.post(old.session_id, message("hello"))
    await settle(sessions)
    clock.now += IDLE_S
    original = store.close_and_carry

    def racing(session_id, new_record, *, now, expect_activity=None):
        clock.now += 1
        store.append_turn(session_id, TurnRole.USER, "elsewhere", state=TurnState.DONE)
        return original(session_id, new_record, now=now, expect_activity=expect_activity)

    store.close_and_carry = racing  # type: ignore[method-assign]
    try:
        outcome = await sessions.post(old.session_id, message("mine"))
        await settle(sessions)
    finally:
        await sessions.close()

    assert outcome.session_id == old.session_id
    assert store.get(old.session_id).status == SessionStatus.OPEN
    assert store.get(carry_id(old.session_id)) is None
    if backend == "sqlite":
        store.close()


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_close_and_carry_refuses_a_changed_last_activity(backend, tmp_path):
    clock = Clock()
    store = _store(backend, tmp_path, clock)
    record = SessionRecord(
        session_id="old",
        owner="operator",
        created_by=SessionCreator.OPERATOR,
        target={"agent": ECHO, "input_key": "q"},
        created_at=1.0,
        last_activity=1.0,
    )
    store.create(record)
    seen = store.get("old").last_activity
    clock.now += 5
    store.append_turn("old", TurnRole.USER, "x", state=TurnState.DONE)
    new = SessionRecord(**{**record.__dict__, "session_id": "new"})

    assert not store.close_and_carry("old", new, now=2000.0, expect_activity=seen)
    assert store.close_and_carry(
        "old", new, now=2000.0, expect_activity=store.get("old").last_activity
    )
    if backend == "sqlite":
        store.close()


def test_a_first_run_over_the_cap_folds_only_its_newest_turns():
    big = "x" * 4000
    turns = [SessionTurn("s", 1, TurnRole.USER, "u1", TurnState.DONE, 1.0, run_id="r1")]
    turns += [
        SessionTurn("s", n, TurnRole.STEER, big, TurnState.DONE, 1.0, run_id="r1")
        for n in range(2, 32)
    ]
    for n, run in ((40, "r2"), (42, "r3"), (44, "r4")):
        turns.append(SessionTurn("s", n, TurnRole.USER, run, TurnState.DONE, 1.0, run_id=run))
        turns.append(
            SessionTurn("s", n + 1, TurnRole.ASSISTANT, "a", TurnState.DONE, 1.0, run_id=run)
        )

    plan = _fold_plan(turns, before=math.inf, size=2)

    assert plan is not None
    entries, cutoff = plan
    assert cutoff == 1  # 첫 run 까지만 덮는다
    assert sum(len(i) for i in summary_items(entries)) <= SUMMARY_PROMPT_MAX_CHARS
    assert entries and entries[-1]["role"] == "steer"  # 최신 쪽을 남긴다


async def test_an_old_id_reaches_the_live_end_of_a_long_chain(run_store):
    target = COMPACTING.model_copy(update={"compactor": None, "compactor_template": None})
    sessions, first, runtime, _, clock = await opened(run_store, target=target)
    current = first
    for _ in range(17):
        new = SessionRecord(
            session_id=carry_id(current.session_id),
            owner=current.owner,
            created_by=current.created_by,
            target=current.target,
            created_at=clock.now,
            last_activity=clock.now,
        )
        assert sessions.store.close_and_carry(current.session_id, new, now=clock.now)
        current = sessions.store.get(new.session_id)

    outcome = await sessions.post(first.session_id, message("late"))
    await settle(sessions)

    assert outcome.session_id == current.session_id
    assert runtime.inputs[-1]["message"] == "late"


# --- 검수 2회차 -------------------------------------------------------------------------


def test_a_first_run_over_the_cap_keeps_the_earlier_window_summary():
    big = "x" * 4000
    turns = [
        SessionTurn("s", 1, TurnRole.USER, "u0", TurnState.DONE, 1.0, run_id="r0"),
        SessionTurn("s", 2, TurnRole.SUMMARY, "S0", TurnState.DONE, 1.0, message_id="summary:1"),
        SessionTurn("s", 3, TurnRole.USER, "u1", TurnState.DONE, 1.0, run_id="r1"),
    ]
    turns += [
        SessionTurn("s", n, TurnRole.STEER, big, TurnState.DONE, 1.0, run_id="r1")
        for n in range(4, 34)
    ]
    for n, run in ((40, "r2"), (42, "r3"), (44, "r4")):
        turns.append(SessionTurn("s", n, TurnRole.USER, run, TurnState.DONE, 1.0, run_id=run))
        turns.append(
            SessionTurn("s", n + 1, TurnRole.ASSISTANT, "a", TurnState.DONE, 1.0, run_id=run)
        )

    plan = _fold_plan(turns, before=math.inf, size=2)

    assert plan is not None
    entries, cutoff = plan
    assert cutoff == 3
    assert (entries[0]["role"], entries[0]["text"]) == ("summary", "S0")
    assert sum(len(i) for i in summary_items(entries)) <= SUMMARY_PROMPT_MAX_CHARS
    assert entries[-1]["role"] == "steer"


async def test_an_unreadable_predecessor_does_not_block_the_successor_run(run_store):
    target = COMPACTING.model_copy(update={"compactor": None, "compactor_template": None})
    sessions, old, runtime, _, clock = await opened(run_store, target=target)
    store = sessions.store
    original = store.turns

    def broken(session_id, **kwargs):
        if session_id == old.session_id:
            raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x")
        return original(session_id, **kwargs)

    store.turns = broken  # type: ignore[method-assign]
    clock.now += IDLE_S

    with capture_logs() as logs:
        outcome = await sessions.post(old.session_id, message("next"))
        await settle(sessions)

    assert outcome.session_id == carry_id(old.session_id)
    assert outcome.result == "submitted"
    assert runtime.inputs[-1] == {"message": "next", "history": []}
    [warning] = [e for e in logs if e["event"] == "session carried history not loaded"]
    assert warning["error_code"] == "STOR_003"


# --- PR 리뷰: 노드 id 로 쓸 수 없는 요약 템플릿 -----------------------------------------


@pytest.mark.parametrize("template", ["START", "END"])
async def test_a_compactor_template_that_is_no_node_id_is_refused_at_creation(run_store, template):
    sessions = service(ChatRuntime(), run_store, InMemorySessionStore(), Clock(), SummaryDirect())
    target = SessionTarget(
        **{**COMPACTING.model_dump(exclude_none=True), "compactor_template": template}
    )

    with pytest.raises(AaestroError) as caught:
        await sessions.create(target)

    assert caught.value.code == ErrorCode.VAL_002
    assert caught.value.details == {
        "field": "target.compactor_template",
        "reason": "not_a_node_id",
    }
    assert template not in caught.value.message


@pytest.mark.parametrize("template", ["START", "END"])
async def test_a_stored_unusable_compactor_template_does_not_block_the_run(run_store, template):
    target = COMPACTING.model_copy(update={"history_turns": 2})
    sessions, old, runtime, direct, _ = await opened(run_store, target=target)
    # 생성 검증 전에 저장된 세션과 같다 — 저장소의 target 은 검증을 다시 지나지 않는다
    stored = await sessions.get(old.session_id)
    broken = SessionRecord(
        session_id="stored-before-the-check",
        owner=stored.owner,
        created_by=stored.created_by,
        target={**stored.target, "compactor_template": template},
        created_at=stored.created_at,
        last_activity=stored.last_activity,
    )
    assert await asyncio.to_thread(sessions.store.create, broken)

    with capture_logs() as logs:
        for text in ("a", "b", "c"):
            outcome = await sessions.post(broken.session_id, message(text))
            await settle(sessions)
            assert outcome.result == "submitted"
        await summaries_done(sessions)

    assert history_of(runtime.inputs[-1]) == [("user", "b"), ("assistant", "echo:b")]
    assert direct.calls == []
    warnings = [e for e in logs if e["event"] == "session window summary not prepared"]
    assert warnings and {w["exception_type"] for w in warnings} == {"ValidationError"}
    assert all(template not in str(w) for w in warnings)


async def _stored_unusable(sessions, old, clock) -> SessionRecord:
    """생성 검증 전에 저장된, 요약 템플릿이 노드 id 가 될 수 없는 세션."""
    stored = await sessions.get(old.session_id)
    broken = SessionRecord(
        session_id="stored-unusable",
        owner=stored.owner,
        created_by=stored.created_by,
        target={**stored.target, "compactor_template": "START"},
        created_at=clock.now,
        last_activity=clock.now,
    )
    assert await asyncio.to_thread(sessions.store.create, broken)
    await sessions.post(broken.session_id, message("a"))
    await settle(sessions)
    return broken


@pytest.mark.parametrize("via", ["carry", "sweep"])
async def test_a_closed_session_whose_summary_cannot_be_prepared_ends_compaction_failed(
    run_store, via
):
    sessions, old, _, direct, clock = await opened(run_store)
    broken = await _stored_unusable(sessions, old, clock)
    clock.now += IDLE_S
    with capture_logs() as logs:
        if via == "carry":
            await sessions.post(broken.session_id, message("b"))
            await settle(sessions)
        else:  # 닫은 프로세스가 요약을 띄우기 전에 죽은 것과 같다 — 주기 확인이 띄운다
            new = SessionRecord(
                session_id=carry_id(broken.session_id),
                owner=broken.owner,
                created_by=broken.created_by,
                target=broken.target,
                created_at=clock.now,
                last_activity=clock.now,
            )
            assert await asyncio.to_thread(
                sessions.store.close_and_carry, broken.session_id, new, now=clock.now
            )
            clock.now += 600
            await sessions.sweep()
        await summaries_done(sessions)
        clock.now += 600
        await sessions.sweep()
        assert sessions.summaries == {}  # 다시 띄우지 않는다

    assert (await sessions.get(broken.session_id)).status == SessionStatus.COMPACTION_FAILED
    assert direct.calls == []
    [warning] = [e for e in logs if e["event"] == "session summary failed"]
    assert warning["error_code"] == "INTERNAL_001"
    assert not [e for e in logs if e["event"] == "session summary not restarted"]


async def test_a_carried_session_without_turns_ends_compacted_without_a_summary_call(run_store):
    clock = Clock()
    direct = SummaryDirect()
    sessions = service(ChatRuntime(), run_store, InMemorySessionStore(clock=clock), clock, direct)
    empty = await sessions.create(COMPACTING)  # 메시지 없이 조용해졌다
    clock.now += IDLE_S

    outcome = await sessions.post(empty.session_id, message("first"))
    await settle(sessions)
    await summaries_done(sessions)
    clock.now += 600
    await sessions.sweep()

    assert outcome.session_id == carry_id(empty.session_id)
    closed = await sessions.get(empty.session_id)
    assert closed.status == SessionStatus.COMPACTED and closed.summary == ""
    assert direct.calls == []
    assert sessions.summaries == {}  # 다시 띄우지 않는다
