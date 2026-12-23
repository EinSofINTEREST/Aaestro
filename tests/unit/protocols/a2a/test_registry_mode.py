"""A2A calls authorized by the registry on every request (#281).

실제 SDK 경로로 왕복시키고, 표 발급·확인은 **실제 control plane 권한 라우트**를 ASGI 로 부른다.
저장소의 `research-pipeline` 은 researcher → planner 만 선언한다.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from pathlib import Path

import httpx
import pytest

from aaestro.access.baselines import A2ABaseline, MemoryBaseline
from aaestro.access.client import AccessClient
from aaestro.access.model import ResourceKind
from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.core.agent import TaskKey, TaskResult
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.orchestrator.control import create_app as control_app
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from aaestro.protocols.a2a.allowlist import Allowlist, Edge, issue_token
from aaestro.protocols.a2a.client import A2AClient, A2AServer
from aaestro.protocols.a2a.server import InboundGuard
from aaestro.protocols.a2a.tickets import TicketSource
from tests.fixtures.builders import make_task
from tests.fixtures.waiting import until
from tests.unit.protocols.a2a.test_sdk import serve, transport_to

REPO_ROOT = Path(__file__).resolve().parents[4]
GRAPH = "research-pipeline"
ENFORCER = "enforcer-token"
IN_RUN = "run-0001"
OTHER_RUN = "run-other"


class Stack:
    def __init__(self) -> None:
        catalog = Catalog.under(REPO_ROOT)
        store = InMemoryAccessStore()
        # run 참여 판정 (#765) — planner · researcher 가 노드인 run 과 planner 만의 run
        self.runs = InMemoryRunStore()
        for run_id, agents in ((IN_RUN, ("planner", "researcher")), (OTHER_RUN, ("planner",))):
            self.runs.upsert(
                RunRecord(
                    run_id=run_id, graph=GRAPH, mode="mission", status="running", agents=agents
                )
            )
        self.registry = AccessRegistry(
            store=store,
            catalog=catalog,
            baselines={
                ResourceKind.A2A: A2ABaseline(catalog, store),
                ResourceKind.MEMORY: MemoryBaseline(catalog, runs=self.runs),
            },
            runs=self.runs,
        )
        self.credentials = {
            name: self.registry.issue_identity(name, "dep-1", graph=GRAPH)
            for name in ("planner", "researcher", "writer")
        }
        control = control_app(
            InMemoryRunStore(),
            catalog=catalog,
            token="control",
            access=self.registry,
            enforcer_token=ENFORCER,
        )
        self.control = httpx.ASGITransport(app=control)
        self.seen: list[dict[str, str]] = []
        self.verifier = AccessClient(
            base_url="http://cp",
            enforcer_token=self.credentials["planner"],
            component="a2a",
            http=self._http(),
            feed_wait_s=0.2,
        )
        guard = InboundGuard(
            server=A2AServer(agent="planner", allowlist=_allowlist()), verifier=self.verifier
        )
        self.guard = guard

        self.callers: list[str | None] = []
        self.keys: list[TaskKey] = []
        self.in_run: list[bool] = []
        self.memory_runs: list[str | None] = []

        async def handle(task):
            self.callers.append(task.caller)
            self.in_run.append(task.caller_in_run)
            self.memory_runs.append(task.memory_run_id)
            self.keys.append(task.key)
            return TaskResult.completed(task, output={"plan": "ok"})

        self.planner = serve(guard, handle)

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.control, base_url="http://cp")

    def caller(self, agent: str = "researcher", *, tickets: object | None = None) -> A2AClient:
        transport = transport_to(self.planner)
        transport.agent = agent
        return A2AClient(
            agent=agent,
            allowlist=_allowlist(),
            transport=transport,
            tickets=tickets
            or TicketSource(
                agent=agent,
                base_url="http://cp",
                credential=self.credentials[agent],
                http=self._http(),
            ),
        )


def _allowlist() -> Allowlist:
    # 레지스트리 모드의 allowlist 는 호출자 쪽 편의 검사 — 서명 키는 쓰이지 않는다
    return Allowlist(
        edges=frozenset({Edge("researcher", "planner"), Edge("writer", "planner")}),
        secret=secrets.token_bytes(16),
    )


@pytest.fixture
async def stack():
    found = Stack()
    watching = asyncio.create_task(found.verifier.watch())
    try:
        yield found
    finally:
        watching.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watching


async def refused(call) -> AaestroError:
    with pytest.raises(AaestroError) as exc_info:
        await call
    return exc_info.value


async def settled(stack: Stack) -> None:
    await until(lambda: stack.verifier._version == stack.registry.version())  # noqa: SLF001


# --- 실시간 회수 ------------------------------------------------------------------


async def test_a_declared_call_goes_through_on_a_ticket(stack):
    result = await stack.caller().call("planner", make_task())

    assert result.output == {"plan": "ok"}
    assert stack.callers == ["researcher"], "표가 확인한 호출자가 태스크에 실리지 않았다"


async def test_revoking_the_connection_denies_the_next_call_and_lifting_restores_it(stack):
    researcher = stack.caller()
    await researcher.call("planner", make_task())

    rule = stack.registry.revoke("researcher", ResourceKind.A2A, "planner", reason="incident")
    await settled(stack)
    assert (await refused(researcher.call("planner", make_task()))).code == ErrorCode.A2A_004

    stack.registry.lift(rule.rule_id)
    await settled(stack)
    await researcher.call("planner", make_task())


# --- 호출자 쪽 검사를 우회해도 --------------------------------------------------------


async def test_an_undeclared_caller_that_skips_its_own_check_is_refused_by_the_callee(stack):
    """writer → planner 는 그래프에 없다. 호출자 allowlist 를 넓혀 둬도 피호출자가 거부한다."""
    err = await refused(stack.caller("writer").call("planner", make_task()))

    assert err.code == ErrorCode.A2A_004


async def test_a_registry_denial_is_logged_and_counted_without_the_header_claim(stack):
    """거부된 표의 호출자 이름은 헤더의 주장일 뿐이다 — ``a2a_caller`` 로도, 어느 필드로도 남기지
    않는다 (#420). 거절은 사유별 메트릭으로 센다 (호출자는 라벨이 아니다)."""
    from structlog.testing import capture_logs

    from aaestro.observability.metrics import Metrics
    from aaestro.protocols.telemetry import A2aInboundTelemetry

    metrics = Metrics()
    guard = stack.guard
    guard.telemetry = A2aInboundTelemetry(metrics, callee="planner")
    writer = stack.caller("writer")
    writer.transport.agent = "name-only-a-header-claimed"

    with capture_logs() as logs:
        assert (await refused(writer.call("planner", make_task()))).code == ErrorCode.A2A_004

    (denial,) = [entry for entry in logs if entry["event"] == "a2a inbound denied by registry"]
    assert "a2a_caller" not in denial
    assert denial["a2a_callee"] == "planner"
    assert "name-only-a-header-claimed" not in str(denial)
    assert (
        metrics.registry.get_sample_value(
            "aaestro_a2a_refusals_total", {"callee": "planner", "reason": "denied"}
        )
        == 1.0
    )


async def test_claiming_another_callers_name_with_your_own_ticket_is_refused(stack):
    """이름 주장과 표의 주인이 어긋나면 누구의 호출인지 믿을 수 없다.

    표의 주인(researcher)은 planner 를 부를 권한이 **있다** — 그래도 헤더에 writer 라고 적으면
    거부한다. 권한이 없는 호출자로 시험하면 이름 대조를 지워도 판정이 거부해 통과한다.
    """
    impostor = stack.caller("researcher")
    impostor.transport.agent = "writer"  # 헤더에는 writer 라고 적는다

    assert (await refused(impostor.call("planner", make_task()))).code == ErrorCode.A2A_004


async def test_the_task_key_carries_the_tickets_owner_not_the_header_claim(stack):
    """실행기의 태스크별 상태는 이 키로 갈린다 (#400) — 헤더에 적은 이름이 키가 되면 peer 가 고른다.

    ``unknown`` 은 헤더가 없을 때와 같은 취급이라 이름 대조를 지나간다 — 그때도 키의 호출자는
    표의 주인이어야 한다.
    """
    anonymous = stack.caller("researcher")
    anonymous.transport.agent = "unknown"
    task = make_task(task_id="task-keyed")

    await anonymous.call("planner", task)

    # 위임은 trace 만 자식으로 바꾼다 — 본문의 task_id 는 보낸 그대로다
    assert stack.keys == [TaskKey(caller="researcher", task_id="task-keyed")]


async def test_a_header_claim_that_differs_from_the_ticket_reaches_no_key_space(stack):
    """표의 주인과 다른 이름을 대면 거부된다 — 그 이름의 키 공간에 태스크가 생기지 않는다."""
    impostor = stack.caller("researcher")
    impostor.transport.agent = "writer"

    err = await refused(impostor.call("planner", make_task(task_id="task-keyed")))

    assert err.code == ErrorCode.A2A_004
    assert stack.keys == []


async def test_a_valid_edge_token_is_not_accepted_in_registry_mode(stack):
    """공유 서명 키는 그래프의 모든 에이전트가 쥔다 — 그것으로 만든 토큰은 증명이 아니다."""

    class EdgeTokenOnly:
        async def ticket_for(self, callee: str) -> str:
            return ""

    secret = b"leaked-shared-secret"
    caller = stack.caller(tickets=EdgeTokenOnly())
    caller.allowlist = Allowlist(edges=caller.allowlist.edges, secret=secret)
    caller.tickets = None  # per-edge token 경로로 보낸다
    assert issue_token(secret, Edge("researcher", "planner"))

    assert (await refused(caller.call("planner", make_task()))).code == ErrorCode.A2A_004


def recording(stack: Stack) -> list[str]:
    """피호출자가 **실제로 받은** 표 — 호출자 쪽 클라이언트 상태가 아니라 도착한 것을 본다."""
    received: list[str] = []
    verify = stack.verifier.verify_ticket

    async def spy(ticket: str):
        received.append(ticket)
        return await verify(ticket)

    stack.verifier.verify_ticket = spy  # type: ignore[method-assign]
    return received


class Rotating:
    """부를 때마다 새 표 — 갱신이 겹치는 상황을 만든다."""

    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        self.issued: list[str] = []

    async def ticket_for(self, callee: str) -> str:
        ticket, _ = self.stack.registry.issue_ticket(self.stack.credentials["researcher"], callee)
        self.issued.append(ticket)
        await asyncio.sleep(0)  # 다른 호출이 끼어들 틈을 준다
        return ticket


async def test_a_fresh_ticket_travels_on_every_call(stack):
    """표는 만료되어 새로 받는다 — 처음 실은 헤더를 계속 쓰면 옛 표가 나간다."""
    received = recording(stack)
    tickets = Rotating(stack)
    caller = stack.caller(tickets=tickets)

    await caller.call("planner", make_task(task_id="first"))
    await caller.call("planner", make_task(task_id="second"))

    assert received == tickets.issued and len(set(received)) == 2


async def test_concurrent_calls_each_carry_their_own_ticket(stack):
    """같은 peer 에 동시에 처음 부르면 공유 상태를 덮어써 서로의 표를 싣던 경합 (#291 리뷰)."""
    received = recording(stack)
    tickets = Rotating(stack)
    caller = stack.caller(tickets=tickets)

    await asyncio.gather(*(caller.call("planner", make_task(task_id=f"t{i}")) for i in range(4)))

    assert sorted(received) == sorted(tickets.issued), "어떤 호출은 남의 표를 실었다"
    assert len(caller.transport._clients) == 1, "peer 클라이언트를 여러 번 만들었다"  # noqa: SLF001


# --- 장애 ----------------------------------------------------------------------------


async def test_the_caller_cannot_get_a_ticket_while_the_registry_is_down(stack):
    down = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("down"))),
        base_url="http://cp",
    )
    tickets = TicketSource(agent="researcher", base_url="http://cp", credential="x", http=down)

    err = await refused(stack.caller(tickets=tickets).call("planner", make_task()))

    assert (err.code, err.retryable) == (ErrorCode.A2A_002, True)


