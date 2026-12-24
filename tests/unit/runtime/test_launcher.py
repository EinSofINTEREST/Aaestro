"""Unit tests for agent launch wiring.

핵심 계약: **주입한 토큰과 호출에 싣는 토큰이 같다.** 어긋나면 컨테이너는
떴는데 모든 호출이 401 이 된다.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest
import structlog.testing
import yaml

from aaestro.core.agent import AGENT_TOKEN_ENV
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import AgentManifest, GroupManifest
from aaestro.protocols.mcp.transport import MCP_SIDECARS_ENV
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.lifecycle import AgentState
from aaestro.runtime.names import NameKind
from aaestro.runtime.ports import A2APortAllocator
from aaestro.runtime.spec import container_name
from tests.fixtures.builders import TEST_DEPLOYMENT
from tests.fixtures.fake_docker import FakeDockerClient
from tests.fixtures.keys import ECHO
from tests.fixtures.waiting import spin, until

REPO_ROOT = Path(__file__).resolve().parents[3]


def manifest() -> AgentManifest:
    return AgentManifest.model_validate(
        yaml.safe_load((REPO_ROOT / "agents" / ECHO / "manifest.yaml").read_text("utf-8"))
    )


def launcher(client: FakeDockerClient | None = None) -> AgentLauncher:
    return AgentLauncher(engine=DockerEngine(client=client or FakeDockerClient()))


async def test_injected_and_carried_tokens_match():
    """발급처와 사용처가 어긋나면 컨테이너는 떴는데 호출이 전부 막힌다."""
    client = FakeDockerClient()
    launched = await launcher(client).start(manifest(), deployment=TEST_DEPLOYMENT)

    injected = client.created[0]["environment"][AGENT_TOKEN_ENV]

    assert injected == launched.client._token


async def test_declared_secrets_survive_launch():
    client = FakeDockerClient()

    await launcher(client).start(
        manifest(), secrets={"ANTHROPIC_API_KEY": "sk-x"}, deployment=TEST_DEPLOYMENT
    )

    assert client.created[0]["environment"]["ANTHROPIC_API_KEY"] == "sk-x"


async def test_client_points_at_the_mapped_port():
    """runtime 이 할당한 포트로 붙어야 한다 — 하드코딩하면 replica 가 깨진다."""
    client = FakeDockerClient(host_port=51000)

    launched = await launcher(client).start(manifest(), deployment=TEST_DEPLOYMENT)

    assert "51000" in launched.client._base_url


async def test_each_agent_gets_its_own_token():
    """한 에이전트의 토큰으로 다른 에이전트를 열 수 없어야 한다."""
    launch = launcher()
    first = await launch.start(manifest(), deployment=TEST_DEPLOYMENT)
    second = await launch.start(
        manifest().model_copy(
            update={"metadata": manifest().metadata.model_copy(update={"name": "other"})}
        ),
        deployment=TEST_DEPLOYMENT,
    )

    assert first.client._token != second.client._token


async def test_stop_forgets_the_token():
    """죽은 에이전트의 토큰을 들고 있지 않는다."""
    launch = launcher()
    await launch.start(manifest(), deployment=TEST_DEPLOYMENT)

    await launch.stop(ECHO, deployment=TEST_DEPLOYMENT)

    assert launch.issuer.known(TEST_DEPLOYMENT, ECHO) is None
    assert launch.launched == {}


async def test_stop_unknown_agent_is_a_noop():
    launch = launcher()

    await launch.stop("never-started", deployment=TEST_DEPLOYMENT)

    assert launch.launched == {}


async def test_stop_all_clears_every_agent():
    launch = launcher()
    await launch.start(manifest(), deployment=TEST_DEPLOYMENT)

    await launch.stop_all()

    assert launch.launched == {}


async def test_clients_mapping_feeds_the_node_runtime():
    """ControlNodeRuntime 이 이 매핑을 그대로 받는다."""
    launch = launcher()
    await launch.start(manifest(), deployment=TEST_DEPLOYMENT)

    clients = launch.clients()

    assert set(clients) == {ECHO}


async def test_stopped_container_is_removed():
    client = FakeDockerClient()
    launch = launcher(client)
    launched = await launch.start(manifest(), deployment=TEST_DEPLOYMENT)

    await launch.stop(ECHO, deployment=TEST_DEPLOYMENT)

    assert launched.handle.container_id in client.removed


@pytest.mark.parametrize("replica", [0, 2])
async def test_replica_index_reaches_the_container_name(replica):
    client = FakeDockerClient()

    await launcher(client).start(manifest(), replica=replica, deployment=TEST_DEPLOYMENT)

    assert client.created[0]["name"] == container_name(TEST_DEPLOYMENT, ECHO, replica)


# --- lifecycle 상태의 무결성 -------------------------------------------------


async def test_launching_the_same_replica_twice_is_rejected():
    """덮어쓰면 첫 컨테이너가 미아가 된다 — **같은 레플리카**일 때만이다."""
    client = FakeDockerClient()
    launch = launcher(client)
    await launch.start(manifest(), deployment=TEST_DEPLOYMENT)

    with pytest.raises(AaestroError) as exc_info:
        await launch.start(manifest(), replica=0, deployment=TEST_DEPLOYMENT)

    assert exc_info.value.code == ErrorCode.RT_010
    # 거부는 기동 전에 — 컨테이너를 만들어놓고 버리면 안 된다
    assert len(client.created) == 1


async def test_route_without_a_selector_skips_a_deployment_with_only_stopped_replicas():
    """제거에 실패해 STOPPED 로 남은 레플리카만 가진 배포는 후보가 아니다 — 받을 수 있는 배포가
    하나면 선택자 없이 그리로 간다 (#476)."""
    agents = launcher(FakeDockerClient())
    await agents.start(manifest(), deployment="dep-aaaaaaaaaaaa")
    live = await agents.start(manifest(), deployment="dep-bbbbbbbbbbbb")
    await agents.release(ECHO, deployment="dep-aaaaaaaaaaaa", replica=0)

    assert agents.route(ECHO) is live.client
    await agents.stop_all()


async def test_route_without_a_selector_refuses_two_live_deployments():
    agents = launcher(FakeDockerClient())
    await agents.start(manifest(), deployment="dep-aaaaaaaaaaaa")
    await agents.start(manifest(), deployment="dep-bbbbbbbbbbbb")

    with pytest.raises(AaestroError) as caught:
        agents.route(ECHO)

    assert caught.value.code == ErrorCode.RT_010
    await agents.stop_all()


async def test_failed_stop_keeps_the_handle_for_retry():
    """유일한 재시도 수단을 먼저 버리면 미아 컨테이너를 정리할 방법이 없다.

    DockerEngine.stop 은 실패를 삼키므로(유령 컨테이너 방지) 실제로 터질 수
    있는 지점은 클라이언트 정리다.
    """
    client = FakeDockerClient()
    launch = launcher(client)
    launched = await launch.start(manifest(), deployment=TEST_DEPLOYMENT)

    async def failing_aclose() -> None:
        raise RuntimeError("connection pool busy")

    launched.client.aclose = failing_aclose  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await launch.stop(ECHO, deployment=TEST_DEPLOYMENT)

    # 내부 키가 아니라 동작으로 본다: 핸들이 남아야 다시 정리할 수 있다
    assert launch.replicas_of(ECHO)
    assert launch.issuer.known(TEST_DEPLOYMENT, ECHO)


async def test_successful_stop_forgets_the_token():
    client = FakeDockerClient()
    launch = launcher(client)
    await launch.start(manifest(), deployment=TEST_DEPLOYMENT)

    await launch.stop(ECHO, deployment=TEST_DEPLOYMENT)

    assert not launch.replicas_of(ECHO)
    assert not launch.issuer.known(TEST_DEPLOYMENT, ECHO)


async def test_stop_all_cleans_every_agent_before_reporting_failure():
    """하나가 실패해도 나머지를 정리해야 한다 — docstring 이 약속한 동작이다."""
    client = FakeDockerClient()
    launch = launcher(client)
    broken = await launch.start(manifest(), deployment=TEST_DEPLOYMENT)

    async def failing_aclose() -> None:
        raise RuntimeError("connection pool busy")

    broken.client.aclose = failing_aclose  # type: ignore[method-assign]

    healthy = await launch.start(
        manifest().model_copy(
            update={"metadata": manifest().metadata.model_copy(update={"name": "other"})}
        ),
        deployment=TEST_DEPLOYMENT,
    )

    with pytest.raises(AaestroError) as exc_info:
        await launch.stop_all()

    assert exc_info.value.code == ErrorCode.RT_005
    # 실패한 쪽은 재시도용으로 남고, 멀쩡한 쪽은 끝까지 정리된다
    assert launch.replicas_of(ECHO)
    assert not launch.replicas_of("other")
    assert healthy.handle.container_id in client.removed


# --- memory 접속 정보 주입 ---------------------------------------------------


async def test_memory_endpoint_reaches_the_container():
    """주소와 불투명 토큰만 넣는다 — DB 자격증명은 컨테이너에 들어가지 않는다."""
    from aaestro.memory.client import MEMORY_TOKEN_ENV, MEMORY_URL_ENV
    from aaestro.runtime.launcher import MemoryEndpoint

    client = FakeDockerClient()

    await launcher(client).start(
        manifest(),
        memory=MemoryEndpoint(url="http://memory:8080", token="opaque"),
        deployment=TEST_DEPLOYMENT,
    )

    env = client.created[0]["environment"]
    assert env[MEMORY_URL_ENV] == "http://memory:8080"
    assert env[MEMORY_TOKEN_ENV] == "opaque"


async def test_no_memory_endpoint_leaves_the_environment_alone():
    """메모리를 쓰지 않는 에이전트에게 빈 값을 넣으면 기동이 헷갈린다."""
    from aaestro.memory.client import MEMORY_TOKEN_ENV, MEMORY_URL_ENV

    client = FakeDockerClient()

    await launcher(client).start(manifest(), deployment=TEST_DEPLOYMENT)

    env = client.created[0]["environment"]
    assert MEMORY_URL_ENV not in env
    assert MEMORY_TOKEN_ENV not in env


async def test_storage_credentials_never_reach_the_container():
    """09 Access Enforcement 1 — 저장소 자격증명은 서비스만 보유한다."""
    from aaestro.runtime.launcher import MemoryEndpoint

    client = FakeDockerClient()

    await launcher(client).start(
        manifest(),
        memory=MemoryEndpoint(url="http://memory:8080", token="opaque"),
        deployment=TEST_DEPLOYMENT,
    )

    env = client.created[0]["environment"]
    leaked = [key for key in env if "DSN" in key.upper() or "DATABASE" in key.upper()]
    assert leaked == []


# --- 기동 시 quota 재검증 (#474) ----------------------------------------------------


def grouped(name: str = "worker", *, cpu: str = "1.0", group: str = "research") -> AgentManifest:
    """그룹에 속한, 리소스만 바꿔 쓰는 manifest."""
    from tests.fixtures.builders import make_manifest

    return make_manifest(
        metadata={"name": name, "version": "0.1.0", "group": group},
        spec={
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/test@0.1.0"},
            "runtime": {"resources": {"cpu": cpu, "memory": "1Gi"}},
        },
    )


def quota_group(**quotas: object) -> GroupManifest:
    return GroupManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Group",
            "metadata": {"name": "research", "version": "0.1.0"},
            "spec": {"quotas": quotas},
        }
    )


