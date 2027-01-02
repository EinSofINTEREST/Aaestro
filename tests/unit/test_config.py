"""Unit tests for configuration loading.

잘못된 설정으로는 기동하지 않는다 — 런타임 중에 발견되는 설정 오류는 이미 늦다.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from aaestro.config import (
    ENV_PREFIX,
    AaestroConfig,
    RuntimeConfig,
    env_overrides,
    load_config,
    merge,
)
from aaestro.core.errors import AaestroError, ErrorCategory

REPO_CONFIGS = Path(__file__).resolve().parents[2] / "configs"


def write(tmp_path: Path, body: str, environment: str = "dev") -> Path:
    """설정 파일을 만든다."""
    (tmp_path / f"{environment}.yaml").write_text(body, encoding="utf-8")
    return tmp_path


# --- 배포되는 설정 파일 ---------------------------------------------------------


@pytest.mark.parametrize("environment", ["dev", "staging", "prod", "site"])
def test_shipped_configs_are_valid(environment):
    """저장소에 실린 설정이 스키마를 통과해야 한다."""
    config = load_config(environment, config_dir=REPO_CONFIGS, environ={})

    assert isinstance(config, AaestroConfig)


def test_environments_differ_where_intended():
    """환경별 차이가 실제로 반영되는지 — 파일이 복사본으로 남지 않게."""
    dev = load_config("dev", config_dir=REPO_CONFIGS, environ={})
    prod = load_config("prod", config_dir=REPO_CONFIGS, environ={})

    assert dev.orchestrator.checkpointer == "memory"
    assert prod.orchestrator.checkpointer == "postgres"
    assert dev.observability.log_format == "pretty"
    assert prod.observability.log_format == "json"


# --- 기본값 -------------------------------------------------------------------


def test_empty_config_uses_defaults(tmp_path):
    """운영자는 바꾸고 싶은 것만 적는다."""
    config = load_config("dev", config_dir=write(tmp_path, ""), environ={})

    assert config.runtime.network == "aaestro-net"
    assert config.orchestrator.max_concurrent_runs == 10


def test_partial_section_keeps_sibling_defaults(tmp_path):
    """섹션 하나를 덮어써도 나머지 키가 사라지면 안 된다."""
    directory = write(tmp_path, "runtime:\n  network: custom-net\n")

    config = load_config("dev", config_dir=directory, environ={})

    assert config.runtime.network == "custom-net"
    assert config.runtime.agent_base_image == "aaestro/agent-base:0.1.0"


def test_registry_roots_cover_every_ref_type():
    """해석 루트가 빠진 ref 타입은 배포 검증에서 터진다."""
    roots = AaestroConfig().registry.roots

    declared = set(roots.model_dump())
    assert {"skillsets", "promptsets", "memorysets", "agents", "graphs"} <= declared
    # groups 는 ref 타입이 아니라 선언 루트다 — agents 루트에서 유도하면 agents 를
    # 옮길 때 그룹 조회가 엉뚱한 곳을 본다 (#247 리뷰)
    assert "groups" in declared


# --- 실패 경로 ----------------------------------------------------------------


def test_missing_file_is_cfg_001(tmp_path):
    with pytest.raises(AaestroError) as exc_info:
        load_config("absent", config_dir=tmp_path, environ={})

    assert exc_info.value.code == "CFG_001"
    assert exc_info.value.category is ErrorCategory.CONFIG


def test_unparseable_yaml_is_cfg_001(tmp_path):
    directory = write(tmp_path, "runtime: [unclosed\n")

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=directory, environ={})

    assert exc_info.value.code == "CFG_001"


def test_non_mapping_root_is_rejected(tmp_path):
    directory = write(tmp_path, "- just\n- a list\n")

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=directory, environ={})

    assert exc_info.value.code == "CFG_001"


def test_schema_violation_reports_the_field(tmp_path):
    """어느 필드가 왜 틀렸는지 알려주지 않으면 운영자가 고칠 수 없다."""
    directory = write(tmp_path, "orchestrator:\n  max_concurrent_runs: 0\n")

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=directory, environ={})

    fields = [e["field"] for e in exc_info.value.details["errors"]]
    assert "orchestrator.max_concurrent_runs" in fields


def test_unknown_checkpointer_is_rejected(tmp_path):
    directory = write(tmp_path, "orchestrator:\n  checkpointer: mystery\n")

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=directory, environ={})

    assert exc_info.value.code == "CFG_001"


# --- 스키마 규칙 --------------------------------------------------------------


def test_host_network_is_rejected():
    """호스트 네트워크 모드는 격리를 무력화한다."""
    with pytest.raises(ValueError, match="host"):
        RuntimeConfig(network="host")


def test_health_timeout_beyond_interval_is_rejected():
    """타임아웃이 주기보다 길면 확인이 밀려 상태 판정이 늦어진다."""
    with pytest.raises(ValueError, match="interval_s"):
        AaestroConfig.model_validate(
            {"runtime": {"health_check": {"interval_s": 3, "timeout_s": 10}}}
        )


def test_inverted_idle_delays_are_rejected():
    """min 이 max 보다 크면 backoff 가 진행되지 않는다."""
    with pytest.raises(ValueError, match="idle_min_delay_s"):
        AaestroConfig.model_validate(
            {
                "orchestrator": {
                    "service_defaults": {"idle_min_delay_s": 900, "idle_max_delay_s": 60}
                }
            }
        )


def test_inverted_port_range_is_rejected():
    with pytest.raises(ValueError, match="ascending"):
        AaestroConfig.model_validate({"protocols": {"a2a": {"port_range": [9199, 9100]}}})


def test_privileged_port_range_is_rejected():
    """1024 미만은 root 권한이 필요하다 — non-root 컨테이너가 바인딩할 수 없다."""
    with pytest.raises(ValueError, match="privileged"):
        AaestroConfig.model_validate({"protocols": {"a2a": {"port_range": [80, 443]}}})


def test_privileged_metrics_port_is_rejected():
    with pytest.raises(ValueError):
        AaestroConfig.model_validate({"observability": {"metrics_port": 80}})


# --- 환경변수 오버라이드 --------------------------------------------------------


def test_env_override_replaces_a_value(tmp_path):
    """컨테이너 배포에서 파일을 다시 굽지 않고 조정할 수 있어야 한다."""
    directory = write(tmp_path, "runtime:\n  network: from-file\n")

    config = load_config(
        "dev", config_dir=directory, environ={f"{ENV_PREFIX}RUNTIME__NETWORK": "from-env"}
    )

    assert config.runtime.network == "from-env"


def test_env_override_coerces_numbers():
    """숫자가 문자열로 남으면 스키마 검증에서 터진다."""
    overrides = env_overrides({f"{ENV_PREFIX}ORCHESTRATOR__NODE_TIMEOUT_S": "42.5"})

    assert overrides == {"orchestrator": {"node_timeout_s": 42.5}}


def test_env_override_coerces_booleans():
    overrides = env_overrides({f"{ENV_PREFIX}RUNTIME__ENABLED": "true"})

    assert overrides == {"runtime": {"enabled": True}}


def test_env_override_handles_deep_nesting():
    overrides = env_overrides({f"{ENV_PREFIX}RUNTIME__HEALTH_CHECK__INTERVAL_S": "20"})

    assert overrides == {"runtime": {"health_check": {"interval_s": 20}}}


def test_nested_override_keeps_sibling_file_values(tmp_path):
    directory = write(
        tmp_path,
        "runtime:\n  health_check:\n    interval_s: 10\n    unhealthy_threshold: 7\n",
    )

    config = load_config(
        "dev",
        config_dir=directory,
        environ={f"{ENV_PREFIX}RUNTIME__HEALTH_CHECK__INTERVAL_S": "20"},
    )

    assert config.runtime.health_check.interval_s == 20
    assert config.runtime.health_check.unhealthy_threshold == 7


def test_unrelated_env_vars_are_ignored():
    assert env_overrides({"PATH": "/usr/bin", "HOME": "/root"}) == {}


def test_malformed_override_key_is_ignored():
    """AAESTRO_ 만 있거나 빈 구간이 있는 키는 무시한다."""
    assert env_overrides({ENV_PREFIX: "x", f"{ENV_PREFIX}RUNTIME__": "y"}) == {}


# --- 런타임 env 와의 분리 (#182) -------------------------------------------
# 컨테이너에 주입되는 AAESTRO_* 런타임 env 가 설정 키로 오인되면, 그 환경에서
# load_config 가 통째로 실패한다


@pytest.mark.parametrize(
    "name",
    ["AGENT_TOKEN", "A2A_PORT", "MANIFEST", "EXECUTOR", "MEMORY_TOKEN", "METRICS_PORT"],
)
def test_runtime_env_is_not_a_config_override(name):
    """컨테이너가 주입하는 env 는 설정 키가 아니다 — 구분자가 없다."""
    assert env_overrides({f"{ENV_PREFIX}{name}": "value"}) == {}


def test_config_loads_inside_a_container_environment(tmp_path):
    """compose 가 주입하는 조합 그대로 — 여기서 깨지면 컨테이너가 뜨지 않는다."""
    (tmp_path / "dev.yaml").write_text("memory:\n  backend: sqlite\n", encoding="utf-8")

    config = load_config(
        "dev",
        config_dir=tmp_path,
        environ={
            f"{ENV_PREFIX}AGENT_TOKEN": "e2e-token",
            f"{ENV_PREFIX}A2A_PORT": "19102",
            f"{ENV_PREFIX}MEMORY_URL": "http://memory:8090",
            f"{ENV_PREFIX}MEMORY_TOKEN": "opaque",
            f"{ENV_PREFIX}METRICS_PORT": "9090",
        },
    )

    assert config.memory.backend == "sqlite"


def test_a_runtime_env_does_not_shadow_its_section():
    """AAESTRO_MEMORY_TOKEN 이 memory 섹션 옆에 앉으면 설정이 오염된다."""
    overrides = env_overrides(
        {f"{ENV_PREFIX}MEMORY_TOKEN": "opaque", f"{ENV_PREFIX}MEMORY__BACKEND": "postgres"}
    )

    assert overrides == {"memory": {"backend": "postgres"}}


def test_override_can_introduce_a_new_section():
    overrides = env_overrides({f"{ENV_PREFIX}MEMORY__BACKEND": "postgres"})

    assert overrides == {"memory": {"backend": "postgres"}}


def test_invalid_override_still_fails_validation(tmp_path):
    """환경변수로도 스키마를 우회할 수 없다."""
    directory = write(tmp_path, "")

    with pytest.raises(AaestroError) as exc_info:
        load_config(
            "dev",
            config_dir=directory,
            environ={f"{ENV_PREFIX}ORCHESTRATOR__CHECKPOINTER": "mystery"},
        )

    assert exc_info.value.code == "CFG_001"


@pytest.mark.parametrize(
    "environ",
    [
        {f"{ENV_PREFIX}RUNTIME": "x", f"{ENV_PREFIX}RUNTIME__NETWORK": "net"},
        {f"{ENV_PREFIX}RUNTIME__NETWORK": "net", f"{ENV_PREFIX}RUNTIME": "x"},
    ],
    ids=["parent-first", "child-first"],
)
def test_deep_key_wins_regardless_of_iteration_order(environ):
    """순회 순서에 좌우되면 같은 환경에서 결과가 달라진다."""
    assert env_overrides(environ) == {"runtime": {"network": "net"}}


def test_unknown_config_key_is_rejected(tmp_path):
    """오타를 조용히 무시하면 운영자는 설정이 반영된 줄 안다."""
    directory = write(tmp_path, "runtime:\n  netwrok: typo-net\n")

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=directory, environ={})

    assert exc_info.value.code == "CFG_001"
    assert any("netwrok" in e["field"] for e in exc_info.value.details["errors"])


def test_unknown_env_override_key_is_rejected(tmp_path):
    """환경변수 오타도 마찬가지로 잡혀야 한다."""
    directory = write(tmp_path, "")

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=directory, environ={f"{ENV_PREFIX}RUNTIME__NETWROK": "typo"})

    assert exc_info.value.code == "CFG_001"


# --- merge --------------------------------------------------------------------


def test_merge_is_deep():
    base = {"a": {"b": 1, "c": 2}}

    assert merge(base, {"a": {"b": 9}}) == {"a": {"b": 9, "c": 2}}


def test_merge_does_not_mutate_the_base():
    base = {"a": {"b": 1}}

    merge(base, {"a": {"b": 2}})

    assert base == {"a": {"b": 1}}


def test_merge_replaces_a_mapping_with_a_scalar():
    assert merge({"a": {"b": 1}}, {"a": 5}) == {"a": 5}


# --- 권한 레지스트리 설정 (#277) ----------------------------------------------------


@pytest.mark.parametrize(
    "target", [":memory:", "file::memory:?cache=shared", "file:memdb1?mode=memory&cache=shared"]
)
def test_the_access_store_must_be_a_file(target):
    from aaestro.config import OrchestratorConfig

    with pytest.raises(ValueError, match="access_store must be a file path"):
        OrchestratorConfig(access_store=target)


@pytest.mark.parametrize(
    "target", [":memory:", "file::memory:?cache=shared", "file:memdb1?mode=memory&cache=shared"]
)
def test_session_store_in_memory_target_is_rejected(target):
    from aaestro.config import OrchestratorConfig

    with pytest.raises(ValueError, match="session_store must be a file path"):
        OrchestratorConfig(session_store=target)


def test_session_store_file_path_is_accepted_and_defaults_to_off():
    from aaestro.config import OrchestratorConfig

    assert OrchestratorConfig().session_store is None
    assert OrchestratorConfig(session_store="var/sessions.db").session_store == "var/sessions.db"


def test_the_enforcer_token_must_differ_from_the_control_token():
    """같으면 강제 지점이 운영자 권한을 덤으로 갖는다."""
    from aaestro.config import OrchestratorConfig

    with pytest.raises(ValueError, match="must differ"):
        OrchestratorConfig(control_token="same-token", access_enforcer_token="same-token")

    assert (
        OrchestratorConfig(control_token="a", access_enforcer_token="b").access_enforcer_token
        == "b"
    )


@pytest.mark.parametrize("other", ["control_token", "access_enforcer_token"])
def test_the_channel_token_must_differ_from_the_other_tokens(other):
    """같으면 게이트웨이가 그 청중의 권한을 덤으로 갖는다 (#366)."""
    from aaestro.config import OrchestratorConfig

    with pytest.raises(ValueError, match="channel_token must differ"):
        OrchestratorConfig(**{other: "same-token"}, channel_token="same-token")

    assert OrchestratorConfig(**{other: "a"}, channel_token="c").channel_token == "c"


@pytest.mark.parametrize(
    "url",
    [
        "control-plane:8700",
        "ftp://control-plane",
        "http://agent:secret@control-plane:8700",
        "http://control-plane:8700/v1?x=1",
        "http://",
    ],
)
def test_the_agent_facing_registry_url_must_be_a_plain_http_url(url):
    """자격을 URL 에 넣거나 경로를 붙이면 새거나 엉뚱한 곳으로 간다 (#291 리뷰)."""
    from aaestro.config import OrchestratorConfig

    with pytest.raises(ValidationError):
        OrchestratorConfig(access_agent_url=url)


@pytest.mark.parametrize("url", ["http://control-plane:8700", "https://cp.example.com/"])
def test_an_agent_facing_registry_url_is_accepted(url):
    from aaestro.config import OrchestratorConfig

    assert OrchestratorConfig(access_agent_url=url).access_agent_url == url


@pytest.mark.parametrize(
    "field",
    [
        {"connect_url": "https://egress:8080"},
        {"connect_url": "http://agent:secret@egress:8080"},
        {"providers_url": "http://egress:8081/anthropic"},
        {"providers_url": "egress:8081"},
        {"control_url": "http://egress:8081/anthropic"},
        {"control_url": "http://127.0.0.1"},
        {"control_url": ""},
    ],
)
def test_egress_proxy_urls_are_bare_http_addresses(field):
    """자격은 배포가 에이전트마다 붙인다 — 설정에 박힌 자격은 모든 에이전트가 나눠 갖는다."""
    from aaestro.config import EgressProxyConfig

    values = {"connect_url": "http://egress:8080", "providers_url": "http://egress:8081", **field}
    with pytest.raises(ValidationError):
        EgressProxyConfig(**values)


@pytest.mark.parametrize("url", ["http://egress", "http://egress:8080#frag"])
def test_egress_proxy_urls_need_a_port_and_nothing_extra(url):
    """포트가 없으면 80 으로 가서 8080·8081 창구에 닿지 않는다 (#294 리뷰)."""
    from aaestro.config import EgressProxyConfig

    with pytest.raises(ValidationError):
        EgressProxyConfig(connect_url=url, providers_url="http://egress:8081")


@pytest.mark.parametrize("container", ["-leading", "has space", "a/b", ""])
def test_the_egress_proxy_container_is_a_docker_name(container):
    """사이드카 네트워크에 붙일 컨테이너 (#304) — Docker 이름 규칙 밖이면 기동 전에 거절한다."""
    from aaestro.config import EgressProxyConfig

    with pytest.raises(ValidationError):
        EgressProxyConfig(
            connect_url="http://egress:8080",
            providers_url="http://egress:8081",
            container=container,
        )


def test_the_egress_proxy_container_is_optional():
    from aaestro.config import EgressProxyConfig

    base = {"connect_url": "http://egress:8080", "providers_url": "http://egress:8081"}
    assert EgressProxyConfig(**base).container is None
    assert EgressProxyConfig(**base, container="aaestro-egress-1").container == "aaestro-egress-1"


def test_the_egress_proxy_control_url_is_optional():
    """control plane 이 프록시를 보는 주소 (#644) — 비우면 배포가 providers_url 로 묻는다."""
    from aaestro.config import EgressProxyConfig

    base = {"connect_url": "http://egress:8080", "providers_url": "http://egress:8081"}
    assert EgressProxyConfig(**base).control_url is None
    url = "http://127.0.0.1:18082"
    assert EgressProxyConfig(**base, control_url=url).control_url == url


# --- 프록시가 종단하는 provider (#358) ---------------------------------------------


def test_the_egress_proxy_terminates_anthropic_by_default():
    from aaestro.config import EgressProxyConfig

    base = {"connect_url": "http://egress:8080", "providers_url": "http://egress:8081"}

    assert EgressProxyConfig(**base).providers == ("anthropic",)


@pytest.mark.parametrize("providers", [[], ["anthropic", "anthropic"]])
def test_egress_proxy_providers_must_be_non_empty_and_unique(providers):
    """빈 목록은 어떤 모델도 못 부르는 오설정이고, 중복은 대조 집합과 목록이 어긋난다."""
    from aaestro.config import EgressProxyConfig

    with pytest.raises(ValidationError, match="providers"):
        EgressProxyConfig(
            connect_url="http://egress:8080",
            providers_url="http://egress:8081",
            providers=providers,
        )


def test_egress_proxy_providers_declared_in_yaml_reach_the_loaded_config(tmp_path):
    """YAML 값이 load_config 를 통과해 읽혀야 한다 — 기본값만 읽히면 선언이 조용히 무시된다."""
    write(
        tmp_path,
        "runtime:\n"
        "  egress_proxy:\n"
        "    connect_url: http://egress:8080\n"
        "    providers_url: http://egress:8081\n"
        "    providers: [anthropic, openai-compat]\n",
    )

    config = load_config("dev", config_dir=tmp_path, environ={})

    assert config.runtime.egress_proxy.providers == ("anthropic", "openai-compat")


# --- state 압축 원문 저장소 (#371) ----------------------------------------------


def test_state_artifact_root_is_unset_by_default(tmp_path):
    config = load_config("dev", config_dir=write(tmp_path, ""), environ={})

    assert config.orchestrator.state_artifact_root is None


def test_state_artifact_root_is_read_from_file_and_environment(tmp_path):
    directory = write(tmp_path, "orchestrator:\n  state_artifact_root: /var/lib/aaestro/state\n")

    from_file = load_config("dev", config_dir=directory, environ={})
    overridden = load_config(
        "dev",
        config_dir=directory,
        environ={"AAESTRO_ORCHESTRATOR__STATE_ARTIFACT_ROOT": "/mnt/state"},
    )

    assert from_file.orchestrator.state_artifact_root == "/var/lib/aaestro/state"
    assert overridden.orchestrator.state_artifact_root == "/mnt/state"


def test_host_limits_default_to_unset_and_parse_when_given():
    assert RuntimeConfig().host_limits is None
    limits = RuntimeConfig.model_validate(
        {"host_limits": {"cpu": "8.0", "memory": "16Gi"}}
    ).host_limits
    assert (limits.cpu_cores, limits.memory_bytes) == (8.0, 16 * 1024**3)
    only_cpu = RuntimeConfig.model_validate({"host_limits": {"cpu": "2"}}).host_limits
    assert (only_cpu.cpu_cores, only_cpu.memory_bytes) == (2.0, None)


@pytest.mark.parametrize(
    "limits",
    [{"cpu": "0"}, {"cpu": "-1"}, {"cpu": "abc"}, {"memory": "0Gi"}, {"memory": "16G"}, {"x": "1"}],
)
def test_invalid_host_limits_are_rejected(limits):
    with pytest.raises(ValidationError):
        RuntimeConfig.model_validate({"host_limits": limits})


# --- decision (#593) ------------------------------------------------------------

DECISION = """\
decision:
  timeout_s: 3
  providers:
    jev:
      kind: jev
      base_url: https://api.typesafe.ai
      locales: [en]
    posek:
      kind: jev
      base_url: http://posek.internal:8000
      locales: [en, ko]
      allow_plaintext: true
"""


def test_decision_providers_are_accepted_with_several_names(tmp_path):
    """provider 는 여럿 — Jev 와 같은 와이어의 Posek 은 kind: jev + 다른 base_url 이다."""
    config = load_config("dev", config_dir=write(tmp_path, DECISION), environ={})

    assert config.decision.timeout_s == 3
    assert {n: p.kind for n, p in config.decision.providers.items()} == {
        "jev": "jev",
        "posek": "jev",
    }
    assert config.decision.providers["posek"].locales == ("en", "ko")


def test_decision_defaults_to_no_provider(tmp_path):
    config = load_config("dev", config_dir=write(tmp_path, ""), environ={})

    assert config.decision.timeout_s == 5.0
    assert config.decision.providers == {}


@pytest.mark.parametrize(
    ("needle", "replacement"),
    [
        ("kind: jev\n      base_url: https", "kind: unknown-kind\n      base_url: https"),
        ("      allow_plaintext: true\n", ""),
        ("https://api.typesafe.ai", "https://user:pw@api.typesafe.ai"),
        ("https://api.typesafe.ai", "ftp://api.typesafe.ai"),
        ("      locales: [en]\n", "      locales: []\n"),
        ("  timeout_s: 3", "  timeout_s: 0"),
        ("  timeout_s: 3", "  timeout_s: .inf"),
        ("  timeout_s: 3", "  timeout_s: .nan"),
        ("  timeout_s: 3", "  timeout_s: 3\n  typo: 1"),
    ],
)
def test_invalid_decision_settings_are_cfg_001(tmp_path, needle, replacement):
    assert needle in DECISION
    body = DECISION.replace(needle, replacement, 1)

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=write(tmp_path, body), environ={})

    assert exc_info.value.code == "CFG_001"
    # 받은 값 (URL · kind) 은 싣지 않는다
    assert "unknown-kind" not in str(exc_info.value.details)
    assert "pw@" not in str(exc_info.value.details)


