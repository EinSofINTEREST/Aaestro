"""Agent Control API server.

agentd 가 컨테이너 내부에서 서빙하는 표준 API. Runtime layer 외에는 직접
호출하지 않는다.

태스크 실패는 데몬을 죽이지 않는다 — 최상위 핸들러가 uncaught exception 을
``INTERNAL`` 로 변환해 구조화 응답으로 돌려준다.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import structlog
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH
from fastapi import APIRouter, FastAPI, Request, Response, status
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

from aaestro.agentd.slots import HELD_SLOT, Slot
from aaestro.agentd.telemetry import JOINED_EXECUTION, UNIT_STARTED
from aaestro.body_limit import read_capped
from aaestro.core.agent import (
    MAX_PENDING_STEERS,
    BaseAgent,
    HealthState,
    HealthStatus,
    Intervention,
    SteerDropReason,
    SteerRecord,
    SteerState,
    TaskKey,
    TaskProgress,
    TaskRequest,
    TaskResult,
    TaskStatus,
    Unsteerable,
    check_steer,
)
from aaestro.core.decision import Band
from aaestro.core.errors import AaestroError, AaestroErrorPayload, ErrorCategory, ErrorCode
from aaestro.core.events import DoneEvent, ErrorEvent, TaskEvent, ToolCallEvent, ToolResultEvent
from aaestro.core.identifiers import identifier_problem
from aaestro.core.tools import is_mcp_tool
from aaestro.http_auth import AdmitBeforeRouting, admit_first, require_token
from aaestro.http_errors import (
    ErrorBoundary,
    request_validation_error,
    status_for,
    unroutable_problem,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Coroutine

    from starlette.types import Receive, Scope, Send

DEFAULT_MAX_CONCURRENT_TASKS = 4
HEALTH_PATH = "/v1/health"
"""토큰 없이 닿는 유일한 경로 — Docker healthcheck 가 직접 부른다 (02 API Rules 4)."""
SSE_MEDIA_TYPE = "text/event-stream"
MAX_STEER_RECORDS = 256
"""끝난 (applied · dropped) 개입 기록의 상한 — 넘으면 가장 오래 끝난 것부터 잊는다.

``queued`` 는 세지 않는다 — 실행기의 대기열 상한 (태스크당) 이 이미 묶는다."""


class Acknowledgement(BaseModel):
    """A minimal acknowledgement body.

    부수효과만 있는 엔드포인트의 응답 — ad-hoc dict 대신 모델을 쓴다.
    """

    model_config = ConfigDict(frozen=True)

    status: str = "accepted"


class SteerRequest(BaseModel):
    """`/v1/steer/{task_id}` 본문.

    길이·대기 수 상한은 대기열을 쥔 실행기가 ``VAL_002`` 로 판정한다 — 여기서 걸면 본문 검증
    실패 핸들러의 일반 ``VAL_00x`` 로 나가 상한 사유(``SteerProblem``)와 모양이 갈린다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    by: str
    id: str | None = None
    """있으면 개입 기록을 남긴다 — ``GET /v1/steers/{id}`` 로 결말을 본다."""


class TaskList(BaseModel):
    """`GET /v1/tasks` 응답 — 진행 중 실행을 시작 순서로."""

    model_config = ConfigDict(frozen=True)

    tasks: list[TaskProgress]


@dataclass(frozen=True)
class _Tracked:
    """추적 중인 실행 하나 — ref 는 agentd 가 실행마다 발급하는 불투명 값이다 (권한 경계 아님)."""

    ref: str
    task: TaskRequest
    started_at: datetime
    runner: asyncio.Task[Any]


@dataclass(frozen=True)
class _OpenIntervention:
    """커스텀 실행기에 넘기고 아직 결말을 듣지 못한 개입 — 로그에 실을 것만 (본문 없음)."""

    key: TaskKey
    run_id: str
    by: str
    steer_id: str | None


