"""CLI ``run-checkpoints`` · ``run-fork`` against a real Control Plane (#365).

CLI 의 동기 클라이언트가 실제 라우트를 지나는지 본다 — 노드 런타임만 대역이다.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from aaestro.cli.main import main
from aaestro.orchestrator.control import create_app
from tests.unit.cli.test_control import serving
from tests.unit.orchestrator.test_run_fork import (
    mission_with_spaces,
    scripted,
    service_of,
    three_node_mission,
)


@pytest.fixture
def forkable():
    """끝난 mission run ``src`` 를 가진 Control Plane."""
    runtime = scripted()
    runs = service_of(three_node_mission(), runtime)

    async def source() -> None:
        await runs.submit("dep-1", {"query": "q"}, run_id="src")
        await asyncio.gather(*runs.drivers.values())

    asyncio.run(source())
    with serving(create_app(runs.store, runs=runs)) as url:
        yield runs, runtime, url


def output(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def test_run_checkpoints_lists_the_fork_points(forkable, capsys):
    _runs, _runtime, url = forkable

    code = main(["--json", "run-checkpoints", "src", "--control-url", url])

    assert code == 0
    listed = output(capsys)
    assert listed["run_id"] == "src"
    assert [item["next"] for item in listed["checkpoints"]] == [
        ["writer"],
        ["researcher"],
        ["planner"],
    ]


def test_run_fork_starts_a_new_run_with_the_patch(forkable, capsys):
    runs, runtime, url = forkable
    main(["--json", "run-checkpoints", "src", "--control-url", url])
    checkpoint = output(capsys)["checkpoints"][1]["checkpoint"]
    runtime.tasks.clear()

    code = main(
        [
            "--json",
            "run-fork",
            "src",
            "--checkpoint",
            checkpoint,
            "--patch",
            '{"plan": "cli plan"}',
            "--run-id",
            "fork-cli",
            "--control-url",
            url,
        ]
    )

    assert code == 0
    forked = output(capsys)
    assert forked["run_id"] == "fork-cli"
    assert forked["forked_from"] == {"run_id": "src", "checkpoint": checkpoint}
    # 드라이버는 서버의 루프에서 돈다 — 기록이 끝날 때까지 상한 있게 기다린다
    deadline = time.monotonic() + 10
    while runs.store.get("fork-cli").status == "running" and time.monotonic() < deadline:
        time.sleep(0.01)
    researcher = next(task for task in runtime.tasks if task.node_id == "researcher")
    assert researcher.input["plan"] == "cli plan"


def test_run_fork_refusals_exit_nonzero(forkable, capsys):
    _runs, _runtime, url = forkable

    unknown = main(["run-fork", "src", "--checkpoint", "nope", "--control-url", url])
    assert unknown == 1
    printed = capsys.readouterr().out
    assert "NF_001" in printed
    # 있는 run 의 모르는 checkpoint 를 "unknown run" 으로 바꿔 보이지 않는다
    assert "unknown checkpoint" in printed
    assert "unknown run" not in printed


def test_run_fork_of_an_unknown_run_still_says_unknown_run(forkable, capsys):
    _runs, _runtime, url = forkable

    code = main(["run-fork", "ghost", "--checkpoint", "nope", "--control-url", url])

    assert code == 1
    printed = capsys.readouterr().out
    assert "NF_001" in printed
    assert "unknown run" in printed


def test_run_fork_inherit_run_memory_reaches_the_server(capsys):
    """플래그가 서버에 닿으면 원본의 run space 가 상속 행으로 남는다 (#365)."""
    runs = service_of(mission_with_spaces("scratch"), scripted())

    async def source() -> None:
        await runs.submit("dep-1", {"query": "q"}, run_id="src")
        await asyncio.gather(*runs.drivers.values())

    asyncio.run(source())
    capsys.readouterr()  # 원본 run 의 로그를 비운다
    with serving(create_app(runs.store, runs=runs)) as url:
        main(["--json", "run-checkpoints", "src", "--control-url", url])
        checkpoint = output(capsys)["checkpoints"][1]["checkpoint"]
        code = main(
            [
                "--json",
                "run-fork",
                "src",
                "--checkpoint",
                checkpoint,
                "--inherit-run-memory",
                "--run-id",
                "fork-cli",
                "--control-url",
                url,
            ]
        )

    assert code == 0
    assert output(capsys)["run_id"] == "fork-cli"
    assert [r.space_id for r in runs.store.inherited("fork-cli")] == ["run:src:scratch"]


def test_run_checkpoints_passes_the_iteration(forkable, capsys):
    """mission 에는 iteration 이 없다 — 옵션이 서버에 닿았다는 증거가 그 거절이다."""
    _runs, _runtime, url = forkable

    code = main(["run-checkpoints", "src", "--iteration", "0", "--control-url", url])

    assert code == 1
    assert "VAL_002" in capsys.readouterr().out


def test_run_fork_passes_the_iteration(forkable, capsys):
    """mission 에는 iteration 이 없다 — 옵션이 본문에 실렸다는 증거가 그 거절이다."""
    runs, _runtime, url = forkable

    code = main(["run-fork", "src", "--checkpoint", "c", "--iteration", "0", "--control-url", url])

    assert code == 1
    assert "VAL_002" in capsys.readouterr().out
    assert runs.store.get("fork-cli") is None
