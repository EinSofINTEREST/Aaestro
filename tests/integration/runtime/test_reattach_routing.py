"""Replica numbers survive a control plane restart, so node tasks keep their replica (#783).

#743 은 노드 task_id 를 rendezvous 해시 (task_id, 레플리카 번호) 로 레플리카에 고정한다 — 재개하는
쪽은 다른 프로세스이므로, 재시작 · 재부착 뒤에도 같은 번호가 같은 컨테이너에 붙어 있어야 같은 키가
같은 컨테이너로 가서 진행 중 실행에 합류한다. 여기서는 실제 Docker 위에서 배포하고, 그 control plane
을 "죽인" 뒤 (감시만 끄고 컨테이너는 둔다) 같은 배포 저장소 파일로 새 control plane 을 세워
재부착하고, 키마다 고른 컨테이너를 앞뒤로 비교한다.

배포는 레플리카 0 만 띄운다 (`DeploymentManager._settling` 주석). 해시가 실제로 고르게 하려고 같은
선언 · 같은 배포 라벨로 레플리카 1 · 2 를 더 띄우고 배포 기록에 적는다 — 다중 레플리카 배포가 남길
기록 그대로다. 재부착은 그 기록을 실제 코드 (`DeploymentManager.reattach`) 로 읽는다.
"""

from __future__ import annotations

import contextlib
import dataclasses
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.runtime.deployments import (
    DeployedAgent,
    DeploymentManager,
    DeploymentStatus,
    SqliteDeploymentStore,
)
from aaestro.runtime.docker.client import SdkDockerClient
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from tests.fixtures.waiting import until

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
# 동시 실행 (CI 두 잡 · 로컬 두 세션) 이 서로의 컨테이너를 건드리지 않도록 이름마다 접미사
RUN = uuid.uuid4().hex[:8]
AGENT = f"rejoin-{RUN}"
GRAPH = f"rejoin-{RUN}"
NETWORK = f"aaestro-net-rejoin-{RUN}"
REPLICAS = 3
KEYS = [f"node-task-{i}" for i in range(64)]
"""노드 task_id 대역 — 셋 모두가 어떤 키를 받을 만큼 많다 (아래에서 확인한다)."""
READY_S = 90.0
HEALTH_INTERVAL_S = 0.5


