"""Unit tests for the Docker SDK call layer.

daemon 없이 검증한다 — 이 계층의 계약은 에러 변환과 정리 보장이지
Docker 그 자체가 아니다.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace

import pytest
import structlog
import structlog.testing

from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.runtime.docker import engine as engine_module
from aaestro.runtime.docker.engine import (
    ContainerHandle,
    DockerClient,
    DockerEngine,
    agent_of,
    control_port_of,
)
from aaestro.runtime.docker.errors import ImageMissingError
from aaestro.runtime.spec import build_container_spec
from tests.fixtures.builders import TEST_DEPLOYMENT, make_manifest
from tests.fixtures.fake_docker import FakeDockerClient, inspect_mounts
from tests.fixtures.waiting import until


def spec(**overrides):
    """manifest 에서 파생한 컨테이너 스펙."""
    return build_container_spec(make_manifest(**overrides), deployment=TEST_DEPLOYMENT)


def engine(client: FakeDockerClient | None = None) -> DockerEngine:
    return DockerEngine(client=client or FakeDockerClient())


# --- 스펙 해석 ----------------------------------------------------------------


def test_agent_name_comes_from_the_label():
    """라벨이 곧 소유자 표시다 — 별도 필드를 만들지 않는다."""
    assert agent_of(spec()) == "test-agent"


def test_control_port_is_found_by_name():
    assert control_port_of(spec()) == 8080


def test_spec_without_a_control_port_is_rejected():
    """control 포트가 없으면 runtime 이 에이전트에 닿을 수 없다."""
    without = spec()
    stripped = type(without)(**{**without.__dict__, "ports": ()})

    with pytest.raises(AaestroError) as exc_info:
        control_port_of(stripped)

    assert exc_info.value.code == "RT_001"
    # 결정적 계약 위반이다 — 재시도 가능으로 표시하면 재시작 루프가 돈다
    assert exc_info.value.retryable is False


def test_fake_client_satisfies_the_contract():
    assert isinstance(FakeDockerClient(), DockerClient)


# --- 기동 --------------------------------------------------------------------


async def test_start_creates_and_starts_the_container():
    client = FakeDockerClient()

    handle = await engine(client).start(spec())

    assert handle.agent == "test-agent"
    assert client.started == [handle.container_id]
    assert handle.control_port == 49152


async def test_start_uses_the_declared_network():
    """에이전트는 전용 bridge 에만 붙는다."""
    client = FakeDockerClient()

    await engine(client).start(spec())

    assert client.networks == ["aaestro-net"]
    assert client.created[0]["network"] == "aaestro-net"


async def test_an_isolated_engine_publishes_nothing_and_is_reached_inside_the_network():
    """내부 네트워크에는 게시가 먹지 않는다 — control plane 은 네트워크 안 주소로 닿는다 (#280)."""
    client = FakeDockerClient(address="172.30.0.7")

    handle = await DockerEngine(client=client, network="agents", internal=True).start(spec())

    assert client.internal_requests == [True]
    assert client.created[0]["ports"] == {}
    assert client.addressed == [(handle.container_id, "agents")]
    assert (handle.control_host, handle.control_port) == ("172.30.0.7", 8080)
    assert handle.control_url == "http://172.30.0.7:8080"


async def test_extra_networks_are_joined_before_the_container_starts():
    """프록시 없는 배포의 사이드카 네트워크 (#304) — 기동 전에 붙어야 agentd 가 세션을 연다."""
    order: list[str] = []

    class Ordered(FakeDockerClient):
        def connect(self, network, container, *, aliases=()):
            order.append(f"connect {network}")
            super().connect(network, container, aliases=aliases)

        def start(self, container_id):
            order.append("start")
            super().start(container_id)

    client = Ordered()
    manifest = make_manifest()
    handle = await engine(client).start(
        build_container_spec(
            manifest, extra_networks=("aaestro-test-agent--mcp",), deployment=TEST_DEPLOYMENT
        )
    )

    assert client.connected == [("aaestro-test-agent--mcp", handle.container_id, ())]
    assert order == ["connect aaestro-test-agent--mcp", "start"]


async def test_an_isolated_agent_never_joins_another_network():
    """격리된 에이전트가 다른 네트워크에 붙으면 그 길로 프록시를 건너뛴다 (#304)."""
    client = FakeDockerClient()
    isolated = DockerEngine(client=client, network="agents", internal=True)

    with pytest.raises(AaestroError) as caught:
        await isolated.start(
            build_container_spec(
                make_manifest(), extra_networks=("side",), deployment=TEST_DEPLOYMENT
            )
        )

    assert caught.value.code == "RT_001"
    assert client.created == [] and client.connected == []


def test_extra_networks_cannot_be_shared_or_host_networks():
    with pytest.raises(AaestroError) as caught:
        build_container_spec(make_manifest(), extra_networks=("host",), deployment=TEST_DEPLOYMENT)

    assert caught.value.code == "RT_001"


async def test_a_plain_engine_publishes_on_loopback_and_asks_for_a_normal_network():
    client = FakeDockerClient(host_port=49153)

    handle = await engine(client).start(spec())

    assert client.internal_requests == [False]
    assert client.created[0]["ports"] == {"8080/tcp": ("127.0.0.1", None)}
    assert client.addressed == []
    assert handle.control_url == "http://127.0.0.1:49153"


async def test_a_network_with_the_wrong_isolation_is_refused_before_creating_anything():
    from aaestro.runtime.docker.errors import NetworkIsolationError

    client = FakeDockerClient(
        network_error=NetworkIsolationError("agents", expected=True, actual=False)
    )

    with pytest.raises(AaestroError) as exc_info:
        await DockerEngine(client=client, network="agents", internal=True).start(spec())

    assert (exc_info.value.code, exc_info.value.retryable) == ("RT_001", False)
    assert exc_info.value.details["network"] == "agents"
    assert client.created == []


async def test_missing_image_is_rt_004():
    """이미지가 없는 것은 설정 문제 — 재시도해도 같다."""
    client = FakeDockerClient(image_error=ImageMissingError("aaestro/absent:9.9.9"))

    with pytest.raises(AaestroError) as exc_info:
        await engine(client).start(spec())

    assert exc_info.value.code == "RT_004"
    assert exc_info.value.category is ErrorCategory.RUNTIME
    assert exc_info.value.retryable is False
    assert exc_info.value.details["image"]


async def test_an_image_fetch_that_fails_for_another_reason_is_retryable():
    """#520 — daemon 단절 · 레지스트리 장애까지 재시도 불가로 올리면 재시작이 곧장 Failed 다."""
    client = FakeDockerClient(image_error=ConnectionError("daemon socket closed"))

    with pytest.raises(AaestroError) as exc_info:
        await engine(client).start(spec())

    assert exc_info.value.code == "RT_004"
    assert exc_info.value.retryable is True


async def test_create_failure_is_retryable_rt_001():
    """일시적 자원 부족일 수 있으므로 재시도 가능하다."""
    client = FakeDockerClient(create_error=RuntimeError("no space"))

    with pytest.raises(AaestroError) as exc_info:
        await engine(client).start(spec())

    assert exc_info.value.code == "RT_001"
    assert exc_info.value.retryable is True


async def test_network_failure_is_rt_001():
    client = FakeDockerClient(network_error=RuntimeError("network down"))

    with pytest.raises(AaestroError) as exc_info:
        await engine(client).start(spec())

    assert exc_info.value.code == "RT_001"


async def test_start_failure_discards_the_half_built_container():
    """반쯤 만들어진 컨테이너를 남기면 유령 컨테이너가 쌓인다."""
    client = FakeDockerClient(start_error=RuntimeError("boom"))

    with pytest.raises(AaestroError):
        await engine(client).start(spec())

    assert len(client.removed) == 1


class GatedClient(FakeDockerClient):
    """지정한 단계를 스레드 안에서 문 앞에 붙잡는다 — 취소돼도 스레드는 문이 열리면 끝까지 간다."""

    def __init__(self, step: str) -> None:
        super().__init__()
        self.step = step
        self.gate = threading.Event()
        self.entered = threading.Event()

    def _hold(self, step: str) -> None:
        if step == self.step:
            self.entered.set()
            self.gate.wait(5.0)

    def create(self, **kwargs):
        self._hold("create")
        return super().create(**kwargs)

    def start(self, container_id: str) -> None:
        self._hold("start")
        super().start(container_id)


@pytest.mark.parametrize("step", ["create", "start"])
async def test_a_cancelled_start_discards_the_container_its_thread_built(step: str):
    """#482 — 취소는 스레드를 멈추지 못한다: 끝까지 만든 컨테이너를 아무도 지우지 않았다."""
    client = GatedClient(step)
    docker = engine(client)
    starting = asyncio.create_task(docker.start(spec()))
    await until(client.entered.is_set)

    starting.cancel()
    await asyncio.sleep(0)
    assert not starting.done(), "기동이 스레드를 기다리지 않고 취소를 올렸다"
    client.gate.set()
    with pytest.raises(asyncio.CancelledError):
        await starting

    assert len(client.created) == 1
    assert client.removed == ["container-0001" + "0" * 20]


async def test_a_cancelled_start_hands_a_hung_cleanup_to_the_engine():
    """#482 — 걸린 Docker 호출을 그 자리에서 끝없이 기다리면 정지가 묶인다: 상한을 넘기면 넘긴다."""
    client = GatedClient("create")
    docker = DockerEngine(client=client, cancel_wait_s=0.01)
    starting = asyncio.create_task(docker.start(spec()))
    await until(client.entered.is_set)

    try:
        starting.cancel()
        await until(starting.done, timeout_s=1.0)
        assert starting.cancelled()
        assert docker._cleanups, "넘긴 정리를 엔진이 쥐지 않았다"
    finally:
        client.gate.set()

    await docker.settle_cleanups()
    assert client.removed == ["container-0001" + "0" * 20]
    assert not docker._cleanups


async def test_settling_stops_waiting_but_the_thread_still_removes_its_container():
    """종료는 끝없이 기다리지 않는다 — 상한을 넘긴 정리는 추적에 남기고 넘어간다.

    #843 — 스레드는 끊을 수 없다: 끊긴 기동은 스레드가 끝에서 스스로 지운다 (예전에는 남았다).
    """
    client = GatedClient("create")
    docker = DockerEngine(client=client, cancel_wait_s=0.01)
    starting = asyncio.create_task(docker.start(spec()))
    await until(client.entered.is_set)

    try:
        starting.cancel()
        await until(starting.done, timeout_s=1.0)
        await docker.settle_cleanups(timeout_s=0.01)
        assert docker._cleanups, "아직 도는 기동 스레드를 추적에서 뺐다"
        assert client.removed == []
    finally:
        client.gate.set()

    await until(lambda: not docker._cleanups)
    assert client.removed == ["container-0001" + "0" * 20]


# --- OOM 감지 -----------------------------------------------------------------


async def test_oom_kill_is_rt_003():
    """OOM 은 메모리 상한을 올리지 않으면 재시도해도 같은 결과다."""
    client = FakeDockerClient(state={"OOMKilled": True, "ExitCode": 137})
    docker = engine(client)
    handle = await docker.start(spec())

    with pytest.raises(AaestroError) as exc_info:
        await docker.check_exit(handle)

    assert exc_info.value.code == "RT_003"
    assert exc_info.value.retryable is False


async def test_sigkill_without_the_oom_flag_is_not_rt_003():
    """#493 — 137 은 SIGKILL 이면 다 나온다 (stop 유예 초과 · kill -9) — OOM 으로 보지 않는다."""
    client = FakeDockerClient(state={"OOMKilled": False, "ExitCode": 137})
    docker = engine(client)
    handle = await docker.start(spec())

    await docker.check_exit(handle)


async def test_clean_exit_is_not_an_error():
    client = FakeDockerClient(state={"OOMKilled": False, "ExitCode": 0})
    docker = engine(client)
    handle = await docker.start(spec())

    await docker.check_exit(handle)


# --- drain -------------------------------------------------------------------


async def test_drain_returns_when_work_finishes():
    docker = engine()
    handle = await docker.start(spec())
    remaining = [2, 1, 0]
    drained = []

    async def sleep(_delay: float) -> None:
        remaining.pop(0)

    await docker.drain(
        handle,
        request_drain=lambda: drained.append(True),
        inflight=lambda: remaining[0],
        sleep=sleep,
        clock=lambda: 0.0,
    )

    assert drained == [True]


async def test_drain_awaits_an_async_request():
    docker = engine()
    handle = await docker.start(spec())
    called = []

    async def request() -> None:
        called.append(True)

    await docker.drain(handle, request_drain=request, inflight=lambda: 0, clock=lambda: 0.0)

    assert called == [True]


async def test_drain_timeout_is_rt_005():
    """남은 태스크를 조용히 버리지 않는다."""
    docker = engine()
    handle = await docker.start(spec())
    ticks = iter([0.0, 10.0, 40.0, 80.0])

    async def sleep(_delay: float) -> None:
        pass

    with pytest.raises(AaestroError) as exc_info:
        await docker.drain(
            handle,
            request_drain=lambda: None,
            inflight=lambda: 1,
            timeout_s=30.0,
            sleep=sleep,
            clock=lambda: next(ticks),
        )

    assert exc_info.value.code == "RT_005"
    assert exc_info.value.details["inflight"] == 1


# --- 정지 --------------------------------------------------------------------


async def test_stop_sends_the_grace_period():
    client = FakeDockerClient()
    docker = engine(client)
    handle = await docker.start(spec())

    assert await docker.stop(handle) is True

    assert client.stopped == [(handle.container_id, 30.0)]
    assert client.removed == [handle.container_id]


async def test_stop_survives_a_failing_stop():
    """정지 실패가 정리를 막으면 유령 컨테이너가 남는다."""
    client = FakeDockerClient(stop_error=RuntimeError("already gone"))
    docker = engine(client)
    handle = await docker.start(spec())

    # 정지가 실패해도 제거가 됐으면 제거됨이다 — 호출자는 제거 결과만 본다
    assert await docker.stop(handle) is True

    assert client.removed == [handle.container_id]


async def test_stop_survives_a_failing_removal():
    client = FakeDockerClient(remove_error=RuntimeError("in use"))
    docker = engine(client)
    handle = await docker.start(spec())

    # 제거 실패는 삼키되 False 로 알린다 — 호출자가 같은 handle 로 다시 지울 수 있게 (#491)
    with structlog.testing.capture_logs() as logs:
        assert await docker.stop(handle) is False

    # 제거 실패는 WARN 만 남고 "stopped" INFO 는 남지 않는다 (#632)
    assert "agent container stopped" not in [entry["event"] for entry in logs]
    assert "container removal failed" in [entry["event"] for entry in logs]


async def test_stop_logs_the_stop_when_removal_was_not_requested():
    docker = engine(FakeDockerClient())
    handle = await docker.start(spec())

    with structlog.testing.capture_logs() as logs:
        await docker.stop(handle, remove=False)

    stopped = [entry for entry in logs if entry["event"] == "agent container stopped"]
    assert [entry["removed"] for entry in stopped] == [False]


async def test_stop_can_keep_the_container():
    client = FakeDockerClient()
    docker = engine(client)
    handle = await docker.start(spec())

    assert await docker.stop(handle, remove=False) is False

    assert client.removed == []


def test_handle_short_id_is_truncated():
    handle = ContainerHandle(
        agent="a", container_id="0123456789abcdef0123", image="i", control_port=1
    )

    assert handle.short_id == "0123456789ab"


async def test_drain_awaits_a_future_request():
    """coroutine 이 아닌 awaitable 도 기다려야 한다 — 건너뛰면 에이전트가
    아직 태스크를 받는 중인데 drain 이 진행된다."""
    docker = engine()
    handle = await docker.start(spec())
    completed = []

    def request():
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        future.set_result(None)
        completed.append(True)
        return future

    await docker.drain(handle, request_drain=request, inflight=lambda: 0, clock=lambda: 0.0)

    assert completed == [True]


async def test_removal_failure_log_carries_agent_and_image(monkeypatch):
    """제거 실패 로그에 소유자와 이미지가 없으면 사고 추적이 끊긴다 (05 필수 필드)."""
    recorded: list[dict] = []

    def capture(_event: str, **fields: object) -> None:
        recorded.append(dict(fields))

    from aaestro.runtime.docker import engine as engine_module

    monkeypatch.setattr(engine_module.log, "warning", capture)

    client = FakeDockerClient(start_error=RuntimeError("boom"), remove_error=RuntimeError("in use"))

    with pytest.raises(AaestroError):
        await engine(client).start(spec())

    assert recorded[-1]["agent"] == "test-agent"
    assert recorded[-1]["image"]
    assert recorded[-1]["container_id"]


async def test_drain_success_log_includes_the_image(monkeypatch):
    """컨테이너 조작 로그는 container_id 와 image 를 모두 실어야 한다."""
    recorded: list[dict] = []

    def capture(_event: str, **fields: object) -> None:
        recorded.append(dict(fields))

    from aaestro.runtime.docker import engine as engine_module

    monkeypatch.setattr(engine_module.log, "info", capture)

    docker = engine()
    handle = await docker.start(spec())
    recorded.clear()

    await docker.drain(handle, request_drain=lambda: None, inflight=lambda: 0, clock=lambda: 0.0)

    assert recorded[-1]["image"] == handle.image
    assert recorded[-1]["container_id"] == handle.short_id


DEFAULT_MASKED_PATHS = ["/proc/kcore", "/proc/keys", "/sys/firmware"]
DEFAULT_READONLY_PATHS = ["/proc/bus", "/proc/sys"]

GOOD_HARDENING = {
    "CapDrop": ["ALL"],
    "Init": True,
    "ReadonlyRootfs": True,
    "User": "1000:1000",
    "SecurityOpt": ["no-new-privileges:true"],  # 에이전트 기본 스펙이 싣는 HARDENED_SECURITY_OPT
    "PidsLimit": 256,
    "NanoCpus": 1_000_000_000,
    "Memory": 1024**3,
    # 에이전트 기본 스펙의 tmpfs 두 경로 — `--tmpfs` 는 `Mounts` 에 보이지 않는다.
    # 기본 스펙은 artifact 스코프 볼륨 (local rw · global ro) 도 건다 (#719)
    "Mounts": inspect_mounts(
        build_container_spec(make_manifest(), deployment=TEST_DEPLOYMENT).to_docker_kwargs()
    )["Mounts"],
    "Tmpfs": {"/tmp": "mode=1777", "/workspace": "mode=1777"},  # noqa: S108 — 컨테이너 안 경로다
}


ARTIFACT_MOUNTS = GOOD_HARDENING["Mounts"]
"""기본 스펙이 거는 artifact 스코프 볼륨 — `Mounts` 를 덮어쓰는 테스트가 함께 싣는다."""

QA_DEVICE = {"PathOnHost": "/dev/null", "PathInContainer": "/dev/qa", "CgroupPermissions": "rwm"}
# SDK `DeviceRequest(count=1, capabilities=[["gpu"]])` 가 남기는 inspect 모양 (daemon 29.1 실측)
QA_DEVICE_REQUEST = {
    "Driver": "", "Count": 1, "DeviceIDs": [], "Capabilities": [["gpu"]], "Options": {}
}  # fmt: skip


def empty_opt_expected():
    """security_opt 를 싣지 않는 스펙의 기대값 — 빈 기대값 성질을 명시적으로 검사한다."""
    return {**spec().hardening_kwargs(), "security_opt": []}


async def verify(
    hardening, *, internal: bool = False, expected=None, volumes=None, images=None
) -> None:
    client = FakeDockerClient(hardening=hardening, volumes=volumes, image_volumes=images)
    engine = DockerEngine(client=client, network="agents", internal=internal)
    wanted = spec().hardening_kwargs() if expected is None else expected
    await engine.verify_isolation("alpha", "img:1", "container-0001", wanted)


async def test_verify_isolation_accepts_a_hardened_container():
    await verify(GOOD_HARDENING)
    await verify(GOOD_HARDENING, internal=True)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("CapDrop", None),
        ("CapDrop", ["NET_RAW"]),
        ("ReadonlyRootfs", False),
        # 재부착한 컨테이너가 init 없이 떠 있으면 PID 1 이 SIGTERM 을 무시한다 (#570)
        ("Init", None),
        ("Init", False),
        ("User", ""),
        ("User", "0:0"),
    ],
)
@pytest.mark.parametrize("internal", [False, True])
async def test_verify_isolation_refuses_a_container_that_lost_its_hardening(field, value, internal):
    with pytest.raises(AaestroError) as caught:
        await verify({**GOOD_HARDENING, field: value}, internal=internal)

    assert caught.value.code == "RT_001"
    assert caught.value.retryable is False
    assert caught.value.details["fields"] == [field]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("Privileged", True),
        ("CapAdd", ["SYS_ADMIN"]),
        ("PidMode", "host"),
        ("IpcMode", "host"),
        ("UsernsMode", "host"),
        ("NetworkMode", "host"),
        ("PidMode", "container:abc123"),
        ("IpcMode", "container:abc123"),
        ("NetworkMode", "container:abc123"),
        ("UsernsMode", "container:abc123"),
        # systempaths=unconfined 는 SecurityOpt 가 아니라 여기에 드러난다 (#489 QA 실측)
        ("MaskedPaths", []),
        ("ReadonlyPaths", []),
        # 생성 인자가 걸지 않은 디바이스 — `--device /dev/null:/dev/qa` 가 재부착을 통과했다 (#510)
        ("Devices", [QA_DEVICE]),
        ("DeviceRequests", [QA_DEVICE_REQUEST]),
        ("DeviceCgroupRules", ["c 1:3 r"]),
        # `container:` 를 받지 않는 네임스페이스 — `--uts host` · `--cgroupns host` (29.1 실측)
        ("UTSMode", "host"),
        ("CgroupnsMode", "host"),
    ],
)
@pytest.mark.parametrize("internal", [False, True])
async def test_verify_isolation_refuses_settings_that_void_the_hardening(field, value, internal):
    """CapDrop 이 ALL 이어도 privileged 면 모든 capability 가 주어진다 — 부류로 거절한다."""
    with pytest.raises(AaestroError) as caught:
        await verify({**GOOD_HARDENING, field: value}, internal=internal)

    assert caught.value.details["fields"] == [field]