def quota_launcher(
    client: FakeDockerClient | None = None, **quotas: object
) -> tuple[AgentLauncher, dict[str, GroupManifest]]:
    """`research` 그룹 quota 를 지금 선언으로 찾는 launcher — 선언은 돌려준 표를 고쳐 바꾼다."""
    groups = {"research": quota_group(**quotas)}
    agents = AgentLauncher(
        engine=DockerEngine(client=client or FakeDockerClient()),
        groups=groups.get,
        restart_sleep=_no_wait,
    )
    return agents, groups


async def test_a_replica_past_the_group_quota_is_refused_before_its_container():
    """배포 검증은 선언을 센다 — 실제로 떠 있는 레플리카를 더하면 넘는 기동은 RT_006 이다."""
    client = FakeDockerClient()
    agents, _ = quota_launcher(client, max_agents=1)
    await agents.start(grouped(), deployment=TEST_DEPLOYMENT)

    with pytest.raises(AaestroError) as excinfo:
        await agents.start(grouped(), replica=1, deployment=TEST_DEPLOYMENT)

    assert excinfo.value.code == ErrorCode.RT_006
    assert len(client.created) == 1, "거부한 레플리카의 컨테이너가 만들어졌다"
    assert (TEST_DEPLOYMENT, "worker", 1) not in agents.launched
    await agents.stop_all()


async def test_a_stopped_replica_frees_its_share_of_the_quota():
    client = FakeDockerClient()
    agents, _ = quota_launcher(client, cpu="1.0")
    await agents.start(grouped(), deployment=TEST_DEPLOYMENT)
    await agents.stop("worker", deployment=TEST_DEPLOYMENT)

    await agents.start(grouped(), deployment=TEST_DEPLOYMENT)

    assert len(client.created) == 2
    await agents.stop_all()


async def test_a_replica_whose_container_is_gone_holds_no_quota():
    """교체가 옛 컨테이너를 지우고 넘어지면 레플리카는 자리에 남지만 자원은 쥐지 않는다."""
    agents, _ = quota_launcher(cpu="1.0")
    first = await agents.start(grouped(), deployment=TEST_DEPLOYMENT)
    first.stopped = True

    await agents.start(grouped("second"), deployment=TEST_DEPLOYMENT)

    assert (TEST_DEPLOYMENT, "second", 0) in agents.launched
    first.stopped = False
    await agents.stop_all()


async def test_members_of_other_groups_do_not_count_against_the_group():
    agents, _ = quota_launcher(cpu="1.0")
    await agents.start(grouped("outsider", group="other"), deployment=TEST_DEPLOYMENT)

    await agents.start(grouped(), deployment=TEST_DEPLOYMENT)

    assert (TEST_DEPLOYMENT, "worker", 0) in agents.launched
    await agents.stop_all()


async def test_concurrent_launches_cannot_both_slip_under_the_quota():
    """검사 뒤 컨테이너를 만드는 사이에 두 기동이 서로를 못 보면 둘 다 통과한다."""
    import asyncio

    client = FakeDockerClient()
    agents, _ = quota_launcher(client, max_agents=1)

    results = await asyncio.gather(
        agents.start(grouped(), replica=0, deployment=TEST_DEPLOYMENT),
        agents.start(grouped(), replica=1, deployment=TEST_DEPLOYMENT),
        return_exceptions=True,
    )

    refused = [r for r in results if isinstance(r, AaestroError)]
    assert [r.code for r in refused] == [ErrorCode.RT_006]
    assert len(client.created) == 1
    await agents.stop_all()


async def test_a_second_launch_of_a_starting_replica_keeps_the_first_reservation(monkeypatch):
    """같은 자리의 두 번째 기동이 예약을 덮어쓰거나 지우면 다른 에이전트가 그 자리를 못 센다."""
    import asyncio

    agents, _ = quota_launcher(max_agents=1)
    release = asyncio.Event()
    original = agents.engine.start

    async def held_start(spec):
        await release.wait()
        return await original(spec)

    monkeypatch.setattr(agents.engine, "start", held_start)
    first = asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT))
    await asyncio.sleep(0)
    # 거부는 await 전에 난다 — 통과해 버리면 막힌 엔진에서 기다리므로 태스크로 띄워 본다
    duplicate = asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT))
    await asyncio.sleep(0)
    try:
        assert duplicate.done(), "같은 레플리카의 두 번째 기동이 거부되지 않았다"
        assert isinstance(duplicate.exception(), AaestroError)
        assert duplicate.exception().code == ErrorCode.RT_010
        with pytest.raises(AaestroError) as other:
            await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
        assert other.value.code == ErrorCode.RT_006, "첫 기동의 예약이 사라졌다"
    finally:
        release.set()
        await asyncio.gather(first, duplicate, return_exceptions=True)
        await agents.stop_all()


async def test_the_host_capacity_counts_every_live_container():
    agents = AgentLauncher(engine=DockerEngine(client=FakeDockerClient()), host_cpu_cores=1.5)
    await agents.start(grouped("first"), deployment=TEST_DEPLOYMENT)

    with pytest.raises(AaestroError) as excinfo:
        await agents.start(grouped("second"), deployment=TEST_DEPLOYMENT)

    assert excinfo.value.code == ErrorCode.RT_006
    await agents.stop_all()


async def test_a_restart_replaces_its_own_share_instead_of_adding_to_it():
    """교체는 같은 자리를 다시 세운다 — 옛 것까지 세면 quota 경계의 에이전트가 못 선다."""
    client = FakeDockerClient()
    agents, _ = quota_launcher(client, cpu="1.0")
    launched = await agents.start(grouped(), deployment=TEST_DEPLOYMENT)
    launched.lifecycle.record_health(healthy=False, threshold=1)

    await agents._restart(launched)

    assert len(client.created) == 2
    assert agents.launched[TEST_DEPLOYMENT, "worker", 0].lifecycle.state is AgentState.STARTING
    await agents.stop_all()


async def test_a_restart_refused_by_the_quota_fails_permanently():
    """quota 초과는 같은 선언으로 다시 세워도 같다 — backoff 로 반복하지 않고 Failed 로 간다."""
    client = FakeDockerClient()
    agents, _ = quota_launcher(client, cpu="1.5")
    launched = await agents.start(grouped(), deployment=TEST_DEPLOYMENT)
    # 그 사이 같은 그룹의 다른 에이전트가 quota 를 통과해 기동 중이다
    agents._admitted[TEST_DEPLOYMENT, "other", 0] = grouped("other")
    launched.lifecycle.record_health(healthy=False, threshold=1)

    await agents._restart(launched)

    assert len(client.created) == 1
    assert launched.lifecycle.state is AgentState.FAILED
    await agents.stop_all()


async def test_a_restart_sees_a_quota_raised_after_the_first_launch():
    """기동 때의 그룹 스냅샷으로 재시작하면 늘린 quota 로 들어온 이웃 때문에 Failed 로 끝난다."""
    client = FakeDockerClient()
    agents, groups = quota_launcher(client, cpu="1.0")
    alpha = await agents.start(grouped("alpha"), deployment=TEST_DEPLOYMENT)
    groups["research"] = quota_group(cpu="2.0")
    await agents.start(grouped("beta"), deployment=TEST_DEPLOYMENT)
    alpha.lifecycle.record_health(healthy=False, threshold=1)

    await agents._restart(alpha)

    assert agents.launched[TEST_DEPLOYMENT, "alpha", 0].lifecycle.state is AgentState.STARTING
    assert len(client.created) == 3
    await agents.stop_all()


async def test_a_restart_after_the_quota_shrank_fails_permanently():
    """줄인 quota 는 같은 선언으로 다시 세워도 넘는다 — 재시도 없이 Failed."""
    client = FakeDockerClient()
    agents, groups = quota_launcher(client, cpu="2.0")
    alpha = await agents.start(grouped("alpha"), deployment=TEST_DEPLOYMENT)
    await agents.start(grouped("beta"), deployment=TEST_DEPLOYMENT)
    groups["research"] = quota_group(cpu="1.0")
    alpha.lifecycle.record_health(healthy=False, threshold=1)

    await agents._restart(alpha)

    assert alpha.lifecycle.state is AgentState.FAILED
    assert len(client.created) == 2
    await agents.stop_all()


async def _no_wait(_delay: float) -> None:
    return None


# --- 취소 경로의 quota 셈 (#648) ----------------------------------------------------


class HeldClient(FakeDockerClient):
    """고른 Docker 호출을 스레드 안에서 붙잡는다 — 취소가 스레드를 멈추지 못하는 자리를 재현한다.

    붙잡힌 호출마다 문이 하나다 (`held`) — 차례로 하나씩 풀어 순서를 정한다.
    """

    def __init__(self, *steps: str) -> None:
        super().__init__()
        self.steps = set(steps)
        self.held: list[threading.Event] = []
        self.opened = False

    def _hold(self, step: str) -> None:
        if step not in self.steps:
            return
        gate = threading.Event()
        self.held.append(gate)
        if self.opened:
            gate.set()
        gate.wait(5.0)

    def release(self) -> None:
        self.opened = True
        for gate in list(self.held):
            gate.set()

    def create(self, **kwargs):
        self._hold("create")
        return super().create(**kwargs)

    def remove(self, container_id: str) -> None:
        self._hold("remove")
        super().remove(container_id)


def held_launcher(client: HeldClient, **quotas: object) -> AgentLauncher:
    groups = {"research": quota_group(**quotas)}
    return AgentLauncher(
        engine=DockerEngine(client=client, cancel_wait_s=0.01),
        groups=groups.get,
        restart_sleep=_no_wait,
    )


def fresh_engine_log(monkeypatch) -> None:
    """앞선 테스트가 모듈 로거를 굳혀 두면 capture_logs 가 보지 못한다 (test_engine 과 같다)."""
    import structlog

    from aaestro.runtime.docker import engine as engine_module

    monkeypatch.setattr(engine_module, "log", structlog.get_logger("test"))


async def cancel_while_held(client: HeldClient, task: asyncio.Task, held: int) -> None:
    """`held` 번째 호출이 붙잡힐 때까지 기다려 태스크를 끊는다."""
    await until(lambda: len(client.held) >= held)
    task.cancel()
    await until(task.done, timeout_s=1.0)
    assert task.cancelled()


async def test_a_cancelled_start_handed_to_the_engine_holds_its_quota_until_cleaned_up():
    """#648 — 엔진이 정리를 넘겨받은 사이 컨테이너가 생기는 중인데 예약을 먼저 풀면 겹친다."""
    client = HeldClient("create")
    agents = held_launcher(client, max_agents=1)
    try:
        await cancel_while_held(
            client, asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT)), 1
        )

        with pytest.raises(AaestroError) as excinfo:
            await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
        assert excinfo.value.code == ErrorCode.RT_006, "정리 중인 기동의 자리를 세지 않았다"
    finally:
        client.release()

    await agents.engine.settle_cleanups()
    assert client.removed, "넘겨받은 정리가 컨테이너를 지우지 않았다"
    assert not agents._settling

    await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
    assert (TEST_DEPLOYMENT, "other", 0) in agents.launched
    await agents.stop_all()


