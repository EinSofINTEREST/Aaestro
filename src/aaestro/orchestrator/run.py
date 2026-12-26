"""Run execution — mission runs and the service iteration loop.

Run 실행. mission 은 END 도달로 종료하고, service 는 iteration 을 무한 반복한다.

Service 루프의 시간 의존 동작(idle backoff)은 주입된 sleep/clock 을 통해서만
수행한다 — 테스트가 실제 sleep 없이 결정적으로 검증할 수 있어야 하기 때문이다.
"""

from __future__ import annotations

import asyncio
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import structlog

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.identifiers import new_ulid
from aaestro.core.topology import GraphMode, GraphTopology
from aaestro.orchestrator.builder import (
    TASK_SCOPE_KEY,
    merging_state,
    task_scope,
    without_iteration_counts,
)
from aaestro.orchestrator.runstore import Gate, RunRecord, participation
from aaestro.orchestrator.telemetry import (
    STATUS_COMPLETED,
    STATUS_FAILED,
    OrchestratorTelemetry,
)

if TYPE_CHECKING:
    from aaestro.observability.metrics import Metrics
    from aaestro.orchestrator.compactor import StateCompactor
    from aaestro.orchestrator.runstore import RunStore

DEFAULT_MAX_CONCURRENT_RUNS = 10
DEFAULT_MAX_SERVICE_RUNS = 5
DEFAULT_RUN_LEASE_S = 30.0
"""service run 소유자의 임대 기간 (#662). 갱신은 이 1/3 마다 별도 태스크가 한다 — iteration ·
idle backoff 길이와 무관하다. 소유자가 죽으면 재개는 최대 이만큼 기다린다 (409)."""

log = structlog.get_logger(__name__)

_RUN_ID_KEY = "_run_id"
_TRACE_ID_KEY = "_trace_id"


class RunStatus(StrEnum):
    """Run 진행 상태.

    ``halted`` 는 service run 이 연속 실패 임계를 넘어 정지한 상태다 (``GRAPH_005``).
    """

    RUNNING = "running"
    DRAINING = "draining"
    COMPLETED = "completed"
    FAILED = "failed"
    HALTED = "halted"
    STOPPED = "stopped"
    WAITING_HUMAN = "waiting_human"
    """승인 게이트에서 사람의 결정을 기다린다 (#1000) — 끝나지 않았지만 슬롯 · 임대가 없다."""


@dataclass
class RunHandle:
    """A live run.

    실행 중인 run 의 핸들. drain 요청과 상태 조회 창구다.
    """

    run_id: str
    graph: str
    mode: GraphMode
    status: RunStatus = RunStatus.RUNNING
    iteration: int = 0
    failure_streak: int = 0
    skip_streak: int = 0
    """연속해 건너뛴 회차 수 (#998, ``RunRecord.skip_streak``) — 건너뛴 뒤의 대기 단계다."""
    state: dict[str, Any] = field(default_factory=dict)
    error: AaestroError | None = None
    lease_lost: bool = False
    """임대를 잃어 루프가 스스로 멈췄는가 — 그 뒤의 기록은 새 소유자의 것이다 (#662)."""
    lease_until: float = 0.0
    """이 프로세스가 저장소에 **실제로 쓴** 임대 만료 시각 — 갱신이 실패하는 동안의 정지 시각을
    여기서 잰다 (`hold_lease`). mission · service 가 같이 쓴다 (#723)."""
    epoch: int = 0
    """기록의 ``epoch`` — 노드 task_id 의 범위 (#743). 재개가 기록에서 읽는다."""
    nonce: str = field(default_factory=lambda: secrets.token_hex(16))
    """run 의 무작위 값 — 노드 task_id 의 범위 (#743). 새 run 은 여기서 정해 기록에 남기고, 재개는
    기록 (저장소가 없으면 이 프로세스의 앞선 핸들) 의 값을 쓴다."""
    origin_iteration: int = -1
    """service: 이번 (또는 다음) iteration 입력의 출처 iteration — ``RunRecord`` 와 같다 (#743)."""
    origin_attempt: int = 0
    """service: 같은 입력으로 다시 돈 횟수 (#743)."""
    submitted_by: str = "operator"
    """run 을 제출한 쪽 (#1080) — 저장소는 처음 기록에서만 받는다."""
    session_id: str = ""
    """이 run 을 낳은 대화 세션 (#1163) — ``submitted_by`` 와 같이 처음 기록에서만 받는다."""

    _drain: bool = field(default=False, init=False)
    _released: bool = field(default=False, init=False)
    """`RunManager.release` 가 한 번 정리했는가 — 상태로 가르면 루프가 스스로 끝낸 service run
    (halted · stopped) 의 게이지 · 임대가 남는다 (#764)."""

    def request_drain(self) -> None:
        """Ask the run to stop after the current iteration.

        진행 중 iteration 을 마친 뒤 정지하도록 요청합니다 (즉시 중단 아님).
        """
        self._drain = True
        if self.status is RunStatus.RUNNING:
            self.status = RunStatus.DRAINING

    @property
    def drain_requested(self) -> bool:
        """Drain 이 요청되었는지."""
        return self._drain


async def _no_sleep(_seconds: float) -> None:
    """기본 sleep — 테스트는 이 자리에 fake 를 주입한다."""
    await asyncio.sleep(_seconds)


def _new_owner() -> str:
    return f"owner-{uuid.uuid4().hex}"


@dataclass(frozen=True)
class RunLease:
    """Who drives service runs from this process, and for how long a silence means death.

    service run 소유권의 임대 (#662). run 저장소는 control plane 과 CLI 가 같이 쓰고 orchestrator
    인스턴스는 여럿일 수 있어, "이 프로세스가 모른다" 로는 죽은 run 과 다른 프로세스가 구동 중인
    run 을 가르지 못한다. 그래서 소유자가 기록의 임대 (``lease_until``) 를 계속 미루고, 임대가
    지난 ``running`` run 만 죽은 것으로 본다.

    두 실행이 겹치지 않는 것은 **시간 여유** 로 보장한다 — checkpoint 쓰기에는 소유자 확인
    (fencing) 이 없다. 소유자는 갱신이 실패하는 동안 자기가 저장소에 쓴 만료 시각에서 ``margin_s``
    (갱신 주기) 를 뺀 시각에 스스로 멈추고 진행 중 회차를 취소한다. 다른 프로세스는 만료 시각이
    지나야 가져간다. 그래서 전제는 **저장소를 공유하는 호스트들의 시계 차이 + 저장소 호출 지연
    (동기 호출이라 루프 전체를 막는다 — sqlite 잠금 대기는 최대 5초) + 이벤트 루프 정지 <
    margin_s** 이고, 그 밖에서는 같은 회차가 두 번 돌 수 있다. 늦게 멈춘 소유자는 막힌 동안
    checkpoint 도 쓰지 못하지만, 풀린 직후의 쓰기 하나는 막지 못한다.

    시각은 ``clock`` 의 epoch 초다. ``sleep`` 은 갱신 간격에만 쓴다 (idle backoff 의 sleep 과
    별개 — 테스트가 그것을 즉시 통과시켜도 갱신 루프가 돌지 않게).
    """

    owner: str = field(default_factory=_new_owner)
    duration_s: float = DEFAULT_RUN_LEASE_S
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    def until(self) -> float:
        """지금 잡거나 미루면 임대가 끝나는 시각."""
        return self.clock() + self.duration_s

    @property
    def margin_s(self) -> float:
        """갱신 주기이자 정지 여유 — 소유자는 만료 이만큼 전에 멈춘다."""
        return self.duration_s / 3


