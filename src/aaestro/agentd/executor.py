"""Model call and tool execution loop.

agentd 의 실행 루프. 모델과 tool 사이를 오가며 태스크를 완수한다.

모델 provider 의 자체 재시도는 비활성화하고 이 계층이 단일 재시도 계층이 된다
(05 Retry Layering) — 두 계층이 겹치면 backoff 가 곱해진다.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter, OrderedDict
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Protocol, TypedDict

import structlog

from aaestro.agentd import compaction
from aaestro.agentd.compaction import Compaction, ConversationBudget
from aaestro.agentd.health import ModelHealth
from aaestro.agentd.messages import (
    AssistantTurn,
    Message,
    ToolCall,
    ToolOutcome,
    ToolTurn,
    UserTurn,
)
from aaestro.agentd.models import MODEL_RETRY_POLICIES, ModelChain, ModelLink
from aaestro.agentd.slots import lend_slot, release_slot
from aaestro.agentd.telemetry import (
    DIRECT_GRAPH,
    JOINED_EXECUTION,
    STATUS_CANCELED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_RATE_LIMITED,
    UNIT_STARTED,
)
from aaestro.artifacts.tool import ARTIFACT_READ_TOOL
from aaestro.core.agent import (
    DEFAULT_MAX_TURNS,
    DEFAULT_TOOL_TIMEOUT_S,
    MAX_MODEL_SWITCHES,
    MAX_PENDING_STEERS,
    MAX_SIGNAL_COUNT,
    MAX_SIGNAL_NAME_CHARS,
    MAX_STEER_BY_CHARS,
    MAX_STEER_CHARS,
    MAX_TOOL_FAILURE_CODES,
    SIGNAL_CODE_PATTERN,
    ModelSwitch,
    ModelUsage,
    SteerDropReason,
    SteerProblem,
    TaskCompaction,
    TaskKey,
    TaskPhase,
    TaskRequest,
    TaskResult,
    TaskSignals,
    check_steer,
    is_delivered_value,
)
from aaestro.core.decision import Band
from aaestro.core.errors import (
    AaestroError,
    AaestroErrorPayload,
    ErrorCategory,
    ErrorCode,
)
from aaestro.core.events import (
    CompactionEvent,
    DoneEvent,
    ErrorEvent,
    SteerEvent,
    TaskEvent,
    TokenEvent,
    ToolCallEvent,
    ToolResultEvent,
)
from aaestro.core.markers import (
    STEER_HEADER,
    TOOL_RESULT_TRUNCATED,
    UNTRUSTED_INSTRUCTIONS,
    defang,
)
from aaestro.core.skill import SkillContext
from aaestro.core.tools import (
    MCP_TASK_ID,
    UNKNOWN_TOOL,
    UNREGISTERED_TOOL_CODES,
    is_mcp_tool,
)
from aaestro.decision.uses import (
    NODE,
    TOOL_GATE,
    decide_node,
    filter_relevant,
    judge_tool_call,
    looks_like_instructions,
    recall_task_text,
    screen_memories,
)
from aaestro.memory.tool import MEMORY_SEARCH_TOOL, memory_search_spec
from aaestro.modules.boundary import (
    DELIVERY_NOTICE,
    PEER_DELIVERY_NOTICE,
    RECALL_FAILED_NOTICE,
    TASK_CONTEXT,
)
from aaestro.modules.skill_view import SKILL_VIEW_TOOL, SkillDocument
from aaestro.observability.logging import mask_secrets
from aaestro.protocols.a2a.tool import ASK_PEER_TOOL

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Iterable,
        Mapping,
        Sequence,
    )

    from aaestro.agentd.telemetry import ExecutorTelemetry
    from aaestro.core.errors import RetryPolicy
    from aaestro.core.manifest import ModelConfig
    from aaestro.core.skill import ArtifactStore
    from aaestro.decision.client import DecisionClient
    from aaestro.decision.uses import DecisionUses
    from aaestro.memory.recall import ScoredEntry

    RecallRefine = Callable[[Sequence[ScoredEntry]], Awaitable[Sequence[ScoredEntry]]]

    class TaskRecall(Protocol):
        """태스크 진입 시 1회 회상해 프롬프트에 붙일 텍스트를 만드는 콜러블.

        ``refine`` 은 회상 필터가 있을 때만 넘긴다 — 없으면 예전과 같은 호출이다.
        """

        async def __call__(self, task: TaskRequest, *, refine: RecallRefine = ...) -> str: ...


log = structlog.get_logger(__name__)


REMEMBERED_RESULTS: Final = 1024
"""멱등 캐시가 호출자마다 기억하는 완료 결과 수 — 넘치면 그 호출자의 오래된 것부터 잊는다.

