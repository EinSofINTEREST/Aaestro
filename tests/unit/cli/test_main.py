"""Smoke tests for the aaestro CLI.

실제 컨테이너 없이 명령 표면을 검증한다 — 이 계층의 계약은 인자 해석과
종료 코드지 오케스트레이션이 아니다.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from aaestro.cli.main import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_USAGE,
    build_parser,
    main,
    validate_root,
)
from aaestro.core.topology import GraphTopology
from tests.fixtures.keys import BY_NAME

REPO_ROOT = Path(__file__).resolve().parents[3]
SOLO = "01mahr4507w8c21pwdv9b11jc4"  # 에이전트 키 — 프롬프트셋 · 노드 · 템플릿 이름은 solo 그대로
SOLO_GRAPH = "01mahr4507th62d0v2zbqxy5tt"
SOLO_SERVICE = "01mahr45073zjtfyb056xffqcd"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """유효한 최소 저장소 — 배포 검증을 통과하는 구성."""
    (tmp_path / "agents" / SOLO).mkdir(parents=True)
    (tmp_path / "groups").mkdir()
    (tmp_path / "graphs").mkdir()
    # 빈 디렉토리는 게시된 모듈이 아니다 — 문서까지 있어야 ref 가 해석된다 (#240 리뷰)
    solo = tmp_path / "modules" / "promptsets" / "solo" / "0.1.0"
    solo.mkdir(parents=True)
    (solo / "promptset.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "aaestro/v1",
                "kind": "Promptset",
                "metadata": {"name": "solo", "version": "0.1.0"},
                # 노드 id 와 같은 이름의 템플릿이 있어야 agentd 가 고를 수 있다
                # (04 호환성 규칙 3) — `default` 만 두면 run 에서 MOD_004 로 죽는다
                "spec": {
                    "engine": "jinja2",
                    "templates": {
                        "default": {"file": "t.j2"},
                        "solo": {"file": "t.j2"},
                        "system": {"file": "t.j2"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    (solo / "t.j2").write_text("ok\n", encoding="utf-8")
    (tmp_path / "agents" / SOLO / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "aaestro/v1",
                "kind": "Agent",
                "metadata": {"name": SOLO, "version": "0.1.0"},
                "spec": {
                    "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
                    "promptset": {"ref": "promptsets/solo@0.1.0"},
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "groups" / "global.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "aaestro/v1",
                "kind": "Group",
                "metadata": {"name": "global", "version": "0.1.0"},
                "spec": {"secrets": ["ANTHROPIC_API_KEY"]},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "graphs" / f"{SOLO_GRAPH}.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "aaestro/v1",
                "kind": "Graph",
                "metadata": {"name": SOLO_GRAPH, "version": "1.0.0"},
                "spec": {
                    "mode": "mission",
                    "goal": "단일 노드 실행",
                    "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
                    "nodes": [{"id": "solo", "agent": f"agents/{SOLO}@0.1.0"}],
                    "edges": [
                        {"from": "START", "to": "solo"},
                        {"from": "solo", "to": "END"},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def run_cli(argv: list[str]) -> int:
    return main(argv)


# --- 파서 ---------------------------------------------------------------------


def test_parser_requires_a_subcommand(capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args([])


@pytest.mark.parametrize("command", ["deploy", "validate", "status", "config", "check"])
def test_every_command_is_registered(command):
    assert command in build_parser().format_help()


def test_port_range_is_parsed():
    args = build_parser().parse_args(["validate", "--a2a-port-range", "9100-9199"])

    assert args.a2a_port_range == (9100, 9199)


# --- status -------------------------------------------------------------------


def test_status_lists_declared_artifacts(workspace, capsys):
    assert run_cli(["--root", str(workspace), "status"]) == EXIT_OK

    output = capsys.readouterr().out
    assert SOLO in output
    assert SOLO_GRAPH in output


def test_status_emits_json(workspace, capsys):
    import json

    run_cli(["--root", str(workspace), "--json", "status"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["agents"] == [SOLO]


def test_status_display_name_shown_in_name_order_with_name_fallback(workspace, capsys):
    import json

    manifest = workspace / "agents" / SOLO / "manifest.yaml"
    doc = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    doc["metadata"]["display_name"] = "솔로 에이전트"
    manifest.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")

    run_cli(["--root", str(workspace), "--json", "status"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["agents"] == [SOLO]
    assert payload["agent_display_names"] == ["솔로 에이전트"]
    assert "graph_display_names" not in payload


# --- validate / deploy --------------------------------------------------------


def test_validate_passes_on_a_valid_workspace(workspace, capsys):
    assert run_cli(["--root", str(workspace), "validate"]) == EXIT_OK
    assert "status: ok" in capsys.readouterr().out


def test_validate_fails_on_a_dangling_ref(workspace, capsys):
    """게시되지 않은 모듈을 참조하면 배포 전에 막혀야 한다."""
    manifest = workspace / "agents" / SOLO / "manifest.yaml"
    document = yaml.safe_load(manifest.read_text())
    document["spec"]["promptset"]["ref"] = "promptsets/absent@9.9.9"
    manifest.write_text(yaml.safe_dump(document), encoding="utf-8")

    assert run_cli(["--root", str(workspace), "validate"]) == EXIT_FAILED
    assert "module_refs" in capsys.readouterr().out


def test_deploy_validates_a_single_graph(workspace, capsys):
    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")

    assert run_cli(["--root", str(workspace), "deploy", graph]) == EXIT_OK


def test_deploy_reports_failures_without_starting_anything(workspace, capsys):
    """검증 실패 시 아무것도 기동하지 않는다 — 이 명령의 요점이다."""
    manifest = workspace / "agents" / SOLO / "manifest.yaml"
    document = yaml.safe_load(manifest.read_text())
    document["metadata"]["group"] = "absent"
    manifest.write_text(yaml.safe_dump(document), encoding="utf-8")
    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")

    assert run_cli(["--root", str(workspace), "deploy", graph]) == EXIT_FAILED
    assert "groups" in capsys.readouterr().out


def with_model_layers(workspace: Path) -> str:
    """manifest 에 fallback, 그래프 노드에 override — 해석 결과에 두 계층이 다 보이게."""
    manifest = workspace / "agents" / SOLO / "manifest.yaml"
    document = yaml.safe_load(manifest.read_text())
    document["spec"]["model"]["fallbacks"] = [
        {"provider": "anthropic", "name": "claude-haiku-4-5", "on": ["rate_limit"]}
    ]
    manifest.write_text(yaml.safe_dump(document), encoding="utf-8")
    graph = workspace / "graphs" / f"{SOLO_GRAPH}.yaml"
    document = yaml.safe_load(graph.read_text())
    document["spec"]["nodes"][0]["model"] = {"name": "claude-opus-5"}
    graph.write_text(yaml.safe_dump(document), encoding="utf-8")
    return str(graph)


def test_validate_shows_each_node_model_from_the_manifest(workspace, capsys):
    assert run_cli(["--root", str(workspace), "validate"]) == EXIT_OK

    out = capsys.readouterr().out
    assert f"models:\n  - {SOLO_GRAPH}/solo: anthropic/claude-sonnet-5 (manifest)" in out


def test_deploy_shows_the_layered_model_and_its_fallbacks(workspace, capsys):
    graph = with_model_layers(workspace)

    assert run_cli(["--root", str(workspace), "deploy", graph]) == EXIT_OK

    out = capsys.readouterr().out
    layered = "anthropic/claude-opus-5 → anthropic/claude-haiku-4-5 (node override)"
    assert f"  - {SOLO_GRAPH}/solo: {layered}" in out


def test_validate_json_lists_models_as_structured_entries(workspace, capsys):
    import json

    with_model_layers(workspace)

    assert run_cli(["--root", str(workspace), "--json", "validate"]) == EXIT_OK

    assert json.loads(capsys.readouterr().out)["models"] == [
        {
            "graph": SOLO_GRAPH,
            "node_id": "solo",
            "agent": f"agents/{SOLO}@0.1.0",
            "provider": "anthropic",
            "name": "claude-opus-5",
            "fallbacks": [
                {"provider": "anthropic", "name": "claude-haiku-4-5", "on": ["rate_limit"]}
            ],
            "source": "node",
        }
    ]


def test_a_node_whose_manifest_is_missing_is_left_to_the_findings(workspace, capsys):
    (workspace / "agents" / SOLO / "manifest.yaml").unlink()

    assert run_cli(["--root", str(workspace), "validate"]) == EXIT_FAILED

    out = capsys.readouterr().out
    assert f"{SOLO_GRAPH}/solo:" not in out


def test_run_without_a_run_id_prints_a_ulid(workspace, capsys):
    from aaestro.core.agent import TaskResult
    from aaestro.core.identifiers import is_ulid

    graph = with_model_layers(workspace)

    async def invoke(self, node, task):
        return TaskResult.completed(task, output={})

    with pytest.MonkeyPatch.context() as patch:
        from aaestro.runtime.nodes import ControlNodeRuntime

        patch.setattr(ControlNodeRuntime, "invoke", invoke)
        run_cli(["--root", str(workspace), "run", graph, "--input", '{"query": "q"}'])

    first_line = capsys.readouterr().out.splitlines()[0]
    assert is_ulid(first_line.removeprefix("run_id: "))


def test_run_hands_each_node_task_its_resolved_model(workspace, monkeypatch):
    from aaestro.core.agent import TaskResult
    from aaestro.runtime.nodes import ControlNodeRuntime

    graph = with_model_layers(workspace)
    seen = []

    async def invoke(self, node, task):
        seen.append(task.config.model)
        return TaskResult.completed(task, output={})

    monkeypatch.setattr(ControlNodeRuntime, "invoke", invoke)

    run_cli(["--root", str(workspace), "run", graph, "--input", '{"query": "q"}'])

    assert [m.name for m in seen] == ["claude-opus-5"]
    assert [f.name for f in seen[0].fallbacks] == ["claude-haiku-4-5"]


def test_run_hands_the_configured_decision_budget_to_the_submitter(workspace, monkeypatch):
    from aaestro.orchestrator import submit

    seen = []
    real = submit.RunSubmitter

    def spy(**kwargs):
        seen.append(kwargs["decision_timeout_s"])
        return real(**kwargs)

    monkeypatch.setattr(submit, "RunSubmitter", spy)
    monkeypatch.setattr("aaestro.cli.main.decision_timeout_for", lambda args: 7.0)

    run_cli(["--root", str(workspace), "run", with_model_layers(workspace), "--input", "{}"])

    assert seen == [7.0]


# --- config -------------------------------------------------------------------


def test_config_prints_the_resolved_settings(capsys):
    assert run_cli(["config", "dev", "--config-dir", str(REPO_ROOT / "configs")]) == EXIT_OK

    import json

    payload = json.loads(capsys.readouterr().out)
    assert payload["orchestrator"]["checkpointer"] == "memory"


def test_unknown_environment_reports_a_structured_error(tmp_path, capsys):
    """스택 트레이스를 그대로 뱉으면 운영자가 원인을 찾기 어렵다."""
    assert run_cli(["config", "absent", "--config-dir", str(tmp_path)]) == EXIT_FAILED
    assert "CFG_001" in capsys.readouterr().err


# --- check --------------------------------------------------------------------


def test_check_reports_no_discrepancies(tmp_path, capsys):
    state = tmp_path / "state.yaml"
    state.write_text(yaml.safe_dump({"runs": ["r1"], "checkpoints": ["r1"]}), encoding="utf-8")

    assert run_cli(["check", str(state)]) == EXIT_OK


def test_check_reports_orphans(tmp_path, capsys):
    state = tmp_path / "state.yaml"
    state.write_text(
        yaml.safe_dump({"runs": ["r1"], "checkpoints": [], "running": ["ghost"]}),
        encoding="utf-8",
    )

    assert run_cli(["check", str(state)]) == EXIT_FAILED

    output = capsys.readouterr().out
    assert "run_without_checkpoint" in output
    assert "ghost_container" in output


def test_check_reports_refs_and_agents_from_a_valid_document(tmp_path, capsys):
    state = tmp_path / "state.yaml"
    state.write_text(
        yaml.safe_dump(
            {
                "deployed_refs": {"g": ["skillsets/a@1.0.0", "skillsets/b@1.0.0"]},
                "resolvable_refs": ["skillsets/a@1.0.0"],
                "running": ["ghost"],
                "known_agents": ["lost"],
            }
        ),
        encoding="utf-8",
    )

    assert run_cli(["check", str(state)]) == EXIT_FAILED

    output = capsys.readouterr().out
    assert "dangling_module_ref: skillsets/b@1.0.0" in output
    assert "skillsets/a@1.0.0" not in output
    assert "ghost_container: ghost" in output
    assert "missing_container: lost" in output


def test_check_rejects_a_non_mapping_state(tmp_path, capsys):
    state = tmp_path / "state.yaml"
    state.write_text("- a\n- b\n", encoding="utf-8")

    assert run_cli(["check", str(state)]) == EXIT_FAILED
    assert "CFG_001" in capsys.readouterr().err


def test_check_rejects_an_unknown_key_by_name_without_its_value(tmp_path, capsys):
    state = tmp_path / "state.yaml"
    state.write_text("run: [secret-value]\ncheckpoints: []\n", encoding="utf-8")

    assert run_cli(["check", str(state)]) == EXIT_FAILED

    err = capsys.readouterr().err
    assert "CFG_001" in err
    assert "run" in err
    assert "secret-value" not in err


@pytest.mark.parametrize(
    "document",
    [
        {"runs": "r1"},
        {"deployed_refs": ["a"]},
        {"deployed_refs": {"g": "ref"}},
        {"running": [{"a": 1}]},
    ],
)
def test_check_rejects_a_wrong_shaped_value(tmp_path, capsys, document):
    state = tmp_path / "state.yaml"
    state.write_text(yaml.safe_dump(document), encoding="utf-8")

    assert run_cli(["check", str(state)]) == EXIT_FAILED
    assert "CFG_001" in capsys.readouterr().err


def test_check_rejects_an_empty_document(tmp_path, capsys):
    state = tmp_path / "state.yaml"
    state.write_text("", encoding="utf-8")

    assert run_cli(["check", str(state)]) == EXIT_FAILED


# --- 실제 저장소 ---------------------------------------------------------------


def test_repository_validates_end_to_end(capsys):
    """저장소 전체가 10항목을 통과해야 한다 — CLI 가 만든 예제만 통과하면
    아무것도 증명하지 못한다."""
    assert run_cli(["--root", str(REPO_ROOT), "validate"]) == EXIT_OK


# --- --providers ----------------------------------------------------------------


@pytest.fixture
def with_openai_fallback(workspace: Path) -> Path:
    """프록시 upstream 이 아닐 수 있는 provider 로 넘어가는 fallback 을 가진 저장소."""
    manifest = workspace / "agents" / SOLO / "manifest.yaml"
    document = yaml.safe_load(manifest.read_text())
    document["spec"]["model"]["fallbacks"] = [
        {"provider": "openai-compat", "name": "gpt-5", "on": ["server_error"]}
    ]
    manifest.write_text(yaml.safe_dump(document), encoding="utf-8")
    return workspace


@pytest.mark.parametrize("command", ["validate", "deploy"])
def test_providers_rejects_a_fallback_the_proxy_does_not_terminate(
    with_openai_fallback, capsys, command
):
    extra = (
        []
        if command == "validate"
        else [str(with_openai_fallback / "graphs" / f"{SOLO_GRAPH}.yaml")]
    )
    argv = ["--root", str(with_openai_fallback), command, *extra]

    assert run_cli([*argv, "--providers", "anthropic"]) == EXIT_FAILED
    assert "not an egress proxy upstream" in capsys.readouterr().out
    assert run_cli([*argv, "--providers", "anthropic,openai-compat"]) == EXIT_OK
    # 플래그가 없으면 프록시도 없다 — upstream 판정을 하지 않는다
    assert run_cli(argv) == EXIT_OK


def test_run_applies_the_same_providers_check(with_openai_fallback, capsys):
    graph = str(with_openai_fallback / "graphs" / f"{SOLO_GRAPH}.yaml")

    code = run_cli(["--root", str(with_openai_fallback), "run", graph, "--providers", "anthropic"])

    assert code == EXIT_FAILED
    assert "not an egress proxy upstream" in capsys.readouterr().out


def test_an_empty_providers_list_is_a_usage_error():
    with pytest.raises(SystemExit) as exc_info:
        build_parser().parse_args(["validate", "--providers", " , "])

    assert exc_info.value.code == EXIT_USAGE


# --- run ----------------------------------------------------------------------


def test_run_is_registered():
    assert "run" in build_parser().format_help()


def test_run_rejects_an_invalid_deployment(workspace, capsys):
    """검증에 실패한 그래프를 굴리면 노드 실행 중에야 실패한다."""
    manifest = workspace / "agents" / SOLO / "manifest.yaml"
    document = yaml.safe_load(manifest.read_text())
    document["spec"]["promptset"]["ref"] = "promptsets/absent@9.9.9"
    manifest.write_text(yaml.safe_dump(document), encoding="utf-8")
    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")

    assert run_cli(["--root", str(workspace), "run", graph]) == EXIT_FAILED

    output = capsys.readouterr().out
    assert "rejected" in output
    assert "module_refs" in output


def test_run_without_initial_state_is_rejected_before_the_node(workspace, capsys):
    """필수 state 가 없으면 노드 실행 전에 막힌다 — 어느 필드인지도 알려준다."""
    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")

    assert run_cli(["--root", str(workspace), "run", graph]) == EXIT_FAILED

    assert "query" in capsys.readouterr().err


def test_run_without_agent_addresses_fails_at_the_node(workspace, capsys):
    """state 가 유효하면 제출까지 가고, 에이전트가 없어 노드에서 실패한다."""
    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")

    exit_code = run_cli(["--root", str(workspace), "run", graph, "--input", '{"query": "q"}'])

    assert exit_code == EXIT_FAILED
    assert "failed" in capsys.readouterr().out


@pytest.mark.parametrize("service", [False, True])
def test_run_opens_and_closes_the_checkpointer_inside_the_event_loop(
    workspace, monkeypatch, service
):
    """여는 쪽이 닫는다 — 커넥션은 연 루프에 묶이므로 ``asyncio.run`` 안에서 열고 닫는다.

    상주 실행(service)에서는 프로세스 종료에 기댈 수 없다.
    """
    import asyncio
    import contextlib

    import aaestro.cli.main as cli_main

    real = cli_main.checkpointer_for
    events: list[str] = []

    def recording(args):
        @contextlib.asynccontextmanager
        async def opened():
            asyncio.get_running_loop()  # 루프 밖에서 열면 여기서 RuntimeError
            events.append("open")
            try:
                async with real(args) as saver:
                    yield saver
            finally:
                events.append("close")

        return opened()

    monkeypatch.setattr(cli_main, "checkpointer_for", recording)
    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")
    argv = ["--root", str(workspace), "run", graph, "--input", '{"query": "q"}']
    if service:
        argv += ["--service", "--iterations", "1"]

    # 노드는 에이전트 주소가 없어 (service 는 그래프 모드가 맞지 않아) 실패하지만,
    # 정리는 그와 무관하게 일어나야 한다
    run_cli(argv)

    assert events == ["open", "close"], "checkpointer 를 연 곳이 닫지 않으면 커넥션이 샌다"


@pytest.mark.parametrize("run_id", ["run\nx", "", "a" * 129, " run-1"])
def test_run_refuses_a_malformed_run_id_as_a_usage_error_without_the_value(run_id, capsys):
    with pytest.raises(SystemExit) as exc_info:
        build_parser().parse_args(["run", "g.yaml", "--run-id", run_id])

    assert exc_info.value.code == EXIT_USAGE
    if run_id.strip():
        assert run_id not in capsys.readouterr().err


def test_run_refuses_a_direct_run_id_as_a_usage_error():
    """`direct-` 는 runtime 이 direct 태스크에 발급하는 접두사다 — 제출과 같다 (#763)."""
    with pytest.raises(SystemExit) as exc_info:
        build_parser().parse_args(["run", "g.yaml", "--run-id", "direct-abc"])

    assert exc_info.value.code == EXIT_USAGE
    assert build_parser().parse_args(["run", "g.yaml", "--run-id", "run-1"]).run_id == "run-1"


@pytest.mark.parametrize("raw", ["{bad SECRET", "[1]", '{"a": NaN}', '{"a": "\\ud800"}'])
def test_run_refuses_a_broken_input_as_a_usage_error_without_the_value(raw, capsys):
    with pytest.raises(SystemExit) as exc_info:
        build_parser().parse_args(["run", "g.yaml", "--input", raw])

    assert exc_info.value.code == EXIT_USAGE
    assert "SECRET" not in capsys.readouterr().err


def test_run_parses_agent_addresses():
    args = build_parser().parse_args(
        ["run", "g.yaml", "--agent", "planner=http://a:8080", "--agent", "writer=http://b:8080"]
    )

    assert args.agent == ["planner=http://a:8080", "writer=http://b:8080"]


def test_run_and_validate_agree_on_the_same_repository(workspace):
    """세 명령이 같은 입력에 다른 판정을 내리면 한 명령만 통과하는 상태가 생긴다."""
    topology = GraphTopology.model_validate(
        yaml.safe_load((workspace / "graphs" / f"{SOLO_GRAPH}.yaml").read_text())
    )

    assert validate_root(workspace, [topology]).ok


def test_global_list_keys_resolve_without_a_secret_source():
    """원천 없는 CLI 검증은 global.yaml 목록의 키를 해석된 것으로 본다 — 저장소 그래프 통과."""
    topologies = [
        GraphTopology.model_validate(
            yaml.safe_load((REPO_ROOT / "graphs" / f"{BY_NAME[name]}.yaml").read_text())
        )
        for name in ("research-pipeline",)
    ]

    assert validate_root(REPO_ROOT, topologies).ok


# --- stdout / stderr 분리 -------------------------------------------------------


def test_json_output_is_parseable(workspace, capsys):
    """로그가 stdout 에 섞이면 스크립트가 --json 을 파싱할 수 없다."""
    import json

    run_cli(["--root", str(workspace), "--json", "validate"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)  # 섞여 있으면 여기서 터진다
    assert payload["status"] == "ok"


def test_logs_do_not_pollute_stdout(workspace, capsys):
    """검증 실패 로그가 나가는 경로에서도 stdout 은 순수해야 한다."""
    import json

    manifest = workspace / "agents" / SOLO / "manifest.yaml"
    document = yaml.safe_load(manifest.read_text())
    document["spec"]["promptset"]["ref"] = "promptsets/absent@9.9.9"
    manifest.write_text(yaml.safe_dump(document), encoding="utf-8")

    run_cli(["--root", str(workspace), "--json", "validate"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "failed"


def test_package_entry_point_runs_without_warnings():
    """`python -m aaestro.cli` 가 runpy 이중 import 경고를 내지 않아야 한다.

    CLI 가 설치되지 않은 환경(smoke.sh fallback)에서 그 경고가 그대로 노출된다.
    """
    import sys

    from tests.fixtures.subprocesses import assert_returncode, run_process

    result = run_process(
        [sys.executable, "-W", "error::RuntimeWarning", "-m", "aaestro.cli", "status"],
        cwd=REPO_ROOT,
        # timeout 이 없으면 status 의 회귀나 I/O 대기가 테스트 실행 전체를 멈춘다
        timeout=60,
    )

    # -W error::RuntimeWarning 이 경고를 예외로 승격하므로 종료 코드가 곧 판정이다.
    # 문자열 매칭을 더하면 새로운 경고 종류를 놓치는 검사로 되돌아간다
    assert_returncode(result, 0)


# --- CLI 가 Control API 토큰을 싣는가 -------------------------------------------


def clients_for(
    argv: list[str], monkeypatch, env: str | None = None, per_agent: dict[str, str] | None = None
):
    """`aaestro run` 인자로 만들어지는 Control API 클라이언트."""
    from aaestro.cli.main import _control_clients
    from aaestro.core.agent import AGENT_TOKEN_ENV

    # 에이전트별 변수 (AAESTRO_AGENT_TOKEN_<NAME>) 까지 비운다 — export 한 셸에서도 결정적
    for key in [k for k in os.environ if k.startswith(AGENT_TOKEN_ENV)]:
        monkeypatch.delenv(key)
    if env is None:
        monkeypatch.delenv(AGENT_TOKEN_ENV, raising=False)
    else:
        monkeypatch.setenv(AGENT_TOKEN_ENV, env)
    for key, value in (per_agent or {}).items():
        monkeypatch.setenv(key, value)
    return _control_clients(build_parser().parse_args(argv))


def test_run_carries_the_agent_token(monkeypatch):
    """토큰을 빠뜨리면 인증이 켜진 스택에서 모든 노드 호출이 401 이 된다."""
    clients = clients_for(
        ["run", "g.yaml", "--agent", "planner=http://a:8080", "--agent-token", "TOK"],
        monkeypatch,
    )

    assert clients["planner"]._token == "TOK"


def test_agent_token_falls_back_to_the_environment(monkeypatch):
    """compose 가 주입하는 것과 같은 키를 본다."""
    clients = clients_for(
        ["run", "g.yaml", "--agent", "planner=http://a:8080"], monkeypatch, env="FROM-ENV"
    )

    assert clients["planner"]._token == "FROM-ENV"


def test_explicit_token_wins_over_the_environment(monkeypatch):
    clients = clients_for(
        ["run", "g.yaml", "--agent", "planner=http://a:8080", "--agent-token", "EXPLICIT"],
        monkeypatch,
        env="FROM-ENV",
    )

    assert clients["planner"]._token == "EXPLICIT"


def test_empty_environment_token_is_treated_as_unset(monkeypatch):
    """compose 의 ${VAR:-default} 와 같은 규칙 — 빈 값은 미설정이다."""
    clients = clients_for(
        ["run", "g.yaml", "--agent", "planner=http://a:8080"], monkeypatch, env=""
    )

    assert clients["planner"]._token is None


def test_every_agent_shares_the_run_token(monkeypatch):
    clients = clients_for(
        [
            "run",
            "g.yaml",
            "--agent",
            "planner=http://a:8080",
            "--agent",
            "writer=http://b:8080",
            "--agent-token",
            "SHARED",
        ],
        monkeypatch,
    )

    assert {c._token for c in clients.values()} == {"SHARED"}


# --- 깨진 선언은 검증에서 빠진 것이지 통과한 것이 아니다 (#247 리뷰) ------------------


def test_validate_fails_when_an_unreferenced_agent_is_broken(workspace):
    """참조되지 않는 깨진 에이전트가 있어도 validate 가 통과하면 저장소는 불완전한 채 배포된다."""
    (workspace / "agents" / "broken").mkdir()
    (workspace / "agents" / "broken" / "manifest.yaml").write_text(
        "kind: Agent\n", encoding="utf-8"
    )

    report = validate_root(workspace, [])

    assert not report.ok
    finding = next(f for f in report.findings if f.check == "catalog")
    assert finding.details["path"].endswith("agents/broken/manifest.yaml")


def test_validate_fails_when_a_module_directory_has_no_document(workspace):
    (workspace / "modules" / "promptsets" / "ghost" / "0.1.0").mkdir(parents=True)

    report = validate_root(workspace, [])

    assert any(f.check == "catalog" and "ghost" in f.details["path"] for f in report.findings)


# --- state 압축: 경고와 원문 저장소 (#371) ------------------------------------------


def _service_graph(workspace: Path, compaction: dict) -> str:
    """노드가 읽고 다시 쓰는 리스트 필드를 가진 상주 그래프 — 쌓이는 state 다."""
    solo = workspace / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml"
    document = yaml.safe_load(solo.read_text())
    document["spec"]["templates"]["solo"]["variables"] = {"notes": {"type": "array"}}
    document["spec"]["templates"]["summarize_state"] = {
        "file": "t.j2",
        "output_keys": ["summary"],
        "variables": {"items": {"type": "array", "required": True}},
    }
    solo.write_text(yaml.safe_dump(document), encoding="utf-8")
    state: dict = {"fields": {"notes": {"type": "array"}}}
    if compaction:
        state["compaction"] = compaction
    path = workspace / "graphs" / f"{SOLO_SERVICE}.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "apiVersion": "aaestro/v1",
                "kind": "Graph",
                "metadata": {"name": SOLO_SERVICE, "version": "1.0.0"},
                "spec": {
                    "mode": "service",
                    "goal": "의견을 쌓는다",
                    "service": {"idle": {"min_delay_s": 1, "max_delay_s": 2}},
                    "state": state,
                    "nodes": [
                        {
                            "id": "solo",
                            "agent": f"agents/{SOLO}@0.1.0",
                            "input_map": {"notes": "state.notes"},
                            "output_map": {"notes": "output.notes"},
                        }
                    ],
                    "edges": [{"from": "START", "to": "solo"}, {"from": "solo", "to": "END"}],
                },
            }
        ),
        encoding="utf-8",
    )
    return str(path)


SUMMARIZE_NOTES = {
    "notes": {
        "strategy": "summarize",
        "over_tokens": 4000,
        "keep_last": 3,
        "compactor": f"agents/{SOLO}@0.1.0",
        "template": "summarize_state",
    }
}


def test_deploy_prints_validation_warnings_without_failing(workspace, capsys):
    graph = _service_graph(workspace, {})

    assert run_cli(["--root", str(workspace), "deploy", graph]) == EXIT_OK

    output = capsys.readouterr().out
    assert "warnings:" in output
    assert "state_compaction: service graph accumulates list state fields" in output


def test_validate_json_carries_warnings(workspace, capsys):
    import json

    _service_graph(workspace, {})

    assert run_cli(["--root", str(workspace), "--json", "validate"]) == EXIT_OK

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert len(payload["warnings"]) == 1
    assert "notes" in payload["warnings"][0]


def test_a_clean_workspace_reports_no_warnings(workspace, capsys):
    import json

    run_cli(["--root", str(workspace), "--json", "validate"])

    # 경고가 없으면 키 자체를 싣지 않는다 (#373 과 같은 규약)
    assert "warnings" not in json.loads(capsys.readouterr().out)


def test_deploy_rejects_summarize_until_a_state_artifact_root_is_given(workspace, tmp_path, capsys):
    graph = _service_graph(workspace, SUMMARIZE_NOTES)

    assert run_cli(["--root", str(workspace), "deploy", graph]) == EXIT_FAILED
    assert "orchestrator.state_artifact_root" in capsys.readouterr().out

    root = str(tmp_path / "originals")
    assert (
        run_cli(["--root", str(workspace), "deploy", graph, "--state-artifact-root", root])
        == EXIT_OK
    )


def test_run_keeps_compaction_originals_under_the_given_root(workspace, tmp_path, monkeypatch):
    """`run` 이 저장소를 제출기에 주입하지 않으면 summarize 그래프는 CLI 에서 늘 거절된다."""
    from aaestro.core.agent import TaskResult
    from aaestro.runtime.nodes import ControlNodeRuntime

    policy = {"notes": {**SUMMARIZE_NOTES["notes"], "over_tokens": 250, "keep_last": 1}}
    graph = _service_graph(workspace, policy)
    summarized = []

    async def invoke(self, node, task):
        if node.id == "summarize_state":
            summarized.append(task.input["items"])
            return TaskResult.completed(task, output={"summary": "short"})
        notes = [*task.input.get("notes", []), "n" * 400]
        return TaskResult.completed(task, output={"notes": notes})

    monkeypatch.setattr(ControlNodeRuntime, "invoke", invoke)
    root = tmp_path / "originals"

    code = run_cli(
        ["--root", str(workspace), "run", graph, "--service", "--iterations", "4"]
        + ["--state-artifact-root", str(root)]
    )

    assert code == EXIT_OK
    assert len(summarized) == 1
    from aaestro.orchestrator.state_artifacts import STATE_ARTIFACT_SCOPE

    stored = [path for path in (root / STATE_ARTIFACT_SCOPE).rglob("*") if path.is_file()]
    assert len(stored) == 1


def _config_dir(tmp_path: Path, body: str) -> str:
    directory = tmp_path / "configs"
    directory.mkdir()
    (directory / "dev.yaml").write_text(body, encoding="utf-8")
    return str(directory)


@pytest.mark.parametrize("command", ["deploy", "validate"])
def test_validation_reads_the_state_artifact_root_from_the_config(workspace, tmp_path, command):
    """설정에 키가 있는데 "키를 설정하라" 며 거절하면 메시지가 거짓이다 — 진짜 프로세스로 본다."""
    import os
    import subprocess
    import sys

    from tests.fixtures.subprocesses import describe, run_process

    graph = _service_graph(workspace, SUMMARIZE_NOTES)
    configured = _config_dir(
        tmp_path, f"orchestrator:\n  state_artifact_root: {tmp_path}/originals\n"
    )
    target = [graph] if command == "deploy" else []
    environment = {k: v for k, v in os.environ.items() if not k.startswith("AAESTRO_")}

    def run(*extra: str) -> subprocess.CompletedProcess[str]:
        return run_process(
            [
                sys.executable,
                "-m",
                "aaestro.cli",
                "--root",
                str(workspace),
                command,
                *target,
                *extra,
            ],
            env=environment,
            cwd=tmp_path / "elsewhere",
        )

    (tmp_path / "elsewhere").mkdir()
    # 설정 디렉토리가 없는 곳에서는 설정이 없는 것이다 — 거절하고 설정 키를 말한다
    without = run()
    with_config = run("--config-dir", configured)

    assert without.returncode == EXIT_FAILED, describe(without)
    assert "orchestrator.state_artifact_root" in without.stdout
    assert with_config.returncode == EXIT_OK, describe(with_config)


def test_the_three_commands_resolve_the_artifact_root_the_same_way(tmp_path):
    """한 명령만 설정을 읽으면 검증은 거절하는데 실행은 되는 상태가 생긴다."""
    from aaestro.cli.main import build_parser, state_artifact_root_for

    configured = _config_dir(tmp_path, "orchestrator:\n  state_artifact_root: /from/config\n")
    parser = build_parser()

    for command in (["deploy", "g.yaml"], ["validate"], ["run", "g.yaml"]):
        from_config = parser.parse_args([*command, "--config-dir", configured])
        flagged = parser.parse_args([*from_config_args(command, configured), "/from/flag"])

        assert state_artifact_root_for(from_config) == "/from/config"
        assert state_artifact_root_for(flagged) == "/from/flag"


def from_config_args(command: list[str], configured: str) -> list[str]:
    return [*command, "--config-dir", configured, "--state-artifact-root"]


def test_validate_reports_every_broken_graph_and_still_checks_the_rest(workspace, capsys):
    """깨진 그래프가 둘이면 둘 다 말하고, 멀쩡한 그래프의 검증도 끝까지 간다."""
    graphs = workspace / "graphs"
    (graphs / "broken-a.yaml").write_text("kind: Graph\nspec: {unknown_key: 1}\n", encoding="utf-8")
    (graphs / "broken-b.yaml").write_text("a: 1\na: 2\n", encoding="utf-8")
    manifest = workspace / "agents" / SOLO / "manifest.yaml"
    document = yaml.safe_load(manifest.read_text())
    document["spec"]["promptset"]["ref"] = "promptsets/absent@9.9.9"
    manifest.write_text(yaml.safe_dump(document), encoding="utf-8")

    assert run_cli(["--root", str(workspace), "validate"]) == EXIT_FAILED

    out = capsys.readouterr().out
    assert "broken-a.yaml" in out
    assert "broken-b.yaml" in out
    assert "module_refs" in out


def test_per_agent_env_token_wins_and_hyphens_become_underscores(monkeypatch):
    """#413 — 에이전트마다 다른 토큰을 명령줄 없이 env 로 준다."""
    clients = clients_for(
        [
            "run", "g.yaml",
            "--agent", "feed-watcher=http://a:8080",
            "--agent", "planner=http://b:8080",
            "--agent-token", "SHARED",
        ],
        monkeypatch,
        per_agent={"AAESTRO_AGENT_TOKEN_FEED_WATCHER": "PER-AGENT"},
    )  # fmt: skip

    assert clients["feed-watcher"]._token == "PER-AGENT"
    assert clients["planner"]._token == "SHARED"


def test_per_agent_env_token_wins_over_the_shared_env(monkeypatch):
    clients = clients_for(
        ["run", "g.yaml", "--agent", "planner=http://a:8080"],
        monkeypatch,
        env="SHARED-ENV",
        per_agent={"AAESTRO_AGENT_TOKEN_PLANNER": "PER-AGENT"},
    )

    assert clients["planner"]._token == "PER-AGENT"


def test_empty_per_agent_env_falls_back_to_the_shared_token(monkeypatch):
    """compose 의 ${VAR:-default} 와 같게 빈 값은 미설정이다."""
    clients = clients_for(
        ["run", "g.yaml", "--agent", "planner=http://a:8080"],
        monkeypatch,
        env="SHARED-ENV",
        per_agent={"AAESTRO_AGENT_TOKEN_PLANNER": ""},
    )

    assert clients["planner"]._token == "SHARED-ENV"


# --- registry.roots (#502) ----------------------------------------------------


def _relocate(workspace, tmp_path):
    """agents · graphs · groups 를 기본 배치 밖으로 옮기고 설정이 그 위치를 가리키게 한다."""
    import shutil

    (workspace / "alt").mkdir()
    for name in ("agents", "graphs", "groups"):
        shutil.move(str(workspace / name), str(workspace / "alt" / name))
    config = _config_dir(
        tmp_path,
        "registry:\n  roots:\n    agents: ./alt/agents\n    graphs: ./alt/graphs\n"
        "    groups: ./alt/groups\n",
    )
    return workspace, ["--config-dir", config]


@pytest.fixture
def relocated(workspace, tmp_path):
    return _relocate(workspace, tmp_path)


def test_status_reads_the_configured_roots(relocated, capsys):
    import json

    workspace, config = relocated

    run_cli(["--root", str(workspace), "--json", "status", *config])

    assert json.loads(capsys.readouterr().out)["agents"] == [SOLO]


def test_validate_reads_the_configured_roots(relocated, capsys):
    import json

    workspace, config = relocated

    assert run_cli(["--root", str(workspace), "--json", "validate", *config]) == EXIT_OK

    # 빈 저장소도 통과하므로 읽은 선언 수까지 본다
    payload = json.loads(capsys.readouterr().out)
    assert (payload["graphs"], payload["agents"]) == (1, 1)


def test_deploy_reads_the_configured_roots(relocated):
    workspace, config = relocated
    graph = str(workspace / "alt" / "graphs" / f"{SOLO_GRAPH}.yaml")

    assert run_cli(["--root", str(workspace), "deploy", graph, *config]) == EXIT_OK


def test_run_reads_the_configured_roots(relocated, monkeypatch):
    from aaestro.core.agent import TaskResult
    from aaestro.runtime.nodes import ControlNodeRuntime

    workspace, config = relocated
    seen = []

    async def invoke(self, node, task):
        seen.append(task.config.model)
        return TaskResult.completed(task, output={})

    monkeypatch.setattr(ControlNodeRuntime, "invoke", invoke)
    graph = str(workspace / "alt" / "graphs" / f"{SOLO_GRAPH}.yaml")

    run_cli(["--root", str(workspace), "run", graph, "--input", '{"query": "q"}', *config])

    assert len(seen) == 1, "설정된 루트에서 에이전트를 찾아 검증을 통과해 노드까지 간다"


def test_run_resolves_models_from_the_configured_roots(workspace, tmp_path, monkeypatch):
    from aaestro.core.agent import TaskResult
    from aaestro.runtime.nodes import ControlNodeRuntime

    with_model_layers(workspace)  # 옮기기 전에 manifest 에 fallback · 노드 override 를 심는다
    _, config = _relocate(workspace, tmp_path)
    seen = []

    async def invoke(self, node, task):
        seen.append(task.config.model)
        return TaskResult.completed(task, output={})

    monkeypatch.setattr(ControlNodeRuntime, "invoke", invoke)
    graph = str(workspace / "alt" / "graphs" / f"{SOLO_GRAPH}.yaml")

    run_cli(["--root", str(workspace), "run", graph, "--input", '{"query": "q"}', *config])

    # fallback 은 옮긴 루트의 manifest 에만 있다 — 기본 배치를 읽으면 비어 나온다
    assert [f.name for f in seen[0].fallbacks] == ["claude-haiku-4-5"]


@pytest.mark.parametrize("limits", ["cpu: '0.1'", "memory: 1Ki"], ids=["cpu-only", "memory-only"])
@pytest.mark.parametrize("command", ["deploy", "validate"])
def test_local_validation_applies_the_configured_host_limits(workspace, tmp_path, command, limits):
    """로컬 검증이 서버보다 느슨하면 "로컬은 통과, 배포는 거절" 이 된다 (#646)."""
    import subprocess
    import sys

    from tests.fixtures.subprocesses import run_process

    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")
    configured = _config_dir(tmp_path, f"runtime:\n  host_limits: {{{limits}}}\n")
    environment = {k: v for k, v in os.environ.items() if not k.startswith("AAESTRO_")}
    (tmp_path / "elsewhere").mkdir()

    def run(*extra: str) -> subprocess.CompletedProcess[str]:
        return run_process(
            [sys.executable, "-m", "aaestro.cli", "--root", str(workspace), command]
            + ([graph] if command == "deploy" else [])
            + list(extra),
            env=environment,
            cwd=tmp_path / "elsewhere",
        )

    without = run()
    limited = run("--config-dir", configured)

    assert without.returncode == EXIT_OK, without.stdout + without.stderr
    assert limited.returncode == EXIT_FAILED, limited.stdout + limited.stderr
    assert "quotas: host" in limited.stdout


def test_run_applies_the_configured_host_limits_too(workspace, tmp_path):
    from aaestro.cli.main import cmd_run

    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")
    configured = _config_dir(tmp_path, "runtime:\n  host_limits: {cpu: '0.1'}\n")
    args = build_parser().parse_args(
        ["--root", str(workspace), "run", graph, "--config-dir", configured]
    )

    assert cmd_run(args) == EXIT_FAILED


# --- state-artifacts-prune (#665) ---------------------------------------------------


def _prune_setup(tmp_path: Path, *, with_run_store: bool = True):
    from aaestro.artifacts import FilesystemArtifactStore
    from aaestro.orchestrator.state_artifacts import STATE_ARTIFACT_SCOPE, artifact_key

    root = tmp_path / "originals"
    old = artifact_key("g", "r-old", "notes", "b1")
    live = artifact_key("g", "r-live", "notes", "b1")
    for key in (old, live):
        path = root / STATE_ARTIFACT_SCOPE / key
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x")
        os.utime(path, (1.0, 1.0))  # 1970 — 어떤 보존 기간보다 오래됐다
    store = FilesystemArtifactStore(root=root, scope=STATE_ARTIFACT_SCOPE)
    runs = tmp_path / "runs.db"
    body = f"orchestrator:\n  state_artifact_root: {root}\n"
    if with_run_store:
        body += f"  run_store: {runs}\n"
        from aaestro.orchestrator.runstore import RunRecord, SqliteRunStore

        run_store = SqliteRunStore(path=str(runs))
        run_store.upsert(RunRecord(run_id="r-live", graph="g", mode="service", status="running"))
        run_store.upsert(RunRecord(run_id="r-old", graph="g", mode="service", status="completed"))
    return _config_dir(tmp_path, body), store, old, live


def test_prune_deletes_old_originals_and_spares_live_runs(tmp_path, capsys):
    config_dir, store, old, live = _prune_setup(tmp_path)

    code = main(["--json", "state-artifacts-prune", "--config-dir", config_dir])

    assert code == EXIT_OK
    assert '"deleted": 1' in capsys.readouterr().out
    assert list(store.stored_keys()) == [live]


def test_prune_refuses_to_delete_without_a_readable_run_store(tmp_path, capsys):
    config_dir, store, old, live = _prune_setup(tmp_path, with_run_store=False)

    code = main(["state-artifacts-prune", "--config-dir", config_dir])

    assert code == EXIT_FAILED
    assert "orchestrator.run_store" in capsys.readouterr().err
    assert sorted(store.stored_keys()) == sorted([old, live])


def test_prune_without_a_state_artifact_root_does_nothing(tmp_path, capsys):
    config_dir = _config_dir(tmp_path, "orchestrator:\n  max_service_runs: 5\n")

    assert main(["state-artifacts-prune", "--config-dir", config_dir]) == EXIT_OK
    assert "nothing to do" in capsys.readouterr().out


def test_prune_protects_every_generation_of_a_resumed_live_run(tmp_path):
    from aaestro.orchestrator.runstore import RunRecord, SqliteRunStore
    from aaestro.orchestrator.state_artifacts import artifact_key

    config_dir, store, old, live = _prune_setup(tmp_path)
    # 원문은 최초 run id 로 놓이고, 진행 중인 것은 재개된 id 다
    root_key = artifact_key("g", "r-root", "notes", "b1")
    path = store.root / store.scope / root_key
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x")
    os.utime(path, (1.0, 1.0))
    SqliteRunStore(path=str(tmp_path / "runs.db")).upsert(
        RunRecord(run_id="r-root:resumed", graph="g", mode="service", status="running")
    )

    assert main(["state-artifacts-prune", "--config-dir", config_dir]) == EXIT_OK

    assert root_key in list(store.stored_keys())


def test_prune_keeps_the_originals_of_a_run_waiting_on_a_gate(tmp_path):
    from aaestro.orchestrator.runstore import RunRecord, SqliteRunStore

    config_dir, store, old, live = _prune_setup(tmp_path)
    # 결정 대기는 live 가 아니지만 끝나지 않았다 — 결정이 오면 같은 원문을 읽는다
    SqliteRunStore(path=str(tmp_path / "runs.db")).upsert(
        RunRecord(run_id="r-old", graph="g", mode="service", status="waiting_human")
    )

    assert main(["state-artifacts-prune", "--config-dir", config_dir]) == EXIT_OK

    assert sorted(store.stored_keys()) == sorted([old, live])


def test_prune_does_not_create_a_missing_run_store(tmp_path, capsys):
    config_dir, store, old, live = _prune_setup(tmp_path)
    (tmp_path / "runs.db").unlink()

    code = main(["state-artifacts-prune", "--config-dir", config_dir])

    assert code == EXIT_FAILED
    assert not (tmp_path / "runs.db").exists()
    assert sorted(store.stored_keys()) == sorted([old, live])


def _delivered_original(root: Path, graph: str, run_id: str, origin: str = "n") -> Path:
    from aaestro.orchestrator.state_artifacts import delivered_key

    key = delivered_key(graph, run_id, origin, run_id.encode())
    path = root / "orchestrator--delivered" / "d1" / "a1" / "orchestrator--delivered" / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    os.utime(path, (1.0, 1.0))
    return path


def test_prune_also_deletes_old_delivered_originals_and_spares_live_runs(tmp_path, capsys):
    config_dir, store, old, live = _prune_setup(tmp_path)
    gone = _delivered_original(store.root, "g", "r-old")
    kept = _delivered_original(store.root, "g", "r-live", "a2a.caller")

    code = main(["--json", "state-artifacts-prune", "--config-dir", config_dir])

    assert code == EXIT_OK
    import json

    out = json.loads(capsys.readouterr().out)
    assert out["delivered"] == {"deleted": 1, "skipped_live": 1, "skipped_young": 0, "failed": 0}
    assert not gone.exists() and kept.exists()


def test_prune_leaves_delivered_originals_when_run_store_is_unreadable(tmp_path):
    config_dir, store, old, live = _prune_setup(tmp_path, with_run_store=False)
    kept = _delivered_original(store.root, "g", "r-old")

    assert main(["state-artifacts-prune", "--config-dir", config_dir]) == EXIT_FAILED
    assert kept.exists()


def test_prune_leaves_state_and_delivered_originals_when_run_store_read_fails(tmp_path):
    config_dir, store, old, live = _prune_setup(tmp_path)
    kept = _delivered_original(store.root, "g", "r-old")
    (tmp_path / "runs.db").unlink()  # 설정은 있지만 읽을 수 없다

    assert main(["state-artifacts-prune", "--config-dir", config_dir]) == EXIT_FAILED
    assert kept.exists()
    assert sorted(store.stored_keys()) == sorted([old, live])


def test_prune_keeps_delivered_originals_of_resumed_and_gate_waiting_runs(tmp_path):
    from aaestro.orchestrator.runstore import RunRecord, SqliteRunStore

    config_dir, store, old, live = _prune_setup(tmp_path)
    runs = SqliteRunStore(path=str(tmp_path / "runs.db"))
    # 원문은 최초 run id 로 놓이고, 진행 중인 것은 재개된 id 다
    resumed = _delivered_original(store.root, "g", "r-root")
    runs.upsert(RunRecord(run_id="r-root:resumed", graph="g", mode="service", status="running"))
    # 결정 대기는 live 가 아니지만 끝나지 않았다
    waiting = _delivered_original(store.root, "g", "r-wait", "a2a.caller")
    runs.upsert(RunRecord(run_id="r-wait", graph="g", mode="service", status="waiting_human"))
    gone = _delivered_original(store.root, "g", "r-old")

    assert main(["state-artifacts-prune", "--config-dir", config_dir]) == EXIT_OK

    assert resumed.exists() and waiting.exists() and not gone.exists()


def test_prune_succeeds_when_a_delivered_mount_was_never_written(tmp_path, capsys):
    import json

    config_dir, store, old, live = _prune_setup(tmp_path)
    (store.root / "orchestrator--delivered" / "d1" / "a1").mkdir(parents=True)

    code = main(["--json", "state-artifacts-prune", "--config-dir", config_dir])

    assert code == EXIT_OK
    assert json.loads(capsys.readouterr().out)["delivered"]["failed"] == 0


# --- feedback-prune (#1091) ----------------------------------------------------------


def _feedback_setup(tmp_path: Path, *, status: str | None = "completed"):
    """만료된 기록 r-old (평가 1건) 와 만료 전 기록 r-new — r-old 의 run 상태는 ``status``."""
    from aaestro.orchestrator.feedback import Rating, SqliteFeedbackStore
    from aaestro.orchestrator.runstore import RunRecord, SqliteRunStore

    runs = tmp_path / "runs.db"
    run_store = SqliteRunStore(path=str(runs))
    if status is not None:
        run_store.upsert(RunRecord(run_id="r-old", graph="g", mode="mission", status=status))
    feedback = SqliteFeedbackStore(path=runs)
    feedback.create("r-old", "g", 2.0, 1.0, ("human_rating",))  # 1970 에 만료
    feedback.add_rating("r-old", Rating("up", "op", 1.0))
    feedback.create("r-new", "g", 4e9, 1.0, ())
    config_dir = _config_dir(tmp_path, f"orchestrator:\n  run_store: {runs}\n")
    return config_dir, runs


def _feedback_rows(runs: Path) -> tuple[list[str], int]:
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(runs)) as conn:
        ids = [r[0] for r in conn.execute("SELECT run_id FROM run_feedback ORDER BY run_id")]
        return ids, conn.execute("SELECT COUNT(*) FROM run_ratings").fetchone()[0]


