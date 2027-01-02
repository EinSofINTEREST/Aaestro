"""Build materials — what an agent image is baked from (#264).

재료는 작업 트리가 아니라 스토어에 산다. 경로 검사는 **적재 시점**이어야 한다 — 조립
단계에서야 잡으면 임시 디렉토리 밖에 파일을 쓴 뒤가 된다.
"""

from __future__ import annotations

import multiprocessing
from typing import Any

import pytest

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.materials import (
    MAX_FILE_BYTES,
    MAX_FILES,
    InMemoryMaterialStore,
    Materials,
    SqliteMaterialStore,
    check_files,
    check_path,
)

STORES = ("memory", "sqlite")
PROCESSES = 4


@pytest.fixture(params=STORES)
def store(request, tmp_path):
    """두 구현이 같은 계약을 만족해야 한다 — 하나만 검사하면 다른 하나가 드리프트한다."""
    if request.param == "memory":
        return InMemoryMaterialStore()
    return SqliteMaterialStore(path=tmp_path / "materials.db")


# --- 경로 규칙 ----------------------------------------------------------------------


@pytest.mark.parametrize("path", ["Dockerfile", "src/agent.py", "src/pkg/mod.py"])
def test_layout_paths_are_accepted(path):
    assert check_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "../escape.py",
        "src/../../escape.py",
        "/etc/passwd",
        "src/./agent.py",
        "C:\\win.py",
        "manifest.yaml",  # 선언은 재료가 아니다 — 빌드가 카탈로그에서 해석한다
        "modules/promptsets/x.yaml",
        "src",  # 디렉토리만으로는 파일이 아니다
        "",
        " Dockerfile",
    ],
)
def test_paths_outside_the_build_context_are_refused(path):
    """컨텍스트를 벗어나는 경로를 받아 두면 조립이 임시 디렉토리 밖에 파일을 쓴다."""
    with pytest.raises(AaestroError) as exc_info:
        check_path(path)

    assert exc_info.value.code == ErrorCode.VAL_002


def test_a_file_that_is_too_large_is_refused():
    with pytest.raises(AaestroError) as exc_info:
        check_files({"src/big.py": "x" * (MAX_FILE_BYTES + 1)})

    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details["limit"] == MAX_FILE_BYTES


def test_too_many_files_are_refused():
    with pytest.raises(AaestroError) as exc_info:
        check_files({f"src/m{i}.py": "" for i in range(MAX_FILES + 1)})

    assert exc_info.value.code == ErrorCode.VAL_002


def test_an_empty_set_is_refused():
    """빈 묶음은 버전을 잠그므로 저장 전에 거절한다."""
    with pytest.raises(AaestroError) as exc_info:
        check_files({})
    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.details == {}


def test_non_text_content_is_refused():
    with pytest.raises(AaestroError) as exc_info:
        check_files({"src/agent.py": b"bytes"})  # type: ignore[dict-item]

    assert exc_info.value.code == ErrorCode.VAL_002


# --- 스토어 계약 --------------------------------------------------------------------


def test_what_goes_in_comes_back(store):
    store.put(Materials(agent="custom", version="0.1.0", files={"src/agent.py": "MARK = 1"}))

    found = store.get("custom", "0.1.0")

    assert found is not None
    assert dict(found.files) == {"src/agent.py": "MARK = 1"}
    assert found.updated_at


def test_versions_are_separate(store):
    store.put(Materials(agent="custom", version="0.1.0", files={"src/a.py": "old"}))
    store.put(Materials(agent="custom", version="0.2.0", files={"src/a.py": "new"}))

    assert store.get("custom", "0.1.0").files["src/a.py"] == "old"
    assert list(store.versions("custom")) == ["0.1.0", "0.2.0"]


def test_an_unknown_agent_has_nothing(store):
    assert store.get("nobody", "0.1.0") is None
    assert list(store.versions("nobody")) == []


def test_delete_reports_whether_anything_was_there(store):
    store.put(Materials(agent="custom", version="0.1.0", files={}))

    assert store.delete("custom", "0.1.0") is True
    assert store.delete("custom", "0.1.0") is False
    assert store.get("custom", "0.1.0") is None


def test_create_only_writes_when_the_version_is_absent(store):
    """불변성의 근거 — 이미 있는 버전은 덮지 않고 False (#798)."""
    first = Materials(agent="custom", version="0.1.0", files={"src/a.py": "ONE"})

    assert store.create(first) is True
    assert (
        store.create(Materials(agent="custom", version="0.1.0", files={"src/a.py": "TWO"})) is False
    )
    assert dict(store.get("custom", "0.1.0").files) == {"src/a.py": "ONE"}
    assert store.get("custom", "0.1.0").updated_at


def test_create_on_a_broken_connection_raises_stor_003(tmp_path):
    store = SqliteMaterialStore(path=tmp_path / "materials.db")
    store.get("custom", "0.1.0")  # 연결을 연다
    store._conn.close()  # 닫힌 연결의 execute 는 sqlite3.ProgrammingError (sqlite3.Error)

    with pytest.raises(AaestroError) as exc_info:
        store.create(Materials(agent="custom", version="0.1.0", files={}))

    assert exc_info.value.code == ErrorCode.STOR_003
    assert exc_info.value.details == {"agent": "custom", "version": "0.1.0"}


def _create(path: str, start: Any, results: Any, content: str) -> None:
    store = SqliteMaterialStore(path=path)
    start.wait()
    results.put(
        store.create(Materials(agent="custom", version="0.1.0", files={"src/a.py": content}))
    )


