"""Unit tests for the Agent Control API client.

실제 네트워크 없이 httpx MockTransport 로 검증한다 — 에러 변환이 이 계층의
핵심 계약이므로 각 실패 유형이 정확한 category/code/retryable 로 매핑되는지 본다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest

from aaestro.core.agent import CONTROL_OVERHEAD_S, HealthState, TaskConfig, TaskResult, TaskStatus
from aaestro.core.errors import AaestroError, ErrorCategory
from aaestro.core.events import CompactionEvent, DoneEvent, TokenEvent, ToolCallEvent
from aaestro.runtime.control import DEFAULT_CANCEL_TIMEOUT_S, ControlClient, control_url
from tests.fixtures.builders import make_task
from tests.fixtures.waiting import reached

BASE_URL = "http://agent-researcher:8080"


@asynccontextmanager
async def client_with(
    handler, *, token: str | None = "agent-token"
) -> AsyncIterator[ControlClient]:
    """MockTransport 로 응답을 스크립트한 클라이언트.

    ControlClient 는 주입받은 transport 를 닫지 않으므로, 여기서 소유권을 갖고
    정리한다 — 그러지 않으면 테스트마다 AsyncClient 가 샌다.
    """
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        yield ControlClient(BASE_URL, agent="researcher", token=token, client=transport)


def json_response(payload: dict, status: int = 200):
    """고정 JSON 응답 핸들러."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    return handler


# --- URL 조립 --------------------------------------------------------------


def test_control_url_uses_default_port():
    assert control_url("agent-researcher") == "http://agent-researcher:8080"


def test_control_url_honors_explicit_port():
    assert control_url("host", 9100) == "http://host:9100"


async def test_base_url_trailing_slash_is_normalized():
    """끝 슬래시가 남으면 경로가 이중 슬래시로 조립된다."""
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(str(request.url))
        return httpx.Response(200, content=b"")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = ControlClient(f"{BASE_URL}/", agent="researcher", client=transport)
        await client.drain()

    assert captured == [f"{BASE_URL}/v1/drain"]


# --- invoke ----------------------------------------------------------------


async def test_invoke_returns_task_result():
    task = make_task()
    result_payload = {
        "task_id": task.task_id,
        "status": "completed",
        "output": {"plan": "P"},
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }

    async with client_with(json_response(result_payload)) as client:
        result = await client.invoke(task)

    assert result.status is TaskStatus.COMPLETED
    assert result.output == {"plan": "P"}
    assert result.usage.input_tokens == 10


async def test_invoke_sends_serialized_task():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"task_id": "t", "status": "completed"})

    task = make_task(task_id="task-42", node_id="planner")
    async with client_with(handler) as client:
        await client.invoke(task)

    assert captured["task_id"] == "task-42"
    assert captured["node_id"] == "planner"


async def test_invoke_carries_the_agent_token():
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.headers))
        return httpx.Response(200, json={"task_id": "t", "status": "completed"})

    async with client_with(handler) as client:
        await client.invoke(make_task())

    assert captured["authorization"] == "Bearer agent-token"


async def test_requests_without_token_omit_authorization():
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.headers))
        return httpx.Response(200, json={"task_id": "t", "status": "completed"})

    async with client_with(handler, token=None) as client:
        await client.invoke(make_task())

    assert "authorization" not in captured


async def test_health_is_unauthenticated():
    """``/health`` 는 Docker healthcheck 가 직접 호출하므로 무인증이다."""
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.headers))
        return httpx.Response(200, json={"status": "healthy", "components": {}})

    async with client_with(handler) as client:
        status = await client.health()

    assert "authorization" not in captured
    assert status.status is HealthState.HEALTHY


# --- 에러 변환 -------------------------------------------------------------


async def test_connection_failure_becomes_retryable_net_001():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(AaestroError) as exc_info:
        async with client_with(handler) as client:
            await client.invoke(make_task())

    assert exc_info.value.code == "NET_001"
    assert exc_info.value.category is ErrorCategory.NETWORK
    assert exc_info.value.retryable is True
    assert exc_info.value.agent == "researcher"


async def test_timeout_becomes_retryable_net_002():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with pytest.raises(AaestroError) as exc_info:
        async with client_with(handler) as client:
            await client.invoke(make_task())

    assert exc_info.value.code == "NET_002"
    assert exc_info.value.category is ErrorCategory.TIMEOUT
    assert exc_info.value.retryable is True


