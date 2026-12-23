"""A2A SDK binding tests.

**실제 SDK 경로로 왕복시킨다** — 내가 만든 transport 를 mock 으로 대체하면
바인딩이 깨져도 통과한다. 서버는 ASGI 로 인메모리 기동해 네트워크 없이 돈다.
"""

from __future__ import annotations

import httpx
import pytest
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.types import a2a_pb2 as pb
from a2a.utils.constants import TransportProtocol
from fastapi import FastAPI

from aaestro.core.agent import TaskResult, TaskStatus, TraceContext
from aaestro.core.errors import AaestroError, ErrorCode
from aaestro.protocols.a2a.allowlist import Allowlist, Edge, issue_token
from aaestro.protocols.a2a.client import A2AServer
from aaestro.protocols.a2a.sdk import (
    CALLER_HEADER,
    TOKEN_HEADER,
    SdkPeerTransport,
    build_message,
    read_output,
    state_name,
)
from aaestro.protocols.a2a.server import (
    GuardedExecutor,
    GuardedRequestHandler,
    InboundGuard,
    read_task,
)
from tests.fixtures.builders import make_task
from tests.fixtures.error_chain import chain_text

CALLER = "researcher"
CALLEE = "planner"
SECRET = b"runtime-signing-secret"
BASE_URL = "http://planner.test"


def allowlist(*edges: tuple[str, str]) -> Allowlist:
    return Allowlist(
        edges=frozenset(Edge(caller=caller, callee=callee) for caller, callee in edges),
        secret=SECRET,
    )


def peer_card(url: str = BASE_URL) -> pb.AgentCard:
    """수신 에이전트의 카드 — SDK 가 라우팅에 쓴다. 레플리카마다 자기 주소를 싣는다."""
    return pb.AgentCard(
        name=CALLEE,
        description="테스트 peer",
        version="0.1.0",
        capabilities=pb.AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        supported_interfaces=[
            pb.AgentInterface(
                url=f"{url}/",
                protocol_binding=TransportProtocol.JSONRPC.value,
                protocol_version="1.0",
            )
        ],
    )


def serve(guard: InboundGuard, handler, url: str = BASE_URL) -> FastAPI:
    """검증을 얹은 A2A 수신 앱 — **SDK 의 실제 라우트**를 쓴다."""
    card = peer_card(url)
    request_handler = GuardedRequestHandler(
        guard=guard,
        agent_executor=GuardedExecutor(guard, handler),
        agent_card=card,
    )
    app = FastAPI()
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(card),
        jsonrpc_routes=create_jsonrpc_routes(request_handler, rpc_url="/"),
    )
    return app


def transport_to(app: FastAPI, *, caller: str = CALLER, callee: str = CALLEE) -> SdkPeerTransport:
    """인메모리로 그 앱에 말하는 transport — 네트워크 없이 SDK 경로가 돈다."""
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL)
    return _WiredTransport(agent=caller, addresses={callee: (BASE_URL,)}, http=http)


class _WiredTransport(SdkPeerTransport):
    """미리 만든 httpx 클라이언트를 쓰는 transport — ASGI 로 붙이기 위해서."""

    def __init__(self, *, agent, addresses, http):
        super().__init__(agent=agent, addresses=addresses)
        self._http = http

    def _new_http(self):
        # 헤더·요청 훅은 **프로덕션 코드가** 정한다 — ASGI 전송만 갈아 끼운다.
        # 테스트가 헤더를 직접 실으면 그 배선을 지워도 통과한다
        production = super()._new_http()
        production._transport = self._http._transport  # noqa: SLF001
        production.base_url = self._http.base_url
        return production


# --- 순수 변환 ------------------------------------------------------------------


def test_a_task_survives_the_round_trip_through_the_wire_format():
    """변환이 한쪽만 맞으면 peer 가 받은 태스크가 원본과 달라진다."""
    original = make_task(input={"query": "sidecar 태그"})

    message = build_message(original)
    restored = read_task(message.parts[0].text)

    assert restored.task_id == original.task_id
    assert restored.run_id == original.run_id
    assert restored.input == original.input
    assert restored.trace.depth == original.trace.depth


def test_unknown_states_are_not_folded_into_success():
    """미지의 상태를 completed 로 접으면 실패한 위임이 성공으로 보인다."""
    assert state_name(99).startswith("unknown-")


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (1, "submitted"),
        (2, "working"),
        (3, "completed"),
        (4, "failed"),
        (5, "canceled"),
    ],
)
def test_sdk_states_map_onto_the_established_vocabulary(state, expected):
    """map_status 가 아는 이름이어야 기존 계약이 유지된다."""
    from aaestro.protocols.a2a.client import map_status

    name = state_name(state)

    assert name == expected
    map_status(name)  # 알 수 없는 이름이면 ValueError


def test_non_json_output_is_preserved_rather_than_dropped():
    """peer 가 평문을 돌려줬다고 결과를 버리면 위임이 조용히 빈다."""
    task = pb.Task(artifacts=[pb.Artifact(parts=[pb.Part(text="그냥 문장")])])

    assert read_output(task) == {"text": "그냥 문장"}


# --- 수신 검증 ------------------------------------------------------------------


