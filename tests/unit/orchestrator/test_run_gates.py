"""Approval gate storage — a run waiting for a human decision (#1000).

run 저장소의 ``park`` · ``decide`` · ``decisions`` 계약. 대기 상태를 만드는 코드는 아직 없다 —
여기서는 저장소의 원자 연산과 슬롯 반납만 본다. 프로세스 사이의 원자성은 같은 파일을 연 두
인스턴스로 확인한다.
"""

from __future__ import annotations

import json
import sqlite3
import threading

import pytest
from prometheus_client import CollectorRegistry

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.observability.metrics import Metrics
from aaestro.orchestrator.run import RunLease, RunManager, RunStatus
from aaestro.orchestrator.runstore import (
    UNFINISHED_STATUSES,
    Gate,
    GateDecision,
    InMemoryRunStore,
    RunRecord,
    SqliteRunStore,
)
from tests.fixtures.keys import RESEARCH_PIPELINE
from tests.fixtures.topologies import make_mission

OWNER = "proc-a"
LATER = 2_000.0


def gate(gate_id: str = "g1", **overrides) -> Gate:
    base = {
        "gate_id": gate_id,
        "node_id": "writer",
        "kind": "before",
        "iteration": 3,
        "requested_at": 100.0,
        "deadline": 400.0,
        "summary": {"draft": 120},
    }
    return Gate(**{**base, **overrides})


def verdict(kind: str = "approve", **overrides) -> GateDecision:
    base = {"verdict": kind, "decided_by": "operator", "decided_at": 200.0, "reason": "ok"}
    return GateDecision(**{**base, **overrides})


def running(store, run_id: str = "run-1", *, mode: str = "mission", **overrides) -> None:
    fields = {"owner": OWNER, "lease_until": 1_000.0, **overrides}
    assert store.create(RunRecord(run_id=run_id, graph="g", mode=mode, status="running", **fields))


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        yield InMemoryRunStore()
        return
    opened = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        yield opened
    finally:
        opened.close()


# --- park -----------------------------------------------------------------------


def test_a_parked_run_waits_without_a_lease_and_keeps_the_gate(store):
    running(store)
    before = store.get("run-1").transitions

    assert store.park("run-1", OWNER, gate())

    record = store.get("run-1")
    assert record.status == "waiting_human"
    assert record.lease_until == 0.0
    assert record.owner == OWNER
    assert record.gate == gate()
    assert record.transitions == before + 1
    assert not record.live and record.unfinished


@pytest.mark.parametrize("skips", [True, False])
def test_a_parked_gate_keeps_whether_it_skips(store, skips):
    """#998 — 결정 · 만료는 카탈로그가 아니라 park 할 때 남긴 값으로 건너뛰기를 정한다."""
    running(store, mode="service")
    assert store.park("run-1", OWNER, gate(skips=skips))

    assert store.get("run-1").gate.skips is skips


def test_a_gate_parked_before_the_skip_mark_does_not_skip(tmp_path):
    path = tmp_path / "runs.db"
    seeded = SqliteRunStore(path=path)
    running(seeded, mode="service")
    seeded.park("run-1", OWNER, gate(skips=True))
    seeded.close()
    with sqlite3.connect(path) as old:
        (pending,) = old.execute("SELECT pending FROM runs").fetchone()
        stripped = {k: v for k, v in json.loads(pending).items() if k != "skips"}
        old.execute("UPDATE runs SET pending = ?", (json.dumps(stripped),))

    store = SqliteRunStore(path=path)
    try:
        assert store.get("run-1").gate.skips is False
    finally:
        store.close()


def test_a_park_after_a_drain_request_closes_the_gate_as_drained(store):
    running(store)
    assert store.request_drain("run-1")

    assert store.park("run-1", OWNER, gate()) == "stopped"

    record = store.get("run-1")
    assert record.status == "stopped" and record.gate is None and record.lease_until == 0.0
    [entry] = store.decisions("run-1")
    assert (entry.gate.gate_id, entry.gate.node_id) == ("g1", "writer")
    assert (entry.decision.verdict, entry.decision.decided_by) == ("drained", "operator")


