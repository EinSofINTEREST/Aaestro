"""Regression — every published report.json backs the decisionset's declared bands.

provider 를 부르지 않는다 — report.json 과 decisionset.yaml (· 라벨 파일의 지문) 만 읽어
선언 구간 (`act_at` · `reject_at`) 이 보고된 정밀도 목표 안에 있는지 본다 (06 Calibration 4).
목표는 이 테스트의 상수다 — report 가 스스로 목표를 낮춰 통과하지 못하게.
"""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from aaestro.core.decision import (
    SET_SHAPES,
    USE_SHAPES,
    Bands,
    Question,
    QuestionKind,
    SetShape,
)
from aaestro.decision.calibrate import REPORT_FILE, fingerprint, on_grid
from aaestro.decision.uses import per_memory
from aaestro.modules.decisionset import (
    SET_SUFFIXES,
    DecisionsetLoader,
    LoadedDecisionset,
    set_shape_of,
)
from aaestro.modules.registry import ModuleRegistry

REPO_ROOT = Path(__file__).resolve().parents[3]
TARGET_PRECISION = 0.9
REPORTS = sorted(REPO_ROOT.glob(f"modules/decisionsets/*/*/calibration/{REPORT_FILE}"))


def module_ref(report_path: Path) -> str:
    version_dir = report_path.parent.parent
    return f"decisionsets/{version_dir.parent.name}@{version_dir.name}"


def _file(name: str, shape: SetShape) -> str:
    return f"{name}{SET_SUFFIXES[shape]}"


def band_problems(
    loaded: LoadedDecisionset, report: dict[str, Any], label_files: dict[str, bytes]
) -> list[str]:
    """Where the declared bands are not backed by the report — empty when they are.

    ``label_files`` 는 라벨 파일 이름 (``<질문>.jsonl`` · ``.bundled.jsonl`` · ``.tool_gate.jsonl``)
    → 바이트.
    질문이 쓰일 수 있는 쓰임마다, 그 쓰임 모양의 세트가 있으면 실효 구간을 본다. 세트가 없는
    모양의 기본 구간은 보지 않지만, ``use_bands`` 로 선언한 쓰임의 세트가 없으면 실패다.
    """
    problems: list[str] = []
    for file in label_files:
        name, shape = set_shape_of(file)
        if shape not in report["questions"].get(name, {}):
            problems.append(f"{name} ({shape}): label set not in report")
    target = report["target_precision"]
    if not (
        isinstance(target, float | int) and math.isfinite(target) and target >= TARGET_PRECISION
    ):
        problems.append(f"report target precision {target} is below {TARGET_PRECISION}")
    for name, decl in loaded.manifest.spec.questions.items():
        for use in decl.use_bands:
            shape = USE_SHAPES[use].label_set
            if _file(name, shape) not in label_files:
                problems.append(f"{name} ({use}): use_bands declared without a {shape} label set")
    for name, entry in report["questions"].items():
        question = loaded.questions[name]
        decl = loaded.manifest.spec.questions[name]
        for shape in SET_SHAPES:
            table = entry.get(shape)
            if table is None:
                continue
            asked = per_memory(question, 1)[0] if shape == "bundled" else question
            data = label_files.get(_file(name, shape))
            if data is None or table.get("fingerprint") != fingerprint(asked, decl.state, data):
                problems.append(
                    f"{name} ({shape}): label set or question changed since the report"
                    " — recalibrate"
                )
            for use in decl.usable_uses(shape=shape):
                problems += _use_problems(
                    f"{name} ({use})", question, loaded.question(name, use).bands, table, use
                )
    return problems


def _use_problems(
    where: str, question: Question, bands: Bands, table: dict[str, Any], use: str
) -> list[str]:
    problems = []
    declared = table["declared"].get(use)
    if declared is None or (declared["act_at"], declared["reject_at"]) != (
        bands.act_at,
        bands.reject_at,
    ):
        problems.append(f"{where}: declared bands changed since the report — recalibrate")
    sides = [("act", bands.act_at)]
    if question.kind is not QuestionKind.CHOICE:
        sides.append(("reject", bands.reject_at))
    for side, threshold in sides:
        key = on_grid(threshold)
        cell = table["thresholds"].get(key) if key is not None else None
        if cell is None:
            problems.append(f"{where}: {side} threshold {threshold} is not on the report grid")
            continue
        precision = cell[side]["precision"]
        if precision is None or precision < TARGET_PRECISION:
            problems.append(
                f"{where}: {side} precision {precision} at {threshold} < {TARGET_PRECISION}"
            )
    return problems


def check(repo: Path, report_path: Path) -> list[str]:
    loaded = DecisionsetLoader(ModuleRegistry.under(repo)).load(module_ref(report_path))
    label_files = {path.name: path.read_bytes() for path in report_path.parent.glob("*.jsonl")}
    return band_problems(loaded, json.loads(report_path.read_text(encoding="utf-8")), label_files)


