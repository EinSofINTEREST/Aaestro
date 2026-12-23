"""A2A calls spread over every replica of the callee (#853).

피호출자를 레플리카 둘로 배포하면 호출자의 peers env 에 둘 다 들고, 위임 task_id 의
rendezvous 로 레플리카가 갈린다 — 실제 Docker 위에서 호출자 컨테이너 안의
``build_peer_client`` 로 보내고, 피호출자 레플리카마다 ``docker logs`` 의 수신 완료 로그를
센다. 레지스트리 없는 구성이라 토큰 모드다 (수신 로그에 호출자 이름이 없어 a2a_task_id 로 센다).
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.identifiers import new_ulid
from aaestro.runtime.deployments import DeploymentManager, SqliteDeploymentStore
from aaestro.runtime.docker.client import SdkDockerClient
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.ports import A2APortAllocator
from tests.fixtures.keys import ECHO

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
# 동시 실행 (CI 두 잡 · 로컬 두 세션) 이 서로의 컨테이너를 건드리지 않도록 이름마다 접미사
RUN = uuid.uuid4().hex[:8]
CALLER = new_ulid()
CALLEE = new_ulid()
PROMPTSET = f"replicas-{RUN}"
GRAPH = new_ulid()
NETWORK = f"aaestro-net-replicas-{RUN}"
READY_S = 90.0
TASKS = 32
REPEATED = "repeat-task"


def docker(*args: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"docker {args[0]} failed ({result.returncode}): {result.stderr.strip()}"
        )
    return result.stdout.strip()


def _agent(name: str, image: str, replicas: int) -> dict:
    doc = yaml.safe_load((REPO_ROOT / "agents" / ECHO / "manifest.yaml").read_text())
    doc["metadata"]["name"] = name
    doc["spec"]["promptset"]["ref"] = f"promptsets/{PROMPTSET}@0.1.0"
    doc["spec"]["a2a"] = {"enabled": True}
    doc["spec"]["runtime"]["image"] = image
    doc["spec"]["runtime"]["replicas"] = replicas
    return doc


@pytest.fixture
def workspace(tmp_path: Path, echo_image: str) -> Iterator[Path]:
    """저장소 선언 사본 + 호출자 (레플리카 1) · 피호출자 (레플리카 2) 와 그 연결의 그래프."""
    root = tmp_path / "repo"
    for name in ("agents", "graphs", "groups", "modules"):
        shutil.copytree(REPO_ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
    # 노드 id 는 promptset 템플릿 이름이어야 한다 — echo 템플릿을 노드 이름으로 복제한다
    echo = REPO_ROOT / "modules" / "promptsets" / "echo" / "0.1.0"
    promptset = root / "modules" / "promptsets" / PROMPTSET / "0.1.0"
    shutil.copytree(echo, promptset)
    declared = yaml.safe_load((echo / "promptset.yaml").read_text())
    declared["metadata"]["name"] = PROMPTSET
    for node in ("caller", "callee"):
        declared["spec"]["templates"][node] = declared["spec"]["templates"]["default"]
    (promptset / "promptset.yaml").write_text(yaml.safe_dump(declared, sort_keys=False))
    for name, replicas in ((CALLER, 1), (CALLEE, 2)):
        (root / "agents" / name).mkdir()
        (root / "agents" / name / "manifest.yaml").write_text(
            yaml.safe_dump(_agent(name, echo_image, replicas), sort_keys=False)
        )
    graph = {
        "apiVersion": "aaestro/v1",
        "kind": "Graph",
        "metadata": {"name": GRAPH, "version": "1.0.0"},
        "spec": {
            "mode": "mission",
            "goal": "t",
            "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
            "nodes": [
                {"id": "caller", "agent": f"agents/{CALLER}@0.1.0"},
                {"id": "callee", "agent": f"agents/{CALLEE}@0.1.0"},
            ],
            "edges": [
                {"from": "START", "to": "caller"},
                {"from": "caller", "to": "callee"},
                {"from": "callee", "to": "END"},
            ],
            "connections": [{"caller": "caller", "callee": "callee"}],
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
            for name in (CALLER, CALLEE):
                found = docker("ps", "-aq", "--filter", f"label=aaestro.agent={name}").split()
                if found:
                    docker("rm", "-f", "-v", *found)
        finally:
            with contextlib.suppress(RuntimeError):
                docker("network", "rm", NETWORK)


def control_plane(workspace: Path, store_path: Path) -> DeploymentManager:
    catalog = Catalog.under(workspace)
    launcher = AgentLauncher(
        engine=DockerEngine(client=SdkDockerClient(), network=NETWORK),
        health_interval_s=0.5,
        # 포트 할당기가 없으면 A2A 포트도 peers env 도 없다 — 포트는 컨테이너마다의 내부 포트다
        ports=A2APortAllocator(port_range=(9100, 9199)),
    )
    return DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=launcher,
        store=SqliteDeploymentStore(path=store_path),
        ready_timeout_s=READY_S,
        # 레지스트리 없는 구성 — 토큰 모드 opt-in 이 없으면 agentd 가 기동을 거절한다
        allow_token_mode=True,
    )


CALL_SCRIPT = """
import asyncio, os, sys
from pathlib import Path
from aaestro.agentd.__main__ import load_manifest
from aaestro.agentd.a2a_server import build_peer_client
from aaestro.core.agent import TaskConfig, TaskRequest, TraceContext

