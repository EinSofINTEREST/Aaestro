"""``aaestro decision calibrate`` — fake by default, the configured adapter only with --live.

실 provider 는 부르지 않는다 — ``--live`` 경로는 어댑터 대역으로 배선만 본다.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from aaestro.access.baselines import url_target
from aaestro.cli import main as cli
from aaestro.cli.main import EXIT_FAILED, EXIT_OK, EXIT_USAGE, main
from aaestro.core.decision import QuestionKind
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.decision.providers.fake import FakeDecisionModel
from aaestro.decision.providers.jev import JevDecisionModel
from tests.fixtures.calibration import REF, calibration_dir, make_decisionset

SECRET = "calibration-secret-0123456789"
SECOND = "calibration-second-9876543210"
SINGLE_ENV = "AAESTRO_EGRESS_DECISION_KEY_POSEK"
PLURAL_ENV = "AAESTRO_EGRESS_DECISION_KEYS_POSEK"


class ClosingFake(FakeDecisionModel):
    """Records ``aclose`` — the CLI must close the live adapter after calibrating."""

    closed = 0

    async def aclose(self) -> None:
        type(self).closed += 1


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_decisionset(tmp_path / "repo")


def run(repo: Path, *extra: str) -> int:
    # 설정 디렉토리가 없으면 기본 배치로 선언을 읽는다 (catalog_for)
    no_config = str(repo / "no-config")
    return main(
        ["--root", str(repo), "decision", "calibrate", REF, "--config-dir", no_config, *extra]
    )


def test_decision_calibrate_default_uses_fake_writes_report_and_prints_table(repo: Path, capsys):
    assert run(repo) == EXIT_OK

    out = capsys.readouterr().out
    assert "provider=fake" in out
    assert "p (predicate, 50 rows)" in out
    report = json.loads((calibration_dir(repo) / "report.json").read_text())
    assert (report["provider"], report["model"], report["target_precision"]) == ("fake", None, 0.9)


@pytest.mark.parametrize(
    "extra", [("--live",), ("--live", "--provider", "posek"), ("--live", "--model", "m")]
)
def test_decision_calibrate_live_without_provider_or_model_is_usage_error(
    repo: Path, capsys, extra: tuple[str, ...]
):
    assert run(repo, *extra) == EXIT_USAGE

    assert "--provider and --model" in capsys.readouterr().err
    assert not (calibration_dir(repo) / "report.json").exists()


@pytest.fixture
def provider_decl() -> SimpleNamespace:
    return SimpleNamespace(
        kind="posek-kind", base_url="https://posek.example", allow_plaintext=False
    )


@pytest.fixture
def configured(
    monkeypatch: pytest.MonkeyPatch, provider_decl: SimpleNamespace
) -> list[tuple[str, dict[str, Any]]]:
    """One configured decision provider and an adapter stand-in that records its arguments."""
    built: list[tuple[str, dict[str, Any]]] = []
    config = SimpleNamespace(
        decision=SimpleNamespace(timeout_s=3.0, providers={"posek": provider_decl})
    )
    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: config)

    def adapter_for(kind: str):
        def build(**kwargs: Any) -> FakeDecisionModel:
            built.append((kind, kwargs))
            return ClosingFake({"p": 0.9, "r": [0.1, 0.1, 0.8], "c": [0.9, 0.1]})

        return build

    monkeypatch.setattr(cli, "adapter_for", adapter_for)
    monkeypatch.delenv(PLURAL_ENV, raising=False)
    monkeypatch.delenv("AAESTRO_EGRESS_PRIVATE_DESTINATIONS", raising=False)
    monkeypatch.setenv(SINGLE_ENV, SECRET)
    ClosingFake.closed = 0
    return built


def test_decision_calibrate_live_builds_adapter_by_configured_kind(
    repo: Path, configured: list, capsys
):
    assert run(repo, "--live", "--provider", "posek", "--model", "m-1") == EXIT_OK

    assert configured == [
        (
            "posek-kind",
            {
                "base_url": "https://posek.example",
                "model": "m-1",
                "credential": SECRET,
                "timeout_s": 3.0,
                "allow_plaintext": False,
            },
        )
    ]
    report_text = (calibration_dir(repo) / "report.json").read_text()
    report = json.loads(report_text)
    assert (report["provider"], report["model"]) == ("posek", "m-1")
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err + report_text


def test_decision_calibrate_live_unknown_provider_fails_cfg_001(
    repo: Path, configured: list, capsys
):
    assert run(repo, "--live", "--provider", "ghost", "--model", "m-1") == EXIT_FAILED

    assert "[CFG_001]" in capsys.readouterr().err
    assert configured == []


def live(repo: Path, *extra: str) -> int:
    return run(repo, "--live", "--provider", "posek", "--model", "m-1", *extra)


def test_decision_calibrate_live_closes_the_adapter(repo: Path, configured: list):
    assert live(repo) == EXIT_OK

    assert ClosingFake.closed == 1


def test_decision_calibrate_live_without_key_fails_before_building_the_adapter(
    repo: Path, configured: list, capsys, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv(SINGLE_ENV)

    assert live(repo) == EXIT_FAILED

    err = capsys.readouterr().err
    assert "[CFG_001]" in err
    assert "no key" in err
    assert configured == []
    assert not (calibration_dir(repo) / "report.json").exists()


def test_decision_calibrate_live_key_list_uses_first_key_without_printing_it(
    repo: Path, configured: list, capsys, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv(SINGLE_ENV)
    monkeypatch.setenv(PLURAL_ENV, f"{SECRET},{SECOND}")

    assert live(repo) == EXIT_OK

    assert configured[0][1]["credential"] == SECRET
    captured = capsys.readouterr()
    report_text = (calibration_dir(repo) / "report.json").read_text()
    assert SECOND not in captured.out + captured.err + report_text


def test_decision_calibrate_live_both_key_forms_fails_like_the_proxy(
    repo: Path, configured: list, capsys, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(PLURAL_ENV, SECOND)

    assert live(repo) == EXIT_FAILED

    err = capsys.readouterr().err
    assert "[CFG_001]" in err
    assert SECRET not in err and SECOND not in err
    assert configured == []


@pytest.mark.parametrize("allow", [False, True])
def test_decision_calibrate_live_plain_http_without_private_destination_fails(
    repo: Path, configured: list, capsys, provider_decl: SimpleNamespace, allow: bool
):
    provider_decl.base_url = "http://posek.internal:8000"
    provider_decl.allow_plaintext = allow

    assert live(repo) == EXIT_FAILED

    assert "[CFG_001]" in capsys.readouterr().err
    assert configured == []


def test_decision_calibrate_live_plain_http_with_opt_in_and_private_destination_runs(
    repo: Path, configured: list, provider_decl: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    provider_decl.base_url = "http://posek.internal:8000"
    provider_decl.allow_plaintext = True
    monkeypatch.setenv("AAESTRO_EGRESS_PRIVATE_DESTINATIONS", url_target(provider_decl.base_url))

    assert live(repo) == EXIT_OK

    assert configured[0][1]["allow_plaintext"] is True


def test_decision_calibrate_live_unsupported_kind_refused_with_no_http_call(
    repo: Path, configured: list, capsys, monkeypatch: pytest.MonkeyPatch
):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    def adapter_for(kind: str):
        def build(**kwargs: Any) -> JevDecisionModel:
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            return JevDecisionModel(**kwargs, client=client)

        return build

    monkeypatch.setattr(cli, "adapter_for", adapter_for)

    assert live(repo) == EXIT_FAILED

    assert "[DEC_003]" in capsys.readouterr().err
    assert calls == []
    assert not (calibration_dir(repo) / "report.json").exists()


def test_decision_calibrate_question_selects_only_those_sets(repo: Path, configured: list):
    assert live(repo, "--question", "p") == EXIT_OK

    report = json.loads((calibration_dir(repo) / "report.json").read_text())
    assert set(report["questions"]) == {"p"}


def test_decision_calibrate_unknown_question_is_usage_error(repo: Path, capsys):
    assert run(repo, "--question", "ghost") == EXIT_USAGE

    assert "unknown question: ghost" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["nan", "0", "-0.5", "1.5", "inf"])
def test_decision_calibrate_target_precision_outside_unit_interval_is_usage_error(
    repo: Path, capsys, value: str
):
    assert run(repo, "--target-precision", value) == EXIT_USAGE

    assert "--target-precision" in capsys.readouterr().err
    assert not (calibration_dir(repo) / "report.json").exists()


def test_decision_calibrate_target_precision_reaches_the_report(repo: Path):
    assert run(repo, "--target-precision", "0.95") == EXIT_OK

    report = json.loads((calibration_dir(repo) / "report.json").read_text())
    assert report["target_precision"] == 0.95


@pytest.mark.parametrize("failure", ["pre_check", "provider"])
def test_decision_calibrate_live_failure_still_closes_the_adapter(
    repo: Path, configured: list, monkeypatch: pytest.MonkeyPatch, failure: str
):
    def adapter_for(kind: str):
        def build(**kwargs: Any) -> ClosingFake:
            if failure == "pre_check":
                fake = ClosingFake({"p": 0.9})
                fake.supported_kinds = frozenset({QuestionKind.PREDICATE})  # r 에서 DEC_003
                return fake
            refused = AaestroError(ErrorCategory.DECISION, ErrorCode.DEC_001, "down")
            return ClosingFake({"p": refused})

        return build

    monkeypatch.setattr(cli, "adapter_for", adapter_for)

    assert live(repo) == EXIT_FAILED

    assert ClosingFake.closed == 1
    assert not (calibration_dir(repo) / "report.json").exists()
