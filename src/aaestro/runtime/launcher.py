"""Agent launch — spec, token, and client in one place.

에이전트 기동의 조립 지점. 컨테이너 스펙 생성 · 토큰 발급 · Control API
클라이언트 구성을 **한 곳에서** 수행한다.

흩어져 있으면 주입한 토큰과 호출에 싣는 토큰이 어긋나 컨테이너는 떴는데
모든 호출이 401 이 되는 상태가 만들어진다.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import structlog

from aaestro.core.errors import NETWORK_RETRY, AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import McpSpec, ResourceSpec
from aaestro.core.routing import rendezvous
from aaestro.memory.client import MEMORY_TOKEN_ENV, MEMORY_URL_ENV
from aaestro.protocols.mcp.transport import MCP_SIDECARS_ENV
from aaestro.resilience import cancel_and_wait, outlast_thread, settle_thread
from aaestro.runtime.control import ControlClient
from aaestro.runtime.docker.engine import (
    AGENT_LABEL,
    DEFAULT_DRAIN_TIMEOUT_S,
    ContainerHandle,
    limits_of,
)
from aaestro.runtime.docker.errors import previous_not_removed
from aaestro.runtime.health import DEFAULT_STARTUP_GRACE_S
from aaestro.runtime.lifecycle import AgentLifecycle, AgentState
from aaestro.runtime.names import ContainerNames, NameKind
from aaestro.runtime.ports import A2APortAllocator
from aaestro.runtime.quota import (
    ResourceTotals,
    check_group_totals,
    check_host_totals,
    check_user_totals,
    sidecar_demand,
)
from aaestro.runtime.sidecars import ROLE_LABEL, SIDECAR_ROLE
from aaestro.runtime.spec import (
    ARTIFACT_QUOTA_ENV,
    DEFAULT_BASE_IMAGE,
    DEPLOYMENT_LABEL,
    LOOPBACK,
    artifact_quota_env,
    build_container_spec,
    legacy_sidecar_name,
)
from aaestro.runtime.tokens import TokenIssuer, authenticated_env

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

    from aaestro.core.manifest import AgentManifest, GroupManifest
    from aaestro.observability.metrics import Metrics
    from aaestro.runtime.docker.engine import ContainerHandle, DockerEngine

log = structlog.get_logger(__name__)

RESTART_REASONS = ("unhealthy", "failed", "gave_up", "permanent")
"""`aaestro_container_restarts_total{reason}` 의 값 — 교체됨 · 교체 기동 실패 · 상한 도달 ·
재시도 불가 기동 실패."""


NANO_CPUS_PER_CORE = 1_000_000_000
"""Docker `HostConfig.NanoCpus` 의 단위 — 코어 하나."""


def _excess(held: tuple[float, int], manifest: AgentManifest) -> ResourceTotals:
    """컨테이너가 선언보다 더 쥔 몫 — 선언보다 적게 쥐었으면 0 (과소 계산하지 않는다)."""
    declared = manifest.spec.runtime.resources
    return ResourceTotals(
        cpu_cores=max(0.0, held[0] - declared.cpu_cores),
        memory_bytes=max(0, held[1] - declared.memory_bytes),
    )


def _largest(parts: Sequence[ResourceTotals]) -> ResourceTotals:
    """성분별 최댓값."""
    return ResourceTotals(
        cpu_cores=max(p.cpu_cores for p in parts),
        memory_bytes=max(p.memory_bytes for p in parts),
    )


@dataclass
class LaunchedAgent:
    """A started agent and the client that can reach it.

    기동된 에이전트와 그것에 닿을 수 있는 클라이언트. 토큰은 이미 양쪽에
    반영되어 있다.
    """

    agent: str
    deployment: str
    """이 레플리카를 세운 배포 — 키 · 컨테이너 이름 · 토큰 · 포트가 모두 이것으로 갈린다 (#476)."""
    handle: ContainerHandle
    client: ControlClient
    lifecycle: AgentLifecycle = field(default_factory=lambda: AgentLifecycle(agent=""))
    """이 레플리카의 02 lifecycle 상태 — 기동·health·정지가 여기로 모인다."""
    # 포트 회수는 **어느 레플리카였는지** 알아야 한다 — 기동 시점의 값을
    # 들고 있지 않으면 정지가 엉뚱한 레플리카의 포트를 놓아준다
    replica: int = 0
    restart_args: dict[str, Any] = field(default_factory=dict, repr=False)
    """재기동에 필요한 인자 — 컨테이너를 새로 만들려면 원래 선언이 있어야 한다."""
    held: tuple[float, int] | None = None
    """컨테이너가 실제로 쥔 (CPU 코어, 메모리 바이트) — 재부착 때 읽는다. 지금 선언이 줄었어도
    떠 있는 컨테이너는 만들 때의 한도를 쥐므로 quota 재검증이 이것을 센다 (#474)."""
    a2a_port: int | None = None
    """할당받은 A2A 포트 — 배포 기록이 재시작 뒤 같은 포트를 돌려줘야 한다 (#243)."""
    stopped: bool = False
    """이 handle 의 컨테이너를 이미 **제거했다** — 실패한 교체가 되돌린 레플리카를
    다음 재시도가 또 정지시켜 이미 없는 컨테이너에 대한 거짓 WARN 을 남기지 않게 막는다.
    제거가 실패했으면 False 로 남아 다음 재시도 · 정지가 다시 지운다 (미아 방지)."""

    async def aclose(self) -> None:
        """클라이언트 연결을 정리한다."""
        await self.client.aclose()


@dataclass(frozen=True)
class _Orphan:
    """취소 · 실패한 기동이 지우지 못한 컨테이너 — 다시 지워질 때까지 quota 에 센다 (#654).

    `LaunchedAgent` 가 아니다: 클라이언트 · lifecycle 이 없고 라우팅 · 감시 대상이 아니다.
    선언은 그 자리일 수 있는 것 전부다 (`_settling` 과 같다 — 과다 계산은 허용, 과소는 아니다).
    """

    handle: ContainerHandle
    deployment: str
    replica: int
    manifests: tuple[AgentManifest, ...]
    """비어 있으면 선언을 읽지 못했다 — 그룹을 몰라 ``held`` 로 호스트 · 사용자 합계에만 든다."""
    a2a_port: int | None = None
    """이 자리가 쥔 포트 — 컨테이너가 지워질 때, 그 자리를 쥔 다른 것이 없으면 놓는다 (#676)."""
    held: tuple[float, int] | None = None
    """재부착 때 읽은 실제 (CPU 코어, 메모리 바이트) 한도 — 선언보다 큰 만큼 더 센다 (#649)."""
    exited: bool = False
    """재부착 때 실행 중이 아니었다 — 자원을 쥐지 않으니 세지 않고 해체까지 추적만 한다 (#1282).

    선언한 사이드카는 떠 있을 수 있다 — 그 몫은 남은 사이드카를 다 찾을 때까지 센다."""


@dataclass(frozen=True)
class MemoryEndpoint:
    """Where an agent reaches the Memory Service, and with what token.

    저장소 자격증명이 아니라 **주소와 불투명 토큰**만 담는다 — 그것이 컨테이너에
    들어가도 되는 전부다.
    """

    url: str
    token: str


def _with_memory(env: dict[str, str], memory: MemoryEndpoint | None) -> dict[str, str]:
    """메모리 접속 정보를 환경에 합친다 — 없으면 그대로 둔다."""
    if memory is None:
        return env
    return {**env, MEMORY_URL_ENV: memory.url, MEMORY_TOKEN_ENV: memory.token}


@dataclass
class AgentLauncher:
    """Starts agents with authentication wired end to end.

    인증이 양쪽에 배선된 채로 에이전트를 기동한다.

    Attributes:
        engine: Creates and starts the container.
        issuer: Mints the token injected into the container and presented by
            the client — **같은 발급자**여야 둘이 일치한다.
        ports: Allocates the A2A port from the runtime's range (03 Rule 2).
            None 이면 포트를 배정하지 않는다 — A2A 를 쓰지 않는 배포와,
            포트를 밖에서 정해 넘기는 테스트가 그 경우다.
    """

    engine: DockerEngine
    issuer: TokenIssuer = field(default_factory=TokenIssuer)
    ports: A2APortAllocator | None = None
    names: ContainerNames = field(default_factory=ContainerNames)
    """컨테이너 · 사이드카 이름 표 (#889) — `DeploymentManager` 가 배포 저장소로 바꿔 끼운다."""
    base_image: str = DEFAULT_BASE_IMAGE
    """이미지 선언이 없을 때의 이미지 — 설정 `runtime.agent_base_image` (#1098)."""
    metrics: Metrics | None = None
    """`aaestro_agent_health` 를 채울 registry — 미주입 시 계측하지 않는다."""
    health_interval_s: float | None = None
    """health 폴링 주기. **None 이면 감시하지 않는다** — 루프의 소유자가
    분명해야 하므로 감시를 원하는 조립만 켠다 (02 Lifecycle Rules 3)."""
    health_sleep: Callable[[float], object] | None = None
    """06 은 시간 의존 로직이 테스트에서 실제로 자는 것을 금지한다."""
    startup_grace_s: float = DEFAULT_STARTUP_GRACE_S
    """Ready 가 되기 전의 유예 — 이 안의 health 실패는 재시작을 일으키지 않는다 (#297)."""
    drain_timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S
    """정지 전 진행 중 태스크를 기다리는 상한 (02 Lifecycle 4, 기본 30s)."""
    groups: Callable[[str], GroupManifest | None] | None = None
    """그룹 이름 → **지금의** 그룹 선언. 기동 · 재시작마다 이것으로 quota 를 본다 — 기동 때의
    스냅샷을 쥐면 그 뒤 늘린 quota 가 재시작에 닿지 않아 정상 레플리카가 Failed 로 끝난다.
    None 이거나 그룹을 찾지 못하면 그룹 quota 는 보지 않는다 (호스트 한도는 본다)."""
    deployer_of: Callable[[str], str] | None = None
    """배포 id → 배포한 주체 (#1109). `user_limits` 와 함께 있어야 사용자 합계를 센다."""
    user_limits: Callable[[str], ResourceSpec | None] | None = None
    """배포한 주체 → CPU · 메모리 상한 (#1109). None 을 돌려주면 (운영자) 보지 않는다 — 그룹 ·
    호스트와 같은 지점에서, 같은 실제 몫으로 그 주체의 배포를 합산한다."""
    host_cpu_cores: float | None = None
    """기동 시 재검증의 호스트 CPU 한도 — None 이면 보지 않는다 (배포 검증과 같은 기본값)."""
    host_memory_bytes: int | None = None
    """기동 시 재검증의 호스트 메모리 한도 — None 이면 보지 않는다."""
    launched: dict[tuple[str, str, int], LaunchedAgent] = field(default_factory=dict)
    """기동된 레플리카 — 키는 **(배포, 에이전트, replica)** 다.

    이름만으로 잡으면 두 번째 레플리카가 첫 핸들을 덮어 컨테이너를 미아로
    만든다. 01 Scalability 는 동일 manifest 의 N replica 기동을 규정한다. 같은 에이전트를
    둘 이상의 배포가 띄울 수 있어 배포가 키에 든다 (#476).
    """
    sidecars_held: dict[tuple[str, str], ResourceTotals] = field(default_factory=dict)
    """재부착 때 읽은 에이전트별 사이드카 몫 (서버마다 선언과 실제 한도 중 큰 쪽의 합, #649).
    사이드카는 레플리카가 아니라 (배포, 에이전트) 에 붙고 레플리카 교체 (`_replace`) 로 다시 서지
    않는다 — 그래서 레플리카 수명과 떼어 두고, 그 (배포, 에이전트) 의 레플리카가 모두 정지로
    사라질 때 `sidecars_reserved` 로 옮긴다."""
    sidecars_reserved: dict[tuple[str, str], tuple[ResourceTotals, str | None]] = field(
        default_factory=dict
    )
    """레플리카가 없는데 사이드카가 남았을 수 있는 (배포, 에이전트) 의 (사이드카 몫, 그룹).

    몫은 max(재부착 때 읽은 실제 한도, 선언 몫) 이다. 레플리카가 모두 정지하면 잡고 (`_forget`),
    배포가 사이드카 제거를 확인하면 놓는다 (`release_sidecars`) — 해체가 사이드카를 치우는 동안과
    제거에 실패해 LOST 로 남은 뒤에도 `admit` 이 센다 (#476 리뷰). 프로세스 메모리라 control
    plane 재시작 뒤에는 재부착이 LOST 배포에 남은 사이드카를 다시 세어 잡는다
    (`restore_sidecars`, #910). 그룹이 None 이면 선언을 읽지 못해 호스트 합계에만 든다."""
    _admitted: dict[tuple[str, str, int], AgentManifest] = field(default_factory=dict, init=False)
    """quota 를 통과했지만 아직 `launched` 에 오르지 않은 기동 — 동시 기동이 서로를 세게 한다."""
    _reserved: dict[tuple[str, str, int], AgentManifest] = field(default_factory=dict, init=False)
    """배포가 `reserve_launch` 로 잡은 기동 — 사이드카를 세우는 await 동안 그 에이전트 ·
    사이드카 몫을 센다 (#908). `_admitted` 와 따로 둔다: 그 표는 `start` 의 중복 기동 거절
    (RT_010) 과 실패 정리가 읽는다. 같은 키가 `_admitted` · `launched` 에 오르면 한 자리로
    센다."""
    _settling: dict[asyncio.Future[Any], tuple[str, list[AgentManifest]]] = field(
        default_factory=dict, init=False
    )
    """취소된 기동 중 엔진이 정리를 넘겨받은 것 (정리 태스크 → (배포, 선언)) — 그 컨테이너가
    아직 생기거나 남아 있을 수 있어 정리가 끝날 때까지 quota 에 센다 (#648). 태스크는 엔진이
    쥔다."""
    _orphans: dict[str, _Orphan] = field(default_factory=dict, init=False)
    """취소 · 실패한 기동이 지우지 못한 컨테이너 (container_id → 자리) — 엔진에게서 넘겨받아
    quota 에 세고, 그 에이전트의 다음 정지 · 그 레플리카의 다음 기동이 다시 지운다 (#654)."""
    _cursors: dict[tuple[str, str], int] = field(default_factory=dict, init=False)
    _starting: dict[tuple[str, str], int] = field(default_factory=dict, init=False)
    _forget_deferred: set[tuple[str, str]] = field(default_factory=set, init=False)
    _ports_deferred: set[tuple[str, str, int, int]] = field(default_factory=set, init=False)
    """이름 표 조회가 실패해 해제를 미룬 (배포, 에이전트, 레플리카, 포트) — 다음 정지 ·
    기동 (어느 배포든) 이 다시 판정한다 (#922). 호출처는 그 뒤 기록을 지우므로 여기 남기지
    않으면 포트가 영영 예약된다."""
    _claiming: dict[tuple[str, str, int], int] = field(default_factory=dict, init=False)
    """기동이 자리를 쥐러 가는 중인 (배포, 에이전트, 레플리카) → 겹친 수 (#922).

    `start` 는 넘겨받은 컨테이너를 지우는 await 동안, 교체 (`_replace`) 는 옛 레플리카를 `launched`
    에서 내린 뒤 새 기동이 끝날 때까지 센다. 그 사이 제거가 끝나면 (`orphan_removed`) 자리는
    `launched` · `_admitted` · `_orphans` 어디에도 없어 이 기록만 쥔다."""
    _sidecars_gone: set[tuple[str, str]] = field(default_factory=set, init=False)
    """미룬 정리를 기다리는 동안 해체가 사이드카 제거를 확인한 (배포, 에이전트) — 그 정리가 예약을
    다시 잡지 않게 한다 (끝난 배포의 예약은 놓을 길이 없다).

    기다리던 기동이 성공해도 지우지 않는다 — 그 레플리카는 사이드카 없이 돌 수 있고 (프록시 배포는
    사이드카 네트워크에 직접 붙지 않는다), 교체 (`_replace`) 는 사이드카를 다시 세우지 않으니 그
    레플리카의 정지도 예약할 몫이 없다. `_forget` 이 소비할 때만 지운다. 배포 id 는 배포마다 새로
    만들고 다시 쓰지 않으므로 남은 표시가 다른 배포에 닿지 않는다."""
    _monitors: dict[tuple[str, str, int], asyncio.Task[None]] = field(
        default_factory=dict, init=False
    )
    _restarts: dict[tuple[str, str, int], asyncio.Task[None]] = field(
        default_factory=dict, init=False
    )
    restart_sleep: Callable[[float], Awaitable[None]] | None = None
    """backoff 대기 — 06 은 테스트가 실제로 자는 것을 금지한다."""

    async def start(
        self,
        manifest: AgentManifest,
        *,
        secrets: Mapping[str, str] | None = None,
        replica: int = 0,
        a2a_port: int | None = None,
        memory: MemoryEndpoint | None = None,
        lifecycle: AgentLifecycle | None = None,
        mounts: Sequence[Mapping[str, Any]] = (),
        image: str | None = None,
        networks: Sequence[str] = (),
        deployment: str,
    ) -> LaunchedAgent:
        """Start one agent with its token injected and wired.

        토큰을 주입하고 클라이언트에 물린 채로 에이전트를 기동합니다.

        Args:
            manifest: The validated agent manifest.
            secrets: Secret values resolved from the scope chain.
            replica: Replica index for the container name.
            memory: Memory Service address and this agent's opaque token —
                **DB 자격증명은 컨테이너에 넣지 않는다** (09 Access Enforcement 1).
            a2a_port: A2A port to use. 생략하면 할당기가 범위에서 고른다 —
                03 은 포트를 runtime 이 준다고 규정한다.
            mounts: Read-only binds carrying declarations into the image
                (`build_container_spec`). 재시작에도 같은 것을 다시 건다.
            image: Baked image for a custom agent (#266). 재시작에도 같은 이미지로
                다시 세운다 — 빠뜨리면 재시작한 컨테이너만 base 이미지로 돈다.
            networks: 더 붙을 네트워크 — 이그레스 프록시 없는 배포의 사이드카 네트워크 (#304).
                재시작에도 같은 것을 다시 건다.
            deployment: 이 컨테이너를 세우는 배포의 id — 이름 · 토큰 · 포트의 키이고 라벨로 실려
                재부착이 남은 컨테이너의 주인을 가른다 (#476 · #676). 재시작에도 같은 것을 다시
                건다.
            lifecycle: 이어붙일 상태. **재시작은 반드시 넘겨야 한다** — 새로
                만들면 `RestartPolicy` 의 창(window)이 리셋되어 crash-loop
                상한(02 Rule 6)이 영원히 걸리지 않는다.

        Returns:
            The launched agent — its client already carries the token.

        Raises:
            AaestroError: RUNTIME/``RT_010`` if this replica is already launched **in this
                deployment** — 다른 배포의 같은 레플리카는 별개입니다 (HTTP 409).
            AaestroError: RUNTIME/``RT_006`` if this replica would push its group
                or the host past the quota — 컨테이너를 만들기 전에 거부합니다.
        """
        agent = manifest.name
        slot = (deployment, agent)
        # 재시작 교체는 lifecycle 을 넘긴다 — 실패하면 `_replace` 가 원래 레플리카를 같은 포트로
        # 되돌리므로 그 포트는 이 기동이 놓을 것이 아니다 (#676)
        replacing = lifecycle is not None
        # 이 start 가 새로 할당한 포트 — 이미 쥔 포트 (정리 중 기동 · 넘겨받은 컨테이너) 는 아니다
        allocated: int | None = None
        # 같은 이름의 컨테이너가 남아 있으면 생성이 이름 충돌로 넘어진다 — 먼저 다시 지운다 (#654).
        # 아래 검사 · 등록보다 앞이라 그 사이에 await 가 끼지 않는다
        # 포트는 놓지 않는다 — 이 자리를 다시 세우는 기동이라 호출자가 같은 레플리카 몫으로 잡았다.
        # 기동이 실패하면 아래 finally 가 그 자리를 쥔 것이 없을 때 놓는다 (#676)
        cleared = [
            o.a2a_port
            for o in self._orphans.values()
            if (o.deployment, o.handle.agent, o.replica) == (deployment, agent, replica)
            and o.a2a_port is not None
        ]
        # 지우는 await 동안 자리를 기록한다 — 이 뒤 `_admitted` 등록까지는 await 가 없다
        self._claim((deployment, agent, replica))
        try:
            await self._remove_orphans(deployment, agent, replica=replica, release_ports=False)
        finally:
            self._unclaim((deployment, agent, replica))
        # 같은 **레플리카**를 두 번 띄우면 첫 핸들을 덮어 컨테이너가 미아가 된다.
        # 다른 레플리카는 별개의 컨테이너이므로 허용한다 (01 Scalability)
        # 기동 중인 같은 레플리카도 — 덮어쓰면 첫 기동의 quota 예약이 사라진다
        if (deployment, agent, replica) in self.launched or (
            deployment,
            agent,
            replica,
        ) in self._admitted:
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_010,
                message="agent replica is already launched",
                agent=agent,
                details={"replica": replica},
            )

        # 기동 중인 레플리카는 아직 목록에 없다 — 이 사이의 늦은 정지가 이미 주입한 토큰을
        # 버리지 못하게 센다 (#623)
        self._starting[slot] = self._starting.get(slot, 0) + 1
        started = False
        # 기동이 고른 컨테이너 이름 — 실패 정리가 표를 다시 읽지 않고 이것을 쓴다
        chosen: str | None = None
        try:
            # 검사와 등록 사이에 await 가 없어야 동시 기동이 둘 다 통과하지 못한다
            self.admit(manifest, deployment=deployment, replica=replica)
            self._admitted[deployment, agent, replica] = manifest
            self._prime_restart_counter(agent)

            # 03 Rule 2 — 포트는 runtime 이 준다. 호출자가 명시하면 그것을 존중하고,
            # 아니면 범위에서 할당한다. A2A 가 꺼진 에이전트는 범위를 소비하지 않는다
            if a2a_port is None and self.ports is not None and manifest.spec.a2a.enabled:
                fresh = self.ports.held(deployment, agent, replica=replica) is None
                a2a_port = self.ports.allocate(deployment, agent, replica=replica)
                if fresh:
                    allocated = a2a_port

            # 그룹 선언은 컨테이너가 못 본다 — 읽는 쪽이 바이트 값만 넘긴다. 재시작이 이 start 를
            # 다시 지나므로 지금의 선언을 따른다
            quotas = None if self.groups is None else artifact_quota_env(manifest, self.groups)
            # 이름 표는 루프 밖에서 읽고 쓴다 (#996). 끊겨도 쓰기가 끝난 뒤에 취소를 올린다 —
            # 되감기의 drop_names 가 늦은 쓰기보다 먼저 와 끝난 배포의 행이 되살아나지 않게
            chosen, sidecar_hosts = await settle_thread(
                self._names_for, manifest, deployment, replica
            )
            spec = build_container_spec(
                manifest,
                env={
                    **_with_memory(
                        authenticated_env(self.issuer, deployment, agent, secrets), memory
                    ),
                    **({ARTIFACT_QUOTA_ENV: quotas} if quotas else {}),
                    **({MCP_SIDECARS_ENV: json.dumps(sidecar_hosts)} if sidecar_hosts else {}),
                },
                replica=replica,
                a2a_port=a2a_port,
                network=self.engine.network,
                mounts=mounts,
                image=image,
                base_image=self.base_image,
                extra_networks=networks,
                deployment=deployment,
                name=chosen,
            )

            # 02 Lifecycle — 이미지는 배포 파이프라인이 굽는다 (Rule 1). runtime 이
            # 보는 것은 Built 이후다
            if lifecycle is None:
                lifecycle = AgentLifecycle(agent=agent)
                lifecycle.transition(AgentState.BUILT)
            # 재시작은 Unhealthy/Failed 에서 다시 올라온다 — 두 전이 모두 허용된다
            lifecycle.transition(AgentState.STARTING)

            handle = await self.engine.start(spec)
            client = ControlClient(
                handle.control_url,
                agent=agent,
                # 05 Retry Layering — runtime 이 재시도 주체다 (읽기만)
                retry=NETWORK_RETRY,
                # 컨테이너에 주입한 것과 같은 토큰 — 발급자가 하나이므로 일치한다
                token=self.issuer.issue(deployment, agent),
            )

            launched = LaunchedAgent(
                agent=agent,
                deployment=deployment,
                handle=handle,
                client=client,
                replica=replica,
                lifecycle=lifecycle,
                restart_args={
                    "manifest": manifest,
                    "secrets": secrets,
                    "memory": memory,
                    "mounts": mounts,
                    "image": image,
                    "networks": networks,
                    "deployment": deployment,
                },
                a2a_port=a2a_port,
            )
            self.launched[deployment, agent, replica] = launched
            # 등록된 레플리카가 토큰을 쓴다 — 정지가 미뤄 둔 해제는 이제 무효다
            self._forget_deferred.discard(slot)
            self._watch(launched)
            log.info(
                "agent launched",
                deployment_id=deployment,
                agent=agent,
                container_id=handle.short_id,
                image=handle.image,
                port=handle.control_port,
            )
            started = True
            return launched
        finally:
            # 표에 없으면 이 레플리카는 컨테이너를 만든 적이 없다 — 엔진이 쥔 정리도 없다 ("").
            # 이름 표는 루프 밖에서, 이 기동이 자리 (`_admitted`) 를 쥔 동안에만 읽는다 — 그 사이
            # 같은 레플리카의 다른 기동이 들어와 그 자리를 아래 pop 이 빼앗지 못하게. 읽는 사이 온
            # 취소는 아래 정리를 다 마친 뒤에 올린다
            lookup_failed: BaseException | None = None  # 조회가 넘어진 원인 — 경고에 종류만 싣는다
            late_cancel = False
            found: str | None = None  # 표의 이름 (없으면 "") — 조회가 넘어졌으면 None
            releasing = (
                []
                if started or replacing
                else cleared
                if allocated is None
                else [*cleared, allocated]
            )
            if (
                not started
                and (chosen is None or releasing)
                and (deployment, agent, replica) in self._admitted
            ):
                try:
                    looked_up, late_cancel = await outlast_thread(
                        self.names.find, NameKind.AGENT, deployment, agent, str(replica)
                    )
                    found = looked_up or ""
                except Exception as err:  # noqa: BLE001 — 아래 정리를 막지 않는다
                    lookup_failed = err
                except asyncio.CancelledError as err:  # 조회 실패 + 취소 — 정리 뒤에 올린다
                    lookup_failed, late_cancel = err.__cause__ or err, True
                if chosen is None:
                    chosen = found
            try:
                reserved = self._admitted.pop((deployment, agent, replica), None)
                if reserved is not None and not started:
                    # 고른 이름이 있으면 조회 실패는 정리 추적과 무관하다 — 포트만 미룬다
                    failure = lookup_failed if chosen is None else None
                    if chosen is not None:
                        try:
                            self._settle(
                                reserved, deployment=deployment, replica=replica, name=chosen
                            )
                        except Exception as err:  # noqa: BLE001 — 기동 기록 정리를 막지 않는다
                            failure = err
                    if failure is not None:
                        log.warning(
                            "failed launch cleanup not tracked; name lookup failed",
                            deployment_id=deployment,
                            agent=agent,
                            replica=replica,
                            error=type(failure).__name__,
                        )
                try:
                    for port in releasing:
                        # 조회가 넘어졌으면 다시 읽지 않고 조회 실패로 다룬다 — 포트를 미룬다
                        self.release_if_unowned(
                            deployment,
                            agent,
                            replica,
                            port,
                            name=found,
                            lookup_failed=lookup_failed,
                        )
                    if not replacing:
                        # 교체는 실패하면 원래 레플리카가 같은 포트로 돌아오므로 판정하지 않는다
                        # (#676). 방금 조회가 넘어진 자리는 다시 묻지 않는다 — 루프 위 재조회다
                        self._retry_deferred_ports(
                            skip={(deployment, agent, replica, port) for port in releasing}
                            if lookup_failed
                            else frozenset()
                        )
                finally:
                    # 포트 정리가 넘어져도 기동 기록은 내린다 — 남으면 정지 · 토큰 해제가 영영
                    # 미뤄진다
                    self._starting[slot] -= 1
                    if not self._starting[slot]:
                        del self._starting[slot]
                        # 정지가 미뤄 둔 토큰 해제 — 기동이 실패 · 취소돼 남은 레플리카가 없으면
                        # 여기서 끝낸다. 재시작 교체의 실패는 정지가 미룬 것이 아니므로 토큰을
                        # 지키고 원래 레플리카가 되돌아온다
                        if slot in self._forget_deferred:
                            self._forget_deferred.discard(slot)
                            if not self.replicas_of(agent, deployment=deployment):
                                self._forget(deployment, agent, manifest)
                        elif (
                            not started and not replacing and self._token_unheld(deployment, agent)
                        ):
                            # 첫 기동이 취소 · 실패했고 되감기가 멈출 레플리카도 없다 — 발급만 남은
                            # 토큰
                            self.issuer.forget(deployment, agent)
            except Exception as err:
                # 정리가 넘어져도 미룬 취소는 올라간다 — 정리 예외는 원인으로 남긴다
                if late_cancel:
                    raise asyncio.CancelledError from err
                raise
            if late_cancel:
                raise asyncio.CancelledError

    def _names_for(
        self, manifest: AgentManifest, deployment: str, replica: int
    ) -> tuple[str, dict[str, str]]:
        """레플리카의 컨테이너 이름과 사이드카 주소 (서버 → 표의 이름, #889) — 표를 읽고 쓴다."""
        agent = manifest.name
        return self.names.agent(deployment, agent, replica), {
            s.name: self.names.sidecar(deployment, agent, s.name)
            for s in manifest.spec.mcp.servers
            if s.sidecar is not None
        }

    def _token_unheld(self, deployment: str, agent: str) -> bool:
        """이 (배포, 에이전트) 의 토큰을 쥘 것이 없다 (레플리카 · 넘겨받은 컨테이너 · 정리 중 기동).

        제거에 실패한 컨테이너 · 엔진이 정리 중인 기동은 토큰을 쥔 채 남고 다음 정지가 다시
        판정한다 (02 Lifecycle 5). 진행 중인 기동은 호출자가 이미 거른다 (`_starting`).
        """
        if self.replicas_of(agent, deployment=deployment):
            return False
        if any(
            (o.deployment, o.handle.agent) == (deployment, agent) for o in self._orphans.values()
        ):
            return False
        return not any(
            dep == deployment and h.name == agent
            for dep, helds in self._settling.values()
            for h in helds
        )

    def _settle(self, manifest: AgentManifest, *, deployment: str, replica: int, name: str) -> None:
        """실패 · 취소된 기동의 정리가 엔진에 넘어갔으면 끝날 때까지 quota 자리를 옮겨 쥔다.

        이름의 정리 **전부** 를 쥔다 — 같은 레플리카가 차례로 취소되면 여럿이다. 하나가 끝나면
        다시 찾는다: 끊긴 정리가 넘긴 제거가 그 이름으로 이어 맡겨진다 (#648). 어느 정리가 어느
        선언의 것인지는 가를 수 없어 자리마다 선언을 전부 쌓는다 — 과다 계산은 허용하고 과소
        계산은 하지 않는다. ``name`` 은 표의 이름이고 표에 없으면 ``""`` 다.
        """

        def settled(done: asyncio.Future[Any]) -> None:
            helds = self._settling.pop(done, (deployment, []))[1]
            # 정리가 제거에 실패했으면 그 컨테이너를 이 자리의 선언으로 넘겨받는다 (#654)
            self._own_orphans(name, deployment=deployment, replica=replica, manifests=helds)
            for held in helds:
                self._settle(held, deployment=deployment, replica=replica, name=name)
            # 정리가 끝났다 — 그동안 남겨 둔 포트를 이제 쥔 것이 없으면 놓는다 (#686)
            port = (
                None
                if self.ports is None
                else self.ports.held(deployment, manifest.name, replica=replica)
            )
            if port is not None:
                self.release_if_unowned(deployment, manifest.name, replica, port)

        # 그 자리에서 끝난 정리의 제거 실패 — 엔진이 넘겨준다 (#654)
        self._own_orphans(name, deployment=deployment, replica=replica, manifests=[manifest])
        for cleanup in self.engine.pending_cleanups(name):
            if cleanup not in self._settling:
                self._settling[cleanup] = (deployment, [])
                cleanup.add_done_callback(settled)
            if manifest not in self._settling[cleanup][1]:
                self._settling[cleanup][1].append(manifest)

    def _own_orphans(
        self, name: str, *, deployment: str, replica: int, manifests: Sequence[AgentManifest]
    ) -> None:
        """엔진이 지우지 못한 이 이름의 컨테이너를 넘겨받는다 — 소유자는 launcher 하나다 (#654).

        엔진은 그 컨테이너를 만든 기동의 선언을 모른다 — 정리 완료 콜백보다 다른 기동의 실패
        처리가 먼저 돌면 여기로 작은 선언이 온다. 그래서 이 에이전트의 정리 중인 선언을 전부
        붙인다 (과다 계산은 허용, 과소 계산은 하지 않는다).
        """
        for handle in self.engine.take_orphans(name):
            settling = [
                h
                for dep, helds in self._settling.values()
                for h in helds
                if dep == deployment and h.name == handle.agent
            ]
            log.warning(
                "agent start left a container behind; kept for a retry",
                deployment_id=deployment,
                agent=handle.agent,
                container_id=handle.short_id,
                image=handle.image,
            )
            port = (
                None
                if self.ports is None
                else self.ports.held(deployment, handle.agent, replica=replica)
            )
            self._orphans[handle.container_id] = _Orphan(
                handle, deployment, replica, (*manifests, *settling), port
            )

    async def _remove_orphans(
        self, deployment: str, agent: str, *, replica: int | None, release_ports: bool = True
    ) -> None:
        """넘겨받은 컨테이너를 다시 지운다 — 지워지면 quota 자리를 푼다 (#654).

        실패하면 그대로 남아 다음 정지 · 기동이 또 지운다. 이미 없는 컨테이너는 제거 성공이다.
        """
        for container_id, orphan in list(self._orphans.items()):
            if (orphan.deployment, orphan.handle.agent) != (deployment, agent) or replica not in (
                None,
                orphan.replica,
            ):
                continue

            def removed(container_id: str = container_id) -> None:
                # 기다리던 쪽이 끊겨도 보낸 제거가 끝나면 푼다 (#648 의 on_removed 와 같은 결)
                self.orphan_removed(container_id, release_port=release_ports)

            if await self.engine.stop(orphan.handle, on_removed=removed):
                removed()

    async def keep_orphan(
        self,
        handle: ContainerHandle,
        *,
        deployment: str,
        replica: int,
        manifest: AgentManifest | None,
        a2a_port: int | None = None,
    ) -> None:
        """Take over a container a previous process left behind (#676).

        재부착이 붙이지 않은 배포의 남은 컨테이너를 넘겨받는다 — 기동이 남긴 것
        (`_own_orphans`) 과 같이 quota 에 세고, 그 에이전트의 다음 정지 · 그 레플리카의 다음 기동이
        지운다. ``a2a_port`` 는 호출자가 이미 예약한 것이고 지워질 때 놓는다.

        실제 한도를 읽어 선언보다 크면 그만큼 더 센다 (#649). 읽지 못하면 선언으로 세고, 선언도
        없으면 몫 없이 추적만 한다 (WARN) — `restore_sidecars` 와 같은 결이다 (#1282). 종료된
        컨테이너는 선언한 사이드카 몫만 쥐고 추적하며, 상태를 읽지 못하면 센다.

        같은 레플리카의 선예약 (`prereserve`) 은 여기서 놓는다 — 몫을 세기 시작하는 그 순간이라
        두 번 세지도, 빠뜨리지도 않는다.
        """
        manifests = () if manifest is None else (manifest,)
        orphan = _Orphan(handle, deployment, replica, manifests, a2a_port)
        # 한도를 기다리기 전에 올린다 — 그 사이 해체가 지우면 기록이 빠지고, 되살리지 않는다
        self._orphans[handle.container_id] = orphan
        if manifests:
            self.release_launch(handle.agent, deployment=deployment, replica=replica)
        exited = await self._exited(handle.container_id, handle.agent, handle.image, deployment)
        held = (
            None
            if exited
            else await self._held_by(
                handle.container_id, handle.agent, handle.image, deployment, report=False
            )
        )
        if handle.container_id in self._orphans:
            self._orphans[handle.container_id] = replace(orphan, held=held, exited=exited)
        if not manifests:  # 선언을 모르는 고아는 한도를 읽은 지금부터 세어진다
            self.release_launch(handle.agent, deployment=deployment, replica=replica)
        if held is None and not exited:
            log.warning(
                "left agent container limits unreadable",
                deployment_id=deployment,
                agent=handle.agent,
                container_id=handle.short_id,
                image=handle.image,
                counted_by="nothing" if manifest is None else "declaration",
            )
        log.warning(
            "agent container left by an interrupted or lost deployment; kept for removal",
            deployment_id=deployment,
            agent=handle.agent,
            container_id=handle.short_id,
            image=handle.image,
        )

    async def _exited(self, container_id: str, agent: str, image: str, deployment: str) -> bool:
        """종료된 컨테이너인가 — 상태를 읽지 못하면 False (과소 계산보다 세는 쪽이 안전하다)."""
        try:
            state = await asyncio.to_thread(self.engine.client.inspect, container_id)
        except Exception as err:  # noqa: BLE001 — 세는 쪽으로 닫는다; 로그로 드러낸다
            log.warning(
                "left agent container state unreadable; counted as running",
                deployment_id=deployment,
                agent=agent,
                container_id=container_id[:12],
                image=image,
                error=type(err).__name__,
            )
            return False
        return state.get("Running") is False

    def orphan_removed(self, container_id: str, *, release_port: bool = True) -> None:
        """넘겨받은 컨테이너가 지워졌다 — 자리를 풀고 재부착이 예약한 포트를 놓는다.

        launcher 밖의 제거 (해체의 라벨 정리) 도 이것으로 알린다 — 기록이 남으면 지워진
        컨테이너를 계속 센다 (#676). 모르는 id 는 아무 일도 없다.
        """
        orphan = self._orphans.pop(container_id, None)
        if orphan is not None and orphan.a2a_port is not None and release_port:
            self.release_if_unowned(
                orphan.deployment, orphan.handle.agent, orphan.replica, orphan.a2a_port
            )

    def release_if_unowned(
        self,
        deployment: str,
        agent: str,
        replica: int,
        port: int,
        *,
        name: str | None = None,
        lookup_failed: BaseException | None = None,
    ) -> None:
        """Release a replica's A2A port unless something still holds that slot.

        그 자리를 쥔 레플리카 · 기동 · 넘겨받은 컨테이너 · 엔진이 아직 정리 중인 기동이 없을 때만
        포트를 놓는다 (#676). 정리 중인 기동은 제거에 실패하면 그 포트를 쥔 채 남으므로, 정리가
        끝날 때 (`_settle`) 다시 본다 (#686). ``name`` 은 호출자가 루프 밖에서 미리 읽은 표의 이름
        (없으면 ``""``) — ``None`` 이면 여기서 읽는다. ``lookup_failed`` 는 그 미리 읽기가 넘어진
        원인 — 있으면 다시 읽지 않고 (루프를 세우지 않게) 조회 실패로 다룬다.
        """
        key = (deployment, agent, replica)
        if key in self._claiming:
            # 기동이 같은 포트로 이 자리를 쥐러 가는 중 — 미룬 항목은 남겨 그 뒤의 판정에 맡긴다
            return
        self._ports_deferred.discard((deployment, agent, replica, port))
        if self.ports is None or key in self.launched or key in self._admitted:
            return
        failure = lookup_failed
        if failure is None and name is None:
            try:
                name = self.names.find(NameKind.AGENT, deployment, agent, str(replica))
            except Exception as err:  # noqa: BLE001 — 소유를 모르면 놓지 않는다
                failure = err
        if failure is not None:
            # 엔진이 그 이름으로 정리 중일 수 있다 — 쥔 채로 두고 다음 정지 · 기동이 다시 본다
            self._ports_deferred.add((deployment, agent, replica, port))
            log.warning(
                "a2a port kept; name lookup failed",
                deployment_id=deployment,
                agent=agent,
                replica=replica,
                port=port,
                error=type(failure).__name__,
            )
            return
        if name and self.engine.pending_cleanups(name):
            return
        if any((o.deployment, o.handle.agent, o.replica) == key for o in self._orphans.values()):
            return
        self.ports.release(deployment, agent, replica=replica, port=port)

    def _claim(self, key: tuple[str, str, int]) -> None:
        self._claiming[key] = self._claiming.get(key, 0) + 1

    def _unclaim(self, key: tuple[str, str, int]) -> None:
        self._claiming[key] -= 1
        if not self._claiming[key]:
            del self._claiming[key]

    def _retry_deferred_ports(
        self, *, skip: Collection[tuple[str, str, int, int]] = frozenset()
    ) -> None:
        """조회 실패로 미룬 포트 해제를 전부 다시 판정한다 — 또 실패하면 남는다 (#922).

        자기 자리만 보지 않는다: 기동 실패로 FAILED 가 된 배포는 정지 · 기동이 다시 오지 않으므로
        다른 배포의 정지 · 기동이 대신 본다. 판정은 `release_if_unowned` 의 소유 조건 그대로라
        뜬 · 기동 중 · 자리를 쥐러 가는 기동 (`_claiming`) · 정리 중 · 넘겨받은 자리의 포트는
        놓지 않는다. ``skip`` 은 방금 조회가 넘어져 미룬 포트 — 곧바로 다시 묻지 않는다.
        같은 자리에 앞서 미뤄 둔 다른 포트는 그대로 다시 판정한다.
        """
        for d, a, r, port in sorted(self._ports_deferred):
            if (d, a, r, port) not in skip:
                self.release_if_unowned(d, a, r, port)

    def orphans_of(self, agent: str, *, deployment: str) -> list[ContainerHandle]:
        """이 배포의 이 에이전트의 넘겨받은 컨테이너 중 아직 지워지지 않은 것."""
        return [
            o.handle
            for o in self._orphans.values()
            if (o.deployment, o.handle.agent) == (deployment, agent)
        ]

    def admit(self, manifest: AgentManifest, *, deployment: str, replica: int = 0) -> None:
        """Check that one more replica fits the group and host quota.

        이 레플리카를 더해도 그룹 · 호스트 quota 안인지 — 떠 있는 컨테이너 기준으로 센다.
        `start` 가 컨테이너를 만들기 직전에 부르고, 배포는 사이드카를 세우기 전에도 부른다.

        배포 검증은 선언을 세고, 여기는 실제를 센다 (#474): 컨테이너가 남아 있는 레플리카
        (제거에 실패한 Stopped 포함) 와 quota 를 통과해 기동 중인 레플리카, 취소돼 엔진이 아직
        정리 중인 기동 (#648), 취소된 기동의 제거에 실패해 남은 컨테이너 (#654), 그리고 이번 것.
        제거된 컨테이너 (`stopped`) 는 자원을 쥐지 않는다. 재부착한 컨테이너는 선언과 실제
        한도 (`held`) 중 큰 쪽으로 센다 — 재사용한 사이드카도 서버마다 그렇고, 레플리카 교체를
        넘어 센다 (`sidecars_held`, #649). 떠 있는 것만 있으면 배포 검증의 `demand_of` 와 같은
        값이다.
        그룹 quota 는 부를 때마다 `groups` 로 지금의 선언을 찾는다 (01 Group Rules 4).
        사용자가 배포한 것이면 그 주체의 배포 합계도 그 상한 (`user_limits`) 과 대조한다 (#1109).

        Raises:
            AaestroError: RUNTIME/``RT_006`` if the group, user or host quota would be exceeded.
        """
        group = None if self.groups is None else self.groups(manifest.group)
        deployer = None if self.deployer_of is None else self.deployer_of(deployment)
        limits = (
            None if deployer is None or self.user_limits is None else self.user_limits(deployer)
        )
        live: dict[tuple[str, str, int], AgentManifest] = {**self._reserved, **self._admitted}
        excess: dict[tuple[str, str], ResourceTotals] = {}
        for key, launched in self.launched.items():
            held = launched.restart_args.get("manifest")
            # shortcut: restart_args 없이 adopt 한 레플리카는 셀 수 없다 — 배포 경로는 늘 싣는다
            if launched.stopped or held is None:
                continue
            live.setdefault(key, held)
            if launched.held is not None:
                excess[key[:2]] = excess.get(key[:2], ResourceTotals()).plus(
                    _excess(launched.held, held)
                )
        live[deployment, manifest.name, replica] = manifest

        # 자리 (slot) 마다 그 자리일 수 있는 선언들 — 떠 있는 자리는 하나, 정리 중인 자리는 여럿.
        # 에이전트 몫 · 사이드카 몫의 단위는 (배포, 에이전트) 다 — 같은 에이전트를 둘 이상의 배포가
        # 띄우면 배포마다 실제 자원으로 센다 (#476)
        slots: dict[tuple[str, str], list[list[AgentManifest]]] = {}
        for (dep, name, _), held in live.items():
            slots.setdefault((dep, name), []).append([held])
        for dep, helds in self._settling.values():
            slots.setdefault((dep, helds[0].name), []).append(helds)
        reserved_sidecars = dict(self.sidecars_reserved)
        for orphan in self._orphans.values():
            if not orphan.manifests:
                continue  # 선언이 없으면 자리로 셀 수 없다 — 아래에서 실제 한도로 센다
            owner = (orphan.deployment, orphan.handle.agent)
            if orphan.exited:
                # 사이드카는 떠 있을 수 있다 — 찾기 전 (`_count_orphans_alone`) 에는 선언 몫을 센다
                parts = [sidecar_demand(held) for held in orphan.manifests]
                if owner in reserved_sidecars:
                    parts.append(reserved_sidecars[owner][0])
                reserved_sidecars[owner] = (_largest(parts), orphan.manifests[0].group)
                continue
            slots.setdefault(owner, []).append(list(orphan.manifests))
            if orphan.held is not None:
                excess[owner] = excess.get(owner, ResourceTotals()).plus(
                    _excess(orphan.held, orphan.manifests[0])
                )

        host = ResourceTotals()
        members = ResourceTotals()
        users = ResourceTotals()

        def mine(dep: str) -> bool:
            return (
                limits is not None
                and self.deployer_of is not None
                and (self.deployer_of(dep) == deployer)
            )

        for owner, owned in slots.items():
            # 자리마다 선언이 다를 수 있다 (취소된 재기동) — 에이전트 몫과 사이드카 몫을 따로,
            # 성분별 최댓값으로 세어 과소 계산하지 않는다. 사이드카는 에이전트당 한 번이다 (#648)
            helds = [held for slot in owned for held in slot]
            each = [held.spec.runtime.resources for held in helds]
            # 사이드카 몫은 직접 센다 — 합계에서 빼면 부동소수 오차로 딱 맞는 quota 를 넘긴다
            sidecars = [sidecar_demand(held) for held in helds]
            if owner in self.sidecars_held:
                sidecars.append(self.sidecars_held[owner])
            if owner in reserved_sidecars:
                sidecars.append(reserved_sidecars[owner][0])
            demand = ResourceTotals(
                cpu_cores=max(r.cpu_cores for r in each) * len(owned)
                + max(s.cpu_cores for s in sidecars),
                memory_bytes=max(r.memory_bytes for r in each) * len(owned)
                + max(s.memory_bytes for s in sidecars),
                agents=len(owned),
            ).plus(excess.get(owner, ResourceTotals()))
            host = host.plus(demand)
            if group is not None and any(held.group == group.name for held in helds):
                members = members.plus(demand)
            if mine(owner[0]):
                users = users.plus(demand)
        for owner, (reserved, member_of) in reserved_sidecars.items():
            if owner in slots:
                continue  # 위에서 그 자리의 사이드카 몫과 함께 셌다
            host = host.plus(reserved)
            if group is not None and member_of == group.name:
                members = members.plus(reserved)
            if mine(owner[0]):
                users = users.plus(reserved)
        for orphan in self._orphans.values():
            if orphan.manifests or orphan.held is None:
                continue
            share = ResourceTotals(cpu_cores=orphan.held[0], memory_bytes=orphan.held[1])
            host = host.plus(share)
            if mine(orphan.deployment):
                users = users.plus(share)
        try:
            if group is not None:
                check_group_totals(group, members, agent=manifest.name)
            if limits is not None:
                check_user_totals(limits, users)
            check_host_totals(
                host, cpu_cores=self.host_cpu_cores, memory_bytes=self.host_memory_bytes
            )
        except AaestroError as err:
            log.error(
                "agent launch refused by quota",
                deployment_id=deployment,
                agent=manifest.name,
                replica=replica,
                error_code=err.code,
            )
            raise

    def reserve_launch(self, manifest: AgentManifest, *, deployment: str, replica: int = 0) -> None:
        """Admit one replica and hold its share until `release_launch` (#908).

        `admit` 하고 그 자리를 잡는다 — 검사와 예약 사이에 await 가 없어 동시 기동이 둘 다
        통과하지 못한다. 배포가 사이드카를 세우기 전에 부르고 `start` 가 끝나면 놓는다.

        Raises:
            AaestroError: RUNTIME/``RT_006`` if the group or host quota would be exceeded,
                ``RT_010`` if the replica is already reserved.
        """
        key = (deployment, manifest.name, replica)
        if key in self._reserved:
            # 덮어쓰면 먼저 끝난 쪽의 release 가 나중 기동의 몫까지 푼다 — start 의 중복 기동과 같다
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_010,
                message="agent replica is already launched",
                agent=manifest.name,
                details={"replica": replica},
            )
        self.admit(manifest, deployment=deployment, replica=replica)
        self._reserved[key] = manifest

    def prereserve(self, manifest: AgentManifest, *, deployment: str, replica: int = 0) -> bool:
        """재부착이 넘겨받기 전의 레플리카 몫을 거절 없이 잡는다 (#1050).

        `release_launch` 로 놓는다. 재부착은 quota 로 거절하지 않는다 — 떠 있던 컨테이너는 이미
        자원을 쥐고 있다. 이미 예약이 있으면 건드리지 않고 False 다 — 그 예약의 주인이 놓는다.
        """
        key = (deployment, manifest.name, replica)
        if key in self._reserved:
            return False
        self._reserved[key] = manifest
        return True

    def release_launch(self, agent: str, *, deployment: str, replica: int = 0) -> None:
        """Drop the share held by `reserve_launch` — 기동이 끝났거나 실패 · 취소됐다."""
        self._reserved.pop((deployment, agent, replica), None)

    def _watch(self, launched: LaunchedAgent, *, ready_once: bool = False) -> None:
        """Start this replica's health loop, when supervision is on.

        02 Lifecycle Rules 3 — Ready 인 에이전트는 주기적으로 확인한다.

        **첫 성공이 Ready 로 올린다**: 02 Rule 2 는 "기동 → initialize() →
        health OK 가 되어야 그래프에 attach" 라고 규정한다. 기동만으로 Ready 를
        선언하면 initialize 가 끝내 실패한 컨테이너가 태스크를 받는다.
        기동 성공 판정은 **runtime 이** 하므로 monitor 가 아니라 여기서 올린다.
        """
        if self.health_interval_s is None:
            return

        from aaestro.runtime.health import HealthMonitor

        monitor = HealthMonitor(
            deployment_id=launched.deployment,
            agent=launched.agent,
            probe=launched.client,
            lifecycle=launched.lifecycle,
            replica=launched.replica,
            interval_s=self.health_interval_s,
            # 기동이 확인 주기보다 길어도 뜨는 중인 컨테이너를 재시작하지 않는다 (#297)
            startup_grace_s=self.startup_grace_s,
            ready_once=ready_once,
            metrics=self.metrics,
            sleep=self.health_sleep,
            on_state=lambda state, healthy: self._promote(launched, state, healthy=healthy),
        )
        self._monitors[launched.deployment, launched.agent, launched.replica] = asyncio.create_task(
            self._poll(launched, monitor),
            name=f"health-{launched.deployment}-{launched.agent}-{launched.replica}",
        )

    async def _poll(self, launched: LaunchedAgent, monitor: Any) -> None:
        """Drive one replica's health loop until it is stopped.

        레플리카 하나의 health 루프를 정지될 때까지 돌립니다.

        루프가 예외로 죽으면 그 레플리카는 **영원히 감시되지 않는다** —
        조용히 사라지지 않도록 남기고, 다른 레플리카는 계속 돈다.
        """
        try:
            await monitor.run()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            log.error(
                "agent health loop stopped",
                deployment_id=launched.deployment,
                agent=launched.agent,
                container_id=launched.handle.short_id,
                exc_info=err,
            )

    def _schedule_restart(self, launched: LaunchedAgent) -> None:
        """Kick off this replica's restart, once.

        재시작을 **한 번만** 건다: 감시 루프는 계속 돌아 Unhealthy 를 반복해서
        보고하므로, 진행 중인 재시작이 있으면 겹쳐 걸지 않는다.
        """
        key = (launched.deployment, launched.agent, launched.replica)
        running = self._restarts.get(key)
        if running is not None and not running.done():
            return
        self._restarts[key] = asyncio.create_task(
            self._restart(launched),
            name=f"restart-{launched.deployment}-{launched.agent}-{launched.replica}",
        )

    async def _restart(self, launched: LaunchedAgent) -> None:
        """Replace an unhealthy replica's container after a backoff, until it stands.

        02 Lifecycle Rules 6 — Unhealthy 는 exponential backoff 로 재시작하고,
        상한을 넘으면 Failed 로 간다.

        **재기동이 실패해도 이 태스크 안에서 다시 시도한다** (#482): 교체는 감시 루프를
        먼저 멈추므로, 실패한 뒤 "다음 health 확인" 은 오지 않는다. 재시도마다 같은
        lifecycle 의 `plan_restart` 를 거치므로 실패한 재기동도 창 안의 재시작으로 세어
        crash-loop 상한이 걸린다. 루프는 `_restarts` 가 쥔 이 태스크 하나라 정지가
        끊을 수 있다 (07 Async 5). 다시 시도하는 것은 일시 장애 (`retryable`) 뿐이다 —
        재시도 불가 실패는 바로 Failed 로 간다 (#520).

        `tenacity` 를 쓰지 않는다: 대기와 포기의 판단 주체는 lifecycle 의 `RestartPolicy` 다
        (창 안의 횟수 — 이 연쇄 밖의 재시작도 센다). 재시도기를 하나 더 두면 상한이 두 곳에서
        갈린다 (05 Retry Layering).

        **재시작은 runtime 계층에서만** 한다 (05 Retry Layering): 노드 재시도나
        Control API 재시도와 곱해지면 한 번의 장애가 여러 겹으로 늘어난다.
        """
        agent = launched.agent
        key = (launched.deployment, agent, launched.replica)
        delay = self._plan_restart(launched)
        if delay is None:
            # 포기한 레플리카를 계속 두드리지 않는다 — 실패한 교체 뒤에는 감시가 이미 없다
            await self._unwatch(launched)
            return
        attempt = 1
        while True:
            await self._sleep_restart(delay)
            if launched.lifecycle.state is AgentState.READY:
                # 대기 중 감시가 Ready 로 되돌렸다 — 회복한 컨테이너를 지우지 않는다 (PR #541).
                # 이 확인과 `_replace` 의 감시 취소 사이에 await 가 없어야 그 창이 닫힌다.
                # 교체하지 않았으니 계획에서 센 재시작도 되돌린다 — 깜빡임이 상한을 쓰지 않게
                launched.lifecycle.restart_policy.withdraw_restart()
                log.info(
                    "agent recovered before restart",
                    deployment_id=launched.deployment,
                    agent=agent,
                    container_id=launched.handle.short_id,
                    image=launched.handle.image,
                    attempt=attempt,
                )
                return
            try:
                await self._replace(launched)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                if isinstance(err, AaestroError) and not err.retryable:
                    # 05 Retry Rule 2 — 같은 선언으로 다시 세워도 같은 실패다 (#520)
                    self._fail_permanently(launched, err)
                    return
                # runtime 은 살아 있어야 한다 — 실패를 세고 다음 backoff 로 넘어간다
                self._record_restart(agent, reason="failed")
                delay = self._plan_restart(launched, last_error=err)
                if delay is None:
                    return
                # 05 Retry Rule 4 — delay_ms 는 **다음** 시도 전의 대기다
                log.warning(
                    "agent restart failed; retrying",
                    deployment_id=launched.deployment,
                    agent=agent,
                    container_id=launched.handle.short_id,
                    image=launched.handle.image,
                    attempt=attempt,
                    max_attempts=launched.lifecycle.restart_policy.max_in_window,
                    delay_ms=round(delay * 1000),
                    error_code=getattr(err, "code", None),
                    exc_info=err,
                )
                attempt += 1
                continue

            revived = self.launched[key]
            log.info(
                "agent restarted",
                deployment_id=launched.deployment,
                agent=agent,
                container_id=revived.handle.short_id,
                image=revived.handle.image,
                attempt=attempt,
                delay_ms=round(delay * 1000),
            )
            self._record_restart(agent, reason="unhealthy")
            return

    def _plan_restart(
        self, launched: LaunchedAgent, *, last_error: BaseException | None = None
    ) -> float | None:
        """다음 재시작 전 대기 — 상한을 넘었으면 None 이다 (Failed 로 옮기고 알린다).

        `last_error` 는 직전 재기동의 실패 — 포기 로그가 원인을 잃지 않게 싣는다.
        """
        try:
            return launched.lifecycle.plan_restart()
        except AaestroError as err:
            # RT_008 — 상한 초과. lifecycle 이 이미 Failed 로 옮겼다
            log.error(
                "agent restart limit exceeded",
                deployment_id=launched.deployment,
                agent=launched.agent,
                container_id=launched.handle.short_id,
                image=launched.handle.image,
                error_code=ErrorCode.RT_008,
                # 직전 재기동 실패의 원인 — None 이면 이번 연쇄의 첫 계획에서 포기했다
                last_error_code=getattr(last_error, "code", None),
                exc_info=err,
            )
            self._record_restart(launched.agent, reason="gave_up")
            return None

    def _fail_permanently(self, launched: LaunchedAgent, err: AaestroError) -> None:
        """재시도 불가 기동 실패 — 상한까지 반복하지 않고 바로 Failed 로 보낸다.

        상한 초과 (`gave_up`) 와 같이 사유를 따로 센다: 원인이 crash-loop 가 아니라 선언 · 이미지
        같은 설정 문제라 대응이 다르다. 감시는 `_replace` 가 이미 멈췄다.
        """
        # `_replace` 가 실패한 레플리카를 Unhealthy 로 되돌려 두었다 — 거기서 Failed 는 합법 전이다
        launched.lifecycle.transition(AgentState.FAILED)
        log.error(
            "agent restart failed permanently",
            deployment_id=launched.deployment,
            agent=launched.agent,
            container_id=launched.handle.short_id,
            image=launched.handle.image,
            error_code=err.code,
            exc_info=err,
        )
        self._record_restart(launched.agent, reason="permanent")

    async def _sleep_restart(self, delay: float) -> None:
        """backoff 대기 — 06 은 테스트가 실제로 자는 것을 금지하므로 주입을 받는다."""
        sleeper = self.restart_sleep or asyncio.sleep
        await sleeper(delay)

    async def _stop_container(self, launched: LaunchedAgent) -> None:
        """컨테이너를 한 번만 정지·제거한다 (멱등).

        실패한 `_replace` 가 되돌린 레플리카는 같은 handle 로 다시 `_restart` 재시도나
        `stop()` 을 거칠 수 있다 — 이미 없는 컨테이너에 또 `engine.stop` 을 보내면
        `client.stop`/`client.remove` 가 매번 실패해 거짓 WARN 만 쌓인다 (#491).
        표시는 **제거가 성공했을 때만** 한다 — 제거가 실패한 컨테이너를 건너뛰면 미아로 남는다.
        """
        if launched.stopped:
            return
        await launched.aclose()

        def removed() -> None:
            # 정지가 취소돼도 보낸 제거가 끝나면 표시한다 — quota 가 지운 것을 세지 않게 (#648)
            launched.stopped = True

        # 겹친 정지의 이른 성공 표시를 늦게 끝난 실패 (이미 없는 컨테이너) 가 되돌리지 않게
        removed_now = await self.engine.stop(launched.handle, on_removed=removed)
        launched.stopped = launched.stopped or removed_now

    async def _replace(self, launched: LaunchedAgent) -> None:
        """정지한 자리에 같은 선언으로 컨테이너를 다시 세운다.

        실패하면 **원래 레플리카를 자리에 되돌리고** Unhealthy 로 둔다: 자리를 비우면
        `stop` 이 이 레플리카를 찾지 못해 재시도를 끊지 못하고, 배포를 읽는 쪽은 아무
        일도 없는 것으로 본다 (#482).
        """
        deployment, agent, replica = launched.deployment, launched.agent, launched.replica
        await self._unwatch(launched)
        replaced = False
        self._claim((deployment, agent, replica))
        try:
            if not launched.stopped:
                # 지우기 전에만 볼 수 있다 — 교체된 컨테이너는 사라지고 OOM 이 unhealthy 로 묻힌다
                await self._log_exit(launched)
            await self._stop_container(launched)
            if not launched.stopped:
                # 옛 컨테이너를 지우지 못했으면 세우지 않는다 — 세우면 옛 handle 을 쥔 곳이 없어
                # 미아가 된다. 재시도 가능 실패로 올려 다음 backoff 의 시도가 다시 지운다 (#493)
                raise previous_not_removed(
                    agent, launched.handle.image, container_id=launched.handle.short_id
                )
            del self.launched[deployment, agent, replica]
            # A2A 포트는 **놓지 않는다**: peer 들의 env 에 이 포트가 굳어 있다 (#243 배선).
            # 할당기의 예약은 그대로 두고 같은 번호를 명시해 넘기면 start 가 재할당하지 않는다

            args = dict(launched.restart_args)
            args.pop("deployment", None)  # 재부착이 비워 올 수 있다 — 아래서 직접 넘긴다
            # **같은 lifecycle 을 이어붙인다**: 새로 만들면 재시작 횟수가 리셋되어
            # crash-loop 상한이 영원히 걸리지 않는다
            await self.start(
                args.pop("manifest"),
                replica=replica,
                deployment=deployment,
                lifecycle=launched.lifecycle,
                a2a_port=launched.a2a_port,
                **args,
            )
            replaced = True
        finally:
            self._unclaim((deployment, agent, replica))
            # 실패와 취소 모두 — 취소된 교체도 정지가 이 레플리카를 정리해야 한다
            if not replaced:
                self.launched.setdefault((deployment, agent, replica), launched)
                # start 가 STARTING 으로 올린 뒤 넘어졌다 — 뜨는 중으로 보이면 안 된다
                if launched.lifecycle.state is AgentState.STARTING:
                    launched.lifecycle.transition(AgentState.UNHEALTHY)

    async def _log_exit(self, launched: LaunchedAgent) -> None:
        """교체할 컨테이너가 OOM 으로 죽었으면 RT_003 을 남긴다 (01 Resource Management).

        OOM 은 재시작으로 풀리지 않는다 — 메모리 상한을 올려야 한다. 분류는 최선의 시도라
        조회 실패가 교체를 막지 않는다. 재시작 지표의 사유는 그대로 `unhealthy` 다.
        """
        try:
            await self.engine.check_exit(launched.handle)
        except AaestroError as err:
            if err.code != ErrorCode.RT_003:
                # 다른 분류를 OOM 으로 남기면 운영자가 메모리 상한을 잘못 올린다
                log.debug(
                    "agent container exit classified",
                    deployment_id=launched.deployment,
                    agent=launched.agent,
                    container_id=launched.handle.short_id,
                    image=launched.handle.image,
                    error_code=err.code,
                )
                return
            log.warning(
                "agent container was oom killed; restarting",
                deployment_id=launched.deployment,
                agent=launched.agent,
                container_id=launched.handle.short_id,
                image=launched.handle.image,
                error_code=err.code,
            )
        except Exception as err:  # noqa: BLE001 — 분류 실패가 교체를 막지 않는다
            log.debug(
                "agent container exit state not inspected",
                deployment_id=launched.deployment,
                agent=launched.agent,
                container_id=launched.handle.short_id,
                image=launched.handle.image,
                error=type(err).__name__,
            )

    def _prime_restart_counter(self, agent: str) -> None:
        """이 에이전트의 재시작 사유를 0 으로 미리 만든다.

        `increase()` 는 처음 나타난 계열의 첫 값을 증가로 보지 않는다 — 빠른 기동 실패 루프는
        계열이 생기자마자 상한에 닿아, `ContainerRestartLoop` 가 조용히 울리지 않는다.
        """
        if self.metrics is None:
            return
        counter = self.metrics.counter("aaestro_container_restarts_total")
        for reason in RESTART_REASONS:
            counter.labels(agent=agent, reason=reason)

    def _record_restart(self, agent: str, *, reason: str) -> None:
        """05 의 `ContainerRestartLoop` 알림이 이 카운터를 본다."""
        if self.metrics is None:
            return
        self.metrics.counter("aaestro_container_restarts_total").labels(
            agent=agent, reason=reason
        ).inc()

    async def _cancel_restarts(self, deployment: str, agent: str, *, replica: int | None) -> None:
        """이 에이전트(레플리카)의 재시작을 끊는다 — 정지한 자리에 다시 세우지 않도록.

        목록이 아니라 **재시작 키로** 찾는다: 교체는 기동을 기다리는 동안 레플리카를
        잠시 목록에서 뺀다. 그 틈의 정지가 목록만 보면 재시작을 놓쳐, 정지한 자리에
        컨테이너가 다시 선다.
        """
        keys = [
            key
            for key in self._restarts
            if key[:2] == (deployment, agent) and (replica is None or key[2] == replica)
        ]
        for key in keys:
            await self._cancel_restart(key)

    async def _cancel_restart(self, key: tuple[str, str, int]) -> None:
        """재시작 태스크 하나를 끊고 끝날 때까지 기다린다.

        끝난 뒤에야 목록에서 뺀다 — 기다리다 바깥에서 취소되면 태스크는 아직 돌고 있으니
        소유자 (`_restarts`) 를 잃지 않게 남긴다. 다음 정지가 다시 끊는다.
        """
        task = self._restarts.get(key)
        if task is not None:
            await _stop_quietly(task, key, "restart")
        self._restarts.pop(key, None)

    async def _unwatch(self, launched: LaunchedAgent) -> None:
        """이 레플리카의 health 루프를 멈춘다 — 정지한 컨테이너를 계속 두드리지 않는다."""
        key = (launched.deployment, launched.agent, launched.replica)
        task = self._monitors.get(key)
        if task is not None:
            await _stop_quietly(task, key, "health monitor")
        self._monitors.pop(key, None)

    def _promote(self, launched: LaunchedAgent, state: AgentState, *, healthy: bool) -> None:
        """첫 health **성공**을 Ready 로 올린다.

        02 Rule 2 — 기동만으로 Ready 를 선언하면 `initialize()` 가 끝내
        실패한 컨테이너가 태스크를 받는다. 그 판정은 monitor 가 아니라
        **runtime 이** 한다 (lifecycle 은 성공을 Ready 로 올리지 않는다).
        임계 미만의 실패는 상태를 STARTING 에 두므로 상태만 보면 성공과
        구분되지 않는다 — 성공 여부를 따로 본다.
        """
        if state is AgentState.STARTING:
            if healthy:
                launched.lifecycle.transition(AgentState.READY)
            return
        if state is AgentState.UNHEALTHY:
            self._schedule_restart(launched)

    async def adopt(
        self,
        agent: str,
        *,
        deployment: str,
        replica: int,
        container_id: str,
        image: str,
        control_port: int,
        token: str,
        control_host: str = LOOPBACK,
        a2a_port: int | None = None,
        restart_args: Mapping[str, Any] | None = None,
    ) -> bool:
        """Pick up a container this process did not start.

        control plane 이 재시작하면 컨테이너는 Docker 가 그대로 들고 있다 —
        기록(#243 `DeploymentRecord`)으로 다시 붙는다. 살아 있지 않으면 False 다:
        조용히 새로 띄우면 기록과 실체가 어긋난 채 두 벌이 된다.

        토큰은 기록에서 온다 — agentd 는 기동 시 받은 토큰을 바꿀 수 없으므로
        재발급이 아니라 **기억**이다.

        `restart_args` 는 이 컨테이너가 죽었을 때 같은 선언으로 다시 세우는 데
        쓴다 — 없으면 health 감시가 첫 재시작에서 넘어진다.
        """
        try:
            state: dict[str, Any] = await asyncio.to_thread(
                self.engine.client.inspect, container_id
            )
        except Exception:  # noqa: BLE001 — 없는 컨테이너는 "못 붙는다" 이지 예외가 아니다
            return False
        if not state.get("Running"):
            return False
        held = await self._held_by(container_id, agent, image, deployment)
        manifest = (restart_args or {}).get("manifest")
        sidecars = (
            None if manifest is None else await self.read_sidecars_held(deployment, agent, manifest)
        )
        if held is None or (manifest is not None and sidecars is None):
            return False

        handle = ContainerHandle(
            agent=agent,
            container_id=container_id,
            image=image,
            control_port=control_port,
            control_host=control_host,
        )
        self.issuer.remember(deployment, agent, token)
        self._prime_restart_counter(agent)
        client = ControlClient(handle.control_url, agent=agent, retry=NETWORK_RETRY, token=token)
        # Ready 는 **선언하지 않는다** — 살아 있다는 것과 태스크를 받을 수 있다는
        # 것은 다르다. 첫 health 성공이 올린다 (02 Rule 2, `_promote`)
        lifecycle = AgentLifecycle(agent=agent)
        lifecycle.transition(AgentState.BUILT)
        lifecycle.transition(AgentState.STARTING)
        launched = LaunchedAgent(
            agent=agent,
            deployment=deployment,
            handle=handle,
            client=client,
            replica=replica,
            lifecycle=lifecycle,
            a2a_port=a2a_port,
            restart_args=dict(restart_args or {}),
            held=held,
        )
        self.launched[deployment, agent, replica] = launched
        if sidecars is not None:
            self.sidecars_held[deployment, agent] = sidecars
            # 재부착이 사이드카를 세우는 동안 잡은 선언 몫 (#1041) — 실제 몫이 이어받는다
            self.sidecars_reserved.pop((deployment, agent), None)
        # 이미 Ready 였던 기록만 붙인다 — control plane 재시작이 떠 있던 에이전트에게 기동 유예를
        # 다시 주면, 그 사이의 고장이 임계만큼 늦게 드러난다 (#297 리뷰)
        self._watch(launched, ready_once=True)
        log.info(
            "agent adopted",
            deployment_id=deployment,
            agent=agent,
            container_id=handle.short_id,
            image=image,
            port=control_port,
        )
        return True

    async def _held_by(
        self, container_id: str, agent: str, image: str, deployment: str, *, report: bool = True
    ) -> tuple[float, int] | None:
        """컨테이너에 걸린 (CPU 코어, 메모리 바이트) 한도 — 읽지 못했거나 한도가 없으면 None.

        None 은 "붙이지 않는다" 다 (#649): 선언으로 세면 실제 한도가 quota 밖에 남는다.
        """
        try:
            found = await asyncio.to_thread(self.engine.client.hardening_of, container_id)
        except Exception as err:  # noqa: BLE001 — 확인하지 못한 한도는 붙이지 않는 쪽으로 닫는다
            if not report:
                return None
            log.error(
                "container limits not confirmed",
                deployment_id=deployment,
                agent=agent,
                container_id=container_id[:12],
                image=image,
                error=type(err).__name__,
            )
            return None
        limits = limits_of(found)
        if limits is None:
            if not report:
                return None
            log.error(
                "container has no resource limits",
                deployment_id=deployment,
                agent=agent,
                container_id=container_id[:12],
                image=image,
            )
            return None
        return limits[0] / NANO_CPUS_PER_CORE, limits[1]

    async def read_sidecars_held(
        self, deployment: str, agent: str, manifest: AgentManifest, *, missing_ok: bool = False
    ) -> ResourceTotals | None:
        """재부착한 사이드카 몫 — 서버마다 max(지금 선언, 실제 한도) 의 합. 확인하지 못하면 None.

        재사용한 사이드카는 줄어든 선언이 아니라 만들 때의 한도를 쥔다 (#649).
        ``missing_ok`` 는 사이드카를 다시 세우기 전의 예약용이다 (#1041) — 없는 서버는 선언으로
        세고, 확인하지 못한 것은 ERROR 없이 None 이다 (넘겨받는 `adopt` 가 같은 실패를 남긴다).
        """
        report = not missing_ok
        total = ResourceTotals()
        for server in manifest.spec.mcp.servers:
            if server.sidecar is None:
                continue
            declared = server.sidecar.resources or ResourceSpec()
            try:
                # 표 조회도 안에 둔다 — 읽지 못하면 이 레플리카만 붙이지 않는다 (재부착은 계속)
                recorded = await asyncio.to_thread(
                    self.names.find, NameKind.SIDECAR, deployment, agent, server.name
                )
                container_id = (
                    None
                    if recorded is None
                    else await asyncio.to_thread(self.engine.client.find, recorded)
                )
            except Exception:  # noqa: BLE001 — 찾지 못한 사이드카는 아래에서 붙이지 않는 쪽으로 닫는다
                container_id = None
            image = server.sidecar.image
            if container_id is None and missing_ok:
                held: tuple[float, int] | None = (declared.cpu_cores, declared.memory_bytes)
            else:
                held = (
                    None
                    if container_id is None
                    else await self._held_by(container_id, agent, image, deployment, report=report)
                )
            if held is None:
                if not report:
                    return None
                found = {} if container_id is None else {"container_id": container_id[:12]}
                log.error(
                    "mcp sidecar limits not confirmed",
                    deployment_id=deployment,
                    agent=agent,
                    mcp_server=server.name,
                    image=image,
                    **found,
                )
                return None
            total = total.plus(
                ResourceTotals(
                    cpu_cores=max(declared.cpu_cores, held[0]),
                    memory_bytes=max(declared.memory_bytes, held[1]),
                )
            )
            # 전환기: 옛 이름 (#476 이전) 사이드카는 새 것이 선 뒤에도 해체까지 돈다 — 같이 센다
            legacy = await self._legacy_sidecar_held(
                deployment, agent, server.name, image, declared, current=container_id, report=report
            )
            if legacy is None:
                return None
            total = total.plus(legacy)
        return total

    async def _legacy_sidecar_held(
        self,
        deployment: str,
        agent: str,
        server: str,
        image: str,
        declared: ResourceSpec,
        *,
        current: str | None,
        report: bool = True,
    ) -> ResourceTotals | None:
        """이 배포의 옛 이름 사이드카 몫 — max(선언, 실제 한도). 없으면 0, 확인하지 못하면 None.

        배포 라벨이 이 배포이거나 없는 것 (라벨 도입 전) 만 이 배포의 것으로 센다 — 라벨 없는 것을
        두 배포가 함께 세면 과대 계산이다 — 과소 계산 (quota 밖의 실제 자원) 보다 안전한 쪽이다.
        """
        try:
            container_id = await asyncio.to_thread(
                self.engine.client.find, legacy_sidecar_name(agent, server)
            )
            # 옛 이름을 넘겨받아 표에 오른 사이드카 (#889) 는 위에서 이미 셌다
            if container_id is None or container_id == current:
                return ResourceTotals()
            owner = (await asyncio.to_thread(self.engine.client.labels_of, container_id)).get(
                DEPLOYMENT_LABEL
            )
        except Exception as err:  # noqa: BLE001 — 세지 못한 몫은 붙이지 않는 쪽으로 닫는다
            if not report:
                return None
            log.error(
                "legacy mcp sidecar not confirmed",
                deployment_id=deployment,
                agent=agent,
                mcp_server=server,
                image=image,
                error=type(err).__name__,
            )
            return None
        if owner not in (None, deployment):
            return ResourceTotals()
        held = await self._held_by(container_id, agent, image, deployment, report=report)
        if held is None:
            return None
        return ResourceTotals(
            cpu_cores=max(declared.cpu_cores, held[0]),
            memory_bytes=max(declared.memory_bytes, held[1]),
        )

    def replicas_of(self, agent: str, *, deployment: str | None = None) -> list[LaunchedAgent]:
        """이 에이전트의 기동된 레플리카 — (배포, replica) 순서로.

        ``deployment`` 를 주면 그 배포의 것만.
        """
        return [
            launched
            for (dep, name, _), launched in sorted(self.launched.items())
            if name == agent and deployment in (None, dep)
        ]

    def holds(self, deployment: str) -> bool:
        """이 배포의 몫을 아직 quota 에 세는가 — `admit` 이 세는 것과 같은 표들 (#1109 리뷰).

        배포 매니저는 이것이 거짓일 때만 그 배포의 주체 기억을 놓는다 — 남은 몫이 운영자 몫으로
        읽혀 사용자 합계에서 빠지지 않게.
        """
        return bool(self.agents_held(deployment))

    def agents_held(self, deployment: str) -> set[str]:
        """이 배포의 몫을 세는 표들의 에이전트 이름 — 기록이 잃은 이름을 해체가 찾는다 (#1261)."""
        running = (key for key, la in self.launched.items() if not la.stopped)
        pairs = [
            *((dep, name) for dep, name, _ in (*running, *self._reserved, *self._admitted)),
            *((dep, held.name) for dep, helds in self._settling.values() for held in helds),
            *((o.deployment, o.handle.agent) for o in self._orphans.values()),
            *self.sidecars_held,
            *self.sidecars_reserved,
        ]
        return {name for dep, name in pairs if dep == deployment}

    def deployments_of(self, agent: str) -> list[str]:
        """이 에이전트의 레플리카를 가진 배포들 — 이름만 아는 호출자가 배포를 가를 때 쓴다."""
        return sorted({dep for (dep, name, _) in self.launched if name == agent})

    def route(
        self, agent: str, *, key: str | None = None, deployment: str | None = None
    ) -> ControlClient:
        """Pick a replica's client — by ``key`` when given, otherwise round-robin.

        레플리카 간 round-robin 으로 클라이언트를 고릅니다 (01 Scalability). ``key`` (노드 task_id)
        를 주면 rendezvous 해시로 고정합니다 (#743): 같은 키는 후보 집합이 같으면 같은 레플리카로
        가서 agentd 의 (호출자, task_id) 합류 · 완료 캐시가 겹친 실행을 합칩니다. 해시는 프로세스를
        넘어 같아야 합니다 (재개하는 쪽은 다른 프로세스다) — ``hash()`` 가 아니라 hashlib 입니다.
        후보가 바뀌면 그 레플리카를 고르던 키만 옮겨 갑니다.

        **준비된 레플리카만 고른다**: 재시작 중이거나 Unhealthy 인 쪽으로
        보내면 그 태스크가 전부 실패한다. lifecycle 이 실제로 도는 배선에서만
        상태가 갱신되므로(#213), 감시를 켜지 않았으면 기동된 전부를 후보로
        본다 — 아니면 감시 없는 조립이 통째로 라우팅 불가가 된다.

        ``deployment`` 를 생략하면 그 에이전트의 정지되지 않은 레플리카를 가진 배포가 하나일 때만 그
        배포로 간다 — 여럿이면 어느 쪽인지 호출자가 정해야 한다. run 의 노드 태스크는 run 기록의
        배포를, direct 요청은 ``?deployment=`` 선택자를 넘긴다 (#476).

        Raises:
            AaestroError: RUNTIME/``RT_009`` if the agent has no launched replica.
            AaestroError: RUNTIME/``RT_010`` if several deployments run the agent and none is named.
        """
        deployment = self.single_deployment(agent, deployment)
        # 제거에 실패해 남은 레플리카 (STOPPED) 는 감시 여부와 무관하게 후보가 아니다 (#623)
        replicas = [
            r
            for r in self.replicas_of(agent, deployment=deployment)
            if r.lifecycle.state is not AgentState.STOPPED
        ]
        if self.health_interval_s is not None:
            ready = [item for item in replicas if item.lifecycle.accepts_tasks]
            replicas = ready or []
        if not replicas:
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_009,
                message="no launched replica for agent",
                agent=agent,
                retryable=True,
            )
        if key is not None:
            # shortcut: 고른 레플리카가 준비 상태를 잃으면 다른 레플리카로 간다 — 그 사이 겹친
            # 실행은 합쳐지지 않는다. 실패시키는 쪽이 필요해지면 후보를 거르기 전에 고른다
            return max(replicas, key=lambda r: rendezvous(key, r.replica)).client
        slot = (replicas[0].deployment, agent)
        cursor = self._cursors.get(slot, 0)
        self._cursors[slot] = cursor + 1
        return replicas[cursor % len(replicas)].client

    def single_deployment(self, agent: str, deployment: str | None) -> str | None:
        """이름만 아는 호출자의 배포 — 하나면 그것, 없으면 None, 여럿이면 RT_010.

        제거에 실패해 STOPPED 로 남은 레플리카만 가진 배포는 세지 않는다 — 요청을 받을 수 없다.
        """
        if deployment is not None:
            return deployment
        found = sorted(
            {
                r.deployment
                for r in self.replicas_of(agent)
                if r.lifecycle.state is not AgentState.STOPPED
            }
        )
        if len(found) > 1:
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_010,
                message="agent runs under several deployments — name one",
                agent=agent,
                details={"deployments": found},
            )
        return found[0] if found else None

    async def stop(self, agent: str, *, deployment: str, replica: int | None = None) -> None:
        """Stop an agent's replicas and forget its token.

        에이전트를 정지하고 토큰을 버립니다 — 죽은 토큰을 들고 있지 않습니다.
        컨테이너 정지가 실패하면 핸들을 **그대로 둡니다** — 유일한 재시도
        수단을 먼저 버리면 미아 컨테이너를 다시 정리할 방법이 없습니다.

        Args:
            agent: The agent to stop.
            deployment: The deployment whose replicas to stop — 다른 배포의 같은 에이전트는
                토큰 · 포트 · 컨테이너가 남는다 (#476).
            replica: One replica, or **every** replica when omitted — 02 의
                drain 은 에이전트 단위이므로 전부가 기본이다. 목록에 없는 레플리카는
                아무것도 멈추지 않는다 (멱등 — 이미 정리된 것을 다시 멈추는 되감기).
        """
        # 진행 중인 재시작을 먼저 끊는다 — 놔두면 방금 정지한 자리에 컨테이너를
        # 다시 세워 미아를 만든다. 끊긴 교체는 원래 레플리카를 목록에 되돌린다
        await self._cancel_restarts(deployment, agent, replica=replica)
        if replica is None:
            targets = self.replicas_of(agent, deployment=deployment)
        else:
            # 없는 레플리카는 멈출 것이 없다 — 전부로 떨어지면 되감기가 형제를 죽인다 (#493)
            found = self.launched.get((deployment, agent, replica))
            targets = [] if found is None else [found]
        # 사이드카 몫을 잡을 선언 — 레플리카가 목록에서 빠지기 전에 읽는다
        manifest = next(
            (t.restart_args["manifest"] for t in targets if "manifest" in t.restart_args), None
        )
        for launched in targets:
            key = (deployment, agent, launched.replica)
            launched = await self._quiesce(launched)
            # 02 Lifecycle 5 — 정지 전에 새 태스크 수락을 멈춘다.
            # STARTING 에서 바로 멈추는 경우도 있어 Draining 을 강요하지 않는다
            if launched.lifecycle.state is AgentState.READY:
                launched.lifecycle.transition(AgentState.DRAINING)
                await self._drain(launched)
            await self._stop_container(launched)
            if launched.lifecycle.state is not AgentState.STOPPED:
                launched.lifecycle.transition(AgentState.STOPPED)
            if self.launched.get(key) is not launched:
                # 같은 handle 의 다른 정지가 먼저 정리했다 — 그 뒤 이 자리에 선 새 레플리카의
                # 추적 · 포트 · 지표를 키로 지우면 안 된다 (#623)
                continue
            if launched.stopped:
                del self.launched[key]
            else:
                # 제거 실패 — 목록 · 포트 · 토큰을 쥔 채 남겨 다음 stop 이 같은 handle 로 다시
                # 지운다 (#623). 놓으면 미아가 되고 포트가 다른 레플리카에 재할당된다
                log.warning(
                    "agent container not removed; replica kept for a retry",
                    deployment_id=deployment,
                    agent=agent,
                    replica=launched.replica,
                    container_id=launched.handle.short_id,
                    image=launched.handle.image,
                )
            if self.metrics is not None:
                gauge = self.metrics.gauge("aaestro_agent_health")
                if launched.stopped:
                    # 레플리카가 실제로 없어질 때만 지운다 — Failed · 교체 중에는 0 이 남아야
                    # AgentDown 이 이어진다 (_unwatch 는 그 경로에서도 불린다)
                    with contextlib.suppress(KeyError):
                        gauge.remove(agent, str(launched.replica), deployment)
                else:
                    # 제거 실패 — 감시가 멈춰 값이 갱신되지 않으니 0 으로 고정한다.
                    # 1 이 남으면 지워지지 않은 컨테이너가 healthy 로 보인다
                    gauge.labels(
                        agent=agent, replica=str(launched.replica), deployment=deployment
                    ).set(0)
            if launched.stopped and launched.a2a_port is not None:
                # 끊긴 교체 기동을 엔진이 아직 정리 중이면 그 컨테이너가 포트를 쥘 수 있다 — 판정은
                # 한 곳에서 하고, 정리가 끝날 때 다시 본다 (#686)
                self.release_if_unowned(deployment, agent, launched.replica, launched.a2a_port)
        # 끊긴 재시작의 교체 기동이 남긴 것까지 — 위의 재시작 취소 뒤라야 보인다 (#654)
        await self._remove_orphans(deployment, agent, replica=replica)
        self._retry_deferred_ports()

        # 토큰은 (배포, 에이전트) 단위다 — 레플리카가 남아 있거나 기동 중이면 아직 버리지 않는다
        if not self.replicas_of(agent, deployment=deployment):
            if self._starting.get((deployment, agent)):
                self._forget_deferred.add((deployment, agent))  # 끝나는 기동이 마저 판단한다
            else:
                self._forget(deployment, agent, manifest)

    async def release(self, agent: str, *, deployment: str, replica: int) -> None:
        """붙였던 레플리카를 Stopped 로 남긴다 — 감시 · 재시작 · 라우팅에서만 빼고 컨테이너는 둔다.

        재부착한 배포가 lost 가 되면 신원 없는 레플리카가 재시작 · 라우팅되지 않게 한다. 컨테이너는
        지우지 않으니 목록에 남겨 `admit` 이 계속 세고 (제거에 실패한 정지와 같은 표현, #623),
        운영자의 다음 `stop` 이 지운다. 토큰 · 사이드카 몫 · 포트도 그때까지 쥔다.
        """
        key = (deployment, agent, replica)
        # 조회 **전에** 끊는다: 교체가 `start` 를 기다리는 동안은 레플리카가 목록에 없다. 끊으면
        # `_replace` 의 finally 가 원래 레플리카를 되돌려 놓는다 (`stop` 과 같은 순서)
        await self._cancel_restart(key)
        launched = self.launched.get(key)
        if launched is None:
            return
        launched = await self._quiesce(launched)
        if launched.lifecycle.state is not AgentState.STOPPED:
            launched.lifecycle.transition(AgentState.STOPPED)
        if self.metrics is not None:
            # 감시가 멈춰 값이 갱신되지 않으니 0 으로 고정한다 — 1 이 남으면 healthy 로 보인다
            self.metrics.gauge("aaestro_agent_health").labels(
                agent=agent, replica=str(replica), deployment=deployment
            ).set(0)

    async def _quiesce(self, launched: LaunchedAgent) -> LaunchedAgent:
        """감시를 끈 **뒤에** 재시작을 다시 끊고, 목록의 현재 레플리카를 돌려준다.

        감시를 끄는 동안 이 레플리카의 감시가 새 재시작을 걸었을 수 있다. 그 재시작이 이미 교체를
        끝냈으면 목록의 것이 새 컨테이너다.
        """
        key = (launched.deployment, launched.agent, launched.replica)
        await self._unwatch(launched)
        await self._cancel_restart(key)
        return self.launched.get(key, launched)

    def _forget(self, deployment: str, agent: str, manifest: AgentManifest | None) -> None:
        """레플리카가 없는 (배포, 에이전트) 의 토큰 · 커서를 버리고 사이드카 몫을 예약으로 옮긴다.

        사이드카는 레플리카보다 늦게 치워진다 — 해체가 `sidecars.stop` 으로 지우고 성공을 확인해야
        예약이 풀린다 (`release_sidecars`). 기동 중인 레플리카가 있으면 그 기동이 끝날 때까지
        부르지 않는다 (#649). 선언을 모르면 (restart_args 없이 붙인 레플리카) 있던 예약을 둔다.
        """
        if self._token_unheld(deployment, agent):
            self.issuer.forget(deployment, agent)
        self._cursors.pop((deployment, agent), None)
        held = self.sidecars_held.pop((deployment, agent), None)
        if (deployment, agent) in self._sidecars_gone:
            self._sidecars_gone.discard((deployment, agent))  # 해체가 이미 지웠다
        elif manifest is not None:
            self.reserve_sidecars(manifest, deployment=deployment, held=held)

    def reserve_sidecars(
        self, manifest: AgentManifest, *, deployment: str, held: ResourceTotals | None = None
    ) -> None:
        """이 (배포, 에이전트) 의 사이드카가 남았을 수 있다 — 레플리카 없이도 quota 에 센다.

        몫은 선언 · 실제 한도 (`held`) · 이미 잡은 예약의 성분별 최댓값이다. 사이드카가 없는
        에이전트는 잡지 않는다.
        """
        key = (deployment, manifest.name)
        parts = [sidecar_demand(manifest)]
        if held is not None:
            parts.append(held)
        if key in self.sidecars_reserved:
            parts.append(self.sidecars_reserved[key][0])
        total = _largest(parts)
        if total.cpu_cores or total.memory_bytes:
            self.sidecars_reserved[key] = (total, manifest.group)

    def release_sidecars(self, agent: str, *, deployment: str) -> None:
        """이 (배포, 에이전트) 의 사이드카가 모두 지워졌다 — 예약을 놓는다 (없으면 그대로)."""
        self.sidecars_reserved.pop((deployment, agent), None)
        if (deployment, agent) in self._forget_deferred:
            # 기동이 끝나며 돌 미룬 정리가 이미 지운 사이드카를 다시 예약하지 않게
            self._sidecars_gone.add((deployment, agent))

    async def restore_sidecars(
        self, deployment: str, agent: str, manifest: AgentManifest | None
    ) -> None:
        """재시작 뒤 붙이지 않은 배포 (LOST · STARTING) 에 남은 사이드카를 다시 예약한다 (#910).

        quota 로 거절하지 않는다.
        해체 (`McpSidecars.stop`) 와 같이 에이전트 · 역할 라벨로 찾고, 배포 라벨이 이 배포인 것만
        센다. 몫은 실제 한도의 합과 선언 (``manifest``) 중 성분별로 큰 쪽이다 — 한도를 읽지 못한
        사이드카는 선언 몫으로만 들고, 선언도 없으면 세지 못한다. 이미 예약 · 넘겨받은 몫이 있으면
        건드리지 않는다. 남은 사이드카가 없으면 잡지 않는다. 재부착이 요청을 받기 전에 끝나므로 같은
        프로세스의 해체와 겹치지 않는다는 전제다.
        shortcut: 배포 라벨이 없는 옛 사이드카 (#476 이전) 는 세지 않는다 (로그 없음). 목록을
        읽지 못하면 아무것도, 라벨을 읽지 못하면 그 사이드카만 되살리지 못한다 (WARN) — 남은
        에이전트 컨테이너 (종료된 것 포함) 의 선언 몫이 대신 센다. 그 컨테이너가 없거나 선언도
        읽지 못했을 때만 과소 계산이다. 그런 배포가 남는 동안만이다.
        """
        key = (deployment, agent)
        if key in self.sidecars_reserved or key in self.sidecars_held:
            return
        client = self.engine.client
        try:
            labeled = await asyncio.to_thread(
                client.labeled, {AGENT_LABEL: agent, ROLE_LABEL: SIDECAR_ROLE}
            )
        except Exception as err:  # noqa: BLE001 — 재부착은 계속한다; 세지 못한 것은 로그로 드러낸다
            log.warning(
                "left mcp sidecars could not be listed; share not restored",
                deployment_id=deployment,
                agent=agent,
                error=type(err).__name__,
            )
            return
        total = ResourceTotals()
        found = unlabeled = unlimited = False
        for container_id in labeled:
            try:
                labels = await asyncio.to_thread(client.labels_of, container_id)
            except Exception:  # noqa: BLE001 — 이 컨테이너만 세지 못한다; 아래 WARN 으로 드러낸다
                unlabeled = True
                continue
            if labels.get(DEPLOYMENT_LABEL) != deployment:
                continue
            found = True
            held = await self._held_by(container_id, agent, "unknown", deployment, report=False)
            if held is None:
                unlimited = True
                continue
            total = total.plus(ResourceTotals(cpu_cores=held[0], memory_bytes=held[1]))
        if unlabeled:
            log.warning(
                "left mcp sidecar labels unreadable; those sidecars not restored",
                deployment_id=deployment,
                agent=agent,
            )
        if unlimited:
            log.warning(
                "left mcp sidecar limits unreadable",
                deployment_id=deployment,
                agent=agent,
                counted_by="declaration" if manifest is not None else "nothing",
            )
        if not unlabeled:
            self._count_orphans_alone(deployment, agent)
        if not found:
            return
        if manifest is not None:
            self.reserve_sidecars(manifest, deployment=deployment, held=total)
        elif total.cpu_cores or total.memory_bytes:
            self.sidecars_reserved[key] = (total, None)

    def _count_orphans_alone(self, deployment: str, agent: str) -> None:
        """남은 사이드카를 다 찾았다 — 남은 레플리카의 선언에서 사이드카를 뺀다 (#1282).

        이제 사이드카 몫은 예약만 센다 — 하나라도 남았으면 선언 전체와 실제 합 중 큰 쪽이고
        (`reserve_sidecars`), 모두 지워졌으면 없다. 그 전에는 선언 몫을 그대로 둔다 — 찾는 동안이나
        찾지 못했을 때 떠 있는 사이드카를 빠뜨리지 않게.
        """
        for container_id, orphan in self._orphans.items():
            if (orphan.deployment, orphan.handle.agent) == (deployment, agent):
                alone = tuple(
                    m.model_copy(update={"spec": m.spec.model_copy(update={"mcp": McpSpec()})})
                    for m in orphan.manifests
                )
                self._orphans[container_id] = replace(orphan, manifests=alone)

    async def _drain(self, launched: LaunchedAgent) -> None:
        """02 Lifecycle 4 — 진행 중 태스크가 끝나길 기다린 뒤에 정지한다.

        기다림의 상한을 넘기면 **그래도 정지한다** (Rule 5 의 SIGTERM 경로) —
        다만 조용히는 아니다: 남은 태스크가 있었다는 사실을 RT_005 로 남긴다.
        """
        try:
            await launched.client.drain(timeout_s=self.drain_timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 — drain 은 최선의 시도다; 어떤 실패도 정지를 막지 않는다
            log.warning(
                "agent drain did not complete; stopping anyway",
                deployment_id=launched.deployment,
                agent=launched.agent,
                container_id=launched.handle.short_id,
                image=launched.handle.image,
                error_code=ErrorCode.RT_005,
                timeout_s=self.drain_timeout_s,
                exc_info=err,
            )

    async def stop_all(self) -> None:
        """기동된 에이전트를 전부 정지한다 — 하나가 실패해도 나머지를 계속 정리한다."""
        failures: list[BaseException] = []
        # 교체는 기동을 기다리는 동안 레플리카를 목록에서 잠시 뺀다 — 목록만 보면 그 틈의
        # 에이전트를 놓쳐, 정지가 끝난 뒤 재시작이 컨테이너를 다시 세운다 (#482)
        names = [(dep, name) for dep, name, _ in self.launched]
        names += [(dep, name) for dep, name, _ in self._restarts]
        names += [(orphan.deployment, orphan.handle.agent) for orphan in self._orphans.values()]
        for deployment, agent in dict.fromkeys(names):
            try:
                await self.stop(agent, deployment=deployment)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                failures.append(err)
                log.error("agent stop failed", deployment_id=deployment, agent=agent, exc_info=err)
        # 취소된 기동이 넘긴 컨테이너 정리 — 종료가 끝까지 기다리거나 끊는다 (07 Async 5)
        await self.engine.settle_cleanups()
        # 기다리는 사이 정리가 제거에 실패해 넘어온 것까지 한 번 더 지운다 — 종료 뒤에는 지울 주체가
        # 없다. 또 실패한 것은 다음 기동의 재부착 몫이다 (#654)
        for deployment, agent in dict.fromkeys(
            (orphan.deployment, orphan.handle.agent) for orphan in self._orphans.values()
        ):
            await self._remove_orphans(deployment, agent, replica=None)
        for orphan in self._orphans.values():
            log.warning(
                "agent container not removed at shutdown; container may remain",
                deployment_id=orphan.deployment,
                agent=orphan.handle.agent,
                container_id=orphan.handle.short_id,
                image=orphan.handle.image,
            )

        if failures:
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_005,
                message="one or more agents failed to stop",
                details={"agents": len(failures)},
            ) from failures[0]

    def clients(self, *, deployment: str | None = None) -> dict[str, ControlClient]:
        """에이전트별 대표 클라이언트 — **레플리카가 여럿이면 라우팅되지 않는다.**

        분산이 필요하면 `route` 를 쓴다: 이 매핑은 값이 고정이라 같은 레플리카만
        계속 부른다. ``deployment`` 를 생략하면 같은 에이전트를 여러 배포가 띄울 때 앞선 배포의
        것이 대표다.
        """
        return {
            name: replicas[0].client
            for name, replicas in self._by_agent(deployment=deployment).items()
        }

    def _by_agent(self, *, deployment: str | None = None) -> dict[str, list[LaunchedAgent]]:
        """에이전트별 레플리카 목록 — ``deployment`` 를 주면 그 배포의 것만."""
        grouped: dict[str, list[LaunchedAgent]] = {}
        for (dep, name, _), launched in sorted(self.launched.items()):
            if deployment in (None, dep):
                grouped.setdefault(name, []).append(launched)
        return grouped


__all__ = ["AgentLauncher", "LaunchedAgent"]


async def _stop_quietly(task: asyncio.Task[Any], key: tuple[str, str, int], role: str) -> None:
    """태스크를 끊고 기다린다 — 끊는 중 다른 예외로 끝나도 WARN 만 남겨 뒤 정리가 돈다 (#813).

    바깥 취소는 그대로 올린다 — 태스크가 아직 돌 수 있으니 호출자가 목록에 남긴다.
    """
    current = asyncio.current_task()
    before = current.cancelling() if current is not None else 0
    try:
        await cancel_and_wait(task)
    except Exception as err:  # noqa: BLE001 — 정리 경로의 예외가 목록 정리를 건너뛰게 하지 않는다
        log.warning(
            "agent task failed while stopping",
            deployment_id=key[0],
            agent=key[1],
            replica=key[2],
            task_role=role,
            exception_type=type(err).__name__,
        )
        # 태스크의 예외가 기다리는 쪽이 받은 바깥 취소를 삼키지 않게 한다 — cancel_and_wait 는
        # 일반 예외면 취소 수 확인을 건너뛴다
        if current is not None and current.cancelling() > before:
            raise asyncio.CancelledError from None
