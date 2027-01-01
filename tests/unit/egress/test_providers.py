"""Model API termination with key injection (#293)."""

from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.access.model import MAX_CREDENTIAL_CHARS, ResourceKind
from aaestro.core.errors import ErrorCode
from aaestro.egress.connect import EgressMode, refusal, refusal_body
from aaestro.egress.providers import (
    ANTHROPIC_ENDPOINTS,
    ANTHROPIC_REQUEST_HEADERS,
    EGRESS_ERROR_CODE_HEADER,
    OPENAI_COMPAT_ENDPOINTS,
    OPENAI_COMPAT_KEY_HEADER,
    OPENAI_COMPAT_KEY_SCHEME,
    Upstream,
    create_provider_app,
)
from tests.unit.egress.test_connect import Registry

KEY = "sk-real-provider-key"


class Provider:
    """upstream 대역 — 받은 요청을 남기고 스트리밍으로 답한다."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "request-id": "req-1"},
            stream=httpx.ByteStream(b"event: message_start\n\ndata: {}\n\n"),
        )


def app_for(registry: Registry, provider: Provider, mode: EgressMode = EgressMode.ENFORCE):
    registry.allowed.add("anthropic")
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(provider.handle))
    app = create_provider_app(
        registry,
        {
            "anthropic": Upstream(
                base_url="https://api.anthropic.com",
                target="anthropic",
                api_key=KEY,
                endpoints=ANTHROPIC_ENDPOINTS,
                request_headers=ANTHROPIC_REQUEST_HEADERS,
            )
        },
        mode=mode,
        http=upstream,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://egress")


async def call(client: httpx.AsyncClient, *, key: str | None = "cred-researcher", **headers):
    if key is not None:
        headers["x-api-key"] = key
    return await client.post(
        "/anthropic/v1/messages?beta=true",
        json={"model": "claude-opus-5", "messages": []},
        headers={"anthropic-version": "2023-06-01", **headers},
    )


async def test_the_agent_identity_is_swapped_for_the_provider_key():
    """에이전트는 키를 모른다 — 신원을 떼고 진짜 키를 붙여 보낸다."""
    provider, registry = Provider(), Registry()
    async with app_for(registry, provider) as client:
        response = await call(client, authorization="Bearer should-be-dropped")

    assert response.status_code == 200
    # 모델 종단은 egress 가 아니라 model 을 provider 이름으로 묻는다 (#399)
    assert registry.kinds == [ResourceKind.MODEL]
    assert registry.asked == [("cred-researcher", "anthropic")]
    assert response.text.startswith("event: message_start")
    [sent] = provider.seen
    assert sent.headers["x-api-key"] == KEY
    assert "authorization" not in sent.headers, "신원이 provider 로 새어 나갔다"
    assert "cred-researcher" not in str(sent.headers)
    assert str(sent.url) == "https://api.anthropic.com/v1/messages?beta=true"
    assert sent.headers["anthropic-version"] == "2023-06-01"


@pytest.mark.parametrize("name", ["content-type", "accept", "user-agent", "anthropic-beta"])
@pytest.mark.parametrize("value", [b"\xff", "한글".encode()], ids=["latin-1", "utf-8"])
async def test_a_non_ascii_forwarded_header_reaches_the_provider_byte_for_byte(name, value):
    """값 판단은 provider 가 한다 — 프록시는 받은 바이트를 그대로 넘긴다 (#1277)."""
    provider = Provider()
    async with app_for(Registry(), provider) as client:
        response = await call(client, **{name: value})

    assert response.status_code == 200
    [sent] = provider.seen
    assert [v for k, v in sent.headers.raw if k.lower() == name.encode()] == [value]
    assert sent.headers["x-api-key"] == KEY


async def test_a_bearer_identity_is_accepted_too():
    provider = Provider()
    async with app_for(Registry(), provider) as client:
        response = await call(client, key=None, authorization="Bearer cred-researcher")

    assert response.status_code == 200 and provider.seen[0].headers["x-api-key"] == KEY


async def test_a_revoked_model_api_is_refused_without_reaching_the_provider():
    registry = Registry()
    provider = Provider()
    async with app_for(registry, provider) as client:
        registry.allowed.discard("anthropic")
        response = await call(client)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ACC_001"
    assert provider.seen == []


async def test_record_mode_forwards_a_denied_call():
    registry = Registry()
    provider = Provider()
    async with app_for(registry, provider, EgressMode.RECORD) as client:
        registry.allowed.discard("anthropic")
        response = await call(client)

    assert response.status_code == 200 and len(provider.seen) == 1


@pytest.mark.parametrize(
    ("key", "down", "status"),
    [(None, False, 401), ("stolen", False, 401), ("cred-researcher", True, 503)],
)
async def test_no_identity_unknown_identity_and_no_decision_never_reach_the_provider(
    key, down, status
):
    registry = Registry()
    provider = Provider()
    async with app_for(registry, provider, EgressMode.RECORD) as client:
        registry.down = down
        response = await call(client, key=key)

    assert response.status_code == status and provider.seen == []


@pytest.mark.parametrize("header", ["x-api-key", "authorization"])
async def test_an_overlong_credential_is_refused_without_asking_the_registry(header):
    """레지스트리가 400 으로 거절할 길이는 묻지 않는다 — 상한 그대로는 묻는다 (#775)."""

    def identity(credential: str) -> dict[str, str]:
        value = credential if header == "x-api-key" else f"Bearer {credential}"
        return {header: value}

    registry, provider = Registry(), Provider()
    async with app_for(registry, provider) as client:
        at_limit = "x" * MAX_CREDENTIAL_CHARS
        response = await call(client, key=None, **identity(at_limit))
        assert response.status_code == 401 and registry.asked == [(at_limit, "anthropic")]

        registry.asked.clear()
        response = await call(client, key=None, **identity("x" * (MAX_CREDENTIAL_CHARS + 1)))

    assert response.status_code == 401
    assert response.json()["error"]["message"] == "agent identity required"
    assert registry.asked == [] and provider.seen == []


async def test_an_unknown_provider_is_not_found():
    async with app_for(Registry(), Provider()) as client:
        response = await client.post("/openai/v1/chat", headers={"x-api-key": "cred-researcher"})

    assert response.status_code == 404


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/anthropic/v1/files/file-1"),
        ("POST", "/anthropic/v1/organizations/keys"),
        ("GET", "/anthropic/v1/messages"),
    ],
)
async def test_only_model_api_endpoints_get_the_key(method, path):
    """호스트 판정만으로 경로를 열면 모델 호출 허락이 프록시 키로 다른 API 를 부르는 권한이 된다."""
    provider = Provider()
    async with app_for(Registry(), provider) as client:
        response = await client.request(method, path, headers={"x-api-key": "cred-researcher"})

    assert response.status_code == 403 and response.json()["error"]["code"] == "ACC_001"
    assert provider.seen == []


