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
    TrackingDocker,
    agent_doc,
    docker,
    env_of,
    healthy,
    manager,
    quota_workspace,
    refused_at_launch,
    running,
    spy_sidecars,
    wired_manager,
    wired_workspace,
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
    replicated(workspace, "alpha", 3)
    with_sidecar(workspace, "alpha")
    sidecars = spy_sidecars(monkeypatch)

    record = await manager.deploy("two")

    assert record.status == DeploymentStatus.READY
    assert sorted((a.name, a.replica) for a in record.agents) == [
        ("alpha", 0),
        ("alpha", 1),
        ("alpha", 2),
        ("beta", 0),
    ]
    agents = [c for c in docker.created if "aaestro.replica" in c["labels"]]
    assert len(agents) == 4
    assert all(is_container(c, "alpha", r) for c, r in zip(agents, (0, 1, 2), strict=False))
    assert sidecars.count("alpha") == 1, "사이드카는 (배포, 에이전트) 당 하나다"
    await manager.launcher.stop_all()


async def test_replicas_ports_and_peers(workspace, docker, healthy):  # noqa: F811
    wired_workspace(workspace)
    replicated(workspace, "alpha", 3)
    deployer = wired_manager(workspace, docker)

    record = await deployer.deploy("wired")

    ports = {
        r: int(c["environment"][A2A_PORT_ENV])
        for r in range(3)
        for c in docker.created
        if is_container(c, "alpha", r)
    }
    assert len(set(ports.values())) == 3, ports
    recorded = {a.replica: a.a2a_port for a in record.agents if a.name == "alpha"}
    assert recorded == ports
    peers = env_of(docker, "beta")[A2A_PEERS_ENV]
    assert str(ports[0]) in peers
    assert all(str(ports[r]) not in peers for r in (1, 2))
    restart = deployer._restart_args_of(record, stewards={})  # noqa: SLF001
    restarted = restart["beta"]["secrets"][A2A_PEERS_ENV]
    assert str(ports[0]) in restarted
    assert all(str(ports[r]) not in restarted for r in (1, 2))
    await deployer.launcher.stop_all()


async def test_replicas_over_quota_refused(manager, docker, workspace, monkeypatch):  # noqa: F811
    """한 몫 (0.4) 은 들어가고 세 몫 (1.2) 은 넘는다 — 떠 있는 alpha 1.0 + 1.2 > 2.0."""
    quota_workspace(workspace)
    await manager.deploy("first")
    replicated(workspace, "alpha", 1, resources={"cpu": "0.5", "memory": "256Mi"})
    replicated(workspace, "beta", 3, resources={"cpu": "0.4", "memory": "256Mi"})
    with_sidecar(workspace, "beta")
    sidecars = spy_sidecars(monkeypatch)

    await refused_at_launch(manager, "second")

    assert len(docker.created) == 1, "quota 를 넘는 레플리카가 만들어졌다"
    assert sidecars == [], "quota 에 걸리는 기동의 사이드카를 세우려 했다"
    held = [k for k in manager.launcher._reserved if k[1] == "beta"]  # noqa: SLF001
    assert held == [], "거절된 기동의 예약이 남았다"
    assert not [k for k in manager.launcher.sidecars_reserved if k[1] == "beta"]
    await manager.launcher.stop_all()


async def test_replicas_one_fails_rolls_back(workspace, healthy):  # noqa: F811
    wired_workspace(workspace)
    replicated(workspace, "alpha", 3)
    client = FailingCreate(fail_at=3)  # 레플리카 0 · 1 은 뜨고 2 가 실패한다
    deployer = wired_manager(workspace, client)

    with pytest.raises(AaestroError):
        await deployer.deploy("wired")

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
    replicated(workspace, "alpha", 2)
    client = HeldClient("create")
    deployer = wired_manager(workspace, client)  # type: ignore[arg-type]
    deployer.launcher.engine.cancel_wait_s = 0.01
    deploying = asyncio.create_task(deployer.deploy("wired"))
    try:
        await until(lambda: len(client.held) >= 1)
        client.held[0].set()  # 레플리카 0 은 뜬다
        await until(lambda: len(client.held) >= 2)  # 레플리카 1 의 생성이 붙잡혔다
        deploying.cancel()
        await until(deploying.done, timeout_s=1.0)
        (record,) = deployer.deployments()
        assert deployer.launcher.engine.pending_cleanups(
            container_name(record.deployment_id, "alpha", 1)
        )
        assert record.status == DeploymentStatus.LOST
    finally:
        client.release()
    await deployer.launcher.engine.settle_cleanups()
    await deployer.launcher.stop_all()
