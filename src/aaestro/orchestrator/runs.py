"""Submitting runs against a deployment (#244).

배포(#243)가 에이전트 주소를 알고 있으므로 run 제출자는 주소를 적지 않는다 —
`deployment_id` 만 준다. mission 은 완주를 기다리지 않고 run_id 를 즉시 돌려주며,
결과는 `GET /v1/runs/{id}` 로 본다 (긴 run 을 HTTP 로 붙잡지 않는다).
"""

from __future__ import annotations

import asyncio
import re
import threading
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import structlog
from langgraph.types import Command

from aaestro.access.model import target_is_valid
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import new_ulid
from aaestro.core.manifest import MEMORY_ALIAS_CHARS
from aaestro.core.topology import FeedbackSpec, GraphMode
from aaestro.orchestrator.checkpoint import durable_checkpointer
from aaestro.orchestrator.feedback import run_signals
from aaestro.orchestrator.models import with_recorded_overrides
from aaestro.orchestrator.run import RunStatus, SlotReservation, run_refused
from aaestro.orchestrator.runstore import (
    RESUMING_VERDICTS,
    WAITING_HUMAN,
    GateDecision,
    InheritedSpace,
    RunRecord,
    participation,
    refuse_version_drift,
)
from aaestro.orchestrator.telemetry import STATUS_SKIPPED, OrchestratorTelemetry
from aaestro.resilience import cancel_all_and_wait, outlast_thread, settle_thread
from aaestro.runtime.deployments import DeploymentStatus

if TYPE_CHECKING:
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.types import StateSnapshot

    from aaestro.catalog import Catalog
    from aaestro.core.topology import GraphTopology
    from aaestro.orchestrator.feedback import FeedbackStore
    from aaestro.orchestrator.runstore import RunStore
    from aaestro.orchestrator.submit import RunResult, RunSubmitter
    from aaestro.runtime.control import ControlClient
    from aaestro.runtime.deployments import DeploymentManager, DeploymentRecord
    from aaestro.runtime.launcher import AgentLauncher
    from aaestro.runtime.nodes import SteerReceipt

log = structlog.get_logger(__name__)

DEFAULT_MAX_RESULTS = 256
"""프로세스 메모리에 쥐는 완주 결과 수 — 넘치면 오래된 것부터 버린다."""


_ENDED = frozenset({str(RunStatus.COMPLETED), str(RunStatus.FAILED), str(RunStatus.STOPPED)})
"""조회가 기록으로 결과를 채우는 끝난 mission 의 상태 (#1079)."""

DECIDABLE_VERDICTS = frozenset({"approve", "reject", "edit"})
"""사람이 내리는 승인 게이트 결정 — ``timeout`` · ``drained`` 는 프레임워크가 낸다 (#362)."""

APPROVAL_SWEEP_INTERVAL_S = 15.0
"""만료된 승인 게이트를 훑는 주기 (#1004).

게이트는 마감보다 이 주기만큼, 훑기가 실패하면 그 이상 늦게 닫힐 수 있다 — 상한이 아니다.
"""

TIMEOUT_DECIDER = "system:timeout"
"""만료로 닫은 결정의 ``decided_by`` (#1004)."""

FEEDBACK_READ_TIMEOUT_S = 10.0
"""종료 신호를 checkpoint 에서 읽는 상한 — 멈춘 checkpointer 가 `close()` 를 붙잡지 않게."""

