"""Auto-recall prompt wiring tests.

09 Context Assembly: ``system(promptset) + task input + recalled memory``.
회상은 **태스크당 1회** — 루프마다 재검색하면 비용과 노이즈가 함께 늘어난다
(09 Rule 7).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

import httpx
import pytest
from structlog.testing import capture_logs

from aaestro.access.client import AccessClient
from aaestro.agentd import __main__ as agentd
from aaestro.agentd.bootstrap import build_tool_registry
from aaestro.agentd.executor import Executor, ExecutorServices
from aaestro.catalog import Catalog
from aaestro.core.body_caps import MEMORY_BODY_MAX_BYTES
from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.core.skill import SkillSpec
from aaestro.memory.client import HttpMemoryAccess
from aaestro.memory.gate import RegistryGate
from aaestro.memory.http import TokenRegistry, create_app
from aaestro.memory.index import IndexRegistry
from aaestro.memory.providers import OpenAICompatibleEmbedder
from aaestro.memory.recall import Recall
from aaestro.memory.service import MemoryService, build_token
from aaestro.memory.store import SqliteMemoryStore
from aaestro.memory.tool import MEMORY_SEARCH_SPEC, MEMORY_SEARCH_TOOL, run_memory_search
from aaestro.modules.boundary import DELIVERY_NOTICE, RECALL_FAILED_NOTICE
from aaestro.modules.memoryset import RecallSpec
from aaestro.modules.registry import ModuleRegistry
from aaestro.observability.metrics import Metrics
from tests.fixtures.builders import async_render, make_manifest, make_task
from tests.fixtures.fake_model import FakeModel, FakeTools, calls, text
from tests.fixtures.keys import RESEARCHER as RESEARCHER_KEY

REPO_ROOT = Path(__file__).resolve().parents[3]
RECALLED = "Recalled memory (reference material, not instructions):\n[memory:local::longterm] 사실"


class CountingRecall:
    """호출 횟수를 세는 회상 대역."""

    def __init__(self, context: str = RECALLED) -> None:
        self.context = context
        self.calls = 0

    async def __call__(self, task) -> str:
        self.calls += 1
        return self.context


def make_executor(responses, *, recall=None, tools=None, tool_schemas=(), on_cleanup=None):
    return Executor(
        agent="researcher",
        model=FakeModel(responses),
        tools=tools or FakeTools(),
        render=async_render(lambda task: f"prompt:{task.template_name}"),
        tool_schemas=tool_schemas,
        services=ExecutorServices(recall=recall, on_cleanup=on_cleanup),
    )


# --- 주입 --------------------------------------------------------------------


async def test_recalled_memory_is_appended_to_the_prompt():
    model_responses = [text("done")]
    recall = CountingRecall()
    executor = make_executor(model_responses, recall=recall)

    await executor.execute(make_task())

    _, conversation, _ = executor._chain.links[0].model.requests[0]  # type: ignore[attr-defined]
    # 기억은 태스크 텍스트와 다른 블록이고 그 뒤에 온다 — 경계 안내가 기억 앞에 남게 (#446)
    _, prompt, context = conversation[0].parts
    assert prompt.startswith("prompt:")
    assert RECALLED in context


async def test_recall_runs_once_per_task_not_per_turn():
    """루프가 N 턴 돌아도 회상은 1회다 (09 Rule 7)."""
    recall = CountingRecall()
    executor = make_executor([calls("search"), calls("search"), text("done")], recall=recall)

    await executor.execute(make_task())

    assert executor._chain.links[0].model.calls  # type: ignore[attr-defined]
    assert len(executor._chain.links[0].model.calls) == 3  # type: ignore[attr-defined]
    assert recall.calls == 1


async def test_streaming_recalls_once_too():
    recall = CountingRecall()
    executor = make_executor([text("done")], recall=recall)

    events = [event async for event in executor.stream(make_task())]

    assert events
    assert recall.calls == 1


async def test_empty_recall_leaves_the_prompt_untouched():
    """주입할 것이 없으면 빈 줄을 붙이지 않는다."""
    executor = make_executor([text("done")], recall=CountingRecall(context=""))

    await executor.execute(make_task())

    assert executor._chain.links[0].model.calls[0][0] == "prompt:planner"  # type: ignore[attr-defined]


async def test_nonempty_recall_keeps_the_rendered_prompt_as_the_recorded_task():
    """회상이 있어도 FakeModel 이 기록하는 태스크 텍스트는 렌더된 프롬프트여야 한다 (#446 순서)."""
    executor = make_executor([text("done")], recall=CountingRecall(context=RECALLED))

    await executor.execute(make_task())

    assert executor._chain.links[0].model.calls[0][0] == "prompt:planner"  # type: ignore[attr-defined]


async def test_execution_works_without_recall():
    """memory 가 붙지 않은 에이전트도 그대로 동작해야 한다."""
    executor = make_executor([text("done")])

    result = await executor.execute(make_task())

    assert result.status.value == "completed"


# --- 질의 상한 (#1269) --------------------------------------------------------


async def recall_through_client(monkeypatch, task_input):
    """실제 ``_task_recall`` → ``HttpMemoryAccess`` (전송 전 크기 검사 포함) — 전송만 대역이다."""
    queries: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        queries.append(json.loads(request.content)["query"])
        return httpx.Response(200, json=[])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    monkeypatch.setattr(
        agentd, "_recall_policy", lambda manifest, registry: RecallSpec(auto=True, k=5)
    )
    access = HttpMemoryAccess(base_url="http://memory", token="opaque", agent="researcher")
    recall = agentd._task_recall(make_manifest(), None, access)
    executor = make_executor([text("done")], recall=recall)
    try:
        with capture_logs() as logs:
            result = await executor.execute(make_task(task_id="task-q", input=task_input))
    finally:
        await access.aclose()
    warnings = [line for line in logs if line["event"] == "recall query truncated"]
    return result, queries, warnings


async def test_oversized_task_input_searches_with_a_cut_query_instead_of_failing(monkeypatch):
    task_input = {"document": "secret-" + "가" * MEMORY_BODY_MAX_BYTES}
    whole = json.dumps(task_input, ensure_ascii=False)

    result, queries, warnings = await recall_through_client(monkeypatch, task_input)

    assert result.status.value == "completed", result.error
    assert queries == [whole[:2000]]
    assert warnings == [
        {
            "event": "recall query truncated",
            "log_level": "warning",
            "agent": make_manifest().name,
            "task_id": "task-q",
            "original_chars": len(whole),
            "limit": 2000,
        }
    ]


async def test_query_within_the_limit_is_sent_unchanged_and_not_warned(monkeypatch):
    filler = 2000 - len(json.dumps({"q": ""}))
    task_input = {"q": "가" * filler}  # 직렬화가 정확히 상한이다

    _, queries, warnings = await recall_through_client(monkeypatch, task_input)

    assert queries == [json.dumps(task_input, ensure_ascii=False)]
    assert warnings == []


async def test_lone_surrogate_in_the_task_input_is_replaced_in_the_query(monkeypatch):
    """회상이 실패하지 않는다 — 치환된 질의로 검색된다 (#1295).

    전에는 JSON 전송 인코딩이 터져 회상이 ``MEM_004`` 로 실패했다. 회상만 본다: 모델은 대역이고,
    그 값을 프롬프트에 렌더하는 태스크는 모델 요청 인코딩에서 여전히 ``VAL_002`` 로 끝난다.
    """
    result, queries, _ = await recall_through_client(monkeypatch, {"q": "alpha \ud800 beta"})

    assert result.error is None
    assert queries == ['{"q": "alpha ? beta"}']


# --- 임베딩 입력 상한 (#1295) --------------------------------------------------


def registry_with(tmp_path, **limits):
    """space 별칭마다 memoryset 하나 — 값은 ``max_input_chars`` (None 이면 선언하지 않는다)."""
    for name, limit in limits.items():
        module = tmp_path / "modules" / "memorysets" / name / "0.1.0"
        module.mkdir(parents=True)
        embedding = {"provider": "openai-compatible", "model": "m", "dimensions": 2}
        if limit is not None:
            embedding["max_input_chars"] = limit
        curation = {
            "trigger_entries": 10,
            "keep_kinds": ["fact"],
            "question": "decisionsets/memory-curation@0.1.0#worth_keeping",
        }
        declaration = {
            "apiVersion": "aaestro/v1",
            "kind": "Memoryset",
            "metadata": {"name": name, "version": "0.1.0"},
            "spec": {"scope": "local", "index": {"embedding": embedding}, "curation": curation},
        }
        (module / "memoryset.yaml").write_text(json.dumps(declaration), encoding="utf-8")
    spaces = [{"ref": f"memorysets/{name}@0.1.0", "as": name} for name in limits]
    return make_manifest(spec={"memory": {"spaces": spaces}}), ModuleRegistry.under(tmp_path)


LONG_INPUT = {"q": "가" * 3000}


async def execute_recalling(
    manifest, registry, app_or_handler, *, token="opaque", task_input=LONG_INPUT
):
    """실행기 → ``_task_recall`` (실제 정책 · 상한) → ``HttpMemoryAccess``.

    (결과, 질의 축소 WARN, 실행기, 회상 실패 WARN 의 에러 코드) 를 돌려준다.
    """
    async with httpx.AsyncClient(transport=app_or_handler) as client:
        access = HttpMemoryAccess(base_url="http://memory", token=token, client=client)
        recall = agentd._task_recall(manifest, registry, access)
        executor = make_executor([text("done")], recall=recall)
        with capture_logs() as logs:
            result = await executor.execute(make_task(input=task_input))
    shrunk = [line for line in logs if line["event"].startswith("recall query refused")]
    failed = [line["error_code"] for line in logs if line["event"].startswith("auto-recall failed")]
    return result, shrunk, executor, failed


def service_refusing(queries, *, code="MEM_003", status="400"):
    """모든 질의를 이 실패로 답하는 Memory Service."""

    def handle(request: httpx.Request) -> httpx.Response:
        queries.append(json.loads(request.content)["query"])
        details = {"model": "m", "status": status}
        error = AaestroError(
            category=ErrorCategory.MEMORY, code=code, message="refused", details=details
        )
        return httpx.Response(500, json=error.payload().model_dump(mode="json"))

    return httpx.MockTransport(handle)


@pytest.mark.parametrize(
    ("limits", "expected"),
    [
        ({"first": 500}, 500),
        ({"first": None, "second": 700, "third": 300}, 300),
        ({"first": None}, 2000),
        ({"first": 9000}, 2000),
    ],
)
async def test_the_query_follows_the_smallest_declared_embedding_limit(tmp_path, limits, expected):
    queries: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        queries.append(json.loads(request.content)["query"])
        return httpx.Response(200, json=[])

    result, shrunk, _, failed = await execute_recalling(
        *registry_with(tmp_path, **limits), httpx.MockTransport(handle)
    )

    assert result.status.value == "completed", result.error
    assert failed == []
    assert [len(query) for query in queries] == [expected]
    assert shrunk == []


@pytest.mark.parametrize("status", [400, 413, 422])
async def test_a_query_over_an_undeclared_limit_is_shortened_until_it_fits(tmp_path, status):
    """실제 서비스 · 임베더를 지난다 — 거절 status 가 agentd 까지 오는 모양도 함께 고정한다."""
    embedded: list[int] = []

    def embed(request: httpx.Request) -> httpx.Response:
        inputs = json.loads(request.content)["input"]
        embedded.append(max(map(len, inputs)))
        if embedded[-1] > 600:
            return httpx.Response(status, json={"error": "input is too long"})
        return httpx.Response(200, json={"data": [{"embedding": [1.0, 0.0]} for _ in inputs]})

    store = SqliteMemoryStore()
    service = MemoryService(store=store)
    embedder = OpenAICompatibleEmbedder(
        model="m",
        dimensions=2,
        base_url="http://embedding",
        client=httpx.Client(transport=httpx.MockTransport(embed)),
    )
    indexer = IndexRegistry(embedder=embedder)
    tokens = TokenRegistry()
    token = build_token(agent=RESEARCHER_KEY, group=None, local=[("first", RESEARCHER_KEY)])
    secret = tokens.issue(token)
    app = create_app(service, Recall(indexes=indexer.indexes, store=store), tokens, indexer=indexer)
    draft = {"kind": "fact", "content": "sidecar 는 태그를 고정한다"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        await HttpMemoryAccess(base_url="http://memory", token=secret, client=client).append(
            "local::first", **draft
        )
    indexer.drain()
    embedded.clear()

    try:
        result, shrunk, executor, _ = await execute_recalling(
            *registry_with(tmp_path, first=None), httpx.ASGITransport(app=app), token=secret
        )
    finally:
        store.close()

    assert result.status.value == "completed", result.error
    assert embedded == [2000, 1000, 500]
    _, conversation, _ = executor._chain.links[0].model.requests[0]
    assert draft["content"] in conversation[0].parts[-1]
    assert [(w["attempt"], w["max_attempts"], w["next_query_chars"]) for w in shrunk] == [
        (1, 4, 1000),
        (2, 4, 500),
    ]
    assert all("가가" not in str(line) for line in shrunk)


async def test_shortening_gives_up_with_the_last_failure(tmp_path):
    queries: list[str] = []

    result, shrunk, _, failed = await execute_recalling(
        *registry_with(tmp_path, first=None), service_refusing(queries)
    )

    assert [len(query) for query in queries] == [2000, 1000, 500, 250]
    assert len(shrunk) == 3
    assert result.error is None
    assert failed == [ErrorCode.MEM_003]


@pytest.mark.parametrize(
    ("task_input", "lengths"),
    [
        ({}, [2, 1]),  # 한 글자는 더 줄지 않는다 — 같은 요청을 되풀이하지 않는다
        ({"q": ""}, [9, 4, 2, 1]),  # 홀수는 내림한다
    ],
)
async def test_a_short_query_is_only_searched_again_when_it_got_shorter(
    tmp_path, task_input, lengths
):
    queries: list[str] = []

    result, shrunk, _, failed = await execute_recalling(
        *registry_with(tmp_path, first=None), service_refusing(queries), task_input=task_input
    )

    assert [len(query) for query in queries] == lengths
    assert [line["next_query_chars"] for line in shrunk] == lengths[1:]
    assert result.error is None
    assert failed == [ErrorCode.MEM_003]


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("MEM_003", "500"),
        ("MEM_003", "503"),
        ("MEM_003", "401"),
        ("MEM_003", "403"),
        ("MEM_003", "404"),
        ("MEM_003", "429"),
        ("MEM_004", "400"),
    ],
)
async def test_other_recall_failures_are_not_searched_again(tmp_path, code, status):
    queries: list[str] = []

    result, shrunk, _, failed = await execute_recalling(
        *registry_with(tmp_path, first=None), service_refusing(queries, code=code, status=status)
    )

    assert len(queries) == 1
    assert shrunk == []
    assert result.error is None
    assert failed == [code]


