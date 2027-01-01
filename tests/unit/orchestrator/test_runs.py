"""RunService — 배포에 run 을 내고 이어간다 (#244)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.manifest import ModelConfig
from aaestro.core.topology import GraphMode
from aaestro.orchestrator.run import RESUMED_SUFFIX, RunHandle, RunManager, RunStatus
from aaestro.orchestrator.runs import RoutedClients, RunService
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from aaestro.orchestrator.submit import RunResult, RunSubmitter
from aaestro.runtime.deployments import DeploymentRecord, DeploymentStatus
from tests.fixtures.keys import ECHO, PLANNER, RESEARCHER
from tests.fixtures.topologies import make_mission, make_service


class FakeCatalog:
    def __init__(self, graphs: dict[str, Any]) -> None:
        self._graphs = graphs

    def graph(self, name: str):
        try:
            return self._graphs[name]
        except KeyError:
            raise AaestroError(
                category="not_found", code=ErrorCode.NF_001, message=f"unknown graph: {name}"
            ) from None


class FakeDeployments:
    def __init__(self, records: dict[str, DeploymentRecord]) -> None:
        self.records = records

    def get(self, deployment_id: str) -> DeploymentRecord:
        try:
            return self.records[deployment_id]
        except KeyError:
            raise AaestroError(
                category="not_found", code=ErrorCode.NF_001, message="unknown deployment"
            ) from None

    def deployments(self) -> list[DeploymentRecord]:
        return list(self.records.values())


@dataclass
class FakeSubmitter:
    """제출 계약만 흉내 낸다 — 무엇이 어떤 인자로 불렸는지 기록한다."""

    store: InMemoryRunStore
    calls: list[tuple[str, str]] = field(default_factory=list)
    topologies: list[Any] = field(default_factory=list)
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    stopped: bool = False
    manager: RunManager = field(init=False)

    def __post_init__(self) -> None:
        # RunService 는 재개 · 새 기록에 이 manager 의 임대를 쓴다 (#723)
        self.manager = RunManager(store=self.store)

    async def submit(
        self, topology, initial_state, *, run_id=None, announced=False, lease_until=0.0
    ) -> RunResult:
        self.calls.append(("submit", run_id))
        # 실제 manager 처럼 이 프로세스의 소유자로 쓴다 — 기록은 RunService 가 그 소유로 만들었다
        record = RunRecord(
            run_id=run_id,
            graph=topology.metadata.name,
            mode="mission",
            status="running",
            owner=self.manager.lease.owner,
        )
        assert self.store.upsert(record)
        await self.gate.wait()
        assert self.store.upsert(RunRecord(**{**record.__dict__, "status": "completed"}))
        return RunResult(
            run_id=run_id,
            graph=topology.metadata.name,
            mode=GraphMode.MISSION,
            status=RunStatus.COMPLETED,
            state={**initial_state, "report": "done"},
        )

    async def resume(self, topology, run_id, *, lease_until=0.0) -> RunResult:
        self.calls.append(("resume", run_id))
        return RunResult(
            run_id=run_id,
            graph=topology.metadata.name,
            mode=GraphMode.MISSION,
            status=RunStatus.COMPLETED,
            state={"resumed": True},
        )

    async def start_service(self, topology, initial_state, *, run_id=None, **_):
        self.calls.append(("start_service", run_id))
        self.topologies.append(topology)
        self.store.upsert(
            RunRecord(run_id=run_id, graph=topology.metadata.name, mode="service", status="running")
        )

    async def resume_service(self, topology, run_id, **_):
        self.calls.append(("resume_service", run_id))
        self.topologies.append(topology)
        resumed = f"{run_id}{RESUMED_SUFFIX}"
        self.store.upsert(
            RunRecord(
                run_id=resumed, graph=topology.metadata.name, mode="service", status="running"
            )
        )
        return RunHandle(run_id=resumed, graph=topology.metadata.name, mode=GraphMode.SERVICE)

    async def stop_services(self) -> None:
        self.stopped = True


def deployed(graph: str, version: str = "1.0.0", status=DeploymentStatus.READY) -> DeploymentRecord:
    return DeploymentRecord(deployment_id="dep-1", graph=graph, version=version, status=status)


@pytest.fixture
def parts():
    store = InMemoryRunStore()
    mission = make_mission()
    service = make_service()
    catalog = FakeCatalog({mission.metadata.name: mission, service.metadata.name: service})
    submitter = FakeSubmitter(store=store)
    return store, catalog, submitter, mission, service


def service_for(parts, record: DeploymentRecord) -> RunService:
    store, catalog, submitter, _, _ = parts
    return RunService(
        catalog=catalog,
        deployments=FakeDeployments({"dep-1": record}),
        submitter=submitter,
        store=store,
    )


async def test_submit_returns_before_the_mission_finishes(parts):
    """긴 run 을 HTTP 로 붙잡지 않는다 — 제출은 즉시, 결과는 GET."""
    store, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))

    record = await runs.submit("dep-1", {"query": "q"})

    assert record.status == "running" and record.graph == mission.metadata.name
    assert runs.result_of(record.run_id) is None
    submitter.gate.set()
    await asyncio.gather(*runs.drivers.values())
    assert runs.result_of(record.run_id).state["report"] == "done"
    assert store.get(record.run_id).status == "completed"
    assert runs.drivers == {}


async def test_an_unknown_deployment_is_not_found(parts):
    runs = service_for(parts, deployed("x"))
    runs.deployments = FakeDeployments({})

    with pytest.raises(AaestroError) as exc_info:
        await runs.submit("dep-nope", {})

    assert exc_info.value.code == ErrorCode.NF_001


async def test_a_deployment_that_is_not_ready_is_not_found(parts):
    _, _, _, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name, status=DeploymentStatus.STOPPED))

    with pytest.raises(AaestroError) as exc_info:
        await runs.submit("dep-1", {})

    assert exc_info.value.code == ErrorCode.NF_001
    assert exc_info.value.details["status"] == "stopped"


async def test_a_graph_edited_since_the_deployment_is_refused(parts):
    """배포된 컨테이너는 그 버전의 선언으로 떴다 — 다른 버전으로 run 을 내지 않는다."""
    _, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name, version="0.9.0"))

    with pytest.raises(AaestroError) as exc_info:
        await runs.submit("dep-1", {})

    assert exc_info.value.code == ErrorCode.VAL_002
    assert submitter.calls == []


async def test_a_mode_that_contradicts_the_graph_is_refused(parts):
    _, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))

    with pytest.raises(AaestroError) as exc_info:
        await runs.submit("dep-1", {}, mode="service")

    assert exc_info.value.code == ErrorCode.VAL_002
    assert submitter.calls == []


async def test_a_service_graph_starts_its_loop(parts):
    _, _, submitter, _, service = parts
    runs = service_for(parts, deployed(service.metadata.name))

    record = await runs.submit("dep-1", {}, run_id="svc-1")

    assert submitter.calls == [("start_service", "svc-1")]
    assert record.mode == "service" and record.status == "running"


async def test_resume_drives_the_recorded_graph(parts):
    store, _, submitter, mission, service = parts
    runs = service_for(parts, deployed(mission.metadata.name))
    store.upsert(
        RunRecord(
            run_id="m-1",
            graph=mission.metadata.name,
            mode="mission",
            status="failed",
            deployment_id="dep-1",
        )
    )
    store.upsert(
        RunRecord(
            run_id="s-1",
            graph=service.metadata.name,
            mode="service",
            status="halted",
            deployment_id="dep-1",
        )
    )

    await runs.resume("m-1")
    await runs.resume("s-1")
    await asyncio.gather(*runs.drivers.values())

    # 드라이버는 다음 await 에서 돈다 — 호출 순서가 아니라 집합을 본다
    assert sorted(submitter.calls) == [("resume", "m-1"), ("resume_service", "s-1")]
    assert runs.result_of("m-1").state == {"resumed": True}


class FailOnceRuntime:
    """researcher 가 첫 호출에서만 실패한다."""

    def __init__(self) -> None:
        self.invoked: list[str] = []

    async def invoke(self, node, task):
        self.invoked.append(node.id)
        if node.id == "researcher" and self.invoked.count("researcher") == 1:
            raise AaestroError(category=ErrorCategory.GRAPH, code="GRAPH_002", message="flaky")
        return TaskResult.completed(task, output={})


async def test_resume_through_the_control_plane_skips_completed_nodes(parts):
    """UI 의 재개 버튼이 타는 경로 — 실제 submitter 로 앞선 노드가 다시 돌지 않는지 본다 (#309)."""
    store, catalog, _, mission, _ = parts
    runtime = FailOnceRuntime()
    runs = RunService(
        catalog=catalog,
        deployments=FakeDeployments({"dep-1": deployed(mission.metadata.name)}),
        submitter=RunSubmitter(
            runtime=runtime,
            manager=RunManager(store=store),
            checkpointer=MemorySaver(),
        ),
        store=store,
    )
    await runs.submit("dep-1", {"query": "q"}, run_id="m-1")
    await asyncio.gather(*runs.drivers.values())
    assert store.get("m-1").status == "failed"

    await runs.resume("m-1")
    await asyncio.gather(*runs.drivers.values())

    assert runtime.invoked == ["planner", "researcher", "researcher"]
    assert store.get("m-1").status == "completed"
    assert runs.result_of("m-1").ok


async def test_resume_of_an_unknown_run_is_not_found(parts):
    runs = service_for(parts, deployed("x"))

    with pytest.raises(AaestroError) as exc_info:
        await runs.resume("nope")

    assert exc_info.value.code == ErrorCode.NF_001
    assert "nope" not in f"{exc_info.value} {exc_info.value.details}"


async def test_close_cancels_drivers_and_stops_services(parts):
    _, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))
    await runs.submit("dep-1", {})
    assert runs.drivers

    await runs.close()

    assert runs.drivers == {} and submitter.stopped


