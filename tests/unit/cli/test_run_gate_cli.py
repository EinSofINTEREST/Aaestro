"""CLI ``run-gate`` · ``run-decide`` · 결정 대기의 종료 코드 against a real Control Plane (#362)."""

from __future__ import annotations

import asyncio
import json

import pytest

from aaestro.cli.control import ControlClient
from aaestro.cli.main import EXIT_WAITING, main
from aaestro.orchestrator.control import create_app
from tests.unit.cli.test_control import serving
from tests.unit.orchestrator.test_approval_gate import (
    durable_saver,
    gated_mission,
    process,
    settle,
)


@pytest.fixture
def parked_run(tmp_path):
    """researcher 앞에서 결정을 기다리는 run 하나를 가진 Control Plane."""
    runs = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission())

    async def submit() -> str:
        record = await runs.submit("dep-1", {"query": "q"})
        await settle(runs)
        return record.run_id

    run_id = asyncio.run(submit())
    with serving(create_app(runs.store, runs=runs)) as url:
        yield runs, run_id, url


def output(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def test_run_gate_prints_the_waiting_gate(parked_run, capsys):
    runs, run_id, url = parked_run

    code = main(["--json", "run-gate", run_id, "--control-url", url])

    assert code == 0
    body = output(capsys)
    assert body["gate_id"] == runs.store.get(run_id).gate.gate_id
    assert body["state"]["plan"]["preview"] == '"p1"'


def test_run_decide_without_gate_reads_it_first_then_decides(parked_run, capsys, monkeypatch):
    runs, run_id, url = parked_run
    calls: list[tuple[str, str]] = []
    original = ControlClient._request

    def spy(self, method, path, **kwargs):
        calls.append((method, path))
        return original(self, method, path, **kwargs)

    monkeypatch.setattr(ControlClient, "_request", spy)
    gate_id = runs.store.get(run_id).gate.gate_id

    code = main(
        [
            "--json",
            "run-decide",
            run_id,
            "--verdict",
            "reject",
            "--by",
            "alice",
            "--control-url",
            url,
        ]
    )

    assert code == 0
    assert calls == [("GET", f"/v1/runs/{run_id}/gate"), ("POST", f"/v1/runs/{run_id}/decisions")]
    body = output(capsys)
    assert body["gate_id"] == gate_id and body["status"] == "stopped"
    assert runs.store.get(run_id).status == "stopped"


def test_run_decide_with_gate_and_patch_posts_once(parked_run, capsys, monkeypatch):
    runs, run_id, url = parked_run
    calls: list[tuple[str, str]] = []
    original = ControlClient._request

    def spy(self, method, path, **kwargs):
        calls.append((method, path))
        return original(self, method, path, **kwargs)

    monkeypatch.setattr(ControlClient, "_request", spy)
    gate_id = runs.store.get(run_id).gate.gate_id

    code = main(
        [
            "--json",
            "run-decide",
            run_id,
            "--verdict",
            "edit",
            "--gate",
            gate_id,
            "--patch",
            '{"plan": "edited"}',
            "--control-url",
            url,
        ]
    )

    assert code == 0 and calls == [("POST", f"/v1/runs/{run_id}/decisions")]
    assert output(capsys)["verdict"] == "edit"
    entries = runs.store.decisions(run_id)
    assert entries[0].decision.patched_fields == ("plan",)


def test_run_decide_on_a_decided_gate_fails(parked_run, capsys):
    runs, run_id, url = parked_run
    main(["--json", "run-decide", run_id, "--verdict", "reject", "--control-url", url])
    capsys.readouterr()

    code = main(["--json", "run-decide", run_id, "--verdict", "approve", "--control-url", url])

    assert code == 1  # 대기가 끝난 run 은 게이트 조회부터 404


def test_waiting_for_a_run_that_parks_on_a_gate_exits_with_3(tmp_path, capsys):
    runs = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission())
    with serving(create_app(runs.store, runs=runs)) as url:
        code = main(
            [
                "--json",
                "run",
                "--deployment",
                "dep-1",
                "--input",
                '{"query": "q"}',
                "--control-url",
                url,
                "--poll",
                "0.05",
            ]
        )

    assert code == EXIT_WAITING == 3
    assert output(capsys)["status"] == "waiting_human"
