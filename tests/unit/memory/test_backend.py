"""Memory store backend selection tests.

설정이 선언한 백엔드가 실제로 만들어지는지 검증한다 — 팩토리가 없으면
`backend: postgres` 는 문서상의 약속으로만 남는다.
"""

from __future__ import annotations

import pytest
import structlog.testing

from aaestro.config import MemoryConfig
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.memory.backend import create_store
from aaestro.memory.store import SqliteMemoryStore


def test_sqlite_backend_builds_a_sqlite_store(tmp_path):
    store = create_store(MemoryConfig(path=str(tmp_path / "memory.db")))

    try:
        assert isinstance(store, SqliteMemoryStore)
    finally:
        store.close()


def test_sqlite_backend_honours_the_configured_path(tmp_path):
    """경로가 무시되면 개발 데이터가 매번 사라진다."""
    db = tmp_path / "memory.db"

    store = create_store(MemoryConfig(path=str(db)))
    try:
        assert db.exists()
    finally:
        store.close()


def test_postgres_without_a_dsn_is_rejected_when_the_store_is_opened():
    """DSN 은 env 로 오므로 파일 검증이 아니라 저장소를 여는 시점에 확인한다."""
    with pytest.raises(AaestroError) as exc_info:
        create_store(MemoryConfig(backend="postgres"))

    assert exc_info.value.code == ErrorCode.CFG_001
    assert exc_info.value.details["env"] == "AAESTRO_MEMORY__DSN"


def test_unreachable_postgres_surfaces_as_a_config_error():
    """드라이버 예외가 그대로 새어나가면 운영자가 원인을 읽을 수 없다."""
    config = MemoryConfig(backend="postgres", dsn="postgresql://user@127.0.0.1:1/none")

    with pytest.raises(AaestroError) as exc_info:
        create_store(config)

    assert exc_info.value.category is ErrorCategory.CONFIG
    assert exc_info.value.code == ErrorCode.CFG_001


def test_default_path_is_a_file_not_in_memory():
    """기본값이 :memory: 면 기본 설정으로 띄운 서비스가 재시작마다 기억을 잃는다 (#329)."""
    assert MemoryConfig().path != ":memory:"


def test_sqlite_backend_creates_the_missing_parent_directory(tmp_path):
    db = tmp_path / "var" / "nested" / "memory.db"

    store = create_store(MemoryConfig(path=str(db)))
    try:
        assert db.exists()
    finally:
        store.close()


def test_explicit_in_memory_path_warns_on_startup():
    with structlog.testing.capture_logs() as logs:
        store = create_store(MemoryConfig(path=":memory:"))
    store.close()

    assert [e["log_level"] for e in logs if "in-memory" in e["event"]] == ["warning"]


def test_file_path_does_not_warn(tmp_path):
    with structlog.testing.capture_logs() as logs:
        store = create_store(MemoryConfig(path=str(tmp_path / "m.db")))
    store.close()

    assert not [e for e in logs if e["log_level"] == "warning"]


@pytest.mark.parametrize(
    "path",
    [
        "file::memory:?cache=shared",
        " :memory: ",
        "",
        "file:memdb1?mode=memory&cache=shared",
        "file:folder/memdb?mode=memory",
    ],
)
def test_sqlite_in_memory_spellings_warn_and_create_no_directory(path, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    with structlog.testing.capture_logs() as logs:
        store = create_store(MemoryConfig(path=path))
    store.close()

    warnings = [e for e in logs if e["log_level"] == "warning"]
    assert len(warnings) == 1
    assert list(tmp_path.iterdir()) == []


def test_file_uri_with_other_mode_is_still_a_file(tmp_path):
    from aaestro.config import is_in_memory_sqlite

    assert not is_in_memory_sqlite(f"file:{tmp_path}/foo.db?mode=ro")


def test_file_uri_path_opens_without_creating_directories(tmp_path, monkeypatch):
    (tmp_path / "a" / "b").mkdir(parents=True)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    db = tmp_path / "a" / "b" / "m.db"

    store = create_store(MemoryConfig(path=f"file:{db}?mode=rwc"))
    store.close()

    assert db.exists()
    assert list(cwd.iterdir()) == []


def test_store_opens_with_uri_interpretation_on(monkeypatch):
    """URI 해석이 꺼진 빌드에서도 판정과 연결이 같도록 uri=True 를 넘긴다."""
    import sqlite3

    seen: dict[str, object] = {}
    real = sqlite3.connect

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)

    SqliteMemoryStore(path=":memory:").close()

    assert seen.get("uri") is True