def run_refused(run_id: str, graph: str) -> AaestroError:
    """쓸 수 없는 run 기록 — 다른 소유자의 것이거나 새 제출이 만난 기존 기록 (#662)."""
    return AaestroError(
        category=ErrorCategory.GRAPH,
        code=ErrorCode.GRAPH_006,
        message="run record already exists for another owner or run",
        details={"run_id": run_id, "graph": graph},
    )


def approval_gate(topology: GraphTopology, asked: Any, now: float) -> Gate:
    """The gate a run parks on — 그래프의 ``interrupt`` 값으로 만든다 (#362).

    게이트 id 는 대기마다 새로 만든다 — 앞선 대기를 겨냥한 늦은 결정이 이 대기를 결정하지 못하게.
    mission (`RunSubmitter._park`) 과 service (`ServiceRunner`) 가 같이 쓴다.
    """
    node_id = str(asked["node_id"])
    node = next(n for n in topology.spec.nodes if n.id == node_id)
    timeout_s = node.approval_timeout_s
    return Gate(
        gate_id=uuid.uuid4().hex,
        node_id=node_id,
        kind=str(asked["kind"]),
        iteration=int(asked["iteration"]),
        requested_at=now,
        deadline=None if timeout_s is None else now + timeout_s,
        summary=asked["summary"],
        skips=node.skips_iteration,  # 토폴로지 검증이 mission 의 skip_iteration 을 막는다
    )


def _mark_lost(handle: RunHandle) -> None:
    if not handle.lease_lost:
        handle.lease_lost = True
        log.error(
            "run lease lost, stopping",
            graph=handle.graph,
            run_id=handle.run_id,
            iteration=handle.iteration,
            error_code=ErrorCode.GRAPH_006,
        )


async def hold_lease(
    store: RunStore, lease: RunLease, handle: RunHandle, on_lost: Callable[[], object]
) -> None:
    """Keep renewing a run's lease until cancelled; call ``on_lost`` once it is gone.

    곧바로 한 번, 그 뒤 ``margin_s`` 마다 (정지 시각이 더 가까우면 그때) 임대를 미룬다. 저장소가
    소유자가 아니라고 답하면 (남이 가져갔다), 또는 갱신하지 못한 채 ``handle.lease_until −
    margin_s`` 에 닿으면 (곧 남이 가져갈 수 있다) 잃은 것으로 보고 멈춘다. 시각은 갱신 호출이
    끝난 뒤 다시 잰다 — 저장소 호출이 동기라 그 지연 (sqlite 잠금 대기 등) 이 여유를 먹는다.
    정지 시각 직전에 시작한 호출이 늦으면 그만큼 늦게 멈추므로, 여유는 시계 차이 + 저장소 호출
    지연을 덮어야 한다. 재개 준비 (`resume_service`) 와 구동 (`leased`) 이 같이 쓴다.
    AaestroError 갱신 실패는 다음 주기에 다시 미루고, 루프 안의 그 밖의 예외는 원인을 모르므로
    잃은 것으로 보고 멈춘다 (fail-closed, #813). ``on_lost`` 자신의 예외는 그대로 올라간다.
    """
    while True:
        try:
            lost = await _renew_once(store, lease, handle)
        except Exception as err:  # noqa: BLE001 — 예상 밖 실패는 임대 상실로 본다 (fail-closed, #813)
            # 재시도하지 않는다 — 원인을 모르는 실패로 갱신이 멈춘 채 구동이 계속되지 않게 한다
            log.error(
                "run lease renewal failed unexpectedly, stopping",
                graph=handle.graph,
                run_id=handle.run_id,
                iteration=handle.iteration,
                exception_type=type(err).__name__,
                exc_info=err,
            )
            lost = True
        if lost:
            _mark_lost(handle)
            on_lost()
            return


async def _renew_once(store: RunStore, lease: RunLease, handle: RunHandle) -> bool:
    """임대를 한 번 미루고 다음 주기까지 잔다 — 잃었으면 자지 않고 True."""
    started = lease.clock()
    # 정지 시각을 이미 지났으면 갱신을 부르지 않는다 — 그 호출이 다시 늦어질 수 있다
    if handle.lease_until and started >= handle.lease_until - lease.margin_s:
        return True
    try:
        renewed: bool | None = store.renew(handle.run_id, lease.owner, started + lease.duration_s)
    except AaestroError as err:
        # 일시 장애일 수 있다 — 정지 시각 전까지는 다음 주기에 다시 미룬다
        log.warning(
            "run lease renewal failed",
            graph=handle.graph,
            run_id=handle.run_id,
            iteration=handle.iteration,
            error_code=err.code,
        )
        renewed = None
    if renewed:
        handle.lease_until = started + lease.duration_s
    # 저장소 호출은 동기라 그 지연이 여유를 먹는다 — 호출이 끝난 뒤의 시각으로 판정한다
    now = lease.clock()
    stop_at = handle.lease_until - lease.margin_s
    if renewed is False or now >= stop_at:
        return True
    await lease.sleep(min(lease.margin_s, stop_at - now))
    return False


async def leased[T](
    store: RunStore, lease: RunLease, handle: RunHandle, work: Callable[[], Awaitable[T]]
) -> T | None:
    """Run ``work`` while holding the run's lease; ``None`` means the lease was lost and it stopped.

    구동하는 동안 임대를 미룬다 (`hold_lease`). 임대를 잃으면 ``work`` 를 취소하고 None 을
    돌려준다 — mission 구동과 service 루프가 같이 쓴다 (#723). 바깥의 취소 (drain · 종료) 가
    겹치면 그대로 올린다. ``work`` 가 예외로 끝나면 저장소의 소유자를 확인해 임대를 잃었으면
    None, 아니면 그 예외를 그대로 올린다 (#872).
    """
    task = asyncio.current_task()
    if task is None:  # pragma: no cover - 이벤트 루프 밖에서는 부를 수 없다
        return await work()
    stopped_by_lease = False

    def stop() -> None:
        nonlocal stopped_by_lease
        stopped_by_lease = True
        task.cancel()

    holder = asyncio.create_task(
        hold_lease(store, lease, handle, stop), name=f"run-lease:{handle.run_id}"
    )
    try:
        return await work()
    except asyncio.CancelledError:
        # 임대 갱신이 건 취소만 삼킨다
        if not stopped_by_lease or task.cancelling() > 1:
            raise
        task.uncancel()
        return None
    except Exception as err:
        # holder 는 work 가 처음 양보할 때에야 돈다 — 실패를 올리기 전에 저장소에 묻는다 (#872)
        if not _lease_gone(store, lease, handle):
            raise
        _mark_lost(handle)
        log.warning(
            "run work failed after the lease was lost",
            graph=handle.graph,
            run_id=handle.run_id,
            iteration=handle.iteration,
            error_code=err.code if isinstance(err, AaestroError) else ErrorCode.INTERNAL_001,
            exc_info=err,
        )
        # work 가 임대 취소를 다른 예외로 바꿔 올렸다 — 그 취소만 거둔다. 바깥 취소가 겹쳤으면
        # 남겨 두어 stop_holder 가 취소를 올린다
        if stopped_by_lease and task.cancelling() == 1:
            task.uncancel()
        return None
    finally:
        await stop_holder(holder, handle)


def _lease_gone(store: RunStore, lease: RunLease, handle: RunHandle) -> bool:
    """임대를 이미 잃었는가 — 확인이 실패하면 잃지 않은 것으로 본다 (원래 실패를 가리지 않게)."""
    if handle.lease_lost:
        return True
    try:
        record = store.get(handle.run_id)
    except Exception as err:
        log.warning(
            "run lease check failed",
            graph=handle.graph,
            run_id=handle.run_id,
            iteration=handle.iteration,
            error_code=err.code if isinstance(err, AaestroError) else ErrorCode.INTERNAL_001,
            exc_info=err,
        )
        return False
    # 빈 owner 는 남이 가져간 것이 아니다 — `ServiceRunner._lost_to` 와 같은 규칙
    return record is None or record.owner not in ("", lease.owner)


