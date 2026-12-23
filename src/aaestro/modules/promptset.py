"""Promptset schema and renderer.

프롬프트셋 선언 스키마와 Jinja2 렌더러. 템플릿 변수는 선언된 스키마로 검증하며,
미선언 변수 사용은 조용한 빈 렌더링 대신 ``MOD_004`` 로 실패시킨다.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import structlog
from jinja2 import StrictUndefined
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    printable_label,
    raise_detached,
)
from aaestro.modules.boundary import (
    DEFAULT_RENDER_LIMIT,
    FENCE_COST,
    MAX_OMISSION_MARKS,
    OMISSION_NOTICE,
    TRUNCATION_NOTICE,
    Boundary,
    GuardedEnvironment,
    OperationRefusedError,
    RenderLimitError,
)
from aaestro.modules.budget import (
    DEFAULT_VARIABLE_LIMIT,
    INPUT_BUDGET_SHARE,
    NestingTooDeepError,
    UnprintableValueError,
    clip,
    weigh,
)
from aaestro.modules.promptset_schema import (
    DEFAULT_TEMPLATE,
    SYSTEM_TEMPLATE,
    ZERO_VALUES,
    PromptsetManifest,
    PromptsetMetadata,
    PromptsetSpec,
    TemplateSpec,
    VariableSpec,
)
from aaestro.modules.promptset_source import (
    _check_source,
    _inside_root,
    _is_file,
    _read_capped,
    _uncompilable,
    _vet_template,
)
from aaestro.modules.registry import ModulePath, ModuleRegistry, reject_module

__all__ = [
    "DEFAULT_TEMPLATE",
    "SYSTEM_TEMPLATE",
    "ZERO_VALUES",
    "LoadedPromptset",
    "PromptsetLoader",
    "PromptsetManifest",
    "PromptsetMetadata",
    "PromptsetSpec",
    "TemplateSpec",
    "VariableSpec",
]

log = structlog.get_logger(__name__)


class LoadedPromptset(BaseModel):
    """A promptset ready to render.

    렌더 가능한 상태로 로드된 프롬프트셋.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    ref: str
    manifest: PromptsetManifest
    root: Any
    variable_limit: int = Field(default=DEFAULT_VARIABLE_LIMIT, gt=0)
    """변수 하나의 크기 상한 — 넘으면 자르고 프롬프트와 로그에 알린다."""
    render_limit: int = Field(default=DEFAULT_RENDER_LIMIT, gt=0)
    """렌더 결과 전체의 문자 수 상한 — 넘으면 자르지 않고 실패시킨다.

    값이 쓸 수 있는 예산 (입력 무게의 합, 값 출력의 누적 길이) 도 여기서 유도한다
    (``INPUT_BUDGET_SHARE``). 값 출력은 그 예산에서 생략되므로, 이 상한에 닿는 것은 템플릿의
    정적인 글이 반복문으로 부풀려진 경우다.
    """

    @property
    def value_budget(self) -> int:
        """렌더 한 번에서 값이 쓸 수 있는 문자 수 — 입력 예산이자 출력 예산."""
        numerator, denominator = INPUT_BUDGET_SHARE
        return self.render_limit * numerator // denominator

    @property
    def template_names(self) -> frozenset[str]:
        """선언된 템플릿 이름 집합 — 그래프 node_id 호환성 검증에 사용."""
        return frozenset(self.manifest.spec.templates)

    @property
    def has_default(self) -> bool:
        """direct 요청 처리에 필요한 ``default`` 템플릿 보유 여부."""
        return DEFAULT_TEMPLATE in self.manifest.spec.templates

    def render(self, template: str, *, locale: str | None = None, **variables: Any) -> str:
        """Render a template with validated variables.

        선언된 변수 스키마로 검증한 뒤 템플릿을 렌더링합니다. 변수는 전부 태스크 입력이므로
        그 값은 경계 표시 안에 놓이고, 상한을 넘는 값은 잘리며, 값 출력이 예산을 넘으면 그 뒤의
        값은 생략됩니다 (04 Promptset Rules 2).

        Args:
            template: Template name (graph ``node_id``, or ``default``).
            locale: Optional locale override; falls back to ``default_locale``.
            **variables: Template variables.

        Returns:
            The rendered prompt text.

        Raises:
            AaestroError: MODULE/``MOD_004`` if a variable fails validation, or the
                template is missing, uses syntax that bypasses the boundary, or
                fails to render. VALIDATION/``VAL_002`` if the task input itself
                cannot be rendered (nested too deeply, unprintable number, an
                operation whose result would exceed the limits), or if the
                rendered prompt exceeds ``render_limit``.
        """
        spec = self.manifest.spec.templates.get(template)
        if spec is None:
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_004,
                message=f"template not declared: {template}",
                details={"promptset": self.ref, "template": template},
            )

        resolved = self._validate(spec, template, variables)
        source = self._read_template(spec, template, locale)
        _check_source(source, self.ref, template, ErrorCode.MOD_004)
        guarded, notices, truncated = self._guard(template, resolved)
        chosen = locale or self.manifest.spec.default_locale

        failure: AaestroError | None = None
        compiling = False
        try:
            boundary = Boundary(
                f"{self.ref}#{template}@{chosen}", guarded, output_budget=self.value_budget
            )
            # 프롬프트는 HTML 이 아니다 — autoescape 는 프롬프트를 훼손한다 (04 Promptset Rules 2)
            environment = GuardedEnvironment(
                output_limit=self.render_limit,
                autoescape=False,
                undefined=StrictUndefined,
                keep_trailing_newline=True,
                finalize=boundary,
            )
            compiling = True
            compiled = environment.from_string(source)
            compiling = False
            boundary.arm()
            body = self._collect(compiled.generate(**guarded), boundary)
        except MemoryError:
            # 삼키지 않는다 — 프로세스의 상태에 대한 신호이지 이 템플릿의 실패가 아니다
            raise
        # 템플릿은 임의 표현식을 평가한다 (0 나누기, 타입 불일치) — 어떤 실패든 typed 에러로
        # 나가야 한다
        except Exception as err:
            # 컴파일 실패는 템플릿 본문 탓이다 — 입력 탓 분류 (VAL_002) 로 가지 않는다
            failure = (
                _uncompilable(err, self.ref, template, ErrorCode.MOD_004)
                if compiling
                else self._render_failure(template, err, truncated)
            )
        if failure is not None:
            # except 밖에서 올린다 — 원인 체인을 일부러 끊는다 (07 "원인 체인 보존" 의 예외).
            # 표현식 예외의 문자열에는 값이 실리고, __cause__ · __context__ 로 남으면 로그에 샌다
            raise failure

        if boundary.omitted:
            notices.append(
                OMISSION_NOTICE.format(
                    count=boundary.omitted, marked=min(boundary.omitted, MAX_OMISSION_MARKS)
                )
            )
            log.warning(
                "template output omitted",
                module_ref=self.ref,
                template=template,
                omitted=boundary.omitted,
                budget=self.value_budget,
            )
        if boundary.marked:
            notices.insert(0, boundary.notice())
        # 안내문은 경계 밖 맨 앞에 선다 — 이 렌더 결과 안에서는 값이 안내문 앞에 끼어들 수 없다
        return "\n".join([*notices, "", body]) if notices else body

    def _collect(self, pieces: Iterator[str], boundary: Boundary) -> str:
        """렌더 조각을 모은다 — 상한을 넘는 순간 멈춘다.

        값 출력은 훅이 예산에서 생략하므로, 여기서 넘치는 것은 반복문이 부풀린 템플릿의 정적인
        글이다. 수억 자를 다 만든 뒤에 재지 않는다. 낸 자리 표시의 길이 합만큼
        (``boundary.mark_chars``, 많아야 ``OMISSION_RESERVE``) 여유를 둔다 — 출력에 남지 않은
        자리 표시도 세므로 템플릿 글이 상한을 그만큼 넘을 수 있다.
        """
        kept: list[str] = []
        length = 0
        for piece in pieces:
            length += len(piece)
            if length - boundary.mark_chars > self.render_limit:
                raise RenderLimitError(length, self.render_limit)
            kept.append(piece)
        return "".join(kept)

    def _render_failure(self, template: str, err: Exception, truncated: list[str]) -> AaestroError:
        """렌더 중의 실패를 typed 에러로 — 예외 문자열이 아니라 종류와 수치만 싣는다."""
        details: dict[str, Any] = {"promptset": self.ref, "template": template}
        if isinstance(err, RenderLimitError):
            return AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=f"rendered prompt exceeds the limit: {template}",
                details={**details, "kind": "output", "length": err.length, "limit": err.limit},
            )
        if isinstance(err, OperationRefusedError):
            return AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=f"template operation would exceed the limit: {template}",
                details={**details, "kind": "operation", "operator": err.operator},
            )
        if truncated:
            # 잘린 값에서 템플릿이 읽던 자리 (첨자 · 고정 키) 가 사라졌을 수 있다 — 템플릿의 결함이
            # 아니라 입력의 문제로 분류한다
            return AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=f"task input was truncated and the template could not render: {template}",
                details={**details, "error": type(err).__name__, "truncated": truncated},
            )
        return AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_004,
            message=f"template render failed: {template}",
            details={**details, "error": type(err).__name__},
        )

    def _guard(
        self, template: str, resolved: dict[str, Any]
    ) -> tuple[dict[str, Any], list[str], list[str]]:
        """값을 변수 상한과 렌더 한 번의 입력 예산까지 자른다.

        예산은 무게가 작은 변수부터 채운다 (같으면 선언 순서) — 분기를 고르는 짧은 값이 큰 값에
        밀려 조용히 비워지지 않게. 넘기는 값과 안내문의 순서는 선언 순서 그대로다.
        잘렸으면 프롬프트에 실을 안내문과 잘린 변수 이름을 돌려주고 WARN 을 남긴다. 로그에는 값을
        싣지 않는다: 값은 다른 태스크의 산출물이다.
        """
        weights = {name: self._weigh(template, name, value) for name, value in resolved.items()}
        remaining = self.value_budget
        kept: dict[str, Any] = {}
        limits: dict[str, int] = {}
        for name in sorted(resolved, key=lambda name: weights[name]):
            # 변수째 출력되면 붙는 표기 한 쌍도 예산에서 나간다
            limits[name] = max(min(self.variable_limit, remaining - FENCE_COST), 0)
            cut = weights[name] > limits[name]
            kept[name] = clip(resolved[name], limits[name]) if cut else resolved[name]
            spent = weights[name] if kept[name] is resolved[name] else limits[name]
            remaining = max(remaining - FENCE_COST - spent, 0)

        truncated = [name for name in resolved if kept[name] is not resolved[name]]
        notices: list[str] = []
        for name in truncated:
            notices.append(
                TRUNCATION_NOTICE.format(name=name, total=weights[name], limit=limits[name])
            )
            log.warning(
                "template variable truncated",
                module_ref=self.ref,
                template=template,
                variable=name,
                original_size=weights[name],
                limit=limits[name],
            )
        return {name: kept[name] for name in resolved}, notices, truncated

    def _weigh(self, template: str, name: str, value: Any) -> int:
        """변수 하나의 무게 — 잴 수 없는 입력은 ``VAL_002`` 로 거절한다."""
        try:
            return weigh(value)
        except (NestingTooDeepError, UnprintableValueError) as err:
            reason = (
                "is nested too deeply"
                if isinstance(err, NestingTooDeepError)
                else "holds a number too large to print"
            )
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=ErrorCode.VAL_002,
                message=f"variable '{name}' {reason}",
                details={"promptset": self.ref, "template": template},
            ) from err

    def _validate(
        self, spec: TemplateSpec, template: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        """변수 스키마 검증 — 미선언/누락/타입 불일치를 모두 차단한다."""
        undeclared = set(variables) - set(spec.variables)
        if undeclared:
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_004,
                message=f"undeclared template variables: {sorted(undeclared)}",
                details={"promptset": self.ref, "template": template},
            )

        resolved: dict[str, Any] = {}
        for name, variable in spec.variables.items():
            if name in variables:
                value = variables[name]
                if not variable.check(value, allow_delivered=True):
                    raise AaestroError(
                        category=ErrorCategory.MODULE,
                        code=ErrorCode.MOD_004,
                        message=(
                            f"variable '{name}' expected {variable.type}, "
                            f"got {type(value).__name__}"
                        ),
                        details={"promptset": self.ref, "template": template},
                    )
                resolved[name] = value
            elif variable.required:
                raise AaestroError(
                    category=ErrorCategory.MODULE,
                    code=ErrorCode.MOD_004,
                    message=f"missing required template variable: {name}",
                    details={"promptset": self.ref, "template": template},
                )
            else:
                resolved[name] = variable.default
        return resolved

    def _read_template(self, spec: TemplateSpec, template: str, locale: str | None) -> str:
        """Locale 오버라이드를 우선 적용해 템플릿 파일을 읽는다."""
        chosen = locale or self.manifest.spec.default_locale
        candidates = []
        if chosen != self.manifest.spec.default_locale:
            candidates.append(self.root / "locales" / chosen / Path(spec.file).name)
        candidates.append(self.root / spec.file)

        for candidate in candidates:
            if not _is_file(candidate):
                continue
            resolved = _inside_root(self.root, candidate)
            if resolved is None:
                # 호출자 locale 도 경로 조각이다 — 조용히 기본 템플릿으로 넘어가지 않는다
                raise AaestroError(
                    category=ErrorCategory.MODULE,
                    code=ErrorCode.MOD_004,
                    message="template file leaves the module root",
                    details={"promptset": self.ref, "template": template},
                )
            try:
                return _read_capped(resolved)
            except OSError as err:
                raise AaestroError(
                    category=ErrorCategory.MODULE,
                    code=ErrorCode.MOD_004,
                    message="failed to read template file",
                    details={"promptset": self.ref, "template": template},
                ) from err
            except UnicodeDecodeError as err:
                # 예외 문자열에 파일 바이트가 실리므로 원인 체인을 끊고 종류 이름만 싣는다
                raise_detached(
                    AaestroError(
                        category=ErrorCategory.MODULE,
                        code=ErrorCode.MOD_004,
                        message="failed to read template file",
                        details={
                            "promptset": self.ref,
                            "template": template,
                            "cause": type(err).__name__,
                        },
                    )
                )

        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_004,
            message="template file not found",
            details={"promptset": self.ref, "template": template},
        )


