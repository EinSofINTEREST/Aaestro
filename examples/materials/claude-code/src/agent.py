"""Claude Code as an Aaestro agent.

Claude Code CLI 를 자식 프로세스로 구동하는 실행기. agentd 의 기본 루프는
Messages API 를 직접 호출하지만, 이 실행기는 **Claude Code 자신의 루프**에
태스크를 맡긴다 — tool 사용과 파일 조작은 CLI 안에서 일어난다.

02 Custom Agent 경로(`spec.entrypoint`)로 로드된다.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
from typing import TYPE_CHECKING, Any

import structlog

from aaestro.core.agent import TaskResult, TaskStatus
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.events import DoneEvent, TokenEvent
from aaestro.modules.boundary import fence_input

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from aaestro.core.agent import TaskRequest
    from aaestro.core.events import TaskEvent

COMMAND_ENV = "CLAUDE_CODE_COMMAND"
"""CLI 호출 명령 — 플래그가 바뀌어도 이미지 교체로 끝나도록 env 로 받는다."""

DEFAULT_COMMAND = "claude -p --output-format json --permission-mode bypassPermissions"
"""기본 호출. 코드에 플래그를 박지 않는다 (02 Manifest Rules 3).

``bypassPermissions`` 인 이유: 헤드리스에는 승인해 줄 사람이 없어 기본
모드면 tool 이 전부 거부된다 — 에이전트가 텍스트만 답하는 껍데기가 된다
(실제로 ``permission_denials`` 에 Write 가 쌓였다).

