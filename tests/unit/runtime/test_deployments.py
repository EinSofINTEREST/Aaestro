"""Deploying a graph as containers — validated, rolled back on failure, re-attached (#243)."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import shutil
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import structlog.testing
import uvicorn
import yaml

from aaestro.access.model import ACCESS_CREDENTIAL_ENV
from aaestro.access.registry import AccessRegistry
from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.agent import HealthState, HealthStatus
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import is_ulid
from aaestro.core.manifest import ModelOverride
from aaestro.materials import InMemoryMaterialStore, Materials
from aaestro.orchestrator.__main__ import server_options
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.protocols.a2a.allowlist import ALLOW_TOKEN_MODE_ENV
from aaestro.resilience import JITTER_RATIO
from aaestro.runtime.control import ControlClient
from aaestro.runtime.deployments import (
    A2A_BUDGETED_ENV,
    UNWIND_WRITE_RETRY,
    DeploymentManager,
    DeploymentRecord,
    DeploymentStatus,
    InMemoryDeploymentStore,
    SqliteDeploymentStore,
)
from aaestro.runtime.docker.engine import ContainerHandle, DockerEngine
from aaestro.runtime.images import BuildRecord, BuildStatus
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.lifecycle import AgentState
from aaestro.runtime.names import NameKind, NameRow, hashed_name
from aaestro.runtime.ports import A2APortAllocator
from aaestro.runtime.quota import ResourceTotals
from aaestro.runtime.secret_source import EnvSecretSource
from aaestro.runtime.sidecars import prehash_sidecar_network
from aaestro.runtime.spec import (
    A2A_EDGES_ENV,
    A2A_PEER_NAMES_ENV,
    A2A_PEERS_ENV,
    A2A_SECRET_ENV,
    DEFAULT_BASE_IMAGE,
    DEPLOYMENT_LABEL,
    container_name,
    prehash_container_name,
)
from tests.fixtures.builders import (
    TEST_DEPLOYMENT,
    created_name,
    has_launched,
    is_container,
    launched_key,
    launched_names,
    port_of,
)
from tests.fixtures.fake_docker import FakeDockerClient
from tests.fixtures.secrets import FakeSecretSource
from tests.fixtures.waiting import until
from tests.unit.runtime.test_launcher import HeldClient

REPO_ROOT = Path(__file__).resolve().parents[3]
ALPHA = "01mahqpjq9x8r0s094cc1y6rf7"
BETA = "01mahqpjq9m7cbyakj6ykbe9j2"
GAMMA = "01mahqpjq90bn922cpa1pm9w87"
TWO = "01mahqpjqaecw6b6emh8abkja2"
TWICE = "01mahqpjqagcr1ah2hrwv0b0m9"
WIRED = "01mahqpjqad0kgg7f7safhcs4b"
FIRST = "01mahqpjqaeajd52zwrv8z6w51"
SECOND = "01mahqpjqadaa7e42n4rn0vnrc"
BAD = "01mahqpjqadsb5kpv594gyrq7e"
OTHER = "01mahqpjqa6177emfn1bz2g0db"
BOTH = "01mahqpjqab875bhe3daffgqas"
OVERLAP = "01mahqpjqa61gtbe6f63t5mpva"
LONG_AGENT = "01mahqtg3vq8pt1f2aj3xgp5kd"
LONG = "01mahqpjqaspz2y5sd68g4fdrs"
GA = "01mahqpjqas9abwm5de0s7znvv"
GB = "01mahqpjqa02hy8v5t5c7c93ys"
PAIR = "01mahqpjqaepy3xsmya49ce0j6"
SOLO_GAMMA = "01mahqpjqa4fcdb2eh8qzcs1ws"
SOLO_BETA = "01mahqpjqa59x22yrrv1p0n6ms"
PERMISSION_AGENT = "01mahqpjqagvpd27a3w7q2fy5v"
PERMISSIONS = "01mahqpjqam7kkhqyrk7yy8zye"
NOPE = "01mahqtg3vzwp09ped5g0gcs8a"
SOLO = "01mahqtg3vg0tn7c74tkj7002e"


def write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def agent_doc(name: str) -> dict:
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Agent",
        "metadata": {"name": name, "version": "0.1.0"},
        "spec": {
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/solo@0.1.0"},
            "runtime": {"env_allowlist": ["ANTHROPIC_API_KEY"]},
        },
    }


def graph_doc(name: str, agents: list[str]) -> dict:
    nodes = [{"id": f"n{i}", "agent": f"agents/{a}@0.1.0"} for i, a in enumerate(agents)]
    edges = (
        [{"from": "START", "to": "n0"}]
        + [{"from": f"n{i}", "to": f"n{i + 1}"} for i in range(len(agents) - 1)]
        + [{"from": f"n{len(agents) - 1}", "to": "END"}]
    )
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Graph",
        "metadata": {"name": name, "version": "1.0.0"},
        "spec": {
            "mode": "mission",
            "goal": "t",
            "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
            "nodes": nodes,
            "edges": edges,
        },
    }


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    write(
        tmp_path / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml",
        {
            "apiVersion": "aaestro/v1",
            "kind": "Promptset",
            "metadata": {"name": "solo", "version": "0.1.0"},
            "spec": {
                "engine": "jinja2",
                "templates": {
                    "default": {"file": "t.j2"},
                    "system": {"file": "t.j2"},
                    "n0": {"file": "a.j2"},
                    "n1": {"file": "b.j2"},
                },
            },
        },
    )
    for template in ("t", "a", "b"):
        (tmp_path / "modules" / "promptsets" / "solo" / "0.1.0" / f"{template}.j2").write_text(
            "ok\n", encoding="utf-8"
        )
    for name in (ALPHA, BETA):
        write(tmp_path / "agents" / name / "manifest.yaml", agent_doc(name))
    global_group = yaml.safe_load(
        (REPO_ROOT / "groups" / "global.yaml").read_text(encoding="utf-8")
    )
    # memory space 를 빼서 memorysets 루트가 없는 작업 공간으로 둔다 — 부착한 space 가 해석되지
    # 않으면 배포 검증이 거절하고 (#467), 없는 모듈 루트를 걸지 않는 시험이 이 작업 공간을 쓴다
    # memory 부착 배선은 test_deploy_memory 의 Author 시험이 지킨다
    del global_group["spec"]["memory"]
    write(tmp_path / "groups" / "global.yaml", global_group)
    write(tmp_path / "graphs" / f"{TWO}.yaml", graph_doc(TWO, [ALPHA, BETA]))
    write(tmp_path / "graphs" / f"{TWICE}.yaml", graph_doc(TWICE, [ALPHA, ALPHA]))
    return tmp_path


def running(docker: FakeDockerClient) -> list[str]:
    """뜬 것 중 멈추거나 지워지지 않은 컨테이너 — 유령 컨테이너 검사의 기준."""
    gone = {cid for cid, _ in docker.stopped} | set(docker.removed)
    return [cid for cid in docker.started if cid not in gone]


class TrackingDocker(FakeDockerClient):
    """지워진 컨테이너는 inspect 에서 Running=False — 재시작 뒤 대조에 필요하다."""

    def inspect(self, container_id: str) -> dict:
        if container_id in self.removed:
            return {"Running": False, "ExitCode": 0, "OOMKilled": False}
        return super().inspect(container_id)


class NoSleep:
    async def __call__(self, _delay: float) -> None:
        await asyncio.sleep(0)


class Tick:
    """health 루프용 — 즉시 통과시키면 루프가 hot-spin 해 to_thread 결과가 밀린다."""

    async def __call__(self, _delay: float) -> None:
        await asyncio.sleep(0.01)


@pytest.fixture
def healthy(monkeypatch):
    """모든 Control 클라이언트가 건강하다 — 감시 루프가 Ready 로 올린다."""

    async def well(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.HEALTHY)

    async def drained(self: ControlClient, *, timeout_s: float | None = None) -> None:
        return None

    monkeypatch.setattr(ControlClient, "health", well)
    # Ready 인 에이전트의 정지는 drain 을 먼저 친다 — 대역이 없으면 실제 HTTP 재시도로 느려진다
    monkeypatch.setattr(ControlClient, "drain", drained)


@pytest.fixture
def docker() -> TrackingDocker:
    return TrackingDocker()


@pytest.fixture
def manager(workspace, docker, healthy):
    catalog = Catalog.under(workspace)
    launcher = AgentLauncher(
        engine=DockerEngine(client=docker), health_interval_s=10.0, health_sleep=Tick()
    )
    return DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=launcher,
        store=InMemoryDeploymentStore(),
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        ready_timeout_s=5.0,
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )


# --- 배포 ------------------------------------------------------------------------


async def test_deploy_launches_every_agent_and_becomes_ready(manager, docker):
    record = await manager.deploy(TWO)

    assert record.status == DeploymentStatus.READY
    assert is_ulid(record.deployment_id)
    assert sorted(a.name for a in record.agents) == sorted([ALPHA, BETA])
    assert len(docker.created) == 2
    assert all(a.container_id and a.token for a in record.agents)
    await manager.launcher.stop_all()


async def test_the_same_agent_on_two_nodes_is_launched_once(manager, docker):
    record = await manager.deploy(TWICE)

    assert [a.name for a in record.agents] == [ALPHA]
    assert len(docker.created) == 1
    await manager.launcher.stop_all()


async def test_a_graph_that_fails_validation_launches_nothing(manager, docker, workspace):
    write(workspace / "graphs" / f"{BAD}.yaml", graph_doc(BAD, ["nobody"]))

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(BAD)

    assert excinfo.value.code == ErrorCode.VAL_001
    assert docker.created == []
    assert manager.deployments() == []


async def test_deploy_validation_checks_build_materials(manager, docker, monkeypatch):
    """배포 검증만 재료 유무를 본다 (#436) — 저장 · 초안 검증은 보지 않는다."""
    seen: list[bool] = []
    real = Author.validate

    def spy(self, **kwargs):
        seen.append(kwargs.get("deploying", False))
        return real(self, **kwargs)

    monkeypatch.setattr(Author, "validate", spy)

    await manager.deploy(TWICE)

    assert seen == [True]
    await manager.launcher.stop_all()


async def test_an_unknown_graph_is_not_found(manager):
    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(NOPE)

    assert excinfo.value.code == ErrorCode.NF_001


def sized(workspace: Path, name: str, cpu: str) -> None:
    """리소스만 바꾼 에이전트 선언."""
    doc = agent_doc(name)
    doc["spec"]["runtime"]["resources"] = {"cpu": cpu, "memory": "256Mi"}
    write(workspace / "agents" / name / "manifest.yaml", doc)


def quota_workspace(workspace: Path) -> None:
    """global 그룹 CPU 한도 2.0, alpha 1.0 · beta 1.0 을 각자 띄우는 두 그래프."""
    global_group = yaml.safe_load((workspace / "groups" / "global.yaml").read_text("utf-8"))
    global_group["spec"]["quotas"] = {"cpu": "2.0"}
    write(workspace / "groups" / "global.yaml", global_group)
    write(workspace / "graphs" / f"{FIRST}.yaml", graph_doc(FIRST, [ALPHA]))
    write(workspace / "graphs" / f"{SECOND}.yaml", graph_doc(SECOND, [BETA]))
    sized(workspace, ALPHA, "1.0")
    sized(workspace, BETA, "1.0")


def spy_sidecars(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """사이드카를 세우려 한 에이전트 이름 — `manager.sidecars` 는 부를 때마다 새로 만든다."""
    from aaestro.runtime.sidecars import McpSidecars

    started: list[str] = []
    original = McpSidecars.start

    async def start(self, manifest, *args, **kwargs):
        started.append(manifest.name)
        return await original(self, manifest, *args, **kwargs)

    monkeypatch.setattr(McpSidecars, "start", start)
    return started


async def test_a_launch_past_the_group_quota_is_refused_at_launch(
    manager, docker, workspace, monkeypatch
):
    """배포 검증은 지금의 선언을 센다 — 떠 있는 컨테이너는 띄울 때의 선언으로 센다 (#474)."""
    quota_workspace(workspace)
    await manager.deploy(FIRST)
    # 떠 있는 alpha 는 1.0 을 쥔 채다 — 선언만 줄면 검증 (0.5 + 1.5) 은 통과한다
    sized(workspace, ALPHA, "0.5")
    sized(workspace, BETA, "1.5")
    sidecars = spy_sidecars(monkeypatch)

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(SECOND)

    assert excinfo.value.code == ErrorCode.RT_006
    assert len(docker.created) == 1, "quota 를 넘는 컨테이너가 만들어졌다"
    assert sidecars == [], "quota 에 걸리는 기동의 사이드카를 세우려 했다"
    await manager.launcher.stop_all()


async def test_a_reattached_container_counts_the_limits_it_was_started_with(
    workspace, docker, healthy
):
    """재부착은 지금 선언으로 인자를 만든다 — 줄어든 선언으로 세면 실제 합계가 한도를 넘는다."""
    quota_workspace(workspace)
    store = InMemoryDeploymentStore()
    await wired_manager(workspace, docker, store).deploy(FIRST)
    sized(workspace, ALPHA, "0.5")
    sized(workspace, BETA, "1.5")

    second = wired_manager(workspace, docker, store)
    await second.reattach()
    assert has_launched(second.launcher, ALPHA, 0), "재부착되지 않았다"

    with pytest.raises(AaestroError) as excinfo:
        await second.deploy(SECOND)

    assert excinfo.value.code == ErrorCode.RT_006
    assert len(docker.created) == 1
    await second.launcher.stop_all()


def with_sized_sidecar(workspace: Path, cpu: str, *more: tuple[str, str, str]) -> None:
    """alpha (0.5 코어 · 256Mi) 와 사이드카 `search` (``cpu`` · 64Mi), 그리고 ``more`` 서버들."""
    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"]["resources"] = {"cpu": "0.5", "memory": "256Mi"}
    doc["spec"]["mcp"] = {
        "servers": [
            {
                "name": name,
                "transport": "streamable-http",
                "sidecar": {"image": "mcp/search:0.3.0", "resources": {"cpu": c, "memory": m}},
            }
            for name, c, m in [("search", cpu, "64Mi"), *more]
        ]
    }
    write(workspace / "agents" / ALPHA / "manifest.yaml", doc)


def add_sidecar(workspace: Path, name: str = ALPHA) -> None:
    """에이전트에 MCP 사이드카를 선언한다 (#476)."""
    path = workspace / "agents" / name / "manifest.yaml"
    doc = yaml.safe_load(path.read_text("utf-8"))
    doc["spec"]["mcp"] = {
        "servers": [
            {"name": "search", "transport": "streamable-http", "sidecar": {"image": "mcp/s:0.3.0"}}
        ]
    }
    write(path, doc)


def sized_memory(workspace: Path, name: str, memory: str) -> None:
    """메모리만 바꾼 에이전트 선언."""
    doc = agent_doc(name)
    doc["spec"]["runtime"]["resources"] = {"cpu": "0.5", "memory": memory}
    write(workspace / "agents" / name / "manifest.yaml", doc)


@pytest.mark.parametrize(("shrunk", "refused"), [("0.25", True), ("1.0", False)])
async def test_a_reused_sidecar_counts_the_limits_it_was_started_with(
    workspace, docker, healthy, shrunk, refused
):
    """재사용한 사이드카는 줄어든 선언이 아니라 만들 때의 한도를 쥔다 (#649).

    실제 0.5 + 1.0 (사이드카) + beta 1.0 = 2.5 > 2.0 — 선언으로 세면 1.75 라 통과한다.
    대조군: 선언을 줄이지 않고 beta 0.5 면 딱 2.0 — 과대 계산하지 않는다.
    """
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")  # 배포 검증은 그룹의 선언 전부를 센다
    store = InMemoryDeploymentStore()
    first = await sidecar_manager(workspace, docker, store).deploy(FIRST)
    reused = docker.find(sidecar_name(first))
    assert reused is not None, "사이드카가 서지 않았다 — 재사용 검사가 공허하다"
    with_sized_sidecar(workspace, shrunk)
    sized(workspace, BETA, "1.0" if refused else "0.5")

    second = sidecar_manager(workspace, docker, store)
    await second.reattach()
    assert has_launched(second.launcher, ALPHA, 0), "재부착되지 않았다"
    assert docker.find(sidecar_name(first)) == reused, "사이드카를 재사용하지 않았다"

    if refused:
        with pytest.raises(AaestroError) as excinfo:
            await second.deploy(SECOND)
        assert excinfo.value.code == ErrorCode.RT_006
    else:
        await second.deploy(SECOND)
    await second.launcher.stop_all()


@pytest.mark.parametrize(("beta", "refused"), [("0.75", True), ("0.5", False)])
async def test_reused_sidecars_count_each_server_the_limits_it_was_started_with(
    workspace, docker, healthy, beta, refused
):
    """서버마다 실제 한도를 더한다 — 하나만 세면 둘의 합으로만 넘는 quota 를 놓친다 (#649).

    실제 0.5 + (0.5 + 0.5) + beta 0.75 = 2.25 > 2.0, 선언 0.5 + 0.2 + 0.75 = 1.45.
    대조군 beta 0.5 는 실제로 딱 2.0.
    """
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "0.5", ("fetch", "0.5", "64Mi"))
    sized(workspace, BETA, "0.25")
    store = InMemoryDeploymentStore()
    await sidecar_manager(workspace, docker, store).deploy(FIRST)
    with_sized_sidecar(workspace, "0.1", ("fetch", "0.1", "64Mi"))
    sized(workspace, BETA, beta)

    second = sidecar_manager(workspace, docker, store)
    await second.reattach()
    assert has_launched(second.launcher, ALPHA, 0), "재부착되지 않았다"

    if refused:
        with pytest.raises(AaestroError) as excinfo:
            await second.deploy(SECOND)
        assert excinfo.value.code == ErrorCode.RT_006
    else:
        await second.deploy(SECOND)
    await second.launcher.stop_all()


@pytest.mark.parametrize(("beta", "refused"), [("512Mi", True), ("256Mi", False)])
async def test_a_reused_sidecar_counts_the_memory_it_was_started_with(
    workspace, docker, healthy, beta, refused
):
    """메모리 선언만 줄여도 사이드카는 만들 때의 메모리를 쥔다 (#649).

    실제 256Mi + 512Mi (사이드카) + beta 512Mi = 1280Mi > 1Gi, 선언 256 + 64 + 512 = 832Mi.
    대조군 beta 256Mi 는 실제로 딱 1Gi.
    """
    quota_workspace(workspace)
    global_group = yaml.safe_load((workspace / "groups" / "global.yaml").read_text("utf-8"))
    global_group["spec"]["quotas"] = {"memory": "1Gi"}
    write(workspace / "groups" / "global.yaml", global_group)
    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"]["resources"] = {"cpu": "0.5", "memory": "256Mi"}

    def with_memory(memory: str) -> None:
        sidecar = {"image": "mcp/search:0.3.0", "resources": {"cpu": "0.5", "memory": memory}}
        doc["spec"]["mcp"] = {
            "servers": [{"name": "search", "transport": "streamable-http", "sidecar": sidecar}]
        }
        write(workspace / "agents" / ALPHA / "manifest.yaml", doc)

    with_memory("512Mi")
    sized_memory(workspace, BETA, "64Mi")
    store = InMemoryDeploymentStore()
    await sidecar_manager(workspace, docker, store).deploy(FIRST)
    with_memory("64Mi")
    sized_memory(workspace, BETA, beta)

    second = sidecar_manager(workspace, docker, store)
    await second.reattach()
    assert has_launched(second.launcher, ALPHA, 0), "재부착되지 않았다"

    if refused:
        with pytest.raises(AaestroError) as excinfo:
            await second.deploy(SECOND)
        assert excinfo.value.code == ErrorCode.RT_006
    else:
        await second.deploy(SECOND)
    await second.launcher.stop_all()


def hold_sidecars(
    monkeypatch: pytest.MonkeyPatch, agent: str = ALPHA, *, fail: bool = False
) -> tuple[asyncio.Event, asyncio.Event]:
    """``agent`` 의 사이드카 기동을 세운다 — (멈췄음, 풀어 줌) 이벤트 (#908).

    ``fail`` 이면 풀린 뒤 기동이 RT_001 로 실패한다.
    """
    from aaestro.runtime.sidecars import McpSidecars

    held, release = asyncio.Event(), asyncio.Event()
    original = McpSidecars.start

    async def start(self, manifest, *args, **kwargs):
        if manifest.name == agent:
            held.set()
            await release.wait()
            if fail:
                raise AaestroError(
                    category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="sidecar failed"
                )
        return await original(self, manifest, *args, **kwargs)

    monkeypatch.setattr(McpSidecars, "start", start)
    return held, release


async def deploy_while_sidecars_start(
    workspace: Path, manager: DeploymentManager, held: asyncio.Event
) -> asyncio.Task[DeploymentRecord]:
    """alpha (0.5 + 사이드카 1.0) 를 띄우다 사이드카 기동에서 멈춘 배포 — 그 사이 선언은 줄여 둔다.

    선언을 줄여 배포 검증 (선언 합계) 은 beta 1.0 을 통과시킨다 — 기동 시점의 quota 검사만 남는다.
    """
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")  # 배포 검증은 그룹의 선언 전부를 센다
    first = asyncio.create_task(manager.deploy(FIRST))
    await held.wait()
    with_sized_sidecar(workspace, "0.1")
    sized(workspace, BETA, "1.0")
    return first


async def test_a_launch_during_sidecar_startup_counts_the_starting_sidecars(
    workspace, docker, healthy, monkeypatch
):
    """사이드카를 세우는 await 사이의 기동도 그 몫을 센다 (#908).

    실제 alpha 0.5 + 사이드카 1.0 + beta 1.0 = 2.5 > 2.0 — 사이드카 기동 중에 세지 않으면 통과한다.
    """
    held, release = hold_sidecars(monkeypatch)
    manager = sidecar_manager(workspace, docker)
    first = await deploy_while_sidecars_start(workspace, manager, held)
    try:
        with pytest.raises(AaestroError) as excinfo:
            await manager.deploy(SECOND)
        assert excinfo.value.code == ErrorCode.RT_006
    finally:
        release.set()
        await first
    await manager.launcher.stop_all()


async def test_a_failed_sidecar_startup_releases_its_reservation(
    workspace, docker, healthy, monkeypatch
):
    """사이드카 기동이 실패하면 기동 중 예약이 풀린다 — 다음 기동이 그 몫에 막히지 않는다 (#908)."""
    held, release = hold_sidecars(monkeypatch, fail=True)
    manager = sidecar_manager(workspace, docker)
    first = await deploy_while_sidecars_start(workspace, manager, held)
    release.set()
    with pytest.raises(AaestroError):
        await first

    await manager.deploy(SECOND)  # beta 1.0 — 남은 예약이 있으면 RT_006
    await manager.launcher.stop_all()


async def test_a_canceled_sidecar_startup_releases_its_reservation(
    workspace, docker, healthy, monkeypatch
):
    """사이드카 기동 중에 취소돼도 예약이 풀린다 (#908)."""
    held, _ = hold_sidecars(monkeypatch)
    manager = sidecar_manager(workspace, docker)
    first = await deploy_while_sidecars_start(workspace, manager, held)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    await manager.deploy(SECOND)
    await manager.launcher.stop_all()


def two_sidecars(workspace: Path, agent_cpu: str, sidecar_cpu: str) -> None:
    """alpha (``agent_cpu``) 와 사이드카 `search` · `fetch` (각 ``sidecar_cpu``)."""
    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"]["resources"] = {"cpu": agent_cpu, "memory": "256Mi"}
    sidecar = {"image": "mcp/search:0.3.0", "resources": {"cpu": sidecar_cpu, "memory": "64Mi"}}
    doc["spec"]["mcp"] = {
        "servers": [
            {"name": name, "transport": "streamable-http", "sidecar": sidecar}
            for name in ("search", "fetch")
        ]
    }
    write(workspace / "agents" / ALPHA / "manifest.yaml", doc)


async def test_a_half_started_sidecar_set_is_counted_until_the_unwind_removes_it(
    workspace, docker, healthy, monkeypatch
):
    """사이드카 하나가 선 뒤 다음이 실패하면, 되감기가 지울 때까지 그 몫을 센다 (#908 qa).

    되감기의 사이드카 제거가 멈춘 동안: 남은 search 0.5 + beta 1.6 = 2.1 > 2.0. 제거 뒤에는 통과.
    """
    from aaestro.runtime.sidecars import McpSidecars

    ensure, stop = McpSidecars._ensure, McpSidecars.stop
    stopping, removed = asyncio.Event(), asyncio.Event()

    async def failing_ensure(self, deployment, agent, server, *args, **kwargs):
        if server.name == "fetch":
            raise AaestroError(
                category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="sidecar failed"
            )
        return await ensure(self, deployment, agent, server, *args, **kwargs)

    async def held_stop(self, agent, **kwargs):
        if agent == ALPHA:
            stopping.set()
            await removed.wait()
        return await stop(self, agent, **kwargs)

    monkeypatch.setattr(McpSidecars, "_ensure", failing_ensure)
    monkeypatch.setattr(McpSidecars, "stop", held_stop)
    quota_workspace(workspace)
    two_sidecars(workspace, "0.5", "0.5")
    sized(workspace, BETA, "0.25")  # 배포 검증은 그룹의 선언 전부를 센다
    manager = sidecar_manager(workspace, docker)
    first = asyncio.create_task(manager.deploy(FIRST))
    await stopping.wait()
    assert docker.find(hashed_name(NameKind.SIDECAR, _deploying(manager), ALPHA, "search"))
    # 선언만 줄여 배포 검증 (0.3 + 1.6) 을 통과시킨다 — 남은 사이드카는 만들 때의 0.5 를 쥔다
    two_sidecars(workspace, "0.1", "0.1")
    sized(workspace, BETA, "1.6")
    try:
        with pytest.raises(AaestroError) as excinfo:
            await manager.deploy(SECOND)
        assert excinfo.value.code == ErrorCode.RT_006
    finally:
        removed.set()
        with pytest.raises(AaestroError):
            await first

    await manager.deploy(SECOND)  # 되감기가 지운 뒤에는 예약이 풀렸다
    await manager.launcher.stop_all()


def _deploying(manager: DeploymentManager) -> str:
    """기동 중인 배포 하나의 id."""
    (deployment_id,) = manager._starts  # noqa: SLF001
    return deployment_id


async def test_a_launch_that_fits_exactly_is_not_refused_by_its_own_reservation(
    workspace, docker, healthy
):
    """기동 중 예약은 launcher.start 의 등록과 겹쳐 세지 않는다 — 딱 맞는 quota 는 통과한다 (#908).

    alpha 0.5 + 사이드카 1.25 + beta 0.25 = 2.0 = quota.
    """
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.25")
    sized(workspace, BETA, "0.25")
    manager = sidecar_manager(workspace, docker)

    await manager.deploy(FIRST)
    await manager.deploy(SECOND)
    await manager.launcher.stop_all()


async def reattach_while_sidecars_restart(
    workspace: Path,
    docker: FakeDockerClient,
    monkeypatch: pytest.MonkeyPatch,
    *,
    remove_agent: bool = False,
) -> tuple[DeploymentManager, DeploymentRecord, asyncio.Task, asyncio.Event]:
    """alpha (0.5 + 사이드카 1.0) 를 띄운 뒤 사이드카가 사라진 채 재부착하다 멈춘 manager (#1041).

    멈춘 사이 선언은 줄여 둔다 (사이드카 0.1, beta 1.25) — 배포 검증 (0.6 + 1.25) 은 통과하고
    기동 시점의 quota 검사만 남는다. ``remove_agent`` 면 alpha 컨테이너도 지워 재부착이 LOST 로
    끝난다. (manager, 배포, 재부착 태스크, 풀어 줌) 을 돌려준다.
    """
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")
    store = InMemoryDeploymentStore()
    record = await sidecar_manager(workspace, docker, store).deploy(FIRST)
    docker.remove(docker.find(sidecar_name(record)))
    if remove_agent:
        docker.remove(docker.find(created_name(docker, ALPHA)))
    held, release = hold_sidecars(monkeypatch)
    second = sidecar_manager(workspace, docker, store)
    reattaching = asyncio.create_task(second.reattach())
    await held.wait()
    with_sized_sidecar(workspace, "0.1")
    sized(workspace, BETA, "1.25")
    return second, record, reattaching, release


async def test_a_launch_during_reattach_counts_the_sidecars_being_restored(
    workspace, docker, healthy, monkeypatch
):
    """재부착이 사이드카를 다시 세우는 동안의 기동도 그 몫을 센다 (#1041).

    사이드카 1.0 + beta 1.25 = 2.25 > 2.0 — 세지 않으면 beta 만 세어 통과한다.
    """
    second, _, reattaching, release = await reattach_while_sidecars_restart(
        workspace, docker, monkeypatch
    )
    try:
        with pytest.raises(AaestroError) as excinfo:
            await second.deploy(SECOND)
        assert excinfo.value.code == ErrorCode.RT_006
    finally:
        release.set()
        touched = await reattaching
    assert [r.status for r in touched] == [DeploymentStatus.READY]
    await second.launcher.stop_all()


async def test_a_finished_reattach_counts_the_sidecars_once(
    workspace, docker, healthy, monkeypatch
):
    """넘겨받은 뒤에는 예약이 풀리고 실제 몫 하나만 남는다 — 딱 맞는 quota 는 통과한다 (#1041).

    alpha 0.5 + 사이드카 1.0 + beta 0.5 = 2.0 = quota.
    """
    second, record, reattaching, release = await reattach_while_sidecars_restart(
        workspace, docker, monkeypatch
    )
    release.set()
    await reattaching
    key = (record.deployment_id, ALPHA)
    assert key not in second.launcher.sidecars_reserved, "넘겨받은 뒤에도 예약이 남았다"
    assert second.launcher.sidecars_held[key].cpu_cores == 1.0
    sized(workspace, BETA, "0.5")

    await second.deploy(SECOND)
    await second.launcher.stop_all()


async def test_a_reattach_is_not_refused_by_the_quota(workspace, docker, healthy, monkeypatch):
    """재부착은 quota 로 거절하지 않는다 — 한도가 줄어도 떠 있던 배포는 그대로 붙는다 (#1041)."""
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")  # 배포 검증은 그룹의 선언 전부를 센다
    store = InMemoryDeploymentStore()
    record = await sidecar_manager(workspace, docker, store).deploy(FIRST)
    docker.remove(docker.find(sidecar_name(record)))
    global_group = yaml.safe_load((workspace / "groups" / "global.yaml").read_text("utf-8"))
    global_group["spec"]["quotas"] = {"cpu": "1.0"}  # alpha 0.5 + 사이드카 1.0 = 1.5 > 1.0
    write(workspace / "groups" / "global.yaml", global_group)

    second = sidecar_manager(workspace, docker, store)
    touched = await second.reattach()

    assert [r.status for r in touched] == [DeploymentStatus.READY]
    await second.launcher.stop_all()


async def test_a_lost_reattach_counts_its_restored_sidecars_until_teardown(
    workspace, docker, healthy, monkeypatch
):
    """다시 세운 뒤 레플리카가 없어 LOST 면 해체가 사이드카를 지울 때까지 그 몫을 센다 (#1041)."""
    second, record, reattaching, release = await reattach_while_sidecars_restart(
        workspace, docker, monkeypatch, remove_agent=True
    )
    release.set()
    touched = await reattaching
    assert [r.status for r in touched] == [DeploymentStatus.LOST]
    assert docker.find(sidecar_name(record)) is not None, "다시 세운 사이드카가 없다"

    with pytest.raises(AaestroError) as excinfo:
        await second.deploy(SECOND)
    assert excinfo.value.code == ErrorCode.RT_006

    await second.teardown(record.deployment_id)
    await second.deploy(SECOND)  # 해체가 사이드카를 지운 뒤에는 예약이 풀렸다
    await second.launcher.stop_all()


async def test_a_canceled_reattach_keeps_the_reservation_until_teardown(
    workspace, docker, healthy, monkeypatch
):
    """사이드카를 세우다 취소된 재부착의 예약은 해체가 사이드카를 치우면 풀린다 — 누수 없음 (#1041).

    취소된 사이드카 기동은 컨테이너를 남겼을 수 있어 그때까지는 센다.
    """
    second, record, reattaching, _ = await reattach_while_sidecars_restart(
        workspace, docker, monkeypatch
    )
    reattaching.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reattaching
    with pytest.raises(AaestroError) as excinfo:
        await second.deploy(SECOND)
    assert excinfo.value.code == ErrorCode.RT_006

    await second.teardown(record.deployment_id)
    assert not [k for k in second.launcher.sidecars_reserved if k[0] == record.deployment_id]
    await second.deploy(SECOND)
    await second.launcher.stop_all()


async def test_a_reattach_reserves_the_limits_a_reused_sidecar_was_started_with(
    workspace, docker, healthy, monkeypatch
):
    """다시 세우는 동안에도 떠 있는 사이드카는 만들 때의 한도로 센다 (#1041 리뷰).

    search 는 1.0 으로 떠 있고 선언만 0.1 로 줄었다, fetch 는 사라져 다시 선다. 선언으로 세면
    0.2 + beta 1.25 = 1.45 라 통과, 실제 1.0 + 0.1 + 1.25 = 2.35 > 2.0 은 RT_006.
    """
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0", ("fetch", "0.1", "64Mi"))
    sized(workspace, BETA, "0.25")
    store = InMemoryDeploymentStore()
    record = await sidecar_manager(workspace, docker, store).deploy(FIRST)
    docker.remove(docker.find(hashed_name(NameKind.SIDECAR, record.deployment_id, ALPHA, "fetch")))
    with_sized_sidecar(workspace, "0.1", ("fetch", "0.1", "64Mi"))
    held, release = hold_sidecars(monkeypatch)
    second = sidecar_manager(workspace, docker, store)
    with structlog.testing.capture_logs() as logs:
        reattaching = asyncio.create_task(second.reattach())
        await held.wait()
    sized(workspace, BETA, "1.25")
    try:
        with pytest.raises(AaestroError) as excinfo:
            await second.deploy(SECOND)
        assert excinfo.value.code == ErrorCode.RT_006
    finally:
        release.set()
        touched = await reattaching
    assert [r.status for r in touched] == [DeploymentStatus.READY]
    # 사라진 fetch 는 다시 세울 대상이지 확인 실패가 아니다
    assert not [e for e in logs if e["log_level"] == "error"], logs
    await second.launcher.stop_all()


async def test_a_reattach_does_not_reserve_sidecars_of_an_agent_added_after_deploy(
    workspace, docker, healthy
):
    """배포 뒤 그래프에 더해진 에이전트의 사이드카는 재부착이 예약하지 않는다 (#1041 리뷰).

    해체는 기록된 이름만 치운다 — 예약이 남으면 해체 뒤에도 1.0 + beta 1.4 = 2.4 > 2.0 이다.
    """
    quota_workspace(workspace)
    sized(workspace, BETA, "0.25")
    write(workspace / "graphs" / f"{FIRST}.yaml", graph_doc(FIRST, [BETA]))
    store = InMemoryDeploymentStore()
    record = await sidecar_manager(workspace, docker, store).deploy(FIRST)
    write(workspace / "graphs" / f"{FIRST}.yaml", graph_doc(FIRST, [BETA, ALPHA]))
    with_sized_sidecar(workspace, "1.0")
    second = sidecar_manager(workspace, docker, store)
    await second.reattach()
    assert docker.find(hashed_name(NameKind.SIDECAR, record.deployment_id, ALPHA, "search")) is None

    await second.teardown(record.deployment_id)
    assert not [k for k in second.launcher.sidecars_reserved if k[0] == record.deployment_id]
    with_sized_sidecar(workspace, "0.1")  # 배포 검증 (0.6 + 1.4) 은 통과시킨다
    sized(workspace, BETA, "1.4")
    await second.deploy(SECOND)
    await second.launcher.stop_all()


def sidecar_doc(name: str, cpu: str, sidecar_cpu: str) -> dict:
    """``cpu`` 코어 · 256Mi 의 에이전트와 사이드카 `search` (``sidecar_cpu`` · 64Mi)."""
    doc = agent_doc(name)
    doc["spec"]["runtime"]["resources"] = {"cpu": cpu, "memory": "256Mi"}
    sidecar = {"image": "mcp/search:0.3.0", "resources": {"cpu": sidecar_cpu, "memory": "64Mi"}}
    doc["spec"]["mcp"] = {
        "servers": [{"name": "search", "transport": "streamable-http", "sidecar": sidecar}]
    }
    return doc


def limit_quota(workspace: Path, manager: DeploymentManager, kind: str) -> None:
    """CPU 2.0 을 그룹 quota (``group``) 또는 호스트 한도 (``host``) 로 건다."""
    if kind == "host":
        global_group = yaml.safe_load((workspace / "groups" / "global.yaml").read_text("utf-8"))
        global_group["spec"]["quotas"] = {"cpu": "100"}
        write(workspace / "groups" / "global.yaml", global_group)
        manager.launcher.host_cpu_cores = 2.0


async def reattach_held_before_two_deployments(
    workspace: Path, docker: FakeDockerClient, monkeypatch: pytest.MonkeyPatch, kind: str
) -> tuple[DeploymentManager, list[DeploymentRecord], asyncio.Task, asyncio.Event]:
    """first (alpha 0.5 + 사이드카 0.1) · second (beta 0.6 + 사이드카 0.2) 를 띄운 뒤 재부착이
    first 의 사이드카를 다시 세우다 멈춘 manager (#1050).

    second 는 아직 차례가 오지 않았고 first 의 alpha 는 아직 넘겨받지 않았다. 멈춘 사이 선언은
    줄여 둔다 (alpha 0.1, beta 0.6, 사이드카 없음) — 배포 검증은 통과하고 기동 시점의 quota 만
    남는다.
    """
    quota_workspace(workspace)
    write(workspace / "agents" / ALPHA / "manifest.yaml", sidecar_doc(ALPHA, "0.5", "0.1"))
    write(workspace / "agents" / BETA / "manifest.yaml", sidecar_doc(BETA, "0.6", "0.2"))
    store = InMemoryDeploymentStore()
    first = sidecar_manager(workspace, docker, store)
    records = [await first.deploy(FIRST), await first.deploy(SECOND)]
    docker.remove(docker.find(sidecar_name(records[0])))
    held, release = hold_sidecars(monkeypatch)
    second = sidecar_manager(workspace, docker, store)
    limit_quota(workspace, second, kind)
    reattaching = asyncio.create_task(second.reattach())
    await held.wait()
    sized(workspace, ALPHA, "0.1")
    sized(workspace, BETA, "0.6")
    return second, records, reattaching, release


async def refused_at_launch(manager: DeploymentManager, graph: str) -> None:
    """기동 시점의 quota 검사 (`launcher.admit`) 가 거절하는지 — 배포 검증의 RT_006 과 가른다."""
    with structlog.testing.capture_logs() as logs, pytest.raises(AaestroError) as excinfo:
        await manager.deploy(graph)
    assert excinfo.value.code == ErrorCode.RT_006
    assert any(e["event"] == "agent launch refused by quota" for e in logs), logs


@pytest.mark.parametrize("kind", ["group", "host"])
async def test_a_launch_during_reattach_counts_replicas_not_yet_adopted(
    workspace, docker, healthy, monkeypatch, kind
):
    """재부착이 기다리는 배포의 아직 넘겨받지 않은 레플리카 몫도 센다 (#1050).

    alpha 0.5 (아직 넘겨받지 않음) + 사이드카 0.1 + second 의 beta 0.6 + 사이드카 0.2 + 새 beta 0.7
    = 2.1 > 2.0. alpha 를 세지 않으면 1.6 이라 통과한다.
    """
    second, _, reattaching, release = await reattach_held_before_two_deployments(
        workspace, docker, monkeypatch, kind
    )
    sized(workspace, BETA, "0.7")
    try:
        await refused_at_launch(second, SECOND)
    finally:
        release.set()
        touched = await reattaching
    assert [r.status for r in touched] == [DeploymentStatus.READY, DeploymentStatus.READY]
    await second.launcher.stop_all()


@pytest.mark.parametrize("kind", ["group", "host"])
async def test_a_launch_during_reattach_counts_the_unreached_deployment(
    workspace, docker, healthy, monkeypatch, kind
):
    """아직 차례가 오지 않은 배포의 에이전트 · 사이드카 몫도 센다 (#1050).

    alpha 0.5 + 사이드카 0.1 + second 의 beta 0.6 + 사이드카 0.2 (아직 차례가 오지 않음) + 새 beta
    0.7 = 2.1 > 2.0. second 를 세지 않으면 1.3 이라 통과한다.
    """
    second, records, reattaching, release = await reattach_held_before_two_deployments(
        workspace, docker, monkeypatch, kind
    )
    sized(workspace, BETA, "0.7")
    try:
        assert (records[1].deployment_id, BETA) in second.launcher.sidecars_reserved
        await refused_at_launch(second, SECOND)
    finally:
        release.set()
        await reattaching
    await second.launcher.stop_all()


async def test_a_finished_reattach_leaves_no_prereservation(
    workspace, docker, healthy, monkeypatch
):
    """재부착이 끝나면 선예약은 남지 않는다 — 넘겨받은 몫만 센다 (#1050).

    alpha 0.5 + 0.1 + beta 0.6 + 0.2 = 1.4, 새 beta 0.6 은 딱 2.0 이라 통과한다.
    """
    second, records, reattaching, release = await reattach_held_before_two_deployments(
        workspace, docker, monkeypatch, "group"
    )
    release.set()
    await reattaching
    assert second.launcher._reserved == {}, "넘겨받은 뒤에도 선예약이 남았다"
    assert {(r.deployment_id, ALPHA if i == 0 else BETA) for i, r in enumerate(records)} == set(
        second.launcher.sidecars_held
    )
    assert not second.launcher.sidecars_reserved
    await second.deploy(SECOND)
    await second.launcher.stop_all()


async def test_a_lost_reattach_leaves_no_replica_prereservation(
    workspace, docker, healthy, monkeypatch
):
    """넘겨받지 못한 (lost) 배포의 레플리카 선예약은 풀린다 (#1050).

    사이드카 몫은 #1041 대로 해체까지 남는다.
    """
    second, records, reattaching, release = await reattach_held_before_two_deployments(
        workspace, docker, monkeypatch, "group"
    )
    docker.remove(docker.find(hashed_name(NameKind.AGENT, records[0].deployment_id, ALPHA, "0")))
    release.set()
    touched = await reattaching
    assert [r.status for r in touched] == [DeploymentStatus.LOST, DeploymentStatus.READY]
    assert second.launcher._reserved == {}
    assert (records[0].deployment_id, ALPHA) in second.launcher.sidecars_reserved  # #1041
    await second.launcher.stop_all()


async def test_a_canceled_reattach_releases_the_prereservations(
    workspace, docker, healthy, monkeypatch
):
    """취소된 재부착은 선예약을 남기지 않는다 — 다시 세우던 사이드카 몫만 해체까지 센다 (#1050)."""
    second, records, reattaching, _ = await reattach_held_before_two_deployments(
        workspace, docker, monkeypatch, "group"
    )
    reattaching.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reattaching
    assert second.launcher._reserved == {}
    assert set(second.launcher.sidecars_reserved) == {(records[0].deployment_id, ALPHA)}


async def test_a_failed_reattach_releases_the_prereservations(
    workspace, docker, healthy, monkeypatch
):
    """재부착이 예외로 끊겨도 선예약을 남기지 않는다 (#1050)."""
    quota_workspace(workspace)
    write(workspace / "agents" / BETA / "manifest.yaml", sidecar_doc(BETA, "0.6", "0.2"))
    sized(workspace, ALPHA, "0.5")
    store = InMemoryDeploymentStore()
    first = sidecar_manager(workspace, docker, store)
    records = [await first.deploy(FIRST), await first.deploy(SECOND)]
    second = sidecar_manager(workspace, docker, store)

    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr(second, "_adopt_names", broken)
    with pytest.raises(RuntimeError):
        await second.reattach()
    assert second.launcher._reserved == {}
    assert not [k for k in second.launcher.sidecars_reserved if k[0] == records[1].deployment_id]
    await first.launcher.stop_all()


async def test_a_reattach_keeps_a_sidecar_reservation_a_teardown_left(
    workspace, docker, healthy, monkeypatch
):
    """재부착이 기다리는 동안 해체가 남긴 사이드카 예약은 재부착이 놓지 않는다 (#1050 리뷰).

    해체가 second 의 beta 사이드카를 지우지 못해 실제 몫 (1.3) 으로 다시 잡았다. 취소된 재부착이
    그것을 지우면 alpha 사이드카 0.1 + 새 beta 0.7 = 0.8 이라 통과한다 — 남으면 2.1 > 2.0 이다.
    """
    second, records, reattaching, _ = await reattach_held_before_two_deployments(
        workspace, docker, monkeypatch, "group"
    )
    beta = second.catalog.agent(BETA)
    left = (records[1].deployment_id, BETA)
    assert left in second.launcher.sidecars_reserved  # 선예약
    second.launcher.reserve_sidecars(
        beta, deployment=records[1].deployment_id, held=ResourceTotals(cpu_cores=1.3)
    )
    reattaching.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reattaching
    assert second.launcher.sidecars_reserved[left][0].cpu_cores == 1.3
    sized(workspace, BETA, "0.7")
    await refused_at_launch(second, SECOND)


async def test_a_reattach_keeps_a_replica_reservation_it_did_not_make(
    workspace, docker, healthy, monkeypatch
):
    """재부착 전에 있던 레플리카 예약은 재부착이 놓지 않는다 (#1050 리뷰)."""
    quota_workspace(workspace)
    sized(workspace, ALPHA, "0.5")
    store = InMemoryDeploymentStore()
    first = sidecar_manager(workspace, docker, store)
    record = await first.deploy(FIRST)
    second = sidecar_manager(workspace, docker, store)
    key = (record.deployment_id, ALPHA, 0)
    second.launcher._reserved[key] = second.catalog.agent(ALPHA)

    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr(second, "_adopt_names", broken)
    with pytest.raises(RuntimeError):
        await second.reattach()
    assert key in second.launcher._reserved
    await first.launcher.stop_all()


async def test_a_reattach_failing_while_prereserving_leaves_nothing(
    workspace, docker, healthy, monkeypatch
):
    """선예약을 채우는 도중의 예외에도 잡은 것은 놓인다 (#1050 리뷰)."""
    quota_workspace(workspace)
    write(workspace / "agents" / ALPHA / "manifest.yaml", sidecar_doc(ALPHA, "0.5", "0.1"))
    write(workspace / "agents" / BETA / "manifest.yaml", sidecar_doc(BETA, "0.6", "0.2"))
    store = InMemoryDeploymentStore()
    first = sidecar_manager(workspace, docker, store)
    await first.deploy(FIRST)
    await first.deploy(SECOND)
    second = sidecar_manager(workspace, docker, store)
    original = second.launcher.reserve_sidecars
    calls = itertools.count()

    def flaky(*args: object, **kwargs: object) -> None:
        if next(calls) == 1:
            raise RuntimeError("ledger broke")
        original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(second.launcher, "reserve_sidecars", flaky)
    with pytest.raises(RuntimeError, match="ledger broke"):
        await second.reattach()
    assert second.launcher._reserved == {}
    assert second.launcher.sidecars_reserved == {}
    await first.launcher.stop_all()


async def test_prereservation_skips_only_unreadable_declarations(workspace, docker, healthy):
    """읽지 못한 매니페스트 · 그래프는 그 몫만 빠지고 WARN 을 남긴다 (#1050 리뷰)."""
    quota_workspace(workspace)
    sized(workspace, ALPHA, "0.5")
    sized(workspace, BETA, "0.5")
    write(workspace / "graphs" / f"{BOTH}.yaml", graph_doc(BOTH, [ALPHA, BETA]))
    store = InMemoryDeploymentStore()
    first = sidecar_manager(workspace, docker, store)
    record = await first.deploy(BOTH)
    second = sidecar_manager(workspace, docker, store)
    (workspace / "agents" / BETA / "manifest.yaml").unlink()
    with structlog.testing.capture_logs() as logs:
        readable = second._prereservable(store.list())
    assert [(r.deployment_id, sorted(m)) for r, m in readable] == [(record.deployment_id, [ALPHA])]
    warned = [e for e in logs if e["event"] == "agent not prereserved, manifest unreadable"]
    assert [(e["agent"], e["deployment_id"]) for e in warned] == [(BETA, record.deployment_id)]
    assert warned[0]["error_code"]

    (workspace / "graphs" / f"{BOTH}.yaml").unlink()
    with structlog.testing.capture_logs() as logs:
        assert second._prereservable(store.list()) == []
    assert [e["event"] for e in logs] == ["deployment not prereserved, graph unreadable"]
    assert logs[0]["deployment_id"] == record.deployment_id
    await first.launcher.stop_all()


async def restarted_beside_a_lost_deployment(
    workspace: Path, docker: FakeDockerClient, kind: str
) -> tuple[DeploymentManager, DeploymentRecord]:
    """first (alpha 0.5 + 사이드카 1.0) 가 레플리카를 잃어 LOST 로 남고 사이드카만 남은 뒤 다시 뜬
    manager — 아직 재부착하지 않았다 (#910).

    선언은 줄여 둔다 (사이드카 0.1) — 남은 사이드카는 만들 때의 1.0 을 쥔다.
    """
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")  # 배포 검증은 그룹의 선언 전부를 센다
    store = InMemoryDeploymentStore()
    record = await sidecar_manager(workspace, docker, store).deploy(FIRST)
    docker.remove(docker.find(created_name(docker, ALPHA)))
    touched = await sidecar_manager(workspace, docker, store).reattach()
    assert [r.status for r in touched] == [DeploymentStatus.LOST]
    assert docker.find(sidecar_name(record)) is not None, "사이드카가 남지 않았다 — 검사가 공허하다"
    with_sized_sidecar(workspace, "0.1")
    restarted = sidecar_manager(workspace, docker, store)
    limit_quota(workspace, restarted, kind)
    return restarted, record


@pytest.mark.parametrize("kind", ["group", "host"])
async def test_a_restart_counts_the_sidecars_left_by_a_lost_deployment(
    workspace, docker, healthy, kind
):
    """재시작 뒤 재부착이 LOST 배포에 남은 사이드카를 해체까지 다시 센다 (#910).

    남은 사이드카 1.0 + beta 1.25 = 2.25 > 2.0 — 세지 않으면 beta 만 세어 통과한다. 해체가
    사이드카를 지우면 예약이 풀려 통과한다.
    """
    restarted, record = await restarted_beside_a_lost_deployment(workspace, docker, kind)
    await restarted.reattach()
    sized(workspace, BETA, "1.25")

    await refused_at_launch(restarted, SECOND)

    await restarted.teardown(record.deployment_id)
    assert docker.find(sidecar_name(record)) is None
    assert not restarted.launcher.sidecars_reserved
    await restarted.deploy(SECOND)
    await restarted.launcher.stop_all()


async def test_a_restart_beside_a_lost_deployment_admits_a_launch_that_fits_exactly(
    workspace, docker, healthy
):
    """남은 사이드카 1.0 + beta 1.0 = 2.0 = quota — 과대 계산하지 않는다 (#910)."""
    restarted, _ = await restarted_beside_a_lost_deployment(workspace, docker, "group")
    await restarted.reattach()
    sized(workspace, BETA, "1.0")

    await restarted.deploy(SECOND)
    await restarted.launcher.stop_all()


async def test_a_restart_does_not_count_a_lost_deployment_without_sidecars(
    workspace, docker, healthy
):
    """사이드카가 이미 없는 LOST 배포는 아무것도 예약하지 않는다 (#910)."""
    restarted, record = await restarted_beside_a_lost_deployment(workspace, docker, "group")
    docker.remove(docker.find(sidecar_name(record)))
    await restarted.reattach()

    assert not restarted.launcher.sidecars_reserved
    sized(workspace, BETA, "1.25")
    await restarted.deploy(SECOND)
    await restarted.launcher.stop_all()


async def test_a_restart_does_not_count_a_sidecar_labeled_for_another_deployment(
    workspace, docker, healthy
):
    """배포 라벨이 다른 사이드카는 그 LOST 배포의 몫으로 세지 않는다 (#910)."""
    restarted, record = await restarted_beside_a_lost_deployment(workspace, docker, "group")
    (created,) = [c for c in docker.created if c["name"] == sidecar_name(record)]
    created["labels"] = {**created["labels"], DEPLOYMENT_LABEL: "dep-someone-else"}
    await restarted.reattach()

    assert not restarted.launcher.sidecars_reserved
    await restarted.launcher.stop_all()


async def test_a_restart_keeps_a_sidecar_reservation_that_already_exists(
    workspace, docker, healthy
):
    """이미 예약된 키는 덮어쓰지도 더하지도 않는다 — 두 번 세지 않는다 (#910)."""
    restarted, record = await restarted_beside_a_lost_deployment(workspace, docker, "group")
    key = (record.deployment_id, ALPHA)
    existing = (ResourceTotals(cpu_cores=0.3), "global")
    restarted.launcher.sidecars_reserved[key] = existing
    await restarted.reattach()
    assert restarted.launcher.sidecars_reserved[key] is existing

    del restarted.launcher.sidecars_reserved[key]
    await restarted.reattach()
    restored = restarted.launcher.sidecars_reserved[key]
    await restarted.reattach()  # 다시 돌아도 같은 예약 그대로
    assert restarted.launcher.sidecars_reserved[key] is restored
    assert restored[0].cpu_cores == 1.0
    await restarted.launcher.stop_all()


async def test_a_restart_counts_left_sidecars_by_their_limits_without_declarations(
    workspace, docker, healthy
):
    """선언을 읽지 못한 에이전트만 실제 한도로 호스트 합계에 센다 — 그룹은 모른다 (#910)."""
    restarted, record = await restarted_beside_a_lost_deployment(workspace, docker, "host")
    (workspace / "agents" / ALPHA / "manifest.yaml").unlink()
    with structlog.testing.capture_logs() as logs:
        await restarted.reattach()

    totals, group = restarted.launcher.sidecars_reserved[(record.deployment_id, ALPHA)]
    assert (totals.cpu_cores, group) == (1.0, None)
    warned = [e for e in logs if e["event"].startswith("left agent manifest unreadable")]
    assert [e["agent"] for e in warned] == [ALPHA]
    sized(workspace, BETA, "1.25")
    await refused_at_launch(restarted, SECOND)
    await restarted.launcher.stop_all()


async def test_restore_reads_each_declaration_on_its_own(workspace, docker, healthy):
    """한 매니페스트를 읽지 못해도 다른 에이전트는 선언으로 센다 — WARN 은 그 에이전트만 (#910)."""
    write(workspace / "agents" / GAMMA / "manifest.yaml", agent_doc(GAMMA))
    write(workspace / "graphs" / f"{BOTH}.yaml", graph_doc(BOTH, [ALPHA, GAMMA]))
    manager = sidecar_manager(workspace, docker)
    record = await manager.deploy(BOTH)
    (workspace / "agents" / GAMMA / "manifest.yaml").unlink()
    with structlog.testing.capture_logs() as logs:
        found = manager._restore_declarations(record)
    assert found[ALPHA] is not None and found[ALPHA].name == ALPHA
    assert found[GAMMA] is None
    warned = [e for e in logs if e["log_level"] == "warning"]
    assert [(e["agent"], e["deployment_id"]) for e in warned] == [(GAMMA, record.deployment_id)]
    await manager.launcher.stop_all()


async def test_a_restart_counts_the_declared_share_of_a_sidecar_whose_limits_are_unreadable(
    workspace, docker, healthy
):
    """한도를 읽지 못한 남은 사이드카는 선언 몫으로 세고 WARN 을 남긴다 (#910)."""
    restarted, record = await restarted_beside_a_lost_deployment(workspace, docker, "group")
    docker._hardening_error = RuntimeError("inspect failed")
    with structlog.testing.capture_logs() as logs:
        await restarted.reattach()

    totals, _ = restarted.launcher.sidecars_reserved[(record.deployment_id, ALPHA)]
    assert totals.cpu_cores == 0.1  # 줄인 선언 — 실제 1.0 은 읽지 못했다
    warned = [e for e in logs if e["event"] == "left mcp sidecar limits unreadable"]
    assert [(e["agent"], e["counted_by"]) for e in warned] == [(ALPHA, "declaration")]
    await restarted.launcher.stop_all()


async def test_a_restart_keeps_counting_sidecars_after_one_label_lookup_fails(
    workspace, docker, healthy, monkeypatch
):
    """한 사이드카의 라벨을 읽지 못해도 나머지는 센다 (#910)."""
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "0.5", ("fetch", "0.5", "64Mi"))
    sized(workspace, BETA, "0.25")
    store = InMemoryDeploymentStore()
    record = await sidecar_manager(workspace, docker, store).deploy(FIRST)
    docker.remove(docker.find(created_name(docker, ALPHA)))
    await sidecar_manager(workspace, docker, store).reattach()
    with_sized_sidecar(workspace, "0.1", ("fetch", "0.1", "64Mi"))
    search = docker.find(hashed_name(NameKind.SIDECAR, record.deployment_id, ALPHA, "search"))
    labels_of = docker.labels_of

    def flaky(container_id: str) -> dict[str, str]:
        if container_id == search:
            raise RuntimeError("labels unreadable")
        return labels_of(container_id)

    monkeypatch.setattr(docker, "labels_of", flaky)
    restarted = sidecar_manager(workspace, docker, store)
    with structlog.testing.capture_logs() as logs:
        await restarted.reattach()

    totals, _ = restarted.launcher.sidecars_reserved[(record.deployment_id, ALPHA)]
    assert totals.cpu_cores == 0.5  # fetch 의 실제 한도 — search 는 세지 못했다
    warned = [e for e in logs if e["event"].startswith("left mcp sidecar labels unreadable")]
    assert [e["agent"] for e in warned] == [ALPHA]
    await restarted.launcher.stop_all()


async def test_a_restart_restores_an_old_lost_record_without_names_from_its_graph(
    workspace, docker, healthy
):
    """이름이 빈 옛 LOST 기록은 그래프의 노드 에이전트로 남은 사이드카를 센다 (#910)."""
    restarted, record = await restarted_beside_a_lost_deployment(workspace, docker, "group")
    stored = restarted.store.get(record.deployment_id)
    restarted.store.upsert(dataclasses.replace(stored, declared=(), agents=()))
    await restarted.reattach()

    totals, _ = restarted.launcher.sidecars_reserved[(record.deployment_id, ALPHA)]
    assert totals.cpu_cores == 1.0
    await restarted.launcher.stop_all()


async def test_a_reattach_that_loses_a_ready_deployment_counts_its_left_sidecars(
    workspace, docker, healthy
):
    """READY 기록이 이번 재부착에서 사이드카를 되살리기 전에 LOST 가 돼도 그 사이드카를 센다 (#910).

    secrets 를 해석하지 못해 선언 재구성에서 LOST — 남은 사이드카 1.0 + beta 1.25 = 2.25 > 2.0.
    """
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")
    store = InMemoryDeploymentStore()
    await sidecar_manager(workspace, docker, store).deploy(FIRST)
    with_sized_sidecar(workspace, "0.1")
    restarted = sidecar_manager(workspace, docker, store)
    secrets, restarted.secrets = restarted.secrets, EnvSecretSource({})
    touched = await restarted.reattach()
    restarted.secrets = secrets

    assert [r.status for r in touched] == [DeploymentStatus.LOST]
    sized(workspace, BETA, "1.25")
    await refused_at_launch(restarted, SECOND)
    await restarted.launcher.stop_all()


async def test_a_sidecar_lookup_failure_loses_only_its_deployment(workspace, docker, healthy):
    """사이드카를 찾다 날 SDK 예외가 나도 그 배포만 lost — 뒤의 배포는 재부착된다 (#649 리뷰)."""
    with_sidecar(workspace)
    write(workspace / "agents" / GAMMA / "manifest.yaml", agent_doc(GAMMA))
    write(workspace / "graphs" / f"{OTHER}.yaml", graph_doc(OTHER, [GAMMA]))
    store = InMemoryDeploymentStore()
    broken = await sidecar_manager(workspace, docker, store).deploy(TWO)
    fine = await sidecar_manager(workspace, docker, store).deploy(OTHER)

    class Flaky(TrackingDocker):
        def find(self, name: str) -> str | None:
            if name == sidecar_name(broken):
                raise RuntimeError("daemon hiccup")
            return super().find(name)

    later = Flaky()
    later.created, later.removed, later.started = docker.created, docker.removed, docker.started
    second = sidecar_manager(workspace, later, store)

    touched = {r.deployment_id: r for r in await second.reattach()}

    assert touched[broken.deployment_id].status == DeploymentStatus.LOST
    assert f"mcp sidecars not restored: {ALPHA}" in (touched[broken.deployment_id].error or "")
    assert touched[fine.deployment_id].status == DeploymentStatus.READY
    assert launched_names(second.launcher) == [(GAMMA, 0)]
    await second.launcher.stop_all()


async def reattached_with_a_shrunk_sidecar(workspace, docker, store) -> DeploymentManager:
    """사이드카 1.0 으로 띄우고 선언을 0.25 로 줄인 뒤 재부착한 manager — alpha 실제 몫 1.5."""
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")
    first = await sidecar_manager(workspace, docker, store).deploy(FIRST)
    with_sized_sidecar(workspace, "0.25")
    second = sidecar_manager(workspace, docker, store)
    await second.reattach()
    assert has_launched(second.launcher, ALPHA, 0), "재부착되지 않았다"
    second.first_deployment = first  # type: ignore[attr-defined] — 사이드카 이름을 찾는 테스트용
    return second


@pytest.mark.parametrize(("beta", "refused"), [("1.0", True), ("0.5", False)])
async def test_a_reused_sidecar_is_still_counted_after_its_agent_is_replaced(
    workspace, docker, healthy, beta, refused
):
    """레플리카 교체는 사이드카를 다시 세우지 않는다 — 교체 뒤에도 실제 한도로 센다 (#649 리뷰).

    실제 0.5 + 1.0 + beta 1.0 = 2.5 > 2.0, 교체가 몫을 잊으면 0.75 + 1.0 = 1.75 로 통과한다.
    대조군 beta 0.5 는 실제로 딱 2.0.
    """
    store = InMemoryDeploymentStore()
    second = await reattached_with_a_shrunk_sidecar(workspace, docker, store)
    sidecar = docker.find(sidecar_name(second.first_deployment))
    assert sidecar is not None
    launched = second.launcher.launched[launched_key(second.launcher, ALPHA, 0)]
    launched.lifecycle.transition(AgentState.UNHEALTHY)  # 재시작은 Unhealthy 에서 온다
    await second.launcher._replace(launched)  # noqa: SLF001 — 재시작 경로를 직접 태운다
    assert second.launcher.launched[launched_key(second.launcher, ALPHA, 0)] is not launched, (
        "교체되지 않았다"
    )
    assert docker.find(sidecar_name(second.first_deployment)) == sidecar, (
        "교체가 사이드카를 다시 세웠다"
    )
    sized(workspace, BETA, beta)

    if refused:
        with pytest.raises(AaestroError) as excinfo:
            await second.deploy(SECOND)
        assert excinfo.value.code == ErrorCode.RT_006
    else:
        await second.deploy(SECOND)
    await second.launcher.stop_all()


@pytest.mark.parametrize(("quota", "refused"), [("1.0", True), ("1.5", False)])
async def test_the_replacement_launch_counts_the_reused_sidecar(
    workspace, docker, healthy, quota, refused
):
    """교체 기동 자신의 quota 검사도 사이드카의 실제 한도를 센다 — 옛 엔트리를 지운 뒤라도.

    alpha 0.5 + 사이드카 실제 1.0 = 1.5. 한도 1.0 이면 거절 (선언으로는 0.75), 1.5 면 통과.
    """
    store = InMemoryDeploymentStore()
    second = await reattached_with_a_shrunk_sidecar(workspace, docker, store)
    global_group = yaml.safe_load((workspace / "groups" / "global.yaml").read_text("utf-8"))
    global_group["spec"]["quotas"] = {"cpu": quota}
    write(workspace / "groups" / "global.yaml", global_group)
    launched = second.launcher.launched[launched_key(second.launcher, ALPHA, 0)]
    launched.lifecycle.transition(AgentState.UNHEALTHY)

    if refused:
        with pytest.raises(AaestroError) as excinfo:
            await second.launcher._replace(launched)  # noqa: SLF001
        assert excinfo.value.code == ErrorCode.RT_006
        # 거절된 교체는 원래 레플리카를 되돌린다 — 사이드카 몫도 계속 센다
        assert second.launcher.launched[launched_key(second.launcher, ALPHA, 0)] is launched
        assert any(k[1] == ALPHA for k in second.launcher.sidecars_held)
    else:
        await second.launcher._replace(launched)  # noqa: SLF001
        assert second.launcher.launched[launched_key(second.launcher, ALPHA, 0)] is not launched
    await second.launcher.stop_all()
    assert not any(k[1] == ALPHA for k in second.launcher.sidecars_held), (
        "마지막 레플리카를 멈췄는데 몫이 남았다"
    )


async def test_a_redeploy_that_rebuilds_the_sidecar_drops_the_old_limits(
    workspace, docker, healthy
):
    """해체 뒤 재배포는 사이드카를 지금 선언으로 새로 세운다 — 옛 실제 한도를 과다 계산하지 않는다.

    재배포 뒤 0.5 + 0.25 (새 사이드카) + beta 1.0 = 1.75 — 옛 1.0 을 남기면 2.5 로 거절된다.
    """
    store = InMemoryDeploymentStore()
    second = await reattached_with_a_shrunk_sidecar(workspace, docker, store)
    [record] = [r for r in second.deployments() if r.graph == FIRST]
    await second.teardown(record.deployment_id)
    await second.deploy(FIRST)
    sized(workspace, BETA, "1.0")

    await second.deploy(SECOND)
    await second.launcher.stop_all()


async def test_reattach_refuses_an_agent_whose_limits_cannot_be_read(workspace, docker, healthy):
    """한도를 읽지 못한 컨테이너는 선언으로 세지 않고 붙이지 않는다 (#649)."""
    quota_workspace(workspace)
    store = InMemoryDeploymentStore()
    await wired_manager(workspace, docker, store).deploy(FIRST)
    alpha = docker.find(created_name(docker, ALPHA))

    class Unreadable(TrackingDocker):
        def hardening_of(self, container_id: str) -> dict:
            if container_id == alpha:
                raise RuntimeError("daemon hiccup")
            return super().hardening_of(container_id)

    later = Unreadable()
    later.created = list(docker.created)
    second = wired_manager(workspace, later, store)

    touched = await second.reattach()

    assert [(r.status, r.error) for r in touched] == [
        (DeploymentStatus.LOST, f"network isolation unverifiable: {ALPHA}")
    ]
    assert second.launcher.launched == {}


# --- 되감기 -----------------------------------------------------------------------


async def test_a_launch_failure_rolls_back_what_was_started(manager, docker, monkeypatch):
    """유령 컨테이너는 05 Consistency 3 위반 — 하나가 못 뜨면 앞서 뜬 것을 내린다."""
    original = docker.create
    calls = {"n": 0}

    def flaky(**kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("daemon hiccup")
        return original(**kwargs)

    monkeypatch.setattr(docker, "create", flaky)

    with pytest.raises(AaestroError):
        await manager.deploy(TWO)

    record = manager.deployments()[0]
    assert record.status == DeploymentStatus.FAILED
    assert record.error
    assert running(docker) == [], "먼저 뜬 컨테이너가 남았다"


async def test_agents_that_never_get_healthy_time_out_and_roll_back(workspace, docker, monkeypatch):
    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    monkeypatch.setattr(ControlClient, "health", sick)
    catalog = Catalog.under(workspace)
    ticks = iter(range(0, 100, 10))
    manager = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=AgentLauncher(
            engine=DockerEngine(client=docker), health_interval_s=10.0, health_sleep=Tick()
        ),
        store=InMemoryDeploymentStore(),
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        ready_timeout_s=30.0,
        ready_poll_s=0.0,
        sleep=NoSleep(),
        clock=lambda: next(ticks),
    )

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(TWO)

    assert excinfo.value.code == ErrorCode.RT_002
    assert running(docker) == []
    assert manager.deployments()[0].status == DeploymentStatus.FAILED


class RefusingStore(InMemoryDeploymentStore):
    """지정한 상태의 쓰기를 저장소 오류로 거절한다 — ``commit`` 이면 READY 는 쓴 뒤에 거절한다."""

    def __init__(
        self,
        *refused: DeploymentStatus,
        commit: bool = False,
        commit_failed: bool = False,
        times: int | None = None,
        raises: type[Exception] | None = None,
    ) -> None:
        super().__init__()
        self.refused, self.commit, self.times = set(refused), commit, times
        self.commit_failed, self.raises = commit_failed, raises
        self.errors: list[AaestroError] = []

    def upsert(self, record: DeploymentRecord) -> None:
        if record.status not in self.refused or self.times == 0:
            super().upsert(record)
            return
        if self.times is not None:
            self.times -= 1
        if (self.commit and record.status == DeploymentStatus.READY) or (
            self.commit_failed and record.status == DeploymentStatus.FAILED
        ):
            super().upsert(record)
        if self.raises is not None:
            raise self.raises("store down")
        error = AaestroError(
            ErrorCategory.STORAGE, ErrorCode.STOR_003, "store down", retryable=True
        )
        self.errors.append(error)
        raise error from OSError("disk")


def _manager_on(workspace: Path, docker: FakeDockerClient, store) -> DeploymentManager:
    catalog = Catalog.under(workspace)
    return DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=AgentLauncher(
            engine=DockerEngine(client=docker), health_interval_s=10.0, health_sleep=Tick()
        ),
        store=store,
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        ready_timeout_s=5.0,
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )


def _assert_rolled_back(manager: DeploymentManager, docker: FakeDockerClient) -> None:
    (record,) = manager.store.list()
    assert manager.launcher.launched == {}
    assert running(docker) == [], "READY 쓰기 실패 뒤 컨테이너가 남았다"
    for name in record.declared:
        assert not manager.launcher.issuer.known(record.deployment_id, name)


@pytest.mark.parametrize("commit", [False, True], ids=["not-written", "written-then-failed"])
async def test_a_failed_ready_write_rolls_back_like_a_failed_start(
    workspace, docker, healthy, commit
):
    """READY 쓰기의 저장소 오류도 기동 중 실패처럼 되감는다 (#1010) — STARTING · READY 로 남지 않고,
    올라가는 것은 원래의 저장소 오류다. 쓴 뒤에 실패했어도 되감기의 FAILED 가 덮는다."""
    store = RefusingStore(DeploymentStatus.READY, commit=commit)
    manager = _manager_on(workspace, docker, store)

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    (refused,) = store.errors
    assert caught.value is refused
    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, True)
    assert isinstance(caught.value.__cause__, OSError)
    (record,) = store.list()
    assert record.status == DeploymentStatus.FAILED
    assert record.error == str(refused)
    assert not manager.in_use("graph", TWO)
    _assert_rolled_back(manager, docker)


async def test_a_transient_failed_write_is_retried_and_the_record_ends_failed(
    workspace, docker, healthy, monkeypatch
):
    """되감기의 FAILED 쓰기가 일시 오류로 한 번 실패해도 다시 시도해 FAILED 로 끝난다 (#1023)."""

    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    monkeypatch.setattr(ControlClient, "health", sick)
    store = RefusingStore(DeploymentStatus.FAILED, times=1)
    manager = _manager_on(workspace, docker, store)
    manager.ready_timeout_s = 0.0

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert len(store.errors) == 1
    assert caught.value not in store.errors
    assert store.list()[0].status == DeploymentStatus.FAILED
    assert not manager.in_use("graph", TWO)
    _assert_rolled_back(manager, docker)


async def test_a_failed_write_that_never_succeeds_raises_the_original_failure_and_logs_error(
    workspace, docker, healthy, monkeypatch
):
    """FAILED 쓰기가 끝내 실패하면 호출자가 받는 것은 원래 배포 실패다 — 쓰기 오류가 아니다 (#1023).
    컨테이너 · 포트 · 신원은 정리되고 ERROR 가 남으며, 남은 READY 는 재부착이 LOST 로 닫는다."""
    ready_store = RefusingStore(DeploymentStatus.READY, DeploymentStatus.FAILED, commit=True)
    on_ready = _manager_on(workspace, docker, ready_store)

    with structlog.testing.capture_logs() as logs, pytest.raises(AaestroError) as from_ready:
        await on_ready.deploy(TWO)

    ready_write, *failed_writes = ready_store.errors
    assert from_ready.value is ready_write
    assert len(failed_writes) == 3, "재시도 횟수"
    assert [e for e in logs if e["event"] == "deployment record not settled after rollback"] != []
    (stuck,) = ready_store.list()
    assert stuck.status == DeploymentStatus.READY
    _assert_rolled_back(on_ready, docker)

    second = _manager_on(workspace, docker, ready_store)
    ready_store.refused = set()
    touched = await second.reattach()
    assert [r.status for r in touched] == [DeploymentStatus.LOST]
    assert ready_store.list()[0].status == DeploymentStatus.LOST

    # 기동 중 실패의 되감기에서 FAILED 쓰기가 끝내 실패하면 원래 실패 (health 시간 초과) 가 올라온다
    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    monkeypatch.setattr(ControlClient, "health", sick)
    start_store = RefusingStore(DeploymentStatus.FAILED)
    on_start = _manager_on(workspace, docker, start_store)
    on_start.ready_timeout_s = 0.0

    with pytest.raises(AaestroError) as from_start:
        await on_start.deploy(TWO)

    assert from_start.value not in start_store.errors
    assert from_start.value.code == ErrorCode.RT_002
    assert start_store.list()[0].status == DeploymentStatus.STARTING
    assert on_start.in_use("graph", TWO)
    _assert_rolled_back(on_start, docker)


async def test_a_store_raising_a_non_aaestro_error_still_ends_in_the_original_failure(
    workspace, docker, healthy, monkeypatch
):
    """`AaestroError` 가 아닌 저장소 예외에도 호출자는 원래 기동 실패를 받는다 (#1023)."""

    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    monkeypatch.setattr(ControlClient, "health", sick)
    store = RefusingStore(DeploymentStatus.FAILED, raises=OSError)
    manager = _manager_on(workspace, docker, store)
    manager.ready_timeout_s = 0.0

    with structlog.testing.capture_logs() as logs, pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.RT_002
    [unsettled] = [e for e in logs if e["event"] == "deployment record not settled after rollback"]
    assert unsettled["exception_type"] == "OSError"
    assert "store down" not in str(logs)
    _assert_rolled_back(manager, docker)


async def test_a_transient_lost_write_is_retried_and_keeps_the_name_rows(workspace, healthy):
    """남은 레플리카의 `lost` 쓰기도 일시 오류면 다시 시도하고 이름 표 행은 남는다 (#1023)."""
    wired_workspace(workspace)
    docker = TrackingDocker(start_error=RuntimeError("daemon hiccup"), remove_failures=1)
    store = RefusingStore(DeploymentStatus.LOST, times=1)
    manager = wired_manager(workspace, docker, store)

    with pytest.raises(AaestroError):
        await manager.deploy(WIRED)

    assert len(store.errors) == 1
    [record] = store.list()
    assert record.status == DeploymentStatus.LOST
    assert store.names_of(record.deployment_id), "남은 컨테이너의 이름 표 행을 지웠다"


async def test_a_failed_write_committed_before_the_error_is_not_clobbered_by_the_retry(
    workspace, docker, healthy, monkeypatch
):
    """`failed` 가 쓰인 뒤 오류로 보고돼도 재시도가 기록을 덮지 않고 이름 표는 정리된다 (#1023)."""

    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    monkeypatch.setattr(ControlClient, "health", sick)
    store = RefusingStore(DeploymentStatus.FAILED, commit_failed=True, times=1)
    manager = _manager_on(workspace, docker, store)
    manager.ready_timeout_s = 0.0

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.RT_002
    assert len(store.errors) == 1
    [record] = store.list()
    assert record.status == DeploymentStatus.FAILED
    assert store.names_of(record.deployment_id) == []
    _assert_rolled_back(manager, docker)


# --- 해체 / in_use ---------------------------------------------------------------


async def test_teardown_stops_every_agent_and_keeps_the_record(manager, docker):
    record = await manager.deploy(TWO)

    stopped = await manager.teardown(record.deployment_id)

    assert stopped.status == DeploymentStatus.STOPPED
    assert running(docker) == []
    assert manager.get(record.deployment_id).status == DeploymentStatus.STOPPED


class UnreadableNames(RefusingStore):
    """``broken`` 인 동안 이름 표 조회가 매번 저장소 오류로 실패한다 (#1300)."""

    broken = False

    def names_of(self, deployment_id: str):
        if self.broken:
            raise AaestroError(ErrorCategory.STORAGE, ErrorCode.STOR_003, "names locked")
        return super().names_of(deployment_id)


@pytest.mark.parametrize("status", [DeploymentStatus.READY, DeploymentStatus.STARTING])
async def test_a_teardown_that_cannot_read_the_name_table_leaves_the_record_lost(
    workspace, docker, healthy, status
):
    """끝의 확인이 실패해도 기록은 `lost` 다 — 컨테이너 없는 `ready` · `starting` 이 남지 않는다."""
    store = UnreadableNames()
    manager = _manager_on(workspace, docker, store)
    record = await manager.deploy(TWO)
    if status == DeploymentStatus.STARTING:
        # 기동이 끊겨 남은 기록 — 레플리카 기록이 없다
        store.upsert(dataclasses.replace(record, status=status, agents=()))
    store.broken = True

    with pytest.raises(AaestroError) as caught:
        await manager.teardown(record.deployment_id)

    assert (caught.value.code, caught.value.message) == (ErrorCode.STOR_003, "names locked")
    assert running(docker) == []
    assert store.get(record.deployment_id).status == DeploymentStatus.LOST

    store.broken = False
    stopped = await manager.teardown(record.deployment_id)
    assert stopped.status == DeploymentStatus.STOPPED
    assert store.names_of(record.deployment_id) == []


async def test_a_teardown_whose_final_check_alone_fails_says_it_could_not_list(
    manager, docker, monkeypatch
):
    """남은 이름을 하나도 모르는 확인 실패도 `stopped` · `ready` 가 아니라 `lost` 다 (#1300)."""
    record = await manager.deploy(TWO)

    async def unread(deployment_id: str, names: object) -> list[str]:
        raise AaestroError(ErrorCategory.STORAGE, ErrorCode.STOR_003, "names locked")

    with monkeypatch.context() as patched:
        patched.setattr(manager, "_left_behind", unread)
        with pytest.raises(AaestroError, match="names locked"):
            await manager.teardown(record.deployment_id)

    left = manager.get(record.deployment_id)
    assert (left.status, left.error) == (
        DeploymentStatus.LOST,
        "deployment containers could not be listed",
    )
    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED


async def test_a_failed_lost_write_does_not_hide_why_the_teardown_failed(
    workspace, docker, healthy
):
    """`lost` 쓰기까지 실패해도 올라가는 것은 원래의 조회 오류다 (#1300)."""
    store = UnreadableNames(DeploymentStatus.LOST)
    manager = _manager_on(workspace, docker, store)
    record = await manager.deploy(TWO)
    store.broken = True

    with structlog.testing.capture_logs() as logs, pytest.raises(AaestroError) as caught:
        await manager.teardown(record.deployment_id)

    assert caught.value.message == "names locked"
    [unmarked] = [e for e in logs if e["event"] == "deployment not marked lost"]
    assert unmarked["error_code"] == ErrorCode.STOR_003


async def test_a_rollback_that_cannot_read_the_name_table_ends_lost_with_the_original_failure(
    workspace, docker, healthy, monkeypatch
):
    """되감기의 확인이 실패해도 `starting` 이 남지 않고 호출자는 원래 기동 실패를 받는다 (#1300)."""
    store = UnreadableNames()

    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    monkeypatch.setattr(ControlClient, "health", sick)
    manager = _manager_on(workspace, docker, store)
    manager.ready_timeout_s = 0.0

    rollback = manager._rollback  # noqa: SLF001

    async def broken_rollback(launched) -> None:
        store.broken = True
        await rollback(launched)

    monkeypatch.setattr(manager, "_rollback", broken_rollback)
    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.RT_002
    (record,) = store.list()
    assert record.status == DeploymentStatus.LOST
    assert running(docker) == []

    store.broken = False
    stopped = await manager.teardown(record.deployment_id)
    assert stopped.status == DeploymentStatus.STOPPED


async def test_a_rollback_whose_final_check_alone_fails_ends_lost(
    manager, docker, healthy, monkeypatch
):
    """남은 이름을 하나도 모르는 확인 실패도 `failed` 가 아니라 `lost` 다 (#1300)."""

    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    async def unread(deployment_id: str, names: object) -> list[str]:
        raise AaestroError(ErrorCategory.STORAGE, ErrorCode.STOR_003, "names locked")

    monkeypatch.setattr(ControlClient, "health", sick)
    monkeypatch.setattr(manager, "_left_behind", unread)
    manager.ready_timeout_s = 0.0

    with structlog.testing.capture_logs() as logs, pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.RT_002
    (record,) = manager.store.list()
    assert record.status == DeploymentStatus.LOST
    assert (record.error or "").startswith("deployment containers could not be listed (deploy")
    [unchecked] = [e for e in logs if e["event"] == "rollback leftovers could not be checked"]
    assert (unchecked["log_level"], unchecked["error_code"]) == ("warning", ErrorCode.STOR_003)


IDENTITIES_LOCKED = AaestroError(ErrorCategory.STORAGE, ErrorCode.STOR_003, "identities locked")


def _refuse_revocation(
    patched: pytest.MonkeyPatch, registry: AccessRegistry, error: Exception = IDENTITIES_LOCKED
) -> None:
    def locked(deployment_id: str, now: object) -> int:
        raise error

    patched.setattr(registry.store, "revoke_identities", locked)


@pytest.mark.parametrize(
    "error", [IDENTITIES_LOCKED, RuntimeError("identities locked")], ids=["typed", "untyped"]
)
async def test_a_teardown_that_cannot_revoke_identities_ends_lost_until_they_are_revoked(
    manager, docker, monkeypatch, error
):
    """신원이 살아 있을 수 있으면 `stopped` 로 닫지 않는다 — 다음 해체가 다시 회수한다 (#1300)."""
    registry = with_access(manager)
    record = await manager.deploy(TWO)
    credential = record.agents[0].access_credential

    with monkeypatch.context() as patched, structlog.testing.capture_logs() as logs:
        _refuse_revocation(patched, registry, error)
        with pytest.raises(type(error), match="identities locked"):
            await manager.teardown(record.deployment_id)

    assert running(docker) == []
    left = manager.get(record.deployment_id)
    assert (left.status, left.error) == (DeploymentStatus.LOST, "agent identities not revoked")
    assert "deployment identities not revoked" in [e["event"] for e in logs]
    assert registry.identify(credential)

    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED
    with pytest.raises(AaestroError):
        registry.identify(credential)


async def test_a_rollback_that_cannot_revoke_identities_ends_lost_with_the_original_failure(
    manager, docker, healthy, monkeypatch
):
    """회수 실패가 원래 기동 실패를 가리지 않고, 다음 해체가 다시 회수한다 (#1300)."""

    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    registry = with_access(manager)
    monkeypatch.setattr(ControlClient, "health", sick)
    manager.ready_timeout_s = 0.0

    with monkeypatch.context() as patched:
        _refuse_revocation(patched, registry)
        with pytest.raises(AaestroError) as caught:
            await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.RT_002
    (record,) = manager.store.list()
    assert record.status == DeploymentStatus.LOST
    assert (record.error or "").startswith("agent identities not revoked (deploy failed: ")
    assert running(docker) == []
    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED


async def test_a_failed_revocation_does_not_replace_the_cancel_of_a_teardown(manager, monkeypatch):
    """정지 도중 끊긴 해체의 취소를 `finally` 의 회수 실패가 덮지 않는다 (#1300)."""
    registry = with_access(manager)
    record = await manager.deploy(TWO)

    async def canceled(name: str, *, deployment: str) -> None:
        raise asyncio.CancelledError

    with monkeypatch.context() as patched:
        _refuse_revocation(patched, registry)
        patched.setattr(manager.launcher, "stop", canceled)
        with pytest.raises(asyncio.CancelledError):
            await manager._stop(record, record.declared)  # noqa: SLF001
    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED


async def test_a_teardown_with_several_failures_raises_the_first_and_records_both_reasons(
    workspace, docker, healthy, monkeypatch
):
    """회수와 이름 표 조회가 함께 실패하면 먼저 난 회수 오류가 올라가고 사유에는 둘 다 남는다."""
    store = UnreadableNames()
    manager = _manager_on(workspace, docker, store)
    registry = with_access(manager)
    record = await manager.deploy(TWO)
    store.broken = True
    _refuse_revocation(monkeypatch, registry)

    with pytest.raises(AaestroError, match="identities locked"):
        await manager.teardown(record.deployment_id)

    left = store.get(record.deployment_id)
    assert left.status == DeploymentStatus.LOST
    assert left.error == (
        f"agent containers not removed: {', '.join(record.declared)}; agent identities not revoked"
    )


async def test_a_rollback_with_several_failures_records_both_reasons(
    manager, docker, healthy, monkeypatch
):
    """되감기의 사유에도 확인 실패와 회수 실패가 함께 남는다 (#1300)."""

    async def sick(self: ControlClient) -> HealthStatus:
        return HealthStatus(status=HealthState.UNHEALTHY)

    async def unread(deployment_id: str, names: object) -> list[str]:
        raise AaestroError(ErrorCategory.STORAGE, ErrorCode.STOR_003, "names locked")

    _refuse_revocation(monkeypatch, with_access(manager))
    monkeypatch.setattr(ControlClient, "health", sick)
    monkeypatch.setattr(manager, "_left_behind", unread)
    manager.ready_timeout_s = 0.0

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.RT_002
    (record,) = manager.store.list()
    assert (record.error or "").startswith(
        "deployment containers could not be listed; agent identities not revoked (deploy failed: "
    )


async def test_a_transient_lost_write_of_a_teardown_is_retried(workspace, docker, healthy):
    """해체의 `lost` 쓰기도 되감기처럼 일시 저장소 오류에 다시 시도한다 (#1300)."""
    store = UnreadableNames(DeploymentStatus.LOST, times=2)
    manager = _manager_on(workspace, docker, store)
    record = await manager.deploy(TWO)
    store.broken = True

    with pytest.raises(AaestroError, match="names locked"):
        await manager.teardown(record.deployment_id)

    assert len(store.errors) == 2
    assert store.get(record.deployment_id).status == DeploymentStatus.LOST


async def test_a_failed_lost_write_alone_is_raised_and_never_ends_stopped(
    workspace, docker, healthy, monkeypatch
):
    """앞선 실패 없이 남은 것만 있으면 `lost` 쓰기 오류가 올라간다 — `stopped` 로 닫지 않는다."""
    store = RefusingStore(DeploymentStatus.LOST)
    manager = _manager_on(workspace, docker, store)
    record = await manager.deploy(TWO)

    async def left(agent: str, deployment_id: str) -> bool:
        return True

    monkeypatch.setattr(manager, "_stop_sidecars", left)
    with pytest.raises(AaestroError) as caught:
        await manager.teardown(record.deployment_id)

    assert caught.value is store.errors[-1]
    assert store.get(record.deployment_id).status == DeploymentStatus.READY


class UnlistableStore(RefusingStore):
    """``broken`` 인 동안 배포 목록 조회가 저장소 오류로 실패한다 (#1310)."""

    broken = False

    def list(self):
        if self.broken:
            raise AaestroError(ErrorCategory.STORAGE, ErrorCode.STOR_003, "deployments locked")
        return super().list()


async def test_a_teardown_that_cannot_tell_who_owns_an_unlabeled_container_ends_lost(
    workspace, docker, healthy
):
    """소유를 가르지 못한 컨테이너는 남기되 신원 회수와 `lost` 쓰기는 건너뛰지 않는다 (#1310)."""
    store = UnlistableStore()
    first = _manager_on(workspace, docker, store)
    registry = with_access(first)
    record = await first.deploy(TWO)
    credentials = [a.access_credential for a in record.agents]
    for created in docker.created:
        created["labels"].pop(DEPLOYMENT_LABEL, None)
    alive = running(docker)
    # 재시작한 control plane — launcher 가 컨테이너를 모르므로 라벨로 찾는다
    manager = _manager_on(workspace, docker, store)
    manager.access = registry
    store.broken = True

    with structlog.testing.capture_logs() as logs:
        left = await manager.teardown(record.deployment_id)

    assert left.status == store.get(record.deployment_id).status == DeploymentStatus.LOST
    assert left.error == f"agent containers not removed: {', '.join(record.declared)}"
    assert running(docker) == alive
    for credential in credentials:
        with pytest.raises(AaestroError):
            registry.identify(credential)
    unchecked = [e for e in logs if e["event"].startswith("container owner could not be checked")]
    assert {e["agent"] for e in unchecked} == set(record.declared)
    assert {e["error_code"] for e in unchecked} == {ErrorCode.STOR_003}

    store.broken = False
    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED
    assert running(docker) == []


async def test_a_transient_stopped_write_of_a_teardown_is_retried(workspace, docker, healthy):
    """해체의 `stopped` 쓰기도 `lost` 처럼 일시 저장소 오류에 다시 시도한다 (#1310)."""
    store = RefusingStore(DeploymentStatus.STOPPED, times=1)
    manager = _manager_on(workspace, docker, store)
    record = await manager.deploy(TWO)

    stopped = await manager.teardown(record.deployment_id)

    assert len(store.errors) == 1
    assert stopped.status == store.get(record.deployment_id).status == DeploymentStatus.STOPPED
    assert store.names_of(record.deployment_id) == []


@pytest.mark.parametrize(("retryable", "attempts"), [(True, 3), (False, 1)])
async def test_a_stopped_write_that_keeps_failing_is_raised_and_the_next_teardown_ends_it(
    workspace, docker, healthy, monkeypatch, retryable, attempts
):
    """일시 오류만 3회까지 시도하고, 끝내 실패하면 기록은 이전 상태로 남는다 (#1310)."""
    store = InMemoryDeploymentStore()
    manager = _manager_on(workspace, docker, store)
    record = await manager.deploy(TWO)
    refused: list[DeploymentStatus] = []

    def refuse(written: DeploymentRecord) -> None:
        refused.append(written.status)
        raise AaestroError(
            ErrorCategory.STORAGE, ErrorCode.STOR_003, "store down", retryable=retryable
        )

    with monkeypatch.context() as patched:
        patched.setattr(store, "upsert", refuse)
        with pytest.raises(AaestroError, match="store down"):
            await manager.teardown(record.deployment_id)

    assert refused == [DeploymentStatus.STOPPED] * attempts
    assert store.get(record.deployment_id).status == DeploymentStatus.READY
    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED


class UnrefreshableStore(InMemoryDeploymentStore):
    """READY 위에 READY 를 쓰는 기록 맞춤을 ``times`` 번 저장소 오류로 거절한다 (#1317)."""

    def __init__(self, times: int, *, retryable: bool = True) -> None:
        super().__init__()
        self.times, self.retryable, self.refused = times, retryable, 0

    def replace(self, seen: DeploymentRecord, record: DeploymentRecord) -> bool:
        if seen.status == record.status == DeploymentStatus.READY and self.refused < self.times:
            self.refused += 1
            raise AaestroError(
                ErrorCategory.STORAGE, ErrorCode.STOR_003, "store down", retryable=self.retryable
            )
        return super().replace(seen, record)


def _move_control_port(manager: DeploymentManager) -> None:
    """재시작이 control 포트를 바꾼 것과 같다 — 다음 조회가 기록을 맞춰 쓴다."""
    key, old = next(iter(manager.launcher.launched.items()))
    manager.launcher.launched[key] = dataclasses.replace(
        old, handle=dataclasses.replace(old.handle, control_port=old.handle.control_port + 1)
    )


NOT_REFRESHED = "deployment record not refreshed; teardown continues"


@pytest.mark.parametrize(
    ("times", "retryable", "attempts", "warned"),
    [(99, True, 3, True), (99, False, 1, True), (1, True, 1, False)],
    ids=["exhausted", "permanent", "recovers"],
)
async def test_a_refused_record_refresh_does_not_stop_a_teardown(
    workspace, docker, healthy, times, retryable, attempts, warned
):
    """기록 맞춤 쓰기가 실패해도 신원을 회수하고 컨테이너를 지워 `stopped` 로 끝난다 (#1317)."""
    store = UnrefreshableStore(times, retryable=retryable)
    manager = _manager_on(workspace, docker, store)
    registry = with_access(manager)
    record = await manager.deploy(TWO)
    _move_control_port(manager)
    waited: list[float] = []

    async def sleep(delay: float) -> None:
        waited.append(delay)

    manager.sleep = sleep
    with structlog.testing.capture_logs() as logs:
        stopped = await manager.teardown(record.deployment_id)

    assert store.refused == attempts
    # 대기는 주입된 sleep 이다 — 마지막 실패 뒤와 재시도 불가 오류에는 기다리지 않는다
    retries = [1, 2] if attempts == 3 else [1] if retryable else []
    assert len(waited) == len(retries)
    for delay, attempt in zip(waited, retries, strict=True):
        full = UNWIND_WRITE_RETRY.delay_for(attempt)
        assert full * (1 - JITTER_RATIO) <= delay <= full
    assert stopped.status == store.get(record.deployment_id).status == DeploymentStatus.STOPPED
    assert [a.control_port for a in stopped.agents] != [a.control_port for a in record.agents]
    assert running(docker) == []
    assert store.names_of(record.deployment_id) == []
    for agent in record.agents:
        with pytest.raises(AaestroError):
            registry.identify(agent.access_credential)
    skipped = [e for e in logs if e["event"] == NOT_REFRESHED]
    assert [(e["log_level"], e["error_code"], e["deployment_id"]) for e in skipped] == (
        [("warning", ErrorCode.STOR_003, record.deployment_id)] if warned else []
    )


async def test_a_teardown_reads_the_record_again_after_giving_up_the_refresh(
    workspace, docker, healthy, monkeypatch
):
    """재시도하는 사이 다른 control plane 이 적은 `lost` 와 남은 이름을 이어받는다 (#1317)."""
    store = InMemoryDeploymentStore()
    manager = _manager_on(workspace, docker, store)
    record = await manager.deploy(TWO)
    _move_control_port(manager)
    lost = dataclasses.replace(
        record,
        status=DeploymentStatus.LOST,
        declared=(*record.declared, GAMMA),
        error=f"agent containers not removed: {GAMMA}",
        updated_at="2099-01-01T00:00:00+00:00",
    )

    def refuse(seen: DeploymentRecord, written: DeploymentRecord) -> bool:
        store.upsert(lost)
        raise AaestroError(ErrorCategory.STORAGE, ErrorCode.STOR_003, "store down", retryable=True)

    asked: list[str] = []
    stop_sidecars = manager._stop_sidecars

    async def stop_and_note(agent: str, deployment_id: str) -> bool:
        asked.append(agent)
        # 그 에이전트의 사이드카가 아직 지워지지 않는다
        return await stop_sidecars(agent, deployment_id) or agent == GAMMA

    monkeypatch.setattr(store, "replace", refuse)
    monkeypatch.setattr(manager, "_stop_sidecars", stop_and_note)

    left = await manager.teardown(record.deployment_id)

    assert GAMMA in asked
    assert left.status == store.get(record.deployment_id).status == DeploymentStatus.LOST
    assert GAMMA in store.get(record.deployment_id).declared
    assert store.names_of(record.deployment_id) != []


async def test_a_teardown_goes_on_with_the_first_read_when_the_record_cannot_be_read_again(
    workspace, docker, healthy, monkeypatch
):
    """맞춤 쓰기를 포기한 뒤의 다시 읽기까지 실패해도 해체는 끝까지 간다 (#1317)."""
    store = UnrefreshableStore(99)
    manager = _manager_on(workspace, docker, store)
    registry = with_access(manager)
    record = await manager.deploy(TWO)
    _move_control_port(manager)
    real_get, failed = store.get, []

    def get(deployment_id: str) -> DeploymentRecord | None:
        if store.refused == 3 and not failed:
            failed.append(deployment_id)
            raise AaestroError(ErrorCategory.STORAGE, ErrorCode.STOR_003, "store down")
        return real_get(deployment_id)

    monkeypatch.setattr(store, "get", get)
    with structlog.testing.capture_logs() as logs:
        stopped = await manager.teardown(record.deployment_id)

    unread = [e for e in logs if e["event"].startswith("deployment record not read again")]
    assert [(e["log_level"], e["error_code"]) for e in unread] == [("warning", ErrorCode.STOR_003)]
    assert failed == [record.deployment_id]
    assert stopped.status == store.get(record.deployment_id).status == DeploymentStatus.STOPPED
    assert running(docker) == []
    for agent in record.agents:
        with pytest.raises(AaestroError):
            registry.identify(agent.access_credential)


async def test_a_refused_record_refresh_still_fails_a_plain_lookup(workspace, docker, healthy):
    """해체가 아닌 조회는 재시도 없이 저장소 오류를 그대로 올린다 (#1317)."""
    store = UnrefreshableStore(99)
    manager = _manager_on(workspace, docker, store)
    record = await manager.deploy(TWO)
    _move_control_port(manager)

    with pytest.raises(AaestroError, match="store down"):
        await manager.fetch(record.deployment_id)
    with pytest.raises(AaestroError, match="store down"):
        await manager.fetch_all()

    assert store.refused == 2
    await manager.launcher.stop_all()


async def test_shutdown_lets_a_teardown_in_flight_finish_before_the_lifespan_ends(
    manager, monkeypatch
):
    """#485 — 진입점의 uvicorn 설정은 요청을 끝까지 기다린 뒤 lifespan 을 닫는다.

    해체를 붙잡은 DELETE 가 도는 중에 종료를 시작하고, 게이트는 uvicorn 이 요청을 기다리기
    시작한 뒤에야 연다 — 종료가 요청을 끊는 설정이면 lifespan 이 READY 를 본다.
    """
    app = create_app(InMemoryRunStore(), deployments=manager)
    entered, gate = asyncio.Event(), asyncio.Event()
    at_lifespan_end: list[str] = []
    original_stop, original_lifespan = manager.launcher.stop, app.router.lifespan_context

    async def gated_stop(name: str, *, deployment: str) -> None:
        entered.set()
        await gate.wait()
        await original_stop(name, deployment=deployment)

    @asynccontextmanager
    async def observed(app_: object) -> AsyncIterator[None]:
        async with original_lifespan(app_):
            yield
        at_lifespan_end.extend(r.status for r in manager.deployments())

    monkeypatch.setattr(manager.launcher, "stop", gated_stop)
    app.router.lifespan_context = observed
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, **server_options("127.0.0.1", 0)))
    waiting = server._wait_tasks_to_complete  # noqa: SLF001

    async def open_gate_then_wait() -> None:
        gate.set()
        await waiting()

    server._wait_tasks_to_complete = open_gate_then_wait  # type: ignore[method-assign]  # noqa: SLF001
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        await until(lambda: server.started)
        record = await manager.deploy(TWO)
        port = sock.getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            delete = asyncio.create_task(client.delete(f"/v1/deployments/{record.deployment_id}"))
            await asyncio.wait_for(entered.wait(), timeout=10)
            server.should_exit = True
            await serving
            response = await delete
    finally:
        gate.set()
        server.should_exit = True
        await serving

    assert at_lifespan_end == [DeploymentStatus.STOPPED]
    assert response.status_code == 200


async def test_teardown_of_an_unknown_deployment_is_not_found(manager):
    with pytest.raises(AaestroError) as excinfo:
        await manager.teardown("dep-nope")

    assert excinfo.value.code == ErrorCode.NF_001


async def test_in_use_follows_the_deployment(manager):
    assert not manager.in_use("agent", ALPHA)
    record = await manager.deploy(TWO)

    assert manager.in_use("agent", ALPHA) and manager.in_use("graph", TWO)
    assert not manager.in_use("agent", GAMMA)

    await manager.teardown(record.deployment_id)
    assert not manager.in_use("agent", ALPHA)


async def test_authoring_refuses_to_touch_a_deployed_agent(manager, workspace):
    """#242 의 in_use 훅이 실제로 이것으로 채워진다."""
    await manager.deploy(TWO)
    author = Author(catalog=Catalog.under(workspace), in_use=manager.in_use)

    with pytest.raises(AaestroError) as excinfo:
        author.delete_graph(TWO)

    assert "deployed" in excinfo.value.message
    await manager.launcher.stop_all()


# --- 재시작 --------------------------------------------------------------------------


async def test_a_restarted_control_plane_reattaches_running_containers(workspace, docker, healthy):
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        store=store,
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        launcher=AgentLauncher(
            engine=DockerEngine(client=docker), health_interval_s=10.0, health_sleep=Tick()
        ),
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )
    record = await first.deploy(TWO)
    assert record.status == DeploymentStatus.READY

    # 재시작 — 같은 저장소, 같은 Docker, 새 launcher
    second = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        store=store,
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        launcher=AgentLauncher(
            engine=DockerEngine(client=docker), health_interval_s=10.0, health_sleep=Tick()
        ),
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )
    touched = await second.reattach()

    assert [r.status for r in touched] == [DeploymentStatus.READY]
    assert launched_names(second.launcher) == sorted([(ALPHA, 0), (BETA, 0)])
    adopted = second.launcher.launched[launched_key(second.launcher, ALPHA, 0)]
    # 살아 있다고 Ready 는 아니다 — 첫 health 성공이 올린다 (02 Rule 2)
    await until(lambda: adopted.lifecycle.accepts_tasks)
    assert second.launcher.route(ALPHA).agent == ALPHA
    assert second.in_use("agent", ALPHA)
    await second.launcher.stop_all()


async def test_missing_containers_mark_the_deployment_lost(workspace, docker, healthy):
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        store=store,
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        launcher=AgentLauncher(
            engine=DockerEngine(client=docker), health_interval_s=10.0, health_sleep=Tick()
        ),
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )
    record = await first.deploy(TWO)
    docker.remove(record.agents[0].container_id)  # 누가 밖에서 지웠다

    second = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        store=store,
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        launcher=AgentLauncher(
            engine=DockerEngine(client=docker), health_interval_s=10.0, health_sleep=Tick()
        ),
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )
    touched = await second.reattach()

    assert touched[0].status == DeploymentStatus.LOST
    assert ALPHA in (touched[0].error or "")
    # 붙었던 쪽(beta)은 Stopped 로 남는다 — 신원 없는 레플리카를 감시 · 라우팅하지 않지만 컨테이너는
    # 남으니 quota 가 센다 (#659). 선언도 계속 보호한다 (LOST 를 in_use 에서 빼면 덮어쓸 수 있다)
    assert launched_names(second.launcher) == [(BETA, 0)]
    assert (
        second.launcher.launched[launched_key(second.launcher, BETA, 0)].lifecycle.state
        is AgentState.STOPPED
    )
    assert second.in_use("agent", BETA) and second.in_use("agent", ALPHA)
    assert second.in_use("graph", TWO)

    stopped = await second.teardown(record.deployment_id)

    assert stopped.status == DeploymentStatus.STOPPED
    assert second.launcher.launched == {}
    assert not second.in_use("agent", BETA)


# --- 저장소 ----------------------------------------------------------------------


async def test_the_sqlite_store_survives_a_reopen(tmp_path, manager):
    manager.store = SqliteDeploymentStore(path=str(tmp_path / "dep.db"))
    record = await manager.deploy(TWO)

    reopened = SqliteDeploymentStore(path=str(tmp_path / "dep.db"))

    assert reopened.get(record.deployment_id) == record
    assert [r.deployment_id for r in reopened.list()] == [record.deployment_id]
    await manager.launcher.stop_all()


# --- agent_env 는 secret 을 우회하지 못한다 ------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "ANTHROPIC_API_KEY",
        "DB_PASSWORD",
        "MY_SECRET",
        "X_TOKEN",
        # 이름이 비밀처럼 안 보여도 프록시 전용 키는 에이전트 env 에 못 들어간다
        "AAESTRO_EGRESS_DECISION_KEY_JEV",
        "AAESTRO_EGRESS_MODE",
        "AAESTRO_A2A_PEERS",
        "AAESTRO_A2A_PEER_NAMES",
        "AAESTRO_A2A_BUDGETED",
    ],
)
def test_agent_env_refuses_secret_looking_keys(workspace, docker, key):
    catalog = Catalog.under(workspace)
    with pytest.raises(AaestroError) as excinfo:
        DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=InMemoryDeploymentStore(),
            launcher=AgentLauncher(engine=DockerEngine(client=docker)),
            agent_env={key: "x"},
        )
    assert excinfo.value.code == ErrorCode.CFG_002
    # 배선 키는 env_allowlist 도 거절하므로 지우라고만 안내한다 (PR #954 리뷰)
    wiring = key.startswith("AAESTRO_")
    assert ("env_allowlist" in excinfo.value.message) is not wiring


async def test_agent_env_reaches_the_container_alongside_secrets(manager, docker):
    manager.agent_env = {"ANTHROPIC_BASE_URL": "http://fake:8000"}

    await manager.deploy(TWO)

    env = docker.created[0]["environment"]
    assert env["ANTHROPIC_BASE_URL"] == "http://fake:8000"
    assert env["ANTHROPIC_API_KEY"] == "k"
    await manager.launcher.stop_all()


# --- 선언 마운트와 A2A 배선 (#243) -------------------------------------------------


def wired_workspace(workspace: Path) -> None:
    """beta → alpha 를 선언한 그래프. 두 에이전트 모두 A2A 를 켠다."""
    for name in (ALPHA, BETA):
        doc = agent_doc(name)
        doc["spec"]["a2a"] = {"enabled": True}
        write(workspace / "agents" / name / "manifest.yaml", doc)
    graph = graph_doc(WIRED, [ALPHA, BETA])
    graph["spec"]["connections"] = [{"caller": "n1", "callee": "n0"}]
    write(workspace / "graphs" / f"{WIRED}.yaml", graph)


def wired_manager(
    workspace: Path, docker: TrackingDocker, store=None, *, allow_token_mode: bool = True
) -> DeploymentManager:
    """연결이 있는 그래프의 배포 — 레지스트리가 없으면 토큰 모드라 기본으로 허용한다 (#415)."""
    catalog = Catalog.under(workspace)
    return DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=AgentLauncher(
            engine=DockerEngine(client=docker),
            ports=A2APortAllocator(port_range=(9100, 9110)),
            health_interval_s=10.0,
            health_sleep=Tick(),
        ),
        store=store or InMemoryDeploymentStore(),
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        allow_token_mode=allow_token_mode,
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )


def env_of(docker: TrackingDocker, agent: str) -> dict[str, str]:
    for created in docker.created:
        if is_container(created, agent):
            return created["environment"]
    raise AssertionError(f"{agent} was not created")


async def test_the_graph_connections_become_a2a_env_in_the_containers(workspace, docker, healthy):
    """03 Discovery — compose 가 손으로 적던 EDGES/SECRET/PEERS 를 runtime 이 준다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)

    record = await manager.deploy(WIRED)

    alpha, beta = env_of(docker, ALPHA), env_of(docker, BETA)
    assert alpha[A2A_EDGES_ENV] == beta[A2A_EDGES_ENV] == f"{BETA}>{ALPHA}"
    assert alpha[A2A_SECRET_ENV] == beta[A2A_SECRET_ENV] == record.a2a_secret
    assert len(record.a2a_secret) >= 32
    # caller 만 peer 주소를 받는다 — 상대의 컨테이너 이름과 **상대의** A2A 포트
    alpha_port = next(a.a2a_port for a in record.agents if a.name == ALPHA)
    assert (
        beta[A2A_PEERS_ENV]
        == f"{ALPHA}={container_name(record.deployment_id, ALPHA, 0)}:{alpha_port}"
    )
    assert A2A_PEERS_ENV not in alpha
    # 표시 이름이 없으면 표시 이름 env 도 없다 (#1134)
    assert A2A_PEER_NAMES_ENV not in alpha and A2A_PEER_NAMES_ENV not in beta
    await manager.launcher.stop_all()


def name_alpha(workspace: Path, display_name: str) -> None:
    doc = agent_doc(ALPHA)
    doc["metadata"]["display_name"] = display_name
    doc["spec"]["a2a"] = {"enabled": True}
    write(workspace / "agents" / ALPHA / "manifest.yaml", doc)


async def test_a_caller_gets_the_display_names_of_its_peers(workspace, docker, healthy):
    """#1134 — 표시 이름이 있는 peer 만 JSON 으로. 피호출자 (peer 없음) 는 받지 않는다."""
    wired_workspace(workspace)
    name_alpha(workspace, "Alpha Lead")
    manager = wired_manager(workspace, docker)

    await manager.deploy(WIRED)

    assert env_of(docker, BETA)[A2A_PEER_NAMES_ENV] == f'{{"{ALPHA}": "Alpha Lead"}}'
    assert A2A_PEER_NAMES_ENV not in env_of(docker, ALPHA)
    await manager.launcher.stop_all()


async def test_the_restart_args_carry_the_same_peer_display_names(workspace, docker, healthy):
    """#1134 — 재부착 · 재시작은 같은 _provision 을 거쳐 같은 값을 넣는다."""
    wired_workspace(workspace)
    name_alpha(workspace, "Alpha Lead")
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    await first.deploy(WIRED)
    second = wired_manager(workspace, docker, store)
    await second.reattach()

    beta = second.launcher.launched[launched_key(second.launcher, BETA, 0)]
    alpha = second.launcher.launched[launched_key(second.launcher, ALPHA, 0)]
    assert beta.restart_args["secrets"][A2A_PEER_NAMES_ENV] == f'{{"{ALPHA}": "Alpha Lead"}}'
    assert A2A_PEER_NAMES_ENV not in alpha.restart_args["secrets"]
    await second.launcher.stop_all()
    await first.launcher.stop_all()


def test_every_declared_module_kind_is_mounted_by_its_version_directory(manager, workspace):
    """#435 — 선언한 ref 마다 버전 디렉토리 하나. agentd 의 ``modules/<종류>/<이름>/<버전>`` 해석이
    그대로 통하는 자리에 건다 (skillpacks #1025 · decisionsets #992 포함)."""
    from aaestro.core.manifest import AgentManifest

    modules = workspace / "modules"
    write(modules / "skillsets" / "tools" / "0.2.0" / "skillset.yaml", {})
    write(modules / "skillpacks" / "docs" / "1.0.0" / "skillpack.yaml", {})
    write(modules / "memorysets" / "mem" / "0.1.0" / "memoryset.yaml", {})
    write(modules / "decisionsets" / "triage" / "0.1.0" / "decisionset.yaml", {})
    doc = agent_doc(ALPHA)
    doc["spec"]["skillsets"] = [{"ref": "skillsets/tools@0.2.0"}]
    doc["spec"]["skillpacks"] = [{"ref": "skillpacks/docs@1.0.0"}]
    # 같은 memoryset 을 두 별칭으로 붙여도 마운트는 하나다
    doc["spec"]["memory"] = {
        "spaces": [
            {"ref": "memorysets/mem@0.1.0", "as": "a"},
            {"ref": "memorysets/mem@0.1.0", "as": "b"},
        ]
    }
    doc["spec"]["decision"] = {
        "provider": "jev",
        "model": "jev-1",
        "sets": [{"ref": "decisionsets/triage@0.1.0", "as": "triage"}],
    }

    mounts = manager._mounts(AgentManifest.model_validate(doc), "dep-probe")  # noqa: SLF001

    found = {m["mount_path"]: m for m in mounts if m["mount_path"].startswith("/app/modules")}
    assert sorted(found) == [
        "/app/modules/decisionsets/triage/0.1.0",
        "/app/modules/memorysets/mem/0.1.0",
        "/app/modules/promptsets/solo/0.1.0",
        "/app/modules/skillpacks/docs/1.0.0",
        "/app/modules/skillsets/tools/0.2.0",
    ]
    for path, mount in found.items():
        assert mount["name"] == str((modules / path.removeprefix("/app/modules/")).resolve())
        assert mount["read_only"] is True


async def test_undeclared_modules_are_not_mounted(workspace, docker, healthy):
    """#435 — 다른 모듈 · 같은 모듈의 다른 버전 · 다른 종류는 컨테이너에 보이지 않는다."""
    wired_workspace(workspace)
    solo = workspace / "modules" / "promptsets" / "solo"
    declared = yaml.safe_load((solo / "0.1.0" / "promptset.yaml").read_text(encoding="utf-8"))
    for name, version in (("solo", "0.2.0"), ("spare", "0.1.0")):
        root = solo.parent / name / version
        shutil.copytree(solo / "0.1.0", root)
        declared["metadata"] = {"name": name, "version": version}
        write(root / "promptset.yaml", declared)
    manager = wired_manager(workspace, docker)

    await manager.deploy(WIRED)

    volumes = next(c for c in docker.created if is_container(c, ALPHA))["volumes"]
    binds = sorted(v["bind"] for v in volumes.values() if v["bind"].startswith("/app/modules"))
    assert binds == ["/app/modules/promptsets/solo/0.1.0"]
    await manager.launcher.stop_all()


def test_a_link_leaving_the_declared_version_refuses_the_mount(manager, workspace):
    """#435 — 마운트 단위가 버전 디렉토리라 그 밖은 (같은 종류 루트 안이라도) 보이지 않는다 —
    마운트 전에 레지스트리 Containment 와 같은 규칙으로 거절한다."""
    version = workspace / "modules" / "promptsets" / "solo" / "0.1.0"
    write(version.parent / "0.2.0" / "promptset.yaml", {})
    (version / "sibling.j2").symlink_to("../0.2.0/promptset.yaml")

    with pytest.raises(AaestroError) as excinfo:
        manager._mounts(manager.catalog.agent(ALPHA), "dep-probe")  # noqa: SLF001

    assert excinfo.value.code == ErrorCode.MOD_003


async def test_an_unconfigured_skillpacks_root_is_skipped_not_refused(workspace, docker, healthy):
    """skillpacks 루트는 선택이다 — 선언하지 않은 배포가 for_type 의 MOD_001 로 죽지 않는다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    roots = dataclasses.replace(manager.catalog.roots, skillpacks=None)
    object.__setattr__(manager.catalog, "roots", roots)

    await manager.deploy(WIRED)

    volumes = next(c for c in docker.created if is_container(c, ALPHA))["volumes"]
    assert not any(v["bind"].startswith("/app/modules/skillpacks") for v in volumes.values())
    await manager.launcher.stop_all()


async def test_the_restart_args_mount_the_same_module_versions(workspace, docker, healthy):
    """#435 — 재부착 · 재시작은 같은 _provision 을 거쳐 같은 버전 디렉토리를 건다."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    await first.deploy(WIRED)
    second = wired_manager(workspace, docker, store)
    await second.reattach()

    alpha = second.launcher.launched[launched_key(second.launcher, ALPHA, 0)]
    binds = [m["mount_path"] for m in alpha.restart_args["mounts"]]
    assert [b for b in binds if b.startswith("/app/modules")] == [
        "/app/modules/promptsets/solo/0.1.0"
    ]
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_deploy_validates_off_the_event_loop_thread(workspace, docker, healthy, monkeypatch):
    """선언 잠금 안의 검증이 모듈을 훑는다 — 루프 밖에서 돌고 취소돼도 끝까지 기다린다."""
    import threading

    seen: list[int] = []
    original = Author.validate

    def recording(self, *args, **kwargs):
        seen.append(threading.get_ident())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Author, "validate", recording)
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)

    await manager.deploy(WIRED)

    assert seen and threading.get_ident() not in seen
    await manager.launcher.stop_all()


async def test_deploy_validation_runs_even_when_the_default_executor_is_saturated(
    workspace, docker, healthy, monkeypatch
):
    """기본 executor 의 worker 가 다 막혀도 선언 잠금 안의 검증은 배포 전용 스레드에서 돈다."""
    import concurrent.futures
    import threading

    loop = asyncio.get_running_loop()
    release = threading.Event()
    validated = asyncio.Event()
    original = Author.validate

    def recording(self, *args, **kwargs):
        report = original(self, *args, **kwargs)
        loop.call_soon_threadsafe(validated.set)
        release.set()  # 검증이 끝나야 기본 executor 를 푼다 — 뒤의 단계는 그것을 쓴다
        return report

    monkeypatch.setattr(Author, "validate", recording)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(pool)
    blocker = loop.run_in_executor(pool, release.wait)  # 유일한 worker 를 쥔다
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    deploying = asyncio.create_task(manager.deploy(WIRED))
    try:
        # 상한은 실패 감지용이다 — 통과 경로는 기다리지 않는다
        await asyncio.wait_for(validated.wait(), timeout=5)
    finally:
        release.set()
        await blocker
        await deploying
        await manager.launcher.stop_all()
        pool.shutdown(wait=True)


async def test_declarations_are_mounted_read_only_into_the_base_image(workspace, docker, healthy):
    """02 Rule 2 — declarative agent 는 이미지를 굽지 않으므로 runtime 이 선언을 싣는다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)

    await manager.deploy(WIRED)

    volumes = next(c for c in docker.created if is_container(c, ALPHA))["volumes"]
    declaration = str((workspace / "agents" / ALPHA).resolve())
    promptset = str((workspace / "modules" / "promptsets" / "solo" / "0.1.0").resolve())
    assert volumes[declaration] == {"bind": "/app/declaration", "mode": "ro"}
    assert volumes[promptset] == {"bind": "/app/modules/promptsets/solo/0.1.0", "mode": "ro"}
    # artifact 스코프 볼륨은 선언 마운트가 아니다 — 아래는 선언 마운트만 본다
    declared = {s: v for s, v in volumes.items() if not v["bind"].startswith("/artifacts/")}
    assert all(v["mode"] == "ro" for v in declared.values())
    # 파일 하나를 바인드하지 않는다 — 원자적 교체가 떠 있는 컨테이너에 반영되지 않는다 (#275)
    assert not any(v["bind"].endswith(".yaml") for v in volumes.values())
    created = next(c for c in docker.created if is_container(c, ALPHA))
    assert created["environment"]["AAESTRO_MANIFEST"] == "/app/declaration/manifest.yaml"
    await manager.launcher.stop_all()


async def test_token_mode_without_the_opt_in_is_refused_before_any_container(
    workspace, docker, healthy
):
    """#415 — 공유 키로는 peer 사칭을 막지 못한다. opt-in 없이는 기동 전에 거절한다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker, allow_token_mode=False)

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(WIRED)

    assert caught.value.code == ErrorCode.CFG_001
    assert caught.value.details["setting"] == ALLOW_TOKEN_MODE_ENV
    assert caught.value.details["graph"] == WIRED
    assert docker.created == []
    assert manager.store.list() == []


async def test_an_agent_key_deploys_under_a_28_character_hashed_name(workspace, docker, healthy):
    """#889 — 이름은 해시라 에이전트 키 길이가 DNS 레이블 상한에 닿지 않는다."""
    long_name = LONG_AGENT
    write(workspace / "agents" / long_name / "manifest.yaml", agent_doc(long_name))
    write(workspace / "graphs" / f"{LONG}.yaml", graph_doc(LONG, [long_name]))
    manager = wired_manager(workspace, docker)

    record = await manager.deploy(LONG)

    assert record.status == DeploymentStatus.READY
    name = created_name(docker, long_name)
    assert len(name) == 28
    assert [r.name for r in manager.store.names_of(record.deployment_id)] == [name]
    await manager.launcher.stop_all()


async def test_token_mode_with_the_opt_in_deploys_and_warns(workspace, docker, healthy):
    """opt-in 이 있으면 지금처럼 띄우되, 사칭을 막지 못한다는 WARN 을 남긴다 (#415)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker, allow_token_mode=True)

    with structlog.testing.capture_logs() as logs:
        record = await manager.deploy(WIRED)

    assert record.status == "ready"
    warned = [e for e in logs if e.get("setting") == ALLOW_TOKEN_MODE_ENV]
    assert [e["log_level"] for e in warned] == ["warning"]
    assert warned[0]["graph"] == WIRED
    # agentd 의 기동 검사도 같은 opt-in 을 본다 — 게이트를 지난 배포가 넘겨준다
    assert env_of(docker, ALPHA)[ALLOW_TOKEN_MODE_ENV] == "1"
    await manager.launcher.stop_all()


def test_runtime_a2a_env_names_match_agentd():
    """runtime 이 agentd 를 import 하지 않으므로 상수를 두 벌 둔다 — 드리프트 방지."""
    from aaestro.agentd import a2a_server

    assert (A2A_EDGES_ENV, A2A_SECRET_ENV, A2A_PEERS_ENV, A2A_PEER_NAMES_ENV) == (
        a2a_server.EDGES_ENV,
        a2a_server.SECRET_ENV,
        a2a_server.PEERS_ENV,
        a2a_server.PEER_NAMES_ENV,
    )


async def test_a_failed_deploy_returns_the_preallocated_ports(
    workspace, docker, healthy, monkeypatch
):
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    original = DockerEngine.start

    async def second_fails(self, spec):
        if is_container(spec, BETA):
            raise AaestroError(category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="x")
        return await original(self, spec)

    monkeypatch.setattr(DockerEngine, "start", second_fails)

    with pytest.raises(AaestroError):
        await manager.deploy(WIRED)

    assert manager.launcher.ports is not None
    assert manager.launcher.ports.assigned == {}
    assert running(docker) == []


async def test_an_isolated_control_plane_reattaches_by_network_address(workspace, healthy):
    """내부 네트워크에는 게시 포트가 없다 — 재부착도 네트워크 안 주소로 붙어야 한다 (#280)."""
    docker = TrackingDocker(address="172.30.0.9")
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()

    def manager_on_internal_network() -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=docker, network="agents", internal=True),
                health_interval_s=10.0,
                health_sleep=Tick(),
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = manager_on_internal_network()
    await first.deploy(TWO)
    second = manager_on_internal_network()
    touched = await second.reattach()

    assert [r.status for r in touched] == [DeploymentStatus.READY]
    for launched in second.launcher.launched.values():
        # 핸들만이 아니라 실제로 부르는 클라이언트가 그 주소를 써야 한다
        assert launched.client.base_url == launched.handle.control_url == "http://172.30.0.9:8080"
    await first.launcher.stop_all()
    await second.launcher.stop_all()


@pytest.mark.parametrize(
    ("network_error", "attached"),
    [
        # 프록시를 켜기 전 일반 네트워크로 뜬 배포
        ("not internal", None),
        # 내부 네트워크에 있지만 누가 외부 네트워크를 더 붙인 컨테이너
        (None, ("agents", "bridge")),
    ],
)
async def test_reattach_refuses_containers_that_are_not_isolated(
    workspace, healthy, network_error, attached
):
    """재부착은 기동을 거치지 않는다 — 외부 경로가 남은 컨테이너를 격리된 것으로 붙이면 안 된다."""
    from aaestro.runtime.docker.errors import NetworkIsolationError

    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()
    first = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        store=store,
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        launcher=AgentLauncher(
            engine=DockerEngine(client=first_docker, network="agents"),
            health_interval_s=10.0,
            health_sleep=Tick(),
        ),
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )
    registry = with_access(first)
    record = await first.deploy(TWO)
    await first.launcher.stop_all()

    later = TrackingDocker(
        network_error=(
            NetworkIsolationError("agents", expected=True, actual=False) if network_error else None
        ),
        attached=attached,
    )
    later.created = list(first_docker.created)
    second = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        store=store,
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        launcher=AgentLauncher(
            engine=DockerEngine(client=later, network="agents", internal=True),
            health_interval_s=10.0,
            health_sleep=Tick(),
        ),
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )
    second.access = registry

    touched = await second.reattach()

    assert [(r.status, r.error) for r in touched] == [
        (DeploymentStatus.LOST, f"network isolation mismatch: {ALPHA}")
    ]
    assert second.launcher.launched == {}, "격리되지 않은 컨테이너를 붙였다"
    for agent in record.agents:
        with pytest.raises(AaestroError):
            registry.identify(agent.access_credential)  # 외부 경로가 남은 컨테이너의 신원은 회수


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("Privileged", True),
        # 기록 → 기대값 유도 고리: 기대값에서 pids_limit 이 빠지면 이 케이스가 붙어 버린다
        ("PidsLimit", None),
        # 한도 없는 컨테이너는 quota 가 셀 수 없다 — 0 · int 아님도 무제한이다 (#649)
        ("NanoCpus", None),
        ("Memory", 0),
        ("NanoCpus", True),
        ("SecurityOpt", ["seccomp=unconfined"]),
        # 선언 마운트는 그대로 두고 docker.sock 바인드만 더한다 (#488)
        ("Mounts", [{"Type": "bind", "Source": "/var/run/docker.sock",
                     "Destination": "/var/run/docker.sock", "RW": True}]),
    ],
)  # fmt: skip
async def test_reattach_marks_a_deployment_with_lost_hardening_lost_and_moves_on(
    workspace, healthy, field, value
):
    """경화가 풀린 컨테이너는 붙지 않고 신원이 회수되며, 사유에 필드 이름이 남는다 (#483)."""
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()

    def manager_with(client) -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=client, network="agents", internal=True),
                health_interval_s=10.0,
                health_sleep=Tick(),
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = manager_with(first_docker)
    registry = with_access(first)
    broken = await first.deploy(TWO)
    await first.launcher.stop_all()
    write(workspace / "agents" / GAMMA / "manifest.yaml", agent_doc(GAMMA))
    write(workspace / "graphs" / f"{OTHER}.yaml", graph_doc(OTHER, [GAMMA]))
    # 같은 레지스트리로 띄워야 정상 배포의 신원이 재부착 뒤에도 남는지 볼 수 있다
    healthy_manager = manager_with(first_docker)
    healthy_manager.access = registry
    healthy_record = await healthy_manager.deploy(OTHER)

    class Loosened(TrackingDocker):
        def hardening_of(self, container_id: str) -> dict:
            found = super().hardening_of(container_id)
            if container_id == self.find(created_name(self, ALPHA)):
                found[field] = [*found[field], *value] if field == "Mounts" else value
            return found

    later = Loosened(attached=("agents",))
    later.created = list(first_docker.created)
    second = manager_with(later)
    second.access = registry

    touched = {r.deployment_id: r for r in await second.reattach()}

    assert touched[broken.deployment_id].status == DeploymentStatus.LOST
    assert touched[broken.deployment_id].error == f"container hardening mismatch: {ALPHA} ({field})"
    with pytest.raises(AaestroError):
        registry.identify(broken.agents[0].access_credential)
    assert touched[healthy_record.deployment_id].status == DeploymentStatus.READY
    assert launched_names(second.launcher) == [(GAMMA, 0)]
    for agent in healthy_record.agents:
        # 정상으로 재부착된 배포의 신원은 유지된다 — 회수는 lost 배포에만
        assert registry.identify(agent.access_credential) == agent.name
    await second.launcher.stop_all()


async def test_reattach_lost_after_a_teardown_wrote_stopped_keeps_stopped(workspace, healthy):
    """재부착이 격리 대조를 기다리는 사이 해체가 STOPPED 를 적으면 LOST 로 덮지 않는다 (#995)."""
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()

    def manager_with(client) -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=client, network="agents", internal=True),
                health_interval_s=10.0,
                health_sleep=Tick(),
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = manager_with(first_docker)
    record = await first.deploy(TWO)
    await first.launcher.stop_all()

    class TornDownMeanwhile(TrackingDocker):
        def hardening_of(self, container_id: str) -> dict:
            # 대조가 기다리는 지점에서 다른 해체가 끝난다 — 저장된 기록이 STOPPED 가 된다
            stored = store.get(record.deployment_id)
            store.upsert(dataclasses.replace(stored, status=DeploymentStatus.STOPPED))
            found = super().hardening_of(container_id)
            found["Privileged"] = True  # 대조가 실패해 재부착이 LOST 로 닫으려 한다
            return found

    later = TornDownMeanwhile(attached=("agents",))
    later.created = list(first_docker.created)
    second = manager_with(later)

    with structlog.testing.capture_logs() as logs:
        touched = await second.reattach()

    assert store.get(record.deployment_id).status == DeploymentStatus.STOPPED
    assert [r for r in touched if r.deployment_id == record.deployment_id] == []
    assert not [e for e in logs if e["event"] == "deployment lost"]
    await second.launcher.stop_all()


@pytest.mark.parametrize("refreshed", [True, False])
async def test_reattach_revokes_identities_only_when_it_wrote_lost(workspace, healthy, refreshed):
    """조건부 LOST 가 다른 매니저의 READY 갱신에 지면 신원을 그대로 둔다 — 이기면 회수 (#995)."""
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()

    def manager_with(client) -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=client, network="agents", internal=True),
                health_interval_s=10.0,
                health_sleep=Tick(),
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = manager_with(first_docker)
    registry = with_access(first)
    record = await first.deploy(TWO)
    await first.launcher.stop_all()

    class RefreshedMeanwhile(TrackingDocker):
        def hardening_of(self, container_id: str) -> dict:
            if refreshed:
                # 대조가 기다리는 사이 다른 매니저가 같은 배포를 READY 로 맞춰 적는다 — 실제 갱신
                # (`_refreshed`) 처럼 updated_at 을 새로 찍는다 (저장소의 대조 값, #1015)
                stored = store.get(record.deployment_id)
                store.upsert(
                    dataclasses.replace(
                        stored, error="refreshed elsewhere", updated_at=stored.updated_at + "+1"
                    )
                )
            found = super().hardening_of(container_id)
            found["Privileged"] = True
            return found

    later = RefreshedMeanwhile(attached=("agents",))
    later.created = list(first_docker.created)
    second = manager_with(later)
    second.access = registry

    await second.reattach()

    credential = record.agents[0].access_credential
    if refreshed:
        assert store.get(record.deployment_id).status == DeploymentStatus.READY
        assert registry.identify(credential) == record.agents[0].name
    else:
        assert store.get(record.deployment_id).status == DeploymentStatus.LOST
        with pytest.raises(AaestroError):
            registry.identify(credential)
    await second.launcher.stop_all()


@pytest.mark.parametrize("moment", ["before", "during", "after", "missing"])
async def test_reattach_raced_by_a_teardown_around_sidecars_leaves_nothing_behind(
    workspace, docker, healthy, monkeypatch, moment
):
    """사이드카 재개 직전 · 도중 · 직후에 해체가 끝나면 이 재부착이 세운 것 — 사이드카 · 레플리카 ·
    포트 — 이 남지 않는다. 다음 해체는 STOPPED 를 보고 바로 반환하므로 치울 쪽이 없다 (#995).

    before: 격리 대조 중 (재개 전 확인이 잡는다) / during: 재개 도중 / after: 재개 직후 (둘 다
    레플리카를 실제로 붙인 뒤 확인이 잡아 되돌린다) / missing: 재개 뒤 레플리카 컨테이너까지 지워짐
    (조건부 LOST 가 지고 되돌린다).
    """
    from aaestro.runtime.sidecars import McpSidecars

    wired_workspace(workspace)
    doc = agent_doc(ALPHA)
    doc["spec"]["a2a"] = {"enabled": True}
    doc["spec"]["mcp"] = {
        "servers": [
            {"name": "search", "transport": "streamable-http", "sidecar": {"image": "mcp/s:0.3.0"}}
        ]
    }
    write(workspace / "agents" / ALPHA / "manifest.yaml", doc)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    await first.launcher.stop_all()

    def stopped() -> None:
        stored = store.get(record.deployment_id)
        store.upsert(dataclasses.replace(stored, status=DeploymentStatus.STOPPED))

    class TornDownWhileChecking(TrackingDocker):
        def hardening_of(self, container_id: str) -> dict:
            if moment == "before" and self.find(sidecar_name(record)) is not None:
                self.removed.append(self.find(sidecar_name(record)))  # 해체가 사이드카를 지운다
                stopped()
            return super().hardening_of(container_id)

    later = TornDownWhileChecking()
    later.created = list(docker.created)
    created_before = len(later.created)
    second = wired_manager(workspace, later, store)
    original = McpSidecars.start

    async def racing(self, manifest, agent_env, *, deployment, reuse=False):
        if manifest.name == ALPHA and moment != "before":
            later.removed.append(later.find(sidecar_name(record)))  # 해체가 지운 자리
            if moment == "missing":
                later.removed.append(later.find(created_name(later, ALPHA)))
            elif moment == "during":
                stopped()
        await original(self, manifest, agent_env, deployment=deployment, reuse=reuse)
        if manifest.name == ALPHA and moment in ("after", "missing"):
            stopped()  # 다시 세운 사이드카를 해체는 보지 못했다

    monkeypatch.setattr(McpSidecars, "start", racing)
    replica = later.find(created_name(later, ALPHA))

    touched = await second.reattach()

    assert store.get(record.deployment_id).status == DeploymentStatus.STOPPED
    assert [r for r in touched if r.deployment_id == record.deployment_id] == []
    assert later.find(sidecar_name(record)) is None, "되살린 사이드카가 남았다"
    if moment == "before":
        # 재개 전에 바뀐 기록을 보면 사이드카를 아예 다시 세우지 않는다
        made = [c.get("name") for c in later.created[created_before:]]
        assert sidecar_name(record) not in made
    if moment in ("during", "after"):
        assert replica in later.removed, "붙인 레플리카를 되돌리지 않았다"
    assert store.names_of(record.deployment_id) == [], "이름 표 행이 남았다"
    ports = second.launcher.ports
    assert ports is not None
    assert not [k for k in ports.assigned if k.startswith(record.deployment_id)]
    assert not [k for k in second.launcher.launched if k[0] == record.deployment_id]
    assert not [k for k in second.launcher.sidecars_reserved if k[0] == record.deployment_id]
    await second.launcher.stop_all()


@pytest.mark.parametrize("removal_fails", [False, True])
async def test_undoing_a_reattach_touches_only_the_replicas_it_adopted(
    workspace, docker, healthy, removal_fails
):
    """되돌리기는 이 재부착이 붙인 레플리카만 멈춘다 — 같은 배포 · 에이전트의 다른 레플리카와 그
    포트, 재부착 전부터 쥔 포트는 남고, 제거에 실패한 레플리카는 launcher 가 포트를 쥔 채
    남긴다 (#995)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    manager = wired_manager(workspace, docker, store)
    record = await manager.deploy(WIRED)
    store.upsert(dataclasses.replace(record, status=DeploymentStatus.STOPPED))
    [adopted] = [a for a in record.agents if a.name == ALPHA]
    key = (record.deployment_id, ALPHA)
    # 같은 배포 · 에이전트의 레플리카 하나를 더 띄운다 — 이 재부착이 붙인 것이 아니다
    manifest = manager.launcher.launched[(*key, adopted.replica)].restart_args["manifest"]
    other = await manager.launcher.start(manifest, replica=1, deployment=record.deployment_id)
    ports = manager.launcher.ports
    assert ports is not None
    assert other.a2a_port is not None
    [beta] = [a for a in record.agents if a.name == BETA]
    # 새 프로세스처럼 alpha 포트만 비운다 — 재부착의 예약이 alpha 는 새로 잡고 beta 는 이미 쥐었다
    ports.release(*key, replica=adopted.replica)
    assert await manager._reserve_ports(record) is None  # noqa: SLF001
    docker._remove_failures = 10 if removal_fails else 0  # noqa: SLF001

    await manager._undo_reattach(record, adopted=[adopted], sidecars=False)  # noqa: SLF001

    docker._remove_failures = 0  # noqa: SLF001
    assert (*key, other.replica) in manager.launcher.launched, "다른 레플리카를 멈췄다"
    assert ports.held(*key, replica=other.replica) == other.a2a_port
    assert ports.held(record.deployment_id, BETA) == beta.a2a_port, "이미 쥔 포트를 놓았다"
    if removal_fails:
        assert (*key, adopted.replica) in manager.launcher.launched
        assert ports.held(*key, replica=adopted.replica) == adopted.a2a_port
    else:
        assert (*key, adopted.replica) not in manager.launcher.launched
        assert ports.held(*key, replica=adopted.replica) is None
    await manager.launcher.stop_all()


async def test_undoing_a_reattach_reads_the_record_again_before_dropping_names(
    workspace, docker, healthy, monkeypatch
):
    """멈추는 사이 기록이 종결 상태를 벗어나면 이름 표를 지우지 않는다 — 지우기 직전에 다시 읽는다
    (#995)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    manager = wired_manager(workspace, docker, store)
    record = await manager.deploy(WIRED)
    store.upsert(dataclasses.replace(record, status=DeploymentStatus.STOPPED))
    [adopted] = [a for a in record.agents if a.name == ALPHA]
    names = store.names_of(record.deployment_id)
    assert names
    original = manager.launcher.stop

    async def revived(agent: str, *, deployment: str, replica: int | None = None) -> None:
        await original(agent, deployment=deployment, replica=replica)
        store.upsert(dataclasses.replace(record, status=DeploymentStatus.READY))

    monkeypatch.setattr(manager.launcher, "stop", revived)

    await manager._undo_reattach(record, adopted=[adopted], sidecars=False)  # noqa: SLF001

    assert store.names_of(record.deployment_id) == names
    await manager.launcher.stop_all()


async def test_reattach_goes_on_when_undoing_a_raced_deployment_cannot_drop_names(
    workspace, healthy
):
    """되돌리기의 이름 표 정리가 실패해도 WARN 만 남기고 뒤의 배포를 붙인다 (#995)."""
    first_docker = TrackingDocker()
    failed: list[str] = []

    class TornDownMeanwhile(TrackingDocker):
        def hardening_of(self, container_id: str) -> dict:
            store = self.store
            for stored in store.list():
                if stored.graph == TWO and stored.status == DeploymentStatus.READY:
                    store.upsert(dataclasses.replace(stored, status=DeploymentStatus.STOPPED))
            return super().hardening_of(container_id)

    later = TornDownMeanwhile()

    def tamper(second: DeploymentManager) -> None:
        later.store = second.store

        def broken(deployment_id: str) -> None:
            failed.append(deployment_id)
            raise RuntimeError("store unavailable")

        second.store.drop_names = broken

    with structlog.testing.capture_logs() as logs:
        broken_record, fine, _registry, touched, second = await reattach_two_deployments(
            workspace, first_docker, later, tamper
        )

    assert failed == [broken_record.deployment_id]
    assert fine.deployment_id in touched, "뒤의 배포가 재부착되지 않았다"
    [warning] = [
        e for e in logs if e["event"] == "container names of an outdated reattach not dropped"
    ]
    assert warning["error"] == "RuntimeError"
    await second.launcher.stop_all()


async def test_reattach_marks_a_deployment_whose_agent_left_the_graph_lost(workspace, healthy):
    """배포 뒤 그래프에서 빠진 노드는 기대값을 유도할 선언이 없다 — 확인 불가가 아니라 재구성 불가.

    `_mark_lost` 의 사유와 로그로 가른다: KeyError 가 광역 except 로 새면 "unverifiable" 이 된다.
    """
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()

    def manager(docker) -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=docker, network="agents", internal=True),
                health_interval_s=10.0,
                health_sleep=Tick(),
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = manager(first_docker)
    registry = with_access(first)
    record = await first.deploy(TWO)
    await first.launcher.stop_all()
    write(workspace / "graphs" / f"{TWO}.yaml", graph_doc(TWO, [ALPHA]))
    # 컨테이너는 남아 있다 — 대조까지 가야 빠진 노드의 기대값 유도가 문제가 된다
    later = TrackingDocker(attached=("agents",))
    later.created = list(first_docker.created)
    second = manager(later)
    second.access = registry

    with structlog.testing.capture_logs() as logs:
        touched = await second.reattach()

    assert [(r.status, r.error) for r in touched] == [
        (
            DeploymentStatus.LOST,
            "cannot rebuild from declarations: agent is no longer in the graph",
        )
    ]
    dropped = [e for e in logs if e["event"].endswith("agent is no longer in the graph")]
    assert [e["agent"] for e in dropped] == [BETA]
    assert not [e for e in logs if e.get("error_code") == "KeyError"]
    assert touched[0].deployment_id == record.deployment_id
    assert second.launcher.launched == {}
    for agent in record.agents:
        with pytest.raises(AaestroError):
            registry.identify(agent.access_credential)  # 대조를 거치지 못한 컨테이너의 신원도 회수


async def test_reattach_revokes_a_deployment_whose_manifest_is_gone(workspace, healthy):
    """선언으로 다시 만들 수 없는 배포는 lost 가 되고, 떠 있는 컨테이너의 신원은 회수된다."""
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()

    def manager(docker) -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=docker, network="agents", internal=True),
                health_interval_s=10.0,
                health_sleep=Tick(),
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = manager(first_docker)
    registry = with_access(first)
    record = await first.deploy(TWO)
    await first.launcher.stop_all()
    (workspace / "agents" / BETA / "manifest.yaml").unlink()
    later = TrackingDocker(attached=("agents",))
    later.created = list(first_docker.created)
    second = manager(later)
    second.access = registry

    touched = await second.reattach()

    assert [r.status for r in touched] == [DeploymentStatus.LOST]
    assert touched[0].deployment_id == record.deployment_id
    assert touched[0].error.startswith("cannot rebuild from declarations: ")
    assert second.launcher.launched == {}
    for agent in record.agents:
        with pytest.raises(AaestroError):
            registry.identify(agent.access_credential)


async def test_reattach_loses_a_deployment_whose_module_version_is_gone(workspace, healthy):
    """#435 — 배포 뒤 선언한 모듈 버전 디렉토리가 사라지면 다시 세울 마운트가 없다.

    재부착은 typed 에러를 lost 로 바꾸고, 이유 문구에는 호스트 경로가 없다.
    """
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()

    def manager(docker) -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=docker, network="agents", internal=True),
                health_interval_s=10.0,
                health_sleep=Tick(),
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = manager(first_docker)
    record = await first.deploy(TWO)
    await first.launcher.stop_all()
    shutil.rmtree(workspace / "modules" / "promptsets" / "solo" / "0.1.0")
    later = TrackingDocker(attached=("agents",))
    later.created = list(first_docker.created)
    second = manager(later)

    touched = await second.reattach()

    assert [(r.deployment_id, r.status) for r in touched] == [
        (record.deployment_id, DeploymentStatus.LOST)
    ]
    assert touched[0].error == (
        "cannot rebuild from declarations: module not found: promptsets/solo@0.1.0"
    )
    assert str(workspace) not in touched[0].error
    assert second.launcher.launched == {}


class VanishingDocker(TrackingDocker):
    """찾은 뒤 조회하는 사이 컨테이너가 사라진다 — SDK 는 NotFound 같은 자기 예외를 던진다."""

    def __init__(self, vanishing: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.vanishing = vanishing

    def networks_of(self, container_id: str) -> tuple[str, ...]:
        if container_id == self.find(self.vanishing):
            raise RuntimeError("404 container not found")
        return super().networks_of(container_id)


async def test_a_docker_failure_during_the_isolation_check_fails_closed_and_moves_on(
    workspace, healthy
):
    """확인하지 못한 배포는 lost + 신원 회수, 뒤의 배포는 계속 재부착한다 (#296 리뷰)."""
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()

    def manager_with(client, *, internal: bool) -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=client, network="agents", internal=internal),
                health_interval_s=10.0,
                health_sleep=Tick(),
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = manager_with(first_docker, internal=True)
    registry = with_access(first)
    broken = await first.deploy(TWO)
    await first.launcher.stop_all()
    write(workspace / "agents" / GAMMA / "manifest.yaml", agent_doc(GAMMA))
    write(workspace / "graphs" / f"{OTHER}.yaml", graph_doc(OTHER, [GAMMA]))
    healthy_record = await manager_with(first_docker, internal=True).deploy(OTHER)

    later = VanishingDocker(created_name(first_docker, ALPHA), attached=("agents",))
    later.created = list(first_docker.created)
    second = manager_with(later, internal=True)
    second.access = registry

    touched = {r.deployment_id: r for r in await second.reattach()}

    assert touched[broken.deployment_id].status == DeploymentStatus.LOST
    assert touched[broken.deployment_id].error == f"network isolation unverifiable: {ALPHA}"
    with pytest.raises(AaestroError):
        registry.identify(broken.agents[0].access_credential)
    assert touched[healthy_record.deployment_id].status == DeploymentStatus.READY
    assert launched_names(second.launcher) == [(GAMMA, 0)]
    await second.launcher.stop_all()


async def test_reattach_hands_the_launcher_what_a_restart_needs(workspace, docker, healthy):
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)

    second = wired_manager(workspace, docker, store)
    await second.reattach()

    adopted = second.launcher.launched[launched_key(second.launcher, BETA, 0)]
    args = adopted.restart_args
    assert args["manifest"].name == BETA
    assert args["secrets"][A2A_SECRET_ENV] == record.a2a_secret
    assert args["secrets"][A2A_PEERS_ENV].endswith(f":{record.agents[0].a2a_port}")
    assert args["mounts"][0]["mount_path"] == "/app/declaration"
    assert args["secrets"]["AAESTRO_MANIFEST"] == "/app/declaration/manifest.yaml"
    # 기록된 포트를 그대로 잡는다 — 컨테이너 안의 env 는 이미 그 포트로 굳어 있다
    assert adopted.a2a_port == next(a.a2a_port for a in record.agents if a.name == BETA)
    await second.launcher.stop_all()


def test_token_mode_env_without_the_opt_in_carries_no_opt_in(workspace, docker):
    """#415 — 허용 없는 control plane 은 토큰 모드 env 에 opt-in 을 싣지 않는다 (fail closed)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker, allow_token_mode=False)
    topology = manager.catalog.graph(WIRED)

    with structlog.testing.capture_logs() as logs:
        provisions = manager._provision(  # noqa: SLF001 — 게이트를 거치지 않는 조립 경로
            topology,
            manager._agents_of(topology),
            deployment_id="dep-probe",
            a2a_secret="s",
            stewards={},
            ports={ALPHA: [9100]},
        )

    for agent in (ALPHA, BETA):
        assert provisions[agent].env[A2A_SECRET_ENV] == "s"
        assert ALLOW_TOKEN_MODE_ENV not in provisions[agent].env
    warned = [e for e in logs if e.get("setting") == ALLOW_TOKEN_MODE_ENV]
    assert {(e["log_level"], e["graph"], e["agent"]) for e in warned} == {
        ("warning", WIRED, ALPHA),
        ("warning", WIRED, BETA),
    }
    assert "s" not in [v for e in warned for v in e.values()]


async def test_registry_deployment_reattached_without_registry_restarts_without_opt_in(
    workspace, docker, healthy
):
    """#415 — 레지스트리로 배포한 뒤 레지스트리 · 허용 없이 재부착하면 재시작 env 에 opt-in 이 없다.

    게이트를 지난 적 없는 토큰 모드가 agentd 검사를 통과하면 안 된다 — 재시작은 거절된다.
    """
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store, allow_token_mode=False)
    with_access(first)
    first.access_url = "http://control-plane:8700"
    await first.deploy(WIRED)

    second = wired_manager(workspace, docker, store, allow_token_mode=False)
    await second.reattach()

    for agent in (ALPHA, BETA):
        restart_env = second.launcher.launched[
            launched_key(second.launcher, agent, 0)
        ].restart_args["secrets"]
        assert ALLOW_TOKEN_MODE_ENV not in restart_env
    await second.launcher.stop_all()
    await first.launcher.stop_all()


def test_framework_env_in_env_allowlist_is_refused():
    """#415 — 공유 서명 키 · 토큰 모드 opt-in 은 manifest allowlist 로 들어갈 수 없다."""
    from pydantic import ValidationError

    from aaestro.core.manifest import RuntimeSpec

    for key in (A2A_SECRET_ENV, ALLOW_TOKEN_MODE_ENV):
        with pytest.raises(ValidationError) as caught:
            RuntimeSpec(env_allowlist=("ANTHROPIC_API_KEY", key))
        (problem,) = caught.value.errors()
        assert "at index 1" in problem["msg"]
        assert key not in problem["msg"], "키 자리의 값을 메시지에 싣지 않는다"


async def test_reattach_without_the_secrets_marks_the_deployment_lost(workspace, docker, healthy):
    """조용히 붙이면 첫 재시작에서 넘어진다 — 붙지 않고 이유를 남긴다."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    await wired_manager(workspace, docker, store).deploy(WIRED)
    second = wired_manager(workspace, docker, store)
    second.secrets = EnvSecretSource({})

    touched = await second.reattach()

    assert [r.status for r in touched] == [DeploymentStatus.LOST]
    # 키 이름이 아니라 위치를 싣는다 (#412)
    assert "env_allowlist[0]" in (touched[0].error or "")
    assert "ANTHROPIC_API_KEY" not in (touched[0].error or "")
    assert second.launcher.launched == {}


async def test_reattach_reserves_the_a2a_ports_the_containers_hold(workspace, docker, healthy):
    """재부착한 레플리카의 포트는 새 할당기에도 그 레플리카 몫이다 — 새 배포가 못 받는다 (#671)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    recorded = {a.name: a.a2a_port for a in record.agents}
    second = wired_manager(workspace, docker, store)

    await second.reattach()

    ports = second.launcher.ports
    assert ports is not None
    assert ports.assigned == {
        f"{record.deployment_id}/{ALPHA}/0": recorded[ALPHA],
        f"{record.deployment_id}/{BETA}/0": recorded[BETA],
    }
    assert port_of(ports, ALPHA) == recorded[ALPHA], "같은 레플리카는 같은 포트다"
    # 실제 배포 경로 — 재부착한 컨테이너의 포트를 새 배포가 받지 않는다
    doc = agent_doc(GAMMA)
    doc["spec"]["a2a"] = {"enabled": True}
    write(workspace / "agents" / GAMMA / "manifest.yaml", doc)
    write(workspace / "graphs" / f"{SOLO_GAMMA}.yaml", graph_doc(SOLO_GAMMA, [GAMMA]))
    fresh = await second.deploy(SOLO_GAMMA)
    assert fresh.agents[0].a2a_port not in recorded.values()
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_a_lost_deployment_keeps_its_ports_until_the_containers_are_gone(
    workspace, docker, healthy
):
    """lost 로 둔 배포의 컨테이너도 포트를 쥔다 — 제거에 성공할 때까지 예약이 남는다 (#671)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    held = {a.a2a_port for a in record.agents}
    second = wired_manager(workspace, docker, store)
    second.secrets = EnvSecretSource({})  # 다시 세울 수 없다 — 붙지 않고 lost, 컨테이너는 남는다

    [lost] = await second.reattach()

    assert lost.status == DeploymentStatus.LOST
    assert second.launcher.launched == {}
    ports = second.launcher.ports
    assert ports is not None
    assert set(ports.assigned.values()) == held
    assert ports.allocate("dep-probe", GAMMA) not in held

    # launcher 가 둘 다, 라벨 정리가 첫째를 지우지 못한다 (#1282)
    docker._remove_failures = 3  # noqa: SLF001
    unfinished = await second.teardown(record.deployment_id)
    assert unfinished.status == DeploymentStatus.LOST, "남은 컨테이너가 있는데 STOPPED 로 적었다"
    assert len(ports.assigned) == 2, "제거에 실패한 컨테이너의 포트는 gamma 와 남은 하나다"
    assert held & set(ports.assigned.values()), "남은 컨테이너의 예약이 사라졌다"

    done = await second.teardown(record.deployment_id)
    assert done.status == DeploymentStatus.STOPPED
    assert set(ports.assigned) == {f"dep-probe/{GAMMA}/0"}
    await first.launcher.stop_all()


def plant(docker: TrackingDocker, workspace: Path, name: str, **spec_args) -> str:
    """앞 프로세스가 남긴 컨테이너 — 기록 없이 Docker 에만 있다.

    `deployment` 를 주지 않으면 배포 라벨이 없는 (라벨 도입 전) 컨테이너다.
    """
    from aaestro.core.manifest import AgentManifest
    from aaestro.runtime.spec import (
        DEPLOYMENT_LABEL,
        build_container_spec,
        legacy_container_name,
    )

    doc = yaml.safe_load((workspace / "agents" / name / "manifest.yaml").read_text("utf-8"))
    manifest = AgentManifest.model_validate(doc)
    labelled = "deployment" in spec_args
    kwargs = build_container_spec(
        manifest, **{"deployment": TEST_DEPLOYMENT, **spec_args}
    ).to_docker_kwargs()
    if not labelled:
        # 라벨 도입 전 (#476 이전) 의 컨테이너는 이름에도 배포가 없다
        kwargs["labels"].pop(DEPLOYMENT_LABEL)
        kwargs["name"] = legacy_container_name(name, spec_args.get("replica", 0))
    return docker.create(**kwargs)


def interrupted(store, status: str, deployment_id: str = "dep-cut") -> DeploymentRecord:
    """레플리카 기록 없이 남은 배포 — 종료로 끊긴 기동 (STARTING) · 정리도 실패한 기동 (LOST)."""
    record = DeploymentRecord(
        deployment_id=deployment_id,
        graph=WIRED,
        version="1.0.0",
        status=status,
        declared=(ALPHA, BETA),
    )
    store.upsert(record)
    return record


@pytest.mark.parametrize("status", [DeploymentStatus.STARTING, DeploymentStatus.LOST])
async def test_reattach_keeps_the_leftovers_of_a_deployment_without_replicas(
    workspace, docker, healthy, status
):
    """끊긴 기동의 남은 컨테이너는 launcher 가 쥔다 — quota · 포트에 세고 다음 정지가 지운다.

    #676.
    """
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    interrupted(store, status)
    mine = plant(docker, workspace, ALPHA, deployment="dep-cut", a2a_port=9105)
    theirs = plant(docker, workspace, BETA, deployment="dep-other", a2a_port=9106)
    manager = wired_manager(workspace, docker, store)
    launcher = manager.launcher

    await manager.reattach()

    assert [h.container_id for h in launcher.orphans_of(ALPHA, deployment="dep-cut")] == [mine]
    assert launcher.orphans_of(BETA, deployment="dep-cut") == [], (
        "다른 배포의 같은 이름 컨테이너를 넘겨받았다"
    )
    assert launcher.ports is not None
    assert launcher.ports.assigned == {f"dep-cut/{ALPHA}/0": 9105}
    # quota 에 센다 — alpha 의 1 코어가 남아 있어 beta 를 더하면 호스트 한도를 넘는다
    launcher.host_cpu_cores = 1.5
    beta = manager.catalog.agent(BETA)
    with pytest.raises(AaestroError) as excinfo:
        launcher.admit(beta, deployment="dep-cut")
    assert excinfo.value.code == ErrorCode.RT_006

    await launcher.stop(ALPHA, deployment="dep-cut")

    assert mine in docker.removed
    assert theirs not in docker.removed
    assert launcher.orphans_of(ALPHA, deployment="dep-cut") == []
    assert launcher.ports.assigned == {}, "지운 컨테이너의 포트를 놓지 않았다"
    launcher.admit(beta, deployment="dep-cut")


@pytest.mark.parametrize(
    ("declared", "labeled", "warned"),
    [
        pytest.param(False, True, False, id="manifest-unreadable"),
        pytest.param(False, False, True, id="manifest-and-label-unknown"),
        pytest.param(True, False, False, id="a2a-off"),
    ],
)
async def test_a_leftover_port_is_reserved_by_its_label_when_the_manifest_is_unreadable(
    workspace, docker, healthy, declared, labeled, warned
):
    """선언을 몰라도 라벨의 포트는 잡는다 — 라벨도 없을 때만 모른다고 알린다 (#1282)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    interrupted(store, DeploymentStatus.LOST)
    mine = plant(docker, workspace, ALPHA, deployment="dep-cut", a2a_port=9105 if labeled else None)
    manifest = workspace / "agents" / ALPHA / "manifest.yaml"
    if declared:
        write(manifest, agent_doc(ALPHA))  # A2A 를 켜지 않은 선언
    else:
        manifest.unlink()
    manager = wired_manager(workspace, docker, store)
    ports = manager.launcher.ports
    assert ports is not None

    with structlog.testing.capture_logs() as logs:
        await manager.reattach()

    assert ports.assigned == ({f"dep-cut/{ALPHA}/0": 9105} if labeled else {})
    unknown = [e for e in logs if e["event"].startswith("a2a port of a leftover container")]
    assert bool(unknown) is warned
    assert (await manager.teardown("dep-cut")).status == DeploymentStatus.STOPPED
    assert mine in docker.removed
    assert ports.assigned == {}


async def test_the_next_start_of_the_replica_removes_a_kept_leftover(workspace, docker, healthy):
    """같은 자리의 다음 기동이 남은 컨테이너를 지운다 — 그 자리의 포트 예약은 놓지 않는다 (#676)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    interrupted(store, DeploymentStatus.STARTING)
    mine = plant(docker, workspace, ALPHA, deployment="dep-cut", a2a_port=9105)
    manager = wired_manager(workspace, docker, store)
    await manager.reattach()
    launcher = manager.launcher
    assert launcher.ports is not None

    await launcher.start(manager.catalog.agent(ALPHA), a2a_port=9105, deployment="dep-cut")

    assert mine in docker.removed
    assert launcher.orphans_of(ALPHA, deployment="dep-cut") == []
    assert launcher.ports.assigned == {f"dep-cut/{ALPHA}/0": 9105}, "다시 세운 자리의 포트를 놓았다"
    await launcher.stop_all()


async def test_reattach_does_not_keep_a_leftover_it_cannot_attribute(workspace, docker, healthy):
    """배포 라벨이 없는 컨테이너 (라벨 도입 전) 는 넘겨받지 않고 WARN 으로 드러낸다 (#676)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    interrupted(store, DeploymentStatus.STARTING)
    plant(docker, workspace, ALPHA, a2a_port=9105)
    manager = wired_manager(workspace, docker, store)

    with structlog.testing.capture_logs() as logs:
        await manager.reattach()

    assert manager.launcher.orphans_of(ALPHA, deployment=TEST_DEPLOYMENT) == []
    assert manager.launcher.ports is not None
    assert manager.launcher.ports.assigned == {}
    assert any(e["event"].startswith("leftover container not kept") for e in logs)


@pytest.mark.parametrize("failures", [1, 2])
async def test_teardown_sees_the_leftovers_the_launcher_keeps(workspace, docker, healthy, failures):
    """launcher 의 재제거가 실패하면 라벨 정리가 다시 지우고, 그것도 실패해야 LOST 다 (#676).

    라벨 정리가 지운 컨테이너는 launcher 기록에서도 빠진다 — 남으면 지운 것을 계속 센다.
    """
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    record = interrupted(store, DeploymentStatus.STARTING)
    mine = plant(docker, workspace, ALPHA, deployment="dep-cut", a2a_port=9105)
    manager = wired_manager(workspace, docker, store)
    await manager.reattach()
    launcher = manager.launcher
    assert launcher.ports is not None

    docker._remove_failures = failures  # noqa: SLF001 — launcher 의 재제거부터 실패한다
    done = await manager.teardown(record.deployment_id)

    if failures == 1:  # 라벨 정리가 지웠다
        assert done.status == DeploymentStatus.STOPPED
        assert launcher.orphans_of(ALPHA, deployment="dep-cut") == [], (
            "라벨 정리가 지운 컨테이너를 계속 센다"
        )
        assert launcher.ports.assigned == {}
    else:  # 둘 다 실패했다 — STOPPED 로 적으면 다시 지울 길이 없다
        assert done.status == DeploymentStatus.LOST
        assert [h.container_id for h in launcher.orphans_of(ALPHA, deployment="dep-cut")] == [mine]
        again = await manager.teardown(record.deployment_id)
        assert again.status == DeploymentStatus.STOPPED
        assert launcher.orphans_of(ALPHA, deployment="dep-cut") == []
    assert mine in docker.removed


async def test_teardown_leaves_another_deployments_container_of_the_same_name(
    workspace, docker, healthy
):
    """해체의 라벨 정리는 이 배포의 것만 지운다 — 라벨 없는 옛 컨테이너는 이름으로 지운다 (#676)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    record = await manager.deploy(WIRED)
    theirs = plant(docker, workspace, ALPHA, deployment="dep-other", a2a_port=9107)
    legacy = plant(docker, workspace, BETA, a2a_port=9108)
    assert docker.find(f"aaestro-{BETA}-0") == legacy, "옛 컨테이너는 옛 이름으로 선다"

    stopped = await manager.teardown(record.deployment_id)

    assert stopped.status == DeploymentStatus.STOPPED, "남의 컨테이너를 이 배포의 잔여로 보았다"
    assert theirs not in docker.removed, "다른 배포의 같은 이름 컨테이너를 지웠다"
    assert legacy in docker.removed
    assert all(a.container_id in docker.removed for a in record.agents)


async def test_a_rolled_back_start_keeps_the_port_of_the_container_it_left(workspace, healthy):
    """되감기가 지우지 못한 컨테이너의 포트는 그것이 지워질 때까지 예약된다 (#676)."""
    wired_workspace(workspace)
    docker = TrackingDocker(start_error=RuntimeError("daemon hiccup"), remove_failures=1)
    manager = wired_manager(workspace, docker)
    ports = manager.launcher.ports
    assert ports is not None

    with pytest.raises(AaestroError):
        await manager.deploy(WIRED)

    [record] = manager.deployments()
    assert record.status == DeploymentStatus.LOST
    assert manager.launcher.orphans_of(ALPHA, deployment=record.deployment_id)
    held = port_of(ports, ALPHA)
    assert held is not None, "남은 컨테이너의 포트를 놓았다"
    docker._start_error = None  # noqa: SLF001
    doc = agent_doc(GAMMA)
    doc["spec"]["a2a"] = {"enabled": True}
    write(workspace / "agents" / GAMMA / "manifest.yaml", doc)
    write(workspace / "graphs" / f"{SOLO_GAMMA}.yaml", graph_doc(SOLO_GAMMA, [GAMMA]))
    fresh = await manager.deploy(SOLO_GAMMA)
    assert fresh.agents[0].a2a_port != held

    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED
    assert port_of(ports, ALPHA) is None, "지운 컨테이너의 포트를 놓지 않았다"
    await manager.launcher.stop_all()


@pytest.mark.parametrize("removal_fails", [False, True])
async def test_a_rolled_back_start_still_settling_keeps_its_port_until_the_cleanup_ends(
    workspace, healthy, removal_fails
):
    """엔진이 아직 정리 중인 기동의 포트는 되감기가 놓지 않는다 — 정리가 지우면 그때 놓고,
    지우지 못하면 넘겨받은 컨테이너가 쥔다 (#686)."""
    wired_workspace(workspace)
    docker = HeldClient("create")
    manager = wired_manager(workspace, docker)  # type: ignore[arg-type]
    manager.launcher.engine.cancel_wait_s = 0.01  # 취소된 기동의 정리를 엔진이 넘겨받게 한다
    ports = manager.launcher.ports
    assert ports is not None
    deploying = asyncio.create_task(manager.deploy(WIRED))
    try:
        await until(lambda: len(docker.held) >= 1)  # alpha 의 생성이 붙잡혔다
        deploying.cancel()
        await until(deploying.done, timeout_s=1.0)
        assert manager.launcher.engine.pending_cleanups(
            container_name(manager.deployments()[0].deployment_id, ALPHA, 0)
        )
        held = port_of(ports, ALPHA)
        assert held is not None, "정리 중인 기동의 포트를 되감기가 놓았다"
        docker._remove_failures = int(removal_fails)  # noqa: SLF001
    finally:
        docker.release()
    await manager.launcher.engine.settle_cleanups()

    if removal_fails:
        assert manager.launcher.orphans_of(ALPHA, deployment=manager.deployments()[0].deployment_id)
        assert port_of(ports, ALPHA) == held, "지우지 못한 컨테이너의 포트를 놓았다"
    else:
        assert docker.removed
        assert port_of(ports, ALPHA) is None, "정리가 끝났는데 포트를 놓지 않았다"
    await manager.launcher.stop_all()
    assert port_of(ports, ALPHA) is None


async def test_provision_out_of_ports_releases_only_what_it_allocated(
    workspace, healthy, docker, monkeypatch
):
    """범위가 마르면 이번에 새로 잡은 포트만 돌려준다 — 같은 키가 이미 쥐던 포트는 주인의 것.

    #686 의 이웃 결함. 할당은 배포 (`_start`) 가 루프에서 한다 (#996).
    """
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    ports = manager.launcher.ports
    assert ports is not None
    deployment_id = "00000000000000000000000abc"
    monkeypatch.setattr("aaestro.runtime.deployments.new_ulid", lambda: deployment_id)
    owned = ports.allocate(deployment_id, ALPHA)  # 정리 중인 기동 · 넘겨받은 컨테이너가 쥔 자리
    low, high = ports.port_range
    for i in range(high - low):  # beta 몫이 남지 않게 채운다
        ports.allocate(deployment_id, f"filler{i}")

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(WIRED)

    assert excinfo.value.code == ErrorCode.RT_001
    assert port_of(ports, ALPHA) == owned, "되돌림이 이미 쥐던 포트를 놓았다"


async def test_a_kept_leftover_counts_the_limits_it_was_started_with(workspace, docker, healthy):
    """넘겨받은 컨테이너는 줄어든 선언이 아니라 만들 때의 한도로 센다 — #649 와 같다 (#676)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    interrupted(store, DeploymentStatus.STARTING)
    plant(docker, workspace, ALPHA, deployment="dep-cut", a2a_port=9105)  # 1 코어로 떴다
    doc = agent_doc(ALPHA)
    doc["spec"]["a2a"] = {"enabled": True}
    doc["spec"]["runtime"]["resources"] = {"cpu": "0.5", "memory": "256Mi"}
    write(workspace / "agents" / ALPHA / "manifest.yaml", doc)
    manager = wired_manager(workspace, docker, store)
    await manager.reattach()
    launcher = manager.launcher
    assert launcher.orphans_of(ALPHA, deployment="dep-cut")

    launcher.host_cpu_cores = 1.6  # 선언 0.5 + beta 1.0 이면 들어가고, 실제 1.0 + 1.0 이면 넘는다
    with pytest.raises(AaestroError) as excinfo:
        launcher.admit(manager.catalog.agent(BETA), deployment="dep-cut")
    assert excinfo.value.code == ErrorCode.RT_006


async def test_a_refused_start_after_clearing_a_leftover_frees_its_port(workspace, docker, healthy):
    """남은 컨테이너를 지운 뒤 기동이 거절되면 그 자리의 포트 예약을 놓는다 (#676)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    interrupted(store, DeploymentStatus.STARTING)
    mine = plant(docker, workspace, ALPHA, deployment="dep-cut", a2a_port=9105)
    manager = wired_manager(workspace, docker, store)
    await manager.reattach()
    launcher = manager.launcher
    assert launcher.ports is not None
    launcher.host_cpu_cores = 0.5  # quota 가 기동을 거절한다

    with pytest.raises(AaestroError) as excinfo:
        await launcher.start(manager.catalog.agent(ALPHA), a2a_port=9105, deployment="dep-cut")
    assert excinfo.value.code == ErrorCode.RT_006

    assert mine in docker.removed
    assert launcher.ports.assigned == {}, "아무도 쥐지 않은 자리의 포트 예약이 샜다"


@pytest.mark.parametrize("seen_by", ["label cleanup", "port release"])
async def test_teardown_does_not_remove_a_container_whose_labels_cannot_be_read(
    workspace, docker, healthy, monkeypatch, seen_by
):
    """주인을 가르지 못한 컨테이너는 남의 것일 수 있다 — 지우지 않고 LOST 로 남긴다 (#676)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    second = wired_manager(workspace, docker, store)
    second.secrets = EnvSecretSource({})  # 다시 세울 수 없다 — lost
    alpha = next(a.container_id for a in record.agents if a.name == ALPHA)
    readable = docker.labels_of

    def unreadable(container_id: str) -> dict[str, str]:
        if container_id == alpha:
            raise ConnectionError("daemon hiccup")
        return readable(container_id)

    monkeypatch.setattr(docker, "labels_of", unreadable)
    if seen_by == "port release":  # 라벨 정리가 찾지 못해도 포트 해제가 남은 것으로 본다
        listed = docker.labeled
        monkeypatch.setattr(
            docker,
            "labeled",
            lambda labels: () if labels.get("aaestro.agent") == ALPHA else listed(labels),
        )
    # 재부착도 주인을 가르지 못한다 — launcher 가 넘겨받지 않는다
    [lost] = await second.reattach()
    assert lost.status == DeploymentStatus.LOST
    assert not second.launcher.orphans_of(ALPHA, deployment=record.deployment_id)

    with structlog.testing.capture_logs() as logs:
        unfinished = await second.teardown(record.deployment_id)

    assert unfinished.status == DeploymentStatus.LOST
    assert alpha not in docker.removed
    assert any(e["event"].startswith("container labels could not be read") for e in logs)
    monkeypatch.undo()
    assert (await second.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED
    assert alpha in docker.removed
    await first.launcher.stop_all()


async def test_an_interrupted_teardown_stays_lost_while_a_leftover_cannot_be_attributed(
    workspace, docker, healthy, monkeypatch
):
    """기록에 레플리카가 없으면 라벨 정리만 그 컨테이너를 본다 — 읽지 못했으면 STOPPED 가 아니다."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    record = interrupted(store, DeploymentStatus.STARTING)
    mine = plant(docker, workspace, ALPHA, deployment="dep-cut", a2a_port=9105)
    manager = wired_manager(workspace, docker, store)

    def unreadable(container_id: str) -> dict[str, str]:
        raise ConnectionError("daemon hiccup")

    monkeypatch.setattr(docker, "labels_of", unreadable)
    await manager.reattach()
    unfinished = await manager.teardown(record.deployment_id)

    assert unfinished.status == DeploymentStatus.LOST
    assert mine not in docker.removed
    monkeypatch.undo()
    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED
    assert mine in docker.removed


async def test_a_leftover_port_stays_while_another_holder_of_the_replica_remains(
    workspace, docker, healthy
):
    """같은 자리를 쥔 것이 남아 있으면 하나가 지워져도 포트를 놓지 않는다 (#676)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    interrupted(store, DeploymentStatus.STARTING)
    one = plant(docker, workspace, ALPHA, deployment="dep-cut", a2a_port=9105)
    two = plant(docker, workspace, ALPHA, deployment="dep-cut", a2a_port=9105)
    manager = wired_manager(workspace, docker, store)
    await manager.reattach()
    launcher = manager.launcher
    assert launcher.ports is not None

    launcher.orphan_removed(one)
    assert launcher.ports.assigned == {f"dep-cut/{ALPHA}/0": 9105}, (
        "남은 컨테이너가 쥔 포트를 놓았다"
    )
    launcher.orphan_removed(two)
    assert launcher.ports.assigned == {}


async def test_a_failed_replacement_keeps_the_port_the_restored_replica_holds(
    workspace, docker, healthy
):
    """교체가 남은 컨테이너를 지운 뒤 실패해도 되돌린 레플리카의 포트는 예약된 채다 (#676)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    record = await manager.deploy(WIRED)
    launcher = manager.launcher
    assert launcher.ports is not None
    launched = launcher.launched[launched_key(launcher, ALPHA, 0)]
    port = launched.a2a_port
    assert port is not None
    leftover = plant(docker, workspace, ALPHA, deployment=record.deployment_id, a2a_port=port)
    await launcher.keep_orphan(
        ContainerHandle(agent=ALPHA, container_id=leftover, image="x", control_port=0),
        deployment=record.deployment_id,
        replica=0,
        manifest=manager.catalog.agent(ALPHA),
        a2a_port=port,
    )
    launcher.host_cpu_cores = 0.1  # 교체 기동이 quota 로 거절된다
    launched.lifecycle.transition(AgentState.UNHEALTHY)  # 교체는 Unhealthy 에서 다시 올라온다

    with pytest.raises(AaestroError) as excinfo:
        await launcher._replace(launched)  # noqa: SLF001
    assert excinfo.value.code == ErrorCode.RT_006

    assert leftover in docker.removed
    assert launcher.launched[launched_key(launcher, ALPHA, 0)].a2a_port == port
    assert port_of(launcher.ports, ALPHA) == port, "되돌린 레플리카의 포트를 놓았다"
    launcher.host_cpu_cores = None
    await launcher.stop_all()


@pytest.mark.parametrize("reattached", [False, True])
async def test_a_restarted_replica_carries_its_deployment_label(
    workspace, docker, healthy, reattached
):
    """재시작이 다시 세운 컨테이너도 배포 라벨을 단다 — 재부착한 배포도 같다 (#676)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    manager = wired_manager(workspace, docker, store)
    record = await manager.deploy(WIRED)
    first = manager
    if reattached:
        manager = wired_manager(workspace, docker, store)
        await manager.reattach()
    launcher = manager.launcher

    launched = launcher.launched[launched_key(launcher, ALPHA, 0)]
    launched.lifecycle.transition(AgentState.UNHEALTHY)  # 교체는 Unhealthy 에서 다시 올라온다
    await launcher._replace(launched)  # noqa: SLF001

    fresh = launcher.launched[launched_key(launcher, ALPHA, 0)].handle.container_id
    assert docker.labels_of(fresh)["aaestro.deployment"] == record.deployment_id
    await launcher.stop_all()
    await first.launcher.stop_all()


async def test_reattach_does_not_take_a_sidecar_for_a_leftover(workspace, docker, healthy):
    """사이드카도 에이전트 라벨을 단다 — 사이드카 정리 몫이라 넘겨받지도 경고하지도 않는다."""
    from aaestro.runtime.docker.engine import AGENT_LABEL
    from aaestro.runtime.sidecars import ROLE_LABEL, SIDECAR_ROLE

    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    interrupted(store, DeploymentStatus.STARTING)
    docker.create(
        name=f"aaestro-{ALPHA}-mcp-x", labels={AGENT_LABEL: ALPHA, ROLE_LABEL: SIDECAR_ROLE}
    )
    manager = wired_manager(workspace, docker, store)

    with structlog.testing.capture_logs() as logs:
        await manager.reattach()

    assert manager.launcher.orphans_of(ALPHA, deployment="dep-cut") == []
    assert not [e for e in logs if e["event"].startswith("leftover container not kept")]


@pytest.mark.parametrize("label", ["aaestro.replica", "aaestro.a2a_port"])
async def test_reattach_survives_a_label_that_only_looks_numeric(workspace, docker, healthy, label):
    """'²' 는 isdigit 이지만 int() 가 거절한다 — 재부착이 넘어지지 않고 WARN 으로 남긴다 (#676)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    interrupted(store, DeploymentStatus.STARTING)
    leftover = plant(docker, workspace, ALPHA, deployment="dep-cut", a2a_port=9105)
    docker.created[-1]["labels"][label] = "²"
    manager = wired_manager(workspace, docker, store)

    with structlog.testing.capture_logs() as logs:
        await manager.reattach()

    assert manager.launcher.ports is not None
    assert manager.launcher.ports.assigned == {}
    kept = [h.container_id for h in manager.launcher.orphans_of(ALPHA, deployment="dep-cut")]
    assert kept == ([] if label == "aaestro.replica" else [leftover])
    assert any(e["log_level"] == "warning" and "leftover" in e["event"] for e in logs)


async def test_a_deployed_container_carries_its_deployment_and_port(workspace, docker, healthy):
    """재부착이 기록 없이 주인과 포트를 가르는 근거 — 배포가 라벨로 싣는다 (#676)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)

    record = await manager.deploy(WIRED)

    for agent in record.agents:
        labels = docker.labels_of(agent.container_id)
        assert labels["aaestro.deployment"] == record.deployment_id
        assert labels["aaestro.a2a_port"] == str(agent.a2a_port)
    await manager.launcher.stop_all()


@pytest.mark.parametrize("squatter", ["other-agent", "same-replica"])
async def test_reattach_marks_a_deployment_lost_when_its_port_is_held_by_another(
    workspace, docker, healthy, squatter
):
    """다른 레플리카가 이미 쥔 포트는 조용히 겹쳐 주지 않는다 — 그 배포는 lost (#671)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    alpha_port = next(a.a2a_port for a in record.agents if a.name == ALPHA)
    second = wired_manager(workspace, docker, store)
    assert second.launcher.ports is not None
    if squatter == "other-agent":
        second.launcher.ports.reserve("dep-probe", "intruder", alpha_port)
    else:  # 같은 레플리카가 다른 포트를 이미 쥐고 있다
        second.launcher.ports.reserve(record.deployment_id, ALPHA, alpha_port + 5)

    [lost] = await second.reattach()

    assert lost.status == DeploymentStatus.LOST
    assert ALPHA in (lost.error or "")
    assert second.launcher.launched == {}
    squat = (
        {"dep-probe/intruder/0": alpha_port}
        if squatter == "other-agent"
        else {f"{record.deployment_id}/{ALPHA}/0": alpha_port + 5}
    )
    assert squat.items() <= second.launcher.ports.assigned.items(), "기존 예약이 덮였다"
    # 해체가 이 배포가 잡지 않은 예약을 놓지 않는다
    await second.teardown(record.deployment_id)
    assert squat.items() <= second.launcher.ports.assigned.items(), "남의 예약을 놓았다"
    await first.launcher.stop_all()


async def test_a_portless_replica_that_survives_removal_keeps_the_teardown_open(
    manager, docker, healthy
):
    """포트 없는 레플리카도 제거에 실패하면 STOPPED 로 닫지 않는다 — 다시 해체하면 다시 지운다."""
    record = await manager.deploy(TWO)
    alpha_id = manager.launcher.launched[
        launched_key(manager.launcher, ALPHA, 0)
    ].handle.container_id
    second = DeploymentManager(
        catalog=manager.catalog,
        author=manager.author,
        store=manager.store,
        secrets=EnvSecretSource({}),  # 붙지 않고 lost — 컨테이너는 남는다
        launcher=AgentLauncher(
            engine=DockerEngine(client=docker), health_interval_s=10.0, health_sleep=Tick()
        ),
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )
    await second.reattach()
    assert all(a.a2a_port is None for a in record.agents)

    # launcher 가 둘 다, 라벨 정리가 첫째를 지우지 못한다 (#1282)
    docker._remove_failures = 3  # noqa: SLF001
    unfinished = await second.teardown(record.deployment_id)
    assert unfinished.status == DeploymentStatus.LOST

    done = await second.teardown(record.deployment_id)
    assert done.status == DeploymentStatus.STOPPED
    assert alpha_id in docker.removed
    await manager.launcher.stop_all()


async def test_the_sqlite_store_keeps_the_a2a_secret(tmp_path, workspace, docker, healthy):
    wired_workspace(workspace)
    store = SqliteDeploymentStore(path=tmp_path / "deployments.db")
    record = await wired_manager(workspace, docker, store).deploy(WIRED)

    reopened = SqliteDeploymentStore(path=tmp_path / "deployments.db")

    assert reopened.get(record.deployment_id).a2a_secret == record.a2a_secret


# --- 배포 id 단위의 원자적 생성 (#794 · #476) ------------------------------------------


def _record(deployment_id: str, graph: str) -> DeploymentRecord:
    return DeploymentRecord(
        deployment_id=deployment_id, graph=graph, version="0.1.0", status="starting"
    )


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_create_does_not_overwrite_a_recorded_deployment_id(tmp_path, kind):
    store = (
        InMemoryDeploymentStore() if kind == "memory" else SqliteDeploymentStore(tmp_path / "d.db")
    )

    assert store.create(_record("dep-000000000001", FIRST)) is True
    assert store.create(_record("dep-000000000001", SECOND)) is False

    assert store.get("dep-000000000001").graph == FIRST


def test_create_across_two_sqlite_stores_lets_only_one_win(tmp_path):
    """두 프로세스 (같은 파일의 두 연결) 가 같은 id 를 동시에 만들어도 하나만 기록된다."""
    import threading

    stores = [SqliteDeploymentStore(tmp_path / "d.db") for _ in range(2)]
    for store in stores:
        store.list()  # 스키마 생성을 경주 밖으로 뺀다
    barrier = threading.Barrier(len(stores))
    won: list[bool] = []

    def create(store: SqliteDeploymentStore, graph: str) -> None:
        barrier.wait()
        won.append(store.create(_record("dep-000000000001", graph)))

    threads = [
        threading.Thread(target=create, args=(store, f"g{i}")) for i, store in enumerate(stores)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(won) == [False, True]
    assert stores[1].get("dep-000000000001").graph in {"g0", "g1"}
    assert len(stores[0].list()) == 1


async def test_deploy_refuses_a_colliding_deployment_id(manager, monkeypatch):
    """발급한 id 가 이미 기록돼 있으면 덮지 않고 retryable 로 거절한다 — 다시 보내면 새 id 다."""
    monkeypatch.setattr(
        "aaestro.runtime.deployments.new_ulid", lambda: "00000000000000000000000001"
    )
    first = await manager.deploy(TWO)

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.STOR_003
    assert caught.value.retryable is True
    assert manager.store.get(first.deployment_id) == first
    await manager.launcher.stop_all()


async def test_deploy_fails_with_rt_010_when_its_container_name_is_taken(
    manager, monkeypatch, docker
):
    """이름 표에 다른 키로 적힌 이름은 상태 충돌이다 — 409, 컨테이너 없음 (#916)."""
    from aaestro.http_errors import status_for

    monkeypatch.setattr(
        "aaestro.runtime.deployments.new_ulid", lambda: "00000000000000000000000001"
    )
    taken = hashed_name(NameKind.AGENT, "00000000000000000000000001", ALPHA, "0")
    manager.store.ensure_name(NameRow(taken, "dep-other", ALPHA, NameKind.AGENT, "0"))

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.RT_010
    assert caught.value.retryable is False
    assert status_for(caught.value) == 409
    assert [r.status for r in manager.store.list()] == [DeploymentStatus.FAILED]
    assert running(docker) == []


# --- 재시작이 바꾼 컨테이너를 기록이 따라간다 (#243) ----------------------------------


async def test_get_reflects_a_container_the_launcher_replaced(manager, docker):
    """health 재시작은 id 와 control 포트를 바꾼다 — 기록이 옛 컨테이너를 가리키면
    안 된다."""
    record = await manager.deploy(TWO)
    before = next(a for a in record.agents if a.name == ALPHA)
    launched = manager.launcher.launched[launched_key(manager.launcher, ALPHA, 0)]
    launched.lifecycle.transition(AgentState.UNHEALTHY)  # 재시작은 Unhealthy 에서 온다

    await manager.launcher._replace(launched)  # noqa: SLF001 — 재시작 경로를 직접 태운다

    after = next(a for a in manager.get(record.deployment_id).agents if a.name == ALPHA)
    assert after.container_id != before.container_id
    assert (
        after.container_id
        == manager.launcher.launched[launched_key(manager.launcher, ALPHA, 0)].handle.container_id
    )
    assert before.container_id in docker.removed
    await manager.launcher.stop_all()


async def test_reattach_finds_the_replaced_container_by_name(workspace, docker, healthy):
    """control plane 이 죽어 있는 동안 기록은 옛 id 를 들고 있다 — 이름으로 찾는다."""
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()

    def fresh() -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=docker), health_interval_s=10.0, health_sleep=Tick()
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = fresh()
    record = await first.deploy(TWO)
    replaced = first.launcher.launched[launched_key(first.launcher, ALPHA, 0)]
    replaced.lifecycle.transition(AgentState.UNHEALTHY)
    await first.launcher._replace(replaced)  # noqa: SLF001
    live_id = first.launcher.launched[launched_key(first.launcher, ALPHA, 0)].handle.container_id
    stale = store.get(record.deployment_id)
    assert next(a for a in stale.agents if a.name == ALPHA).container_id != live_id

    second = fresh()
    touched = await second.reattach()

    assert [r.status for r in touched] == [DeploymentStatus.READY]
    assert next(a for a in touched[0].agents if a.name == ALPHA).container_id == live_id
    assert (
        second.launcher.launched[launched_key(second.launcher, ALPHA, 0)].handle.container_id
        == live_id
    )
    await first.launcher.stop_all()
    await second.launcher.stop_all()


# --- 리뷰(#250) 가 짚은 경계 -------------------------------------------------------


async def test_declarations_are_protected_while_agents_are_still_starting(
    workspace, docker, healthy, monkeypatch
):
    """`agents` 는 Ready 뒤에야 채워진다 — 기동 중에 in_use 가 False 면 authoring 이
    그 선언을 덮어쓴다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    gate, entered = asyncio.Event(), asyncio.Event()
    original = AgentLauncher.start

    async def slow_start(self, manifest, **kwargs):
        entered.set()
        await gate.wait()
        return await original(self, manifest, **kwargs)

    monkeypatch.setattr(AgentLauncher, "start", slow_start)
    deploying = asyncio.create_task(manager.deploy(WIRED))
    # 기록 생성은 스레드에서 돈다 (#825) — 한 스텝이 아니라 기동에 닿을 때까지 기다린다
    await entered.wait()

    assert manager.in_use("agent", ALPHA) and manager.in_use("agent", BETA)
    assert manager.in_use("graph", WIRED)
    assert manager.deployments()[0].status == DeploymentStatus.STARTING

    gate.set()
    await deploying
    await manager.launcher.stop_all()


async def test_port_exhaustion_fails_the_deployment_and_frees_what_it_took(
    workspace, docker, healthy
):
    """준비 단계의 실패도 실패 경계 안이다 — 기록은 FAILED, 잡은 포트는 돌려준다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    assert manager.launcher.ports is not None
    manager.launcher.ports.port_range = (9100, 9100)  # 두 에이전트, 포트 하나

    with pytest.raises(AaestroError) as exc_info:
        await manager.deploy(WIRED)

    assert exc_info.value.code == ErrorCode.RT_001
    assert manager.launcher.ports.assigned == {}
    assert manager.deployments()[0].status == DeploymentStatus.FAILED
    assert docker.created == []


@pytest.mark.parametrize(
    "error", [AaestroError(ErrorCategory.STORAGE, ErrorCode.STOR_003, "store down"), OSError()]
)
async def test_a_wiring_failure_after_the_ports_were_taken_frees_them(
    workspace, docker, healthy, monkeypatch, error
):
    """포트를 잡은 뒤 배선 (권한 에이전트 조회) 이 넘어져도 잡은 것을 돌려준다 — 되감기는
    provision 을 받지 못해 놓을 포트를 모른다. AaestroError 가 아닌 예외도 같다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    assert manager.launcher.ports is not None

    async def broken() -> dict[str, str]:
        raise error

    monkeypatch.setattr(manager, "_running_stewards", broken)

    with pytest.raises(type(error)):
        await manager.deploy(WIRED)

    assert manager.launcher.ports.assigned == {}
    assert docker.created == []


# --- 저장소 스키마 마이그레이션 (#254) ---------------------------------------------


def test_the_sqlite_store_opens_a_database_from_before_the_new_columns(tmp_path):
    """실 스택에서 기동이 죽었다 — 옛 DB 는 `a2a_secret`/`declared` 컬럼이 없다."""
    import sqlite3

    path = tmp_path / "deployments.db"
    with sqlite3.connect(path) as old:
        old.execute(
            "CREATE TABLE deployments (deployment_id TEXT PRIMARY KEY, graph TEXT NOT NULL, "
            "version TEXT NOT NULL, status TEXT NOT NULL, agents TEXT NOT NULL, error TEXT, "
            "updated_at TEXT NOT NULL)"
        )
        old.execute(
            "INSERT INTO deployments VALUES (?,?,?,?,?,?,?)",
            ("dep-old", TWO, "1.0.0", "ready", "[]", None, "2026-09-06T00:00:00+00:00"),
        )

    store = SqliteDeploymentStore(path=path)
    record = store.get("dep-old")

    assert record is not None and record.status == DeploymentStatus.READY
    assert record.a2a_secret == "" and record.declared == ()
    assert record.model_overrides == {}
    store.upsert(DeploymentRecord(**{**record.__dict__, "declared": (ALPHA,), "a2a_secret": "s"}))
    assert store.get("dep-old").declared == (ALPHA,)
    assert [r.deployment_id for r in store.list()] == ["dep-old"]


def test_the_sqlite_store_adds_model_overrides_to_a_database_without_it(tmp_path):
    """#358 이전 DB — `a2a_secret`/`declared` 는 있고 `model_overrides` 만 없다."""
    import sqlite3

    path = tmp_path / "deployments.db"
    with sqlite3.connect(path) as old:
        old.execute(
            "CREATE TABLE deployments (deployment_id TEXT PRIMARY KEY, graph TEXT NOT NULL, "
            "version TEXT NOT NULL, status TEXT NOT NULL, agents TEXT NOT NULL, error TEXT, "
            "updated_at TEXT NOT NULL, a2a_secret TEXT NOT NULL DEFAULT '', "
            "declared TEXT NOT NULL DEFAULT '[]')"
        )
        old.execute(
            "INSERT INTO deployments VALUES (?,?,?,?,?,?,?,?,?)",
            ("dep-old", TWO, "1.0.0", "ready", "[]", None, "t", "s", f'["{ALPHA}"]'),
        )

    store = SqliteDeploymentStore(path=path)
    record = store.get("dep-old")

    assert record is not None and record.model_overrides == {}
    store.upsert(DeploymentRecord(**{**record.__dict__, "model_overrides": {"n0": {"name": "m"}}}))
    assert store.get("dep-old").model_overrides == {"n0": {"name": "m"}}


def test_the_sqlite_store_adds_the_name_table_to_a_database_without_it(tmp_path):
    """#889 이전 DB — 이름 표가 없다. 열면 생기고, 키당 이름 하나 · 이름당 키 하나다."""
    import sqlite3

    path = tmp_path / "deployments.db"
    with sqlite3.connect(path) as old:
        old.execute(
            "CREATE TABLE deployments (deployment_id TEXT PRIMARY KEY, graph TEXT NOT NULL, "
            "version TEXT NOT NULL, status TEXT NOT NULL, agents TEXT NOT NULL, error TEXT, "
            "updated_at TEXT NOT NULL)"
        )

    store = SqliteDeploymentStore(path=path)
    row = NameRow("aaestro-old-name", "dep-old", ALPHA, NameKind.AGENT, "0")

    assert store.ensure_name(row) == "aaestro-old-name"
    # 같은 키는 처음 적은 이름을 돌려준다 — 다른 이름을 주어도 바꾸지 않는다
    assert store.ensure_name(NameRow("aaestro-other", "dep-old", ALPHA, NameKind.AGENT, "0")) == (
        "aaestro-old-name"
    )
    with pytest.raises(AaestroError) as caught:
        store.ensure_name(NameRow("aaestro-old-name", "dep-new", ALPHA, NameKind.AGENT, "0"))
    assert caught.value.code == ErrorCode.RT_010
    assert caught.value.category == ErrorCategory.RUNTIME
    assert not caught.value.retryable
    assert store.name_owner("aaestro-old-name") == row
    assert SqliteDeploymentStore(path=path).names_of("dep-old") == [row], "재시작을 넘지 못했다"

    store.drop_names("dep-old")
    assert store.names_of("dep-old") == []


async def test_teardown_drops_the_names_and_a_lost_deployment_keeps_them(
    workspace, docker, healthy
):
    """#889 — 끝난 배포의 이름은 지운다. LOST 는 다음 해체가 그 이름으로 지우므로 남긴다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    record = await manager.deploy(WIRED)
    assert len(manager.store.names_of(record.deployment_id)) == 2

    docker._remove_failures = 1  # noqa: SLF001 — 첫 제거만 실패한다
    unfinished = await manager.teardown(record.deployment_id)
    assert unfinished.status == DeploymentStatus.LOST
    assert len(manager.store.names_of(record.deployment_id)) == 2

    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED
    assert manager.store.names_of(record.deployment_id) == []


async def test_a_sidecar_stop_that_raises_does_not_skip_the_rest_of_the_teardown(
    workspace, docker, healthy, monkeypatch
):
    """사이드카 정리 하나가 예외를 내도 다른 에이전트 · 신원 회수 · 포트 해제는 계속된다 —
    그 배포는 LOST 로 남아 다음 해체가 다시 본다 (PR #920 리뷰)."""
    with_sidecar(workspace)
    manager = wired_manager(workspace, docker)
    registry = with_access(manager)
    record = await manager.deploy(TWO)
    from aaestro.runtime.sidecars import McpSidecars

    stop, stopped = McpSidecars.stop, []

    async def flaky(self, agent: str, *, deployment: str) -> bool:
        stopped.append(agent)
        if agent == ALPHA:
            raise RuntimeError("table unreachable")
        return await stop(self, agent, deployment=deployment)

    monkeypatch.setattr(McpSidecars, "stop", flaky)

    after = await manager.teardown(record.deployment_id)

    assert after.status == DeploymentStatus.LOST
    assert sorted(stopped) == sorted([ALPHA, BETA])
    for agent in record.agents:
        with pytest.raises(AaestroError):
            registry.identify(agent.access_credential)
    await manager.launcher.stop_all()


def failing_drop(store, times: int = 1) -> list[str]:
    """첫 `times` 번의 이름 표 정리가 실패하는 저장소 — 종결 기록 뒤의 정리 실패를 재현한다."""
    drop, failed = store.drop_names, []

    def flaky(deployment_id: str) -> None:
        if len(failed) < times:
            failed.append(deployment_id)
            raise AaestroError(ErrorCategory.STORAGE, "STOR_003", "names not dropped")
        drop(deployment_id)

    store.drop_names = flaky
    return failed


async def test_a_stopped_deployment_whose_names_were_not_dropped_drops_them_on_teardown(
    workspace, docker, healthy
):
    """STOPPED 를 적은 뒤 이름 정리가 실패해도 해체를 다시 부르면 지운다 (PR #920 리뷰)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    record = await manager.deploy(WIRED)
    failed = failing_drop(manager.store)

    with pytest.raises(AaestroError):
        await manager.teardown(record.deployment_id)
    assert failed == [record.deployment_id]
    assert manager.get(record.deployment_id).status == DeploymentStatus.STOPPED
    assert len(manager.store.names_of(record.deployment_id)) == 2

    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED
    assert manager.store.names_of(record.deployment_id) == []


# --- 배포의 모델 override (#358) ----------------------------------------------------


async def test_deploy_records_the_model_overrides_as_declared(tmp_path, manager):
    manager.store = SqliteDeploymentStore(path=str(tmp_path / "dep.db"))

    record = await manager.deploy(
        TWO,
        model_overrides={
            "n0": ModelOverride(name="claude-haiku-4-5"),
            "n1": ModelOverride.model_validate({"effort": None}),
        },
    )

    # 명시하지 않은 키는 싣지 않는다 — 다시 입힐 때 아래 계층을 지우면 안 된다
    expected = {"n0": {"name": "claude-haiku-4-5"}, "n1": {"effort": None}}
    assert record.model_overrides == expected
    reopened = SqliteDeploymentStore(path=str(tmp_path / "dep.db"))
    assert reopened.get(record.deployment_id).model_overrides == expected
    await manager.launcher.stop_all()


async def test_deploy_without_overrides_records_an_empty_map(manager):
    record = await manager.deploy(TWO)

    assert record.model_overrides == {}
    await manager.launcher.stop_all()


async def test_a_model_override_for_an_unknown_node_launches_nothing(manager, docker):
    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(TWO, model_overrides={"ghost": ModelOverride(name="m")})

    assert excinfo.value.code == ErrorCode.VAL_002
    assert docker.created == []
    assert manager.deployments() == []


async def test_validation_sees_the_deployment_overrides(manager, docker):
    """override 를 검증 **전에** 입히지 않으면 manifest 밖 provider 로의 교체가 통과한다."""
    override = ModelOverride(provider="openai-compat", name="gpt-5")

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(TWO, model_overrides={"n0": override})

    assert excinfo.value.code == ErrorCode.VAL_001
    assert any("provider" in f for f in excinfo.value.details["findings"])
    assert docker.created == []


# --- 배포 게이트: 굽지 않은 커스텀 에이전트는 기동하지 않는다 (#266) ----------------------


class FakeImages:
    """빌드 단계의 두 질문만 답한다 — 조립과 굽기는 `test_images.py` 소관."""

    def __init__(self, custom: set[str], records: dict[str, BuildRecord] | None = None) -> None:
        self.custom = custom
        self.records = records or {}

    def needs_build(self, agent: str, version: str) -> bool:
        return agent in self.custom

    def record_of(self, agent: str, version: str) -> BuildRecord | None:
        return self.records.get(agent)


def built(agent: str, status: BuildStatus = BuildStatus.BUILT) -> BuildRecord:
    return BuildRecord(
        agent=agent,
        version="0.1.0",
        status=status,
        image=f"aaestro/agent-{agent}:0.1.0",
        error="COPY failed" if status is BuildStatus.FAILED else None,
    )


def image_of(docker: TrackingDocker, agent: str) -> str:
    for created in docker.created:
        if is_container(created, agent):
            return created["image"]
    raise AssertionError(f"{agent} was not created")


@pytest.mark.parametrize(
    ("records", "status"),
    [
        ({}, None),
        ({ALPHA: built(ALPHA, BuildStatus.FAILED)}, BuildStatus.FAILED),
        ({ALPHA: built(ALPHA, BuildStatus.BUILDING)}, BuildStatus.BUILDING),
    ],
    ids=["never-built", "failed", "still-building"],
)
async def test_an_unbuilt_custom_agent_is_refused_before_anything_starts(
    manager, docker, records, status
):
    """배포가 대신 굽지 않는다 (02 Lifecycle 1) — 굽힌 적 없거나 실패했거나 굽는 중이면 거절."""
    manager.images = FakeImages({ALPHA}, records)

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(TWO)

    assert excinfo.value.code == ErrorCode.RT_012
    assert excinfo.value.agent == ALPHA
    assert excinfo.value.details["build_status"] == status
    assert excinfo.value.details["image"] == f"aaestro/agent-{ALPHA}:0.1.0"
    assert docker.created == [], "거절된 배포가 컨테이너를 띄웠다"
    assert manager.deployments() == [], "거절은 실패한 배포가 아니라 시작되지 않은 배포다"


async def test_a_built_record_under_another_tag_is_refused_before_anything_starts(manager, docker):
    """상태가 `built` 여도 기록의 태그가 띄울 태그와 다르면 기동 전에 거절한다 (#383)."""
    stale = BuildRecord(
        agent=ALPHA,
        version="0.1.0",
        status=BuildStatus.BUILT,
        image=f"old-prefix/agent-{ALPHA}:0.1.0",
    )
    manager.images = FakeImages({ALPHA}, {ALPHA: stale})

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(TWO)

    assert excinfo.value.code == ErrorCode.RT_012
    assert excinfo.value.agent == ALPHA
    assert excinfo.value.details["image"] == f"aaestro/agent-{ALPHA}:0.1.0"
    assert excinfo.value.details["recorded_image"] == f"old-prefix/agent-{ALPHA}:0.1.0"
    assert excinfo.value.details["build_status"] == BuildStatus.BUILT
    assert docker.created == [], "거절된 배포가 컨테이너를 띄웠다"
    assert manager.deployments() == [], "거절은 실패한 배포가 아니라 시작되지 않은 배포다"


async def test_a_built_custom_agent_runs_its_baked_image(manager, docker):
    """빌드 후에는 배포되고, 매니페스트가 아니라 **구운 태그**로 돈다."""
    manager.images = FakeImages({ALPHA}, {ALPHA: built(ALPHA)})

    record = await manager.deploy(TWO)

    assert record.status == DeploymentStatus.READY
    assert image_of(docker, ALPHA) == f"aaestro/agent-{ALPHA}:0.1.0"
    await manager.launcher.stop_all()


async def test_a_declarative_agent_needs_no_build(manager, docker):
    """재료가 없으면 base 이미지 + 선언 마운트 그대로다 (#243) — 빌드를 요구하지 않는다."""
    manager.images = FakeImages({ALPHA}, {ALPHA: built(ALPHA)})

    await manager.deploy(TWO)

    assert image_of(docker, BETA) == DEFAULT_BASE_IMAGE
    await manager.launcher.stop_all()


async def test_a_manifest_naming_another_image_is_refused(manager, docker, workspace):
    """두 곳이 다른 이미지를 가리키면 무엇이 도는지 알 수 없다."""
    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"]["image"] = "aaestro/agent-something-else:0.1.0"
    write(workspace / "agents" / ALPHA / "manifest.yaml", doc)
    manager.images = FakeImages({ALPHA}, {ALPHA: built(ALPHA)})

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(TWO)

    assert excinfo.value.code == ErrorCode.VAL_002
    assert excinfo.value.details == {
        "declared": "aaestro/agent-something-else:0.1.0",
        "built": f"aaestro/agent-{ALPHA}:0.1.0",
    }
    assert docker.created == []


async def test_a_manifest_naming_the_built_tag_is_accepted(manager, docker, workspace):
    """같은 태그를 적어 둔 기존 매니페스트(claude-code)는 그대로 통과한다."""
    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"]["image"] = f"aaestro/agent-{ALPHA}:0.1.0"
    write(workspace / "agents" / ALPHA / "manifest.yaml", doc)
    manager.images = FakeImages({ALPHA}, {ALPHA: built(ALPHA)})

    record = await manager.deploy(TWO)

    assert record.status == DeploymentStatus.READY
    await manager.launcher.stop_all()


async def test_a_restart_after_reattach_keeps_the_baked_image(workspace, docker, healthy):
    """재부착한 컨테이너가 다시 세워질 때 base 이미지로 떨어지면 커스텀 실행기가 사라진다."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    images = FakeImages({ALPHA}, {ALPHA: built(ALPHA)})
    first = wired_manager(workspace, docker, store)
    first.images = images
    await first.deploy(WIRED)

    second = wired_manager(workspace, docker, store)
    second.images = images
    await second.reattach()

    assert second.launcher.launched[launched_key(second.launcher, ALPHA, 0)].restart_args[
        "image"
    ] == (f"aaestro/agent-{ALPHA}:0.1.0")
    assert (
        second.launcher.launched[launched_key(second.launcher, BETA, 0)].restart_args["image"]
        == DEFAULT_BASE_IMAGE
    )
    await second.launcher.stop_all()


async def test_a_restart_judges_the_group_quota_the_catalog_declares_now(
    manager, docker, workspace
):
    """기동 때의 그룹을 쥐면 그 뒤 늘린 quota 가 재시작에 닿지 않아 alpha 가 Failed 로 끝난다."""
    quota_workspace(workspace)
    global_group = yaml.safe_load((workspace / "groups" / "global.yaml").read_text("utf-8"))
    global_group["spec"]["quotas"] = {"cpu": "1.0"}
    write(workspace / "groups" / "global.yaml", global_group)
    # 배포 검증은 카탈로그의 그룹 멤버 전부를 센다 — beta 는 quota 를 늘린 뒤에 선언한다
    (workspace / "agents" / BETA / "manifest.yaml").unlink()
    await manager.deploy(FIRST)
    global_group["spec"]["quotas"] = {"cpu": "2.0"}
    write(workspace / "groups" / "global.yaml", global_group)
    sized(workspace, BETA, "1.0")
    await manager.deploy(SECOND)
    alpha = manager.launcher.launched[launched_key(manager.launcher, ALPHA, 0)]
    # deploy 가 안쪽 태스크를 기다리며 한 바퀴 더 양보해 감시가 먼저 돈다 — 재시작 대기 중에
    # Ready 로 되돌려 교체가 건너뛰어진다 (감시를 떼지 않으면 결정적으로 실패한다, #907)
    await manager.launcher._unwatch(alpha)
    alpha.lifecycle.record_health(healthy=False, threshold=1)
    manager.launcher.restart_sleep = NoSleep()

    await manager.launcher._restart(alpha)

    assert (
        manager.launcher.launched[launched_key(manager.launcher, ALPHA, 0)].lifecycle.state
        is not AgentState.FAILED
    )
    assert len(docker.created) == 3
    await manager.launcher.stop_all()


async def test_reattach_restarts_with_the_image_that_was_deployed(workspace, docker, healthy):
    """재부착은 **실제로 배포된** 이미지로 다시 세운다 — 지금 스토어에서 다시 유도하지 않는다.

    재시작한 control plane 이 재료 스토어 없이 떴다면 유도 결과가 None 이 되고, 다음 health
    재시작이 base 이미지로 떨어져 커스텀 실행기가 조용히 사라진다.
    """
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    first.images = FakeImages({ALPHA}, {ALPHA: built(ALPHA)})
    await first.deploy(WIRED)

    second = wired_manager(workspace, docker, store)
    second.images = None  # 재료·빌드 스토어가 설정되지 않은 채 재시작했다
    await second.reattach()

    assert second.launcher.launched[launched_key(second.launcher, ALPHA, 0)].restart_args[
        "image"
    ] == (f"aaestro/agent-{ALPHA}:0.1.0")
    await second.launcher.stop_all()


# --- 에이전트 신원 (#277) ------------------------------------------------------------


def with_access(manager: DeploymentManager) -> AccessRegistry:
    from aaestro.access.store import InMemoryAccessStore

    registry = AccessRegistry(store=InMemoryAccessStore(), catalog=manager.catalog)
    manager.access = registry
    return registry


async def test_each_deployed_agent_carries_its_own_identity(manager, docker):
    registry = with_access(manager)

    record = await manager.deploy(TWO)

    credentials = {a.name: a.access_credential for a in record.agents}
    for name, credential in credentials.items():
        created = next(c for c in docker.created if is_container(c, name))
        assert created["environment"][ACCESS_CREDENTIAL_ENV] == credential
        assert registry.identify(credential) == name
    assert len(set(credentials.values())) == 2, "에이전트끼리 신원을 공유하면 서로를 사칭한다"
    await manager.launcher.stop_all()


async def test_tearing_down_revokes_the_identities(manager):
    registry = with_access(manager)
    record = await manager.deploy(TWO)

    await manager.teardown(record.deployment_id)

    for agent in record.agents:
        with pytest.raises(AaestroError) as exc_info:
            registry.identify(agent.access_credential)
        assert exc_info.value.code == ErrorCode.ACC_001


async def test_a_rolled_back_deployment_leaves_no_live_identity(workspace, healthy):
    """되감긴 배포의 신원이 살아 있으면 없는 컨테이너 이름으로 강제 지점을 통과한다."""
    failing = TrackingDocker(start_error=RuntimeError("no room"))
    catalog = Catalog.under(workspace)
    manager = DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=AgentLauncher(engine=DockerEngine(client=failing)),
        store=InMemoryDeploymentStore(),
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )
    registry = with_access(manager)

    with pytest.raises(AaestroError):
        await manager.deploy(TWO)

    identities = list(registry.store._identities.values())  # noqa: SLF001
    assert identities, "신원이 발급되지 않았다 — 되감기 확인이 공허하다"
    assert all(identity.revoked_at is not None for identity in identities)


async def test_reattach_reinjects_the_recorded_identity(workspace, docker, healthy):
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    with_access(first)
    record = await first.deploy(WIRED)

    second = wired_manager(workspace, docker, store)
    second.access = first.access
    await second.reattach()

    beta = next(a for a in record.agents if a.name == BETA)
    assert second.launcher.launched[launched_key(second.launcher, BETA, 0)].restart_args["secrets"][
        ACCESS_CREDENTIAL_ENV
    ] == (beta.access_credential)
    await second.launcher.stop_all()


async def test_without_a_registry_no_identity_is_injected(manager, docker):
    record = await manager.deploy(TWO)

    assert all(ACCESS_CREDENTIAL_ENV not in c["environment"] for c in docker.created)
    assert all(a.access_credential == "" for a in record.agents)
    await manager.launcher.stop_all()


# --- 리뷰 반영 (#288) --------------------------------------------------------------


async def test_a_replaced_container_keeps_its_identity_in_the_record(manager):
    """조회가 기록을 새 컨테이너로 맞출 때 신원을 비우면, 다음 재시작은 신원 없이 선다."""
    with_access(manager)
    record = await manager.deploy(TWO)
    before = next(a for a in record.agents if a.name == ALPHA)
    launched = manager.launcher.launched[launched_key(manager.launcher, ALPHA, 0)]
    launched.lifecycle.transition(AgentState.UNHEALTHY)
    await manager.launcher._replace(launched)  # noqa: SLF001 — 재시작 경로를 직접 태운다

    after = next(a for a in manager.get(record.deployment_id).agents if a.name == ALPHA)

    assert after.container_id != before.container_id, "교체가 일어나지 않아 확인이 공허하다"
    assert after.access_credential == before.access_credential != ""
    assert after.token == before.token
    await manager.launcher.stop_all()


async def test_a_failing_stop_still_revokes_the_identities(manager, monkeypatch):
    registry = with_access(manager)
    record = await manager.deploy(TWO)

    async def refuse(name: str, *, deployment: str) -> None:
        raise RuntimeError("docker went away")

    monkeypatch.setattr(manager.launcher, "stop", refuse)
    with pytest.raises(RuntimeError):
        await manager.teardown(record.deployment_id)

    for agent in record.agents:
        with pytest.raises(AaestroError) as exc_info:
            registry.identify(agent.access_credential)
        assert exc_info.value.code == ErrorCode.ACC_001


async def test_reattach_revokes_identities_of_a_deployment_interrupted_while_starting(
    workspace, docker, healthy
):
    """기동 도중 control plane 이 죽으면 기록은 STARTING 에 남고 신원은 어디에도 붙지 않는다."""
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    registry = with_access(first)
    credential = registry.issue_identity(ALPHA, "dep-interrupted")
    store.upsert(
        DeploymentRecord(
            deployment_id="dep-interrupted",
            graph=TWO,
            version="1.0.0",
            status=DeploymentStatus.STARTING,
        )
    )

    second = wired_manager(workspace, docker, store)
    second.access = registry
    await second.reattach()

    with pytest.raises(AaestroError) as exc_info:
        registry.identify(credential)
    assert exc_info.value.code == ErrorCode.ACC_001


def test_the_manifest_env_names_what_agentd_reads():
    """runtime 이 주입하는 env 이름과 agentd 가 읽는 이름이 어긋나면 base 기본값으로 떨어진다."""
    from aaestro.agentd.__main__ import MANIFEST_ENV as AGENTD_MANIFEST_ENV
    from aaestro.runtime.deployments import MANIFEST_ENV

    assert MANIFEST_ENV == AGENTD_MANIFEST_ENV


# --- 메모리 신원 (#278) --------------------------------------------------------------


async def test_with_a_registry_the_memory_token_is_the_agent_identity(workspace, docker, healthy):
    """정적 메모리 토큰으로 되돌아가면 레지스트리 회수가 닿지 않는 뒷문이 된다."""
    from aaestro.memory.client import MEMORY_TOKEN_ENV

    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    manager = wired_manager(workspace, docker, store)
    manager.memory_url = "http://memory:8090"
    manager.memory_tokens = {ALPHA: "static", BETA: "static"}
    with_access(manager)

    record = await manager.deploy(WIRED)

    for agent in record.agents:
        assert env_of(docker, agent.name)[MEMORY_TOKEN_ENV] == agent.access_credential != "static"
    again = wired_manager(workspace, docker, store)
    again.memory_url, again.memory_tokens, again.access = (
        manager.memory_url,
        manager.memory_tokens,
        manager.access,
    )
    await again.reattach()
    beta = next(a for a in record.agents if a.name == BETA)
    assert (
        again.launcher.launched[launched_key(again.launcher, BETA, 0)].restart_args["memory"].token
        == beta.access_credential
    )
    await manager.launcher.stop_all()
    await again.launcher.stop_all()


async def test_each_identity_records_the_graph_it_was_deployed_in(manager):
    """A2A 선언 판정은 호출자가 지금 배포된 그래프의 connections 를 본다 (#281)."""
    registry = with_access(manager)

    await manager.deploy(TWO)

    assert registry.store.live_graphs(ALPHA) == frozenset({TWO})
    await manager.launcher.stop_all()


async def test_registry_mode_gives_agents_the_registry_address_and_no_shared_secret(
    workspace, docker, healthy
):
    """공유 서명 키는 그래프의 모든 에이전트가 쥐어 누구든 다른 에이전트 행세를 한다 (#281)."""
    from aaestro.access.client import ACCESS_URL_ENV

    wired_workspace(workspace)
    # 레지스트리 모드는 토큰 모드 opt-in 없이 뜬다 (#415)
    manager = wired_manager(workspace, docker, allow_token_mode=False)
    with_access(manager)
    manager.access_url = "http://control-plane:8700"

    record = await manager.deploy(WIRED)

    for agent in (ALPHA, BETA):
        env = env_of(docker, agent)
        assert A2A_SECRET_ENV not in env, "레지스트리 모드에 공유 서명 키가 들어갔다"
        assert ALLOW_TOKEN_MODE_ENV not in env
        assert env[ACCESS_URL_ENV] == "http://control-plane:8700"
        assert env[A2A_EDGES_ENV] == f"{BETA}>{ALPHA}", "호출자 쪽 편의 검사는 그대로 쓴다"
    assert record.status == "ready"
    await manager.launcher.stop_all()


def budgeted_workspace(workspace: Path) -> None:
    """beta → alpha 연결에 응답 예산이 있다 (#372)."""
    wired_workspace(workspace)
    graph = graph_doc(WIRED, [ALPHA, BETA])
    graph["spec"]["connections"] = [
        {
            "caller": "n1",
            "callee": "n0",
            "response_budget": {"tokens": 100, "overflow": "truncate"},
        }
    ]
    write(workspace / "graphs" / f"{WIRED}.yaml", graph)


async def test_the_callee_of_a_budgeted_connection_gets_the_caller_marker(
    workspace, docker, healthy
):
    """예산 값은 싣지 않는다 — 피호출자는 어느 호출자의 응답을 control plane 에 넘길지만 안다."""
    budgeted_workspace(workspace)
    manager = wired_manager(workspace, docker, allow_token_mode=False)
    with_access(manager)
    manager.access_url = "http://control-plane:8700"

    await manager.deploy(WIRED)

    assert env_of(docker, ALPHA)[A2A_BUDGETED_ENV] == BETA
    assert A2A_BUDGETED_ENV not in env_of(docker, BETA)
    await manager.launcher.stop_all()


async def test_an_unbudgeted_connection_carries_no_marker(workspace, docker, healthy):
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker, allow_token_mode=False)
    with_access(manager)
    manager.access_url = "http://control-plane:8700"

    await manager.deploy(WIRED)

    assert A2A_BUDGETED_ENV not in env_of(docker, ALPHA)
    await manager.launcher.stop_all()


async def test_reattach_without_the_registry_does_not_rebuild_a_budgeted_deployment(
    workspace, docker, healthy
):
    """레지스트리 없이 재시작한 control plane 이 표식 없이 다시 세우면 원본이 간다 (#372)."""
    budgeted_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store, allow_token_mode=False)
    with_access(first)
    first.access_url = "http://control-plane:8700"
    await first.deploy(WIRED)
    created = len(docker.created)

    second = wired_manager(workspace, docker, store, allow_token_mode=True)
    touched = await second.reattach()

    assert [r.status for r in touched] == [DeploymentStatus.LOST]
    assert "response_budget" in (touched[0].error or "")
    assert second.launcher.launched == {}
    assert len(docker.created) == created
    await first.launcher.stop_all()


async def test_token_mode_refuses_a_response_budget_before_any_container(
    workspace, docker, healthy
):
    """토큰 모드의 호출자 이름은 확인되지 않아 예산을 적용할 수 없다 — 조용히 빼지 않는다."""
    budgeted_workspace(workspace)
    manager = wired_manager(workspace, docker, allow_token_mode=True)

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(WIRED)

    assert caught.value.code == ErrorCode.VAL_002
    assert caught.value.details == {"graph": WIRED, "connections": ["n1>n0"]}
    assert docker.created == []


# --- 권한 에이전트 (#279) ------------------------------------------------------------------


async def test_a_running_permission_agent_becomes_a_peer_of_every_later_deployment(
    workspace, docker, healthy
):
    """권한 에이전트는 다른 배포에 있다 — 떠 있으면 레지스트리 모드의 모두가 요청할 수 있다."""
    from aaestro.access.client import ACCESS_URL_ENV

    wired_workspace(workspace)
    steward_doc = agent_doc(PERMISSION_AGENT)
    steward_doc["spec"]["a2a"] = {"enabled": True}
    write(workspace / "agents" / PERMISSION_AGENT / "manifest.yaml", steward_doc)
    write(workspace / "graphs" / f"{PERMISSIONS}.yaml", graph_doc(PERMISSIONS, [PERMISSION_AGENT]))

    manager = wired_manager(workspace, docker)
    registry = with_access(manager)
    registry.stewards = frozenset({PERMISSION_AGENT})
    manager.access_url = "http://control-plane:8700"

    permissions = await manager.deploy(PERMISSIONS)
    port = manager.launcher.launched[launched_key(manager.launcher, PERMISSION_AGENT, 0)].a2a_port
    await manager.deploy(WIRED)

    for agent in (ALPHA, BETA):
        env = env_of(docker, agent)
        assert f"{agent}>{PERMISSION_AGENT}" in env[A2A_EDGES_ENV].split(",")
        steward = container_name(permissions.deployment_id, PERMISSION_AGENT, 0)
        assert f"{PERMISSION_AGENT}={steward}:{port}" in env[A2A_PEERS_ENV].split(",")
        assert ACCESS_URL_ENV in env
    steward_env = env_of(docker, PERMISSION_AGENT)
    assert f"{PERMISSION_AGENT}>{PERMISSION_AGENT}" not in steward_env.get(A2A_EDGES_ENV, ""), (
        "자기 자신을 peer 로"
    )
    await manager.launcher.stop_all()


@pytest.mark.parametrize("how", ["stopped_replica", "unready_deployment"])
async def test_a_stopped_or_unready_permission_agent_is_not_wired(workspace, docker, healthy, how):
    """제거에 실패해 Stopped 로 남은 레플리카 · READY 가 아닌 배포의 권한 에이전트 포트는 닿지
    않는다 — READY 배포의 정지되지 않은 레플리카만 peer 가 된다 (#476)."""
    wired_workspace(workspace)
    steward_doc = agent_doc(PERMISSION_AGENT)
    steward_doc["spec"]["a2a"] = {"enabled": True}
    write(workspace / "agents" / PERMISSION_AGENT / "manifest.yaml", steward_doc)
    write(workspace / "graphs" / f"{PERMISSIONS}.yaml", graph_doc(PERMISSIONS, [PERMISSION_AGENT]))
    manager = wired_manager(workspace, docker)
    registry = with_access(manager)
    registry.stewards = frozenset({PERMISSION_AGENT})
    manager.access_url = "http://control-plane:8700"

    first = await manager.deploy(PERMISSIONS)
    second = await manager.deploy(PERMISSIONS)
    # 배포 id 순으로 앞선 쪽을 막아야 "첫 것을 고른다" 와 갈린다
    blocked, live = sorted([first, second], key=lambda r: r.deployment_id)
    if how == "stopped_replica":
        await manager.launcher.release(
            PERMISSION_AGENT, deployment=blocked.deployment_id, replica=0
        )
    else:
        manager.store.upsert(dataclasses.replace(blocked, status=DeploymentStatus.LOST))

    peers = await manager._running_stewards()

    port = manager.launcher.launched[live.deployment_id, PERMISSION_AGENT, 0].a2a_port
    steward = container_name(live.deployment_id, PERMISSION_AGENT, 0)
    assert peers == {PERMISSION_AGENT: [f"{steward}:{port}"]}
    await manager.launcher.stop_all()


async def test_without_the_registry_address_no_permission_agent_is_wired(
    workspace, docker, healthy
):
    """표 없이 부를 수 없다 — 레지스트리 모드가 아니면 권한 에이전트를 잇지 않는다."""
    wired_workspace(workspace)
    steward_doc = agent_doc(PERMISSION_AGENT)
    steward_doc["spec"]["a2a"] = {"enabled": True}
    write(workspace / "agents" / PERMISSION_AGENT / "manifest.yaml", steward_doc)
    write(workspace / "graphs" / f"{PERMISSIONS}.yaml", graph_doc(PERMISSIONS, [PERMISSION_AGENT]))
    manager = wired_manager(workspace, docker)
    registry = with_access(manager)
    registry.stewards = frozenset({PERMISSION_AGENT})

    await manager.deploy(PERMISSIONS)
    await manager.deploy(WIRED)

    assert PERMISSION_AGENT not in env_of(docker, ALPHA).get(A2A_EDGES_ENV, "")
    await manager.launcher.stop_all()


# --- 이그레스 프록시 (#293) ------------------------------------------------------------


async def test_with_an_egress_proxy_agents_get_no_model_key_and_go_out_through_the_proxy(
    manager, docker
):
    """프록시가 키를 주입한다 — 에이전트 env 에 키가 있으면 회수가 재배포 없이는 안 된다."""
    from urllib.parse import urlsplit

    from aaestro.runtime.deployments import EgressEndpoints

    with_access(manager)
    manager.egress = EgressEndpoints(
        connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081"
    )
    manager.agent_env = {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}
    manager.proxy_transport = proxy_answering("anthropic")

    record = await manager.deploy(TWO)

    for agent in record.agents:
        env = env_of(docker, agent.name)
        assert "k" not in env.values(), "모델 API 키가 컨테이너에 들어갔다"
        assert env["ANTHROPIC_API_KEY"] == agent.access_credential, "키 자리에는 신원을 싣는다"
        assert env["ANTHROPIC_BASE_URL"] == "http://aaestro-egress:8081/anthropic"
        proxy = urlsplit(env["HTTPS_PROXY"])
        assert (proxy.hostname, proxy.port, proxy.username) == ("aaestro-egress", 8080, agent.name)
        assert proxy.password == agent.access_credential
        assert env["https_proxy"] == env["HTTPS_PROXY"]
        assert "HTTP_PROXY" not in env, "사설 네트워크의 http 서비스까지 프록시로 보내면 안 된다"
    await manager.launcher.stop_all()


async def test_without_an_egress_proxy_the_model_key_is_injected_as_before(manager, docker):
    record = await manager.deploy(TWO)

    assert all(env_of(docker, a.name)["ANTHROPIC_API_KEY"] == "k" for a in record.agents)
    await manager.launcher.stop_all()


def test_a_proxy_terminated_key_never_leaves_even_without_an_identity_override(manager):
    """배선이 신원으로 덮어쓰지 않아도 프록시가 종단하는 키는 에이전트 env 로 나가지 않는다."""
    from aaestro.runtime.deployments import EgressEndpoints, Provision

    manager.egress = EgressEndpoints(
        connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081"
    )
    manifest = manager.catalog.agent(ALPHA)

    env = manager._env_for(manifest, Provision(env={}, mounts=(), a2a_port=None, image=None), "dep")  # noqa: SLF001

    assert "ANTHROPIC_API_KEY" not in env


def test_the_openai_compat_key_never_reaches_the_container_through_the_allowlist(manager):
    """실 키는 프록시만 쥔다 — manifest 가 allowlist 에 올려도 컨테이너로 가지 않는다 (#361)."""
    from aaestro.core.manifest import AgentManifest
    from aaestro.runtime.deployments import EgressEndpoints, Provision

    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"] = {"env_allowlist": ["ANTHROPIC_API_KEY", "OPENAI_COMPAT_API_KEY"]}
    manifest = AgentManifest.model_validate(doc)
    manager.secrets = FakeSecretSource(
        local={ALPHA: {"ANTHROPIC_API_KEY": "k", "OPENAI_COMPAT_API_KEY": "sk-real-compat"}}
    )
    provision = Provision(env={}, mounts=(), a2a_port=None, image=None)

    plain = manager._env_for(manifest, provision, "dep")  # noqa: SLF001
    manager.egress = EgressEndpoints(
        connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081"
    )
    proxied = manager._env_for(manifest, provision, "dep")  # noqa: SLF001

    assert plain["OPENAI_COMPAT_API_KEY"] == "sk-real-compat", "프록시가 없으면 직접 붙는다"
    assert "OPENAI_COMPAT_API_KEY" not in proxied
    assert "sk-real-compat" not in proxied.values()


def test_the_provider_key_pools_never_reach_the_container_through_the_allowlist(manager):
    """자격 풀도 프록시만 쥔다 — 복수 키 이름을 allowlist 에 올려도 컨테이너로 안 간다 (#360)."""
    from aaestro.core.manifest import AgentManifest
    from aaestro.runtime.deployments import EgressEndpoints, Provision

    pools = {"ANTHROPIC_API_KEYS": "sk-a1,sk-a2", "OPENAI_COMPAT_API_KEYS": "sk-c1,sk-c2"}
    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"] = {"env_allowlist": list(pools)}
    manifest = AgentManifest.model_validate(doc)
    manager.secrets = FakeSecretSource(local={ALPHA: pools})
    provision = Provision(env={}, mounts=(), a2a_port=None, image=None)

    plain = manager._env_for(manifest, provision, "dep")  # noqa: SLF001
    manager.egress = EgressEndpoints(
        connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081"
    )
    proxied = manager._env_for(manifest, provision, "dep")  # noqa: SLF001

    assert plain["ANTHROPIC_API_KEYS"] == "sk-a1,sk-a2", "프록시가 없으면 allowlist 대로 붙는다"
    assert not set(pools) & set(proxied)
    assert not set(pools.values()) & set(proxied.values())


def test_the_proxy_wiring_puts_the_identity_in_the_openai_compat_key_slot():
    """anthropic 과 같은 방식 — 주소는 프록시 종단 창구, 키 자리는 에이전트 신원."""
    from aaestro.runtime.deployments import EgressEndpoints

    env = EgressEndpoints(
        connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081/"
    ).env_for(ALPHA, "cred")

    assert env["OPENAI_COMPAT_BASE_URL"] == "http://aaestro-egress:8081/openai-compat"
    assert env["OPENAI_COMPAT_API_KEY"] == "cred" == env["ANTHROPIC_API_KEY"]


def test_a_remote_mcp_credential_stays_with_the_proxy(manager):
    """원격 MCP 서버 자격은 프록시가 붙인다 — 에이전트 env 에 있으면 회수가 재배포 없이 안 된다."""
    from aaestro.core.manifest import AgentManifest
    from aaestro.runtime.deployments import EgressEndpoints, Provision

    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"] = {"env_allowlist": ["ANTHROPIC_API_KEY", "CORP_TOKEN", "LOCAL_TOKEN"]}
    doc["spec"]["mcp"] = {
        "servers": [
            {
                "name": "corp",
                "transport": "streamable-http",
                "url": "https://mcp.example.com/mcp",
                "auth": {"type": "bearer", "token_env": "CORP_TOKEN"},
            },
            {
                "name": "local",
                "transport": "stdio",
                "command": ["mcp-local"],
                "env_allowlist": ["LOCAL_TOKEN"],
            },
        ]
    }
    manifest = AgentManifest.model_validate(doc)
    manager.secrets = FakeSecretSource(
        local={ALPHA: {"ANTHROPIC_API_KEY": "k", "CORP_TOKEN": "corp", "LOCAL_TOKEN": "local"}}
    )
    provision = Provision(env={}, mounts=(), a2a_port=None, image=None)

    plain = manager._env_for(manifest, provision, "dep")  # noqa: SLF001
    manager.egress = EgressEndpoints(
        connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081"
    )
    proxied = manager._env_for(manifest, provision, "dep")  # noqa: SLF001

    assert plain["CORP_TOKEN"] == "corp", "프록시가 없으면 에이전트가 직접 붙는다"
    assert "CORP_TOKEN" not in proxied
    assert proxied["LOCAL_TOKEN"] == "local", "stdio 서버의 자격은 컨테이너 안에서 쓴다"


def test_agent_env_cannot_smuggle_a_proxy_held_credential(manager):
    """agent_env 의 원격 MCP 토큰 이름도 프록시가 있으면 컨테이너 · 사이드카 env 로 안 나간다."""
    from aaestro.core.manifest import AgentManifest
    from aaestro.runtime.deployments import EgressEndpoints, Provision
    from aaestro.runtime.sidecars import sidecar_env

    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"] = {"env_allowlist": ["CORP_SEARCH_BEARER"]}
    doc["spec"]["mcp"] = {
        "servers": [
            {
                "name": "corp",
                "transport": "streamable-http",
                "url": "https://mcp.example.com/mcp",
                "auth": {"type": "bearer", "token_env": "CORP_SEARCH_BEARER"},
            },
            {
                "name": "browser",
                "transport": "streamable-http",
                "sidecar": {"image": "mcp/search:0.3.0"},
                "env_allowlist": ["CORP_SEARCH_BEARER"],
            },
        ]
    }
    manifest = AgentManifest.model_validate(doc)
    manager.agent_env = {"CORP_SEARCH_BEARER": "t", "OTHER_URL": "http://x"}
    manager.secrets = FakeSecretSource(local={ALPHA: {"CORP_SEARCH_BEARER": "t"}})
    manager.egress = EgressEndpoints(
        connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081"
    )
    provision = Provision(env={}, mounts=(), a2a_port=None, image=None)

    env = manager._env_for(manifest, provision, "dep")  # noqa: SLF001

    assert "CORP_SEARCH_BEARER" not in env
    assert env["OTHER_URL"] == "http://x"
    assert "CORP_SEARCH_BEARER" not in sidecar_env(manifest.spec.mcp.servers[1], env)


# --- 구독 직결 (#1099) ---------------------------------------------------------------

OVERRIDING_KEYS = {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"}


def subscription_manifest(*, credential: str = "subscription"):
    from aaestro.core.manifest import AgentManifest

    doc = agent_doc(ALPHA)
    doc["spec"]["model"]["credential"] = credential
    doc["spec"]["entrypoint"] = "agent:Custom"
    doc["spec"]["runtime"] = {
        "env_allowlist": ["CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"]
    }
    return AgentManifest.model_validate(doc)


def subscription_env(manager, manifest, *, proxied: bool) -> dict[str, str]:
    from aaestro.runtime.deployments import EgressEndpoints, Provision

    manager.agent_env = {"ANTHROPIC_BASE_URL": "https://api.anthropic.com", "OTHER_URL": "x"}
    manager.secrets = FakeSecretSource(
        local={
            ALPHA: {
                "CLAUDE_CODE_OAUTH_TOKEN": "oauth",
                "ANTHROPIC_AUTH_TOKEN": "bearer",
                "ANTHROPIC_API_KEY": "k",
            }
        }
    )
    wiring: dict[str, str] = {}
    if proxied:
        manager.egress = EgressEndpoints(
            connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081"
        )
        wiring = manager.egress.env_for(ALPHA, "cred")
    provision = Provision(env=wiring, mounts=(), a2a_port=None, image=None)
    return manager._env_for(manifest, provision, "dep")  # noqa: SLF001


@pytest.mark.parametrize("proxied", [True, False])
def test_a_subscription_agent_gets_its_token_and_no_key_that_overrides_it(manager, proxied):
    """키 · base URL 이 하나라도 남으면 Claude Code 가 구독 대신 그것을 쓴다."""
    env = subscription_env(manager, subscription_manifest(), proxied=proxied)

    assert not OVERRIDING_KEYS & set(env)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth"
    assert env["OTHER_URL"] == "x"
    if proxied:
        assert env["HTTPS_PROXY"].endswith("@aaestro-egress:8080"), "CONNECT 판정은 그대로다"


def test_an_agent_without_the_subscription_keeps_its_wiring(manager):
    env = subscription_env(manager, subscription_manifest(credential="proxy"), proxied=True)

    assert env["ANTHROPIC_API_KEY"] == "cred", "키 자리에는 신원을 싣는다"
    assert env["ANTHROPIC_BASE_URL"] == "http://aaestro-egress:8081/anthropic"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "bearer"


def test_a_subscription_agent_is_not_checked_against_the_proxy_upstreams(manager):
    """프록시가 anthropic 을 중계하지 않아도 구독 에이전트는 배포된다 — 선언 안 한 쪽은 거절."""
    from aaestro.runtime.deployments import _check_proxy_upstreams

    topology = manager.catalog.graph(TWO)
    relayed = (frozenset({"openai-compat"}), frozenset())

    _check_proxy_upstreams(topology, [subscription_manifest()], relayed)
    with pytest.raises(AaestroError) as caught:
        _check_proxy_upstreams(topology, [subscription_manifest(credential="proxy")], relayed)

    assert caught.value.code == ErrorCode.VAL_002


def test_the_proxy_wiring_points_remote_mcp_at_the_termination():
    from aaestro.protocols.mcp.transport import MCP_PROXY_URL_ENV
    from aaestro.runtime.deployments import EgressEndpoints

    env = EgressEndpoints(
        connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081/"
    ).env_for(ALPHA, "cred")

    assert env[MCP_PROXY_URL_ENV] == "http://aaestro-egress:8081/mcp"


def test_an_ipv6_proxy_address_keeps_its_brackets():
    """hostname 은 IPv6 괄호를 벗긴다 — `@::1:8080` 은 프록시 주소가 아니다 (#294 리뷰)."""
    from urllib.parse import urlsplit

    from aaestro.runtime.deployments import EgressEndpoints

    env = EgressEndpoints(
        connect_url="http://[fd00::5]:8080", providers_url="http://[fd00::5]:8081"
    ).env_for(ALPHA, "cred")

    parsed = urlsplit(env["HTTPS_PROXY"])
    assert (parsed.hostname, parsed.port, parsed.password) == ("fd00::5", 8080, "cred")


# --- MCP 사이드카 (#304) -------------------------------------------------------------


def sidecar_name(record: DeploymentRecord, agent: str = ALPHA) -> str:
    """배포마다 따로 서는 사이드카의 이름 (#476) — 해시다 (#889)."""
    return hashed_name(NameKind.SIDECAR, record.deployment_id, agent, "search")


def sidecar_net(record: DeploymentRecord, agent: str = ALPHA) -> str:
    return hashed_name(NameKind.NETWORK, record.deployment_id, agent)


def with_sidecar(workspace: Path, agent: str = ALPHA, image: str = "mcp/search:0.3.0") -> None:
    doc = agent_doc(agent)
    doc["spec"]["mcp"] = {
        "servers": [{"name": "search", "transport": "streamable-http", "sidecar": {"image": image}}]
    }
    write(workspace / "agents" / agent / "manifest.yaml", doc)


def sidecar_manager(workspace: Path, docker: FakeDockerClient, store=None) -> DeploymentManager:
    catalog = Catalog.under(workspace)
    return DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=AgentLauncher(
            engine=DockerEngine(client=docker), health_interval_s=10.0, health_sleep=Tick()
        ),
        store=store or InMemoryDeploymentStore(),
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        ready_timeout_s=5.0,
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )


def behind_the_proxy(manager: DeploymentManager) -> None:
    from aaestro.runtime.deployments import EgressEndpoints
    from aaestro.runtime.sidecars import ProxyAttachment

    with_access(manager)
    manager.launcher.engine.internal = True
    manager.egress = EgressEndpoints(
        connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081"
    )
    manager.sidecar_proxy = ProxyAttachment(container="aaestro-egress-1", alias="aaestro-egress")
    manager.proxy_transport = proxy_answering("anthropic")


def created(docker: FakeDockerClient, name: str) -> dict:
    [found] = [c for c in docker.created if c["name"] == name]
    return found


async def test_reattach_keeps_the_476_names_of_a_pre_889_deployments_sidecar(
    workspace, docker, healthy
):
    """#889 — 표에 행이 없는 옛 배포의 사이드카는 옛 이름으로 넘겨받는다. 새 이름으로 세우지 않는다.

    재부착의 다른 단계 (사이드카 되살리기 · peers · 프록시 주소) 가 표를 읽기 전에 적혀야 한다.
    """
    with_sidecar(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(TWO)
    old = f"aaestro-{record.deployment_id}-{ALPHA}--mcp-search"
    next(c for c in docker.created if c["name"] == sidecar_name(record))["name"] = old
    before_889(docker, store, record.deployment_id)

    second = wired_manager(workspace, docker, store)
    await second.reattach()

    assert second.sidecar_hosts(record.deployment_id, ALPHA) == {"search": old}
    assert docker.find(sidecar_name(record)) is None, "옛 사이드카 옆에 새 이름으로 또 세웠다"
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_a_sidecar_starts_before_its_agent_which_joins_its_network(
    manager, docker, workspace
):
    with_sidecar(workspace)

    record = await manager.deploy(TWO)

    names = [c["name"] for c in docker.created]
    assert names.index(sidecar_name(record)) < next(
        i for i, c in enumerate(docker.created) if is_container(c, ALPHA)
    )
    alpha = next(a for a in record.agents if a.name == ALPHA)
    # 프록시가 없는 배포 — 에이전트만 자기 사이드카 네트워크에 붙는다. beta 는 붙지 않는다
    assert docker.connected == [(sidecar_net(record), alpha.container_id, ())]

    await manager.teardown(record.deployment_id)

    assert docker.find(sidecar_name(record)) is None, "해체가 사이드카를 남겼다"
    # beta 는 사이드카가 없어 표에 네트워크 행이 없다 — 해시와 #889 이전 이름을 모두 지우러 간다
    assert docker.removed_networks == [
        sidecar_net(record),
        sidecar_net(record, BETA),
        prehash_sidecar_network(record.deployment_id, BETA),
    ]
    assert running(docker) == []


async def test_behind_the_proxy_only_the_proxy_reaches_the_sidecar(manager, docker, workspace):
    with_sidecar(workspace)
    behind_the_proxy(manager)

    record = await manager.deploy(TWO)

    assert docker.connected == [(sidecar_net(record), "aaestro-egress-1", ("aaestro-egress",))]
    agent_env = env_of(docker, ALPHA)
    sidecar_env = created(docker, sidecar_name(record))["environment"]
    # 바깥 호출은 소유 에이전트의 신원으로 같은 판정을 받는다 — 그 밖의 에이전트 env 는 없다
    assert sidecar_env["HTTPS_PROXY"] == agent_env["HTTPS_PROXY"]
    assert ACCESS_CREDENTIAL_ENV not in sidecar_env and "ANTHROPIC_API_KEY" not in sidecar_env
    alpha = next(a for a in record.agents if a.name == ALPHA)
    await manager.launcher.stop_all()
    await manager.teardown(record.deployment_id)
    assert (sidecar_net(record), "aaestro-egress-1") in docker.disconnected
    assert alpha.container_id not in {c for _, c, _ in docker.connected}


async def test_behind_the_proxy_without_its_container_sidecars_are_refused(
    manager, docker, workspace
):
    """프록시를 붙일 수 없으면 에이전트를 사이드카에 직접 이을 수밖에 없다 — 띄우지 않는다."""
    with_sidecar(workspace)
    behind_the_proxy(manager)
    manager.sidecar_proxy = None

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.CFG_001
    assert caught.value.details["agents"] == [ALPHA]
    assert docker.created == [] and manager.deployments() == []


async def test_a_graph_without_sidecars_deploys_behind_the_proxy_without_its_container(
    manager, docker
):
    behind_the_proxy(manager)
    manager.sidecar_proxy = None

    record = await manager.deploy(TWO)

    assert record.status == DeploymentStatus.READY
    await manager.launcher.stop_all()


async def test_a_failed_deploy_removes_the_sidecars_it_started(workspace, healthy):
    """beta 의 사이드카를 세우지 못하면 alpha 와 그 사이드카까지 되감긴다."""
    with_sidecar(workspace)
    with_sidecar(workspace, BETA, image="mcp/broken:0.1.0")

    class NoBroken(TrackingDocker):
        def ensure_image(self, image: str) -> None:
            if image == "mcp/broken:0.1.0":
                raise RuntimeError("pull denied")
            super().ensure_image(image)

    docker = NoBroken()
    manager = sidecar_manager(workspace, docker)

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.RT_004
    [failed] = manager.deployments()
    assert docker.find(sidecar_name(failed)) is None
    assert running(docker) == []
    assert set(docker.removed_networks) >= {sidecar_net(failed), sidecar_net(failed, BETA)}
    assert failed.status == DeploymentStatus.FAILED


async def test_reattach_brings_back_a_sidecar_that_disappeared(workspace, docker, healthy):
    with_sidecar(workspace)
    store = InMemoryDeploymentStore()
    record = await sidecar_manager(workspace, docker, store).deploy(TWO)
    lost = docker.find(sidecar_name(record))
    docker.remove(lost)

    second = sidecar_manager(workspace, docker, store)
    touched = await second.reattach()

    assert [r.status for r in touched] == [DeploymentStatus.READY]
    assert docker.find(sidecar_name(record)) not in (None, lost)
    await second.launcher.stop_all()
    await second.teardown(record.deployment_id)


async def test_reattach_keeps_a_running_sidecar(workspace, docker, healthy):
    with_sidecar(workspace)
    store = InMemoryDeploymentStore()
    record = await sidecar_manager(workspace, docker, store).deploy(TWO)
    alive = docker.find(sidecar_name(record))
    assert alive is not None

    second = sidecar_manager(workspace, docker, store)
    await second.reattach()

    assert docker.find(sidecar_name(record)) == alive and alive not in docker.removed
    await second.launcher.stop_all()


async def test_reattach_marks_lost_when_a_sidecar_cannot_be_restored(workspace, docker, healthy):
    with_sidecar(workspace)
    store = InMemoryDeploymentStore()
    record = await sidecar_manager(workspace, docker, store).deploy(TWO)
    docker.remove(docker.find(sidecar_name(record)))

    class NoPull(TrackingDocker):
        def ensure_image(self, image: str) -> None:
            raise RuntimeError("registry down")

    broken = NoPull()
    broken.created, broken.removed, broken.started = docker.created, docker.removed, docker.started
    touched = await sidecar_manager(workspace, broken, store).reattach()

    assert [r.status for r in touched] == [DeploymentStatus.LOST]
    assert f"mcp sidecars not restored: {ALPHA}" in (touched[0].error or "")


@pytest.mark.parametrize("refreshed", [True, False])
async def test_reattach_revokes_identities_when_a_sidecar_cannot_be_restored(
    workspace, docker, healthy, refreshed
):
    """사이드카를 못 되살려 LOST 로 닫으면 신원을 회수한다 — 조건부 LOST 가 지면 둔다 (#1293)."""
    with_sidecar(workspace)
    store = InMemoryDeploymentStore()
    first = sidecar_manager(workspace, docker, store)
    registry = with_access(first)
    record = await first.deploy(TWO)
    other = await first.deploy(TWO)  # 같은 에이전트를 띄운 다른 배포 — 사이드카가 살아 있다
    docker.remove(docker.find(sidecar_name(record)))

    class NoPull(TrackingDocker):
        def ensure_image(self, image: str) -> None:
            if refreshed:
                # 기다리는 사이 다른 매니저가 같은 배포를 READY 로 맞춰 적는다
                stored = store.get(record.deployment_id)
                store.upsert(dataclasses.replace(stored, updated_at=stored.updated_at + "+1"))
            raise RuntimeError("registry down")

    broken = NoPull()
    broken.created, broken.removed, broken.started = docker.created, docker.removed, docker.started
    second = sidecar_manager(workspace, broken, store)
    second.access = registry

    await second.reattach()

    assert store.get(other.deployment_id).status == DeploymentStatus.READY
    for agent in other.agents:
        # 회수는 에이전트 이름이 아니라 배포 단위다
        assert registry.identify(agent.access_credential) == agent.name
    left = store.get(record.deployment_id)
    credentials = [agent.access_credential for agent in record.agents]
    assert len(credentials) == 2
    if refreshed:
        assert left.status == DeploymentStatus.READY
        assert [registry.identify(c) for c in credentials] == [a.name for a in record.agents]
    else:
        assert left.status == DeploymentStatus.LOST
        assert f"mcp sidecars not restored: {ALPHA}" in (left.error or "")
        for credential in credentials:
            with pytest.raises(AaestroError) as caught:
                registry.identify(credential)
            assert caught.value.code == ErrorCode.ACC_001
    await second.launcher.stop_all()


# --- 런타임 소유 경로와 겹치는 볼륨 (#524) ---------------------------------------------


def with_volume(workspace: Path, mount_path: str) -> None:
    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"]["volumes"] = [
        {"name": "data", "mount_path": "/data"},
        {"name": "work", "mount_path": mount_path},
    ]
    write(workspace / "agents" / ALPHA / "manifest.yaml", doc)


@pytest.mark.parametrize(
    ("mount_path", "kind"),
    [
        ("/tmp", "tmpfs"),  # noqa: S108 - 컨테이너 내부 경로
        ("/workspace", "tmpfs"),
        ("/app/declaration", "declaration"),
        ("/app/modules/promptsets", "modules"),
        ("/app/modules/decisionsets", "modules"),
        ("/app/modules/skillpacks", "modules"),
        ("/app/modules/decisionsets/x", "modules"),
        ("/app", "declaration"),  # 상위 — 가장 먼저 맞는 소유 경로의 종류
        ("/", "declaration"),
        ("/app/modules", "modules"),
        ("/app/declaration/x", "declaration"),  # 하위 — 읽기 전용 마운트 안의 쓰기 가능한 마운트
        ("/app/src", "image"),
        ("/app/modules/promptsets/x", "modules"),
    ],
)
async def test_a_volume_over_a_runtime_owned_path_launches_nothing(
    manager, docker, workspace, mount_path, kind
):
    with_volume(workspace, mount_path)

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(TWO)

    assert excinfo.value.code == ErrorCode.VAL_002
    assert excinfo.value.details == {
        "field": "spec.runtime.volumes[1].mount_path",
        "runtime_path": kind,
    }
    assert docker.created == []
    assert manager.deployments() == []


@pytest.mark.parametrize(
    "mount_path",
    [
        "/srv/cache",
        "/apple",  # 구성 요소 경계 — /app 의 하위가 아니다
        "/tmpdata",  # noqa: S108 - /tmp 의 하위가 아니다 (구성 요소 경계)
        "/workspaces",
        "/tmp/.claude",  # noqa: S108 - tmpfs 의 하위는 허용 (참조 claude-code)
        "/workspace/cache",
    ],
)
async def test_a_volume_beside_the_runtime_owned_paths_deploys(manager, workspace, mount_path):
    with_volume(workspace, mount_path)

    record = await manager.deploy(TWO)

    assert record.status == DeploymentStatus.READY
    await manager.launcher.stop_all()


async def test_a_teardown_that_leaves_a_replica_is_not_recorded_stopped(manager, docker, workspace):
    """제거에 실패한 레플리카가 launcher 에 남으면 해체는 끝나지 않았다 (#623).

    STOPPED 로 적으면 teardown 이 바로 반환해 같은 handle 로 다시 지울 길이 없고, 남은 레플리카가
    재시도를 기다린다. LOST + 사유로 남기고, 다시 해체하면 정리를 끝내고 STOPPED 가 된다.
    """
    add_sidecar(workspace)
    record = await manager.deploy(TWO)
    alpha = manager.launcher.launched[launched_key(manager.launcher, ALPHA, 0)]
    docker._remove_failures = 1  # noqa: SLF001 — 첫 제거 (alpha 의 launcher 정지) 만 실패한다

    lost = await manager.teardown(record.deployment_id)

    assert lost.status == DeploymentStatus.LOST
    assert ALPHA in (lost.error or "")
    assert manager.launcher.replicas_of(ALPHA) == [alpha]

    stopped = await manager.teardown(record.deployment_id)

    assert stopped.status == DeploymentStatus.STOPPED
    assert not manager.launcher.replicas_of(ALPHA)
    assert docker.removed.count(alpha.handle.container_id) >= 2, "같은 handle 로 재시도하지 않았다"


async def test_a_failing_stop_still_stops_the_other_agents(manager, docker, monkeypatch):
    """한 에이전트의 정지가 넘어져도 나머지는 launcher 로 끝까지 정지한다 (#623).

    건너뛰면 감시가 살아 있는 레플리카의 컨테이너를 `_remove_orphans` 가 지우고, 재시작이 그
    자리에 컨테이너를 다시 세운다. 넘어진 쪽은 아직 launcher 가 쥐고 있으니 라벨로 지우지 않는다.
    """
    record = await manager.deploy(TWO)
    alpha = manager.launcher.launched[launched_key(manager.launcher, ALPHA, 0)]
    stop = manager.launcher.stop

    async def alpha_breaks(agent: str, *, deployment: str, replica: int | None = None) -> None:
        if agent == ALPHA:
            raise RuntimeError("docker went away")
        await stop(agent, deployment=deployment, replica=replica)

    monkeypatch.setattr(manager.launcher, "stop", alpha_breaks)
    with pytest.raises(RuntimeError):
        await manager.teardown(record.deployment_id)

    assert not manager.launcher.replicas_of(BETA), "beta 를 launcher 로 정지하지 않았다"
    assert alpha.handle.container_id not in docker.removed, "감시 중인 컨테이너를 라벨로 지웠다"
    # alpha 가 남았다 — 예외가 나도 다시 해체할 수 있게 LOST + 사유로 남는다
    left = manager.get(record.deployment_id)
    assert left.status == DeploymentStatus.LOST
    assert ALPHA in (left.error or "")
    monkeypatch.setattr(manager.launcher, "stop", stop)
    await manager.launcher.stop_all()


async def test_a_rollback_that_leaves_a_replica_keeps_its_port_and_can_be_torn_down(
    workspace, docker, healthy, monkeypatch
):
    """배포가 넘어져 되감는데 먼저 선 에이전트의 제거가 실패하면 (#623 리뷰).

    그 레플리카의 포트를 돌려주면 다른 에이전트가 같은 번호를 받고, FAILED 로 적으면 teardown 이
    바로 반환해 제거를 다시 시도할 길이 없다. 포트를 쥐고 LOST + 사유로 남긴다.
    """
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    original = DockerEngine.start

    async def beta_fails(self, spec):
        if is_container(spec, BETA):
            raise AaestroError(category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="x")
        return await original(self, spec)

    monkeypatch.setattr(DockerEngine, "start", beta_fails)
    docker._remove_failures = 1  # noqa: SLF001 — 되감기의 alpha 제거만 실패한다
    with pytest.raises(AaestroError):
        await manager.deploy(WIRED)

    [record] = manager.store.list()
    [alpha] = manager.launcher.replicas_of(ALPHA)
    assert record.status == DeploymentStatus.LOST
    assert ALPHA in (record.error or "")
    assert manager.launcher.ports.allocate("dep-probe", OTHER) != alpha.a2a_port, (
        "남은 레플리카의 포트를 놓았다"
    )

    stopped = await manager.teardown(record.deployment_id)

    assert stopped.status == DeploymentStatus.STOPPED
    assert not manager.launcher.replicas_of(ALPHA)


# --- 프록시에 실제 upstream 이 있는가 (#644) --------------------------------------------


def proxy_answering(
    *providers: str, seen: list[str] | None = None, decisions: tuple[str, ...] = ()
) -> httpx.MockTransport:
    """프록시의 provider 목록 대역 — 묻는 URL 을 ``seen`` 에 남긴다."""

    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        return httpx.Response(
            200, json={"providers": sorted(providers), "decision_providers": sorted(decisions)}
        )

    return proxy_failing(handle)


def on_the_wire(response: httpx.Response) -> httpx.Response:
    """실제 전송처럼 본문을 흐름으로 — ``content=`` 응답은 이미 읽혀 ``aiter_raw`` 가 안 된다.

    압축 본문 대역은 ``stream=`` 으로 만든다 — ``content=`` 는 만들면서 풀어 버린다.
    """
    if not response.is_stream_consumed:
        return response
    return httpx.Response(
        response.status_code, headers=response.headers, stream=httpx.ByteStream(response.content)
    )


def proxy_failing(fail) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        return on_the_wire(fail(request))

    return httpx.MockTransport(handle)


def proxied(manager: DeploymentManager, transport: httpx.AsyncBaseTransport) -> None:
    from aaestro.runtime.deployments import EgressEndpoints

    with_access(manager)
    manager.egress = EgressEndpoints(
        connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081/"
    )
    manager.proxy_transport = transport


async def test_a_provider_without_a_proxy_upstream_launches_nothing(manager, docker):
    """설정 목록에는 있어도 프록시에 키가 없으면 모든 모델 호출이 404 다 — 기동 전에 거절."""
    proxied(manager, proxy_answering("openai-compat"))

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    err = caught.value
    assert (err.category, err.code) == (ErrorCategory.VALIDATION, ErrorCode.VAL_002)
    assert err.details == {"agent": min(ALPHA, BETA), "provider": "anthropic"}
    assert "no upstream on the egress proxy" in err.message
    assert docker.created == [] and manager.deployments() == []


def _deciding_manifest(provider: str):
    from aaestro.core.manifest import AgentManifest

    doc = agent_doc(ALPHA)
    doc["spec"]["decision"] = {
        "provider": provider,
        "model": "jev-1.13",
        "sets": [{"ref": "decisionsets/triage@0.1.0", "as": "triage"}],
    }
    return AgentManifest.model_validate(doc)


def deciding_workspace(manager, workspace) -> None:
    """alpha 가 ``jev`` 결정 provider 를 선언하고 설정에도 있는 작업 공간 — 검증은 통과한다."""
    import shutil
    from dataclasses import replace

    shutil.copytree(REPO_ROOT / "modules" / "decisionsets", workspace / "modules" / "decisionsets")
    alpha = agent_doc(ALPHA)
    alpha["spec"]["decision"] = {
        "provider": "jev",
        "model": "jev-1.13",
        "sets": [{"ref": "decisionsets/research-triage@0.1.0", "as": "triage"}],
    }
    write(workspace / "agents" / ALPHA / "manifest.yaml", alpha)
    manager.author = replace(manager.author, decision_providers={"jev": frozenset({"en"})})


async def test_a_deploy_with_a_decision_provider_the_proxy_lacks_launches_nothing(
    manager, docker, workspace
):
    """#644 의 형제 — 결정 upstream 이 없는 배포는 기동 · 기록 · 점유 전에 거절된다 (#713)."""
    deciding_workspace(manager, workspace)
    proxied(manager, proxy_answering("anthropic", decisions=("posek",)))

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    err = caught.value
    assert (err.category, err.code) == (ErrorCategory.VALIDATION, ErrorCode.VAL_002)
    assert err.details == {"agent": ALPHA, "provider": "jev"}
    assert "decision provider has no upstream" in err.message
    assert docker.created == [] and manager.deployments() == []
    # 점유가 새지 않았다 — 같은 에이전트의 다음 배포가 RT_010 으로 막히지 않는다
    manager.proxy_transport = proxy_answering("anthropic", decisions=("jev",))
    record = await manager.deploy(TWO)
    assert record.status == DeploymentStatus.READY
    await manager.launcher.stop_all()


async def test_an_old_proxy_is_named_in_the_refusal_not_the_provider_setting(
    manager, docker, workspace
):
    deciding_workspace(manager, workspace)
    proxied(
        manager,
        proxy_failing(lambda r: httpx.Response(200, json={"providers": ["anthropic"]})),
    )

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.VAL_002
    assert "does not report decision upstreams" in caught.value.message
    assert docker.created == []


async def test_a_decision_provider_without_a_proxy_upstream_is_val_002(manager):
    """프록시가 결정 upstream 을 답하지 않으면 기동 전 거절 — 모델 목록에 있어도 (#713)."""
    from aaestro.runtime.deployments import _check_proxy_upstreams

    proxied(manager, proxy_answering("anthropic", decisions=("jev",)))
    relayed = await manager._relayed_providers()  # noqa: SLF001
    assert relayed == (frozenset({"anthropic"}), frozenset({"jev"}))
    topology = manager.catalog.graph(TWO)

    _check_proxy_upstreams(topology, [_deciding_manifest("jev")], relayed)  # 있으면 통과
    with pytest.raises(AaestroError) as caught:
        _check_proxy_upstreams(topology, [_deciding_manifest("posek")], relayed)

    assert (caught.value.category, caught.value.code) == (
        ErrorCategory.VALIDATION,
        ErrorCode.VAL_002,
    )
    assert caught.value.details == {"agent": ALPHA, "provider": "posek"}
    assert "decision provider has no upstream" in caught.value.message


async def test_an_old_proxy_without_the_decision_key_relays_no_decision_provider(manager):
    proxied(
        manager, proxy_failing(lambda r: httpx.Response(200, json={"providers": ["anthropic"]}))
    )

    assert await manager._relayed_providers() == (frozenset({"anthropic"}), None)  # noqa: SLF001


async def test_providers_the_proxy_relays_deploy_and_are_asked_once_per_deploy(manager, docker):
    seen: list[str] = []
    proxied(manager, proxy_answering("anthropic", seen=seen))

    record = await manager.deploy(TWO)

    assert record.status == DeploymentStatus.READY
    assert seen == ["http://aaestro-egress:8081/v1/providers"]
    await manager.launcher.stop_all()


async def test_the_control_url_is_where_the_control_plane_asks(manager):
    """에이전트 네트워크 alias 는 호스트의 control plane 이 풀지 못한다 — control_url 로 묻는다."""
    from dataclasses import replace

    seen: list[str] = []
    proxied(manager, proxy_answering("anthropic", seen=seen))
    manager.egress = replace(manager.egress, control_url="http://127.0.0.1:18082")

    await manager.deploy(TWO)

    assert seen == ["http://127.0.0.1:18082/v1/providers"]
    await manager.launcher.stop_all()


async def test_a_deployment_override_provider_is_checked_against_the_proxy(
    manager, docker, workspace
):
    """manifest 가 fallback 으로 선언한 provider 로의 override — 검증은 통과하고 프록시가 거른다."""
    alpha = agent_doc(ALPHA)
    alpha["spec"]["model"]["fallbacks"] = [
        {"provider": "openai-compat", "name": "gpt-5-mini", "on": ["server_error"]}
    ]
    write(workspace / "agents" / ALPHA / "manifest.yaml", alpha)
    proxied(manager, proxy_answering("anthropic"))
    override = ModelOverride(provider="openai-compat", name="gpt-5")

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO, model_overrides={"n0": override})

    assert caught.value.code == ErrorCode.VAL_002
    assert caught.value.details == {"agent": ALPHA, "provider": "openai-compat"}
    assert docker.created == []


def refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def timed_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


@pytest.mark.parametrize(
    ("fail", "code", "retryable"),
    [
        (refused, ErrorCode.NET_001, True),
        (timed_out, ErrorCode.NET_002, True),
        (lambda r: httpx.Response(503), ErrorCode.NET_001, True),
        # 이 엔드포인트가 없는 옛 프록시 — catch-all 의 ``unknown provider``
        (
            lambda r: httpx.Response(404, json={"error": "unknown provider"}),
            ErrorCode.NET_001,
            False,
        ),
        (lambda r: httpx.Response(200, text="not json"), ErrorCode.NET_001, False),
        (lambda r: httpx.Response(200, json={"providers": "anthropic"}), ErrorCode.NET_001, False),
        (lambda r: httpx.Response(200, json=["anthropic"]), ErrorCode.NET_001, False),
        # 결정 목록의 모양이 틀린 답 (#713)
        *[
            (
                lambda r, bad=bad: httpx.Response(
                    200, json={"providers": ["anthropic"], "decision_providers": bad}
                ),
                ErrorCode.NET_001,
                False,
            )
            for bad in (None, "jev", [1])
        ],
        # 압축이 깨진 본문 — 다시 물어도 같다 (httpx.DecodingError)
        (
            lambda r: httpx.Response(
                200,
                headers={"content-encoding": "gzip"},
                stream=httpx.ByteStream(b"not gzip at all"),
            ),
            ErrorCode.NET_001,
            False,
        ),
        # 64 KiB 안쪽이지만 json 의 재귀 한도를 넘는 중첩 — RecursionError
        (lambda r: httpx.Response(200, content=b"[" * 50_000), ErrorCode.NET_001, False),
    ],
    ids=[
        "refused",
        "timeout",
        "5xx",
        "404",
        "not-json",
        "not-a-list",
        "not-an-object",
        "decisions-null",
        "decisions-string",
        "decisions-not-strings",
        "bad-gzip",
        "deep-nesting",
    ],  # fmt: skip
)
async def test_a_proxy_that_cannot_answer_refuses_the_deployment(
    manager, docker, fail, code, retryable
):
    """설정 목록으로 물러나지 않는다 — 모르면 띄우지 않는다."""
    proxied(manager, proxy_failing(fail))

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    err = caught.value
    assert (err.category, err.code, err.retryable) == (ErrorCategory.NETWORK, code, retryable)
    assert docker.created == [] and manager.deployments() == []


async def test_without_an_egress_proxy_the_proxy_is_not_asked(manager):
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("프록시가 없는데 물었다")

    manager.proxy_transport = proxy_failing(never)

    record = await manager.deploy(TWO)

    assert record.status == DeploymentStatus.READY
    await manager.launcher.stop_all()


async def test_a_proxy_answer_over_the_size_cap_is_not_read_to_the_end(
    manager, docker, monkeypatch
):
    """프록시 응답은 control plane 밖의 입력이다 — 상한을 넘으면 거기서 멈추고 거절한다."""
    import aaestro.runtime.deployments as deployments

    monkeypatch.setattr(deployments, "PROXY_ANSWER_MAX_BYTES", 16)
    read: list[int] = []

    async def endless() -> AsyncIterator[bytes]:
        for _ in range(1000):
            read.append(1)
            yield b'{"providers": ["anthropic"]}'

    proxied(manager, proxy_failing(lambda r: httpx.Response(200, content=endless())))

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    err = caught.value
    assert (err.code, err.retryable) == (ErrorCode.NET_001, False)
    assert len(read) == 1, "상한을 넘은 뒤에도 읽었다"
    assert docker.created == []


async def test_a_proxy_answer_that_never_finishes_hits_the_total_deadline(
    manager, docker, monkeypatch
):
    """조각마다의 timeout 이 아니라 총 마감이다 — 첫 조각 뒤 멈춘 본문도 끝난다."""
    import aaestro.runtime.deployments as deployments

    monkeypatch.setattr(deployments, "PROXY_QUERY_TIMEOUT_S", 0.01)

    async def stalls() -> AsyncIterator[bytes]:
        yield b'{"providers": '
        await asyncio.Event().wait()  # 대역 전송은 읽기 timeout 을 걸지 않는다 — 총 마감만 끊는다
        yield b"[]}"

    proxied(manager, proxy_failing(lambda r: httpx.Response(200, content=stalls())))

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    err = caught.value
    assert (err.category, err.code, err.retryable) == (
        ErrorCategory.NETWORK,
        ErrorCode.NET_002,
        True,
    )
    assert docker.created == []


async def test_the_proxy_is_asked_before_the_declarations_are_read(manager, docker, workspace):
    """묻는 사이 바뀐 선언이 검증을 비켜 가지 못한다 — 조회가 선언 읽기 · 검증보다 먼저다.

    조회가 선언을 읽은 뒤 (점유 직전) 에 있으면 배포는 옛 선언 (anthropic) 으로 통과하고
    바뀐 선언 (프록시에 없는 openai-compat) 이 컨테이너에 마운트된다.
    """

    def answer_while_the_manifest_changes(request: httpx.Request) -> httpx.Response:
        alpha = agent_doc(ALPHA)
        alpha["spec"]["model"] = {"provider": "openai-compat", "name": "gpt-5"}
        write(workspace / "agents" / ALPHA / "manifest.yaml", alpha)
        return httpx.Response(200, json={"providers": ["anthropic"]})

    proxied(manager, proxy_failing(answer_while_the_manifest_changes))

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    assert caught.value.code == ErrorCode.VAL_002
    assert caught.value.details == {"agent": ALPHA, "provider": "openai-compat"}
    assert docker.created == []


async def test_a_compressed_proxy_answer_is_refused_before_it_is_inflated(
    manager, docker, monkeypatch
):
    """압축을 풀면 작은 조각 하나가 상한 검사 전에 부풀어 오른다 — 풀지 않고 거절한다."""
    import gzip

    import aaestro.runtime.deployments as deployments

    monkeypatch.setattr(deployments, "PROXY_ANSWER_MAX_BYTES", 4096)
    bomb = gzip.compress(b'{"providers": ["anthropic"], "pad": "' + b"a" * 1_000_000 + b'"}')
    assert len(bomb) < 4096, "압축 상태로는 상한 아래여야 시험이 된다"
    read: list[int] = []

    async def compressed() -> AsyncIterator[bytes]:
        read.append(1)
        yield bomb

    proxied(
        manager,
        proxy_failing(
            lambda r: httpx.Response(
                200, headers={"content-encoding": "gzip"}, content=compressed()
            )
        ),
    )

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(TWO)

    err = caught.value
    assert (err.code, err.retryable) == (ErrorCode.NET_001, False)
    assert err.details["content_encoding"] == "not identity"
    assert read == [], "압축 본문을 읽었다"
    assert docker.created == []


async def test_an_explicit_identity_answer_is_read(manager):
    proxied(
        manager,
        proxy_failing(
            lambda r: httpx.Response(
                200, headers={"content-encoding": "identity"}, json={"providers": ["anthropic"]}
            )
        ),
    )

    record = await manager.deploy(TWO)

    assert record.status == DeploymentStatus.READY
    await manager.launcher.stop_all()


async def reattach_two_deployments(workspace, first_docker, later, tamper):
    """two · other 배포를 띄우고 `later` 로 재부착한다 — 돌려주는 것은 아래 반환값 순서"""
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()

    def manager_with(client) -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=client), health_interval_s=10.0, health_sleep=Tick()
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = manager_with(first_docker)
    registry = with_access(first)
    broken = await first.deploy(TWO)
    await first.launcher.stop_all()
    write(workspace / "agents" / GAMMA / "manifest.yaml", agent_doc(GAMMA))
    write(workspace / "graphs" / f"{OTHER}.yaml", graph_doc(OTHER, [GAMMA]))
    healthy_manager = manager_with(first_docker)
    healthy_manager.access = registry
    fine = await healthy_manager.deploy(OTHER)
    later.created = list(first_docker.created)
    second = manager_with(later)
    second.access = registry
    tamper(second)
    touched = {r.deployment_id: r for r in await second.reattach()}
    return broken, fine, registry, touched, second


async def test_a_container_lookup_failure_loses_only_its_deployment(workspace, healthy):
    """재부착의 컨테이너 조회가 SDK 예외로 실패해도 그 배포만 lost + 신원 회수 (#659)."""
    first_docker = TrackingDocker()

    class Flaky(TrackingDocker):
        calls = 0

        def find(self, name: str) -> str | None:
            if any(c["name"] == name and is_container(c, ALPHA) for c in self.created):
                Flaky.calls += 1
                if Flaky.calls == 3:  # 이름 넘겨받기 · 격리 대조 다음, 셋째가 `_live`
                    raise RuntimeError("daemon hiccup")
            return super().find(name)

    with structlog.testing.capture_logs() as logs:
        broken, fine, registry, touched, second = await reattach_two_deployments(
            workspace, first_docker, Flaky(), lambda manager: None
        )

    assert touched[broken.deployment_id].status == DeploymentStatus.LOST
    assert "lookup RuntimeError" in (touched[broken.deployment_id].error or "")
    with pytest.raises(AaestroError):
        registry.identify(broken.agents[0].access_credential)
    assert touched[fine.deployment_id].status == DeploymentStatus.READY
    # 이미 붙은 beta 는 Stopped 로 놓인다 — 감시 · 라우팅에서 빠지고 컨테이너는 남는다
    assert launched_names(second.launcher) == sorted([(BETA, 0), (GAMMA, 0)])
    assert (
        second.launcher.launched[launched_key(second.launcher, BETA, 0)].lifecycle.state
        is AgentState.STOPPED
    )
    warned = [e for e in logs if e["event"] == "container lookup failed during reattach"]
    assert [(e["agent"], e["error"], e["log_level"]) for e in warned] == [
        (ALPHA, "RuntimeError", "warning")
    ]
    await second.launcher.stop_all()


async def test_a_name_table_lookup_failure_loses_only_its_deployment(workspace, healthy):
    """이름 넘겨받기의 표 조회가 실패해도 재부착은 계속되고 그 배포만 lost 다 (#889)."""
    failed: list[str] = []

    def flaky_table(manager: DeploymentManager) -> None:
        names_of = manager.store.names_of

        def once(deployment_id: str):
            if not failed and any(a.name == ALPHA for a in manager.store.get(deployment_id).agents):
                failed.append(deployment_id)
                raise RuntimeError("table read failed")
            return names_of(deployment_id)

        manager.store.names_of = once

    with structlog.testing.capture_logs() as logs:
        broken, fine, registry, touched, second = await reattach_two_deployments(
            workspace, TrackingDocker(), TrackingDocker(), flaky_table
        )

    assert failed == [broken.deployment_id]
    assert touched[broken.deployment_id].status == DeploymentStatus.LOST
    assert touched[broken.deployment_id].error == "former container names not adopted"
    with pytest.raises(AaestroError):
        registry.identify(broken.agents[0].access_credential)
    assert touched[fine.deployment_id].status == DeploymentStatus.READY
    warned = [
        e
        for e in logs
        if e["event"] == "former container name not adopted; lookup or record failed"
    ]
    assert [(e["agent"], e["error"]) for e in warned] == [(ALPHA, "RuntimeError")]
    await second.launcher.stop_all()


async def test_a_deployment_that_could_not_be_adopted_is_lost_and_revoked(workspace, healthy):
    """adopt 가 거절한 배포는 lost 가 되고 신원도 회수된다 (#659)."""

    def refuse_beta(manager: DeploymentManager) -> None:
        adopt = manager.launcher.adopt

        async def selective(agent: str, **kwargs):
            return False if agent == BETA else await adopt(agent, **kwargs)

        manager.launcher.adopt = selective

    broken, fine, registry, touched, second = await reattach_two_deployments(
        workspace, TrackingDocker(), TrackingDocker(), refuse_beta
    )

    assert touched[broken.deployment_id].status == DeploymentStatus.LOST
    assert f"containers missing: {BETA}" in (touched[broken.deployment_id].error or "")
    with pytest.raises(AaestroError):
        registry.identify(broken.agents[0].access_credential)
    assert touched[fine.deployment_id].status == DeploymentStatus.READY
    # 붙었던 alpha 는 Stopped 로 남고 컨테이너는 지워지지 않는다 — 운영자가 보고 해체한다
    assert launched_names(second.launcher) == sorted([(ALPHA, 0), (GAMMA, 0)])
    assert (
        second.launcher.launched[launched_key(second.launcher, ALPHA, 0)].lifecycle.state
        is AgentState.STOPPED
    )
    assert (
        second.launcher.engine.client.find(created_name(second.launcher.engine.client, ALPHA))
        is not None
    )
    await second.launcher.stop_all()


async def test_a_control_address_failure_loses_only_its_deployment(workspace, healthy):
    """control 주소 조회 예외도 조회 실패와 같은 길 — 삼켜 None 이 되지 않는다 (#659)."""

    class NoPort(TrackingDocker):
        def port_of(self, container_id: str, container_port: int) -> int:
            if container_id == self.find(created_name(self, ALPHA)):
                raise RuntimeError("inspect failed")
            return super().port_of(container_id, container_port)

    broken, fine, registry, touched, second = await reattach_two_deployments(
        workspace, TrackingDocker(), NoPort(), lambda manager: None
    )

    assert touched[broken.deployment_id].status == DeploymentStatus.LOST
    assert f"{ALPHA} (lookup RuntimeError)" in (touched[broken.deployment_id].error or "")
    assert touched[fine.deployment_id].status == DeploymentStatus.READY
    await second.launcher.stop_all()


def test_a_decision_declaring_agent_reaches_its_provider_through_the_proxy(manager):
    """#595 — 결정 provider 주소는 프록시 창구, kind · 상한은 설정에서. 자격은 신원 하나뿐이다."""
    from aaestro.core.manifest import AgentManifest
    from aaestro.decision import DECISION_KIND_ENV, DECISION_TIMEOUT_ENV, DECISION_URL_ENV
    from aaestro.runtime.deployments import EgressEndpoints

    doc = agent_doc(ALPHA)
    doc["spec"]["decision"] = {
        "provider": "posek",
        "model": "jev-1.13",
        "sets": [{"ref": "decisionsets/triage@0.1.0", "as": "triage"}],
    }
    deciding = AgentManifest.model_validate(doc)
    write(
        manager.catalog.roots.for_type("decisionsets") / "triage" / "0.1.0" / "decisionset.yaml",
        {},
    )
    plain = manager.catalog.agent(BETA)
    manager.egress = EgressEndpoints(
        connect_url="http://aaestro-egress:8080",
        providers_url="http://aaestro-egress:8081/",
        decision_kinds={"posek": "jev"},
        decision_timeout_s=3.0,
    )
    topology = manager.catalog.graph(TWO)

    provisions = manager._provision(  # noqa: SLF001 — 배선 조립만 본다
        topology,
        [deciding, plain],
        deployment_id="dep-probe",
        a2a_secret="s",
        stewards={},
        ports={},
        credentials={ALPHA: "c-a", BETA: "c-b"},
    )

    env = provisions[ALPHA].env
    assert env[DECISION_URL_ENV] == "http://aaestro-egress:8081/decision/posek"
    assert (env[DECISION_KIND_ENV], env[DECISION_TIMEOUT_ENV]) == ("jev", "3.0")
    assert DECISION_URL_ENV not in provisions[BETA].env, "선언하지 않은 에이전트에는 싣지 않는다"


# --- artifact 스코프 배선 (#719) -----------------------------------------------------


def artifact_workspace(
    workspace: Path, *, group_quota: str | None, global_quota: str | None
) -> None:
    """alpha 가 그룹 `research` 의 멤버인 단일 노드 그래프 — quota 는 선언한 것만 둔다."""
    doc = agent_doc(ALPHA)
    doc["metadata"]["group"] = "research"
    write(workspace / "agents" / ALPHA / "manifest.yaml", doc)
    group = {
        "apiVersion": "aaestro/v1",
        "kind": "Group",
        "metadata": {"name": "research", "version": "0.1.0"},
        "spec": {"artifacts": {"quota": group_quota} if group_quota else {}},
    }
    write(workspace / "groups" / "research.yaml", group)
    if global_quota:
        reserved = yaml.safe_load((workspace / "groups" / "global.yaml").read_text("utf-8"))
        reserved["spec"]["artifacts"] = {"quota": global_quota}
        write(workspace / "groups" / "global.yaml", reserved)
    write(workspace / "graphs" / f"{SOLO}.yaml", graph_doc(SOLO, [ALPHA]))


def created_alpha(docker: FakeDockerClient) -> dict:
    return next(c for c in docker.created if is_container(c, ALPHA))


async def test_a_deployed_member_gets_the_artifact_volumes_and_quotas(manager, docker, workspace):
    """#719 — 배포 경로를 지난 컨테이너가 스코프별 볼륨과 그룹 · 전역 quota 를 받는다."""
    artifact_workspace(workspace, group_quota="5Mi", global_quota="1Gi")

    await manager.deploy(SOLO)

    created = created_alpha(docker)
    assert created["environment"]["AAESTRO_ARTIFACT_ROOT"] == "/artifacts"
    assert (
        # global 은 읽기 전용이라 쓰는 곳이 없다 — 선언해도 싣지 않는다
        created["environment"]["AAESTRO_ARTIFACT_QUOTAS"] == f"group={5 * 1024**2}"
    )
    artifacts = {v["bind"]: (n, v["mode"]) for n, v in created["volumes"].items()
                 if v["bind"].startswith("/artifacts/")}  # fmt: skip
    assert artifacts == {
        "/artifacts/local": (f"aaestro-{ALPHA}.artifacts", "rw"),
        "/artifacts/group": ("aaestro.group.research.artifacts", "rw"),
        "/artifacts/global": ("aaestro.global.artifacts", "ro"),
    }
    await manager.launcher.stop_all()


async def test_a_scope_without_a_quota_declaration_is_left_out_of_the_env(
    manager, docker, workspace
):
    artifact_workspace(workspace, group_quota=None, global_quota=None)

    await manager.deploy(SOLO)

    assert "AAESTRO_ARTIFACT_QUOTAS" not in created_alpha(docker)["environment"]
    await manager.launcher.stop_all()


async def test_a_restart_carries_the_artifact_wiring_again(manager, docker, workspace):
    """재시작은 기동과 같은 빌더를 지난다 — 바뀐 그룹 선언의 quota 가 새 컨테이너에 실린다."""
    artifact_workspace(workspace, group_quota="5Mi", global_quota=None)
    await manager.deploy(SOLO)
    artifact_workspace(workspace, group_quota="7Mi", global_quota=None)

    async def no_wait(_delay: float) -> None:
        return None

    manager.launcher.restart_sleep = no_wait
    launched = manager.launcher.launched[launched_key(manager.launcher, ALPHA, 0)]
    launched.lifecycle.record_health(healthy=False, threshold=1)
    await manager.launcher._restart(launched)

    restarted = [c for c in docker.created if is_container(c, ALPHA)][-1]
    assert restarted["environment"]["AAESTRO_ARTIFACT_QUOTAS"] == f"group={7 * 1024**2}"
    assert "/artifacts/group" in {v["bind"] for v in restarted["volumes"].values()}
    await manager.launcher.stop_all()


async def test_a_manifest_volume_over_the_artifact_root_is_refused(manager, workspace):
    """`/artifacts` 는 런타임 소유 경로다 — 같은 경로를 사용자 볼륨이 쓰면 배포가 거절한다."""
    doc = agent_doc(ALPHA)
    doc["spec"]["runtime"]["volumes"] = [{"name": "mine", "mount_path": "/artifacts/local"}]
    write(workspace / "agents" / ALPHA / "manifest.yaml", doc)
    write(workspace / "graphs" / f"{SOLO}.yaml", graph_doc(SOLO, [ALPHA]))

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(SOLO)

    assert caught.value.code == ErrorCode.VAL_002
    assert caught.value.details["runtime_path"] == "artifacts"


async def test_a_container_without_the_artifact_mounts_is_not_reattached(workspace, healthy):
    """artifact 마운트 없이 뜬 옛 컨테이너는 재부착 대조에서 lost 가 된다 — 재배포한다 (#719)."""
    catalog = Catalog.under(workspace)
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()

    def manager_with(client) -> DeploymentManager:
        return DeploymentManager(
            catalog=catalog,
            author=Author(catalog=catalog),
            store=store,
            secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
            launcher=AgentLauncher(
                engine=DockerEngine(client=client, network="agents", internal=True),
                health_interval_s=10.0,
                health_sleep=Tick(),
            ),
            ready_poll_s=0.0,
            sleep=NoSleep(),
        )

    first = manager_with(first_docker)
    record = await first.deploy(TWO)
    await first.launcher.stop_all()

    class Old(TrackingDocker):
        def hardening_of(self, container_id: str) -> dict:
            found = super().hardening_of(container_id)
            found["Mounts"] = [
                m for m in found["Mounts"] if not m["Destination"].startswith("/artifacts/")
            ]
            return found

    later = Old(attached=("agents",))
    later.created = list(first_docker.created)

    touched = {r.deployment_id: r for r in await manager_with(later).reattach()}

    assert touched[record.deployment_id].status == DeploymentStatus.LOST
    assert touched[record.deployment_id].error.endswith("(Mounts)")


# --- sqlite 실패는 모든 공개 메서드에서 STOR_003 이고 잠금류만 재시도 가능 (#850) ----------------

_DEPLOYMENT = DeploymentRecord(deployment_id="d1", graph="g", version="1.0.0", status="ready")
_DEPLOYMENT_STORE_CALLS = {
    "upsert": lambda s: s.upsert(_DEPLOYMENT),
    "replace": lambda s: s.replace(_DEPLOYMENT, _DEPLOYMENT),
    "get": lambda s: s.get("d1"),
    "list": lambda s: s.list(),
}


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_deployment_store_replace_writes_only_over_the_record_it_was_given(tmp_path, kind):
    """상태 · updated_at 이 읽은 기록과 같을 때만 덮는다 — 사이에 다른 쓰기가 있으면 False
    (#1015)."""
    store = (
        InMemoryDeploymentStore()
        if kind == "memory"
        else SqliteDeploymentStore(path=tmp_path / "deployments.db")
    )
    starting = dataclasses.replace(_DEPLOYMENT, status="starting", updated_at="t1")
    ready = dataclasses.replace(starting, status="ready", updated_at="t2", error=None)
    stopped = dataclasses.replace(starting, status="stopped", updated_at="t3")

    assert store.replace(starting, ready) is False  # 기록이 없다
    store.create(starting)
    store.upsert(stopped)  # 다른 control plane 의 해체
    assert store.replace(starting, ready) is False
    assert store.get("d1") == stopped
    assert store.replace(stopped, ready) is True
    assert store.get("d1") == ready


def test_sqlite_deployment_store_replace_is_one_statement_not_get_then_upsert(
    tmp_path, monkeypatch
):
    """sqlite `replace` 는 다른 공개 메서드를 거치지 않는다 — 읽고 쓰는 사이에 다른 프로세스가 끼면
    대조가 무의미해진다 (#1015)."""
    store = SqliteDeploymentStore(path=tmp_path / "deployments.db")
    starting = dataclasses.replace(_DEPLOYMENT, status="starting", updated_at="t1")
    ready = dataclasses.replace(starting, status="ready", updated_at="t2", error=None)
    store.create(starting)

    def refuse(*_args, **_kwargs):
        raise AssertionError("replace must not go through another store method")

    for method in ("get", "upsert", "create", "list"):
        monkeypatch.setattr(store, method, refuse)
    assert store.replace(starting, ready) is True
    assert store.replace(starting, ready) is False
    monkeypatch.undo()
    assert store.get("d1") == ready


def _opened_deployment_store(tmp_path):
    path = tmp_path / "deployments.db"
    opened = SqliteDeploymentStore(path=path)
    opened.list()  # 스키마를 만들고 연결을 연다
    return opened, path


def test_deployment_store_methods_on_a_locked_database_raise_retryable_stor_003(tmp_path):
    from tests.fixtures.sqlite_faults import check_locked_is_retryable

    opened, path = _opened_deployment_store(tmp_path)

    check_locked_is_retryable(opened, opened._conn, path, _DEPLOYMENT_STORE_CALLS)


def test_deployment_store_methods_on_a_broken_schema_raise_permanent_stor_003(tmp_path):
    from tests.fixtures.sqlite_faults import check_broken_is_permanent, drop_tables

    opened, path = _opened_deployment_store(tmp_path)
    drop_tables(path, ("deployments",))

    check_broken_is_permanent(opened, _DEPLOYMENT_STORE_CALLS)


def test_a_lock_while_opening_the_deployment_store_is_retryable_and_leaves_no_connection(
    tmp_path, monkeypatch
):
    import sqlite3

    path = tmp_path / "deployments.db"
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: real_connect(*a, **{**kw, "timeout": 0})
    )
    opened = SqliteDeploymentStore(path=path)
    try:
        with pytest.raises(AaestroError) as caught:
            opened.list()
    finally:
        holder.rollback()
        holder.close()

    assert isinstance(caught.value.__cause__, sqlite3.OperationalError)
    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, True)
    assert opened._conn is None
    assert opened.list() == []


def test_a_lock_during_migration_is_retryable_and_leaves_no_connection(tmp_path, monkeypatch):
    """옛 스키마의 ALTER 가 잠금에 막히면 반쯤 마이그레이션된 연결을 남기지 않는다 (#850)."""
    import sqlite3

    path = tmp_path / "deployments.db"
    with sqlite3.connect(path) as old:
        old.execute(
            "CREATE TABLE deployments (deployment_id TEXT PRIMARY KEY, graph TEXT, version TEXT, "
            "status TEXT, agents TEXT, error TEXT, updated_at TEXT)"
        )
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")  # 읽기는 통과하고 ALTER (쓰기) 만 막는다
    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: real_connect(*a, **{**kw, "timeout": 0})
    )
    opened = SqliteDeploymentStore(path=path)
    try:
        with pytest.raises(AaestroError) as caught:
            opened.list()
    finally:
        holder.rollback()
        holder.close()

    assert isinstance(caught.value.__cause__, sqlite3.OperationalError)
    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, True)
    assert opened._conn is None
    assert opened.list() == []


def assert_read_as_lost(found: DeploymentRecord | None, column: str) -> None:
    """손상 행은 못 읽은 열만 비우고 LOST 로 읽힌다 — 열 이름만 싣고 값은 싣지 않는다 (#1261)."""
    assert found is not None
    assert (found.deployment_id, found.status) == ("d1", DeploymentStatus.LOST)
    assert found.unreadable == (column,)
    assert found.error == f"deployment row could not be decoded: {column}"


@pytest.mark.parametrize(
    "bad", ["{not json", "5", '["not an agent"]'], ids=["json", "scalar", "shape"]
)
@pytest.mark.parametrize(
    "read", [lambda s: s.get("d1"), lambda s: s.list()[0]], ids=["get", "list"]
)
def test_a_corrupted_deployment_row_reads_as_lost(tmp_path, read, bad):
    import sqlite3

    opened, path = _opened_deployment_store(tmp_path)
    opened.upsert(_DEPLOYMENT)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE deployments SET agents = ?", (bad,))

    assert_read_as_lost(read(opened), "agents")


# --- 손상 행의 모양은 열마다 거른다 — 부류 전체가 LOST 로 읽힌다 (#850 · #1261) ------------

_AGENT = {
    "name": "w",
    "replica": 0,
    "container_id": "c",
    "image": "i",
    "control_port": 1,
    "token": "t",
    "a2a_port": None,
    "access_credential": "",
}


def _agents_json(**changes):
    import json

    return json.dumps([{**_AGENT, **changes}])


def _stored_deployment(tmp_path, column, value):
    """DB 행의 한 열을 바꿔 둔 저장소 — 문자열 열의 비문자열은 BLOB 으로 넣는다 (친화도 회피)."""
    import sqlite3

    opened, path = _opened_deployment_store(tmp_path)
    opened.upsert(_DEPLOYMENT)
    with sqlite3.connect(path) as conn:
        conn.execute(f"UPDATE deployments SET {column} = ?", (value,))  # noqa: S608
    return opened


_MALFORMED_DEPLOYMENT_COLUMNS = [
    *[(c, b"x") for c in ("graph", "version", "status", "updated_at", "a2a_secret")],
    ("error", b"x"),
    ("declared", "[[1]]"),
    ("declared", '"ab"'),
    ("declared", "5"),
    ("declared", b"[]"),
    ("model_overrides", "[]"),
    ("model_overrides", '{"n": 1}'),
    ("model_overrides", '{"n": []}'),
    ("model_overrides", b"{}"),
    ("agents", "{}"),
    ("agents", "[5]"),
    ("agents", b"[]"),
    ("agents", _agents_json(name=["w"])),
    ("agents", _agents_json(name=5)),
    ("agents", _agents_json(replica="0")),
    ("agents", _agents_json(replica=True)),
    ("agents", _agents_json(control_port=None)),
    ("agents", _agents_json(a2a_port="9")),
    ("agents", _agents_json(token=None)),
    ("agents", _agents_json(extra=1)),
]


@pytest.mark.parametrize(("column", "bad"), _MALFORMED_DEPLOYMENT_COLUMNS)
@pytest.mark.parametrize(
    "call",
    [lambda s: s.get("d1"), lambda s: s.list()[0]],
    ids=["get", "list"],
)
def test_a_malformed_deployment_column_reads_as_lost(tmp_path, call, column, bad):
    opened = _stored_deployment(tmp_path, column, bad)

    assert_read_as_lost(call(opened), column)
    assert not opened._conn.in_transaction


@pytest.mark.parametrize(
    ("column", "good"),
    [
        ("declared", "[]"),
        ("model_overrides", "{}"),
        ("model_overrides", '{"n0": {"name": "m"}}'),
        ("a2a_secret", ""),
        ("error", None),
        ("agents", "[]"),
        ("agents", _agents_json()),
        ("agents", _agents_json(a2a_port=9100, access_credential="c")),
    ],
)
def test_boundary_deployment_rows_still_read(tmp_path, column, good):
    opened = _stored_deployment(tmp_path, column, good)

    assert opened.get("d1") is not None
    assert len(opened.list()) == 1


@pytest.mark.parametrize("column", ["agents", "declared", "model_overrides"])
@pytest.mark.parametrize(
    "call",
    [lambda s: s.get("d1"), lambda s: s.list()[0]],
    ids=["get", "list"],
)
def test_deeply_nested_json_in_a_deployment_row_reads_as_lost(tmp_path, call, column):
    """깊은 중첩은 RecursionError 로 오는데 RuntimeError 라 ValueError 만 받으면 새어 나간다."""
    opened = _stored_deployment(tmp_path, column, "[" * 100_000)

    assert_read_as_lost(call(opened), column)
    assert not opened._conn.in_transaction


@pytest.mark.parametrize(
    "agent",
    [
        {**_AGENT, "zzsecret_key": 1},
        {k: v for k, v in _AGENT.items() if k != "token"},
    ],
    ids=["unknown-key", "missing-key"],
)
def test_an_agent_with_the_wrong_keys_is_rejected_without_naming_the_keys(tmp_path, agent):
    import json

    opened = _stored_deployment(tmp_path, "agents", json.dumps([agent]))

    found = opened.get("d1")

    assert_read_as_lost(found, "agents")  # 고정 문구와 열 이름뿐이다
    assert found.agents == ()


def test_an_agent_entry_without_the_optional_keys_still_reads(tmp_path):
    """옛 기록은 a2a_port · access_credential 이 없다 — 선택 키는 필수가 아니다 (#850)."""
    import json

    old = {k: v for k, v in _AGENT.items() if k not in ("a2a_port", "access_credential")}
    opened = _stored_deployment(tmp_path, "agents", json.dumps([old]))

    found = opened.get("d1")
    assert found is not None
    assert found.agents[0].a2a_port is None
    assert found.agents[0].access_credential == ""
    assert len(opened.list()) == 1


def test_a_malformed_deployment_id_raises_permanent_stor_003(tmp_path):
    opened = _stored_deployment(tmp_path, "deployment_id", b"x")

    with pytest.raises(AaestroError) as caught:
        opened.list()

    assert (caught.value.code, caught.value.retryable) == (ErrorCode.STOR_003, False)


# --- #476 2단계: 이름 점유를 풀고 해체 · 재부착을 배포 단위로 --------------------------------


def make_legacy(docker: TrackingDocker, agent: str, *, label: str | None) -> str:
    """옛 이름 컨테이너를 흉내 낸다 — 배포 라벨은 ``label`` (None 이면 라벨 없음)."""
    created = next(c for c in docker.created if is_container(c, agent))
    created["name"] = f"aaestro-{agent}-0"
    labels = dict(created["labels"])
    if label is None:
        labels.pop("aaestro.deployment", None)
    else:
        labels["aaestro.deployment"] = label
    created["labels"] = labels
    return created["name"]


def before_889(docker: TrackingDocker, store: InMemoryDeploymentStore, deployment_id: str) -> None:
    """#889 이전 배포를 흉내 낸다 — 이름 표에 행이 없고, 해시 이름의 컨테이너는 #476 이름이다."""
    for row in store.names_of(deployment_id):
        for created in docker.created:  # 이미 옛 이름으로 바꾼 것 (`make_legacy`) 은 그대로 둔다
            if row.kind is NameKind.AGENT and created["name"] == row.name:
                created["name"] = prehash_container_name(deployment_id, row.agent, int(row.member))
    store.drop_names(deployment_id)


async def test_two_deployments_of_the_same_agents_are_both_ready(workspace, docker, healthy):
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)

    first = await manager.deploy(WIRED)
    second = await manager.deploy(WIRED)

    assert first.status == second.status == DeploymentStatus.READY
    assert first.deployment_id != second.deployment_id
    ports = {a.a2a_port for a in (*first.agents, *second.agents)}
    assert len(ports) == 4, "배포마다 레플리카의 A2A 포트가 따로다"
    assert len(manager.launcher.replicas_of(ALPHA)) == 2
    await manager.launcher.stop_all()


async def test_tearing_down_one_deployment_leaves_the_other_whole(workspace, docker, healthy):
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    first = await manager.deploy(WIRED)
    second = await manager.deploy(WIRED)
    keep = second.deployment_id
    survivor_id = next(a.container_id for a in second.agents if a.name == ALPHA)
    port = next(a.a2a_port for a in second.agents if a.name == ALPHA)
    token = manager.launcher.issuer.known(keep, ALPHA)

    assert (await manager.teardown(first.deployment_id)).status == DeploymentStatus.STOPPED

    assert [x.deployment for x in manager.launcher.replicas_of(ALPHA)] == [keep]
    assert survivor_id not in docker.removed
    assert port_of(manager.launcher.ports, ALPHA) == port
    assert manager.launcher.issuer.known(keep, ALPHA) == token
    assert manager.get(keep).status == DeploymentStatus.READY
    await manager.launcher.stop_all()


async def test_only_a_duplicate_inside_one_deployment_is_rt_010(workspace, docker, healthy):
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    record = await manager.deploy(WIRED)

    with pytest.raises(AaestroError) as excinfo:
        await manager.launcher.start(
            manager.catalog.agent(ALPHA), deployment=record.deployment_id, replica=0
        )

    assert excinfo.value.code == ErrorCode.RT_010
    await manager.launcher.stop_all()


async def test_a_new_control_plane_reattaches_every_deployment_by_its_own_names(
    workspace, docker, healthy
):
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    a = await first.deploy(WIRED)
    b = await first.deploy(WIRED)

    second = wired_manager(workspace, docker, store)
    touched = await second.reattach()

    assert {r.deployment_id for r in touched} == {a.deployment_id, b.deployment_id}
    assert all(r.status == DeploymentStatus.READY for r in touched)
    assert {k[0] for k in second.launcher.launched} == {a.deployment_id, b.deployment_id}
    assert len(second.launcher.launched) == 4
    # 키마다 그 배포 · 레플리카가 기동 때 기록한 컨테이너를 쥔다 — 두 배포의 것이 엇갈리지 않는다
    recorded = {
        (r.deployment_id, x.name, x.replica): x.container_id for r in (a, b) for x in r.agents
    }
    held = {k: v.handle.container_id for k, v in second.launcher.launched.items()}
    assert held == recorded
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_reattach_adopts_an_old_named_container_only_when_its_label_matches(
    workspace, docker, healthy
):
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    make_legacy(docker, ALPHA, label=record.deployment_id)
    make_legacy(docker, BETA, label="dep-someone-else")
    before_889(docker, store, record.deployment_id)

    second = wired_manager(workspace, docker, store)
    [after] = await second.reattach()

    # alpha 는 라벨이 맞아 옛 이름으로 붙고, beta 는 남의 것이라 붙지 않아 배포가 lost 다
    assert has_launched(second.launcher, ALPHA)
    assert not has_launched(second.launcher, BETA)
    assert after.status == DeploymentStatus.LOST
    assert BETA in (after.error or "")
    await first.launcher.stop_all()


async def test_reattach_adopts_an_unlabeled_old_container_only_for_the_sole_holder(
    workspace, docker, healthy
):
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    only = await first.deploy(WIRED)
    make_legacy(docker, ALPHA, label=None)
    make_legacy(docker, BETA, label=None)
    before_889(docker, store, only.deployment_id)

    second = wired_manager(workspace, docker, store)
    [after] = await second.reattach()

    assert after.status == DeploymentStatus.READY, after.error
    assert has_launched(second.launcher, ALPHA) and has_launched(second.launcher, BETA)
    assert only.deployment_id == after.deployment_id

    # 넘겨받은 옛 이름이 표에 오른다 — 재시작 · 프록시 · peers 가 그 이름을 쓴다 (#889)
    assert {r.name for r in store.names_of(only.deployment_id)} == {
        f"aaestro-{ALPHA}-0",
        f"aaestro-{BETA}-0",
    }

    # 같은 에이전트를 쥔 배포가 둘이면 라벨 없는 옛 컨테이너가 누구의 것인지 모른다 — 붙지 않는다
    third = wired_manager(workspace, docker, store)
    other = await third.deploy(WIRED)
    store.drop_names(only.deployment_id)  # 아직 넘겨받지 않은 #889 이전 배포
    fourth = wired_manager(workspace, docker, store)
    touched = {r.deployment_id: r for r in await fourth.reattach()}
    assert touched[only.deployment_id].status == DeploymentStatus.LOST
    assert touched[other.deployment_id].status == DeploymentStatus.READY
    for m in (first, second, third, fourth):
        await m.launcher.stop_all()


async def test_an_agent_key_shaped_like_a_former_container_name_is_refused(
    workspace, docker, healthy
):
    """#889 — 에이전트 ``dep-<A>-x`` 의 옛 이름은 배포 A 의 에이전트 ``x`` 의 #476 이름과 같았다.

    선언 키가 ULID 가 된 뒤 (#1137) 그런 이름의 에이전트는 선언 자체가 거절된다.
    """
    store = InMemoryDeploymentStore()
    write(workspace / "agents" / ALPHA / "manifest.yaml", agent_doc(ALPHA))
    write(workspace / "graphs" / f"{GA}.yaml", graph_doc(GA, [ALPHA]))
    first = wired_manager(workspace, docker, store)
    a = await first.deploy(GA)
    lookalike = f"{a.deployment_id}-{ALPHA}"

    with pytest.raises(AaestroError) as caught:
        Catalog.under(workspace).agent_path(lookalike)

    assert caught.value.code == ErrorCode.VAL_002
    await first.launcher.stop_all()


async def test_tearing_down_y_leaves_the_unlabeled_old_container_x_adopted(
    workspace, docker, healthy
):
    """#476 — 이름 점유가 풀려 라벨 없는 옛 컨테이너가 누구의 것인지는 holder 가 가른다."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    x = await first.deploy(WIRED)
    make_legacy(docker, ALPHA, label=None)
    before_889(docker, store, x.deployment_id)
    second = wired_manager(workspace, docker, store)
    await second.reattach()  # X 가 유일한 holder 라 옛 컨테이너를 넘겨받는다
    legacy_id = docker.find(f"aaestro-{ALPHA}-0")
    assert legacy_id is not None and has_launched(second.launcher, ALPHA)
    y = await second.deploy(WIRED)

    assert (await second.teardown(y.deployment_id)).status == DeploymentStatus.STOPPED

    assert legacy_id not in docker.removed, "Y 의 해체가 X 의 옛 컨테이너를 지웠다"
    assert second.get(x.deployment_id).status == DeploymentStatus.READY
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_teardown_keeps_the_port_of_an_old_named_container_it_could_not_remove(
    workspace, docker, healthy
):
    """#671 — 옛 이름으로 남은 컨테이너의 포트를 해체가 놓지 않는다."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    for agent in (ALPHA, BETA):
        make_legacy(docker, agent, label=record.deployment_id)
    before_889(docker, store, record.deployment_id)
    second = wired_manager(workspace, docker, store)
    second.secrets = EnvSecretSource({})  # 다시 세울 수 없다 — 붙지 않고 lost, 컨테이너는 남는다
    await second.reattach()
    ports = second.launcher.ports
    assert ports is not None and len(ports.assigned) == 2

    # launcher 가 둘 다, 라벨 정리가 첫째를 지우지 못한다 (#1282)
    docker._remove_failures = 3  # noqa: SLF001
    unfinished = await second.teardown(record.deployment_id)

    assert unfinished.status == DeploymentStatus.LOST
    assert len(ports.assigned) == 1, "제거에 실패한 옛 이름 컨테이너의 포트를 놓았다"
    await first.launcher.stop_all()


async def test_a_rollback_with_a_start_still_settling_is_lost_and_ports_stay_per_deployment(
    workspace, healthy
):
    """#686 — 정리 중인 기동을 남긴 되감기는 LOST 이고, 다른 배포는 자기 포트를 받는다."""
    wired_workspace(workspace)
    docker = HeldClient("create")
    manager = wired_manager(workspace, docker)  # type: ignore[arg-type]
    manager.launcher.engine.cancel_wait_s = 0.01
    ports = manager.launcher.ports
    assert ports is not None
    deploying = asyncio.create_task(manager.deploy(WIRED))
    try:
        await until(lambda: len(docker.held) >= 1)
        deploying.cancel()
        await until(deploying.done, timeout_s=1.0)
        [cut] = manager.deployments()
        assert cut.status == DeploymentStatus.LOST, "정리 중 기동을 남긴 배포를 FAILED 로 적었다"
        held = ports.held(cut.deployment_id, ALPHA)
        assert held is not None

        docker.steps.clear()  # 이후의 생성은 붙잡지 않는다
        other = await manager.deploy(WIRED)
        assert other.status == DeploymentStatus.READY
        mine = ports.held(other.deployment_id, ALPHA)
        assert mine is not None and mine != held, "정리 중인 포트를 다른 배포가 받았다"
    finally:
        docker.release()
    await manager.launcher.engine.settle_cleanups()

    assert ports.held(other.deployment_id, ALPHA) == mine, "정리가 새 배포의 포트를 놓았다"
    await manager.launcher.stop_all()


async def test_reattach_verifies_and_reserves_an_old_named_container(
    workspace, docker, healthy, monkeypatch
):
    """옛 이름으로 넘겨받는 컨테이너도 격리를 대조하고 A2A 포트를 예약한다 (#476)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    held = {a.a2a_port for a in record.agents}
    for agent in (ALPHA, BETA):
        make_legacy(docker, agent, label=record.deployment_id)
    before_889(docker, store, record.deployment_id)
    legacy_ids = {docker.find(f"aaestro-{ALPHA}-0"), docker.find(f"aaestro-{BETA}-0")}
    second = wired_manager(workspace, docker, store)
    engine = second.launcher.engine
    verified: list[str] = []
    real = engine.verify_isolation

    async def spy(agent, image, container_id, expected):
        verified.append(container_id)
        return await real(agent, image, container_id, expected)

    monkeypatch.setattr(engine, "verify_isolation", spy)

    [after] = await second.reattach()

    assert after.status == DeploymentStatus.READY, after.error
    assert set(verified) == legacy_ids, "옛 이름 컨테이너의 격리를 대조하지 않았다"
    assert second.launcher.ports is not None
    assert set(second.launcher.ports.assigned.values()) == held
    await second.launcher.stop_all()
    await first.launcher.stop_all()


def no_hashed_rows(store: InMemoryDeploymentStore, deployment_id: str) -> bool:
    """표의 어느 행도 해시 이름이 아니다 — 옛 이름만 넘겨받혔다."""
    return all(
        row.name != hashed_name(row.kind, deployment_id, row.agent, row.member)
        for row in store.names_of(deployment_id)
    )


async def test_a_failed_former_name_lookup_writes_no_hashed_name_and_is_retried(
    workspace, docker, healthy, monkeypatch
):
    """#889 qa — 옛 이름 조회가 실패하면 그 배포는 해시 이름을 적기 전에 lost 로 닫힌다.

    해시 이름이 표에 먼저 오르면 옛 컨테이너를 다시는 넘겨받지 못한다. 다음 재부착이 다시 본다.
    """
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    before_889(docker, store, record.deployment_id)
    old = prehash_container_name(record.deployment_id, ALPHA, 0)
    find = docker.find

    def hiccup(name: str) -> str | None:
        if name == old:
            raise RuntimeError("daemon hiccup")
        return find(name)

    monkeypatch.setattr(docker, "find", hiccup)
    second = wired_manager(workspace, docker, store)
    with structlog.testing.capture_logs() as logs:
        [after] = await second.reattach()

    assert after.status == DeploymentStatus.LOST
    assert no_hashed_rows(store, record.deployment_id), "조회가 실패했는데 해시 이름을 적었다"
    assert docker.find(hashed_name(NameKind.AGENT, record.deployment_id, ALPHA, "0")) is None
    warned = [
        e
        for e in logs
        if e["event"] == "former container name not adopted; lookup or record failed"
    ]
    assert [(e["agent"], e["error_code"]) for e in warned] == [(ALPHA, "INTERNAL_001")]

    monkeypatch.setattr(docker, "find", find)
    third = wired_manager(workspace, docker, store)
    await third.reattach()

    assert old in {r.name for r in store.names_of(record.deployment_id)}
    await third.launcher.stop_all()
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_a_failed_former_sidecar_lookup_writes_no_hashed_name_and_is_retried(
    workspace, docker, healthy, monkeypatch
):
    """사이드카도 같다 — 조회 실패 뒤에 해시 이름의 사이드카를 또 세우지 않는다 (#889 qa)."""
    with_sidecar(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(TWO)
    old = f"aaestro-{record.deployment_id}-{ALPHA}--mcp-search"
    next(c for c in docker.created if c["name"] == sidecar_name(record))["name"] = old
    before_889(docker, store, record.deployment_id)
    find = docker.find

    def hiccup(name: str) -> str | None:
        if name == old:
            raise RuntimeError("daemon hiccup")
        return find(name)

    monkeypatch.setattr(docker, "find", hiccup)
    second = wired_manager(workspace, docker, store)
    with structlog.testing.capture_logs() as logs:
        [after] = await second.reattach()

    assert after.status == DeploymentStatus.LOST
    assert no_hashed_rows(store, record.deployment_id), "조회가 실패했는데 해시 이름을 적었다"
    assert find(sidecar_name(record)) is None, "옛 사이드카 옆에 해시 이름으로 또 세웠다"
    warned = [
        e for e in logs if e["event"] == "former mcp sidecar not adopted; lookup or record failed"
    ]
    assert [(e["mcp_server"], e["error_code"]) for e in warned] == [("search", "INTERNAL_001")]

    monkeypatch.setattr(docker, "find", find)
    third = wired_manager(workspace, docker, store)
    await third.reattach()

    assert third.sidecar_hosts(record.deployment_id, ALPHA) == {"search": old}
    await third.launcher.stop_all()
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_an_old_record_without_declared_agents_still_adopts_its_former_sidecar(
    workspace, docker, healthy
):
    """`declared` 가 비어 있는 옛 기록도 레플리카의 에이전트로 사이드카 이름을 넘겨받는다."""
    with_sidecar(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(TWO)
    old = f"aaestro-{record.deployment_id}-{ALPHA}--mcp-search"
    next(c for c in docker.created if c["name"] == sidecar_name(record))["name"] = old
    before_889(docker, store, record.deployment_id)
    store.upsert(DeploymentRecord(**{**store.get(record.deployment_id).__dict__, "declared": ()}))

    second = wired_manager(workspace, docker, store)
    await second.reattach()

    assert second.sidecar_hosts(record.deployment_id, ALPHA) == {"search": old}
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_a_name_that_cannot_be_recorded_loses_only_its_deployment(workspace, docker, healthy):
    """이름 충돌 (RT_010) 도 그 배포만 닫는다 — `reattach()` 가 멈추지 않는다 (#889 qa)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    broken = await first.deploy(WIRED)
    fine = await first.deploy(WIRED)
    before_889(docker, store, broken.deployment_id)
    old = prehash_container_name(broken.deployment_id, ALPHA, 0)
    # 그 옛 이름이 이미 다른 키에 적혀 있다 — 기록이 RT_010 으로 실패한다
    store.ensure_name(NameRow(old, "dep-other", ALPHA, NameKind.AGENT, "0"))

    second = wired_manager(workspace, docker, store)
    touched = {r.deployment_id: r for r in await second.reattach()}

    assert touched[broken.deployment_id].status == DeploymentStatus.LOST
    assert touched[fine.deployment_id].status == DeploymentStatus.READY
    assert no_hashed_rows(store, broken.deployment_id)
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_an_adopted_replica_is_restarted_under_its_former_name(workspace, docker, healthy):
    """#889 qa — 넘겨받은 레플리카의 재시작은 표의 옛 이름으로 다시 만든다."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    before_889(docker, store, record.deployment_id)
    old = prehash_container_name(record.deployment_id, ALPHA, 0)
    second = wired_manager(workspace, docker, store)
    [after] = await second.reattach()
    assert after.status == DeploymentStatus.READY, after.error
    # first 는 넘겨준 쪽이다 — 그 감시가 같은 레플리카를 따로 재시작하지 않게 뗀다 (#1180)
    for replica in list(first.launcher.launched.values()):
        await first.launcher.release(
            replica.agent, deployment=replica.deployment, replica=replica.replica
        )
    launched = second.launcher.launched[launched_key(second.launcher, ALPHA, 0)]
    # 직접 부르는 재시작 하나만 돈다 — 감시가 두 번째 재시작을 걸거나 대기 중 Ready 로 되돌리지 않게
    await second.launcher._unwatch(launched)
    second.launcher.restart_sleep = NoSleep()
    created_before = len(docker.created)
    launched.lifecycle.record_health(healthy=False, threshold=1)
    await second.launcher._restart(launched)

    [recreated] = [c for c in docker.created[created_before:] if is_container(c, ALPHA)]
    assert recreated["name"] == old
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_a_caller_reaches_an_adopted_callee_under_its_former_name(workspace, docker, healthy):
    """#889 qa — 넘겨받은 callee 의 옛 이름이 caller 의 peers 에 실린다 (해시 이름이 아니다)."""
    wired_workspace(workspace)
    store = InMemoryDeploymentStore()
    first = wired_manager(workspace, docker, store)
    record = await first.deploy(WIRED)
    before_889(docker, store, record.deployment_id)
    old = prehash_container_name(record.deployment_id, ALPHA, 0)
    second = wired_manager(workspace, docker, store)
    await second.reattach()

    beta = second.launcher.launched[launched_key(second.launcher, BETA, 0)]
    alpha_port = next(a.a2a_port for a in record.agents if a.name == ALPHA)
    assert beta.restart_args["secrets"][A2A_PEERS_ENV] == f"{ALPHA}={old}:{alpha_port}"
    await second.launcher.stop_all()
    await first.launcher.stop_all()


async def test_a_rolled_back_deployment_drops_its_names(manager, docker, monkeypatch):
    """되감겨 FAILED 로 끝난 배포의 이름 행은 남지 않는다 — 다시 쓰이지 않는다 (#889 qa)."""
    original = docker.create
    calls = {"n": 0}

    def flaky(**kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("daemon hiccup")
        return original(**kwargs)

    monkeypatch.setattr(docker, "create", flaky)

    with pytest.raises(AaestroError):
        await manager.deploy(TWO)

    [record] = manager.deployments()
    assert record.status == DeploymentStatus.FAILED
    assert manager.store.names_of(record.deployment_id) == []


async def test_a_rolled_back_deployment_keeps_its_cause_when_names_are_not_dropped(
    manager, docker, monkeypatch
):
    """되감기의 이름 정리가 실패해도 기동 실패의 원인이 올라가고, 해체가 이름을 지운다."""
    original = docker.create
    calls = {"n": 0}

    def flaky(**kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("daemon hiccup")
        return original(**kwargs)

    monkeypatch.setattr(docker, "create", flaky)
    failing_drop(manager.store)

    with pytest.raises(AaestroError) as raised:
        await manager.deploy(TWO)

    assert raised.value.code != "STOR_003"
    [record] = manager.deployments()
    assert record.status == DeploymentStatus.FAILED
    assert manager.store.names_of(record.deployment_id) != []
    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.FAILED
    assert manager.store.names_of(record.deployment_id) == []


# --- 해체가 남긴 사이드카의 quota 몫 (#476 리뷰) ---------------------------------------


def beta_fits(manager: DeploymentManager) -> bool:
    """beta 하나를 더 띄울 자리가 있는가 — launcher 의 quota 판정만 본다."""
    try:
        manager.launcher.admit(manager.catalog.agent(BETA), deployment="dep-probe")
    except AaestroError as err:
        assert err.code == ErrorCode.RT_006
        return False
    return True


def sidecars_not_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    """사이드카 컨테이너 제거가 실패한다 — 해체는 그 배포를 LOST 로 남긴다."""
    from aaestro.runtime.sidecars import McpSidecars

    async def refuse(self, agent, container_id):
        return False

    monkeypatch.setattr(McpSidecars, "_discard", refuse)


async def test_a_sidecar_left_by_a_teardown_keeps_its_share_until_one_removes_it(
    workspace, docker, healthy, monkeypatch
):
    """재부착하지 않은 배포는 선언 몫으로 센다 — LOST 로 남은 동안 세고, 다음 해체가 지우면 놓는다.

    global 한도 2.0: 남은 사이드카 1.0 + beta 1.5 = 2.5 는 거절, 사이드카가 없으면 1.5 로 통과.
    """
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")  # 배포 검증은 그룹의 선언 전부를 센다
    manager = sidecar_manager(workspace, docker)
    record = await manager.deploy(FIRST)
    sized(workspace, BETA, "1.5")
    with monkeypatch.context() as patch:
        sidecars_not_removed(patch)
        lost = await manager.teardown(record.deployment_id)
    assert lost.status == DeploymentStatus.LOST
    assert manager.launcher.replicas_of(ALPHA, deployment=record.deployment_id) == []

    assert not beta_fits(manager), "LOST 로 남은 사이드카의 몫이 빠졌다"

    stopped = await manager.teardown(record.deployment_id)
    assert stopped.status == DeploymentStatus.STOPPED
    assert beta_fits(manager), "지운 사이드카의 몫이 남았다"


@pytest.mark.parametrize(("beta", "fits"), [("1.5", False), ("1.0", True)])
async def test_a_left_reattached_sidecar_keeps_the_limits_it_was_started_with(
    workspace, docker, healthy, monkeypatch, beta, fits
):
    """재부착한 사이드카는 실제 한도로 남는다 — 실제 1.0 + beta 1.5 = 2.5 는 거절 (선언 0.25 로
    세면 1.75 로 통과한다). 대조군 beta 1.0 은 딱 2.0."""
    store = InMemoryDeploymentStore()
    second = await reattached_with_a_shrunk_sidecar(workspace, docker, store)
    sidecars_not_removed(monkeypatch)
    lost = await second.teardown(second.first_deployment.deployment_id)
    assert lost.status == DeploymentStatus.LOST
    sized(workspace, BETA, beta)

    assert beta_fits(second) is fits


async def test_a_teardown_counts_the_sidecars_while_it_removes_them(
    workspace, docker, healthy, monkeypatch
):
    """레플리카를 멈춘 뒤 사이드카를 치우기 전까지도 사이드카는 돈다 — 그 사이에도 몫을 센다."""
    from aaestro.runtime.sidecars import McpSidecars

    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")  # 배포 검증은 그룹의 선언 전부를 센다
    manager = sidecar_manager(workspace, docker)
    record = await manager.deploy(FIRST)
    sized(workspace, BETA, "1.5")
    seen: list[bool] = []
    original = McpSidecars.stop

    async def stop(self, agent, *, deployment):
        if agent == ALPHA:
            seen.append(beta_fits(manager))
        return await original(self, agent, deployment=deployment)

    monkeypatch.setattr(McpSidecars, "stop", stop)

    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED
    assert seen == [False], "해체 도중 사이드카의 몫이 빠졌다"
    assert beta_fits(manager)


async def test_a_failed_deploy_counts_the_sidecars_it_could_not_remove(
    workspace, docker, healthy, monkeypatch
):
    """레플리카가 서기 전에 넘어진 배포도 사이드카는 섰을 수 있다 — 되감기가 못 지우면 센다."""
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")
    manager = sidecar_manager(workspace, docker)

    async def broken_start(self, manifest, **kwargs):
        raise RuntimeError("daemon hiccup")

    monkeypatch.setattr(AgentLauncher, "start", broken_start)
    sidecars_not_removed(monkeypatch)
    with pytest.raises(RuntimeError):
        await manager.deploy(FIRST)
    [record] = manager.deployments()
    assert record.status == DeploymentStatus.LOST
    assert docker.find(sidecar_name(record)) is not None, "사이드카가 서지 않았다 — 검사가 공허하다"
    sized(workspace, BETA, "1.5")

    assert not beta_fits(manager), "되감기가 남긴 사이드카의 몫이 빠졌다"


async def test_a_sidecar_reservation_is_not_counted_twice_beside_its_replicas(
    workspace, docker, healthy
):
    """레플리카가 있는 자리는 예약을 사이드카 몫의 후보로만 센다 — alpha 0.5 + 사이드카 1.0 + beta
    0.5 = 2.0 은 통과한다. 두 번 세면 3.0 이다."""
    quota_workspace(workspace)
    with_sized_sidecar(workspace, "1.0")
    sized(workspace, BETA, "0.25")
    manager = sidecar_manager(workspace, docker)
    record = await manager.deploy(FIRST)
    manager.launcher.reserve_sidecars(manager.catalog.agent(ALPHA), deployment=record.deployment_id)
    sized(workspace, BETA, "0.5")

    assert beta_fits(manager)
    await manager.launcher.stop_all()


# --- secrets: 검증 ⇔ 기동 (#893) ----------------------------------------------------

SECRET_CASES = list(
    itertools.product(
        (False, True),  # terminated — 프록시가 종단하는 키 이름인가
        (False, True),  # local 원천에 있음
        (False, True),  # 소속 그룹 원천에 있음
        (False, True),  # global 원천에 있음
        (False, True),  # 그룹 목록에 있음
        (False, True),  # global 목록에 있음
        (False, True),  # 그룹 멤버
        (False, True),  # 프록시 있음
    )
)


def group_doc(name: str, secrets: list[str]) -> dict:
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Group",
        "metadata": {"name": name, "version": "0.1.0"},
        "spec": {"secrets": secrets},
    }


@pytest.mark.parametrize(
    (
        "terminated",
        "in_local",
        "in_group",
        "in_global",
        "group_lists",
        "global_lists",
        "member",
        "proxied",
    ),
    SECRET_CASES,
)
def test_validation_passes_exactly_when_launch_injects_the_planned_value(
    manager,
    workspace,
    terminated,
    in_local,
    in_group,
    in_global,
    group_lists,
    global_lists,
    member,
    proxied,
):
    """검증과 기동이 같은 계획을 본다 — 한쪽만 통과하는 배포가 없다 (#893)."""
    from aaestro.core.manifest import AgentManifest
    from aaestro.runtime.deployments import EgressEndpoints, Provision

    key = "ANTHROPIC_API_KEY" if terminated else "SEARCH_API_KEY"
    write(workspace / "groups" / "team.yaml", group_doc("team", [key] if group_lists else []))
    write(workspace / "groups" / "global.yaml", group_doc("global", [key] if global_lists else []))
    doc = agent_doc(GAMMA)
    doc["spec"]["runtime"] = {"env_allowlist": [key]}
    if member:
        doc["metadata"]["group"] = "team"
    manifest = AgentManifest.model_validate(doc)
    source = FakeSecretSource(
        local={GAMMA: {key: "local"}} if in_local else None,
        group={"team": {key: "group"}} if in_group else None,
        global_={key: "global"} if in_global else None,
    )
    author = Author(
        catalog=manager.catalog,
        providers=frozenset({"anthropic"}) if proxied else None,
        secrets=source,
    )
    manager.secrets = source
    if proxied:
        manager.egress = EgressEndpoints(
            connect_url="http://aaestro-egress:8080", providers_url="http://aaestro-egress:8081"
        )

    # 명세 그대로의 기대값 — 구현을 다시 쓰지 않고 규칙 문장을 옮긴 것이다
    if terminated and proxied:
        expected: str | None = None
    elif in_local:
        expected = "local"
    elif member and group_lists and in_group:
        expected = "group"
    elif global_lists and in_global:
        expected = "global"
    else:
        expected = "missing"

    report = author.validate(agents=[manifest])
    passed = not [
        f for f in report.findings if f.check == "env_allowlist" and f.details["agent"] == GAMMA
    ]
    try:
        env = manager._env_for(  # noqa: SLF001
            manifest, Provision(env={}, mounts=(), a2a_port=None, image=None), "dep"
        )
    except AaestroError as err:
        assert err.code == ErrorCode.CFG_002
        launched = None
    else:
        launched = env.get(key)

    assert passed == (expected != "missing")
    assert passed == (launched is not None or expected is None)
    if passed:
        assert launched == expected


async def test_reattach_reads_the_source_again_through_the_same_plan(manager):
    """control plane 재시작 뒤 재부착은 원천을 다시 읽는다 — 같은 계획이라 목록 밖 키는 빠지고,
    지워진 키는 값 없는 CFG_002 다 (#893)."""
    manager.secrets = FakeSecretSource(global_={"ANTHROPIC_API_KEY": "old"})
    record = await manager.deploy(TWO)
    manager.secrets = FakeSecretSource(global_={"ANTHROPIC_API_KEY": "new", "STRAY_KEY": "s"})

    args = manager._restart_args_of(record, stewards={})  # noqa: SLF001

    assert {args[a]["secrets"]["ANTHROPIC_API_KEY"] for a in args} == {"new"}
    assert all("STRAY_KEY" not in args[a]["secrets"] for a in args)

    manager.secrets = FakeSecretSource()
    with pytest.raises(AaestroError) as excinfo:
        manager._restart_args_of(record, stewards={})  # noqa: SLF001
    assert excinfo.value.code == ErrorCode.CFG_002
    assert "new" not in str(excinfo.value) + str(excinfo.value.details)
    await manager.launcher.stop_all()


def test_a_value_that_fails_to_read_at_launch_is_cfg_002_without_the_value(manager, tmp_path):
    """검증은 키 이름만 본다 — 값 읽기 실패 (상한 초과 파일) 는 기동에서 값 없는 CFG_002 다."""
    from aaestro.runtime.deployments import Provision
    from aaestro.runtime.secret_source import MAX_SECRET_BYTES, FileSecretSource

    root = tmp_path / "secrets"
    (root / "global").mkdir(parents=True)
    (root / "global" / "ANTHROPIC_API_KEY").write_text("x" * (MAX_SECRET_BYTES + 1))
    # 원천은 group · other 가 쓸 수 있는 디렉토리를 거절한다 — umask 와 무관하게 막는다
    for path in (root, root / "global"):
        path.chmod(0o700)
    (root / "global" / "ANTHROPIC_API_KEY").chmod(0o600)
    manager.secrets = FileSecretSource(root)
    manifest = manager.catalog.agent(ALPHA)

    report = Author(catalog=manager.catalog, secrets=manager.secrets).validate(agents=[manifest])
    with pytest.raises(AaestroError) as excinfo:
        manager._env_for(  # noqa: SLF001
            manifest, Provision(env={}, mounts=(), a2a_port=None, image=None), "dep"
        )

    assert not [f for f in report.findings if f.check == "env_allowlist"]
    assert excinfo.value.code == ErrorCode.CFG_002
    assert "x" * 32 not in str(excinfo.value) + str(excinfo.value.details)


# --- 기동 중 해체 (#907) ---------------------------------------------------------


def gate_starts(
    manager: DeploymentManager, monkeypatch, *, nth: int
) -> tuple[asyncio.Event, asyncio.Event]:
    """`nth` 번째 컨테이너 기동을 붙잡는다 — (붙잡혔다, 풀어라). 해체 뒤에 풀어 늦게 끝난 기동을
    흉내 낸다 — 해체가 기동을 끊었으면 풀어도 아무 일이 없다."""
    engine = manager.launcher.engine
    original = engine.start
    entered, release = asyncio.Event(), asyncio.Event()
    calls = itertools.count(1)

    async def gated(spec):
        if next(calls) == nth:
            entered.set()
            await release.wait()
        return await original(spec)

    monkeypatch.setattr(engine, "start", gated)
    # 끊기지 않은 기동 (뮤테이션) 이 멈춘 레플리카를 기다리며 오래 돌지 않게
    manager.ready_timeout_s = 1.0
    return entered, release


def assert_nothing_left(manager: DeploymentManager, docker: TrackingDocker, dep: str) -> None:
    launcher = manager.launcher
    assert manager.get(dep).status == DeploymentStatus.STOPPED
    assert not [k for k in launcher.launched if k[0] == dep], "레플리카가 남았다"
    assert running(docker) == [], "컨테이너가 남았다"
    assert launcher.ports is not None
    assert all(port_of(launcher.ports, a) is None for a in (ALPHA, BETA)), "포트가 남았다"
    assert not [k for k in launcher.sidecars_reserved if k[0] == dep], "사이드카 예약이 남았다"
    assert not launcher.issuer.known(dep, ALPHA) and not launcher.issuer.known(dep, BETA)


@pytest.mark.parametrize("nth", [1, 2], ids=["first-agent", "second-agent"])
async def test_teardown_during_a_start_cancels_it_and_stays_stopped(
    workspace, docker, healthy, monkeypatch, nth
):
    """해체가 진행 중인 기동을 끊고 되감기를 기다린다 — 늦게 끝난 기동이 STOPPED 를 READY 로
    덮거나 레플리카를 남기지 않는다 (#907)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    entered, release = gate_starts(manager, monkeypatch, nth=nth)
    deploying = asyncio.create_task(manager.deploy(WIRED))
    await entered.wait()
    dep = manager.deployments()[0].deployment_id

    stopped = await manager.teardown(dep)
    release.set()

    assert stopped.status == DeploymentStatus.STOPPED
    with pytest.raises(AaestroError) as excinfo:
        await deploying
    assert excinfo.value.code == ErrorCode.RT_010
    assert_nothing_left(manager, docker, dep)


async def test_teardown_while_waiting_for_health_cancels_the_start(workspace, docker, monkeypatch):
    """준비 확인 (`_wait_ready`) 중의 해체도 기동을 끊는다 — 뜬 레플리카는 되감기가 지운다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    waiting, release = asyncio.Event(), asyncio.Event()

    async def never_ready(launched) -> None:
        waiting.set()
        await release.wait()  # 해체 뒤에 풀린다 — 끊기지 않았으면 READY 로 간다

    monkeypatch.setattr(manager, "_wait_ready", never_ready)
    deploying = asyncio.create_task(manager.deploy(WIRED))
    await waiting.wait()
    dep = manager.deployments()[0].deployment_id

    assert (await manager.teardown(dep)).status == DeploymentStatus.STOPPED
    release.set()
    with pytest.raises(AaestroError) as excinfo:
        await deploying
    assert excinfo.value.code == ErrorCode.RT_010
    assert_nothing_left(manager, docker, dep)


async def test_teardown_of_a_start_whose_rollback_cannot_remove_stays_lost(
    workspace, docker, healthy, monkeypatch
):
    """되감기와 해체가 컨테이너를 지우지 못하면 기존 규칙대로 LOST 로 남아 다음 해체가 지운다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    entered, release = gate_starts(manager, monkeypatch, nth=2)  # alpha 는 떴다
    deploying = asyncio.create_task(manager.deploy(WIRED))
    await entered.wait()
    dep = manager.deployments()[0].deployment_id
    docker._remove_failures = 10  # noqa: SLF001

    lost = await manager.teardown(dep)
    release.set()

    assert lost.status == DeploymentStatus.LOST
    with pytest.raises(AaestroError) as excinfo:
        await deploying
    assert excinfo.value.code == ErrorCode.RT_010
    assert manager.get(dep).status == DeploymentStatus.LOST, "취소된 기동이 기록을 덮었다"
    assert manager.launcher.replicas_of(ALPHA, deployment=dep)
    docker._remove_failures = 0  # noqa: SLF001
    assert (await manager.teardown(dep)).status == DeploymentStatus.STOPPED
    await manager.launcher.stop_all()


async def test_cancelling_the_deploy_caller_still_rolls_back(
    workspace, docker, healthy, monkeypatch
):
    """바깥 취소 (요청 끊김 · 종료) 는 전처럼 취소로 올라가고 기동은 되감긴다 — RT_010 이 아니다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    entered, _ = gate_starts(manager, monkeypatch, nth=2)
    deploying = asyncio.create_task(manager.deploy(WIRED))
    await entered.wait()

    deploying.cancel()
    with pytest.raises(asyncio.CancelledError):
        await deploying

    assert manager.deployments()[0].status == DeploymentStatus.FAILED
    assert running(docker) == []
    assert not manager.launcher.launched


def gate_rollback(manager: DeploymentManager, monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """되감기의 첫 단계 (`_rollback`) 를 붙잡는다 — (붙잡혔다, 풀어라)."""
    original = manager._rollback  # noqa: SLF001
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(launched) -> None:
        entered.set()
        await release.wait()
        await original(launched)

    monkeypatch.setattr(manager, "_rollback", gated)
    return entered, release


async def test_teardown_waits_for_the_rollback_of_the_start_it_cancelled(
    workspace, docker, healthy, monkeypatch
):
    """해체가 끊은 기동의 되감기가 끝날 때까지 해체가 기다린다 — 되감기의 FAILED 가 해체의
    STOPPED 를 덮지 않는다 (#907)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    entered, release = gate_starts(manager, monkeypatch, nth=2)
    rolling, finish = gate_rollback(manager, monkeypatch)
    deploying = asyncio.create_task(manager.deploy(WIRED))
    await entered.wait()
    dep = manager.deployments()[0].deployment_id

    tearing = asyncio.create_task(manager.teardown(dep))
    await rolling.wait()
    await asyncio.sleep(0.05)
    assert not tearing.done(), "해체가 되감기를 기다리지 않았다"
    finish.set()
    release.set()

    assert (await tearing).status == DeploymentStatus.STOPPED
    with pytest.raises(AaestroError) as excinfo:
        await deploying
    assert excinfo.value.code == ErrorCode.RT_010
    assert_nothing_left(manager, docker, dep)


async def test_teardown_during_a_failure_rollback_waits_without_cancelling_it(
    workspace, docker, healthy, monkeypatch
):
    """다른 실패로 이미 되감는 기동은 해체가 끊지 않고 기다린다 — deploy 는 원래 실패 코드를
    받고, 기록은 해체가 쓴 STOPPED 로 끝난다 (#907)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)

    async def unhealthy(launched) -> None:
        raise AaestroError(
            category=ErrorCategory.RUNTIME, code=ErrorCode.RT_002, message="not ready"
        )

    monkeypatch.setattr(manager, "_wait_ready", unhealthy)
    rolling, finish = gate_rollback(manager, monkeypatch)
    deploying = asyncio.create_task(manager.deploy(WIRED))
    await rolling.wait()
    dep = manager.deployments()[0].deployment_id

    tearing = asyncio.create_task(manager.teardown(dep))
    await asyncio.sleep(0.05)
    assert not tearing.done(), "해체가 되감기를 기다리지 않았다"
    finish.set()

    assert (await tearing).status == DeploymentStatus.STOPPED
    with pytest.raises(AaestroError) as excinfo:
        await deploying
    assert excinfo.value.code == ErrorCode.RT_002
    assert_nothing_left(manager, docker, dep)


async def test_cancelling_the_deploy_caller_during_a_teardown_rollback_leaves_nothing(
    workspace, docker, healthy, monkeypatch
):
    """해체가 끊어 되감는 중에 deploy 요청자가 끊겨도 되감기는 포트 · 신원까지 끝낸다 (#907)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    entered, release = gate_starts(manager, monkeypatch, nth=2)
    rolling, finish = gate_rollback(manager, monkeypatch)
    deploying = asyncio.create_task(manager.deploy(WIRED))
    await entered.wait()
    dep = manager.deployments()[0].deployment_id

    tearing = asyncio.create_task(manager.teardown(dep))
    await rolling.wait()
    deploying.cancel()
    await asyncio.sleep(0.05)
    finish.set()
    release.set()

    assert (await tearing).status == DeploymentStatus.STOPPED
    with pytest.raises(asyncio.CancelledError):
        await deploying
    assert_nothing_left(manager, docker, dep)


async def test_cancelling_the_deploy_caller_twice_still_finishes_the_rollback(
    workspace, docker, healthy, monkeypatch
):
    """되감기 중의 두 번째 취소도 되감기를 끊지 않는다 — 끝난 뒤 취소로 올라간다."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    entered, _ = gate_starts(manager, monkeypatch, nth=2)
    rolling, finish = gate_rollback(manager, monkeypatch)
    deploying = asyncio.create_task(manager.deploy(WIRED))
    await entered.wait()

    deploying.cancel()
    await rolling.wait()
    deploying.cancel()
    await asyncio.sleep(0.05)
    assert not deploying.done(), "되감기가 끝나기 전에 취소가 올라갔다"
    finish.set()

    with pytest.raises(asyncio.CancelledError):
        await deploying
    assert manager.deployments()[0].status == DeploymentStatus.FAILED
    launcher = manager.launcher
    assert running(docker) == []
    assert not launcher.launched
    assert launcher.ports is not None
    assert all(port_of(launcher.ports, a) is None for a in (ALPHA, BETA)), "포트가 남았다"
    assert not launcher.issuer.known(manager.deployments()[0].deployment_id, ALPHA)


class _OnTrack(dict):
    """기동 태스크를 추적표에 올리는 순간 `hook(task)` 을 부른다 — 첫 스텝 전의 틈을 흉내 낸다."""

    def __init__(self, hook) -> None:
        super().__init__()
        self._hook = hook

    def __setitem__(self, key, task) -> None:
        super().__setitem__(key, task)
        self._hook(key)


async def test_cancelling_the_deploy_caller_right_after_the_start_is_created_rolls_back(
    workspace, docker, healthy
):
    """기동 태스크를 만든 직후 요청자가 끊겨도 되감기가 돈다 — 기록이 STARTING 으로 남아
    선언을 쥐지 않는다 (#907, 기동 태스크는 첫 await 까지 바로 돈다)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    deploying: asyncio.Task = asyncio.create_task(manager.deploy(WIRED))
    manager._starts = _OnTrack(lambda _: deploying.cancel())  # noqa: SLF001

    with pytest.raises(asyncio.CancelledError):
        await deploying

    assert manager.deployments()[0].status == DeploymentStatus.FAILED
    assert not manager.in_use("graph", WIRED), "STARTING 기록이 선언을 쥐었다"
    launcher = manager.launcher
    assert running(docker) == [] and not launcher.launched
    assert launcher.ports is not None
    assert all(port_of(launcher.ports, a) is None for a in (ALPHA, BETA)), "포트가 남았다"


async def test_cancelling_the_first_start_leaves_no_token_behind(
    workspace, docker, healthy, monkeypatch
):
    """첫 기동 (`engine.start`) 이 취소돼도 발급된 토큰이 남지 않는다 (#983)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    entered, _ = gate_starts(manager, monkeypatch, nth=1)
    deploying = asyncio.create_task(manager.deploy(WIRED))
    await entered.wait()
    dep = manager.deployments()[0].deployment_id

    deploying.cancel()
    with pytest.raises(asyncio.CancelledError):
        await deploying

    assert not manager.launcher.issuer.known(dep, ALPHA)
    assert not manager.launcher.issuer.known(dep, BETA)


async def test_a_failed_first_start_leaves_no_token_behind(workspace, docker, healthy, monkeypatch):
    """취소가 아닌 실패로 끝난 첫 기동도 같다 (#983)."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)

    async def refuse(spec):
        raise AaestroError(
            category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="start refused"
        )

    monkeypatch.setattr(manager.launcher.engine, "start", refuse)
    with pytest.raises(AaestroError):
        await manager.deploy(WIRED)

    dep = manager.deployments()[0].deployment_id
    assert not manager.launcher.issuer.known(dep, ALPHA)
    assert not manager.launcher.issuer.known(dep, BETA)


async def test_a_teardown_right_after_the_start_is_created_ends_stopped(workspace, docker, healthy):
    """기동 태스크를 만든 직후의 해체도 기동을 끊고 STOPPED 로 끝난다 — deploy 는 RT_010."""
    wired_workspace(workspace)
    manager = wired_manager(workspace, docker)
    tearing: list[asyncio.Task] = []
    manager._starts = _OnTrack(  # noqa: SLF001
        lambda dep: tearing.append(asyncio.ensure_future(manager.teardown(dep)))
    )

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(WIRED)
    assert excinfo.value.code == ErrorCode.RT_010
    dep = manager.deployments()[0].deployment_id
    assert (await tearing[0]).status == DeploymentStatus.STOPPED
    assert_nothing_left(manager, docker, dep)


class GatedSleep:
    """기동의 health 대기 (`_wait_ready`) 첫 폴링에서 멈춘다 — 그 사이 다른 매니저가 끼어든다."""

    def __init__(self) -> None:
        self.entered, self.go = asyncio.Event(), asyncio.Event()

    async def __call__(self, _delay: float) -> None:
        if not self.go.is_set():
            self.entered.set()
            await self.go.wait()
        await asyncio.sleep(0)


class FailingGatedSleep(GatedSleep):
    """`GatedSleep` 과 같이 멈췄다가, 풀리면 health 마감 실패로 기동을 끝낸다 — 되감기 경로."""

    async def __call__(self, delay: float) -> None:
        await super().__call__(delay)
        raise AaestroError(
            ErrorCategory.RUNTIME, ErrorCode.RT_002, "agents did not become healthy", retryable=True
        )


async def _race_a_start_with_another_managers_teardown(
    workspace: Path, monkeypatch, terminal: DeploymentStatus, gate: GatedSleep
) -> tuple[dict, AaestroError | None]:
    """A 가 health 를 기다리는 사이 저장소를 함께 쓰는 B 가 해체한다 — 끝난 기록과 자원을 돌려준다.

    #907 의 장치 (`_starts` · `_teardowns`) 는 한 프로세스 안에서만 보인다 — B 는 A 의 기동을
    모른다.
    """
    store, docker = InMemoryDeploymentStore(), TrackingDocker()
    starter, stopper = _manager_on(workspace, docker, store), _manager_on(workspace, docker, store)
    starter.sleep = gate
    if terminal is DeploymentStatus.LOST:
        # B 의 해체가 사이드카를 지우지 못해 LOST 로 닫는다 — 실제 해체 경로의 한 갈래
        # (`sidecars` 는 부를 때마다 새로 만드는 프로퍼티라 B 의 `_stop_sidecars` 에 고장을 넣는다)
        async def left_behind(agent: str, deployment_id: str) -> bool:
            return True

        monkeypatch.setattr(stopper, "_stop_sidecars", left_behind)

    deploying = asyncio.create_task(starter.deploy(TWO))
    error: AaestroError | None = None
    try:
        await asyncio.wait_for(gate.entered.wait(), timeout=10)
        (starting,) = store.list()
        assert starting.status == DeploymentStatus.STARTING

        # B 는 A 의 기동을 모른다 — 저장소의 STARTING 기록을 보고 해체한다
        ended = await stopper.teardown(starting.deployment_id)
        assert ended.status == terminal
        assert store.get(starting.deployment_id).status == terminal

        gate.go.set()
        try:
            await asyncio.wait_for(deploying, timeout=10)
        except AaestroError as err:
            error = err
    finally:
        gate.go.set()
        if not deploying.done():
            deploying.cancel()

    # 기록과 남은 자원을 한 번에 본다 — 하나가 먼저 실패해 다른 쪽을 가리지 않게
    observed = {
        "status": store.get(starting.deployment_id).status,
        "launched": sorted(map(str, starter.launcher.launched)),
        "running": running(docker),
        "names": len(store.names_of(starting.deployment_id)),
    }
    await starter.launcher.stop_all()
    return observed, error


@pytest.mark.parametrize("terminal", [DeploymentStatus.STOPPED, DeploymentStatus.LOST])
async def test_deploy_raced_by_another_managers_teardown_keeps_the_terminal_record(
    workspace, healthy, monkeypatch, terminal
):
    """저장소를 함께 쓰는 다른 control plane 이 기동 중인 배포를 해체하면, 늦게 끝난 기동이 그
    종결 기록을 READY 로 덮지 않고 자기가 세운 컨테이너를 남기지 않는다 (#1015)."""
    observed, error = await _race_a_start_with_another_managers_teardown(
        workspace, monkeypatch, terminal, GatedSleep()
    )

    # 끝난 배포 (STOPPED) 의 이름 표는 비고, LOST 는 다음 해체가 쓰도록 남는다
    names = 0 if terminal is DeploymentStatus.STOPPED else observed["names"]
    assert observed == {"status": terminal, "launched": [], "running": [], "names": names}, (
        f"늦게 끝난 기동이 다른 매니저의 {terminal} 기록을 덮었거나 자원을 남겼다"
    )
    assert error is not None and error.code == ErrorCode.RT_010


@pytest.mark.parametrize("terminal", [DeploymentStatus.STOPPED, DeploymentStatus.LOST])
async def test_a_failed_start_raced_by_another_managers_teardown_keeps_the_terminal_record(
    workspace, healthy, monkeypatch, terminal
):
    """기동이 다른 이유로 실패해 되감아도 그 FAILED 가 다른 매니저의 종결 기록을 덮지 않는다
    (#1015)."""
    observed, error = await _race_a_start_with_another_managers_teardown(
        workspace, monkeypatch, terminal, FailingGatedSleep()
    )

    names = 0 if terminal is DeploymentStatus.STOPPED else observed["names"]
    assert observed == {"status": terminal, "launched": [], "running": [], "names": names}, (
        f"되감기가 다른 매니저의 {terminal} 기록을 FAILED 로 덮었거나 자원을 남겼다"
    )
    assert error is not None and error.code == ErrorCode.RT_002


async def test_a_start_leaving_resources_after_another_managers_teardown_marks_it_lost(
    workspace, healthy, monkeypatch
):
    """다른 매니저가 STOPPED 를 적은 뒤 이 기동의 되감기가 사이드카를 지우지 못하면, 끝난 기록 위에
    LOST 를 쓴다 — STOPPED 로 두면 teardown 이 바로 반환해 남은 것을 다시 지울 쪽이 없다 (#1015)."""
    store, docker = InMemoryDeploymentStore(), TrackingDocker()
    starter, stopper = _manager_on(workspace, docker, store), _manager_on(workspace, docker, store)
    gate = GatedSleep()
    starter.sleep = gate
    deploying = asyncio.create_task(starter.deploy(TWO))
    try:
        await asyncio.wait_for(gate.entered.wait(), timeout=10)
        (starting,) = store.list()
        assert (await stopper.teardown(starting.deployment_id)).status == DeploymentStatus.STOPPED

        # A 의 되감기만 사이드카를 지우지 못한다 — B 의 해체는 이미 끝났다
        async def left_behind(agent: str, deployment_id: str) -> bool:
            return True

        monkeypatch.setattr(starter, "_stop_sidecars", left_behind)
        gate.go.set()
        with pytest.raises(AaestroError) as excinfo:
            await asyncio.wait_for(deploying, timeout=10)
    finally:
        gate.go.set()
        if not deploying.done():
            deploying.cancel()

    assert excinfo.value.code == ErrorCode.RT_010
    assert store.get(starting.deployment_id).status == DeploymentStatus.LOST
    # 고장이 풀리면 다음 해체가 남은 것을 지우고 STOPPED 로 끝낸다
    monkeypatch.undo()
    ended = await stopper.teardown(starting.deployment_id)
    assert ended.status == DeploymentStatus.STOPPED
    assert running(docker) == []
    await starter.launcher.stop_all()


async def test_a_start_launching_after_another_managers_teardown_drops_its_names(
    workspace, healthy, monkeypatch
):
    """다른 매니저가 컨테이너를 세우기 전에 해체해 이름 표를 비웠으면, 그 뒤 이 기동이 적은
    이름도 되감기가 지운다 — 끝난 배포 (STOPPED) 의 표에 행이 남지 않는다 (#1015)."""
    store, docker = InMemoryDeploymentStore(), TrackingDocker()
    starter, stopper = _manager_on(workspace, docker, store), _manager_on(workspace, docker, store)
    entered, go = asyncio.Event(), asyncio.Event()
    launch = starter._launch

    async def gated_launch(*args, **kwargs):
        entered.set()
        await go.wait()
        return await launch(*args, **kwargs)

    monkeypatch.setattr(starter, "_launch", gated_launch)
    deploying = asyncio.create_task(starter.deploy(TWO))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        (starting,) = store.list()
        assert (await stopper.teardown(starting.deployment_id)).status == DeploymentStatus.STOPPED
        go.set()
        with pytest.raises(AaestroError) as excinfo:
            await asyncio.wait_for(deploying, timeout=10)
    finally:
        go.set()
        if not deploying.done():
            deploying.cancel()

    observed = {
        "status": store.get(starting.deployment_id).status,
        "running": running(docker),
        "names": list(store.names_of(starting.deployment_id)),
    }
    await starter.launcher.stop_all()
    assert observed == {"status": DeploymentStatus.STOPPED, "running": [], "names": []}
    assert excinfo.value.code == ErrorCode.RT_010


class _CancelAfterReady(InMemoryDeploymentStore):
    """READY 를 쓴 직후 deploy 태스크에 취소를 건다 — 요청이 끊긴 것과 같다."""

    def __init__(self) -> None:
        super().__init__()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.task: asyncio.Task | None = None

    def replace(self, seen, record) -> bool:
        written = super().replace(seen, record)
        ready = record.status == DeploymentStatus.READY
        if written and ready and seen.status == DeploymentStatus.STARTING:
            self.loop.call_soon_threadsafe(self.task.cancel)
        return written


@pytest.mark.parametrize("left", [False, True])
async def test_rollback_after_ready_is_not_lost_to_a_refresh_meanwhile(
    workspace, healthy, monkeypatch, left
):
    """READY 를 쓴 뒤 취소돼 되감는 동안 다른 레플리카가 갈아 끼워지고 조회가 들어와도, 되감기가
    FAILED (남은 것이 있으면 LOST) 를 쓴다 — 조회 갱신이 READY 를 새로 써서 되감기의 조건부 쓰기가
    빗나가면 컨테이너 없는 READY 가 남는다 (#1028)."""
    store, docker = _CancelAfterReady(), TrackingDocker()
    manager = _manager_on(workspace, docker, store)
    launcher = manager.launcher
    real_stop = launcher.stop
    refreshed: list[DeploymentStatus] = []

    async def stop(agent, *, deployment, replica):
        if not refreshed:
            # 다른 레플리카가 health 재시작으로 갈아 끼워졌다 (launcher 교체와 같은 결과)
            other = next(k for k in launcher.launched if k[1] != agent)
            old = launcher.launched[other]
            launcher.launched[other] = dataclasses.replace(
                old,
                handle=dataclasses.replace(
                    old.handle, container_id="replaced-" + old.handle.container_id
                ),
            )
            refreshed.append(manager.get(deployment).status)
        return await real_stop(agent, deployment=deployment, replica=replica)

    async def left_behind(agent: str, deployment_id: str) -> bool:
        return True

    launcher.stop = stop
    if left:
        monkeypatch.setattr(manager, "_stop_sidecars", left_behind)
    store.loop = asyncio.get_running_loop()
    store.task = asyncio.create_task(manager.deploy(TWO))
    with pytest.raises(asyncio.CancelledError):
        await store.task

    (record,) = store.list()
    expected = DeploymentStatus.LOST if left else DeploymentStatus.FAILED
    assert refreshed == [DeploymentStatus.READY]
    assert record.status == expected, f"rolled back but stored {record.status}"
    assert launcher.launched == {}
    if not left:
        assert list(store.names_of(record.deployment_id)) == []
    await launcher.stop_all()


async def test_refresh_after_a_finished_deploy_follows_the_replaced_container(workspace, healthy):
    """기동이 끝난 배포의 조회는 바뀐 컨테이너로 기록을 맞춘다 — 기동 중 갱신을 막는 가드가 끝난
    배포까지 막지 않는다 (#1028)."""
    store, docker = InMemoryDeploymentStore(), TrackingDocker()
    manager = _manager_on(workspace, docker, store)
    record = await manager.deploy(TWO)
    launcher = manager.launcher
    key = next(iter(launcher.launched))
    old = launcher.launched[key]
    launcher.launched[key] = dataclasses.replace(
        old, handle=dataclasses.replace(old.handle, container_id="replaced-1028")
    )

    seen = manager.get(record.deployment_id)

    assert "replaced-1028" in [a.container_id for a in seen.agents]
    assert "replaced-1028" in [a.container_id for a in store.get(record.deployment_id).agents]
    await launcher.stop_all()


# --- 굽지 못하는 구성의 배포 (#1019) ------------------------------------------------------


async def test_requirements_without_a_material_store_refuse_the_deploy(manager, docker, workspace):
    """재료 저장소가 없으면 requirements 가 설치될 길이 없다 — 기동 전에 거절한다."""
    root = workspace / "modules" / "skillsets" / "needs-six" / "0.1.0"
    shutil.copytree(REPO_ROOT / "modules" / "skillsets" / "run-notes" / "0.1.0", root)
    document = yaml.safe_load((root / "skillset.yaml").read_text(encoding="utf-8"))
    document["metadata"]["name"] = "needs-six"
    write(root / "skillset.yaml", document)
    (root / "requirements.txt").write_text("six==1.16.0\n", encoding="utf-8")
    manifest_path = workspace / "agents" / ALPHA / "manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["spec"]["skillsets"] = [{"ref": "skillsets/needs-six@0.1.0"}]
    write(manifest_path, manifest)

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(TWO)

    assert excinfo.value.code == ErrorCode.VAL_001
    assert any("skillset requirements" in f for f in excinfo.value.details["findings"])
    assert docker.created == [], "거절된 배포가 컨테이너를 띄웠다"
    assert manager.deployments() == [], "거절된 배포의 기록이 남았다"


async def test_materials_without_an_image_builder_refuse_the_deploy(manager, docker):
    """재료는 있는데 빌더가 없으면 굽지 않은 base 이미지로 뜨지 않는다."""
    materials = InMemoryMaterialStore()
    materials.put(Materials(agent=ALPHA, version="0.1.0", files={"src/agent.py": "MARK = 1"}))
    manager.author = Author(catalog=manager.catalog, materials=materials)
    assert manager.images is None

    with pytest.raises(AaestroError) as excinfo:
        await manager.deploy(TWO)

    assert excinfo.value.code == ErrorCode.RT_012
    assert excinfo.value.agent == ALPHA
    assert docker.created == [], "거절된 배포가 컨테이너를 띄웠다"
    assert manager.deployments() == [], "거절된 배포의 기록이 남았다"


def _needs_six_on_alpha(workspace) -> None:
    root = workspace / "modules" / "skillsets" / "needs-six" / "0.1.0"
    shutil.copytree(REPO_ROOT / "modules" / "skillsets" / "run-notes" / "0.1.0", root)
    document = yaml.safe_load((root / "skillset.yaml").read_text(encoding="utf-8"))
    document["metadata"]["name"] = "needs-six"
    write(root / "skillset.yaml", document)
    (root / "requirements.txt").write_text("six==1.16.0\n", encoding="utf-8")
    manifest_path = workspace / "agents" / ALPHA / "manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["spec"]["skillsets"] = [{"ref": "skillsets/needs-six@0.1.0"}]
    write(manifest_path, manifest)
    write(workspace / "graphs" / f"{SOLO_BETA}.yaml", graph_doc(SOLO_BETA, [BETA]))


@pytest.mark.parametrize("with_store", [False, True])
async def test_requirements_of_an_unused_agent_do_not_block_another_graph(
    manager, workspace, with_store
):
    """저장만 된 requirements 에이전트가 그 에이전트를 쓰지 않는 그래프의 배포를 막지 않는다."""
    _needs_six_on_alpha(workspace)
    if with_store:
        manager.author = Author(catalog=manager.catalog, materials=InMemoryMaterialStore())

    deployment = await manager.deploy(SOLO_BETA)

    assert deployment is not None


async def test_the_ask_hold_reaches_a_proxied_agent_and_a_restart_keeps_it(manager, docker):
    """#1073 — agentd 의 원격 MCP 도구 상한이 프록시의 ask 보류를 견디도록 설정 값을 넘긴다."""
    from aaestro.runtime.deployments import EgressEndpoints

    with_access(manager)
    manager.egress = EgressEndpoints(
        connect_url="http://aaestro-egress:8080",
        providers_url="http://aaestro-egress:8081",
        ask_timeout_s=123.0,
    )
    manager.proxy_transport = proxy_answering("anthropic")

    record = await manager.deploy(TWO)

    key = "AAESTRO_ACCESS_ASK_TIMEOUT_S"
    assert all(env_of(docker, a.name)[key] == "123.0" for a in record.agents)
    restart = manager._restart_args_of(record, stewards={})  # noqa: SLF001
    assert all(args["secrets"][key] == "123.0" for args in restart.values())
    await manager.launcher.stop_all()


async def test_without_an_egress_proxy_no_ask_hold_is_injected(manager, docker):
    record = await manager.deploy(TWO)

    assert all("AAESTRO_ACCESS_ASK_TIMEOUT_S" not in env_of(docker, a.name) for a in record.agents)
    await manager.launcher.stop_all()
