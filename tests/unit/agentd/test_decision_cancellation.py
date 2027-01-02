"""A cancelled or expired task ends as such in every decision use (#1316).

결정 provider 가 취소를 다른 예외로 가리거나 삼켜도 쓰임은 그것을 unavailable 로 읽지 않는다 —
원래 경로로 가면 끊긴 태스크가 모델을 부르고 게이트된 도구를 실행한다.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field

import pytest

from aaestro.core.agent import DecisionAsk
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.decision.uses import DecisionUses
from tests.fixtures.builders import make_task
from tests.fixtures.fake_decision import FakeDecisionModel
from tests.fixtures.fake_model import FakeModel, FakeTools, calls, text
from tests.unit.agentd import test_decision_deadline as node
from tests.unit.agentd import test_decision_uses_wiring as wiring
from tests.unit.agentd import test_tool_gate_wiring as gating


class Interrupted(FakeDecisionModel):
    """끊기면 취소를 가리거나 (``error``) 삼키고 확신 있는 답을 돌려준다."""

    def __init__(self, question: str, error: Exception | None) -> None:
        super().__init__({question: 0.95})
        self.error = error
        self.entered = 0
        self.waiting = asyncio.Event()

    async def decide(self, state, questions):
        self.entered += 1
        self.waiting.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        if self.error is not None:
            raise self.error
        return await super().decide(state, questions)


@dataclass(frozen=True)
class Use:
    question: str
    uses: DecisionUses
    tool: str | None = None
    """결정 전에 모델이 부르는 도구 — 있으면 모델은 이미 한 번 불렸다."""
    runs_tool: bool = False
    recalls: bool = False
    task: dict = field(default_factory=dict)


NODE = Use(
    node.QUESTION,
    node.USES,
    task={
        "node_id": "screen",
        "input": {"plan": "p"},
        "decision": DecisionAsk(question=node.QUESTION),
    },
)
USES = {
    "recall-filter": Use(wiring.RELEVANT, wiring.FILTER_ONLY, recalls=True),
    "memory-screen": Use(
        wiring.SCREEN, DecisionUses(memory_screen=wiring.USES.memory_screen), recalls=True
    ),
    "input-screen": Use(
        wiring.SCREEN,
        DecisionUses(input_screen=wiring.USES.input_screen),
        tool=wiring.TOOL,
        runs_tool=True,
    ),
    "tool-gate": Use(gating.FITS, gating.gate(), tool=gating.GATED),
    "node": NODE,
}

every_use = pytest.mark.parametrize("use", USES.values(), ids=USES)
reactions = pytest.mark.parametrize(
    "error",
    [
        RuntimeError("cleanup failed"),
        AaestroError(ErrorCategory.DECISION, "DEC_001", "connection lost", retryable=True),
        None,
    ],
    ids=["masks", "masks-retryable", "swallows"],
)
both_paths = pytest.mark.parametrize("streaming", [False, True], ids=["execute", "stream"])


class Scene:
    def __init__(self, use: Use, error: Exception | None, monkeypatch) -> None:
        self.use = use
        self.provider = Interrupted(use.question, error)
        self.client = wiring.client_of(self.provider)
        self.model = FakeModel([*([calls(use.tool)] if use.tool else []), text("done")])
        self.tools = FakeTools()
        self.executor = wiring.run(
            self.model,
            recall=wiring.memory_recall(monkeypatch) if use.recalls else None,
            decision=self.client,
            uses=use.uses,
            tools=self.tools,
        )

    async def run(self, *, streaming: bool, **config):
        """(출력, 에러) — execute 와 stream 을 같은 모양으로 본다."""
        task = make_task(**self.use.task, config=config)
        if not streaming:
            result = await self.executor.execute(task)
            return result.output, result.error
        last = [event async for event in self.executor.stream(task)][-1]
        return getattr(last, "output", None), getattr(last, "error", None)

    def assert_stopped_at_the_decision(self) -> None:
        """끊긴 뒤에는 결정을 다시 묻지도, 모델 · 도구로 나아가지도 않는다."""
        assert self.provider.entered == 1
        assert len(self.model.requests) == (1 if self.use.tool else 0)
        assert self.tools.started == ([self.use.tool] if self.use.runs_tool else [])
        assert self.client.breaker._failures == 0


@both_paths
@reactions
@every_use
async def test_cancelling_during_a_decision_cancels_the_task(use, error, streaming, monkeypatch):
    scene = Scene(use, error, monkeypatch)
    running = asyncio.create_task(scene.run(streaming=streaming))
    await asyncio.wait_for(scene.provider.waiting.wait(), 5)

    running.cancel()
    await asyncio.wait({running}, timeout=2)

    assert running.cancelled()
    scene.assert_stopped_at_the_decision()


@both_paths
@reactions
@every_use
async def test_the_task_deadline_during_a_decision_ends_the_task(
    use, error, streaming, monkeypatch
):
    scene = Scene(use, error, monkeypatch)

    running = asyncio.create_task(
        scene.run(streaming=streaming, timeout_s=node.CALL_DEADLINE.timeout_s)
    )
    await asyncio.wait_for(scene.provider.waiting.wait(), 5)
    # 결정 호출 도중에만 마감이 지난다 — 짧은 실제 마감은 부하에서 호출 전에 지날 수 있다
    with node.clock_ahead(node.CALL_JUMP_S):
        output, failure = await asyncio.wait_for(running, 5)

    if use is NODE:
        assert (output, failure) == (node.UNCERTAIN, None)
    else:
        assert failure.code == ErrorCode.TO_001
    scene.assert_stopped_at_the_decision()