TIME_FIELDS = [
    "runtime.health_check.interval_s",
    "runtime.health_check.timeout_s",
    "runtime.health_check.startup_grace_s",
    "orchestrator.service_defaults.idle_min_delay_s",
    "orchestrator.service_defaults.idle_max_delay_s",
    "orchestrator.deployment_ready_timeout_s",
    "orchestrator.node_timeout_s",
    "protocols.mcp.startup_timeout_s",
    "memory.index_lag_target_s",
    "decision.timeout_s",
]


def _nested_yaml(path: str, value: str) -> str:
    """점 경로를 중첩 YAML 한 덩어리로 바꾼다."""
    *parents, leaf = path.split(".")
    lines = [f"{'  ' * depth}{key}:" for depth, key in enumerate(parents)]
    lines.append(f"{'  ' * len(parents)}{leaf}: {value}")
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("value", [".inf", "-.inf", ".nan"])
@pytest.mark.parametrize("path", TIME_FIELDS)
def test_time_settings_reject_non_finite_values(tmp_path, path, value):
    """시간 값이 inf 면 기한이 영영 오지 않는다 — 유한한 수만 받는다."""
    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=write(tmp_path, _nested_yaml(path, value)), environ={})

    assert exc_info.value.code == "CFG_001"
    if value == ".inf":
        # 대소 비교 (timeout ≤ interval, min ≤ max) 가 대신 거절한 것이 아니어야 한다
        errors = exc_info.value.details["errors"]
        assert {"field": path, "problem": "Input should be a finite number"} in errors


