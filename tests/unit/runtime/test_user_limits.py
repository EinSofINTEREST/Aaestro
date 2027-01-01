"""Per-user deployment limits and operator-key eligibility, counted by the deployer (#1109).

사용자 상한은 배포한 주체로 센다 — 배포 수는 기록을 만들기 전에 (선언 잠금 안), CPU · 메모리는
launcher 의 기동 검사에서. 운영자 (``user_limits`` 가 None 을 돌려주는 주체) 는 보지 않는다.
"""

from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING, Any

import pytest

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.config import UserLimits
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import AgentManifest, ModelOverride
from aaestro.core.topology import GraphTopology
from aaestro.runtime.deployments import (
    OPERATOR_DEPLOYER,
    DeploymentManager,
    DeploymentRecord,
    DeploymentStatus,
    InMemoryDeploymentStore,
    SqliteDeploymentStore,
    _refuse_operator_keys,
)
from aaestro.runtime.docker.engine import ContainerHandle, DockerEngine
from aaestro.runtime.launcher import AgentLauncher, _Orphan
from aaestro.runtime.lifecycle import AgentState
from aaestro.runtime.quota import ResourceTotals
from aaestro.runtime.secret_source import EnvSecretSource
from tests.unit.runtime.test_deployments import (
    ALPHA,
    BETA,
    FIRST,
    SECOND,
    NoSleep,
    Tick,
    TrackingDocker,
    agent_doc,
    graph_doc,
    write,
)
from tests.unit.runtime.test_deployments import docker as docker  # noqa: F401
from tests.unit.runtime.test_deployments import healthy as healthy  # noqa: F401
from tests.unit.runtime.test_deployments import workspace as workspace  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path

ALICE = "alice"
SUBSCRIPTION = {"provider": "anthropic", "name": "claude-sonnet-5", "credential": "subscription"}


def sized(workspace: Path, name: str, cpu: str = "1.0", memory: str = "256Mi") -> None:  # noqa: F811
    doc = agent_doc(name)
    doc["spec"]["runtime"]["resources"] = {"cpu": cpu, "memory": memory}
    write(workspace / "agents" / name / "manifest.yaml", doc)


def two_graphs(workspace: Path, **resources: str) -> None:  # noqa: F811
    """FIRST → alpha, SECOND → beta — 그룹 quota 없이."""
    write(workspace / "graphs" / f"{FIRST}.yaml", graph_doc(FIRST, [ALPHA]))
    write(workspace / "graphs" / f"{SECOND}.yaml", graph_doc(SECOND, [BETA]))
    sized(workspace, ALPHA, **resources)
    sized(workspace, BETA, **resources)


def limited(
    workspace: Path,  # noqa: F811
    docker: TrackingDocker,  # noqa: F811
    limits: UserLimits,
    store: Any = None,
    *,
    operator_key: bool = True,
) -> DeploymentManager:
    """`orchestrator/__main__` 과 같은 배선 — 운영자는 None (검사 없음)."""
    catalog = Catalog.under(workspace)
    return DeploymentManager(
        catalog=catalog,
        author=Author(catalog=catalog),
        launcher=AgentLauncher(
            engine=DockerEngine(client=docker),
            health_interval_s=10.0,
            health_sleep=Tick(),
            restart_sleep=NoSleep(),
        ),
        store=store or InMemoryDeploymentStore(),
        secrets=EnvSecretSource({"ANTHROPIC_API_KEY": "k"}),
        user_limits=lambda p: None if p == OPERATOR_DEPLOYER else limits,
        operator_key_allowed=lambda p: p == OPERATOR_DEPLOYER or operator_key,
        ready_timeout_s=5.0,
        ready_poll_s=0.0,
        sleep=NoSleep(),
    )


async def refused(manager: DeploymentManager, graph: str, **kw: Any) -> AaestroError:
    with pytest.raises(AaestroError) as caught:
        await manager.deploy(graph, **kw)
    return caught.value


# --- 배포 수 ---------------------------------------------------------------------------


