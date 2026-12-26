"""Cross-process run registry tests.

``RunHandle`` 은 구동 프로세스의 메모리에만 있다 — 이 저장소가 그 격차를
메운다 (#102). 핵심 검증은 **서로 다른 store 인스턴스**가 같은 run 을 본다는
것이다: 한 인스턴스 안에서만 확인하면 프로세스 경계를 넘는지 알 수 없다.
"""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.run import RunManager, RunStatus, ServiceRunner
from aaestro.orchestrator.runstore import (
    LIVE_STATUSES,
    Gate,
    GateDecision,
    InheritedSpace,
    InMemoryRunStore,
    RunRecord,
    SqliteRunStore,
    participation,
)
from tests.fixtures.keys import FEED_MONITOR, PLANNER, RESEARCH_PIPELINE, RESEARCHER
from tests.fixtures.topologies import make_mission, make_service

GRAPH = RESEARCH_PIPELINE
SERVICE_GRAPH = FEED_MONITOR


def record(run_id: str = "run-1", **overrides) -> RunRecord:
    base = {
        "run_id": run_id,
        "graph": GRAPH,
        "mode": "mission",
        "status": "running",
    }
    return RunRecord(**{**base, **overrides})


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    """두 구현이 같은 계약을 지키는지 — 하나만 검증하면 갈라진다."""
    if request.param == "memory":
        yield InMemoryRunStore()
        return
    opened = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        yield opened
    finally:
        opened.close()


# --- 저장소 계약 ----------------------------------------------------------------


def test_a_stored_run_can_be_read_back(store):
    store.upsert(record())

    found = store.get("run-1")

    assert found is not None
    assert found.graph == GRAPH
    assert found.status == "running"


def test_an_unknown_run_reads_as_none(store):
    assert store.get("never-existed") is None


def test_upsert_updates_rather_than_duplicating(store):
    store.upsert(record())
    store.upsert(record(status="halted", iteration=7))

    found = store.get("run-1")

    assert found is not None
    assert found.status == "halted"
    assert found.iteration == 7
    assert len(store.list()) == 1


def test_listing_can_be_narrowed_by_mode(store):
    """mission 과 service 는 슬롯 풀이 다르다 — 목록도 갈라져야 한다."""
    store.upsert(record("run-m", mode="mission"))
    store.upsert(record("run-s", mode="service"))

    assert [r.run_id for r in store.list(mode="service")] == ["run-s"]
    assert [r.run_id for r in store.list(mode="mission")] == ["run-m"]
    assert len(store.list()) == 2


def test_waiting_returns_only_runs_waiting_for_a_human(store):
    """게이트 만료 훑기 (#1004) 는 대기 중인 기록만 읽는다 — 끝난 run 은 읽지 않는다."""
    store.upsert(record("run-w", status="waiting_human"))
    for status in ("running", "draining", "completed", "failed", "stopped", "halted"):
        store.upsert(record(f"run-{status}", status=status))

    assert [r.run_id for r in store.waiting()] == ["run-w"]


def test_drain_can_be_requested_on_a_stored_run(store):
    store.upsert(record())

    assert store.request_drain("run-1") is True
    found = store.get("run-1")
    assert found is not None
    assert found.drain is True


def test_draining_an_unknown_run_reports_failure(store):
    """조용히 성공하면 호출자가 요청이 전달됐다고 오해한다."""
    assert store.request_drain("never-existed") is False


def test_a_progress_update_does_not_erase_a_drain_request(store):
    """구동 프로세스의 갱신이 요청을 지우면 그 요청은 영원히 전달되지 않는다."""
    store.upsert(record())
    store.request_drain("run-1")

    store.upsert(record(status="running", iteration=3))

    found = store.get("run-1")
    assert found is not None
    assert found.drain is True


# --- 프로세스 경계 --------------------------------------------------------------


def test_model_overrides_are_read_back(store):
    overrides = {"researcher": {"name": "claude-haiku-4-5", "fallbacks": []}}
    store.upsert(record(model_overrides=overrides))

    assert store.get("run-1").model_overrides == overrides


def test_a_handle_update_does_not_erase_the_model_overrides(store):
    """슬롯 · iteration 갱신은 핸들만 안다 — 그 갱신이 지우면 resume 이 다른 모델로 돈다."""
    overrides = {"researcher": {"name": "claude-haiku-4-5"}}
    store.upsert(record(model_overrides=overrides))

    store.upsert(record(status="failed"))

    assert store.get("run-1").status == "failed"
    assert store.get("run-1").model_overrides == overrides


def test_the_deployment_is_kept_once_set_and_an_old_empty_one_is_filled(store):
    """#476 — 핸들만 아는 갱신 (빈 배포) 이 지우지 않고, 옛 기록의 빈 값만 채운다."""
    store.upsert(record())
    store.upsert(record(deployment_id="dep-a"))
    store.upsert(record(status="failed"))
    store.upsert(record(status="failed", deployment_id="dep-b"))

    assert store.get("run-1").deployment_id == "dep-a"


