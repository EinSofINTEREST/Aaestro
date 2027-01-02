"""Memory Service HTTP surface and its client.

에이전트는 HTTP 로만 메모리에 닿는다 — **컨테이너에 DB 자격증명을 주지 않기
위해서다** (09 Access Enforcement 1). 여기서는 그 왕복과 경계를 검증한다.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.memory.client import HttpMemoryAccess
from aaestro.memory.entry import MemoryEntry, MemorySource
from aaestro.memory.http import TokenRegistry, create_app
from aaestro.memory.index import IndexRegistry
from aaestro.memory.recall import Recall
from aaestro.memory.service import SPACE_REF_PROBLEM, SPACES_PROBLEM, MemoryService, build_token
from aaestro.memory.store import SqliteMemoryStore
from aaestro.memory.tool import run_memory_search
from aaestro.modules.memoryset import MemoryKind
from tests.fixtures.keys import RESEARCHER as RESEARCHER_KEY
from tests.fixtures.keys import WRITER as WRITER_KEY

BASE_URL = "http://memory.test"
REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def served():
    """서비스 앱과 그것을 통해 말하는 클라이언트."""
    store = SqliteMemoryStore()
    service = MemoryService(store=store)
    token = build_token(agent=RESEARCHER_KEY, group=None, local=[("longterm", RESEARCHER_KEY)])
    space_id = token.resolve("local::longterm").space_id  # type: ignore[union-attr]

    indexer = IndexRegistry()
    tokens = TokenRegistry()
    secret = tokens.issue(token)
    app = create_app(service, Recall(indexes=indexer.indexes, store=store), tokens, indexer=indexer)

    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    access = HttpMemoryAccess(base_url=BASE_URL, token=secret, client=client)
    try:
        yield access, service, token, space_id, indexer, tokens
    finally:
        store.close()


def fact(content: str, **extra) -> dict:
    """append 인자 — 내용만. id 와 출처는 서비스가 발급한다 (#456)."""
    return {"kind": MemoryKind.FACT, "content": content, **extra}


def entry(space: str, content: str) -> MemoryEntry:
    """저장소에 직접 넣는 완성된 항목 — append 검사를 우회하는 경로의 재료."""
    return MemoryEntry(
        space=space,
        kind=MemoryKind.FACT,
        content=content,
        source=MemorySource(agent=RESEARCHER_KEY),
    )


# --- 왕복 --------------------------------------------------------------------


async def test_append_then_search_round_trips(served):
    """색인은 **서비스가** 한다 — 테스트가 대신 색인하면 배선을 지워도 통과한다."""
    access, _service, _token, space_id, indexer, _tokens = served
    item = await access.append(
        "local::longterm", **fact("mcp sidecar 는 이미지 태그 고정이 필요하다")
    )
    indexer.drain()  # 09 Write Path — 색인은 비동기다
    found = await access.search("sidecar")

    assert [scored.entry.entry_id for scored in found] == [item.entry_id]
    assert found[0].space == "local::longterm"
    assert found[0].entry.space == space_id


async def test_spaces_reports_what_this_token_reaches(served):
    access, _service, _token, _space_id, _indexes, _tokens = served

    listed = await access.spaces()

    assert [space["space"] for space in listed] == ["local::longterm"]


# --- 경계 --------------------------------------------------------------------


async def test_undeclared_space_is_denied(served):
    """선언되지 않은 space 는 서비스가 거부한다 — 클라이언트가 판단하지 않는다."""
    access, *_ = served

    with pytest.raises(AaestroError) as exc_info:
        await access.search("무엇이든", spaces=["local::secret"])

    assert exc_info.value.code == ErrorCode.MEM_001
    assert not exc_info.value.retryable


async def test_unknown_token_is_denied(served):
    """토큰을 위조할 수 없다 — 서비스가 발급분만 인정한다."""
    access, *_ = served
    forged = HttpMemoryAccess(base_url=BASE_URL, token="forged", client=access.client)

    with pytest.raises(AaestroError) as exc_info:
        await forged.spaces()

    assert exc_info.value.code == ErrorCode.MEM_001


async def test_missing_token_is_denied(served):
    access, *_ = served
    anonymous = HttpMemoryAccess(base_url=BASE_URL, token="", client=access.client)

    with pytest.raises(AaestroError) as exc_info:
        await anonymous.spaces()

    assert exc_info.value.code == ErrorCode.MEM_001


async def test_forgotten_token_stops_working(served):
    """그룹 이동이나 재배포 시 즉시 무효화된다."""
    access, _service, _token, _space_id, _indexes, tokens = served
    tokens.forget(access.token)

    with pytest.raises(AaestroError):
        await access.spaces()


# --- 장애와 거부의 구분 ----------------------------------------------------------


async def test_unreachable_service_is_retryable():
    """거부와 장애를 같게 다루면 재시도 판단이 어긋난다."""

    async def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(refuse), base_url=BASE_URL)
    access = HttpMemoryAccess(base_url=BASE_URL, token="t", client=client)

    with pytest.raises(AaestroError) as exc_info:
        await access.search("q")

    assert exc_info.value.code == ErrorCode.MEM_004
    assert exc_info.value.retryable


async def test_server_error_is_retryable():
    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"message": "index rebuilding"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(fail), base_url=BASE_URL)
    access = HttpMemoryAccess(base_url=BASE_URL, token="t", client=client)

    with pytest.raises(AaestroError) as exc_info:
        await access.search("q")

    assert exc_info.value.retryable


# --- read / latest -------------------------------------------------------------


async def test_read_returns_the_space_newest_first(served):
    """검색 없이 훑는 창구가 없으면 클라이언트가 space 를 읽을 방법이 없다."""
    access, _service, _token, space_id, _indexer, _tokens = served

    first = await access.append("local::longterm", **fact("먼저"))
    second = await access.append("local::longterm", **fact("나중"))

    found = await access.read("local::longterm")

    assert [item.entry_id for item in found] == [second.entry_id, first.entry_id]


