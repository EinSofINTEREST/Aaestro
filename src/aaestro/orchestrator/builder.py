"""Graph config to LangGraph StateGraph.

검증된 토폴로지를 LangGraph ``StateGraph`` 로 빌드한다. 노드는 runtime 호출
래퍼이며, 오케스트레이터는 Docker/프로토콜을 직접 만지지 않는다.

에이전트 실패가 graph state 를 오염시키지 않도록, 노드 실패는 ``GRAPH_002`` 로
변환되어 state 병합 없이 전파된다.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Hashable, Iterator
from dataclasses import replace
from typing import TYPE_CHECKING, Annotated, Any, Protocol, TypedDict, runtime_checkable

import structlog
from langgraph.config import get_config
from langgraph.errors import InvalidUpdateError
from langgraph.graph import END as LG_END
from langgraph.graph import START as LG_START
from langgraph.graph import StateGraph
from pydantic import ValidationError

from aaestro.core.agent import (
    CONTROL_OVERHEAD_S,
    DecisionAsk,
    TaskConfig,
    TaskRequest,
    TaskResult,
    TaskStatus,
    TraceContext,
)
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    RetryPolicy,
    field_problems,
    raise_detached,
)
from aaestro.core.topology import (
    END,
    START,
    EdgeSpec,
    GraphMode,
    GraphTopology,
    NodeSpec,
    approval_gate_id,
    reentry_targets,
    resolve_condition,
)
from aaestro.orchestrator.state import (
    deliver_inputs,
    extract_input,
    merge_output,
    resolve_graph_state,
)
from aaestro.orchestrator.telemetry import OrchestratorTelemetry
from aaestro.resilience import retrying

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from langgraph.checkpoint.base import BaseCheckpointSaver
    from pydantic import BaseModel

    from aaestro.core.manifest import ModelConfig
    from aaestro.observability.metrics import Metrics
    from aaestro.orchestrator.compactor import StateCompactor
    from aaestro.orchestrator.state import DeliveryTarget

    # 노드 → 그 노드 태스크의 해석된 모델. None 이면 agentd 가 manifest 기본값을 쓴다
    ModelResolver = Callable[[NodeSpec], ModelConfig | None]

log = structlog.get_logger(__name__)

_ITERATION_KEY = "_iterations"
ITERATION_KEY = _ITERATION_KEY
"""노드별 통과 수 채널의 공개 이름 — 피드백 신호가 읽는다 (#1090)."""
APPROVAL_PENDING_KEY = "_approval_pending"
"""``approval: after`` 노드가 결정까지 보류한 갱신 — checkpoint 에 남아 재개가 읽는다 (#1002)."""
FEEDBACK_KEY = "_feedback"
"""그래프가 ``feedback`` 을 선언했을 때만 생기는 노드 신호 채널 (#1088).

모양은 ``{node_id: {"attempts": int, "error_codes": [str, ...], "tool_failures": {code: int},
"model_switches": [{"provider": str, "name": str}, ...]}}`` — 노드가 성공한 통과마다
그 통과의 시도 수와 재시도된 실패의 코드 (시도 순서) 를 더하고, 완료 결과의 ``signals``
(#1093) 에서 도구 실패 수는 코드별로 더하고 모델 전환은 잇는다 (신호 없는 결과는 빈 값).
에러 message · details 는 싣지 않는다.
"""
TASK_SCOPE_KEY = "aaestro_task_scope"
"""그래프 config (``configurable``) 에서 노드 task_id 의 범위를 싣는 키 — 구동하는 쪽이 넣는다."""
TASK_ID_NAMESPACE = uuid.UUID("6f1f2b6e-4f0a-5d3c-9a57-2a7e0d8c4b11")
"""노드 task_id 를 유도하는 uuid5 네임스페이스 — 바꾸면 진행 중 run 의 재개가 합류를 잃는다."""
CANCEL_TIMEOUT_S = 5.0
"""먼저 끊은 태스크의 취소 요청을 기다리는 상한 — 취소는 best-effort 다."""


NODE_RETRY = RetryPolicy(
    max_attempts=1,
    initial_delay_s=1.0,
    max_delay_s=30.0,
    retryable_categories=(
        ErrorCategory.GRAPH,
        ErrorCategory.NETWORK,
        ErrorCategory.TIMEOUT,
    ),
)
"""노드 재시도의 기준 정책 — 횟수는 토폴로지의 ``retry`` 가 정한다.

카테고리는 **노드 실행이 실제로 내는 것**이다: 노드 timeout 은 GRAPH/TO_003,
런타임 도달 실패는 NETWORK 다. 계약 위반(GRAPH_003)은 retryable=False 라
정책이 집지 않는다.
"""


def _merge_iterations(
    current: dict[str, int] | None, update: dict[str, int] | None
) -> dict[str, int]:
    """노드별 통과 수 채널의 reducer — 키별 최댓값.

    노드는 입력의 카운트 전체에 자기 키 +1 을 통째로 쓴다. 같은 super-step 의 병렬 branch 가
    함께 써도 각자 자기 키만 올리므로 최댓값이 맞는 값이다 (LastValue 채널은 동시 쓰기를
    ``InvalidUpdateError`` 로 거절한다). 저장 모양은 LastValue 때와 같은 ``dict[str, int]`` 라
    옛 checkpoint 를 그대로 읽는다.
    """
    merged = dict(current or {})
    for node_id, passes in (update or {}).items():
        merged[node_id] = max(merged.get(node_id, 0), passes)
    return merged


def _merge_feedback(
    current: dict[str, dict[str, Any]] | None, update: dict[str, dict[str, Any]] | None
) -> dict[str, dict[str, Any]]:
    """노드 신호 채널의 reducer — 노드별로 시도 · 도구 실패 수는 더하고 코드 · 전환은 잇는다.

    노드는 이번 통과의 몫만 쓴다. 순환으로 다시 들어온 통과 · 재개 뒤의 통과가 앞선 몫에 더해지고,
    checkpoint 에 남은 통과는 재개가 다시 돌리지 않으므로 두 번 세지 않는다.
    """
    merged = {node_id: dict(signals) for node_id, signals in (current or {}).items()}
    for node_id, signals in (update or {}).items():
        before = merged.get(node_id, {"attempts": 0, "error_codes": []})
        # #1093 이전 checkpoint 의 항목에는 신호 키가 없다 — 빈 값으로 본다
        failures = dict(before.get("tool_failures", {}))
        for code, count in signals.get("tool_failures", {}).items():
            failures[code] = failures.get(code, 0) + count
        merged[node_id] = {
            "attempts": before["attempts"] + signals["attempts"],
            "error_codes": [*before["error_codes"], *signals["error_codes"]],
            "tool_failures": failures,
            "model_switches": [
                *before.get("model_switches", []),
                *signals.get("model_switches", []),
            ],
        }
    return merged


class _ReservedChannels(TypedDict, total=False):
    """프레임워크 예약 채널 — 그래프 state 계약과 별개로 항상 존재한다."""

    _iterations: Annotated[dict[str, int], _merge_iterations]
    _approval_pending: dict[str, Any] | None
    _run_id: str
    _trace_id: str


def without_iteration_counts(state: Mapping[str, Any]) -> dict[str, Any]:
    """Drop the per-node pass counts so the next graph execution counts from zero.

    다음 그래프 실행 (service iteration) 의 입력에서 노드별 통과 수를 뺍니다.
    ``max_iterations`` 는 그래프 실행 한 번 안의 상한이라 iteration 을 넘어 이월되면
    한 번만 순환하는 service 그래프도 몇 iteration 뒤 ``GRAPH_004`` 로 멈춥니다 (#782).
    살아 있는 루프와 재개가 이 함수 하나를 써야 같은 입력을 만듭니다.
    """
    return {key: value for key, value in state.items() if key != _ITERATION_KEY}


def build_channel_schema(schema: type[BaseModel], *, feedback: bool = False) -> type:
    """Build the LangGraph channel schema for a graph state model.

    그래프 state 모델로부터 LangGraph 채널 스키마를 만듭니다.
    LangGraph 는 선언된 채널만 보존하므로, state 스키마의 필드와 프레임워크
    예약 채널을 합쳐 채널 집합을 구성합니다. 값 검증은 ``state.py`` 의 병합
    규칙이 담당하므로 채널 타입 자체는 열어 둡니다.

    Args:
        schema: The graph state model declared by the topology.
        feedback: Whether the graph declared ``feedback`` — 선언한 그래프만 ``_feedback``
            채널을 갖는다 (선언하지 않은 그래프의 state 에는 그 키가 없다).

    Returns:
        A TypedDict type usable as a LangGraph state schema.
    """
    annotations: dict[str, Any] = dict.fromkeys(schema.model_fields, Any)
    annotations.update(_ReservedChannels.__annotations__)
    if feedback:
        annotations[FEEDBACK_KEY] = Annotated[dict[str, dict[str, Any]], _merge_feedback]
    return type(
        "GraphState",
        (dict,),
        {"__annotations__": annotations, "__total__": False, "__required_keys__": frozenset()},
    )


class NodeRuntime(Protocol):
    """Invokes an agent for a graph node.

    그래프 노드에 대응하는 에이전트를 호출하는 계약. 구현은 runtime 레이어가
    제공하며, 오케스트레이터는 이 계약 뒤의 컨테이너 사정을 알지 못한다.
    """

    async def invoke(self, node: NodeSpec, task: TaskRequest) -> TaskResult:
        """노드의 에이전트에게 태스크를 실행시킨다."""
        ...


@runtime_checkable
class CancellableRuntime(Protocol):
    """진행 중 태스크를 취소할 수 있는 노드 런타임 — orchestrator 가 먼저 끊을 때 쓴다."""

    async def cancel(self, node: NodeSpec, task_id: str) -> None:
        """노드의 에이전트에게 태스크 취소를 요청한다."""
        ...


def _graph_error(
    code: ErrorCode, message: str, *, retryable: bool = False, **details: Any
) -> AaestroError:
    """그래프 실행 실패를 GRAPH 카테고리로 변환한다."""
    return AaestroError(
        category=ErrorCategory.GRAPH,
        code=code,
        message=message,
        retryable=retryable,
        details=details,
    )


@contextlib.contextmanager
def merging_state(graph: str, run_id: str) -> Iterator[None]:
    """Turn a LangGraph superstep merge failure into ``GRAPH_003``.

    superstep 병합 실패 (병렬 노드의 같은 키 쓰기, #845) 를 ``GRAPH_003`` 으로 바꿉니다 —
    실행 (``ainvoke``) 과 남은 쓰기를 다시 적용하는 재개 읽기 (``aget_state``) 양쪽에서 납니다.
    예외 문자열은 키 이름과 값 모양이 섞이므로 종류 이름만 싣습니다.
    """
    try:
        yield
    except InvalidUpdateError as err:
        raise _graph_error(
            ErrorCode.GRAPH_003,
            "state merge failed",
            graph=graph,
            run_id=run_id,
            cause=type(err).__name__,
        ) from err


def task_scope(nonce: str, epoch: int, origin: str = "") -> str:
    """노드 task_id 의 범위 — run 기록의 ``nonce`` · ``epoch`` 와 service 입력의 출처.

    mission 의 출처는 빈 값이다. nonce 는 run 기록을 처음 만들 때 정한 무작위 값이다 — 저장소가
    없거나 초기화돼 같은 run id 를 다시 쓰는 run 이 앞선 run 의 완료 결과에 합류하지 않게
    한다 (#743).
    """
    return f"{nonce}|{epoch}|{origin}"


def node_task_id(run_id: str, scope: str, node_id: str, passes: int) -> str:
    """Derive a node task's id — the same node pass of the same run gets the same id.

    노드 태스크의 task_id 를 결정적으로 유도합니다 (#743). 임대를 잃은 소유자가 보낸 실행과 새
    소유자의 재실행이 같은 id 를 써서 agentd 의 (호출자, task_id) 합류 · 완료 캐시가 합칩니다.
    입력은 키에 넣지 않습니다 — 같은 범위 · 같은 통과의 입력은 같은 checkpoint 에서 옵니다.
    """
    return str(uuid.uuid5(TASK_ID_NAMESPACE, f"{run_id}|{scope}|{node_id}|{passes}"))


def _lg_endpoint(node_id: str) -> str:
    """토폴로지의 START/END 를 LangGraph 예약 노드로 변환한다."""
    if node_id == START:
        return LG_START
    if node_id == END:
        return LG_END
    return node_id


DEFAULT_DECISION_TIMEOUT_S = 5.0
"""설정 ``decision.timeout_s`` 기본값 — config 는 client 를 import 하지 않아 같은 값을 따로 둔다."""

DECISION_NODE_TIMEOUT_FACTOR = 2.0
"""결정 노드 태스크 마감 = ``decision.timeout_s`` × 이 값 — provider timeout 이 TO_001 이 아니라
uncertain 으로 돌아올 여유 (04 Decision Nodes 6)."""


class GraphBuilder:
    """Builds a runnable graph from a validated topology.

    검증된 토폴로지로부터 실행 가능한 그래프를 빌드한다.
    """

    def __init__(
        self,
        topology: GraphTopology,
        runtime: NodeRuntime,
        *,
        state_schema: type[BaseModel] | None = None,
        node_timeout_s: float = 300.0,
        decision_timeout_s: float = DEFAULT_DECISION_TIMEOUT_S,
        metrics: Metrics | None = None,
        retry_sleep: Callable[[float], Awaitable[None]] | None = None,
        control_overhead_s: float = CONTROL_OVERHEAD_S,
        models: ModelResolver | None = None,
        compactor: StateCompactor | None = None,
        delivery: DeliveryTarget | None = None,
    ) -> None:
        self._topology = topology
        self._delivery = delivery
        self._models = models
        self._compactor = compactor
        # service 는 iteration 경계에서 러너가 압축한다 — 그래프 안에서 또 하면 경계가 둘이 된다
        self._reentry_targets = (
            reentry_targets(topology)
            if compactor is not None and topology.mode is GraphMode.MISSION
            else frozenset()
        )
        self._control_overhead_s = control_overhead_s
        self._runtime = runtime
        self._schema = state_schema or resolve_graph_state(topology.spec.state, graph=topology.name)
        self._node_timeout_s = node_timeout_s
        self._decision_node_timeout_s = decision_timeout_s * DECISION_NODE_TIMEOUT_FACTOR
        # 06 은 시간 의존 로직이 테스트에서 실제로 자는 것을 금지한다
        self._retry_sleep = retry_sleep
        self._telemetry = (
            None
            if metrics is None
            else OrchestratorTelemetry(metrics, graph=topology.name, mode=topology.mode)
        )

    @property
    def state_schema(self) -> type[BaseModel]:
        """그래프 state 스키마."""
        return self._schema

    def build(self, *, checkpointer: BaseCheckpointSaver[Any] | None = None) -> Any:
        """Compile the topology into a runnable LangGraph graph.

        토폴로지를 실행 가능한 LangGraph 그래프로 컴파일합니다.

        Args:
            checkpointer: Checkpointer attached to the compiled graph.

        Returns:
            The compiled graph.
        """
        graph: StateGraph[Any, Any, Any, Any] = StateGraph(
            build_channel_schema(self._schema, feedback=self._topology.spec.feedback is not None)
        )

        for node in self._topology.spec.nodes:
            graph.add_node(
                node.id,
                self._gated(node, self._compacting_on_reentry(node, self._node_runner(node))),
            )
            if node.approval == "after":
                # 같은 노드 안에서 멈추면 재개가 에이전트를 다시 부른다 — 결정은 뒤 노드가 한다
                graph.add_node(approval_gate_id(node.id), self._held_until_approved(node))
                graph.add_edge(node.id, approval_gate_id(node.id))

        self._wire_edges(graph)
        return graph.compile(checkpointer=checkpointer)

    def _wire_edges(self, graph: StateGraph[Any, Any, Any, Any]) -> None:
        """토폴로지 edge 를 LangGraph edge 로 옮긴다."""
        conditional_sources = {e.source for e in self._topology.spec.edges if e.condition}
        # `approval: after` 노드의 out-edge 는 게이트에서 나간다 — 조건이 병합 뒤 state 를 읽는다
        held = {n.id for n in self._topology.spec.nodes if n.approval == "after"}

        def origin(source: str) -> str:
            return approval_gate_id(source) if source in held else _lg_endpoint(source)

        for edge in self._topology.spec.edges:
            if edge.source in conditional_sources:
                continue
            graph.add_edge(origin(edge.source), _lg_endpoint(edge.target))

        for source in conditional_sources:
            graph.add_conditional_edges(
                origin(source), self._router(source), self._route_map(source)
            )

    def _route_map(self, source: str) -> dict[Hashable, str]:
        """조건부 분기의 목적지 맵 — 라우터 반환값을 LangGraph 노드로 잇는다."""
        targets: dict[Hashable, str] = {
            edge.target: _lg_endpoint(edge.target)
            for edge in self._topology.spec.edges
            if edge.source == source
        }
        return targets

    def _router(self, source: str) -> Callable[[dict[str, Any]], str]:
        """조건 함수들을 선언 순서대로 평가하는 라우터를 만든다."""
        edges = [e for e in self._topology.spec.edges if e.source == source]
        conditions = [
            (edge, resolve_condition(edge.condition) if edge.condition else None) for edge in edges
        ]

        def route(state: dict[str, Any]) -> str:
            # 조건부 edge 를 선언 순서대로 먼저 평가한다 — 무조건 edge 를 만나는
            # 즉시 반환하면 그 뒤에 선언된 조건이 영영 평가되지 않는다
            for edge, condition in conditions:
                if condition is None or not self._holds(edge, condition, state):
                    continue
                if edge.max_iterations is not None:
                    self._check_iterations(state, edge.source, edge.max_iterations)
                return edge.target

            # 어떤 조건도 참이 아니면 무조건 edge 로 폴백, 없으면 토폴로지 결함
            for edge, condition in conditions:
                if condition is None:
                    return edge.target
            raise _graph_error(
                ErrorCode.GRAPH_001,
                f"no edge condition matched at node: {source}",
                graph=self._topology.name,
                node_id=source,
            )

        return route

    def _holds(
        self, edge: EdgeSpec, condition: Callable[[dict[str, Any]], bool], state: dict[str, Any]
    ) -> bool:
        """조건을 평가한다 — 평가 실패는 어느 edge 인지 싣는다 (식은 싣지 않는다, #412)."""
        # 피드백 신호는 관측용이다 — 조건이 읽으면 재시도 횟수가 경로를 바꾼다
        if FEEDBACK_KEY in state:
            state = {k: v for k, v in state.items() if k != FEEDBACK_KEY}
        try:
            return bool(condition(state))
        except AaestroError as err:
            if err.code == ErrorCode.GRAPH_003:
                err.details.update({"from": edge.source, "to": edge.target})
            raise
        except Exception as err:
            # import 참조 조건 함수는 임의 코드다 — 라우터 밖으로 날 예외를 GRAPH_003 으로 바꾼다.
            # 예외 문자열은 값이 섞이므로 종류 이름만 싣는다
            raise _graph_error(
                ErrorCode.GRAPH_003,
                "edge condition evaluation failed",
                graph=self._topology.name,
                cause=type(err).__name__,
                **{"from": edge.source, "to": edge.target},  # type: ignore[arg-type]  # from 은 예약어라 dict 로 푼다
            ) from err

    def _check_iterations(self, state: dict[str, Any], node_id: str, limit: int) -> None:
        """cycle edge 의 반복 상한을 강제한다 (mission 무한 루프 방지)."""
        counts = state.get(_ITERATION_KEY) or {}
        if counts.get(node_id, 0) >= limit:
            raise _graph_error(
                ErrorCode.GRAPH_004,
                f"max iterations exceeded at node: {node_id}",
                graph=self._topology.name,
                node_id=node_id,
                max_iterations=limit,
            )

    def _node_runner(self, node: NodeSpec) -> Any:
        """노드 실행 래퍼 — 입력 추출 → 호출 → 출력 투영."""

        async def run(state: dict[str, Any]) -> dict[str, Any]:
            # 태스크는 **재시도 밖에서** 만든다 — task_id 는 재시도 · 재개를 넘어 같다 (02 Rule 3,
            # #743): agentd 의 멱등 캐시 · 합류가 겹친 실행을 하나로 합친다
            task = self._make_task(node, state)
            # 치환은 재시도 밖에서 한 번 — 재시도가 같은 입력 (같은 참조) 을 다시 보낸다
            task = task.model_copy(
                update={
                    "input": await deliver_inputs(
                        node,
                        task.input,
                        graph=self._topology.name,
                        run_id=task.run_id,
                        delivery=self._delivery,
                    )
                }
            )
            # 강제는 agentd 가 timeout_s 에 한다 — 같은 값으로 끊으면 왕복만큼 먼저 끊어
            # agentd 가 보낸 TO_001 결과를 버린다 (#314). 여기는 그 결과가 올 틈까지 기다린다
            wait_s = task.config.timeout_s + self._control_overhead_s
            # 이번 통과의 시도 수와 실패 코드 — 재시도기는 시도를 알리지 않아 여기서 센다
            attempts = 0
            error_codes: list[str] = []

            async def attempt() -> TaskResult:
                nonlocal attempts
                attempts += 1
                try:
                    try:
                        return await asyncio.wait_for(
                            self._runtime.invoke(node, task), timeout=wait_s
                        )
                    except TimeoutError as err:
                        await self._cancel_quietly(node, task)
                        raise _graph_error(
                            ErrorCode.TO_003,
                            f"node timed out: {node.id}",
                            retryable=True,
                            graph=self._topology.name,
                            node_id=node.id,
                            task_id=task.task_id,
                        ) from err
                except AaestroError as err:
                    error_codes.append(str(err.code))
                    raise

            result = await self._attempt_node(node, attempt, task_id=task.task_id)

            if result.status is not TaskStatus.COMPLETED:
                # 실패한 노드의 출력은 state 에 병합하지 않는다 — state 오염 방지
                raise _graph_error(
                    ErrorCode.GRAPH_002,
                    f"node execution failed: {node.id}",
                    graph=self._topology.name,
                    node_id=node.id,
                    task_id=task.task_id,
                    error_code=result.error.code if result.error else None,
                )

            try:
                update = merge_output(node, result.output, schema=self._schema)
            except AaestroError as err:
                if err.details.get("kind") == "size":
                    # run 실패 로그는 코드만 싣는다 — 어느 필드가 얼마나 컸는지는 여기서 남긴다
                    log.error(
                        "node output exceeds state size limit",
                        graph=self._topology.name,
                        run_id=task.run_id,
                        node_id=node.id,
                        agent=node.agent,
                        task_id=task.task_id,
                        error_code=err.code,
                        field=err.details["field"],
                        size_bytes=err.details["size_bytes"],
                        limit=err.details["limit"],
                    )
                raise
            if node.approval == "after":
                # 결정 전에는 병합하지 않는다 — 게이트 노드가 승인 뒤 꺼내 병합한다
                update = {APPROVAL_PENDING_KEY: update}
            update = self._with_iteration(state, node.id, update)
            if self._topology.spec.feedback is not None:
                # 보류 (`approval: after`) 와 무관하게 최상위에 쓴다 — 시도는 이미 일어났다
                task_signals = result.signals
                update[FEEDBACK_KEY] = {
                    node.id: {
                        "attempts": attempts,
                        "error_codes": error_codes,
                        "tool_failures": dict(task_signals.tool_failures) if task_signals else {},
                        "model_switches": (
                            [s.model_dump() for s in task_signals.model_switches]
                            if task_signals
                            else []
                        ),
                    }
                }
            return update

        if self._telemetry is None:
            # 계측이 없으면 래퍼도 두지 않는다 — 선택적 경로가 상시 비용을 내면 안 된다
            return run

        telemetry = self._telemetry

        async def timed(state: dict[str, Any]) -> dict[str, Any]:
            """노드 latency 를 남긴다 — 실패한 노드도 관측 대상이다."""
            started = time.perf_counter()
            try:
                return await run(state)
            finally:
                telemetry.node_finished(node_id=node.id, duration_s=time.perf_counter() - started)

        return timed

    def _gated(self, node: NodeSpec, inner: Any) -> Any:
        """승인 게이트 — ``approval: before`` 노드 앞에서 결정을 기다린다 (#362). 아니면 그대로.

        LangGraph ``interrupt`` 로 멈추고, 재개 (``Command(resume=...)``) 하면 노드 함수가 처음부터
        다시 돌아 답을 받는다 — 앞 노드는 다시 돌지 않는다. 게이트 id 는 구동기가 만든다.
        """
        if node.approval != "before":
            return inner

        async def gated(state: dict[str, Any]) -> dict[str, Any]:
            passes = (state.get(_ITERATION_KEY) or {}).get(node.id, 0)
            patch = _ask_approval(node.id, "before", passes, state)
            out: dict[str, Any] = await inner({**state, **patch})
            # patch 도 state 에 남겨야 다음 노드가 고친 값을 읽는다 — 노드 출력이 이긴다
            return {**patch, **(out or {})}

        return gated

    def _held_until_approved(self, node: NodeSpec) -> Any:
        """``approval: after`` 의 게이트 노드 — 보류된 출력을 결정까지 쥐고 승인 뒤 병합 (#1002).

        에이전트 노드는 이미 checkpoint 에 남았으므로 재개는 이 노드만 다시 돌린다 — 에이전트를
        다시 부르지 않는다. ``edit`` 의 patch 는 보류된 출력 위에 얹는다.
        """

        async def release(state: dict[str, Any]) -> dict[str, Any]:
            pending = dict(state.get(APPROVAL_PENDING_KEY) or {})
            # 에이전트 노드가 이미 통과 수를 올렸다 — 결정 대상은 방금 끝난 통과다
            passes = (state.get(_ITERATION_KEY) or {}).get(node.id, 0) - 1
            patch = _ask_approval(node.id, "after", passes, {**state, **pending})
            return {**pending, **patch, APPROVAL_PENDING_KEY: None}

        return release

    def _compacting_on_reentry(self, node: NodeSpec, runner: Any) -> Any:
        """순환 edge 로 다시 들어오는 노드의 러너 앞에 압축을 세운다 — 그런 노드가 아니면 그대로.

        압축은 노드 러너 **밖** 이다: 노드 시간 측정 (``aaestro_node_duration_seconds``) 에
        요약 호출이 섞이지 않는다. 결과는 노드의 갱신과 한 덩어리로 돌려준다 — 노드
        checkpoint 와 함께 남아야 재개가 같은 압축을 다시 하지 않는다.
        """
        if node.id not in self._reentry_targets:
            return runner

        async def compact_then_run(state: dict[str, Any]) -> dict[str, Any]:
            compacted = await self._compact_on_reentry(node, state)
            update: dict[str, Any] = await runner({**state, **compacted})
            # 노드가 같은 필드를 쓰면 노드 출력이 이긴다 — 노드는 압축된 값을 받아 만든 것이다
            return {**compacted, **update}

        return compact_then_run

    async def _compact_on_reentry(self, node: NodeSpec, state: dict[str, Any]) -> dict[str, Any]:
        """순환 edge 로 다시 들어온 노드 앞에서 state 를 한 번 압축한다.

        첫 진입은 순환을 탄 것이 아니다 — 이미 한 번 돈 노드에 다시 들어올 때만 경계다.
        """
        from aaestro.orchestrator.compactor import Boundary

        passes = (state.get(_ITERATION_KEY) or {}).get(node.id, 0)
        if self._compactor is None or passes < 1:
            return {}
        return await self._compactor.compact(state, Boundary.on_reentry(state, node.id, passes))

    def _with_iteration(
        self, state: dict[str, Any], node_id: str, update: dict[str, Any]
    ) -> dict[str, Any]:
        """cycle 반복 횟수를 state 에 누적한다 (max_iterations 판정용)."""
        counts = dict(state.get(_ITERATION_KEY) or {})
        counts[node_id] = counts.get(node_id, 0) + 1
        return {**update, _ITERATION_KEY: counts}

    async def _attempt_node(
        self,
        node: NodeSpec,
        attempt: Callable[[], Awaitable[TaskResult]],
        *,
        task_id: str,
    ) -> TaskResult:
        """Run one node, retrying only when the topology asked for it.

        토폴로지가 요청한 만큼만 재시도합니다 (05 Retry Layering).

        **기본값 `retry: 0` 은 그대로 둔다**: agentd 가 이미 모델 호출을
        재시도하므로(#177), 노드 재시도가 그 위에 곱해진다 — 05 는 이것을
        "중복 주의" 로 명시한다. 기본을 켜면 모든 그래프가 그 곱을 떠안는다.
        """
        if node.retry <= 0:
            return await attempt()

        # 첫 시도 + retry 회 = 총 시도 횟수
        policy = replace(NODE_RETRY, max_attempts=node.retry + 1)
        return await retrying(
            policy,
            attempt,
            sleep=self._retry_sleep,
            graph=self._topology.name,
            node_id=node.id,
            task_id=task_id,
        )

    async def _cancel_quietly(self, node: NodeSpec, task: TaskRequest) -> None:
        """먼저 끊은 태스크의 취소를 best-effort 로 알린다.

        알리지 않으면 에이전트는 아무도 기다리지 않는 태스크를 끝까지 돌며 슬롯과 비용을 쓴다.
        취소 실패가 노드 실패의 원인(TO_003)을 가리지 않도록 경고만 남긴다.
        """
        if not isinstance(self._runtime, CancellableRuntime):
            return
        try:
            await asyncio.wait_for(self._runtime.cancel(node, task.task_id), CANCEL_TIMEOUT_S)
        except (AaestroError, TimeoutError) as err:
            log.warning(
                "node task cancel failed",
                graph=self._topology.name,
                run_id=task.run_id,
                node_id=node.id,
                task_id=task.task_id,
                error_code=err.code if isinstance(err, AaestroError) else ErrorCode.TO_003,
            )

    def _make_task(self, node: NodeSpec, state: dict[str, Any]) -> TaskRequest:
        """state 로부터 노드 태스크를 구성한다."""
        run_id = str(state.get("_run_id") or "run-unknown")
        trace_id = str(state.get("_trace_id") or run_id)
        scope = get_config().get("configurable", {}).get(TASK_SCOPE_KEY)
        passes = (state.get(_ITERATION_KEY) or {}).get(node.id, 0)
        # 범위를 받지 못한 실행 (run 구동기 밖의 직접 ainvoke) 은 합류시키지 않는다 — 결정적
        # 기본값이면 서로 다른 실행이 같은 id 로 앞선 결과를 받는다
        task_id = (
            str(uuid.uuid4())
            if scope is None
            else node_task_id(run_id, str(scope), node.id, passes)
        )
        task_input = extract_input(node, state, schema=self._schema)
        return TaskRequest(
            task_id=task_id,
            run_id=run_id,
            node_id=node.id,
            input=task_input,
            config=TaskConfig(
                timeout_s=node.timeout_s
                or (
                    self._node_timeout_s if node.decision is None else self._decision_node_timeout_s
                ),
                # 결정 노드는 LLM 을 부르지 않는다 — provider 는 에이전트의 spec.decision
                model=None if node.decision is not None else self._resolve_model(node),
            ),
            trace=TraceContext(trace_id=trace_id, graph=self._topology.name),
            decision=(
                DecisionAsk(question=node.decision.question) if node.decision is not None else None
            ),
        )

    def _resolve_model(self, node: NodeSpec) -> ModelConfig | None:
        """노드의 실효 모델을 해석한다 — 계층을 합친 결과가 모델이 아니면 GRAPH_002."""
        if self._models is None:
            return None
        try:
            return self._models(node)
        except ValidationError as err:
            # 계층 합성의 실패는 노드 실행 실패다 — pydantic 오류가 run 을 날것으로 터뜨리지 않게
            raise_detached(
                _graph_error(
                    ErrorCode.GRAPH_002,
                    "node model does not resolve to a valid model",
                    graph=self._topology.name,
                    node_id=node.id,
                    reason=field_problems(err)[0]["problem"],
                )
            )


def _ask_approval(node_id: str, kind: str, iteration: int, state: dict[str, Any]) -> dict[str, Any]:
    """승인 게이트에서 멈추고, 재개 답의 patch 를 돌려준다 — 값은 싣지 않는다 (#362)."""
    from langgraph.types import interrupt

    from aaestro.memory.recall import estimate_tokens

    # 필드마다 추정 토큰 수만 (예약 채널 제외)
    summary = {
        key: estimate_tokens(value) for key, value in state.items() if not key.startswith("_")
    }
    answer = interrupt(
        {"node_id": node_id, "kind": kind, "iteration": iteration, "summary": summary}
    )
    return dict((answer or {}).get("patch") or {})


def build_graph(
    topology: GraphTopology,
    runtime: NodeRuntime,
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    state_schema: type[BaseModel] | None = None,
    node_timeout_s: float = 300.0,
    decision_timeout_s: float = DEFAULT_DECISION_TIMEOUT_S,
    metrics: Metrics | None = None,
    retry_sleep: Callable[[float], Awaitable[None]] | None = None,
    control_overhead_s: float = CONTROL_OVERHEAD_S,
    models: ModelResolver | None = None,
    compactor: StateCompactor | None = None,
    delivery: DeliveryTarget | None = None,
) -> Any:
    """Build a runnable graph from a topology.

    토폴로지로부터 실행 가능한 그래프를 빌드합니다 (편의 함수).

    Args:
        topology: A validated topology.
        runtime: Node runtime used to invoke agents.
        checkpointer: Checkpointer attached to the compiled graph.
        state_schema: Optional pre-resolved state schema.
        node_timeout_s: Default per-node timeout.
        decision_timeout_s: 설정 ``decision.timeout_s`` — 결정 노드의 기본 timeout 은 이 값의 2배다.
        metrics: Optional metric registry for node latency.
        retry_sleep: Injected wait for node retries — 06 은 시간 의존 로직이
            테스트에서 실제로 자는 것을 금지합니다.
        control_overhead_s: 노드 timeout 위에 더 기다리는 여유 — agentd 의 ``TO_001``
            결과가 돌아올 틈이다.
        models: Resolves each node's model into ``TaskConfig.model`` — 생략하면 모델을
            싣지 않아 agentd 가 manifest 기본값을 쓴다.
        compactor: Compacts declared state fields when a mission re-enters a node
            over a cycle edge — 선언이 없는 그래프는 None 입니다.
        delivery: Where ``overflow: reference`` originals are kept — 없으면 그런 노드는
            ``GRAPH_001`` 로 실패합니다.

    Returns:
        The compiled graph.
    """
    builder = GraphBuilder(
        topology,
        runtime,
        state_schema=state_schema,
        node_timeout_s=node_timeout_s,
        decision_timeout_s=decision_timeout_s,
        retry_sleep=retry_sleep,
        metrics=metrics,
        control_overhead_s=control_overhead_s,
        models=models,
        compactor=compactor,
        delivery=delivery,
    )
    return builder.build(checkpointer=checkpointer)