async def test_two_cancelled_starts_of_one_replica_hold_the_quota_until_both_are_cleaned_up():
    """#648 — 같은 이름의 정리가 둘이면 먼저 끝난 하나가 다른 하나의 자리까지 풀었다."""
    client = HeldClient("create")
    agents = held_launcher(client, cpu="2.0")
    try:
        await cancel_while_held(
            client, asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT)), 1
        )
        await cancel_while_held(
            client, asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT)), 2
        )

        client.held[0].set()  # 첫 정리만 끝낸다
        await until(lambda: len(agents.engine._cleanups) == 1)

        with pytest.raises(AaestroError) as excinfo:
            await agents.start(grouped("other", cpu="2.0"), deployment=TEST_DEPLOYMENT)
        assert excinfo.value.code == ErrorCode.RT_006, "두 번째 정리가 도는 중에 자리가 풀렸다"
    finally:
        client.release()

    await agents.engine.settle_cleanups()
    assert not agents._settling
    await agents.stop_all()


async def test_shutdown_keeps_a_removal_its_cut_cleanup_left_running(monkeypatch):
    """#648 — 종료 상한에 끊긴 정리가 넘긴 제거를 놓치면 지우는 중인 컨테이너의 자리가 풀린다."""
    import structlog.testing

    fresh_engine_log(monkeypatch)

    client = HeldClient("create", "remove")
    agents = held_launcher(client, max_agents=1)
    try:
        await cancel_while_held(
            client, asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT)), 1
        )
        client.held[0].set()  # 생성은 끝나고 정리가 제거에서 붙잡힌다
        await until(lambda: len(client.held) == 2)

        with structlog.testing.capture_logs() as logs:
            await agents.engine.settle_cleanups(timeout_s=0.01)

        assert agents.engine._removals, "끊긴 정리가 넘긴 제거가 추적에서 빠졌다"
        assert [e for e in logs if e["event"].startswith("container removal still running")]
        with pytest.raises(AaestroError) as excinfo:
            await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
        assert excinfo.value.code == ErrorCode.RT_006, "지우는 중인 컨테이너의 자리가 풀렸다"
    finally:
        client.release()

    await until(lambda: not agents.engine._cleanups)
    assert client.removed
    assert not agents._settling
    await agents.stop_all()


async def test_a_cancelled_stop_whose_removal_finished_frees_the_quota():
    """#648 — 취소된 정지가 끝낸 제거를 모르면 없는 컨테이너를 세어 다음 기동이 거짓 RT_006 이다."""
    client = HeldClient("remove")
    agents = held_launcher(client, max_agents=1)
    launched = await agents.start(grouped(), deployment=TEST_DEPLOYMENT)
    await cancel_while_held(
        client, asyncio.create_task(agents.stop("worker", deployment=TEST_DEPLOYMENT)), 1
    )
    client.release()
    await agents.engine.settle_cleanups()

    assert client.removed
    assert launched.stopped, "제거가 끝났는데 남은 컨테이너로 센다"
    await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
    assert (TEST_DEPLOYMENT, "other", 0) in agents.launched
    await agents.stop_all()


async def test_a_cancelled_stop_whose_removal_failed_reports_it_and_keeps_the_quota(monkeypatch):
    """#648 — 끊긴 뒤 실패한 제거가 WARN 없이 사라지고 예외가 루프로 새면 05 위반이다."""
    import gc

    import structlog.testing

    fresh_engine_log(monkeypatch)

    client = HeldClient("remove")
    agents = held_launcher(client, max_agents=1)
    launched = await agents.start(grouped(), deployment=TEST_DEPLOYMENT)
    loop = asyncio.get_running_loop()
    leaked: list[dict] = []
    loop.set_exception_handler(lambda _loop, context: leaked.append(context))
    try:
        with structlog.testing.capture_logs() as logs:
            await cancel_while_held(
                client, asyncio.create_task(agents.stop("worker", deployment=TEST_DEPLOYMENT)), 1
            )
            client._remove_failures = 1
            client.release()
            await until(lambda: not agents.engine._cleanups)
            await asyncio.sleep(0)
        gc.collect()
    finally:
        loop.set_exception_handler(None)

    failed = [e for e in logs if e["event"] == "container removal failed"]
    assert len(failed) == 1
    assert {"agent", "container_id", "image"} <= failed[0].keys()
    assert not leaked, "끊긴 제거의 예외가 회수되지 않았다"
    assert not launched.stopped
    with pytest.raises(AaestroError) as excinfo:
        await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
    assert excinfo.value.code == ErrorCode.RT_006, "지우지 못한 컨테이너의 자리가 풀렸다"
    await agents.stop_all()


async def test_an_overlapping_stop_does_not_unmark_a_replica_an_earlier_removal_cleared():
    """#648 — 먼저 끝난 제거가 세운 표시를, 이미 없는 컨테이너에 대한 늦은 실패가 되돌렸다."""
    client = HeldClient("remove")
    agents = held_launcher(client, max_agents=1)
    launched = await agents.start(grouped(), deployment=TEST_DEPLOYMENT)
    await cancel_while_held(
        client, asyncio.create_task(agents.stop("worker", deployment=TEST_DEPLOYMENT)), 1
    )
    assert not launched.stopped

    second = asyncio.create_task(agents.stop("worker", deployment=TEST_DEPLOYMENT))
    await until(lambda: len(client.held) == 2)  # 두 번째 정지가 가드를 지나 제거에 닿았다
    client.held[0].set()
    await until(lambda: launched.stopped)
    client._remove_failures = 1  # 이미 지운 컨테이너 — 두 번째 제거는 실패한다
    client.held[1].set()
    await second

    assert launched.stopped, "지운 레플리카가 다시 남은 것으로 돌아갔다"
    assert (TEST_DEPLOYMENT, "worker", 0) not in agents.launched
    client.release()
    await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
    await agents.stop_all()


async def test_cancelled_starts_of_one_replica_with_different_declarations_are_not_undercounted():
    """#648 — 첫 선언 하나를 건수에 곱하면 CPU 1 과 2 의 두 자리를 2 로 세어 상한을 넘긴다."""
    client = HeldClient("create")
    agents = held_launcher(client, cpu="4.0")
    try:
        await cancel_while_held(
            client,
            asyncio.create_task(agents.start(grouped(cpu="1.0"), deployment=TEST_DEPLOYMENT)),
            1,
        )
        await cancel_while_held(
            client,
            asyncio.create_task(agents.start(grouped(cpu="2.0"), deployment=TEST_DEPLOYMENT)),
            2,
        )

        with pytest.raises(AaestroError) as excinfo:
            await agents.start(grouped("other", cpu="1.5"), deployment=TEST_DEPLOYMENT)
        assert excinfo.value.code == ErrorCode.RT_006, "정리 중인 두 자리의 예약 3 을 2 로 셌다"
    finally:
        client.release()

    await agents.engine.settle_cleanups()
    await agents.stop_all()


async def test_admit_counts_agent_and_sidecar_maxima_of_differing_declarations_separately():
    """#648 — 합계의 최댓값은 에이전트 몫이 큰 선언과 사이드카 몫이 큰 선언이 갈리면 모자란다."""
    from tests.fixtures.builders import make_manifest

    sidecar = make_manifest(
        metadata={"name": "worker", "version": "0.1.0", "group": "research"},
        spec={
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/test@0.1.0"},
            "runtime": {"resources": {"cpu": "1.0", "memory": "1Gi"}},
            "mcp": {
                "servers": [
                    {
                        "name": "browser",
                        "transport": "streamable-http",
                        "sidecar": {
                            "image": "mcp/playwright:1.2.0",
                            "resources": {"cpu": "2.0", "memory": "1Gi"},
                        },
                    }
                ]
            },
        },
    )
    agents = held_launcher(HeldClient("create"), cpu="5.5")
    # 정리 중인 한 자리가 두 선언 중 어느 것인지 모른다 — 에이전트 2 + 이번 2 + 사이드카 2 = 6
    agents._settling[asyncio.get_running_loop().create_future()] = (
        TEST_DEPLOYMENT,
        [grouped(cpu="2.0"), sidecar],
    )  # type: ignore[index]

    with pytest.raises(AaestroError) as excinfo:
        agents.admit(grouped(cpu="2.0"), replica=1, deployment=TEST_DEPLOYMENT)
    assert excinfo.value.code == ErrorCode.RT_006


def test_admit_accepts_fractional_cpu_that_exactly_fits_the_quota():
    """합계에서 사이드카 몫을 빼면 0.2 × 3 + 0.4 가 1.0 을 넘어 딱 맞는 quota 가 거절된다."""
    from tests.fixtures.builders import make_manifest

    worker = make_manifest(
        metadata={"name": "worker", "version": "0.1.0", "group": "research"},
        spec={
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/test@0.1.0"},
            "runtime": {"resources": {"cpu": "0.2", "memory": "1Gi"}},
            "mcp": {
                "servers": [
                    {
                        "name": "browser",
                        "transport": "streamable-http",
                        "sidecar": {
                            "image": "mcp/playwright:1.2.0",
                            "resources": {"cpu": "0.4", "memory": "1Gi"},
                        },
                    }
                ]
            },
        },
    )
    agents = held_launcher(HeldClient("create"), cpu="1.0")
    agents._admitted[TEST_DEPLOYMENT, "worker", 0] = worker
    agents._admitted[TEST_DEPLOYMENT, "worker", 1] = worker

    agents.admit(worker, replica=2, deployment=TEST_DEPLOYMENT)


def test_reserve_launch_refuses_a_replica_that_is_already_reserved():
    """#908 qa — 덮어쓰면 먼저 끝난 쪽의 release 가 나중 기동의 몫까지 푼다."""
    agents = launcher()
    agents.reserve_launch(manifest(), deployment=TEST_DEPLOYMENT)

    with pytest.raises(AaestroError) as excinfo:
        agents.reserve_launch(manifest(), deployment=TEST_DEPLOYMENT)

    assert excinfo.value.code == ErrorCode.RT_010
    assert excinfo.value.category is ErrorCategory.RUNTIME
    # 거절된 쪽은 첫 예약을 건드리지 않는다 — 첫 기동의 release 만 놓는다
    assert (TEST_DEPLOYMENT, manifest().name, 0) in agents._reserved
    agents.release_launch(manifest().name, deployment=TEST_DEPLOYMENT)
    agents.reserve_launch(manifest(), deployment=TEST_DEPLOYMENT)


# --- 재부착이 세는 한도 (#649) ----------------------------------------------------


async def adopt_first(
    client: FakeDockerClient, agents: AgentLauncher, declared=None, found=None
) -> bool:
    """한 번 띄운 컨테이너를 (같은 프로세스에서) 다시 붙인다 — 재부착의 한도 읽기만 본다.

    ``found`` 는 기동 뒤 그 컨테이너의 inspect 값에 덮을 필드다 (기동 대조는 통과시킨다).
    """
    first = await agents.start(manifest(), deployment=TEST_DEPLOYMENT)
    agents.launched.clear()
    if found is not None:
        container_id = first.handle.container_id
        client.hardening_by_id[container_id] = {**client.hardening_of(container_id), **found}
    return await agents.adopt(
        first.agent,
        replica=0,
        container_id=first.handle.container_id,
        image=first.handle.image,
        control_port=first.handle.control_port,
        token="remembered",  # noqa: S106 — 테스트 값
        restart_args={"manifest": declared or manifest()},
        deployment=TEST_DEPLOYMENT,
    )


@pytest.mark.parametrize(
    "found", [{"NanoCpus": None}, {"NanoCpus": 0}, {"Memory": -1}, {"Memory": False}]
)
async def test_adopt_refuses_a_container_without_resource_limits(found):
    """경화 대조 뒤에 한도가 사라졌어도 선언으로 세지 않는다 — 붙이지 않는다 (#649)."""
    client = FakeDockerClient()
    agents = launcher(client)

    assert await adopt_first(client, agents, found=found) is False
    assert agents.launched == {}