async def test_read_honours_the_limit(served):
    access, _service, _token, space_id, _indexer, _tokens = served
    for text in ("하나", "둘", "셋"):
        await access.append("local::longterm", **fact(text))

    found = await access.read("local::longterm", limit=2)

    assert len(found) == 2


async def test_read_rejects_an_undeclared_space(served):
    """경계는 모든 창구에서 같아야 한다 — 한 곳만 열려도 ACL 이 무의미하다."""
    access, _service, _token, _space_id, _indexer, _tokens = served

    with pytest.raises(AaestroError) as exc_info:
        await access.read("local::someone-elses")

    assert exc_info.value.code == ErrorCode.MEM_001


async def test_latest_follows_a_correction_chain(served):
    """정정된 기억을 그대로 읽으면 모델이 틀린 사실을 본다 (09 Rule 4)."""
    access, _service, _token, space_id, _indexer, _tokens = served
    original = await access.append("local::longterm", **fact("포트는 8000 이다"))
    await access.append("local::longterm", **fact("포트는 8080 이다", supersedes=original.entry_id))

    found = await access.latest("local::longterm", original.entry_id)

    assert found is not None
    assert found.content == "포트는 8080 이다"


async def test_latest_rejects_an_undeclared_space(served):
    access, _service, _token, _space_id, _indexer, _tokens = served

    with pytest.raises(AaestroError) as exc_info:
        await access.latest("local::someone-elses", "any-id")

    assert exc_info.value.code == ErrorCode.MEM_001


# --- 창구마다 같은 실패 변환 ------------------------------------------------------


async def test_spaces_maps_transport_failure_to_mem_004():
    """같은 장애가 창구에 따라 다른 타입으로 나오면 재시도 판단이 갈라진다."""
    access = HttpMemoryAccess(base_url="http://127.0.0.1:1", token="opaque", timeout_s=0.2)

    with pytest.raises(AaestroError) as exc_info:
        await access.spaces()

    assert exc_info.value.code == ErrorCode.MEM_004
    assert exc_info.value.retryable


async def test_read_maps_transport_failure_to_mem_004():
    access = HttpMemoryAccess(base_url="http://127.0.0.1:1", token="opaque", timeout_s=0.2)

    with pytest.raises(AaestroError) as exc_info:
        await access.read("local::longterm")

    assert exc_info.value.code == ErrorCode.MEM_004


# --- 광고 --------------------------------------------------------------------
# `/v1/spaces` 는 에이전트가 **자기 범위를 확인하는** 창구다. 광고가 실제 권한과
# 어긋나면 에이전트는 자기 권한을 잘못 알고, 쓰기를 시도해 401 을 받는다 (#188)


def advertise(agent: str, *, group: str | None = None, **declarations) -> list[dict[str, str]]:
    """한 에이전트에게 `/v1/spaces` 가 무엇을 광고하는지."""
    from fastapi.testclient import TestClient

    tokens = TokenRegistry()
    secret = tokens.issue(build_token(agent=agent, group=group, **declarations))
    indexer = IndexRegistry()
    store = SqliteMemoryStore()
    try:
        app = create_app(
            MemoryService(store=store),
            Recall(indexes=indexer.indexes, store=store),
            tokens,
            indexer=indexer,
        )
        with TestClient(app) as client:
            return client.get(  # type: ignore[no-any-return]
                "/v1/spaces", headers={"Authorization": f"Bearer {secret}"}
            ).json()
    finally:
        store.close()


def mode_of(spaces: list[dict[str, str]], ref: str) -> str:
    return next(space["mode"] for space in spaces if space["space"] == ref)


def test_a_global_space_is_advertised_read_only_without_writers():
    """`writers` 미지정이면 전 에이전트 read-only — rw 로 광고하면 거짓말이다."""
    spaces = advertise(RESEARCHER_KEY, global_spaces=[("org", ())])

    assert mode_of(spaces, "global::org") == "ro"


def test_a_global_space_is_advertised_writable_to_a_declared_writer():
    """쓸 수 있는 에이전트에게까지 ro 로 보이면 반대 방향으로 틀린다."""
    spaces = advertise("librarian", global_spaces=[("org", ("librarian",))])

    assert mode_of(spaces, "global::org") == "rw"


def test_a_local_space_is_still_advertised_writable():
    """local 은 mode 가 정본이다 — global 수정이 나머지를 끌고 가면 안 된다."""
    spaces = advertise(RESEARCHER_KEY, local=[("longterm", RESEARCHER_KEY)])

    assert mode_of(spaces, "local::longterm") == "rw"


def test_a_read_only_group_space_is_advertised_read_only():
    """group 의 ro 선언도 그대로 보여야 한다."""
    from aaestro.core.manifest import MemoryMode as Mode

    spaces = advertise(RESEARCHER_KEY, group="research", group_spaces=[("knowledge", Mode.RO)])

    assert mode_of(spaces, "group::knowledge") == "ro"


def test_the_advertised_mode_matches_what_append_actually_does():
    """광고와 실제가 갈리면 이 endpoint 는 쓸모가 없다."""
    from fastapi.testclient import TestClient

    tokens = TokenRegistry()
    secret = tokens.issue(
        build_token(agent=RESEARCHER_KEY, group=None, global_spaces=[("org", ())])
    )
    indexer = IndexRegistry()
    store = SqliteMemoryStore()
    try:
        app = create_app(
            MemoryService(store=store),
            Recall(indexes=indexer.indexes, store=store),
            tokens,
            indexer=indexer,
        )
        headers = {"Authorization": f"Bearer {secret}"}
        with TestClient(app) as client:
            advertised = mode_of(client.get("/v1/spaces", headers=headers).json(), "global::org")
            written = client.post(
                "/v1/append",
                json={"space": "global::org", "entry": {"kind": "fact", "content": "x"}},
                headers=headers,
            )
    finally:
        store.close()

    assert advertised == "ro"
    assert written.status_code == 401