async def test_the_callee_still_checks_the_delegation_depth_in_registry_mode(stack):
    """깊이는 호출자가 정직하게 실었다고 믿지 않는다 — 레지스트리 모드에서도 수신 측이 본다."""
    from aaestro.core.agent import TraceContext

    deep = make_task(trace=TraceContext(trace_id="t", depth=9))
    caller = stack.caller()
    caller.allowlist = Allowlist(edges=caller.allowlist.edges, secret=b"x", max_depth=99)

    assert (await refused(caller.call("planner", deep))).code == ErrorCode.A2A_005


async def test_an_oversized_ticket_is_malformed_and_never_reaches_the_registry():
    """호출자가 고른 표가 misconfigured 를 만들지 못한다 — 레지스트리에 묻기 전에 거른다 (#728)."""
    from aaestro.observability.metrics import Metrics
    from aaestro.protocols.a2a.sdk import CALLER_HEADER
    from aaestro.protocols.a2a.tickets import MAX_TICKET_CHARS, TICKET_HEADER
    from aaestro.protocols.telemetry import A2aInboundTelemetry

    class Asked:
        called = False

        async def verify_ticket(self, ticket):
            self.called = True
            raise AssertionError("must not ask")

    verifier, metrics = Asked(), Metrics()
    guard = InboundGuard(
        server=A2AServer(agent="planner", allowlist=_allowlist()),
        verifier=verifier,  # type: ignore[arg-type]
        telemetry=A2aInboundTelemetry(metrics, callee="planner"),
    )

    err = await refused(
        guard.admit({CALLER_HEADER: "researcher", TICKET_HEADER: "x" * (MAX_TICKET_CHARS + 1)})
    )

    assert err.code == ErrorCode.A2A_004 and not verifier.called
    assert (
        metrics.registry.get_sample_value(
            "aaestro_a2a_refusals_total", {"callee": "planner", "reason": "malformed"}
        )
        == 1.0
    )


