"""Run scope spaces through the Memory Service — the ``X-Aaestro-Run`` header (#609).

실제 레지스트리 + run 저장소 + control plane 권한 라우트 + Memory Service 를 ASGI 로 잇는다.
헤더는 run 을 고르는 선택자이고, 닿는지는 레지스트리가 run 기록으로 판정한다 (#608).
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import structlog

from aaestro.access.baselines import MemoryBaseline
from aaestro.access.client import AccessClient, DecisionSource
from aaestro.access.model import MAX_TARGET_CHARS, ResourceKind
from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.config import load_config
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.memory.bootstrap import build_deployment
from aaestro.memory.client import MEMORY_RUN_HEADER, HttpMemoryAccess
from aaestro.modules.memoryset import MemoryKind, RecallSpec
from aaestro.orchestrator.control import create_app as control_app
from aaestro.orchestrator.run import RunManager, RunStatus
from aaestro.orchestrator.runstore import InheritedSpace, InMemoryRunStore, RunRecord
from tests.fixtures.keys import FEED_MONITOR, PLANNER, RESEARCH_PIPELINE, RESEARCHER, WRITER
from tests.fixtures.topologies import make_mission
from tests.fixtures.waiting import until

REPO_ROOT = Path(__file__).resolve().parents[3]
# 기본 경로가 파일이라 (#329) 테스트끼리 저장소를 공유하지 않게 in-memory 로 명시한다
IN_MEMORY = {"AAESTRO_MEMORY__PATH": '":memory:"'}  # 값은 YAML 로 읽혀 따옴표가 필요하다
ENFORCER = "enforcer-token"
GRAPH = RESEARCH_PIPELINE
SCRATCH = {"ref": "memorysets/run-scratch@0.2.0", "as": "scratch"}
RUN = "run-1"


@dataclass
class InRun:
    """한 태스크의 run 을 매 호출 인자로 싣는 래퍼 — 클라이언트는 run 을 쥐지 않는다 (#610)."""

    access: HttpMemoryAccess
    run_id: str | None

    async def append(self, space: str, **kwargs):
        return await self.access.append(space, run_id=self.run_id, **kwargs)

    async def search(self, query: str, **kwargs):
        return await self.access.search(query, run_id=self.run_id, **kwargs)

    async def read(self, space: str, **kwargs):
        return await self.access.read(space, run_id=self.run_id, **kwargs)

    async def latest(self, space: str, entry_id: str):
        return await self.access.latest(space, entry_id, run_id=self.run_id)

    async def spaces(self):
        return await self.access.spaces(run_id=self.run_id)


class Stack:
    def __init__(self, root: Path = REPO_ROOT) -> None:
        catalog = Catalog.under(root)
        self.runs = InMemoryRunStore()
        self.manager = RunManager(store=self.runs)
        self.registry = AccessRegistry(
            store=InMemoryAccessStore(),
            catalog=catalog,
            baselines={ResourceKind.MEMORY: MemoryBaseline(catalog, runs=self.runs)},
            declarations_poll_s=0.0,
            runs=self.runs,
        )
        self.registry_down = False
        asgi = httpx.ASGITransport(
            app=control_app(
                self.runs,
                catalog=catalog,
                token="control-token",
                access=self.registry,
                enforcer_token=ENFORCER,
            )
        )

        async def to_registry(request: httpx.Request) -> httpx.Response:
            if self.registry_down:
                raise httpx.ConnectError("control plane is down")
            return await asgi.handle_async_request(request)

        self.client = AccessClient(
            base_url="http://cp",
            enforcer_token=ENFORCER,
            component="memory",
            http=httpx.AsyncClient(
                transport=httpx.MockTransport(to_registry), base_url="http://cp"
            ),
            feed_wait_s=0.2,
            recheck_s=0.05,
        )
        config = load_config("dev", config_dir=REPO_ROOT / "configs", environ=IN_MEMORY)
        self.memory = build_deployment(config, root=root, access=self.client)
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.memory.app), base_url="http://memory"
        )

    def start(self, run_id: str = RUN) -> str:
        self.manager.acquire(make_mission(memory={"spaces": [SCRATCH]}), run_id=run_id)
        return run_id

    def agent(self, name: str, *, run_id: str | None = RUN, graph: str = GRAPH) -> InRun:
        credential = self.registry.issue_identity(name, f"dep-{name}-{graph}", graph=graph)
        access = HttpMemoryAccess(base_url="http://memory", token=credential, client=self.http)
        return InRun(access, run_id)

    async def settled(self) -> None:
        await until(lambda: self.client._version == self.registry.version())  # noqa: SLF001


