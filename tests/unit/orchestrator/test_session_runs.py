"""Conversation sessions driven as runs (#1164).

세션 메시지가 run 이 되고, 이력이 다음 run 의 입력에 실리고, 진행 중 run 이 있으면 큐에서 기다린다.
큐가 막히지 않는지 (제출 실패 · 죽은 프로세스 · 취소) 와 두 프로세스가 한 세션 저장소를 함께 쓸 때
run 이 하나만 뜨는지를 본다. 실제 sleep 은 없다 — 시계는 주입한다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
from typing import Any

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver
from structlog.testing import capture_logs

from aaestro.core.agent import TaskResult
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator import session_runs
from aaestro.orchestrator.checkpoint import CheckpointerKind, mark_checkpointer_kind
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.run import RunManager
from aaestro.orchestrator.runs import RunService
from aaestro.orchestrator.runstore import RunRecord, SqliteRunStore
from aaestro.orchestrator.session_runs import (
    SESSION_CLAIM_GRACE_S,
    SESSION_SWEEP_INTERVAL_S,
    STEER_DELIVERY_DEADLINE_S,
    STEER_WAIT_ROUNDS,
    MessageOutcome,
    SessionMessage,
    SessionService,
    SessionTarget,
    turn_view,
)
from aaestro.orchestrator.sessions import (
    IgnoreCause,
    InMemorySessionStore,
    SessionCreator,
    SessionRecord,
    SessionStatus,
    SqliteSessionStore,
    TurnRole,
    TurnState,
)
from aaestro.orchestrator.submit import RunSubmitter
from aaestro.runtime.deployments import DeploymentRecord, DeploymentStatus
from aaestro.runtime.direct import DirectSteerReceipt, DirectTask
from aaestro.runtime.nodes import SteerReceipt
from tests.fixtures.builders import make_task
from tests.fixtures.keys import ECHO, RESEARCH_PIPELINE
from tests.fixtures.topologies import make_mission
from tests.unit.orchestrator.test_runs import FakeCatalog, FakeDeployments

SECRET = "SECRET-BODY-7f3a"


def chat_graph():
    """메시지 · 이력을 받아 답을 내는 노드 하나짜리 mission."""
    return make_mission(
        state={
            "fields": {
                "message": {"type": "string"},
                "history": {"type": "array"},
                "reply": {"type": "string"},
            }
        },
        nodes=[
            {
                "id": "chat",
                "agent": f"agents/{ECHO}@0.1.0",
                "input_map": {"message": "state.message", "history": "state.history"},
                "output_map": {"reply": "output.reply"},
            }
        ],
        edges=[{"from": "START", "to": "chat"}, {"from": "chat", "to": "END"}],
    )


class ChatRuntime:
    """노드 입력을 기록하고 ``echo:<message>`` 로 답한다 — ``gate`` 가 열릴 때까지 붙잡는다."""

    def __init__(self) -> None:
        self.inputs: list[dict[str, Any]] = []
        self.gate = asyncio.Event()
        self.gate.set()

    async def invoke(self, node: Any, task: Any) -> TaskResult:
        self.inputs.append(dict(task.input))
        await self.gate.wait()
        return TaskResult.completed(task, output={"reply": f"echo:{task.input['message']}"})


class SteeringRuntime(ChatRuntime):
    """steer 를 받는 노드 런타임 — ``supported`` · ``refuse`` 로 거절을 흉내 낸다."""

    def __init__(self, *, supported: bool = True, refuse: bool = False) -> None:
        super().__init__()
        self.supported = supported
        self.refuse = refuse
        self.steers: list[tuple[str, str, str]] = []
        self.steer_ids: list[str | None] = []
        self.steering = asyncio.Event()
        self.steer_gate = asyncio.Event()
        self.steer_gate.set()

    async def steer(self, run_id, text, *, by, node=None, steer_id=None) -> SteerReceipt:
        if self.refuse:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="no task"
            )
        self.steers.append((run_id, text, by))
        self.steer_ids.append(steer_id)
        self.steering.set()
        await self.steer_gate.wait()
        return SteerReceipt(node_id="chat", task_id="t", agent=ECHO, supported=self.supported)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def ready() -> DeploymentRecord:
    return DeploymentRecord(
        deployment_id="dep-1",
        graph=RESEARCH_PIPELINE,
        version="1.0.0",
        status=DeploymentStatus.READY,
    )


def runs_for(runtime, run_store, *, checkpointer=None, deployments=None) -> RunService:
    return RunService(
        catalog=FakeCatalog({RESEARCH_PIPELINE: chat_graph()}),
        deployments=FakeDeployments(deployments if deployments is not None else {"dep-1": ready()}),
        submitter=RunSubmitter(
            runtime=runtime,
            manager=RunManager(store=run_store),
            checkpointer=checkpointer if checkpointer is not None else MemorySaver(),
        ),
        store=run_store,
    )


def wired(runtime, run_store, session_store, *, clock=None, hook=True, **kwargs) -> SessionService:
    """`__main__` 과 같은 배선 — 이 프로세스가 구동한 run 의 종료가 세션 큐를 잇는다."""
    runs = runs_for(runtime, run_store, **kwargs)
    sessions = SessionService(store=session_store, runs=runs, clock=clock or Clock())
    if hook:
        runs.on_run_ended = sessions.run_ended
    return sessions


GRAPH_TARGET = SessionTarget(
    graph=RESEARCH_PIPELINE, input_key="message", history_key="history", result_key="reply"
)


async def settle(*services: SessionService, idle: bool = True) -> None:
    """도는 run 이 다 끝나고 (끝나며 띄운 다음 run 포함) 세션이 run 을 놓을 때까지.

    드라이버는 `drivers` 에서 빠진 뒤에 종료 훅을 부른다 — 태스크만 기다리면 훅 도중에 돌아온다.
    """
    for _ in range(2000):
        pending = [
            task
            for s in services
            for task in [*(s.runs.drivers.values() if s.runs else []), *s.tasks.values()]
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
            continue
        if not idle or not any(r.active_run for s in services for r in s.store.list()):
            return
        await asyncio.sleep(0.001)
    raise AssertionError("runs did not settle")


async def until(predicate, *, limit: int = 2000) -> None:
    for _ in range(limit):
        if predicate():
            return
        await asyncio.sleep(0.001)
    raise AssertionError("condition not reached")


def message(text: str, **kwargs: Any) -> SessionMessage:
    return SessionMessage(text=text, **kwargs)


def history_of(task_input: dict[str, Any]) -> list[tuple[str, str]]:
    return [(entry["role"], entry["text"]) for entry in task_input["history"]]


@pytest.fixture
def run_store(tmp_path):
    store = SqliteRunStore(path=str(tmp_path / "runs.db"))
    yield store
    store.close()


# --- 1 · 3: 이력 · steer · ignore -------------------------------------------------------


async def test_the_next_run_carries_earlier_user_steer_and_reply_turns_in_order(run_store):
    runtime = SteeringRuntime()
    sessions = wired(runtime, run_store, InMemorySessionStore())
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()

    first = await sessions.post(session.session_id, message("hello"))
    await until(lambda: len(runtime.inputs) == 1)
    steered = await sessions.post(session.session_id, message("be brief", followup="steer"))
    runtime.gate.set()
    await settle(sessions)
    second = await sessions.post(session.session_id, message("again"))
    await settle(sessions)

    assert first.result == "submitted" and first.run_id
    assert steered.result == "steered" and steered.run_id == first.run_id
    assert runtime.steers == [(first.run_id, "be brief", "operator")]
    assert second.result == "submitted" and second.run_id != first.run_id
    assert runtime.inputs[0] == {"message": "hello", "history": []}
    assert runtime.inputs[1]["message"] == "again"
    assert history_of(runtime.inputs[1]) == [
        ("user", "hello"),
        ("steer", "be brief"),
        ("assistant", "echo:hello"),
    ]
    assert all("at" in entry for entry in runtime.inputs[1]["history"])


@pytest.mark.parametrize(
    "runtime",
    [ChatRuntime(), SteeringRuntime(supported=False), SteeringRuntime(refuse=True)],
    ids=["no-steer-runtime", "executor-unsupported", "refused"],
)
async def test_a_steer_that_cannot_be_sent_is_reported_and_starts_no_run(run_store, runtime):
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("hello"))
    await until(lambda: len(runtime.inputs) == 1)

    outcome = await sessions.post(
        session.session_id, message("stop", followup="steer", message_id="m-steer")
    )
    replay = await sessions.post(
        session.session_id, message("stop", followup="steer", message_id="m-steer")
    )
    runtime.gate.set()
    await settle(sessions)
    await sessions.post(session.session_id, message("next"))
    await settle(sessions)

    assert outcome.result == "steer_unavailable" and not outcome.run_id
    assert replay.result == "ignored" and replay.seq == outcome.seq
    assert [i["message"] for i in runtime.inputs] == ["hello", "next"]
    assert history_of(runtime.inputs[1]) == [("user", "hello"), ("assistant", "echo:hello")]
    turn = store.turns(session.session_id)[outcome.seq - 1]
    # 턴은 전달 전에 steer 로 남고 전달하지 못해 ignored 로 확정된다 (이력에 실리지 않는다)
    assert (turn.role, turn.state) == (TurnRole.STEER, TurnState.IGNORED)
    assert turn_view(turn)["ignored_by"] == IgnoreCause.FOLLOWUP


async def test_ignore_only_records_while_a_run_is_busy(run_store):
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    session = await sessions.create(GRAPH_TARGET)

    idle = await sessions.post(session.session_id, message("first", followup="ignore"))
    await settle(sessions)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("second"))
    await until(lambda: len(runtime.inputs) == 2)
    busy = await sessions.post(session.session_id, message("third", followup="ignore"))
    runtime.gate.set()
    await settle(sessions)

    assert idle.result == "submitted", "진행 중 run 이 없으면 followup 과 무관하게 낸다"
    assert busy.result == "ignored"
    assert [i["message"] for i in runtime.inputs] == ["first", "second"]
    turns = store.turns(session.session_id)
    assert turns[busy.seq - 1].state == TurnState.IGNORED
    assert turn_view(turns[busy.seq - 1])["ignored_by"] == "followup"
    # 무시되지 않은 턴에는 키가 없다 — 옛 응답 모양 그대로
    assert all("ignored_by" not in turn_view(t) for t in turns if t.state != TurnState.IGNORED)


# --- 2: 큐 ----------------------------------------------------------------------------


async def test_a_new_run_while_busy_is_queued_and_follows_the_run_end(run_store):
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()

    await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    queued = await sessions.post(session.session_id, message("two"))
    assert queued.result == "queued" and not queued.run_id
    assert len(runtime.inputs) == 1
    runtime.gate.set()
    await settle(sessions)

    assert [i["message"] for i in runtime.inputs] == ["one", "two"]
    assert history_of(runtime.inputs[1]) == [("user", "one"), ("assistant", "echo:one")]
    assert {t.state for t in store.turns(session.session_id)} == {TurnState.DONE}
    assert store.get(session.session_id).active_run == ""


async def test_a_message_queued_in_another_process_follows_the_run_end(tmp_path, run_store):
    path = str(tmp_path / "sessions.db")
    runtime = ChatRuntime()
    a = wired(runtime, run_store, SqliteSessionStore(path=path))
    b = wired(ChatRuntime(), run_store, SqliteSessionStore(path=path))
    session = await a.create(GRAPH_TARGET)
    runtime.gate.clear()

    await a.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    queued = await b.post(session.session_id, message("two"))
    runtime.gate.set()
    await settle(a, b)

    assert queued.result == "queued"
    assert [i["message"] for i in runtime.inputs] == ["one", "two"]


async def test_the_sweep_finishes_a_run_whose_process_died_before_release(tmp_path, run_store):
    """5(c) · 2 — 끝난 run 의 마무리를 다른 프로세스의 주기 확인이 대신하고 큐를 잇는다."""
    path = str(tmp_path / "sessions.db")
    saver = MemorySaver()
    mark_checkpointer_kind(
        saver, CheckpointerKind.POSTGRES
    )  # 두 프로세스가 같은 checkpoint 를 본다
    runtime_a, runtime_b = ChatRuntime(), ChatRuntime()
    # A 는 종료를 세션에 알리지 못하고 죽었다 — 훅이 없다
    a = wired(runtime_a, run_store, SqliteSessionStore(path=path), hook=False, checkpointer=saver)
    b = wired(runtime_b, run_store, SqliteSessionStore(path=path), checkpointer=saver)
    session = await a.create(GRAPH_TARGET)
    runtime_a.gate.clear()
    first = await a.post(session.session_id, message("one"))
    await until(lambda: len(runtime_a.inputs) == 1)
    await b.post(session.session_id, message("two"))
    runtime_a.gate.set()
    await settle(a, idle=False)
    assert b.store.get(session.session_id).active_run == first.run_id

    await b.sweep()
    await settle(b)

    assert [i["message"] for i in runtime_b.inputs] == ["two"]
    assert history_of(runtime_b.inputs[0]) == [("user", "one"), ("assistant", "echo:one")]


# --- 4: agent 대상 --------------------------------------------------------------------


class FakeDirect:
    """direct 디스패처 대역 — 입력을 기록하고 ``re:<text>`` 로 답한다."""

    def __init__(self) -> None:
        self.inputs: list[dict[str, Any]] = []
        self.count = 0

    def prepare(self, agent, task_input, config, *, deployment=None) -> DirectTask:
        self.count += 1
        request = make_task(
            run_id=f"direct-{self.count}", task_id=f"t-{self.count}", node_id=None, input=task_input
        )
        return DirectTask(request=request, agent=agent, client=None)  # type: ignore[arg-type]

    async def invoke(self, task: DirectTask) -> TaskResult:
        self.inputs.append(dict(task.request.input))
        return TaskResult.completed(
            task.request, output={"answer": f"re:{task.request.input['q']}"}
        )

    async def steer(self, run_id, text, *, by, steer_id=None) -> DirectSteerReceipt:
        return DirectSteerReceipt(task_id="t", agent=ECHO, supported=True)


async def test_an_agent_session_carries_history_and_records_the_reply_key():
    direct = FakeDirect()
    store = InMemorySessionStore()
    sessions = SessionService(store=store, direct=direct)  # type: ignore[arg-type]
    session = await sessions.create(
        SessionTarget(agent=ECHO, input_key="q", history_key="past", reply_key="answer")
    )

    first = await sessions.post(session.session_id, message("hi"))
    await settle(sessions)
    await sessions.post(session.session_id, message("more"))
    await settle(sessions)

    assert first.result == "submitted" and first.run_id == "direct-1"
    assert direct.inputs[0] == {"q": "hi", "past": []}
    assert [(e["role"], e["text"]) for e in direct.inputs[1]["past"]] == [
        ("user", "hi"),
        ("assistant", "re:hi"),
    ]
    reply = store.turns(session.session_id)[1]
    assert (reply.role, reply.message_id, reply.run_id) == (
        TurnRole.ASSISTANT,
        "reply:direct-1",
        "direct-1",
    )


# --- 5: 막히지 않는다 --------------------------------------------------------------------


async def test_a_permanent_submit_failure_ignores_the_turn_and_releases(run_store):
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    deployments = {"dep-1": ready()}
    sessions = wired(runtime, run_store, store, deployments=deployments)
    session = await sessions.create(GRAPH_TARGET)
    deployments["dep-1"] = DeploymentRecord(
        deployment_id="dep-1",
        graph=RESEARCH_PIPELINE,
        version="1.0.0",
        status=DeploymentStatus.FAILED,
    )

    with pytest.raises(AaestroError) as excinfo:
        await sessions.post(session.session_id, message("one"))

    assert excinfo.value.code == ErrorCode.NF_001
    turn = store.turns(session.session_id)[0]
    assert turn.state == TurnState.IGNORED
    assert turn_view(turn)["ignored_by"] == "submission"
    assert store.get(session.session_id).active_run == ""


async def test_a_retryable_submit_failure_requeues_and_the_sweep_resubmits(run_store, monkeypatch):
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    session = await sessions.create(GRAPH_TARGET)
    real_submit = sessions.runs.submit

    async def busy(*_args: Any, **_kwargs: Any) -> Any:
        raise AaestroError(
            category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="busy", retryable=True
        )

    monkeypatch.setattr(sessions.runs, "submit", busy)
    with pytest.raises(AaestroError):
        await sessions.post(session.session_id, message("one"))
    assert store.turns(session.session_id)[0].state == TurnState.QUEUED
    assert store.get(session.session_id).active_run == ""

    monkeypatch.setattr(sessions.runs, "submit", real_submit)
    await sessions.sweep()
    await settle(sessions)

    assert [i["message"] for i in runtime.inputs] == ["one"]


async def test_a_cancellation_between_claim_and_submit_releases_the_session(run_store, monkeypatch):
    store = InMemorySessionStore()
    sessions = wired(ChatRuntime(), run_store, store)
    session = await sessions.create(GRAPH_TARGET)
    entered = asyncio.Event()

    async def hangs(*_args: Any, **_kwargs: Any) -> Any:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(sessions.runs, "submit", hangs)
    posting = asyncio.create_task(sessions.post(session.session_id, message("one")))
    await entered.wait()
    posting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await posting

    turn = store.turns(session.session_id)[0]
    assert (turn.state, turn.run_id) == (TurnState.QUEUED, "")
    assert store.get(session.session_id).active_run == ""


async def test_the_sweep_releases_a_claim_without_a_record_after_the_grace(run_store):
    """5(b) — 잡고 기록 없이 죽은 세션은 유예가 지나면 풀리고 큐가 이어진다."""
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    clock = Clock()
    sessions = wired(runtime, run_store, store, clock=clock)
    session = await sessions.create(GRAPH_TARGET)
    sid = session.session_id
    store.append_turn(sid, TurnRole.USER, "lost", run_id="ghost", state=TurnState.SUBMITTED)
    store.append_turn(sid, TurnRole.USER, "waiting", state=TurnState.QUEUED)
    assert store.claim_active(sid, "ghost", now=clock.now)

    await sessions.sweep()
    assert store.get(sid).active_run == "ghost", "유예 안에서는 제출 중일 수 있다"

    clock.now += SESSION_CLAIM_GRACE_S + 1
    await sessions.sweep()
    await settle(sessions)

    assert [i["message"] for i in runtime.inputs] == ["lost", "waiting"]


# --- 6: 동시성 -------------------------------------------------------------------------


async def test_two_messages_at_once_submit_exactly_one_run(run_store):
    runtime = ChatRuntime()
    sessions = wired(runtime, run_store, InMemorySessionStore())
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()

    outcomes = await asyncio.gather(
        sessions.post(session.session_id, message("a")),
        sessions.post(session.session_id, message("b")),
    )
    await until(lambda: len(runtime.inputs) == 1)

    assert sorted(o.result for o in outcomes) == ["queued", "submitted"]
    assert len(run_store.list()) == 1
    runtime.gate.set()
    await settle(sessions)


async def test_two_processes_on_one_session_file_submit_exactly_one_run(tmp_path, run_store):
    path = str(tmp_path / "sessions.db")
    runtime_a, runtime_b = ChatRuntime(), ChatRuntime()
    a = wired(runtime_a, run_store, SqliteSessionStore(path=path))
    b = wired(runtime_b, run_store, SqliteSessionStore(path=path))
    session = await a.create(GRAPH_TARGET)
    runtime_a.gate.clear()
    runtime_b.gate.clear()

    outcomes = await asyncio.gather(
        a.post(session.session_id, message("a")), b.post(session.session_id, message("b"))
    )

    assert sorted(o.result for o in outcomes) == ["queued", "submitted"]
    assert len(run_store.list()) == 1
    runtime_a.gate.set()
    runtime_b.gate.set()
    await settle(a, b)


# --- 7: 로그 · 에러에 본문이 없다 --------------------------------------------------------


async def test_bodies_and_history_never_reach_the_logs(run_store, monkeypatch):
    runtime = SteeringRuntime()
    sessions = wired(runtime, run_store, InMemorySessionStore())
    session = await sessions.create(GRAPH_TARGET)

    with capture_logs() as logs:
        runtime.gate.clear()
        await sessions.post(session.session_id, message(f"{SECRET}-1"))
        await until(lambda: len(runtime.inputs) == 1)
        await sessions.post(session.session_id, message(f"{SECRET}-2", followup="steer"))
        await sessions.post(session.session_id, message(f"{SECRET}-3"))
        runtime.gate.set()
        await settle(sessions)

        async def refused(*_args: Any, **_kwargs: Any) -> Any:
            raise AaestroError(category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_002, message="x")

        monkeypatch.setattr(sessions.runs, "submit", refused)
        with pytest.raises(AaestroError):
            await sessions.post(session.session_id, message(f"{SECRET}-4"))

    assert len(runtime.inputs) == 2
    events = {entry["event"] for entry in logs}
    assert {"session message received", "session run submitted"} <= events
    assert SECRET not in repr(logs)


async def test_refused_messages_carry_no_received_values():
    sessions = SessionService(store=InMemorySessionStore(), direct=FakeDirect())  # type: ignore[arg-type]
    session = await sessions.create(SessionTarget(agent=ECHO, input_key="q"))
    app = create_app(SqliteRunStore(path=":memory:"), sessions=sessions)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://cp") as api:
        url = f"/v1/sessions/{session.session_id}/messages"
        nul = await api.post(url, json={"text": f"{SECRET}\x00"})
        long = await api.post(url, json={"text": SECRET * 2000})
        reserved = await api.post(url, json={"text": "x", "message_id": f"reply:{SECRET}"})
        issuer = await api.post(url, json={"text": "x", "by": f"{SECRET}\n"})
        extra = await api.post(url, json={"text": "x", "unknown": SECRET})
        bad_path = await api.post("/v1/sessions/%20bad%20/messages", json={"text": "x"})

    for response in (nul, long, reserved, issuer, extra, bad_path):
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "VAL_002"
        assert SECRET not in response.text
        assert "bad" not in json.dumps(response.json()["error"].get("details"))


# --- 8: 생성 거절 ----------------------------------------------------------------------


@pytest.mark.parametrize("field", ["input_key", "history_key"])
async def test_a_target_key_outside_the_graph_state_is_refused(run_store, field):
    sessions = wired(ChatRuntime(), run_store, InMemorySessionStore())
    target = GRAPH_TARGET.model_copy(update={field: "not_a_field"})

    with pytest.raises(AaestroError) as excinfo:
        await sessions.create(target)

    assert excinfo.value.code == ErrorCode.VAL_002
    assert excinfo.value.details == {"field": f"target.{field}", "reason": "not_a_state_field"}
    assert sessions.store.list() == []


async def test_graph_creation_resolves_the_single_ready_deployment(run_store):
    other = DeploymentRecord(
        deployment_id="dep-2",
        graph=RESEARCH_PIPELINE,
        version="1.0.0",
        status=DeploymentStatus.READY,
    )
    none = wired(ChatRuntime(), run_store, InMemorySessionStore(), deployments={})
    several = wired(
        ChatRuntime(),
        run_store,
        InMemorySessionStore(),
        deployments={"dep-1": ready(), "dep-2": other},
    )
    sole = wired(ChatRuntime(), run_store, InMemorySessionStore())

    with pytest.raises(AaestroError) as missing:
        await none.create(GRAPH_TARGET)
    with pytest.raises(AaestroError) as ambiguous:
        await several.create(GRAPH_TARGET)
    chosen = await several.create(GRAPH_TARGET.model_copy(update={"deployment": "dep-2"}))
    created = await sole.create(GRAPH_TARGET)

    assert missing.value.code == ErrorCode.NF_001
    assert ambiguous.value.code == ErrorCode.RT_010
    assert chosen.target["deployment"] == "dep-2"
    assert created.target["deployment"] == "dep-1"
    assert (created.owner, str(created.created_by)) == ("@operator", "operator")


async def test_a_target_without_its_surface_is_refused():
    sessions = SessionService(store=InMemorySessionStore())

    for target in (GRAPH_TARGET, SessionTarget(agent=ECHO, input_key="q")):
        with pytest.raises(AaestroError) as excinfo:
            await sessions.create(target)
        assert excinfo.value.code == ErrorCode.NF_001


@pytest.mark.parametrize(
    "target",
    [
        {"input_key": "q"},
        {"graph": RESEARCH_PIPELINE, "agent": ECHO, "input_key": "q"},
        {"graph": RESEARCH_PIPELINE, "input_key": "q", "reply_key": "r"},
        {"agent": ECHO, "input_key": "q", "result_key": "r"},
        {"agent": ECHO, "input_key": "q", "extra": 1},
    ],
)
def test_malformed_targets_are_refused(target):
    with pytest.raises(ValueError, match="validation"):
        SessionTarget.model_validate(target)


# --- HTTP 표면 --------------------------------------------------------------------------


async def test_the_session_routes_create_list_show_post_and_close():
    sessions = SessionService(store=InMemorySessionStore(), direct=FakeDirect())  # type: ignore[arg-type]
    app = create_app(SqliteRunStore(path=":memory:"), sessions=sessions)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://cp") as api:
        created = await api.post(
            "/v1/sessions",
            json={"target": {"agent": ECHO, "input_key": "q", "reply_key": "answer"}},
        )
        sid = created.json()["session_id"]
        posted = await api.post(f"/v1/sessions/{sid}/messages", json={"text": "hi"})
        await settle(sessions)
        listed = await api.get("/v1/sessions", params={"status": "open"})
        bad_status = await api.get("/v1/sessions", params={"status": SECRET})
        shown = await api.get(f"/v1/sessions/{sid}")
        closed = await api.post(f"/v1/sessions/{sid}/close")
        again = await api.post(f"/v1/sessions/{sid}/close")
        late = await api.post(f"/v1/sessions/{sid}/messages", json={"text": "late"})
        unknown = await api.get("/v1/sessions/01mahhb0e4j6r9zyyk12jnj3wz")

    assert created.status_code == 201, created.text
    assert created.json()["owner"] == "@operator" and created.json()["status"] == "open"
    assert posted.status_code == 202, posted.text
    assert posted.json() == {
        "session_id": sid,
        "seq": 1,
        "result": "submitted",
        "run_id": "direct-1",
    }
    assert [s["session_id"] for s in listed.json()["sessions"]] == [sid]
    assert bad_status.status_code == 400 and SECRET not in bad_status.text
    turns = shown.json()["turns"]
    assert [(t["role"], t["text"], t["state"]) for t in turns] == [
        ("user", "hi", "done"),
        ("assistant", "re:hi", "done"),
    ]
    assert closed.status_code == 200 and closed.json()["status"] == "closed"
    assert again.status_code == 409 and again.json()["error"]["code"] == "GRAPH_006"
    assert late.status_code == 409 and late.json()["error"]["code"] == "GRAPH_006"
    assert unknown.status_code == 404 and unknown.json()["error"]["code"] == "NF_001"


async def test_a_channel_session_submits_channel_runs_the_channel_token_can_read(run_store):
    """채널이 만든 세션의 run 은 ``submitted_by="channel"`` — #1080 의 run 범위를 그대로 지난다."""
    sessions = wired(ChatRuntime(), run_store, InMemorySessionStore())
    channel = await sessions.create(GRAPH_TARGET, created_by=SessionCreator.CHANNEL)
    operator = await sessions.create(GRAPH_TARGET)

    from_channel = await sessions.post(channel.session_id, message("hi"))
    from_operator = await sessions.post(operator.session_id, message("hi"))
    await settle(sessions)

    channel_run = run_store.get(from_channel.run_id)
    operator_run = run_store.get(from_operator.run_id)
    assert channel_run is not None and operator_run is not None
    assert (channel_run.submitted_by, channel_run.session_id) == ("channel", channel.session_id)
    assert operator_run.submitted_by == "operator"
    app = create_app(
        run_store, token="op", channel_token="ch", runs=sessions.runs, sessions=sessions
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://cp") as api:
        mine = await api.get(
            f"/v1/runs/{from_channel.run_id}", headers={"authorization": "Bearer ch"}
        )
        theirs = await api.get(
            f"/v1/runs/{from_operator.run_id}", headers={"authorization": "Bearer ch"}
        )
    assert mine.status_code == 200, mine.text
    assert theirs.status_code == 401


async def test_a_duplicate_message_id_does_nothing_and_answers_with_its_state():
    direct = FakeDirect()
    sessions = SessionService(store=InMemorySessionStore(), direct=direct)  # type: ignore[arg-type]
    session = await sessions.create(SessionTarget(agent=ECHO, input_key="q"))

    first = await sessions.post(session.session_id, message("hi", message_id="m-1"))
    await settle(sessions)
    again = await sessions.post(session.session_id, message("hi", message_id="m-1"))

    assert first.result == again.result == "submitted"
    assert again.seq == first.seq
    assert direct.count == 1


async def test_carry_contention_past_the_retry_cap_is_a_retryable_graph_006(run_store, monkeypatch):
    """재시도 상한 소진은 사슬 끝을 본 것이 아니다 — 접수 없음의 증명이 아니므로 retryable 이다."""
    store = InMemorySessionStore()
    sessions = wired(ChatRuntime(), run_store, store)
    session = await sessions.create(GRAPH_TARGET)

    async def carried(_old: Any) -> bool:
        return True  # 넘겼다고 답하지만 다시 읽으면 열려 있다 — 경합이 끝나지 않는 경우

    monkeypatch.setattr(sessions, "_quiet", lambda _s: True)
    monkeypatch.setattr(sessions, "_carry", carried)
    with pytest.raises(AaestroError) as excinfo:
        await sessions.post(session.session_id, message("one"))

    assert excinfo.value.code == ErrorCode.GRAPH_006
    assert excinfo.value.retryable
    assert excinfo.value.details["reason"] == "contended"
    assert store.turns(session.session_id) == []


async def test_a_closed_session_without_successor_is_a_permanent_graph_006(run_store):
    """사슬 끝까지 본 닫힘은 증명이다 — 영구이고 사유가 closed 다 (게이트웨이가 새 세션을 연다)."""
    sessions = wired(ChatRuntime(), run_store, InMemorySessionStore())
    session = await sessions.create(GRAPH_TARGET)
    await sessions.close_session(session.session_id)

    with pytest.raises(AaestroError) as excinfo:
        await sessions.post(session.session_id, message("one"))

    assert (excinfo.value.code, excinfo.value.retryable) == (ErrorCode.GRAPH_006, False)
    assert excinfo.value.details["reason"] == "closed"


async def test_close_drops_the_queue_but_not_the_running_run(run_store):
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    await sessions.post(session.session_id, message("two"))

    closed = await sessions.close_session(session.session_id)
    runtime.gate.set()
    await settle(sessions)

    assert str(closed.status) == "closed"
    assert [i["message"] for i in runtime.inputs] == ["one"]
    dropped = store.turns(session.session_id)[1]
    assert dropped.state == TurnState.IGNORED
    assert turn_view(dropped)["ignored_by"] == "submission"


async def test_close_cancels_the_direct_runs_it_owns():
    class Slow(FakeDirect):
        async def invoke(self, task):
            await asyncio.Event().wait()

    sessions = SessionService(store=InMemorySessionStore(), direct=Slow())  # type: ignore[arg-type]
    session = await sessions.create(SessionTarget(agent=ECHO, input_key="q"))
    await sessions.open()
    await sessions.post(session.session_id, message("hi"))
    owned = list(sessions.tasks.values())

    await sessions.close()

    assert owned and all(task.cancelled() for task in owned)
    assert sessions.tasks == {}


# --- 주기 확인 · 수명 --------------------------------------------------------------------


async def test_open_runs_the_sweep_periodically(run_store):
    """주기 태스크가 없으면 다른 프로세스가 놓친 세션이 영원히 막힌다."""
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    clock = Clock()
    delays: list[float] = []
    parked = asyncio.Event()

    async def sleep(delay: float) -> None:
        delays.append(delay)
        await parked.wait()

    sessions = wired(runtime, run_store, store, clock=clock)
    sessions.sleep = sleep
    session = await sessions.create(GRAPH_TARGET)
    store.append_turn(
        session.session_id, TurnRole.USER, "lost", run_id="ghost", state=TurnState.SUBMITTED
    )
    assert store.claim_active(session.session_id, "ghost", now=clock.now)
    clock.now += SESSION_CLAIM_GRACE_S + 1

    await sessions.open()
    await until(lambda: bool(delays))
    await settle(sessions)
    await sessions.close()

    assert delays == [SESSION_SWEEP_INTERVAL_S]
    assert [i["message"] for i in runtime.inputs] == ["lost"]


async def test_the_app_lifespan_opens_and_closes_the_sessions():
    sessions = SessionService(store=InMemorySessionStore())
    app = create_app(SqliteRunStore(path=":memory:"), sessions=sessions)

    async with app.router.lifespan_context(app):
        running = sessions._sweeper  # noqa: SLF001 — 수명 배선만 본다
        assert running is not None and not running.done()

    assert running.cancelled()


# --- 피드백 1회차 ----------------------------------------------------------------------


async def test_a_submit_that_fails_after_the_run_started_keeps_the_session_on_it(
    run_store, monkeypatch
):
    """제출 끝의 기록 읽기만 실패해도 run 은 떴다 — 놓으면 같은 턴이 두 번째 run 이 된다."""
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    session = await sessions.create(GRAPH_TARGET)
    real_record = RunService._record  # noqa: SLF001 — 그 읽기 하나만 실패시킨다
    failed: list[str] = []

    def flaky(self: RunService, run_id: str, topology: Any) -> Any:
        if not failed:
            failed.append(run_id)
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x", retryable=True
            )
        return real_record(self, run_id, topology)

    monkeypatch.setattr(RunService, "_record", flaky)
    runtime.gate.clear()

    outcome = await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    held = store.get(session.session_id).active_run
    await sessions.sweep()
    runtime.gate.set()
    await settle(sessions)

    assert outcome.result == "submitted" and outcome.run_id == failed[0]
    assert held == failed[0]
    assert len(run_store.list()) == 1
    assert [i["message"] for i in runtime.inputs] == ["one"]
    assert store.turns(session.session_id)[0].state == TurnState.DONE


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_append_turn_requiring_an_open_session_refuses_a_closed_one(tmp_path, kind):
    from aaestro.orchestrator.sessions import SessionCreator, SessionRecord

    store = (
        InMemorySessionStore()
        if kind == "memory"
        else SqliteSessionStore(path=str(tmp_path / "s.db"))
    )
    store.create(
        SessionRecord(
            session_id="s-1",
            owner="@operator",
            created_by=SessionCreator.OPERATOR,
            target={"agent": ECHO, "input_key": "q"},
            created_at=1.0,
            last_activity=1.0,
        )
    )
    assert store.close_session("s-1", now=2.0)

    refused = store.append_turn("s-1", TurnRole.USER, "late", require_open=True)
    reply = store.append_turn("s-1", TurnRole.ASSISTANT, "done", message_id="reply:r-1")

    assert refused is False
    assert reply is not None and reply is not False and reply[1]
    assert [t.text for t in store.turns("s-1")] == ["done"]


