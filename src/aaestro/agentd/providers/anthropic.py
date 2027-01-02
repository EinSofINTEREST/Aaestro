"""Anthropic model provider.

``Model`` Protocol 뒤에 Anthropic SDK 를 바인딩한다. SDK 는 이 경계 밖으로
새어나가지 않는다 — executor 는 provider 사정을 알지 못한다.

**SDK 자체 재시도는 끈다** (05 Retry Layering): 재시도 계층은 agentd 하나이며,
provider 도 재시도하면 backoff 가 곱해져 rate limit 을 더 오래 문다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import anthropic
import httpx2

from aaestro.agentd.executor import (
    AssistantTurn,
    Message,
    ModelResponse,
    ToolCall,
    ToolTurn,
    UserTurn,
)
from aaestro.agentd.providers.egress_refusal import egress_refusal
from aaestro.core.agent import ModelUsage
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    raise_detached,
    require_encodable,
    require_within,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from aaestro.core.manifest import ModelConfig

# SDK 가 max_tokens 를 필수로 요구한다 — manifest 가 비워두면 이 값을 쓴다
DEFAULT_MAX_TOKENS = 4096

# SDK (anthropic._base_client) 가 요청 본문을 JSON 으로 만드는 메서드 — 직렬화 실패의 출처 판별
SDK_REQUEST_BUILDER = "_build_request"
STOP_MAX_TOKENS = "max_tokens"


def _model_error(
    code: ErrorCode,
    message: str,
    *,
    agent: str,
    retryable: bool,
    cause: str,
    category: ErrorCategory = ErrorCategory.MODEL,
) -> AaestroError:
    """provider 실패를 구조화 에러로 변환한다.

    기본은 MODEL 이지만 rate limit 은 **RATE_LIMIT**, 연결 실패·타임아웃은 **NETWORK**·**TIMEOUT**
    으로 분리한다 — 05 Layer Rules 는 모델 호출 boundary 가 MODEL/RATE_LIMIT/TIMEOUT/NETWORK 를
    낸다고 규정하고, RATE_LIMIT_RETRY·NETWORK_RETRY 는 각자의 카테고리만 본다. 뭉개면
    정책이 겨냥한 상황에 정책이 닿지 않는다.
    """
    return AaestroError(
        category=category,
        code=code,
        message=message,
        agent=agent,
        retryable=retryable,
        details={"cause": cause},
    )


def _raised_building_request(err: BaseException) -> bool:
    """SDK 가 요청 본문을 직렬화하는 단계 (``_build_request``) 에서 난 예외인가."""
    frame = err.__traceback__
    while frame is not None:
        if frame.tb_frame.f_code.co_name == SDK_REQUEST_BUILDER:
            return True
        frame = frame.tb_next
    return False


# 입력 길이 초과에만 쓰이는 문구 — Anthropic 은 오류 코드 없이 문구로만 알린다
_OVERFLOW_PHRASES = ("prompt is too long", "exceed context limit")


def _is_context_overflow(err: anthropic.BadRequestError) -> bool:
    """400 중 입력 context 초과만 골라낸다 — 나머지는 설정 오류다.

    ``max_tokens`` 가 모델의 출력 상한을 넘은 오류는 입력을 줄여도 풀리지 않으므로 초과가 아니다.
    **한계**: 문구는 provider 가 정하므로 목록에 없는 문구의 초과는 설정 오류로 전파된다
    (``context_overflow`` fallback 이 걸리지 않는다).
    """
    text = str(err).lower()
    return any(phrase in text for phrase in _OVERFLOW_PHRASES)


_AUTH_HEADERS = frozenset({b"x-api-key", b"authorization"})


async def _auth_as_latin_1(request: httpx2.Request) -> None:
    """SDK 는 헤더를 UTF-8 로 쓴다 — 자격은 프레임워크의 다른 클라이언트처럼 latin-1 로 (#1308)."""
    request.headers = httpx2.Headers(
        [
            (name, value.decode().encode("latin-1") if name.lower() in _AUTH_HEADERS else value)
            for name, value in request.headers.raw
        ]
    )


def _http() -> httpx2.AsyncClient:
    return anthropic.DefaultAsyncHttpxClient(event_hooks={"request": [_auth_as_latin_1]})


class _CappedAnthropic(anthropic.AsyncAnthropic):
    """본문이 상한을 넘는 요청을 보내지 않는 SDK 클라이언트."""

    def __init__(self, *, agent: str, max_body_bytes: int) -> None:
        # provider SDK 재시도와 중복되면 backoff 가 곱해진다 (05 Retry Layering)
        super().__init__(max_retries=0, http_client=_http())
        self._agent = agent
        self._max_body_bytes = max_body_bytes

    async def _prepare_request(self, request: httpx2.Request) -> None:
        # 본문은 SDK 가 만든다 — 밖에서 다시 직렬화하면 실제 크기와 어긋난다
        require_within(
            len(request.content),
            self._max_body_bytes,
            message="model request is too large",
            agent=self._agent,
        )


@dataclass
class AnthropicModel:
    """The ``Model`` implementation backed by the Anthropic SDK.

    manifest 의 ``spec.model`` 이 모델을 결정한다 — 코드에 모델명을 하드코딩하지
    않는다 (02 Manifest Rules 3).
    """

    config: ModelConfig
    agent: str
    client: Any = None
    max_body_bytes: int | None = None
    """이그레스 프록시의 본문 상한 — 프록시를 거치지 않으면 None (제한 없음)."""

    def __post_init__(self) -> None:
        if self.client is not None:
            return
        if self.max_body_bytes is None:
            # provider SDK 재시도와 중복되면 backoff 가 곱해진다 (05 Retry Layering)
            self.client = anthropic.AsyncAnthropic(max_retries=0, http_client=_http())
        else:
            self.client = _CappedAnthropic(agent=self.agent, max_body_bytes=self.max_body_bytes)

    async def run(
        self, system: str, messages: Sequence[Message], tools: Sequence[Any]
    ) -> ModelResponse:
        """Run one model turn.

        한 턴을 실행합니다. 재시도·라우팅 판단이 걸린 실패는 그 판단이 보는
        카테고리로 변환합니다.

        대화는 provider 의 구조 그대로 보낸다: 운영자 지시는 ``system``, 도구 호출은 assistant 의
        ``tool_use`` 블록, 결과는 그 ``id`` 를 가리키는 ``tool_result`` 블록 (#308).

        **설정 오류는 그대로 전파합니다**: context 초과가 아닌 400 을
        ``LLM_002`` 로 덮으면 운영자가 프롬프트만 줄이다 시간을 버립니다.

        Args:
            system: Operator instructions (the promptset's ``system`` template).
            messages: The conversation so far — 태스크 입력, 모델 응답, 도구 결과.
            tools: Tool specs the model may call.

        Returns:
            The model's response — tool 호출이 없으면 최종 응답입니다.

        Raises:
            AaestroError: RATE_LIMIT/``LLM_001`` rate limited, MODEL/``LLM_002``
                context exceeded, MODEL/``LLM_003`` provider server error (5xx),
                TIMEOUT/``NET_002`` request timed out, NETWORK/``NET_001``
                connection failed, MODEL/``LLM_004`` if the response cannot be
                interpreted, VALIDATION/``VAL_002`` if the request cannot be encoded or
                exceeds ``max_body_bytes``, FORBIDDEN/``ACC_001`` · NETWORK/``ACC_002``
                if the egress proxy refused the call (``egress_refusal``).
            anthropic.APIStatusError: Configuration errors (unknown model,
                invalid arguments) propagate unchanged — 프레임워크가 고칠 수
                있는 실패가 아닙니다.
        """
        request: dict[str, Any] = {
            "model": self.config.name,
            "max_tokens": self.config.max_tokens or DEFAULT_MAX_TOKENS,
            "messages": _with_conversation_breakpoint(to_message_params(messages)),
        }
        if system:
            # 같은 에이전트 버전의 시스템 자리는 매 호출 같다 — 끝 블록의 breakpoint 가
            # tools 와 system 을 한 prefix 로 캐시한다. prefix 가 모델별 최소 캐시 길이보다
            # 짧으면 캐시되지 않는다
            request["system"] = [
                {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}
            ]
        if self.config.effort is not None:
            # sampling 파라미터는 현재 API 가 받지 않는다 — effort 가 그 자리다
            request["output_config"] = {"effort": self.config.effort}
        if tools:
            request["tools"] = [_to_tool_schema(tool) for tool in tools]
            # NaN 기본값 같은 스키마는 SDK 직렬화에서 날 ValueError 로 새어 INTERNAL_001 이 된다 —
            # 대화는 SDK 원본 블록이라 못 재지만 tools 는 순수 JSON 이라 전송 전에 잰다
            require_encodable(
                request["tools"], message="model request is not encodable", agent=self.agent
            )

        try:
            try:
                message = await self.client.messages.create(**request)
            except anthropic.APIStatusError as err:
                # 프록시의 거절이 상태 코드별 변환 (403 · 503) 에 provider 실패로 잡히기 전에
                refusal = egress_refusal(err.response.headers, err.status_code, agent=self.agent)
                if refusal is not None:
                    raise refusal from err
                raise
        except ValueError as err:
            # SDK 직렬화에서 터진다 — 대화에 돌려보내는 provider 원본 블록이 JSON 이 아닌 객체라
            # 전송 전 검사 (require_encodable) 를 쓸 수 없다. 입력 탓이라 provider 장애가 아니다.
            # surrogate 는 UnicodeEncodeError, NaN · inf 는 요청 본문을 만드는 단계의 ValueError —
            # 그 단계 밖의 ValueError 는 provider 쪽 결함일 수 있어 그대로 둔다
            if not isinstance(err, UnicodeEncodeError) and not _raised_building_request(err):
                raise
            raise_detached(
                AaestroError(
                    ErrorCategory.VALIDATION,
                    ErrorCode.VAL_002,
                    "model request is not encodable",
                    agent=self.agent,
                    retryable=False,
                    details={"kind": "not_encodable"},
                )
            )
        except anthropic.RateLimitError as err:
            raise _model_error(
                ErrorCode.LLM_001,
                "provider rate limited",
                agent=self.agent,
                retryable=True,
                cause=type(err).__name__,
                # 재시도 전략이 다르다 — 10초 시작 5회 (RATE_LIMIT_RETRY)
                category=ErrorCategory.RATE_LIMIT,
            ) from err
        except anthropic.BadRequestError as err:
            if not _is_context_overflow(err):
                raise
            raise _model_error(
                ErrorCode.LLM_002,
                "context length exceeded",
                agent=self.agent,
                # 같은 프롬프트로 다시 보내도 같은 길이다 — 줄여야 한다
                retryable=False,
                cause=type(err).__name__,
            ) from err
        except anthropic.InternalServerError as err:
            raise _model_error(
                ErrorCode.LLM_003,
                "provider server error",
                agent=self.agent,
                retryable=True,
                cause=type(err).__name__,
            ) from err
        # APITimeoutError 는 APIConnectionError 의 하위 클래스라 먼저 잡는다
        except anthropic.APITimeoutError as err:
            raise _model_error(
                ErrorCode.NET_002,
                "provider request timed out",
                agent=self.agent,
                retryable=True,
                cause=type(err).__name__,
                category=ErrorCategory.TIMEOUT,
            ) from err
        except anthropic.APIConnectionError as err:
            # MODEL 로 덮으면 NETWORK_RETRY 와 선언 retry.network 가 한 번도 동작하지 않는다
            raise _model_error(
                ErrorCode.NET_001,
                "provider connection failed",
                agent=self.agent,
                retryable=True,
                cause=type(err).__name__,
                category=ErrorCategory.NETWORK,
            ) from err

        return self._interpret(message)

    def _interpret(self, message: Any) -> ModelResponse:
        """Convert a provider message into the framework's response.

        provider 응답을 프레임워크 표현으로 옮깁니다.

        Raises:
            AaestroError: MODEL/``LLM_004`` if the payload has no usable content.
        """
        try:
            blocks = list(message.content)
            text = "".join(block.text for block in blocks if block.type == "text")
            tool_calls = tuple(
                ToolCall(id=block.id, name=block.name, arguments=dict(block.input or {}))
                for block in blocks
                if block.type == "tool_use"
            )
            truncated = message.stop_reason == STOP_MAX_TOKENS
            raw = message.usage
            usage = ModelUsage(
                # 응답의 input_tokens 는 캐시에 쓰고 읽은 토큰을 뺀 값이다 — 합쳐야
                # openai-compat 의 prompt_tokens 와 같은 뜻의 입력 집계가 된다
                input_tokens=raw.input_tokens
                + (raw.cache_creation_input_tokens or 0)
                + (raw.cache_read_input_tokens or 0),
                output_tokens=raw.output_tokens,
            )
        except (AttributeError, TypeError, ValueError) as err:
            # 응답 모양이 계약과 다르면 그대로 흘려보내지 않는다 — 조용히 빈
            # 응답으로 처리하면 태스크가 성공한 것처럼 끝난다
            raise _model_error(
                ErrorCode.LLM_004,
                "model response could not be interpreted",
                agent=self.agent,
                retryable=False,
                cause=type(err).__name__,
            ) from err

        # 원본 블록을 들고 간다 — thinking 블록은 다음 턴에 바뀌지 않은 채 돌아가야 한다
        return ModelResponse(
            content=text, tool_calls=tool_calls, usage=usage, truncated=truncated, raw=blocks
        )


def to_message_params(messages: Sequence[Message]) -> list[dict[str, Any]]:
    """The conversation in the provider's message shape, with roles alternating.

    대화 전체를 provider 의 메시지 열로 옮긴다. 이 provider 에서는 도구 결과도 ``user`` 역할이라,
    tool 턴 뒤에 온 user 턴(운영자 steer, #364)을 따로 보내면 ``user`` 가 연속된다. 연속된 같은
    역할을 받아 주는지는 provider 마다 다르고 실 API 로 확인하지 않았으므로 **받아 주는 것에
    기대지 않는다**: 연속된 ``user`` 메시지는 하나로 합친다. 블록 순서는 그대로라
    ``tool_result`` 가 먼저, steer 의 text 가 그 뒤에 온다.

    연속이 없는 대화(steer 없음)는 메시지별 변환과 같은 결과다.
    """
    params: list[dict[str, Any]] = []
    for message in messages:
        param = to_message_param(message)
        if params and param["role"] == "user" and params[-1]["role"] == "user":
            params[-1]["content"] = [*params[-1]["content"], *param["content"]]
            continue
        params.append(param)
    return params


def _with_conversation_breakpoint(params: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Put the incremental cache breakpoint on the last block of the last user message.

    다음 호출이 이번 호출까지의 대화 prefix 를 캐시에서 읽는다. user 메시지는 어댑터가 매번 새로
    만든 dict 라 안전하다 — assistant 메시지 (모델이 돌려준 원본 블록, thinking 은 cache_control
    필드가 없고 바꾸면 400) 는 건드리지 않는다. assistant 로 끝나는 요청이면 그 앞의 user 메시지다.
    """
    for i in range(len(params) - 1, -1, -1):
        if params[i]["role"] != "user":
            continue
        content = params[i]["content"]
        block = {**content[-1], "cache_control": {"type": "ephemeral"}}
        patched = {**params[i], "content": [*content[:-1], block]}
        return [*params[:i], patched, *params[i + 1 :]]
    return params


def to_message_param(message: Message) -> dict[str, Any]:
    """One framework conversation turn in the provider's message shape."""
    if isinstance(message, UserTurn):
        return {"role": "user", "content": [{"type": "text", "text": p} for p in message.parts]}
    if isinstance(message, AssistantTurn):
        return {"role": "assistant", "content": _assistant_content(message)}
    if isinstance(message, ToolTurn):
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": outcome.call_id,
                    "content": outcome.content,
                    **({"is_error": True} if outcome.is_error else {}),
                }
                for outcome in message.outcomes
            ],
        }
    raise TypeError(f"unknown conversation turn: {type(message).__name__}")


