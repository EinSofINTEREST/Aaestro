"""Authoring over HTTP — validated before anything touches disk (#242)."""

from __future__ import annotations

import asyncio
import fcntl
import os
import shutil
import threading
from pathlib import Path

import httpx
import pytest
import yaml

from aaestro.authoring import DECLARATION_LOCK_NAME, Author
from aaestro.catalog import Catalog
from aaestro.core.body_caps import CONTROL_PLANE_BODY_MAX_BYTES
from aaestro.core.errors import ErrorCode
from aaestro.core.identifiers import is_ulid
from aaestro.core.manifest import GroupManifest, ModelOverride
from aaestro.materials import InMemoryMaterialStore
from aaestro.orchestrator import control
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures.declarations import publish_global_memorysets
from tests.fixtures.keys import KEY_1, KEY_2, KEY_3, KEY_4

# 선언 키는 ULID 다 (#1137) — 이름 있는 선언을 직접 파일로 쓰는 테스트용 고정값
ALPHA, BETA, PIPELINE, GAMMA = KEY_1, KEY_2, KEY_3, KEY_4
P = "01mahqfkb7r8m3x2tv5w0ydgnc"
NOPE = "01mahqfkc9p4q1z6hk8jbrewsa"
NOBODY = "01mahqgmny40rm2zqbx8zn68em"
HANG_GUARD_S = 3.0
REPO_ROOT = Path(__file__).resolve().parents[3]


def write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def graph_doc(name: str, version: str = "1.0.0", agent: str = ALPHA) -> dict:
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Graph",
        "metadata": {"name": name, "version": version},
        "spec": {
            "mode": "mission",
            "goal": "test",
            "state": {"schema": "aaestro.graphs.schemas:ResearchState"},
            "nodes": [{"id": "step", "agent": f"agents/{agent}@0.1.0"}],
            "edges": [{"from": "START", "to": "step"}, {"from": "step", "to": "END"}],
        },
    }


def agent_doc(name: str, version: str = "0.1.0") -> dict:
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Agent",
        "metadata": {"name": name, "version": version},
        "spec": {
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/solo@0.1.0"},
        },
    }


def unnamed(document: dict) -> dict:
    """키 없는 선언 — 만들기 본문 (#1133)."""
    metadata = {k: v for k, v in document["metadata"].items() if k != "name"}
    return {**document, "metadata": metadata}


async def create(api: httpx.AsyncClient, kind: str, document: dict) -> str:
    """만들기 라우트로 저장하고 서버가 발급한 키를 돌려준다."""
    response = await api.post(f"/v1/{kind}", json=unnamed(document))
    assert response.status_code == 201, response.text
    return response.json()["name"]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    write(
        tmp_path / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml",
        {
            "apiVersion": "aaestro/v1",
            "kind": "Promptset",
            "metadata": {"name": "solo", "version": "0.1.0"},
            "spec": {
                "engine": "jinja2",
                "templates": {
                    "default": {"file": "t.j2"},
                    "step": {"file": "s.j2"},
                    "system": {"file": "t.j2"},
                },
            },
        },
    )
    for template in ("t", "s"):
        (tmp_path / "modules" / "promptsets" / "solo" / "0.1.0" / f"{template}.j2").write_text(
            "ok\n", encoding="utf-8"
        )
    write(tmp_path / "agents" / ALPHA / "manifest.yaml", agent_doc(ALPHA))
    write(
        tmp_path / "groups" / "global.yaml",
        yaml.safe_load((REPO_ROOT / "groups" / "global.yaml").read_text(encoding="utf-8")),
    )
    publish_global_memorysets(tmp_path)
    (tmp_path / "graphs").mkdir()
    return tmp_path


@pytest.fixture
async def api(workspace):
    catalog = Catalog.under(workspace)
    app = create_app(InMemoryRunStore(), catalog=catalog, author=Author(catalog=catalog))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        yield client


