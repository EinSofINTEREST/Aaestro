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


def test_memory_reindex_reaches_a_space_whose_alias_has_a_slash(memory, capsys, monkeypatch):
    url, indexer = memory
    space = "local:researcher:notes/archive"
    monkeypatch.setenv("AAESTRO_MEMORY_ADMIN_TOKEN", ADMIN)

    code = main(["--json", "memory-reindex", space, "--memory-url", url])

    assert code == 1  # 시드 없는 space — 닿았다는 증거는 경로 404 가 아니라 서비스의 NF_001 이다
    body = output(capsys)
    assert body["error_code"] == "NF_001"
    assert body.get("kind") != "no_route"


@pytest.mark.parametrize("space", ["", "   ", "x" * 513, "a\x07b", "a b"])
def test_memory_reindex_refuses_a_space_id_outside_the_rule_before_sending(
    capsys, monkeypatch, space
):
    monkeypatch.setenv("AAESTRO_MEMORY_ADMIN_TOKEN", ADMIN)

    # 닿지 않는 주소 — 보냈다면 NET_001 이다
    code = main(["--json", "memory-reindex", space, "--memory-url", "http://127.0.0.1:1"])

    assert code == 1
    printed = capsys.readouterr().out
    body = json.loads(printed)
    assert (body["error_code"], body["field"]) == ("VAL_002", "space")
    assert "xxxxxxxx" not in printed


def test_memory_reindex_against_a_service_without_the_route_says_so(capsys, monkeypatch):
    from fastapi import FastAPI

    monkeypatch.setenv("AAESTRO_MEMORY_ADMIN_TOKEN", ADMIN)

    with serving(FastAPI()) as url:
        code = main(["--json", "memory-reindex", SPACE, "--memory-url", url])

    assert code == 1
    body = output(capsys)
    assert (body["error_code"], body["kind"]) == ("NF_001", "no_route")


@pytest.mark.parametrize(
    ("flag", "env"),
    [
        ("http://localhost:bad", None),
        (None, "http://localhost:bad"),
        ("localhost:8090", None),
        ("ftp://x", None),
        ("", None),
        ("http://", None),
        # userinfo 는 Bearer 를 BasicAuth 로 덮고, query · fragment 는 라우트 경로를 삼킨다
        ("http://localhost:pw@localhost:8090", None),
        ("http://localhost:8090?x=1", None),
        ("http://localhost:8090#f", None),
    ],
)
def test_memory_reindex_with_a_bad_memory_url_is_cfg_001_without_the_value(
    capsys, monkeypatch, flag, env
):
    monkeypatch.setenv("AAESTRO_MEMORY_ADMIN_TOKEN", ADMIN)
    if env is None:
        monkeypatch.delenv("AAESTRO_MEMORY_URL", raising=False)
    else:
        monkeypatch.setenv("AAESTRO_MEMORY_URL", env)
    argv = ["--json", "memory-reindex", SPACE]
    if flag is not None:
        argv += ["--memory-url", flag]

    code = main(argv)

    assert code == 1
    printed = capsys.readouterr().out
    body = json.loads(printed)
    assert (body["error_code"], body["field"]) == ("CFG_001", "memory_url")
    assert "localhost" not in printed and "ftp" not in printed


def test_a_bad_memory_url_error_carries_no_cause():
    """``InvalidURL`` 의 메시지는 URL 을 되비춘다 — 원인 체인이 남으면 traceback 으로 샌다."""
    from aaestro.core.errors import AaestroError
    from aaestro.memory.client import reindex_space

    with pytest.raises(AaestroError) as caught:
        reindex_space("http://localhost:bad", SPACE, token=ADMIN)

    assert caught.value.code == "CFG_001"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def _replying(body: bytes, media_type: str = "application/json"):
    """재인덱싱 라우트에 정해진 2xx 본문으로 답하는 대역 서비스."""
    from fastapi import FastAPI, Response

    app = FastAPI()

    @app.post("/v1/admin/reindex")
    async def reindex() -> Response:
        return Response(content=body, media_type=media_type)

    return app


@pytest.mark.parametrize(
    "body",
    [
        b'{"space": "other-space", "entries": 1}',
        b'{"space": "local:researcher:longterm", "entries": "not-a-number"}',
        b'{"space": "local:researcher:longterm", "entries": -1}',
        b'{"space": "local:researcher:longterm", "entries": true}',
        b'{"space": "local:researcher:longterm"}',
        b'["local:researcher:longterm", 1]',
        b"not-json-at-all",
    ],
)
def test_memory_reindex_refuses_a_success_body_it_cannot_read(capsys, monkeypatch, body):
    monkeypatch.setenv("AAESTRO_MEMORY_ADMIN_TOKEN", ADMIN)

    with serving(_replying(body)) as url:
        code = main(["--json", "memory-reindex", SPACE, "--memory-url", url])

    assert code == 1
    printed = capsys.readouterr().out
    assert json.loads(printed)["error_code"] == "MEM_004"
    for marker in ("other-space", "not-a-number", "not-json-at-all"):
        assert marker not in printed
