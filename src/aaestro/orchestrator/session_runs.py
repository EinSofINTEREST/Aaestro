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
import functools
import hashlib
import json
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import structlog
from pydantic import (
    BaseModel,
    ConfigDict,
    StrictStr,
    ValidationError,
    field_validator,
)

from aaestro.core.agent import (
    DEFAULT_TASK_TIMEOUT_S,
    DIRECT_RUN_PREFIX,
    TaskConfig,
    TaskStatus,
    steer_issuer_problem,
)
from aaestro.core.channel import MAX_HISTORY_TURNS, Followup
from aaestro.core.channel import BindingTarget as SessionTarget
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import identifier_problem, new_ulid
from aaestro.core.manifest import agent_name
from aaestro.core.topology import NodeSpec
from aaestro.orchestrator.compaction import SUMMARY_PROMPT_MAX_CHARS, summary_items
from aaestro.orchestrator.owners import OPERATOR
from aaestro.orchestrator.runstore import UNFINISHED_STATUSES
from aaestro.orchestrator.sessions import (
    IgnoreCause,
    SessionCreator,
    SessionRecord,
    SessionStatus,
    SessionStore,
    SessionTurn,
    TurnRole,
    TurnState,
)
from aaestro.orchestrator.state import resolve_graph_state, state_fields
from aaestro.orchestrator.summarizer import SUMMARY_TIMEOUT_S, StateSummarizer
from aaestro.resilience import cancel_all_and_wait, outlast_thread
from aaestro.runtime.control import DEFAULT_STEER_TIMEOUT_S
from aaestro.runtime.deployments import DeploymentStatus
from aaestro.runtime.direct import DIRECT_GRAPH

if TYPE_CHECKING:
    from aaestro.core.agent import TaskRequest, TaskResult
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

_Entries = list[dict[str, Any]]
"""run 에 싣는 이력 항목들 — ``{"role", "text", "at"}``."""

SUMMARY_PREFIX = "summary:"
"""창 요약 턴의 ``message_id`` 머리 — ``summary:<덮은 마지막 anchor>``.
같은 창을 두 프로세스가 접어도 요약 턴은 하나다."""

RESERVED_MESSAGE_PREFIXES = (REPLY_PREFIX, SUMMARY_PREFIX)

CARRY_EXCERPT_TURNS = 6
"""옛 세션의 요약이 없을 때 새 세션 이력 맨 앞에 넘기는 마지막 턴 수."""

MAX_CARRY_RETRIES = 4
"""한 메시지의 넘기기 시도 · 닫힘 뒤 다시 읽기 상한 — 이어받은 세션 사슬 길이는 세지 않는다."""

CARRY_NAMESPACE = uuid.UUID("5b1f3c9e-6a52-4d1e-9a3c-2f0e8b7d1165")
"""이어받는 세션 id 의 uuid5 namespace — 같은 옛 세션은 늘 같은 새 id 다.
동시에 넘겨도 새 세션은 하나만 생긴다."""

SUMMARY_GRACE_S = 180.0
"""닫힌 지 이만큼 지난 세션만 주기 확인이 요약을 다시 띄운다 — 닫은 프로세스가 아직 요약 중일 수
있다 (요약 상한 120초 + 여유)."""

DEFAULT_SESSION_STEERED_BY = "operator"

STEER_DELIVERY_TIMEOUT_S = DEFAULT_STEER_TIMEOUT_S
"""steer 전달 호출 한 번의 총 시간 상한 — Control API 호출의 상한
(`runtime.control.DEFAULT_STEER_TIMEOUT_S`, 재시도 없음) 과 같다. httpx 의 timeout 은 단계별이라
여기서 총 시간으로 묶는다. 넘으면 결과를 모르는 것으로 보고 ignored 로 정한다."""

STEER_DELIVERY_DEADLINE_S = STEER_DELIVERY_TIMEOUT_S + 10.0
"""전달 중 (``delivering``) steer 를 기다리는 상한 — 턴을 남긴 시각부터. 전달 총 시간 상한에 결과
쓰기 몫을 더했다: sqlite 세션 저장소의 잠금 대기 (`sqlite3.connect` 기본 busy timeout 5초,
`SqliteSessionStore`) 에 프로세스 안 잠금 · 스레드 대기열 여유 5초 — 잠금 경합 중 접수된 steer 의
확정 쓰기가 마감 확정에 지지 않게. 넘은 턴은 ignored 로 확정한다 (#1197) — 전달한 프로세스가 죽어도
다음 run 이 막히지 않게."""

STEER_DELIVERY_POLL_S = 0.2
"""다음 run 제출이 전달 중 steer 의 확정을 다시 읽는 간격 — 다른 프로세스도 확정한다."""

STEER_WAIT_ROUNDS = math.ceil(STEER_DELIVERY_DEADLINE_S / STEER_DELIVERY_POLL_S) + 1
"""한 번의 기다림이 다시 읽는 횟수 상한 — 저장소와 서비스의 시계가 어긋나도 기다림이 끝나게."""

MessageResult = Literal["submitted", "queued", "steered", "steer_unavailable", "ignored"]

_HISTORY_ROLES = frozenset({TurnRole.USER, TurnRole.ASSISTANT, TurnRole.STEER})
_HISTORY_STATES = frozenset({TurnState.SUBMITTED, TurnState.STEERED, TurnState.DONE})
_RESULT_OF_STATE: Mapping[TurnState, MessageResult] = {
    TurnState.QUEUED: "queued",
    TurnState.SUBMITTED: "submitted",
    TurnState.DONE: "submitted",
    TurnState.DELIVERING: "steered",
    TurnState.STEERED: "steered",
    TurnState.IGNORED: "ignored",
}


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


