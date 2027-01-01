"""The Control API caps the request body, draining an oversized one (#774 · #1263)."""

from __future__ import annotations

import json

import pytest

from aaestro.agentd import server
from aaestro.agentd.server import AgentRuntime, create_app
from aaestro.core.agent import TaskResult
from aaestro.core.body_caps import AGENTD_BODY_MAX_BYTES
from aaestro.core.events import DoneEvent
from tests.fixtures import body_cap
from tests.fixtures.builders import make_task

TOKEN = "agent-token"
LIMIT = AGENTD_BODY_MAX_BYTES
QUARTER = b"a" * (LIMIT // 4)
ROUTES = ["/v1/invoke", "/v1/stream"]
BODY_ROUTES = [*ROUTES, "/v1/drain", "/v1/cancel/t1"]
"""본문을 쓰지 않는 라우트도 실행 전에 같은 상한을 본다."""


class _Executor:
    async def execute(self, task):
        return TaskResult.completed(task, output={})

    async def stream(self, task):
        yield DoneEvent(task_id=task.task_id, output={})


def served():
    return create_app(AgentRuntime(agent="a", executor=_Executor()), token=TOKEN)


async def call(path, chunks, *, token=TOKEN, **options):
    headers = {"authorization": f"Bearer {token}"} if token else {}
    return await body_cap.call(served(), path, chunks, headers=headers, **options)


def valid_body(size: int) -> bytes:
    task = make_task(input={"pad": ""}).model_dump(mode="json")
    pad = size - len(json.dumps(task).encode())
    task["input"]["pad"] = "a" * pad
    body = json.dumps(task).encode()
    assert len(body) == size
    return body


def assert_too_large(answer) -> None:
    assert answer.status_code == 413
    assert answer.json()["code"] == "VAL_002"
    assert answer.headers["connection"] == "close"


@pytest.mark.parametrize("path", BODY_ROUTES)
@pytest.mark.parametrize(
    ("declared", "chunks", "expected"),
    [
        (LIMIT * 3 // 2, [QUARTER] * 6, 6),  # 읽어 버린 뒤 거절한다
        (LIMIT * 2 + 1, [QUARTER] * 9, 0),  # 한도를 넘는 선언 — 한 바이트도 읽지 않는다
        (None, [QUARTER] * 6, 6),
        (None, [QUARTER] * 12, 9),  # 한도를 넘긴 청크에서 멈춘다
    ],
)
async def test_an_oversized_body_is_drained_within_the_ceiling(path, declared, chunks, expected):
    answer, read = await call(path, chunks, declared=declared)

    assert_too_large(answer)
    assert (read.chunks, read.size) == (expected, expected * len(QUARTER))
    assert expected or read.calls == 0


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("path", BODY_ROUTES)
async def test_a_real_client_receives_the_413(monkeypatch, path, chunked):
    monkeypatch.setattr(server, "AGENTD_BODY_MAX_BYTES", body_cap.SOCKET_LIMIT)
    headers = {"authorization": f"Bearer {TOKEN}"}

    for answer in await body_cap.refused_over_a_socket(
        served(), path, chunked=chunked, headers=headers
    ):
        assert_too_large(answer)


async def test_a_body_exactly_at_the_limit_is_not_refused():
    answer, _ = await call("/v1/invoke", [valid_body(LIMIT)], declared=LIMIT)

    assert answer.status_code == 200


@pytest.mark.parametrize("path", ROUTES)
async def test_without_a_token_a_large_body_is_401_and_unread(path):
    for declared in (LIMIT * 3 // 2, LIMIT * 10, None):
        answer, read = await call(path, [QUARTER] * 6, declared=declared, token=None)

        assert (answer.status_code, read.calls) == (401, 0)


@pytest.mark.parametrize("path", ROUTES)
async def test_the_refusal_names_no_agent(path):
    answer, _ = await call(path, [b"x"], declared=LIMIT + 1)

    assert answer.json()["agent"] is None


@pytest.mark.parametrize("path", ROUTES)
async def test_a_client_that_disconnects_mid_body_is_400_not_500(path):
    chunks = [b"a" * 10, b"a" * 10]

    answer, _ = await call(path, chunks, disconnect_after=1)

    assert (answer.status_code, answer.json()["code"]) == (400, "VAL_002")


@pytest.mark.parametrize("declared", [b"\xb2", b"-1", b"abc"])
async def test_a_content_length_that_is_not_ascii_digits_is_not_a_server_error(declared):
    task = valid_body(500)

    answer, _ = await call("/v1/invoke", [task], declared=declared)

    assert answer.status_code != 500


async def test_a_stream_within_the_limit_round_trips():
    answer, read = await call("/v1/stream", [valid_body(LIMIT // 2)])

    assert answer.status_code == 200
    assert b'"type":"done"' in answer.content.replace(b" ", b"")
    assert read.calls == 2  # 본문 뒤의 끊김 감시가 상한 층을 지난다


async def test_routes_without_a_body_still_work():
    card, _ = await call("/v1/card", [b""], method="GET")
    cancel, _ = await call("/v1/cancel/t1", [b""])

    assert card.status_code == 200
    assert cancel.status_code in (
        200,
        404,
    )  # 진행 중 태스크가 없으면 NF_001 — 상한이 막지 않는다는 것만 본다
