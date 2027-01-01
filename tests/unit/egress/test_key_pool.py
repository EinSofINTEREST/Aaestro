"""Credential pool — the proxy rotates a provider's keys on 429 (#360)."""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest
import structlog
from prometheus_client import generate_latest

from aaestro.core.errors import AaestroError
from aaestro.egress.__main__ import (
    decision_upstreams,
    provider_app,
    provider_upstreams,
    settings,
)
from aaestro.egress.providers import (
    ANTHROPIC_ENDPOINTS,
    ANTHROPIC_REQUEST_HEADERS,
    DEFAULT_KEY_COOLDOWN_S,
    MAX_KEY_COOLDOWN_S,
    KeyPool,
    Upstream,
    _cooldown_s,
    create_provider_app,
)
from aaestro.egress.redact import MIN_SECRET_BYTES
from aaestro.observability.metrics import Metrics
from tests.unit.egress.test_connect import Registry

FIRST, SECOND = "sk-first-pool-key-0001", "sk-second-pool-key-0002"
REGISTRY_ENV = {
    "AAESTRO_ACCESS_URL": "http://control-plane:8000",
    "AAESTRO_ACCESS_ENFORCER_TOKEN": "enforcer-secret",
}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Provider:
    """upstream 대역 — 키마다 답할 상태를 정하고, 받은 (키, 본문) 을 남긴다."""

    def __init__(self, statuses: dict[str, int], *, retry_after: str | None = "30") -> None:
        self.statuses = statuses
        self.retry_after = retry_after
        self.seen: list[tuple[str, bytes]] = []
        self.headers: list[dict[str, str]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        key = request.headers["x-api-key"]
        self.seen.append((key, request.content))
        self.headers.append(dict(request.headers))
        status = self.statuses.get(key, 200)
        if status == 200:
            return httpx.Response(200, stream=httpx.ByteStream(b'{"ok": true}'))
        headers = {"content-type": "application/json"}
        if self.retry_after is not None:
            headers["retry-after"] = self.retry_after
        # 받은 키와 풀의 다른 키를 되비춘다 — 응답 가림이 모든 키를 덮는지 본다
        echo = f"rate limited for {key}; also {FIRST} and {SECOND}"
        headers["x-request-id"] = f"{FIRST}-{SECOND}"
        body = {"type": "error", "error": {"type": "rate_limit_error", "message": echo}}
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(
            json.dumps(body).encode()))  # fmt: skip

    @property
    def keys(self) -> list[str]:
        return [key for key, _ in self.seen]