def test_feedback_prune_deletes_expired_records_and_their_ratings(tmp_path, capsys):
    import json

    config_dir, runs = _feedback_setup(tmp_path)

    code = main(["--json", "feedback-prune", "--config-dir", config_dir])

    assert code == EXIT_OK
    assert json.loads(capsys.readouterr().out) == {"deleted": 1}
    assert _feedback_rows(runs) == (["r-new"], 0)


@pytest.mark.parametrize("status", ["running", "draining", "waiting_human"])
def test_feedback_prune_keeps_records_of_unfinished_runs(tmp_path, status):
    config_dir, runs = _feedback_setup(tmp_path, status=status)

    assert main(["feedback-prune", "--config-dir", config_dir]) == EXIT_OK

    assert _feedback_rows(runs) == (["r-new", "r-old"], 1)


def test_feedback_prune_deletes_expired_records_without_a_run(tmp_path):
    config_dir, runs = _feedback_setup(tmp_path, status=None)

    assert main(["feedback-prune", "--config-dir", config_dir]) == EXIT_OK

    assert _feedback_rows(runs) == (["r-new"], 0)


def test_feedback_prune_refuses_without_a_configured_run_store(tmp_path, capsys):
    config_dir = _config_dir(tmp_path, "orchestrator:\n  max_service_runs: 5\n")

    assert main(["feedback-prune", "--config-dir", config_dir]) == EXIT_FAILED
    assert "orchestrator.run_store" in capsys.readouterr().err


