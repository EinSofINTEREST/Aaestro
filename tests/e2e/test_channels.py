"""Channel gateway across the live stack (#366 · #1166).

게이트웨이 컨테이너가 가짜 Telegram (fake-provider) 을 long polling 하고, 받은 메시지를 호스트의
control plane 세션 (graph 세션은 run, agent 세션은 direct 답 턴) 에 넘기는지 본다.
단위 테스트가 보지 못하는 것은 경계다 —
플랫폼 토큰이 어느 컨테이너에 있는가, 채널 토큰이 무엇에 닿는가, 재시작을 넘어 중복이 걸러지는가.
"""

from __future__ import annotations

import json
import random
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from aaestro.channels.gateway import FAILURE_NOTICE
from aaestro.channels.store import channel_message_id
from tests.e2e.conftest import (
    NETWORK,
    api,
    container_healthy,
    deployed_containers,
    plane_healthy,
    plane_url,
    start_plane,
    stop,
    until,
    write_config,
)
from tests.e2e.test_stack import COMPOSE_FILE, DOCKER_BIN, docker, requires_docker
from tests.fixtures.keys import RESEARCH_PIPELINE, RESEARCHER

pytestmark = pytest.mark.e2e

CHANNEL = "e2e-telegram"
GATEWAY = "aaestro-e2e-channel-gateway-1"
MEMORY_SERVICE = "aaestro-e2e-memory-service-1"
# compose.e2e.yaml 의 게이트웨이 env · 포트와 같아야 한다
BOT_TOKEN = "424242:E2E-CHANNEL-MARKER"  # noqa: S105 — 가짜 Telegram 만 받는 테스트 값
CHANNEL_TOKEN = "e2e-channel-token"  # noqa: S105
FAKE_TELEGRAM = "http://127.0.0.1:18086"
GATEWAY_METRICS = "http://127.0.0.1:19705/metrics"
# tests/e2e/channels/e2e-telegram.yaml 의 선언과 같아야 한다
ALLOWED_USER = 7001
DENIED_USER = 7999
GROUP_CHAT = -1001
# 실패 안내의 고정 접두사 — 회신이 이것이면 invoke 가 실패한 것이다
FAILURE_PREFIX = FAILURE_NOTICE.split("{", 1)[0]


def _http(method: str, url: str, body: Any = None, *, token: str | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"content-type": "application/json"}
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 — 루프백
            raw = response.read()
            if "json" in response.headers.get("content-type", ""):
                return response.status, json.loads(raw or b"null")
            return response.status, raw.decode()
    except urllib.error.HTTPError as err:
        return err.code, None


def telegram_state() -> dict[str, Any]:
    status, state = _http("GET", f"{FAKE_TELEGRAM}/telegram")
    assert status == 200, status
    return state


def send_message(*, user: int, chat: int, text: str, message_id: int | None = None) -> int:
    """가짜 Telegram 에 사용자 메시지 하나를 넣는다 — 같은 ``message_id`` 는 재전달이다."""
    message_id = message_id if message_id is not None else random.randint(10**6, 10**9)  # noqa: S311
    message = {
        "message_id": message_id,
        "from": {"id": user, "is_bot": False},
        "chat": {"id": chat, "type": "private" if chat == user else "supergroup"},
        "text": text,
    }
    status, _ = _http("POST", f"{FAKE_TELEGRAM}/telegram/updates", message)
    assert status == 200, status
    return message_id


def replies_to(message_id: int) -> list[dict[str, Any]]:
    return [
        sent
        for sent in telegram_state()["sent"]
        if (sent.get("reply_parameters") or {}).get("message_id") == message_id
    ]


