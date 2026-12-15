"""Skillpacks reach the model through the standard executor (#1025).

시스템 자리 끝에는 이름 · 설명만, 본문은 ``skill_view`` 로 — 실제 조립 경로 (`build_executor`) 와
대역 모델로 모델이 받은 것을 본다. ``binding.system`` 만 보면 배선을 빼도 초록이다.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import structlog
import yaml
from structlog.testing import capture_logs

from aaestro.agentd import __main__ as agentd
from aaestro.agentd.bootstrap import build_tool_registry
from aaestro.agentd.executor import (
    MAX_TOOL_RESULT_CHARS,
    ModelResponse,
    ToolCall,
    ToolTurn,
    _serialize_result,
)
from aaestro.core.agent import ModelUsage
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.manifest import AgentManifest
from aaestro.core.skill import SkillSpec
from aaestro.modules.boundary import FRAMEWORK_INSTRUCTIONS, SKILLS_HEADER
from aaestro.modules.skill_view import MAX_SKILL_BODY_CHARS, SKILL_VIEW_TOOL, SkillDocument
from aaestro.observability.metrics import Metrics
from tests.fixtures.builders import make_task
from tests.fixtures.fake_model import FakeModel, text

SYSTEM = "OPERATOR RULES"
WARNING = "skillpacks declared but not loaded by this executor"
LONG_BODY = "# Steps\n" + "step line\n" * (MAX_TOOL_RESULT_CHARS // 10 + 100)
DIRECT = {"node_id": None, "input": {}}


def view(arguments: dict) -> ModelResponse:
    return ModelResponse(
        tool_calls=(ToolCall(id="c0", name=SKILL_VIEW_TOOL, arguments=arguments),),
        usage=ModelUsage(),
    )


def write_pack(root: Path, name: str, skills: dict[str, str]) -> None:
    base = root / "modules" / "skillpacks" / name / "1.0.0"
    (base / "skills").mkdir(parents=True)
    (base / "skillpack.yaml").write_text(
        f"apiVersion: aaestro/v1\nkind: Skillpack\nmetadata:\n  name: {name}\n  version: 1.0.0\n"
    )
    for skill, body in skills.items():
        (base / "skills" / skill).mkdir()
        (base / "skills" / skill / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: Use {skill} for docs.\n---\n{body}"
        )


def manifest(packs: list[str]) -> AgentManifest:
    return AgentManifest.model_validate(
        {
            "apiVersion": "aaestro/v1",
            "kind": "Agent",
            "metadata": {"name": "solo", "version": "0.1.0"},
            "spec": {
                "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
                "promptset": {"ref": "promptsets/solo@0.1.0"},
                "skillpacks": [{"ref": f"skillpacks/{name}@1.0.0"} for name in packs],
            },
        }
    )


@pytest.fixture
def root(tmp_path: Path, monkeypatch) -> Path:
    promptset = tmp_path / "modules" / "promptsets" / "solo" / "0.1.0"
    promptset.mkdir(parents=True)
    (promptset / "promptset.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "aaestro/v1",
                "kind": "Promptset",
                "metadata": {"name": "solo", "version": "0.1.0"},
                "spec": {
                    "engine": "jinja2",
                    "templates": {"default": {"file": "t.j2"}, "system": {"file": "s.j2"}},
                },
            }
        )
    )
    (promptset / "t.j2").write_text("task\n")
    (promptset / "s.j2").write_text(SYSTEM + "\n")
    write_pack(tmp_path, "docs", {"notes": LONG_BODY, "changelog": "# Changelog\n"})
    monkeypatch.setenv(agentd.ROOT_ENV, str(tmp_path))
    monkeypatch.delenv(agentd.EXECUTOR_ENV, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
    return tmp_path


@pytest.fixture
def scripted(monkeypatch):
    """조립 경로의 모델 팩토리를 대역으로 — 응답 목록을 테스트가 정한다."""
    from aaestro.agentd import bootstrap

    model = FakeModel([text("done")])

    def factory(agent, environ):
        return lambda config: model

    monkeypatch.setattr(bootstrap, "model_factory", factory)
    return model


def tool_names(tools) -> list[str]:
    return [tool.name for tool in tools]


def tool_results(model: FakeModel):
    return [turn for turn in model.requests[-1][1] if isinstance(turn, ToolTurn)]


async def test_system_lists_skills_at_the_end_without_their_bodies(root, scripted):
    executor = await agentd.build_executor(manifest(["docs"]))

    result = await executor.execute(make_task(**DIRECT))

    assert result.status == "completed", result.error
    system, _messages, tools = scripted.requests[0]
    assert system == (
        f"{FRAMEWORK_INSTRUCTIONS}\n\n{SYSTEM}\n\n{SKILLS_HEADER}\n"
        "- changelog: Use changelog for docs.\n- notes: Use notes for docs."
    )
    assert "step line" not in system
    assert SKILL_VIEW_TOOL in tool_names(tools)


async def test_skill_view_returns_the_whole_body_past_the_result_cap(root, scripted):
    scripted._responses = [view({"name": "notes"}), text("done")]
    executor = await agentd.build_executor(manifest(["docs"]))

    result = await executor.execute(make_task(**DIRECT))

    assert result.status == "completed", result.error
    [turn] = tool_results(scripted)
    [outcome] = turn.outcomes
    assert not outcome.is_error
    assert len(LONG_BODY) > MAX_TOOL_RESULT_CHARS
    assert outcome.content == LONG_BODY
    assert "truncated" not in outcome.content


def test_other_tool_cannot_dodge_the_result_cap_with_a_skill_document():
    call = ToolCall(id="c0", name="skillset_tool", arguments={})

    outcome, _value, original = _serialize_result(call, SkillDocument("x" * 30_000))

    assert original == 30_000
    assert "truncated" in outcome.content


async def test_skill_view_file_chunk_is_still_capped_shape(root, scripted):
    scripted._responses = [view({"name": "notes", "path": "SKILL.md"}), text("done")]
    executor = await agentd.build_executor(manifest(["docs"]))

    await executor.execute(make_task(**DIRECT))

    [turn] = tool_results(scripted)
    chunk = json.loads(turn.outcomes[0].content)
    assert chunk["next_offset"] is not None
    assert len(turn.outcomes[0].content) <= MAX_TOOL_RESULT_CHARS


async def test_two_tasks_send_byte_identical_systems(root, scripted):
    scripted._responses = [text("done")]
    executor = await agentd.build_executor(manifest(["docs"]))

    await executor.execute(make_task(task_id="t-1", run_id="run-a", **DIRECT))
    await executor.execute(make_task(task_id="t-2", run_id="run-b", **DIRECT))

    first, second = (request[0] for request in scripted.requests)
    assert first.encode() == second.encode()


async def test_skill_view_refusal_returns_to_the_model_and_the_task_goes_on(root, scripted):
    scripted._responses = [view({"name": "notes", "path": "../../skillpack.yaml"}), text("done")]
    executor = await agentd.build_executor(manifest(["docs"]))

    result = await executor.execute(make_task(**DIRECT))

    assert result.status == "completed", result.error
    [turn] = tool_results(scripted)
    [outcome] = turn.outcomes
    assert outcome.is_error
    assert json.loads(outcome.content)["error"]["code"] == "VAL_002"
    assert "skillpack.yaml" not in outcome.content


async def test_no_skillpack_leaves_system_and_tools_unchanged(root, scripted):
    executor = await agentd.build_executor(manifest([]))

    await executor.execute(make_task(**DIRECT))

    system, _messages, tools = scripted.requests[0]
    assert system == f"{FRAMEWORK_INSTRUCTIONS}\n\n{SYSTEM}"
    assert SKILL_VIEW_TOOL not in tool_names(tools)


async def test_skill_view_without_skillpacks_is_an_unregistered_tool(root, scripted):
    scripted._responses = [view({"name": "notes"}), text("done")]
    executor = await agentd.build_executor(manifest([]))

    result = await executor.execute(make_task(**DIRECT))

    assert result.status == "completed", result.error
    [turn] = tool_results(scripted)
    assert turn.outcomes[0].is_error


async def test_skill_views_are_counted_by_declared_skill_or_unknown(root, scripted):
    metrics = Metrics()
    scripted._responses = [
        view({"name": "notes"}),
        view({"name": "made-up"}),
        text("done"),
    ]
    executor = await agentd.build_executor(manifest(["docs"]), metrics=metrics)

    await executor.execute(make_task(**DIRECT))

    def count(skill: str) -> float:
        labels = {"agent": "solo", "skill": skill}
        return metrics.registry.get_sample_value("aaestro_skill_views_total", labels) or 0.0

    assert (count("notes"), count("unknown"), count("made-up")) == (1.0, 1.0, 0.0)


async def test_a_broken_skillpack_refuses_to_start(root):
    write_pack(root, "broken", {"Bad": "# x\n"})

    with pytest.raises(AaestroError) as exc_info:
        await agentd.build_executor(manifest(["broken"]))

    assert exc_info.value.code == ErrorCode.MOD_003


async def test_two_packs_with_the_same_skill_name_refuse_to_start(root):
    write_pack(root, "more", {"notes": "# other notes\n"})

    with pytest.raises(AaestroError) as exc_info:
        await agentd.build_executor(manifest(["docs", "more"]))

    assert exc_info.value.code == ErrorCode.MOD_002
    assert exc_info.value.details["skill"] == "notes"


async def test_a_body_at_the_limit_starts_and_is_viewed_whole(root, scripted):
    write_pack(root, "big", {"huge": "x" * MAX_SKILL_BODY_CHARS})
    scripted._responses = [view({"name": "huge"}), text("done")]
    executor = await agentd.build_executor(manifest(["big"]))

    result = await executor.execute(make_task(**DIRECT))

    assert result.status == "completed", result.error
    [turn] = tool_results(scripted)
    assert turn.outcomes[0].content == "x" * MAX_SKILL_BODY_CHARS


async def test_a_body_over_the_limit_refuses_to_start(root):
    write_pack(root, "big", {"huge": "x" * (MAX_SKILL_BODY_CHARS + 1)})

    with pytest.raises(AaestroError) as exc_info:
        await agentd.build_executor(manifest(["big"]))

    assert exc_info.value.code == ErrorCode.MOD_003
    assert exc_info.value.details == {
        "skill": "huge",
        "length": MAX_SKILL_BODY_CHARS + 1,
        "limit": MAX_SKILL_BODY_CHARS,
    }


async def test_a_body_grown_past_the_limit_after_start_fails_the_tool_not_the_task(root, scripted):
    executor = await agentd.build_executor(manifest(["docs"]))
    skill_md = root / "modules/skillpacks/docs/1.0.0/skills/changelog/SKILL.md"
    skill_md.write_text(
        "---\nname: changelog\ndescription: Use changelog for docs.\n---\n"
        + "y" * (MAX_SKILL_BODY_CHARS + 1)
    )
    scripted._responses = [view({"name": "changelog"}), text("done")]

    result = await executor.execute(make_task(**DIRECT))

    assert result.status == "completed", result.error
    [turn] = tool_results(scripted)
    [outcome] = turn.outcomes
    assert outcome.is_error
    assert json.loads(outcome.content)["error"]["code"] == "MOD_003"
    assert "yyyy" not in outcome.content


def test_a_skill_cannot_shadow_skill_view():
    class Skillset:
        ref = "skillsets/custom@0.1.0"

        def tools(self):
            return (SkillSpec(name=SKILL_VIEW_TOOL, description="d", parameters={}),)

    with pytest.raises(AaestroError) as exc_info:
        build_tool_registry([Skillset()], {}, agent="a")

    assert exc_info.value.code == ErrorCode.MOD_002
    assert exc_info.value.details["tool"] == SKILL_VIEW_TOOL


@pytest.fixture
def fresh_log(monkeypatch):
    monkeypatch.setattr("aaestro.agentd.__main__.log", structlog.get_logger())


async def test_standard_executor_no_longer_warns_about_skillpacks(root, scripted, fresh_log):
    with capture_logs() as logs:
        await agentd.build_executor(manifest(["docs"]))

    assert [entry for entry in logs if entry["event"] == WARNING] == []


async def test_echo_executor_still_warns_about_skillpacks(root, monkeypatch, fresh_log):
    monkeypatch.setenv(agentd.EXECUTOR_ENV, agentd.ECHO_EXECUTOR)

    with capture_logs() as logs:
        await agentd.build_executor(manifest(["docs"]))

    assert len([entry for entry in logs if entry["event"] == WARNING]) == 1


async def test_custom_entrypoint_still_warns_about_skillpacks(root, monkeypatch, fresh_log):
    async def fake_initialize(declared, executor, *, memory):
        return executor

    monkeypatch.setattr(agentd, "load_entrypoint", lambda declared: object())
    monkeypatch.setattr(agentd, "initialize_entrypoint", fake_initialize)
    custom = manifest(["docs"]).model_copy(
        update={"spec": manifest(["docs"]).spec.model_copy(update={"entrypoint": "agent:A"})}
    )

    with capture_logs() as logs:
        await agentd.build_executor(custom)

    assert len([entry for entry in logs if entry["event"] == WARNING]) == 1
