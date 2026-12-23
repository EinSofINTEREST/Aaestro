"""Compose files must stay valid and keep the isolation limits they declare.

`make up` 이 오래 깨져 있었다 (#226): 개발 compose 가 PID 상한을 `pids_limit` 과
`deploy.resources.limits.pids` 두 자리에 나눠 선언해, compose 가 프로젝트를 통째로
거절했다. 이 스택을 띄우는 경로가 어디에도 없어 아무도 몰랐다.

여기서는 **Docker 없이** 선언 자체를 본다 — 스키마 검증은 integration 이 맡는다.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

DOCKER_DIR = Path(__file__).resolve().parents[2] / "deployments" / "docker"
COMPOSE_FILES = sorted(DOCKER_DIR.glob("compose*.yaml"))
# 상시 사이트 (#1096) — 에이전트는 control plane 이 띄우므로 compose 에 에이전트 서비스가 없다
SITE_COMPOSE = DOCKER_DIR / "compose.site.yaml"
# 컨테이너를 띄우는 것이 일이라 소켓을 받는 유일한 서비스 — 호스트 root 상당 (runbooks/site.md)
SOCKET_HOLDERS = {(SITE_COMPOSE.name, "control-plane")}


def services(path: Path) -> dict[str, dict[str, Any]]:
    document = yaml.safe_load(path.read_text("utf-8"))
    return document.get("services") or {}


def deploy_limits(service: dict[str, Any]) -> dict[str, Any]:
    return ((service.get("deploy") or {}).get("resources") or {}).get("limits") or {}


def test_compose_files_are_discovered():
    """glob 이 비면 아래 테스트가 전부 공허하게 통과한다."""
    assert COMPOSE_FILES, "compose 파일을 하나도 찾지 못했다"


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.name)
def test_no_service_splits_the_pid_limit_across_both_forms(path: Path):
    """#226 — 두 자리에 나눠 쓰면 compose 가 프로젝트를 invalid 로 거절한다.

    값이 같아도 쓰지 않는다. 한 자리에서만 읽히는 편이 나중에 값을 바꿀 때
    한쪽만 고치는 사고를 막는다.
    """
    for name, service in services(path).items():
        split = "pids_limit" in service and "pids" in deploy_limits(service)
        assert not split, f"{path.name}:{name} 이 PID 상한을 두 자리에 선언했다"


def test_the_dev_agent_keeps_its_isolation_limits():
    """02 Docker Isolation Rules 4 — cpu/memory/pids 상한은 선언 필수.

    #226 을 고치며 표기를 옮겼다. 상한이 조용히 사라지면 규칙을 어긴 채
    초록이 되므로 여기서 붙잡는다.
    """
    agent = services(DOCKER_DIR / "compose.yaml")["agent-echo"]
    limits = deploy_limits(agent)

    assert limits.get("cpus"), "cpu 상한이 사라졌다"
    assert limits.get("memory"), "memory 상한이 사라졌다"
    assert limits.get("pids") or agent.get("pids_limit"), "pid 상한이 사라졌다"


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.name)
def test_no_service_reaches_the_host(path: Path):
    """02 Network/Volumes — 호스트 네트워크와 docker.sock 은 격리를 무효로 만든다."""
    for name, service in services(path).items():
        assert service.get("network_mode") != "host", f"{path.name}:{name} 이 host 네트워크를 쓴다"
        if (path.name, name) in SOCKET_HOLDERS:
            continue
        assert not mounts_docker_socket(service), f"{path.name}:{name} 이 docker.sock 을 마운트한다"


def mounts_docker_socket(service: dict[str, Any]) -> bool:
    """짧은 문법 문자열과 긴 문법 매핑 (`source` · `target`) 을 함께 본다."""
    for mount in service.get("volumes") or []:
        if isinstance(mount, dict):
            ends = (str(mount.get("source") or ""), str(mount.get("target") or ""))
        else:
            ends = (str(mount),)
        if any("docker.sock" in end for end in ends):
            return True
    return False


@pytest.mark.parametrize(
    "volume",
    [
        '"/var/run/docker.sock:/var/run/docker.sock"',
        "{type: bind, source: /var/run/docker.sock, target: /var/run/docker.sock}",
        "{type: bind, source: /run/docker.sock, target: /sock}",
    ],
)
def test_socket_guard_catches_both_mount_syntaxes(tmp_path: Path, volume: str):
    """검출력 — 긴 문법 매핑으로 적은 소켓 마운트도 걸린다."""
    broken = tmp_path / "compose.yaml"
    broken.write_text(f"services:\n  a:\n    volumes: [{volume}]\n", "utf-8")

    assert mounts_docker_socket(services(broken)["a"])


TOKEN_REF = re.compile(r"^\$\{(?P<var>[A-Z0-9_]+):-(?P<default>[^}]*)\}$")


def control_token_refs(path: Path) -> dict[str, tuple[str, str]]:
    """서비스 → (변수 이름, default). 상수 값은 (값, 값) 으로 본다."""
    refs: dict[str, tuple[str, str]] = {}
    for name, service in services(path).items():
        raw = (service.get("environment") or {}).get("AAESTRO_AGENT_TOKEN")
        if raw is None:
            continue
        match = TOKEN_REF.match(str(raw))
        refs[name] = (match["var"], match["default"]) if match else (str(raw), str(raw))
    return refs


def assert_tokens_are_per_agent(path: Path) -> None:
    refs = control_token_refs(path)
    assert refs, f"{path.name}: 토큰을 선언한 에이전트 서비스를 찾지 못했다"
    # 변수가 같으면 export 하는 순간 모든 에이전트가 같은 토큰이 된다 — default 와 별개로 본다
    variables = [var for var, _ in refs.values()]
    defaults = [default for _, default in refs.values()]
    assert len(set(variables)) == len(variables), f"{path.name}: 토큰 변수가 겹친다 {refs}"
    assert len(set(defaults)) == len(defaults), f"{path.name}: 토큰 default 가 겹친다 {refs}"


@pytest.mark.parametrize(
    "path", [p for p in COMPOSE_FILES if p != SITE_COMPOSE], ids=lambda p: p.name
)
def test_agent_services_do_not_share_a_control_token(path: Path):
    """#413 — 토큰이 하나면 한 에이전트의 토큰으로 다른 에이전트의 Control API 가 열린다."""
    assert_tokens_are_per_agent(path)