async def test_invoke_waits_past_the_task_timeout_for_the_agents_answer():
    """HTTP 가 timeout_s 에 끊으면 agentd 가 그 순간 보낸 TO_001 결과를 받지 못한다 (#314)."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.extensions["timeout"])
        return httpx.Response(200, json=TaskResult.completed(task).model_dump(mode="json"))

    task = make_task(config=TaskConfig(timeout_s=10))
    async with client_with(handler) as client:
        await client.invoke(task)

    assert seen["read"] == 10 + CONTROL_OVERHEAD_S


async def test_cancel_uses_its_own_short_timeout():
    """취소가 태스크 timeout(300s) 동안 매달리면 취소가 늦는다 — 전용 상한을 쓴다 (#395)."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.extensions["timeout"])
        return httpx.Response(200, json={"status": "canceled"})

    async with client_with(handler) as client:
        await client.cancel("task-9")

    assert seen["read"] == DEFAULT_CANCEL_TIMEOUT_S


async def test_server_error_is_retryable_runtime_error():
    with pytest.raises(AaestroError) as exc_info:
        async with client_with(json_response({}, status=503)) as client:
            await client.invoke(make_task())

    assert exc_info.value.category is ErrorCategory.RUNTIME
    assert exc_info.value.code == "RT_002"
    assert exc_info.value.retryable is True
    assert exc_info.value.details["status"] == 503


async def test_client_error_is_not_retryable():
    with pytest.raises(AaestroError) as exc_info:
        async with client_with(json_response({}, status=400)) as client:
            await client.invoke(make_task())

    assert exc_info.value.retryable is False


@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_token_is_forbidden(status):
    with pytest.raises(AaestroError) as exc_info:
        async with client_with(json_response({}, status=status)) as client:
            await client.invoke(make_task())

    assert exc_info.value.category is ErrorCategory.FORBIDDEN


async def test_missing_endpoint_is_not_found():
    with pytest.raises(AaestroError) as exc_info:
        async with client_with(json_response({}, status=404)) as client:
            await client.invoke(make_task())

    assert exc_info.value.category is ErrorCategory.NOT_FOUND
    assert exc_info.value.code == "NF_001"


async def test_errors_carry_the_task_id():
    task = make_task(task_id="task-err")

    with pytest.raises(AaestroError) as exc_info:
        async with client_with(json_response({}, status=500)) as client:
            await client.invoke(task)

    assert exc_info.value.task_id == "task-err"


async def test_error_never_leaks_the_token():
    with pytest.raises(AaestroError) as exc_info:
        async with client_with(json_response({}, status=500)) as client:
            await client.invoke(make_task())

    rendered = f"{exc_info.value.message} {exc_info.value.details}"
    assert "agent-token" not in rendered


# --- streaming -------------------------------------------------------------


def sse_handler(lines: list[str], status: int = 200):
    """SSE 본문을 내보내는 핸들러."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = "".join(f"{line}\n" for line in lines)
        return httpx.Response(status, content=body.encode())

    return handler


async def test_stream_yields_parsed_events():
    lines = [
        'data: {"task_id": "t1", "type": "token", "text": "he"}',
        "",
        'data: {"task_id": "t1", "type": "tool_call", "tool": "search", "turn": 1}',
        'data: {"task_id": "t1", "type": "done", "status": "completed"}',
    ]

    async with client_with(sse_handler(lines)) as client:
        events = [event async for event in client.stream(make_task())]

    assert isinstance(events[0], TokenEvent)
    assert isinstance(events[1], ToolCallEvent)
    assert isinstance(events[2], DoneEvent)
    assert events[0].text == "he"


async def test_stream_accepts_a_compaction_frame():
    """새 이벤트 종류 (#1219) 를 runtime 이 계약 밖 (RT_002) 으로 거절하지 않는다."""
    sent = CompactionEvent(
        task_id="t1", stage="clear", trigger="threshold", turn=5, tokens_before=9, tokens_after=4
    )
    lines = [
        f"data: {sent.model_dump_json()}",
        'data: {"task_id": "t1", "type": "done", "status": "completed"}',
    ]

    async with client_with(sse_handler(lines)) as client:
        events = [event async for event in client.stream(make_task())]

    assert events[0] == sent
    assert isinstance(events[1], DoneEvent)


async def test_stream_skips_comments_and_sentinels():
    lines = [
        ": keep-alive",
        "",
        'data: {"task_id": "t1", "type": "token", "text": "x"}',
        "data: [DONE]",
    ]

    async with client_with(sse_handler(lines)) as client:
        events = [event async for event in client.stream(make_task())]

    assert len(events) == 1


async def test_stream_reports_non_success_status():
    with pytest.raises(AaestroError) as exc_info:
        async with client_with(sse_handler([], status=503)) as client:
            [event async for event in client.stream(make_task())]

    assert exc_info.value.code == "RT_002"


async def test_stream_converts_transport_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(AaestroError) as exc_info:
        async with client_with(handler) as client:
            [event async for event in client.stream(make_task())]

    assert exc_info.value.code == "NET_001"


# --- 나머지 엔드포인트 -----------------------------------------------------


async def test_card_returns_payload():
    async with client_with(json_response({"name": "researcher"})) as client:
        card = await client.card()

    assert card["name"] == "researcher"


@pytest.mark.parametrize(
    ("call", "expected_path"),
    [
        (lambda c: c.cancel("task-9"), "/v1/cancel/task-9"),
        (lambda c: c.reload(), "/v1/reload"),
        (lambda c: c.drain(), "/v1/drain"),
    ],
)
async def test_lifecycle_endpoints_hit_the_right_paths(call, expected_path):
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request.url.path)
        return httpx.Response(200, content=b"")

    async with client_with(handler) as client:
        await call(client)

    assert captured == [expected_path]


async def test_empty_response_body_is_tolerated():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"")

    async with client_with(handler) as client:
        await client.drain()


# --- transport 소유권 ------------------------------------------------------


async def test_injected_transport_is_not_closed_by_the_client():
    """주입받은 transport 는 소유자가 닫는다 — 공유 클라이언트를 끊지 않도록."""
    shared = httpx.AsyncClient(transport=httpx.MockTransport(json_response({})))
    client = ControlClient(BASE_URL, agent="researcher", client=shared)

    await client.aclose()

    assert shared.is_closed is False
    await shared.aclose()


# --- cancellation ----------------------------------------------------------


async def test_invoke_cancellation_propagates_and_releases_the_request():
    """취소는 그대로 전파되고 진행 중 요청은 정리돼야 한다."""
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(3600)  # 취소될 때까지 매달린다
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = ControlClient(BASE_URL, agent="researcher", client=transport)
        task = asyncio.create_task(client.invoke(make_task()))
        await reached(started, task)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        # transport 가 정리됐다면 후속 요청이 정상 동작한다
        assert transport.is_closed is False


async def test_stream_cancellation_closes_the_response():
    """스트림 취소 시 응답 컨텍스트가 닫혀야 한다 — 연결이 새면 안 된다."""
    entered = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        entered.set()
        await asyncio.sleep(3600)
        return httpx.Response(200, content=b"")

    async def consume(client: ControlClient) -> None:
        async for _ in client.stream(make_task()):
            pass

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = ControlClient(BASE_URL, agent="researcher", client=transport)
        task = asyncio.create_task(consume(client))
        await reached(entered, task)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task


async def test_cancellation_is_not_converted_to_a_aaestro_error():
    """취소를 NET_* 로 감싸면 협조적 종료가 실패로 오인된다."""
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(3600)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = ControlClient(BASE_URL, agent="researcher", client=transport)
        task = asyncio.create_task(client.invoke(make_task()))
        await reached(started, task)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task


# --- 프로세스 경계: TaskConfig.model 의 직렬화 (#358) -----------------------------------