def test_the_sqlite_store_opens_a_database_from_before_model_overrides(tmp_path):
    """#358 이전 DB 에는 컬럼이 없다 — 열 때 더해야 기동이 죽지 않는다 (#254 와 같은 사정)."""
    import sqlite3

    path = tmp_path / "runs.db"
    with sqlite3.connect(path) as old:
        old.execute(
            "CREATE TABLE runs (run_id TEXT PRIMARY KEY, graph TEXT NOT NULL, "
            "mode TEXT NOT NULL, status TEXT NOT NULL, iteration INTEGER NOT NULL DEFAULT 0, "
            "failure_streak INTEGER NOT NULL DEFAULT 0, drain INTEGER NOT NULL DEFAULT 0, "
            "updated_at TEXT NOT NULL)"
        )
        old.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?)",
            ("run-old", GRAPH, "mission", "failed", 0, 0, 0, "t"),
        )

    store = SqliteRunStore(path=path)
    try:
        assert store.get("run-old").model_overrides == {}
        store.upsert(record("run-old", model_overrides={"planner": {"name": "m"}}))
        assert store.get("run-old").model_overrides == {"planner": {"name": "m"}}
        assert store.get("run-old").deployment_id == ""
    finally:
        store.close()


# --- fork 출처 (#365) ------------------------------------------------------------

FORKED = {"run_id": "run-src", "checkpoint": "ckpt-1"}


def test_the_fork_origin_round_trips(store):
    assert store.create(record(forked_from=FORKED))

    assert dict(store.get("run-1").forked_from) == FORKED
    assert [dict(found.forked_from) for found in store.list()] == [FORKED]


def test_the_fork_origin_is_fixed_at_the_first_record(store):
    store.create(record(forked_from=FORKED))

    # 구동 중의 진행 기록은 출처를 싣지 않는다 — 지우거나 바꾸지 않아야 한다
    store.upsert(record(iteration=3))
    store.upsert(record(forked_from={"run_id": "other", "checkpoint": "x"}))

    assert dict(store.get("run-1").forked_from) == FORKED


def test_a_run_that_was_not_forked_has_no_origin(store):
    store.upsert(record())

    assert dict(store.get("run-1").forked_from) == {}


def test_the_sqlite_store_opens_a_database_from_before_forks(tmp_path):
    path = tmp_path / "runs.db"
    SqliteRunStore(path=path).close()
    with sqlite3.connect(path) as old:
        old.execute(
            "INSERT INTO runs (run_id, graph, mode, status, updated_at) VALUES "
            "('run-old', 'g', 'mission', 'failed', 't')"
        )
        old.execute("ALTER TABLE runs DROP COLUMN forked_from")

    store = SqliteRunStore(path=path)
    try:
        assert dict(store.get("run-old").forked_from) == {}
    finally:
        store.close()


# --- 시작 그래프 버전 (#975) ------------------------------------------------------


def test_the_graph_version_is_fixed_at_the_first_record(store):
    store.create(record(graph_version="1.0.0"))

    # 핸들만 아는 갱신 (빈 값) 도, 다른 버전을 실은 갱신도 시작 버전을 바꾸지 않는다
    store.upsert(record(iteration=3))
    store.upsert(record(graph_version="2.0.0"))

    assert store.get("run-1").graph_version == "1.0.0"
    assert [found.graph_version for found in store.list()] == ["1.0.0"]


def test_the_sqlite_store_opens_a_database_from_before_graph_versions(tmp_path):
    path = tmp_path / "runs.db"
    SqliteRunStore(path=path).close()
    with sqlite3.connect(path) as old:
        old.execute(
            "INSERT INTO runs (run_id, graph, mode, status, updated_at) VALUES "
            "('run-old', 'g', 'mission', 'failed', 't')"
        )
        old.execute("ALTER TABLE runs DROP COLUMN graph_version")

    store = SqliteRunStore(path=path)
    try:
        assert store.get("run-old").graph_version == ""
    finally:
        store.close()


# --- 제출 주체 (#1080) -----------------------------------------------------------


def test_a_record_defaults_to_the_operator_as_its_submitter(store):
    store.create(record())

    assert store.get("run-1").submitted_by == "operator"


def test_the_submitter_is_fixed_at_the_first_record(store):
    """채널이 낸 run 의 범위 근거다 — 갱신 · 재개가 바꾸면 운영자 run 이 채널에 열린다."""
    store.create(record(submitted_by="channel", status="completed"))

    store.upsert(record(status="completed", submitted_by="operator"))
    assert store.reopen("run-1", "me", 100.0, now=1.0)
    store.upsert(record(owner="me", lease_until=100.0, iteration=2))

    assert store.get("run-1").submitted_by == "channel"
    assert [found.submitted_by for found in store.list()] == ["channel"]


def test_an_operator_record_is_not_turned_into_a_channel_one(store):
    store.create(record())

    store.upsert(record(submitted_by="channel"))

    assert store.get("run-1").submitted_by == "operator"


