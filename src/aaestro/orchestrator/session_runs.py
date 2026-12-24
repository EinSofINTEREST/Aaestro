"""Conversation sessions driven as runs (#1164).

대화 세션의 메시지를 run 으로 낸다 — 세션마다 진행 중인 run 은 하나이고 (``active_run``), 그동안 온
메시지는 큐에서 기다린다. 큐를 움직이는 곳은 `SessionService.advance` 하나다: 메시지 접수 ·
run 종료 (같은 프로세스는 `RunService.on_run_ended`, direct 는 소유 태스크) · 주기 확인 (`sweep`)
이 모두 부른다.

여러 control plane 이 한 세션 저장소를 함께 쓴다 — 한 세션에 run 이 둘 뜨지 않는 것은 저장소의
조건부 갱신 (`claim_active` · ``expect`` 가 붙은 `set_turn_state`) 이 지킨다. 본문 (메시지 · 답 ·
이력) 은 신뢰하지 않는 입력이라 로그 · 에러에 싣지 않는다 (길이만).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict, StrictStr, field_validator, model_validator

from aaestro.core.agent import DEFAULT_TASK_TIMEOUT_S, TaskConfig, TaskStatus, steer_issuer_problem
from aaestro.core.channel import Identifier
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import identifier_problem, new_ulid
from aaestro.core.manifest import AgentName
from aaestro.orchestrator.owners import OPERATOR
from aaestro.orchestrator.runstore import UNFINISHED_STATUSES
from aaestro.orchestrator.sessions import (
    SessionCreator,
    SessionRecord,
    SessionStatus,
    SessionStore,
    SessionTurn,
    TurnRole,
    TurnState,
)
from aaestro.orchestrator.state import resolve_graph_state, state_fields
from aaestro.resilience import cancel_all_and_wait, outlast_thread
from aaestro.runtime.deployments import DeploymentStatus

if TYPE_CHECKING:
    from aaestro.orchestrator.runs import RunService
    from aaestro.runtime.direct import DirectDispatcher, DirectTask

log = structlog.get_logger(__name__)

SESSION_SWEEP_INTERVAL_S = 15.0
"""세션 큐를 훑는 주기 — 다른 프로세스가 구동한 run 의 종료는 이만큼 늦게 이어진다."""

SESSION_CLAIM_GRACE_S = 60.0
"""run 을 잡고 기록 없이 죽은 세션을 풀기까지 기다리는 시간 — 제출 중인 run 을 풀지 않게."""

MAX_SESSION_MESSAGE_CHARS = 16000

REPLY_PREFIX = "reply:"
"""답 턴의 ``message_id`` 머리 — 두 프로세스가 같은 run 을 마무리해도 답은 한 번만 남는다."""

RESERVED_MESSAGE_PREFIXES = (REPLY_PREFIX,)

DEFAULT_SESSION_STEERED_BY = "operator"

Followup = Literal["steer", "new_run", "ignore"]
MessageResult = Literal["submitted", "queued", "steered", "steer_unavailable", "ignored"]

_HISTORY_ROLES = frozenset({TurnRole.USER, TurnRole.ASSISTANT, TurnRole.STEER, TurnRole.SUMMARY})
_HISTORY_STATES = frozenset({TurnState.SUBMITTED, TurnState.STEERED, TurnState.DONE})
_RESULT_OF_STATE: Mapping[TurnState, MessageResult] = {
    TurnState.QUEUED: "queued",
    TurnState.SUBMITTED: "submitted",
    TurnState.DONE: "submitted",
    TurnState.STEERED: "steered",
    TurnState.IGNORED: "ignored",
}


class SessionTarget(BaseModel):
    """What a session talks to — 채널 바인딩 대상 (`core.channel.BindingTarget`) 과 같은 결."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    graph: AgentName | None = None
    agent: AgentName | None = None
    deployment: Identifier | None = None
    input_key: Identifier
    history_key: Identifier | None = None
    reply_key: Identifier | None = None
    result_key: Identifier | None = None

    @model_validator(mode="after")
    def _consistent(self) -> SessionTarget:
        if (self.graph is None) == (self.agent is None):
            raise ValueError("target needs exactly one of graph or agent")
        if self.reply_key is not None and self.agent is None:
            raise ValueError("reply_key is only valid with an agent target")
        if self.result_key is not None and self.graph is None:
            raise ValueError("result_key is only valid with a graph target")
        if self.history_key is not None and self.history_key == self.input_key:
            # 같은 키면 이력이 이번 메시지를 덮어 본문이 run 에 닿지 않는다
            raise ValueError("history_key must differ from input_key")
        return self