def guard_for(*edges: tuple[str, str], max_depth: int = 3) -> InboundGuard:
    return InboundGuard(
        server=A2AServer(agent=CALLEE, allowlist=allowlist(*edges)), max_depth=max_depth
    )


def valid_headers() -> dict[str, str]:
    token = issue_token(SECRET, Edge(caller=CALLER, callee=CALLEE))
    return {CALLER_HEADER: CALLER, TOKEN_HEADER: token}


def test_a_declared_caller_is_authorized():
    guard = guard_for((CALLER, CALLEE))

    assert guard.check(valid_headers(), make_task()) == CALLER


def test_an_undeclared_caller_is_rejected_with_a2a_004():
    """같은 그룹이어도 선언이 없으면 거부된다 (group neutrality)."""
    guard = guard_for((CALLEE, CALLER))  # 반대 방향만 선언

    with pytest.raises(AaestroError) as exc_info:
        guard.check(valid_headers(), make_task())

    assert exc_info.value.code == ErrorCode.A2A_004


def test_a_forged_token_is_rejected():
    """이름만 주장하는 호출을 막는 것이 token 의 존재 이유다."""
    guard = guard_for((CALLER, CALLEE))

    with pytest.raises(AaestroError) as exc_info:
        guard.check({CALLER_HEADER: CALLER, TOKEN_HEADER: "forged"}, make_task())

    assert exc_info.value.code == ErrorCode.A2A_004


@pytest.mark.parametrize("missing", [CALLER_HEADER, TOKEN_HEADER])
def test_a_missing_header_is_rejected(missing):
    guard = guard_for((CALLER, CALLEE))
    headers = valid_headers()
    del headers[missing]

    with pytest.raises(AaestroError) as exc_info:
        guard.check(headers, make_task())

    assert exc_info.value.code == ErrorCode.A2A_004


def test_a_deep_chain_is_rejected_with_a2a_005():
    """caller 가 자기 depth 를 정직하게 실었다고 믿으면 순환 위임이 뚫린다."""
    guard = guard_for((CALLER, CALLEE), max_depth=2)
    deep = make_task(trace=TraceContext(trace_id="t", depth=5))

    with pytest.raises(AaestroError) as exc_info:
        guard.check(valid_headers(), deep)

    assert exc_info.value.code == ErrorCode.A2A_005


# --- 실제 SDK 경로 왕복 -----------------------------------------------------------


async def test_a_call_round_trips_between_two_agents():
    """#118 완료 조건 — 내 transport 를 mock 으로 대체하면 증명되지 않는다."""
    received: list[str] = []
    callers: list[str | None] = []

    async def handler(task):
        received.append(task.input["query"])
        callers.append(task.caller)
        return TaskResult.completed(task, output={"plan": "먼저 문서를 읽는다"})

    app = serve(guard_for((CALLER, CALLEE)), handler)
    transport = transport_to(app)

    result = await transport.send(
        callee=CALLEE,
        task=make_task(input={"query": "무엇부터?"}),
        token=issue_token(SECRET, Edge(caller=CALLER, callee=CALLEE)),
        headers={},
    )

    assert received == ["무엇부터?"]
    assert callers == [CALLER], "토큰이 확인한 호출자가 태스크에 실리지 않았다"
    assert result.output == {"plan": "먼저 문서를 읽는다"}
    assert result.status is TaskStatus.COMPLETED


async def test_an_undeclared_caller_is_refused_on_the_real_sdk_path():
    """단위 검증만으로는 SDK 경로에 검증이 실제로 얹혔는지 알 수 없다."""

    async def handler(task):  # pragma: no cover - 도달하면 안 된다
        raise AssertionError("undeclared caller reached the agent")

    app = serve(guard_for((CALLEE, CALLER)), handler)  # 반대 방향만 선언
    transport = transport_to(app)

    with pytest.raises(AaestroError) as exc_info:
        await transport.send(
            callee=CALLEE,
            task=make_task(),
            token=issue_token(SECRET, Edge(caller=CALLER, callee=CALLEE)),
            headers={},
        )

    # 거부 사유가 살아 있어야 한다 — 전부 A2A_003 으로 뭉개면 설정 문제(allowlist)와
    # 운영 문제(peer 실패)가 구분되지 않는다
    assert exc_info.value.code == ErrorCode.A2A_004


async def test_the_token_actually_travels_in_the_headers():
    """헤더에 실리지 않으면 callee 는 늘 거부하거나 늘 통과시킨다."""
    seen: dict[str, str] = {}

    async def handler(task):
        return TaskResult.completed(task, output={})

    guard = guard_for((CALLER, CALLEE))
    original = guard.check

    def recording(headers, task):
        seen.update(headers)
        return original(headers, task)

    guard.check = recording  # type: ignore[method-assign]
    transport = transport_to(serve(guard, handler))

    await transport.send(
        callee=CALLEE,
        task=make_task(),
        token=issue_token(SECRET, Edge(caller=CALLER, callee=CALLEE)),
        headers={},
    )

    assert seen[CALLER_HEADER] == CALLER
    assert seen[TOKEN_HEADER] == issue_token(SECRET, Edge(caller=CALLER, callee=CALLEE))


