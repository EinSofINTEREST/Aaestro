"""Egress proxy process settings (#293)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from aaestro.access.baselines import url_target
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.egress.__main__ import (
    decision_upstreams,
    provider_upstreams,
    settings,
    supervise,
)
from aaestro.egress.connect import EgressMode
from aaestro.egress.providers import create_provider_app
from tests.fixtures.credentials import UNSENDABLE
from tests.fixtures.error_chain import chain_text
from tests.unit.egress.test_connect import Registry

REGISTRY = {"AAESTRO_ACCESS_URL": "http://control-plane:8700", "AAESTRO_ACCESS_ENFORCER_TOKEN": "e"}


def test_the_proxy_does_not_start_without_the_registry():
    """판정 없이 뜨는 이그레스 프록시는 열린 문이다."""
    with pytest.raises(AaestroError) as exc_info:
        settings({"AAESTRO_ACCESS_URL": "http://control-plane:8700"})

    assert exc_info.value.code == ErrorCode.CFG_001


@pytest.mark.parametrize("token", [*UNSENDABLE, " "])
def test_an_enforcer_token_a_header_cannot_carry_refuses_to_start(token):
    """뜨면 판정마다 터진다 (#1292)."""
    with pytest.raises(AaestroError) as caught:
        settings({**REGISTRY, "AAESTRO_ACCESS_ENFORCER_TOKEN": token})

    assert caught.value.code == ErrorCode.CFG_001
    assert caught.value.details == {"settings": ["AAESTRO_ACCESS_ENFORCER_TOKEN"]}
    assert "front" not in chain_text(caught.value)


def test_a_latin_1_enforcer_token_starts():
    assert settings({**REGISTRY, "AAESTRO_ACCESS_ENFORCER_TOKEN": "é"})["enforcer_token"] == "é"


def test_enforce_is_the_default_and_an_unknown_mode_is_refused():
    assert settings(REGISTRY)["mode"] is EgressMode.ENFORCE
    assert settings({**REGISTRY, "AAESTRO_EGRESS_MODE": "record"})["mode"] is EgressMode.RECORD
    with pytest.raises(AaestroError):
        settings({**REGISTRY, "AAESTRO_EGRESS_MODE": "off"})


def test_private_destinations_are_an_explicit_list():
    found = settings(
        {**REGISTRY, "AAESTRO_EGRESS_PRIVATE_DESTINATIONS": " fake-provider:8000, ,lab:9"}
    )

    assert found["private_destinations"] == frozenset({"fake-provider:8000", "lab:9"})
    assert settings(REGISTRY)["private_destinations"] == frozenset()


@pytest.mark.parametrize("key", ["AAESTRO_EGRESS_PORT", "AAESTRO_EGRESS_PROVIDER_PORT"])
@pytest.mark.parametrize("raw", ["http", "0", "65536", "-1"])
def test_a_listener_port_outside_1_to_65535_is_a_config_error(key, raw):
    with pytest.raises(AaestroError) as exc_info:
        settings({**REGISTRY, key: raw})

    assert (exc_info.value.code, exc_info.value.details["settings"]) == (ErrorCode.CFG_001, [key])


def test_listener_ports_default_and_accept_the_bounds():
    assert (settings(REGISTRY)["connect_port"], settings(REGISTRY)["provider_port"]) == (8080, 8081)
    assert settings({**REGISTRY, "AAESTRO_EGRESS_PORT": "65535"})["connect_port"] == 65535
    assert settings({**REGISTRY, "AAESTRO_EGRESS_PROVIDER_PORT": "1"})["provider_port"] == 1


def test_a_plaintext_provider_upstream_needs_the_switch_and_a_private_listing():
    """키를 실어 보내는 곳이다 — http 는 사설로 명시한 대역에, 스위치를 켰을 때만 (#302)."""
    plain = {**REGISTRY, "AAESTRO_EGRESS_ANTHROPIC_UPSTREAM": "http://fake-provider:8000"}
    listed = {**plain, "AAESTRO_EGRESS_PRIVATE_DESTINATIONS": "fake-provider:8000"}
    switch = {"AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM": "true"}

    for refused in (
        plain,
        listed,
        {**plain, **switch},
        {**listed, "AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM": "yes"},
    ):
        with pytest.raises(AaestroError) as exc_info:
            settings(refused)
        assert exc_info.value.code == ErrorCode.CFG_001

    allowed = settings({**listed, **switch})
    assert allowed["anthropic_upstream"] == "http://fake-provider:8000"
    assert settings(REGISTRY)["anthropic_upstream"] == "https://api.anthropic.com"


def test_a_public_provider_host_is_never_plaintext_whatever_the_settings():
    """운영 설정에 스위치가 섞여 들어가도 공인 호스트로 평문 키가 나가지 않는다 (#302)."""
    with pytest.raises(AaestroError):
        settings(
            {
                **REGISTRY,
                "AAESTRO_EGRESS_ANTHROPIC_UPSTREAM": "http://api.anthropic.com",
                "AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM": "true",
                "AAESTRO_EGRESS_PRIVATE_DESTINATIONS": "fake-provider:8000",
            }
        )


@pytest.mark.parametrize(
    "upstream",
    [
        "ftp://api.anthropic.com",
        "https://",
        "https://user:pw@api.anthropic.com",
        "https://api.anthropic.com?x=1",
        "https://api.anthropic.com#frag",
        "https://api.anthropic.com:0",
        "https://api.anthropic.com:99999",
    ],
)
def test_a_malformed_provider_upstream_is_a_config_error(upstream):
    with pytest.raises(AaestroError) as exc_info:
        settings({**REGISTRY, "AAESTRO_EGRESS_ANTHROPIC_UPSTREAM": upstream})

    assert exc_info.value.code == ErrorCode.CFG_001


def upstream_settings(where: str, url: str) -> dict[str, str]:
    """``url`` 을 upstream 으로 선언한 env — 평문도 받게 사설로 명시한다."""
    environ = {
        **REGISTRY,
        "AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM": "true",
        "AAESTRO_EGRESS_PRIVATE_DESTINATIONS": str(url_target(url)),
    }
    if where == "decision":
        jev = {"kind": "jev", "base_url": url, "locales": ["en"], "allow_plaintext": True}
        return {
            **environ,
            "AAESTRO_EGRESS_DECISION_PROVIDERS": json.dumps({"jev": jev}),
            "AAESTRO_EGRESS_DECISION_KEY_JEV": "sk-decision-key",
        }
    if where == "openai-compat":
        return {
            **environ,
            "AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM": url,
            "OPENAI_COMPAT_API_KEY": "sk-compat-key",
        }
    return {**environ, "AAESTRO_EGRESS_ANTHROPIC_UPSTREAM": url}


UPSTREAM_SETTING = {
    "anthropic": "AAESTRO_EGRESS_ANTHROPIC_UPSTREAM",
    "openai-compat": "AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM",
    "decision": "AAESTRO_EGRESS_DECISION_PROVIDERS",
}


def refused(environ: dict[str, str]) -> AaestroError:
    with pytest.raises(AaestroError) as exc_info:
        settings(environ)
    assert exc_info.value.code == ErrorCode.CFG_001
    return exc_info.value


@pytest.mark.parametrize("where", UPSTREAM_SETTING)
@pytest.mark.parametrize(
    "url",
    [
        *(
            f"{scheme}://{host}:8000"
            for scheme in ("https", "http")
            for host in (
                "a" * 64 + ".example",
                "a..b.example",
                "한" * 60 + ".example",
                "1..2",
                "1" * 64,
                "a［］x",
                "a［b.example",
                "ev\\105l.example",  # 해석기가 이스케이프를 풀어 다른 이름을 찾는다 (#1301)
            )
        ),
        # httpx 가 이름을 IDNA 2008 로 다시 읽는 https 에서만 실패한다 — 평문은 해석한 주소로 간다
        "https://☃.example",
        "https://xn--a.example",
        "https://XN--A.example",
        "https://xn--i-7iq.example",
    ],
)
def test_an_upstream_host_that_cannot_be_encoded_refuses_to_start(where, url):
    """받으면 요청마다 실패한다 (#1249) — 위치만 싣고 값은 싣지 않는다."""
    err = refused(upstream_settings(where, url))

    assert err.details == {"settings": [UPSTREAM_SETTING[where]]}
    assert "host name that cannot be encoded" in err.message
    assert ".example" not in chain_text(err)


@pytest.mark.parametrize("where", ["anthropic", "openai-compat"])
@pytest.mark.parametrize(
    "url",
    [
        "https://leaked.example/p\udcff",
        "http://leaked.example/p\udcff",
        "https://leaked.example/a\x01b",
        "https://leaked.example/" + "a" * 70_000,
        "https://leaked\n.example",
        "https://999.1.1.1",
        "https://[v1.a]",
    ],
    ids=["surrogate", "surrogate-http", "control", "too-long", "newline", "not-ipv4", "not-ipv6"],
)
def test_an_upstream_url_no_request_can_use_is_not_blamed_on_its_host_name(where, url):
    err = refused(upstream_settings(where, url))

    assert err.details == {"settings": [UPSTREAM_SETTING[where]]}
    assert "not a URL that requests can be sent to" in err.message
    assert "host name" not in err.message
    assert "leaked" not in chain_text(err)


@pytest.mark.parametrize("where", UPSTREAM_SETTING)
@pytest.mark.parametrize(
    "url",
    ["https://leaked.example?", "https://leaked.example/p?", "https://leaked.example#",
     "http://leaked.example?"],
)  # fmt: skip
def test_an_upstream_with_an_empty_query_or_fragment_refuses_to_start(where, url):
    """뒤에 붙인 API 경로가 쿼리 · 조각이 되어 키가 다른 경로로 나간다 (#1301)."""
    err = refused(upstream_settings(where, url))

    assert err.details == {"settings": [UPSTREAM_SETTING[where]]}
    # 결정 provider 는 설정 스키마가 먼저 거절한다 (#1312)
    expected = "not a valid providers mapping" if where == "decision" else "query or fragment"
    assert expected in err.message
    assert "leaked" not in chain_text(err)


async def reached(
    where: str, url: str, http: httpx.AsyncClient | None = None
) -> tuple[int, list[httpx.Request], list[str]]:
    """``url`` 로 기동한 프록시에 한 번 요청한다 — (상태 코드, 나간 요청, 해석한 이름)."""
    config = settings({"ANTHROPIC_API_KEY": "sk-anthropic-key", **upstream_settings(where, url)})
    sent: list[httpx.Request] = []
    resolved: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        request.url.raw_host.decode("ascii").encode("idna")  # TLS 가 서버 이름을 인코딩한다
        sent.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(b"{}"))

    async def resolver(host, port):
        resolved.append(host)
        return ["172.20.0.9"]

    registry = Registry()
    registry.allowed |= {"anthropic", "openai-compat", "jev"}
    app = create_provider_app(
        registry,
        provider_upstreams(config),
        decision_upstreams=decision_upstreams(config),
        http=http or httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
        resolver=resolver,
    )
    path = {
        "anthropic": "/anthropic/v1/messages",
        "openai-compat": "/openai-compat/v1/chat/completions",
        "decision": "/decision/jev/v1/systemone",
    }[where]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://egress"
    ) as client:
        headers = {"authorization": "Bearer cred-researcher"}
        response = await client.post(path, json={}, headers=headers)
    return response.status_code, sent, resolved