class SessionCreation(BaseModel):
    """`POST /v1/sessions` 본문."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    target: SessionTarget


class SessionMessage(BaseModel):
    """`POST /v1/sessions/{id}/messages` 본문 — 사유에 받은 값을 싣지 않는다."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: StrictStr
    message_id: StrictStr | None = None
    followup: Followup = "new_run"
    by: StrictStr = DEFAULT_SESSION_STEERED_BY

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        if not value:
            raise ValueError("text must not be empty")
        if "\x00" in value:
            raise ValueError("text must not contain NUL")
        if len(value) > MAX_SESSION_MESSAGE_CHARS:
            raise ValueError(f"text is longer than {MAX_SESSION_MESSAGE_CHARS} characters")
        return value

    @field_validator("message_id")
    @classmethod
    def _message_id(cls, value: str | None) -> str | None:
        if value is None:
            return value
        problem = identifier_problem(value)
        if problem is not None:
            raise ValueError(f"message_id is malformed: {problem.value}")
        if value.startswith(RESERVED_MESSAGE_PREFIXES):
            raise ValueError("message_id prefix is reserved")
        return value

    @field_validator("by")
    @classmethod
    def _by(cls, value: str) -> str:
        problem = steer_issuer_problem(value)
        if problem is not None:
            raise ValueError(f"by is not a valid issuer: {problem.value}")
        return value


@dataclass(frozen=True)
class MessageOutcome:
    """What a message did — ``run_id`` 는 제출 · steer 된 run (없으면 빈 값)."""

    session_id: str
    seq: int
    result: MessageResult
    run_id: str = ""


def _refused(message: str, *, field: str, reason: str) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message=message,
        details={"field": field, "reason": reason},
    )


def _unknown_session() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="unknown session"
    )


def _not_open(session: SessionRecord) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.GRAPH,
        code=ErrorCode.GRAPH_006,
        message="session is not open",
        details={"session_id": session.session_id, "status": str(session.status)},
    )


def _error_code(err: BaseException) -> str:
    return str(err.code) if isinstance(err, AaestroError) else str(ErrorCode.INTERNAL_001)


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


