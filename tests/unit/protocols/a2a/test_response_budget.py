"""A2A response budget on the callee — through the SDK path to the real control plane (#372).

피호출자가 답을 만든 뒤 control plane 의 ``/v1/access/a2a/deliver`` 를 부르고 받은 ``output`` 으로
응답을 인코딩하는지 왕복으로 본다. 표 · 판정 · 예산 적용은 **실제 control plane 라우트** 다.
"""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from fastapi import FastAPI

from aaestro.access.baselines import A2ABaseline
from aaestro.access.client import AccessClient
from aaestro.access.model import ResourceKind
from aaestro.access.registry import AccessRegistry, credential_hash
from aaestro.access.store import InMemoryAccessStore
from aaestro.agentd.delivery import ResponseDelivery
from aaestro.artifacts.scope import DELIVERED_SCOPE
from aaestro.catalog import Catalog
from aaestro.core.agent import DELIVERED_KEYS, TaskConfig, TaskResult, TaskStatus
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.control import create_app as control_app
from aaestro.orchestrator.runstore import InMemoryRunStore
from aaestro.protocols.a2a.allowlist import Allowlist, Edge
from aaestro.protocols.a2a.client import A2AClient, A2AServer
from aaestro.protocols.a2a.sdk import CALLER_HEADER
from aaestro.protocols.a2a.server import GuardedExecutor, GuardedRequestHandler, InboundGuard
from aaestro.protocols.a2a.tickets import TICKET_HEADER, TicketSource
from tests.fixtures.access import agent, write
from tests.fixtures.builders import make_task
from tests.unit.protocols.a2a.test_sdk import peer_card, transport_to
from tests.unit.runtime.test_deployments import graph_doc

GRAPH = "budgeted"
ANSWER = {"report": "word " * 2000, "note": "ok"}


def workspace(root: Path) -> Catalog:
    """researcher → planner 는 예산 (reference, 50 토큰), writer → planner 는 예산 없음."""
    for name in ("planner", "researcher", "writer"):
        write(root / "agents" / name / "manifest.yaml", agent(name))
    doc = graph_doc(GRAPH, ["planner", "researcher", "writer"])
    doc["spec"]["connections"] = [
        {"caller": "n1", "callee": "n0", "response_budget": {"tokens": 50}},
        {"caller": "n2", "callee": "n0"},
    ]
    write(root / "graphs" / f"{GRAPH}.yaml", doc)
    return Catalog.under(root)


class Stack:
    def __init__(self, tmp_path: Path, *, delivery_http: httpx.AsyncClient | None = None) -> None:
        catalog = workspace(tmp_path / "ws")
        store = InMemoryAccessStore()
        self.state_root = tmp_path / "state"
        self.registry = AccessRegistry(
            store=store,
            catalog=catalog,
            baselines={ResourceKind.A2A: A2ABaseline(catalog, store)},
            delivery_root=self.state_root,
        )
        # 피호출자는 다른 배포 (dep-2) 다 — 원문은 호출자 배포 (dep-1) 에 남아야 한다 (#372)
        self.credentials = {
            name: self.registry.issue_identity(
                name, "dep-2" if name == "planner" else "dep-1", graph=GRAPH
            )
            for name in ("planner", "researcher", "writer")
        }
        control = control_app(
            InMemoryRunStore(),
            catalog=catalog,
            token="control",
            access=self.registry,
            enforcer_token="enforcer",
        )
        self.control = httpx.ASGITransport(app=control)
        verifier = AccessClient(
            base_url="http://cp",
            enforcer_token=self.credentials["planner"],
            component="a2a",
            http=self._http(),
        )
        guard = InboundGuard(
            server=A2AServer(agent="planner", allowlist=_allowlist()), verifier=verifier
        )
        self.guard = guard
        self.delivered: list[str] = []
        delivery = ResponseDelivery(
            agent="planner",
            base_url="http://cp",
            credential=self.credentials["planner"],
            http=delivery_http or self._http(),
        )

        async def deliver(ticket, run_id, a2a_task_id, output):
            self.delivered.append(ticket)
            return await delivery(ticket, run_id, a2a_task_id, output)

        async def handle(task):
            return TaskResult.completed(task, output=dict(ANSWER))

        handler = GuardedRequestHandler(
            guard=guard,
            agent_executor=GuardedExecutor(
                guard, handle, deliver=deliver, budgeted=frozenset({"researcher"})
            ),
            agent_card=peer_card(),
        )
        self.planner = FastAPI()
        add_a2a_routes_to_fastapi(
            self.planner,
            agent_card_routes=create_agent_card_routes(peer_card()),
            jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url="/"),
        )

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.control, base_url="http://cp")

    def caller(self, name: str = "researcher", headers: dict | None = None) -> A2AClient:
        transport = transport_to(self.planner)
        if headers:
            made = transport._new_http  # noqa: SLF001

            def claiming():
                http = made()
                http.headers.update(headers)
                return http

            transport._new_http = claiming  # type: ignore[method-assign]  # noqa: SLF001
        transport.agent = name
        return A2AClient(
            agent=name,
            allowlist=_allowlist(),
            transport=transport,
            tickets=TicketSource(
                agent=name,
                base_url="http://cp",
                credential=self.credentials[name],
                http=self._http(),
            ),
        )