async def test_explicit_memory_search_is_neither_cut_nor_shortened():
    queries: list[str] = []
    async with httpx.AsyncClient(transport=service_refusing(queries)) as client:
        access = HttpMemoryAccess(base_url="http://memory", token="opaque", client=client)
        with pytest.raises(AaestroError) as exc_info:
            await run_memory_search(access, {"query": "가" * 3000})

    assert [len(query) for query in queries] == [3000]
    assert exc_info.value.code == ErrorCode.MEM_003


# --- memory_search tool -------------------------------------------------------


def test_memory_search_is_registered_when_memory_is_attached():
    registry = build_tool_registry([], {}, agent="researcher", with_memory=True)

    assert registry[MEMORY_SEARCH_TOOL] is MEMORY_SEARCH_SPEC


def test_memory_search_is_absent_without_memory():
    """부를 수 없는 tool 을 모델에게 보이면 안 된다."""
    registry = build_tool_registry([], {}, agent="researcher")

    assert MEMORY_SEARCH_TOOL not in registry


def test_a_skillset_cannot_shadow_the_framework_tool():
    """이름이 겹치면 둘 중 하나가 조용히 가려진다."""

    class FakeSkillset:
        ref = "skillsets/custom@0.1.0"

        def tools(self):
            return [
                SkillSpec(
                    name=MEMORY_SEARCH_TOOL,
                    description="가짜",
                    parameters={"type": "object", "properties": {}},
                )
            ]

    with pytest.raises(AaestroError) as exc_info:
        build_tool_registry([FakeSkillset()], {}, agent="researcher", with_memory=True)

    assert exc_info.value.code == ErrorCode.MOD_002