def test_routed_clients_follow_the_launcher_and_miss_cleanly():
    """없는 에이전트는 KeyError → 노드 런타임이 GRAPH_002 로 바꾼다."""
    from aaestro.runtime.docker.engine import DockerEngine
    from aaestro.runtime.launcher import AgentLauncher
    from tests.fixtures.fake_docker import FakeDockerClient

    launcher = AgentLauncher(engine=DockerEngine(client=FakeDockerClient()))
    clients = RoutedClients(launcher)

    assert clients.get("planner") is None
    assert len(clients) == 0 and list(clients) == []


async def test_routed_clients_pin_a_node_task_to_one_replica_by_its_id():
    """노드 태스크는 task_id 로 고정된다 (#743) — 재개가 보낸 같은 id 가 옛 실행에 합류하게."""
    from aaestro.runtime.docker.engine import DockerEngine
    from aaestro.runtime.launcher import AgentLauncher
    from tests.fixtures.fake_docker import FakeDockerClient
    from tests.unit.runtime.test_replicas import launch_replicas

    launcher = AgentLauncher(engine=DockerEngine(client=FakeDockerClient()))
    await launch_replicas(launcher, 2)
    clients = RoutedClients(launcher)

    assert {id(clients.for_task(ECHO, "t-1")) for _ in range(4)} == {
        id(launcher.route(ECHO, key="t-1"))
    }
    assert clients.for_task("planner", "t-1") is None


