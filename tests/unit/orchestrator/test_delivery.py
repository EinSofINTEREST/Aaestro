"""Node input delivery under ``input_budget`` (#372) — substitution, not just rejection.

예산을 넘긴 입력은 노드 호출 직전에 치환 객체로 갈아 끼운다. 배선 (제출 경로 → 빌더) 은
빌더만 부르는 시험으로 잡히지 않아 ``RunSubmitter`` 를 거치는 시험을 따로 둔다.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver

from aaestro.artifacts.delivery import delivered_root
from aaestro.artifacts.scope import DELIVERED_SCOPE
from aaestro.core.agent import is_delivered_value
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.memory.recall import estimate_tokens
from aaestro.orchestrator.builder import build_graph
from aaestro.orchestrator.state import DeliveryTarget, deliver_inputs
from aaestro.orchestrator.state_artifacts import delivered_key
from aaestro.orchestrator.submit import RunSubmitter
from tests.fixtures.fake_runtime import FakeRuntime
from tests.fixtures.keys import RESEARCH_PIPELINE
from tests.fixtures.topologies import make_mission, make_service

BIG = "x" * 4000  # 1000 토큰


def budget_topology(*, retry: int = 0, **budget: Any):
    return make_mission(
        nodes=[
            {
                "id": "planner",
                "agent": "agents/planner@0.1.0",
                "input_map": {"query": "state.query"},
                "output_map": {"plan": "output.plan"},
                "input_budget": budget,
                "retry": retry,
            },
            {
                "id": "researcher",
                "agent": "agents/researcher@0.1.0",
                "input_map": {"plan": "state.plan"},
                "output_map": {"findings": "output.findings"},
            },
        ]
    )


def runtime() -> FakeRuntime:
    return (
        FakeRuntime()
        .script("planner", output={"plan": "P"})
        .script("researcher", output={"findings": []})
    )


def target(root, dep: str | None = "dep-1") -> DeliveryTarget:
    return DeliveryTarget(root, lambda run_id: dep)


def original_path(root, *, run_id="run-1", dep="dep-1", agent="planner", data=BIG):
    key = delivered_key(RESEARCH_PIPELINE, run_id, "planner", data.encode())
    return delivered_root(root.resolve(), dep, agent) / DELIVERED_SCOPE / key


async def test_reference_replaces_the_value_and_keeps_the_original(tmp_path):
    rt = runtime()
    topology = budget_topology(tokens=100, overflow="reference")

    await build_graph(topology, rt, delivery=target(tmp_path)).ainvoke(
        {"query": BIG, "_run_id": "run-1"}
    )

    sent = rt.tasks[0].input["query"]
    assert is_delivered_value(sent)
    assert set(sent) == {"summary", "artifact_ref", "tokens"}
    assert sent["tokens"] == 1000
    assert sent["summary"] == BIG[:200]
    assert original_path(tmp_path).read_text() == BIG
    assert estimate_tokens(rt.tasks[0].input["query"]) < estimate_tokens(BIG)


async def test_truncate_replaces_the_value_and_writes_nothing(tmp_path):
    rt = runtime()
    topology = budget_topology(tokens=100, overflow="truncate")

    await build_graph(topology, rt).ainvoke({"query": BIG, "_run_id": "run-1"})

    assert set(rt.tasks[0].input["query"]) == {"summary", "tokens"}
    assert list(tmp_path.iterdir()) == []


async def test_input_within_budget_is_byte_identical(tmp_path):
    rt = runtime()

    await build_graph(
        budget_topology(tokens=1000, overflow="reference"), rt, delivery=target(tmp_path)
    ).ainvoke({"query": BIG, "_run_id": "run-1"})

    assert rt.tasks[0].input == {"query": BIG}


async def test_the_same_input_yields_the_same_substitute(tmp_path):
    first, second = runtime(), runtime()
    topology = budget_topology(tokens=100, overflow="reference")

    for rt in (first, second):
        await build_graph(topology, rt, delivery=target(tmp_path)).ainvoke(
            {"query": BIG, "_run_id": "run-1"}
        )

    assert first.tasks[0].input == second.tasks[0].input


async def test_a_retried_node_delivers_once(tmp_path, monkeypatch):
    import aaestro.orchestrator.builder as builder_module

    calls = 0
    real = builder_module.deliver_inputs

    async def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await real(*args, **kwargs)

    monkeypatch.setattr(builder_module, "deliver_inputs", counting)
    rt = (
        FlakyRuntime()
        .script("planner", output={"plan": "P"})
        .script("researcher", output={"findings": []})
    )

    await build_graph(
        budget_topology(retry=1, tokens=100, overflow="reference"),
        rt,
        delivery=target(tmp_path),
        retry_sleep=_no_sleep,
    ).ainvoke({"query": BIG, "_run_id": "run-1"})

    planner_tasks = [t for t in rt.tasks if t.node_id == "planner"]
    assert len(planner_tasks) == 2  # 첫 시도 실패 → 재시도
    assert calls == 2  # planner 1 회 + researcher 1 회 — 재시도는 치환을 다시 하지 않는다
    assert planner_tasks[0].input == planner_tasks[1].input


class FlakyRuntime(FakeRuntime):
    """planner 의 첫 호출은 재시도할 수 있는 오류로 끝난다 (runtime 호출이 던진다)."""

    async def invoke(self, node, task):
        result = await super().invoke(node, task)
        if node.id == "planner" and len([t for t in self.tasks if t.node_id == "planner"]) == 1:
            raise AaestroError(
                category=ErrorCategory.NETWORK,
                code=ErrorCode.NET_002,
                message="connection timed out",
                retryable=True,
            )
        return result


async def _no_sleep(_: float) -> None:
    return None


async def test_substitution_goes_largest_first_until_it_fits(tmp_path):
    topology = budget_topology(tokens=200, overflow="truncate")
    node = topology.spec.nodes[0]
    values = {"a": "a" * 4000, "b": "b" * 80, "c": "c" * 40}  # 1000 + 20 + 10 토큰

    out = await deliver_inputs(node, values, graph="g", run_id="r", delivery=None)

    assert is_delivered_value(out["a"]) and out["a"]["tokens"] == 1000
    assert out["b"] == values["b"] and out["c"] == values["c"]


async def test_a_relative_root_is_made_absolute_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rt = runtime()
    delivery = target(Path("rel-root"))
    monkeypatch.chdir("/")  # 쓰는 때의 cwd 가 달라도 마운트 원본과 같은 경로여야 한다

    await build_graph(
        budget_topology(tokens=100, overflow="reference"), rt, delivery=delivery
    ).ainvoke({"query": BIG, "_run_id": "run-1"})

    assert (tmp_path / "rel-root").is_dir()
    assert original_path(tmp_path / "rel-root").read_text() == BIG


@pytest.mark.parametrize("delivery", [None, "no-deployment"])
async def test_reference_without_a_destination_fails_graph_001(tmp_path, delivery):
    rt = runtime()
    wired = None if delivery is None else target(tmp_path, dep=None)

    with pytest.raises(AaestroError) as exc_info:
        await build_graph(
            budget_topology(tokens=100, overflow="reference"), rt, delivery=wired
        ).ainvoke({"query": BIG, "_run_id": "run-1"})

    assert exc_info.value.code == ErrorCode.GRAPH_001
    assert BIG not in repr(exc_info.value.details)
    assert rt.invoked == []


async def test_a_submitted_run_substitutes_through_the_real_wiring(tmp_path):
    """제출 경로가 delivery 를 빌더까지 넘기는지 — 빌더만 부르는 시험은 이 배선을 못 본다."""
    rt = runtime()
    submitter = RunSubmitter(runtime=rt, checkpointer=MemorySaver(), delivery=target(tmp_path))

    result = await submitter.submit(
        budget_topology(tokens=100, overflow="reference"), {"query": BIG}, run_id="run-1"
    )

    assert result.status.value == "completed"
    assert is_delivered_value(rt.tasks[0].input["query"])
    assert original_path(tmp_path).read_text() == BIG


async def test_a_service_run_substitutes_through_the_service_wiring(tmp_path):
    """service 는 `_drive` 가 아니라 start_service 의 runner 를 거친다 — 그 배선을 따로 본다."""
    topology = make_service(
        nodes=[
            {
                "id": "watcher",
                "agent": "agents/feed-watcher@0.1.0",
                "input_map": {"feeds": "state.feeds"},
                "input_budget": {"tokens": 100, "overflow": "reference"},
            }
        ],
        edges=[{"from": "START", "to": "watcher"}, {"from": "watcher", "to": "END"}],
    )
    rt = FakeRuntime().script("feed-watcher", output={})
    submitter = RunSubmitter(runtime=rt, checkpointer=MemorySaver(), delivery=target(tmp_path))

    async def no_sleep(_: float) -> None:
        return None

    handle = await submitter.start_service(
        topology, {"feeds": [BIG]}, run_id="svc-1", max_iterations=1, sleep=no_sleep
    )
    await asyncio.wait_for(submitter.services[handle.run_id], timeout=10)

    assert is_delivered_value(rt.tasks[0].input["feeds"])


async def test_reference_within_budget_still_needs_a_destination_and_writes_nothing(tmp_path):
    node = budget_topology(tokens=100, overflow="reference").spec.nodes[0]

    with pytest.raises(AaestroError) as exc_info:
        await deliver_inputs(node, {"query": "short"}, graph="g", run_id="r", delivery=None)
    assert exc_info.value.code == ErrorCode.GRAPH_001

    out = await deliver_inputs(
        node, {"query": "short"}, graph="g", run_id="r", delivery=target(tmp_path)
    )
    assert out == {"query": "short"}
    assert list(tmp_path.iterdir()) == []


async def test_a_value_that_substitution_cannot_shrink_leaves_no_original(tmp_path):
    node = budget_topology(tokens=1, overflow="reference").spec.nodes[0]
    values = {"a": "ab", "b": "cd"}

    out = await deliver_inputs(node, values, graph="g", run_id="r", delivery=target(tmp_path))

    assert out == values
    assert list(tmp_path.iterdir()) == []


async def test_a_reference_that_would_not_shrink_the_value_writes_nothing(tmp_path):
    """ref 가 길어 치환이 원문보다 커지는 경계 — 원문 75 토큰, ref 포함 치환은 더 크다."""
    topology = budget_topology(tokens=70, overflow="reference")
    node = topology.spec.nodes[0]
    values = {"query": "x" * 300}

    out = await deliver_inputs(
        node, values, graph=RESEARCH_PIPELINE, run_id="run-1", delivery=target(tmp_path)
    )

    assert out == values
    assert list(tmp_path.iterdir()) == []


async def test_a_submit_without_a_destination_refuses_before_any_node_runs():
    rt = runtime()
    submitter = RunSubmitter(runtime=rt, checkpointer=MemorySaver())

    with pytest.raises(AaestroError) as exc_info:
        await submitter.submit(
            budget_topology(tokens=100, overflow="reference"), {"query": BIG}, run_id="run-1"
        )

    assert exc_info.value.code == ErrorCode.GRAPH_001
    assert rt.invoked == []


REF = f"artifact://{DELIVERED_SCOPE}/a/k"


@pytest.mark.parametrize(
    "lookalike",
    [
        {"summary": "x" * 4000, "tokens": 1000},
        {"summary": "s", "tokens": True},
        {"summary": "s", "tokens": 0},
        {"summary": "s", "artifact_ref": "artifact://other/k", "tokens": 9},
        {"summary": "s", "artifact_ref": f"artifact://{DELIVERED_SCOPE}/../k", "tokens": 9},
        {"summary": "s", "artifact_ref": 5, "tokens": 9},
    ],
)
def test_substitute_lookalikes_are_not_delivered_values(lookalike):
    assert not is_delivered_value(lookalike)


@pytest.mark.parametrize(
    "real",
    [{"summary": "s", "tokens": 9}, {"summary": "s", "artifact_ref": REF, "tokens": 9}],
)
def test_validated_substitutes_are_delivered_values(real):
    assert is_delivered_value(real)


async def test_oversized_lookalike_is_shrunk_by_the_budget():
    rt = runtime()
    value = {"summary": "x" * 4000, "tokens": 1000}

    await build_graph(budget_topology(tokens=100, overflow="truncate"), rt).ainvoke(
        {"query": value, "_run_id": "run-1"}
    )

    assert estimate_tokens(rt.tasks[0].input["query"]) < estimate_tokens(value)


def test_core_ref_prefix_matches_the_delivered_scope():
    from aaestro.core.agent import _DELIVERED_REF_PREFIX

    assert f"artifact://{DELIVERED_SCOPE}/" == _DELIVERED_REF_PREFIX


def test_refs_built_by_delivered_key_are_delivered_values():
    from aaestro.artifacts.store import ArtifactRef, validate_key

    long_name = "n" * 300
    key = delivered_key(long_name, long_name, "a2a." + long_name, b"data")
    ref = str(ArtifactRef(scope=DELIVERED_SCOPE, key=validate_key(key, for_write=True)))

    assert is_delivered_value({"summary": "s", "artifact_ref": ref, "tokens": 1})


@pytest.mark.parametrize(
    "key",
    ["a" * 400000, "/x", "//x", "a//b", "./x", "a/./b", ".tmp-x/k", ".h", "a b", "a\nb", "a/", "é"],
)
def test_refs_the_store_would_refuse_are_not_delivered_values(key):
    ref = f"artifact://{DELIVERED_SCOPE}/{key}"

    assert not is_delivered_value({"summary": "s", "artifact_ref": ref, "tokens": 1})


def test_delivered_value_boundaries():
    assert is_delivered_value({"summary": "x" * 200, "tokens": 1})
    assert not is_delivered_value({"summary": "x" * 201, "tokens": 1})


async def test_a_value_with_an_unpaired_surrogate_is_refused_before_anything_is_written(tmp_path):
    """바꿔 쓴 원문이 저장되면 artifact_read 가 다른 내용을 돌려준다 — 저장 전에 VAL_002."""
    node = budget_topology(tokens=100, overflow="reference").spec.nodes[0]
    values = {"query": "x" * 4000 + "\ud800"}

    with pytest.raises(AaestroError) as raised:
        await deliver_inputs(node, values, graph="g", run_id="r", delivery=target(tmp_path))

    assert raised.value.code == ErrorCode.VAL_002
    assert raised.value.details["kind"] == "not_encodable"
    assert "\ud800" not in str(raised.value.details)
    assert list(tmp_path.iterdir()) == []


async def test_an_unencodable_value_after_a_good_one_leaves_no_orphan_original(tmp_path):
    node = budget_topology(tokens=100, overflow="reference").spec.nodes[0]
    values = {"a": "x" * 8000, "b": "y" * 4000 + "\ud800"}

    with pytest.raises(AaestroError) as raised:
        await deliver_inputs(node, values, graph="g", run_id="r", delivery=target(tmp_path))

    assert raised.value.code == ErrorCode.VAL_002
    assert list(tmp_path.iterdir()) == []
