"""Calibration — label-set requirements, precision tables, deterministic report."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from aaestro.core.decision import Decision, Question
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.decision.bands import decision_from
from aaestro.decision.calibrate import (
    calibrate,
    oracle_for,
    read_label_sets,
    write_report,
)
from aaestro.modules.decisionset import DecisionsetLoader, LoadedDecisionset
from aaestro.modules.registry import ModuleRegistry
from tests.fixtures.calibration import REF, label_rows, make_decisionset, write_rows


class ByState:
    """Answers by serialized state — scripts one probability per labelled row."""

    max_questions = 200
    max_state_chars = 16000

    def __init__(self, answers: Mapping[str, float | list[float]]) -> None:
        self._answers = answers

    async def decide(self, state: str, questions: Sequence[Question]) -> list[Decision]:
        return [decision_from(q, self._answers[state]) for q in questions]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_decisionset(tmp_path)


def load(repo: Path) -> tuple[LoadedDecisionset, Path]:
    registry = ModuleRegistry.under(repo)
    return DecisionsetLoader(registry).load(REF), registry.resolve(REF).root


def state(note: str) -> str:
    return json.dumps({"note": note})


async def table(repo: Path, question: str, rows: list[tuple[bool | str, object]]) -> dict:
    """Calibrate one question over (label, answer) rows; returns that question's entry."""
    loaded, _ = load(repo)
    sets = {question: [(state(f"n{i}"), label) for i, (label, _) in enumerate(rows)]}
    provider = ByState({state(f"n{i}"): answer for i, (_, answer) in enumerate(rows)})
    report = await calibrate(loaded, sets, provider, provider_name="fake", model=None)
    return report["questions"][question]


async def test_calibrate_predicate_probability_at_threshold_counts_in_both_bands(repo: Path):
    entry = await table(
        repo, "p", [(True, 0.8), (False, 0.8), (False, 0.2), (True, 0.2), (False, 0.1)]
    )

    assert entry["thresholds"]["0.80"]["act"] == {"rows": 2, "correct": 1, "precision": 0.5}
    assert entry["thresholds"]["0.20"]["reject"]["rows"] == 3
    assert entry["thresholds"]["0.20"]["reject"]["correct"] == 2
    assert entry["thresholds"]["0.85"]["act"] == {"rows": 0, "correct": 0, "precision": None}
    declared = entry["declared"]
    assert (declared["act"]["rows"], declared["reject"]["rows"]) == (2, 3)
    assert declared["uncertain"] == {"rows": 0}


async def test_calibrate_rating_reads_cumulative_probability_from_act_level(repo: Path):
    entry = await table(
        repo,
        "r",
        [("high", [0.1, 0.4, 0.5]), ("low", [0.9, 0.05, 0.05]), ("mid", [0.8, 0.1, 0.1])],
    )

    # mid 의 확률 0.2 는 reject 에 들지만 라벨은 act_level 이상이라 틀린 reject 다
    assert entry["thresholds"]["0.20"]["reject"] == {"rows": 2, "correct": 1, "precision": 0.5}
    assert entry["thresholds"]["0.90"]["act"] == {"rows": 1, "correct": 1, "precision": 1.0}
    assert entry["kind"] == "rating"


async def test_calibrate_choice_counts_top_option_and_has_no_reject(repo: Path):
    entry = await table(repo, "c", [("a", [0.9, 0.1]), ("b", [0.85, 0.15])])

    assert entry["thresholds"]["0.85"]["act"] == {"rows": 2, "correct": 1, "precision": 0.5}
    assert entry["thresholds"]["0.90"]["act"]["correct"] == 1
    assert all(cell["reject"] is None for cell in entry["thresholds"].values())
    assert entry["declared"]["reject"] is None


def test_read_label_sets_skips_unlabelled_question(repo: Path):
    loaded, root = load(repo)

    sets = read_label_sets(loaded, root)

    assert set(sets) == {"p", "r", "c"}
    assert len(sets["p"]) == 50


@pytest.mark.parametrize(
    ("question", "rows"),
    [
        ("p", label_rows("p", 49)),
        ("p", [row for row in label_rows("p", 100) if row["label"] is True]),
        ("r", [row for row in label_rows("r", 90) if row["label"] != "high"]),
        ("c", [row for row in label_rows("c", 100) if row["label"] == "a"]),
    ],
    ids=["too-few", "one-sided-predicate", "missing-level", "missing-option"],
)
def test_read_label_sets_unusable_set_raises_mod_003_without_values(
    repo: Path, question: str, rows: list[dict]
):
    write_rows(repo, question, rows)
    loaded, root = load(repo)

    with pytest.raises(AaestroError) as exc:
        read_label_sets(loaded, root)

    assert exc.value.code == ErrorCode.MOD_003
    assert exc.value.details == {"module_ref": REF, "question": question}
    assert "state-" not in str(exc.value)


def test_read_label_sets_no_label_set_raises_mod_003(repo: Path):
    for path in (repo / "modules/decisionsets/cal/0.1.0/calibration").glob("*.jsonl"):
        path.unlink()
    loaded, root = load(repo)

    with pytest.raises(AaestroError) as exc:
        read_label_sets(loaded, root)

    assert exc.value.code == ErrorCode.MOD_003


async def test_write_report_same_input_same_bytes_without_state_text(repo: Path):
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root)

    first = write_report(
        root, await calibrate(loaded, sets, oracle_for(sets), provider_name="fake", model=None)
    )
    first_bytes = first.read_bytes()
    second = write_report(
        root, await calibrate(loaded, sets, oracle_for(sets), provider_name="fake", model=None)
    )

    assert second.read_bytes() == first_bytes
    assert first_bytes.endswith(b"\n")
    assert b"state-" not in first_bytes
    report = json.loads(first_bytes)
    assert report["provider"] == "fake"
    assert report["model"] is None
    assert set(report["questions"]) == {"p", "r", "c"}


async def test_oracle_for_known_labels_answers_mostly_right(repo: Path):
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root)

    report = await calibrate(loaded, sets, oracle_for(sets), provider_name="fake", model=None)

    # 대역은 정답 쪽으로 기운다 — 선언 구간의 act 정밀도가 우연보다 높아야 파이프라인 검사가 된다
    for entry in report["questions"].values():
        assert entry["declared"]["act"]["precision"] > 0.7