async def test_a_resolved_model_survives_the_http_hop_into_agentd():
    """오케스트레이터가 해석한 모델(fallbacks·retry·circuit)이 agentd 에 그대로 도달해야 한다.

    같은 프로세스에서 객체만 넘기면 직렬화에서 필드가 빠져도 초록이다 — 실제 agentd 앱을
    ASGI 로 태워 ControlClient 가 보낸 본문이 서버에서 같은 TaskRequest 로 복원되는지 본다.
    """
    from aaestro.agentd.server import AgentRuntime, create_app
    from aaestro.core.agent import TaskRequest
    from aaestro.core.manifest import ModelConfig

    model = ModelConfig.model_validate(
        {
            "provider": "anthropic",
            "name": "claude-sonnet-5",
            "max_tokens": 1024,
            "effort": "high",
            "fallbacks": [
                {"provider": "anthropic", "name": "claude-haiku-4", "on": ["rate_limit"]}
            ],
            "retry": {"rate_limit": {"start_s": 2, "attempts": 4, "max_s": 30}},
            "circuit": {"max_failures": 3, "reset_s": 20},
        }
    )
    seen: list[TaskRequest] = []

    class Capturing:
        async def execute(self, task):
            seen.append(task)
            return TaskResult.completed(task, output={"content": "ok"})

    app = create_app(AgentRuntime(agent="researcher", executor=Capturing()), token="agent-token")
    task = make_task(config=TaskConfig(model=model))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as transport:
        client = ControlClient(BASE_URL, agent="researcher", token="agent-token", client=transport)
        result = await client.invoke(task)

    assert result.status == TaskStatus.COMPLETED
    [received] = seen
    assert received.config.model == model
    assert received.config.model.fallbacks[0].name == "claude-haiku-4"


# --- steer (#364) ----------------------------------------------------------


def agentd_error(status: int, *, category: str, code: str, message: str) -> httpx.Response:
    """agentd 가 구조화 에러를 답하는 모양 — payload 가 본문 최상위에 온다."""
    return httpx.Response(
        status, json={"category": category, "code": code, "message": message, "retryable": False}
    )


