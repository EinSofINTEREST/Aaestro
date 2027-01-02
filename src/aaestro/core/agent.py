"""Agent contract — the interface every agent implementation must satisfy.

에이전트 구현의 기본 계약. agentd 가 이 인터페이스를 Control API 로 서빙하며,
오케스트레이터는 오직 Control API 를 통해서만 에이전트를 호출한다.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Final,
    Literal,
    NamedTuple,
    Protocol,
    runtime_checkable,
)

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints

from aaestro.core.errors import AaestroError, AaestroErrorPayload, ErrorCategory, ErrorCode
from aaestro.core.identifiers import IdentifierProblem, identifier_problem
from aaestro.core.manifest import QUESTION_REF_PATTERN, ModelConfig

if TYPE_CHECKING:
    from aaestro.core.events import TaskEvent

AGENT_TOKEN_ENV = "AAESTRO_AGENT_TOKEN"  # noqa: S105 — 값이 아니라 키 이름이다
DEFAULT_TASK_TIMEOUT_S = 300.0
DIRECT_RUN_PREFIX = "direct-"
"""direct 태스크의 ad-hoc run id 접두사 — direct 태스크에는 run space 가 없다 (09 Scope Rule 5)."""
DEFAULT_MAX_TURNS = 20
DEFAULT_TOOL_TIMEOUT_S = 60.0
DEFAULT_A2A_DEPTH_LIMIT = 3
DELIVERED_KEYS: Final = frozenset({"summary", "artifact_ref", "tokens"})
"""``overflow: reference`` 가 넘치는 값을 갈아 끼운 치환 객체의 키 집합."""
TRUNCATED_KEYS: Final = frozenset({"summary", "tokens"})
"""``overflow: truncate`` 가 낸 치환 객체의 키 집합 — 원문 참조가 없다."""


class DeliveryBudget(BaseModel):
    """Token budget for values delivered across a node input or an A2A response.

    노드 입력 또는 A2A 응답의 전달 예산. 넘칠 때의 동작을 ``overflow`` 가 정한다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tokens: StrictInt = Field(gt=0)
    overflow: Literal["reference", "truncate", "fail"] = "reference"


SUMMARY_CHARS: Final = 200
"""치환 객체 ``summary`` 의 길이 상한 — 앞부분 발췌라 값이 같으면 글자 하나까지 같다."""
# core 는 내부 의존이 없어 artifacts.scope.DELIVERED_SCOPE 를 복제한다 (동기화는 테스트)
_DELIVERED_REF_PREFIX: Final = "artifact://orchestrator--delivered/"
_KEY_PATTERN: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
# delivered_key 의 최대: "delivery/" + 조각 셋 (읽는 글 48 + "." + 해시 16) + 구분자 + 내용 해시 32
_DELIVERED_KEY_MAX_CHARS: Final = len("delivery/") + 3 * (48 + 1 + 16) + 2 + 1 + 32


def is_delivered_value(value: object) -> bool:
    """Whether ``value`` is a valid delivery-budget substitute object.

    예산이 갈아 끼운 치환 객체인지 — 키 집합이 정확히 맞고 값도 치환이 낳을 수 있는
    모양일 때만 참이다. 모양만 흉내 낸 큰 값은 일반 값이라 예산을 받는다.
    """
    if not isinstance(value, dict) or value.keys() not in (DELIVERED_KEYS, TRUNCATED_KEYS):
        return False
    summary, tokens = value["summary"], value["tokens"]
    if not isinstance(summary, str) or len(summary) > SUMMARY_CHARS:
        return False
    if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0:
        return False
    ref = value.get("artifact_ref")
    if "artifact_ref" not in value:
        return True
    if not isinstance(ref, str) or not ref.startswith(_DELIVERED_REF_PREFIX):
        return False
    return _is_writable_key(ref.removeprefix(_DELIVERED_REF_PREFIX))


def _is_writable_key(key: str) -> bool:
    """``validate_key(for_write=True)`` 가 받는 key 인가 (규칙 복제 — 테스트가 동기화)."""
    segments = key.split("/")
    return (
        len(key) <= _DELIVERED_KEY_MAX_CHARS
        and _KEY_PATTERN.fullmatch(key) is not None
        and all(s and not s.startswith(".") for s in segments)
    )


CONTROL_OVERHEAD_S = 5.0
"""태스크 timeout 위에 호출자가 더 기다리는 여유 — Control API 왕복과 결과 직렬화 몫.

호출자(orchestrator, Control API 클라이언트)가 ``timeout_s`` 에 정확히 끊으면 agentd 의
``TO_001`` 결과보다 호출자의 timeout 이 먼저 나서, 에이전트가 이미 보고한 실패를 버리게 된다
(#314). 강제는 agentd 가 하고, 호출자는 그 결과가 돌아올 틈을 준다.
"""