상주 컨테이너는 수명이 길어 상한이 없으면 모든 태스크 결과(output 포함)를 끝까지 쥔다 (#315).
재시도 창(05 NETWORK_RETRY: 최대 30s × 3)에 드는 태스크 수보다 넉넉하면 된다.
"""


MEMORY_SPACES_TIMEOUT_S: Final = 5.0
"""space 참조 목록을 기다리는 상한 — 도구 설명의 편의라 태스크를 오래 붙잡지 않는다."""

GATE_BLOCK_LIMIT: Final = 2
"""한 태스크에서 같은 도구가 이만큼 막히면 이후 호출은 판정 없이 막는다 (02 Decision Hooks 3)."""


UNCERTAIN_OUTPUT: Final[Mapping[str, Any]] = {
    "value": None,
    "band": Band.UNCERTAIN.value,
    "probability": None,
    "distribution": None,
}
"""결정하지 못한 decision 태스크의 답 — provider unavailable · 마감 모두 (02 Decision Tasks 4)."""


def _model_status(err: BaseException) -> str:
    """실패를 05 의 status 어휘로 분류한다.

    rate limit 을 failed 로 뭉개면 ModelRateLimited 알림이 영원히 침묵한다 —
    05 status 표가 명시적으로 경고하는 상황이다.
    """
    if isinstance(err, AaestroError) and err.category is ErrorCategory.RATE_LIMIT:
        return STATUS_RATE_LIMITED
    return STATUS_FAILED


@dataclass(frozen=True)
class ModelResponse:
    """One model turn.

    모델의 한 턴. tool 호출이 없으면 태스크가 끝난 것으로 본다.
    """

    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    usage: ModelUsage = field(default_factory=ModelUsage)
    truncated: bool = False
    """출력 토큰 상한에서 끊긴 응답 — 내용도 tool 인자도 믿을 수 없다 (LLM_004 로 실패한다)."""
    raw: Any = None
    """provider 가 돌려준 assistant 내용 그대로 — 다음 턴에 **바꾸지 않고** 되돌려 보낸다.

    텍스트와 도구 호출만 다시 조립하면 provider 고유 블록(thinking 등)이 빠져, 도구를 부른 턴을
    이어갈 때 provider 가 거부하거나 추론 맥락을 잃는다."""

    @property
    def is_final(self) -> bool:
        """더 이상 tool 을 부르지 않는 최종 응답인지."""
        return not self.tool_calls


@dataclass(frozen=True)
class Steer:
    """An operator instruction waiting for the next turn boundary.

    턴 경계를 기다리는 운영자 지시 한 건. ``by`` 는 감사용이다 — 모델에는 가지 않는다.
    """

    text: str
    by: str
    steer_id: str | None = None
    on_applied: Callable[[int], None] | None = None
    """반영된 회차를 받는다 — 접수한 쪽 (agentd 의 개입 기록) 이 queued → applied 로 바꾼다."""
    on_dropped: Callable[[SteerDropReason], None] | None = None
    """반영되지 못한 이유를 받는다 — 지금은 turn 상한 (``turn_limit``) 만.

    태스크 종료 (``task_ended``) 는 접수한 쪽이 접는다."""


@dataclass(frozen=True)
class LoopProgress:
    """Where a running task's loop stands — what ``Executor.progress`` reports.

    진행 중 루프의 위치. ``turn`` 은 ``SteerEvent.turn`` 과 같은 0-based 회차다.
    """

    turn: int
    max_turns: int | None
    phase: TaskPhase
    last_tool: str | None
    pending: int
    max_pending: int = MAX_PENDING_STEERS
    compactions: int = 0
    last_compaction: TaskCompaction | None = None


@dataclass
class _SteerQueue:
    """실행 하나의 steer 대기열 — 어느 run 의 태스크인지와 루프의 위치를 함께 쥔다."""

    run_id: str
    pending: list[Steer] = field(default_factory=list)
    turn: int = 0
    max_turns: int | None = None
    phase: TaskPhase = TaskPhase.WAITING
    last_tool: str | None = None
    compactions: int = 0
    last_compaction: TaskCompaction | None = None

    def note_compactions(self, records: Iterable[Compaction]) -> None:
        """대화에 반영된 단계만 센다 — 실패한 단계는 스트림 이벤트와 같이 제외."""
        for record in records:
            if record.status != "completed":
                continue
            self.compactions += 1
            self.last_compaction = TaskCompaction(
                stage=record.stage,
                trigger=record.trigger,
                turn=record.turn,
                tokens_before=record.tokens_before,
                tokens_after=record.tokens_after,
            )


class Model(Protocol):
    """Model provider contract.

    모델 provider 계약. 실제 SDK 는 이 뒤에 감춰지고, 테스트는 FakeModel 로 대체한다.

    ``system`` 은 운영자 지시(promptset 의 ``system`` 템플릿)이고 ``messages`` 는 태스크
    입력·도구 결과가 쌓이는 대화다. 둘을 한 문자열로 합치면 도구 결과(신뢰하지 않는 입력)와
    시스템 지시가 같은 자리에 놓여, 03/09 의 "도구 결과·기억 속 지시를 시스템 지시로 승격하지
    않는다" 경계가 모델 입력에서 사라진다 (#308).
    """

    async def run(
        self, system: str, messages: Sequence[Message], tools: Sequence[Any]
    ) -> ModelResponse:
        """시스템 지시와 대화, tool 목록으로 한 턴을 실행한다."""
        ...


class ToolRegistry(Protocol):
    """Resolves a tool name to its callable.

    tool 이름을 실행 가능한 함수로 해석하는 계약. skillset tool 과 MCP tool 을
    한 곳에서 조회하되, 실패 시 출처에 맞는 에러 코드로 변환할 수 있어야 한다.
    """

    def timeout_for(self, name: str) -> float:
        """해당 tool 의 실행 상한."""
        ...

    async def call(self, name: str, arguments: Mapping[str, Any], ctx: SkillContext) -> Any:
        """tool 을 실행한다."""
        ...


@dataclass
class ExecutorConfig:
    """How the loop behaves — limits and retry policy.

    루프의 행동 규칙. 태스크별 값이 있으면 그쪽이 우선한다.

    재시도가 여기 있는 이유: 05 Retry Layering 은 모델 호출의 재시도 주체를
    agentd 로 규정한다. 즉 재시도는 이 루프의 **행동**이지 협력자가 아니다.
    `retry_sleep` 은 그 행동을 테스트에서 실제로 자지 않고 검증하기 위한
    이음매라 정책과 함께 움직인다 (06 Async 2).
    """

    max_turns: int = DEFAULT_MAX_TURNS
    tool_timeout_s: float = DEFAULT_TOOL_TIMEOUT_S
    retry_policies: tuple[RetryPolicy, ...] = ()
    """비어 있으면 재시도하지 않는다 — 조립하는 쪽이 켠다.

    ``Model`` 하나를 받았을 때만 쓴다. ``ModelChain`` 은 자기 정책을 들고 온다
    (선언의 ``retry``)."""
    retry_sleep: Callable[[float], Awaitable[None]] | None = None


@dataclass(frozen=True)
class ExecutorServices:
    """Optional collaborators — 미주입은 곧 "그 기능 없음" 이다.

    모두 같은 성질을 갖는다: 없으면 해당 기능이 조용히 꺼지고, 루프는
    그대로 돈다. 예컨대 `artifacts` 가 없으면 skill 이 `ctx.artifacts is None`
    을 받고, `telemetry` 가 없으면 집계가 무동작이다.

    기능이 붙을 때마다 생성자가 자라 13개까지 갔다 (#235). 함께 움직이는
    것들이라 한 묶음이다 — 조립하는 쪽은 켤 것만 고른다.
    """

    telemetry: ExecutorTelemetry | None = None
    recall: TaskRecall | None = None
    memory_spaces: Callable[[TaskRequest], Awaitable[Sequence[str]]] | None = None
    """태스크가 부를 수 있는 space 참조 — ``memory_search`` 설명에 싣는다 (#1324)."""
    artifacts: ArtifactStore | None = None
    output_keys: Callable[[TaskRequest], Sequence[str]] | None = None
    """태스크마다 다르다 — 같은 에이전트가 노드마다 다른 템플릿을 쓰고,
    계약은 그 템플릿에 붙어 있다 (#150)."""
    on_cleanup: Callable[[], None] | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    """실행 맥락 블록의 날짜 출처 — 테스트가 고정 시각을 주입한다 (06 Async 2)."""
    chains: Callable[[ModelConfig], ModelChain] | None = None
    """태스크가 실어 온 모델 선언(``TaskConfig.model``)으로 체인을 만든다.

    없으면 그 선언을 쓸 수 없다 — 기본 체인으로 돌고 WARN 을 남긴다."""
    decision: DecisionClient | None = None
    """결정 provider 클라이언트 (#595) — 배선이라 리로드가 바꾸지 않는다 (02 Hot Reload).
    회상 필터 · 입력 판별 (#596) 은 ``ModuleBinding.decision_uses`` 와 둘 다 있을 때만 돈다.
    도구 게이트 (#597) 는 클라이언트가 없으면 게이트의 ``unavailable`` 선언을 따른다."""


def _tool_error(
    name: str, task: TaskRequest, agent: str, err: BaseException, *, message: str | None = None
) -> AaestroError:
    """tool 실패를 출처에 맞는 코드로 변환한다.

    skillset tool 은 ``SKILL_001``, MCP tool 은 ``MCP_003`` — 출처가 다르면
    재시도·알림 전략도 다르기 때문이다 (05 Layer Rules).
    """
    if isinstance(err, AaestroError):
        return err

    is_mcp = is_mcp_tool(name)
    return AaestroError(
        category=ErrorCategory.MCP if is_mcp else ErrorCategory.MODULE,
        code=ErrorCode.MCP_003 if is_mcp else ErrorCode.SKILL_001,
        message=message or f"tool call failed: {name}",
        agent=agent,
        task_id=task.task_id,
        details={"tool": name},
    )


@dataclass
class _ModelWatch:
    """태스크 하나의 모델 호출이 마감으로 잘렸는지 — 사용자 취소와 가르기 위해 execute 가 본다."""

    cut: bool = False


# 도구가 직접 던진 AaestroError 의 코드는 무엇이든 될 수 있다 — 신호 계약 밖의 코드는 세지 않는다
_ERROR_CODE = re.compile(SIGNAL_CODE_PATTERN)


@dataclass
class _UsageTally:
    """태스크 하나가 지금까지 쓴 토큰과 신호 — 취소 · 예외로 루프가 끊겨도 바깥이 읽는다.

    루프의 지역 변수는 TO_001 (wait_for 취소) 처럼 반환 없이 끝나는 경로에서 사라진다.
    신호는 상한에서 멈춘다 — 상한 때문에 태스크를 실패시키지 않는다 (#1093).
    """

    usage: ModelUsage = field(default_factory=ModelUsage)
    tool_failures: dict[str, int] = field(default_factory=dict)
    model_switches: list[ModelSwitch] = field(default_factory=list)

    def tool_failed(self, code: str) -> None:
        if code in self.tool_failures:
            self.tool_failures[code] = min(self.tool_failures[code] + 1, MAX_SIGNAL_COUNT)
        elif len(self.tool_failures) < MAX_TOOL_FAILURE_CODES and _ERROR_CODE.fullmatch(code):
            self.tool_failures[code] = 1

    def switched(self, link: ModelLink) -> None:
        if len(self.model_switches) >= MAX_MODEL_SWITCHES or not (link.provider and link.name):
            return
        # 매니페스트는 이름 길이를 묶지 않는다 — 자르면 실제와 다른 이름이 남으므로 버린다
        if max(len(link.provider), len(link.name)) > MAX_SIGNAL_NAME_CHARS:
            return
        self.model_switches.append(ModelSwitch(provider=link.provider, name=link.name))

    def signals(self) -> TaskSignals:
        return TaskSignals(
            tool_failures=dict(self.tool_failures), model_switches=tuple(self.model_switches)
        )


_MODEL_WATCH: ContextVar[_ModelWatch | None] = ContextVar("aaestro_model_watch", default=None)
"""wait_for 가 만든 자식 태스크도 같은 객체를 본다 — 컨텍스트는 복사돼도 값은 공유된다."""


@dataclass(frozen=True)
class ModuleBinding:
    """What the executor takes from modules — the unit a reload swaps (#274).

    모듈에서 온 것 네 가지를 한 묶음으로 둔다. 태스크는 시작할 때 이것을 **한 번** 잡고
    끝까지 쓴다: 도중에 갈아 끼우면 한 태스크 안에서 프롬프트는 옛 템플릿, 도구는 새 목록이
    섞인다 (02 Hot Reload — 신규 태스크부터 적용).
    """

    tools: ToolRegistry
    render: Callable[[TaskRequest], Awaitable[str]]
    tool_schemas: tuple[Any, ...] = ()
    output_keys: Callable[[TaskRequest], Sequence[str]] | None = None
    system: str = ""
    """운영자 지시 — promptset 의 ``system`` 템플릿. 태스크 입력과 섞지 않고 따로 보낸다 (#308)."""
    degraded: tuple[str, ...] = ()
    """기동(또는 리로드) 때 뜨지 못한 optional MCP 서버 — health 가 degraded 로 보고한다."""
    decision_uses: DecisionUses | None = None
    """decisionset 으로 해석한 결정 모델 쓰임 — 모듈이라 리로드가 다시 만든다 (#596)."""
    skills: frozenset[str] = frozenset()
    """선언된 skillpack 의 skill 이름 — ``skill_view`` 메트릭 라벨은 이 안의 이름만 쓴다 (#1025)."""


class Executor:
    """Runs a task through the model/tool loop.

    태스크를 모델·tool 루프로 실행한다.
    """

    # decision 태스크의 decide 분기가 있다 — agentd 서버가 없는 실행기의 decision 태스크를 막는 기준
    decides = True

    def __init__(
        self,
        *,
        agent: str,
        model: Model | ModelChain,
        tools: ToolRegistry,
        render: Callable[[TaskRequest], Awaitable[str]],
        tool_schemas: Sequence[Any] = (),
        config: ExecutorConfig | None = None,
        services: ExecutorServices | None = None,
        system: str = "",
        display_name: str | None = None,
    ) -> None:
        self._agent = agent
        # 맥락 블록에만 싣는 이름 — 표시 이름이 없으면 키 그대로라 블록이 바이트 동일하다 (#1134)
        self._label = f"{defang(display_name)} ({agent})" if display_name else agent
        self._config = config or ExecutorConfig()
        # 단일 Model 은 라벨 없는 링크 하나짜리 체인 — 텔레메트리는 생성자 기본 라벨을 쓴다
        self._chain = (
            model
            if isinstance(model, ModelChain)
            else ModelChain(
                links=(ModelLink(model=model, provider="", name=""),),
                retry_policies=self._config.retry_policies,
            )
        )
        self._services = services or ExecutorServices()
        # health 는 provider 를 부르지 않고 최근 호출 결과로 판정한다 (#311)
        self.model_health = ModelHealth()
        self._binding = ModuleBinding(
            tools=tools,
            render=render,
            tool_schemas=tuple(tool_schemas),
            output_keys=self._services.output_keys,
            system=system,
        )
        # 멱등성: 완료된 태스크는 같은 결과를 돌려준다 (재시도/재개 시나리오).
        # 키는 id 만이 아니라 보낸 쪽까지다 — id 는 보낸 쪽이 고르므로, peer 가 남의 id 로
        # 남의 결과를 받거나 남의 재시도가 받을 결과를 먼저 심으면 안 된다 (#400)
        # 기억은 호출자마다 따로 센다 — 한 칸을 나누면 한 호출자가 보낸 태스크 수가 남의 결과를
        # 밀어내 그 재시도가 다시 돈다 (#416). 호출자 수는 입구의 allowlist 가 묶는다
        self._completed: dict[str | None, OrderedDict[TaskKey, TaskResult]] = {}
        # 진행 중인 실행 — 같은 키의 동시 호출은 새로 돌지 않고 이것을 기다린다 (#416)
        self._running: dict[TaskKey, asyncio.Future[TaskResult]] = {}
        # 진행 중 태스크의 steer 대기열. 키는 루프 진입 때 생기고 종료(완료·실패·취소·timeout) 때
        # 지워진다 — invoke 를 넘어 남는 상태가 아니다 (02 Statelessness). 락은 없다: 넣기와
        # 꺼내기 모두 await 없이 끝나므로 이벤트 루프 안에서 원자적이다.
        # 키는 _completed 와 같은 (호출자, task_id) — 운영자 steer 는 Control API 공간의 태스크에만
        # 닿고, peer 가 같은 id 로 보낸 태스크의 대기열과 섞이지 않는다 (03 A2A Client Rules 8)
        self._steers: dict[TaskKey, _SteerQueue] = {}
        # drain 이 시작됐다 — 합류 대기 뒤 새 실행을 시작하지 않는다 (02 Lifecycle Rule 4)
        self._draining = False

    @property
    def decision(self) -> DecisionClient | None:
        """결정 provider 클라이언트 — health 가 circuit 상태를 본다."""
        return self._services.decision

    @property
    def artifacts(self) -> Any:
        """artifact 스코프 묶음 — health 가 쓸 수 없는 스코프를 본다."""
        return self._services.artifacts

    @property
    def binding(self) -> ModuleBinding:
        """지금 새 태스크가 잡을 모듈 묶음."""
        return self._binding

    @property
    def tool_schemas(self) -> list[Any]:
        """모델과 peer 에게 광고하는 도구 — 실행할 수 있는 것만."""
        return list(self._binding.tool_schemas)

    def rebind(self, binding: ModuleBinding) -> None:
        """Swap the module binding for tasks that start from now on.

        진행 중인 태스크는 시작할 때 잡은 묶음으로 끝까지 간다. 교체는 참조 하나의 대입이라
        이벤트 루프 안에서 원자적이다.
        """
        self._binding = binding

    def progress(self, key: TaskKey) -> LoopProgress | None:
        """Report where the running task's loop stands, or None if its queue is not open.

        진행 중 루프의 위치 — 창구가 열리지 않았으면 (아직 시작 전 · 끝남 · decision 태스크) None.
        창구는 먼저 시작한 실행의 것이다 (``_open_steers``).
        """
        queue = self._steers.get(key)
        if queue is None:
            return None
        return LoopProgress(
            turn=queue.turn,
            max_turns=queue.max_turns,
            phase=queue.phase,
            last_tool=queue.last_tool,
            pending=len(queue.pending),
            compactions=queue.compactions,
            last_compaction=queue.last_compaction,
        )

    async def steer(
        self,
        task_id: str,
        text: str,
        *,
        by: str,
        caller: str | None = None,
        steer_id: str | None = None,
        on_applied: Callable[[int], None] | None = None,
        on_dropped: Callable[[SteerDropReason], None] | None = None,
    ) -> None:
        """Queue an operator instruction for a running task's next turn boundary.

        진행 중인 태스크의 다음 턴 경계에 넣을 운영자 지시를 대기열에 올립니다.

        **접수이지 반영이 아닙니다.** 지시는 턴 경계 — tool 결과가 붙은 직후, 또는 최종 응답 직후
        (한 턴 더 돈다) — 에만 대화에 들어갑니다. 모델 호출 도중에는 끼어들지 않고, turn 상한이나
        태스크 종료로 반영되지 못하면 WARN 으로 남습니다. 반영 시점은 ``SteerEvent`` 가 알립니다.

        Args:
            task_id: The running task to steer.
            text: The instruction. 본문은 로그에 남기지 않습니다 (길이만).
            by: Who issued it — 감사용으로 로그와 이벤트에 남습니다.
            caller: The task's confirmed A2A caller — ``None`` 은 Control API 공간이다.
                peer 태스크는 agentd 가 ref 로 가리킨 경우에만 이것으로 닿는다.
            steer_id: The caller's id for this steer — 로그와 ``SteerEvent`` 에 실린다.
            on_applied: Called with the turn when the steer enters the conversation.
            on_dropped: Called with the reason when the turn limit leaves no turn to apply it.

        Raises:
            AaestroError: NOT_FOUND/``NF_001`` if the task is not running here (끝났거나
                모르는 태스크), VALIDATION/``VAL_002`` if the text or ``by`` is empty or too
                long, or too many instructions are already waiting.
        """
        queue = self._steers.get(TaskKey(caller=caller, task_id=task_id))
        if queue is None:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message=f"no in-flight task: {task_id}",
                agent=self._agent,
                task_id=task_id,
            )
        pending = queue.pending
        check_steer(text, by, waiting=len(pending), agent=self._agent, task_id=task_id)
        pending.append(
            Steer(
                text=text,
                by=by,
                steer_id=steer_id,
                on_applied=on_applied,
                on_dropped=on_dropped,
            )
        )
        log.info(
            "steer queued",
            agent=self._agent,
            task_id=task_id,
            run_id=queue.run_id,
            steer_id=steer_id,
            steered_by=by,
            text_chars=len(text),
            pending=len(pending),
        )

    async def execute(self, task: TaskRequest) -> TaskResult:
        """Run a task to completion.

        태스크를 완수합니다. 실패는 예외가 아니라 ``TaskResult`` 로 보고하므로
        데몬이 죽지 않습니다 — 단 취소는 그대로 전파됩니다.

        같은 키로 진행 중인 실행이 있으면 그 결과를 기다립니다. 그 실행이 이유와 무관하게 취소되면
        기다리던 쪽은 처음부터 다시 실행합니다 (의도된 동작, #416). drain 중이면 다시 실행하지 않고
        ``canceled`` 로 끝납니다 (#796).

        Args:
            task: The task to run.

        Returns:
            The task result, successful or failed.
        """
        joined = await self._join(task)
        if isinstance(joined, TaskResult):
            return joined
        task, key = joined, task.key

        owned: asyncio.Future[TaskResult] = asyncio.get_running_loop().create_future()
        self._running[key] = owned
        try:
            result = await self._execute(task)
        except BaseException:
            owned.cancel()
            raise
        finally:
            del self._running[key]
        owned.set_result(result)
        return result

    def begin_drain(self) -> None:
        """drain 시작 — 앞선 실행이 취소된 합류 대기는 다시 실행하지 않고 canceled 로 끝난다."""
        self._draining = True

    def record_canceled(self, task: TaskRequest, *, duration_s: float) -> None:
        """취소로 끝난 실행 단위를 센다 — 실행은 취소를 전파만 하고 결과로 세지 않는다."""
        if self._services.telemetry is not None:
            self._services.telemetry.task_finished(
                status=STATUS_CANCELED, duration_s=duration_s, graph=task.trace.graph
            )

    def record_failed(self, task: TaskRequest, *, duration_s: float) -> None:
        """실행하지 못하고 마감으로 실패한 단위를 센다 — 실행이 결과로 세지 못하는 거절 (#865)."""
        if self._services.telemetry is not None:
            self._services.telemetry.task_finished(
                status=STATUS_FAILED, duration_s=duration_s, graph=task.trace.graph
            )

    def answer_undecided(self, task: TaskRequest, *, duration_s: float | None) -> TaskResult:
        """Answer a decision task that ran out of time as uncertain, not as a failure.

        마감 때문에 결정을 내지 못한 decision 태스크의 답 (#912) — ``duration_s`` 가 있으면
        completed 로 한 번 센다 (합류한 단위는 None — 결과는 앞선 실행이 센다).
        """
        result = self._undecided(task)
        if duration_s is not None:
            self._record_task(result, task=task, duration_s=duration_s)
        return result

    def _undecided(self, task: TaskRequest) -> TaskResult:
        """provider unavailable 과 같은 모양 · 메트릭 (reason=timeout) 의 uncertain 답."""
        # 늦은 import — executor 의 import 그래프를 늘리지 않는다 (bootstrap 과 같다)
        from aaestro.decision.client import REASON_TIMEOUT

        assert task.decision is not None  # noqa: S101 — 호출자가 본다
        log.warning(
            "decision task deadline reached, answering uncertain",
            agent=self._agent,
            task_id=task.task_id,
            decision_use=NODE,
            question=task.decision.question,
        )
        client = self._services.decision
        if client is not None and client.metrics is not None:
            client.metrics.counter("aaestro_decision_unavailable_total").labels(
                agent=client.agent, provider=client.provider_kind, reason=REASON_TIMEOUT
            ).inc()
        return TaskResult.completed(task, output=dict(UNCERTAIN_OUTPUT))

    def _unrun_timeout(self, task: TaskRequest, started: float) -> TaskResult:
        """칸을 되잡다 · 대기 뒤 마감이 지났다 — 실행되지 않은 이 단위의 TO_001 을 한 번 센다."""
        duration_s = asyncio.get_running_loop().time() - started
        if task.decision is not None:
            return self.answer_undecided(task, duration_s=duration_s)
        self.record_failed(task, duration_s=duration_s)
        return TaskResult.failed(task, self._timeout_error(task))

    def _refuse_rerun(self, task: TaskRequest, started: float) -> TaskResult:
        """drain 중이라 다시 실행하지 않는다 — 칸을 놓고 canceled 로 한 번 센다 (#796).

        실행되지 않은 이 단위의 결과는 이쪽이 낸다 — 합류 표시가 켜져 있어 서버는 다시 세지 않는다.
        """
        release_slot()
        self.record_canceled(task, duration_s=asyncio.get_running_loop().time() - started)
        return TaskResult.canceled(task)

    async def _join(self, task: TaskRequest) -> TaskResult | TaskRequest:
        """같은 키의 앞선 실행에 합류하거나 기억한 결과를 찾는다 — execute 와 stream 공용.

        결과가 있으면 (합류 · 기억 · 대기 중 마감) 그것을, 없으면 이쪽이 실행할 태스크를 돌려준다
        — 기다렸다면 남은 마감만 실은 사본이다.
        """
        key = task.key
        # 합류 대기도 태스크 마감 안이다 — 옛 실행의 정리 시간이 마감 밖에서 흐르지 않게 (#416)
        deadline = asyncio.get_running_loop().time() + task.config.timeout_s
        # canceled 의 duration 은 칸 대기를 포함한다 — 서버가 단위 시작 시각을 실었으면 그것부터
        started = UNIT_STARTED.get()
        if started is None:
            started = asyncio.get_running_loop().time()
        waited = False
        while (running := self._running.get(key)) is not None:
            waited = True
            JOINED_EXECUTION.set(True)  # 결과는 앞선 실행이 센다 — 다시 실행하게 되면 끈다
            try:
                # 합류 대기는 칸을 쥐지 않는다 — 다시 실행할 때만 되잡는다 (#754)
                async with lend_slot():
                    try:
                        # 기다리는 쪽의 취소가 앞선 실행을 끊지 않게 — 그 실행은 그 호출자의 것
                        async with asyncio.timeout_at(deadline):
                            result = await asyncio.shield(running)
                    except TimeoutError:
                        result = (
                            self._undecided(task)
                            if task.decision is not None
                            else TaskResult.failed(task, self._timeout_error(task))
                        )
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        if current is not None and current.cancelling():
                            raise
                        if self._draining and self._running.get(key) is None:
                            # 칸을 되잡기 전에 끝낸다 — drain 이 칸 대기를 기다리지 않게
                            return self._refuse_rerun(task, started)
                        # 앞선 실행이 취소됐다 — 취소를 물려받지 않고 다시 본다. 이유가 /cancel
                        # 이 아니어도 (앞선 호출자가 떠남) 같다: 처음부터 다시 실행한다 (#416)
                        continue
                    release_slot()  # 결과를 받았다 — 되잡지 않는다
                    return result
            except AaestroError:
                # 다시 실행하려 칸을 되잡다 마감이 지났다
                return self._unrun_timeout(task, started)
        remembered = self._completed.get(task.caller)
        cached = remembered.get(key) if remembered is not None else None
        if cached is not None:
            return cached
        if not waited:
            return task
        if self._draining:
            # 칸을 되잡는 사이 drain 이 시작됐다 — 칸을 쥔 채 새 실행을 시작하지 않는다
            return self._refuse_rerun(task, started)
        JOINED_EXECUTION.set(False)  # 앞선 실행이 취소됐다 — 이제 이쪽이 실행을 소유한다
        # 대기 뒤 실행은 남은 마감만 쓴다 — 합쳐서 config.timeout_s 다
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return self._unrun_timeout(task, started)
        config = task.config.model_copy(update={"timeout_s": remaining})
        return task.model_copy(update={"config": config})

    async def _execute(self, task: TaskRequest) -> TaskResult:
        started = time.perf_counter()
        watch = _ModelWatch()
        tally = _UsageTally()
        watching = _MODEL_WATCH.set(watch)
        undecided = False
        try:
            # expired() 로 태스크 마감과 안에서 올라온 TimeoutError 를 가른다 (stream 과 같은 의미)
            deadline = asyncio.timeout(task.config.timeout_s)
            async with deadline:
                result = await self._run(task, tally)
        except TimeoutError as err:
            if not deadline.expired():
                result = TaskResult.failed(
                    task,
                    self._unexpected_failure(task, err),
                    usage=tally.usage,
                    signals=tally.signals(),
                )
            elif task.decision is not None:
                result = self._undecided(task)
                undecided = True
            else:
                if watch.cut:
                    # 모델이 태스크 마감까지 답하지 않았다 — health 가 그것을 봐야 한다
                    self.model_health.failed(ErrorCode.TO_001)
                result = TaskResult.failed(
                    task, self._timeout_error(task), usage=tally.usage, signals=tally.signals()
                )
        except asyncio.CancelledError:
            # 취소는 협조적 종료다 — 결과로 삼키지 않고 전파한다 (정리는 루프가 한 번 한다)
            raise
        except AaestroError as err:
            result = TaskResult.failed(task, err, usage=tally.usage, signals=tally.signals())
        except Exception as err:
            # 모델 provider 예외가 새어나가면 데몬이 죽는다 — tool 쪽은 이미
            # _tool_error 가 변환하는데 모델 쪽만 빠져 있었다
            result = TaskResult.failed(
                task,
                self._unexpected_failure(task, err),
                usage=tally.usage,
                signals=tally.signals(),
            )
        finally:
            _MODEL_WATCH.reset(watching)

        duration_s = time.perf_counter() - started
        self._record_task(result, task=task, duration_s=duration_s)
        self._log_outcome(task, error=result.error, usage=result.usage, duration_s=duration_s)

        # 재시도 가능한 실패를 캐싱하면 이 계층이 유일한 재시도 계층인데도
        # 재시도가 영원히 무효화된다 — 성공과 영구 실패만 기억한다. 마감 uncertain 은
        # 판정이 아니라 시간 부족이라 같은 키의 재호출이 다시 결정하게 남기지 않는다 (#912)
        if not undecided and (result.error is None or not result.error.retryable):
            self._remember(task.key, result)
        return result

    def _timeout_error(self, task: TaskRequest) -> AaestroError:
        return AaestroError(
            category=ErrorCategory.TIMEOUT,
            code=ErrorCode.TO_001,
            message="task timeout exceeded",
            agent=self._agent,
            task_id=task.task_id,
            retryable=True,
        )

    def _remember(self, key: TaskKey, result: TaskResult) -> None:
        remembered = self._completed.setdefault(key.caller, OrderedDict())
        remembered[key] = result
        while len(remembered) > REMEMBERED_RESULTS:
            remembered.popitem(last=False)

    def _log_outcome(
        self,
        task: TaskRequest,
        *,
        error: AaestroErrorPayload | None,
        usage: ModelUsage | None,
        duration_s: float,
    ) -> None:
        """태스크 종료를 로그로 남긴다 — 실패는 ERROR (05 Log Levels).

        실패를 ``TaskResult`` 로만 돌려주면 데몬은 살지만 원인이 컨테이너 로그에서 사라진다:
        호출자는 코드만 받고, 피호출자 쪽에는 무엇이 실패했는지 남지 않는다 (#290).
        """
        fields: dict[str, Any] = {
            "agent": self._agent,
            "task_id": task.task_id,
            "run_id": task.run_id,
            "graph": task.trace.graph or DIRECT_GRAPH,
            "duration_ms": int(duration_s * 1000),
        }
        if task.node_id is not None:
            fields["node_id"] = task.node_id
        if error is not None:
            log.error(
                "agent task failed",
                status=STATUS_FAILED,
                error_code=error.code,
                retryable=error.retryable,
                error_message=error.message,
                input_tokens=usage.input_tokens if usage else 0,
                output_tokens=usage.output_tokens if usage else 0,
                **fields,
            )
            return
        log.info(
            "agent task completed",
            status=STATUS_COMPLETED,
            input_tokens=usage.input_tokens if usage else 0,
            output_tokens=usage.output_tokens if usage else 0,
            **fields,
        )

    def _record_task(self, result: TaskResult, *, task: TaskRequest, duration_s: float) -> None:
        """태스크 종료를 메트릭에 남긴다 — telemetry 미주입 시 무동작."""
        if self._services.telemetry is None:
            return
        self._services.telemetry.task_finished(
            status=result.status.value, duration_s=duration_s, graph=task.trace.graph
        )

    def _shape_output(
        self, content: str, task: TaskRequest, binding: ModuleBinding
    ) -> dict[str, Any]:
        """Build the task output from the model's final response.

        선언된 키가 없으면 기존대로 ``{"content": ...}`` 하나입니다.

        선언이 있으면 응답을 JSON 으로 읽어 그 키들만 옮깁니다 — 여분 키는
        버립니다 (선언되지 않은 값이 state 로 흘러가면 02 Rule 5 의 출력
        규율이 깨집니다).

        Raises:
            AaestroError: MODEL/``LLM_004`` if the response is not JSON or a
                declared key is missing — 조용히 빈 출력으로 떨어지면 그래프가
                다음 노드에서야 GRAPH_003 으로 실패해 원인이 멀어집니다.
        """
        keys = tuple(binding.output_keys(task)) if binding.output_keys else ()
        if not keys:
            return {"content": content}

        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as err:
            raise self._output_error("model response is not json", content, keys) from err

        if not isinstance(parsed, dict):
            raise self._output_error("model response is not a json object", content, keys)

        missing = [key for key in keys if key not in parsed]
        if missing:
            raise self._output_error(f"declared output keys missing: {missing}", content, keys)

        return {key: parsed[key] for key in keys}

    def _truncated_error(self, task: TaskRequest, response: ModelResponse) -> AaestroError:
        """토큰 상한에서 잘린 응답 — 잘린 산출물 병합 · 잘린 tool 인자 실행을 막는다."""
        log.warning(
            "model output truncated at the token limit",
            agent=self._agent,
            task_id=task.task_id,
            model=response.usage.model,
            output_tokens=response.usage.output_tokens,
        )
        return AaestroError(
            category=ErrorCategory.MODEL,
            code=ErrorCode.LLM_004,
            message="model output truncated at the token limit",
            agent=self._agent,
            task_id=task.task_id,
            retryable=False,
            details={"tool_calls_dropped": len(response.tool_calls)},
        )

    def _output_error(self, message: str, content: str, keys: Sequence[str]) -> AaestroError:
        """출력 계약 위반 — 모델 출력은 싣지 않고 길이만 남긴다 (#412)."""
        return AaestroError(
            category=ErrorCategory.MODEL,
            code=ErrorCode.LLM_004,
            message=message,
            agent=self._agent,
            details={"declared": ",".join(keys), "content_chars": len(content)},
        )

    async def _opening(self, task: TaskRequest, binding: ModuleBinding) -> UserTurn:
        """Build the task-entry user turn, recalling memory once.

        09 Context Assembly 의 구성을 따릅니다: ``system(promptset)`` 은 따로 가고, 여기는
        ``task input + recalled memory`` 입니다. 회상 기억은 태스크 입력과 **다른 블록**으로
        싣습니다 — 과거 산출물이 현재 지시처럼 읽히지 않게 (09 Rule 6).

        회상은 **태스크당 1회**입니다 — tool loop 가 N 턴 돌아도 다시 검색하지 않습니다 (09 Rule 7).
        추가 탐색은 모델이 ``memory_search`` 를 명시 호출합니다.

        회상이 실패하면 회상 없이 진행하고 안내를 둡니다 (#1305). 프레임워크 안내는 맥락 블록 바로
        뒤 · 렌더 앞입니다 — 시스템 지시가 진짜라고 말하는 자리입니다 (#1316).

        Raises:
            AaestroError: ``MEM_001`` if recall is denied — 권한이 어긋난 채 조용히 돌지 않게.
                판정 불가 (``ACC_002``) 는 거부가 아니라 회상 실패다 (#1319).
        """
        today = self._services.clock().astimezone(UTC).date().isoformat()
        head = TASK_CONTEXT.format(agent=self._label, date=today, turns=self._max_turns(task))
        prompt = await binding.render(task)
        # 치환이 없으면 parts 가 바이트 단위로 같다 (#372)
        substituted = sum(1 for value in task.input.values() if is_delivered_value(value))
        notices: tuple[str, ...] = ()
        if substituted:
            notices = (DELIVERY_NOTICE.format(count=substituted),)
        if self._services.recall is None:
            return UserTurn(parts=(head, *notices, prompt))

        refine = self._recall_refine(task, binding)
        current = asyncio.current_task()
        before = current.cancelling() if current is not None else 0
        failure: Exception | None = None
        try:
            if refine is None:
                context = await self._services.recall(task)
            else:
                context = await self._services.recall(task, refine=refine)
        except Exception as err:  # noqa: BLE001 — 회상은 선택 단계다. 취소 · 마감은 잡히지 않는다
            failure = err
        # 회상이 취소 · 마감을 다른 예외로 가리거나 삼키고 정상 반환해도 취소는 잃지 않는다 — 여기서
        # 진행하면 마감 없는 태스크가 된다
        if current is not None and current.cancelling() > before:
            raise asyncio.CancelledError from failure
        if failure is not None:
            if isinstance(failure, AaestroError) and failure.code == ErrorCode.MEM_001:
                raise failure
            notices += self._recall_skipped(task, binding, failure)
            context = ""
        if not context:
            return UserTurn(parts=(head, *notices, prompt))
        # 순서는 맥락 블록 → 안내 → 렌더 → 회상이다: 프레임워크가 쓴 글이 데이터보다 앞서고, 렌더
        # 맨 앞의 진짜 경계 안내보다 회상 기억이 앞서지 않는다 — 기억이 앞이면 기억 속 위조 안내가
        # 시스템 지시가 가리키는 안내 자리를 차지한다
        return UserTurn(parts=(head, *notices, prompt, context))

    def _recall_refine(self, task: TaskRequest, binding: ModuleBinding) -> RecallRefine | None:
        """회상 필터 → 회상 기억의 입력 판별 (09 Context Assembly 1 · 6).

        provider 와 둘 중 하나의 선언이 있을 때만 콜백을 만든다. 없으면 원래 경로다 (01 원칙 2).
        """
        client = self._services.decision
        uses = binding.decision_uses
        if client is None or uses is None:
            return None
        relevance, screen = uses.recall_filter, uses.memory_screen
        if relevance is None and screen is None:
            return None

        async def refine(hits: Sequence[ScoredEntry]) -> Sequence[ScoredEntry]:
            if relevance is not None:
                try:
                    kept = await filter_relevant(
                        client,
                        relevance,
                        # 회상 질의와 같은 글 — 렌더된 프롬프트가 아니라 태스크 입력이다
                        task_text=recall_task_text(task.input),
                        memories=[hit.entry.content for hit in hits],
                        task_id=task.task_id,
                        keep_uncertain=uses.keep_uncertain,
                    )
                    hits = [hit for hit, keep in zip(hits, kept, strict=True) if keep]
                except Exception as err:
                    # 결정 계층의 결함으로 회상 전체를 잃지 않게 — 원래 경로로
                    self._decision_use_failed(task, "recall_filter", err)
            if screen is None:
                return hits
            try:
                flagged = await screen_memories(
                    client,
                    screen,
                    memories=[hit.entry.content for hit in hits],
                    refs=[(hit.entry.entry_id, hit.space) for hit in hits],
                    task_id=task.task_id,
                )
                # 판별은 신호다 — 기억은 버리지 않고 act 인 것만 표시한다 (02 Hooks 4)
                return [
                    replace(hit, flagged=True) if flag else hit
                    for hit, flag in zip(hits, flagged, strict=True)
                ]
            except Exception as err:
                self._decision_use_failed(task, "memory_screen", err)
                return hits

        return refine

    async def _screened(
        self, outcome: ToolOutcome, call: ToolCall, task: TaskRequest, binding: ModuleBinding
    ) -> ToolOutcome:
        """입력 판별 — act 면 결과 앞에 표시 줄을 붙인다. 본문은 그대로 간다 (02 Hooks 4)."""
        client = self._services.decision
        uses = binding.decision_uses
        if client is None or uses is None or uses.input_screen is None:
            return outcome
        try:
            flagged = await looks_like_instructions(
                client,
                uses.input_screen,
                text=outcome.content,
                task_id=task.task_id,
                tool=call.name,
            )
        except Exception as err:
            # 도구는 이미 실행됐다 — 호출 실패로 읽히면 부수효과 도구가 다시 불린다 (Loop Rule 8)
            self._decision_use_failed(task, "input_screen", err, tool=call.name)
            return outcome
        if not flagged:
            return outcome
        # defang 뒤에 붙인다 — 진짜 표시가 무력화되지 않게
        return replace(outcome, content=f"{UNTRUSTED_INSTRUCTIONS}\n{outcome.content}")

    async def _gate(
        self, call: ToolCall, task: TaskRequest, binding: ModuleBinding, blocks: Counter[str]
    ) -> str | None:
        """도구 게이트 — 막으면 사유, 실행하면 ``None`` (02 Decision Hooks 2 · 3).

        같은 도구가 이 태스크에서 두 번 막히면 이후 호출은 묻지 않고 막는다. 사유는 고정 문구다 —
        인자 · 입력 값을 싣지 않는다. 막힌 호출은 실행되지 않았으므로 tool 메트릭에 세지 않는다.
        """
        uses = binding.decision_uses
        gate = uses.gate_for(call.name) if uses is not None else None
        if gate is None:
            return None
        fields = {"agent": self._agent, "task_id": task.task_id, "decision_use": TOOL_GATE}
        fields |= {"question": gate.bound.question.name, "tool": call.name}
        if blocks[call.name] >= GATE_BLOCK_LIMIT:
            reason = "tool blocked repeatedly in this task"
        else:
            band: Band | None = None
            client = self._services.decision
            if client is not None:
                try:
                    band = await judge_tool_call(
                        client,
                        gate,
                        task_input=task.input,
                        tool=call.name,
                        arguments=call.arguments,
                        task_id=task.task_id,
                    )
                except Exception as err:
                    # 결정 계층의 결함 — unavailable 로 읽는다 (01 원칙 2)
                    self._decision_use_failed(task, TOOL_GATE, err, tool=call.name)
            if band is None:
                if not gate.block_unavailable:
                    log.warning("tool gate unavailable, running the call", **fields)
                    return None
                reason = "decision model unavailable"
            elif band is Band.ACT or (band is Band.UNCERTAIN and not gate.block_uncertain):
                return None
            else:
                reason = f"tool call judged {band}"
        blocks[call.name] += 1
        log.warning("tool call gated", **fields, reason=reason)
        return reason

    def _decision_use_failed(
        self, task: TaskRequest, use: str, err: Exception, **fields: str
    ) -> None:
        """결정 쓰임의 예상 못 한 예외 — 원래 경로로 간다 (01 원칙 2).

        예외 문자열 · 트레이스백은 싣지 않는다 — state · 도구 결과가 섞일 수 있다. 타입 이름만.
        """
        log.error(
            "decision use failed, taking the original path",
            agent=self._agent,
            task_id=task.task_id,
            decision_use=use,
            cause=type(err).__name__,
            **fields,
        )

    async def _run(self, task: TaskRequest, tally: _UsageTally) -> TaskResult:
        """공용 루프를 끝까지 돌려 결과만 취한다.

        중간 이벤트는 버린다 — `execute` 의 소비자는 진행 과정이 아니라 결과를
        원한다. 실패는 루프가 예외로 올리고 `execute` 가 `TaskResult` 로 접는다
        (02 Rule 4).
        """
        async for event in self._events(task, tally):
            if isinstance(event, DoneEvent):
                return TaskResult.completed(
                    task, output=event.output, usage=event.usage, signals=event.signals
                )
        raise AssertionError("event loop ended without a terminal event")  # pragma: no cover

    async def _call_model(
        self, link: ModelLink, messages: Sequence[Message], binding: ModuleBinding
    ) -> ModelResponse:
        """모델 한 번 — 실패도 메트릭에 남겨야 하므로 여기서 감싼다.

        **재시도 안쪽**이라 시도마다 계수된다: 05 의 rate limit 알림은
        발생 빈도를 보므로, 재시도로 성공한 호출의 rate limit 이 지워지면
        provider 압박이 지표에서 사라진다. 라벨은 **실제로 부른** 모델이다.
        """
        tools = list(binding.tool_schemas)
        telemetry = self._services.telemetry
        try:
            response = await link.model.run(binding.system, list(messages), tools)
        except asyncio.CancelledError:
            # 마감에 잘린 것인지 사용자 취소인지는 execute 가 안다 — 여기서는 표시만 한다
            watch = _MODEL_WATCH.get()
            if watch is not None:
                watch.cut = True
            raise
        except Exception as err:
            self.model_health.failed(err.code if isinstance(err, AaestroError) else "INTERNAL_001")
            if telemetry is not None:
                telemetry.model_called(status=_model_status(err), **_labels(link))
            raise

        self.model_health.succeeded()
        response = _answered_by(response, link)
        if telemetry is not None:
            telemetry.model_called(status=STATUS_COMPLETED, usage=response.usage, **_labels(link))
        return response

    async def _model_turn(
        self,
        messages: Sequence[Message],
        binding: ModuleBinding,
        chain: ModelChain,
        tally: _UsageTally,
        *,
        shrink: Callable[[], Awaitable[bool]] | None = None,
        switches: bool = True,
    ) -> ModelResponse:
        """모델 한 턴 — 정책이 허용하는 실패는 재시도하고, 소진되면 fallback 으로 넘어간다.

        **재시도 주체는 agentd 다** (05 Retry Layering). provider SDK 재시도는
        어댑터가 꺼 두었으므로 backoff 가 곱해지지 않는다. 다음 모델을 고르는 것도
        재시도의 일부라 같은 곳이 맡는다 (#359).
        """

        switched: set[int] = set()

        async def call(link: ModelLink) -> ModelResponse:
            # fallback 을 처음 부르려 할 때 한 번 — 같은 턴의 재시도는 다시 세지 않는다
            if switches and link.index > 0 and link.index not in switched:
                switched.add(link.index)
                tally.switched(link)
            return await self._call_model(link, messages, binding)

        return await chain.turn(
            call, sleep=self._config.retry_sleep, agent=self._agent, shrink=shrink
        )

    async def _compact_if_full(
        self,
        task: TaskRequest,
        turn: int,
        messages: list[Message],
        binding: ModuleBinding,
        chain: ModelChain,
        tally: _UsageTally,
        budget: ConversationBudget,
    ) -> list[Compaction]:
        """턴 경계의 임계 검사 — 넘었으면 줄이고, 줄여도 넘으면 이 태스크의 컴팩션을 끈다.

        임계 아래면 아무것도 바꾸지 않는다 (요청 바이트가 컴팩션 없는 실행과 같다).
        """
        threshold = budget.context.threshold
        before = budget.estimate(binding.system, binding.tool_schemas, messages)
        if before < threshold:
            return []
        records = await self._compact(task, turn, messages, binding, chain, tally, budget)
        if not budget.enabled or not records:
            return records
        last = records[-1]
        if last.status == "failed":
            # 실패하는 요약을 매 턴 사지 않는다 — 컨텍스트 초과 복구는 계속 시도한다
            budget.enabled = False
            log.warning(
                "conversation compaction stopped after a failed summary",
                agent=self._agent,
                task_id=task.task_id,
                run_id=task.run_id,
                turn=turn,
                error_code=last.error_code,
            )
        elif last.tokens_after >= threshold:
            self._stop_refilling(task, turn, budget, tokens_after=last.tokens_after)
        return records

    def _stop_refilling(
        self, task: TaskRequest, turn: int, budget: ConversationBudget, *, tokens_after: int
    ) -> None:
        """줄여도 곧 다시 차는 대화 — 이 태스크의 임계 컴팩션을 끈다 (복구 경로는 그대로)."""
        budget.enabled = False
        log.warning(
            "conversation compaction stopped, context keeps refilling",
            agent=self._agent,
            task_id=task.task_id,
            run_id=task.run_id,
            turn=turn,
            tokens_after=tokens_after,
            threshold=budget.context.threshold,
        )

    async def _compact(
        self,
        task: TaskRequest,
        turn: int,
        messages: list[Message],
        binding: ModuleBinding,
        chain: ModelChain,
        tally: _UsageTally,
        budget: ConversationBudget,
        *,
        forced: bool = False,
    ) -> list[Compaction]:
        """대화를 제자리에서 줄인다 — 1단계 비우기, 그래도 넘치면 (``forced`` 면 늘) 2단계 요약.

        ``forced`` 는 컨텍스트 초과 복구다: 비우기의 값어치 검사를 건너뛰고 요약 요청은 접을 범위만
        싣는다 (전체를 다시 보내면 또 넘친다). 단계마다 기록 하나를 돌려준다.
        """
        trigger = compaction.OVERFLOW if forced else compaction.THRESHOLD
        before = budget.estimate(binding.system, binding.tool_schemas, messages)
        records: list[Compaction] = []
        started = time.monotonic()
        cleared = compaction.clear_tool_results(messages, forced=forced)
        if cleared is not None:
            shrunk, count = cleared
            # 실측 기준에서 글자 추정으로 뺀다 — 추정이 커서 음수가 되지 않게 묶는다
            after = max(
                0,
                before
                - compaction.conversation_tokens(messages)
                + compaction.conversation_tokens(shrunk),
            )
            messages[:] = shrunk
            budget.commit(after, messages)
            records.append(
                self._compacted(
                    task,
                    Compaction(
                        stage=compaction.CLEAR,
                        trigger=trigger,
                        turn=turn,
                        status="completed",
                        tokens_before=before,
                        tokens_after=after,
                        cleared=count,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    ),
                )
            )
            if not forced and after < budget.context.threshold:
                return records
            before = after
        cut = compaction.fold_point(messages)
        if cut is None:
            return records
        if not forced and budget.refills_quickly(turn):
            # 방금 요약했는데 또 요약이 필요하다 — 요약할 때마다 거의 매 턴 사게 된다
            self._stop_refilling(task, turn, budget, tokens_after=before)
            return records
        records.append(
            await self._summarize(
                task,
                turn,
                messages,
                binding,
                chain,
                tally,
                budget,
                cut=cut,
                before=before,
                trigger=trigger,
            )
        )
        return records

    async def _summarize(
        self,
        task: TaskRequest,
        turn: int,
        messages: list[Message],
        binding: ModuleBinding,
        chain: ModelChain,
        tally: _UsageTally,
        budget: ConversationBudget,
        *,
        cut: int,
        before: int,
        trigger: compaction.Trigger,
    ) -> Compaction:
        """2단계 — 같은 모델에 앞부분 요약을 받아 접는다. 실패하면 대화를 그대로 둔다.

        같은 시스템 · 도구로 보낸다 — 프롬프트 캐시 prefix 를 살린다. 턴으로 세지 않고, 그 동안
        들어온 steer 는 다음 경계에 실린다. 취소 · 마감은 그대로 올라간다.
        """
        started = time.monotonic()
        upto = cut if trigger == compaction.OVERFLOW else None
        request = compaction.summary_request(messages, upto)
        error_code: str | None = None
        exception_type = reason = None
        folded: list[Message] = []
        try:
            # 요약 호출의 fallback 은 태스크의 모델 전환 신호가 아니다 (#1093)
            response = await self._model_turn(request, binding, chain, tally, switches=False)
        except AaestroError as err:
            error_code = err.code
        except Exception as err:  # noqa: BLE001 — 요약은 선택 단계다. 취소 · 마감은 잡히지 않는다
            # 어댑터가 그대로 올린 예외 — 태스크를 INTERNAL_001 로 끝내지 않고 이 단계만 실패한다
            error_code, exception_type = ErrorCode.INTERNAL_001, type(err).__name__
        else:
            tally.usage = tally.usage.merge(response.usage)
            if response.truncated or not response.content.strip():
                error_code = ErrorCode.LLM_004
            else:
                folded = compaction.fold(
                    messages, cut, response.content, opening_parts=budget.opening_parts
                )
                if compaction.conversation_tokens(folded) >= compaction.conversation_tokens(
                    messages
                ):
                    # 접은 턴보다 긴 요약 — 바꾸면 대화가 줄지 않으면서 원문만 잃는다
                    error_code, reason = ErrorCode.LLM_004, "summary_not_smaller"
        if error_code is None:
            after = max(
                0,
                before
                - compaction.conversation_tokens(messages)
                + compaction.conversation_tokens(folded),
            )
            messages[:] = folded
            budget.commit(after, messages)
            folded_count = cut - 1
            if trigger == compaction.THRESHOLD:
                budget.summarized_at = turn
        else:
            after, folded_count = before, 0
        return self._compacted(
            task,
            Compaction(
                stage=compaction.SUMMARIZE,
                trigger=trigger,
                turn=turn,
                status="failed" if error_code else "completed",
                tokens_before=before,
                tokens_after=after,
                folded_messages=folded_count,
                duration_ms=int((time.monotonic() - started) * 1000),
                error_code=error_code,
                exception_type=exception_type,
                reason=reason,
            ),
        )

    def _compacted(self, task: TaskRequest, record: Compaction) -> Compaction:
        """기록 하나를 로그 · 메트릭에 남긴다 — 대화 · 요약 본문은 싣지 않는다."""
        telemetry = self._services.telemetry
        if telemetry is not None:
            telemetry.conversation_compacted(
                stage=record.stage, trigger=record.trigger, status=record.status
            )
        fields = {
            "agent": self._agent,
            "task_id": task.task_id,
            "run_id": task.run_id,
            "turn": record.turn,
            "stage": record.stage,
            "trigger": record.trigger,
            "tokens_before": record.tokens_before,
            "duration_ms": record.duration_ms,
        }
        if record.status == "failed":
            if record.exception_type is not None:
                fields["exception_type"] = record.exception_type
            if record.reason is not None:
                fields["reason"] = record.reason
            log.warning("conversation compaction failed", error_code=record.error_code, **fields)
        else:
            log.info(
                "conversation compacted",
                cleared=record.cleared,
                folded_messages=record.folded_messages,
                tokens_after=record.tokens_after,
                **fields,
            )
        return record

    def _chain_for(self, task: TaskRequest) -> ModelChain:
        """이 태스크가 끝까지 쓸 모델 체인 — 그래프가 해석한 선언이 있으면 그것.

        Raises:
            AaestroError: CONFIG/``CFG_001`` if the declaration names an unbound provider.
        """
        declared = task.config.model
        if declared is None:
            return self._chain
        if self._services.chains is None:
            # 조용히 기본 모델로 떨어지면 override 가 효과 없는 이유를 찾을 수 없다
            log.warning(
                "task model declaration ignored, no model factory bound",
                agent=self._agent,
                task_id=task.task_id,
                model=declared.name,
                provider=declared.provider,
            )
            return self._chain
        return self._services.chains(declared)

    def _tool_timeout(self, name: str, task: TaskRequest, binding: ModuleBinding) -> float:
        """tool 실행 상한 — per-tool 선언이 있으면 그것, 없으면 더 엄격한 쪽."""
        declared = binding.tools.timeout_for(name)
        if declared:
            return declared
        return min(task.config.tool_timeout_s, self._config.tool_timeout_s)

    async def _run_tool(
        self,
        call: ToolCall,
        task: TaskRequest,
        ctx: SkillContext,
        binding: ModuleBinding,
        gate_blocks: Counter[str],
    ) -> tuple[Any, ToolOutcome, tuple[int, int]]:
        """단일 tool 을 상한 안에서 실행하고, 결과를 모델이 읽을 모양으로 바꾸고, 실패를 변환한다.

        결과를 실을 수 없는 것(직렬화 실패)도 그 도구의 실패다 — 태스크 실패가 아니다. 다만 도구는
        이미 실행됐으므로 호출 실패와 다른 메시지로 알린다. 게이트가 막은 호출은 실행하지 않고
        ``gated:`` 결과로 돌려준다 (02 Decision Hooks 3).
        """
        reason = await self._gate(call, task, binding, gate_blocks)
        if reason is not None:
            content = f"gated: {reason}"
            return content, ToolOutcome(call_id=call.id, content=content, is_error=True), (0, 0)
        if call.name == SKILL_VIEW_TOOL:
            self._record_skill_view(call, binding)
        timeout = self._tool_timeout(call.name, task, binding)
        # 원격 MCP 호출이 태스크 키를 헤더로 싣는다 — 프록시의 ask 승인 기억 열쇠 (#1074)
        task_scope = MCP_TASK_ID.set((task.caller, task.task_id))
        try:
            result = await asyncio.wait_for(
                binding.tools.call(call.name, call.arguments, ctx), timeout=timeout
            )
        except TimeoutError as err:
            self._record_tool(call.name, status=STATUS_FAILED)
            raise AaestroError(
                category=ErrorCategory.TIMEOUT,
                code=ErrorCode.TO_002,
                message=f"tool timeout: {call.name}",
                agent=self._agent,
                task_id=task.task_id,
                retryable=True,
                details={"tool": call.name},
            ) from err
        except asyncio.CancelledError:
            raise
        except AaestroError as err:
            # 구조화 에러는 그대로 — `from err` 를 붙이면 자기 자신이 원인이 되어 원인 체인
            # (MCP 서버 · 프록시의 사유) 이 지워지고 모델이 사유를 받지 못한다
            self._record_tool(
                call.name, status=STATUS_FAILED, registered=err.code not in UNREGISTERED_TOOL_CODES
            )
            raise
        except Exception as err:
            self._record_tool(call.name, status=STATUS_FAILED)
            raise _tool_error(call.name, task, self._agent, err) from err
        finally:
            MCP_TASK_ID.reset(task_scope)

        try:
            outcome, event_value, original_chars = _serialize_result(call, result)
        except Exception as err:
            # default=str 이 부르는 __str__ 은 무엇이든 던질 수 있다 (CancelledError 는 안 잡힌다).
            # 도구는 이미 실행됐다 — "호출 실패" 로 읽히면 모델이 부수효과 도구를 다시 부른다
            self._record_tool(call.name, status=STATUS_FAILED)
            raise _tool_error(
                call.name,
                task,
                self._agent,
                err,
                message=f"tool result not serializable: {call.name}",
            ) from err

        if original_chars is not None:
            # 값은 싣지 않는다 — 크기만
            log.warning(
                "tool result truncated",
                agent=self._agent,
                task_id=task.task_id,
                tool=call.name,
                original_chars=original_chars,
                limit=MAX_TOOL_RESULT_CHARS,
            )
        self._record_tool(call.name, status=STATUS_COMPLETED)
        # 모델에 보이는 치환만 센다 — 상한 뒤로 잘려 나간 참조는 모델이 읽을 수 없다
        visible = outcome.content if original_chars is not None else None
        return (
            event_value,
            await self._screened(outcome, call, task, binding),
            _peer_substitutions(call.name, result, visible),
        )

    def _record_tool(self, tool: str, *, status: str, registered: bool = True) -> None:
        """tool 호출을 메트릭에 남긴다 — telemetry 미주입 시 무동작."""
        if self._services.telemetry is not None:
            self._services.telemetry.tool_called(tool=tool, status=status, registered=registered)

    def _record_skill_view(self, call: ToolCall, binding: ModuleBinding) -> None:
        """skill_view 호출을 skill 별로 센다 — 선언 밖 이름은 모델이 고른 값이라 unknown (#336)."""
        if self._services.telemetry is None:
            return
        name = call.arguments.get("name")
        skill = name if isinstance(name, str) and name in binding.skills else UNKNOWN_TOOL
        self._services.telemetry.skill_viewed(skill=skill)

    def _cleanup(self) -> None:
        """취소 시 진행 중 자원을 정리한다."""
        if self._services.on_cleanup is not None:
            self._services.on_cleanup()

    async def stream(self, task: TaskRequest) -> AsyncIterator[TaskEvent]:
        """Run a task, emitting events as it progresses.

        태스크를 실행하며 진행 이벤트를 발행합니다 — 장시간 태스크의 소비 경로입니다.

        ``execute`` 와 동일한 상한을 적용합니다: 태스크 timeout 을 넘기면
        ``TO_001`` 이벤트로 끝냅니다. 스트리밍은 장시간 태스크의 경로라
        멈춘 provider 를 만날 가능성이 가장 높습니다.

        멱등성은 ``execute`` 와 같은 키 · 같은 기억을 쓴다 (#704): 같은 키로 진행 중인 실행
        (``execute`` 든 ``stream`` 이든) 이 있으면 그 결과를 기다려 종료 이벤트 하나만 내고,
        완료된 키면 다시 돌지 않고 기억한 결과의 종료 이벤트 하나로 끝난다. 합류 · 기억 응답은
        실행이 아니므로 부분 이벤트도 태스크 완료 로그도 없다.
        소유자 스트림은 끝까지 소비하거나 ``aclose`` 해야 한다 — 합류한 쪽이 그 결과를 기다린다.

        Args:
            task: The task to run.

        Yields:
            Token, tool call/result, and terminal done/error events.
        """
        joined = await self._join(task)
        if isinstance(joined, TaskResult):
            yield _terminal_event(joined)
            return
        task, key = joined, task.key

        # 이 스트림이 소유자다 — 같은 키의 execute · stream 이 이 실행에 합류한다
        owned: asyncio.Future[TaskResult] = asyncio.get_running_loop().create_future()
        self._running[key] = owned
        timed_out: list[bool] = []
        try:
            async with aclosing(self._owned_stream(task, timed_out)) as events:
                async for event in events:
                    if isinstance(event, DoneEvent | ErrorEvent) and not owned.done():
                        result = _event_result(task, event)
                        # execute 와 같은 규칙 — 성공과 영구 실패만, 마감으로 낸 답은 빼고 기억한다
                        if not timed_out and (result.error is None or not result.error.retryable):
                            self._remember(key, result)
                        owned.set_result(result)
                        del self._running[key]
                    yield event
        finally:
            # 종료 이벤트 없이 끝났다 (취소 · 소비자 이탈) — 기다리던 쪽이 매달리지 않게 끊는다
            if not owned.done():
                owned.cancel()
            if self._running.get(key) is owned:
                del self._running[key]

    async def _owned_stream(
        self, task: TaskRequest, timed_out: list[bool]
    ) -> AsyncGenerator[TaskEvent]:
        """소유자 스트림의 실행 — 마감과 태스크 완료 로그를 붙인다.

        마감으로 끝내면 ``timed_out`` 에 표시를 남긴다 — 종료 이벤트 모양으로는 provider
        unavailable 의 uncertain 과 가를 수 없다.
        """
        deadline = asyncio.get_running_loop().time() + task.config.timeout_s
        started = time.perf_counter()
        tally = _UsageTally()
        events = self._stream(task, tally)

        def finished(event: TaskEvent) -> TaskEvent:
            if isinstance(event, DoneEvent | ErrorEvent):
                # 소유자 스트림만 센다 — 합류 · 기억 응답은 실행이 아니다 (#754)
                self._record_task(
                    _event_result(task, event), task=task, duration_s=time.perf_counter() - started
                )
            if isinstance(event, ErrorEvent):
                self._log_outcome(
                    task,
                    error=event.error,
                    usage=tally.usage,
                    duration_s=time.perf_counter() - started,
                )
            elif isinstance(event, DoneEvent):
                self._log_outcome(
                    task, error=None, usage=event.usage, duration_s=time.perf_counter() - started
                )
            return event

        try:
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    # 종료 이벤트보다 먼저 닫는다 — 끝났다고 알린 태스크가 steer 를 받지 않게
                    await events.aclose()
                    timed_out.append(True)
                    yield finished(self._timeout_event(task, tally))
                    return
                try:
                    event = await asyncio.wait_for(anext(events), timeout=remaining)
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    timed_out.append(True)
                    yield finished(self._timeout_event(task, tally))
                    return
                yield finished(event)
                if isinstance(event, DoneEvent | ErrorEvent):
                    return  # 종료 이벤트는 하나다 — 느린 소비자 뒤의 마감이 하나 더 내지 않게
        finally:
            # 마감으로 끊거나 소비자가 떠나도 루프를 바로 닫는다 — steer 대기열이 남지 않게
            await events.aclose()

    def _unexpected_failure(self, task: TaskRequest, err: Exception) -> AaestroError:
        """비구조화 예외를 ``INTERNAL_001`` 로 — execute 와 stream 이 같은 코드를 낸다."""
        return AaestroError(
            category=ErrorCategory.INTERNAL,
            code=ErrorCode.INTERNAL_001,
            message="unexpected error during task execution",
            agent=self._agent,
            task_id=task.task_id,
            details={"cause": type(err).__name__},
        )

    async def _naming_spaces(self, task: TaskRequest, binding: ModuleBinding) -> ModuleBinding:
        """``memory_search`` 설명에 이 태스크의 space 참조를 실은 묶음 — 얻지 못하면 받은 그대로다.

        목록은 편의다: 없어도 전체를 검색할 수 있으므로 실패 · 지연이 태스크를 막지 않는다.
        """
        names = [getattr(schema, "name", None) for schema in binding.tool_schemas]
        if self._services.memory_spaces is None or MEMORY_SEARCH_TOOL not in names:
            return binding
        try:
            async with asyncio.timeout(MEMORY_SPACES_TIMEOUT_S):
                described = memory_search_spec(await self._services.memory_spaces(task))
        except Exception as err:  # noqa: BLE001 — 설명의 편의다. 취소는 잡히지 않는다
            log.warning(
                "memory spaces could not be listed, tool description left generic",
                agent=self._agent,
                task_id=task.task_id,
                exception_type=type(err).__name__,
                **({"error_code": err.code} if isinstance(err, AaestroError) else {}),
            )
            return binding
        schemas = list(binding.tool_schemas)
        schemas[names.index(MEMORY_SEARCH_TOOL)] = described
        return replace(binding, tool_schemas=tuple(schemas))

    def _recall_skipped(
        self, task: TaskRequest, binding: ModuleBinding, err: Exception
    ) -> tuple[str, ...]:
        """회상 실패를 WARN 으로 남기고 첫 user 턴에 둘 안내를 돌려준다 (#1305).

        예외 문자열은 싣지 않는다 — 질의 (태스크 입력) 가 섞일 수 있다.
        ``memory_search`` 가 광고되지 않으면 부를 수 없는 도구를 가리키므로 안내가 없다.
        """
        if isinstance(err, AaestroError):
            fields = {"error_code": err.code}
        else:
            fields = {"error_code": ErrorCode.INTERNAL_001, "exception_type": type(err).__name__}
        log.warning(
            "auto-recall failed, task continues without recalled memory",
            agent=self._agent,
            task_id=task.task_id,
            **fields,
        )
        names = {getattr(schema, "name", None) for schema in binding.tool_schemas}
        return (RECALL_FAILED_NOTICE,) if MEMORY_SEARCH_TOOL in names else ()

    def _timeout_event(self, task: TaskRequest, tally: _UsageTally) -> TaskEvent:
        """태스크 상한 초과를 종료 이벤트로 만든다 — decision 태스크는 uncertain 의 done."""
        if task.decision is not None:
            return _terminal_event(self._undecided(task))
        return ErrorEvent(
            task_id=task.task_id,
            error=AaestroError(
                category=ErrorCategory.TIMEOUT,
                code=ErrorCode.TO_001,
                message="task timeout exceeded",
                agent=self._agent,
                task_id=task.task_id,
                retryable=True,
            ).payload(),
            usage=tally.usage,
            signals=tally.signals(),
        )

    async def _stream(self, task: TaskRequest, tally: _UsageTally) -> AsyncGenerator[TaskEvent]:
        """공용 루프의 이벤트를 그대로 흘리고, 실패만 이벤트로 접는다.

        루프는 실패를 **예외로** 올린다 — 그것이 `execute` 와 공유하는 계약이다.
        스트리밍 소비자에게는 예외가 아니라 종료 이벤트여야 하므로 여기서 바꾼다:
        같은 실패가 한쪽에서는 `TaskResult`, 다른 쪽에서는 예외로 새어나가면
        소비자가 두 경로를 다르게 다뤄야 한다.
        """
        try:
            # 소비자가 도중에 떠나도(연결 끊김) 루프와 steer 대기열이 바로 정리되게 닫는다
            async with aclosing(self._events(task, tally)) as events:
                async for event in events:
                    yield event
        except asyncio.CancelledError:
            raise
        except AaestroError as err:
            yield ErrorEvent(
                task_id=task.task_id,
                error=err.payload(),
                usage=tally.usage,
                signals=tally.signals(),
            )
        except Exception as err:
            yield ErrorEvent(
                task_id=task.task_id,
                error=self._unexpected_failure(task, err).payload(),
                usage=tally.usage,
                signals=tally.signals(),
            )

    async def _events(self, task: TaskRequest, tally: _UsageTally) -> AsyncGenerator[TaskEvent]:
        """The tool loop with the task's steer queue open around it.

        steer 대기열의 수명을 루프에 묶는다: 루프가 도는 동안만 ``steer`` 가 접수되고,
        어떤 식으로 끝나든(완료·실패·취소·timeout·소비자 이탈) ``finally`` 가 지운다.

        종료 이벤트는 대기열을 **닫은 뒤에** 낸다 — 소비자가 ``done`` 을 본 뒤에 보낸 steer 가
        접수됐다가 조용히 사라지지 않고 404 를 받게.
        """
        if task.decision is not None:
            # 그래프 decision 노드 — 렌더 · 회상 · 모델 루프 없이 결정 한 번 (02 Decision Tasks)
            yield await self._decide(task)
            return
        queue = self._open_steers(task)
        try:
            async with aclosing(self._turns(task, queue, tally)) as events:
                async for event in events:
                    if isinstance(event, DoneEvent):
                        self._close_steers(task, queue)
                    yield event
        finally:
            self._close_steers(task, queue)

    async def _decide(self, task: TaskRequest) -> DoneEvent:
        """Answer a decision node's question — usage is zero tokens.

        provider 가 없거나 (에이전트의 ``spec.decision`` · 클라이언트) 닿지 않으면 실패가 아니라
        ``uncertain`` 이다 — 그래프의 기본 edge 가 원래 경로로 보낸다 (02 Decision Tasks 4).
        질문이 해석되지 않거나 입력이 질문의 조각과 다르면 배포 검증을 우회한 설정 오류라
        실패로 둔다 (``MOD_001`` · ``MOD_004``). 에러에는 값을 싣지 않는다.

        Raises:
            AaestroError: MODULE/``MOD_001`` or ``MOD_004``.
        """
        assert task.decision is not None  # noqa: S101 — 호출자가 본다
        question = task.decision.question
        uses = self._binding.decision_uses
        client = self._services.decision
        fields = {
            "agent": self._agent,
            "task_id": task.task_id,
            "decision_use": NODE,
            "question": question,
        }
        unavailable = DoneEvent(task_id=task.task_id, output=dict(UNCERTAIN_OUTPUT))
        if uses is None:
            log.warning("decision node has no decision model, answering uncertain", **fields)
            return unavailable
        bound = uses.node_questions.get(question)
        if bound is None:
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_001,
                message="decision node question is not declared in the agent decisionsets",
                agent=self._agent,
                task_id=task.task_id,
            )
        if set(task.input) != set(bound.slots):
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_004,
                message="decision node input does not match the question state slots",
                agent=self._agent,
                task_id=task.task_id,
                details={"slots": sorted(bound.slots)},
            )
        if client is None:
            log.warning("decision node has no decision model, answering uncertain", **fields)
            return unavailable
        # provider 실패의 WARN 은 DecisionClient 가 남긴다 — 여기서 다시 남기지 않는다
        try:
            decision = await decide_node(client, bound, task_input=task.input, task_id=task.task_id)
        except Exception as err:
            # 결정 계층의 결함 — 다른 쓰임과 같이 unavailable 로 읽는다 (01 원칙 2)
            self._decision_use_failed(task, NODE, err, question=question)
            decision = None
        if decision is None:
            return unavailable
        return DoneEvent(
            task_id=task.task_id,
            output={
                "value": decision.value,
                "band": decision.band.value,
                "probability": decision.probability,
                "distribution": decision.distribution,
            },
        )

    def _open_steers(self, task: TaskRequest) -> _SteerQueue:
        """이 실행의 steer 대기열을 연다 — **먼저 시작한 실행이 접수 창구를 유지한다**.

        같은 ``task_id`` 로 겹쳐 시작한 나중 실행은 창구를 얻지 못한다 (자기만의 빈 대기열로
        돌고, steer 를 받지 않는다). 나중 것이 덮어쓰면 A2A 로 태스크를 보내는 peer 가 진행 중인
        ``task_id`` 를 골라 운영자 지시를 자기 태스크의 대화로 가로챌 수 있고, 악의 없는
        재시도도 먼저 끝나면서 아직 도는 실행의 창구를 지운다.
        """
        queue = _SteerQueue(run_id=task.run_id)
        self._steers.setdefault(task.key, queue)
        return queue

    def _close_steers(self, task: TaskRequest, queue: _SteerQueue) -> None:
        """대기열을 닫는다 — 반영되지 못한 지시는 버리되 **조용히 버리지 않는다**.

        "queued" 로 답한 지시가 흔적 없이 사라지면 운영자는 반영됐다고 믿는다. 두 번 불려도
        안전하다 (종료 이벤트 직전과 ``finally``). 창구가 자기 것일 때만 지운다 — 겹쳐 돈
        다른 실행의 창구를 건드리지 않는다.
        """
        if self._steers.get(task.key) is queue:
            del self._steers[task.key]
        if not queue.pending:
            return
        log.warning(
            "steer dropped, task ended before the next turn boundary",
            agent=self._agent,
            task_id=task.task_id,
            run_id=task.run_id,
            dropped=len(queue.pending),
            issuers=sorted({steer.by for steer in queue.pending}),
            steer_ids=_steer_ids(queue.pending),
        )
        queue.pending.clear()

    async def _turns(
        self, task: TaskRequest, queue: _SteerQueue, tally: _UsageTally
    ) -> AsyncGenerator[TaskEvent]:
        """The one tool loop — model turns, tool calls, and the terminal event.

        **이 루프는 한 곳에만 존재한다** (#233). 이전에는 `_run` 과 `_stream` 이
        각자 구현해, `_shape_output` 이 execute 경로에서만 불리는 발산이 생겼다 —
        같은 태스크가 엔드포인트에 따라 다른 output 계약을 냈다.

        실패는 예외로 올린다. 소비자가 그것을 `TaskResult` 로 접거나
        (`_run`) 종료 이벤트로 바꾼다 (`_stream`).

        Yields:
            Token, tool call/result, and a terminal done event.

        Raises:
            AaestroError: When a turn fails or the turn ceiling is reached.
        """
        # 이 태스크가 끝까지 쓸 모듈 묶음과 모델 체인 — 리로드가 도중에 갈아 끼워도 섞이지 않는다
        bound = binding = self._binding
        advertised = False
        chain = self._chain_for(task)
        max_turns = self._max_turns(task)
        pending = queue.pending
        queue.max_turns = max_turns
        ctx = self._skill_context(task)
        # 도구 이름 → 이 태스크에서 게이트가 막은 횟수 — 태스크 수명 상태다 (02 Statelessness)
        gate_blocks: Counter[str] = Counter()

        try:
            # 회상 대기 중의 취소도 같은 분기에서 정리한다 — 취소 정리는 이 try 한 곳이다
            bound = await self._naming_spaces(task, bound)
            binding = _delivery_tools(bound, task)
            opening = await self._opening(task, binding)
            messages: list[Message] = [opening]
            budget = ConversationBudget(
                context=chain.context,
                opening_parts=len(opening.parts),
                enabled=chain.context.compaction,
            )
            for turn in range(max_turns):
                queue.turn, queue.phase = turn, TaskPhase.MODEL
                if turn and budget.enabled:
                    # 컴팩션은 이 턴 경계에서 대화에 반영된다 — steer 와 같은 자리에서 알린다
                    records = await self._compact_if_full(
                        task, turn, messages, binding, chain, tally, budget
                    )
                    queue.note_compactions(records)
                    for compaction_event in _compaction_events(task, records):
                        yield compaction_event
                recovered: list[Compaction] = []

                async def shrink(
                    turn: int = turn,
                    binding: ModuleBinding = binding,
                    recovered: list[Compaction] = recovered,
                ) -> bool:
                    records = await self._compact(
                        task, turn, messages, binding, chain, tally, budget, forced=True
                    )
                    recovered.extend(records)
                    queue.note_compactions(records)
                    return any(r.status == "completed" for r in records)

                response = await self._model_turn(
                    messages,
                    binding,
                    chain,
                    tally,
                    shrink=shrink if chain.context.compaction else None,
                )
                budget.observe(response.usage, messages)
                tally.usage = tally.usage.merge(response.usage)
                # 복구 경로의 컴팩션은 이 호출 도중에 반영됐다 — 호출이 실패하면 종료 이벤트만
                for compaction_event in _compaction_events(task, recovered):
                    yield compaction_event
                if response.truncated:
                    raise self._truncated_error(task, response)

                if response.content:
                    yield TokenEvent(task_id=task.task_id, text=response.content)

                if response.is_final:
                    if pending and turn + 1 < max_turns:
                        # 최종 응답 직후도 턴 경계다 — 그 내용을 assistant 턴으로 두고 지시를 실어
                        # 한 턴 더 돈다. 출력은 마지막 응답의 것이라 여기서는 다듬지 않는다
                        steers = tuple(pending)
                        pending.clear()
                        _append_final_steers(messages, response, steers)
                        for steer_event in self._apply_steers(task, turn, steers):
                            yield steer_event
                        continue
                    self._drop_at_turn_limit(task, turn, pending)
                    yield DoneEvent(
                        task_id=task.task_id,
                        output=self._shape_output(response.content, task, binding),
                        usage=tally.usage,
                        signals=tally.signals(),
                    )
                    return

                for call in response.tool_calls:
                    yield ToolCallEvent(
                        task_id=task.task_id,
                        tool=call.name,
                        arguments=dict(call.arguments),
                        turn=turn,
                    )

                # 도구 실패도 결과다 — 모델이 사유를 읽고 인자를 고치거나 다른 길을 택한다.
                # 실패 반복의 상한은 turn 상한(LLM_005)이다
                queue.phase, queue.last_tool = TaskPhase.TOOLS, response.tool_calls[-1].name
                outcomes = []
                substituted = referenced = 0
                for event, outcome, (count, with_ref) in await self._invoke_tools(
                    response.tool_calls, task, ctx, turn, binding, gate_blocks
                ):
                    if event.error is not None:
                        # yield 앞에 센다 — 소비자가 이벤트를 받고 멈춰도 마감 이벤트에 실리게.
                        # 실패한 호출만 error 를 싣는다 — tool 메트릭의 failed 와 같은 집합
                        tally.tool_failed(event.error.code)
                    yield event
                    outcomes.append(outcome)
                    substituted += count
                    referenced += with_ref

                # 모델이 보낸 그대로(raw) 되돌리고, 모든 결과를 **한** 메시지에 모은다 —
                # 나눠 보내면 모델이 병렬 호출을 멈추도록 학습된다
                messages.append(
                    AssistantTurn(response.content, response.tool_calls, raw=response.raw)
                )
                messages.append(ToolTurn(outcomes=tuple(outcomes)))

                # 턴 경계 — tool 결과가 붙은 직후에만 steer 를 넣는다 (assistant → tool → user).
                # 모델 호출 도중에는 끼어들지 않고, 이미 보낸 메시지는 고치지 않는다.
                # 다음 모델 호출이 없는 마지막 회차에서는 꺼내지 않는다 — 반영된 척하지 않게
                # A2A 응답의 치환 안내도 같은 경계에 싣는다 — 도구 결과 본문은 defang 을 지나는
                # 데이터 자리라 프레임워크 안내를 거기 둘 수 없다 (#372)
                if referenced and not advertised:
                    # 원문을 읽을 길은 치환된 응답을 받은 다음 턴부터 연다
                    binding, advertised = bound, True
                more = turn + 1 < max_turns
                notice = (PEER_DELIVERY_NOTICE.format(count=substituted),) if substituted else ()
                steers = tuple(pending) if more else ()
                if more and (steers or notice):
                    pending.clear()
                    # 여러 건은 user 턴 **하나**로. tool 결과 뒤에 user 턴이 오는 것은 프레임워크
                    # 대화 타입에서의 순서다 — provider 의 wire 역할 교대는 어댑터가 맞춘다
                    messages.append(UserTurn(parts=(*notice, *(_steer_part(s) for s in steers))))
                    for steer_event in self._apply_steers(task, turn, steers):
                        yield steer_event
                if not more:
                    self._drop_at_turn_limit(task, turn, pending)
        except asyncio.CancelledError:
            self._cleanup()
            raise

        raise self._turn_ceiling(task, max_turns)

    def _apply_steers(
        self, task: TaskRequest, turn: int, steers: tuple[Steer, ...]
    ) -> list[SteerEvent]:
        """대화에 든 지시를 기록하고 낼 이벤트를 돌려준다 — 호출자가 그 뒤에 yield 한다.

        반영 기록은 yield 보다 먼저 전부 — 소비자가 첫 이벤트 뒤에 떠나도 같은 user 턴에 든
        개입이 task_ended 로 떨어지지 않게.
        """
        if not steers:
            return []
        log.info(
            "steer applied",
            agent=self._agent,
            task_id=task.task_id,
            run_id=task.run_id,
            turn=turn,
            applied=len(steers),
            issuers=sorted({steer.by for steer in steers}),
            steer_ids=_steer_ids(steers),
        )
        for steer in steers:
            if steer.on_applied is not None:
                steer.on_applied(turn)
        return [
            SteerEvent(
                task_id=task.task_id,
                text=steer.text,
                by=steer.by,
                turn=turn,
                steer_id=steer.steer_id,
            )
            for steer in steers
        ]

    def _drop_at_turn_limit(self, task: TaskRequest, turn: int, pending: list[Steer]) -> None:
        """다음 모델 호출이 없는 자리에 남은 지시를 ``turn_limit`` 로 접는다 — 버리되 남긴다."""
        if not pending:
            return
        log.warning(
            "steer dropped, turn limit reached",
            agent=self._agent,
            task_id=task.task_id,
            run_id=task.run_id,
            turn=turn,
            dropped=len(pending),
            issuers=sorted({steer.by for steer in pending}),
            steer_ids=_steer_ids(pending),
        )
        for steer in pending:
            if steer.on_dropped is not None:
                steer.on_dropped(SteerDropReason.TURN_LIMIT)
        pending.clear()

    def _max_turns(self, task: TaskRequest) -> int:
        """이번 태스크의 turn 상한.

        태스크가 기본값을 그대로 쓰면 executor 설정을 따른다 — `or` 로 고르면
        `TaskConfig` 의 기본값(20)이 항상 이겨 설정이 무시된다.
        """
        return min(task.config.max_turns, self._config.max_turns)

    def _skill_context(self, task: TaskRequest) -> SkillContext:
        """skill 이 받는 실행 컨텍스트."""
        return SkillContext(
            agent=self._agent,
            task_id=task.task_id,
            run_id=task.run_id,
            caller=task.caller,
            memory_run_id=task.memory_run_id,
            artifacts=self._services.artifacts,
            # 위임이 깊이를 이어받아야 순환이 상한에 걸린다 (03 Rule 5)
            trace=task.trace,
        )

    def _turn_ceiling(self, task: TaskRequest, max_turns: int) -> AaestroError:
        """turn 상한 초과 — 무한 루프를 막는 마지막 방어선 (02 Loop Rules 1)."""
        return AaestroError(
            category=ErrorCategory.MODEL,
            code=ErrorCode.LLM_005,
            message="max turns exceeded",
            agent=self._agent,
            task_id=task.task_id,
            details={"max_turns": max_turns},
        )

    async def _invoke_tools(
        self,
        calls: Sequence[ToolCall],
        task: TaskRequest,
        ctx: SkillContext,
        turn: int,
        binding: ModuleBinding,
        gate_blocks: Counter[str],
    ) -> list[tuple[ToolResultEvent, ToolOutcome, tuple[int, int]]]:
        """독립 tool 호출을 병렬 실행하고, 각 결과를 이벤트와 짝지어 돌려준다.

        하나가 실패해도 형제 호출을 중도 취소하지 않는다 — 취소된 호출은 결과도
        메트릭도 남기지 못해, 다중 tool 턴의 집계가 조용히 비게 된다.

        Returns:
            ``(이벤트, 모델이 읽을 결과, (치환 수, 원문 참조가 있는 수))`` 쌍.
            실패한 호출은 이벤트에 ``error`` 를 싣고,
            결과는 사유를 담은 ``is_error`` 결과다 (`tool_failure`).
        """
        started = time.monotonic()
        outcomes = await asyncio.gather(
            *(self._run_tool(call, task, ctx, binding, gate_blocks) for call in calls),
            return_exceptions=True,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)

        paired: list[tuple[ToolResultEvent, ToolOutcome, tuple[int, int]]] = []
        for call, outcome in zip(calls, outcomes, strict=True):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome  # 정리는 루프의 취소 분기가 한 번 한다
            if isinstance(outcome, BaseException):
                error = (
                    outcome
                    if isinstance(outcome, AaestroError)
                    else _tool_error(call.name, task, self._agent, outcome)
                )
                # 태스크 실패 ERROR 가 더는 나지 않는다 — 처리됐지만 운영자가 알아야 하므로 WARN
                log.warning(
                    "tool call failed, returned to model",
                    agent=self._agent,
                    task_id=task.task_id,
                    run_id=task.run_id,
                    tool=call.name,
                    turn=turn,
                    error_code=error.code,
                    retryable=error.retryable,
                )
                paired.append(
                    (
                        ToolResultEvent(
                            task_id=task.task_id,
                            tool=call.name,
                            turn=turn,
                            duration_ms=elapsed_ms,
                            error=error.payload(),
                        ),
                        tool_failure(call, error),
                        (0, 0),
                    )
                )
                continue
            result, read_back, substitutions = outcome
            paired.append(
                (
                    ToolResultEvent(
                        task_id=task.task_id,
                        tool=call.name,
                        result=result,
                        turn=turn,
                        duration_ms=elapsed_ms,
                    ),
                    read_back,
                    substitutions,
                )
            )
        return paired