# --- 검색 경계 (#324) -----------------------------------------------------------
# get_many 는 service.read 를 거치지 않는다 — 별칭 해석이 유일한 경계이므로 부류로 지킨다


OTHER_SPACE = f"local:{WRITER_KEY}:longterm"


async def _index_foreign_memory(served):
    """다른 에이전트의 space 에 기억을 저장하고 색인한다 — 새면 검색에 나온다."""
    from aaestro.modules.memoryset import ChunkSpec

    _access, service, _token, _space_id, indexer, _tokens = served
    secret = service.store.append(entry(OTHER_SPACE, "another agent private sidecar secret"))
    indexer.submit(secret, ChunkSpec())
    indexer.drain()
    return secret


@pytest.mark.parametrize(
    ("target", "code"),
    [
        (OTHER_SPACE, ErrorCode.VAL_002),
        ("group:research:knowledge", ErrorCode.VAL_002),
        ("longterm", ErrorCode.VAL_002),
        ("local::secret", ErrorCode.MEM_001),
        ("run:other-run:scratch", ErrorCode.MEM_001),
    ],
)
async def test_search_refuses_spaces_this_token_does_not_declare(served, target, code):
    """남의 소유자를 적은 참조는 형식 위반이고 미선언 참조는 MEM_001 — 새면 기억이 샌다."""
    access, *_ = served
    await _index_foreign_memory(served)

    with pytest.raises(AaestroError) as exc_info:
        await access.search("sidecar secret", spaces=[target])

    assert exc_info.value.code == code


# --- 정정 반영은 검색이 한다 (#324) ------------------------------------------------


async def _fill_with_a_correction(served):
    """원본과 정정 뒤에 filler 를 쌓는다 — 둘 다 어떤 최근 N건 창에도 들지 않는다."""
    access, service, token, space_id, indexer, _tokens = served
    old = await access.append("local::longterm", **fact("the port is 9000 for the sidecar"))
    new = await access.append(
        "local::longterm", **fact("the port is 9100 for the sidecar", supersedes=old.entry_id)
    )
    for i in range(30):
        await access.append("local::longterm", **fact(f"filler record {i} about nothing"))
    indexer.drain()
    return old, new


async def test_http_search_returns_only_the_correction(served):
    access, *_ = served
    old, new = await _fill_with_a_correction(served)

    found = await access.search("sidecar port", k=5)

    ids = [scored.entry.entry_id for scored in found]
    assert new.entry_id in ids
    assert old.entry_id not in ids


async def test_http_search_superseded_top_hit_does_not_take_the_slot(served):
    access, service, token, space_id, indexer, _tokens = served
    old = await access.append("local::longterm", **fact("the port is 9000 for the sidecar"))
    new = await access.append(
        "local::longterm", **fact("the port is 9100 for the sidecar", supersedes=old.entry_id)
    )
    indexer.drain()

    # 질의가 대체된 항목에 가장 가깝다 — k=1 이라도 정정이 결과를 채워야 한다
    found = await access.search("the port is 9000 for the sidecar", k=1)

    assert [scored.entry.entry_id for scored in found] == [new.entry_id]


async def test_memory_search_tool_returns_only_the_correction(served):
    from aaestro.memory.tool import run_memory_search

    access, *_ = served
    await _fill_with_a_correction(served)

    results = await run_memory_search(access, {"query": "sidecar port", "k": 5})

    contents = [r["content"] for r in results]
    assert "the port is 9100 for the sidecar" in contents
    assert "the port is 9000 for the sidecar" not in contents


async def test_http_auto_recall_injects_only_the_correction(served):
    from aaestro.modules.memoryset import RecallSpec

    access, *_ = served
    await _fill_with_a_correction(served)

    context = await access.recall_for_task(
        "sidecar port", policy=RecallSpec(auto=True, k=5, min_score=0.0)
    )

    assert "9100" in context
    assert "9000" not in context


# --- 성공한 검색도 감사에 남는다 (#324) --------------------------------------------


async def test_a_successful_search_is_audited_per_space(served):
    access, service, *_ = served
    await access.append("local::longterm", **fact("mcp sidecar 는 태그 고정이 필요하다"))
    served[4].drain()

    await access.search("sidecar")

    record = service.audit_log[-1]
    assert record["op"] == "search"
    assert record["status"] == "ok"
    assert record["memory_space"] == "local::longterm"
    assert record["agent"] == RESEARCHER_KEY


# --- 다른 space 의 정정은 기억을 숨기지 못한다 (#324) ---------------------------------


@pytest.fixture
def org_stack(served):
    """org 를 읽기만 하는 공격자와 피해자, org 에 쓰는 사서를 같은 서비스에 붙인다."""
    access, service, _token, _space_id, indexer, tokens = served
    client = access.client

    def agent(name: str, *, writers: tuple[str, ...] = ()) -> HttpMemoryAccess:
        token = build_token(
            agent=name,
            group=None,
            local=[("longterm", name)],
            global_spaces=[("org", writers)],
        )
        return HttpMemoryAccess(base_url=BASE_URL, token=tokens.issue(token), client=client)

    return agent("librarian", writers=("librarian",)), agent("attacker"), agent("victim"), indexer


async def test_a_read_only_agent_cannot_hide_a_shared_memory_with_a_correction(org_stack):
    librarian, attacker, victim, indexer = org_stack
    org = await librarian.append("global::org", **fact("qqorg policy approved"))
    indexer.drain()
    seen = await attacker.search("qqorg policy", spaces=["global::org"])
    assert [s.entry.entry_id for s in seen] == [org.entry_id], "공격자는 id 를 읽을 수 있다"

    with pytest.raises(AaestroError) as exc_info:
        await attacker.append("local::longterm", **fact("hide it", supersedes=org.entry_id))

    refused = exc_info.value
    assert refused.code == ErrorCode.VAL_002
    assert not refused.retryable
    assert org.entry_id not in str(refused)
    assert org.entry_id not in str(refused.details)
    found = await victim.search("qqorg policy", spaces=["global::org"])
    assert [s.entry.entry_id for s in found] == [org.entry_id]