@pytest.mark.parametrize("empty", [None, []])
async def test_verify_isolation_accepts_a_container_without_devices(empty):
    """디바이스 없는 컨테이너를 daemon 은 `null` (SDK) 또는 `[]` (CLI) 로 보고한다 — 둘 다 통과."""
    await verify({**GOOD_HARDENING, "Devices": empty, "DeviceRequests": empty,
                  "DeviceCgroupRules": empty})  # fmt: skip


async def test_verify_isolation_reads_a_device_declared_without_a_container_path():
    """`"/dev/null"` 은 같은 경로에 건 것이다 — inspect 는 PathInContainer 를 채워 보고한다."""
    expected = {**spec().hardening_kwargs(), "devices": ["/dev/null"]}
    same_path = {**QA_DEVICE, "PathInContainer": "/dev/null"}
    await verify({**GOOD_HARDENING, "Devices": [same_path]}, expected=expected)


async def test_verify_isolation_ignores_the_order_devices_are_reported_in():
    """같은 집합이면 순서가 달라도 통과한다 — daemon 의 보고 순서는 계약이 아니다."""
    kmsg = {**QA_DEVICE, "PathOnHost": "/dev/kmsg", "PathInContainer": "/dev/kmsg"}
    expected = {**spec().hardening_kwargs(), "devices": ["/dev/null:/dev/qa", "/dev/kmsg"]}
    await verify({**GOOD_HARDENING, "Devices": [kmsg, QA_DEVICE]}, expected=expected)


