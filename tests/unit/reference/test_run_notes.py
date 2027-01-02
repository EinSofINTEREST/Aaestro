"""Tests for the shipped run-notes skillset (#884).

복사본이 아니라 배포되는 파일 자체를 읽는다.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aaestro.core.skill import SkillContext
from aaestro.modules.registry import ModuleRegistry
from aaestro.modules.skillset import SkillsetLoader

REPO_ROOT = Path(__file__).resolve().parents[3]
REF = "skillsets/run-notes@0.1.0"


class FakeMemory:
    """append 호출을 기록하고 정해 둔 결과를 내는 TaskMemory 대역."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def append(self, space: str, **kwargs: Any) -> Any:
        self.calls.append((space, kwargs))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(entry_id="entry-1")


def context(memory: FakeMemory | None) -> SkillContext:
    return SkillContext(
        agent="researcher", task_id="t", run_id="r", memory_run_id="r", memory=memory
    )


@pytest.fixture(scope="module")
def remember():
    skillset = SkillsetLoader(ModuleRegistry.under(REPO_ROOT)).load(REF)
    return skillset.get("remember")


def test_tool_schema_snapshot(remember):
    """모델이 보는 계약 고정 — 바뀌면 의도한 변경인지 확인한다."""
    assert remember.spec.model_dump() == {
        "name": "remember",
        "description": "이 run 의 run space 에 메모 하나를 기록",
        "parameters": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "기록할 메모"},
                "space": {
                    "type": "string",
                    "description": "run space 참조",
                    "default": "run::scratch",
                },
            },
            "required": ["note"],
        },
    }


async def test_remember_appends_the_note_and_returns_the_entry_id(remember):
    memory = FakeMemory()

    result = await remember.fn(context(memory), note="glacier")

    assert result == "entry-1"
    assert memory.calls == [("run::scratch", {"kind": "observation", "content": "glacier"})]


async def test_remember_without_memory_access_raises(remember):
    # 조용히 건너뛰면 모델이 기록됐다고 오해한다
    with pytest.raises(RuntimeError, match="memory access"):
        await remember.fn(context(None), note="glacier")


async def test_remember_does_not_swallow_an_append_failure(remember):
    failure = ValueError("refused")

    with pytest.raises(ValueError) as raised:
        await remember.fn(context(FakeMemory(error=failure)), note="glacier")

    assert raised.value is failure
