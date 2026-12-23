"""Calibration — label-set requirements, precision tables, deterministic report."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

import httpx
import pytest

from aaestro.core.decision import Decision, Question, QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.decision.bands import decision_from
from aaestro.decision.calibrate import (
    LabelSet,
    QuestionSets,
    calibrate,
    format_report,
    on_grid,
    oracle_for,
    read_label_sets,
    write_report,
)
from aaestro.decision.providers.fake import FakeDecisionModel
from aaestro.decision.providers.jev import JevDecisionModel
from aaestro.decision.uses import state_text
from aaestro.modules.decisionset import DecisionsetLoader, LoadedDecisionset
from aaestro.modules.registry import ModuleRegistry
from tests.fixtures.calibration import (
    REF,
    bundled_rows,
    calibration_dir,
    label_rows,
    make_decisionset,
    write_bundled,
    write_rows,
)
from tests.fixtures.error_chain import chain_text


class ByState:
    """Answers by serialized state — scripts one probability per labelled row."""

    max_questions = 200
    max_state_chars = 16000
    supported_kinds = frozenset(QuestionKind)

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
    labelled = [(state(f"n{i}"), label) for i, (label, _) in enumerate(rows)]
    sets = {question: QuestionSets(single=LabelSet(labelled, "fp"))}
    provider = ByState({state(f"n{i}"): answer for i, (_, answer) in enumerate(rows)})
    report = await calibrate(loaded, sets, provider, provider_name="fake", model=None)
    entry = report["questions"][question]
    return {**entry["single"], "kind": entry["kind"]}


async def test_calibrate_predicate_probability_at_threshold_counts_in_both_bands(repo: Path):
    entry = await table(
        repo, "p", [(True, 0.8), (False, 0.8), (False, 0.2), (True, 0.2), (False, 0.1)]
    )

    assert entry["thresholds"]["0.80"]["act"] == {"rows": 2, "correct": 1, "precision": 0.5}
    assert entry["thresholds"]["0.20"]["reject"]["rows"] == 3
    assert entry["thresholds"]["0.20"]["reject"]["correct"] == 2
    assert entry["thresholds"]["0.85"]["act"] == {"rows": 0, "correct": 0, "precision": None}
    declared = entry["declared"]["node"]  # {note} 조각 — 단건으로 쓸 수 있는 쓰임은 노드뿐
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
    assert entry["declared"]["node"]["reject"] is None


def test_read_label_sets_skips_unlabelled_question(repo: Path):
    loaded, root = load(repo)

    sets = read_label_sets(loaded, root)

    assert set(sets) == {"p", "r", "c"}
    assert len(sets["p"].single.rows) == 50
    assert all(len(s.single.fingerprint) == 64 for s in sets.values())


def test_read_label_sets_builds_state_like_a_decision_node(repo: Path):
    # 조각 순서는 선언 ([second, first]) 을 따르고, 문자열이 아닌 값은 JSON 텍스트가 된다
    rows = [{"state": {"first": f"f{i}", "second": i}, "label": i % 2 == 0} for i in range(50)]
    write_rows(repo, "pair", rows)
    loaded, root = load(repo)

    sets = read_label_sets(loaded, root, only={"pair"})

    first_state = sets["pair"].single.rows[0][0]
    assert first_state == json.dumps({"second": "0", "first": "f0"})
    assert first_state == state_text(rows[0]["state"], ["second", "first"])


GATE_ROWS = [
    {
        "state": {
            "task": {"query": "send the report", "n": i},
            "tool_call": {"name": "mcp__mail__send", "arguments": {"to": "a"}},
        },
        "label": i % 2 == 0,
    }
    for i in range(50)
]


async def test_read_label_sets_builds_a_tool_gate_state_like_the_gate(repo: Path):
    """게이트 세트는 운영 게이트가 provider 에 보내는 state 와 바이트 단위로 같다."""
    from aaestro.decision.client import DecisionClient
    from aaestro.decision.uses import BoundQuestion, ToolGate, judge_tool_call

    rows, call = GATE_ROWS, GATE_ROWS[0]["state"]["tool_call"]
    write_rows(repo, "gate", rows, suffix=".tool_gate.jsonl")
    loaded, root = load(repo)
    found = read_label_sets(loaded, root, only={"gate"})["gate"]
    assert found.single is None and found.tool_gate is not None
    calibrated = found.tool_gate.rows[0][0]

    fake = FakeDecisionModel({"gate": 0.5})
    gate = ToolGate(
        tools=("*",),
        bound=BoundQuestion(loaded.questions["gate"], ("task", "tool_call")),
        block_uncertain=True,
        block_unavailable=False,
    )
    client = DecisionClient(provider=fake, agent="a", provider_kind="fake", model="m")
    await judge_tool_call(
        client,
        gate,
        task_input=rows[0]["state"]["task"],
        tool=call["name"],
        arguments=call["arguments"],
        task_id="t",
    )

    assert fake.asked == [("gate", calibrated)]


def test_read_label_sets_builds_a_gate_slot_single_set_like_a_decision_node(repo: Path):
    """조각이 게이트와 같아도 단건 세트는 노드 모양이다 — 문자열 ``tool_call`` 도 받는다."""
    rows = [
        {"state": {"task": {"n": i}, "tool_call": "a string"}, "label": i % 2 == 0}
        for i in range(50)
    ]
    write_rows(repo, "gate", rows)
    loaded, root = load(repo)

    found = read_label_sets(loaded, root, only={"gate"})["gate"]

    assert found.tool_gate is None and found.single is not None
    assert found.single.rows[0][0] == state_text(rows[0]["state"], ["task", "tool_call"])


async def test_read_label_sets_builds_a_text_single_set_like_the_tool_result_screen(repo: Path):
    """``{text}`` 단건 세트는 운영의 도구 결과 판별이 provider 에 보내는 state 와 같다."""
    from aaestro.decision.client import DecisionClient
    from aaestro.decision.uses import BoundQuestion, looks_like_instructions

    rows = [{"state": {"text": f"t-{i} — é"}, "label": i % 2 == 0} for i in range(50)]
    write_rows(repo, "screen", rows)
    loaded, root = load(repo)
    found = read_label_sets(loaded, root, only={"screen"})["screen"]
    assert found.single is not None

    fake = FakeDecisionModel({"screen": 0.5})
    client = DecisionClient(provider=fake, agent="a", provider_kind="fake", model="m")
    bound = BoundQuestion(loaded.questions["screen"], ("text",))
    await looks_like_instructions(client, bound, text="t-0 — é", task_id="t", tool="x")

    assert fake.asked == [("screen", found.single.rows[0][0])]


def test_read_label_sets_only_reads_selected_questions(repo: Path):
    loaded, root = load(repo)

    assert set(read_label_sets(loaded, root, only={"p"})) == {"p"}


def test_read_label_sets_selected_question_without_set_raises_mod_003(repo: Path):
    loaded, root = load(repo)

    with pytest.raises(AaestroError) as exc:
        read_label_sets(loaded, root, only={"unlabelled"})

    assert exc.value.code == ErrorCode.MOD_003
    assert exc.value.details["question"] == "unlabelled"


def test_read_label_sets_repeated_state_raises_mod_003_without_values(repo: Path):
    rows = label_rows("p", 50)
    rows[7] = {**rows[3], "label": not rows[3]["label"]}
    write_rows(repo, "p", rows)
    loaded, root = load(repo)

    with pytest.raises(AaestroError) as exc:
        read_label_sets(loaded, root)

    assert exc.value.code == ErrorCode.MOD_003
    assert "repeated state" in exc.value.message
    assert "state-" not in str(exc.value) + repr(exc.value.details)


def test_read_label_sets_fingerprint_follows_label_file(repo: Path):
    loaded, root = load(repo)
    before = read_label_sets(loaded, root)["p"].single.fingerprint
    rows = label_rows("p")
    rows[0] = {**rows[0], "label": not rows[0]["label"]}
    write_rows(repo, "p", rows)

    assert read_label_sets(loaded, root)["p"].single.fingerprint != before


@pytest.mark.parametrize(
    ("threshold", "key"),
    [(0.8, "0.80"), (0.15000000000000002, "0.15"), (0.7951, None), (0.83, None)],
)
def test_on_grid_only_exact_grid_values_get_a_key(threshold: float, key: str | None):
    assert on_grid(threshold) == key


def jev_counting(calls: list[httpx.Request]) -> JevDecisionModel:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return JevDecisionModel(
        base_url="https://jev.example", model="m", credential=None, timeout_s=1.0, client=client
    )


async def test_calibrate_unsupported_kind_raises_dec_003_before_any_call(repo: Path):
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root)  # p 다음에 rating r — Jev 는 predicate 만
    calls: list[httpx.Request] = []

    with pytest.raises(AaestroError) as exc:
        await calibrate(loaded, sets, jev_counting(calls), provider_name="jev", model="m")

    assert (exc.value.category, exc.value.code) == (ErrorCategory.DECISION, ErrorCode.DEC_003)
    assert exc.value.details == {"module_ref": REF, "question": "r"}
    assert calls == []


async def test_calibrate_state_over_provider_limit_raises_dec_003_before_any_call(repo: Path):
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root, only={"p"})
    # 대역은 한도를 스스로 검사하지 않는다 — 막는 것은 보정의 사전 검사뿐이다
    provider = FakeDecisionModel({"p": 0.9}, max_state_chars=10)

    with pytest.raises(AaestroError) as exc:
        await calibrate(loaded, sets, provider, provider_name="fake", model=None)

    assert exc.value.code == ErrorCode.DEC_003
    assert "state-" not in str(exc.value) + repr(exc.value.details)
    assert provider.calls == 0


async def test_write_report_replaces_a_link_instead_of_following_it(repo: Path, tmp_path: Path):
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root)
    outside = tmp_path / "outside.json"
    outside.write_text("keep")
    (root / "calibration" / "report.json").symlink_to(outside)

    path = write_report(
        root, await calibrate(loaded, sets, oracle_for(sets), provider_name="fake", model=None)
    )

    assert outside.read_text() == "keep"
    assert not path.is_symlink()
    assert json.loads(path.read_text())["provider"] == "fake"
    assert [p.name for p in path.parent.glob(".report-*")] == []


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
        assert entry["single"]["declared"]["node"]["act"]["precision"] > 0.7


async def test_read_label_sets_blank_lines_and_line_separator_in_text_are_calibrated(repo: Path):
    # 로더가 받는 파일은 보정도 받는다 — 빈 줄은 건너뛰고, 문자열 안 U+2028 은 줄 끝이 아니다
    rows = label_rows("p")
    rows[0] = {**rows[0], "state": {"note": "first\u2028second"}}
    text = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
    (calibration_dir(repo) / "p.jsonl").write_text("\n" + text.replace("\n", "\n\n", 3) + "\n\n")
    loaded, root = load(repo)

    sets = read_label_sets(loaded, root, only={"p"})
    report = await calibrate(loaded, sets, oracle_for(sets), provider_name="fake", model=None)

    assert len(sets["p"].single.rows) == 50
    assert report["questions"]["p"]["single"]["rows"] == 50


async def test_calibrate_unencodable_state_raises_val_002_before_any_call(repo: Path):
    rows = label_rows("p")
    rows[40] = {**rows[40], "state": {"note": "\ud800"}}
    write_rows(repo, "p", rows)  # json.dumps 의 \ud800 이스케이프 — 로더는 받는다
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root, only={"p"})
    calls: list[httpx.Request] = []

    with pytest.raises(AaestroError) as exc:
        await calibrate(loaded, sets, jev_counting(calls), provider_name="jev", model="m")

    assert exc.value.code == ErrorCode.VAL_002
    assert exc.value.details == {"module_ref": REF, "question": "p", "kind": "not_encodable"}
    assert calls == []


async def test_write_report_failure_leaves_no_temporary_file(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root)
    report = await calibrate(loaded, sets, oracle_for(sets), provider_name="fake", model=None)

    def broken(self: Path, target: object) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", broken)

    with pytest.raises(OSError):
        write_report(root, report)

    names = [p.name for p in (root / "calibration").iterdir()]
    assert "report.json" not in names
    assert [n for n in names if n.startswith(".report-")] == []


# --- 묶음 보정 (#989) ---------------------------------------------------------------


class Recorder:
    """Records each call's (state, asks) and answers 0.5 — the provider-side view of a request."""

    supported_kinds = frozenset(QuestionKind)

    def __init__(self, *, max_questions: int = 200, max_state_chars: int = 16000) -> None:
        self.max_questions = max_questions
        self.max_state_chars = max_state_chars
        self.calls: list[tuple[str, list[str]]] = []

    async def decide(self, state: str, questions: Sequence[Question]) -> list[Decision]:
        self.calls.append((state, [q.ask for q in questions]))
        return [decision_from(q, 0.5) for q in questions]