async def test_the_record_is_readable_right_after_submit_without_yielding(parts):
    """202 직후의 GET 이 404 면 안 된다 — 드라이버가 아니라 제출이 기록을 쓴다."""
    store, _, _, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))

    record = await runs.submit("dep-1", {}, run_id="fresh")

    assert store.get("fresh") is not None and record.status == "running"
    await runs.close()


async def test_a_driver_that_raises_leaves_a_failed_record(parts):
    """제출 시점의 running 기록을 그대로 두면 영원히 진행 중으로 보인다."""
    store, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))

    async def broken(topology, initial_state, *, run_id=None, announced=False, lease_until=0.0):
        await submitter.gate.wait()
        raise RuntimeError("driver exploded")

    submitter.submit = broken  # type: ignore[method-assign]
    await runs.submit("dep-1", {}, run_id="boom")
    # 끝난 구동기는 스스로 drivers 에서 빠진다 — 게이트로 붙잡아 둔 동안 집는다 (#1284)
    driver = runs.drivers["boom"]
    submitter.gate.set()
    with pytest.raises(RuntimeError, match="driver exploded"):
        await driver

    assert store.get("boom").status == "failed"
    assert runs.result_of("boom") is None


async def test_results_are_bounded(parts):
    _, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))
    runs.max_results = 2
    submitter.gate.set()
    for i in range(3):
        await runs.submit("dep-1", {}, run_id=f"r{i}")
        await asyncio.gather(*runs.drivers.values())

    assert list(runs.results) == ["r1", "r2"]
    assert runs.result_of("r0") is None


# --- 배포의 모델 override 가 run 에 이어진다 (#358) ---------------------------------

BASE_MODEL = ModelConfig(provider="anthropic", name="claude-sonnet-5")
OVERRIDES = {"researcher": {"name": "claude-haiku-4-5"}}


def base_models(node) -> ModelConfig:
    """manifest 대역 — 노드에 입혀진 override 를 그대로 올린다 (catalog 없이 배선만 본다)."""
    return BASE_MODEL.overridden(node.model)


def overridden_deployment(graph: str) -> DeploymentRecord:
    return DeploymentRecord(
        deployment_id="dep-1",
        graph=graph,
        version="1.0.0",
        status=DeploymentStatus.READY,
        model_overrides=OVERRIDES,
    )


def real_runs(parts, runtime, deployments: dict[str, DeploymentRecord]) -> RunService:
    store, catalog, _, _, _ = parts
    return RunService(
        catalog=catalog,
        deployments=FakeDeployments(deployments),
        submitter=RunSubmitter(
            runtime=runtime,
            manager=RunManager(store=store),
            checkpointer=MemorySaver(),
            models=base_models,
        ),
        store=store,
    )


class RecordingRuntime(FailOnceRuntime):
    """노드 태스크가 받은 모델을 기록한다 — researcher 는 첫 호출에서 실패한다."""

    def __init__(self) -> None:
        super().__init__()
        self.models: list[tuple[str, str | None]] = []

    async def invoke(self, node, task):
        model = task.config.model
        self.models.append((node.id, None if model is None else model.name))
        return await super().invoke(node, task)


async def test_submit_runs_nodes_with_the_deployment_overrides_and_copies_them(parts):
    store, _, _, mission, _ = parts
    runtime = RecordingRuntime()
    runs = real_runs(parts, runtime, {"dep-1": overridden_deployment(mission.metadata.name)})

    await runs.submit("dep-1", {"query": "q"}, run_id="m-1")
    await asyncio.gather(*runs.drivers.values())

    assert runtime.models == [("planner", "claude-sonnet-5"), ("researcher", "claude-haiku-4-5")]
    # 슬롯 반납 같은 핸들 갱신이 지나간 뒤에도 남아 있어야 한다
    assert store.get("m-1").model_overrides == OVERRIDES


async def test_resume_keeps_the_models_even_after_the_deployment_is_gone(parts):
    store, _, _, mission, _ = parts
    runtime = RecordingRuntime()
    deployments = {"dep-1": overridden_deployment(mission.metadata.name)}
    runs = real_runs(parts, runtime, deployments)
    await runs.submit("dep-1", {"query": "q"}, run_id="m-1")
    await asyncio.gather(*runs.drivers.values())
    assert store.get("m-1").status == "failed"
    deployments.clear()

    await runs.resume("m-1")
    await asyncio.gather(*runs.drivers.values())

    assert runtime.models[-1] == ("researcher", "claude-haiku-4-5")
    assert store.get("m-1").status == "completed"
    assert store.get("m-1").model_overrides == OVERRIDES


