"""Deterministic fake model provider for E2E.

E2E 에서도 실제 LLM 을 호출하지 않는다 (06 Testing 3) — 비결정적이고 비용이
들며, CI 에서 API key 부재로 실패해야 정상이다.

이 서버는 요청 내용으로 응답을 결정한다: 같은 입력이면 항상 같은 출력이라
테스트가 흔들리지 않는다.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PORT = int(os.environ.get("FAKE_PROVIDER_PORT", "8000"))
MAX_BODY_BYTES = 1 << 20


def respond_to(prompt: str) -> dict[str, Any]:
    """Derive a deterministic Messages API response from the prompt.

    프롬프트로부터 결정적 응답을 만듭니다 — 해시를 써서 같은 입력이 항상 같은
    출력을 내되, 서로 다른 입력은 구분됩니다.

    **Anthropic Messages API 의 응답 모양**을 따릅니다. 자체 형식으로 답하면
    에이전트가 이 대역을 쓸 수 없어, E2E 가 실제 실행 경로를 태우지 못합니다
    (#153).
    """
    digest = hashlib.blake2b(prompt.encode("utf-8"), digest_size=6).hexdigest()
    return {
        "id": f"msg_{digest}",
        "type": "message",
        "role": "assistant",
        "model": "fake-model",
        "content": [{"type": "text", "text": _content_for(prompt, digest)}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": max(len(prompt) // 4, 1), "output_tokens": 8},
    }


def prompt_of(payload: dict[str, Any]) -> str:
    """요청에서 프롬프트를 꺼낸다 — Messages API 는 ``messages[]`` 로 싣는다."""
    parts: list[str] = []
    for message in payload.get("messages") or []:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(block.get("text", "") for block in content if isinstance(block, dict))
    return "\n".join(parts)


_ASKS_FOR = re.compile(r"exactly these keys: (.+)")
# 공백과 ``<`` 앞까지 잡는다 — 태스크 입력은 경계 표기 안에 놓이므로 (04 Promptset Rules 2)
# 이름 바로 뒤에 닫는 표기 (``<<end-…``) 가 붙을 수 있다. ``.`` · ``/`` 가 든 이름도 잡혀야 한다
_USE_TOOL = re.compile(r"use tool ([^\s<]+)")
_WITH = re.compile(r"\s+with\s+")
# ``hold <N>s`` — 응답을 N 초 늦춘다. 실행 중인 태스크가 있어야 하는 E2E (UI 개입, #939) 용
_HOLD = re.compile(r"hold (\d{1,2})s")


def hold_for(prompt: str) -> None:
    """프롬프트가 ``hold <N>s`` 를 담으면 응답 전에 N 초 기다린다 — 같은 프롬프트면 늘 같다."""
    wanted = _HOLD.search(prompt)
    if wanted is not None:
        time.sleep(int(wanted.group(1)))


def tool_use_for(payload: dict[str, Any], prompt: str) -> dict[str, Any] | None:
    """프롬프트가 ``use tool <name> [with {json}]`` 을 담으면 그 도구를 부른다 — **한 번만**.

    도구 호출을 거치는 E2E(MCP 세션 장애 등)가 실제 실행 루프를 타게 하려는 것이다. 요청의
    ``tools`` 에 없는 이름이면 부르지 않는다 (광고되지 않은 도구를 모델이 부를 수는 없다).
    대화에 이미 ``tool_result`` 가 있으면 텍스트로 끝낸다 — 매번 부르면 루프가 상한까지 돈다.
    """
    wanted = _USE_TOOL.search(prompt)
    if wanted is None or _answered(payload):
        return None
    name = wanted.group(1)
    if name not in {tool.get("name") for tool in payload.get("tools") or []}:
        return None
    arguments = _arguments_after(prompt, wanted.end())
    if arguments is None:
        return None
    digest = hashlib.blake2b(prompt.encode("utf-8"), digest_size=6).hexdigest()
    return {
        "id": f"msg_{digest}",
        "type": "message",
        "role": "assistant",
        "model": "fake-model",
        "content": [
            {"type": "tool_use", "id": f"toolu_{digest}", "name": name, "input": arguments}
        ],
        "stop_reason": "tool_use",
        "stop_sequence": None,
        "usage": {"input_tokens": max(len(prompt) // 4, 1), "output_tokens": 8},
    }


def _arguments_after(prompt: str, start: int) -> dict[str, Any] | None:
    """``with {json}`` 의 객체 전체 — 중첩·여러 줄도 읽는다. 없으면 ``{}``, 깨졌으면 None.

    정규식으로 ``{...}`` 를 자르면 중첩된 첫 ``}`` 에서 끊겨 요청 처리 중에 예외가 난다.
    """
    joined = _WITH.match(prompt, start)
    if joined is None:
        return {}
    try:
        value, _ = json.JSONDecoder().raw_decode(prompt, joined.end())
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _answered(payload: dict[str, Any]) -> bool:
    for message in payload.get("messages") or []:
        content = message.get("content")
        if isinstance(content, list) and any(
            isinstance(block, dict) and block.get("type") == "tool_result" for block in content
        ):
            return True
    return False


_ANSWER = re.compile(r"answer (0(?:\.\d+)?|1(?:\.0+)?)\b")
# 회상 필터 · 회상 기억 판별은 질문을 기억마다 복제하고 ask 끝에 순번을 붙인다 (decision/uses.py)
_MEMORY_INDEX = re.compile(r" \(memory (\d+)\)$")


def decide(payload: dict[str, Any]) -> dict[str, Any]:
    """Answer a Jev ``/v1/systemone`` request with deterministic probabilities.

    결정 provider 대역 (#602) — 질문마다 확률을 정한다. 지시 ``answer <p>`` 를 그 질문이 보는
    글에서 찾는다: 순번이 붙은 질문 (``(memory i)``) 은 state 의 i 번째 기억, 아니면 state 전체,
    그다음 ask. 지시가 없으면 해시라 같은 요청은 늘 같은 답이다.
    """
    state = str(payload.get("state", ""))
    questions = payload.get("questions") or {}
    answers = {
        qid: {"noul": _probability(_ask_of(question), state)} for qid, question in questions.items()
    }
    return {
        "answers": answers,
        "usage": {"input_tokens": max(len(state) // 4, 1), "output_tokens": 1},
    }


def _ask_of(question: object) -> str:
    instructions = question.get("instructions") if isinstance(question, dict) else None
    return str(instructions.get("question", "")) if isinstance(instructions, dict) else ""


def _probability(ask: str, state: str) -> float:
    for text in (_scope(ask, state), ask):
        found = _ANSWER.findall(text)
        if found:
            return float(found[-1])
    digest = hashlib.blake2b(f"{ask}\0{state}".encode(), digest_size=2).digest()
    return int.from_bytes(digest, "big") / 0xFFFF


def _scope(ask: str, state: str) -> str:
    """순번이 붙은 질문이 보는 기억 하나 — 묶음 state 의 다른 기억 지시에 휘둘리지 않게."""
    index = _MEMORY_INDEX.search(ask)
    if index is None:
        return state
    try:
        parsed = json.loads(state)
    except json.JSONDecodeError:
        return state
    for slot in ("memory", "text"):
        numbered = parsed.get(slot) if isinstance(parsed, dict) else None
        if isinstance(numbered, dict) and index.group(1) in numbered:
            return str(numbered[index.group(1)])
    return state


def chat_completion(payload: dict[str, Any]) -> dict[str, Any]:
    """Answer an OpenAI Chat Completions request — the same rules as the Messages path.

    Chat Completions 호환 요청에 답합니다 (#361). 결정 방식은 Messages 경로와 같습니다:
    프롬프트가 ``use tool <name> [with {json}]`` 을 담고 그 도구가 광고됐으면 **한 번** 부르고,
    대화에 ``role: tool`` 결과가 있으면 텍스트로 끝냅니다. 응답 모양만 Chat Completions 입니다.
    """
    prompt = chat_prompt_of(payload)
    digest = hashlib.blake2b(prompt.encode("utf-8"), digest_size=6).hexdigest()
    call = _chat_tool_call(payload, prompt, digest)
    if call is None:
        message: dict[str, Any] = {"role": "assistant", "content": _content_for(prompt, digest)}
    else:
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
    return {
        "id": f"chatcmpl-{digest}",
        "object": "chat.completion",
        "model": "fake-model",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "stop" if call is None else "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": max(len(prompt) // 4, 1), "completion_tokens": 8},
    }


def chat_prompt_of(payload: dict[str, Any]) -> str:
    """Chat Completions 요청의 프롬프트 — 사용자 턴만 본다.

    system 과 도구 결과를 섞으면 운영자 지시나 도구가 돌려준 문구가 ``use tool`` 로 읽힌다.
    """
    parts: list[str] = []
    for message in payload.get("messages") or []:
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(part.get("text", "") for part in content if isinstance(part, dict))
    return "\n".join(parts)


def _chat_tool_call(payload: dict[str, Any], prompt: str, digest: str) -> dict[str, Any] | None:
    wanted = _USE_TOOL.search(prompt)
    answered = any(m.get("role") == "tool" for m in payload.get("messages") or [])
    if wanted is None or answered:
        return None
    name = wanted.group(1)
    advertised = {(tool.get("function") or {}).get("name") for tool in payload.get("tools") or []}
    if name not in advertised:
        return None
    arguments = _arguments_after(prompt, wanted.end())
    if arguments is None:
        return None
    return {
        "id": f"call_{digest}",
        "type": "function",
        # 인자는 JSON **문자열**이다 — 객체로 내면 실제 API 와 다른 모양을 어댑터가 통과시킨다
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _content_for(prompt: str, digest: str) -> str:
    """프롬프트가 요구한 형태로 응답한다.

    출력 키를 요구하는 프롬프트에는 **그 키를 담은 JSON** 으로 답한다 —
    에이전트 이름을 하드코딩하지 않고 프롬프트에서 읽으므로, 새 에이전트가
    늘어도 이 대역을 고치지 않는다.
    """
    # **마지막** 매치를 쓴다: 계약은 템플릿 끝에 붙고, 그 앞의 렌더된 사용자
    # 입력에 같은 문구가 섞이면 대역이 입력에 휘둘린다
    matches = _ASKS_FOR.findall(prompt)
    if not matches:
        return f"fake-response:{digest}"

    keys = [key.strip() for key in matches[-1].split(",") if key.strip()]
    return json.dumps({key: _value_for(key, digest) for key in keys})


_LIST_KEYS = frozenset({"findings", "new_items", "seen_ids", "spaces", "pending_spaces", "notes"})
"""state schema 가 리스트로 선언한 키."""

_BOOL_KEYS = frozenset({"needs_research", "approved"})
"""state schema 가 불리언으로 선언한 키 — 그래프의 조건 분기가 이것을 읽는다."""

_INT_KEYS = frozenset({"notified", "compacted"})
"""state schema 가 정수로 선언한 키."""


def _value_for(key: str, digest: str) -> object:
    """키가 요구하는 형태로 값을 만든다.

    전부 문자열로 채우면 **선언과 다른 타입이 state 에 들어간다** — 그것을
    소비하는 노드가 런타임에 깨지고, 원인이 몇 단계 뒤에서 드러난다.
    대역이 계약을 지켜야 E2E 가 계약 위반을 잡을 수 있다.
    """
    if key in _LIST_KEYS:
        return [f"fake-{key}:{digest}"]
    if key in _BOOL_KEYS:
        # 조건 분기가 이 값을 읽는다 — 문자열이면 항상 참이라 분기가 죽는다
        return True
    if key in _INT_KEYS:
        return 1
    return f"fake-{key}:{digest}"


def _embedding_dimensions() -> int:
    """대역 벡터 차원 — memoryset 선언과 맞춰야 한다 (#159 가 불일치를 거부한다).

    0 이하를 그대로 두면 벡터를 만들 때 modulo 0 으로 죽는다 — 요청마다
    터지느니 기동 시점에 거부한다.
    """
    declared = os.environ.get("FAKE_EMBEDDING_DIMENSIONS", "64")
    try:
        value = int(declared)
    except ValueError as err:
        raise ValueError(f"FAKE_EMBEDDING_DIMENSIONS must be an integer: {declared!r}") from err
    if value <= 0:
        raise ValueError(f"FAKE_EMBEDDING_DIMENSIONS must be positive: {value}")
    return value


EMBEDDING_DIMENSIONS = _embedding_dimensions()


def embed(payload: dict[str, Any]) -> dict[str, Any]:
    """Answer an OpenAI-compatible embeddings request.

    입력마다 결정적 벡터를 돌려줍니다 — 같은 텍스트는 늘 같은 벡터라
    검색 결과가 재현됩니다.

    의미 유사도를 흉내내지는 않지만, **HTTP 경로·직렬화·차원 검증**이 실제로
    실행되는 것이 이 대역의 목적입니다.
    """
    texts = payload.get("input") or []
    if isinstance(texts, str):
        texts = [texts]
    return {
        "object": "list",
        "model": payload.get("model", "fake-embedding"),
        "data": [
            {"object": "embedding", "index": index, "embedding": _vector(str(text))}
            for index, text in enumerate(texts)
        ],
        "usage": {"prompt_tokens": sum(len(str(t)) // 4 for t in texts), "total_tokens": 0},
    }


def _vector(text: str) -> list[float]:
    """토큰 해시를 차원에 누적한 뒤 정규화한다 — 같은 토큰이면 가까워진다."""
    vector = [0.0] * EMBEDDING_DIMENSIONS
    for token in text.lower().split():
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        index = int.from_bytes(digest[:4], "big") % EMBEDDING_DIMENSIONS
        vector[index] += 1.0 if digest[4] % 2 == 0 else -1.0
    norm = sum(value * value for value in vector) ** 0.5
    return [value / norm for value in vector] if norm else vector


_SEEN: list[str] = []
"""대역이 받은 프롬프트 — E2E 가 **주입된 내용**을 확인하는 유일한 창구다.

auto-recall 은 프롬프트에 붙는 것이 전부라, 저장이 됐다는 것만으로는 증명되지
않는다 (#206). 대역이니 기억해도 되지만 무한히 쌓이면 곤란하므로 상한을 둔다.
"""

MAX_SEEN = 50


_KEYS: list[str] = []
"""받은 ``x-api-key`` — **E2E 전용.** 이그레스 프록시가 신원을 떼고 진짜 키를 붙였는지 본다."""


_MODELS: list[str] = []
"""받은 요청의 ``model`` 필드 — **E2E 전용.** 모델 override 가 실제 호출에 닿았는지 본다."""


_CHATS: list[dict[str, Any]] = []
"""받은 Chat Completions 요청의 요지 — **E2E 전용.** 프록시가 Bearer 자리에 무엇을 실었는지,
도구 결과가 ``role: tool`` 로 돌아왔는지 본다. 본문은 남기지 않는다."""


_DECISIONS: list[dict[str, Any]] = []
"""받은 결정 요청의 요지 — **E2E 전용** (#602). 프록시가 Bearer 자리에 무엇을 실었는지, 어느 질문에
무엇을 답했는지 본다. state 본문은 남기지 않는다."""


_TOOL_RESULTS: list[dict[str, Any]] = []
"""Messages 요청에 실려 온 ``tool_result`` 블록 — **E2E 전용** (#602). 입력 판별의 표시와 게이트의
``gated:`` 결과가 모델에 닿았는지 본다 (``prompt_of`` 는 text 블록만 모은다)."""


def _remember_decision(authorization: str, payload: dict[str, Any], answer: dict[str, Any]) -> None:
    questions = payload.get("questions") or {}
    _DECISIONS.append(
        {
            "authorization": authorization,
            "asks": [_ask_of(question) for question in questions.values()],
            "answers": [value["noul"] for value in answer["answers"].values()],
        }
    )
    del _DECISIONS[:-MAX_SEEN]


def _remember_tool_results(payload: dict[str, Any]) -> None:
    for message in payload.get("messages") or []:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            inner = block.get("content")
            if isinstance(inner, list):
                inner = "\n".join(
                    str(part.get("text", "")) for part in inner if isinstance(part, dict)
                )
            _TOOL_RESULTS.append({"content": str(inner), "is_error": bool(block.get("is_error"))})
    del _TOOL_RESULTS[:-MAX_SEEN]


def _remember_chat(authorization: str, payload: dict[str, Any]) -> None:
    _CHATS.append(
        {
            "authorization": authorization,
            "model": str(payload.get("model", "")),
            "roles": [str(m.get("role", "")) for m in payload.get("messages") or []],
        }
    )
    del _CHATS[:-MAX_SEEN]


def _remember_model(model: object) -> None:
    _MODELS.append(str(model))
    del _MODELS[:-MAX_SEEN]


def _remember_key(key: str) -> None:
    _KEYS.append(key)
    del _KEYS[:-MAX_SEEN]


def _remember(prompt: str) -> None:
    """최근 프롬프트를 기억한다 — 오래된 것부터 버린다."""
    _SEEN.append(prompt)
    del _SEEN[:-MAX_SEEN]


TELEGRAM_POLL_WAIT_S = 1.0
"""getUpdates 가 빈 배열 전에 기다리는 시간 — long polling 흉내, 테스트가 느려지지 않게 짧다."""


class FakeTelegram:
    """Telegram Bot API stand-in — **E2E 전용** (#366). 실 Telegram 은 부르지 않는다.

    봇 토큰은 env 가 아니라 테스트가 ``/telegram/reset`` 으로 넣는다 — 이 컨테이너 env 에 토큰이
    있으면 "토큰은 게이트웨이만 쥔다" 검사가 이 컨테이너를 빼야 한다.
    """

    def __init__(self) -> None:
        self._lock = threading.Condition()
        self._reset(None)

    def _reset(self, token: str | None) -> None:
        self.token = token
        self.updates: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.offset = 0
        self.next_id = 1

    def reset(self, token: str | None) -> dict[str, Any]:
        with self._lock:
            self._reset(token)
        return {"ok": True}

    def inject(self, message: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            update = {"update_id": self.next_id, "message": message}
            self.next_id += 1
            self.updates.append(update)
            self._lock.notify_all()
        return {"update_id": update["update_id"]}

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {"offset": self.offset, "pending": len(self.updates), "sent": list(self.sent)}

    def call(self, token: str, method: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self.token is None or token != self.token:
            return 401, {"ok": False, "error_code": 401, "description": "Unauthorized"}
        if method == "getMe":
            return 200, {"ok": True, "result": {"id": 1, "is_bot": True, "username": "e2e_bot"}}
        if method == "getUpdates":
            return 200, {"ok": True, "result": self._updates(body)}
        if method == "sendMessage":
            with self._lock:
                self.sent.append(body)
                return 200, {"ok": True, "result": {"message_id": 100000 + len(self.sent)}}
        return 404, {"ok": False, "error_code": 404, "description": "Not Found"}

    def _updates(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        offset = body.get("offset")
        with self._lock:
            if isinstance(offset, int):
                # offset 보다 작은 update 는 확인된 것이다 — Telegram 처럼 지운다
                self.updates = [u for u in self.updates if u["update_id"] >= offset]
                self.offset = max(self.offset, offset)
            if not self.updates:
                self._lock.wait(TELEGRAM_POLL_WAIT_S)
            return list(self.updates)


TELEGRAM = FakeTelegram()
_BOT_PATH = re.compile(r"^/bot([^/]+)/([A-Za-z]+)$")


class Handler(BaseHTTPRequestHandler):
    """Minimal request handler — one endpoint, no auth."""

    def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler 규약
        """모델 호출 요청에 결정적으로 응답한다."""
        length = min(int(self.headers.get("content-length", 0)), MAX_BODY_BYTES)
        raw = self.rfile.read(length) if length else b"{}"
        if self._telegram_post(raw):
            return
        _remember_key(self.headers.get("x-api-key", ""))
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            self.send_error(400, "invalid json")
            return

        # 경로로 갈라야 한다 — 모델과 embedding 은 응답 모양이 다르다
        if self.path.rstrip("/").endswith("/embeddings"):
            answer = embed(payload)
        elif self.path.rstrip("/").endswith("/v1/systemone"):
            answer = decide(payload)
            _remember_decision(self.headers.get("authorization", ""), payload, answer)
        elif self.path.rstrip("/").endswith("/chat/completions"):
            _remember_chat(self.headers.get("authorization", ""), payload)
            _remember(chat_prompt_of(payload))
            _remember_model(payload.get("model", ""))
            answer = chat_completion(payload)
        else:
            prompt = prompt_of(payload)
            _remember(prompt)
            _remember_tool_results(payload)
            _remember_model(payload.get("model", ""))
            hold_for(prompt)
            answer = tool_use_for(payload, prompt) or respond_to(prompt)
        self._json(200, answer)

    def _telegram_post(self, raw: bytes) -> bool:
        """Bot API 와 그 제어 경로 — 맞으면 답하고 True."""
        bot = _BOT_PATH.match(self.path)
        if bot is None and not self.path.startswith("/telegram/"):
            return False
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            payload = None
        if not isinstance(payload, dict):
            self._json(400, {"ok": False, "error_code": 400})
        elif bot is not None:
            self._json(*TELEGRAM.call(bot.group(1), bot.group(2), payload))
        elif self.path == "/telegram/reset":
            self._json(200, TELEGRAM.reset(payload.get("token")))
        elif self.path == "/telegram/updates":
            self._json(200, TELEGRAM.inject(payload))
        else:
            self._json(404, {"ok": False, "error_code": 404})
        return True

    def _json(self, status: int, answer: Any) -> None:
        body = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        """헬스 확인, 그리고 받은 프롬프트 조회.

        ``/prompts`` 는 **E2E 전용**이다: auto-recall 은 프롬프트에 붙는 것이
        전부라, 그것을 보지 않으면 주입을 증명할 수 없다.
        """
        if self.path.rstrip("/").endswith("/prompts"):
            body = json.dumps(_SEEN).encode()
        elif self.path.rstrip("/").endswith("/keys"):
            body = json.dumps(_KEYS).encode()
        elif self.path.rstrip("/").endswith("/models"):
            body = json.dumps(_MODELS).encode()
        elif self.path.rstrip("/").endswith("/chats"):
            body = json.dumps(_CHATS).encode()
        elif self.path.rstrip("/").endswith("/decisions"):
            body = json.dumps(_DECISIONS).encode()
        elif self.path.rstrip("/").endswith("/tool-results"):
            body = json.dumps(_TOOL_RESULTS).encode()
        elif self.path.rstrip("/") == "/telegram":
            body = json.dumps(TELEGRAM.state()).encode()
        else:
            body = b'{"status":"healthy"}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """기본 stderr 로그를 끈다 — 테스트 출력을 어지럽힌다."""


def main() -> None:
    """Serve until stopped."""
    # 스레드 서버 — getUpdates 의 대기가 모델 · 임베딩 요청을 막지 않게
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()  # noqa: S104


if __name__ == "__main__":
    main()