def test_the_sqlite_store_reads_a_database_from_before_submitters_as_operator(tmp_path):
    path = tmp_path / "runs.db"
    SqliteRunStore(path=path).close()
    with sqlite3.connect(path) as old:
        old.execute(
            "INSERT INTO runs (run_id, graph, mode, status, updated_at) VALUES "
            "('run-old', 'g', 'mission', 'failed', 't')"
        )
        old.execute("ALTER TABLE runs DROP COLUMN submitted_by")

    store = SqliteRunStore(path=path)
    try:
        assert store.get("run-old").submitted_by == "operator"
    finally:
        store.close()


# --- 세션 (#1163) ---------------------------------------------------------------


def test_upsert_session_id_changed_or_emptied_keeps_the_first_value(store):
    """세션 큐의 근거다 — 갱신 · 재개가 바꾸거나 지우면 run 이 다른 세션을 잡고 놓는다."""
    store.create(record(session_id="sess-1", status="completed"))

    store.upsert(record(status="completed", session_id="sess-2"))
    store.upsert(record(status="completed"))
    assert store.reopen("run-1", "me", 100.0, now=1.0)
    store.upsert(record(owner="me", lease_until=100.0, iteration=2, session_id=""))

    assert store.get("run-1").session_id == "sess-1"
    assert [found.session_id for found in store.list()] == ["sess-1"]


def test_upsert_session_id_on_a_record_without_one_stays_empty(store):
    store.create(record())

    store.upsert(record(session_id="sess-1"))

    assert store.get("run-1").session_id == ""


def test_sqlite_session_id_survives_reopening_the_file(tmp_path):
    path = tmp_path / "runs.db"
    first = SqliteRunStore(path=path)
    first.create(record(session_id="sess-1"))
    first.close()

    store = SqliteRunStore(path=path)
    try:
        store.upsert(record(session_id="sess-2"))
        assert store.get("run-1").session_id == "sess-1"
    finally:
        store.close()


def test_sqlite_database_from_before_sessions_reads_an_empty_session_id(tmp_path):
    path = tmp_path / "runs.db"
    SqliteRunStore(path=path).close()
    with sqlite3.connect(path) as old:
        old.execute(
            "INSERT INTO runs (run_id, graph, mode, status, updated_at) VALUES "
            "('run-old', 'g', 'mission', 'failed', 't')"
        )
        old.execute("ALTER TABLE runs DROP COLUMN session_id")

    store = SqliteRunStore(path=path)
    try:
        assert store.get("run-old").session_id == ""
    finally:
        store.close()


# --- fork 의 run space 상속 (#365) ----------------------------------------------


def inherited_row(run_id: str = "run-1", alias: str = "scratch") -> InheritedSpace:
    return InheritedSpace(run_id, f"origin.{alias}", "run-src", alias, f"run:run-src:{alias}")


def test_create_stores_the_record_with_its_inherited_rows(store):
    assert store.create(record(), inherited=[inherited_row()])

    assert store.get("run-1") is not None
    assert store.inherited("run-1") == (inherited_row(),)


def test_a_create_that_loses_on_the_id_writes_no_rows(store):
    store.create(record())

    assert not store.create(record(), inherited=[inherited_row()])
    assert store.inherited("run-1") == ()


def test_upsert_leaves_the_inherited_rows_alone(store):
    store.create(record(), inherited=[inherited_row()])

    store.upsert(record(iteration=2))

    assert store.inherited("run-1") == (inherited_row(),)


def test_inheritors_finds_the_forks_of_a_space(store):
    store.create(record("run-1"), inherited=[inherited_row("run-1")])
    store.create(record("run-2"), inherited=[inherited_row("run-2"), inherited_row("run-2", "b")])
    store.create(record("run-3"))

    assert sorted(store.inheritors("run:run-src:scratch")) == ["run-1", "run-2"]
    assert store.inheritors("run:run-src:b") == ("run-2",)
    assert store.inheritors("run:other:scratch") == ()


def test_a_read_only_store_over_a_database_without_the_table_inherits_nothing(tmp_path):
    path = tmp_path / "runs.db"
    SqliteRunStore(path=path).close()
    with sqlite3.connect(path) as old:
        old.execute("DROP TABLE inherited_spaces")

    store = SqliteRunStore(path=path, read_only=True)
    try:
        assert store.inherited("run-1") == ()
        assert store.inheritors("run:run-src:scratch") == ()
    finally:
        store.close()


@pytest.mark.parametrize(
    ("read", "column"),
    [
        *[("inherited", c) for c in ("alias", "origin_run", "origin_alias", "space_id")],
        # inheritors 는 run_id 만 읽는다
        ("inheritors", "run_id"),
    ],
)
def test_a_malformed_inherited_row_reads_as_permanent_stor_003(tmp_path, read, column):
    store = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        store.create(record(), inherited=[inherited_row()])
        store._conn.execute(  # noqa: SLF001
            f"UPDATE inherited_spaces SET {column} = ?",  # noqa: S608
            (b"x",),
        )

        with pytest.raises(AaestroError) as caught:
            if read == "inherited":
                store.inherited("run-1")
            else:
                store.inheritors("run:run-src:scratch")
    finally:
        store.close()

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, False)
    assert isinstance(caught.value.__cause__, ValueError)


