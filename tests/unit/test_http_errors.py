"""One rule for turning structured errors into HTTP status codes.

세 FastAPI 앱이 각자 매핑을 재발명해 서로 다르게 답하고 있었다 (#234) —
control plane 은 저장소 실패를 400 으로 내려 **서버 장애를 클라이언트 잘못으로**
보고했다. 05 의 사고 대응은 4xx/5xx 로 버킷을 가르므로 그 분류가 어긋나면
알림이 엉뚱한 곳으로 간다.
"""

from __future__ import annotations

import json
from http import HTTPStatus

import pytest
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from aaestro.core.errors import AaestroError, ErrorCategory, ErrorCode
from aaestro.http_errors import (
    FRAMEWORK_BODY_PARSE_DETAIL,
    request_validation_error,
    status_for,
    unroutable_problem,
)


def error(category: ErrorCategory, code: str, *, retryable: bool = False) -> AaestroError:
    return AaestroError(category=category, code=code, message="x", retryable=retryable)


@pytest.mark.parametrize(
    ("category", "code"),
    [
        (ErrorCategory.STORAGE, ErrorCode.STOR_003),
        (ErrorCategory.RUNTIME, ErrorCode.RT_002),
        (ErrorCategory.GRAPH, ErrorCode.GRAPH_002),
        (ErrorCategory.MODEL, ErrorCode.LLM_005),
        (ErrorCategory.INTERNAL, ErrorCode.INTERNAL_001),
    ],
)
def test_server_side_failures_are_5xx(category, code):
    """서버가 고쳐야 하는 실패를 4xx 로 내리면 그 결함이 4xx 버킷에 숨는다."""
    assert status_for(error(category, code)) >= HTTPStatus.INTERNAL_SERVER_ERROR


@pytest.mark.parametrize(
    ("category", "code", "expected"),
    [
        (ErrorCategory.VALIDATION, ErrorCode.VAL_001, HTTPStatus.BAD_REQUEST),
        (ErrorCategory.NOT_FOUND, ErrorCode.NF_001, HTTPStatus.NOT_FOUND),
        (ErrorCategory.FORBIDDEN, ErrorCode.A2A_004, HTTPStatus.FORBIDDEN),
        (ErrorCategory.CONFIG, ErrorCode.CFG_001, HTTPStatus.BAD_REQUEST),
    ],
)
def test_caller_fixable_failures_are_4xx(category, code, expected):
    """호출자가 고칠 수 있는 것만 4xx 다."""
    assert status_for(error(category, code)) == expected


@pytest.mark.parametrize(
    ("category", "code"),
    [
        (ErrorCategory.GRAPH, ErrorCode.GRAPH_006),
        (ErrorCategory.RUNTIME, ErrorCode.RT_010),
        (ErrorCategory.RUNTIME, ErrorCode.RT_011),
        (ErrorCategory.RUNTIME, ErrorCode.RT_012),
    ],
)
def test_a_state_conflict_is_409_even_though_its_category_is_5xx(category, code):
    """#256 — 정지한 run 재개, 겹쳐 배포, 그리고 겹친 이미지 빌드(#265). 운영자가 해소한다.

    5xx 로 답하면 조치 가능한 실수가 서버 장애 알림 버킷으로 새어 나간다.
    """
    assert status_for(error(category, code)) == HTTPStatus.CONFLICT


@pytest.mark.parametrize(
    ("category", "code"),
    [
        # 같은 카테고리의 **진짜** 서버 실패는 500 그대로여야 한다 — 과잉 4xx 화 방지
        (ErrorCategory.GRAPH, ErrorCode.GRAPH_002),
        (ErrorCategory.RUNTIME, ErrorCode.RT_001),
        (ErrorCategory.RUNTIME, ErrorCode.RT_004),
    ],
)
def test_the_conflict_mapping_does_not_leak_to_sibling_codes(category, code):
    assert status_for(error(category, code)) == HTTPStatus.INTERNAL_SERVER_ERROR


def test_a_missing_resource_is_404_regardless_of_category():
    """`NF_001` 은 어느 앱에서든 404 다 — control plane 에서만 그랬다."""
    assert status_for(error(ErrorCategory.STORAGE, ErrorCode.NF_001)) == HTTPStatus.NOT_FOUND


def test_retryable_wins_over_the_category():
    """다시 걸어보라는 신호가 카테고리보다 강하다."""
    retryable = error(ErrorCategory.NETWORK, ErrorCode.NET_002, retryable=True)

    assert status_for(retryable) == HTTPStatus.SERVICE_UNAVAILABLE


