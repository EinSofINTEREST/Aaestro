"""Unit tests for node execution over the Control API.

그래프는 이 계약 뒤의 컨테이너 사정을 알지 못한다 — 노드가 가리키는 대상이
없으면 진행 전에 명확히 실패해야 한다.
"""

from __future__ import annotations

import asyncio

import pytest
import structlog

from aaestro.core.agent import TaskResult, TaskStatus
from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.core.manifest import agent_name
from aaestro.core.topology import NodeSpec
from aaestro.runtime.nodes import ControlNodeRuntime
from tests.fixtures.builders import make_task
from tests.fixtures.waiting import reached


class FakeControlClient:
    """Control API 응답을 스크립트하는 클라이언트 대역."""

    def __init__(self, output: dict | None = None) -> None:
        self._output = output or {"answer": "42"}
        self.calls: list[str] = []

    async def invoke(self, task):
        self.calls.append(task.task_id)
        return TaskResult.completed(task, output=self._output)

    async def cancel(self, task_id):
        self.calls.append(f"cancel:{task_id}")


def node(node_id: str = "planner", agent: str | None = "agents/planner@0.1.0") -> NodeSpec:
    return NodeSpec.model_validate({"id": node_id, "agent": agent})


def subgraph_node(node_id: str = "review") -> NodeSpec:
    """subgraph 노드 — agent 가 아니라 다른 그래프를 가리킨다."""
    return NodeSpec.model_validate({"id": node_id, "graph": "graphs/sub-review@1.0.0"})


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("agents/planner@0.1.0", "planner"),
        ("agents/feed-watcher@1.2.3", "feed-watcher"),
    ],
)
def test_agent_name_is_extracted_from_the_ref(ref, expected):
    assert agent_name(ref) == expected


async def test_node_is_routed_to_its_agent():
    client = FakeControlClient()
    runtime = ControlNodeRuntime(clients={"planner": client})

    result = await runtime.invoke(node(), make_task(task_id="t-1"))

    assert result.status == TaskStatus.COMPLETED
    assert client.calls == ["t-1"]


class PinnedClients(dict):
    """task_id 로 레플리카를 고르는 클라이언트 표 대역 (`RoutedClients.for_task` 의 계약)."""

    def __init__(self, replicas: list[FakeControlClient]) -> None:
        super().__init__()
        self.replicas = replicas
        self.asked: list[tuple[str, str]] = []
        self.runs: list[str] = []

    def for_task(self, agent: str, task_id: str, *, run_id: str) -> FakeControlClient:
        self.asked.append((agent, task_id))
        self.runs.append(run_id)
        return self.replicas[int(task_id[-1]) % len(self.replicas)]


async def test_a_node_task_goes_to_the_replica_its_task_id_picks():
    """#743 — 이름으로 round-robin 하면 재개가 보낸 같은 id 가 다른 레플리카로 간다."""
    replicas = [FakeControlClient(), FakeControlClient()]
    clients = PinnedClients(replicas)
    runtime = ControlNodeRuntime(clients=clients)

    for _ in range(2):
        await runtime.invoke(node(), make_task(task_id="t-1"))

    assert clients.asked == [("planner", "t-1")] * 2
    # run 의 배포를 고르는 열쇠 (#476) — 빠뜨리면 같은 그래프의 다른 배포로 샐 수 있다
    assert clients.runs == ["run-0001"] * 2
    assert (replicas[0].calls, replicas[1].calls) == ([], ["t-1", "t-1"])


async def test_invocations_are_tracked_in_order():
    """trace 출력과 라우팅 확인에 쓰인다."""
    runtime = ControlNodeRuntime(
        clients={"planner": FakeControlClient(), "writer": FakeControlClient()}
    )

    await runtime.invoke(node("planner"), make_task())
    await runtime.invoke(node("writer", "agents/writer@0.1.0"), make_task())

    assert runtime.invoked == ["planner", "writer"]


async def test_subgraph_node_is_rejected_not_skipped():
    """조용히 건너뛰면 그래프가 실행된 것처럼 보이면서 아무 일도 하지 않는다."""
    runtime = ControlNodeRuntime(clients={})

    with pytest.raises(AaestroError) as exc_info:
        await runtime.invoke(subgraph_node(), make_task())

    assert exc_info.value.code == "GRAPH_002"
    assert exc_info.value.category is ErrorCategory.GRAPH
    assert exc_info.value.details["graph_ref"] == "graphs/sub-review@1.0.0"


