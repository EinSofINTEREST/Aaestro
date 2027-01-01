"""Control plane body guard — duplicate JSON keys and the size cap (#667)."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import structlog

from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.core.body_caps import CONTROL_PLANE_BODY_MAX_BYTES, DELIVER_BODY_MAX_BYTES
from aaestro.materials import MAX_FILE_BYTES, MAX_FILES, MAX_PATH_CHARS
from aaestro.orchestrator import bodies
from aaestro.orchestrator.bodies import MATERIALS_BODY_LIMIT
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures import body_cap
from tests.fixtures.access import STEWARD, access_workspace

TOKEN = "control-token"
AUTH = {"authorization": f"Bearer {TOKEN}"}
JSON = {"content-type": "application/json"}
STEER = "/v1/runs/x/steer"
LIMIT = CONTROL_PLANE_BODY_MAX_BYTES
QUARTER = b"a" * (LIMIT // 4)


@pytest.fixture
async def api():
    app = create_app(InMemoryRunStore(), token=TOKEN)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        yield client


def assert_too_large(answer) -> None:
    assert (answer.status_code, answer.json()["error"]["code"]) == (413, "VAL_002")
    assert answer.headers["connection"] == "close"


def padded(size: int) -> bytes:
    """정확히 ``size`` 바이트인 JSON 객체."""
    head, tail = b'{"text": "', b'"}'
    return head + b"a" * (size - len(head) - len(tail)) + tail


@pytest.mark.parametrize(
    ("body", "key"),
    [
        pytest.param(b'{"text": "SECRET1", "text": "SECRET2"}', "text", id="top"),
        pytest.param(b'{"a": {"b": 1, "b": 2}}', "b", id="nested"),
        pytest.param(b'{"a": [1, {"k": 1, "k": 2}]}', "k", id="in-array"),
        pytest.param(b'{"a": {"b": 1, "b": 2}, "a": {"c": 1}}', "b", id="overwritten-inner"),
    ],
)
async def test_duplicate_key_is_val_002_with_the_key_but_no_value(api, body, key):
    response = await api.post(STEER, content=body, headers={**JSON, **AUTH})

    error = response.json()["error"]
    assert (response.status_code, error["code"]) == (400, "VAL_002")
    assert error["details"] == {"key": key}
    assert "SECRET" not in response.text


async def test_unique_keys_still_reach_the_route(api):
    response = await api.post(STEER, json={"text": "go"}, headers=AUTH)

    assert response.status_code != 413
    assert "duplicate" not in response.text


async def test_body_at_the_limit_passes_and_one_more_byte_is_413(api):
    at = await api.post(
        STEER, content=padded(CONTROL_PLANE_BODY_MAX_BYTES), headers={**JSON, **AUTH}
    )
    over = await api.post(
        STEER, content=padded(CONTROL_PLANE_BODY_MAX_BYTES + 1), headers={**JSON, **AUTH}
    )

    assert at.status_code != 413
    assert over.status_code == 413
    assert over.json()["error"]["code"] == "VAL_002"


@pytest.mark.parametrize("path", [STEER, "/v1/runs/x/cancel"])
@pytest.mark.parametrize(
    ("declared", "count", "expected"),
    [
        (LIMIT * 3 // 2, 6, 6),  # 읽어 버린 뒤 거절한다
        (LIMIT * 2 + 1, 9, 0),  # 한도를 넘는 선언 — 한 바이트도 읽지 않는다
        (None, 6, 6),
        (None, 12, 9),  # 한도를 넘긴 청크에서 멈춘다
    ],
)
async def test_an_oversized_body_is_drained_within_the_ceiling(path, declared, count, expected):
    app = create_app(InMemoryRunStore(), token=TOKEN)

    answer, read = await body_cap.call(
        app, path, [QUARTER] * count, headers=AUTH, declared=declared
    )

    assert_too_large(answer)
    assert (read.chunks, read.size) == (expected, expected * len(QUARTER))


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("path", [STEER, "/v1/runs/x/cancel"])
async def test_a_real_client_receives_the_413(monkeypatch, path, chunked):
    monkeypatch.setattr(bodies, "CONTROL_PLANE_BODY_MAX_BYTES", body_cap.SOCKET_LIMIT)
    app = create_app(InMemoryRunStore(), token=TOKEN)

    for answer in await body_cap.refused_over_a_socket(app, path, chunked=chunked, headers=AUTH):
        assert_too_large(answer)


@pytest.mark.parametrize("declared", [LIMIT * 3 // 2, None])
@pytest.mark.parametrize("path", [STEER, "/v1/runs/x/cancel"])
async def test_without_a_token_a_huge_body_is_401_and_unread(path, declared):
    app = create_app(InMemoryRunStore(), token=TOKEN)

    answer, read = await body_cap.call(app, path, [QUARTER] * 6, declared=declared)

    assert (answer.status_code, read.calls) == (401, 0)


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("PUT", bodies.MATERIALS_ROUTE, MATERIALS_BODY_LIMIT),
        ("GET", bodies.MATERIALS_ROUTE, LIMIT),
        ("POST", bodies.DELIVER_ROUTE, DELIVER_BODY_MAX_BYTES),
        ("POST", "/v1/runs", LIMIT),
    ],
)
def test_the_limit_follows_the_matched_route(method, path, expected):
    assert bodies.body_limit({"method": method, "route": SimpleNamespace(path=path)}) == expected


async def test_enforcer_route_is_guarded_after_its_credential(tmp_path):
    """access 의 강제 지점 라우트는 자기 라우터로 자격을 본다 — 거기도 가드가 걸린다."""
    registry = AccessRegistry(
        store=InMemoryAccessStore(),
        catalog=Catalog.under(access_workspace(tmp_path)),
        stewards=frozenset({STEWARD}),
    )
    app = create_app(
        InMemoryRunStore(),
        catalog=registry.catalog,
        token=TOKEN,
        access=registry,
        enforcer_token="e",
    )
    path, headers = "/v1/access/decisions", {**JSON, "authorization": "Bearer e"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cp") as c:
        dup = await c.post(path, content=b'{"a": 1, "a": 2}', headers=headers)
        big = await c.post(path, content=padded(CONTROL_PLANE_BODY_MAX_BYTES + 1), headers=headers)
        anon = await c.post(path, content=padded(CONTROL_PLANE_BODY_MAX_BYTES + 1), headers=JSON)

    assert (dup.status_code, big.status_code, anon.status_code) == (400, 413, 401)


def test_materials_cap_fits_the_worst_case_escaped_legal_upload():
    """제어 문자는 JSON 에서 문자당 6 바이트 (``\\u0000``) — 합법 최대 업로드가 상한 안이다."""
    assert MATERIALS_BODY_LIMIT >= MAX_FILES * (6 * MAX_FILE_BYTES + 12 * MAX_PATH_CHARS)


async def test_a_huge_content_length_is_413_not_a_crash(api):
    response = await api.post(
        STEER, content=b"{}", headers={**JSON, **AUTH, "content-length": "9" * 5000}
    )

    assert response.status_code == 413


async def test_a_content_length_with_leading_zeros_is_read_by_value(api):
    response = await api.post(
        STEER, content=b"{}", headers={**JSON, **AUTH, "content-length": "0" * 20 + "2"}
    )

    assert response.status_code != 413


async def test_deeply_nested_body_is_400_not_500(api):
    body = b"[" * 10_000 + b"]" * 10_000

    response = await api.post(STEER, content=body, headers={**JSON, **AUTH})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VAL_002"


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("\\ud800", id="lone-surrogate"),
        pytest.param("\\u001b[31m\\u0007", id="control-chars"),
        pytest.param("k" * 5000, id="very-long"),
    ],
)
async def test_a_duplicate_key_with_an_odd_name_still_answers_valid_json(api, key):
    body = f'{{"{key}": 1, "{key}": 2}}'.encode()

    response = await api.post(STEER, content=body, headers={**JSON, **AUTH})

    assert response.status_code == 400
    shown = response.json()["error"]["details"]["key"]  # 응답 본문이 UTF-8 JSON 으로 읽힌다
    assert len(shown) <= 65
    assert shown.isprintable()


async def test_a_client_that_disconnects_mid_body_is_400_not_500():
    app = create_app(InMemoryRunStore(), token=TOKEN)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "path": STEER,
        "raw_path": STEER.encode(),
        "query_string": b"",
        "client": ("x", 1),
        "server": ("x", 80),
        "scheme": "http",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"authorization", f"Bearer {TOKEN}".encode()),
        ],
    }
    messages = iter(
        [{"type": "http.request", "body": b"{", "more_body": True}, {"type": "http.disconnect"}]
    )
    sent = []

    async def receive():
        return next(messages)

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)

    assert next(m["status"] for m in sent if m["type"] == "http.response.start") == 400


def _nested(depth: int) -> bytes:
    return b'{"a":' * depth + b"1" + b"}" * depth


@pytest.mark.parametrize(
    ("body", "status", "secret"),
    [
        pytest.param(
            b'{"SECRETKEY": "SECRET1", "SECRETKEY": "SECRET2"}', 400, "SECRET", id="duplicate"
        ),
        pytest.param(_nested(100_000), 400, "SECRET", id="nested"),
        pytest.param(b"x" * (CONTROL_PLANE_BODY_MAX_BYTES + 1), 413, "xxxx", id="too-large"),
        pytest.param(
            b'{"text": "SECRET\\xff"}'.replace(b"\\xff", b"\xff"), 400, "SECRET", id="utf8"
        ),
    ],
)
async def test_an_early_refused_steer_leaves_exactly_one_audit_line(api, body, status, secret):
    """라우트에 닿기 전 거절도 감사 줄이 하나 — 받은 값 없이 사유만 (02 Steering 7)."""
    with structlog.testing.capture_logs() as logs:
        response = await api.post(STEER, content=body, headers={**JSON, **AUTH})

    assert response.status_code == status
    refused = [e for e in logs if e["event"] == "run steer refused"]
    assert len(refused) == 1
    assert refused[0]["error_code"] == "VAL_002" and refused[0]["reason"]
    assert not {"run_id", "steered_by", "details"} & refused[0].keys()
    assert secret not in str(logs) and "SECRETKEY" not in str(logs)


async def test_an_early_refusal_of_another_route_logs_no_steer_audit(api):
    with structlog.testing.capture_logs() as logs:
        await api.post("/v1/runs/x/resume", content=b'{"a": 1, "a": 2}', headers={**JSON, **AUTH})

    assert [e for e in logs if e["event"] == "run steer refused"] == []


@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_a_wrong_method_on_the_steer_path_logs_no_audit(api, method):
    with structlog.testing.capture_logs() as logs:
        response = await api.request(method, STEER, headers=AUTH)

    assert response.status_code == 405
    assert [e for e in logs if e["event"] == "run steer refused"] == []