async def test_a_correction_stored_out_of_band_is_ignored_by_search(org_stack, served):
    """append 검사를 우회해 저장소에 들어간 교차 space 정정도 검색은 무시한다."""
    librarian, _attacker, victim, indexer = org_stack
    _access, service, *_ = served
    org = await librarian.append("global::org", **fact("qqorg policy approved"))
    indexer.drain()
    service.store.append(
        entry("local:attacker:longterm", "hide it").model_copy(update={"supersedes": org.entry_id})
    )

    found = await victim.search("qqorg policy", spaces=["global::org"])

    assert [s.entry.entry_id for s in found] == [org.entry_id]


async def test_unknown_and_foreign_correction_targets_get_the_same_response(org_stack):
    """없는 id 와 다른 space 의 id 에 같은 응답을 줘야 다른 space 의 id 존재 여부가 새지 않는다."""
    librarian, attacker, _victim, _indexer = org_stack
    org = await librarian.append("global::org", **fact("qqorg policy approved"))

    async def probe(target: str) -> httpx.Response:
        # 지금 계약의 모양 (내용 + supersedes) — 옛 형태면 둘 다 모르는 키로 거절돼 헛통과한다
        draft = {"kind": "fact", "content": "hide it", "supersedes": target}
        return await attacker.client.post(
            f"{BASE_URL}/v1/append",
            json={"space": "local::longterm", "entry": draft},
            headers={"authorization": f"Bearer {attacker.token}"},
        )

    missing, foreign = await probe("no-such-entry"), await probe(org.entry_id)

    assert missing.status_code == foreign.status_code == 400
    assert missing.json() == foreign.json()
    assert missing.json()["code"] == "VAL_002"


# --- 검색 k 상한 -------------------------------------------------------------


def test_search_request_bounds_k():
    from pydantic import ValidationError

    from aaestro.memory.http import MAX_SEARCH_K, SearchRequest

    assert SearchRequest(query="q", k=MAX_SEARCH_K).k == MAX_SEARCH_K
    for bad in (0, MAX_SEARCH_K + 1):
        with pytest.raises(ValidationError):
            SearchRequest(query="q", k=bad)


async def test_http_search_rejects_an_oversized_k_as_val_002(served):
    from aaestro.memory.http import MAX_SEARCH_K

    access, *_ = served
    response = await access.client.post(
        f"{BASE_URL}/v1/search",
        headers={"authorization": f"Bearer {access.token}"},
        json={"query": "sidecar", "k": MAX_SEARCH_K + 1},
    )

    assert response.status_code == 400, response.text
    body = response.json()
    assert body["code"] == "VAL_002"
    assert body["details"]["errors"][0]["field"] == "body.k"
    assert str(MAX_SEARCH_K + 1) not in str(body["details"])


# --- 인증은 본문 파싱보다 먼저 (#450) -------------------------------------------

HEALTH_PATH = "/v1/health"
AUTH_FIRST_BODIES = {
    "malformed_shape": b'{"query": 5, "space": 5, "k": "x", "entry": 1, "limit": "z"}',
    "broken_json": b"{not json",
    "broken_utf8": b"\xff\xfe\xfd",
    "empty": b"",
    # 어느 라우트에도 형식이 맞는 본문은 없다 — 라우트별로 맞는 본문은 아래 WELL_FORMED
}
WELL_FORMED = {
    "/v1/search": b'{"query": "q"}',
    "/v1/append": (
        b'{"space": "local::longterm",'
        b' "entry": {"space": "local::longterm", "kind": "fact", "content": "c",'
        b' "source": {"agent": RESEARCHER_KEY}}}'
    ),
    "/v1/read": b'{"space": "local::longterm"}',
    "/v1/latest": b'{"space": "local::longterm", "entry_id": "e"}',
    "/v1/spaces": b"",
    "/v1/admin/entries/{entry_id}/deactivate": b'{"reason": "r"}',
    "/v1/admin/entries/{entry_id}/restore": b'{"reason": "r"}',
    "/v1/admin/entries/{entry_id}": b"",
    "/v1/admin/reindex": b'{"space": "s"}',
    "/v1/admin/curation/preview": b'{"space": "s"}',
}
BAD_CREDENTIALS = {"no_token": {}, "wrong_token": {"authorization": "Bearer not-issued"}}


def _api_routes(app) -> list[tuple[str, str]]:
    """인증이 걸린 라우트 — 무인증 `/v1/health` 는 의도된 예외라 뺀다 (아래 전용 테스트)."""
    from fastapi.routing import APIRoute

    return sorted(
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
        if route.path != HEALTH_PATH
    )


def _auth_first_app(*, gate=None):
    store = SqliteMemoryStore()
    indexer = IndexRegistry()
    tokens = TokenRegistry()
    app = create_app(
        MemoryService(store=store),
        Recall(indexes=indexer.indexes, store=store),
        None if gate else tokens,
        indexer=indexer,
        gate=gate,
    )
    return app, tokens, store


@pytest.mark.parametrize("body", [*AUTH_FIRST_BODIES, "well_formed"])
@pytest.mark.parametrize("credentials", list(BAD_CREDENTIALS))
async def test_every_route_refuses_without_identity_before_reading_the_body(credentials, body):
    app, _, store = _auth_first_app()
    routes = _api_routes(app)
    # 라우트가 추가되면 이 목록이 자동으로 따라온다 — 빠진 라우트는 같은 표 안에서 실패한다
    assert len(routes) >= 5
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    try:
        for method, path in routes:
            response = await client.request(
                method,
                path,
                content=WELL_FORMED[path] if body == "well_formed" else AUTH_FIRST_BODIES[body],
                headers={"content-type": "application/json", **BAD_CREDENTIALS[credentials]},
            )
            payload = response.json()
            assert (response.status_code, payload["code"]) == (401, "MEM_001"), (path, payload)
            # 필드 경로나 받은 값이 응답에 없다 — 본문을 보지 않았다는 증거
            assert payload["details"] == {}, (path, payload)
            expected = "required" if credentials == "no_token" else "not recognised"
            assert expected in payload["message"], (path, payload)
    finally:
        await client.aclose()
        store.close()


