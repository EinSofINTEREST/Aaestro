"""Channel declaration (``channels/<name>.yaml``) — pure schema.

채널 선언 스키마. 외부 메신저 대화를 그래프 · 에이전트 호출에 잇는 배선이다.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    field_validator,
    model_validator,
)

from aaestro.core.identifiers import identifier_problem
from aaestro.core.manifest import FRAMEWORK_ENV_PREFIX, AgentName, Metadata


def _identifier(value: str) -> str:
    # 사유 종류만 싣는다 — 받은 값은 싣지 않는다 (core/identifiers.py 의 관례)
    problem = identifier_problem(value)
    if problem is not None:
        raise ValueError(f"invalid identifier: {problem}")
    return value


Identifier = Annotated[StrictStr, AfterValidator(_identifier)]
""" 식별자 규칙 (비어 있지 않음 · 128자 이하 · 출력 가능 · 앞뒤 공백 없음) 을 지난 문자열."""


def _check_env_key(value: str | None) -> str | None:
    if value is None:
        return None
    if not value or value.startswith(FRAMEWORK_ENV_PREFIX):
        raise ValueError(f"secret env key must be non-empty, not {FRAMEWORK_ENV_PREFIX}*")
    if any(ch.isspace() or ch in "=\0" for ch in value):
        raise ValueError("secret env key must not contain whitespace, '=' or NUL")
    return value


class ChannelSecrets(BaseModel):
    """Env key names holding the platform credentials (names only, never values)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    app: str | None = None
    bot: str

    _keys = field_validator("app", "bot")(_check_env_key)


class BindingMatch(BaseModel):
    """Which conversations a binding takes: one chat id, or direct messages."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    chat: Identifier | None = None
    direct: StrictBool | None = None

    @field_validator("direct")
    @classmethod
    def _only_true(cls, value: bool | None) -> bool | None:
        if value is False:
            raise ValueError("direct must be true when given")
        return value

    @model_validator(mode="after")
    def _exactly_one(self) -> BindingMatch:
        if (self.chat is None) == (self.direct is None):
            raise ValueError("match needs exactly one of chat or direct")
        return self


MAX_HISTORY_TURNS = 1000
"""``history_turns`` 의 상한 — 창이 이보다 크면 접기가 사실상 돌지 않는다."""


class BindingTarget(BaseModel):
    """What a matched message talks to — a session's graph or agent target (#1166).

    채널 바인딩 대상이자 control plane 세션 대상 (`orchestrator.session_runs.SessionTarget`) 이다 —
    규칙은 이 모델 한 곳에만 있다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    graph: AgentName | None = None
    agent: AgentName | None = None
    deployment: Identifier | None = None
    input_key: Identifier
    history_key: Identifier | None = None
    reply_key: Identifier | None = None
    result_key: Identifier | None = None
    idle_close_s: float | None = Field(default=None, gt=0, strict=True, allow_inf_nan=False)
    history_turns: int | None = Field(default=None, ge=1, le=MAX_HISTORY_TURNS, strict=True)
    compactor: AgentName | None = None
    compactor_template: Identifier | None = None

    @model_validator(mode="after")
    def _consistent(self) -> BindingTarget:
        if (self.graph is None) == (self.agent is None):
            raise ValueError("target needs exactly one of graph or agent")
        if self.reply_key is not None and self.agent is None:
            raise ValueError("reply_key is only valid with an agent target")
        if self.result_key is not None and self.graph is None:
            raise ValueError("result_key is only valid with a graph target")
        if self.history_key is not None and self.history_key == self.input_key:
            # 같은 키면 이력이 이번 메시지를 덮어 본문이 run 에 닿지 않는다
            raise ValueError("history_key must differ from input_key")
        if (self.compactor is None) != (self.compactor_template is None):
            raise ValueError("compactor and compactor_template go together")
        if self.history_key is None and (
            self.history_turns is not None or self.compactor is not None
        ):
            raise ValueError("history_turns and compactor need a history_key")
        return self


Followup = Literal["steer", "new_run", "ignore"]
"""진행 중 run 이 있는 세션에 온 메시지를 어떻게 할지 — control plane 세션의 ``followup``."""


DeliverKind = Literal["run_result", "run_failed", "approval_request", "feedback_prompt"]
"""채널이 대화로 보내는 run 결말의 종류 — 선언한 것만 보낸다. ``feedback_prompt`` 는 완료 메시지에
평가 버튼을 붙인다 (#1092)."""


class Binding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    match: BindingMatch
    target: BindingTarget
    deliver: tuple[DeliverKind, ...] = ()
    followup: Followup = "new_run"

    @model_validator(mode="after")
    def _deliverable(self) -> Binding:
        if len(set(self.deliver)) != len(self.deliver):
            raise ValueError("deliver repeats a kind")
        if self.deliver and self.target.graph is None:
            raise ValueError("deliver is only valid with a graph target")
        if "run_result" in self.deliver and self.target.result_key is None:
            raise ValueError("deliver run_result needs target.result_key")
        if self.target.agent is not None and self.followup != "new_run":
            # 에이전트 세션의 steer · ignore 는 정하지 않았다 (#1084) — 기본값만 받는다
            raise ValueError("followup is only new_run with an agent target")
        return self


class ChannelUsers(BaseModel):
    """Allowed platform user ids — an empty list allows nobody (fail closed)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    allow: tuple[Identifier, ...]
    approvers: tuple[Identifier, ...] = ()
    """Who may press approve / reject on a gate notice — a subset of ``allow``; empty = none."""

    @model_validator(mode="after")
    def _approvers_allowed(self) -> ChannelUsers:
        if len(set(self.approvers)) != len(self.approvers):
            raise ValueError("approvers repeats a user")
        if not set(self.approvers) <= set(self.allow):
            raise ValueError("approvers must be a subset of allow")
        return self


class ChannelSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: Literal["slack", "telegram"]
    secrets: ChannelSecrets
    bindings: tuple[Binding, ...] = Field(min_length=1)
    users: ChannelUsers

    @model_validator(mode="after")
    def _secrets_match_platform(self) -> ChannelSpec:
        if self.platform == "slack" and self.secrets.app is None:
            raise ValueError("slack channels need secrets.app and secrets.bot")
        if self.platform == "telegram" and self.secrets.app is not None:
            raise ValueError("telegram channels take only secrets.bot")
        if self.secrets.app == self.secrets.bot:
            raise ValueError("secrets.app and secrets.bot must be different env keys")
        seen: set[tuple[str | None, bool | None]] = set()
        for at, binding in enumerate(self.bindings):
            key = (binding.match.chat, binding.match.direct)
            if key in seen:
                # 첫 매치 규칙 때문에 닿지 않는 죽은 선언
                raise ValueError(f"bindings[{at}] repeats an earlier match and is unreachable")
            seen.add(key)
        return self

    def binding_for(self, chat: str, is_direct: bool) -> Binding | None:
        """First binding that matches the conversation, else ``None``.

        위에서부터 첫 매치. direct 바인딩은 다이렉트 대화에만 맞는다.
        """
        for binding in self.bindings:
            match = binding.match
            if (match.direct and is_direct) or (match.chat is not None and match.chat == chat):
                return binding
        return None


class ChannelManifest(BaseModel):
    """A channel definition (``channels/<name>.yaml``)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    api_version: Literal["aaestro/v1"] = Field(alias="apiVersion")
    kind: Literal["Channel"]
    metadata: Metadata
    spec: ChannelSpec

    @property
    def name(self) -> str:
        return self.metadata.name
