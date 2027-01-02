"""Declared memory permissions (#278)."""

from __future__ import annotations

from pathlib import Path

import pytest

from aaestro.access.baselines import MemoryBaseline
from aaestro.access.model import Mode
from aaestro.catalog import Catalog
from tests.fixtures.access import agent, group, write
from tests.fixtures.keys import (
    KEY_1,
    KEY_2,
    KEY_3,
    KEY_4,
    KEY_5,
    KEY_6,
    KEY_7,
    KEY_8,
    PERMISSION_AGENT,
    PLANNER,
    RESEARCH_PIPELINE,
    RESEARCHER,
)

WORKER, OUTSIDER, READER, LIBRARIAN, GHOST = KEY_1, KEY_2, KEY_3, KEY_4, KEY_5
QUIET, PLAIN, SNEAKY, DIRECT, TRIAGER = KEY_6, KEY_7, KEY_8, KEY_1, KEY_2


def with_spaces(document: dict, *aliases: str) -> dict:
    document["spec"]["memory"] = {
        "spaces": [{"ref": "memorysets/agent-longterm@0.2.0", "as": a} for a in aliases]
    }
    return document


@pytest.fixture
def baseline(tmp_path: Path) -> MemoryBaseline:
    write(
        tmp_path / "agents" / WORKER / "manifest.yaml",
        with_spaces(agent(WORKER, "research"), "longterm"),
    )
    write(tmp_path / "agents" / OUTSIDER / "manifest.yaml", agent(OUTSIDER))
    reader = with_spaces(agent(READER), "notes")
    reader["spec"]["memory"]["spaces"][0]["mode"] = "ro"
    write(tmp_path / "agents" / READER / "manifest.yaml", reader)
    write(tmp_path / "agents" / LIBRARIAN / "manifest.yaml", agent(LIBRARIAN))
    write(
        tmp_path / "groups" / "research.yaml",
        group(
            "research",
            {
                "memory": {
                    "spaces": [
                        {
                            "ref": "memorysets/domain-knowledge@0.2.0",
                            "as": "knowledge",
                            "mode": "rw",
                        },
                        {"ref": "memorysets/domain-knowledge@0.2.0", "as": "archive", "mode": "ro"},
                    ]
                }
            },
        ),
    )
    write(
        tmp_path / "groups" / "global.yaml",
        group(
            "global",
            {
                "memory": {
                    "spaces": [
                        {"ref": "memorysets/org-facts@0.2.0", "as": "org", "writers": [LIBRARIAN]}
                    ]
                }
            },
        ),
    )
    return MemoryBaseline(Catalog.under(tmp_path))


@pytest.mark.parametrize(
    ("who", "target", "mode", "allowed", "why"),
    [
        (WORKER, f"local:{WORKER}:longterm", Mode.RW, True, "자기 local space"),
        (WORKER, f"local:{WORKER}:diary", Mode.RO, False, "선언하지 않은 local space"),
        (READER, f"local:{READER}:notes", Mode.RO, True, "ro 로 선언한 local space 읽기"),
        (READER, f"local:{READER}:notes", Mode.RW, False, "ro 로 선언한 local space 쓰기"),
        (OUTSIDER, f"local:{WORKER}:longterm", Mode.RO, False, "남의 local space"),
        (WORKER, "group:research:knowledge", Mode.RW, True, "그룹 rw space"),
        (WORKER, "group:research:archive", Mode.RO, True, "그룹 ro space 읽기"),
        (WORKER, "group:research:archive", Mode.RW, False, "그룹 ro space 쓰기"),
        (OUTSIDER, "group:research:knowledge", Mode.RO, False, "비멤버는 읽기도 못 한다"),
        (OUTSIDER, "global:global:org", Mode.RO, True, "전역은 모두 읽는다"),
        (OUTSIDER, "global:global:org", Mode.RW, False, "writers 밖의 전역 쓰기"),
        (LIBRARIAN, "global:global:org", Mode.RW, True, "writers 의 전역 쓰기"),
        (WORKER, "global:research:org", Mode.RO, False, "global 이 아닌 소유자"),
        (WORKER, "run:r-1:scratch", Mode.RO, False, "run space 는 신원만으로 판정하지 않는다"),
        (WORKER, "longterm", Mode.RO, False, "별칭은 대상이 아니다"),
        (GHOST, "global:global:org", Mode.RO, False, "없는 에이전트"),
    ],
)
def test_declarations_decide_memory(baseline, who, target, mode, allowed, why):
    assert baseline.allows(who, target, mode) is allowed, why