async def test_a_deep_chain_is_refused_on_the_real_sdk_path():
    """A2A_005 가 SDK 경로에서도 지켜지는지 — 순환 위임 방지의 실효성."""

    async def handler(task):  # pragma: no cover - 도달하면 안 된다
        raise AssertionError("deep chain reached the agent")

    app = serve(guard_for((CALLER, CALLEE), max_depth=1), handler)
    transport = transport_to(app)

    with pytest.raises(AaestroError) as exc_info:
        await transport.send(
            callee=CALLEE,
            task=make_task(trace=TraceContext(trace_id="t", depth=9)),
            token=issue_token(SECRET, Edge(caller=CALLER, callee=CALLEE)),
            headers={},
        )

    assert exc_info.value.code == ErrorCode.A2A_005


async def test_a_peer_failure_carries_its_structured_reason_to_the_caller():
    """상태만 보내면 호출자는 실패만 안다 — 권한 에이전트의 거절 코드 같은 **왜**가 필요하다."""
    from aaestro.core.errors import ErrorCategory

    async def handler(task):
        return TaskResult.failed(
            task,
            AaestroError(
                category=ErrorCategory.FORBIDDEN, code="ACC_003", message="beyond the ceiling"
            ),
        )

    app = serve(guard_for((CALLER, CALLEE)), handler)
    transport = transport_to(app)

    with pytest.raises(AaestroError) as exc_info:
        await transport.send(
            callee=CALLEE,
            task=make_task(),
            token=issue_token(SECRET, Edge(caller=CALLER, callee=CALLEE)),
            headers={},
        )

    assert exc_info.value.code == ErrorCode.A2A_003
    assert exc_info.value.details["peer_error"]["code"] == "ACC_003"
    assert exc_info.value.details["peer_error"]["message"] == "beyond the ceiling"


class _Gated:
    """runtime 대역 실행기 — ``hog`` 는 문이 열릴 때까지 칸을 쥔다. 나머지는 지정한 결과."""

    def __init__(self, result=None) -> None:
        import asyncio

        self.gate = asyncio.Event()
        self.started = asyncio.Event()
        self.calls: list[str] = []
        self._result = result

    async def execute(self, task):
        self.calls.append(task.task_id)
        if task.task_id == "hog":
            self.started.set()
            await self.gate.wait()
        if self._result is not None:
            return self._result(task)
        return TaskResult.completed(task, output={})


async def _send_through_sdk(handler, task):
    app = serve(guard_for((CALLER, CALLEE)), handler)
    with pytest.raises(AaestroError) as exc_info:
        await transport_to(app).send(
            callee=CALLEE,
            task=task,
            token=issue_token(SECRET, Edge(caller=CALLER, callee=CALLEE)),
            headers={},
        )
    return exc_info.value


async def test_a_task_refused_while_waiting_for_a_slot_reaches_the_caller_as_retryable():
    """칸 대기 마감 (실행 시작 전) 은 다시 보내면 된다 — 제출 실패 A2A_001 (retryable) 로 (#416)."""
    import asyncio

    from aaestro.agentd.server import AgentRuntime
    from aaestro.core.agent import TaskConfig

    executor = _Gated()
    runtime = AgentRuntime(agent=CALLEE, executor=executor, max_concurrent_tasks=1)
    hog = asyncio.create_task(runtime.run(make_task(task_id="hog")))
    await asyncio.wait_for(executor.started.wait(), timeout=5)

    error = await _send_through_sdk(
        runtime.run, make_task(task_id="late", config=TaskConfig(timeout_s=0.05))
    )
    executor.gate.set()
    await hog

    assert error.code == ErrorCode.A2A_001
    assert error.retryable is True
    assert error.details["peer_error"]["details"] == {"started": False}
    assert "TO_001" in str(error.__cause__)
    assert executor.calls == ["hog"]


async def test_a_draining_peer_reaches_the_caller_as_retryable():
    from aaestro.agentd.server import AgentRuntime

    runtime = AgentRuntime(agent=CALLEE, executor=_Gated())
    await runtime.drain()

    error = await _send_through_sdk(runtime.run, make_task())

    assert error.code == ErrorCode.A2A_001
    assert error.retryable is True


async def test_a_call_that_joined_a_running_task_and_gave_up_stays_a2a_003():
    """같은 키로 이미 도는 실행에 합류한 호출의 마감 만료는 시작 전 거절이 아니다 (#416)."""
    import asyncio

    from aaestro.agentd.server import AgentRuntime
    from aaestro.core.agent import TaskConfig

    executor = _Gated()
    runtime = AgentRuntime(agent=CALLEE, executor=executor)
    first = asyncio.create_task(
        runtime.run(make_task(task_id="hog", caller=CALLER, config=TaskConfig(timeout_s=30)))
    )
    await asyncio.wait_for(executor.started.wait(), timeout=5)

    error = await _send_through_sdk(
        runtime.run, make_task(task_id="hog", config=TaskConfig(timeout_s=0.05))
    )
    executor.gate.set()
    await first

    assert error.code == ErrorCode.A2A_003
    assert error.details["peer_error"]["code"] == "TO_001"
    assert executor.calls == ["hog"]  # 합류했다 — 새로 돌지 않았다