def docker(*args: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if result.returncode != 0:
        # 실패한 `docker ps` 를 빈 목록으로 읽으면 정리가 조용히 건너뛰어진다
        raise RuntimeError(
            f"docker {args[0]} failed ({result.returncode}): {result.stderr.strip()}"
        )
    return result.stdout.strip()


@pytest.fixture
def workspace(tmp_path: Path, echo_image: str) -> Iterator[Path]:
    """저장소 선언 사본 + 이 테스트 전용 echo 에이전트 · 그래프. 끝나면 이 이름의 것만 지운다."""
    root = tmp_path / "repo"
    for name in ("agents", "graphs", "groups", "modules"):
        shutil.copytree(REPO_ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
    agent = yaml.safe_load((REPO_ROOT / "agents" / "echo" / "manifest.yaml").read_text())
    agent["metadata"]["name"] = AGENT
    agent["spec"]["runtime"]["image"] = echo_image
    (root / "agents" / AGENT).mkdir()
    (root / "agents" / AGENT / "manifest.yaml").write_text(yaml.safe_dump(agent, sort_keys=False))
    graph = {
        "apiVersion": "aaestro/v1",
        "kind": "Graph",
        "metadata": {"name": GRAPH, "version": "1.0.0"},
        "spec": {
            "mode": "mission",
            "goal": "t",
            "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
            # 노드 id 는 promptset 템플릿 이름이어야 한다 — echo promptset 은 `default` 뿐이다
            "nodes": [{"id": "default", "agent": f"agents/{AGENT}@0.1.0"}],
            "edges": [{"from": "START", "to": "default"}, {"from": "default", "to": "END"}],
        },
    }
    (root / "graphs" / f"{GRAPH}.yaml").write_text(yaml.safe_dump(graph, sort_keys=False))
    # 컨테이너 사용자가 읽기 전용 선언 마운트를 읽을 수 있게
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    try:
        yield root
    finally:
        try:
            found = docker("ps", "-aq", "--filter", f"label=aaestro.agent={AGENT}").split()
            if found:
                docker("rm", "-f", "-v", *found)
        finally:
            # 네트워크는 첫 기동 전에 실패했다면 없을 수 있다 — 없는 것의 제거 실패는 무시한다
            with contextlib.suppress(RuntimeError):
                docker("network", "rm", NETWORK)


def control_plane(workspace: Path, store_path: Path) -> DeploymentManager:
    """프로세스 하나의 control plane — 저장소 파일만 다른 control plane 과 나눈다."""
    catalog = Catalog.under(workspace)
    launcher = AgentLauncher(
        engine=DockerEngine(client=SdkDockerClient(), network=NETWORK),
        health_interval_s=HEALTH_INTERVAL_S,
    )
    return DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=launcher,
        store=SqliteDeploymentStore(path=store_path),
        ready_timeout_s=READY_S,
    )


def routing(manager: DeploymentManager) -> dict[str, str]:
    """키 → 그 키를 받는 컨테이너 id — 노드 태스크가 실제로 가는 곳."""
    owners = {id(r.client): r.handle.container_id for r in manager.launcher.replicas_of(AGENT)}
    return {key: owners[id(manager.launcher.route(AGENT, key=key))] for key in KEYS}


async def all_ready(manager: DeploymentManager) -> None:
    def ready() -> bool:
        replicas = manager.launcher.replicas_of(AGENT)
        return len(replicas) == REPLICAS and all(r.lifecycle.accepts_tasks for r in replicas)

    await until(ready, timeout_s=READY_S)


async def test_reattach_after_restart_routes_each_node_task_to_the_same_container(
    workspace, tmp_path
):
    store_path = tmp_path / "deployments.db"
    first = control_plane(workspace, store_path)
    try:
        record = await first.deploy(GRAPH)
        assert record.status == DeploymentStatus.READY, record.error
        (deployed,) = record.agents
        assert deployed.replica == 0

        # 다중 레플리카 배포가 남길 기록을 만든다 — 같은 선언 · 같은 배포 라벨로
        launch_args = first.launcher.launched[record.deployment_id, AGENT, 0].restart_args
        extra = []
        for replica in range(1, REPLICAS):
            launched = await first.launcher.start(**launch_args, replica=replica)
            extra.append(
                DeployedAgent(
                    name=AGENT,
                    replica=replica,
                    container_id=launched.handle.container_id,
                    image=launched.handle.image,
                    control_port=launched.handle.control_port,
                    token=deployed.token,
                )
            )
        record = dataclasses.replace(record, agents=(*record.agents, *extra))
        first.store.upsert(record)
        await all_ready(first)
        before = routing(first)
        numbers_before = {
            r.handle.container_id: r.replica for r in first.launcher.replicas_of(AGENT)
        }
        # 해시가 실제로 고른다 — 한 레플리카만 받으면 번호가 바뀌어도 이 테스트가 못 본다
        assert len(set(before.values())) == REPLICAS
    except BaseException:
        # 첫 단계가 실패하면 넘길 것이 없다 — 감시와 클라이언트를 놓는다 (컨테이너는 fixture)
        for launched in first.launcher.replicas_of(AGENT):
            await first.launcher.release(
                AGENT, deployment=launched.deployment, replica=launched.replica
            )
            await launched.aclose()
        raise

    # control plane 이 죽는다: 감시 · 클라이언트만 멈추고 컨테이너는 Docker 가 그대로 든다
    for replica in range(REPLICAS):
        await first.launcher.release(AGENT, deployment=record.deployment_id, replica=replica)
    for launched in first.launcher.replicas_of(AGENT):
        await launched.aclose()

    # 새 control plane — 같은 저장소 파일, 새 launcher · 새 저장소 객체
    second = control_plane(workspace, store_path)
    try:
        touched = await second.reattach()
        assert [r.status for r in touched] == [DeploymentStatus.READY]
        await all_ready(second)

        numbers_after = {
            r.handle.container_id: r.replica for r in second.launcher.replicas_of(AGENT)
        }
        assert numbers_after == numbers_before
        assert routing(second) == before
    finally:
        await second.launcher.stop_all()