def test_a_failed_inherited_row_insert_rolls_back_the_record(tmp_path):
    store = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        # 같은 (run, alias) 두 행 — 두 번째 INSERT 가 기본 키로 실패한다
        with pytest.raises(AaestroError) as caught:
            store.create(record(), inherited=[inherited_row(), inherited_row()])

        assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, False)
        assert isinstance(caught.value.__cause__, sqlite3.IntegrityError)
        assert store.get("run-1") is None
        assert store.inherited("run-1") == ()
    finally:
        store.close()


def test_another_process_sees_the_inherited_rows(tmp_path):
    path = tmp_path / "runs.db"
    writer = SqliteRunStore(path=path)
    reader = SqliteRunStore(path=path, read_only=True)
    try:
        writer.create(record(), inherited=[inherited_row()])
        assert reader.inheritors("run:run-src:scratch") == ("run-1",)
    finally:
        writer.close()
        reader.close()


# --- run 참여 스냅샷 (#608) -------------------------------------------------------


SNAPSHOT = {"memory_spaces": {"scratch": "memorysets/run-scratch@0.2.0"}, "agents": ("planner",)}


def test_the_participation_snapshot_is_read_back(store):
    store.upsert(record(**SNAPSHOT))

    found = store.get("run-1")

    assert found.memory_spaces == SNAPSHOT["memory_spaces"]
    assert found.agents == SNAPSHOT["agents"]


@pytest.mark.parametrize("later", [{}, {"memory_spaces": {"other": "memorysets/x@1.0.0"}}])
def test_the_snapshot_is_fixed_at_the_first_record(store, later):
    """run space 는 run 이 시작할 때의 그래프가 정한다 — 뒤의 갱신이 지우거나 바꾸지 않는다."""
    store.upsert(record(**SNAPSHOT))
    store.upsert(record(status="completed", **later))

    found = store.get("run-1")

    assert found.status == "completed"
    assert found.memory_spaces == SNAPSHOT["memory_spaces"]
    assert found.agents == SNAPSHOT["agents"]


def test_the_sqlite_store_opens_a_database_from_before_the_snapshot(tmp_path):
    """#608 이전 run 은 빈 스냅샷 — run space 가 없다. 뒤의 갱신이 채우지도 않는다."""
    path = tmp_path / "runs.db"
    with sqlite3.connect(path) as old:
        old.execute(
            "CREATE TABLE runs (run_id TEXT PRIMARY KEY, graph TEXT NOT NULL, "
            "mode TEXT NOT NULL, status TEXT NOT NULL, iteration INTEGER NOT NULL DEFAULT 0, "
            "failure_streak INTEGER NOT NULL DEFAULT 0, drain INTEGER NOT NULL DEFAULT 0, "
            "updated_at TEXT NOT NULL, model_overrides TEXT NOT NULL DEFAULT '{}')"
        )
        old.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?)",
            ("run-old", GRAPH, "mission", "running", 0, 0, 0, "t", "{}"),
        )

    store = SqliteRunStore(path=path)
    try:
        assert store.get("run-old").memory_spaces == {}
        assert store.get("run-old").agents == ()
        store.upsert(record("run-old", **SNAPSHOT))
        assert store.get("run-old").memory_spaces == {}
    finally:
        store.close()


def test_liveness_moves_on_start_and_end_but_not_on_progress(store):
    store.upsert(record("run-1"))
    started = store.liveness()
    store.upsert(record("run-1", iteration=4))
    progressed = store.liveness()
    store.upsert(record("run-1", status="completed"))
    ended = store.liveness()

    assert started == (1, 0)
    assert progressed == started
    assert ended == (1, 1)


def test_liveness_moves_across_an_end_resume_end_round_trip(store):
    """끝 → 재개 → 끝 뒤의 상태는 처음 끝과 같다 — 그래도 값이 달라야 rw 캐시가 버려진다."""
    store.upsert(record("run-1"))
    store.upsert(record("run-1", status="completed"))
    ended = store.liveness()
    store.upsert(record("run-1", status="running"))
    store.upsert(record("run-1", status="completed"))

    assert store.liveness() != ended
    assert store.get("run-1").transitions == 3


def test_the_snapshot_cannot_be_widened_from_outside(store):
    """넘긴 dict 를 바꾸거나 읽어 간 값을 바꿔 run space 를 늘리지 못한다."""
    spaces = {"scratch": "memorysets/run-scratch@0.2.0"}
    store.upsert(record(memory_spaces=spaces, agents=("planner",)))
    spaces["smuggled"] = "memorysets/x@1.0.0"

    found = store.get("run-1")
    with pytest.raises(TypeError):
        found.memory_spaces["smuggled"] = "memorysets/x@1.0.0"  # type: ignore[index]

    assert dict(store.get("run-1").memory_spaces) == {"scratch": "memorysets/run-scratch@0.2.0"}


