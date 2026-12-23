"""Decisionset calibration — precision tables from labelled sets.

decisionset 의 라벨 세트를 provider 로 돌려 구간별 정밀도 표를 만든다 (06 Calibration).
단건 세트 (``<질문>.jsonl``) 는 decision 노드와 같은 모양으로, 묶음 세트
(``<질문>.bundled.jsonl``) 는 운영의 회상 필터 · 회상 기억 판별과 같은 모양 (질문을 기억마다
복제해 한 요청) 으로, 게이트 세트 (``<질문>.tool_gate.jsonl``) 는 운영의 도구 게이트와 같은
모양으로 묻는다.
report 에는 집계만 싣는다 — state 원문 · 행별 확률은 싣지 않는다.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from aaestro.core.decision import SET_SHAPES, Band, QuestionKind, SetShape
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    raise_detached,
    require_encodable,
)
from aaestro.decision.bands import band_for
from aaestro.decision.providers.fake import LabelOracleDecisionModel
from aaestro.decision.uses import (
    memory_screen_state,
    per_memory,
    recall_state,
    recall_task_text,
    state_text,
    tool_gate_state,
)
from aaestro.modules.decisionset import CALIBRATION_DIR, SET_SUFFIXES

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence

    from aaestro.core.decision import Bands, Decision, Question
    from aaestro.decision.providers.registry import DecisionProvider
    from aaestro.modules.decisionset import LoadedDecisionset, QuestionDecl

MIN_ROWS: Final = 50
REPORT_FILE: Final = "report.json"
DEFAULT_TARGET_PRECISION: Final = 0.9
# 0.05 ~ 0.95, 0.05 간격 — 선언 구간은 이 격자 위의 값이어야 회귀 테스트가 읽는다
THRESHOLDS: Final = tuple(round(i * 0.05, 2) for i in range(1, 20))
_GRID_STEP: Final = 0.05
_GRID_TOLERANCE: Final = 1e-9

Row = tuple[str, bool | str]
"""(직렬화한 state, 정답 라벨)."""


Bundle = tuple[str, tuple[bool, ...]]
"""(직렬화한 묶음 state, 기억마다의 정답 라벨)."""


@dataclass(frozen=True)
class LabelSet:
    """One question's labelled rows and the fingerprint of what produced them."""

    rows: list[Row]
    fingerprint: str


@dataclass(frozen=True)
class BundledSet:
    """One question's labelled bundles — each is one request asking every memory at once."""

    bundles: list[Bundle]
    fingerprint: str


@dataclass(frozen=True)
class QuestionSets:
    """A question's label sets — single (node shape), bundled and tool gate; any may be absent."""

    single: LabelSet | None = None
    bundled: BundledSet | None = None
    tool_gate: LabelSet | None = None


def grid_key(threshold: float) -> str:
    """The report key for a threshold (``"0.80"``)."""
    return f"{threshold:.2f}"


def on_grid(threshold: float) -> str | None:
    """The report key when ``threshold`` lies on the 0.05 grid, else ``None``.

    반올림한 키로 읽지 않는다 — 0.7951 이 "0.80" 칸으로 읽히지 않게.
    """
    nearest = round(threshold / _GRID_STEP) * _GRID_STEP
    return grid_key(nearest) if abs(threshold - nearest) < _GRID_TOLERANCE else None