**권한 경계를 포기하는 것이 아니다.** 경계는 컨테이너다 (02 Docker Isolation):
non-root, ``cap_drop: ALL``, read-only rootfs, 선언된 tmpfs·볼륨만 쓰기 가능,
전용 bridge 네트워크. 바깥으로 향하는 능력은 **주입된 tool 로** 통제하고,
CLI 내부 승인 프롬프트는 그 통제의 수단이 아니다.
"""

TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 — 키 이름이지 값이 아니다
"""운영자의 구독 토큰 (#1099) — CLI 출력에 나타나면 가린다."""

REDACTED = "[redacted]"

PROMPT_KEY = "prompt"
"""태스크 입력에서 프롬프트로 쓰는 키."""

log = structlog.get_logger(__name__)


def resolve_command() -> Sequence[str]:
    """이 컨테이너가 호출할 명령.

    셸 문자열을 그대로 넘기지 않고 토큰으로 쪼갠다 — `shell=True` 는 태스크
    입력이 명령으로 해석될 여지를 만든다 (03 MCP Security 5 와 같은 이유).
    """
    return shlex.split(os.environ.get(COMMAND_ENV) or DEFAULT_COMMAND)


def build_prompt(task: TaskRequest) -> str:
    """태스크 입력을 프롬프트로 옮긴다.

    ``prompt`` 키가 있으면 그것을, 없으면 입력 전체를 JSON 으로 넘긴다 —
    조용히 빈 프롬프트를 보내면 모델이 맥락 없이 답한다. 입력은 앞 노드의 산출물 ·
    direct 요청 본문이라 신뢰하지 않는다 — 경계 표시로 감싼다 (03 MCP Rules 5).
    """
    value = task.input.get(PROMPT_KEY)
    if isinstance(value, str) and value.strip():
        text = value
    else:
        text = json.dumps(task.input, ensure_ascii=False)
    return fence_input("claude-code", task.input, text)


def redact(text: str) -> str:
    """구독 토큰의 값을 고정 문자열로 바꾼다 — CLI 출력이 나가는 모든 출구가 지난다.

    ``bypassPermissions`` 라 모델이 env 를 출력할 수 있다. 정확히 같은 문자열만 가린다 —
    인코딩하거나 나눠 쓴 출력은 막지 못한다.
    """
    token = os.environ.get(TOKEN_ENV)
    return text.replace(token, REDACTED) if token else text


def decode_prefix(raw: str) -> Any | None:
    """출력 앞머리의 JSON 하나를 읽는다 — 뒤에 붙은 잡음은 버린다.

    CLI 는 JSON 뒤에 경고문을 덧붙인다 (예: MCP 의 "does not advertise tools
    capability"). 전체를 ``json.loads`` 로 읽으면 그 한 줄 때문에 **결과 전체가
    평문으로 떨어진다** — 실제로 그랬다.
    """
    text = raw.strip()
    if not text:
        return None
    try:
        parsed, _end = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError:
        return None
    return parsed


def read_result(raw: str) -> dict[str, Any]:
    """CLI 출력에서 산출물을 꺼낸다.

    JSON 이 아니면 원문을 그대로 싣는다 — 파싱 실패로 결과를 버리면 태스크가
    조용히 빈 채로 끝난다.
    """
    text = raw.strip()
    if not text:
        return {}
    parsed = decode_prefix(text)
    if parsed is None:
        return {"text": text}

    if isinstance(parsed, dict):
        # CLI 의 구조화 출력은 결과를 result 에 담는다 — 없으면 전체를 싣는다
        result = parsed.get("result")
        return {"result": result, "raw": parsed} if result is not None else parsed
    return {"result": parsed}


def cli_error(raw: str) -> str | None:
    """CLI 가 stdout 에 실어 보낸 실패 사유 — 실패가 아니면 ``None``.

    구조화 출력은 실패도 0 이 아닌 종료코드와 **함께 stdout 에 JSON 으로**
    남긴다 (``is_error: true`` + ``result``). 그 사유를 읽지 않으면
    "exited with a failure" 만 남아 원인을 알 수 없다.
    """
    parsed = decode_prefix(raw)
    if not isinstance(parsed, dict) or not parsed.get("is_error"):
        return None
    reason = parsed.get("result")
    return str(reason) if reason else "claude code reported a failure"


class ClaudeCodeExecutor:
    """Runs one task through the Claude Code CLI.

    태스크 하나를 Claude Code CLI 로 실행합니다.

    Attributes:
        manifest: 이 에이전트의 선언 — 로깅과 에러 컨텍스트에 쓰입니다.
    """

    def __init__(self, manifest: Any) -> None:
        self.manifest = manifest
        self.agent = manifest.name

    async def execute(self, task: TaskRequest) -> TaskResult:
        """Run the task and return its result.

        태스크를 실행하고 결과를 돌려줍니다. 실패는 예외가 아니라
        ``TaskResult`` 로 보고합니다 — 태스크 실패가 데몬을 죽이면 안 됩니다
        (02 Rule 4).

        Args:
            task: The task to run.

        Returns:
            The completed or failed result.
        """
        try:
            output = await self._run(task)
        except AaestroError as err:
            log.error(
                "claude code task failed",
                agent=self.agent,
                task_id=task.task_id,
                error_code=str(err.code),
            )
            return TaskResult.failed(task, err.payload())

        return TaskResult.completed(task, output=output)

    async def stream(self, task: TaskRequest) -> AsyncIterator[TaskEvent]:
        """Stream the task result.

        CLI 를 한 번에 실행하므로 결과를 한 이벤트로 흘린 뒤 완료를 알립니다 —
        토큰 단위 스트리밍은 CLI 의 스트림 출력을 붙일 때 열립니다.
        """
        result = await self.execute(task)
        if result.status is TaskStatus.COMPLETED:
            yield TokenEvent(task_id=task.task_id, text=json.dumps(result.output))
        yield DoneEvent(task_id=task.task_id, status=result.status, output=result.output)

    async def _run(self, task: TaskRequest) -> dict[str, Any]:
        """CLI 를 자식 프로세스로 실행한다."""
        # 명령을 세우지 못한 것도 태스크 실패다 — execute 는 AaestroError 만 결과로 옮기므로,
        # 여기서 새는 ValueError/OSError 는 typed 실패가 아니라 최상위 INTERNAL 이 된다
        try:
            command = [*resolve_command(), build_prompt(task)]
        except ValueError as err:
            raise self._error(
                ErrorCode.LLM_003,
                ErrorCategory.MODEL,
                f"{COMMAND_ENV} is not a valid command line",
                task,
            ) from err
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as err:
            # 실행 파일만 싣는다 — 마지막 인자는 태스크 입력으로 만든 프롬프트다
            raise self._error(
                ErrorCode.LLM_003,
                ErrorCategory.MODEL,
                "claude code could not be started",
                task,
                executable=command[0],
                cause=type(err).__name__,
            ) from err

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=task.config.timeout_s
            )
        except TimeoutError as err:
            # 자식을 정리하지 않으면 컨테이너에 좀비가 쌓인다 (02 Rule 1)
            await self._terminate(process)
            raise self._error(
                ErrorCode.TO_001,
                ErrorCategory.TIMEOUT,
                f"claude code exceeded {task.config.timeout_s}s",
                task,
                retryable=True,
            ) from err
        except asyncio.CancelledError:
            await self._terminate(process)
            raise

        # 결과 · 이벤트 · 오류는 모두 이 두 글에서 나온다 — 여기서 한 번 가린다
        raw = redact(stdout.decode(errors="replace"))
        errors = redact(stderr.decode(errors="replace"))
        reported = cli_error(raw)

        if process.returncode != 0 or reported is not None:
            # CLI 는 실패 사유를 **stdout 의 JSON** 에 담는다 — stderr 만 보면
            # 운영자가 받는 details 가 비어 원인을 잃는다 (실제로 그랬다)
            raise self._error(
                ErrorCode.LLM_003,
                ErrorCategory.MODEL,
                reported or "claude code exited with a failure",
                task,
                returncode=str(process.returncode),
                stderr=errors[-500:],
            )

        return read_result(raw)

    async def _terminate(self, process: asyncio.subprocess.Process) -> None:
        """자식 프로세스를 정리한다 — 종료를 기다려 좀비를 남기지 않는다."""
        if process.returncode is not None:
            return
        process.kill()
        await process.wait()

    def _error(
        self,
        code: ErrorCode,
        category: ErrorCategory,
        message: str,
        task: TaskRequest,
        *,
        retryable: bool = False,
        **details: str,
    ) -> AaestroError:
        """실패를 구조화 에러로."""
        return AaestroError(
            category=category,
            code=code,
            message=message,
            agent=self.agent,
            task_id=task.task_id,
            retryable=retryable,
            details=details,
        )