async def test_a_valid_graph_is_saved_and_then_listed(api, workspace):
    key = await create(api, "graphs", graph_doc(PIPELINE))

    assert is_ulid(key)
    assert (workspace / "graphs" / f"{key}.yaml").exists()
    listed = (await api.get("/v1/graphs")).json()
    assert [i["name"] for i in listed["items"]] == [key]


async def test_an_invalid_graph_is_400_with_findings_and_no_file(api, workspace):
    response = await api.post("/v1/graphs", json=unnamed(graph_doc("bad", agent=NOBODY)))

    assert response.status_code == 400
    body = response.json()["error"]
    assert body["code"] == ErrorCode.VAL_001
    assert any(NOBODY in str(f) for f in body["details"]["findings"])
    assert not list((workspace / "graphs").glob("*.yaml"))


async def test_a_malformed_body_names_the_field(api):
    response = await api.put("/v1/graphs/x", json={"apiVersion": "aaestro/v1", "kind": "Graph"})

    assert response.status_code == 400
    errors = response.json()["error"]["details"]["errors"]
    assert any(e["field"] == "metadata" for e in errors)


async def test_validate_reports_without_saving(api, workspace):
    response = await api.post("/v1/validate", json={"graphs": [graph_doc("draft", agent=NOBODY)]})

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False and body["findings"]
    assert not (workspace / "graphs" / "draft.yaml").exists()


async def test_validate_reports_a_fan_out_the_run_could_not_survive(api):
    """편집기가 저장 전에 병렬 분기를 거른다 — 배포 검증과 같은 finding (#313)."""
    draft = graph_doc("fan")
    draft["spec"]["nodes"].append({"id": "other", "agent": f"agents/{ALPHA}@0.1.0"})
    draft["spec"]["edges"] = [
        {"from": "START", "to": "step"},
        {"from": "step", "to": "other"},
        {"from": "step", "to": "END"},
        {"from": "other", "to": "END"},
    ]

    response = await api.post("/v1/validate", json={"graphs": [draft]})

    fan_out = [f for f in response.json()["findings"] if f["check"] == "mode_rules"]
    assert [(f["code"], f["node_id"]) for f in fan_out] == [("GRAPH_001", "step")]


async def test_validate_accepts_a_draft_agent_and_graph_together(api):
    response = await api.post(
        "/v1/validate",
        json={"agents": [agent_doc(BETA)], "graphs": [graph_doc("g", agent=BETA)]},
    )

    assert response.json()["ok"] is True


async def test_a_change_without_a_bump_is_rejected(api, workspace):
    write(workspace / "graphs" / f"{PIPELINE}.yaml", graph_doc(PIPELINE))
    changed = graph_doc(PIPELINE)
    changed["spec"]["goal"] = "other"

    response = await api.put(f"/v1/graphs/{PIPELINE}", json=changed)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.MOD_002


async def test_deleting_a_referenced_agent_is_refused(api, workspace):
    write(workspace / "graphs" / f"{PIPELINE}.yaml", graph_doc(PIPELINE))

    response = await api.delete(f"/v1/agents/{ALPHA}")

    assert response.status_code == 400
    assert response.json()["error"]["details"]["referenced_by"] == [PIPELINE]
    assert (workspace / "agents" / ALPHA / "manifest.yaml").exists()


async def test_deleting_a_graph_is_204_and_gone(api, workspace):
    write(workspace / "graphs" / f"{PIPELINE}.yaml", graph_doc(PIPELINE))

    response = await api.delete(f"/v1/graphs/{PIPELINE}")

    assert response.status_code == 204
    assert not (workspace / "graphs" / f"{PIPELINE}.yaml").exists()


async def test_deleting_a_missing_graph_is_404(api):
    assert (await api.delete(f"/v1/graphs/{NOPE}")).status_code == 404


async def test_a_saved_agent_is_readable_back(api):
    key = await create(api, "agents", agent_doc(BETA))

    assert (await api.get(f"/v1/agents/{key}")).json()["metadata"]["name"] == key


async def test_modules_have_no_write_route(api):
    """04 Registry 2 — 게시된 모듈은 불변. PUT 이 있으면 그것이 위반이다."""
    response = await api.put("/v1/modules/promptsets/solo/0.2.0", json={})

    assert response.status_code == 405