def about(problems: list[str], question: str, text: str) -> bool:
    return any(p.startswith(f"{question} (") and text in p for p in problems)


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

    assert about(problems, question, "act precision")


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_threshold_off_grid_reports_question(repo: Path, report_path: Path):
    target = copied(repo, report_path)
    question = next(iter(json.loads(target.read_text())["questions"]))
    set_bands(target, question, {"act_at": 0.83, "reject_at": 0.2})

    assert about(check(repo, target), question, "act threshold 0.83 is not on the report grid")


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_label_set_missing_from_report_is_reported(repo: Path, report_path: Path):
    target = copied(repo, report_path)
    report = json.loads(target.read_text())
    dropped = next(iter(report["questions"]))
    del report["questions"][dropped]
    target.write_text(json.dumps(report))

    assert about(check(repo, target), dropped, "label set not in report")


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_threshold_near_grid_is_not_read_as_grid(repo: Path, report_path: Path):
    target = copied(repo, report_path)
    question = next(iter(json.loads(target.read_text())["questions"]))
    set_bands(target, question, {"act_at": 0.7951, "reject_at": 0.2})

    assert about(check(repo, target), question, "act threshold 0.7951 is not on the report grid")


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_reject_precision_below_target_reports_question(repo: Path, report_path: Path):
    target = copied(repo, report_path)
    report = json.loads(target.read_text())
    question = next(
        name
        for name, entry in report["questions"].items()
        if "single" in entry and entry["single"]["declared"]["node"]["reject"]
    )
    # reject 정밀도가 목표 밑인 격자 칸을 report 에서 고른다 — 그 칸을 선언하면 걸려야 한다
    low = next(
        key
        for key, cell in sorted(report["questions"][question]["single"]["thresholds"].items())
        if cell["reject"]["precision"] is not None and cell["reject"]["precision"] < 0.9
    )
    set_bands(target, question, {"act_at": 0.99, "reject_at": float(low)})

    problems = check(repo, target)

    assert about(problems, question, "reject precision")


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_changed_bands_ask_for_recalibration(repo: Path, report_path: Path):
    target = copied(repo, report_path)
    question = next(iter(json.loads(target.read_text())["questions"]))
    set_bands(target, question, {"act_at": 0.85, "reject_at": 0.15})

    assert about(check(repo, target), question, "declared bands changed since the report")


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_flipped_labels_fail_the_fingerprint(repo: Path, report_path: Path):
    target = copied(repo, report_path)
    question = next(iter(json.loads(target.read_text())["questions"]))
    labels = target.parent / f"{question}.jsonl"
    rows = [json.loads(line) for line in labels.read_text().splitlines() if line]
    flipped = {True: False, False: True}
    for row in rows:
        row["label"] = flipped.get(row["label"], row["label"])
    labels.write_text("".join(json.dumps(row) + "\n" for row in rows[::-1]))

    assert about(check(repo, target), question, "label set or question changed since the report")


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
@pytest.mark.parametrize("lowered", [0.0, float("nan"), 0.5])
def test_check_report_lowering_its_own_target_fails(repo: Path, report_path: Path, lowered: float):
    target = copied(repo, report_path)
    report = json.loads(target.read_text())
    report["target_precision"] = lowered
    target.write_text(json.dumps(report))

    assert any(p.startswith("report target precision") for p in check(repo, target))


def set_use_bands(report_path: Path, question: str, use_bands: dict[str, Any]) -> None:
    path = report_path.parent.parent / "decisionset.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["spec"]["questions"][question]["use_bands"] = use_bands
    path.write_text(yaml.safe_dump(doc))


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_use_bands_without_that_shape_set_fails(repo: Path, report_path: Path):
    """쓰임 구간을 선언했는데 그 쓰임 모양의 라벨 세트가 없으면 실패다 (#989 사용자 결정)."""
    target = copied(repo, report_path)
    # needs_research 에는 세트가 없다 — 노드 구간을 선언하면 단건 세트가 있어야 한다
    set_use_bands(target, "needs_research", {"node": {"act_at": 0.85}})

    assert "needs_research (node): use_bands declared without a single label set" in check(
        repo, target
    )


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_changed_use_bands_ask_for_recalibration_of_that_use(repo: Path, report_path: Path):
    target = copied(repo, report_path)
    report = json.loads(target.read_text())
    name, use = next(
        (name, use)
        for name, entry in report["questions"].items()
        for use in entry.get("bundled", {}).get("declared", {})
    )
    set_use_bands(target, name, {use: {"act_at": 0.95}})

    problems = check(repo, target)

    assert f"{name} ({use}): declared bands changed since the report — recalibrate" in problems
    assert not about(problems, name, "single")  # 다른 쓰임 · 모양은 그대로다


@pytest.mark.parametrize("report_path", REPORTS[:1], ids=module_ref)
def test_check_tool_gate_use_bands_without_a_gate_set_fails(repo: Path, report_path: Path):
    """도구 게이트 구간은 게이트 세트 (``.tool_gate.jsonl``) 로만 보정된다 — 단건 세트는 아니다."""
    target = copied(repo, report_path)
    set_use_bands(target, "tool_call_fits_task", {"tool_gate": {"act_at": 0.85}})

    assert (
        "tool_call_fits_task (tool_gate): use_bands declared without a tool_gate label set"
        in check(repo, target)
    )