def test_two_processes_migrating_the_same_old_database_both_open(tmp_path):
    """늦게 ALTER 한 쪽이 duplicate column 으로 기동에 실패하면 안 된다 — 경합을 결정적으로 재현."""
    from aaestro.orchestrator import runstore

    path = tmp_path / "runs.db"
    with sqlite3.connect(path) as old:
        old.execute(
            "CREATE TABLE runs (run_id TEXT PRIMARY KEY, graph TEXT NOT NULL, "
            "mode TEXT NOT NULL, status TEXT NOT NULL, iteration INTEGER NOT NULL DEFAULT 0, "
            "failure_streak INTEGER NOT NULL DEFAULT 0, drain INTEGER NOT NULL DEFAULT 0, "
            "updated_at TEXT NOT NULL)"
        )

    class RacedConnection:
        """ALTER 직전마다 다른 연결이 같은 컬럼을 먼저 더한다."""

        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def execute(self, sql: str, *args):
            if sql.startswith("ALTER TABLE"):
                with sqlite3.connect(path) as other:
                    other.execute(sql)
            return self._conn.execute(sql, *args)

    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        runstore._migrate(RacedConnection(conn))  # type: ignore[arg-type]  # noqa: SLF001
        assert set(runstore._ADDED_COLUMNS) <= runstore._columns(conn)  # noqa: SLF001
    finally:
        conn.close()

    store = SqliteRunStore(path=path)
    try:
        store.upsert(record())
        assert store.get("run-1") is not None
    finally:
        store.close()


def test_another_process_sees_a_run_end_in_liveness(tmp_path):
    """CLI 가 구동한 run 의 종료도 레지스트리가 알아야 한다 — 쓰는 연결과 읽는 연결이 다르다."""
    path = tmp_path / "runs.db"
    writer, reader = SqliteRunStore(path=path), SqliteRunStore(path=path)
    try:
        writer.upsert(record())
        before = reader.liveness()
        writer.upsert(record(status="halted"))
        assert reader.liveness() != before
    finally:
        writer.close()
        reader.close()


def test_live_statuses_are_the_slot_holding_run_statuses():
    """runstore 는 enum 을 import 하지 못해 문자열로 둔다 — 두 집합이 갈라지면 판정이 틀린다."""
    assert {str(RunStatus.RUNNING), str(RunStatus.DRAINING)} == LIVE_STATUSES


def test_participation_takes_run_spaces_and_node_agents():
    topology = make_mission(memory={"spaces": [{"ref": "memorysets/run-scratch@0.2.0", "as": "s"}]})

    assert participation(topology) == {
        "memory_spaces": {"s": "memorysets/run-scratch@0.2.0"},
        "agents": (PLANNER, RESEARCHER),
        "graph_version": topology.metadata.version,
    }


def test_another_process_sees_the_run(tmp_path):
    """#123 완료 조건 — 별개의 연결이 같은 run 을 본다."""
    path = tmp_path / "runs.db"
    writer = SqliteRunStore(path=path)
    reader = SqliteRunStore(path=path)
    try:
        writer.upsert(record(status="running"))

        found = reader.get("run-1")

        assert found is not None
        assert found.graph == GRAPH
    finally:
        writer.close()
        reader.close()


def test_a_drain_requested_elsewhere_is_visible_here(tmp_path):
    """다른 프로세스가 남긴 요청을 구동 프로세스가 읽을 수 있어야 한다."""
    path = tmp_path / "runs.db"
    driver = SqliteRunStore(path=path)
    operator = SqliteRunStore(path=path)
    try:
        driver.upsert(record(mode="service"))

        assert operator.request_drain("run-1") is True

        seen = driver.get("run-1")
        assert seen is not None
        assert seen.drain is True
    finally:
        driver.close()
        operator.close()


# --- RunManager 배선 -------------------------------------------------------------


def test_acquiring_a_run_publishes_it(store):
    """저장소에 남지 않으면 다른 프로세스가 그 run 을 알 수 없다."""
    manager = RunManager(store=store)

    handle = manager.acquire(make_mission())

    found = store.get(handle.run_id)
    assert found is not None
    assert found.graph == GRAPH
    assert found.mode == "mission"


def test_releasing_a_run_publishes_its_final_status(store):
    manager = RunManager(store=store)
    handle = manager.acquire(make_mission())

    manager.release(handle.run_id, RunStatus.COMPLETED)

    found = store.get(handle.run_id)
    assert found is not None
    assert found.status == "completed"


def test_a_manager_without_a_store_still_works():
    """저장소 미주입이 기존 배선을 깨뜨리면 안 된다."""
    manager = RunManager()

    handle = manager.acquire(make_mission())
    manager.release(handle.run_id, RunStatus.COMPLETED)

    assert manager.store is None
    assert handle.status is RunStatus.COMPLETED


# --- 실제 정지 -----------------------------------------------------------------