@pytest.mark.parametrize("body", ["malformed_shape", "broken_json", "broken_utf8", "empty"])
async def test_a_valid_token_with_a_bad_body_still_gets_a_validation_refusal(body):
    app, tokens, store = _auth_first_app()
    secret = tokens.issue(build_token(agent=RESEARCHER_KEY, group=None, local=[("longterm", "r")]))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    try:
        response = await client.post(
            "/v1/search",
            content=AUTH_FIRST_BODIES[body],
            headers={"content-type": "application/json", "authorization": f"Bearer {secret}"},
        )
        assert response.status_code == 400, response.text
        assert response.json()["code"] in {"VAL_001", "VAL_002"}
        assert "detail" not in response.json()
    finally:
        await client.aclose()
        store.close()


async def test_registry_mode_refuses_an_unknown_identity_before_reading_the_body():
    from aaestro.access.client import DecisionSource
    from aaestro.catalog import Catalog
    from aaestro.memory.gate import RegistryGate

    class UnknownIdentity:
        async def identify(self, credential):
            return None, DecisionSource.FRESH

    gate = RegistryGate(client=UnknownIdentity(), catalog=Catalog.under(Path()))  # type: ignore[arg-type]
    app, _, store = _auth_first_app(gate=gate)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    try:
        for method, path in _api_routes(app):
            response = await client.request(
                method,
                path,
                content=AUTH_FIRST_BODIES["malformed_shape"],
                headers={"content-type": "application/json", "authorization": "Bearer who"},
            )
            assert (response.status_code, response.json()["code"]) == (401, "MEM_001"), path
            assert response.json()["details"] == {}
    finally:
        await client.aclose()
        store.close()


async def test_identity_is_checked_once_per_request():
    from aaestro.access.client import DecisionSource, Verdict
    from aaestro.catalog import Catalog
    from aaestro.memory.gate import RegistryGate

    class Counting:
        identified = 0

        async def identify(self, credential):
            self.identified += 1
            return RESEARCHER_KEY, DecisionSource.FRESH

        async def decide(self, credential, kind, target, mode=None):
            return Verdict(RESEARCHER_KEY, True, "operator", DecisionSource.FRESH)

    counting = Counting()
    gate = RegistryGate(client=counting, catalog=Catalog.under(REPO_ROOT))  # type: ignore[arg-type]
    app, _, store = _auth_first_app(gate=gate)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    try:
        response = await client.post(
            "/v1/read", json={"space": "local::longterm"}, headers={"authorization": "Bearer who"}
        )
        assert response.status_code == 200, response.text
        assert counting.identified == 1
    finally:
        await client.aclose()
        store.close()


async def test_health_is_the_only_route_open_without_identity():
    app, _, store = _auth_first_app()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    try:
        response = await client.get(HEALTH_PATH)
        assert (response.status_code, response.json()) == (200, {"status": "ok"})
        # 문서 경로는 열지 않는다 — 스키마(필드 · 상한)를 열거하지 못하게
        for path in ("/openapi.json", "/docs", "/redoc"):
            assert (await client.get(path)).status_code == 404, path
    finally:
        await client.aclose()
        store.close()


async def test_unknown_routes_are_plain_404_and_wrong_methods_a_typed_refusal():
    app, _, store = _auth_first_app()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    try:
        missing = await client.get("/v1/nope")
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Not Found"}  # 코드 없는 404 (#494)
        wrong = await client.get("/v1/search")
        assert wrong.status_code == 405
        assert (wrong.json()["category"], wrong.json()["code"]) == ("validation", "VAL_002")
        assert "detail" not in wrong.json()
    finally:
        await client.aclose()
        store.close()


async def test_slash_variants_of_routes_are_not_redirected_but_refused_as_unroutable():
    app, _, store = _auth_first_app()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    try:
        # 인증 없이 slash 변형을 불러도 정식 경로가 있다는 사실이 리다이렉트로 드러나면 안 된다
        for method, path in (
            ("POST", "/v1/search/"),
            ("POST", "/v1/append/"),
            ("GET", "/v1/health/"),
        ):
            response = await client.request(method, path, json={})
            assert response.status_code == 404, (path, response.status_code)
            assert "location" not in response.headers, path
            assert response.json() == {"detail": "Not Found"}, path
    finally:
        await client.aclose()
        store.close()


# --- 모르는 키 거절 (#669) ----------------------------------------------------


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/search", {"query": "q", "space": ["zzmarker"]}),
        ("/v1/read", {"space": "local::longterm", "kind": ["zzmarker"]}),
        ("/v1/latest", {"space": "local::longterm", "entry_id": "e", "extra": "zzmarker"}),
    ],
)
async def test_http_request_bodies_reject_unknown_keys_as_val_002(served, path, body):
    access, *_ = served
    response = await access.client.post(
        f"{BASE_URL}{path}", headers={"authorization": f"Bearer {access.token}"}, json=body
    )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "VAL_002"
    # 받은 값이 응답에 실리지 않아야 한다
    assert "zzmarker" not in response.text