def inbound_count(status: str) -> float:
    """Inbound ``aaestro_channel_messages_total`` of one status — 게이트웨이 재시작하면 0 부터."""
    code, text = _http("GET", GATEWAY_METRICS)
    assert code == 200, code
    pattern = r"^aaestro_channel_messages_total\{([^}]*)\} ([0-9.e+]+)$"
    for labels, value in re.findall(pattern, text, flags=re.MULTILINE):
        wanted = ('direction="inbound"', 'platform="telegram"', f'status="{status}"')
        if all(label in labels for label in wanted):
            return float(value)
    return 0.0


def prompts_seen() -> list[str]:
    status, prompts = _http("GET", f"{FAKE_TELEGRAM}/prompts")
    assert status == 200, status
    return list(prompts)


def channel_turn(chat: int, message_id: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """채널이 만든 세션에서 그 메시지의 턴 — 게이트웨이는 ``message_id`` 를 결정적으로 짓는다.

    운영자 토큰으로 세션을 훑는다 (채널 토큰은 세션 목록에 닿지 않는다).
    """
    wanted = channel_message_id(CHANNEL, f"{chat}:{message_id}")
    status, listed = api("GET", "/v1/sessions")
    assert status == 200, listed
    for session in listed["sessions"]:
        if session["created_by"] != "channel":
            continue
        status, view = api("GET", f"/v1/sessions/{session['session_id']}")
        assert status == 200, view
        for turn in view["turns"]:
            if turn["message_id"] == wanted:
                return view, turn
    return None


def compose(*args: str, check: bool = True) -> str:
    return docker("compose", "-f", str(COMPOSE_FILE), "--profile", "channels", *args, check=check)


def gateway_volume() -> str | None:
    """``channel-data`` 의 실제 이름 — compose 프로젝트 이름이 붙는다 (``aaestro-e2e_…``)."""
    raw = compose("config", "--format", "json", check=False)
    try:
        return str(json.loads(raw)["volumes"]["channel-data"]["name"])
    except (ValueError, KeyError, TypeError):
        return None


@pytest.fixture(scope="module")
def gateway(stack, tmp_path_factory) -> Iterator[dict[str, Any]]:
    """레지스트리 모드 plane + research-pipeline 배포 + 게이트웨이 컨테이너."""
    # 토큰은 env 가 아니라 이 창구로 넣는다 — fake-provider env 에 토큰이 없어야 격리 검사가 선다
    status, _ = _http("POST", f"{FAKE_TELEGRAM}/telegram/reset", {"token": BOT_TOKEN})
    assert status == 200, status
    directory = Path(tmp_path_factory.mktemp("channels"))
    config_dir = write_config(
        directory,
        # 게이트웨이는 메시지를 세션 API 에 넘긴다 (#1166) — 세션 저장소가 없으면 그 라우트가 없다
        orchestrator={
            "channel_token": CHANNEL_TOKEN,
            "session_store": str(directory / "sessions.db"),
        },
    )
    process = start_plane(config_dir)
    try:
        until(plane_healthy, what="control plane health")
        until(lambda: container_healthy(MEMORY_SERVICE), what="memory service health")
        status, record = api("POST", "/v1/deployments", {"graph": RESEARCH_PIPELINE})
        assert status == 201, record
        # --no-deps: 의존 서비스 (fake-provider) 를 다시 만들면 위에서 넣은 봇 토큰이 사라져
        # getMe 가 401 이고 게이트웨이가 CFG_002 로 끝난다
        compose("up", "-d", "--no-deps", "--build", "channel-gateway")
        until(lambda: container_healthy(GATEWAY), what="channel gateway health")
        yield {"process": process}
    finally:
        # 정리 단계마다 앞 단계의 실패와 무관하게 돈다 — check=False, 예외는 다음 finally 가 받는다
        try:
            compose("rm", "-sfv", "channel-gateway", check=False)
            # profile 없는 스택 down -v 는 이 볼륨을 모르고, rm -v 는 익명 볼륨만 지운다
            volume = gateway_volume()
            if volume is not None:
                docker("volume", "rm", volume, check=False)
        finally:
            try:
                stop(process)
            finally:
                for name in deployed_containers():
                    docker("rm", "-f", name, check=False)


@requires_docker
def test_a_group_message_becomes_a_completed_run(gateway):
    message_id = send_message(user=ALLOWED_USER, chat=GROUP_CHAT, text="why is the sea blue")

    def submitted() -> tuple[dict[str, Any], dict[str, Any]] | None:
        found = channel_turn(GROUP_CHAT, message_id)
        return found if found is not None and found[1]["run_id"] else None

    session, turn = until(submitted, what="channel turn to get its run")
    run_id = turn["run_id"]
    assert session["target"]["graph"] == RESEARCH_PIPELINE, session

    def finished() -> dict[str, Any] | None:
        status, current = api("GET", f"/v1/runs/{run_id}")
        return current if status == 200 and current["status"] != "running" else None

    done = until(finished, what="channel run to finish")
    assert done["status"] == "completed", done
    # 채널 세션의 run 은 채널 run 이다 — 게이트웨이의 결과 조회가 닿는다 (#1080)
    status, body = _http("GET", f"{plane_url()}/v1/runs/{run_id}", token=CHANNEL_TOKEN)
    assert status == 200, body


@requires_docker
def test_a_direct_message_is_answered_through_the_agent(gateway):
    """agent 세션의 답 턴이 회신된다 — 채널 토큰의 세션 라우트로 direct 가 돈다는 증거다."""
    message_id = send_message(user=ALLOWED_USER, chat=ALLOWED_USER, text="say hello")

    replies = until(lambda: replies_to(message_id), what="direct reply")

    assert len(replies) == 1
    assert replies[0]["chat_id"] == ALLOWED_USER
    # invoke 가 401 · RT_009 · 태스크 실패여도 실패 안내가 같은 메시지에 회신된다 — 본문을 본다.
    # 대역 모델은 출력 키를 요구하지 않는 프롬프트에 "fake-response:<digest>" 로 답한다
    text = replies[0]["text"]
    assert not text.startswith(FAILURE_PREFIX), text
    assert text.startswith("fake-response:"), text


@requires_docker
def test_a_user_outside_the_allow_list_starts_nothing(gateway):
    before = inbound_count("denied")
    message_id = send_message(user=DENIED_USER, chat=GROUP_CHAT, text="let me in")

    until(lambda: inbound_count("denied") > before, what="denied message to be counted")

    assert channel_turn(GROUP_CHAT, message_id) is None
    assert replies_to(message_id) == []


@requires_docker
def test_only_the_gateway_holds_the_platform_token(gateway):
    attached = docker(
        "network", "inspect", "-f", "{{range .Containers}}{{.Name}} {{end}}", NETWORK
    ).split()
    agents = list(deployed_containers())
    assert agents, "the deployment has no agent containers to inspect"
    others = sorted({*attached, *agents} - {GATEWAY})
    assert others

    for name in others:
        env = docker("inspect", "-f", "{{json .Config.Env}}", name)
        assert BOT_TOKEN not in env, name
    assert BOT_TOKEN in docker("inspect", "-f", "{{json .Config.Env}}", GATEWAY)
    # control plane 은 호스트 프로세스다
    plane_env = Path(f"/proc/{gateway['process'].pid}/environ").read_bytes()
    assert BOT_TOKEN.encode() not in plane_env
    # 비밀값은 로그에도 나오지 않는다 (05 Field Naming) — traceback 이 가는 stderr 까지
    logs = subprocess.run(  # noqa: S603
        [DOCKER_BIN or "docker", "logs", GATEWAY], capture_output=True, text=True, check=True
    )
    assert BOT_TOKEN not in logs.stdout + logs.stderr


@requires_docker
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        # 배포 목록 · run 제출 · direct invoke 는 운영자 전용이다 (#1166)
        ("/v1/deployments", 401),
        ("/v1/agents", 401),
        ("/v1/sessions", 401),
        ("/v1/runs/ch-anything", 401),
        ("/v1/sessions/01mahhb0e4j6r9zyyk12jnj3wz", 401),
    ],
)
def test_the_channel_token_reaches_only_its_routes(gateway, path, expected):
    status, _ = _http("GET", f"{plane_url()}{path}", token=CHANNEL_TOKEN)

    assert status == expected


