"""Decisionset schema and loader.

결정 모델에 던지는 질문 (문구 · 보기 · 구간) 을 선언하는 모듈 (04 Decisionset Modules).
질문의 형태 검증은 ``core.decision.Question`` 이 맡고, 여기서는 yaml 을 그것으로 바꾸고
calibration 라벨 세트의 형태를 읽기만 해서 검증한다 — provider 를 부르지 않는다.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from aaestro.core.decision import (
    LOCALE_PATTERN,
    USE_SHAPES,
    Bands,
    Question,
    QuestionKind,
    SetShape,
)
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    field_problems,
    raise_detached,
)
from aaestro.core.manifest import SemVer
from aaestro.modules.registry import ModuleRegistry, reject_module

CALIBRATION_DIR = "calibration"
MAX_QUESTIONS = 50
MAX_CALIBRATION_BYTES = 1024 * 1024
MAX_CALIBRATION_ROWS = 10_000
MAX_CALIBRATION_FILES = 3 * MAX_QUESTIONS + 1
"""질문마다 단건 · 묶음 · 게이트 세트가 하나씩이고 `calibrate` 가 쓰는 report.json 하나가 더."""
BUNDLED_SUFFIX = ".bundled.jsonl"
"""묶음 모양 (질문을 항목마다 복제해 한 요청에 묻는다) 의 라벨 세트 — ``<질문>.bundled.jsonl``."""
TOOL_GATE_SUFFIX = ".tool_gate.jsonl"
"""도구 게이트 모양 (태스크 입력 + 호출 이름 · 인자) 의 라벨 세트 — ``<질문>.tool_gate.jsonl``."""
SET_SUFFIXES: dict[SetShape, str] = {
    "single": ".jsonl",
    "bundled": BUNDLED_SUFFIX,
    "tool_gate": TOOL_GATE_SUFFIX,
}
"""세트 모양 → 파일 접미사 (``<질문><접미사>``)."""

_IDENT = re.compile(r"^[a-z][a-z0-9_]*$")


class DecisionsetMetadata(BaseModel):
    """Decisionset metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: SemVer
    description: str | None = None


class BandsOverride(BaseModel):
    """A question's partial bands — unset fields keep the ``defaults.bands`` value."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    act_at: float | None = Field(default=None, ge=0.0, le=1.0)
    reject_at: float | None = Field(default=None, ge=0.0, le=1.0)


class QuestionDecl(BaseModel):
    """One question as written in ``decisionset.yaml``.

    yaml 의 ``levels`` (rating) / ``options`` (choice) 는 ``Question.options`` 하나로 합쳐진다.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: QuestionKind
    ask: str
    state: tuple[str, ...] = Field(min_length=1)
    levels: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    act_level: str | None = None
    bands: BandsOverride | None = None
    use_bands: dict[str, BandsOverride] = Field(default_factory=dict)
    """쓰임 이름별 구간 — 필드 단위로 쓰임 → ``bands`` → ``defaults.bands`` 순으로 합쳐진다."""

    @model_validator(mode="after")
    def _shape(self) -> QuestionDecl:
        if len(set(self.state)) != len(self.state) or not all(
            _IDENT.fullmatch(s) for s in self.state
        ):
            raise ValueError("state must be unique snake_case names")
        if self.levels and self.kind is not QuestionKind.RATING:
            raise ValueError("levels is rating only")
        if self.options and self.kind is not QuestionKind.CHOICE:
            raise ValueError("options is choice only")
        # 쓰임 이름은 값이라 메시지에 싣지 않는다 — 필드 경로가 위치를 말한다
        for use in self.use_bands:
            shape = USE_SHAPES.get(use)
            if shape is None:
                raise ValueError("use_bands names an unknown use")
            if shape.kind is not None and self.kind is not shape.kind:
                raise ValueError("use_bands names a use that cannot ask this question kind")
            if shape.slots is not None and set(self.state) != shape.slots:
                raise ValueError("use_bands names a use that fills other state slots")
        return self

    def usable_uses(self, *, shape: SetShape) -> tuple[str, ...]:
        """Uses calibrated by a label set of ``shape`` that can ask this question.

        종류 · state 조각이 쓰임 계약과 맞는 것만. 단건이면 decision 노드 (``node``) 는 늘 든다.
        """
        return tuple(
            use
            for use, contract in USE_SHAPES.items()
            if contract.label_set == shape
            and (contract.kind is None or contract.kind is self.kind)
            and (contract.slots is None or contract.slots == set(self.state))
        )

    def to_question(self, name: str, default_bands: Bands, use: str | None = None) -> Question:
        """Build the contract ``Question`` with the bands ``use`` reads.

        구간은 필드마다 쓰임 (``use_bands[use]``) → 질문 ``bands`` → ``default_bands`` 순으로
        가까운 쪽이 이긴다. ``use`` 가 없으면 질문의 기본 구간이다.
        형태 위반은 ``ValueError`` 로 드러난다.
        """
        if use is not None and use not in USE_SHAPES:
            raise ValueError("unknown decision use")
        act_at, reject_at = default_bands.act_at, default_bands.reject_at
        for layer in (self.bands, self.use_bands.get(use) if use else None):
            if layer is not None:
                act_at = act_at if layer.act_at is None else layer.act_at
                reject_at = reject_at if layer.reject_at is None else layer.reject_at
        try:
            merged = Bands(act_at=act_at, reject_at=reject_at)
            return Question(
                name=name,
                kind=self.kind,
                ask=self.ask,
                options=self.levels or self.options,
                act_level=self.act_level,
                bands=merged,
            )
        except ValidationError as err:
            # 입력 값은 싣지 않고 필드 이름과 사유만 옮긴다
            raise ValueError(
                "; ".join(f"{p['field']}: {p['problem']}" for p in field_problems(err))
            ) from None