def test_shared_token_variable_with_distinct_defaults_is_caught(tmp_path: Path):
    """검출력 — 변수는 같고 default 만 다른 compose 는 실패해야 한다."""
    broken = tmp_path / "compose.yaml"
    broken.write_text(
        "services:\n"
        "  a:\n    environment:\n      AAESTRO_AGENT_TOKEN: ${AAESTRO_AGENT_TOKEN:-x}\n"
        "  b:\n    environment:\n      AAESTRO_AGENT_TOKEN: ${AAESTRO_AGENT_TOKEN:-y}\n",
        "utf-8",
    )

    with pytest.raises(AssertionError, match="변수가 겹친다"):
        assert_tokens_are_per_agent(broken)


# --- 상시 사이트 (#1096) -------------------------------------------------------

SECRET_NAME = re.compile(r"PASSWORD|TOKEN|SECRET|KEY|DSN|CHECKPOINTER_URL")
# `${NAME}` · `${NAME:?msg}` · `${NAME?msg}` 만 — `:-` · `-` 기본값은 파일에 적힌 비밀값이다
VARIABLE_ONLY = re.compile(r"^\$\{[A-Z0-9_]+(:?\?[^}]*)?\}$")


def published_hosts(service: dict[str, Any]) -> list[str]:
    """서비스가 호스트에 게시하는 포트마다 바인드 주소 (없으면 빈 문자열 — 모든 인터페이스)."""
    hosts = []
    for port in service.get("ports") or []:
        if isinstance(port, dict):
            hosts.append(str(port.get("host_ip") or ""))
            continue
        # "127.0.0.1:8700:8700" · "8700:8700" · "8700" — 마지막 두 조각이 호스트 · 컨테이너 포트.
        # 보간 (`${PORT:-8700}`) 안의 ':' 는 구분자가 아니다
        parts = re.sub(r"\$\{[^}]*\}", "0", str(port)).rsplit(":", 2)
        hosts.append(parts[0] if len(parts) == 3 else "")
    return hosts