async def test_a_users_deployment_past_their_count_is_rt_006_and_the_operator_is_not_counted(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    two_graphs(workspace)
    manager = limited(workspace, docker, UserLimits(deployments=1, cpu="8.0", memory="8Gi"))
    first = await manager.deploy(FIRST, deployer=ALICE)
    assert first.deployer == ALICE
    await manager.deploy(SECOND)  # 운영자 배포는 세지도 막지도 않는다

    err = await refused(manager, SECOND, deployer=ALICE)

    assert err.code == ErrorCode.RT_006
    assert err.details == {"requested_deployments": 2, "quota_deployments": 1}
    created = len(docker.created)
    await manager.teardown(first.deployment_id)
    await manager.deploy(SECOND, deployer=ALICE)  # 끝난 배포는 세지 않는다
    assert len(docker.created) == created + 1
    await manager.launcher.stop_all()


async def test_two_concurrent_user_deployments_at_the_count_limit_let_only_one_through(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    two_graphs(workspace)
    manager = limited(workspace, docker, UserLimits(deployments=1, cpu="8.0", memory="8Gi"))

    results = await asyncio.gather(
        manager.deploy(FIRST, deployer=ALICE),
        manager.deploy(SECOND, deployer=ALICE),
        return_exceptions=True,
    )

    errors = [r for r in results if isinstance(r, AaestroError)]
    assert [e.code for e in errors] == [ErrorCode.RT_006]
    assert sum(isinstance(r, DeploymentRecord) for r in results) == 1
    assert len(docker.created) == 1
    await manager.launcher.stop_all()


# --- CPU · 메모리 (launcher 의 기동 검사) ----------------------------------------------


@pytest.mark.parametrize(
    ("limits", "message"),
    [
        (UserLimits(cpu="1.5", memory="8Gi"), "user cpu quota exceeded"),
        (UserLimits(cpu="8.0", memory="384Mi"), "user memory quota exceeded"),
    ],
)
async def test_a_users_launch_past_their_cpu_or_memory_is_rt_006_until_one_is_torn_down(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    limits,
    message,
):
    two_graphs(workspace)  # 1.0 코어 · 256Mi 씩
    manager = limited(workspace, docker, limits)
    first = await manager.deploy(FIRST, deployer=ALICE)

    err = await refused(manager, SECOND, deployer=ALICE)

    assert err.code == ErrorCode.RT_006
    assert err.message == message
    assert set(err.details) <= {
        "requested_cpu",
        "quota_cpu",
        "requested_memory_bytes",
        "quota_memory_bytes",
    }
    operators = await manager.deploy(SECOND)  # 운영자 배포는 사용자 합계에 들지 않는다
    await manager.teardown(operators.deployment_id)
    await manager.teardown(first.deployment_id)
    await manager.deploy(SECOND, deployer=ALICE)  # 해제 뒤 다시 통과
    await manager.launcher.stop_all()


async def test_a_reattached_user_deployment_still_counts_against_the_user(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    two_graphs(workspace)
    store = InMemoryDeploymentStore()
    limits = UserLimits(cpu="1.5", memory="8Gi")
    record = await limited(workspace, docker, limits, store).deploy(FIRST, deployer=ALICE)

    second = limited(workspace, docker, limits, store)
    await second.reattach()
    err = await refused(second, SECOND, deployer=ALICE)
    assert err.code == ErrorCode.RT_006

    # 재부착이 읽어 둔 상한만으로 — 저장소를 다시 읽지 않고 — 넘겨받은 배포의 기동 검사가 걸린다
    second._limits.clear()  # noqa: SLF001 — 위 배포 시도가 다시 읽은 값을 지운다
    await second.reattach()
    second.user_limits = None
    launched = second.launcher.launched[record.deployment_id, ALPHA, 0]
    with pytest.raises(AaestroError) as caught:
        second.launcher.reserve_launch(
            launched.restart_args["manifest"], deployment=record.deployment_id, replica=1
        )
    assert caught.value.message == "user cpu quota exceeded"
    await second.launcher.stop_all()


async def test_a_user_replica_restart_reads_limits_from_memory_not_the_store(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    """재시작의 기동 검사는 배포 때 읽어 둔 상한을 본다 — 루프에서 저장소를 읽지 않는다."""
    two_graphs(workspace)
    manager = limited(workspace, docker, UserLimits(cpu="1.5", memory="8Gi"))
    record = await manager.deploy(FIRST, deployer=ALICE)

    def unreadable(_deployer: str) -> UserLimits:
        raise AssertionError("the account store was read on the event loop")

    manager.user_limits = unreadable
    launched = manager.launcher.launched[record.deployment_id, ALPHA, 0]
    launched.lifecycle.record_health(healthy=False, threshold=1)
    await manager.launcher._restart(launched)  # noqa: SLF001

    revived = manager.launcher.launched[record.deployment_id, ALPHA, 0]
    assert revived.lifecycle.state is AgentState.STARTING
    # 기동 검사가 보는 것은 메모리의 상한이다 — 줄이면 같은 검사가 그 값으로 거절한다
    manager._limits[ALICE] = UserLimits(cpu="0.5", memory="8Gi")  # noqa: SLF001
    with pytest.raises(AaestroError) as caught:
        manager.launcher.reserve_launch(
            revived.restart_args["manifest"], deployment=record.deployment_id, replica=1
        )
    assert caught.value.message == "user cpu quota exceeded"
    await manager.launcher.stop_all()


async def test_a_torn_down_deployment_is_forgotten(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    two_graphs(workspace)
    manager = limited(workspace, docker, UserLimits(cpu="8.0", memory="8Gi"))
    first = await manager.deploy(FIRST, deployer=ALICE)
    second = await manager.deploy(SECOND, deployer=ALICE)
    await manager.teardown(first.deployment_id)
    assert first.deployment_id not in manager._deployers  # noqa: SLF001
    assert ALICE in manager._limits  # noqa: SLF001 — 아직 떠 있는 배포가 있다
    await manager.teardown(second.deployment_id)
    assert manager._deployers == {}  # noqa: SLF001
    assert manager._limits == {}  # noqa: SLF001
    await manager.launcher.stop_all()


async def test_a_sidecar_left_by_an_outdated_reattach_still_counts_against_the_user(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    monkeypatch,
):
    """사이드카 제거에 실패해 남은 몫은 주체 기억을 놓지 않아 그 사용자 합계에 계속 든다."""
    two_graphs(workspace)  # 1.0 코어씩
    manager = limited(workspace, docker, UserLimits(cpu="1.5", memory="8Gi"))
    record = await manager.deploy(FIRST, deployer=ALICE)
    dep = record.deployment_id
    await manager.launcher.stop(ALPHA, deployment=dep)
    # 재부착이 되살린 사이드카 몫 — 기다리는 사이 남의 해체가 배포를 끝냈다
    manager.launcher.sidecars_reserved[dep, ALPHA] = (
        ResourceTotals(cpu_cores=1.0, memory_bytes=1),
        None,
    )
    manager.store.upsert(
        DeploymentRecord(**{**record.__dict__, "status": DeploymentStatus.STOPPED})
    )

    async def not_removed(_agent: str, _deployment: str) -> bool:
        return True  # 사이드카가 남았다

    monkeypatch.setattr(manager, "_stop_sidecars", not_removed)
    await manager._undo_reattach(record, adopted=[], sidecars=True)  # noqa: SLF001

    assert manager._deployers[dep] == ALICE  # noqa: SLF001
    err = await refused(manager, SECOND, deployer=ALICE)  # 남은 1.0 + 1.0 > 1.5
    assert err.message == "user cpu quota exceeded"
    # 남은 것이 다 지워진 뒤의 해체 호출이 기억을 놓는다
    manager.launcher.release_sidecars(ALPHA, deployment=dep)
    await manager.teardown(dep)
    assert dep not in manager._deployers  # noqa: SLF001
    await manager.launcher.stop_all()


@pytest.mark.parametrize("left_behind", [False, True])
async def test_a_reattach_that_finds_its_deployment_ended_forgets_the_deployer_unless_some_is_left(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
    left_behind,
):
    """재부착이 기다리는 사이 남이 배포를 끝냈다 — 선예약을 놓은 뒤 기억을 놓는다.

    `_undo_reattach` 의 `_forget` 시점엔 선예약이 남아 늘 건너뛴다 — 루프가 놓은 뒤 다시 본다.
    지우지 못한 사이드카 몫이 남았으면 놓지 않는다.
    """
    two_graphs(workspace)
    store = InMemoryDeploymentStore()
    limits = UserLimits(cpu="8.0", memory="8Gi")
    record = await limited(workspace, docker, limits, store).deploy(FIRST, deployer=ALICE)
    dep = record.deployment_id
    second = limited(workspace, docker, limits, store)

    def ended_meanwhile(seen: DeploymentRecord) -> bool:
        store.upsert(DeploymentRecord(**{**seen.__dict__, "status": DeploymentStatus.STOPPED}))
        if left_behind:
            second.launcher.sidecars_reserved[dep, ALPHA] = (ResourceTotals(cpu_cores=1.0), None)
        return False

    second._unchanged = ended_meanwhile  # type: ignore[method-assign]  # noqa: SLF001
    await second.reattach()

    assert (dep in second._deployers) is left_behind  # noqa: SLF001
    assert (ALICE in second._limits) is left_behind  # noqa: SLF001
    await second.launcher.stop_all()


async def test_a_deployment_override_still_needs_the_operator_key_grant(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    """배포 요청의 override 를 입힌 노드 모델로 판정한다 — 거절 위치가 그 노드다."""
    two_graphs(workspace)
    manager = limited(workspace, docker, UserLimits(), operator_key=False)
    override = ModelOverride(provider="anthropic", name="claude-haiku-4-5")

    err = await refused(manager, FIRST, deployer=ALICE, model_overrides={"n0": override})

    assert err.code == ErrorCode.ACC_001
    assert err.details == {
        "field": "nodes.n0.model",
        "reason": "operator_key_not_allowed",
        "agent": ALPHA,
    }
    assert docker.created == []
    await manager.launcher.stop_all()


async def test_launcher_holds_a_deployment_while_any_of_its_shares_is_counted(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    """`holds` 의 절마다 — 레플리카 · 기동 예약 · 통과한 기동 · 정리 중 · 남은 것 · 사이드카."""
    two_graphs(workspace)
    manager = limited(workspace, docker, UserLimits(cpu="8.0", memory="8Gi"))
    launcher = manager.launcher
    record = await manager.deploy(FIRST, deployer=ALICE)
    assert launcher.holds(record.deployment_id)  # 떠 있는 레플리카
    await launcher.stop(ALPHA, deployment=record.deployment_id)
    assert not launcher.holds(record.deployment_id)
    await launcher.stop_all()

    manifest = AgentManifest.model_validate(agent_doc(ALPHA))
    launcher.reserve_launch(manifest, deployment="d1")
    assert launcher.holds("d1")
    launcher.release_launch(ALPHA, deployment="d1")
    assert not launcher.holds("d1")

    launcher._admitted["d2", ALPHA, 0] = manifest  # noqa: SLF001
    assert launcher.holds("d2")

    settling = asyncio.get_running_loop().create_future()
    launcher._settling[settling] = ("d3", [manifest])  # noqa: SLF001
    assert launcher.holds("d3")
    settling.cancel()

    handle = ContainerHandle(agent=ALPHA, container_id="c4", image="i", control_port=0)
    launcher._orphans["c4"] = _Orphan(  # noqa: SLF001
        handle=handle, deployment="d4", replica=0, manifests=(manifest,)
    )
    assert launcher.holds("d4")
    assert not launcher.holds("d5")

    launcher.sidecars_held["d5", ALPHA] = ResourceTotals(cpu_cores=0.5)
    assert launcher.holds("d5")
    launcher.sidecars_reserved["d6", ALPHA] = (ResourceTotals(cpu_cores=0.5), None)
    assert launcher.holds("d6")


def test_launcher_sums_only_the_deployers_own_replicas():
    manifest = AgentManifest.model_validate(agent_doc(ALPHA))  # 1.0 코어 · 1Gi (기본)
    deployers = {"d1": ALICE, "d2": ALICE, "d3": "bob", "d4": OPERATOR_DEPLOYER}
    launcher = AgentLauncher(
        engine=DockerEngine(client=TrackingDocker()),
        deployer_of=deployers.__getitem__,
        user_limits=lambda p: None if p == OPERATOR_DEPLOYER else UserLimits(cpu="2.0"),
    )
    launcher.reserve_launch(manifest, deployment="d1")
    launcher.reserve_launch(manifest, deployment="d2")
    launcher.reserve_launch(manifest, deployment="d3")  # bob 의 몫은 alice 와 따로
    launcher.reserve_launch(manifest, deployment="d4")  # 운영자는 보지 않는다

    with pytest.raises(AaestroError) as caught:
        launcher.reserve_launch(manifest, deployment="d2", replica=1)

    assert caught.value.code == ErrorCode.RT_006
    assert caught.value.details == {"requested_cpu": 3.0, "quota_cpu": 2.0}
    launcher.release_launch(ALPHA, deployment="d1")
    launcher.reserve_launch(manifest, deployment="d2", replica=1)


# --- 운영자 키 자격 ---------------------------------------------------------------------


def topology_of(*agents: str, model: dict[str, Any] | None = None) -> GraphTopology:
    doc = graph_doc(FIRST, list(agents))
    if model is not None:
        doc["spec"]["nodes"][0]["model"] = model
    return GraphTopology.model_validate(doc)


def manifest_of(name: str, **spec: Any) -> AgentManifest:
    doc = agent_doc(name)
    doc["spec"].update(spec)
    if spec.get("model") == SUBSCRIPTION:
        doc["spec"]["entrypoint"] = "agent:Custom"  # 구독 직결은 커스텀 실행기만 받는다
    return AgentManifest.model_validate(doc)


@pytest.mark.parametrize(
    ("manifests", "model", "field", "reason"),
    [
        ([manifest_of(ALPHA)], None, "spec.model.credential", "operator_key_not_allowed"),
        (
            [manifest_of(ALPHA)],
            {"provider": "anthropic", "name": "claude-haiku-4-5"},
            "nodes.n0.model",
            "operator_key_not_allowed",
        ),
        (
            [
                manifest_of(
                    ALPHA,
                    model=SUBSCRIPTION,
                    decision={
                        "provider": "jev",
                        "model": "jev-1",
                        "sets": [{"ref": "decisionsets/triage@0.1.0", "as": "triage"}],
                    },
                )
            ],
            None,
            "spec.decision",
            "decision_operator_key_not_allowed",
        ),
    ],
    ids=["primary", "override", "decision"],
)
def test_operator_keys_are_refused_without_the_grant(manifests, model, field, reason):
    with pytest.raises(AaestroError) as caught:
        _refuse_operator_keys(topology_of(ALPHA, model=model), manifests, allowed=False)

    assert caught.value.code == ErrorCode.ACC_001
    assert caught.value.category is ErrorCategory.FORBIDDEN
    assert caught.value.details == {"field": field, "reason": reason, "agent": ALPHA}


def test_subscription_agents_and_granted_accounts_pass_the_operator_key_check():
    _refuse_operator_keys(
        topology_of(ALPHA), [manifest_of(ALPHA, model=SUBSCRIPTION)], allowed=False
    )
    _refuse_operator_keys(topology_of(ALPHA), [manifest_of(ALPHA)], allowed=True)


async def test_deploy_refuses_operator_keys_before_anything_starts(
    workspace,  # noqa: F811
    docker,  # noqa: F811
    healthy,  # noqa: F811
):
    two_graphs(workspace)
    manager = limited(workspace, docker, UserLimits(), operator_key=False)

    err = await refused(manager, FIRST, deployer=ALICE)

    assert err.code == ErrorCode.ACC_001
    assert docker.created == []
    assert await asyncio.to_thread(manager.store.list) == []
    await manager.deploy(FIRST)  # 운영자는 그대로
    await manager.launcher.stop_all()


# --- 저장소 ---------------------------------------------------------------------------


def test_sqlite_store_round_trips_the_deployer(tmp_path):
    store = SqliteDeploymentStore(tmp_path / "deployments.db")
    record = DeploymentRecord("dep-1", FIRST, "1.0.0", DeploymentStatus.STARTING, deployer=ALICE)
    assert store.create(record)
    ready = DeploymentRecord("dep-1", FIRST, "1.0.0", DeploymentStatus.READY, deployer=ALICE)
    assert store.replace(record, ready)

    assert store.get("dep-1") == ready


def test_an_old_record_without_a_deployer_reads_as_the_operator(tmp_path):
    path = tmp_path / "deployments.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE deployments (deployment_id TEXT PRIMARY KEY, graph TEXT NOT NULL, "
            "version TEXT NOT NULL, status TEXT NOT NULL, agents TEXT NOT NULL, error TEXT, "
            "updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO deployments VALUES ('dep-1', 'g', '1.0.0', 'ready', '[]', NULL, 't')"
        )

    record = SqliteDeploymentStore(path).get("dep-1")

    assert record is not None
    assert record.deployer == OPERATOR_DEPLOYER