async def test_a_retryable_failure_after_the_run_started_stays_a2a_003():
    """실행 뒤의 retryable 실패 (실행 마감 TO_001) 는 부수효과가 났을 수 있다 — A2A_003 그대로."""
    from aaestro.agentd.server import AgentRuntime
    from aaestro.core.errors import ErrorCategory

    def timed_out(task):
        return TaskResult.failed(
            task,
            AaestroError(
                category=ErrorCategory.TIMEOUT,
                code="TO_001",
                message="task timeout exceeded",
                retryable=True,
            ),
        )

    runtime = AgentRuntime(agent=CALLEE, executor=_Gated(timed_out))

    error = await _send_through_sdk(runtime.run, make_task())

    assert error.code == ErrorCode.A2A_003
    assert error.retryable is False


def test_a_peer_refusal_text_becomes_the_cause():
    """SDK 는 원격 거부를 문자열로만 실어 온다 — details 에만 두면 모델이 사유를 받지 못한다."""
    from a2a.utils.errors import A2AError

    transport = SdkPeerTransport(agent=CALLER, addresses={CALLEE: (BASE_URL,)})

    error = transport._refusal(CALLEE, A2AError("request must name a goal"))

    assert error.code == ErrorCode.A2A_003
    assert str(error.__cause__) == "request must name a goal"


def test_a_callee_that_could_not_decide_reaches_the_caller_as_retryable_acc_002():
    """피호출자의 판정 불가 (ACC_002) 는 거부로 뭉개지 않고 재시도 가능한 코드로 산다 (#728)."""
    from a2a.utils.errors import A2AError

    from aaestro.core.errors import NETWORK_RETRY
    from aaestro.protocols.a2a.errors import undecidable

    transport = SdkPeerTransport(agent=CALLER, addresses={CALLEE: (BASE_URL,)})
    sent = undecidable(CALLER, CALLEE)

    error = transport._refusal(CALLEE, A2AError(message=str(sent)))

    assert (error.code, error.retryable) == (ErrorCode.ACC_002, True)
    assert NETWORK_RETRY.should_retry(error)


class _CutOffTransport(SdkPeerTransport):
    """피호출자가 시작했다고 알리고 종결 상태 없이 스트림이 끊기는 SDK 클라이언트 대역."""

    async def _client(self, callee, address, *, token, headers):
        class _Cut:
            async def send_message(self, request):
                response = pb.StreamResponse()
                response.task.id = "t"
                response.task.status.state = pb.TASK_STATE_WORKING
                yield response

        return _Cut()


class _EmptyStreamTransport(SdkPeerTransport):
    """task 페이로드를 하나도 내지 않고 끝나는 스트림 — `final` 이 None 인 경로."""

    async def _client(self, callee, address, *, token, headers):
        class _Empty:
            async def send_message(self, request):
                yield pb.StreamResponse()  # task 가 아닌 페이로드뿐

        return _Empty()


async def test_a_stream_with_no_task_payload_is_a2a_003_cutoff_through_the_client():
    """task 없이 끝난 스트림이 `None.status` 로 새어 A2A_001 이 되지 않는다 (#729)."""
    from aaestro.protocols.a2a.client import A2AClient

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    client = A2AClient(
        agent=CALLER,
        allowlist=allowlist,
        transport=_EmptyStreamTransport(agent=CALLER, addresses={CALLEE: (BASE_URL,)}),
    )

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    assert exc_info.value.code == ErrorCode.A2A_003
    assert exc_info.value.retryable is False
    assert exc_info.value.details["cutoff"] is True


async def test_a_stream_cut_off_without_a_terminal_state_is_a2a_003_not_retryable():
    """시작 여부를 알 수 없는 끊김은 다시 보내면 부수효과가 두 번 난다 (#729)."""
    transport = _CutOffTransport(agent=CALLER, addresses={CALLEE: (BASE_URL,)})

    with pytest.raises(AaestroError) as exc_info:
        await transport.send(callee=CALLEE, task=make_task(), token="t", headers={})

    assert exc_info.value.code == ErrorCode.A2A_003
    assert exc_info.value.retryable is False
    assert "no terminal task state" in str(exc_info.value.__cause__)


async def test_a_cut_off_stream_counts_against_the_circuit_breaker():
    """끊김은 peer 가 답한 거절이 아니다 — 계속 끊기는 peer 는 breaker 가 연다 (#729)."""
    from aaestro.protocols.a2a.client import A2AClient

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    client = A2AClient(
        agent=CALLER,
        allowlist=allowlist,
        transport=_CutOffTransport(agent=CALLER, addresses={CALLEE: (BASE_URL,)}),
    )

    for _ in range(5):
        with pytest.raises(AaestroError) as exc_info:
            await client.call(CALLEE, make_task())
        assert exc_info.value.code == ErrorCode.A2A_003

    assert client._breaker(CALLEE).can_attempt() is False


