"""Tool namespace contract.

Tool 이름의 네임스페이스 규약. MCP tool 은 접두사로 skillset tool 과 구분되며,
이 구분에 재시도·알림 전략(05)과 메트릭 라벨이 걸려 있다.

정의가 여러 곳에 흩어지면 하나만 바뀌었을 때 **조용히 갈라진다** — MCP tool
실패가 ``SKILL_001`` 로 잘못 변환되고 메트릭의 출처 라벨도 함께 틀어진다.
그래서 이 상수는 저장소에 하나만 존재한다.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Final

from aaestro.core.errors import ErrorCode

MCP_TOOL_PREFIX: Final = "mcp__"

MCP_TASK_HEADER: Final = "x-aaestro-task"
"""agentd 가 원격 MCP 호출 메시지마다 싣는 태스크 id 헤더 (#1074) — 이그레스 프록시가 ``ask``
승인 기억의 열쇠로 읽고 upstream 으로 넘기지 않는다. 컨테이너의 주장이라 인증된 값이 아니다."""

MCP_TASK_ID: ContextVar[str | None] = ContextVar("aaestro_mcp_task_id", default=None)
"""지금 원격 MCP 도구를 부르는 태스크의 id (#1074) — executor 가 tool 호출 동안 set 하고, HTTP
전송이 메시지별 헤더 ``MCP_TASK_HEADER`` 로 싣는다. 세션은 여러 태스크가 함께 쓰므로 연결
헤더로는 안 된다. MCP SDK 를 싣지 않는 agentd 경로도 import 하므로 여기 둔다."""

UNKNOWN_TOOL: Final = "unknown"
"""미등록 tool 의 메트릭 ``tool`` 라벨 — 호출자(모델)가 고른 값을 라벨로 쓰지 않는다 (#336)."""

# 미등록 이름에 내는 코드 — skillset (agentd/tools.py unknown_tool) 은 MOD_001, MCP 는 MCP_002.
# shortcut: 코드로 판별해 등록된 skill 이 직접 던진 MOD_001, 재연결 뒤 목록에서 빠진 MCP tool 의
# MCP_002 도 unknown 으로 센다 — 정확히 가르려면 registry 에 등록 여부 조회를 더한다
UNREGISTERED_TOOL_CODES: Final = frozenset({ErrorCode.MOD_001, ErrorCode.MCP_002})


def is_mcp_tool(name: str) -> bool:
    """이 tool 이름이 MCP 서버에서 온 것인지."""
    return name.startswith(MCP_TOOL_PREFIX)


def namespaced(server: str, tool: str) -> str:
    """MCP tool 을 ``mcp__{server}__{tool}`` 로 네임스페이싱한다."""
    return f"{MCP_TOOL_PREFIX}{server}__{tool}"


def split_namespaced(name: str) -> tuple[str, str] | None:
    """Split a namespaced MCP tool name into server and tool.

    ``mcp__{server}__{tool}`` 를 서버와 tool 로 나눕니다. 형식이 아니면 None —
    skillset tool 과 구분하는 판별에도 씁니다.

    Args:
        name: The possibly namespaced tool name.

    Returns:
        ``(server, tool)`` or None if the name is not an MCP tool.
    """
    if not is_mcp_tool(name):
        return None
    remainder = name[len(MCP_TOOL_PREFIX) :]
    server, separator, tool = remainder.partition("__")
    if not separator or not server or not tool:
        return None
    return server, tool


__all__ = [
    "MCP_TASK_HEADER",
    "MCP_TASK_ID",
    "MCP_TOOL_PREFIX",
    "UNKNOWN_TOOL",
    "UNREGISTERED_TOOL_CODES",
    "is_mcp_tool",
    "namespaced",
    "split_namespaced",
]
