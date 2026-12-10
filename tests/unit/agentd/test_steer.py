"""Unit tests for steering a running task at a turn boundary (#364).

진행 중 태스크에 운영자 지시를 넣는 경로 — 실제 LLM 없이 FakeModel 로만 검증한다 (06 규칙).
지시는 **실행 도중에** 도착해야 하므로 tool·모델 대역이 자기 차례에 steer 를 건다: sleep 으로
타이밍을 맞추지 않는다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest
import structlog

from aaestro.agentd.executor import (
    MAX_PENDING_STEERS,
    MAX_STEER_BY_CHARS,
    MAX_STEER_CHARS,
    AssistantTurn,
    Executor,
    ExecutorConfig,
    ToolTurn,
    UserTurn,
)
from aaestro.core.agent import SteerDropReason, TaskConfig, TaskKey, TaskStatus
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.core.events import (
    DoneEvent,
    ErrorEvent,
    SteerEvent,
    TokenEvent,
    ToolCallEvent,
    ToolResultEvent,
)
from aaestro.core.markers import STEER_HEADER
from tests.fixtures.builders import async_render, make_task
from tests.fixtures.fake_model import FakeModel, FakeTools, calls, text
from tests.fixtures.waiting import reached

TASK_ID = "task-0001"


class HookedTools(FakeTools):
    """tool 이 도는 동안(= 턴 경계 직전) 훅을 부르는 registry 대역."""

    def __init__(self) -> None:
        super().__init__()
        self.during: dict[str, object] = {}

    async def call(self, name, arguments, ctx):
        hook = self.during.get(name)
        if hook is not None:
            await hook()
        return await super().call(name, arguments, ctx)


class HookedModel(FakeModel):
    """모델 호출이 진행되는 동안 훅을 부르는 모델 대역 — 호출 회차(0-based)별."""

    def __init__(self, responses) -> None:
        super().__init__(responses)
        self.during: dict[int, object] = {}

    async def run(self, system, messages, tools):
        response = await super().run(system, messages, tools)
        hook = self.during.get(len(self.calls) - 1)
        if hook is not None:
            await hook()
        return response


def make_executor(responses, **config) -> tuple[Executor, HookedModel, HookedTools]:
    model = HookedModel(responses)
    tools = HookedTools()
    executor = Executor(
        agent="researcher",
        model=model,
        tools=tools,
        render=async_render(lambda task: f"prompt:{task.template_name}"),
        config=ExecutorConfig(**config) if config else None,
        system="be careful",
    )
    return executor, model, tools


def steering(executor: Executor, *texts: str, by: str = "alice"):
    """실행 도중에 걸 steer — 훅으로 물린다."""

    async def hook() -> None:
        for body in texts:
            await executor.steer(TASK_ID, body, by=by)

    return hook


def wire(messages) -> bytes:
    """대화를 바이트로 — 모델에 가는 내용이 한 글자도 달라지지 않았는지 보는 용도."""
    return json.dumps(
        [{"role": type(m).__name__, **dataclasses.asdict(m)} for m in messages],
        sort_keys=True,
        ensure_ascii=False,
    ).encode()


def steer_turn(*texts: str) -> UserTurn:
    return UserTurn(parts=tuple(f"{STEER_HEADER}\n{body}" for body in texts))


# --- 턴 경계 반영 ------------------------------------------------------------


async def test_steer_after_a_tool_turn_is_the_last_message_of_the_next_call():
    executor, model, tools = make_executor([calls("search"), text("done")])
    tools.during["search"] = steering(executor, "look at the 2024 data instead")

    result = await executor.execute(make_task())

    assert result.status is TaskStatus.COMPLETED
    _system, messages, _tools = model.requests[1]
    assert [type(m) for m in messages] == [UserTurn, AssistantTurn, ToolTurn, UserTurn]
    assert messages[-1] == steer_turn("look at the 2024 data instead")


async def test_steer_goes_to_the_conversation_not_the_system_prompt():
    """system 을 바꾸면 그 태스크의 프롬프트 캐시 prefix 가 깨진다."""
    executor, model, tools = make_executor([calls("search"), text("done")])
    tools.during["search"] = steering(executor, "change course")

    await executor.execute(make_task())

    assert [system for system, _m, _t in model.requests] == ["be careful", "be careful"]


async def test_two_steers_at_one_boundary_merge_into_a_single_user_turn():
    executor, model, tools = make_executor([calls("search"), text("done")])
    tools.during["search"] = steering(executor, "first", "second")

    await executor.execute(make_task())

    _system, messages, _tools = model.requests[1]
    assert messages[-1] == steer_turn("first", "second")
    roles = [type(m) for m in messages]
    assert all(
        not (a is UserTurn and b is UserTurn) for a, b in zip(roles, roles[1:], strict=False)
    )


async def test_steer_during_a_model_call_waits_for_the_boundary():
    """모델 호출 도중에는 끼어들지 않는다 — 그 호출이 받은 메시지도 고쳐 쓰지 않는다."""
    executor, model, _tools = make_executor([calls("search"), calls("fetch"), text("done")])
    model.during[0] = steering(executor, "mid-call")

    await executor.execute(make_task())

    first, second, third = (messages for _s, messages, _t in model.requests)
    assert [m.parts[1:] for m in first] == [("prompt:planner",)]  # 맨 앞은 실행 맥락 블록
    assert second[-1] == steer_turn("mid-call")
    # 이미 보낸 것은 그대로 prefix 로 남는다 — 뒤에만 붙는다
    assert third[: len(second)] == second
    assert sum(1 for m in third if m == steer_turn("mid-call")) == 1


async def test_steers_at_separate_boundaries_stay_in_their_own_turns():
    executor, model, tools = make_executor([calls("search"), calls("fetch"), text("done")])
    tools.during["search"] = steering(executor, "one")
    tools.during["fetch"] = steering(executor, "two")

    await executor.execute(make_task())

    _system, messages, _tools = model.requests[2]
    assert [type(m) for m in messages] == [
        UserTurn,
        AssistantTurn,
        ToolTurn,
        UserTurn,
        AssistantTurn,
        ToolTurn,
        UserTurn,
    ]
    assert (messages[3], messages[6]) == (steer_turn("one"), steer_turn("two"))


# --- steer 가 없을 때 ---------------------------------------------------------

# 변경 전(steer 도입 전) 실행기가 같은 시나리오에서 모델에 보낸 messages 의 직렬화 — 고정값이다.
# 이 값이 달라지면 steer 를 쓰지 않는 모든 태스크의 프롬프트(와 캐시 prefix)가 달라진 것이다.
_OPENING = '{"parts": ["prompt:planner"], "role": "UserTurn"}'
_FIRST_TURN = (
    '{"content": "", "raw": null, "role": "AssistantTurn", "tool_calls": '
    '[{"arguments": {}, "id": "c0", "name": "search"}, '
    '{"arguments": {}, "id": "c1", "name": "fetch"}]}, '
    '{"outcomes": [{"call_id": "c0", "content": "found", "is_error": false}, '
    '{"call_id": "c1", "content": "{\\"n\\": 1}", "is_error": false}], "role": "ToolTurn"}'
)
_SECOND_TURN = (
    '{"content": "", "raw": null, "role": "AssistantTurn", "tool_calls": '
    '[{"arguments": {}, "id": "c0", "name": "search"}]}, '
    '{"outcomes": [{"call_id": "c0", "content": "found", "is_error": false}], '
    '"role": "ToolTurn"}'
)
MESSAGES_BEFORE_STEER_EXISTED = [
    f"[{_OPENING}]".encode(),
    f"[{_OPENING}, {_FIRST_TURN}]".encode(),
    f"[{_OPENING}, {_FIRST_TURN}, {_SECOND_TURN}]".encode(),
]


async def test_without_a_steer_the_messages_are_byte_identical_to_before():
    executor, model, tools = make_executor(
        [calls("search", "fetch"), calls("search"), text("done")]
    )
    tools.script("search", result="found").script("fetch", result={"n": 1})

    await executor.execute(make_task())

    # 실행 맥락 블록 (날짜가 실제 시계) 은 steer 와 무관하니 떼고 비교한다
    stripped = [
        (UserTurn(parts=messages[0].parts[1:]), *messages[1:])
        for _s, messages, _t in model.requests
    ]
    assert [wire(messages) for messages in stripped] == MESSAGES_BEFORE_STEER_EXISTED


async def test_without_a_steer_no_steer_event_is_emitted():
    executor, _model, _tools = make_executor([calls("search"), text("done")])

    events = [event async for event in executor.stream(make_task())]

    assert not any(isinstance(event, SteerEvent) for event in events)


# --- 이벤트 ------------------------------------------------------------------


async def test_stream_reports_the_steer_at_the_boundary_it_was_applied():
    executor, _model, tools = make_executor([calls("search"), text("done")])
    tools.during["search"] = steering(executor, "narrow it down", by="alice")

    events = [event async for event in executor.stream(make_task())]

    assert [type(event) for event in events] == [
        ToolCallEvent,
        ToolResultEvent,
        SteerEvent,
        TokenEvent,
        DoneEvent,
    ]
    steer = events[2]
    assert (steer.text, steer.by, steer.turn) == ("narrow it down", "alice", 0)


async def test_each_merged_steer_gets_its_own_event():
    executor, _model, tools = make_executor([calls("search"), text("done")])
    tools.during["search"] = steering(executor, "first", "second")

    events = [event async for event in executor.stream(make_task())]

    assert [e.text for e in events if isinstance(e, SteerEvent)] == ["first", "second"]


# --- 진행 중이 아닌 태스크 ----------------------------------------------------


async def test_steer_for_an_unknown_task_is_not_found():
    executor, _model, _tools = make_executor([text("done")])

    with pytest.raises(AaestroError) as exc_info:
        await executor.steer("never-started", "hello", by="alice")

    assert exc_info.value.code == ErrorCode.NF_001


async def test_steer_for_a_finished_task_is_not_found():
    executor, _model, _tools = make_executor([text("done")])
    await executor.execute(make_task())

    with pytest.raises(AaestroError) as exc_info:
        await executor.steer(TASK_ID, "too late", by="alice")

    assert exc_info.value.code == ErrorCode.NF_001


async def test_a_replayed_finished_task_does_not_reopen_for_steering():
    """같은 task_id 재호출은 캐시된 결과를 돌려줄 뿐이다 — 루프가 돌지 않으니 받을 곳도 없다."""
    executor, model, _tools = make_executor([text("done")])
    await executor.execute(make_task())
    await executor.execute(make_task())

    with pytest.raises(AaestroError) as exc_info:
        await executor.steer(TASK_ID, "too late", by="alice")

    assert exc_info.value.code == ErrorCode.NF_001
    assert model.turns == 1


async def test_the_stream_consumer_cannot_steer_once_it_has_seen_done():
    """done 을 본 뒤의 steer 가 접수됐다가 사라지면 안 된다 — 종료 이벤트 전에 닫는다."""
    executor, _model, _tools = make_executor([text("done")])
    refused: list[str] = []

    async for event in executor.stream(make_task()):
        if isinstance(event, DoneEvent):
            with pytest.raises(AaestroError) as exc_info:
                await executor.steer(TASK_ID, "one more thing", by="alice")
            refused.append(exc_info.value.code)

    assert refused == [ErrorCode.NF_001]


# --- 반영되지 못한 steer ------------------------------------------------------


async def test_a_steer_during_the_final_model_call_gets_one_more_turn():
    """최종 응답 직후도 턴 경계다 — 최종 내용을 assistant 턴으로 두고 한 번 더 돈다 (#935)."""
    executor, model, _tools = make_executor([text("draft"), text("revised")])
    applied: list[int] = []

    async def hook() -> None:
        await executor.steer(TASK_ID, "cite sources", by="alice", on_applied=applied.append)

    model.during[0] = hook

    result = await executor.execute(make_task())

    assert len(model.requests) == 2
    _system, messages, _tools = model.requests[1]
    assert messages[-2:] == (AssistantTurn("draft", (), raw=None), steer_turn("cite sources"))
    assert result.status is TaskStatus.COMPLETED
    assert result.output == {"content": "revised"}
    assert applied == [0]


async def test_stream_after_a_final_turn_steer_ends_with_one_done_of_the_last_answer():
    executor, model, _tools = make_executor([text("draft"), text("revised")])
    model.during[0] = steering(executor, "cite sources", by="alice")

    events = [event async for event in executor.stream(make_task())]

    assert [type(event) for event in events] == [TokenEvent, SteerEvent, TokenEvent, DoneEvent]
    assert (events[1].text, events[1].turn) == ("cite sources", 0)
    assert events[-1].output == {"content": "revised"}


def no_repeated_role(messages) -> bool:
    roles = [type(m) for m in messages]
    return all(a is not b for a, b in zip(roles, roles[1:], strict=False))


@pytest.mark.parametrize("blank", ["", " \n"])
async def test_an_empty_final_answer_after_the_opening_is_not_sent_back(blank):
    """빈 · 공백뿐인 assistant 메시지는 provider 가 거절한다 — 지우고 지시를 opening 에 합친다."""
    executor, model, _tools = make_executor([text(blank), text("done")])
    model.during[0] = steering(executor, "try again")

    result = await executor.execute(make_task())

    _system, messages, _tools = model.requests[1]
    assert [type(m) for m in messages] == [UserTurn]
    assert messages[0].parts[-1] == f"{STEER_HEADER}\ntry again"
    assert messages[0].parts[:-1] == model.requests[0][1][0].parts
    assert result.output == {"content": "done"}


@pytest.mark.parametrize("blank", ["", " \n"])
async def test_an_empty_final_answer_after_tool_results_is_not_sent_back(blank):
    executor, model, _tools = make_executor([calls("search"), text(blank), text("done")])
    model.during[1] = steering(executor, "try again")

    await executor.execute(make_task())

    _system, messages, _tools = model.requests[2]
    assert [type(m) for m in messages] == [UserTurn, AssistantTurn, ToolTurn, UserTurn]
    assert no_repeated_role(messages)
    assert messages[-1] == steer_turn("try again")


async def test_an_empty_final_answer_without_a_steer_ends_as_before():
    """병합 분기는 steer 가 있을 때만 — 없으면 대화를 건드리지 않고 그 응답으로 끝난다."""
    executor, model, _tools = make_executor([calls("search"), text("")])

    events = [event async for event in executor.stream(make_task())]

    assert len(model.requests) == 2
    first, second = (messages for _s, messages, _t in model.requests)
    assert [type(m) for m in second] == [UserTurn, AssistantTurn, ToolTurn]
    assert wire(second[:1]) == wire(first)  # opening 을 고쳐 쓰지 않았다
    assert [type(event) for event in events] == [ToolCallEvent, ToolResultEvent, DoneEvent]
    assert events[-1].output == {"content": ""}


@pytest.mark.parametrize(
    ("max_turns", "applied", "dropped"),
    [
        (20, [0, 1, 1], []),
        # 두 번째 최종 응답이 마지막 회차다 — 그 경계의 지시는 turn 상한으로 접힌다
        (2, [0], [SteerDropReason.TURN_LIMIT, SteerDropReason.TURN_LIMIT]),
    ],
)
async def test_a_second_final_turn_steer_gets_another_turn_or_the_turn_limit(
    max_turns, applied, dropped
):
    executor, model, _tools = make_executor([text("a"), text("b"), text("c")], max_turns=max_turns)
    seen_applied: list[int] = []
    seen_dropped: list[SteerDropReason] = []

    def sending(*texts: str):
        async def hook() -> None:
            for body in texts:
                await executor.steer(
                    TASK_ID,
                    body,
                    by="alice",
                    on_applied=seen_applied.append,
                    on_dropped=seen_dropped.append,
                )

        return hook

    model.during[0] = sending("x")
    model.during[1] = sending("y", "z")

    result = await executor.execute(make_task())

    assert (seen_applied, seen_dropped) == (applied, dropped)
    if max_turns == 2:
        assert len(model.requests) == 2
        assert result.output == {"content": "b"}
        return
    _system, messages, _tools = model.requests[2]
    assert messages[-1] == steer_turn("y", "z")
    assert no_repeated_role(messages)
    assert result.output == {"content": "c"}


async def test_a_final_turn_steer_at_the_turn_limit_is_dropped_turn_limit():
    """상한 자리에서는 한 턴 더 돌지 않는다 — 모델 호출은 max_turns 를 넘지 않는다."""
    executor, model, _tools = make_executor([text("done")], max_turns=1)
    dropped: list[SteerDropReason] = []

    async def hook() -> None:
        await executor.steer(TASK_ID, "SECRET-STEER-BODY", by="alice", on_dropped=dropped.append)

    model.during[0] = hook

    with structlog.testing.capture_logs() as logs:
        result = await executor.execute(make_task())

    assert len(model.requests) == 1
    assert result.status is TaskStatus.COMPLETED
    assert result.output == {"content": "done"}
    assert dropped == [SteerDropReason.TURN_LIMIT]
    warned = [entry for entry in logs if entry["event"].startswith("steer dropped")]
    assert [entry["event"] for entry in warned] == ["steer dropped, turn limit reached"]
    assert warned[0]["log_level"] == "warning"
    assert (warned[0]["agent"], warned[0]["task_id"]) == ("researcher", TASK_ID)
    assert (warned[0]["dropped"], warned[0]["issuers"]) == (1, ["alice"])
    assert (warned[0]["run_id"], warned[0]["turn"]) == ("run-0001", 0)
    assert "SECRET-STEER-BODY" not in json.dumps(logs, default=str)


async def test_a_steer_on_the_last_allowed_turn_is_not_reported_as_applied():
    """다음 모델 호출이 없는 회차에서 꺼내면 반영된 척하게 된다."""
    executor, _model, tools = make_executor([calls("search")], max_turns=1)
    dropped: list[SteerDropReason] = []

    async def hook() -> None:
        await executor.steer(TASK_ID, "no next turn", by="alice", on_dropped=dropped.append)

    tools.during["search"] = hook

    with structlog.testing.capture_logs() as logs:
        events = [event async for event in executor.stream(make_task())]

    assert not any(isinstance(event, SteerEvent) for event in events)
    assert isinstance(events[-1], ErrorEvent) and events[-1].error.code == ErrorCode.LLM_005
    assert [entry["dropped"] for entry in logs if entry["event"].startswith("steer dropped")] == [1]
    assert dropped == [SteerDropReason.TURN_LIMIT]


async def test_steer_text_never_reaches_the_logs():
    """본문은 운영자 입력이다 — 로그에는 길이만 남긴다."""
    executor, _model, tools = make_executor([calls("search"), text("done")])
    tools.during["search"] = steering(executor, "SECRET-STEER-BODY", by="alice")

    with structlog.testing.capture_logs() as logs:
        await executor.execute(make_task())

    assert "SECRET-STEER-BODY" not in json.dumps(logs, default=str)
    queued = next(entry for entry in logs if entry["event"] == "steer queued")
    assert (queued["text_chars"], queued["steered_by"]) == (len("SECRET-STEER-BODY"), "alice")
    assert (queued["agent"], queued["task_id"]) == ("researcher", TASK_ID)
    assert queued["run_id"] == "run-0001"
    applied = next(entry for entry in logs if entry["event"] == "steer applied")
    assert (applied["run_id"], applied["issuers"], applied["applied"]) == ("run-0001", ["alice"], 1)


async def test_one_log_key_keeps_one_type():
    """`steered_by` 가 어떤 줄에서는 문자열, 어떤 줄에서는 목록이면 로그 질의가 깨진다."""
    executor, _model, tools = make_executor([calls("search"), text("done")])
    tools.during["search"] = steering(executor, "go", by="alice")

    with structlog.testing.capture_logs() as logs:
        await executor.execute(make_task())

    assert {type(entry["steered_by"]) for entry in logs if "steered_by" in entry} == {str}
    assert {type(entry["issuers"]) for entry in logs if "issuers" in entry} == {list}


# --- 대기열 수명 --------------------------------------------------------------


async def test_the_queue_is_gone_once_the_task_completes():
    executor, _model, tools = make_executor([calls("search"), text("done")])
    tools.during["search"] = steering(executor, "note")

    await executor.execute(make_task())

    assert executor._steers == {}


async def test_the_queue_is_gone_once_the_task_fails():
    # 도구 실패는 태스크를 끝내지 않는다 (#546) — 다음 모델 호출이 실패해 끝난다
    executor, _model, tools = make_executor([calls("search"), RuntimeError("provider exploded")])
    tools.during["search"] = steering(executor, "note")

    result = await executor.execute(make_task())

    assert result.status is TaskStatus.FAILED
    assert executor._steers == {}


async def test_the_queue_is_gone_once_the_task_times_out():
    executor, _model, tools = make_executor([calls("search"), text("done")])
    tools.script("search", delay=3600)

    result = await executor.execute(make_task(config=TaskConfig(timeout_s=0.01)))

    assert result.error is not None and result.error.code == ErrorCode.TO_001
    assert executor._steers == {}


async def test_the_queue_is_gone_once_the_task_is_cancelled():
    executor, _model, tools = make_executor([calls("search"), text("done")])
    started = asyncio.Event()

    async def block() -> None:
        started.set()
        await asyncio.Event().wait()

    tools.during["search"] = block
    running = asyncio.create_task(executor.execute(make_task()))
    await reached(started, running)
    await executor.steer(TASK_ID, "never applied", by="alice")

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert executor._steers == {}


async def test_the_queue_is_gone_when_the_stream_consumer_walks_away():
    executor, _model, _tools = make_executor([calls("search"), text("done")])

    stream = executor.stream(make_task())
    await anext(stream)
    assert TaskKey.from_control(TASK_ID) in executor._steers
    await stream.aclose()

    assert executor._steers == {}


async def test_a_peer_task_with_the_same_id_is_not_reachable_by_an_operator_steer():
    """steer 는 Control API 공간의 태스크에만 닿는다 — 대기열 키는 (호출자, task_id) 다 (#400)."""
    executor, _model, tools = make_executor([calls("search"), text("done")])
    started = asyncio.Event()

    async def block() -> None:
        started.set()
        await asyncio.Event().wait()

    tools.during["search"] = block
    peer_task = make_task().model_copy(update={"caller": "peer"})
    running = asyncio.create_task(executor.execute(peer_task))
    await reached(started, running)

    with pytest.raises(AaestroError) as exc_info:
        await executor.steer(TASK_ID, "meant for someone else", by="alice")

    assert exc_info.value.code == ErrorCode.NF_001
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert executor._steers == {}


async def test_many_tasks_leave_nothing_behind():
    """상주 컨테이너는 수명이 길다 — 태스크마다 항목이 남으면 끝없이 자란다 (#315 와 같은 부류)."""
    executor, _model, _tools = make_executor([text("done")])

    for index in range(50):
        await executor.execute(make_task(task_id=f"task-{index}"))

    assert executor._steers == {}


async def test_a_stream_that_announced_its_timeout_no_longer_takes_steers():
    """끝났다고 알린 태스크가 steer 를 접수하면 "queued" 가 거짓말이 된다.

    느린 소비자 — 이벤트 하나를 받고 마감을 넘긴 뒤 다음 이벤트를 청한다. 실행기는 그때
    timeout 을 알리는데, 알리기 **전에** 대기열을 닫아야 한다.
    """
    executor, _model, _tools = make_executor([calls("search"), calls("fetch"), text("done")])
    refused: list[str] = []
    seen: list[type] = []

    async for event in executor.stream(make_task(config=TaskConfig(timeout_s=0.01))):
        seen.append(type(event))
        if isinstance(event, ErrorEvent):
            assert event.error.code == ErrorCode.TO_001
            with pytest.raises(AaestroError) as exc_info:
                await executor.steer(TASK_ID, "too late", by="alice")
            refused.append(exc_info.value.code)
        elif len(seen) == 1:
            await asyncio.sleep(0.03)

    assert seen[-1] is ErrorEvent
    assert refused == [ErrorCode.NF_001]


# --- 같은 task_id 가 겹쳐 올 때 ------------------------------------------------


class Overlap:
    """같은 ``task_id`` 로 겹쳐 온 두 호출 — 먼저 것은 tool 에서 붙잡혀 있다.

    A2A 로 받은 태스크의 ``task_id`` 는 peer 가 정한다: 진행 중인 id 를 골라 보낼 수 있다.
    같은 키의 ``execute`` · ``stream`` 은 앞선 실행에 합류하므로 (#416 · #704) 나중 호출은 돌지
    않는다 — 접수 창구를 만들지도, 덮어쓰지도, 지우지도 않아야 한다.
    """

    def __init__(self) -> None:
        self.first_model = HookedModel([calls("search"), text("first done")])
        self.second_model = HookedModel([calls("fetch"), text("second done")])
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        opening = {"first": self.first_model, "second": self.second_model}

        async def by_prompt(system, messages, tools):
            """한 실행기 안에서 두 실행을 구분한다 — 태스크 입력으로 모델을 고른다."""
            return await opening[messages[0].parts[1]].run(system, messages, tools)

        self.tools = HookedTools()
        self.tools.during["search"] = self._hold
        self.executor = Executor(
            agent="researcher",
            model=SimpleNamespace(run=by_prompt),
            tools=self.tools,
            render=async_render(lambda task: task.input["who"]),
        )

    async def _hold(self) -> None:
        self.entered.set()
        await self.release.wait()

    async def start_first(self) -> asyncio.Task:
        running = asyncio.create_task(self.executor.execute(make_task(input={"who": "first"})))
        await reached(self.entered, running)
        return running

    async def second(self) -> asyncio.Task:
        async def consume() -> list:
            return [
                event async for event in self.executor.stream(make_task(input={"who": "second"}))
            ]

        joined = asyncio.create_task(consume())
        await asyncio.sleep(0)  # 합류 대기에 들어갈 기회를 준다
        return joined


async def test_a_later_stream_with_the_same_task_id_joins_without_taking_the_steers():
    """나중 호출이 창구를 덮어쓰면 peer 가 운영자 지시를 자기 태스크의 대화로 가로챈다."""
    overlap = Overlap()
    first = await overlap.start_first()
    second = await overlap.second()

    await overlap.executor.steer(TASK_ID, "for the first run only", by="alice")
    overlap.release.set()
    await first
    events = await second

    assert overlap.first_model.requests[1][1][-1] == steer_turn("for the first run only")
    assert overlap.second_model.requests == []
    assert [type(event) for event in events] == [DoneEvent]
    assert overlap.executor._steers == {}


async def test_a_joined_stream_leaving_does_not_close_the_running_ones_queue():
    """합류한 쪽이 먼저 떠나도 아직 도는 실행의 창구를 지우면 안 된다."""
    overlap = Overlap()
    first = await overlap.start_first()
    second = await overlap.second()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second

    await overlap.executor.steer(TASK_ID, "still running", by="alice")
    overlap.release.set()
    await first

    assert overlap.first_model.requests[1][1][-1] == steer_turn("still running")
    assert overlap.executor._steers == {}


# --- 상한 --------------------------------------------------------------------


async def run_with_steer(text_: str, *, by: str = "alice", times: int = 1) -> list[str]:
    """실행 도중 steer 를 걸어 보고, 거절된 코드들을 돌려준다."""
    executor, _model, tools = make_executor([calls("search"), text("done")])
    refused: list[str] = []

    async def hook() -> None:
        for _ in range(times):
            try:
                await executor.steer(TASK_ID, text_, by=by)
            except AaestroError as err:
                refused.append(err.code)

    tools.during["search"] = hook
    await executor.execute(make_task())
    return refused


@pytest.mark.parametrize(
    ("body", "by"),
    [
        ("", "alice"),
        ("   \n", "alice"),
        ("x" * (MAX_STEER_CHARS + 1), "alice"),
        ("go", ""),
        ("go", "a" * (MAX_STEER_BY_CHARS + 1)),
        ("go", "alice\n2026-01-01 [info] forged line"),
        ("go", "alice\x00"),
        ("go", "alice\x1b[2K"),
    ],
)
async def test_a_malformed_steer_is_refused_with_val_002(body, by):
    assert await run_with_steer(body, by=by) == [ErrorCode.VAL_002]


@pytest.mark.parametrize(
    ("body", "by"),
    [
        ("x" * MAX_STEER_CHARS, "alice"),
        ("go", "a" * MAX_STEER_BY_CHARS),
        ("go", "김 운영자 <ops@example.com>"),
        ("여러 줄\n지시도\n받는다", "alice"),
    ],
)
async def test_a_steer_at_the_limit_is_accepted(body, by):
    """과잉 거절도 결함이다 — 상한 바로 그 값은 받는다."""
    assert await run_with_steer(body, by=by) == []


async def test_only_the_steers_over_the_pending_limit_are_refused():
    refused = await run_with_steer("go", times=MAX_PENDING_STEERS + 2)

    assert refused == [ErrorCode.VAL_002, ErrorCode.VAL_002]


async def test_the_pending_limit_frees_up_at_each_boundary():
    """상한은 **대기 중**인 수다 — 반영되면 다시 받는다."""
    executor, model, tools = make_executor([calls("search"), calls("fetch"), text("done")])
    tools.during["search"] = steering(executor, *["go"] * MAX_PENDING_STEERS)
    tools.during["fetch"] = steering(executor, "again")

    result = await executor.execute(make_task())

    assert result.status is TaskStatus.COMPLETED
    assert model.requests[2][1][-1] == steer_turn("again")
