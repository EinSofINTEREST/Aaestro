"""Control Plane client for the CLI.

CLI 가 다른 프로세스의 run 을 조작하는 창구 (#102). 연결 실패를 그대로
노출하지 않는다 — 운영자가 보는 것은 ``ConnectionRefusedError`` 가 아니라
"어디에 무엇을 기대했는데 닿지 않았다" 여야 한다.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import httpx

from aaestro.core.agent import CONTROL_OVERHEAD_S, DEFAULT_TASK_TIMEOUT_S
from aaestro.core.errors import (
    AaestroError,
    ErrorCategory,
    ErrorCode,
    raise_detached,
    require_encodable,
)
from aaestro.core.startup import bearer_headers
from aaestro.memory.client import DEFAULT_TIMEOUT_S as MEMORY_RELAY_WAIT_S
from aaestro.runtime.control import NOT_A_SEGMENT, is_path_segment

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

DEFAULT_CONTROL_URL = "http://127.0.0.1:8700"
CONTROL_TOKEN_ENV = "AAESTRO_CONTROL_TOKEN"  # noqa: S105 — 키 이름이지 값이 아니다
DEFAULT_TIMEOUT_S = 10.0
MEMORY_TIMEOUT_S = MEMORY_RELAY_WAIT_S + DEFAULT_TIMEOUT_S
"""메모리 중계 요청의 대기 — 중계의 Memory Service 대기 상한에 control plane 몫을 더한다 (#1238).
기본값으로 끊으면 중계가 받아 낸 성공을 CLI 가 연결 실패로 본다."""


def _checked_base(base: str) -> str:
    """주소가 평범한 http(s) URL 인지 — 아니면 ``CFG_001`` (받은 값은 싣지 않는다).

    userinfo 는 BasicAuth 로 운영자 Bearer 를 덮고 에러로도 새며, query · fragment 는 뒤에 붙인
    경로를 삼킨다. 경로 접두만 받는다 (memory/client.py `admin_url` 과 같은 결).
    """
    try:
        parsed = httpx.URL(base)
    # 메시지가 입력 URL 을 되비추므로 체인을 끊는다
    except httpx.InvalidURL:
        raise_detached(_bad_control_url())
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.host
        or parsed.userinfo
        or "?" in base
        or "#" in base
    ):
        raise _bad_control_url()
    return base


def _bad_control_url() -> AaestroError:
    return AaestroError(
        category=ErrorCategory.CONFIG,
        code=ErrorCode.CFG_001,
        message="control plane url is not a plain http(s) url",
        details={"field": "control_url"},
    )


def unreachable(url: str, err: Exception) -> AaestroError:
    """Control Plane 에 닿지 못함 — 연결 거부를 그대로 보여주지 않는다."""
    return AaestroError(
        category=ErrorCategory.NETWORK,
        code=ErrorCode.NET_001,
        message=f"control plane is unreachable at {url}",
        retryable=True,
        details={"url": url, "cause": type(err).__name__},
    )


def _failed(
    url: str, response: httpx.Response, *, run_scoped: bool, server_details: bool = False
) -> AaestroError:
    """서비스가 돌려준 실패를 구조화 에러로.

    404 를 무조건 "unknown run" 으로 읽지 않는다: 목록 조회에는 run id 가
    없으므로, 그 404 는 **엔드포인트가 없다**는 뜻이다 (버전이 안 맞는 Control
    Plane). 둘을 뭉개면 운영자가 없는 run 을 찾아 헤맨다.
    """
    # `status` 가 아니라 `http_status` 다 — CLI 출력의 `status` 는 명령의 결과(failed)이고,
    # 세부가 같은 키를 쓰면 "failed" 가 "400" 으로 덮여 스크립트가 분기하지 못한다
    details = {"url": url, "http_status": str(response.status_code)}
    if response.status_code == httpx.codes.NOT_FOUND and run_scoped:
        return AaestroError(
            category=ErrorCategory.NOT_FOUND,
            code=ErrorCode.NF_001,
            message="unknown run",
            details=details,
        )
    category, code = _server_code(response)
    if server_details:
        # 서버 세부를 먼저 — 같은 키(`url`)를 서버가 덮지 못하게
        details = {**_server_details(response), **details}
    return AaestroError(
        category=category,
        code=code,
        message=_detail(response),
        details=details,
        retryable=_server_retryable(response),
    )


def _server_retryable(response: httpx.Response) -> bool:
    """서버가 에러 봉투에 실은 불리언 retryable — 없거나 불리언이 아니면 False."""
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, dict) and error.get("retryable") is True


def _server_details(response: httpx.Response) -> dict[str, Any]:
    """서버가 에러 봉투에 실은 details — 봉투가 아니면 빈 dict."""
    try:
        body = response.json()
    except ValueError:
        return {}
    error = body.get("error") if isinstance(body, dict) else None
    found = error.get("details") if isinstance(error, dict) else None
    return dict(found) if isinstance(found, dict) else {}


def _server_code(response: httpx.Response) -> tuple[ErrorCategory, str]:
    """서버가 준 카테고리와 코드를 그대로 옮긴다.

    전부 한 코드로 뭉개면 운영자는 "빌드가 이미 진행 중(RT_011)" 과 "재료가 규약 위반
    (VAL_002)" 을 구분하지 못한다 — 둘의 조치는 정반대다. 본문이 구조화 에러가 아니면
    (버전이 다른 control plane, 프록시 페이지) 이전과 같은 일반 실패로 둔다.
    """
    fallback = (ErrorCategory.RUNTIME, str(ErrorCode.GRAPH_001))
    try:
        body = response.json()
    except ValueError:
        return fallback
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict) or not isinstance(error.get("code"), str):
        return fallback
    try:
        category = ErrorCategory(str(error.get("category")))
    except ValueError:
        category = ErrorCategory.RUNTIME
    return category, error["code"]


def _detail(response: httpx.Response) -> str:
    """응답 본문에서 사람이 읽을 사유를 꺼낸다."""
    try:
        body = response.json()
    except ValueError:
        return response.text or "control plane request failed"
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str):
            return message
    if response.status_code == httpx.codes.NOT_IMPLEMENTED and body == {"status": "unsupported"}:
        return "the agent's executor does not support steer"
    return "control plane request failed"


# task 생략 시 서버: 레플리카 조회 2회 (runtime.tasks.REPLICA_QUERY_TIMEOUT_S 3초) + steer POST
# (runtime.control.DEFAULT_STEER_TIMEOUT_S 10초) + 여유 5초 — runtime import 를 피해 숫자로 둔다
STEER_REQUEST_TIMEOUT_S = 21.0


class ControlClient:
    """Talks to the Control Plane over HTTP.

    Control Plane 과 대화하는 클라이언트.
    """

    def __init__(
        self,
        base_url: str = DEFAULT_CONTROL_URL,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        token: str | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._timeout_s = timeout_s
        # 값을 속성에 그대로 두지 않는다 — repr/로그로 새는 경로를 하나 줄인다
        self._headers = bearer_headers(token) if token else None

    def _request(
        self,
        method: str,
        path: str,
        *,
        run_scoped: bool = True,
        body: dict[str, Any] | None = None,
        server_details: bool = False,
        timeout_s: float | None = None,
    ) -> Any:
        """요청 한 건 — 연결 실패와 서비스 실패를 나눠 옮긴다.

        Args:
            method: HTTP method.
            path: Request path.
            run_scoped: Whether a 404 means "that run does not exist" — 목록
                조회는 False 다 (그 404 는 엔드포인트 부재를 뜻한다).
            server_details: 서버가 실은 details 를 에러에 옮길지 — 사유가 details 에 있는
                조작(steer 의 실행 중 노드 목록)만 켠다.
            timeout_s: 이 요청의 대기 상한 — 없으면 클라이언트 기본값.
        """
        url = f"{_checked_base(self._base)}{path}"
        timeout = self._timeout_s if timeout_s is None else timeout_s
        if body is not None:
            # YAML 의 날짜 · .nan 같은 값은 httpx 에서 traceback 이 된다 — 보내기 전에 구조화한다
            require_encodable(
                body, message="request body cannot be sent as json", details={"url": url}
            )
        try:
            # 본문이 없는 요청에 `json=None` 을 넘기면 httpx 가 리터럴 null 을 싣는다
            if body is None:
                response = httpx.request(method, url, timeout=timeout, headers=self._headers)
            else:
                response = httpx.request(
                    method, url, timeout=timeout, headers=self._headers, json=body
                )
        except httpx.HTTPError as err:
            raise unreachable(self._base, err) from err

        if response.status_code >= httpx.codes.BAD_REQUEST:
            raise _failed(url, response, run_scoped=run_scoped, server_details=server_details)
        return response.json()

    def list_runs(self, *, mode: str | None = None) -> Sequence[dict[str, Any]]:
        """진행 중 run 목록 — mode 로 좁힐 수 있다."""
        query = f"?mode={mode}" if mode else ""
        listed: list[dict[str, Any]] = self._request("GET", f"/v1/runs{query}", run_scoped=False)
        return listed

    def submit_run(
        self,
        deployment_id: str,
        initial_state: dict[str, Any],
        *,
        mode: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """배포에 run 을 낸다 — 주소는 control plane 이 안다 (#244). 즉시 돌아온다."""
        result: dict[str, Any] = self._request(
            "POST",
            "/v1/runs",
            run_scoped=False,
            body={
                "deployment_id": deployment_id,
                "input": initial_state,
                "mode": mode,
                "run_id": run_id,
            },
        )
        return result

    def get_run(self, run_id: str) -> dict[str, Any]:
        """run 하나의 상태."""
        found: dict[str, Any] = self._request("GET", f"/v1/runs/{run_id}")
        return found

    def create_agent(self, document: Mapping[str, Any]) -> dict[str, Any]:
        """새 에이전트 선언 — 키는 control plane 이 발급한다 (#1133). ``{"name", "path"}``."""
        return self._create("agents", document)

    def create_graph(self, document: Mapping[str, Any]) -> dict[str, Any]:
        """새 그래프 선언 — 키는 control plane 이 발급한다 (#1133)."""
        return self._create("graphs", document)

    def _create(self, kind: str, document: Mapping[str, Any]) -> dict[str, Any]:
        created: dict[str, Any] = self._request(
            "POST", f"/v1/{kind}", run_scoped=False, body=dict(document)
        )
        return created

    def push_materials(self, agent: str, files: Mapping[str, str]) -> dict[str, Any]:
        """에이전트 현재 버전의 빌드 재료를 올린다 (#264). 같은 내용이면 그대로 돌아온다."""
        stored: dict[str, Any] = self._request(
            "PUT", f"/v1/agents/{agent}/materials", run_scoped=False, body={"files": dict(files)}
        )
        return stored

    def build_image(self, agent: str) -> dict[str, Any]:
        """빌드를 제출한다 — 즉시 돌아온다 (#265). 진행은 `image_status` 로 본다."""
        started: dict[str, Any] = self._request(
            "POST", f"/v1/agents/{agent}/image", run_scoped=False
        )
        return started

    def image_status(self, agent: str) -> dict[str, Any]:
        """현재 버전의 빌드 기록 — 굽힌 적 없으면 `status` 가 None 이다."""
        found: dict[str, Any] = self._request("GET", f"/v1/agents/{agent}/image", run_scoped=False)
        return found

    def drain(self, run_id: str) -> dict[str, Any]:
        """drain 을 요청한다 — 정지는 구동 프로세스가 iteration 경계에서 한다."""
        result: dict[str, Any] = self._request("POST", f"/v1/runs/{run_id}/drain")
        return result

    def resume(self, run_id: str) -> dict[str, Any]:
        """halted run 을 재개한다 — 구동 프로세스만 응답할 수 있다."""
        result: dict[str, Any] = self._request("POST", f"/v1/runs/{run_id}/resume")
        return result

    def checkpoints(self, run_id: str, *, iteration: int | None = None) -> Sequence[dict[str, Any]]:
        """run 의 노드 경계 checkpoint — 최신순 (#365). service 는 iteration 하나를 고를 수 있다."""
        query = "" if iteration is None else f"?iteration={iteration}"
        listed: list[dict[str, Any]] = self._request("GET", f"/v1/runs/{run_id}/checkpoints{query}")
        return listed

    def fork(
        self,
        run_id: str,
        checkpoint: str,
        *,
        state_patch: dict[str, Any] | None = None,
        new_run_id: str | None = None,
        iteration: int | None = None,
        inherit_run_memory: bool = False,
    ) -> dict[str, Any]:
        """checkpoint 에서 state 를 고쳐 새 run 으로 돌린다 (#365). 즉시 돌아온다."""
        # fork 의 404 는 둘이다 (모르는 run / 모르는 checkpoint) — 서버의 사유를 그대로 옮긴다
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/runs/{run_id}/fork",
            run_scoped=False,
            body={
                "checkpoint": checkpoint,
                "state_patch": state_patch or {},
                "run_id": new_run_id,
                "iteration": iteration,
                "inherit_run_memory": inherit_run_memory,
            },
        )
        return result

    def steer(
        self, run_id: str, text: str, *, node: str | None = None, by: str | None = None
    ) -> dict[str, Any]:
        """진행 중 run 에 운영자 지시를 대기시킨다 — 접수이지 반영이 아니다 (#364)."""
        body: dict[str, Any] = {"text": text}
        # 생략한 값은 싣지 않는다 — null 을 보내면 서버 기본값(`by`)을 덮는다
        if node is not None:
            body["node"] = node
        if by is not None:
            body["by"] = by
        # steer 의 404 는 셋이다 (모르는 run / 진행 중 태스크 없음 / 그 노드가 실행 중 아님) —
        # "unknown run" 으로 뭉개면 있는 run 을 없다고 답한다. 서버의 사유를 그대로 옮긴다
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/runs/{run_id}/steer",
            run_scoped=False,
            body=body,
            server_details=True,
        )
        return result

    def gate(self, run_id: str) -> dict[str, Any]:
        """결정을 기다리는 게이트와 state 미리보기 (#362)."""
        # 404 는 "run 이 없다" 만이 아니라 "기다리는 게이트가 없다" 도 뜻한다 — 서버의 사유를 옮긴다
        result: dict[str, Any] = self._request(
            "GET", f"/v1/runs/{run_id}/gate", run_scoped=False, server_details=True
        )
        return result

    def decide(
        self,
        run_id: str,
        gate_id: str,
        verdict: str,
        *,
        by: str,
        reason: str = "",
        state_patch: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """게이트에 결정을 기록한다 — 접수이고 run 은 이어서 구동된다 (#362)."""
        body: dict[str, Any] = {"gate_id": gate_id, "verdict": verdict, "by": by}
        # 생략한 값은 싣지 않는다 — 서버가 빈 사유 · patch 없음으로 읽는다
        if reason:
            body["reason"] = reason
        if state_patch is not None:
            body["state_patch"] = dict(state_patch)
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/runs/{run_id}/decisions",
            run_scoped=False,
            body=body,
            server_details=True,
        )
        return result

    def invoke_agent(
        self,
        agent: str,
        task_input: dict[str, Any],
        *,
        config: dict[str, Any] | None = None,
        deployment: str | None = None,
    ) -> dict[str, Any]:
        """direct 태스크를 동기 실행한다 (#750) — 결과가 돌아올 때까지 기다린다.

        ``deployment`` 는 같은 에이전트를 여러 배포가 띄울 때 고르는 배포다 (#476).
        """
        body: dict[str, Any] = {"input": task_input}
        if config:
            body["config"] = config
        # 기본 상한 (10초) 으로는 태스크를 못 기다린다. control plane 이 에이전트를 태스크 timeout +
        # CONTROL_OVERHEAD_S 까지 기다리므로, 그보다 늦게 포기해야 그 typed 에러 (NET_002) 를 받는다
        wait_s = (config or {}).get("timeout_s", DEFAULT_TASK_TIMEOUT_S) + 2 * CONTROL_OVERHEAD_S
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/agents/{agent}/invoke"
            + ("" if deployment is None else f"?{urlencode({'deployment': deployment})}"),
            run_scoped=False,
            body=body,
            server_details=True,
            timeout_s=wait_s,
        )
        return result

    def agent_tasks(
        self, agent: str | None = None, *, deployment: str | None = None
    ) -> dict[str, Any]:
        """진행 중 태스크 조회 — 에이전트를 생략하면 배포된 전부 (#938)."""
        path = "/v1/tasks" if agent is None else f"/v1/agents/{agent}/tasks"
        result: dict[str, Any] = self._request(
            "GET", path + _deployment_query(deployment), run_scoped=False, server_details=True
        )
        return result

    def steer_agent(
        self,
        agent: str,
        text: str,
        *,
        task: str | None = None,
        by: str | None = None,
        deployment: str | None = None,
    ) -> dict[str, Any]:
        """에이전트의 진행 중 태스크 하나에 지시를 대기시킨다 — 접수이지 반영이 아니다 (#938)."""
        body: dict[str, Any] = {"text": text}
        # 생략한 값은 싣지 않는다 — null 을 보내면 서버 기본값(`by`)을 덮는다
        if task is not None:
            body["task"] = task
        if by is not None:
            body["by"] = by
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/agents/{agent}/steer" + _deployment_query(deployment),
            run_scoped=False,
            body=body,
            timeout_s=STEER_REQUEST_TIMEOUT_S,
            server_details=True,
        )
        return result

    def agent_steer_status(
        self, agent: str, steer_id: str, *, deployment: str | None = None
    ) -> dict[str, Any]:
        """개입 레코드 — 일부 레플리카가 답하지 않았으면 ``record`` 는 null (모름) 이다 (#938)."""
        result: dict[str, Any] = self._request(
            "GET",
            f"/v1/agents/{agent}/steers/{steer_id}" + _deployment_query(deployment),
            run_scoped=False,
            server_details=True,
        )
        return result

    def create_invite(self, *, ttl_s: int) -> dict[str, Any]:
        """초대 코드 하나를 발급한다 (#1105) — 코드 원문은 이 응답에만 있다."""
        result: dict[str, Any] = self._request(
            "POST", "/v1/invites", run_scoped=False, body={"ttl_s": ttl_s}, server_details=True
        )
        return result

    def list_invites(self) -> dict[str, Any]:
        result: dict[str, Any] = self._request("GET", "/v1/invites", run_scoped=False)
        return result

    def revoke_invite(self, invite_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/invites/{_segment(invite_id, field='invite_id')}/revoke",
            run_scoped=False,
            server_details=True,
        )
        return result

    def list_pending_grants(self) -> dict[str, Any]:
        """승인을 기다리는 부여 목록 (#1207)."""
        result: dict[str, Any] = self._request("GET", "/v1/access/pending-grants", run_scoped=False)
        return result

    def approve_grant(self, rule_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/access/rules/{_segment(rule_id, field='rule_id')}/approve",
            run_scoped=False,
            server_details=True,
        )
        return result

    def reject_grant(self, rule_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._request(
            "DELETE",
            f"/v1/access/rules/{_segment(rule_id, field='rule_id')}",
            run_scoped=False,
            server_details=True,
        )
        return result

    def list_accounts(self) -> dict[str, Any]:
        result: dict[str, Any] = self._request("GET", "/v1/accounts", run_scoped=False)
        return result

    def set_account_active(self, name: str, *, active: bool) -> dict[str, Any]:
        """가입 계정을 활성 · 비활성으로 — 비활성화는 그 사용자의 세션을 끝낸다 (#1105)."""
        action = "activate" if active else "deactivate"
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/accounts/{_segment(name, field='name')}/{action}",
            run_scoped=False,
            server_details=True,
        )
        return result

    def tombstone_memory(self, entry_id: str, action: str, *, reason: str) -> dict[str, Any]:
        """메모리 항목 하나를 비활성화 · 복원한다 (#1238) — ``action`` 은 deactivate | restore."""
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/memory/entries/{_segment(entry_id, field='entry_id')}/{action}",
            run_scoped=False,
            body={"reason": reason},
            server_details=True,
            timeout_s=MEMORY_TIMEOUT_S,
        )
        return result

    def delete_memory(self, entry_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._request(
            "DELETE",
            f"/v1/memory/entries/{_segment(entry_id, field='entry_id')}",
            run_scoped=False,
            server_details=True,
            timeout_s=MEMORY_TIMEOUT_S,
        )
        return result

    def preview_curation(self, space: str) -> dict[str, Any]:
        """space 하나의 정리 회차를 기록 없이 미리 본다 (#1238)."""
        result: dict[str, Any] = self._request(
            "POST",
            "/v1/memory/curation/preview",
            run_scoped=False,
            body={"space": space},
            server_details=True,
            timeout_s=MEMORY_TIMEOUT_S,
        )
        return result

    def create_session(self, target: dict[str, Any]) -> dict[str, Any]:
        """대화 세션 하나를 연다 (#1168) — 대상 검증은 서버가 한다."""
        result: dict[str, Any] = self._request(
            "POST", "/v1/sessions", run_scoped=False, body={"target": target}, server_details=True
        )
        return result

    def list_sessions(self, *, status: str | None = None) -> dict[str, Any]:
        query = "" if status is None else f"?{urlencode({'status': status})}"
        result: dict[str, Any] = self._request(
            "GET", f"/v1/sessions{query}", run_scoped=False, server_details=True
        )
        return result

    def get_session(self, session_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._request(
            "GET",
            f"/v1/sessions/{_segment(session_id, field='session_id')}",
            run_scoped=False,
            server_details=True,
        )
        return result

    def send_session_message(
        self,
        session_id: str,
        text: str,
        *,
        followup: str = "new_run",
        message_id: str | None = None,
        by: str | None = None,
    ) -> dict[str, Any]:
        """세션에 메시지 하나를 보낸다 — 접수 (202) 이고 결과는 run 이 정한다."""
        body: dict[str, Any] = {"text": text, "followup": followup}
        # 생략한 값은 싣지 않는다 — null 을 보내면 서버 기본값(`by`)을 덮는다
        if message_id is not None:
            body["message_id"] = message_id
        if by is not None:
            body["by"] = by
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/sessions/{_segment(session_id, field='session_id')}/messages",
            run_scoped=False,
            body=body,
            server_details=True,
        )
        return result

    def close_session(self, session_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._request(
            "POST",
            f"/v1/sessions/{_segment(session_id, field='session_id')}/close",
            run_scoped=False,
            server_details=True,
        )
        return result


def _segment(value: str, *, field: str) -> str:
    """경로 segment 하나로 인코딩한다 — `.` · `..` 는 httpx 가 접으므로 보내지 않는다."""
    if not is_path_segment(value):
        raise AaestroError(
            category=ErrorCategory.VALIDATION,
            code=ErrorCode.VAL_002,
            message="path identifier is not a single segment",
            details={"field": field, "reason": NOT_A_SEGMENT},
        )
    return quote(value, safe="")


def _deployment_query(deployment: str | None) -> str:
    return "" if deployment is None else f"?{urlencode({'deployment': deployment})}"


__all__ = [
    "CONTROL_TOKEN_ENV",
    "DEFAULT_CONTROL_URL",
    "ControlClient",
    "unreachable",
]