async def test_adopt_refuses_a_container_whose_limits_cannot_be_read():
    client = FakeDockerClient()
    agents = launcher(client)
    first = await agents.start(manifest(), deployment=TEST_DEPLOYMENT)
    agents.launched.clear()
    client._hardening_error = RuntimeError("daemon hiccup")

    adopted = await agents.adopt(
        first.agent,
        replica=0,
        container_id=first.handle.container_id,
        image=first.handle.image,
        control_port=first.handle.control_port,
        token="remembered",  # noqa: S106 — 테스트 값
        deployment=TEST_DEPLOYMENT,
    )

    assert adopted is False
    assert agents.launched == {}


async def test_adopt_refuses_when_the_sidecar_name_table_cannot_be_read():
    """사이드카 이름 조회가 실패하면 그 레플리카만 붙이지 않는다 — 재부착 전체가 멈추지 않는다
    (PR #920 리뷰)."""
    client = FakeDockerClient()
    agents = launcher(client)
    find = agents.names.find

    def unreadable(kind, *args, **kwargs):
        if kind is NameKind.SIDECAR:
            raise RuntimeError("table unreachable")
        return find(kind, *args, **kwargs)

    agents.names.find = unreadable  # type: ignore[method-assign]

    assert await adopt_first(client, agents, with_sidecar_cpu("1.0")) is False
    assert agents.launched == {}
    assert (TEST_DEPLOYMENT, ECHO) not in agents.sidecars_held
    assert agents.issuer.known(TEST_DEPLOYMENT, ECHO) != "remembered"


async def test_adopt_counts_a_sidecar_as_the_larger_of_declared_and_held():
    """사이드카 몫은 서버마다 max(지금 선언, 실제 한도) — 줄인 선언으로 과소 계산하지 않는다."""
    from aaestro.runtime.sidecars import McpSidecars

    client = FakeDockerClient()
    agents = launcher(client)

    def declared(cpu: str) -> AgentManifest:
        doc = manifest().model_dump(by_alias=True, mode="json")
        sidecar = {"image": "mcp/search:0.3.0", "resources": {"cpu": cpu, "memory": "64Mi"}}
        doc["spec"]["mcp"] = {
            "servers": [{"name": "search", "transport": "streamable-http", "sidecar": sidecar}]
        }
        return AgentManifest.model_validate(doc)

    await McpSidecars(client, names=agents.names).start(
        declared("1.0"), {}, deployment=TEST_DEPLOYMENT
    )

    assert await adopt_first(client, agents, declared("0.25")) is True
    held = agents.sidecars_held[TEST_DEPLOYMENT, ECHO]
    assert held.cpu_cores == 1.0
    assert held.memory_bytes == 64 * 1024**2


@pytest.mark.parametrize(
    ("owner", "expected_cpu"),
    [(TEST_DEPLOYMENT, 2.0), (None, 2.0), ("dep-someone-else", 1.0)],
    ids=["mine", "unlabeled", "another-deployment"],
)
async def test_adopt_counts_a_live_legacy_sidecar_too(owner, expected_cpu):
    """옛 이름 (#476 이전) 사이드카는 새 이름의 것이 선 뒤에도 해체까지 돈다 — 두 벌을 센다.

    다른 배포 라벨의 옛 사이드카는 이 배포의 몫이 아니다.
    """
    from aaestro.runtime.sidecars import McpSidecars

    client = FakeDockerClient()
    agents = launcher(client)
    await McpSidecars(client, names=agents.names).start(
        with_sidecar_cpu("1.0"), {}, deployment=TEST_DEPLOYMENT
    )
    labels = {"aaestro.agent": ECHO, "aaestro.role": "mcp-sidecar"}
    if owner is not None:
        labels["aaestro.deployment"] = owner
    client.create(
        name=f"aaestro-{ECHO}--mcp-search", labels=labels, nano_cpus=1_000_000_000, mem_limit=1024
    )

    assert await adopt_first(client, agents, with_sidecar_cpu("0.25")) is True
    assert agents.sidecars_held[TEST_DEPLOYMENT, ECHO].cpu_cores == expected_cpu


async def test_adopt_refuses_when_a_legacy_sidecar_limits_cannot_be_read():
    """옛 사이드카의 한도를 확인하지 못하면 붙이지 않는다 — 세지 못한 몫이 quota 밖에 남는다."""
    from aaestro.runtime.sidecars import McpSidecars

    client = FakeDockerClient()
    agents = launcher(client)
    await McpSidecars(client, names=agents.names).start(
        with_sidecar_cpu("1.0"), {}, deployment=TEST_DEPLOYMENT
    )
    legacy = client.create(
        name=f"aaestro-{ECHO}--mcp-search", labels={"aaestro.deployment": TEST_DEPLOYMENT}
    )
    client.hardening_by_id[legacy] = {"NanoCpus": None, "Memory": None}

    assert await adopt_first(client, agents, with_sidecar_cpu("0.25")) is False


async def test_adopt_refuses_when_a_declared_sidecar_is_missing():
    """선언한 사이드카의 한도를 확인하지 못하면 붙이지 않는다 — 세지 못한 몫이 남는다."""
    client = FakeDockerClient()
    agents = launcher(client)
    doc = manifest().model_dump(by_alias=True, mode="json")
    doc["spec"]["mcp"] = {
        "servers": [
            {"name": "search", "transport": "streamable-http",
             "sidecar": {"image": "mcp/search:0.3.0"}}
        ]
    }  # fmt: skip

    assert await adopt_first(client, agents, AgentManifest.model_validate(doc)) is False


def with_sidecar_cpu(cpu: str, *, name: str = ECHO) -> AgentManifest:
    """echo (0.5 코어) 에 CPU 만 정한 사이드카 하나를 단 선언."""
    doc = manifest().model_dump(by_alias=True, mode="json")
    doc["metadata"]["name"] = name
    sidecar = {"image": "mcp/search:0.3.0", "resources": {"cpu": cpu, "memory": "64Mi"}}
    doc["spec"]["mcp"] = {
        "servers": [{"name": "search", "transport": "streamable-http", "sidecar": sidecar}]
    }
    return AgentManifest.model_validate(doc)


async def test_an_agent_with_sidecars_is_told_their_recorded_hosts():
    """#889 — 사이드카 이름은 해시라 agentd 가 계산하지 못한다. 표의 이름을 env 로 넣는다."""
    client = FakeDockerClient()
    agents = launcher(client)
    agents.names.ensure(NameKind.SIDECAR, TEST_DEPLOYMENT, ECHO, "search", name="aaestro-old")

    await agents.start(with_sidecar_cpu("0.5"), deployment=TEST_DEPLOYMENT)

    assert json.loads(client.created[-1]["environment"][MCP_SIDECARS_ENV]) == {
        "search": "aaestro-old"
    }


async def test_an_agent_without_sidecars_gets_no_sidecar_hosts():
    client = FakeDockerClient()

    await launcher(client).start(manifest(), deployment=TEST_DEPLOYMENT)

    assert MCP_SIDECARS_ENV not in client.created[-1]["environment"]


async def stop_the_adopted_replica_while_another_starts(
    *, fail: bool, released: bool = False
) -> AgentLauncher:
    """실제 1.0 · 선언 0.25 인 사이드카로 레플리카 0 을 재부착하고, 레플리카 1 이 엔진 기동을
    기다리는 동안 레플리카 0 을 멈춘 뒤 기동을 끝낸다 (``fail`` 이면 기동이 실패한다).
    ``released`` 면 기동이 끝나기 전에 해체가 사이드카 제거를 확인한다 (`release_sidecars`)."""
    from aaestro.runtime.sidecars import McpSidecars

    client = FakeDockerClient()
    agents = launcher(client)
    await McpSidecars(client, names=agents.names).start(
        with_sidecar_cpu("1.0"), {}, deployment=TEST_DEPLOYMENT
    )
    assert await adopt_first(client, agents, with_sidecar_cpu("0.25")) is True

    entered, gate = asyncio.Event(), asyncio.Event()
    original = agents.engine.start

    async def held_start(spec):
        entered.set()
        await gate.wait()
        if fail:
            raise AaestroError(
                category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="boom"
            )
        return await original(spec)

    agents.engine.start = held_start  # type: ignore[method-assign]
    starting = asyncio.create_task(
        agents.start(with_sidecar_cpu("0.25"), replica=1, deployment=TEST_DEPLOYMENT)
    )
    await entered.wait()
    await agents.stop(ECHO, replica=0, deployment=TEST_DEPLOYMENT)
    if released:
        agents.release_sidecars(ECHO, deployment=TEST_DEPLOYMENT)
    gate.set()
    if fail:
        with pytest.raises(AaestroError):
            await starting
    else:
        await starting
    agents.engine.start = original  # type: ignore[method-assign]
    return agents


async def test_a_sidecar_share_outlives_a_stop_while_another_replica_starts():
    """레플리카 1 이 기동 중일 때 레플리카 0 을 멈춰도 사이드카는 돈다 — 몫을 지우지 않는다 (#649).

    echo 0.5 + 사이드카 실제 1.0 + beta 0.5 = 2.0 > 1.75. 몫을 잊으면 1.25 로 통과한다.
    """
    agents = await stop_the_adopted_replica_while_another_starts(fail=False)
    assert (TEST_DEPLOYMENT, ECHO, 1) in agents.launched
    assert (TEST_DEPLOYMENT, ECHO) in agents.sidecars_held
    agents.host_cpu_cores = 1.75

    beta = manifest().model_dump(by_alias=True, mode="json")
    beta["metadata"]["name"] = "beta"
    with pytest.raises(AaestroError) as caught:
        await agents.start(AgentManifest.model_validate(beta), deployment=TEST_DEPLOYMENT)

    assert caught.value.code == ErrorCode.RT_006
    await agents.stop_all()


@pytest.mark.parametrize("released", [True, False])
async def test_a_deferred_forget_reserves_the_sidecars_only_if_their_removal_was_not_confirmed(
    released,
):
    """미룬 정리가 해체의 사이드카 제거 확인 뒤에 돌면 예약하지 않는다 — 다시 잡으면 STOPPED 배포의
    예약이라 놓을 길이 없다. 확인이 없었으면 (제거 실패 · 아직 안 지움) 예약한다. 토큰은 둘 다
    버린다."""
    agents = await stop_the_adopted_replica_while_another_starts(fail=True, released=released)

    assert agents.launched == {}
    assert ((TEST_DEPLOYMENT, ECHO) in agents.sidecars_reserved) is not released
    assert agents.issuer.known(TEST_DEPLOYMENT, ECHO) is None


async def test_a_replica_started_after_its_sidecars_were_removed_reserves_nothing_on_stop():
    """해체가 사이드카 제거를 확인한 뒤 기다리던 기동이 성공해도, 그 레플리카의 정지는 이미 지운
    사이드카를 예약하지 않는다 — 배포는 STOPPED 라 그 예약은 놓을 길이 없다. 표시는 그 정지의
    정리가 소비한다."""
    agents = await stop_the_adopted_replica_while_another_starts(fail=False, released=True)
    assert (TEST_DEPLOYMENT, ECHO, 1) in agents.launched

    await agents.stop(ECHO, deployment=TEST_DEPLOYMENT)

    assert (TEST_DEPLOYMENT, ECHO) not in agents.sidecars_reserved
    assert (TEST_DEPLOYMENT, ECHO) not in agents._sidecars_gone  # noqa: SLF001 — 소비됐다