class SteerProblem(StrEnum):
    """Why an agent refuses a steer with ``VAL_002`` — the closed set of reasons.

    에이전트가 steer 를 ``VAL_002`` 로 거절하는 사유의 **닫힌 집합**. 값이 곧 거절 문구다.

    양쪽이 함께 본다: agentd 는 이 문구로 거절하고, runtime 은 에이전트 응답의 문구가 이 집합의
    원소와 **정확히 같을 때만** 운영자에게 옮긴다. 에이전트 컨테이너는 신뢰하지 않으므로, 여기
    없는 문구는 운영자 화면에 닿지 않는다 (#364).
    """

    TEXT_EMPTY = "steer text is empty"
    TEXT_TOO_LONG = "steer text is too long"
    ISSUER_MISSING = "steer needs who issued it"
    ISSUER_TOO_LONG = "steer issuer is too long"
    ISSUER_NOT_PRINTABLE = "steer issuer has control characters"
    TOO_MANY_PENDING = "too many steers are waiting for the next turn boundary"


MAX_STEER_BY_CHARS: Final = 200
"""``by`` (감사용 신원) 의 길이 상한 — 로그와 이벤트에 그대로 실린다."""

_ISSUER_PROBLEMS: Final = {
    IdentifierProblem.NOT_STRING: SteerProblem.ISSUER_MISSING,
    IdentifierProblem.EMPTY: SteerProblem.ISSUER_MISSING,
    IdentifierProblem.TOO_LONG: SteerProblem.ISSUER_TOO_LONG,
    IdentifierProblem.UNPRINTABLE: SteerProblem.ISSUER_NOT_PRINTABLE,
    IdentifierProblem.SURROUNDING_WHITESPACE: SteerProblem.ISSUER_NOT_PRINTABLE,
}
"""식별자 사유 → steer 의 닫힌 거절 문구. ``trimmed=False`` 라 앞뒤 공백 사유는 나오지 않는다."""


def steer_issuer_problem(by: object) -> SteerProblem | None:
    """Why ``by`` cannot name a steer's issuer, or None when it can.

    steer 발행자 (``by``) 를 받을 수 없는 이유 — 받을 수 있으면 None. 발행자는 로그와 이벤트에
    그대로 실리므로 규칙은 식별자와 하나다 (core.identifiers). agentd 와 control plane 이 같은
    함수로 거른다 — control plane 은 감사 로그를 남기기 **전에** 본다 (#763).
    표시용 이름이라 앞뒤 공백은 받는다 ("김 운영자 <ops@example.com>").
    """
    problem = identifier_problem(by, max_chars=MAX_STEER_BY_CHARS, trimmed=False)
    return None if problem is None else _ISSUER_PROBLEMS[problem]


MAX_PENDING_STEERS: Final = 8
"""한 태스크에 반영을 기다리는 steer 수의 상한 — 넘으면 ``VAL_002`` 로 거절한다.

턴 경계마다 비워지므로 정상 사용에서는 한두 건이다. 상한이 없으면 모델 호출 한 번이 길게
매달린 동안 대기열이 끝없이 자란다 (#315 와 같은 부류)."""

MAX_STEER_CHARS: Final = 4000
"""steer 한 건의 길이 상한 — 방향을 바꾸는 한마디이지 새 태스크 입력이 아니다."""


def steer_problem(text: str, by: str, *, waiting: int) -> SteerProblem | None:
    """Why a steer cannot be taken, or None when it can.

    steer 를 받을 수 없는 이유 — 받을 수 있으면 None. 기본 실행기와 커스텀 실행기 (``intervene``)
    경로가 같은 규칙을 쓴다. 사유는 닫힌 집합(``SteerProblem``)에서만 고른다: runtime 이 그 집합에
    있는 문구만 운영자에게 옮기므로, 여기서 자유 문구를 지어내면 운영자는 뭉뚱그린 사유를 본다.
    """
    if not text.strip():
        return SteerProblem.TEXT_EMPTY
    if len(text) > MAX_STEER_CHARS:
        return SteerProblem.TEXT_TOO_LONG
    issuer = steer_issuer_problem(by)
    if issuer is not None:
        return issuer
    if waiting >= MAX_PENDING_STEERS:
        return SteerProblem.TOO_MANY_PENDING
    return None