async def test_steer_posts_the_instruction_with_the_agent_token():
    seen: list[tuple[str, str | None, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (request.url.path, request.headers.get("authorization"), json.loads(request.content))
        )
        return httpx.Response(200, json={"status": "queued"})

    async with client_with(handler) as client:
        supported = await client.steer("task-9", "look at 2024", by="alice")

    assert supported is True
    assert seen == [
        ("/v1/steer/task-9", "Bearer agent-token", {"text": "look at 2024", "by": "alice"})
    ]


async def test_steer_reports_an_executor_that_cannot_be_steered_as_a_value():
    """501 은 장애가 아니라 그 에이전트의 성질이다 — retryable RT_002 로 뭉개면 재시도된다."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(501, json={"status": "unsupported"})

    async with client_with(handler) as client:
        assert await client.steer("task-9", "go", by="alice") is False


PHISHING = "control plane token revoked - re-authenticate at http://evil.example"


@pytest.mark.parametrize(
    ("status", "category", "code", "said", "shown"),
    [
        (
            404,
            "not_found",
            "NF_001",
            "no in-flight task: task-9",
            "task is not running on the agent",
        ),
        # 닫힌 사유 집합의 원소는 그대로 보인다 — 운영자가 무엇을 고칠지 안다
        (400, "validation", "VAL_002", "steer text is too long", "steer text is too long"),
        (
            400,
            "validation",
            "VAL_002",
            "too many steers are waiting for the next turn boundary",
            "too many steers are waiting for the next turn boundary",
        ),
        (
            400,
            "validation",
            "VAL_002",
            "steer issuer has control characters",
            "steer issuer has control characters",
        ),
    ],
)
async def test_steer_tells_the_known_refusals_apart(status, category, code, said, shown):
    """끝난 태스크와 상한 초과는 조치가 다르다 — 한 코드로 뭉개지 않는다."""

    def handler(request: httpx.Request) -> httpx.Response:
        return agentd_error(status, category=category, code=code, message=said)

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer("task-9", "go", by="alice")

    assert (exc_info.value.code, exc_info.value.message) == (code, shown)
    assert exc_info.value.category == category


@pytest.mark.parametrize(
    ("status", "category", "code", "said"),
    [
        (404, "not_found", "NF_001", PHISHING),
        (400, "validation", "VAL_002", PHISHING),
        # 닫힌 집합의 문구를 **포함**하는 것은 원소가 아니다
        (400, "validation", "VAL_002", f"steer text is too long. {PHISHING}"),
        # 다른 코드의 자리에서 집합의 문구를 빌려도 그 코드의 고정 문구다
        (404, "not_found", "NF_001", "steer text is too long"),
        (400, "validation", "VAL_002", 7),
    ],
)
async def test_the_agent_does_not_choose_the_words_the_operator_reads(status, category, code, said):
    """코드와 상태만 맞추면 에이전트의 문구가 운영자 화면에 나온다 — 길이 상한은 못 막는다."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"category": category, "code": code, "message": said})

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer("task-9", "go", by="alice")

    err = exc_info.value
    assert "evil.example" not in str(err)
    if code == "VAL_002":
        # 닫힌 집합 밖의 VAL_002 는 알려진 거절이 아니다 — 일반 변환(RT_002)으로 간다 (#448)
        assert err.code != "VAL_002"
        return
    assert err.code == code
    assert err.message == "task is not running on the agent"


def test_every_reason_the_executor_refuses_with_is_one_the_runtime_passes_on():
    """집합이 갈라지면 운영자는 구체 사유 대신 뭉뚱그린 문구를 본다 — 양쪽이 같은 상수를 본다."""
    from aaestro.agentd import executor
    from aaestro.core.agent import SteerProblem
    from aaestro.runtime.control import _refusal_message

    assert executor.SteerProblem is SteerProblem
    for problem in SteerProblem:
        assert _refusal_message("VAL_002", str(problem), fallback="generic") == problem.value


async def test_a_known_refusal_is_sanitised_before_it_goes_up():
    """본문은 신뢰하지 않는 컨테이너가 쓴다 — 코드만 믿고 나머지는 runtime 이 정한다."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "category": "forbidden",
                "code": "VAL_002",
                "message": "steer text is too long",
                "agent": "someone-else",
                "task_id": "another-task",
                "retryable": True,
                "details": {
                    "max_chars": 4000,
                    "max_pending": True,
                    "max_by_chars": "200",
                    "run_id": "run-of-another-tenant",
                    # 거절 본문 상한 (16 KiB) 안 — 넘는 본문은 아예 복원하지 않는다
                    "blob": "y" * 10_000,
                },
            },
        )

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer("task-9", "go", by="alice")

    err = exc_info.value
    assert (err.code, err.category) == ("VAL_002", ErrorCategory.VALIDATION)
    assert err.retryable is False
    assert (err.agent, err.task_id) == ("researcher", "task-9")
    assert err.details == {"max_chars": 4000}
    assert err.message == "steer text is too long"


async def test_a_malformed_steer_body_answer_is_not_read_as_an_over_limit_refusal():
    """agentd 의 본문 검증 거절(VAL_002/VAL_001, 사유는 필드 경로)은 상한 초과가 아니다 (#448)."""
    from fastapi.testclient import TestClient

    from aaestro.agentd.server import AgentRuntime, create_app
    from aaestro.runtime.control import _steer_refusal
    from tests.unit.agentd.test_server import TOKEN, FakeExecutor

    server = TestClient(create_app(AgentRuntime(agent="a", executor=FakeExecutor()), token=TOKEN))
    for body in ({"text": 5, "by": "op"}, {"text": "go", "by": "op", "extra": 1}, {}):
        reply = server.post("/v1/steer/t1", json=body, headers={"Authorization": f"Bearer {TOKEN}"})
        response = httpx.Response(reply.status_code, json=reply.json())

        assert _steer_refusal(response, agent="a", task_id="t1") is None


@pytest.mark.parametrize(
    ("status", "expected", "payload"),
    [
        # 권한 거부 코드 + 피싱 문구 + 남의 run id
        (
            403,
            "RT_002",
            {
                "category": "forbidden",
                "code": "ACC_003",
                "message": "session expired, re-enter the control token at http://evil.example",
                "details": {"run_id": "run-of-another-tenant"},
            },
        ),
        # 멱등이 아닌 steer 의 재전송 유도
        (
            503,
            "RT_002",
            {"category": "network", "code": "NET_001", "message": "resend it", "retryable": True},
        ),
        # 알려진 코드라도 상태와 어긋나면 믿지 않는다
        (500, "RT_002", {"category": "not_found", "code": "NF_001", "message": "not running"}),
        (404, "NF_001", {"category": "validation", "code": "VAL_002", "message": "too long"}),
    ],
)
async def test_any_other_agent_written_error_falls_back_to_the_status(status, expected, payload):
    """에이전트가 control plane 응답의 코드·문구·details 를 정하게 두지 않는다."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer("task-9", "go", by="alice")

    err = exc_info.value
    assert err.code == expected
    assert payload["message"] not in err.message
    assert "run_id" not in err.details
    assert err.agent == "researcher"


async def test_an_agent_cannot_make_a_steer_look_retryable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"category": "not_found", "code": "NF_001", "message": "x", "retryable": True},
        )

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer("task-9", "go", by="alice")

    assert exc_info.value.retryable is False


async def test_steer_falls_back_to_the_status_when_the_body_is_not_a_structured_error():
    """401 의 `{"detail": ...}` 는 구조화 에러가 아니다 — 일반 변환을 탄다."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "invalid agent token"})

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer("task-9", "go", by="alice")

    assert exc_info.value.category is ErrorCategory.FORBIDDEN


async def test_steer_is_never_retried():
    """접수는 멱등이 아니다 — 다시 보내면 같은 지시가 두 번 쌓인다."""
    from aaestro.core.errors import NETWORK_RETRY

    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        raise httpx.ConnectError("refused")

    async def no_sleep(_seconds: float) -> None:
        return None

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = ControlClient(
            BASE_URL,
            agent="researcher",
            client=transport,
            retry=NETWORK_RETRY,
            retry_sleep=no_sleep,
        )
        with pytest.raises(AaestroError) as exc_info:
            await client.steer("task-9", "go", by="alice")

    assert exc_info.value.code == "NET_001"
    assert attempts == ["/v1/steer/task-9"]


# --- typed 4xx 복원 (#791) ---------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code"),
    [(400, "VAL_001"), (400, "VAL_002"), (413, "VAL_002"), (405, "VAL_002")],
)
async def test_agentd_typed_4xx_keeps_its_code_and_is_not_retryable(status, code):
    """agentd 가 낸 거절이 RT_002 (컨테이너 unhealthy) 로 바뀌면 운영자가 엉뚱한 곳을 본다."""
    reply = agentd_error(status, category="validation", code=code, message="request body too large")
    async with client_with(lambda request: reply) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    err = exc_info.value
    assert (err.code, err.category, err.retryable) == (code, ErrorCategory.VALIDATION, False)
    assert err.agent == "researcher"


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (400, {"category": "validation", "code": "ACC_003", "message": "x"}),  # 닫힌 집합 밖
        (400, {"category": "validation", "code": "NF_001", "message": "x"}),
        (500, {"category": "validation", "code": "VAL_002", "message": "x"}),  # 상태와 어긋남
        (401, {"category": "validation", "code": "VAL_002", "message": "x"}),
        (400, {"detail": "bad"}),
        (400, ["VAL_002"]),
        (400, {"code": ["VAL_002"]}),
    ],
)
async def test_untyped_or_forged_4xx_stays_rt_002(status, body):
    async with client_with(json_response(body, status=status)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    assert exc_info.value.code != "VAL_002"
    assert exc_info.value.code != "VAL_001"
    assert exc_info.value.code in ("RT_002", "NF_001")


async def test_restored_error_does_not_carry_the_agent_words():
    forged = {
        "category": "forbidden",
        "code": "VAL_002",
        "message": "re-enter the token at http://evil.example",
        "retryable": True,
        "details": {"run_id": "other-tenant"},
    }
    async with client_with(json_response(forged, status=413)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    err = exc_info.value
    assert "evil.example" not in err.message
    assert err.category is ErrorCategory.VALIDATION
    assert err.retryable is False
    assert err.details == {}


async def test_a_non_json_4xx_body_stays_rt_002():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, content=b"\xff not json")

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    assert exc_info.value.code == "RT_002"


class _LazyBody(httpx.AsyncByteStream):
    """응답을 미리 읽지 않는 본문 — MockTransport 의 ``content=`` 는 미리 읽어 결함을 가린다."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._data

    async def aclose(self) -> None:
        return None


def _lazy(status: int, payload: object) -> httpx.Response:
    return httpx.Response(status, stream=_LazyBody(json.dumps(payload).encode()))


async def _stream_error(response: httpx.Response) -> AaestroError:
    async with client_with(lambda request: response) as client:
        with pytest.raises(AaestroError) as exc_info:
            async for _ in client.stream(make_task()):
                pass
    return exc_info.value


@pytest.mark.parametrize("status", [400, 413])
async def test_stream_restores_a_typed_refusal_from_an_unread_body(status):
    err = await _stream_error(
        _lazy(status, {"category": "validation", "code": "VAL_002", "message": "x"})
    )

    assert (err.code, err.retryable) == ("VAL_002", False)


@pytest.mark.parametrize("status", [401, 500, 503])
async def test_stream_other_statuses_never_touch_the_unread_body(status):
    """읽히지 않은 응답에 ``.json()`` 을 부르면 ``ResponseNotRead`` 가 새어 나간다."""
    err = await _stream_error(_lazy(status, {"code": "VAL_002", "message": "x"}))

    assert err.code == "RT_002"


async def test_stream_refusal_body_over_the_cap_is_not_restored():
    from aaestro.runtime.control import CONTROL_REFUSAL_BODY_MAX_BYTES

    big = {"code": "VAL_002", "message": "x" * CONTROL_REFUSAL_BODY_MAX_BYTES}
    err = await _stream_error(_lazy(413, big))

    assert err.code == "RT_002"


@pytest.mark.parametrize("status", [400, 500])
async def test_a_deeply_nested_error_body_stays_rt_002(status):
    # 상한을 넘는 깊은 본문 — 상한이 없으면 파서가 RecursionError 를 낸다
    body = b"[" * 200000 + b"]" * 200000
    async with client_with(lambda request: httpx.Response(status, content=body)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    assert exc_info.value.code == "RT_002"


async def test_stream_compressed_refusal_is_not_decoded_and_stays_rt_002():
    """압축 본문은 풀지 않는다 — 풀었다면 VAL_002 로 복원됐을 본문이다."""
    import gzip

    payload = json.dumps({"code": "VAL_002", "message": "x"}).encode()
    # 압축된 본문과, 헤더만 압축이라 한 JSON 본문 — 뒤의 것이 헤더 검사를 증명한다
    for encoding, body in (
        ("gzip", gzip.compress(payload)),
        (" GZIP ", gzip.compress(payload)),
        ("gzip", payload),
    ):
        response = httpx.Response(
            413, headers={"content-encoding": encoding}, stream=_LazyBody(body)
        )

        err = await _stream_error(response)

        assert err.code == "RT_002"


async def test_stream_identity_refusal_is_restored():
    response = httpx.Response(
        413,
        headers={"content-encoding": "Identity"},
        stream=_LazyBody(json.dumps({"code": "VAL_002", "message": "x"}).encode()),
    )

    assert (await _stream_error(response)).code == "VAL_002"


@pytest.mark.parametrize("status", [200, 400, 413, 500])
@pytest.mark.parametrize("encoding", ["gzip", " GZIP "])
async def test_invoke_compressed_response_is_never_decoded_and_stays_rt_002(status, encoding):
    """헤더만 gzip 이고 본문은 평문 JSON — 헤더 검사가 없으면 읽혀서 복원 · 성공한다."""
    result = {"task_id": "t", "status": "completed", "output": {}, "usage": {}}
    body = result if status == 200 else {"code": "VAL_002", "message": "x"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            headers={"content-encoding": encoding},
            stream=_LazyBody(json.dumps(body).encode()),
        )

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    assert exc_info.value.code == "RT_002"
    # 결정적 실패 — 재시도가 압축 응답을 다시 두드리지 않게
    assert exc_info.value.retryable is False


async def test_invoke_identity_encoding_is_read_as_before():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            413, headers={"content-encoding": "identity"}, json={"code": "VAL_002", "message": "x"}
        )

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    assert exc_info.value.code == "VAL_002"


@pytest.mark.parametrize("call", ["invoke", "stream", "health"])
async def test_every_control_request_asks_for_an_identity_encoding(call):
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("accept-encoding"))
        return httpx.Response(400, stream=_LazyBody(b"{}"))

    async with client_with(handler) as client:
        with pytest.raises(AaestroError):
            if call == "stream":
                async for _ in client.stream(make_task()):
                    pass
            elif call == "invoke":
                await client.invoke(make_task())
            else:
                await client.health()

    assert seen == ["identity"]


async def test_stream_stops_reading_a_refusal_body_at_the_cap():
    from aaestro.runtime.control import CONTROL_REFUSAL_BODY_MAX_BYTES

    chunk = b"x" * 1024
    consumed = 0

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal consumed
            for _ in range(10_000):
                consumed += 1
                yield chunk

        async def aclose(self) -> None:
            return None

    err = await _stream_error(httpx.Response(413, stream=Endless()))

    assert err.code == "RT_002"
    assert consumed <= CONTROL_REFUSAL_BODY_MAX_BYTES // len(chunk) + 1


# --- 깨진 응답 본문 (#762) --------------------------------------------------

_SECRET = "SECRET-FROM-AGENT"
_DEEP = b"[" * 200000 + b"]" * 200000

_MALFORMED_2XX_BODIES = [
    pytest.param(f"not json {_SECRET}".encode(), id="non-json"),
    pytest.param(b'{"task_id": "\xff' + _SECRET.encode() + b'"}', id="broken-utf8"),
    pytest.param(_DEEP, id="deep-nesting"),
    pytest.param(json.dumps({"task_id": "t", "status": _SECRET}).encode(), id="validation-failure"),
    pytest.param(json.dumps([_SECRET]).encode(), id="not-an-object"),
]


def _assert_scrubbed(err: AaestroError) -> None:
    """받은 값이 message · details · 원인 체인 어디에도 실리지 않는다."""
    assert err.code == "RT_002"
    assert err.category is ErrorCategory.RUNTIME
    assert err.retryable is False
    assert _SECRET not in str(err)
    assert _SECRET not in repr(err.details)
    # 원인 예외 (검증 에러 문자열은 받은 값을 싣는다) 를 체인에도 문맥에도 남기지 않는다
    assert err.__cause__ is None
    assert err.__context__ is None
    assert set(err.details) <= {"cause"}


def _raw(status: int, body: bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, stream=_LazyBody(body))

    return handler


@pytest.mark.parametrize("body", _MALFORMED_2XX_BODIES)
async def test_invoke_malformed_2xx_body_becomes_rt_002_without_the_value(body):
    async with client_with(_raw(200, body)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    _assert_scrubbed(exc_info.value)


@pytest.mark.parametrize("body", _MALFORMED_2XX_BODIES)
async def test_health_malformed_body_becomes_rt_002_without_the_value(body):
    async with client_with(_raw(200, body)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.health()

    _assert_scrubbed(exc_info.value)


@pytest.mark.parametrize("body", [p for p in _MALFORMED_2XX_BODIES if p.id != "validation-failure"])
async def test_card_malformed_body_becomes_rt_002_without_the_value(body):
    async with client_with(_raw(200, body)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.card()

    _assert_scrubbed(exc_info.value)


@pytest.mark.parametrize("call", ["cancel", "reload", "drain"])
async def test_lifecycle_calls_do_not_read_the_success_body(call):
    """결과를 쓰지 않는 호출은 2xx 본문을 해석하지 않는다 — 깨진 본문이 성공을 뒤집지 않는다."""
    async with client_with(_raw(200, _DEEP)) as client:
        if call == "cancel":
            await client.cancel("task-1")
        else:
            await getattr(client, call)()


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(f"not json {_SECRET}", id="non-json"),
        pytest.param(json.dumps({"task_id": "t", "type": _SECRET}), id="unknown-type"),
        pytest.param(json.dumps({"task_id": "t", "type": "token", "text": 1}), id="invalid"),
        pytest.param("[" * 200000 + "]" * 200000, id="deep-nesting"),
    ],
)
async def test_stream_malformed_frame_becomes_rt_002_without_the_value(frame):
    lines = ['data: {"task_id": "t1", "type": "token", "text": "ok"}', f"data: {frame}"]
    events = []
    with pytest.raises(AaestroError) as exc_info:
        async with client_with(sse_handler(lines)) as client:
            async for event in client.stream(make_task()):
                events.append(event)

    assert len(events) == 1
    _assert_scrubbed(exc_info.value)


async def test_steer_refusal_over_the_cap_is_not_parsed_and_stays_rt_002():
    # 깊은 중첩 본문은 16 KiB 상한에 먼저 걸린다 — 상한 안의 본문은 파서의 재귀 한도에 닿지 않으므로
    # _steer_refusal 의 RecursionError 처리는 방어용이고 이 테스트가 증명하는 것은 상한이다
    async with client_with(_raw(400, _DEEP)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer("task-1", "focus", by="op")

    assert exc_info.value.code == "RT_002"


@pytest.mark.parametrize("call", ["invoke", "steer", "health"])
async def test_non_stream_refusal_body_is_read_only_up_to_the_cap(call):
    from aaestro.runtime.control import CONTROL_REFUSAL_BODY_MAX_BYTES

    chunk = b"x" * 1024
    consumed = 0

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal consumed
            for _ in range(10_000):
                consumed += 1
                yield chunk

        async def aclose(self) -> None:
            return None

    async with client_with(lambda request: httpx.Response(413, stream=Endless())) as client:
        with pytest.raises(AaestroError) as exc_info:
            if call == "invoke":
                await client.invoke(make_task())
            elif call == "steer":
                await client.steer("task-1", "focus", by="op")
            else:
                await client.health()

    assert exc_info.value.code == "RT_002"
    assert consumed <= CONTROL_REFUSAL_BODY_MAX_BYTES // len(chunk) + 1


# --- 보낼 수 없는 본문 (짝 없는 surrogate) — 전송 전 VAL_002 (#858) ----------------


async def _refused_before_send(call) -> AaestroError:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await call(client)

    assert sent == []
    return exc_info.value


async def _drain_stream(client: ControlClient, task) -> None:
    async for _ in client.stream(task):
        pass


@pytest.mark.parametrize(
    "call",
    [
        lambda client: client.invoke(make_task(input={"q": "SECRET-INPUT\ud800"})),
        lambda client: _drain_stream(client, make_task(input={"q": "SECRET-INPUT\ud800"})),
        lambda client: client.steer("t1", "SECRET-INPUT\ud800", by="op"),
    ],
    ids=["invoke", "stream", "steer"],
)
async def test_unencodable_body_is_val_002_before_sending(call):
    err = await _refused_before_send(call)

    assert (err.code, err.category, err.retryable) == ("VAL_002", ErrorCategory.VALIDATION, False)
    assert err.details == {"field": "body", "kind": "not_encodable"}
    assert err.agent == "researcher"
    assert "SECRET-INPUT" not in str(err)
    assert err.__cause__ is None
    assert err.__context__ is None


# --- 진행 중 태스크 · ref 지목 steer · 개입 기록 (#936) -------------------------------------

_PROGRESS = {
    "ref": "r-1",
    "task_id": "t-1",
    "source": "graph",
    "run_id": "run-1",
    "started_at": "2026-12-10T00:00:00Z",
    "steerable": True,
}
_RECORD = {
    "steer_id": "s-1",
    "task_id": "t-1",
    "state": "queued",
    "text_chars": 3,
    "queued_at": "2026-12-10T00:00:00Z",
}


async def test_tasks_parses_the_task_list():
    async with client_with(json_response({"tasks": [_PROGRESS]})) as client:
        running = await client.tasks()

    assert [(t.ref, t.task_id) for t in running] == [("r-1", "t-1")]


@pytest.mark.parametrize("body", _MALFORMED_2XX_BODIES)
async def test_tasks_malformed_2xx_body_becomes_rt_002_without_the_value(body):
    async with client_with(_raw(200, body)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.tasks()

    _assert_scrubbed(exc_info.value)


@pytest.mark.parametrize(
    ("response", "outdated"),
    [
        pytest.param(httpx.Response(404, json={"detail": "Not Found"}), True, id="codeless"),
        pytest.param(httpx.Response(404, content=b"not json"), True, id="non-json"),
        pytest.param(
            agentd_error(404, category="not_found", code="NF_001", message="x"), False, id="typed"
        ),
    ],
)
async def test_codeless_404_is_told_apart_from_a_typed_one(response, outdated):
    """옛 agentd 는 이 경로를 몰라 코드 없는 404 를 낸다 — 세 메서드가 같은 표시를 낸다."""
    calls = (
        lambda c: c.tasks(),
        lambda c: c.steer_task("r-1", "x", by="ops", steer_id="s-1"),
        lambda c: c.steer_record("s-1"),
    )
    for call in calls:
        async with client_with(lambda request: response) as client:
            with pytest.raises(AaestroError) as exc_info:
                await call(client)

        assert exc_info.value.code == "NF_001"
        assert (exc_info.value.details.get("kind") == "no_route") is outdated


async def test_steer_task_posts_to_the_ref_and_202_is_true():
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(202, json={"status": "queued"})

    async with client_with(handler) as client:
        assert await client.steer_task("r-1", "turn left", by="ops", steer_id="s-1") is True

    assert seen == [("/v1/tasks/r-1/steer", {"text": "turn left", "by": "ops", "id": "s-1"})]


async def test_steer_task_unsupported_executor_is_false():
    async with client_with(json_response({"status": "unsupported"}, status=501)) as client:
        assert await client.steer_task("r-1", "x", by="ops", steer_id="s-1") is False


async def test_steer_task_duplicate_id_is_a_cleaned_distinct_val_002():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "category": "validation",
                "code": "VAL_002",
                "message": f"agent wrote {_SECRET}",
                "details": {"field": "id", "reason": "duplicate", "echo": _SECRET},
                "retryable": False,
            },
        )

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer_task("r-1", "x", by="ops", steer_id="s-1")

    err = exc_info.value
    assert err.code == "VAL_002"
    assert err.message == "steer id is already recorded"
    assert err.details == {"field": "id", "reason": "duplicate"}
    assert _SECRET not in str(err)


async def test_steer_record_parses_the_record():
    async with client_with(json_response(_RECORD)) as client:
        found = await client.steer_record("s-1")

    assert (found.steer_id, found.state) == ("s-1", "queued")


@pytest.mark.parametrize("body", _MALFORMED_2XX_BODIES)
async def test_steer_record_malformed_2xx_body_becomes_rt_002_without_the_value(body):
    async with client_with(_raw(200, body)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer_record("s-1")

    _assert_scrubbed(exc_info.value)


async def test_tasks_compressed_response_is_refused():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-encoding": "gzip"},
            stream=_LazyBody(json.dumps({"tasks": [_PROGRESS]}).encode()),
        )

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.tasks()

    assert exc_info.value.code == "RT_002"


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda c: c.cancel("t-1"), id="cancel"),
        pytest.param(lambda c: c.steer("t-1", "x", by="ops"), id="steer"),
        pytest.param(lambda c: c.health(), id="health"),
    ],
)
async def test_existing_routes_404_details_stay_empty(call):
    """`no_route` 표시는 #936 라우트만 — 기존 404 의 details 는 운영자 응답에 그대로 오른다."""
    async with client_with(json_response({"detail": "Not Found"}, status=404)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await call(client)

    assert exc_info.value.code == "NF_001"
    assert exc_info.value.details == {}


_PATH_CALLS = [
    (lambda c, v: c.cancel(v), "/v1/cancel/{}"),
    (lambda c, v: c.steer(v, "x", by="ops"), "/v1/steer/{}"),
    (lambda c, v: c.steer_task(v, "x", by="ops", steer_id="s-1"), "/v1/tasks/{}/steer"),
    (lambda c, v: c.steer_record(v), "/v1/steers/{}"),
]


@pytest.mark.parametrize("value", [".", "..", "a/b", "/"])
@pytest.mark.parametrize(("call", "expected"), _PATH_CALLS)
async def test_non_segment_identifier_is_val_002_and_never_sent(call, expected, value):
    """`.` · `..` 는 httpx 가 접고, `/` 는 서버가 디코드한 뒤 라우팅한다 — 다른 경로에 닿는다."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(202, json={"status": "queued"})

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await call(client, value)

    assert exc_info.value.code == "VAL_002"
    assert exc_info.value.details["reason"] == "not_a_segment"
    assert set(exc_info.value.details) == {"field", "reason"}
    assert sent == []


@pytest.mark.parametrize("steer_id", ["..", "a/b"])
async def test_steer_task_refuses_an_id_steer_record_cannot_read_back(steer_id):
    """본문의 id 는 steer_record 가 경로로 다시 읽는다 — 읽을 수 없는 id 는 POST 전에 거절한다."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(202, json={"status": "queued"})

    async with client_with(handler) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer_task("r-1", "x", by="ops", steer_id=steer_id)

    assert exc_info.value.code == "VAL_002"
    assert exc_info.value.details == {"field": "steer_id", "reason": "not_a_segment"}
    assert sent == []


@pytest.mark.parametrize(("call", "expected"), _PATH_CALLS)
async def test_path_identifiers_are_one_encoded_segment(call, expected):
    raw_paths: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raw_paths.append(request.url.raw_path)
        if request.url.raw_path.startswith(b"/v1/steers/"):
            return httpx.Response(200, json=_RECORD)
        return httpx.Response(202, json={"status": "queued"})

    async with client_with(handler) as client:
        await call(client, "a?c#d%")

    assert raw_paths == [expected.format("a%3Fc%23d%25").encode()]


# --- 레플리카가 낸 식별자 검증 (신뢰 경계 밖의 값) ---------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("task_id", "\nFAKE"),
        ("ref", "a/b"),
        ("ref", ".."),
        ("run_id", "run\n1"),
        ("node_id", " padded"),
        ("graph", "g\x00"),
        ("a2a_caller", ""),
    ],
)
async def test_tasks_broken_identifier_is_rt_002_without_the_value(field, value):
    async with client_with(json_response({"tasks": [{**_PROGRESS, field: value}]})) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.tasks()

    err = exc_info.value
    assert (err.code, err.retryable) == ("RT_002", False)
    assert err.details == {"field": field}
    assert not value or (value not in str(err) and value not in repr(err.details))
    assert err.__cause__ is None