@dataclass
class SessionService:
    """Moves each session's queue — 세션마다 run 하나, 나머지 메시지는 큐에서 기다린다.

    direct 실행 태스크와 주기 확인 태스크의 **소유자**다 (07 Async 5): `open()` 이 주기 확인을
    띄우고 `close()` 가 소유한 태스크를 전부 끊는다.
    """

    store: SessionStore
    runs: RunService | None = None
    direct: DirectDispatcher | None = None
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    """run id → 이 프로세스가 돌리는 direct 실행. 끝나면 스스로 빠진다."""
    _sweeper: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _unfinished: dict[str, tuple[str, Mapping[str, Any]]] = field(
        default_factory=dict, init=False, repr=False
    )
    """run id → (세션, 출력) — 마무리가 실패한 direct 실행의 결과. 주기 확인이 다시 마무리한다.
    shortcut: 프로세스 메모리라 이 프로세스가 죽으면 잃는다 — 답 턴이 기록됐으면 다시 실행하지
    않지만, 답 턴 전에 죽었으면 태스크 상한 뒤 같은 메시지를 다시 실행한다. direct 실행 기록이
    생기면 그것을 본다."""
    _closing: bool = field(default=False, init=False, repr=False)
    """`close()` 가 시작됐다 — 그 뒤에 끝난 run 의 마무리가 큐를 새 run 으로 잇지 않는다."""

    # --- 수명 -------------------------------------------------------------------

    async def open(self) -> None:
        """Start the periodic queue check."""
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.create_task(self._sweep_forever(), name="session-sweeper")

    async def close(self) -> None:
        """Cancel the sweeper and every direct run this service owns, then wait for them."""
        self._closing = True
        sweeper, self._sweeper = self._sweeper, None
        owned = [*([sweeper] if sweeper is not None else []), *self.tasks.values()]
        try:
            failures = await cancel_all_and_wait(owned)
        finally:
            self.tasks.clear()
        for err in failures.values():
            log.warning("session task ended with an error while closing", exc_info=err)

    # --- 세션 -------------------------------------------------------------------

    async def create(self, target: SessionTarget) -> SessionRecord:
        """Open a session — graph 대상은 배포를 여기서 정해 고정한다.

        Raises:
            AaestroError: ``NF_001`` (대상 표면 · 배포 · 그래프 없음), ``RT_010`` (배포가 여럿인데
                고르지 않음), ``VAL_002`` (입력 · 이력 키가 그래프 state 필드가 아님).
        """
        stored = await asyncio.to_thread(self._resolved, target)
        now = self.clock()
        record = SessionRecord(
            session_id=new_ulid(),
            owner=OPERATOR,
            created_by=SessionCreator.OPERATOR,
            target=stored,
            created_at=now,
            last_activity=now,
        )
        if not await asyncio.to_thread(self.store.create, record):  # pragma: no cover - 새 ULID
            raise AaestroError(
                category=ErrorCategory.STORAGE,
                code=ErrorCode.STOR_003,
                message="session id collided",
                retryable=True,
            )
        log.info(
            "session created",
            session_id=record.session_id,
            target_kind="graph" if target.graph is not None else "agent",
        )
        return record

    def _resolved(self, target: SessionTarget) -> dict[str, Any]:
        if target.agent is not None:
            if self.direct is None:
                raise AaestroError(
                    category=ErrorCategory.NOT_FOUND,
                    code=ErrorCode.NF_001,
                    message="agent sessions need the direct task surface",
                    details={"field": "target.agent"},
                )
            return target.model_dump(exclude_none=True)
        if self.runs is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="graph sessions need the deployment surface",
                details={"field": "target.graph"},
            )
        graph = target.graph
        assert graph is not None  # noqa: S101 — 모델 검증이 둘 중 하나를 보장한다
        deployment = self._graph_deployment(graph, target.deployment)
        topology = self.runs.catalog.graph(graph)
        fields = state_fields(resolve_graph_state(topology.spec.state, graph=graph))
        # 스키마는 선언되지 않은 키를 조용히 버린다 — 메시지가 run 에 닿지 않는 세션을 열지 않는다
        for name, key in (("input_key", target.input_key), ("history_key", target.history_key)):
            if key is not None and key not in fields:
                raise _refused(
                    "session target key is not a state field of the graph",
                    field=f"target.{name}",
                    reason="not_a_state_field",
                )
        return {**target.model_dump(exclude_none=True), "deployment": deployment}

    def _graph_deployment(self, graph: str, chosen: str | None) -> str:
        assert self.runs is not None  # noqa: S101 — 호출자가 확인했다
        # runs 는 langgraph 를 끌어온다 — 그래프 세션을 열 때만 필요하다
        from aaestro.orchestrator.runs import not_deployed_for_runs

        if chosen is not None:
            record = self.runs.deployments.get(chosen)
            if record.graph != graph:
                raise not_deployed_for_runs(chosen)
            if record.status != DeploymentStatus.READY:
                raise not_deployed_for_runs(chosen, status=str(record.status))
            return chosen
        ready = sorted(
            found.deployment_id
            for found in self.runs.deployments.deployments()
            if found.graph == graph and found.status == DeploymentStatus.READY
        )
        if len(ready) > 1:
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_010,
                message="several deployments run this graph — name one",
                details={"graph": graph, "deployments": ready},
            )
        if not ready:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="graph has no ready deployment",
                details={"graph": graph},
            )
        return ready[0]

    async def list(self, status: str | None = None) -> Sequence[SessionRecord]:
        """Sessions, optionally of one status — 모르는 상태는 값 없이 ``VAL_002``."""
        if status is not None and status not in {s.value for s in SessionStatus}:
            raise _refused("unknown session status", field="status", reason="unknown_status")
        wanted = SessionStatus(status) if status is not None else None
        return await asyncio.to_thread(self.store.list, status=wanted)

    async def get(self, session_id: str) -> SessionRecord:
        found = await asyncio.to_thread(self.store.get, session_id)
        if found is None:
            raise _unknown_session()
        return found

    async def close_session(self, session_id: str) -> SessionRecord:
        """Close a session and drop its queue — 진행 중 run 은 끊지 않는다.

        Raises:
            AaestroError: ``NF_001`` (없음), ``GRAPH_006`` (이미 열려 있지 않음).
        """
        session = await self.get(session_id)
        if not await asyncio.to_thread(self.store.close_session, session_id, now=self.clock()):
            raise _not_open(await self.get(session_id))
        log.info("session closed", session_id=session_id, active_run=session.active_run or None)
        return await self.get(session_id)

    # --- 메시지 -----------------------------------------------------------------

    async def post(self, session_id: str, message: SessionMessage) -> MessageOutcome:
        """Take a message — 진행 중 run 이 있으면 ``followup`` 이 정하고, 없으면 큐에 넣어 잇는다.

        Raises:
            AaestroError: ``NF_001`` (세션 없음), ``GRAPH_006`` (열려 있지 않음), 이 메시지의 제출
                실패는 원래 오류 (세션은 막히지 않는다 — `advance`).
        """
        session = await self.get(session_id)
        if message.message_id is not None:
            existing = await self._turn_by_message(session_id, message.message_id)
            if existing is not None:
                return self._outcome(existing, message, replayed=True)
        if session.status != SessionStatus.OPEN:
            raise _not_open(session)
        active = session.active_run
        if active and message.followup == "ignore":
            turn = await self._append(
                session_id, TurnRole.USER, message, TurnState.IGNORED, require_open=True
            )
        elif active and message.followup == "steer":
            turn = await self._steer(session, message)
        else:
            turn = await self._append(
                session_id, TurnRole.USER, message, TurnState.QUEUED, require_open=True
            )
            if turn.state == TurnState.QUEUED:
                await self.advance(session_id, raise_for=turn.seq)
                turn = await self._turn(session_id, turn.seq)
        return self._outcome(turn, message)

    def _outcome(
        self, turn: SessionTurn, message: SessionMessage, *, replayed: bool = False
    ) -> MessageOutcome:
        result = _RESULT_OF_STATE[turn.state]
        if turn.state == TurnState.IGNORED and turn.role == TurnRole.STEER:
            # steer 를 보낼 수 없어 남긴 user 턴 — 다시 물으면 ignored 로 답한다 (멱등)
            result = "ignored" if replayed else "steer_unavailable"
        outcome = MessageOutcome(
            session_id=turn.session_id,
            seq=turn.seq,
            result=result,
            run_id=turn.run_id if result in ("submitted", "steered") else "",
        )
        log.info(
            "session message received",
            session_id=turn.session_id,
            seq=turn.seq,
            followup=message.followup,
            result=result,
            text_chars=len(message.text),
            run_id=outcome.run_id or None,
            replayed=replayed,
        )
        return outcome

    async def _steer(self, session: SessionRecord, message: SessionMessage) -> SessionTurn:
        """지시를 진행 중 run 에 전달한다 — 턴을 **먼저** 저장소에 남기고 전달 결과로 확정한다.

        먼저 남기는 이유 둘: 같은 ``message_id`` 의 두 번째 요청 (동시 · 취소 뒤 재시도) 은 저장소의
        멱등 추가에서 기존 턴을 받아 전달하지 않는다 — 여러 control plane 이 저장소를 함께 쓰므로
        프로세스 잠금으로는 막지 못한다. 그리고 전달하는 사이 run 이 끝나 다음 run 이 조립돼도
        접수된 지시가 이력에 있다. 전달하지 못하면 이력에 실리지 않는 ignored 로 확정한다.
        """
        sid, run_id = session.session_id, session.active_run
        appended = await asyncio.to_thread(
            self.store.append_turn,
            sid,
            TurnRole.STEER,
            message.text,
            message_id=message.message_id,
            run_id=run_id,
            state=TurnState.STEERED,
            require_open=True,
        )
        if appended is None:  # pragma: no cover - 세션은 지우지 않는다
            raise _unknown_session()
        if appended is False:
            raise _not_open(await self.get(sid))
        turn, created = appended
        if not created:
            return turn
        steer_id = (
            None if message.message_id is None else self.steer_id_for(sid, message.message_id)
        )
        accepted = False
        try:
            if "graph" in session.target:
                assert self.runs is not None  # noqa: S101 — graph 세션은 runs 가 있을 때만 열린다
                receipt = await self.runs.steer(
                    run_id, message.text, by=message.by, steer_id=steer_id
                )
                accepted = receipt is not None and receipt.supported
            elif self.direct is not None:
                accepted = (
                    await self.direct.steer(run_id, message.text, by=message.by, steer_id=steer_id)
                ).supported
        except AaestroError as err:
            # NF_001 (이미 끝남) · VAL_002 · 승인 대기 — 새 run 을 내지 않고 알린다
            log.info(
                "session steer unavailable",
                session_id=sid,
                run_id=run_id,
                error_code=str(err.code),
            )
        if accepted:
            return turn
        # run_id 는 남는다 — 그 run 에 보내려다 못 한 지시 (ignored 라 이력에 실리지 않는다)
        await asyncio.to_thread(
            self.store.set_turn_state, sid, turn.seq, TurnState.IGNORED, expect=TurnState.STEERED
        )
        return await self._turn(sid, turn.seq)

    @staticmethod
    def steer_id_for(session_id: str, message_id: str) -> str:
        """메시지에서 유도한 전달 id — 같은 메시지는 늘 같은 id 라 에이전트가 중복 접수를 거절한다.

        hex 만이라 식별자 규칙과 경로 한 segment 규칙을 지킨다.
        """
        digest = hashlib.sha256(f"{session_id}\0{message_id}".encode()).hexdigest()
        return f"session-{digest[:32]}"

    async def _append(
        self,
        session_id: str,
        role: TurnRole,
        message: SessionMessage,
        state: TurnState,
        *,
        run_id: str = "",
        require_open: bool = False,
    ) -> SessionTurn:
        appended = await asyncio.to_thread(
            self.store.append_turn,
            session_id,
            role,
            message.text,
            message_id=message.message_id,
            run_id=run_id,
            state=state,
            require_open=require_open,
        )
        if appended is None:  # pragma: no cover - 세션은 지우지 않는다
            raise _unknown_session()
        if appended is False:
            # 열린 상태를 읽은 뒤 닫혔다 — 확인과 추가는 저장소의 한 연산이다
            raise _not_open(await self.get(session_id))
        return appended[0]

    async def _turn(self, session_id: str, seq: int) -> SessionTurn:
        found = await asyncio.to_thread(self.store.turns, session_id, after_seq=seq - 1)
        return found[0]

    async def _turn_by_message(self, session_id: str, message_id: str) -> SessionTurn | None:
        turns = await asyncio.to_thread(self.store.turns, session_id)
        return next((t for t in turns if t.message_id == message_id), None)

    # --- 큐 ---------------------------------------------------------------------

    async def advance(self, session_id: str, *, raise_for: int | None = None) -> None:
        """Submit the oldest queued message if the session has no run — 세션당 한 번에 하나.

        제출이 실패해도 세션은 막히지 않는다: 재시도할 수 있는 오류면 턴을 큐로 되돌리고 (주기
        확인이 다시 낸다), 아니면 그 턴을 ignored 로 둔다. ``raise_for`` 턴의 실패는 그 오류를
        올린다.
        """
        tried: set[int] = set()
        while not self._closing:
            queued = await asyncio.to_thread(self.store.queued_turns, session_id)
            session = await asyncio.to_thread(self.store.get, session_id)
            if not queued or session is None or session.status != SessionStatus.OPEN:
                return
            turn = queued[0]
            # 같은 턴이 다시 오면 (되돌리기 실패 · 경합) 멈춘다 — 주기 확인이 다시 낸다
            if session.active_run or turn.seq in tried:
                return
            tried.add(turn.seq)
            try:
                submitted = await self._submit(session, turn)
            except AaestroError as err:
                if turn.seq == raise_for:
                    raise
                if err.retryable:
                    return
                continue
            if submitted is not None:
                return

    async def _submit(self, session: SessionRecord, turn: SessionTurn) -> str | None:
        """한 턴을 run 으로 낸다 — 낸 run id, 다른 쪽이 먼저 잡았으면 None (턴은 큐에 남는다)."""
        sid, target = session.session_id, session.target
        task_input = await self._input(sid, turn)
        direct_task: DirectTask | None = None
        try:
            if "agent" in target:
                assert self.direct is not None  # noqa: S101 — agent 세션은 direct 가 있을 때만 열린다
                direct_task = self.direct.prepare(
                    str(target["agent"]),
                    task_input,
                    TaskConfig(),
                    deployment=target.get("deployment"),
                )
                run_id = direct_task.run_id
            else:
                run_id = new_ulid()
        except AaestroError as err:
            await self._give_up(sid, turn, err, run_id="", expect=TurnState.QUEUED)
            raise
        claimed, canceled = await outlast_thread(
            self.store.claim_active, sid, run_id, now=self.clock()
        )
        if not claimed:
            if canceled:
                raise asyncio.CancelledError
            return None
        launched = False
        try:
            if canceled:
                raise asyncio.CancelledError
            # 취소가 와도 쓰기가 끝난 뒤에 정리한다 — 먼저 놓으면 SUBMITTED 턴만 남아 막힌다
            taken, canceled = await outlast_thread(
                self.store.set_turn_state,
                sid,
                turn.seq,
                TurnState.SUBMITTED,
                run_id=run_id,
                expect=TurnState.QUEUED,
            )
            if canceled:
                raise asyncio.CancelledError
            if not taken:
                # 다른 프로세스가 그 턴을 가져갔다 — 잡은 것을 놓고 다음 턴을 본다
                await asyncio.to_thread(self.store.release_active, sid, run_id)
                launched = True  # 놓았다 — 아래 정리가 다시 놓지 않게
                return None
            if self._closing:
                # 입구의 검사 뒤 저장소를 기다리는 사이 닫기가 시작됐다 — 새 run 을 내지 않고
                # 턴을 큐로 되돌린다 (다른 프로세스 · 재시작 뒤 주기 확인이 잇는다)
                launched = True
                await outlast_thread(self._requeue, sid, run_id)
                return None
            if direct_task is not None:
                self.tasks[run_id] = asyncio.create_task(
                    self._run_direct(sid, direct_task), name=f"session-direct:{run_id}"
                )
            else:
                assert self.runs is not None  # noqa: S101 — graph 세션은 runs 가 있을 때만 열린다
                await self.runs.submit(
                    str(target["deployment"]),
                    task_input,
                    run_id=run_id,
                    session_id=sid,
                    submitted_by="operator",
                )
            launched = True
        except Exception as err:
            launched = True
            # 제출이 run 을 띄운 뒤에 실패할 수 있다 (끝의 기록 읽기) — 띄웠으면 그 run 의 종료가
            # 세션을 놓는다. 여기서 놓으면 같은 턴이 두 번째 run 이 된다
            started, canceled = await outlast_thread(self._recorded, run_id)
            if not started:
                await self._give_up(sid, turn, err, run_id=run_id, expect=TurnState.SUBMITTED)
                if isinstance(err, AaestroError):
                    raise
                raise AaestroError(
                    category=ErrorCategory.INTERNAL,
                    code=ErrorCode.INTERNAL_001,
                    message="session run could not be submitted",
                    details={"session_id": sid},
                ) from err
            log.warning(
                "session run submission failed after the run started",
                session_id=sid,
                seq=turn.seq,
                run_id=run_id,
                error_code=_error_code(err),
            )
            if canceled:
                raise asyncio.CancelledError from err
        finally:
            if not launched:
                # 취소 — 제출 기록이 없으면 그 run 은 뜨지 않았다. 세션을 막지 않게 되돌린다.
                # 정리가 다음 취소에 끊기지 않게 스레드가 끝날 때까지 기다린다
                await outlast_thread(self._requeue_unless_started, sid, run_id)
        log.info("session run submitted", session_id=sid, seq=turn.seq, run_id=run_id)
        return run_id

    def _recorded(self, run_id: str) -> bool:
        """취소된 제출이 run 을 띄웠는가 — 띄웠으면 그 run 의 종료가 세션을 놓는다."""
        if self.runs is None:
            return False
        return run_id in self.runs.drivers or self.runs.store.get(run_id) is not None

    def _requeue_unless_started(self, session_id: str, run_id: str) -> None:
        if not self._recorded(run_id):
            self._requeue(session_id, run_id)

    def _requeue(self, session_id: str, run_id: str, state: TurnState = TurnState.QUEUED) -> None:
        """잡은 run 의 턴을 큐로 되돌리고 놓는다 — 정리 경로라 동기다."""
        for turn in self.store.turns(session_id):
            if turn.run_id == run_id and turn.state == TurnState.SUBMITTED:
                self.store.set_turn_state(
                    session_id, turn.seq, state, run_id="", expect=TurnState.SUBMITTED
                )
        self.store.release_active(session_id, run_id)

    async def _give_up(
        self,
        session_id: str,
        turn: SessionTurn,
        err: BaseException,
        *,
        run_id: str,
        expect: TurnState,
    ) -> None:
        retryable = isinstance(err, AaestroError) and err.retryable
        log.warning(
            "session run submission failed",
            session_id=session_id,
            seq=turn.seq,
            error_code=_error_code(err),
            retryable=retryable,
        )
        state = TurnState.QUEUED if retryable else TurnState.IGNORED
        await asyncio.to_thread(
            self.store.set_turn_state, session_id, turn.seq, state, run_id="", expect=expect
        )
        if run_id:
            await asyncio.to_thread(self.store.release_active, session_id, run_id)

    async def _input(self, session_id: str, turn: SessionTurn) -> dict[str, Any]:
        """run 입력 — 이번 메시지와 (선언했으면) 그 앞의 대화 이력."""
        session = await self.get(session_id)
        target = session.target
        task_input: dict[str, Any] = {str(target["input_key"]): turn.text}
        history_key = target.get("history_key")
        if history_key is not None:
            turns = await asyncio.to_thread(self.store.turns, session_id)
            task_input[str(history_key)] = _history(turns, before=turn.seq)
        return task_input

    # --- run 종료 ---------------------------------------------------------------

    async def run_ended(self, run_id: str) -> None:
        """`RunService.on_run_ended` — 그 run 이 세션의 것이면 마무리하고 큐를 잇는다."""
        if self.runs is None:
            return
        record = await asyncio.to_thread(self.runs.store.get, run_id)
        if record is None or not record.session_id or record.status in UNFINISHED_STATUSES:
            return
        await self._finish(record.session_id, run_id, await self._graph_output(run_id))

    async def _graph_output(self, run_id: str) -> Mapping[str, Any]:
        assert self.runs is not None  # noqa: S101 — graph run 만 온다
        local = self.runs.result_of(run_id)
        if local is not None:
            return local.state if local.ok else {}
        record = await asyncio.to_thread(self.runs.store.get, run_id)
        if record is None:
            return {}
        ended = await self.runs.ended_result(record)
        return (ended or {}).get("state") or {}

    async def _run_direct(self, session_id: str, task: DirectTask) -> None:
        assert self.direct is not None  # noqa: S101 — 호출자가 확인했다
        output: Mapping[str, Any] = {}
        try:
            result = await self.direct.invoke(task)
            if result.status == TaskStatus.COMPLETED:
                output = result.output
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 — 실패도 마무리한다 (답 턴만 없다)
            log.warning(
                "session direct run failed",
                session_id=session_id,
                run_id=task.run_id,
                agent=task.agent,
                error_code=_error_code(err),
            )
        try:
            try:
                await self._settle(session_id, task.run_id, output)
            except Exception as err:  # noqa: BLE001 — 주기 확인이 다시 마무리한다
                # 결과를 쥔다 — 버리면 주기 확인이 모르는 실행으로 보고 같은 메시지를 다시 돌린다
                self._unfinished[task.run_id] = (session_id, output)
                log.warning(
                    "session run not finished, left for the sweep",
                    session_id=session_id,
                    run_id=task.run_id,
                    error_code=_error_code(err),
                )
                return
            # 마무리 뒤의 큐 진행 실패는 결과를 쥐지 않는다 — 주기 확인이 큐를 다시 잇는다
            try:
                await self.advance(session_id)
            except Exception as err:  # noqa: BLE001 — 같다
                log.warning(
                    "session queue not advanced", session_id=session_id, error_code=_error_code(err)
                )
        finally:
            if self.tasks.get(task.run_id) is asyncio.current_task():
                del self.tasks[task.run_id]

    async def _finish(self, session_id: str, run_id: str, output: Mapping[str, Any]) -> None:
        """끝난 run 을 마무리하고 큐를 잇는다."""
        await self._settle(session_id, run_id, output)
        await self.advance(session_id)

    async def _settle(self, session_id: str, run_id: str, output: Mapping[str, Any]) -> None:
        """끝난 run 을 마무리한다 — 답 턴이 먼저다: 다음 run 의 이력에 실려야 한다."""
        session = await asyncio.to_thread(self.store.get, session_id)
        if session is None:
            return
        key = session.target.get("reply_key") or session.target.get("result_key")
        value = output.get(str(key)) if key is not None else None
        replied = value is not None and value != ""
        if replied:
            await asyncio.to_thread(
                self.store.append_turn,
                session_id,
                TurnRole.ASSISTANT,
                _as_text(value),
                message_id=f"{REPLY_PREFIX}{run_id}",
                run_id=run_id,
                state=TurnState.DONE,
            )
        for turn in await asyncio.to_thread(self.store.turns, session_id):
            if turn.run_id == run_id and turn.state == TurnState.SUBMITTED:
                await asyncio.to_thread(
                    self.store.set_turn_state,
                    session_id,
                    turn.seq,
                    TurnState.DONE,
                    expect=TurnState.SUBMITTED,
                )
        await asyncio.to_thread(self.store.release_active, session_id, run_id)
        log.info("session run finished", session_id=session_id, run_id=run_id, replied=replied)

    # --- 주기 확인 ----------------------------------------------------------------

    async def sweep(self) -> None:
        """Repair sessions whose run ended elsewhere or died, then advance every queue."""
        # 닫힌 세션도 본다 — 진행 중이던 run 의 마무리 (답 턴 · 놓기) 는 닫기와 무관하다.
        # 큐 진행은 `advance` 가 열린 세션에서만 한다
        sessions = await asyncio.to_thread(self.store.list)
        for session in sessions:
            if not session.active_run:
                continue
            try:
                await self._check_active(session)
            except Exception as err:  # noqa: BLE001 — 한 세션의 실패가 다른 세션을 막지 않는다
                log.warning(
                    "session check failed",
                    session_id=session.session_id,
                    error_code=_error_code(err),
                )
        for session_id in await asyncio.to_thread(self.store.sessions_with_queued):
            try:
                await self.advance(session_id)
            except Exception as err:  # noqa: BLE001 — 같다
                log.warning(
                    "session queue not advanced", session_id=session_id, error_code=_error_code(err)
                )

    async def _check_active(self, session: SessionRecord) -> None:
        run_id, sid = session.active_run, session.session_id
        age = self.clock() - (session.active_since or 0.0)
        if "graph" in session.target:
            if self.runs is None:
                return
            record = await asyncio.to_thread(self.runs.store.get, run_id)
            if record is None:
                if age > SESSION_CLAIM_GRACE_S:
                    # 잡고 제출하기 전에 죽었다 — 그 턴을 큐로 되돌린다
                    await self._requeue_stale(session)
                return
            # shortcut: 임대가 만료된 running 도 진행 중으로 본다 (재개 대상이다) — 아무도 재개하지
            # 않으면 세션이 그 run 에 묶인다. 운영자가 재개하거나 세션을 닫는다
            if record.status not in UNFINISHED_STATUSES:
                await self._finish(sid, run_id, await self._graph_output(run_id))
            return
        if run_id in self.tasks:
            return
        if run_id in self._unfinished:
            _, output = self._unfinished[run_id]
            await self._settle(sid, run_id, output)
            del self._unfinished[run_id]
            await self.advance(sid)
            return
        turns = await asyncio.to_thread(self.store.turns, sid)
        if any(t.message_id == f"{REPLY_PREFIX}{run_id}" for t in turns):
            # 답 턴이 있으면 실행은 끝났다 — 마무리만 하고 다시 돌리지 않는다
            await self._finish(sid, run_id, {})
            return
        # shortcut: 다른 프로세스의 direct 실행이 살아 있는지 알 길이 없다 — 태스크 기본 상한을
        # 넘으면 끝난 것으로 본다. direct 실행 기록이 생기면 그것을 본다
        if age > DEFAULT_TASK_TIMEOUT_S + SESSION_CLAIM_GRACE_S:
            await self._requeue_stale(session)

    async def _requeue_stale(self, session: SessionRecord) -> None:
        sid, run_id = session.session_id, session.active_run
        log.warning("session run requeued after it went silent", session_id=sid, run_id=run_id)
        # 닫힌 세션의 큐는 이미 접혔다 — 되돌리지 않고 ignored 로 둔다
        state = TurnState.QUEUED if session.status == SessionStatus.OPEN else TurnState.IGNORED
        await asyncio.to_thread(self._requeue, sid, run_id, state)

    async def _sweep_forever(self) -> None:
        while True:
            try:
                await self.sweep()
            except Exception as err:  # noqa: BLE001 — 기록하고 다음 주기에 다시 훑는다
                log.warning("session sweep failed", error_code=_error_code(err), exc_info=err)
            await self.sleep(SESSION_SWEEP_INTERVAL_S)


