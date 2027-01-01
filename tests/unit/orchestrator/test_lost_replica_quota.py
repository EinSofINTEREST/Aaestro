"""Replicas of a ``lost`` deployment hold their quota until a teardown removes them (#1282).

재부착이 붙이지 않은 배포의 컨테이너는 떠 있다 — 어느 경로로 ``lost`` 가 됐든 정상 재부착과 같은
몫으로 센다. ``world`` 의 세 배포 (alice · 운영자: 에이전트 + 사이드카, bob: 에이전트) 는
컨테이너마다 1 코어다.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import yaml
from structlog.testing import capture_logs

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.accounts import SqliteAccountStore
from aaestro.runtime.launcher import NANO_CPUS_PER_CORE
from tests.unit.orchestrator.test_corrupt_rows_at_startup import BAD_TEXT, MARKER, World
from tests.unit.orchestrator.test_corrupt_rows_at_startup import world as world  # noqa: F401
from tests.unit.runtime.test_deployments import (
    ALPHA,
    BETA,
    FIRST,
    PAIR,
    SECOND,
    graph_doc,
    with_sidecar,
    write,
)
from tests.unit.runtime.test_deployments import docker as docker  # noqa: F401
from tests.unit.runtime.test_deployments import healthy as healthy  # noqa: F401
from tests.unit.runtime.test_deployments import workspace as workspace  # noqa: F401

if TYPE_CHECKING:
    from aaestro.runtime.deployments import DeploymentManager


def least_host(manager: DeploymentManager) -> float:
    """1 코어 에이전트 하나를 더 띄울 수 있는 최소 호스트 한도 (0.5 코어 간격)."""
    launcher = manager.launcher
    beta = manager.catalog.agent(BETA)
    for cores in (n / 2 for n in range(1, 41)):
        launcher.host_cpu_cores = cores
        try:
            launcher.admit(beta, deployment="dep-new")
        except AaestroError as err:
            assert err.code == ErrorCode.RT_006
        else:
            launcher.host_cpu_cores = None
            return cores
    raise AssertionError("no host limit admits the launch")


def least_group(world: World, manager: DeploymentManager) -> float:
    """`least_host` 와 같되 그룹 quota (카탈로그의 global 선언) 로."""
    path = world.workspace / "groups" / "global.yaml"
    text = path.read_text("utf-8")
    beta = manager.catalog.agent(BETA)
    try:
        for cores in (n / 2 for n in range(1, 41)):
            doc = yaml.safe_load(text)
            doc["spec"]["quotas"] = {"cpu": str(cores)}
            write(path, doc)
            try:
                manager.launcher.admit(beta, deployment="dep-new")
            except AaestroError as err:
                assert err.code == ErrorCode.RT_006
            else:
                return cores
    finally:
        path.write_text(text, "utf-8")
    raise AssertionError("no group quota admits the launch")


def lose(world: World, monkeypatch: pytest.MonkeyPatch, how: str) -> DeploymentManager:
    """alice 의 배포를 ``how`` 로 잃는 새 프로세스 — 컨테이너는 그대로 떠 있다."""
    if how == "limits":
        world.spoil_limits(MARKER)
    elif how == "names":
        world.spoil_names("agent", BAD_TEXT)
    elif how == "already lost":
        world.spoil("status", "lost")
    elif how == "row":
        for column in ("agents", "declared", "graph"):
            world.spoil(column, BAD_TEXT)
        # 이름을 알려 줄 것이 컨테이너 라벨뿐이다
        world.sql(
            world.deployments_path,
            "DELETE FROM container_names WHERE deployment_id = ?",
            world.ids["alice"],
        )
    manager = world.manager()
    if how == "isolation":
        real = manager.launcher.engine.verify_isolation

        async def mismatched(agent: str, image: str, container_id: str, *rest: Any) -> None:
            if container_id in world.containers("alice"):
                raise RuntimeError("inspect failed")
            await real(agent, image, container_id, *rest)

        monkeypatch.setattr(manager.launcher.engine, "verify_isolation", mismatched)
    elif how == "not adopted":
        adopt = manager.launcher.adopt

        async def refused(agent: str, **kwargs: Any) -> bool:
            return kwargs["deployment"] != world.ids["alice"] and await adopt(agent, **kwargs)

        monkeypatch.setattr(manager.launcher, "adopt", refused)
    return manager


LOST = ["limits", "names", "already lost", "row", "isolation", "not adopted"]


async def test_a_normal_reattach_is_the_baseline(world):
    manager = world.manager()
    await manager.reattach()
    assert (least_host(manager), least_group(world, manager)) == (6.0, 6.0)


@pytest.mark.parametrize("how", LOST)
async def test_a_lost_deployment_holds_the_host_quota_until_it_is_torn_down(
    world, monkeypatch, how
):
    manager, alice = lose(world, monkeypatch, how), world.ids["alice"]
    with capture_logs() as logs:
        await manager.reattach()

    assert manager.get(alice).status == "lost"
    assert (least_host(manager), least_group(world, manager)) == (6.0, 6.0)
    # 세기만 한다 — 라우팅 · 감시 대상이 아니고 신원은 살아나지 않는다
    assert not manager.launcher.replicas_of(ALPHA, deployment=alice)
    assert not [key for key in manager.launcher._monitors if key[0] == alice]
    assert manager.launcher.clients(deployment=alice) == {}
    if how != "already lost":  # 이 기록은 대역이 상태만 바꿨다 — 회수는 잃을 때 한다
        assert world.live_identities() == {"bob", "operator"}
    assert not [e for e in logs if e["event"].startswith("leftover container not kept")]

    assert (await manager.teardown(alice)).status == "stopped"
    assert world.containers("alice") == set()
    assert not manager.launcher.holds(alice)
    assert (least_host(manager), least_group(world, manager)) == (4.0, 4.0)


@pytest.mark.parametrize("how", LOST)
async def test_containers_removed_by_hand_do_not_keep_the_deployment_lost(world, monkeypatch, how):
    manager, alice = lose(world, monkeypatch, how), world.ids["alice"]
    await manager.reattach()
    for container in world.containers("alice"):
        world.docker.remove(container)  # docker rm

    torn = await manager.teardown(alice)

    assert torn.status == "stopped", torn.error
    assert not manager.launcher.holds(alice)
    assert least_host(manager) == 4.0


async def test_a_failed_removal_keeps_the_share(world, monkeypatch):
    manager, alice = lose(world, monkeypatch, "limits"), world.ids["alice"]
    await manager.reattach()
    world.docker._remove_failures = 99

    assert (await manager.teardown(alice)).status == "lost"
    assert least_host(manager) == 6.0

    world.docker._remove_failures = 0
    assert (await manager.teardown(alice)).status == "stopped"
    assert least_host(manager) == 4.0


@pytest.mark.parametrize("how", ["names", "already lost"])
async def test_a_lost_deployment_counts_against_its_deployer(world, monkeypatch, how):
    """alice 는 에이전트 + 사이드카로 2 코어를 쥔다 — 1 코어를 더하면 2.5 를 넘는다."""
    accounts = SqliteAccountStore(world.accounts_path)
    accounts.set_limits("alice", {"cpu": "2.5"}, operator_key=True)
    manager = lose(world, monkeypatch, how)
    await manager.reattach()

    with pytest.raises(AaestroError) as refused:
        await manager.deploy(SECOND, deployer="alice")
    assert refused.value.code == ErrorCode.RT_006

    await manager.teardown(world.ids["alice"])
    await manager.deploy(SECOND, deployer="alice")
    await manager.launcher.stop_all()


async def test_a_replica_adopted_and_let_go_is_counted_once(world):
    """형제가 사라져 놓은 레플리카는 launcher 목록이 이미 센다 — 라벨로 찾은 것과 겹치지 않는다."""
    write(world.workspace / "graphs" / f"{PAIR}.yaml", graph_doc(PAIR, [ALPHA, BETA]))
    first = world.manager()
    pair = (await first.deploy(PAIR)).deployment_id
    [gone] = [la for la in first.launcher.launched.values() if la.agent == BETA]
    world.docker.remove(gone.handle.container_id)
    manager = world.manager()
    await manager.reattach()

    assert manager.get(pair).status == "lost"
    assert manager.launcher.replicas_of(ALPHA, deployment=pair)
    assert not manager.launcher.orphans_of(ALPHA, deployment=pair)
    assert least_host(manager) == 8.0  # 6.0 + 남은 alpha 와 그 사이드카
    await first.launcher.stop_all()


def sidecars_of(world: World, who: str = "alice") -> set[str]:
    labels = world.docker.labels_of
    return {c for c in world.containers(who) if "aaestro.replica" not in labels(c)}


def agent_exited(world: World, monkeypatch: pytest.MonkeyPatch, who: str = "alice") -> None:
    """``who`` 의 에이전트 컨테이너만 종료됐다 — 사이드카는 떠 있다."""
    inspect = world.docker.inspect
    agents = world.containers(who) - sidecars_of(world, who)
    monkeypatch.setattr(
        world.docker, "inspect", lambda c: {"Running": False} if c in agents else inspect(c)
    )


def resize(world: World, monkeypatch: pytest.MonkeyPatch, cores: float | None) -> None:
    """alice 에이전트 컨테이너의 실제 CPU 한도 — None 이면 읽지 못한다."""
    real = world.docker.hardening_of
    mine = world.docker.labeled({"aaestro.deployment": world.ids["alice"], "aaestro.replica": "0"})

    def found(container_id: str) -> dict[str, Any]:
        if container_id not in mine:
            return real(container_id)
        if cores is None:
            raise RuntimeError("inspect failed")
        return {**real(container_id), "NanoCpus": int(cores * NANO_CPUS_PER_CORE)}

    monkeypatch.setattr(world.docker, "hardening_of", found)


@pytest.mark.parametrize(
    ("declared", "actual", "least", "counted_by"),
    [
        pytest.param(True, 3.0, 8.0, None, id="actual-above-declared"),
        pytest.param(True, 0.5, 6.0, None, id="declared-above-actual"),
        pytest.param(True, None, 6.0, "declaration", id="limits-unreadable"),
        pytest.param(False, 3.0, 8.0, None, id="manifest-unreadable"),
        pytest.param(False, None, 5.0, "nothing", id="both-unreadable"),
    ],
)
async def test_the_share_is_the_larger_of_declared_and_actual_as_far_as_they_can_be_read(
    world, monkeypatch, declared, actual, least, counted_by
):
    """사이드카 (#910) 와 같은 규칙 — 모두 읽지 못하면 세지 못하고 WARN 만 남는다."""
    resize(world, monkeypatch, actual)
    world.spoil("status", "lost")
    await world.manager().teardown(world.ids["operator"])  # 같은 에이전트를 쓰는 배포를 뺀다
    least -= 2.0
    manager, alice = world.manager(), world.ids["alice"]
    manifest = world.workspace / "agents" / ALPHA / "manifest.yaml"
    text = manifest.read_text("utf-8")
    if not declared:
        manifest.unlink()

    with capture_logs() as logs:
        await manager.reattach()

    assert least_host(manager) == least
    warned = [e for e in logs if e["event"] == "left agent container limits unreadable"]
    assert [e["counted_by"] for e in warned] == ([counted_by] if counted_by else [])
    manifest.write_text(text, "utf-8")
    assert (await manager.teardown(alice)).status == "stopped"
    assert not manager.launcher.holds(alice)
    assert least_host(manager) == 2.0


async def test_a_container_removed_while_its_limits_are_read_is_not_counted(world, monkeypatch):
    """한도를 기다리는 사이 해체가 지운 컨테이너를 되살려 세지 않는다."""
    manager, alice = lose(world, monkeypatch, "already lost"), world.ids["alice"]
    launcher = manager.launcher
    held_by = launcher._held_by

    async def removed_meanwhile(container_id: str, *args: Any, **kwargs: Any) -> Any:
        found = await held_by(container_id, *args, **kwargs)
        if container_id in launcher._orphans:
            launcher.orphan_removed(container_id)
        return found

    monkeypatch.setattr(launcher, "_held_by", removed_meanwhile)
    await manager.reattach()

    assert not launcher.orphans_of(ALPHA, deployment=alice)


async def test_a_replica_with_an_unreadable_manifest_still_counts_against_its_deployer(
    world, monkeypatch
):
    accounts = SqliteAccountStore(world.accounts_path)
    accounts.set_limits("alice", {"cpu": "2.5"}, operator_key=True)
    manager = lose(world, monkeypatch, "already lost")
    (world.workspace / "agents" / ALPHA / "manifest.yaml").unlink()
    await manager.reattach()
    manager._deployers["dep-new"] = "alice"

    with pytest.raises(AaestroError) as refused:
        manager.launcher.admit(manager.catalog.agent(BETA), deployment="dep-new")
    assert refused.value.code == ErrorCode.RT_006


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "manifest-unreadable"])
async def test_the_share_is_counted_once_at_every_step_of_the_hand_over(
    world, monkeypatch, declared
):
    """선예약에서 남은 컨테이너로 넘어가는 모든 await 에서 정상 재부착과 같은 몫이다.

    두 번 세면 그 사이 정상 배포의 재시작이 ``RT_006`` 으로 영구 실패하고, 빠뜨리면 기동이 통과한다.
    """
    manager = lose(world, monkeypatch, "limits")
    launcher, seen = manager.launcher, []
    keep = manager._keep_leftovers

    async def keeping(record: Any, declarations: Any) -> None:
        seen.append(("keep", least_host(manager)))
        await keep(record, declarations if declared else dict.fromkeys(declarations))

    def watched(name: str) -> None:
        real = getattr(launcher, name)

        async def spy(container_id: str, *args: Any, **kwargs: Any) -> Any:
            if container_id in launcher._orphans:
                seen.append((name, least_host(manager)))
            found = await real(container_id, *args, **kwargs)
            if container_id in launcher._orphans:
                seen.append((name, least_host(manager)))
            return found

        monkeypatch.setattr(launcher, name, spy)

    monkeypatch.setattr(manager, "_keep_leftovers", keeping)
    watched("_exited")
    watched("_held_by")
    await manager.reattach()

    assert {name for name, _ in seen} == {"keep", "_exited", "_held_by"}
    assert {least for _, least in seen} == {6.0}, seen


