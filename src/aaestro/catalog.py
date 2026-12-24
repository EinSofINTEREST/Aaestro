"""What the repository declares — agents, graphs, modules, groups.

저장소에 선언된 것을 읽는 **한 곳**. CLI `status` 와 Control Plane 카탈로그 API 가
같은 코드를 쓴다 (#240) — 조회가 CLI 에만 묶여 있으면 UI 는 "무엇으로 조립할 수
있는가" 를 알 길이 없고, CLI 만 고치고 API 를 빠뜨리는 일이 생긴다.

목록은 **읽을 수 있는 것을 돌려주고 깨진 것은 이름을 대며 따로 보고한다** —
선언 하나가 깨졌다고 카탈로그 전체가 500 이 되면 운영자는 어느 파일인지 모른다.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn, cast

from pydantic import BaseModel, ValidationError

from aaestro.core.channel import ChannelManifest
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    field_problems,
    printable_label,
    raise_detached,
)
from aaestro.core.identifiers import is_ulid
from aaestro.core.manifest import NAME_PATTERN, AgentManifest, GroupManifest
from aaestro.core.topology import GraphTopology
from aaestro.core.yamlio import YamlReadError, load_yaml_file
from aaestro.modules.decisionset import DecisionsetLoader
from aaestro.modules.memoryset import MemorysetManifest
from aaestro.modules.promptset import PromptsetLoader, PromptsetManifest
from aaestro.modules.registry import ModuleRegistry, RegistryRoots, inside
from aaestro.modules.skillpack import LoadedSkillpack, SkillpackLoader
from aaestro.modules.skillset import SkillsetManifest

MODULE_TYPES: tuple[str, ...] = (
    "skillsets",
    "promptsets",
    "memorysets",
    "skillpacks",
    "decisionsets",
)
"""API 로 읽을 수 있는 모듈 종류 — v0.1 은 전부 읽기 전용이다 (04 Registry 2)."""

PARSED_CACHE_LIMIT = 4096
"""파싱 캐시의 항목 상한 — 넘으면 통째로 비운다. 키는 실제 선언 파일 (에이전트 · 그룹 · 그래프)
뿐이라 보통은 닿지 않는다. 지운 파일의 항목이 그 이름을 다시 묻지 않아 남는 것을 묶는다."""

RECENT_WRITE_WINDOW_S = 2.0
"""mtime 이 지금에서 이만큼 안이면 캐시에 담지 않는다 (racy-git 과 같은 방식).