def test_feedback_prune_does_not_create_a_missing_run_store(tmp_path):
    config_dir, runs = _feedback_setup(tmp_path)
    runs.unlink()

    assert main(["feedback-prune", "--config-dir", config_dir]) == EXIT_FAILED
    assert not runs.exists()


@pytest.mark.parametrize(
    "damage",
    ["ALTER TABLE runs RENAME TO runs_gone", "UPDATE runs SET model_overrides = 'x'"],
)
def test_feedback_prune_deletes_nothing_when_the_run_store_read_fails(tmp_path, capsys, damage):
    import sqlite3
    from contextlib import closing

    config_dir, runs = _feedback_setup(tmp_path)
    with closing(sqlite3.connect(runs)) as conn, conn:
        conn.execute(damage)

    assert main(["feedback-prune", "--config-dir", config_dir]) == EXIT_FAILED
    assert "STOR_003" in capsys.readouterr().err
    assert _feedback_rows(runs) == (["r-new", "r-old"], 1)


# --- decision providers (#593) ------------------------------------------------------

DECISION_CONFIG = (
    "decision:\n  providers:\n"
    "    jev: {kind: jev, base_url: https://api.typesafe.ai, locales: [en, ko]}\n"
)


@pytest.mark.parametrize("command", ["deploy", "validate", "run"])
def test_local_validation_receives_the_configured_decision_providers(
    workspace, tmp_path, monkeypatch, command
):
    """서버와 같은 설정 키 — 로컬 검증이 provider 를 모르면 spec.decision 이 전부 거절된다."""
    import aaestro.cli.main as cli

    seen: list = []

    def capture(root, topologies, **kwargs):
        seen.append(kwargs.get("decision_providers"))
        raise SystemExit(0)

    monkeypatch.setattr(cli, "validate_root", capture)
    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")
    argv = [
        "--root",
        str(workspace),
        command,
        "--config-dir",
        _config_dir(tmp_path, DECISION_CONFIG),
    ]
    with pytest.raises(SystemExit):
        run_cli(argv[:3] + ([graph] if command != "validate" else []) + argv[3:])

    assert seen == [{"jev": frozenset({"en", "ko"})}]