async def test_counting_tokens_and_listing_models_are_model_api_calls():
    provider = Provider()
    async with app_for(Registry(), provider) as client:
        counted = await client.post(
            "/anthropic/v1/messages/count_tokens", json={}, headers={"x-api-key": "cred-researcher"}
        )
        listed = await client.get("/anthropic/v1/models", headers={"x-api-key": "cred-researcher"})

    assert (counted.status_code, listed.status_code) == (200, 200)


def plaintext_app(
    provider: Provider, addresses: list[str], base_url: str = "http://fake-provider:8000"
):
    registry = Registry()
    registry.allowed.add("anthropic")

    async def resolver(host, port):
        return addresses

    app = create_provider_app(
        registry,
        {
            "anthropic": Upstream(
                base_url=base_url,
                target="anthropic",
                api_key=KEY,
                endpoints=ANTHROPIC_ENDPOINTS,
                request_headers=ANTHROPIC_REQUEST_HEADERS,
            )
        },
        http=httpx.AsyncClient(transport=httpx.MockTransport(provider.handle)),
        resolver=resolver,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://egress")


async def test_a_plaintext_upstream_is_pinned_to_its_private_address():
    """평문은 사설로 풀린 주소로만, 그 주소에 붙는다 — 판정과 연결 사이에 이름이 바뀌지 못하게."""
    provider = Provider()
    async with plaintext_app(provider, ["172.20.0.9"]) as client:
        response = await call(client)

    assert response.status_code == 200
    [sent] = provider.seen
    assert (sent.url.host, sent.url.port) == ("172.20.0.9", 8000)
    assert sent.headers["host"] == "fake-provider:8000"


async def test_a_plaintext_non_ascii_upstream_is_sent_by_its_ascii_name():
    """Host 는 비ASCII 를 싣지 못한다 — 기동이 받은 이름이 요청마다 500 이 되지 않게 (#1249)."""
    provider = Provider()
    async with plaintext_app(provider, ["172.20.0.9"], "http://한글.internal:8000") as client:
        response = await call(client)

    assert response.status_code == 200
    [sent] = provider.seen
    assert sent.headers["host"] == "xn--bj0bj06e.internal:8000"


@pytest.mark.parametrize(
    ("base_url", "event"),
    [
        ("https://xn--a.example", "provider upstream unreachable"),
        ("http://a..b.example", "provider upstream did not resolve"),
    ],
)
async def test_an_unencodable_upstream_past_startup_is_a_502_not_a_500(base_url, event):
    """기동이 먼저 거절하는 이름이다 — 그것을 지나쳐도 처리하지 못한 예외가 아니다 (#1249)."""
    provider = Provider()
    with capture_logs() as logs:
        async with plaintext_app(provider, ["172.20.0.9"], base_url) as client:
            response = await call(client)

    assert response.status_code == 502 and response.json()["error"]["code"] == "NET_001"
    assert provider.seen == []
    (failed,) = [e for e in logs if e["log_level"] == "warning"]
    assert failed["event"] == event and failed["target"] == "anthropic"
    assert "exc_info" not in failed


async def test_a_plaintext_upstream_that_resolves_publicly_never_gets_the_key():
    """사설 목록에 있는 이름이라도 공인 주소로 풀리면 키를 평문으로 보내지 않는다 (#305 리뷰)."""
    provider = Provider()
    async with plaintext_app(provider, ["93.184.216.34"]) as client:
        response = await call(client)

    assert response.status_code == 502
    assert provider.seen == []


# --- OpenAI 호환 provider (#361) --------------------------------------------

COMPAT_HOST = "llm.internal.example"
COMPAT_KEY = "sk-compat-provider-key"


def compat_asgi(registry: Registry, provider: Provider):
    registry.allowed.add("openai-compat")
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(provider.handle))
    return create_provider_app(
        registry,
        {
            "openai-compat": Upstream(
                base_url=f"https://{COMPAT_HOST}",
                target="openai-compat",
                api_key=COMPAT_KEY,
                key_header=OPENAI_COMPAT_KEY_HEADER,
                key_scheme=OPENAI_COMPAT_KEY_SCHEME,
                endpoints=OPENAI_COMPAT_ENDPOINTS,
            )
        },
        http=upstream,
    )


