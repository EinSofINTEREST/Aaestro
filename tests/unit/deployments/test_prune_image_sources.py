"""역할 이미지의 allowlist prune 스크립트 (#434) — 임시 트리로 본다."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from tests.fixtures.import_contract import REPO_ROOT

_spec = importlib.util.spec_from_file_location(
    "prune_image_sources", REPO_ROOT / "deployments" / "docker" / "prune_image_sources.py"
)
assert _spec and _spec.loader
prune_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prune_mod)

FILES = (
    "__init__.py",
    "core/__init__.py",
    "core/keep.py",
    "core/drop.py",
    "core/keep_extra.py",
    "core/__pycache__/__init__.cpython-312.pyc",
    "core/__pycache__/keep.cpython-312.pyc",
    "core/__pycache__/drop.cpython-312.pyc",
    "cli/__init__.py",
    "cli/main.py",
    "ui/__init__.py",
    "ui/app.js",
    "agentd/__init__.py",
    "agentd/server.py",
    "agentd/data/schema.json",
)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "aaestro"
    for rel in FILES:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    return root


def _sources(tmp_path: Path, allow: list[str]) -> Path:
    path = tmp_path / "sources.toml"
    entries = ", ".join(f'"{a}"' for a in allow)
    path.write_text(f"[agent]\nroots = []\nallow = [{entries}]\n")
    return path


def _left(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


def test_prune_keeps_only_allowed_modules_parents_and_package_data(
    tree: Path, tmp_path: Path
) -> None:
    sources = _sources(tmp_path, ["aaestro.core.keep", "aaestro.agentd"])

    prune_mod.prune("agent", sources, root=tree)

    assert _left(tree) == {
        "__init__.py",
        "core/__init__.py",
        "core/keep.py",
        "core/__pycache__/keep.cpython-312.pyc",
        "core/__pycache__/__init__.cpython-312.pyc",
        "agentd/__init__.py",
        "agentd/server.py",
        "agentd/data/schema.json",
    }
    assert not (tree / "cli").exists()


def test_prune_removes_console_script_unless_cli_is_allowed(tree: Path, tmp_path: Path) -> None:
    script = tmp_path / "aaestro-bin"
    script.write_text("#!")

    prune_mod.prune(
        "agent",
        _sources(tmp_path, ["aaestro.cli", "aaestro.agentd"]),
        root=tree,
        console_script=script,
    )
    assert script.exists()

    prune_mod.prune(
        "agent", _sources(tmp_path, ["aaestro.agentd"]), root=tree, console_script=script
    )
    assert not script.exists()


def test_prune_fails_when_an_allowlist_entry_is_not_installed(tree: Path, tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="not installed"):
        prune_mod.prune("agent", _sources(tmp_path, ["aaestro.nope"]), root=tree)
    assert "core/drop.py" in _left(tree)  # 실패하면 아무것도 지우지 않는다


def test_prune_rewrites_record_and_entry_points_of_the_dist_info(tmp_path: Path) -> None:
    site = tmp_path / "lib" / "site"
    root = site / "aaestro"
    for rel in ("__init__.py", "core/__init__.py", "core/keep.py", "core/drop.py", "cli/main.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x")
    script = tmp_path / "bin" / "aaestro"
    script.parent.mkdir()
    script.write_text("#!")
    dist = site / "aaestro-0.1.0.dist-info"
    dist.mkdir()
    (dist / "RECORD").write_text(
        "aaestro/__init__.py,sha256=a,1\naaestro/core/keep.py,sha256=b,1\n"
        "aaestro/core/drop.py,sha256=c,1\naaestro/cli/main.py,sha256=d,1\n"
        "../../bin/aaestro,sha256=e,1\naaestro-0.1.0.dist-info/RECORD,,\n"
    )
    (dist / "entry_points.txt").write_text("[console_scripts]\naaestro = aaestro.cli.main:main\n")

    prune_mod.prune(
        "agent", _sources(tmp_path, ["aaestro.core.keep"]), root=root, console_script=script
    )

    record = (dist / "RECORD").read_text()
    assert "drop.py" not in record
    assert "cli/main.py" not in record
    assert "bin/aaestro" not in record
    assert "core/keep.py" in record
    assert "aaestro.cli" not in (dist / "entry_points.txt").read_text()


def test_prune_fails_before_deleting_when_a_partial_package_has_data(
    tree: Path, tmp_path: Path
) -> None:
    (tree / "core" / "schema.json").write_text("{}")

    with pytest.raises(SystemExit, match=r"schema\.json"):
        prune_mod.prune("agent", _sources(tmp_path, ["aaestro.core.keep"]), root=tree)

    assert "core/drop.py" in _left(tree)