# --- secret 원천 (#894) -------------------------------------------------------


def _local_key_workspace(workspace: Path, tmp_path: Path, source_dir: Path) -> list[str]:
    """에이전트가 local 키 하나를 쓰고 files 원천을 설정한 저장소 — validate 인자를 돌려준다."""
    path = workspace / "agents" / SOLO / "manifest.yaml"
    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    manifest["spec"]["runtime"] = {"env_allowlist": ["LOCAL_KEY"]}
    path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    config = _config_dir(tmp_path, f"runtime:\n  secrets: {{source: files, dir: {source_dir}}}\n")
    return ["--root", str(workspace), "validate", "--config-dir", config]


def test_validate_files_source_missing_dir_warns_and_passes(workspace, tmp_path, capsys):
    argv = _local_key_workspace(workspace, tmp_path, tmp_path / "absent")

    assert run_cli(argv) == EXIT_OK
    out = capsys.readouterr().out
    assert "env_allowlist check skipped" in out


def test_validate_files_source_without_the_key_fails(workspace, tmp_path, tmp_path_factory, capsys):
    # 원천은 저장소 밖이어야 열린다 — workspace 는 tmp_path 자체다
    source = tmp_path_factory.mktemp("secrets")
    (source / "agents" / SOLO).mkdir(parents=True)
    for path in (source, source / "agents", source / "agents" / SOLO):
        path.chmod(0o700)

    assert run_cli(_local_key_workspace(workspace, tmp_path, source)) == EXIT_FAILED
    out = capsys.readouterr().out
    assert "cannot be resolved" in out
    assert "skipped" not in out