@pytest.mark.parametrize("declared", ["/dev/null:/dev/qa", "/dev/null:/dev/qa:rwm"])
async def test_verify_isolation_follows_devices_the_spec_declares(declared):
    """기대값은 생성 인자다 — 생성 인자가 건 디바이스는 통과하고, 더하거나 빠진 것은 걸린다."""
    expected = {**spec().hardening_kwargs(), "devices": [declared]}
    await verify({**GOOD_HARDENING, "Devices": [QA_DEVICE]}, expected=expected)

    other = {**QA_DEVICE, "PathOnHost": "/dev/kmsg"}
    for found in ([QA_DEVICE, other], [], [{**QA_DEVICE, "CgroupPermissions": "r"}]):
        with pytest.raises(AaestroError) as caught:
            await verify({**GOOD_HARDENING, "Devices": found}, expected=expected)
        assert caught.value.details["fields"] == ["Devices"]


async def test_verify_isolation_accepts_the_values_docker_reports_for_a_plain_container():
    await verify(
        {
            **GOOD_HARDENING,
            "Privileged": False,
            "CapAdd": None,
            "PidMode": "",
            "IpcMode": "private",
            "UsernsMode": "",
            "NetworkMode": "agents",
            "UTSMode": "",
            "CgroupnsMode": "private",
            "MaskedPaths": DEFAULT_MASKED_PATHS,
            "ReadonlyPaths": DEFAULT_READONLY_PATHS,
        }
    )


@pytest.mark.parametrize("security_opt", [None, [], ["seccomp=unconfined"]])
async def test_verify_isolation_refuses_a_container_missing_a_security_opt_the_spec_now_sets(
    security_opt,
):
    """에이전트 기본 스펙이 싣는 no-new-privileges 가 빠진 컨테이너는 거절된다."""
    with pytest.raises(AaestroError) as caught:
        await verify({**GOOD_HARDENING, "SecurityOpt": security_opt})

    assert caught.value.details["fields"] == ["SecurityOpt"]
    # 그 값을 실은 정상 컨테이너는 붙는다
    await verify({**GOOD_HARDENING, "SecurityOpt": ["no-new-privileges:true"]})


async def test_verify_isolation_refuses_default_no_new_privileges_overridden_to_false():
    with pytest.raises(AaestroError) as caught:
        await verify({**GOOD_HARDENING, "SecurityOpt": ["no-new-privileges:false"]})

    assert caught.value.details["fields"] == ["SecurityOpt"]


@pytest.mark.parametrize("security_opt", [None, []])
async def test_verify_isolation_accepts_no_security_opt_while_the_spec_sets_none(security_opt):
    await verify({**GOOD_HARDENING, "SecurityOpt": security_opt}, expected=empty_opt_expected())


@pytest.mark.parametrize(
    "security_opt",
    [
        ["no-new-privileges:true"],  # 기대 () 에 더해진 항목 — 기대 밖 키
        ["seccomp=unconfined"],
        ['seccomp={"defaultAction":"SCMP_ACT_ALLOW"}'],  # 허용 정책 프로필 — unconfined 가 아니다
        ["apparmor=unconfined"],
        ["label=disable"],
    ],
)
async def test_verify_isolation_refuses_a_security_opt_the_spec_did_not_set(security_opt):
    with pytest.raises(AaestroError) as caught:
        await verify({**GOOD_HARDENING, "SecurityOpt": security_opt}, expected=empty_opt_expected())

    assert caught.value.details["fields"] == ["SecurityOpt"]


SIDECAR_OPTS = ["no-new-privileges:true"]


@pytest.mark.parametrize(
    "security_opt",
    [
        ["no-new-privileges:true", "no-new-privileges:false"],  # Docker 는 마지막 값을 쓴다
        ["no-new-privileges:true", "seccomp=unconfined"],
        ["no-new-privileges:true", 'seccomp={"defaultAction":"SCMP_ACT_ALLOW"}'],
        ["no-new-privileges:false"],
        [],
    ],
)
async def test_verify_isolation_refuses_a_security_opt_whose_effective_value_differs(
    security_opt,
):
    expected = {**spec().hardening_kwargs(), "security_opt": SIDECAR_OPTS}
    with pytest.raises(AaestroError) as caught:
        await verify({**GOOD_HARDENING, "SecurityOpt": security_opt}, expected=expected)

    assert caught.value.details["fields"] == ["SecurityOpt"]


@pytest.mark.parametrize(
    "security_opt",
    [
        ["no-new-privileges:true"],
        ["no-new-privileges=true"],  # 구분자 표기만 다르다
        ["no-new-privileges:false", "no-new-privileges:true"],  # 마지막 값이 기대와 같다
    ],
)
async def test_verify_isolation_accepts_the_same_effective_security_opt(security_opt):
    expected = {**spec().hardening_kwargs(), "security_opt": SIDECAR_OPTS}
    await verify({**GOOD_HARDENING, "SecurityOpt": security_opt}, expected=expected)


