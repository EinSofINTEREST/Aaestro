"""Model requests over the egress proxy's body cap are refused before sending (#1243).

실제 SDK · httpx 직렬화를 지난 본문으로 잰다 — 작은 상한을 주입해 큰 본문을 만들지 않는다.
"""

from __future__ import annotations

from typing import Any

import httpx
import httpx2
import pytest

from aaestro.agentd.executor import ModelResponse, UserTurn
from aaestro.agentd.models import ModelChains
from aaestro.agentd.providers.anthropic import AnthropicModel
from aaestro.agentd.providers.openai_compat import OpenAICompatModel
from aaestro.core.errors import AaestroError, CircuitState, ErrorCategory, ErrorCode
from aaestro.core.manifest import ModelConfig

PROVIDERS = ["anthropic", "openai-compat"]
MESSAGES = [UserTurn(parts=("zzmark 한글",))]
TOOLS = [{"name": "search", "description": "d", "parameters": {"type": "object"}}]

ANTHROPIC_REPLY = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "m",
    "content": [{"type": "text", "text": "done"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}
OPENAI_REPLY = {
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
}


@pytest.fixture(autouse=True)
def _endpoint(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://egress:8081/anthropic")


def adapter(config: ModelConfig, limit: int | None) -> tuple[Any, list[bytes]]:
    """전송만 대역인 실제 어댑터와, 전송된 본문 목록."""
    sent: list[bytes] = []
    if config.provider == "anthropic":

        def answer(request: httpx2.Request) -> httpx2.Response:
            sent.append(request.content)
            return httpx2.Response(200, json=ANTHROPIC_REPLY)

        model = AnthropicModel(config=config, agent="researcher", max_body_bytes=limit)
        # 어댑터가 만든 SDK 클라이언트를 그대로 쓴다 — 전송만 바꾼다
        model.client._client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
        return model, sent

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, json=OPENAI_REPLY)

    return (
        OpenAICompatModel(
            config=config,
            agent="researcher",
            base_url="http://egress:8081/openai-compat",
            credential="cred",
            client=httpx.AsyncClient(transport=httpx.MockTransport(reply)),
            max_body_bytes=limit,
        ),
        sent,
    )


async def body_size(provider: str) -> int:
    """상한 없이 보낸 실제 본문 크기."""
    model, sent = adapter(ModelConfig(provider=provider, name="m"), None)
    await model.run("sys", MESSAGES, TOOLS)
    [body] = sent
    return len(body)


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_a_request_of_exactly_the_limit_is_sent(provider):
    size = await body_size(provider)
    model, sent = adapter(ModelConfig(provider=provider, name="m"), size)

    response = await model.run("sys", MESSAGES, TOOLS)

    assert response.content == "done"
    assert [len(body) for body in sent] == [size]


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_a_request_over_the_limit_is_val_002_and_moves_nothing(provider):
    """전송 · 재시도 · fallback · circuit 어느 것도 움직이지 않는다 — 다시 보내도 같은 크기다."""
    size = await body_size(provider)
    config = ModelConfig.model_validate(
        {
            "provider": provider,
            "name": "m",
            "fallbacks": [
                {
                    "provider": provider,
                    "name": "backup",
                    "on": ["rate_limit", "server_error", "context_overflow"],
                }
            ],
            "circuit": {"max_failures": 1, "reset_s": 60},
        }
    )
    primary, sent = adapter(config, size - 1)
    called: list[str] = []
    slept: list[float] = []

    async def sleep(delay: float) -> None:
        slept.append(delay)

    async def call(link: Any) -> ModelResponse:
        called.append(link.name)
        return await link.model.run("sys", MESSAGES, TOOLS)

    chain = ModelChains(agent="researcher", factory=lambda _config: primary).for_config(config)
    for _ in range(3):
        with pytest.raises(AaestroError) as caught:
            await chain.turn(call, sleep=sleep, agent="researcher")
        err = caught.value
        assert (err.category, err.code, err.retryable, err.agent) == (
            ErrorCategory.VALIDATION,
            ErrorCode.VAL_002,
            False,
            "researcher",
        )
        assert err.details == {"kind": "too_large", "size_bytes": size, "limit": size - 1}
        assert "zzmark" not in repr(err.payload()) and err.__cause__ is None

    assert sent == [] and slept == []
    assert called == ["m"] * 3
    assert [link.breaker.state for link in chain.links if link.breaker] == [
        CircuitState.CLOSED,
        CircuitState.CLOSED,
    ]
