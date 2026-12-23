"""Promptset rendering runs in a child process with memory and time limits (#715).

템플릿은 태스크 입력으로 임의 표현식을 평가한다 — 같은 프로세스에서 돌면 렌더 하나가 이벤트 루프를
멈추고 데몬의 메모리를 다 쓴다. 폭탄 템플릿은 실제 조립 경로 (``load_modules`` 의 바인딩) 로
태운다: 바인딩이 자식 프로세스를 거치지 않으면 이 테스트들이 실패해야 한다.
"""

from __future__ import annotations

import asyncio
import gc
import json
import multiprocessing
import os
import resource
import signal
import struct
import threading
import time
from dataclasses import dataclass
from multiprocessing import forkserver
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import yaml
from jinja2 import Environment
from structlog.testing import capture_logs

from aaestro.agentd import __main__ as agentd
from aaestro.agentd import render as render_module
from aaestro.agentd.executor import Executor
from aaestro.agentd.render import (
    RENDER_INPUT_MAX_BYTES,
    RENDER_MEMORY_HEADROOM,
    RenderSandbox,
    warn_if_headroom_exceeds_memory,
)
from aaestro.core.agent import TaskStatus
from aaestro.core.errors import AaestroError
from aaestro.modules.boundary import MAX_EXPRESSION_DEPTH, MAX_TEMPLATE_TOKENS
from aaestro.modules.promptset import PromptsetLoader
from aaestro.modules.registry import ModuleRegistry
from aaestro.modules.render_child import ready
from tests.fixtures.builders import make_manifest, make_task
from tests.fixtures.fake_model import FakeModel, text
from tests.fixtures.render_hooks import header_only, reply_then_linger
from tests.fixtures.waiting import until

if TYPE_CHECKING:
    from multiprocessing.connection import Connection

PROMPTSET = "promptsets/test@0.1.0"
TEMPLATES = {
    "system": ("You plan.\n", {}),
    "late": ("fine\n", {}),  # 테스트가 로드 뒤에 본문을 바꾼다 (#732)
    "default": ("hello {{ q }}\n", {"q": {"type": "string"}}),
    "center": (
        "{{ q | center(width) | length }}\n",
        {"q": {"type": "string"}, "width": {"type": "integer"}},
    ),
    # 출력 없는 중첩 반복 — 렌더 상한에 닿지 않고 CPU 만 쓴다. 같은 프로세스에서는 1초 남짓.
    # n 은 필수라 입력 없는 다시 렌더가 0값 (n=0) 으로 성공한다 — 처음의 VAL_002 가 남는 경로 (#756)
    "loop": (
        "{% for i in range(n) %}{% for j in range(n) %}{% endfor %}{% endfor %}done\n",
        {"n": {"type": "integer", "required": True}},
    ),
    # 반복문의 정적 글이 렌더 상한을 넘긴다 — 값은 그 전에 잘린다
    "spill": (
        "{{ q }}{% for i in range(n) %}xxxxxxxxxx{% endfor %}\n",
        {"q": {"type": "string"}, "n": {"type": "integer"}},
    ),
    # 입력과 무관하게 상한에 닿는 본문 — 0값으로 다시 렌더해도 같다 (#756)
    "body-cpu": (
        "{{ q }}{% for i in range(100000) %}{% for j in range(100000) %}{% endfor %}{% endfor %}",
        {"q": {"type": "string"}},
    ),
    "body-memory": ("{{ q }}{{ 'a' | center(300000000) | length }}", {"q": {"type": "string"}}),
    "body-output": (
        "{{ q }}{% for i in range(100000) %}xxxxxxxxxx{% endfor %}",
        {"q": {"type": "string"}},
    ),
    "body-operation": ("{{ q }}{{ 'a' * 1000000000 }}", {"q": {"type": "string"}}),
    # 선언 default 나 빠진 선택 변수 (None) 가 고르는 폭탄 — 입력이 없어도 닿는다
    "default-bomb": (
        "{% for i in range(n) %}{% for j in range(n) %}{% endfor %}{% endfor %}",
        {"n": {"type": "integer", "default": 100_000}},
    ),
    "none-bomb": (
        "{% if q is none %}{% for i in range(100000) %}{% for j in range(100000) %}"
        "{% endfor %}{% endfor %}{% endif %}",
        {"q": {"type": "string"}},
    ),
    # 입력 없는 렌더에서만 잘림 WARN 이 난다 (default 가 변수 상한을 넘는다) — 버려져야 한다
    "warn-bomb": (
        "{{ pad }}{% for i in range(100000) %}xxxxxxxxxx{% endfor %}",
        {"pad": {"type": "string", "default": "x" * 70_000}},
    ),
    # 값 출력이 예산을 넘겨 생략된다 — 자리 표시가 출처 변수 이름을 싣는다 (#780)
    "omit": ("{{ q }}" * 5, {"q": {"type": "string"}}),
    # 입력 탓 메모리 폭탄이지만 0값 렌더는 0 나누기로 끝난다 — 판정 불가라 VAL_002 그대로
    "zero-divides": (
        "{{ (q | center(width) | length) // width }}",
        {"q": {"type": "string"}, "width": {"type": "integer"}},
    ),
}


