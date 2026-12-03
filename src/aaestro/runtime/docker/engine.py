"""Docker SDK call layer.

Docker 를 실제로 만지는 유일한 계층. 상위(orchestrator)는 이 계약만 알고,
SDK 타입은 여기서 벗겨진다 — backend 를 Kubernetes 로 바꿔도 계약은 그대로다.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import json
import posixpath
import re
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, TypeGuard, runtime_checkable

import structlog

from aaestro.core.errors import AaestroError
from aaestro.runtime.docker.errors import (
    ImageMissingError,
    NetworkIsolationError,
    drain_timeout,
    hardening_mismatch,
    image_unavailable,
    invalid_spec,
    network_mismatch,
    oom_killed,
    start_failed,
)
from aaestro.runtime.spec import LOOPBACK, ContainerSpec

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

DEFAULT_NETWORK = "aaestro-net"
DEFAULT_STOP_GRACE_S = 30.0
DEFAULT_DRAIN_TIMEOUT_S = 30.0
CANCELLED_START_WAIT_S = 5.0
"""취소된 기동이 만든 컨테이너를 그 자리에서 기다려 지우는 상한 — 넘기면 정리를 넘겨받는다.

정지 · 재배포가 걸린 Docker 호출 (SDK 기본 timeout 은 호출당 60초) 에 묶이지 않게 한다 (#482)."""

log = structlog.get_logger(__name__)


AGENT_LABEL = "aaestro.agent"
CONTROL_PORT_NAME = "control"


def agent_of(spec: ContainerSpec) -> str:
    """Read the agent name from the spec's labels.

    스펙의 라벨에서 에이전트 이름을 읽습니다 — 라벨이 곧 소유자 표시이므로
    별도 필드를 만들지 않습니다.
    """
    return spec.labels.get(AGENT_LABEL, spec.name)


def control_port_of(spec: ContainerSpec) -> int:
    """Find the control port declared in the spec.

    스펙이 선언한 control 포트를 찾습니다.

    Raises:
        AaestroError: RUNTIME/``RT_001`` if no control port is declared —
            control 포트가 없으면 runtime 이 에이전트에 닿을 수 없습니다.
    """
    for binding in spec.ports:
        if binding.name == CONTROL_PORT_NAME:
            return binding.container_port
    raise invalid_spec(agent_of(spec), spec.image, reason="spec declares no control port")


SHARED_NAMESPACE_FIELDS = ("PidMode", "IpcMode", "UsernsMode", "NetworkMode")
# `container:` 를 받지 않는 네임스페이스 — daemon 29.1 CLI 가 `--uts container:x` 를 거절한다
HOST_ONLY_NAMESPACE_FIELDS = ("UTSMode", "CgroupnsMode")
HOST_NAMESPACE = "host"
CONTAINER_NAMESPACE_PREFIX = "container:"
SECURITY_OPT_SEPARATOR = re.compile(r"[=:]")
UNMASKED_PATH_FIELDS = ("MaskedPaths", "ReadonlyPaths")
DEVICE_FIELDS = {
    "Devices": "devices",
    "DeviceRequests": "device_requests",
    "DeviceCgroupRules": "device_cgroup_rules",
}
"""`HostConfig` 의 디바이스 필드 → 그것을 거는 생성 인자 이름."""
DEFAULT_DEVICE_PERMISSIONS = "rwm"
LIMIT_FIELDS = ("NanoCpus", "Memory")
"""`HostConfig` 의 CPU · 메모리 한도 — runtime 이 세우는 컨테이너는 늘 건다 (02 Resources)."""


def limits_of(found: Mapping[str, Any]) -> tuple[int, int] | None:
    """`hardening_of` 값의 (NanoCpus, Memory) — 둘 다 양의 int 가 아니면 None (한도 없음).

    없음 · 0 · 음수는 무제한이고, bool 은 int 의 하위형이라 따로 거른다. 경화 대조와 quota 가
    같은 판정을 쓴다 — 대조를 통과한 값만 센다 (#649).
    """
    nano_cpus, memory = (found.get(field) for field in LIMIT_FIELDS)
    if _limited(nano_cpus) and _limited(memory):
        return nano_cpus, memory
    return None


def _limited(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def security_opt_map(options: Iterable[str] | None) -> dict[str, str | None]:
    """`security_opt` 항목을 키 → 유효값으로 — 생성 인자와 `docker inspect` 를 같은 모양으로 읽는다.

    Docker 는 같은 키가 여럿이면 **마지막 값** 을 쓴다 (`no-new-privileges:true` 뒤의
    `no-new-privileges:false` 는 `NoNewPrivs: 0` — #489 QA 실측). 그래서 집합이 아니라 맵으로
    비교한다: 항목을 더하거나 뒤에서 덮는 것은 같은 맵이 되지 않는다. 구분자는 `=` 와 옛 `:` 중
    먼저 나오는 것이고 (seccomp 프로필 JSON 안의 `:` 는 값에 남는다), 구분자 없는 항목은 키만이다.
    """
    parsed: dict[str, str | None] = {}
    for option in options or ():
        key, *value = SECURITY_OPT_SEPARATOR.split(option, maxsplit=1)
        parsed[key] = value[0] if value else None
    return parsed


ANONYMOUS_VOLUME_NAME = re.compile(r"[0-9a-f]{64}")
"""Docker 가 이미지의 `VOLUME` 에 만드는 익명 볼륨의 이름 — 무작위 64자 hex."""
BIND_MOUNT_OPTIONS = frozenset({"bind", "rbind"})
LOCAL_VOLUME_DRIVER = "local"


def _clean(path: Any) -> Any:
    """경로 비교용 정규화 — Docker 는 `/cache/` 를 `/cache` 로 보고한다.

    `posixpath.normpath` 는 맨 앞 `//` 를 남기므로(POSIX 규칙) 하나로 줄인다.
    """
    if not isinstance(path, str) or not path.startswith("/"):
        return path
    return "/" + posixpath.normpath(path).lstrip("/")


def _mount_key(mount: Mapping[str, Any]) -> tuple[Any, Any, bool]:
    """`docker inspect` 의 `Mounts` 항목 → (컨테이너 경로, 출처, 쓰기 가능) — 생성 인자의 모양."""
    # 이름 있는 볼륨의 Source 는 daemon 의 데이터 경로라 생성 인자의 키는 Name 이다
    source = mount.get("Name") if mount.get("Type") == "volume" else _clean(mount.get("Source"))
    return _clean(mount.get("Destination")), source, bool(mount.get("RW"))


def _plain_volume(volume: Mapping[str, Any] | None) -> bool:
    """호스트 경로를 열지 않는 볼륨인가 — local 드라이버이고 device · bind 옵션이 없다.

    같은 이름의 볼륨을 `--opt type=none --opt device=/ --opt o=bind` 로 다시 만들면 이름은 같아도
    호스트 `/` 가 열린다 (#488 QA 실측). `None` 은 확인하지 못한 볼륨이라 통과시키지 않는다.
    """
    if volume is None or volume.get("Driver") != LOCAL_VOLUME_DRIVER:
        return False
    options = volume.get("Options") or {}
    flags = {flag.strip() for flag in str(options.get("o") or "").split(",")}
    return "device" not in options and not flags & BIND_MOUNT_OPTIONS


def _image_volume(mount: Mapping[str, Any], declared: Mapping[str, Any], images: set[Any]) -> bool:
    """이미지의 `VOLUME` 경로에 Docker 가 만든 익명 볼륨인가 — 생성 인자 밖이어도 허용한다."""
    return (
        mount.get("Type") == "volume"
        and mount.get("Name") not in declared
        and bool(ANONYMOUS_VOLUME_NAME.fullmatch(str(mount.get("Name") or "")))
        and _clean(mount.get("Destination")) in images
    )


def mount_gaps(found: Mapping[str, Any], expected: Mapping[str, Any]) -> list[str]:
    """마운트가 생성 인자와 다른 필드 이름 — `Mounts`(바인드 · 볼륨) 와 `Tmpfs`.

    집합이 같아야 한다: 생성 인자 밖의 바인드(호스트 경로, `/var/run/docker.sock`), 다른 출처로
    바뀐 마운트, 읽기 전용에서 쓰기 가능으로 바뀐 선언 마운트가 모두 걸린다. 예외는 이미지가
    `VOLUME` 으로 선언한 경로(`ImageVolumes` — 컨테이너가 아니라 **이미지** 의 `Config.Volumes`)의
    익명 볼륨 하나다. 볼륨은 이름만으로 믿지 않는다 —
    `inspect_hardening` 이 붙인 볼륨 inspect 값(`Volume`)이 `_plain_volume` 을 통과해야 한다.
    `--tmpfs` 는 `Mounts` 에 보이지 않고 `HostConfig.Tmpfs` 에만 있고, `--mount type=tmpfs` 는
    `Mounts` 에 보인다 — 둘을 합쳐 tmpfs 경로 집합으로 본다. 경로는 정규화해 비교한다(`_clean`).
    다른 검사와 달리 `None` 을 "보고 안 함" 으로 넘기지 않는다: 빈 마운트가 기본이라 넘기면 검사가
    없는 것과 같다.
    """
    mounts = list(found.get("Mounts") or ())
    volumes = expected.get("volumes") or {}
    want = {
        (_clean(target["bind"]), _clean(source), target["mode"] == "rw")
        for source, target in volumes.items()
    }
    images = {_clean(path) for path in found.get("ImageVolumes") or ()}
    binds = [mount for mount in mounts if mount.get("Type") != "tmpfs"]
    have = {_mount_key(mount) for mount in binds if not _image_volume(mount, volumes, images)}
    unsafe = any(
        mount.get("Type") == "volume" and not _plain_volume(mount.get("Volume")) for mount in binds
    )
    tmpfs = {_clean(path) for path in found.get("Tmpfs") or {}} | {
        _clean(mount.get("Destination")) for mount in mounts if mount.get("Type") == "tmpfs"
    }
    wrong: list[str] = []
    if have != want or unsafe:
        wrong.append("Mounts")
    if tmpfs != {_clean(path) for path in expected.get("tmpfs") or {}}:
        wrong.append("Tmpfs")
    return wrong


INSPECT_FAILURES = "InspectFailures"
"""`inspect_hardening` 이 조회하지 못한 볼륨 · 이미지 inspect 의 예외 종류 이름.

`hardening_gaps` 는 읽지 않는다 (닫는 쪽 값이 이미 실려 있다). 기동 대조는 이것을 먼저 보고
재시도 가능한 실패로 올린다."""


def inspect_hardening(client: DockerClient, container_id: str, *, agent: str) -> dict[str, Any]:
    """`hardening_of` 에 볼륨 마운트마다 그 볼륨의 inspect 값(`Volume`)을 붙인다 — 동기 호출.

    볼륨 inspect 가 실패하면 `Volume` 은 `None` 이고 `mount_gaps` 가 거절한다 — 확인하지 못한
    볼륨은 통과시키지 않는다. 실패한 조회는 `INSPECT_FAILURES` 에 종류 이름으로 남는다.
    """
    found = client.hardening_of(container_id)
    failures: list[str] = []
    images = _image_volumes(client, str(found.get("Image") or ""), agent=agent, failures=failures)
    mounts = []
    for mount in found.get("Mounts") or ():
        if mount.get("Type") == "volume":
            try:
                volume: dict[str, Any] | None = client.volume_of(str(mount.get("Name") or ""))
            except Exception as err:  # noqa: BLE001 — 거절로 바뀐다; 원인 종류는 로그로 남긴다
                log.warning(
                    "volume inspect failed",
                    agent=agent,
                    container_id=container_id[:12],
                    error=type(err).__name__,
                )
                failures.append(type(err).__name__)
                volume = None
            mount = {**mount, "Volume": volume}
        mounts.append(mount)
    return {**found, "Mounts": mounts, "ImageVolumes": images, INSPECT_FAILURES: failures}


def _image_volumes(
    client: DockerClient, image_id: str, *, agent: str, failures: list[str]
) -> set[str]:
    """컨테이너를 만든 이미지가 `VOLUME` 으로 선언한 경로 — 확인하지 못하면 빈 집합.

    컨테이너의 `Config.Volumes` 는 쓰지 않는다: 생성 때 넘긴 볼륨 목적지도 그리로 복사되어
    (docker-py `_create_container_args`), `-v /extra` 를 더한 컨테이너가 "이미지 선언" 으로 보인다.
    빈 집합은 이미지 VOLUME 예외를 없애는 쪽 — 닫는 쪽이다.
    """
    if not image_id:
        return set()
    try:
        return client.image_volumes(image_id)
    except Exception as err:  # noqa: BLE001 — 예외를 닫는 쪽으로 바뀐다; 원인 종류는 로그로 남긴다
        log.warning("image inspect failed", agent=agent, error=type(err).__name__)
        failures.append(type(err).__name__)
        return set()


def verify_started_hardening(
    client: DockerClient,
    container_id: str,
    expected: Mapping[str, Any],
    *,
    agent: str,
    image: str,
    **details: Any,
) -> None:
    """방금 만든 컨테이너의 경화를 생성 인자와 대조한다 — 동기 호출, 에이전트 · 사이드카 기동 공용.

    판정은 재부착과 같은 `hardening_gaps` 다. 다른 것은 조회 실패의 분류뿐이다: 재부착은 확인하지
    못한 것을 닫는 쪽으로 읽어 `lost` 로 가지만, 기동은 일시 실패를 영구 불일치로 오분류하지 않게
    재시도 가능한 `start_failed` 로 올린다 (#501).

    Raises:
        AaestroError: RUNTIME/``RT_001`` — 조회 실패 · 판정 중 예외면 재시도 가능 (reason 은 예외
            종류 이름), 경화 불일치면 재시도 불가 (``kind=hardening``, 필드 이름만).
    """
    short_id = container_id[:12]
    try:
        found = inspect_hardening(client, container_id, agent=agent)
        failures = found[INSPECT_FAILURES]
        wrong = [] if failures else hardening_gaps(found, expected)
    except AaestroError:
        raise
    except Exception as err:
        # 판정 단계의 어떤 예외든 (예상과 다른 inspect 모양 포함) 분류된 기동 실패로 — 호출자는
        # AaestroError 에서만 컨테이너를 지운다
        raise start_failed(
            agent, image, container_id=short_id, reason=type(err).__name__, **details
        ) from err
    if failures:
        raise start_failed(agent, image, container_id=short_id, reason=failures[0], **details)
    if wrong:
        raise hardening_mismatch(agent, image, wrong, container_id=short_id, **details)


def hardening_gaps(found: Mapping[str, Any], expected: Mapping[str, Any]) -> list[str]:
    """`docker inspect` 값에서 경화가 어긋난 필드 이름 — 없으면 빈 목록.

    ``expected`` 는 그 컨테이너를 만든 생성 인자(user · cap_drop · read_only · security_opt · init ·
    pids_limit · tmpfs · volumes)에 기동 때 기록한 `runtime` 을 더한 것이다 — 에이전트는
    `ContainerSpec.hardening_kwargs()`, 사이드카는 `sidecar_kwargs`.
    필드 목록이 아니라 부류를 본다: 생성 인자가 건 설정이 빠진 것, 그리고 걸려 있어도 뜻을 잃게
    만드는 설정(privileged 는 CapDrop 과 무관하게 모든 capability 를 주고, 호스트 · 다른 컨테이너와
    공유하는 네임스페이스도 같다). `security_opt` 는 키별 유효값이 생성 인자와 같아야 한다 —
    더한 항목(`seccomp=unconfined`, 허용 정책 프로필)과 뒤에서 덮은 항목이 모두 걸린다.
    `MaskedPaths` · `ReadonlyPaths` 가 빈 목록이면 `/proc` · `/sys` 가림이 꺼진 것이다
    (`systempaths=unconfined` 는 `SecurityOpt` 에 남지 않고 여기에만 드러난다). `None` 은 그 필드를
    보고하지 않는 옛 daemon 이라 불일치로 보지 않는다 — 비었다는 증거가 아니다.
    마운트는 예외로 엄격하다(`mount_gaps`): 없음을 "마운트 없음" 으로 읽는다. 디바이스
    (`DEVICE_FIELDS`)도 그렇다 — daemon 29.1 은 디바이스 없는 컨테이너의 세 필드를 `null`
    (SDK 생성) 또는 `[]` (CLI 생성) 로 보고하므로 둘 다 "디바이스 없음" 이고, 생성 인자와 같은
    집합이어야 한다 (`--device` 는 CapDrop 이 막는 mknod 없이 호스트 디바이스 노드와 cgroup 을
    연다).
    """
    wrong: list[str] = mount_gaps(found, expected)
    if not set(expected.get("cap_drop") or ()) <= set(found.get("CapDrop") or ()):
        wrong.append("CapDrop")
    if expected.get("read_only") and found.get("ReadonlyRootfs") is not True:
        wrong.append("ReadonlyRootfs")
    # 꺼진 init 은 `null` (미지정) 또는 `false` 로 보인다 — 둘 다 PID 1 이 tini 가 아니다
    if expected.get("init") and found.get("Init") is not True:
        wrong.append("Init")
    if found.get("User") != expected.get("user"):
        wrong.append("User")
    if security_opt_map(found.get("SecurityOpt")) != security_opt_map(expected.get("security_opt")):
        wrong.append("SecurityOpt")
    wrong.extend(field for field in UNMASKED_PATH_FIELDS if found.get(field) == [])
    # 기대 runtime 은 기동 때 기록한 daemon 기본값이다 — 기록 못 했으면 키가 없어 대조하지 않는다.
    # `None` 은 보고하지 않는 옛 daemon 이라 위 필드들처럼 불일치로 보지 않는다
    if (
        expected.get("runtime")
        and found.get("Runtime") is not None
        and found["Runtime"] != expected["runtime"]
    ):
        wrong.append("Runtime")
    # 0 · None · 음수는 무제한이다 — 기대값과 같아야 fork bomb 방어가 남아 있다
    if "pids_limit" in expected and found.get("PidsLimit") != expected["pids_limit"]:
        wrong.append("PidsLimit")
    # 한도 없는 컨테이너는 quota 가 셀 수 없고 호스트를 다 쓸 수 있다 — 값이 선언과 같은지는 보지
    # 않는다: 선언을 줄인 재부착은 정상이고, 그 차이는 quota 가 실제 한도로 센다 (#649)
    wrong.extend(field for field in LIMIT_FIELDS if not _limited(found.get(field)))
    if found.get("Privileged"):
        wrong.append("Privileged")
    if found.get("CapAdd"):
        wrong.append("CapAdd")
    wrong.extend(
        field
        for field in SHARED_NAMESPACE_FIELDS
        if (mode := str(found.get(field) or ""))
        and (mode == HOST_NAMESPACE or mode.startswith(CONTAINER_NAMESPACE_PREFIX))
    )
    wrong.extend(
        field for field in HOST_ONLY_NAMESPACE_FIELDS if found.get(field) == HOST_NAMESPACE
    )
    wrong.extend(
        field
        for field, kwarg in DEVICE_FIELDS.items()
        if _device_entries(field, found.get(field)) != _device_entries(field, expected.get(kwarg))
    )
    return wrong


def _device_entries(field: str, values: Iterable[Any] | None) -> list[str]:
    """디바이스 항목을 inspect 모양으로 맞춘 정렬된 표기 — 생성 인자와 inspect 값을 같게 읽는다."""
    return sorted(
        json.dumps(_device_mapping(item) if field == "Devices" else item, sort_keys=True)
        for item in values or ()
    )


def _device_mapping(item: Any) -> Any:
    """docker-py 의 `"host[:container[:perms]]"` 표기를 inspect 의 `Devices` 항목 모양으로."""
    if not isinstance(item, str):
        return item
    host, _, rest = item.partition(":")
    container, _, permissions = rest.partition(":")
    return {
        "PathOnHost": host,
        "PathInContainer": container or host,
        "CgroupPermissions": permissions or DEFAULT_DEVICE_PERMISSIONS,
    }


@runtime_checkable
class DockerClient(Protocol):
    """The slice of the Docker SDK this layer uses.

    이 계층이 쓰는 Docker SDK 표면. 좁게 잡아 테스트 대역이 가벼워지고,
    SDK 변경의 영향 범위가 여기로 한정된다.
    """

    def ensure_image(self, image: str) -> None:
        """이미지를 확보한다 — 없으면 pull."""
        ...

    def ensure_network(self, name: str, *, internal: bool = False) -> None:
        """네트워크를 확보한다 — 없으면 생성, 있는데 격리가 다르면 예외."""
        ...

    def create(self, **kwargs: Any) -> str:
        """컨테이너를 만들고 id 를 돌려준다."""
        ...

    def start(self, container_id: str) -> None:
        """컨테이너를 기동한다."""
        ...

    def inspect(self, container_id: str) -> dict[str, Any]:
        """컨테이너 상태를 조회한다."""
        ...

    def port_of(self, container_id: str, container_port: int) -> int:
        """컨테이너 포트에 매핑된 호스트 포트."""
        ...

    def networks_of(self, container_id: str) -> tuple[str, ...]:
        """컨테이너가 붙어 있는 네트워크 이름들."""
        ...

    def hardening_of(self, container_id: str) -> dict[str, Any]:
        """`docker inspect` 의 경화 필드 — `hardening_gaps` 가 읽는 이름 그대로."""
        ...

    def default_runtime(self) -> str | None:
        """daemon 기본 OCI runtime (`docker info` 의 `DefaultRuntime`) — 읽지 못하면 None."""
        ...

    def volume_of(self, name: str) -> dict[str, Any]:
        """`docker volume inspect` 의 `Driver` · `Options` — 없으면 예외."""
        ...

    def image_volumes(self, image_id: str) -> set[str]:
        """이미지 `Config.Volumes` 의 경로들 — 이미지가 `VOLUME` 으로 선언한 것. 없으면 예외."""
        ...

    def address_of(self, container_id: str, network: str) -> str:
        """컨테이너가 이 네트워크에서 쓰는 주소 — 포트가 게시되지 않는 내부 네트워크에서 쓴다."""
        ...

    def stop(self, container_id: str, *, timeout_s: float) -> None:
        """SIGTERM 후 유예 시간이 지나면 SIGKILL."""
        ...

    def remove(self, container_id: str) -> None:
        """컨테이너를 제거한다 — 전용 익명 볼륨도 함께, 이름 있는 볼륨은 남긴다 (#511)."""
        ...

    def build(self, context: str, tag: str, *, buildargs: Mapping[str, str] | None = None) -> str:
        """컨텍스트 디렉토리로 이미지를 굽고 빌드 로그를 돌려준다 (#265).

        로그는 실패 원인이 담기는 유일한 곳이다 — 예외 메시지만으로는 어느 단계에서
        무엇이 없었는지 알 수 없다.
        """
        ...

    def connect(self, network: str, container: str, *, aliases: tuple[str, ...] = ()) -> None:
        """컨테이너를 네트워크에 붙인다 — 이미 붙어 있으면 그대로 둔다 (#304 사이드카)."""
        ...

    def disconnect(self, network: str, container: str) -> None:
        """네트워크에서 뗀다 — 붙어 있지 않거나 네트워크가 없으면 그대로 둔다."""
        ...

    def remove_network(self, name: str) -> None:
        """네트워크를 지운다 — 없으면 그대로 둔다."""
        ...

    def labeled(self, labels: Mapping[str, str]) -> tuple[str, ...]:
        """라벨이 모두 맞는 컨테이너의 id — 멈춘 것도 포함한다 (정리할 것을 놓치지 않게)."""
        ...

    def labels_of(self, container_id: str) -> dict[str, str]:
        """컨테이너의 라벨 (`Config.Labels`) — 없는 컨테이너는 예외."""
        ...

    def find(self, name: str) -> str | None:
        """이름으로 컨테이너 id 를 찾는다 — 없으면 None.

        컨테이너 이름은 결정적(`aaestro-{agent}-{replica}`)이라 재시작을 넘겨
        같은 자리를 가리킨다. id 는 재시작마다 바뀐다 (#243 reattach).
        """
        ...


@dataclass(frozen=True)
class ContainerHandle:
    """A started container.

    기동된 컨테이너. 로그·메트릭의 표준 필드를 그대로 담는다.
    """

    agent: str
    container_id: str
    image: str
    control_port: int
    control_host: str = LOOPBACK
    """control plane 이 이 컨테이너의 Control API 에 닿는 주소 — 게시 포트면 루프백, 내부
    네트워크면 그 네트워크에서의 컨테이너 주소."""

    @property
    def control_url(self) -> str:
        return f"http://{self.control_host}:{self.control_port}"

    @property
    def short_id(self) -> str:
        """로그에 싣는 짧은 id."""
        return self.container_id[:12]


@dataclass
class DockerEngine:
    """Starts and stops agent containers.

    에이전트 컨테이너를 기동/정지한다. 순수 로직(스펙 생성, 상태 머신)은
    이미 분리되어 있으므로 여기서는 SDK 호출과 에러 변환만 담당한다.
    """

    client: DockerClient
    network: str = DEFAULT_NETWORK
    internal: bool = False
    """에이전트 네트워크를 외부 경로 없는 내부 네트워크로 (#280, 02 Network). 켜면 포트를 게시하지
    않고 control plane 은 네트워크 안 주소로 닿는다 — 외부로 나가는 길은 이그레스 프록시뿐이다."""
    stop_grace_s: float = DEFAULT_STOP_GRACE_S
    cancel_wait_s: float = CANCELLED_START_WAIT_S
    """취소된 기동을 그 자리에서 기다리는 상한 — 넘기면 `_cleanups` 가 이어받는다."""
    _cleanups: dict[asyncio.Future[Any], str | None] = field(
        default_factory=dict, init=False, repr=False
    )
    """상한을 넘긴 정리 → 그 기동의 컨테이너 이름 (취소된 정지의 제거는 None) — 엔진이 쥐고,
    종료가 `settle_cleanups` 로 끝까지 기다리거나 끊는다. launcher 는 이름으로 찾아 끝날 때까지
    quota 자리를 쥔다 (#648)."""
    _removals: dict[asyncio.Future[Any], tuple[str, str | None, str]] = field(
        default_factory=dict, init=False, repr=False
    )
    """기다리던 쪽이 끊긴 뒤에도 도는 제거 · 기동 스레드 → (agent, container_id, image) —
    스레드는 끊을 수 없어 종료 상한을 넘겨도 추적에 남기고 WARN 으로 드러낸다 (#648).
    기동 스레드는 id 를 모른다 (None) — 끝에서 스스로 지운다 (#843)."""
    _orphans: dict[str, list[ContainerHandle]] = field(default_factory=dict, init=False, repr=False)
    """취소 · 실패한 기동의 정리가 지우지 못한 컨테이너 (이름 → handle) — 엔진은 쥐지 않고 넘긴다.
    launcher 가 `take_orphans` 로 가져가 quota 에 세고 다시 지운다 (#654)."""

    async def start(self, spec: ContainerSpec) -> ContainerHandle:
        """Create and start one agent container.

        컨테이너를 만들고 기동합니다.

        Args:
            spec: The container specification derived from the manifest.

        Returns:
            The started container handle.

        Raises:
            AaestroError: RUNTIME/``RT_004`` if the image is unavailable,
                ``RT_001`` if the container fails to create or start.
        """
        agent = agent_of(spec)
        container_control_port = control_port_of(spec)
        if self.internal and spec.extra_networks:
            # 격리된 에이전트가 다른 네트워크에 붙으면 그 길로 프록시를 건너뛴다 — 사이드카도
            # 프록시가 부른다 (#304)
            raise invalid_spec(
                agent, spec.image, reason="isolated agents join only the agent network",
                networks=list(spec.extra_networks),
            )  # fmt: skip

        try:
            await asyncio.to_thread(self.client.ensure_image, spec.image)
        except ImageMissingError as err:
            raise image_unavailable(agent, spec.image, reason=type(err).__name__) from err
        except Exception as err:
            # daemon 단절 · 레지스트리 흔들림 — 같은 선언으로 다시 세우면 설 수 있다 (#520)
            raise image_unavailable(
                agent, spec.image, retryable=True, reason=type(err).__name__
            ) from err

        try:
            await asyncio.to_thread(
                self.client.ensure_network, self.network, internal=self.internal
            )
        except NetworkIsolationError as err:
            raise network_mismatch(agent, spec.image, err) from err
        except Exception as err:
            raise start_failed(
                agent, spec.image, reason=f"network unavailable: {type(err).__name__}"
            ) from err

        kwargs = spec.to_docker_kwargs()
        kwargs.update(await self._runtime_kwargs())
        kwargs["network"] = self.network
        if self.internal:
            # 내부 네트워크에는 게시가 먹지 않는다 — 남겨 두면 닿지 않는 주소를 믿게 된다
            kwargs["ports"] = {}

        # create · start 는 스레드에서 끝까지 간다 — 기다리던 쪽이 취소돼도 스레드는 멈추지 않고
        # 컨테이너를 만든다. 그래서 취소는 그 끝을 기다린 뒤에 정리하고 다시 올린다 (#482).
        # 루프 태스크가 아니라 실행기 future 다 — asyncio.run 종료의 일괄 취소에 들지 않는다 (#843)
        handoff = _StartHandoff()
        creating = _in_executor(
            self._create_and_start, spec, kwargs, container_control_port, handoff
        )
        creating.add_done_callback(
            functools.partial(self._report_start, handoff, agent=agent, name=spec.name)
        )
        try:
            container_id, host, port = await asyncio.shield(creating)
        except asyncio.CancelledError:
            await self._discard_after_cancel(
                creating, handoff, agent=agent, image=spec.image, name=spec.name
            )
            raise

        handle = ContainerHandle(
            agent=agent,
            container_id=container_id,
            image=spec.image,
            control_port=port,
            control_host=host,
        )
        log.info(
            "agent container started",
            agent=agent,
            container_id=handle.short_id,
            image=spec.image,
            port=port,
        )
        return handle

    def _create_and_start(
        self,
        spec: ContainerSpec,
        kwargs: dict[str, Any],
        container_port: int,
        handoff: _StartHandoff,
    ) -> tuple[str, str, int]:
        """컨테이너를 만들고 띄워 (id, host, port) 를 돌려준다 — 스레드에서 끝까지 돈다.

        반쯤 만든 것은 이 스레드가 지운다. 기다리던 쪽이 그 사이 떠났으면 (`handoff`) 띄운 것도
        여기서 지운다 — 지우지 못한 것은 `handoff.leftover` 에 남겨 루프 쪽이 보고한다.
        """
        if not handoff.begin():
            # 버려진 뒤에 시작된 기동 — 아무것도 만들지 않는다
            raise RuntimeError("agent container start abandoned before it began")
        try:
            container_id, host, port = self._build(spec, kwargs, container_port, handoff)
        finally:
            abandoned = handoff.finish()
        if abandoned:
            agent = agent_of(spec)
            log.warning(
                "agent container start cancelled; discarding the container",
                agent=agent,
                container_id=container_id[:12],
                image=spec.image,
                cleanup="thread",
            )
            handoff.remove(
                self.client,
                ContainerHandle(
                    agent=agent,
                    container_id=container_id,
                    image=spec.image,
                    control_port=port,
                    control_host=host,
                ),
            )
        return container_id, host, port

    def _build(
        self,
        spec: ContainerSpec,
        kwargs: dict[str, Any],
        container_port: int,
        handoff: _StartHandoff,
    ) -> tuple[str, str, int]:
        """create → 경화 대조 → connect → start → 주소 — 실패하면 반쯤 만든 것을 지운다."""
        agent = agent_of(spec)
        try:
            container_id: str = self.client.create(**kwargs)
        except Exception as err:
            raise start_failed(agent, spec.image, reason=type(err).__name__) from err
        # 반쯤 만든 것을 지우지 못하면 취소된 기동과 같이 launcher 에 넘긴다 (#654) — 포트는 모른다
        half_made = ContainerHandle(
            agent=agent, container_id=container_id, image=spec.image, control_port=0
        )

        try:
            # 재부착과 같은 판정으로 띄우기 전에 대조한다 — daemon 이 설정을 조용히 버린 호스트를
            # 다음 재시작의 재부착이 아니라 지금 드러낸다 (#501)
            verify_started_hardening(
                self.client,
                container_id,
                # 생성에 쓴 값을 그대로 쓴다 — 다시 조회하면 회복된 값으로 정상 컨테이너를 지운다
                {
                    **spec.hardening_kwargs(),
                    **({"runtime": kwargs["runtime"]} if "runtime" in kwargs else {}),
                },
                agent=agent,
                image=spec.image,
            )
        except AaestroError:
            # 이미 분류된 에러 (조회 실패는 재시도 가능, 불일치는 불가) — 지우고 그대로 올린다
            handoff.remove(self.client, half_made)
            raise
        try:
            for extra in spec.extra_networks:
                self.client.connect(extra, container_id)
            self.client.start(container_id)
            host, port = self._control_address_now(container_id, container_port)
        except Exception as err:
            # 반쯤 만들어진 컨테이너를 남기면 유령 컨테이너가 쌓인다
            handoff.remove(self.client, half_made)
            raise start_failed(
                agent, spec.image, container_id=container_id[:12], reason=type(err).__name__
            ) from err
        return container_id, host, port

    def _report_start(
        self, handoff: _StartHandoff, done: asyncio.Future[Any], *, agent: str, name: str
    ) -> None:
        """기동 스레드의 끝 — 스레드가 지우지 못한 컨테이너를 WARN 하고 launcher 몫으로 남긴다.

        기다리는 쪽보다 먼저 등록한다 — 기동이 실패를 올리기 전에 launcher 가 가져갈 수 있게 (#654).
        """
        if not done.cancelled():
            done.exception()  # 기다리던 쪽이 떠났어도 'exception was never retrieved' 로 새지 않게
        if handoff.leftover is not None:
            handle, err = handoff.leftover
            _removal_failed(err, agent=agent, container_id=handle.container_id, image=handle.image)
            self._orphaned(name, handle)()

    async def _discard_after_cancel(
        self,
        creating: asyncio.Future[tuple[str, str, int]],
        handoff: _StartHandoff,
        *,
        agent: str,
        image: str,
        name: str,
    ) -> None:
        """취소된 기동이 끝나길 잠깐 기다렸다가 만들어진 컨테이너를 지운다.

        Docker 호출은 스레드에서 끝까지 간다 — 걸리면 호출마다 SDK timeout (기본 60초) 까지다.
        그래서 그 자리에서는 `cancel_wait_s` 까지만 기다리고, 넘기거나 기다리는 쪽이 또 취소되면
        정리를 넘긴다 (`_hand_off_cleanup`). 손을 놓으면 그 컨테이너는 소유자가 없다.
        """
        try:
            done, _ = await asyncio.wait({creating}, timeout=self.cancel_wait_s)
        except asyncio.CancelledError:
            self._hand_off_cleanup(creating, handoff, agent=agent, image=image, name=name)
            raise
        if not done:
            self._hand_off_cleanup(creating, handoff, agent=agent, image=image, name=name)
            return
        handle = _started_handle(creating, agent=agent, image=image)
        if handle is not None:
            await self._discard(
                handle.container_id,
                agent=agent,
                image=image,
                name=name,
                # 제거 실패를 삼키면 소유자가 없다 — launcher 가 가져가게 남긴다 (#654)
                on_failed=self._orphaned(name, handle),
            )

    def _hand_off_cleanup(
        self,
        creating: asyncio.Future[tuple[str, str, int]],
        handoff: _StartHandoff,
        *,
        agent: str,
        image: str,
        name: str,
    ) -> None:
        """정리를 넘긴다 — 스레드가 아직 돌면 스레드가 끝에서 지우고, 이미 끝났으면 결과로 지운다.

        기다리지 않으므로 반복 취소 · 루프 종료에도 소유자가 남는다 (#843). 어느 쪽이든 스레드가
        끝날 때까지 엔진이 쥐어 launcher 가 quota 자리를 쥔다 (#648).
        """
        log.warning(
            "cancelled agent container start is still running; cleanup continues in background",
            agent=agent,
            container_id=None,
            image=image,
            timeout_s=self.cancel_wait_s,
        )
        if not handoff.release():
            # 스레드는 끝났고 결과만 아직 루프에 닿지 않았다 — 닿으면 지운다 (쥐기보다 먼저 등록)
            creating.add_done_callback(
                functools.partial(self._discard_finished, agent=agent, image=image, name=name)
            )
        self._hold(creating, name, (agent, None, image))

    def _discard_finished(
        self, done: asyncio.Future[tuple[str, str, int]], *, agent: str, image: str, name: str
    ) -> None:
        """끝난 기동이 만든 컨테이너를 기다리지 않고 지운다 — 제거는 엔진이 쥔다."""
        handle = _started_handle(done, agent=agent, image=image)
        if handle is not None:
            self._remove_later(
                handle.container_id,
                agent=agent,
                image=image,
                name=name,
                on_failed=self._orphaned(name, handle),
            )

    def _hold(
        self,
        future: asyncio.Future[Any],
        name: str | None,
        removal: tuple[str, str | None, str] | None = None,
    ) -> None:
        """넘겨받은 정리를 끝날 때까지 쥔다 — ``removal`` (agent, container_id, image) 이 있으면
        끊을 수 없는 스레드라 종료가 끊지 않고 WARN 으로 드러낸다."""
        self._cleanups[future] = name
        if removal is not None:
            self._removals[future] = removal

        def release(done: asyncio.Future[Any]) -> None:
            self._cleanups.pop(done, None)
            self._removals.pop(done, None)

        future.add_done_callback(release)

    def pending_cleanups(self, name: str) -> list[asyncio.Future[Any]]:
        """The handed-off cleanups of cancelled starts of this container still running.

        이 이름의 취소된 기동에서 넘겨받아 아직 끝나지 않은 정리 전부 — 같은 레플리카가 차례로
        취소되면 여럿이다. 그 사이 컨테이너가 생기거나 남아 있을 수 있어 launcher 가 전부 끝날
        때까지 quota 자리를 쥔다 (#648).
        """
        return [task for task, held in self._cleanups.items() if held == name]

    def _orphaned(self, name: str, handle: ContainerHandle) -> Callable[[], None]:
        """제거 실패 시 handle 을 launcher 가 가져가도록 남기는 콜백 (#654)."""
        return lambda: self._orphans.setdefault(name, []).append(handle)

    def take_orphans(self, name: str) -> list[ContainerHandle]:
        """Hand over the containers that cancelled starts of this name failed to remove.

        이 이름의 취소된 기동이 지우지 못한 컨테이너를 넘겨준다 — 가져간 쪽이 소유자다 (#654).
        launcher 는 기동이 끝날 때와 넘겨받은 정리가 끝날 때 가져간다 (`pending_cleanups` 와 짝).
        """
        return self._orphans.pop(name, [])

    async def settle_cleanups(self, *, timeout_s: float | None = None) -> None:
        """Finish the cleanups handed off by cancelled starts, or abandon them loudly.

        넘겨받은 정리를 끝까지 기다린다 — 기다리는 사이 새로 맡겨진 것까지. 상한 (기본
        `stop_grace_s`) 을 넘기면 기다림을 멈춘다. 정리 · 제거는 스레드라 끊을 수 없다 — 추적에
        남기고 남았을 수 있는 컨테이너를 WARN 으로 드러낸다 (#648). 스레드는 끝에서 스스로
        지우고 실패를 보고한다 (#843). 종료 경로가 부른다.
        """
        loop = asyncio.get_running_loop()
        limit = self.stop_grace_s if timeout_s is None else timeout_s
        deadline = loop.time() + limit
        while self._cleanups and (remaining := deadline - loop.time()) > 0:
            await asyncio.wait(set(self._cleanups), timeout=remaining)
        still = [task for task in self._cleanups if task not in self._removals]
        for task in still:
            task.cancel()
        if still:
            await asyncio.gather(*still, return_exceptions=True)
        # 기동 · 제거 스레드는 끊을 수 없다 — 끝나면 스스로 지우고 결과를 남긴다. 추적에 두고 알린다
        for agent, container_id, image in self._removals.values():
            log.warning(
                "container removal still running at shutdown; container may remain",
                agent=agent,
                container_id=container_id and container_id[:12],
                image=image,
            )

    async def control_address(self, container_id: str, container_port: int) -> tuple[str, int]:
        """Where the control plane reaches this container's Control API — (host, port).

        게시 포트면 루프백의 호스트 포트, 내부 네트워크면 그 네트워크에서의 컨테이너 주소와
        컨테이너 포트다. 재부착도 같은 길로 주소를 다시 구한다 — 재시작이 주소를 바꾼다.
        """
        return await asyncio.to_thread(self._control_address_now, container_id, container_port)

    def _control_address_now(self, container_id: str, container_port: int) -> tuple[str, int]:
        """`control_address` 의 동기 핵심 — 기동 스레드가 그대로 부른다."""
        if self.internal:
            return self.client.address_of(container_id, self.network), container_port
        return LOOPBACK, self.client.port_of(container_id, container_port)

    async def verify_isolation(
        self, agent: str, image: str, container_id: str, expected: Mapping[str, Any]
    ) -> None:
        """Refuse a container that is not isolated the way this engine runs agents.

        재부착은 기동을 거치지 않는다 — 프록시를 켜기 전에 일반 네트워크로 뜬 컨테이너, 누가 외부
        네트워크를 더 붙인 컨테이너를 그대로 붙이면 외부 경로가 남은 채 "격리됨" 으로 다뤄진다.
        ``expected`` 는 그 컨테이너를 만든 스펙의 `ContainerSpec.hardening_kwargs()` 다.

        Raises:
            AaestroError: RUNTIME/``RT_001`` (재시도 불가) — 네트워크가 내부가 아니거나, 컨테이너가
                에이전트 네트워크 말고 다른 네트워크에도 붙어 있거나, 경화 설정이 어긋남.
        """
        await self._verify_hardening(
            agent, image, container_id, {**expected, **(await self._runtime_kwargs())}
        )
        if not self.internal:
            return
        try:
            await asyncio.to_thread(self.client.ensure_network, self.network, internal=True)
        except NetworkIsolationError as err:
            raise network_mismatch(agent, image, err) from err
        attached = await asyncio.to_thread(self.client.networks_of, container_id)
        if set(attached) != {self.network}:
            raise network_mismatch(
                agent,
                image,
                NetworkIsolationError(self.network, expected=True, actual=False),
                attached=sorted(attached),
            )

    async def _runtime_kwargs(self) -> dict[str, str]:
        """생성 인자 · 기대값에 실을 `runtime` — 기본 runtime 을 기록하지 못했으면 비어 있다."""
        runtime = await asyncio.to_thread(self.client.default_runtime)
        return {"runtime": runtime} if runtime else {}

    async def _verify_hardening(
        self, agent: str, image: str, container_id: str, expected: Mapping[str, Any]
    ) -> None:
        """기동 스펙의 경화 설정이 실제로 걸려 있는지 대조한다 (02 Docker Isolation 3)."""
        found = await asyncio.to_thread(inspect_hardening, self.client, container_id, agent=agent)
        wrong = hardening_gaps(found, expected)
        if wrong:
            raise hardening_mismatch(agent, image, wrong, container_id=container_id[:12])

    async def inspect(self, handle: ContainerHandle) -> dict[str, Any]:
        """컨테이너 상태를 조회한다."""
        state: dict[str, Any] = await asyncio.to_thread(self.client.inspect, handle.container_id)
        return state

    async def check_exit(self, handle: ContainerHandle) -> None:
        """Raise if the container died in a way worth distinguishing.

        컨테이너가 죽은 방식을 구분해 올립니다 — OOM 은 리소스 조정이 필요하고,
        일반 종료는 재시작으로 풀릴 수 있어 정책이 다릅니다.

        Raises:
            AaestroError: RUNTIME/``RT_003`` when the container was OOM killed.
        """
        state = await self.inspect(handle)
        # 137 은 SIGKILL 이면 다 나온다 (stop 유예 초과 · kill -9) — OOM 은 daemon 의 플래그로만
        if state.get("OOMKilled") is True:
            raise oom_killed(
                handle.agent,
                handle.short_id,
                image=handle.image,
                exit_code=state.get("ExitCode"),
            )

    async def drain(
        self,
        handle: ContainerHandle,
        *,
        request_drain: Callable[[], Any],
        inflight: Callable[[], int],
        timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S,
        poll_s: float = 0.5,
        sleep: Callable[[float], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """Stop accepting tasks and wait for in-flight work.

        새 태스크 수락을 멈추고 진행 중 태스크를 기다립니다.
        시간 판정은 주입 가능한 clock/sleep 을 씁니다 — 테스트가 실제로 자지
        않도록 하기 위해서입니다.

        Args:
            handle: The container to drain.
            request_drain: Asks the agent to stop accepting tasks.
                Must be awaited if it returns an awaitable.
            inflight: Reports how many tasks are still running.
            timeout_s: How long to wait before giving up.
            poll_s: Delay between checks.
            sleep: Delay function; defaults to ``asyncio.sleep``.
            clock: Monotonic clock; defaults to the event loop clock.

        Raises:
            AaestroError: RUNTIME/``RT_005`` if work is still running at the
                deadline — 남은 태스크를 조용히 버리지 않습니다.
        """
        sleeper = sleep or asyncio.sleep
        now = clock or asyncio.get_running_loop().time

        result = request_drain()
        # coroutine 뿐 아니라 Future/Task 도 기다려야 한다 — 건너뛰면 에이전트가
        # 아직 태스크를 받는 중인데 drain 이 진행된다
        if inspect.isawaitable(result):
            await result

        deadline = now() + timeout_s
        while True:
            remaining = inflight()
            if remaining == 0:
                log.info(
                    "agent drained",
                    agent=handle.agent,
                    container_id=handle.short_id,
                    image=handle.image,
                )
                return
            if now() >= deadline:
                raise drain_timeout(
                    handle.agent,
                    handle.short_id,
                    image=handle.image,
                    inflight=remaining,
                    timeout_s=timeout_s,
                )
            await sleeper(poll_s)

    async def stop(
        self,
        handle: ContainerHandle,
        *,
        remove: bool = True,
        on_removed: Callable[[], object] | None = None,
    ) -> bool:
        """Stop a container, SIGTERM then SIGKILL.

        컨테이너를 정지합니다 — SIGTERM 후 유예 시간이 지나면 SIGKILL.
        정지 경로는 실패해도 진행합니다: 남은 컨테이너가 유령으로 쌓이는 편이
        더 나쁩니다.

        Args:
            on_removed: 제거가 성공하면 부른다 — 기다리던 정지가 취소돼도 이미 보낸 제거가
                끝나면 불린다. 반환값만 보면 취소된 정지는 지운 컨테이너를 남은 것으로 센다 (#648).

        Returns:
            True if the container was removed. 제거 실패는 예외가 아니라 False 다 —
            호출자가 같은 handle 로 다시 지울지 정한다. ``remove=False`` 면 False.
        """
        if remove:
            # 정지 → 제거를 한 스레드로 — 정지 대기가 끊겨도 (루프 종료 포함) 정지가 끝나면 제거에
            # 닿는다. 정지 뒤 제거를 따로 내면 실행기 종료가 시작된 뒤에는 거절된다 (#843)
            removed = await self._discard(
                handle.container_id,
                agent=handle.agent,
                image=handle.image,
                on_removed=on_removed,
                before=functools.partial(self._stop_now, handle),
            )
        else:
            await asyncio.to_thread(self._stop_now, handle)
            removed = False
        if remove and not removed:
            # 제거 실패 WARN 은 _discard 가 남겼다 — 정리가 끝난 것처럼 INFO 를 남기지 않는다
            return False

        log.info(
            "agent container stopped",
            agent=handle.agent,
            container_id=handle.short_id,
            image=handle.image,
            removed=removed,
        )
        return removed

    def _stop_now(self, handle: ContainerHandle) -> None:
        """정지 — 실패는 WARN 만 남긴다: 정지 실패가 정리를 막으면 안 된다. 스레드에서 돈다."""
        try:
            self.client.stop(handle.container_id, timeout_s=self.stop_grace_s)
        except Exception as err:  # noqa: BLE001
            log.warning(
                "container stop failed",
                agent=handle.agent,
                container_id=handle.short_id,
                image=handle.image,
                error=type(err).__name__,
            )

    async def _discard(
        self,
        container_id: str,
        *,
        agent: str,
        image: str,
        name: str | None = None,
        on_removed: Callable[[], object] | None = None,
        on_failed: Callable[[], object] | None = None,
        before: Callable[[], object] | None = None,
    ) -> bool:
        """컨테이너를 제거한다 — 실패는 로그만 남기고 False 를 돌려준다.

        제거 실패 로그에도 소유자와 이미지를 남긴다: 여러 이미지가 함께 도는
        환경에서 이 필드가 없으면 사고 추적이 끊긴다 (05 필수 필드).
        """
        try:
            removing = self._submit_removal(container_id, on_removed, before=before)
        except RuntimeError as err:
            # 실행기 종료가 시작돼 새 제출을 거절했다 — 지우지 못한 것으로 다룬다
            _removal_failed(err, agent=agent, container_id=container_id, image=image)
            if on_failed is not None:
                on_failed()
            return False
        try:
            # 스레드는 취소로 멈추지 않는다 — 기다리는 쪽이 끊겨도 제거의 끝을 엔진이 쥐어
            # on_removed 가 불리고 종료가 기다릴 수 있게 한다 (#648). 실행기 future 라 루프 종료의
            # 태스크 일괄 취소에도 끝까지 간다 (#843)
            await asyncio.shield(removing)
        except asyncio.CancelledError:
            report = functools.partial(
                self._report_removal,
                agent=agent,
                container_id=container_id,
                image=image,
                on_failed=on_failed,
            )
            # 끊긴 뒤 끝나는 제거의 실패도 같은 WARN 으로 남긴다 — 예외를 거두지 않으면 새어 나간다.
            # 이미 끝났으면 바로 — 콜백은 다음 차례라 기다리던 쪽이 실패를 보기 전에 지나간다
            if removing.done():
                report(removing)
            else:
                removing.add_done_callback(report)
                # name — 취소된 기동의 정리였으면 launcher 가 이어서 자리를 쥔다
                self._hold(removing, name, (agent, container_id, image))
            raise
        except Exception as err:  # noqa: BLE001
            _removal_failed(err, agent=agent, container_id=container_id, image=image)
            if on_failed is not None:
                on_failed()
            return False
        return True

    def _submit_removal(
        self,
        container_id: str,
        on_removed: Callable[[], object] | None,
        *,
        before: Callable[[], object] | None = None,
    ) -> asyncio.Future[None]:
        """제거를 실행기에 낸다 — ``before`` (정지) 가 있으면 같은 스레드에서 먼저. 성공하면
        on_removed. 실행기가 닫혔으면 RuntimeError."""
        removing = _in_executor(self._remove_now, container_id, before)
        if on_removed is not None:
            removing.add_done_callback(
                lambda done: done.cancelled() or done.exception() is not None or on_removed()
            )
        return removing

    def _remove_now(self, container_id: str, before: Callable[[], object] | None) -> None:
        if before is not None:
            before()
        self.client.remove(container_id)

    def _remove_later(
        self,
        container_id: str,
        *,
        agent: str,
        image: str,
        name: str,
        on_failed: Callable[[], object],
    ) -> None:
        """기다리지 않는 제거 — 엔진이 끝까지 쥐고, 실패는 WARN 과 on_failed 로 남긴다."""
        try:
            removing = self._submit_removal(container_id, None)
        except RuntimeError as err:
            # shortcut: 실행기 종료가 시작된 뒤의 제거는 거절된다 — 남은 컨테이너는 launcher ·
            # 재부착 몫이다, 종료가 이 창을 자주 지나면 스레드 쪽에서 지운다
            _removal_failed(err, agent=agent, container_id=container_id, image=image)
            on_failed()
            return
        removing.add_done_callback(
            functools.partial(
                self._report_removal,
                agent=agent,
                container_id=container_id,
                image=image,
                on_failed=on_failed,
            )
        )
        self._hold(removing, name, (agent, container_id, image))

    @staticmethod
    def _report_removal(
        done: asyncio.Future[None],
        *,
        agent: str,
        container_id: str,
        image: str,
        on_failed: Callable[[], object] | None = None,
    ) -> None:
        """기다리던 쪽이 끊긴 제거가 실패했으면 WARN 을 남기고 알린다."""
        if done.cancelled():
            return
        err = done.exception()
        if err is not None:
            _removal_failed(err, agent=agent, container_id=container_id, image=image)
            if on_failed is not None:
                on_failed()


def _removal_failed(err: BaseException, *, agent: str, container_id: str, image: str) -> None:
    log.warning(
        "container removal failed",
        agent=agent,
        container_id=container_id[:12],
        image=image,
        error=type(err).__name__,
    )


def _in_executor[**P, T](
    fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> asyncio.Future[T]:
    """``fn`` 을 기본 실행기에서 돌린다 — 루프 태스크가 아니라 루프 종료의 일괄 취소에 들지 않는다.

    실행기 future 는 스레드가 끝나야 끝나고, done 콜백은 실행기 종료 대기 중에도 돈다 (#843).
    ``to_thread`` 처럼 contextvars 를 복사해 스레드에서도 같은 로그 문맥을 본다.
    shortcut: 루프가 닫힌 뒤 (asyncio.run 의 실행기 종료 대기 300초 초과) 끝난 스레드의 결과는
    콜백이 돌지 않아 보고되지 않는다, Docker 호출이 그만큼 걸리는 환경이면 스레드 안에서 로그한다
    """
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    return asyncio.get_running_loop().run_in_executor(None, call)


def _started_handle(
    done: asyncio.Future[tuple[str, str, int]], *, agent: str, image: str
) -> ContainerHandle | None:
    """끝난 기동이 띄운 컨테이너 — 실패한 기동은 None (반쯤 만든 것은 기동 스레드가 이미 지웠다)."""
    if done.cancelled() or done.exception() is not None:
        return None
    container_id, host, port = done.result()
    log.warning(
        "agent container start cancelled; discarding the container",
        agent=agent,
        container_id=container_id[:12],
        image=image,
        cleanup="loop",
    )
    return ContainerHandle(
        agent=agent, container_id=container_id, image=image, control_port=port, control_host=host
    )


class _StartHandoff:
    """Decide who removes a container a start builds — the waiting coroutine or the thread.

    취소는 asyncio 대기만 끊고 스레드는 끝까지 만든다 — 루프 종료가 태스크를 일괄 취소해도 같다
    (#843). 그래서 정리를 취소 가능한 태스크가 아니라 스레드 자신의 상태로 가른다: 기다리던 쪽이
    떠날 때 스레드가 아직 돌면 스레드가 자기 끝에서 지우고, 이미 끝났으면 코루틴이 지운다
    (`images._ContextHandoff` 와 같은 결). 지우지 못한 것은 ``leftover`` 에 남겨 루프가 보고한다 —
    스레드는 엔진의 추적 상태를 만지지 않는다.
    ``_lock`` 은 이 객체가 만들고 ``_finished`` · ``_abandoned`` 를 보호한다.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._finished = False
        self._abandoned = False
        self.leftover: tuple[ContainerHandle, BaseException] | None = None
        """스레드가 지우지 못한 것과 그 실패 — 스레드가 쓰고 future 가 끝난 뒤 루프가 읽는다."""

    def begin(self) -> bool:
        """스레드의 시작 — 이미 버려졌으면 False (아무것도 만들지 않는다)."""
        with self._lock:
            return not self._abandoned

    def finish(self) -> bool:
        """스레드의 끝 — 기다리던 쪽이 이미 떠났으면 True (지우기는 스레드 몫)."""
        with self._lock:
            self._finished = True
            return self._abandoned

    def release(self) -> bool:
        """기다리던 쪽이 떠난다 — 스레드가 아직 끝나지 않았으면 True (지우기는 스레드 몫)."""
        with self._lock:
            # 이 뒤에 끝나거나 시작하는 스레드는 버려진 것으로 본다 — 지우기는 한쪽이 반드시 맡는다
            self._abandoned = True
            return not self._finished

    def remove(self, client: DockerClient, handle: ContainerHandle) -> None:
        """스레드 안에서 지운다 — 실패는 삼키지 않고 ``leftover`` 로 넘긴다."""
        try:
            client.remove(handle.container_id)
        except Exception as err:  # noqa: BLE001 — 루프 쪽이 WARN 과 orphan 으로 남긴다 (#654)
            self.leftover = (handle, err)


__all__ = [
    "DEFAULT_DRAIN_TIMEOUT_S",
    "DEFAULT_NETWORK",
    "DEFAULT_STOP_GRACE_S",
    "AGENT_LABEL",
    "CONTROL_PORT_NAME",
    "ContainerHandle",
    "DockerClient",
    "DockerEngine",
    "agent_of",
    "control_port_of",
    "limits_of",
]
