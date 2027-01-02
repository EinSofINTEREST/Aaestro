"""The SDK's refusals never carry what the request sent (#1304).

SDK 는 거절의 ``error.data`` · ``error.message`` 에 받은 값을 되싣는다. 실제 앱 조립에 보내
응답 본문 전체와 로그에 표식이 없는지 본다.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from a2a.types import a2a_pb2 as pb
from google.protobuf.json_format import MessageToDict

from aaestro.agentd.a2a_server import EDGES_ENV, PORT_ENV, SECRET_ENV, build_a2a_app
from aaestro.core.agent import TaskResult
from aaestro.core.manifest import AgentManifest
from aaestro.observability.metrics import Metrics
from aaestro.protocols.a2a.allowlist import Edge, issue_token
from aaestro.protocols.a2a.sdk import CALLER_HEADER, TOKEN_HEADER, build_message
from aaestro.protocols.a2a.server import SdkRefusalCounter
from tests.fixtures.builders import make_task
from tests.fixtures.keys import PLANNER, RESEARCHER

LEAK = "LEAKED-VALUE"
SIGNING = "runtime-signing-secret"
CREDENTIALS = {
    CALLER_HEADER: RESEARCHER,
    TOKEN_HEADER: issue_token(SIGNING.encode(), Edge(caller=RESEARCHER, callee=PLANNER)),
}


@pytest.fixture
def metrics() -> Metrics:
    return Metrics()


@pytest.fixture
def app(monkeypatch, metrics) -> Any:
    monkeypatch.setenv(SECRET_ENV, SIGNING)
    monkeypatch.setenv(PORT_ENV, "9100")
    monkeypatch.setenv(EDGES_ENV, f"{RESEARCHER}>{PLANNER}")
    declared = Path(f"agents/{PLANNER}/manifest.yaml").read_text(encoding="utf-8")

    async def done(task):
        return TaskResult.completed(task, output={"answer": "ok"})

    return build_a2a_app(
        AgentManifest.model_validate(yaml.safe_load(declared)), done, metrics=metrics
    )


def _request(**fields: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": "probe", "method": "SendMessage", "params": {}, **fields}


def _sent() -> dict[str, Any]:
    task = make_task().model_copy(update={"run_id": "direct-t"})  # run 참여를 묻지 않는 태스크
    return MessageToDict(pb.SendMessageRequest(message=build_message(task)))


async def _post(app: Any, request: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent.test"
    ) as http:
        return await http.post(
            "/",
            content=json.dumps(request),
            headers={"A2A-Version": "1.0", "content-type": "application/json", **headers},
        )


def _counted(metrics: Metrics) -> dict[str, float]:
    return {
        sample.labels["reason"]: sample.value
        for family in metrics.registry.collect()
        if family.name == "aaestro_a2a_refusals"
        for sample in family.samples
        if sample.name.endswith("_total") and sample.value
    }


BAD_PARAMS: dict[str, Any] = {
    "list": [LEAK],
    "unknown-field": {LEAK: 1},
    "nested-unknown-field": {"message": {LEAK: LEAK}},
    "parts-not-a-list": {"message": {"parts": LEAK}},
    "enum": {"message": {"role": LEAK}},
    "metadata-not-an-object": {"metadata": LEAK},
}


@pytest.mark.parametrize("credentials", [CREDENTIALS, {}], ids=["admitted", "anonymous"])
@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage", "GetTask"])
@pytest.mark.parametrize("params", BAD_PARAMS.values(), ids=BAD_PARAMS)
async def test_malformed_params_are_refused_without_the_received_value(
    app, metrics, params, method, credentials, caplog
):
    with caplog.at_level(logging.DEBUG):
        answer = await _post(app, _request(method=method, params=params), credentials)

    found = answer.json()
    assert (answer.status_code, found["id"], found["error"]["code"]) == (200, "probe", -32602)
    assert LEAK not in answer.text and LEAK not in caplog.text
    assert _counted(metrics) == {"malformed": 1.0}


@pytest.mark.parametrize(
    ("request_body", "headers", "code"),
    [
        (_request(params=LEAK), {}, -32600),
        (_request(**{LEAK: 1}), {}, -32600),
        (_request(), {"A2A-Version": LEAK}, -32009),
        (_request(method="SendStreamingMessage"), {"A2A-Version": LEAK}, -32009),
    ],
    ids=["string-params", "extra-field", "version", "version-stream"],
)
async def test_other_sdk_refusals_do_not_echo_either(app, metrics, request_body, headers, code):
    """같은 자리에서 나가는 형제 거절 — -32600 은 ``data``, -32009 는 ``message`` 에 되싣던 것."""
    answer = await _post(app, request_body, headers)

    assert answer.json()["error"]["code"] == code
    assert LEAK not in answer.text
    assert _counted(metrics) == {"malformed": 1.0}


async def test_every_malformed_params_gets_the_same_answer(app):
    """짝 없는 surrogate 의 거절 (#1296) 과 구분되지 않는다."""
    answers = {
        (await _post(app, _request(params=params), {})).text
        for params in [*BAD_PARAMS.values(), {"metadata": "\ud800"}]
    }

    assert len(answers) == 1


@pytest.mark.parametrize("method", ["SendMessage", "SendStreamingMessage"])
async def test_a_well_formed_send_still_completes(app, metrics, method):
    answer = await _post(app, _request(method=method, params=_sent()), CREDENTIALS)

    assert '"error"' not in answer.text and "TASK_STATE_COMPLETED" in answer.text
    assert _counted(metrics) == {}


@pytest.mark.parametrize(
    ("content_type", "chunks"),
    [
        (b"application/json", [b'{"result": {"a":1.10}, ', b' "id":"error"}']),
        (b"application/json", [b'{"error": {"code":-32004, "message":"m"}}']),
        (b"text/event-stream", [b'data: {"error": {"code":-32602}}\n\n', b"data: 1\n\n"]),
    ],
    ids=["result", "guard-refusal", "stream"],
)
async def test_any_other_answer_passes_through_untouched(app, content_type, chunks):
    answered: list[dict[str, Any]] = [
        {"type": "http.response.start", "status": 200, "headers": [(b"content-type", content_type)]}
    ]
    answered += [
        {"type": "http.response.body", "body": chunk, "more_body": n < len(chunks)}
        for n, chunk in enumerate(chunks, start=1)
    ]
    sent = []

    async def downstream(scope, receive, send):
        for n, message in enumerate(answered, start=1):
            await send(message)
            if content_type == b"text/event-stream":
                assert sent == answered[:n]  # 스트림은 모으지 않는다 — 조각마다 바로 나간다

    async def receive():
        body = json.dumps(_request()).encode()
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
    await SdkRefusalCounter(downstream, guard=app.state.guard)(scope, receive, send)

    assert sent == answered