@pytest.mark.parametrize("how", ["starting", "already lost", "limits", "after others"])
async def test_a_record_that_cannot_be_read_again_is_counted_by_the_known_one(
    world, monkeypatch, how
):
    """다시 읽기가 실패해도 재부착이 아는 마지막 기록으로 센다 — 이번에 LOST 로 닫은 것도."""
    if how == "starting":
        world.spoil("status", "starting")
        world.spoil("agents", "[]")
    elif how == "after others":  # 앞선 배포를 다시 붙인 뒤다 — 마지막으로 적은 기록은 남의 것이다
        world.spoil("status", "lost")
        world.spoil("updated_at", "2999-01-01T00:00:00+00:00")
    manager, alice = lose(world, monkeypatch, how), world.ids["alice"]
    real = manager.store.get

    def unavailable(deployment_id: str) -> Any:
        if deployment_id == alice:
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="locked"
            )
        return real(deployment_id)

    with monkeypatch.context() as patched, capture_logs() as logs:
        patched.setattr(manager.store, "get", unavailable)
        await manager.reattach()

    [warned] = [e for e in logs if e["event"].startswith("deployment record not re-read")]
    assert warned["event"].endswith("leftover containers counted by the known one")
    assert manager.launcher.orphans_of(ALPHA, deployment=alice)
    assert least_host(manager) == 6.0