async def test_a_sidecar_share_is_dropped_when_the_pending_start_fails():
    """미룬 정리는 끝나는 기동이 마저 한다 — 레플리카가 남지 않으면 몫도 토큰과 함께 버린다."""
    agents = await stop_the_adopted_replica_while_another_starts(fail=True)

    assert agents.launched == {}
    assert (TEST_DEPLOYMENT, ECHO) not in agents.sidecars_held


async def test_a_released_replica_keeps_its_container_and_quota_until_the_next_stop():
    """lost 배포의 레플리카는 Stopped 로 남아 quota 를 쥐고, 다음 정지가 지운다 (#659)."""
    client = FakeDockerClient()
    agents, _ = quota_launcher(client, max_agents=1)
    launched = await agents.start(grouped(), deployment=TEST_DEPLOYMENT)

    await agents.release("worker", replica=0, deployment=TEST_DEPLOYMENT)

    assert agents.launched[TEST_DEPLOYMENT, "worker", 0] is launched
    assert launched.lifecycle.state is AgentState.STOPPED
    assert not client.removed, "놓은 컨테이너가 지워졌다"
    assert (TEST_DEPLOYMENT, "worker", 0) not in agents._monitors
    with pytest.raises(AaestroError) as routed:
        agents.route("worker")
    assert routed.value.code == ErrorCode.RT_009
    with pytest.raises(AaestroError) as excinfo:
        await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
    assert excinfo.value.code == ErrorCode.RT_006, "놓은 컨테이너의 자리가 풀렸다"

    await agents.stop_all()

    assert client.removed, "정지가 놓은 컨테이너를 지우지 않았다"
    assert agents.launched == {}
    await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
    await agents.stop_all()


# --- 취소된 기동의 제거 실패 — launcher 가 소유한다 (#654) ------------------------------


def orphan_launcher(client: HeldClient, *, cancel_wait_s: float) -> AgentLauncher:
    groups = {"research": quota_group(max_agents=1)}
    return AgentLauncher(
        engine=DockerEngine(client=client, cancel_wait_s=cancel_wait_s),
        groups=groups.get,
        restart_sleep=_no_wait,
    )


async def assert_quota_held(agents: AgentLauncher, reason: str) -> None:
    with pytest.raises(AaestroError) as excinfo:
        await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
    assert excinfo.value.code == ErrorCode.RT_006, reason


async def test_a_cancelled_start_whose_immediate_removal_failed_keeps_the_quota_until_stop():
    """#654 — 상한 안에 끝난 취소 기동의 제거가 실패하면 WARN 만 남고 자리가 풀렸다."""
    client = HeldClient("create")
    agents = orphan_launcher(client, cancel_wait_s=5.0)
    starting = asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT))
    await until(lambda: len(client.held) >= 1)
    client._remove_failures = 1
    starting.cancel()
    await asyncio.sleep(0)  # 취소가 엔진의 기다림에 닿게 한다
    client.release()
    await until(starting.done, timeout_s=1.0)

    assert starting.cancelled()
    assert not agents.engine._cleanups, "그 자리에서 끝나야 하는 정리가 넘어갔다"
    assert not client.removed
    await assert_quota_held(agents, "제거에 실패한 컨테이너의 자리가 풀렸다")

    await agents.stop("worker", deployment=TEST_DEPLOYMENT)  # 다음 정지가 다시 지운다
    assert client.removed == ["container-0001" + "0" * 20]
    assert not agents._orphans
    await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
    await agents.stop_all()


async def test_a_handed_off_cleanup_whose_removal_failed_keeps_the_quota_until_the_next_start():
    """#654 — 백그라운드 정리의 제거가 실패하면 정리 태스크가 끝나며 `_settling` 자리가 풀렸다."""
    client = HeldClient("create")
    agents = orphan_launcher(client, cancel_wait_s=0.01)
    try:
        await cancel_while_held(
            client, asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT)), 1
        )
        client._remove_failures = 1
    finally:
        client.release()
    await agents.engine.settle_cleanups()

    assert not agents._settling
    assert not client.removed
    await assert_quota_held(agents, "정리가 제거에 실패한 컨테이너의 자리가 풀렸다")

    # 같은 레플리카의 다음 기동이 남은 컨테이너를 먼저 지우고 자리를 푼다
    await agents.start(grouped(), deployment=TEST_DEPLOYMENT)
    assert len(client.removed) == 1
    assert not agents._orphans
    assert (TEST_DEPLOYMENT, "worker", 0) in agents.launched
    await agents.stop_all()


async def test_a_cut_cleanup_whose_removal_later_failed_keeps_the_quota():
    """#654 — 종료 상한에 끊긴 정리가 넘긴 제거가 늦게 실패하면 WARN 만 남고 자리가 풀렸다."""
    client = HeldClient("create", "remove")
    agents = orphan_launcher(client, cancel_wait_s=0.01)
    try:
        await cancel_while_held(
            client, asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT)), 1
        )
        client.held[0].set()  # 생성은 끝나고 정리가 제거에서 붙잡힌다
        await until(lambda: len(client.held) == 2)
        await agents.engine.settle_cleanups(timeout_s=0.01)
        client._remove_failures = 1
    finally:
        client.release()
    await until(lambda: not agents.engine._cleanups)

    assert not agents._settling
    assert agents._orphans, "끊긴 뒤 실패한 제거의 컨테이너를 넘겨받지 않았다"
    await assert_quota_held(agents, "끊긴 뒤 제거에 실패한 컨테이너의 자리가 풀렸다")

    await agents.stop_all()
    assert not agents._orphans
    assert client.removed


async def test_an_orphan_whose_removal_fails_again_stays_counted():
    """#654 — 다시 지우다 실패하면 놓지 않는다 — 놓으면 그 컨테이너는 다시 소유자가 없다."""
    client = HeldClient("create")
    agents = orphan_launcher(client, cancel_wait_s=0.01)
    try:
        await cancel_while_held(
            client, asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT)), 1
        )
        client._remove_failures = 2
    finally:
        client.release()
    await agents.engine.settle_cleanups()

    await agents.stop("worker", deployment=TEST_DEPLOYMENT)
    assert agents._orphans
    await assert_quota_held(agents, "다시 지우지 못한 컨테이너의 자리가 풀렸다")
    await agents.stop("worker", deployment=TEST_DEPLOYMENT)
    assert not agents._orphans


async def test_an_orphan_is_counted_with_every_declaration_its_cleanup_held():
    """#654 — 정리가 쥔 선언 중 첫 것만 넘기면 다시 선언된 큰 자리를 작은 것으로 센다."""
    client = HeldClient("create")
    agents = held_launcher(client, cpu="4.0")
    try:
        await cancel_while_held(
            client,
            asyncio.create_task(agents.start(grouped(cpu="1.0"), deployment=TEST_DEPLOYMENT)),
            1,
        )
        await cancel_while_held(
            client,
            asyncio.create_task(agents.start(grouped(cpu="2.0"), deployment=TEST_DEPLOYMENT)),
            2,
        )
        client._remove_failures = 1
        client.held[0].set()  # 첫 정리만 끝나며 제거에 실패한다
        await until(lambda: len(agents.engine._cleanups) == 1)
    finally:
        client.release()
    await agents.engine.settle_cleanups()

    assert len(agents._orphans) == 1
    with pytest.raises(AaestroError) as excinfo:
        await agents.start(grouped("other", cpu="2.5"), deployment=TEST_DEPLOYMENT)
    assert excinfo.value.code == ErrorCode.RT_006, "남은 컨테이너를 첫 선언 (CPU 1) 으로만 셌다"
    await agents.stop_all()


# --- 토큰은 쥔 것이 없을 때만 잊는다 (#983, 02 Lifecycle 5) ------------------------------


def token_of(agents: AgentLauncher) -> str | None:
    return agents.issuer.known(TEST_DEPLOYMENT, "worker")


async def test_a_failed_start_keeps_the_token_while_another_replica_is_up():
    """레플리카 0 이 떠 있으면 레플리카 1 의 기동 실패가 공유 토큰을 지우지 않는다 (#983)."""
    client = FakeDockerClient()
    agents = AgentLauncher(engine=DockerEngine(client=client), restart_sleep=_no_wait)
    await agents.start(grouped(), replica=0, deployment=TEST_DEPLOYMENT)
    client._start_error = RuntimeError("daemon hiccup")

    with pytest.raises(AaestroError):
        await agents.start(grouped(), replica=1, deployment=TEST_DEPLOYMENT)

    assert token_of(agents)
    await agents.stop_all()
    assert token_of(agents) is None


async def test_a_cancelled_first_start_keeps_the_token_while_its_container_is_an_orphan():
    """취소된 첫 기동의 제거가 실패해 컨테이너가 남으면 토큰도 쥔다 — 다음 정지가 지운다."""
    client = HeldClient("create")
    agents = orphan_launcher(client, cancel_wait_s=5.0)
    starting = asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT))
    await until(lambda: len(client.held) >= 1)
    client._remove_failures = 1
    starting.cancel()
    await asyncio.sleep(0)
    client.release()
    await until(starting.done, timeout_s=1.0)

    assert agents._orphans
    assert token_of(agents), "남은 컨테이너가 있는데 토큰을 버렸다"

    await agents.stop("worker", deployment=TEST_DEPLOYMENT)
    assert not agents._orphans
    assert token_of(agents) is None


async def test_a_cancelled_first_start_keeps_the_token_while_the_engine_cleans_up():
    """엔진이 취소된 기동을 아직 정리 중이면 토큰을 쥔다 — 정리가 끝난 뒤 정지가 지운다."""
    client = HeldClient("create")
    agents = held_launcher(client)
    try:
        await cancel_while_held(
            client, asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT)), 1
        )
        assert agents._settling
        assert token_of(agents), "정리 중인데 토큰을 버렸다"
    finally:
        client.release()
    await agents.engine.settle_cleanups()

    await agents.stop("worker", deployment=TEST_DEPLOYMENT)
    assert token_of(agents) is None


async def test_a_failed_start_keeps_the_token_while_another_replicas_cleanup_is_pending():
    """다른 레플리카의 정리가 남아 있으면, 이름이 다른 마지막 기동의 실패가 토큰을 지우지 않는다."""
    client = HeldClient("create")
    agents = held_launcher(client)
    try:
        await cancel_while_held(
            client,
            asyncio.create_task(agents.start(grouped(), replica=0, deployment=TEST_DEPLOYMENT)),
            1,
        )
        client.steps = set()  # 레플리카 1 은 붙잡히지 않고 실패한다
        client._start_error = RuntimeError("daemon hiccup")
        with pytest.raises(AaestroError):
            await agents.start(grouped(), replica=1, deployment=TEST_DEPLOYMENT)

        assert agents._settling
        assert token_of(agents), "레플리카 0 의 정리가 남았는데 토큰을 버렸다"
    finally:
        client.release()
    await agents.engine.settle_cleanups()
    await agents.stop("worker", deployment=TEST_DEPLOYMENT)
    assert token_of(agents) is None