def test_a_park_without_a_drain_request_waits(store):
    running(store)

    assert store.park("run-1", OWNER, gate()) == "waiting_human"
    assert store.decisions("run-1") == ()


def test_a_draining_run_can_be_parked(store):
    store.create(RunRecord(run_id="d", graph="g", mode="mission", status="draining", owner=OWNER))

    assert store.park("d", OWNER, gate())


@pytest.mark.parametrize("case", ["not_owner", "lost_lease", "finished", "already_waiting"])
def test_a_park_that_does_not_hold_the_run_changes_nothing(store, case):
    running(store)
    if case == "lost_lease":
        # 임대가 만료돼 다른 프로세스가 가져갔다
        assert store.claim("run-1", "proc-b", LATER + 30, now=LATER)
    elif case == "finished":
        assert store.upsert(
            RunRecord(run_id="run-1", graph="g", mode="mission", status="completed", owner=OWNER)
        )
    elif case == "already_waiting":
        assert store.park("run-1", OWNER, gate("g0"))
    before = store.get("run-1")

    assert not store.park("run-1", "proc-b" if case == "not_owner" else OWNER, gate())

    after = store.get("run-1")
    assert (after.status, after.owner, after.lease_until, after.gate, after.transitions) == (
        before.status,
        before.owner,
        before.lease_until,
        before.gate,
        before.transitions,
    )


def test_parking_an_unknown_run_fails(store):
    assert not store.park("nope", OWNER, gate())


# --- decide ---------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["approve", "edit"])
def test_an_approval_resumes_the_run_under_the_new_lease(store, kind):
    running(store)
    store.park("run-1", OWNER, gate())

    assert store.decide("run-1", "g1", verdict(kind), owner="proc-b", lease_until=LATER)

    record = store.get("run-1")
    assert (record.status, record.owner, record.lease_until, record.gate) == (
        "running",
        "proc-b",
        LATER,
        None,
    )


@pytest.mark.parametrize("kind", ["reject", "timeout", "drained"])
def test_a_refusal_stops_the_run_without_a_lease(store, kind):
    running(store)
    store.park("run-1", OWNER, gate())

    assert store.decide("run-1", "g1", verdict(kind), owner="proc-b", lease_until=LATER)

    record = store.get("run-1")
    assert (record.status, record.owner, record.lease_until, record.gate) == (
        "stopped",
        "proc-b",
        0.0,
        None,
    )


def test_a_decision_leaves_one_history_line(store):
    running(store)
    store.park("run-1", OWNER, gate())
    decision = verdict("edit", patched_fields=("draft",))

    store.decide("run-1", "g1", decision, owner=OWNER, lease_until=LATER)

    [entry] = store.decisions("run-1")
    assert entry.run_id == "run-1"
    assert entry.decision == decision
    g = entry.gate
    assert (g.gate_id, g.node_id, g.kind, g.iteration, g.requested_at) == (
        "g1",
        "writer",
        "before",
        3,
        100.0,
    )
    assert store.decisions("other") == ()


@pytest.mark.parametrize("case", ["wrong_gate", "not_waiting", "unknown_run"])
def test_a_decision_on_a_gate_that_is_not_pending_fails(store, case):
    running(store)
    if case != "not_waiting":
        store.park("run-1", OWNER, gate())
    before = store.get("run-1")

    run_id = "nope" if case == "unknown_run" else "run-1"
    assert not store.decide(
        run_id,
        "other-gate" if case == "wrong_gate" else "g1",
        verdict(),
        owner="proc-b",
        lease_until=LATER,
    )

    assert store.get("run-1") == before
    assert store.decisions("run-1") == ()