def _history(turns: Sequence[SessionTurn], *, before: int) -> list[dict[str, Any]]:
    """``before`` 턴 앞의 대화 — steer · 답은 그 run 의 user 턴 바로 뒤에 놓는다.

    답 턴은 run 이 끝날 때 덧붙어 seq 가 그동안 큐에 선 메시지보다 크다 — seq 순서만 쓰면 큐에서
    기다린 메시지의 이력에서 바로 앞 run 의 답이 빠진다.
    """
    anchors = {
        t.run_id: t.seq
        for t in turns
        if t.role == TurnRole.USER and t.run_id and t.state in _HISTORY_STATES
    }
    kept = [t for t in turns if t.role in _HISTORY_ROLES and t.state in _HISTORY_STATES]
    ordered = sorted(kept, key=lambda t: (anchors.get(t.run_id, t.seq), t.seq))
    return [
        {"role": str(t.role), "text": t.text, "at": t.at}
        for t in ordered
        if anchors.get(t.run_id, t.seq) < before
    ]


def session_view(record: SessionRecord) -> dict[str, Any]:
    """세션의 응답 표현 — 요약은 싣지 않는다."""
    return {
        "session_id": record.session_id,
        "owner": record.owner,
        "created_by": str(record.created_by),
        "target": dict(record.target),
        "status": str(record.status),
        "active_run": record.active_run or None,
        "active_since": record.active_since,
        "last_activity": record.last_activity,
        "created_at": record.created_at,
        "closed_at": record.closed_at,
        "carried_from": record.carried_from or None,
    }


def turn_view(turn: SessionTurn) -> dict[str, Any]:
    return {
        "seq": turn.seq,
        "role": str(turn.role),
        "text": turn.text,
        "state": str(turn.state),
        "at": turn.at,
        "run_id": turn.run_id or None,
        "message_id": turn.message_id,
    }


def turns_view(turns: Sequence[SessionTurn]) -> list[dict[str, Any]]:
    return [turn_view(turn) for turn in turns]


__all__ = [
    "MAX_SESSION_MESSAGE_CHARS",
    "SESSION_CLAIM_GRACE_S",
    "SESSION_SWEEP_INTERVAL_S",
    "MessageOutcome",
    "SessionCreation",
    "SessionMessage",
    "SessionService",
    "SessionTarget",
    "session_view",
    "turn_view",
]