def compat_app(registry: Registry, provider: Provider):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=compat_asgi(registry, provider)),
        base_url="http://egress",
    )


IDENTITY = {"authorization": "Bearer cred-researcher"}


async def raw_call(app, method: str, path: str) -> tuple[int, bytes]:
    """경로를 **원문 그대로** 앱에 넣는다 — httpx 는 보내기 전에 ``..`` 을 접어 버린다."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"egress"), (b"authorization", b"Bearer cred-researcher")],
        "server": ("egress", 80),
        "client": ("10.0.0.1", 1),
    }
    delivered = asyncio.Event()
    status: list[int] = []
    body = bytearray()

    async def receive():
        if delivered.is_set():
            # 응답이 끝날 때까지 연결을 유지한다 — 바로 끊으면 스트리밍 응답이 취소된다
            await asyncio.Event().wait()
        delivered.set()
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status.append(message["status"])
        elif message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    await asyncio.wait_for(app(scope, receive, send), timeout=5)
    return status[0], bytes(body)


async def test_the_bearer_identity_is_replaced_with_the_bearer_provider_key():
    """같은 헤더 자리다 — 에이전트의 신원을 떼고 그 자리에 진짜 키를 싣는다."""
    provider = Provider()
    async with compat_app(Registry(), provider) as client:
        response = await client.post(
            "/openai-compat/v1/chat/completions", json={"model": "m"}, headers=IDENTITY
        )

    assert response.status_code == 200
    [sent] = provider.seen
    assert sent.headers.get_list("authorization") == [f"Bearer {COMPAT_KEY}"]
    assert "cred-researcher" not in str(sent.headers)
    assert str(sent.url) == f"https://{COMPAT_HOST}/v1/chat/completions"


async def test_an_x_api_key_identity_never_reaches_the_openai_compat_upstream():
    provider = Provider()
    async with compat_app(Registry(), provider) as client:
        await client.post(
            "/openai-compat/v1/chat/completions",
            json={},
            headers={"x-api-key": "cred-researcher", "Authorization": "Bearer something-else"},
        )

    [sent] = provider.seen
    assert "x-api-key" not in sent.headers
    assert sent.headers.get_list("authorization") == [f"Bearer {COMPAT_KEY}"]


async def test_the_provider_key_is_not_returned_to_the_agent_on_a_refusal():
    registry = Registry()
    provider = Provider()
    async with compat_app(registry, provider) as client:
        registry.allowed.discard("openai-compat")
        response = await client.post(
            "/openai-compat/v1/chat/completions", json={}, headers=IDENTITY
        )

    assert response.status_code == 403 and response.json()["error"]["code"] == "ACC_001"
    assert COMPAT_KEY not in response.text and provider.seen == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/openai-compat/v1/chat/completions"),
        ("POST", "/openai-compat/v1/completions"),
        ("POST", "/openai-compat/v1/files"),
        ("POST", "/openai-compat/v1/fine_tuning/jobs"),
        ("GET", "/openai-compat/v1/models"),
        ("DELETE", "/openai-compat/v1/models/ft-1"),
        # 매칭 우회 시도 — 정확히 일치하는 경로만 연다 (정규화해서 맞춰 보지 않는다)
        ("POST", "/openai-compat/v1/chat/completions/../files"),
        ("POST", "/openai-compat/v1/files/../chat/completions"),
        ("POST", "/openai-compat/v1/chat/completions/.."),
        ("POST", "/openai-compat/./v1/chat/completions"),
        ("POST", "/openai-compat/v1/chat/completions/%2e%2e/files"),
        ("POST", "/openai-compat/v1/chat/completions%2f..%2ffiles"),
        ("POST", "/openai-compat/V1/Chat/Completions"),
        ("POST", "/openai-compat/v1//chat/completions"),
        ("POST", "/openai-compat/v1/chat/completions;x=1"),
        ("POST", "/openai-compat/v1/chat/completions?x"),
        ("POST", "/openai-compat/v1/chat/completions#x"),
    ],
)
async def test_only_chat_completions_gets_the_openai_compat_key(method, path):
    provider = Provider()

    status, body = await raw_call(compat_asgi(Registry(), provider), method, path)

    assert status == 403 and json.loads(body)["error"]["code"] == "ACC_001"
    assert provider.seen == [] and COMPAT_KEY.encode() not in body


@pytest.mark.parametrize(
    "path",
    [
        "/openai-compat//v1/chat/completions",
        "/openai-compat/v1/chat/completions/",
        "/openai-compat/v1/chat/completions//",
        "/openai-compat///v1/chat/completions///",
    ],
)
async def test_the_matched_path_is_the_path_that_is_forwarded(path):
    """판정한 것과 보내는 것이 같아야 한다 — 앞뒤 슬래시를 붙여도 upstream 은 한 경로만 본다."""
    provider = Provider()

    status, _ = await raw_call(compat_asgi(Registry(), provider), "POST", path)

    assert status == 200
    [sent] = provider.seen
    assert sent.url.raw_path == b"/v1/chat/completions"


async def test_a_trailing_slash_reaches_anthropic_as_the_declared_path_with_its_query():
    """같은 코드가 anthropic upstream 에도 적용된다 — 쿼리는 그대로 따라간다."""
    provider = Provider()
    async with app_for(Registry(), provider) as client:
        response = await client.post(
            "/anthropic/v1/messages/?beta=true&x=a%2Fb",
            json={},
            headers={"x-api-key": "cred-researcher"},
        )

    assert response.status_code == 200
    [sent] = provider.seen
    assert sent.url.raw_path == b"/v1/messages?beta=true&x=a%2Fb"


async def test_the_provider_name_is_matched_exactly():
    provider = Provider()

    status, _ = await raw_call(
        compat_asgi(Registry(), provider), "POST", "/OPENAI-COMPAT/v1/chat/completions"
    )

    assert status == 404 and provider.seen == []


async def test_a_query_string_does_not_change_which_endpoint_is_matched():
    """쿼리는 매칭에 들지 않고 그대로 전달된다 — 다른 경로를 열지 못한다."""
    provider = Provider()
    async with compat_app(Registry(), provider) as client:
        allowed = await client.post(
            "/openai-compat/v1/chat/completions?x=/../files", json={}, headers=IDENTITY
        )
        refused = await client.post(
            "/openai-compat/v1/files?path=v1/chat/completions", json={}, headers=IDENTITY
        )

    assert (allowed.status_code, refused.status_code) == (200, 403)
    [sent] = provider.seen
    assert sent.url.path == "/v1/chat/completions"


# --- 에이전트 사이에 상태가 건너가지 않는다 (#361 리뷰) ----------------------------


class SessionProvider:
    """세션을 고정하는 게이트웨이 대역 — 답마다 쿠키를 심고, 받은 요청을 남긴다."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return httpx.Response(
            200,
            headers=[
                ("content-type", "application/json"),
                ("set-cookie", f"session=FROM-{len(self.seen)}; Path=/"),
                ("set-cookie", "route=sticky; Path=/"),
                ("request-id", "req-1"),
            ],
            stream=httpx.ByteStream(b"{}"),
        )