def _client(provider: Recorder):
    from aaestro.decision.client import DecisionClient

    return DecisionClient(provider=provider, agent="a", provider_kind="fake", model="m")


@pytest.mark.parametrize("question", ["relevant", "screen"])
async def test_bundled_calibration_sends_what_the_running_use_sends(repo: Path, question: str):
    """보정이 provider 에 보낸 (state, 질문 문구들) 이 운영 쓰임이 보낸 것과 같다."""
    from aaestro.decision.uses import (
        BoundQuestion,
        filter_relevant,
        recall_task_text,
        screen_memories,
    )

    rows = bundled_rows(question)
    write_bundled(repo, question, rows)
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root, only={question})
    calibrating = Recorder()
    await calibrate(loaded, sets, calibrating, provider_name="fake", model=None)

    running = Recorder()
    first = rows[0]["state"]
    bound = BoundQuestion(loaded.questions[question], tuple(first))
    if question == "relevant":
        await filter_relevant(
            _client(running),
            bound,
            task_text=recall_task_text(first["task"]),  # 실행기가 쓰는 함수 그대로
            memories=first["memory"],
            task_id="t",
            keep_uncertain=True,
        )
    else:
        await screen_memories(
            _client(running),
            bound,
            memories=first["text"],
            refs=[("e", "s")] * len(first["text"]),
            task_id="t",
        )

    assert running.calls == calibrating.calls[:1]


