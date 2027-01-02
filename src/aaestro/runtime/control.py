"""Agent Control API client.

agentd 가 컨테이너 내부에서 서빙하는 표준 API 의 클라이언트. 오케스트레이터가
에이전트를 호출하는 유일한 통로이며, 이 계층 밖에서 에이전트를 직접 호출하지 않는다.

원격 호출 실패는 전부 ``AaestroError`` 로 변환한다 — 재시도/서킷브레이커 판단이
카테고리와 코드에 의존하기 때문이다.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict

from aaestro.core.agent import (
    CONTROL_OVERHEAD_S,
    HealthStatus,
    SteerProblem,
    SteerRecord,
    TaskProgress,
    TaskRequest,
    TaskResult,
)
from aaestro.core.body_caps import AGENTD_BODY_MAX_BYTES, refuse_oversized
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    RetryPolicy,
    raise_detached,
    require_encodable,
)
from aaestro.core.events import TaskEvent
from aaestro.core.identifiers import identifier_problem
from aaestro.core.startup import bearer_headers
from aaestro.resilience import retrying

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from pydantic import TypeAdapter

DEFAULT_CONTROL_PORT = 8080
DEFAULT_TIMEOUT_S = 300.0
DEFAULT_HEALTH_TIMEOUT_S = 3.0
DEFAULT_STEER_TIMEOUT_S = 10.0
"""steer 접수는 대기열에 올리는 것뿐이다 — 태스크 timeout(300s)만큼 기다릴 일이 아니다."""
DEFAULT_CANCEL_TIMEOUT_S = 10.0
"""취소는 표를 찾아 신호를 보내는 것뿐이다 — 태스크 timeout 만큼 매달리면 취소가 늦는다 (#395)."""

STEER_REFUSALS: dict[str, tuple[int, ErrorCategory, str]] = {
    ErrorCode.NF_001: (404, ErrorCategory.NOT_FOUND, "task is not running on the agent"),
    ErrorCode.VAL_002: (400, ErrorCategory.VALIDATION, "agent refused the steer: over a limit"),
}
"""에이전트의 steer 거절 중 운영자에게 구분해 올리는 코드 — 코드별 (HTTP 상태, 카테고리, 문구).

응답 본문은 **신뢰하지 않는 에이전트 컨테이너**가 쓴다. 본문이 정하게 두는 것은 "이 둘 중
어느 것인가" 와 닫힌 사유 집합(``SteerProblem``)의 어느 원소인가뿐이다. 카테고리·retryable·
agent·task_id 와 **운영자에게 보이는 문구**는 runtime 이 정한다 — 에이전트가 쓴 문자열은
길이를 줄여도 올리지 않는다 (코드만 맞추면 피싱 문구가 운영자 화면에 그대로 나온다)."""

CONTROL_REFUSALS: dict[str, tuple[frozenset[int], str]] = {
    ErrorCode.VAL_001: (frozenset({400}), "agent rejected the request: required field missing"),
    ErrorCode.VAL_002: (
        frozenset({400, 405, 413}),
        "agent rejected the request: field format or size",
    ),
}
"""agentd Control API 가 내는 typed 4xx 중 코드를 복원하는 닫힌 집합 — 코드별 (HTTP 상태들, 문구).

``NF_001`` (404) 은 상태만으로 이미 복원한다. 본문은 신뢰하지 않는 컨테이너가 쓰므로 코드와
상태가 이 표와 맞을 때만 코드를 믿고, 카테고리 (``VALIDATION``) · 비재시도 · 문구 · details 는
runtime 이 정한다. 이 밖의 코드 · 형식은 ``RT_002`` 로 간다 (02 Steering 8 과 같은 원칙).
"""

CONTROL_REFUSAL_BODY_MAX_BYTES = 16 * 1024
"""거절 본문을 읽는 상한 — 신뢰하지 않는 컨테이너가 끝없는 본문으로 붙들지 못하게 한다."""

CONTROL_RESPONSE_BODY_MAX_BYTES = 4 * 1024 * 1024
"""2xx 본문 · SSE 프레임 (한 줄) 하나를 읽는 상한 — 넘으면 다 읽지 않고 비재시도 ``RT_002``.

agentd 가 받는 요청 본문 상한 (``AGENTD_BODY_MAX_BYTES``) 과 값은 같지만 방향이 다른 별개의
상한이다. 응답 ``output`` 은 ``output_map`` 투영 전이라 노드
출력 상한 (1 MiB) 보다 클 수 있다 (#1221)."""

_SSE_LINE_BREAK = re.compile(rb"\r\n?|\n")
"""SSE 줄 끝 — CRLF · CR · LF (청크 경계의 CR + LF 는 빈 줄 하나를 더 내지만 파서가 건너뛴다)."""

_REFUSAL_STATUSES = frozenset().union(*(statuses for statuses, _ in CONTROL_REFUSALS.values()))

STEER_REFUSAL_DETAILS = ("max_chars", "max_by_chars", "max_pending")
"""거절 details 에서 남기는 키 — 상한 숫자뿐이다. 그 밖의 키는 버린다."""

NO_ROUTE = "no_route"
"""``details.kind`` of an ``NF_001`` raised for a 404 without a code — the agentd has no such route.

코드 없는 404 는 "그 표면이 없다" (05 NF_001) — 이 경로를 모르는 옛 agentd 다. agentd 가 낸 typed
``NF_001`` (대상이 없다) 과 가른다."""

DUPLICATE_STEER_ID = "steer id is already recorded"
"""같은 id 의 개입 기록이 이미 있다는 agentd 의 ``VAL_002`` 거절을 옮길 때의 고정 문구."""

_SSE_DATA_PREFIX = "data:"

BROKEN_RESULT = "agent returned a result outside the control api contract"
BROKEN_EVENT = "agent stream sent an event outside the control api contract"

_MALFORMED = (ValueError, RecursionError)
"""깨진 본문이 내는 예외 — JSON · UTF-8 · pydantic 검증은 ValueError, 깊은 중첩은 RecursionError."""


class _TaskList(BaseModel):
    """``GET /v1/tasks`` 응답 — agentd ``TaskList`` 와 같은 모양 (agentd 를 import 하지 않는다)."""

    model_config = ConfigDict(frozen=True)

    tasks: list[TaskProgress]


def _event_adapter() -> TypeAdapter[TaskEvent]:
    """TaskEvent 판별 유니온 어댑터 — 모듈 로드 시 부수효과를 만들지 않으려 지연 생성."""
    from pydantic import TypeAdapter

    return TypeAdapter(TaskEvent)


class ControlClient:
    """HTTP client for one agent's Control API.

    에이전트 하나의 Control API 클라이언트. runtime 이 발급한 per-agent token 을
    모든 인증 필요 요청에 싣는다.
    """

    def __init__(
        self,
        base_url: str,
        *,
        agent: str,
        token: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        retry: RetryPolicy | None = None,
        retry_sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        # 05 Retry Layering — runtime 이 Control API 재시도 주체다.
        # 미주입 시 재시도하지 않는다 — 조립하는 쪽이 켠다
        self._retry = retry
        # 06 은 시간 의존 로직이 테스트에서 실제로 자는 것을 금지한다
        self._retry_sleep = retry_sleep
        self._agent = agent
        self._token = token
        self._timeout_s = timeout_s
        # 본문 상한은 보내기 전에 잰다 — 받는 쪽이 읽지 않고 닫으면 거절이 끊김으로 보인다 (#1263)
        self._client = client or httpx.AsyncClient(
            timeout=timeout_s,
            event_hooks={
                "request": [
                    refuse_oversized(
                        AGENTD_BODY_MAX_BYTES,
                        message="control api request body exceeds the agent's limit",
                        agent=agent,
                    )
                ]
            },
        )
        self._owns_client = client is None

    @property
    def agent(self) -> str:
        """대상 에이전트 이름."""
        return self._agent

    @property
    def base_url(self) -> str:
        """이 에이전트의 Control API 주소 — 게시 포트 또는 내부 네트워크 안 주소."""
        return self._base_url

    async def aclose(self) -> None:
        """Release the underlying transport when this client owns it.

        직접 만든 transport 만 정리합니다 (주입받은 것은 소유자가 닫습니다).
        """
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> ControlClient:
        """비동기 컨텍스트 진입."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """컨텍스트 종료 시 transport 정리."""
        await self.aclose()

    def _headers(self, *, authenticated: bool = True) -> httpx.Headers:
        """요청 헤더 — 토큰은 인증이 필요한 경로에만 싣는다."""
        # agentd 는 압축하지 않는다 — 압축 응답은 풀지 않고 거절한다 (_require_identity)
        headers = httpx.Headers({"content-type": "application/json", "accept-encoding": "identity"})
        if authenticated and self._token is not None:
            headers.update(bearer_headers(self._token))
        return headers

    async def invoke(self, task: TaskRequest, *, timeout_s: float | None = None) -> TaskResult:
        """Run a task synchronously.

        태스크를 동기 실행합니다 (202+polling 이 아닌 동기 응답).

        Args:
            task: The task to run.
            timeout_s: Per-call timeout; falls back to ``task.config.timeout_s``.

        Returns:
            The task result.

        Raises:
            AaestroError: On transport, timeout, or non-2xx responses.
        """
        payload = await self._post_json(
            "/v1/invoke",
            body=task.model_dump(mode="json"),
            timeout_s=timeout_s or _task_wait_s(task),
            task_id=task.task_id,
        )
        try:
            return TaskResult.model_validate(payload)
        except _MALFORMED as err:
            # 검증 에러 문자열은 받은 값을 싣는다 — 문맥까지 끊는다
            raise_detached(self._malformed(err, task_id=task.task_id))

    async def stream(
        self,
        task: TaskRequest,
        *,
        timeout_s: float | None = None,
        opened: Callable[[], Awaitable[None]] | None = None,
    ) -> AsyncIterator[TaskEvent]:
        """Stream task events over SSE.

        태스크 이벤트를 SSE 로 소비합니다 — 장시간 태스크는 이 경로를 씁니다.

        Args:
            task: The task to run.
            timeout_s: Per-call timeout; falls back to the task config.
            opened: Awaited once the agent answered ``2xx`` — before the first event. agentd 는
                응답 헤더 전에 태스크를 추적하므로 이 시점부터 ``/cancel`` 이 닿는다 (#750).

        Yields:
            Task events in emission order.

        Raises:
            AaestroError: On transport, timeout, or non-2xx responses.
        """
        adapter = _event_adapter()
        url = f"{self._base_url}/v1/stream"
        payload = task.model_dump(mode="json")
        self._require_encodable(payload, task_id=task.task_id)

        try:
            async with self._client.stream(
                "POST",
                url,
                json=payload,
                headers=self._headers(),
                timeout=timeout_s or _task_wait_s(task),
            ) as response:
                self._require_identity(response, task_id=task.task_id)
                body = None
                if response.status_code in _REFUSAL_STATUSES:
                    # 스트림 응답은 아직 읽히지 않았다 — 복원 후보 상태일 때만 상한까지 읽는다
                    body = await _read_capped(response)
                self._raise_for_status(response, task_id=task.task_id, body=body)
                if opened is not None:
                    await opened()
                async for line in self._sse_lines(response, task_id=task.task_id):
                    try:
                        event = self._parse_sse_line(line, adapter)
                    except _MALFORMED as err:
                        raise_detached(
                            self._malformed(err, task_id=task.task_id, message=BROKEN_EVENT)
                        )
                    if event is not None:
                        yield event
        except httpx.TimeoutException as err:
            raise self._timeout_error(err, task_id=task.task_id) from err
        except httpx.TransportError as err:
            raise self._transport_error(err, task_id=task.task_id) from err

    async def _sse_lines(
        self, response: httpx.Response, *, task_id: str | None
    ) -> AsyncIterator[str]:
        """원시 바이트를 줄로 나눈다 — 줄 하나가 상한을 넘으면 버퍼링을 멈추고 RT_002.

        ``aiter_lines`` 는 줄 끝이 올 때까지 끝없이 버퍼링한다. ``_require_identity`` 를 지난
        응답이라 원시 바이트가 곧 본문이다.
        """
        limit = CONTROL_RESPONSE_BODY_MAX_BYTES
        encoding = response.encoding or "utf-8"
        pending = bytearray()
        # aiter_bytes 는 identity 에서 원시 청크 그대로이고, 미리 읽힌 응답도 흘린다
        async for chunk in response.aiter_bytes():
            pending += chunk
            if b"\n" in chunk or b"\r" in chunk:
                *lines, rest = _SSE_LINE_BREAK.split(pending)
                pending = bytearray(rest)
                for line in lines:
                    if len(line) > limit:
                        raise self._too_large("frame", len(line), task_id=task_id)
                    yield line.decode(encoding, errors="replace")
            if len(pending) > limit:
                raise self._too_large("frame", len(pending), task_id=task_id)
        if pending:
            yield pending.decode(encoding, errors="replace")

    @staticmethod
    def _parse_sse_line(line: str, adapter: TypeAdapter[TaskEvent]) -> TaskEvent | None:
        """SSE 한 줄에서 이벤트를 파싱한다 — 주석/빈 줄은 건너뛴다."""
        if not line.startswith(_SSE_DATA_PREFIX):
            return None
        raw = line[len(_SSE_DATA_PREFIX) :].strip()
        if not raw or raw == "[DONE]":
            return None
        return adapter.validate_python(json.loads(raw))

    async def health(self) -> HealthStatus:
        """Read aggregated agent health — deliberately without retry.

        에이전트 상태를 조회합니다. ``/health`` 는 무인증 경로입니다
        (Docker healthcheck 가 직접 호출).

        **여기서 재시도하지 않는 것이 계약이다** (#217): health 확인은 이미
        위층에 재시도를 갖고 있다 — `HealthMonitor` 가 연속 실패를 세어
        임계(기본 3회)에서 Unhealthy 로 전이시킨다. 안에서 또 재시도하면 05
        Retry Layering 이 금지하는 이중 재시도가 되고, 한 번의 확인이 backoff
        만으로 monitor 의 timeout(기본 3초)을 넘겨 **모든 확인이 timeout 으로
        잘린다** — 실제 원인(`NET_001`)이 기록되지 않는다.

        `card` 처럼 한 번의 성공이 필요한 읽기는 그대로 재시도한다.
        """
        payload = await self._request_json(
            "GET",
            "/v1/health",
            timeout_s=DEFAULT_HEALTH_TIMEOUT_S,
            authenticated=False,
        )
        try:
            return HealthStatus.model_validate(payload)
        except _MALFORMED as err:
            raise_detached(self._malformed(err, task_id=None))

    async def card(self) -> dict[str, Any]:
        """Read the agent's A2A card.

        A2A AgentCard 를 조회합니다.
        """
        payload = await self._retrying_read("GET", "/v1/card")
        if not isinstance(payload, dict):
            raise self._malformed(None, task_id=None)
        return payload

    async def cancel(self, task_id: str) -> None:
        """Cancel an in-flight task.

        진행 중 태스크를 취소합니다.
        """
        await self._request(
            "POST",
            f"/v1/cancel/{_segment(task_id, field='task_id')}",
            task_id=task_id,
            timeout_s=DEFAULT_CANCEL_TIMEOUT_S,
        )

    async def steer(self, task_id: str, text: str, *, by: str, steer_id: str | None = None) -> bool:
        """Queue an operator instruction for a running task.

        진행 중 태스크의 다음 턴 경계에 넣을 운영자 지시를 대기시킵니다. 접수이지 반영이
        아닙니다 — 태스크가 먼저 끝나면 반영되지 않습니다.

        **재시도하지 않습니다**: 접수는 멱등이 아니라, 다시 보내면 같은 지시가 두 번 쌓입니다.

        Args:
            task_id: The running task to steer.
            text: The instruction.
            by: Who issued it — 감사용.
            steer_id: 있으면 본문 ``id`` 로 실어 개입 기록을 남기게 한다 (``steer_record``).

        Returns:
            ``False`` when the agent's executor does not support steering (``501``) —
            예외가 아니라 값으로 돌려줍니다: 장애가 아니라 그 에이전트의 성질입니다.

        Raises:
            AaestroError: agentd 의 거절 중 끝난 태스크(``NF_001``)와 상한 초과(``VAL_002``)만
                구분해 올립니다 — 둘은 운영자의 다음 행동이 다릅니다. 본문은 신뢰하지 않는
                컨테이너가 쓰므로 코드 외에는 정제합니다 (``STEER_REFUSALS``). 그 밖의 실패는
                다른 호출과 같이 상태 코드 기준(``RT_002``), 전송 실패는 ``NET_*``.
        """
        path = f"/v1/steer/{_segment(task_id, field='task_id')}"
        body = {"text": text, "by": by}
        if steer_id is not None:
            # steer_task 와 같다 — 경로로 다시 읽을 수 없는 id 는 기록되게 두지 않는다
            _segment(steer_id, field="steer_id")
            body["id"] = steer_id
        response = await self._send(
            "POST",
            path,
            body=body,
            timeout_s=DEFAULT_STEER_TIMEOUT_S,
            task_id=task_id,
        )
        if response.status_code == httpx.codes.NOT_IMPLEMENTED:
            return False
        refusal = _steer_refusal(response, agent=self._agent, task_id=task_id)
        if refusal is not None:
            raise refusal
        self._raise_for_status(response, task_id=task_id, restore_typed=False)
        return True

    async def tasks(self) -> list[TaskProgress]:
        """List the agent's running tasks.

        에이전트의 진행 중 실행 목록 (``GET /v1/tasks``). 읽기라 재시도 경로를 탑니다.

        Raises:
            AaestroError: ``NF_001`` with ``details.kind == NO_ROUTE`` when the agentd predates the
                route; ``RT_002`` for a body outside the contract; ``NET_*`` on transport failure.
        """
        payload = await self._retrying_read(
            "GET", "/v1/tasks", timeout_s=DEFAULT_STEER_TIMEOUT_S, mark_no_route=True
        )
        try:
            listed = _TaskList.model_validate(payload).tasks
        except _MALFORMED as err:
            raise_detached(self._malformed(err, task_id=None))
        for item in listed:
            self._require_identifiers(
                {
                    "ref": item.ref,
                    "task_id": item.task_id,
                    "run_id": item.run_id,
                    "node_id": item.node_id,
                    "graph": item.graph,
                    "a2a_caller": item.a2a_caller,
                },
                path_fields=("ref",),
            )
        # last_tool 은 대상 선택에 쓰지 않는 표시값 — 규칙을 어기면 목록을 버리지 않고 비운다
        return [
            item
            if item.last_tool is None or identifier_problem(item.last_tool) is None
            else item.model_copy(update={"last_tool": None})
            for item in listed
        ]

    async def steer_task(self, ref: str, text: str, *, by: str, steer_id: str) -> bool:
        """Queue an operator instruction for the run that ``ref`` points at.

        ref 로 가리킨 실행의 다음 턴 경계에 지시를 대기시킵니다 — id 를 실어 결말을
        ``steer_record`` 로 볼 수 있습니다. ``steer`` 와 같이 **재시도하지 않습니다**.

        Returns:
            ``False`` when the executor does not support steering (``501``).

        Raises:
            AaestroError: ``NF_001`` if no running task has this ref (``details.kind == NO_ROUTE``
                when the agentd predates the route); ``VAL_002`` for a known over-limit refusal or
                a duplicate id (``details``: ``field=id``, ``reason=duplicate``); else as ``steer``.
        """
        path = f"/v1/tasks/{_segment(ref, field='ref')}/steer"
        # 본문의 id 는 steer_record 가 경로로 다시 읽는다 — 읽을 수 없는 id 는 기록되게 두지 않는다
        _segment(steer_id, field="steer_id")
        response = await self._send(
            "POST",
            path,
            body={"text": text, "by": by, "id": steer_id},
            timeout_s=DEFAULT_STEER_TIMEOUT_S,
        )
        if response.status_code == httpx.codes.NOT_IMPLEMENTED:
            return False
        refusal = _steer_refusal(response, agent=self._agent, task_id=None)
        if refusal is not None:
            raise refusal
        self._raise_for_status(response, task_id=None, restore_typed=False, mark_no_route=True)
        return True

    async def steer_record(self, steer_id: str) -> SteerRecord:
        """Read what became of an identified steer.

        id 를 실어 보낸 개입의 결말 (queued · applied · dropped) 을 읽습니다.

        Raises:
            AaestroError: ``NF_001`` if the agent has no record for this id (``details.kind ==
                NO_ROUTE`` when the agentd predates the route); ``RT_002`` for a body outside the
                contract.
        """
        payload = await self._retrying_read(
            "GET",
            f"/v1/steers/{_segment(steer_id, field='steer_id')}",
            timeout_s=DEFAULT_STEER_TIMEOUT_S,
            mark_no_route=True,
        )
        try:
            found = SteerRecord.model_validate(payload)
        except _MALFORMED as err:
            raise_detached(self._malformed(err, task_id=None))
        self._require_identifiers(
            {"steer_id": found.steer_id, "task_id": found.task_id, "ref": found.ref},
            path_fields=("steer_id", "ref"),
        )
        return found

    async def reload(self) -> None:
        """Hot-reload promptset and skillset modules.

        promptset/skillset 을 무중단 리로드합니다 (신규 태스크부터 적용).
        """
        await self._request("POST", "/v1/reload")

    async def drain(self, *, timeout_s: float | None = None) -> None:
        """Drain and wait for in-flight tasks.

        새 태스크 수락을 중지하고 진행 중 태스크를 마치도록 요청합니다. agentd 는
        진행 중 태스크가 끝난 뒤에야 응답하므로, 이 호출이 돌아오면 drain 이
        끝난 것이다 — timeout 이 곧 drain 대기 상한이다 (02 Lifecycle 4).
        """
        await self._request("POST", "/v1/drain", timeout_s=timeout_s)

    async def _post_json(
        self,
        path: str,
        *,
        body: dict[str, Any],
        timeout_s: float,
        task_id: str | None = None,
    ) -> Any:
        """JSON 본문을 실어 POST 한다."""
        return await self._request_json(
            "POST", path, body=body, timeout_s=timeout_s, task_id=task_id
        )

    async def _retrying_read(
        self, method: str, path: str, *, timeout_s: float | None = None, **kwargs: Any
    ) -> Any:
        """Read through the Control API, retrying transport failures.

        **읽기만 재시도합니다** (05 Rules 5). `/invoke` 는 부수효과를 낳고,
        node 재시도(`NodeSpec.retry`)와 곱해집니다 — 05 Retry Layering 은
        재시도를 한 계층에서만 하라고 규정합니다.
        """
        if self._retry is None:
            return await self._request_json(method, path, timeout_s=timeout_s, **kwargs)

        async def read() -> Any:
            return await self._request_json(method, path, timeout_s=timeout_s, **kwargs)

        return await retrying(self._retry, read, sleep=self._retry_sleep, agent=self._agent)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        task_id: str | None = None,
        authenticated: bool = True,
        mark_no_route: bool = False,
    ) -> Any:
        """Control API 를 호출하고 2xx 본문을 JSON 으로 읽는다 — 깨진 본문은 RT_002."""
        response = await self._request(
            method,
            path,
            body=body,
            timeout_s=timeout_s,
            task_id=task_id,
            authenticated=authenticated,
            mark_no_route=mark_no_route,
        )
        if not response.content:
            return {}
        try:
            return response.json()
        except _MALFORMED as err:
            raise_detached(self._malformed(err, task_id=task_id))

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        task_id: str | None = None,
        authenticated: bool = True,
        mark_no_route: bool = False,
    ) -> httpx.Response:
        """Control API 를 호출하고 비 2xx 만 구조화 에러로 바꾼다 — 본문은 해석하지 않는다."""
        response = await self._send(
            method,
            path,
            body=body,
            timeout_s=timeout_s,
            task_id=task_id,
            authenticated=authenticated,
        )
        self._raise_for_status(response, task_id=task_id, mark_no_route=mark_no_route)
        return response

    async def _send(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        task_id: str | None = None,
        authenticated: bool = True,
    ) -> httpx.Response:
        """요청을 보내고 응답을 그대로 돌려준다 — 전송 실패만 구조화 에러로 바꾼다.

        상태 코드 해석은 호출자 몫이다: steer 는 501 을 실패가 아니라 "지원하지 않음" 으로 읽는다.
        """
        if body is not None:
            self._require_encodable(body, task_id=task_id)
        try:
            # 스트림으로 받아 헤더를 먼저 본다 — 압축 응답을 풀면 작은 본문이 부풀어 오른다.
            async with self._client.stream(
                method,
                f"{self._base_url}{path}",
                json=body,
                headers=self._headers(authenticated=authenticated),
                timeout=timeout_s or self._timeout_s,
            ) as response:
                self._require_identity(response, task_id=task_id)
                if response.is_success:
                    try:
                        content = await _read_up_to(response, CONTROL_RESPONSE_BODY_MAX_BYTES)
                    except _OverLimit as over:
                        raise self._too_large("body", over.size, task_id=task_id) from None
                    return httpx.Response(
                        response.status_code,
                        headers=response.headers,
                        content=content,
                        request=response.request,
                    )
                # 거절 본문은 복원 · steer 판정에만 쓴다 — 상한까지만 읽은 본문으로 바꿔 넘긴다
                capped = await _read_capped(response)
            return httpx.Response(response.status_code, content=capped, request=response.request)
        except httpx.TimeoutException as err:
            raise self._timeout_error(err, task_id=task_id) from err
        except httpx.TransportError as err:
            raise self._transport_error(err, task_id=task_id) from err

    def _require_encodable(self, body: dict[str, Any], *, task_id: str | None) -> None:
        """보낼 수 없는 본문 (짝 없는 surrogate 등) 은 httpx 의 날 예외 대신 전송 전 VAL_002."""
        require_encodable(
            body,
            message="control api request body is not encodable",
            agent=self._agent,
            task_id=task_id,
            details={"field": "body"},
        )

    def _require_identity(self, response: httpx.Response, *, task_id: str | None) -> None:
        """identity 가 아닌 content-encoding 은 상태와 무관하게 (2xx 포함) 읽지 않고 RT_002."""
        encoding = (response.headers.get("content-encoding") or "identity").strip().lower()
        if encoding != "identity":
            raise AaestroError(
                category=ErrorCategory.RUNTIME,
                code=ErrorCode.RT_002,
                message="control api answered with a compressed body",
                agent=self._agent,
                task_id=task_id,
            )

    def _raise_for_status(
        self,
        response: httpx.Response,
        *,
        task_id: str | None,
        restore_typed: bool = True,
        body: bytes | None = None,
        mark_no_route: bool = False,
    ) -> None:
        """비 2xx 응답을 구조화 에러로 변환한다.

        ``restore_typed`` 가 꺼지면 agentd 의 typed 4xx 코드를 복원하지 않는다 — steer 는 알려진
        거절을 먼저 가려내므로 (#448) 나머지 ``VAL_00x`` 가 운영자 입력 오류로 읽히면 안 된다.
        ``body`` 는 아직 읽히지 않은 스트림 응답이 미리 읽어 넘긴 본문이다.
        ``mark_no_route`` 는 #936 라우트만 켠다 — 코드 없는 404 를 ``details.kind`` 로 표시하고,
        기존 라우트의 404 details (운영자 응답에 그대로 오른다) 는 바꾸지 않는다.
        """
        if response.is_success:
            return

        status = response.status_code
        refused = _control_refusal(response, body) if restore_typed else None
        if refused is not None:
            raise AaestroError(
                category=ErrorCategory.VALIDATION,
                code=refused[0],
                message=refused[1],
                agent=self._agent,
                task_id=task_id,
            )
        if status == 404:
            raise AaestroError(
                category=ErrorCategory.NOT_FOUND,
                code=ErrorCode.NF_001,
                message=f"control endpoint not found: {response.request.url.path}",
                agent=self._agent,
                task_id=task_id,
                details={"kind": NO_ROUTE}
                if mark_no_route and _is_codeless(response, body)
                else {},
            )
        if status in (401, 403):
            raise AaestroError(
                category=ErrorCategory.FORBIDDEN,
                code=ErrorCode.RT_002,
                message="control api rejected the agent token",
                agent=self._agent,
                task_id=task_id,
            )

        raise AaestroError(
            category=ErrorCategory.RUNTIME,
            code=ErrorCode.RT_002,
            message=f"control api returned status {status}",
            agent=self._agent,
            task_id=task_id,
            # 5xx 는 일시적일 수 있으므로 재시도 대상
            retryable=status >= 500,
            details={"status": status},
        )

    def _malformed(
        self,
        err: Exception | None,
        *,
        task_id: str | None,
        message: str = BROKEN_RESULT,
        field: str | None = None,
    ) -> AaestroError:
        """해석할 수 없는 응답 본문 · 스트림 프레임 — 예외 종류 이름만 싣고 값은 싣지 않는다."""
        return AaestroError(
            category=ErrorCategory.RUNTIME,
            code=ErrorCode.RT_002,
            message=message,
            agent=self._agent,
            task_id=task_id,
            details=({} if err is None else {"cause": type(err).__name__})
            | ({} if field is None else {"field": field}),
        )

    def _too_large(self, kind: str, size: int, *, task_id: str | None) -> AaestroError:
        """상한을 넘는 2xx 본문 · 스트림 프레임 — 크기 하한과 상한만 싣고 값은 싣지 않는다."""
        return AaestroError(
            category=ErrorCategory.RUNTIME,
            code=ErrorCode.RT_002,
            message="control api response is over the size limit",
            agent=self._agent,
            task_id=task_id,
            details={"kind": kind, "size_bytes": size, "limit": CONTROL_RESPONSE_BODY_MAX_BYTES},
        )

    def _require_identifiers(
        self, values: dict[str, str | None], *, path_fields: tuple[str, ...]
    ) -> None:
        """레플리카가 낸 식별자를 거른다 — 컨테이너는 신뢰 경계 밖이다. 어긋나면 값 없이 RT_002."""
        for name, value in values.items():
            if value is None:
                continue
            if identifier_problem(value) is not None or (
                name in path_fields and not is_path_segment(value)
            ):
                raise self._malformed(None, task_id=None, field=name)

    def _timeout_error(self, err: Exception, *, task_id: str | None) -> AaestroError:
        """Timeout 을 구조화 에러로 변환한다."""
        return AaestroError(
            category=ErrorCategory.TIMEOUT,
            code=ErrorCode.NET_002,
            message="control api request timed out",
            agent=self._agent,
            task_id=task_id,
            retryable=True,
        )

    def _transport_error(self, err: Exception, *, task_id: str | None) -> AaestroError:
        """연결 실패를 구조화 에러로 변환한다."""
        return AaestroError(
            category=ErrorCategory.NETWORK,
            code=ErrorCode.NET_001,
            message="control api is unreachable",
            agent=self._agent,
            task_id=task_id,
            retryable=True,
        )


def _steer_refusal(
    response: httpx.Response, *, agent: str, task_id: str | None
) -> AaestroError | None:
    """에이전트의 steer 거절 중 알려진 둘(``STEER_REFUSALS``)만 정제해 돌려준다 — 아니면 None.

    본문을 그대로 복원하지 않는다: 에이전트가 임의의 코드·카테고리·``retryable``·details 를
    실어 control plane 응답을 꾸미거나(다른 run 의 id, 권한 거부 코드), 멱등이 아닌 steer 의
    재전송을 유도할 수 있다. 코드가 상태와 맞는 알려진 거절일 때만 코드를 믿고, 나머지 필드는
    runtime 이 아는 값으로 채운다. 문구도 마찬가지다: 에이전트의 문구가 ``SteerProblem`` 의
    원소와 정확히 같을 때만 그 원소를 쓰고, 아니면 코드별 고정 문구다.
    None 이면 호출자가 상태 코드 기준의 일반 변환을 탄다.
    """
    try:
        body = response.json()
    # RecursionError 는 거절 본문 상한 (16 KiB) 안에서는 닿지 않는다 — 방어로 둔다
    except _MALFORMED:
        return None
    code = body.get("code") if isinstance(body, dict) else None
    if not isinstance(code, str):
        return None
    expected = STEER_REFUSALS.get(code)
    if expected is None or expected[0] != response.status_code:
        return None

    message, details = body.get("message"), body.get("details")
    known = details if isinstance(details, dict) else {}
    duplicate = known.get("field") == "id" and known.get("reason") == "duplicate"
    if code == ErrorCode.VAL_002 and duplicate:
        # 받은 값을 옮기지 않는다 — 같은 뜻의 runtime 상수로 다시 쓴다
        return AaestroError(
            category=ErrorCategory.VALIDATION,
            code=code,
            message=DUPLICATE_STEER_ID,
            agent=agent,
            task_id=task_id,
            details={"field": "id", "reason": "duplicate"},
        )
    # 본문 형식 검증 실패도 400+VAL_002 로 온다 — 닫힌 사유 집합의 문구일 때만 "상한 초과" 로 읽는다
    if code == ErrorCode.VAL_002 and not _is_steer_problem(message):
        return None
    return AaestroError(
        category=expected[1],
        code=code,
        message=_refusal_message(code, message, fallback=expected[2]),
        agent=agent,
        task_id=task_id,
        # bool 은 int 의 하위 타입이다 — 숫자만 남긴다
        details={k: known[k] for k in STEER_REFUSAL_DETAILS if type(known.get(k)) is int},
    )


class _OverLimit(Exception):  # noqa: N818 — 읽기를 끊는 내부 신호
    """본문이 상한을 넘었다 — ``size`` 는 선언 길이 또는 멈춘 시점까지 받은 바이트 (하한)."""

    def __init__(self, size: int) -> None:
        super().__init__()
        self.size = size


async def _read_up_to(response: httpx.Response, limit: int) -> bytes:
    """응답 본문을 상한까지만 읽는다 — 선언 길이가 넘으면 읽지 않고, 누적이 넘는 청크에서 멈춘다.

    호출 전에 ``_require_identity`` 를 지난 응답이라 원시 바이트가 곧 본문이다.

    Raises:
        _OverLimit: 본문이 ``limit`` 를 넘었다.
    """
    declared = response.headers.get("content-length", "")
    digits = declared.lstrip("0")
    # body_limit.declared_over 와 같은 판정 — 그 모듈은 fastapi 를 끌어와 CLI import 에 넣지 않는다.
    # ASCII 숫자만 선언으로 믿고 (그 밖은 읽으며 센다), 긴 숫자는 int() 하지 않는다
    if declared.isascii() and declared.isdigit():
        if len(digits) > len(str(limit)):
            raise _OverLimit(limit + 1)
        if int(digits or "0") > limit:
            raise _OverLimit(int(digits))
    if response.is_stream_consumed:
        # 메모리에 담긴 응답 (ByteStream) 은 이미 읽혀 다시 흘릴 수 없다 — 같은 상한으로 본다
        raw = response.content
        if len(raw) > limit:
            raise _OverLimit(len(raw))
        return raw
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_raw():
        size += len(chunk)
        if size > limit:
            raise _OverLimit(size)
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_capped(response: httpx.Response) -> bytes:
    """거절 본문을 상한까지만 읽는다 — 넘으면 빈 바이트 (복원하지 않는다)."""
    try:
        return await _read_up_to(response, CONTROL_REFUSAL_BODY_MAX_BYTES)
    except _OverLimit:
        return b""


def _control_refusal(response: httpx.Response, body: bytes | None = None) -> tuple[str, str] | None:
    """본문의 코드가 닫힌 집합 (``CONTROL_REFUSALS``) 이고 상태와 맞으면 (코드, 고정 문구).

    상태가 복원 후보가 아니면 본문을 건드리지 않는다 — 읽히지 않은 스트림 응답도 안전하다.
    """
    if response.status_code not in _REFUSAL_STATUSES:
        return None
    raw = response.content if body is None else body
    if len(raw) > CONTROL_REFUSAL_BODY_MAX_BYTES:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):  # 깊은 중첩은 RecursionError 다
        return None
    code = parsed.get("code") if isinstance(parsed, dict) else None
    if not isinstance(code, str):
        return None
    refusal = CONTROL_REFUSALS.get(code)
    if refusal is None or response.status_code not in refusal[0]:
        return None
    return code, refusal[1]


NOT_A_SEGMENT = "not_a_segment"
"""경로 식별자 거절 사유 — 한 경로 segment 로 라우팅될 수 없는 값 (``/`` 포함 · ``.`` · ``..``)."""


def is_path_segment(value: str) -> bool:
    """Whether ``value`` routes as one path segment of the Control API.

    한 경로 segment 로 라우팅될 수 있는가. ``.`` · ``..`` 는 httpx 가 접고, ``/`` 는 인코딩해도
    서버가 디코드한 뒤 라우팅해 다른 경로가 된다. runtime 이 Control API 의 유일한 호출자라
    보내기 전에 여기서 거른다 — 본문으로 보낸 뒤 경로로 다시 읽는 id 도 같다.
    """
    return value not in (".", "..") and "/" not in value


def _segment(value: str, *, field: str) -> str:
    """경로 segment 하나로 인코딩한다 — 라우팅될 수 없는 값은 VAL_002 (값은 싣지 않는다)."""
    if not is_path_segment(value):
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="path identifier is not a single segment",
            details={"field": field, "reason": NOT_A_SEGMENT},
        )
    return quote(value, safe="")


def _is_codeless(response: httpx.Response, body: bytes | None = None) -> bool:
    """본문에 문자열 ``code`` 가 없는 응답인가 — 404 면 라우트가 없는 것이다 (``NO_ROUTE``).

    읽히지 않은 스트림 응답 (``stream`` 의 404) 은 건드리지 않고 False 다.
    """
    try:
        raw = response.content if body is None else body
    except httpx.ResponseNotRead:
        return False
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return True
    return not (isinstance(parsed, dict) and isinstance(parsed.get("code"), str))


def _is_steer_problem(claimed: object) -> bool:
    """에이전트가 보낸 문구가 ``SteerProblem`` 의 원소와 정확히 같은가."""
    return isinstance(claimed, str) and any(claimed == problem.value for problem in SteerProblem)


def _refusal_message(code: str, claimed: object, *, fallback: str) -> str:
    """운영자에게 보일 거절 문구 — 에이전트가 쓴 문자열은 쓰지 않는다.

    ``VAL_002`` 의 구체 사유는 닫힌 집합에서 **값으로 다시 꺼낸다**: 에이전트의 문자열을
    통과시키는 것이 아니라, 그것이 가리키는 runtime 쪽 상수를 쓴다.
    """
    if code == ErrorCode.VAL_002 and isinstance(claimed, str):
        for problem in SteerProblem:
            if claimed == problem.value:
                return problem.value
    return fallback


def control_url(host: str, port: int = DEFAULT_CONTROL_PORT) -> str:
    """Build a Control API base URL.

    Control API 기본 URL 을 만듭니다 — 포트는 runtime 이 결정합니다.
    """
    return f"http://{host}:{port}"


def _task_wait_s(task: TaskRequest) -> float:
    """태스크를 기다리는 상한 — agentd 의 ``TO_001`` 결과가 돌아올 여유를 더한다 (#314)."""
    return task.config.timeout_s + CONTROL_OVERHEAD_S