@pytest.mark.parametrize(
    ("source", "rejected", "reason", "code", "retryable"),
    [
        ("unreachable", False, "unreachable", ErrorCode.ACC_002, True),
        ("unreachable", True, "misconfigured", ErrorCode.A2A_004, False),
        ("fresh", False, "denied", ErrorCode.A2A_004, False),
        ("cache", False, "denied", ErrorCode.A2A_004, False),
    ],
)
async def test_an_undecidable_ticket_is_counted_apart_from_a_denial(
    source, rejected, reason, code, retryable
):
    """판정 불가는 호출자가 재시도할 수 있는 ACC_002, 거부는 A2A_004 — 따로 센다 (#420 · #728)."""
    from structlog.testing import capture_logs

    from aaestro.access.client import DecisionSource, Verdict
    from aaestro.observability.metrics import Metrics
    from aaestro.protocols.a2a.sdk import CALLER_HEADER
    from aaestro.protocols.a2a.tickets import TICKET_HEADER
    from aaestro.protocols.telemetry import A2aInboundTelemetry

    class Answering:
        async def verify_ticket(self, ticket):
            return Verdict(None, False, source, DecisionSource(source), rejected)

    metrics = Metrics()
    guard = InboundGuard(
        server=A2AServer(agent="planner", allowlist=_allowlist()),
        verifier=Answering(),  # type: ignore[arg-type]
        telemetry=A2aInboundTelemetry(metrics, callee="planner"),
    )

    with capture_logs() as logs:
        err = await refused(guard.admit({CALLER_HEADER: "researcher", TICKET_HEADER: "t"}))

    assert (err.code, err.retryable) == (code, retryable)
    errors = [entry for entry in logs if entry["log_level"] == "error"]
    assert [entry["error_code"] for entry in errors] == (
        ["A2A_004"] if reason == "misconfigured" else []
    )
    assert any(entry["event"] == "a2a inbound denied by registry" for entry in logs) is (
        reason != "misconfigured"
    )
    assert (
        metrics.registry.get_sample_value(
            "aaestro_a2a_refusals_total", {"callee": "planner", "reason": reason}
        )
        == 1.0
    )