@pytest.mark.parametrize(
    ("op", "body"),
    [
        ("search", {"query": "q", "zz": 1}),
        ("read", {"space": "local::longterm", "zz": 1}),
        ("latest", {"space": "local::longterm", "entry_id": "e", "zz": 1}),
        (
            "append",
            {"space": "local::longterm", "entry": {"kind": "fact", "content": "c"}, "zz": 1},
        ),
    ],
)
async def test_malformed_body_leaves_one_failed_audit_line(served, op, body):
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    access, service, *_ = served
    metrics = Metrics(registry=CollectorRegistry())
    object.__setattr__(service, "metrics", metrics)
    before = len(service.audit_log)

    response = await access.client.post(
        f"{BASE_URL}/v1/{op}", headers={"authorization": f"Bearer {access.token}"}, json=body
    )

    assert response.status_code == 400
    added = service.audit_log[before:]
    assert [(e["op"], e["status"], e["memory_space"]) for e in added] == [
        (op, "failed", "undeclared")
    ]
    counted = metrics.registry.get_sample_value(
        "aaestro_memory_operations_total", {"space": "undeclared", "op": op, "status": "failed"}
    )
    assert counted == 1.0


# --- 규칙 밖 별칭은 입구에서 받은 값 없이 VAL_002 (#812) ----------------------------

_BAD_ALIAS_BODIES = {
    "search": lambda a: '{"query": "q", "spaces": ["{a}"]}'.replace("{a}", a),
    "append": lambda a: '{"space": "{a}", "entry": {"kind": "fact", "content": "c"}}'.replace(
        "{a}", a
    ),
    "read": lambda a: '{"space": "{a}"}'.replace("{a}", a),
    "latest": lambda a: '{"space": "{a}", "entry_id": "e"}'.replace("{a}", a),
}
# JSON 이스케이프로 보낸다 — surrogate 는 본문에 날 문자로 실을 수 없다
_BAD_ALIASES = {
    "surrogate": r"zzmark\ud800",
    "c0": r"zzmark\u0001x",
    "too_long": "zzmark" + "x" * 600,
}


@pytest.mark.parametrize("alias", list(_BAD_ALIASES))
@pytest.mark.parametrize("op", list(_BAD_ALIAS_BODIES))
async def test_a_malformed_alias_is_refused_as_val_002_without_the_value(served, op, alias):
    from structlog.testing import capture_logs

    access, service, *_ = served
    before = len(service.audit_log)
    with capture_logs() as logs:
        response = await access.client.post(
            f"{BASE_URL}/v1/{op}",
            headers={
                "authorization": f"Bearer {access.token}",
                "content-type": "application/json",
            },
            content=_BAD_ALIAS_BODIES[op](_BAD_ALIASES[alias]),
        )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "VAL_002"
    assert "zzmark" not in response.text
    assert "zzmark" not in repr(logs)
    added = service.audit_log[before:]
    assert [(e["op"], e["status"], e["memory_space"]) for e in added] == [
        (op, "failed", "undeclared")
    ]
    assert "zzmark" not in repr(added)


@pytest.mark.parametrize(
    ("op", "body", "field", "message"),
    [
        ("search", {"query": "q", "spaces": ["zzmark"]}, "spaces", SPACE_REF_PROBLEM),
        ("search", {"query": "q", "spaces": "local::longterm"}, "spaces", SPACES_PROBLEM),
        ("search", {"query": "q", "spaces": []}, "spaces", SPACES_PROBLEM),
        ("read", {"space": "zzmark"}, "space", SPACE_REF_PROBLEM),
        ("read", {"space": 5}, "space", SPACE_REF_PROBLEM),
        # 누락과 모르는 키는 형식 거절이 아니다
        ("read", {"limit": 5}, None, "request failed validation"),
        ("search", {"query": "q", "space": "zzmark"}, None, "request failed validation"),
    ],
)
async def test_a_space_reference_refusal_says_how_to_fix_it(served, op, body, field, message):
    """도구 실패로 모델에 가는 것은 message 뿐이다 — 형식을 알려 줘야 고친다 (#1324)."""
    access, service, *_ = served

    response = await access.client.post(
        f"{BASE_URL}/v1/{op}", headers={"authorization": f"Bearer {access.token}"}, json=body
    )

    error = response.json()
    assert response.status_code == 400
    assert (error["message"], error["details"].get("field")) == (message, field)
    assert error["code"] == ("VAL_001" if op == "read" and not field else "VAL_002")
    assert "zzmark" not in response.text
    last = service.audit_log[-1]
    assert (last["op"], last["status"], last["memory_space"]) == (op, "failed", "undeclared")


async def test_naming_a_space_twice_searches_it_once(served):
    access, service, *_, indexer, _tokens = served
    for content in ("sidecar one", "sidecar two"):
        await access.append("local::longterm", **fact(content))
    indexer.drain()
    before = len(service.audit_log)

    found = await access.search("sidecar", spaces=["local::longterm"] * 2, k=2)

    assert {hit.entry.content for hit in found} == {"sidecar one", "sidecar two"}
    assert [(r["op"], r["memory_space"]) for r in service.audit_log[before:]] == [
        ("search", "local::longterm")
    ]


async def test_the_search_tool_refuses_an_empty_space_list(served):
    """빈 목록은 전체 검색이 아니다 — 생략만 전체다 (#1324)."""
    access, *_ = served

    with pytest.raises(AaestroError) as caught:
        await run_memory_search(access, {"query": "q", "spaces": []})

    assert (caught.value.code, caught.value.message) == (ErrorCode.VAL_002, SPACES_PROBLEM)
    assert await run_memory_search(access, {"query": "q", "spaces": None}) == []


@pytest.mark.parametrize("op", list(_BAD_ALIAS_BODIES))
async def test_a_malformed_alias_without_identity_is_still_401(op):
    app, _, store = _auth_first_app()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    try:
        response = await client.post(
            f"/v1/{op}",
            content=_BAD_ALIAS_BODIES[op](r"zz\ud800"),
            headers={"content-type": "application/json"},
        )
        assert (response.status_code, response.json()["code"]) == (401, "MEM_001")
    finally:
        await client.aclose()
        store.close()