class AgentRuntime:
    """The agent state a Control API server exposes.

    Control API 가 노출하는 에이전트 상태. 서버는 이 계약만 알고, 실행 방식은
    executor 가 결정한다.
    """

    def __init__(
        self,
        *,
        agent: str,
        executor: Any,
        card: dict[str, Any] | None = None,
        health: Callable[[], HealthStatus] | None = None,
        reload: Callable[[], Awaitable[dict[str, Any] | None]] | None = None,
        max_concurrent_tasks: int = DEFAULT_MAX_CONCURRENT_TASKS,
    ) -> None:
        self.agent = agent
        self.executor = executor
        self._card = card or {"name": agent}
        self._health = health
        self._reload = reload
        # direct 요청과 그래프 태스크가 같은 큐를 공유한다 (02 Direct Request Rules 5)
        self.semaphore = asyncio.Semaphore(max_concurrent_tasks)
        self.draining = False
        # 같은 키로 겹친 태스크는 등록 순서대로 쌓인다 — 취소는 전부에 닿고 (겹친 invoke 는 한
        # 실행을 기다린다, #416), 끝난 태스크는 자기 자리만 빠진다 (먼저 끝난 쪽이 남의 자리를
        # 지우지 않게)
        self._inflight: dict[TaskKey, list[asyncio.Task[Any]]] = {}
        # ``run`` 의 진행 중 실행과 그것을 기다리는 호출 수 — 같은 키는 칸을 하나만 쓴다 (#416)
        self._runs: dict[TaskKey, asyncio.Task[TaskResult]] = {}
        self._waiters: dict[asyncio.Task[TaskResult], int] = {}
        # ref → 추적 중인 실행 (GET /v1/tasks · ref 지목 steer)
        self._tracked: dict[str, _Tracked] = {}
        # 개입 기록 — queued 는 키와 함께 따로 쥐어 태스크가 끝나면 dropped 로 접는다
        self._steer_records: dict[str, SteerRecord] = {}
        self._queued_steers: dict[str, TaskKey] = {}
        self._resolved_steers: deque[str] = deque()
        # 커스텀 실행기 (intervene) 에 넘긴 아직 끝나지 않은 개입 — 내부 토큰 → 키. id 없는 것도
        # 세어야 대기 상한 · pending_steers 가 맞다
        self._interventions: dict[str, _OpenIntervention] = {}
        # 칸을 얻어 실행기에 닿은 실행 — 칸을 기다리는 실행은 개입 훅에 넘기지 않는다 (not_started)
        self._started: set[asyncio.Task[Any]] = set()

    def card(self) -> dict[str, Any]:
        """A2A AgentCard."""
        return dict(self._card)

    def health(self) -> HealthStatus:
        """에이전트 상태 — drain 중에는 degraded 로 보고한다."""
        status_ = self._health() if self._health else HealthStatus(status=HealthState.HEALTHY)
        if self.draining:
            return HealthStatus(
                status=HealthState.DEGRADED,
                components=status_.components,
            )
        return status_

    async def reload(self) -> bool:
        """promptset/skillset 무중단 리로드 — 리로드할 것이 없는 실행기면 False.

        훅이 새 AgentCard 를 돌려주면 그것으로 바꾼다: card 의 skill 목록은 실제로 로드된
        도구와 일치해야 한다 (03 AgentCard 1). 훅이 실패하면 예외가 그대로 올라가고 card 도
        실행기도 이전 상태로 남는다.
        """
        if self._reload is None:
            return False
        card = await self._reload()
        if card is not None:
            self._card = dict(card)
        return True

    def track(self, request: TaskRequest, task: asyncio.Task[Any]) -> None:
        """진행 중 태스크를 등록한다 — 취소 · 목록 · ref 지목 steer 의 추적용.

        키는 멱등 캐시와 같은 ``TaskRequest.key`` 다: id 만으로 잡으면 peer 가 같은 id 의
        A2A 태스크로 진행 중 노드 태스크의 자리를 덮을 수 있다 (#400). 그 키의 실행이 모두
        끝나면 남은 queued 개입 기록을 ``dropped(task_ended)`` 로 접는다 — 실행기 종류와 무관하게.
        """
        key = request.key
        ref = uuid4().hex
        self._tracked[ref] = _Tracked(
            ref=ref, task=request, started_at=datetime.now(UTC), runner=task
        )
        self._inflight.setdefault(key, []).append(task)

        def forget(_done: asyncio.Task[Any]) -> None:
            self._tracked.pop(ref, None)
            self._started.discard(task)
            tasks = self._inflight.get(key, [])
            if task in tasks:
                tasks.remove(task)
            if not tasks:
                self._inflight.pop(key, None)
                for steer_id in [s for s, k in self._queued_steers.items() if k == key]:
                    self._resolve_steer(
                        steer_id, SteerState.DROPPED, reason=SteerDropReason.TASK_ENDED
                    )
                ended = [t for t, o in self._interventions.items() if o.key == key]
                self._log_interventions_ended([self._interventions.pop(token) for token in ended])

        task.add_done_callback(forget)

    def tasks(self) -> list[TaskProgress]:
        """진행 중 실행 목록 — 시작 순서. 루프의 위치는 실행기가 알리면 싣는다."""
        hook = self._intervene_hook()
        steerable = hook is not None or callable(getattr(self.executor, "steer", None))
        progress = getattr(self.executor, "progress", None)
        listed = []
        for tracked in sorted(self._tracked.values(), key=lambda t: t.started_at):
            task = tracked.task
            loop = progress(task.key) if callable(progress) else None
            # 커스텀 실행기의 대기 수는 agentd 가 센다 — 실행기가 진행을 알리지 않아도 된다
            started = tracked.runner in self._started
            if hook is not None and not started:
                # progress 는 키 단위라 같은 키의 먼저 시작한 실행 것일 수 있다 — 이 실행은 시작 전
                loop = None
            counted = self._open_interventions(task.key) if hook is not None and started else None
            reason = _unsteerable(task, loop, steerable=steerable, counted=counted)
            pending = counted if counted is not None else (loop.pending if loop else 0)
            listed.append(
                TaskProgress(
                    ref=tracked.ref,
                    task_id=task.task_id,
                    source=task.source,
                    a2a_caller=task.caller,
                    run_id=task.run_id,
                    node_id=task.node_id,
                    graph=task.trace.graph,
                    started_at=tracked.started_at,
                    turn=loop.turn if loop else 0,
                    max_turns=loop.max_turns if loop else None,
                    phase=loop.phase if loop else None,
                    last_tool=loop.last_tool if loop else None,
                    steerable=reason is None,
                    unsteerable=reason,
                    pending_steers=pending,
                    compactions=loop.compactions if loop else 0,
                    last_compaction=loop.last_compaction if loop else None,
                )
            )
        return listed

    def steer_record(self, steer_id: str) -> SteerRecord | None:
        """id 로 남긴 개입 기록 — 없거나 이미 잊었으면 None."""
        return self._steer_records.get(steer_id)

    def cancel(self, task_id: str) -> bool:
        """Control API 로 들어온 진행 중 태스크를 취소한다. 없으면 False.

        취소를 부를 수 있는 것은 Control API 뿐이므로 대상도 그쪽 태스크뿐이다 — peer 가 만든
        동명 태스크는 이 id 로 가리켜지지 않는다.
        """
        tasks = self._inflight.get(TaskKey.from_control(task_id))
        if not tasks:
            return False
        for task in list(tasks):
            # 이미 끊기는 중인 실행 (마지막 호출자가 떠남 등) 에 다시 걸면 정리 단계가 잘린다
            if not task.cancelling():
                task.cancel()
        return True

    async def run(self, task: TaskRequest) -> TaskResult:
        """Run a task inside the shared concurrency cap, tracked for cancel and drain.

        동시 실행 상한 안에서 추적된 채 태스크를 실행합니다. Control API 의 ``/invoke`` 와 A2A
        수신 입구가 같이 쓴다 — 같은 큐 (02 Direct Request Rules 5).

        - 같은 키로 진행 중인 실행이 있으면 칸을 잡지 않고 그 결과를 기다린다. 기다리는 쪽이 모두
          떠나면 실행을 끊는다
        - 태스크 마감 (``config.timeout_s``) 은 칸 대기를 포함한다 — 대기 중 지나면 실행하지 않고
          ``TO_001`` 실패로 답한다 (호출자가 포기한 태스크가 돌지 않게, 03 A2A Client Rules 4)
        - drain 중이면 실행하지 않고 ``RT_005`` (retryable) 실패로 답한다: A2A 는 실패를 결과로
          돌려준다. 대기 중인 실행도 추적되므로 drain 이 기다린다

        Raises:
            asyncio.CancelledError: 이 호출이 취소됐을 때 — ``/cancel`` 로 실행이 끊긴 것은
                ``canceled`` 결과다.
        """
        if self.draining:
            return TaskResult.failed(task, _draining_error(self))
        key = task.key
        running = self._runs.get(key)
        # 끝났거나 (완료 콜백 전) 끊기는 중인 실행에는 잇지 않는다 — 새로 시작하면 실행기 층이
        # 앞선 실행 뒤에 세우고, 그것이 취소로 끝나면 처음부터 다시 실행한다
        deadline = asyncio.get_running_loop().time() + task.config.timeout_s
        joined = False
        if running is None or running.done():
            running = self._start(task, self._admitted(task, deadline))
        elif running.cancelling():
            # 끊기는 중인 실행이 정리하며 칸을 쥔 동안 칸을 하나 더 잡지 않는다 — 대체 실행은
            # 그것이 끝난 뒤에 칸을 잡고, 그 사이 들어온 재시도는 이 대체 실행에 합류한다
            running = self._start(task, self._admitted(task, deadline, after=running))
        else:
            joined = True
        self._waiters[running] = self._waiters.get(running, 0) + 1
        # 합류한 호출만 자기 마감까지 기다린다 — 새 실행은 이 호출의 마감으로 돌고 TO_001 을
        # 실행이 낸다. 만료로 떠나도 대기자 수 규칙은 같다: 남은 대기자가 있으면 실행은 계속
        # 돌고, 마지막이면 끊긴다 (결과를 받을 쪽이 없다)
        waiting = asyncio.timeout_at(deadline if joined else None)
        try:
            async with waiting:
                return await asyncio.shield(running)
        except TimeoutError:
            if not waiting.expired():
                raise  # 실행이 던진 TimeoutError — 대기 마감이 아니다
            if task.decision is not None:
                # 결과는 합류한 실행이 센다 — 여기서는 세지 않는다
                return self.undecided(task, counted=False)
            # 합류한 실행은 이미 시작했을 수 있다 — started 표시를 붙이지 않는다 (A2A_003)
            return TaskResult.failed(task, _joined_timeout_error(self, task))
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # 호출자가 떠났다 — 끊긴 것은 이쪽이다
            return TaskResult.canceled(task)
        finally:
            self._waiters[running] -= 1
            if not self._waiters[running]:
                del self._waiters[running]
                running.cancel()  # 아무도 기다리지 않는 실행은 돌릴 이유가 없다 (끝났으면 무시)

    def _start(
        self, task: TaskRequest, work: Coroutine[Any, Any, TaskResult]
    ) -> asyncio.Task[TaskResult]:
        key = task.key
        running = asyncio.create_task(work)
        self._runs[key] = running

        def forget(_done: asyncio.Task[TaskResult]) -> None:
            # 늦게 도는 옛 실행의 콜백이 그 사이 들어선 새 실행 자리를 지우지 않게
            if self._runs.get(key) is running:
                del self._runs[key]

        running.add_done_callback(forget)
        self.track(task, running)
        return running

    async def _admitted(
        self,
        task: TaskRequest,
        deadline: float,
        *,
        after: asyncio.Task[TaskResult] | None = None,
    ) -> TaskResult:
        """칸을 얻으면 남은 마감으로 실행한다 — ``after`` 가 있으면 그것이 끝난 뒤에 칸을 잡는다.

        취소로 끝나면 ``canceled`` 로 한 번 센다 — 기다리는 호출 수와 무관하게 실행 하나당 한 번.
        """
        started = asyncio.get_running_loop().time()
        UNIT_STARTED.set(started)  # 실행기가 막은 재실행도 같은 기준점으로 잰다
        try:
            if after is not None:
                try:
                    async with asyncio.timeout_at(deadline):
                        await asyncio.wait({after})
                except TimeoutError:
                    return self.unrun(task, started)
            admitted = await self.take_slot(task, deadline)
            if isinstance(admitted, TaskResult):
                return admitted
            self.mark_started()
            slot = Slot(self.semaphore, deadline)
            HELD_SLOT.set(slot)  # 이 실행 태스크의 문맥 — peer 를 기다리는 동안 빌려준다
            try:
                if _undecidable(self, admitted):
                    return TaskResult.completed(admitted, output=dict(UNCERTAIN_OUTPUT))
                result: TaskResult = await self.executor.execute(admitted)
                return result
            finally:
                slot.release()
        except asyncio.CancelledError:
            self.record_canceled(task, started)
            raise

    def record_canceled(self, task: TaskRequest, started: float) -> None:
        """취소로 끝난 실행을 메트릭에 센다 — 실행기는 취소를 전파만 하고 결과로 세지 않는다.

        실행기 층에서 앞선 실행에 합류한 단위는 세지 않는다 — 그 결과는 소유한 실행이 센다.
        세는 창구가 없는 실행기 (echo · 커스텀 entrypoint) 면 아무 일도 하지 않는다.
        """
        if JOINED_EXECUTION.get():
            return
        record = getattr(self.executor, "record_canceled", None)
        if callable(record):
            # 칸 대기를 포함한다 — 실행 전에 취소된 단위는 실행 시작 시각이 없다
            record(task, duration_s=asyncio.get_running_loop().time() - started)

    def record_unrun(self, task: TaskRequest, started: float | None = None) -> AaestroError:
        """칸 대기 중 마감이 지난 단위를 failed 로 한 번 세고 그 TO_001 을 돌려준다 (#865).

        drain 거절 (``RT_005``) 은 세지 않는다 — 운영자 조작이라 실패율 알림의 오탐이 된다.
        """
        now = asyncio.get_running_loop().time()
        record = getattr(self.executor, "record_failed", None)
        if callable(record):
            begun = started if started is not None else UNIT_STARTED.get()
            record(task, duration_s=now - (begun if begun is not None else now))
        return _queued_timeout_error(self, task)

    def unrun(self, task: TaskRequest, started: float | None = None) -> TaskResult:
        """칸 대기 중 마감이 지난 단위의 답 — decision 태스크는 실패가 아니라 uncertain (#912)."""
        if task.decision is None:
            return TaskResult.failed(task, self.record_unrun(task, started))
        return self.undecided(task, started)

    def undecided(
        self, task: TaskRequest, started: float | None = None, *, counted: bool = True
    ) -> TaskResult:
        """마감 때문에 결정을 내지 못한 decision 태스크를 uncertain 으로 답한다.

        실행기가 답하면 WARN · unavailable 메트릭 · completed 집계가 실행기 것과 같다. 그 창구가
        없는 실행기 (echo · 커스텀 entrypoint) 는 WARN 만 남긴다.
        """
        answer = getattr(self.executor, "answer_undecided", None)
        if callable(answer):
            duration_s = None
            if counted:
                now = asyncio.get_running_loop().time()
                begun = started if started is not None else UNIT_STARTED.get()
                duration_s = now - (begun if begun is not None else now)
            result: TaskResult = answer(task, duration_s=duration_s)
            return result
        assert task.decision is not None  # noqa: S101 — 호출자가 본다
        log.warning(
            "decision task deadline reached, answering uncertain",
            agent=self.agent,
            task_id=task.task_id,
            decision_use="node",
            question=task.decision.question,
        )
        return TaskResult.completed(task, output=dict(UNCERTAIN_OUTPUT))

    def mark_started(self) -> None:
        """지금 도는 추적 실행이 칸을 얻어 실행기에 닿는다고 남긴다 — 개입 훅의 not_started 판정."""
        current = asyncio.current_task()
        if current is not None:
            self._started.add(current)

    async def take_slot(self, task: TaskRequest, deadline: float) -> TaskRequest | TaskResult:
        """칸을 얻어 남은 마감을 실은 태스크를 돌려준다 — 성공하면 호출자가 칸을 놓는다.

        대기가 마감을 넘으면 ``TO_001`` (decision 태스크는 uncertain 답), 그 사이 drain 이 시작되면
        ``RT_005`` 결과를 돌려주고 칸은 쥐지 않는다 (호출자가 포기한 태스크가 칸이 난 뒤에 돌지
        않게, 03 A2A Client Rules 4).
        """
        try:
            async with asyncio.timeout_at(deadline):
                await self.semaphore.acquire()
        except TimeoutError:
            return self.unrun(task)
        remaining = deadline - asyncio.get_running_loop().time()
        refusal = (
            TaskResult.failed(task, _draining_error(self))
            if self.draining
            else self.unrun(task)
            if remaining <= 0
            else None
        )
        if refusal is not None:
            self.semaphore.release()
            return refusal
        # 실행기의 마감은 대기에 쓴 만큼 줄어든다 — 합쳐서 config.timeout_s 다
        config = task.config.model_copy(update={"timeout_s": remaining})
        return task.model_copy(update={"config": config})

    async def steer(self, task_id: str, text: str, *, by: str, steer_id: str | None = None) -> bool:
        """진행 중 태스크에 운영자 지시를 대기시킨다 — steer 를 모르는 실행기면 False.

        진행 여부는 실행기가 안다: 서버의 추적표는 대기 중인 호출 · 스트림 생산자를 쥐지, 실행기의
        steer 창구가 열렸는지는 모른다. 대상은 Control API 공간의 태스크뿐이다.
        """
        key = TaskKey.from_control(task_id)
        ref = next((t.ref for t in self._tracked.values() if t.task.key == key), None)
        return await self._steer(key, ref, text, by=by, steer_id=steer_id)

    async def steer_ref(self, ref: str, text: str, *, by: str, steer_id: str | None = None) -> bool:
        """ref 가 가리키는 실행에 지시를 대기시킨다 — steer 를 모르는 실행기면 False.

        실행의 키 (호출자 포함) 로 보낸다 — peer 태스크를 가리킨 지시가 같은 id 의 Control
        태스크 대화에 들어가지 않게.

        Raises:
            AaestroError: ``NF_001`` if no running task has this ref.
        """
        tracked = self._tracked.get(ref)
        if tracked is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="no in-flight task for this ref",
                agent=self.agent,
            )
        return await self._steer(
            tracked.task.key, ref, text, by=by, steer_id=steer_id, runner=tracked.runner
        )

    def _intervene_hook(self) -> Callable[[TaskKey, Intervention], Awaitable[None]] | None:
        """커스텀 실행기의 ``intervene`` — 기본 실행기 (``steer``) 이거나 재정의가 없으면 None."""
        if callable(getattr(self.executor, "steer", None)):
            return None
        hook = getattr(self.executor, "intervene", None)
        # BaseAgent 의 기본 구현은 "미지원" 표시다 — 상속하지 않은 실행기는 있으면 쓴다
        if not callable(hook) or getattr(type(self.executor), "intervene", None) is (
            BaseAgent.intervene
        ):
            return None
        return hook  # type: ignore[no-any-return]

    def _open_interventions(self, key: TaskKey) -> int:
        return sum(1 for o in self._interventions.values() if o.key == key)

    async def _steer(
        self,
        key: TaskKey,
        ref: str | None,
        text: str,
        *,
        by: str,
        steer_id: str | None,
        runner: asyncio.Task[Any] | None = None,
    ) -> bool:
        steer: Any = getattr(self.executor, "steer", None)
        hook = self._intervene_hook()
        if not callable(steer) and hook is None:
            return False
        if steer_id is not None and steer_id in self._steer_records:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="steer id is already recorded",
                agent=self.agent,
                task_id=key.task_id,
                details={"field": "id", "reason": "duplicate"},
            )
        if hook is not None:
            await self._intervene(hook, key, ref, text, by=by, steer_id=steer_id, runner=runner)
            return True
        # 실행기가 모르는 키워드는 넘기지 않는다 — id 없는 Control 태스크 steer 는 예전 호출 그대로
        extra: dict[str, Any] = {}
        if key.caller is not None:
            extra["caller"] = key.caller
        if steer_id is not None:
            extra["steer_id"] = steer_id
            extra["on_applied"] = lambda turn: self._resolve_steer(
                steer_id, SteerState.APPLIED, turn=turn
            )
            extra["on_dropped"] = lambda reason: self._resolve_steer(
                steer_id, SteerState.DROPPED, reason=reason
            )
            self._record_steer(steer_id, key, ref, text)
        try:
            await steer(key.task_id, text, by=by, **extra)
        except BaseException:
            # 접수되지 않은 개입은 기록에서 지운다 — 이미 끝난 기록은 FIFO 가 쥐고 있어 둔다
            if steer_id is not None and self._queued_steers.pop(steer_id, None) is not None:
                del self._steer_records[steer_id]
            raise
        if steer_id is not None and key not in self._inflight:
            # await 도중 그 키의 실행이 끝나 forget 이 먼저 돌았다 — 남은 queued 를 대신 접는다
            self._resolve_steer(steer_id, SteerState.DROPPED, reason=SteerDropReason.TASK_ENDED)
        return True

    async def _intervene(
        self,
        hook: Callable[[TaskKey, Intervention], Awaitable[None]],
        key: TaskKey,
        ref: str | None,
        text: str,
        *,
        by: str,
        steer_id: str | None,
        runner: asyncio.Task[Any] | None,
    ) -> None:
        """커스텀 실행기에 개입을 넘긴다 — 진행 여부 · 본문 · 상한은 여기서 본다.

        ``runner`` 는 ref 로 지목한 실행이다. 칸을 기다리는 실행은 기본 실행기의 창구가 아직 없는
        것과 같이 NF_001 이다 — ref 는 그 실행이, task_id 는 그 키의 어느 실행이든 시작했어야 한다.
        """
        runners = [runner] if runner is not None else self._inflight.get(key, [])
        if not any(r in self._started for r in runners):
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message=(
                    "no in-flight task for this ref"
                    if runner is not None
                    else f"no in-flight task: {key.task_id}"
                ),
                agent=self.agent,
                task_id=key.task_id,
            )
        check_steer(
            text,
            by,
            waiting=self._open_interventions(key),
            agent=self.agent,
            task_id=key.task_id,
        )
        token = uuid4().hex
        run_id = next(t.task.run_id for t in self._tracked.values() if t.task.key == key)
        self._interventions[token] = _OpenIntervention(key, run_id, by, steer_id)
        if steer_id is not None:
            self._record_steer(steer_id, key, ref, text)

        def resolve(state: SteerState, turn: int | None, reason: SteerDropReason | None) -> None:
            # 처음 알림만 센다 — 이미 끝난 개입의 두 번째 알림은 기록도 로그도 바꾸지 않는다
            opened = self._interventions.pop(token, None)
            if opened is None:
                return
            if state is SteerState.APPLIED:
                self._log_intervention("steer applied", [opened], turn=turn, applied=1)
            elif reason is SteerDropReason.TURN_LIMIT:
                self._log_intervention("steer dropped, turn limit reached", [opened], dropped=1)
            else:
                self._log_interventions_ended([opened])
            if steer_id is not None:
                self._resolve_steer(steer_id, state, turn=turn, reason=reason)

        intervention = Intervention(
            text=text,
            by=by,
            steer_id=steer_id,
            on_applied=lambda turn: resolve(SteerState.APPLIED, turn, None),
            on_dropped=lambda reason: resolve(SteerState.DROPPED, None, reason),
        )
        # 훅 안에서 바로 applied 를 알려도 queued 가 먼저 찍히게 — 거절되면 refused 로 결말을 남긴다
        log.info(
            "steer queued",
            agent=self.agent,
            task_id=key.task_id,
            run_id=run_id,
            steer_id=steer_id,
            steered_by=by,
            text_chars=len(text),
            pending=self._open_interventions(key),
        )
        try:
            await hook(key, intervention)
        except BaseException as err:
            # 접수되지 않은 개입은 기록에서 지운다 — 이미 끝난 기록은 FIFO 가 쥐고 있어 둔다
            self._interventions.pop(token, None)
            if steer_id is not None:
                # 거절된 개입은 기록에 남기지 않는다 — 훅이 던지기 전에 결말을 알렸어도
                self._queued_steers.pop(steer_id, None)
                self._steer_records.pop(steer_id, None)
                if steer_id in self._resolved_steers:
                    self._resolved_steers.remove(steer_id)
            cause = (
                {"error_code": err.code}
                if isinstance(err, AaestroError)
                else {"exception_type": type(err).__name__}
            )
            log.warning(
                "steer refused by executor",
                agent=self.agent,
                task_id=key.task_id,
                run_id=run_id,
                steer_id=steer_id,
                **cause,
            )
            raise
        if key not in self._inflight:
            # await 도중 그 키의 실행이 끝나 forget 이 먼저 돌았다 — 남은 queued 를 대신 접는다
            resolve(SteerState.DROPPED, None, SteerDropReason.TASK_ENDED)

    def _log_interventions_ended(self, ended: list[_OpenIntervention]) -> None:
        """결말을 듣지 못한 채 태스크가 끝난 개입 — 기본 실행기와 같은 한 줄 (본문 없음)."""
        if ended:
            self._log_intervention(
                "steer dropped, task ended before the next turn boundary",
                ended,
                dropped=len(ended),
            )

    def _log_intervention(self, msg: str, opened: list[_OpenIntervention], **fields: Any) -> None:
        """훅 경로의 개입 결말 로그 — 기본 실행기 (executor.py) 와 같은 메시지 · 필드."""
        emit = log.info if msg == "steer applied" else log.warning
        emit(
            msg,
            agent=self.agent,
            task_id=opened[0].key.task_id,
            run_id=opened[0].run_id,
            **fields,
            issuers=sorted({o.by for o in opened}),
            steer_ids=[o.steer_id for o in opened if o.steer_id is not None],
        )

    def _record_steer(self, steer_id: str, key: TaskKey, ref: str | None, text: str) -> None:
        """queued 기록을 실행기 호출 (await) 전에 만든다.

        실행기가 양보하는 사이의 applied · 같은 id 의 동시 요청 · 먼저 끝난 태스크를 기록이
        놓치지 않게.
        """
        self._steer_records[steer_id] = SteerRecord(
            steer_id=steer_id,
            task_id=key.task_id,
            ref=ref,
            state=SteerState.QUEUED,
            text_chars=len(text),
            queued_at=datetime.now(UTC),
        )
        self._queued_steers[steer_id] = key

    def _resolve_steer(
        self,
        steer_id: str,
        state: SteerState,
        *,
        turn: int | None = None,
        reason: SteerDropReason | None = None,
    ) -> None:
        """queued 기록을 끝낸다 — queued 가 아니면 무시, 끝난 기록은 상한까지만 쥔다."""
        record = self._steer_records.get(steer_id)
        if record is None or record.state is not SteerState.QUEUED:
            return
        del self._queued_steers[steer_id]
        self._steer_records[steer_id] = record.model_copy(
            update={
                "state": state,
                "turn": turn,
                "reason": reason,
                "resolved_at": datetime.now(UTC),
            }
        )
        self._resolved_steers.append(steer_id)
        while len(self._resolved_steers) > MAX_STEER_RECORDS:
            del self._steer_records[self._resolved_steers.popleft()]

    async def drain(self) -> None:
        """새 태스크 수락을 멈추고 진행 중 태스크를 기다린다."""
        self.draining = True
        # 실행기 층의 합류 대기도 drain 을 봐야 한다 — 앞선 실행이 취소돼도 다시 실행하지 않게
        begin_drain = getattr(self.executor, "begin_drain", None)
        if callable(begin_drain):
            begin_drain()
        inflight = [task for tasks in self._inflight.values() for task in tasks]
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)


