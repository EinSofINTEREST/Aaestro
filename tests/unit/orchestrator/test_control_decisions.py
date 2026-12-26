"""승인 게이트의 HTTP 표면 — 결정 · 게이트 조회 · run 뷰 · drain (#362)."""

from __future__ import annotations

import json

import httpx
import pytest
import structlog
from structlog.testing import capture_logs

from aaestro.core.errors import ErrorCode
from aaestro.orchestrator import control as control_module
from aaestro.orchestrator import run as run_module
from aaestro.orchestrator.control import GATE_PREVIEW_CHARS, _gate_state, create_app
from tests.unit.orchestrator.test_approval_gate import (
    durable_saver,
    gated_mission,
    metrics,
    parked,
    parked_after,
    process,
    settle,
)
from tests.unit.orchestrator.test_service_approval import FeedRuntime
from tests.unit.orchestrator.test_service_approval import parked as parked_service
from tests.unit.orchestrator.test_service_approval import settle as settle_service
from tests.unit.orchestrator.test_service_skip_iteration import skipping_service


@pytest.fixture(autouse=True)
def fresh_loggers(monkeypatch):
    """앞선 테스트가 굳힌 모듈 로거를 바꿔 `capture_logs` 가 이 파일의 로그를 보게 한다."""
    monkeypatch.setattr(control_module, "log", structlog.get_logger("test"))


async def served(tmp_path, **kwargs):
    runs, runtime, run_id = await parked(tmp_path, **kwargs)
    app = create_app(runs.store, runs=runs)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cp")
    return client, runs, runtime, run_id


def decision(gate_id: str, **overrides):
    return {"gate_id": gate_id, "verdict": "approve", "by": "alice", **overrides}


# --- 게이트 조회 ----------------------------------------------------------------------


async def test_gate_shows_the_waiting_gate_with_a_preview(tmp_path):
    client, runs, _runtime, run_id = await served(tmp_path)
    async with client:
        response = await client.get(f"/v1/runs/{run_id}/gate")

    assert response.status_code == 200
    body = response.json()
    gate = runs.store.get(run_id).gate
    assert body["gate_id"] == gate.gate_id and body["node_id"] == "researcher"
    assert body["kind"] == "before" and body["run_id"] == run_id
    assert body["state"]["plan"] == {
        "preview": '"p1"',
        "truncated": False,
        "tokens": gate.summary["plan"],
    }
    assert not any(key.startswith("_") for key in body["state"])


async def test_an_after_gate_previews_the_held_output(tmp_path):
    runs, _runtime, run_id = await parked_after(tmp_path)
    app = create_app(runs.store, runs=runs)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        body = (await client.get(f"/v1/runs/{run_id}/gate")).json()

    assert body["kind"] == "after" and body["node_id"] == "planner"
    # 승인하면 병합될 출력을 보인다 — 보류 채널 자체는 싣지 않는다
    assert body["state"]["plan"]["preview"] == '"p1"'
    assert not any(key.startswith("_") for key in body["state"])


async def test_gate_preview_is_cut_and_marked_truncated(tmp_path):
    runs = process(str(tmp_path / "runs.db"), durable_saver(), gated_mission())
    record = await runs.submit("dep-1", {"query": "x" * 5000})
    await settle(runs)
    app = create_app(runs.store, runs=runs)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        body = (await client.get(f"/v1/runs/{record.run_id}/gate")).json()

    query = body["state"]["query"]
    assert len(query["preview"]) == GATE_PREVIEW_CHARS and query["truncated"] is True


def test_preview_marks_unserializable_values_and_skips_reserved_channels():
    shown = _gate_state({"bad": object(), "_hidden": 1}, {})

    assert shown == {"bad": {"preview": "<unserializable>", "truncated": False, "tokens": 0}}