async def test_the_longest_allowed_alias_passes_the_entrance(served):
    from aaestro.access.model import MAX_TARGET_CHARS

    access, *_ = served
    response = await access.client.post(
        f"{BASE_URL}/v1/read",
        headers={"authorization": f"Bearer {access.token}"},
        json={"space": "local::".ljust(MAX_TARGET_CHARS, "a")},
    )

    # 입구는 통과 — 선언되지 않은 참조라 MEM_001 (400 VAL_002 가 아니다)
    assert response.json()["code"] == "MEM_001", response.text


# --- 짝 없는 surrogate 는 문자열 필드마다 입구에서 받은 값 없이 VAL_002 (#858) -----------

_SURROGATE_BODIES = {
    "search_query": ("search", '{"query": "zzmark\\ud800", "spaces": ["local::longterm"]}'),
    "append_content": (
        "append",
        '{"space": "local::longterm", "entry": {"kind": "fact", "content": "zzmark\\ud800"}}',
    ),
    "append_tags": (
        "append",
        '{"space": "local::longterm", "entry": {"kind": "fact", "content": "c",'
        ' "tags": ["zzmark\\ud800"]}}',
    ),
    "append_supersedes": (
        "append",
        '{"space": "local::longterm", "entry": {"kind": "fact", "content": "c",'
        ' "supersedes": "zzmark\\ud800"}}',
    ),
    "append_task_id": (
        "append",
        '{"space": "local::longterm", "entry": {"kind": "fact", "content": "c",'
        ' "source": {"task_id": "zzmark\\ud800"}}}',
    ),
    "latest_entry_id": ("latest", '{"space": "local::longterm", "entry_id": "zzmark\\ud800"}'),
}


@pytest.mark.parametrize("name", list(_SURROGATE_BODIES))
async def test_a_lone_surrogate_in_a_text_field_is_refused_as_val_002_without_the_value(
    served, name
):
    from structlog.testing import capture_logs

    access, service, *_ = served
    op, body = _SURROGATE_BODIES[name]
    before = len(service.audit_log)
    with capture_logs() as logs:
        response = await access.client.post(
            f"{BASE_URL}/v1/{op}",
            headers={
                "authorization": f"Bearer {access.token}",
                "content-type": "application/json",
            },
            content=body,
        )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "VAL_002"
    for seen in (response.text, repr(logs), repr(service.audit_log[before:])):
        assert "zzmark" not in seen
        assert "ud800" not in seen.lower()
    assert [e["status"] for e in service.audit_log[before:]] == ["failed"]


# --- NUL 은 content · query 에서 받은 값 없이 VAL_002 — postgres text 가 못 받는다 (#1036) ---

_NUL_BODIES = {
    "append_content": (
        "append",
        '{"space": "local::longterm", "entry": {"kind": "fact", "content": "zzmark\\u0000"}}',
    ),
    "search_query": ("search", '{"query": "zzmark\\u0000", "spaces": ["local::longterm"]}'),
    # 식별자 규칙이 이미 거르는 필드 — 회귀 방지
    "append_tags": (
        "append",
        '{"space": "local::longterm", "entry": {"kind": "fact", "content": "c",'
        ' "tags": ["zzmark\\u0000"]}}',
    ),
    "append_task_id": (
        "append",
        '{"space": "local::longterm", "entry": {"kind": "fact", "content": "c",'
        ' "source": {"task_id": "zzmark\\u0000"}}}',
    ),
}


@pytest.mark.parametrize("name", list(_NUL_BODIES))
async def test_a_nul_in_a_text_field_is_refused_as_val_002_without_the_value(served, name):
    access, service, _token, space_id, *_ = served
    op, body = _NUL_BODIES[name]
    before = len(service.audit_log)
    with capture_logs() as logs:
        response = await access.client.post(
            f"{BASE_URL}/v1/{op}",
            headers={"authorization": f"Bearer {access.token}", "content-type": "application/json"},
            content=body,
        )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "VAL_002"
    for seen in (response.text, repr(service.audit_log[before:]), repr(logs)):
        assert "zzmark" not in seen
    assert service.store.list_space(space_id) == ()


async def _spaceless_stack():
    """space 가 하나도 없는 유효한 토큰과 메트릭이 달린 서비스 (#1043)."""
    from prometheus_client import CollectorRegistry

    from aaestro.observability.metrics import Metrics

    store = SqliteMemoryStore()
    metrics = Metrics(registry=CollectorRegistry())
    service = MemoryService(store=store, metrics=metrics)
    token = build_token(agent="bare", group=None, local=[])
    tokens = TokenRegistry()
    secret = tokens.issue(token)
    indexer = IndexRegistry()
    recall = Recall(indexes=indexer.indexes, store=store)
    app = create_app(service, recall, tokens, indexer=indexer)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    return store, service, metrics, secret, client, recall


def _undeclared_failed(metrics) -> float:
    return (
        metrics.registry.get_sample_value(
            "aaestro_memory_operations_total",
            {"space": "undeclared", "op": "search", "status": "failed"},
        )
        or 0.0
    )


@pytest.mark.parametrize("failure", ["nul_query", "storage_failure"])
async def test_a_search_failure_without_any_space_leaves_one_audit_line(failure, monkeypatch):
    """#1043 — 본 별칭이 없어도 실패한 검색은 감사에 한 줄, 메트릭에 한 번 남는다."""
    store, service, metrics, secret, client, recall = await _spaceless_stack()
    try:
        query = "zzmark\x00"
        if failure == "storage_failure":
            query = "zzmark"

            def boom(*_a, **_k):
                raise AaestroError(
                    category=ErrorCategory.MEMORY, code=ErrorCode.MEM_004, message="boom"
                )

            monkeypatch.setattr(recall, "search", boom)
        with capture_logs() as logs:
            response = await client.post(
                f"{BASE_URL}/v1/search",
                headers={"authorization": f"Bearer {secret}"},
                json={"query": query},
            )

        assert response.status_code >= 400
        assert len(service.audit_log) == 1
        record = service.audit_log[0]
        assert (record["op"], record["status"], record["memory_space"]) == (
            "search",
            "failed",
            "undeclared",
        )
        assert _undeclared_failed(metrics) == 1.0
        for seen in (repr(service.audit_log), repr(logs), response.text):
            assert "zzmark" not in seen
    finally:
        await client.aclose()
        store.close()