def _error_response(err: AaestroError, http_status: int) -> JSONResponse:
    """구조화 에러를 JSON 응답으로 만든다."""
    return JSONResponse(status_code=http_status, content=err.payload().model_dump(mode="json"))


log = structlog.get_logger(__name__)


_FALLBACK_ERROR_FRAME = (
    b'data: {"type":"error","task_id":"","error":{"category":"internal","code":"INTERNAL_001",'
    b'"message":"event not serializable","retryable":false,"details":{}}}\n\n'
)
"""대체 이벤트마저 직렬화에 실패할 때 — 사용자 문자열이 하나도 없는 고정 프레임."""


def _printable(text: str) -> str:
    """고립 surrogate 처럼 UTF-8 로 쓸 수 없는 글자를 치환한다 — 대체 이벤트가 다시 터지지 않게."""
    return text.encode("utf-8", "replace").decode()


def _frame(event: TaskEvent) -> bytes:
    return f"data: {event.model_dump_json()}\n\n".encode()


def _replacement(event: TaskEvent, agent: str) -> TaskEvent | None:
    """직렬화에 실패한 이벤트의 대체 — 종류별로 스트림의 뜻을 바꾸지 않는 모양을 고른다.

    ``None`` 은 건너뛴다는 뜻이다. ``ErrorEvent`` 는 종료 이벤트이므로
    종료 이벤트가 깨졌을 때만 쓴다.
    """
    task_id = _printable(event.task_id)
    update: dict[str, Any]
    if isinstance(event, ToolResultEvent):
        tool = _printable(event.tool)
        is_mcp = is_mcp_tool(tool)
        failure = AaestroError(
            category=ErrorCategory.MCP if is_mcp else ErrorCategory.MODULE,
            code=ErrorCode.MCP_003 if is_mcp else ErrorCode.SKILL_001,
            message=f"tool result not serializable: {tool}",
            agent=agent,
            task_id=task_id,
            details={"tool": tool},
        ).payload()
        update = {
            "task_id": task_id,
            "tool": tool,
            "result": None,
            "error": failure,
        }
        return event.model_copy(update=update)
    if isinstance(event, ToolCallEvent):
        update = {
            "task_id": task_id,
            "tool": _printable(event.tool),
            "arguments": {},
        }
        return event.model_copy(update=update)
    if isinstance(event, DoneEvent | ErrorEvent):
        failure = AaestroError(
            category=ErrorCategory.INTERNAL,
            code=ErrorCode.INTERNAL_001,
            message="event not serializable",
            agent=agent,
            task_id=task_id,
        ).payload()
        return ErrorEvent(task_id=task_id, error=failure, usage=event.usage, signals=event.signals)
    return None