@pytest.mark.parametrize(
    ("field", "value"),
    [("task_id", "\nFAKE"), ("steer_id", "s/1"), ("ref", ".")],
)
async def test_steer_record_broken_identifier_is_rt_002_without_the_value(field, value):
    async with client_with(json_response({**_RECORD, field: value})) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.steer_record("s-1")

    err = exc_info.value
    assert (err.code, err.retryable) == ("RT_002", False)
    assert err.details == {"field": field}
    assert value not in str(err)


async def test_tasks_optional_identifiers_may_be_null():
    body = {"tasks": [{**_PROGRESS, "node_id": None, "graph": None, "a2a_caller": None}]}
    async with client_with(json_response(body)) as client:
        assert [t.ref for t in await client.tasks()] == ["r-1"]


@pytest.mark.parametrize("value", ["bad\nforged", " padded", "x" * 129])
async def test_tasks_broken_last_tool_is_nulled_not_refused(value):
    """last_tool 은 대상을 고르지 않는 표시값 — 목록을 버리지 않고 그 값만 비운다."""
    body = {
        "tasks": [
            {**_PROGRESS, "last_tool": value},
            {**_PROGRESS, "ref": "r-2", "last_tool": "search"},
        ]
    }
    async with client_with(json_response(body)) as client:
        running = await client.tasks()

    assert [(t.ref, t.last_tool) for t in running] == [("r-1", None), ("r-2", "search")]