@requires_docker
def test_the_channel_token_reaches_only_the_sessions_it_created(gateway):
    target = {"target": {"agent": RESEARCHER, "input_key": "query"}}
    status, mine = _http("POST", f"{plane_url()}/v1/sessions", target, token=CHANNEL_TOKEN)
    assert status == 201, mine
    status, theirs = api("POST", "/v1/sessions", target)
    assert status == 201, theirs

    own, _ = _http("GET", f"{plane_url()}/v1/sessions/{mine['session_id']}", token=CHANNEL_TOKEN)
    other, _ = _http(
        "GET", f"{plane_url()}/v1/sessions/{theirs['session_id']}", token=CHANNEL_TOKEN
    )

    assert mine["created_by"] == "channel" and theirs["created_by"] == "operator"
    assert (own, other) == (200, 401)


@requires_docker
def test_the_run_route_exists_for_the_operator_token(gateway):
    """대조군 — 채널 토큰의 401 이 경로가 없어서가 아니다."""
    status, body = api("GET", "/v1/runs/ch-anything")

    assert status == 404, body
    assert body["error"]["code"] == "NF_001", body


def _send_sentinels_after(duplicate: int, base: float) -> None:
    """재전달 ``duplicate`` 를 넣고 센티널 둘을 **차례로** 끝까지 처리시킨다.

    받기 루프는 하나라 재전달의 기록 (또는 거절) 은 센티널보다 먼저 끝나고, 처리 큐는 FIFO 라
    기록됐다면 첫 센티널보다 먼저 작업자에게 간다. 센티널 둘을 하나씩 (회신 + 계수) 끝낸 뒤에는
    재전달이 처리됐다면 그 모델 호출 · 계수가 이미 보였을 시간이 지났다 — 남는 가정은 재전달
    한 건의 처리가 센티널 두 건의 왕복보다 오래 걸리지 않는다는 것이다.
    """
    send_message(
        user=ALLOWED_USER, chat=ALLOWED_USER, text=f"dup-{duplicate}", message_id=duplicate
    )
    for done in (1, 2):
        sentinel = send_message(user=ALLOWED_USER, chat=ALLOWED_USER, text=f"sentinel-{done}")
        until(lambda s=sentinel: replies_to(s), what=f"sentinel {done} reply")
        until(lambda d=done: inbound_count("completed") >= base + d, what=f"sentinel {done} count")


@requires_docker
def test_the_same_chat_message_is_handled_once_when_delivered_again(gateway):
    """같은 ``(chat, message_id)`` 가 새 update 로 다시 와도 inbox 가 한 번만 처리한다.

    재시작 뒤에도 같다.

    미확인 update 의 재전달 · 기록 뒤 확인 전에 죽는 경우는 단위 테스트 몫이다.
    """
    original = send_message(user=ALLOWED_USER, chat=ALLOWED_USER, text="answer me once")
    until(lambda: replies_to(original), what="first reply")
    until(lambda: inbound_count("completed") >= 1, what="first message count")

    for phase in ("live", "after restart"):
        if phase == "after restart":
            docker("restart", GATEWAY)
            until(lambda: container_healthy(GATEWAY), what="channel gateway health after restart")
        # 재시작하면 카운터가 0 부터다 — 매 구간 기준을 다시 읽는다
        base = inbound_count("completed")
        _send_sentinels_after(original, base)

        assert inbound_count("completed") == base + 2, phase
        assert len(replies_to(original)) == 1, phase
        assert not any(f"dup-{original}" in prompt for prompt in prompts_seen()), phase
