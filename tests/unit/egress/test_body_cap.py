"""이그레스 프록시의 본문 상한 (#1243) — 자격 확인 뒤, 끝까지 읽기 전에 413."""

from __future__ import annotations

import json

import httpx
import pytest

from aaestro.access.model import ResourceKind
from aaestro.egress import mcp, providers
from aaestro.egress.providers import (
    ANTHROPIC_ENDPOINTS,
    DECISION_ENDPOINTS,
    EGRESS_ERROR_CODE_HEADER,
    Upstream,
    create_provider_app,
)
from tests.unit.egress.test_mcp import PUBLIC, Identities, Server, termination, tool_call

LIMIT = 200
CREDENTIAL = "cred-researcher"
SURFACES = ["/anthropic/v1/messages", "/decision/jev/v1/systemone", "/mcp/corp"]
# 아래 fixture 가 덮기 전의 선언 값
DECLARED = (getattr(providers, "MAX_BODY_BYTES", None), getattr(mcp, "MAX_BODY_BYTES", None))


@pytest.fixture(autouse=True)
def small_limit(monkeypatch):
    for module in (providers, mcp):
        monkeypatch.setattr(module, "MAX_BODY_BYTES", LIMIT, raising=False)


@pytest.fixture
def upstream():
    return Server()


@pytest.fixture
def app(tmp_path, upstream):
    registry = Identities()
    registry.allowed |= {"anthropic", "jev"}

    async def resolver(host, port):
        return [PUBLIC]

    return create_provider_app(
        registry,
        {
            "anthropic": Upstream(
                base_url="https://api.example",
                target="anthropic",
                api_key="k",
                endpoints=ANTHROPIC_ENDPOINTS,
            )
        },
        decision_upstreams={
            "jev": Upstream(
                base_url="https://jev.example",
                target="jev",
                api_key="k",
                endpoints=DECISION_ENDPOINTS["jev"],
                resource=ResourceKind.DECISION,
            )
        },
        http=httpx.AsyncClient(transport=httpx.MockTransport(upstream.handle)),
        resolver=resolver,
        routers=[termination(tmp_path, registry, upstream).router()],
    )


async def call(app, path, chunks, *, declared=None, credential=CREDENTIAL, disconnect_after=None):
    """ASGI 로 직접 부른다 — 읽어 간 청크 수를 센다."""
    headers = [(b"content-type", b"application/json")]
    if declared is not None:
        headers.append((b"content-length", str(declared).encode()))
    if credential:
        headers.append((b"authorization", f"Bearer {credential}".encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("test", 1),
        "server": ("test", 80),
        "scheme": "http",
        "root_path": "",
    }
    pending = list(chunks)
    read = 0
    sent = []

    async def receive():
        nonlocal read
        if disconnect_after is not None and read >= disconnect_after:
            return {"type": "http.disconnect"}
        read += 1
        return {"type": "http.request", "body": pending.pop(0), "more_body": bool(pending)}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    answer = httpx.Response(start["status"], headers=start["headers"], content=body)
    return answer, read


def sized(size: int) -> bytes:
    # JSON 뒤의 공백은 유효하다 — 세 창구 모두에 통하는 본문
    return json.dumps(tool_call("search")).encode().ljust(size)


def assert_too_large(answer: httpx.Response) -> None:
    assert answer.status_code == 413
    assert answer.json()["error"]["code"] == "VAL_002"
    assert answer.headers["connection"] == "close"
    assert EGRESS_ERROR_CODE_HEADER not in answer.headers


def test_the_declared_limits():
    assert DECLARED == (16 * 1024 * 1024, 4 * 1024 * 1024)


@pytest.mark.parametrize("path", SURFACES)
async def test_declared_oversize_is_refused_without_reading(app, upstream, path):
    answer, read = await call(app, path, [b"x"], declared=LIMIT + 1)

    assert_too_large(answer)
    assert (read, upstream.seen) == (0, [])


@pytest.mark.parametrize("path", SURFACES)
async def test_an_undeclared_stream_stops_at_the_overflowing_chunk(app, upstream, path):
    answer, read = await call(app, path, [b"x" * (LIMIT // 4)] * 8)

    assert_too_large(answer)
    assert (read, upstream.seen) == (5, [])


@pytest.mark.parametrize("path", SURFACES)
async def test_a_body_at_the_limit_reaches_the_upstream_unchanged(app, upstream, path):
    body = sized(LIMIT)

    answer, _ = await call(app, path, [body], declared=LIMIT)

    assert answer.status_code == 200
    [sent] = upstream.seen
    assert sent.content == body


@pytest.mark.parametrize("path", SURFACES)
async def test_one_byte_over_the_limit_sends_nothing_upstream(app, upstream, path):
    answer, _ = await call(app, path, [sized(LIMIT + 1)])

    assert_too_large(answer)
    assert upstream.seen == []


@pytest.mark.parametrize("credential", [None, "stolen"])
@pytest.mark.parametrize("path", SURFACES)
async def test_the_credential_is_refused_before_the_body_is_read(app, path, credential):
    answer, read = await call(app, path, [b"x"], declared=LIMIT * 10, credential=credential)

    assert (answer.status_code, answer.json()["error"]["code"], read) == (401, "ACC_001", 0)


@pytest.mark.parametrize("path", SURFACES)
async def test_a_client_that_disconnects_mid_body_is_400(app, path):
    answer, _ = await call(app, path, [b"x", b"x"], disconnect_after=1)

    assert (answer.status_code, answer.json()["error"]["code"]) == (400, "VAL_002")