파일시스템의 mtime 은 coarse 시계 tick (ext4 는 수 ms) 으로 찍혀, 한 tick 안의 같은 길이 in-place
편집 (authoring 롤백의 ``write_bytes``) 은 지문을 바꾸지 않는다. 방금 쓴 파일은 매번 다시 읽고,
tick 이 지나 더 쓰일 수 없는 지문만 믿는다. 1초 tick 의 파일시스템 + 시계 오차 여유로 2초."""

_PATH_LABEL_LIMIT = 4096
"""경로 · 메시지를 정제할 때의 길이 상한 — Linux 의 PATH_MAX. 이름 하나의 상한 (64) 으로 자르면
운영자가 어느 파일인지 알 수 없다."""


def _label(text: object) -> str:
    """에러 · 목록에 싣는 경로와 메시지 — 디렉토리 이름의 제어문자가 터미널로 가지 않게 (#408)."""
    return printable_label(str(text), _PATH_LABEL_LIMIT)


@dataclass(frozen=True)
class Problem:
    """A declaration that could not be read.

    읽지 못한 선언 하나 — **어느 파일이 왜** 인지가 전부다.
    """

    path: str
    code: str
    message: str
    errors: tuple[dict[str, str], ...] = ()
    """``{field, problem}`` — 스키마 위반이면 **어느 키가 왜** 인지. 값은 싣지 않는다."""
    reason: str | None = None
    """읽기 실패의 위치와 종류 — 중복 키 (이름 · 줄), 파싱 실패 (줄 · 열). 입력 조각은 없다."""


def _problem(path: str, err: AaestroError) -> Problem:
    """에러를 Problem 으로 — 에러가 싣고 온 필드 목록을 잃지 않는다."""
    errors = err.details.get("errors")
    reason = err.details.get("reason")
    return Problem(
        path=_label(path),
        code=err.code,
        message=_label(err.message),
        errors=tuple(errors) if isinstance(errors, list) else (),
        reason=reason if isinstance(reason, str) else None,
    )


@dataclass(frozen=True)
class Listing[T: BaseModel]:
    """Parsed declarations plus the ones that failed to parse.

    파싱된 선언과 실패한 선언을 함께 담는다. 실패를 예외로 올리면 하나 때문에
    전체가 사라지고, 조용히 빼면 운영자가 빠진 줄 모른다.
    """

    items: dict[str, T] = field(default_factory=dict)
    problems: tuple[Problem, ...] = ()

    def only(self, kind: str, visible: Callable[[str, str], bool]) -> Listing[T]:
        """``visible(kind, 키)`` 인 선언과 그 문제만 — 사용자에게 남의 키가 보이지 않게 (#1108).

        문제의 키는 파일 위치에서 읽는다 — 에이전트는 디렉토리 이름, 그 밖은 파일 이름.
        """

        def key_of(problem: Problem) -> str:
            path = Path(problem.path)
            return path.parent.name if kind == "agent" else path.stem

        return Listing(
            items={k: v for k, v in self.items.items() if visible(kind, k)},
            problems=tuple(p for p in self.problems if visible(kind, key_of(p))),
        )


def load_yaml(path: Path) -> dict[str, Any]:
    """Read a YAML mapping.

    YAML 문서를 읽습니다.

    Raises:
        AaestroError: CONFIG/``CFG_001`` if the file cannot be read or parsed.
    """
    from aaestro.config import config_error

    try:
        document = load_yaml_file(path)
    except YamlReadError as err:
        raise_detached(
            config_error("cannot read yaml document", path=_label(path), reason=err.reason)
        )

    if not isinstance(document, dict):
        raise config_error("yaml document must be a mapping", path=_label(path))
    return document


def not_found(kind: str, name: str) -> AaestroError:
    """없는 대상 — 04 의 공용 매핑이 404 로 옮긴다."""
    return AaestroError(
        category=ErrorCategory.NOT_FOUND,
        code=ErrorCode.NF_001,
        message=f"unknown {kind}: {printable_label(name)}",
        details={"kind": kind, "name": printable_label(name)},
    )


def invalid_name(kind: str, name: str) -> AaestroError:
    """이름이 선언 이름 규칙을 어김 — 경로가 되기 전에 막는다 (#273)."""
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message=f"invalid {kind} name — lowercase letters, digits and single hyphens only",
        details={"kind": kind, "name": printable_label(name)},
    )


def invalid_key(kind: str, name: str) -> AaestroError:
    """에이전트 · 그래프의 키가 ULID 가 아님 (#1137) — 이름 규칙과 같은 VAL_002."""
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message=f"invalid {kind} key — must be a ULID",
        details={"kind": kind, "name": printable_label(name)},
    )


def contained(root: Path, kind: str, name: str, *parts: str, ulid: bool = False) -> Path:
    """선언 파일의 경로 — 이름을 검증하고, 해석한 경로가 루트 안에 머무는지 확인한다.

    이름이 URL 에서 곧장 파일 경로가 된다. 검증 없이 이으면 ``..`` 가 루트 밖을 가리켜,
    읽기는 루트 밖 파일을 파싱해 오류 세부로 흘리고 삭제는 루트 밖 파일을 지웠다 (#273).
    규칙 검사가 1차 방어이고, 해석한 경로의 포함 여부는 규칙이 느슨해져도 남는 2차 방어다.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` if the name breaks the rule or escapes the root.
    """
    if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
        raise invalid_name(kind, str(name))
    if ulid and not is_ulid(name):
        raise invalid_key(kind, name)
    path = root.joinpath(*parts) if parts else root / name
    resolved = inside(root, path)
    if resolved is None:
        raise invalid_name(kind, name)
    # 검사한 **정규 경로**를 돌려준다 — 원래 경로를 돌려주면 검사 뒤에 링크가 바뀌었을 때
    # 쓰기·삭제·마운트가 새 대상을 따라간다
    return resolved


def _invalid(path: Path, err: ValidationError) -> NoReturn:
    """스키마 위반을 파일 이름과 함께 — 어느 필드가 왜 인지까지."""
    problems = field_problems(err)
    # 이 프레임은 던지는 에러의 traceback 에 남는다 — 입력 값을 실은 원인을 지역 변수로 두지 않는다
    del err
    raise_detached(
        AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="declaration failed schema validation",
            details={"path": _label(path), "errors": problems},
        )
    )


