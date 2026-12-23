"""Module reference resolution.

모듈 참조(``{type}/{name}@{version}``)를 실제 경로로 해석하는 유일한 경로.
경로 하드코딩을 금지하기 위해 모든 모듈 로드는 registry 를 거친다.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from pydantic import BaseModel, ConfigDict, ValidationError

from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    field_problems,
    printable_label,
    raise_detached,
)
from aaestro.core.manifest import ParsedModuleRef
from aaestro.core.yamlio import YamlReadError, load_yaml_file
from aaestro.modules.skilltree import SkillViolation, check_links

MODULE_FILENAMES: dict[str, str] = {
    "skillsets": "skillset.yaml",
    "promptsets": "promptset.yaml",
    "memorysets": "memoryset.yaml",
    "decisionsets": "decisionset.yaml",
    "skillpacks": "skillpack.yaml",
}
"""모듈 타입별 선언 파일 이름. agents/graphs 는 별도 규칙을 따른다."""

MODULE_KINDS: dict[str, str] = {
    "skillsets": "Skillset",
    "promptsets": "Promptset",
    "memorysets": "Memoryset",
    "decisionsets": "Decisionset",
    "skillpacks": "Skillpack",
    "agents": "Agent",
    "graphs": "Graph",
}
"""ref 타입 ↔ yaml ``kind`` 대응 — integrity 검증에 사용."""


class ModulePath(BaseModel):
    """A resolved module location.

    해석된 모듈 위치 — 선언 파일과 모듈 루트 디렉토리를 함께 제공한다.
    """

    model_config = ConfigDict(frozen=True)

    ref: ParsedModuleRef
    root: Path
    manifest_file: Path

    @property
    def type(self) -> str:
        """모듈 타입 (``skillsets`` 등)."""
        return self.ref.type

    @property
    def name(self) -> str:
        """모듈 이름."""
        return self.ref.name

    @property
    def version(self) -> str:
        """모듈 버전."""
        return self.ref.version


@dataclass(frozen=True)
class RegistryRoots:
    """Per-type resolution roots.

    ref 타입별 해석 루트. config 의 ``registry.roots`` 와 1:1 대응한다.
    """

    skillsets: Path
    promptsets: Path
    memorysets: Path
    agents: Path
    graphs: Path
    groups: Path
    # 기본값을 둔다 — 필드를 필수로 늘리면 루트를 직접 조립하는 기존 호출이 전부 깨진다.
    # None 이면 for_type 이 MOD_001 로 답한다 (조용히 다른 루트를 쓰지 않는다)
    skillpacks: Path | None = None
    decisionsets: Path | None = None
    channels: Path | None = None

    @classmethod
    def under(cls, base: Path) -> RegistryRoots:
        """Build the default layout under a repository root.

        레포 루트 기준 기본 배치를 만듭니다.
        """
        return cls(
            skillsets=base / "modules" / "skillsets",
            promptsets=base / "modules" / "promptsets",
            memorysets=base / "modules" / "memorysets",
            skillpacks=base / "modules" / "skillpacks",
            decisionsets=base / "modules" / "decisionsets",
            agents=base / "agents",
            graphs=base / "graphs",
            groups=base / "groups",
            channels=base / "channels",
        )

    def for_type(self, module_type: str) -> Path:
        """타입에 대응하는 해석 루트를 반환한다."""
        root = getattr(self, module_type, None)
        if root is None:
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_001,
                message=f"no registry root configured for module type: {module_type}",
            )
        return Path(root)


class ModuleRegistry:
    """Filesystem-backed module registry.

    파일시스템 기반 모듈 레지스트리 (v0.1). ``resolve`` 가 유일한 해석 경로이며,
    게시된 버전 디렉토리는 불변으로 취급한다.
    """

    def __init__(self, roots: RegistryRoots) -> None:
        self._roots = roots

    @classmethod
    def under(cls, base: Path) -> ModuleRegistry:
        """Create a registry rooted at a repository directory.

        레포 루트 기준 레지스트리를 만듭니다.
        """
        return cls(RegistryRoots.under(base))

    @property
    def roots(self) -> RegistryRoots:
        """해석 루트 설정."""
        return self._roots

    def parse(self, ref: str) -> ParsedModuleRef:
        """Parse a module reference.

        모듈 참조를 파싱합니다.

        Args:
            ref: Module reference in ``{type}/{name}@{version}`` format.

        Returns:
            The parsed reference.

        Raises:
            AaestroError: MODULE/``MOD_001`` if the reference is malformed.
        """
        try:
            return ParsedModuleRef.parse(ref)
        except ValueError as err:
            raise _invalid_ref(ref) from err

    def resolve(self, ref: str) -> ModulePath:
        """Resolve a module reference to a filesystem path.

        모듈 참조 문자열을 실제 경로로 해석합니다.
        게시된 버전 디렉토리가 없으면 ``MOD_001`` 을 발생시킵니다.

        Args:
            ref: Module reference in ``{type}/{name}@{version}`` format.

        Returns:
            Resolved module path with a verified declaration file.

        Raises:
            AaestroError: MODULE/``MOD_001`` if the reference cannot be resolved,
                ``MOD_003`` if a link inside the module directory leaves it.
        """
        parsed = self.parse(ref)
        root = self._roots.for_type(parsed.type)

        if parsed.type == "agents":
            module_root = root / parsed.name
            manifest_file = module_root / "manifest.yaml"
        elif parsed.type == "graphs":
            module_root = root
            manifest_file = root / f"{parsed.name}.yaml"
        else:
            module_root = root / parsed.name / parsed.version
            manifest_file = module_root / MODULE_FILENAMES[parsed.type]

        if not manifest_file.is_file():
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_001,
                message=f"module not found: {ref}",
                details={"module_ref": ref, "expected_path": str(manifest_file)},
            )
        if inside(root, manifest_file) is None:
            # 모듈 루트 안의 링크가 밖을 가리키면 루트 밖 코드와 선언을 모듈로 로드한다 (#273)
            raise AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_001,
                message=f"module resolves outside the registry root: {ref}",
                details={"module_ref": ref},
            )

        if parsed.type in _LINK_CHECKED_TYPES:
            _check_module_links(module_root, ref)

        return ModulePath(ref=parsed, root=module_root, manifest_file=manifest_file)

    def load_document(self, ref: str) -> tuple[ModulePath, dict[str, Any]]:
        """Resolve a reference and load its declaration document.

        참조를 해석하고 선언 문서를 로드합니다. ``kind``/``name``/``version`` 이
        ref 와 일치하는지 검증합니다 (integrity check).

        Args:
            ref: Module reference.

        Returns:
            The resolved path and the parsed YAML mapping.

        Raises:
            AaestroError: MODULE/``MOD_003`` if the document is unreadable or
                inconsistent with the reference.
        """
        path = self.resolve(ref)
        document = _read_yaml(path.manifest_file, ref)
        _check_integrity(document, path, ref)
        return path, document


_LINK_CHECKED_TYPES = frozenset(MODULE_FILENAMES) - {"skillpacks"}
"""버전 디렉토리 전체의 링크를 보는 타입.