async def test_gate_of_a_run_that_is_not_waiting_is_404(tmp_path):
    client, runs, _runtime, run_id = await served(tmp_path)
    async with client:
        gate_id = runs.store.get(run_id).gate.gate_id
        await client.post(f"/v1/runs/{run_id}/decisions", json=decision(gate_id, verdict="reject"))
        after = await client.get(f"/v1/runs/{run_id}/gate")
        unknown = await client.get("/v1/runs/run-nope/gate")

    assert after.status_code == 404 and unknown.status_code == 404
    assert after.json()["error"]["code"] == ErrorCode.NF_001


async def test_gate_values_never_reach_the_logs(tmp_path):
    client, _runs, _runtime, run_id = await served(tmp_path)
    with capture_logs() as logs:
        async with client:
            await client.get(f"/v1/runs/{run_id}/gate")

    assert "p1" not in json.dumps(logs, default=str)


# --- 결정 -----------------------------------------------------------------------------


async def test_approve_is_202_and_the_run_continues(tmp_path):
    client, runs, runtime, run_id = await served(tmp_path)
    async with client:
        gate_id = runs.store.get(run_id).gate.gate_id
        response = await client.post(f"/v1/runs/{run_id}/decisions", json=decision(gate_id))
        await settle(runs)

    assert response.status_code == 202
    body = response.json()
    assert body["run_id"] == run_id and body["gate_id"] == gate_id
    assert body["verdict"] == "approve" and body["status"] == "running"
    assert isinstance(body["decided_at"], float)
    assert runtime.nodes() == ["planner", "researcher"]


async def test_reject_reports_stopped(tmp_path):
    client, runs, _runtime, run_id = await served(tmp_path)
    async with client:
        gate_id = runs.store.get(run_id).gate.gate_id
        response = await client.post(
            f"/v1/runs/{run_id}/decisions", json=decision(gate_id, verdict="reject")
        )

    assert response.status_code == 202 and response.json()["status"] == "stopped"
    assert runs.store.get(run_id).status == "stopped"


@pytest.mark.parametrize(
    ("on_reject", "verdict", "status"),
    [
        ("skip_iteration", "reject", "running"),  # 회차만 건너뛰고 run 은 이어진다 (#998)
        ("stop", "reject", "stopped"),
        ("skip_iteration", "approve", "running"),
    ],
)
async def test_a_service_decision_reports_whether_the_run_goes_on(
    tmp_path, monkeypatch, on_reject, verdict, status
):
    async def no_wait(_delay: float) -> None:
        return None

    # 결정이 이어 가는 구동은 sleep 을 주입받지 않는다 — 건너뛴 뒤 backoff 를 실제로 기다리지 않게
    monkeypatch.setattr(run_module, "_no_sleep", no_wait)
    runs, run_id = await parked_service(
        tmp_path, FeedRuntime(), metrics(), topology=skipping_service(on_reject=on_reject)
    )
    app = create_app(runs.store, runs=runs)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        gate_id = runs.store.get(run_id).gate.gate_id
        response = await client.post(
            f"/v1/runs/{run_id}/decisions", json=decision(gate_id, verdict=verdict)
        )
        await settle_service(runs)

    assert response.status_code == 202
    assert response.json()["verdict"] == verdict and response.json()["status"] == status


async def test_unknown_run_is_404(tmp_path):
    client, _runs, _runtime, _run_id = await served(tmp_path)
    async with client:
        response = await client.post("/v1/runs/run-nope/decisions", json=decision("g-1"))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == ErrorCode.NF_001


async def test_a_decided_gate_and_a_wrong_gate_are_409(tmp_path):
    client, runs, _runtime, run_id = await served(tmp_path)
    async with client:
        gate_id = runs.store.get(run_id).gate.gate_id
        wrong = await client.post(f"/v1/runs/{run_id}/decisions", json=decision("g-other"))
        await client.post(f"/v1/runs/{run_id}/decisions", json=decision(gate_id, verdict="reject"))
        again = await client.post(f"/v1/runs/{run_id}/decisions", json=decision(gate_id))

    assert wrong.status_code == 409 and again.status_code == 409
    assert again.json()["error"]["code"] == ErrorCode.GRAPH_006