async def test_stop_keeps_the_token_while_an_orphan_cannot_be_removed():
    """정지가 남은 컨테이너를 다시 지우지 못하면 토큰을 쥐고, 지운 정지가 잊는다."""
    client = HeldClient("create")
    agents = orphan_launcher(client, cancel_wait_s=0.01)
    try:
        await cancel_while_held(
            client, asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT)), 1
        )
        client._remove_failures = 2
    finally:
        client.release()
    await agents.engine.settle_cleanups()

    await agents.stop("worker", deployment=TEST_DEPLOYMENT)
    assert agents._orphans
    assert token_of(agents), "제거에 실패한 컨테이너가 남았는데 정지가 토큰을 버렸다"
    await agents.stop("worker", deployment=TEST_DEPLOYMENT)
    assert not agents._orphans
    assert token_of(agents) is None


@pytest.mark.parametrize("failure", ["hardening_error", "start_error"])
async def test_a_failed_start_whose_half_made_container_was_not_removed_keeps_the_quota(failure):
    """#654 — 경화 대조 · 시작이 실패한 뒤 반쯤 만든 컨테이너의 제거가 실패하면 자리가 풀렸다."""
    client = FakeDockerClient(remove_failures=1, **{failure: RuntimeError("daemon hiccup")})
    agents = orphan_launcher(client, cancel_wait_s=0.01)
    with pytest.raises(AaestroError) as excinfo:
        await agents.start(grouped(), deployment=TEST_DEPLOYMENT)
    assert excinfo.value.code == ErrorCode.RT_001

    assert not client.removed
    assert agents._orphans, "지우지 못한 반쯤 만든 컨테이너를 넘겨받지 않았다"
    await assert_quota_held(agents, "지우지 못한 반쯤 만든 컨테이너의 자리가 풀렸다")

    await agents.stop("worker", deployment=TEST_DEPLOYMENT)  # 다음 정지가 다시 지운다
    assert client.removed == ["container-0001" + "0" * 20]
    assert not agents._orphans
    setattr(client, f"_{failure}", None)
    await agents.start(grouped("other"), deployment=TEST_DEPLOYMENT)
    await agents.stop_all()


async def test_an_orphan_taken_by_a_smaller_start_keeps_the_larger_declaration():
    """#654 qa — 큰 선언의 정리가 남긴 컨테이너를 그 정리의 완료 콜백보다 먼저 작은 선언의 실패한
    기동이 넘겨받으면 CPU 2 의 컨테이너를 1 로 세었다."""
    from aaestro.runtime.docker.engine import ContainerHandle

    client = FakeDockerClient(start_error=RuntimeError("daemon hiccup"))
    agents = held_launcher(client, cpu="4.0")
    # 정리가 쥔 이름은 앞선 기동이 표에 적은 이름이다 (#889)
    name = agents.names.agent(TEST_DEPLOYMENT, "worker", 0)
    failed, finish = asyncio.Event(), asyncio.Event()
    big = ContainerHandle(agent="worker", container_id="big" + "0" * 20, image="x", control_port=0)

    async def big_cleanup() -> None:
        # 엔진의 정리가 제거에 실패해 넘긴 직후 — 완료 콜백 (`settled`) 은 아직 돌지 않았다
        agents.engine._orphans.setdefault(name, []).append(big)
        failed.set()
        await finish.wait()

    cleanup = asyncio.create_task(big_cleanup())
    agents.engine._hold(cleanup, name)
    agents._settle(grouped(cpu="2.0"), replica=0, deployment=TEST_DEPLOYMENT, name=name)
    await failed.wait()

    with pytest.raises(AaestroError):  # 작은 선언의 기동이 실패하며 그 이름의 것을 넘겨받는다
        await agents.start(grouped(cpu="1.0"), deployment=TEST_DEPLOYMENT)
    finish.set()
    await cleanup
    await asyncio.sleep(0)

    assert not agents._settling
    assert big.container_id in agents._orphans
    client._start_error = None
    with pytest.raises(AaestroError) as excinfo:
        await agents.start(grouped("other", cpu="2.5"), deployment=TEST_DEPLOYMENT)
    assert excinfo.value.code == ErrorCode.RT_006, "CPU 2 의 남은 컨테이너를 1 로 셌다"
    await agents.stop_all()


async def test_stop_all_retries_an_orphan_its_settling_left_behind():
    """#654 qa — 종료가 정리를 기다리는 사이 제거에 실패한 컨테이너는 다시 지우는 순회가 없었다."""
    client = HeldClient("create", "remove")
    agents = orphan_launcher(client, cancel_wait_s=0.01)
    await cancel_while_held(
        client, asyncio.create_task(agents.start(grouped(), deployment=TEST_DEPLOYMENT)), 1
    )
    client.held[0].set()  # 생성은 끝나고 정리가 제거에서 붙잡힌다
    await until(lambda: len(client.held) == 2)

    stopping = asyncio.create_task(agents.stop_all())
    await asyncio.sleep(0)  # 정지 대상 이름이 정해지고 정리를 기다리기 시작한다
    assert not agents._orphans
    client._remove_failures = 1
    client.release()
    await stopping

    assert not agents._orphans, "종료 중에 생긴 남은 컨테이너를 다시 지우지 않았다"
    assert client.removed == ["container-0001" + "0" * 20]


@pytest.mark.parametrize("removal_fails", [False, True])
async def test_stop_keeps_the_port_while_a_cut_replacement_is_still_settling(removal_fails):
    """해체의 정지가 끊은 교체 기동을 엔진이 아직 정리 중이면 포트를 놓지 않는다 — 정리가 지우면
    그때 놓고, 지우지 못하면 넘겨받은 컨테이너가 쥔다 (#686)."""
    client = HeldClient()  # 처음 기동은 붙잡지 않는다
    agents = held_launcher(client)
    agents.ports = A2APortAllocator(port_range=(9100, 9110))
    worker = grouped()
    port = 9105  # 배포가 provision 에서 잡아 넘기는 포트
    agents.ports.reserve(TEST_DEPLOYMENT, worker.name, port)
    launched = await agents.start(worker, a2a_port=port, deployment=TEST_DEPLOYMENT)
    client.steps = {"create"}
    replacing = asyncio.create_task(agents._replace(launched))  # noqa: SLF001
    try:
        await until(lambda: len(client.held) >= 1)
        replacing.cancel()
        await until(replacing.done, timeout_s=1.0)
        assert agents.engine.pending_cleanups(container_name(TEST_DEPLOYMENT, worker.name, 0))
        await agents.stop(worker.name, deployment=TEST_DEPLOYMENT)
        assert agents.ports.held(TEST_DEPLOYMENT, worker.name) == port, (
            "정리 중인 교체 기동의 포트를 정지가 놓았다"
        )
        client._remove_failures = int(removal_fails)  # noqa: SLF001
    finally:
        client.release()
    await agents.engine.settle_cleanups()

    if removal_fails:
        assert agents.orphans_of(worker.name, deployment=TEST_DEPLOYMENT)
        assert agents.ports.held(TEST_DEPLOYMENT, worker.name) == port, (
            "지우지 못한 컨테이너의 포트를 놓았다"
        )
        await agents.stop(worker.name, deployment=TEST_DEPLOYMENT)
    assert agents.ports.held(TEST_DEPLOYMENT, worker.name) is None
    assert not agents.orphans_of(worker.name, deployment=TEST_DEPLOYMENT)


async def test_a_failed_start_cleans_up_with_the_name_it_chose_even_if_the_table_is_unreadable():
    """기동 실패 정리가 이름 표를 다시 읽지 않는다 — 읽기가 실패해도 원래 실패가 올라가고
    기동 중 기록이 지워진다 (PR #920 리뷰)."""
    from aaestro.runtime.names import ContainerNames, InMemoryNames

    class Unreadable(InMemoryNames):
        def names_of(self, deployment_id: str):
            raise RuntimeError("table unreachable")

    agents = AgentLauncher(
        engine=DockerEngine(client=FakeDockerClient(start_error=RuntimeError("daemon hiccup"))),
        names=ContainerNames(Unreadable()),
    )

    with structlog.testing.capture_logs() as logs, pytest.raises(AaestroError):
        await agents.start(manifest(), deployment=TEST_DEPLOYMENT)

    assert not agents._starting
    assert not agents._admitted
    # 고른 이름을 쓰므로 표를 다시 읽지 않는다 — 정리 추적을 놓쳤다는 WARN 이 없다
    assert not [
        e for e in logs if e["event"] == "failed launch cleanup not tracked; name lookup failed"
    ]


async def test_a_failed_start_keeps_an_orphans_port_when_the_name_table_is_unreadable():
    """기동 실패 정리가 남은 컨테이너의 포트 소유를 이름 표로 확인하지 못하면 포트를 쥔 채 두고
    (WARN), 기동 중 기록은 그래도 내린다 (PR #920 리뷰)."""
    from aaestro.runtime.docker.engine import ContainerHandle
    from aaestro.runtime.names import ContainerNames, InMemoryNames

    class Unreadable(InMemoryNames):
        def names_of(self, deployment_id: str):
            raise RuntimeError("table unreachable")

    worker = manifest()
    agents = AgentLauncher(
        engine=DockerEngine(client=FakeDockerClient(start_error=RuntimeError("daemon hiccup"))),
        names=ContainerNames(Unreadable()),
    )
    agents.ports = A2APortAllocator(port_range=(9100, 9110))
    port = 9105
    agents.ports.reserve(TEST_DEPLOYMENT, worker.name, port)
    left = ContainerHandle(agent=worker.name, container_id="left" + "0" * 20, image="x",
                           control_port=0)  # fmt: skip
    await agents.keep_orphan(
        left, deployment=TEST_DEPLOYMENT, replica=0, manifest=worker, a2a_port=port
    )

    with structlog.testing.capture_logs() as logs, pytest.raises(AaestroError):
        await agents.start(worker, a2a_port=port, deployment=TEST_DEPLOYMENT)

    assert not agents._starting
    assert agents.ports.held(TEST_DEPLOYMENT, worker.name) == port, (
        "소유를 확인하지 못한 포트를 놓았다"
    )
    assert "a2a port kept; name lookup failed" in [e["event"] for e in logs]


def _flaky_names_launcher(**engine_kwargs):
    """이름 표 읽기를 켜고 끌 수 있는 launcher — 조회 실패로 미룬 포트 해제를 본다 (#922)."""
    from aaestro.runtime.names import ContainerNames, InMemoryNames

    class Flaky(InMemoryNames):
        broken = True

        def names_of(self, deployment_id: str):
            if self.broken:
                raise RuntimeError("table unreachable")
            return super().names_of(deployment_id)

    store = Flaky()
    agents = AgentLauncher(
        engine=DockerEngine(client=FakeDockerClient(**engine_kwargs)), names=ContainerNames(store)
    )
    agents.ports = A2APortAllocator(port_range=(9100, 9110))
    agents.ports.reserve(TEST_DEPLOYMENT, manifest().name, 9105)
    return agents, store


async def test_release_if_unowned_lookup_failure_keeps_the_port_and_remembers_it():
    agents, _ = _flaky_names_launcher()

    agents.release_if_unowned(TEST_DEPLOYMENT, manifest().name, 0, 9105)

    assert agents.ports.held(TEST_DEPLOYMENT, manifest().name) == 9105
    assert agents._ports_deferred == {(TEST_DEPLOYMENT, manifest().name, 0, 9105)}


async def test_stop_after_the_name_table_recovers_releases_a_deferred_port():
    agents, store = _flaky_names_launcher()
    agents.release_if_unowned(TEST_DEPLOYMENT, manifest().name, 0, 9105)

    store.broken = False
    await agents.stop(manifest().name, deployment=TEST_DEPLOYMENT)

    assert agents.ports.held(TEST_DEPLOYMENT, manifest().name) is None, "미룬 포트가 영영 남았다"
    assert not agents._ports_deferred