async def test_an_upstream_cookie_is_not_carried_into_another_agents_call():
    """클라이언트 하나를 모든 에이전트가 쓴다 — 쿠키를 기억하면 A 의 세션이 B 의 호출에 실린다."""
    registry = Registry()
    registry.identities["cred-writer"] = "writer"
    provider = SessionProvider()
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(provider.handle))
    # 주입한 클라이언트가 이미 쿠키를 쥐고 있어도 실리지 않아야 한다
    upstream.cookies.set("session", "PRELOADED", domain=COMPAT_HOST)
    registry.allowed.add("openai-compat")
    app = create_provider_app(
        registry,
        {
            "openai-compat": Upstream(
                base_url=f"https://{COMPAT_HOST}",
                target="openai-compat",
                api_key=COMPAT_KEY,
                key_header=OPENAI_COMPAT_KEY_HEADER,
                key_scheme=OPENAI_COMPAT_KEY_SCHEME,
                endpoints=OPENAI_COMPAT_ENDPOINTS,
            )
        },
        http=upstream,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://egress"
    ) as client:
        for credential in ("cred-researcher", "cred-writer", "cred-researcher"):
            response = await client.post(
                "/openai-compat/v1/chat/completions",
                json={},
                headers={"authorization": f"Bearer {credential}"},
            )
            assert response.status_code == 200

    assert len(provider.seen) == 3
    assert all("cookie" not in sent.headers for sent in provider.seen)
    assert len(upstream.cookies.jar) == 0, "프록시 클라이언트가 upstream 쿠키를 기억했다"


async def test_cookies_cross_the_proxy_in_neither_direction():
    provider = SessionProvider()
    async with compat_app_with(provider) as client:
        response = await client.post(
            "/openai-compat/v1/chat/completions",
            json={},
            headers={**IDENTITY, "cookie": "session=CHOSEN-BY-AGENT"},
        )

    assert response.status_code == 200
    assert "set-cookie" not in response.headers, "upstream 의 세션이 에이전트에게 건너갔다"
    assert response.headers["request-id"] == "req-1", "쿠키만 떼고 나머지 응답 헤더는 돌려준다"
    assert "cookie" not in provider.seen[0].headers


def compat_app_with(provider) -> httpx.AsyncClient:
    return compat_app(Registry(), provider)


AGENT_CHOSEN_HEADERS = {
    "openai-organization": "org-of-the-agents-choice",
    "openai-project": "proj-x",
    "api-key": "agent-supplied",
    "x-goog-api-key": "agent-supplied",
    "x-forwarded-for": "10.0.0.9",
    "x-stainless-lang": "python",
    "x-anything-new": "1",
    "anthropic-version": "2023-06-01",
}


