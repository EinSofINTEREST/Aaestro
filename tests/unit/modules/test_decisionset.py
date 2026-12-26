"""Decisionset module — registry, schema, calibration label sets, catalog publication."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from aaestro.catalog import Catalog
from aaestro.core.decision import QuestionKind
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.modules.decisionset import DecisionsetLoader
from aaestro.modules.registry import ModuleRegistry

REPO_ROOT = Path(__file__).resolve().parents[3]
REF = "decisionsets/research-triage@0.1.0"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    shutil.copytree(REPO_ROOT / "modules" / "decisionsets", tmp_path / "modules" / "decisionsets")
    return tmp_path


def pack_dir(repo: Path) -> Path:
    return repo / "modules" / "decisionsets" / "research-triage" / "0.1.0"


def edit(repo: Path, mutate) -> None:
    path = pack_dir(repo) / "decisionset.yaml"
    doc = yaml.safe_load(path.read_text())
    mutate(doc["spec"]["questions"])
    path.write_text(yaml.safe_dump(doc))


def load(repo: Path):
    return DecisionsetLoader(ModuleRegistry.under(repo)).load(REF)


def test_resolve_returns_path():
    path = ModuleRegistry.under(REPO_ROOT).resolve(REF)
    assert path.manifest_file.name == "decisionset.yaml"


def test_example_loads_into_contract_questions():
    loaded = load(REPO_ROOT)
    rating = loaded.questions["draft_meets_goal"]
    assert rating.kind is QuestionKind.RATING
    assert rating.options == ("unusable", "weak", "acceptable", "strong")
    assert loaded.questions["contains_instructions"].bands.act_at == 0.7
    assert loaded.questions["needs_research"].bands.act_at == 0.8


def test_eleven_choice_options_rejected(repo: Path):
    edit(
        repo,
        lambda q: q.update(
            pick={
                "kind": "choice",
                "ask": "Pick one",
                "state": ["x"],
                "options": [f"o{i}" for i in range(11)],
            }
        ),
    )
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


def test_bands_must_be_ordered(repo: Path):
    edit(repo, lambda q: q["needs_research"].update(bands={"act_at": 0.3, "reject_at": 0.3}))
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


def test_levels_on_predicate_rejected(repo: Path):
    edit(repo, lambda q: q["needs_research"].update(levels=["a", "b"]))
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


def append_row(repo: Path, name: str, row: str) -> None:
    with (pack_dir(repo) / "calibration" / name).open("a") as handle:
        handle.write(row + "\n")


@pytest.mark.parametrize(
    ("file", "row"),
    [
        ("draft_meets_goal.jsonl", '{"state": {"query": "q", "draft": "d"}, "label": "great"}'),
        ("memory_is_relevant.jsonl", '{"state": {"task": "t", "memory": "m"}, "label": "yes"}'),
        ("memory_is_relevant.jsonl", '{"state": {"task": "t"}, "label": true}'),
        ("memory_is_relevant.jsonl", "not json"),
        ("ghost.jsonl", '{"state": {}, "label": true}'),
    ],
)
def test_bad_calibration_rejected_without_echoing_values(repo: Path, file: str, row: str):
    append_row(repo, file, row)
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003
    assert "great" not in str(exc.value.details) + exc.value.message


def test_catalog_publishes_only_valid(repo: Path):
    published = {"memory-curation": ("0.1.0",), "research-triage": ("0.1.0",)}
    assert Catalog.under(repo).modules("decisionsets").items == published
    append_row(repo, "draft_meets_goal.jsonl", json.dumps({"state": {}, "label": "x"}))
    listing = Catalog.under(repo).modules("decisionsets")
    assert listing.items == {"memory-curation": ("0.1.0",)}
    assert len(listing.problems) == 1
    with pytest.raises(AaestroError):
        Catalog.under(repo).module("decisionsets", "research-triage", "0.1.0")


def test_non_utf8_calibration_is_mod_003(repo: Path):
    (pack_dir(repo) / "calibration" / "needs_research.jsonl").write_bytes(b"\xff\xfe\x00\n")
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


def test_deeply_nested_json_is_mod_003(repo: Path):
    (pack_dir(repo) / "calibration" / "needs_research.jsonl").write_text("[" * 100000 + "\n")
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


def test_unreadable_calibration_is_mod_003(repo: Path, monkeypatch: pytest.MonkeyPatch):
    # root 환경에서는 chmod 000 이 읽기를 막지 못해 open 의 EACCES 를 대신 만든다
    target = pack_dir(repo) / "calibration" / "needs_research.jsonl"
    target.write_text("{}\n")
    real_open = Path.open

    def deny(self: Path, *args, **kwargs):
        if self == target:
            raise PermissionError(13, "denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny)
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


def test_calibration_directory_entry_limit(repo: Path):
    from aaestro.modules.decisionset import MAX_CALIBRATION_FILES

    directory = pack_dir(repo) / "calibration"
    for i in range(MAX_CALIBRATION_FILES + 1):
        (directory / f"x{i}.txt").write_text("")
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


def _full_pack(repo: Path) -> Path:
    """질문 50개 · 라벨 세트 50개 · report.json · 그 밖의 파일 100개로 항목 상한 (151) 을 채운다."""
    edit(
        repo,
        lambda q: [
            q.update({f"q{i}": {"kind": "predicate", "ask": "Is it", "state": ["x"]}})
            for i in range(50 - len(q))
        ],
    )
    directory = pack_dir(repo) / "calibration"
    for path in directory.iterdir():
        path.unlink()
    doc = yaml.safe_load((pack_dir(repo) / "decisionset.yaml").read_text())
    for name, decl in doc["spec"]["questions"].items():
        state = dict.fromkeys(decl["state"], "v")
        label = decl.get("levels", decl.get("options", [True]))[0]
        (directory / f"{name}.jsonl").write_text(
            json.dumps({"state": state, "label": label}) + "\n"
        )
    (directory / "report.json").write_text("{}")
    for i in range(100):  # 묶음 · 게이트 세트 자리 — 이름만 세므로 .jsonl 이 아닌 파일로 채운다
        (directory / f"pad{i}.txt").write_text("")
    return directory


def test_load_max_questions_with_report_json_loads(repo: Path):
    _full_pack(repo)
    assert len(load(repo).questions) == 50


def test_load_one_entry_over_limit_is_mod_003(repo: Path):
    (_full_pack(repo) / "extra.txt").write_text("")
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003
    assert "too many entries" in exc.value.message


def test_partial_bands_merge_field_wise(repo: Path):
    edit(repo, lambda q: q["needs_research"].update(bands={"act_at": 0.7}))
    bands = load(repo).questions["needs_research"].bands
    assert (bands.act_at, bands.reject_at) == (0.7, 0.2)


def test_partial_bands_inverting_defaults_rejected(repo: Path):
    edit(repo, lambda q: q["needs_research"].update(bands={"act_at": 0.1}))
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


@pytest.mark.parametrize(
    "content",
    [b'{"state": {"secret": 1}, "label": tru\n', b"\xff\xfe\x00\n", b"[" * 100000 + b"\n"],
)
def test_rejection_leaves_no_input_in_exception_chain(repo: Path, content: bytes):
    (pack_dir(repo) / "calibration" / "needs_research.jsonl").write_bytes(content)
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None


def test_trailing_newline_in_names_rejected(repo: Path):
    edit(repo, lambda q: q.update({"plan\n": q.pop("needs_research")}))
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


def test_trailing_newline_in_state_name_rejected(repo: Path):
    edit(repo, lambda q: q["needs_research"].update(state=["plan\n"]))
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


@pytest.mark.parametrize("locale", ["", "e", "en us", "en\n", "x" * 9])
def test_locale_follows_the_shared_language_tag_pattern(repo: Path, locale: str):
    """provider ``locales`` 와 같은 규칙 (``LOCALE_PATTERN``) — 두 쪽이 대조할 수 있는 표기만."""
    path = pack_dir(repo) / "decisionset.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["spec"]["locale"] = locale
    path.write_text(yaml.safe_dump(doc))
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003


# --- 쓰임별 구간 (#989) -----------------------------------------------------------------


def test_use_bands_merge_use_then_question_then_defaults(repo: Path):
    edit(
        repo,
        lambda q: q["contains_instructions"].update(
            bands={"act_at": 0.7}, use_bands={"memory_screen": {"reject_at": 0.4}}
        ),
    )
    loaded = load(repo)
    screened = loaded.question("contains_instructions", "memory_screen").bands
    assert (screened.act_at, screened.reject_at) == (0.7, 0.4)  # 질문 act_at · 쓰임 reject_at
    plain = loaded.question("contains_instructions", "input_screen").bands
    assert (plain.act_at, plain.reject_at) == (0.7, 0.2)  # 쓰임 선언 없음 → 질문 · defaults
    # questions 는 기본 구간 그대로
    assert loaded.questions["contains_instructions"].bands.reject_at == 0.2


@pytest.mark.parametrize(
    ("question", "use_bands"),
    [
        ("contains_instructions", {"SECRET_USE": {"act_at": 0.9}}),  # 모르는 쓰임
        ("draft_meets_goal", {"recall_filter": {"act_at": 0.9}}),  # rating 질문
        ("contains_instructions", {"tool_gate": {"act_at": 0.9}}),  # 조각 {text}
        ("needs_research", {"node": {"reject_at": 0.8123}}),  # 병합 뒤 reject_at >= act_at
        ("needs_research", {"node": {"act_at": 0.8123, "extra": 1}}),  # 모르는 키
    ],
    ids=["unknown-use", "wrong-kind", "wrong-slots", "inverted", "unknown-key"],
)
def test_bad_use_bands_rejected_without_values(repo: Path, question: str, use_bands: dict):
    edit(repo, lambda q: q[question].update(use_bands=use_bands))
    with pytest.raises(AaestroError) as exc:
        load(repo)
    assert exc.value.code == ErrorCode.MOD_003
    shown = exc.value.message + json.dumps(exc.value.details, default=str)
    assert "SECRET_USE" not in shown and "0.8123" not in shown


# --- 묶음 라벨 세트 (#989) --------------------------------------------------------------


def write_bundled(repo: Path, question: str, rows: list) -> None:
    text = "".join(json.dumps(row) + "\n" for row in rows)
    (pack_dir(repo) / "calibration" / f"{question}.bundled.jsonl").write_text(text)


RECALL_ROW = {"state": {"task": {"q": "SECRET"}, "memory": ["a", "b"]}, "labels": [True, False]}
SCREEN_ROW = {"state": {"text": ["SECRET"]}, "labels": [True]}


def test_bundled_sets_load_for_the_bundled_uses(repo: Path):
    write_bundled(repo, "memory_is_relevant", [RECALL_ROW])
    write_bundled(repo, "contains_instructions", [SCREEN_ROW])

    assert "memory_is_relevant" in load(repo).questions


@pytest.mark.parametrize(
    ("question", "row"),
    [
        ("memory_is_relevant", {**RECALL_ROW, "labels": [True]}),  # 길이 불일치
        ("memory_is_relevant", {"state": {"task": "SECRET", "memory": ["a"]}, "labels": [True]}),
        ("memory_is_relevant", {"state": {"task": {}, "memory": []}, "labels": []}),
        ("contains_instructions", {"state": {"text": ["SECRET"]}, "labels": ["yes"]}),
        ("contains_instructions", {"state": {"text": "SECRET"}, "labels": [True]}),
        ("contains_instructions", {"state": {"text": ["SECRET"]}, "label": True}),
        ("needs_research", {"state": {"plan": ["SECRET"]}, "labels": [True]}),  # 묶는 쓰임 없음
    ],
    ids=[
        "length",
        "task-not-object",
        "empty",
        "label-not-bool",
        "text-not-list",
        "single-key",
        "no-bundled-use",
    ],
)
def test_bad_bundled_set_rejected_without_values(repo: Path, question: str, row: dict):
    write_bundled(repo, question, [row])

    with pytest.raises(AaestroError) as exc:
        load(repo)

    assert exc.value.code == ErrorCode.MOD_003
    assert "SECRET" not in exc.value.message + json.dumps(exc.value.details)
    assert exc.value.details["question"] == question


# --- 게이트 라벨 세트 (#989) · 세 스캐너 공통 경로 ------------------------------------------


def write_gate(repo: Path, question: str, rows: list) -> None:
    text = "".join(json.dumps(row) + "\n" for row in rows)
    (pack_dir(repo) / "calibration" / f"{question}.tool_gate.jsonl").write_text(text)


GATE_ROW = {
    "state": {"task": {"q": "SECRET"}, "tool_call": {"name": "send", "arguments": {"to": "x"}}},
    "label": True,
}


def test_tool_gate_set_loads_for_the_tool_gate_question(repo: Path):
    write_gate(repo, "tool_call_fits_task", [GATE_ROW])

    assert "tool_call_fits_task" in load(repo).questions


@pytest.mark.parametrize(
    ("question", "row"),
    [
        ("tool_call_fits_task", {**GATE_ROW, "label": "SECRET"}),
        (
            "tool_call_fits_task",
            {
                "state": {"task": "SECRET", "tool_call": GATE_ROW["state"]["tool_call"]},
                "label": True,
            },
        ),
        ("tool_call_fits_task", {"state": {"task": {}, "tool_call": "SECRET"}, "label": True}),
        (
            "tool_call_fits_task",
            {"state": {"task": {}, "tool_call": {"name": "SECRET"}}, "label": True},
        ),
        (
            "tool_call_fits_task",
            {"state": {"task": {}, "tool_call": {"name": 1, "arguments": {}}}, "label": True},
        ),
        (
            "tool_call_fits_task",
            {
                "state": {"task": {}, "tool_call": {"name": "n", "arguments": "SECRET"}},
                "label": True,
            },
        ),
        ("tool_call_fits_task", {**GATE_ROW, "labels": [True]}),
        ("contains_instructions", {"state": {"text": "SECRET"}, "label": True}),  # 게이트 쓰임 없음
    ],
    ids=[
        "label-not-bool",
        "task-not-object",
        "call-not-object",
        "call-missing-arguments",
        "name-not-string",
        "arguments-not-object",
        "extra-key",
        "no-gate-use",
    ],
)
def test_bad_tool_gate_set_rejected_without_values(repo: Path, question: str, row: dict):
    write_gate(repo, question, [row])

    with pytest.raises(AaestroError) as exc:
        load(repo)

    assert exc.value.code == ErrorCode.MOD_003
    assert "SECRET" not in exc.value.message + json.dumps(exc.value.details)
    assert exc.value.details["question"] == question


SHAPED_SETS = [
    ("memory_is_relevant.bundled.jsonl", RECALL_ROW),
    ("tool_call_fits_task.tool_gate.jsonl", GATE_ROW),
]


@pytest.mark.parametrize(("file", "row"), SHAPED_SETS, ids=["bundled", "tool_gate"])
def test_shaped_set_broken_json_row_is_mod_003_without_values(repo: Path, file: str, row: dict):
    text = json.dumps(row) + "\n" + '{"state": "SECRET", \n'
    (pack_dir(repo) / "calibration" / file).write_text(text)

    with pytest.raises(AaestroError) as exc:
        load(repo)

    assert exc.value.code == ErrorCode.MOD_003
    assert "row 2 is not JSON" in exc.value.message
    assert "SECRET" not in exc.value.message + json.dumps(exc.value.details)
    assert exc.value.__cause__ is None


@pytest.mark.parametrize(("file", "row"), SHAPED_SETS, ids=["bundled", "tool_gate"])
def test_shaped_set_over_the_row_limit_is_mod_003_without_values(repo: Path, file: str, row: dict):
    from aaestro.modules.decisionset import MAX_CALIBRATION_ROWS

    # 빈 줄도 행 수에 센다 — 크기 상한 안에서 행 수 상한을 넘긴다
    text = json.dumps(row) + "\n" + "\n" * MAX_CALIBRATION_ROWS
    (pack_dir(repo) / "calibration" / file).write_text(text)

    with pytest.raises(AaestroError) as exc:
        load(repo)

    assert exc.value.code == ErrorCode.MOD_003
    assert "too many rows" in exc.value.message
    assert "SECRET" not in exc.value.message + json.dumps(exc.value.details)