async def test_a_peer_run_that_ended_canceled_reaches_the_caller_as_a2a_003():
    """SDK 경로도 transport 경로와 같이 분류한다.

    피호출자 실행이 취소로 끝난 위임은 실패다 (#420)."""
    import asyncio

    from aaestro.protocols.a2a.client import A2AClient

    async def cancelled(task):
        raise asyncio.CancelledError

    client = A2AClient(
        agent=CALLER,
        allowlist=allowlist((CALLER, CALLEE)),
        transport=transport_to(serve(guard_for((CALLER, CALLEE)), cancelled)),
    )

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    assert exc_info.value.code == ErrorCode.A2A_003
    assert exc_info.value.retryable is False
    assert exc_info.value.details["state"] == "canceled"


def _mock_http_transport(post) -> SdkPeerTransport:
    """실제 SDK 클라이언트 경로 — httpx 전송만 `MockTransport` 로 바꾼다 (AgentCard GET 은 성공)."""
    from google.protobuf import json_format

    card = json_format.MessageToJson(peer_card())

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, content=card, headers={"content-type": "application/json"})
        return post(request)

    class _T(SdkPeerTransport):
        def _new_http(self):
            http = super()._new_http()
            http._transport = httpx.MockTransport(handler)  # noqa: SLF001
            return http

    return _T(agent=CALLER, addresses={CALLEE: (BASE_URL,)})


def _raises(make):
    def post(request):
        raise make(request)

    return post


def _broken_sse(request):
    return httpx.Response(
        200, content=b"data: {not json\n\n", headers={"content-type": "text/event-stream"}
    )


@pytest.mark.parametrize(
    ("post", "code", "retryable", "cutoff"),
    [
        # 연결을 맺지 못했다 — 요청이 나가기 전이라 다시 보내도 안전하다
        (_raises(lambda r: httpx.ConnectError("refused", request=r)), "A2A_002", True, False),
        (_raises(lambda r: httpx.ConnectTimeout("t", request=r)), "A2A_002", True, False),
        # 연결 뒤의 끊김 · 깨진 프레임 — 시작 여부를 알 수 없다: 재시도 없이 breaker 가 센다 (#745)
        (_raises(lambda r: httpx.ReadError("cut", request=r)), "A2A_003", False, True),
        (_broken_sse, "A2A_003", False, True),
    ],
)
async def test_failures_split_at_the_send_boundary_through_the_real_sdk_client(
    post, code, retryable, cutoff
):
    """전송 전 실패만 retryable 이고, 전송 뒤 끊김은 breaker 가 끊김으로 센다 (#745)."""
    from aaestro.protocols.a2a.client import A2AClient

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    client = A2AClient(agent=CALLER, allowlist=allowlist, transport=_mock_http_transport(post))

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    assert exc_info.value.code == code
    assert exc_info.value.retryable is retryable
    assert bool(exc_info.value.details.get("cutoff")) is cutoff
    # 끊김과 도달 불가는 둘 다 breaker 에 센다 — 반복하면 열린다
    for _ in range(4):
        with pytest.raises(AaestroError):
            await client.call(CALLEE, make_task())
    assert client._breaker(CALLEE).can_attempt() is False  # noqa: SLF001


async def test_an_agent_card_connect_failure_is_retryable_before_the_task_is_sent():
    """AgentCard 를 얻지 못하면 태스크는 나가지 않았다 (#745)."""
    from aaestro.protocols.a2a.client import A2AClient

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    class _T(SdkPeerTransport):
        def _new_http(self):
            http = super()._new_http()
            http._transport = httpx.MockTransport(handler)  # noqa: SLF001
            return http

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    client = A2AClient(
        agent=CALLER,
        allowlist=allowlist,
        transport=_T(agent=CALLER, addresses={CALLEE: (BASE_URL,)}),
    )

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    assert (exc_info.value.code, exc_info.value.retryable) == ("A2A_002", True)


@pytest.mark.parametrize(
    ("status", "code", "retryable", "cutoff"),
    [
        # 스트림이 열리기 전의 과부하 · 일시 중단 — 태스크는 받아지지 않았다
        (408, "A2A_002", True, False),
        (503, "A2A_002", True, False),
        (429, "A2A_002", True, False),
        # 앞단이 실행 중에 낸 것일 수 있다 — 끊김
        (502, "A2A_003", False, True),
        (504, "A2A_003", False, True),
        (500, "A2A_003", False, True),
        # 주소 · 인증 · 요청 문제 — 답이 왔고 다시 보내도 같다
        (404, "A2A_003", False, False),
        (401, "A2A_003", False, False),
    ],
)
async def test_a_stream_http_status_error_is_classified_by_status(status, code, retryable, cutoff):
    from aaestro.protocols.a2a.client import A2AClient

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    client = A2AClient(
        agent=CALLER,
        allowlist=allowlist,
        transport=_mock_http_transport(lambda request: httpx.Response(status)),
    )

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    assert (exc_info.value.code, exc_info.value.retryable) == (code, retryable)
    assert bool(exc_info.value.details.get("cutoff")) is cutoff