@pytest.mark.parametrize("where", UPSTREAM_SETTING)
@pytest.mark.parametrize(
    ("url", "host"),
    [
        *(
            (f"{scheme}://{host}:8000", f"{ascii_name}:8000")
            for scheme in ("https", "http")
            for host, ascii_name in (
                ("a" * 63 + ".example", "a" * 63 + ".example"),
                ("llm.example.", "llm.example."),
                ("fake_provider", "fake_provider"),
                ("한글.example", "xn--bj0bj06e.example"),
                ("xn--bcher-kva.example", "xn--bcher-kva.example"),
                ("10.0.0.5", "10.0.0.5"),
                ("[fd00::5]", "[fd00::5]"),
            )
        ),
        *(
            (f"https://{host}", host)
            for host in ("12345", "0x7f.1", "1.2.3", "1.2.3.4.", "1.")  # 숫자뿐이어도 이름이다
        ),
        # 평문은 해석한 주소로 가므로 httpx 가 되돌려 읽지 못하는 이름도 동작한다
        ("http://xn--a.example:8000", "xn--a.example:8000"),
        ("http://☃.example:8000", "xn--n3h.example:8000"),
        # #1249 이전에 동작하던 URL — urlsplit 이 공백 · 개행을 떼어 낸다
        (" http://llm.internal:8000", "llm.internal:8000"),
        ("http://llm.internal:8000\n", "llm.internal:8000"),
        ("\thttp://llm.in\nternal:80/", "llm.internal:80"),
    ],
)
async def test_an_upstream_that_starts_is_also_reached_by_a_request(where, url, host):
    """기동만 보면 요청마다 500 인 이름을 놓친다 (#1249)."""
    status, sent, resolved = await reached(where, url)

    assert status == 200
    assert [request.headers["host"] for request in sent] == [host]
    assert all(resolved), "빈 이름을 해석했다 — 해석기는 루프백을 준다"