def test_separate_processes_creating_the_same_version_only_one_wins(tmp_path):
    """같은 파일을 여는 프로세스 사이에도 원자적이다 — 확인과 쓰기가 INSERT 하나다 (#798)."""
    path = str(tmp_path / "materials.db")
    # 스키마를 먼저 — 프로세스마다의 CREATE 가 겹치지 않게
    SqliteMaterialStore(path=path).get("x", "0")
    ctx = multiprocessing.get_context("spawn")
    start, results = ctx.Barrier(PROCESSES), ctx.Queue()
    procs = [
        ctx.Process(target=_create, args=(path, start, results, f"V{i}")) for i in range(PROCESSES)
    ]
    try:
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=60)
    finally:
        # 걸린 자식이 테스트 뒤에 남지 않게
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=5)

    assert [proc.exitcode for proc in procs] == [0] * PROCESSES
    assert sorted(results.get(timeout=5) for _ in procs) == [False] * (PROCESSES - 1) + [True]


def test_the_sqlite_store_survives_a_reopen(tmp_path):
    """프로세스를 넘겨야 빌드가 저작과 다른 시점에 일어날 수 있다 (#265)."""
    path = tmp_path / "materials.db"
    SqliteMaterialStore(path=path).put(
        Materials(agent="custom", version="0.1.0", files={"Dockerfile": "FROM base"})
    )

    reopened = SqliteMaterialStore(path=path)

    assert reopened.get("custom", "0.1.0").dockerfile == "FROM base"


def test_the_dockerfile_is_named_when_present(store):
    store.put(Materials(agent="custom", version="0.1.0", files={"src/a.py": ""}))

    assert store.get("custom", "0.1.0").dockerfile is None


def test_a_rejected_path_is_reported_bounded_and_printable():
    """재료 경로는 요청 본문의 키다 — 다른 키 출력과 같이 길이 · 문자를 정제해 싣는다 (#386)."""
    with pytest.raises(AaestroError) as long_info:
        check_path("/" + "k" * 10_000)
    with pytest.raises(AaestroError) as control_info:
        check_path("/bad\x1b[31mpath\x07")

    assert long_info.value.details["path"] == "/" + "k" * 63 + "…"
    assert control_info.value.details["path"] == "/bad?[31mpath?"


def test_path_at_the_length_limit_passes_and_one_more_is_refused():
    from aaestro.materials import MAX_PATH_CHARS, check_path

    at = "src/" + "a" * (MAX_PATH_CHARS - 4)
    assert check_path(at) == at

    with pytest.raises(AaestroError) as err:
        check_path(at + "a")

    assert err.value.code == ErrorCode.VAL_002
    assert len(err.value.details["path"]) <= 65  # 63자 + 줄임표


# --- sqlite 실패는 모든 공개 메서드에서 STOR_003 이고 잠금류만 재시도 가능 (#850) ----------------

_SAMPLE = Materials(agent="custom", version="0.1.0", files={"Dockerfile": "FROM base"})
_SQLITE_CALLS = {
    "put": lambda s: s.put(_SAMPLE),
    "create": lambda s: s.create(_SAMPLE),
    "get": lambda s: s.get("custom", "0.1.0"),
    "versions": lambda s: s.versions("custom"),
    "delete": lambda s: s.delete("custom", "0.1.0"),
}


def _opened_material_store(tmp_path):
    path = tmp_path / "materials.db"
    opened = SqliteMaterialStore(path=path)
    opened.versions("custom")  # 스키마를 만들고 연결을 연다
    return opened, path


def test_sqlite_methods_on_a_locked_database_raise_retryable_stor_003(tmp_path):
    from tests.fixtures.sqlite_faults import check_locked_is_retryable

    opened, path = _opened_material_store(tmp_path)

    check_locked_is_retryable(opened, opened._conn, path, _SQLITE_CALLS)


def test_sqlite_methods_on_a_broken_schema_raise_permanent_stor_003(tmp_path):
    from tests.fixtures.sqlite_faults import check_broken_is_permanent, drop_tables

    opened, path = _opened_material_store(tmp_path)
    drop_tables(path, ("materials",))

    check_broken_is_permanent(opened, _SQLITE_CALLS)


def test_a_lock_while_opening_is_retryable_and_leaves_no_half_opened_connection(
    tmp_path, monkeypatch
):
    import sqlite3

    path = tmp_path / "materials.db"
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: real_connect(*a, **{**kw, "timeout": 0})
    )
    opened = SqliteMaterialStore(path=path)
    try:
        with pytest.raises(AaestroError) as caught:
            opened.versions("custom")
    finally:
        holder.rollback()
        holder.close()

    assert isinstance(caught.value.__cause__, sqlite3.OperationalError)
    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, True)
    assert opened._conn is None
    assert opened.versions("custom") == []


@pytest.mark.parametrize(
    "bad",
    ["{not json", "[1]", "5", '"x"', "null", '{"a": 1}'],
    ids=["json", "list", "int", "str", "null", "value"],
)
def test_a_corrupted_row_reads_as_permanent_stor_003(tmp_path, bad):
    import sqlite3

    opened, path = _opened_material_store(tmp_path)
    opened.put(_SAMPLE)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE materials SET files = ?", (bad,))

    with pytest.raises(AaestroError) as caught:
        opened.get("custom", "0.1.0")

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, False)
    assert isinstance(caught.value.__cause__, ValueError)


def test_deeply_nested_json_in_a_materials_row_is_permanent_stor_003(tmp_path):
    import sqlite3

    opened, path = _opened_material_store(tmp_path)
    opened.put(_SAMPLE)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE materials SET files = ?", ("[" * 100_000,))

    with pytest.raises(AaestroError) as caught:
        opened.get("custom", "0.1.0")

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, False)
    assert isinstance(caught.value.__cause__, RecursionError)