@contextlib.asynccontextmanager
async def watched(root: Path = REPO_ROOT):
    found = Stack(root)
    watching = asyncio.create_task(found.client.watch())
    try:
        yield found
    finally:
        watching.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watching
        await found.client.aclose()


@pytest.fixture
async def stack():
    async with watched() as found:
        yield found


def fact(content: str = "run 안의 관찰") -> dict:
    return {"kind": MemoryKind.FACT, "content": content}


async def refused(call) -> AaestroError:
    with pytest.raises(AaestroError) as exc_info:
        await call
    return exc_info.value


# --- 완료 조건 1 — 진행 중 run ----------------------------------------------------


async def test_a_node_agent_appends_and_searches_its_live_runs_space(stack):
    stack.start()
    await stack.settled()
    planner = stack.agent(PLANNER)

    stored = await planner.append("run::scratch", **fact())
    await planner.search(
        "관찰", spaces=["run::scratch"]
    )  # 색인은 비동기라 결과가 아니라 허용을 본다

    assert stored.space == f"run:{RUN}:scratch"
    assert stored.source.run_id == RUN, "출처의 run 은 레지스트리가 참여를 인정한 run 이다"
    assert any(s["space"] == "run::scratch" and s["mode"] == "rw" for s in await planner.spaces())


async def test_without_the_header_the_run_space_is_not_declared(stack):
    stack.start()
    await stack.settled()

    error = await refused(stack.agent(PLANNER, run_id=None).append("run::scratch", **fact()))

    assert error.code == ErrorCode.MEM_001


async def test_latest_reaches_a_live_runs_space(stack):
    stack.start()
    await stack.settled()
    planner = stack.agent(PLANNER)
    stored = await planner.append("run::scratch", **fact())

    found = await planner.latest("run::scratch", stored.entry_id)

    assert found is not None and found.entry_id == stored.entry_id


async def test_a_revoked_run_space_is_refused_while_local_spaces_still_search(stack):
    stack.start()
    planner = stack.agent(PLANNER)
    stack.registry.revoke(PLANNER, ResourceKind.MEMORY, f"run:{RUN}:scratch", reason="incident")
    await stack.settled()

    error = await refused(planner.search("관찰", spaces=["run::scratch", "local::longterm"]))
    assert error.code == ErrorCode.MEM_001
    assert error.details["memory_space"] == "run::scratch"
    await planner.search("관찰", spaces=["local::longterm"])
    await planner.search("관찰")  # 지정하지 않으면 회수된 run space 만 건너뛴다
    assert {s["space"] for s in await planner.spaces()} >= {"local::longterm"}
    assert "run::scratch" not in {s["space"] for s in await planner.spaces()}


async def test_another_graphs_run_alias_does_not_shadow_a_group_space(tmp_path):
    """후보는 이 run 의 스냅샷뿐이다 — 무관한 그래프가 같은 이름의 run 별칭을 선언해도 그룹 space 가
    가려지지 않는다 (run > group 우선순위는 이 run 이 실제로 선언한 별칭에만 적용된다)."""
    for name in ("agents", "graphs", "groups", "modules"):
        shutil.copytree(REPO_ROOT / name, tmp_path / name, symlinks=True)
    other = (REPO_ROOT / "graphs" / f"{FEED_MONITOR}.yaml").read_text(encoding="utf-8")
    (tmp_path / "graphs" / "other.yaml").write_text(
        other.replace("name: feed-monitor", "name: other").replace("as: scratch", "as: knowledge"),
        encoding="utf-8",
    )
    async with watched(tmp_path) as stack:
        stack.start()
        await stack.settled()

        await stack.agent(PLANNER).read("group::knowledge")