def environment_items(service: dict[str, Any]) -> list[tuple[str, str]]:
    raw = service.get("environment") or {}
    if isinstance(raw, list):
        return [(item.partition("=")[0], item.partition("=")[2]) for item in raw]
    return [(str(key), "" if value is None else str(value)) for key, value in raw.items()]


def site_problems(path: Path) -> list[str]:
    """사이트 compose 가 어긴 규칙 — 밖으로 열린 포트, 재시작 정책 누락, 적어 넣은 비밀값."""
    problems = []
    for name, service in services(path).items():
        for host in published_hosts(service):
            if host != "127.0.0.1":
                problems.append(f"{name}: port published on {host or 'all interfaces'}")
        if service.get("restart") != "unless-stopped":
            problems.append(f"{name}: restart is not unless-stopped")
        for key, value in environment_items(service):
            # 비밀값은 env_file 로만 — 변수 참조가 아닌 값은 파일에 적힌 비밀값이다
            if SECRET_NAME.search(key) and not VARIABLE_ONLY.match(value):
                problems.append(f"{name}: {key} has a literal value")
    return problems


def test_site_compose_is_local_only_restarting_and_secret_free():
    """#1096 — 호스트 포트는 127.0.0.1, 모든 서비스가 재부팅을 넘기고, 비밀값은 파일에 없다."""
    assert services(SITE_COMPOSE), "사이트 compose 에 서비스가 없다"

    assert site_problems(SITE_COMPOSE) == []


@pytest.mark.parametrize(
    ("snippet", "problem"),
    [
        ('ports: ["0.0.0.0:8700:8700"]', "port published on 0.0.0.0"),
        ('ports: ["8700:8700"]', "port published on all interfaces"),
        ("ports: [{target: 8700, published: 8700}]", "port published on all interfaces"),
        ("environment: {POSTGRES_PASSWORD: hunter2}", "POSTGRES_PASSWORD has a literal value"),
        (
            "environment: {POSTGRES_PASSWORD: '${DB_PASSWORD:-hunter2}'}",
            "POSTGRES_PASSWORD has a literal value",
        ),
        (
            "environment: {POSTGRES_PASSWORD: '${DB_PASSWORD-hunter2}'}",
            "POSTGRES_PASSWORD has a literal value",
        ),
        ('environment: ["AAESTRO_CONTROL_TOKEN=abc"]', "AAESTRO_CONTROL_TOKEN has a literal value"),
    ],
)
def test_site_guard_catches_each_violation(tmp_path: Path, snippet: str, problem: str):
    """검출력 — 규칙을 하나씩 어긴 compose 는 그 사유로 걸린다."""
    broken = tmp_path / "compose.yaml"
    broken.write_text(f"services:\n  a:\n    restart: unless-stopped\n    {snippet}\n", "utf-8")

    assert site_problems(broken) == [f"a: {problem}"]


def test_site_control_plane_reads_login_users_from_a_required_read_only_file():
    """#1101 — 계정 파일은 ro 로 붙고, 없으면 디렉토리를 만들지 않고 기동이 실패한다."""
    plane = services(SITE_COMPOSE)["control-plane"]
    env = dict(environment_items(plane))
    mounts = [m for m in plane.get("volumes") or [] if isinstance(m, dict)]
    login = [m for m in mounts if str(m.get("source", "")).endswith("/login-users")]

    assert len(login) == 1
    assert login[0]["read_only"] is True
    assert login[0]["bind"]["create_host_path"] is False
    assert env["AAESTRO_ORCHESTRATOR__LOGIN_USERS_FILE"] == login[0]["target"]


def test_site_guard_catches_a_missing_restart_policy(tmp_path: Path):
    broken = tmp_path / "compose.yaml"
    broken.write_text("services:\n  a:\n    image: x\n", "utf-8")

    assert site_problems(broken) == ["a: restart is not unless-stopped"]