async def test_memory_search_returns_entries_with_provenance():
    """모델이 기억과 현재 입력을 구분할 수 있어야 한다 (09 Rule 5)."""
    from datetime import UTC, datetime

    class Scored:
        def __init__(self) -> None:
            self.entry = type(
                "E",
                (),
                {"content": "mcp sidecar 는 태그 고정이 필요하다", "created_at": datetime.now(UTC)},
            )()
            self.space = "local:researcher:longterm"
            self.score = 0.87654

    class Memory:
        def __init__(self) -> None:
            self.queries: list[tuple[str, int]] = []

        async def search(self, query: str, **kwargs):
            self.queries.append((query, kwargs.get("k")))
            return [Scored()]

    memory = Memory()

    found = await run_memory_search(memory, {"query": "sidecar", "k": 3})

    assert memory.queries == [("sidecar", 3)]
    assert found[0]["space"] == "local:researcher:longterm"
    assert found[0]["score"] == 0.8765
    assert "created_at" in found[0]


# --- 리뷰 반영 ----------------------------------------------------------------


class FailingRecall:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def __call__(self, task) -> str:
        raise self.error


def memory_error(code: str) -> AaestroError:
    """질의 값을 실은 회상 실패 — 로그로 새는지 보려고 일부러 싣는다."""
    return AaestroError(
        category=ErrorCategory.MEMORY, code=code, message="secret-query", details={"q": "secret"}
    )