# openai-compat 은 설정을 읽을 때 공백을 떼어 정상 URL 이 된다
@pytest.mark.parametrize("where", ["anthropic", "decision"])
async def test_a_leading_space_before_https_still_ends_as_a_bad_gateway(where):
    """httpx 는 이 URL 에서 호스트를 읽지 못한다 — 전과 같이 연결 없이 502 다 (#1249)."""
    # 진짜 전송 — 스킴이 비어 연결 · 해석 전에 거절한다
    status, _, resolved = await reached(where, " https://llm.example", httpx.AsyncClient())

    assert (status, resolved) == (502, [])


@pytest.mark.parametrize("url", ["https://a\u2100leaked.example", "https://[leaked"])
def test_an_unsplittable_upstream_is_a_config_error_without_its_value(url):
    """``urlsplit`` 이 던지는 값은 ``CFG_001`` 을 지나쳐 traceback 으로 나갔다 (#1249)."""
    with pytest.raises(AaestroError) as exc_info:
        settings({**REGISTRY, "AAESTRO_EGRESS_ANTHROPIC_UPSTREAM": url})

    assert exc_info.value.code == ErrorCode.CFG_001
    assert "leaked" not in chain_text(exc_info.value)


@pytest.mark.parametrize(
    "url",
    ["https://user:leaked@api.example:notaport", "https://user:leaked@api.example:99999"],
)
def test_a_bad_upstream_port_is_a_config_error_without_the_url(url):
    """포트 오류 메시지가 URL 을 통째로 실어 userinfo 의 자격이 로그로 나갔다 (#1302)."""
    with pytest.raises(AaestroError) as exc_info:
        settings({**REGISTRY, "AAESTRO_EGRESS_ANTHROPIC_UPSTREAM": url})

    assert exc_info.value.code == ErrorCode.CFG_001
    assert exc_info.value.details == {"settings": ["AAESTRO_EGRESS_ANTHROPIC_UPSTREAM"]}
    assert "leaked" not in chain_text(exc_info.value)
    assert "api.example" not in chain_text(exc_info.value)