async def test_a_close_between_the_open_check_and_the_append_is_refused(monkeypatch):
    """열린 상태를 읽은 뒤 닫히면 409 — 닫힌 세션에 queued 턴이 붙어 수락되지 않는다."""
    store = InMemorySessionStore()
    sessions = SessionService(store=store, direct=FakeDirect())  # type: ignore[arg-type]
    session = await sessions.create(SessionTarget(agent=ECHO, input_key="q"))
    real_get = sessions.get

    async def get_then_close(session_id: str):
        found = await real_get(session_id)
        store.close_session(session_id, now=2.0)  # 읽은 직후 다른 요청이 닫는다
        monkeypatch.setattr(sessions, "get", real_get)
        return found

    monkeypatch.setattr(sessions, "get", get_then_close)

    with pytest.raises(AaestroError) as excinfo:
        await sessions.post(session.session_id, message("late"))

    assert excinfo.value.code == ErrorCode.GRAPH_006
    assert store.turns(session.session_id) == []


@pytest.mark.parametrize(
    "target",
    [
        {"agent": ECHO, "input_key": "q", "history_key": "q"},
        {"graph": RESEARCH_PIPELINE, "input_key": "message", "history_key": "message"},
    ],
    ids=["agent", "graph"],
)
async def test_a_history_key_equal_to_the_input_key_is_refused(target):
    sessions = SessionService(store=InMemorySessionStore(), direct=FakeDirect())  # type: ignore[arg-type]
    app = create_app(SqliteRunStore(path=":memory:"), sessions=sessions)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://cp") as api:
        response = await api.post("/v1/sessions", json={"target": target})

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "VAL_002"
    assert sessions.store.list() == []