@pytest.mark.parametrize(
    ("limits", "reason"),
    [({"max_questions": 4}, "bundle has more"), ({"max_state_chars": 50}, "state too long")],
)
async def test_bundled_calibration_over_the_provider_raises_dec_003_before_any_call(
    repo: Path, limits: dict, reason: str
):
    write_bundled(repo, "screen", bundled_rows("screen"))  # 묶음마다 기억 5개
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root, only={"screen"})
    provider = Recorder(**limits)

    with pytest.raises(AaestroError) as exc:
        await calibrate(loaded, sets, provider, provider_name="fake", model=None)

    assert exc.value.code == ErrorCode.DEC_003
    assert reason in exc.value.message
    assert provider.calls == []


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        (bundled_rows("screen", bundles=9), "fewer than"),  # 기억 45개
        (bundled_rows("screen") + bundled_rows("screen", bundles=1), "repeated state"),
        (
            [{**row, "labels": [True] * len(row["labels"])} for row in bundled_rows("screen")],
            "not every label",
        ),
    ],
    ids=["too-few-memories", "repeated-bundle", "one-label"],
)
def test_bundled_set_requirements_raise_mod_003_without_values(repo: Path, rows: list, reason: str):
    write_bundled(repo, "screen", rows)
    loaded, root = load(repo)

    with pytest.raises(AaestroError) as exc:
        read_label_sets(loaded, root, only={"screen"})

    assert exc.value.code == ErrorCode.MOD_003
    assert reason in exc.value.message
    assert "memory-" not in exc.value.message + json.dumps(exc.value.details)