@pytest.mark.parametrize("path", TIME_FIELDS)
def test_time_settings_accept_finite_positive_values(tmp_path, path):
    # idle_max 는 기본 min (30) 이상이고 health timeout 은 기본 interval (10) 이하여야 한다
    value = "700" if path.endswith("idle_max_delay_s") else "7.5"
    load_config("dev", config_dir=write(tmp_path, _nested_yaml(path, value)), environ={})


@pytest.mark.parametrize(
    ("base_url", "reason"),
    [
        ("https://secret-host-name:99999", "invalid port"),
        ("https://secret-host-name:0", "with a host"),
        ("https://secret-host-name:port", "invalid port"),
        ("https://secret-host-name/v1", "before /v1"),
        ("https://secret-host-name/prefix/v1/", "before /v1"),
        ("https://secret-host-name/?token=x", "query or fragment"),
        # 빈 것도 뒤에 붙인 API 경로를 삼킨다 (#1312)
        ("https://secret-host-name?", "query or fragment"),
        ("https://secret-host-name#", "query or fragment"),
    ],
)
def test_decision_base_url_port_and_path_are_checked(base_url, reason):
    """포트 · `/v1` 경로는 설정에서 거른다 — 어댑터가 쓸 때 터지거나 `/v1/v1` 이 되지 않게."""
    from aaestro.config import DecisionProviderConfig
    from aaestro.core.errors import field_problems

    with pytest.raises(ValidationError) as exc_info:
        DecisionProviderConfig(kind="jev", base_url=base_url, locales=("en",))

    problems = str(field_problems(exc_info.value))
    assert reason in problems
    assert "secret-host-name" not in problems