def proxy(provider: Provider, clock: Clock, *, keys=(FIRST, SECOND), metrics=None):
    registry = Registry()
    registry.allowed.add("anthropic")
    upstream = Upstream(
        base_url="https://api.anthropic.com",
        target="anthropic",
        api_keys=keys,
        endpoints=ANTHROPIC_ENDPOINTS,
        request_headers=ANTHROPIC_REQUEST_HEADERS,
    )
    app = create_provider_app(
        registry,
        {"anthropic": upstream},
        http=httpx.AsyncClient(transport=httpx.MockTransport(provider.handle)),
        metrics=metrics,
        clock=clock,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://egress")


async def call(client: httpx.AsyncClient, text: str = "hello") -> httpx.Response:
    return await client.post(
        "/anthropic/v1/messages",
        json={"messages": [text]},
        headers={"x-api-key": "cred-researcher", "anthropic-version": "2023-06-01"},
    )


def key_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def assert_no_key(*texts: str) -> None:
    for text in texts:
        for key in (FIRST, SECOND):
            # 키 전체와 식별 가능한 앞 조각 (redact 가 가리는 4자 이상의 가장자리)
            assert key not in text and key[:8] not in text


async def test_a_429_on_the_first_key_resends_the_same_body_with_the_second():
    provider = Provider({FIRST: 429})
    with structlog.testing.capture_logs() as logs:
        async with proxy(provider, Clock()) as client:
            response = await call(client, "same body")

    assert response.status_code == 200
    assert provider.keys == [FIRST, SECOND]
    assert provider.seen[0][1] == provider.seen[1][1] and b"same body" in provider.seen[1][1]
    [warning] = [e for e in logs if e["log_level"] == "warning"]
    assert (warning["key_id"], warning["next_key_id"]) == (key_id(FIRST), key_id(SECOND))
    assert_no_key(json.dumps(logs))


async def test_the_resend_carries_the_same_passed_headers_and_only_the_key_changes():
    provider = Provider({FIRST: 429})
    async with proxy(provider, Clock()) as client:
        await call(client)

    before, after = provider.headers
    assert (before["x-api-key"], after["x-api-key"]) == (FIRST, SECOND)
    assert before["anthropic-version"] == "2023-06-01"
    assert {k: v for k, v in before.items() if k != "x-api-key"} == {
        k: v for k, v in after.items() if k != "x-api-key"
    }


async def test_a_cooling_key_is_skipped_until_its_retry_after_passes():
    provider, clock = Provider({FIRST: 429}), Clock()
    async with proxy(provider, clock) as client:
        await call(client)  # FIRST 429 → SECOND, FIRST 는 30초 쉰다
        provider.statuses.clear()
        provider.seen.clear()
        clock.now += 10
        await call(client)  # 차례는 FIRST 지만 쉬는 중 — SECOND
        clock.now += 21
        await call(client)  # FIRST 가 풀렸다

    assert provider.keys == [SECOND, FIRST]


async def test_when_every_key_cools_the_429_goes_back_and_nothing_is_resent():
    provider, clock = Provider({FIRST: 429, SECOND: 429}), Clock()
    async with proxy(provider, clock) as client:
        first = await call(client)
        provider.seen.clear()
        clock.now += 5
        second = await call(client)

    # 첫 요청: 한 번 재전송하고 둘째 키의 429 를 돌려준다 — 그 이상은 없다
    assert first.status_code == 429 and second.status_code == 429
    # 모두 쉬는 중이면 가장 먼저 풀리는 키로 한 번만 보낸다 — 재전송 없음
    assert provider.keys == [FIRST]
    assert second.headers["retry-after"] == "30"


async def test_a_single_key_still_sends_every_request_and_passes_the_429_through():
    provider, clock = Provider({FIRST: 429}), Clock()
    async with proxy(provider, clock, keys=(FIRST,)) as client:
        responses = [await call(client), await call(client)]

    assert [r.status_code for r in responses] == [429, 429]
    assert provider.keys == [FIRST, FIRST]


async def test_no_key_of_the_pool_reaches_the_agent_in_headers_or_error_body():
    provider = Provider({FIRST: 429, SECOND: 429})
    async with proxy(provider, Clock()) as client:
        response = await call(client)

    assert response.status_code == 429
    assert_no_key(response.text, json.dumps(dict(response.headers)))


async def test_the_cooldown_gauge_counts_cooling_keys_without_naming_them():
    metrics, clock = Metrics(), Clock()
    provider = Provider({FIRST: 429}, retry_after="30")
    gauge = metrics.gauge("aaestro_egress_key_cooldown")
    async with proxy(provider, clock, metrics=metrics) as client:
        assert gauge.labels(provider="anthropic")._value.get() == 0  # noqa: SLF001
        await call(client)
        exposed = generate_latest(metrics.registry).decode()
        clock.now += 31
        after = generate_latest(metrics.registry).decode()

    assert 'aaestro_egress_key_cooldown{provider="anthropic"} 1.0' in exposed
    assert 'aaestro_egress_key_cooldown{provider="anthropic"} 0.0' in after
    assert_no_key(exposed)


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"retry-after": "12"}, 12.0),
        ({"retry-after-ms": "1500", "retry-after": "9"}, 1.5),
        ({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}, DEFAULT_KEY_COOLDOWN_S),
        ({"retry-after": "-3"}, DEFAULT_KEY_COOLDOWN_S),
        ({"retry-after": "nan"}, DEFAULT_KEY_COOLDOWN_S),
        ({"retry-after": "99999999"}, MAX_KEY_COOLDOWN_S),
        ({}, DEFAULT_KEY_COOLDOWN_S),
    ],
)
def test_the_cooldown_follows_the_retry_hint(headers, expected):
    assert _cooldown_s(httpx.Headers(headers)) == expected


def test_upstream_takes_one_key_or_many():
    assert Upstream(base_url="https://x", target="x", api_key="k").api_keys == ("k",)
    many = Upstream(base_url="https://x", target="x", api_keys=("a", "b"))
    assert (many.api_key, many.api_keys) == ("a", ("a", "b"))
    with pytest.raises(ValueError):
        Upstream(base_url="https://x", target="x")
    with pytest.raises(ValueError):
        Upstream(base_url="https://x", target="x", api_key="b", api_keys=("a", "b"))


def test_the_key_list_setting_builds_a_pool():
    found = settings({**REGISTRY_ENV, "ANTHROPIC_API_KEYS": f" {FIRST} , {SECOND} "})
    [upstream] = provider_upstreams(found).values()
    assert upstream.api_keys == (FIRST, SECOND)