async def test_missing_container_is_graph_002():
    """노드가 가리키는 에이전트가 떠 있지 않으면 그래프가 진행할 수 없다."""
    runtime = ControlNodeRuntime(clients={})

    with pytest.raises(AaestroError) as exc_info:
        await runtime.invoke(node(), make_task())

    assert exc_info.value.code == "GRAPH_002"
    assert exc_info.value.agent == "planner"


async def test_failed_node_is_not_tracked_as_invoked():
    """호출되지 못한 노드를 호출됐다고 기록하면 trace 가 거짓말한다."""
    runtime = ControlNodeRuntime(clients={})

    with pytest.raises(AaestroError):
        await runtime.invoke(node(), make_task())

    assert runtime.invoked == []


# --- 취소 (#314) ----------------------------------------------------------------


class RunningClient:
    """태스크를 붙잡고 있는 클라이언트 대역 — 진행 중인 동안 steer 를 받는다."""

    def __init__(self, *, supported: bool = True) -> None:
        self._supported = supported
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.steers: list[tuple[str, str, str]] = []
        self.failure: Exception | None = None

    async def invoke(self, task):
        self.started.set()
        await self.release.wait()
        if self.failure is not None:
            raise self.failure
        return TaskResult.completed(task, output={})

    async def steer(self, task_id, text, *, by, steer_id=None):
        self.steers.append((task_id, text, by))
        return self._supported


class RoundRobinClients:
    """launcher 의 route 처럼 읽을 때마다 커서가 밀리고, 준비 안 된 레플리카는 KeyError.

    ``in`` 도 ``RoutedClients`` 처럼 route 를 부른다 — cancel 이 ``in`` 을 쓰면 커서가 밀린다.
    """

    def __init__(self, replicas):
        self._replicas = replicas
        self.turn = 0
        self.unready: set[int] = set()

    def __getitem__(self, agent):
        index = self.turn % len(self._replicas)
        self.turn += 1
        if index in self.unready:
            raise KeyError(agent)
        return self._replicas[index]

    def __contains__(self, agent):
        try:
            self[agent]
        except KeyError:
            return False
        return True

    def get(self, agent):
        try:
            return self[agent]
        except KeyError:
            return None


class CancellableClient(RunningClient):
    def __init__(self) -> None:
        super().__init__()
        self.cancels: list[str] = []

    async def cancel(self, task_id):
        self.cancels.append(task_id)


async def test_cancel_without_a_record_is_nf_001_and_guesses_no_replica():
    client = FakeControlClient()
    runtime = ControlNodeRuntime(clients={"planner": client})

    await runtime.invoke(node(), make_task(task_id="t-1"))
    # 끝난 태스크는 기록이 없다 — 받은 레플리카를 모르면 추측하지 않는다 (steer 와 같다)
    with pytest.raises(AaestroError) as exc_info:
        await runtime.cancel(node(), "t-1")

    assert exc_info.value.code == "NF_001"
    assert client.calls == ["t-1"]


async def test_cancel_after_node_timeout_goes_to_the_replica_that_received_the_task():
    """timeout 이 invoke 를 끊은 뒤에도 취소는 그 태스크를 받은 레플리카로 간다 (#747)."""
    first, second = CancellableClient(), CancellableClient()
    runtime = ControlNodeRuntime(clients=RoundRobinClients([first, second]))
    call = asyncio.create_task(
        runtime.invoke(node(), make_task(task_id="t-1", run_id="run-1", node_id="planner"))
    )
    await reached(first.started, call)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(call, timeout=0)
    await runtime.cancel(node(), "t-1")

    assert (first.cancels, second.cancels) == (["t-1"], [])
    assert runtime.inflight == {}


async def test_cancel_does_not_route_again_or_depend_on_the_replica_staying_ready():
    """cancel 이 clients 를 다시 읽으면 커서가 밀리고, 준비를 잃은 레플리카의 취소를 건너뛴다."""
    first, second = CancellableClient(), CancellableClient()
    clients = RoundRobinClients([first, second])
    runtime = ControlNodeRuntime(clients=clients)
    call = asyncio.create_task(
        runtime.invoke(node(), make_task(task_id="t-1", run_id="run-1", node_id="planner"))
    )
    await reached(first.started, call)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(call, timeout=0)
    clients.unready.add(0)
    turn = clients.turn

    await runtime.cancel(node(), "t-1")

    assert first.cancels == ["t-1"]
    assert clients.turn == turn