INHERITED_PREFIX = "origin."
"""fork 가 이어받은 run space 의 별칭 머리 — 원본 별칭 앞에 붙는다 (#365)."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _inheritance_refused(reason: str) -> AaestroError:
    """상속을 만들 수 없는 fork — 기록을 만들기 전에 거절한다. 별칭 값은 싣지 않는다."""
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message="run memory cannot be inherited",
        details={"field": "inherit_run_memory", "reason": reason},
    )


class RoutedClients(Mapping[str, "ControlClient"]):
    """`ControlNodeRuntime.clients` 자리에 들어가는, launcher 의 라우팅을 따르는 매핑.

    고정 dict 는 같은 레플리카만 계속 부른다 — `route` 는 준비된 레플리카 사이를
    round-robin 한다 (01 Scalability). 노드 태스크는 `for_task` 로 task_id 에 고정한다 (#743).
    없는 에이전트는 KeyError — 노드 런타임이 GRAPH_002 로 바꾼다.

    ``store`` 를 주면 노드 태스크는 그 run 기록의 배포 (``deployment_id``) 의 레플리카로만 간다
    (#476) — 같은 그래프를 여러 배포가 띄워도 run 이 남의 배포로 새지 않는다. 기록의 배포가
    해체됐거나, 기록이 없거나 배포가 비어 있으면 None (→ GRAPH_002) 이다. ``store`` 가 없는
    배선 (테스트 · 단독 실행) 은 launcher 의 이름 규칙을 따른다.
    """

    def __init__(self, launcher: AgentLauncher, *, store: RunStore | None = None) -> None:
        self._launcher = launcher
        self._store = store

    def __getitem__(self, agent: str) -> ControlClient:
        try:
            return self._launcher.route(agent)
        except AaestroError as err:
            if err.code == ErrorCode.RT_009:
                raise KeyError(agent) from err
            raise

    def for_task(
        self, agent: str, task_id: str, *, run_id: str | None = None
    ) -> ControlClient | None:
        """이 태스크를 받을 레플리카 — run 의 배포 안에서 task_id 해시로 고정한다. 없으면 None."""
        deployment = None
        if self._store is not None:
            deployment = self.deployment_of(run_id)
            if deployment is None:
                # 배포에 묶이지 않은 run — 배포가 하나뿐이라고 아무 쪽으로나 보내지 않는다
                log.error(
                    "run has no recorded deployment, node task not routed",
                    agent=agent,
                    run_id=run_id,
                    task_id=task_id,
                    error_code=ErrorCode.GRAPH_002,
                )
                return None
        try:
            return self._launcher.route(agent, key=task_id, deployment=deployment)
        except AaestroError as err:
            if err.code == ErrorCode.RT_009:
                return None
            raise

    def deployment_of(self, run_id: str | None) -> str | None:
        """run 기록의 배포 — 기록이 없거나 배포가 비어 있으면 None."""
        if self._store is None or run_id is None:
            return None
        record = self._store.get(run_id)
        return (record.deployment_id or None) if record is not None else None

    def __iter__(self) -> Iterator[str]:
        return iter(dict.fromkeys(name for _, name, _ in self._launcher.launched))

    def __len__(self) -> int:
        return len({name for _, name, _ in self._launcher.launched})


@runtime_checkable
class SteerableRuntime(Protocol):
    """진행 중 run 의 태스크에 운영자 지시를 전달할 수 있는 노드 런타임 (#364)."""

    async def steer(
        self,
        run_id: str,
        text: str,
        *,
        by: str,
        node: str | None = None,
        steer_id: str | None = None,
    ) -> SteerReceipt:
        """run 이 지금 실행 중인 노드 태스크에 지시를 대기시킨다."""
        ...


def _decision_refused(message: str, *, field: str) -> AaestroError:
    """결정 요청의 형식 거절 — 받은 값은 싣지 않는다."""
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message=message,
        details={"field": field},
    )


def _not_waiting(record: RunRecord) -> AaestroError:
    """결정할 대기가 없다 — 대기가 아니거나 게이트가 다르거나 다른 결정이 먼저 이겼다."""
    return AaestroError(
        category=ErrorCategory.GRAPH,
        code=ErrorCode.GRAPH_006,
        message="run is not waiting on this approval gate",
        details={"run_id": record.run_id, "graph": record.graph},
    )


def not_deployed_for_runs(deployment_id: str, *, status: str | None = None) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.NOT_FOUND,
        code=ErrorCode.NF_001,
        message=("deployment is not ready to take runs" if status else "unknown deployment"),
        details={"deployment_id": deployment_id, **({"status": status} if status else {})},
    )


@dataclass
class RunService:
    """The control plane's run driver — 배포에 run 을 내고, 이어가고, 결과를 보여준다.

    mission 드라이버 태스크의 **소유자**다 (07 Async 5): fire-and-forget 이 아니라
    여기 목록에 있고, `close()` 가 정리한다.
    """

    catalog: Catalog
    deployments: DeploymentManager
    submitter: RunSubmitter
    store: RunStore
    drivers: dict[str, asyncio.Task[RunResult]] = field(default_factory=dict)
    superseded: set[asyncio.Task[RunResult]] = field(default_factory=set)
    """같은 id 로 나중 드라이버가 뜨며 `drivers` 에서 밀려난, 아직 도는 드라이버 — `close()` 가 함께
    끊는다. 빠뜨리면 종료 뒤에 깨어나 임대를 놓거나 기록을 failed 로 쓴다."""
    _unstarted: dict[asyncio.Task[RunResult], Callable[[], None]] = field(
        default_factory=dict, init=False, repr=False
    )
    """아직 첫 걸음을 떼지 않은 드라이버와 그 임대를 놓는 호출 — 시작 전에 끊기면 submitter 의
    정리가 돌지 않으므로 `close()` 가 대신 놓는다 (#1258). 드라이버는 시작하자마자 스스로 빠진다."""
    results: OrderedDict[str, RunResult] = field(default_factory=OrderedDict)
    """완주한 mission 의 결과 — 최근 `max_results` 건만 쥔다. state 는 클 수 있고
    control plane 은 오래 산다; 전부 쥐면 메모리가 run 수만큼 자란다."""
    max_results: int = DEFAULT_MAX_RESULTS
    checkpointer: AbstractAsyncContextManager[BaseCheckpointSaver[Any]] | None = None
    """`open()` 이 열어 submitter 에 붙이고 `close()` 가 닫는 checkpointer — 커넥션은 연 이벤트
    루프에 묶이므로 서버의 lifespan 이 연다. 없으면 submitter 가 가진 것을 그대로 쓴다."""
    _resources: AsyncExitStack = field(default_factory=AsyncExitStack, init=False, repr=False)
    _sweeper: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    """만료된 승인 게이트를 닫는 주기 태스크 (#1004) — `open()` 이 띄우고 `close()` 가 끊는다."""
    _handover: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    """재개의 가져오기 (`reopen`) 와 앞선 시도의 쓰기 — 실패 기록 (`_fail`) · 배포 채우기 (`_pin`) ·
    피드백 신호 (`_write_signals`) — 를 줄 세운다. 생성은 서비스마다, 지키는 것은 `_attempts`
    확인과 그 쓰기들의 순서다. 모두 worker 스레드에서 돌아 (#996) 늦은 쓰기가 같은 프로세스
    (같은 소유자) 의 새 재개의 기록 · 신호를 덮을 수 있다."""
    _attempts: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    """run 별 재개 횟수 — 드라이버가 뜰 때 읽어 두고 실패 기록이 더 나중 시도를 건드리지 않게 본다.
    shortcut: 재개한 run 마다 정수 하나가 남는다 (지우지 않는다), 오래 사는 프로세스에서 커지면
    정리한다."""
    on_run_ended: Callable[[str], Awaitable[None]] | None = None
    """이 프로세스가 구동한 mission 드라이버가 끝날 때 (성공 · 실패, 취소 제외) run id 로 부른다 —
    대화 세션이 큐를 바로 잇는다 (#1164). 예외는 WARN 으로 남기고 드라이버 결과를 바꾸지 않는다."""
    feedback: FeedbackStore | None = None
    """run 피드백 저장소 (#1090) — ``feedback`` 을 선언한 mission 의 기록 · 종료 신호를 남긴다.
    없으면 기록하지 않고 피드백 라우트도 없다."""

    async def open(self) -> None:
        """Open the checkpointer this service owns and start the approval timeout sweeper.

        checkpointer 를 열어 submitter 에 붙이고, 만료된 승인 게이트를 닫는 주기 태스크를 띄웁니다.
        """
        if self.checkpointer is not None:
            saver = await self._resources.enter_async_context(self.checkpointer)
            self.submitter.use_checkpointer(saver)
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.create_task(
                self._sweep_gates(), name="approval-timeout-sweeper"
            )

    async def submit(
        self,
        deployment_id: str,
        initial_state: Mapping[str, Any],
        *,
        mode: str | None = None,
        run_id: str | None = None,
        submitted_by: str = "operator",
        session_id: str = "",
    ) -> RunRecord:
        deployment, topology = self._deployed(deployment_id)
        if mode is not None and GraphMode(mode) is not topology.spec.mode:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="requested mode differs from the graph's declared mode",
                details={"requested": mode, "declared": str(topology.spec.mode)},
            )
        run_id = run_id or new_ulid()
        # 배포 기록에서 **복사**한다 — resume 은 배포를 다시 찾지 않고 이 값으로 잇는다
        overrides = dict(deployment.model_overrides)
        topology = with_recorded_overrides(topology, overrides)
        bound = log.bind(graph=topology.metadata.name, run_id=run_id, mode=str(topology.spec.mode))
        if topology.spec.mode is GraphMode.SERVICE:
            await self.submitter.start_service(
                topology,
                initial_state,
                run_id=run_id,
                submitted_by=submitted_by,
                session_id=session_id,
            )
            # 루프 태스크가 첫 노드를 돌기 전에 배포를 남긴다 — await 를 두지 않는다 (#996 결정)
            self._pin(
                run_id,
                topology,
                overrides,
                deployment.deployment_id,
                submitted_by=submitted_by,
                session_id=session_id,
            )
            record = await asyncio.to_thread(self._record, run_id, topology)
        else:
            # 제출 응답이 돌아간 직후의 GET 이 404 면 안 된다 — 드라이버가 기록을
            # 남기기 전이라도 **여기서** 먼저 쓴다 (read-your-writes). 기록이 이미 있으면
            # (끝난 run 포함) checkpoint thread 가 겹친다 — 없을 때만 만드는 한 연산이라
            # 다른 프로세스의 같은 id 제출과 경합해도 하나만 이긴다 (#711)
            attempt = self._attempts.get(run_id, 0)
            # 쓰기와 구동 사이에서 끊기면 구동기 없는 running 이 남는다 — 취소는 띄운 뒤에 올린다
            until, canceled = await outlast_thread(
                self._announce,
                run_id,
                topology,
                model_overrides=overrides,
                deployment_id=deployment.deployment_id,
                create=True,
                submitted_by=submitted_by,
                session_id=session_id,
            )
            self._drive(
                run_id,
                lambda: self.submitter.submit(
                    topology, initial_state, run_id=run_id, announced=True, lease_until=until
                ),
                attempt,
                let_go=lambda: self.submitter._let_go(topology, run_id, until),
            )
            if canceled:
                raise asyncio.CancelledError
            # 응답은 구동이 조금 진행된 뒤의 기록일 수 있다
            record = await asyncio.to_thread(self._record, run_id, topology)
        bound.info("run submitted", deployment_id=deployment.deployment_id)
        return record

    async def resume(self, run_id: str) -> RunRecord:
        record = await asyncio.to_thread(self.store.get, run_id)
        if record is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message="unknown run",
            )
        # 제출 때 복사해 둔 override 로 잇는다 — 배포가 사라졌어도 시작할 때의 모델이다
        current = self.catalog.graph(record.graph)
        # 임대를 가져가거나 상태를 바꾸기 전에 — 거절이 기록을 건드리지 않게. override 보다 먼저:
        # 버전이 바뀌어 없어진 노드를 가리키는 override 가 VAL_002 로 먼저 터지지 않게
        refuse_version_drift(record, current)
        topology = with_recorded_overrides(current, record.model_overrides)
        # 기록의 배포로 잇는다 — 기록의 배포가 해체됐어도 여기서 거절하지 않는다 (노드가 GRAPH_002)
        # shortcut: 옛 기록의 유일한 READY 배포 판정과 임대 획득 사이에 배포가 바뀔 수 있다 —
        # 옛 기록에만 있는 좁은 창이라 감수한다
        deployment_id = record.deployment_id or self._sole_ready_deployment(record)
        if topology.spec.mode is GraphMode.SERVICE:
            if record.session_id and record.status == str(RunStatus.HALTED):
                # halted 재개만 새 run id (`:resumed`) 로 잇는다. 대화 세션은 halted 를 끝난 run
                # 으로 보고 놓으므로 다음 메시지를 냈을 수 있다 — 받으면 한 세션에 run 둘이 돈다.
                # 세션 run 은 새 메시지로 잇는다 (임대 만료 재개는 같은 id 라 그대로 받는다)
                raise AaestroError(
                    category=ErrorCategory.GRAPH,
                    code=ErrorCode.GRAPH_006,
                    message="a halted conversation session run cannot be resumed under a new id",
                    details={"run_id": run_id, "graph": record.graph},
                )
            resumed = await self.submitter.resume_service(topology, run_id)
            # 재개된 run 은 새 id 일 수 있다 — 그것을 다시 재개할 때도 같은 모델 · 배포여야 한다.
            # 루프 태스크는 아직 돌지 않았다 (await 없이 여기 온다) — 첫 노드 전에 배포가 기록된다
            self._pin(
                resumed.run_id,
                topology,
                record.model_overrides,
                deployment_id,
                submitted_by=record.submitted_by,
                session_id=record.session_id,
            )
            resumed_record = await asyncio.to_thread(self._record, run_id, topology)
        else:
            # 재개 시작은 임대를 가져오는 조건부 갱신이다 — 끝난 run 이거나 소유자의 임대가 만료된
            # run 만 가져오고, 동시에 재개해도 가져온 쪽만 구동한다. 같은 checkpoint thread 를
            # 둘이 이어 쓰면 뒤엉킨다 (#723)
            lease = self.submitter.manager.lease
            until = lease.until()

            def reopened() -> int | None:
                """가져왔으면 이 시도의 재개 횟수 — 띄울 때 다시 읽으면 그 사이 가져간 나중 시도의
                것일 수 있다."""
                with self._handover:
                    if not self.store.reopen(run_id, lease.owner, until, now=lease.clock()):
                        return None
                    attempt = self._attempts[run_id] = self._attempts.get(run_id, 0) + 1
                if not record.deployment_id:
                    # 옛 기록 — 이제 소유자라 빈 배포를 채울 수 있다 (저장소는 빈 값만 채운다)
                    try:
                        self._pin(run_id, topology, {}, deployment_id, attempt=attempt)
                    except BaseException:
                        # 쥔 채 남으면 임대 만료까지 다시 재개되지 않는다 (#1258)
                        self.submitter._let_go(topology, run_id, until)
                        raise
                return attempt

            # 가져온 뒤 구동 전에 끊기면 구동기 없는 running 이 남는다 — 취소는 띄운 뒤에 올린다
            took, canceled = await outlast_thread(reopened)
            if took is None:
                if canceled:
                    raise asyncio.CancelledError
                raise AaestroError(
                    category=ErrorCategory.GRAPH,
                    code=ErrorCode.GRAPH_006,
                    message="run is still running under a live lease",
                    details={"run_id": run_id, "graph": record.graph},
                )
            self.results.pop(run_id, None)
            self._drive(
                run_id,
                lambda: self.submitter.resume(topology, run_id, lease_until=until),
                took,
                let_go=lambda: self.submitter._let_go(topology, run_id, until),
            )
            if canceled:
                raise asyncio.CancelledError
            resumed_record = await asyncio.to_thread(self._record, run_id, topology)
        log.info("run resumed", graph=record.graph, run_id=run_id, mode=record.mode)
        return resumed_record

    async def decide(
        self,
        run_id: str,
        gate_id: str,
        verdict: str,
        *,
        by: str,
        reason: str = "",
        state_patch: Mapping[str, Any] | None = None,
        requested_by: str = "operator",
    ) -> GateDecision:
        """Record a human decision on a parked run's approval gate and act on it (#362).

        결정 대기 (``waiting_human``) 중인 run 의 게이트에 결정을 내립니다. ``approve`` ·
        ``edit`` 는 같은 checkpoint thread 를 이어 그 노드부터 돌리고 (앞 노드는 다시 돌지
        않는다), ``reject`` 는 run 을 ``stopped`` 로 끝냅니다 — 게이트 노드가 ``on_reject:
        skip_iteration`` 인 service 는 그 회차만 건너뛰고 다음 회차로 갑니다 (#998). ``edit`` 의
        patch 는 결정을 기록하기 **전에** 검증합니다.
        결정은 저장소의 조건부 갱신이라 같은 게이트의 동시 결정은 하나만 이깁니다.

        Raises:
            AaestroError: ``NF_001`` (run 없음), ``VAL_002`` (모르는 verdict · patch 가 verdict 와
                맞지 않거나 state 스키마를 어김), ``GRAPH_006`` (대기가 아니거나 게이트가 다르거나
                다른 결정이 먼저 이김 · 그래프 버전이 바뀜), ``GRAPH_001`` (재개할 슬롯이 없음 —
                결정을 기록하지 않는다).
        """
        record = await asyncio.to_thread(self._known, run_id)
        patch = dict(state_patch or {})
        if verdict not in DECIDABLE_VERDICTS:
            raise _decision_refused("unknown verdict", field="verdict")
        if (verdict == "edit") != bool(patch):
            raise _decision_refused(
                "edit needs a state patch and only edit takes one", field="state_patch"
            )
        if record.status != WAITING_HUMAN or record.gate is None or record.gate.gate_id != gate_id:
            raise _not_waiting(record)
        node_id = record.gate.node_id
        # 재개와 같은 순서 — 버전 대조가 override 보다 먼저 (`resume`)
        current = self.catalog.graph(record.graph)
        refuse_version_drift(record, current)
        topology = with_recorded_overrides(current, record.model_overrides)
        skipped = verdict == "reject" and record.gate.skips
        resumed = verdict in RESUMING_VERDICTS or skipped
        if resumed:
            deployment_id = record.deployment_id or self._sole_ready_deployment(record)
            if patch:
                patch = await self.submitter.gate_patch(topology, run_id, patch)
        lease = self.submitter.manager.lease
        until = lease.until()
        decision = GateDecision(
            verdict=verdict,
            decided_by=by,
            decided_at=lease.clock(),
            reason=reason,
            patched_fields=tuple(sorted(patch)),
            skipped=skipped,
        )
        # 결정을 쓰기 전에 슬롯을 잡는다 — 확인만 하면 결정 뒤 재개가 잡기 전에 다른 결정 · 제출이
        # 가져가 기록된 결정이 실패로 끝난다. 재개의 핸들이 이어받고, 그 전에 끝나면 (결정 패배 ·
        # 예외 · 드라이버 실패 · 시작 전 취소) 놓는다 (넘어간 뒤의 release 는 무시)
        reservation = self.submitter.manager.reserve(topology) if resumed else None

        def recorded() -> int | None:
            """이겼으면 이 시도의 재개 횟수 (`reopened` 와 같다)."""
            with self._handover:
                if not self.store.decide(
                    run_id, gate_id, decision, owner=lease.owner, lease_until=until
                ):
                    return None
                return self._attempts.get(run_id, 0)

        try:
            # 결정이 기록된 뒤 이어가기 전에 끊기면 게이트는 닫히고 구동은 뜨지 않는다 — 취소는
            # 이어가기를 띄운 뒤에 올린다
            attempt, canceled = await outlast_thread(recorded)
            if attempt is None:
                if canceled:
                    raise asyncio.CancelledError
                raise _not_waiting(record)
            # 기록된 결정은 되돌릴 수 없다 — 배포 채우기가 실패해도 감사 로그 · 메트릭은 먼저 남긴다
            self._decided(record, node_id, gate_id, decision, attempt, requested_by=requested_by)
            if not decision.resumes:
                late = await self._record_feedback(run_id, attempt, interrupted=canceled)
                canceled = canceled or late
            if reservation is not None:
                answer = {"verdict": verdict, "patch": patch}
                canceled = await self._carry_on(
                    record,
                    topology,
                    until=until,
                    attempt=attempt,
                    deployment_id=deployment_id,
                    reservation=reservation,
                    command=None if skipped else Command(resume=answer),
                    canceled=canceled,
                )
        except BaseException:
            if reservation is not None:
                reservation.release()
            raise
        # 미룬 취소는 try 밖에서 올린다 — 안에서 올리면 구동기가 넘겨받기 전에 예약을 놓는다
        if canceled:
            raise asyncio.CancelledError
        return decision

    async def _carry_on(
        self,
        record: RunRecord,
        topology: GraphTopology,
        *,
        until: float,
        attempt: int,
        deployment_id: str,
        reservation: SlotReservation,
        command: Command[Any] | None,
        canceled: bool,
    ) -> bool:
        """이긴 결정 뒤의 구동 — 사람의 결정과 만료의 건너뛰기가 같이 쓴다.

        ``command`` 가 없으면 대기한 service 회차를 건너뛰고 다음 회차를 띄운다 (#998). 슬롯은
        핸들이 이어받는다. ``canceled`` 는 부른 쪽이 앞에서 미룬 취소다 — 배포를 채우는 사이 온
        취소와 합쳐 돌려주고 부른 쪽이 올린다. 실패하면 그 실패를 원인으로 단 취소를 올린다 —
        원래 예외만 올리면 미룬 취소를 잃는다 (#1250).
        """
        run_id = record.run_id
        try:
            if not record.deployment_id:
                try:
                    _, late = await outlast_thread(
                        self._pin, run_id, topology, {}, deployment_id, attempt=attempt
                    )
                    canceled = canceled or late
                except BaseException:
                    # 결정이 가져온 임대다 — 쥔 채 남으면 임대 만료까지 재개되지 않는다 (#1254)
                    _, late = await outlast_thread(self.submitter._let_go, topology, run_id, until)
                    canceled = canceled or late
                    raise
            self.results.pop(run_id, None)
            if topology.spec.mode is GraphMode.SERVICE:
                # service 는 대기한 iteration 을 잇거나 건너뛰고 루프로 돌아간다
                await self.submitter.continue_service(
                    topology,
                    run_id,
                    lease_until=until,
                    command=command,
                    reservation=reservation,
                )
            else:
                self._drive(
                    run_id,
                    lambda: self.submitter.resume(
                        topology,
                        run_id,
                        lease_until=until,
                        command=command,
                        reservation=reservation,
                    ),
                    attempt,
                    let_go=lambda: self.submitter._let_go(topology, run_id, until),
                )
                self.drivers[run_id].add_done_callback(lambda _: reservation.release())
        except Exception as err:
            if canceled:
                raise asyncio.CancelledError from err
            raise
        return canceled

    async def drain(self, run_id: str) -> RunRecord:
        """Ask a run to stop — a run parked on an approval gate stops right away (#362).

        결정 대기 중인 run 은 구동하는 프로세스가 없으므로 게이트를 ``drained`` 로 닫고 ``stopped``
        로 끝냅니다. 그 밖의 run 은 drain 요청 플래그만 남깁니다 (구동기가 경계에서 멈춘다).

        Raises:
            AaestroError: ``NF_001`` if the run is unknown.
        """
        lease = self.submitter.manager.lease

        def drained() -> tuple[RunRecord, GateDecision | None]:
            if not self.store.request_drain(run_id):
                raise AaestroError(
                    category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="unknown run"
                )
            # 플래그를 **먼저** 쓴다 (이미 대기 중이어도) — 그 뒤의 park 는 플래그를 보고 스스로
            # 닫히므로 (`RunStore.park`) 그 뒤에 읽은 대기 게이트만 닫으면 된다. 닫기가 지면 남이
            # 그 게이트를 결정한 것이고, 이어간 구동의 다음 park 는 플래그를 보고 닫힌다 — 재시도는
            # 없다
            record = self._known(run_id)
            if record.status != WAITING_HUMAN or record.gate is None:
                return record, None
            decision = GateDecision(
                verdict="drained", decided_by="operator", decided_at=lease.clock()
            )
            won = self.store.decide(
                run_id, record.gate.gate_id, decision, owner=lease.owner, lease_until=0.0
            )
            return record, decision if won else None

        # 닫힌 run 은 다시 가져와야 또 대기한다 — 닫기 전에 재개 횟수를 잰다 (`_close_local`)
        attempt = self._attempts.get(run_id, 0)
        # 대기 중인 run 에는 플래그를 읽을 구동기가 없다 — 끊기면 게이트가 열린 채 남으므로 닫고
        # 센 뒤에 취소를 올린다
        (record, decision), canceled = await outlast_thread(drained)
        if decision is not None and record.gate is not None:
            self._decided(
                record,
                record.gate.node_id,
                record.gate.gate_id,
                decision,
                attempt,
                requested_by="operator",
            )
            late = await self._record_feedback(run_id, attempt, interrupted=canceled)
            canceled = canceled or late
        if canceled:
            raise asyncio.CancelledError
        return await asyncio.to_thread(self._known, run_id)

    async def expire_gates(self) -> int:
        """Close every approval gate whose ``approval_timeout_s`` has passed (#1004).

        마감 (``Gate.deadline``) 이 지난 대기 게이트를 ``timeout`` 결정 (``decided_by:
        system:timeout``) 으로 닫고 run 을 ``stopped`` 로 끝냅니다. 게이트 노드가 ``on_reject:
        skip_iteration`` 인 service 는 슬롯을 먼저 잡고 닫은 뒤 사람의 반려와 같은 길로 다음
        회차를 띄웁니다 — 슬롯이 없으면 닫지 않고 다음 주기에 다시 훑습니다 (#998). 닫기는 저장소의
        조건부 갱신 (``decide``) 이라 사람의 결정 · 다른 control plane 의 훑기와 겹쳐도 하나만
        이기고, 진 쪽은 조용히 넘어갑니다. 한 run 의 기록 실패는 WARN 으로 남기고 나머지 run 을
        계속 훑습니다.

        Returns:
            이번 훑기가 닫은 게이트 수.

        Raises:
            AaestroError: ``STOR_003`` — run 목록을 읽지 못했다 (다음 주기에 다시 훑는다).
        """
        lease = self.submitter.manager.lease
        now = lease.clock()
        closed = 0
        for record in await asyncio.to_thread(self.store.waiting):
            gate = record.gate
            if record.status != WAITING_HUMAN or gate is None or gate.deadline is None:
                continue
            if gate.deadline > now:
                continue
            attempt = self._attempts.get(record.run_id, 0)  # 닫기 전에 잰다 (`_close_local`)
            reservation = None
            won = False
            try:
                # 건너뛰지 않는 게이트는 카탈로그를 읽지 않고 닫는다 (#1004) — 건너뛸 게이트만
                # 이어갈 토폴로지 · 배포가 필요하고, 읽지 못하면 닫지 않는다
                skipping = self._skipping(record) if gate.skips else None
                until = 0.0
                if skipping is not None:
                    # 사람의 반려와 같은 순서 — 닫기 전에 슬롯을 잡는다 (없으면 GRAPH_001)
                    reservation = self.submitter.manager.reserve(skipping[0])
                    until = lease.until()
                decision = GateDecision(
                    verdict="timeout",
                    decided_by=TIMEOUT_DECIDER,
                    decided_at=now,
                    skipped=skipping is not None,
                )
                # 닫힌 뒤 끊기면 다음 훑기는 그 run 을 고르지 않는다 — 세고 나서 취소를 올린다
                won, canceled = await outlast_thread(
                    self.store.decide,
                    record.run_id,
                    gate.gate_id,
                    decision,
                    owner=lease.owner,
                    lease_until=until,
                )
                if won:
                    self._decided(
                        record, gate.node_id, gate.gate_id, decision, attempt, requested_by="system"
                    )
                    closed += 1
                    if not decision.resumes:
                        late = await self._record_feedback(
                            record.run_id, attempt, interrupted=canceled
                        )
                        canceled = canceled or late
                    if skipping is not None and reservation is not None:
                        try:
                            canceled = await self._carry_on(
                                record,
                                skipping[0],
                                until=until,
                                attempt=attempt,
                                deployment_id=skipping[1],
                                reservation=reservation,
                                command=None,
                                canceled=canceled,
                            )
                        except (AaestroError, asyncio.CancelledError) as err:
                            # 미룬 취소가 있으면 실패는 그 원인으로 온다
                            failure = err if isinstance(err, AaestroError) else err.__cause__
                            if isinstance(failure, Exception):
                                # 결정은 이미 기록됐다 — 닫히지 않았다고 읽히지 않게 따로 남긴다
                                log.warning(
                                    "approval gate expired, next iteration not started",
                                    graph=record.graph,
                                    run_id=record.run_id,
                                    node_id=gate.node_id,
                                    gate_id=gate.gate_id,
                                    error_code=(
                                        failure.code
                                        if isinstance(failure, AaestroError)
                                        else ErrorCode.INTERNAL_001
                                    ),
                                    exc_info=failure,
                                )
                            if isinstance(err, asyncio.CancelledError):
                                raise
            except (AaestroError, asyncio.CancelledError) as err:
                unrecorded: BaseException | None = err
                if isinstance(err, asyncio.CancelledError):
                    # 미룬 취소의 원인이 쓰기 실패다 — 기록된 뒤 (`won`) 의 실패는 위에서 남겼다
                    unrecorded = None if won else err.__cause__
                if isinstance(unrecorded, AaestroError):
                    log.warning(
                        "approval gate expiry not recorded",
                        graph=record.graph,
                        run_id=record.run_id,
                        node_id=gate.node_id,
                        gate_id=gate.gate_id,
                        error_code=unrecorded.code,
                    )
                if isinstance(err, asyncio.CancelledError):
                    raise
                continue
            finally:
                # 진 닫기 · 실패한 구동의 예약 — 핸들로 넘어갔으면 아무것도 하지 않는다
                if reservation is not None:
                    reservation.release()
            if canceled:
                raise asyncio.CancelledError
        return closed

    def _skipping(self, record: RunRecord) -> tuple[GraphTopology, str]:
        """만료로 건너뛸 게이트 (``Gate.skips``) 의 다음 회차를 이을 토폴로지와 배포 (#998).

        읽지 못하거나 버전이 바뀌었으면 (``GRAPH_006``) 올려서 닫지 않는다 — 건너뛸 run 은
        구동해야 하므로 닫기만 하고 끝낼 수 없다.
        """
        current = self.catalog.graph(record.graph)
        refuse_version_drift(record, current)
        topology = with_recorded_overrides(current, record.model_overrides)
        return topology, record.deployment_id or self._sole_ready_deployment(record)

    async def _sweep_gates(self) -> None:
        """`expire_gates` 를 주기마다 돌린다 — 한 번의 실패가 태스크를 끝내지 않는다."""
        lease = self.submitter.manager.lease
        while True:
            try:
                await self.expire_gates()
            except Exception as err:  # 기록하고 다음 주기에 다시 훑는다 — 태스크를 끝내지 않는다
                log.warning(
                    "approval gate sweep failed",
                    error_code=(
                        err.code if isinstance(err, AaestroError) else ErrorCode.INTERNAL_001
                    ),
                    exc_info=err,
                )
            # 갱신 루프와 같은 주입된 sleep — 테스트가 실제로 기다리지 않게
            await lease.sleep(APPROVAL_SWEEP_INTERVAL_S)

    def _decided(
        self,
        record: RunRecord,
        node_id: str,
        gate_id: str,
        decision: GateDecision,
        attempt: int,
        *,
        requested_by: str,
    ) -> None:
        """기록된 결정의 감사 로그 · 메트릭 — 끝나는 결정은 run 종료로도 센다. 값은 싣지 않는다.

        ``requested_by`` 는 결정을 낸 토큰 (``operator`` | ``channel``, 만료는 ``system``) 이고
        ``submitted_by`` 는 run 기록의 제출 주체다 (#1080).
        """
        log.info(
            "approval decision recorded",
            graph=record.graph,
            run_id=record.run_id,
            node_id=node_id,
            gate_id=gate_id,
            verdict=decision.verdict,
            decided_by=decision.decided_by,
            patched_fields=list(decision.patched_fields),
            skipped=decision.skipped,
            submitted_by=record.submitted_by,
            requested_by=requested_by,
        )
        if not decision.resumes:
            self._close_local(record.run_id, attempt)
        metrics = self.submitter.metrics
        if metrics is None:
            return
        telemetry = OrchestratorTelemetry(metrics, graph=record.graph, mode=GraphMode(record.mode))
        telemetry.approval_decided(verdict=decision.verdict)
        if decision.skipped:
            # 건너뛴 회차는 결정한 쪽이 한 번 센다 — 결정이 원자적이라 이긴 쪽 하나뿐이다
            telemetry.expose_halted()
            telemetry.iteration_finished(status=STATUS_SKIPPED)
        elif not decision.resumes:
            telemetry.run_closed(status=str(RunStatus.STOPPED))

    def _close_local(self, run_id: str, attempt: int) -> None:
        """닫기가 성공한 자리에서 이 프로세스의 대기 핸들 · 결과를 ``stopped`` 로 맞춘다 (#1052).

        저장소를 다시 읽지 않는다 — 닫혔다는 것을 이미 알고, 재조회가 실패해도 맞춰야 한다.
        ``attempt`` 는 닫기 전에 잰 재개 횟수다 — 닫은 run 이 다시 대기하려면 재개가 가져와야 하므로
        그 사이 바뀌었으면 지금의 대기 핸들 · 결과는 닫은 게이트의 것이 아니다 (#996 리뷰).
        """
        if self._attempts.get(run_id, 0) != attempt:
            return
        local = self.submitter.manager.runs.get(run_id)
        if local is not None and local.status is RunStatus.WAITING_HUMAN:
            # service 는 park 직후 done callback 전에는 슬롯을 아직 쥔다 — 먼저 돌려줘야 callback 이
            # release 로 가서 ``aaestro_runs_total`` 을 또 세지 않는다 (이미 돌려줬으면 no-op)
            self.submitter.manager.suspend(run_id)
            local.status = RunStatus.STOPPED
        result = self.results.get(run_id)
        if result is not None and result.status is RunStatus.WAITING_HUMAN:
            self.results[run_id] = replace(result, status=RunStatus.STOPPED)

    @property
    def durable(self) -> bool:
        """checkpoint 가 프로세스를 넘어 남는가 — 설정된 checkpointer 종류로 판정한다 (#365)."""
        return durable_checkpointer(self.submitter.checkpointer)

    async def gate_values(self, run_id: str) -> dict[str, Any]:
        """The state a parked run's approval gate decides on (``RunSubmitter.gate_values``)."""
        record = await asyncio.to_thread(self._known, run_id)
        return await self.submitter.gate_values(self.catalog.graph(record.graph), run_id)

    async def ended_result(self, record: RunRecord) -> dict[str, Any] | None:
        """``state`` · ``error`` of a finished mission this process did not drive (#1079).

        끝난 (completed · failed · stopped) mission 기록에만 답하고 그 밖은 None — 조회 응답에 키를
        더하지 않는다. 메모리 결과와 같은 규칙이다: state 는 completed 일 때만 (checkpoint 가 휘발 ·
        없음 · 그래프를 카탈로그에서 찾지 못함 · 시작 버전과 현재 버전이 다르면 None — #975 와 같은
        판정), failed · stopped 는 ``{}``. error 는 기록에
        남은 코드뿐이다 (message · details 는 남기지 않는다).
        """
        if record.mode != GraphMode.MISSION.value or record.status not in _ENDED:
            return None
        state: dict[str, Any] | None = {}
        if record.status == str(RunStatus.COMPLETED):
            try:
                topology = self.catalog.graph(record.graph)
                # 다른 버전의 선언으로 지은 채널은 없는 필드를 빼고 읽는다 — 잘린 state 대신 null
                refuse_version_drift(record, topology)
            except AaestroError:
                # 그래프가 사라졌거나 버전이 바뀌었다 — state 를 읽을 수 없을 뿐 run 은 끝났다
                state = None
            else:
                state = await self.submitter.ended_state(topology, record.run_id)
        error = (
            {
                "code": record.error_code,
                "category": record.error_category,
                "retryable": record.error_retryable,
            }
            if record.status == str(RunStatus.FAILED) and record.error_code
            else None
        )
        return {"state": state, "error": error}

    async def checkpoints(
        self, run_id: str, *, iteration: int | None = None
    ) -> list[tuple[StateSnapshot, int | None]]:
        """A run's node-boundary checkpoints, newest first, with their service iteration (#365).

        service run 은 ``iteration`` 하나를, 없으면 최근 iteration 몇 개를 봅니다
        (``RunSubmitter.checkpoints``). mission 에 ``iteration`` 을 주면 ``VAL_002``.

        **전제**: 호출자가 fork 할 수 있는 run 인지 먼저 거른다 — durable checkpointer.
        """
        record = await asyncio.to_thread(self._known, run_id)
        return await self.submitter.checkpoints(
            self.catalog.graph(record.graph), run_id, iteration=record.iteration, only=iteration
        )

    async def fork(
        self,
        run_id: str,
        checkpoint_id: str,
        state_patch: Mapping[str, Any],
        *,
        new_run_id: str | None = None,
        iteration: int | None = None,
        inherit_run_memory: bool = False,
    ) -> RunRecord:
        """Start a new run from a checkpoint of another run, with a state patch (#365).

        다른 run 의 노드 경계 checkpoint 에서 state 를 고쳐 **새 run id** 로 그 지점부터 돌립니다.
        원본 run 의 기록 · checkpoint 는 건드리지 않습니다 (진행 중인 원본도). 새 run 은 새 제출과
        같이 이 프로세스가 소유 · 임대로 구동하고, 모델 override · 배포는 원본 기록에서 복사합니다.

        service run 은 그 checkpoint 의 iteration 부터 새 service run 으로 이어 돈다 — 슬롯은 새
        service run 과 같이 센다. checkpoint 는 ``iteration`` 의 thread 에서, 없으면 목록과
        같은 최근 iteration 몇 개에서 찾는다 — 그 밖이면 ``NF_001``, mission 에 ``iteration``
        은 ``VAL_002``.

        ``inherit_run_memory`` 면 원본 run 의 run space (와 원본이 이어받은 것) 를 ``origin.<별칭>``
        으로 읽기 전용으로 잇는다 — 그 행은 새 run 기록과 함께 저장소에 남는다.

        **전제**: 호출자가 fork 할 수 있는 run 인지 먼저 거른다 — durable checkpointer.

        Raises:
            AaestroError: ``NF_001`` (run · checkpoint 없음), ``VAL_002`` (patch · 끝난
                checkpoint · 상속 별칭이 겹치거나 형식이 틀림), ``GRAPH_006`` (새 run id 에 기록이
                있음).
        """
        record = await asyncio.to_thread(self._known, run_id)
        topology = with_recorded_overrides(self.catalog.graph(record.graph), record.model_overrides)
        # 기록을 만들기 전에 거른다 — 틀린 요청이 failed run 기록을 남기지 않게
        point = await self.submitter.fork_point(
            topology,
            run_id,
            checkpoint_id,
            state_patch,
            iteration=record.iteration,
            only=iteration,
        )
        deployment_id = record.deployment_id or self._sole_ready_deployment(record)
        forked = new_run_id or new_ulid()
        inherited = (
            await asyncio.to_thread(self._inheritance, record, forked, topology)
            if inherit_run_memory
            else ()
        )
        attempt = self._attempts.get(forked, 0)
        # 기록 뒤에 끊기면 아래 정리 경로가 그 running 기록을 닫는다 — 쓰기가 끝난 뒤에
        until, canceled = await outlast_thread(
            self._announce,
            forked,
            topology,
            model_overrides=record.model_overrides,
            deployment_id=deployment_id,
            create=True,
            forked_from={"run_id": run_id, "checkpoint": checkpoint_id},
            inherited=inherited,
            # service fork 는 고른 iteration 의 thread 에 복사한다 — 구동 전에 죽어도 재개가
            # 그 thread 를 찾게 처음 기록에 그 회차를 쓴다
            iteration=point.iteration or 0,
        )
        try:
            if canceled:
                raise asyncio.CancelledError
            until = await self.submitter.prepare_fork(
                topology, point, run_id=forked, lease_until=until
            )
            if point.iteration is not None:
                await self.submitter.fork_service(topology, point, run_id=forked, lease_until=until)
        except BaseException as err:
            # 띄우지 못했다 — 취소 (CancelledError 는 Exception 이 아니다) 를 포함해
            # 방금 만든 running 기록을 닫는다. GRAPH_006 (준비 중 임대를 잃었다) 은
            # 그 기록이 이제 남의 것이라는 뜻이다
            if not (isinstance(err, AaestroError) and err.code == ErrorCode.GRAPH_006):
                # 두 번째 취소가 와도 기록을 닫을 때까지 기다린다 — 올리는 것은 원래 예외다
                _, late = await outlast_thread(self._fail, forked, attempt, err)
                if self._attempts.get(forked, 0) == attempt:  # 나중 시도의 결과는 그 시도의 것이다
                    self.results.pop(forked, None)  # 루프의 상태라 스레드 밖에서 지운다
                # 구동기 밖에서 failed 로 닫힌 run — 같은 종료 신호를 남긴다 (#1090)
                stopped = isinstance(err, asyncio.CancelledError)
                again = await self._record_feedback(forked, attempt, interrupted=stopped or late)
                if (late or again) and not stopped:
                    raise asyncio.CancelledError from err
            raise
        if point.iteration is None:
            self._drive(
                forked,
                lambda: self.submitter.fork(topology, point, run_id=forked, lease_until=until),
                attempt,
                let_go=lambda: self.submitter._let_go(topology, forked, until),
            )
        forked_record = await asyncio.to_thread(self._record, forked, topology)
        # patch 값은 싣지 않는다 — 키 수만
        log.info(
            "run forked",
            graph=record.graph,
            run_id=forked,
            forked_from_run=run_id,
            forked_from_checkpoint=checkpoint_id,
            patched_fields=len(state_patch),
            inherited_spaces=len(inherited),
            # service run 로그는 iteration 을 싣는다 (05 Per-Component Required Fields)
            **({} if point.iteration is None else {"iteration": point.iteration}),
        )
        return forked_record

    async def steer(
        self,
        run_id: str,
        text: str,
        *,
        by: str,
        node: str | None = None,
        steer_id: str | None = None,
    ) -> SteerReceipt | None:
        """Forward an operator instruction to the task a run is executing right now.

        run 이 지금 실행 중인 노드 태스크에 운영자 지시를 전달합니다 (#364). 진행 중 태스크를
        아는 것은 run 을 구동하는 노드 런타임뿐이라 그쪽에 맡깁니다.

        Returns:
            Where it went — or ``None`` when this service's node runtime cannot forward a
            steer at all. 그것을 어떻게 답할지(501)는 HTTP 표면이 정합니다.

        Raises:
            AaestroError: The runtime's or the agent's refusal (``NF_001``, ``VAL_002``).
        """
        runtime = self.submitter.runtime
        if not isinstance(runtime, SteerableRuntime):
            return None
        return await runtime.steer(run_id, text, by=by, node=node, steer_id=steer_id)

    def result_of(self, run_id: str) -> RunResult | None:
        """완주한 mission 의 결과 — 이 프로세스가 구동한 것만 안다.

        결정 대기로 멈춘 결과는 낡을 수 있다 (#1052) — 게이트가 닫혀 끝났으면 ``stopped`` 로, 다른
        프로세스가 이어갔으면 버리고 None (조회 API 는 기록으로 답한다).
        """
        result = self.results.get(run_id)
        if result is None or result.status not in (RunStatus.WAITING_HUMAN, RunStatus.STOPPED):
            return result
        try:
            recorded = self.store.get(run_id)
        except Exception as err:  # noqa: BLE001 — 조회는 로컬 값으로 물러난다 (취소는 삼키지 않는다)
            log.warning(
                "run record unreadable, keeping local result",
                run_id=run_id,
                error_code=err.code if isinstance(err, AaestroError) else None,
                exception_type=type(err).__name__,
            )
            return result
        if recorded is None or recorded.status == str(result.status):
            return result
        if result.status is RunStatus.WAITING_HUMAN and recorded.status == str(RunStatus.STOPPED):
            # 다른 control plane 이 게이트를 닫아 끝났다
            result = replace(result, status=RunStatus.STOPPED)
            self.results[run_id] = result
            return result
        # 다른 프로세스가 이어가 진행 중이거나 끝냈다 — 그 결과는 이 프로세스가 모르므로 낡은
        # 대기 · 정지 결과를 버리고 조회가 기록으로 답하게 한다
        self.results.pop(run_id, None)
        return None

    async def close(self) -> None:
        """Cancel every driver, wait for their cleanup, then stop the services.

        시작 전에 끊긴 드라이버의 임대는 여기서 놓는다 — 만료를 기다리지 않고 재개를 받는다.

        드라이버마다 한 번씩만 끊고 정리를 병렬로 기다린다. 바깥 취소(종료 timeout)가 오면
        드라이버에 취소를 한 번 더 넣어 정리를 끊고, 그것들이 끝난 뒤 서비스를 정지하고 취소를
        다시 올린다 (`cancel_all_and_wait`) — 그래서 취소가 전파되기까지 잘린 정리와 서비스 정지만큼
        더 걸릴 수 있다. 기다리는 사이 새로 뜬 드라이버도 같은 방식으로 끊고 기다린다.
        """
        try:
            sweeper, self._sweeper = self._sweeper, None
            # sweeper 와 드라이버를 한 번에 끊는다 — 따로 기다리면 sweeper 를 기다리다 받은 바깥
            # 취소가 드라이버를 끊기 전에 빠져나가 드라이버가 닫힌 checkpointer 위에 남는다
            stopping: set[asyncio.Task[Any]] = {
                *([sweeper] if sweeper is not None else []),
                *self.drivers.values(),
                *self.superseded,
            }
            interrupted: asyncio.CancelledError | None = None
            while stopping:
                try:
                    await self._stop_tasks(stopping, sweeper)
                except asyncio.CancelledError as err:
                    # 새로 뜬 드라이버까지 멈춘 뒤에 올린다
                    interrupted = err
                # 끊긴 드라이버가 미룬 취소를 올리기 전에 다음 run 을 띄웠을 수 있다 (종료 훅의
                # 제출). 시작 전에 끊긴 것은 `drivers` 에서 스스로 빠지지 않으므로 done 으로 거른다
                stopping |= {*self.drivers.values(), *self.superseded}
                stopping = {task for task in stopping if not task.done()}
            if interrupted is not None:
                raise interrupted
        finally:
            # 시작도 못 한 드라이버는 finally 를 타지 않아 스스로 빠지지도, 임대를 놓지도 않는다
            self.drivers.clear()
            self.superseded.clear()
            # 끝나지 않은 것은 곧 시작해 스스로 빠진다 — 도는 run 의 임대를 놓지 않게 남긴다
            ended = [task for task in self._unstarted if task.done()]
            releases = [self._unstarted.pop(task) for task in ended]
            try:
                if releases:
                    await settle_thread(lambda: [let_go() for let_go in releases])
            finally:
                try:
                    await self.submitter.stop_services()
                finally:
                    # 드라이버와 service 가 멈춘 뒤에 닫는다 — 정리 중의 마지막 저장이 커넥션을 쓴다
                    await self._resources.aclose()

    async def _stop_tasks(
        self, tasks: Iterable[asyncio.Task[Any]], sweeper: asyncio.Task[None] | None
    ) -> None:
        """`close()` 의 한 바퀴 — 태스크들을 끊고 기다린 뒤 취소가 아닌 실패를 남긴다."""
        failures = await cancel_all_and_wait(tasks)
        for task, err in failures.items():
            if task is sweeper:
                log.warning("approval gate sweeper ended with an error", exc_info=err)
                continue
            run_id = task.get_name()
            record = await asyncio.to_thread(self._lookup_for_log, run_id)
            # 드라이버가 이미 ERROR 로 남긴 실패다 — 종료 경로의 반복이라 WARN
            log.warning(
                "run driver failed while closing",
                graph=record.graph if record is not None else None,
                run_id=run_id,
                error_code=(err.code if isinstance(err, AaestroError) else ErrorCode.INTERNAL_001),
                exc_info=err,
            )

    def _lookup_for_log(self, run_id: str) -> RunRecord | None:
        """종료 경로의 로그용 조회 — 저장소 실패가 남은 정리와 종료 결과를 바꾸지 않게 한다."""
        try:
            return self.store.get(run_id)
        except AaestroError:
            return None

    # --- 내부 --------------------------------------------------------------

    def _known(self, run_id: str) -> RunRecord:
        record = self.store.get(run_id)
        if record is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="unknown run"
            )
        return record

    def _deployed(self, deployment_id: str) -> tuple[DeploymentRecord, GraphTopology]:
        deployment = self.deployments.get(deployment_id)
        if deployment.status != DeploymentStatus.READY:
            raise not_deployed_for_runs(deployment_id, status=str(deployment.status))
        topology = self.catalog.graph(deployment.graph)
        if topology.metadata.version != deployment.version:
            # 배포된 컨테이너는 그 버전의 선언으로 떴다 — 다른 버전으로 run 을 내면
            # 노드/에이전트 매핑이 어긋난 채 돈다
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="graph version differs from the deployed one — redeploy first",
                details={
                    "graph": deployment.graph,
                    "deployed": deployment.version,
                    "current": topology.metadata.version,
                },
            )
        return deployment, topology

    def _announce(
        self,
        run_id: str,
        topology: GraphTopology,
        *,
        model_overrides: Mapping[str, Mapping[str, Any]] | None = None,
        deployment_id: str = "",
        create: bool = False,
        forked_from: Mapping[str, str] | None = None,
        inherited: tuple[InheritedSpace, ...] = (),
        iteration: int = 0,
        submitted_by: str = "operator",
        session_id: str = "",
    ) -> float:
        """run 기록을 이 프로세스의 소유 · 임대로 남기고, 쓴 임대 만료를 돌려준다."""
        # 새 기록은 처음부터 이 프로세스의 임대를 쥔다 — 소유자 없는 running 은 만료로 보여
        # 드라이버가 뜨기 전에 다른 프로세스의 재개가 가져갈 수 있다 (#723)
        lease = self.submitter.manager.lease
        until = lease.until()
        record = RunRecord(
            run_id=run_id,
            graph=topology.metadata.name,
            mode=str(topology.spec.mode),
            status=str(RunStatus.RUNNING),
            iteration=iteration,
            updated_at=_now(),
            model_overrides={k: dict(v) for k, v in (model_overrides or {}).items()},
            owner=lease.owner,
            lease_until=until,
            deployment_id=deployment_id,
            forked_from=forked_from or {},
            submitted_by=submitted_by,
            session_id=session_id,
            # 저장소는 처음 기록에서만 받는다 — resume 의 재공지가 현재 그래프로 덮지 않는다
            **participation(topology),
        )
        # 비워 보내도 저장소가 기존 override 를 보존한다 — resume 의 재공지가 지우지 않는다
        written = (
            self.store.create(record, inherited=inherited) if create else self.store.upsert(record)
        )
        if not written:
            # 새 제출이면 같은 id 의 기록이 이미 있고, 재공지면 다른 프로세스가 소유한 run
            # 기록이다 (같은 id 의 service run) — 202 를 내지 않는다
            raise run_refused(run_id, topology.metadata.name)
        if create:
            self._open_feedback(run_id, topology)
        return until

    def _inheritance(
        self, origin: RunRecord, forked: str, topology: GraphTopology
    ) -> tuple[InheritedSpace, ...]:
        """fork 가 읽을 원본의 run space — 원본의 것과 원본이 이어받은 것을 한 단으로 편다 (#365).

        행은 원본 space id 를 그대로 가리킨다 — 판정이 계보를 따라가지 않고 이 행만 읽는다.
        """
        rows = [
            InheritedSpace(
                forked,
                f"{INHERITED_PREFIX}{alias}",
                origin.run_id,
                alias,
                f"run:{origin.run_id}:{alias}",
            )
            for alias in origin.memory_spaces
        ] + [
            InheritedSpace(
                forked,
                f"{INHERITED_PREFIX}{row.alias}",
                row.origin_run,
                row.origin_alias,
                row.space_id,
            )
            for row in self.store.inherited(origin.run_id)
        ]
        taken = set(participation(topology)["memory_spaces"])
        for row in rows:
            if row.alias in taken:
                raise _inheritance_refused("alias_conflict")
            taken.add(row.alias)
            # 별칭은 평탄화할 때마다 길어진다 — space id 와 같은 길이 규칙으로 묶는다
            if (
                re.fullmatch(MEMORY_ALIAS_CHARS, row.alias) is None
                or not target_is_valid(row.alias)
                or not target_is_valid(row.space_id)
            ):
                raise _inheritance_refused("alias_invalid")
        return tuple(rows)

    def _sole_ready_deployment(self, record: RunRecord) -> str:
        """배포가 없는 옛 기록 (#476) 이 이어갈 배포 — 그 그래프의 READY 배포가 하나일 때만."""
        ready = sorted(
            found.deployment_id
            for found in self.deployments.deployments()
            if found.graph == record.graph and found.status == DeploymentStatus.READY
        )
        if len(ready) > 1:
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_010,
                message="run has no recorded deployment and several deployments run its graph",
                details={"run_id": record.run_id, "graph": record.graph, "deployments": ready},
            )
        if not ready:
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_006,
                message="run has no recorded deployment and its graph has no ready deployment",
                details={"run_id": record.run_id, "graph": record.graph},
            )
        return ready[0]

    def _pin(
        self,
        run_id: str,
        topology: GraphTopology,
        model_overrides: Mapping[str, Mapping[str, Any]],
        deployment_id: str,
        *,
        attempt: int | None = None,
        submitted_by: str = "operator",
        session_id: str = "",
    ) -> None:
        """run 기록에 override · 배포를 남긴다 — 기록은 보통 submitter 의 슬롯이 먼저 쓴다.

        ``attempt`` 는 run 을 가져온 시도의 재개 횟수다 — 주면 읽기와 쓰기를 `_handover` 안에서 하고
        그 사이 같은 프로세스의 다른 재개가 다시 가져갔으면 쓰지 않는다. 읽어 둔 기록을 그대로 다시
        쓰므로, 나중 시도가 끝낸 run 을 옛 running 으로 되살리지 않게 (#996 리뷰).
        """
        if attempt is not None:
            with self._handover:
                if self._attempts.get(run_id, 0) == attempt:
                    self._pin(
                        run_id,
                        topology,
                        model_overrides,
                        deployment_id,
                        submitted_by=submitted_by,
                        session_id=session_id,
                    )
            return
        record = self.store.get(run_id)
        if record is None:
            # 슬롯이 다른 저장소를 보면 여기가 첫 기록이다 — 빠뜨리면 resume 이 manifest 모델로 돈다
            self._announce(
                run_id,
                topology,
                model_overrides=model_overrides,
                deployment_id=deployment_id,
                submitted_by=submitted_by,
                session_id=session_id,
            )
            return
        if record.deployment_id and (
            not model_overrides or record.model_overrides == model_overrides
        ):
            return
        pinned = self.store.upsert(
            RunRecord(
                **{
                    **record.__dict__,
                    # 이 프로세스의 이름으로 쓴다 — 기록의 소유자를 실으면 남의 기록도 통과한다
                    "owner": self.submitter.manager.lease.owner,
                    "model_overrides": {k: dict(v) for k, v in model_overrides.items()},
                    "deployment_id": deployment_id,
                }
            )
        )
        if not pinned:
            # run 은 이미 떴다 — 그 사이 소유자가 바뀐 것이라 실패시키지 않고 남긴다
            log.warning(
                "run model overrides and deployment not recorded, owner changed",
                graph=topology.metadata.name,
                run_id=run_id,
                error_code=ErrorCode.GRAPH_006,
            )

    def _record(self, run_id: str, topology: GraphTopology) -> RunRecord:
        record = self.store.get(run_id)
        if record is None:  # pragma: no cover - 방금 썼다 (service 는 submitter 가 쓴다)
            self._announce(run_id, topology)
            record = self.store.get(run_id)
        assert record is not None  # noqa: S101 — 바로 위에서 썼다
        return record

    async def _notify_ended(self, run_id: str) -> None:
        """`on_run_ended` 를 부른다 — 훅의 실패는 드라이버의 결과가 아니다."""
        if self.on_run_ended is None:
            return
        try:
            await self.on_run_ended(run_id)
        except Exception as err:  # noqa: BLE001 — 훅 실패가 구동 결과를 바꾸지 않는다 (취소는 삼키지 않는다)
            log.warning(
                "run end hook failed",
                run_id=run_id,
                error_code=err.code if isinstance(err, AaestroError) else None,
                exception_type=type(err).__name__,
            )

    def _open_feedback(self, run_id: str, topology: GraphTopology) -> None:
        """``feedback`` 을 선언한 mission 의 피드백 기록을 만든다 — 실패는 run 을 막지 않는다."""
        spec = topology.spec.feedback
        if self.feedback is None or spec is None:
            return
        now = self.submitter.manager.lease.clock()
        try:
            self.feedback.create(
                run_id,
                topology.metadata.name,
                expires_at=now + spec.retention_days * 86400,
                now=now,
                declared=spec.signals,
            )
        except Exception as err:  # noqa: BLE001 — 피드백 기록 실패가 제출 결과를 바꾸지 않는다
            self._feedback_not_recorded(run_id, topology.metadata.name, err)

    async def _record_feedback(
        self, run_id: str, attempt: int, *, interrupted: bool = False
    ) -> bool:
        """끝난 run 의 신호를 남기고, 그 사이 취소가 왔으면 True 를 돌려준다 (#1090).

        첫 취소는 신호를 다 남길 때까지 미루고 두 번째 취소는 읽기를 끊는다 (시작한 쓰기는 마친다) —
        부른 쪽이 종료 처리를 마친 뒤 취소를 올린다. ``interrupted`` 는 부르기 전에 이미 취소됐다는
        뜻이라 다음 취소가 곧 두 번째다. 두 취소가 모두 부르기 전에 소비됐으면 더 올 취소가 없다 —
        그때는 읽기 상한 (``FEEDBACK_READ_TIMEOUT_S``) 이 기다림을 끝낸다. 한계: 끊기거나 상한을
        넘긴 읽기의 신호는 남지 않는다 (결과 기억 · 종료 훅 순서는 그대로다).
        """
        if self.feedback is None:
            return False
        writing = asyncio.create_task(self._write_signals(run_id, attempt))
        swallowed = 0
        while not writing.done():
            try:
                await asyncio.wait({writing})
            except asyncio.CancelledError:
                if interrupted or swallowed:
                    writing.cancel()
                swallowed += 1
        # 미룬 취소는 취소 계수에서도 되돌린다 (`outlast_thread` 와 같다)
        current = asyncio.current_task()
        if current is not None:
            for _ in range(swallowed):
                current.uncancel()
        return bool(swallowed)

    async def _write_signals(self, run_id: str, attempt: int) -> None:
        """끝난 (completed · failed · stopped) mission 의 신호를 피드백 기록에 쓴다.

        끝나지 않았거나 (``waiting_human`` 등) 피드백 기록이 없으면 아무것도 하지 않는다. 만들
        신호는 기록이 쥔 시작 때의 선언이 정한다. ``attempt`` 는 run 을 닫은 시도의 재개 횟수다
        (닫기 전에 잰 값) — 신호를 읽는 사이 같은 프로세스의 재개가 가져갔으면 쓰지 않는다
        (`_fail` 과 같다). 다른 프로세스의 재개는 이 횟수로 보이지 않는다. 실패와 checkpoint
        읽기의 상한 초과는 WARN 만 남기고 run 결과를 바꾸지 않는다.
        """
        feedback = self.feedback
        if feedback is None:
            return
        graph: str | None = None
        try:
            record = await asyncio.to_thread(self.store.get, run_id)
            if (
                record is None
                or record.mode != GraphMode.MISSION.value
                or record.status not in _ENDED
            ):
                return
            graph = record.graph
            opened = await asyncio.to_thread(feedback.get, run_id)
            if opened is None:
                return
            topology = await asyncio.to_thread(self.catalog.graph, record.graph)
            # 다른 버전의 선언으로 지은 채널은 신호를 잘못 읽는다 (`ended_result` 와 같은 판정)
            refuse_version_drift(record, topology)
            declared = FeedbackSpec.model_validate({"signals": opened.declared})
            topology = topology.model_copy(
                update={"spec": topology.spec.model_copy(update={"feedback": declared})}
            )
            async with asyncio.timeout(FEEDBACK_READ_TIMEOUT_S):
                nodes, passes = await self.submitter.feedback_values(topology, run_id)
            signals = run_signals(
                topology, error_code=record.error_code or None, nodes=nodes, passes=passes
            )

            def written() -> None:
                with self._handover:
                    if self._attempts.get(run_id, 0) == attempt:
                        feedback.set_signals(run_id, signals)

            await outlast_thread(written)
        except Exception as err:  # noqa: BLE001 — 피드백 기록 실패가 run 결과를 바꾸지 않는다
            self._feedback_not_recorded(run_id, graph, err)

    @staticmethod
    def _feedback_not_recorded(run_id: str, graph: str | None, err: Exception) -> None:
        # 예외 문자열은 싣지 않는다 — 저장소 오류에 값이 섞일 수 있다
        log.warning(
            "run feedback not recorded",
            run_id=run_id,
            graph=graph,
            error_code=err.code if isinstance(err, AaestroError) else None,
            exception_type=type(err).__name__,
        )

    def _remember(self, run_id: str, result: RunResult) -> None:
        self.results[run_id] = result
        self.results.move_to_end(run_id)
        while len(self.results) > self.max_results:
            self.results.popitem(last=False)

    def _fail(self, run_id: str, attempt: int, error: BaseException | None = None) -> None:
        """``attempt`` (드라이버가 뜰 때의 재개 횟수) 의 running 기록을 failed 로 닫는다."""
        with self._handover:
            # 그 사이 같은 프로세스의 재개가 다시 가져갔다 — 기록은 그 시도의 것이다
            if self._attempts.get(run_id, 0) != attempt:
                return
            self._fail_record(run_id, error)

    def _fail_record(self, run_id: str, error: BaseException | None = None) -> None:
        record = self.store.get(run_id)
        if record is None or record.status != str(RunStatus.RUNNING):
            return
        failed = self.store.upsert(
            RunRecord(
                **{
                    **record.__dict__,
                    "status": str(RunStatus.FAILED),
                    # 이 프로세스가 소유자일 때만 쓴다 — 기록의 소유자를 그대로 실으면 임대를
                    # 가져간 새 소유자의 run 을 failed 로 덮고, 그 끝난 기록을 또 다른 재개가
                    # 가져간다 (#723)
                    "owner": self.submitter.manager.lease.owner,
                    "updated_at": _now(),
                }
            )
        )
        if not failed:
            # 정리 경로다 — 다른 소유자의 기록이면 그쪽 상태가 맞다
            log.warning(
                "run failure not recorded, owner changed",
                graph=record.graph,
                run_id=run_id,
                error_code=ErrorCode.GRAPH_006,
            )
            return
        # 재시작 뒤 조회가 읽는 실패 코드 (#1079) — 구조화되지 않은 예외는 최상위 변환과 같은 코드
        if isinstance(error, AaestroError):
            code, category, retryable = str(error.code), str(error.category), error.retryable
        else:
            code, category, retryable = ErrorCode.INTERNAL_001, ErrorCategory.INTERNAL, False
        try:
            self.store.record_failure(
                run_id,
                self.submitter.manager.lease.owner,
                record.lease_until,  # upsert 는 소유자의 만료를 그대로 둔다 — 같은 락에서 읽은 값
                code=str(code),
                category=str(category),
                retryable=retryable,
            )
        except AaestroError as store_err:
            # run 은 이미 failed 로 닫혔다 — 코드를 못 남겨도 원래 예외를 가리지 않는다
            log.warning(
                "run failure code not recorded",
                graph=record.graph,
                run_id=run_id,
                error_code=store_err.code,
            )

    def _drive(
        self,
        run_id: str,
        driver: Callable[[], Awaitable[RunResult]],
        attempt: int | None = None,
        *,
        let_go: Callable[[], None] | None = None,
    ) -> None:
        """mission 드라이버를 이 서비스 소유의 태스크로 띄운다 — 결과는 끝나는 순간 기록된다.

        done-callback 은 `gather` 보다 늦게 돌 수 있어 결과가 잠시 비어 보인다 —
        결과 기록을 코루틴 안에 두면 태스크 완료가 곧 기록 완료다. 드라이버는
        **팩토리**로 받는다: 태스크가 시작 전에 취소되면 미리 만든 코루틴은 한 번도
        await 되지 않은 채 버려진다. ``attempt`` 는 이 구동이 run 을 가져온 때의 재개 횟수다
        (`_fail`) — 호출자가 가져온 그 자리에서 잰 값을 넘긴다. 생략하면 지금 값이다 (테스트용).
        ``let_go`` 는 호출자가 가져온 임대를 놓는 동기 호출이다 — 태스크가 시작 전에 끊기면
        `close()` 가 스레드에서 부른다. 시작한 뒤의 임대는 submitter 가 놓는다.
        """
        taken = self._attempts.get(run_id, 0) if attempt is None else attempt

        async def run() -> RunResult:
            self._unstarted.pop(task, None)
            try:
                return await drive_and_notify()
            finally:
                # 종료 훅까지 끝난 뒤에 지운다 — 훅이 도는 동안 빠지면 `close()` 가 이 태스크를
                # 끊거나 기다리지 못한다. 같은 id 로 나중에 뜬 드라이버 (같은 프로세스의 겹친
                # 재개) 의 항목은 지우지 않는다 — 지우면 그것이 종료 · 취소 대상에서 빠진다
                if self.drivers.get(run_id) is asyncio.current_task():
                    del self.drivers[run_id]

        async def drive_and_notify() -> RunResult:
            try:
                result = await driver()
            except asyncio.CancelledError:
                # 종료가 끊은 run 은 submitter 가 failed 로 닫았다 — `close()` 는 드라이버를 기다린
                # 뒤에 checkpointer 를 닫으므로 아직 읽힌다
                await self._record_feedback(run_id, taken, interrupted=True)
                raise
            except Exception as err:  # noqa: BLE001 — 드라이버의 예외는 여기서 끝난다 (05 Fail Gracefully)
                # 제출 시점에 쓴 running 기록을 그대로 두면 영원히 "진행 중" 으로 보인다. 상태 충돌
                # (GRAPH_006 — 임대를 잃었거나 여기서 아직 도는 run) 은 그 기록이 이 드라이버의 것이
                # 아니라는 뜻이라 건드리지 않는다
                if not (isinstance(err, AaestroError) and err.code == ErrorCode.GRAPH_006):
                    try:
                        # 종료가 끊어도 기록이 끝날 때까지 기다린다 — 종료 뒤에 쓰지 않게
                        _, canceled = await outlast_thread(self._fail, run_id, taken, err)
                        if self._attempts.get(run_id, 0) == taken:  # 나중 시도의 결과는 남긴다
                            self.results.pop(run_id, None)  # 루프의 상태라 스레드 밖에서 지운다
                        if canceled:
                            await self._record_feedback(run_id, taken, interrupted=True)
                            raise asyncio.CancelledError from err
                    except Exception as fail_err:  # noqa: BLE001 — 기록 실패가 구동 실패를 가리지 않는다 (#813)
                        # 예외 문자열은 싣지 않는다 — 저장소 오류에 값이 섞일 수 있다
                        log.warning(
                            "run failure not recorded",
                            run_id=run_id,
                            error_code=(
                                fail_err.code if isinstance(fail_err, AaestroError) else None
                            ),
                            exception_type=type(fail_err).__name__,
                        )
                log.error("run driver failed", run_id=run_id, exc_info=err)
                canceled = await self._record_feedback(run_id, taken)
                await self._notify_ended(run_id)
                if canceled:
                    raise asyncio.CancelledError from err
                raise
            self._remember(run_id, result)
            canceled = await self._record_feedback(run_id, taken)
            await self._notify_ended(run_id)
            if canceled:
                raise asyncio.CancelledError
            return result

        previous = self.drivers.get(run_id)
        if previous is not None and not previous.done():
            # 같은 프로세스의 겹친 재개 — 덮어써도 앞선 드라이버의 소유는 놓지 않는다 (07 Async 5)
            self.superseded.add(previous)
            previous.add_done_callback(self.superseded.discard)
        task = self.drivers[run_id] = asyncio.create_task(run(), name=run_id)
        if let_go is not None:
            self._unstarted[task] = let_go


__all__ = ["RoutedClients", "RunService", "SteerableRuntime"]