# --- PR #1194 리뷰 (A · F) ----------------------------------------------------------------


async def test_concurrent_steers_with_one_message_id_are_delivered_once(run_store):
    """A — 같은 message_id 의 동시 요청 둘이 둘 다 조회를 지나 지시를 두 번 보내지 않는다."""
    runtime = SteeringRuntime()
    sessions = wired(runtime, run_store, InMemorySessionStore())
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("hello"))
    await until(lambda: len(runtime.inputs) == 1)

    outcomes = await asyncio.gather(
        *(
            sessions.post(session.session_id, message("brief", followup="steer", message_id="m-1"))
            for _ in range(2)
        )
    )
    runtime.gate.set()
    await settle(sessions)

    assert len(runtime.steers) == 1
    assert {o.seq for o in outcomes} == {outcomes[0].seq}
    assert {o.result for o in outcomes} == {"steered"}


async def test_a_retry_after_a_cancelled_steer_does_not_deliver_it_again(run_store):
    """A — 전달 도중 끊긴 요청을 같은 message_id 로 다시 보내도 두 번 전달하지 않는다."""
    runtime = SteeringRuntime()
    sessions = wired(runtime, run_store, InMemorySessionStore())
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("hello"))
    await until(lambda: len(runtime.inputs) == 1)
    runtime.steer_gate.clear()

    first = asyncio.create_task(
        sessions.post(session.session_id, message("brief", followup="steer", message_id="m-1"))
    )
    await runtime.steering.wait()
    first.cancel()
    # 취소된 요청도 전달 결과를 기록한 뒤에 끝난다 (#1197) — 전달을 끝내야 취소가 올라온다
    runtime.steer_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    retry = await sessions.post(
        session.session_id, message("brief", followup="steer", message_id="m-1")
    )
    runtime.gate.set()
    await settle(sessions)

    assert len(runtime.steers) == 1
    assert retry.seq == 2


