"""A dropped ``/v1/invoke`` connection does not cancel the run (#783).

#743 은 임대를 잃은 소유자가 보낸 노드 태스크에 재개가 **같은 task_id** 로 합류한다고 본다. 그것은
소유자 쪽 runtime (HTTP 클라이언트) 이 끊긴 뒤에도 agentd 의 ``/invoke`` 핸들러가 계속 돌아 완료
캐시에 결과를 남길 때만 성립한다 — 끊기는 순간 실행이 취소되면 합류할 실행도 기억된 결과도 없다.

ASGI 인메모리 transport 는 소켓 끊김을 만들지 못한다. 여기서는 agentd 가 쓰는 앱 (`create_app`) 을
agentd 와 같은 설정의 **실제 uvicorn** 으로 띄우고, 실제 TCP 연결을 요청 도중에 닫는다. 모델은
대역이다 (06 — 실 LLM 금지): 호출 수를 세고, 풀어 줄 때까지 붙잡혀 있다.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import uvicorn

from aaestro.agentd.executor import Executor, ModelResponse
from aaestro.agentd.server import AgentRuntime, create_app
from aaestro.core.agent import TaskRequest, TaskStatus
from tests.fixtures.builders import async_render, make_task
from tests.fixtures.fake_model import FakeTools, text
from tests.fixtures.waiting import spin, until

pytestmark = pytest.mark.integration

TOKEN = "integration-token"  # noqa: S105
WAIT_S = 10.0
"""관찰할 사건 (실행 시작 · 끊김 · 완료) 을 기다리는 상한 — 통과 경로는 바로 지난다."""
SETTLE_ROUNDS = 200
"""끊김을 본 뒤 양보할 회차 — 끊김에 걸린 취소가 있다면 이 안에 실행까지 닿는다."""


class GatedModel:
    """호출을 세고, ``release`` 까지 붙잡아 두는 모델 대역."""

    def __init__(self) -> None:
        self.calls = 0
        self.cancelled = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, system: str, messages: Any, tools: Any) -> ModelResponse:
        self.calls += 1
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return text("done")


class Finishing:
    """실행기 대역이 아니라 관찰자 — 실제 실행기의 ``execute`` 가 돌아온 횟수를 센다.

    ``execute`` 가 돌아왔다는 것은 실행기가 결과를 완료 캐시에 넣은 뒤라는 뜻이다.
    """

    def __init__(self, inner: Executor) -> None:
        self._inner = inner
        self.finished = 0

    async def execute(self, task: TaskRequest) -> Any:
        result = await self._inner.execute(task)
        self.finished += 1
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class Agentd:
    """실제 uvicorn 위의 agentd Control API — 포트는 OS 가 준다."""

    def __init__(self) -> None:
        self.model = GatedModel()
        self.executor = Finishing(
            Executor(
                agent="researcher",
                model=self.model,
                tools=FakeTools(),
                render=async_render(lambda _task: "prompt"),
            )
        )
        app = create_app(AgentRuntime(agent="researcher", executor=self.executor), token=TOKEN)
        # agentd `_serve` 와 같은 설정 — 포트만 다르다
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None))
        self.port = 0

    @property
    def connections(self) -> int:
        """uvicorn 이 아직 열려 있다고 보는 연결 수 — 끊김을 본 순간 줄어든다."""
        return len(self.server.server_state.connections)


@pytest.fixture
async def agentd() -> AsyncIterator[Agentd]:
    served = Agentd()
    serving = asyncio.create_task(served.server.serve())
    try:
        await until(lambda: served.server.started or serving.done(), timeout_s=WAIT_S)
        assert served.server.started, "uvicorn did not start"
        served.port = served.server.servers[0].sockets[0].getsockname()[1]
        yield served
    finally:
        served.model.release.set()
        served.server.should_exit = True
        await asyncio.wait_for(serving, timeout=WAIT_S)


def body(task: TaskRequest) -> bytes:
    return json.dumps(task.model_dump(mode="json")).encode()


async def open_invoke(port: int, task: TaskRequest) -> asyncio.StreamWriter:
    """``/v1/invoke`` 를 날 소켓으로 보낸다 — 응답을 읽지 않고 연결을 돌려준다."""
    payload = body(task)
    head = (
        "POST /v1/invoke HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Authorization: Bearer {TOKEN}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "\r\n"
    ).encode()
    _reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(head + payload)
        await writer.drain()
    except BaseException:
        # 쓰기 · drain 이 실패하거나 취소되면 호출자가 writer 를 받지 못한다 — 여기서 닫는다
        await close_writer(writer)
        raise
    return writer


async def close_writer(writer: asyncio.StreamWriter) -> None:
    """이미 닫힌 writer 에도 안전하다 — 끊긴 소켓의 wait_closed 오류는 정리에서 무시한다."""
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()


async def invoke(port: int, task: TaskRequest) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=WAIT_S) as client:
        response = await client.post(
            f"http://127.0.0.1:{port}/v1/invoke",
            content=body(task),
            headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        )
    assert response.status_code == 200, response.text
    payload: dict[str, Any] = response.json()
    return payload


async def test_invoke_client_disconnect_keeps_running_and_caches_the_result(agentd):
    task = make_task(task_id="node-task-783")
    writer = await open_invoke(agentd.port, task)
    try:
        await asyncio.wait_for(agentd.model.started.wait(), timeout=WAIT_S)

        # runtime 이 떠난다 — 실제 소켓을 닫고, uvicorn 이 그 끊김을 본 것을 확인한다
        writer.close()
        await writer.wait_closed()
    finally:
        await close_writer(writer)
    await until(lambda: agentd.connections == 0, timeout_s=WAIT_S)
    await spin(SETTLE_ROUNDS)
    assert agentd.model.cancelled == 0, "the dropped connection cancelled the run"

    # 실행은 계속 돌았다 — 풀어 주면 끝나서 결과를 캐시에 남긴다
    agentd.model.release.set()
    await until(lambda: agentd.executor.finished == 1, timeout_s=WAIT_S)

    # 재개가 같은 (호출자, task_id) 로 다시 부른다 — 다시 실행하지 않고 완료된 결과를 받는다
    again = await invoke(agentd.port, task)

    assert again["status"] == TaskStatus.COMPLETED
    assert again["output"] == {"content": "done"}
    assert agentd.model.calls == 1
    assert agentd.model.cancelled == 0

    # 대조: 다른 task_id 는 새로 실행된다 — 호출 수가 실행을 센다는 증거
    other = await invoke(agentd.port, make_task(task_id="node-task-783-other"))
    assert other["status"] == TaskStatus.COMPLETED
    assert agentd.model.calls == 2


async def test_invoke_cancelled_run_is_not_cached_so_the_same_task_id_runs_again(agentd):
    """대조군 — 실행이 끊겼다면 같은 task_id 는 다시 돈다 (위 테스트가 그 차이를 본다)."""
    task = make_task(task_id="node-task-783-cancelled")
    writer = await open_invoke(agentd.port, task)
    try:
        await asyncio.wait_for(agentd.model.started.wait(), timeout=WAIT_S)

        async with httpx.AsyncClient(timeout=WAIT_S) as client:
            cancelled = await client.post(
                f"http://127.0.0.1:{agentd.port}/v1/cancel/{task.task_id}",
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
        assert cancelled.status_code == 200, cancelled.text
        await until(lambda: agentd.model.cancelled == 1, timeout_s=WAIT_S)
    finally:
        await close_writer(writer)

    agentd.model.release.set()
    again = await invoke(agentd.port, task)

    assert again["status"] == TaskStatus.COMPLETED
    assert agentd.model.calls == 2