async def test_verify_isolation_accepts_security_opts_in_any_order():
    opts = ["no-new-privileges:true", "apparmor=docker-default"]
    expected = {**spec().hardening_kwargs(), "security_opt": opts}
    await verify({**GOOD_HARDENING, "SecurityOpt": list(reversed(opts))}, expected=expected)


@pytest.mark.parametrize("pids_limit", [None, 0, -1, 4096])
async def test_verify_isolation_refuses_a_container_that_lost_its_pid_limit(pids_limit):
    """PID limit 이 빠지거나 바뀐 컨테이너는 fork bomb 방어를 잃은 것이다 (02 Resources)."""
    with pytest.raises(AaestroError) as caught:
        await verify({**GOOD_HARDENING, "PidsLimit": pids_limit})

    assert caught.value.code == "RT_001"
    assert caught.value.details["fields"] == ["PidsLimit"]


# --- 마운트 대조 (#488) ---------------------------------------------------------

DECLARATION_DIR = "/srv/aaestro/agents/alpha"
MODULES_DIR = "/srv/aaestro/modules/skillsets"


def mounted_spec():
    """runtime 이 거는 읽기 전용 선언 마운트 둘과 쓰기 가능한 이름 있는 볼륨 하나를 가진 스펙."""
    return build_container_spec(
        make_manifest(),
        mounts=[
            {"name": DECLARATION_DIR, "mount_path": "/etc/aaestro", "read_only": True},
            {"name": MODULES_DIR, "mount_path": "/opt/modules/skillsets", "read_only": True},
            {"name": "alpha-cache", "mount_path": "/cache", "read_only": False},
        ],
        deployment=TEST_DEPLOYMENT,
    )


def mounted_found(**overrides):
    """그 스펙으로 만든 정상 컨테이너의 inspect 값."""
    built = mounted_spec()
    return {**GOOD_HARDENING, **inspect_mounts(built.to_docker_kwargs()), **overrides}


def bind(source, destination, *, rw=True):
    return {"Type": "bind", "Source": source, "Destination": destination, "RW": rw}


async def test_verify_isolation_accepts_the_mounts_its_spec_declared():
    found = mounted_found()
    await verify(found, expected=mounted_spec().hardening_kwargs())
    # 순서는 뜻이 없다
    reordered = {**found, "Mounts": list(reversed(found["Mounts"]))}
    await verify(reordered, expected=mounted_spec().hardening_kwargs())


def _declared():
    return mounted_found()["Mounts"]


@pytest.mark.parametrize(
    ("label", "mounts"),
    [
        ("docker socket", [*_declared(), bind("/var/run/docker.sock", "/var/run/docker.sock")]),
        ("host path", [*_declared(), bind("/home/someone", "/data", rw=False)]),
        ("shared named volume", [*_declared(), {"Type": "volume", "Name": "beta-cache",
                                                "Destination": "/beta", "RW": True}]),
        ("declaration made writable", [{**_declared()[0], "RW": True}, *_declared()[1:]]),
        ("declaration from another host path", [{**_declared()[0], "Source": "/"},
                                                *_declared()[1:]]),
        ("volume swapped for another agent's", [*_declared()[:2], {**_declared()[2],
                                                                    "Name": "beta-cache"}]),
        ("declared mount missing", _declared()[1:]),
        ("no mounts reported", None),
    ],
)  # fmt: skip
async def test_verify_isolation_refuses_mounts_its_spec_did_not_declare(label, mounts):
    with pytest.raises(AaestroError) as caught:
        await verify(mounted_found(Mounts=mounts), expected=mounted_spec().hardening_kwargs())

    assert caught.value.code == "RT_001", label
    assert caught.value.retryable is False
    assert caught.value.details["fields"] == ["Mounts"]
    # 사유에는 필드 이름만 — 호스트 경로를 싣지 않는다
    assert "/var/run" not in str(caught.value) + str(caught.value.details)
    assert "/home" not in str(caught.value) + str(caught.value.details)


def volume_spec():
    """매니페스트가 `work` 볼륨을 선언한 에이전트 `alpha` 의 스펙."""
    manifest = make_manifest(
        metadata={"name": "alpha"},
        spec={"runtime": {"volumes": [{"name": "work", "mount_path": "/data"}]}},
    )
    return build_container_spec(manifest, deployment=TEST_DEPLOYMENT)


async def test_verify_isolation_accepts_the_agent_namespaced_volume():
    built = volume_spec()
    found = {**GOOD_HARDENING, **inspect_mounts(built.to_docker_kwargs())}

    await verify(found, expected=built.hardening_kwargs())


async def test_verify_isolation_refuses_a_container_on_the_old_unprefixed_volume():
    """접두사 없는 옛 이름 (`work`) 으로 마운트된 기존 컨테이너는 재부착 대조에서 걸린다 (#513)."""
    built = volume_spec()
    old = {**built.to_docker_kwargs(), "volumes": {"work": {"bind": "/data", "mode": "rw"}}}

    with pytest.raises(AaestroError) as caught:
        await verify({**GOOD_HARDENING, **inspect_mounts(old)}, expected=built.hardening_kwargs())

    assert caught.value.details["fields"] == ["Mounts"]


@pytest.mark.parametrize(
    ("label", "tmpfs", "extra"),
    [
        ("tmpfs dropped", {"/tmp": "mode=1777"}, []),  # noqa: S108 — 컨테이너 안 경로다
        ("no tmpfs reported", None, []),
        ("extra --tmpfs", {**GOOD_HARDENING["Tmpfs"], "/app": ""}, []),
        ("extra --mount type=tmpfs", GOOD_HARDENING["Tmpfs"],
         [{"Type": "tmpfs", "Source": "", "Destination": "/app", "RW": True}]),
    ],
)  # fmt: skip
async def test_verify_isolation_refuses_tmpfs_its_spec_did_not_declare(label, tmpfs, extra):
    with pytest.raises(AaestroError) as caught:
        await verify({**GOOD_HARDENING, "Tmpfs": tmpfs, "Mounts": [*ARTIFACT_MOUNTS, *extra]})

    assert caught.value.details["fields"] == ["Tmpfs"], label


async def test_verify_isolation_accepts_a_tmpfs_reported_through_mounts():
    """`--mount type=tmpfs` 로 건 같은 경로는 `Mounts` 쪽에 보인다 — 같은 tmpfs 집합이다."""
    found = {
        **GOOD_HARDENING,
        "Tmpfs": {"/tmp": "mode=1777"},  # noqa: S108 — 컨테이너 안 경로다
        "Mounts": [
            *ARTIFACT_MOUNTS,
            {"Type": "tmpfs", "Source": "", "Destination": "/workspace", "RW": True},
        ],
    }
    await verify(found)


ANONYMOUS = "a" * 64


def anonymous(destination, name=ANONYMOUS):
    return {"Type": "volume", "Name": name, "Destination": destination, "RW": True}


IMAGE_ID = "sha256:" + "b" * 64
DATA_IMAGE = {IMAGE_ID: {"/data"}}
"""`VOLUME ["/data"]` 를 선언한 이미지 — 컨테이너 inspect 의 `Image` 가 이 id 를 가리킨다."""


def from_image(**found):
    mounts = [*ARTIFACT_MOUNTS, *found.pop("Mounts", ())]
    return {**GOOD_HARDENING, "Image": IMAGE_ID, **found, "Mounts": mounts}


async def test_verify_isolation_accepts_an_anonymous_volume_the_image_declared():
    """이미지의 `VOLUME ["/data"]` 에 Docker 가 만든 익명 볼륨은 생성 인자 밖이어도 정상이다."""
    await verify(from_image(Mounts=[anonymous("/data")]), images=DATA_IMAGE)


@pytest.mark.parametrize(
    ("label", "found", "volumes", "images"),
    [
        ("outside the image volumes", from_image(Mounts=[anonymous("/other")]), None, DATA_IMAGE),
        ("image declares no volumes", from_image(Mounts=[anonymous("/data")]), None, None),
        ("no image reported", {**from_image(Mounts=[anonymous("/data")]), "Image": ""}, None,
         DATA_IMAGE),
        ("named volume at an image volume path",
         from_image(Mounts=[anonymous("/data", "beta-cache")]), None, DATA_IMAGE),
        ("anonymous volume opened onto the host", from_image(Mounts=[anonymous("/data")]),
         {ANONYMOUS: {"Driver": "local", "Options": {"type": "none", "device": "/",
                                                     "o": "bind"}}}, DATA_IMAGE),
        # 확인하지 못한 이미지는 VOLUME 예외를 닫는다 — 이미지 VOLUME 익명 볼륨도 거절된다
        ("image inspect failed", from_image(Mounts=[anonymous("/data")]), None,
         {IMAGE_ID: RuntimeError("image gone")}),
    ],
)  # fmt: skip
async def test_verify_isolation_refuses_volumes_the_image_did_not_declare(
    label, found, volumes, images
):
    with pytest.raises(AaestroError) as caught:
        await verify(found, volumes=volumes, images=images)

    assert caught.value.details["fields"] == ["Mounts"], label


