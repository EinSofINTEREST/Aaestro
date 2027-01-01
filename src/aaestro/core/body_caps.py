"""Request body caps — one definition shared by the receiver and the clients that send to it.

요청 본문 상한의 단일 정의. 받는 쪽은 이 값으로 413 (A2A 는 JSON-RPC 거절) 을 내고, 보내는 쪽은 같은
값으로 전송 전에 잰다 — 받는 쪽이 나머지를 읽지 않고 닫으면 보낸 쪽은 거절 대신 연결 끊김을 본다
(#1263). 값이 같아도 서비스마다 자기 상수다. 재료 업로드의 상한만 ``orchestrator.bodies`` 에 있다.

에이전트 이미지와 CLI 가 import 한다 — fastapi · httpx 를 끌어오지 않는다.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aaestro.core.errors import require_within

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import httpx

AGENTD_BODY_MAX_BYTES = 4 * 1024 * 1024
"""agentd Control API 의 본문 상한 (#774) — JSON 본문 크기 기준이다. 렌더의 태스크 입력 전송 상한
(``RENDER_INPUT_MAX_BYTES``, 약 4 MB) 은 직렬화 (pickle) 크기라 단위가 다르다 — JSON 은 이스케이프로
최대 6배까지 커진다. 노드 입력은 크기 상한이 없는 그래프 state 에서 오므로 control plane 의
1 MiB 보다 클 수 있다."""

CONTROL_PLANE_BODY_MAX_BYTES = 1024 * 1024
"""control plane 의 JSON 본문 상한 — 재료 업로드 · deliver 외의 본문은 선언 · 요청이라 넉넉하다."""

DELIVER_BODY_MAX_BYTES = 4 * 1024 * 1024
"""A2A 응답 전달 (``POST /v1/access/a2a/deliver``) 의 상한 — 피호출자의 응답을 싣는다."""

MEMORY_BODY_MAX_BYTES = 1024 * 1024
"""Memory Service 의 상한 — 항목 content 8 KiB 의 JSON 이스케이프 (바이트당 최대 6) 와 질의에
넉넉하다."""

A2A_BODY_MAX_BYTES = 1024 * 1024
"""A2A 서버의 상한 (#744) — 호출자 확인 **전에** 읽는 본문이라 자격 없는 peer 가 요청마다 쥘 수 있는
메모리의 상한이기도 하다."""

EGRESS_PROVIDER_BODY_MAX_BYTES = 16 * 1024 * 1024
"""이그레스 프록시의 모델 · 결정 provider 중계 상한 (#1243) — 긴 대화 · 첨부를 싣는다."""

EGRESS_MCP_BODY_MAX_BYTES = 4 * 1024 * 1024
"""이그레스 프록시의 원격 MCP 상한 (#1243) — 도구 인자는 agentd 의 상한과 같은 크기면 된다."""


def refuse_oversized(
    limit: int, *, message: str, agent: str | None = None
) -> Callable[[httpx.Request], Awaitable[None]]:
    """An httpx request hook refusing a body over ``limit`` before it is sent.

    httpx 요청 훅 — 직렬화가 끝난 본문을 전송 전에 재어 ``VAL_002`` (``too_large``) 로 거절한다.
    받는 쪽의 상한을 넘기면 안 되는 클라이언트의 ``event_hooks`` 에 단다.
    """

    async def check(request: httpx.Request) -> None:
        require_within(len(request.content), limit, message=message, agent=agent)

    return check


__all__ = [
    "A2A_BODY_MAX_BYTES",
    "AGENTD_BODY_MAX_BYTES",
    "CONTROL_PLANE_BODY_MAX_BYTES",
    "DELIVER_BODY_MAX_BYTES",
    "EGRESS_MCP_BODY_MAX_BYTES",
    "EGRESS_PROVIDER_BODY_MAX_BYTES",
    "MEMORY_BODY_MAX_BYTES",
    "refuse_oversized",
]