def _delivery_tools(binding: ModuleBinding, task: TaskRequest) -> ModuleBinding:
    """``artifact_read`` 를 쓸 일이 있는 태스크에만 광고한다 (#372).

    입력의 최상위 값에 원문 참조가 있는 치환이 있을 때만 — 없으면 모델에 가는
    tools 가 바뀌지 않는다. 위임 응답이 치환돼 돌아오면 그 다음 턴부터 ``_turns`` 가 연다.
    """
    names = {getattr(schema, "name", None) for schema in binding.tool_schemas}
    if ARTIFACT_READ_TOOL not in names:
        return binding
    if any(is_delivered_value(value) and "artifact_ref" in value for value in task.input.values()):
        return binding
    return replace(
        binding,
        tool_schemas=tuple(
            schema
            for schema in binding.tool_schemas
            if getattr(schema, "name", None) != ARTIFACT_READ_TOOL
        ),
    )


def _peer_substitutions(tool: str, result: Any, visible: str | None = None) -> tuple[int, int]:
    """``ask_peer`` 응답 ``output`` 의 (치환된 값 수, 그중 원문 참조가 있는 수).

    ``visible`` 은 상한으로 잘린 뒤의 본문이다 — 주면 그 안에 통째로 남은 치환만 센다.
    """
    output = result.get("output") if tool == ASK_PEER_TOOL and isinstance(result, dict) else None
    values = (
        [v for v in output.values() if is_delivered_value(v)] if isinstance(output, dict) else []
    )
    if visible is not None:
        # 본문과 같은 변환 (encodable · defang) 을 거친 모양으로 찾는다
        values = [
            v for v in values if defang(encodable(json.dumps(v, ensure_ascii=False))) in visible
        ]
    return len(values), sum("artifact_ref" in v for v in values)