# --- 위임 태스크의 run 참여 (#765) --------------------------------------------------


async def test_a_caller_that_is_a_node_of_the_run_delegates_with_the_run(stack):
    """호출자 · 피호출자가 모두 그 run 의 노드면 태스크가 run 참여 확인을 싣는다."""
    result = await stack.caller().call("planner", make_task(run_id=IN_RUN))

    assert result.status.value == "completed"
    assert stack.callers == ["researcher"]
    assert stack.in_run == [True]


@pytest.mark.parametrize("run_id", [OTHER_RUN, "never-ran", "direct-1"])
async def test_a_run_the_caller_is_not_a_node_of_is_not_trusted(stack, run_id):
    """호출자가 노드가 아닌 run · 모르는 run · direct run — 거절이 아니라 run 없이 진행한다."""
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        result = await stack.caller().call("planner", make_task(run_id=run_id))

    assert result.status.value == "completed"
    assert stack.in_run == [False]
    if run_id.startswith("direct-"):
        return  # direct run 은 묻지 않는다
    (line,) = [entry for entry in logs if entry.get("run_id") == run_id]
    assert line["log_level"] == "info"
    assert (line["a2a_caller"], line["a2a_callee"]) == ("researcher", "planner")
    assert line["decision_source"] == "fresh"
    assert line["reason"] == "not_in_run"


async def test_the_direct_run_is_never_asked_about(stack, monkeypatch):
    asked: list[str] = []
    real = stack.verifier._post  # noqa: SLF001

    async def post(path, body):
        asked.append(path)
        return await real(path, body)

    monkeypatch.setattr(stack.verifier, "_post", post)

    await stack.caller().call("planner", make_task(run_id="direct-1"))

    assert "/v1/access/a2a/verify" in asked, "표 확인은 그대로 간다"
    assert "/v1/access/a2a/runs" not in asked