def _allowlist() -> Allowlist:
    return Allowlist(
        edges=frozenset({Edge("researcher", "planner"), Edge("writer", "planner")}),
        secret=secrets.token_bytes(16),
    )


async def test_a_budgeted_caller_receives_the_substituted_answer(tmp_path):
    stack = Stack(tmp_path)

    result = await stack.caller().call("planner", make_task())

    assert len(stack.delivered) == 1
    assert result.output["note"] == "ok"
    assert set(result.output["report"]) == DELIVERED_KEYS
    kept = [p for p in stack.state_root.rglob("*") if p.is_file()]
    caller_dir = stack.state_root / DELIVERED_SCOPE / "dep-1" / "researcher" / DELIVERED_SCOPE
    assert kept and all(caller_dir in path.parents for path in kept)


async def test_a_deployment_claimed_by_the_caller_is_ignored(tmp_path):
    """호출자가 헤더로 다른 배포를 주장해도 — 레지스트리의 표 확인 기록 (dep-1) 만 쓴다."""
    stack = Stack(tmp_path)
    stack.registry.issue_identity("researcher", "dep-2", graph=GRAPH)

    result = await stack.caller(
        headers={"x-aaestro-deployment": "dep-2", "x-aaestro-caller-deployment": "dep-2"}
    ).call("planner", make_task())

    assert set(result.output["report"]) == DELIVERED_KEYS
    kept = [p for p in stack.state_root.rglob("*") if p.is_file()]
    caller_dir = stack.state_root / DELIVERED_SCOPE / "dep-1" / "researcher"
    assert kept and all(caller_dir in path.parents for path in kept)


async def test_the_guard_hands_the_verified_ticket_hash_to_delivery(tmp_path):
    stack = Stack(tmp_path)
    stack.registry.issue_identity("researcher", "dep-2", graph=GRAPH)
    tickets = stack.caller().tickets
    assert tickets is not None
    issued = await tickets.ticket_for("planner")

    verified = await stack.guard.admit_verified(
        {CALLER_HEADER: "researcher", TICKET_HEADER: issued, "x-aaestro-deployment": "dep-2"}
    )

    assert verified == ("researcher", credential_hash(issued))


async def test_a_caller_without_the_marker_never_round_trips(tmp_path):
    stack = Stack(tmp_path)

    result = await stack.caller("writer").call("planner", make_task())

    assert stack.delivered == []
    assert result.output == ANSWER


async def test_the_delivery_deadline_counts_the_inbound_checks(tmp_path, monkeypatch):
    """마감은 수신 확인 (run 참여 조회) 이 쓴 시간도 뺀다 — 남은 시간보다 오래 기다리지 않는다."""
    stack = Stack(tmp_path)
    checked = stack.guard.caller_in_run

    async def slow_check(*args):
        await asyncio.sleep(0.3)
        return await checked(*args)

    monkeypatch.setattr(stack.guard, "caller_in_run", slow_check)

    with pytest.raises(AaestroError) as exc_info:
        await stack.caller().call("planner", make_task(config=TaskConfig(timeout_s=0.3)))

    assert str(exc_info.value.__cause__).startswith(ErrorCode.TO_001)


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down", request=request)