@pytest.mark.parametrize(
    ("who", "target"),
    [
        (WORKER, f"local:{WORKER}:longterm\n"),
        (WORKER, "group:research:knowledge\n"),
        (OUTSIDER, "global:global:org\n"),
    ],
)
def test_a_target_with_a_trailing_newline_is_not_the_same_space(baseline, who, target):
    """`$` 는 끝 개행 앞에서도 맞는다 — 개행 붙은 대상이 원래 space 로 판정되면 안 된다 (#622)."""
    assert baseline.allows(who, target.rstrip("\n"), Mode.RO) is True
    assert baseline.allows(who, target, Mode.RO) is False


def test_a_declaration_change_is_read_on_the_next_decision(baseline, tmp_path):
    """재시작 없이 — 그룹 space 를 ro 로 강등하면 다음 판정부터 쓰기가 없다."""
    assert baseline.allows(WORKER, "group:research:knowledge", Mode.RW)

    write(
        tmp_path / "groups" / "research.yaml",
        group(
            "research",
            {
                "memory": {
                    "spaces": [
                        {
                            "ref": "memorysets/domain-knowledge@0.2.0",
                            "as": "knowledge",
                            "mode": "ro",
                        }
                    ]
                }
            },
        ),
    )

    assert not baseline.allows(WORKER, "group:research:knowledge", Mode.RW)
    assert baseline.allows(WORKER, "group:research:knowledge", Mode.RO)


# --- 이그레스 (#293) ------------------------------------------------------------------


def egress_workspace(tmp_path: Path) -> Catalog:
    researcher = agent(RESEARCHER)
    researcher["spec"]["runtime"] = {"egress": ["api.search.example.com", "feeds.example.com:8443"]}
    researcher["spec"]["mcp"] = {
        "servers": [
            {
                "name": "corp",
                "transport": "streamable-http",
                "url": "https://mcp.corp.example.com/s",
            },
            {"name": "lab", "transport": "streamable-http", "url": "http://lab.internal:9000/mcp"},
        ]
    }
    write(tmp_path / "agents" / RESEARCHER / "manifest.yaml", researcher)
    write(tmp_path / "agents" / QUIET / "manifest.yaml", agent(QUIET))
    return Catalog.under(tmp_path)


@pytest.mark.parametrize(
    ("who", "target", "allowed", "why"),
    [
        (RESEARCHER, "api.search.example.com", True, "매니페스트에 선언한 목적지"),
        (RESEARCHER, "feeds.example.com:8443", True, "포트까지 선언한 목적지"),
        (RESEARCHER, "feeds.example.com", False, "선언한 포트가 아닌 443"),
        (RESEARCHER, "api.anthropic.com", False, "모델 provider 는 egress 가 아니다 (#399)"),
        (RESEARCHER, "mcp.corp.example.com", True, "external MCP 서버 호스트"),
        (RESEARCHER, "lab.internal:9000", True, "비표준 포트의 MCP 서버"),
        (RESEARCHER, "evil.example.com", False, "선언 밖"),
        (QUIET, "api.search.example.com", False, "남의 선언은 내 권한이 아니다"),
        (QUIET, "api.anthropic.com", False, "provider 선언이 CONNECT 터널을 열지 않는다"),
        (GHOST, "api.anthropic.com", False, "없는 에이전트"),
    ],
)
def test_declarations_decide_egress(tmp_path, who, target, allowed, why):
    from aaestro.access.baselines import EgressBaseline

    assert EgressBaseline(egress_workspace(tmp_path)).allows(who, target, None) is allowed, why