_MODULE_MANIFESTS: dict[str, type[BaseModel]] = {
    "skillsets": SkillsetManifest,
    "promptsets": PromptsetManifest,
    "memorysets": MemorysetManifest,
}


def _validate_module(module_type: str, ref: str, document: dict[str, Any]) -> None:
    """모듈 선언을 종류별 스키마로 — 위반은 ``MOD_003`` 과 ``{field, problem}`` 목록."""
    try:
        _MODULE_MANIFESTS[module_type].model_validate(document)
    except ValidationError as err:
        raise_detached(
            AaestroError(
                category=ErrorCategory.MODULE,
                code=ErrorCode.MOD_003,
                message=f"module declaration failed schema validation: {ref}",
                details={"module_ref": ref, "errors": field_problems(err)},
            )
        )


def _validate_ref(
    registry: ModuleRegistry, module_type: str, ref: str
) -> dict[str, Any] | LoadedSkillpack:
    """모듈 하나를 종류별로 검증한다 — 목록과 단건이 **같은 함수**를 지난다.

    둘이 따로 분기하면 타입이 늘 때마다 어긋난다 (목록에서 빠진 모듈이 단건에서 200).
    선언 문서 (skillpack 은 로드 결과) 를 돌려준다.
    """
    if module_type == "skillpacks":
        # 읽기만 해서 전부 검증된다 (코드를 실행하지 않는다) — 선언만 맞고 담긴 skill 이
        # 표준을 어긴 팩을 게시된 것으로 넘기지 않는다
        return SkillpackLoader(registry).load(ref)
    _path, document = registry.load_document(ref)
    if module_type == "promptsets":
        # 템플릿 본문까지 읽어 agentd 기동과 같은 검사를 통과한 것만 게시한다 — 렌더 없음 (#716)
        PromptsetLoader(registry).load(ref, vet_names=True)
    elif module_type == "decisionsets":
        # calibration 라벨 세트까지 읽어 검증한다 (실 provider 호출 없음)
        DecisionsetLoader(registry).load(ref)
    else:
        # yaml 스키마 검증만이다 — 스킬 코드는 control plane 에서 실행하지 않는다 (04)
        _validate_module(module_type, ref, document)
    return document


def _skillpack_document(loaded: LoadedSkillpack) -> dict[str, Any]:
    """skillpack 단건 문서 — 선언에 skill 목록이 없어 (디렉토리가 곧 목록) 검증 결과에서 싣는다.

    `description` 같은 frontmatter 값은 싣지 않는다 — 신뢰하지 않는 입력이다 (#374).
    """
    document: dict[str, Any] = loaded.manifest.model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    document["skills"] = [
        {"name": skill.name, "files": len(skill.files)} for skill in loaded.skills
    ]
    return document


def parse_declaration[T: BaseModel](path: Path, model: type[T]) -> T:
    """Read one declaration file as ``model``.

    선언 파일 하나를 모델로 — 스키마 위반은 ``VAL_002`` 과 ``{field, problem}`` 목록으로,
    값은 싣지 않는다. CLI 도 같은 경로를 쓴다.
    """
    return _parse(path, model)


def _parse[T: BaseModel](path: Path, model: type[T]) -> T:
    try:
        return model.model_validate(load_yaml(path))
    except ValidationError as err:
        _invalid(path, err)


def _mismatch(path: Path, *, located: str) -> AaestroError:
    """선언된 이름과 파일 위치가 다르다 — 04 Registry 3 의 integrity 위반.

    기대 값 (위치에서 온 이름) 만 싣는다. 선언에 적힌 이름은 싣지 않는다 — 이름 규칙을 통과한
    문자열이라도 선언의 값이고, 운영자는 경로와 기대 이름만으로 고칠 수 있다.
    """
    return AaestroError(
        category=ErrorCategory.VALIDATION,
        code=ErrorCode.VAL_002,
        message="declared name does not match its location",
        details={"path": _label(path), "located": printable_label(located)},
    )


def _checked[T: BaseModel](
    path: Path, model: type[T], key: Callable[[T], str], *, located: str
) -> T:
    parsed = _parse(path, model)
    if key(parsed) != located:
        raise _mismatch(path, located=located)
    return parsed


_Stamp = tuple[int, int, int]