async def test_a_service_run_records_and_resumes_with_the_deployment_overrides(parts):
    store, _, submitter, _, service = parts
    node_id = service.spec.nodes[0].id
    record = DeploymentRecord(
        deployment_id="dep-1",
        graph=service.metadata.name,
        version=service.metadata.version,
        status=DeploymentStatus.READY,
        model_overrides={node_id: {"name": "claude-haiku-4-5"}},
    )
    runs = service_for(parts, record)

    await runs.submit("dep-1", {}, run_id="svc-1")
    store.upsert(
        RunRecord(run_id="svc-1", graph=service.metadata.name, mode="service", status="halted")
    )
    await runs.resume("svc-1")

    started, resumed = submitter.topologies
    for topology in (started, resumed):
        assert topology.node(node_id).model.name == "claude-haiku-4-5"
    assert store.get("svc-1").model_overrides == {node_id: {"name": "claude-haiku-4-5"}}
    # 재개된 run 은 새 id 다 — 그것을 다시 재개해도 같은 모델이어야 한다
    assert store.get(f"svc-1{RESUMED_SUFFIX}").model_overrides == {
        node_id: {"name": "claude-haiku-4-5"}
    }


async def _slow_to_cancel() -> RunResult:
    """취소를 받아도 바로 끝나지 않는 드라이버 — 정리가 오래 걸리는 경우."""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        await asyncio.sleep(0.5)
        raise
    raise AssertionError("unreachable")


async def test_close_yields_to_an_outer_cancellation(parts):
    """종료 타임아웃이 드라이버 정리가 끝날 때까지 삼켜지면 안 된다 (#490)."""
    _, _, _, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))
    runs._drive("slow", _slow_to_cancel)  # noqa: SLF001
    await asyncio.sleep(0)

    drivers = list(runs.drivers.values())

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(runs.close(), 0.1)

    assert all(task.done() and task.cancelled() for task in drivers)


async def test_close_logs_a_driver_that_failed_and_still_finishes(parts):
    from structlog.testing import capture_logs

    _, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))

    async def failing() -> RunResult:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("cleanup failed") from None
        raise AssertionError("unreachable")

    runs._drive("bad", failing)  # noqa: SLF001
    await asyncio.sleep(0)

    with capture_logs() as logs:
        await runs.close()

    failed = [e for e in logs if e["event"] == "run driver failed while closing"]
    assert [e["log_level"] for e in failed] == ["warning"]
    assert [(e["run_id"], e["error_code"]) for e in failed] == [("bad", ErrorCode.INTERNAL_001)]
    assert "graph" in failed[0]
    assert submitter.stopped and runs.drivers == {}


async def test_close_lets_every_driver_finish_its_cleanup(parts):
    """`close()` 가 전부 끊어 둔 뒤 하나씩 `cancel_and_wait` 로 기다리면 안 된다 (#490).

    그 형태는 뒤 드라이버가 이미 정리 중일 때 두 번째 취소를 넣어 정리를 자른다.
    """
    _, _, _, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))
    finished: list[int] = []

    def slow(index: int, delay: float):
        async def driver() -> RunResult:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(delay)
                finished.append(index)
                raise
            raise AssertionError("unreachable")

        return driver

    for index, delay in enumerate((0.05, 0.15, 0.01)):
        runs._drive(f"run-{index}", slow(index, delay))  # noqa: SLF001
    await asyncio.sleep(0)

    await runs.close()

    assert sorted(finished) == [0, 1, 2]


async def test_close_stops_services_even_when_cancelled_from_outside(parts):
    _, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))
    runs._drive("slow", _slow_to_cancel)  # noqa: SLF001
    await asyncio.sleep(0)

    drivers = list(runs.drivers.values())

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(runs.close(), 0.1)

    assert submitter.stopped and runs.drivers == {}
    assert all(task.done() and task.cancelled() for task in drivers)


async def test_close_keeps_logging_when_the_store_lookup_fails(parts, monkeypatch):
    """로그용 조회가 실패해도 남은 실패 기록과 서비스 정지는 계속된다."""
    from structlog.testing import capture_logs

    _, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))

    def failing_driver():
        async def driver() -> RunResult:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise RuntimeError("cleanup failed") from None
            raise AssertionError("unreachable")

        return driver

    runs._drive("bad-1", failing_driver())  # noqa: SLF001
    runs._drive("bad-2", failing_driver())  # noqa: SLF001
    await asyncio.sleep(0)

    def broken(run_id: str):
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="store unavailable"
        )

    monkeypatch.setattr(runs.store, "get", broken)

    with capture_logs() as logs:
        await runs.close()

    failed = [e for e in logs if e["event"] == "run driver failed while closing"]
    assert sorted(e["run_id"] for e in failed) == ["bad-1", "bad-2"]
    assert all(e["graph"] is None for e in failed)
    assert submitter.stopped


