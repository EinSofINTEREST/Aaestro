"""Tool namespace contract.

Tool 이름의 네임스페이스 규약. MCP tool 은 접두사로 skillset tool 과 구분되며,
이 구분에 재시도·알림 전략(05)과 메트릭 라벨이 걸려 있다.

정의가 여러 곳에 흩어지면 하나만 바뀌었을 때 **조용히 갈라진다** — MCP tool
실패가 ``SKILL_001`` 로 잘못 변환되고 메트릭의 출처 라벨도 함께 틀어진다.
그래서 이 상수는 저장소에 하나만 존재한다.
"""

from __future__ import annotations

import base64
import binascii
import json
from contextvars import ContextVar
from typing import Final
from urllib.parse import quote, unquote

from aaestro.core.errors import ErrorCode
from aaestro.core.identifiers import identifier_problem

MCP_TOOL_PREFIX: Final = "mcp__"

MCP_TASK_HEADER: Final = "x-aaestro-task"
"""agentd 가 원격 MCP 호출 메시지마다 싣는 태스크 헤더 (#1074) — 값은 ``encode_task_claim`` 의
(호출자, 태스크 id). 이그레스 프록시가 ``ask`` 승인 기억의 열쇠로 읽고 upstream 으로 넘기지 않는다.
컨테이너의 주장이라 인증된 값이 아니다."""

MAX_TASK_CLAIM_CHARS: Final = 2048
"""헤더 값 상한 — 디코딩 전에 본다. 128자 식별자 둘이 4바이트 UTF-8 문자여도 들어간다."""

MCP_TASK_ID: ContextVar[tuple[str | None, str] | None] = ContextVar(
    "aaestro_mcp_task_id", default=None
)
"""지금 원격 MCP 도구를 부르는 태스크의 (호출자, 태스크 id) (#1074) — 태스크 상태의 키
(``TaskRequest.key``) 와 같은 모양이고 Control 공간의 호출자는 None 이다. executor 가 tool 호출 동안
set 하고, HTTP 전송이 메시지별 헤더 ``MCP_TASK_HEADER`` 로 싣는다. 세션은 여러 태스크가 함께 쓰므로
연결 헤더로는 안 된다. MCP SDK 를 싣지 않는 agentd 경로도 import 하므로 여기 둔다."""


def encode_run_header(run_id: str) -> str:
    """run id 를 헤더 값으로 — UTF-8 퍼센트 인코딩 (#1177). 비ASCII 원문은 httpx 가 거절한다."""
    return quote(run_id, safe="")


def decode_run_header(value: str) -> str | None:
    """정규형 퍼센트 인코딩만 받는다 — UTF-8 이 아니거나 다시 인코딩한 값이 다르면 None."""
    try:
        run_id = unquote(value, errors="strict")
    except UnicodeDecodeError:
        return None
    return run_id if encode_run_header(run_id) == value else None


def encode_task_claim(caller: str | None, task_id: str) -> str:
    """(호출자, 태스크 id) 를 헤더 값으로 — UTF-8 JSON 배열의 패딩 없는 base64url.

    태스크 id 는 출력 가능한 유니코드라 그대로 헤더에 넣으면 httpx 가 ASCII 인코딩에서 실패한다.
    """
    raw = json.dumps([caller, task_id], ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode_task_claim(value: str | None) -> tuple[str | None, str] | None:
    """헤더 값을 (호출자, 태스크 id) 로 — 모양 · 식별자 규칙을 어기면 None (없는 것과 같다)."""
    if value is None or len(value) > MAX_TASK_CLAIM_CHARS:
        return None
    try:
        padded = value + "=" * (-len(value) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        # 엄격하게 — 정규형이 아닌 표기 (남는 비트 · 다른 문자) 는 같은 값의 다른 표기라 받지 않는다
        if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != value:
            return None
        claim = json.loads(raw.decode("utf-8"))
    except (UnicodeError, binascii.Error, ValueError):
        return None
    if not isinstance(claim, list) or len(claim) != 2:
        return None
    caller, task_id = claim
    if caller is not None and identifier_problem(caller) is not None:
        return None
    if identifier_problem(task_id) is not None:
        return None
    return caller, task_id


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
    "MAX_TASK_CLAIM_CHARS",
    "UNKNOWN_TOOL",
    "UNREGISTERED_TOOL_CODES",
    "decode_run_header",
    "decode_task_claim",
    "encode_run_header",
    "encode_task_claim",
    "is_mcp_tool",
    "namespaced",
    "split_namespaced",
]
