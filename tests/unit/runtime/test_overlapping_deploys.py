"""Deployments of the same agent coexist, each with its own MCP sidecar (#476).

사이드카와 그 네트워크의 이름에 배포 id 가 들어간다 — 같은 에이전트의 두 배포는 서로의 사이드카를
건드리지 않고, 한쪽을 해체해도 다른 쪽의 사이드카 · 네트워크는 남는다.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.runtime.control import ControlClient
from aaestro.runtime.deployments import (
    DeploymentRecord,
    DeploymentStatus,
    InMemoryDeploymentStore,
)
from aaestro.runtime.docker.engine import AGENT_LABEL, DockerEngine
from tests.fixtures.builders import is_container
from tests.fixtures.waiting import until
from tests.unit.runtime.test_deployments import (  # noqa: F401 — fixture
    agent_doc,
    docker,
    graph_doc,
    healthy,
    running,
    sidecar_manager,
    sidecar_name,
    sidecar_net,
    wired_manager,
    with_access,
    with_sidecar,
    workspace,
    write,
)


@pytest.fixture
def pair(workspace, docker, healthy):  # noqa: F811
    with_sidecar(workspace)
    return sidecar_manager(workspace, docker), docker


async def test_two_deployments_of_a_sidecar_agent_both_become_ready(pair):
    manager, fake = pair

    first = await manager.deploy("two")
    second = await manager.deploy("two")

    assert {first.status, second.status} == {DeploymentStatus.READY}
    names = [sidecar_name(first), sidecar_name(second)]
    assert names[0] != names[1]
    assert all(fake.find(n) is not None for n in names), "사이드카가 배포마다 서지 않았다"
    await manager.launcher.stop_all()


async def test_tearing_one_deployment_down_keeps_the_other_sidecar_and_network(pair):
    manager, fake = pair
    first = await manager.deploy("two")
    second = await manager.deploy("two")
    survivor = fake.find(sidecar_name(second))
    assert survivor is not None

    assert (await manager.teardown(first.deployment_id)).status == DeploymentStatus.STOPPED

    assert fake.find(sidecar_name(first)) is None
    assert sidecar_net(first) in fake.removed_networks
    assert fake.find(sidecar_name(second)) == survivor and survivor not in fake.removed
    assert sidecar_net(second) not in fake.removed_networks
    assert manager.get(second.deployment_id).status == DeploymentStatus.READY
    await manager.teardown(second.deployment_id)
    assert fake.find(sidecar_name(second)) is None


def overlap_workspace(root: Path) -> None:
    alpha = agent_doc("alpha")
    alpha["spec"]["a2a"] = {"enabled": True}
    alpha["spec"]["mcp"] = {
        "servers": [
            {
                "name": "search",
                "transport": "streamable-http",
                "sidecar": {"image": "mcp/search:0.3.0"},
            }
        ]
    }
    write(root / "agents" / "alpha" / "manifest.yaml", alpha)
    beta = agent_doc("beta")
    beta["spec"]["a2a"] = {"enabled": True}
    write(root / "agents" / "beta" / "manifest.yaml", beta)
    write(root / "graphs" / "solo.yaml", graph_doc("solo", ["alpha"]))
    write(root / "graphs" / "overlap.yaml", graph_doc("overlap", ["beta", "alpha"]))
    write(root / "graphs" / "pair.yaml", graph_doc("pair", ["alpha", "beta"]))


@pytest.fixture
def overlap(workspace, docker, healthy):  # noqa: F811
    overlap_workspace(workspace)
    return wired_manager(workspace, docker), docker


@pytest.fixture
def planes(workspace, docker, healthy):  # noqa: F811
    overlap_workspace(workspace)
    return (lambda store: wired_manager(workspace, docker, store)), docker


def ports(m):
    return dict(m.launcher.ports.assigned)


def interrupted(dep="dep-interrupted"):
    return DeploymentRecord(
        deployment_id=dep,
        graph="solo",
        version="1.0.0",
        status=DeploymentStatus.STARTING,
        updated_at="2026-10-14T00:00:00+00:00",
        a2a_secret="s",
        declared=("alpha",),
    )


async def test_rewinding_a_failed_overlapping_deploy_spares_the_running_deployment(
    overlap, monkeypatch
):
    """#473: 되감겨도 떠 있는 첫 배포의 사이드카 · 네트워크 · 포트 · 신원은 그대로다."""
    manager, fake = overlap
    registry = with_access(manager)
    first = await manager.deploy("solo")
    sc, p = fake.find(sidecar_name(first)), ports(manager)
    original = DockerEngine.start
    injected = []

    async def alpha_fails(self, spec):
        if is_container(spec, "alpha") and spec.labels["aaestro.deployment"] != first.deployment_id:
            injected.append(spec.name)
            raise AaestroError(category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="x")
        return await original(self, spec)

    monkeypatch.setattr(DockerEngine, "start", alpha_fails)
    with pytest.raises(AaestroError) as raised:
        await manager.deploy("overlap")
    assert injected, "주입한 RT_001 에 닿지 않았다"
    assert raised.value.code == ErrorCode.RT_001
    assert fake.find(sidecar_name(first)) == sc and sc not in fake.removed
    assert sidecar_net(first) not in fake.removed_networks
    assert ports(manager) == p
    [alpha] = first.agents
    assert registry.identify(alpha.access_credential) == "alpha"
    assert manager.get(first.deployment_id).status == DeploymentStatus.READY
    assert manager.launcher.replicas_of("alpha", deployment=first.deployment_id)
    await manager.launcher.stop_all()


