"""A catalog with groups and expansion ceilings for access-control tests (#277)."""

from __future__ import annotations

import os
import time
from pathlib import Path

import yaml

from tests.fixtures.keys import KEY_1, KEY_2, KEY_3, PERMISSION_AGENT

KNOWLEDGE = "group:research:knowledge"
STEWARD = PERMISSION_AGENT
WORKER, PEER, LONER = KEY_1, KEY_2, KEY_3


def write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def age(root: Path, seconds: float = 60.0) -> None:
    """선언 파일을 캐시 창 (`RECENT_WRITE_WINDOW_S`) 밖으로 — 방금 쓴 파일은 캐시되지 않는다."""
    then = time.time_ns() - int(seconds * 1e9)
    for path in root.rglob("*.yaml"):
        os.utime(path, ns=(then, then), follow_symlinks=False)


def agent(name: str, group: str | None = None) -> dict:
    metadata = {"name": name, "version": "0.1.0"}
    if group:
        metadata["group"] = group
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Agent",
        "metadata": metadata,
        "spec": {
            "model": {"provider": "anthropic", "name": "claude-sonnet-5"},
            "promptset": {"ref": "promptsets/solo@0.1.0"},
        },
    }


def group(name: str, spec: dict) -> dict:
    return {
        "apiVersion": "aaestro/v1",
        "kind": "Group",
        "metadata": {"name": name, "version": "0.1.0"},
        "spec": spec,
    }


def access_workspace(tmp_path: Path) -> Path:
    write(
        tmp_path / "modules" / "promptsets" / "solo" / "0.1.0" / "promptset.yaml",
        {
            "apiVersion": "aaestro/v1",
            "kind": "Promptset",
            "metadata": {"name": "solo", "version": "0.1.0"},
            "spec": {
                "engine": "jinja2",
                "templates": {"default": {"file": "t.j2"}, "system": {"file": "t.j2"}},
            },
        },
    )
    write(tmp_path / "agents" / WORKER / "manifest.yaml", agent(WORKER, "research"))
    write(tmp_path / "agents" / PEER / "manifest.yaml", agent(PEER, "research"))
    write(tmp_path / "agents" / LONER / "manifest.yaml", agent(LONER))
    write(tmp_path / "agents" / STEWARD / "manifest.yaml", agent(STEWARD, "research"))
    write(
        tmp_path / "groups" / "research.yaml",
        group(
            "research",
            {
                "access": {
                    "ceiling": {
                        "max_ttl_s": 600,
                        "memory": [{"space": KNOWLEDGE, "mode": "ro"}],
                        "egress": ["api.search.example.com"],
                        "a2a": [LONER],
                    }
                }
            },
        ),
    )
    write(
        tmp_path / "groups" / "global.yaml",
        group(
            "global", {"access": {"ceiling": {"max_ttl_s": 60, "egress": ["status.example.com"]}}}
        ),
    )
    (tmp_path / "graphs").mkdir()
    return tmp_path