async def test_verify_isolation_refuses_an_anonymous_volume_the_caller_added():
    """생성 때 넘긴 `-v /extra` 도 컨테이너 `Config.Volumes` 에 복사된다 — 허용 근거는 이미지다.

    일반 local 옵션의 64-hex 익명 볼륨이라 이름 · 드라이버로는 이미지 VOLUME 과 구분되지 않는다.
    """
    found = from_image(
        Volumes={"/data": {}, "/extra": {}},  # 컨테이너 Config.Volumes — 대조가 읽지 않는다
        Mounts=[anonymous("/data"), anonymous("/extra", "c" * 64)],
    )
    with pytest.raises(AaestroError) as caught:
        await verify(found, images=DATA_IMAGE)

    assert caught.value.details["fields"] == ["Mounts"]


@pytest.mark.parametrize(
    "volume",
    [
        {"Driver": "local", "Options": {"type": "none", "device": "/", "o": "bind"}},
        {"Driver": "local", "Options": {"device": "/home"}},
        {"Driver": "local", "Options": {"o": "ro,rbind"}},
        {"Driver": "local", "Options": {"o": "bind"}},
        {"Driver": "rexray", "Options": {}},
        RuntimeError("volume inspect failed"),  # 확인하지 못한 볼륨은 통과시키지 않는다
    ],
)
async def test_verify_isolation_refuses_a_declared_volume_that_opens_the_host(volume):
    """같은 이름이어도 bind 옵션으로 다시 만든 볼륨은 호스트 경로를 연다 (#488 QA 실측)."""
    with pytest.raises(AaestroError) as caught:
        await verify(
            mounted_found(), expected=mounted_spec().hardening_kwargs(),
            volumes={"alpha-cache": volume},
        )  # fmt: skip

    assert caught.value.details["fields"] == ["Mounts"]
    assert "/home" not in str(caught.value) + str(caught.value.details)


async def test_a_failed_volume_inspect_is_logged_with_the_agent(monkeypatch):
    """확인하지 못한 볼륨의 WARN 에 runtime 필수 필드 `agent` 가 실린다 (05) — 값은 싣지 않는다."""
    import structlog.testing

    from aaestro.runtime.docker import engine as engine_module

    # 앞선 테스트가 모듈 로거를 굳혀 두면 capture_logs 가 보지 못한다
    monkeypatch.setattr(engine_module, "log", structlog.get_logger("test"))
    with structlog.testing.capture_logs() as logs, pytest.raises(AaestroError):
        await verify(
            mounted_found(),
            expected=mounted_spec().hardening_kwargs(),
            volumes={"alpha-cache": RuntimeError("/home/secret")},
        )

    [warning] = [entry for entry in logs if entry["event"] == "volume inspect failed"]
    assert warning["agent"] == "alpha"
    assert warning["log_level"] == "warning"
    assert "/home/secret" not in str(warning)


@pytest.mark.parametrize(
    "volume",
    [{"Driver": "local", "Options": None}, {"Driver": "local", "Options": {"o": "size=1g"}}],
)
async def test_verify_isolation_accepts_a_plain_local_volume(volume):
    await verify(
        mounted_found(), expected=mounted_spec().hardening_kwargs(),
        volumes={"alpha-cache": volume},
    )  # fmt: skip


async def test_verify_isolation_compares_normalized_paths():
    """Docker 는 `/cache/` · `/opt//x` 를 정규화해 보고한다 — 선언의 표기 차이로 거절하지 않는다."""
    declared = build_container_spec(
        make_manifest(),
        mounts=[
            {"name": f"{DECLARATION_DIR}/", "mount_path": "/etc//aaestro/", "read_only": True},
            {"name": "alpha-cache", "mount_path": "//cache/", "read_only": False},
        ],
        deployment=TEST_DEPLOYMENT,
    )
    reported = build_container_spec(
        make_manifest(),
        mounts=[
            {"name": DECLARATION_DIR, "mount_path": "/etc/aaestro", "read_only": True},
            {"name": "alpha-cache", "mount_path": "/cache", "read_only": False},
        ],
        deployment=TEST_DEPLOYMENT,
    )
    expected = {**declared.hardening_kwargs(), "tmpfs": {"/tmp/": "", "//workspace": ""}}  # noqa: S108
    found = {**GOOD_HARDENING, **inspect_mounts(reported.to_docker_kwargs())}

    await verify(found, expected=expected)


def inspect_shape(kwargs):
    """생성 인자를 `docker inspect` 가 보고하는 모양으로 — 정상 컨테이너가 이렇게 보인다."""
    found = inspect_mounts(kwargs)
    # 이름 있는 볼륨은 `inspect_hardening` 이 붙인 볼륨 inspect 값을 통과해야 한다 (`_plain_volume`)
    found["Mounts"] = [
        {**m, "Volume": {"Driver": "local", "Options": {}}} if m["Type"] == "volume" else m
        for m in found["Mounts"]
    ]
    return {
        "CapDrop": kwargs["cap_drop"],
        "ReadonlyRootfs": kwargs["read_only"],
        "Init": kwargs.get("init"),
        "User": kwargs["user"],
        "SecurityOpt": kwargs.get("security_opt"),
        "PidsLimit": kwargs["pids_limit"],
        "NanoCpus": kwargs.get("nano_cpus", 1_000_000_000),
        "Memory": kwargs.get("mem_limit", 1024**3),
        "MaskedPaths": DEFAULT_MASKED_PATHS,
        "ReadonlyPaths": DEFAULT_READONLY_PATHS,
        **found,
    }


HARDENING_KEYS = (
    "pids_limit", "user", "read_only", "cap_drop", "security_opt", "cgroupns", "init", "tmpfs",
    "volumes",
)  # fmt: skip


@pytest.mark.parametrize("filled", [(), ("no-new-privileges:true",)])
def test_the_start_kwargs_carry_exactly_the_spec_hardening(monkeypatch, filled):
    """기대값은 기동 kwargs 의 사본이 아니라 그 출처다 — 둘이 갈라지지 않는다."""
    from aaestro.runtime import spec as spec_module
    from aaestro.runtime.docker.engine import hardening_gaps

    monkeypatch.setattr(spec_module, "HARDENED_SECURITY_OPT", filled)
    built = spec()
    kwargs = built.to_docker_kwargs()

    assert {key: kwargs[key] for key in HARDENING_KEYS} == built.hardening_kwargs()
    assert hardening_gaps(inspect_shape(kwargs), built.hardening_kwargs()) == []
    assert kwargs["security_opt"] == list(filled)


def test_a_non_default_pid_limit_spec_still_reattaches_its_own_container():
    """스펙의 PID limit 이 기본값이 아니어도 자기 kwargs 로 만든 컨테이너는 통과한다."""
    import dataclasses

    from aaestro.runtime.docker.engine import hardening_gaps

    custom = dataclasses.replace(spec(), pids_limit=128)
    kwargs = custom.to_docker_kwargs()

    assert kwargs["pids_limit"] == 128
    assert hardening_gaps(inspect_shape(kwargs), custom.hardening_kwargs()) == []
    assert hardening_gaps(inspect_shape(kwargs), spec().hardening_kwargs()) == ["PidsLimit"]


@pytest.mark.parametrize("filled", [(), ("no-new-privileges:true",)])
def test_a_container_built_from_the_sidecar_kwargs_has_no_hardening_gaps(monkeypatch, filled):
    from aaestro.runtime import spec as spec_module
    from aaestro.runtime.docker.engine import hardening_gaps
    from aaestro.runtime.sidecars import sidecar_kwargs
    from tests.unit.runtime.test_sidecars import SEARCH, with_servers

    monkeypatch.setattr(spec_module, "HARDENED_SECURITY_OPT", filled)
    manifest = with_servers(SEARCH)
    kwargs = sidecar_kwargs("dep-1", "researcher", manifest.spec.mcp.servers[0], {}, "net")

    assert hardening_gaps(inspect_shape(kwargs), kwargs) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("SecurityOpt", ["no-new-privileges:true", "no-new-privileges:false"]),
        ("SecurityOpt", ["no-new-privileges:true", "seccomp=unconfined"]),
        ("PidsLimit", None),
        ("MaskedPaths", []),
        ("Mounts", [bind("/var/run/docker.sock", "/var/run/docker.sock")]),
        ("Mounts", [bind("/", "/host", rw=False)]),
        ("Tmpfs", {}),
    ],
)
async def test_sidecar_reattach_replaces_a_weakened_sidecar(field, value):
    """사이드카 재부착(`McpSidecars._sound`)도 같은 대조를 거친다 — 배선까지 본다."""
    from aaestro.runtime.sidecars import McpSidecars
    from tests.unit.runtime.test_sidecars import DEPLOYMENT, SEARCH, with_servers

    docker = FakeDockerClient()
    sidecars = McpSidecars(docker)
    manifest = with_servers(SEARCH)
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT)
    first = docker.find(f"aaestro-{DEPLOYMENT}-researcher--mcp-search")
    sound = {**inspect_shape(docker.created[-1]), "NetworkMode": None}

    docker.hardening_by_id[first] = sound
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)
    assert (
        docker.find(f"aaestro-{DEPLOYMENT}-researcher--mcp-search") == first
    )  # 정상이면 그대로 붙는다

    # 약해진 것은 기존 사이드카뿐이다 — 새로 세운 것은 스펙대로 걸린다 (기동 대조, #501)
    docker.hardening_by_id[first] = {**sound, field: value}
    await sidecars.start(manifest, {}, deployment=DEPLOYMENT, reuse=True)
    assert first in docker.removed