def _stamp(path: Path) -> _Stamp | None:
    """파일 지문 (inode, mtime_ns, 크기) — 원자적 교체는 inode, 다른 tick 의 편집은 mtime_ns 가
    바뀐다.

    같은 tick 안의 같은 길이 편집은 지문이 같다 — 그래서 최근에 쓴 파일은 담지 않는다
    (`RECENT_WRITE_WINDOW_S`). 못 읽으면 None (캐시 안 함).
    """
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_ino, stat.st_mtime_ns, stat.st_size)


def _collect[T: BaseModel](
    paths: Iterable[Path],
    model: type[T],
    key: Callable[[T], str],
    *,
    located: Callable[[Path], str],
    root: Path | None = None,
    ulid: bool = False,
) -> Listing[T]:
    """파싱해 이름으로 묶는다 — **위치가 곧 정체성**이다.

    목록의 키는 파일 위치(디렉토리/파일명)에서 오고, 선언 안의 이름이 그것과
    다르면 깨진 선언으로 보고한다. 그래야 목록의 키로 단건 조회가 되고,
    같은 이름을 선언한 두 파일이 서로를 조용히 덮어쓰지 못한다.
    """
    items: dict[str, T] = {}
    problems: list[Problem] = []
    for path in sorted(paths):
        if root is not None and inside(root, path) is None:
            # 조용히 건너뛰면 운영자가 왜 목록에 없는지 모른다 — 깨진 선언처럼 보고한다
            problems.append(
                Problem(
                    path=_label(path),
                    code=ErrorCode.VAL_002,
                    message="declaration resolves outside its root",
                )
            )
            continue
        if ulid and not is_ulid(located(path)):
            problems.append(
                Problem(
                    path=_label(path),
                    code=ErrorCode.VAL_002,
                    message="declaration key must be a ULID",
                )
            )
            continue
        try:
            parsed = _parse(path, model)
            if key(parsed) != located(path):
                raise _mismatch(path, located=located(path))
        except AaestroError as err:
            problems.append(_problem(str(path), err))
            continue
        items[located(path)] = parsed
    return Listing(items=items, problems=tuple(problems))


@dataclass(frozen=True)
class ModuleListing:
    """Published module versions per name, plus the ones that failed integrity."""

    items: dict[str, tuple[str, ...]] = field(default_factory=dict)
    problems: tuple[Problem, ...] = ()
    warnings: tuple[str, ...] = ()
    """게시를 막지 않는 권고 (예: 권장 길이를 넘은 SKILL.md) — problems 와 섞지 않는다."""