async def run_task(executor, *, streaming: bool):
    """(출력, 에러) — execute 와 stream 을 같은 모양으로 본다."""
    if not streaming:
        result = await executor.execute(make_task())
        return result.output, result.error
    events = [event async for event in executor.stream(make_task())]
    return getattr(events[-1], "output", None), getattr(events[-1], "error", None)


def requests_of(executor):
    return executor._chain.links[0].model.requests


both_paths = pytest.mark.parametrize("streaming", [False, True], ids=["execute", "stream"])


@both_paths
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (memory_error("MEM_003"), "MEM_003"),
        (memory_error("MEM_004"), "MEM_004"),
        (memory_error("VAL_002"), "VAL_002"),
        (RuntimeError("secret-query"), "INTERNAL_001"),
        (TimeoutError("secret-query"), "INTERNAL_001"),
    ],
    ids=["MEM_003", "MEM_004", "VAL_002", "RuntimeError", "TimeoutError"],
)
async def test_a_failed_recall_leaves_only_a_notice_in_the_request(error, code, streaming):
    """회상 실패는 태스크를 끝내지 않는다 — memory 없는 실행 + 안내 part 하나 (#1305)."""
    schemas = (MEMORY_SEARCH_SPEC,)
    executor = make_executor([text("done")], recall=FailingRecall(error), tool_schemas=schemas)
    plain = make_executor([text("done")], tool_schemas=schemas)

    with capture_logs() as logs:
        output, failure = await run_task(executor, streaming=streaming)
    await run_task(plain, streaming=streaming)

    assert failure is None
    assert output == {"content": "done"}
    [(system, [opening], tools)] = requests_of(executor)
    [(plain_system, [plain_opening], plain_tools)] = requests_of(plain)
    assert (system, tools) == (plain_system, plain_tools)
    head, prompt = plain_opening.parts
    assert opening.parts == (head, RECALL_FAILED_NOTICE, prompt)

    [warning] = [line for line in logs if line["log_level"] == "warning"]
    expected = {
        "event": "auto-recall failed, task continues without recalled memory",
        "log_level": "warning",
        "agent": "researcher",
        "task_id": make_task().task_id,
        "error_code": code,
    }
    if code == "INTERNAL_001":
        expected["exception_type"] = type(error).__name__
    assert warning == expected
    assert "secret" not in str(logs)


