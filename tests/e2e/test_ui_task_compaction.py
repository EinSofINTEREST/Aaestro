"""진행 중 태스크 표의 컴팩션 칸 (#1237).

가짜 control plane (`page.route`) 으로 컴팩션을 겪은 태스크와 겪지 않은 태스크를 내려
표가 한 줄 요약을 보이는지, 옛 agentd 답 (필드 없음) 이 빈 칸인지 본다.
`AAESTRO_E2E_SCREENSHOTS` 에 디렉토리를 주면 390 · 1440 폭 화면을 PNG 로 남긴다.
"""

from __future__ import annotations

import pytest

from aaestro.ui import UI_ROOT
from tests.e2e.test_ui_agent_page import static
from tests.e2e.test_ui_browser import UI_TIMEOUT_MS, browser, tab  # noqa: F401
from tests.e2e.test_ui_steer import ORIGIN, FakePlane, progress, shot

pytestmark = pytest.mark.e2e

COMPACTED = {
    "compactions": 2,
    "last_compaction": {
        "stage": "summarize",
        "trigger": "threshold",
        "turn": 5,
        "tokens_before": 18400,
        "tokens_after": 6100,
    },
}


@pytest.fixture
def compaction_page(browser):  # noqa: F811
    plane = FakePlane(
        [
            progress("compacted", **COMPACTED),
            progress("plain"),  # 옛 agentd 답 — 두 필드가 없다
            progress(
                "recovered",
                compactions=1,
                last_compaction={
                    **COMPACTED["last_compaction"],
                    "stage": "clear",
                    "trigger": "overflow",
                },
            ),
        ]
    )
    context = browser.new_context()
    ui = context.new_page()
    ui.set_default_timeout(UI_TIMEOUT_MS)
    failures: list[str] = []
    ui.on("pageerror", lambda err: failures.append(str(err)))
    for name, ctype in (
        ("index.html", "text/html"),
        ("app.js", "text/javascript"),
        ("client.js", "text/javascript"),
        ("app.css", "text/css"),
    ):
        src = (UI_ROOT / name).read_text(encoding="utf-8")
        url = f"{ORIGIN}/ui/" if name == "index.html" else f"{ORIGIN}/ui/{name}"
        ui.route(url, static(src, ctype))
    ui.route(f"{ORIGIN}/v1/**", plane.handle)
    ui.goto(f"{ORIGIN}/ui/")
    ui.wait_for_function("() => document.querySelector('#health').textContent === '연결됨'")
    tab(ui, "runs")
    ui.wait_for_selector("#tasks tbody tr >> nth=2")
    yield ui
    context.close()
    assert not failures, failures


def compaction_cells(ui) -> list[str]:
    return ui.eval_on_selector_all(
        "#tasks tbody tr",
        "rows => rows.map(r => r.children[r.children.length - 2].textContent)",
    )


def test_a_compacted_task_shows_count_stage_trigger_turn_and_tokens(compaction_page):
    ui = compaction_page

    assert compaction_cells(ui) == [
        "2회 · 요약 (임계) t5 · 18,400→6,100",
        "",
        "1회 · 도구 결과 비우기 (한도 초과 복구) t5 · 18,400→6,100",
    ]
    for width in (390, 1440):
        ui.set_viewport_size({"width": width, "height": 900})
        shot(ui, f"compaction-{width}")