async def test_only_listed_request_headers_reach_the_openai_compat_upstream():
    """허용 목록이다 — 에이전트가 고른 헤더가 운영자의 키와 함께 upstream 에 닿으면 안 된다."""
    provider = Provider()
    async with compat_app(Registry(), provider) as client:
        await client.post(
            "/openai-compat/v1/chat/completions",
            content=b'{"model": "m"}',
            headers={
                **IDENTITY,
                **AGENT_CHOSEN_HEADERS,
                "content-type": "application/json",
                "accept": "application/json",
                "accept-encoding": "gzip",
                "user-agent": "agentd-test",
            },
        )

    [sent] = provider.seen
    assert set(sent.headers) == {
        # host · connection · content-length 는 프록시의 전송 계층이 붙인다
        "host",
        "connection",
        "content-length",
        "content-type",
        "accept",
        "accept-encoding",
        "user-agent",
        "authorization",
    }
    assert sent.headers["authorization"] == f"Bearer {COMPAT_KEY}"
    # 길이는 전달한 본문에서 다시 계산된다
    assert sent.headers["content-length"] == str(len(b'{"model": "m"}'))
    assert sent.content == b'{"model": "m"}'


async def test_anthropic_keeps_its_protocol_headers_and_drops_the_rest():
    """SDK 가 보내는 헤더 가운데 API 가 읽는 것만 — ``x-stainless-*`` 통계는 보내지 않는다."""
    provider = Provider()
    async with app_for(Registry(), provider) as client:
        response = await call(
            client,
            **{
                "anthropic-beta": "tools-2099-01-01",
                "x-stainless-lang": "python",
                "x-stainless-retry-count": "0",
                "openai-organization": "org-x",
                "cookie": "a=b",
            },
        )

    assert response.status_code == 200
    [sent] = provider.seen
    assert sent.headers["anthropic-version"] == "2023-06-01"
    assert sent.headers["anthropic-beta"] == "tools-2099-01-01"
    assert sent.headers["x-api-key"] == KEY
    leaked = {"x-stainless-lang", "x-stainless-retry-count", "openai-organization", "cookie"}
    assert leaked.isdisjoint(sent.headers)


def test_an_upstream_passes_only_the_common_headers_unless_it_declares_more():
    bare = Upstream(base_url="https://x.example", target="x.example", api_key="k")

    assert bare.request_headers == {"content-type", "accept", "accept-encoding", "user-agent"}
    assert ANTHROPIC_REQUEST_HEADERS - bare.request_headers == {
        "anthropic-version",
        "anthropic-beta",
    }


# --- 프록시 자신의 거절 표시 (#398) ------------------------------------------------------


async def test_the_proxys_own_refusals_carry_its_error_code_header():
    """에이전트는 본문이 아니라 이 헤더로 프록시의 거절을 provider 실패와 가른다."""
    registry = Registry()
    async with app_for(registry, Provider()) as client:
        registry.allowed.discard("anthropic")
        denied = await call(client)
        registry.down = True
        undecided = await call(client)
        # 신원 판정이 엔드포인트 검사보다 먼저 (#495) — 막힌 엔드포인트 403 은 허용 판정 뒤에만 난다
        registry.down = False
        registry.allowed.add("anthropic")
        endpoint = await client.post(
            "/anthropic/v1/files", headers={"x-api-key": "cred-researcher"}
        )
        unknown = await client.post("/openai/v1/chat", headers={"x-api-key": "cred-researcher"})

    assert (denied.status_code, denied.headers[EGRESS_ERROR_CODE_HEADER]) == (403, "ACC_001")
    assert (undecided.status_code, undecided.headers[EGRESS_ERROR_CODE_HEADER]) == (503, "ACC_002")
    assert endpoint.headers[EGRESS_ERROR_CODE_HEADER] == "ACC_001"
    # 판정이 아닌 거절(404 unknown provider)은 코드가 있어도 표시하지 않는다
    assert EGRESS_ERROR_CODE_HEADER not in unknown.headers


@pytest.mark.parametrize("status", [403, 503])
async def test_an_upstream_cannot_pass_itself_off_as_the_proxy(status):
    """upstream 이 같은 헤더 · 같은 본문을 보내도 에이전트에는 헤더가 닿지 않는다."""

    def spoof(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            headers={
                EGRESS_ERROR_CODE_HEADER: "ACC_001",
                "retry-after": "1",
                "content-type": "application/json",
            },
            stream=httpx.ByteStream(
                json.dumps(refusal_body(refusal(403, ErrorCode.ACC_001, "denied")[1])).encode()
            ),
        )

    provider = Provider()
    provider.handle = spoof  # type: ignore[method-assign]
    async with app_for(Registry(), provider) as client:
        response = await call(client)

    assert response.status_code == status
    assert EGRESS_ERROR_CODE_HEADER not in response.headers
    # 본문의 code 는 그대로 닿는다 — 본문 모양으로는 프록시의 거절을 가를 수 없는 이유
    assert response.json()["error"]["code"] == "ACC_001"
    assert response.headers["retry-after"] == "1", "허용 목록의 헤더는 그대로 돌아온다"


# --- 중계 provider 목록 (#644) -----------------------------------------------------------


async def test_the_provider_list_names_only_providers_with_an_upstream():
    """배포가 기동 전에 묻는다 — 키가 없는 provider 는 목록에 없다. 신원 없이 답한다."""
    registry = Registry()
    async with app_for(registry, Provider()) as client:
        response = await client.get("/v1/providers")

    assert response.status_code == 200
    assert response.json() == {"providers": ["anthropic"], "decision_providers": []}
    assert registry.asked == [], "목록은 판정을 거치지 않는다 — 무인증"