def test_the_target_name_drops_only_the_https_port():
    from aaestro.access.baselines import egress_target

    assert egress_target("API.Example.com.", 443) == "api.example.com"
    assert egress_target("api.example.com", 8443) == "api.example.com:8443"


def test_a_broken_mcp_url_that_slipped_past_validation_does_not_break_decisions(tmp_path):
    """선언 검증을 거치지 않고 들어온 값에도 판정이 터지지 않는다 — 그 목적지가 없는 것으로."""
    from aaestro.access.baselines import EgressBaseline
    from aaestro.core.manifest import McpServerSpec

    write(tmp_path / "agents" / RESEARCHER / "manifest.yaml", agent(RESEARCHER))
    manifest = Catalog.under(tmp_path).agent(RESEARCHER)
    broken = McpServerSpec.model_construct(
        name="corp", transport="streamable-http", url="https://x:99999/"
    )
    mcp = manifest.spec.mcp.model_copy(update={"servers": (broken,)})
    manifest = manifest.model_copy(update={"spec": manifest.spec.model_copy(update={"mcp": mcp})})

    declared = EgressBaseline.declared(manifest)

    assert declared == frozenset()


# --- 원격 MCP 도구 (#282) ---------------------------------------------------------------


def mcp_workspace(tmp_path: Path) -> Catalog:
    researcher = agent(RESEARCHER)
    researcher["spec"]["mcp"] = {
        "servers": [
            {"name": "corp", "transport": "streamable-http", "url": "https://mcp.corp.example/s"},
            {
                "name": "lab",
                "transport": "streamable-http",
                "url": "http://lab.internal:9000/mcp",
                "allowed_tools": ["read"],
            },
            {"name": "fs", "transport": "stdio", "command": ["mcp-server-fs"]},
            {
                "name": "browser",
                "transport": "streamable-http",
                "sidecar": {"image": "mcp/playwright:1.2.0"},
                "allowed_tools": ["navigate"],
            },
        ]
    }
    write(tmp_path / "agents" / RESEARCHER / "manifest.yaml", researcher)
    write(tmp_path / "agents" / QUIET / "manifest.yaml", agent(QUIET))
    return Catalog.under(tmp_path)


@pytest.mark.parametrize(
    ("who", "target", "allowed", "why"),
    [
        (RESEARCHER, "corp/search", True, "allowed_tools 없는 원격 서버의 도구"),
        (RESEARCHER, "lab/read", True, "allowed_tools 에 있는 도구"),
        (RESEARCHER, "lab/write", False, "allowed_tools 밖의 도구"),
        (RESEARCHER, "fs/read_file", False, "stdio 서버는 프록시가 보지 않는다"),
        (RESEARCHER, "browser/navigate", True, "사이드카도 프록시가 종단한다 (#304)"),
        (RESEARCHER, "browser/evaluate", False, "사이드카의 allowed_tools 밖"),
        (RESEARCHER, "ghost/search", False, "선언하지 않은 서버"),
        (RESEARCHER, "corp", False, "도구 이름이 없는 대상"),
        (RESEARCHER, "/search", False, "서버 이름이 없는 대상"),
        (QUIET, "corp/search", False, "남의 선언"),
        (GHOST, "corp/search", False, "없는 에이전트"),
    ],
)
def test_declarations_decide_remote_mcp_tools(tmp_path, who, target, allowed, why):
    from aaestro.access.baselines import McpToolBaseline

    assert McpToolBaseline(mcp_workspace(tmp_path)).allows(who, target, None) is allowed, why


