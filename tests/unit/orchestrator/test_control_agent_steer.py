"""Agent-targeted task listing and steering on the control plane (#937).

control plane 의 에이전트 단위 진행 중 태스크 조회 · 개입 라우트와 감사 줄.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.core.agent import SteerState, TaskSource
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from aaestro.runtime.tasks import (
    ReplicaRef,
    ReplicaTask,
    ReplicaTasks,
    SteerRecordLookup,
    TaskListing,
    TaskSteerReceipt,
)
from tests.fixtures.access import PEER, WORKER
from tests.fixtures.builders import make_task
from tests.fixtures.keys import ECHO
from tests.unit.orchestrator.test_control_channel import (  # noqa: F401 — registry 는 fixture
    CHANNEL,
    CONTROL,
    bearer,
    build,
    registry,
)
from tests.unit.orchestrator.test_control_steer import NODE, Stack, api_for, driving
from tests.unit.runtime.test_tasks import NOW, FakeClient, _echo, progress, record

SECRET = "SECRET-INSTRUCTION-TEXT"


def task(ref: str, *, deployment: str = "dep-a", replica: int = 0, **extra: Any) -> ReplicaTask:
    return ReplicaTask(
        ref=ref,
        task_id=f"t-{ref}",
        source=TaskSource.GRAPH,
        run_id="run-1",
        started_at=NOW,
        steerable=True,
        deployment_id=deployment,
        replica=replica,
        **extra,
    )


class FakeTasks:
    """ReplicaTasks 대역 — 무엇을 물었고 무엇을 보냈는지 기록한다."""

    def __init__(
        self,
        listings: dict[tuple[str, str], TaskListing | Exception] | None = None,
        *,
        supported: bool = True,
        listing: TaskListing | AaestroError | None = None,
        steer_error: AaestroError | None = None,
    ) -> None:
        self.steer_error = steer_error
        self.listings = listings or {}
        self.listing = listing or TaskListing(tasks=[], unreachable=[], agentd_outdated=[])
        self.supported = supported
        self.calls: list[tuple[Any, ...]] = []

    def deployed(self) -> list[tuple[str, str]]:
        return sorted(self.listings)

    async def list_tasks(self, agent: str, *, deployment: str | None = None) -> TaskListing:
        self.calls.append(("list", agent, deployment))
        answer = self.listings.get((deployment or "", agent), self.listing)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def steer(self, agent, ref, text, *, by, steer_id, deployment=None) -> TaskSteerReceipt:
        self.calls.append(("steer", agent, ref, text, by, steer_id, deployment))
        if self.steer_error is not None:
            raise self.steer_error
        return TaskSteerReceipt(
            task_id=f"t-{ref}", deployment_id="dep-a", replica=1, supported=self.supported
        )

    async def steer_record(self, agent, steer_id, *, deployment=None) -> SteerRecordLookup:
        self.calls.append(("record", agent, steer_id, deployment))
        return SteerRecordLookup(record=None, unreachable=[], agentd_outdated=[])


def one(*tasks_: ReplicaTask, unreachable: int = 0, outdated: int = 0) -> TaskListing:
    refs = [ReplicaRef(deployment_id="dep-a", replica=9, error_code="RT_002")]
    return TaskListing(
        tasks=list(tasks_), unreachable=refs * unreachable, agentd_outdated=refs * outdated
    )


def app_with(fake) -> Any:
    return api_for(create_app(InMemoryRunStore(), tasks=fake))


# --- task 생략 steer — 대상 고르기 ----------------------------------------------


async def test_steer_agent_single_task_without_task_reaches_that_ref():
    fake = FakeTasks(listing=one(task("r-1")))
    async with app_with(fake) as api:
        response = await api.post(f"/v1/agents/{ECHO}/steer", json={"text": "go", "by": "alice"})

    assert response.status_code == 202
    body = response.json()
    sent = [c for c in fake.calls if c[0] == "steer"]
    assert sent == [("steer", ECHO, "r-1", "go", "alice", body["steer_id"], None)]
    assert body == {
        "steer_id": body["steer_id"],
        "agent": ECHO,
        "deployment_id": "dep-a",
        "replica": 1,
        "ref": "r-1",
        "task_id": "t-r-1",
        "status": "queued",
    }


async def test_steer_agent_named_task_skips_listing():
    fake = FakeTasks(listing=one(task("r-1"), task("r-2")))
    async with app_with(fake) as api:
        response = await api.post(
            f"/v1/agents/{ECHO}/steer?deployment=dep-a", json={"text": "go", "task": "r-2"}
        )

    assert response.status_code == 202
    assert [c[0] for c in fake.calls] == ["steer"]
    assert fake.calls[0][2] == "r-2" and fake.calls[0][-1] == "dep-a"


async def test_steer_agent_many_tasks_returns_val_002_with_candidates():
    fake = FakeTasks(listing=one(task("r-1"), task("r-2", replica=1, node_id="bad\nnode")))
    with capture_logs() as logs:
        async with app_with(fake) as api:
            response = await api.post(f"/v1/agents/{ECHO}/steer", json={"text": SECRET})

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "VAL_002"
    assert error["details"]["tasks"] == [
        {
            "ref": "r-1",
            "task_id": "t-r-1",
            "source": "graph",
            "run_id": "run-1",
            "deployment_id": "dep-a",
            "replica": 0,
        },
        # 식별자 규칙을 어긴 agentd 문자열 (개행) 은 싣지 않는다
        {
            "ref": "r-2",
            "task_id": "t-r-2",
            "source": "graph",
            "run_id": "run-1",
            "deployment_id": "dep-a",
            "replica": 1,
        },
    ]
    assert (error["details"]["unreachable"], error["details"]["agentd_outdated"]) == (0, 0)
    assert error["details"]["reason"] == "ambiguous"
    assert "bad\nnode" not in response.text
    assert not [c for c in fake.calls if c[0] == "steer"]
    refused = [e for e in logs if e["event"] == "agent steer refused"]
    assert [(e["error_code"], e["agent"]) for e in refused] == [("VAL_002", ECHO)]
    assert SECRET not in str(logs)


async def test_steer_agent_no_task_returns_nf_001():
    fake = FakeTasks(listing=one())
    with capture_logs() as logs:
        async with app_with(fake) as api:
            response = await api.post(f"/v1/agents/{ECHO}/steer", json={"text": SECRET})

    assert (response.status_code, response.json()["error"]["code"]) == (404, "NF_001")
    assert [e["error_code"] for e in logs if e["event"] == "agent steer refused"] == ["NF_001"]
    assert SECRET not in str(logs)


@pytest.mark.parametrize("visible", [0, 1, 2])
@pytest.mark.parametrize("silent", [{"unreachable": 1}, {"outdated": 1}])
async def test_steer_agent_silent_replica_returns_replicas_unanswered(silent, visible):
    """보이는 태스크가 하나여도 답하지 않은 레플리카가 있으면 유일하다고 말할 수 없다."""
    fake = FakeTasks(listing=one(*(task(f"r-{i}") for i in range(visible)), **silent))
    async with app_with(fake) as api:
        response = await api.post(f"/v1/agents/{ECHO}/steer", json={"text": "go"})

    assert (response.status_code, response.json()["error"]["code"]) == (400, "VAL_002")
    details = response.json()["error"]["details"]
    assert details["unreachable"] + details["agentd_outdated"] == 1
    assert details["reason"] == "replicas_unanswered"
    assert not [c for c in fake.calls if c[0] == "steer"]


async def test_steer_agent_executor_without_steer_returns_501_unsupported():
    fake = FakeTasks(listing=one(task("r-1")), supported=False)
    with capture_logs() as logs:
        async with app_with(fake) as api:
            response = await api.post(f"/v1/agents/{ECHO}/steer", json={"text": "go"})

    assert (response.status_code, response.json()) == (501, {"status": "unsupported"})
    refused = [e for e in logs if e["event"] == "agent steer refused"]
    assert refused[0]["reason"] == "executor does not support steer"
    assert not [e for e in logs if e["event"] == "agent steer queued"]


# --- 감사 ------------------------------------------------------------------------


async def test_steer_agent_queued_logs_validated_fields_without_text():
    fake = FakeTasks(listing=one(task("r-1")))
    with capture_logs() as logs:
        async with app_with(fake) as api:
            response = await api.post(
                f"/v1/agents/{ECHO}/steer", json={"text": SECRET, "by": "alice"}
            )

    queued = [e for e in logs if e["event"] == "agent steer queued"]
    assert len(queued) == 1
    line = queued[0]
    assert line["log_level"] == "info"
    assert {k: line[k] for k in ("agent", "deployment_id", "replica", "ref", "task_id")} == {
        "agent": ECHO,
        "deployment_id": "dep-a",
        "replica": 1,
        "ref": "r-1",
        "task_id": "t-r-1",
    }
    assert (line["steer_id"], line["steered_by"], line["text_chars"]) == (
        response.json()["steer_id"],
        "alice",
        len(SECRET),
    )
    assert SECRET not in str(logs)


@pytest.mark.parametrize(
    ("path", "content", "reason"),
    [
        pytest.param(
            f"/v1/agents/{ECHO}/steer",
            b'{"text": "' + SECRET.encode() + b'", "nodes": "x"}',
            "request body failed schema validation",
            id="schema",
        ),
        pytest.param(
            f"/v1/agents/{ECHO}/steer",
            b'{"text": "' + SECRET.encode() + b'"',
            "request body is not valid json",
            id="broken-json",
        ),
        pytest.param(
            f"/v1/agents/{ECHO}/steer",
            b'{"text": "' + SECRET.encode() + b'", "by": "eve\\nforged=1"}',
            None,
            id="bad-by",
        ),
        pytest.param(
            f"/v1/agents/{ECHO}/steer",
            b'{"text": "' + SECRET.encode() + b'", "task": " padded"}',
            None,
            id="bad-task",
        ),
        pytest.param(
            f"/v1/agents/{ECHO}/steer?deployment=bad%0Adep",
            b'{"text": "' + SECRET.encode() + b'"}',
            None,
            id="bad-deployment",
        ),
        pytest.param(
            "/v1/agents/BAD%0Aname/steer",
            b'{"text": "' + SECRET.encode() + b'"}',
            "invalid name",
            id="bad-name",
        ),
    ],
)
async def test_steer_agent_refusal_logs_one_line_without_received_values(path, content, reason):
    fake = FakeTasks(listing=one(task("r-1")))
    with capture_logs() as logs:
        async with app_with(fake) as api:
            response = await api.post(
                path, content=content, headers={"content-type": "application/json"}
            )

    assert (response.status_code, response.json()["error"]["code"]) == (400, "VAL_002")
    refused = [e for e in logs if e["event"] == "agent steer refused"]
    assert len(refused) == 1, logs
    assert refused[0]["error_code"] == "VAL_002"
    if reason is not None:
        assert refused[0]["reason"] == reason
    for bad in (SECRET, "eve\nforged", " padded", "bad\ndep", "BAD\nname"):
        assert bad not in str(logs)
    assert "steered_by" not in refused[0] or refused[0]["steered_by"] == "operator"
    assert fake.calls == []


# --- 자격 ------------------------------------------------------------------------

ROUTES = [
    pytest.param("GET", "/v1/tasks", None, id="all-tasks"),
    pytest.param("GET", f"/v1/agents/{WORKER}/tasks", None, id="agent-tasks"),
    pytest.param("POST", f"/v1/agents/{WORKER}/steer", {"text": "go"}, id="steer"),
    pytest.param("GET", f"/v1/agents/{WORKER}/steers/s-1", None, id="record"),
]


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
@pytest.mark.parametrize("who", ["none", "identity", "ticket", "channel"])
async def test_agent_task_routes_refuse_non_operator_credentials(
    registry,  # noqa: F811 — test_control_channel 의 fixture
    method,
    path,
    body,
    who,
):
    fake = FakeTasks({("dep-a", WORKER): one(task("r-1"))}, listing=one(task("r-1")))
    app = build(registry, channel_token=CHANNEL, tasks=fake)
    async with api_for(app) as api:
        identity = registry.issue_identity(WORKER, "dep-1")
        credential = {
            "none": None,
            "identity": identity,
            "ticket": (
                await api.post(
                    "/v1/access/a2a/tickets", json={"callee": PEER}, headers=bearer(identity)
                )
            ).json()["ticket"],
            "channel": CHANNEL,
        }[who]
        headers = {} if credential is None else bearer(credential)
        response = await api.request(method, path, json=body, headers=headers)
        refused_calls = list(fake.calls)
        operator = await api.request(method, path, json=body, headers=bearer(CONTROL))

    assert response.status_code in (401, 403)
    # 같은 라우트가 운영자에게는 열린다 — 거절이 라우트 부재가 아니다
    assert operator.status_code in (200, 202)
    assert refused_calls == []
    assert fake.calls  # 운영자 요청은 대역에 닿는다 — 위의 빈 목록이 헛돌지 않게


# --- 목록 ------------------------------------------------------------------------


async def test_list_all_tasks_merges_deployments_and_agents_and_skips_a_failure():
    fake = FakeTasks(
        {
            ("dep-a", ECHO): one(task("r-1")),
            ("dep-b", ECHO): one(task("r-2", deployment="dep-b"), unreachable=1),
            ("dep-a", "writer"): one(task("r-3")),
            ("dep-b", "gone"): AaestroError(
                category=ErrorCategory.NOT_FOUND, code=ErrorCode.NF_001, message="not deployed"
            ),
        }
    )
    with capture_logs() as logs:
        async with app_with(fake) as api:
            response = await api.get("/v1/tasks")

    assert response.status_code == 200
    body = response.json()
    assert sorted((t["agent"], t["deployment_id"], t["ref"]) for t in body["tasks"]) == [
        (ECHO, "dep-a", "r-1"),
        (ECHO, "dep-b", "r-2"),
        ("writer", "dep-a", "r-3"),
    ]
    assert body["unreachable"] == [
        {"deployment_id": "dep-a", "replica": 9, "error_code": "RT_002", "agent": ECHO}
    ]
    assert body["agentd_outdated"] == []
    # 묻지 못한 쌍은 응답에도 남는다 — 코드만
    assert body["skipped"] == [{"agent": "gone", "deployment_id": "dep-b", "error_code": "NF_001"}]
    # 배포마다 따로 묻는다 — RT_010 이 나지 않게
    assert sorted(c[1:] for c in fake.calls) == sorted(
        [(ECHO, "dep-a"), (ECHO, "dep-b"), ("writer", "dep-a"), ("gone", "dep-b")]
    )
    skipped = [e for e in logs if e["event"] == "agent task listing skipped"]
    assert [(e["agent"], e["error_code"]) for e in skipped] == [("gone", "NF_001")]


async def test_list_all_tasks_without_deployments_is_empty():
    async with app_with(FakeTasks()) as api:
        response = await api.get("/v1/tasks")

    assert response.json() == {
        "tasks": [],
        "unreachable": [],
        "agentd_outdated": [],
        "skipped": [],
    }


async def test_list_agent_tasks_two_deployments_needs_selector():
    """실제 ReplicaTasks — 지목하지 않으면 RT_010 (409) 이 그대로, 지목하면 그 배포만."""
    launcher = await _echo("dep-a", "dep-b")
    for launched in launcher.replicas_of(ECHO):
        launched.client = FakeClient([progress(f"r-{launched.deployment}")])  # type: ignore[assignment]
    async with api_for(create_app(InMemoryRunStore(), tasks=ReplicaTasks(launcher))) as api:
        ambiguous = await api.get(f"/v1/agents/{ECHO}/tasks")
        chosen = await api.get(f"/v1/agents/{ECHO}/tasks?deployment=dep-b")

    assert (ambiguous.status_code, ambiguous.json()["error"]["code"]) == (409, "RT_010")
    assert chosen.status_code == 200
    assert chosen.json()["agent"] == ECHO
    assert [(t["ref"], t["deployment_id"]) for t in chosen.json()["tasks"]] == [
        ("r-dep-b", "dep-b")
    ]


async def test_steer_record_null_record_is_200():
    fake = FakeTasks()
    async with app_with(fake) as api:
        response = await api.get(f"/v1/agents/{ECHO}/steers/s-1?deployment=dep-a")

    assert response.status_code == 200
    assert response.json()["agent"] == ECHO and response.json()["record"] is None
    assert fake.calls == [("record", ECHO, "s-1", "dep-a")]


async def test_steer_record_returns_replica_record():
    launcher = await _echo("dep-a")
    (launched,) = launcher.replicas_of(ECHO)
    launched.client = FakeClient(records={"s-1": record("s-1")})  # type: ignore[assignment]
    async with api_for(create_app(InMemoryRunStore(), tasks=ReplicaTasks(launcher))) as api:
        response = await api.get(f"/v1/agents/{ECHO}/steers/s-1")

    assert response.status_code == 200
    assert response.json()["record"]["steer_id"] == "s-1"
    assert (response.json()["deployment_id"], response.json()["replica"]) == ("dep-a", 0)


# --- 배선: run steer 의 id 가 agentd 레코드의 키다 ---------------------------------


async def test_run_steer_id_is_the_agentd_record_id():
    """run steer 응답의 steer_id 로 레코드 라우트가 agentd 의 그 기록을 찾는다."""
    store = InMemoryRunStore()
    store.upsert(RunRecord(run_id="run-1", graph="g", mode="mission", status="running"))
    stack = Stack(store)
    launcher = await _echo("dep-a")
    (launched,) = launcher.replicas_of(ECHO)
    launched.client = stack.runtime.clients["planner"]  # type: ignore[assignment]
    await stack.api.aclose()
    stack.api = api_for(
        create_app(store, runs=driving(stack.runtime, store), tasks=ReplicaTasks(launcher))
    )
    answers: list[dict[str, Any]] = []

    async def steer_the_run() -> None:
        response = await stack.api.post("/v1/runs/run-1/steer", json={"text": "look at 2024"})
        answers.append(response.json())

    stack.tools.hook = steer_the_run
    try:
        await stack.runtime.invoke(NODE, make_task(task_id="t-1", run_id="run-1"))
        found = await stack.api.get(f"/v1/agents/{ECHO}/steers/{answers[0]['steer_id']}")
        missing = await stack.api.get(f"/v1/agents/{ECHO}/steers/never-sent")
    finally:
        await stack.aclose()

    assert found.status_code == 200, found.text
    found_record = found.json()["record"]
    assert found_record["steer_id"] == answers[0]["steer_id"]
    assert found_record["state"] == SteerState.APPLIED
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "NF_001")


def test_fake_tasks_matches_replica_tasks_surface():
    """대역이 실제 계약에서 멀어지면 위 테스트가 헛돈다 — 공개 메서드 이름을 맞춘다."""
    public = {n for n in dir(ReplicaTasks) if not n.startswith("_")}
    assert public <= {n for n in dir(FakeTasks) if not n.startswith("_")}
    assert asyncio.iscoroutinefunction(FakeTasks.steer)


async def test_direct_steer_id_is_the_agentd_record_id():
    """direct 스트림 steer 의 steer_id 로도 레코드 라우트가 agentd 의 그 기록을 찾는다."""
    from aaestro.runtime.direct import DirectDispatcher

    store = InMemoryRunStore()
    stack = Stack(store)
    launcher = await _echo("dep-a")
    (launched,) = launcher.replicas_of(ECHO)
    launched.client = stack.runtime.clients["planner"]  # type: ignore[assignment]
    await stack.api.aclose()
    stack.api = api_for(
        create_app(store, direct=DirectDispatcher(launcher), tasks=ReplicaTasks(launcher))
    )
    answers: list[dict[str, Any]] = []

    async def steer_the_direct_task() -> None:
        # 진행 중 태스크 목록에서 direct run id 를 얻는다 — 스트림 헤더는 아직 손에 없다
        (running,) = (await stack.api.get(f"/v1/agents/{ECHO}/tasks")).json()["tasks"]
        response = await stack.api.post(
            f"/v1/runs/{running['run_id']}/steer", json={"text": "look at 2024"}
        )
        answers.append(response.json())

    stack.tools.hook = steer_the_direct_task
    try:
        streamed = await stack.api.post(f"/v1/agents/{ECHO}/stream", json={"input": {}})
        found = await stack.api.get(f"/v1/agents/{ECHO}/steers/{answers[0]['steer_id']}")
    finally:
        await stack.aclose()

    assert streamed.status_code == 200, streamed.text
    assert answers[0]["status"] == "queued" and answers[0]["run_id"].startswith("direct-")
    assert found.status_code == 200, found.text
    assert found.json()["record"]["steer_id"] == answers[0]["steer_id"]
    assert found.json()["record"]["state"] == SteerState.APPLIED


async def test_steer_agent_chosen_target_refused_by_runtime_logs_the_target():
    """task 를 생략해 고른 대상은 runtime 이 거절해도 거절 줄에 남는다."""
    refusal = AaestroError(
        category=ErrorCategory.VALIDATION, code=ErrorCode.VAL_002, message="queue full"
    )
    fake = FakeTasks(listing=one(task("r-1", replica=2)), steer_error=refusal)
    with capture_logs() as logs:
        async with app_with(fake) as api:
            response = await api.post(f"/v1/agents/{ECHO}/steer", json={"text": SECRET})

    assert (response.status_code, response.json()["error"]["code"]) == (400, "VAL_002")
    (refused,) = [e for e in logs if e["event"] == "agent steer refused"]
    assert {k: refused.get(k) for k in ("ref", "deployment_id", "replica", "task_id")} == {
        "ref": "r-1",
        "deployment_id": "dep-a",
        "replica": 2,
        "task_id": "t-r-1",
    }
    assert SECRET not in str(logs)


async def test_list_all_tasks_unexpected_exception_is_skipped_as_internal_001():
    fake = FakeTasks(
        {
            ("dep-a", ECHO): one(task("r-1")),
            ("dep-b", "broken"): RuntimeError("secret detail"),
        }
    )
    with capture_logs() as logs:
        async with app_with(fake) as api:
            response = await api.get("/v1/tasks")

    assert response.status_code == 200
    body = response.json()
    assert [t["ref"] for t in body["tasks"]] == ["r-1"]
    assert body["skipped"] == [
        {"agent": "broken", "deployment_id": "dep-b", "error_code": "INTERNAL_001"}
    ]
    (skipped,) = [e for e in logs if e["event"] == "agent task listing skipped"]
    assert skipped["exception_type"] == "RuntimeError"
    assert "secret detail" not in str(logs) and "secret detail" not in response.text


async def test_task_listings_null_a_last_tool_that_breaks_the_identifier_rule():
    """agentd 가 준 last_tool 이 규칙을 어기면 두 목록 라우트 모두 null 로 낸다 — 목록은 남는다."""
    from aaestro.runtime.control import ControlClient

    progress_body = {
        **progress("r-1").model_dump(mode="json"),
        "last_tool": "bad\nforged",
    }
    transport = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"tasks": [progress_body]})
        )
    )
    launcher = await _echo("dep-a")
    (launched,) = launcher.replicas_of(ECHO)
    launched.client = ControlClient(  # type: ignore[assignment]
        f"http://{ECHO}", agent=ECHO, token="t", client=transport
    )
    try:
        async with api_for(create_app(InMemoryRunStore(), tasks=ReplicaTasks(launcher))) as api:
            per_agent = await api.get(f"/v1/agents/{ECHO}/tasks")
            everything = await api.get("/v1/tasks")
    finally:
        await transport.aclose()

    for response in (per_agent, everything):
        assert response.status_code == 200, response.text
        (listed,) = response.json()["tasks"]
        assert (listed["ref"], listed["last_tool"]) == ("r-1", None)
        assert "forged" not in response.text
