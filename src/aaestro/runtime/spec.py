"""Container specification from an agent manifest.

Manifest 를 Docker 컨테이너 스펙으로 변환한다. 02 의 보안 기본값
(non-root / cap-drop ALL / read-only rootfs / PID limit) 을 코드로 강제해,
선언에서 빠뜨려도 안전하지 않은 컨테이너가 만들어지지 않게 한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import (
    ARTIFACT_VOLUME_NAME,
    AgentManifest,
    agent_volume_name,
    group_artifact_volume_name,
)
from aaestro.protocols.mcp.transport import DEPLOYMENT_ID_ENV
from aaestro.runtime.names import NameKind, hashed_name

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from aaestro.core.manifest import GroupManifest

DEFAULT_NETWORK: Final = "aaestro-net"
DEFAULT_CONTROL_PORT: Final = 8080
HARDENED_USER = "1000:1000"
DEFAULT_PID_LIMIT: Final = 256


DEFAULT_BASE_IMAGE: Final = "aaestro/agent-base:0.1.0"

# 에이전트와 사이드카가 함께 쓰는 경화 집합 — 한쪽만 고치면 둘이 갈라지므로 한 곳에 둔다.
# cap-drop ALL 만으로는 setuid 바이너리 실행으로 얻는 권한을 막지 못한다 (#475)
HARDENED_CAP_DROP: Final = ("ALL",)
HARDENED_SECURITY_OPT: Final = ("no-new-privileges:true",)
HARDENED_CGROUPNS: Final = "private"
"""daemon 기본값은 cgroup v1 호스트에서 `host` 다 — 거기서는 평범하게 만든 컨테이너도
`CgroupnsMode` 경화 대조에 스스로 걸린다 (#510 이 그 검사를 추가했다). 명시해 호스트
cgroup 버전과 무관하게 격리시킨다."""
HARDENED_INIT: Final = True
"""`--init` (daemon 의 tini) 을 PID 1 로 — PID 1 은 핸들러 없는 SIGTERM 을 무시해 기동 중
정지가 유예를 다 쓰고 (#567: 1초 뒤 정지 31초), 자식 (stdio MCP 서버) 의 좀비도 거두지 않는다."""

A2A_PORT_ENV: Final = "AAESTRO_A2A_PORT"
"""할당된 A2A 포트를 컨테이너에 알리는 키 — agentd 가 이것으로 서버를 띄운다."""

DEPLOYMENT_LABEL: Final = "aaestro.deployment"
"""컨테이너를 세운 배포의 id — 재부착이 기록 없이 남은 컨테이너의 주인을 가른다 (#676)."""
A2A_PORT_LABEL: Final = "aaestro.a2a_port"
"""컨테이너가 쥔 A2A 포트 — 기록에 포트가 없어도 재부착이 할당기에 예약한다 (#676)."""

ARTIFACT_ROOT_PATH: Final = "/artifacts"
"""artifact 저장 루트 — 스코프 종류마다 볼륨이 `ROOT/<local|group|global>` 에 따로 걸린다."""
# 아래 둘은 agentd.__main__ 의 계약과 같은 값이어야 한다 — runtime 이 agentd 를
# import 하지 않도록 다시 적고, 단위 테스트가 두 쪽의 드리프트를 막는다
ARTIFACT_ROOT_ENV: Final = "AAESTRO_ARTIFACT_ROOT"
ARTIFACT_QUOTA_ENV: Final = "AAESTRO_ARTIFACT_QUOTAS"

A2A_HOST_ENV: Final = "AAESTRO_A2A_ADVERTISED_HOST"
# 아래 넷은 agentd.a2a_server 의 계약과 같은 값이어야 한다 — runtime 이 agentd 를
# import 하지 않도록 여기 다시 적고, 단위 테스트가 두 쪽의 드리프트를 막는다
A2A_EDGES_ENV: Final = "AAESTRO_A2A_EDGES"
A2A_SECRET_ENV: Final = "AAESTRO_A2A_SECRET"  # noqa: S105 — 키 이름이지 값이 아니다
A2A_PEERS_ENV: Final = "AAESTRO_A2A_PEERS"
"""카드에 실을 도달 주소 — peer 가 이 이름으로 접속한다."""
A2A_PEER_NAMES_ENV: Final = "AAESTRO_A2A_PEER_NAMES"
"""peer 키 → 표시 이름 JSON, 표시 이름이 있는 peer 만 (#1134) — ``a2a_server.PEER_NAMES_ENV``."""

# 컨테이너가 쓸 수 있어야 하는 임시 경로 — read-only rootfs 위의 tmpfs.
#
# **작업대이지 출력함이 아니다**: tmpfs 라 재시작 시 소멸하고, 다음 노드는
# 다른 컨테이너라 여기 남긴 파일을 보지 못한다. 산출물은 graph state 또는
# artifact 저장소로 간다 (02 Statelessness / Output Discipline). 정당한 용도는
# 태스크 한 번 안의 scratch 뿐 — 02 가 허용하는 "재시작 시 소실 전제" 범위다
WRITABLE_TMPFS: Final = ("/tmp", "/workspace")  # noqa: S108 - 컨테이너 내부 경로

TMPFS_OPTIONS: Final = "mode=1777"
"""tmpfs 마운트 옵션.

옵션을 비워 두면 root 소유 755 로 생성되어 **컨테이너 사용자(uid 1000)가 쓸 수
없다.** ``/tmp`` 만 우연히 동작하는데, Docker 가 그 경로에만 1777 을 주기
때문이다 — ``/workspace`` 는 그 예외에 해당하지 않아 조용히 막혔다.

sticky bit(1) 는 유지한다: 컨테이너 안에 사용자는 하나뿐이지만, 표준
``/tmp`` 의미와 어긋나게 둘 이유가 없다.
"""

# 컨테이너가 호스트 네트워크/PID/IPC 를 공유하면 격리가 무너진다
_FORBIDDEN_NETWORKS: Final = frozenset({"host", "none", "bridge", "container"})

# 노출 포트는 루프백에만 바인딩한다 — 0.0.0.0 이면 컨테이너 밖 누구나 접근한다
LOOPBACK: Final = "127.0.0.1"


@dataclass(frozen=True)
class PortBinding:
    """A container port exposed to the runtime.

    노출 포트. Control 포트는 runtime 만, A2A 포트는 allowlist peer 만 접근한다.
    """

    name: str
    container_port: int


@dataclass(frozen=True)
class ContainerSpec:
    """Everything needed to create one agent container.

    에이전트 컨테이너 생성에 필요한 전부. Docker SDK 호출 인자로 그대로 옮겨진다.
    """

    name: str
    image: str
    env: Mapping[str, str]
    network: str
    ports: tuple[PortBinding, ...]
    cpu_cores: float
    memory_bytes: int
    pids_limit: int
    user: str
    read_only_rootfs: bool
    cap_drop: tuple[str, ...]
    tmpfs: tuple[str, ...]
    volumes: tuple[Mapping[str, Any], ...] = ()
    labels: Mapping[str, str] = field(default_factory=dict)
    extra_networks: tuple[str, ...] = ()
    """기동 전에 더 붙는 네트워크 — 이그레스 프록시 없는 배포의 자기 사이드카 네트워크 (#304).
    SDK 의 생성 인자는 네트워크를 하나만 받으므로 엔진이 따로 붙인다."""
    security_opt: tuple[str, ...] = ()

    def hardening_kwargs(self) -> dict[str, Any]:
        """이 컨테이너의 경화 생성 인자 — 기동 kwargs 와 재부착 대조의 단일 출처.

        `to_docker_kwargs` 가 이것을 그대로 싣고, 재부착은 같은 매니페스트로 스펙을 다시 만들어
        이것을 기대값으로 쓴다 (`engine.hardening_gaps`). 값은 한 방향으로만 흐른다 — 검사 쪽에
        사본을 두면 스펙이 바뀔 때 정상 컨테이너가 전부 거절된다.
        """
        return {
            "pids_limit": self.pids_limit,
            "user": self.user,
            "read_only": self.read_only_rootfs,
            "cap_drop": list(self.cap_drop),
            "security_opt": list(self.security_opt),
            "cgroupns": HARDENED_CGROUPNS,
            "init": HARDENED_INIT,
            # 마운트도 경화다 — 선언에 없는 바인드(호스트 경로, docker.sock)는 격리를 연다 (#488)
            "tmpfs": dict.fromkeys(self.tmpfs, TMPFS_OPTIONS),
            "volumes": {
                volume["name"]: {
                    "bind": volume["mount_path"],
                    "mode": "ro" if volume["read_only"] else "rw",
                }
                for volume in self.volumes
            },
        }

    def to_docker_kwargs(self) -> dict[str, Any]:
        """Render arguments for the Docker SDK.

        Docker SDK 의 컨테이너 생성 인자로 변환합니다.
        """
        return {
            "name": self.name,
            "image": self.image,
            "environment": dict(self.env),
            "network": self.network,
            # (host_ip, None) 로 루프백 바인딩 — 포트를 외부에 노출하지 않는다
            "ports": {f"{p.container_port}/tcp": (LOOPBACK, None) for p in self.ports},
            "nano_cpus": round(self.cpu_cores * 1_000_000_000),
            "mem_limit": self.memory_bytes,
            **self.hardening_kwargs(),
            "labels": dict(self.labels),
            # 호스트 네트워크 금지, 임의 포트 publish 금지 (02 Network 규칙)
            "network_mode": None,
            "publish_all_ports": False,
        }


def build_container_spec(
    manifest: AgentManifest,
    *,
    env: Mapping[str, str] | None = None,
    replica: int = 0,
    network: str = DEFAULT_NETWORK,
    a2a_port: int | None = None,
    base_image: str = DEFAULT_BASE_IMAGE,
    mounts: Sequence[Mapping[str, Any]] = (),
    image: str | None = None,
    extra_networks: Sequence[str] = (),
    deployment: str,
    name: str | None = None,
) -> ContainerSpec:
    """Derive a container spec from an agent manifest.

    Manifest 로부터 컨테이너 스펙을 도출합니다. 보안 기본값은 선언 여부와
    무관하게 항상 적용됩니다 — 빠뜨려서 취약해지는 경로를 없애기 위함입니다.

    Args:
        manifest: The validated agent manifest.
        env: Resolved secret values to inject (scope resolution happens earlier).
        replica: Replica index, used to make container names unique.
        network: Dedicated bridge network to attach; shared/host networks are rejected.
        a2a_port: A2A port assigned by the runtime, when A2A is enabled.
        base_image: Image used when the manifest declares none.
        mounts: Read-only binds the runtime adds on top of the manifest's
            volumes — 선언(manifest, modules)을 base 이미지에 들여보내는 통로다.
            02 Rule 2 의 declarative agent 는 이미지를 굽지 않으므로 runtime 이
            선언을 실어 줘야 한다 (#243).
        image: The image the framework baked for this agent (#266). 재료가 있는
            커스텀 에이전트는 빌드 단계가 정한 태그로만 돈다 — 매니페스트 선언보다
            우선한다. 둘이 다르면 배포 검증이 먼저 거절한다.
        extra_networks: Networks joined before start — 이그레스 프록시 없는 배포에서 자기
            사이드카에 닿는 길 (#304). 공유·호스트 네트워크는 여기서도 거절한다.
        deployment: The deployment that owns this container — 이름 · `DEPLOYMENT_LABEL` 로 싣는다.
            같은 에이전트를 여러 배포가 띄워도 컨테이너 이름이 겹치지 않게 한다 (#476).

    Returns:
        The container specification.

    Raises:
        AaestroError: RUNTIME/``RT_001`` if a shared or host network is requested.
    """
    if network in _FORBIDDEN_NETWORKS:
        raise AaestroError(
            category=ErrorCategory.RUNTIME,
            code=ErrorCode.RT_001,
            message=f"agent containers must not use the '{network}' network",
            agent=manifest.name,
            details={"network": network},
        )

    for extra in extra_networks:
        if extra in _FORBIDDEN_NETWORKS:
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_001,
                message=f"agent containers must not use the '{extra}' network",
                agent=manifest.name,
                details={"network": extra},
            )

    runtime = manifest.spec.runtime
    # 이름의 근거는 배포 저장소의 표다 (#889) — 넘겨받은 옛 이름이면 호출자가 그 이름을 준다
    name = name or container_name(deployment, manifest.name, replica)

    ports = [PortBinding("control", DEFAULT_CONTROL_PORT)]
    resolved_env = dict(env or {})
    resolved_env[DEPLOYMENT_ID_ENV] = deployment
    labels = {
        "aaestro.agent": manifest.name,
        "aaestro.agent_version": manifest.metadata.version,
        "aaestro.group": manifest.group,
        "aaestro.replica": str(replica),
        DEPLOYMENT_LABEL: deployment,
    }
    if manifest.spec.a2a.enabled and a2a_port is not None:
        labels[A2A_PORT_LABEL] = str(a2a_port)
        ports.append(PortBinding("a2a", a2a_port))
        # 포트를 **열기만** 하면 컨테이너 안에서 아무도 듣지 않는다 — 번호를
        # 알려줘야 agentd 가 그 자리에 서버를 띄운다 (#166 / 03 Rule 2)
        resolved_env[A2A_PORT_ENV] = str(a2a_port)
        # 광고 주소는 **컨테이너가 실제로 응답하는 이름**이어야 한다.
        # 컨테이너 이름은 해시라 manifest.name 으로는 해석되지 않는다 — 레플리카마다 자기 이름을
        # 싣고, 호출자는 peers env 의 같은 이름으로 레플리카마다 닿는다 (#853)
        resolved_env[A2A_HOST_ENV] = name

    volumes = tuple(
        {
            "name": agent_volume_name(manifest.name, volume.name),
            "mount_path": volume.mount_path,
            "read_only": volume.read_only,
        }
        for volume in runtime.volumes
    ) + (*(dict(mount) for mount in mounts), *artifact_mounts(manifest))
    resolved_env[ARTIFACT_ROOT_ENV] = ARTIFACT_ROOT_PATH

    return ContainerSpec(
        name=name,
        image=image or runtime.image or base_image,
        env=resolved_env,
        network=network,
        ports=tuple(ports),
        cpu_cores=runtime.resources.cpu_cores,
        memory_bytes=runtime.resources.memory_bytes,
        pids_limit=DEFAULT_PID_LIMIT,
        # base 이미지가 non-root 로 실행되지만, 스펙에서도 명시해 이미지 변경에
        # 관계없이 root 로 뜨지 않게 한다
        user=HARDENED_USER,
        read_only_rootfs=True,
        cap_drop=HARDENED_CAP_DROP,
        security_opt=HARDENED_SECURITY_OPT,
        tmpfs=WRITABLE_TMPFS,
        volumes=volumes,
        labels=labels,
        extra_networks=tuple(extra_networks),
    )


def artifact_mounts(manifest: AgentManifest) -> tuple[dict[str, Any], ...]:
    """artifact 스코프 볼륨 — local 과 소속 group 은 rw, global 은 ro (01 Scoped Resources).

    마운트 지점은 스코프 이름이 아니라 종류 (`/artifacts/local|group|global`) 다 — base 이미지가 그
    디렉토리를 uid 1000 소유로 만들어 두어야 새 볼륨이 그 소유권을 물려받아 에이전트가 쓸 수 있다.
    agentd 의 `ScopedArtifacts` 가 쓰기를 local · group 으로만 허용하지만 그것은 컨테이너 안의
    검사다 — global 은 마운트가 읽기 전용이라 컨테이너 밖에서 강제된다. group 볼륨은 같은 그룹의
    멤버만 건다 (소속이 곧 접근 경계, 02 Volumes 의 공유 금지 예외).

    볼륨 이름은 선언 볼륨 (`aaestro-<agent>.<name>`) 과 겹칠 수 없다: group · global 은 `aaestro.`
    로 시작해 (선언 볼륨은 `aaestro-`) 어떤 선언과도 다르고, local 은 매니페스트가 `artifacts` 라는
    볼륨 이름을 쓸 수 없다 (`VolumeSpec`).
    """
    mounts = [
        (agent_volume_name(manifest.name, ARTIFACT_VOLUME_NAME), "local", False),
        (f"aaestro.global.{ARTIFACT_VOLUME_NAME}", "global", True),
    ]
    group = manifest.metadata.group
    if group:
        mounts.insert(1, (group_artifact_volume_name(group), "group", False))
    return tuple(
        {"name": volume, "mount_path": f"{ARTIFACT_ROOT_PATH}/{scope}", "read_only": read_only}
        for volume, scope, read_only in mounts
    )


def artifact_quota_env(
    manifest: AgentManifest, groups: Callable[[str], GroupManifest | None]
) -> str | None:
    """`AAESTRO_ARTIFACT_QUOTAS` 값 — 그룹 quota 를 선언했을 때만 싣는다 (없으면 상한 없음).

    컨테이너는 `groups/*.yaml` 을 볼 수 없다 — 읽는 쪽이 바이트 값만 넘긴다. local 은 manifest 에
    quota 선언이 없고 global 은 읽기 전용이라 (쓰는 곳이 없다) 싣지 않는다.
    """
    group = manifest.metadata.group
    declared = groups(group) if group else None
    limit = None if declared is None else declared.spec.artifacts.quota_bytes
    return None if limit is None else f"group={limit}"


def container_name(deployment: str, agent: str, replica: int = 0) -> str:
    """Build the hashed container name for an agent replica of one deployment.

    배포 하나의 에이전트 레플리카의 컨테이너 이름 (28자 해시, #889) 을 만듭니다. 기동이 쓰는 이름은
    배포 저장소의 표가 정한다 (`ContainerNames`) — 재부착이 넘겨받은 옛 이름일 수 있다.
    """
    return hashed_name(NameKind.AGENT, deployment, agent, str(replica))


def prehash_container_name(deployment: str, agent: str, replica: int = 0) -> str:
    """The #476 container name — 재부착이 #889 이전 컨테이너를 넘겨받을 때만 쓴다."""
    return f"aaestro-{deployment}-{agent}-{replica}"


def legacy_container_name(agent: str, replica: int = 0) -> str:
    """The pre-#476 container name — 재부착이 옛 컨테이너를 넘겨받을 때만 쓴다."""
    return f"aaestro-{agent}-{replica}"


def legacy_sidecar_name(agent: str, server: str) -> str:
    """The pre-#476 sidecar container name — 해체 · 재부착이 옛 사이드카를 가를 때만 쓴다."""
    return f"aaestro-{agent}--mcp-{server}"


def legacy_sidecar_network(agent: str) -> str:
    """The pre-#476 sidecar network name."""
    return f"aaestro-{agent}--mcp"