async def test_when_one_part_ends_the_others_are_cancelled():
    cancelled = []

    async def forever(name):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(name)
            raise

    async def ends():
        return None

    await asyncio.wait_for(supervise(forever("connect"), forever("feed"), ends()), timeout=2)

    assert sorted(cancelled) == ["connect", "feed"]


async def test_a_failing_part_stops_the_rest_and_its_error_propagates():
    cancelled = []

    async def forever():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append("listener")
            raise

    async def feed_breaks():
        raise RuntimeError("feed broke")

    with pytest.raises(RuntimeError, match="feed broke"):
        await asyncio.wait_for(supervise(forever(), feed_breaks()), timeout=2)
    assert cancelled == ["listener"]


def test_remote_mcp_needs_the_declarations_and_an_explicit_credential_list():
    from aaestro.egress.__main__ import _mcp_routers

    bare = settings(REGISTRY)
    assert (bare["repo_root"], bare["mcp_tokens"]) == ("", frozenset())
    assert _mcp_routers(bare, access=None) == [], "선언 없이 원격 MCP 를 종단하지 않는다"

    found = settings(
        {**REGISTRY, "AAESTRO_REPO_ROOT": "/repo", "AAESTRO_EGRESS_MCP_TOKENS": " CORP_TOKEN, ,X"}
    )
    assert found["mcp_tokens"] == frozenset({"CORP_TOKEN", "X"})
    assert len(_mcp_routers(found, access=None)) == 1