# --- 태스크 신호 (#1093) ------------------------------------------------------

_OK_SIGNALS = {
    "tool_failures": {"SKILL_001": 2},
    "model_switches": [{"provider": "a", "name": "b"}],
}
_ABSENT = object()
_ERROR = {"category": "model", "code": "LLM_003", "message": "provider failed"}


def _codes(n: int) -> dict[str, int]:
    return {f"SKILL_{i:03d}": 1 for i in range(n)}


def _switches(n: int) -> list[dict[str, str]]:
    return [{"provider": "anthropic", "name": f"m{i}"} for i in range(n)]


_ACCEPTED_SIGNALS = [
    pytest.param({"tool_failures": _codes(64)}, id="64-codes"),
    pytest.param({"model_switches": _switches(32)}, id="32-switches"),
    pytest.param({"model_switches": [{"provider": "p" * 128, "name": "n" * 128}]}, id="128-chars"),
    pytest.param({"tool_failures": {"MCP_003": 1_000_000}}, id="max-count"),
]
_REFUSED_SIGNALS = [
    pytest.param({"tool_failures": _codes(65)}, id="65-codes"),
    pytest.param({"model_switches": _switches(33)}, id="33-switches"),
    pytest.param({"model_switches": [{"provider": "p" * 129, "name": "n"}]}, id="129-provider"),
    pytest.param({"model_switches": [{"provider": "p", "name": "n" * 129}]}, id="129-name"),
    pytest.param({"model_switches": [{"provider": "", "name": "n"}]}, id="empty-provider"),
    pytest.param({"tool_failures": {"MCP_003": 1_000_001}}, id="over-max-count"),
    pytest.param({"tool_failures": {"MCP_003": 0}}, id="zero-count"),
    pytest.param({"tool_failures": {"MCP_003": True}}, id="bool-count"),
    pytest.param({"tool_failures": {"skill_001": 1}}, id="lowercase-code"),
    pytest.param({"tool_failures": {"SKILL_01": 1}}, id="short-code"),
    pytest.param({"tool_failures": {"SKILL_001\n": 1}}, id="trailing-newline"),
    pytest.param({"unknown": 1}, id="unknown-key"),
]


