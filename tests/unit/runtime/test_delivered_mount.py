"""#372 — 오케스트레이터가 전달한 원문을 (배포, 에이전트) 컨테이너에 읽기 전용으로 건다."""

from __future__ import annotations

import os
import stat
import uuid
from pathlib import Path

import pytest

from aaestro.artifacts.delivery import delivered_root
from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.runtime.deployments import (
    DELIVERED_MOUNT_PATH,
    DeploymentManager,
    DeploymentStatus,
    InMemoryDeploymentStore,
)
from aaestro.runtime.docker.engine import DockerEngine
from aaestro.runtime.launcher import AgentLauncher
from aaestro.runtime.secret_source import EnvSecretSource
from tests.fixtures.builders import is_container
from tests.unit.runtime import test_deployments as base
from tests.unit.runtime.test_deployments import NoSleep, Tick, TrackingDocker

# 배포 시험의 fixture 를 그대로 쓴다 — 작업 공간 · Docker 대역 · 건강한 Control 클라이언트
workspace = base.workspace
docker = base.docker
healthy = base.healthy


def manager_with(
    workspace: Path,
    client: TrackingDocker,
    *,
    state_root: Path | None,
    store: InMemoryDeploymentStore | None = None,
    network: str | None = None,
) -> DeploymentManager:
    catalog = Catalog.under(workspace)
    engine = (
        DockerEngine(client=client)
        if network is None
        else DockerEngine(client=client, network=network, internal=True)
    )
    return DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=AgentLauncher(engine=engine, health_interval_s=10.0, health_sleep=Tick()),
        store=store or InMemoryDeploymentStore(),
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        ready_timeout_s=5.0,
        ready_poll_s=0.0,
        sleep=NoSleep(),
        state_artifact_root=state_root,
    )


def volumes_of(client: TrackingDocker, agent: str) -> dict:
    return next(c for c in client.created if is_container(c, agent))["volumes"]


async def test_the_delivered_directory_is_bound_read_only(workspace, docker, healthy, tmp_path):
    state_root = tmp_path / "state"
    manager = manager_with(workspace, docker, state_root=state_root)

    record = await manager.deploy("two")

    for agent in ("alpha", "beta"):
        source = str(delivered_root(state_root.resolve(), record.deployment_id, agent))
        assert volumes_of(docker, agent)[source] == {"bind": DELIVERED_MOUNT_PATH, "mode": "ro"}
    await manager.launcher.stop_all()


async def test_no_state_artifact_root_means_no_delivered_mount(workspace, docker, healthy):
    manager = manager_with(workspace, docker, state_root=None)

    await manager.deploy("two")

    binds = [v["bind"] for v in volumes_of(docker, "alpha").values()]
    assert DELIVERED_MOUNT_PATH not in binds
    await manager.launcher.stop_all()


async def test_a_relative_state_root_is_bound_by_its_absolute_path(
    workspace, docker, healthy, tmp_path, monkeypatch
):
    """상대 경로를 그대로 넘기면 Docker 가 이름 있는 볼륨으로 읽는다."""
    monkeypatch.chdir(tmp_path)
    manager = manager_with(workspace, docker, state_root=Path("state"))

    record = await manager.deploy("two")

    source = delivered_root(tmp_path.resolve() / "state", record.deployment_id, "alpha")
    assert str(source) in volumes_of(docker, "alpha")
    await manager.launcher.stop_all()


async def test_the_host_directory_is_world_readable_even_under_umask_077(
    workspace, docker, healthy, tmp_path
):
    """컨테이너 uid 1000 이 읽어야 한다 — 0700 이면 마운트는 되지만 읽히지 않는다."""
    state_root = tmp_path / "state"
    state_root.mkdir(mode=0o700)
    previous = os.umask(0o077)
    try:
        manager = manager_with(workspace, docker, state_root=state_root)
        record = await manager.deploy("two")
    finally:
        os.umask(previous)

    leaf = delivered_root(state_root, record.deployment_id, "alpha")
    for part in (leaf, leaf.parent, leaf.parent.parent):
        assert stat.S_IMODE(part.stat().st_mode) == 0o755, part
    # 저장소 루트는 오케스트레이터의 것이다 — 건드리지 않는다
    assert stat.S_IMODE(state_root.stat().st_mode) == 0o700
    await manager.launcher.stop_all()


