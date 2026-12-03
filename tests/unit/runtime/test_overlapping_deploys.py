"""A deploy that overlaps a running one is refused before it touches anything (#473).

겹치는 배포 (이미 떠 있는 에이전트를 포함한 배포) 는 사이드카 · 포트 · 신원 · 기록을 건드리기
전에 거부된다 — 거절된 배포의 되감기가 떠 있는 배포의 자원을 치우면 안 된다.
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
import structlog.testing

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.runtime.control import ControlClient
from aaestro.runtime.deployments import (
    DeploymentManager,
    DeploymentRecord,
    DeploymentStatus,
    InMemoryDeploymentStore,
    SqliteDeploymentStore,
)
from aaestro.runtime.docker.engine import AGENT_LABEL, DockerEngine
from aaestro.runtime.lifecycle import AgentState
from tests.fixtures.builders import created_name, is_container, launched_key
from tests.fixtures.waiting import until
from tests.unit.runtime.test_deployments import (  # noqa: F401 — fixture
    SIDECAR,
    SIDECAR_NET,
    agent_doc,
    docker,
    graph_doc,
    healthy,
    running,
    wired_manager,
    with_access,
    workspace,
    write,
)

OVERLAP = "overlap"
"""beta 를 먼저, 떠 있는 alpha 를 나중에 띄우는 그래프 — 되감기가 beta 까지 걸린다."""


def overlap_workspace(root: Path) -> None:
    """alpha 는 A2A 포트와 MCP 사이드카를 갖는다. solo = [alpha], overlap = [beta, alpha]."""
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
    write(root / "graphs" / f"{OVERLAP}.yaml", graph_doc(OVERLAP, ["beta", "alpha"]))


@pytest.fixture
def overlap(workspace, docker, healthy):  # noqa: F811
    overlap_workspace(workspace)
    return wired_manager(workspace, docker), docker


@pytest.fixture
def planes(workspace, docker, healthy):  # noqa: F811
    """같은 Docker · 같은 저장소 위의 control plane 을 여럿 만든다 — 재시작을 흉내 낸다."""
    overlap_workspace(workspace)
    return (lambda store: wired_manager(workspace, docker, store)), docker


def ports_of(manager: DeploymentManager) -> dict:
    assert manager.launcher.ports is not None
    return dict(manager.launcher.ports.assigned)


async def test_an_overlapping_deploy_leaves_the_running_deployment_untouched(overlap):
    manager, fake = overlap
    running_one = await manager.deploy("solo")
    sidecar, ports, created = fake.find(SIDECAR), ports_of(manager), len(fake.created)
    assert sidecar is not None, "사이드카가 서지 않았다 — 재현이 공허하다"

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(OVERLAP)

    assert caught.value.code == ErrorCode.RT_010
    assert caught.value.details["agents"] == ["alpha"]
    # 떠 있는 배포의 사이드카 · 네트워크 · 포트 기록이 그대로다
    assert fake.find(SIDECAR) == sidecar and sidecar not in fake.removed
    assert SIDECAR_NET not in fake.removed_networks
    assert ports_of(manager) == ports
    # 거절된 배포는 아무것도 세우지 않았고 기록도 남기지 않는다 — 시작되지 않은 배포다
    assert len(fake.created) == created
    assert [r.deployment_id for r in manager.deployments()] == [running_one.deployment_id]
    assert manager.get(running_one.deployment_id).status == DeploymentStatus.READY
    await manager.launcher.stop_all()


async def test_an_overlapping_deploy_issues_no_identity(overlap):
    manager, fake = overlap
    registry = with_access(manager)
    running_one = await manager.deploy("solo")
    issued = len(registry.store._identities)  # noqa: SLF001

    with pytest.raises(AaestroError) as caught:
        await manager.deploy(OVERLAP)

    assert caught.value.code == ErrorCode.RT_010
    assert len(registry.store._identities) == issued  # noqa: SLF001
    [alpha] = running_one.agents
    assert registry.identify(alpha.access_credential) == "alpha"
    await manager.launcher.stop_all()


async def test_concurrent_overlapping_deploys_let_only_one_through(overlap):
    """둘 다 아직 기동 전이면 launcher 는 겹침을 모른다 — 기동 중인 배포도 에이전트를 쥔다."""
    manager, fake = overlap

    first, second = await asyncio.gather(
        manager.deploy("solo"), manager.deploy(OVERLAP), return_exceptions=True
    )

    assert not isinstance(first, BaseException) and first.status == DeploymentStatus.READY
    assert isinstance(second, AaestroError) and second.code == ErrorCode.RT_010
    assert second.details["deployments"] == [first.deployment_id]
    assert fake.find(SIDECAR) is not None and SIDECAR_NET not in fake.removed_networks
    assert len(ports_of(manager)) == 1, "거절된 배포가 포트를 남겼다"
    assert [r.deployment_id for r in manager.deployments()] == [first.deployment_id]
    await manager.launcher.stop_all()


async def test_the_agents_are_free_again_once_the_running_deployment_is_torn_down(overlap):
    manager, fake = overlap
    running_one = await manager.deploy("solo")
    await manager.teardown(running_one.deployment_id)

    record = await manager.deploy(OVERLAP)

    assert record.status == DeploymentStatus.READY
    await manager.launcher.stop_all()


async def test_a_failed_deploy_frees_its_agents_for_the_next_attempt(overlap, monkeypatch):
    manager, fake = overlap
    original = DockerEngine.start
    failures = iter([True])

    async def alpha_fails_once(self, spec):
        if is_container(spec.name, "alpha") and next(failures, False):
            raise AaestroError(category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="x")
        return await original(self, spec)

    monkeypatch.setattr(DockerEngine, "start", alpha_fails_once)
    with pytest.raises(AaestroError):
        await manager.deploy(OVERLAP)
    assert running(fake) == []

    record = await manager.deploy(OVERLAP)

    assert record.status == DeploymentStatus.READY
    await manager.launcher.stop_all()


# --- 소유권은 배포 기록이 쥔다 — launcher 메모리가 빈 구간 ---------------------------


async def refused(manager: DeploymentManager) -> AaestroError:
    with pytest.raises(AaestroError) as caught:
        await manager.deploy(OVERLAP)
    assert caught.value.code == ErrorCode.RT_010
    return caught.value


async def test_an_overlap_while_a_restart_waits_for_its_container_is_refused(overlap, monkeypatch):
    """재시작은 launcher 항목을 지운 뒤 새 컨테이너를 기다린다 — 그 사이 launcher 는 비어 있다."""
    manager, fake = overlap
    running_one = await manager.deploy("solo")
    sidecar, ports = fake.find(SIDECAR), ports_of(manager)
    launched = manager.launcher.launched[launched_key(manager.launcher, "alpha", 0)]
    parked, gate = asyncio.Event(), asyncio.Event()
    original = DockerEngine.start

    async def slow_restart(self, spec):
        if is_container(spec.name, "alpha") and asyncio.current_task() is restart:
            parked.set()
            await gate.wait()
        return await original(self, spec)

    monkeypatch.setattr(DockerEngine, "start", slow_restart)
    launched.lifecycle.transition(AgentState.UNHEALTHY)
    restart = asyncio.create_task(manager.launcher._replace(launched))  # noqa: SLF001
    await asyncio.wait_for(parked.wait(), 3)
    assert not manager.launcher.replicas_of("alpha"), "재시작 창에 들어가지 못했다 — 공허하다"

    error = await refused(manager)

    gate.set()
    await restart
    assert error.details["deployments"] == [running_one.deployment_id]
    assert fake.find(SIDECAR) == sidecar and SIDECAR_NET not in fake.removed_networks
    assert ports_of(manager) == ports
    await manager.launcher.stop_all()


async def test_an_overlap_after_a_failed_restart_is_refused(overlap, monkeypatch):
    """재시작이 실패해도 배포는 그 에이전트를 쥔다 — 항목은 정지 상태로 남는다 (#491)."""
    manager, fake = overlap
    running_one = await manager.deploy("solo")
    sidecar, ports = fake.find(SIDECAR), ports_of(manager)
    launched = manager.launcher.launched[launched_key(manager.launcher, "alpha", 0)]
    original = DockerEngine.start
    failures = iter([True])

    async def fails_once(self, spec):
        if is_container(spec.name, "alpha") and next(failures, False):
            raise AaestroError(category=ErrorCategory.RUNTIME, code=ErrorCode.RT_001, message="x")
        return await original(self, spec)

    monkeypatch.setattr(DockerEngine, "start", fails_once)
    launched.lifecycle.transition(AgentState.UNHEALTHY)
    with pytest.raises(AaestroError):
        await manager.launcher._replace(launched)  # noqa: SLF001
    assert [r.stopped for r in manager.launcher.replicas_of("alpha")] == [True]

    error = await refused(manager)

    assert error.details["deployments"] == [running_one.deployment_id]
    assert fake.find(SIDECAR) == sidecar and SIDECAR_NET not in fake.removed_networks
    assert ports_of(manager) == ports
    await manager.launcher.stop_all()


async def test_a_lost_deployment_holds_its_agents_until_it_is_torn_down(planes):
    """LOST 배포의 사이드카는 launcher 밖에 남는다 — 해체가 풀기 전까지는 그 배포의 것이다."""
    make, fake = planes
    store = InMemoryDeploymentStore()
    record = await make(store).deploy("solo")
    sidecar = fake.find(SIDECAR)
    fake.remove(record.agents[0].container_id)  # 누가 밖에서 지웠다
    restarted = make(store)
    [lost] = await restarted.reattach()
    assert lost.status == DeploymentStatus.LOST
    assert not restarted.launcher.replicas_of("alpha")

    error = await refused(restarted)

    assert error.details["deployments"] == [record.deployment_id]
    assert fake.find(SIDECAR) == sidecar and SIDECAR_NET not in fake.removed_networks
    assert (await restarted.teardown(record.deployment_id)).status == DeploymentStatus.STOPPED
    assert (await restarted.deploy(OVERLAP)).status == DeploymentStatus.READY
    await restarted.launcher.stop_all()


async def test_a_deployment_interrupted_while_starting_holds_its_agents(planes):
    """기동 도중 죽은 배포가 무엇을 세웠는지 알 수 없다 — 운영자가 해체할 때까지 막는다."""
    make, fake = planes
    store = InMemoryDeploymentStore()
    store.upsert(
        DeploymentRecord(
            deployment_id="dep-interrupted",
            graph="solo",
            version="1.0.0",
            status=DeploymentStatus.STARTING,
            updated_at="2026-10-14T00:00:00+00:00",
            a2a_secret="s",
            declared=("alpha",),
        )
    )
    manager = make(store)

    error = await refused(manager)

    assert error.details["deployments"] == ["dep-interrupted"]
    assert fake.created == []
    assert (await manager.teardown("dep-interrupted")).status == DeploymentStatus.STOPPED
    assert (await manager.deploy(OVERLAP)).status == DeploymentStatus.READY
    await manager.launcher.stop_all()


def interrupted_record(deployment_id: str = "dep-interrupted") -> DeploymentRecord:
    """기동 도중 죽은 배포 — agents 가 비었고 선언된 이름만 있다."""
    return DeploymentRecord(
        deployment_id=deployment_id,
        graph="solo",
        version="1.0.0",
        status=DeploymentStatus.STARTING,
        updated_at="2026-10-14T00:00:00+00:00",
        a2a_secret="s",
        declared=("alpha",),
    )


def track_revocations(manager: DeploymentManager) -> list[str]:
    registry = with_access(manager)
    revoked: list[str] = []
    original = registry.revoke_deployment

    def recording(deployment_id: str) -> int:
        revoked.append(deployment_id)
        return original(deployment_id)

    registry.revoke_deployment = recording  # type: ignore[method-assign]
    return revoked


async def test_teardown_of_an_interrupted_deployment_removes_its_orphan_containers(planes):
    """기동 도중 죽은 배포는 agents 가 비어 있다 — 선언된 이름으로 남은 컨테이너를 치운다."""
    make, fake = planes
    first = make(InMemoryDeploymentStore())
    # 컨테이너는 그 배포의 라벨을 단다 — 끊긴 기록도 같은 id 다 (#676)
    deployment_id = (await first.deploy("solo")).deployment_id
    agent_container = fake.find(created_name(fake, "alpha"))
    assert agent_container is not None
    orphans = set(fake.labeled({AGENT_LABEL: "alpha"}))
    assert agent_container in orphans
    # 새 control plane — launcher 는 이 컨테이너를 모르고, 기록은 STARTING 에 agents 가 비었다
    store = InMemoryDeploymentStore()
    store.upsert(interrupted_record(deployment_id))
    manager = make(store)
    revoked = track_revocations(manager)

    assert (await manager.teardown(deployment_id)).status == DeploymentStatus.STOPPED

    assert agent_container in fake.removed
    assert orphans <= set(fake.removed)
    assert fake.labeled({AGENT_LABEL: "alpha"}) == ()
    assert fake.find(SIDECAR) is None and SIDECAR_NET in fake.removed_networks
    assert revoked == [deployment_id]
    assert "alpha" not in manager._claimed  # noqa: SLF001
    await first.launcher.stop_all()


async def test_teardown_of_a_lost_deployment_removes_containers_the_launcher_never_adopted(planes):
    """#485 — LOST 배포의 컨테이너는 launcher 밖에 있다 — 라벨로 찾아 사이드카 · 네트워크도 치운다.

    기록은 기동한 쪽의 것을 LOST 로 바꿔 새 control plane 에 준다.
    """
    make, fake = planes
    store = InMemoryDeploymentStore()
    first = make(store)
    record = await first.deploy("solo")
    agent_container = fake.find(created_name(fake, "alpha"))
    assert agent_container is not None and fake.find(SIDECAR) is not None
    # 새 control plane 이 이 배포를 붙이지 못했다 — 컨테이너는 살아 있고 launcher 는 모른다
    store.upsert(DeploymentRecord(**{**record.__dict__, "status": DeploymentStatus.LOST}))
    restarted = make(store)
    assert not restarted.launcher.replicas_of("alpha")

    stopped = await restarted.teardown(record.deployment_id)

    assert stopped.status == DeploymentStatus.STOPPED
    assert agent_container in fake.removed
    assert fake.labeled({AGENT_LABEL: "alpha"}) == ()
    assert fake.find(SIDECAR) is None and SIDECAR_NET in fake.removed_networks
    await first.launcher.stop_all()


async def test_teardown_survives_a_failing_orphan_lookup(planes, monkeypatch):
    """조회 실패가 신원 회수를 막으면 해체한 배포가 강제 지점을 계속 통과한다.

    남았는지 모르는 컨테이너가 있어 기록은 LOST 다 — 다음 해체가 다시 찾는다 (#676).
    """
    make, fake = planes
    store = InMemoryDeploymentStore()
    store.upsert(interrupted_record())
    manager = make(store)
    revoked = track_revocations(manager)

    def unreachable(labels):
        raise ConnectionError("daemon unreachable")

    monkeypatch.setattr(fake, "labeled", unreachable)

    with structlog.testing.capture_logs() as logs:
        record = await manager.teardown("dep-interrupted")

    assert record.status == DeploymentStatus.LOST
    assert revoked == ["dep-interrupted"]
    assert any(e["event"] == "orphan containers could not be listed" for e in logs)
    monkeypatch.undo()
    assert (await manager.teardown("dep-interrupted")).status == DeploymentStatus.STOPPED


async def test_an_overlap_with_a_reattached_deployment_is_refused(planes):
    make, fake = planes
    store = InMemoryDeploymentStore()
    record = await make(store).deploy("solo")
    sidecar = fake.find(SIDECAR)
    restarted = make(store)
    [ready] = await restarted.reattach()
    assert ready.status == DeploymentStatus.READY

    error = await refused(restarted)

    assert error.details["deployments"] == [record.deployment_id]
    assert fake.find(SIDECAR) == sidecar and sidecar not in fake.removed
    await restarted.launcher.stop_all()


# --- 해체 · 취소 -------------------------------------------------------------------


async def deploy_pair(manager: DeploymentManager) -> DeploymentRecord:
    """alpha 를 먼저, beta 를 나중에 멈추는 배포 — beta 를 멈추는 동안 alpha 는 이미 없다."""
    pair_doc = graph_doc("pair", ["alpha", "beta"])
    write(Path(manager.catalog.roots.for_type("graphs")) / "pair.yaml", pair_doc)
    return await manager.deploy("pair")


async def spin() -> None:
    """다른 task 가 갈 수 있는 데까지 가게 한다 — 가지 않았음을 보는 쪽에서 쓴다."""
    for _ in range(20):
        await asyncio.sleep(0.01)


async def test_a_deploy_during_a_teardown_is_refused_until_it_ends(overlap, monkeypatch):
    """해체는 에이전트를 하나씩 멈춘다 — 그 사이 선 배포의 사이드카를 해체의 정리가 지운다."""
    manager, fake = overlap
    pair = await deploy_pair(manager)
    entered, gate = asyncio.Event(), asyncio.Event()

    async def slow_drain(self, *, timeout_s=None):
        if self.agent == "beta":
            entered.set()
            await gate.wait()

    monkeypatch.setattr(ControlClient, "drain", slow_drain)
    down = asyncio.create_task(manager.teardown(pair.deployment_id))
    await asyncio.wait_for(entered.wait(), 3)
    assert not manager.launcher.replicas_of("alpha"), "alpha 가 먼저 멈추지 않았다 — 공허하다"

    with pytest.raises(AaestroError) as caught:
        await manager.deploy("solo")

    assert caught.value.code == ErrorCode.RT_010
    assert caught.value.details["deployments"] == [pair.deployment_id]
    gate.set()
    await asyncio.wait_for(down, 3)
    record = await manager.deploy("solo")
    assert record.status == DeploymentStatus.READY and fake.find(SIDECAR) is not None
    await manager.launcher.stop_all()


async def test_a_cancelled_deploy_frees_its_agents(overlap, monkeypatch):
    manager, fake = overlap
    entered, gate = asyncio.Event(), asyncio.Event()
    original = DockerEngine.start

    async def parks_alpha(self, spec):
        if is_container(spec.name, "alpha") and not gate.is_set():
            entered.set()
            await gate.wait()
        return await original(self, spec)

    monkeypatch.setattr(DockerEngine, "start", parks_alpha)
    attempt = asyncio.create_task(manager.deploy(OVERLAP))
    await asyncio.wait_for(entered.wait(), 3)
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt
    gate.set()
    assert running(fake) == []

    record = await manager.deploy(OVERLAP)

    assert record.status == DeploymentStatus.READY
    await manager.launcher.stop_all()


# --- 같은 배포의 해체는 하나에 합류한다 ----------------------------------------------


async def test_a_repeated_teardown_that_would_outlive_the_first_spares_a_new_deployment(
    overlap, monkeypatch
):
    """두 해체가 따로 돌면 먼저 끝난 쪽이 점유를 놓고, 늦은 쪽이 새 배포의 사이드카를 지운다."""
    manager, fake = overlap
    pair = await deploy_pair(manager)
    in_drain, go_first, in_stop, go_second = (asyncio.Event() for _ in range(4))
    beta_stops: list[object] = []
    original_stop = DockerEngine.stop

    async def drain(self, *, timeout_s=None):
        if self.agent == "beta" and not in_drain.is_set():
            in_drain.set()
            await go_first.wait()

    async def stop(self, handle, *, remove=True, on_removed=None):
        if handle.agent == "beta":
            beta_stops.append(handle)
            if not go_first.is_set():  # 첫 해체가 drain 에 멈춘 사이 다른 해체가 beta 를 멈춘다
                in_stop.set()
                await go_second.wait()
        return await original_stop(self, handle, remove=remove, on_removed=on_removed)

    monkeypatch.setattr(ControlClient, "drain", drain)
    monkeypatch.setattr(DockerEngine, "stop", stop)
    first = asyncio.create_task(manager.teardown(pair.deployment_id))
    await asyncio.wait_for(in_drain.wait(), 3)
    second = asyncio.create_task(manager.teardown(pair.deployment_id))
    await spin()
    go_first.set()
    assert (await asyncio.wait_for(first, 3)).status == DeploymentStatus.STOPPED

    record = await manager.deploy("solo")
    sidecar, nets = fake.find(SIDECAR), fake.removed_networks.count(SIDECAR_NET)

    go_second.set()
    assert (await asyncio.wait_for(second, 3)).status == DeploymentStatus.STOPPED
    assert record.status == DeploymentStatus.READY
    assert fake.find(SIDECAR) == sidecar and sidecar not in fake.removed
    assert fake.removed_networks.count(SIDECAR_NET) == nets, (
        "새 배포의 사이드카 네트워크가 지워졌다"
    )
    assert len(beta_stops) == 1, "같은 컨테이너를 두 번 멈췄다"
    await manager.launcher.stop_all()


async def test_a_repeated_teardown_that_ends_first_keeps_the_agents_held(overlap, monkeypatch):
    """늦게 끝나는 해체가 아직 beta 를 멈추는 중이다 — 그동안 새 배포는 서지 못한다."""
    manager, fake = overlap
    pair = await deploy_pair(manager)
    in_drain, gate = asyncio.Event(), asyncio.Event()

    async def drain(self, *, timeout_s=None):
        if self.agent == "beta" and not in_drain.is_set():
            in_drain.set()
            await gate.wait()

    monkeypatch.setattr(ControlClient, "drain", drain)
    first = asyncio.create_task(manager.teardown(pair.deployment_id))
    await asyncio.wait_for(in_drain.wait(), 3)
    second = asyncio.create_task(manager.teardown(pair.deployment_id))
    await spin()

    with pytest.raises(AaestroError) as caught:
        await manager.deploy("solo")

    assert caught.value.code == ErrorCode.RT_010
    assert caught.value.details["deployments"] == [pair.deployment_id]
    gate.set()
    done = await asyncio.wait_for(asyncio.gather(first, second), 3)
    assert [r.status for r in done] == [DeploymentStatus.STOPPED] * 2
    assert (await manager.deploy("solo")).status == DeploymentStatus.READY
    assert fake.find(SIDECAR) is not None
    await manager.launcher.stop_all()


async def test_a_cancelled_teardown_caller_does_not_stop_the_teardown(overlap, monkeypatch):
    """반쯤 멈춘 배포를 남기지 않는다 — 부른 쪽이 떠나도 해체는 끝까지 간다."""
    manager, fake = overlap
    pair = await deploy_pair(manager)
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
    assert fake.find(SIDECAR) is None


# --- control plane 사이의 점유 (#794) --------------------------------------------


async def test_two_control_planes_sharing_a_store_let_only_one_deploy_through(planes, tmp_path):
    """점유가 프로세스 메모리 (`_claimed`) 가 아니라 저장소의 원자적 생성이다 — 두 control plane
    (`_claimed` · launcher 를 공유하지 않는다) 이 같은 SQLite 를 열고, A 가 점유 직후 멈춘 사이 B 가
    같은 이름을 배포하면 B 는 기동 전에 `RT_010` 이다."""
    make, fake = planes
    path = tmp_path / "deployments.db"
    a, b = make(SqliteDeploymentStore(path)), make(SqliteDeploymentStore(path))
    claimed, go = asyncio.Event(), asyncio.Event()
    original = a._start

    async def paused_start(*args, **kwargs):
        claimed.set()  # A 는 점유를 지났고 아직 아무것도 띄우지 않았다
        await go.wait()
        return await original(*args, **kwargs)

    a._start = paused_start  # type: ignore[method-assign]
    first = asyncio.create_task(a.deploy("solo"))
    await claimed.wait()

    error = await refused(b)
    go.set()
    record = await first

    assert error.details["deployments"] == [record.deployment_id]
    assert record.status == DeploymentStatus.READY
    rows = SqliteDeploymentStore(path).list()
    assert [(r.deployment_id, r.status) for r in rows] == [(record.deployment_id, "ready")]
    assert [c["name"] for c in fake.created].count(created_name(fake, "alpha")) == 1
    assert [c["name"] for c in fake.created].count(SIDECAR) == 1
    await a.launcher.stop_all()


class LateWriter(SqliteDeploymentStore):
    """읽은 직후 다른 control plane 이 같은 파일에 기록한다 — 읽기와 쓰기 사이의 틈을 고정한다."""

    def __init__(self, path: Path, other: DeploymentRecord) -> None:
        super().__init__(path)
        self.other: DeploymentRecord | None = other

    def list(self):
        seen = super().list()
        if self.other is not None:
            assert SqliteDeploymentStore(self.path).create(self.other) == {}
            self.other = None
        return seen


async def test_a_claim_made_between_the_read_and_the_write_still_wins(planes, tmp_path):
    """점유 확인과 기록이 한 연산이 아니면, 확인 뒤 다른 프로세스가 쓴 기록을 덮고 지나간다."""
    make, fake = planes
    other = interrupted_record("dep-other-plane")
    manager = make(LateWriter(tmp_path / "deployments.db", other))

    error = await refused(manager)

    assert error.details["deployments"] == ["dep-other-plane"]
    assert fake.created == []
    rows = SqliteDeploymentStore(tmp_path / "deployments.db").list()
    assert [r.deployment_id for r in rows] == ["dep-other-plane"]


@pytest.mark.parametrize("store", [InMemoryDeploymentStore, "sqlite"])
def test_the_store_creates_a_deployment_only_while_no_live_one_declares_its_agents(store, tmp_path):
    """끝난 (stopped · failed) 배포는 이름을 놓고, starting · ready · lost 는 쥔다."""
    opened = SqliteDeploymentStore(tmp_path / "d.db") if store == "sqlite" else store()
    for deployment_id, status in [
        ("dep-stopped", DeploymentStatus.STOPPED),
        ("dep-failed", DeploymentStatus.FAILED),
    ]:
        opened.upsert(replace(interrupted_record(deployment_id), status=status))
    assert opened.create(interrupted_record("dep-new")) == {}

    for status in (DeploymentStatus.STARTING, DeploymentStatus.READY, DeploymentStatus.LOST):
        assert opened.create(replace(interrupted_record("dep-late"), status=status)) == {
            "alpha": frozenset({"dep-new"})
        }
    assert opened.get("dep-late") is None
    opened.upsert(replace(interrupted_record("dep-new"), status=DeploymentStatus.STOPPED))
    assert opened.create(interrupted_record("dep-late")) == {}


async def test_a_deploy_does_not_replace_a_sidecar_another_deployment_holds(planes):
    """점유가 비켜 갔어도 (여기서는 점유 확인이 그 배포를 보지 못한다) 사이드카 교체는 살아 있는
    다른 배포의 사이드카를 지우지 않는다 — 라벨과 그 배포의 기록을 보고 `RT_010` 으로 거절하고,
    되감기도 남의 것을 남긴다."""
    make, fake = planes
    theirs = InMemoryDeploymentStore()
    record = await make(theirs).deploy("solo")
    sidecar = fake.find(SIDECAR)

    class BlindClaim(InMemoryDeploymentStore):
        def get(self, deployment_id):
            return super().get(deployment_id) or theirs.get(deployment_id)

    error = await refused(make(BlindClaim()))

    assert error.details["deployments"] == [record.deployment_id]
    assert error.details["mcp_server"] == "search"
    assert fake.find(SIDECAR) == sidecar
    assert SIDECAR_NET not in fake.removed_networks


async def test_a_sidecar_left_by_a_finished_deployment_does_not_block_the_next_deploy(
    overlap, monkeypatch
):
    """해체가 사이드카를 지우지 못해도 (WARN 으로 삼킨다) 배포는 STOPPED 다 — 그 잔재가 이름을
    영구히 막으면 운영자가 `docker rm` 하기 전에는 풀리지 않는다. 이름을 놓은 배포의 것은
    교체한다."""
    manager, fake = overlap
    first = await manager.deploy("solo")
    leftover = fake.find(SIDECAR)
    real_remove = fake.remove

    def sticky(container_id):
        if container_id == leftover:
            raise RuntimeError("removal of container is already in progress")
        real_remove(container_id)

    monkeypatch.setattr(fake, "remove", sticky)
    assert (await manager.teardown(first.deployment_id)).status == DeploymentStatus.STOPPED
    assert fake.find(SIDECAR) == leftover
    monkeypatch.setattr(fake, "remove", real_remove)

    second = await manager.deploy("solo")

    assert second.status == DeploymentStatus.READY
    assert leftover in fake.removed
    assert fake.find(SIDECAR) not in (None, leftover)
    await manager.launcher.stop_all()


async def test_a_sidecar_whose_owner_cannot_be_looked_up_is_refused_as_retryable(planes):
    """주인 배포의 기록을 읽지 못하면 살아 있는지 모른다 — 지우지 않고 retryable `RT_001`."""
    make, fake = planes
    await make(InMemoryDeploymentStore()).deploy("solo")
    sidecar = fake.find(SIDECAR)

    class Broken(InMemoryDeploymentStore):
        def get(self, deployment_id):
            raise RuntimeError("store down")

    with pytest.raises(AaestroError) as caught:
        await make(Broken()).deploy(OVERLAP)

    assert caught.value.code == ErrorCode.RT_001 and caught.value.retryable
    assert fake.find(SIDECAR) == sidecar


def test_sqlite_create_holds_the_write_lock_across_its_check_and_write(tmp_path, monkeypatch):
    """두 연결 (두 프로세스) 이 동시에 create — A 가 확인 안에서 멈춘 사이 B 가 확인하면 B 는 A 의
    기록을 보지 못한다. 쓰기 잠금을 확인 **전에** 잡아야 B 가 A 의 커밋 뒤에 확인한다."""
    import threading

    import aaestro.runtime.deployments as deployments

    path = tmp_path / "d.db"
    a, b = SqliteDeploymentStore(path), SqliteDeploymentStore(path)
    a.list(), b.list()  # 스키마 생성은 경쟁 밖에서
    a_inside, b_inside = threading.Event(), threading.Event()
    real = deployments._holders

    def paused(records, names):
        found = real(records, names)
        if threading.current_thread().name == "A":
            a_inside.set()
            # 올바른 구현에서 B 는 잠금에 막혀 확인에 닿지 못한다 — 이 상한까지 기다리고 간다.
            # 잠금이 없으면 B 가 곧바로 확인에 닿아 깨운다 (결과는 어느 쪽이든 결정적이다)
            b_inside.wait(1.0)
        else:
            b_inside.set()
        return found

    monkeypatch.setattr(deployments, "_holders", paused)
    results: dict[str, object] = {}

    def run(name, store, record):
        try:
            results[name] = store.create(record)
        except Exception as err:  # noqa: BLE001 — 결과로 단언한다
            results[name] = err

    first = threading.Thread(name="A", target=run, args=("a", a, interrupted_record("dep-a")))
    first.start()
    assert a_inside.wait(5)
    second = threading.Thread(name="B", target=run, args=("b", b, interrupted_record("dep-b")))
    second.start()
    first.join(10)
    second.join(10)

    assert results == {"a": {}, "b": {"alpha": frozenset({"dep-a"})}}
    assert [r.deployment_id for r in SqliteDeploymentStore(path).list()] == ["dep-a"]


def test_a_failed_commit_leaves_the_connection_usable(tmp_path):
    """COMMIT 이 BUSY 로 실패해도 트랜잭션을 닫는다 — 아니면 다음 BEGIN 이 영원히 거절된다."""
    store = SqliteDeploymentStore(tmp_path / "d.db")
    store.list()
    real = store._conn
    assert real is not None

    class BusyCommit:
        def __getattr__(self, name):
            return getattr(real, name)

        def execute(self, sql, *args):
            if sql == "COMMIT":
                raise sqlite3.OperationalError("database is locked")
            return real.execute(sql, *args)

    store._conn = BusyCommit()  # type: ignore[assignment]
    with pytest.raises(AaestroError) as caught:
        store.create(interrupted_record("dep-a"))
    assert caught.value.code == ErrorCode.STOR_003
    store._conn = real

    assert store.create(interrupted_record("dep-b")) == {}
    assert [r.deployment_id for r in store.list()] == ["dep-b"]


async def test_a_late_teardown_in_another_control_plane_spares_the_new_deployments_network(
    planes, tmp_path
):
    """다른 control plane 의 늦은 정리가 사이드카 목록을 비어서 본 순간 (대체 배포가 네트워크만
    세우고 사이드카는 아직) 에도 그 네트워크를 지우지 않는다 — 공유 저장소에서 이름을 쥔 배포를 본다
    (#794). 쥔 배포가 없으면 지금처럼 지운다."""
    make, fake = planes
    path = tmp_path / "deployments.db"
    a, b = make(SqliteDeploymentStore(path)), make(SqliteDeploymentStore(path))
    record = await a.deploy("solo")
    fake.remove(fake.find(SIDECAR))  # 대체 배포의 사이드카가 아직 서지 않은 순간

    await b.sidecars.stop("alpha", deployment="dep-gone")

    assert SIDECAR_NET not in fake.removed_networks
    await a.teardown(record.deployment_id)
    assert SIDECAR_NET in fake.removed_networks