async def test_an_unreachable_registry_runs_the_delegation_without_its_run(stack, monkeypatch):
    """판정할 수 없으면 run 없이 진행한다 — 태스크는 거절되지 않는다 (#695 동작)."""
    from aaestro.access.client import _UnreachableError

    real = stack.verifier._post  # noqa: SLF001

    async def post(path, body):
        if path == "/v1/access/a2a/runs":
            raise _UnreachableError
        return await real(path, body)

    monkeypatch.setattr(stack.verifier, "_post", post)

    result = await stack.caller().call("planner", make_task(run_id=IN_RUN))

    assert result.status.value == "completed"
    assert stack.in_run == [False]


def _hop(*, memory_run_id: str | None):
    """B (researcher) 의 태스크 문맥 — A 에게서 IN_RUN 으로 위임받았다."""
    from aaestro.core.agent import TraceContext
    from aaestro.core.skill import SkillContext

    return SkillContext(
        agent="researcher",
        task_id="b-task",
        run_id=IN_RUN,
        caller="writer",
        memory_run_id=memory_run_id,
        trace=TraceContext(trace_id="t", graph=GRAPH, depth=1),
    )


async def test_a_run_refused_upstream_stays_refused_down_the_chain(stack):
    """A→B→C: A 가 R 의 노드가 아니라 B 에서 막힌 R 을, B 가 C 에게 다시 위임해 되살리지 못한다.

    C (planner) 는 B (researcher, R 의 노드) 를 확인하지만, B 가 실어 보낸 부정 표식이 이긴다.
    """
    from aaestro.protocols.a2a.tool import run_ask_peer

    await run_ask_peer(
        stack.caller(), _hop(memory_run_id=None), {"peer": "planner", "request": "q"}
    )

    assert stack.callers == ["researcher"]
    assert stack.in_run == [False]
    assert stack.memory_runs == [None]


async def test_the_upstream_marker_is_logged_without_asking_the_registry(stack, monkeypatch):
    """표식 경로도 레지스트리가 아니라고 한 경우처럼 INFO 를 남기고, 사유로 가른다."""
    from structlog.testing import capture_logs

    asked: list[str] = []
    real = stack.verifier._post  # noqa: SLF001

    async def post(path, body):
        asked.append(path)
        return await real(path, body)

    monkeypatch.setattr(stack.verifier, "_post", post)
    task = make_task(run_id=IN_RUN).model_copy(update={"run_unconfirmed": True})

    with capture_logs() as logs:
        await stack.caller().call("planner", task)

    assert "/v1/access/a2a/runs" not in asked
    (line,) = [entry for entry in logs if entry["event"] == "a2a inbound task runs without its run"]
    assert line["log_level"] == "info"
    assert line["reason"] == "unconfirmed_upstream"
    assert (line["a2a_caller"], line["a2a_callee"]) == ("researcher", "planner")
    assert "run_unconfirmed" not in line


async def test_a_run_confirmed_at_every_hop_reaches_the_end_of_the_chain(stack):
    """A·B·C 가 모두 R 의 노드면 C 까지 R 이 실린다."""
    from aaestro.protocols.a2a.tool import run_ask_peer

    await run_ask_peer(
        stack.caller(), _hop(memory_run_id=IN_RUN), {"peer": "planner", "request": "q"}
    )

    assert stack.in_run == [True]
    assert stack.memory_runs == [IN_RUN]


async def test_token_mode_never_trusts_the_run():
    """토큰 모드 (verifier 없음) 는 호출자를 레지스트리로 확인하지 않았다 — 늘 거짓이다."""
    guard = InboundGuard(server=A2AServer(agent="planner", allowlist=_allowlist()))

    assert not await guard.caller_in_run({}, make_task(run_id=IN_RUN), "researcher")


# --- 수신 완료 로그 (#853) ----------------------------------------------------------


async def test_execute_registry_mode_logs_completion_with_the_verified_caller(stack):
    """어느 레플리카가 위임을 받았는지 a2a_task_id 로 센다 — 확인된 호출자는 함께 싣는다."""
    from structlog.testing import capture_logs

    task = make_task(run_id=IN_RUN)
    with capture_logs() as logs:
        await stack.caller().call("planner", task)

    (line,) = [e for e in logs if e["event"] == "a2a inbound task completed"]
    assert line["log_level"] == "info"
    assert (line["a2a_caller"], line["a2a_callee"]) == ("researcher", "planner")
    assert (line["a2a_task_id"], line["status"]) == (task.task_id, "completed")
    assert isinstance(line["duration_ms"], int)