async def main():
    client = build_peer_client(load_manifest(Path(os.environ["AAESTRO_MANIFEST"])))
    for task_id in sys.argv[2:]:
        task = TaskRequest(task_id=task_id, run_id="replicas", node_id=None,
                           input={"msg": "hi"}, config=TaskConfig(),
                           trace=TraceContext(trace_id="tr"))
        result = await client.call(sys.argv[1], task)
        print("RESULT", result.status.value)

asyncio.run(main())
"""


def inbound_task_ids(container_id: str) -> list[str]:
    """그 레플리카의 수신 완료 로그 (JSON 한 줄) 의 a2a_task_id — 받은 순서대로."""
    found = []
    logs = subprocess.run(  # noqa: S603
        ["docker", "logs", container_id],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    for line in (logs.stdout + logs.stderr).splitlines():
        with contextlib.suppress(ValueError):
            entry = json.loads(line)
            if isinstance(entry, dict) and entry.get("event") == "a2a inbound task completed":
                found.append(entry["a2a_task_id"])
    return found


async def test_a2a_calls_reach_every_replica_of_the_callee(workspace, tmp_path):
    manager = control_plane(workspace, tmp_path / "deployments.db")
    try:
        record = await manager.deploy(GRAPH)
        (caller,) = manager.launcher.replicas_of(CALLER, deployment=record.deployment_id)
        callees = manager.launcher.replicas_of(CALLEE, deployment=record.deployment_id)
        assert len(callees) == 2

        task_ids = [f"spread-{n}" for n in range(TASKS)] + [REPEATED] * 3
        out = docker(
            "exec",
            caller.handle.container_id,
            "python",
            "-c",
            CALL_SCRIPT,
            CALLEE,
            *task_ids,
        )

        # 클라이언트 로그도 stdout 에 섞인다 — 표식 줄만 본다
        results = [line.split()[1] for line in out.splitlines() if line.startswith("RESULT ")]
        assert results == ["completed"] * len(task_ids), out
        received = {c.replica: inbound_task_ids(c.handle.container_id) for c in callees}
        assert all(len([t for t in ids if t != REPEATED]) > 0 for ids in received.values()), (
            received
        )
        spread = sorted(t for ids in received.values() for t in ids if t != REPEATED)
        assert spread == sorted(task_ids[:TASKS]), "위임 하나가 두 레플리카에 닿았거나 빠졌다"
        # 같은 위임은 같은 레플리카로 간다 — 피호출자의 완료 캐시가 재시도를 합친다
        repeated = {r: ids.count(REPEATED) for r, ids in received.items()}
        assert sorted(repeated.values()) == [0, 3], repeated
    finally:
        await manager.launcher.stop_all()