async def test_a_steer_carries_a_stable_steer_id_derived_from_the_message(run_store):
    """A — 전달에 메시지에서 유도한 같은 steer_id 를 싣는다 (에이전트가 중복을 거절한다)."""
    from aaestro.core.identifiers import identifier_problem

    runtime = SteeringRuntime()
    sessions = wired(runtime, run_store, InMemorySessionStore())
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("hello"))
    await until(lambda: len(runtime.inputs) == 1)

    await sessions.post(session.session_id, message("a", followup="steer", message_id="m-1"))
    await sessions.post(session.session_id, message("b", followup="steer"))
    runtime.gate.set()
    await settle(sessions)

    keyed, unkeyed = runtime.steer_ids
    assert keyed is not None and identifier_problem(keyed) is None
    assert "/" not in keyed and keyed not in (".", "..")
    assert keyed == sessions.steer_id_for(session.session_id, "m-1")
    assert unkeyed is None


def ticking(sessions: SessionService, *, clock: Clock | None = None) -> asyncio.Event:
    """전달 중 steer 를 기다리는 sleep 대역 — 기다림을 알리고, ``clock`` 이면 마감을 넘긴다."""
    waiting = asyncio.Event()
    ticks = 0

    async def tick(_delay: float) -> None:
        nonlocal ticks
        ticks += 1
        if ticks > 1000:  # 끝나지 않는 기다림을 멈춤 대신 실패로 드러낸다
            raise AssertionError("the delivering steer was never resolved")
        waiting.set()
        if clock is not None:
            clock.now += STEER_DELIVERY_DEADLINE_S + 1
        await asyncio.sleep(0)

    sessions.sleep = tick
    return waiting


