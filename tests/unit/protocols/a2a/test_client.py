"""Unit tests for the A2A client, server guard, and AgentCard.

fake peer 로 호출 성공/거부/타임아웃을 검증한다 — 실제 peer 를 띄우지 않는다.
"""

from __future__ import annotations

import errno
import socket

import pytest

from aaestro.core.agent import TaskResult, TaskStatus
from aaestro.core.errors import (
    NETWORK_RETRY,
    AaestroError,
    AaestroErrorPayload,
    ErrorCategory,
    ErrorCode,
)
from aaestro.core.skill import SkillSpec
from aaestro.protocols.a2a.allowlist import Allowlist, Edge
from aaestro.protocols.a2a.card import build_card
from aaestro.protocols.a2a.client import (
    A2A_INFLIGHT_STATES,
    A2AClient,
    A2AServer,
    PeerTransport,
    map_status,
)
from tests.fixtures.builders import make_manifest, make_task

SECRET = b"runtime-secret"


class FakePeer:
    """peer 응답을 스크립트하는 전송 대역."""

    def __init__(self, result: TaskResult | None = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.sent: list[tuple[str, str, int]] = []

    async def send(self, *, callee, task, token, headers):
        self.sent.append((callee, token, task.trace.depth))
        if self._error is not None:
            raise self._error
        return self._result or TaskResult.completed(task, output={"answer": "42"})


def make_client(
    transport=None, *, edges=(("researcher", "planner"),), max_depth: int = 3
) -> A2AClient:
    allowlist = Allowlist(
        edges=frozenset(Edge(caller=c, callee=e) for c, e in edges),
        secret=SECRET,
        max_depth=max_depth,
    )
    return A2AClient(agent="researcher", allowlist=allowlist, transport=transport or FakePeer())


# --- 상태 매핑 ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("completed", TaskStatus.COMPLETED),
        ("failed", TaskStatus.FAILED),
        ("canceled", TaskStatus.CANCELED),
    ],
)
def test_terminal_states_map_to_task_status(state, expected):
    assert map_status(state) == expected


@pytest.mark.parametrize("state", sorted(A2A_INFLIGHT_STATES))
def test_inflight_states_map_to_none(state):
    """진행 중을 종료 상태로 뭉개면 호출자가 완료로 오해한다."""
    assert map_status(state) is None


def test_unknown_state_is_not_silently_interpreted():
    with pytest.raises(ValueError, match="unknown a2a task state"):
        map_status("mystery")


# --- 호출 ---------------------------------------------------------------------


async def test_declared_call_reaches_the_peer():
    peer = FakePeer()
    client = make_client(peer)

    result = await client.call("planner", make_task())

    assert result.status == TaskStatus.COMPLETED
    assert peer.sent[0][0] == "planner"


async def test_undeclared_call_is_rejected_before_transport():
    """caller 측 방어 — 전송까지 가지 않는다."""
    peer = FakePeer()
    client = make_client(peer)

    with pytest.raises(AaestroError) as exc_info:
        await client.call("writer", make_task())

    assert exc_info.value.code == "A2A_004"
    assert peer.sent == []


async def test_call_carries_the_edge_token():
    """peer 는 이 token 으로 caller 를 검증한다."""
    peer = FakePeer()
    client = make_client(peer)

    await client.call("planner", make_task())

    _callee, token, _depth = peer.sent[0]
    assert token == client.allowlist.token_for("researcher", "planner")


async def test_delegation_increments_trace_depth():
    """위임 체인이 깊이로 추적되어야 상한이 의미를 갖는다."""
    peer = FakePeer()
    client = make_client(peer)

    await client.call("planner", make_task())

    _callee, _token, depth = peer.sent[0]
    assert depth == 1


async def test_depth_limit_blocks_the_call():
    client = make_client(max_depth=2)
    deep = make_task()
    deep = deep.model_copy(update={"trace": deep.trace.model_copy(update={"depth": 2})})

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", deep)

    assert exc_info.value.code == "A2A_005"


async def test_unreachable_peer_is_retryable_a2a_002():
    client = make_client(FakePeer(error=ConnectionRefusedError("refused")))

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", make_task())

    assert exc_info.value.code == "A2A_002"
    assert exc_info.value.retryable is True