@pytest.mark.parametrize(
    ("card_response", "code", "retryable"),
    [
        (lambda r: httpx.Response(404), "A2A_003", False),
        (lambda r: httpx.Response(403), "A2A_003", False),
        (lambda r: httpx.Response(200, content=b"{not json"), "A2A_003", False),
        (lambda r: httpx.Response(503), "A2A_002", True),
        (lambda r: httpx.Response(429), "A2A_002", True),
        (lambda r: httpx.Response(408), "A2A_002", True),
    ],
)
async def test_an_agent_card_failure_is_split_by_permanence(card_response, code, retryable):
    from aaestro.protocols.a2a.client import A2AClient

    class _T(SdkPeerTransport):
        def _new_http(self):
            http = super()._new_http()
            http._transport = httpx.MockTransport(card_response)  # noqa: SLF001
            return http

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    client = A2AClient(
        agent=CALLER,
        allowlist=allowlist,
        transport=_T(agent=CALLER, addresses={CALLEE: (BASE_URL,)}),
    )

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    assert (exc_info.value.code, exc_info.value.retryable) == (code, retryable)


def test_a_raw_httpx_status_error_is_read_from_its_response():
    from aaestro.protocols.a2a.sdk import _card_failure_is_transient

    def err(status):
        request = httpx.Request("GET", BASE_URL)
        return httpx.HTTPStatusError("x", request=request, response=httpx.Response(status))

    assert _card_failure_is_transient(err(503)) is True
    assert _card_failure_is_transient(err(404)) is False


async def test_a_permanent_card_failure_does_not_echo_the_card_url():
    from aaestro.protocols.a2a.client import A2AClient

    class _T(SdkPeerTransport):
        def _new_http(self):
            http = super()._new_http()
            http._transport = httpx.MockTransport(lambda r: httpx.Response(404))  # noqa: SLF001
            return http

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    client = A2AClient(
        agent=CALLER,
        allowlist=allowlist,
        transport=_T(agent=CALLER, addresses={CALLEE: (BASE_URL,)}),
    )

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    assert BASE_URL not in str(exc_info.value.__cause__)
    assert "HTTPStatusError" in str(exc_info.value.__cause__) or "404" in str(
        exc_info.value.__cause__
    )
    assert exc_info.value.details["status"] == 404


def _card_via(handler) -> SdkPeerTransport:
    class _T(SdkPeerTransport):
        def _new_http(self):
            http = super()._new_http()
            http._transport = httpx.MockTransport(handler)  # noqa: SLF001
            return http

    return _T(agent=CALLER, addresses={CALLEE: (BASE_URL,)})


def _refuse_card(request):
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    ("transport", "marker"),
    [
        (lambda: _mock_http_transport(lambda r: httpx.Response(404)), "404"),
        (lambda: _mock_http_transport(lambda r: httpx.Response(500)), "500"),
        (
            lambda: _mock_http_transport(_raises(lambda r: httpx.ReadTimeout("t", request=r))),
            "Read",
        ),
        (lambda: _card_via(lambda r: httpx.Response(404)), "404"),
        (lambda: _card_via(lambda r: httpx.Response(503)), None),
        (lambda: _card_via(_refuse_card), None),
    ],
)
async def test_what_the_model_reads_never_carries_the_peer_url(transport, marker):
    """모델 본문 (`tool_failure`) 에 peer URL 이 없고 구분되는 사유는 남는다 (#792)."""
    from aaestro.agentd.executor import tool_failure
    from aaestro.protocols.a2a.client import A2AClient

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    client = A2AClient(agent=CALLER, allowlist=allowlist, transport=transport())

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    class Call:
        id = "c"
        name = "ask_peer"

    body = tool_failure(Call(), exc_info.value).content
    assert "planner.test" not in body
    if marker is not None:
        assert marker in body


class _RecordingTransport(SdkPeerTransport):
    """실제 ``build_message`` 를 지나는 SDK transport — 스트림 요청이 나갔는지만 센다."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.requests: list[pb.SendMessageRequest] = []

    async def _client(self, callee, address, *, token, headers):
        requests = self.requests

        class _Recording:
            async def send_message(self, request):
                requests.append(request)
                response = pb.StreamResponse()
                response.task.id = "t"
                response.task.status.state = pb.TASK_STATE_COMPLETED
                yield response

        return _Recording()


async def test_call_unpaired_surrogate_input_through_sdk_is_val_002_not_a_breaker_failure():
    """짝 없는 surrogate 는 ``pb.Part`` 에서 터져 A2A_003 cutoff 로 breaker 가 셌다 (#812)."""
    from aaestro.protocols.a2a.client import A2AClient

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    transport = _RecordingTransport(agent=CALLER, addresses={CALLEE: (BASE_URL,)})
    client = A2AClient(agent=CALLER, allowlist=allowlist, transport=transport)

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task(input={"q": "\ud800"}))

    # breaker 를 먼저 본다 — 고치기 전에는 여기서 실패 1 로 드러난다
    assert client._breaker(CALLEE)._failures == 0
    assert transport.requests == []
    assert exc_info.value.code == ErrorCode.VAL_002
    assert exc_info.value.retryable is False


# --- 레플리카 분산 (#853) -------------------------------------------------------

REPLICA_URLS = ("http://planner-0.test", "http://planner-1.test")