async def stop_holder(holder: asyncio.Task[None], handle: RunHandle) -> None:
    """임대 갱신 태스크를 끝낸다 — 그것의 취소만 삼키고, 기다리는 사이 들어온 상위 취소는 올린다.

    holder 가 취소가 아닌 예외로 끝났으면 WARN 으로 남기고 넘어간다 — 정리 경로의 예외가
    구동의 결과나 구동 자신의 예외를 가리지 않게 (#755).
    """
    holder.cancel()
    try:
        await holder
    except asyncio.CancelledError:
        pass
    except Exception as err:
        log.warning(
            "run lease holder failed",
            graph=handle.graph,
            run_id=handle.run_id,
            iteration=handle.iteration,
            error_code=err.code if isinstance(err, AaestroError) else ErrorCode.INTERNAL_001,
            exc_info=err,
        )
    # 상위 취소는 기다리던 holder 를 취소하는 것으로 전달이 끝난다 — holder 가 그것을 삼키고
    # 정상 반환해도 사라지지 않게, 예외 여부와 무관하게 이 태스크의 취소 요청을 본다
    current = asyncio.current_task()
    if current is not None and current.cancelling():
        raise asyncio.CancelledError


@dataclass
class SlotReservation:
    """A run slot held before its run starts — 결정 대기의 재개가 결정을 쓰기 전에 잡는다 (#362).

    ``acquire`` 가 이 예약으로 핸들을 만들면 예약은 핸들로 넘어가고, 그 전에 실패 · 취소되면
    ``release`` 로 놓는다. 둘 다 한 번만 센다 — 늦은 ``release`` 는 아무것도 하지 않는다.
    """

    mode: GraphMode
    _held: dict[GraphMode, int]
    _done: bool = field(default=False, init=False)

    @property
    def held(self) -> bool:
        """아직 슬롯을 쥐고 있는가 (핸들로 넘어가지도 놓이지도 않았다)."""
        return not self._done

    def release(self) -> None:
        """예약한 슬롯을 놓는다 — 이미 넘어갔거나 놓였으면 아무것도 하지 않는다."""
        if self._done:
            return
        self._done = True
        self._held[self.mode] -= 1