def _terminal_event(result: TaskResult) -> TaskEvent:
    """기억 · 합류한 결과를 스트림의 종료 이벤트 하나로 바꾼다."""
    if result.error is not None:
        return ErrorEvent(
            task_id=result.task_id, error=result.error, usage=result.usage, signals=result.signals
        )
    return DoneEvent(
        task_id=result.task_id,
        status=result.status,
        output=result.output,
        usage=result.usage,
        signals=result.signals,
    )


def _event_result(task: TaskRequest, event: DoneEvent | ErrorEvent) -> TaskResult:
    """소유자 스트림의 종료 이벤트를 합류한 쪽이 받을 결과로 바꾼다."""
    if isinstance(event, ErrorEvent):
        return TaskResult.failed(task, event.error, usage=event.usage, signals=event.signals)
    return TaskResult(
        task_id=task.task_id,
        status=event.status,
        output=event.output,
        usage=event.usage,
        signals=event.signals,
    )


def _steer_ids(steers: Iterable[Steer]) -> list[str]:
    """로그에 싣는 steer id 목록 — id 없이 접수된 것은 뺀다."""
    return [steer.steer_id for steer in steers if steer.steer_id is not None]


def _append_final_steers(
    messages: list[Message], response: ModelResponse, steers: tuple[Steer, ...]
) -> None:
    """최종 응답 경계의 steer 를 대화에 붙인다 — assistant(최종 내용) → user(steer).

    내용이 비거나 공백뿐인 최종 응답은 붙이지 않는다 — provider 가 거절할 수 있다 (anthropic 은
    ``content: []`` 와 공백만 있는 text 블록을, openai-compat 은 ``content: None`` 을).
    그 응답을 대화에서 지우므로
    직전이 user 턴이면 그 parts 뒤에 합친다 — user 턴이 이어지지 않게.
    """
    parts = tuple(_steer_part(s) for s in steers)
    if response.content.strip():
        messages.append(AssistantTurn(response.content, response.tool_calls, raw=response.raw))
    elif isinstance(messages[-1], UserTurn):
        messages[-1] = UserTurn(parts=(*messages[-1].parts, *parts))
        return
    messages.append(UserTurn(parts=parts))