class _OwnedStream(StreamingResponse):
    """SSE response whose task was started before the headers — it cleans up if the body never ran.

    본문 생성기가 한 번도 시작되지 않으면 (헤더를 보내다 끊김) 생성기의 ``finally`` 가 돌지 않는다 —
    헤더 전에 시작 · 추적한 실행은 응답이 끝날 때 ``on_close`` 가 끊는다. 시작된 생성기는 닫는다 —
    starlette 는 send 도중 끊긴 응답의 생성기를 닫지 않아 yield 에 멈춘 채 GC 를 기다린다.
    """

    def __init__(self, body: AsyncGenerator[bytes, None], *, on_close: Callable[[], None]) -> None:
        super().__init__(body, media_type=SSE_MEDIA_TYPE)
        self._body = body
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self._body.aclose()
            finally:
                self._on_close()


def _sse_frame(event: TaskEvent, agent: str) -> bytes:
    """이벤트 하나를 SSE 프레임으로 — 직렬화 실패가 스트림을 끊지 않게 한다.

    JSON 왕복을 통과한 값도 깊은 중첩 · 고립 surrogate 처럼 pydantic 직렬화에서 터질 수 있다.
    값마다 막지 않고 부류를 막는다: 실패한 이벤트는 종류별 대체 (`_replacement`) 로 보낸다.
    건너뛴 이벤트는 빈 바이트다.
    """
    try:
        return _frame(event)
    except Exception as err:
        # 값은 로그에 싣지 않는다 — 도구 결과는 신뢰하지 않는 데이터다
        log.warning(
            "event not serializable",
            agent=agent,
            task_id=_printable(event.task_id),
            tool=_printable(getattr(event, "tool", "")),
            error_type=type(err).__name__,
        )
    try:
        replaced = _replacement(event, agent)
        return _frame(replaced) if replaced is not None else b""
    except Exception:
        log.warning("replacement event not serializable", agent=agent)
        # 비종료 이벤트 뒤에 error 를 보내면 실패를 알린 뒤에도 스트림이 이어진다
        return _FALLBACK_ERROR_FRAME if isinstance(event, DoneEvent | ErrorEvent) else b""


