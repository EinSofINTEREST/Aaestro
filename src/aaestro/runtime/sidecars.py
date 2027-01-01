"""MCP sidecars — an agent's HTTP MCP servers in containers of their own (#304).

03 MCP 패턴 2. 사이드카는 **소유 에이전트 전용**이고 lifecycle 을 그 에이전트와 함께한다:

- 배포 · 에이전트마다 외부 경로 없는 사이드카 네트워크를 따로 두고 사이드카는 거기에만 붙는다.
  이름은 (배포, 에이전트, 서버) 의 해시이고 배포 저장소의 표가 근거다 (#889) — 같은 에이전트를
  여러 배포가 띄워도 겹치지 않는다 (#476). 에이전트 네트워크에 두면 다른 에이전트도
  닿고, 이그레스 프록시를 켠 배포에서는 에이전트가 프록시를 건너뛰어 도구 단위 판정(`mcp_tool`)을
  피한다 — 컨테이너 안의 검사는 강제가 아니므로 막는 것은 네트워크다
- 이그레스 프록시가 켜져 있으면 그 네트워크에 붙는 것은 **프록시뿐**이다. 에이전트는 프록시의
  ``/mcp/{server}`` 로 부르고, 프록시가 도구마다 판정해 사이드카로 보낸다. 사이드카의 바깥 호출도
  같은 프록시를 거친다 (소유 에이전트의 신원으로, 목적지 단위 판정)
- 프록시가 없으면 에이전트 레플리카가 그 네트워크에 직접 붙는다 — 판정 지점이 없는 배포이므로
  지킬 것은 1:1 배치(03 Placement 1)뿐이다

주소는 선언이 아니라 이름 표에서 나온다 — runtime 이 그 이름으로 띄우고, 레지스트리 (프록시) 와
env ``AAESTRO_MCP_SIDECARS`` (agentd) 로 알린다.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

import structlog

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.manifest import ResourceSpec, sidecar_host
from aaestro.resilience import settle_thread
from aaestro.runtime.docker.engine import (
    AGENT_LABEL,
    hardening_gaps,
    inspect_hardening,
    verify_started_hardening,
)
from aaestro.runtime.docker.errors import (
    ImageMissingError,
    NetworkIsolationError,
    image_unavailable,
    network_mismatch,
    start_failed,
)
from aaestro.runtime.names import ContainerNames, NameKind, hashed_name
from aaestro.runtime.spec import (
    DEFAULT_PID_LIMIT,
    DEPLOYMENT_LABEL,
    HARDENED_CAP_DROP,
    HARDENED_CGROUPNS,
    HARDENED_INIT,
    HARDENED_SECURITY_OPT,
    HARDENED_USER,
    TMPFS_OPTIONS,
    legacy_sidecar_name,
    legacy_sidecar_network,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

    from aaestro.core.manifest import AgentManifest, McpServerSpec
    from aaestro.runtime.docker.engine import DockerClient

log = structlog.get_logger(__name__)

SIDECAR_LABEL: Final = "aaestro.mcp_sidecar"
"""값은 서버 이름."""
ROLE_LABEL: Final = "aaestro.role"
SIDECAR_ROLE: Final = "mcp-sidecar"
"""해체는 선언이 아니라 (에이전트, 역할) 라벨로 찾는다 — 선언이 바뀌어도 남김없이, 그리고 같은
에이전트 라벨을 단 레플리카 컨테이너는 건드리지 않게."""

SIDECAR_RESTART: Final = {"Name": "on-failure", "MaximumRetryCount": 5}
"""죽은 사이드카는 Docker 가 다시 세운다 — 상한을 두어 crash loop 가 끝없이 돌지 않게."""

SIDECAR_HOME: Final = "/tmp"  # noqa: S108 — 컨테이너 안 경로, read-only rootfs 위의 tmpfs
"""이미지가 기대하는 홈이 읽기 전용이면 서버가 뜨다 넘어진다 — 쓸 수 있는 tmpfs 를 준다."""

PROXY_ENV_KEYS: Final = ("HTTPS_PROXY", "https_proxy")
"""사이드카가 소유 에이전트에게서 물려받는 이그레스 배선 — 이 밖의 에이전트 env 는 주지 않는다."""


def prehash_sidecar_network(deployment: str, agent: str) -> str:
    """The #476 sidecar network name — #889 이전 배포를 정리 · 재부착할 때만 쓴다."""
    return f"aaestro-{deployment}-{agent}--mcp"