class DecisionsetDefaults(BaseModel):
    """Defaults a question may override."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    bands: Bands = Field(default_factory=Bands)


class DecisionsetSpec(BaseModel):
    """``spec`` of a decisionset."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    locale: str = Field(pattern=LOCALE_PATTERN)
    defaults: DecisionsetDefaults = Field(default_factory=DecisionsetDefaults)
    questions: dict[str, QuestionDecl] = Field(min_length=1, max_length=MAX_QUESTIONS)

    @model_validator(mode="after")
    def _questions_valid(self) -> DecisionsetSpec:
        for name, decl in self.questions.items():
            if not _IDENT.fullmatch(name):
                raise ValueError("question names must be snake_case")
            decl.to_question(name, self.defaults.bands)
            for use in decl.use_bands:
                decl.to_question(name, self.defaults.bands, use)
        return self


class DecisionsetManifest(BaseModel):
    """``decisionset.yaml`` document."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    api_version: Literal["aaestro/v1"] = Field(alias="apiVersion")
    kind: Literal["Decisionset"]
    metadata: DecisionsetMetadata
    spec: DecisionsetSpec


class LoadedDecisionset(BaseModel):
    """A loaded decisionset with its questions built as contract objects."""

    model_config = ConfigDict(frozen=True)

    ref: str
    manifest: DecisionsetManifest
    questions: dict[str, Question]
    """질문 기본 구간 그대로 — 쓰임의 구간은 ``question(name, use)``."""

    def question(self, name: str, use: str) -> Question:
        """The question ``name`` with the bands ``use`` reads (``use_bands`` merged).

        Raises:
            KeyError: if ``name`` is not declared.
        """
        spec = self.manifest.spec
        return spec.questions[name].to_question(name, spec.defaults.bands, use)


def _bad_calibration(ref: str, question: str, reason: str) -> AaestroError:
    # 라벨 세트는 합성 데이터라도 신뢰하지 않는 입력이다 — 값은 싣지 않고 위치만 싣는다
    return AaestroError(
        category=ErrorCategory.MODULE,
        code=ErrorCode.MOD_003,
        message=f"calibration set rejected: {reason}",
        details={"module_ref": ref, "question": question},
    )


def _label_ok(decl: QuestionDecl, label: Any) -> bool:
    if decl.kind is QuestionKind.PREDICATE:
        return isinstance(label, bool)
    return isinstance(label, str) and label in (decl.levels or decl.options)


def set_shape_of(file_name: str) -> tuple[str, SetShape]:
    """The question name and set shape of a ``.jsonl`` label file name."""
    for shape in ("bundled", "tool_gate"):
        suffix = SET_SUFFIXES[shape]
        if file_name.endswith(suffix):
            return file_name.removesuffix(suffix), shape
    return file_name.removesuffix(SET_SUFFIXES["single"]), "single"


RowCheck = Callable[[Any], str | None]
"""한 행 (해석한 JSON) 의 모양 검사 — 위반이면 사유 (값 없이), 맞으면 ``None``."""


def _check_calibration_file(ref: str, path: Path, question: str, check: RowCheck) -> None:
    """파일 검사 · 행 수 · JSON 해석은 세 모양이 같고, 행 모양만 ``check`` 가 가른다."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CALIBRATION_BYTES:
            raise _bad_calibration(ref, question, "not a regular file within the size limit")
        with path.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                if number > MAX_CALIBRATION_ROWS:
                    raise _bad_calibration(ref, question, "too many rows")
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    raise_detached(_bad_calibration(ref, question, f"row {number} is not JSON"))
                problem = check(row)
                if problem is not None:
                    raise _bad_calibration(ref, question, f"row {number} {problem}")
    except OSError:
        raise_detached(_bad_calibration(ref, question, "unreadable file"))
    except UnicodeDecodeError:
        raise_detached(_bad_calibration(ref, question, "not valid UTF-8"))