MAX_BODY_BYTES = 4 * 1024 * 1024
"""Control API 본문 상한 (바이트, #774) — JSON 본문 크기 기준이다. 렌더의 태스크 입력 전송 상한
(``RENDER_INPUT_MAX_BYTES``, 약 4 MB) 은 직렬화 (pickle) 크기라 단위가 다르다 — JSON 은 이스케이프로
최대 6배까지 커진다. 노드 입력은 크기 상한이 없는 그래프 state 에서 오므로 control plane 의
1 MiB 보다 클 수 있다. 넘으면 다 읽기 전에 413 + ``VAL_002``."""


def create_app(runtime: AgentRuntime, *, token: str | None = None) -> FastAPI:
    """Build the Control API application.

    Control API 앱을 만듭니다.

    Args:
        runtime: The agent runtime being served.
        token: Per-agent token required on authenticated endpoints.

    Returns:
        The FastAPI application.
    """
    # 문서 경로를 닫는다 — 무인증 호출자가 스키마(필드 · 상한)를 열거하지 못하게.
    # redirect_slashes 도 닫는다 — 기본값이면 `/v1/invoke/` 가 307 로 정식 경로를 알려 준다
    # (라우트 매칭은 인증보다 먼저다, #462)
    app = FastAPI(
        title=f"aaestro-agentd:{runtime.agent}",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    # A2A 수신 입구가 같은 큐를 쓰도록 runtime 을 내보인다 (agentd ``_run``, #416)
    app.state.runtime = runtime
    # 토큰은 본문을 읽기 전에 본다 — `Depends` 는 본문 파싱보다 늦다 (#462)
    check = require_token(token, realm="agent token")

    async def admit_and_cap(request: Request) -> None:
        # 자격 검사 뒤에 본문 상한 — 토큰 없는 큰 본문은 읽지 않고 401 이다
        check(request)
        await read_capped(request, MAX_BODY_BYTES)

    guarded = admit_first(admit_and_cap)
    if token is not None:
        # 라우팅보다도 먼저 — 없는 경로 404 · 틀린 메서드 405 + `Allow` 로 라우트 표가 새지 않게.
        # 라우트별 검사(guarded)와 같은 검사다: 라우터에서 빠진 라우트도 이 층이 막는다
        open_health = frozenset({("GET", HEALTH_PATH)})
        app.add_middleware(AdmitBeforeRouting, admit=check, open_routes=open_health)
    # 처리하지 못한 예외의 최상위 경계 — 마지막에 붙여 인증 층까지 감싼다. 호출자가 먼저 끊은
    # 요청은 조용히, 응답 시작 전 예외는 INTERNAL_001 이고 다시 올리지 않는다 (#874 · #980)
    app.add_middleware(
        ErrorBoundary,
        event="unhandled exception in agentd control api",
        message="unhandled error in control api",
        agent=runtime.agent,
    )

    @app.exception_handler(RequestValidationError)
    async def _bad_body(_request: Request, err: RequestValidationError) -> JSONResponse:
        """FastAPI 기본 422 는 받은 값을 응답에 되비춘다 — 필드와 사유만 남긴다 (#448)."""
        problem = request_validation_error(err)
        problem.agent = runtime.agent
        return _error_response(problem, status_for(problem))

    @app.exception_handler(StarletteHTTPException)
    async def _unroutable(request: Request, err: StarletteHTTPException) -> Response:
        """깨진 UTF-8 본문 · 틀린 메서드도 typed 모양으로 — 기본 ``{"detail"}`` 아님.

        401 은 기본 처리 그대로다 (`require_token` 의 사유 + ``WWW-Authenticate``). 라우트 부재의
        404 도 기본 처리다 — 코드 없는 404 가 "그 표면이 없다" 는 약속이다 (#462).
        """
        problem = unroutable_problem(err)
        if problem is None:
            return await http_exception_handler(request, err)
        # 에이전트 이름은 싣지 않는다 — 라우팅 거절은 태스크의 일이 아니다 (형제 401 · 404 와 같다)
        return JSONResponse(
            status_code=err.status_code,
            content=problem.payload().model_dump(mode="json"),
            headers=err.headers,
        )

    @app.exception_handler(AaestroError)
    async def _structured(_request: Request, err: AaestroError) -> JSONResponse:
        """구조화 에러는 payload 그대로 돌려준다 — 매핑은 공용 규칙을 따른다 (#234)."""
        return _error_response(err, status_for(err))

    # 무인증은 이 라우트 하나뿐이다 — 검사하는 라우터 밖(앱)에 둔 것이 의도다
    @app.get(HEALTH_PATH, response_model=HealthStatus)
    async def health() -> HealthStatus:
        """상태 조회 — 무인증 (Docker healthcheck 가 직접 호출)."""
        return runtime.health()

    router = APIRouter(prefix="/v1", route_class=guarded)

    @router.post("/invoke", response_model=TaskResult)
    async def invoke(task: TaskRequest) -> TaskResult:
        """태스크를 동기 실행한다 (202+polling 아님)."""
        _reject_when_draining(runtime)
        task = _unverified(task)
        _reject_bad_identifiers(task, runtime.agent)
        return await runtime.run(task)

    @router.post("/stream")
    async def stream(task: TaskRequest) -> StreamingResponse:
        """태스크 이벤트를 SSE 로 스트리밍한다."""
        _reject_when_draining(runtime)
        task = _unverified(task)
        _reject_bad_identifiers(task, runtime.agent)
        # 마감은 칸 대기를 포함한다 — /invoke 와 같다 (#416)
        deadline = asyncio.get_running_loop().time() + task.config.timeout_s

        # 실행기 스트림은 태스크 하나가 끝까지 돈다 — 그것을 추적해야 cancel · drain 이
        # 스트림 전체를 보고, 응답은 취소된 실행을 종료 이벤트로 닫을 수 있다 (#395).
        # 추적은 응답 헤더 **전에** 한다 — 헤더 직후의 /cancel 이 404 가 되지 않게 (#750)
        relay: asyncio.Queue[TaskEvent] = asyncio.Queue(maxsize=1)
        # 실행기가 만든 종료 이벤트 — 큐에 넣기 전에 남긴다: 그 뒤의 취소는 완료를 이기지
        # 못한다 (정리 중 · 느린 소비자로 put 에 막힌 중 온 cancel 이 결과를 지우지 않게)
        terminal: list[TaskEvent] = []

        async def produce() -> None:
            started = asyncio.get_running_loop().time()
            UNIT_STARTED.set(started)  # 실행기가 막은 재실행도 같은 기준점으로 잰다
            try:
                admitted = await runtime.take_slot(task, deadline)
                if isinstance(admitted, TaskResult):
                    refused: TaskEvent = (
                        ErrorEvent(task_id=task.task_id, error=admitted.error)
                        if admitted.error is not None
                        else DoneEvent(task_id=task.task_id, output=admitted.output)
                    )
                    terminal.append(refused)
                    await relay.put(refused)
                    return
                runtime.mark_started()
                slot = Slot(runtime.semaphore, deadline)
                HELD_SLOT.set(slot)  # producer 태스크의 문맥 — peer 를 기다리는 동안 빌려준다
                try:
                    await relay_stream(admitted)
                finally:
                    slot.release()
            except asyncio.CancelledError:
                # 종료 이벤트가 있으면 응답이 그것을 낸다 (실행기가 셌다) — 합성 canceled 만 센다
                if not terminal:
                    runtime.record_canceled(task, started)
                raise

        async def relay_stream(admitted: TaskRequest) -> None:
            if _undecidable(runtime, admitted):
                source = _uncertain_stream(admitted)
            else:
                source = runtime.executor.stream(admitted)
            try:
                async for produced in source:
                    # 응답은 첫 종료 이벤트만 쓴다 — 뒤의 것은 쌓지 않는다 (#639)
                    if isinstance(produced, DoneEvent | ErrorEvent) and not terminal:
                        terminal.append(produced)
                    try:
                        # 읽지 않는 소비자가 칸을 마감 너머까지 붙잡지 못하게 — 만료면 소스를
                        # 닫고 (finally) 칸을 놓는다. 종료 이벤트는 응답이 마지막에 낸다
                        async with asyncio.timeout_at(deadline):
                            await relay.put(produced)
                    except TimeoutError:
                        if not terminal:
                            terminal.append(
                                ErrorEvent(
                                    task_id=task.task_id,
                                    error=_stream_timeout_error(runtime, task).payload(),
                                )
                            )
                        return
            finally:
                # put 에서 끊기면 생성기는 yield 에 멈춘 채 남는다 — 닫아야 실행기의 정리
                # (steer 창구 등) 가 GC 를 기다리지 않는다. aclose 없는 반복자도 받는다
                close = getattr(source, "aclose", None)
                if close is not None:
                    try:
                        await close()
                    except RuntimeError:
                        # GeneratorExit 을 무시한 생성기 (규약 위반) 만 프레임이 남은 채
                        # 실행 중이 아니다 (yield 에 멈춤) — 그때만 기록하고 넘긴다. 끝난
                        # 생성기의 정리 오류 · 'already running' 은 그대로 올린다 (#639)
                        if getattr(source, "ag_frame", None) is None or getattr(
                            source, "ag_running", True
                        ):
                            raise
                        log.warning(
                            "executor stream ignored close",
                            agent=runtime.agent,
                            task_id=task.task_id,
                        )

        def reap(finished: asyncio.Task[None]) -> None:
            # 응답이 거두지 않은 실패를 기록한다 — 안 읽으면 "never retrieved" 로 샌다
            if not finished.cancelled() and (err := finished.exception()) is not None:
                log.warning(
                    "executor stream failed while closing",
                    agent=runtime.agent,
                    task_id=task.task_id,
                    exc_info=err,
                )

        producer = asyncio.create_task(produce())
        runtime.track(task, producer)
        started = False  # 본문 생성기가 돌기 시작했다 — 정리는 그쪽 finally 가 맡는다

        async def events() -> AsyncGenerator[bytes, None]:
            nonlocal started
            started = True
            ended = False  # 종료 이벤트를 이미 냈다 — 응답은 종료 이벤트를 하나만 낸다
            collected = False  # producer 의 예외를 응답이 이미 거뒀다
            dropped = False  # 종료 뒤 이벤트를 버린 사실을 이미 남겼다
            try:
                while True:
                    getting = asyncio.ensure_future(relay.get())
                    try:
                        await asyncio.wait({getting, producer}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        getting.cancel()
                    if getting.done() and not getting.cancelled():
                        event = getting.result()
                    elif not relay.empty():
                        event = relay.get_nowait()
                    elif producer.cancelled():
                        if ended:
                            return
                        # canceled 합성은 실행기가 종료 이벤트를 만들기 전의 취소에만
                        event = (
                            terminal[0]
                            if terminal
                            else DoneEvent(task_id=task.task_id, status=TaskStatus.CANCELED)
                        )
                        if frame := _sse_frame(event, runtime.agent):
                            yield frame
                        return
                    else:
                        collected = True
                        if not ended:
                            producer.result()  # 실행기의 예외는 응답이 거둔다
                            # 큐에 넣지 못한 종료 이벤트 (마감에 끊긴 느린 소비자) — 여기서 낸다
                            if terminal and (frame := _sse_frame(terminal[0], runtime.agent)):
                                yield frame
                        elif (err := producer.exception()) is not None:
                            # 종료 이벤트를 이미 냈다 — 끝난 응답을 예외로 깨지 않는다 (#639)
                            log.warning(
                                "executor stream failed after its end",
                                agent=runtime.agent,
                                task_id=task.task_id,
                                exc_info=err,
                            )
                        return
                    if ended:
                        # 종료 이벤트는 하나다 — 그 뒤에 실행기가 더 낸 이벤트는 버린다 (#639)
                        if not dropped:
                            dropped = True
                            log.warning(
                                "executor stream event after its end dropped",
                                agent=runtime.agent,
                                task_id=task.task_id,
                            )
                        continue
                    if isinstance(event, DoneEvent | ErrorEvent):
                        ended = True
                    if frame := _sse_frame(event, runtime.agent):
                        yield frame
            finally:
                # 소비자가 떠나거나 응답이 끝나면 실행을 끊고 정리가 끝날 때까지 기다린다.
                # 예외를 이미 거둔 producer 는 다시 다루지 않는다 — 실패를 두 번 남기지 않게
                if not collected:
                    # 끊는 것은 한 번뿐이다 (/cancel 이 먼저 끊었으면 그것으로). 연결이 끊기면
                    # anyio 가 응답을 거듭 취소한다 — wait 는 그 취소를 producer 에 넘기지 않아
                    # 실행기 finally 의 await 가 잘리지 않는다 (#639)
                    if not producer.done() and not producer.cancelling():
                        producer.cancel()
                    try:
                        await asyncio.wait({producer})
                    except asyncio.CancelledError:
                        # 응답이 먼저 떠난다 — 정리는 추적된 채 끝까지 돌고 결과는 콜백이 거둔다
                        producer.add_done_callback(reap)
                        raise
                    reap(producer)

        def unstarted() -> None:
            # 헤더를 보내다 끊겨 본문이 한 번도 돌지 않았다 — 실행을 끊고 결과는 콜백이 거둔다
            if started:
                return
            # 끊기는 중 (/cancel) 이면 다시 걸지 않는다 — 실행기 finally 의 await 가 잘린다
            if not producer.done() and not producer.cancelling():
                producer.cancel()
            # 이미 예외로 끝났어도 거둔다 — 안 읽으면 "never retrieved" 로 샌다
            producer.add_done_callback(reap)

        return _OwnedStream(events(), on_close=unstarted)

    @router.get("/card")
    async def card() -> dict[str, Any]:
        """A2A AgentCard."""
        return runtime.card()

    @router.post("/cancel/{task_id}", response_model=Acknowledgement)
    async def cancel(task_id: str) -> Acknowledgement:
        """진행 중 태스크를 취소한다."""
        _reject_bad_identifier("task_id", task_id, runtime.agent)
        if not runtime.cancel(task_id):
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message=f"no in-flight task: {task_id}",
                agent=runtime.agent,
                task_id=task_id,
            )
        return Acknowledgement(status="canceled")

    @router.post(
        "/steer/{task_id}",
        response_model=Acknowledgement,
        responses={
            status.HTTP_501_NOT_IMPLEMENTED: {
                "model": Acknowledgement,
                "description": "이 실행기는 steer 를 지원하지 않는다",
            }
        },
    )
    async def steer(task_id: str, body: SteerRequest) -> Acknowledgement | JSONResponse:
        """진행 중 태스크의 다음 턴 경계에 운영자 지시를 대기시킨다.

        ``queued`` 는 **접수**다 — 반영은 다음 턴 경계에서 일어나고(``SteerEvent``), 태스크가
        먼저 끝나면 일어나지 않는다. 끝났거나 모르는 태스크는 404.

        steer 도 intervene 도 없는 실행기(훅을 재정의하지 않은 커스텀 실행기, echo)는 501 —
        200 으로 삼키면 운영자가 방향이 바뀐 줄 안다. 본문은 `/reload` 와 같은 ``unsupported`` 다.
        """
        _reject_bad_identifier("task_id", task_id, runtime.agent)
        if body.id is not None:
            _reject_bad_identifier("id", body.id, runtime.agent)
        if not await runtime.steer(task_id, body.text, by=body.by, steer_id=body.id):
            return _unsupported()
        return Acknowledgement(status="queued")

    @router.get("/tasks", response_model=TaskList)
    async def tasks() -> TaskList:
        """진행 중 실행 목록 — graph · direct · peer 태스크 모두, 시작 순서로."""
        return TaskList(tasks=runtime.tasks())

    @router.post(
        "/tasks/{ref}/steer",
        response_model=Acknowledgement,
        status_code=status.HTTP_202_ACCEPTED,
        responses={
            status.HTTP_501_NOT_IMPLEMENTED: {
                "model": Acknowledgement,
                "description": "이 실행기는 steer 를 지원하지 않는다",
            }
        },
    )
    async def steer_task(ref: str, body: SteerRequest) -> Acknowledgement | JSONResponse:
        """ref 로 가리킨 실행의 다음 턴 경계에 지시를 대기시킨다 — peer 태스크도 닿는다.

        ``queued`` 는 접수다. 결말은 ``id`` 를 실었으면 ``GET /v1/steers/{id}`` 로 본다.
        """
        _reject_bad_identifier("ref", ref, runtime.agent)
        if body.id is not None:
            _reject_bad_identifier("id", body.id, runtime.agent)
        if not await runtime.steer_ref(ref, body.text, by=body.by, steer_id=body.id):
            return _unsupported()
        return Acknowledgement(status="queued")

    @router.get("/steers/{steer_id}", response_model=SteerRecord)
    async def steer_record(steer_id: str) -> SteerRecord:
        """id 로 접수한 개입의 결말 — queued · applied · dropped. 본문은 싣지 않는다."""
        _reject_bad_identifier("id", steer_id, runtime.agent)
        record = runtime.steer_record(steer_id)
        if record is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="no steer record for this id",
                agent=runtime.agent,
            )
        return record

    @router.post("/reload", response_model=Acknowledgement)
    async def reload() -> Acknowledgement:
        """promptset/skillset 을 리로드한다 (신규 태스크부터 적용).

        리로드할 모듈이 없는 실행기(커스텀 실행기, echo)는 ``unsupported`` 로 답한다 —
        아무것도 하지 않고 ``reloaded`` 로 답하면 호출자가 반영된 줄 안다 (#274).
        """
        reloaded = await runtime.reload()
        return Acknowledgement(status="reloaded" if reloaded else "unsupported")

    @router.post("/drain", response_model=Acknowledgement)
    async def drain() -> Acknowledgement:
        """새 태스크 수락을 멈추고 진행 중 태스크를 기다린다."""
        await runtime.drain()
        return Acknowledgement(status="drained")

    well_known = APIRouter(route_class=guarded)

    @well_known.get(AGENT_CARD_WELL_KNOWN_PATH)
    async def well_known_card() -> dict[str, Any]:
        """A2A well-known AgentCard.

        ``/v1/card`` 와 **같은 소스**를 돌려준다 — 두 곳을 따로 만들면 peer 가
        보는 계약이 조용히 갈라진다 (03 AgentCard 1).
        """
        return runtime.card()

    app.include_router(router)
    app.include_router(well_known)
    return app