def _fill(unit: str, prefix: str = "") -> str:
    """``unit`` 을 토큰 상한까지 채운 본문 — 상한이 어떤 촘촘한 구문도 자식 안에 가두는지 본다."""
    count = sum(1 for _ in Environment().lex(unit))  # noqa: S701
    used = sum(1 for _ in Environment().lex(prefix))  # noqa: S701
    return prefix + unit * ((MAX_TEMPLATE_TOKENS - used) // count)


DENSE = {
    "dense-output": _fill("{{x}}"),
    "dense-macro": _fill("{%macro m(a)%}{%endmacro%}"),
    "dense-set": _fill("{%set a=x%}"),
    "dense-filter": _fill("{{x|e}}"),
    "dense-call": _fill("{{m(x)}}", prefix="{%macro m(a)%}{%endmacro%}"),
    # 깊이 상한까지의 필터 체인 — 이름 한 단 + 필터 15단. codegen 이 가장 비싼 체인이다 (#737)
    "dense-depth": _fill("{{x" + "|e" * (MAX_EXPRESSION_DEPTH - 1) + "}}"),
}
TEMPLATES.update({name: (body, {"x": {"type": "string"}}) for name, body in DENSE.items()})
MEMORY_BOMB = {"q": "a", "width": 300_000_000}
TIME_BOMB = {"n": 100_000}
FAST_TIMEOUT_S = 0.2
# CPU 소진이 부하에서도 벽시계보다 먼저 닿게 — 0.3초 CPU 를 10초 안에 받으면 된다 (#756, #758)
CPU_BOUND = {"timeout_s": 10.0, "cpu_s": 0.3}
HEADER_TIMEOUT_S = 1.0  # 자식이 머리를 쓸 시간은 넉넉히, 멈춘 3초보다는 짧게
# 마감을 시험하지 않는 테스트의 벽시계 — 부하에서 직렬화 · 자식 기동 (hook 이 든 테스트 모듈 import)
# 이 기본 2초를 넘어 kind: time 으로 경주하지 않게 (#758). 통과하는 렌더는 이만큼 기다리지 않는다
UNTIMED_S = 60.0


@pytest.fixture
def registry(tmp_path: Path) -> ModuleRegistry:
    root = tmp_path / "modules" / "promptsets" / "test" / "0.1.0"
    (root / "templates").mkdir(parents=True)
    declared = {}
    for name, (body, variables) in TEMPLATES.items():
        (root / "templates" / f"{name}.j2").write_text(body, encoding="utf-8")
        declared[name] = {"file": f"templates/{name}.j2"}
        if variables:
            declared[name]["variables"] = variables
    document = {
        "apiVersion": "aaestro/v1",
        "kind": "Promptset",
        "metadata": {"name": "test", "version": "0.1.0"},
        "spec": {"templates": declared},
    }
    (root / "promptset.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    return ModuleRegistry.under(tmp_path)


async def standard_executor(registry: ModuleRegistry, sandbox: RenderSandbox) -> Executor:
    """실제 조립 경로의 바인딩으로 실행기를 만든다 — 렌더 배선은 ``load_modules`` 의 것이다."""
    binding = await agentd.load_modules(
        make_manifest(), registry, memory=None, peers=None, sandbox=sandbox
    )
    executor = Executor(
        agent="test-agent",
        model=FakeModel([text("done")]),
        tools=binding.tools,
        render=binding.render,
        system=binding.system,
    )
    executor.rebind(binding)
    return executor


def promptset(registry: ModuleRegistry):
    return PromptsetLoader(registry).load(PROMPTSET)


# --- 실제 실행기 경로: 폭탄은 태스크 실패로 끝난다 ----------------------------------------


async def test_a_memory_bomb_template_fails_the_task_with_val_002_memory(registry):
    executor = await standard_executor(registry, RenderSandbox(timeout_s=UNTIMED_S))

    result = await executor.execute(make_task(node_id="center", input=MEMORY_BOMB))

    assert result.status == TaskStatus.FAILED
    assert result.error is not None
    assert (result.error.code, result.error.details["kind"]) == ("VAL_002", "memory")
    assert result.error.retryable is False


LATE_BODIES = {
    # 로드 (`vet_names=False`) 는 파싱까지 — 렌더 시점 `_check_source` 가 RecursionError 를 만난다
    "nesting": "{{ " + "(" * 80 + "1" + ")" * 80 + " }}",
    # 파이썬 컴파일러 한도 (정적 중첩 블록 20)
    "static-blocks": "{% for i in range(1) %}" * 21 + "{% endfor %}" * 21,
    # 자식의 마감 · 메모리 상한에 걸리던 본문 — 복잡도 상한이 컴파일 전에 막는다 (#737).
    # 산술 체인 (옛 long-sum) 은 이제 깊이에서 막힌다. 컴파일 RecursionError 분기는
    # tests/unit/modules/test_promptset_boundary.py 가 compile 을 대신해 시험한다
    "long-sum": "{{ " + "+".join(["1"] * 2040) + " }}",
    "too-many-tokens": "{{ x }}" * 1000,
    "attr-chain": ("{{x" + ".a" * 100 + "}}") * 20,
    "filter-chain": ("{{x" + "|e" * 200 + "}}") * 10,
    "newlines": "\n" * 10_000_000,
    "comment-newlines": "{#" + "\n" * 3_000_000 + "#}",
}


@pytest.mark.parametrize("body", LATE_BODIES.values(), ids=LATE_BODIES)
async def test_a_template_rewritten_after_load_is_mod_004_not_internal(registry, tmp_path, body):
    """본문은 렌더할 때마다 읽는다 — 로드를 통과한 뒤 깨진 본문이 자식을 crash 시키지 않는다."""
    executor = await standard_executor(registry, RenderSandbox(timeout_s=UNTIMED_S))
    root = tmp_path / "modules" / "promptsets" / "test" / "0.1.0" / "templates"
    (root / "late.j2").write_text(body, encoding="utf-8")

    result = await executor.execute(make_task(node_id="late", input={}))

    assert result.status == TaskStatus.FAILED
    assert result.error is not None
    assert result.error.code == "MOD_004"
    assert result.error.retryable is False  # 본문 탓이다 — 다시 보내도 같다


@pytest.mark.parametrize("name", DENSE)
async def test_render_dense_body_at_the_token_limit_fits_half_the_headroom(registry, name):
    """토큰 상한의 보정 — 상한까지 채운 본문이 여유분의 절반으로 컴파일 · 렌더된다 (#737)."""
    sandbox = RenderSandbox(timeout_s=UNTIMED_S, memory_headroom=RENDER_MEMORY_HEADROOM // 2)

    await sandbox.render(promptset(registry), name, {"x": ""}, agent="test-agent")


async def test_a_time_bomb_fails_the_task_while_the_daemon_keeps_answering(registry):
    """렌더 동안 이벤트 루프가 돌아야 health 가 답한다 — 같은 프로세스 렌더는 루프를 멈춘다."""
    executor = await standard_executor(registry, RenderSandbox(**CPU_BOUND))
    app = agentd.build_app(make_manifest(), executor, token="agent-token")
    ticks = 0

    async def heartbeat() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    beat = asyncio.create_task(heartbeat())
    running = asyncio.create_task(executor.execute(make_task(node_id="loop", input=TIME_BOMB)))
    try:
        await asyncio.sleep(0.05)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://agent.test"
        ) as client:
            health = await client.get("/v1/health")
        assert health.status_code == 200
        assert not running.done(), "the render blocked the event loop until it finished"
        result = await running
    finally:
        beat.cancel()

    assert result.error is not None
    # 입력 탓이다 — 입력 없는 다시 렌더 (n=0) 는 성공하므로 처음의 VAL_002 가 남는다
    assert result.error.code == "VAL_002"
    assert result.error.details["kind"] == "cpu"
    assert result.error.details["limit_s"] == CPU_BOUND["cpu_s"]
    # CPU 를 다 쓴 렌더는 결정적이다 — 다시 보내도 같다 (#756)
    assert result.error.retryable is False
    assert ticks >= 10


async def test_a_starved_render_is_a_retryable_wall_clock_time_out(registry):
    """CPU 를 받지 못해 벽시계를 넘은 렌더는 일시 장애다 — 본문 판정 근거도 아니다 (#756)."""
    sandbox = RenderSandbox(timeout_s=FAST_TIMEOUT_S, child_hook=starve)

    with pytest.raises(AaestroError) as exc_info:
        await sandbox.render(promptset(registry), "default", {"q": "x"}, agent="a")

    error = exc_info.value
    assert (error.code, error.details["kind"], error.retryable) == ("VAL_002", "time", True)
    assert error.details["limit_s"] == FAST_TIMEOUT_S


@pytest.mark.parametrize(
    ("template", "kind", "variables"),
    [
        ("body-cpu", "cpu", {"q": "x"}),
        ("body-memory", "memory", {"q": "x"}),
        ("body-output", "output", {"q": "x"}),
        ("body-operation", "operation", {"q": "x"}),
        ("default-bomb", "cpu", {}),
        ("none-bomb", "cpu", {}),
    ],
)
async def test_a_body_that_reaches_a_limit_without_input_is_mod_004(
    registry, template, kind, variables
):
    """0값 입력으로도 상한에 닿으면 본문 탓이다 — 입력을 바꿔 다시 보내도 같다 (#756)."""
    executor = await standard_executor(registry, RenderSandbox(**CPU_BOUND))

    result = await executor.execute(make_task(node_id=template, input=variables))

    assert result.error is not None
    assert (result.error.code, result.error.details["kind"]) == ("MOD_004", kind)
    assert result.error.retryable is False


async def test_the_input_free_render_drops_its_warnings(registry):
    """다시 렌더는 실제 입력의 렌더가 아니다 — 그 WARN 이 태스크의 로그에 섞이지 않는다."""
    with capture_logs() as logs, pytest.raises(AaestroError) as exc_info:
        await RenderSandbox(**CPU_BOUND).render(
            promptset(registry), "warn-bomb", {"pad": "y"}, agent="a"
        )

    assert (exc_info.value.code, exc_info.value.details["kind"]) == ("MOD_004", "output")
    assert [log for log in logs if log["event"] == "template variable truncated"] == []


async def test_a_zero_value_render_that_fails_otherwise_keeps_val_002(registry):
    with pytest.raises(AaestroError) as exc_info:
        await RenderSandbox(**CPU_BOUND).render(
            promptset(registry), "zero-divides", MEMORY_BOMB, agent="a"
        )

    assert (exc_info.value.code, exc_info.value.details["kind"]) == ("VAL_002", "memory")


async def test_a_system_template_that_reaches_a_limit_is_mod_003(registry, tmp_path):
    """system 은 입력이 없다 — 다시 렌더하지 않고 기동 검사의 MOD_003 (#756)."""
    root = tmp_path / "modules" / "promptsets" / "test" / "0.1.0" / "templates"
    (root / "system.j2").write_text("{{ 'a' | center(300000000) | length }}", encoding="utf-8")

    with pytest.raises(AaestroError) as exc_info:
        await agentd.load_modules(
            make_manifest(), registry, memory=None, peers=None, sandbox=RenderSandbox(**CPU_BOUND)
        )

    error = exc_info.value
    assert (error.code, error.details["kind"], error.retryable) == ("MOD_003", "memory", False)


async def test_the_system_template_is_rendered_in_the_child_process(registry):
    with pytest.raises(AaestroError) as exc_info:
        await agentd.load_modules(
            make_manifest(),
            registry,
            memory=None,
            peers=None,
            sandbox=RenderSandbox(timeout_s=UNTIMED_S, child_hook=die),
        )

    assert exc_info.value.code == "INTERNAL_001"


# --- 샌드박스: 실패의 모양 ----------------------------------------------------------------


def die(conn: Connection) -> None:
    os._exit(3)


def oversized_reply(conn: Connection) -> None:
    conn.send_bytes(b"x" * (8 << 20))
    os._exit(0)


def stall(conn: Connection) -> None:
    time.sleep(60)


def never_read(conn: Connection) -> None:
    """입력을 읽지 않고 버티다 스스로 끝난다 — 그 전에 죽었다면 부모가 끊은 것이다."""
    time.sleep(60)
    os._exit(5)


def record_exits(monkeypatch: pytest.MonkeyPatch) -> list[int | None]:
    """거둔 자식의 종료 코드를 모은다 — 시간 대신 누가 끝냈는지로 단언한다 (#758)."""
    exits: list[int | None] = []
    reap = render_module._reap

    async def recording(process: Any, *, grace_s: float) -> None:
        await reap(process, grace_s=grace_s)
        exits.append(process.exitcode)  # close 뒤에는 읽을 수 없다

    monkeypatch.setattr(render_module, "_reap", recording)
    return exits


def starve(conn: Connection) -> None:
    """CPU 를 받지 못하는 자식 — 멈춘 채 벽시계만 흐른다."""
    os.kill(os.getpid(), signal.SIGSTOP)


SECRET = "secret-value-from-task-input"


@dataclass(frozen=True)
class RaiseWithValue:
    """stderr 를 파일로 돌린 뒤 값이 든 예외를 던진다 — 자식 stderr 는 forkserver 의 것이다."""

    stderr_path: str

    def __call__(self, conn: Connection) -> None:
        fd = os.open(self.stderr_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.dup2(fd, 2)
        raise ValueError(SECRET)


async def test_a_child_that_dies_without_a_reply_is_internal_001(registry):
    with pytest.raises(AaestroError) as exc_info:
        await RenderSandbox(timeout_s=UNTIMED_S, child_hook=die).render(
            promptset(registry), "default", {"q": "x"}, agent="a", task_id="t"
        )

    error = exc_info.value
    assert (error.code, error.retryable, error.details["exitcode"]) == ("INTERNAL_001", False, 3)
    assert (error.agent, error.task_id) == ("a", "t")


async def test_a_reply_beyond_the_size_limit_is_internal_001(registry):
    loaded = promptset(registry).model_copy(update={"render_limit": 1000})

    with pytest.raises(AaestroError) as exc_info:
        await RenderSandbox(timeout_s=UNTIMED_S, child_hook=oversized_reply).render(
            loaded, "default", {"q": "x"}, agent="a"
        )

    assert exc_info.value.code == "INTERNAL_001"


async def test_an_unexpected_child_error_is_internal_001_with_its_type_only(registry, tmp_path):
    """multiprocessing 이 traceback 을 찍으면 예외 문자열의 입력 값이 컨테이너 로그로 샌다."""
    stderr = tmp_path / "child-stderr"

    with pytest.raises(AaestroError) as exc_info:
        await RenderSandbox(timeout_s=UNTIMED_S, child_hook=RaiseWithValue(str(stderr))).render(
            promptset(registry), "default", {"q": "x"}, agent="a", task_id="t"
        )

    assert stderr.read_text(encoding="utf-8") == ""
    error = exc_info.value
    assert (error.code, error.details.get("cause"), error.retryable) == (
        "INTERNAL_001",
        "ValueError",
        False,
    )
    assert SECRET not in str(error.payload())


async def test_render_warnings_survive_a_failed_render(registry):
    """잘림 WARN 뒤의 실패에서 WARN 이 버려지면 왜 실패했는지의 단서가 사라진다."""
    loaded = promptset(registry).model_copy(update={"render_limit": 2000})

    with capture_logs() as logs, pytest.raises(AaestroError) as exc_info:
        await RenderSandbox(timeout_s=UNTIMED_S).render(
            loaded, "spill", {"q": "y" * 5000, "n": 1000}, agent="a", task_id="t-2"
        )

    assert (exc_info.value.code, exc_info.value.details["kind"]) == ("VAL_002", "output")
    [warning] = [log for log in logs if log["event"] == "template variable truncated"]
    assert (warning["agent"], warning["task_id"], warning["variable"]) == ("a", "t-2", "q")


async def test_an_error_raised_in_the_render_comes_back_unchanged(registry):
    loaded = promptset(registry)
    with pytest.raises(AaestroError) as expected:
        loaded.render("missing")

    with pytest.raises(AaestroError) as exc_info:
        await RenderSandbox(timeout_s=UNTIMED_S).render(loaded, "missing", {}, agent="a")

    assert exc_info.value.payload() == expected.value.payload()
    assert exc_info.value.code == "MOD_004"


async def test_canceling_a_render_removes_the_child(registry):
    before = {child.pid for child in multiprocessing.active_children()}
    rendering = asyncio.create_task(
        RenderSandbox(timeout_s=30, child_hook=stall).render(
            promptset(registry), "default", {"q": "x"}, agent="a"
        )
    )
    await until(lambda: started(before) is not None)
    child = started(before)

    rendering.cancel()
    with pytest.raises(asyncio.CancelledError):
        await rendering

    assert not proc_exists(child)


def started(before: set[int | None]) -> int | None:
    pids = {child.pid for child in multiprocessing.active_children()} - before
    return next(iter(pids), None)


def proc_exists(pid: int | None) -> bool:
    return Path(f"/proc/{pid}").exists()


async def test_render_warnings_reach_the_parent_log_with_the_task(registry):
    with capture_logs() as logs:
        text_ = await RenderSandbox(timeout_s=UNTIMED_S).render(
            promptset(registry), "default", {"q": "y" * 400_000}, agent="a", task_id="t-1"
        )

    [warning] = [log for log in logs if log["event"] == "template variable truncated"]
    assert (warning["agent"], warning["task_id"], warning["variable"]) == ("a", "t-1", "q")
    assert warning["log_level"] == "warning"
    assert "hello" in text_


async def test_a_render_returns_the_same_text_as_in_process(registry):
    loaded = promptset(registry)

    rendered = await RenderSandbox(timeout_s=UNTIMED_S).render(
        loaded, "default", {"q": "x"}, agent="a"
    )

    assert rendered == loaded.render("default", q="x")


async def test_an_omitted_value_names_its_variable_in_the_child_render(registry):
    rendered = await RenderSandbox(timeout_s=UNTIMED_S).render(
        promptset(registry), "omit", {"q": "Q" * 60_000}, agent="a"
    )

    assert rendered.endswith(">>(omitted: q)(omitted: q)")


# --- 태스크 입력의 전송: 상한 안에서, 마감 안에서, 루프 밖에서 (#726 리뷰) --------------------

MARKER = "input-marker-"


def probe_before_input(conn: Connection) -> None:
    """입력을 받기 전의 자식 — 주소 공간 상한이 걸렸는지, 입력이 벌써 메모리에 있는지 답한다."""
    soft, _hard = resource.getrlimit(resource.RLIMIT_AS)
    present = any(
        isinstance(obj, list) and obj and isinstance(obj[0], str) and obj[0].startswith(MARKER)
        for obj in gc.get_objects()
    )
    seen = {"limited": soft != resource.RLIM_INFINITY, "input_present": present}
    conn.send_bytes(json.dumps({"text": json.dumps(seen), "logs": []}).encode())
    os._exit(0)


async def test_the_child_limits_its_memory_before_it_receives_the_input(registry):
    """입력이 Process 인자면 진입 전에 풀려 상한 밖에서 입력 크기만큼 메모리를 쓴다."""
    seen = await RenderSandbox(timeout_s=UNTIMED_S, child_hook=probe_before_input).render(
        promptset(registry), "default", {"q": [MARKER + "x"] * 10}, agent="a"
    )

    assert json.loads(seen) == {"limited": True, "input_present": False}


async def test_a_large_input_under_the_limit_renders_while_the_loop_keeps_running(registry):
    ticks = 0

    async def heartbeat() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.002)
            ticks += 1

    beat = asyncio.create_task(heartbeat())
    try:
        rendered = await RenderSandbox(timeout_s=UNTIMED_S).render(
            promptset(registry), "default", {"q": "y" * (RENDER_INPUT_MAX_BYTES - 1024)}, agent="a"
        )
    finally:
        beat.cancel()

    assert "hello" in rendered
    # 직렬화 · 전송 · 렌더 동안 루프가 돌았다 — 회차 비율은 부하에 따라 흔들리므로 하한만 본다
    assert ticks >= 5


@pytest.mark.parametrize(
    "variables",
    [
        {"q": "x" * (RENDER_INPUT_MAX_BYTES + 1)},  # 하한만 세어도 넘는다 — 직렬화 전에 멈춘다
        {"q": list(range(1_000_000))},  # 하한은 안 넘고 직렬화한 크기가 넘는다
    ],
    ids=["estimate", "serialized"],
)
async def test_an_input_over_the_transfer_limit_is_refused_without_a_child(
    registry, monkeypatch, variables
):
    sandbox = RenderSandbox(timeout_s=UNTIMED_S)  # 시험 대상은 상한 판정이다 — 마감이 아니다

    def no_child(*args: object, **kwargs: object) -> None:
        raise AssertionError("a child was started for an input over the limit")

    monkeypatch.setattr(sandbox._context, "Process", no_child)

    with pytest.raises(AaestroError) as exc_info:
        await sandbox.render(promptset(registry), "default", variables, agent="a")

    error = exc_info.value
    assert (error.code, error.details["kind"]) == ("VAL_002", "input")
    assert error.details["size_bytes"] > error.details["limit_bytes"] == RENDER_INPUT_MAX_BYTES
    assert "xxxx" not in str(error.payload())


async def test_sending_the_input_counts_against_the_render_deadline(registry, monkeypatch):
    """자식이 입력을 읽지 않으면 전송이 막힌다 — 그 시간도 렌더 마감 안이다.

    파이프 버퍼를 넘는 입력의 전송은 자식이 스스로 끝날 (종료 코드 5) 때까지 막힌다. 마감이 전송을
    끊으면 자식은 그 전에 죽는다 — 경과 시간을 재지 않으므로 부하와 경주하지 않는다 (#758).
    렌더의 마감은 전송이 시작될 때 흐르게 잡아 둔다 — 직렬화 · 기동이 마감을 다 쓰면 자식을 거두지
    않은 채 ``kind: time`` 이 나 전송을 시험하지 못한다.
    """
    sandbox = RenderSandbox(child_hook=never_read)
    exits = record_exits(monkeypatch)
    real_timeout, send = asyncio.timeout, render_module._send
    held: list[asyncio.Timeout] = []

    def hold(delay: float | None) -> asyncio.Timeout:
        if held:
            return real_timeout(delay)  # 렌더의 마감 하나만 잡는다 — _reap 의 유예는 그대로
        held.append(real_timeout(None))
        return held[0]

    async def sending(sender: Any, payload: bytearray) -> None:
        held[0].reschedule(asyncio.get_running_loop().time() + FAST_TIMEOUT_S)
        await send(sender, payload)

    monkeypatch.setattr(render_module.asyncio, "timeout", hold)
    monkeypatch.setattr(render_module, "_send", sending)

    with pytest.raises(AaestroError) as exc_info:
        await sandbox.render(promptset(registry), "default", {"q": "z" * (1 << 20)}, agent="a")

    assert (exc_info.value.code, exc_info.value.details["kind"]) == ("VAL_002", "time")
    assert exits == [-signal.SIGKILL]


async def test_the_input_is_serialized_off_the_event_loop_thread(registry, monkeypatch):
    seen: list[threading.Thread] = []
    encode = render_module._encode_input

    def recording(variables):
        seen.append(threading.current_thread())
        return encode(variables)

    monkeypatch.setattr(render_module, "_encode_input", recording)

    await RenderSandbox(timeout_s=UNTIMED_S).render(
        promptset(registry), "default", {"q": "x"}, agent="a"
    )

    assert seen
    assert seen[0] is not threading.main_thread()


def test_serializing_an_oversized_input_stops_near_the_limit():
    """끝까지 직렬화하면 상한 초과 입력도 입력 크기 (여기서 약 25 MB) 만큼 만든다."""
    huge = {"q": [10**40 + i for i in range(1_300_000)]}

    written = render_module._encode_input(huge)

    assert isinstance(written, int)
    # 상한을 넘은 쓰기에서 멈춘다 — protocol 4+ 의 프레임 (약 64 KB) 하나 남짓까지만
    assert RENDER_INPUT_MAX_BYTES < written <= RENDER_INPUT_MAX_BYTES + (1 << 17)


# --- forkserver 는 첫 렌더의 마감 밖에서 뜬다 --------------------------------------------


async def test_a_render_after_warm_reuses_the_running_fork_server(registry):
    sandbox = RenderSandbox(timeout_s=UNTIMED_S)
    await sandbox.warm()
    server = forkserver._forkserver._forkserver_pid

    await sandbox.render(promptset(registry), "default", {"q": "x"}, agent="a")

    assert server is not None
    assert forkserver._forkserver._forkserver_pid == server


async def test_warm_completes_a_round_trip_through_a_child(monkeypatch):
    """서버만 띄우면 preload 가 끝나기 전에 돌아와 첫 렌더의 start 가 마감 안에서 기다린다."""
    sandbox = RenderSandbox()
    spawned: list[Any] = []
    real = sandbox._context.Process

    def recording(*args: Any, **kwargs: Any) -> Any:
        spawned.append(kwargs.get("target"))  # start() 가 부모 쪽 _target 을 지운다
        return real(*args, **kwargs)

    monkeypatch.setattr(sandbox._context, "Process", recording)

    await sandbox.warm()

    assert spawned == [ready]
    assert multiprocessing.active_children() == []


class RecordingSandbox(RenderSandbox):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    async def warm(self) -> None:
        self.calls.append("warm")
        await super().warm()

    async def render(self, *args: Any, **kwargs: Any) -> str:
        self.calls.append("render")
        return await super().render(*args, **kwargs)


async def test_agentd_warms_the_fork_server_before_the_system_render(registry):
    sandbox = RecordingSandbox()

    await agentd.load_modules(make_manifest(), registry, memory=None, peers=None, sandbox=sandbox)

    assert sandbox.calls[:2] == ["warm", "render"]


# --- 루프를 막지 않는다: 응답 읽기 · 자식 거두기 ------------------------------------------


async def max_loop_gap(work: Any) -> tuple[Any, float]:
    """``work`` 를 기다리는 동안 이벤트 루프 회차 사이의 가장 긴 틈 (초)."""
    stamps: list[float] = []

    async def heartbeat() -> None:
        while True:
            stamps.append(time.perf_counter())
            await asyncio.sleep(0.005)

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0)  # 첫 회차를 먼저 남긴다 — work 의 첫 단계에서 막혀도 틈으로 잡힌다
    try:
        result = await work
    finally:
        stamps.append(time.perf_counter())  # 끝에서 막힌 시간도 잡는다
        beat.cancel()
    gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:], strict=False)]
    return result, max(gaps, default=0.0)


