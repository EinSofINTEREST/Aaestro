"""Two deployments of one agent run side by side without touching each other (#476).

배포가 키다: 같은 그래프를 두 번 배포하면 컨테이너 · 포트 · Control 토큰이 따로이고, 한 배포의
해체나 control plane 재시작이 다른 배포를 건드리지 않는다. 실제 Docker 위에서 본다.
"""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import yaml

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.identifiers import new_ulid
from aaestro.runtime.deployments import (
    DeploymentManager,
    DeploymentStatus,
    SqliteDeploymentStore,
)
from aaestro.runtime.docker.client import SdkDockerClient
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from tests.fixtures.keys import ECHO
from tests.fixtures.waiting import until

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
# 동시 실행 (CI 두 잡 · 로컬 두 세션) 이 서로의 컨테이너를 건드리지 않도록 이름마다 접미사
RUN = uuid.uuid4().hex[:8]
AGENT = new_ulid()
GRAPH = new_ulid()
NETWORK = f"aaestro-net-pair-{RUN}"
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
    agent = yaml.safe_load((REPO_ROOT / "agents" / ECHO / "manifest.yaml").read_text())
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


def launched_of(manager: DeploymentManager, deployment_id: str):
    (launched,) = manager.launcher.replicas_of(AGENT, deployment=deployment_id)
    return launched


async def ready(manager: DeploymentManager, *deployment_ids: str) -> None:
    def up() -> bool:
        return all(launched_of(manager, d).lifecycle.accepts_tasks for d in deployment_ids)

    await until(up, timeout_s=READY_S)


def call(launched, path: str, token: str | None) -> int:
    headers = {"authorization": f"Bearer {token}"} if token else {}
    url = f"{launched.handle.control_url}{path}"
    if path.endswith("invoke"):
        return httpx.post(url, json={}, headers=headers, timeout=10).status_code
    return httpx.get(url, headers=headers, timeout=10).status_code


async def test_two_deployments_run_apart_and_survive_each_other_and_a_restart(workspace, tmp_path):
    store_path = tmp_path / "deployments.db"
    first = control_plane(workspace, store_path)
    try:
        a = await first.deploy(GRAPH)
        b = await first.deploy(GRAPH)
        assert a.status == b.status == DeploymentStatus.READY, (a.error, b.error)
        await ready(first, a.deployment_id, b.deployment_id)
        la, lb = launched_of(first, a.deployment_id), launched_of(first, b.deployment_id)
        assert la.handle.container_id != lb.handle.container_id

        # 다른 배포의 Control 토큰은 이 컨테이너에서 통하지 않는다
        token_a = first.launcher.issuer.known(a.deployment_id, AGENT)
        token_b = first.launcher.issuer.known(b.deployment_id, AGENT)
        assert token_a and token_b and token_a != token_b
        assert call(lb, "/v1/invoke", token_a) == 401
        assert call(lb, "/v1/invoke", token_b) != 401

        # A 를 해체해도 B 는 그대로다
        assert (await first.teardown(a.deployment_id)).status == DeploymentStatus.STOPPED
        assert call(lb, "/v1/health", None) == 200
        assert first.get(b.deployment_id).status == DeploymentStatus.READY

        # control plane 이 죽는다 (감시만 놓고 컨테이너는 둔다) — 새 control plane 이 B 를 붙인다
        await first.launcher.release(AGENT, deployment=b.deployment_id, replica=0)
        await lb.aclose()
        second = control_plane(workspace, store_path)
        try:
            await second.reattach()
            await ready(second, b.deployment_id)
            assert second.get(b.deployment_id).status == DeploymentStatus.READY
            assert call(launched_of(second, b.deployment_id), "/v1/health", None) == 200
        finally:
            await second.launcher.stop_all()
    finally:
        await first.launcher.stop_all()