async def test_abandoned_records_are_capped_in_the_order_they_were_abandoned():
    """상한은 끊긴 순서를 따르고 (시작 순서 아님), run 을 넘으며, 진행 중 기록은 건드리지 않는다."""
    client = CancellableClient()
    runtime = ControlNodeRuntime(clients={"planner": client}, max_abandoned=1)

    def start(run_id, task_id):
        return asyncio.create_task(
            runtime.invoke(node(), make_task(task_id=task_id, run_id=run_id, node_id="planner"))
        )

    live = start("A", "live")
    leaked, fresh = start("B", "leak"), start("A", "fresh")
    await asyncio.sleep(0)
    # 시작은 A 가 먼저지만 끊긴 순서는 leak → fresh 다
    leaked.cancel()
    await asyncio.gather(leaked, return_exceptions=True)
    fresh.cancel()
    await asyncio.gather(fresh, return_exceptions=True)

    assert sorted(runtime.inflight["A"]) == ["fresh", "live"]
    assert "B" not in runtime.inflight
    with pytest.raises(AaestroError) as exc_info:
        await runtime.cancel(node(), "leak")
    assert exc_info.value.code == "NF_001"
    await runtime.cancel(node(), "fresh")
    assert client.cancels == ["fresh"]
    live.cancel()
    await asyncio.gather(live, return_exceptions=True)


async def test_cancel_of_a_subgraph_node_is_a_no_op():
    """subgraph 노드는 취소할 태스크가 없다."""
    client = FakeControlClient()

    await ControlNodeRuntime(clients={"planner": client}).cancel(subgraph_node(), "t-1")

    assert client.calls == []


async def test_cancel_without_a_record_is_nf_001_even_if_the_container_is_gone():
    client = FakeControlClient()

    with pytest.raises(AaestroError) as exc_info:
        await ControlNodeRuntime(clients={"planner": client}).cancel(
            node(agent="agents/gone@0.1.0"), "t-1"
        )

    assert exc_info.value.code == "NF_001"
    assert client.calls == []


# --- steer (#364) --------------------------------------------------------------


class Running:
    """진행 중인 노드 태스크 하나 — 테스트가 끝내 줄 때까지 붙잡힌다."""

    def __init__(self, runtime, client, node_id: str, task_id: str, run_id: str = "run-1") -> None:
        self.client = client
        self._call = asyncio.create_task(
            runtime.invoke(
                node(node_id, f"agents/{node_id}@0.1.0"),
                make_task(task_id=task_id, run_id=run_id, node_id=node_id),
            )
        )

    async def finish(self):
        self.client.release.set()
        return await self._call


async def start(runtime, node_id: str, task_id: str, run_id: str = "run-1") -> Running:
    client = runtime.clients[node_id]
    running = Running(runtime, client, node_id, task_id, run_id)
    await reached(client.started, running._call)
    return running


async def test_steer_without_a_node_goes_to_the_one_running_now():
    runtime = ControlNodeRuntime(clients={"planner": RunningClient(), "writer": RunningClient()})
    running = await start(runtime, "planner", "t-1")

    receipt = await runtime.steer("run-1", "look at 2024", by="alice")
    await running.finish()

    assert runtime.clients["planner"].steers == [("t-1", "look at 2024", "alice")]
    assert runtime.clients["writer"].steers == []
    assert (receipt.node_id, receipt.task_id, receipt.agent, receipt.supported) == (
        "planner",
        "t-1",
        "planner",
        True,
    )


async def test_steer_reaches_the_replica_that_took_the_task():
    """이름으로 다시 라우팅하면 round-robin 이 다른 레플리카를 고른다."""
    replicas = [RunningClient(), RunningClient()]

    class RoundRobin(dict):
        def get(self, _name, _default=None):
            replicas.append(replicas.pop(0))
            return replicas[-1]

    took_the_task, other = replicas
    runtime = ControlNodeRuntime(clients=RoundRobin())
    call = asyncio.create_task(runtime.invoke(node(), make_task(task_id="t-1", run_id="run-1")))
    await reached(took_the_task.started, call)

    await runtime.steer("run-1", "go", by="alice")
    took_the_task.release.set()
    await call

    assert took_the_task.steers == [("t-1", "go", "alice")]
    assert other.steers == []