async def test_the_provider_list_names_decision_upstreams_under_their_own_key():
    """결정 목록은 별도 키 — 기존 소비자가 읽는 ``providers`` 는 모델만 그대로다 (#713)."""
    model = Upstream(base_url="https://api.anthropic.com", target="anthropic", api_key=KEY)
    decision = Upstream(base_url="https://jev.example", target="decision:jev", api_key=KEY)
    app = create_provider_app(
        Registry(), {"anthropic": model}, decision_upstreams={"posek": decision, "jev": decision}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://egress"
    ) as client:
        response = await client.get("/v1/providers")

    assert response.json() == {"providers": ["anthropic"], "decision_providers": ["jev", "posek"]}


async def test_the_provider_list_is_routed_before_the_provider_catch_all():
    """catch-all 이 먼저 잡으면 ``v1`` 이라는 provider 의 404 가 된다."""
    upstream = Upstream(base_url="https://api.anthropic.com", target="anthropic", api_key=KEY)
    app = create_provider_app(Registry(), {"openai-compat": upstream, "anthropic": upstream})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://egress"
    ) as client:
        response = await client.get("/v1/providers")

    assert response.status_code == 200
    assert response.json() == {
        "providers": ["anthropic", "openai-compat"],
        "decision_providers": [],
    }


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/anthropic/v1/messages"),  # 허용 엔드포인트
        ("POST", "/anthropic/v1/files"),  # 막힌 엔드포인트
        ("DELETE", "/anthropic/v1/messages"),  # 틀린 메서드
        ("POST", "/nope/v1/messages"),  # 모르는 provider
        ("POST", "/anthropic/v1/messages/"),  # 슬래시
        ("GET", "/docs"),
        ("GET", "/redoc"),
        ("GET", "/openapi.json"),
        ("GET", "/v1/providers/"),
    ],
)
async def test_a_caller_without_identity_gets_the_same_401_on_every_path(method, path):
    """자격 없는 호출자는 응답 차이로 허용 엔드포인트 · 경로 표를 열거하지 못한다 (#495)."""
    registry = Registry()
    provider = Provider()
    async with app_for(registry, provider) as client:
        response = await client.request(method, path)

    assert response.status_code == 401 and provider.seen == []
    assert response.json()["error"]["message"] == "agent identity required"
    assert EGRESS_ERROR_CODE_HEADER not in response.headers


@pytest.mark.parametrize("path", ["/anthropic/v1/messages", "/anthropic/v1/files"])
async def test_a_forged_identity_gets_the_same_response_on_allowed_and_blocked_endpoints(path):
    """허용 엔드포인트는 401, 막힌 엔드포인트는 403 이면 응답 차이로 허용 목록이 열거된다 (#495)."""
    async with app_for(Registry(), Provider()) as client:
        allowed = await client.post("/anthropic/v1/messages", headers={"x-api-key": "forged"})
        probed = await client.post(path, headers={"x-api-key": "forged"})

    assert (probed.status_code, probed.content, dict(probed.headers)) == (
        allowed.status_code,
        allowed.content,
        dict(allowed.headers),
    )
    assert probed.status_code == 401


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
async def test_the_docs_routes_are_closed_even_for_a_valid_identity(path):
    """자격 없는 요청은 미들웨어가 먼저 401 이라 docs 닫기가 가려진다 — 유효한 자격으로 본다."""
    async with app_for(Registry(), Provider()) as client:
        response = await client.get(path, headers={"x-api-key": "cred-researcher"})

    assert response.status_code == 404


async def test_the_provider_list_stays_open_without_identity():
    async with app_for(Registry(), Provider()) as client:
        response = await client.get("/v1/providers")

    assert response.status_code == 200


async def test_the_mcp_path_takes_only_a_bearer_but_the_model_path_also_takes_x_api_key():
    """원격 MCP 종단은 Bearer 만 읽는다 — 미들웨어가 경로별로 같은 규칙을 쓴다 (#495)."""
    async with app_for(Registry(), Provider()) as client:
        mcp = await client.post("/mcp/srv", headers={"x-api-key": "cred-researcher"})
        model = await client.post("/openai/v1/chat", headers={"x-api-key": "cred-researcher"})

    # 이 앱에는 MCP 라우트가 없다 — 라우팅까지 갔으면 404 다
    assert mcp.status_code == 401 and mcp.json()["error"]["code"] == "ACC_001"
    assert model.status_code == 404  # 자격은 통과해 provider 조회까지 갔다


class TrackedStream(httpx.AsyncByteStream):
    """upstream 2xx 본문 대역 — 닫혔는지 남긴다 (#903).

    ``fail`` 이면 한 청크 뒤에 끊기고, ``hang`` 이면 한 청크 뒤에 멈춰 클라이언트가 먼저
    떠나게 한다.
    """

    def __init__(self, *, fail: bool = False, hang: bool = False) -> None:
        self.fail = fail
        self.hang = hang
        self.closed = False

    async def __aiter__(self):
        yield b"data: {}\n\n"
        if self.fail:
            raise httpx.ReadError("upstream dropped mid-stream")
        if self.hang:
            await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