async def test_a_reattached_deployment_that_cannot_be_read_again_claims_no_leftovers(
    world, monkeypatch
):
    manager = world.manager()

    def unavailable(deployment_id: str) -> Any:
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="locked"
        )

    left = manager._unattached

    async def unread(record: Any) -> Any:
        with monkeypatch.context() as patched:
            patched.setattr(manager.store, "get", unavailable)
            return await left(record)

    monkeypatch.setattr(manager, "_unattached", unread)
    with capture_logs() as logs:
        await manager.reattach()

    assert least_host(manager) == 6.0
    warned = [e["event"] for e in logs if e["event"].startswith("deployment record not re-read")]
    assert warned == ["deployment record not re-read after the reattach"] * 3


@pytest.mark.parametrize("status", ["starting", "lost"])
@pytest.mark.parametrize(("exited", "least"), [(False, 6.0), (True, 5.0)], ids=["up", "exited"])
async def test_a_running_sidecar_is_counted_once_whether_or_not_its_agent_runs(
    world, monkeypatch, status, exited, least
):
    """종료된 에이전트는 자기 몫만 빠진다 — 사이드카는 해체까지 한 번 세어진다."""
    world.spoil("status", status)
    world.spoil("agents", "[]")
    manager, alice = world.manager(), world.ids["alice"]
    if exited:
        agent_exited(world, monkeypatch)
    await manager.reattach()

    assert manager.get(alice).status == status
    assert (least_host(manager), least_group(world, manager)) == (least, least)

    assert (await manager.teardown(alice)).status == "stopped"
    assert world.containers("alice") == set()
    assert not manager.launcher.sidecars_reserved
    assert (least_host(manager), least_group(world, manager)) == (4.0, 4.0)