@pytest.mark.parametrize(
    ("http", "code"),
    [
        (httpx.MockTransport(_unreachable), ErrorCode.ACC_002),
        (httpx.MockTransport(lambda _r: httpx.Response(503)), ErrorCode.ACC_002),
        (
            httpx.MockTransport(
                lambda _r: httpx.Response(
                    400, json={"error": {"code": "VAL_002", "details": {"kind": "budget"}}}
                )
            ),
            ErrorCode.VAL_002,
        ),
        (
            httpx.MockTransport(
                lambda _r: httpx.Response(403, json={"error": {"code": "ACC_001"}})
            ),
            ErrorCode.ACC_001,
        ),
    ],
)
async def test_a_failed_delivery_fails_the_task_and_never_sends_the_original(tmp_path, http, code):
    stack = Stack(tmp_path, delivery_http=httpx.AsyncClient(transport=http, base_url="http://cp"))

    with pytest.raises(AaestroError) as exc_info:
        await stack.caller().call("planner", make_task())

    assert exc_info.value.code == ErrorCode.A2A_003
    assert str(exc_info.value.__cause__).startswith(code)
    assert "word" not in repr(exc_info.value) + str(exc_info.value.__cause__)


# --- 전달을 부르지 않는 경우 · 마감 --------------------------------------------------


TICKET = "a" * 64


async def test_without_a_verified_ticket_the_original_is_never_sent():
    """입구를 거치지 않은 태스크 — 전달할 표가 없으면 원본 대신 실패 (ACC_001)."""
    calls: list[str] = []

    async def deliver(ticket, *_):
        calls.append(ticket)
        return {}

    task = _task()
    result = TaskResult.completed(task, output=dict(ANSWER))

    delivered = await _executor(deliver)._delivered(task, result, 0.0, None)  # noqa: SLF001

    assert calls == []
    assert delivered.status is TaskStatus.FAILED
    assert delivered.error is not None and delivered.error.code == ErrorCode.ACC_001
    assert "word" not in repr(delivered)


def _executor(deliver, *, verifier: object | None = object()) -> GuardedExecutor:
    guard = SimpleNamespace(verifier=verifier)
    return GuardedExecutor(
        guard,  # type: ignore[arg-type]
        lambda _t: None,  # type: ignore[arg-type,return-value]
        deliver=deliver,
        budgeted=frozenset({"researcher"}),
    )


def _task(timeout_s: float = 30.0):
    return make_task(config=TaskConfig(timeout_s=timeout_s)).model_copy(
        update={"caller": "researcher"}
    )


async def test_token_mode_never_delivers():
    """토큰 모드의 호출자 이름은 사칭될 수 있다 — 확인된 호출자만 표식을 쓴다."""
    calls: list[str] = []

    async def deliver(caller, *_):
        calls.append(caller)
        return {}

    task = _task()
    result = TaskResult.completed(task, output=dict(ANSWER))
    delivered = await _executor(deliver, verifier=None)._delivered(task, result, 0.0, TICKET)  # noqa: SLF001

    assert calls == [] and delivered is result


async def test_only_a_completed_answer_is_delivered():
    calls: list[str] = []

    async def deliver(caller, *_):
        calls.append(caller)
        return {}

    task = _task()
    failed = TaskResult.failed(
        task, AaestroError(category=ErrorCategory.MODEL, code=ErrorCode.LLM_005, message="x")
    )

    assert await _executor(deliver)._delivered(task, failed, 0.0, TICKET) is failed  # noqa: SLF001
    assert calls == []


async def test_a_delivery_past_the_task_deadline_is_to_001():
    async def deliver(*_):
        await asyncio.sleep(10)
        return {}

    task = _task(timeout_s=0.05)
    started = asyncio.get_running_loop().time()
    result = TaskResult.completed(task, output=dict(ANSWER))

    delivered = await _executor(deliver)._delivered(task, result, started, TICKET)  # noqa: SLF001

    assert delivered.status is TaskStatus.FAILED
    assert delivered.error is not None and delivered.error.code == ErrorCode.TO_001
    assert delivered.output == {}