def sidecars_of(manifest: AgentManifest) -> tuple[McpServerSpec, ...]:
    """이 에이전트가 선언한 사이드카 서버."""
    return tuple(s for s in manifest.spec.mcp.servers if s.sidecar is not None)


def sidecar_env(server: McpServerSpec, agent_env: Mapping[str, str]) -> dict[str, str]:
    """What the sidecar process gets — the server's own allowlist and the egress wiring.

    에이전트 env 전부가 아니라 서버 선언의 ``env_allowlist`` 에 든 키만 넘긴다 (03 Security 5).
    이그레스 프록시 배선은 물려준다: 사이드카는 소유 에이전트의 일부이므로 같은 신원으로 같은 판정을
    받는다. 프록시가 없는 배포면 넘길 배선도 없고 사이드카에는 바깥 길이 없다.
    """
    env = {key: agent_env[key] for key in server.env_allowlist if key in agent_env}
    env.update({key: agent_env[key] for key in PROXY_ENV_KEYS if key in agent_env})
    env["HOME"] = SIDECAR_HOME
    return env


def sidecar_kwargs(
    deployment: str,
    agent: str,
    server: McpServerSpec,
    env: Mapping[str, str],
    network: str,
    *,
    name: str | None = None,
) -> dict[str, Any]:
    """Docker create arguments for one sidecar — 에이전트 컨테이너와 같은 보안 기본값.

    포트는 게시하지 않는다: 닿는 쪽은 같은 사이드카 네트워크 안의 프록시(또는 에이전트)뿐이다.
    배포 라벨 (`DEPLOYMENT_LABEL`) 을 단다 — 교체 · 정리가 다른 배포의 사이드카를 가른다 (#794).
    """
    if server.sidecar is None:
        raise ValueError(f"mcp server is not a sidecar: {server.name}")
    resources = server.sidecar.resources or ResourceSpec()
    return {
        "name": name or hashed_name(NameKind.SIDECAR, deployment, agent, server.name),
        "image": server.sidecar.image,
        "environment": dict(env),
        "network": network,
        "ports": {},
        "nano_cpus": round(resources.cpu_cores * 1_000_000_000),
        "mem_limit": resources.memory_bytes,
        "pids_limit": DEFAULT_PID_LIMIT,
        # 02 Security — 이미지가 root 로 뜨도록 만들어졌어도 non-root 로 돌린다
        "user": HARDENED_USER,
        "read_only": True,
        "cap_drop": list(HARDENED_CAP_DROP),
        "security_opt": list(HARDENED_SECURITY_OPT),
        "cgroupns": HARDENED_CGROUPNS,
        "init": HARDENED_INIT,
        "tmpfs": {SIDECAR_HOME: TMPFS_OPTIONS},
        "volumes": {},
        "labels": {
            AGENT_LABEL: agent,
            ROLE_LABEL: SIDECAR_ROLE,
            SIDECAR_LABEL: server.name,
            DEPLOYMENT_LABEL: deployment,
        },
        "restart_policy": dict(SIDECAR_RESTART),
        "network_mode": None,
        "publish_all_ports": False,
    }


@dataclass(frozen=True)
class ProxyAttachment:
    """The egress proxy container and the name agents reach it by.

    사이드카 네트워크에 프록시를 붙일 때 같은 이름(별칭)을 준다 — 사이드카가 물려받은
    ``HTTPS_PROXY`` 가 그 이름을 가리킨다.
    """

    container: str
    alias: str