async def test_stop_removes_the_anonymous_volumes_but_not_a_tmpfs_covered_path():
    """익명 볼륨이 컨테이너와 함께 지워진다 — tmpfs 가 덮은 경로는 볼륨이 아니다 (#511)."""
    image = spec().image
    client = FakeDockerClient(image_volumes={image: {"/data", "/tmp"}})  # noqa: S108
    docker = engine(client)
    handle = await docker.start(spec())
    assert client.anonymous_volumes[handle.container_id] == {"/data"}
    # 익명 볼륨이 Mounts 에 실제로 보이고, 기동 경화 대조가 `_image_volume` 예외로 통과시킨다
    mounts = client.hardening_of(handle.container_id)["Mounts"]
    anonymous_mounts = [m for m in mounts if len(m["Name"]) == 64]
    assert [m["Destination"] for m in anonymous_mounts] == ["/data"]

    await docker.stop(handle)

    assert client.anonymous_volumes[handle.container_id] == set()


async def test_start_does_not_add_an_anonymous_volume_where_a_named_volume_is_mounted():
    """이름 있는 볼륨이 덮은 이미지 VOLUME 경로에는 익명 볼륨이 생기지 않는다 (#511)."""
    base = spec()
    declared = replace(
        base,
        volumes=({"name": "aaestro-alpha.work", "mount_path": "/data", "read_only": False},),
    )
    client = FakeDockerClient(image_volumes={base.image: {"/data"}})
    docker = engine(client)
    handle = await docker.start(declared)

    assert client.anonymous_volumes[handle.container_id] == set()
    mounts = client.hardening_of(handle.container_id)["Mounts"]
    assert [(m["Name"], m["Destination"]) for m in mounts] == [("aaestro-alpha.work", "/data")]

    await docker.stop(handle)

    # 이름 있는 볼륨은 컨테이너와 함께 지워지지 않는다 (실 daemon 확인은 통합 계약 테스트)
    assert client.removed == [handle.container_id]
    assert client.named_volumes == {"aaestro-alpha.work"}


# --- 기동 직후 경화 대조 (#501) --------------------------------------------------

SOCKET_BIND = bind("/var/run/docker.sock", "/var/run/docker.sock")


@pytest.mark.parametrize(
    ("label", "found", "field"),
    [
        ("pid limit dropped by the daemon", {**GOOD_HARDENING, "PidsLimit": None}, "PidsLimit"),
        ("unexpected security_opt", {**GOOD_HARDENING,
                                     "SecurityOpt": ["no-new-privileges:true",
                                                     "seccomp=unconfined"]}, "SecurityOpt"),
        ("undeclared bind", {**GOOD_HARDENING, "Mounts": [SOCKET_BIND]}, "Mounts"),
    ],
)  # fmt: skip
async def test_start_hardening_mismatch_raises_rt_001_and_leaves_no_container(label, found, field):
    client = FakeDockerClient(hardening=found)

    with pytest.raises(AaestroError) as caught:
        await engine(client).start(spec())

    assert caught.value.code == "RT_001", label
    assert caught.value.retryable is False
    assert caught.value.details["kind"] == "hardening"
    assert caught.value.details["fields"] == [field]
    # 사유에는 필드 이름만 — 값을 싣지 않는다
    assert "/var/run" not in str(caught.value) + str(caught.value.details)
    assert "unconfined" not in str(caught.value) + str(caught.value.details)
    # 어긋난 컨테이너는 띄우지 않고 지운다
    assert client.started == []
    assert client.removed == [f"container-{1:04d}" + "0" * 20]


async def test_start_hardening_mismatch_is_raised_even_if_the_discard_fails():
    """정리 실패가 원래 오류를 가리지 않는다 — 제거 실패는 로그로 남는다."""
    client = FakeDockerClient(
        hardening={**GOOD_HARDENING, "PidsLimit": None}, remove_error=RuntimeError("busy")
    )

    with pytest.raises(AaestroError) as caught:
        await engine(client).start(spec())

    assert caught.value.details["fields"] == ["PidsLimit"]


async def test_start_accepts_a_container_hardened_as_specified():
    client = FakeDockerClient(hardening=GOOD_HARDENING)

    handle = await engine(client).start(spec())

    assert client.started == [handle.container_id]
    assert client.removed == []


PARITY_CASES = [
    GOOD_HARDENING,
    {**GOOD_HARDENING, "PidsLimit": None},
    {**GOOD_HARDENING, "PidsLimit": 0},
    {**GOOD_HARDENING, "SecurityOpt": None},
    {**GOOD_HARDENING, "SecurityOpt": ["no-new-privileges:false"]},
    {**GOOD_HARDENING, "SecurityOpt": ["no-new-privileges=true"]},
    {**GOOD_HARDENING, "SecurityOpt": ["no-new-privileges:true", "apparmor=unconfined"]},
    {**GOOD_HARDENING, "CapDrop": None},
    {**GOOD_HARDENING, "ReadonlyRootfs": False},
    {**GOOD_HARDENING, "User": "0:0"},
    {**GOOD_HARDENING, "Privileged": True},
    {**GOOD_HARDENING, "CapAdd": ["SYS_ADMIN"]},
    {**GOOD_HARDENING, "PidMode": "host"},
    {**GOOD_HARDENING, "NetworkMode": "container:abc123"},
    {**GOOD_HARDENING, "MaskedPaths": []},
    {**GOOD_HARDENING, "Mounts": [SOCKET_BIND]},
    {**GOOD_HARDENING, "Mounts": None, "Tmpfs": None},
    {**GOOD_HARDENING, "Tmpfs": {"/tmp": "mode=1777"}},  # noqa: S108 — 컨테이너 안 경로다
    {**GOOD_HARDENING, "PidsLimit": None, "Privileged": True, "Mounts": [SOCKET_BIND]},
]


async def _fields(call) -> list[str]:
    try:
        await call
    except AaestroError as err:
        return list(err.details["fields"])
    return []


@pytest.mark.parametrize("found", PARITY_CASES)
async def test_start_and_reattach_reach_the_same_verdict(found):
    """두 시점이 같은 함수 · 같은 기대값으로 판정한다 — 기준이 갈라지면 여기서 드러난다."""
    reattached = FakeDockerClient(hardening=found)
    started = FakeDockerClient(hardening=found)
    built = spec()

    at_reattach = await _fields(
        engine(reattached).verify_isolation(
            "test-agent", built.image, "container-0001", built.hardening_kwargs()
        )
    )
    at_start = await _fields(engine(started).start(built))

    assert at_start == at_reattach
    assert (started.started == []) == bool(at_reattach)


def _failing_lookups():
    """기동 직후 대조의 조회 하나가 일시 실패하는 대역들 — (이름, 클라이언트, 스펙)."""
    built = mounted_spec()
    return [
        ("container inspect", FakeDockerClient(hardening_error=ConnectionError("eof")), built),
        ("volume inspect",
         FakeDockerClient(volumes={"alpha-cache": ConnectionError("eof")}), built),
        ("image inspect",
         FakeDockerClient(image_volumes={built.image: ConnectionError("eof")}), built),
    ]  # fmt: skip


@pytest.mark.parametrize("case", range(3), ids=["container", "volume", "image"])
async def test_start_lookup_failure_is_a_retryable_start_failure_not_a_mismatch(case):
    """조회하지 못한 것은 불일치가 아니다 — 일시 실패를 영구 RT_001 로 오분류하지 않는다."""
    label, client, built = _failing_lookups()[case]

    with pytest.raises(AaestroError) as caught:
        await engine(client).start(built)

    assert caught.value.code == "RT_001", label
    assert caught.value.retryable is True
    assert caught.value.details.get("kind") is None
    assert caught.value.details["reason"] == "ConnectionError"
    assert client.started == []
    assert client.removed == [f"container-{1:04d}" + "0" * 20]


async def test_reattach_still_refuses_a_volume_it_could_not_inspect():
    """재부착은 확인하지 못한 볼륨을 닫는 쪽으로 읽는다 — 기동 쪽 분류가 이것을 바꾸지 않는다."""
    with pytest.raises(AaestroError) as caught:
        await verify(
            mounted_found(),
            expected=mounted_spec().hardening_kwargs(),
            volumes={"alpha-cache": ConnectionError("eof")},
        )

    assert caught.value.details["fields"] == ["Mounts"]
    assert caught.value.retryable is False


MALFORMED_INSPECT = [
    {**GOOD_HARDENING, "Mounts": ["/var/run/docker.sock"]},  # 원소가 dict 가 아님 — 조회 단계
    {**GOOD_HARDENING, "CapDrop": 5},  # 판정 단계 (`hardening_gaps`) 에서 TypeError
]


@pytest.mark.parametrize("found", MALFORMED_INSPECT, ids=["mounts", "capdrop"])
async def test_start_malformed_inspect_is_a_retryable_failure_and_leaves_no_container(found):
    """정리는 예외 종류에 의존하지 않는다 — 어떤 대조 예외든 지우고 분류해서 올린다."""
    client = FakeDockerClient(hardening=found)

    with pytest.raises(AaestroError) as caught:
        await engine(client).start(spec())

    assert caught.value.code == "RT_001"
    assert caught.value.retryable is True
    assert caught.value.details.get("kind") is None
    assert caught.value.__cause__ is not None
    assert "/var/run" not in str(caught.value) + str(caught.value.details)
    assert client.started == []
    assert client.removed == [f"container-{1:04d}" + "0" * 20]


# --- OCI runtime 대조 (#527) ---


@pytest.mark.parametrize(
    ("found", "gaps"),
    [("runsc", ["Runtime"]), ("runc", []), (None, [])],  # None 은 보고하지 않는 옛 daemon
)
def test_hardening_gaps_compares_the_runtime_with_the_recorded_default(found, gaps):
    from aaestro.runtime.docker.engine import hardening_gaps

    expected = {**spec().hardening_kwargs(), "runtime": "runc"}

    assert hardening_gaps({**inspect_shape(expected), "Runtime": found}, expected) == gaps