def failing_send(app):
    """본문을 보내다 끊기는 클라이언트 — ASGI 2.4 서버는 끊김을 ``OSError`` 로 알린다."""

    async def wrapped(scope, receive, send):
        async def send_until_body(message):
            if message["type"] == "http.response.body":
                raise OSError("client went away")
            await send(message)

        scope = {**scope, "asgi": {"version": "3.0", "spec_version": "2.4"}}
        await app(scope, receive, send_until_body)

    return wrapped


def disconnecting(app):
    """요청 본문 뒤 바로 떠나는 클라이언트 — ASGI 2.3 서버 (운영 uvicorn) 는 끊김을
    ``receive()`` 의 ``http.disconnect`` 로 알리고, Starlette 는 task group 으로 스트림을 끊는다."""

    async def wrapped(scope, receive, send):
        body_read = False

        async def receive_then_leave():
            nonlocal body_read
            if body_read:
                return {"type": "http.disconnect"}
            message = await receive()
            body_read = not message.get("more_body", False)
            return message

        scope = {**scope, "asgi": {"version": "3.0", "spec_version": "2.3"}}
        await app(scope, receive_then_leave, send)

    return wrapped


BREAKS = {
    "upstream-read": ({"fail": True}, None),
    "client-send": ({}, failing_send),
    "client-disconnect": ({"hang": True}, disconnecting),
}
"""스트림이 끊기는 세 길 — (upstream 대역 옵션, ASGI 래퍼)."""


async def call_through_break(client: httpx.AsyncClient, send) -> None:
    """끊긴 요청 — 어느 예외로 끝나든, 응답이 반쯤 오든 상관없다. 단언은 upstream 이 닫혔는가뿐."""
    with contextlib.suppress(Exception):  # 끊김의 모양은 경로마다 다르다
        await send(client)


def streaming_app(stream: TrackedStream, wrap=None) -> httpx.AsyncClient:
    registry = Registry()
    registry.allowed.add("anthropic")
    upstream = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))
    )
    app = create_provider_app(
        registry,
        {
            "anthropic": Upstream(
                base_url="https://api.anthropic.com",
                target="anthropic",
                api_key=KEY,
                endpoints=ANTHROPIC_ENDPOINTS,
                request_headers=ANTHROPIC_REQUEST_HEADERS,
            )
        },
        http=upstream,
    )
    asgi = wrap(app) if wrap else app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), base_url="http://egress")


async def test_a_completed_stream_closes_the_upstream_response():
    stream = TrackedStream()
    async with streaming_app(stream) as client:
        response = await call(client)

    assert response.status_code == 200 and stream.closed


@pytest.mark.parametrize("path", list(BREAKS))
async def test_a_broken_stream_still_closes_the_upstream_response(path):
    """읽기 · 전송 중 예외에는 Starlette 가 background 를 돌리지 않는다 — 새지 않게 (#903)."""
    options, wrap = BREAKS[path]
    stream = TrackedStream(**options)
    async with streaming_app(stream, wrap) as client:
        await asyncio.wait_for(call_through_break(client, call), 5)

    assert stream.closed, "upstream 응답이 닫히지 않았다"


async def call_logged(handler) -> tuple[httpx.Response, dict, str]:
    """upstream 대역으로 한 번 부르고 (응답, "unreachable" 로그, 모든 로그의 글) 을 돌려준다."""
    registry = Registry()
    registry.allowed.add("anthropic")
    app = create_provider_app(
        registry,
        {
            "anthropic": Upstream(
                base_url="https://api.anthropic.com",
                target="anthropic",
                api_key=KEY,
                endpoints=ANTHROPIC_ENDPOINTS,
                request_headers=ANTHROPIC_REQUEST_HEADERS,
            )
        },
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with capture_logs() as logs:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://egress"
        ) as client:
            response = await call(client)
    (unreachable,) = [e for e in logs if e["event"] == "provider upstream unreachable"]
    return response, unreachable, str(logs)


@pytest.mark.parametrize(
    "location", ["http://evil.example:leaked/", "leaked:path", "http://xn--a.com/leaked"]
)
async def test_an_unparsable_location_is_a_502_logged_without_the_value(location):
    """httpx 는 리다이렉트를 따르지 않아도 ``location`` 을 풀고 예외에 값을 싣는다 (#1285)."""
    response, unreachable, logs = await call_logged(
        lambda request: httpx.Response(302, headers={"location": location})
    )

    assert "leaked" not in logs + response.text
    assert response.status_code == 502
    assert unreachable["cause"] in ("RemoteProtocolError", "InvalidURL", "InvalidCodepoint")
    assert unreachable["error_code"] == "NET_001"
    assert unreachable["target"] == "anthropic"
    assert "exc_info" not in unreachable


def refused_connection(request: httpx.Request) -> httpx.Response:
    """httpx 의 연결 실패처럼 사슬 끝에 진짜 원인이 있다 — 문자열마다 받은 값이 들었다고 본다."""
    try:
        try:
            raise ConnectionRefusedError(111, "leaked")
        except OSError as err:
            raise OSError("leaked") from err
    except OSError:
        raise httpx.ConnectError("leaked")  # noqa: B904 — __context__ 로만 이어진 고리


async def test_an_unreachable_provider_is_logged_with_its_root_cause_but_no_text():
    response, unreachable, logs = await call_logged(refused_connection)

    assert response.status_code == 502
    assert unreachable["cause"] == "ConnectError"
    assert unreachable["root_cause"] == "ConnectionRefusedError"
    assert unreachable["errno"] == 111
    assert unreachable["error_code"] == "NET_001"
    assert "leaked" not in logs