# decision 태스크를 받을 수 없는 실행기의 답 — 기본 루프의 unavailable 과 같은 모양
UNCERTAIN_OUTPUT: dict[str, Any] = {
    "value": None,
    "band": Band.UNCERTAIN.value,
    "probability": None,
    "distribution": None,
}


def _undecidable(runtime: AgentRuntime, task: TaskRequest) -> bool:
    """decision 태스크인데 실행기에 decide 분기가 없으면 True — WARN 을 남긴다."""
    if task.decision is None or getattr(runtime.executor, "decides", False):
        return False
    log.warning(
        "executor cannot answer decision tasks, answering uncertain",
        agent=runtime.agent,
        task_id=task.task_id,
        decision_use="node",
        question=task.decision.question,
    )
    return True


async def _uncertain_stream(task: TaskRequest) -> AsyncIterator[TaskEvent]:
    yield DoneEvent(task_id=task.task_id, output=dict(UNCERTAIN_OUTPUT))


def _unsupported() -> JSONResponse:
    """steer 를 모르는 실행기의 501 — `/reload` 와 같은 ``unsupported`` 본문."""
    return JSONResponse(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        content=Acknowledgement(status="unsupported").model_dump(),
    )


def _unsteerable(
    task: TaskRequest, loop: Any, *, steerable: bool, counted: int | None = None
) -> Unsteerable | None:
    """지금 steer 를 받을 수 없는 이유 — 우선순위 순으로 하나.

    ``loop`` 은 실행기의 진행 보고, ``counted`` 는 agentd 가 센 커스텀 실행기의 대기 수.
    """
    if not steerable:
        return Unsteerable.EXECUTOR_UNSUPPORTED
    if task.decision is not None:
        return Unsteerable.DECISION_TASK
    if loop is None and counted is None:
        return Unsteerable.NOT_STARTED
    # 마지막 회차에서는 실행기가 steer 를 꺼내지 않는다 — 다음 모델 호출이 없다
    if loop is not None and loop.max_turns is not None and loop.turn + 1 >= loop.max_turns:
        return Unsteerable.TURN_LIMIT
    # 훅 경로의 대기 수는 agentd 가 센 것이 진실이다 — 실행기의 progress 는 접수를 모른다
    if counted is not None:
        return Unsteerable.QUEUE_FULL if counted >= MAX_PENDING_STEERS else None
    return Unsteerable.QUEUE_FULL if loop.pending >= loop.max_pending else None