async def test_stop_while_the_name_table_is_still_down_keeps_a_deferred_port():
    agents, _ = _flaky_names_launcher()
    agents.release_if_unowned(TEST_DEPLOYMENT, manifest().name, 0, 9105)

    await agents.stop(manifest().name, deployment=TEST_DEPLOYMENT)

    assert agents.ports.held(TEST_DEPLOYMENT, manifest().name) == 9105
    assert agents._ports_deferred == {(TEST_DEPLOYMENT, manifest().name, 0, 9105)}


async def test_a_new_start_of_the_same_replica_keeps_a_deferred_port_it_now_holds():
    agents, store = _flaky_names_launcher()
    worker = manifest()
    agents.release_if_unowned(TEST_DEPLOYMENT, worker.name, 0, 9105)

    store.broken = False
    launched = await agents.start(worker, a2a_port=9105, deployment=TEST_DEPLOYMENT)

    assert agents.ports.held(TEST_DEPLOYMENT, worker.name) == 9105, (
        "다시 선 레플리카의 포트를 놓았다"
    )
    assert launched.a2a_port == 9105
    assert not agents._ports_deferred


OTHER_DEPLOYMENT = "dep-111111111111"


async def test_a_failed_start_after_the_table_recovers_releases_its_deferred_port():
    """기동 실패 정리 (`not started` 분기 뒤) 도 미룬 포트를 다시 판정한다."""
    agents, store = _flaky_names_launcher(start_error=RuntimeError("daemon hiccup"))
    worker = manifest()
    agents.release_if_unowned(TEST_DEPLOYMENT, worker.name, 0, 9105)

    store.broken = False
    with pytest.raises(AaestroError):
        await agents.start(worker, replica=1, deployment=TEST_DEPLOYMENT)

    assert agents.ports.held(TEST_DEPLOYMENT, worker.name) is None, "미룬 포트가 영영 남았다"
    assert not agents._ports_deferred


async def test_stopping_another_replica_releases_a_deferred_port_of_replica_zero():
    """미룬 항목은 자리를 가리지 않고 다시 판정한다 — `stop(replica=1)` 도 replica 0 의 것을
    놓는다."""
    agents, store = _flaky_names_launcher()
    agents.release_if_unowned(TEST_DEPLOYMENT, manifest().name, 0, 9105)

    store.broken = False
    await agents.stop(manifest().name, deployment=TEST_DEPLOYMENT, replica=1)

    assert agents.ports.held(TEST_DEPLOYMENT, manifest().name) is None
    assert not agents._ports_deferred


@pytest.mark.parametrize("via", ["stop", "start"])
async def test_another_deployment_releases_a_failed_deployments_deferred_port(via):
    """FAILED 배포는 정지 · 기동이 다시 오지 않는다 — 다른 배포의 정지 · 기동이 대신 놓는다."""
    agents, store = _flaky_names_launcher()
    agents.release_if_unowned(TEST_DEPLOYMENT, manifest().name, 0, 9105)

    store.broken = False
    if via == "stop":
        await agents.stop(manifest().name, deployment=OTHER_DEPLOYMENT)
    else:
        await agents.start(manifest(), deployment=OTHER_DEPLOYMENT)

    assert agents.ports.held(TEST_DEPLOYMENT, manifest().name) is None, (
        "끝난 배포의 미룬 포트가 영영 남았다"
    )
    assert (TEST_DEPLOYMENT, manifest().name, 0, 9105) not in agents._ports_deferred


@pytest.mark.parametrize("via", ["replace", "start"])
async def test_another_deployments_retry_keeps_the_port_of_a_slot_being_claimed(via):
    """기동이 넘겨받은 컨테이너를 지운 직후 · `_admitted` 에 오르기 전에 다른 배포의 정지 · 기동이
    미룬 항목을 다시 판정해도 그 포트를 놓지 않는다 — 교체와 평범한 기동 모두 (#922 · PR #970)."""
    from aaestro.runtime.docker.engine import ContainerHandle

    agents, store = _flaky_names_launcher()
    store.broken = False
    worker = manifest()
    slot = (TEST_DEPLOYMENT, worker.name, 0, 9105)
    launched = None
    if via == "replace":
        launched = await agents.start(worker, a2a_port=9105, deployment=TEST_DEPLOYMENT)
    left = ContainerHandle(agent=worker.name, container_id="left" + "0" * 20, image="x",
                           control_port=0)  # fmt: skip
    await agents.keep_orphan(
        left, deployment=TEST_DEPLOYMENT, replica=0, manifest=worker, a2a_port=9105
    )
    in_gap: list[tuple[int | None, bool]] = []
    removed = agents.orphan_removed

    def removed_then_retry(container_id: str, *, release_port: bool = True) -> None:
        removed(container_id, release_port=release_port)
        # 같은 틱에 다른 배포의 정지가 미룬 항목을 다시 판정하는 자리 — 그 정지의 재판정은 동기다
        agents._ports_deferred.add(slot)
        agents._retry_deferred_ports()
        in_gap.append(
            (agents.ports.held(TEST_DEPLOYMENT, worker.name), slot in agents._ports_deferred)
        )

    agents.orphan_removed = removed_then_retry  # type: ignore[method-assign]
    if launched is not None:
        await agents._replace(launched)
    else:
        await agents.start(worker, a2a_port=9105, deployment=TEST_DEPLOYMENT)

    assert in_gap, "기동이 넘겨받은 컨테이너를 지우지 않았다 — 틈을 재현하지 못했다"
    assert all(held == 9105 for held, _ in in_gap), "자리를 쥐러 가는 기동의 포트를 놓았다"
    assert all(kept for _, kept in in_gap), "기동 중이라 미룬 판정을 목록에서 지웠다"
    assert (TEST_DEPLOYMENT, worker.name, 0) in agents.launched
    assert agents.ports.held(TEST_DEPLOYMENT, worker.name) == 9105
    assert not agents._claiming


async def test_a_failed_plain_start_still_releases_the_port_of_the_orphan_it_cleared():
    """자리 기록은 넘겨받은 컨테이너 제거 동안만이다 — 실패한 평범한 기동은 그 포트를 놓는다."""
    from aaestro.runtime.docker.engine import ContainerHandle

    agents, store = _flaky_names_launcher(start_error=RuntimeError("daemon hiccup"))
    store.broken = False
    worker = manifest()
    left = ContainerHandle(agent=worker.name, container_id="left" + "0" * 20, image="x",
                           control_port=0)  # fmt: skip
    await agents.keep_orphan(
        left, deployment=TEST_DEPLOYMENT, replica=0, manifest=worker, a2a_port=9105
    )

    with pytest.raises(AaestroError):
        await agents.start(worker, a2a_port=9105, deployment=TEST_DEPLOYMENT)

    assert agents.ports.held(TEST_DEPLOYMENT, worker.name) is None, "실패한 기동의 포트가 남았다"
    assert not agents._claiming


async def test_a_failed_start_clears_its_starting_record_even_if_port_cleanup_raises(monkeypatch):
    """포트 정리가 넘어져도 기동 중 기록은 내린다 — 남으면 정지 · 토큰 해제가 영영 미뤄진다."""
    from aaestro.runtime.docker.engine import ContainerHandle

    worker = manifest()
    agents = AgentLauncher(
        engine=DockerEngine(client=FakeDockerClient(start_error=RuntimeError("daemon hiccup")))
    )
    agents.ports = A2APortAllocator(port_range=(9100, 9110))
    agents.ports.reserve(TEST_DEPLOYMENT, worker.name, 9105)
    left = ContainerHandle(agent=worker.name, container_id="left" + "0" * 20, image="x",
                           control_port=0)  # fmt: skip
    await agents.keep_orphan(
        left, deployment=TEST_DEPLOYMENT, replica=0, manifest=worker, a2a_port=9105
    )

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("port cleanup failed")

    monkeypatch.setattr(agents, "release_if_unowned", boom)
    with pytest.raises(RuntimeError):
        await agents.start(worker, a2a_port=9105, deployment=TEST_DEPLOYMENT)

    assert not agents._starting


async def _fails_when_cancelled(started: asyncio.Event) -> None:
    started.set()
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        raise RuntimeError("cleanup failed") from None


@pytest.mark.parametrize("table", ["_restarts", "_monitors"])
async def test_stopping_a_task_that_fails_while_cancelled_still_drops_it(table, monkeypatch):
    """끊는 중 다른 예외로 끝난 태스크도 표에서 빠진다 — 정리가 그 예외로 건너뛰지 않는다 (#813)."""
    from types import SimpleNamespace

    import structlog

    from aaestro.runtime import launcher as launcher_module

    monkeypatch.setattr(launcher_module, "log", structlog.get_logger("test"))
    agents = launcher()
    key = (TEST_DEPLOYMENT, ECHO, 0)
    started = asyncio.Event()
    task = asyncio.create_task(_fails_when_cancelled(started))
    await started.wait()
    getattr(agents, table)[key] = task

    with structlog.testing.capture_logs() as logs:
        if table == "_restarts":
            await agents._cancel_restart(key)  # noqa: SLF001
        else:
            launched = SimpleNamespace(deployment=key[0], agent=key[1], replica=key[2])
            await agents._unwatch(launched)  # noqa: SLF001

    assert key not in getattr(agents, table)
    assert task.done()
    [warning] = [e for e in logs if e["event"] == "agent task failed while stopping"]
    assert warning["log_level"] == "warning"
    assert (warning["agent"], warning["replica"]) == (ECHO, 0)
    assert warning["exception_type"] == "RuntimeError"


async def _fails_when_cleanup_is_cut(cleaning: asyncio.Event) -> None:
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        cleaning.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("cleanup interrupted") from None


@pytest.mark.parametrize("table", ["_restarts", "_monitors"])
async def test_outer_cancel_is_not_swallowed_when_the_task_fails_in_cleanup(table):
    """기다리는 중 바깥 취소가 오고 태스크가 일반 예외로 끝나도 취소가 올라오고 표에 남는다."""
    from types import SimpleNamespace

    agents = launcher()
    key = (TEST_DEPLOYMENT, ECHO, 0)
    cleaning = asyncio.Event()
    task = asyncio.create_task(_fails_when_cleanup_is_cut(cleaning))
    await asyncio.sleep(0)
    getattr(agents, table)[key] = task

    if table == "_restarts":
        stopping = asyncio.create_task(agents._cancel_restart(key))  # noqa: SLF001
    else:
        launched = SimpleNamespace(deployment=key[0], agent=key[1], replica=key[2])
        stopping = asyncio.create_task(agents._unwatch(launched))  # noqa: SLF001
    await cleaning.wait()
    stopping.cancel()

    with pytest.raises(asyncio.CancelledError):
        await stopping
    assert task.done()
    assert key in getattr(agents, table)