def test_decision_base_url_may_carry_a_proxy_prefix():
    from aaestro.config import DecisionProviderConfig

    config = DecisionProviderConfig(
        kind="jev", base_url="https://proxy:8443/decision/jev", locales=("en",)
    )

    assert config.base_url.endswith("/decision/jev")


@pytest.mark.parametrize(
    "locales", [("",), ("en", "en"), ("en", "secret locale"), ("en", "ko", "ko")]
)
def test_decision_locales_reject_blank_malformed_and_duplicate_entries(locales):
    from aaestro.config import DecisionProviderConfig
    from aaestro.core.errors import field_problems

    with pytest.raises(ValidationError) as exc_info:
        DecisionProviderConfig(kind="jev", base_url="https://h", locales=locales)

    assert "secret locale" not in str(field_problems(exc_info.value))


# --- runtime.secrets (#892) ---------------------------------------------------


def test_secrets_source_defaults_to_env(tmp_path):
    config = load_config("dev", config_dir=write(tmp_path, ""), environ={})

    assert config.runtime.secrets.source == "env"
    assert config.runtime.secrets.dir is None


def test_secrets_files_source_with_absolute_dir(tmp_path):
    body = "runtime:\n  secrets:\n    source: files\n    dir: /run/secrets/aaestro\n"

    config = load_config("dev", config_dir=write(tmp_path, body), environ={})

    assert config.runtime.secrets.source == "files"
    assert config.runtime.secrets.dir == "/run/secrets/aaestro"