@pytest.mark.parametrize(("exited", "least"), [(False, 5.0), (True, 4.0)], ids=["up", "exited"])
@pytest.mark.parametrize("recorded", [True, False], ids=["replicas", "no-replicas"])
@pytest.mark.parametrize("status", ["starting", "lost"])
async def test_a_sidecar_that_is_already_gone_is_not_counted_with_its_agent(
    world, monkeypatch, status, recorded, exited, least
):
    """선언이 아니라 남은 것을 센다 — 지워진 사이드카의 몫이 들어갈 수 있는 기동을 막지 않게."""
    world.spoil("status", status)
    if not recorded:
        world.spoil("agents", "[]")
    for container in sidecars_of(world):
        world.docker.remove(container)
    if exited:
        agent_exited(world, monkeypatch)
    manager, alice = world.manager(), world.ids["alice"]
    await manager.reattach()

    assert (least_host(manager), least_group(world, manager)) == (least, least)

    assert (await manager.teardown(alice)).status == "stopped"
    assert (least_host(manager), least_group(world, manager)) == (4.0, 4.0)


@pytest.mark.parametrize(("exited", "least"), [(False, 6.0), (True, 5.0)], ids=["up", "exited"])
@pytest.mark.parametrize("broken", ["list", "label"])
async def test_sidecars_that_cannot_be_identified_are_counted_by_the_declaration(
    world, monkeypatch, broken, exited, least
):
    """남았는지 모르면 남은 에이전트의 선언 몫을 그대로 둔다 — 과소 계산하지 않는다."""
    world.spoil("status", "lost")
    if exited:
        agent_exited(world, monkeypatch)
    manager, mine = world.manager(), sidecars_of(world)
    labeled, labels_of = world.docker.labeled, world.docker.labels_of

    def listing(labels: dict[str, str]) -> Any:
        if "aaestro.role" in labels:
            raise RuntimeError("daemon hiccup")
        return labeled(labels)

    def labels(container_id: str) -> dict[str, str]:
        if container_id in mine:
            raise RuntimeError("daemon hiccup")
        return labels_of(container_id)

    if broken == "list":
        monkeypatch.setattr(world.docker, "labeled", listing)
    else:
        monkeypatch.setattr(world.docker, "labels_of", labels)
    with capture_logs() as logs:
        await manager.reattach()

    assert [e for e in logs if e["event"].startswith("left mcp sidecar")]
    assert (least_host(manager), least_group(world, manager)) == (least, least)