class _ByHost(httpx.AsyncBaseTransport):
    """호스트별로 다른 전송에 넘기고 (메서드, 호스트) 를 남기는 라우터 — 레플리카 둘을 흉내 낸다."""

    def __init__(self, routes):
        self.routes = routes
        self.hits: list[tuple[str, str]] = []

    async def handle_async_request(self, request):
        self.hits.append((request.method, request.url.host))
        return await self.routes[request.url.host].handle_async_request(request)


class _Replicated(SdkPeerTransport):
    def __init__(self, router):
        super().__init__(agent=CALLER, addresses={CALLEE: REPLICA_URLS})
        self._router = router

    def _new_http(self):
        http = super()._new_http()
        http._transport = self._router  # noqa: SLF001
        return http


def _completing(url):
    async def handler(task):
        return TaskResult.completed(task, output={"served_by": url})

    return httpx.ASGITransport(app=serve(guard_for((CALLER, CALLEE)), handler, url=url))


def _home(task_id):
    from aaestro.core.routing import rendezvous

    return max(REPLICA_URLS, key=lambda url: rendezvous(task_id, url))


def _other(url):
    return next(u for u in REPLICA_URLS if u != url)


def _host(url):
    return httpx.URL(url).host


def _replicated(routes=None):
    routes = routes or {}
    router = _ByHost({_host(u): routes.get(u) or _completing(u) for u in REPLICA_URLS})
    return _Replicated(router), router


async def _send(transport, task):
    issued = issue_token(SECRET, Edge(caller=CALLER, callee=CALLEE))
    return await transport.send(callee=CALLEE, task=task, token=issued, headers={})


async def test_send_same_task_id_reaches_its_rendezvous_replica_every_time():
    transport, router = _replicated()
    task = make_task()

    results = [await _send(transport, task) for _ in range(3)]

    assert {r.output["served_by"] for r in results} == {_home(task.task_id)}
    assert {host for method, host in router.hits if method == "POST"} == {
        _host(_home(task.task_id))
    }


async def test_send_many_task_ids_spread_over_every_replica():
    transport, _ = _replicated()

    served = {
        (await _send(transport, make_task(task_id=f"task-{n}"))).output["served_by"]
        for n in range(32)
    }

    assert served == set(REPLICA_URLS)


def _down(request):
    raise httpx.ConnectError("refused", request=request)


def _card_then(post):
    """카드는 주되 태스크 POST 는 ``post`` 가 답하는 레플리카."""
    from google.protobuf import json_format

    def handler(request):
        if request.method == "GET":
            card = json_format.MessageToJson(peer_card(f"http://{request.url.host}"))
            return httpx.Response(200, content=card, headers={"content-type": "application/json"})
        return post(request)

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(lambda: httpx.MockTransport(_down), id="card-connect-error"),
        pytest.param(lambda: _card_then(_down), id="post-connect-error"),
        pytest.param(lambda: _card_then(lambda r: httpx.Response(503)), id="post-503"),
    ],
)
async def test_send_home_replica_unreachable_moves_to_the_next_replica(failure):
    task = make_task()
    home = _home(task.task_id)
    transport, _ = _replicated({home: failure()})

    result = await _send(transport, task)

    assert result.output["served_by"] == _other(home)


@pytest.mark.parametrize(
    ("post", "code"),
    [
        pytest.param(_raises(lambda r: httpx.ReadError("cut", request=r)), "A2A_003", id="cutoff"),
        pytest.param(lambda r: httpx.Response(404), "A2A_003", id="http-404"),
    ],
)
async def test_send_home_replica_answered_does_not_move_to_the_next_replica(post, code):
    task = make_task()
    home = _home(task.task_id)
    transport, router = _replicated({home: _card_then(post)})

    with pytest.raises(AaestroError) as exc_info:
        await _send(transport, task)

    assert exc_info.value.code == code
    assert _host(_other(home)) not in {host for _, host in router.hits}


async def test_send_home_replica_undecidable_acc_002_does_not_move_to_the_next_replica():
    from a2a.utils.errors import A2AError

    from aaestro.protocols.a2a.errors import undecidable

    task = make_task()
    home = _home(task.task_id)
    asked: list[str] = []

    class _T(SdkPeerTransport):
        async def _client(self, callee, address, *, token, headers):
            asked.append(address)

            class _Refusing:
                async def send_message(self, request):
                    raise A2AError(message=str(undecidable(CALLER, CALLEE)))
                    yield  # pragma: no cover - async generator 로 만든다

            return _Refusing()

    with pytest.raises(AaestroError) as exc_info:
        await _send(_T(agent=CALLER, addresses={CALLEE: REPLICA_URLS}), task)

    assert exc_info.value.code == ErrorCode.ACC_002
    assert asked == [home]


async def test_call_one_replica_down_does_not_count_against_the_breaker():
    from aaestro.protocols.a2a.client import A2AClient

    tasks = [make_task(task_id=f"task-{n}") for n in range(8)]
    victim = REPLICA_URLS[0]
    transport, _ = _replicated({victim: httpx.MockTransport(_down)})
    client = A2AClient(agent=CALLER, allowlist=allowlist((CALLER, CALLEE)), transport=transport)

    for task in tasks:
        result = await client.call(CALLEE, task)
        assert result.output["served_by"] == REPLICA_URLS[1]

    assert client._breaker(CALLEE)._failures == 0  # noqa: SLF001


