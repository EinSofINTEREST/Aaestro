"""Framework configuration.

환경별 설정 로딩과 스키마 검증. 잘못된 설정으로는 기동하지 않는다 —
런타임 중에 발견되는 설정 오류는 이미 늦다 (기동 시 FATAL).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import parse_qs, urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from aaestro.core.decision import LOCALE_PATTERN
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    field_problems,
    raise_detached,
    repeated_positions,
)
from aaestro.core.manifest import ResourceSpec, require_http_url, split_url
from aaestro.core.yamlio import YamlReadError, load_yaml_file

if TYPE_CHECKING:
    from collections.abc import Mapping

ENV_PREFIX = "AAESTRO_"
"""환경변수 오버라이드 접두사 — 중첩 키는 ``__`` 로 구분한다."""

NESTED_SEPARATOR = "__"
DEFAULT_CONFIG_DIR = "configs"
DEFAULT_ENVIRONMENT = "dev"
MEMORY_DB = ":memory:"
"""sqlite 의 in-memory 지시자 — 연결마다 별개라 프로세스 간에 공유되지 않는다."""


def is_in_memory_sqlite(path: str) -> bool:
    """Whether sqlite opens this path as an in-memory (or temporary) database.

    sqlite 가 이 경로를 in-memory 로 여는지 판정합니다 — 빈 문자열은 임시 DB 다.
    """
    target = path.strip()
    if not target or target == MEMORY_DB or target.startswith(f"file:{MEMORY_DB}"):
        return True
    # file: URI 는 쿼리의 mode=memory 로도 in-memory 가 된다 (file:memdb1?mode=memory&cache=shared)
    return target.startswith("file:") and "memory" in parse_qs(urlsplit(target).query).get(
        "mode", []
    )


ENVIRONMENT_ENV = "AAESTRO_ENV"
CONFIG_DIR_ENV = "AAESTRO_CONFIG_DIR"
REPO_ROOT_ENV = "AAESTRO_REPO_ROOT"
"""선언 루트 — 카탈로그 · 원격 MCP 선언 · memory 서비스가 모두 같은 키로 읽는다."""


def resolve_environment(
    explicit: str | None = None, *, environ: Mapping[str, str] | None = None
) -> str:
    """Pick the configuration environment: explicit, then env var, then default.

    설정 환경 이름을 정합니다 — 명시값 > ``AAESTRO_ENV`` > 기본값.
    이름을 한 곳에서 정해야 CLI 와 상주 프로세스가 같은 설정을 본다.
    """
    source = os.environ if environ is None else environ
    return explicit or source.get(ENVIRONMENT_ENV) or DEFAULT_ENVIRONMENT


def config_error(message: str, **details: Any) -> AaestroError:
    """설정 실패를 구조화 에러로 만든다 — 기동을 막는 FATAL 경로다."""
    return AaestroError(
        category=ErrorCategory.CONFIG,
        code=ErrorCode.CFG_001,
        message=message,
        details=details,
    )


class ResourceDefaults(BaseModel):
    """Default container resources."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cpu: str = "1.0"
    memory: str = "1Gi"


class HostLimits(BaseModel):
    """Host-wide CPU / memory ceiling for all agents together.

    호스트 총량 상한 — 선언한 쪽만 검사한다 (`docker info` 에서 읽지 않는다, #646).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    cpu: str | None = None
    memory: str | None = None

    @model_validator(mode="after")
    def _positive(self) -> HostLimits:
        """형식은 ResourceSpec 의 검증을 그대로 쓰고, 0 은 모든 배포를 막으므로 거절한다."""
        if self.cpu is not None and ResourceSpec(cpu=self.cpu).cpu_cores <= 0:
            raise ValueError("runtime.host_limits.cpu must be positive")
        if self.memory is not None and ResourceSpec(memory=self.memory).memory_bytes <= 0:
            raise ValueError("runtime.host_limits.memory must be positive")
        return self

    @property
    def cpu_cores(self) -> float | None:
        """호스트 코어 수 상한."""
        return None if self.cpu is None else ResourceSpec(cpu=self.cpu).cpu_cores

    @property
    def memory_bytes(self) -> int | None:
        """호스트 메모리 바이트 상한."""
        return None if self.memory is None else ResourceSpec(memory=self.memory).memory_bytes


class HealthCheckConfig(BaseModel):
    """Agent health polling."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    interval_s: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    timeout_s: float = Field(default=3.0, gt=0, allow_inf_nan=False)
    unhealthy_threshold: int = Field(default=3, gt=0)
    startup_grace_s: float = Field(default=45.0, ge=0, allow_inf_nan=False)
    """기동 유예 — 처음 Ready 가 되기 전까지 이 시간 안의 실패는 재시작을 일으키지 않는다 (#297).

    기동이 `interval_s × unhealthy_threshold` 보다 긴 에이전트(MCP 서버 여럿, 원격 initialize)는
    유예가 없으면 뜨는 중에 재시작돼 배포가 끝내 실패한다. `0` 은 유예 없음(이전 동작)이다.
    `orchestrator.deployment_ready_timeout_s` 보다 길게 두면 배포가 먼저 끝나므로 의미가 없다."""

    @model_validator(mode="after")
    def _timeout_within_interval(self) -> HealthCheckConfig:
        """타임아웃이 주기보다 길면 확인이 밀려 상태 판정이 늦어진다."""
        if self.timeout_s > self.interval_s:
            raise ValueError("health check timeout_s must not exceed interval_s")
        return self