async def test_a_submitted_mission_records_the_participation_snapshot_first(parts):
    """제출의 첫 기록이 스냅샷을 남긴다 — 빠지면 빈 스냅샷이 고정되고 뒤의 기록은 채우지 못한다."""
    store, _, submitter, _, _ = parts
    spaces = {"ref": "memorysets/run-scratch@0.2.0", "as": "scratch"}
    mission = make_mission(memory={"spaces": [spaces]})
    runs = RunService(
        catalog=FakeCatalog({mission.metadata.name: mission}),
        deployments=FakeDeployments({"dep-1": deployed(mission.metadata.name)}),
        submitter=submitter,
        store=store,
    )

    record = await runs.submit("dep-1", {}, run_id="snap")
    submitter.gate.set()
    await asyncio.gather(*runs.drivers.values())

    found = store.get(record.run_id)
    assert found.status == "completed", "드라이버의 뒤 기록까지 지난 뒤에도"
    assert dict(found.memory_spaces) == {"scratch": "memorysets/run-scratch@0.2.0"}
    assert found.agents == (PLANNER, RESEARCHER)
    assert found.graph_version == mission.metadata.version


async def test_a_service_submission_pins_overrides_on_the_record_it_owns(parts):
    """control plane 이 제출 뒤 override 를 남기는 쓰기는 자기 기록이라 통과한다 (#662).

    새 제출이 이미 있는 기록을 거절하는 규칙이 같은 프로세스의 정상 경로를 막지 않는지 본다.
    """
    store, catalog, _, _, service = parts

    class Idle:
        async def invoke(self, node, task) -> TaskResult:
            return TaskResult.completed(task, output={})

    node_id = service.spec.nodes[0].id
    manager = RunManager(store=store)
    runs = RunService(
        catalog=catalog,
        deployments=FakeDeployments(
            {
                "dep-1": DeploymentRecord(
                    deployment_id="dep-1",
                    graph=service.metadata.name,
                    version=service.metadata.version,
                    status=DeploymentStatus.READY,
                    model_overrides={node_id: {"name": "claude-haiku-4-5"}},
                )
            }
        ),
        submitter=RunSubmitter(runtime=Idle(), manager=manager, checkpointer=MemorySaver()),
        store=store,
    )

    record = await runs.submit("dep-1", {}, run_id="svc-1")
    await runs.close()

    assert record.owner == manager.lease.owner
    assert store.get("svc-1").owner == manager.lease.owner
    assert store.get("svc-1").model_overrides == {node_id: {"name": "claude-haiku-4-5"}}


async def test_submit_with_a_recorded_run_id_is_refused_before_it_overwrites_the_record(parts):
    """끝난 run 의 id 를 mission 제출이 다시 쓰면 공지가 기록을 덮고 thread 가 겹친다 (#663)."""
    store, _, _, mission, _ = parts
    runs = real_runs(parts, RecordingRuntime(), {"dep-1": deployed(mission.metadata.name)})
    await runs.submit("dep-1", {"query": "q"}, run_id="m-1")
    await asyncio.gather(*runs.drivers.values())
    before = store.get("m-1")

    with pytest.raises(AaestroError) as exc_info:
        await runs.submit("dep-1", {"query": "q"}, run_id="m-1")

    assert exc_info.value.code == ErrorCode.GRAPH_006
    assert store.get("m-1") == before


# --- run 은 자기 배포의 레플리카로만 간다 (#476) --------------------------------------------


async def _two_deployments_of_echo():
    from aaestro.runtime.docker.engine import DockerEngine
    from aaestro.runtime.launcher import AgentLauncher
    from tests.fixtures.fake_docker import FakeDockerClient
    from tests.unit.runtime.test_replicas import manifest

    launcher = AgentLauncher(engine=DockerEngine(client=FakeDockerClient()))
    for deployment in ("dep-a", "dep-b"):
        for replica in range(2):
            await launcher.start(manifest(), replica=replica, deployment=deployment)
    return launcher


async def test_node_tasks_of_each_run_go_only_to_their_deployments_replicas():
    launcher = await _two_deployments_of_echo()
    store = InMemoryRunStore()
    for run_id, deployment in (("r-a", "dep-a"), ("r-b", "dep-b")):
        store.upsert(
            RunRecord(
                run_id=run_id, graph="g", mode="mission", status="running", deployment_id=deployment
            )
        )
    clients = RoutedClients(launcher, store=store)

    for run_id, deployment in (("r-a", "dep-a"), ("r-b", "dep-b")):
        own = {id(r.client) for r in launcher.replicas_of(ECHO, deployment=deployment)}
        picked = {id(clients.for_task(ECHO, f"t-{n}", run_id=run_id)) for n in range(16)}
        assert picked <= own
    # 배포 안 레플리카 사이의 rendezvous 고정은 그대로다 (#743)
    assert clients.for_task(ECHO, "t-1", run_id="r-a") is launcher.route(
        ECHO, key="t-1", deployment="dep-a"
    )


async def test_a_run_whose_deployment_was_torn_down_fails_its_node_with_graph_002():
    from aaestro.runtime.nodes import ControlNodeRuntime
    from tests.fixtures.builders import make_task
    from tests.unit.runtime.test_nodes import node

    launcher = await _two_deployments_of_echo()
    store = InMemoryRunStore()
    store.upsert(
        RunRecord(run_id="r-x", graph="g", mode="mission", status="running", deployment_id="dep-x")
    )
    runtime = ControlNodeRuntime(clients=RoutedClients(launcher, store=store))

    with pytest.raises(AaestroError) as caught:
        await runtime.invoke(node(agent="agents/echo@0.1.0"), make_task(run_id="r-x"))

    assert caught.value.code == ErrorCode.GRAPH_002


