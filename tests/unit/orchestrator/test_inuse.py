"""Running runs pin their declarations (#249 review)."""

from __future__ import annotations

from pathlib import Path

from aaestro.catalog import Catalog
from aaestro.orchestrator.inuse import run_backed
from aaestro.orchestrator.runstore import InMemoryRunStore, RunRecord
from tests.fixtures.keys import ECHO, FEED_MONITOR, PLANNER, RESEARCH_PIPELINE, WRITER

REPO_ROOT = Path(__file__).resolve().parents[3]


def store_with(status: str) -> InMemoryRunStore:
    store = InMemoryRunStore()
    store.upsert(RunRecord(run_id="r1", graph=RESEARCH_PIPELINE, mode="mission", status=status))
    return store


def test_a_running_run_pins_its_graph_and_agents():
    in_use = run_backed(store_with("running"), Catalog.under(REPO_ROOT))

    assert in_use("graph", RESEARCH_PIPELINE)
    assert in_use("agent", PLANNER) and in_use("agent", WRITER)
    assert not in_use("agent", ECHO)
    assert not in_use("graph", FEED_MONITOR)


def test_a_draining_run_still_pins():
    assert run_backed(store_with("draining"), Catalog.under(REPO_ROOT))("graph", RESEARCH_PIPELINE)


def test_a_finished_run_releases():
    in_use = run_backed(store_with("completed"), Catalog.under(REPO_ROOT))

    assert not in_use("graph", RESEARCH_PIPELINE) and not in_use("agent", PLANNER)


def test_a_run_waiting_for_a_decision_still_pins():
    """결정 대기는 끝난 run 이 아니다 — 재개가 그 그래프 · 에이전트로 잇는다 (#1000)."""
    in_use = run_backed(store_with("waiting_human"), Catalog.under(REPO_ROOT))

    assert in_use("graph", RESEARCH_PIPELINE) and in_use("agent", PLANNER)