def _not_open(session: SessionRecord, *, contended: bool = False) -> AaestroError:
    """세션이 열려 있지 않다 — ``reason`` 이 소비자 (채널) 가 볼 증명의 종류다.

    ``closed`` 는 닫힘을 확인한 답이고 (영구), ``contended`` 는 넘기기 경합으로 재시도 상한을 다 써
    사슬 끝을 보지 못한 답이다 — 그 메시지가 어디에도 없다는 증명이 아니라 retryable 이다.
    """
    return AaestroError(
        category=ErrorCategory.GRAPH,
        code=ErrorCode.GRAPH_006,
        message="session is not open",
        retryable=contended,
        details={
            "session_id": session.session_id,
            "status": str(session.status),
            "reason": "contended" if contended else "closed",
        },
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
    summaries: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    """세션 id (닫힌 세션 요약) · ``<세션 id>:window`` (창 요약) → 이 프로세스가 돌리는 요약."""
    deliveries: dict[str, asyncio.Task[SessionTurn]] = field(default_factory=dict)
    """``<세션 id>:<seq>`` → 이 프로세스가 전달 중인 steer. 요청이 취소돼도 결과를 기록한다."""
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
    _window_failed: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    """세션 → 창 요약이 실패한 덮을 anchor. 같은 창은 덮을 턴이 늘 때까지 다시 묻지 않는다."""

    # --- 수명 -------------------------------------------------------------------

    async def open(self) -> None:
        """Start the periodic queue check."""
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.create_task(self._sweep_forever(), name="session-sweeper")

    async def close(self) -> None:
        """Cancel the sweeper and every direct run this service owns, then wait for them."""
        self._closing = True
        sweeper, self._sweeper = self._sweeper, None
        owned = [
            *([sweeper] if sweeper is not None else []),
            *self.tasks.values(),
            *self.summaries.values(),
            *self.deliveries.values(),
        ]
        try:
            failures = await cancel_all_and_wait(owned)
        finally:
            self.tasks.clear()
            self.summaries.clear()
            self.deliveries.clear()
        for err in failures.values():
            log.warning("session task ended with an error while closing", exc_info=err)

    # --- 세션 -------------------------------------------------------------------

    async def create(
        self, target: SessionTarget, *, created_by: SessionCreator = SessionCreator.OPERATOR
    ) -> SessionRecord:
        """Open a session — graph 대상은 배포를 여기서 정해 고정한다.

        Raises:
            AaestroError: ``NF_001`` (대상 표면 · 배포 · 그래프 없음), ``RT_010`` (배포가 여럿인데
                고르지 않음), ``VAL_002`` (입력 · 이력 키가 그래프 state 필드가 아님 · 요약 템플릿이
                노드 id 로 쓸 수 없음).
        """
        stored = await asyncio.to_thread(self._resolved, target)
        now = self.clock()
        record = SessionRecord(
            session_id=new_ulid(),
            owner=OPERATOR,
            created_by=created_by,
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
        if target.compactor_template is not None:
            # 요약은 템플릿 이름을 노드 id 로 부른다 — 규칙 (예약 id) 은 NodeSpec 한 곳에만 있다
            try:
                NodeSpec(id=target.compactor_template, agent=target.compactor)
            except ValidationError as err:
                raise _refused(
                    "session compactor template is not a usable node id",
                    field="target.compactor_template",
                    reason="not_a_node_id",
                ) from err
        if target.agent is not None:
            if self.direct is None:
                raise AaestroError(
                    category=ErrorCategory.NOT_FOUND,
                    code=ErrorCode.NF_001,
                    message="agent sessions need the direct task surface",
                    details={"field": "target.agent"},
                )
            self._check_agent_compactor(target)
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
        if target.compactor is not None:
            self._check_graph_compactor(
                target.compactor, {agent_name(n.agent) for n in topology.spec.nodes if n.agent}
            )
        return {**target.model_dump(exclude_none=True), "deployment": deployment}

    def _check_graph_compactor(self, compactor: str, nodes: set[str]) -> None:
        if self.direct is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="session compactors need the direct task surface",
                details={"field": "target.compactor"},
            )
        if compactor not in nodes:
            # 배포는 그래프의 노드 에이전트만 띄운다 — 그 밖의 에이전트는 부를 곳이 없다
            raise _refused(
                "session compactor is not an agent of the deployment",
                field="target.compactor",
                reason="not_in_deployment",
            )

    def _check_agent_compactor(self, target: SessionTarget) -> None:
        """agent 대상의 요약 에이전트가 배포에서 해석되는가 — 레플리카 준비는 묻지 않는다."""
        if target.compactor is None:
            return
        assert self.direct is not None  # noqa: S101 — 호출자가 확인했다
        try:
            self.direct.prepare(target.compactor, {}, TaskConfig(), deployment=target.deployment)
        except AaestroError as err:
            if err.code == ErrorCode.RT_009:
                return
            raise AaestroError(
                category=err.category,
                code=err.code,
                message="session compactor is not deployed",
                details={"field": "target.compactor"},
            ) from err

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

        조용한 세션 (``idle_close_s``) 은 닫고 이어받는 새 세션에 넣는다 — 응답의 ``session_id`` 가
        그 세션이다. 닫힌 세션에 온 메시지는 이어받은 세션이 있으면 그쪽으로 간다.

        Raises:
            AaestroError: ``NF_001`` (세션 없음), ``GRAPH_006`` (열려 있지 않고 이어받은 세션도
                없음), 이 메시지의 제출 실패는 원래 오류 (세션은 막히지 않는다 — `advance`).
        """
        session = await self.get(session_id)
        carry_refused = False
        visited = {session.session_id}
        retries = 0
        while retries < MAX_CARRY_RETRIES:
            if message.message_id is not None:
                existing = await self._turn_by_message(session.session_id, message.message_id)
                if existing is not None:
                    return self._outcome(existing, message, replayed=True)
            if session.status == SessionStatus.OPEN and not carry_refused and self._quiet(session):
                retries += 1
                if not await self._carry(session):
                    # 그 사이 활동 · run · 큐가 생겼거나 다른 쪽이 닫았다 — 다시 읽고 판단한다
                    carry_refused = True
                session = await self.get(session.session_id)
                continue
            if session.status != SessionStatus.OPEN:
                # 사슬 길이는 세지 않는다 — 오래된 id 도 살아 있는 끝에 닿게, 순환만 막는다
                session = await self._successor(session)
                if session.session_id in visited:
                    raise _not_open(session)
                visited.add(session.session_id)
                carry_refused = False
                continue
            try:
                return self._outcome(await self._deliver(session, message), message)
            except AaestroError as err:
                if err.code != ErrorCode.GRAPH_006:
                    raise
                # 읽은 뒤 닫혔다 (다른 프로세스가 넘겼을 수 있다) — 이어받은 세션이 있으면 그쪽으로
                reread = await self.get(session.session_id)
                if reread.status == SessionStatus.OPEN:
                    raise
                retries += 1
                session = reread
        raise _not_open(session, contended=True)

    async def _deliver(self, session: SessionRecord, message: SessionMessage) -> SessionTurn:
        session_id, active = session.session_id, session.active_run
        if active and message.followup == "ignore":
            return await self._append(
                session_id,
                TurnRole.USER,
                message,
                TurnState.IGNORED,
                require_open=True,
                ignored_by=IgnoreCause.FOLLOWUP,
            )
        if active and message.followup == "steer":
            return await self._steer(session, message)
        turn = await self._append(
            session_id, TurnRole.USER, message, TurnState.QUEUED, require_open=True
        )
        if turn.state == TurnState.QUEUED:
            await self.advance(session_id, raise_for=turn.seq)
            turn = await self._turn(session_id, turn.seq)
        return turn

    def _quiet(self, session: SessionRecord) -> bool:
        """``idle_close_s`` 가 지나도록 활동이 없었는가 — 큐 · run 은 저장소가 넘길 때 다시 본다."""
        idle = session.target.get("idle_close_s")
        if idle is None or session.active_run:
            return False
        return self.clock() - session.last_activity >= float(idle)

    async def _carry(self, old: SessionRecord) -> bool:
        """조용한 세션을 닫고 이어받는 세션을 연다 — 이긴 쪽이 닫힌 세션의 요약을 띄운다."""
        now = self.clock()
        new = SessionRecord(
            session_id=carry_id(old.session_id),
            owner=old.owner,
            created_by=old.created_by,
            target=old.target,
            created_at=now,
            last_activity=now,
        )
        carried, canceled = await outlast_thread(
            self.store.close_and_carry,
            old.session_id,
            new,
            now=now,
            expect_activity=old.last_activity,
        )
        if carried:
            log.info("session carried over", session_id=old.session_id, carried_to=new.session_id)
            # 취소가 왔어도 띄운다 — 띄우지 않으면 이 프로세스는 요약을 주기 확인에 늦게 맡긴다
            self._own(old.session_id, functools.partial(self._summarize_closed, old.session_id))
        if canceled:
            raise asyncio.CancelledError
        return carried

    async def _successor(self, session: SessionRecord) -> SessionRecord:
        found = await asyncio.to_thread(self.store.get, carry_id(session.session_id))
        if found is None:
            raise _not_open(session)
        return found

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
        """지시를 진행 중 run 에 전달한다 — 턴을 **먼저** ``delivering`` 으로 남기고 결과로 정한다.

        먼저 남기는 이유 둘: 같은 ``message_id`` 의 두 번째 요청 (동시 · 취소 뒤 재시도) 은 저장소의
        멱등 추가에서 기존 턴을 받아 전달하지 않는다 — 여러 control plane 이 저장소를 함께 쓰므로
        프로세스 잠금으로는 막지 못한다. 그리고 전달하는 사이 run 이 끝나면 다음 run 의 제출이 이
        턴의 확정을 기다린다 (`_await_steers`) — 접수된 지시만 이력에 싣는다 (#1197).
        추가 · 전달 · 확정은 요청의 취소를 넘긴다 — 새로 남긴 턴은 결과를 기록한 뒤에 취소를 올린다.
        """
        sid, run_id = session.session_id, session.active_run
        appended, canceled = await outlast_thread(
            self.store.append_turn,
            sid,
            TurnRole.STEER,
            message.text,
            message_id=message.message_id,
            run_id=run_id,
            state=TurnState.DELIVERING,
            require_open=True,
        )
        if appended is None:  # pragma: no cover - 세션은 지우지 않는다
            raise _unknown_session()
        if appended is False:
            if canceled:
                raise asyncio.CancelledError
            raise _not_open(await self.get(sid))
        turn, created = appended
        if not created:
            if canceled:
                raise asyncio.CancelledError
            return turn
        if self._closing:
            # 닫기가 시작됐다 — 소유하지 못할 전달을 띄우지 않는다. 보내지 않았으니 ignored 다
            _, closed_canceled = await outlast_thread(
                self.store.set_turn_state,
                sid,
                turn.seq,
                TurnState.IGNORED,
                expect=TurnState.DELIVERING,
                ignored_by=IgnoreCause.FOLLOWUP,
            )
            if canceled or closed_canceled:
                raise asyncio.CancelledError
            return await self._turn(sid, turn.seq)
        key = f"{sid}:{turn.seq}"
        delivery = asyncio.create_task(
            self._send_steer(session, message, turn), name=f"session-steer:{key}"
        )
        self.deliveries[key] = delivery
        delivery.add_done_callback(lambda _: self.deliveries.pop(key, None))
        while not delivery.done():
            try:
                await asyncio.shield(delivery)
            except asyncio.CancelledError:
                # 요청의 취소 — 기록될 때까지 기다린 뒤 올린다 (태스크 자신의 취소는 아래서 난다)
                canceled = canceled or not delivery.cancelled()
        result = delivery.result()
        if canceled:
            raise asyncio.CancelledError
        return result

    async def _send_steer(
        self, session: SessionRecord, message: SessionMessage, turn: SessionTurn
    ) -> SessionTurn:
        """전달하고 결과를 조건부 갱신으로 기록한다 — 마감 확정에 졌으면 저장소의 상태를 따른다."""
        sid, run_id = session.session_id, session.active_run
        steer_id = (
            None if message.message_id is None else self.steer_id_for(sid, message.message_id)
        )
        accepted = False
        try:
            # httpx 의 float timeout 은 단계별이라 한 호출이 그보다 길 수 있다 — 총 시간을 묶는다
            async with asyncio.timeout(STEER_DELIVERY_TIMEOUT_S):
                if "graph" in session.target:
                    assert self.runs is not None  # noqa: S101 — graph 세션은 runs 가 있을 때만 열린다
                    receipt = await self.runs.steer(
                        run_id, message.text, by=message.by, steer_id=steer_id
                    )
                    accepted = receipt is not None and receipt.supported
                elif self.direct is not None:
                    receipt_direct = await self.direct.steer(
                        run_id, message.text, by=message.by, steer_id=steer_id
                    )
                    accepted = receipt_direct.supported
        except AaestroError as err:
            # NF_001 (이미 끝남) · VAL_002 · 승인 대기 — 새 run 을 내지 않고 알린다
            log.info(
                "session steer unavailable",
                session_id=sid,
                run_id=run_id,
                error_code=str(err.code),
            )
        except TimeoutError:
            # 결과를 모른다 — 마감 확정과 같은 쪽 (ignored) 으로 정한다
            log.warning("session steer delivery timed out", session_id=sid, run_id=run_id)
        except asyncio.CancelledError:
            raise  # 닫기 — 결과를 모른다. delivering 으로 남겨 마감 확정이 정한다
        except Exception:
            try:
                await self._resolve_steer(sid, turn.seq, run_id, accepted=False)
            except Exception as err:  # noqa: BLE001 — 원래 예외를 가리지 않는다 (마감이 정한다)
                log.warning(
                    "session steer not resolved after a delivery error",
                    session_id=sid,
                    seq=turn.seq,
                    run_id=run_id,
                    error_code=_error_code(err),
                )
            raise
        return await self._resolve_steer(sid, turn.seq, run_id, accepted=accepted)

    async def _resolve_steer(
        self, session_id: str, seq: int, run_id: str, *, accepted: bool
    ) -> SessionTurn:
        # run_id 는 남는다 — 그 run 에 보내려다 못 한 지시 (ignored 라 이력에 실리지 않는다)
        resolved = await asyncio.to_thread(
            self.store.set_turn_state,
            session_id,
            seq,
            TurnState.STEERED if accepted else TurnState.IGNORED,
            expect=TurnState.DELIVERING,
            ignored_by=None if accepted else IgnoreCause.FOLLOWUP,
        )
        if not resolved:
            log.warning(
                "session steer resolved after its deadline",
                session_id=session_id,
                seq=seq,
                run_id=run_id or None,
                accepted=accepted,
            )
        return await self._turn(session_id, seq)

    async def _expire_steers(
        self, turns: Sequence[SessionTurn], *, now: float
    ) -> Sequence[SessionTurn]:
        """마감이 지난 ``delivering`` 턴을 ignored 로 확정한다 — 아직 마감 전인 것을 돌려준다.

        조건부 갱신이라 그 사이 확정된 턴 (전달한 쪽 · 다른 프로세스) 은 건드리지 않는다.
        """
        live: list[SessionTurn] = []
        for turn in turns:
            if turn.state != TurnState.DELIVERING:
                continue
            if now - turn.at <= STEER_DELIVERY_DEADLINE_S:
                live.append(turn)
                continue
            expired = await asyncio.to_thread(
                self.store.set_turn_state,
                turn.session_id,
                turn.seq,
                TurnState.IGNORED,
                expect=TurnState.DELIVERING,
                ignored_by=IgnoreCause.FOLLOWUP,
            )
            if expired:
                log.warning(
                    "session steer delivery expired",
                    session_id=turn.session_id,
                    seq=turn.seq,
                    run_id=turn.run_id or None,
                )
        return live

    async def _await_steers(
        self, session_id: str, *, wait: bool = True
    ) -> Sequence[SessionTurn] | None:
        """전달 중인 steer 가 확정될 때까지 (마감까지) 기다린 뒤의 턴들 — 이력을 만들기 전.

        ``wait`` 가 거짓 (주기 확인) 이면 기다리지 않는다 — 살아 있는 전달이 있으면 None.
        마감은 저장소 시계 (``at``) 와 이 서비스 시계를 견준다 — 둘이 어긋나도 끝나게 반복 수로도
        묶는다. 상한에 닿으면 전달 중인 턴 없이 (이력은 그것을 싣지 않는다) 간다.
        """
        for _ in range(STEER_WAIT_ROUNDS):
            turns = await asyncio.to_thread(self.store.turns, session_id)
            if not any(t.state == TurnState.DELIVERING for t in turns):
                return turns
            if await self._expire_steers(turns, now=self.clock()):
                if not wait:
                    return None
                await self.sleep(STEER_DELIVERY_POLL_S)
            # 마감 확정 뒤에는 바로 다시 읽는다 — 그 사이 전달한 쪽이 확정했을 수 있다
        log.warning("session steer wait gave up, going on without it", session_id=session_id)
        return turns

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
        ignored_by: IgnoreCause | None = None,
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
            ignored_by=ignored_by,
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

    async def advance(
        self, session_id: str, *, raise_for: int | None = None, wait_steers: bool = True
    ) -> None:
        """Submit the oldest queued message if the session has no run — 세션당 한 번에 하나.

        제출이 실패해도 세션은 막히지 않는다: 재시도할 수 있는 오류면 턴을 큐로 되돌리고 (주기
        확인이 다시 낸다), 아니면 그 턴을 ignored 로 둔다. ``raise_for`` 턴의 실패는 그 오류를
        올린다. ``wait_steers`` 가 거짓 (주기 확인) 이면 전달 중 steer 를 기다리지 않고 다음 주기로
        미룬다 — 한 세션이 다른 세션의 확인을 붙잡지 않게.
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
                submitted = await self._submit(session, turn, wait_steers=wait_steers)
            except AaestroError as err:
                if turn.seq == raise_for:
                    raise
                if err.retryable:
                    return
                continue
            if submitted is not None:
                return

    async def _submit(
        self, session: SessionRecord, turn: SessionTurn, *, wait_steers: bool = True
    ) -> str | None:
        """한 턴을 run 으로 낸다 — 낸 run id, 다른 쪽이 먼저 잡았거나 전달 중 steer 를 기다리지 않고
        미뤘으면 None (턴은 큐에 남는다)."""
        sid, target = session.session_id, session.target
        task_input = await self._input(sid, turn, wait_steers=wait_steers)
        if task_input is None:
            return None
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
                    # 채널 세션의 run 은 채널 run 이다 — #1080 범위 (결과 · 게이트 · 결정) 를 지난다
                    submitted_by=(
                        "channel" if session.created_by == SessionCreator.CHANNEL else "operator"
                    ),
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
        """잡은 run 의 턴을 큐로 되돌리고 놓는다 — 정리 경로라 동기다.

        ``state`` 가 ignored 면 run 이 되지 못한 제출이다 (닫힌 세션의 큐).
        """
        cause = IgnoreCause.SUBMISSION if state == TurnState.IGNORED else None
        for turn in self.store.turns(session_id):
            if turn.run_id == run_id and turn.state == TurnState.SUBMITTED:
                self.store.set_turn_state(
                    session_id,
                    turn.seq,
                    state,
                    run_id="",
                    expect=TurnState.SUBMITTED,
                    ignored_by=cause,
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
            self.store.set_turn_state,
            session_id,
            turn.seq,
            state,
            run_id="",
            expect=expect,
            ignored_by=None if retryable else IgnoreCause.SUBMISSION,
        )
        if run_id:
            await asyncio.to_thread(self.store.release_active, session_id, run_id)

    async def _input(
        self, session_id: str, turn: SessionTurn, *, wait_steers: bool = True
    ) -> dict[str, Any] | None:
        """run 입력 — 이번 메시지와 (선언했으면) 이어받은 앞 세션 · 창 요약 · 그 앞의 대화 이력.

        이어받은 몫은 run 을 시작할 때마다 계산한다 — 저장하지 않으므로 앞 세션의 요약이 끝나면
        다음 run 부터 발췌 대신 요약이 실린다.
        """
        session = await self.get(session_id)
        target = session.target
        task_input: dict[str, Any] = {str(target["input_key"]): turn.text}
        history_key = target.get("history_key")
        if history_key is not None:
            found = await self._await_steers(session_id, wait=wait_steers)
            if found is None:
                return None
            turns = found
            size = target.get("history_turns")
            history = _history(turns, before=turn.seq, size=size)
            task_input[str(history_key)] = [*await self._carried_or_none(session), *history]
            if size is not None:
                try:
                    self._fold_window(session, turns, before=turn.seq, size=int(size))
                except Exception as err:  # noqa: BLE001 — 창 요약은 덤이다, 이력은 이미 잘라 실었다
                    # 저장된 target 은 생성 검증을 다시 지나지 않는다 — 값이 섞여 종류 이름만
                    log.warning(
                        "session window summary not prepared",
                        session_id=session_id,
                        error_code=_error_code(err),
                        exception_type=type(err).__name__,
                    )
        return task_input

    async def _carried_or_none(self, session: SessionRecord) -> _Entries:
        """run 입력의 이어받은 몫 — 앞 세션을 읽지 못하면 접두 없이 간다 (run 을 막지 않는다).

        닫힌 세션 요약은 `_carried` 를 그대로 쓴다 — 거기서는 실패가 재시도 (CLOSED 유지) 여야 한다.
        """
        try:
            return await self._carried(session)
        except AaestroError as err:
            log.warning(
                "session carried history not loaded",
                session_id=session.session_id,
                error_code=err.code,
            )
            return []

    async def _carried(self, session: SessionRecord) -> _Entries:
        """이어받은 앞 세션의 몫 — 요약이 끝났으면 요약 하나, 아니면 마지막 몇 턴의 발췌."""
        if not session.carried_from:
            return []
        prev = await asyncio.to_thread(self.store.get, session.carried_from)
        if prev is None:
            return []
        if prev.status == SessionStatus.COMPACTED and prev.summary:
            at = prev.closed_at if prev.closed_at is not None else prev.last_activity
            return [{"role": str(TurnRole.SUMMARY), "text": prev.summary, "at": at}]
        turns = await asyncio.to_thread(self.store.turns, prev.session_id)
        return _history(turns, before=math.inf)[-CARRY_EXCERPT_TURNS:]

    # --- 요약 -------------------------------------------------------------------

    def _own(self, key: str, work: Callable[[], Awaitable[None]]) -> None:
        """요약을 소유 태스크로 띄운다 — 같은 키가 이미 돌면 띄우지 않는다 (07 Async 5)."""
        if self._closing or key in self.summaries:
            return
        self.summaries[key] = asyncio.create_task(self._owned(key, work), name=f"session-{key}")

    async def _owned(self, key: str, work: Callable[[], Awaitable[None]]) -> None:
        try:
            await work()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 — 기록하고 끝낸다, 닫힌 세션은 주기 확인이 다시 띄운다
            log.warning("session summary task failed", session_key=key, error_code=_error_code(err))
        finally:
            if self.summaries.get(key) is asyncio.current_task():
                del self.summaries[key]

    def _compacts(self, session: SessionRecord) -> bool:
        """요약을 선언했는가 — 준비 (`_summarizer`) 와 달리 예외를 내지 않는다."""
        target = session.target
        return (
            target.get("compactor") is not None
            and target.get("compactor_template") is not None
            and self.direct is not None
        )

    def _summarizer(self, session: SessionRecord) -> tuple[StateSummarizer, NodeSpec] | None:
        """세션 배포의 요약 에이전트 — 선언이 없으면 None."""
        if not self._compacts(session) or self.direct is None:
            return None
        target = session.target
        compactor, template = target["compactor"], target["compactor_template"]
        deployment = target.get("deployment")
        runtime = _DeploymentRuntime(
            self.direct, str(compactor), None if deployment is None else str(deployment)
        )
        graph = str(target.get("graph") or DIRECT_GRAPH)
        return (
            StateSummarizer(runtime, graph, SUMMARY_TIMEOUT_S),
            NodeSpec(id=str(template), agent=str(compactor)),
        )

    async def _summarize(self, session: SessionRecord, entries: _Entries) -> str:
        """요약 에이전트를 한 번 부른다 — 턴 글은 변수 ``items`` 로만 간다 (데이터)."""
        plan = self._summarizer(session)
        assert plan is not None  # noqa: S101 — 호출자가 확인했다
        summarizer, node = plan
        # direct run id — 요약은 어느 run 도 아니다 (run space · run 기록에 닿지 않는다)
        run_id = f"{DIRECT_RUN_PREFIX}{new_ulid()}"
        return await summarizer.summarize(node, entries, run_id=run_id, trace_id=run_id)

    async def _summarize_closed(self, session_id: str) -> None:
        """닫힌 세션을 요약으로 접는다 — 기록은 조건부 갱신이라 둘이 돌아도 하나만 남는다."""
        session = await asyncio.to_thread(self.store.get, session_id)
        if session is None or session.status != SessionStatus.CLOSED:
            return
        if not self._compacts(session):
            return
        # 저장소 읽기 실패는 일시 장애일 수 있어 CLOSED 로 남겨 재시도한다 — 그 뒤의 준비 · 호출
        # 실패는 다시 해도 같으므로 COMPACTION_FAILED 로 굳힌다 (주기 확인이 끝없이 띄우지 않게).
        # 닫을 때 전달 중이던 steer 는 확정을 기다린다 — 접수된 것만 요약에 실린다
        turns = await self._await_steers(session_id) or []
        carried = await self._carried(session)
        try:
            entries = _newest_within([*carried, *_history(turns, before=math.inf)])
            # 접을 것이 없어도 닫는다 — CLOSED 면 주기 확인이 끝없이 다시 띄운다 (빈 요약 = 빈 발췌)
            text = await self._summarize(session, entries) if entries else ""
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 — 실패도 기록한다 (다음 세션은 발췌로 간다)
            log.warning(
                "session summary failed",
                session_id=session_id,
                error_code=_error_code(err),
                exc_info=err,
            )
            await asyncio.to_thread(
                self.store.set_summary,
                session_id,
                "",
                SessionStatus.COMPACTION_FAILED,
                expect=SessionStatus.CLOSED,
            )
            return
        stored = await asyncio.to_thread(
            self.store.set_summary,
            session_id,
            text,
            SessionStatus.COMPACTED,
            expect=SessionStatus.CLOSED,
        )
        log.info(
            "session summarized", session_id=session_id, summary_chars=len(text), stored=stored
        )

    def _fold_window(
        self, session: SessionRecord, turns: Sequence[SessionTurn], *, before: int, size: int
    ) -> None:
        """창 밖으로 밀린 턴이 충분하면 요약 한 건으로 접는다 — 기다리지 않는다."""
        if self._summarizer(session) is None:
            return
        plan = _fold_plan(turns, before=before, size=size)
        sid = session.session_id
        if plan is None or self._window_failed.get(sid) == plan[1]:
            # shortcut: 실패한 창은 덮을 턴이 늘 때까지 다시 묻지 않는다 — 실패가 이어지면 run 마다
            # 한 번이 아니라 새 턴이 창을 밀 때마다 한 번이다. 실패가 잦으면 시간 backoff 를 더한다
            return
        entries, cutoff = plan
        self._own(f"{sid}:window", functools.partial(self._fold, session, entries, cutoff))

    async def _fold(self, session: SessionRecord, entries: _Entries, cutoff: int) -> None:
        sid = session.session_id
        try:
            text = await self._summarize(session, entries)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 — 창 요약 실패는 run 을 막지 않는다 (잘라낸다)
            self._window_failed[sid] = cutoff
            log.warning(
                "session window summary failed",
                session_id=sid,
                error_code=_error_code(err),
                exc_info=err,
            )
            return
        self._window_failed.pop(sid, None)
        await asyncio.to_thread(
            self.store.append_turn,
            sid,
            TurnRole.SUMMARY,
            text,
            message_id=f"{SUMMARY_PREFIX}{cutoff}",
            state=TurnState.DONE,
            require_open=True,
        )
        log.info("session window summarized", session_id=sid, summary_chars=len(text))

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

    async def _finish(
        self, session_id: str, run_id: str, output: Mapping[str, Any], *, wait_steers: bool = True
    ) -> None:
        """끝난 run 을 마무리하고 큐를 잇는다."""
        await self._settle(session_id, run_id, output)
        await self.advance(session_id, wait_steers=wait_steers)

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
        try:
            delivering = await asyncio.to_thread(self.store.turns_in_state, TurnState.DELIVERING)
            await self._expire_steers(delivering, now=self.clock())
        except Exception as err:  # noqa: BLE001 — 확정 실패가 큐 진행을 막지 않는다 (다음 주기)
            log.warning("session steer expiry failed", error_code=_error_code(err))
        sessions = await asyncio.to_thread(self.store.list)
        for session in sessions:
            try:
                await self._resummarize(session)
            except Exception as err:  # noqa: BLE001 — 한 세션의 실패가 다른 세션을 막지 않는다
                log.warning(
                    "session summary not restarted",
                    session_id=session.session_id,
                    error_code=_error_code(err),
                )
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
                await self.advance(session_id, wait_steers=False)
            except Exception as err:  # noqa: BLE001 — 같다
                log.warning(
                    "session queue not advanced", session_id=session_id, error_code=_error_code(err)
                )

    async def _resummarize(self, session: SessionRecord) -> None:
        """닫혀 넘어간 세션의 요약이 이 프로세스에서 돌지 않고 유예가 지났으면 다시 띄운다.

        닫은 프로세스가 요약 중일 수 있어 유예를 둔다 — 겹쳐 돌아도 기록은 하나만 남는다.
        """
        sid = session.session_id
        if (
            session.status != SessionStatus.CLOSED
            or sid in self.summaries
            or not self._compacts(session)
            or self.clock() - (session.closed_at or 0.0) < SUMMARY_GRACE_S
        ):
            return
        if await asyncio.to_thread(self.store.get, carry_id(sid)) is None:
            return
        self._own(sid, functools.partial(self._summarize_closed, sid))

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
                output = await self._graph_output(run_id)
                await self._finish(sid, run_id, output, wait_steers=False)
            return
        if run_id in self.tasks:
            return
        if run_id in self._unfinished:
            _, output = self._unfinished[run_id]
            await self._settle(sid, run_id, output)
            del self._unfinished[run_id]
            await self.advance(sid, wait_steers=False)
            return
        turns = await asyncio.to_thread(self.store.turns, sid)
        if any(t.message_id == f"{REPLY_PREFIX}{run_id}" for t in turns):
            # 답 턴이 있으면 실행은 끝났다 — 마무리만 하고 다시 돌리지 않는다
            await self._finish(sid, run_id, {}, wait_steers=False)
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


def carry_id(session_id: str) -> str:
    """이어받는 세션의 id — 옛 세션에서 유도한다 (같은 옛 세션은 늘 같은 id)."""
    return str(uuid.uuid5(CARRY_NAMESPACE, session_id))


@dataclass(frozen=True)
class _DeploymentRuntime:
    """세션 배포의 요약 에이전트를 부르는 노드 런타임 — direct 와 같은 라우팅 (배포 · 레플리카).

    태스크 (``node_id`` = 요약 템플릿) 는 요약기가 만든 그대로 그 레플리카의 Control API 로 보낸다.
    shortcut: 취소를 지원하지 않는다 — 요약 timeout 뒤에도 원격 태스크는 자기 마감까지 돈다.
    """

    direct: DirectDispatcher
    agent: str
    deployment: str | None

    async def invoke(self, node: NodeSpec, task: TaskRequest) -> TaskResult:
        routed = self.direct.prepare(
            self.agent, task.input, task.config, deployment=self.deployment
        )
        return await routed.client.invoke(task)


def _ordered(
    turns: Sequence[SessionTurn], *, before: float
) -> tuple[list[tuple[int, SessionTurn]], SessionTurn | None]:
    """``before`` 앞의 대화를 (anchor, 턴) 순서로, 그리고 가장 최근 창 요약 턴.

    steer · 답은 그 run 의 user 턴 바로 뒤에 놓는다 — 답 턴은 run 이 끝날 때 덧붙어 seq 가 그동안
    큐에 선 메시지보다 크다. 창 요약 (``summary:<cutoff>``) 이 덮은 anchor 이하의 턴은 빠진다.
    """
    anchors = {
        t.run_id: t.seq
        for t in turns
        if t.role == TurnRole.USER and t.run_id and t.state in _HISTORY_STATES
    }
    summary, cutoff = None, 0
    for t in turns:
        covered = _summary_cutoff(t)
        if covered is not None and cutoff <= covered < before:
            summary, cutoff = t, covered
    kept = [
        (anchors.get(t.run_id, t.seq), t)
        for t in turns
        if t.role in _HISTORY_ROLES and t.state in _HISTORY_STATES
    ]
    ordered = sorted(kept, key=lambda pair: (pair[0], pair[1].seq))
    return [(a, t) for a, t in ordered if cutoff < a < before], summary


def _summary_cutoff(turn: SessionTurn) -> int | None:
    if turn.role != TurnRole.SUMMARY or turn.state != TurnState.DONE:
        return None
    mid = turn.message_id or ""
    tail = mid.removeprefix(SUMMARY_PREFIX)
    return int(tail) if mid.startswith(SUMMARY_PREFIX) and tail.isdigit() else None


def _entry(turn: SessionTurn) -> dict[str, Any]:
    return {"role": str(turn.role), "text": turn.text, "at": turn.at}


def _history(turns: Sequence[SessionTurn], *, before: float, size: int | None = None) -> _Entries:
    """run 에 실을 이력 — [창 요약] + 덮이지 않은 턴 (``size`` 면 마지막 그만큼)."""
    kept, summary = _ordered(turns, before=before)
    if size is not None:
        kept = kept[-size:]
    return ([_entry(summary)] if summary else []) + [_entry(t) for _, t in kept]


def _item_chars(entry: dict[str, Any]) -> int:
    return len(summary_items([entry])[0])


def _fold_plan(
    turns: Sequence[SessionTurn], *, before: float, size: int
) -> tuple[_Entries, int] | None:
    """창 밖으로 밀린 턴을 접을 요약 입력과 덮을 마지막 anchor — 접을 것이 모자라면 None.

    run 단위 (같은 anchor 의 user · steer · 답) 로만 접는다 — 창에 걸친 run 은 남긴다. 총량 상한을
    넘으면 오래된 쪽부터 상한까지만 접고 나머지는 다음 접기가 잇는다. 예외는 run 하나가 앞선 요약과
    함께 상한을 넘는 경우다 — 그 run 의 오래된 턴은 요약에 실리지 않고 덮인다 (잃는다).
    """
    kept, summary = _ordered(turns, before=before)
    out, window = kept[:-size], kept[-size:]
    if len(out) < max(2, size):
        return None
    in_window = {anchor for anchor, _ in window}
    groups: dict[int, _Entries] = {}
    for anchor, turn in out:
        if anchor not in in_window:
            groups.setdefault(anchor, []).append(_entry(turn))
    entries = [_entry(summary)] if summary else []
    total, cutoff = sum(map(_item_chars, entries)), None
    for anchor, group in groups.items():
        added = sum(map(_item_chars, group))
        if total + added > SUMMARY_PROMPT_MAX_CHARS:
            if cutoff is None:
                # 앞선 요약은 늘 남긴다 — 빠지면 cutoff 앞 대화가 요약에서도 이력에서도 사라진다.
                # shortcut: 상한을 넘는 run 하나의 오래된 턴은 요약 없이 덮인다, 잃지 않으려면
                # run 안에서 나누어 접는다 (anchor 보다 잘게 덮을 cutoff 가 필요하다)
                kept_run = _newest_within(group, budget=SUMMARY_PROMPT_MAX_CHARS - total)
                entries, cutoff = [*entries, *kept_run], anchor
            break
        entries, total, cutoff = [*entries, *group], total + added, anchor
    return None if cutoff is None else (entries, cutoff)


def _newest_within(entries: _Entries, *, budget: int = SUMMARY_PROMPT_MAX_CHARS) -> _Entries:
    """요약 입력 — 항목마다 자른 길이로 재서 ``budget`` 안의 최신 쪽만."""
    total, start = 0, len(entries)
    while start > 0 and total + _item_chars(entries[start - 1]) <= budget:
        start -= 1
        total += _item_chars(entries[start])
    return entries[start:]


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
    view = {
        "seq": turn.seq,
        "role": str(turn.role),
        "text": turn.text,
        # 전달 중은 내부 상태다 — 밖에는 접수와 같은 steered 로 보인다
        "state": str(TurnState.STEERED if turn.state == TurnState.DELIVERING else turn.state),
        "at": turn.at,
        "run_id": turn.run_id or None,
        "message_id": turn.message_id,
    }
    # 사유가 있는 ignored 턴에만 — 다른 턴의 응답 모양은 그대로다
    if turn.ignored_by is not None:
        view["ignored_by"] = str(turn.ignored_by)
    return view


def turns_view(turns: Sequence[SessionTurn]) -> _Entries:
    return [turn_view(turn) for turn in turns]


__all__ = [
    "CARRY_EXCERPT_TURNS",
    "MAX_HISTORY_TURNS",
    "MAX_SESSION_MESSAGE_CHARS",
    "SESSION_CLAIM_GRACE_S",
    "SESSION_SWEEP_INTERVAL_S",
    "MessageOutcome",
    "SessionCreation",
    "SessionMessage",
    "SessionService",
    "SessionTarget",
    "carry_id",
    "session_view",
    "turn_view",
]