async def test_submit_records_the_deployment_on_the_run(parts):
    store, _, submitter, mission, service = parts
    runs = RunService(
        catalog=parts[1],
        deployments=FakeDeployments(
            {"dep-m": _ready("dep-m", mission), "dep-s": _ready("dep-s", service)}
        ),
        submitter=submitter,
        store=store,
    )

    await runs.submit("dep-m", {}, run_id="m-1")
    await runs.submit("dep-s", {}, run_id="s-1")

    assert store.get("m-1").deployment_id == "dep-m"
    assert store.get("s-1").deployment_id == "dep-s"
    submitter.gate.set()
    await asyncio.gather(*runs.drivers.values())


def _ready(deployment_id: str, topology) -> DeploymentRecord:
    return DeploymentRecord(
        deployment_id=deployment_id,
        graph=topology.metadata.name,
        version=topology.metadata.version,
        status=DeploymentStatus.READY,
    )


def _old_record(run_id: str, topology, mode: str, status: str) -> RunRecord:
    # deployment_id 컬럼이 없던 시절의 기록
    return RunRecord(run_id=run_id, graph=topology.metadata.name, mode=mode, status=status)


@pytest.mark.parametrize("which", ["mission", "service"])
async def test_an_old_record_resumes_on_its_graphs_only_ready_deployment(parts, which):
    store, catalog, submitter, mission, service = parts
    topology, status = (mission, "failed") if which == "mission" else (service, "halted")
    other = _ready("dep-other", service if which == "mission" else mission)
    runs = RunService(
        catalog=catalog,
        deployments=FakeDeployments({"dep-1": _ready("dep-1", topology), "dep-other": other}),
        submitter=submitter,
        store=store,
    )
    store.upsert(_old_record("old", topology, which, status))

    await runs.resume("old")
    await asyncio.gather(*runs.drivers.values())

    # halted service run 은 새 id 로 잇는다 — 그 기록이 배포를 쥐어야 노드가 그 배포로 간다
    resumed = "old" if which == "mission" else f"old{RESUMED_SUFFIX}"
    assert store.get(resumed).deployment_id == "dep-1"


@pytest.mark.parametrize(
    ("ready", "code"),
    [(("dep-1", "dep-2"), ErrorCode.RT_010), ((), ErrorCode.GRAPH_006)],
)
async def test_an_old_record_without_a_sole_ready_deployment_is_not_resumed(parts, ready, code):
    store, catalog, submitter, mission, _ = parts
    records = {dep: _ready(dep, mission) for dep in ready}
    records["dep-down"] = DeploymentRecord(
        deployment_id="dep-down",
        graph=mission.metadata.name,
        version=mission.metadata.version,
        status=DeploymentStatus.STOPPED,
    )
    runs = RunService(
        catalog=catalog,
        deployments=FakeDeployments(records),
        submitter=submitter,
        store=store,
    )
    store.upsert(_old_record("old", mission, "mission", "failed"))

    with pytest.raises(AaestroError) as caught:
        await runs.resume("old")

    assert caught.value.code == code
    if code == ErrorCode.RT_010:
        assert caught.value.details["deployments"] == ["dep-1", "dep-2"]
    # 거절은 임대를 가져가기 전이다 — 기록은 그대로다
    assert submitter.calls == [] and store.get("old").owner == ""


@pytest.mark.parametrize("recorded", [None, ""])
async def test_a_run_not_pinned_to_a_deployment_fails_its_node_even_with_one_deployment(recorded):
    """배포 고정 실패 — launcher 에 배포가 하나뿐이어도 그쪽으로 조용히 보내지 않는다."""
    from structlog.testing import capture_logs

    from aaestro.runtime.nodes import ControlNodeRuntime
    from tests.fixtures.builders import make_task
    from tests.unit.runtime.test_nodes import node

    launcher = await _launched_in("dep-a")
    store = InMemoryRunStore()
    if recorded is not None:
        store.upsert(
            RunRecord(run_id="r-1", graph="g", mode="mission", status="running", deployment_id="")
        )
    runtime = ControlNodeRuntime(clients=RoutedClients(launcher, store=store))

    with capture_logs() as logs, pytest.raises(AaestroError) as caught:
        await runtime.invoke(node(agent="agents/echo@0.1.0"), make_task(run_id="r-1"))

    assert caught.value.code == ErrorCode.GRAPH_002
    assert any(
        e["event"] == "run has no recorded deployment, node task not routed"
        and e["run_id"] == "r-1"
        for e in logs
    )


async def test_without_a_run_store_routing_keeps_the_launchers_name_rule():
    """테스트 · 단독 실행 배선 (store 없음) — 배포가 하나면 그 배포로 간다."""
    launcher = await _launched_in("dep-a")

    client = RoutedClients(launcher).for_task(ECHO, "t-1", run_id="r-1")

    assert client is launcher.route(ECHO, key="t-1", deployment="dep-a")


async def _launched_in(*deployments: str):
    from aaestro.runtime.docker.engine import DockerEngine
    from aaestro.runtime.launcher import AgentLauncher
    from tests.fixtures.fake_docker import FakeDockerClient
    from tests.unit.runtime.test_replicas import manifest

    launcher = AgentLauncher(engine=DockerEngine(client=FakeDockerClient()))
    for deployment in deployments:
        await launcher.start(manifest(), replica=0, deployment=deployment)
    return launcher


# --- 시작 그래프 버전과 다른 재개 (#975) ----------------------------------------------