@pytest.mark.parametrize(
    "name", ["ANTHROPIC_API_KEY", "OPENAI_COMPAT_API_KEY", "AAESTRO_ACCESS_ENFORCER_TOKEN"]
)
def test_proxy_held_secrets_cannot_be_listed_for_mcp_servers(name):
    """목록이 유일한 문이다 — 모델 키·레지스트리 자격을 넣으면 선언 하나로 외부로 나간다."""
    with pytest.raises(AaestroError) as exc_info:
        settings({**REGISTRY, "AAESTRO_EGRESS_MCP_TOKENS": f"CORP_TOKEN,{name}"})

    assert exc_info.value.code == ErrorCode.CFG_001


def test_the_session_key_survives_a_restart_but_differs_per_deployment_secret():
    from aaestro.egress.__main__ import session_key

    assert session_key("enforcer") == session_key("enforcer")
    assert session_key("enforcer") != session_key("other")


# --- OpenAI 호환 upstream (#361) ---------------------------------------------

COMPAT = {
    **REGISTRY,
    "AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM": "https://api.openai.com",
    "OPENAI_COMPAT_API_KEY": "sk-compat",
}


def test_openai_compat_is_not_terminated_unless_configured():
    """기본 주소가 없다 — 설정하지 않으면 그 provider 는 프록시에 없다."""
    from aaestro.egress.__main__ import provider_upstreams

    found = settings({**REGISTRY, "ANTHROPIC_API_KEY": "sk-ant-key"})

    assert (found["openai_compat_upstream"], found["openai_compat_key"]) == ("", "")
    assert sorted(provider_upstreams(found)) == ["anthropic"]


def test_openai_compat_upstream_carries_the_bearer_key_under_its_provider_name():
    from aaestro.access.model import ResourceKind
    from aaestro.egress.__main__ import provider_upstreams
    from aaestro.egress.providers import OPENAI_COMPAT_ENDPOINTS

    [(name, upstream)] = provider_upstreams(settings(COMPAT)).items()

    assert name == "openai-compat"
    assert (upstream.base_url, upstream.api_key) == ("https://api.openai.com", "sk-compat")
    assert (upstream.key_header, upstream.key_scheme) == ("authorization", "Bearer")
    # 판정 대상은 upstream 주소가 아니라 model 자원의 provider 이름이다 (#399)
    assert (upstream.resource, upstream.target) == (ResourceKind.MODEL, "openai-compat")
    assert upstream.endpoints == OPENAI_COMPAT_ENDPOINTS


@pytest.mark.parametrize(
    "partial",
    [
        {"AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM": "https://api.openai.com"},
        {"OPENAI_COMPAT_API_KEY": "sk-compat"},
    ],
)
def test_openai_compat_upstream_and_key_must_come_together(partial):
    """하나만 있으면 provider 가 조용히 빠지고, 에이전트는 호출할 때에야 404 를 본다."""
    with pytest.raises(AaestroError) as exc_info:
        settings({**REGISTRY, **partial})

    assert exc_info.value.code == ErrorCode.CFG_001
    assert "sk-compat" not in str(exc_info.value) + str(exc_info.value.details)


@pytest.mark.parametrize(
    "upstream",
    [
        "https://api.openai.com/v1",
        "https://api.openai.com/v1/",
        "https://gateway.example.com/llm/v1",
    ],
)
def test_openai_compat_upstream_ending_in_v1_is_refused_with_the_fix(upstream):
    """프록시가 v1/chat/completions 를 붙인다 — /v1 을 넣으면 /v1/v1/... 404 가 된다."""
    with pytest.raises(AaestroError) as exc_info:
        settings({**COMPAT, "AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM": upstream})

    assert exc_info.value.code == ErrorCode.CFG_001
    assert "remove /v1" in exc_info.value.message
    assert exc_info.value.details["settings"] == ["AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM"]