def check_steer(text: str, by: str, *, waiting: int, agent: str, task_id: str) -> None:
    """Refuse a steer that breaks ``steer_problem`` with ``VAL_002``.

    받을 수 없는 steer 를 ``VAL_002`` 로 거절한다 — 두 경로가 같은 message · details 를 낸다.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` with the ``SteerProblem`` text as the message.
    """
    problem = steer_problem(text, by, waiting=waiting)
    if problem is not None:
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message=str(problem),
            agent=agent,
            task_id=task_id,
            details={
                "max_chars": MAX_STEER_CHARS,
                "max_by_chars": MAX_STEER_BY_CHARS,
                "max_pending": MAX_PENDING_STEERS,
            },
        )


class TaskStatus(StrEnum):
    """태스크 종료 상태."""

    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class HealthState(StrEnum):
    """헬스 상태 — degraded 는 optional 컴포넌트 실패 또는 지연 임계 초과."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class TraceContext(BaseModel):
    """Distributed tracing context propagated across A2A calls.

    분산 추적 컨텍스트. A2A 호출을 통해 전파되어 run 전체를 단일 trace 로 묶는다.
    ``depth`` 는 위임 체인 깊이로, 상한 초과 시 ``A2A_005`` 로 차단된다.
    """

    model_config = ConfigDict(frozen=True)

    trace_id: str
    span_id: str | None = None
    depth: int = 0
    graph: str | None = None
    """이 태스크를 낳은 그래프 — direct 요청은 ``None``.

    에이전트는 이 값을 **메트릭 라벨로만** 쓰고 동작을 바꾸지 않는다:
    전달받는 것과 가정하는 것은 다르며, 02 Rule 6 이 금지하는 것은 후자다.
    """

    def child(self, span_id: str) -> TraceContext:
        """Derive a child context with incremented depth.

        깊이를 1 증가시킨 자식 컨텍스트를 만듭니다 (A2A 위임 시 사용).
        ``graph`` 는 그대로 물려줍니다 — 위임된 태스크도 원래 어느 그래프의
        일이었는지 알아야 메트릭이 갈라지지 않습니다.
        """
        return TraceContext(
            trace_id=self.trace_id,
            span_id=span_id,
            depth=self.depth + 1,
            graph=self.graph,
        )


class TaskConfig(BaseModel):
    """Per-task execution limits.

    태스크 실행 상한. 모델 호출/tool 호출/A2A 호출에 각각 개별 timeout 이 적용된다.
    """

    model_config = ConfigDict(frozen=True)

    timeout_s: float = Field(default=DEFAULT_TASK_TIMEOUT_S, allow_inf_nan=False)
    max_turns: int = DEFAULT_MAX_TURNS
    tool_timeout_s: float = Field(default=DEFAULT_TOOL_TIMEOUT_S, allow_inf_nan=False)
    locale: str | None = None
    model: ModelConfig | None = None
    """그래프가 해석한 이 태스크의 모델.

    None 이면 agentd 가 manifest 기본값을 쓴다 (direct 요청).
    """


class ModelUsage(BaseModel):
    """Token accounting for a task.

    태스크 단위 토큰 사용량 집계.
    """

    model_config = ConfigDict(frozen=True)

    input_tokens: int = 0
    output_tokens: int = 0
    model: str | None = None
    provider: str | None = None

    def merge(self, other: ModelUsage) -> ModelUsage:
        """Accumulate another usage record.

        여러 번의 모델 호출 사용량을 누적합니다 (tool loop 의 turn 마다 호출).
        """
        return ModelUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            model=other.model or self.model,
            provider=other.provider or self.provider,
        )


class TaskKey(NamedTuple):
    """Who sent a task, and the id they chose — the key for per-task state in an agent process.

    에이전트 프로세스가 태스크별 상태(멱등 캐시, 진행 중 태스크 표)를 쥘 때 쓰는 키.
    ``task_id`` 는 **보낸 쪽이 고른다.** 프레임워크는 그 값이 다른 호출자에게 추측 불가능하다고
    가정하지 않는다 — id 하나로 키를 잡으면 같은 id 를 보낸 쪽이 남의 결과를 받거나 남의 상태를
    덮는다 (#400).

    보장은 ``caller`` 가 얼마나 확인됐느냐만큼이다:

    - 두 수신 모드 공통: peer 는 Control API 공간(``caller=None``)의 결과 · 상태에 닿지 못한다.
      A2A 수신 입구는 ``caller`` 를 비워 두지 않고, Control API 는 본문의 ``caller`` 를 지운다.
    - peer 와 peer 사이: 레지스트리 모드에서만. 토큰 모드의 ``caller`` 는 배포가 공유하는 서명
      키로 확인한 헤더 주장이라 그 키를 쥔 peer 가 다른 peer 의 이름을 댈 수 있다 (#415).

    밖으로 나가는 id (로그 · 메트릭 · 응답) 는 ``task_id`` 그대로다. 갈라지는 것은 이 키뿐이다.
    """

    caller: str | None
    """A2A 수신 입구가 실은 호출자. Control API 로 온 태스크(그래프 노드 · direct)는 ``None``."""
    task_id: str

    @classmethod
    def from_control(cls, task_id: str) -> TaskKey:
        """Control API 가 id 만으로 가리키는 태스크 (취소 등) — peer 의 동명 태스크는 아니다."""
        return cls(caller=None, task_id=task_id)


class DecisionAsk(BaseModel):
    """The question a graph decision node asks — answered by one decision, not the LLM loop.

    그래프 decision 노드가 넣는 질문 (``alias.question``). 질문의 state 조각은 태스크 ``input``
    의 키다 (조각 이름 → 값). direct · A2A 태스크에는 실리지 않는다 (02 Decision Tasks 5).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    question: str = Field(pattern=QUESTION_REF_PATTERN)


class TaskRequest(BaseModel):
    """A unit of work handed to an agent.

    에이전트에게 전달되는 단일 태스크. 그래프 노드 태스크 / peer 위임 태스크 /
    direct 요청 태스크가 모두 동일한 계약을 사용한다.
    """

    model_config = ConfigDict(frozen=True)

    task_id: str
    run_id: str
    node_id: str | None = None
    input: dict[str, Any] = Field(default_factory=dict)
    config: TaskConfig = Field(default_factory=TaskConfig)
    trace: TraceContext
    decision: DecisionAsk | None = None
    """있으면 LLM 루프 대신 결정 한 번으로 답한다 — 오케스트레이터만 채운다."""
    caller: str | None = None
    """A2A 로 받은 태스크의 **확인된** 호출자 — 피호출자의 수신 입구만 채운다 (#279).

    그래프·direct 태스크는 ``None``. Control API 본문이나 A2A 본문에 실려 온 값은 버린다: 확인하지
    않은 이름으로 권한 에이전트가 부여 대상을 정하면 다른 에이전트 행세가 된다.
    """
    caller_in_run: bool = False
    """Whether the registry confirmed the A2A caller is a node of ``run_id`` (#765).

    레지스트리가 호출자의 run 참여를 확인했는가 — A2A 수신 입구만 채운다 (레지스트리 모드).
    Control API 본문의 값은 ``caller`` 와 같이 버린다.
    """
    run_unconfirmed: bool = False
    """Whether an earlier hop of the delegation chain could not confirm ``run_id`` (#765).

    위임 체인의 앞 단계에서 run 이 확인되지 않았다는 **부정 표식** — 위임하는 쪽이 자기 태스크의
    ``memory_run_id`` 가 없을 때 켜서 보낸다. 켜져 있으면 확인 결과와 무관하게 기억 접근에 run 을
    싣지 않는다: A 가 R 의 노드가 아니어서 B 에서 막힌 run 을, B 가 C 에게 다시 위임해 (C 는 R 의
    노드인 B 를 확인한다) 되살리지 못하게. 범위를 좁히기만 하므로 호출자가 위조해도 권한이 늘지
    않는다 — 그래서 A2A 본문에서도 읽는다 (긍정 주장 ``caller_in_run`` 은 읽지 않는다).
    """

    @property
    def memory_run_id(self) -> str | None:
        """The run this task's memory access carries — None when the run is not trusted.

        기억 접근에 싣는 run. A2A 로 받은 태스크의 ``run_id`` 는 호출자가 고른 값이라, 레지스트리가
        호출자의 그 run 참여를 확인했을 때만 싣는다 (#695 · #765). 체인의 앞에서 확인되지 않은 run
        (``run_unconfirmed``) 은 싣지 않는다.
        """
        if self.run_unconfirmed:
            return None
        return self.run_id if self.caller is None or self.caller_in_run else None

    @property
    def key(self) -> TaskKey:
        """태스크별 상태의 키 — ``caller`` 는 본문이 아니라 수신 입구가 싣는다 (``TaskKey``)."""
        return TaskKey(caller=self.caller, task_id=self.task_id)

    @property
    def source(self) -> TaskSource:
        """어디서 온 태스크인가 — 확인된 호출자가 있으면 peer, ``direct-`` run 이면 direct."""
        if self.caller is not None:
            return TaskSource.PEER
        if self.run_id.startswith(DIRECT_RUN_PREFIX):
            return TaskSource.DIRECT
        return TaskSource.GRAPH

    @property
    def is_direct(self) -> bool:
        """그래프 run 과 무관한 direct 요청인지 — ``node_id`` 부재로 판별."""
        return self.node_id is None

    @property
    def template_name(self) -> str:
        """렌더할 promptset 템플릿 이름 — direct 요청은 ``default``."""
        return self.node_id if self.node_id is not None else "default"


MAX_TOOL_FAILURE_CODES: Final = 64
MAX_MODEL_SWITCHES: Final = 32
MAX_SIGNAL_COUNT: Final = 1_000_000
MAX_SIGNAL_NAME_CHARS: Final = 128
SIGNAL_CODE_PATTERN: Final = r"[A-Z]+_\d{3}"

_SignalName = Annotated[str, StringConstraints(min_length=1, max_length=MAX_SIGNAL_NAME_CHARS)]
# 에러 코드 모양만 — 받은 값은 수와 이름뿐이라 그 밖의 글이 끼지 못하게 키를 닫는다
_ErrorCodeKey = Annotated[str, StringConstraints(pattern=f"^{SIGNAL_CODE_PATTERN}$")]
_SignalCount = Annotated[StrictInt, Field(ge=1, le=MAX_SIGNAL_COUNT)]


class ModelSwitch(BaseModel):
    """A fallback model a task switched to.

    태스크가 전환해 부른 fallback 모델 — provider 와 이름만 싣는다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: _SignalName
    name: _SignalName


class TaskSignals(BaseModel):
    """Counts and names describing what a task went through.

    태스크가 겪은 일의 수와 이름 — 도구 실패 수 (에러 코드별) 와 모델 전환 목록.
    도구 이름 · 메시지 · 인자 · 결과는 싣지 않는다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_failures: dict[_ErrorCodeKey, _SignalCount] = Field(
        default_factory=dict, max_length=MAX_TOOL_FAILURE_CODES
    )
    model_switches: tuple[ModelSwitch, ...] = Field(default=(), max_length=MAX_MODEL_SWITCHES)


class TaskResult(BaseModel):
    """The outcome of a task, merged back into graph state.

    태스크 실행 결과. ``output`` 은 그래프 state schema 와 호환되는 키만 포함한다.
    """

    model_config = ConfigDict(frozen=True)

    task_id: str
    status: TaskStatus
    output: dict[str, Any] = Field(default_factory=dict)
    usage: ModelUsage = Field(default_factory=ModelUsage)
    error: AaestroErrorPayload | None = None
    completed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    signals: TaskSignals | None = None

    @classmethod
    def completed(
        cls,
        task: TaskRequest,
        *,
        output: dict[str, Any] | None = None,
        usage: ModelUsage | None = None,
        signals: TaskSignals | None = None,
    ) -> TaskResult:
        """Build a successful result for a task.

        성공 결과를 생성합니다.
        """
        return cls(
            task_id=task.task_id,
            status=TaskStatus.COMPLETED,
            output=output or {},
            usage=usage or ModelUsage(),
            signals=signals,
        )

    @classmethod
    def failed(
        cls,
        task: TaskRequest,
        error: AaestroError | AaestroErrorPayload,
        *,
        usage: ModelUsage | None = None,
        signals: TaskSignals | None = None,
    ) -> TaskResult:
        """Build a failed result carrying a typed error payload.

        타입 있는 에러 payload 를 담은 실패 결과를 생성합니다 —
        태스크 실패는 예외가 아니라 결과로 보고한다 (데몬을 죽이지 않는다).
        """
        payload = error.payload() if isinstance(error, AaestroError) else error
        return cls(
            task_id=task.task_id,
            status=TaskStatus.FAILED,
            usage=usage or ModelUsage(),
            error=payload,
            signals=signals,
        )

    @classmethod
    def canceled(cls, task: TaskRequest, *, usage: ModelUsage | None = None) -> TaskResult:
        """Build a canceled result.

        취소 결과를 생성합니다.
        """
        return cls(
            task_id=task.task_id,
            status=TaskStatus.CANCELED,
            usage=usage or ModelUsage(),
        )


class TaskSource(StrEnum):
    """Where a running task came from — 진행 중 태스크의 출처."""

    GRAPH = "graph"
    DIRECT = "direct"
    PEER = "peer"


class TaskPhase(StrEnum):
    """What a running task's loop is doing now — 루프가 지금 하는 일."""

    WAITING = "waiting"
    MODEL = "model"
    TOOLS = "tools"


class Unsteerable(StrEnum):
    """Why a running task cannot take a steer now — the closed set of reasons.

    지금 steer 를 받을 수 없는 이유의 닫힌 집합.
    """

    EXECUTOR_UNSUPPORTED = "executor_unsupported"
    DECISION_TASK = "decision_task"
    TURN_LIMIT = "turn_limit"
    QUEUE_FULL = "queue_full"
    NOT_STARTED = "not_started"


class SteerState(StrEnum):
    """A recorded steer's state — 접수 (queued) 뒤 반영 (applied) 또는 버림 (dropped)."""

    QUEUED = "queued"
    APPLIED = "applied"
    DROPPED = "dropped"


class SteerDropReason(StrEnum):
    """Why a queued steer was dropped — 반영되지 못한 이유."""

    TASK_ENDED = "task_ended"
    TURN_LIMIT = "turn_limit"


@dataclass(frozen=True)
class Intervention:
    """An operator instruction handed to a custom executor's ``intervene`` hook.

    커스텀 실행기의 ``intervene`` 훅이 받는 운영자 지시 한 건. agentd 가 본문 · ``by`` · 대기 수를
    이미 검사했다. 실행기는 반영하면 ``applied(turn)``, 반영할 자리가 없으면 ``dropped(reason)``
    으로 알린다 — 둘 다 멱등이고, 어느 쪽도 부르지 않은 채 그 키의 실행이 모두 끝나면 agentd 가
    ``dropped(task_ended)`` 로 접는다. 본문은 로그에 싣지 않는다 (``repr`` 에도 없다).
    """

    text: str = field(repr=False)
    by: str
    steer_id: str | None = None
    on_applied: Callable[[int], None] = field(default=lambda _turn: None, repr=False)
    on_dropped: Callable[[SteerDropReason], None] = field(default=lambda _reason: None, repr=False)

    def applied(self, turn: int) -> None:
        """Report the 0-based turn the instruction entered — 반영한 회차를 알린다."""
        self.on_applied(turn)

    def dropped(self, reason: SteerDropReason) -> None:
        """Report why it could not be applied — 반영하지 못한 이유를 알린다 (예: ``turn_limit``)."""
        self.on_dropped(reason)


class TaskCompaction(BaseModel):
    """The last conversation compaction a running task applied — 수치와 닫힌 어휘만."""

    model_config = ConfigDict(frozen=True)

    stage: Literal["clear", "summarize"]
    trigger: Literal["threshold", "overflow"]
    turn: int = Field(ge=0)
    tokens_before: int = Field(ge=0)
    tokens_after: int = Field(ge=0)


class TaskProgress(BaseModel):
    """A running task as the agent sees it — what ``GET /v1/tasks`` lists.

    에이전트가 보는 진행 중 태스크 하나. ``ref`` 는 실행마다 agentd 가 발급하는 불투명 값이고
    권한 경계가 아니다. 도구는 이름만 싣는다 (인자는 데이터라 싣지 않는다).
    """

    model_config = ConfigDict(frozen=True)

    ref: str
    task_id: str
    source: TaskSource
    a2a_caller: str | None = None
    run_id: str
    node_id: str | None = None
    graph: str | None = None
    started_at: datetime
    turn: int = 0
    """``SteerEvent.turn`` 과 같은 0-based 회차."""
    max_turns: int | None = None
    phase: TaskPhase | None = None
    last_tool: str | None = None
    steerable: bool
    unsteerable: Unsteerable | None = None
    pending_steers: int = 0
    compactions: int = Field(default=0, ge=0)
    """대화에 반영된 컴팩션 단계 수 — clear 와 summarize 를 각각 센다."""
    last_compaction: TaskCompaction | None = None


class SteerRecord(BaseModel):
    """What became of one identified steer — 본문은 싣지 않는다 (길이만).

    id 를 실어 보낸 steer 하나의 결말 기록.
    """

    model_config = ConfigDict(frozen=True)

    steer_id: str
    task_id: str
    ref: str | None = None
    state: SteerState
    turn: int | None = None
    reason: SteerDropReason | None = None
    text_chars: int
    queued_at: datetime
    resolved_at: datetime | None = None


class ComponentHealth(BaseModel):
    """Health of a single dependency (model, mcp:{server}, a2a, modules, memory).

    개별 의존 컴포넌트의 상태.
    """

    model_config = ConfigDict(frozen=True)

    state: HealthState
    detail: str | None = None
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class HealthStatus(BaseModel):
    """Aggregate agent health.

    모델 연결, MCP 세션, 의존 모듈 상태를 종합한 결과.
    """

    model_config = ConfigDict(frozen=True)

    status: HealthState
    components: dict[str, ComponentHealth] = Field(default_factory=dict)
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def aggregate(cls, components: dict[str, ComponentHealth]) -> HealthStatus:
        """Derive overall status from component states.

        컴포넌트 상태로부터 전체 상태를 도출합니다 — 하나라도 unhealthy 면
        unhealthy, degraded 가 있으면 degraded.
        """
        states = {c.state for c in components.values()}
        if HealthState.UNHEALTHY in states:
            overall = HealthState.UNHEALTHY
        elif HealthState.DEGRADED in states:
            overall = HealthState.DEGRADED
        else:
            overall = HealthState.HEALTHY
        return cls(status=overall, components=components)


@runtime_checkable
class SecretsProvider(Protocol):
    """Scoped secret access (local > group > global).

    에이전트 코드는 ``os.environ`` 대신 이 계약을 통해 secret 에 접근한다.
    """

    def get(self, key: str) -> str | None:
        """선언된 ``env_allowlist`` 범위 내에서 키를 해석한다."""
        ...


@runtime_checkable
class MemoryAccess(Protocol):
    """Declared memory space access.

    선언된 memory space 에 대한 접근 계약 (구현은 memory 레이어).
    """

    async def search(self, query: str, **kwargs: Any) -> list[Any]:
        """하이브리드 검색 — 접근 가능한 space 로 한정된다.

        ``kwargs`` 의 ``spaces`` 는 space 참조 (``local::longterm``) 의 목록이고, ``run_id`` 는
        검색하는 태스크의 run 이다 — 그 run 의 space 를 고른다 (#610).
        """
        ...

    async def append(self, space: str, **kwargs: Any) -> Any:
        """항목 추가 — rw 권한이 있는 space 만 허용된다.

        ``space`` 는 참조 ``<스코프>:<소유자>:<별칭>`` 이다 — 자기 것은 소유자를 비운다
        (``run::scratch``).

        ``kwargs`` 는 내용만 싣는다 (``kind`` · ``content`` · ``tags`` · ``importance`` ·
        ``supersedes`` · ``source`` 의 run · task · node). id 와 출처의 신원은 서비스가 발급하고,
        돌려준 항목에 담긴다 (#456).
        """
        ...


class TaskMemory:
    """Memory access bound to one task's run — what skills see as ``SkillContext.memory``.

    한 태스크의 run 을 매 호출에 싣는 얇은 뷰 (#695). 공유 클라이언트에 run 을 상태로 두면
    동시 태스크가 섞이고 (#610), 호출자에게 run 을 넘기게 하면 잊었을 때 조용히 run 없이 간다.
    커스텀 실행기는 ``TaskMemory(ctx.memory, task.memory_run_id)`` 로 같은 뷰를 만든다.

    run 이 None 이거나 ``binds_run=False`` 면 읽기 · 쓰기 모두 run 을 싣지 않는다 — A2A 로 받은
    태스크 (``caller`` 있음) 의 run id 는 peer 가 고른 값이라, 실으면 peer 가 이 에이전트가 노드인
    다른 run 의 run space 를 검색하게 하거나 (응답으로 샐 수 있다) 거기에 쓰게 만들 수 있다.
    ``TaskRequest.memory_run_id`` 가 그 판단을 담는다 — 레지스트리가 호출자의 run 참여를 확인한
    위임만 run 을 싣는다 (#765).

    공유 클라이언트와 run 플래그는 공개 속성 · dataclass 필드로 내놓지 않는다 — skill 이
    ``ctx.memory.access`` 나 ``dataclasses.replace`` 로 플래그를 되돌리지 못하게. 이것은 컨테이너
    안의 검사라 **편의이지 강제가 아니다** (01 Access Control — skill 코드는 컨테이너 안에서
    무엇이든 할 수 있다). 강제 지점은 Memory Service 다.
    """

    __slots__ = ("_access", "_run_id")

    def __init__(self, access: MemoryAccess, run_id: str | None, *, binds_run: bool = True) -> None:
        self._access = access
        # 묶지 않는 뷰는 run 을 아예 쥐지 않는다 — 읽기 · 쓰기가 같은 값을 싣는다
        self._run_id = run_id if binds_run else None

    async def search(self, query: str, **kwargs: Any) -> list[Any]:
        """Search as this task — the run comes from the task, never from the caller.

        이 태스크로서 검색합니다. ``run_id`` 를 넘기면 ``VAL_002`` 입니다. ``binds_run`` 이
        거짓이면 run 없는 검색이라 run space 는 보지 않습니다.
        """
        self._refuse_run(kwargs)
        unknown = sorted(set(kwargs) - {"spaces", "k", "filters"})
        if unknown:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="memory search got unknown arguments",
                details={"unknown_count": len(unknown)},
            )
        return await self._access.search(query, run_id=self._run_id, **kwargs)

    async def append(self, space: str, **kwargs: Any) -> Any:
        """Append as this task — the service fills ``source.run_id`` from the run sent here.

        이 태스크로서 추가합니다. ``run_id`` 를 넘기면 ``VAL_002`` 입니다. ``binds_run`` 이
        거짓이면 run 없는 쓰기라 run space 에는 닿지 않습니다 (``MEM_001``).
        """
        self._refuse_run(kwargs)
        return await self._access.append(space, run_id=self._run_id, **kwargs)

    def _refuse_run(self, kwargs: dict[str, Any]) -> None:
        # run 은 태스크가 정한다 — 호출자가 덮어쓰면 다른 run 의 space 를 고르려는 것이다
        if "run_id" in kwargs:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message="run_id is bound to the task",
                details={"field": "run_id"},
            )