def _single_row(decl: QuestionDecl) -> RowCheck:
    wanted = set(decl.state)

    def check(row: Any) -> str | None:
        if not (
            isinstance(row, dict)
            and set(row) == {"state", "label"}
            and isinstance(row["state"], dict)
            and set(row["state"]) == wanted
        ):
            return "has the wrong shape"
        return None if _label_ok(decl, row["label"]) else "label is outside the declaration"

    return check


def _strings(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(v, str) for v in value)


def _bundle_ok(slots: set[str], state: Any, labels: Any) -> bool:
    """회상 필터 ``{task: 객체, memory: [문자열]}`` · 회상 기억 판별 ``{text: [문자열]}`` + 라벨."""
    if not (isinstance(state, dict) and set(state) == slots):
        return False
    listed = state["memory"] if "memory" in slots else state["text"]
    if "task" in slots and not isinstance(state["task"], dict):
        return False
    return (
        _strings(listed)
        and isinstance(labels, list)
        and len(labels) == len(listed)
        and all(isinstance(label, bool) for label in labels)
    )


def _bundled_row(decl: QuestionDecl) -> RowCheck:
    slots = set(decl.state)

    def check(row: Any) -> str | None:
        if (
            isinstance(row, dict)
            and set(row) == {"state", "labels"}
            and _bundle_ok(slots, row["state"], row["labels"])
        ):
            return None
        return "is not a well-formed bundle"

    return check


def _tool_gate_row(decl: QuestionDecl) -> RowCheck:
    """``{state: {task: 객체, tool_call: {name: 문자열, arguments: 객체}}, label: bool}``."""

    def check(row: Any) -> str | None:
        if not (isinstance(row, dict) and set(row) == {"state", "label"}):
            return "is not a well-formed tool call"
        state = row["state"]
        call = state.get("tool_call") if isinstance(state, dict) else None
        if not (
            isinstance(state, dict)
            and set(state) == {"task", "tool_call"}
            and isinstance(state["task"], dict)
            and isinstance(call, dict)
            and set(call) == {"name", "arguments"}
            and isinstance(call["name"], str)
            and isinstance(call["arguments"], dict)
        ):
            return "is not a well-formed tool call"
        return None if _label_ok(decl, row["label"]) else "label is outside the declaration"

    return check


_ROW_CHECKS: dict[SetShape, Callable[[QuestionDecl], RowCheck]] = {
    "single": _single_row,
    "bundled": _bundled_row,
    "tool_gate": _tool_gate_row,
}


def _bounded_listing(ref: str, directory: Path) -> list[Path]:
    """Entries sorted, reading at most the limit + 1 so an oversized directory is not walked."""
    entries: list[Path] = []
    try:
        with os.scandir(directory) as scan:
            for item in scan:
                entries.append(Path(item.path))
                if len(entries) > MAX_CALIBRATION_FILES:
                    raise _bad_calibration(ref, "-", "too many entries")
    except OSError:
        raise_detached(_bad_calibration(ref, "-", "unreadable directory"))
    return sorted(entries)


class DecisionsetLoader:
    """Loads decisionsets through the registry."""

    def __init__(self, registry: ModuleRegistry) -> None:
        self._registry = registry

    def load(self, ref: str) -> LoadedDecisionset:
        """Load and validate a decisionset including its calibration sets.

        Raises:
            AaestroError: ``MOD_001`` if unresolved, ``MOD_003`` on schema or calibration
                violations.
        """
        path, document = self._registry.load_document(ref)
        try:
            manifest = DecisionsetManifest.model_validate(document)
        except ValidationError as err:
            reject_module(ref, err)
        spec = manifest.spec
        questions = {n: d.to_question(n, spec.defaults.bands) for n, d in spec.questions.items()}
        directory = path.root / CALIBRATION_DIR
        if os.path.lexists(directory):
            if directory.is_symlink() or not directory.is_dir():
                raise _bad_calibration(ref, "-", "calibration is not a plain directory")
            for entry in _bounded_listing(ref, directory):
                if entry.suffix != ".jsonl":
                    continue  # report.json 등 다른 산출물은 이 검증의 대상이 아니다
                name, shape = set_shape_of(entry.name)
                decl = spec.questions.get(name)
                if decl is None:
                    raise _bad_calibration(ref, name, "set for an undeclared question")
                if not decl.usable_uses(shape=shape):
                    raise _bad_calibration(ref, name, f"{shape} set for a question no use asks")
                _check_calibration_file(ref, entry, name, _ROW_CHECKS[shape](decl))
        return LoadedDecisionset(ref=ref, manifest=manifest, questions=questions)
