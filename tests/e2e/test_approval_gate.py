"""승인 게이트 — 실제 컨테이너 · Postgres checkpointer 위에서 control plane 재시작을 넘는다 (#1001).

대기 → 재시작 → 게이트 조회 → approve → 게이트 노드부터 재개 → 완료 흐름을 증명한다.
재시작은 같은 run 저장소 파일과 같은 Postgres 를 여는 새 객체 · 새 앱이다.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from aaestro.core.topology import GraphTopology
from aaestro.orchestrator.checkpoint import open_checkpointer
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.run import RunManager
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import SqliteRunStore
from aaestro.orchestrator.submit import RunSubmitter
from aaestro.runtime.control import ControlClient
from aaestro.runtime.nodes import ControlNodeRuntime
from tests.e2e.test_service_restart import CHECKPOINT_URL
from tests.e2e.test_stack import (
    COMPOSE_FILE,
    agent_token,
    compose_up,
    docker,
    requires_docker,
    wait_healthy,
)
from tests.fixtures.keys import PLANNER, RESEARCHER, WRITER
from tests.unit.orchestrator.test_approval_gate import FakeCatalog, FakeDeployments

pytestmark = pytest.mark.e2e

AGENT_PORTS = {PLANNER: 18082, RESEARCHER: 18083, WRITER: 18084}
DEADLINE_S = 60.0


def gated_topology() -> GraphTopology:
    """planner → researcher (승인 대기) → writer — 저장소의 `graphs/` 는 건드리지 않는다."""
    return GraphTopology.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Graph",
            "metadata": {"name": "gated-e2e", "version": "1.0.0"},
            "spec": {
                "mode": "mission",
                "goal": "승인 게이트를 실 스택에서 증명한다",
                "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
                "nodes": [
                    {
                        "id": "planner",
                        "agent": f"agents/{PLANNER}@0.4.0",
                        "input_map": {"query": "state.query"},
                        "output_map": {"plan": "output.plan"},
                    },
                    {
                        "id": "researcher",
                        "agent": f"agents/{RESEARCHER}@0.4.0",
                        "approval": "before",
                        "input_map": {"plan": "state.plan"},
                        "output_map": {"findings": "output.findings"},
                    },
                    {
                        "id": "writer",
                        "agent": f"agents/{WRITER}@0.4.1",
                        "input_map": {"findings": "state.findings"},
                        "output_map": {"report": "output.report"},
                    },
                ],
                "edges": [
                    {"from": "START", "to": "planner"},
                    {"from": "planner", "to": "researcher"},
                    {"from": "researcher", "to": "writer"},
                    {"from": "writer", "to": "END"},
                ],
            },
        }
    )


class Recording:
    """실제 컨테이너로 보내되 노드 호출을 기록한다 — 재시작 전 · 후를 따로 둔다."""

    def __init__(self, live: ControlNodeRuntime) -> None:
        self.live = live
        self.nodes: list[str] = []

    async def invoke(self, node: Any, task: Any) -> Any:
        self.nodes.append(node.id)
        return await self.live.invoke(node, task)


@pytest.fixture(scope="module")
def gate_stack() -> Iterator[dict[str, int]]:
    compose_up()
    try:
        for port in AGENT_PORTS.values():
            assert wait_healthy(f"http://127.0.0.1:{port}"), f"agent on {port} never became healthy"
        yield AGENT_PORTS
    finally:
        docker("compose", "-f", str(COMPOSE_FILE), "down", "-v", check=False)


@pytest.fixture
async def control_plane(gate_stack: dict[str, int], tmp_path):
    """control plane 하나를 만드는 팩토리 — 호출마다 새 객체 · 새 앱 (= 재시작)."""
    store_path = str(tmp_path / "runs.db")
    clients: list[ControlClient] = []

    async with contextlib.AsyncExitStack() as stack:

        async def spawn() -> tuple[RunService, Recording, httpx.AsyncClient]:
            live = {
                name: ControlClient(f"http://127.0.0.1:{port}", agent=name, token=agent_token(name))
                for name, port in gate_stack.items()
            }
            clients.extend(live.values())
            saver = await stack.enter_async_context(
                open_checkpointer("postgres", url=CHECKPOINT_URL)
            )
            recording = Recording(ControlNodeRuntime(clients=live))
            store = SqliteRunStore(path=store_path)
            topology = gated_topology()
            runs = RunService(
                catalog=FakeCatalog(topology),
                deployments=FakeDeployments(topology.metadata.name),
                submitter=RunSubmitter(
                    runtime=recording,  # type: ignore[arg-type]
                    manager=RunManager(store=store),
                    checkpointer=saver,
                ),
                store=store,
                checkpointer=saver,
            )
            http = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=create_app(store, runs=runs)),
                    base_url="http://cp",
                )
            )
            return runs, recording, http

        try:
            yield spawn
        finally:
            for client in clients:
                await client.aclose()


async def settle(runs: RunService) -> None:
    while runs.drivers:
        await asyncio.gather(*list(runs.drivers.values()))


async def wait_status(runs: RunService, run_id: str, status: str) -> None:
    deadline = asyncio.get_running_loop().time() + DEADLINE_S
    while runs.store.get(run_id).status != status:
        assert asyncio.get_running_loop().time() < deadline, runs.store.get(run_id).status
        await asyncio.sleep(0.5)


@requires_docker
async def test_the_gate_survives_a_restart_and_resumes_from_the_gated_node(control_plane):
    # 매번 새 id — Postgres 에 남은 지난 실행의 thread 를 이어받지 않게
    first, first_calls, _ = await control_plane()
    record = await first.submit("dep-1", {"query": f"q-{uuid.uuid4().hex[:8]}"})
    run_id = record.run_id
    await settle(first)

    # 1. 게이트 노드 앞에서 대기 — researcher 는 호출되지 않았다
    assert first.store.get(run_id).status == "waiting_human"
    assert first_calls.nodes == ["planner"]

    # 2. 재시작 — 같은 저장소 파일 · 같은 Postgres 를 여는 새 객체 · 새 앱
    second, second_calls, http = await control_plane()

    # 3. 재시작 뒤의 게이트 조회 → approve
    gate = (await http.get(f"/v1/runs/{run_id}/gate")).json()
    assert gate["node_id"] == "researcher" and gate["kind"] == "before"
    assert "findings" not in gate["state"]
    response = await http.post(
        f"/v1/runs/{run_id}/decisions",
        json={"gate_id": gate["gate_id"], "verdict": "approve", "by": "alice"},
    )
    assert response.status_code == 202, response.text

    # 4. 게이트 노드부터 재개해 완료 — 앞 노드는 다시 돌지 않는다
    await wait_status(second, run_id, "completed")
    await settle(second)
    view = (await http.get(f"/v1/runs/{run_id}")).json()
    assert view["status"] == "completed" and view["pending"] is None
    assert second_calls.nodes == ["researcher", "writer"]
    assert first_calls.nodes == ["planner"]