def test_validate_files_source_with_the_key_passes(workspace, tmp_path, tmp_path_factory, capsys):
    source = tmp_path_factory.mktemp("secrets")
    (source / "agents" / SOLO).mkdir(parents=True)
    (source / "agents" / SOLO / "LOCAL_KEY").write_text("e2e-value", encoding="utf-8")
    for path in (source, source / "agents", source / "agents" / SOLO):
        path.chmod(0o700)
    (source / "agents" / SOLO / "LOCAL_KEY").chmod(0o600)

    assert run_cli(_local_key_workspace(workspace, tmp_path, source)) == EXIT_OK
    assert "skipped" not in capsys.readouterr().out


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("unreadable", ["root", "scope"])
def test_validate_files_source_unreadable_by_the_user_warns_and_passes(
    workspace, tmp_path, tmp_path_factory, capsys, unreadable
):
    source = tmp_path_factory.mktemp("secrets")
    (source / "agents" / SOLO).mkdir(parents=True)
    blocked = source if unreadable == "root" else source / "agents" / SOLO
    for path in (source, source / "agents", source / "agents" / SOLO):
        path.chmod(0o700)
    blocked.chmod(0o000)
    try:
        argv = _local_key_workspace(workspace, tmp_path, source)
        assert run_cli(argv) == EXIT_OK
        assert "env_allowlist check skipped" in capsys.readouterr().out
    finally:
        blocked.chmod(0o700)


