"""Memory Service 의 본문 상한 (#1209) — 자격 확인 뒤, 끝까지 읽기 전에 413."""

from __future__ import annotations

import httpx
import pytest

from aaestro.core.body_caps import MEMORY_BODY_MAX_BYTES
from aaestro.memory.client import HttpMemoryAccess
from aaestro.memory.http import TokenRegistry, create_app
from aaestro.memory.index import IndexRegistry
from aaestro.memory.recall import Recall
from aaestro.memory.service import MemoryService, build_token
from aaestro.memory.store import SqliteMemoryStore
from tests.fixtures.keys import RESEARCHER as RESEARCHER_KEY
from tests.unit.memory.test_admin import OPERATOR, _stack

CHUNK = b"x" * 65536
TOTAL_CHUNKS = (MEMORY_BODY_MAX_BYTES // len(CHUNK)) * 4

# 본문을 받는 라우트 전부 — 에이전트 라우트 (AdmitFirstRoute) 와 운영자 라우트 (OperatorFirstRoute)
AGENT_ROUTES = [
    ("POST", "/v1/search"),
    ("POST", "/v1/append"),
    ("POST", "/v1/read"),
    ("POST", "/v1/latest"),
]
OPERATOR_ROUTES = [
    ("POST", "/v1/admin/entries/e/deactivate"),
    ("POST", "/v1/admin/entries/e/restore"),
    ("DELETE", "/v1/admin/entries/e"),
    ("POST", "/v1/admin/reindex"),
]


@pytest.fixture
def served():
    access, store, _ = _stack()
    try:
        yield access
    finally:
        store.close()


def _headers(access, route: str) -> dict[str, str]:
    if "/admin/" in route:
        return OPERATOR
    return {"authorization": f"Bearer {access.token}"}


@pytest.mark.parametrize(("method", "route"), AGENT_ROUTES + OPERATOR_ROUTES)
async def test_declared_oversize_body_is_413_val_002(served, method, route):
    response = await served.client.request(
        method, route, content=b"x" * (MEMORY_BODY_MAX_BYTES + 1), headers=_headers(served, route)
    )

    assert response.status_code == 413
    assert response.json()["code"] == "VAL_002"
    assert response.headers["connection"] == "close"


@pytest.mark.parametrize(("method", "route"), [AGENT_ROUTES[1], OPERATOR_ROUTES[0]])
async def test_chunked_oversize_body_stops_reading(served, method, route):
    sent = 0

    async def body():
        nonlocal sent
        for _ in range(TOTAL_CHUNKS):
            sent += 1
            yield CHUNK

    response = await served.client.request(
        method, route, content=body(), headers=_headers(served, route)
    )

    assert (response.status_code, response.json()["code"]) == (413, "VAL_002")
    assert sent < TOTAL_CHUNKS


@pytest.mark.parametrize(("method", "route"), AGENT_ROUTES + OPERATOR_ROUTES)
async def test_oversize_body_without_credential_is_401_first(served, method, route):
    response = await served.client.request(
        method,
        route,
        content=b"x" * (MEMORY_BODY_MAX_BYTES + 1),
        headers={"authorization": "Bearer wrong"},
    )

    assert (response.status_code, response.json()["code"]) == (401, "MEM_001")


async def test_a_body_under_the_cap_still_works(served):
    response = await served.client.post(
        "/v1/search",
        json={"query": "q", "spaces": ["longterm"], "k": 1},
        headers=_headers(served, "/v1/search"),
    )

    assert response.status_code == 200


@pytest.mark.parametrize(
    "body", [b"x" * (MEMORY_BODY_MAX_BYTES + 1), b"\xff\xfe{}"], ids=["oversize", "bad_utf8"]
)
async def test_a_refused_body_is_audited_like_a_malformed_one(body):
    store = SqliteMemoryStore()
    indexer = IndexRegistry()
    tokens = TokenRegistry()
    secret = tokens.issue(
        build_token(agent=RESEARCHER_KEY, group=None, local=[("longterm", RESEARCHER_KEY)])
    )
    service = MemoryService(store=store)
    app = create_app(service, Recall(indexes=indexer.indexes, store=store), tokens, indexer=indexer)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://m.test")
    access = HttpMemoryAccess(base_url="http://m.test", token=secret, client=client)
    try:
        before = len(service.audit_log)
        response = await access.client.post(
            "/v1/append",
            content=body,
            headers={"authorization": f"Bearer {secret}", "content-type": "application/json"},
        )

        assert response.json()["code"] == "VAL_002"
        added = service.audit_log[before:]
        assert [(e["op"], e["status"], e["memory_space"]) for e in added] == [
            ("append", "failed", "undeclared")
        ]
    finally:
        await client.aclose()
        store.close()


@pytest.mark.parametrize(
    "body", [b"x" * (MEMORY_BODY_MAX_BYTES + 1), b"\xff\xfe{}"], ids=["oversize", "bad_utf8"]
)
async def test_a_refused_body_on_a_route_outside_the_op_vocabulary_is_not_audited(body):
    store = SqliteMemoryStore()
    indexer = IndexRegistry()
    tokens = TokenRegistry()
    secret = tokens.issue(
        build_token(agent=RESEARCHER_KEY, group=None, local=[("longterm", RESEARCHER_KEY)])
    )
    service = MemoryService(store=store)
    app = create_app(service, Recall(indexes=indexer.indexes, store=store), tokens, indexer=indexer)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://m.test")
    try:
        before = len(service.audit_log)
        response = await client.request(
            "GET",
            "/v1/spaces",
            content=body,
            headers={"authorization": f"Bearer {secret}", "content-type": "application/json"},
        )

        assert (response.status_code, len(service.audit_log) - before) == (
            413 if len(body) > MEMORY_BODY_MAX_BYTES else response.status_code,
            0,
        )
    finally:
        await client.aclose()
        store.close()