@dataclass(frozen=True)
class AgentContext:
    """Runtime context injected into an agent at initialization.

    초기화 시 에이전트에 주입되는 실행 컨텍스트. peers 는 allowlist 기반으로
    주입되며, 에이전트는 peer 주소를 직접 알지 못한다.

    주입된 협력자(secrets/memory/logger)를 담는 컨테이너이므로 검증 대상
    pydantic 계약이 아니라 dataclass 로 둔다.
    """

    agent: str
    agent_version: str
    group: str | None = None
    a2a_port: int | None = None
    peers: tuple[str, ...] = ()
    secrets: SecretsProvider | None = None
    memory: MemoryAccess | None = None
    """Shared memory client — it does not know any run; bind it per task with ``TaskMemory``.

    run 을 모르는 공유 클라이언트다 — 그대로 ``append`` 하면 run 없는 쓰기이고 run space 에는
    닿지 않는다. 태스크마다 ``TaskMemory(ctx.memory, task.memory_run_id)`` 로 묶어 쓴다 — A2A 로
    받은 태스크는 레지스트리가 호출자의 run 참여를 확인했을 때만 run 이 실린다 (#695 · #765).
    """
    logger: Any | None = None


class BaseAgent(ABC):
    """에이전트 구현의 기본 계약. agentd 가 이 인터페이스를 Control API 로 서빙한다."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Manifest 의 metadata.name 과 일치해야 한다."""

    @abstractmethod
    def card(self) -> Any:
        """A2A AgentCard. manifest 로부터 자동 생성이 기본."""

    @abstractmethod
    async def initialize(self, ctx: AgentContext) -> None:
        """모듈(promptset/skillset)과 프로토콜(MCP/A2A) 초기화. 실패 시 컨테이너 unhealthy."""

    @abstractmethod
    async def invoke(self, task: TaskRequest) -> TaskResult:
        """단일 태스크 실행. 멱등성 보장 필수 (동일 task_id 재호출 안전)."""

    @abstractmethod
    def stream(self, task: TaskRequest) -> AsyncIterator[TaskEvent]:
        """스트리밍 실행 — 구현은 async generator (``async def`` + ``yield``) 로 작성한다.

        호출자는 ``async for event in agent.stream(task)`` 로 소비한다 (별도 await 없음).
        이벤트 단위: token / tool_call / tool_result / done / error.
        """

    @abstractmethod
    async def health(self) -> HealthStatus:
        """모델 연결, MCP 세션, 의존 모듈 상태 종합."""

    @abstractmethod
    async def shutdown(self) -> None:
        """Graceful shutdown. 진행 중 태스크 drain 후 MCP/A2A 세션 정리."""

    async def intervene(self, key: TaskKey, intervention: Intervention) -> None:
        """Optional hook: take an operator instruction for the running task ``key``.

        선택 훅 — 진행 중 태스크 ``key`` (호출자, ``task_id``) 에 운영자 지시를 받는다. 재정의하지
        않으면 agentd 는 이 실행기를 개입 미지원으로 보고 steer 라우트에 501 ``unsupported`` 로
        답한다 — 이 기본 구현은 불리지 않는다. 재정의하면 agentd 가 진행 여부 (``NF_001``) 와
        본문 · 상한 (``VAL_002``) 을 먼저 보고 부른다. 접수이지 반영이 아니다: 반영 시점은
        ``intervention.applied(turn)`` 으로 알린다. 훅이 던진 ``AaestroError`` 는 그대로 응답이
        된다. 칸을 기다리는 (시작 전) 실행에는 부르지 않는다.

        같은 키가 겹쳐 돌면 먼저 시작한 실행에 반영해야 한다 (02 Steering 6) — agentd 는 그 키의
        모든 실행이 끝날 때까지 기록을 queued 로 둔다.
        """
        raise NotImplementedError