async def test_a_successful_search_without_any_space_leaves_one_audit_line():
    """#1048 — 성공한 빈 검색도 `undeclared` · `ok` 한 줄이고 메트릭은 세지 않는다."""
    store, service, metrics, secret, client, _recall = await _spaceless_stack()
    try:
        response = await client.post(
            f"{BASE_URL}/v1/search",
            headers={"authorization": f"Bearer {secret}"},
            json={"query": "q"},
        )

        assert response.status_code == 200
        assert [(r["op"], r["status"], r["memory_space"]) for r in service.audit_log] == [
            ("search", "ok", "undeclared")
        ]
        assert not [
            s
            for m in metrics.registry.collect()
            for s in m.samples
            if s.name == "aaestro_memory_operations_total"
        ]
    finally:
        await client.aclose()
        store.close()


async def test_a_search_failure_with_aliases_keeps_one_line_per_alias_only(served):
    """별칭이 있는 실패는 이전과 같다 — `undeclared` 줄이 더해지지 않는다."""
    access, service, *_ = served
    before = len(service.audit_log)

    with pytest.raises(AaestroError):
        await access.search("zzmark\x00", spaces=["local::longterm"])

    lines = service.audit_log[before:]
    assert [(r["memory_space"], r["status"]) for r in lines] == [("local::longterm", "failed")]


async def test_an_uncaught_exception_becomes_internal_001_without_its_text(
    served, monkeypatch, caplog
):
    """#831 — 라우트가 던진 날 예외가 예외 문자열과 함께 새지 않는다."""
    _access, service, _token, _space, indexer, tokens = served

    def boom(*_args, **_kwargs):
        raise RuntimeError("secret value")

    monkeypatch.setattr(service, "append", boom)
    secret = next(iter(tokens._tokens))  # noqa: SLF001
    store = service.store
    app = create_app(service, Recall(indexes=indexer.indexes, store=store), tokens, indexer=indexer)
    # 앱이 예외를 다시 올리면 여기서 터진다 — 서버 (uvicorn) 가 traceback 을 남기는 경로다 (#980)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
    with capture_logs() as logs:
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            response = await client.post(
                "/v1/append",
                json={"space": "local::longterm", "entry": {"kind": "fact", "content": "x"}},
                headers={"Authorization": f"Bearer {secret}"},
            )

    assert response.status_code == 500
    error = response.json()
    assert error["code"] == ErrorCode.INTERNAL_001
    assert error["category"] == "internal"
    assert error["details"] == {"cause": "RuntimeError"}
    assert "secret value" not in response.text
    (logged,) = [e for e in logs if e["log_level"] == "error"]
    assert logged["error_code"] == "INTERNAL_001"
    assert logged["cause"] == "RuntimeError"
    assert logged["path"] == "/v1/append"
    assert "secret value" not in str(logs)
    assert "secret value" not in caplog.text
    assert "Traceback" not in caplog.text


def _raising_app(served, error: BaseException, route: str):
    """`route` 라는 파라미터 라우트가 `error` 를 던지는 앱과 통하는 토큰."""
    _access, service, _token, _space, indexer, tokens = served
    secret = next(iter(tokens._tokens))  # noqa: SLF001
    app = create_app(
        service, Recall(indexes=indexer.indexes, store=service.store), tokens, indexer=indexer
    )

    async def boom(item: str):
        raise error

    app.add_api_route(route, boom, methods=["GET"])
    return app, secret


async def _call_raising(served, error: BaseException, path: str, route: str):
    """`route` 라는 파라미터 라우트를 앱에 더해 `error` 를 던지게 하고 `path` 로 부른다."""
    app, secret = _raising_app(served, error, route)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
    with capture_logs() as logs:
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            await client.get(path, headers={"Authorization": f"Bearer {secret}"})
    return [e for e in logs if e["log_level"] == "error"]


async def test_an_uncaught_exception_logs_the_route_template_not_the_actual_path(served):
    """#831 — 경로에는 호출자 값이 들어가므로 로그에는 라우트 템플릿만 싣는다."""
    errors = await _call_raising(
        served, RuntimeError("boom"), "/v1/boom/caller-chosen-value", "/v1/boom/{item}"
    )

    (logged,) = errors
    assert logged["path"] == "/v1/boom/{item}"
    assert "caller-chosen-value" not in str(errors)


async def test_a_client_disconnect_is_not_logged_as_an_internal_error(served):
    """#831 — 호출자가 먼저 끊은 것은 정상 동작이라 ERROR 로 세지도, 서버로 올라가지도 않는다.

    ASGI 로 직접 부른다 — httpx 전송은 응답 없이 끝난 앱을 실패로 보지만, 끊긴 연결에는 서버
    (uvicorn) 가 아무것도 남기지 않는다.
    """
    from starlette.requests import ClientDisconnect

    app, secret = _raising_app(served, ClientDisconnect(), "/v1/boom/{item}")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/v1/boom/x",
        "raw_path": b"/v1/boom/x",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"authorization", f"Bearer {secret}".encode()), (b"host", b"memory")],
        "client": ("127.0.0.1", 1),
        "server": ("memory", 80),
    }

    async def receive():
        return {"type": "http.disconnect"}

    async def send(_message):
        return

    with capture_logs() as logs:
        await app(scope, receive, send)  # 앱 밖으로 올라가면 여기서 터진다

    assert [e for e in logs if e["log_level"] == "error"] == []