def test_validate_files_source_writable_by_others_still_fails(
    workspace, tmp_path, tmp_path_factory
):
    source = tmp_path_factory.mktemp("secrets")
    source.chmod(0o770)

    assert run_cli(_local_key_workspace(workspace, tmp_path, source)) == EXIT_FAILED


@pytest.mark.parametrize("command", ["deploy", "validate", "run"])
def test_local_validation_receives_the_configured_secret_source(
    workspace, tmp_path, tmp_path_factory, monkeypatch, command
):
    """세 명령이 같은 원천으로 판정해야 한다 — 한 명령만 빠지면 한쪽만 통과하는 상태가 생긴다."""
    import aaestro.cli.main as cli

    seen: list = []

    def capture(root, topologies, **kwargs):
        seen.append(kwargs.get("secrets") is not None and kwargs.get("secrets_lenient"))
        raise SystemExit(0)

    monkeypatch.setattr(cli, "validate_root", capture)
    source = tmp_path_factory.mktemp("secrets")
    config = _config_dir(tmp_path, f"runtime:\n  secrets: {{source: files, dir: {source}}}\n")
    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")
    argv = ["--root", str(workspace), command]
    argv += [graph] if command != "validate" else []
    with pytest.raises(SystemExit):
        run_cli([*argv, "--config-dir", config])

    assert seen == [True]


