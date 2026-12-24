"""진입점 import 계약 테스트의 공통 헬퍼 (#432).

진입점 프로세스가 금지된 모듈을 끌어오지 않는지 격리된 서브프로세스 (``python -I``) 의
``sys.modules`` 로 본다. 같은 프로세스의 sys.modules 는 다른 테스트가 오염시킨다.
"""

from __future__ import annotations

import ast
import re
import sys
import textwrap
import tomllib
from collections.abc import Iterable, Mapping
from importlib.metadata import packages_distributions
from pathlib import Path
from typing import Any

from tests.fixtures.subprocesses import assert_returncode, run_process

REPO_ROOT = Path(__file__).resolve().parents[2]


def _normalize(name: str) -> str:
    """PEP 503 정규화 — 대소문자와 ``-`` ``_`` ``.`` 를 같게 본다."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _names(specs: Iterable[str]) -> set[str]:
    names = set()
    for spec in specs:
        match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", spec)
        assert match, f"unparseable dependency: {spec!r}"
        names.add(_normalize(match.group()))
    # extras 가 다른 extras 를 가리키는 자기 참조 (aaestro[agent]) 는 의존성이 아니다
    return names - {"aaestro"}


def _project(repo_root: Path) -> dict[str, Any]:
    project: dict[str, Any] = tomllib.loads((repo_root / "pyproject.toml").read_text("utf-8"))[
        "project"
    ]
    return project


def runtime_dependencies(repo_root: Path = REPO_ROOT) -> frozenset[str]:
    """pyproject 공통 dependencies 와 모든 extras 의 정규화된 배포판 이름 (버전 제외)."""
    project = _project(repo_root)
    extras = project.get("optional-dependencies", {}).values()
    return frozenset(_names(project["dependencies"]).union(*(_names(e) for e in extras)))


def role_dependencies(extra: str, repo_root: Path = REPO_ROOT) -> frozenset[str]:
    """역할 이미지가 설치하는 것 — 공통 dependencies 와 그 역할의 extra (#433).

    extra 가 자기 참조 (``aaestro[memory]``) 로 다른 extra 를 가리키면 pip 처럼 펼쳐 합친다.
    """
    project = _project(repo_root)
    extras = project.get("optional-dependencies", {})
    names = _names(project["dependencies"])
    pending, seen = [extra], set()
    while pending:
        current = pending.pop()
        if current in seen:  # 순환 참조 (a → b → a)
            continue
        seen.add(current)
        for spec in extras[current]:
            names |= _names([spec])
            if _normalize(spec.split("[", 1)[0].strip()) == "aaestro":
                inner = re.search(r"\[([^\]]*)\]", spec)
                assert inner, f"self reference without extras: {spec!r}"
                pending.extend(e.strip() for e in inner.group(1).split(","))
    return frozenset(names)


def modules_of(dependencies: Iterable[str]) -> tuple[str, ...]:
    """의존성 이름 (pyproject 표기) 에서 설치된 최상위 모듈 이름을 유도한다.

    배포판 하나가 여러 모듈을 줄 수 있고 (pyyaml → yaml, _yaml), 여러 배포판이 한 모듈을
    나눠 쓸 수도 있다 (langgraph-checkpoint-* → langgraph). 설치돼 있지 않아 모듈을
    찾지 못하면 실패시킨다 — 빈 금지 목록으로 조용히 통과하지 않게.
    """
    owners: dict[str, set[str]] = {}
    for module, dists in packages_distributions().items():
        for dist in dists:
            owners.setdefault(_normalize(dist), set()).add(module)
    modules: set[str] = set()
    for dep in dependencies:
        found = owners.get(_normalize(dep))
        assert found, f"dependency {dep!r} is not installed, cannot derive its modules"
        modules |= found
    return tuple(sorted(modules))


def assert_dependencies_classified(
    forbidden: Iterable[str],
    allowed: Mapping[str, str],
    *,
    extra: str,
    repo_root: Path = REPO_ROOT,
) -> None:
    """pyproject 런타임 의존성이 각각 정확히 한 번 "금지" 또는 "허용 (사유)" 로 분류됐음을 단언한다.

    분류 없이 들어온 새 의존성, pyproject 에서 사라진 낡은 항목, 양쪽에 걸친 항목,
    사유 없는 허용을 모두 실패로 본다. 허용 목록은 그 역할 이미지가 설치하는 것
    (공통 + ``extra``) 과 같아야 한다 — 이미지에 금지 의존성이 실리거나 허용한 것이 빠지지 않게.
    """
    declared = runtime_dependencies(repo_root)
    forbidden_set = {_normalize(d) for d in forbidden}
    allowed_set = {_normalize(d) for d in allowed}
    assert not forbidden_set & allowed_set, sorted(forbidden_set & allowed_set)
    classified = forbidden_set | allowed_set
    assert declared <= classified, f"unclassified dependencies: {sorted(declared - classified)}"
    assert classified <= declared, f"not in pyproject: {sorted(classified - declared)}"
    assert all(reason.strip() for reason in allowed.values()), "allowed needs a reason"
    installed = role_dependencies(extra, repo_root)
    assert installed == allowed_set, (
        f"image extra {extra!r} differs from allowed: "
        f"missing {sorted(allowed_set - installed)}, unexpected {sorted(installed - allowed_set)}"
    )


_SCRIPT = """
import os, sys
{body}
forbidden = {forbidden!r}
allow = {allow!r}
# 접두사가 아니라 패키지 경계로 맞춘다 — "aaestro.config" 가 "aaestro.configs" 를 잡지 않게
bad = sorted(
    m for m in sys.modules
    if any(m == f or m.startswith(f + ".") for f in forbidden)
)
assert not bad, bad
# image-sources.toml 밖의 aaestro 모듈이 로드되면 이미지에서는 ModuleNotFoundError 다
outside = sorted(
    m for m in sys.modules
    if m.startswith("aaestro.") and not any(
        m == a or m.startswith(a + ".") or a.startswith(m + ".") for a in allow
    )
)
assert not outside, outside
"""


def assert_no_forbidden_imports(
    body: str, forbidden: tuple[str, ...], *, role: str, repo_root: Path = REPO_ROOT
) -> None:
    """``body`` 를 실행한 깨끗한 인터프리터에 ``forbidden`` 모듈이 올라오지 않았음을 단언한다.

    로드된 ``aaestro.*`` 는 ``role`` 의 allowlist 안이어야 한다. ``sys.argv[1]`` 에 저장소
    루트가 주어진다.
    """
    _, allow = image_sources(role)
    script = _SCRIPT.format(body=textwrap.dedent(body), forbidden=forbidden, allow=allow)
    # -I: cwd 와 PYTHONPATH 를 무시해 현재 프로세스가 아닌 깨끗한 import 그래프를 본다
    result = run_process([sys.executable, "-I", "-c", script, str(repo_root)])
    assert_returncode(result, 0)


# --- 역할 이미지의 aaestro 소스 allowlist (#434) ---------------------------------------------
# 단일 출처는 deployments/docker/image-sources.toml — 이미지 빌드 (prune_image_sources.py) 와
# 이 테스트가 같은 파일을 읽는다.

IMAGE_SOURCES = REPO_ROOT / "deployments" / "docker" / "image-sources.toml"
SRC_ROOT = REPO_ROOT / "src"


def image_sources(role: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """역할의 (진입 루트, allowlist) — 점 표기 모듈/패키지 이름."""
    entry = tomllib.loads(IMAGE_SOURCES.read_text("utf-8"))[role]
    return tuple(entry["roots"]), tuple(entry["allow"])


def covers(entry: str, module: str) -> bool:
    """allowlist 항목이 모듈을 덮는다 — 같은 이름이거나 그 하위 패키지 경계 안."""
    return module == entry or module.startswith(entry + ".")


def _module_file(name: str) -> Path | None:
    base = SRC_ROOT.joinpath(*name.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _runtime_imports(tree: ast.AST) -> set[str]:
    """TYPE_CHECKING 블록을 뺀 모든 import (함수 안의 lazy import 포함)."""
    found: set[str] = set()

    def visit(node: ast.AST) -> None:
        test = getattr(node, "test", None)
        if isinstance(node, ast.If) and (
            (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING")
            or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")
        ):
            for child in node.orelse:
                visit(child)
            return
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative import is forbidden (07)"
            if node.module:
                found.add(node.module)
                found.update(f"{node.module}.{alias.name}" for alias in node.names)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return found


def _with_parents(name: str) -> list[str]:
    parts = name.split(".")
    return [".".join(parts[: i + 1]) for i in range(len(parts))]


def _package_modules(name: str) -> list[str]:
    """패키지 루트면 하위 모듈 전부, 모듈이면 자기 자신."""
    path = _module_file(name)
    assert path is not None, f"root {name!r} not found under src/"
    if path.name != "__init__.py":
        return [name]
    base = SRC_ROOT
    return [
        ".".join(f.relative_to(base).with_suffix("").parts).removesuffix(".__init__")
        for f in path.parent.rglob("*.py")
    ]


def import_closure(roots: Iterable[str]) -> dict[str, str]:
    """루트에서 정적으로 닿는 ``aaestro.*`` 모듈 → 그것을 처음 끌어온 모듈 (진단용).

    모듈을 import 하면 부모 패키지의 ``__init__`` 도 실행되므로 함께 센다.
    """
    reached: dict[str, str] = {}
    pending = [(m, "<root>") for r in roots for m in _package_modules(r)]
    while pending:
        name, via = pending.pop()
        for module in _with_parents(name):
            if module in reached or not module.startswith("aaestro"):
                continue
            path = _module_file(module)
            if path is None:  # `from pkg import attr` 의 attr 이다 — 모듈이 아니다
                continue
            reached[module] = via
            tree = ast.parse(path.read_text("utf-8"))
            pending.extend((t, module) for t in _runtime_imports(tree) if t.startswith("aaestro"))
    return reached


def assert_allowlist_matches_closure(role: str) -> None:
    """루트의 import closure 가 allowlist 에 덮이고, allowlist 에 낭비 항목이 없다."""
    roots, allow = image_sources(role)
    reached = import_closure(roots)
    # 부모 패키지의 __init__ 는 자식이 있으면 이미지에 남는다 (prune 도 같게 본다)
    uncovered = {
        m: via
        for m, via in reached.items()
        if not any(covers(a, m) for a in allow) and not any(a.startswith(m + ".") for a in allow)
    }
    assert not uncovered, f"{role}: not in allowlist (module: pulled in by): {uncovered}"
    for entry in allow:
        assert _module_file(entry) is not None, f"{role}: {entry!r} does not exist"
        # 항목이 덮는 모듈이 전부 닿아야 한다 — 안 닿는 파일을 이미지에 싣지 않는다
        unreached = [m for m in _package_modules(entry) if m not in reached]
        assert not unreached, (
            f"{role}: {entry!r} covers modules not reached from {roots}: {unreached} — "
            "narrow it in image-sources.toml"
        )


def assert_forbidden_disjoint_from_image(role: str, forbidden: Iterable[str]) -> None:
    """내부 금지 모듈이 allowlist 와 import closure 어느 쪽과도 겹치지 않는다 (패키지 경계)."""
    roots, allow = image_sources(role)
    reached = import_closure(roots)
    for entry in (f for f in forbidden if f.startswith("aaestro")):
        in_allow = [a for a in allow if covers(entry, a) or covers(a, entry)]
        assert not in_allow, f"{role}: forbidden {entry!r} overlaps image-sources allow {in_allow}"
        in_closure = {m: v for m, v in reached.items() if covers(entry, m)}
        assert not in_closure, (
            f"{role}: forbidden {entry!r} is reached from the roots: {in_closure}"
        )
