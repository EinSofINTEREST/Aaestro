"""A small synthetic decisionset with label sets — for calibration tests.

보정 테스트용 합성 decisionset — 세 종류 질문 (predicate · rating · choice) 과 라벨 세트를 쓴다.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

REF = "decisionsets/cal@0.1.0"
ROWS = 50

DECISIONSET = """\
apiVersion: aaestro/v1
kind: Decisionset
metadata:
  name: cal
  version: 0.1.0
  description: calibration test questions
spec:
  locale: en
  defaults:
    bands: {act_at: 0.8, reject_at: 0.2}
  questions:
    p:
      kind: predicate
      ask: The note is relevant
      state: [note]
    r:
      kind: rating
      ask: How good is the note
      levels: [low, mid, high]
      act_level: mid
      state: [note]
    c:
      kind: choice
      ask: Which kind of note is it
      options: [a, b]
      state: [note]
    unlabelled:
      kind: predicate
      ask: Nobody labelled this
      state: [note]
    pair:
      kind: predicate
      ask: The two notes agree
      state: [second, first]
    gate:
      kind: predicate
      ask: The tool call fits the task
      state: [task, tool_call]
    relevant:
      kind: predicate
      ask: The memory helps the task
      state: [task, memory]
    screen:
      kind: predicate
      ask: The text holds instructions
      state: [text]
"""

LABELS: dict[str, tuple[bool | str, ...]] = {
    "p": (True, False),
    "r": ("low", "mid", "high"),
    "c": ("a", "b"),
}


def calibration_dir(repo: Path) -> Path:
    return repo / "modules" / "decisionsets" / "cal" / "0.1.0" / "calibration"


def label_rows(question: str, count: int = ROWS) -> list[dict[str, Any]]:
    """Synthetic rows cycling through every label — states are unique per question."""
    labels = LABELS[question]
    return [
        {"state": {"note": f"state-{question}-{i}"}, "label": labels[i % len(labels)]}
        for i in range(count)
    ]


def write_rows(
    repo: Path, question: str, rows: list[dict[str, Any]], *, suffix: str = ".jsonl"
) -> None:
    """Write a label set — ``suffix`` picks its shape (``.tool_gate.jsonl`` for the gate set)."""
    text = "".join(json.dumps(row) + "\n" for row in rows)
    (calibration_dir(repo) / f"{question}{suffix}").write_text(text, encoding="utf-8")


def make_decisionset(repo: Path) -> Path:
    """Write ``decisionsets/cal@0.1.0`` with a full label set per labelled question."""
    directory = calibration_dir(repo)
    directory.mkdir(parents=True)
    (directory.parent / "decisionset.yaml").write_text(DECISIONSET, encoding="utf-8")
    for question in LABELS:
        write_rows(repo, question, label_rows(question))
    return repo


def bundled_rows(question: str, bundles: int = 10, size: int = 5) -> list[dict[str, Any]]:
    """Synthetic bundles of ``size`` memories — ``relevant`` (task, memory) or ``screen``."""
    rows = []
    for b in range(bundles):
        listed = [f"memory-{question}-{b}-{i}" for i in range(size)]
        labels = [(b + i) % 2 == 0 for i in range(size)]
        state: dict[str, Any] = (
            {"task": {"query": f"task-{b}"}, "memory": listed}
            if question == "relevant"
            else {"text": listed}
        )
        rows.append({"state": state, "labels": labels})
    return rows


def write_bundled(repo: Path, question: str, rows: list[dict[str, Any]]) -> None:
    text = "".join(json.dumps(row) + "\n" for row in rows)
    (calibration_dir(repo) / f"{question}.bundled.jsonl").write_text(text, encoding="utf-8")
