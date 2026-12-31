"""Compaction in the running-task view — ``GET /v1/tasks`` (#1237).

진행 중 태스크 표가 대화 컴팩션의 횟수와 마지막 기록을 수치로만 싣는지 본다. 모델 호출 하나를
문으로 세워 두고 그 사이에 표를 읽는다.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from aaestro.agentd.server import AgentRuntime, create_app
from tests.fixtures.builders import make_task
from tests.fixtures.fake_model import text
from tests.unit.agentd.test_compaction import (
    Chained,
    Rig,
    chars,
    five_rounds,
    overflow,
    rounds_then,
    summary_rig,
    tool_round,
)

AUTH = {"authorization": "Bearer agent-token"}
SUMMARY_TEXT = "SUMMARY-BODY-must-not-leak"


def hold_before_call(model: Any, calls: int) -> tuple[asyncio.Event, asyncio.Event]:
    """``calls`` 번 호출이 끝난 뒤의 다음 호출을 문 앞에 세운다."""
    reached, gate = asyncio.Event(), asyncio.Event()
    inner = model.run

    async def run(system: str, messages: Any, tools: Any) -> Any:
        if len(model.requests) == calls:
            reached.set()
            await gate.wait()
        return await inner(system, messages, tools)

    model.run = run
    return reached, gate


async def listed_while_held(executor: Any, model: Any, calls: int) -> dict[str, Any]:
    """그래프 노드 태스크 (node_id 있음) 를 돌리다 문 앞에서 ``GET /v1/tasks`` 의 한 줄을 읽는다."""
    reached, gate = hold_before_call(model, calls)
    app = create_app(AgentRuntime(agent="researcher", executor=executor), token="agent-token")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://agent", headers=AUTH
    ) as http:
        body = make_task(node_id="writer").model_dump(mode="json")
        running = asyncio.create_task(http.post("/v1/invoke", json=body))
        await reached.wait()
        response = await http.get("/v1/tasks")
        gate.set()
        await running
    [entry] = response.json()["tasks"]
    assert SUMMARY_TEXT not in response.text
    return entry


async def test_a_threshold_clear_shows_in_the_task_view():
    rig = Rig(five_rounds(), window=20_000, results={n: chars(4_000) for n in "abcde"})

    entry = await listed_while_held(rig.executor, rig.model, 5)

    assert entry["node_id"] == "writer"
    assert entry["compactions"] == 1
    last = entry["last_compaction"]
    assert (last["stage"], last["trigger"], last["turn"]) == ("clear", "threshold", 5)
    assert 0 < last["tokens_after"] < last["tokens_before"]
    assert set(last) == {"stage", "trigger", "turn", "tokens_before", "tokens_after"}


async def test_an_overflow_recovery_shows_in_the_task_view():
    rig = Chained(rounds_then(overflow(), text(SUMMARY_TEXT), text("done")))

    entry = await listed_while_held(rig.executor, rig.fakes["primary"], 6)

    assert entry["compactions"] == 2  # clear + summarize
    assert entry["last_compaction"]["stage"] == "summarize"
    assert entry["last_compaction"]["trigger"] == "overflow"


async def test_a_failed_stage_is_not_counted():
    rig = summary_rig(text(""))

    entry = await listed_while_held(rig.executor, rig.model, 5)

    assert entry["compactions"] == 0
    assert entry["last_compaction"] is None


async def test_a_completed_summary_text_stays_out_of_the_view():
    rounds = [tool_round(n, content=chars(3_000)) for n in "abcd"]
    rig = Rig([*rounds, text(SUMMARY_TEXT), text("done")], window=10_000)

    entry = await listed_while_held(rig.executor, rig.model, 5)

    assert entry["compactions"] == 1
    assert entry["last_compaction"]["stage"] == "summarize"


async def test_a_peer_task_keeps_its_own_compaction_under_the_caller_key():
    rig = Rig(five_rounds(), window=20_000, results={n: chars(4_000) for n in "abcde"})
    reached, gate = hold_before_call(rig.model, 5)
    peer = make_task(caller="peer-a")
    running = asyncio.create_task(rig.executor.execute(peer))
    await reached.wait()

    own = rig.executor.progress(peer.key)
    control = rig.executor.progress(make_task().key)
    gate.set()
    await running

    assert own is not None and own.compactions == 1
    assert own.last_compaction is not None and own.last_compaction.stage == "clear"
    assert control is None
