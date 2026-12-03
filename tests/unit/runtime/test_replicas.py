"""Launching and routing across an agent's replicas.

01 Scalability 는 동일 manifest 의 N replica 기동과 그 사이의 round-robin
라우팅을 규정하는데, **둘 다 불가능했다** (#212):

- `AgentLauncher` 가 이름만으로 핸들을 잡아 두 번째 레플리카를 거부했다
- 라우터 클래스를 프로덕션에서 만드는 곳이 없었다 — 라우팅은 `AgentLauncher.route` 가 맡고,
  쓰이지 않던 클래스는 #319 에서 지웠다

health-aware 라우팅은 `AgentLifecycle` 이 돌아야 성립한다 (#213) — 여기서는
기동된 레플리카 위에서 분산한다.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.manifest import AgentManifest
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.ports import A2APortAllocator
from aaestro.runtime.spec import A2A_PORT_ENV
from tests.fixtures.builders import TEST_DEPLOYMENT
from tests.fixtures.fake_docker import FakeDockerClient

REPO_ROOT = Path(__file__).resolve().parents[3]


def manifest(*, a2a: bool = False) -> AgentManifest:
    raw = yaml.safe_load((REPO_ROOT / "agents" / "echo" / "manifest.yaml").read_text("utf-8"))
    raw["spec"]["a2a"]["enabled"] = a2a
    return AgentManifest.model_validate(raw)


def launcher(client: FakeDockerClient, *, ports: bool = False) -> AgentLauncher:
    return AgentLauncher(
        engine=DockerEngine(client=client),
        ports=A2APortAllocator(port_range=(9100, 9199)) if ports else None,
    )


async def launch_replicas(agents: AgentLauncher, count: int) -> None:
    for replica in range(count):
        await agents.start(manifest(), replica=replica, deployment=TEST_DEPLOYMENT)


# --- 기동 -------------------------------------------------------------------


async def test_several_replicas_of_one_agent_launch():
    """#212 — 이름 하나로 잡아 두 번째가 거부됐다."""
    client = FakeDockerClient()
    agents = launcher(client)

    await launch_replicas(agents, 3)

    assert len(agents.replicas_of("echo")) == 3
    assert len(client.created) == 3


async def test_replicas_get_distinct_container_names():
    """이름이 겹치면 두 번째 기동이 Docker 쪽에서 막힌다."""
    client = FakeDockerClient()
    agents = launcher(client)

    await launch_replicas(agents, 2)

    names = [created["name"] for created in client.created]
    assert len(set(names)) == 2


async def test_the_same_replica_twice_is_still_rejected():
    """덮어쓰면 첫 컨테이너가 미아가 된다 — 그 방어는 유지된다."""
    client = FakeDockerClient()
    agents = launcher(client)
    await agents.start(manifest(), deployment=TEST_DEPLOYMENT)

    with pytest.raises(AaestroError) as excinfo:
        await agents.start(manifest(), replica=0, deployment=TEST_DEPLOYMENT)

    assert excinfo.value.code == ErrorCode.RT_010
    assert len(client.created) == 1


async def test_replicas_get_distinct_a2a_ports():
    """같은 포트를 두 컨테이너가 열면 한쪽이 조용히 기동에 실패한다."""
    client = FakeDockerClient()
    agents = launcher(client, ports=True)

    for replica in range(2):
        await agents.start(manifest(a2a=True), replica=replica, deployment=TEST_DEPLOYMENT)

    ports = [created["environment"][A2A_PORT_ENV] for created in client.created]
    assert len(set(ports)) == 2


# --- 라우팅 -----------------------------------------------------------------


async def test_routing_spreads_across_replicas():
    """01 — runtime 이 replica 간 round-robin 으로 라우팅한다."""
    agents = launcher(FakeDockerClient())
    await launch_replicas(agents, 3)

    picked = [agents.route("echo") for _ in range(6)]

    # 세 레플리카가 각각 두 번씩 — 한쪽으로 쏠리면 분산이 아니다
    assert len({id(client) for client in picked}) == 3
    assert picked[0] is picked[3]


async def test_routing_a_single_replica_always_returns_it():
    agents = launcher(FakeDockerClient())
    await agents.start(manifest(), deployment=TEST_DEPLOYMENT)

    assert agents.route("echo") is agents.route("echo")


async def test_routing_an_unlaunched_agent_fails_loudly():
    """부를 대상이 없으면 그것이 드러나야 한다 — 조용히 None 을 주면 안 된다."""
    agents = launcher(FakeDockerClient())

    with pytest.raises(AaestroError) as excinfo:
        agents.route("absent")

    assert excinfo.value.code == ErrorCode.RT_009
    assert excinfo.value.retryable


# --- 정지 -------------------------------------------------------------------