async def test_without_an_author_the_write_routes_do_not_exist(workspace):
    catalog = Catalog.under(workspace)
    app = create_app(InMemoryRunStore(), catalog=catalog)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as api:
        response = await api.put(f"/v1/graphs/{PIPELINE}", json=graph_doc(PIPELINE))

    assert response.status_code == 405
    assert not (workspace / "graphs" / f"{PIPELINE}.yaml").exists()


# --- 리뷰 반영 (#249) --------------------------------------------------------------


@pytest.mark.parametrize("body", ["[]", '"x"', "42", "not json at all"])
async def test_a_non_object_or_non_json_body_is_400_val_002(api, body):
    """FastAPI 의 422 가 아니라 카탈로그와 같은 모양이어야 UI 가 한 가지만 다룬다."""
    response = await api.put(
        "/v1/graphs/x", content=body, headers={"content-type": "application/json"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002


async def test_declarations_saves_an_agent_bump_with_its_graph(api, workspace):
    write(workspace / "graphs" / f"{PIPELINE}.yaml", graph_doc(PIPELINE))
    bumped = agent_doc(ALPHA, "0.2.0")
    g = graph_doc(PIPELINE, "1.1.0")
    g["spec"]["nodes"][0]["agent"] = f"agents/{ALPHA}@0.2.0"

    response = await api.put(
        "/v1/declarations", json={"graphs": {PIPELINE: g}, "agents": {ALPHA: bumped}}
    )

    assert response.status_code == 200, response.text
    assert len(response.json()["written"]) == 2
    assert (await api.get(f"/v1/agents/{ALPHA}")).json()["metadata"]["version"] == "0.2.0"


async def test_declarations_rejects_an_inconsistent_set_without_writing(api, workspace):
    write(workspace / "graphs" / f"{PIPELINE}.yaml", graph_doc(PIPELINE))
    g = graph_doc(PIPELINE, "1.1.0")
    g["spec"]["nodes"][0]["agent"] = f"agents/{ALPHA}@9.9.9"

    response = await api.put("/v1/declarations", json={"graphs": {PIPELINE: g}})

    assert response.status_code == 400
    assert (await api.get(f"/v1/graphs/{PIPELINE}")).json()["metadata"]["version"] == "1.0.0"


async def test_deleting_an_agent_answers_204_and_takes_the_empty_directory(api, workspace):
    """빈 디렉토리는 함께 사라진다 — 운영자가 읽는 `204` 와 디스크가 같은 말을 한다 (#258)."""
    response = await api.delete(f"/v1/agents/{ALPHA}")

    assert response.status_code == 204 and response.content == b""
    assert not (workspace / "agents" / ALPHA).exists()


async def test_files_left_by_a_person_are_reported_not_deleted(api, workspace):
    directory = workspace / "agents" / ALPHA
    (directory / "notes.md").write_text("손으로 둔 파일\n", encoding="utf-8")

    response = await api.delete(f"/v1/agents/{ALPHA}")

    assert response.status_code == 200
    assert response.json() == {"retained": ["notes.md"]}
    assert (directory / "notes.md").exists()


# --- 노드 model override 의 왕복 ----------------------------------------------------


async def test_a_graph_read_back_carries_only_the_model_keys_it_set(api):
    """GET 응답이 미설정 키를 null 로 내면 "아래 계층 지우기" 가 된다.

    그 문서를 되돌려 쓰면 null provider 로 거절된다.
    """
    document = graph_doc(PIPELINE)
    document["spec"]["nodes"][0]["model"] = {"max_tokens": 1024, "circuit": None}
    key = await create(api, "graphs", document)

    body = (await api.get(f"/v1/graphs/{key}")).json()

    returned = body["spec"]["nodes"][0]["model"]
    assert returned == {"max_tokens": 1024, "circuit": None}
    assert ModelOverride.model_validate(returned).model_fields_set == {"max_tokens", "circuit"}


async def test_validate_with_a_misspelled_drafts_key_is_400_not_ok(api):
    """``graph`` 오타가 초안을 보지도 않고 ``ok`` 로 답하지 않는다."""
    response = await api.post("/v1/validate", json={"graph": [graph_doc("draft", agent=NOBODY)]})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002


async def test_declarations_with_a_misspelled_key_is_400(api):
    response = await api.put("/v1/declarations", json={"graph": {"x": graph_doc("x")}})

    assert response.status_code == 400


# --- 조회 응답 = 선언의 별칭 키 (#387) ------------------------------------------


async def test_get_agent_is_a_round_trippable_declaration(workspace):
    shutil.copytree(
        REPO_ROOT / "modules" / "memorysets" / "agent-longterm",
        workspace / "modules" / "memorysets" / "agent-longterm",
    )
    doc = agent_doc("rich")
    doc["spec"]["memory"] = {
        "spaces": [{"ref": "memorysets/agent-longterm@0.2.0", "as": "notes", "mode": "ro"}]
    }
    shutil.copytree(
        REPO_ROOT / "modules" / "decisionsets" / "research-triage",
        workspace / "modules" / "decisionsets" / "research-triage",
    )
    catalog = Catalog.under(workspace)
    author = Author(catalog=catalog, decision_providers={"jev": frozenset({"en"})})
    app = create_app(InMemoryRunStore(), catalog=catalog, author=author)
    doc["spec"]["decision"] = {
        "provider": "jev",
        "model": "jev-1.13",
        "sets": [{"ref": "decisionsets/research-triage@0.1.0", "as": "triage"}],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as api:
        key = await create(api, "agents", doc)
        served = (await api.get(f"/v1/agents/{key}")).json()
        assert (await api.put(f"/v1/agents/{key}", json=served)).status_code == 200
        again = (await api.get(f"/v1/agents/{key}")).json()

    assert served["apiVersion"] == "aaestro/v1" and "api_version" not in served
    assert served["spec"]["memory"]["spaces"][0]["as"] == "notes"
    assert served["spec"]["decision"]["sets"][0]["as"] == "triage"
    assert again == served


async def test_get_graph_is_a_round_trippable_declaration(api, workspace):
    key = await create(api, "graphs", graph_doc(PIPELINE))

    served = (await api.get(f"/v1/graphs/{key}")).json()

    assert served["apiVersion"] == "aaestro/v1" and "api_version" not in served
    assert (
        served["spec"]["edges"][0]["from"] == "START" and "source" not in served["spec"]["edges"][0]
    )
    assert served["spec"]["state"]["schema"] and "schema_ref" not in served["spec"]["state"]
    assert (await api.put(f"/v1/graphs/{key}", json=served)).status_code == 200
    assert (await api.get(f"/v1/graphs/{key}")).json() == served


async def test_get_graph_with_declared_state_fields_round_trips(api, workspace):
    document = graph_doc("fielded")
    document["spec"]["state"] = {"fields": {"query": {"type": "string", "required": True}}}
    key = await create(api, "graphs", document)

    served = (await api.get(f"/v1/graphs/{key}")).json()

    state = served["spec"]["state"]
    assert "fields" in state and "declared_fields" not in state
    assert (await api.put(f"/v1/graphs/{key}", json=served)).status_code == 200
    assert (await api.get(f"/v1/graphs/{key}")).json() == served


async def test_get_group_is_a_valid_declaration(api):
    served = (await api.get("/v1/groups/global")).json()

    assert served["apiVersion"] == "aaestro/v1" and "api_version" not in served
    # 그룹은 PUT 이 없다 — 같은 스키마가 응답을 그대로 다시 받는지로 왕복을 본다
    assert GroupManifest.model_validate(served).model_dump(mode="json", by_alias=True) == served


MATERIALS = {"files": {"Dockerfile": "FROM aaestro/agent-base:0.1.0", "src/agent.py": "X = 1"}}
LOCKED_ROUTES = {
    "put_declarations": ([], ("PUT", "/v1/declarations", {"graphs": {P: graph_doc(P)}}, 200)),
    "put_graph": ([], ("PUT", f"/v1/graphs/{P}", graph_doc(P), 200)),
    "delete_graph": (
        [("PUT", f"/v1/graphs/{P}", graph_doc(P))],
        ("DELETE", f"/v1/graphs/{P}", None, 204),
    ),
    "put_agent": ([], ("PUT", f"/v1/agents/{BETA}", agent_doc(BETA), 200)),
    "create_graph": ([], ("POST", "/v1/graphs", unnamed(graph_doc("q")), 201)),
    "create_agent": ([], ("POST", "/v1/agents", unnamed(agent_doc("q")), 201)),
    "delete_agent": (
        [("PUT", f"/v1/agents/{BETA}", agent_doc(BETA))],
        ("DELETE", f"/v1/agents/{BETA}", None, 204),
    ),
    "put_materials": ([], ("PUT", f"/v1/agents/{ALPHA}/materials", MATERIALS, 200)),
    "delete_materials": (
        [("PUT", f"/v1/agents/{ALPHA}/materials", MATERIALS)],
        ("DELETE", f"/v1/agents/{ALPHA}/materials", None, 204),
    ),
}


@pytest.fixture
async def api_with_materials(workspace):
    catalog = Catalog.under(workspace)
    author = Author(catalog=catalog, materials=InMemoryMaterialStore())
    app = create_app(InMemoryRunStore(), catalog=catalog, author=author)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as client:
        yield client


@pytest.mark.parametrize("route", list(LOCKED_ROUTES))
async def test_a_route_waiting_on_the_declaration_lock_does_not_stall_other_requests(
    api_with_materials, workspace, monkeypatch, route
):
    """선언 잠금을 기다리는 저장 · 삭제 라우트가 같은 앱의 다른 요청을 세우지 않는다 (#848).

    타이머 없이 순서를 직접 쥔다 — 잠금을 쥔다 → 요청을 띄운다 → 워커 스레드가 flock 에 닿는다
    → 그 사이 health 가 답한다 → 잠금을 푼다 → 요청이 끝난다. 이벤트 루프 스레드가 flock 을
    부르면 (to_thread 를 뺀 회귀) 대기하지 않고 바로 실패시켜 멈추지 않는다.
    """
    api = api_with_materials
    prepare, (method, url, body, expected) = LOCKED_ROUTES[route]
    # 갱신 라우트는 있는 키만 받는다 (#1133) — 낮은 버전으로 먼저 둔다
    write(workspace / "graphs" / f"{P}.yaml", graph_doc(P, "0.9.0"))
    write(workspace / "agents" / BETA / "manifest.yaml", agent_doc(BETA, "0.0.1"))
    for step_method, step_url, step_body in prepare:
        assert (await api.request(step_method, step_url, json=step_body)).status_code == 200

    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    at_lock = asyncio.Event()
    real_flock = fcntl.flock
    lock_fd = os.open(workspace / "graphs" / DECLARATION_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    real_flock(lock_fd, fcntl.LOCK_EX)

    def observed_flock(fd: int, operation: int) -> None:
        if threading.get_ident() == loop_thread:
            raise AssertionError("declaration lock awaited on the event loop thread")
        loop.call_soon_threadsafe(at_lock.set)
        real_flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", observed_flock)
    request = asyncio.create_task(api.request(method, url, json=body))
    reached = asyncio.create_task(at_lock.wait())
    try:
        await asyncio.wait(
            {request, reached}, timeout=HANG_GUARD_S, return_when=asyncio.FIRST_COMPLETED
        )
        assert reached.done(), f"{route} never waited on the lock off the loop"
        health = await asyncio.wait_for(api.get("/v1/health"), timeout=HANG_GUARD_S)
        assert health.status_code == 200
        assert not request.done()
    finally:
        os.close(lock_fd)  # 닫으면 잠금이 풀린다
        reached.cancel()
        # 실패 경로에서도 두 태스크를 거둔 뒤에 fixture 를 내린다
        _, unsettled = await asyncio.wait({request, reached}, timeout=HANG_GUARD_S)
        for task in unsettled:  # 잠금이 풀려 워커 스레드는 끝난다 — 남은 것은 끊고 거둔다
            task.cancel()
        await asyncio.gather(request, reached, return_exceptions=True)  # 끝난 것의 예외도 회수한다
    assert request.done(), f"{route} did not finish after the lock was released"
    assert request.result().status_code == expected


async def test_validate_runs_the_author_off_the_event_loop_thread(api, monkeypatch):
    """모듈 로드가 파일을 훑는다 — 서빙 루프에서 부르면 그동안 다른 요청이 선다."""
    seen: list[int] = []
    original = Author.validate

    def recording(self, *args, **kwargs):
        seen.append(threading.get_ident())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Author, "validate", recording)

    response = await api.post("/v1/validate", json={"graphs": [graph_doc("draft")]})

    assert response.status_code == 200
    assert seen and threading.get_ident() not in seen


# --- display_name (#1132) -------------------------------------------------------


def _named(document: dict, display_name: str) -> dict:
    return {**document, "metadata": {**document["metadata"], "display_name": display_name}}


async def test_put_display_name_is_saved_listed_and_fetched(api, workspace):
    beta = await create(api, "agents", _named(agent_doc(BETA), "리서처"))
    await create(api, "graphs", _named(graph_doc(PIPELINE, agent=beta), "연구 파이프라인"))

    agents = {i["name"]: i for i in (await api.get("/v1/agents")).json()["items"]}
    assert agents[beta]["display_name"] == "리서처"
    assert agents[ALPHA]["display_name"] is None
    graphs = (await api.get("/v1/graphs")).json()["items"]
    assert graphs[0]["display_name"] == "연구 파이프라인"
    fetched = (await api.get(f"/v1/agents/{beta}")).json()
    assert fetched["metadata"]["display_name"] == "리서처"
    # 한글이 \uXXXX 로 이스케이프되지 않고 그대로 쓰인다
    assert "리서처" in (workspace / "agents" / beta / "manifest.yaml").read_text(encoding="utf-8")


async def test_put_same_display_name_on_two_declarations_both_saved(api):
    keys = [await create(api, "agents", _named(agent_doc(n), "Writer")) for n in (BETA, GAMMA)]

    items = (await api.get("/v1/agents")).json()["items"]
    assert sorted(i["name"] for i in items if i["display_name"] == "Writer") == sorted(keys)


async def test_put_display_name_with_marker_characters_is_400_without_echo(api, workspace):
    response = await api.put(f"/v1/agents/{BETA}", json=_named(agent_doc(BETA), "[aaestro] x"))

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002
    assert "[aaestro] x" not in response.text
    assert not (workspace / "agents" / BETA).exists()


async def test_get_graph_display_name_in_single_fetch(api):
    key = await create(api, "graphs", _named(graph_doc(PIPELINE), "연구 파이프라인"))

    fetched = (await api.get(f"/v1/graphs/{key}")).json()

    assert fetched["metadata"]["display_name"] == "연구 파이프라인"


async def test_declarations_display_name_saved_and_kept(api, workspace):
    write(workspace / "graphs" / f"{PIPELINE}.yaml", graph_doc(PIPELINE))
    agent = _named(agent_doc(ALPHA, "0.2.0"), "리서처")
    graph = _named(graph_doc(PIPELINE, "1.1.0"), "파이프라인")
    graph["spec"]["nodes"][0]["agent"] = f"agents/{ALPHA}@0.2.0"

    response = await api.put(
        "/v1/declarations", json={"graphs": {PIPELINE: graph}, "agents": {ALPHA: agent}}
    )

    assert response.status_code == 200, response.text
    assert (await api.get(f"/v1/agents/{ALPHA}")).json()["metadata"]["display_name"] == "리서처"
    assert (await api.get(f"/v1/graphs/{PIPELINE}")).json()["metadata"][
        "display_name"
    ] == "파이프라인"
    assert "리서처" in (workspace / "agents" / ALPHA / "manifest.yaml").read_text(encoding="utf-8")


async def test_validate_draft_with_display_name_reports_ok_without_saving(api, workspace):
    draft = _named(graph_doc("draft"), "초안")

    response = await api.post("/v1/validate", json={"graphs": [draft]})

    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert not (workspace / "graphs" / "draft.yaml").exists()


async def test_put_graph_display_name_with_marker_characters_is_400_without_echo(api, workspace):
    response = await api.put("/v1/graphs/bad", json=_named(graph_doc("bad"), "<x> y"))

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.VAL_002
    assert "<x> y" not in response.text
    assert not (workspace / "graphs" / "bad.yaml").exists()


# --- 선언 키는 서버가 발급한다 (#1133) ------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "document"), [("graphs", graph_doc("chosen")), ("agents", agent_doc("chosen"))]
)
async def test_create_with_a_caller_chosen_key_is_400_without_echo(api, workspace, kind, document):
    response = await api.post(f"/v1/{kind}", json=document)

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == ErrorCode.VAL_002
    assert error["details"] == {"field": "metadata.name", "reason": "server_issued"}
    assert "chosen" not in response.text
    assert not list(workspace.rglob("chosen*"))


@pytest.mark.parametrize(
    ("url", "document", "path"),
    [
        (f"/v1/graphs/{PIPELINE}", graph_doc(PIPELINE), f"graphs/{PIPELINE}.yaml"),
        (f"/v1/agents/{BETA}", agent_doc(BETA), f"agents/{BETA}"),
    ],
)
async def test_put_of_an_unknown_key_is_404_and_writes_nothing(api, workspace, url, document, path):
    response = await api.put(url, json=document)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == ErrorCode.NF_001
    assert not (workspace / path).exists()


async def test_declarations_with_an_unknown_key_is_404_and_writes_nothing(api, workspace):
    response = await api.put(
        "/v1/declarations",
        json={
            "graphs": {PIPELINE: graph_doc(PIPELINE)},
            "agents": {ALPHA: agent_doc(ALPHA, "0.2.0")},
        },
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == ErrorCode.NF_001
    assert not (workspace / "graphs" / f"{PIPELINE}.yaml").exists()
    assert (await api.get(f"/v1/agents/{ALPHA}")).json()["metadata"]["version"] == "0.1.0"


async def test_two_concurrent_creates_both_succeed_with_different_keys(api, workspace):
    responses = await asyncio.gather(
        api.post("/v1/agents", json=unnamed(agent_doc("x"))),
        api.post("/v1/agents", json=unnamed(agent_doc("y"))),
    )

    assert [r.status_code for r in responses] == [201, 201]
    keys = {r.json()["name"] for r in responses}
    assert len(keys) == 2 and all(is_ulid(k) for k in keys)
    assert all((workspace / "agents" / k / "manifest.yaml").is_file() for k in keys)


async def test_a_create_whose_key_is_already_taken_fails_without_overwriting(
    api, workspace, monkeypatch
):
    key = "01jfz0000000000000000000aa"
    monkeypatch.setattr(control, "new_ulid", lambda: key)
    write(workspace / "graphs" / f"{key}.yaml", graph_doc(key))
    before = (workspace / "graphs" / f"{key}.yaml").read_bytes()

    response = await api.post("/v1/graphs", json=unnamed(graph_doc(PIPELINE, "2.0.0")))

    assert response.status_code == 503  # retryable — 다시 부르면 새 키다
    error = response.json()["error"]
    assert error["code"] == ErrorCode.STOR_003 and error["retryable"] is True
    assert key not in response.text
    assert (workspace / "graphs" / f"{key}.yaml").read_bytes() == before


@pytest.mark.parametrize("kind", ["graphs", "agents"])
async def test_a_create_body_over_the_cap_is_413(api, workspace, kind):
    head, tail = b'{"apiVersion": "', b'"}'
    body = head + b"a" * (CONTROL_PLANE_BODY_MAX_BYTES + 1 - len(head) - len(tail)) + tail

    response = await api.post(
        f"/v1/{kind}", content=body, headers={"content-type": "application/json"}
    )

    assert response.status_code == 413
    assert not list(workspace.glob(f"{kind}/*.yaml"))
