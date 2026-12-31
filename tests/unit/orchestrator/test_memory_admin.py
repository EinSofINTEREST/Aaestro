"""Memory operator relay on the control plane (#1238).

운영자 CLI 는 Memory Service 관리 비밀을 들지 않는다 — control plane 운영자 라우터가 중계한다.
끝에서 끝 테스트는 control plane 앱 → 중계 → 실제 Memory Service 앱 (ASGI, sqlite) → 검색을 지난다.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
import pytest
import structlog
from structlog.testing import capture_logs

from aaestro.access.registry import AccessRegistry
from aaestro.access.store import InMemoryAccessStore
from aaestro.catalog import Catalog
from aaestro.core.decision import Question, QuestionKind
from aaestro.decision.client import DecisionClient
from aaestro.memory.client import HttpMemoryAccess
from aaestro.memory.curation import CurationTarget
from aaestro.memory.http import MAX_REASON_CHARS, TokenRegistry
from aaestro.memory.http import create_app as memory_app
from aaestro.memory.index import IndexRegistry
from aaestro.memory.recall import Recall
from aaestro.memory.service import MemoryService, build_token
from aaestro.memory.store import SqliteMemoryStore
from aaestro.modules.memoryset import CurationSpec, MemoryKind
from aaestro.orchestrator import control as control_module
from aaestro.orchestrator import login as login_module
from aaestro.orchestrator import memory_admin as relay_module
from aaestro.orchestrator.accounts import SqliteAccountStore
from aaestro.orchestrator.control import create_app
from aaestro.orchestrator.login import SESSION_COOKIE, Logins, hash_password
from aaestro.orchestrator.memory_admin import MemoryAdmin
from aaestro.orchestrator.runstore import InMemoryRunStore
from tests.fixtures.access import STEWARD, WORKER, access_workspace
from tests.fixtures.fake_decision import FakeDecisionModel
from tests.unit.orchestrator.test_account_admin import SAME_ORIGIN, TOKEN, sign_up

if TYPE_CHECKING:
    from pathlib import Path

OPERATOR = {"authorization": f"Bearer {TOKEN}"}
ENFORCER = "enforcer-token"
CHANNEL = "channel-token"
MEMORY_URL = "http://memory.test"
ADMIN = "memory-admin-secret-1238"  # noqa: S105 — 테스트 대역 값
SPACE = "local:researcher:longterm"
REASON = "reason-text-not-for-logs"
QUESTION = Question(name="worth_keeping", kind=QuestionKind.PREDICATE, ask="worth keeping")
REF = "decisionsets/memory-curation@0.1.0#worth_keeping"
EVENT = "memory operator action relayed"


@pytest.fixture(autouse=True)
def fresh_logger(monkeypatch):
    for module in (control_module, login_module, relay_module):
        monkeypatch.setattr(module, "log", structlog.get_logger("test"))


class Memory:
    """실제 Memory Service 앱 하나 — 에이전트 접근과 운영자 중계가 같은 앱을 본다."""

    def __init__(self, *, decision: DecisionClient | None = None) -> None:
        self.store = SqliteMemoryStore()
        self.indexer = IndexRegistry()
        tokens = TokenRegistry()
        secret = tokens.issue(
            build_token(agent="researcher", group=None, local=[("longterm", "researcher")])
        )
        target = CurationTarget(
            space=SPACE,
            description="researcher long-term memory",
            question=QUESTION,
            question_ref=REF,
            policy=CurationSpec(trigger_entries=1, keep_kinds=(MemoryKind.FACT,), question=REF),
        )
        app = memory_app(
            MemoryService(store=self.store),
            Recall(indexes=self.indexer.indexes, store=self.store),
            tokens,
            indexer=self.indexer,
            admin_token=ADMIN,
            curation_targets=(target,),
            decision=decision,
        )
        self.transport = httpx.ASGITransport(app=app)
        client = httpx.AsyncClient(transport=self.transport, base_url=MEMORY_URL)
        self.access = HttpMemoryAccess(base_url=MEMORY_URL, token=secret, client=client)

    def admin(self, *, token: str | None = ADMIN, url: str | None = MEMORY_URL) -> MemoryAdmin:
        return MemoryAdmin(url, token, transport=self.transport)

    async def remember(self, content: str, kind: MemoryKind = MemoryKind.FACT) -> str:
        stored = await self.access.append("longterm", kind=kind, content=content)
        self.indexer.drain()
        return stored.entry_id

    async def visible(self, entry_id: str) -> bool:
        found = await self.access.search("sidecar port", k=10)
        return entry_id in {s.entry.entry_id for s in found}


@pytest.fixture
async def memory():
    held = Memory()
    try:
        yield held
    finally:
        await held.access.client.aclose()
        held.store.close()


def plane(admin: MemoryAdmin, **kwargs: Any) -> httpx.AsyncClient:
    app = create_app(InMemoryRunStore(), token=TOKEN, memory_admin=admin, **kwargs)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://cp", headers=SAME_ORIGIN
    )


def every_audience(tmp_path: Path) -> tuple[AccessRegistry, dict[str, Any]]:
    """강제 지점 · 에이전트 · 채널 · user 세션 청중이 모두 있는 구성."""
    registry = AccessRegistry(
        store=InMemoryAccessStore(),
        catalog=Catalog.under(access_workspace(tmp_path)),
        stewards=frozenset({STEWARD}),
    )
    logins = Logins(
        {"operator": hash_password("fake-pass-1238")},
        ttl_s=600,
        accounts=SqliteAccountStore(tmp_path / "accounts.db"),
        signup_max_accounts=10,
    )
    return registry, {
        "catalog": registry.catalog,
        "access": registry,
        "enforcer_token": ENFORCER,
        "channel_token": CHANNEL,
        "logins": logins,
    }


async def operate(api: httpx.AsyncClient, op: str, entry_id: str, **kwargs: Any) -> httpx.Response:
    if op == "delete":
        return await api.delete(f"/v1/memory/entries/{entry_id}", **kwargs)
    kwargs.setdefault("json", {"reason": REASON})
    return await api.post(f"/v1/memory/entries/{entry_id}/{op}", **kwargs)


def relayed(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [line for line in logs if line["event"] == EVENT]


# --- 끝에서 끝 -----------------------------------------------------------------------


async def test_deactivate_hides_from_search_and_restore_brings_back(memory):
    entry_id = await memory.remember("the port is 9100 for the sidecar")
    assert await memory.visible(entry_id)

    async with plane(memory.admin()) as api:
        with capture_logs() as logs:
            off = await operate(api, "deactivate", entry_id, headers=OPERATOR)
            hidden = await memory.visible(entry_id)
            on = await operate(api, "restore", entry_id, headers=OPERATOR)

    assert off.status_code == 200, off.text
    assert off.json()["state"] == "deactivate"
    assert hidden is False
    assert on.status_code == 200, on.text
    assert await memory.visible(entry_id)
    lines = relayed(logs)
    assert [(line["op"], line["status"], line["entry_id"]) for line in lines] == [
        ("deactivate", "ok", entry_id),
        ("restore", "ok", entry_id),
    ]
    assert REASON not in json.dumps(logs, default=str)
    assert ADMIN not in json.dumps(logs, default=str)


async def test_delete_removes_the_entry(memory):
    entry_id = await memory.remember("the port is 9100 for the sidecar")

    async with plane(memory.admin()) as api:
        response = await operate(api, "delete", entry_id, headers=OPERATOR)

    assert response.status_code == 200, response.text
    assert memory.store.get(entry_id) is None


async def test_preview_is_relayed_without_content_or_records(memory):
    held = Memory(decision=_decision())
    try:
        await held.remember("the port is 9100 for the sidecar", MemoryKind.OBSERVATION)
        async with plane(held.admin()) as api:
            with capture_logs() as logs:
                response = await api.post(
                    "/v1/memory/curation/preview", json={"space": SPACE}, headers=OPERATOR
                )
        judged = held.store._conn.execute("SELECT COUNT(*) FROM memory_judgments").fetchone()[0]
    finally:
        await held.access.client.aclose()
        held.store.close()

    assert response.status_code == 200, response.text
    body = response.json()
    assert [j["band"] for j in body["judgments"]] == ["reject"]
    assert "sidecar" not in response.text
    assert judged == 0
    assert [(line["op"], line["memory_space"]) for line in relayed(logs)] == [
        ("curation_preview", SPACE)
    ]


def _decision() -> DecisionClient:
    return DecisionClient(
        provider=FakeDecisionModel({QUESTION.name: 0.05}),
        agent="memory-service",
        provider_kind="jev",
        model="m",
    )


# --- 누가 닿는가 ---------------------------------------------------------------------

ROUTES = [
    ("POST", "/v1/memory/entries/{id}/deactivate", {"reason": REASON}),
    ("POST", "/v1/memory/entries/{id}/restore", {"reason": REASON}),
    ("DELETE", "/v1/memory/entries/{id}", None),
    ("POST", "/v1/memory/curation/preview", {"space": SPACE}),
]


async def test_only_the_operator_reaches_the_relay(memory, tmp_path):
    entry_id = await memory.remember("the port is 9100 for the sidecar")
    registry, audiences = every_audience(tmp_path)
    agent = registry.issue_identity(WORKER, "dep-1")
    async with plane(memory.admin(), **audiences) as api:
        user = await sign_up(api, "someone")
        # 대조군 — 그 세션은 살아 있다 (거절이 쿠키를 못 읽어서가 아니다)
        me = await api.get("/v1/login", headers={"cookie": f"{SESSION_COOKIE}={user}"})
        assert me.json()["user"]
        callers = {
            "none": {},
            "wrong": {"headers": {"authorization": "Bearer nope"}},
            "enforcer": {"headers": {"authorization": f"Bearer {ENFORCER}"}},
            "agent": {"headers": {"authorization": f"Bearer {agent}"}},
            "channel": {"headers": {"authorization": f"Bearer {CHANNEL}"}},
            "user": {"headers": {"cookie": f"{SESSION_COOKIE}={user}"}},
        }
        answers = {
            (who, method, path): await api.request(
                method, path.format(id=entry_id), json=body, **how
            )
            for who, how in callers.items()
            for method, path, body in ROUTES
        }

    assert {key: r.status_code for key, r in answers.items() if r.status_code != 401} == {}
    assert await memory.visible(entry_id)  # 아무것도 중계되지 않았다


# --- 설정 · 비밀 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "token", "missing"),
    [
        (None, None, ["AAESTRO_MEMORY_URL", "AAESTRO_MEMORY_ADMIN_TOKEN"]),
        (None, ADMIN, ["AAESTRO_MEMORY_URL"]),
        (MEMORY_URL, None, ["AAESTRO_MEMORY_ADMIN_TOKEN"]),
    ],
)
async def test_unconfigured_relay_is_cfg_001_without_the_secret(memory, url, token, missing):
    async with plane(memory.admin(url=url, token=token)) as api:
        with capture_logs() as logs:
            response = await operate(api, "deactivate", "a1", headers=OPERATOR)

    assert response.status_code == 503
    error = response.json()["error"]
    assert (error["code"], error["details"]["settings"]) == ("CFG_001", missing)
    assert ADMIN not in response.text
    assert ADMIN not in json.dumps(logs, default=str)


async def test_default_reads_the_process_env(monkeypatch):
    monkeypatch.delenv("AAESTRO_MEMORY_URL", raising=False)
    monkeypatch.delenv("AAESTRO_MEMORY_ADMIN_TOKEN", raising=False)
    app = create_app(InMemoryRunStore(), token=TOKEN)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://cp", headers=SAME_ORIGIN
    ) as api:
        response = await api.delete("/v1/memory/entries/a1", headers=OPERATOR)

    assert (response.status_code, response.json()["error"]["code"]) == (503, "CFG_001")


def test_admin_repr_hides_the_secret():
    assert ADMIN not in repr(MemoryAdmin(MEMORY_URL, ADMIN))


async def test_refused_operator_secret_is_cfg_001(memory):
    wrong = "not-the-memory-admin-secret"
    async with plane(memory.admin(token=wrong)) as api:
        response = await operate(api, "deactivate", "a1", headers=OPERATOR)

    assert response.status_code == 503
    error = response.json()["error"]
    assert (error["code"], error["details"]) == (
        "CFG_001",
        {"setting": "AAESTRO_MEMORY_ADMIN_TOKEN"},
    )
    assert wrong not in response.text


# --- 거절의 복원 ---------------------------------------------------------------------


async def test_service_refusals_are_relayed_with_fixed_messages(memory):
    entry_id = await memory.remember("the port is 9100 for the sidecar")
    long_reason = "x" * (MAX_REASON_CHARS + 1)

    async with plane(memory.admin()) as api:
        missing = await operate(api, "restore", "unknown-entry", headers=OPERATOR)
        too_long = await operate(
            api, "deactivate", entry_id, headers=OPERATOR, json={"reason": long_reason}
        )

    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "NF_001"
    assert missing.json()["error"]["details"] == {}
    assert too_long.status_code == 400
    assert too_long.json()["error"]["code"] == "VAL_002"
    assert too_long.json()["error"]["message"] == "memory service rejected the request"


def _answering(status: int, body: object) -> MemoryAdmin:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    return MemoryAdmin(MEMORY_URL, ADMIN, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    ("status", "body", "code", "retryable"),
    [
        (
            503,
            {"code": "MEM_002", "message": "db at /var/x locked", "retryable": True},
            "MEM_002",
            True,
        ),
        (500, {"code": "MEM_004", "message": "corrupt row", "retryable": False}, "MEM_004", False),
        (500, {"code": "INTERNAL_001", "message": "boom /var/x"}, "MEM_004", False),
        (502, "not json object", "MEM_004", False),
    ],
)
async def test_codes_outside_the_closed_set_collapse(status, body, code, retryable):
    async with plane(_answering(status, body)) as api:
        response = await operate(api, "delete", "a1", headers=OPERATOR)

    error = response.json()["error"]
    assert (error["code"], error["retryable"]) == (code, retryable)
    assert "/var/x" not in response.text
    assert "corrupt" not in response.text


async def test_unreachable_service_is_a_retryable_mem_004():
    async with plane(MemoryAdmin("http://127.0.0.1:1", ADMIN)) as api:
        response = await operate(api, "delete", "a1", headers=OPERATOR)

    error = response.json()["error"]
    assert response.status_code == 503
    assert (error["code"], error["retryable"], error["details"]) == (
        "MEM_004",
        True,
        {"reason": "unreachable"},
    )


# --- 보내기 전 거절 ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entry_id", "reason"),
    [("%2E%2E", "not_a_segment"), ("%2E", "not_a_segment"), ("a" * 200, "too_long")],
)
async def test_path_ids_are_checked_before_sending(entry_id, reason):
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    admin = MemoryAdmin(MEMORY_URL, ADMIN, transport=httpx.MockTransport(handler))
    async with plane(admin) as api:
        response = await api.post(
            f"/v1/memory/entries/{entry_id}/deactivate", json={"reason": REASON}, headers=OPERATOR
        )

    assert response.status_code == 400
    error = response.json()["error"]
    assert (error["code"], error["details"]) == ("VAL_002", {"field": "entry_id", "reason": reason})
    assert sent == []


# --- 경로 인코딩 · 사유 옮김 · 토큰 형식 (#1238 리뷰) ----------------------------------


@pytest.mark.parametrize("suffix", ["#junk", "?x=1"])
@pytest.mark.parametrize("op", ["deactivate", "delete"])
async def test_ids_with_url_delimiters_do_not_touch_another_entry(memory, op, suffix):
    entry_id = await memory.remember("the port is 9100 for the sidecar")
    crafted = quote(entry_id + suffix, safe="")

    async with plane(memory.admin()) as api:
        response = await operate(api, op, crafted, headers=OPERATOR)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NF_001"
    assert memory.store.get(entry_id) is not None
    assert await memory.visible(entry_id)


@pytest.mark.parametrize("entry_id", ["a#b", "a?b", "a%b", "a%2Fb"])
async def test_path_ids_are_percent_encoded_for_the_service(entry_id):
    paths: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.raw_path)
        return httpx.Response(200, json={"entry_id": entry_id, "space": SPACE, "state": "deleted"})

    admin = MemoryAdmin(MEMORY_URL, ADMIN, transport=httpx.MockTransport(handler))
    async with plane(admin) as api:
        response = await operate(api, "delete", quote(entry_id, safe=""), headers=OPERATOR)

    assert response.status_code == 200, response.text
    assert paths == [f"/v1/admin/entries/{quote(entry_id, safe='')}".encode()]


async def test_supersedes_stored_entry_reason_is_relayed(memory):
    old = await memory.remember("the port is 9000 for the sidecar")
    new = await memory.access.append(
        "longterm", kind=MemoryKind.FACT, content="the port is 9100", supersedes=old
    )

    async with plane(memory.admin()) as api:
        response = await operate(api, "delete", new.entry_id, headers=OPERATOR)

    assert response.status_code == 400
    error = response.json()["error"]
    assert (error["code"], error["details"]) == ("VAL_002", {"reason": "supersedes_stored_entry"})


async def test_unknown_val_002_reasons_are_not_relayed():
    refusal = {"code": "VAL_002", "message": "m", "details": {"reason": "odd-reason-1238"}}
    async with plane(_answering(400, refusal)) as api:
        response = await operate(api, "delete", "a1", headers=OPERATOR)

    error = response.json()["error"]
    assert (error["code"], error["details"]) == ("VAL_002", {})
    assert "odd-reason-1238" not in response.text


@pytest.mark.parametrize("token", ["tok en-1238", "tök-1238", "tok-1238\n", "tok\x00-1238"])
async def test_a_token_that_is_not_a_header_value_is_cfg_001(token):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    admin = MemoryAdmin(MEMORY_URL, token, transport=httpx.MockTransport(handler))
    async with plane(admin) as api:
        with capture_logs() as logs:
            response = await operate(api, "delete", "a1", headers=OPERATOR)

    assert response.status_code == 503
    error = response.json()["error"]
    assert (error["code"], error["details"]) == (
        "CFG_001",
        {"setting": "AAESTRO_MEMORY_ADMIN_TOKEN"},
    )
    assert "1238" not in response.text
    assert "1238" not in json.dumps(logs, default=str)


# --- 2xx 응답 검사 ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("op", "body"),
    [
        ("delete", {}),
        ("delete", {"code": "MEM_002", "message": "x"}),
        ("delete", {"entry_id": "other", "space": SPACE, "state": "deleted"}),
        ("delete", {"entry_id": "a1", "space": SPACE, "state": "deactivate"}),
        ("deactivate", {"entry_id": "a1", "space": SPACE, "state": "restore"}),
        ("restore", {"entry_id": "a1", "space": SPACE}),
        ("delete", {"entry_id": "a1", "state": "deleted"}),
        ("deactivate", {"entry_id": "a1", "space": 7, "state": "deactivate"}),
    ],
)
async def test_an_unexpected_success_body_is_a_failure(op, body):
    with capture_logs() as logs:
        async with plane(_answering(200, body)) as api:
            response = await operate(api, op, "a1", headers=OPERATOR)

    error = response.json()["error"]
    assert (error["code"], error["details"]) == ("MEM_004", {"reason": "unreadable"})
    assert [line["status"] for line in relayed(logs)] == ["failed"]


PREVIEW_OK = {
    "space": SPACE,
    "question": REF,
    "status": "completed",
    "judgments": [],
    "would_deactivate": [],
    "deferred": 0,
}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {**PREVIEW_OK, "space": "local:researcher:other"},
        {k: v for k, v in PREVIEW_OK.items() if k != "would_deactivate"},
        {**PREVIEW_OK, "judgments": "none"},
        {**PREVIEW_OK, "deferred": True},
        {**PREVIEW_OK, "would_deactivate": [1]},
        {**PREVIEW_OK, "deferred": -1},
    ],
)
async def test_an_unexpected_preview_body_is_a_failure(body):
    with capture_logs() as logs:
        async with plane(_answering(200, body)) as api:
            response = await api.post(
                "/v1/memory/curation/preview", json={"space": SPACE}, headers=OPERATOR
            )

    assert response.json()["error"]["code"] == "MEM_004"
    assert [line["status"] for line in relayed(logs)] == ["failed"]


async def test_a_well_formed_preview_body_passes():
    async with plane(_answering(200, PREVIEW_OK)) as api:
        response = await api.post(
            "/v1/memory/curation/preview", json={"space": SPACE}, headers=OPERATOR
        )

    assert response.status_code == 200, response.text


async def test_the_whole_relay_wait_is_bounded(monkeypatch):
    """단계별 timeout 이 아니라 요청 전체가 중계 상한 안이다 — CLI 의 대기가 그보다 길다."""
    monkeypatch.setattr(relay_module, "DEFAULT_TIMEOUT_S", 0.05)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200, json={"entry_id": "a1", "space": SPACE, "state": "deleted"})

    admin = MemoryAdmin(MEMORY_URL, ADMIN, transport=httpx.MockTransport(slow))
    async with plane(admin) as api:
        response = await operate(api, "delete", "a1", headers=OPERATOR)

    error = response.json()["error"]
    assert (error["code"], error["retryable"], error["details"]) == (
        "MEM_004",
        True,
        {"reason": "unreachable"},
    )


async def test_outer_cancellation_is_not_turned_into_a_timeout():
    entered = asyncio.Event()

    async def hang(request: httpx.Request) -> httpx.Response:
        entered.set()
        await asyncio.sleep(60)
        raise AssertionError("not reached")

    admin = MemoryAdmin(MEMORY_URL, ADMIN, transport=httpx.MockTransport(hang))
    pending = asyncio.create_task(admin.request("DELETE", "/v1/admin/entries/a1", None))
    await entered.wait()
    pending.cancel()

    with pytest.raises(asyncio.CancelledError):
        await pending