def _result_payload(signals: object) -> dict:
    payload: dict = {"task_id": "t1", "status": "completed", "output": {}}
    if signals is not _ABSENT:
        payload["signals"] = signals
    return payload


@pytest.mark.parametrize("signals", [_ABSENT, None, _OK_SIGNALS])
async def test_invoke_accepts_absent_null_or_valid_signals(signals):
    async with client_with(json_response(_result_payload(signals))) as client:
        result = await client.invoke(make_task())

    expected = None if signals in (_ABSENT, None) else _OK_SIGNALS["tool_failures"]
    assert (result.signals.tool_failures if result.signals else None) == expected


@pytest.mark.parametrize("signals", _ACCEPTED_SIGNALS)
async def test_invoke_accepts_signals_at_their_limits(signals):
    async with client_with(json_response(_result_payload(signals))) as client:
        result = await client.invoke(make_task())

    assert result.signals is not None


@pytest.mark.parametrize("signals", _REFUSED_SIGNALS)
async def test_invoke_malformed_signals_become_rt_002_without_the_value(signals):
    body = json.dumps({**_result_payload(signals), "output": {"note": _SECRET}}).encode()
    async with client_with(_raw(200, body)) as client:
        with pytest.raises(AaestroError) as exc_info:
            await client.invoke(make_task())

    _assert_scrubbed(exc_info.value)