def test_an_unclassified_error_is_treated_as_server_side():
    """모르는 것을 400 으로 내리면 서버 결함이 조용히 4xx 로 샌다."""
    unknown = error(ErrorCategory.RATE_LIMIT, "SOMETHING_NEW")

    assert status_for(unknown) >= HTTPStatus.INTERNAL_SERVER_ERROR


def test_an_override_wins_over_every_shared_rule():
    """앱마다 다른 것이 의도된 경우 — 없애지 않고 한 곳에서 보이게 한다."""
    denied = error(ErrorCategory.MEMORY, ErrorCode.MEM_001)
    overrides = {ErrorCode.MEM_001: HTTPStatus.UNAUTHORIZED}

    assert status_for(denied, overrides=overrides) == HTTPStatus.UNAUTHORIZED
    assert status_for(denied) != HTTPStatus.UNAUTHORIZED, (
        "override 없이도 401 이면 override 가 무의미하다"
    )


def test_an_override_beats_a_shared_code_mapping():
    """override 는 공용 코드 매핑보다도 우선한다 — 좁은 것이 이긴다."""
    missing = error(ErrorCategory.NOT_FOUND, ErrorCode.NF_001)

    assert status_for(missing, overrides={ErrorCode.NF_001: HTTPStatus.GONE}) == HTTPStatus.GONE


class Body(BaseModel):
    name: str
    count: int


def failure(payload: dict[str, object]) -> RequestValidationError:
    try:
        Body.model_validate(payload)
    except ValidationError as err:
        return RequestValidationError(err.errors())
    raise AssertionError("expected a validation failure")


def test_request_validation_error_picks_val_001_only_when_everything_is_missing():
    assert request_validation_error(failure({})).code == ErrorCode.VAL_001
    assert request_validation_error(failure({"count": "secret-text"})).code == ErrorCode.VAL_002


def test_request_validation_error_can_always_answer_val_002():
    err = request_validation_error(failure({}), distinguish_missing=False)

    assert err.code == ErrorCode.VAL_002


def test_request_validation_error_with_no_errors_is_a_format_error():
    assert request_validation_error(RequestValidationError([])).code == ErrorCode.VAL_002


# --- 프레임워크 거절 (#462) -------------------------------------------------------------


def test_a_wrong_method_becomes_a_typed_validation_error():
    problem = unroutable_problem(StarletteHTTPException(405, headers={"Allow": "POST"}))

    assert problem is not None
    assert problem.code == ErrorCode.VAL_002


def test_the_framework_body_parse_failure_becomes_a_typed_validation_error():
    problem = unroutable_problem(StarletteHTTPException(400, detail=FRAMEWORK_BODY_PARSE_DETAIL))

    assert problem is not None
    assert problem.code == ErrorCode.VAL_002


def test_another_400_is_left_alone():
    """상태 코드만 보면 앱이 일부러 낸 400 까지 "본문을 읽지 못했다" 로 바뀐다."""
    assert unroutable_problem(StarletteHTTPException(400, detail="something else")) is None


@pytest.mark.parametrize("status_code", [401, 403, 404, 409, 500])
def test_other_statuses_are_left_to_the_default_handling(status_code):
    """404 도 여기 든다 — 코드 없는 404 가 "그 표면이 없다" 는 약속이다 (UI · CLI · runtime)."""
    assert unroutable_problem(StarletteHTTPException(status_code)) is None


# --- ErrorBoundary (#980) ---------------------------------------------------

SECRET = "secret-value-980"


def _scope(path: str = "/boom") -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"t")],
        "client": ("127.0.0.1", 1),
        "server": ("t", 80),
    }


def _app(error: BaseException, *, started: bool = False, **kwargs):
    """`/boom/{item}` 가 `error` 를 던지는 앱 — `started` 면 응답 머리를 보낸 뒤에 던진다."""
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse

    from aaestro.http_errors import ErrorBoundary

    app = FastAPI()
    app.add_middleware(ErrorBoundary, event="unhandled exception in test", message="m", **kwargs)

    async def body():
        yield b"partial"
        raise error

    @app.get("/boom/{item}")
    async def boom(item: str):
        if started:
            return StreamingResponse(body())
        raise error

    return app


async def _call(app, path: str = "/boom/caller-value") -> list[dict]:
    """ASGI 로 직접 부른다 — 앱이 예외를 올리면 여기서 터진다. 보낸 메시지를 돌려준다."""
    sent: list[dict] = []
    done = False

    async def receive():
        nonlocal done
        if done:  # 스트림의 끊김 감시가 기다리는 자리 — 응답이 끝나면 취소된다
            import anyio

            await anyio.sleep_forever()
        done = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(_scope(path), receive, send)
    return sent