def _compaction_events(task: TaskRequest, records: Iterable[Compaction]) -> list[CompactionEvent]:
    """대화에 반영된 단계만 이벤트로 — 실패한 단계는 로그 · 메트릭만 남긴다."""
    return [
        CompactionEvent(
            task_id=task.task_id,
            stage=record.stage,
            trigger=record.trigger,
            turn=record.turn,
            tokens_before=record.tokens_before,
            tokens_after=record.tokens_after,
            cleared=record.cleared,
            folded_messages=record.folded_messages,
        )
        for record in records
        if record.status == "completed"
    ]


def _steer_part(steer: Steer) -> str:
    """steer 한 건이 user 턴에 실리는 모양 — 머리말로 태스크 입력과 구분한다."""
    return f"{STEER_HEADER}\n{steer.text}"


class _ModelLabels(TypedDict):
    provider: str | None
    model: str | None
    fallback_index: int


def _labels(link: ModelLink) -> _ModelLabels:
    """메트릭 라벨 — 빈 문자열 링크는 None 이라 텔레메트리가 생성자 기본 라벨을 쓴다."""
    return {
        "provider": link.provider or None,
        "model": link.name or None,
        "fallback_index": link.index,
    }


def _answered_by(response: ModelResponse, link: ModelLink) -> ModelResponse:
    """응답의 usage 에 실제로 답한 모델을 적는다 — 어댑터가 이미 적었으면 그대로 둔다.

    라벨을 모르는 단일 모델(빈 문자열 링크)은 적을 것이 없다.
    """
    usage = response.usage
    model = usage.model or link.name or None
    provider = usage.provider or link.provider or None
    if model == usage.model and provider == usage.provider:
        return response
    return replace(response, usage=usage.model_copy(update={"model": model, "provider": provider}))