class EgressProxyConfig(BaseModel):
    """Where agents reach the egress proxy (#293) — both listeners of one proxy.

    에이전트 컨테이너에서 닿는 주소다. 설정하면 배포가 에이전트의 외부 HTTPS 를 이 프록시로 보내고
    (``HTTPS_PROXY``), 모델 API 를 프록시로 부르게 하며(``ANTHROPIC_BASE_URL``), 모델 API 키를
    에이전트 env 에 넣지 않는다. 판정에 에이전트 신원이 필요하므로 권한 레지스트리를 함께 켠다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_url: str = Field(min_length=1)
    """CONNECT 창구 — ``http://egress:8080``."""
    providers_url: str = Field(min_length=1)
    """provider 종단 창구 — ``http://egress:8081``."""
    control_url: str | None = None
    """control plane 이 보는 프록시 provider 창구 (#644). 비우면 ``providers_url``.

    배포가 기동 전에 ``GET /v1/providers`` 를 묻는 주소다 — control plane 이 에이전트 네트워크 밖
    (호스트) 에 있으면 ``providers_url`` 의 이름이 풀리지 않는다."""
    container: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
    """프록시 컨테이너 이름 — MCP 사이드카를 쓰려면 필요하다 (#304). runtime 이 에이전트마다의
    사이드카 네트워크에 이 컨테이너를 붙여, 사이드카에 닿는 것이 프록시뿐이게 한다."""
    providers: tuple[str, ...] = ("anthropic",)
    """프록시가 종단하는 provider 이름. 배포 검증이 fallback provider 를 이 목록과 대조한다 —
    프록시 실제 upstream 과 맞춰 선언한다. 어긋나면 fallback 이 런타임에 프록시에서 거절된다."""

    @field_validator("providers")
    @classmethod
    def _non_empty_unique_providers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        # 빈 목록이면 어떤 모델도 부를 수 없다 — 프록시를 켠 의미가 없는 오설정이다
        if not value:
            raise ValueError("runtime.egress_proxy.providers must not be empty")
        repeated = repeated_positions(value)
        if repeated:
            raise ValueError(f"runtime.egress_proxy.providers has duplicates at index {repeated}")
        return value

    @model_validator(mode="after")
    def _plain_urls(self) -> EgressProxyConfig:
        for name, value in (
            ("connect_url", self.connect_url),
            ("providers_url", self.providers_url),
            ("control_url", self.control_url),
        ):
            if value is None:
                continue
            parts = split_url(value)
            try:
                port = parts.port if parts is not None else None
            except ValueError:
                port = None
            # 포트가 없으면 80 으로 가서 8080·8081 창구에 닿지 않는다
            if (
                parts is None
                or parts.scheme != "http"
                or not parts.hostname
                or not port
                or parts.username
                or parts.password
                or parts.path not in ("", "/")
                or parts.query
                or parts.fragment
            ):
                # 자격은 배포가 에이전트마다 붙인다 — 설정에 박힌 자격은 모든 에이전트가 나눠 갖는다
                raise ValueError(f"runtime.egress_proxy.{name} must be http://host:port")
        return self


class SecretsConfig(BaseModel):
    """Where agent secrets come from (#892, #323).

    에이전트 secret 의 원천. ``env`` 는 레거시 — control plane 프로세스 env 를 group · global 로
    본다. ``files`` 는 ``dir`` 아래 스코프별 디렉토리 (``global/`` · ``groups/<g>/`` ·
    ``agents/<a>/``) 의 키별 파일이다. ``dir`` 이 저장소 밖인지는 저장소 루트를 아는 기동이 본다
    (``runtime.secret_source.open_secret_source``).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: Literal["env", "files"] = "env"
    dir: str | None = None
    """``files`` 일 때 필수 — 절대 경로."""

    @model_validator(mode="after")
    def _dir_matches_source(self) -> SecretsConfig:
        # 쓰지 않는 키가 조용히 무시되면 운영자는 files 원천을 쓴다고 믿는다
        if self.source == "env":
            if self.dir is not None:
                raise ValueError("secrets dir is only used with source 'files'")
            return self
        if not self.dir:
            raise ValueError("secrets source 'files' requires dir")
        # NUL 이 든 경로는 realpath 가 ValueError 를 올린다 — 값은 싣지 않고 여기서 거절
        if "\0" in self.dir:
            raise ValueError("secrets dir contains a NUL byte")
        if not Path(self.dir).is_absolute():
            raise ValueError("secrets dir must be an absolute path")
        return self


class RuntimeConfig(BaseModel):
    """Agent runtime settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    backend: Literal["docker"] = "docker"
    network: str = "aaestro-net"
    agent_base_image: str = "aaestro/agent-base:0.1.0"
    default_resources: ResourceDefaults = Field(default_factory=ResourceDefaults)
    health_check: HealthCheckConfig = Field(default_factory=HealthCheckConfig)
    secrets: SecretsConfig = Field(default_factory=SecretsConfig)
    """에이전트 secret 원천 (#892) — 기본은 레거시 ``env``."""
    host_limits: HostLimits | None = None
    """호스트 CPU · 메모리 총량 상한 (#646). 없으면 호스트 합계를 검사하지 않는다."""
    egress_proxy: EgressProxyConfig | None = None
    """이그레스 프록시 (#293). 없으면 에이전트는 기존대로 직접 나가고 모델 키를 env 로 받는다."""
    agent_env: dict[str, str] = Field(default_factory=dict)
    """모든 에이전트 컨테이너에 주입하는 **비밀이 아닌** 인프라 env — provider base URL
    처럼 "어디에 있는가" 를 알리는 값. secrets 는 여기가 아니라 env_allowlist 로 간다
    (02 Secrets Injection); 이름이 secret 패턴이거나 프레임워크 배선 키 (`AAESTRO_*`) 면 기동을
    거부한다 (#243, #927). 프록시가 종단하는 자격 이름 (모델 키 · 원격 MCP 토큰) 은 프록시가 있으면
    env 조립 때 거른다."""

    @field_validator("agent_env")
    @classmethod
    def _reject_wiring_keys(cls, value: dict[str, str]) -> dict[str, str]:
        """`AAESTRO_*` 는 runtime 이 넣는 배선 키다 — 공용 env 로는 로드에서 거절 (#927)."""
        if any(k.upper().startswith("AAESTRO_") for k in value):
            raise ValueError("agent_env must not carry AAESTRO_* wiring keys")
        return value

    @model_validator(mode="after")
    def _reject_host_network(self) -> RuntimeConfig:
        """호스트 네트워크 모드는 격리를 무력화한다 (02 Network)."""
        if self.network == "host":
            raise ValueError("agent containers must not use the 'host' network")
        return self