async def test_call_every_replica_down_is_one_a2a_002_per_call():
    from aaestro.protocols.a2a.client import A2AClient

    transport, router = _replicated({u: httpx.MockTransport(_down) for u in REPLICA_URLS})
    client = A2AClient(agent=CALLER, allowlist=allowlist((CALLER, CALLEE)), transport=transport)

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    assert (exc_info.value.code, exc_info.value.retryable) == (ErrorCode.A2A_002, True)
    assert {host for _, host in router.hits} == {_host(u) for u in REPLICA_URLS}
    assert client._breaker(CALLEE)._failures == 1  # noqa: SLF001


async def test_execute_token_mode_logs_completion_without_the_caller_claim():
    """토큰 모드의 호출자 이름은 공유 키로 사칭될 수 있다 — 수신 로그에 싣지 않는다 (03 Rule 1)."""
    from structlog.testing import capture_logs

    transport, _ = _replicated()
    task = make_task(task_id="task-logged")
    with capture_logs() as logs:
        await _send(transport, task)

    (line,) = [e for e in logs if e["event"] == "a2a inbound task completed"]
    assert (line["a2a_callee"], line["a2a_task_id"], line["status"]) == (
        CALLEE,
        "task-logged",
        "completed",
    )
    assert "a2a_caller" not in line


# --- 카드 단계의 잘못된 주소 (#1125) -------------------------------------------

# httpx 가 요청을 만들기 전에 InvalidURL 로 거절하는 주소 — HTTPError 계열이 아니다
INVALID_HOST = "ÿ\x80.test"
INVALID_ADDRESS = f"http://{INVALID_HOST}"


def _invalid_address_transport() -> SdkPeerTransport:
    return SdkPeerTransport(agent=CALLER, addresses={CALLEE: (INVALID_ADDRESS,)})


async def test_send_invalid_card_url_is_permanent_a2a_003_without_cutoff_or_url():
    with pytest.raises(AaestroError) as exc_info:
        await _send(_invalid_address_transport(), make_task())

    error = exc_info.value
    assert (error.code, error.retryable) == (ErrorCode.A2A_003, False)
    assert "cutoff" not in error.details
    assert "InvalidURL" in str(error.__cause__)
    text = chain_text(error)
    assert INVALID_HOST not in text
    assert INVALID_ADDRESS not in text
    # str(InvalidURL) 은 호스트를 repr 로 싣는다 (\\x80) — 문자열 대조로는 못 잡아 예외 객체를 본다
    assert _client_errors_in_chain(error) == []


def _client_errors_in_chain(error: BaseException) -> list[str]:
    """원인 사슬에 남은 SDK · httpx 예외 — 둘 다 peer URL 을 든다 (#792)."""
    found: list[str] = []
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if type(current).__module__.split(".")[0] in {"httpx", "a2a"}:
            found.append(type(current).__name__)
        pending += [current.__cause__, current.__context__]
    return found


async def test_call_invalid_card_url_is_not_a_breaker_failure():
    from aaestro.protocols.a2a.client import A2AClient

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    client = A2AClient(agent=CALLER, allowlist=allowlist, transport=_invalid_address_transport())

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    assert client._breaker(CALLEE)._failures == 0  # noqa: SLF001
    assert exc_info.value.code == ErrorCode.A2A_003
    assert "cutoff" not in exc_info.value.details


# --- 카드 단계의 지원하지 않는 스킴 (#1125) ----------------------------------------

# httpcore 연결 풀이 연결을 잡기 전에 스킴만 보고 UnsupportedProtocol 로 거절한다 — 다시 보내도 같다
UNSUPPORTED_ADDRESSES = ("planner.test", "ftp://planner.test")


@pytest.mark.parametrize("address", UNSUPPORTED_ADDRESSES)
async def test_send_unsupported_card_scheme_is_permanent_a2a_003_without_cutoff(address):
    transport = SdkPeerTransport(agent=CALLER, addresses={CALLEE: (address,)})

    with pytest.raises(AaestroError) as exc_info:
        await _send(transport, make_task())

    error = exc_info.value
    assert (error.code, error.retryable) == (ErrorCode.A2A_003, False)
    assert "cutoff" not in error.details
    assert "UnsupportedProtocol" in str(error.__cause__)
    assert "planner.test" not in chain_text(error)
    assert _client_errors_in_chain(error) == []


@pytest.mark.parametrize("address", UNSUPPORTED_ADDRESSES)
async def test_call_unsupported_card_scheme_is_not_a_breaker_failure(address):
    from aaestro.protocols.a2a.client import A2AClient

    allowlist = Allowlist(edges=frozenset({Edge(caller=CALLER, callee=CALLEE)}), secret=SECRET)
    transport = SdkPeerTransport(agent=CALLER, addresses={CALLEE: (address,)})
    client = A2AClient(agent=CALLER, allowlist=allowlist, transport=transport)

    with pytest.raises(AaestroError) as exc_info:
        await client.call(CALLEE, make_task())

    assert client._breaker(CALLEE)._failures == 0  # noqa: SLF001
    assert exc_info.value.code == ErrorCode.A2A_003
    assert "cutoff" not in exc_info.value.details