async def test_a_child_that_lingers_after_its_reply_is_killed_after_the_grace(
    registry, monkeypatch
):
    sandbox = RenderSandbox(timeout_s=UNTIMED_S, child_hook=reply_then_linger)
    exits = record_exits(monkeypatch)

    rendered = await sandbox.render(promptset(registry), "default", {"q": "x"}, agent="a")

    assert rendered == "lingered"
    # 유예 (0.5초) 뒤 죽였다 — 3초를 다 기다렸다면 스스로 끝나 0 이다. 시간을 재지 않는다 (#758)
    assert exits == [-signal.SIGKILL]
    assert multiprocessing.active_children() == []


async def test_a_reply_that_stops_after_its_header_ends_at_the_deadline(registry):
    """읽기 가능은 첫 바이트뿐이다 — 본문을 막혀 읽으면 마감도 health 도 돌지 않는다."""
    sandbox = RenderSandbox(timeout_s=HEADER_TIMEOUT_S, child_hook=header_only)

    with pytest.raises(AaestroError) as exc_info:
        await sandbox.render(promptset(registry), "default", {"q": "x"}, agent="a")

    assert (exc_info.value.code, exc_info.value.details["kind"]) == ("VAL_002", "time")


async def test_reading_a_reply_frame_does_not_block_the_loop():
    """읽기 가능은 첫 바이트뿐이다 — 머리 뒤에서 멈춘 쓰기를 막혀 기다리면 마감 · 루프가 선다."""
    reader, writer = multiprocessing.Pipe(duplex=False)
    os.write(writer.fileno(), struct.pack("!i", 100))
    closer = threading.Timer(1.0, writer.close)  # 막혀 읽는다면 여기서야 풀린다 (EOF)
    closer.start()

    async def receive() -> None:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.3):
                await render_module._receive(reader, 1000)

    try:
        _, gap = await max_loop_gap(receive())
    finally:
        closer.join()
        reader.close()

    assert gap < 0.2, gap