async def test_an_unpreparable_directory_is_rt_001_and_starts_nothing(
    workspace, docker, healthy, tmp_path
):
    state_root = tmp_path / "state"
    state_root.write_text("not a directory", encoding="utf-8")
    manager = manager_with(workspace, docker, state_root=state_root)

    with pytest.raises(AaestroError) as caught:
        await manager.deploy("two")

    assert caught.value.code == ErrorCode.RT_001
    assert caught.value.details["error"] in {"FileExistsError", "NotADirectoryError"}
    assert docker.created == []


async def test_a_linked_agent_directory_is_rt_001_and_leaves_the_target_alone(
    workspace, docker, healthy, tmp_path, monkeypatch
):
    """링크를 따라가면 state 원문 디렉토리가 0755 로 열리고 컨테이너에 보인다."""
    fixed = uuid.UUID(int=1)
    monkeypatch.setattr(uuid, "uuid4", lambda: fixed)
    state_root = tmp_path / "state"
    target = state_root / "orchestrator--state"
    target.mkdir(parents=True)
    target.chmod(0o700)
    dep = f"dep-{fixed.hex[:12]}"
    for agent in ("alpha", "beta"):
        link = delivered_root(state_root.resolve(), dep, agent)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
    manager = manager_with(workspace, docker, state_root=state_root)

    with pytest.raises(AaestroError) as caught:
        await manager.deploy("two")

    assert caught.value.code == ErrorCode.RT_001
    assert caught.value.details == {"error": "symlink"}
    assert docker.created == []
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


async def test_a_state_root_link_loop_is_rt_001(workspace, docker, healthy, tmp_path):
    state_root = tmp_path / "state"
    state_root.symlink_to(state_root)
    manager = manager_with(workspace, docker, state_root=state_root)

    with pytest.raises(AaestroError) as caught:
        await manager.deploy("two")

    assert caught.value.code == ErrorCode.RT_001
    assert docker.created == []


async def test_reattach_accepts_a_container_with_the_delivered_mount(workspace, healthy, tmp_path):
    state_root = tmp_path / "state"
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()
    first = manager_with(
        workspace, first_docker, state_root=state_root, store=store, network="agents"
    )
    record = await first.deploy("two")
    await first.launcher.stop_all()

    later = TrackingDocker(attached=("agents",))
    later.created = list(first_docker.created)
    again = manager_with(workspace, later, state_root=state_root, store=store, network="agents")

    touched = {r.deployment_id: r for r in await again.reattach()}

    assert touched[record.deployment_id].status == DeploymentStatus.READY
    await again.launcher.stop_all()


async def test_reattach_of_a_container_without_the_delivered_mount_is_lost(
    workspace, healthy, tmp_path
):
    """마운트 없이 뜬 옛 컨테이너는 경화 대조에서 갈린다 — 재배포한다 (#719 와 같은 결)."""
    store = InMemoryDeploymentStore()
    first_docker = TrackingDocker()
    first = manager_with(workspace, first_docker, state_root=None, store=store, network="agents")
    record = await first.deploy("two")
    await first.launcher.stop_all()

    later = TrackingDocker(attached=("agents",))
    later.created = list(first_docker.created)
    again = manager_with(
        workspace, later, state_root=tmp_path / "state", store=store, network="agents"
    )

    touched = {r.deployment_id: r for r in await again.reattach()}

    assert touched[record.deployment_id].status == DeploymentStatus.LOST
    assert touched[record.deployment_id].error.endswith("(Mounts)")