class EchoRuntime:
    """노드를 빈 출력으로 완료시키는 runtime 대역."""

    async def invoke(self, node, task):
        from aaestro.core.agent import TaskResult

        return TaskResult.completed(task, output={})


async def _no_wait(_seconds: float) -> None:
    return None


async def test_a_service_run_stops_when_another_process_asks(tmp_path):
    """#123 완료 조건 — 요청이 실제로 루프를 멈춰야 한다.

    저장소에 플래그만 남고 루프가 계속 돌면 drain 은 이름뿐이다.
    """
    from aaestro.orchestrator.builder import build_graph

    path = tmp_path / "runs.db"
    driver = SqliteRunStore(path=path)
    operator = SqliteRunStore(path=path)
    try:
        topology = make_service()
        manager = RunManager(store=driver)
        handle = manager.acquire(topology)
        runner = ServiceRunner(
            topology, build_graph(topology, EchoRuntime()), sleep=_no_wait, store=driver
        )

        # 다른 프로세스가 요청을 남긴다 — run 이 돌기 전에
        assert operator.request_drain(handle.run_id) is True

        await runner.run(handle, {"feeds": []}, max_iterations=50)

        assert handle.status is RunStatus.STOPPED
        assert handle.iteration == 0  # 요청을 즉시 읽어 한 회차도 돌지 않는다
    finally:
        driver.close()
        operator.close()


async def test_iteration_progress_is_visible_to_another_process(tmp_path):
    """진행이 보이지 않으면 운영자가 stalled 인지 도는 중인지 구분할 수 없다."""
    from aaestro.orchestrator.builder import build_graph

    path = tmp_path / "runs.db"
    driver = SqliteRunStore(path=path)
    watcher = SqliteRunStore(path=path)
    try:
        topology = make_service()
        manager = RunManager(store=driver)
        handle = manager.acquire(topology)
        runner = ServiceRunner(
            topology,
            build_graph(topology, EchoRuntime()),
            sleep=_no_wait,
            store=driver,
            # 기록의 소유자로 써야 저장소가 받는다 (#662)
            lease=manager.lease,
        )

        await runner.run(handle, {"feeds": []}, max_iterations=3)

        seen = watcher.get(handle.run_id)
        assert seen is not None
        assert seen.iteration == 3
    finally:
        driver.close()
        watcher.close()


async def test_a_service_run_without_a_store_is_unaffected(tmp_path):
    """저장소 미주입 시 기존 동작 그대로여야 한다."""
    from aaestro.orchestrator.builder import build_graph

    topology = make_service()
    handle = RunManager().acquire(topology)
    runner = ServiceRunner(topology, build_graph(topology, EchoRuntime()), sleep=_no_wait)

    await runner.run(handle, {"feeds": []}, max_iterations=2)

    assert handle.iteration == 2


class _BrokenConnection:
    """닫을 때 sqlite 오류를 내는 연결 — close() 의 변환을 확인한다."""

    def close(self) -> None:
        raise sqlite3.OperationalError("disk I/O error")


def _close_with_broken_connection(store: SqliteRunStore) -> None:
    store._conn.close()  # noqa: SLF001
    store._conn = _BrokenConnection()  # type: ignore[assignment]  # noqa: SLF001
    store.close()


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.upsert(record()),
        lambda s: s.get("run-1"),
        lambda s: s.list(),
        lambda s: s.list(mode="mission"),
        lambda s: s.request_drain("run-1"),
        lambda s: s.liveness(),
        lambda s: s.inherited("run-1"),
        lambda s: s.inheritors("run:run-src:scratch"),
        _close_with_broken_connection,
    ],
    ids=[
        "upsert",
        "get",
        "list",
        "list-by-mode",
        "request_drain",
        "liveness",
        "inherited",
        "inheritors",
        "close",
    ],
)
def test_sqlite_methods_convert_database_errors_to_stor_003(tmp_path, call):
    """모든 공개 메서드가 같은 boundary 변환을 한다 — 호출자는 sqlite 예외 타입을 몰라도 된다."""
    store = SqliteRunStore(path=tmp_path / "runs.db")
    if call is not _close_with_broken_connection:
        store.close()

    with pytest.raises(AaestroError) as caught:
        call(store)

    assert caught.value.code == ErrorCode.STOR_003
    assert caught.value.category is ErrorCategory.STORAGE
    assert isinstance(caught.value.__cause__, sqlite3.Error)


@pytest.mark.parametrize(
    "read", [lambda s: s.get("run-1"), lambda s: s.list()], ids=["get", "list"]
)
def test_a_corrupted_row_reads_as_stor_003(tmp_path, read):
    store = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        store.upsert(record())
        store._conn.execute("UPDATE runs SET model_overrides = '{not json'")  # noqa: SLF001

        with pytest.raises(AaestroError) as caught:
            read(store)
    finally:
        store.close()

    assert caught.value.code == ErrorCode.STOR_003
    assert isinstance(caught.value.__cause__, ValueError)


