"""배포가 매니페스트 `runtime.replicas` 만큼 레플리카를 띄운다 (#853 · #816).

fixture 와 헬퍼는 `test_deployments` 의 것을 쓴다 — 같은 작업 공간 · 대역에서 레플리카 수만 바꾼다.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from aaestro.core.errors import AaestroError
from aaestro.runtime.deployments import DeploymentStatus
from aaestro.runtime.spec import A2A_PEERS_ENV, A2A_PORT_ENV, container_name
from tests.fixtures.builders import is_container
from tests.fixtures.waiting import until
from tests.unit.runtime.test_deployments import (  # noqa: F401 — fixture
    ALPHA,
    BETA,
    FIRST,
    GAMMA,
    PERMISSION_AGENT,
    PERMISSIONS,
    SECOND,
    TWO,
    WIRED,
    TrackingDocker,
    agent_doc,
    docker,
    env_of,
    graph_doc,
    healthy,
    manager,
    quota_workspace,
    refused_at_launch,
    running,
    spy_sidecars,
    wired_manager,
    wired_workspace,
    with_access,
    workspace,
    write,
)
from tests.unit.runtime.test_launcher import HeldClient


def replicated(root: Path, name: str, replicas: int, **runtime: object) -> None:
    """그 에이전트 선언의 레플리카 수 (와 runtime 필드) 만 바꾼다 — A2A 선언은 지킨다."""
    import yaml

    path = root / "agents" / name / "manifest.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else agent_doc(name)
    doc["spec"]["runtime"].update(runtime, replicas=replicas)
    write(path, doc)


def with_sidecar(root: Path, name: str) -> None:
    import yaml

    path = root / "agents" / name / "manifest.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["spec"]["mcp"] = {
        "servers": [
            {
                "name": "search",
                "transport": "streamable-http",
                "sidecar": {
                    "image": "mcp/search:0.3.0",
                    "resources": {"cpu": "0.05", "memory": "64Mi"},
                },
            }
        ]
    }
    write(path, doc)


class FailingCreate(TrackingDocker):
    """``fail_at`` 번째 에이전트 컨테이너 생성만 실패한다 — 사이드카 생성은 세지 않는다."""

    def __init__(self, fail_at: int) -> None:
        super().__init__()
        self.fail_at = fail_at
        self.agent_creates = 0

    def create(self, **kwargs):
        if "aaestro.replica" in (kwargs.get("labels") or {}):
            self.agent_creates += 1
            if self.agent_creates == self.fail_at:
                raise RuntimeError("create failed")
        return super().create(**kwargs)


async def test_replicas_all_launch_with_one_sidecar(manager, docker, workspace, monkeypatch):  # noqa: F811
    replicated(workspace, ALPHA, 3)
    with_sidecar(workspace, ALPHA)
    sidecars = spy_sidecars(monkeypatch)

    record = await manager.deploy(TWO)

    assert record.status == DeploymentStatus.READY
    assert sorted((a.name, a.replica) for a in record.agents) == sorted(
        [(ALPHA, 0), (ALPHA, 1), (ALPHA, 2), (BETA, 0)]
    )
    agents = [c for c in docker.created if "aaestro.replica" in c["labels"]]
    assert len(agents) == 4
    alphas = [c for c in agents if c["labels"]["aaestro.agent"] == ALPHA]
    assert all(is_container(c, ALPHA, r) for c, r in zip(alphas, (0, 1, 2), strict=False))
    assert sidecars.count(ALPHA) == 1, "사이드카는 (배포, 에이전트) 당 하나다"
    await manager.launcher.stop_all()


async def test_replicas_ports_and_peers(workspace, docker, healthy):  # noqa: F811
    wired_workspace(workspace)
    replicated(workspace, ALPHA, 3)
    deployer = wired_manager(workspace, docker)

    record = await deployer.deploy(WIRED)

    ports = {
        r: int(c["environment"][A2A_PORT_ENV])
        for r in range(3)
        for c in docker.created
        if is_container(c, ALPHA, r)
    }
    assert len(set(ports.values())) == 3, ports
    recorded = {a.replica: a.a2a_port for a in record.agents if a.name == ALPHA}
    assert recorded == ports
    # 호출자는 레플리카 전부를 레플리카 순서로 받는다 (#853) — 재시작도 같은 값을 다시 만든다
    expected = f"{ALPHA}=" + "|".join(
        f"{container_name(record.deployment_id, ALPHA, r)}:{ports[r]}" for r in range(3)
    )
    assert env_of(docker, BETA)[A2A_PEERS_ENV] == expected
    restart = deployer._restart_args_of(record, stewards={})  # noqa: SLF001
    assert restart[BETA]["secrets"][A2A_PEERS_ENV] == expected
    await deployer.launcher.stop_all()


async def test_duplicate_connections_to_one_callee_list_it_once(workspace, docker, healthy):  # noqa: F811
    """같은 에이전트 쌍을 노드 id 만 달리 두 번 이어도 (03 Rule 9) 피호출자는 peers 에 한 번이다.

    agentd 의 parse_peers 는 중복 이름을 CFG_001 로 거절한다 — 두 번 실리면 유효한 그래프의
    호출자가 뜨지 않는다.
    """
    from aaestro.agentd.a2a_server import parse_peers

    wired_workspace(workspace)
    replicated(workspace, ALPHA, 2)
    graph = graph_doc(WIRED, [ALPHA, BETA, ALPHA])
    # 노드 id 는 promptset 템플릿 이름이다 — 세 번째 노드는 default 템플릿을 쓴다
    graph["spec"]["nodes"][2]["id"] = "default"
    graph["spec"]["edges"][2:] = [
        {"from": "n1", "to": "default"},
        {"from": "default", "to": "END"},
    ]
    graph["spec"]["connections"] = [
        {"caller": "n1", "callee": "n0"},
        {"caller": "n1", "callee": "default"},
    ]
    write(workspace / "graphs" / f"{WIRED}.yaml", graph)
    deployer = wired_manager(workspace, docker)

    record = await deployer.deploy(WIRED)

    declared = env_of(docker, BETA)[A2A_PEERS_ENV]
    assert [entry.partition("=")[0] for entry in declared.split(",")] == [ALPHA]
    assert len(parse_peers(declared)[ALPHA]) == 2
    restart = deployer._restart_args_of(record, stewards={})  # noqa: SLF001
    assert restart[BETA]["secrets"][A2A_PEERS_ENV] == declared
    await deployer.launcher.stop_all()


async def test_replicas_over_quota_refused(manager, docker, workspace, monkeypatch):  # noqa: F811
    """한 몫 (0.4) 은 들어가고 세 몫 (1.2) 은 넘는다 — 떠 있는 alpha 1.0 + 1.2 > 2.0."""
    quota_workspace(workspace)
    await manager.deploy(FIRST)
    replicated(workspace, ALPHA, 1, resources={"cpu": "0.5", "memory": "256Mi"})
    replicated(workspace, BETA, 3, resources={"cpu": "0.4", "memory": "256Mi"})
    with_sidecar(workspace, BETA)
    sidecars = spy_sidecars(monkeypatch)

    await refused_at_launch(manager, SECOND)

    assert len(docker.created) == 1, "quota 를 넘는 레플리카가 만들어졌다"
    assert sidecars == [], "quota 에 걸리는 기동의 사이드카를 세우려 했다"
    held = [k for k in manager.launcher._reserved if k[1] == BETA]  # noqa: SLF001
    assert held == [], "거절된 기동의 예약이 남았다"
    assert not [k for k in manager.launcher.sidecars_reserved if k[1] == BETA]
    await manager.launcher.stop_all()


async def test_replicas_one_fails_rolls_back(workspace, healthy):  # noqa: F811
    wired_workspace(workspace)
    replicated(workspace, ALPHA, 3)
    client = FailingCreate(fail_at=3)  # 레플리카 0 · 1 은 뜨고 2 가 실패한다
    deployer = wired_manager(workspace, client)

    with pytest.raises(AaestroError):
        await deployer.deploy(WIRED)

    (record,) = deployer.deployments()
    assert record.status == DeploymentStatus.FAILED
    assert running(client) == [], "되감기가 앞서 뜬 레플리카를 지우지 않았다"
    assert deployer.launcher.launched == {}
    assert deployer.launcher.ports is not None
    assert deployer.launcher.ports.assigned == {}, "되감기가 레플리카 포트를 놓지 않았다"
    assert deployer.launcher._reserved == {}  # noqa: SLF001
    await deployer.launcher.stop_all()


async def test_replicas_one_settling_is_lost(workspace, healthy):  # noqa: F811
    """레플리카 1 의 정리가 엔진에 남은 되감기는 FAILED 가 아니라 LOST 다 (#686)."""
    wired_workspace(workspace)
    replicated(workspace, ALPHA, 2)
    client = HeldClient("create")
    deployer = wired_manager(workspace, client)  # type: ignore[arg-type]
    deployer.launcher.engine.cancel_wait_s = 0.01
    deploying = asyncio.create_task(deployer.deploy(WIRED))
    try:
        await until(lambda: len(client.held) >= 1)
        client.held[0].set()  # 레플리카 0 은 뜬다
        await until(lambda: len(client.held) >= 2)  # 레플리카 1 의 생성이 붙잡혔다
        deploying.cancel()
        await until(deploying.done, timeout_s=1.0)
        (record,) = deployer.deployments()
        assert deployer.launcher.engine.pending_cleanups(
            container_name(record.deployment_id, ALPHA, 1)
        )
        assert record.status == DeploymentStatus.LOST
    finally:
        client.release()
    await deployer.launcher.engine.settle_cleanups()
    await deployer.launcher.stop_all()


def a2a_on(root: Path, name: str) -> None:
    import yaml

    path = root / "agents" / name / "manifest.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["spec"]["a2a"] = {"enabled": True}
    write(path, doc)


def ports_of(deployer, deployment_id: str) -> dict[str, int]:
    assert deployer.launcher.ports is not None
    return {k: p for k, p in deployer.launcher.ports.assigned.items() if deployment_id in k}


async def test_replicas_quota_refusal_returns_ports(workspace, docker, healthy):  # noqa: F811
    """포트를 다 잡고 레플리카 예약에서 RT_006 — 1..N-1 포트도 돌려준다 (`_release_ports`)."""
    quota_workspace(workspace)
    deployer = wired_manager(workspace, docker)
    await deployer.deploy(FIRST)
    replicated(workspace, ALPHA, 1, resources={"cpu": "0.5", "memory": "256Mi"})
    replicated(workspace, BETA, 3, resources={"cpu": "0.4", "memory": "256Mi"})
    a2a_on(workspace, BETA)

    await refused_at_launch(deployer, SECOND)

    (second,) = [r for r in deployer.deployments() if r.graph == SECOND]
    assert ports_of(deployer, second.deployment_id) == {}, "거절된 기동의 레플리카 포트가 남았다"
    assert not [k for k in deployer.launcher._reserved if k[1] == BETA]  # noqa: SLF001
    assert not [k for k in deployer.launcher.sidecars_reserved if k[1] == BETA]
    await deployer.launcher.stop_all()


async def test_replicas_wiring_failure_returns_ports(workspace, docker, healthy, monkeypatch):  # noqa: F811
    """포트를 다 잡은 뒤 배선 (`_provision`) 이 실패하면 새로 잡은 레플리카 포트를 전부 돌려준다."""
    from aaestro.runtime.deployments import DeploymentManager

    wired_workspace(workspace)
    replicated(workspace, ALPHA, 3)

    def broken(self, *args, **kwargs):
        raise RuntimeError("wiring failed")

    monkeypatch.setattr(DeploymentManager, "_provision", broken)
    deployer = wired_manager(workspace, docker)

    with pytest.raises(RuntimeError):
        await deployer.deploy(WIRED)

    assert deployer.launcher.ports is not None
    assert deployer.launcher.ports.assigned == {}, "배선 실패 뒤 레플리카 포트가 남았다"
    assert deployer.launcher._reserved == {}  # noqa: SLF001
    assert deployer.launcher.sidecars_reserved == {}
    assert docker.created == []
    await deployer.launcher.stop_all()


async def test_replicas_health_timeout_names_each_agent_once(manager, workspace, monkeypatch):  # noqa: F811
    """준비되지 않은 레플리카 셋은 RT_002 의 ``pending`` 에 에이전트 이름 한 번이다."""
    from aaestro.core.agent import HealthState, HealthStatus
    from aaestro.core.errors import ErrorCode
    from aaestro.runtime.control import ControlClient

    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    monkeypatch.setattr(ControlClient, "health", sick)
    replicated(workspace, ALPHA, 3)
    manager.ready_timeout_s = 0.0  # 첫 확인에서 기한이 지난다

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(TWO)

    assert excinfo.value.code == ErrorCode.RT_002
    assert excinfo.value.details["pending"] == [ALPHA, BETA]
    await manager.launcher.stop_all()


async def test_running_stewards_replicated_permission_agent_lists_every_replica(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    """권한 에이전트를 레플리카 둘로 띄우면 요청도 퍼진다 — 레플리카 0 만 잇지 않는다 (#853)."""
    wired_workspace(workspace)
    steward_doc = agent_doc(PERMISSION_AGENT)
    steward_doc["spec"]["a2a"] = {"enabled": True}
    steward_doc["spec"]["runtime"]["replicas"] = 2
    write(workspace / "agents" / PERMISSION_AGENT / "manifest.yaml", steward_doc)
    write(workspace / "graphs" / f"{PERMISSIONS}.yaml", graph_doc(PERMISSIONS, [PERMISSION_AGENT]))
    deployer = wired_manager(workspace, docker)
    with_access(deployer).stewards = frozenset({PERMISSION_AGENT})
    deployer.access_url = "http://control-plane:8700"

    permissions = await deployer.deploy(PERMISSIONS)
    peers = await deployer._running_stewards()  # noqa: SLF001
    await deployer.deploy(WIRED)

    addresses = [
        f"{container_name(permissions.deployment_id, PERMISSION_AGENT, r)}:"
        f"{deployer.launcher.launched[permissions.deployment_id, PERMISSION_AGENT, r].a2a_port}"
        for r in (0, 1)
    ]
    assert peers == {PERMISSION_AGENT: addresses}
    entry = f"{PERMISSION_AGENT}=" + "|".join(addresses)
    assert entry in env_of(docker, ALPHA)[A2A_PEERS_ENV].split(",")
    await deployer.launcher.stop_all()