async def test_a_node_of_a_run_without_run_spaces_keeps_the_run_as_provenance(stack):
    stack.manager.acquire(make_mission(), run_id="run-2")  # run space 를 선언하지 않은 그래프
    await stack.settled()

    node = await stack.agent(PLANNER, run_id="run-2").append("local::longterm", **fact())
    outsider = await stack.agent(WRITER, run_id="run-2").append("local::longterm", **fact())

    assert node.source.run_id == "run-2"
    assert outsider.source.run_id is None


async def test_an_unknown_credential_has_no_run(stack):
    stack.start()
    await stack.settled()

    node, spaces, _, _ = await stack.client.run_participation("made-up", RUN)

    assert (node, spaces) == (False, {})


async def test_a_malformed_run_space_from_the_registry_closes_to_refusal(stack, monkeypatch):
    """레지스트리 답의 ref 모양이 틀리면 그 별칭만 후보에서 빠진다 — 500 이 아니라 MEM_001."""
    stack.start()
    await stack.settled()

    async def broken(credential: str, run_id: str):
        return True, {"scratch": "not a module ref"}, (), DecisionSource.FRESH

    monkeypatch.setattr(stack.client, "run_participation", broken)
    planner = stack.agent(PLANNER)

    assert (await refused(planner.append("run::scratch", **fact()))).code == ErrorCode.MEM_001
    stored = await planner.append("local::longterm", **fact())
    assert stored.source.run_id == RUN, "출처의 run 은 노드 답대로 남는다"


# --- 완료 조건 2 — 끝난 run 은 읽기 전용 --------------------------------------------


async def test_an_ended_runs_space_refuses_writes_and_keeps_reads(stack):
    stack.start()
    await stack.settled()
    planner = stack.agent(PLANNER)
    stored = await planner.append("run::scratch", **fact())

    stack.manager.release(RUN, RunStatus.COMPLETED)
    await stack.settled()

    assert (await refused(planner.append("run::scratch", **fact("b")))).code == ErrorCode.MEM_001
    assert [e.entry_id for e in await planner.read("run::scratch")] == [stored.entry_id]
    await planner.search("관찰", spaces=["run::scratch"])
    modes = {s["space"]: s["mode"] for s in await planner.spaces()}
    assert modes["run::scratch"] == "ro"


# --- 완료 조건 3 — 참여자가 아닌 신원 ------------------------------------------------


async def test_an_agent_that_is_not_a_node_is_refused(stack):
    stack.start()
    await stack.settled()
    writer = stack.agent(WRITER)  # make_mission 의 노드는 planner · researcher 뿐이다

    assert (await refused(writer.append("run::scratch", **fact()))).code == ErrorCode.MEM_001
    assert (await refused(writer.read("run::scratch"))).code == ErrorCode.MEM_001
    assert "run::scratch" not in {s["space"] for s in await writer.spaces()}


async def test_a_non_participant_cannot_stamp_the_run_on_its_own_memory(stack):
    """헤더는 주장이다 — 참여가 확인되지 않으면 출처에 run 이 실리지 않는다 (09 Entry Rules 4)."""
    stack.start()
    await stack.settled()

    stored = await stack.agent(WRITER).append("local::longterm", **fact())

    assert stored.source.run_id is None


async def test_a_direct_run_header_is_not_looked_up(stack, monkeypatch):
    """``direct-`` 헤더는 레지스트리에 묻지 않는다 — run 캐시가 direct 마다 자라지 않게 (#610)."""
    asked: list[str] = []

    async def counted(credential: str, run_id: str):
        asked.append(run_id)
        return False, {}, {}, DecisionSource.FRESH

    monkeypatch.setattr(stack.client, "run_participation", counted)
    credential = stack.registry.issue_identity(PLANNER, "dep-planner-direct", graph=GRAPH)

    response = await stack.http.get(
        "/v1/spaces",
        headers={"authorization": f"Bearer {credential}", MEMORY_RUN_HEADER: "direct-7"},
    )

    assert response.status_code == 200
    assert asked == []


