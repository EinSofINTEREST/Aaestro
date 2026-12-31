"""Run submission.

그래프 하나를 실제로 굴리는 경로. 토폴로지 · 노드 런타임 · checkpointer 를 묶어
mission run 을 완주시키고, service run 은 iteration 을 이어간다.

Run 슬롯은 ``RunManager`` 가 관리하며, **슬롯 반납을 finally 로 보장한다** —
예외 경로에서 놓치면 슬롯이 영원히 점유된 채 남는다.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog
from langgraph.checkpoint.base import copy_checkpoint

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode, printable_label
from aaestro.core.identifiers import new_ulid
from aaestro.core.topology import GraphMode
from aaestro.orchestrator.builder import (
    APPROVAL_PENDING_KEY,
    DEFAULT_DECISION_TIMEOUT_S,
    FEEDBACK_KEY,
    ITERATION_KEY,
    TASK_SCOPE_KEY,
    build_graph,
    merging_state,
    task_scope,
    without_iteration_counts,
)
from aaestro.orchestrator.checkpoint import durable_checkpointer, instrument_checkpointer
from aaestro.orchestrator.compactor import build_state_compactor
from aaestro.orchestrator.run import (
    RESUMED_SUFFIX,
    RunHandle,
    RunManager,
    RunStatus,
    ServiceRunner,
    SlotReservation,
    approval_gate,
    hold_lease,
    iteration_thread,
    leased,
    run_generations,
    run_refused,
    stop_holder,
)
from aaestro.orchestrator.runstore import WAITING_HUMAN, Gate
from aaestro.orchestrator.state import (
    delivery_needs_root,
    resolve_graph_state,
    validate_state,
)
from aaestro.orchestrator.telemetry import OrchestratorTelemetry
from aaestro.resilience import cancel_all_and_wait, outlast_thread

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping

    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple
    from langgraph.types import Command, StateSnapshot

    from aaestro.core.skill import ArtifactStore
    from aaestro.core.topology import GraphTopology
    from aaestro.observability.metrics import Metrics
    from aaestro.orchestrator.builder import ModelResolver, NodeRuntime
    from aaestro.orchestrator.compactor import StateCompactor
    from aaestro.orchestrator.state import DeliveryTarget

DEFAULT_NODE_TIMEOUT_S = 300.0

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class RunResult:
    """The outcome of one submitted run.

    제출된 run 하나의 결과.
    """

    run_id: str
    graph: str
    mode: GraphMode
    status: RunStatus
    state: dict[str, Any] = field(default_factory=dict)
    error: AaestroError | None = None

    @property
    def ok(self) -> bool:
        """완료 상태인지."""
        return self.status is RunStatus.COMPLETED


def _thread_config(run_id: str) -> RunnableConfig:
    """checkpointer 의 thread 를 run 에 고정한다 — 재개가 같은 흐름을 잇도록."""
    return {"configurable": {"thread_id": run_id}}


def seed_state(
    initial_state: Mapping[str, Any], *, run_id: str, trace_id: str | None = None
) -> dict[str, Any]:
    """Inject the reserved run channels into the initial state.

    예약 채널(``_run_id`` / ``_trace_id``)을 초기 state 에 주입합니다.

    이걸 빠뜨리면 각 노드 태스크가 ``run-unknown`` 으로 실행되어, 슬롯이 쥔
    실제 run_id 와 로그·trace 가 어긋납니다 — run_id 하나로 전 계층 로그를
    잇는다는 05 의 추적 전제가 깨집니다.

    Args:
        initial_state: The caller's starting state.
        run_id: The run this graph execution belongs to.
        trace_id: Distributed trace id; defaults to the run id.

    Returns:
        The state with reserved channels populated.
    """
    return {**dict(initial_state), "_run_id": run_id, "_trace_id": trace_id or run_id}


_HIDDEN_RESULT_KEYS = frozenset({APPROVAL_PENDING_KEY, FEEDBACK_KEY})
"""끝난 run 의 결과 state 에서 빼는 예약 채널 — checkpoint 에는 남는다."""

RECENT_CHECKPOINT_ITERATIONS = 10
"""iteration 을 지정하지 않은 service run 의 checkpoint 목록이 보는 최근 iteration 수 (#365)."""


@dataclass(frozen=True)
class ForkPoint:
    """Where a fork starts — ``RunSubmitter.fork_point`` 가 확인한 것 (#365)."""

    thread: str
    """원본 checkpoint 의 thread."""
    checkpoint: str
    iteration: int | None
    """service 의 iteration — mission 은 None."""
    patch: dict[str, Any]
    """state 스키마가 변환한 patch 값 — patch 한 키만."""
    retry: dict[str, Any] | None = None
    """service: fork 한 iteration 이 실패하면 다시 도는 입력 (원본 iteration 의 입력 + patch)."""
    start: str | None = None
    """service: 원본 iteration 의 입력 지점 (step 0) checkpoint id."""


@dataclass
class RunSubmitter:
    """Submits graph runs and tracks their slots.

    그래프 run 을 제출하고 슬롯을 추적한다.

    Attributes:
        runtime: Invokes each node's agent.
        manager: Owns run slots — mission/service 를 분리 관리한다.
        checkpointer: Persists state so a run can resume.
    """

    runtime: NodeRuntime
    manager: RunManager = field(default_factory=RunManager)
    checkpointer: BaseCheckpointSaver[Any] | None = None
    node_timeout_s: float = DEFAULT_NODE_TIMEOUT_S
    decision_timeout_s: float = DEFAULT_DECISION_TIMEOUT_S
    """설정 ``decision.timeout_s`` — 결정 노드 태스크 timeout 의 기준 (그 2배)."""
    metrics: Metrics | None = None
    """계측 registry — 여기서 넘기지 않으면 각 계층의 집계 로직이 무동작이다."""
    models: ModelResolver | None = None
    """노드별 해석된 모델을 태스크에 싣는다 — 없으면 agentd 가 manifest 기본값을 쓴다."""
    artifacts: ArtifactStore | None = None
    """state 압축(``summarize``)이 접은 원문을 두는 곳 — run 스코프 저장소 (#371).

    없으면 ``summarize`` 를 선언한 그래프는 시작을 거부한다: 원문을 둘 곳 없이 요약하면 잃는다.
    """

    delivery: DeliveryTarget | None = None
    """``overflow: reference`` 노드의 원문을 두는 곳 — 없으면 그런 그래프는 시작을 거부한다."""

    def __post_init__(self) -> None:
        # 기본 manager 는 registry 를 모른 채 만들어진다 — 슬롯 게이지만 빠지면
        # run 수가 영원히 0 으로 보이므로 같은 registry 를 물려준다
        if self.metrics is not None:
            self.manager.use_metrics(self.metrics)
        if self.checkpointer is not None:
            self.use_checkpointer(self.checkpointer)

    def use_checkpointer(self, checkpointer: BaseCheckpointSaver[Any]) -> None:
        """Attach the saver runs persist to — 상주 프로세스는 lifespan 안에서 연 뒤 붙인다."""
        # 컴파일 전에 — 실패는 metrics 와 무관하게 STOR_* 가 되고, 집계는 registry 가 있을 때만
        instrument_checkpointer(checkpointer, self.metrics)
        self.checkpointer = checkpointer

    # 구동 중인 service 루프 — fire-and-forget 을 막기 위해 소유자를 명시한다 (07 Async 5)
    services: dict[str, asyncio.Task[RunHandle]] = field(default_factory=dict)

    async def submit(
        self,
        topology: GraphTopology,
        initial_state: Mapping[str, Any],
        *,
        run_id: str | None = None,
        announced: bool = False,
        lease_until: float = 0.0,
    ) -> RunResult:
        """Run a mission graph to completion.

        mission 그래프를 완주시킵니다.

        Args:
            topology: The validated graph topology.
            initial_state: The starting state.
            run_id: Explicit run id; generated when omitted.
            announced: 호출자가 원자적 생성 (``RunStore.create``) 으로 먼저 만들어 둔 기록
                (control plane) — 그 기록을 자기 것으로 보고 갱신한다.
            lease_until: 그 기록에 이미 쓴 임대 만료 — 핸들이 저장소와 같은 정지 시각을 잰다.

        Returns:
            The run result — ``ok`` is False when the run failed.

        Raises:
            AaestroError: GRAPH/``GRAPH_001`` when a service graph is submitted
                here — 상주 그래프는 완주 개념이 없으므로 ``resume`` 로 이어갑니다.
        """
        # mode 검사가 먼저다 — service 그래프에 state 문제까지 겹치면
        # GRAPH_003 이 앞서 나와 운영자가 진짜 원인(mode 위반)을 놓친다
        if topology.spec.mode is not GraphMode.MISSION:
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_001,
                message="only mission graphs can be submitted for completion",
                details={"graph": topology.metadata.name, "mode": str(topology.spec.mode)},
            )

        self._reject_invalid_state(topology, initial_state)
        # 슬롯을 잡기 전에 만든다 — 선언이 틀렸으면 여기서 GRAPH_001 로 끝난다
        compactor = self._state_compactor(topology)

        handle = self.manager.acquire(
            topology,
            run_id=run_id or new_ulid(),
            announced=announced,
            lease_until=lease_until,
        )
        return await self._drive(topology, handle, initial_state, compactor)

    def _state_compactor(self, topology: GraphTopology) -> StateCompactor | None:
        """이 그래프의 state 압축기 — 선언이 없으면 None 이라 압축 경로 자체가 생기지 않는다."""
        # 실행하는 모든 경로 (제출 · 재개 · fork · service) 가 지나는 자리라 전달 선언도 여기서 본다
        self._reject_undeliverable(topology)
        self._reject_volatile_approval(topology)
        return build_state_compactor(
            topology,
            runtime=self.runtime,
            artifacts=self.artifacts,
            metrics=self.metrics,
            timeout_s=self.node_timeout_s,
        )

    def _reject_undeliverable(self, topology: GraphTopology) -> None:
        """원문을 둘 곳 없이 ``reference`` 를 선언한 그래프는 노드가 돌기 전에 거절한다."""
        nodes = delivery_needs_root(topology)
        if nodes and self.delivery is None:
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_001,
                message=(
                    "reference delivery needs somewhere to keep the originals — "
                    "set orchestrator.state_artifact_root"
                ),
                details={"graph": topology.metadata.name, "nodes": nodes},
            )

    def _reject_volatile_approval(self, topology: GraphTopology) -> None:
        """승인 게이트는 프로세스를 넘는 checkpoint 와 run 저장소가 있어야 한다 (#362).

        결정은 몇 시간 · 며칠 뒤 다른 프로세스에서 올 수 있다 — 메모리 checkpoint 나 저장소 없는
        구동기에서 멈추면 그 run 은 이을 길 없이 사라진다. 노드가 돌기 전에 거절한다.
        """
        nodes = [node.id for node in topology.spec.nodes if node.approval]
        if not nodes:
            return
        if self.manager.store is None or not durable_checkpointer(self.checkpointer):
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_001,
                message=(
                    "approval gates need a durable checkpointer and a run store — "
                    "a parked run must survive the process"
                ),
                details={"graph": topology.metadata.name, "nodes": nodes},
            )

    def _reject_invalid_state(
        self, topology: GraphTopology, initial_state: Mapping[str, Any]
    ) -> None:
        """Check the initial state before a slot is taken.

        슬롯을 잡기 전에 초기 state 를 검증합니다.

        검증 없이 제출하면 필수 필드 누락이 **첫 노드 실행에서야** 드러납니다 —
        그때는 이미 슬롯을 점유하고 컨테이너를 호출한 뒤입니다. 여기서 막으면
        어느 필드가 왜 부족한지 즉시 알 수 있습니다.

        검증만 하고 **원본은 그대로 둡니다**: ``validate_state`` 의 결과에는
        예약 채널(``_run_id``/``_trace_id``)이 빠져 있어, 그걸 쓰면 추적 정보가
        사라집니다.

        호출 순서상 **mode 검사 이후**입니다 — service 그래프에 state 문제가
        겹치면 진짜 원인(mode 위반)이 가려집니다.

        Raises:
            AaestroError: GRAPH/``GRAPH_003`` if the state fails the schema.
        """
        # resolve_graph_state 는 실패 시 예외를 던지고 성공 시 항상 모델을
        # 준다 — None 분기를 두면 "schema 가 없을 수도 있다" 는 잘못된 신호가 된다
        schema = resolve_graph_state(topology.spec.state, graph=topology.metadata.name)
        validate_state(schema, dict(initial_state))

    async def resume(
        self,
        topology: GraphTopology,
        run_id: str,
        *,
        lease_until: float = 0.0,
        command: Command[Any] | None = None,
        reservation: SlotReservation | None = None,
    ) -> RunResult:
        """Continue a run from its last checkpoint.

        마지막 checkpoint 에서 run 을 이어갑니다. 완료된 노드는 다시 돌지 않고 실패한
        노드부터 이어갑니다 — 그래프에 **입력 없이**(``None``) 들어가야 LangGraph 가 중단
        지점에서 잇습니다. 입력을 넘기면 채널은 남지만 START 부터 새 실행이 시작돼, 앞선
        노드의 부수효과가 두 번 일어납니다 (#309).

        **전제**: 기록의 임대를 먼저 이 manager 의 소유로 가져와야 한다 — ``RunStore.reopen``
        (control plane 은 ``RunService.resume`` 이 한다, #723). 가져오지 않은 남의 기록이면 임대를
        미루지 못해 ``GRAPH_006`` 이다. 이어갈 지점을 읽는 동안에도 임대를 미루고, 구동을 띄우기
        전에 실패하면 임대를 놓는다.

        Args:
            topology: The mission topology.
            run_id: The run to continue.
            lease_until: The lease expiry ``reopen`` already wrote — 핸들이 같은 값을 잰다.
            command: 승인 게이트의 결정 (``Command(resume=...)``) — 대기한 노드에 답을 넘겨 잇는다
                (#362). 없으면 입력 없이 잇는다.
            reservation: 결정이 기록 전에 잡은 슬롯 — 핸들이 이어받는다. 놓는 것은 호출자 몫이다.

        Raises:
            AaestroError: STORAGE/``STOR_002`` when no checkpointer is attached or
                the run left no checkpoint to continue from.
            AaestroError: GRAPH/``GRAPH_006`` if the run is still running here or its lease
                is not this process's (HTTP 409).
        """
        if self.checkpointer is None:
            raise AaestroError(
                category=ErrorCategory.STORAGE,
                code=ErrorCode.STOR_002,
                message="cannot resume without a checkpointer",
                details={"run_id": run_id, "graph": topology.metadata.name},
            )
        live = self.manager.runs.get(run_id)
        if live is not None and live.status in (RunStatus.RUNNING, RunStatus.DRAINING):
            # 같은 thread 를 두 실행이 이어 쓰면 checkpoint 가 뒤엉킨다
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_006,
                message="run is still running",
                details={"run_id": run_id, "status": str(live.status)},
            )

        held = RunHandle(
            run_id=run_id, graph=topology.metadata.name, mode=topology.mode, lease_until=lease_until
        )
        try:
            async with self._lease_held(held):
                checkpoint = await self.checkpointer.aget_tuple(_thread_config(run_id))
            if held.lease_lost:
                # 읽는 사이 임대를 잃었다 — 다른 프로세스가 가져갔을 수 있다
                raise run_refused(run_id, topology.metadata.name)
            if checkpoint is None:
                # 이어갈 지점이 없는데 입력 없이 들어가면 LangGraph 는 아무것도 하지 않고 끝난다 —
                # "재개 성공" 으로 보이는 빈 결과를 내느니 거부한다
                raise AaestroError(
                    category=ErrorCategory.STORAGE,
                    code=ErrorCode.STOR_002,
                    message="run has no checkpoint to resume from",
                    details={"run_id": run_id, "graph": topology.metadata.name},
                )
            compactor = self._state_compactor(topology)
            # 이 프로세스가 끝까지 지켜본 run(실패한 run 을 UI 에서 재개)도 이어갈 수 있어야 한다 —
            # 재시작한 프로세스만 재개할 수 있으면 재개 버튼이 같은 프로세스에서 409 로 막힌다
            handle = self.manager.acquire(
                topology,
                run_id=run_id,
                resuming=True,
                lease_until=held.lease_until,
                reservation=reservation,
            )
        except BaseException as err:
            # 가져온 임대를 쥔 채 실패하면 다음 재개가 임대 기간 내내 409 다
            self._let_go(topology, held.run_id, held.lease_until)
            refused = isinstance(err, AaestroError) and err.code == ErrorCode.GRAPH_006
            if held.lease_lost and isinstance(err, Exception) and not refused:
                # 임대를 잃은 뒤의 실패는 이 시도의 것이 아니다 — 상태 충돌로 올려야 드라이버가
                # 다시 가져간 나중 시도의 기록을 failed 로 덮지 않는다 (`resume_service` 와 같다)
                raise run_refused(run_id, topology.metadata.name) from err
            raise
        return await self._drive(topology, handle, None, compactor, command=command)

    async def gate_patch(
        self, topology: GraphTopology, run_id: str, state_patch: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Check an approval ``edit`` patch against the parked run's state (#362).

        결정 대기 중인 run 의 checkpoint state 에 patch 를 얹은 결과가 state 스키마를 지키는지
        봅니다 — 결정을 기록하기 전에. 스키마가 변환한 patch 값을 돌려줍니다.

        Raises:
            AaestroError: VALIDATION/``VAL_002`` if the patch does not fit — 값은 싣지 않습니다.
        """
        return _check_patch(topology, await self.gate_values(topology, run_id), state_patch)

    async def gate_values(self, topology: GraphTopology, run_id: str) -> dict[str, Any]:
        """The state an approval gate decides on — 결정 대기 중인 run 의 최신 checkpoint state.

        ``approval: after`` 게이트는 보류된 노드 출력을 얹어 돌려줍니다 — 승인하면 병합될 state 다
        (#1002). 보류 채널 자체는 뺍니다.
        """
        graph = build_graph(topology, self.runtime, checkpointer=self.checkpointer)
        thread = run_id
        recorded = self.manager.recorded(run_id)
        if topology.spec.mode is GraphMode.SERVICE and recorded is not None:
            # service 는 iteration 마다 thread 다 — 대기한 iteration 은 기록의 회차다 (#1003)
            thread = iteration_thread(run_id, recorded.iteration)
        with _reading_checkpoints(topology, run_id):
            snapshot = await graph.aget_state(_thread_config(thread))
        values = dict(snapshot.values)
        pending = values.pop(APPROVAL_PENDING_KEY, None) or {}
        return {**values, **pending}

    async def ended_state(self, topology: GraphTopology, run_id: str) -> dict[str, Any] | None:
        """The final state of a completed mission from its checkpoint (#1079).

        끝난 mission thread 의 마지막 checkpoint state 를 결과와 같은 규칙 (보류 채널 · 노드 신호를
        뺀다) 으로 돌려줍니다. checkpoint 가 프로세스를 넘지 않거나 (memory) 없으면 None.
        """
        if not durable_checkpointer(self.checkpointer):
            return None
        graph = build_graph(topology, self.runtime, checkpointer=self.checkpointer)
        with _reading_checkpoints(topology, run_id):
            snapshot = await graph.aget_state(_thread_config(run_id))
        if not snapshot.values:
            return None
        return {k: v for k, v in snapshot.values.items() if k not in _HIDDEN_RESULT_KEYS}

    async def feedback_values(
        self, topology: GraphTopology, run_id: str
    ) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
        """Node signals (``_feedback``) and pass counts (``_iterations``) of a mission run.

        mission thread 의 마지막 checkpoint 에서 피드백 신호 재료를 읽습니다. 휘발 checkpointer 도
        같은 프로세스에서는 읽히므로 막지 않습니다. checkpointer 가 없으면 빈 값입니다.
        """
        if self.checkpointer is None:
            return {}, {}
        graph = build_graph(topology, self.runtime, checkpointer=self.checkpointer)
        with _reading_checkpoints(topology, run_id):
            snapshot = await graph.aget_state(_thread_config(run_id))
        values = snapshot.values
        return dict(values.get(FEEDBACK_KEY) or {}), dict(values.get(ITERATION_KEY) or {})

    async def checkpoints(
        self,
        topology: GraphTopology,
        run_id: str,
        *,
        iteration: int = 0,
        only: int | None = None,
    ) -> list[tuple[StateSnapshot, int | None]]:
        """List a run's node-boundary checkpoints, newest first, with their service iteration.

        run 의 노드 경계 checkpoint — 다음에 실행할 그래프 노드가 있는 것만, 최신순입니다
        (#365). 끝난 checkpoint 와 입력 전 지점 (``__start__``) 은 fork 대상이 아니라 뺍니다.
        service run 은 ``only`` 의 iteration 하나를, 없으면 최근 ``RECENT_CHECKPOINT_ITERATIONS``
        개 iteration 을 보고 그 iteration 을 함께 돌려줍니다 (mission 은 None).

        Args:
            iteration: 기록의 iteration — service thread 를 찾기 시작하는 곳.
            only: 이 service iteration 만 본다.

        Raises:
            AaestroError: VALIDATION/``VAL_002`` if ``only`` is given for a mission run.
                STORAGE/``STOR_002`` if the checkpointer cannot be read.
        """
        graph = build_graph(topology, self.runtime, checkpointer=self.checkpointer)
        found: list[tuple[StateSnapshot, int | None]] = []
        with _reading_checkpoints(topology, run_id):
            for thread, at in await _searched_threads(graph, topology, run_id, iteration, only):
                found.extend(
                    [
                        (snapshot, at)
                        async for snapshot in graph.aget_state_history(_thread_config(thread))
                        if _is_boundary(snapshot, topology)
                    ]
                )
        return found

    async def fork_point(
        self,
        topology: GraphTopology,
        run_id: str,
        checkpoint_id: str,
        state_patch: Mapping[str, Any],
        *,
        iteration: int = 0,
        only: int | None = None,
    ) -> ForkPoint:
        """Check that a run can be forked at a checkpoint with a state patch.

        fork 를 받을 수 있는지 기록을 만들기 전에 확인합니다 — 원본 thread 는 읽기만 합니다.
        service run 은 checkpoint id 를 ``only`` 의 iteration thread 에서, 없으면 목록과 같은 최근
        ``RECENT_CHECKPOINT_ITERATIONS`` 개 iteration 에서 최신부터 찾습니다 — 목록에 보이는 것은
        힌트 없이 fork 됩니다.

        Args:
            iteration: 기록의 iteration — service thread 를 찾기 시작하는 곳.
            only: 이 service iteration 에서만 찾는다.

        Returns:
            Where to fork, with the patch as the state schema converted it.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if the run has no such checkpoint (다른 run 의
                id 포함 — 찾는 범위 밖도). VALIDATION/``VAL_002`` if the checkpoint has no node left
                to run, the patch does not fit the state schema, a service iteration's retry input
                no longer fits it, or ``only`` is given for a mission run — 값은 싣지 않습니다.
                STORAGE/``STOR_002`` if the checkpointer cannot be read.
        """
        graph = build_graph(topology, self.runtime, checkpointer=self.checkpointer)
        with _reading_checkpoints(topology, run_id):
            for thread, at in await _searched_threads(graph, topology, run_id, iteration, only):
                snapshot = await graph.aget_state(_checkpoint_config(thread, checkpoint_id))
                if snapshot.created_at is None:
                    continue
                if not _is_boundary(snapshot, topology):
                    raise _patch_error("checkpoint has no node left to run", run_id=run_id)
                patch = _check_patch(topology, snapshot.values, state_patch)
                if at is None:
                    return ForkPoint(thread, checkpoint_id, None, patch)
                started = await _iteration_start(graph, _thread_config(thread))
                # 그 iteration 이 실패하면 다시 도는 입력 — 재개가 다시 돌 때와 같은 값
                retry = {
                    **without_iteration_counts({} if started is None else started.values),
                    **patch,
                }
                # 기록을 만들기 전에 거른다 — 띄우는 자리 (start_service) 에서 터지면 기록이 남는다
                _check_retry(topology, retry)
                start = None if started is None else started.config["configurable"]["checkpoint_id"]
                return ForkPoint(thread, checkpoint_id, at, patch, retry, start)
        raise AaestroError(
            category=ErrorCategory.NOT_FOUND,
            code=ErrorCode.NF_001,
            message="unknown checkpoint",
            details={"run_id": run_id},
        )

    async def prepare_fork(
        self, topology: GraphTopology, point: ForkPoint, *, run_id: str, lease_until: float
    ) -> float:
        """Copy the fork point into the new run's thread, holding the new run's lease.

        원본 checkpoint 를 새 run 의 thread 로 복사합니다 (patch · 예약 채널을 얹어).
        원본 thread 에는 쓰지 않습니다. 복사본의 ``next`` 는 원본 그대로입니다 — 채널 값만
        바꾸고 다음 노드를 정하는 trigger 채널 · 버전은 두므로, patch 가 앞 노드의 out-edge
        조건을 다시 평가하지 않습니다.
        원본 checkpoint 의 pending writes (그 다음 step 에서 실행된 노드의 출력) 는 복사하지
        않습니다 — 복사하면 다음 노드가 이미 끝난 것으로 보여 건너뜁니다.

        service 는 원본 iteration 의 입력 지점 (step 0) 을 먼저 같은 값으로 복사합니다 — 재개가 그
        iteration 을 다시 돌 때 읽는 입력이 살아 있는 루프의 재시도 입력과 같아야 합니다 (fork 의
        fork 도 이 지점을 읽는다). 최신 checkpoint 는 fork 지점입니다.

        준비 동안 새 run 의 임대를 미룹니다 (재개 준비와 같다).

        **전제**: 호출자가 ``run_id`` 의 기록을 원자적 생성으로 먼저 만들었다 — ``fork_point`` 로
        확인한 뒤.

        Returns:
            The lease expiry the record now holds — 구동이 이어받는다.

        Raises:
            AaestroError: STORAGE/``STOR_002`` if the checkpoint is gone or there is no
                checkpointer; ``STOR_001`` if the copy cannot be saved. GRAPH/``GRAPH_006`` if
                the new run's lease was lost meanwhile.
        """
        holder = RunHandle(
            run_id=run_id, graph=topology.metadata.name, mode=topology.mode, lease_until=lease_until
        )
        async with self._lease_held(holder):
            source = await self._fork_source(topology, point.thread, point.checkpoint, run_id)
            assert self.checkpointer is not None  # noqa: S101 — _fork_source 가 확인했다
            # 예약 채널은 새 run 의 것 — 노드 태스크의 run id · trace 가 여기서 나온다.
            # 노드별 통과 수 (``_iterations``) 는 원본 값을 잇는다: mission 은 그 경로의
            # 누적, service 는 그 iteration 안
            values = {**point.patch, "_run_id": run_id, "_trace_id": run_id}
            thread = (
                run_id if point.iteration is None else iteration_thread(run_id, point.iteration)
            )
            if point.start is not None and point.start != point.checkpoint:
                start = await self._fork_source(topology, point.thread, point.start, run_id)
                await _copy_checkpoint(self.checkpointer, start, thread, values)
            await _copy_checkpoint(self.checkpointer, source, thread, values)
        if holder.lease_lost:
            raise run_refused(run_id, topology.metadata.name)
        return holder.lease_until

    async def fork(
        self, topology: GraphTopology, point: ForkPoint, *, run_id: str, lease_until: float = 0.0
    ) -> RunResult:
        """Run a new mission from the fork point ``prepare_fork`` copied (#365).

        복사된 checkpoint 를 입력 없이 잇습니다. 슬롯은 복사 뒤에 잡습니다.
        """
        compactor = self._state_compactor(topology)
        handle = self.manager.acquire(
            topology, run_id=run_id, announced=True, lease_until=lease_until
        )
        return await self._drive(topology, handle, None, compactor)

    async def fork_service(
        self,
        topology: GraphTopology,
        point: ForkPoint,
        *,
        run_id: str,
        lease_until: float = 0.0,
        max_iterations: int | None = None,
        is_idle: Callable[[dict[str, Any]], bool] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> RunHandle:
        """Start a new service run from the fork point ``prepare_fork`` copied (#365).

        새 service run 이 그 iteration 을 그 지점부터 입력 없이 이은 뒤 평소처럼 다음 iteration
        으로 갑니다. 그 iteration 안의 노드별 통과 수는 checkpoint 값을 잇고, 다음 iteration 부터
        0 에서 셉니다 (#782). 그 iteration 이 실패하면 ``point.retry`` (원본 iteration 의 입력에
        patch 를 얹은 값) 로 재시도합니다. 슬롯은 새 service run 과 같이 셉니다.
        """
        assert point.iteration is not None and point.retry is not None  # noqa: S101 — service 지점
        return await self.start_service(
            topology,
            point.retry,
            run_id=run_id,
            max_iterations=max_iterations,
            is_idle=is_idle,
            sleep=sleep,
            start_iteration=point.iteration,
            announced=True,
            lease_until=lease_until,
            from_checkpoint=True,
        )

    async def _fork_source(
        self, topology: GraphTopology, thread: str, checkpoint_id: str, run_id: str
    ) -> CheckpointTuple:
        """fork 할 원본 checkpoint — 읽기만 한다."""
        if self.checkpointer is None:
            raise AaestroError(
                category=ErrorCategory.STORAGE,
                code=ErrorCode.STOR_002,
                message="cannot fork without a checkpointer",
                details={"run_id": run_id, "graph": topology.metadata.name},
            )
        source = await self.checkpointer.aget_tuple(_checkpoint_config(thread, checkpoint_id))
        if source is None:
            raise AaestroError(
                category=ErrorCategory.STORAGE,
                code=ErrorCode.STOR_002,
                message="fork checkpoint is gone",
                details={"run_id": run_id, "graph": topology.metadata.name},
            )
        return source

    @contextlib.asynccontextmanager
    async def _lease_held(self, handle: RunHandle) -> AsyncIterator[None]:
        """구동을 띄우기 전의 준비 동안 임대를 미룬다 — 잃으면 준비를 취소하고 ``GRAPH_006`` 이다.

        `leased` 와 같은 방식이다 (#1065): 임대를 잃으면 준비 태스크를 취소해 다음 쓰기 (checkpoint
        복사 등) 전에 멈추고, 그 취소만 ``run_refused`` 로 바꾼다. 바깥 취소가 겹치면 그대로 올린다.
        """
        store = self.manager.store
        if store is None:
            yield
            return
        task = asyncio.current_task()
        assert task is not None  # noqa: S101 — async context manager 는 태스크 안에서만 돈다
        # 호출자가 앞선 취소를 거두지 않고 들어올 수 있다 — 임대 취소는 진입 계수 + 1 로 가른다
        entered = task.cancelling()
        stopped_by_lease = False

        def stop() -> None:
            nonlocal stopped_by_lease
            stopped_by_lease = True
            task.cancel()

        holder = asyncio.create_task(hold_lease(store, self.manager.lease, handle, stop))
        failure: BaseException | None = None
        try:
            try:
                yield
            except BaseException as err:
                failure = err
                raise
            finally:
                # 본문이 끝난 뒤 건 임대 취소도 여기서 CancelledError 로 나온다
                await stop_holder(holder, handle)
        except BaseException:
            # 임대 취소가 아니거나 바깥 취소가 겹쳤으면 그대로 — 준비가 임대 취소를 다른 예외로 바꿔
            # 올렸어도 걸린 취소는 stop_holder 가 CancelledError 로 꺼낸다
            if not stopped_by_lease or task.cancelling() != entered + 1:
                raise
            task.uncancel()
            # 준비가 낸 오류는 원인으로 남긴다 — 왜 멈췄는지 보이게
            cause = failure if isinstance(failure, Exception) else None
            raise run_refused(handle.run_id, handle.graph) from cause

    def _let_go(self, topology: GraphTopology, run_id: str, lease_until: float) -> None:
        """가져온 임대를 놓는다 — 놓지 못해도 실패의 원인을 가리지 않는다 (만료로 풀린다)."""
        try:
            self.manager.let_go(run_id, lease_until)
        except Exception as err:  # noqa: BLE001 — 정리 실패가 원래 실패를 가리지 않는다
            log.warning(
                "claimed run lease not released",
                graph=topology.metadata.name,
                run_id=run_id,
                error_code=err.code if isinstance(err, AaestroError) else None,
                exception_type=type(err).__name__,
            )

    async def _give_back(
        self, topology: GraphTopology, run_id: str, lease_until: float, failure: BaseException
    ) -> None:
        """띄우지 못한 구동의 임대를 스레드에서 끝까지 놓는다. ``failure`` 는 부른 쪽이 다시 올린다.

        놓는 사이 온 취소는 ``failure`` 를 원인으로 단 취소로 올린다 (이미 취소면 그것으로 족하다).
        """
        _, canceled = await outlast_thread(self._let_go, topology, run_id, lease_until)
        if canceled and not isinstance(failure, asyncio.CancelledError):
            raise asyncio.CancelledError from failure

    async def start_service(
        self,
        topology: GraphTopology,
        initial_state: Mapping[str, Any],
        *,
        run_id: str | None = None,
        max_iterations: int | None = None,
        is_idle: Callable[[dict[str, Any]], bool] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        start_iteration: int = 0,
        pending_boundary: int | None = None,
        resuming: bool = False,
        lease_until: float = 0.0,
        origin: tuple[int, int] | None = None,
        announced: bool = False,
        from_checkpoint: bool = False,
        failure_streak: int = 0,
        command: Command[Any] | None = None,
        reservation: SlotReservation | None = None,
        submitted_by: str = "operator",
        session_id: str = "",
        skipped: bool = False,
        skip_streak: int = 0,
    ) -> RunHandle:
        """Start a service graph's perpetual loop.

        상주 그래프의 iteration 루프를 시작하고 즉시 핸들을 돌려줍니다 —
        완주 개념이 없으므로 결과를 기다리지 않습니다. 정지는 ``drain_service``
        로 요청합니다.

        Args:
            topology: The validated service topology.
            initial_state: The starting state.
            run_id: Explicit run id; generated when omitted.
            max_iterations: Bound for tests; unbounded when omitted.
            is_idle: Decides whether an iteration found no work.
            sleep: Injected sleep for idle backoff — 테스트가 실제로 대기하지
                않게 합니다.
            start_iteration: Iteration counter to continue from — resume 경로가
                이전 회차를 이어받습니다.
            pending_boundary: The finished iteration ``initial_state`` comes from, when
                its state compaction still has to be applied — resume 경로 전용.
            resuming: Reuse ``run_id`` of a run that already ended here — resume 경로 전용
                (``RunManager.acquire``).
            lease_until: The lease expiry ``RunManager.claim`` already wrote — resume 경로 전용.
            origin: The (input iteration, attempt) the first iteration continues — 임대 만료로
                가져간 재개 전용 (``RunManager.acquire``, #743).
            announced: 호출자가 기록을 원자적 생성으로 먼저 만들었다 — fork 전용
                (``RunManager.acquire``).
            from_checkpoint: 첫 iteration 이 thread 에 이미 있는 checkpoint 를 입력 없이 잇는다 —
                fork 전용. ``initial_state`` 는 그 iteration 이 실패했을 때의 재시도 입력이다.
            failure_streak: 이어받는 실패 연속 — 임대 만료로 가져간 재개와 승인 결정 뒤 재개가
                기록의 값을 넘긴다 (#1045). command · reservation: 승인 결정 뒤 재개 전용
                (``continue_service``).
            submitted_by: run 을 제출한 쪽 (``operator`` | ``channel``, #1080) — 새 기록에만 남는다.
            session_id: run 을 낳은 대화 세션 (#1163) — 새 기록에만 남는다.
            skipped: 앞 회차를 승인 게이트의 반려 · 만료로 건너뛰었다 — 첫 회차 전에 연속 건너뛰기
                수만큼 올린 단계로 쉰다 (#998, 결정 뒤 이어가기와 그 재개).
            skip_streak: 이어받는 연속 건너뛰기 수 (``RunRecord.skip_streak``, #998).

        Returns:
            The run handle — drain 요청과 상태 조회 창구입니다.

        Raises:
            AaestroError: GRAPH/``GRAPH_001`` if the graph is not a service graph.
        """
        # mode 검사가 먼저다 — state 문제까지 겹치면 GRAPH_003 이 앞서 나와
        # 운영자가 진짜 원인(mode 위반)을 놓친다
        if topology.spec.mode is not GraphMode.SERVICE:
            raise AaestroError(
                category=ErrorCategory.GRAPH,
                code=ErrorCode.GRAPH_001,
                message="only service graphs run as a perpetual loop",
                details={"graph": topology.metadata.name, "mode": str(topology.spec.mode)},
            )

        self._reject_invalid_state(topology, initial_state)
        compactor = self._state_compactor(topology)
        # 슬롯을 잡기 전에 만든다 — 뒤에 만들다 실패하면 구동 없는 run 이 슬롯 · 임대를 쥔 채 남는다
        runner = ServiceRunner(
            topology,
            build_graph(
                topology,
                self.runtime,
                checkpointer=self.checkpointer,
                node_timeout_s=self.node_timeout_s,
                decision_timeout_s=self.decision_timeout_s,
                metrics=self.metrics,
                models=self.models,
                delivery=self.delivery,
            ),
            sleep=sleep,
            metrics=self.metrics,
            # 매니저와 **같은** 저장소를 봐야 한다: 러너가 iteration 진행을
            # 남기지 않으면 저장소의 회차는 영원히 0 이고, 프로세스 밖에서
            # 남긴 drain 요청도 전달되지 않는다 (#197)
            store=self.manager.store,
            compactor=compactor,
            lease=self.manager.lease,
        )

        handle = self.manager.acquire(
            topology,
            run_id=run_id or new_ulid(),
            resuming=resuming,
            lease_until=lease_until,
            # 태스크가 돌기 전, 첫 기록부터 세워야 한다 — checkpoint thread_id 와
            # max_iterations 판정, 다음 재개의 탐색 시작점이 모두 이 값을 본다
            iteration=start_iteration,
            origin=origin,
            announced=announced,
            reservation=reservation,
            failure_streak=failure_streak,
            skip_streak=skip_streak,
            submitted_by=submitted_by,
            session_id=session_id,
        )
        task = asyncio.create_task(
            runner.run(
                handle,
                seed_state(initial_state, run_id=handle.run_id),
                max_iterations=max_iterations,
                is_idle=is_idle,
                pending_boundary=pending_boundary,
                from_checkpoint=from_checkpoint,
                command=command,
                skipped=skipped,
            ),
            name=f"service-run:{handle.run_id}",
        )
        self.services[handle.run_id] = task
        # 루프가 어떻게 끝나든 슬롯이 반납되어야 한다 — 예외로 끝나도 마찬가지다
        task.add_done_callback(lambda done: self._release_service(handle, done))

        log.info("service run started", graph=topology.metadata.name, run_id=handle.run_id)
        return handle

    def _release_service(self, handle: RunHandle, task: asyncio.Task[RunHandle]) -> None:
        """구동이 끝난 service run 의 슬롯과 태스크 참조를 정리한다.

        같은 id 로 이미 다시 뜬 run (끝나는 중에 재개됐다) 의 태스크 · 핸들은 건드리지 않는다 —
        id 로만 고르면 나중 run 의 항목을 지우고, 그것을 끝난 것으로 기록하고 임대를 놓는다.
        """
        if self.services.get(handle.run_id) is task:
            del self.services[handle.run_id]
        # 예외는 핸들이 덮였어도 먼저 거둔다 — 기다리는 쪽이 없으면 여기 말고는 드러날 곳이 없다
        err = None if task.cancelled() else task.exception()
        if err is not None:
            log.error(
                "service run loop failed",
                graph=handle.graph,
                run_id=handle.run_id,
                iteration=handle.iteration,
                error_code=err.code if isinstance(err, AaestroError) else ErrorCode.INTERNAL_001,
                exc_info=err,
            )
        if self.manager.runs.get(handle.run_id) is not handle:
            return
        if handle.status is RunStatus.WAITING_HUMAN:
            # 승인 게이트에서 멈췄다 — 기록 · 임대는 park 가 바꿨으니 슬롯만 돌려준다 (#1003)
            self.manager.suspend(handle.run_id)
            return
        # 루프가 스스로 halted/stopped 를 기록했으면 release 가 그 상태를 존중한다. 살아 있는 채
        # (running · draining) 끝났으면 루프가 끝을 기록하지 못한 것이다 — 예외로 끝났으면 failed,
        # 취소 · 정상 반환이면 stopped (#764)
        outcome = RunStatus.STOPPED if err is None else RunStatus.FAILED
        self.manager.release(handle.run_id, outcome)

    async def continue_service(
        self,
        topology: GraphTopology,
        run_id: str,
        *,
        lease_until: float,
        command: Command[Any] | None,
        reservation: SlotReservation | None = None,
    ) -> RunHandle:
        """Continue a service run's parked iteration with an approval decision (#1003).

        승인 결정 (approve · edit) 이 임대를 가져온 service run 을, 결정을 기다리던 iteration 의
        thread 에서 게이트 노드부터 잇는다 — 그 iteration 이 끝나면 다음 iteration 으로 간다. 실패
        연속 · 입력 출처는 기록의 값을 잇는다. 그 iteration 이 실패하면 그 입력으로 다시 돈다.

        ``command`` 가 없으면 회차를 건너뛴 결정이다 (#998) — 저장소의 ``decide`` 가 기록을 다음
        회차 · 다음 시도로 옮겼다. 건너뛴 회차의 시작 입력으로 다음 회차를 띄운다 (실패한 회차와
        같다 — 그 회차의 노드 출력과 보류 출력은 버린다).

        **전제**: 저장소의 ``decide`` 가 기록을 이 manager 의 소유 · ``lease_until`` 로 넘겼다.
        띄우기 전에 실패하면 임대를 놓는다.

        Raises:
            AaestroError: GRAPH/``GRAPH_006`` if the record is gone or the lease was lost meanwhile.
        """
        try:
            previous = await asyncio.to_thread(self.manager.recorded, run_id)
        except BaseException as err:
            # decide 가 넘긴 임대다 — 쥔 채 남으면 구동기 없는 run 이 임대 만료까지 재개되지 않는다
            await self._give_back(topology, run_id, lease_until, err)
            raise
        if previous is None:
            raise run_refused(run_id, topology.metadata.name)
        previous.lease_until = lease_until
        try:
            graph = build_graph(topology, self.runtime, checkpointer=self.checkpointer)
            # 건너뛰면 기록은 이미 다음 회차다 — 입력은 대기한 회차의 시작 지점에서 읽는다
            waited = previous.iteration - (1 if command is None else 0)
            config = _thread_config(iteration_thread(run_id, waited))
            async with self._lease_held(previous):
                with merging_state(topology.metadata.name, run_id):
                    retry_input = await _iteration_input(graph, config)
            if previous.lease_lost:
                raise run_refused(run_id, topology.metadata.name)
            return await self.start_service(
                topology,
                without_iteration_counts(retry_input),
                run_id=run_id,
                start_iteration=previous.iteration,
                resuming=True,
                lease_until=previous.lease_until,
                origin=(previous.origin_iteration, previous.origin_attempt),
                failure_streak=previous.failure_streak,
                command=command,
                reservation=reservation,
                submitted_by=previous.submitted_by,
                session_id=previous.session_id,
                skipped=command is None,
                skip_streak=previous.skip_streak,
            )
        except BaseException as err:
            await self._give_back(topology, previous.run_id, previous.lease_until, err)
            raise

    async def resume_service(
        self,
        topology: GraphTopology,
        run_id: str,
        *,
        max_iterations: int | None = None,
        is_idle: Callable[[dict[str, Any]], bool] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> RunHandle:
        """Restart a halted or orphaned service run from its last iteration.

        마지막 iteration 다음부터 재개합니다. 받는 run 은 둘입니다:

        - ``GRAPH_005`` 로 정지한 (``halted``) run (05 Incident Response) — 새 id
          (``RESUMED_SUFFIX``) 로 잇습니다. 원인이 해소되지 않았다면 다시 정지하지만, 그때도
          실패 회차는 checkpoint 로 남습니다.
        - 소유자가 죽은 ``running`` run (#662) — 소유자의 임대 (``RunLease``) 가 만료된 것이
          죽었다는 판정입니다. 저장소의 조건부 갱신 (``RunManager.claim``) 으로 소유권을 가져온
          쪽만 같은 run id 로 잇고, 원 기록은 이 프로세스의 소유 · 임대로 넘어옵니다. 죽은
          소유자가 기록하지 못한 회차 (진행 중이던 것 · 실패한 것) 는 실패한 회차로 보고 그
          다음부터 엽니다. 옛 소유자는 만료보다 ``RunLease.margin_s`` 먼저 스스로 멈추므로, 같은
          회차가 두 벌 돌지 않는 것은 **호스트 간 시계 차이 < margin** 일 때다 — checkpoint
          쓰기에는 소유자 확인이 없다 (`RunLease`). 실패 연속 횟수는 기록의 값을 잇는다 (#1045).
          가져온 뒤 재개가 실패하면 임대를 놓는다 (다음 재개가 임대 기간을 기다리지 않게).

        Args:
            topology: The service topology this run belongs to.
            run_id: The halted run to resume.
            max_iterations: Bound for tests; unbounded when omitted.
            is_idle: Decides whether an iteration found no work.
            sleep: Injected sleep for idle backoff.

        Returns:
            The handle of the resumed run.

        Raises:
            AaestroError: STORAGE/``STOR_002`` without a checkpointer —
                이어갈 지점이 없는데 재개하면 처음부터 다시 돌아 부수효과가
                두 번 일어납니다.
            AaestroError: NOT_FOUND/``NF_001`` if the run is unknown.
            AaestroError: GRAPH/``GRAPH_006`` if the run is neither halted nor orphaned —
                임대가 살아 있는 run (어느 프로세스든), drain 중이거나 drain 으로 정상 정지한
                run, 다른 재개가 먼저 가져간 run 은 재개 대상이 아닙니다 (HTTP 409).
        """
        if self.checkpointer is None:
            raise AaestroError(
                category=ErrorCategory.STORAGE,
                code=ErrorCode.STOR_002,
                message="cannot resume without a checkpointer",
                details={"run_id": run_id, "graph": topology.metadata.name},
            )

        def take_over() -> tuple[RunHandle, float | None]:
            """이을 run 과 가져온 임대의 만료 (가져오지 않았으면 None).

            저장소가 잠금을 기다리며 서므로 스레드에서 돌고, 판정과 가져오기 사이에 await 가 끼지
            않게 한 호출로 묶는다.
            """
            previous = self.manager.get(run_id)
            local = self.manager.runs.get(run_id)
            # 결정 대기로 슬롯을 놓은 핸들은 구동 중이 아니다 — 결정 뒤 이어가기가 띄우기 전에
            # 끊겼으면 기록만 running 이다 (#1003). 이 프로세스가 임대를 잃고 멈춘 run 도 기록을
            # 읽는다
            stale = local is not None and (
                local.lease_lost or local.status is RunStatus.WAITING_HUMAN
            )
            if stale:
                previous = self.manager.recorded(run_id) or previous
            claimed: float | None = None
            if previous.status is RunStatus.RUNNING and (local is None or stale):
                # 검사와 가져오기가 한 번의 조건부 갱신 — 임대가 살아 있거나 남이 먼저 가져갔으면
                # None
                claimed = self.manager.claim(run_id)
            if claimed is None:
                return previous, None
            # 위 읽기는 claim 전 값이다 — 소유자가 그 사이 기록을 더 썼을 수 있다 (성공한 회차의
            # 실패 연속 0 · 회차 번호). claim 은 조건부 갱신이라 이 뒤의 기록은 이 프로세스만 쓴다
            try:
                previous = self.manager.recorded(run_id) or previous
            except BaseException:
                self._let_go(topology, run_id, claimed)
                raise
            previous.lease_until = claimed
            return previous, claimed

        (previous, claimed), canceled = await outlast_thread(take_over)
        orphaned = claimed is not None
        try:
            if canceled:
                raise asyncio.CancelledError
            if previous.status is not RunStatus.HALTED and not orphaned:
                # 살아있는 run 은 같은 iteration 을 두 벌이 돌게 되고, drain 으로
                # 정상 정지한 run 은 재개가 아니라 새로 시작해야 한다
                raise AaestroError(
                    category=ErrorCategory.GRAPH,
                    code=ErrorCode.GRAPH_006,
                    message="only a halted run or one whose owner's lease expired can be resumed",
                    details={"run_id": run_id, "status": str(previous.status)},
                )
            resumed = await self._continue(
                topology,
                previous,
                run_id if orphaned else f"{run_id}{RESUMED_SUFFIX}",
                max_iterations,
                is_idle,
                sleep,
            )
        except BaseException as err:
            if orphaned:
                # 가져온 임대를 쥔 채 실패하면 다음 재개가 임대 기간 내내 409 다
                await self._give_back(topology, run_id, previous.lease_until, err)
            raise
        log.info(
            "service run resumed",
            graph=topology.metadata.name,
            run_id=resumed.run_id,
            iteration=resumed.iteration,
            orphaned=orphaned,
        )
        return resumed

    async def _continue(
        self,
        topology: GraphTopology,
        previous: RunHandle,
        run_id: str,
        max_iterations: int | None,
        is_idle: Callable[[dict[str, Any]], bool] | None,
        sleep: Callable[[float], Awaitable[None]] | None,
    ) -> RunHandle:
        """`resume_service` 의 나머지 — 이어갈 지점을 읽고 루프를 띄운다.

        같은 id 로 잇는 (가져온) run 은 이어갈 지점을 읽는 동안에도 임대를 미룬다 — 준비가 길어도
        다른 재개가 끼지 못하게. 그 사이 임대를 잃으면 띄우지 않고 ``GRAPH_006`` 이다.
        """
        orphaned = run_id == previous.run_id
        async with self._lease_held(previous) if orphaned else contextlib.nullcontext():
            # checkpoint 가 정본이다 — 이 프로세스가 시작하지 않은 run 은 핸들에 state 가 없고
            # (기록만 복원된다), 빈 state 로 시작하면 누적이 사라지거나 필수 필드가 없어
            # GRAPH_003 으로 거부된다 (#310)
            state, pending_boundary, next_iteration = await self._resume_point(topology, previous)
            # 결정이 기록된 뒤 구동이 끊긴 run — 게이트에서 멈춘 회차를 이어 같은 게이트를 다시
            # 묻는다 (mission 의 재개와 같다). 다음 회차로 넘기면 승인 없이 그 노드를 건너뛴다
            waited = await self._parked_iteration(topology, previous) if orphaned else None
        # 기록의 회차보다 앞에서 멈춘 thread 는 건너뛴 회차다 — 건너뛰는 결정이 기록을 다음 회차로
        # 옮겼다 (#998). 그 회차는 실패한 회차처럼 다음 회차에서 잇고, 이어가기와 같이 쉰다
        skipped = waited is not None and waited < previous.iteration
        parked = None if skipped else waited
        if previous.lease_lost:
            raise run_refused(run_id, topology.metadata.name)
        return await self.start_service(
            topology,
            state,
            # 가져온 run 은 같은 기록을 잇는다 — 새 id 를 만들면 원 기록이 running 으로 남는다
            run_id=run_id,
            max_iterations=max_iterations,
            is_idle=is_idle,
            sleep=sleep,
            # 재개는 다음 회차부터다 — 실패한 회차를 다시 돌리면 부수효과가 겹친다
            start_iteration=next_iteration if parked is None else parked,
            pending_boundary=pending_boundary,
            resuming=orphaned,
            from_checkpoint=parked is not None,
            # 임대 만료로 가져온 run 은 죽은 소유자의 실패 연속을 잇는다 (#1045) — 0 부터 다시 세면
            # 소유자가 바뀔 때마다 GRAPH_005 정지가 미뤄진다. halted 뒤의 명시적 재개는 0 부터다
            failure_streak=previous.failure_streak if orphaned else 0,
            # halted 재개는 새 id 의 첫 기록이다 — 원래 제출 주체를 실어야 채널이 잇는다 (#1080)
            submitted_by=previous.submitted_by,
            session_id=previous.session_id,
            lease_until=previous.lease_until if orphaned else 0.0,
            skipped=skipped,
            skip_streak=previous.skip_streak,
            # 죽은 소유자가 진행 중이던 iteration 을 잇는다면 그 (출처, 시도) 로 — 같은 task_id 라
            # 그 실행에 합류한다 (#743). 끝난 iteration 의 출력에서 잇는 것은 새 입력이다
            origin=(
                (previous.origin_iteration, previous.origin_attempt)
                if orphaned and pending_boundary is None
                else None
            ),
        )

    async def _parked_iteration(self, topology: GraphTopology, previous: RunHandle) -> int | None:
        """이 run 의 가장 최근 회차가 승인 게이트에서 멈춰 있으면 그 회차 — 아니면 None (#1003).

        기록의 회차보다 앞이면 건너뛴 회차다 (#998) — 부르는 쪽 (`_continue`) 이 가른다.
        """
        graph = build_graph(topology, self.runtime, checkpointer=self.checkpointer)
        with merging_state(topology.metadata.name, previous.run_id):
            last = previous.iteration
            while (
                await graph.aget_state(_thread_config(iteration_thread(previous.run_id, last)))
            ).values:
                last += 1
            if last == 0:
                return None
            newest = _thread_config(iteration_thread(previous.run_id, last - 1))
            snapshot = await graph.aget_state(newest)
        return last - 1 if snapshot.interrupts else None

    async def _iteration_state(
        self, topology: GraphTopology, previous: RunHandle
    ) -> dict[str, Any]:
        """The state the next iteration starts from, read back from the checkpointer.

        다음 iteration 이 받을 state 를 checkpoint 에서 읽습니다 — 살아 있는 루프가 넘겼을 값과
        같아야 합니다. 가장 최근 iteration 이

        - 끝까지 갔으면 그 **출력**
        - 실패했으면 (노드 예외든 라우터 — 조건 edge 평가 — 예외든) 그 **입력** — 루프는
          실패한 회차의 부분 결과를 버리고 같은 state 로 잇는다

        Raises:
            AaestroError: STORAGE/``STOR_002`` if no iteration left a checkpoint.
        """
        state, _, _ = await self._resume_point(topology, previous)
        return state

    async def _resume_point(
        self, topology: GraphTopology, previous: RunHandle
    ) -> tuple[dict[str, Any], int | None, int]:
        """`_iteration_state` 의 state, 그 state 가 아직 지나지 않은 압축 경계, 다음 회차.

        끝까지 간 iteration 의 **출력** 은 압축 전이다 — 살아 있는 루프는 그것을 압축해 다음
        입력을 만들었을 것이므로, 재개도 그 경계 (iteration 인덱스) 를 다시 지나야 한다.
        실패한 iteration (라우터 예외의 실패 task 는 next 에서 빠진다, #830) 의 **입력** 은
        이미 경계를 지난 값이라 다시 지날 것이 없다 (None).
        """
        # state 만 읽고 노드를 실행하지 않는다 — 모델 해석기를 넘겨도 쓰이지 않는다
        graph = build_graph(topology, self.runtime, checkpointer=self.checkpointer)
        # 병렬 노드의 같은 키 쓰기로 실패한 회차는 읽기가 남은 쓰기를 다시 적용하다 터진다 (#845)
        with merging_state(topology.metadata.name, previous.run_id):
            # 기록의 회차 뒤에도 thread 가 있을 수 있다 — 죽은 소유자의 진행 중이던 회차, 기록 없이
            # 넘어간 실패 회차. 그 thread 를 다시 쓰면 옛 채널 값 위에 새 입력이 얹힌다 (#662)
            last = previous.iteration
            while (
                await graph.aget_state(_thread_config(iteration_thread(previous.run_id, last)))
            ).values:
                last += 1
            for iteration in range(last - 1, -1, -1):
                for generation in run_generations(previous.run_id):
                    config = _thread_config(iteration_thread(generation, iteration))
                    snapshot = await graph.aget_state(config)
                    if not snapshot.values:
                        continue  # 이 세대가 이 회차를 돌지 않았다
                    # 살아 있는 루프와 같은 입력 — 노드별 통과 수는 다음 iteration 에 넘기지 않는다
                    # (#782). 실패한 회차의 입력도 거른다: 이월하던 옛 checkpoint 는 누적값을 싣는다
                    if not snapshot.next and not _failed_at_routing(snapshot):
                        return without_iteration_counts(snapshot.values), iteration, last
                    return (
                        without_iteration_counts(await _iteration_input(graph, config)),
                        None,
                        last,
                    )
        raise AaestroError(
            category=ErrorCategory.STORAGE,
            code=ErrorCode.STOR_002,
            message="service run has no iteration checkpoint to resume from",
            details={"run_id": previous.run_id, "graph": topology.metadata.name},
        )

    async def drain_service(self, run_id: str, *, timeout_s: float | None = None) -> RunHandle:
        """Ask a service run to stop after its current iteration.

        진행 중 iteration 을 마친 뒤 정지하도록 요청하고 완료를 기다립니다 —
        즉시 취소가 아니므로 반쯤 진행된 iteration 이 남지 않습니다.

        Args:
            run_id: The service run to drain.
            timeout_s: Wait budget; unbounded when omitted.

        Returns:
            The stopped run handle.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if the run is unknown.
            TimeoutError: If the iteration does not finish within the budget.
        """
        handle = self.manager.get(run_id)
        handle.request_drain()

        task = self.services.get(run_id)
        if task is None:
            return handle

        if timeout_s is None:
            await task
        else:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        return handle

    async def stop_services(self) -> None:
        """구동 중인 service run 을 전부 drain 한다 — 종료 경로에서 태스크를 남기지 않는다."""
        # 기다리는 사이 새로 뜬 것까지 — 남으면 닫힌 checkpointer 위에서 돈다. 태스크의 예외는
        # `_release_service` 가 ERROR 로 남기므로 다시 올리지 않는다
        while running := self._running_services():
            for run_id in running:
                # 핸들이 없다는 이유로 종료 경로가 KeyError 로 끊기지 않게
                if (handle := self.manager.runs.get(run_id)) is not None:
                    handle.request_drain()
            try:
                await asyncio.wait(running.values())
            except asyncio.CancelledError:
                await cancel_all_and_wait(self._running_services().values())
                raise

    def _running_services(self) -> dict[str, asyncio.Task[RunHandle]]:
        return {run_id: task for run_id, task in self.services.items() if not task.done()}

    async def _drive(
        self,
        topology: GraphTopology,
        handle: RunHandle,
        initial_state: Mapping[str, Any] | None,
        compactor: StateCompactor | None = None,
        *,
        command: Command[Any] | None = None,
    ) -> RunResult:
        """그래프를 실행하고 슬롯을 반드시 반납한다.

        ``initial_state`` 가 None 이면 새 실행이 아니라 checkpoint 에서 잇는다. ``command`` 는 승인
        게이트의 결정이다 — 그 노드에 답을 넘겨 잇는다. 그래프가 게이트에서 멈추면 run 을 결정
        대기로 두고 (``park``) 슬롯을 돌려준다 (#362).
        """
        bound = log.bind(graph=topology.metadata.name, run_id=handle.run_id)
        outcome = RunStatus.FAILED
        failure: AaestroError | None = None

        try:
            # 여기서 실패해도 아래가 실패를 기록하고 슬롯을 돌려준다
            graph = build_graph(
                topology,
                self.runtime,
                checkpointer=self.checkpointer,
                node_timeout_s=self.node_timeout_s,
                decision_timeout_s=self.decision_timeout_s,
                metrics=self.metrics,
                models=self.models,
                compactor=compactor,
                delivery=self.delivery,
            )
            payload: Any = (
                command
                if command is not None
                else None
                if initial_state is None
                else seed_state(initial_state, run_id=handle.run_id)
            )
            # 노드 task_id 범위 — 재개도 같은 nonce · epoch 라 죽은 소유자의 실행에 합류한다 (#743)
            config: RunnableConfig = {
                "configurable": {
                    "thread_id": handle.run_id,
                    TASK_SCOPE_KEY: task_scope(handle.nonce, handle.epoch),
                }
            }

            async def run_graph() -> Any:
                with merging_state(topology.metadata.name, handle.run_id):
                    if initial_state is None:
                        # 라우터가 실패한 task 는 next 에 없어 ainvoke(None) 이 건너뛴다 (#830).
                        # 임대 안에서 확인한다 — 잃으면 노드 실패가 아니라 GRAPH_006 이다
                        # (leased 가 work 예외를 올리기 전에 저장소의 소유자를 본다, #872)
                        failed = _failed_at_routing(await graph.aget_state(config))
                        if failed is not None:
                            raise _routing_failure(failed, handle, topology.metadata.name)
                    return await graph.ainvoke(payload, config=config)

            store = self.manager.store
            if store is None:
                final = await run_graph()
            else:
                # 구동하는 동안 임대를 미룬다 — 소유자가 죽으면 다른 프로세스가 재개한다 (#723)
                held = await leased(store, self.manager.lease, handle, run_graph)
                if held is None:
                    # 임대를 잃었다 — 기록은 새 소유자의 것이라 쓰지 않는다 (release 가 거절한다)
                    raise run_refused(handle.run_id, topology.metadata.name)
                final = held
            interrupts = final.get("__interrupt__") if isinstance(final, dict) else None
            if interrupts:
                return self._park(topology, handle, interrupts[0].value)
        except AaestroError as err:
            # GRAPH_003 은 어느 edge 의 조건인지가 원인 추적의 전부다 (#412) — 값은 노드 id 다
            edge = (
                {"edge": f"{err.details['from']}->{err.details['to']}"}
                if err.code == ErrorCode.GRAPH_003 and {"from", "to"} <= err.details.keys()
                else {}
            )
            bound.error(
                "graph run failed", error_code=err.code, mode=str(topology.spec.mode), **edge
            )
            failure = err
            return RunResult(
                run_id=handle.run_id,
                graph=topology.metadata.name,
                mode=topology.spec.mode,
                status=RunStatus.FAILED,
                error=err,
            )
        except Exception as err:
            wrapped = AaestroError(
                category=ErrorCategory.INTERNAL,
                code=ErrorCode.INTERNAL_001,
                message="unexpected error during mission run",
                details={"graph": topology.metadata.name, "run_id": handle.run_id},
            )
            wrapped.__cause__ = err
            bound.error(
                "graph run failed",
                error_code=wrapped.code,
                mode=str(topology.spec.mode),
                exc_info=err,
            )
            failure = wrapped
            return RunResult(
                run_id=handle.run_id,
                graph=topology.metadata.name,
                mode=topology.spec.mode,
                status=RunStatus.FAILED,
                error=wrapped,
            )
        else:
            outcome = RunStatus.COMPLETED
            bound.info("graph run completed", mode=str(topology.spec.mode))
            return RunResult(
                run_id=handle.run_id,
                graph=topology.metadata.name,
                mode=topology.spec.mode,
                status=RunStatus.COMPLETED,
                # 보류 채널 · 노드 신호는 내부 상태다 — 끝난 run 의 결과 state 로 내보내지 않는다
                state={k: v for k, v in final.items() if k not in _HIDDEN_RESULT_KEYS},
            )
        finally:
            # 슬롯 반납을 finally 로 보장한다 — 예외 경로에서 놓치면 슬롯이
            # 영원히 점유된 채 남는다. handle.status 는 RUNNING 그대로이므로
            # 실제 결과(outcome)로 반납해야 상태가 거짓말하지 않는다
            try:
                if failure is not None:
                    await self._record_failure(topology, handle, failure)
            finally:
                # 코드 쓰기를 기다리는 사이 취소돼도 슬롯은 돌려준다
                self.manager.release(handle.run_id, outcome)

    async def _record_failure(
        self, topology: GraphTopology, handle: RunHandle, err: AaestroError
    ) -> None:
        """failed 로 닫기 전에 실패 코드를 기록에 남긴다 — 재시작 뒤 조회가 읽는다 (#1079).

        임대를 쥔 채 쓴다 (release 전) — 놓은 뒤에 쓰면 그 사이 재개가 가져간 기록에 낡은 코드가
        얹힐 수 있다. 남기지 못해도 run 의 끝은 바뀌지 않는다 (조회의 error 가 null 일 뿐).
        """
        store = self.manager.store
        if store is None:
            return
        try:
            await asyncio.to_thread(
                store.record_failure,
                handle.run_id,
                self.manager.lease.owner,
                handle.lease_until,  # release 와 같은 값 — 재개한 새 시도의 기록에는 쓰지 않는다
                code=str(err.code),
                category=str(err.category),
                retryable=err.retryable,
            )
        except AaestroError as store_err:
            log.warning(
                "run failure code not recorded",
                graph=topology.metadata.name,
                run_id=handle.run_id,
                error_code=store_err.code,
            )

    def _park(self, topology: GraphTopology, handle: RunHandle, asked: Any) -> RunResult:
        """그래프가 승인 게이트에서 멈췄다 — run 을 결정 대기로 두고 슬롯을 돌려준다 (#362).

        임대가 아직 이 프로세스의 것일 때 (구동이 막 끝났다) 저장소의 ``park`` 가 기록을
        ``waiting_human`` 으로 바꾸고 임대를 놓는다. 게이트 id 는 대기마다 새로 만든다 — 앞선
        대기를 겨냥한 늦은 결정이 이 대기를 결정하지 못하게.

        Raises:
            AaestroError: GRAPH/``GRAPH_006`` when the record is no longer this process's.
        """
        store = self.manager.store
        # 시작 관문 (`_reject_volatile_approval`) 이 저장소 없는 게이트 그래프를 막아 닿지 않는다 —
        # 타입을 좁히고, 관문이 빠지면 조용히 넘어가지 않게 내부 오류로 남긴다 (상태 충돌이 아니다)
        if store is None:
            raise AaestroError(
                category=ErrorCategory.INTERNAL,
                code=ErrorCode.INTERNAL_001,
                message="approval gate reached without a run store",
                details={"graph": topology.metadata.name},
            )
        gate = approval_gate(topology, asked, self.manager.lease.clock())
        parked = store.park(handle.run_id, self.manager.lease.owner, gate)
        if parked is None:
            raise run_refused(handle.run_id, topology.metadata.name)
        if parked != WAITING_HUMAN:
            # drain 이 먼저 들어와 있었다 — park 가 게이트를 drained 로 닫고 run 을 끝냈다 (#1003)
            self._drained_at_gate(topology, handle, gate)
            self.manager.release(handle.run_id, RunStatus.STOPPED)
            return RunResult(
                run_id=handle.run_id,
                graph=topology.metadata.name,
                mode=topology.spec.mode,
                status=RunStatus.STOPPED,
            )
        # 기록 · 임대는 park 가 바꿨다 — 핸들은 슬롯만 돌려주고 finally 의 release 가 덮지 않는다
        self.manager.suspend(handle.run_id)
        log.info(
            "run waiting for approval",
            graph=topology.metadata.name,
            run_id=handle.run_id,
            node_id=gate.node_id,
            gate_id=gate.gate_id,
        )
        return RunResult(
            run_id=handle.run_id,
            graph=topology.metadata.name,
            mode=topology.spec.mode,
            status=RunStatus.WAITING_HUMAN,
        )

    def _drained_at_gate(self, topology: GraphTopology, handle: RunHandle, gate: Gate) -> None:
        """park 가 drain 요청을 보고 게이트를 닫았다 — 대기 중 drain 과 같은 감사 로그 · 메트릭."""
        log.info(
            "approval decision recorded",
            graph=topology.metadata.name,
            run_id=handle.run_id,
            node_id=gate.node_id,
            gate_id=gate.gate_id,
            verdict="drained",
            decided_by="operator",
            patched_fields=[],
        )
        if self.metrics is not None:
            OrchestratorTelemetry(
                self.metrics, graph=topology.metadata.name, mode=topology.spec.mode
            ).approval_decided(verdict="drained")


def _checkpoint_config(run_id: str, checkpoint_id: str) -> RunnableConfig:
    """run thread 의 특정 checkpoint — 다른 run 의 id 를 주면 찾지 못한다 (thread 가 다르다)."""
    return {
        "configurable": {"thread_id": run_id, "checkpoint_ns": "", "checkpoint_id": checkpoint_id}
    }


async def _run_threads(
    graph: Any, topology: GraphTopology, run_id: str, iteration: int
) -> list[tuple[str, int | None]]:
    """run 의 checkpoint thread 와 그 service iteration — 최신순. mission 은 run id 하나다.

    service 는 이 run id 의 iteration thread 만, 최근 ``RECENT_CHECKPOINT_ITERATIONS`` 개까지 본다
    (재개로 이어진 앞 세대의 thread 는 그 run 의 것이다). 기록의 회차 뒤에도 thread 가 있을 수 있어
    (`_resume_point` 와 같은 사정) 더 찾는다.
    """
    if topology.spec.mode is not GraphMode.SERVICE:
        return [(run_id, None)]
    last = iteration
    # checkpoint_id 없는 읽기는 남은 쓰기를 다시 적용한다 — 병합 실패는 저장소 장애가 아니다 (#845)
    with merging_state(topology.metadata.name, run_id):
        while (await graph.aget_state(_thread_config(iteration_thread(run_id, last)))).values:
            last += 1
    # 과거 iteration 전부를 만들지 않는다 — 회차가 수백만이어도 최근 몇 개만 본다
    oldest = max(last - RECENT_CHECKPOINT_ITERATIONS, 0)
    return [(iteration_thread(run_id, at), at) for at in range(last - 1, oldest - 1, -1)]


async def _searched_threads(
    graph: Any, topology: GraphTopology, run_id: str, iteration: int, only: int | None
) -> list[tuple[str, int | None]]:
    """목록 · fork 가 보는 thread — service 는 ``only`` 하나, 없으면 최근 iteration 몇 개.

    목록과 fork 가 같은 범위를 봐야 목록에 보이는 checkpoint 가 fork 된다.
    """
    service = topology.spec.mode is GraphMode.SERVICE
    if only is not None and not service:
        raise _patch_error("only service runs have iterations", run_id=run_id)
    if only is not None:
        return [(iteration_thread(run_id, only), only)]
    return await _run_threads(graph, topology, run_id, iteration)


def _is_boundary(snapshot: StateSnapshot, topology: GraphTopology) -> bool:
    """다음에 실행할 그래프 노드가 있는 checkpoint 인가 — LangGraph 내부 노드는 노드가 아니다."""
    nodes = {node.id for node in topology.spec.nodes}
    return bool(snapshot.next) and set(snapshot.next) <= nodes


def _patch_error(message: str, **details: Any) -> AaestroError:
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message=message,
        details=details,
    )


def _check_patch(
    topology: GraphTopology, values: Mapping[str, Any], state_patch: Mapping[str, Any]
) -> dict[str, Any]:
    """checkpoint state 에 patch 를 얕게 병합한 결과가 state 스키마를 지키는지 — 아니면 VAL_002.

    스키마가 변환한 patch 값 (patch 한 키만) 을 돌려준다.

    예약 채널 (``_`` 로 시작) 과 스키마에 없는 키는 거절한다. 사유에는 필드 이름만 싣는다.
    """
    schema = resolve_graph_state(topology.spec.state, graph=topology.metadata.name)
    reserved = sorted(printable_label(key) for key in state_patch if key.startswith("_"))
    if reserved:
        raise _patch_error("state patch touches reserved channels", fields=reserved)
    unknown = sorted(printable_label(key) for key in state_patch if key not in schema.model_fields)
    if unknown:
        raise _patch_error("state patch has keys outside the state schema", fields=unknown)
    merged = {key: value for key, value in values.items() if not key.startswith("_")}
    try:
        validated = validate_state(schema, {**merged, **state_patch})
    except AaestroError as err:
        if err.code != ErrorCode.GRAPH_003:
            raise
        # 운영자 입력의 거절이다 — 그래프 계약 위반 (GRAPH_003) 이 아니라 요청 검증으로 답한다
        raise _patch_error(
            "patched state does not satisfy the graph schema",
            errors=err.details.get("errors", []),
        ) from err
    # 검증한 값을 쓴다 — 받은 값 ("no") 을 쓰면 스키마가 변환한 값 (False) 과 달라진다
    return {key: validated[key] for key in state_patch}


def _check_retry(topology: GraphTopology, retry: Mapping[str, Any]) -> None:
    """service iteration 의 재시도 입력 (원본 입력 + patch) 이 스키마를 지키는지 — 아니면 VAL_002.

    원본 입력은 그때의 스키마로 들어온 값이라 스키마가 바뀌었으면 어긋날 수 있다. 운영자가 고른
    fork 의 거절이라 그래프 계약 위반 (GRAPH_003, 500) 이 아니라 요청 검증으로 답한다.
    """
    schema = resolve_graph_state(topology.spec.state, graph=topology.metadata.name)
    try:
        validate_state(schema, dict(retry))
    except AaestroError as err:
        if err.code != ErrorCode.GRAPH_003:
            raise
        raise _patch_error(
            "the forked iteration's input does not satisfy the graph schema",
            errors=err.details.get("errors", []),
        ) from err


async def _copy_checkpoint(
    saver: BaseCheckpointSaver[Any],
    source: CheckpointTuple,
    thread_id: str,
    values: Mapping[str, Any],
) -> None:
    """checkpoint 를 다른 thread 로 복사하며 채널 값을 덮는다 — 원본 thread 는 건드리지 않는다.

    덮은 채널은 새 버전을 받는다: 버전 단위로 값을 저장하는 saver (postgres 의 blobs) 는 새
    thread 에 ``new_versions`` 의 채널만 쓰므로, 버전 전체를 넘기지 않으면 값이 빠진다.
    """
    checkpoint = copy_checkpoint(source.checkpoint)
    versions = dict(checkpoint["channel_versions"])
    bumped = saver.get_next_version(max(versions.values(), default=None), None)
    for key, value in values.items():
        checkpoint["channel_values"][key] = value
        versions[key] = bumped
    checkpoint["channel_versions"] = versions
    await saver.aput(
        {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint,
        source.metadata,
        versions,
    )


def _failed_at_routing(snapshot: Any) -> Any | None:
    """라우터 예외로 끝난 snapshot 의 실패 task — error 가 남았는데 next 에 없다. 아니면 None.

    노드 예외로 실패한 task 는 next 에 남아 재개가 다시 돌린다. 출력을 쓴 뒤 라우터가 실패한
    task 는 next 에서 빠진다 — 병렬 형제가 끝나지 않아 next 가 비지 않아도 그렇다 (#830).
    전제: 노드가 아무것도 쓰지 않은 채 라우터가 실패하면 langgraph 가 그 task 를 next 에 남겨
    이 판정이 놓친다 — builder 의 `_with_iteration` 이 늘 iteration 키를 써서 지금은 닿지 않는다.
    """
    return next(
        (task for task in snapshot.tasks if task.error and task.name not in snapshot.next), None
    )


def _routing_failure(task: Any, handle: RunHandle, graph: str) -> AaestroError:
    """항상 GRAPH_002 — checkpoint 의 task.error 는 문자열이라 원래 코드를 복원할 수 없다."""
    return AaestroError(
        category=ErrorCategory.GRAPH,
        code=ErrorCode.GRAPH_002,
        message="run failed while routing and cannot be resumed",
        details={"run_id": handle.run_id, "graph": graph, "node_id": task.name},
    )


async def _iteration_input(graph: Any, config: RunnableConfig) -> dict[str, Any]:
    """실패한 iteration 이 받았던 state — step 0 checkpoint 가 입력이 반영된 첫 지점이다."""
    started = await _iteration_start(graph, config)
    return {} if started is None else dict(started.values)


async def _iteration_start(graph: Any, config: RunnableConfig) -> StateSnapshot | None:
    """iteration thread 의 입력 지점 (step 0 checkpoint) — 없으면 None."""
    started: StateSnapshot | None = None
    async for snapshot in graph.aget_state_history(config):
        if snapshot.metadata and snapshot.metadata.get("step") == 0:
            started = snapshot
    return started


@contextlib.contextmanager
def _reading_checkpoints(topology: GraphTopology, run_id: str) -> Iterator[None]:
    """checkpoint 이력 읽기의 저장소 오류를 ``STOR_002`` 로 — ``alist`` 는 계측되지 않는다."""
    try:
        yield
    except AaestroError:
        raise
    except Exception as err:
        raise AaestroError(
            category=ErrorCategory.STORAGE,
            code=ErrorCode.STOR_002,
            message="checkpoint history read failed",
            details={"run_id": run_id, "graph": topology.metadata.name},
        ) from err


__all__ = [
    "DEFAULT_NODE_TIMEOUT_S",
    "RECENT_CHECKPOINT_ITERATIONS",
    "ForkPoint",
    "RunResult",
    "RunSubmitter",
    "seed_state",
]
