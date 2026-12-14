"""Decisionset calibration — precision tables from labelled sets.

decisionset 의 라벨 세트를 provider 로 돌려 구간별 정밀도 표를 만든다 (06 Calibration).
질문 하나씩 단건으로 묻는다 — 회상 필터 · 회상 입력 판별의 묶은 모양은 보정하지 않는다.
report 에는 집계만 싣는다 — state 원문 · 행별 확률은 싣지 않는다.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

from aaestro.core.decision import Band, QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.decision.providers.fake import LabelOracleDecisionModel
from aaestro.modules.decisionset import CALIBRATION_DIR

if TYPE_CHECKING:
    from pathlib import Path

    from aaestro.core.decision import Decision, Question
    from aaestro.decision.providers.registry import DecisionProvider
    from aaestro.modules.decisionset import LoadedDecisionset

MIN_ROWS: Final = 50
REPORT_FILE: Final = "report.json"
DEFAULT_TARGET_PRECISION: Final = 0.9
# 0.05 ~ 0.95, 0.05 간격 — 선언 구간은 이 격자 위의 값이어야 회귀 테스트가 읽는다
THRESHOLDS: Final = tuple(round(i * 0.05, 2) for i in range(1, 20))

Row = tuple[str, bool | str]
"""(직렬화한 state, 정답 라벨)."""


def grid_key(threshold: float) -> str:
    """The report key for a threshold (``"0.80"``)."""
    return f"{threshold:.2f}"


def read_label_sets(loaded: LoadedDecisionset, module_root: Path) -> dict[str, list[Row]]:
    """Read every question's label set, checking the calibration requirements.

    로더가 행 형태 · 라벨 값을 이미 검증했다 — 여기서는 보정 요건 (행 수 · 라벨 분포) 만 본다.
    라벨 세트가 없는 질문은 건너뛴다.

    Raises:
        AaestroError: MODULE/``MOD_003`` when a set is too small or misses a label, or when
            the decisionset has no label set at all.
    """
    directory = module_root / CALIBRATION_DIR
    sets: dict[str, list[Row]] = {}
    for name, question in loaded.questions.items():
        path = directory / f"{name}.jsonl"
        if not path.is_file():
            continue
        rows: list[Row] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                # uses.py _dumps 와 같은 직렬화 — 운영 쓰임이 보내는 state 모양
                rows.append((json.dumps(row["state"], ensure_ascii=False), row["label"]))
        _check_set(loaded.ref, question, rows)
        sets[name] = rows
    if not sets:
        raise _rejected(loaded.ref, "-", "no label set")
    return sets


def oracle_for(sets: dict[str, list[Row]]) -> LabelOracleDecisionModel:
    """The fake provider that knows the gold labels of ``sets``."""
    return LabelOracleDecisionModel({name: dict(rows) for name, rows in sets.items()})


async def calibrate(
    loaded: LoadedDecisionset,
    sets: dict[str, list[Row]],
    provider: DecisionProvider,
    *,
    provider_name: str,
    model: str | None,
    target_precision: float = DEFAULT_TARGET_PRECISION,
) -> dict[str, Any]:
    """Ask each labelled row once and tabulate precision per band.

    행마다 질문 하나로 provider 를 부르고, 선언 구간과 격자 임계값마다 정밀도를 센다.
    provider 의 실패는 그대로 올라간다 — 반쪽 표를 쓰지 않는다.
    """
    questions: dict[str, Any] = {}
    for name, rows in sets.items():
        question = loaded.questions[name]
        answered = [((await provider.decide(state, [question]))[0], label) for state, label in rows]
        questions[name] = _tabulate(question, answered)
    return {
        "module_ref": loaded.ref,
        "provider": provider_name,
        "model": model,
        "target_precision": target_precision,
        "questions": questions,
    }


def write_report(module_root: Path, report: dict[str, Any]) -> Path:
    """Write ``calibration/report.json`` deterministically (same input, same bytes)."""
    path = module_root / CALIBRATION_DIR / REPORT_FILE
    text = json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def format_report(report: dict[str, Any]) -> str:
    """A plain-text precision table for the terminal."""
    lines = [f"{report['module_ref']}  provider={report['provider']}  model={report['model']}"]
    for name, entry in sorted(report["questions"].items()):
        declared = entry["declared"]
        lines += [
            "",
            f"{name} ({entry['kind']}, {entry['rows']} rows)",
            f"  declared act_at={declared['act_at']} reject_at={declared['reject_at']}: "
            f"act {_cell(declared['act'])}  uncertain {declared['uncertain']['rows']}  "
            f"reject {_cell(declared['reject'])}",
            "  threshold  act(p>=t)          reject(p<=t)",
        ]
        for key, cell in sorted(entry["thresholds"].items()):
            lines.append(f"  {key}       {_cell(cell['act']):<18} {_cell(cell['reject'])}")
    return "\n".join(lines)


def _rejected(ref: str, question: str, reason: str) -> AaestroError:
    # 값은 싣지 않는다 — 위치와 사유만
    return AaestroError(
        ErrorCategory.MODULE,
        ErrorCode.MOD_003,
        f"calibration set rejected: {reason}",
        details={"module_ref": ref, "question": question},
    )


def _check_set(ref: str, question: Question, rows: list[Row]) -> None:
    if len(rows) < MIN_ROWS:
        raise _rejected(ref, question.name, f"fewer than {MIN_ROWS} rows")
    seen = {label for _, label in rows}
    wanted: set[bool | str] = (
        {True, False} if question.kind is QuestionKind.PREDICATE else set(question.options)
    )
    if not wanted <= seen:
        raise _rejected(ref, question.name, "not every label appears")


def _act_correct(question: Question, decision: Decision, label: bool | str) -> bool:
    if question.kind is QuestionKind.PREDICATE:
        return label is True
    if question.kind is QuestionKind.RATING:
        return _at_or_above_act_level(question, label)
    return decision.value == label


def _at_or_above_act_level(question: Question, label: bool | str) -> bool:
    if question.act_level is None:  # Question 검증이 막지만 타입 좁히기용
        raise ValueError("rating needs act_level")
    return question.options.index(str(label)) >= question.options.index(question.act_level)


def _reject_correct(question: Question, label: bool | str) -> bool:
    if question.kind is QuestionKind.PREDICATE:
        return label is False
    return not _at_or_above_act_level(question, label)


def _count(hits: list[bool]) -> dict[str, Any]:
    return {
        "rows": len(hits),
        "correct": sum(hits),
        "precision": sum(hits) / len(hits) if hits else None,
    }


def _tabulate(question: Question, answered: list[tuple[Decision, bool | str]]) -> dict[str, Any]:
    has_reject = question.kind is not QuestionKind.CHOICE  # choice 의 reject 는 uncertain 이다
    acts = [(d.probability, _act_correct(question, d, label)) for d, label in answered]
    rejects = (
        [(d.probability, _reject_correct(question, label)) for d, label in answered]
        if has_reject
        else []
    )
    thresholds = {
        grid_key(t): {
            "act": _count([ok for p, ok in acts if p >= t]),
            "reject": _count([ok for p, ok in rejects if p <= t]) if has_reject else None,
        }
        for t in THRESHOLDS
    }
    bands = [d.band for d, _ in answered]
    declared = {
        "act_at": question.bands.act_at,
        "reject_at": question.bands.reject_at,
        "act": _count([ok for (_, ok), b in zip(acts, bands, strict=True) if b is Band.ACT]),
        "uncertain": {"rows": bands.count(Band.UNCERTAIN)},
        "reject": (
            _count([ok for (_, ok), b in zip(rejects, bands, strict=True) if b is Band.REJECT])
            if has_reject
            else None
        ),
    }
    return {
        "kind": question.kind.value,
        "rows": len(answered),
        "declared": declared,
        "thresholds": thresholds,
    }


def _cell(count: dict[str, Any] | None) -> str:
    if count is None:
        return "-"
    precision = count["precision"]
    shown = "n/a" if precision is None else f"{precision:.3f}"
    return f"{shown} ({count['correct']}/{count['rows']})"