def _draining_error(runtime: AgentRuntime) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.RUNTIME,
        code=ErrorCode.RT_005,
        message="agent is draining and does not accept new tasks",
        agent=runtime.agent,
        retryable=True,
        # 실행을 시작하지 않은 거절 — A2A 호출자는 이것만 제출 실패 (A2A_001) 로 받는다
        details={"started": False},
    )


def _stream_timeout_error(runtime: AgentRuntime, task: TaskRequest) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.TIMEOUT,
        code=ErrorCode.TO_001,
        message="task timeout exceeded",
        agent=runtime.agent,
        task_id=task.task_id,
        retryable=True,
    )


def _joined_timeout_error(runtime: AgentRuntime, task: TaskRequest) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.TIMEOUT,
        code=ErrorCode.TO_001,
        message="task timeout exceeded while waiting for the same task",
        agent=runtime.agent,
        task_id=task.task_id,
        retryable=True,
    )


def _queued_timeout_error(runtime: AgentRuntime, task: TaskRequest) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.TIMEOUT,
        code=ErrorCode.TO_001,
        message="task timeout exceeded while waiting to run",
        agent=runtime.agent,
        task_id=task.task_id,
        retryable=True,
        # 실행을 시작하지 않은 거절 — A2A 호출자는 이것만 제출 실패 (A2A_001) 로 받는다
        details={"started": False},
    )