@pytest.mark.parametrize("kind", ["reject", "timeout"])
def test_a_skipping_decision_keeps_the_run_and_moves_it_to_the_next_try(store, kind):
    """#998 — 건너뛰기는 run 을 잇고 기록을 다음 회차 · 같은 입력의 다음 시도로 옮긴다."""
    running(store, mode="service", iteration=4, origin_iteration=3, origin_attempt=1, skip_streak=2)
    store.park("run-1", OWNER, gate())
    decision = verdict(kind, skipped=True)

    assert store.decide("run-1", "g1", decision, owner="proc-b", lease_until=LATER)

    record = store.get("run-1")
    assert (record.status, record.owner, record.lease_until) == ("running", "proc-b", LATER)
    assert (record.iteration, record.origin_iteration, record.origin_attempt) == (5, 3, 2)
    # 연속 건너뛰기도 같은 연산에서 오른다 — 다음 대기 단계다
    assert record.skip_streak == 3
    [entry] = store.decisions("run-1")
    assert entry.decision == decision and entry.decision.skipped


def test_the_skip_streak_is_kept_by_the_owner_updates(store):
    """#998 — 구동의 갱신 (upsert) 이 연속 건너뛰기를 남기고, 0 으로 되돌린 값도 남긴다."""
    running(store, mode="service", skip_streak=2)
    assert store.get("run-1").skip_streak == 2

    reset = RunRecord(
        run_id="run-1", graph="g", mode="service", status="running", owner=OWNER, iteration=1
    )
    assert store.upsert(reset)
    assert store.get("run-1").skip_streak == 0


def test_a_reject_that_does_not_skip_stops_the_run_where_it_waited(store):
    running(store, mode="service", iteration=4)
    store.park("run-1", OWNER, gate())

    assert store.decide("run-1", "g1", verdict("reject"), owner="proc-b", lease_until=LATER)

    record = store.get("run-1")
    assert (record.status, record.iteration, record.lease_until) == ("stopped", 4, 0.0)
    assert not store.decisions("run-1")[0].decision.skipped


@pytest.mark.parametrize("kind", ["approve", "edit", "drained"])
def test_only_reject_or_timeout_can_skip(kind):
    with pytest.raises(ValueError, match="only reject or timeout"):
        verdict(kind, skipped=True)


def test_only_one_decision_wins_a_gate(store):
    running(store)
    store.park("run-1", OWNER, gate())

    first = store.decide("run-1", "g1", verdict("approve"), owner="proc-b", lease_until=LATER)
    second = store.decide("run-1", "g1", verdict("reject"), owner="proc-c", lease_until=LATER)

    assert (first, second) == (True, False)
    assert store.get("run-1").owner == "proc-b"
    assert [e.decision.verdict for e in store.decisions("run-1")] == ["approve"]


def test_a_late_decision_does_not_land_on_the_next_gate(store):
    """앞 게이트의 늦은 결정이 다음 게이트를 대신 결정하지 않는다 — 게이트 id 가 갈라야 한다."""
    running(store)
    store.park("run-1", OWNER, gate("g1"))
    assert store.decide("run-1", "g1", verdict(), owner=OWNER, lease_until=LATER)
    assert store.park("run-1", OWNER, gate("g2", requested_at=300.0))

    assert not store.decide("run-1", "g1", verdict("reject"), owner="proc-c", lease_until=LATER)

    record = store.get("run-1")
    assert (record.status, record.gate.gate_id) == ("waiting_human", "g2")
    assert [e.gate.gate_id for e in store.decisions("run-1")] == ["g1"]


RACE_ROUNDS = 20