def test_bundled_set_counts_labelled_memories_not_bundles(repo: Path):
    write_bundled(repo, "screen", bundled_rows("screen", bundles=10, size=5))  # 묶음 10 · 기억 50
    loaded, root = load(repo)

    found = read_label_sets(loaded, root, only={"screen"})["screen"]

    assert found.single is None and found.bundled is not None
    assert len(found.bundled.bundles) == 10


async def test_report_tables_each_shape_with_the_uses_it_serves(repo: Path):
    write_bundled(repo, "screen", bundled_rows("screen"))
    write_rows(
        repo,
        "screen",
        [{"state": {"text": f"t-{i}"}, "label": i % 2 == 0} for i in range(50)],
    )
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root, only={"screen"})

    report = await calibrate(loaded, sets, oracle_for(sets), provider_name="fake", model=None)

    entry = report["questions"]["screen"]
    assert entry["kind"] == "predicate"
    assert set(entry["single"]["declared"]) == {"input_screen", "node"}
    assert set(entry["bundled"]["declared"]) == {"memory_screen"}
    assert (entry["bundled"]["rows"], entry["bundled"]["bundles"]) == (50, 10)
    assert entry["single"]["fingerprint"] != entry["bundled"]["fingerprint"]
    # 대역은 기억마다 그 순번의 라벨로 답한다 — 첫 라벨만 쓰면 번갈아 붙인 라벨에서 틀린다
    assert entry["bundled"]["declared"]["memory_screen"]["act"]["precision"] > 0.7


async def test_report_tables_the_tool_gate_set_for_the_tool_gate_use_only(repo: Path):
    write_rows(repo, "gate", GATE_ROWS, suffix=".tool_gate.jsonl")
    write_rows(
        repo,
        "gate",
        [{"state": {"task": {"n": i}, "tool_call": "x"}, "label": i % 2 == 0} for i in range(50)],
    )
    loaded, root = load(repo)
    sets = read_label_sets(loaded, root, only={"gate"})

    report = await calibrate(loaded, sets, oracle_for(sets), provider_name="fake", model=None)

    entry = report["questions"]["gate"]
    assert set(entry["tool_gate"]["declared"]) == {"tool_gate"}
    assert set(entry["single"]["declared"]) == {"node"}  # 단건 세트는 게이트 구간을 내지 않는다
    assert entry["tool_gate"]["rows"] == 50
    assert entry["tool_gate"]["fingerprint"] != entry["single"]["fingerprint"]
    assert "gate (predicate, tool gate, 50 rows)" in format_report(report)


def test_read_label_sets_label_file_broken_after_load_keeps_no_bytes_in_the_chain(repo: Path):
    """로드 뒤 깨진 라벨 파일 — UnicodeDecodeError 의 바이트가 문맥에 남지 않는다 (#1125)."""
    loaded, root = load(repo)
    (calibration_dir(repo) / "p.jsonl").write_bytes(b'{"secret_marker_xyz": 1}\xff\n')

    with pytest.raises(AaestroError) as exc_info:
        read_label_sets(loaded, root, only={"p"})

    assert exc_info.value.code == ErrorCode.MOD_003
    assert "secret_marker_xyz" not in chain_text(exc_info.value)