class RunManager:
    """Tracks run slots for mission and service graphs.

    mission / service run 슬롯을 분리 관리한다. Service run 은 장기 점유하므로
    mission 과 같은 풀을 쓰면 상주 그래프가 전체 슬롯을 잠식한다.
    """

    def __init__(
        self,
        *,
        max_concurrent_runs: int = DEFAULT_MAX_CONCURRENT_RUNS,
        max_service_runs: int = DEFAULT_MAX_SERVICE_RUNS,
        metrics: Metrics | None = None,
        store: RunStore | None = None,
        lease: RunLease | None = None,
    ) -> None:
        self._max_mission = max_concurrent_runs
        self._max_service = max_service_runs
        self._runs: dict[str, RunHandle] = {}
        self._reserved: dict[GraphMode, int] = dict.fromkeys(GraphMode, 0)
        self._metrics = metrics
        self._store = store
        self.lease = lease or RunLease()
        """이 manager 가 run 을 구동할 때의 소유자 · 임대 (mission · service, #723)."""

    @property
    def store(self) -> RunStore | None:
        """이 manager 가 기록을 남기는 저장소 — 미주입 시 None."""
        return self._store

    def publish(self, handle: RunHandle, *, topology: GraphTopology | None = None) -> bool:
        """Make this run visible to other processes.

        run 을 프로세스 밖에서 볼 수 있게 기록합니다 — 저장소가 없으면
        무동작이라 기존 배선이 그대로 동작합니다. ``topology`` 를 주면 run 참여 스냅샷
        (run space · 노드 에이전트) 을 함께 남깁니다 — 저장소는 처음 기록에서만 받습니다.

        Returns:
            False when the store refused it — the record belongs to another owner.
        """
        if self._store is None:
            return True
        if handle.lease_lost:
            return False  # 반납 기록도 쓰지 않는다 — `ServiceRunner._publish` 와 같다
        return self._store.upsert(self._record_of(handle, topology))

    def _record_of(self, handle: RunHandle, topology: GraphTopology | None) -> RunRecord:
        """핸들의 저장소 기록 — 이 manager 의 소유 · 임대를 싣는다."""
        if not handle.lease_until:
            handle.lease_until = self.lease.until()
        return RunRecord(
            run_id=handle.run_id,
            graph=handle.graph,
            mode=str(handle.mode),
            status=str(handle.status),
            iteration=handle.iteration,
            failure_streak=handle.failure_streak,
            skip_streak=handle.skip_streak,
            drain=handle.drain_requested,
            owner=self.lease.owner,
            lease_until=handle.lease_until,
            epoch=handle.epoch,
            origin_iteration=handle.origin_iteration,
            origin_attempt=handle.origin_attempt,
            nonce=handle.nonce,
            submitted_by=handle.submitted_by,
            session_id=handle.session_id,
            **(participation(topology) if topology is not None else {}),
        )

    def claim(self, run_id: str) -> float | None:
        """Take over a service run whose owner's lease expired.

        소유자의 임대가 만료된 ``running`` run 을 이 manager 의 소유로 가져옵니다 — 저장소의
        조건부 갱신이라 다른 프로세스와 동시에 시도해도 하나만 이깁니다 (#662). 저장소가 없으면
        다른 소유자를 알 길이 없으므로 가져오지 않습니다.

        Returns:
            The lease expiry written to the store, or None when the run was not taken.
        """
        if self._store is None:
            return None
        until = self.lease.until()
        taken = self._store.claim(run_id, self.lease.owner, until, now=self.lease.clock())
        return until if taken else None

    def let_go(self, run_id: str, lease_until: float) -> None:
        """가져온 run 의 임대를 놓는다 — 재개가 실패하면 다음 재개가 임대 기간을 기다리지 않게.

        ``lease_until`` 은 이 시도가 마지막으로 쓴 만료다 — 같은 프로세스의 나중 시도가 다시 가져간
        임대는 놓지 않는다 (`RunStore.release`)."""
        if self._store is not None:
            self._store.release(run_id, self.lease.owner, lease_until)

    @property
    def runs(self) -> dict[str, RunHandle]:
        """추적 중인 run 목록 (run_id → handle)."""
        return dict(self._runs)

    def use_metrics(self, metrics: Metrics) -> None:
        """Attach a metric registry after construction.

        생성 뒤에 registry 를 물립니다 — 조립하는 쪽(``RunSubmitter``)이
        registry 를 알고, 기본 manager 는 그것을 모른 채 만들어지기 때문입니다.
        이미 물려 있으면 바꾸지 않습니다 (호출자 의도 존중).
        """
        if self._metrics is None:
            self._metrics = metrics

    def active(self, mode: GraphMode) -> int:
        """해당 모드로 진행 중인 run 수 — 아직 run 이 되지 않은 슬롯 예약도 센다."""
        live = sum(1 for run in self._runs.values() if run.mode is mode and self._is_live(run))
        return live + self._reserved[mode]

    def reserve(self, topology: GraphTopology) -> SlotReservation:
        """Hold a run slot before the run starts (#362).

        결정 대기의 재개가 결정을 기록하기 **전에** 슬롯을 잡는다 — 확인만 하면 결정을 쓴 뒤 재개가
        슬롯을 잡기 전에 다른 결정 · 제출이 가져가 기록된 결정이 실패로 끝난다. 호출자는 예약을
        ``acquire`` 에 넘기거나 ``release`` 한다.

        Raises:
            AaestroError: GRAPH/``GRAPH_001`` if the slot ceiling is reached.
        """
        self._check_slot(topology, reserved=0)
        self._reserved[topology.mode] += 1
        return SlotReservation(mode=topology.mode, _held=self._reserved)

    def _check_slot(self, topology: GraphTopology, *, reserved: int) -> None:
        """슬롯 상한 — ``reserved`` 는 이 호출자 자신이 쥔 예약 수 (자기 몫은 세지 않는다)."""
        mode = topology.mode
        limit = self._max_service if mode is GraphMode.SERVICE else self._max_mission
        if self.active(mode) - reserved >= limit:
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_001,
                message=f"{mode} run slots exhausted",
                retryable=True,
                details={"graph": topology.name, "mode": str(mode), "limit": limit},
            )

    @staticmethod
    def _is_live(run: RunHandle) -> bool:
        """슬롯을 쥐고 있는 run — 진행 중이거나 drain 중."""
        return run.status in (RunStatus.RUNNING, RunStatus.DRAINING)

    def acquire(
        self,
        topology: GraphTopology,
        *,
        run_id: str | None = None,
        resuming: bool = False,
        announced: bool = False,
        lease_until: float = 0.0,
        iteration: int = 0,
        origin: tuple[int, int] | None = None,
        reservation: SlotReservation | None = None,
        failure_streak: int = 0,
        skip_streak: int = 0,
        submitted_by: str = "operator",
        session_id: str = "",
    ) -> RunHandle:
        """Reserve a run slot for a graph.

        그래프의 run 슬롯을 확보합니다.

        Args:
            topology: The graph to run.
            run_id: Optional run id; generated when omitted.
            resuming: 끝난 run 을 같은 id 로 다시 잡는다 — 재개 전용. 새 제출이 끝난 run 의
                id 를 재사용하면 옛 checkpoint 위에 새 실행이 얹히므로 제출에는 열지 않는다.
                기록의 임대를 먼저 이 manager 의 소유로 가져와야 한다 (mission ``reopen`` ·
                service ``claim``) — 남의 기록이면 갱신이 거절돼 ``GRAPH_006`` 이다.
            announced: 호출자가 이 run 의 기록을 원자적 생성 (``RunStore.create``) 으로 먼저
                만들어 둔 제출 — control plane 의 mission 제출. 그 기록을 자기 것으로 보고 갱신한다.
            lease_until: 이미 저장소에 쓴 임대 만료 (``claim``) — 재개 전용. 없으면 기록이 쓴다.
            iteration: 이어갈 회차 — 첫 기록부터 이 값이어야 한다. 0 으로 먼저 쓰면 첫 회차가
                끝나기 전에 죽은 재개의 기록이 회차 0 을 가리켜, 다음 재개가 이어갈 thread 를
                찾지 못한다 (#662).
            origin: service 첫 iteration 의 (입력 출처, 시도) — 임대 만료로 가져간 재개가 기록의
                값을 넘긴다 (#743). 없으면 새 입력 ``(iteration - 1, 0)`` 이다.
            reservation: 미리 잡은 슬롯 (``reserve``) — 성공하면 핸들로 넘어가고, 실패하면 호출자의
                것으로 남는다.
            failure_streak: 이어받는 service iteration 연속 실패 수 — 임대 만료로 가져간 재개와
                승인 결정 뒤 재개 (#1003 · #1045) 가 기록의 값을 넘긴다.
            skip_streak: 이어받는 연속 건너뛰기 수 (#998) — 이어가기 · 재개가 기록의 값을 넘긴다.
            submitted_by: run 을 제출한 쪽 (``operator`` | ``channel``, #1080) — 새 기록에만 남는다.
            session_id: run 을 낳은 대화 세션 (#1163) — 새 기록에만 남는다. 빈 값은 세션 없음.

        Returns:
            The run handle.

        Raises:
            AaestroError: GRAPH/``GRAPH_001`` if the slot ceiling is reached.
            AaestroError: GRAPH/``GRAPH_006`` if the id is in use or already has a run record.
        """
        mode = topology.mode
        held = reservation is not None and reservation.held
        self._check_slot(topology, reserved=1 if held else 0)

        resolved_id = run_id or new_ulid()
        existing = self._runs.get(resolved_id)
        if existing is not None and not (resuming and not self._is_live(existing)):
            # 덮어쓰면 앞선 run 의 추적이 사라지고 슬롯 회계가 어긋난다 — 형식이 아니라
            # 상태 충돌이라 저장소 기록을 만났을 때와 같은 GRAPH_006 이다 (#663)
            raise run_refused(resolved_id, topology.name)

        handle = RunHandle(
            run_id=resolved_id,
            graph=topology.name,
            mode=mode,
            lease_until=lease_until,
            iteration=iteration,
            failure_streak=failure_streak,
            skip_streak=skip_streak,
            submitted_by=submitted_by,
            session_id=session_id,
        )
        handle.origin_iteration, handle.origin_attempt = origin or (iteration - 1, 0)
        if resuming and existing is not None and self._store is None:
            # 저장소가 없으면 이 프로세스의 앞선 핸들이 run 의 기록이다 — 같은 nonce 로 잇고,
            # 끝난 run 을 다시 여는 것이므로 reopen 처럼 epoch 를 올린다 (#743)
            handle.nonce, handle.epoch = existing.nonce, existing.epoch + 1
        if resuming or announced or self._store is None:
            written = self.publish(handle, topology=topology)
        else:
            # 새 제출이 이미 있는 기록을 만나면 (끝난 run 포함, 두 모드 공통) 넘겨받지 않는다 —
            # checkpoint thread · 압축 원문 key 가 겹친다. 확인과 기록이 한 연산이라 다른
            # 프로세스 (다른 control plane · CLI) 의 같은 id 제출과 경합해도 하나만 이긴다 (#711)
            written = self._store.create(self._record_of(handle, topology))
        if not written:
            # 202 를 내고 첫 갱신에서야 임대를 잃은 것으로 드러나지 않게 지금 거절한다
            raise run_refused(resolved_id, topology.name)
        if (resuming or announced) and self._store is not None:
            # 이어받는 기록의 nonce · epoch 로 task_id 를 잇는다 — 죽은 소유자가 보낸 id 와 같아야
            # 합류한다. 옛 기록 (빈 nonce) 은 방금 갱신이 이 핸들의 값으로 채웠다 (#743)
            record = self._store.get(resolved_id)
            if record is not None:
                handle.nonce, handle.epoch = record.nonce or handle.nonce, record.epoch
        if existing is not None:
            # 반납되지 않은 채 덮이는 끝난 핸들 — 그 done callback 은 이제 새 핸들을 보고 물러나므로
            # 여기서 게이지를 내린다. 임대 · 기록은 이미 새 핸들의 것이라 건드리지 않는다 (#764)
            self._settle(existing)
        if reservation is not None:
            # 예약이 핸들로 넘어간다 — 같은 슬롯을 두 번 세지 않게
            reservation.release()
        self._runs[handle.run_id] = handle
        telemetry = self._telemetry(handle)
        if telemetry is not None:
            telemetry.run_started()
        return handle

    def get(self, run_id: str) -> RunHandle:
        """Look up a run by id.

        run_id 로 run 을 조회합니다.

        Raises:
            AaestroError: NOT_FOUND/``VAL_001`` if the run is unknown.
        """
        run = self._runs.get(run_id)
        if run is not None and run.status in (RunStatus.WAITING_HUMAN, RunStatus.STOPPED):
            run = self._closed_record(run) or run
        run = run or self._restore(run_id)
        if run is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                # 조회한 id 는 호출자 문자열일 수 있다 — 값을 싣지 않는다 (02 API Rules 3)
                message="unknown run",
            )
        return run

    def _closed_record(self, run: RunHandle) -> RunHandle | None:
        """결정 대기 · 게이트가 닫혀 멈춘 핸들의 run 에 대한 기록 핸들 — 없으면 None (#1052).

        대기 중에는 임대 · 슬롯을 쥐지 않아 다른 control plane 이 게이트를 닫거나 이어가 끝내도
        로컬 핸들은 모른다. 끝 상태의 필드는 기록이 정본이라 핸들을 고치지 않고
        기록 핸들을 돌려준다.
        여전히 대기 · 진행 중이면 None. 저장소를 어떤 이유로든 읽지 못하면 None — 조회를 실패시키지
        않는다 (취소는 삼키지 않는다).
        """
        try:
            recorded = self._restore(run.run_id)
        except Exception as err:  # noqa: BLE001 — 조회는 로컬 값으로 물러난다
            log.warning(
                "run record unreadable, keeping local state",
                run_id=run.run_id,
                error_code=err.code if isinstance(err, AaestroError) else None,
                exception_type=type(err).__name__,
            )
            return None
        if run.status is RunStatus.WAITING_HUMAN and (
            recorded is not None
            and (recorded.status is RunStatus.WAITING_HUMAN or self._is_live(recorded))
        ):
            return None
        # 닫혀 ``stopped`` 로 맞춰 둔 핸들은 다른 프로세스의 재개를 모른다 — 기록이 정본이다. 다만
        # 기록도 ``stopped`` 면 바뀐 것이 없다: 로컬 핸들이 최종 state 를 쥐고 있으므로 (기록 핸들은
        # state 를 싣지 않는다) 그대로 돌려준다. 기록이 없으면 None
        if run.status is RunStatus.STOPPED and recorded and recorded.status is RunStatus.STOPPED:
            return None
        return recorded

    def recorded(self, run_id: str) -> RunHandle | None:
        """저장소 기록으로 만든 핸들 — 이 프로세스의 핸들을 보지 않는다 (없으면 None)."""
        return self._restore(run_id)

    def _restore(self, run_id: str) -> RunHandle | None:
        """Rebuild a handle for a run this process did not start.

        이 프로세스가 시작하지 않은 run 의 핸들을 기록에서 복원합니다 —
        `RunStore` 의 존재 이유가 "다른 프로세스가 닿는 것" 인데, 읽는 쪽이
        없으면 재시작을 넘는 재개가 성립하지 않습니다 (#186).

        복원한 핸들은 **`_runs` 에 넣지 않습니다**: `active` 가 그것을 세면
        죽은 프로세스의 run 이 동시 실행 상한을 잠식합니다.

        Returns:
            The rebuilt handle, or None when no record exists.
        """
        if self._store is None:
            return None
        record = self._store.get(run_id)
        if record is None:
            return None

        handle = RunHandle(
            run_id=record.run_id,
            graph=record.graph,
            mode=GraphMode(record.mode),
            status=RunStatus(record.status),
            iteration=record.iteration,
            failure_streak=record.failure_streak,
            skip_streak=record.skip_streak,
            epoch=record.epoch,
            origin_iteration=record.origin_iteration,
            origin_attempt=record.origin_attempt,
            nonce=record.nonce or secrets.token_hex(16),
            submitted_by=record.submitted_by,
            session_id=record.session_id,
        )
        if record.drain:
            handle.request_drain()
        return handle

    def release(self, run_id: str, status: RunStatus) -> None:
        """Mark a run finished, freeing its slot.

        run 을 종료 상태로 표시해 슬롯을 반납합니다. 한 핸들에 한 번만 정리합니다 — 게이지 감소와
        ``aaestro_runs_total`` 집계는 기록 · 임대 정리가 실패해도 정확히 한 번 일어납니다.
        """
        run = self._runs.get(run_id)
        # 이미 반납한 run 을 다시 반납하면 active 게이지가 음수로 흘러간다
        if run is None or run._released:
            return
        # 루프가 스스로 끝낸 service run (halted · stopped) 은 그 상태를 그대로 둔다 (#764)
        if self._is_live(run):
            run.status = status
        if self._is_live(run):
            # 호출자가 종료가 아닌 상태를 넘겼다 — 그대로 두면 슬롯이 새고 `status` 라벨에
            # 05 가 허용하지 않는 값이 찍힌다. 끝을 알 수 없으므로 실패로 센다
            run.status = RunStatus.FAILED
        try:
            self._close_record(run)
        finally:
            self._settle(run)

    def suspend(self, run_id: str) -> None:
        """Free the slot of a run that waits for a human decision.

        결정 대기로 들어간 run 의 슬롯을 돌려줍니다 (#1000). 기록 · 임대는 저장소의 ``park`` 가 이미
        바꿨으므로 쓰지 않습니다. active 게이지는 내리지만 ``aaestro_runs_total`` 은 세지 않습니다 —
        끝난 run 이 아닙니다. 핸들마다 한 번이고, 결정 뒤 재개는 새 핸들로 슬롯을 다시 잡습니다.
        """
        run = self._runs.get(run_id)
        if run is None or run._released:
            return
        run.status = RunStatus.WAITING_HUMAN
        run._released = True
        if self._metrics is not None:
            self._metrics.gauge("aaestro_runs_active").labels(
                graph=run.graph, mode=run.mode.value
            ).dec()

    def _close_record(self, run: RunHandle) -> None:
        """끝난 run 의 기록을 남기고 임대를 놓는다 — 실패는 ERROR · WARN 으로 남기고 삼키지 않는다.

        반납은 run 이 이미 끝난 뒤의 정리라 결과를 바꾸지 않는다: 기록을 남기지 못하면 기록은
        ``running`` 으로 남고 임대가 만료되면 재개가 가져간다 (01 Mode Rules 2).
        """
        try:
            # 거절은 임대를 잃은 뒤의 반납뿐이다 — 기록은 새 소유자의 것이라 쓰지 않는 것이 맞다
            if not self.publish(run):
                return
        except AaestroError as err:
            log.error(
                "finished run not recorded",
                graph=run.graph,
                run_id=run.run_id,
                status=run.status.value,
                error_code=err.code,
                exc_info=err,
            )
            return
        # 끝난 run 의 임대를 놓는다 — 소유자일 때만이라 새 소유자의 임대는 건드리지 않는다.
        # 놓지 못해도 끝난 run 이다: 재개는 끝난 run 의 임대를 보지 않고, 임대는 만료로 풀린다
        try:
            self.let_go(run.run_id, run.lease_until)
        except AaestroError as err:
            log.warning(
                "finished run lease not released",
                graph=run.graph,
                run_id=run.run_id,
                error_code=err.code,
            )

    def _settle(self, run: RunHandle) -> None:
        """핸들의 게이지를 내리고 결과를 센다 — 핸들마다 한 번."""
        if run._released:
            return
        run._released = True
        telemetry = self._telemetry(run)
        if telemetry is not None:
            telemetry.run_finished(status=run.status.value)

    def _telemetry(self, handle: RunHandle) -> OrchestratorTelemetry | None:
        """이 run 의 계측기 — graph/mode 라벨이 run 마다 다르므로 그때 만든다."""
        if self._metrics is None:
            return None
        return OrchestratorTelemetry(self._metrics, graph=handle.graph, mode=handle.mode)