def _bumped(topology, version: str = "1.1.0"):
    return topology.model_copy(
        update={"metadata": topology.metadata.model_copy(update={"version": version})}
    )


# 새 버전에서 사라진 노드를 가리키는 override 도 VAL_002 가 아니라 버전 거절이 먼저다
@pytest.mark.parametrize("overrides", [{}, {"ghost-node": {"name": "claude-haiku-4-5"}}])
@pytest.mark.parametrize(
    ("which", "status"),
    [("mission", "failed"), ("mission", "running"), ("service", "halted"), ("service", "running")],
)
async def test_resume_on_another_graph_version_is_graph_006_before_taking_the_lease(
    parts, which, status, overrides
):
    store, _, submitter, mission, service = parts
    topology = mission if which == "mission" else service
    runs = RunService(
        catalog=FakeCatalog({topology.metadata.name: _bumped(topology)}),
        deployments=FakeDeployments({"dep-1": _ready("dep-1", topology)}),
        submitter=submitter,
        store=store,
    )
    # running 은 소유자의 임대가 만료된 기록 — 버전이 같았다면 재개가 가져갔을 것이다
    store.upsert(
        RunRecord(
            run_id="r-1",
            graph=topology.metadata.name,
            mode=which,
            status=status,
            owner="dead-owner",
            lease_until=1.0,
            deployment_id="dep-1",
            graph_version="1.0.0",
            model_overrides=overrides,
        )
    )
    before = store.get("r-1")

    with pytest.raises(AaestroError) as caught:
        await runs.resume("r-1")

    assert caught.value.code == ErrorCode.GRAPH_006
    assert caught.value.details == {"recorded": "1.0.0", "current": "1.1.0"}
    assert submitter.calls == []
    assert store.get("r-1") == before
    assert (before.status, before.owner, before.lease_until) == (status, "dead-owner", 1.0)


@pytest.mark.parametrize("recorded", ["1.0.0", ""])
@pytest.mark.parametrize(("which", "status"), [("mission", "failed"), ("service", "halted")])
async def test_resume_on_the_same_version_or_an_unversioned_record_goes_on(
    parts, which, status, recorded
):
    # 빈 버전은 버전을 남기지 않던 시절의 기록이다 — 대조하지 않고 잇는다
    store, _, submitter, mission, service = parts
    topology = mission if which == "mission" else service
    runs = service_for(parts, deployed(topology.metadata.name))
    store.upsert(
        RunRecord(
            run_id="r-1",
            graph=topology.metadata.name,
            mode=which,
            status=status,
            deployment_id="dep-1",
            graph_version=recorded,
        )
    )

    await runs.resume("r-1")
    await asyncio.gather(*runs.drivers.values())

    assert submitter.calls == [("resume" if which == "mission" else "resume_service", "r-1")]


async def test_an_unversioned_record_resumes_even_after_the_graph_version_changed(parts):
    store, _, submitter, mission, _ = parts
    runs = RunService(
        catalog=FakeCatalog({mission.metadata.name: _bumped(mission)}),
        deployments=FakeDeployments({"dep-1": _ready("dep-1", mission)}),
        submitter=submitter,
        store=store,
    )
    store.upsert(_old_record("old", mission, "mission", "failed"))

    await runs.resume("old")
    await asyncio.gather(*runs.drivers.values())

    assert submitter.calls == [("resume", "old")]


async def test_a_real_resume_of_a_mission_after_a_graph_version_bump_is_refused(parts):
    """실제 submitter 로 낸 run 이 버전을 남기고, 버전이 오른 뒤의 재개는 노드를 돌리지 않는다."""
    store, _, _, mission, _ = parts
    runtime = FailOnceRuntime()
    catalog = FakeCatalog({mission.metadata.name: mission})
    runs = RunService(
        catalog=catalog,
        deployments=FakeDeployments({"dep-1": deployed(mission.metadata.name)}),
        submitter=RunSubmitter(
            runtime=runtime, manager=RunManager(store=store), checkpointer=MemorySaver()
        ),
        store=store,
    )
    await runs.submit("dep-1", {"query": "q"}, run_id="m-1")
    await asyncio.gather(*runs.drivers.values())
    assert store.get("m-1").graph_version == "1.0.0"
    catalog._graphs[mission.metadata.name] = _bumped(mission)  # noqa: SLF001
    before = store.get("m-1")

    with pytest.raises(AaestroError) as caught:
        await runs.resume("m-1")

    assert caught.value.code == ErrorCode.GRAPH_006
    assert store.get("m-1") == before
    assert runtime.invoked == ["planner", "researcher"]


async def test_a_real_service_start_records_its_graph_version(parts):
    store, catalog, _, _, service = parts

    class Idle:
        async def invoke(self, node, task) -> TaskResult:
            return TaskResult.completed(task, output={})

    runs = RunService(
        catalog=catalog,
        deployments=FakeDeployments({"dep-1": _ready("dep-1", service)}),
        submitter=RunSubmitter(
            runtime=Idle(), manager=RunManager(store=store), checkpointer=MemorySaver()
        ),
        store=store,
    )

    await runs.submit("dep-1", {}, run_id="svc-1")
    await runs.close()

    assert store.get("svc-1").graph_version == service.metadata.version