async def _steer_while_the_run_ends(
    runtime: SteeringRuntime, sessions: SessionService
) -> tuple[str, MessageOutcome]:
    """run "one" 이 도는 중 "two" 를 큐에 두고 steer 를 보낸다 — 전달이 멈춘 사이 run 이 끝나고
    다음 run 의 제출이 확정을 기다리는지 본 뒤 전달을 끝낸다."""
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    await sessions.post(session.session_id, message("two"))
    runtime.steer_gate.clear()
    waiting = ticking(sessions)

    steering = asyncio.create_task(
        sessions.post(session.session_id, message("brief", followup="steer"))
    )
    await runtime.steering.wait()
    runtime.gate.set()  # 전달이 확정되기 전에 run 이 끝난다
    await until(waiting.is_set)  # 다음 run 의 제출이 확정을 기다린다
    assert len(runtime.inputs) == 1
    runtime.steer_gate.set()
    outcome = await steering
    await settle(sessions)
    return session.session_id, outcome


async def test_a_steer_accepted_while_the_run_ends_reaches_the_next_history(run_store):
    """F — 전달하는 사이 run 이 끝나면 다음 run 의 제출이 확정을 기다려 접수된 steer 를 싣는다."""
    runtime = SteeringRuntime()
    sessions = wired(runtime, run_store, InMemorySessionStore())

    _, outcome = await _steer_while_the_run_ends(runtime, sessions)

    assert outcome.result == "steered"
    assert ("steer", "brief") in history_of(runtime.inputs[1])


# --- #1197: 전달에 실패하는 steer 의 창 -------------------------------------------------


async def test_steer_delivery_fails_after_the_next_run_is_assembled_keeps_it_out_of_history(
    run_store,
):
    """#1197 — 전달이 멈춘 사이 run 이 끝나고 그 뒤 전달이 실패하면 지시는 다음 이력에 없다."""
    runtime = SteeringRuntime(supported=False)
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)

    sid, outcome = await _steer_while_the_run_ends(runtime, sessions)

    assert outcome.result == "steer_unavailable"
    assert store.turns(sid)[outcome.seq - 1].state == TurnState.IGNORED
    assert ("steer", "brief") not in history_of(runtime.inputs[1])


@pytest.mark.parametrize(
    ("supported", "state", "carried"),
    [(False, TurnState.IGNORED, False), (True, TurnState.STEERED, True)],
    ids=["delivery-fails", "delivery-accepted"],
)
async def test_steer_cancelled_mid_delivery_records_the_delivery_result(
    run_store, supported, state, carried
):
    """#1197 — 요청이 전달 도중 취소돼도 전달 결과대로 확정하고 취소를 올린다."""
    runtime = SteeringRuntime(supported=supported)
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    runtime.steer_gate.clear()

    steering = asyncio.create_task(
        sessions.post(session.session_id, message("brief", followup="steer"))
    )
    await runtime.steering.wait()
    steering.cancel()
    runtime.steer_gate.set()
    with pytest.raises(asyncio.CancelledError):
        await steering
    steer = next(t for t in store.turns(session.session_id) if t.role == TurnRole.STEER)
    assert steer.state == state
    runtime.gate.set()
    await settle(sessions)
    await sessions.post(session.session_id, message("two"))
    await settle(sessions)
    await sessions.post(session.session_id, message("three"))
    await settle(sessions)

    assert not sessions.deliveries
    for later in runtime.inputs[1:]:
        assert (("steer", "brief") in history_of(later)) is carried


async def test_a_delivering_steer_left_by_a_dead_process_expires_before_the_next_run(run_store):
    """#1197 — delivering 만 남기고 죽은 프로세스 — 다음 run 이 마감 뒤 ignored 로 확정하고 낸다."""
    clock = Clock()
    runtime = ChatRuntime()
    store = InMemorySessionStore(clock=clock)
    sessions = wired(runtime, run_store, store, clock=clock)
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    first = await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    await sessions.post(session.session_id, message("two"))
    # 전달 호출 없이 턴만 남긴다 — 확정하기 전에 죽은 프로세스
    store.append_turn(
        session.session_id,
        TurnRole.STEER,
        "brief",
        run_id=first.run_id,
        state=TurnState.DELIVERING,
    )
    waiting = ticking(sessions, clock=clock)

    runtime.gate.set()
    await settle(sessions)

    assert waiting.is_set()
    steer = store.turns(session.session_id)[2]
    assert (steer.state, steer.ignored_by) == (TurnState.IGNORED, IgnoreCause.FOLLOWUP)
    assert [i["message"] for i in runtime.inputs] == ["one", "two"]
    assert ("steer", "brief") not in history_of(runtime.inputs[1])


async def test_sweep_expires_overdue_delivering_steers_also_in_closed_sessions():
    """#1197 — 주기 확인도 마감이 지난 delivering 턴을 ignored 로 확정한다 (닫힌 세션 포함)."""
    clock = Clock()
    store = InMemorySessionStore(clock=clock)
    sessions = SessionService(store=store, clock=clock)
    record = SessionRecord(
        session_id="s-1",
        owner="operator",
        created_by=SessionCreator.OPERATOR,
        target={"agent": ECHO, "input_key": "q"},
        created_at=clock.now,
        last_activity=clock.now,
    )
    store.create(record)
    store.append_turn("s-1", TurnRole.STEER, "old", state=TurnState.DELIVERING)
    store.close_session("s-1", now=clock.now)
    clock.now += STEER_DELIVERY_DEADLINE_S + 1
    store.create(dataclasses.replace(record, session_id="s-2"))
    store.append_turn("s-2", TurnRole.STEER, "fresh", state=TurnState.DELIVERING)

    await sessions.sweep()

    old, fresh = store.turns("s-1")[0], store.turns("s-2")[0]
    assert (old.state, old.ignored_by) == (TurnState.IGNORED, IgnoreCause.FOLLOWUP)
    assert fresh.state == TurnState.DELIVERING


async def test_a_steer_already_resolved_is_not_overwritten_by_the_deadline():
    """#1197 — 마감 확정은 조건부다 — 그 사이 steered 로 확정된 턴은 건드리지 않는다."""
    clock = Clock()
    store = InMemorySessionStore(clock=clock)
    sessions = SessionService(store=store, clock=clock)
    store.create(
        SessionRecord(
            session_id="s-1",
            owner="operator",
            created_by=SessionCreator.OPERATOR,
            target={"agent": ECHO, "input_key": "q"},
            created_at=clock.now,
            last_activity=clock.now,
        )
    )
    store.append_turn("s-1", TurnRole.STEER, "brief", state=TurnState.DELIVERING)
    stale = store.turns("s-1")
    store.set_turn_state("s-1", 1, TurnState.STEERED, expect=TurnState.DELIVERING)
    clock.now += STEER_DELIVERY_DEADLINE_S + 1

    assert await sessions._expire_steers(stale, now=clock.now) == []
    assert store.turns("s-1")[0].state == TurnState.STEERED