async def test_a_reply_frame_is_read_whole_or_refused():
    reader, writer = multiprocessing.Pipe(duplex=False)
    writer.send_bytes(b"hello")
    assert await render_module._receive(reader, 1000) == b"hello"

    writer.send_bytes(b"x" * 2000)
    with pytest.raises(OSError, match="bad message length"):
        await render_module._receive(reader, 1000)  # 본문을 읽기 전에 거절한다

    reader, writer = multiprocessing.Pipe(duplex=False)
    os.write(writer.fileno(), struct.pack("!i", 10) + b"abc")
    writer.close()
    with pytest.raises(EOFError):
        await render_module._receive(reader, 1000)


def lingering_child() -> Any:
    process = multiprocessing.get_context("forkserver").Process(
        target=time.sleep, args=(3,), daemon=True
    )
    process.start()
    return process


async def test_reaping_a_lingering_child_does_not_block_the_loop():
    process = lingering_child()
    started = time.perf_counter()

    _, gap = await max_loop_gap(render_module._reap(process, grace_s=0.5))

    assert process.exitcode is not None  # 유예 뒤 죽여 거뒀다
    assert time.perf_counter() - started < 1.5
    assert gap < 0.2, gap
    process.close()


async def test_canceling_a_reap_still_kills_and_reaps_the_child():
    process = lingering_child()
    reaping = asyncio.create_task(render_module._reap(process, grace_s=5.0))
    await asyncio.sleep(0.05)

    reaping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reaping

    assert process.exitcode is not None
    process.close()