async def test_an_identity_deployed_for_another_graph_is_refused(stack):
    stack.start()
    await stack.settled()
    other = stack.agent(PLANNER, graph=FEED_MONITOR)

    assert (await refused(other.append("run::scratch", **fact()))).code == ErrorCode.MEM_001


async def test_a_direct_run_has_no_run_space(stack):
    stack.runs.upsert(
        RunRecord(
            run_id="direct-1",
            graph=GRAPH,
            mode="mission",
            status="running",
            memory_spaces={"scratch": SCRATCH["ref"]},
            agents=(PLANNER,),
        )
    )
    await stack.settled()
    planner = stack.agent(PLANNER, run_id="direct-1")

    assert (await refused(planner.append("run::scratch", **fact()))).code == ErrorCode.MEM_001
    stored = await planner.append("local::longterm", **fact())
    assert stored.source.run_id is None


async def test_an_unknown_run_is_refused(stack):
    await stack.settled()

    error = await refused(stack.agent(PLANNER, run_id="never-ran").read("run::scratch"))

    assert error.code == ErrorCode.MEM_001


# --- 완료 조건 4 — 레지스트리 장애 ----------------------------------------------------


async def test_while_the_registry_is_down_an_uncached_run_space_is_refused(stack):
    stack.start()
    planner = stack.agent(PLANNER)
    await stack.settled()
    await planner.read("local::longterm")  # 신원이 캐시된다 — run space 판정은 아직 없다

    stack.registry_down = True
    await until(lambda: not stack.client._feed_alive)  # noqa: SLF001
    await asyncio.sleep(0.1)

    assert (await refused(planner.append("run::scratch", **fact()))).code == ErrorCode.ACC_002


# --- 완료 조건 5 — 신원이 헤더 · 본문보다 먼저 ------------------------------------------


@pytest.mark.parametrize("header", [None, RUN, " bad\n"])
async def test_without_identity_the_header_and_body_do_not_matter(stack, header):
    headers = {"content-type": "application/json"}
    if header is not None:
        headers[MEMORY_RUN_HEADER] = header

    response = await stack.http.post("/v1/append", content=b"{not json", headers=headers)

    assert response.status_code == 401
    assert response.json()["code"] == ErrorCode.MEM_001


async def test_a_malformed_header_is_val_002_without_the_value(stack):
    credential = stack.registry.issue_identity(PLANNER, "dep-1", graph=GRAPH)

    response = await stack.http.post(
        "/v1/read",
        json={"space": "local::longterm"},
        headers={"authorization": f"Bearer {credential}", MEMORY_RUN_HEADER: "%20run-1"},
    )

    assert response.status_code == 400
    body = response.json()
    assert body["code"] == ErrorCode.VAL_002
    assert body["details"] == {"field": MEMORY_RUN_HEADER, "reason": "surrounding_whitespace"}
    assert "run-1" not in response.text


@pytest.mark.parametrize("header", ["%", "%G1", "%FF", "%41", "%ed%95%9c", "한글", "run 1"])
async def test_a_header_that_is_not_canonical_percent_encoding_is_val_002_without_the_value(
    stack, header
):
    credential = stack.registry.issue_identity(PLANNER, "dep-1", graph=GRAPH)

    response = await stack.http.post(
        "/v1/read",
        json={"space": "local::longterm"},
        headers={
            "authorization": f"Bearer {credential}",
            MEMORY_RUN_HEADER.encode(): header.encode(),
        },
    )

    assert response.status_code == 400
    body = response.json()
    assert body["code"] == ErrorCode.VAL_002
    assert body["details"] == {"field": MEMORY_RUN_HEADER, "reason": "not_percent_encoded"}
    assert header not in response.text


async def test_a_non_ascii_run_id_round_trips_through_search_recall_and_append(stack):
    run = "실행" * 64  # 128자 — 퍼센트 인코딩하면 헤더가 1.5 KiB 가 된다
    stack.start(run)
    await stack.settled()
    planner = stack.agent(PLANNER, run_id=run)

    stored = await planner.append("run::scratch", **fact())
    assert stack.memory.indexer.drain() > 0  # 색인은 비동기다 — 큐를 비워 검색되게 한다
    found = await planner.search("관찰", spaces=["run::scratch"])
    recalled = await planner.access.recall_for_task(
        "관찰", policy=RecallSpec(min_score=0.0), run_id=run
    )
    assert [hit.space for hit in found] == ["run::scratch"]
    assert "run 안의 관찰" in recalled

    assert stored.space == f"run:{run}:scratch"
    assert stored.source.run_id == run