async def test_a_delivering_steer_reads_as_steered_outside(run_store):
    """#1197 — 전달 중은 내부 상태다 — post 결과 · 재전송 · 턴 조회 모두 steered 로 보인다."""
    runtime = SteeringRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    runtime.steer_gate.clear()

    steering = asyncio.create_task(
        sessions.post(session.session_id, message("brief", followup="steer", message_id="m-1"))
    )
    await runtime.steering.wait()
    replay = await sessions.post(
        session.session_id, message("brief", followup="steer", message_id="m-1")
    )
    turn = store.turns(session.session_id)[replay.seq - 1]
    view = turn_view(turn)
    runtime.steer_gate.set()
    outcome = await steering
    runtime.gate.set()
    await settle(sessions)

    assert turn.state == TurnState.DELIVERING
    assert view["state"] == "steered" and "ignored_by" not in view
    assert replay.result == "steered" and replay.run_id
    assert outcome.result == "steered" and outcome.seq == replay.seq
    assert len(runtime.steers) == 1


async def test_two_services_on_one_store_deliver_one_steer_once(run_store):
    """#1197 — 같은 저장소의 두 서비스가 같은 지시를 동시에 받아도 전달은 한 번이다."""
    runtime = SteeringRuntime()
    sessions = wired(runtime, run_store, InMemorySessionStore())
    other = SessionService(store=sessions.store, runs=sessions.runs, clock=sessions.clock)
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)

    outcomes = await asyncio.gather(
        *(
            s.post(session.session_id, message("brief", followup="steer", message_id="m-1"))
            for s in (sessions, other)
        )
    )
    runtime.gate.set()
    await settle(sessions, other)

    assert len(runtime.steers) == 1
    assert {o.result for o in outcomes} == {"steered"}
    assert outcomes[0].seq == outcomes[1].seq


def test_history_leaves_out_delivering_steers_for_every_reader():
    """#1197 — 이력 조립 (`_ordered`) 이 delivering 을 싣지 않는다 — 새 run 입력 · 이어받기 발췌 ·
    닫기 요약 · 창 접기가 모두 이 한 곳을 쓴다 (이어받기 발췌는 확정을 기다리지 않는다)."""
    from aaestro.orchestrator.session_runs import _history

    store = InMemorySessionStore()
    store.create(
        SessionRecord(
            session_id="s-1",
            owner="operator",
            created_by=SessionCreator.OPERATOR,
            target={"agent": ECHO, "input_key": "q"},
            created_at=1.0,
            last_activity=1.0,
        )
    )
    store.append_turn("s-1", TurnRole.USER, "one", run_id="r-1", state=TurnState.DONE)
    store.append_turn("s-1", TurnRole.STEER, "pending", run_id="r-1", state=TurnState.DELIVERING)
    store.append_turn("s-1", TurnRole.STEER, "taken", run_id="r-1", state=TurnState.STEERED)

    entries = _history(store.turns("s-1"), before=float("inf"))

    assert [(e["role"], e["text"]) for e in entries] == [("user", "one"), ("steer", "taken")]


async def _one_running(runtime: ChatRuntime, sessions: SessionService) -> tuple[str, str]:
    """run "one" 을 붙잡아 둔 세션 — (세션 id, run id)."""
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    first = await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    return session.session_id, first.run_id


async def test_a_steer_cancelled_while_its_turn_is_stored_is_still_delivered_once(run_store):
    """#1197 qa 1 — 턴을 남기는 도중 취소돼도 새 턴이면 전달 · 확정한 뒤 취소를 올린다."""
    runtime = SteeringRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    sid, _ = await _one_running(runtime, sessions)
    entered, release = threading.Event(), threading.Event()
    real = store.append_turn

    def slow_append(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("state") == TurnState.DELIVERING:
            entered.set()
            release.wait(5)
        return real(*args, **kwargs)

    store.append_turn = slow_append  # type: ignore[method-assign]
    first = asyncio.create_task(
        sessions.post(sid, message("brief", followup="steer", message_id="m-1"))
    )
    await asyncio.to_thread(entered.wait, 5)
    first.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    store.append_turn = real  # type: ignore[method-assign]
    steer = next(t for t in store.turns(sid) if t.role == TurnRole.STEER)
    retry = await sessions.post(sid, message("brief", followup="steer", message_id="m-1"))
    runtime.gate.set()
    await settle(sessions)

    assert steer.state == TurnState.STEERED
    assert retry.result == "steered" and retry.seq == steer.seq
    assert len(runtime.steers) == 1


async def test_a_steer_delivery_over_the_total_limit_is_settled_ignored(run_store, monkeypatch):
    """#1197 qa 2 — 전달 호출의 총 시간이 상한을 넘으면 결과를 모르므로 ignored 로 정한다."""
    monkeypatch.setattr(session_runs, "STEER_DELIVERY_TIMEOUT_S", 0)
    runtime = SteeringRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    sid, _ = await _one_running(runtime, sessions)
    runtime.steer_gate.clear()  # 전달 호출이 돌아오지 않는다

    try:
        with capture_logs() as logs:
            steering = asyncio.create_task(sessions.post(sid, message("brief", followup="steer")))
            await until(steering.done)
        outcome = steering.result()
    finally:
        runtime.steer_gate.set()
        runtime.gate.set()
        await settle(sessions)

    assert outcome.result == "steer_unavailable"
    steer = store.turns(sid)[outcome.seq - 1]
    assert (steer.state, steer.ignored_by) == (TurnState.IGNORED, IgnoreCause.FOLLOWUP)
    assert any(e["event"] == "session steer delivery timed out" for e in logs)


async def test_the_sweep_defers_a_session_with_a_live_delivering_steer_instead_of_waiting(
    run_store,
):
    """#1197 qa 4 — 주기 확인은 살아 있는 전달을 기다리지 않고 미루고, 마감 뒤 주기에 잇는다."""
    clock = Clock()
    runtime = ChatRuntime()
    store = InMemorySessionStore(clock=clock)
    sessions = wired(runtime, run_store, store, clock=clock)
    slept: list[float] = []

    async def record(delay: float) -> None:
        slept.append(delay)
        await asyncio.sleep(0)

    sessions.sleep = record
    session = await sessions.create(GRAPH_TARGET)
    sid = session.session_id
    store.append_turn(sid, TurnRole.STEER, "brief", state=TurnState.DELIVERING)
    store.append_turn(sid, TurnRole.USER, "two", state=TurnState.QUEUED)

    await sessions.sweep()

    assert slept == []
    assert store.turns(sid)[1].state == TurnState.QUEUED
    assert runtime.inputs == []

    clock.now += STEER_DELIVERY_DEADLINE_S + 1
    await sessions.sweep()
    await settle(sessions)

    assert store.turns(sid)[0].state == TurnState.IGNORED
    assert [i["message"] for i in runtime.inputs] == ["two"]
    assert ("steer", "brief") not in history_of(runtime.inputs[0])


@pytest.mark.parametrize("path", ["graph_ended_elsewhere", "unfinished_direct", "replied_direct"])
async def test_the_sweeps_check_of_an_active_run_defers_a_live_delivering_steer(run_store, path):
    """#1197 qa B — 주기 확인이 run 을 마무리하는 세 경로도 전달 중 steer 를 기다리지 않는다."""
    store = (
        InMemorySessionStore()
    )  # 저장소는 벽시계, 서비스는 1000.0 — 마감이 오지 않는 살아 있는 전달
    direct = FakeDirect()
    if path == "graph_ended_elsewhere":
        runtime = ChatRuntime()
        # 종료 훅 없이 — 다른 프로세스가 구동해 끝난 run 처럼 세션이 그 run 을 쥔 채 남는다
        sessions = wired(runtime, run_store, store, hook=False)
        session = await sessions.create(GRAPH_TARGET)
        run_id = (await sessions.post(session.session_id, message("one"))).run_id
        await settle(sessions, idle=False)
        inputs: list[dict[str, Any]] = runtime.inputs
    else:
        sessions = SessionService(store=store, direct=direct)  # type: ignore[arg-type]
        session = await sessions.create(
            SessionTarget(agent=ECHO, input_key="q", history_key="past", reply_key="answer")
        )
        run_id = "direct-9"
        assert store.claim_active(session.session_id, run_id, now=sessions.clock())
        if path == "unfinished_direct":
            sessions._unfinished[run_id] = (session.session_id, {})
        else:
            store.append_turn(
                session.session_id,
                TurnRole.ASSISTANT,
                "re:one",
                message_id=f"reply:{run_id}",
                run_id=run_id,
            )
        inputs = direct.inputs
    sid = session.session_id
    submitted = len(inputs)
    store.append_turn(sid, TurnRole.STEER, "brief", run_id=run_id, state=TurnState.DELIVERING)
    queued = store.append_turn(sid, TurnRole.USER, "two", state=TurnState.QUEUED)
    assert queued
    slept: list[float] = []

    async def record(delay: float) -> None:
        slept.append(delay)
        await asyncio.sleep(0)

    sessions.sleep = record

    await sessions.sweep()

    assert slept == []
    assert store.get(sid).active_run == ""  # 마무리는 했다 — 다음 run 제출만 미뤘다
    assert store.turns(sid)[queued[0].seq - 1].state == TurnState.QUEUED
    assert len(inputs) == submitted


async def test_a_wait_whose_clocks_disagree_ends_after_its_round_cap(run_store):
    """#1197 qa 5 — 두 시계가 어긋나 마감이 오지 않아도 기다림은 반복 상한에서 끝난다."""
    runtime = ChatRuntime()
    store = (
        InMemorySessionStore()
    )  # 저장소는 벽시계, 서비스는 1000.0 에 멈춘 시계 — 마감이 오지 않는다
    sessions = wired(runtime, run_store, store)
    rounds = 0

    async def count(_delay: float) -> None:
        nonlocal rounds
        rounds += 1
        if rounds > 1000:
            raise AssertionError("the wait never ended")
        await asyncio.sleep(0)

    sessions.sleep = count
    sid, run_id = await _one_running(runtime, sessions)
    await sessions.post(sid, message("two"))
    store.append_turn(sid, TurnRole.STEER, "brief", run_id=run_id, state=TurnState.DELIVERING)

    with capture_logs() as logs:
        runtime.gate.set()
        await settle(sessions)

    assert rounds == STEER_WAIT_ROUNDS
    assert [i["message"] for i in runtime.inputs] == ["one", "two"]
    assert ("steer", "brief") not in history_of(runtime.inputs[1])
    assert store.turns(sid)[2].state == TurnState.DELIVERING
    assert any(e["event"] == "session steer wait gave up, going on without it" for e in logs)


async def test_the_closing_summary_waits_for_a_delivering_steer_and_carries_it():
    """#1197 qa 6a — 닫힌 세션의 요약은 전달 중 steer 의 확정을 기다려 접수된 것을 싣는다."""
    clock = Clock()
    store = InMemorySessionStore(clock=clock)
    sessions = SessionService(store=store, direct=FakeDirect(), clock=clock)  # type: ignore[arg-type]
    store.create(
        SessionRecord(
            session_id="s-1",
            owner="operator",
            created_by=SessionCreator.OPERATOR,
            target={
                "agent": ECHO,
                "input_key": "q",
                "history_key": "past",
                "compactor": ECHO,
                "compactor_template": "summarize",
            },
            created_at=clock.now,
            last_activity=clock.now,
        )
    )
    store.append_turn("s-1", TurnRole.USER, "one", run_id="r-1", state=TurnState.DONE)
    store.append_turn("s-1", TurnRole.STEER, "brief", run_id="r-1", state=TurnState.DELIVERING)
    store.close_session("s-1", now=clock.now)
    summarized: list[list[tuple[str, str]]] = []

    async def accept_then_tick(_delay: float) -> None:
        # 전달한 쪽 (다른 프로세스일 수 있다) 이 기다리는 사이 접수로 확정한다
        store.set_turn_state("s-1", 2, TurnState.STEERED, expect=TurnState.DELIVERING)
        await asyncio.sleep(0)

    async def summarize(_session: SessionRecord, entries: list[dict[str, Any]]) -> str:
        summarized.append([(e["role"], e["text"]) for e in entries])
        return "summary"

    sessions.sleep = accept_then_tick
    sessions._summarize = summarize  # type: ignore[method-assign]

    await sessions._summarize_closed("s-1")

    assert summarized == [[("user", "one"), ("steer", "brief")]]
    assert store.get("s-1").status == SessionStatus.COMPACTED


class BrokenSteerRuntime(SteeringRuntime):
    """전달 호출이 타입 없는 예외로 끝나는 런타임."""

    async def steer(self, run_id, text, *, by, node=None, steer_id=None) -> SteerReceipt:
        raise RuntimeError("transport blew up")


async def test_a_steer_whose_delivery_raises_is_settled_ignored_and_reraised(run_store):
    """#1197 qa 6b — 전달이 예상 밖 예외로 끝나도 ignored 로 확정하고 그 예외를 올린다."""
    runtime = BrokenSteerRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    sid, _ = await _one_running(runtime, sessions)

    with pytest.raises(RuntimeError, match="transport blew up"):
        await sessions.post(sid, message("brief", followup="steer"))
    runtime.gate.set()
    await settle(sessions)

    steer = next(t for t in store.turns(sid) if t.role == TurnRole.STEER)
    assert (steer.state, steer.ignored_by) == (TurnState.IGNORED, IgnoreCause.FOLLOWUP)


async def test_a_failed_resolve_after_a_delivery_error_keeps_the_original_error(run_store):
    """#1197 qa 6b — 확정 쓰기마저 실패하면 원래 예외를 올리고 확정 실패는 WARN 으로 남긴다."""
    runtime = BrokenSteerRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    sid, _ = await _one_running(runtime, sessions)
    real = store.set_turn_state

    def refuse_resolve(*args: Any, **kwargs: Any) -> bool:
        if kwargs.get("expect") == TurnState.DELIVERING:
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="locked"
            )
        return real(*args, **kwargs)

    store.set_turn_state = refuse_resolve  # type: ignore[method-assign]
    with capture_logs() as logs, pytest.raises(RuntimeError, match="transport blew up"):
        await sessions.post(sid, message("brief", followup="steer"))
    store.set_turn_state = real  # type: ignore[method-assign]
    runtime.gate.set()
    await settle(sessions)

    warned = [e for e in logs if e["event"] == "session steer not resolved after a delivery error"]
    assert [e["error_code"] for e in warned] == ["STOR_003"]