async def test_boundary_answers_typed_500_before_the_response_starts_and_does_not_reraise(caplog):
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        sent = await _call(_app(RuntimeError(SECRET), agent="planner"))  # 올라오면 여기서 터진다

    assert sent[0]["status"] == 500
    body = json.loads(sent[1]["body"])
    assert body["code"] == "INTERNAL_001"
    assert body["agent"] == "planner"
    assert body["details"] == {"cause": "RuntimeError"}
    (line,) = logs
    assert line["event"] == "unhandled exception in test"
    assert line["log_level"] == "error"
    assert line["path"] == "/boom/{item}"  # 받은 경로가 아니라 라우트 템플릿
    assert line["agent"] == "planner"
    assert "exc_info" not in line
    for seen in (str(logs), str(sent), caplog.text):
        assert SECRET not in seen
        assert "caller-value" not in seen
    assert "Traceback" not in caplog.text


async def test_boundary_renders_with_the_app_error_shape():
    from fastapi.responses import JSONResponse

    def render(problem: AaestroError) -> JSONResponse:
        return JSONResponse(status_code=500, content={"error": problem.payload().model_dump()})

    sent = await _call(_app(RuntimeError(SECRET), render=render))

    assert json.loads(sent[1]["body"])["error"]["code"] == "INTERNAL_001"


async def test_boundary_reraises_after_the_response_started_with_a_warning_not_internal_001():
    """500 을 보낼 수 없다 — 다시 올리되 (서버가 연결을 끊는다) 내부 오류로 기록하지 않는다."""
    from structlog.testing import capture_logs

    with capture_logs() as logs, pytest.raises(RuntimeError):
        await _call(_app(RuntimeError(SECRET), started=True))

    (line,) = logs
    assert line["event"] == "response aborted after it started"
    assert line["log_level"] == "warning"
    assert line["cause"] == "RuntimeError"
    assert line["path"] == "/boom/{item}"
    assert "error_code" not in line
    assert SECRET not in str(logs)


async def test_boundary_names_the_original_type_of_a_handled_exception_after_the_start():
    """핸들러가 있는 예외가 스트림 도중 나면 Starlette 가 RuntimeError 로 감싼다."""
    from structlog.testing import capture_logs

    handled = AaestroError(category=ErrorCategory.INTERNAL, code="X", message=SECRET)
    app = _app(handled, started=True)

    @app.exception_handler(AaestroError)
    async def _handled(_request, _err):  # pragma: no cover - 응답 시작 뒤라 불리지 않는다
        return None

    with capture_logs() as logs, pytest.raises(RuntimeError):
        await _call(app)

    (line,) = logs
    assert line["cause"] == "AaestroError"
    assert SECRET not in str(logs)


@pytest.mark.parametrize("started", [False, True])
async def test_boundary_ends_a_client_disconnect_quietly(started):
    from starlette.requests import ClientDisconnect
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        await _call(_app(ClientDisconnect(), started=started))

    assert logs == []


async def test_boundary_leaves_non_http_scopes_alone():
    from aaestro.http_errors import ErrorBoundary

    async def lifespan(_scope, _receive, _send):
        raise RuntimeError("startup failed")

    boundary = ErrorBoundary(lifespan, event="e", message="m")

    with pytest.raises(RuntimeError):
        await boundary({"type": "lifespan"}, None, None)


def test_a_real_uvicorn_server_logs_no_traceback_for_an_unhandled_exception(caplog):
    """운영 listener 와 같이 log_config=None — uvicorn 이 남기는 stdlib 줄을 실제로 본다."""
    import logging
    import threading
    import time

    import httpx
    import uvicorn

    config = uvicorn.Config(
        _app(RuntimeError(SECRET)), host="127.0.0.1", port=0, log_config=None, lifespan="off"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    with caplog.at_level(logging.DEBUG):
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            port = server.servers[0].sockets[0].getsockname()[1]
            # 환경의 HTTP_PROXY 를 타지 않게 — loopback 서버로 곧장 간다
            with httpx.Client(trust_env=False) as client:
                response = client.get(f"http://127.0.0.1:{port}/boom/caller-value")
        finally:
            server.should_exit = True
            thread.join(timeout=10)

    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_001"
    assert "Exception in ASGI application" not in caplog.text
    assert "Traceback" not in caplog.text
    assert SECRET not in caplog.text