@pytest.mark.parametrize(
    "secrets",
    [
        "    source: files\n",
        "    source: files\n    dir: secrets\n",
        "    source: files\n    dir: ''\n",
        "    source: env\n    dir: /run/secrets\n",
        "    source: vault\n",
        "    source: env\n    path: /run/secrets\n",
        '    source: files\n    dir: "/run/secrets\\0x"\n',
    ],
    ids=[
        "files-no-dir",
        "relative-dir",
        "empty-dir",
        "env-with-dir",
        "unknown-source",
        "unknown-key",
        "nul-in-dir",
    ],
)
def test_invalid_secrets_config_is_cfg_001(tmp_path, secrets):
    directory = write(tmp_path, "runtime:\n  secrets:\n" + secrets)

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=directory, environ={})

    assert exc_info.value.code == "CFG_001"


def test_secrets_config_from_env_overrides(tmp_path):
    environ = {
        f"{ENV_PREFIX}RUNTIME__SECRETS__SOURCE": "files",
        f"{ENV_PREFIX}RUNTIME__SECRETS__DIR": "/run/secrets/aaestro",
    }

    config = load_config("dev", config_dir=write(tmp_path, ""), environ=environ)

    assert config.runtime.secrets.source == "files"
    assert config.runtime.secrets.dir == "/run/secrets/aaestro"