async def test_tearing_down_an_interrupted_deployment_removes_unadopted_sidecar_and_network(planes):
    make, fake = planes
    store = InMemoryDeploymentStore()  # 이름 표는 배포 기록과 같은 저장소에 있다 (#889)
    first = make(store)
    rec = await first.deploy("solo")
    dep = rec.deployment_id
    store.upsert(interrupted(dep))
    m = make(store)
    assert (await m.teardown(dep)).status == DeploymentStatus.STOPPED
    assert fake.labeled({AGENT_LABEL: "alpha"}) == ()
    assert fake.find(sidecar_name(rec)) is None and sidecar_net(rec) in fake.removed_networks
    await first.launcher.stop_all()


async def test_tearing_down_a_lost_deployment_removes_its_sidecar_and_network(planes):
    make, fake = planes
    store = InMemoryDeploymentStore()
    first = make(store)
    rec = await first.deploy("solo")
    store.upsert(DeploymentRecord(**{**rec.__dict__, "status": DeploymentStatus.LOST}))
    r = make(store)
    assert (await r.teardown(rec.deployment_id)).status == DeploymentStatus.STOPPED
    assert fake.labeled({AGENT_LABEL: "alpha"}) == ()
    assert fake.find(sidecar_name(rec)) is None and sidecar_net(rec) in fake.removed_networks
    await first.launcher.stop_all()


async def test_teardown_finishes_as_lost_when_the_orphan_lookup_fails(planes, monkeypatch):
    make, fake = planes
    store = InMemoryDeploymentStore()
    store.upsert(interrupted())
    m = make(store)
    registry = with_access(m)
    revoked = []
    orig = registry.revoke_deployment
    registry.revoke_deployment = lambda d: (revoked.append(d), orig(d))[1]

    def unreachable(labels):
        raise ConnectionError("x")

    monkeypatch.setattr(fake, "labeled", unreachable)
    rec = await m.teardown("dep-interrupted")
    assert rec.status == DeploymentStatus.LOST
    assert revoked == ["dep-interrupted"]
    monkeypatch.undo()
    assert (await m.teardown("dep-interrupted")).status == DeploymentStatus.STOPPED


async def test_overlapping_teardowns_stop_once_and_both_end_stopped(overlap, monkeypatch):
    manager, fake = overlap
    pair = await manager.deploy("pair")
    in_drain, gate = asyncio.Event(), asyncio.Event()
    stops = []
    orig_stop = DockerEngine.stop

    async def drain(self, *, timeout_s=None):
        if self.agent == "beta" and not in_drain.is_set():
            in_drain.set()
            await gate.wait()

    async def stop(self, handle, *, remove=True, on_removed=None):
        if handle.agent == "beta":
            stops.append(handle)
        return await orig_stop(self, handle, remove=remove, on_removed=on_removed)

    monkeypatch.setattr(ControlClient, "drain", drain)
    monkeypatch.setattr(DockerEngine, "stop", stop)
    a = asyncio.create_task(manager.teardown(pair.deployment_id))
    b = None
    try:
        await asyncio.wait_for(in_drain.wait(), 3)
        b = asyncio.create_task(manager.teardown(pair.deployment_id))
        for _ in range(20):
            await asyncio.sleep(0.01)
        # 해체 도중 같은 그래프의 새 배포 — 해체의 정리가 새 배포의 사이드카를 지우지 않는다
        new = await manager.deploy("solo")
        gate.set()
        done = await asyncio.wait_for(asyncio.gather(a, b), 3)
        assert [r.status for r in done] == [DeploymentStatus.STOPPED] * 2
        assert len(stops) == 1
        assert fake.find(sidecar_name(new)) is not None
        assert sidecar_net(new) not in fake.removed_networks
        assert manager.get(new.deployment_id).status == DeploymentStatus.READY
    finally:
        gate.set()
        pending = [t for t in (a, b) if t is not None]
        await asyncio.gather(*pending, return_exceptions=True)
    await manager.launcher.stop_all()