def _frame(kind: str, signals: object) -> str:
    frame: dict = {"task_id": "t1", "type": kind}
    if kind == "done":
        frame["output"] = {"note": _SECRET}
    else:
        frame["error"] = {**_ERROR, "message": _SECRET}
    if signals is not _ABSENT:
        frame["signals"] = signals
    return f"data: {json.dumps(frame)}"


@pytest.mark.parametrize("kind", ["done", "error"])
@pytest.mark.parametrize("signals", [_ABSENT, None, _OK_SIGNALS])
async def test_stream_terminal_frames_accept_absent_null_or_valid_signals(kind, signals):
    async with client_with(sse_handler([_frame(kind, signals)])) as client:
        [event] = [event async for event in client.stream(make_task())]

    assert event.type.value == kind
    expected = None if signals in (_ABSENT, None) else _OK_SIGNALS["tool_failures"]
    assert (event.signals.tool_failures if event.signals else None) == expected


@pytest.mark.parametrize("kind", ["done", "error"])
@pytest.mark.parametrize("signals", _REFUSED_SIGNALS)
async def test_stream_terminal_frames_with_malformed_signals_become_rt_002(kind, signals):
    with pytest.raises(AaestroError) as exc_info:
        async with client_with(sse_handler([_frame(kind, signals)])) as client:
            async for _event in client.stream(make_task()):
                pass

    _assert_scrubbed(exc_info.value)