@dataclass(frozen=True)
class Catalog:
    """Read access to everything the repository declares.

    저장소 선언에 대한 읽기 접근. 경로 레이아웃은 `RegistryRoots` 가 정한다 —
    여기서 경로를 하드코딩하지 않는다 (04 Registry 1).
    """

    roots: RegistryRoots
    _parsed: dict[tuple[Path, type[BaseModel], str], tuple[_Stamp, BaseModel]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    """단건 조회 (``agent`` · ``group`` · ``graph``) 의 파싱 캐시 (#322) — 권한 판정마다 같은 선언을
    다시 파싱 · 검증하지 않는다. 키는 (정규 경로, 모델, 조회한 이름), 값은 (지문, 모델) 이다 —
    이름이 키에 있어야 링크로 같은 파일에 닿는 다른 이름이 이름-위치 검사를 건너뛰지 못한다.
    모델은 frozen 이어도 얕게만 언다 (``input_map`` 같은 dict · list 는 고칠 수 있다) — 그래서
    호출자는 늘 캐시와 독립된 깊은 복사본을 받는다. 실패는 담지 않는다.

    authoring 라우트는 ``to_thread`` 로 이 카탈로그를 부른다 — 락 없이 dict 의 한 번의 get ·
    대입 · pop · clear 만 쓴다 (GIL 아래 원자적). 경쟁해도 값은 늘 그 지문 동안 읽은 내용이라
    틀린 값이 나가지 않고, 같은 파일을 두 번 파싱할 뿐이다."""

    @classmethod
    def under(cls, base: Path) -> Catalog:
        """레포 루트 기준 기본 배치."""
        return cls(roots=RegistryRoots.under(base))

    @classmethod
    def from_config(cls, roots: Mapping[str, str] | Any, *, base: Path) -> Catalog:
        """설정의 상대 경로 루트를 `base` 기준으로 해석한다.

        설정(`RegistryConfig.roots`)은 문자열이고 상대 경로다 — control plane 은
        그것을 자기 작업 디렉토리가 아니라 **레포 루트** 기준으로 봐야 한다.
        """
        values = roots if isinstance(roots, Mapping) else roots.model_dump()
        return cls(
            roots=RegistryRoots(
                **{
                    name: (base / Path(values[name])).resolve()
                    for name in RegistryRoots.__dataclass_fields__
                }
            )
        )

    def _cached[T: BaseModel](
        self, path: Path, model: type[T], key: Callable[[T], str], *, located: str
    ) -> T:
        """`_checked` 에 파일 지문 캐시를 씌운다 — 지문이 같으면 읽기 · 파싱 · 검증을 건너뛴다."""
        slot = (path, cast(type[BaseModel], model), located)
        stamp = _stamp(path)
        hit = self._parsed.get(slot)
        if stamp is not None and hit is not None and hit[0] == stamp:
            return cast(T, hit[1].model_copy(deep=True))
        parsed = _checked(path, model, key, located=located)
        # 읽는 사이 파일이 바뀌었으면 담지 않는다 — 옛 지문에 새 내용이 묶이지 않게
        window_ns = RECENT_WRITE_WINDOW_S * 1e9
        recent = stamp is not None and stamp[1] > time.time_ns() - window_ns
        if stamp is not None and not recent and _stamp(path) == stamp:
            if len(self._parsed) >= PARSED_CACHE_LIMIT:
                self._parsed.clear()
            self._parsed[slot] = (stamp, parsed.model_copy(deep=True))
        return parsed

    # --- agents ----------------------------------------------------------------

    def agents(self) -> Listing[AgentManifest]:
        return _collect(
            self.roots.agents.glob("*/manifest.yaml"),
            AgentManifest,
            lambda m: m.name,
            located=lambda path: path.parent.name,
            root=self.roots.agents,
            ulid=True,
        )

    def agent_path(self, name: str) -> Path:
        """에이전트 매니페스트 경로 — 이름 검증과 루트 포함 확인을 거친다."""
        return contained(self.roots.agents, "agent", name, name, "manifest.yaml", ulid=True)

    def agent(self, name: str) -> AgentManifest:
        path = self.agent_path(name)
        if not path.is_file():
            self._parsed.pop((path, AgentManifest, name), None)
            raise not_found("agent", name)
        return self._cached(path, AgentManifest, lambda m: m.name, located=name)

    # --- graphs ----------------------------------------------------------------

    def graphs(self) -> Listing[GraphTopology]:
        return _collect(
            self.roots.graphs.glob("*.yaml"),
            GraphTopology,
            lambda g: g.metadata.name,
            located=lambda path: path.stem,
            root=self.roots.graphs,
            ulid=True,
        )

    def graph_path(self, name: str) -> Path:
        """그래프 선언 경로 — 이름 검증과 루트 포함 확인을 거친다."""
        return contained(self.roots.graphs, "graph", name, f"{name}.yaml", ulid=True)

    def graph(self, name: str) -> GraphTopology:
        path = self.graph_path(name)
        if not path.is_file():
            self._parsed.pop((path, GraphTopology, name), None)
            raise not_found("graph", name)
        return self._cached(path, GraphTopology, lambda g: g.metadata.name, located=name)

    # --- groups ----------------------------------------------------------------

    def groups(self) -> Listing[GroupManifest]:
        return _collect(
            self.roots.groups.glob("*.yaml"),
            GroupManifest,
            lambda g: g.metadata.name,
            located=lambda path: path.stem,
            root=self.roots.groups,
        )

    def group_path(self, name: str) -> Path:
        """그룹 선언 경로 — 이름 검증과 루트 포함 확인을 거친다."""
        return contained(self.roots.groups, "group", name, f"{name}.yaml")

    def group(self, name: str) -> GroupManifest:
        path = self.group_path(name)
        if not path.is_file():
            self._parsed.pop((path, GroupManifest, name), None)
            raise not_found("group", name)
        return self._cached(path, GroupManifest, lambda g: g.metadata.name, located=name)

    # --- channels --------------------------------------------------------------

    def channels(self) -> Listing[ChannelManifest]:
        root = self.roots.channels
        return _collect(
            root.glob("*.yaml") if root is not None else (),
            ChannelManifest,
            lambda c: c.metadata.name,
            located=lambda path: path.stem,
            root=root,
        )

    def channel(self, name: str) -> ChannelManifest:
        root = self.roots.channels
        if root is None:
            raise not_found("channel", name)
        path = contained(root, "channel", name, f"{name}.yaml")
        if not path.is_file():
            self._parsed.pop((path, ChannelManifest, name), None)
            raise not_found("channel", name)
        return self._cached(path, ChannelManifest, lambda c: c.metadata.name, located=name)

    # --- modules ---------------------------------------------------------------

    def module_refs(self) -> frozenset[str]:
        """게시된 모든 모듈 ref — 배포 검증의 `resolvable_refs` 입력.

        **무결성을 통과한 것만** 게시한다. 디렉토리만 있고 문서가 깨진 ref 를
        해석 가능으로 넘기면 배포 검증은 통과하고 로드에서야 실패한다.
        """
        refs: set[str] = set()
        for module_type in MODULE_TYPES:
            for name, versions in self.modules(module_type).items.items():
                refs.update(f"{module_type}/{name}@{version}" for version in versions)
        return frozenset(refs)

    def modules(self, module_type: str) -> ModuleListing:
        """타입별 모듈 이름 → 게시된 버전들 (+ 깨진 것).

        디렉토리 구조가 ``{type}/{name}/{version}/`` 이므로 경로에서 후보를 찾고,
        각 문서를 실제로 읽어 ``kind``/``name``/``version`` 이 맞는지 본다 —
        빈 디렉토리나 깨진 문서는 게시된 것이 아니다.
        """
        if module_type not in MODULE_TYPES:
            raise not_found("module type", module_type)
        if getattr(self.roots, module_type, None) is None:
            # 루트가 설정되지 않은 타입은 디렉토리가 없는 타입과 같다 — 게시된 것이 없다
            return ModuleListing()
        type_root = self.roots.for_type(module_type)
        if not type_root.is_dir():
            return ModuleListing()
        registry = ModuleRegistry(self.roots)
        found: dict[str, list[str]] = {}
        problems: list[Problem] = []
        warnings: list[str] = []
        for version_dir in sorted(type_root.glob("*/*")):
            if not version_dir.is_dir():
                continue
            ref = f"{module_type}/{version_dir.parent.name}@{version_dir.name}"
            try:
                result = _validate_ref(registry, module_type, ref)
                if isinstance(result, LoadedSkillpack):
                    warnings.extend(f"{ref}: {warning}" for warning in result.warnings)
            except AaestroError as err:
                problems.append(_problem(str(version_dir), err))
                continue
            found.setdefault(version_dir.parent.name, []).append(version_dir.name)
        return ModuleListing(
            items={name: tuple(versions) for name, versions in found.items()},
            problems=tuple(problems),
            warnings=tuple(warnings),
        )

    def promptset(self, ref: str) -> PromptsetManifest:
        """Parse a promptset declaration by reference.

        promptset 선언을 ref 로 읽어 파싱한다 — 배포 검증이 노드 id 에 대응하는
        템플릿과 그 필수 변수를 보려면 선언이 필요하다 (#260).

        **선언만 읽는다** — 템플릿 파일의 실재는 `PromptsetLoader` 의 몫이고, 그것은
        렌더 시점의 관심사다. 여기서 파일까지 요구하면 그래프 배선과 무관한 이유로
        저장이 막힌다.

        Raises:
            AaestroError: MODULE/``MOD_001`` 해석 실패, ``MOD_003`` 스키마 위반.
        """
        _path, document = ModuleRegistry(self.roots).load_document(ref)
        try:
            return PromptsetManifest.model_validate(document)
        except ValidationError as err:
            raise_detached(
                AaestroError(
                    category=ErrorCategory.MODULE,
                    code=ErrorCode.MOD_003,
                    message=f"promptset failed schema validation: {ref}",
                    details={"module_ref": ref, "errors": field_problems(err)},
                )
            )

    def module(self, module_type: str, name: str, version: str) -> dict[str, Any]:
        """모듈 선언 문서 — 무결성 검사(`kind`/`name`/`version` 일치)를 거친다."""
        if module_type not in MODULE_TYPES:
            raise not_found("module type", module_type)
        ref = f"{module_type}/{name}@{version}"
        try:
            result = _validate_ref(ModuleRegistry(self.roots), module_type, ref)
        except AaestroError as err:
            if err.code == ErrorCode.MOD_001:
                raise not_found("module", ref) from err
            raise
        if isinstance(result, LoadedSkillpack):
            return _skillpack_document(result)
        return result


__all__ = [
    "MODULE_TYPES",
    "Catalog",
    "Listing",
    "ModuleListing",
    "Problem",
    "load_yaml",
    "parse_declaration",
    "not_found",
]