def test_read_only_store_does_not_create_a_missing_file(tmp_path):
    from aaestro.orchestrator.runstore import SqliteRunStore

    missing = tmp_path / "runs.db"
    with pytest.raises(AaestroError):
        SqliteRunStore(path=missing, read_only=True)

    assert not missing.exists()


# --- 잠금류만 재시도 가능, 나머지 sqlite 실패는 영구 (#850) -------------------------------------

_RUN_STORE_CALLS = {
    "upsert": lambda s: s.upsert(record()),
    "create": lambda s: s.create(record("run-2")),
    "claim": lambda s: s.claim("run-1", "owner", 10.0, now=1.0),
    "reopen": lambda s: s.reopen("run-1", "owner", 10.0, now=1.0),
    "renew": lambda s: s.renew("run-1", "owner", 10.0),
    "release": lambda s: s.release("run-1", "owner", 10.0),
    "get": lambda s: s.get("run-1"),
    "list": lambda s: s.list(),
    "list-by-mode": lambda s: s.list(mode="mission"),
    "request_drain": lambda s: s.request_drain("run-1"),
    "liveness": lambda s: s.liveness(),
    "inherited": lambda s: s.inherited("run-1"),
    "inheritors": lambda s: s.inheritors("run:run-src:scratch"),
}


def test_sqlite_methods_on_a_locked_database_raise_retryable_stor_003(tmp_path):
    from tests.fixtures.sqlite_faults import check_locked_is_retryable

    path = tmp_path / "runs.db"
    store = SqliteRunStore(path=path)
    try:
        check_locked_is_retryable(store, store._conn, path, _RUN_STORE_CALLS)  # noqa: SLF001
    finally:
        store.close()


def test_sqlite_methods_on_a_broken_schema_raise_permanent_stor_003(tmp_path):
    from tests.fixtures.sqlite_faults import check_broken_is_permanent, drop_tables

    path = tmp_path / "runs.db"
    store = SqliteRunStore(path=path)
    drop_tables(path, ("runs", "inherited_spaces"))
    try:
        check_broken_is_permanent(store, _RUN_STORE_CALLS)
    finally:
        store.close()


# --- 손상 행의 모양은 열마다 거른다 — 부류 전체가 STOR_003 · 영구 (#850) -----------------------

_MALFORMED_RUN_COLUMNS = [
    *[
        (c, b"x")
        for c in (
            "graph",
            "mode",
            "status",
            "updated_at",
            "owner",
            "nonce",
            "deployment_id",
        )
    ],
    *[
        (c, "abc")
        for c in (
            "iteration",
            "failure_streak",
            "drain",
            "transitions",
            "lease_until",
            "epoch",
            "origin_iteration",
            "origin_attempt",
        )
    ],
    ("model_overrides", "[]"),
    ("model_overrides", '{"n": 1}'),
    ("model_overrides", b"{}"),
    ("memory_spaces", "[]"),
    ("memory_spaces", '{"a": 1}'),
    ("memory_spaces", "{x"),
    ("agents", "{}"),
    ("agents", "[1]"),
    ("agents", '[["w"]]'),
    ("agents", "5"),
    ("forked_from", "[]"),
    ("forked_from", '{"run_id": 1}'),
    ("forked_from", "{x"),
    ("forked_from", b"{}"),
]


@pytest.mark.parametrize(("column", "bad"), _MALFORMED_RUN_COLUMNS)
@pytest.mark.parametrize(
    "read", [lambda s: s.get("run-1"), lambda s: s.list()], ids=["get", "list"]
)
def test_a_malformed_run_column_reads_as_permanent_stor_003(tmp_path, read, column, bad):
    store = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        store.upsert(record())
        store._conn.execute(f"UPDATE runs SET {column} = ?", (bad,))  # noqa: SLF001, S608

        with pytest.raises(AaestroError) as caught:
            read(store)
    finally:
        store.close()

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, False)
    assert isinstance(caught.value.__cause__, ValueError | TypeError)


@pytest.mark.parametrize(
    ("column", "good"),
    [
        ("model_overrides", "{}"),
        ("model_overrides", '{"n0": {"name": "m"}}'),
        ("memory_spaces", "{}"),
        ("agents", "[]"),
        ("lease_until", 0),
        ("lease_until", 12.5),
        ("owner", ""),
        ("origin_iteration", -1),
        ("forked_from", "{}"),
        ("graph_version", ""),
    ],
)
def test_boundary_run_rows_still_read(tmp_path, column, good):
    store = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        store.upsert(record())
        store._conn.execute(f"UPDATE runs SET {column} = ?", (good,))  # noqa: SLF001, S608

        assert store.get("run-1") is not None
        assert len(store.list()) == 1
    finally:
        store.close()


def test_a_malformed_run_id_reads_as_permanent_stor_003_in_list(tmp_path):
    store = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        store.upsert(record())
        store._conn.execute("UPDATE runs SET run_id = ?", (b"x",))  # noqa: SLF001

        with pytest.raises(AaestroError) as caught:
            store.list()
    finally:
        store.close()

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, False)