async def test_unclassified_transport_failure_is_a2a_003_cutoff_not_retryable():
    """전송 뒤일 수 있는 실패 (SSE 프레임 해석 등) 는 재시도하지 않고 breaker 가 센다 (#745)."""
    client = make_client(FakePeer(error=ValueError("bad payload")))

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", make_task())

    assert exc_info.value.code == "A2A_003"
    assert exc_info.value.retryable is False
    assert exc_info.value.details["cutoff"] is True


async def test_peer_failure_is_a2a_003():
    """callee 가 실패로 답하면 재시도해도 같은 결과다."""
    task = make_task()
    failed = TaskResult.failed(
        task,
        AaestroErrorPayload(
            category="internal", code="INTERNAL_001", message="peer exploded", retryable=False
        ),
    )
    client = make_client(FakePeer(result=failed))

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", task)

    assert exc_info.value.code == "A2A_003"
    assert exc_info.value.retryable is False


@pytest.mark.parametrize(("details", "code"), [({"started": False}, "A2A_001"), ({}, "A2A_003")])
async def test_a_failed_result_is_classified_like_the_sdk_path(details, code):
    """transport 가 FAILED 결과를 돌려주는 경로도 시작 전 거절만 A2A_001 이다 (#416)."""
    task = make_task()
    failed = TaskResult.failed(
        task,
        AaestroErrorPayload(
            category="timeout", code="TO_001", message="t", retryable=True, details=details
        ),
    )
    client = make_client(FakePeer(result=failed))

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", task)

    assert exc_info.value.code == code


async def test_peer_failure_carries_the_peer_reason_as_its_cause():
    """details 는 모델에 실리지 않는다 — peer 의 사유는 원인으로 가야 ask_peer 를 고칠 수 있다."""
    task = make_task()
    failed = TaskResult.failed(
        task,
        AaestroErrorPayload(
            category="validation", code="VAL_002", message="request must name a goal"
        ),
    )
    client = make_client(FakePeer(result=failed))

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", task)

    assert str(exc_info.value.__cause__) == "VAL_002: request must name a goal"


async def test_call_timeout_is_a2a_003_cutoff_not_retryable():
    import asyncio

    class Slow:
        async def send(self, *, callee, task, token, headers):
            await asyncio.sleep(10)

    client = make_client(Slow())
    client.timeout_s = 0.01

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", make_task())

    assert exc_info.value.code == "A2A_003"
    assert exc_info.value.retryable is False
    assert exc_info.value.details["cutoff"] is True


async def test_a_dns_failure_is_before_the_send_so_it_is_retryable_a2a_002():
    client = make_client(FakePeer(error=socket.gaierror("no such host")))

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", make_task())

    assert (exc_info.value.code, exc_info.value.retryable) == ("A2A_002", True)


@pytest.mark.parametrize("number", [errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ECONNREFUSED])
async def test_errnos_that_only_occur_before_the_connection_are_retryable_a2a_002(number):
    class _PlainError(OSError):  # OSError(errno) 는 하위 클래스로 바뀐다 — errno 경로만 지나게 한다
        pass

    error = _PlainError()
    error.errno = number
    client = make_client(FakePeer(error=error))

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", make_task())

    assert (exc_info.value.code, exc_info.value.retryable) == ("A2A_002", True)


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ECONNRESET, "x"),
        OSError(errno.EPIPE, "x"),
        OSError(errno.ENETDOWN, "x"),
        OSError("x"),
    ],
)
async def test_errnos_that_can_occur_after_the_send_are_a2a_003_cutoff(error):
    client = make_client(FakePeer(error=error))

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", make_task())

    assert (exc_info.value.code, exc_info.value.retryable) == ("A2A_003", False)
    assert exc_info.value.details["cutoff"] is True


async def test_a_connection_reset_may_be_after_the_send_so_it_is_a2a_003_cutoff():
    """raw 전송 예외도 전송 시점으로 가른다 — 연결 전 (refused) 만 재시도 (#776)."""
    client = make_client(FakePeer(error=ConnectionResetError("reset")))

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", make_task())

    assert exc_info.value.code == "A2A_003"
    assert exc_info.value.retryable is False
    assert exc_info.value.details["cutoff"] is True


async def test_circuit_opens_after_repeated_peer_failures():
    """죽은 peer 를 계속 두드리지 않는다."""
    client = make_client(FakePeer(error=ConnectionRefusedError("gone")))

    for _ in range(5):
        with pytest.raises(AaestroError):
            await client.call("planner", make_task())

    from structlog.testing import capture_logs

    with capture_logs() as logs, pytest.raises(AaestroError) as exc_info:
        await client.call("planner", make_task())

    assert exc_info.value.details.get("reason") == "circuit open"
    (failed,) = [entry for entry in logs if entry["event"] == "a2a call failed"]
    assert failed["error_code"] == "A2A_002"
    assert failed["reason"] == "circuit open"
    assert failed["a2a_callee"] == "planner"