@pytest.mark.parametrize(("exited", "least"), [(False, 5.0), (True, 4.0)], ids=["up", "exited"])
async def test_sidecars_partly_identified_are_counted_once(world, monkeypatch, exited, least):
    """둘 중 하나의 라벨만 읽지 못했다 — 찾은 것의 예약과 남은 선언이 겹치지 않는다."""
    first = world.manager()
    for who in ("alice", "operator"):
        await first.teardown(world.ids[who])
    path = world.workspace / "agents" / ALPHA / "manifest.yaml"
    doc = yaml.safe_load(path.read_text("utf-8"))
    servers = doc["spec"]["mcp"]["servers"]
    servers.append({**servers[0], "name": "second"})
    write(path, doc)
    two = world.ids["two"] = (await first.deploy(FIRST)).deployment_id
    world.spoil("status", "lost", "two")
    if exited:
        agent_exited(world, monkeypatch, "two")
    unread, known = sorted(sidecars_of(world, "two"))
    labels_of = world.docker.labels_of

    def labels(container_id: str) -> dict[str, str]:
        if container_id == unread:
            raise RuntimeError("daemon hiccup")
        return labels_of(container_id)

    manager = world.manager()
    with monkeypatch.context() as patched, capture_logs() as logs:
        patched.setattr(world.docker, "labels_of", labels)
        await manager.reattach()

    assert [e for e in logs if e["event"].startswith("left mcp sidecar labels unreadable")]
    # bob 1 + 새 에이전트 1 + 사이드카 둘 (+ 떠 있으면 그 에이전트)
    assert (least_host(manager), least_group(world, manager)) == (least, least)
    assert (await manager.teardown(two)).status == "stopped"
    assert least_host(manager) == 2.0
    await first.launcher.stop_all()