@pytest.mark.parametrize("column", ["model_overrides", "memory_spaces", "agents"])
@pytest.mark.parametrize(
    "read", [lambda s: s.get("run-1"), lambda s: s.list()], ids=["get", "list"]
)
def test_deeply_nested_json_in_a_run_row_is_permanent_stor_003(tmp_path, read, column):
    """깊은 중첩은 RecursionError — RuntimeError 라 ValueError · TypeError 만 받으면 샌다."""
    store = SqliteRunStore(path=tmp_path / "runs.db")
    try:
        store.upsert(record())
        store._conn.execute(  # noqa: SLF001
            f"UPDATE runs SET {column} = ?",  # noqa: S608
            ("[" * 100_000,),
        )

        with pytest.raises(AaestroError) as caught:
            read(store)
    finally:
        store.close()

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, False)
    assert isinstance(caught.value.__cause__, RecursionError)


# --- 메모리 저장소의 스레드 안전 (#996) ------------------------------------------


HANG_GUARD_S = 10.0
"""둘째 worker 가 끝내 오지 않을 때만 닿는 상한 — 닿으면 테스트가 실패한다."""


class Rendezvous:
    """첫 worker 가 확인을 읽은 뒤, 둘째가 확인을 읽었거나 잠금 앞에 섰다는 신호를 기다린다.

    잠금이 없으면 둘째도 같은 낡은 확인을 읽어 둘 다 쓴다. 잠금이 있으면 둘째는 잠금 앞에서 신호를
    내고 기다린다. 어느 쪽 신호도 없으면 실패한다 — 둘째가 늦게 와 첫째가 이미 쓴 뒤에 읽어 잠금
    없이도 통과하는 일이 없게.
    """

    def __init__(self) -> None:
        self._count = threading.Lock()
        self._reads = 0
        self.second_here = threading.Event()

    def read(self) -> None:
        with self._count:
            self._reads += 1
            first = self._reads == 1
        if not first:
            self.second_here.set()
        elif not self.second_here.wait(HANG_GUARD_S):
            raise AssertionError("the second worker never reached the check or the lock")

    def guard(self, lock):
        """저장소의 잠금을 감싼다 — 다른 worker 가 쥐고 있어 기다리게 되면 신호를 낸다."""
        rendezvous = self

        class Contended:
            def __enter__(self):
                if not lock.acquire(blocking=False):
                    rendezvous.second_here.set()
                    lock.acquire()
                return self

            def __exit__(self, *exc):
                lock.release()

        return Contended()


class MeetBeforeWrite(dict):
    """확인 (``get`` · ``in``) 을 읽은 **뒤에** `Rendezvous` 에서 만난다.

    앞에서 만나면 먼저 깬 쪽이 쓰고 나서야 둘째가 읽는다.
    """

    def __init__(self, data: dict, rendezvous: Rendezvous) -> None:
        super().__init__(data)
        self.rendezvous = rendezvous

    def get(self, key, default=None):
        found = super().get(key, default)
        self.rendezvous.read()
        return found

    def __contains__(self, key) -> bool:
        found = super().__contains__(key)
        self.rendezvous.read()
        return found


def meeting(holder, table: str, data: dict | None = None) -> None:
    """``holder`` 의 표 ``table`` 과 잠금 ``_lock`` 을 같은 `Rendezvous` 로 계측한다."""
    rendezvous = Rendezvous()
    current = getattr(holder, table) if data is None else data
    setattr(holder, table, MeetBeforeWrite(current, rendezvous))
    holder._lock = rendezvous.guard(holder._lock)  # noqa: SLF001


def both_at_once(call) -> list:
    """RunService 가 저장소를 worker 스레드에서 부른다 — 두 요청이 겹친 것과 같다."""
    with ThreadPoolExecutor(2) as pool:
        return [f.result() for f in [pool.submit(call) for _ in range(2)]]


def test_two_threads_reopening_the_memory_store_take_the_run_once():
    store = InMemoryRunStore()
    store.upsert(record(status="failed"))
    meeting(store, "_records")

    taken = both_at_once(lambda: store.reopen("run-1", "me", 100.0, now=1.0))

    assert sorted(taken) == [False, True]


def test_two_threads_deciding_the_memory_store_gate_win_once():
    store = InMemoryRunStore()
    store.upsert(record())
    store.park("run-1", "", Gate("g1", "writer", "before", 1, 0.0))
    meeting(store, "_records")
    decision = GateDecision(verdict="approve", decided_by="alice", decided_at=1.0)

    won = both_at_once(lambda: store.decide("run-1", "g1", decision, owner="me", lease_until=9.0))

    assert sorted(won) == [False, True]
    assert len(store.decisions("run-1")) == 1


def test_two_threads_creating_the_same_memory_run_create_it_once():
    store = InMemoryRunStore()
    meeting(store, "_records", {})

    created = both_at_once(lambda: store.create(record()))

    assert sorted(created) == [False, True]