def encodable(text: str) -> str:
    """짝 없는 surrogate 를 치환한다 — 도구 출력 하나로 다음 모델 호출의 인코딩이 터지지 않게.

    A2A 응답 (``encode_result``, #792) 과 같은 치환이다.
    """
    return text.encode("utf-8", "replace").decode()


def _serialize_result(call: ToolCall, result: Any) -> tuple[ToolOutcome, Any, int | None]:
    """도구 결과를 **한 번** 직렬화해 (모델이 읽을 결과, 이벤트에 실을 값) 을 만든다.

    이벤트 값은 모델 본문과 같은 JSON 문자열을 ``json.loads`` 한 것이다 — ``__str__`` 이 호출마다
    다르거나 두 번째에 던져도 둘이 갈리지 않고, 실패는 호출자의 보호 구역 안에서 한 번만 난다.
    SSE 는 ``model_dump_json`` 으로 직렬화하므로 JSON 기본 타입이 아닌 객체가 그대로 실리면
    스트림이 끊긴다 (#563). MCP 래퍼는 ``is_error`` 를 소비자가 볼 수 있게
    ``{"content", "is_error"}`` 모양을 유지한다. JSON 이 아닌 수 (NaN · ±inf) 는 모델 본문에는
    ``NaN`` · ``Infinity`` 로 가지만 이벤트의 pydantic 직렬화에서는 ``null`` 이 된다
    — 받아들인 차이다.

    직렬화한 본문이 ``MAX_TOOL_RESULT_CHARS`` 를 넘으면 자르고 (자른 꼬리가 표기가 되지 못하게
    ``defang`` 앞에서), 끝에 평문 문구를 붙인다. 상한은 무력화 전 길이 기준이다.
    셋째 값은 잘렸을 때의 원래 길이다 — 호출자가 WARN 을 남긴다.
    """
    is_wrapper = hasattr(result, "is_error")
    is_error = bool(getattr(result, "is_error", False))
    payload = getattr(result, "content", result) if is_wrapper else result
    value: Any
    if isinstance(payload, str):
        content = encodable(payload)
        value = content
    else:
        content = encodable(json.dumps(payload, ensure_ascii=False, default=str))
        value = json.loads(content)
    original_chars: int | None = None
    # SKILL.md 본문은 MAX_SKILL_BODY_CHARS 로 묶였고 잘리면 지시가 반쪽이 된다 —
    # skill_view 만 면제 (#1025)
    exempt = call.name == SKILL_VIEW_TOOL and isinstance(payload, SkillDocument)
    if len(content) > MAX_TOOL_RESULT_CHARS and not exempt:
        original_chars = len(content)
        notice = TOOL_RESULT_TRUNCATED.format(total=original_chars, limit=MAX_TOOL_RESULT_CHARS)
        # 잘린 본문은 JSON 이 아니므로 이벤트 값도 같은 글(문자열)로 맞춘다
        content = value = f"{defang(content[:MAX_TOOL_RESULT_CHARS])}…{notice}"
        outcome_content = content
    else:
        outcome_content = defang(content)
    if is_wrapper:
        value = {"content": value, "is_error": is_error}
    # 직렬화한 뒤에 바꾼다 — 키와 중첩된 값까지 한 번에 덮고, 바꾼 글자는 JSON 을 깨지 않는다
    outcome = ToolOutcome(call_id=call.id, content=outcome_content, is_error=is_error)
    return outcome, value, original_chars


