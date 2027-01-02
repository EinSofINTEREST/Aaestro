"""Permission records and decisions.

01 Access Control 의 권한 모델. 선언이 기본 권한이고, 레지스트리가 저장하는 것은 그 위에 얹는
두 가지뿐이다:

- **회수** (``deny``) — 운영자가 선언된 권한까지 좁힌다. 권한 에이전트의 부여보다 강하다
- **부여** (``allow``) — 권한 에이전트가 확장 상한 안에서, 만료와 함께 넓힌다
- **물어보기** (``ask``) — 운영자가 이미 허용된 대상을 "사람의 승인이 필요" 로 좁힌다 (#1071).
  판정 순서는 회수 > 물어보기 > 허용이고, 허용되지 않은 대상에는 효과가 없다
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

# 정의는 core/identifiers (manifest 도 쓴다) — 옛 import 경로를 위해 다시 내보낸다
from aaestro.core.identifiers import MAX_TARGET_CHARS as MAX_TARGET_CHARS
from aaestro.core.identifiers import target_is_valid as target_is_valid
from aaestro.core.startup import refuse_unsendable_credential
from aaestro.observability.logging import mask_secrets

ACCESS_CREDENTIAL_ENV = "AAESTRO_ACCESS_CREDENTIAL"  # noqa: S105 — 키 이름이지 값이 아니다
"""에이전트 컨테이너에 주입되는 신원 자격의 env 이름 — 클라이언트도 읽으므로 모델에 둔다."""
MAX_CREDENTIAL_CHARS = 512
"""레지스트리가 받는 자격의 최대 길이 (글자 수) — 강제 지점은 넘는 자격을 묻기 전에 거른다 (#775).
호출자가 고른 값이 레지스트리 왕복 · 400 · WARN 을 만들지 못하게."""


def agent_identity(environ: Mapping[str, str]) -> str:
    """This agent's injected identity — empty when unset or blank.

    에이전트 안에서 이 env 를 읽는 유일한 길이다 — 검사한 값과 보내는 값이 같아야 한다 (#1292).

    Raises:
        AaestroError: CONFIG/``CFG_001`` if a request header cannot carry it as it is.
    """
    identity = environ.get(ACCESS_CREDENTIAL_ENV, "")
    if not identity.strip():
        return ""
    refuse_unsendable_credential(identity, [ACCESS_CREDENTIAL_ENV])
    return identity


MAX_ASK_SUMMARY_CHARS = 1000
"""보류 요약의 상한 — 신뢰하지 않는 글이라 가린 뒤에 자른다."""


def ask_summary(text: str) -> str:
    """가린 뒤에 자르고 짝 없는 surrogate 를 바꾼다 — 강제 지점과 레지스트리가 같이 쓴다.

    자르고 가리면 ``token=`` 머리만 남은 값을 패턴이 잡지 못한다.
    """
    masked = str(mask_secrets(None, "", {"text": text})["text"])[:MAX_ASK_SUMMARY_CHARS]
    return masked.encode("utf-8", "replace").decode()


def ask_summary_of(value: Any) -> str:
    """구조 (dict · list) 를 키 이름으로 가린 뒤 직렬화해 :func:`ask_summary` 에 넘긴다.

    직렬화한 뒤의 문자열 마스커는 공백에서 멈춰 ``{"password": "a b c"}`` 의 ``b c`` 를 남긴다.
    ``value`` 는 고치지 않는다 — 가린 사본만 만든다.
    """
    masked = mask_secrets(None, "", {"value": value})["value"]
    return ask_summary(json.dumps(masked, ensure_ascii=False))


class ResourceKind(StrEnum):
    """What a permission is about."""

    MEMORY = "memory"
    EGRESS = "egress"
    MCP_TOOL = "mcp_tool"
    A2A = "a2a"
    MODEL = "model"
    """모델 API 종단 — 대상은 provider 이름 (#399). 호스트가 아니라 CONNECT 목적지와 섞이지
    않는다."""
    DECISION = "decision"
    """결정 provider 종단 — 대상은 결정 provider 이름 (#740). 모델 provider 와 이름 공간이 겹칠 수
    있어 ``model`` 과도 갈린다."""


class Mode(StrEnum):
    """Memory access mode — other kinds have none."""

    RO = "ro"
    RW = "rw"


class Effect(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"
    # 사용자 에이전트에게 주려던 넓히기 — 운영자가 승인하기 전에는 판정에 쓰이지 않는다 (#1183)
    PENDING = "pending"


class Outcome(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"
    """허용된 대상이지만 사람의 승인이 필요하다 — 보류가 생기기 전까지 강제 지점은 거부로 다룬다."""


ASKABLE_KINDS = frozenset({ResourceKind.MCP_TOOL, ResourceKind.EGRESS})
"""운영자가 ``ask`` 로 지정할 수 있는 자원 종류 (#1071) — 붙잡아 둘 수 있는 외부 호출만."""


def mode_problem(kind: ResourceKind, mode: Mode | None, *, memory_needs_mode: bool) -> str | None:
    """What is wrong with this (kind, mode) pair, or None.

    모드는 메모리에만 있다. 다른 종류에 모드를 받아 주면 ``egress, rw`` 가 "자원 전체" 기록으로
    조용히 저장되어, 요청자가 뜻한 것과 다른 권한이 남는다.
    """
    if kind is not ResourceKind.MEMORY:
        return None if mode is None else "mode applies to memory only"
    if mode is None and memory_needs_mode:
        return "a memory request must name its mode (ro or rw)"
    return None


OPERATOR = "operator"
"""운영자가 결정한 기록의 ``decided_by``."""

DECLARATION = "declaration"
"""선언에서 온 판정의 출처."""


@dataclass(frozen=True)
class Rule:
    """One stored grant or revocation.

    Attributes:
        rule_id: 기록 id.
        agent: 대상 에이전트.
        kind / target / mode: 무엇에 대한 것인가. ``mode`` 는 memory 만 쓴다.
            회수에서 ``mode=rw`` 는 "쓰기만 회수"(ro 로 강등), ``None``/``ro`` 는 전부 회수다.
        effect: 부여(allow), 회수(deny), 물어보기(ask).
        reason / requested_by / decided_by: 출처 — 모든 기록은 누가 왜 결정했는지 남긴다.
        created_at / expires_at / lifted_at: epoch 초. 부여는 만료가 필수다.
    """

    rule_id: str
    agent: str
    kind: ResourceKind
    target: str
    effect: Effect
    decided_by: str
    reason: str
    created_at: float
    mode: Mode | None = None
    requested_by: str = ""
    expires_at: float | None = None
    lifted_at: float | None = None

    def active(self, now: float) -> bool:
        if self.lifted_at is not None:
            return False
        return self.expires_at is None or now < self.expires_at

    def covers(self, kind: ResourceKind, target: str, mode: Mode | None) -> bool:
        """이 기록이 요청된 (종류, 대상, 모드) 에 해당하는가."""
        if self.kind is not kind or self.target != target:
            return False
        if kind is not ResourceKind.MEMORY:
            return True
        if self.effect is Effect.DENY:
            # 쓰기만 회수한 기록은 쓰기 요청에만 해당한다
            return self.mode is not Mode.RW or mode is Mode.RW
        # 부여는 요청 모드 이상이어야 한다 — ro 부여로 쓰기를 열지 않는다
        return self.mode is Mode.RW or mode is not Mode.RW


class AskStatus(StrEnum):
    """Where a held call stands (#1072) — ``pending`` 만 결정할 수 있다."""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"


SYSTEM_TIMEOUT = "system:timeout"
"""마감이 지나 만료된 보류의 ``decided_by``."""

SYSTEM_REMEMBERED = "system:remembered"
"""기억된 승인 (``remember: task``, #1074) 으로 곧바로 승인된 보류의 ``decided_by``."""

REMEMBER_TASK = "task"
"""승인 기억의 범위 — 같은 (에이전트, 종류, 대상, 주장한 태스크 id) 의 다음 보류 (#1074)."""

REMEMBER_ALWAYS = "always"
"""영구 승인 — 그 (에이전트, 종류, 대상) 의 ask 지정을 해제한다 (#1075). 새 권한이 아니다."""


@dataclass(frozen=True)
class PendingAsk:
    """One call an enforcement point holds until an operator decides it (#1072).

    Attributes:
        pending_id: 레지스트리가 발급한 id.
        agent / kind / target: 붙잡힌 호출 — ``kind`` 는 ``ASKABLE_KINDS`` 만.
        summary: 호출 인자의 요약 — 신뢰하지 않는 글이라 잘리고 비밀값이 가려진 채 저장된다.
            로그 · 메트릭 · 에러에는 싣지 않는다.
        created_at / deadline: epoch 초. 마감은 레지스트리가 설정 (``access.ask_timeout_s``) 으로
            정한다 — 호출자가 고르지 않는다.
        status / decided_by / decided_at / reason: 결말. ``decided_by`` 는 ``operator`` ·
            ``system:timeout`` · ``system:remembered``, ``reason`` 은 운영자 선택이고 로그에
            싣지 않는다.
        claimed_task_id: agentd 가 **주장한** 태스크 id (#1074) — 승인 기억의 열쇠일 뿐 인증된
            값이 아니다.
        remember: 운영자가 승인과 함께 고른 기억 범위 — ``task`` · ``always`` 또는 None.
        claimed_caller: agentd 가 **주장한** 태스크의 A2A 호출자 (#1074) — Control 공간이면 None.
            태스크 상태의 키가 (호출자, 태스크 id) 라 기억의 열쇠에도 든다. 인증된 값이 아니다.
    """

    pending_id: str
    agent: str
    kind: ResourceKind
    target: str
    summary: str
    created_at: float
    deadline: float
    status: AskStatus = AskStatus.PENDING
    decided_by: str | None = None
    decided_at: float | None = None
    reason: str | None = None
    claimed_task_id: str | None = None
    remember: str | None = None
    claimed_caller: str | None = None


@dataclass(frozen=True)
class Decision:
    """The answer an enforcement point acts on."""

    agent: str
    kind: ResourceKind
    target: str
    mode: Mode | None
    outcome: Outcome
    decided_by: str
    """판정을 만든 것 — ``declaration`` / ``operator`` / 권한 에이전트 이름 / ``default``."""
    version: int
    """판정 시점의 레지스트리 버전 — 강제 지점이 캐시를 이 번호로 무효화한다."""
    valid_until: float | None = None
    """이 판정을 바꿀 수 있는 가장 이른 만료 (epoch 초). 만료는 버전을 올리지 않으므로, 강제 지점은
    이 시각을 넘겨 판정을 캐시하지 않는다 — 레지스트리에 닿지 않는 동안에도 (자기 시계로 안다)."""

    @property
    def allowed(self) -> bool:
        return self.outcome is Outcome.ALLOW


__all__ = [
    "ACCESS_CREDENTIAL_ENV",
    "agent_identity",
    "ASKABLE_KINDS",
    "SYSTEM_TIMEOUT",
    "SYSTEM_REMEMBERED",
    "REMEMBER_ALWAYS",
    "REMEMBER_TASK",
    "AskStatus",
    "DECLARATION",
    "mode_problem",
    "OPERATOR",
    "Decision",
    "Effect",
    "Mode",
    "Outcome",
    "PendingAsk",
    "ResourceKind",
    "Rule",
]
