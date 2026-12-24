"""Channel gateway's control plane client — error conversion and request shape (#366)."""

from __future__ import annotations

import json

import httpx
import pytest

from aaestro.channels.control_client import INVOKE_TIMEOUT_S, ControlClient
from aaestro.core.agent import DEFAULT_TASK_TIMEOUT_S
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

TOKEN = "channel-token-secret"  # noqa: S105 — 테스트 값


def client(handler) -> ControlClient:
    return ControlClient("http://control/", TOKEN, transport=httpx.MockTransport(handler))


async def failure(handler, call=lambda c: c.list_deployments()) -> AaestroError:
    control = client(handler)
    try:
        with pytest.raises(AaestroError) as caught:
            await call(control)
    finally:
        await control.aclose()
    assert TOKEN not in repr(caught.value.details) and TOKEN not in str(caught.value)
    return caught.value


async def test_invoke_agent_encodes_name_and_passes_deployment():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "completed", "output": {}})

    control = client(handler)
    await control.invoke_agent("a/b?c", {"q": "x"}, deployment="dep-1")
    await control.aclose()

    (request,) = seen
    assert request.url.raw_path == b"/v1/agents/a%2Fb%3Fc/invoke?deployment=dep-1"
    assert json.loads(request.content) == {"input": {"q": "x"}}
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


def test_invoke_timeout_outlasts_the_task_timeout():
    assert INVOKE_TIMEOUT_S > DEFAULT_TASK_TIMEOUT_S


async def test_typed_problem_is_restored_with_http_status():
    error = AaestroError(category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_006,
                         message="exists", retryable=False)  # fmt: skip

    err = await failure(
        lambda r: httpx.Response(409, json={"error": error.payload().model_dump(mode="json")}),
        lambda c: c.submit_run("dep-1", {"q": "x"}, run_id="ch-1"),
    )

    assert (err.code, err.category, err.retryable) == ("GRAPH_006", ErrorCategory.GRAPH, False)
    assert err.details["http_status"] == "409"


async def test_formless_gateway_status_is_retryable_net_001():
    err = await failure(lambda r: httpx.Response(503, text="<html>busy</html>"))

    assert (err.code, err.category, err.retryable) == ("NET_001", ErrorCategory.NETWORK, True)


async def test_formless_other_status_is_permanent_graph_001():
    err = await failure(lambda r: httpx.Response(404, json={"detail": "nope"}))

    assert (err.code, err.retryable) == ("GRAPH_001", False)
    assert err.details == {"http_status": "404"}


@pytest.mark.parametrize("status", [401, 403])
async def test_formless_auth_refusal_is_acc_001(status):
    err = await failure(lambda r: httpx.Response(status, json={"detail": "nope"}))

    assert (err.code, err.category, err.retryable) == ("ACC_001", ErrorCategory.FORBIDDEN, False)
    assert err.message == "control plane refused the channel token"
    assert err.details == {"http_status": str(status)}


async def test_connect_error_is_net_001_and_timeout_is_net_002():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    refused = await failure(refuse)
    timed_out = await failure(slow)

    assert (refused.code, refused.category, refused.retryable) == ("NET_001", "network", True)
    assert (timed_out.code, timed_out.category, timed_out.retryable) == ("NET_002", "timeout", True)


async def test_malformed_success_body_is_graph_001():
    err = await failure(lambda r: httpx.Response(200, text="not json"))

    assert err.code == "GRAPH_001"


async def test_unencodable_body_is_refused_before_sending():
    seen: list[httpx.Request] = []

    err = await failure(
        lambda r: seen.append(r) or httpx.Response(202, json={}),
        lambda c: c.submit_run("dep-1", {"q": "\ud800"}, run_id="ch-1"),
    )

    assert err.code == ErrorCode.VAL_002
    assert seen == []


async def test_get_run_reads_the_run_view_with_the_channel_token():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "completed", "state": {"r": 1}})

    control = client(handler)
    view = await control.get_run("ch-a/b")
    await control.aclose()

    (request,) = seen
    assert request.method == "GET"
    assert request.url.raw_path == b"/v1/runs/ch-a%2Fb"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert view == {"status": "completed", "state": {"r": 1}}


async def test_not_driven_here_501_is_restored_as_graph_001_with_run_id():
    from aaestro.orchestrator.control import not_driven_here

    body = json.loads(not_driven_here("run-1", "nobody drives it").body)

    err = await failure(lambda r: httpx.Response(501, json=body))

    assert (err.category, err.code) == (ErrorCategory.GRAPH, ErrorCode.GRAPH_001)
    assert err.message == "nobody drives it"
    assert err.details["run_id"] == "run-1"
    assert err.details["http_status"] == "501"