async def test_teardown_continues_after_its_caller_is_cancelled(overlap, monkeypatch):
    manager, fake = overlap
    pair = await manager.deploy("pair")
    in_drain, gate = asyncio.Event(), asyncio.Event()

    async def drain(self, *, timeout_s=None):
        if self.agent == "beta":
            in_drain.set()
            await gate.wait()

    monkeypatch.setattr(ControlClient, "drain", drain)
    caller = asyncio.create_task(manager.teardown(pair.deployment_id))
    await asyncio.wait_for(in_drain.wait(), 3)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    gate.set()
    await until(lambda: manager.get(pair.deployment_id).status == DeploymentStatus.STOPPED)
    assert running(fake) == []
    assert fake.find(sidecar_name(pair)) is None


async def test_a_cancelled_deploy_leaves_nothing_behind(overlap, monkeypatch):
    manager, fake = overlap
    entered, gate = asyncio.Event(), asyncio.Event()
    original = DockerEngine.start

    async def parks(self, spec):
        if is_container(spec, "alpha") and not gate.is_set():
            entered.set()
            await gate.wait()
        return await original(self, spec)

    monkeypatch.setattr(DockerEngine, "start", parks)
    t = asyncio.create_task(manager.deploy("overlap"))
    await asyncio.wait_for(entered.wait(), 3)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    gate.set()
    assert running(fake) == []
    assert fake.labeled({}) == (), "취소된 배포의 컨테이너가 남았다"
    # 이름은 해시다 (#889) — 사이드카 네트워크는 에이전트 네트워크가 아닌 것이다
    sidecar_nets = [n for n in fake.networks if n != manager.launcher.engine.network]
    assert sidecar_nets, "취소 전에 사이드카 네트워크가 만들어지지 않았다"
    assert set(sidecar_nets) <= set(fake.removed_networks), "사이드카 네트워크가 남았다"
    assert (await manager.deploy("overlap")).status == DeploymentStatus.READY
    await manager.launcher.stop_all()


async def test_teardown_ends_lost_when_the_sidecar_cannot_be_removed(overlap, monkeypatch):
    """배포마다 이름이 달라 다음 배포가 대신 지우지 않는다 — LOST 로 두고 다음 해체가 지운다."""
    manager, fake = overlap
    first = await manager.deploy("solo")
    leftover = fake.find(sidecar_name(first))
    real = fake.remove

    def sticky(container_id):
        if container_id == leftover:
            raise RuntimeError("busy")
        real(container_id)

    monkeypatch.setattr(fake, "remove", sticky)
    assert (await manager.teardown(first.deployment_id)).status == DeploymentStatus.LOST

    monkeypatch.setattr(fake, "remove", real)
    assert (await manager.teardown(first.deployment_id)).status == DeploymentStatus.STOPPED
    assert fake.find(sidecar_name(first)) is None


async def test_teardown_ends_lost_when_the_sidecars_cannot_be_listed(overlap, monkeypatch):
    """남은 사이드카를 모르면 STOPPED 로 적지 않는다 — 다음 해체가 다시 찾는다."""
    manager, fake = overlap
    first = await manager.deploy("solo")
    real = fake.labeled

    def unlisted(labels):
        if "aaestro.role" in labels:
            raise ConnectionError("daemon hiccup")
        return real(labels)

    monkeypatch.setattr(fake, "labeled", unlisted)
    assert (await manager.teardown(first.deployment_id)).status == DeploymentStatus.LOST

    monkeypatch.setattr(fake, "labeled", real)
    assert (await manager.teardown(first.deployment_id)).status == DeploymentStatus.STOPPED
    assert fake.find(sidecar_name(first)) is None


async def test_a_rewind_that_cannot_remove_the_sidecar_ends_lost(planes, monkeypatch):
    make, fake = planes
    store = InMemoryDeploymentStore()
    manager = make(store)
    original = DockerEngine.start

    async def alpha_fails(self, spec):
        if is_container(spec, "alpha"):
            raise AaestroError(category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="x")
        return await original(self, spec)

    real = fake.remove

    def sticky(container_id):
        created = next(c for c in fake.created if fake.find(c["name"]) == container_id)
        if created["labels"].get("aaestro.role") == "mcp-sidecar":
            raise RuntimeError("busy")
        real(container_id)

    monkeypatch.setattr(DockerEngine, "start", alpha_fails)
    monkeypatch.setattr(fake, "remove", sticky)
    with pytest.raises(AaestroError):
        await manager.deploy("solo")
    [record] = store.list()
    assert record.status == DeploymentStatus.LOST

    monkeypatch.setattr(fake, "remove", real)
    assert (await manager.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED
    assert fake.find(sidecar_name(record)) is None