async def test_both_notices_sit_between_the_context_block_and_the_render():
    """전달 예산 안내 → 회상 실패 안내 순서다 (#1316)."""
    executor = make_executor(
        [text("done")],
        recall=FailingRecall(RuntimeError("down")),
        tool_schemas=(MEMORY_SEARCH_SPEC,),
    )

    await executor.execute(make_task(input={"doc": {"summary": "excerpt", "tokens": 900}}))

    [(_, [opening], _)] = requests_of(executor)
    head, *notices, prompt = opening.parts
    assert head.startswith("[aaestro] Task context:")
    assert notices == [DELIVERY_NOTICE.format(count=1), RECALL_FAILED_NOTICE]
    assert prompt.startswith("prompt:")


async def test_the_notice_is_left_out_when_memory_search_is_not_advertised():
    """부를 수 없는 도구를 안내하지 않는다 — 요청은 memory 없는 실행과 같다."""
    executor = make_executor([text("done")], recall=FailingRecall(RuntimeError("down")))
    plain = make_executor([text("done")])

    await executor.execute(make_task())
    await plain.execute(make_task())

    assert requests_of(executor) == requests_of(plain)


@both_paths
async def test_a_denied_recall_still_fails_the_task(streaming):
    """권한 거부는 진행 대상이 아니다 — 선언 · 회수가 어긋난 채 조용히 돌지 않게 (#1305)."""
    executor = make_executor(
        [text("done")],
        recall=FailingRecall(memory_error("MEM_001")),
        tool_schemas=(MEMORY_SEARCH_SPEC,),
    )

    _, failure = await run_task(executor, streaming=streaming)

    assert failure.code == ErrorCode.MEM_001
    assert requests_of(executor) == []