async def test_steer_with_several_nodes_running_needs_a_name():
    """아무 노드나 고르면 엉뚱한 에이전트의 방향이 바뀐다."""
    runtime = ControlNodeRuntime(clients={"planner": RunningClient(), "writer": RunningClient()})
    planner = await start(runtime, "planner", "t-1")
    writer = await start(runtime, "writer", "t-2")

    with pytest.raises(AaestroError) as exc_info:
        await runtime.steer("run-1", "go", by="alice")
    await runtime.steer("run-1", "go", by="alice", node="writer")
    await planner.finish()
    await writer.finish()

    assert exc_info.value.code == "VAL_002"
    assert "name the node" in exc_info.value.message
    assert exc_info.value.details["running"] == ["planner", "writer"]
    assert runtime.clients["planner"].steers == []
    assert runtime.clients["writer"].steers == [("t-2", "go", "alice")]


async def test_a_node_with_several_tasks_is_not_told_to_name_the_node():
    """노드를 지목했는데 "노드를 지목하라" 고 답하면 풀 수 없는 안내다."""
    client = RunningClient()
    runtime = ControlNodeRuntime(clients={"planner": client})
    first = Running(runtime, client, "planner", "t-1")
    second = Running(runtime, client, "planner", "t-2")
    await reached(client.started, first._call)
    await asyncio.sleep(0)

    with pytest.raises(AaestroError) as named:
        await runtime.steer("run-1", "go", by="alice", node="planner")
    with pytest.raises(AaestroError) as unnamed:
        await runtime.steer("run-1", "go", by="alice")
    await first.finish()
    await second.finish()

    for refused in (named, unnamed):
        assert refused.value.code == "VAL_002"
        assert "name the node" not in refused.value.message
        assert refused.value.details["task_ids"] == ["t-1", "t-2"]
    assert client.steers == []


async def test_the_forwarding_log_carries_the_length_not_the_text():
    runtime = ControlNodeRuntime(clients={"planner": RunningClient()})
    running = await start(runtime, "planner", "t-1")

    with structlog.testing.capture_logs() as logs:
        await runtime.steer("run-1", "SECRET-STEER-BODY", by="alice")
    await running.finish()

    forwarded = next(entry for entry in logs if entry["event"] == "steer forwarded to agent")
    assert "SECRET-STEER-BODY" not in str(logs)
    assert (forwarded["text_chars"], forwarded["steered_by"]) == (len("SECRET-STEER-BODY"), "alice")
    assert (forwarded["agent"], forwarded["run_id"], forwarded["task_id"]) == (
        "planner",
        "run-1",
        "t-1",
    )


async def test_steer_does_not_cross_runs():
    runtime = ControlNodeRuntime(clients={"planner": RunningClient()})
    running = await start(runtime, "planner", "t-1", run_id="run-1")

    with pytest.raises(AaestroError) as exc_info:
        await runtime.steer("run-2", "go", by="alice")
    await running.finish()

    assert exc_info.value.code == "NF_001"
    assert runtime.clients["planner"].steers == []


async def test_steer_for_a_node_that_is_not_running_is_not_found():
    runtime = ControlNodeRuntime(clients={"planner": RunningClient(), "writer": RunningClient()})
    running = await start(runtime, "planner", "t-1")

    with pytest.raises(AaestroError) as exc_info:
        await runtime.steer("run-1", "go", by="alice", node="writer")
    await running.finish()

    assert exc_info.value.code == "NF_001"
    # 지목한 노드 이름은 호출자 문자열이다 — 에러가 되돌리지 않는다
    assert exc_info.value.details == {}
    assert "writer" not in str(exc_info.value)


async def test_steer_after_the_node_finished_is_not_found():
    runtime = ControlNodeRuntime(clients={"planner": RunningClient()})
    running = await start(runtime, "planner", "t-1")
    await running.finish()

    with pytest.raises(AaestroError) as exc_info:
        await runtime.steer("run-1", "go", by="alice")

    assert exc_info.value.code == "NF_001"


async def test_inflight_tracking_is_cleared_even_when_the_node_fails():
    """항목이 남으면 끝난 태스크로 steer 가 가고, run 수만큼 표가 자란다."""
    client = RunningClient()
    client.failure = AaestroError(category=ErrorCategory.RUNTIME, code="RT_002", message="down")
    runtime = ControlNodeRuntime(clients={"planner": client})
    running = await start(runtime, "planner", "t-1")
    assert list(runtime.inflight) == ["run-1"]

    with pytest.raises(AaestroError):
        await running.finish()

    assert runtime.inflight == {}


async def test_steer_reports_an_unsupported_executor_in_the_receipt():
    runtime = ControlNodeRuntime(clients={"planner": RunningClient(supported=False)})
    running = await start(runtime, "planner", "t-1")

    receipt = await runtime.steer("run-1", "go", by="alice")
    await running.finish()

    assert receipt.supported is False