def test_hardening_gaps_skips_the_runtime_when_no_default_was_recorded():
    from aaestro.runtime.docker.engine import hardening_gaps

    expected = spec().hardening_kwargs()

    assert hardening_gaps({**inspect_shape(expected), "Runtime": "runsc"}, expected) == []


async def test_start_names_the_default_runtime_and_reattach_refuses_another():
    client = FakeDockerClient(default_runtime="runsc")
    engine = DockerEngine(client=client, network="agents")

    await engine.start(spec())

    assert client.created[0]["runtime"] == "runsc"
    await engine.verify_isolation(
        "alpha", "img:1", "container-0001" + "0" * 20, spec().hardening_kwargs()
    )
    client.hardening_by_id["container-0001" + "0" * 20] = {**GOOD_HARDENING, "Runtime": "runc"}
    with pytest.raises(AaestroError) as caught:
        await engine.verify_isolation(
            "alpha", "img:1", "container-0001" + "0" * 20, spec().hardening_kwargs()
        )
    assert caught.value.details["fields"] == ["Runtime"]


async def test_start_leaves_the_runtime_unset_when_the_default_is_unknown():
    client = FakeDockerClient(default_runtime=None)

    await DockerEngine(client=client, network="agents").start(spec())

    assert "runtime" not in client.created[0]


def _sdk_with(monkeypatch, outcomes):
    """info() 가 차례로 돌려주거나 던질 값 — 호출 횟수는 `calls` 로 센다."""
    from aaestro.runtime.docker import client as client_module

    class Handle:
        calls = 0

        def info(self):
            Handle.calls += 1
            outcome = outcomes[min(Handle.calls, len(outcomes)) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    monkeypatch.setattr(client_module, "_log", structlog.get_logger("test"))
    return client_module.SdkDockerClient(Handle()), Handle


def test_the_sdk_client_retries_after_a_failure_and_warns_once(monkeypatch):
    sdk, handle = _sdk_with(
        monkeypatch, [OSError("gone"), OSError("gone"), {"DefaultRuntime": "runsc"}]
    )
    with structlog.testing.capture_logs() as logs:
        assert sdk.default_runtime() is None
        assert sdk.default_runtime() is None
        assert sdk.default_runtime() == "runsc"
        assert sdk.default_runtime() == "runsc"

    assert handle.calls == 3  # 성공한 값은 캐시된다
    assert [entry["log_level"] for entry in logs] == ["warning"]
    assert logs[0]["error"] == "OSError"


def test_the_sdk_client_caches_an_empty_default_runtime(monkeypatch):
    sdk, handle = _sdk_with(monkeypatch, [{"DefaultRuntime": ""}])
    with structlog.testing.capture_logs() as logs:
        assert sdk.default_runtime() is None
        assert sdk.default_runtime() is None

    assert handle.calls == 1
    assert [entry["log_level"] for entry in logs] == ["warning"]


def test_the_sdk_client_reads_default_runtime_from_docker_info():
    from aaestro.runtime.docker.client import SdkDockerClient

    class Handle:
        def info(self):
            return {"DefaultRuntime": "runsc"}

    assert SdkDockerClient(Handle()).default_runtime() == "runsc"


async def test_start_refuses_a_container_the_daemon_created_under_another_runtime():
    """생성 직후 대조가 기대 runtime 을 쥐고 있다 — 빼면 daemon 이 바꾼 runtime 이 통과한다."""
    client = FakeDockerClient(
        default_runtime="runsc", hardening={**GOOD_HARDENING, "Runtime": "runc"}
    )

    with pytest.raises(AaestroError) as caught:
        await engine(client).start(spec())

    assert caught.value.code == "RT_001"
    assert caught.value.retryable is False
    assert caught.value.details["fields"] == ["Runtime"]
    assert client.started == []


async def test_start_checks_the_runtime_it_created_with_even_if_the_lookup_recovers():
    """첫 조회가 실패해 runtime 없이 만든 컨테이너를, 회복된 두 번째 조회로 대조해 지우지 않는다."""

    class Recovering(FakeDockerClient):
        calls = 0

        def default_runtime(self):
            Recovering.calls += 1
            return None if Recovering.calls == 1 else "runsc"

    client = Recovering(hardening={**GOOD_HARDENING, "Runtime": "runc"})

    await engine(client).start(spec())

    assert "runtime" not in client.created[0]
    assert client.started


def test_concurrent_default_runtime_reads_agree_and_stay_put(monkeypatch):
    import threading

    from aaestro.runtime.docker import client as client_module

    first_in, release = threading.Event(), threading.Event()
    answers = iter(["runsc", "runc"])

    class Handle:
        def info(self):
            answer = next(answers)
            if answer == "runsc":
                first_in.set()
                release.wait(5)
            return {"DefaultRuntime": answer}

    sdk = client_module.SdkDockerClient(Handle())
    results: list[str | None] = []
    slow = threading.Thread(target=lambda: results.append(sdk.default_runtime()))
    slow.start()
    first_in.wait(5)
    fast = threading.Thread(target=lambda: results.append(sdk.default_runtime()))
    fast.start()
    release.set()
    slow.join(5)
    fast.join(5)

    assert results == ["runsc", "runsc"]
    assert sdk.default_runtime() == "runsc"


class FailingGatedClient(GatedClient):
    """문이 열리면 생성이 실패한다 — 끊긴 정리 뒤에 끝나는 기동의 예외."""

    def create(self, **kwargs):
        self._hold("create")
        raise RuntimeError("create failed after the cleanup was abandoned")


async def test_an_abandoned_cleanup_still_retrieves_the_start_failure():
    """#493 — 끊긴 정리가 기다리던 기동이 나중에 실패하면 그 예외를 아무도 거두지 않았다."""
    import gc

    loop = asyncio.get_running_loop()
    reported: list[dict] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reported.append(context))
    client = FailingGatedClient("create")
    docker = DockerEngine(client=client, cancel_wait_s=0.01)
    try:
        starting = asyncio.create_task(docker.start(spec()))
        await until(client.entered.is_set)
        starting.cancel()
        await until(starting.done, timeout_s=1.0)
        (creating,) = docker._cleanups  # 넘겨받은 기동 스레드의 실행기 future (#843)
        await docker.settle_cleanups(timeout_s=0.01)
        client.gate.set()
        await until(creating.done, timeout_s=5.0)
        await asyncio.sleep(0)  # done 콜백이 돌 차례
        del creating, starting
        gc.collect()
    finally:
        client.gate.set()
        loop.set_exception_handler(previous)

    assert not [c for c in reported if "never retrieved" in str(c.get("message"))]


# --- asyncio.run 종료 (#843) ------------------------------------------------------
# 루프 종료는 남은 Task 를 일괄 취소한다 — pytest-asyncio 루프 안에서는 만들 수 없어 동기 테스트에서
# asyncio.run 을 따로 돌린다. 문은 스레드 안에서 붙잡고, 모든 대기에 상한을 둔다.

CREATED_ID = "container-0001" + "0" * 20


def open_after_executor_shutdown(gate: threading.Event) -> threading.Thread:
    """루프의 실행기 종료가 시작된 뒤 (태스크 일괄 취소 이후) 문을 연다 — 상한 안에서만."""
    import time

    loop = asyncio.get_running_loop()

    def watch() -> None:
        for _ in range(5000):
            if loop._executor_shutdown_called:  # type: ignore[attr-defined]
                gate.set()
                return
            time.sleep(0.001)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    return watcher


class FailingStartClient(GatedClient):
    """문이 열리면 기동이 실패하고, 반쯤 만든 컨테이너의 제거도 실패한다."""

    def start(self, container_id: str) -> None:
        self._hold("start")
        raise RuntimeError("start failed")

    def remove(self, container_id: str) -> None:
        raise RuntimeError("daemon said no")


@pytest.mark.parametrize("step", ["create", "start"])
@pytest.mark.parametrize("late", [False, True], ids=["after-cancel", "after-executor-shutdown"])
def test_loop_shutdown_during_a_start_still_removes_the_container(
    step: str, late: bool, monkeypatch
):
    """#843 — 루프 종료가 기동 태스크를 취소하면 스레드가 만든 컨테이너를 아무도 지우지 않았다."""
    monkeypatch.setattr(engine_module, "log", structlog.get_logger("test"))
    client = GatedClient(step)
    docker = DockerEngine(client=client, cancel_wait_s=0.01)
    watchers: list[threading.Thread] = []

    async def main() -> None:
        starting = asyncio.create_task(docker.start(spec()))
        await until(client.entered.is_set)
        if late:
            watchers.append(open_after_executor_shutdown(client.gate))
        else:
            starting.add_done_callback(lambda _: client.gate.set())
        # main 이 끝나면 asyncio.run 이 starting 을 취소한다

    asyncio.run(main())

    assert client.gate.is_set(), "문이 열리지 않았다 — 재현이 성립하지 않는다"
    assert len(client.created) == 1
    assert client.removed == [CREATED_ID], "루프 종료가 만든 컨테이너를 남겼다"


