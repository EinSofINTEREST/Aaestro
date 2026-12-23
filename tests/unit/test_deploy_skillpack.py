"""Deploy-time validation of ``spec.skillpacks`` (#1025) — skill 이름 충돌과 scripts 경고."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import yaml

from aaestro.authoring import Author
from aaestro.catalog import Catalog
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.deploy import ValidationReport, validate_deployment
from aaestro.modules.registry import ModuleRegistry
from aaestro.modules.skillpack import SkillpackLoader
from tests.fixtures.builders import make_manifest
from tests.fixtures.keys import PLANNER

PROMPTSET_REF = "promptsets/test@0.1.0"


def make_pack(base: Path, name: str, skills: dict[str, bool]) -> str:
    """팩을 만들고 ref 를 돌려준다 — 값이 True 인 skill 은 `scripts/` 를 가진다."""
    root = base / "modules" / "skillpacks" / name / "1.0.0"
    root.mkdir(parents=True)
    (root / "skillpack.yaml").write_text(
        f"apiVersion: aaestro/v1\nkind: Skillpack\nmetadata:\n  name: {name}\n  version: 1.0.0\n",
        encoding="utf-8",
    )
    for skill, scripts in skills.items():
        directory = root / "skills" / skill
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: Does a thing. Use it.\n---\n\nBody.\n",
            encoding="utf-8",
        )
        if scripts:
            (directory / "scripts").mkdir()
            (directory / "scripts" / "run.sh").write_text("echo hi\n", encoding="utf-8")
    return f"skillpacks/{name}@1.0.0"


def validate(base: Path, refs: list[str], **spec: Any) -> ValidationReport:
    loader = SkillpackLoader(ModuleRegistry.under(base))
    manifest = make_manifest(
        metadata={"name": "worker", "version": "0.1.0"},
        spec={
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": PROMPTSET_REF},
            "skillpacks": [{"ref": r} for r in refs],
            **spec,
        },
    )
    return validate_deployment(
        [],
        manifests={"worker": manifest},
        resolvable_refs={PROMPTSET_REF, *refs},
        skillpacks={r: loader.load(r) for r in refs},
    )


def test_skill_name_conflict_between_two_packs_is_mod_002(tmp_path):
    refs = [make_pack(tmp_path, "one", {"dup": False}), make_pack(tmp_path, "two", {"dup": False})]

    report = validate(tmp_path, refs)

    [finding] = [f for f in report.findings if f.check == "skillpack_conflicts"]
    assert finding.code == ErrorCode.MOD_002
    assert finding.details == {"agent": "worker", "skill": "dup", "refs": refs}


def test_distinct_skill_names_raise_no_conflict(tmp_path):
    refs = [make_pack(tmp_path, "one", {"a": False}), make_pack(tmp_path, "two", {"b": False})]

    assert not [f for f in validate(tmp_path, refs).findings if f.check == "skillpack_conflicts"]


def test_scripts_on_the_default_loop_warn_without_rejecting(tmp_path):
    ref = make_pack(tmp_path, "one", {"a": True, "b": False})

    report = validate(tmp_path, [ref])

    [warning] = [w for w in report.warnings if w.check == "skillpack_scripts"]
    assert warning.details == {"agent": "worker", "module_ref": ref, "skills": ["a"]}
    assert not [f for f in report.findings if f.check == "skillpack_scripts"]


def test_scripts_do_not_warn_for_a_custom_entrypoint(tmp_path):
    ref = make_pack(tmp_path, "one", {"a": True})

    report = validate(tmp_path, [ref], entrypoint="agent:Custom")

    assert not [w for w in report.warnings if w.check == "skillpack_scripts"]


def test_a_pack_without_scripts_does_not_warn(tmp_path):
    ref = make_pack(tmp_path, "one", {"a": False})

    assert not [w for w in validate(tmp_path, [ref]).warnings if w.check == "skillpack_scripts"]


# --- 조립 (Author) 이 로드한 팩을 검증기에 공급한다 -------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]


def authored(root: Path, refs: list[str]) -> ValidationReport:
    for name in ("agents", "graphs", "groups"):
        shutil.copytree(REPO_ROOT / name, root / name)
    shutil.copytree(REPO_ROOT / "modules", root / "modules", dirs_exist_ok=True)
    path = root / "agents" / PLANNER / "manifest.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["spec"]["skillpacks"] = [{"ref": r} for r in refs]
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return Author(Catalog.under(root)).validate()


def test_authoring_supplies_the_skillpacks(tmp_path):
    """조립이 팩을 넘기지 않으면 충돌 · scripts 검사가 조용히 꺼진다."""
    # 같은 ref 두 개는 충돌이 아니다 — 서로 다른 팩이 같은 skill 이름을 가져야 한다
    make_pack(tmp_path, "one", {"dup": True})
    refs = [f"skillpacks/{n}@1.0.0" for n in ("one", "two")]
    make_pack(tmp_path, "two", {"dup": False})

    report = authored(tmp_path, refs)

    assert [f.code for f in report.findings if f.check == "skillpack_conflicts"] == [
        ErrorCode.MOD_002
    ]
    assert [w.check for w in report.warnings if w.check == "skillpack_scripts"] == [
        "skillpack_scripts"
    ]


def test_authoring_reports_an_unloadable_pack_as_module_refs(tmp_path, monkeypatch):
    """게시된 팩이 로드에 실패하면 module_refs 로 보고한다 — 충돌 검사의 이름이 아니다."""
    make_pack(tmp_path, "one", {"a": False})

    class Broken:
        def __init__(self, registry):
            pass

        def load(self, ref):
            raise AaestroError(category=ErrorCategory.MODULE, code=ErrorCode.MOD_003, message="bad")

    # 카탈로그의 게시 검증은 진짜 로더를 쓴다 — 조립 쪽 이름만 바꾼다
    monkeypatch.setattr("aaestro.authoring.SkillpackLoader", Broken)

    report = authored(tmp_path, ["skillpacks/one@1.0.0"])

    assert [f.code for f in report.findings if f.check == "module_refs"] == [ErrorCode.MOD_003]
    assert not [f for f in report.findings if f.check == "skillpack_conflicts"]