def test_peers_reports_declared_callees():
    client = make_client(edges=(("researcher", "planner"), ("researcher", "writer")))

    assert client.peers() == ("planner", "writer")


def test_fake_peer_satisfies_the_transport_contract():
    assert isinstance(FakePeer(), PeerTransport)


# --- callee 측 방어 -----------------------------------------------------------


def test_server_accepts_a_valid_token():
    allowlist = Allowlist(
        edges=frozenset({Edge(caller="researcher", callee="planner")}), secret=SECRET
    )
    server = A2AServer(agent="planner", allowlist=allowlist)

    server.authorize("researcher", allowlist.token_for("researcher", "planner"))


def test_server_rejects_a_forged_token():
    allowlist = Allowlist(
        edges=frozenset({Edge(caller="researcher", callee="planner")}), secret=SECRET
    )
    server = A2AServer(agent="planner", allowlist=allowlist)

    with pytest.raises(AaestroError) as exc_info:
        server.authorize("researcher", "forged")

    assert exc_info.value.code == "A2A_004"


def test_server_rejects_an_undeclared_caller():
    allowlist = Allowlist(
        edges=frozenset({Edge(caller="researcher", callee="planner")}), secret=SECRET
    )
    server = A2AServer(agent="planner", allowlist=allowlist)

    with pytest.raises(AaestroError) as exc_info:
        server.authorize("intruder", "any")

    assert exc_info.value.code == "A2A_004"


# --- AgentCard ----------------------------------------------------------------


def test_card_is_derived_from_the_manifest():
    manifest = make_manifest()

    card = build_card(manifest)

    assert card.name == manifest.name
    assert card.version == manifest.metadata.version


def test_card_skills_match_the_loaded_tools():
    """수동 작성 card 는 실제 능력과 어긋난다 — 로드된 tool 에서 파생한다."""
    tools = [
        SkillSpec(name="search", description="웹 검색", parameters={"type": "object"}),
        SkillSpec(name="fetch_page", description="본문 추출", parameters={"type": "object"}),
    ]

    card = build_card(make_manifest(), tools)

    assert card.skill_names() == ("search", "fetch_page")
    assert card.skills[0].description == "웹 검색"


def test_card_without_tools_advertises_no_skills():
    assert build_card(make_manifest()).skills == ()


def test_card_reports_declared_capabilities():
    manifest = make_manifest(
        spec={
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/test@0.1.0"},
            "a2a": {"enabled": True, "capabilities": {"streaming": True}},
        }
    )

    card = build_card(manifest)

    assert card.capabilities["streaming"] is True
    assert card.capabilities["push_notifications"] is False


async def test_peer_rejection_does_not_open_the_circuit():
    """A2A_003 은 peer 가 살아서 거부한 것 — 실패로 세면 멀쩡한 peer 가 차단된다."""
    task = make_task()
    failed = TaskResult.failed(
        task,
        AaestroErrorPayload(
            category="internal", code="INTERNAL_001", message="cannot do that", retryable=False
        ),
    )
    client = make_client(FakePeer(result=failed))

    for _ in range(6):
        with pytest.raises(AaestroError) as exc_info:
            await client.call("planner", make_task())
        assert exc_info.value.code == "A2A_003"

    # 6회 거부에도 회로는 닫혀 있어야 한다
    assert client._breaker("planner").can_attempt() is True


async def test_a_refusal_the_transport_already_classified_is_not_rewritten():
    """피호출자의 A2A_004 를 A2A_001 로 뭉개면 연결 회수와 제출 실패가 구분되지 않는다 (#281)."""
    from aaestro.protocols.a2a.errors import not_allowed

    client = make_client(FakePeer(error=not_allowed("researcher", "planner", owner="planner")))

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", make_task())

    assert exc_info.value.code == "A2A_004"


def test_peers_without_an_address_are_not_advertised():
    """연결이 선언돼도 주소가 없으면 보낼 수 없다 — 광고 목록은 실제 호출 가능한 peer 다."""
    client = make_client(edges=(("researcher", "planner"), ("researcher", "writer")))
    client.reachable = ("planner",)

    assert client.peers() == ("planner",)