def _assistant_content(turn: AssistantTurn) -> list[Any]:
    """provider 가 준 블록이 있으면 그대로 — 없으면(다른 모델이 만든 턴) 텍스트와 호출로 짓는다."""
    # 이 어댑터의 원본은 블록 리스트다 — 다른 provider 의 원본(fallback 으로 온 턴)은 다시 짓는다
    if isinstance(turn.raw, list):
        return list(turn.raw)
    content: list[Any] = [{"type": "text", "text": turn.content}] if turn.content else []
    content += [
        {"type": "tool_use", "id": call.id, "name": call.name, "input": dict(call.arguments)}
        for call in turn.tool_calls
    ]
    return content


TOOL_NAME_PATTERN: Final = re.compile(r"[a-zA-Z0-9_-]{1,128}")
"""Anthropic 도구 이름 제약 — 공식 문서 define-tools 의 `name`: "Must match the regex
`^[a-zA-Z0-9_-]{1,128}$`". bootstrap 이 광고 전에 대조한다."""


def _to_tool_schema(tool: Any) -> dict[str, Any]:
    """Render a tool spec in the provider's format.

    tool 계약을 provider 형식으로 옮깁니다. ``mcp__`` 네임스페이스는 그대로
    유지됩니다 — 이름이 곧 출처 판별이기 때문입니다 (05 Layer Rules).
    """
    schema = tool if isinstance(tool, dict) else tool.to_tool_schema()
    return {
        "name": schema["name"],
        "description": schema.get("description", ""),
        "input_schema": schema.get("parameters") or schema.get("input_schema") or {},
    }


__all__ = ["DEFAULT_MAX_TOKENS", "AnthropicModel", "to_message_param", "to_message_params"]