def tool_outcome(call: ToolCall, result: Any) -> ToolOutcome:
    """Turn a tool's return value into what the model reads back.

    문자열은 그대로, 그 밖은 JSON 으로 싣는다 — ``repr`` 을 실으면 모델이 파이썬 객체 표기를 읽는다.
    MCP 도구가 **실행은 됐지만 오류를 보고한** 결과(``is_error``)는 오류로 표시해 돌려준다: 태스크를
    실패시킬 일은 아니지만 모델이 성공으로 읽어서도 안 된다.

    결과는 신뢰하지 않는 데이터다 (skillset · MCP · ``ask_peer`` 의 A2A 응답 · ``memory_search``
    모두 여기를 지난다). 그 안의 경계 표시 · ``[aaestro]`` 안내 모양 글은 대화에 들어가기 전에
    무력화한다 — 진짜 경계 · 안내와 같은 모양으로 모델에 가지 않게 (03 MCP Rules 5).
    상한을 넘으면 잘리지만 WARN 은 남기지 않는다 (WARN 은 ``_run_tool`` 의 몫).
    """
    return _serialize_result(call, result)[0]


MAX_TOOL_RESULT_CHARS: Final = 20_000
"""성공한 도구 결과를 모델 대화에 싣는 상한 (직렬화한 글자 수). 대략 5천 토큰 — 한 결과가 컨텍스트와
비용을 통째로 차지하지 않게 하되 일반 검색 · 파일 읽기 결과는 자르지 않는 값."""