def unlisted(
    world: World, monkeypatch: pytest.MonkeyPatch, manager: DeploymentManager, key: tuple[str, str]
) -> list[tuple[str, str]]:
    """``key`` (배포, 에이전트) 의 사이드카 목록 조회만 실패한다 — 복원한 순서를 돌려준다."""
    restore, labeled = manager.launcher.restore_sidecars, world.docker.labeled
    order: list[tuple[str, str]] = []

    def listing(labels: dict[str, str]) -> Any:
        if "aaestro.role" in labels and order and order[-1] == key:
            raise RuntimeError("daemon hiccup")
        return labeled(labels)

    async def restoring(deployment: str, agent: str, manifest: Any) -> None:
        order.append((deployment, agent))
        await restore(deployment, agent, manifest)

    monkeypatch.setattr(world.docker, "labeled", listing)
    monkeypatch.setattr(manager.launcher, "restore_sidecars", restoring)
    return order


async def test_sidecars_found_for_one_deployment_say_nothing_about_another(world, monkeypatch):
    """같은 에이전트의 앞선 배포는 사이드카를 찾지 못했다 — 뒤 배포가 찾아도 선언 몫을 지킨다."""
    world.spoil("status", "lost")
    world.spoil("status", "lost", "operator")
    manager = world.manager()
    first, second = (world.ids["alice"], ALPHA), (world.ids["operator"], ALPHA)
    order = unlisted(world, monkeypatch, manager, first)
    await manager.reattach()

    assert order == [first, second]
    assert least_host(manager) == 6.0


async def test_sidecars_found_for_one_agent_say_nothing_about_another(world, monkeypatch):
    """한 배포의 다른 에이전트 — 사이드카를 찾지 못한 쪽의 선언 몫은 그대로다."""
    write(world.workspace / "graphs" / f"{PAIR}.yaml", graph_doc(PAIR, [ALPHA, BETA]))
    with_sidecar(world.workspace, BETA)
    first = world.manager()
    pair = world.ids["pair"] = (await first.deploy(PAIR)).deployment_id
    world.spoil("status", "lost", "pair")
    manager = world.manager()
    order = unlisted(world, monkeypatch, manager, (pair, BETA))
    await manager.reattach()

    assert set(order) == {(pair, ALPHA), (pair, BETA)}
    assert least_host(manager) == 12.0
    await first.launcher.stop_all()