async def test_a_bad_by_is_400_and_the_value_is_not_echoed(tmp_path):
    client, runs, _runtime, run_id = await served(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id
    with capture_logs() as logs:
        async with client:
            response = await client.post(
                f"/v1/runs/{run_id}/decisions", json=decision(gate_id, by="eve\nforged line")
            )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002
    assert "forged" not in response.text and "forged" not in json.dumps(logs, default=str)
    assert runs.store.get(run_id).status == "waiting_human"


async def test_a_refused_decision_does_not_log_an_unverified_path_run_id(tmp_path):
    client, _runs, _runtime, _run_id = await served(tmp_path)
    with capture_logs() as logs:
        async with client:
            response = await client.post(
                "/v1/runs/PATHRUNMARK/decisions", json=decision("g-1", by="eve\nforged")
            )

    assert response.status_code == 400
    assert "PATHRUNMARK" not in json.dumps(logs, default=str)


async def test_an_unknown_key_and_a_bad_reason_are_400(tmp_path):
    client, runs, _runtime, run_id = await served(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id
    async with client:
        unknown = await client.post(
            f"/v1/runs/{run_id}/decisions", json=decision(gate_id, gate="typo")
        )
        multiline = await client.post(
            f"/v1/runs/{run_id}/decisions", json=decision(gate_id, reason="a\nb")
        )

    assert unknown.status_code == 400 and multiline.status_code == 400


async def test_a_bad_edit_patch_is_400_and_nothing_is_recorded(tmp_path):
    client, runs, _runtime, run_id = await served(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id
    async with client:
        empty_edit = await client.post(
            f"/v1/runs/{run_id}/decisions", json=decision(gate_id, verdict="edit")
        )
        patch_on_approve = await client.post(
            f"/v1/runs/{run_id}/decisions", json=decision(gate_id, state_patch={"plan": "x"})
        )

    assert empty_edit.status_code == 400 and patch_on_approve.status_code == 400
    assert runs.store.decisions(run_id) == ()


async def test_state_patch_and_reason_are_not_in_the_response_or_logs(tmp_path):
    client, runs, _runtime, run_id = await served(tmp_path)
    gate_id = runs.store.get(run_id).gate.gate_id
    with capture_logs() as logs:
        async with client:
            response = await client.post(
                f"/v1/runs/{run_id}/decisions",
                json=decision(
                    gate_id, verdict="edit", state_patch={"plan": "SECRETPATCH"}, reason="SECRETWHY"
                ),
            )
            await settle(runs)

    assert response.status_code == 202
    text = response.text + json.dumps(logs, default=str)
    assert "SECRETPATCH" not in text and "SECRETWHY" not in text


# --- run 뷰 · drain -------------------------------------------------------------------


async def test_pending_is_in_the_run_view_only_while_waiting(tmp_path):
    client, runs, _runtime, run_id = await served(tmp_path)
    async with client:
        waiting = (await client.get(f"/v1/runs/{run_id}")).json()
        gate_id = runs.store.get(run_id).gate.gate_id
        await client.post(f"/v1/runs/{run_id}/decisions", json=decision(gate_id, verdict="reject"))
        after = (await client.get(f"/v1/runs/{run_id}")).json()

    assert waiting["status"] == "waiting_human" and waiting["pending"]["node_id"] == "researcher"
    assert after["pending"] is None


async def test_drain_of_a_waiting_run_stops_it_and_records_drained(tmp_path):
    client, runs, runtime, run_id = await served(tmp_path)
    async with client:
        response = await client.post(f"/v1/runs/{run_id}/drain")

    assert response.status_code == 200
    assert response.json()["status"] == "stopped" and response.json()["pending"] is None
    assert [e.decision.verdict for e in runs.store.decisions(run_id)] == ["drained"]
    assert runtime.nodes() == ["planner"]