def test_runtime_agent_env_refuses_wiring_keys() -> None:
    with pytest.raises(ValidationError):
        RuntimeConfig.model_validate({"agent_env": {"AAESTRO_A2A_PEERS": "x"}})
    assert RuntimeConfig.model_validate({"agent_env": {"SOME_URL": "x"}}).agent_env


@pytest.mark.parametrize("source", ["file", "env"])
def test_load_config_refuses_wiring_keys_in_agent_env_without_echoing_the_value(tmp_path, source):
    """소문자로 바뀐 env 경로 키도 같은 CFG_001 이고, 받은 값은 어디에도 싣지 않는다 (#927)."""
    if source == "file":
        directory = write(tmp_path, 'runtime:\n  agent_env:\n    aaestro_a2a_peers: "SECRETVAL"\n')
        environ: dict[str, str] = {}
    else:
        directory = write(tmp_path, "")
        environ = {f"{ENV_PREFIX}RUNTIME__AGENT_ENV__AAESTRO_X": "SECRETVAL"}

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=directory, environ=environ)

    assert exc_info.value.code == "CFG_001"
    assert "SECRETVAL" not in str(exc_info.value)
    assert "SECRETVAL" not in repr(exc_info.value.details)


def test_the_ask_timeout_defaults_to_five_minutes():
    assert AaestroConfig().access.ask_timeout_s == 300.0