@pytest.mark.parametrize(("exited", "least"), [(False, 6.0), (True, 5.0)], ids=["up", "exited"])
@pytest.mark.parametrize("how", ["limits", "already lost"])
async def test_a_running_sidecar_is_counted_while_it_is_looked_up(
    world, monkeypatch, how, exited, least
):
    """선예약을 놓은 뒤 남은 사이드카를 찾는 동안에도 그 몫이 빠지지 않는다.

    앞서 붙인 배포의 감시는 이미 돈다 — 그 재시작이 이 사이에 quota 를 검사할 수 있다.
    """
    world.spoil("updated_at", "2999-01-01T00:00:00+00:00")  # 다른 배포를 붙인 뒤다
    manager, mine, seen = lose(world, monkeypatch, how), sidecars_of(world), []
    if exited:
        agent_exited(world, monkeypatch)
    launcher = manager.launcher
    restore, held_by = launcher.restore_sidecars, launcher._held_by

    async def restoring(*args: Any) -> None:
        assert [task for task in launcher._monitors.values() if not task.done()]
        seen.append(least_host(manager))
        await restore(*args)
        seen.append(least_host(manager))

    async def reading(container_id: str, *args: Any, **kwargs: Any) -> Any:
        found = await held_by(container_id, *args, **kwargs)
        if container_id in mine:
            seen.append(least_host(manager))
        return found

    monkeypatch.setattr(launcher, "restore_sidecars", restoring)
    monkeypatch.setattr(launcher, "_held_by", reading)
    await manager.reattach()

    assert seen == [least] * 3


async def test_exited_containers_hold_no_quota_and_are_removed_by_the_teardown(world, monkeypatch):
    """호스트가 재시작하면 모두 종료돼 lost 다 — 자원을 쥐지 않으니 다시 배포할 수 있다."""
    manager, alice = world.manager(), world.ids["alice"]
    agents = {
        c
        for who in world.ids
        for c in world.containers(who)
        if "aaestro.replica" in world.docker.labels_of(c)
    }
    inspect = world.docker.inspect
    monkeypatch.setattr(
        world.docker,
        "inspect",
        lambda c: {"Running": False, "ExitCode": 137} if c in agents else inspect(c),
    )
    await manager.reattach()

    assert {manager.get(d).status for d in world.ids.values()} == {"lost"}
    # 새 에이전트 1 + 떠 있는 사이드카 둘 (#910)
    assert (least_host(manager), least_group(world, manager)) == (3.0, 3.0)
    assert manager.launcher.orphans_of(ALPHA, deployment=alice), "해체가 지울 대상에서 빠졌다"

    assert (await manager.teardown(alice)).status == "stopped"
    assert world.containers("alice") == set()
    assert not manager.launcher.holds(alice)


async def test_a_container_whose_state_cannot_be_read_is_counted(world, monkeypatch):
    manager = lose(world, monkeypatch, "limits")
    mine, inspect = world.containers("alice"), world.docker.inspect

    def unreadable(container_id: str) -> dict[str, Any]:
        if container_id in mine:
            raise RuntimeError("daemon hiccup")
        return inspect(container_id)

    monkeypatch.setattr(world.docker, "inspect", unreadable)
    with capture_logs() as logs:
        await manager.reattach()

    assert least_host(manager) == 6.0
    [warned] = [e for e in logs if e["event"].startswith("left agent container state unreadable")]
    assert (warned["agent"], warned["deployment_id"]) == (ALPHA, world.ids["alice"])
    assert warned["image"]


async def test_one_unreadable_label_does_not_hide_the_other_containers_of_a_corrupted_row(
    world, monkeypatch
):
    """사이드카 라벨 하나를 못 읽어도 읽히는 에이전트 컨테이너는 센다."""
    manager, real = lose(world, monkeypatch, "row"), world.docker.labels_of
    [sidecar] = [c for c in world.containers("alice") if "aaestro.replica" not in real(c)]

    def flaky(container_id: str) -> dict[str, str]:
        if container_id == sidecar:
            raise RuntimeError("daemon hiccup")
        return real(container_id)

    monkeypatch.setattr(world.docker, "labels_of", flaky)
    with capture_logs() as logs:
        await manager.reattach()

    assert least_host(manager) == 6.0
    [warned] = [e for e in logs if e["event"].startswith("leftover container agent unknown")]
    assert (warned["agent"], warned["image"]) == ("unknown", "unknown")
