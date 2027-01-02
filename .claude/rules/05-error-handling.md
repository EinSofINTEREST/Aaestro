# Error Handling and Monitoring Rules

## Error Handling Principles

### Core Principles

1. **Fail Gracefully**
   - 태스크 실패가 데몬/오케스트레이터를 죽이지 않는다 — 최상위 핸들러에서 수습
   - HTTP 앱의 최상위는 ASGI 경계 하나 (`http_errors.ErrorBoundary`, #980) 다 — 응답 시작 전 예외는
     typed 500 `INTERNAL_001` 로 끝내고 다시 올리지 않는다 (서버 로그에 traceback · 예외 문자열 없음).
     응답 시작 뒤 예외는 500 을 보낼 수 없으므로 WARN `response aborted after it started` 를 남기고
     다시 올린다 (연결은 서버가 끊는다) — 그러면 서버 (uvicorn) 가 ERROR `Exception in ASGI application` 과
     예외 메시지가 실린 traceback 을 남긴다. 진단용으로 일부러 둔다 (#980 결정) — 이 경로의 방어선은
     예외 메시지에 받은 값을 넣지 않는다는 규칙이다. 호출자가 먼저 끊은 것 (`ClientDisconnect`) 은 조용히 끝낸다
   - 에이전트 실패가 graph state 를 오염시키지 않는다 — checkpoint 경계에서 격리
   - 에러를 삼키지 않는다 — 처리하거나 전파하거나, 둘 중 하나

2. **Error Context**
   - 예외는 `raise ... from err` 로 원인 체인 보존 — 예외: 원인이 모델로 가는 경계 (A2A 호출자 쪽,
     03 Protocol Error Mapping) 는 URL 이 든 SDK 클라이언트 예외를 두지 않고 정리된 사유만 남긴다 (#792).
     예외 둘: 원인 예외의 문자열이 거절된 입력 값 (파일 바이트 · 경로 · pydantic 입력 값 · 템플릿 본문) 을
     되비추면 `core.errors.raise_detached` 로 `__cause__` 와 `__context__` 를 함께 끊는다 — `from None` 은
     `__context__` 를 남긴다 (#1125). 사유는 code · message · details 에 옮긴다
   - 관련 정보 포함 (agent, task_id, run_id, tool, mcp_server 등)

3. **Typed Errors**
   - 카테고리 기반 처리(재시도/라우팅/알림)가 가능하도록 구조화 에러 사용
   - 기계 판독 가능한 error code 포함

## The `AaestroError` Type

```python
class ErrorCategory(StrEnum):
    # Temporary — retry 가능
    NETWORK = "network"
    TIMEOUT = "timeout"
    RATE_LIMIT = "rate_limit"

    # Permanent — retry 무의미
    VALIDATION = "validation"
    NOT_FOUND = "not_found"
    FORBIDDEN = "forbidden"

    # Protocol
    A2A = "a2a"
    MCP = "mcp"

    # Model
    MODEL = "model"
    DECISION = "decision"      # 결정 모델 provider (01 Decision Models)

    # System
    RUNTIME = "runtime"        # 컨테이너/Docker
    GRAPH = "graph"            # 토폴로지/state
    MODULE = "module"          # skillset/promptset/memoryset/registry
    MEMORY = "memory"          # Memory Service / 인덱스
    STORAGE = "storage"
    CONFIG = "config"
    INTERNAL = "internal"


class AaestroError(Exception):
    """시스템 전반의 구조화 에러 타입."""

    def __init__(
        self,
        category: ErrorCategory,
        code: str,
        message: str,
        *,
        agent: str | None = None,
        task_id: str | None = None,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"[{category}:{code}] {message}")
        self.category = category
        self.code = code
        self.message = message
        self.agent = agent
        self.task_id = task_id
        self.retryable = retryable
        self.details = details or {}

    def payload(self) -> AaestroErrorPayload:
        """TaskResult / API 응답에 실리는 직렬화 표현."""
        ...
```

- 원인 예외는 `raise AaestroError(...) from err` 로 연결 — `err` 필드 별도 보관 불필요
- 에러 매칭은 `except AaestroError as e: if e.category is ...` 또는 code 비교로

## Layer Rules — When to Use `AaestroError` vs Plain Exceptions

모든 에러 생성을 일률적으로 구조화하지 않고, 레이어별 규칙을 분리한다.

### MUST — `AaestroError` 로 변환해야 하는 boundary

재시도/라우팅/알림 전략이 카테고리·코드에 의존하는 경계에서는 반드시 `AaestroError` 로
변환해 전파한다.

| Boundary | Categories |
|---|---|
| `runtime/` 의 컨테이너 제어 결과 (start/stop/health) | `RUNTIME`, `TIMEOUT` |
| `runtime/control.py` 의 Agent Control API 호출 결과 | `NETWORK`, `TIMEOUT`, `RUNTIME` |
| `protocols/a2a/` 의 원격 호출 결과 | `A2A`, `NETWORK`, `TIMEOUT` |
| `protocols/mcp/` 의 세션/tool 호출 결과 | `MCP`, `TIMEOUT` |
| `agentd/executor.py` 의 모델 호출 결과 | `MODEL`, `RATE_LIMIT`, `TIMEOUT`, `NETWORK` |
| `decision/providers/` 의 결정 호출 결과 | `DECISION`, `RATE_LIMIT`, `TIMEOUT` (+ 이그레스 프록시 자신의 거절 — `FORBIDDEN` / `NETWORK`, ACC_001 · ACC_002) |
| `orchestrator/` 의 node 실행/state 병합 결과 | `GRAPH` |
| `modules/registry.py` 의 ref 해석/로드 결과 | `MODULE`, `CONFIG` |
| `orchestrator/checkpoint.py` 의 저장/복원 결과 | `STORAGE` |
| `memory/` 의 append/search/recall 결과 | `MEMORY`, `STORAGE` (+ 레지스트리 판정 불가 — `NETWORK`, ACC_002) |

### MAY — plain exception 유지가 적절한 레이어

- **순수 유틸/헬퍼 함수**: `ValueError`, `KeyError` 등 표준 예외로 충분.
  boundary 를 통과할 때 상위에서 변환된다
- **pydantic 검증**: `ValidationError` 그대로 두고, boundary(배포 검증, API 입력)에서
  `VALIDATION` 카테고리로 변환
- **skill 구현 내부**: skill 은 도메인 예외를 그대로 던진다 —
  agentd 의 tool 실행 boundary 가 skillset tool 은 `SKILL_001`, MCP tool 은
  `MCP_003` 으로 변환·기록

### 예시 — boundary 변환 패턴

```python
# protocols/mcp/client.py (boundary — AaestroError 로 변환)
async def call_tool(self, name: str, args: dict[str, Any]) -> ToolResult:
    try:
        return await self._session.call_tool(name, args)
    except McpError as err:
        raise AaestroError(
            category=ErrorCategory.MCP,
            code="MCP_003",
            message=f"tool call failed: {name}",
            agent=self.agent_name,
            retryable=False,
        ) from err
    except ConnectionError as err:
        raise AaestroError(
            category=ErrorCategory.MCP,
            code="MCP_004",
            message="mcp transport disconnected",
            agent=self.agent_name,
            retryable=True,
        ) from err
```

## Error Codes

시스템 전반에서 일관된 코드를 사용한다:

```
NET_001: Connection refused / DNS 실패 — 이그레스 프록시의 CONNECT 목적지 · 원격 MCP · 평문 provider 의 해석 실패 (원격 MCP 는 인코딩할 수 없는 호스트 이름 포함, #1249) 와 CONNECT 목적지 · provider · 원격 MCP 의 연결 실패 (HTTP 502, retryable) 포함
NET_002: Connection timeout
TO_001:  Task timeout (TaskConfig.timeout_s 초과)
TO_002:  Tool timeout
TO_003:  Node timeout (orchestrator 기준)
TO_004:  Decision timeout (decision.timeout_s 초과)

LLM_001: Provider rate limited
LLM_002: Context length exceeded
LLM_003: Provider server error
LLM_004: Invalid/unparseable model response / 출력 토큰 상한에서 잘린 응답 (retryable=False)
LLM_005: Max turns exceeded

A2A_001: Task 제출 실패 — 시작 전임이 확인된 거절만 (retryable). 시작 여부를 알 수 없는 끊김 (종결 상태 없이 끝난 응답 · 스트림 도중 네트워크 · 호출 timeout · 프레임 해석 실패) 은 A2A_003 (`details.cutoff`, circuit breaker 가 센다)
A2A_002: Peer 도달 불가 — 전송 전의 일시 장애 (연결 · AgentCard 의 5xx · 408 · 429 · 스트림 열기 전 408 · 429 · 503 · 연결 전 errno — ECONNREFUSED · EHOSTUNREACH · ENETUNREACH · DNS 실패 — 앞의 둘은 연결 뒤에도 드물게 날 수 있으나 감수한다) 만 (retryable). 영구 오류 (404 등 4xx · 해석할 수 없는 카드) 는 A2A_003 (cutoff 없음)
A2A_003: Task 거부/실패 (callee 측) — 전송 전 caller 측 영구 오류 (AgentCard 4xx · 해석할 수 없는 카드, `details.cutoff` 없음) 도 이 코드
A2A_004: Connection allowlist 위반
A2A_005: 호출 깊이 초과

MCP_001: 서버 기동/initialize 실패
MCP_002: Tool 미존재
MCP_003: Tool 실행 실패
MCP_004: Transport 단절

SKILL_001: Skillset tool 실행 실패 (category: module — skill 도메인 예외 wrapping.
           timeout 은 TO_002 사용)

DEC_001: 결정 provider 호출 실패 (네트워크/서버 오류 · 어댑터가 바꾸지 못한 예외 포함) — retryable
DEC_002: 결정 provider rate limited (category: rate_limit) — retryable
DEC_003: 질문/state 가 provider 한도 초과 (입력 길이, 보기·등급 수) — 영구
DEC_004: 응답이 선언한 값 집합 밖이거나 파싱 불가 — 영구 (provider 어댑터 boundary 가 변환)
         결정 호출의 timeout 은 TO_004. 쓰임 안에서는 DEC_*/TO_004 와 이그레스 프록시 자신의 거절
         (ACC_001 · ACC_002 — 응답 헤더 x-aaestro-egress-error-code 로 가르고 circuit 에 세지 않는다, #595)
         모두 "unavailable" 로 취급해 원래 경로로 간다 (01 Decision Models 2) — 결정 실패가 태스크를
         실패시키지 않는다

RT_001:  컨테이너 기동 실패 / 기동 직후 · 재부착 시 격리 · 경화 불일치 (details.kind: network | hardening) /
         교체 전 옛 컨테이너 제거 실패 — 교체를 시작하지 않고 다음 backoff 에 다시 지운다 (retryable)
RT_002:  컨테이너 unhealthy / agentd Control API 의 형식 없는 4xx · 5xx (agentd 의 typed 4xx — VAL_001 · VAL_002 × 400 · 405 · 413 — 는 닫힌 집합으로 그 코드 그대로 복원, 문구는 runtime 고정, 02 API Rules 8) /
         거절 본문 상한 (`CONTROL_REFUSAL_BODY_MAX_BYTES`, 16 KiB) 을 넘는 비2xx — 복원하지 않는다 /
         해석할 수 없는 2xx 본문 · 스트림 프레임 (JSON · UTF-8 · 검증 · 깊은 중첩, retryable=False — 받은 값은 싣지 않는다, #762) /
         응답 본문 상한 (`CONTROL_RESPONSE_BODY_MAX_BYTES`, 4 MiB) 을 넘는 2xx 본문 · 스트림 프레임 — 다 읽지 않는다 (retryable=False, 받은 값 없음, #1221)
RT_003:  OOM killed
RT_004:  이미지 빌드/풀 실패
RT_005:  Drain timeout
RT_006:  그룹 리소스 quota 초과 — 기동 거부 / 사용자 deployer 의 상한 초과 (#1109 — 배포 수는 기록 전, cpu · memory 는 기동 때. 운영자는 보지 않는다)
RT_007:  불법 lifecycle 상태 전이 (프로그래밍 오류)
RT_008:  재시작 상한 초과 — Failed 전환
RT_009:  라우팅 가능한 레플리카 없음
RT_010:  이미 기동된 레플리카 — 같은 배포 안의 중복 기동 거부 / 같은 에이전트를 둘 이상의 배포가 띄우는데 direct 요청 · 옛 run 재개가 배포를 지목하지 않음 / 해체가 이 프로세스의 기동을 끊고 되감은 deploy 요청 (#907 — 이미 다른 실패로 되감는 중이면 그 실패 코드, `ready` 를 쓴 직후면 `ready`) / 저장소를 함께 쓰는 다른 control plane 의 해체가 종결 (`stopped` · `failed` · `lost`) 을 적어 `ready` 를 쓰지 못하고 되감은 deploy 요청 (#1015) / 컨테이너 이름 표 (`container_names`) 에서 이름이 이미 다른 키에 적혀 있음 — 해시 충돌이거나 넘겨받은 옛 이름 (상태 충돌, HTTP 409)
RT_011:  이미 진행 중인 이미지 빌드 — 중복 요청 거부 (상태 충돌, HTTP 409). 빌드 저장소의 임대가 가르므로
         저장소를 같이 쓰는 다른 프로세스의 빌드도 막고, 굽던 프로세스가 죽으면 임대 만료 뒤 풀린다 (#850)
RT_012:  굽지 않았거나 빌드가 실패했거나 기록의 태그가 띄울 태그와 다른 커스텀 이미지 — 배포 거부 (상태 충돌, HTTP 409)

GRAPH_001: 토폴로지 검증 실패 / 전달 예산 `reference` 를 둘 원문 저장소 (`orchestrator.state_artifact_root`) · 배포를 알 수 없음 (04 Delivery Budget, 노드 입력 · A2A 응답) /
           `approval` 노드가 있는데 checkpointer 가 영속이 아님 (`orchestrator.checkpointer: memory` 또는 run 저장소 없음 —
           배포 검증과 run 제출 · 재개 · fork 가 같은 코드, 04 Node Approval) / 결정을 이을 슬롯이 없음 (결정은 기록하지 않는다, #1001)
GRAPH_002: Node 실행 실패 (에이전트 에러 wrapping)
GRAPH_003: State schema 불일치 / 병합 실패 — superstep 병합 실패 (병렬 노드의 같은 키 쓰기, LangGraph
           `InvalidUpdateError`) 도 이 코드다. 실행과 남은 쓰기를 다시 적용하는 재개 읽기 모두 (#845).
           노드 출력 하나의 직렬화 크기가 상한 (`MAX_NODE_OUTPUT_BYTES`, 1 MiB) 을 넘어 병합하지 않은 것도 이 코드다
           (`details.kind: size` · `field` · `size_bytes` · `limit` · `node_id`, 값은 싣지 않는다, 04 Graph Rules 4, #793)
GRAPH_004: Max iterations 초과 (mission)
GRAPH_005: Service iteration 연속 실패 임계 초과 — run 정지
GRAPH_006: Run 상태가 요청한 조작과 맞지 않음 (상태 충돌, HTTP 409) — service run 재개는 `halted` 와
           소유자의 임대가 만료된 `running` 만 받는다 (임대가 살아 있는 run · draining · stopped · 다른
           재개가 먼저 가져간 run 은 이 코드, 01 Mode Rules 2). mission run 재개는 끝난 run 과 소유자의 임대가
           만료된 `running` · `draining` 만 받는다 — 같은 임대를 쓴다 (임대가 살아 있는 run 은 어느 프로세스든
           이 코드, 동시 재개는 하나만 이긴다, #723). 결정 대기 (`waiting_human`) 중인 run 의 재개도 이 코드다
           (#1000 — 결정만 잇는다). 새 제출의 run id 에 기록이 이미 있어도 이 코드다. run 이 시작한 그래프
           버전 (`RunRecord.graph_version`) 과 카탈로그의 현재 버전이 다른 재개도 임대를 가져가기 전에 이
           코드다 (#975, `details.recorded` · `current` — 버전을 기록하기 전의 기록은 대조하지 않고, 버전을
           올리지 않고 고친 그래프는 잡지 못한다). 승인 게이트의 결정도 이 코드다 (#1001) — 대기 중이 아닌 run ·
           대기 중인 것과 다른 게이트 · 이미 결정된 게이트 · 동시 결정에서 진 쪽

MOD_001: 모듈 ref 해석 실패
MOD_002: 모듈 버전/의존성 충돌 / 에이전트 ↔ promptset 조합 불일치 (노드 · `default` · `system` 템플릿 부재) /
         decision 노드에 커스텀 entrypoint 에이전트 (decide 분기가 없는 실행기 — 02 Decision Tasks 5, #913)
MOD_003: 모듈 스키마(yaml) 검증 실패 / 게시된 모듈의 파일 문제 — 선언된 템플릿 파일이 없거나
         읽히지 않거나, 문법이 틀리거나, 복잡도 상한 (바이트 · 토큰 · 표현식 깊이, `details.kind: bytes | tokens | depth`) 을 넘거나, 경계를 우회하는 구문을 쓴다 (로드 시점, 04 Promptset Rules 2) / `system` 템플릿의 변수 선언 · 빈 렌더 · 렌더 상한 (CPU · 메모리 · 렌더 길이 · 연산, `details.kind`) 에 닿는 본문 (agentd 기동, 04 Promptset Rules 6 · #756)
MOD_004: Promptset 변수 검증 실패 / 렌더 시점의 템플릿 문제 (거절되는 구문, 복잡도 상한 (바이트 · 토큰 · 표현식 깊이) 초과, 없는 필터 · 전역,
         입력이 잘리지 않은 렌더의 표현식 평가 실패 — 예외 종류 이름만 싣는다, 입력 없이도 (필수 변수만 0값으로
         다시 렌더해도) 렌더 상한 (`details.kind: cpu | memory | output | operation`) 에 닿는 본문 — #756) /
         decisionset 질문의 state 조각 불일치

MEM_001: Memory space 미선언 / access 거부 (레지스트리 판정 불가는 ACC_002, #1319)
MEM_002: Memory 저장 실패 — 저장소의 쓰기 쿼리 실패 포함. 연결 · 잠금류 일시 장애는 retryable
MEM_003: 인덱싱 실패 누적 / 재인덱싱 필요 / 임베딩 실패 (색인 · 질의 — provider 응답을 해석하지 못함 포함)
MEM_004: 조회 · 검색 실패 / 인덱스 손상 — 저장소의 읽기 쿼리 실패와 손상된 행 포함 (쓰기 실패는 MEM_002).
         연결 · 잠금류 일시 장애는 retryable, 손상된 행 · 무결성 · 프로그래밍 오류는 아니다

VAL_001: 필수 필드 누락
VAL_002: 필드 형식 오류 / 노드 `approval` 선언 위반 (`after` 노드의 게이트 이름 `<id>.approval` 과 겹치는 노드 id, `approval_timeout_s` 가
         양수 · 유한이 아니거나 `approval` 없이 선언, `on_reject` 를 `approval` 없이 · mission 그래프에 선언 (#998), 서브그래프 · decision 노드의 `approval`, 04 Node
         Approval) / 승인 결정 본문 위반 (`by` 규칙 위반, `reason` 1000자 초과 · 제어 문자, 게이트 id 형식, edit 의
         `state_patch` 가 fork 와 같은 검증을 어김) / 렌더할 수 없는 태스크 입력 — 너무 깊은 중첩, 출력할 수 없는 수,
         결과가 상한을 넘을 연산 (`details.kind: operation`), 템플릿의 글이 반복문으로 부풀어 렌더
         상한을 넘은 경우 (`details.kind: output`), 입력이 잘린 렌더에서의 표현식 실패 (04 Promptset
         Rules 2 — 값 출력이 예산을 넘는 것은 에러가 아니라 생략이다). 렌더의 시간 · 메모리 상한 초과
         (`details.kind: cpu | time | memory`, 04 Promptset Rules 2) 도 이 코드다 — 자식이 CPU 몫을
         다 쓴 `cpu` 와 메모리 초과는 결정적이라 retryable 이 아니고, CPU 를 받지 못한 채 벽시계를 넘은
         `time` (기아) 만 retryable 이다. 상한 계열 (`cpu` · `memory` · `output` · `operation`) 은 같은
         템플릿을 입력 없이 (필수 변수만 타입별 0값, 선택 변수는 선언 default) 한 번 더 렌더해 입력 탓일 때만
         이 코드로 남는다 — 입력 없이도 닿으면
         본문 탓 `MOD_004` (`system` 은 `MOD_003`) 다 (#756). 렌더 전에 직렬화한 태스크
         입력이 전송 상한 (`RENDER_INPUT_MAX_BYTES`) 을 넘는 것도 이 코드다 (`details.kind: input`,
         `size_bytes` 는 상한을 넘은 시점까지 쓴 바이트 또는 상한보다 긴 문자열의 글자 수 — 실제 크기의 하한).
         보낼 본문을 JSON 으로 인코딩할 수 없는 것 (짝 없는 surrogate · NaN · JSON 이 아닌 값) 도 이 코드다 —
         A2A 호출자의 위임 입력 (#812), MCP tool 인자, 결정 provider 요청, runtime 의 Control API 본문,
         모델 요청 (openai-compat 은 `require_encodable`, anthropic 은 SDK 직렬화의 `UnicodeEncodeError`
         를 변환 — 모델 fallback · circuit · 재시도를 움직이지 않는다), 임베딩 요청 (`MEM_003` 이 아니다),
         Memory Service 입구의 문자열 필드 (검색 `query` · 항목 `content` · `latest` 의 `entry_id` — 받은
         값 없이 400) 와 에이전트 쪽 Memory 클라이언트의 요청 본문 (전송 전, #1328)
         (#858, `core.errors.require_encodable`). `details.kind: not_encodable` (+ `field` 등 위치만 — 값은
         싣지 않고 원인 체인을 끊는다). 전송 전 거절이라 대상의 circuit breaker (peer · MCP 서버 · 결정
         provider) 가 세지 않고 재시도하지 않는다. MCP 는 tool 실패로 모델에 돌아가고 (02 Loop Rules 8),
         결정 쓰임은 unavailable (`reason="error"`) 로 원래 경로로 간다
         받는 쪽의 본문 상한을 넘는 요청을 보내기 전에 거절하는 것도 이 코드다 — 이그레스 프록시로 가는 모델
         요청 · 원격 MCP `tools/call`, 그리고 Agent Control API · Memory Service · A2A 위임 · 응답 전달 요청
         (`details.kind: too_large`, `size_bytes` · `limit`, 값 없음 — 재시도 · fallback · circuit 을 움직이지 않는다, #1243 · #1263)
         사용자의 새 선언 (키 만들기 · 되살리기) 이 선언 수 상한을 넘는 것도 이 코드다 (`details`: `kind` · `count` · `limit`, #1109)
         이그레스 프록시가 거절한 형식이 틀린 요청 (HTTP 400 — 인코딩할 수 없는 CONNECT 호스트 포함, #1249) · 틀린 메서드 · CONNECT 가 아닌 요청 (405) · 너무 큰 헤더 (431) · 상한을 넘는 요청 본문 (413) 도 이 코드다
         `host[:port]` 로 읽히지 않는 `egress` 회수 · 부여 · 물어보기 대상도 이 코드다 — 기록하지 않는다 (`details`: `resource` · `field`, 값 없음, #1312)

NF_001: 대상 리소스 미존재 (run, 에이전트 등). 어떤 라우트에도 맞지 않는 경로의 404 는 NF_001 이
        아니다 — 코드 없는 기본 응답 그대로다 ("그 표면이 없다", UI · CLI · runtime 이 이것으로 가른다).
        같은 프레임워크 거절 중 틀린 메서드 405 와 FastAPI 가 해독하지 못한 본문 400 (깨진 UTF-8 —
        `FRAMEWORK_BODY_PARSE_DETAIL` 로 판별, 앱이 낸 다른 400 은 그대로) 은 VAL_002
        (`http_errors.unroutable_problem`, #462). 셋 다 자격이 있는 호출자만 본다 — 자격이 없으면
        라우팅 전에 401 이다. 단 Memory Service 는 예외다 — 라우트 매칭이 신원보다 먼저라 무인증 호출자도
        404 · 405 를 본다 (09 Access Enforcement 7)
        이그레스 프록시의 모르는 provider · 원격 MCP 서버 · MCP 세션 404 도 이 코드다

ART_001: Artifact 스코프 미선언 / 접근 거부 — `artifact_read` 가 전달 원문 스코프 밖의 ref 나 원문 저장소가 없는 에이전트에서 거절하는 경우 포함
ART_002: Artifact quota 초과 — 저장 거부

STOR_001: Checkpoint 저장 실패
STOR_002: Checkpoint 복원 실패
STOR_003: Registry 저장소 오류 — sqlite 저장소 (권한 · 재료 · 빌드 · 배포 · run) 는 모든 공개 메서드의 sqlite 오류를 이 코드로 바꾸고 (원인 체인 보존), 잠금류 (busy · locked) 일시 장애만 retryable 로 가른다
         계정 저장소 · 컨테이너 이름 표의 행 손상은 `details.kind: row` 다 — 재부착이 행 하나의 손상 (그 사용자의 배포만 `lost`) 과
         저장소 전체 장애 (열 수 없음 · 잠김 · 쿼리 실패 — 기동을 막고 아무것도 `lost` 로 만들지 않는다) 를 이것으로 가른다.
         배포 기록 행의 손상은 에러가 아니라 그 배포의 `lost` 다 (배포 id 를 읽지 못하는 행만 `STOR_003`, 02 Lifecycle Rules 5, #1261)

CFG_001: 설정 파싱/검증 실패 — 이그레스 프록시의 인코딩할 수 없는 provider upstream 호스트 · 요청을 만들 수 없는 upstream URL (기동 거절, #1249) · 쿼리 · 조각이 든 (빈 것 포함) 결정 provider `base_url` (설정 로드, #1312) · 헤더에 실을 수 없는 (latin-1 밖의 글자 · 제어 문자 · 양끝 공백) 레지스트리 자격 (이그레스 프록시 · Memory Service · agentd 기동 거절, #1292) 과 요청 헤더에 싣는 그 밖의 자격 (메모리 토큰 · 모델 · 임베딩 · 정리 키 · MCP `token_env` · 운영자 · 채널 · 플랫폼 토큰 — 기동 거절, CLI 는 명령 시작, 설정 이름만, #1308) · 평문 http 거절 · 원격 MCP 서버의 프록시 자격 되비침 (HTTP 502) 포함
CFG_002: 그룹 정의 오류 / 스코프 해석 실패 (secrets 미해석 포함)

ACC_001: 권한 판정 거부 — 이그레스 목적지·원격 MCP 도구·모델 provider·결정 provider (category: forbidden, HTTP 403).
         메모리와 A2A 거부는 각 도메인 코드(MEM_001, A2A_004)를 쓴다
         이그레스 프록시의 신원 없음 · 신원 거절은 HTTP 401 (provider 창구 · 원격 MCP) · 407 (CONNECT) 이다
         배포 검증의 외부 접속 미승인 (`details.kind: external_access_pending` — 사용자 에이전트의 egress 호스트 ·
         원격 MCP · sidecar 대상을 운영자가 지금 지문으로 승인하지 않음, #1108) 도 이 코드다
         운영자 키 자격 없는 사용자 deployer 의 배포 (`details.reason: operator_key_not_allowed` — 최종 모델이
         구독 직결이 아님 · `decision_operator_key_not_allowed` — `spec.decision`, #1109) 도 이 코드다
ACC_002: 권한 판정 불가 — 레지스트리 도달 불가 + 캐시 없음 → 거부 (category: network, retryable, HTTP 503).
         Memory Service 의 신원 · space 판정 불가도 이 코드다 (#1319, 09 Access Enforcement 5)
ACC_003: 부여 거절 — 확장 상한 초과, 권한 에이전트의 자기 부여·자기 상한 변경, 작업 에이전트의
         부여 API 호출, 대상 에이전트가 참조로 부를 수 없는 memory space 부여 (#1324) (category: forbidden, HTTP 403)
ACC_004: 보류 (pending ask, #1072) 나 승인을 기다리는 부여 (#1183) 의 승인이 결정할 수 있는 상태가 아님 —
         이미 결정됨 · 마감이 지나 만료됨 · 동시 결정에서 짐 (category: forbidden, 상태 충돌 HTTP 409)

CHAN_001: 채널 허용 목록 (`spec.users.allow`) 밖 사용자의 메시지, 승인자 (`spec.users.approvers`) 밖 사용자의 결정 버튼 — 응답 없이 기록만 한다 (category: forbidden).
          던지지 않는다 — 채널 게이트웨이의 WARN 로그 `error_code` 로만 남는다 (#366)
CHAN_002: 메신저 플랫폼 rate limited — Slack · Telegram API 의 HTTP 429 (category: rate_limit, retryable).
          회신 전송 (send) 은 재시도하지 않는다 (05 Retry Rules 5). 채널 run 결과 전달 (#1081) 은 at-most-once 다 —
          보내기 전에 `sending` 을 기록하고, 플랫폼이 받지 않은 것이 확실한 실패 (429 · 연결 전 오류) 만 다음 주기에 재전송한다

LOGIN_001: 로그인의 이름 · 비밀번호 틀림 — 모르는 이름도 같은 응답 (category: forbidden, HTTP 401)
LOGIN_002: 로그인 · 가입 횟수 제한 — 동시 해시 상한 (`details.kind: busy`) · 이름별 잠금 (`throttled`),
           `Retry-After` 를 싣는다 (category: rate_limit, retryable, HTTP 429)
LOGIN_003: 초대 코드 거절 — 없거나 쓰였거나 만료된 코드를 가르지 않는다 (category: forbidden, HTTP 401)
LOGIN_004: 가입 이름 중복 (category: validation, HTTP 409)
LOGIN_005: 가입 계정 수 상한 (category: forbidden, HTTP 403)

INTERNAL_001: 예상치 못한 내부 오류 — 최상위 boundary 가 변환 (응답 시작 전만 — 시작 뒤 예외는 이 코드가 아니다)
```

## Retry Logic

### Retry Policy

```python
@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int
    initial_delay_s: float
    max_delay_s: float
    multiplier: float = 2.0
    jitter: bool = True
    retryable_categories: tuple[ErrorCategory, ...] = ()


NETWORK_RETRY = RetryPolicy(
    max_attempts=3, initial_delay_s=1, max_delay_s=30,
    retryable_categories=(ErrorCategory.NETWORK, ErrorCategory.TIMEOUT),
)

RATE_LIMIT_RETRY = RetryPolicy(
    max_attempts=5, initial_delay_s=10, max_delay_s=300,
    retryable_categories=(ErrorCategory.RATE_LIMIT,),
)

# 결정 호출 전용 — 총 대기가 decision.timeout_s(기본 5초) 안에 들어와야 한다.
# rate limit 도 여기서 한 번만 다시 두드리고, 소진하면 unavailable 로 원래 경로 (01 Decision Models 2)
DECISION_RETRY = RetryPolicy(
    max_attempts=2, initial_delay_s=0.5, max_delay_s=1,
    retryable_categories=(
        ErrorCategory.NETWORK, ErrorCategory.TIMEOUT, ErrorCategory.RATE_LIMIT,
        ErrorCategory.DECISION,   # DEC_001 (retryable) — 영구 오류 DEC_003/004 는 retryable=False 로 걸러진다
    ),  # 프록시의 ACC_002 (NETWORK, 레지스트리 장애) 도 한 번 재시도된다 — ACC_001 (FORBIDDEN) 은 아니다
)
```

### Retry Rules

1. 구현은 `tenacity` 사용 — 수제 재시도 루프 금지
2. `AaestroError.retryable == False` 면 즉시 중단 — 카테고리가 retryable 목록에 있어도
3. 재시도 전 대기 중에도 cancellation 존중 (`asyncio.CancelledError` 즉시 전파)
4. 재시도 시 WARN 로그: `attempt`, `max_attempts`, `delay_ms` 필드 필수
5. **부수효과가 있는 호출**(external tool)은 멱등성이 확보된 경우에만 자동 재시도 — 채널 run 결과 전달은
   at-most-once 이고, 플랫폼이 받지 않은 것이 확실한 실패 (429 · 연결 전 오류) 만 다음 주기에 재전송한다 (#1081)

### Retry Layering — 이중 재시도 방지

재시도는 **한 계층에서만** 수행한다:

| 호출 | 재시도 주체 |
|---|---|
| 모델 API 호출 | agentd (provider SDK 재시도는 비활성화) — 재시도 소진 뒤 선언된 fallback 모델로의 전환도 agentd (02 Model Resilience Declaration) |
| 결정 모델 호출 | agentd — `DECISION_RETRY` (network·timeout·rate limit·provider 실패 `DEC_001` 모두 1회 재시도, 총 대기 < `decision.timeout_s`). 소진하면 `unavailable` 로 원래 경로 — RATE_LIMIT_RETRY 의 수십 초 백오프는 판정에 맞지 않는다 |
| MCP tool 호출 | agentd — 단 `MCP_004` (transport) 는 재연결 후 1회만 |
| A2A 호출 | caller 에이전트 — `A2A_CALL_RETRY`, 전송 전 실패만 (`A2A_001` · `A2A_002` · `ACC_002`), 위임 마감 안, 레플리카를 다 돈 뒤 |
| Node 실행 전체 | orchestrator — node 별 `retry` 설정 시에만, 에이전트 내부 재시도와 중복 주의 |
| 컨테이너 재시작 | runtime (lifecycle 정책) |

### Circuit Breaker

외부 의존 대상별로 circuit breaker 를 적용한다:

- 모델 (provider/name 별 — fallback 포함)
- 결정 provider (에이전트별) — open 이면 호출 없이 `unavailable`: 장애 중 판정마다 timeout 을
  기다리면 태스크가 결정 수만큼 느려진다
- MCP external/sidecar 서버 (서버별)
- A2A peer (edge 별)
- Agent Control API (runtime → 에이전트, 에이전트별)

```python
breaker = CircuitBreaker(max_failures=5, reset_timeout_s=60)

async def call(self, fn: Callable[[], Awaitable[T]]) -> T:
    if not breaker.can_attempt():
        raise AaestroError(category=..., code=..., message="circuit open",
                           retryable=True)
    ...
```

Open 상태 전환/복구 시 WARN 로그 + `aaestro_circuit_state` 메트릭 갱신.

## Logging

### Structured Logging

`structlog` 기반 구조화 로깅을 사용한다.
로그 메시지는 **반드시 영어**로 작성한다. (주석·문서는 한국어 허용, 로그 msg 문자열은 영어)

```python
# Good
log.info(
    "agent task completed",
    agent="researcher",
    task_id=task.task_id,
    run_id=task.run_id,
    duration_ms=elapsed_ms,
)

log.error(
    "mcp server initialization failed",
    agent="researcher",
    mcp_server="filesystem",
    error_code="MCP_001",
    exc_info=err,
)

# Bad — 한국어 로그 메시지 금지
log.error("MCP 서버 기동 실패", ...)
# Bad — f-string 보간 금지, 필드로 분리
log.info(f"task {task_id} done in {elapsed}ms")
```

### Log Levels

| Level | 사용 시점 | 예시 시나리오 |
|-------|-----------|--------------|
| **DEBUG** | 개발/트러블슈팅용 내부 상세 | tool 호출 인자, 템플릿 렌더 결과 크기, edge 조건 평가값 |
| **INFO**  | 운영자가 확인하고 싶은 정상 마일스톤 | run 시작/완료, 에이전트 Ready, 그래프 배포 완료, checkpoint 저장 |
| **WARN**  | 예상 외지만 gracefully 처리됨 | 재시도, MCP 재연결, optional 서버 기동 실패, drain timeout 임박, tool 실패 (모델에 돌아감 — 02 Loop Rules 8) |
| **ERROR** | 작업 실패 — 다른 run 은 계속 가능 | 태스크 실패, node 실패, checkpoint 저장 실패 |
| **FATAL** | 복구 불가 — 프로세스 종료 | 설정 파싱 실패, Docker daemon 접속 불가 (기동 시) |

**빠른 판단 기준:**
- 운영자가 알림을 받아야 하면: **ERROR** 이상
- 처리됐지만 운영자가 알아야 하면: **WARN**
- 정상 동작 확인: **INFO**
- 개발자 트레이싱: **DEBUG**

### Field Naming Conventions

모든 구조화 필드 키는 **snake_case**. 아래 표준 이름을 반드시 사용한다.

| Field Key        | Type   | 설명 |
|-----------------|--------|------|
| `agent`         | str    | 에이전트 이름 (manifest metadata.name) |
| `agent_version` | str    | 에이전트 버전 |
| `agent_display_name` | str | 에이전트 표시 이름 (manifest `metadata.display_name`, 선언했을 때만 — agentd 가 기동 때 로그 컨텍스트에 싣는다, #1135) |
| `group`         | str    | 에이전트 소속 그룹 (미소속 시 생략) |
| `graph`         | str    | 그래프 이름 |
| `run_id`        | str    | Graph run UUID |
| `task_id`       | str    | 태스크 UUID |
| `node_id`       | str    | 그래프 노드 id |
| `a2a_caller`    | str    | A2A 호출자 에이전트 |
| `a2a_callee`    | str    | A2A 피호출자 에이전트 |
| `a2a_task_id`   | str    | A2A task id |
| `mcp_server`    | str    | MCP 서버 이름 |
| `tool`          | str    | tool 이름 (네임스페이스 포함) |
| `skillset`      | str    | 스킬셋 ref |
| `promptset`     | str    | 프롬프트셋 ref |
| `module_ref`    | str    | 모듈 참조 문자열 (`type/name@version`) |
| `memory_space`  | str    | 메모리 space 참조 (`<스코프>:<소유자>:<별칭>`, 09 Space References) — 모르면 `undeclared` |
| `model`         | str    | 모델 이름 |
| `provider`      | str    | 모델 provider |
| `container_id`  | str    | Docker 컨테이너 id (short) |
| `image`         | str    | 이미지 태그 |
| `error_code`    | str    | 에러 코드 상수 (예: `"MCP_003"`) |
| `status`        | str    | 결과 상태 (`completed`/`failed`/...) |
| `duration_ms`   | int    | 경과 시간 (밀리초) |
| `delay_ms`      | int    | 재시도 backoff 대기 (밀리초) |
| `attempt`       | int    | 현재 시도 횟수 (1-based) |
| `replica`       | int    | 레플리카 번호 (`aaestro_agent_health` 의 라벨 — 레플리카 번호는 배포마다 0 부터라 그 게이지는 배포 id 라벨 `deployment` 도 싣는다) |
| `max_attempts`  | int    | 최대 시도 횟수 |
| `input_tokens`  | int    | 입력 토큰 수 |
| `output_tokens` | int    | 출력 토큰 수 |
| `turn`          | int    | tool loop 회차 |
| `iteration`     | int    | Service run 의 iteration 회차 |
| `mode`          | str    | Run 모드 (`mission`/`service`/`direct`) |
| `port`          | int    | 포트 |
| `resource`      | str    | 권한 자원 종류 (`memory`/`egress`/`mcp_tool`/`a2a`/`model`/`decision`, 부여 거절만 `unknown` — 아래 메트릭) |
| `target`        | str    | 권한 대상 (space id, 목적지 host, `server/tool`, 피호출자, 모델 · 결정 provider 이름, 본문을 읽기 전의 부여 거절은 `unknown` — `resource` 와 같다) |
| `decision`      | str    | 판정 결과 (`allow`/`deny`/`ask` — `ask` 는 운영자가 승인을 요구한 허용 대상, 강제 모드의 이그레스 프록시는 호출을 보류해 운영자 결정을 기다린다, #1071 · #1073) |
| `decision_source` | str  | 판정 출처 (`fresh`/`cache`/`unreachable`, 레지스트리에 묻지 않는 토큰 모드의 메모리 접근은 `token`) |
| `grant_id`      | str    | 부여 기록 id |
| `decided_by`    | str    | 결정 주체 (`declaration`/`operator`/권한 에이전트 이름) |
| `decision_use`  | str    | 결정 모델 쓰임 (`recall_filter`/`input_screen`/`memory_screen`/`tool_gate`/`node`/`curation`) |
| `question`      | str    | decisionset 질문 참조 (`alias.question`) |
| `band`          | str    | 판정 구간 (`act`/`uncertain`/`reject`) |
| `probability`   | float  | 판정 확률 (0.0~1.0) |

**규칙:**
- 표에 없는 컴포넌트 특화 키는 snake_case 로 추가 가능 (예: `checkpoint_id`, `edge`, runtime 의 `deployment_id` — 같은 에이전트를 여러 배포가 띄우므로 어느 배포의 로그인지 가른다)
- 의미 중복 키 생성 금지 (예: `"agent_name"` 대신 `"agent"`)
- 시간 값은 밀리초 int, 키는 `duration_ms` / `delay_ms`
- 불리언 플래그는 긍정형 (예: `retryable`, `is_replica`)
- secrets/토큰 값은 절대 로그 금지 — structlog processor 마스킹 적용

### Per-Component Required Fields

| 컴포넌트 | 모든 로그에 필수 |
|---|---|
| `orchestrator/` | `graph`, `run_id` (+node 실행 로그는 `node_id`, `agent` / service run 로그는 `iteration`) |
| `runtime/` | `agent` (+컨테이너 조작 로그는 `container_id`, `image`) |
| `protocols/a2a/` | `a2a_caller`, `a2a_callee` (+task 로그는 `a2a_task_id`) |
| `protocols/mcp/` | `agent`, `mcp_server` (+tool 로그는 `tool`, `duration_ms`) |
| `agentd/` | `agent`, `task_id` (+모델 호출은 `model`, `input_tokens`, `output_tokens`) |
| `decision/` | `agent`, `task_id`, `decision_use`, `question` (+판정 로그는 `band`, `probability`, `duration_ms` / 게이트 차단은 `tool`) |
| `modules/` | `module_ref` |
| `channels/` | `channel`, `platform` (+메시지 로그는 `chat`, `platform_user`) |
| `access/`, `egress/` | `agent`, `resource`, `target` (+판정 로그는 `decision`, `decision_source` / 부여 로그는 `grant_id`, `decided_by`) |

### Log Context Binding

컴포넌트 초기화/태스크 진입 시 bound logger 로 반복 필드 중복을 방지한다:

```python
log = structlog.get_logger().bind(
    agent=self.name,
    run_id=task.run_id,
    task_id=task.task_id,
)
```

### Log Storage

1. **Console**: 개발 환경 pretty 모드
2. **File/Stdout JSON**: 컨테이너 stdout 으로 JSON — Docker logging driver 가 수집
3. **Centralized**: 프로덕션은 Loki 등으로 집계, `run_id` 검색 가능해야 함. 30일 보존

## Monitoring

### Metrics Collection

Prometheus (`prometheus-client`) 사용. 표준 메트릭:

**`status` 라벨의 허용 값** — 알림이 특정 값으로 필터하므로, 코드가 내지 않는
값을 알림이 보면 **영원히 침묵한다**. 실패는 한 이름으로만 부른다:

| 값 | 의미 |
|---|---|
| `completed` | 정상 완료 |
| `ok` | 정상 완료 (memory 연산 — 감사 로그와 같은 어휘) |
| `failed` | 실패 — 모든 계층 공통 (`error` 같은 동의어 금지). 칸 대기 · 합류 뒤 칸 되잡기에서 마감이 지난 `TO_001` 도 실행 단위 하나당 한 번 센다 (#865) |
| `denied` | 권한 거부 (memory ACL — 레지스트리 판정 불가로 닫은 접근 포함, 감사 줄의 `decision_source` 가 `unreachable`) |
| `rate_limited` | provider rate limit — 재시도 전략이 다르므로 분리 |
| `canceled` | 취소 — 호출자 · 운영자 cancel 또는 drain 으로 실행되지 않거나 끊김 (실패 아님). 칸 대기 중 drain 거절 (`RT_005`) 은 어느 status 로도 세지 않는다 — 운영자 조작이라 `AgentHighFailureRate` 의 오탐이 된다 |
| `halted` | service run 이 연속 실패 임계로 정지 (`GRAPH_005`) |
| `stopped` | service run 이 drain 요청으로 정상 정지 |
| `skipped` | service iteration 을 승인 게이트의 반려 · 만료로 건너뜀 (`on_reject: skip_iteration`, #998) — 실패가 아니다. `failure_streak` 을 올리지도 초기화하지도 않는다 |


**`graph` 라벨의 출처** — 에이전트는 자신의 배선을 **가정하지 않지만**
(02 Rule 6), 오케스트레이터가 `TraceContext.graph` 로 **전달**해 준다.
전달받는 것과 가정하는 것은 다르다: 에이전트는 이 값을 메트릭 라벨로만 쓰고
동작을 바꾸지 않으며, A2A 위임 시에도 원래 그래프가 유지된다
(`TraceContext.child()` 가 물려준다). 그래프 밖 태스크(direct 요청)는
`"direct"` 로 기록한다 — 빈 문자열이면 "그래프 없음"과 "라벨을 못 채움"이
구분되지 않는다.

```python
# Task metrics — 에이전트 단위 메트릭은 group 라벨 포함 (그룹별 집계/quota 감시용)
aaestro_agent_tasks_total{agent, group, graph, status}   # Counter — graph: 그래프명 | "direct"
aaestro_agent_task_duration_seconds{agent, group, graph} # Histogram
aaestro_agent_info{agent, display_name}                  # Gauge (값 1) — agentd 가 기동 때 하나 세운다 (#1135). agent = 키, display_name = 표시 이름 (없으면 키).
                                                         #   정보 메트릭: 사용자가 지은 표시 이름은 다른 메트릭의 라벨로 넣지 않고 이것과 join 한다

# Model metrics
aaestro_model_requests_total{agent, provider, model, status, fallback_index}
aaestro_model_tokens_total{agent, model, direction}      # direction: input|output
aaestro_conversation_compactions_total{agent, stage, trigger, status}  # stage: clear|summarize, trigger: threshold|overflow — 대화 컴팩션 한 단계 (#1219)

# Decision metrics (01 Decision Models)
aaestro_decision_calls_total{agent, provider, model, use, status}   # use: recall_filter|input_screen|memory_screen|tool_gate|node|curation
aaestro_decision_bands_total{agent, use, question, band}            # band: act|uncertain|reject — uncertain 비율이 구간 건강도
aaestro_decision_duration_seconds{agent, provider}
aaestro_decision_unavailable_total{agent, provider, reason}         # reason: timeout|error|circuit_open — 원래 경로로 간 횟수

# Tool / protocol metrics
aaestro_tool_calls_total{agent, source, tool, status}    # source: skillset|mcp
                                                         #   tool: 이름 | "unknown" — 미등록 tool 은 모델이 고른 값이라 라벨로 쓰지 않는다 (#336).
                                                         #   에러 코드 (MOD_001 · MCP_002) 로 판별하므로 등록된 skill 이 직접 던진 MOD_001 도 unknown 으로 센다
aaestro_skill_views_total{agent, skill}                  # skill_view 호출 (#1025) — skill: 선언된 skillpack skill 이름 | "unknown"
                                                         #   (모델이 고른 이름이라 선언 밖은 라벨로 쓰지 않는다, #336). 결과와 무관하게 호출마다 센다 (실패한 호출도 센다 — 도구 게이트가 막아 실행되지 않은 호출은 세지 않는다, tool 메트릭과 같다)
aaestro_mcp_tool_calls_total{agent, server, tool, status}
                                                         # tool: 이름 | "unknown" — 세션에 없는 tool (MCP_002) 은 모델이 고른 값이라 라벨로 쓰지 않는다 (#336).
                                                         #   재연결 뒤 목록에서 빠진 tool 의 MCP_002 도 unknown 으로 센다
aaestro_a2a_calls_total{caller, callee, status}
aaestro_a2a_refusals_total{callee, reason}                # 피호출자가 거절한 수신 요청 (guard + SDK 의 JSON-RPC 오류 코드, #724) — reason: no_credential|denied|unreachable|misconfigured|malformed|too_deep|unsupported.
                                                         #   호출자 이름은 라벨이 아니다 — 확인되지 않은 값이다 (#420). 사유 전 값을 기동 때 0 으로 먼저 노출한다 (#812 — A2aInboundMisconfigured 가 첫 거절을 놓치지 않게)

# Runtime metrics
aaestro_containers_running{agent}                        # Gauge
aaestro_container_restarts_total{agent, reason}         # reason: unhealthy|failed|gave_up|permanent — permanent 는 재시도 불가 기동 실패 (바로 Failed)
aaestro_agent_health{agent, replica, deployment}        # Gauge: 1 healthy / 0 unhealthy — 레플리카별 시계열, 정지하면 지운다. deployment 는 배포 id — 한 에이전트를 여러 배포가 띄워도 배포마다 따로다 (#476)

# Orchestrator metrics
aaestro_runs_active{graph, mode}                         # Gauge — mode: mission|service
aaestro_runs_total{graph, mode, status}
aaestro_approval_decisions_total{graph, verdict}         # verdict: approve|reject|edit|drained|timeout — 승인 게이트 결정 (#362, 만료 timeout 은 #1004). 기동 때 0 으로 노출하지 않는다. 회차를 건너뛰는 게이트 (#998) 의 반려 · 만료도 reject · timeout 이다
aaestro_node_duration_seconds{graph, node_id}
aaestro_checkpoint_operations_total{operation, status}   # save = aput · aput_writes, load = aget_tuple (orchestrator/checkpoint.py instrument_checkpointer). operation × failed 는 기동 때 0 으로 먼저 노출 — CheckpointFailures 의 rate() 가 첫 실패를 놓치지 않게 (#858)

# Service run metrics
aaestro_service_iterations_total{graph, status}          # Counter — iteration 단위. halted 는 그래프의 첫 iteration 결과를 기록할 때 0 으로 먼저 노출 (#858 — 재시작 뒤 정지를 increase() 가 보게. 시작 직후 노출은 ServiceRunStalled 오탐)
                                                         #   skipped 는 on_reject: skip_iteration 게이트의 반려 · 만료로 건너뛴 회차 — 결정이 이긴 쪽만 한 번 센다 (#998).
                                                         #   ServiceRunStalled 는 status 를 합산하므로 건너뛴 회차도 진행으로 본다 — 계속 건너뛰는 게이트는
                                                         #   increase(aaestro_service_iterations_total{status="skipped"}[1h]) 와 approval_decisions 의 reject · timeout 으로 본다
aaestro_service_idle_delay_seconds{graph}                # Gauge — 현재 idle backoff

# Graph state compaction ([04-module-system.md](04-module-system.md) State Compaction)
aaestro_state_compactions_total{graph, field, strategy, status}  # strategy: keep_last|keep_first|dedupe|summarize, status: completed|failed
aaestro_state_field_tokens{graph, field}                 # Gauge — 압축을 선언한 필드의 추정 토큰 (경계마다)

# Memory metrics ([09-memory-context.md](09-memory-context.md))
aaestro_memory_operations_total{space, op, status}       # op: append|read|latest|search|recall — space: space id (run space 는 run:<alias>) | "undeclared"
aaestro_memory_search_duration_seconds{space}
aaestro_memory_entries{space}                            # Gauge
aaestro_memory_index_lag_seconds{space}
aaestro_memory_curation_passes_total{space, status}     # 메모리 정리 회차 (#1220) — status: completed|halted|failed. 회차 시작에 세 상태 모두 0 으로 노출하지만 같은 회차의 inc 가 첫 스크레이프보다 먼저면 첫 샘플이 1 일 수 있다 (MemoryCurationHalted 가 새 시계열도 본다)
aaestro_memory_curation_deactivations_total{space}      # 정리 회차가 비활성화한 항목 (enforce 만, 회차 시작에 0 으로 노출) — 운영자 관리 라우트의 비활성화는 세지 않는다

# Circuit breaker
aaestro_circuit_state{target}                            # Gauge: 0 closed / 1 open / 2 half

# Access control ([01-architecture.md](01-architecture.md) Access Control)
aaestro_access_decisions_total{resource, decision, source}  # decision: allow|deny|ask, source: fresh|cache|unreachable
aaestro_access_grants_total{resource, op, decided_by}       # op: grant|revoke|ask|lift|refuse
                                                            # resource: 자원 종류 | "unknown" — 본문을 읽기 전에
                                                            #   거절해 (권한 에이전트가 아닌 호출자, #462) 자원 종류를 알 수 없는 부여
                                                            #   거절. 고정값이다 (09 의 memory `undeclared` 와 같은 결 — 호출자가 고른
                                                            #   값을 라벨로 쓰지 않는다). AccessGrantRefusalsSpike 는 `sum without (op)`
                                                            #   라 이 시계열도 그대로 잡는다
aaestro_access_asks_total{resource, outcome}                # 물어보기로 붙잡힌 호출의 결말 (#1072) — outcome: approved|denied|expired.
                                                            #   조건부 갱신을 이긴 쪽만 센다 (한 보류당 한 번). 만료는 목록 · 결정 · 대기 조회가 게으르게 매긴다
aaestro_access_registry_reachable{component}                # Gauge: 1 / 0 — 강제 지점별. 레지스트리가 답하지 못했거나 답의 형태가 틀리면 0
aaestro_access_registry_rejections_total{component}         # Counter — 레지스트리가 강제 지점의 자격을 거절 (401 · 403). 설정 오류라
                                                            #   reachable 을 0 으로 만들지 않는다 (답은 왔다). 강제 지점이 뜰 때 0 으로 먼저 노출한다 — 첫 거절이 첫 샘플이면
                                                            #   AccessRegistryRejected 의 increase() 가 놓친다 (#812)
aaestro_access_cache_invalidations_total{component}

# Egress credential pool (03 Egress, #360)
aaestro_egress_key_cooldown{provider}                       # Gauge — 429 를 받아 쿨다운 중인 provider 키 수. provider: 모델 provider 이름 |
                                                            #   결정 provider 는 decision:<name> (두 이름 공간이 겹칠 수 있다). 스크레이프 때 계산한다

# Channel gateway (#366)
aaestro_channel_messages_total{platform, direction, status}  # direction: inbound|outbound, status: completed|denied|failed —
                                                            #   denied 는 허용 목록 밖 사용자 (CHAN_001) · 맞는 바인딩 없음. 조합 전부를 기동 때 0 으로 먼저 노출한다.
                                                            #   run 결과 전달 (#1081) 도 outbound 로 센다

# Web UI login (#1247)
aaestro_login_store_failures_total{op}                      # op: login|signup — 계정 저장소 장애를 만난 로그인 · 가입 시도. 로그인 응답은 틀린
                                                            #   비밀번호와 같아 이 값과 WARN `account store failed` 로만 안다. 계정 저장소가
                                                            #   있으면 두 op 를 기동 때 0 으로 먼저 노출한다
```

### Health Checks

```python
class HealthStatus(BaseModel):
    status: Literal["healthy", "degraded", "unhealthy"]
    components: dict[str, ComponentHealth]   # model, mcp:{server}, a2a, modules, memory
    checked_at: datetime
```

Health check 대상:
- 에이전트: 모델 연결(경량 ping 또는 최근 성공 기록), MCP 세션별 상태, A2A 서버 liveness
- 오케스트레이터: checkpointer 연결, Docker daemon 연결
- Degraded 기준: 지연 임계 초과 또는 optional 컴포넌트 실패

### Alerting Rules

```yaml
groups:
  - name: aaestro
    interval: 30s
    rules:
      - alert: AgentHighFailureRate
        # 분모에서 status 를 제거해야 한다 — 남겨 두면 status="failed" 끼리만
        # 벡터 매칭되어 비율이 항상 1.0 이 되고, 실패 1건에도 발화한다
        expr: |
          sum without (status) (rate(aaestro_agent_tasks_total{status="failed"}[5m]))
          /
          sum without (status) (rate(aaestro_agent_tasks_total[5m]))
          > 0.1
        for: 5m
        labels: {severity: warning}
        annotations:
          summary: "Agent {{ $labels.agent }} failure rate > 10%"

      - alert: ToolHighFailureRate
        # 도구 실패는 모델에 돌아가 태스크 실패가 되지 않는다 (#546) — 태스크 실패율이 잡지 못한다
        expr: |
          sum by (agent, source, tool) (rate(aaestro_tool_calls_total{status="failed"}[5m]))
          /
          sum by (agent, source, tool) (rate(aaestro_tool_calls_total[5m]))
          > 0.2
        for: 10m
        labels: {severity: warning}
        annotations:
          summary: "Tool {{ $labels.tool }} on {{ $labels.agent }} fails more than 20% of calls"

      - alert: AgentDown
        expr: aaestro_agent_health == 0
        for: 3m
        labels: {severity: critical}
        annotations:
          summary: "Agent {{ $labels.agent }} replica {{ $labels.replica }} of deployment {{ $labels.deployment }} unhealthy for 3m"

      - alert: ContainerRestartLoop
        # reason 을 합산하지 않으면 같은 에이전트가 reason 조합별로 쪼개져 발화한다
        expr: |
          sum without (reason) (increase(aaestro_container_restarts_total[10m])) > 5
        labels: {severity: critical}
        annotations:
          summary: "Agent {{ $labels.agent }} restart loop"

      - alert: AgentFailed
        # 재시작이 Failed 로 끝난 것 — 재시도 불가 실패는 한 번만 세어 ContainerRestartLoop 에 닿지 않는다 (#520)
        expr: |
          sum without (reason) (
            increase(aaestro_container_restarts_total{reason=~"permanent|gave_up"}[10m])
          ) > 0
        labels: {severity: critical}
        annotations:
          summary: "Agent {{ $labels.agent }} restarts ended in Failed — the runtime stopped restarting it"

      - alert: ModelRateLimited
        expr: |
          sum without (status) (
            rate(aaestro_model_requests_total{status="rate_limited"}[5m])
          ) > 1
        for: 5m
        labels: {severity: warning}
        annotations:
          summary: "Agent {{ $labels.agent }} is being rate limited by {{ $labels.provider }}"

      - alert: DecisionModelMostlyUncertain
        expr: |
          sum without (band) (rate(aaestro_decision_bands_total{band="uncertain"}[30m])) /
          sum without (band) (rate(aaestro_decision_bands_total[30m])) > 0.5
        for: 30m
        labels: {severity: warning}
        annotations:
          summary: "{{ $labels.question }} on {{ $labels.agent }} is uncertain more than half the time — the bands or the wording need recalibration"

      - alert: DecisionModelUnavailable
        expr: |
          sum by (agent, provider) (rate(aaestro_decision_unavailable_total[10m])) > 0.5
        for: 10m
        labels: {severity: warning}
        annotations:
          summary: "Agent {{ $labels.agent }} is running without its decision model — tasks fall back to the LLM path"

      - alert: CheckpointFailures
        expr: |
          sum without (status) (
            rate(aaestro_checkpoint_operations_total{status="failed"}[5m])
          ) > 0
        for: 5m
        labels: {severity: critical}
        annotations:
          summary: "Checkpoint failures — run recovery at risk"

      - alert: ServiceRunStalled
        # `and` 는 전체 라벨셋 일치를 요구한다 — 좌변은 {graph,mode}, 우변은
        # {graph,status} 라 on(graph) 없이는 교집합이 비어 영원히 발화하지 않는다
        expr: |
          sum without (mode) (aaestro_runs_active{mode="service"}) > 0
          and on (graph)
          sum without (status) (increase(aaestro_service_iterations_total[30m])) == 0
        labels: {severity: critical}
        annotations:
          summary: "Service graph {{ $labels.graph }} made no progress for 30m"

      - alert: ServiceRunHalted
        # increase() 는 시계열의 첫 샘플을 보지 못한다 — 빠른 crash loop 는 첫 스크레이프 전에
        # 정지해 halted 가 1 로 처음 나타난다. 10~20분 전 창에 샘플이 없던 halted > 0 시계열도
        # 정지다 — 한 시점이 아니라 창을 봐야 10분 미만의 스크레이프 공백을 새 시계열로 읽지 않는다 (#858)
        expr: |
          sum without (status) (
            increase(aaestro_service_iterations_total{status="halted"}[10m]) > 0
            or (
              aaestro_service_iterations_total{status="halted"} > 0
              unless present_over_time(aaestro_service_iterations_total{status="halted"}[10m] offset 10m)
            )
          )
        labels: {severity: critical}
        annotations:
          summary: "Service graph {{ $labels.graph }} halted (GRAPH_005 failure streak)"

      - alert: AccessRegistryUnreachable
        expr: aaestro_access_registry_reachable == 0
        for: 1m
        labels: {severity: critical}
        annotations:
          summary: "{{ $labels.component }} cannot reach the access registry — new decisions are denied, revocations are not applied"

      - alert: AccessRegistryRejected
        expr: increase(aaestro_access_registry_rejections_total[5m]) > 0
        for: 2m
        labels: {severity: critical}
        annotations:
          summary: "{{ $labels.component }} credential is refused by the access registry — every decision is denied until the token is fixed"

      - alert: A2aInboundMisconfigured
        expr: increase(aaestro_a2a_refusals_total{reason="misconfigured"}[5m]) > 0
        for: 2m
        labels: {severity: critical}
        annotations:
          summary: "{{ $labels.callee }} A2A server is refused by the access registry with its own credential — every inbound call fails until the agent identity is fixed"

      - alert: AccessGrantRefusalsSpike
        expr: |
          sum without (op) (increase(aaestro_access_grants_total{op="refuse"}[10m])) > 20
        labels: {severity: warning}
        annotations:
          summary: "Many refused grants — a worker agent may be trying to talk the permission agent past its ceiling"

      - alert: MemoryCurationHalted
        # 새 판정 10건 이상에서 reject 비율이 0.5 를 넘어 그 회차가 아무것도 기록 · 적용하지 않고 멈췄다 — 질문 · 구간이 틀린 것이다 (#1220)
        # 정지는 그 회차만이다 — 다음 회차는 다시 적용할 수 있다 (저장된 reject 는 비율 검사 없이). 조사 중에는 정리를 record 모드로 돌린다 (Memory Service 설정 memory.curation.mode, 재시작으로 반영)
        # 회차 시작의 0 노출보다 같은 회차의 inc 가 먼저 스크레이프되면 첫 샘플이 1 이다 — increase() 가 놓치는 새 시계열도 본다 (ServiceRunHalted 와 같은 결)
        expr: |
          sum without (status) (
            increase(aaestro_memory_curation_passes_total{status="halted"}[1h]) > 0
            or (
              aaestro_memory_curation_passes_total{status="halted"} > 0
              unless present_over_time(aaestro_memory_curation_passes_total{status="halted"}[1h] offset 1h)
            )
          )
        labels: {severity: warning}
        annotations:
          summary: "Memory curation on {{ $labels.space }} halted — too many rejects in one pass, check the curation question and bands"
```

### Dashboards

Grafana 대시보드 구성:

1. **Overview**: active runs, 에이전트별 태스크 성공/실패율, 토큰 사용량, 컨테이너 상태
2. **Agent Detail**: 태스크 latency 분포, tool 호출 breakdown, 모델 사용량, 재시작 이력
3. **Protocol**: A2A 호출 매트릭스 (caller×callee), MCP 서버별 tool 성공률/지연
4. **Graph**: node 별 latency, run 소요 시간 분포, 실패 node 랭킹
5. **System**: 호스트 CPU/Memory, 컨테이너 리소스 사용률, Docker 디스크

## Incident Response

### On-Call Procedures

1. **Alert Response**
   - Grafana 대시보드 확인 → 영향 범위 파악 (특정 에이전트 / 그래프 전체 / 인프라)
   - `run_id` 로 실패 run 의 로그 추적
   - 에러 코드 분포 확인 (LLM_* 인지 RT_* 인지에 따라 대응이 다름)

2. **Mitigation Steps**
   - 특정 에이전트 장애: 해당 에이전트만 재시작 (그래프는 checkpoint 에서 재개)
   - Provider rate limit: 세마포어 축소, 필요 시 fallback 모델 전환
   - MCP 서버 불안정: `optional` 전환 또는 해당 skillset 비활성 버전으로 롤백
   - 토폴로지 문제: 이전 그래프 버전으로 롤백 (모듈 버저닝 덕에 즉시 가능)
   - Service run 정지 (GRAPH_005): 에러 코드 분포로 원인 해소 확인 후
     `aaestro run-resume <run_id>` 로 마지막 iteration checkpoint 에서 재개

3. **Escalation**
   - P0 (Critical): 전체 run 실패, checkpoint 유실
   - P1 (High): 핵심 에이전트 다운, >50% 실패율
   - P2 (Medium): 단일 에이전트 성능 저하, 특정 tool 실패
   - P3 (Low): 경미한 품질 저하

### Debugging Tools

1. **Run Tracing**
   - `run_id` 하나로 orchestrator → runtime → agentd → protocol 로그 전체 연결
   - TraceContext 를 A2A 호출까지 전파

2. **Replay Capability**
   - Checkpoint 기반 특정 node 부터 재실행
   - 태스크 입력(TaskRequest) 저장 → 동일 입력으로 에이전트 단독 재현 (CLI 에는 아직 없다)

3. **Debug Commands**
   ```
   aaestro status                        # 그래프/에이전트 상태 요약
   aaestro run-checkpoints <run_id>      # run 의 checkpoint 목록
   aaestro run-fork <run_id> --checkpoint <id>  # 그 checkpoint 부터 새 run
   aaestro run-resume <run_id>           # 마지막 checkpoint 에서 재개
   docker logs <container>               # 에이전트 컨테이너 로그 (docker ps -a --filter label=aaestro.agent=<agent> --filter label=aaestro.replica 로 찾는다)
   ```

## Data Integrity

### Consistency Checks

1. Graph run 기록 ↔ checkpoint 존재 여부 대조 (orphan 감지)
2. 배포된 그래프의 모듈 ref ↔ registry 실재 여부 정기 검증
3. 컨테이너 실재 ↔ runtime 이 아는 에이전트 목록 대조 (유령 컨테이너 정리)

### Backup and Recovery

1. **Backup**
   - Checkpointer DB (Postgres/Redis): 일 단위 백업
   - Module registry: git 으로 버전 관리 (modules/, graphs/, agents/ 전부 커밋 대상)
   - Config: git 버전 관리

2. **Recovery**
   - 복구 절차 runbook 문서화 (`docs/en/runbooks/` + `docs/ko/runbooks/`)
   - 분기별 복구 리허설

3. **Retention**
   - Run 기록/usage 집계: 1년
   - Checkpoint: run 완료 후 30일 (재현 필요 기간)
   - 로그: 30일
