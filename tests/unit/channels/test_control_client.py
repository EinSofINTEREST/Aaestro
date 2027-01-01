"""Channel gateway's control plane client — error conversion and request shape (#366)."""

from __future__ import annotations

import json

import httpx
import pytest

from aaestro.channels.control_client import ControlClient
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode

TOKEN = "channel-token-secret"  # noqa: S105 — 테스트 값


def client(handler) -> ControlClient:
    return ControlClient("http://control/", TOKEN, transport=httpx.MockTransport(handler))


async def failure(handler, call=lambda c: c.get_session("s-1")) -> AaestroError:
    control = client(handler)
    try:
        with pytest.raises(AaestroError) as caught:
            await call(control)
    finally:
        await control.aclose()
    assert TOKEN not in repr(caught.value.details) and TOKEN not in str(caught.value)
    return caught.value


async def test_session_routes_encode_the_id_and_carry_the_message():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/messages"):
            return httpx.Response(
                202, json={"session_id": "s/1", "seq": 1, "result": "queued", "run_id": None}
            )
        return httpx.Response(201, json={"session_id": "s/1"})

    control = client(handler)
    created = await control.create_session({"graph": "g", "input_key": "q"})
    outcome = await control.post_message(
        "s/1", "hi", message_id="ch-1", followup="steer", by="channel:ops:u1"
    )
    await control.aclose()

    create, post = seen
    assert created["session_id"] == "s/1"
    assert json.loads(create.content) == {"target": {"graph": "g", "input_key": "q"}}
    assert post.url.raw_path == b"/v1/sessions/s%2F1/messages"
    assert json.loads(post.content) == {
        "text": "hi", "message_id": "ch-1", "followup": "steer", "by": "channel:ops:u1"
    }  # fmt: skip
    assert outcome["run_id"] == ""  # 없는 run 은 빈 문자열로 맞춘다
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in seen)


@pytest.mark.parametrize(
    "body",
    [
        {"seq": 1, "result": "queued"},
        {"session_id": "s", "seq": True, "result": "queued"},
        {"session_id": "s", "seq": "1", "result": "queued"},
        {"session_id": "s", "seq": 1, "result": 3},
        {"session_id": "s", "seq": 1, "result": "queued", "run_id": 7},
    ],
)
async def test_post_message_unexpected_shape_is_graph_001(body):
    err = await failure(
        lambda r: httpx.Response(202, json=body),
        lambda c: c.post_message("s", "x", message_id="ch-1", followup="new_run", by="b"),
    )

    assert err.code == "GRAPH_001"


async def test_typed_problem_is_restored_with_http_status():
    error = AaestroError(category=ErrorCategory.GRAPH, code=ErrorCode.GRAPH_006,
                         message="exists", retryable=False)  # fmt: skip

    err = await failure(
        lambda r: httpx.Response(409, json={"error": error.payload().model_dump(mode="json")}),
        lambda c: c.post_message("s", "x", message_id="ch-1", followup="new_run", by="b"),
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
        lambda c: c.post_message("s", "\ud800", message_id="ch-1", followup="new_run", by="b"),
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


@pytest.mark.parametrize(
    ("comment", "extra"), [(None, {}), ("nice", {"comment": "nice"})], ids=["bare", "comment"]
)
async def test_rate_posts_the_rating_and_omits_an_absent_comment(comment, extra):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"run_id": "r/1", "seq": 3})

    control = client(handler)
    answer = await control.rate("r/1", "up", "channel:ops:u1", comment)
    await control.aclose()

    (request,) = seen
    assert request.method == "POST"
    assert request.url.raw_path == b"/v1/runs/r%2F1/feedback"
    assert json.loads(request.content) == {"rating": "up", "by": "channel:ops:u1", **extra}
    assert answer == {"run_id": "r/1", "seq": 3}


async def test_not_driven_here_501_is_restored_as_graph_001_with_run_id():
    from aaestro.orchestrator.control import not_driven_here

    body = json.loads(not_driven_here("run-1", "nobody drives it").body)

    err = await failure(lambda r: httpx.Response(501, json=body))

    assert (err.category, err.code) == (ErrorCategory.GRAPH, ErrorCode.GRAPH_001)
    assert err.message == "nobody drives it"
    assert err.details["run_id"] == "run-1"
    assert err.details["http_status"] == "501"


async def test_check_auth_succeeds_only_on_204_with_the_channel_token():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    control = client(handler)
    await control.check_auth()
    await control.aclose()

    (request,) = seen
    assert (request.method, request.url.path) == ("GET", "/v1/auth")
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (httpx.Response(200, text="<html>proxy</html>"), "GRAPH_001"),
        (httpx.Response(200, json={}), "GRAPH_001"),
        (httpx.Response(401, json={"detail": "unauthorized"}), "ACC_001"),
        (httpx.Response(503, text="down"), "NET_001"),
    ],
    ids=["proxy-page", "json-200", "refused", "unavailable"],
)
async def test_check_auth_fails_on_anything_but_204(answer, code):
    err = await failure(lambda r: answer, lambda c: c.check_auth())

    assert err.code == code