class PromptsetLoader:
    """Loads promptsets through the registry."""

    def __init__(self, registry: ModuleRegistry) -> None:
        self._registry = registry

    def load(self, ref: str, *, vet_names: bool = False) -> LoadedPromptset:
        """Load a promptset declaration.

        프롬프트셋을 로드합니다.

        Args:
            ref: Promptset reference (``promptsets/{name}@{version}``).
            vet_names: 게시 검증용 — 템플릿을 렌더 환경으로 컴파일하고 선언 밖의 이름을 거절한다
                (#716). agentd 기동은 켜지 않는다 (선언 밖 변수는 렌더의 ``MOD_004``, 04 Rules 1).

        Returns:
            The loaded promptset.

        Raises:
            AaestroError: MODULE/``MOD_001`` if unresolved, ``MOD_003`` if the
                declaration fails schema validation.
        """
        path, document = self._registry.load_document(ref)
        try:
            manifest = PromptsetManifest.model_validate(document)
        except ValidationError as err:
            reject_module(ref, err)

        _check_template_files(manifest, path, ref, vet_names=vet_names)
        return LoadedPromptset(ref=ref, manifest=manifest, root=path.root)


def _check_template_files(
    manifest: PromptsetManifest, path: ModulePath, ref: str, *, vet_names: bool = False
) -> None:
    """선언된 템플릿 파일이 실재하고 경계를 우회하지 않는지 로드 시점에 확인한다.

    본문은 렌더할 때마다 다시 읽으므로 강제 지점은 렌더다 — 여기서는 같은 검사로 일찍 알린다.
    """
    for name, spec in manifest.spec.templates.items():
        default = path.root / spec.file
        if not _is_file(default):
            # 어느 템플릿인지는 details 의 이름 (선언의 키) 이 말한다 — ``file`` 은 선언의 값이라
            # 메시지에 싣지 않는다 (#386)
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_003,
                message="declared template file is missing",
                details={"promptset": ref, "template": printable_label(name)},
            )
        overrides = sorted((path.root / "locales").glob(f"*/{Path(spec.file).name}"))
        for candidate in (default, *overrides):
            resolved = _inside_root(path.root, candidate)
            if resolved is None:
                raise AaestroError(
                    category=ErrorCategory.MODULE,
                    code=ErrorCode.MOD_003,
                    message="declared template file leaves the module root",
                    details={"promptset": ref, "template": printable_label(name)},
                )
            try:
                source = _read_capped(resolved)
            except OSError as err:
                raise AaestroError(
                    category=ErrorCategory.MODULE,
                    code=ErrorCode.MOD_003,
                    message="failed to read template file",
                    details={"promptset": ref, "template": printable_label(name)},
                ) from err
            except UnicodeDecodeError as err:
                # 예외 문자열에 파일 바이트가 실리므로 원인 체인을 끊고 종류 이름만 싣는다
                raise_detached(
                    AaestroError(
                        category=ErrorCategory.MODULE,
                        code=ErrorCode.MOD_003,
                        message="failed to read template file",
                        details={
                            "promptset": ref,
                            "template": printable_label(name),
                            "cause": type(err).__name__,
                        },
                    )
                )
            if vet_names:
                locale = None if candidate is default else candidate.parent.name
                _vet_template(source, ref, name, frozenset(spec.variables), locale)
            else:
                _check_source(source, ref, name, ErrorCode.MOD_003)