@dataclass
class McpSidecars:
    """Starts and removes one agent's sidecars on its own network.

    Attributes:
        client: Docker 호출 계층.
        proxy: 이그레스 프록시 — 있으면 사이드카 네트워크에 붙는 것은 프록시뿐이다. None 이면
            에이전트 레플리카가 직접 붙는다 (`agent_networks`).
        holds: 배포 id 가 지금 살아 있는가 (기록이 starting · ready · lost) — 배포 저장소를 아는
            쪽 (`DeploymentManager`) 이 넘긴다. 이름이 배포마다 따로라 해체가 지우는 것은 이 배포의
            사이드카다. 옛 이름 (#476 이전) 의 사이드카만 다른 배포 라벨을 달 수 있고, 그것이 살아
            있는 배포의 것이면 남긴다 — 죽은 배포의 잔재는 지운다 (#794). None 이면 다른 배포 라벨을
            전부 살아 있는 것으로 본다 (fail-closed). 예외를 던지면 확인하지 못한 것으로 본다.
        name_held_by_other: (에이전트, 배포 id) — 그 배포 말고 이 에이전트를 선언한 살아 있는 배포가
            있는가. 배포 라벨이 없는 옛 사이드카가 누구의 것인지 가른다 — 하나뿐일 때만 이 배포의
            것이다 (#476). None 이면 묻지 않는다. 예외를 던지면 지우지 않고 남은 것으로
            센다 (확인하지 못했다).
    """

    client: DockerClient
    proxy: ProxyAttachment | None = None
    holds: Callable[[str], bool] | None = None
    name_held_by_other: Callable[[str, str], bool] | None = None
    names: ContainerNames = field(default_factory=ContainerNames)
    """사이드카 · 네트워크 이름 표 (#889) — 만들기 전에 얻고, 재부착이 옛 이름을 적는다."""

    def agent_networks(self, manifest: AgentManifest, *, deployment: str) -> tuple[str, ...]:
        """에이전트 컨테이너가 더 붙을 네트워크 — 프록시가 부르는 배포면 없다."""
        if self.proxy is not None or not sidecars_of(manifest):
            return ()
        return (self.names.network(deployment, manifest.name),)

    async def start(
        self,
        manifest: AgentManifest,
        agent_env: Mapping[str, str],
        *,
        deployment: str,
        reuse: bool = False,
    ) -> None:
        """Bring up every sidecar the agent declares, before the agent.

        에이전트보다 먼저 세운다 — agentd 가 기동하며 세션을 연다 (03 Startup Sequence 3).

        Args:
            manifest: The agent's declaration.
            agent_env: The env the agent container gets — 사이드카는 여기서 제 몫만 받는다.
            deployment: 이 사이드카를 쥐는 배포 — 이름 · 네트워크 · 라벨에 싣는다 (#476).
            reuse: 떠 있는 사이드카를 그대로 쓴다 (재부착). 배포는 새로 세운다 — 이전 기동이 남긴
                컨테이너가 다른 이미지·env 로 돌고 있을 수 있다.

        Raises:
            AaestroError: RUNTIME/``RT_004`` 이미지 확보 실패, ``RT_001`` 네트워크·기동 실패.
        """
        servers = sidecars_of(manifest)
        if not servers:
            return
        agent = manifest.name
        # 이름 표는 루프 밖에서 읽고 쓴다 (#996)
        network = await settle_thread(self.names.network, deployment, agent)
        await self._network(agent, servers[0], network)
        for server in servers:
            env = sidecar_env(server, agent_env)
            name = await settle_thread(self.names.sidecar, deployment, agent, server.name)
            await self._ensure(deployment, agent, server, env, network, name, reuse=reuse)

    async def adopt(
        self, manifest: AgentManifest, *, deployment: str, agent_containers: Collection[str] = ()
    ) -> bool:
        """Record the former names of a pre-#889 deployment's sidecars — 재부착이 기동 전에 부른다.

        표에 행이 없는 서버만 본다: #476 이름, 없으면 그 이전 이름의 사이드카를 찾아
        라벨 (에이전트 · 서버 · 배포) 이 이 배포의 것일 때만 그 이름과 네트워크를 표에 적는다
        — 그 뒤의 재사용 · 주소 · 정리가 옛 이름을 그대로 쓴다. 라벨 없는 더 옛 것은 이 배포가
        그 에이전트를 선언한 유일한 배포일 때만. 라벨이 맞지 않으면 넘겨받지 않고 WARN 한다 —
        새 이름으로 새로 선다.

        옛 사이드카가 사라졌어도 이 배포의 에이전트 컨테이너 (``agent_containers``) 가 옛 네트워크에
        붙어 있으면 그 네트워크를 적는다 — 새 해시 네트워크에 사이드카를 되살리면
        에이전트와 떨어진다. 그 체계의 옛 사이드카 이름도 적는다 (넘겨받지 못한 컨테이너가 그
        이름을 쥐었으면 False 다) — 프록시 없는 옛 에이전트는 사이드카 주소를 그 이름으로
        계산한다. 네트워크 행은 사이드카 행보다 먼저 적는다: 표에 다중 행 트랜잭션이 없으므로,
        사이드카 행이 있으면 네트워크 행도 있다는 순서로 반쪽 기록을 막는다.

        Args:
            agent_containers: 재부착이 찾은 이 에이전트의 컨테이너 id (라벨로 가린 것).

        Returns:
            조회 · 표 기록이 실패한 서버가 있으면 False (WARN) — 호출자가 해시 이름을 쓰기 전에
            그 배포를 닫아 다음 재부착이 다시 넘겨받게 한다.
        """
        agent = manifest.name
        servers = sidecars_of(manifest)
        held: str | None = None
        try:
            if servers:
                held = await asyncio.to_thread(self.names.find, NameKind.NETWORK, deployment, agent)
            if servers and held is None:
                attached: set[str] = set()
                for container_id in agent_containers:
                    attached.update(await asyncio.to_thread(self.client.networks_of, container_id))
                for network in (
                    prehash_sidecar_network(deployment, agent),
                    legacy_sidecar_network(agent),
                ):
                    if network in attached:
                        held = await settle_thread(
                            self.names.ensure, NameKind.NETWORK, deployment, agent, name=network
                        )
                        break
        except Exception as err:  # noqa: BLE001 — 가르지 못하면 넘겨받지 않고 호출자가 닫는다
            self._adopt_failed(agent, deployment, servers[0].name, err)
            return False
        adopted = True
        for server in servers:
            # 옛 네트워크를 지켰으면 사라진 사이드카도 그 체계의 옛 이름으로 되살린다 — 프록시 없는
            # 옛 에이전트는 그 이름을 계산해 찾는다
            revive = {
                prehash_sidecar_network(deployment, agent): sidecar_host(
                    deployment, agent, server.name
                ),
                legacy_sidecar_network(agent): legacy_sidecar_name(agent, server.name),
            }.get(held or "")
            missing: set[str] = set()
            candidates = (
                (sidecar_host(deployment, agent, server.name),
                 prehash_sidecar_network(deployment, agent)),
                (legacy_sidecar_name(agent, server.name), legacy_sidecar_network(agent)),
            )  # fmt: skip
            # 옛 네트워크로 체계가 정해졌으면 그 체계의 이름만 — 다른 체계의 사이드카를 넘겨받으면
            # 에이전트가 계산하는 주소와 이름이 어긋난 채 READY 가 된다
            for old, network in (c for c in candidates if revive is None or c[0] == revive):
                try:
                    if await asyncio.to_thread(
                        self.names.find, NameKind.SIDECAR, deployment, agent, server.name
                    ):
                        break
                    found = await asyncio.to_thread(self.client.find, old)
                    if found is None:
                        missing.add(old)
                        continue
                    labels = await asyncio.to_thread(self.client.labels_of, found)
                    owner = labels.get(DEPLOYMENT_LABEL)
                    mine = (
                        labels.get(AGENT_LABEL) == agent
                        and labels.get(SIDECAR_LABEL) == server.name
                        and (
                            owner == deployment
                            or (owner is None and not await self._taken_over(agent, deployment))
                        )
                    )
                    if mine:
                        await settle_thread(
                            self._adopt_rows, deployment, agent, server.name, old, network
                        )
                except Exception as err:  # noqa: BLE001 — 가르지 못하면 넘겨받지 않고 호출자가 닫는다
                    self._adopt_failed(agent, deployment, server.name, err)
                    adopted = False
                    break
                if not mine:
                    log.warning("former mcp sidecar not adopted; labels do not match",
                                agent=agent, deployment_id=deployment, mcp_server=server.name,
                                container_id=found[:12])  # fmt: skip
                    continue
                break
            else:
                if revive is None:
                    continue
                if revive not in missing:
                    # 넘겨받지 못한 컨테이너가 그 이름을 쥐었다 — 해시 이름으로 세우면 옛 에이전트가
                    # 닿지 못한 채 READY 로 남는다. 닫고 운영자가 그 컨테이너를 치운 뒤 다시 붙인다
                    log.warning(
                        "former mcp sidecar name held by another container; deployment not adopted",
                        agent=agent,
                        deployment_id=deployment,
                        mcp_server=server.name,
                    )
                    adopted = False
                    continue
                try:
                    await settle_thread(
                        self.names.ensure,
                        NameKind.SIDECAR,
                        deployment,
                        agent,
                        server.name,
                        name=revive,
                    )
                except Exception as err:  # noqa: BLE001 — 위와 같다
                    self._adopt_failed(agent, deployment, server.name, err)
                    adopted = False
        return adopted

    def _adopt_rows(
        self, deployment: str, agent: str, server: str, sidecar: str, network: str
    ) -> None:
        """넘겨받은 옛 사이드카와 그 네트워크를 표에 적는다 — 한 스레드에서 이 순서로."""
        # 네트워크 먼저 — 사이드카 행만 남으면 다음 재부착이 해시 네트워크를 적는다
        self.names.ensure(NameKind.NETWORK, deployment, agent, name=network)
        self.names.ensure(NameKind.SIDECAR, deployment, agent, server, name=sidecar)

    @staticmethod
    def _adopt_failed(agent: str, deployment: str, server: str, err: Exception) -> None:
        log.warning(
            "former mcp sidecar not adopted; lookup or record failed",
            agent=agent,
            deployment_id=deployment,
            mcp_server=server,
            error_code=err.code if isinstance(err, AaestroError) else ErrorCode.INTERNAL_001,
            error=type(err).__name__,
        )

    async def stop(self, agent: str, *, deployment: str) -> bool:
        """Remove the deployment's sidecars and their network — 정리는 실패해도 끝까지 간다.

        라벨로 찾는다: 선언이 바뀌었거나 읽을 수 없어도 이 배포의 사이드카를 남기지 않는다.
        이름이 배포마다 따로라 다른 배포의 사이드카와 그 네트워크는 건드릴 일이 없다 (#476). 옛
        이름의 사이드카 (이전 버전이 세운 것) 는 라벨이 이 배포와 같거나, 라벨이 없고 이 배포가
        그 에이전트를 선언한 유일한 배포일 때만 지운다 — 그 밖은 다른 배포의 것일 수 있다. 옛
        사이드카를 지웠으면 옛 네트워크도 정리한다. 사이드카 목록을 읽지 못하면 네트워크도
        남긴다. 이 배포의 사이드카 네트워크를 지우지 못한 것도 남은 것으로 센다 — 이름이 배포마다
        따로라 다음 해체 말고는 지울 쪽이 없다. 옛 네트워크의 삭제 실패는 세지 않는다 (옛
        사이드카를 지운 뒤라 다음 해체가 다시 지우러 오지 않는다 — 다음 정리까지 남을 수 있다).

        Returns:
            지우지 못한 사이드카 · 이 배포의 사이드카 네트워크가 있거나 목록 · 네트워크 이름을 읽지
            못했으면 True —
            이름이 배포마다 달라 다음 배포가 대신 갈아 끼우지 않으므로 호출자가 배포를 LOST 로 두고
            다음 해체가 다시 지운다.
        """
        try:
            labeled = await asyncio.to_thread(
                self.client.labeled, {AGENT_LABEL: agent, ROLE_LABEL: SIDECAR_ROLE}
            )
        except Exception as err:  # noqa: BLE001 — 남은 사이드카를 모르면 네트워크도 남긴다; 로그로 드러낸다
            log.warning("mcp sidecars could not be listed", agent=agent, error=type(err).__name__)
            return True  # 남았을 수 있다 — 호출자가 LOST 로 두고 다음 해체가 다시 본다
        legacy_removed = legacy_spared = left = False
        for container_id in labeled:
            owner = await self._foreign(agent, container_id, deployment)
            if owner is not None:
                # 확인하지 못한 것은 남았을 수 있다 — 호출자가 LOST 로 두고 다음 해체가 다시 본다
                left |= owner == _UNVERIFIED
                # 옛 이름의 것만 옛 네트워크를 쓴다 — 새 이름은 배포마다 네트워크가 따로다
                legacy_spared |= owner in (_UNVERIFIED, _UNREAD) or await self._is_legacy(
                    deployment, agent, container_id
                )
                continue
            legacy_removed |= await self._is_legacy(deployment, agent, container_id)
            left |= not await self._discard(agent, container_id)
        # 배포마다 따로인 네트워크라 남기면 다음 해체 말고는 지울 쪽이 없다 — 남은 것으로 센다.
        # 옛 네트워크는 세지 않는다: 옛 사이드카를 지운 뒤라 다음 해체가 다시 지우러 오지 않는다
        try:
            recorded = await asyncio.to_thread(self.names.find, NameKind.NETWORK, deployment, agent)
        except Exception as err:  # noqa: BLE001 — 이름을 모르면 네트워크를 남기고 다음 해체가 다시 본다
            log.warning(
                "mcp sidecar network name could not be read", agent=agent, error=type(err).__name__
            )
            left = True
        else:
            # 행이 없으면 #889 이전 배포이거나 행을 잃은 배포다 — 둘 다 이 배포만의 이름이고, 없는
            # 네트워크를 지우는 것은 아무 일도 아니므로 가르지 않고 둘 다 지운다 (#1283)
            for network in (
                [recorded]
                if recorded
                else [
                    hashed_name(NameKind.NETWORK, deployment, agent),
                    prehash_sidecar_network(deployment, agent),
                ]
            ):
                left |= await self._drop_network(agent, network)
        if legacy_removed and not legacy_spared:
            await self._drop_network(agent, legacy_sidecar_network(agent))
        return left

    async def _is_legacy(self, deployment: str, agent: str, container_id: str) -> bool:
        """이 컨테이너가 옛 이름 (#476 이전) 인가 — 새 이름의 자리에 서 있지 않으면 그렇다."""
        try:
            server = (await asyncio.to_thread(self.client.labels_of, container_id)).get(
                SIDECAR_LABEL, ""
            )
            name = await asyncio.to_thread(
                self.names.find, NameKind.SIDECAR, deployment, agent, server
            )
            current = await asyncio.to_thread(
                self.client.find, name or sidecar_host(deployment, agent, server)
            )
            old = await asyncio.to_thread(self.client.find, legacy_sidecar_name(agent, server))
        except Exception:  # noqa: BLE001 — 가르지 못하면 옛 네트워크는 남긴다
            return False
        return current != container_id and old == container_id

    async def _drop_network(self, agent: str, network: str) -> bool:
        """네트워크와 (있으면) 그것에 붙은 프록시 연결을 정리한다 — 네트워크가 남았으면 True."""
        if self.proxy is None:
            return not await self._quietly(agent, self.client.remove_network, network)
        # 프록시를 먼저 떼야 네트워크가 지워진다 — 붙은 컨테이너가 있으면 Docker 가 거절한다
        detached = await self._quietly(agent, self.client.disconnect, network, self.proxy.container)
        if await self._quietly(agent, self.client.remove_network, network):
            return False
        if not detached:
            return True
        # 지우지 못했다면 프록시를 떼 둔 채 두지 않는다 — 아직 쓰는 사이드카가 있을 수 있다
        try:
            await asyncio.to_thread(
                self.client.connect, network, self.proxy.container, aliases=(self.proxy.alias,)
            )
        except Exception as err:  # noqa: BLE001 — 정리는 끝까지 간다; 로그로 드러낸다
            log.warning("egress proxy could not be reattached to the mcp sidecar network",
                        agent=agent, network=network, error=type(err).__name__)  # fmt: skip
        return True

    async def _taken_over(self, agent: str, deployment: str) -> bool:
        """이 에이전트를 선언한 다른 살아 있는 배포가 있는가 — 라벨 없는 옛 것의 주인을 가른다.

        확인하지 못하면 예외가 그대로 나간다 — `_foreign` 이 `_UNVERIFIED` (남았을 수 있다) 로 센다.
        """
        if self.name_held_by_other is None:
            return False
        return await asyncio.to_thread(self.name_held_by_other, agent, deployment)

    async def _quietly(self, agent: str, call: Callable[..., None], *args: str) -> bool:
        """네트워크 정리 한 단계 — 실패는 남은 정리를 막지 않고 로그로 드러낸다. 성공하면 True."""
        try:
            await asyncio.to_thread(call, *args)
        except Exception as err:  # noqa: BLE001
            log.warning("mcp sidecar network cleanup failed", agent=agent, network=args[0],
                        step=call.__name__, error=type(err).__name__)  # fmt: skip
            return False
        return True

    async def _network(self, agent: str, server: McpServerSpec, network: str) -> None:
        image = server.sidecar.image if server.sidecar else ""
        try:
            await asyncio.to_thread(self.client.ensure_network, network, internal=True)
            if self.proxy is not None:
                await asyncio.to_thread(
                    self.client.connect, network, self.proxy.container, aliases=(self.proxy.alias,)
                )
        except NetworkIsolationError as err:
            raise network_mismatch(agent, image, err) from err
        except Exception as err:
            raise start_failed(
                agent, image, network=network, reason=f"sidecar network: {type(err).__name__}"
            ) from err

    async def _ensure(
        self,
        deployment: str,
        agent: str,
        server: McpServerSpec,
        env: Mapping[str, str],
        network: str,
        name: str,
        *,
        reuse: bool,
    ) -> None:
        kwargs = sidecar_kwargs(deployment, agent, server, env, network, name=name)
        # 에이전트와 같은 규칙 — 기록한 daemon 기본 runtime 을 명시하고 재사용 대조에 쓴다 (#527)
        if runtime := await asyncio.to_thread(self.client.default_runtime):
            kwargs["runtime"] = runtime
        image = kwargs["image"]
        try:
            existing = await asyncio.to_thread(self.client.find, kwargs["name"])
        except Exception as err:
            # 날 SDK 예외가 새면 재부착 루프가 멈춘다 — 그 배포만 사이드카 실패로 lost 가 된다
            raise start_failed(
                agent, image, mcp_server=server.name, reason=type(err).__name__
            ) from err
        if existing is not None:
            # 표가 이 배포 · 에이전트 · 서버에 준 이름이다 — 같은 이름의 잔재는 갈아 끼운다
            if reuse and await self._sound(agent, existing, network, kwargs):
                return
            await self._discard(agent, existing)
        try:
            await asyncio.to_thread(self.client.ensure_image, image)
        except ImageMissingError as err:
            raise image_unavailable(
                agent, image, mcp_server=server.name, reason=type(err).__name__
            ) from err
        except Exception as err:
            # 엔진과 같은 규칙 — 없는 이미지만 재시도 불가, 그 밖은 일시 장애일 수 있다 (#520)
            raise image_unavailable(
                agent, image, retryable=True, mcp_server=server.name, reason=type(err).__name__
            ) from err
        try:
            container_id = await asyncio.to_thread(self.client.create, **kwargs)
        except Exception as err:
            raise start_failed(
                agent, image, mcp_server=server.name, reason=type(err).__name__
            ) from err
        try:
            # 에이전트 기동과 같은 대조 — 재사용(`_sound`)만 보던 경화를 새로 세울 때도 본다 (#501)
            await asyncio.to_thread(
                verify_started_hardening,
                self.client,
                container_id,
                kwargs,
                agent=agent,
                image=image,
                mcp_server=server.name,
            )
        except AaestroError:
            await self._discard(agent, container_id)
            raise
        try:
            await asyncio.to_thread(self.client.start, container_id)
        except Exception as err:
            await self._discard(agent, container_id)
            raise start_failed(
                agent,
                image,
                mcp_server=server.name,
                container_id=container_id[:12],
                reason=type(err).__name__,
            ) from err
        log.info("mcp sidecar started", agent=agent, mcp_server=server.name,
                 container_id=container_id[:12], image=image)  # fmt: skip

    async def _foreign(self, agent: str, container_id: str, deployment: str) -> str | None:
        """지켜야 할 다른 배포의 사이드카면 그 배포 id, 아니면 None.

        `_UNREAD` 는 살아 있는 다른 배포가 선언한 라벨 없는 옛 것 (정상적인 남김), `_UNVERIFIED` 는
        라벨을 읽지 못한 것 (남았을 수 있다).

        None 은 지워도 된다는 뜻이다 — 이 배포의 것, 이 배포가 그 에이전트를 선언한 유일한 배포일
        때의 라벨 없는 옛 것 (#676 · #476), 이름을 놓은 (끝났거나 기록이 없는) 배포의 잔재.
        """
        try:
            owner = (await asyncio.to_thread(self.client.labels_of, container_id)).get(
                DEPLOYMENT_LABEL
            )
            if owner is None:
                return _UNREAD if await self._taken_over(agent, deployment) else None
            if owner == deployment:
                return None
            if self.holds is None or await asyncio.to_thread(self.holds, owner):
                return owner
            return None
        except Exception as err:  # noqa: BLE001 — 가르지 못하면 지우지 않는다; 로그로 드러낸다
            log.warning("mcp sidecar owner could not be checked", agent=agent,
                        container_id=container_id[:12], error=type(err).__name__)  # fmt: skip
            return _UNVERIFIED

    async def _sound(
        self, agent: str, container_id: str, network: str, expected: Mapping[str, Any]
    ) -> bool:
        """재부착해도 되는 사이드카인가 — 떠 있고, 그 네트워크에만 붙어 있고, 경화가 그대로다."""
        try:
            state = await asyncio.to_thread(self.client.inspect, container_id)
            attached = await asyncio.to_thread(self.client.networks_of, container_id)
            found = await asyncio.to_thread(
                inspect_hardening, self.client, container_id, agent=agent
            )
        except Exception:  # noqa: BLE001 — 확인하지 못하면 새로 세운다
            return False
        return (
            bool(state.get("Running"))
            and set(attached) == {network}
            and not hardening_gaps(found, expected)
        )

    async def _discard(self, agent: str, container_id: str) -> bool:
        """컨테이너를 지운다 — 지웠으면 True."""
        try:
            await asyncio.to_thread(self.client.remove, container_id)
        except Exception as err:  # noqa: BLE001 — 남은 정리를 막지 않는다; 로그로 드러낸다
            log.warning("mcp sidecar removal failed", agent=agent,
                        container_id=container_id[:12], error=type(err).__name__)  # fmt: skip
            return False
        log.info("mcp sidecar removed", agent=agent, container_id=container_id[:12])
        return True


_UNREAD: Final = "\x00unread"
"""라벨 없는 옛 사이드카를 다른 살아 있는 배포가 선언해 남기는 소유자 자리 (정상적인 남김)."""

_UNVERIFIED: Final = "\x00unverified"
"""라벨 조회가 실패해 주인을 확인하지 못한 소유자 자리 — 남은 것으로 센다 (반환값 True)."""


__all__ = [
    "ROLE_LABEL",
    "SIDECAR_LABEL",
    "SIDECAR_ROLE",
    "McpSidecars",
    "ProxyAttachment",
    "sidecar_env",
    "sidecar_kwargs",
    "sidecars_of",
]