@pytest.mark.parametrize(
    "upstream",
    [
        "https://api.openai.com",
        "https://api.openai.com/",
        "https://gateway.example.com/llm",
        "https://gateway.example.com/api",
    ],
)
def test_openai_compat_upstream_with_a_path_prefix_is_accepted(upstream):
    found = settings({**COMPAT, "AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM": upstream})

    assert found["openai_compat_upstream"] == upstream


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "OPENAI_COMPAT_API_KEY"])
@pytest.mark.parametrize("blank", [" ", "\t", "  \n"])
def test_a_blank_provider_key_is_refused(name, blank):
    """공백뿐인 키는 "없음" 이 아니라 오설정이다 — 빈 자격을 실어 보내다 401 로 드러난다."""
    with pytest.raises(AaestroError) as exc_info:
        settings({**COMPAT, "ANTHROPIC_API_KEY": "sk-ant-key", name: blank})

    assert exc_info.value.code == ErrorCode.CFG_001
    assert exc_info.value.details["settings"] == [name]


def test_a_provider_key_loses_its_surrounding_whitespace():
    found = settings(
        {**COMPAT, "ANTHROPIC_API_KEY": " sk-ant-key\n", "OPENAI_COMPAT_API_KEY": "sk-compat "}
    )

    assert (found["anthropic_key"], found["openai_compat_key"]) == ("sk-ant-key", "sk-compat")


def test_the_anthropic_upstream_passes_its_protocol_headers():
    from aaestro.egress.__main__ import provider_upstreams
    from aaestro.egress.providers import ANTHROPIC_REQUEST_HEADERS, COMMON_REQUEST_HEADERS

    upstreams = provider_upstreams(settings({**COMPAT, "ANTHROPIC_API_KEY": "sk-ant-key"}))

    assert upstreams["anthropic"].request_headers == ANTHROPIC_REQUEST_HEADERS
    assert upstreams["openai-compat"].request_headers == COMMON_REQUEST_HEADERS


def test_openai_compat_upstream_follows_the_plaintext_rule():
    """anthropic upstream 과 같은 규칙이다 — 키를 실어 보내는 곳이라 http 는 명시한 사설 대역만."""
    plain = {**COMPAT, "AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM": "http://fake-provider:8000"}

    with pytest.raises(AaestroError) as exc_info:
        settings(plain)
    allowed = settings(
        {
            **plain,
            "AAESTRO_EGRESS_PRIVATE_DESTINATIONS": "fake-provider:8000",
            "AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM": "true",
        }
    )

    assert exc_info.value.details["settings"][0] == "AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM"
    assert allowed["openai_compat_upstream"] == "http://fake-provider:8000"


def test_remote_mcp_reads_the_configured_registry_roots(tmp_path, monkeypatch):
    """설정된 agents 루트가 기본과 달라도 프록시가 같은 선언을 본다 (#502)."""
    import aaestro.egress.mcp as mcp_module
    from aaestro.egress.__main__ import _mcp_routers

    seen = []
    real = mcp_module.McpUpstreams

    def recording(**kwargs):
        seen.append(kwargs["catalog"])
        return real(**kwargs)

    monkeypatch.setattr(mcp_module, "McpUpstreams", recording)
    env = {
        **REGISTRY,
        "AAESTRO_REPO_ROOT": str(tmp_path),
        "AAESTRO_REGISTRY_ROOT_AGENTS": "./alt/agents",
    }

    _mcp_routers(settings(env), access=None)

    assert seen[0].roots.agents == (tmp_path / "alt" / "agents").resolve()
    assert seen[0].roots.graphs == (tmp_path / "graphs").resolve()


@pytest.mark.parametrize(
    "extra",
    [
        {"AAESTRO_REGISTRY_ROOT_NOPE": "./x"},
        {"AAESTRO_REGISTRY_ROOT_AGENTS": " "},
    ],
)
def test_registry_root_env_refuses_unknown_or_empty(extra):
    with pytest.raises(AaestroError) as exc_info:
        settings({**REGISTRY, "AAESTRO_REPO_ROOT": "/repo", **extra})
    assert exc_info.value.code == "CFG_001"


def test_registry_root_env_without_repo_root_refuses():
    with pytest.raises(AaestroError):
        settings({**REGISTRY, "AAESTRO_REGISTRY_ROOT_AGENTS": "./alt/agents"})


def test_registry_root_env_with_blank_repo_root_refuses():
    env = {**REGISTRY, "AAESTRO_REPO_ROOT": " ", "AAESTRO_REGISTRY_ROOT_AGENTS": "./alt/agents"}
    with pytest.raises(AaestroError) as exc_info:
        settings(env)
    assert exc_info.value.code == "CFG_001"