async def test_stopping_one_replica_leaves_the_others():
    """레플리카 하나의 교체가 나머지를 죽이면 무중단이 아니다."""
    agents = launcher(FakeDockerClient())
    await launch_replicas(agents, 3)

    await agents.stop("echo", replica=1, deployment=TEST_DEPLOYMENT)

    assert [item.replica for item in agents.replicas_of("echo")] == [0, 2]


async def test_stopping_a_replica_that_is_not_listed_stops_nothing():
    """#493 — 없는 레플리카를 지정하면 그 에이전트의 **모든** 레플리카로 떨어졌다.

    되감기 (`deployments._rollback`) 가 이미 정리된 레플리카를 다시 멈추면 살아 있는 형제가 죽는다.
    """
    client = FakeDockerClient()
    agents = launcher(client)
    await launch_replicas(agents, 2)

    await agents.stop("echo", replica=5, deployment=TEST_DEPLOYMENT)

    assert [item.replica for item in agents.replicas_of("echo")] == [0, 1]
    assert client.removed == []
    assert agents.issuer.known(TEST_DEPLOYMENT, "echo")


async def test_stopping_one_replica_keeps_the_token():
    """토큰은 에이전트 단위다 — 하나 멈췄다고 버리면 나머지가 401 이 된다."""
    agents = launcher(FakeDockerClient())
    await launch_replicas(agents, 2)

    await agents.stop("echo", replica=0, deployment=TEST_DEPLOYMENT)

    assert agents.issuer.known(TEST_DEPLOYMENT, "echo")


async def test_stopping_the_agent_stops_every_replica():
    """02 의 drain 은 에이전트 단위다 — 기본은 전부다."""
    agents = launcher(FakeDockerClient())
    await launch_replicas(agents, 3)

    await agents.stop("echo", deployment=TEST_DEPLOYMENT)

    assert not agents.replicas_of("echo")
    assert not agents.issuer.known(TEST_DEPLOYMENT, "echo")


async def test_a_stopped_replica_returns_its_port():
    """회수하지 않으면 재기동을 반복하는 운영에서 범위가 조용히 마른다."""
    client = FakeDockerClient()
    allocator = A2APortAllocator(port_range=(9100, 9199))
    agents = AgentLauncher(engine=DockerEngine(client=client), ports=allocator)
    for replica in range(2):
        await agents.start(manifest(a2a=True), replica=replica, deployment=TEST_DEPLOYMENT)

    await agents.stop("echo", replica=1, deployment=TEST_DEPLOYMENT)

    assert set(allocator.assigned) == {f"{TEST_DEPLOYMENT}/echo/0"}


async def test_routing_skips_a_stopped_replica():
    """정지한 레플리카로 계속 보내면 그 태스크가 전부 실패한다."""
    agents = launcher(FakeDockerClient())
    await launch_replicas(agents, 2)
    survivor = agents.replicas_of("echo")[0].client
    await agents.stop("echo", replica=1, deployment=TEST_DEPLOYMENT)

    assert [agents.route("echo") for _ in range(3)] == [survivor] * 3


# --- task_id 로 고정하는 라우팅 (#743) ---------------------------------------------


async def test_routing_by_key_sends_the_same_task_to_the_same_replica():
    """재개가 보낸 같은 task_id 가 옛 실행을 받은 레플리카로 가야 agentd 가 둘을 합친다."""
    agents = launcher(FakeDockerClient())
    await launch_replicas(agents, 2)

    picked = {agents.route("echo", key="task-1") for _ in range(4)}

    assert len(picked) == 1


async def test_routing_by_key_spreads_different_tasks():
    agents = launcher(FakeDockerClient())
    await launch_replicas(agents, 2)

    picked = {id(agents.route("echo", key=f"task-{i}")) for i in range(32)}

    assert len(picked) == 2


async def test_routing_by_key_is_the_same_in_another_process():
    """재개하는 쪽은 다른 프로세스다 — 같은 레플리카 집합이면 같은 번호를 고른다."""
    first, second = launcher(FakeDockerClient()), launcher(FakeDockerClient())
    await launch_replicas(first, 3)
    await launch_replicas(second, 3)

    def replica(agents: AgentLauncher, key: str) -> int:
        client = agents.route("echo", key=key)
        return next(r.replica for r in agents.replicas_of("echo") if r.client is client)

    assert [replica(first, f"t-{i}") for i in range(16)] == [
        replica(second, f"t-{i}") for i in range(16)
    ]


async def test_routing_by_key_moves_only_the_keys_of_a_gone_replica():
    """rendezvous — 레플리카 하나가 빠지면 다른 레플리카에 있던 키는 그대로다."""
    agents = launcher(FakeDockerClient())
    await launch_replicas(agents, 3)
    before = {f"t-{i}": agents.route("echo", key=f"t-{i}") for i in range(32)}
    gone = agents.replicas_of("echo")[2].client
    await agents.stop("echo", replica=2, deployment=TEST_DEPLOYMENT)

    after = {key: agents.route("echo", key=key) for key in before}

    assert all(after[key] is client for key, client in before.items() if client is not gone)
    assert gone not in after.values()