@pytest.mark.parametrize(
    ("url", "target"),
    [
        ("https://mcp.corp.example/s", "mcp.corp.example"),
        ("http://lab.internal:9000/mcp", "lab.internal:9000"),
        ("http://lab.internal/mcp", "lab.internal:80"),
        ("https://MCP.Corp.example.:443/s", "mcp.corp.example"),
        ("https://[2001:DB8::1]:8443/s", "[2001:db8::1]:8443"),
        # 판정은 해석 · 연결하는 이름으로 한다 (#1249)
        ("https://ｅvil.example/s", "evil.example"),
        ("https://evil。example:8443/s", "evil.example:8443"),
        ("https://１２７.0.0.1/s", "127.0.0.1"),
        ("https://straße.example/s", "strasse.example"),
        ("https://한글.example/s", "xn--bj0bj06e.example"),
        ("https://a¨b.example/s", None),  # NFKC 로 공백이 든다 — 레지스트리가 받지 않는 대상
        ("https://a b.example/s", None),
        ("https://a［evil.example/s", None),
        ("https://a［］x/s", None),
        ("https://a..b/s", None),
        ("https://a］b.example/s", None),
        ("https://93.184.216.34./s", None),  # 해석기는 주소가 아니라 이름으로 묻는다 (#1312)
        ("https://0x5db8d822.:8443/s", None),
        ("https://1.2.3.4.example./s", "1.2.3.4.example"),
        ("https://[v1.a:b]/s", None),  # IPvFuture — 해석기가 읽지 못하고 회수할 수도 없다 (#1312)
        ("https://[fe80::1%é]/s", None),
        ("https://ev\\105l.example/s", None),  # 해석기는 evil.example 을 찾는다 (#1301)
        ("https://[broken/s", None),
        ("https://x:99999/", None),
        ("https:///nohost", None),
    ],
)
def test_url_target_names_a_remote_server_like_the_egress_declaration(url, target):
    from aaestro.access.baselines import url_target

    assert url_target(url) == target


# --- 선언 목록 (#283) — 화면이 보이는 기본 권한은 판정과 같아야 한다 ---------------------------


def test_the_declared_memory_list_is_exactly_what_the_declarations_allow(baseline):
    listed = baseline.declared_for(WORKER)

    assert listed == [
        (f"local:{WORKER}:longterm", Mode.RW),
        ("group:research:knowledge", Mode.RW),
        ("group:research:archive", Mode.RO),
        ("global:global:org", Mode.RO),
    ]
    for target, mode in listed:
        assert baseline.allows(WORKER, target, mode), target
        if mode is Mode.RO:
            assert not baseline.allows(WORKER, target, Mode.RW), f"{target} 는 쓰기도 된다"
    assert ("global:global:org", Mode.RW) in baseline.declared_for(LIBRARIAN)
    assert baseline.declared_for(GHOST) == []


def test_the_declared_remote_tools_list_the_server_or_its_allowed_tools(tmp_path):
    from aaestro.access.baselines import McpToolBaseline

    declared = McpToolBaseline(mcp_workspace(tmp_path))

    assert declared.declared_for(RESEARCHER) == [
        ("corp/*", None),
        ("lab/read", None),
        ("browser/navigate", None),
    ]
    assert declared.allows(RESEARCHER, "lab/read", None)
    assert declared.declared_for(QUIET) == [] and declared.declared_for(GHOST) == []


def test_the_declared_egress_list_is_what_egress_decisions_allow(tmp_path):
    from aaestro.access.baselines import EgressBaseline

    declared = EgressBaseline(egress_workspace(tmp_path))
    listed = declared.declared_for(RESEARCHER)

    assert ("feeds.example.com:8443", None) in listed
    assert all(declared.allows(RESEARCHER, target, None) for target, _ in listed)
    assert declared.declared_for(GHOST) == []