def test_the_ask_memory_defaults_to_ten_minutes():
    assert AaestroConfig().access.ask_remember_s == 600.0


@pytest.mark.parametrize("key", ["ask_timeout_s", "ask_remember_s"])
@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan"), "soon"])
def test_a_bad_ask_timeout_is_refused(key, value):
    with pytest.raises(ValueError):
        AaestroConfig.model_validate({"access": {key: value}})


def test_an_unknown_access_key_is_refused():
    with pytest.raises(ValueError):
        AaestroConfig.model_validate({"access": {"ask_timeout": 5}})


def test_agent_env_refuses_the_access_ask_timeout_wiring_key():
    """#1073 — 회귀: 이 키는 runtime 이 넣는다 (원래 ``AAESTRO_*`` 접두사로 거절된다)."""
    from aaestro.config import RuntimeConfig

    with pytest.raises(ValueError, match="AAESTRO_"):
        RuntimeConfig(agent_env={"AAESTRO_ACCESS_ASK_TIMEOUT_S": "1"})


def test_user_limits_default_and_refuse_unknown_keys(tmp_path):
    """사용자 상한 (#1109) — 기본값이 있고 모르는 키 · 음수는 로드에서 거절한다."""
    limits = load_config("dev", config_dir=write(tmp_path, ""), environ={}).orchestrator.user_limits
    assert (limits.deployments, limits.agents, limits.graphs) == (2, 20, 20)
    assert (limits.cpu, limits.memory) == ("2.0", "4Gi")
    for body in ("{nope: 1}", "{deployments: -1}"):
        directory = write(tmp_path, f"orchestrator:\n  user_limits: {body}\n")
        with pytest.raises(AaestroError) as exc_info:
            load_config("dev", config_dir=directory, environ={})
        assert exc_info.value.code == "CFG_001"