skillpack 은 로더가 skill 마다 더 엄격하게 본다 (04 Skillpack Rules 4) — 여기서 먼저 보면
그 에러 (어느 skill 의 무엇) 가 덜 구체적인 것으로 바뀐다. agents · graphs 는 루트가
디렉토리 하나가 아니라 선언 파일 하나다."""


def _invalid_ref(ref: str) -> AaestroError:
    # ref 는 형식을 통과하지 못한 문자열이다 — 디렉토리 이름에서 왔으면 제어문자가 터미널로 간다
    label = printable_label(ref)
    return AaestroError(
        category=ErrorCategory.MODULE,
        code=ErrorCode.MOD_001,
        message=f"invalid module ref: {label}",
        details={"module_ref": label},
    )


def _check_module_links(module_root: Path, ref: str) -> None:
    """버전 디렉토리 안의 링크가 그 디렉토리 밖에 닿으면 거절한다 — import · 읽기 **전에** (#408).

    선언 파일의 최종 경로만 보면 ``skills/*.py`` · ``templates/*.j2`` 가 루트 밖 파일로 이어져도
    통과한다. 로더는 그 파일을 import 하거나 프롬프트로 읽는다.
    """
    try:
        check_links(module_root, scope="module")
    except SkillViolation as violation:
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_003,
            message=f"invalid module file in {ref}: {violation.problem}",
            details={
                "module_ref": ref,
                "errors": [{"field": violation.field, "problem": violation.problem}],
            },
        ) from None
    except OSError:
        # OSError 문자열은 경로를 싣는다 — 모듈 안의 파일 이름은 신뢰하지 않는 입력이다
        raise_detached(
            AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_003,
                message=f"module directory cannot be read: {ref}",
                details={"module_ref": ref},
            )
        )


def inside(root: Path, path: Path) -> Path | None:
    """``path`` 의 정규 경로가 ``root`` 안이면 그 경로, 아니면 None.

    링크 순환이나 읽을 수 없는 구간은 밖으로 본다. Python 3.13+ 의 non-strict ``resolve()`` 는
    순환에서 예외 없이 링크가 남은 경로를 돌려주고 (3.12 는 RuntimeError), 권한 없는 구간도
    무시하므로, 해석을 마친 경로에 링크가 남아 있는지 직접 확인한다 — 이 확인의 OSError (3.12 의
    ``is_symlink`` 는 EACCES 를 던진다) 도 밖이다. 없는 경로는 허용해야 해서 strict 를 쓰지 못한다.
    """
    try:
        resolved = path.resolve()
        base = root.resolve()
        if any(_is_link(part) for part in (resolved, *resolved.parents)):
            return None
    except (OSError, RuntimeError):
        return None
    return resolved if resolved.is_relative_to(base) else None


def _is_link(path: Path) -> bool:
    """없는 경로는 링크가 아니다. 권한 없는 구간은 is_symlink 가 버전마다 달라 lstat 로 본다."""
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _read_yaml(file: Path, ref: str) -> dict[str, Any]:
    """선언 yaml 을 읽어 매핑으로 반환한다."""
    try:
        raw = load_yaml_file(file)
    except YamlReadError as err:
        raise_detached(
            AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_003,
                message=f"failed to read module declaration: {ref}",
                details={"module_ref": ref, "path": str(file), "reason": err.reason},
            )
        )

    if not isinstance(raw, dict):
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_003,
            message=f"module declaration must be a mapping: {ref}",
            details={"module_ref": ref, "path": str(file)},
        )
    return raw


def _check_integrity(document: dict[str, Any], path: ModulePath, ref: str) -> None:
    """문서의 kind/name/version 이 ref 와 일치하는지 확인한다."""
    # 메시지는 **기대 값 (ref 에서 온 것) 만** 말한다. 이 검사는 스키마 검증보다 먼저 돌아 선언에
    # 적힌 값이 어떤 문자열이든 될 수 있다 — 보간하면 선언의 값이 에러 · 로그로 나간다
    expected_kind = MODULE_KINDS[path.type]
    if document.get("kind") != expected_kind:
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_003,
            message=f"module kind mismatch: declaration is not a {expected_kind}",
            details={"module_ref": ref},
        )

    metadata = document.get("metadata")
    if not isinstance(metadata, dict):
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_003,
            message=f"module declaration is missing metadata: {ref}",
            details={"module_ref": ref},
        )

    if metadata.get("name") != path.name:
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_003,
            message=(
                f"module name mismatch: declaration names a different module than the ref "
                f"({path.name})"
            ),
            details={"module_ref": ref},
        )

    if metadata.get("version") != path.version:
        raise AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_003,
            message=(
                f"module version mismatch: declaration names a different version than the ref "
                f"({path.version})"
            ),
            details={"module_ref": ref},
        )


def reject_module(ref: str, err: ValidationError) -> NoReturn:
    """Convert a pydantic validation error at the module boundary and raise it.

    모듈 경계에서 pydantic 검증 실패를 ``MOD_003`` 으로 변환해 던집니다 (원인 체인은 끊는다 —
    :func:`~aaestro.core.errors.raise_detached`).
    """
    problems = field_problems(err)
    # 이 프레임은 던지는 에러의 traceback 에 남는다 — 입력 값을 실은 원인을 지역 변수로 두지 않는다
    del err
    raise_detached(
        AaestroError(
            category=ErrorCategory.MODULE,
            code=ErrorCode.MOD_003,
            message=f"module schema validation failed: {ref}",
            details={"module_ref": ref, "errors": problems},
        )
    )