RESUMED_SUFFIX = ":resumed"
"""재개한 service run 의 id 접미사 — 재개할 때마다 하나씩 붙는다."""


def iteration_thread(run_id: str, iteration: int) -> str:
    """service run 한 iteration 의 checkpoint thread — iteration 마다 새 thread 를 연다."""
    return f"{run_id}:{iteration}"


def run_generations(run_id: str) -> list[str]:
    """재개로 이어진 run id 들 — 최근 것부터. ``x:resumed:resumed`` → 자신, ``x:resumed``, ``x``."""
    generations = [run_id]
    while generations[-1].endswith(RESUMED_SUFFIX):
        generations.append(generations[-1].removesuffix(RESUMED_SUFFIX))
    return generations


class ServiceRunner:
    """Drives a service graph's perpetual iteration loop.

    상주 그래프의 iteration 루프를 구동한다. Iteration 마다 checkpoint 가 남으므로
    프로세스가 재시작되어도 다음 iteration 부터 이어서 진행할 수 있다.
    """

    def __init__(
        self,
        topology: GraphTopology,
        graph: Any,
        *,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        metrics: Metrics | None = None,
        store: RunStore | None = None,
        compactor: StateCompactor | None = None,
        lease: RunLease | None = None,
    ) -> None:
        if topology.mode is not GraphMode.SERVICE:
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_001,
                message="ServiceRunner requires a service-mode graph",
                details={"graph": topology.name, "mode": str(topology.mode)},
            )
        if topology.spec.service is None:  # pragma: no cover - 스키마가 이미 강제
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_001,
                message="service graph is missing its idle policy",
                details={"graph": topology.name},
            )

        self._topology = topology
        self._service = topology.spec.service
        self._graph = graph
        self._sleep = sleep or _no_sleep
        self._store = store
        # 저장소가 없으면 다른 프로세스가 볼 기록도 없다 — 임대를 들 곳이 없다
        self._lease = lease if store is not None else None
        # 선언이 없는 그래프는 None 이다 — 그 그래프의 루프는 압축 경로에 들어가지 않는다
        self._compactor = compactor
        self.delays: list[float] = []
        # 승인 게이트의 interrupt 값 — 그 iteration 이 결정을 기다린다 (#1003)
        self.parked_on: Any = None
        self._telemetry = (
            None
            if metrics is None
            else OrchestratorTelemetry(metrics, graph=topology.name, mode=topology.mode)
        )

    def _drain_wanted(self, handle: RunHandle) -> bool:
        """이번 iteration 을 더 돌지 — 다른 프로세스의 요청도 함께 본다.

        저장소를 읽지 않으면 프로세스 밖에서 남긴 drain 요청이 영원히
        전달되지 않는다 (#102).
        """
        if self._store is not None and not handle.drain_requested:
            try:
                record = self._store.get(handle.run_id)
            except AaestroError as err:
                # 다음 경계에서 다시 읽는다 — 장애가 이어지면 시작 전 기록이 실패로 센다
                log.warning(
                    "service run drain check failed",
                    graph=handle.graph,
                    run_id=handle.run_id,
                    iteration=handle.iteration,
                    error_code=err.code,
                )
                return handle.lease_lost
            if record is not None and record.drain:
                handle.request_drain()
            if self._lost_to(record):
                # 다음 iteration 을 열지 않는다 — 같은 회차를 새 소유자와 두 벌 돌게 된다
                _mark_lost(handle)
        return handle.drain_requested or handle.lease_lost

    def _lost_to(self, record: RunRecord | None) -> bool:
        """기록의 소유자가 이제 다른 프로세스인가."""
        return (
            self._lease is not None
            and record is not None
            and record.owner not in ("", self._lease.owner)
        )

    def _publish(self, handle: RunHandle) -> bool:
        """iteration 진행을 프로세스 밖에서 볼 수 있게 남긴다 — 임대를 잃었으면 False."""
        if self._store is None:
            return True
        if handle.lease_lost:
            # 임대를 잃은 뒤의 기록 (정지 · 진행) 은 쓰지 않는다 — 기록은 running 으로 남아
            # 다음 소유자가 가져가고, 이미 가져갔다면 그쪽의 것이다
            return False
        return self._write(handle)

    def _write(self, handle: RunHandle) -> bool:
        """기록을 쓴다 — 저장소가 소유자를 대조하므로 남의 기록이면 거절되고 False."""
        assert self._store is not None  # noqa: S101 — 호출자가 확인했다
        written = self._store.upsert(
            RunRecord(
                run_id=handle.run_id,
                graph=handle.graph,
                mode=str(handle.mode),
                status=str(handle.status),
                iteration=handle.iteration,
                failure_streak=handle.failure_streak,
                skip_streak=handle.skip_streak,
                drain=handle.drain_requested,
                owner=self._lease.owner if self._lease is not None else "",
                origin_iteration=handle.origin_iteration,
                origin_attempt=handle.origin_attempt,
                nonce=handle.nonce,
            )
        )
        if not written:
            # 저장소가 거절했다 — 기록의 소유자가 바뀌었다. 다음 경계에서 루프를 멈춘다
            _mark_lost(handle)
        return written

    def _publish_or_log(self, handle: RunHandle) -> None:
        """루프가 진행 · 끝을 남기는 자리 — 저장소 오류로 루프를 끝내지 않는다 (#781).

        진행 기록이 실패하면 다음 iteration 직전의 기록이 다시 쓰고, 그것도 실패하면 iteration
        실패로 센다. 끝 (halted · stopped) 을 남기지 못하면 기록은 running 으로 남아 임대가
        만료된 뒤 재개된다 — 정지 사유는 핸들 (``handle.error``) 과 ERROR 로그에 남는다.
        """
        try:
            self._publish(handle)
        except AaestroError as err:
            live = handle.status in (RunStatus.RUNNING, RunStatus.DRAINING)
            (log.warning if live else log.error)(
                "service run record not written",
                graph=handle.graph,
                run_id=handle.run_id,
                iteration=handle.iteration,
                status=str(handle.status),
                error_code=err.code,
            )

    def _next_attempt(self, handle: RunHandle, origin: tuple[int, int]) -> tuple[int, int]:
        """실패 뒤 같은 입력의 다음 시도 — 실패를 겪은 그 자리에서 기록까지 한다 (#743).

        시도를 올리지 않으면 재시도가 옛 실패 결과 (완료 캐시) 에 합류한다. 다음 iteration 직전까지
        기록을 미루면 그 사이 임대를 잃은 경우 기록에 실패한 시도가 남아, 재개가 같은 id 로 캐시된
        실패를 받는다. 실패와 임대 상실이 겹쳐도 (갱신 태스크가 정지 시각에 닿았다) 기록이 아직
        이 소유자의 것이면 쓴다 (#781). 여기서 기록하지 못해도 (저장소 장애) 다음 iteration 직전의
        기록이 다시 시도하고, 그것도 실패하면 iteration 을 시작하지 않는다.
        """
        handle.origin_iteration, handle.origin_attempt = origin[0], origin[1] + 1
        try:
            lost = handle.lease_lost
            if self._store is not None and (not lost or handle.status is RunStatus.RUNNING):
                # 임대를 잃었어도 쓴다 — 저장소가 소유자를 대조하므로 새 소유자가 가져간 뒤면
                # 거절되고, 그 전이면 새 소유자가 이 시도를 건너뛴다 (#781). 잃은 뒤의 draining 은
                # 쓰지 않는다: claim 은 running 만 가져간다
                self._write(handle)
        except AaestroError as err:
            log.warning(
                "service retry origin not recorded",
                graph=handle.graph,
                run_id=handle.run_id,
                iteration=handle.iteration,
                error_code=err.code,
            )
        return handle.origin_iteration, handle.origin_attempt

    def _record_iteration(self, status: str) -> None:
        """iteration 결과를 메트릭에 남긴다 — 메트릭 미주입 시 무동작."""
        if self._telemetry is not None:
            # 생성 때가 아니라 첫 기록 때 — 시작 직후의 0 시계열은 ServiceRunStalled 를 오탐시킨다
            self._telemetry.expose_halted()
            self._telemetry.iteration_finished(status=status)

    async def run(
        self,
        handle: RunHandle,
        initial_state: dict[str, Any],
        *,
        max_iterations: int | None = None,
        is_idle: Callable[[dict[str, Any]], bool] | None = None,
        pending_boundary: int | None = None,
        from_checkpoint: bool = False,
        command: Any = None,
        skipped: bool = False,
    ) -> RunHandle:
        """Run the service loop until drained, halted, parked, or bounded.

        Service 루프를 실행합니다. 정지 조건은 drain 요청, 연속 실패 임계 초과
        (``GRAPH_005``), 또는 테스트용 ``max_iterations`` 입니다.

        Args:
            handle: The run handle to advance.
            initial_state: State the first iteration starts from.
            max_iterations: Optional bound so tests can end the loop.
            is_idle: Predicate deciding whether an iteration found no work.
            pending_boundary: The iteration whose finished state ``initial_state`` is,
                when its compaction has not been carried forward yet — 재개가 끝난
                iteration 의 checkpoint 에서 이어갈 때 같은 경계를 다시 지나게 한다.
            from_checkpoint: The first iteration continues the checkpoint already in its
                thread, without input — fork 전용 (#365). ``initial_state`` 는 그 iteration 이
                실패하면 재시도할 입력이다.
            command: 첫 iteration 에 넘길 승인 결정 (``Command(resume=...)``) — 대기한 iteration 의
                thread 를 게이트 노드부터 잇는다 (#1003). ``initial_state`` 는 그 iteration 이
                실패하면 재시도할 입력이다.
            skipped: 앞 회차를 승인 게이트의 반려 · 만료로 건너뛰었다 (#998) — 첫 회차 전에
                ``idle.delay_for(skip_streak - 1)`` 만큼 쉰다. 그 뒤 작업을 찾은 회차는 평소처럼
                backoff 를 되돌린다.

        Returns:
            The same handle, with terminal status recorded — 승인 게이트에서 멈췄으면
            ``waiting_human`` 이다 (기록 · 임대는 저장소의 ``park`` 가 바꿨다).
        """

        def work() -> Awaitable[RunHandle]:
            return self._loop(
                handle,
                initial_state,
                max_iterations,
                is_idle,
                pending_boundary,
                from_checkpoint,
                command,
                skipped,
            )

        if self._lease is None or self._store is None:
            await work()
        else:
            await leased(self._store, self._lease, handle, work)
        if self.parked_on is not None and not handle.lease_lost:
            # 임대를 놓은 뒤에 park 한다 — 갱신 태스크가 park 뒤의 기록을 다시 미루지 않게
            self._park(handle)
        return handle

    def _park(self, handle: RunHandle) -> None:
        """승인 게이트에서 멈춘 iteration — run 을 결정 대기로 둔다 (#1003, mission 은 ``_drive``).

        같은 iteration 이 결정 뒤 이어지므로 회차 · 실패 연속 · 메트릭 · idle 을 건드리지 않는다.
        """
        if self._store is None or self._lease is None:
            # 시작 관문 (`_reject_volatile_approval`) 이 저장소 없는 게이트 그래프를 막는다
            raise AaestroError(
                category=ErrorCategory.INTERNAL,
                code=ErrorCode.INTERNAL_001,
                message="approval gate reached without a run store",
                details={"graph": handle.graph},
            )
        gate = approval_gate(self._topology, self.parked_on, self._lease.clock())
        try:
            if handle.drain_requested:
                # 이 프로세스에서만 든 drain (`drain_service`) 도 park 가 보게 기록에 올린다
                self._store.request_drain(handle.run_id)
            parked = self._store.park(handle.run_id, self._lease.owner, gate)
        except AaestroError as err:
            self._let_go_unparked(handle, err)
            return
        if parked is None:
            # 기록이 이제 남의 것이다 — 결정 대기로 두지 못한다
            _mark_lost(handle)
            handle.status = RunStatus.STOPPED
            return
        if parked != RunStatus.WAITING_HUMAN:
            # drain 요청이 먼저 있었다 — park 가 게이트를 drained 로 닫고 run 을 끝냈다
            handle.status = RunStatus.STOPPED
            log.info(
                "approval decision recorded",
                graph=handle.graph,
                run_id=handle.run_id,
                iteration=handle.iteration,
                node_id=gate.node_id,
                gate_id=gate.gate_id,
                verdict="drained",
                decided_by="operator",
                patched_fields=[],
            )
            if self._telemetry is not None:
                self._telemetry.approval_decided(verdict="drained")
            return
        handle.status = RunStatus.WAITING_HUMAN
        log.info(
            "run waiting for approval",
            graph=handle.graph,
            run_id=handle.run_id,
            iteration=handle.iteration,
            node_id=gate.node_id,
            gate_id=gate.gate_id,
        )

    def _let_go_unparked(self, handle: RunHandle, err: AaestroError) -> None:
        """대기를 기록하지 못한 run — 기록을 ``running`` 으로 두고 임대만 놓는다.

        ``failed`` 로 끝내면 decide · 재개 어느 쪽도 그 게이트에 닿지 못한다. 임대를 놓은
        ``running`` 기록은 재개가 가져가 게이트에서 멈춘 회차를 이어 같은 게이트를 다시 묻는다.
        """
        log.error(
            "approval gate not recorded, run left for resume",
            graph=handle.graph,
            run_id=handle.run_id,
            iteration=handle.iteration,
            error_code=err.code,
            exc_info=err,
        )
        assert self._store is not None and self._lease is not None  # noqa: S101 — `_park` 가 확인했다
        try:
            self._store.release(handle.run_id, self._lease.owner, handle.lease_until)
        except AaestroError as release_err:
            # 놓지 못해도 임대가 만료되면 같은 길로 되살아난다
            log.warning(
                "unparked run lease not released",
                graph=handle.graph,
                run_id=handle.run_id,
                error_code=release_err.code,
            )
        # 이 프로세스는 더 쥐지 않는다 — 반납이 기록을 끝난 상태로 덮지 않고, 재개가 기록을 읽는다
        handle.lease_lost = True

    async def _loop(
        self,
        handle: RunHandle,
        initial_state: dict[str, Any],
        max_iterations: int | None,
        is_idle: Callable[[dict[str, Any]], bool] | None,
        pending_boundary: int | None,
        from_checkpoint: bool = False,
        command: Any = None,
        skipped: bool = False,
    ) -> RunHandle:
        """`run` 의 iteration 루프 — 임대 갱신과 분리해 그 취소를 한 곳에서 가른다."""
        # 첫 입력도 회차 출력 · 재개와 같은 함수로 거른다 — 카운트가 실린 입력이 첫 회차와
        # 그 재시도마다 들어가면 재개와 다른 입력이 된다 (#782)
        state = without_iteration_counts(initial_state)
        state.setdefault(_RUN_ID_KEY, handle.run_id)
        state.setdefault(_TRACE_ID_KEY, handle.run_id)
        idle_streak = 0
        # 방금 끝난 iteration 의 인덱스 — 그 state 로 다음 입력을 만들 때가 압축의 경계다.
        # 실패한 iteration 뒤에는 None 이다: state 가 그대로라 다시 지날 경계가 없다
        boundary = pending_boundary
        # 다음 iteration 입력의 (출처, 시도) — 노드 task_id 의 범위다 (#743). 첫 값은 핸들의 것:
        # 임대 만료로 가져간 재개면 죽은 소유자가 쓰던 값이라 같은 task_id 로 그 실행에 합류한다
        origin = (handle.origin_iteration, handle.origin_attempt)
        if skipped:
            # 건너뛴 회차 뒤 — 같은 입력으로 같은 게이트를 곧바로 다시 묻지 않게 쉰다 (#998).
            # 연속해 건너뛸수록 한 단계씩 길게 (min → 2배 → … → max). drain 은 쉰 뒤 첫 경계가
            # 본다: 건너뛰기에는 마저 돌릴 승인된 회차가 없다
            idle_streak = await self._back_off(max(handle.skip_streak, 1) - 1)

        # 결정 뒤 이어가기 (command) 는 승인된 회차를 drain 과 무관하게 끝낸다 — 시작 전에
        # drain 을 보고 빠지면 stopped service run 은 재개할 수 없어 그 결정이 사라진다
        while command is not None or not self._drain_wanted(handle):
            if (
                command is None
                and max_iterations is not None
                and handle.iteration >= max_iterations
            ):
                break

            try:
                if boundary is not None and self._compactor is not None:
                    compacted = await self._compact(state, boundary)
                    if self._drain_wanted(handle):
                        # 요약을 기다리는 사이 drain 이 들어왔다 — iteration 을 하나 더 돌리지
                        # 않는다. 압축 결과는 버린다: 재개가 같은 경계를 다시 지난다
                        break
                    state = compacted
                boundary = None
                handle.origin_iteration, handle.origin_attempt = origin
                # 시작 **전에** 남긴다 — 도중에 죽으면 다음 소유자가 이 값으로 같은 task_id 를 낸다
                # 남기지 못하면 (임대를 잃었다 · 저장소 장애) 시작하지 않는다
                if not self._publish(handle):
                    break
                # 노드별 통과 수는 iteration 마다 0 에서 센다 — 이월하면 순환 edge 의
                # max_iterations 가 run 전체의 상한이 된다 (#782)
                # fork 한 iteration 은 복사된 checkpoint 를 입력 없이 한 번 잇는다
                given = command if command is not None else None if from_checkpoint else state
                from_checkpoint, command = False, None
                finished = await self._iterate(handle, given)
                if self.parked_on is not None:
                    # 결정을 기다린다 — 같은 iteration 이 결정 뒤 이어지므로 실패 연속 · 메트릭 ·
                    # idle 을 건드리지 않는다. drain 요청은 park 가 본다 (`_park`)
                    return handle
                state = without_iteration_counts(finished)
            except asyncio.CancelledError:
                # 협조적 취소는 그대로 전파한다 (drain/shutdown 경로)
                handle.status = RunStatus.STOPPED
                self._publish_or_log(handle)
                raise
            except AaestroError as err:
                if self._record_failure(handle, err):
                    return handle
                origin = self._next_attempt(handle, origin)
                continue
            except Exception as err:
                # 예상 못한 예외가 전파되면 handle 이 running 인 채 남아 슬롯이 샌다
                if self._record_failure(handle, self._wrap_unexpected(err, handle)):
                    return handle
                origin = self._next_attempt(handle, origin)
                continue

            boundary = handle.iteration - 1  # _iterate 가 이미 카운터를 올렸다
            origin = (boundary, 0)
            handle.failure_streak = 0
            handle.skip_streak = 0  # 끝까지 간 회차 — 다음 건너뛰기는 다시 첫 단계다
            self._record_iteration(STATUS_COMPLETED)
            self._publish_or_log(handle)
            idle_streak = await self._apply_idle_policy(state, idle_streak, is_idle)

        handle.status = RunStatus.STOPPED
        handle.state = state
        # 최종 상태를 남기지 않으면 저장소에 running 인 채로 남아, 재개가
        # "살아있는 run" 으로 오인해 거부한다
        self._publish_or_log(handle)
        return handle

    async def _iterate(self, handle: RunHandle, state: dict[str, Any] | None) -> dict[str, Any]:
        """단일 iteration 실행 — iteration 단위 checkpoint 를 남긴다.

        실패하든 성공하든 iteration 은 진행한 것으로 센다 — 그래야 실패가 반복돼도
        ``max_iterations`` 경계가 유효하고, checkpoint thread 도 매번 새로 열린다.
        """
        origin = f"{handle.origin_iteration}:{handle.origin_attempt}"
        scope = task_scope(handle.nonce, handle.epoch, origin)
        config = {
            "configurable": {
                "thread_id": iteration_thread(handle.run_id, handle.iteration),
                TASK_SCOPE_KEY: scope,
            }
        }
        interrupted = None
        try:
            with merging_state(handle.graph, handle.run_id):
                result = await self._graph.ainvoke(state, config)
            interrupted = result.get("__interrupt__") if isinstance(result, dict) else None
        finally:
            # 승인 게이트에서 멈춘 iteration 은 끝나지 않았다 — 결정 뒤 같은 thread 를 잇는다
            if not interrupted:
                handle.iteration += 1
        if interrupted:
            self.parked_on = interrupted[0].value
            return dict(result)
        handle.state = dict(result)
        return dict(result)

    async def _compact(self, state: dict[str, Any], iteration: int) -> dict[str, Any]:
        """Build the next iteration's input from the finished iteration's state.

        끝난 iteration 의 state 를 압축해 다음 iteration 의 입력을 만든다. 끝난 iteration 의
        checkpoint 는 고치지 않는다 — 압축된 state 는 다음 iteration 의 checkpoint 들이
        거기서 시작하는 것으로 남는다. 그래서 재개가 끝난 iteration 의 checkpoint 를 읽으면
        이 경계를 다시 지나고, 원문 artifact 는 같은 key 를 덮어쓴다.
        """
        from aaestro.orchestrator.compaction_boundary import Boundary

        assert self._compactor is not None  # noqa: S101 — 호출자가 확인했다
        updates = await self._compactor.compact(state, Boundary.after_iteration(state, iteration))
        return {**state, **updates} if updates else state

    @staticmethod
    def _wrap_unexpected(err: Exception, handle: RunHandle) -> AaestroError:
        """구조화되지 않은 예외를 INTERNAL 로 변환한다."""
        wrapped = AaestroError(
            category=ErrorCategory.INTERNAL,
            code=ErrorCode.INTERNAL_001,
            message="unexpected error during service iteration",
            details={"graph": handle.graph, "run_id": handle.run_id},
        )
        wrapped.__cause__ = err
        return wrapped

    def _record_failure(self, handle: RunHandle, err: AaestroError) -> bool:
        """실패를 누적하고, 임계 초과 시 run 을 halted 로 정지한다."""
        handle.failure_streak += 1
        if handle.failure_streak < self._service.max_failure_streak:
            self._record_iteration(STATUS_FAILED)
            return False

        # ServiceRunHalted 알림이 이 라벨을 본다 — 단순 실패와 구분해야 한다
        self._record_iteration(RunStatus.HALTED.value)
        handle.status = RunStatus.HALTED
        handle.error = AaestroError(
            category=ErrorCategory.GRAPH,
            code=ErrorCode.GRAPH_005,
            message="service iteration failure streak exceeded",
            details={
                "graph": handle.graph,
                "run_id": handle.run_id,
                # _iterate 는 실패해도 카운터를 올리므로, 실패한 회차는 직전 인덱스다
                "iteration": max(handle.iteration - 1, 0),
                "max_failure_streak": self._service.max_failure_streak,
            },
        )
        handle.error.__cause__ = err
        # halted 를 남겨야 재개가 가능하다 — resume_service 는 halted 만 허용한다
        self._publish_or_log(handle)
        return True

    async def _apply_idle_policy(
        self,
        state: dict[str, Any],
        idle_streak: int,
        is_idle: Callable[[dict[str, Any]], bool] | None,
    ) -> int:
        """작업이 없으면 backoff 하고, 작업을 찾으면 backoff 를 리셋한다."""
        if is_idle is None or not is_idle(state):
            return 0
        return await self._back_off(idle_streak)

    async def _back_off(self, idle_streak: int) -> int:
        """backoff 를 한 단계 쉬고 다음 단계를 돌려준다."""
        delay = self._service.idle.delay_for(idle_streak)
        self.delays.append(delay)
        if self._telemetry is not None:
            self._telemetry.idle_delay(delay)
        await self._sleep(delay)
        return idle_streak + 1
