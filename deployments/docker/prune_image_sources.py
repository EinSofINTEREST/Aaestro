"""역할 이미지에서 allowlist 밖의 aaestro 소스를 지운다 (#434).

사용: ``python prune_image_sources.py <role> [image-sources.toml]`` — 이미지 빌드의 RUN 안에서
``--mount=type=bind`` 로 읽어 실행하고 이미지에는 남기지 않는다. 표준 라이브러리만 쓴다.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tomllib
from pathlib import Path

DEFAULT_SOURCES = Path(__file__).with_name("image-sources.toml")


def _covers(entry: str, module: str) -> bool:
    return module == entry or module.startswith(entry + ".")


def _keep(module: str, *, is_init: bool, allow: tuple[str, ...]) -> bool:
    if module == "aaestro":
        return True
    if any(_covers(a, module) for a in allow):
        return True
    # 자식이 실리는 부모 패키지의 __init__ 는 실려야 import 된다
    return is_init and any(a.startswith(module + ".") for a in allow)


def _module_of(package_root: Path, path: Path) -> tuple[str, bool]:
    """파일 → (모듈 이름, __init__ 여부). pyc 는 ``x.cpython-312.pyc`` 의 ``x`` 로 본다."""
    rel = path.relative_to(package_root.parent)
    parts = list(rel.parts)
    if parts[-2:-1] == ["__pycache__"]:
        parts = [*parts[:-2], parts[-1].split(".")[0] + ".py"]
    stem = parts[-1]
    is_init = stem in ("__init__.py",)
    if stem.endswith(".py"):
        parts[-1] = stem[:-3]
        if is_init:
            parts.pop()
    elif not is_init:
        parts.pop()  # 데이터 파일은 담긴 디렉토리의 패키지에 속한다
    return ".".join(parts), is_init


def _partial_package(module: str, allow: tuple[str, ...]) -> bool:
    """패키지가 통째로 빠지지 않고 일부 모듈만 남는가 — 거기 놓인 데이터 파일이 걸린다."""
    return any(a.startswith(module + ".") for a in allow)


def _drop_record_lines(site: Path, removed: list[Path], console_script: Path | None) -> None:
    """지운 파일을 dist-info 의 RECORD 에서 뺀다 — 없는 파일을 광고하지 않게."""
    gone = {os.path.normpath(p) for p in removed}
    if console_script is not None:
        gone.add(os.path.normpath(console_script))
    for record in site.glob("aaestro-*.dist-info/RECORD"):
        kept = [
            line
            for line in record.read_text("utf-8").splitlines(keepends=True)
            if os.path.normpath(site / line.rsplit(",", 2)[0]) not in gone
        ]
        record.write_text("".join(kept), "utf-8")


def _drop_console_script(site: Path, name: str) -> None:
    """entry_points.txt 의 [console_scripts] 에서 지운 스크립트 항목을 뺀다."""
    for entry_points in site.glob("aaestro-*.dist-info/entry_points.txt"):
        out: list[str] = []
        section = ""
        for line in entry_points.read_text("utf-8").splitlines(keepends=True):
            stripped = line.strip()
            if stripped.startswith("["):
                section = stripped
            elif section == "[console_scripts]" and stripped.split("=")[0].strip() == name:
                continue
            out.append(line)
        # 항목이 비게 된 섹션 머리말은 같이 뺀다
        text = "".join(out)
        text = text.replace("[console_scripts]\n\n", "").removesuffix("[console_scripts]\n")
        entry_points.write_text(text, "utf-8")


def prune(
    role: str,
    sources: Path = DEFAULT_SOURCES,
    *,
    root: Path | None = None,
    console_script: Path | None = None,
) -> list[Path]:
    """allowlist 밖의 파일을 지우고 지운 경로를 돌려준다.

    설치와 allowlist 가 어긋나거나, 일부만 실리는 패키지의 데이터 파일을 지워야 하면
    아무것도 지우기 전에 실패한다.
    """
    allow = tuple(tomllib.loads(sources.read_text("utf-8"))[role]["allow"])
    if root is None:
        spec = importlib.util.find_spec("aaestro")
        if spec is None or spec.origin is None:
            raise SystemExit("aaestro is not installed")
        root = Path(spec.origin).parent
    installed = {_module_of(root, f)[0] for f in root.rglob("*.py") if "__pycache__" not in f.parts}
    missing = [a for a in allow if not any(_covers(a, m) for m in installed)]
    if missing:
        raise SystemExit(f"allowlist entries not installed: {missing}")
    doomed: list[Path] = []
    stranded: list[Path] = []
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_dir():
            continue
        module, is_init = _module_of(root, path)
        if _keep(module, is_init=is_init, allow=allow):
            continue
        doomed.append(path)
        is_code = path.suffix == ".py" or "__pycache__" in path.parts
        if not is_code and _partial_package(module, allow):
            stranded.append(path)
    if stranded:
        raise SystemExit(f"data files in partially allowed packages would be dropped: {stranded}")
    for path in doomed:
        path.unlink()
    for directory in sorted((d for d in root.rglob("*") if d.is_dir()), reverse=True):
        if not any(directory.iterdir()):
            directory.rmdir()
    if not any(root.rglob("*.py")):
        raise SystemExit("nothing left after pruning")
    # 콘솔 스크립트는 cli 가 실릴 때만 남는다 — 지운 모듈을 가리키는 스크립트는 import 에러로 죽는다
    drop_script = console_script is not None and not any(_covers(a, "aaestro.cli") for a in allow)
    if drop_script:
        assert console_script is not None
        console_script.unlink(missing_ok=True)
        _drop_console_script(root.parent, console_script.name)
    _drop_record_lines(root.parent, doomed, console_script if drop_script else None)
    return doomed


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        raise SystemExit(f"usage: {sys.argv[0]} <role> [image-sources.toml]")
    gone = prune(
        sys.argv[1],
        Path(sys.argv[2]) if len(sys.argv) == 3 else DEFAULT_SOURCES,
        console_script=Path(sys.prefix) / "bin" / "aaestro",
    )
    print(f"pruned {len(gone)} files for role {sys.argv[1]}")