@pytest.mark.parametrize(
    "extra",
    [
        {"ANTHROPIC_API_KEY": FIRST, "ANTHROPIC_API_KEYS": SECOND},
        {"ANTHROPIC_API_KEYS": f"{FIRST},,{SECOND}"},
        {"ANTHROPIC_API_KEYS": f"{FIRST},{FIRST}"},
        {"ANTHROPIC_API_KEYS": " "},
        {"OPENAI_COMPAT_API_KEYS": f"{FIRST},"},
    ],
)
def test_an_ambiguous_or_malformed_key_list_refuses_to_start_without_echoing(extra):
    with pytest.raises(AaestroError) as caught:
        settings({**REGISTRY_ENV, **extra})
    assert caught.value.code == "CFG_001"
    assert_no_key(str(caught.value), json.dumps(caught.value.details))


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEYS", "OPENAI_COMPAT_API_KEYS"])
def test_key_lists_cannot_be_sent_to_mcp_servers(name):
    with pytest.raises(AaestroError):
        settings({**REGISTRY_ENV, "AAESTRO_EGRESS_MCP_TOKENS": name})


async def test_a_decision_provider_rotates_its_keys_too():
    environ = {
        **REGISTRY_ENV,
        "AAESTRO_EGRESS_DECISION_PROVIDERS": json.dumps(
            {"jev": {"kind": "jev", "base_url": "https://api.typesafe.ai", "locales": ["en"]}}
        ),
        "AAESTRO_EGRESS_DECISION_KEYS_JEV": f"{FIRST},{SECOND}",
    }
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        seen.append(key)
        status = 429 if key == FIRST else 200
        return httpx.Response(status, stream=httpx.ByteStream(b"{}"))

    registry, metrics = Registry(), Metrics()
    registry.allowed.add("jev")
    app = create_provider_app(
        registry,
        {},
        http=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        decision_upstreams=decision_upstreams(settings(environ)),
        metrics=metrics,
        clock=Clock(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://egress"
    ) as client:
        response = await client.post(
            "/decision/jev/v1/systemone",
            json={},
            headers={"authorization": "Bearer cred-researcher"},
        )

    assert response.status_code == 200 and seen == [FIRST, SECOND]
    exposed = generate_latest(metrics.registry).decode()
    assert 'aaestro_egress_key_cooldown{provider="decision:jev"} 1.0' in exposed


@pytest.mark.parametrize(
    "extra",
    [
        {"AAESTRO_EGRESS_DECISION_KEYS_JVE": SECOND},  # 선언되지 않은 provider 의 풀 (오타)
        {"AAESTRO_EGRESS_DECISION_KEY_JVE": SECOND},
    ],
)
def test_a_decision_key_for_an_undeclared_provider_refuses_to_start(extra):
    environ = {
        **REGISTRY_ENV,
        "AAESTRO_EGRESS_DECISION_PROVIDERS": json.dumps(
            {"jev": {"kind": "jev", "base_url": "https://api.typesafe.ai", "locales": ["en"]}}
        ),
        "AAESTRO_EGRESS_DECISION_KEY_JEV": FIRST,
        **extra,
    }
    with pytest.raises(AaestroError) as caught:
        settings(environ)
    assert caught.value.code == "CFG_001"
    assert caught.value.details["settings"] == list(extra)
    assert_no_key(str(caught.value), json.dumps(caught.value.details))


def test_a_decision_key_without_any_declared_provider_refuses_to_start():
    with pytest.raises(AaestroError) as caught:
        settings({**REGISTRY_ENV, "AAESTRO_EGRESS_DECISION_KEYS_JEV": FIRST})
    assert caught.value.details["settings"] == ["AAESTRO_EGRESS_DECISION_KEYS_JEV"]


@pytest.mark.parametrize(
    "extra",
    [
        {"ANTHROPIC_API_KEY": "", "ANTHROPIC_API_KEYS": f"{FIRST},{SECOND}"},
        {
            "AAESTRO_EGRESS_DECISION_PROVIDERS": json.dumps(
                {"jev": {"kind": "jev", "base_url": "https://api.typesafe.ai", "locales": ["en"]}}
            ),
            "AAESTRO_EGRESS_DECISION_KEY_JEV": "",
            "AAESTRO_EGRESS_DECISION_KEYS_JEV": f"{FIRST},{SECOND}",
        },
    ],
)
def test_an_empty_single_key_beside_a_key_list_still_refuses_to_start(extra):
    with pytest.raises(AaestroError) as caught:
        settings({**REGISTRY_ENV, **extra})
    assert caught.value.message == "set either the single provider key or the key list, not both"


def test_the_served_provider_app_exposes_the_cooldown_gauge():
    """기동 경로 (``run`` 이 쓰는 조립) 가 metrics 를 넘긴다 — 게이지가 provider 마다 보인다."""
    metrics = Metrics()
    config = settings({**REGISTRY_ENV, "ANTHROPIC_API_KEYS": f"{FIRST},{SECOND}"})

    provider_app(config, Registry(), metrics=metrics)

    exposed = generate_latest(metrics.registry).decode()
    assert 'aaestro_egress_key_cooldown{provider="anthropic"} 0.0' in exposed


def test_an_overlapping_429_never_shortens_a_running_cooldown():
    clock = Clock()
    pool = KeyPool((FIRST, SECOND), clock)
    pool.cool(0, 30)
    pool.cool(0, 5)  # 같은 키에 겹친 요청의 나중 429 — Retry-After 가 더 짧다

    clock.now += 10
    assert pool.pick() == 1, "앞선 30초 쿨다운이 5초로 줄었다"
    assert pool.cooling() == 1


async def test_a_fallback_send_while_every_key_rests_is_never_resent():
    """모두 쉴 때 가장 먼저 풀리는 키로 보낸 요청은 응답 사이 다른 키가 풀려도 재전송하지 않는다."""
    clock = Clock()
    seen: list[str] = []
    rests = {FIRST: "10", SECOND: "20"}

    def handle(request: httpx.Request) -> httpx.Response:
        key = request.headers["x-api-key"]
        seen.append(key)
        if clock.now == 1005:  # 둘째 요청 — A 의 답이 오는 사이 B (1020) 가 풀린다
            clock.now = 1021
        return httpx.Response(
            429, headers={"retry-after": rests[key]}, stream=httpx.ByteStream(b"{}")
        )

    provider = Provider({})
    provider.handle = handle  # type: ignore[method-assign]
    async with proxy(provider, clock) as client:
        await call(client)  # 1000: A 429 (10초) → B 429 (20초) — A 1010 · B 1020 까지 쉰다
        seen.clear()
        clock.now = 1005
        response = await call(client)

    assert response.status_code == 429
    assert seen == [FIRST]


# --- 가릴 수 없는 짧은 자격 (#903) · 헤더에 실을 수 없는 자격 (#1285) -----------

LONG_ENOUGH = "abcdefghijklmnop"[:MIN_SECRET_BYTES]
TOO_SHORT = LONG_ENOUGH[:-1]
JEV = json.dumps({"jev": {"kind": "jev", "base_url": "https://api.typesafe.ai", "locales": ["en"]}})


CREDENTIAL_SETTINGS = pytest.mark.parametrize(
    ("extra", "where"),
    [
        ({"ANTHROPIC_API_KEY": "{key}"}, ["ANTHROPIC_API_KEY"]),
        ({"ANTHROPIC_API_KEYS": FIRST + ",{key}"}, ["ANTHROPIC_API_KEYS"]),
        (
            {"AAESTRO_EGRESS_DECISION_PROVIDERS": JEV, "AAESTRO_EGRESS_DECISION_KEY_JEV": "{key}"},
            ["AAESTRO_EGRESS_DECISION_KEY_JEV"],
        ),
        (
            {"AAESTRO_EGRESS_MCP_TOKENS": "CORP_TOKEN", "CORP_TOKEN": "{key}"},
            ["AAESTRO_EGRESS_MCP_TOKENS", "CORP_TOKEN"],
        ),
    ],
    ids=["single", "list", "decision", "mcp"],
)


@CREDENTIAL_SETTINGS
def test_a_credential_shorter_than_the_masking_minimum_refuses_to_start(extra, where):
    """가림이 원문을 지키는 최소 길이에서는 뜨고, 한 바이트 짧으면 위치만 실어 거절한다."""
    fill = lambda key: {k: v.replace("{key}", key) for k, v in extra.items()}  # noqa: E731

    settings({**REGISTRY_ENV, **fill(LONG_ENOUGH)})
    with pytest.raises(AaestroError) as caught:
        settings({**REGISTRY_ENV, **fill(TOO_SHORT)})

    assert caught.value.code == "CFG_001"
    assert caught.value.details["settings"] == where
    assert TOO_SHORT not in str(caught.value) + str(caught.value.details)
    assert str(len(TOO_SHORT)) not in str(caught.value).replace(str(MIN_SECRET_BYTES), "")


def test_the_short_entry_of_a_key_list_is_named_by_its_position():
    with pytest.raises(AaestroError) as caught:
        settings({**REGISTRY_ENV, "ANTHROPIC_API_KEYS": f"{FIRST},{TOO_SHORT},{SECOND}"})

    assert "entry 2 of" in caught.value.message


@CREDENTIAL_SETTINGS
def test_a_credential_that_latin_1_cannot_carry_refuses_to_start(extra, where):
    """헤더는 latin-1 로 나간다 — 못 싣는 자격은 요청의 500 이 아니라 기동이 거절한다 (#1285)."""
    fill = lambda key: {k: v.replace("{key}", key) for k, v in extra.items()}  # noqa: E731

    settings({**REGISTRY_ENV, **fill("éàüöéàüö")})
    # 짝 없는 surrogate 는 환경변수의 깨진 UTF-8 바이트다 (surrogateescape)
    for key in ("sk-가나다라-0001", "sk-euro-€-0001", "sk-broken-\udcff-0001", "sk-edge-Ā-0001"):
        with pytest.raises(AaestroError) as caught:
            settings({**REGISTRY_ENV, **fill(key)})

        assert caught.value.code == "CFG_001"
        assert "latin-1" in caught.value.message
        assert caught.value.details["settings"] == where
        assert ("entry 2 of" in caught.value.message) == (where == ["ANTHROPIC_API_KEYS"])
        shown = str(caught.value) + str(caught.value.details)
        assert not any(piece in shown for piece in (key, *key.split("-")[1:]))
        assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize(
    "control", ["\n", "\r\nx-injected: ", "\x00", "\t", "\x7f", "\x85", "\x9f"]
)
@CREDENTIAL_SETTINGS
def test_a_credential_with_a_control_character_refuses_to_start(extra, where, control):
    """요청마다의 502 가 일시 장애로 보이지 않게 기동이 거절한다 — 공백은 그대로다 (#1285)."""
    fill = lambda key: {k: v.replace("{key}", key) for k, v in extra.items()}  # noqa: E731

    settings({**REGISTRY_ENV, **fill("front-piece back-piece")})
    with pytest.raises(AaestroError) as caught:
        settings({**REGISTRY_ENV, **fill(f"front-piece{control}back-piece")})

    assert caught.value.code == "CFG_001"
    assert "control character" in caught.value.message
    assert caught.value.details["settings"] == where
    assert ("entry 2 of" in caught.value.message) == (where == ["ANTHROPIC_API_KEYS"])
    shown = str(caught.value) + str(caught.value.details)
    assert "front-piece" not in shown and "back-piece" not in shown


@pytest.mark.parametrize(
    ("key", "starts"), [("éàüö", False), ("éàüöéàü", False), ("éàüöéàüö", True)]
)
def test_the_minimum_counts_the_latin_1_bytes_the_proxy_sends(key, starts):
    """UTF-8 로는 길어도 실제로 보내는 latin-1 바이트가 짧으면 뜨지 않는다 (#1281)."""
    assert len(key.encode()) >= MIN_SECRET_BYTES
    environ = {**REGISTRY_ENV, "ANTHROPIC_API_KEY": key}
    if starts:
        settings(environ)
        return
    with pytest.raises(AaestroError) as caught:
        settings(environ)

    assert caught.value.code == "CFG_001"
    assert caught.value.details["settings"] == ["ANTHROPIC_API_KEY"]
    assert key not in str(caught.value) + str(caught.value.details)


@pytest.mark.parametrize("token", [f"  {LONG_ENOUGH} ", f"{LONG_ENOUGH}\n", f" {TOO_SHORT[:5]} "])
def test_an_mcp_credential_with_surrounding_whitespace_refuses_to_start(token):
    """MCP 자격은 원문 그대로 주입 · 가림 대상이 된다 — 다듬지 않고 위치만 실어 거절한다."""
    with pytest.raises(AaestroError) as caught:
        settings({**REGISTRY_ENV, "AAESTRO_EGRESS_MCP_TOKENS": "CORP_TOKEN", "CORP_TOKEN": token})

    assert caught.value.code == "CFG_001"
    assert caught.value.details["settings"] == ["AAESTRO_EGRESS_MCP_TOKENS", "CORP_TOKEN"]
    assert token.strip() not in str(caught.value) + str(caught.value.details)