MAX_TOOL_FAILURE_TEXT_CHARS: Final = 1000
"""도구 실패 사유에서 도구 쪽이 쓴 글(예외 문자열 · 도구가 던진 에러의 메시지)의 상한."""


def _untrusted_text(text: str) -> str:
    """도구 쪽이 쓴 글을 모델에 실을 모양으로 — 비밀값을 로그와 같은 규칙으로 가리고 자른다.

    가린 뒤에 자른다 — 자르다 ``token=`` 머리만 남기면 값 패턴이 잡지 못한다.
    """
    masked = str(mask_secrets(None, "", {"text": text})["text"])
    if len(masked) <= MAX_TOOL_FAILURE_TEXT_CHARS:
        return masked
    return f"{masked[:MAX_TOOL_FAILURE_TEXT_CHARS]}…[truncated]"


def _cause_text(cause: BaseException | None) -> str:
    """원인 예외의 문자열 — 싣지 않을 원인이거나 문자열화가 실패하면 빈 문자열.

    원인은 도구 쪽 객체라 ``__str__`` 이 무엇이든 던질 수 있다 — 그것이 회복 경계 밖으로 새면
    도구 실패가 태스크 실패 (``INTERNAL_001``) 가 된다. 실패하면 원인이 없는 모양으로 낸다.
    """
    if cause is None or isinstance(cause, AaestroError):
        return ""
    try:
        return str(cause)
    except Exception:
        log.debug("tool failure cause not printable", cause_type=type(cause).__name__)
        return ""


def tool_failure(call: ToolCall, error: AaestroError) -> ToolOutcome:
    """Turn a failed tool call into an ``is_error`` result the model reads back.

    실패를 태스크 실패로 올리지 않고 사유와 함께 돌려준다 — 모델이 인자를 고치거나 다른 길을
    택할 수 있게 (#546). 본문은 코드 · 카테고리 · retryable · 사유이고, 도구 예외를 감싼 경우
    원인의 타입 이름과 문자열을 더한다 (``OSError`` 계열 — ``ConnectionError`` 등 하위
    포함 — 은 경로가 섞이므로 타입 이름만). ``details`` 는 싣지 않는다 — 값이 섞인다.

    사유 원문은 신뢰하지 않는 데이터다: 비밀값을 가리고 길이를 자른 뒤, 직렬화한 본문 전체가
    ``defang`` 을 지난다 (`tool_outcome` 과 같은 경계). 실패 표시는 ``is_error`` 로만 하고 본문에
    머리말을 붙이지 않는다 — 표현은 provider 어댑터가 정한다.
    """
    body: dict[str, Any] = {
        "code": error.code,
        "category": str(error.category),
        "retryable": error.retryable,
        "message": _untrusted_text(error.message),
    }
    reason = _cause_text(error.__cause__)
    # 문자열이 빈 원인 (tool timeout 의 TimeoutError — OSError 계열이다) 은 사유를 더하지 않는다
    if reason and isinstance(error.__cause__, OSError):
        # OSError 문자열에는 컨테이너 안 경로가 섞이므로 종류만 싣는다 (#946)
        body["cause"] = {"type": type(error.__cause__).__name__}
    elif reason:
        body["cause"] = {"type": type(error.__cause__).__name__, "message": _untrusted_text(reason)}
    content = json.dumps({"error": body}, ensure_ascii=False)
    return ToolOutcome(call_id=call.id, content=defang(encodable(content)), is_error=True)


__all__ = [
    "MAX_PENDING_STEERS",
    "MAX_STEER_BY_CHARS",
    "MAX_STEER_CHARS",
    "MAX_TOOL_FAILURE_TEXT_CHARS",
    "MAX_TOOL_RESULT_CHARS",
    "MODEL_RETRY_POLICIES",
    "AssistantTurn",
    "Executor",
    "ExecutorConfig",
    "ExecutorServices",
    "LoopProgress",
    "Model",
    "Message",
    "ModelResponse",
    "Steer",
    "SteerProblem",
    "ToolCall",
    "ToolOutcome",
    "ToolRegistry",
    "ToolTurn",
    "UserTurn",
    "encodable",
    "tool_failure",
    "tool_outcome",
]
