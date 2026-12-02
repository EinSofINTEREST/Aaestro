"""MCP sidecars — an agent's HTTP MCP servers in containers of their own (#304).

03 MCP 패턴 2. 사이드카는 **소유 에이전트 전용**이고 lifecycle 을 그 에이전트와 함께한다:

- 에이전트마다 외부 경로 없는 사이드카 네트워크(``aaestro-{agent}--mcp``)를 따로 두고 사이드카는
  거기에만 붙는다. 에이전트 네트워크에 두면 다른 에이전트도 닿고, 이그레스 프록시를 켠 배포에서는
  에이전트가 프록시를 건너뛰어 도구 단위 판정(`mcp_tool`)을 피한다 — 컨테이너 안의 검사는 강제가
  아니므로 막는 것은 네트워크다
- 이그레스 프록시가 켜져 있으면 그 네트워크에 붙는 것은 **프록시뿐**이다. 에이전트는 프록시의
  ``/mcp/{server}`` 로 부르고, 프록시가 도구마다 판정해 사이드카로 보낸다. 사이드카의 바깥 호출도
  같은 프록시를 거친다 (소유 에이전트의 신원으로, 목적지 단위 판정)
- 프록시가 없으면 에이전트 레플리카가 그 네트워크에 직접 붙는다 — 판정 지점이 없는 배포이므로
  지킬 것은 1:1 배치(03 Placement 1)뿐이다

주소는 선언이 아니라 이름 규칙에서 나온다 (`sidecar_url`) — runtime 이 그 이름으로 띄운다.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import structlog

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.manifest import ResourceSpec, sidecar_host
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
    runtime_error,
    start_failed,
)
from aaestro.runtime.spec import (
    DEFAULT_PID_LIMIT,
    DEPLOYMENT_LABEL,
    HARDENED_CAP_DROP,
    HARDENED_CGROUPNS,
    HARDENED_INIT,
    HARDENED_SECURITY_OPT,
    HARDENED_USER,
    TMPFS_OPTIONS,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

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


def sidecar_network(agent: str) -> str:
    """The agent's sidecar network — 이 에이전트의 사이드카와 (있으면) 이그레스 프록시만 붙는다."""
    return f"aaestro-{agent}--mcp"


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
    agent: str, server: McpServerSpec, env: Mapping[str, str], network: str, *, deployment: str
) -> dict[str, Any]:
    """Docker create arguments for one sidecar — 에이전트 컨테이너와 같은 보안 기본값.

    포트는 게시하지 않는다: 닿는 쪽은 같은 사이드카 네트워크 안의 프록시(또는 에이전트)뿐이다.
    배포 라벨 (`DEPLOYMENT_LABEL`) 을 단다 — 교체 · 정리가 다른 배포의 사이드카를 가른다 (#794).
    """
    if server.sidecar is None:
        raise ValueError(f"mcp server is not a sidecar: {server.name}")
    resources = server.sidecar.resources or ResourceSpec()
    return {
        "name": sidecar_host(agent, server.name),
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
        holds: 배포 id 가 지금 이름을 쥐는가 (기록이 starting · ready · lost) — 배포 저장소를 아는
            쪽 (`DeploymentManager`) 이 넘긴다. 다른 배포 라벨의 사이드카는 그 배포가 살아 있을 때만
            지킨다 — 죽은 배포의 잔재는 교체 · 정리 대상이다 (#794). None 이면 다른 배포 라벨을 전부
            살아 있는 것으로 본다 (fail-closed). 예외를 던지면 확인하지 못한 것으로 본다.
        name_held_by_other: (에이전트, 배포 id) — 그 배포 말고 이 에이전트 이름을 쥔 배포가 있는가.
            배포 저장소는 control plane 프로세스 사이에 공유되므로 다른 프로세스가 세운 대체 배포도
            보인다 — 해체가 그 배포의 사이드카 네트워크를 지우지 않게 (#794). None 이면 묻지 않는다.
            예외를 던지면 쥔 것으로 본다 (지우지 않는 쪽이 안전).
    """

    client: DockerClient
    proxy: ProxyAttachment | None = None
    holds: Callable[[str], bool] | None = None
    name_held_by_other: Callable[[str, str], bool] | None = None

    def agent_networks(self, manifest: AgentManifest) -> tuple[str, ...]:
        """에이전트 컨테이너가 더 붙을 네트워크 — 프록시가 부르는 배포면 없다."""
        if self.proxy is not None or not sidecars_of(manifest):
            return ()
        return (sidecar_network(manifest.name),)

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
            deployment: 이 사이드카를 쥐는 배포 — 라벨로 싣고, 같은 이름의 다른 배포 사이드카는
                지우지 않고 거절한다 (#794).
            reuse: 떠 있는 사이드카를 그대로 쓴다 (재부착). 배포는 새로 세운다 — 이전 기동이 남긴
                컨테이너가 다른 이미지·env 로 돌고 있을 수 있다.

        Raises:
            AaestroError: RUNTIME/``RT_004`` 이미지 확보 실패, ``RT_001`` 네트워크·기동 실패 ·
                같은 이름 컨테이너의 라벨 · 주인을 확인하지 못함, ``RT_010`` 같은 이름의 사이드카를
                살아 있는 다른 배포가 쥐고 있음 (HTTP 409 — 그 배포를 먼저 해체한다).
        """
        servers = sidecars_of(manifest)
        if not servers:
            return
        agent = manifest.name
        network = sidecar_network(agent)
        await self._network(agent, servers[0], network)
        for server in servers:
            env = sidecar_env(server, agent_env)
            await self._ensure(agent, server, env, network, deployment=deployment, reuse=reuse)

    async def stop(self, agent: str, *, deployment: str) -> None:
        """Remove the agent's sidecars and their network — 정리는 실패해도 끝까지 간다.

        라벨로 찾는다: 선언이 바뀌었거나 읽을 수 없어도 이 에이전트의 사이드카를 남기지 않는다.
        ``deployment`` 의 것만 지운다 — 살아 있는 다른 배포의 사이드카와 주인을 확인하지 못한 것은
        남기고, 그 네트워크도 건드리지 않는다 (그 배포가 아직 쓴다, #794). 배포 라벨이 없는
        사이드카 (라벨 도입 전에 뜬 것) 와 이름을 놓은 배포의 잔재는 지운다 (`holds`, #676).

        네트워크와 프록시 연결은 둘 중 하나면 남긴다 — 사이드카 목록을 읽지 못했을 때 (남은
        사이드카가 다른 배포의 것일 수 있다), 그리고 이 에이전트 이름을 다른 배포가 쥘 때
        (`name_held_by_other` — 다른 control plane 이 세운 대체 배포가 같은 이름의 네트워크를
        쓴다, #794). 대가로 빈 네트워크가 다음 기동 · 정지까지 남을 수 있다. 프록시를 뗀 뒤
        네트워크 삭제가 실패하면 (그 사이 대체 배포의 사이드카가 붙었을 수 있다) 프록시를 같은
        별칭으로 다시 붙인다. 남는 한계: 확인과 삭제 사이에 대체 배포가 서면 그 기동은 retryable
        ``RT_001`` 로 실패할 수 있다.
        """
        network = sidecar_network(agent)
        try:
            labeled = await asyncio.to_thread(
                self.client.labeled, {AGENT_LABEL: agent, ROLE_LABEL: SIDECAR_ROLE}
            )
        except Exception as err:  # noqa: BLE001 — 남은 사이드카를 모르면 네트워크도 남긴다; 로그로 드러낸다
            log.warning("mcp sidecars could not be listed", agent=agent, error=type(err).__name__)
            return
        spared = False
        for container_id in labeled:
            if await self._foreign(agent, container_id, deployment) is None:
                await self._discard(agent, container_id)
            else:
                spared = True
        if spared or await self._taken_over(agent, deployment):
            return
        if self.proxy is None:
            await self._quietly(agent, self.client.remove_network, network)
            return
        # 프록시를 먼저 떼야 네트워크가 지워진다 — 붙은 컨테이너가 있으면 Docker 가 거절한다
        detached = await self._quietly(agent, self.client.disconnect, network, self.proxy.container)
        if await self._quietly(agent, self.client.remove_network, network) or not detached:
            return
        # 지우지 못했다면 그 사이 대체 배포의 사이드카가 붙었을 수 있다 — 프록시를 떼 둔 채 두면
        # 그 배포는 READY 인데 도구 호출이 닿지 않는다
        try:
            await asyncio.to_thread(
                self.client.connect, network, self.proxy.container, aliases=(self.proxy.alias,)
            )
        except Exception as err:  # noqa: BLE001 — 정리는 끝까지 간다; 로그로 드러낸다
            log.warning("egress proxy could not be reattached to the mcp sidecar network",
                        agent=agent, network=network, error=type(err).__name__)  # fmt: skip

    async def _taken_over(self, agent: str, deployment: str) -> bool:
        """이 에이전트 이름을 다른 배포가 쥐는가 — 네트워크를 지우기 직전에 묻는다."""
        if self.name_held_by_other is None:
            return False
        try:
            return await asyncio.to_thread(self.name_held_by_other, agent, deployment)
        except Exception as err:  # noqa: BLE001 — 확인하지 못하면 지우지 않는다; 로그로 드러낸다
            log.warning("mcp sidecar network owner could not be checked", agent=agent,
                        network=sidecar_network(agent), error=type(err).__name__)  # fmt: skip
            return True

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
        agent: str,
        server: McpServerSpec,
        env: Mapping[str, str],
        network: str,
        *,
        deployment: str,
        reuse: bool,
    ) -> None:
        kwargs = sidecar_kwargs(agent, server, env, network, deployment=deployment)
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
            owner = await self._foreign(agent, existing, deployment)
            if owner is not None:
                # 지우면 떠 있는 다른 배포의 도구가 사라진다 — 그 배포를 해체해야 풀린다
                raise _held_elsewhere(agent, image, server.name, owner)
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
        """지켜야 할 다른 배포의 사이드카면 그 배포 id, 확인하지 못하면 `_UNREAD`, 아니면 None.

        None 은 지워도 된다는 뜻이다 — 이 배포의 것, 라벨 없는 옛 것 (#676), 이름을 놓은 (끝났거나
        기록이 없는) 배포의 잔재.
        """
        try:
            owner = (await asyncio.to_thread(self.client.labels_of, container_id)).get(
                DEPLOYMENT_LABEL
            )
            if owner is None or owner == deployment:
                return None
            if self.holds is None or await asyncio.to_thread(self.holds, owner):
                return owner
            return None
        except Exception as err:  # noqa: BLE001 — 가르지 못하면 지우지 않는다; 로그로 드러낸다
            log.warning("mcp sidecar owner could not be checked", agent=agent,
                        container_id=container_id[:12], error=type(err).__name__)  # fmt: skip
            return _UNREAD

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

    async def _discard(self, agent: str, container_id: str) -> None:
        try:
            await asyncio.to_thread(self.client.remove, container_id)
        except Exception as err:  # noqa: BLE001 — 남은 정리를 막지 않는다; 로그로 드러낸다
            log.warning("mcp sidecar removal failed", agent=agent,
                        container_id=container_id[:12], error=type(err).__name__)  # fmt: skip
            return
        log.info("mcp sidecar removed", agent=agent, container_id=container_id[:12])


_UNREAD: Final = "\x00unread"
"""라벨이나 주인 배포를 확인하지 못한 컨테이너의 소유자 자리 — 어떤 배포 id 와도 같지 않다."""


def _held_elsewhere(agent: str, image: str, server: str, owner: str) -> AaestroError:
    if owner == _UNREAD:
        return start_failed(agent, image, mcp_server=server, reason="sidecar owner unknown")
    return runtime_error(
        ErrorCode.RT_010,
        "mcp sidecar is held by another deployment — tear that one down first",
        agent=agent,
        image=image,
        mcp_server=server,
        deployments=[owner],
    )


__all__ = [
    "ROLE_LABEL",
    "SIDECAR_LABEL",
    "SIDECAR_ROLE",
    "McpSidecars",
    "ProxyAttachment",
    "sidecar_env",
    "sidecar_kwargs",
    "sidecar_network",
    "sidecars_of",
]