def test_two_processes_deciding_one_gate_at_once_leave_one_winner(tmp_path):
    """같은 파일을 연 두 인스턴스가 스레드 둘에서 동시에 결정한다 — 매 회 하나만 이긴다."""
    path = tmp_path / "runs.db"
    a, b = SqliteRunStore(path=path), SqliteRunStore(path=path)
    try:
        for round_ in range(RACE_ROUNDS):
            run_id = f"run-{round_}"
            running(a, run_id)
            assert a.park(run_id, OWNER, gate())
            barrier = threading.Barrier(2)
            results: dict[str, object] = {}

            def decide(name, store, kind, run_id=run_id, barrier=barrier, results=results):
                barrier.wait()
                try:
                    results[name] = store.decide(
                        run_id, "g1", verdict(kind), owner=name, lease_until=LATER
                    )
                except Exception as err:  # noqa: BLE001 — 관찰한 예외를 단언에 싣는다
                    results[name] = err

            threads = [
                threading.Thread(target=decide, args=("proc-a2", a, "approve")),
                threading.Thread(target=decide, args=("proc-b", b, "reject")),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            assert sorted(results.values(), key=str) == [False, True], results
            [entry] = b.decisions(run_id)
            winner = next(name for name, won in results.items() if won is True)
            record = b.get(run_id)
            assert record.owner == winner
            assert entry.decision.verdict == ("approve" if winner == "proc-a2" else "reject")
    finally:
        a.close()
        b.close()


def test_a_failed_history_insert_rolls_back_the_decision(tmp_path):
    store = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        running(store)
        store.park("run-1", OWNER, gate())
        store._conn.execute("DROP TABLE run_decisions")  # noqa: SLF001

        with pytest.raises(AaestroError) as caught:
            store.decide("run-1", "g1", verdict(), owner="proc-b", lease_until=LATER)

        assert caught.value.code == ErrorCode.STOR_003
        assert store.get("run-1").status == "waiting_human"
        assert store.get("run-1").gate == gate()
    finally:
        store.close()


def test_an_unknown_verdict_is_refused():
    with pytest.raises(ValueError, match="verdict"):
        verdict("maybe")


# --- 재개 · 갱신 ------------------------------------------------------------------


def test_a_waiting_run_is_not_taken_by_resume(store):
    running(store)
    store.park("run-1", OWNER, gate())

    assert not store.reopen("run-1", "proc-b", LATER, now=LATER)
    assert not store.claim("run-1", "proc-b", LATER, now=LATER)
    assert store.get("run-1").status == "waiting_human"


def test_a_waiting_service_run_is_not_claimed(store):
    running(store, "svc", mode="service")
    store.park("svc", OWNER, gate())

    assert not store.claim("svc", "proc-b", LATER, now=LATER)


def test_an_update_does_not_erase_the_gate(store):
    running(store)
    store.park("run-1", OWNER, gate())

    store.upsert(
        RunRecord(run_id="run-1", graph="g", mode="mission", status="waiting_human", owner=OWNER)
    )

    assert store.get("run-1").gate == gate()


def test_an_old_owner_update_does_not_take_a_run_out_of_waiting(store):
    running(store)
    store.park("run-1", OWNER, gate())
    before = store.get("run-1")

    written = store.upsert(
        RunRecord(run_id="run-1", graph="g", mode="mission", status="running", owner=OWNER)
    )

    assert written is False
    assert store.get("run-1") == before
    assert store.decide("run-1", "g1", verdict(), owner="proc-b", lease_until=LATER)


@pytest.mark.parametrize("kind", ["reject", "timeout", "drained"])
def test_an_old_owner_update_does_not_revive_a_refused_run(store, kind):
    running(store)
    store.park("run-1", OWNER, gate())
    store.decide("run-1", "g1", verdict(kind), owner="proc-b", lease_until=LATER)

    written = store.upsert(
        RunRecord(run_id="run-1", graph="g", mode="mission", status="running", owner=OWNER)
    )

    assert written is False
    assert store.get("run-1").status == "stopped"


def test_a_waiting_run_gets_no_lease_back(store):
    running(store)
    store.park("run-1", OWNER, gate())

    assert store.renew("run-1", OWNER, LATER) is False
    store.release("run-1", OWNER, 0.0)

    record = store.get("run-1")
    assert (record.status, record.lease_until, record.gate) == ("waiting_human", 0.0, gate())


def test_a_finished_run_still_renews_for_its_owner(store):
    """renew 는 대기 중만 막는다 — 끝난 기록의 반납 (InMemory release) 이 renew 를 쓴다."""
    store.create(
        RunRecord(run_id="done", graph="g", mode="mission", status="completed", owner=OWNER)
    )

    assert store.renew("done", OWNER, LATER) is True


def test_a_drain_request_reaches_a_waiting_run(store):
    """drain 은 upsert 가 아니라 따로 세운다 — 대기 중에도 남고 대기는 그대로다."""
    running(store)
    store.park("run-1", OWNER, gate())

    assert store.request_drain("run-1")

    record = store.get("run-1")
    assert (record.status, record.drain) == ("waiting_human", True)


def test_a_decided_gate_id_cannot_be_parked_again(store):
    """게이트 id 는 run 안에서 한 번만 쓴다 — 결정 요청이 대기 한 번을 가리키게."""
    running(store)
    store.park("run-1", OWNER, gate("g1"))
    store.decide("run-1", "g1", verdict(), owner=OWNER, lease_until=LATER)
    before = store.get("run-1")

    assert not store.park("run-1", OWNER, gate("g1", iteration=4))
    # 앞선 대기를 겨냥한 늦은 거절이 다음 대기를 멈추지 못한다
    assert not store.decide("run-1", "g1", verdict("reject"), owner="proc-b", lease_until=LATER)

    assert store.get("run-1") == before
    assert len(store.decisions("run-1")) == 1


def test_a_late_decision_for_an_earlier_wait_does_not_stop_the_next_one(store):
    running(store)
    store.park("run-1", OWNER, gate("g1"))
    assert store.decide("run-1", "g1", verdict(), owner=OWNER, lease_until=LATER)
    assert store.park("run-1", OWNER, gate("g2", iteration=4))
    before = store.get("run-1")

    # iteration 3 을 겨냥했던 늦은 · 재시도된 거절
    assert not store.decide("run-1", "g1", verdict("reject"), owner="proc-b", lease_until=LATER)

    assert store.get("run-1") == before
    assert [e.gate.gate_id for e in store.decisions("run-1")] == ["g1"]


def test_decisions_read_in_the_order_they_were_left(store):
    running(store)
    store.park("run-1", OWNER, gate("g1"))
    store.decide(
        "run-1", "g1", verdict("approve", decided_at=900.0), owner=OWNER, lease_until=LATER
    )
    store.park("run-1", OWNER, gate("g2", iteration=4))
    store.decide("run-1", "g2", verdict("edit", decided_at=100.0), owner=OWNER, lease_until=LATER)

    # 순서는 결정 시각이 아니라 남긴 순서다
    assert [(e.gate.gate_id, e.decision.verdict) for e in store.decisions("run-1")] == [
        ("g1", "approve"),
        ("g2", "edit"),
    ]


def test_unfinished_statuses_are_the_live_ones_and_waiting():
    expected = {RunStatus.RUNNING, RunStatus.DRAINING, RunStatus.WAITING_HUMAN}
    assert {str(s) for s in expected} == UNFINISHED_STATUSES


# --- 옛 DB ------------------------------------------------------------------------


def _old_database(path) -> None:
    """게이트 컬럼 · 결정 표가 생기기 전의 DB."""
    SqliteRunStore(path=path).close()
    with sqlite3.connect(path) as old:
        old.execute("DROP TABLE run_decisions")
        old.execute("ALTER TABLE runs DROP COLUMN pending")
        old.execute("ALTER TABLE runs DROP COLUMN pending_gate")
        old.execute(
            "INSERT INTO runs (run_id, graph, mode, status, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("run-old", "g", "mission", "completed", "t"),
        )


def test_a_writable_store_migrates_an_old_database(tmp_path):
    path = tmp_path / "runs.db"
    _old_database(path)

    store = SqliteRunStore(path=path)
    try:
        assert store.get("run-old").gate is None
        assert store.decisions("run-old") == ()
        running(store)
        assert store.park("run-1", OWNER, gate())
        assert store.decide("run-1", "g1", verdict(), owner=OWNER, lease_until=LATER)
        assert len(store.decisions("run-1")) == 1
    finally:
        store.close()


def test_an_old_history_without_the_skip_column_reads_and_migrates(tmp_path):
    """#998 — 건너뛰기 열이 없던 결정 표: 읽기 전용은 옛 행을 건너뛰지 않은 결정으로 읽고,
    쓰는 저장소는 열을 더한다."""
    path = tmp_path / "runs.db"
    seeded = SqliteRunStore(path=path)
    running(seeded, mode="service")
    seeded.park("run-1", OWNER, gate())
    seeded.decide("run-1", "g1", verdict("reject"), owner=OWNER, lease_until=LATER)
    seeded.close()
    with sqlite3.connect(path) as old:
        old.execute("ALTER TABLE run_decisions DROP COLUMN skipped")

    read_only = SqliteRunStore(path=path, read_only=True)
    try:
        assert not read_only.decisions("run-1")[0].decision.skipped
    finally:
        read_only.close()
    store = SqliteRunStore(path=path)
    try:
        running(store, "run-2", mode="service")
        assert store.park("run-2", OWNER, gate("g2"))
        skipped = verdict("reject", skipped=True)
        assert store.decide("run-2", "g2", skipped, owner=OWNER, lease_until=LATER)
        assert store.decisions("run-2")[0].decision.skipped
        assert not store.decisions("run-1")[0].decision.skipped
    finally:
        store.close()


def test_a_read_only_store_reads_an_old_database_without_gates(tmp_path):
    path = tmp_path / "runs.db"
    _old_database(path)

    store = SqliteRunStore(path=path, read_only=True)
    try:
        assert store.get("run-old").gate is None
        assert store.decisions("run-old") == ()
    finally:
        store.close()


@pytest.mark.parametrize(
    "pending",
    [
        "{x",
        "[]",
        '{"node_id": 1}',
        '{"node_id": "w", "kind": "before", "iteration": 0, '
        '"requested_at": 1, "deadline": null, "summary": {"f": "many"}}',
    ],
)
def test_a_malformed_pending_gate_reads_as_stor_003(tmp_path, pending):
    store = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        running(store)
        store._conn.execute(  # noqa: SLF001
            "UPDATE runs SET pending_gate = 'g1', pending = ?", (pending,)
        )

        with pytest.raises(AaestroError) as caught:
            store.get("run-1")
    finally:
        store.close()

    assert caught.value.code == ErrorCode.STOR_003


# --- 슬롯 반납 ---------------------------------------------------------------------


def test_suspending_a_run_frees_its_slot_without_counting_it_finished():
    metrics = Metrics(registry=CollectorRegistry())
    store = InMemoryRunStore()

    async def never(_s: float) -> None:  # pragma: no cover — 갱신 태스크를 띄우지 않는다
        return None

    manager = RunManager(
        metrics=metrics,
        store=store,
        lease=RunLease(owner=OWNER, sleep=never),
        max_concurrent_runs=1,
    )
    manager.acquire(make_mission(), run_id="m")
    assert store.park("m", OWNER, gate())

    manager.suspend("m")
    manager.suspend("m")

    sample = metrics.registry.get_sample_value
    labels = {"graph": RESEARCH_PIPELINE, "mode": "mission"}
    assert sample("aaestro_runs_active", labels) == 0.0
    for status in ("completed", "failed", "halted", "stopped", "waiting_human"):
        assert not sample("aaestro_runs_total", {**labels, "status": status})
    assert manager.runs["m"].status is RunStatus.WAITING_HUMAN
    # 슬롯이 돌아왔다 — 상한 1 에서 다른 run 이 들어간다
    manager.acquire(make_mission(), run_id="other")
