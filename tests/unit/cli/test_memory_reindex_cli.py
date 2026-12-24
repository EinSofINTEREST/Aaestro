"""CLI ``memory-reindex`` against a real Memory Service app (#1191)."""

from __future__ import annotations

import json

import pytest

from aaestro.cli.main import build_parser, main
from aaestro.memory.entry import MemoryEntry, MemorySource
from aaestro.memory.http import TokenRegistry, create_app
from aaestro.memory.index import IndexRegistry
from aaestro.memory.recall import Recall
from aaestro.memory.service import MemoryService
from aaestro.memory.store import SqliteMemoryStore
from aaestro.modules.memoryset import MemoryKind
from tests.unit.cli.test_control import serving

ADMIN = "operator-secret-for-cli-tests"  # noqa: S105 — 테스트 대역 값
SPACE = "local:researcher:longterm"


@pytest.fixture
def memory():
    store = SqliteMemoryStore()
    indexer = IndexRegistry()
    store.append(
        MemoryEntry(
            space=SPACE,
            kind=MemoryKind.FACT,
            content="the port is 9100 for the sidecar",
            source=MemorySource(agent="researcher"),
        )
    )
    app = create_app(
        MemoryService(store=store),
        Recall(indexes=indexer.indexes, store=store),
        TokenRegistry(),
        indexer=indexer,
        admin_token=ADMIN,
    )
    try:
        with serving(app) as url:
            yield url, indexer
    finally:
        store.close()


def output(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def test_memory_reindex_is_listed_in_help():
    assert "memory-reindex" in build_parser().format_help()


def test_memory_reindex_rebuilds_the_space(memory, capsys, monkeypatch):
    url, indexer = memory
    monkeypatch.setenv("AAESTRO_MEMORY_ADMIN_TOKEN", ADMIN)

    code = main(["--json", "memory-reindex", SPACE, "--memory-url", url])

    assert code == 0
    assert output(capsys) == {"space": SPACE, "entries": 1, "status": "reindexed"}
    assert len(indexer.indexes[SPACE].entry_ids) == 1


def test_memory_reindex_without_the_credential_fails_before_calling(capsys, monkeypatch):
    monkeypatch.delenv("AAESTRO_MEMORY_ADMIN_TOKEN", raising=False)

    code = main(["--json", "memory-reindex", SPACE, "--memory-url", "http://127.0.0.1:1"])

    assert code == 1
    body = output(capsys)
    assert body["error_code"] == "CFG_001"
    assert body["env"] == "AAESTRO_MEMORY_ADMIN_TOKEN"


def test_memory_reindex_to_an_unreachable_service_is_net_001(capsys, monkeypatch):
    monkeypatch.setenv("AAESTRO_MEMORY_ADMIN_TOKEN", ADMIN)

    code = main(["--json", "memory-reindex", SPACE, "--memory-url", "http://127.0.0.1:1"])

    assert code == 1
    body = output(capsys)
    assert body["error_code"] == "NET_001"
    assert "memory service is unreachable" in body["message"]
    assert ADMIN not in json.dumps(body)


@pytest.mark.parametrize(
    ("space", "token", "expected"),
    [
        (SPACE, "wrong-credential", "MEM_001"),
        ("local:nobody:nothing", ADMIN, "NF_001"),
    ],
)
def test_memory_reindex_reports_the_service_error(
    memory, capsys, monkeypatch, space, token, expected
):
    url, _indexer = memory
    monkeypatch.setenv("AAESTRO_MEMORY_ADMIN_TOKEN", token)

    code = main(["--json", "memory-reindex", space, "--memory-url", url])

    assert code == 1
    body = output(capsys)
    assert body["error_code"] == expected
    assert token not in json.dumps(body)


def test_memory_reindex_refuses_a_space_that_is_not_one_path_segment(capsys, monkeypatch):
    monkeypatch.setenv("AAESTRO_MEMORY_ADMIN_TOKEN", ADMIN)

    code = main(["--json", "memory-reindex", "a/b", "--memory-url", "http://127.0.0.1:1"])

    assert code == 1
    assert output(capsys)["error_code"] == "VAL_002"
