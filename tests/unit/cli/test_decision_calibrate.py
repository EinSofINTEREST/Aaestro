"""``aaestro decision calibrate`` — fake by default, the configured adapter only with --live.

실 provider 는 부르지 않는다 — ``--live`` 경로는 어댑터 대역으로 배선만 본다.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aaestro.cli import main as cli
from aaestro.cli.main import EXIT_FAILED, EXIT_OK, EXIT_USAGE, main
from aaestro.decision.providers.fake import FakeDecisionModel
from tests.fixtures.calibration import REF, calibration_dir, make_decisionset

SECRET = "calibration-secret-0123456789"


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
def configured(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """One configured decision provider and an adapter stand-in that records its arguments."""
    built: list[tuple[str, dict[str, Any]]] = []
    providers = {
        "posek": SimpleNamespace(
            kind="posek-kind", base_url="https://posek.example", allow_plaintext=False
        )
    }
    config = SimpleNamespace(decision=SimpleNamespace(timeout_s=3.0, providers=providers))
    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: config)

    def adapter_for(kind: str):
        def build(**kwargs: Any) -> FakeDecisionModel:
            built.append((kind, kwargs))
            return FakeDecisionModel({"p": 0.9, "r": [0.1, 0.1, 0.8], "c": [0.9, 0.1]})

        return build

    monkeypatch.setattr(cli, "adapter_for", adapter_for)
    monkeypatch.setenv("AAESTRO_EGRESS_DECISION_KEY_POSEK", SECRET)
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
