"""Regression — every published report.json backs the decisionset's declared bands.

provider 를 부르지 않는다 — report.json 과 decisionset.yaml 만 읽어
선언 구간 (`act_at` · `reject_at`) 이 보고된 정밀도 목표 안에 있는지 본다 (06 Calibration 4).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from aaestro.core.decision import QuestionKind
from aaestro.decision.calibrate import REPORT_FILE, grid_key
from aaestro.modules.decisionset import DecisionsetLoader, LoadedDecisionset
from aaestro.modules.registry import ModuleRegistry

REPO_ROOT = Path(__file__).resolve().parents[3]
REPORTS = sorted(REPO_ROOT.glob(f"modules/decisionsets/*/*/calibration/{REPORT_FILE}"))


def module_ref(report_path: Path) -> str:
    version_dir = report_path.parent.parent
    return f"decisionsets/{version_dir.parent.name}@{version_dir.name}"


def band_problems(
    loaded: LoadedDecisionset, report: dict[str, Any], labelled: set[str]
) -> list[str]:
    """Where the declared bands are not backed by the report — empty when they are."""
    problems = [f"{name}: label set not in report" for name in labelled - set(report["questions"])]
    target = report["target_precision"]
    for name, entry in report["questions"].items():
        question = loaded.questions[name]
        bands = [("act", question.bands.act_at)]
        if question.kind is not QuestionKind.CHOICE:
            bands.append(("reject", question.bands.reject_at))
        for side, threshold in bands:
            cell = entry["thresholds"].get(grid_key(threshold))
            if cell is None:
                problems.append(f"{name}: {side} threshold {threshold} is not on the report grid")
                continue
            precision = cell[side]["precision"]
            if precision is None or precision < target:
                problems.append(f"{name}: {side} precision {precision} at {threshold} < {target}")
    return problems


def check(repo: Path, report_path: Path) -> list[str]:
    loaded = DecisionsetLoader(ModuleRegistry.under(repo)).load(module_ref(report_path))
    labelled = {path.stem for path in report_path.parent.glob("*.jsonl")}
    return band_problems(loaded, json.loads(report_path.read_text(encoding="utf-8")), labelled)


def test_reports_exist():
    assert REPORTS, "no calibration/report.json under modules/decisionsets"


@pytest.mark.parametrize("report_path", REPORTS, ids=module_ref)
def test_report_declared_bands_within_reported_precision(report_path: Path):
    assert check(REPO_ROOT, report_path) == []


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    shutil.copytree(REPO_ROOT / "modules" / "decisionsets", tmp_path / "modules" / "decisionsets")
    return tmp_path


def set_bands(report_path: Path, question: str, bands: dict[str, float]) -> None:
    path = report_path.parent.parent / "decisionset.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["spec"]["questions"][question]["bands"] = bands
    path.write_text(yaml.safe_dump(doc))


def copied(repo: Path, report_path: Path) -> Path:
    return repo / report_path.relative_to(REPO_ROOT)


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_act_at_below_target_precision_reports_question(repo: Path, report_path: Path):
    target = copied(repo, report_path)
    # 0.05 는 거의 모든 행이 act 라 정밀도가 목표에 닿지 않는다
    question = next(iter(json.loads(target.read_text())["questions"]))
    set_bands(target, question, {"act_at": 0.05, "reject_at": 0.01})

    problems = check(repo, target)

    assert any(p.startswith(f"{question}: act precision") for p in problems)


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_threshold_off_grid_reports_question(repo: Path, report_path: Path):
    target = copied(repo, report_path)
    question = next(iter(json.loads(target.read_text())["questions"]))
    set_bands(target, question, {"act_at": 0.83, "reject_at": 0.2})

    assert f"{question}: act threshold 0.83 is not on the report grid" in check(repo, target)


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_label_set_missing_from_report_is_reported(repo: Path, report_path: Path):
    target = copied(repo, report_path)
    report = json.loads(target.read_text())
    dropped = next(iter(report["questions"]))
    del report["questions"][dropped]
    target.write_text(json.dumps(report))

    assert f"{dropped}: label set not in report" in check(repo, target)