async def test_an_upstream_that_breaks_mid_stream_is_logged_as_that_upstream_not_internal():
    """#980 — 200 의 일부를 보낸 뒤 upstream 이 끊기면 프록시 내부 오류 (ERROR INTERNAL_001) 가
    아니라 어느 provider 인지 남는다. 예외는 다시 올라간다 — 연결은 서버가 끊는다."""
    stream = TrackedStream(fail=True)
    with capture_logs() as logs, pytest.raises(httpx.ReadError):
        async with streaming_app(stream) as client:
            await call(client)

    assert [e for e in logs if e["log_level"] == "error"] == []
    (interrupted,) = [e for e in logs if e["event"] == "upstream stream interrupted"]
    assert interrupted["log_level"] == "warning"
    assert interrupted["cause"] == "ReadError"
    assert interrupted["target"] == "anthropic"
    assert interrupted["resource"] == "model"
    assert KEY not in str(logs)
    (aborted,) = [e for e in logs if e["event"] == "response aborted after it started"]
    assert aborted["log_level"] == "warning"
    assert stream.closed


async def _gone_call(app, *, body_first: bool) -> None:
    """호출자가 끊은 요청을 ASGI 로 — ``body_first`` 면 본문을 받은 뒤 응답 시작에서 끊긴다."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/anthropic/v1/messages",
        "raw_path": b"/anthropic/v1/messages",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"egress"),
            (b"content-type", b"application/json"),
            (b"anthropic-version", b"2023-06-01"),
            (b"x-api-key", b"cred-researcher"),
        ],
        "client": ("10.0.0.1", 1),
        "server": ("egress", 80),
    }
    delivered = False

    async def receive():
        nonlocal delivered
        if body_first and not delivered:
            delivered = True
            return {"type": "http.request", "body": b"{}", "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        if body_first and message["type"] == "http.response.start":
            raise OSError("client went away")

    await asyncio.wait_for(app(scope, receive, send), timeout=5)


@pytest.mark.parametrize("body_first", [False, True], ids=["mid-body", "mid-stream"])
async def test_a_caller_that_hangs_up_does_not_reach_the_server(body_first):
    """#874 — 끊김은 앱 밖으로 올라가지 않고 (ERROR 없음), upstream 응답은 새지 않는다."""
    stream = TrackedStream()
    registry = Registry()
    registry.allowed.add("anthropic")
    upstream = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))
    )
    app = create_provider_app(
        registry,
        {
            "anthropic": Upstream(
                base_url="https://api.anthropic.com",
                target="anthropic",
                api_key=KEY,
                endpoints=ANTHROPIC_ENDPOINTS,
                request_headers=ANTHROPIC_REQUEST_HEADERS,
            )
        },
        http=upstream,
    )

    with capture_logs() as logs:
        await _gone_call(app, body_first=body_first)  # 앱 밖으로 올라가면 여기서 터진다

    assert [e for e in logs if e["log_level"] == "error"] == []
    if body_first:  # 본문 중 끊김은 upstream 을 열기 전에 끝난다
        assert stream.closed, "upstream 응답이 닫히지 않았다"


class _RaisingRegistry(Registry):
    def __init__(self, err: Exception) -> None:
        super().__init__()
        self.err = err

    async def decide(self, credential, kind, target, mode=None):
        raise self.err


async def _call_with_registry_error(err: Exception):
    app = create_provider_app(
        _RaisingRegistry(err),
        {
            "anthropic": Upstream(
                base_url="https://api.anthropic.com",
                target="anthropic",
                api_key=KEY,
                endpoints=ANTHROPIC_ENDPOINTS,
                request_headers=ANTHROPIC_REQUEST_HEADERS,
            )
        },
    )
    # 앱이 예외를 다시 올리면 여기서 터진다 — 서버 (uvicorn) 가 traceback 을 남기는 경로다 (#980)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=True)
    with capture_logs() as logs:
        async with httpx.AsyncClient(transport=transport, base_url="http://egress") as http:
            response = await http.post(
                "/anthropic/v1/messages", json={}, headers={"x-api-key": "cred-researcher"}
            )
    return response, [line for line in logs if line["log_level"] == "error"]


async def test_an_uncaught_exception_becomes_internal_001_without_its_text(caplog):
    """#866 — 형식 없는 500 이 아니라 typed 본문, 프록시 거절 헤더 없음, 예외 문자열 없음."""
    response, errors = await _call_with_registry_error(RuntimeError("secret-value"))

    assert response.status_code == 500
    body = response.json()["error"]
    assert body["code"] == "INTERNAL_001"
    assert body["details"] == {"cause": "RuntimeError"}
    assert EGRESS_ERROR_CODE_HEADER not in response.headers  # 권한 거절로 읽히면 안 된다
    assert "secret-value" not in response.text
    assert len(errors) == 1
    assert errors[0]["error_code"] == "INTERNAL_001"
    assert errors[0]["path"] == "/{provider}/{path:path}"  # 받은 경로가 아니라 라우트 템플릿
    assert "exc_info" not in errors[0]
    assert "secret-value" not in str(errors[0])
    assert "secret-value" not in caplog.text
    assert "Traceback" not in caplog.text