async def test_a_steer_after_close_started_is_not_delivered_and_settles_ignored(run_store):
    """#1197 qa 8 — 닫기가 시작된 뒤의 steer 는 전달을 띄우지 않고 ignored 로 정한다."""
    runtime = SteeringRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    sid, _ = await _one_running(runtime, sessions)

    await sessions.close()
    outcome = await sessions.post(sid, message("brief", followup="steer"))
    runtime.gate.set()
    await settle(sessions, idle=False)
    await sessions.runs.close()

    assert outcome.result == "steer_unavailable"
    assert runtime.steers == []
    assert not sessions.deliveries
    steer = store.turns(sid)[outcome.seq - 1]
    assert (steer.state, steer.ignored_by) == (TurnState.IGNORED, IgnoreCause.FOLLOWUP)


class GatedDirect(FakeDirect):
    """실행과 steer 전달을 붙잡는 direct 대역 — ``supported`` 로 접수 · 거절을 고른다."""

    def __init__(self, *, supported: bool) -> None:
        super().__init__()
        self.supported = supported
        self.gate = asyncio.Event()
        self.steering = asyncio.Event()
        self.steer_gate = asyncio.Event()

    async def invoke(self, task: DirectTask) -> TaskResult:
        self.inputs.append(dict(task.request.input))
        await self.gate.wait()
        return TaskResult.completed(
            task.request, output={"answer": f"re:{task.request.input['q']}"}
        )

    async def steer(self, run_id, text, *, by, steer_id=None) -> DirectSteerReceipt:
        self.steering.set()
        await self.steer_gate.wait()
        return DirectSteerReceipt(task_id="t", agent=ECHO, supported=self.supported)


@pytest.mark.parametrize("supported", [True, False], ids=["accepted", "refused"])
async def test_an_agent_session_waits_for_a_delivering_steer_before_its_next_run(supported):
    """#1197 — direct 대상도 다음 run 이 전달 확정을 기다려 접수된 것만 싣는다."""
    direct = GatedDirect(supported=supported)
    sessions = SessionService(store=InMemorySessionStore(), direct=direct)  # type: ignore[arg-type]
    session = await sessions.create(
        SessionTarget(agent=ECHO, input_key="q", history_key="past", reply_key="answer")
    )
    await sessions.post(session.session_id, message("hi"))
    await until(lambda: len(direct.inputs) == 1)
    await sessions.post(session.session_id, message("more"))
    waiting = ticking(sessions)

    steering = asyncio.create_task(
        sessions.post(session.session_id, message("brief", followup="steer"))
    )
    await direct.steering.wait()
    direct.gate.set()
    await until(waiting.is_set)
    assert len(direct.inputs) == 1
    direct.steer_gate.set()
    outcome = await steering
    await settle(sessions)

    assert outcome.result == ("steered" if supported else "steer_unavailable")
    past = [(e["role"], e["text"]) for e in direct.inputs[1]["past"]]
    assert (("steer", "brief") in past) is supported


# --- PR #1194 리뷰 (B · D) ----------------------------------------------------------------


async def test_no_new_run_is_submitted_once_the_sessions_close(run_store):
    """B — 닫기가 시작된 뒤 끝난 run 의 종료 훅이 큐의 다음 메시지를 새 run 으로 내지 않는다."""
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    await sessions.post(session.session_id, message("two"))

    await sessions.close()
    runtime.gate.set()
    await settle(sessions, idle=False)
    await sessions.runs.close()

    assert [i["message"] for i in runtime.inputs] == ["one"]
    assert store.turns(session.session_id)[1].state == TurnState.QUEUED


async def test_the_app_lifespan_closes_the_runs_even_when_the_sessions_fail_to_close(
    monkeypatch,
):
    """D — 세션 닫기가 실패 · 취소돼도 RunService 정리는 건너뛰지 않는다 (세션 먼저는 그대로)."""
    order: list[str] = []

    class Runs:
        feedback = None

        async def open(self) -> None:
            order.append("runs.open")

        async def close(self) -> None:
            order.append("runs.close")

    sessions = SessionService(store=InMemorySessionStore())

    async def broken_close() -> None:
        order.append("sessions.close")
        raise RuntimeError("boom")

    monkeypatch.setattr(sessions, "close", broken_close)
    app = create_app(
        SqliteRunStore(path=":memory:"),
        runs=Runs(),  # type: ignore[arg-type]
        sessions=sessions,
    )

    with pytest.raises(RuntimeError):
        async with app.router.lifespan_context(app):
            pass

    assert order[-2:] == ["sessions.close", "runs.close"]


# --- PR #1194 리뷰 (C · G) ----------------------------------------------------------------