async def test_submit_records_who_submitted_the_run(parts):
    """채널 범위 (#1080) 의 근거 — 제출 주체가 처음 기록에 남는다. 주지 않으면 운영자다."""
    store, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))

    await runs.submit("dep-1", {}, run_id="m-chan", submitted_by="channel")
    await runs.submit("dep-1", {}, run_id="m-op")
    submitter.gate.set()
    await asyncio.gather(*runs.drivers.values())

    assert store.get("m-chan").submitted_by == "channel"
    assert store.get("m-op").submitted_by == "operator"


async def test_a_service_first_recorded_by_pin_keeps_who_submitted_it(parts):
    """슬롯이 다른 저장소를 보면 `_pin` 이 첫 기록을 쓴다 — 거기서도 제출 주체가 남는다 (#1080)."""
    store, catalog, _, _, service = parts
    runs = RunService(
        catalog=catalog,
        deployments=FakeDeployments({"dep-1": _ready("dep-1", service)}),
        submitter=FakeSubmitter(store=InMemoryRunStore()),
        store=store,
    )

    await runs.submit("dep-1", {}, run_id="svc-pin", submitted_by="channel")

    assert store.get("svc-pin").submitted_by == "channel"


async def test_a_real_service_start_records_who_submitted_it(parts):
    store, catalog, _, _, service = parts

    class Idle:
        async def invoke(self, node, task) -> TaskResult:
            return TaskResult.completed(task, output={})

    runs = RunService(
        catalog=catalog,
        deployments=FakeDeployments({"dep-1": _ready("dep-1", service)}),
        submitter=RunSubmitter(
            runtime=Idle(), manager=RunManager(store=store), checkpointer=MemorySaver()
        ),
        store=store,
    )

    await runs.submit("dep-1", {}, run_id="svc-chan", submitted_by="channel")
    await runs.close()

    assert store.get("svc-chan").submitted_by == "channel"


async def test_submit_records_the_session_on_the_first_mission_record(parts):
    """세션이 낳은 run (#1164) — 처음 기록에 세션이 남고, 주지 않으면 세션 없음이다."""
    store, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))

    await runs.submit("dep-1", {}, run_id="m-sess", session_id="sess-1")
    await runs.submit("dep-1", {}, run_id="m-none")
    submitter.gate.set()
    await asyncio.gather(*runs.drivers.values())

    assert store.get("m-sess").session_id == "sess-1"
    assert store.get("m-none").session_id == ""


async def test_a_service_first_recorded_by_pin_keeps_its_session(parts):
    store, catalog, _, _, service = parts
    runs = RunService(
        catalog=catalog,
        deployments=FakeDeployments({"dep-1": _ready("dep-1", service)}),
        submitter=FakeSubmitter(store=InMemoryRunStore()),
        store=store,
    )

    await runs.submit("dep-1", {}, run_id="svc-pin", session_id="sess-1")

    assert store.get("svc-pin").session_id == "sess-1"


async def test_a_real_service_start_records_its_session(parts):
    store, catalog, _, _, service = parts

    class Idle:
        async def invoke(self, node, task) -> TaskResult:
            return TaskResult.completed(task, output={})

    runs = RunService(
        catalog=catalog,
        deployments=FakeDeployments({"dep-1": _ready("dep-1", service)}),
        submitter=RunSubmitter(
            runtime=Idle(), manager=RunManager(store=store), checkpointer=MemorySaver()
        ),
        store=store,
    )

    await runs.submit("dep-1", {}, run_id="svc-sess", session_id="sess-1")
    await runs.close()

    assert store.get("svc-sess").session_id == "sess-1"


async def test_a_failing_failure_record_does_not_hide_why_the_driver_failed(parts, monkeypatch):
    """`_fail` 의 저장소 쓰기가 실패해도 구동의 원래 예외와 ERROR 로그가 남는다 (#813)."""
    from structlog.testing import capture_logs

    _, _, _, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))

    def broken_get(_run_id: str) -> RunRecord:
        raise RuntimeError("store down")

    monkeypatch.setattr(runs.store, "get", broken_get)

    async def failing() -> RunResult:
        raise ValueError("driver failed")

    with capture_logs() as logs:
        runs._drive("bad", failing)  # noqa: SLF001
        task = runs.drivers["bad"]
        with pytest.raises(ValueError, match="driver failed"):
            await task

    [error] = [e for e in logs if e["event"] == "run driver failed"]
    assert error["log_level"] == "error"
    assert isinstance(error["exc_info"], ValueError)
    [warning] = [e for e in logs if e["event"] == "run failure not recorded"]
    assert warning["log_level"] == "warning"
    assert warning["exception_type"] == "RuntimeError"


async def test_close_cancels_a_driver_still_running_its_end_hook(parts):
    """#1194 B — 성공한 드라이버가 종료 훅을 기다리는 동안에도 `close()` 가 끊고 기다린다."""
    _, _, submitter, mission, _ = parts
    runs = service_for(parts, deployed(mission.metadata.name))
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def hook(_run_id: str) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    runs.on_run_ended = hook
    submitter.gate.set()
    await runs.submit("dep-1", {"query": "q"}, run_id="r-hook")
    await asyncio.wait_for(entered.wait(), timeout=5)

    await runs.close()

    assert cancelled.is_set(), "close 가 훅을 기다리는 드라이버를 놓쳤다"
    assert runs.result_of("r-hook") is not None, "결과는 훅보다 먼저 기록된다"