# --- 문자열 하나가 상한을 넘으면 직렬화하지 않는다 ------------------------------------------


async def test_a_string_longer_than_the_limit_is_refused_before_pickling(registry, monkeypatch):
    """C pickler 는 비ASCII 문자열의 UTF-8 버퍼를 통째로 만든 뒤 writer 에 넘긴다 (약 2 × 상한)."""

    class NoPickler:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("pickled a string longer than the transfer limit")

    monkeypatch.setattr(render_module.pickle, "Pickler", NoPickler)
    shared = "é" * (RENDER_INPUT_MAX_BYTES + 1)

    with pytest.raises(AaestroError) as exc_info:
        await RenderSandbox(timeout_s=UNTIMED_S).render(
            promptset(registry), "default", {"q": [shared, shared], "r": {"s": shared}}, agent="a"
        )

    assert (exc_info.value.code, exc_info.value.details["kind"]) == ("VAL_002", "input")
    assert exc_info.value.details["size_bytes"] == RENDER_INPUT_MAX_BYTES + 1


async def test_a_non_ascii_input_under_the_limit_renders_as_before(registry):
    loaded = promptset(registry)

    rendered = await RenderSandbox(timeout_s=UNTIMED_S).render(
        loaded, "default", {"q": "éü한글"}, agent="a"
    )

    assert rendered == loaded.render("default", q="éü한글")


# --- 기동 경고 -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("memory_max", "warned"),
    [(str(256 << 20), True), (str(8 << 30), False), ("max", False)],
)
def test_headroom_warning_compares_against_half_the_container_memory(tmp_path, memory_max, warned):
    path = tmp_path / "memory.max"
    path.write_text(f"{memory_max}\n", encoding="utf-8")

    with capture_logs() as logs:
        warn_if_headroom_exceeds_memory("a", 4, memory_max=path)

    assert bool(logs) is warned


def test_an_unreadable_container_memory_is_not_warned_about(tmp_path):
    with capture_logs() as logs:
        warn_if_headroom_exceeds_memory("a", 4, memory_max=tmp_path / "missing")

    assert logs == []