def _foreign_owner(monkeypatch) -> None:
    """남의 소유 판정 — 파일을 남의 소유로 만들려면 root 가 필요하다."""
    import aaestro.runtime.secret_source as source

    monkeypatch.setattr(source, "_trusted_owner", lambda uid: False)


def _secret_dir(tmp_path_factory) -> Path:
    source = tmp_path_factory.mktemp("secrets")
    source.chmod(0o700)
    return source


def test_validate_files_source_foreign_owner_warns_and_passes(
    workspace, tmp_path, tmp_path_factory, monkeypatch, capsys
):
    _foreign_owner(monkeypatch)
    argv = _local_key_workspace(workspace, tmp_path, _secret_dir(tmp_path_factory))

    assert run_cli(argv) == EXIT_OK
    assert "env_allowlist check skipped" in capsys.readouterr().out


def test_validate_files_source_inner_foreign_owner_under_own_root_fails(
    workspace, tmp_path, tmp_path_factory, monkeypatch, capsys
):
    """루트가 내 소유면 control plane 도 같은 사용자다 — 안쪽의 남의 소유는 서버도 거절한다."""
    import aaestro.runtime.secret_source as source

    seen = iter([True])  # 첫 판정 (원천 루트) 만 내 소유, 안쪽 (디렉토리 · 파일) 은 남의 소유
    monkeypatch.setattr(source, "_trusted_owner", lambda uid: next(seen, False))
    root = _secret_dir(tmp_path_factory)
    (root / "agents" / SOLO).mkdir(parents=True)
    for path in (root / "agents", root / "agents" / SOLO):
        path.chmod(0o700)
    (root / "agents" / SOLO / "LOCAL_KEY").write_text("v", encoding="utf-8")
    (root / "agents" / SOLO / "LOCAL_KEY").chmod(0o600)

    assert run_cli(_local_key_workspace(workspace, tmp_path, root)) == EXIT_FAILED
    out = capsys.readouterr().out
    assert "not owned by root or this user" in out
    assert "skipped" not in out