async def test_a_start_canceled_while_naming_its_replica_waits_for_the_name_write():
    """이름 표 쓰기가 도는 사이 끊겨도 쓰기가 끝난 뒤에 끊긴다 (#996) — 되감기의 drop_names 가
    늦은 쓰기보다 먼저 와 끝난 배포의 이름 행이 되살아나지 않게."""
    from aaestro.runtime.names import ContainerNames, InMemoryNames

    class HeldNames(InMemoryNames):
        def __init__(self) -> None:
            super().__init__()
            self.entered, self.release = threading.Event(), threading.Event()

        def ensure_name(self, row):
            self.entered.set()
            self.release.wait(30)
            return super().ensure_name(row)

    names = HeldNames()
    agents = AgentLauncher(
        engine=DockerEngine(client=FakeDockerClient()), names=ContainerNames(names)
    )
    starting = asyncio.create_task(agents.start(manifest(), deployment=TEST_DEPLOYMENT))
    await until(names.entered.is_set)

    try:
        starting.cancel()
        await spin(5)
        assert not starting.done(), "이름 쓰기가 끝나기 전에 취소가 올라왔다"
    finally:
        names.release.set()  # 단언이 실패해도 막힌 worker 를 30초 붙잡지 않는다
    with pytest.raises(asyncio.CancelledError):
        await starting


def _a2a_worker(name: str = "worker") -> AgentManifest:
    return grouped(name).model_copy(
        update={
            "spec": grouped(name).spec.model_copy(
                update={"a2a": grouped(name).spec.a2a.model_copy(update={"enabled": True})}
            )
        }
    )


def _port_launcher(client: FakeDockerClient | None = None, **kwargs: object) -> AgentLauncher:
    agents = AgentLauncher(engine=DockerEngine(client=client or FakeDockerClient()), **kwargs)  # type: ignore[arg-type]
    agents.ports = A2APortAllocator(port_range=(9100, 9110))
    return agents


async def test_a_failed_start_returns_the_port_it_allocated_itself():
    """#1125 — 스스로 할당한 포트는 엔진 기동이 실패하면 반납한다."""
    agents = _port_launcher(FakeDockerClient(start_error=RuntimeError("daemon hiccup")))

    with pytest.raises(AaestroError):
        await agents.start(_a2a_worker(), deployment=TEST_DEPLOYMENT)

    assert agents.ports.held(TEST_DEPLOYMENT, "worker") is None, "스스로 할당한 포트가 남았다"


async def test_a_quota_refused_start_holds_no_port():
    groups = {"research": quota_group(max_agents=1)}
    agents = _port_launcher(groups=groups.get)
    await agents.start(_a2a_worker(), deployment=TEST_DEPLOYMENT)

    with pytest.raises(AaestroError) as excinfo:
        await agents.start(_a2a_worker(), replica=1, deployment=TEST_DEPLOYMENT)

    assert excinfo.value.code == ErrorCode.RT_006
    assert agents.ports.held(TEST_DEPLOYMENT, "worker", replica=1) is None
    await agents.stop_all()


async def test_a_cancelled_start_returns_the_port_it_allocated_itself():
    from aaestro.runtime.names import ContainerNames, InMemoryNames

    class HeldNames(InMemoryNames):
        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def ensure_name(self, row):
            self.entered.set()
            self.release.wait(30)
            return super().ensure_name(row)

    names = HeldNames()
    agents = _port_launcher(names=ContainerNames(names))
    starting = asyncio.create_task(agents.start(_a2a_worker(), deployment=TEST_DEPLOYMENT))
    await until(names.entered.is_set)
    assert agents.ports.held(TEST_DEPLOYMENT, "worker") is not None
    try:
        starting.cancel()
        await spin(5)
    finally:
        names.release.set()
    with pytest.raises(asyncio.CancelledError):
        await starting

    assert agents.ports.held(TEST_DEPLOYMENT, "worker") is None, "취소된 기동의 포트가 남았다"


async def test_a_failed_start_keeps_a_port_the_slot_already_held():
    """같은 자리가 미리 쥔 포트는 allocate 가 그대로 돌려줘도 놓지 않는다."""
    worker = _a2a_worker()
    agents = _port_launcher(FakeDockerClient(start_error=RuntimeError("daemon hiccup")))
    agents.ports.reserve(TEST_DEPLOYMENT, worker.name, 9105)  # 호출자 · 재부착이 미리 잡은 몫

    with pytest.raises(AaestroError):
        await agents.start(worker, deployment=TEST_DEPLOYMENT)

    assert agents.ports.held(TEST_DEPLOYMENT, worker.name) == 9105


# --- 실패한 기동의 이름 조회는 루프 밖 (#1192) -------------------------------------

LOOKUP_HANG_GUARD_S = (
    30  # 정상 경로는 기다리지 않는다 — 막힌 스레드가 테스트를 붙잡지 않게 하는 상한
)


def _a2a_manifest() -> AgentManifest:
    doc = yaml.safe_load((REPO_ROOT / "agents" / ECHO / "manifest.yaml").read_text("utf-8"))
    doc["spec"]["a2a"]["enabled"] = True
    return AgentManifest.model_validate(doc)


def _held_lookup_launcher():
    """이름 표 조회 (``names_of``) 가 처음 한 번 스레드에서 서는, 기동이 늘 실패하는 launcher."""
    from aaestro.runtime.names import ContainerNames, InMemoryNames

    class HeldLookups(InMemoryNames):
        def __init__(self) -> None:
            super().__init__()
            self.holding = False
            self.entered, self.release = threading.Event(), threading.Event()

        def names_of(self, deployment_id: str):
            if not self.entered.is_set():
                self.holding = True
                self.entered.set()
                self.release.wait(LOOKUP_HANG_GUARD_S)
                self.holding = False
            return super().names_of(deployment_id)

    table = HeldLookups()
    agents = AgentLauncher(
        engine=DockerEngine(client=FakeDockerClient(start_error=RuntimeError("daemon hiccup"))),
        names=ContainerNames(table),
    )
    agents.ports = A2APortAllocator(port_range=(9100, 9110))
    return agents, table


async def test_a_failed_start_looks_up_its_name_off_the_loop():
    """실패한 기동이 놓을 포트의 주인을 이름 표로 확인하는 동안 다른 코루틴이 돈다."""
    agents, table = _held_lookup_launcher()
    worker = _a2a_manifest()
    starting = asyncio.create_task(agents.start(worker, deployment=TEST_DEPLOYMENT))
    await until(table.entered.is_set)
    await asyncio.create_task(asyncio.sleep(0))
    await spin(5)
    assert table.holding, "the name lookup ran on the loop thread"
    assert not starting.done()
    table.release.set()

    with pytest.raises(AaestroError):
        await starting
    assert agents.ports.held(TEST_DEPLOYMENT, worker.name) is None
    assert not agents._starting
    assert not agents._admitted


async def test_a_failed_start_canceled_during_its_name_lookup_still_finishes_its_cleanup():
    """조회를 기다리다 끊겨도 정리 (자리 · 포트 · 기동 기록) 를 다 마친 뒤에 취소가 올라간다."""
    agents, table = _held_lookup_launcher()
    worker = _a2a_manifest()
    starting = asyncio.create_task(agents.start(worker, deployment=TEST_DEPLOYMENT))
    await until(table.entered.is_set)

    starting.cancel()
    await spin(5)
    assert not starting.done(), "조회가 끝나기 전에 취소가 올라왔다"
    table.release.set()
    with pytest.raises(asyncio.CancelledError):
        await starting

    assert not agents._admitted
    assert not agents._starting
    assert agents.ports.held(TEST_DEPLOYMENT, worker.name) is None, "포트를 놓지 않았다"


async def test_a_failed_start_whose_name_lookup_fails_defers_its_port_without_reading_on_the_loop():
    """스레드의 조회가 넘어지면 루프에서 이름 표를 다시 읽지 않는다 — 포트는 미뤄진다 (qa #1192).

    다시 읽으면 느리게 실패하는 저장소가 그동안 루프를 세운다."""
    from aaestro.runtime.names import ContainerNames, InMemoryNames

    loop_thread = threading.get_ident()
    reads: list[int] = []

    class Unreadable(InMemoryNames):
        def names_of(self, deployment_id: str):
            reads.append(threading.get_ident())
            raise RuntimeError("table unreachable")

    agents = AgentLauncher(
        engine=DockerEngine(client=FakeDockerClient(start_error=RuntimeError("daemon hiccup"))),
        names=ContainerNames(Unreadable()),
    )
    agents.ports = A2APortAllocator(port_range=(9100, 9110))
    worker = _a2a_manifest()

    with structlog.testing.capture_logs() as logs, pytest.raises(AaestroError):
        await agents.start(worker, deployment=TEST_DEPLOYMENT)

    assert reads, "조회가 일어나지 않았다 — 대역이 헛돌았다"
    assert loop_thread not in reads, "이름 표를 루프에서 다시 읽었다"
    port = agents.ports.held(TEST_DEPLOYMENT, worker.name)
    assert port is not None, "소유를 확인하지 못한 포트를 놓았다"
    assert (TEST_DEPLOYMENT, worker.name, 0, port) in agents._ports_deferred
    assert "a2a port kept; name lookup failed" in [e["event"] for e in logs]
    assert not agents._starting
    assert not agents._admitted


async def test_a_start_canceled_during_its_name_lookup_raises_the_cancel_even_if_cleanup_fails(
    monkeypatch,
):
    """조회 중 미룬 취소는 정리가 넘어져도 올라간다 — 정리 예외가 취소를 가리지 않는다."""
    agents, table = _held_lookup_launcher()
    worker = _a2a_manifest()

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("port cleanup failed")

    monkeypatch.setattr(agents, "release_if_unowned", boom)
    starting = asyncio.create_task(agents.start(worker, deployment=TEST_DEPLOYMENT))
    await until(table.entered.is_set)

    starting.cancel()
    await spin(5)
    assert not starting.done(), "조회가 끝나기 전에 취소가 올라왔다"
    table.release.set()
    with pytest.raises(asyncio.CancelledError) as excinfo:
        await starting

    assert isinstance(excinfo.value.__cause__, RuntimeError), "정리 예외가 원인으로 남지 않았다"
    assert not agents._admitted
    assert not agents._starting


async def test_a_failed_name_lookup_still_rejudges_ports_deferred_earlier_for_the_same_replica(
    monkeypatch,
):
    """조회가 넘어진 기동은 방금 미룬 포트만 건너뛴다 — 같은 자리에 앞서 미뤄 둔 포트는 예전처럼
    다시 판정한다 (qa #1192)."""
    from aaestro.runtime.names import ContainerNames, InMemoryNames

    class Unreadable(InMemoryNames):
        def names_of(self, deployment_id: str):
            raise RuntimeError("table unreachable")

    agents = AgentLauncher(
        engine=DockerEngine(client=FakeDockerClient(start_error=RuntimeError("daemon hiccup"))),
        names=ContainerNames(Unreadable()),
    )
    agents.ports = A2APortAllocator(port_range=(9100, 9110))
    worker = _a2a_manifest()
    earlier = 9109  # 앞선 조회 실패로 미뤄 둔 같은 자리의 포트
    agents._ports_deferred.add((TEST_DEPLOYMENT, worker.name, 0, earlier))
    real = agents.release_if_unowned
    judged: list[int] = []

    def recorded(deployment, agent, replica, port, **kwargs) -> None:
        judged.append(port)
        real(deployment, agent, replica, port, **kwargs)

    monkeypatch.setattr(agents, "release_if_unowned", recorded)

    with pytest.raises(AaestroError):
        await agents.start(worker, deployment=TEST_DEPLOYMENT)

    fresh = agents.ports.held(TEST_DEPLOYMENT, worker.name)
    assert fresh is not None and fresh != earlier
    assert earlier in judged, "앞서 미뤄 둔 포트를 다시 판정하지 않았다"
    assert judged.count(fresh) == 1, "방금 미룬 포트를 곧바로 다시 판정했다"
