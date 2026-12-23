"""Template source reading, syntax checks and publish-time vetting.

템플릿 원문 읽기 · 구문 검사 · 게시 검증 — 로드 (``MOD_003``) 와 렌더 (``MOD_004``) 가 함께 쓴다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jinja2 import StrictUndefined, TemplateAssertionError, TemplateSyntaxError, meta, nodes

from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    printable_label,
    raise_detached,
)
from aaestro.modules.boundary import (
    DEFAULT_RENDER_LIMIT,
    MAX_TEMPLATE_BYTES,
    GuardedEnvironment,
    TemplateTooComplexError,
    UnsupportedSyntaxError,
    check_syntax,
)
from aaestro.modules.registry import inside


def _inside_root(root: Path, candidate: Path) -> Path | None:
    """``candidate`` 의 실제 경로가 버전 디렉토리의 실제 경로 안이면 그 경로, 아니면 None (#408).

    OS 는 링크를 따라간 뒤 ``..`` 를 적용하므로 루트 안 링크와 ``..`` 를 엮으면 문자열 검사를
    통과한 채 밖을 읽는다. 해석한 경로를 돌려준다 — 검사한 경로로 읽어야 한다.
    """
    try:
        return inside(root, candidate)
    except ValueError:  # NUL 이 든 경로 — resolve 가 던진다
        return None


def _read_capped(path: Path) -> str:
    """템플릿을 상한 근처까지만 읽는다 (#769) — ``read_text`` 와 같은 디코딩 · 개행 변환.

    글자 수 기준으로 ``MAX_TEMPLATE_BYTES + 1`` 까지만 읽으면 상한을 넘는 파일은
    ``_check_source`` 의 바이트 검사가 그대로 거절한다.
    상한 뒤에 있는 디코딩 오류는 bytes 거절로 나간다.
    """
    with path.open(encoding="utf-8") as handle:
        return handle.read(MAX_TEMPLATE_BYTES + 1)


def _is_file(candidate: Path) -> bool:
    """``Path.is_file`` — 경로로 쓸 수 없는 값 (너무 긴 이름, NUL) 도 "없음" 이다.

    ``is_file`` 은 ``ENAMETOOLONG`` 과 NUL 이 든 경로에서 예외를 올린다. 선언의 ``file`` 은 어떤
    문자열이든 올 수 있으므로 그대로 두면 로더가 traceback 으로 터진다.
    """
    try:
        return candidate.is_file()
    except (OSError, ValueError):
        return False


def _check_source(source: str, ref: str, template: str, code: ErrorCode) -> None:
    """경계를 우회하는 구문을 거절한다 — 템플릿 원문은 싣지 않는다.

    같은 검사를 로드 (``MOD_003`` — 모듈이 잘못 게시됐다) 와 렌더 (``MOD_004``) 가 쓴다.
    """
    label = printable_label(template)
    try:
        check_syntax(source)
    except TemplateTooComplexError as err:
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=code,
            message=f"template is too complex to compile: {label}",
            details={"promptset": ref, "template": label, "kind": err.kind, "limit": err.limit},
        ) from err
    except UnsupportedSyntaxError as err:
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=code,
            message=f"template uses unsupported syntax: {label}",
            details={"promptset": ref, "template": label, "node": err.kind, "line": err.line},
        ) from err
    except TemplateSyntaxError as err:
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=code,
            message=f"template syntax is invalid: {label}",
            details={"promptset": ref, "template": label, "line": err.lineno},
        ) from err
    except MemoryError:
        raise
    except Exception as err:
        raise_detached(_uncompilable(err, ref, template, code))


def _uncompilable_reason(err: Exception, label: str) -> tuple[str, str | None]:
    """파서 · 컴파일러가 던진 예외를 (사유, 원인 종류 이름) 으로 — 예외 문자열은 쓰지 않는다.

    예외 문자열에 템플릿 조각이 실릴 수 있어 종류 이름만 싣는다.
    """
    if isinstance(err, TemplateAssertionError):
        # 컴파일이 이름을 해석하다 만난 없는 필터 · test — 구문 오류가 아니다
        return f"template uses unknown filters or tests: {label}", None
    if isinstance(err, TemplateSyntaxError):
        return f"template syntax is invalid: {label} (line {err.lineno})", None
    if isinstance(err, RecursionError):
        # 깊은 중첩 — 파서 · 컴파일러가 던진다
        return f"template nesting is too deep: {label}", None
    if isinstance(err, SyntaxError):
        # 컴파일러가 만든 파이썬 코드가 언어 한도 (정적 중첩 블록 20) 를 넘는다
        return f"template is too complex to compile: {label}", None
    # 정수 리터럴 한도의 ValueError 등
    return f"template could not be compiled: {label}", type(err).__name__


def _uncompilable(err: Exception, ref: str, template: str, code: ErrorCode) -> AaestroError:
    """파싱 · 컴파일 실패를 typed 에러로 — 로드는 MOD_003, 렌더는 MOD_004."""
    label = printable_label(template)
    reason, cause = _uncompilable_reason(err, label)
    details: dict[str, Any] = {"promptset": ref, "template": label}
    if cause is not None:
        details["cause"] = cause
    return AaestroError(category=ErrorCategory.MODULE, code=code, message=reason, details=details)


MAX_REPORTED_NAMES = 10
"""거절 사유에 싣는 이름의 상한 — 템플릿이 만든 이름이라 개수와 길이를 묶는다."""


def _vet_template(
    source: str, ref: str, template: str, declared: frozenset[str], locale: str | None
) -> None:
    """게시 검증 — 구문 검사에 더해 렌더 환경으로 컴파일하고 선언 밖의 이름을 거절한다 (#716).

    ``check_syntax`` 는 파싱까지다 — 없는 필터 · 테스트와 제거된 전역 (``lipsum``) · 선언하지 않은
    변수는 이름 해석에서 드러난다. 렌더하지 않는다 (코드 실행 없음). 값 · 원문은 싣지 않는다.
    """
    environment = GuardedEnvironment(
        output_limit=DEFAULT_RENDER_LIMIT, autoescape=False, undefined=StrictUndefined
    )
    # 사유 · details 에 실리는 이름은 모두 정제한다 — 선언의 키는 제어 문자를 담을 수 있다
    label = printable_label(template)
    locale_details: dict[str, Any] = {} if locale is None else {"locale": printable_label(locale)}
    names: list[str] = []
    cause: str | None = None
    try:
        _check_source(source, ref, label, ErrorCode.MOD_003)
        tree = environment.parse(source)
        environment.compile(tree)
        # 컴파일은 조건 자리의 없는 test 를 지나친다 — AST 의 이름을 환경과 직접 대조한다
        names = [
            node.name
            for node in tree.find_all((nodes.Filter, nodes.Test))
            if node.name
            not in (environment.filters if isinstance(node, nodes.Filter) else environment.tests)
        ]
        if names:
            reason = f"template uses unknown filters or tests: {label}"
        else:
            names = sorted(
                meta.find_undeclared_variables(tree) - declared - set(environment.globals)
            )
            reason = f"template uses undeclared names: {label}"
    except AaestroError as err:
        # 구문 거절 — 다른 게시 거절과 같이 locale 을 싣고 원인 (파서 예외) 은 끊는다
        raise_detached(
            AaestroError(
                category=err.category,
                code=err.code,
                message=err.message,
                details={**err.details, **locale_details},
            )
        )
    except MemoryError:
        raise
    except Exception as err:
        reason, cause = _uncompilable_reason(err, label)
    else:
        if not names:
            return
    details: dict[str, Any] = {"promptset": ref, "template": label, **locale_details}
    if cause is not None:
        details["cause"] = cause
    if names:
        details["names"] = [printable_label(n) for n in sorted(set(names))[:MAX_REPORTED_NAMES]]
    raise AaestroError(
        category=ErrorCategory.MODULE, code=ErrorCode.MOD_003, message=reason, details=details
    ) from None