def _foreign_secret_files(monkeypatch) -> None:
    """정규 파일만 남의 uid 로 보이게 — 루트 · 스코프 디렉토리는 CLI 사용자 소유 그대로다."""
    import stat

    import aaestro.runtime.secret_source as source

    real_lstat = os.lstat

    def foreign_lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if not stat.S_ISREG(info.st_mode):
            return info
        fields = list(info)
        fields[4] = 4243  # st_uid — 0 도 euid 도 아니게
        return os.stat_result(fields)

    monkeypatch.setattr(source.os, "lstat", foreign_lstat)


def _secret_dir_with_local_key(tmp_path_factory) -> Path:
    root = _secret_dir(tmp_path_factory)
    (root / "agents" / SOLO).mkdir(parents=True)
    for path in (root / "agents", root / "agents" / SOLO):
        path.chmod(0o700)
    (root / "agents" / SOLO / "LOCAL_KEY").write_text("v", encoding="utf-8")
    (root / "agents" / SOLO / "LOCAL_KEY").chmod(0o600)
    return root


def test_validate_files_source_foreign_file_under_own_root_fails(
    workspace, tmp_path, tmp_path_factory, monkeypatch, capsys
):
    """계획된 키 파일의 소유자는 검증이 본다 — 검증을 통과하고 기동에서 처음 실패하지 않게."""
    root = _secret_dir_with_local_key(tmp_path_factory)
    _foreign_secret_files(monkeypatch)

    assert run_cli(_local_key_workspace(workspace, tmp_path, root)) == EXIT_FAILED
    out = capsys.readouterr().out
    assert "secret file is not owned by root or this user" in out
    assert "skipped" not in out


def test_validate_files_source_foreign_file_under_other_root_warns_and_passes(
    workspace, tmp_path, tmp_path_factory, monkeypatch, capsys
):
    """루트가 CLI 사용자 것이 아니면 control plane 은 다른 사용자다 — 파일 소유자는 경고다."""
    import aaestro.runtime.secret_source as source

    root = _secret_dir_with_local_key(tmp_path_factory)
    _foreign_secret_files(monkeypatch)
    # CLI 사용자는 4242 — 루트 (실제 uid) 는 남의 것이지만 원천은 열린다 (root 소유와 같은 판정)
    monkeypatch.setattr(source.os, "geteuid", lambda: 4242)
    monkeypatch.setattr(source, "_trusted_owner", lambda uid: uid != 4243)

    assert run_cli(_local_key_workspace(workspace, tmp_path, root)) == EXIT_OK
    assert "env_allowlist check skipped" in capsys.readouterr().out


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
def test_validate_files_source_group_writable_file_fails(
    workspace, tmp_path, tmp_path_factory, capsys
):
    root = _secret_dir_with_local_key(tmp_path_factory)
    (root / "agents" / SOLO / "LOCAL_KEY").chmod(0o620)

    assert run_cli(_local_key_workspace(workspace, tmp_path, root)) == EXIT_FAILED
    assert "secret file is writable by group or others" in capsys.readouterr().out


def test_validate_files_source_ignores_broken_files_outside_the_plan(
    workspace, tmp_path, tmp_path_factory, monkeypatch, capsys
):
    """allowlist 밖의 키 파일이 남의 것 · 그룹 쓰기여도 검증은 막히지 않는다 (계획된 키만 본다)."""
    import stat

    import aaestro.runtime.secret_source as source

    root = _secret_dir_with_local_key(tmp_path_factory)
    other = root / "agents" / SOLO / "OTHER_KEY"
    other.write_text("v", encoding="utf-8")
    other.chmod(0o620)
    real_lstat = os.lstat

    def foreign_other(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if not (stat.S_ISREG(info.st_mode) and os.fspath(path).endswith("OTHER_KEY")):
            return info
        fields = list(info)
        fields[4] = 4243  # st_uid — 0 도 euid 도 아니게
        return os.stat_result(fields)

    monkeypatch.setattr(source.os, "lstat", foreign_other)

    assert run_cli(_local_key_workspace(workspace, tmp_path, root)) == EXIT_OK
    assert "secret file" not in capsys.readouterr().out


def test_open_secret_source_foreign_owner_fails_without_lenient(
    workspace, tmp_path, tmp_path_factory, monkeypatch
):
    from aaestro.config import SecretsConfig
    from aaestro.core.errors import AaestroError
    from aaestro.runtime.secret_source import open_secret_source

    _foreign_owner(monkeypatch)
    config = SecretsConfig(source="files", dir=str(_secret_dir(tmp_path_factory)))

    with pytest.raises(AaestroError, match="not owned by root or this user"):
        open_secret_source(config, repo_root=workspace, environ={})


def test_run_prints_validation_warnings(workspace, monkeypatch, capsys):
    import aaestro.cli.main as cli
    from aaestro.core.errors import ErrorCode
    from aaestro.deploy import Finding, ValidationReport

    warning = Finding(check="env_allowlist", code=ErrorCode.CFG_002, message="skipped for test")
    failure = Finding(check="x", code=ErrorCode.CFG_002, message="failed for test")
    monkeypatch.setattr(
        cli, "validate_root", lambda *a, **k: ValidationReport((failure,), (warning,))
    )
    graph = str(workspace / "graphs" / f"{SOLO_GRAPH}.yaml")

    assert run_cli(["--root", str(workspace), "--json", "run", graph]) == EXIT_FAILED
    assert "skipped for test" in capsys.readouterr().out


def test_run_service_prints_validation_warnings(workspace, capsys):
    """service 경로도 mission 과 같이 검증 경고를 결과와 함께 보인다."""
    graph = _service_graph(workspace, {})  # 압축 선언 없이 쌓이는 리스트 — 경고 하나
    argv = ["--root", str(workspace), "run", graph, "--service", "--iterations", "1"]

    # 노드는 에이전트 주소가 없어 실패하지만, 결과 출력에 경고가 실려야 한다
    run_cli(argv)

    output = capsys.readouterr().out
    assert "state_compaction: service graph accumulates list state fields" in output