def test_loop_shutdown_reports_a_half_built_container_it_could_not_remove(monkeypatch):
    """#843 — 루프 종료 중 기동 실패 + 반쯤 만든 것의 제거 실패면 WARN 과 orphan 이 남는다."""
    monkeypatch.setattr(engine_module, "log", structlog.get_logger("test"))
    client = FailingStartClient("start")
    docker = DockerEngine(client=client, cancel_wait_s=0.01)

    async def main() -> None:
        starting = asyncio.create_task(docker.start(spec()))
        await until(client.entered.is_set)
        open_after_executor_shutdown(client.gate)
        del starting

    with structlog.testing.capture_logs() as logs:
        asyncio.run(main())

    assert client.gate.is_set()
    failed = [e for e in logs if e["event"] == "container removal failed"]
    assert len(failed) == 1, "끊긴 기동의 제거 실패가 보고되지 않았다"
    assert failed[0]["container_id"] == CREATED_ID[:12]
    assert [h.container_id for h in docker.take_orphans(spec().name)] == [CREATED_ID]


class GatedRemoveClient(FakeDockerClient):
    """제거를 스레드 안에서 붙잡는다 — 실패 여부를 고른다."""

    def __init__(self, *, fail: bool) -> None:
        super().__init__()
        self.fail = fail
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.finished = threading.Event()

    def remove(self, container_id: str) -> None:
        self.entered.set()
        try:
            assert self.gate.wait(5.0), "gate never opened"
            if self.fail:
                raise RuntimeError("daemon said no")
            super().remove(container_id)
        finally:
            self.finished.set()


@pytest.mark.parametrize("fail", [False, True], ids=["removed", "removal-failed"])
@pytest.mark.parametrize("mode", ["shutdown", "cancel-then-shutdown"])
def test_loop_shutdown_during_a_removal_still_reports_its_end(fail: bool, mode: str, monkeypatch):
    """#843 — 루프 종료가 제거 태스크를 취소하면 on_removed 와 실패 WARN 이 빠졌다."""
    monkeypatch.setattr(engine_module, "log", structlog.get_logger("test"))
    client = GatedRemoveClient(fail=fail)
    docker = DockerEngine(client=client)
    handle = ContainerHandle(agent="a", container_id="c" * 64, image="img:1", control_port=8080)
    removed: list[bool] = []

    async def main() -> None:
        stopping = asyncio.create_task(docker.stop(handle, on_removed=lambda: removed.append(True)))
        await until(client.entered.is_set)
        if mode == "cancel-then-shutdown":
            stopping.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stopping
            assert docker._cleanups, "끊긴 제거를 엔진이 쥐지 않았다"
        open_after_executor_shutdown(client.gate)

    with structlog.testing.capture_logs() as logs:
        asyncio.run(main())

    assert client.finished.is_set()
    failed = [e for e in logs if e["event"] == "container removal failed"]
    if fail:
        assert removed == []
        assert len(failed) == 1, "루프 종료 뒤 끝난 제거의 실패가 보고되지 않았다"
    else:
        assert removed == [True], "루프 종료 뒤 끝난 제거가 on_removed 를 부르지 않았다"
        assert failed == []


async def test_a_removal_the_closing_executor_refuses_counts_as_a_failed_removal(monkeypatch):
    """#843 — 실행기 종료가 시작된 뒤의 제출 거절이 예외로 새지 않고 제거 실패로 남는다."""
    monkeypatch.setattr(engine_module, "log", structlog.get_logger("test"))

    def refused(*_args, **_kwargs):
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(engine_module, "_in_executor", refused)
    failed: list[bool] = []

    with structlog.testing.capture_logs() as logs:
        removed = await engine()._discard(
            "c" * 64, agent="a", image="img:1", on_failed=lambda: failed.append(True)
        )

    assert removed is False
    assert failed == [True]
    assert [e["event"] for e in logs] == ["container removal failed"]


async def test_a_start_whose_thread_finished_before_the_hand_off_is_still_removed(monkeypatch):
    """#843 — 스레드가 finish 를 마쳤는데 결과가 아직 루프에 닿지 않은 창에서 기다리던 쪽이
    떠나면 스레드는 지우지 않는다 — 루프 쪽이 결과로 지워야 한다 (#654 의 소유자 없는 컨테이너)."""
    finished, hold = threading.Event(), threading.Event()
    real_finish = engine_module._StartHandoff.finish

    def finish_then_hold(self) -> bool:
        abandoned = real_finish(self)
        finished.set()
        assert hold.wait(5), "hold never released"
        return abandoned

    monkeypatch.setattr(engine_module._StartHandoff, "finish", finish_then_hold)
    client = FakeDockerClient()
    docker = DockerEngine(client=client, cancel_wait_s=0.01)
    starting = asyncio.create_task(docker.start(spec()))
    try:
        await until(finished.is_set)
        starting.cancel()
        await until(starting.done, timeout_s=1.0)
        assert starting.cancelled()
        assert client.removed == [], "창 안에서 이미 지웠다 — 재현이 성립하지 않는다"
    finally:
        hold.set()

    await until(lambda: not docker._cleanups)
    assert client.removed == ["container-0001" + "0" * 20], (
        "끝난 기동의 컨테이너를 아무도 지우지 않았다"
    )


async def test_a_background_removal_the_closing_executor_refuses_counts_as_failed(monkeypatch):
    """#843 — 기다리지 않는 제거 (`_remove_later`) 의 제출 거절도 WARN 과 on_failed 로 남는다."""
    monkeypatch.setattr(engine_module, "log", structlog.get_logger("test"))

    def refused(*_args, **_kwargs):
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(engine_module, "_in_executor", refused)
    docker = engine()
    failed: list[bool] = []

    with structlog.testing.capture_logs() as logs:
        docker._remove_later(
            "c" * 64, agent="a", image="img:1", name="n", on_failed=lambda: failed.append(True)
        )

    assert failed == [True]
    assert [e["event"] for e in logs] == ["container removal failed"]
    assert not docker._cleanups


class GatedStopClient(FakeDockerClient):
    """정지를 스레드 안에서 붙잡는다 — 이어지는 제거의 실패 여부를 고른다."""

    def __init__(self, *, fail: bool) -> None:
        super().__init__()
        self.fail = fail
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.remove_tried = threading.Event()

    def stop(self, container_id: str, *, timeout_s: float) -> None:
        self.entered.set()
        assert self.gate.wait(5.0), "gate never opened"
        super().stop(container_id, timeout_s=timeout_s)

    def remove(self, container_id: str) -> None:
        self.remove_tried.set()
        if self.fail:
            raise RuntimeError("daemon said no")
        super().remove(container_id)


@pytest.mark.parametrize("fail", [False, True], ids=["removed", "removal-failed"])
@pytest.mark.parametrize("mode", ["shutdown", "cancel-then-shutdown"])
def test_loop_shutdown_during_a_stop_still_removes_the_container(
    fail: bool, mode: str, monkeypatch
):
    """#843 — 정지 대기 중 루프 종료가 태스크를 취소하면 제거에 닿지 못해 컨테이너가 남았다."""
    monkeypatch.setattr(engine_module, "log", structlog.get_logger("test"))
    client = GatedStopClient(fail=fail)
    docker = DockerEngine(client=client)
    handle = ContainerHandle(agent="a", container_id="c" * 64, image="img:1", control_port=8080)
    removed: list[bool] = []

    async def main() -> None:
        stopping = asyncio.create_task(docker.stop(handle, on_removed=lambda: removed.append(True)))
        await until(client.entered.is_set)
        if mode == "cancel-then-shutdown":
            stopping.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stopping
            assert docker._cleanups, "끊긴 정지 · 제거를 엔진이 쥐지 않았다"
        open_after_executor_shutdown(client.gate)

    with structlog.testing.capture_logs() as logs:
        asyncio.run(main())

    assert client.gate.is_set(), "문이 열리지 않았다 — 재현이 성립하지 않는다"
    assert client.remove_tried.is_set(), "정지가 끝난 뒤 제거에 닿지 않았다"
    failed = [e for e in logs if e["event"] == "container removal failed"]
    if fail:
        assert removed == []
        assert len(failed) == 1, "정지 뒤 제거의 실패가 보고되지 않았다"
    else:
        assert removed == [True], "정지 뒤 끝난 제거가 on_removed 를 부르지 않았다"
        assert client.removed == ["c" * 64]
        assert failed == []


DISCARDING = "agent container start cancelled; discarding the container"


@pytest.mark.parametrize(
    ("cancel_wait_s", "cleanup"),
    [(5.0, "loop"), (0.01, "thread")],
    ids=["waited-loop-removes", "handed-off-thread-removes"],
)
async def test_a_cancelled_start_says_once_who_discards_its_container(
    cancel_wait_s: float, cleanup: str, monkeypatch
):
    """#843 — 버린 기동의 WARN 은 지우는 쪽 (루프 · 스레드) 에서 정확히 한 번 남는다."""
    monkeypatch.setattr(engine_module, "log", structlog.get_logger("test"))
    client = GatedClient("create")
    docker = DockerEngine(client=client, cancel_wait_s=cancel_wait_s)

    with structlog.testing.capture_logs() as logs:
        starting = asyncio.create_task(docker.start(spec()))
        try:
            await until(client.entered.is_set)
            starting.cancel()
            if cleanup == "thread":
                await until(starting.done, timeout_s=1.0)  # 넘긴 뒤에 스레드를 푼다
            else:
                await asyncio.sleep(0)  # 취소가 엔진의 기다림에 닿게 한다
        finally:
            client.gate.set()
        await until(starting.done)
        await until(lambda: not docker._cleanups)

    assert client.removed == [CREATED_ID]
    discarding = [e for e in logs if e["event"] == DISCARDING]
    assert [e["cleanup"] for e in discarding] == [cleanup]
    assert discarding[0]["container_id"] == CREATED_ID[:12]