async def test_the_sweep_finishes_the_active_run_of_a_closed_session(run_store):
    """C — 닫힌 세션의 run 이 훅 없이 끝나도 (다른 프로세스 · service) 주기 확인이 마무리한다."""
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store, hook=False)
    session = await sessions.create(GRAPH_TARGET)
    runtime.gate.clear()
    first = await sessions.post(session.session_id, message("one"))
    await until(lambda: len(runtime.inputs) == 1)
    await sessions.post(session.session_id, message("two"))
    await sessions.close_session(session.session_id)
    runtime.gate.set()
    await settle(sessions, idle=False)
    assert store.get(session.session_id).active_run == first.run_id

    await sessions.sweep()
    await settle(sessions)

    turns = store.turns(session.session_id)
    assert store.get(session.session_id).active_run == ""
    assert [(t.role, t.state) for t in turns] == [
        (TurnRole.USER, TurnState.DONE),
        (TurnRole.USER, TurnState.IGNORED),  # 큐는 닫을 때 접혔고 다시 열지 않는다
        (TurnRole.ASSISTANT, TurnState.DONE),
    ]
    assert turns[1].ignored_by == IgnoreCause.SUBMISSION
    assert len(runtime.inputs) == 1


async def test_a_stale_claim_of_a_closed_session_is_released_without_requeueing(run_store):
    """C — 닫힌 세션의 기록 없는 claim 은 풀되, 그 턴을 닫힌 큐에 되돌리지 않는다."""
    store = InMemorySessionStore()
    clock = Clock()
    sessions = wired(ChatRuntime(), run_store, store, clock=clock)
    session = await sessions.create(GRAPH_TARGET)
    sid = session.session_id
    store.append_turn(sid, TurnRole.USER, "lost", run_id="ghost", state=TurnState.SUBMITTED)
    assert store.claim_active(sid, "ghost", now=clock.now)
    store.close_session(sid, now=clock.now)
    clock.now += SESSION_CLAIM_GRACE_S + 1

    await sessions.sweep()

    assert store.get(sid).active_run == ""
    assert store.turns(sid)[0].state == TurnState.IGNORED
    assert turn_view(store.turns(sid)[0])["ignored_by"] == "submission"
    assert store.sessions_with_queued() == []


async def test_a_direct_result_whose_finish_failed_is_finished_later_not_rerun(monkeypatch):
    """G — 마무리가 실패한 direct 결과를 쥐고 다시 마무리한다 — 같은 메시지를 다시 돌리지 않는다."""
    direct = FakeDirect()
    store = InMemorySessionStore()
    clock = Clock()
    sessions = SessionService(store=store, direct=direct, clock=clock)  # type: ignore[arg-type]
    session = await sessions.create(SessionTarget(agent=ECHO, input_key="q", reply_key="answer"))
    real_set = store.set_turn_state
    failures: list[int] = []

    def flaky(*args: Any, **kwargs: Any) -> bool:
        if args[2] == TurnState.DONE and not failures:
            failures.append(1)
            raise AaestroError(
                category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x", retryable=True
            )
        return real_set(*args, **kwargs)

    monkeypatch.setattr(store, "set_turn_state", flaky)
    await sessions.post(session.session_id, message("hi"))
    await settle(sessions, idle=False)
    assert failures and store.get(session.session_id).active_run == "direct-1"

    await sessions.sweep()  # 유예 안에서도 쥔 결과로 바로 마무리한다
    clock.now += 10_000
    await sessions.sweep()
    await settle(sessions)

    assert direct.count == 1
    assert [(t.role, t.state) for t in store.turns(session.session_id)] == [
        (TurnRole.USER, TurnState.DONE),
        (TurnRole.ASSISTANT, TurnState.DONE),
    ]


async def test_a_recorded_reply_finishes_a_silent_direct_run_instead_of_rerunning(tmp_path):
    """G — 답 턴 (`reply:<run_id>`) 이 있으면 결과를 쥔 프로세스가 없어도 다시 실행하지 않는다."""
    path = str(tmp_path / "sessions.db")
    store = SqliteSessionStore(path=path)
    clock = Clock()
    direct = FakeDirect()
    sessions = SessionService(store=store, direct=direct, clock=clock)  # type: ignore[arg-type]
    session = await sessions.create(SessionTarget(agent=ECHO, input_key="q"))
    sid = session.session_id
    store.append_turn(sid, TurnRole.USER, "hi", run_id="direct-9", state=TurnState.SUBMITTED)
    assert store.claim_active(sid, "direct-9", now=clock.now)
    store.append_turn(
        sid,
        TurnRole.ASSISTANT,
        "re:hi",
        message_id="reply:direct-9",
        run_id="direct-9",
        state=TurnState.DONE,
    )
    clock.now += 10_000

    await sessions.sweep()
    await settle(sessions)

    assert direct.count == 0
    assert store.turns(sid)[0].state == TurnState.DONE
    assert store.get(sid).active_run == ""


# --- PR #1194 리뷰 (E) --------------------------------------------------------------------


async def test_a_halted_session_service_run_is_not_resumed_under_a_new_id(run_store):
    """E — halted service 재개는 새 run id (`:resumed`) 로 잇는다. 세션은 halted 를 끝난 run 으로
    보고 이미 다음 메시지를 냈을 수 있다 — 재개를 받으면 한 세션에 run 둘이 함께 돈다."""
    from aaestro.core.topology import GraphMode
    from aaestro.orchestrator.run import RESUMED_SUFFIX, RunHandle
    from aaestro.orchestrator.runstore import InMemoryRunStore
    from tests.fixtures.topologies import make_service
    from tests.unit.orchestrator.test_runs import FakeSubmitter

    class SessionAwareSubmitter(FakeSubmitter):
        """실제 submitter 처럼 첫 기록에 세션을 싣는다 (재개는 앞 기록의 세션을 잇는다)."""

        async def start_service(self, topology, initial_state, *, run_id=None, **kwargs):
            self.store.upsert(
                RunRecord(
                    run_id=run_id,
                    graph=topology.metadata.name,
                    mode="service",
                    status="running",
                    session_id=kwargs.get("session_id", ""),
                )
            )

        async def resume_service(self, topology, run_id, **_):
            resumed = f"{run_id}{RESUMED_SUFFIX}"
            self.store.upsert(
                RunRecord(
                    run_id=resumed,
                    graph=topology.metadata.name,
                    mode="service",
                    status="running",
                    session_id=self.store.get(run_id).session_id,
                )
            )
            return RunHandle(run_id=resumed, graph=topology.metadata.name, mode=GraphMode.SERVICE)

    service = make_service()
    runs_store = InMemoryRunStore()
    submitter = SessionAwareSubmitter(store=runs_store)
    runs = RunService(
        catalog=FakeCatalog({service.metadata.name: service}),
        deployments=FakeDeployments(
            {
                "dep-1": DeploymentRecord(
                    deployment_id="dep-1",
                    graph=service.metadata.name,
                    version="1.0.0",
                    status=DeploymentStatus.READY,
                )
            }
        ),
        submitter=submitter,
        store=runs_store,
    )
    store = InMemorySessionStore()
    sessions = SessionService(store=store, runs=runs)
    session = await sessions.create(
        SessionTarget(graph=service.metadata.name, input_key="feeds", history_key="new_items")
    )
    first = await sessions.post(session.session_id, message("one"))
    halted = runs_store.get(first.run_id)
    runs_store.upsert(RunRecord(**{**halted.__dict__, "status": "halted"}))
    await sessions.sweep()  # halted 는 끝난 run — 세션이 놓는다
    second = await sessions.post(session.session_id, message("two"))
    assert second.result == "submitted"

    with pytest.raises(AaestroError) as excinfo:
        await runs.resume(first.run_id)

    assert excinfo.value.code == ErrorCode.GRAPH_006
    running = [
        r for r in runs_store.list() if r.session_id == session.session_id and r.status == "running"
    ]
    assert [r.run_id for r in running] == [second.run_id]


async def test_a_queue_failure_after_a_direct_run_settles_holds_no_result(monkeypatch):
    """마무리 (놓기) 뒤 큐 진행만 실패하면 결과를 쥐지 않는다 — 다시 볼 일이 없는 항목이 남는다."""
    sessions = SessionService(store=InMemorySessionStore(), direct=FakeDirect())  # type: ignore[arg-type]
    session = await sessions.create(SessionTarget(agent=ECHO, input_key="q"))

    async def broken(*_args: Any, **_kwargs: Any) -> None:
        raise AaestroError(category=ErrorCategory.STORAGE, code=ErrorCode.STOR_003, message="x")

    await sessions.post(session.session_id, message("hi"))
    monkeypatch.setattr(sessions, "advance", broken)
    await settle(sessions)

    assert sessions._unfinished == {}  # noqa: SLF001
    assert sessions.store.get(session.session_id).active_run == ""


async def test_a_close_during_a_submits_storage_wait_submits_no_run(run_store):
    """qa — 입구의 닫힘 검사를 지난 제출이 저장소를 기다리는 사이 `close()` 가 시작돼도 새 run 을
    내지 않는다. 턴은 큐로 돌아가고 세션은 놓인다 (다른 프로세스 · 재시작 뒤 sweep 이 잇는다)."""
    runtime = ChatRuntime()
    store = InMemorySessionStore()
    sessions = wired(runtime, run_store, store)
    session = await sessions.create(GRAPH_TARGET)
    loop = asyncio.get_running_loop()
    real_claim = store.claim_active

    def claim_while_closing(*args: Any, **kwargs: Any) -> bool:
        # 저장소 스레드에 있는 동안 루프에서 close 가 끝까지 돈다
        asyncio.run_coroutine_threadsafe(sessions.close(), loop).result(timeout=5)
        return real_claim(*args, **kwargs)

    store.claim_active = claim_while_closing  # type: ignore[method-assign]

    outcome = await sessions.post(session.session_id, message("one"))
    await settle(sessions)

    assert outcome.result == "queued"
    assert runtime.inputs == [] and run_store.list() == []
    turn = store.turns(session.session_id)[0]
    assert (turn.state, turn.run_id) == (TurnState.QUEUED, "")
    assert store.get(session.session_id).active_run == ""