def test_the_declared_callees_are_the_deployed_connections_and_the_stewards():
    from aaestro.access.baselines import A2ABaseline
    from aaestro.access.store import InMemoryAccessStore
    from tests.unit.access.test_tickets import REPO_ROOT

    catalog = Catalog.under(REPO_ROOT)
    store = InMemoryAccessStore()
    declared = A2ABaseline(catalog, store, stewards=frozenset({PERMISSION_AGENT}))
    assert declared.declared_for(RESEARCHER) == [(PERMISSION_AGENT, None)]

    from aaestro.access.registry import AccessRegistry

    AccessRegistry(store=store, catalog=catalog).issue_identity(
        RESEARCHER, "dep-1", graph=RESEARCH_PIPELINE
    )
    listed = declared.declared_for(RESEARCHER)

    assert listed == [(PERMISSION_AGENT, None), (PLANNER, None)]
    assert all(declared.allows(RESEARCHER, callee, None) for callee, _ in listed)
    assert declared.declared_for(PERMISSION_AGENT) == [], "권한 에이전트가 자신을 부른다"


# --- fallback provider 의 이그레스 선언 (#358) ------------------------------------------


def _with_fallback(name: str, provider: str) -> dict:
    document = agent(name)
    document["spec"]["model"]["fallbacks"] = [
        {"provider": provider, "name": "m", "on": ["server_error"]}
    ]
    return document


def test_a_fallback_provider_is_declared_for_the_model_termination(tmp_path):
    """빠지면 전환한 호출을 프록시가 거부한다 — 선언 목록과 판정 둘 다 본다 (#358, #399)."""
    from aaestro.access.baselines import EgressBaseline, ModelBaseline

    write(
        tmp_path / "agents" / PLANNER / "manifest.yaml",
        _with_fallback(PLANNER, "openai-compat"),
    )
    write(tmp_path / "agents" / PLAIN / "manifest.yaml", agent(PLAIN))
    catalog = Catalog.under(tmp_path)
    baseline = ModelBaseline(catalog)

    assert ModelBaseline.declared(catalog.agent(PLANNER)) == {"anthropic", "openai-compat"}
    assert baseline.allows(PLANNER, "openai-compat", None) is True
    # 남의 fallback 은 내 권한이 아니다
    assert baseline.allows(PLAIN, "openai-compat", None) is False
    # 모델 provider 는 egress 판정 공간에 들어가지 않는다
    assert EgressBaseline.declared(catalog.agent(PLANNER)) == frozenset()


def test_runtime_egress_does_not_declare_a_model_provider(tmp_path):
    """egress 에 provider 의 호스트를 적어도 운영자 키를 쓰는 종단은 열리지 않는다 (#399)."""
    from aaestro.access.baselines import ModelBaseline

    sneaky = agent(SNEAKY)
    sneaky["spec"]["model"] = {"provider": "openai-compat", "name": "m"}
    sneaky["spec"]["runtime"] = {"egress": ["api.anthropic.com", "openai-compat.invalid"]}
    write(tmp_path / "agents" / SNEAKY / "manifest.yaml", sneaky)
    baseline = ModelBaseline(Catalog.under(tmp_path))

    assert baseline.allows(SNEAKY, "anthropic", None) is False
    assert baseline.declared_for(SNEAKY) == [("openai-compat", None)]
    assert baseline.allows(GHOST, "anthropic", None) is False


def test_a_subscription_agent_declares_no_model_termination_but_keeps_its_hosts(tmp_path):
    """구독 직결 (#1099) 은 프록시 종단을 쓰지 않는다 — 열어 두면 신원으로 운영자 키를 쓴다."""
    from aaestro.access.baselines import EgressBaseline, ModelBaseline

    direct = agent(DIRECT)
    direct["spec"]["model"]["credential"] = "subscription"
    direct["spec"]["entrypoint"] = "agent:Custom"
    direct["spec"]["runtime"] = {"egress": ["api.anthropic.com"]}
    write(tmp_path / "agents" / DIRECT / "manifest.yaml", direct)
    catalog = Catalog.under(tmp_path)

    assert ModelBaseline(catalog).allows(DIRECT, "anthropic", None) is False
    assert EgressBaseline(catalog).allows(DIRECT, "api.anthropic.com", None) is True


