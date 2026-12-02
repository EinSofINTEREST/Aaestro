"""실제 SIGTERM 으로 agentd 종료 경로가 정리를 돌리는지 본다 (#749)."""

from __future__ import annotations

import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

SCRIPT = textwrap.dedent(
    """
    import asyncio, contextlib, sys, types
    from pathlib import Path
    from starlette.applications import Starlette
    import aaestro.agentd.__main__ as m

    MARK = Path(sys.argv[1])
    PORT = int(sys.argv[2])


    class Custom:
        name = "c"

        async def shutdown(self):
            MARK.write_text("shutdown")


    async def fake_build_executor(*a, **k):
        return Custom()


    async def drain():
        MARK.with_suffix(".drain").write_text("drain")


    def listening_app():
        # 서버가 뜬 (신호 핸들러를 건) 뒤에만 불린다 — 테스트가 신호를 보내는 시점의 표식
        @contextlib.asynccontextmanager
        async def lifespan(_app):
            with MARK.with_suffix(".up").open("a") as f:
                f.write("x")
            yield

        return Starlette(lifespan=lifespan)


    def fake_build_app(*a, **k):
        app = listening_app()
        app.state.runtime = types.SimpleNamespace(run=None, drain=drain)
        return app


    if __name__ == "__main__":
        m.build_executor = fake_build_executor
        m.build_app = fake_build_app
        m.CONTROL_PORT = PORT
        import aaestro.agentd.a2a_server as a2a

        if len(sys.argv) > 3:  # A2A 도 함께 띄우는 경로
            a2a.build_a2a_app = lambda *a, **k: listening_app()
            a2a.a2a_port = lambda: int(sys.argv[3])
        else:
            a2a.build_a2a_app = lambda *a, **k: None
        manifest = types.SimpleNamespace(
            name="c",
            spec=types.SimpleNamespace(entrypoint=None),
            metadata=types.SimpleNamespace(version="0.1.0"),
        )
        print("ready", flush=True)
        asyncio.run(m._run(manifest, None, m.Serving(token=None, bind_host="127.0.0.1")))
    """
)


@pytest.mark.parametrize("with_a2a", [False, True])
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_termination_signal_still_drains_and_shuts_the_executor_down(
    tmp_path: Path, sig: signal.Signals, with_a2a: bool
) -> None:
    script = tmp_path / "run.py"
    script.write_text(SCRIPT, encoding="utf-8")
    mark = tmp_path / "mark"
    proc = subprocess.Popen(  # noqa: S603 — 고정 인터프리터와 테스트가 쓴 스크립트
        [sys.executable, "-I", str(script), str(mark), "0", *(["0"] if with_a2a else [])],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        # 서버가 전부 뜬 (신호 핸들러를 건) 뒤에 **한 번만** 보낸다 — 재시도하면 핸들러가 빠진
        # 서버를 두 번째 신호가 구해 줘서 결함이 가려진다
        up = mark.with_suffix(".up")
        want = 2 if with_a2a else 1
        deadline = time.monotonic() + 15
        while (not up.exists() or len(up.read_text()) < want) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert up.exists() and len(up.read_text()) == want
        proc.send_signal(sig)
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()

    assert mark.read_text() == "shutdown"
    assert mark.with_suffix(".drain").read_text() == "drain"
    assert proc.returncode == 0