def _reject_when_draining(runtime: AgentRuntime) -> None:
    """Drain 중에는 새 태스크를 받지 않는다."""
    if runtime.draining:
        raise _draining_error(runtime)


def _reject_bad_identifiers(task: TaskRequest, agent: str) -> None:
    """호출자가 고른 식별자를 A2A 본문과 같은 규칙으로 거른다 — 받은 값은 사유에 싣지 않는다."""
    fields = {
        "task_id": task.task_id,
        "run_id": task.run_id,
        "node_id": task.node_id,
        "trace.trace_id": task.trace.trace_id,
        "trace.span_id": task.trace.span_id,
        "trace.graph": task.trace.graph,
    }
    for name, value in fields.items():
        # node_id · span_id · graph 는 선택 필드 — 없는 것은 검사하지 않는다
        if value is not None:
            _reject_bad_identifier(name, value, agent)
    if task.decision is not None and task.node_id is None:
        # decision 은 그래프 노드가 넣는다 — direct 요청은 늘 LLM 경로다 (02 Decision Tasks 5)
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="a decision task needs a graph node",
            agent=agent,
            details={"field": "decision", "reason": "without_node_id"},
        )


def _reject_bad_identifier(name: str, value: str, agent: str) -> None:
    """식별자 하나를 거른다 — 본문 필드와 경로의 task_id 가 같은 거절 형식을 쓴다."""
    problem = identifier_problem(value)
    if problem is not None:
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="task identifier is malformed",
            agent=agent,
            details={"field": name, "reason": problem.value},
        )


def _unverified(task: TaskRequest) -> TaskRequest:
    """Control API 로 온 태스크의 호출자 주장은 버린다 — 확인된 호출자는 A2A 수신 입구만 채운다.

    run 참여 확인 (``caller_in_run``, #765) 도 같다.
    """
    if task.caller is None and not task.caller_in_run:
        return task
    return task.model_copy(update={"caller": None, "caller_in_run": False})


__all__ = [
    "DEFAULT_MAX_CONCURRENT_TASKS",
    "Acknowledgement",
    "AgentRuntime",
    "AaestroErrorPayload",
    "MAX_STEER_RECORDS",
    "SteerRequest",
    "TaskList",
    "create_app",
    "require_token",
]