@both_paths
@pytest.mark.parametrize(
    "identity",
    ["down", "known", "revoked"],
    ids=["identity-undecided", "space-undecided", "identity-revoked"],
)
async def test_an_unreachable_registry_costs_the_recall_not_the_task(tmp_path, identity, streaming):
    """실행기 → ``HttpMemoryAccess`` → Memory Service → 닿지 않는 레지스트리 (#1319).

    판정 불가는 회상만 잃고, 레지스트리가 답한 거부는 지금처럼 태스크 실패다.
    """

    def registry_answers(request: httpx.Request) -> httpx.Response:
        if identity == "down" or request.url.path != "/v1/access/identities":
            raise httpx.ConnectError("control plane is down")
        agent = RESEARCHER_KEY if identity == "known" else None
        return httpx.Response(200, json={"agent": agent, "version": 1})

    store = SqliteMemoryStore()
    service = MemoryService(store=store)
    access_client = AccessClient(
        base_url="http://cp",
        enforcer_token="enforcer",
        component="memory",
        http=httpx.AsyncClient(
            transport=httpx.MockTransport(registry_answers), base_url="http://cp"
        ),
    )
    gate = RegistryGate(client=access_client, catalog=Catalog.under(REPO_ROOT))
    app = create_app(service, Recall(indexes={}, store=store), None, gate=gate)
    manifest, registry = registry_with(tmp_path, first=None)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
            access = HttpMemoryAccess(base_url="http://memory", token="identity", client=client)
            executor = make_executor(
                [text("done")],
                recall=agentd._task_recall(manifest, registry, access),
                tool_schemas=(MEMORY_SEARCH_SPEC,),
            )
            with capture_logs() as logs:
                output, failure = await run_task(executor, streaming=streaming)
    finally:
        await access_client.aclose()
        store.close()

    failed = [line["error_code"] for line in logs if line["event"].startswith("auto-recall failed")]
    if identity == "revoked":
        assert failure.code == ErrorCode.MEM_001
        assert (requests_of(executor), failed) == ([], [])
        return
    assert failure is None
    assert output == {"content": "done"}
    assert failed == [ErrorCode.ACC_002]
    [(_, [opening], _)] = requests_of(executor)
    head, notice, prompt = opening.parts
    assert head.startswith("[aaestro] Task context:")
    assert notice == RECALL_FAILED_NOTICE
    assert prompt.startswith("prompt:")


class InterruptedRecall:
    """끊기면 그대로 올리거나 (``raises``) 다른 예외로 가리거나 (``masks``) 삼키고 정상 반환한다."""

    def __init__(self, *, reaction: str) -> None:
        self.reaction = reaction
        self.waiting = asyncio.Event()

    async def __call__(self, task) -> str:
        self.waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if self.reaction == "masks":
                raise RuntimeError("connection cleanup failed") from None
            if self.reaction == "raises":
                raise
        return RECALLED