def fingerprint(question: Question, slots: Sequence[str], data: bytes) -> str:
    """sha256 over a question's declaration and its label file bytes.

    문구 · 종류 · 보기 · 기준 등급 · 조각이나 라벨이 바뀌면 달라진다 — 오래된 report 를 잡는다.
    """
    declaration = json.dumps(
        {
            "ask": question.ask,
            "kind": question.kind.value,
            "options": list(question.options),
            "act_level": question.act_level,
            "state": list(slots),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(declaration.encode() + b"\0" + data).hexdigest()


def read_label_sets(
    loaded: LoadedDecisionset, module_root: Path, *, only: Collection[str] | None = None
) -> dict[str, QuestionSets]:
    """Read the label sets, checking the calibration requirements.

    로더가 행 형태 · 라벨 값을 이미 검증했다 — 여기서는 보정 요건 (행 수 · 라벨 분포 · 중복)
    만 본다. 단건 state 는 decision 노드와 같은 규칙으로 (``uses.state_text``), 게이트 세트는
    도구 게이트와 같은 함수로 (``uses.tool_gate_state``), 묶음 state 는 회상 필터 · 회상 기억
    판별과 같은 함수로 짓는다 (자르지 않는다). ``only`` 가 없으면 라벨 세트가 없는
    질문은 건너뛰고, 있으면 그 질문들만 읽는다 (세트가 하나도 없으면 거절).

    Raises:
        AaestroError: MODULE/``MOD_003`` when a set is too small, misses a label or repeats a
            state, when a set cannot be read, when a selected question has no set, or when
            nothing is left to calibrate.
    """
    directory = module_root / CALIBRATION_DIR
    sets: dict[str, QuestionSets] = {}
    for name, question in loaded.questions.items():
        if only is not None and name not in only:
            continue
        decl = loaded.manifest.spec.questions[name]
        paths = {shape: directory / f"{name}{suffix}" for shape, suffix in SET_SUFFIXES.items()}
        data = {shape: path.read_bytes() for shape, path in paths.items() if path.is_file()}
        found = QuestionSets(
            single=(
                _row_set(loaded.ref, question, decl, data["single"], _node_state)
                if "single" in data
                else None
            ),
            bundled=(
                _bundled_set(loaded.ref, question, decl, data["bundled"])
                if "bundled" in data
                else None
            ),
            tool_gate=(
                _row_set(loaded.ref, question, decl, data["tool_gate"], _tool_gate_state)
                if "tool_gate" in data
                else None
            ),
        )
        if not data:
            if only is not None:
                raise _rejected(loaded.ref, name, "no label set")
            continue
        sets[name] = found
    if not sets:
        raise _rejected(loaded.ref, "-", "no label set")
    return sets


def _row_set(
    ref: str,
    question: Question,
    decl: QuestionDecl,
    data: bytes,
    build: Callable[[dict[str, Any], Sequence[str]], str],
) -> LabelSet:
    """One question per row — the single set (node shape) or the tool gate set."""
    rows = [(build(row["state"], decl.state), row["label"]) for row in _rows(ref, question, data)]
    _check_set(ref, question, [state for state, _ in rows], [label for _, label in rows])
    return LabelSet(rows, fingerprint(question, decl.state, data))


def _bundled_set(ref: str, question: Question, decl: QuestionDecl, data: bytes) -> BundledSet:
    bundles = [
        (_bundled_state(row["state"], decl.state), tuple(row["labels"]))
        for row in _rows(ref, question, data)
    ]
    _check_set(
        ref,
        question,
        [state for state, _ in bundles],
        [label for _, labels in bundles for label in labels],
    )
    # 지문은 운영이 묻는 문구 (기억 순번 접미) 를 담는다 — 접미 형식이 바뀌면 다시 보정한다
    return BundledSet(bundles, fingerprint(per_memory(question, 1)[0], decl.state, data))


def _bundled_state(state: dict[str, Any], slots: Sequence[str]) -> str:
    """A bundled row's state as the recall filter or the memory screen sends it, uncut."""
    if "memory" in slots:
        build = recall_state(recall_task_text(state["task"]), state["memory"])
    else:
        build = memory_screen_state(state["text"])
    return build(sys.maxsize)


def _node_state(state: dict[str, Any], slots: Sequence[str]) -> str:
    """A single row's state as a decision node (and the tool-result screen) sends it."""
    return state_text(state, slots)


def _tool_gate_state(state: dict[str, Any], _slots: Sequence[str]) -> str:
    """A tool gate row's state as ``judge_tool_call`` sends it — the loader checked its shape."""
    call = state["tool_call"]
    # 자르지 않은 state — 운영도 한도 안이면 자르지 않는다
    return tool_gate_state(state["task"], call["name"], call["arguments"])(sys.maxsize)


def _rows(ref: str, question: Question, data: bytes) -> list[dict[str, Any]]:
    """Rows split and skipped like the loader — what it accepts, we accept.

    파일 핸들과 같은 줄 나누기 (``\\n`` · ``\\r``) 다 — ``str.splitlines`` 는 문자열 안의
    U+2028 에서도 잘라 로더가 받은 행을 깬다. 로드 뒤 파일이 바뀌어도 원시 예외를 올리지 않는다.
    """
    try:
        lines = io.StringIO(data.decode("utf-8"), newline=None).readlines()
        return [json.loads(line) for line in lines if line.strip()]
    except (ValueError, RecursionError):  # UnicodeDecodeError · JSONDecodeError 포함
        raise_detached(_rejected(ref, question.name, "unreadable label set"))


def oracle_for(sets: dict[str, QuestionSets]) -> LabelOracleDecisionModel:
    """The fake provider that knows the gold labels of ``sets`` (a tuple per bundle)."""
    truth: dict[str, dict[str, bool | str | tuple[bool, ...]]] = {}
    for name, found in sets.items():
        known = truth.setdefault(name, {})
        for rows in (found.single, found.tool_gate):
            if rows is not None:
                known.update(rows.rows)
        if found.bundled is not None:
            known.update(found.bundled.bundles)
    return LabelOracleDecisionModel(truth)


def check_provider(
    loaded: LoadedDecisionset, sets: dict[str, QuestionSets], provider: DecisionProvider
) -> None:
    """Refuse, before any call, what the provider would reject part-way through.

    한 행이라도 provider 가 받지 않을 것 (보낼 수 없는 본문 · 질문 종류 · state 길이 · 묶음의
    질문 수) 이면 첫 호출 전에 거절한다 — 실 provider 에 몇십 번 돈을 낸 뒤 중단되지 않게.
    보정은 state 를 자르지 않는다 — 운영이 자를 만큼 긴 행은 보정하지 않고 거절한다.

    Raises:
        AaestroError: VALIDATION/``VAL_002`` (``not_encodable``) or DECISION/``DEC_003``,
            naming the question (no state text).
    """
    for name, found in sets.items():
        details = {"module_ref": loaded.ref, "question": name}
        rows = [row for rows in (found.single, found.tool_gate) if rows for row in rows.rows]
        bundles = found.bundled.bundles if found.bundled is not None else []
        states = [state for state, _ in rows] + [state for state, _ in bundles]
        # provider 가 보낼 수 없어 전송 전에 VAL_002 로 거절할 본문 (짝 없는 surrogate 등) 도 먼저
        require_encodable(
            [loaded.questions[name].ask, *states],
            message="calibration set is not encodable",
            details=details,
        )
        if loaded.questions[name].kind not in provider.supported_kinds:
            raise _over_limit(loaded.ref, name, "question kind not supported")
        if any(len(state) > provider.max_state_chars for state in states):
            raise _over_limit(loaded.ref, name, "state too long")
        if any(len(labels) > provider.max_questions for _, labels in bundles):
            raise _over_limit(loaded.ref, name, "bundle has more memories than questions allowed")


async def calibrate(
    loaded: LoadedDecisionset,
    sets: dict[str, QuestionSets],
    provider: DecisionProvider,
    *,
    provider_name: str,
    model: str | None,
    target_precision: float = DEFAULT_TARGET_PRECISION,
) -> dict[str, Any]:
    """Ask each labelled row once and tabulate precision per band.

    단건 행은 질문 하나로, 묶음은 기억마다 복제한 질문으로 한 번씩 provider 를 부르고, 격자
    임계값과 그 모양을 쓰는 쓰임마다의 실효 구간 (``declared``) 으로 정밀도를 센다 (기억 단위).
    provider 가 받지 않을 행은 첫 호출 전에 거절하고 (``check_provider``), 그 밖의 provider
    실패는 그대로 올라간다 — 반쪽 표를 쓰지 않는다.
    """
    check_provider(loaded, sets, provider)
    questions: dict[str, Any] = {}
    for name, found in sets.items():
        question = loaded.questions[name]
        decl = loaded.manifest.spec.questions[name]
        entry: dict[str, Any] = {"kind": question.kind.value}
        row_sets: tuple[tuple[SetShape, LabelSet | None], ...] = (
            ("single", found.single),
            ("tool_gate", found.tool_gate),
        )
        for shape, rows in row_sets:
            if rows is None:
                continue
            answered = [
                ((await provider.decide(state, [question]))[0], label) for state, label in rows.rows
            ]
            uses = {u: loaded.question(name, u).bands for u in decl.usable_uses(shape=shape)}
            entry[shape] = {**_tabulate(question, answered, uses), "fingerprint": rows.fingerprint}
        if found.bundled is not None:
            answered = []
            for state, labels in found.bundled.bundles:
                decisions = await provider.decide(state, per_memory(question, len(labels)))
                answered += zip(decisions, labels, strict=True)
            uses = {u: loaded.question(name, u).bands for u in decl.usable_uses(shape="bundled")}
            entry["bundled"] = {
                **_tabulate(question, answered, uses),
                "bundles": len(found.bundled.bundles),
                "fingerprint": found.bundled.fingerprint,
            }
        questions[name] = entry
    return {
        "module_ref": loaded.ref,
        "provider": provider_name,
        "model": model,
        "target_precision": target_precision,
        "questions": questions,
    }


def write_report(module_root: Path, report: dict[str, Any]) -> Path:
    """Write ``calibration/report.json`` deterministically (same input, same bytes).

    같은 디렉토리의 임시 파일에 쓰고 ``os.replace`` 로 바꾼다 — 반쯤 쓴 report 가 남지 않고,
    report 자리의 링크를 따라가 다른 파일을 덮지 않는다.
    """
    path = module_root / CALIBRATION_DIR / REPORT_FILE
    text = json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".report-", suffix=".tmp")
    temp = Path(name)
    try:
        os.fchmod(fd, 0o644)  # mkstemp 의 0600 이 아니라 저장소에 싣는 보통 파일 권한
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        temp.replace(path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return path


def format_report(report: dict[str, Any]) -> str:
    """A plain-text precision table for the terminal."""
    lines = [f"{report['module_ref']}  provider={report['provider']}  model={report['model']}"]
    for name, entry in sorted(report["questions"].items()):
        for shape in SET_SHAPES:
            table = entry.get(shape)
            if table is None:
                continue
            size = f"{table['rows']} rows"
            if shape == "tool_gate":
                size = f"tool gate, {size}"
            elif shape == "bundled":
                size = f"bundled, {table['rows']} memories in {table['bundles']} bundles"
            lines += ["", f"{name} ({entry['kind']}, {size})"]
            for use, declared in sorted(table["declared"].items()):
                lines.append(
                    f"  {use} act_at={declared['act_at']} reject_at={declared['reject_at']}: "
                    f"act {_cell(declared['act'])}  uncertain {declared['uncertain']['rows']}  "
                    f"reject {_cell(declared['reject'])}"
                )
            lines.append("  threshold  act(p>=t)          reject(p<=t)")
            for key, cell in sorted(table["thresholds"].items()):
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


def _over_limit(ref: str, question: str, reason: str) -> AaestroError:
    return AaestroError(
        ErrorCategory.DECISION,
        ErrorCode.DEC_003,
        f"calibration set exceeds the provider: {reason}",
        details={"module_ref": ref, "question": question},
    )


def _check_set(ref: str, question: Question, states: list[str], labels: list[bool | str]) -> None:
    """최소 라벨 수 (묶음은 기억 단위) · 상태 중복 (묶음은 묶음 단위) · 모든 라벨의 등장."""
    if len(labels) < MIN_ROWS:
        raise _rejected(ref, question.name, f"fewer than {MIN_ROWS} rows")
    if len(set(states)) != len(states):
        raise _rejected(ref, question.name, "repeated state")
    seen = set(labels)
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


def _tabulate(
    question: Question, answered: list[tuple[Decision, bool | str]], uses: dict[str, Bands]
) -> dict[str, Any]:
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
    return {
        "rows": len(answered),
        "declared": {
            use: _declared(bands, answered, acts, rejects, has_reject=has_reject)
            for use, bands in uses.items()
        },
        "thresholds": thresholds,
    }


def _declared(
    bands: Bands,
    answered: list[tuple[Decision, bool | str]],
    acts: list[tuple[float, bool]],
    rejects: list[tuple[float, bool]],
    *,
    has_reject: bool,
) -> dict[str, Any]:
    """One use's effective bands and the counts they give (decision bands re-read per use)."""
    read = [band_for(d.probability, bands) for d, _ in answered]
    if not has_reject:
        read = [Band.UNCERTAIN if b is Band.REJECT else b for b in read]
    return {
        "act_at": bands.act_at,
        "reject_at": bands.reject_at,
        "act": _count([ok for (_, ok), b in zip(acts, read, strict=True) if b is Band.ACT]),
        "uncertain": {"rows": read.count(Band.UNCERTAIN)},
        "reject": (
            _count([ok for (_, ok), b in zip(rejects, read, strict=True) if b is Band.REJECT])
            if has_reject
            else None
        ),
    }


def _cell(count: dict[str, Any] | None) -> str:
    if count is None:
        return "-"
    precision = count["precision"]
    shown = "n/a" if precision is None else f"{precision:.3f}"
    return f"{shown} ({count['correct']}/{count['rows']})"
