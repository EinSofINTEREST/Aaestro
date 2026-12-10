"""The callee's response-delivery client — how control plane answers become errors (#372)."""

from __future__ import annotations

import json

import httpx
import pytest

from aaestro.agentd.delivery import DELIVER_PATH, ResponseDelivery
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.orchestrator.access_api import DELIVER_ROUTE

TICKET = "a" * 64


def delivery(handler) -> ResponseDelivery:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://cp")
    return ResponseDelivery(agent="planner", base_url="http://cp", credential="me", http=http)


async def test_the_answer_carries_the_task_and_comes_back_as_the_output():
    sent: list[httpx.Request] = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"output": {"report": "cut"}})

    output = await delivery(handler)(TICKET, "run-1", "t-1", {"report": "\ud800long"})

    assert output == {"report": "cut"}
    (request,) = sent
    assert request.url.path == DELIVER_PATH == DELIVER_ROUTE
    assert request.headers["authorization"] == "Bearer me"
    body = json.loads(request.content)
    assert (body["ticket_hash"], body["run_id"], body["a2a_task_id"]) == (TICKET, "run-1", "t-1")
    assert "caller" not in body, "호출자는 control plane 이 확인 기록으로 정한다"


@pytest.mark.parametrize(
    ("response", "code", "category", "details"),
    [
        (httpx.Response(200, json={"output": "not a dict"}), "ACC_002", "network", {}),
        (httpx.Response(200, text="garbage"), "ACC_002", "network", {}),
        (httpx.Response(500, json={"error": {"code": "INTERNAL_001"}}), "ACC_002", "network", {}),
        (httpx.Response(401), "ACC_001", "forbidden", {}),
        (
            httpx.Response(400, json={"error": {"code": "VAL_002", "details": {"kind": "budget"}}}),
            "VAL_002",
            "validation",
            {"kind": "budget"},
        ),
        (httpx.Response(400, json={"error": {"code": "VAL_002"}}), "VAL_002", "validation", {}),
        (httpx.Response(500, json={"error": {"code": "GRAPH_001"}}), "GRAPH_001", "graph", {}),
    ],
)
async def test_refusals_map_to_existing_codes_without_the_received_text(
    response, code, category, details
):
    with pytest.raises(AaestroError) as exc_info:
        await delivery(lambda _r: response)(TICKET, "run-1", "t-1", {"a": 1})

    err = exc_info.value
    assert (err.code, err.category, err.details) == (code, ErrorCategory(category), details)
    assert err.retryable is (code == ErrorCode.ACC_002)
    assert "garbage" not in err.message
