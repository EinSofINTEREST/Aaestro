"""Promptset declaration schema.

프롬프트셋 선언 스키마 (``promptset.yaml``) — jinja2 없이 import 된다.
"""

from __future__ import annotations

import posixpath
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from aaestro.core.agent import is_delivered_value
from aaestro.core.errors import repeated_positions
from aaestro.core.manifest import SemVer

DEFAULT_TEMPLATE = "default"
SYSTEM_TEMPLATE = "system"
"""운영자 지시 템플릿 이름 — 변수 없이 ``default_locale`` 로 렌더된다 (agentd 기동)."""


_TYPE_CHECKS: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": (list, tuple),
    "object": dict,
}

ZERO_VALUES: dict[str, type] = {
    "string": str,
    "integer": int,
    "number": int,
    "boolean": bool,
    "array": list,
    "object": dict,
}
"""필수 변수의 타입별 0값 생성자 — 입력 없이도 상한에 닿는 본문을 가르는 다시 렌더에 쓴다 (#756)."""


class VariableSpec(BaseModel):
    """A declared template variable.

    선언된 템플릿 변수 — 렌더 시 이 스키마로 검증된다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["string", "integer", "number", "boolean", "array", "object"]
    required: bool = False
    default: Any = None

    @model_validator(mode="after")
    def _check_default_matches_type(self) -> VariableSpec:
        """default 가 선언 타입과 맞는지 로드 시점에 확인한다.

        어긋난 default 는 렌더 시점에야 실패하거나, 조용히 잘못된 값으로
        렌더된다 — 모듈 로드에서 즉시 잡는다.
        """
        if self.default is not None and not self.check(self.default):
            raise ValueError(f"default value does not match declared type '{self.type}'")
        return self

    @model_validator(mode="after")
    def _check_required_has_no_default(self) -> VariableSpec:
        """required 와 default 는 서로 모순된 계약이라 로드에서 거절한다.

        required 는 호출자가 반드시 준다는 약속이고 default 는 안 줘도 된다는 약속이다.
        렌더가 default 를 적용하면 required 가 뜻을 잃고, 적용하지 않으면 default 가
        죽은 선언이 된다 — 렌더 시점의 누락 오류로 늦게 드러나기 전에 막는다.
        """
        # null default 는 default 없음과 같다 — 렌더가 구분하지 않고, 선언 여부로 가르면
        # model_dump 가 내보내는 default: None 때문에 dump -> validate 왕복이 깨진다
        if self.required and self.default is not None:
            raise ValueError("required variable must not declare a default")
        return self

    def check(self, value: Any, *, allow_delivered: bool = False) -> bool:
        """값이 선언된 타입에 맞는지 확인한다.

        ``allow_delivered`` 는 렌더 값에만 켠다 — 선언된 default 는 원래 타입 검사를 받는다.
        """
        # 전달 예산의 치환 객체는 선언 타입과 무관하게 받는다 — 값이 갈아 끼워진 것이다
        if allow_delivered and is_delivered_value(value):
            return True
        expected = _TYPE_CHECKS[self.type]
        if self.type == "integer" and isinstance(value, bool):
            return False
        if self.type == "number" and isinstance(value, bool):
            return False
        return isinstance(value, expected)


class TemplateSpec(BaseModel):
    """A template declaration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str
    variables: dict[str, VariableSpec] = Field(default_factory=dict)
    output_keys: tuple[str, ...] = ()
    """이 템플릿이 요구하는 응답 키.

    **요구하는 곳과 선언하는 곳이 같아야** 드리프트가 구조적으로 불가능하다.
    에이전트 단위로 두면 같은 에이전트가 노드마다 다른 키를 낼 수 없고,
    에이전트가 자기 배선을 알아야 하게 된다 (02 Rule 6 위반).
    """

    @field_validator("file")
    @classmethod
    def _inside_module_root(cls, value: str) -> str:
        """모듈 루트 기준 상대 경로만 — 절대 · 루트 위로 가는 경로는 루트 밖 파일을 읽는다 (#408).

        이른 거절일 뿐이다 — 문자열 정규화는 링크를 모른다 (``link/..`` 를 글자로 접는다). 실제
        경로는 읽기 직전에 다시 본다 (:func:`_inside_root`). 메시지에 값은 싣지 않는다.
        """
        normalized = posixpath.normpath(value)
        if posixpath.isabs(value) or normalized == ".." or normalized.startswith("../"):
            raise ValueError("template file must be a relative path inside the module root")
        # 파일을 가리키지 않는 값 — 루트 자신 (``.`` · 빈 값) 이나 ``..`` 로 끝나는 경로. locale
        # 오버라이드가 쓰는 ``Path(file).name`` 이 ``..`` 가 되면 디렉토리가 후보가 된다
        if PurePosixPath(value).name in ("", ".."):
            raise ValueError("template file must name a file")
        return value

    @field_validator("output_keys")
    @classmethod
    def _named_keys(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """키는 state schema 필드명과 맞물리므로 식별자 모양이어야 한다."""
        for index, key in enumerate(value):
            if not key.isidentifier():
                raise ValueError(f"output key at index {index} must be an identifier")
        repeated = repeated_positions(value)
        if repeated:
            raise ValueError(f"output keys must be unique (repeated at index {repeated})")
        return value


class PromptsetSpec(BaseModel):
    """Promptset body."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    engine: Literal["jinja2"] = "jinja2"
    default_locale: str = "en"
    templates: dict[str, TemplateSpec]

    @field_validator("templates")
    @classmethod
    def _non_empty(cls, value: dict[str, TemplateSpec]) -> dict[str, TemplateSpec]:
        """템플릿이 하나도 없는 프롬프트셋은 무의미하다."""
        if not value:
            raise ValueError("promptset must declare at least one template")
        return value

    @model_validator(mode="after")
    def _system_takes_no_variables(self) -> PromptsetSpec:
        """``system`` 은 입력 없이 렌더되므로 변수를 선언할 이유가 없다.

        required 여부 · default 유무로 갈라 예외를 두면 조합마다 다시 샌다 (#445). ``system`` 이
        없는 것은 여기서 거절하지 않는다 — 기본 실행 루프를 쓰는지는 에이전트가 안다.
        """
        system = self.templates.get(SYSTEM_TEMPLATE)
        if system is not None and system.variables:
            raise ValueError("system template must not declare variables")
        return self


class PromptsetMetadata(BaseModel):
    """Promptset metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: SemVer
    description: str | None = None


class PromptsetManifest(BaseModel):
    """``promptset.yaml`` document."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    api_version: Literal["aaestro/v1"] = Field(alias="apiVersion")
    kind: Literal["Promptset"]
    metadata: PromptsetMetadata
    spec: PromptsetSpec