def test_an_unknown_fallback_provider_is_silently_left_out_of_the_declaration(tmp_path):
    """프록시가 종단하지 않는 provider 는 선언에서 빠질 뿐 판정이 터지지 않는다 (검증은 배포가)."""
    from aaestro.access.baselines import ModelBaseline

    write(tmp_path / "agents" / PLANNER / "manifest.yaml", _with_fallback(PLANNER, "mystery"))
    catalog = Catalog.under(tmp_path)

    declared = ModelBaseline.declared(catalog.agent(PLANNER))

    assert declared == frozenset({"anthropic"})


def test_only_spec_decision_declares_a_decision_provider(tmp_path):
    """결정 provider 종단은 ``decision`` 판정이다 — 선언한 에이전트만, egress 로는 아니다 (#740)."""
    from aaestro.access.baselines import DecisionBaseline, EgressBaseline

    deciding = agent(TRIAGER)
    deciding["spec"]["decision"] = {
        "provider": "jev",
        "model": "jev-1.13",
        "sets": [{"ref": "decisionsets/triage@0.1.0", "as": "triage"}],
    }
    write(tmp_path / "agents" / TRIAGER / "manifest.yaml", deciding)
    sneaky = agent(SNEAKY)
    sneaky["spec"]["runtime"] = {"egress": ["jev.decision.invalid"]}
    write(tmp_path / "agents" / SNEAKY / "manifest.yaml", sneaky)
    catalog = Catalog.under(tmp_path)
    baseline = DecisionBaseline(catalog)

    assert baseline.allows(TRIAGER, "jev", None) is True
    assert baseline.allows(TRIAGER, "posek", None) is False
    assert baseline.declared_for(TRIAGER) == [("jev", None)]
    assert baseline.allows(SNEAKY, "jev", None) is False
    assert baseline.declared_for(SNEAKY) == []
    assert baseline.allows(GHOST, "jev", None) is False
    # 결정 provider 는 egress 판정 공간에 들어가지 않는다
    assert EgressBaseline.declared(catalog.agent(TRIAGER)) == frozenset()


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        # 같은 이름이면 더하지 않는다 — 포트 · 대소문자는 이름이 아니다
        ("https://mcp.corp.example/s", {}),
        ("https://MCP.Corp.example:8443/s", {}),
        ("http://lab.internal/mcp", {}),
        ("https://[2001:db8::1]:8443/s", {}),
        ("https://[2001:DB8::1]/s", {}),
        ("http://[2001:db8::1]:80", {}),
        ("HTTPS://api.example:443?q", {}),
        ("http://api.example:443/", {}),
        # 다르면 판정하는 이름을 함께
        ("https://ｅvil.example/mcp", {"connects_to": "evil.example"}),
        ("http://한글.example/mcp", {"connects_to": "xn--bj0bj06e.example:80"}),
        ("https://1572395042:8443/", {"connects_to": "93.184.216.34:8443"}),
        ("https://api.example./", {"connects_to": "api.example"}),
        # 파서가 지우거나 바꾼 글자도 적힌 차이다
        (
            "https://good.example\n.evil.example/m",
            {"connects_to": "good.example.evil.example"},
        ),
        ("https://ev\til.example/m", {"connects_to": "evil.example"}),
        ("https:\n//evil.example/m", {"connects_to": "evil.example"}),
        ("https://ban\u212a.example/", {"connects_to": "bank.example"}),
        ("https://ev\u00adil.example/", {"connects_to": "evil.example"}),
        ("https://e vil.example/", {"connects_to": None}),
        # 바꿀 수 없으면 그 사실을
        ("https://a..b/s", {"connects_to": None}),
        (f"https://{'가' * 64}.example/s", {"connects_to": None}),
        ("https://1.2.3.4./", {"connects_to": None}),
    ],
)
def test_connects_to_names_the_decided_host_only_when_it_differs(written, shown):
    from aaestro.access.baselines import connects_to

    assert connects_to(written) == shown