async def test_call_caps_the_delegated_deadline_at_the_call_timeout():
    """포기한 호출의 태스크가 피호출자에서 돌지 않게 — 위임 마감은 호출 timeout 이하다 (#395)."""
    seen: list[float] = []

    class Recording(FakePeer):
        async def send(self, *, callee, task, token, headers):
            seen.append(task.config.timeout_s)
            return await super().send(callee=callee, task=task, token=token, headers=headers)

    client = make_client(Recording())
    client.timeout_s = 7.0

    await client.call("planner", make_task())

    assert seen == [7.0]


# --- 피호출자 실행이 취소로 끝남 (#420) ----------------------------------------------


async def test_a_peer_run_that_ended_canceled_is_a_failure_not_an_empty_success():
    """피호출자는 새어 나온 취소를 ``canceled`` 로 답한다 — 빈 출력을 성공으로 넘기면 모델이 답을
    받은 줄 안다. 부수효과 여부를 알 수 없으니 재시도 없는 A2A_003 이고, 회로는 열지 않는다."""
    from aaestro.observability.metrics import Metrics

    canceled = TaskResult.canceled(make_task())
    metrics = Metrics()
    client = make_client(FakePeer(result=canceled))
    client = A2AClient(
        agent=client.agent, allowlist=client.allowlist, transport=client.transport, metrics=metrics
    )

    for _ in range(6):
        with pytest.raises(AaestroError) as exc_info:
            await client.call("planner", make_task())
        assert exc_info.value.code == "A2A_003"
        assert exc_info.value.retryable is False
        assert exc_info.value.details["state"] == "canceled"

    assert client._breaker("planner").can_attempt() is True
    assert (
        metrics.registry.get_sample_value(
            "aaestro_a2a_calls_total",
            {"caller": "researcher", "callee": "planner", "status": "failed"},
        )
        == 6.0
    )


# --- 보낼 수 없는 입력 (#812) -----------------------------------------------------


async def test_call_unpaired_surrogate_input_raises_val_002_without_sending():
    """요청이 나가지 않은 입력 문제는 끊김 (A2A_003 cutoff) 이 아니다 — breaker 도 재시도도 없다."""
    peer = FakePeer()
    waits: list[float] = []

    async def record_wait(delay: float) -> None:
        waits.append(delay)

    client = make_client(peer)
    client.retry = NETWORK_RETRY
    client.retry_sleep = record_wait

    for _ in range(5):
        with pytest.raises(AaestroError) as exc_info:
            await client.call("planner", make_task(input={"q": "\ud800"}))

    err = exc_info.value
    assert err.code == ErrorCode.VAL_002
    assert err.category is ErrorCategory.VALIDATION
    assert err.retryable is False
    assert err.__cause__ is None
    assert err.details["field"] == "input"
    assert "\ud800" not in err.message
    # repr 는 짝 없는 surrogate 를 \\ud800 로 이스케이프한다 — 날 값과 이스케이프 둘 다 본다
    assert "\\ud800" not in repr(err.details)
    assert not any("\ud800" in str(value) for value in err.details.values())
    assert peer.sent == []
    assert waits == []
    # 다섯 번 거절돼도 peer 의 circuit 은 닫혀 있다 — 정상 위임이 그대로 간다
    result = await client.call("planner", make_task())
    assert result.status is TaskStatus.COMPLETED


async def test_call_nan_input_raises_val_002_without_sending():
    """NaN 은 JSON 이 아니다 — 결정 · MCP · Control API 와 같이 보내기 전에 거절한다."""
    peer = FakePeer()
    client = make_client(peer)

    with pytest.raises(AaestroError) as exc_info:
        await client.call("planner", make_task(input={"score": float("nan")}))

    err = exc_info.value
    assert (err.code, err.retryable) == (ErrorCode.VAL_002, False)
    assert err.details["kind"] == "not_encodable"
    assert err.__context__ is None
    assert peer.sent == []


async def test_call_unreachable_failure_logs_the_cause_kind():
    """A2A_002 의 사유 (예외 종류 이름) 가 실패 로그에 남아야 원인을 가른다."""
    from structlog.testing import capture_logs

    client = make_client(FakePeer(error=ConnectionRefusedError("refused")))

    with capture_logs() as logs, pytest.raises(AaestroError):
        await client.call("planner", make_task())

    (failed,) = [entry for entry in logs if entry["event"] == "a2a call failed"]
    assert failed["error_code"] == "A2A_002"
    assert failed["reason"] == "ConnectionRefusedError"