# --- memory.curation (#1232) ----------------------------------------------------

CURATION = (
    DECISION
    + """\
memory:
  curation:
    mode: enforce
    interval_s: 600
    provider: jev
    model: jev-1.13
    key_env: CURATION_JEV_KEY
"""
)


def test_memory_curation_is_off_by_default(tmp_path):
    config = load_config("dev", config_dir=write(tmp_path, ""), environ={})

    assert config.memory.curation.mode == "off"
    assert config.memory.curation.provider is None


def test_memory_curation_settings_are_accepted(tmp_path):
    config = load_config("dev", config_dir=write(tmp_path, CURATION), environ={})

    curation = config.memory.curation
    assert (curation.mode, curation.interval_s, curation.provider) == ("enforce", 600, "jev")
    assert curation.key_env == "CURATION_JEV_KEY"


def test_an_unquoted_off_mode_reads_as_off_from_the_file_and_the_env(tmp_path):
    """YAML 1.1 은 따옴표 없는 off 를 False 로 읽는다 — 파일과 env override 모두 off 로 받는다."""
    from_file = load_config(
        "dev", config_dir=write(tmp_path, "memory:\n  curation:\n    mode: off\n"), environ={}
    )
    from_env = load_config(
        "dev",
        config_dir=write(tmp_path, CURATION),
        environ={"AAESTRO_MEMORY__CURATION__MODE": "off"},
    )

    assert from_file.memory.curation.mode == "off"
    assert from_env.memory.curation.mode == "off"


@pytest.mark.parametrize("value", ["on", "yes", "true"])
def test_an_unquoted_on_mode_is_refused_as_ambiguous(tmp_path, value):
    with pytest.raises(AaestroError) as exc_info:
        load_config(
            "dev",
            config_dir=write(tmp_path, f"memory:\n  curation:\n    mode: {value}\n"),
            environ={},
        )

    assert exc_info.value.code == "CFG_001"


@pytest.mark.parametrize(
    ("needle", "replacement"),
    [
        ("    mode: enforce\n", "    mode: delete\n"),
        ("    interval_s: 600\n", "    interval_s: 0\n"),
        ("    interval_s: 600\n", "    interval_s: -5\n"),
        ("    interval_s: 600\n", "    interval_s: .inf\n"),
        ("    provider: jev\n", "    provider: missing-provider\n"),
        ("    model: jev-1.13\n", ""),
        ("    provider: jev\n", ""),
        ("    key_env: CURATION_JEV_KEY\n", "    key_env: sk-not-an-env-name\n"),
        ("    key_env: CURATION_JEV_KEY\n", "    key_env: CURATION_JEV_KEY\n    typo: 1\n"),
    ],
)
def test_invalid_memory_curation_settings_are_cfg_001(tmp_path, needle, replacement):
    assert needle in CURATION
    body = CURATION.replace(needle, replacement, 1)

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=write(tmp_path, body), environ={})

    assert exc_info.value.code == "CFG_001"
    # key_env 자리에 잘못 적힌 비밀 값이 에러에 실리지 않는다
    assert "sk-not-an-env-name" not in str(exc_info.value.details)
    assert "sk-not-an-env-name" not in str(exc_info.value)


@pytest.mark.parametrize("url", ["https://secret-host-name?", "https://secret-host-name#"])
def test_a_decision_base_url_with_an_empty_query_or_fragment_fails_to_load(tmp_path, url):
    provider = f'{{kind: jev, base_url: "{url}", locales: [en]}}'
    path = write(tmp_path, f"decision:\n  providers:\n    jev: {provider}\n")

    with pytest.raises(AaestroError) as exc_info:
        load_config("dev", config_dir=path, environ={})

    assert exc_info.value.code == "CFG_001"
    assert "secret-host-name" not in str(exc_info.value) + str(exc_info.value.details)