class ServiceDefaults(BaseModel):
    """Service run idle policy."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    idle_min_delay_s: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    idle_max_delay_s: float = Field(default=600.0, gt=0, allow_inf_nan=False)
    max_failure_streak: int = Field(default=5, gt=0)

    @model_validator(mode="after")
    def _min_below_max(self) -> ServiceDefaults:
        """min 이 max 보다 크면 backoff 가 진행되지 않는다."""
        if self.idle_min_delay_s > self.idle_max_delay_s:
            raise ValueError("idle_min_delay_s must not exceed idle_max_delay_s")
        return self


class UserLimits(ResourceSpec):
    """Per-user ceilings for signed-up accounts (#1109) — the operator has none.

    가입한 사용자 (역할 user) 의 상한. ``cpu`` · ``memory`` 는 manifest ``runtime.resources`` 와
    같은 표기이고 그 주체가 배포한 것의 실제 합계와 대조한다. ``deployments`` 는 끝나지 않은
    배포 수, ``agents`` · ``graphs`` 는 소유한 선언 수다. 계정별 조정은 계정 저장소에 있다.
    """

    cpu: str = "2.0"
    memory: str = "4Gi"
    deployments: int = Field(default=2, ge=0)
    agents: int = Field(default=20, ge=0)
    graphs: int = Field(default=20, ge=0)


class OrchestratorConfig(BaseModel):
    """Graph orchestration settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    checkpointer: Literal["memory", "redis", "postgres"] = "memory"
    checkpointer_url: str | None = None
    """외부 checkpointer 의 접속 URL. 자격증명을 파일에 굽지 않도록
    ``AAESTRO_ORCHESTRATOR__CHECKPOINTER_URL`` 로 덮어쓰는 것이 기본 경로다 —
    이 필드가 없어 `checkpointer: postgres` 선언이 도달 불가능했다 (#220)."""
    run_store: str | None = Field(default=None, min_length=1)
    """Run 기록 저장소 **파일 경로** (sqlite). **프로세스 밖에서 run 을 보고 조작하는
    경로**가 여기에 달려 있다 — 미설정이면 run 이 기록되지 않아 control plane 이
    빈 목록을 돌려주고, drain 요청도 전달되지 않는다 (#221).

    파일이 아닌 값을 거절한다: sqlite 의 ``""`` 와 ``":memory:"`` 는 오류가 아니라
    **연결마다 다른 private DB** 를 연다. 그러면 CLI 와 control plane 이 서로 다른
    저장소를 보게 되어, 이 설정이 있는데도 run 이 보이지 않는 상태가 조용히 재현된다 —
    미설정보다 나쁘다. 설정했다고 믿기 때문이다."""
    deployment_ready_timeout_s: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    """배포가 에이전트의 Ready 를 기다리는 상한 — 넘기면 `RT_002` 로 롤백한다.

    기동이 느린 에이전트를 받으려면 이 값과 `runtime.health_check.startup_grace_s` 를 함께 올린다 —
    유예만 올리면 배포가 먼저 끝나고, 대기만 올리면 뜨는 중에 재시작된다 (#297)."""
    control_host: str = "127.0.0.1"
    """Control Plane bind 주소. 기본은 loopback — 이 표면은 인증이 없으므로
    외부에 열려면 그 앞을 막는 것이 배포하는 쪽의 책임이다."""
    control_port: int = Field(default=8700, gt=0, le=65535)
    build_store: str | None = Field(default=None, min_length=1)
    """빌드 결과 저장소 경로 (sqlite). 배포가 "구워졌는가" 를 보는 근거다 (#265/#266) —
    프로세스를 넘겨 읽혀야 하므로 `run_store` 와 같은 파일 경로 규칙."""
    material_store: str | None = Field(default=None, min_length=1)
    """빌드 재료 저장소 경로 (sqlite). 커스텀 에이전트의 `src/`·`Dockerfile` 이 여기 산다 —
    없으면 재료 표면을 열지 않는다 (#264). `run_store` 와 같은 파일 경로 규칙."""
    deployment_store: str | None = Field(default=None, min_length=1)
    """배포 기록 저장소 경로 (sqlite). control plane 이 재시작한 뒤 살아 있는
    컨테이너를 다시 찾으려면 프로세스 밖에 기록이 있어야 한다 (#243).
    `run_store` 와 같은 규칙 — 파일 경로여야 한다."""
    control_token: str | None = Field(default=None, min_length=1)
    """Control Plane 의 Bearer 토큰. 이 표면은 파일을 쓰고 컨테이너를 띄우므로
    (#242~) 무인증으로 두지 않는다. loopback 밖으로 bind 하면서 토큰이 없으면
    진입점이 기동을 거부한다 — `AAESTRO_ORCHESTRATOR__CONTROL_TOKEN` 으로 준다."""
    access_store: str | None = Field(default=None, min_length=1)
    """권한 레지스트리 저장소 경로 (sqlite) — 에이전트 신원과 부여·회수 기록 (#277). 없으면 권한
    표면을 열지 않는다. 신원이 재시작을 넘어야 하므로 `run_store` 와 같은 파일 경로 규칙."""
    access_enforcer_token: str | None = Field(default=None, min_length=1)
    """강제 지점(Memory Service, 이그레스 프록시, A2A 서버)이 판정 라우트에 내미는 토큰. control
    plane 토큰과 **달라야** 한다 — 같으면 강제 지점이 운영자 권한을 덤으로 갖는다."""
    channel_token: str | None = Field(default=None, min_length=1)
    """채널 게이트웨이가 내미는 범위 토큰 (#366) — 세션 만들기 · 인증 확인과 채널이 만든 세션 ·
    제출한 run 의 라우트 (조회 · 결정 · steer · 평가) 에만 닿는다.
    운영자 · 강제 지점 토큰과 **달라야** 한다 — 같으면 범위가 사라진다."""
    access_agent_url: str | None = Field(default=None, min_length=1)
    """에이전트 컨테이너에서 닿는 control plane 주소 — A2A 호출자가 표를 받고 피호출자가 확인하는 곳
    (#281). 레지스트리를 켜면 필수다: 없으면 에이전트가 공유 서명 키로 되돌아가야 하는데, 그 키는
    그래프의 모든 에이전트가 쥐어 경계가 되지 못한다."""
    access_stewards: tuple[str, ...] = ()
    """권한 에이전트로 지정된 에이전트 이름 — 운영자 설정이다. 에이전트가 스스로 지정할 수 없다."""
    login_users_file: str | None = Field(default=None, min_length=1)
    """웹 UI 로그인 계정 파일의 절대 경로 (#1101) — 한 줄에 `사용자이름:scrypt$…`
    (`aaestro login-hash`). 없으면 로그인을 열지 않는다 (`/v1/login` 은 없는 라우트).
    파일 규칙 위반은 기동 `CFG_001`."""
    login_session_ttl_s: int = Field(default=12 * 3600, gt=0)
    """로그인 세션 쿠키의 수명 (초) — operator 세션은 control plane 토큰과 같은 권한이다."""
    account_store: str | None = Field(default=None, min_length=1)
    """초대 코드로 가입한 웹 UI 계정 (역할 user) 과 초대 코드의 sqlite 저장소 (#1104). 있으면 그
    계정도 로그인한다. `run_store` 와 같은 파일 경로 규칙이고, `login_users_file` 과
    `control_token` 이 있어야 한다."""
    signup_enabled: bool = False
    """`POST /v1/signup` 을 연다 (#1104) — 끄면 없는 라우트다. `account_store` 와
    `login_users_file` 이 있어야 한다."""
    signup_max_accounts: int = Field(default=100, gt=0)
    """가입 계정 수의 상한 — 넘는 가입은 거절된다."""
    user_limits: UserLimits = Field(default_factory=UserLimits)
    """가입한 사용자의 기본 상한 (#1109) — 배포 2 · CPU 2.0 · 메모리 4Gi · 에이전트 20 · 그래프 20.
    계정별 조정 (`PUT /v1/accounts/{name}/limits`) 이 없으면 이 값이다."""
    session_store: str | None = Field(default=None, min_length=1)
    """대화 세션과 턴의 sqlite 저장소 (#1163). `run_store` 와 같은 파일 경로 규칙이다.
    없으면 세션을 열지 않는다."""
    state_artifact_root: str | None = Field(default=None, min_length=1)
    """그래프 state 압축 (`summarize`) 이 접은 원문을 두는 디렉토리 (#371). 오케스트레이터
    전용 저장소다 — 에이전트의 artifact 스코프 (local/group/global) 와 별개이고 에이전트는
    여기에 닿지 못한다. 없으면 `summarize` 를 선언한 그래프는 배포 검증과 run 시작에서
    거절된다. 자동 정리는 없다 — 운영자가 `aaestro state-artifacts-prune` 으로 비운다."""
    state_artifact_retention_days: int = Field(default=30, gt=0)
    """`aaestro state-artifacts-prune` 이 원문을 남겨 두는 기간 (일, #665). 진행 중인 run 의
    원문은 이 기간과 무관하게 지우지 않는다."""
    max_concurrent_runs: int = Field(default=10, gt=0)
    max_service_runs: int = Field(default=5, gt=0)
    node_timeout_s: float = Field(default=300.0, gt=0, allow_inf_nan=False)
    service_defaults: ServiceDefaults = Field(default_factory=ServiceDefaults)

    @model_validator(mode="after")
    def _build_store_is_a_file(self) -> OrchestratorConfig:
        """run_store 와 같은 이유 — in-memory 는 연결마다 별개라 재시작을 넘기지 못한다."""
        if self.build_store is None:
            return self
        target = self.build_store.strip()
        if is_in_memory_sqlite(target):
            raise ValueError(
                "orchestrator.build_store must be a file path — "
                "an in-memory database is private to each connection"
            )
        return self

    @model_validator(mode="after")
    def _material_store_is_a_file(self) -> OrchestratorConfig:
        """run_store 와 같은 이유 — in-memory 는 연결마다 별개라 재시작을 넘기지 못한다."""
        if self.material_store is None:
            return self
        target = self.material_store.strip()
        if is_in_memory_sqlite(target):
            raise ValueError(
                "orchestrator.material_store must be a file path — "
                "an in-memory database is private to each connection"
            )
        return self

    @model_validator(mode="after")
    def _access_agent_url_is_a_plain_http_url(self) -> OrchestratorConfig:
        """에이전트가 신원을 싣고 부르는 주소 — 스킴·호스트가 있는 http(s) URL 만.

        자격을 URL 에 넣거나(userinfo) 경로·쿼리를 붙이면 로그와 프록시에 새거나 요청이 엉뚱한
        곳으로 간다. 평문 ``http`` 는 에이전트 전용 사설 네트워크 안에서만 쓴다 — 문서에 명시한다.
        """
        if self.access_agent_url is None:
            return self
        parts = split_url(self.access_agent_url)
        if (
            parts is None
            or parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
            or parts.path not in ("", "/")
        ):
            raise ValueError(
                "orchestrator.access_agent_url must be an http(s) URL with a host and nothing else"
            )
        return self

    @model_validator(mode="after")
    def _access_store_is_a_file(self) -> OrchestratorConfig:
        """신원이 재시작을 넘어야 한다 — in-memory 는 연결마다 별개다."""
        if self.access_store is None:
            return self
        target = self.access_store.strip()
        if is_in_memory_sqlite(target):
            raise ValueError(
                "orchestrator.access_store must be a file path — "
                "an in-memory database is private to each connection"
            )
        return self

    @model_validator(mode="after")
    def _enforcer_token_is_not_the_control_token(self) -> OrchestratorConfig:
        """강제 지점의 토큰으로 운영자 라우트를 부를 수 있으면 두 토큰을 나눈 의미가 없다."""
        if self.access_enforcer_token is not None and (
            self.access_enforcer_token == self.control_token
        ):
            raise ValueError(
                "orchestrator.access_enforcer_token must differ from orchestrator.control_token"
            )
        return self

    @model_validator(mode="after")
    def _channel_token_is_its_own(self) -> OrchestratorConfig:
        """채널 토큰이 다른 토큰과 같으면 게이트웨이가 그 청중의 권한을 덤으로 갖는다."""
        if self.channel_token is not None and self.channel_token in (
            self.control_token,
            self.access_enforcer_token,
        ):
            raise ValueError(
                "orchestrator.channel_token must differ from orchestrator.control_token "
                "and orchestrator.access_enforcer_token"
            )
        return self

    @model_validator(mode="after")
    def _deployment_store_is_a_file(self) -> OrchestratorConfig:
        """run_store 와 같은 이유 — in-memory 는 연결마다 별개라 재시작을 넘기지 못한다."""
        if self.deployment_store is None:
            return self
        target = self.deployment_store.strip()
        if is_in_memory_sqlite(target):
            raise ValueError(
                "orchestrator.deployment_store must be a file path — "
                "an in-memory database is private to each connection"
            )
        return self

    @model_validator(mode="after")
    def _login_users_file_is_absolute(self) -> OrchestratorConfig:
        # 상대 경로는 작업 디렉토리에 따라 다른 파일을 읽는다 — 계정 파일은 그러면 안 된다
        if self.login_users_file is not None and not Path(self.login_users_file).is_absolute():
            raise ValueError("orchestrator.login_users_file must be an absolute path")
        return self

    @model_validator(mode="after")
    def _session_store_is_a_file(self) -> OrchestratorConfig:
        """run_store 와 같은 이유 — in-memory 는 연결마다 별개라 재시작을 넘기지 못한다."""
        if self.session_store is not None and is_in_memory_sqlite(self.session_store.strip()):
            raise ValueError(
                "orchestrator.session_store must be a file path — "
                "an in-memory database is private to each connection"
            )
        return self

    @model_validator(mode="after")
    def _account_store_is_a_file(self) -> OrchestratorConfig:
        """run_store 와 같은 이유 — in-memory 는 연결마다 별개라 재시작을 넘기지 못한다."""
        if self.account_store is None:
            return self
        if is_in_memory_sqlite(self.account_store.strip()):
            raise ValueError(
                "orchestrator.account_store must be a file path — "
                "an in-memory database is private to each connection"
            )
        if self.login_users_file is None:
            # 가입 계정만 있고 운영자 계정이 없으면 이름 충돌을 막을 기준이 없다
            raise ValueError("orchestrator.account_store requires orchestrator.login_users_file")
        if self.control_token is None:
            # 토큰 없는 control plane 은 라우트를 검사하지 않는다 (user 세션도 닿는다)
            raise ValueError("orchestrator.account_store requires orchestrator.control_token")
        return self

    @model_validator(mode="after")
    def _signup_has_its_stores(self) -> OrchestratorConfig:
        if self.signup_enabled and (self.login_users_file is None or self.account_store is None):
            raise ValueError(
                "orchestrator.signup_enabled requires orchestrator.login_users_file "
                "and orchestrator.account_store"
            )
        return self

    @model_validator(mode="after")
    def _run_store_is_a_file(self) -> OrchestratorConfig:
        """프로세스 간에 공유되지 않는 저장소를 거절한다.

        값을 하나씩 막는 대신 **공유되는가**를 본다: sqlite 에서 파일 경로가
        아닌 것(``:memory:`` 및 ``file::memory:`` 계열)은 연결마다 별개의 DB 다.

        공백을 벗겨 비교하는 것은 별개 이유다 — `` :memory: `` 는 sqlite 에겐
        그 이름의 **파일**이라 공유는 되지만, 저장소 경로로 그런 이름을 의도했을
        가능성은 없다. 오타를 그대로 받아 이상한 파일을 만드는 대신 거절한다.
        """
        if self.run_store is None:
            return self
        target = self.run_store.strip()
        shared = not is_in_memory_sqlite(target)
        if not shared:
            raise ValueError(
                "orchestrator.run_store must be a file path — "
                "an in-memory database is private to each connection"
            )
        return self


class A2AConfig(BaseModel):
    """A2A port allocation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    port_range: tuple[int, int] = (9100, 9199)

    @model_validator(mode="after")
    def _valid_range(self) -> A2AConfig:
        """범위가 뒤집히면 포트를 하나도 할당할 수 없다."""
        low, high = self.port_range
        if low >= high:
            raise ValueError("a2a port_range must be ascending")
        if low < 1024:
            raise ValueError("a2a port_range must not use privileged ports")
        return self


class McpConfig(BaseModel):
    """MCP startup budget."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    startup_timeout_s: float = Field(default=15.0, gt=0, allow_inf_nan=False)


class ProtocolsConfig(BaseModel):
    """Protocol layer settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    a2a: A2AConfig = Field(default_factory=A2AConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)


class RegistryRoots(BaseModel):
    """Module resolution roots — every ref type must be covered."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    skillsets: str = "./modules/skillsets"
    promptsets: str = "./modules/promptsets"
    memorysets: str = "./modules/memorysets"
    skillpacks: str = "./modules/skillpacks"
    decisionsets: str = "./modules/decisionsets"
    agents: str = "./agents"
    graphs: str = "./graphs"
    groups: str = "./groups"
    channels: str = "./channels"


class RegistryConfig(BaseModel):
    """Module registry settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    backend: Literal["filesystem"] = "filesystem"
    roots: RegistryRoots = Field(default_factory=RegistryRoots)


class MemoryCurationConfig(BaseModel):
    """Memory curation loop settings (09 Curation).

    메모리 정리 루프 설정 (#1232). 질문 · 상한은 memoryset 의 ``curation`` 이, provider · 모드는
    여기가 정한다. provider 키는 값이 아니라 env 이름 (``key_env``) 으로만 선언한다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["off", "record", "enforce"] = "off"
    """``off`` 는 루프를 띄우지 않는다. ``record`` 는 판정만, ``enforce`` 는 비활성화 · 유예 뒤
    삭제도 한다."""
    interval_s: float = Field(default=3600.0, gt=0, allow_inf_nan=False)
    provider: str | None = None
    """``decision.providers`` 의 키 — 없으면 회차는 결정 모델 없이 돈다 (새 판정 없음)."""
    model: str | None = Field(default=None, min_length=1)
    key_env: str | None = Field(default=None, pattern=r"^[A-Z_][A-Z0-9_]*$")
    """provider 키를 담은 env 이름 — 없으면 자격증명 없이 부른다."""

    @field_validator("mode", mode="before")
    @classmethod
    def _yaml_off(cls, value: object) -> object:
        # YAML 1.1 은 따옴표 없는 off 를 False 로 읽는다 (파일 · env) — on 은 모호해 그대로 거절
        return "off" if value is False else value

    @model_validator(mode="after")
    def _provider_settings(self) -> MemoryCurationConfig:
        if self.provider is None and (self.model is not None or self.key_env is not None):
            raise ValueError("memory.curation.model and key_env need a provider")
        if self.provider is not None and self.model is None:
            raise ValueError("memory.curation.provider needs a model")
        return self


class MemoryConfig(BaseModel):
    """Memory service settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    curation: MemoryCurationConfig = Field(default_factory=MemoryCurationConfig)

    backend: Literal["sqlite", "postgres"] = "sqlite"
    index_lag_target_s: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    # sqlite 는 파일 경로, postgres 는 DSN. DSN 은 자격증명을 담으므로 설정
    # 파일이 아니라 AAESTRO_MEMORY__DSN 으로 주입한다 (01 Configuration Strategy)
    # 기본은 파일 — in-memory 는 재시작에 기억이 사라지므로 명시했을 때만 (기동 WARN)
    path: str = "./var/memory.db"
    dsn: str = ""


class DecisionProviderConfig(BaseModel):
    """One decision provider — an adapter ``kind`` plus its options.

    결정 provider 하나 (#551 D1 — provider 는 여럿, 계약 하나 + 어댑터 레지스트리). Jev 와 같은
    경로 · 형식의 서빙 (Posek 등) 은 ``kind: jev`` 에 다른 ``base_url`` 로 붙인다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str = Field(min_length=1)
    base_url: str = Field(min_length=1)
    """provider 의 base URL — ``/v1`` 앞까지. 프록시가 종단하고 자격증명을 주입한다."""
    locales: tuple[Annotated[str, Field(pattern=LOCALE_PATTERN)], ...] = Field(min_length=1)
    """calibration 을 통과한 언어만 — decisionset 의 ``locale`` 과 대조한다 (06 Calibration 3)."""
    allow_plaintext: bool = False
    """``http`` base URL 을 받는다 — 테스트 대역 · 내부망 (03 Egress). 기본은 https 만."""

    @field_validator("locales")
    @classmethod
    def _unique_locales(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        repeated = repeated_positions(value)
        if repeated:
            raise ValueError(f"decision provider locales has duplicates at index {repeated}")
        return value

    @field_validator("kind")
    @classmethod
    def _known_kind(cls, value: str) -> str:
        # 레지스트리가 httpx 를 끌어오므로 decision 설정이 있을 때만 읽는다
        from aaestro.decision.providers.registry import ADAPTERS

        if value not in ADAPTERS:
            # 받은 값은 싣지 않는다 — 아는 kind 만 말한다
            raise ValueError(f"unknown decision provider kind; known: {sorted(ADAPTERS)}")
        return value

    @model_validator(mode="after")
    def _plain_url(self) -> DecisionProviderConfig:
        what = "decision provider base_url"
        # 스킴 · 호스트 · 포트 · 자격은 MCP url 과 같은 검사 — 자격은 프록시가 주입한다
        require_http_url(self.base_url, what, credentials_hint="the egress proxy injects them")
        parts = split_url(self.base_url)
        # 빈 쿼리 · 조각은 urlsplit 이 없는 것과 같게 읽지만 뒤에 붙인 API 경로를 삼킨다 (#1312).
        # None 은 위 검사가 이미 거절했다
        if parts is None or "?" in self.base_url or "#" in self.base_url:
            raise ValueError(f"{what} must not carry a query or fragment")
        # 어댑터가 /v1/... 을 붙인다 — 그 밖의 경로는 프록시 prefix 일 수 있어 둔다
        if parts.path.rstrip("/").endswith("/v1"):
            raise ValueError(f"{what} must stop before /v1; the adapter appends it")
        if parts.scheme == "http" and not self.allow_plaintext:
            raise ValueError("decision provider base_url must be https unless allow_plaintext")
        return self


class DecisionConfig(BaseModel):
    """Decision model settings (01 Decision Models)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # decision.client.DEFAULT_TIMEOUT_S 와 같은 값 — client 는 무거워 설정이 import 하지 않는다
    timeout_s: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    """결정 호출 전체 상한 — 재시도 대기 포함 (05 DECISION_RETRY)."""
    providers: dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*$")], DecisionProviderConfig] = (
        Field(default_factory=dict)
    )
    """이름 → provider. manifest 의 ``spec.decision.provider`` 가 이 키를 가리킨다."""


class AccessConfig(BaseModel):
    """Access registry settings (01 Access Control)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # access.registry.DEFAULT_ASK_TIMEOUT_S 와 같은 값 — 설정은 레지스트리를 import 하지 않는다
    ask_timeout_s: float = Field(default=300.0, gt=0, allow_inf_nan=False)
    """물어보기로 붙잡은 호출 (#1072) 의 마감 — 지나면 ``expired`` 이고 강제 지점은 거부한다."""
    # access.registry.DEFAULT_ASK_REMEMBER_S 와 같은 값
    ask_remember_s: float = Field(default=600.0, gt=0, allow_inf_nan=False)
    """승인 기억 (``remember: task``, #1074) 이 운영자 승인 뒤 유효한 시간."""


class ObservabilityConfig(BaseModel):
    """Logging and metrics settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["pretty", "json"] = "json"
    metrics_port: int = Field(default=9090, gt=1023, lt=65536)


class AaestroConfig(BaseModel):
    """The complete framework configuration.

    프레임워크 설정 전체. 모든 섹션이 기본값을 가지므로 빈 파일도 유효하다 —
    운영자가 바꾸고 싶은 것만 적는다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    orchestrator: OrchestratorConfig = Field(default_factory=OrchestratorConfig)
    protocols: ProtocolsConfig = Field(default_factory=ProtocolsConfig)
    registry: RegistryConfig = Field(default_factory=RegistryConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    decision: DecisionConfig = Field(default_factory=DecisionConfig)
    access: AccessConfig = Field(default_factory=AccessConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)

    @model_validator(mode="after")
    def _curation_provider_declared(self) -> AaestroConfig:
        provider = self.memory.curation.provider
        if provider is not None and provider not in self.decision.providers:
            raise ValueError("memory.curation.provider must name a decision.providers key")
        return self


def _coerce(raw: str) -> Any:
    """환경변수 문자열을 YAML 스칼라로 해석한다 — 숫자/불리언이 문자열로 남지 않게."""
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw


def env_overrides(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Collect ``AAESTRO_`` overrides into a nested mapping.

    ``AAESTRO_`` 환경변수를 중첩 매핑으로 모읍니다.
    ``AAESTRO_RUNTIME__NETWORK=x`` → ``{"runtime": {"network": "x"}}``.

    **중첩 구분자가 있는 것만** 설정 override 로 봅니다. 컨테이너에 주입되는
    런타임 env (``AAESTRO_AGENT_TOKEN``, ``AAESTRO_A2A_PORT`` 등) 가 같은
    접두사를 쓰기 때문입니다 — 구분 없이 받으면 그 환경에서 설정 검증이
    통째로 실패합니다 (#182). 최상위 설정 키는 전부 섹션이므로 스칼라
    override 를 잃지 않습니다.

    Args:
        environ: Source environment (defaults to the process environment).

    Returns:
        The nested override mapping.
    """
    source = os.environ if environ is None else environ
    overrides: dict[str, Any] = {}

    # 깊은 키를 나중에 적용해 얕은 키가 자식을 덮어쓰지 못하게 한다.
    # 정렬하지 않으면 결과가 dict 순회 순서에 좌우돼 비결정적이 된다
    paths: list[tuple[list[str], str]] = []
    for key, value in source.items():
        if not key.startswith(ENV_PREFIX):
            continue
        suffix = key[len(ENV_PREFIX) :]
        if NESTED_SEPARATOR not in suffix:
            # 런타임 env — 설정 키가 아니다
            continue
        path = suffix.lower().split(NESTED_SEPARATOR)
        if not all(path):
            continue
        paths.append((path, value))

    for path, value in sorted(paths, key=lambda item: len(item[0])):
        cursor = overrides
        for part in path[:-1]:
            existing = cursor.get(part)
            if not isinstance(existing, dict):
                existing = {}
                cursor[part] = existing
            cursor = existing
        leaf = path[-1]
        # 이미 하위 키가 채워졌으면 스칼라로 덮어쓰지 않는다
        if isinstance(cursor.get(leaf), dict):
            continue
        cursor[leaf] = _coerce(value)

    return overrides


def merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Deep-merge an overlay into a base mapping.

    오버레이를 기반 매핑에 깊게 병합합니다 — 섹션 하나를 덮어써도 나머지
    키가 사라지지 않습니다.
    """
    merged: dict[str, Any] = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = merge(current, value)
        else:
            merged[key] = value
    return merged


def load_config(
    environment: str = DEFAULT_ENVIRONMENT,
    *,
    config_dir: str | Path = DEFAULT_CONFIG_DIR,
    environ: Mapping[str, str] | None = None,
) -> AaestroConfig:
    """Load and validate configuration for one environment.

    한 환경의 설정을 읽어 검증합니다. 파일 값 위에 ``AAESTRO_`` 환경변수가
    덮입니다 — 컨테이너 배포에서 파일을 다시 굽지 않고 조정할 수 있어야 합니다.

    Args:
        environment: Environment name (``dev`` / ``staging`` / ``prod``).
        config_dir: Directory holding ``{environment}.yaml``.
        environ: Source environment for overrides.

    Returns:
        The validated configuration.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if the file is missing, unparseable,
            or fails schema validation — 잘못된 설정으로 기동하지 않습니다.
    """
    path = Path(config_dir) / f"{environment}.yaml"

    try:
        raw = load_yaml_file(path)
    except YamlReadError as err:
        if err.missing:
            raise_detached(
                config_error(
                    "configuration file not found", path=str(path), environment=environment
                )
            )
        raise_detached(
            config_error(
                "configuration file could not be parsed", path=str(path), reason=err.reason
            )
        )

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise config_error("configuration root must be a mapping", path=str(path))

    merged = merge(raw, env_overrides(environ))

    try:
        return AaestroConfig.model_validate(merged)
    except ValidationError as err:
        raise_detached(
            config_error(
                "configuration failed validation",
                path=str(path),
                errors=field_problems(err),
            )
        )


__all__ = [
    "DEFAULT_CONFIG_DIR",
    "DEFAULT_ENVIRONMENT",
    "CONFIG_DIR_ENV",
    "ENVIRONMENT_ENV",
    "REPO_ROOT_ENV",
    "ENV_PREFIX",
    "NESTED_SEPARATOR",
    "A2AConfig",
    "DecisionConfig",
    "DecisionProviderConfig",
    "HealthCheckConfig",
    "AaestroConfig",
    "McpConfig",
    "MemoryConfig",
    "MemoryCurationConfig",
    "ObservabilityConfig",
    "OrchestratorConfig",
    "ProtocolsConfig",
    "RegistryConfig",
    "RegistryRoots",
    "HostLimits",
    "ResourceDefaults",
    "RuntimeConfig",
    "SecretsConfig",
    "ServiceDefaults",
    "config_error",
    "env_overrides",
    "load_config",
    "resolve_environment",
    "merge",
]