# --- 토큰 모드 — 헤더를 무시한다 (09 Access Enforcement 8) -----------------------------


async def test_token_mode_ignores_a_valid_header_and_still_checks_its_form():
    from aaestro.memory.http import TokenRegistry, create_app
    from aaestro.memory.index import IndexRegistry
    from aaestro.memory.recall import Recall
    from aaestro.memory.service import MemoryService, build_token
    from aaestro.memory.store import SqliteMemoryStore

    store = SqliteMemoryStore()
    service = MemoryService(store=store)
    tokens = TokenRegistry()
    secret = tokens.issue(
        build_token(agent=RESEARCHER, group=None, local=[("longterm", RESEARCHER)])
    )
    indexer = IndexRegistry()
    app = create_app(service, Recall(indexes=indexer.indexes, store=store), tokens)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://memory")
    try:
        stored = await HttpMemoryAccess(base_url="http://memory", token=secret, client=http).append(
            "local::longterm", run_id=RUN, **fact()
        )
        assert stored.source.run_id is None, "토큰 모드의 토큰은 run 을 모른다"

        error = await refused(
            HttpMemoryAccess(base_url="http://memory", token=secret, client=http).read(
                "local::longterm", run_id="bad\nrun"
            )
        )
        assert error.code == ErrorCode.VAL_002
        assert service.audit_log[-1]["op"] == "read"
        assert service.audit_log[-1]["status"] == "failed"

        # 연산이 아닌 경로 (spaces) 는 원래 감사 줄을 남기지 않는다 — 09 op 어휘 밖의 값 금지
        before = len(service.audit_log)
        response = await http.get(
            "/v1/spaces",
            headers={"authorization": f"Bearer {secret}", MEMORY_RUN_HEADER: ""},
        )
        assert response.status_code == 400
        assert len(service.audit_log) == before
    finally:
        store.close()


# --- fork 가 이어받은 run space (#365) --------------------------------------------

FORK = "fork-1"
SOURCE_SPACE = f"run:{RUN}:scratch"


def fork_of(stack: Stack, source: str = RUN, run_id: str = FORK) -> str:
    """원본의 ``scratch`` 를 ``run:run-1:scratch`` 로 잇고 자기 ``scratch`` 도 선언한 fork 기록."""
    stack.runs.create(
        RunRecord(
            run_id=run_id,
            graph=GRAPH,
            mode="mission",
            status="running",
            memory_spaces={"scratch": SCRATCH["ref"]},
            agents=(PLANNER, RESEARCHER),
        ),
        inherited=[InheritedSpace(run_id, source, "scratch", f"run:{source}:scratch")],
    )
    return run_id


async def test_a_fork_node_reads_the_source_space_by_its_run(stack):
    stack.start()
    await stack.settled()
    stored = await stack.agent(PLANNER).append("run::scratch", **fact("원본의 관찰"))
    stack.manager.release(RUN, RunStatus.COMPLETED)
    fork_of(stack)
    await stack.settled()
    forked = stack.agent(PLANNER, run_id=FORK)

    found = await forked.read("run:run-1:scratch")

    assert [e.entry_id for e in found] == [stored.entry_id]
    assert found[0].space == SOURCE_SPACE, "상속 참조는 원본 space id 로 풀린다"
    modes = {s["space"]: s["mode"] for s in await forked.spaces()}
    assert modes == {**modes, "run:run-1:scratch": "ro", "run::scratch": "rw"}