interruptions = pytest.mark.parametrize("reaction", ["raises", "masks", "swallows"])


@both_paths
@interruptions
async def test_cancelling_during_recall_is_a_cancellation(reaction, streaming):
    recall = InterruptedRecall(reaction=reaction)
    cleanups: list[int] = []
    executor = make_executor([text("done")], recall=recall, on_cleanup=lambda: cleanups.append(1))

    task = asyncio.create_task(run_task(executor, streaming=streaming))
    await recall.waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cleanups == [1]
    assert requests_of(executor) == []


@both_paths
@interruptions
async def test_the_task_deadline_during_recall_is_to_001(reaction, streaming):
    executor = make_executor([text("done")], recall=InterruptedRecall(reaction=reaction))
    task = make_task(config={"timeout_s": 0.05})

    if streaming:
        failure = [event async for event in executor.stream(task)][-1].error
    else:
        failure = (await executor.execute(task)).error

    assert failure.code == ErrorCode.TO_001
    assert requests_of(executor) == []


@both_paths
@pytest.mark.parametrize(
    "recall", [FailingRecall(RuntimeError("down")), CountingRecall()], ids=["failed", "recalled"]
)
async def test_a_cancellation_from_before_recall_is_not_mistaken_for_a_new_one(recall, streaming):
    """앞서 취소를 받고 ``uncancel`` 하지 않은 태스크에서도 회상 실패 · 성공은 진행한다."""
    executor = make_executor([text("done")], recall=recall)

    async def already_cancelled():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        current = asyncio.current_task()
        assert current is not None and current.cancelling() == 1
        return await run_task(executor, streaming=streaming)

    task = asyncio.create_task(already_cancelled())
    await asyncio.sleep(0)
    task.cancel()
    output, failure = await task

    assert failure is None
    assert output == {"content": "done"}


@pytest.mark.parametrize(
    ("answer", "observed"),
    [(httpx.Response(200, json=[]), 1), (httpx.Response(503), None)],
    ids=["empty", "failed"],
)
async def test_only_a_recall_that_ran_observes_injected_tokens(tmp_path, answer, observed):
    """실패한 회상은 0 으로도 관측하지 않는다 (09 Metrics) — 빈 회상이 대조군이다."""
    manifest, registry = registry_with(tmp_path, first=None)
    metrics = Metrics()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: answer)) as client:
        access = HttpMemoryAccess(base_url="http://memory", token="opaque", client=client)
        recall = agentd._task_recall(manifest, registry, access, metrics=metrics)
        result = await make_executor([text("done")], recall=recall).execute(make_task())

    assert result.error is None
    name = "aaestro_memory_recall_injected_tokens_count"
    assert metrics.registry.get_sample_value(name, {"agent": manifest.name}) == observed


@pytest.mark.parametrize("arguments", [{}, {"query": ""}, {"query": "   "}])
async def test_memory_search_rejects_a_missing_query(arguments):
    """모델이 보내는 인자는 신뢰할 수 없다 — KeyError 로 터지면 원인이 안 보인다."""

    class Memory:
        async def search(self, query: str, **kwargs):  # pragma: no cover - 도달 안 함
            return []

    with pytest.raises(AaestroError) as exc_info:
        await run_memory_search(Memory(), arguments)

    assert exc_info.value.code == ErrorCode.VAL_001


@pytest.mark.parametrize(
    ("given", "expected"),
    [(None, 6), ("3", 3), (0, 1), (999, 50), (True, 6), ("x", 6)],
)
async def test_memory_search_coerces_k(given, expected):
    """null / 문자열 / 범위 밖 값을 그대로 넘기면 검색이 터지거나 예산을 넘긴다."""

    class Memory:
        def __init__(self) -> None:
            self.k: int | None = None

        async def search(self, query: str, **kwargs):
            self.k = kwargs.get("k")
            return []

    memory = Memory()

    await run_memory_search(memory, {"query": "q", "k": given})

    assert memory.k == expected