async def test_an_inherited_space_stays_read_only_even_when_the_registry_allows_rw(stack):
    """원본이 진행 중이고 같은 신원이 원본의 노드이기도 하면 레지스트리는 rw 를 준다 —
    Memory Service 가 fork 쪽에서는 읽기로 묻고 읽기로 담는다."""
    stack.start()
    fork_of(stack)
    await stack.settled()
    forked = stack.agent(PLANNER, run_id=FORK)

    error = await refused(forked.append("run:run-1:scratch", **fact()))

    assert error.code == ErrorCode.MEM_001
    assert {s["space"]: s["mode"] for s in await forked.spaces()}["run:run-1:scratch"] == "ro"
    # 원본 run 에서는 여전히 쓴다 — 강등은 fork 쪽 참조에만
    assert (await stack.agent(PLANNER).append("run::scratch", **fact())).space == SOURCE_SPACE


async def test_a_fork_reads_what_the_source_writes_after_the_fork(stack):
    """시점 필터는 없다 — fork 뒤에 원본 run 이 쓴 기억도 상속 참조로 읽힌다 (의도된 동작)."""
    stack.start()
    fork_of(stack)
    await stack.settled()
    later = await stack.agent(PLANNER).append("run::scratch", **fact("fork 뒤의 관찰"))

    found = await stack.agent(PLANNER, run_id=FORK).read("run:run-1:scratch")

    assert later.entry_id in [e.entry_id for e in found]


async def test_a_fork_writes_its_own_space_with_the_fork_as_provenance(stack):
    stack.start()
    stack.manager.release(RUN, RunStatus.COMPLETED)
    fork_of(stack)
    await stack.settled()

    stored = await stack.agent(PLANNER, run_id=FORK).append("run::scratch", **fact())

    assert stored.space == f"run:{FORK}:scratch"
    assert stored.source.run_id == FORK


async def test_a_search_without_aliases_covers_the_inherited_space(stack):
    """별칭을 지정하지 않은 검색은 토큰의 space 전부를 본다 — 상속 space 도 그 안에 든다.

    색인은 이 스택에서 비동기라 결과가 아니라 검색이 본 space (감사 줄) 를 본다.
    """
    stack.start()
    stack.manager.release(RUN, RunStatus.COMPLETED)
    fork_of(stack)
    await stack.settled()

    with structlog.testing.capture_logs() as logs:
        await stack.agent(PLANNER, run_id=FORK).search("관찰")

    searched = {
        line["memory_space"]
        for line in logs
        if line["event"] == "memory access" and line.get("op") == "search"
    }
    assert {"run::scratch", "run:run-1:scratch"} <= searched


async def test_a_fork_without_inherited_rows_does_not_see_the_source(stack):
    stack.start()
    stack.manager.release(RUN, RunStatus.COMPLETED)
    stack.runs.create(
        RunRecord(
            run_id=FORK,
            graph=GRAPH,
            mode="mission",
            status="running",
            memory_spaces={"scratch": SCRATCH["ref"]},
            agents=(PLANNER,),
        )
    )
    await stack.settled()
    forked = stack.agent(PLANNER, run_id=FORK)

    assert (await refused(forked.read("run:run-1:scratch"))).code == ErrorCode.MEM_001
    assert "run:run-1:scratch" not in {s["space"] for s in await forked.spaces()}


async def test_an_inherited_space_past_the_length_rule_from_the_registry_is_left_out(
    stack, monkeypatch
):
    """레지스트리 답의 space id 가 길이 규칙을 넘으면 그 행만 뺀다 — 미선언과 같은 MEM_001."""
    stack.start()
    await stack.settled()
    long_alias = "a" * MAX_TARGET_CHARS

    async def answered(credential: str, run_id: str):
        return True, {}, ((RUN, long_alias), (RUN, "scratch")), DecisionSource.FRESH

    monkeypatch.setattr(stack.client, "run_participation", answered)
    forked = stack.agent(PLANNER, run_id=FORK)

    with structlog.testing.capture_logs() as logs:
        listed = {s["space"] for s in await forked.spaces()}
    # 판정 직전 (narrow) 도 같은 길이를 거르므로, 여기서 뺐다는 것은 이 줄만 말해 준다
    skipped = [e["skipped"] for e in logs if e["event"].startswith("inherited run spaces from")]
    assert skipped == [1]
    assert f"run:{RUN}:{long_alias}" not in listed
    assert f"run:{RUN}:scratch" in listed, "유효한 행까지 빠졌다"
