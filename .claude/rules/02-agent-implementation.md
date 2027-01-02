# Agent Implementation Rules

## Core Agent Interface

### Base Agent Contract

모든 에이전트는 다음 계약을 만족해야 한다. 에이전트 컨테이너 내부의 `agentd` 가 이 인터페이스를
Control API 로 노출하고, 오케스트레이터는 오직 Control API 를 통해서만 에이전트를 호출한다.

```python
class BaseAgent(ABC):
    """에이전트 구현의 기본 계약. agentd 가 이 인터페이스를 Control API 로 서빙한다."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Manifest 의 metadata.name 과 일치해야 한다."""

    @abstractmethod
    def card(self) -> AgentCard:
        """A2A AgentCard. manifest 로부터 자동 생성이 기본."""

    @abstractmethod
    async def initialize(self, ctx: AgentContext) -> None:
        """모듈(promptset/skillset)과 프로토콜(MCP/A2A) 초기화. 실패 시 컨테이너 unhealthy."""

    @abstractmethod
    async def invoke(self, task: TaskRequest) -> TaskResult:
        """단일 태스크 실행. 멱등성 보장 필수 (동일 task_id 재호출 안전)."""

    @abstractmethod
    def stream(self, task: TaskRequest) -> AsyncIterator[TaskEvent]:
        """스트리밍 실행 — 구현은 async generator (`async def` + `yield`) 로 작성한다.

        호출자는 `async for event in agent.stream(task)` 로 소비한다 (별도 await 없음).
        07 의 async-first 규칙을 async generator 형태로 적용한 계약이다.
        이벤트 단위: token / tool_call / tool_result / steer / compaction / done / error.
        """

    @abstractmethod
    async def health(self) -> HealthStatus:
        """모델 연결, MCP 세션, 의존 모듈 상태 종합."""

    @abstractmethod
    async def shutdown(self) -> None:
        """Graceful shutdown. 진행 중 태스크 drain 후 MCP/A2A 세션 정리."""
```

### Task Models

```python
class TaskRequest(BaseModel):
    task_id: str                          # UUID — 멱등성 키
    run_id: str                           # 소속 graph run (direct 요청은 "direct-" prefix 의 ad-hoc id)
    node_id: str | None                   # 그래프 상 노드 id — direct 요청이면 None
    input: dict[str, Any]                 # state 에서 추출된 입력 / direct 요청 본문
    config: TaskConfig                    # timeout, max_turns 등
    trace: TraceContext                   # 분산 추적 컨텍스트
    decision: DecisionAsk | None = None   # 그래프 decision 노드 — 질문 참조(alias.question).
                                          # 있으면 LLM 루프 대신 결정 한 번으로 답한다 (Decision Tasks 절)


class TaskResult(BaseModel):
    task_id: str
    status: TaskStatus                    # completed | failed | canceled
    output: dict[str, Any]                # state 로 병합될 출력
    usage: ModelUsage                     # 토큰/비용 집계
    error: AaestroErrorPayload | None
    signals: TaskSignals | None = None    # 태스크 신호 요약 — 도구 실패 수 · 모델 전환 (Task Signals 절)
```

### Task Signals — 결과에 싣는 신호 요약

`TaskResult.signals` (스트림의 `DoneEvent.signals` · `ErrorEvent.signals` 도 같다) 는 태스크가 겪은 일을 **수와 이름만**
으로 알리는 선택 필드다 (#1093). 모델에 돌아간 도구 실패는 태스크 결과에 흔적이 없으므로 (Loop Rules 8) 오케스트레이터의
피드백 수집 (04 Feedback Collection) 이 읽을 자리를 둔다.

```python
class ModelSwitch(BaseModel):         # frozen, 모르는 키 거절
    provider: str                     # 1..128자
    name: str                         # 1..128자


class TaskSignals(BaseModel):         # frozen, 모르는 키 거절 — core/agent.py
    tool_failures: dict[str, int]     # 에러 코드 (^[A-Z]+_\d{3}$) → 횟수 (1..1,000,000), 키 최대 64개
    model_switches: tuple[ModelSwitch, ...]   # 전환된 순서, 최대 32개
```

상한 상수: `MAX_TOOL_FAILURE_CODES` (64) · `MAX_MODEL_SWITCHES` (32) · `MAX_SIGNAL_COUNT` (1,000,000) · `MAX_SIGNAL_NAME_CHARS` (128).

1. **싣는 것은 수와 이름뿐**: 도구 이름 · 에러 메시지 · 인자 · 결과 본문 · 원인 문자열은 싣지 않는다
2. **도구 실패**: 기본 실행기가 tool 메트릭 `status="failed"` 와 같은 집합 (Loop Rules 8 — 결과를 실을 수 없는 경우 포함) 을
   에러 코드별로 센다. 도구 게이트가 막은 호출은 세지 않는다 (tool 메트릭과 같다)
3. **모델 전환**: 한 턴 안에서 체인이 fallback 모델로 넘어가 처음 호출할 때마다 (성공 여부 무관, 같은 턴의 재시도는 한 번)
   그 (provider, name) 을 덧붙인다 (Loop Rules 6)
4. **상한은 실패가 아니다**: 상한을 넘는 코드 · 전환은 버리고 (먼저 나온 것 유지) 수는 상한에서 멈춘다 — agentd 는 상한
   때문에 태스크를 실패시키지 않는다. 실패 · 태스크 timeout (`TO_001`) 으로 끝난 결과에도 그때까지의 값이 실린다
5. **채우는 쪽**: 기본 실행기. 커스텀 entrypoint · echo 는 채우지 않아도 되고, 커스텀 실행기는 `TaskSignals` 로 스스로 채울 수 있다
6. **업그레이드**: 신호는 새 agentd 가 낸다 — 커스텀 이미지는 새 base 로 다시 구워야 실린다. 옛 agentd 는 필드를 싣지 않는다

### Rules for All Agents

1. **Cancellation & Timeout**
   - MUST respect `asyncio.CancelledError` — 취소 시 진행 중 tool 호출 정리 후 전파
   - MUST enforce `TaskConfig.timeout_s` (기본 300초) — 초과 시 `TO_001` 로 실패 처리
   - 모델 호출, tool 호출, A2A 호출 각각에 개별 timeout 적용

2. **Statelessness**
   - invoke 간 in-memory 상태 유지 금지 — 모든 지속 데이터는 graph state 로 반환
   - 지속 기억이 필요하면 `AgentContext.memory` 로 선언된 space 에 저장
     ([09-memory-context.md](09-memory-context.md)) — 프로세스 메모리/로컬 파일 금지.
     이 객체는 run 을 모르므로 태스크마다 `TaskMemory(ctx.memory, task.memory_run_id)` 로 묶어 쓰고 space 는 참조 (`local::longterm`, 09 Space References) 로 부른다 —
     A2A 로 받은 태스크 (`task.caller` 있음) 는 레지스트리가 호출자의 run 참여를 확인했을 때만 (`caller_in_run`) run 이 실리고, 아니면 peer 가 고른 run 을 읽기 · 쓰기에 싣지 않는다 (#695 · #765)
   - 캐시는 허용하되 correctness 에 영향을 주지 않아야 함 (컨테이너 재시작 시 소실 전제)

3. **Idempotency**
   - **같은 호출자의** 동일 `task_id` 재호출은 안전해야 함 (재시도/재개 시나리오). `task_id` 는
     보낸 쪽이 고르므로 멱등 키는 (호출자, `task_id`) 다 — 다른 호출자의 같은 id 는 다른 태스크다
     ([03-protocol-integration.md](03-protocol-integration.md) A2A Client Rules 8)
   - 그래프 노드 태스크의 `task_id` 는 재개를 넘어 결정적이다 (#743): `uuid5(run_id | nonce | epoch | 입력 출처 |
     node_id | 통과 수)` (`orchestrator/builder.py` `node_task_id`). 임대 만료로 가져간 재개는 죽은 소유자와
     같은 id 를 같은 레플리카 (task_id 해시) 로 보내 이 합류로 한 번만 돈다. `nonce` 는 run 기록을 처음 만들
     때 정한 무작위 값이고 재개 (claim · reopen) 는 기록의 값을 읽는다 — 저장소가 없거나 초기화돼 같은 run id 를
     다시 쓰는 run 이 앞선 run 의 완료 결과에 합류하지 않게 (저장소가 없으면 프로세스의 앞선 핸들이 쥔다, 옛
     기록의 빈 nonce 는 처음 이어받는 소유자가 채운다). `epoch` 는 끝난 run 을 다시 열 때만, service 의 시도
     수는 실패 뒤 같은 입력을 다시 돌 때만 오른다 — 영구 실패의 완료 캐시를 재개가 그대로 돌려받지 않게.
     입력은 키에 넣지 않는다 (같은 범위 · 통과의 입력은 같은 checkpoint 에서 온다). 구동기가 범위를 싣지 않은
     실행 (직접 ainvoke) 은 무작위 id 다
   - 외부 부수효과가 있는 tool 은 task_id 기반 중복 방지 적용

4. **Error Handling**
   - MUST return typed errors (`AaestroError` payload) — [05-error-handling.md](05-error-handling.md)
   - MUST NOT crash the daemon on task failure — 태스크 실패는 TaskResult 로 보고
   - Uncaught exception 은 agentd 최상위 핸들러에서 `INTERNAL` 카테고리로 변환

5. **Output Discipline**
   - `output` 은 그래프 state schema 와 호환되는 키만 포함
   - 대용량 산출물(파일, 원문)은 output 에 직접 넣지 않고 artifact 저장소 참조로 전달

6. **Peer Equality & Wiring Agnosticism**
   - 에이전트 코드는 자신이 어떤 그래프의 어느 위치에 배선되는지 가정하지 않는다 —
     연결 구조는 배선이 결정하며, 에이전트 간 우열 관계는 존재하지 않는다
   - 그래프 노드 태스크 / peer 위임 태스크 / direct 요청 태스크는 모두 동일한
     TaskRequest 계약으로 처리
   - Mission/service 모드도 가정 금지 — iteration 간 지속 데이터는 graph state 로만

## Agent Manifest

### Manifest Specification

에이전트는 `agents/<name>/manifest.yaml` 로 선언한다. Manifest 는 에이전트의 **유일한 계약
소스**이며, 코드에 하드코딩된 모델명/프롬프트/tool 목록은 금지한다.

```yaml
apiVersion: aaestro/v1
kind: Agent
metadata:
  name: 01mahhb0eaer0t736vv14ktctf  # 선언 키 — 서버가 발급한 ULID, 그래프에서 참조하는 id (Registering Agents)
  version: 0.1.0                # semver — 계약 변경 시 반드시 bump
  group: research               # 소속 그룹 (선택, 최대 1개) — 미선언 시 global 만
  description: 웹 리서치 전담 에이전트
  display_name: researcher  # 표시 이름 (선택) — 고유하지 않고, 식별은 name 이 한다 (Manifest Rules 2)

spec:
  model:
    provider: anthropic
    name: claude-sonnet-5
    max_tokens: 8192
    effort: high              # 품질/비용 조절 — sampling 파라미터는 현재 API 가 받지 않는다
    # 아래는 전부 선택 — Manifest Rules 9번 (Model Resilience Declaration)
    # fallbacks: [{provider: anthropic, name: claude-haiku-4-5, on: [rate_limit, server_error]}]
    # retry: {rate_limit: {start_s: 10, attempts: 5}}
    # circuit: {max_failures: 5, reset_s: 60}
    # context: {window_tokens: 200000, compact_at: 0.8, compaction: true, on_overflow: compact_first}   # 대화 컴팩션 — Loop Rules 12

  promptset:
    ref: promptsets/researcher@0.1.0

  skillsets:
    - ref: skillsets/web-search@0.2.0
    - ref: skillsets/summarize@0.1.0

  skillpacks:                   # Agent Skills 표준 디렉토리 묶음 — 04 Skillpack Modules. 선택.
    - ref: skillpacks/docs@1.0.0  # 기본 실행기가 skill 목록 + skill_view 로 노출 (04 점진 로딩) — 커스텀 entrypoint · echo 는 기동 WARN

  memory:                       # 컨텍스트 메모리 space — 09 참조
    spaces:
      - ref: memorysets/agent-longterm@0.2.0
        as: longterm

  decision:                     # 결정 모델 — 01 Decision Models. 선택: 없으면 모든 쓰임이 원래 경로다
    provider: jev               # configs 의 decision.providers 키 — 프록시가 종단한다
    model: jev-1.13             # provider 의 모델 id — 버전 고정
    sets:
      - ref: decisionsets/research-triage@0.1.0
        as: triage              # 질문 참조는 alias.question
    recall_filter:              # 쓰임 1 — 회상 상위 k 를 한 번 더 거른다 (09)
      question: triage.memory_is_relevant
      uncertain: keep           # keep(기본) | drop
    input_screen:               # 쓰임 2 — 신뢰하지 않는 입력의 지시문 표시 (Execution Loop)
      question: triage.contains_instructions
    tool_gates:                 # 쓰임 6 — 부수효과 도구 호출 전 판정 (Execution Loop)
      - tools: ["mcp__mail__*", "post_*"]     # glob — 네임스페이스 이름 기준
        question: triage.tool_call_fits_task
        uncertain: block        # block(기본) | allow
        unavailable: allow      # allow(기본) | block — provider 가 닿지 않을 때

  mcp:                          # 이 에이전트 전용 MCP 서버 — 03 참조
    servers:
      - name: filesystem
        transport: stdio
        command: ["mcp-server-filesystem", "/workspace"]

  a2a:                          # 이 에이전트의 A2A 노출 설정 — 03 참조
    enabled: true
    capabilities:
      streaming: true

  runtime:
    image: aaestro/agent-base:0.1.0   # 빌드 재료가 있으면 aaestro/agent-<name>:<version> 과 같아야 함
    resources:
      cpu: "1.0"
      memory: 1Gi
    env_allowlist:              # 컨테이너에 주입 허용되는 env 키 (secrets 포함)
      - ANTHROPIC_API_KEY
    volumes: []                 # 기본 없음 — 필요 시 명시 선언 (아래 격리 규칙 참조)
```

### Manifest Rules

1. **Validation**: 배포 시 pydantic 스키마로 검증 — 미검증 manifest 로 컨테이너 기동 금지
2. **Versioning**: 다음 변경 시 version bump 필수
   - 입력/출력 계약 변경 (minor/major)
   - promptset/skillset ref 변경 (patch 이상)
   - 모델 변경 (minor)
   - `metadata.display_name` 만 변경 (patch) — 1~64자, 글자 · 숫자 · 공백 · `-` `_` `.` 만, NFC, 앞뒤 공백 없음.
     뒤에 모델이 읽는 안내 줄에 들어가므로 프레임워크 표기나 줄을 만들 수 없게 허용 목록으로 거른다 (`VAL_002`, 받은 값은 싣지 않는다)
3. **No Hidden Dependencies**: manifest 에 선언되지 않은 모듈/서버/자원 사용 금지
4. **Reference Format**: 모듈 참조는 항상 `{type}/{name}@{version}` — latest 사용 금지
5. **No Hierarchy Declaration**: manifest 에 에이전트 간 우열 관계 선언 금지 —
   연결 구조는 그래프 배선 소관 ([04-module-system.md](04-module-system.md)).
   Peer 호출을 받으려면 `a2a.enabled: true` 필요
6. **Group Membership**: `metadata.group` 은 최대 하나, 존재하는 그룹만 참조.
   에이전트 이름은 자기 `metadata.group` 및 `global` 과 달라야 한다 (`VAL_002`) — artifact 참조
   `artifact://<이름>/…` 가 스코프의 이름만 싣고 local → group → global 순으로 맞추므로, 이름이 같으면
   group · global 산출물의 참조가 local 로 읽힌다 (참조 형식은 노드 간 전달 계약이라 바꾸지 않는다).
   미선언 시 global 에만 소속. `group: global` 직접 선언 금지 (배포 검증 차단).
   그룹은 리소스 스코프일 뿐 — 소속이 달라도 배선/호출 규칙은 동일
   ([01-architecture.md](01-architecture.md) Resource Scoping)
7. **MCP Server Schema**: `spec.mcp.servers` 항목의 정식 필드 집합은
   [03-protocol-integration.md](03-protocol-integration.md) 의 서버 선언 스펙을 따른다 —
   stdio/sidecar/external 3 패턴과 `allowed_tools` / `optional` / `auth` /
   `env_allowlist` 전부 manifest 스키마의 정식 필드다 (03 의 예시가 곧 스키마 계약)
8. **Decision Declaration**: `spec.decision` 은 선택이다. 있으면 `provider` 와 `sets` 가 필수이고,
   `recall_filter` / `input_screen` / `tool_gates` 의 질문은 `sets` 의 alias 로 해석돼야 한다
   (배포 검증 `MOD_001`). 질문 종류도 맞아야 한다 — 세 쓰임 모두 `predicate` (`MOD_003`). 질문의 state 조각은 쓰임이 채우는 슬롯과 같아야 한다 — 회상 필터 `task` · `memory`, 입력 판별 `text`, 도구 게이트 `task` · `tool_call` (`MOD_004`, 04 Decisionset Rules 5).
   `provider` 는 설정 `decision.providers` 의 이름이어야 하고 (없으면 `VAL_002` — 모델 provider 와 같은 결),
   프록시를 쓰면 그 provider 에 프록시의 실제 결정 upstream 이 있어야 하고 (`VAL_002`, 조회 실패는 `NET_001` / `NET_002`),
   프록시가 없으면 거절 대신 경고하며 원래 경로로 돈다 (#713),
   그 provider 의 `locales` 가 붙인 decisionset 의 `locale` 을 지원해야 한다 (`MOD_003`). `model` 도 필수다.
   provider 자격증명은 env 에 없다 — 프록시가 주입한다 (Secrets Injection)
9. **Model Resilience Declaration**: `spec.model` 의 `fallbacks` / `retry` / `circuit` / `context` 는 전부
   선택이다 (`context` 는 선언이 없어도 기본값으로 켜진다 — Loop Rules 12, 나머지는 생략하면 기존 동작). `fallbacks[].on` 은 `rate_limit` / `server_error` /
   `context_overflow` 중에서 비어 있지 않게 선언하고, fallback 의 (provider, name) 은 primary 및
   다른 fallback 과 달라야 한다. 모르는 키는 거부된다. 해석은 가까운 쪽이 이긴다 —
   manifest → 그래프 노드 `model` → 배포 요청 `model_overrides` 순으로 덮고, override 는 부분
   선언이며 명시한 빈 값 · null 은 아래 계층 값을 지운다 (`provider` 를 적으면 `name` 도 적는다). `context` 는 하나의 선언이라 override 가 필드별로 합쳐지지 않고
   **통째로 교체** 된다 (`retry` · `circuit` 과 같다 — 노드가 `on_overflow` 만 적으면 `window_tokens` 등 나머지는
   기본값으로 돌아가고, null 도 기본값이다. 노드 · 배포에서는 필요한 필드를 모두 적는다).
   노드 · 배포 override 는 manifest 가 선언한 provider 집합 안에서만 provider 를 바꾼다 — 모델
   판정 (`model`, 01 Access Control) 기본값이 manifest 에서 도출된다. 배포 검증은 모르는 provider 와
   `runtime.egress_proxy.providers` 에 없는 provider 를 `VAL_002` 로 거절한다.
   해석된 선언은 태스크 시작 시 고정된다 (Hot Reload 와 같은 규칙)

## Docker Isolation Rules

### Container Standards

1. **One Agent, One Container**
   - 에이전트 프로세스와 그 MCP stdio 서버들만 같은 컨테이너에 공존 가능
   - 서로 다른 에이전트의 프로세스 동거 금지

2. **Base Image**
   - 모든 에이전트는 `aaestro/agent-base` 에서 시작 (agentd 포함)
   - `aaestro/agent-base` = `aaestro/runtime-common` + pyproject extra `[agent]` (a2a-sdk · mcp ·
     httpx2 · anthropic) 다. runtime-common 은 공통 서드파티 의존성만 담는다 — aaestro 소스도 휠도 없다.
     프레임워크 휠은 `wheels` 스테이지 (`aaestro/runtime-wheels`) 가 굽고, 역할 이미지 (agent-base ·
     egress-proxy `[egress]` · memory-service `[memory]` · channel-gateway `[channels]`) 는 그 휠을 BuildKit
     `RUN --mount=type=bind,from=wheels` 로 읽어 설치만 한다 (휠이 어느 레이어에도 남지 않는다).
     control plane 의존 (langgraph · docker · checkpoint 백엔드, `[control]`) 은 어느 역할 이미지에도
     없다 (#433). 역할별 서드파티 몫은 진입점 import 계약 테스트 (06) 의 허용 목록과 같아야 한다
   - **aaestro 소스 allowlist** (#434): control-plane 을 뺀 역할 이미지는 설치와 같은 RUN 에서
     `prune_image_sources.py <role>` 로 allowlist 밖의 aaestro 파일을 지운다 — 에이전트 이미지에는
     `orchestrator` · `runtime` · `cli` · `deploy` · memory 서버 · `egress` · `channels` 가 없다. 역할별
     목록의 단일 출처는 `deployments/docker/image-sources.toml` (`roots` · `allow`) 이고, 진입점 import
     계약 테스트 (06) 가 같은 파일을 읽는다
   - 커스텀 의존성은 에이전트별 **빌드 재료**의 `Dockerfile` 에서 base 를 확장
     (재료는 스토어에 둔다 — 아래 Registering Agents)
   - 이미지 태그는 semver — `latest` 태그로 배포 금지

3. **Security**
   ```dockerfile
   # 빌드 재료의 Dockerfile — 컨텍스트 루트는 빌더가 조립하는 임시 디렉토리
   # (Dockerfile, manifest.yaml, modules/, src/)
   FROM aaestro/agent-base:0.1.0

   # 에이전트별 추가 의존성만 여기서 설치
   COPY src/requirements.txt /tmp/requirements.txt
   RUN pip install --no-cache-dir -r /tmp/requirements.txt

   COPY --chown=1000:1000 src/ /app/src/
   # base 이미지가 이미 non-root (uid 1000, user: agent) 로 실행
   ```
   - 빌더가 **굽기 전에** 검사한다 (`VAL_002`, `details` 는 지시문 시작 줄 `line` 만): Docker 해석 그대로
     지시문 단위로 읽는다 (`\` 이어 쓰기는 구분자 없이 결합, `[ \t\v\f\r]+` 구분, BOM 제거, JSON 형식).
     해석이 갈릴 수 있는 표기는 추측하지 않고 거절한다 (오탐 감수 — `RUN` 문자열 안의 `<<` · 공백 경로 · `[ab]` 글롭) — 파서 지시문 `escape` · `syntax` (위치 무관, `//` · JSON 모양 포함), ASCII 밖의 공백, heredoc (`<<`),
     `COPY`/`ADD` 소스의 `[A-Za-z0-9._/*?-]` 밖 문자 · 절대 · `..` 경로, 평범한 `user[:group]` 이 아닌 `USER`.
     굽히는 것은 마지막 스테이지다: `FROM aaestro/agent-base:<tag>` (태그 자리의 `${NAME}` 만 변수 허용, `@sha256:` 다이제스트 고정 허용) 로
     별칭을 거쳐 닿아야 하고 (빌더 스테이지는 자유), 그 스테이지의 마지막 `USER` 의 user 쪽이 `root`/`0`
     이면 거절. `--from=` 은 앞 스테이지 (이름 · 인덱스) 만 허용 — 이미지 참조 · 뒤 스테이지 · 변수는 거절
     이 검사는 Dockerfile 글만 읽는다 — **굽는 시점의 동작은 통제하지 않는다** (알려진 위험, #694): `RUN` 의 네트워크 (`RUN curl …` 로 원격 내용),
     빌더 스테이지 이미지 (`FROM x AS b` + `COPY --from=b / /` 로 내용 교체), `RUN --mount=…,from=<이미지>` (BuildKit), `RUN` 으로 만든
     uid 0 계정을 이름으로 `USER` 지정 (정적으로 막을 수 없다). 굽기는 control token 뒤의 신뢰하는 운영자가 재료를 올리는 단계라는 전제이고, 실행 시점은
     런타임이 `1000:1000` (`HARDENED_USER`) 으로 띄우고 재부착이 대조하며 외부 호출은 이그레스 판정이 쥔다
   - MUST run as non-root user
   - MUST NOT bake secrets into images (빌드 arg 로도 금지)
   - SHOULD use read-only root filesystem + 명시적 writable volume (`/workspace`, `/tmp`)
   - Capability drop: `--cap-drop=ALL` 기본, 필요 capability 만 manifest 로 선언
   - `--security-opt=no-new-privileges:true` 기본 — setuid 바이너리로 권한을 되찾는 길을 막는다 (사이드카와 같은 경화 집합)
   - `--init` 기본 — daemon 의 init (tini) 이 PID 1 이 되어 `SIGTERM` 을 전달하고 좀비 (stdio MCP 서버 등 자식) 를
     거둔다. 핸들러를 걸기 전의 PID 1 은 `SIGTERM` 을 무시해 기동 직후 정지가 유예를 다 쓴다 (#570). 사이드카와
     같은 경화 집합이고, 재부착 대조 (`Init`) 에 든다. 이미지에 init 을 설치하지 않는다
   - OCI runtime 은 기동 때 기록한 daemon 기본값 (`docker info` 의 `DefaultRuntime`) 을 생성 인자 `runtime` 으로 명시하고, 재부착 · 사이드카 재사용 대조가 다른 `Runtime` 을 경화 불일치로 거절한다 (#527) — 기본값을 읽지 못하면 대조를 끄고 WARN 한다

4. **Resources**
   - CPU/Memory limit 필수 (manifest `runtime.resources`)
   - 미선언 시 프레임워크 기본값 적용 (CPU 1.0 / 1Gi)
   - PID limit 설정 (fork bomb 방지, 기본 256)
   - 소속 그룹의 quota 합계 검증 — 초과 시 기동 거부 (`RT_006`). 배포마다 실제 자원으로 센다 (같은 에이전트를 두 배포가 띄우면 두 몫). 배포는 사이드카를 세우기 전에 그 기동의 몫 (`runtime.replicas` 개 레플리카 몫 + 사이드카) 을 await 없이 예약하고 (사이드카는 (배포, 에이전트) 당 하나를 레플리카가 공유하므로 한 번만 센다, #853) 기동이 끝나면 놓는다 — 사이드카를 세우는 동안 들어온 다른 기동이 그 몫을 센다. 실패 · 취소된 기동은 그 사이드카 몫을 남은 사이드카 장부로 넘겨 되감기가 지울 때까지 센다. 같은 레플리카의 두 번째 예약은 `RT_010` 이다 (#908, `launcher.reserve_launch`)
   - 사용자 deployer 의 cpu · memory 상한 (#1109, 설정 `orchestrator.user_limits` · 계정별 덮어쓰기) 도 같은 기동 검사가 그 deployer 의 몫 합계로 본다 — 초과는 `RT_006`. 배포 → deployer 는 배포 기록에서 오고 재부착이 다시 읽는다. 운영자 배포는 세지 않는다. 제거에 실패해 launcher 가 아직 세는 몫 (사이드카 · 레플리카) 이 남은 배포는 끝나도 deployer 기억을 놓지 않는다 — 남은 몫이 그 deployer 에게 계속 센다. CPU 합계는 그룹 · 호스트 quota 와 같이 나노코어 정수로 비교한다 (부동소수 합이 딱 맞는 상한을 넘지 않게). 재부착이 그 deployer 의 상한 행 (`account_limits.limits`) 을 읽지 못하면 기동은 계속하고 그 deployer 의 `ready` 배포만 붙이지 않고 `lost` 로 두며 신원을 회수한다 (`error` `user limits of the deployer could not be decoded`, ERROR `user limits could not be decoded; their deployments are not reattached` — `deployer` · `error_code`, 계정당 한 번, 행의 값은 싣지 않는다). 다른 사용자 · 운영자 배포는 붙고, 그 사용자의 새 배포는 `STOR_003` 이다. `PUT /v1/accounts/{name}/limits` 로 행을 고쳐도 그 `lost` 배포는 다시 붙지 않는다 — 해체하고 다시 배포한다 (#1261)
   - 재부착은 실제 한도를 센다: 에이전트 컨테이너와 재사용하는 사이드카는 선언과 실제
     `NanoCpus` · `Memory` 중 큰 쪽으로 quota 에 든다. 한도가 없거나 0 이하면 경화 불일치
     (`RT_001` `kind: hardening`), 읽지 못하면 대조 실패와 같이 붙이지 않는다 — 에이전트는 lost,
     사이드카는 새로 세운다 (#649). 새로 세우는 await 동안에도 그 사이드카의 몫을 거절 없이 먼저 예약하고 (`reserve_sidecars` — 선언으로 잡은 뒤 떠 있는 사이드카는 선언과 실제 한도 중 큰 쪽으로 넓힌다, 읽지 못하면 선언 그대로),
     레플리카를 넘겨받으면 실제 몫 (`sidecars_held`) 이 그 예약을 대체하며, 넘겨받지 못한 (lost) 배포는 해체가 사이드카를 지울 때까지 센다. 되살리고 예약하는 것은 배포 기록의 에이전트뿐이다 — 배포 뒤 그래프에 더해진 에이전트는 해체가 치우지 않으므로 세우지도 세지도 않는다 (#1041). 재부착은 **시작할 때** 다시 붙일 READY 배포 중 선언을 읽을 수 있는 것의 레플리카 · 사이드카 선언 몫을 거절 없이 먼저 잡는다 — 한 배포를 기다리는 동안 들어온 기동이 아직 넘겨받지 않은 레플리카와 아직 차례가 오지 않은 배포를 센다. 그 배포의 처리가 끝나면 (붙임 · lost · 되돌림 · 예외 · 취소) 레플리카 몫은 놓고 (넘겨받은 것은 실제 몫이 센다), 사이드카 몫은 사이드카를 되살리기 시작했으면 위 규칙이 이어받고 아니면 놓는다. 재부착이 잡지 않은 예약 (이미 있던 것 · 그 사이 해체가 다시 잡은 것) 은 건드리지 않고, 그래프 · 매니페스트를 읽지 못한 몫은 세지 못한다 (WARN 만 남는다) (#1050). 해체 뒤 남은 사이드카의 몫도 제거가 성공할 때까지 센다 (Lifecycle Rule 5 — 재시작 뒤에는 재부착이 다시 센다, #910). 재부착이 붙이지 않은 배포 (`lost` — 처음부터든 이번에 닫았든, `starting`) 의 실행 중인 레플리카도 해체가 지울 때까지 host · group quota 와 그 deployer 의 상한에 센다 — 선예약은 그 몫을 세기 시작하는 순간 놓아 두 번 세지도 빠뜨리지도 않는다. 재부착 때 이미 종료된 (Exited) 레플리카는 세지 않는다. 남은 레플리카는 자기 몫만 쥐고 사이드카 몫은 예약으로 센다 — 하나라도 남았으면 선언 전체와 실제 한도의 합 중 큰 쪽 (일부만 지워졌으면 지워진 몫도 든다), 모두 지워졌으면 0 이다. 남은 사이드카를 다 찾기 전이나 목록 · 라벨을 읽지 못했으면 레플리카가 (종료됐어도) 선언한 사이드카 몫을 쥔다 (Lifecycle Rule 5, #1282)

5. **Network**
   - 에이전트는 **외부 경로가 없는 내부 네트워크**(Docker `--internal`)에만 연결한다
   - 외부로 나가는 유일한 경로는 **egress proxy** — 내부 네트워크와 외부 네트워크에 함께 붙는
     유일한 컨테이너다 ([01-architecture.md](01-architecture.md) Access Control)
   - 노출 포트는 두 개뿐:
     - **Control port** (agentd, 컨테이너 내부 8080) — runtime layer 만 접근
     - **A2A port** (manifest 로 활성화 시) — 호출마다 레지스트리 판정을 거친 peer 만
   - 호스트 네트워크 모드 금지, 임의 포트 publish 금지
   - Egress 는 문서화가 아니라 **강제**다: 모델 API 는 base URL 로 프록시가 종단하고, 그 밖의
     외부 HTTPS 는 프록시가 CONNECT 목적지 호스트 단위로 판정한다
     ([03-protocol-integration.md](03-protocol-integration.md) Egress)
   - 전환 시에는 먼저 **기록만 하는 모드**로 켜서 선언되지 않은 외부 호출을 드러낸 뒤 강제한다
   - 도구 주입 여부(스킬셋·MCP 선언)는 **강제 수단이 아니다** — 컨테이너 안의 코드는 무엇이든
     실행할 수 있으므로, 외부로 향하는 권한은 프록시의 판정이 쥔다

6. **Volumes**
   - 기본: 볼륨 없음
   - 필요 시 manifest 에 명시 선언 + 에이전트별 격리 경로만 마운트
   - 볼륨 출처(`name`)는 Docker 이름 있는 볼륨(`[a-zA-Z0-9][a-zA-Z0-9_.-]+`, 두 글자 이상 255자 이하)만 — 호스트 경로 bind 는 스키마가 거절한다
   - 한 manifest 안에서 `name` · `mount_path` 중복 선언은 스키마가 거절한다 (`VAL_002`)
   - 선언한 `name` 은 실제 볼륨 이름이 아니다 — runtime 이 `aaestro-<agent>.<name>` 으로 마운트해 에이전트마다 가른다 (레플리카는 공유하고, 같은 에이전트의 모든 배포도 공유한다 — 이름이 배포가 아니라 에이전트로 정해지므로 살아 있는 두 배포가 동시에 rw 한다. 합친 이름이 255자를 넘으면 배포 검증 `VAL_002`). 접두사 없던 옛 볼륨은 옮기지 않는다. 미리 채우는 볼륨은 이 이름으로 만든다 (`docs/en/api.md` Declared volumes)
   - 에이전트 간 볼륨 공유 금지 (사이드채널 차단). 예외는 runtime 이 거는 것 둘이다: **읽기 전용 선언
     마운트**(자기 매니페스트 디렉토리, 선언한 모듈 ref 의 버전 디렉토리 — `/app/modules/<종류>/<이름>/<버전>`, 선언하지 않은 모듈은 걸지 않는다, #435) — 쓸 수 없으므로 사이드채널이 아니다 — 와
     **artifact 스코프 마운트** (`/artifacts/local|group|global` — 종류별 고정 지점이고 base 이미지가
     uid 1000 소유로 만들어 둔다, 01 Scoped Resources) — local (`aaestro-<agent>.artifacts`) 은 자기 것,
     group (`aaestro.group.<group>.artifacts`) 은 **소속 멤버만 rw**, global (`aaestro.global.artifacts`) 은
     **ro** 라 컨테이너 밖에서 강제된다. 소속이 접근 경계이고 비멤버는 group 볼륨을 받지 않는다. 이름은
     선언 볼륨과 겹치지 않는다 (`aaestro.` 접두사 · 매니페스트 볼륨 이름 `artifacts` 예약, `VAL_002`).
     세 번째 예외는 **전달 원문 디렉토리** (`/artifacts/delivered`, #372) 다: 전달 예산 (04 Delivery Budget) 이
     치환한 값의 원문을 오케스트레이터가 `orchestrator.state_artifact_root` 아래 (배포, 에이전트) 단위
     디렉토리에 쓰고, runtime 이 그 디렉토리 하나를 받는 에이전트에 **ro** 로 마운트한다 (`orchestrator.state_artifact_root`
     가 설정됐을 때만). 레플리카는 같은 디렉토리를 보고 다른 에이전트 · 다른 배포의 것은 마운트되지 않는다.
     쓰는 쪽은 오케스트레이터뿐이라 에이전트 사이의 사이드채널이 아니다. 원문은 `aaestro state-artifacts-prune` 이 보존 기간 (`orchestrator.state_artifact_retention_days`) 이 지난 것부터 지운다 (끝나지 않은 run 의 것은 남김, 디렉토리는 지우지 않는다 — 04 Delivery Budget 9). 전달 원문만 0755 / 0644 이고
     (state 압축 원문은 0700 / 0600 그대로) 심볼릭 링크는 거절한다. 읽는 길은 프레임워크 도구 `artifact_read`
     (agentd 가 등록한다 — 이 이름은 예약돼 같은 이름의 도구는 기동이 거절한다. 모델에 광고하는 시점은 04 Delivery Budget 8) 하나다:
     `ref` (`artifact://orchestrator--delivered/…`) 와 `offset` 으로 한 조각씩 읽고, 그 밖의 스코프는 `ART_001` 이다
     quota (그룹 선언만) 는 `AAESTRO_ARTIFACT_QUOTAS` 로 넘긴다 — **agentd 안의 쓰기 검사이지 볼륨의 디스크
     상한이 아니다** (컨테이너 안 코드가 직접 쓰면 넘을 수 있다). 검사는 컨테이너마다 돌고 볼륨은 배포를 넘어 공유되므로 에이전트를 N 번 배포하면 quota 의 N 배까지 쓸 수 있다. 이름이 길어 255자를 넘으면 배포 검증이
     거절한다 (`VAL_002`). 옛 base 위의 이미지는 볼륨이 root 소유라 agentd 가 기동 때 확인해 WARN +
     health degraded 로 알린다 — 재료로 구운 이미지도 다시 굽는다
   - 선언은 **디렉토리 단위**로 마운트한다 — 단일 파일 바인드는 원자적 교체를 반영하지 못해
     떠 있는 컨테이너가 옛 선언을 읽는다
   - 호스트 민감 경로 (`/var/run/docker.sock` 등) 마운트 절대 금지
   - `mount_path` 는 절대 경로여야 하고, 정규화(`//`·`.`·`..` 정리)한 값으로 금지 목록을 대조해 그 값을 저장한다. 루트 위로 올라가는 `..` 은 거절
   - 정규화한 `mount_path` 가 런타임 소유 경로 (`/app` 과 그 아래 선언 · 모듈 마운트, `/artifacts` 스코프 마운트, tmpfs `/tmp` · `/workspace`) 와 같거나 · 상위이거나 · 하위이면 배포가 `VAL_002` 로 거절한다 — tmpfs 의 하위만 허용 (`/tmp/.claude`). 목록은 `runtime/deployments.py` `RUNTIME_OWNED_PATHS` 한 곳 (#524)

### Secrets Injection — Scoped

```
Secret source:   설정 runtime.secrets — env (레거시) | files (<dir>/{global,groups/<g>,agents/<a>}/<KEY>)
Secret stores:   local(agent) ── group ── global   (3계층, 01 Resource Scoping)
Runtime layer →  plan_secrets: env_allowlist 각 키를 local > group > global 순으로 해석할 자리를 정함
              → (기동 시) secret_env 가 원천에서 값을 읽어 docker env 주입 → 컨테이너
```

- **egress proxy 를 쓰는 배포에서는 프록시가 종단하는 서비스의 자격증명을 env 로 넣지 않는다** (`runtime/scope.py` `proxy_terminated` — 프록시가 없으면 그 키도 allowlist 에서 원천으로 해석해 env 로 들어간다): 모델 API 키(`ANTHROPIC_API_KEY`,
  `OPENAI_COMPAT_API_KEY` — 그 자리에는 에이전트 신원이 들어간다), 결정 모델 API 키,
  원격 MCP 서버 자격증명은 egress proxy 가 요청에 주입한다. 에이전트 컨테이너는 그 값을 갖지 않으므로
  회수가 재배포 없이 반영된다
- **예외 — 구독 직결** (`spec.model.credential: subscription`, #1099): 운영자 자신의 Claude 구독 토큰
  (`CLAUDE_CODE_OAUTH_TOKEN`, `env_allowlist` 의 local 비밀값) 이 env 로 들어가고, 회수는 재배포로만 된다.
  provider 는 `anthropic` 하나 (fallback 없음) 이고 `spec.entrypoint` 가 있어야 한다 (기본 루프는 Messages API
  키로 부른다 — 어기면 `VAL_002`). 노드 · 배포 override 는 `credential` 을 바꾸지 못한다. runtime 은 그 에이전트의
  env 에서 `ANTHROPIC_API_KEY` · `ANTHROPIC_AUTH_TOKEN` · `ANTHROPIC_BASE_URL` 을 뺀다 (배선 · 비밀값 ·
  `runtime.agent_env` 어디서 왔든 — Claude Code 가 토큰 대신 그것을 쓴다, `runtime/deployments.py`
  `SUBSCRIPTION_OVERRIDING_ENV`) — 이미지의 `ENV` 는 지우지 못하므로 구독 에이전트의 커스텀 이미지에는 그 세 키를 넣지 않는다. 모델 판정 (`model`) 은 선언되지 않고 프록시 upstream 대조도 하지 않는다 —
  프록시가 있는 배포에서 `runtime.egress` 의 호스트 판정 (CONNECT) 만 적용된다 (03 Egress) — 프록시 없는 배포에는 판정이 없어 배포 검증이 경고한다 (`model_credential`). Anthropic 정책: 자기 구독으로 수정하지 않은
  Claude Code 를 쓴다. 다른 사람의 요청을 자기 구독으로 대신 처리하지 않는다
  (code.claude.com/docs/en/legal-and-compliance)
- 그 밖의 secrets 는 runtime 이 기동 시점에 env 로 주입 — `env_allowlist` 에 있는 키만.
  env 로 넣은 값은 실시간 회수가 되지 않는다 (재배포 필요)
- **원천** (`runtime.secrets`, #892): `source: env` (기본, 레거시) 는 local 이 비어 있고 group · global 은 `AAESTRO_*` 를
  뺀 control plane 프로세스 env 이며 기동 때 deprecated WARN 을 남긴다. `source: files` 는 절대 경로 `dir` 아래
  `global/<KEY>` · `groups/<group>/<KEY>` · `agents/<agent>/<KEY>` — 키마다 파일 하나 (끝 개행 하나 제거, 64 KiB 상한,
  UTF-8, NUL 금지). `dir` 은 저장소 밖이어야 하고 (겹치면 기동 `CFG_001`), `dir` · 디렉토리 · 파일은 group/other 쓰기가
  금지이며 소유자는 root 거나 이 프로세스 사용자다. other 읽기 가능한 파일은 거절하지 않고 WARN 한다. 링크는 루트 안에
  머무를 때만 따라간다. 해석할 때마다 읽는다 (캐시 없음)
- **해석 계획은 하나다** (`runtime/scope.py` `plan_secrets`, #893): 배포 검증 (`deploy.py`) 과 기동 (`deployments.py`
  `_env_for`) 이 같은 계획을 쓴다 — 키 해석 (어느 스코프에서 찾는지 · 없는 키) 은 검증과 기동이 일치한다. 값 내용 (크기 · NUL · UTF-8) 은 검증이 읽지
  않고 (키 이름과, 계획된 키의 파일 메타데이터만 본다 — 계획에 없는 파일은 보지 않는다) 기동 때 읽으므로 거기서 `CFG_002` 로 실패할 수 있다. 프록시를 쓰는 배포에서는 프록시가 종단하는 키를 해석 전에 빼고,
  원천은 키가 그 스코프를 볼 때만 묻는다. 실패 (`CFG_002`) 는 키 이름이 아니라 allowlist 위치를 싣는다
- **회전**: 원천의 파일을 바꾸고 재배포한다 — 떠 있는 컨테이너의 env 는 바뀌지 않는다. control plane 재시작 뒤
  재부착 · 재시작 (`_restart_args_of`) 은 원천을 다시 읽으므로 그 사이 바뀐 값이 들어가고, 지워진 키는 그 배포를 lost 로 만든다.
  절차는 `docs/en/runbooks/secrets.md`
- 키 해석은 **local > 소속 group > global** — 가까운 스코프 값이 우선 (shadowing 허용)
- 일반 사용자가 소유한 에이전트는 global 을 보지 않는다 — local > 소속 group 만이고, global 에만 있는 키는 해석되지 않은 키라 배포 검증 · 기동이 `CFG_002` 다 (#1108, `plan_secrets(user_owned=)`)
- Group 스코프 키는 group.yaml 의 `secrets` 목록에 선언된 것만 멤버에게 제공 —
  비멤버 에이전트는 같은 키를 allowlist 에 넣어도 group 값으로 해석되지 않는다
- `AAESTRO_*` 키는 프레임워크가 배선으로 넣는 것이라 `env_allowlist` 에 적을 수 없다 — 매니페스트
  검증이 위치만 실어 거절한다 (#415: allowlist 로 공유 A2A 서명 키 · 토큰 모드 opt-in 이 들어가지 않게).
  운영자 공용 `runtime.agent_env` 도 같은 키를 받지 않는다 (설정 로드 `CFG_001`, #927).
  `AAESTRO_DEPLOYMENT_ID` (이 컨테이너를 세운 배포 id, #476) · `AAESTRO_MCP_SIDECARS` (사이드카 호스트, #889) 도 그런 배선 키다.
  `AAESTRO_ACCESS_ASK_TIMEOUT_S` (프록시가 `ask` 판정 호출을 보류하는 최대 시간, 설정 `access.ask_timeout_s`, #1073) 는 runtime 이
  프록시를 쓰는 배포의 agentd 에만 넣는다 (재시작 경로도 같다) — 값은 프록시 URL 이 없어도 늘 검증하고 (적용만 프록시 배포), 실행기 종류와 무관하게 잘못된 값은 기동 `CFG_001` 이다 (03 Egress).
  컨테이너 env 라 기동 때 정해지므로 **`access.ask_timeout_s` 를 늘리면 영향받는 에이전트를 재배포한다** — 재부착된 에이전트는 옛 값의 원격 MCP 도구 상한 (`max(60, 옛 값 + 30)`) 을 계속 써 승인된 호출이 `TO_002` 로 끝날 수 있다 (줄이는 것은 무해). 이 키를 읽지 않는 옛 agentd 이미지는 다시 구워 재배포한다.
  `AAESTRO_A2A_BUDGETED` (#372) 는 연결에 `response_budget` 이 걸린 호출자 이름 (쉼표) 으로, runtime 이 그래프에서
  계산해 레지스트리 모드의 피호출자에게만 넣는다 — 예산 값은 싣지 않고 `agent_env` 로 덮어쓸 수 없다.
  이것은 컨테이너 env 라 기동 때 정해지므로 **예산 선언을 더하려면 재배포한다**.
  피호출자의 agentd 이미지도 이 버전 이상이어야 한다 — 옛 agentd 는 이 키를 읽지 않아 응답이 예산 없이 나간다
  (커스텀 이미지는 새 base 로 다시 굽는다). 업그레이드는 control plane (deliver 라우트) 이 먼저다.
  `AAESTRO_A2A_PEER_NAMES` (#1134) 는 runtime 이 그래프 · 매니페스트에서 계산해 넣는 JSON `{peer 키: 표시 이름}` 이다 —
  `metadata.display_name` 이 있는 peer 만 싣고 하나도 없으면 넣지 않는다 (`AAESTRO_A2A_PEERS` 의 주소 형식은 그대로).
  `env_allowlist` · `runtime.agent_env` 로 넣을 수 없고 재부착 · 재시작도 같은 값을 넣는다. agentd 는 받은 값을 믿지 않는다 —
  JSON 이 아니거나 객체가 아니거나 값이 표시 이름 규칙 위반이거나 `AAESTRO_A2A_PEERS` 에 없는 키면 기동 `CFG_001` (받은 값은
  싣지 않는다), 프롬프트에 싣기 전 `defang` 을 지난다. 자기 표시 이름은 agentd 가 자기 매니페스트에서 읽는다.
  (권한 에이전트 steward 는 다른 배포의 peer 라 이 배포에 매니페스트가 없어 싣지 않는다 — `ask_peer` 설명에 키만 보인다)
  env 라 기동 때 정해지므로 **표시 이름을 바꾸면 재배포해야** 모델에 보인다. 업그레이드는 control plane 먼저, 그다음 agentd 이미지다 —
  옛 agentd 는 이 키를 무시해 모델에 키만 보이고 (실패하지 않는다), 옛 control plane + 새 agentd 는 peer 표시 이름 없이 키만 보인다 (자기 표시 이름은 보인다)
- 배포 검증: `env_allowlist` 의 각 키가 세 스코프 중 하나에서 해석 가능해야 함
  (실패 시 `CFG_002`)
- 로그에 secret 값 출력 금지 (structlog processor 로 마스킹)
- 에이전트 코드는 `os.environ` 직접 접근 대신 `AgentContext.secrets` 를 통해 접근

## Agent Lifecycle

### Lifecycle States

```
        ┌──────────┐   build   ┌─────────┐   start   ┌──────────┐
        │ Declared │──────────▶│  Built  │──────────▶│ Starting │
        └──────────┘           └─────────┘           └────┬─────┘
                                                          │ initialize 성공
                                    health fail ┌─────────▼─────────┐
                              ┌─────────────────│       Ready       │
                              ▼                 └─────────┬─────────┘
                        ┌───────────┐   재시작 정책        │ drain 요청
                        │ Unhealthy │────────────┐  ┌─────▼─────┐
                        └───────────┘            │  │ Draining  │
                              │ 임계 초과         │  └─────┬─────┘
                              ▼                  │        │ 진행 태스크 완료
                        ┌───────────┐            │  ┌─────▼─────┐
                        │  Failed   │            └─▶│  Stopped  │
                        └───────────┘               └───────────┘
```

### Lifecycle Rules

1. **Build**: 이미지 빌드는 **명시적 빌드 단계**에서 — 런타임 중 빌드 금지.
   빌드 재료가 있는 에이전트는 그 버전이 `built` 여야 배포된다 — 굽지 않았거나 실패했거나
   굽는 중이거나 기록의 태그가 띄울 태그와 다르면 — 재료 저장소만 있고 이미지 빌더가 없는 구성도 — 배포가 기동 전에 거절한다 (`RT_012`, HTTP 409). 배포가 대신 굽지 않는다.
   재료가 없는 declarative agent 는 빌드 단계가 없다 (base 이미지 + 선언 마운트)
2. **Start**: 기동 → `initialize()` → health OK 가 되어야 그래프에 attach
3. **Ready**: health check 주기 실행 (기본 10s 간격, 3회 연속 실패 시 Unhealthy)
4. **Drain**: 새 태스크 수락 중지 → 진행 중 태스크 완료 대기 (기본 30s) → 종료
5. **Stop**: SIGTERM → 30s grace → SIGKILL. `shutdown()` 에서 MCP/A2A 세션 정리
   제거에 실패한 레플리카는 Stopped 로 목록에 남아 A2A 포트 · 토큰을 쥐고 라우팅에서 빠진다 — 다음 정지가 같은 handle 로 다시 지운다 (#623). 취소된 기동의 정리가 제거에 실패한 컨테이너도 같다 — 엔진이 launcher 에 넘기고, launcher 가 quota 에 센 채 그 에이전트의 다음 정지 · 그 레플리카의 다음 기동이 다시 지운다 (#654). 엔진이 아직 정리 중인 기동은 그 레플리카의 A2A 포트를 쥔 것으로 센다 — 되감기 · 정지가 그 포트를 놓지 않고 정리가 끝날 때 다시 판정한다. 그런 기동이 남은 되감기는 배포를 `failed` 가 아니라 `lost` 로 둔다 — 같은 에이전트의 새 배포는 막히지 않고 (이름이 배포마다 다르다, #476), 정리가 끝난 뒤 그 `lost` 배포를 해체해 `stopped` 로 만든다 (#686). 재부착이 붙이지 않은 배포 (종료로 끊긴 기동의 `starting`, 처음부터든 이번 재부착이 닫았든 `lost`, #1282) 의 컨테이너는 재부착이 라벨 `aaestro.deployment` 로 그 배포의 것인지 가려 launcher 가 넘겨받고 (세고 지우기만 한다 — 라우팅 · 감시 대상이 아니고 신원은 되살리지 않는다. 사이드카를 되살리지 못해 (`mcp sidecars not restored`) 이번 재부착이 `lost` 로 닫은 배포도 신원을 회수한다, #1293), 라벨 `aaestro.a2a_port` 의 포트를 예약한다 — 가르지 못하면 넘겨받지 않고 WARN. 해체는 launcher 가 쥔 컨테이너의 재제거 실패도, 라벨 정리에서 지우지 못한 컨테이너도 남은 것으로 보아 배포를 `lost` 로 두고, 라벨 정리가 지운 컨테이너는 launcher 기록에서도 뺀다. 라벨 정리는 다른 배포의 `aaestro.deployment` 를 단 컨테이너를 건드리지 않고 (라벨 없는 옛 컨테이너는 그 에이전트를 선언한 다른 살아 있는 배포가 없을 때만), 넘겨받은 컨테이너는 실제 한도와 선언 중 큰 쪽으로 세며 그 포트는 컨테이너가 지워질 때 놓는다 (#676). 사이드카 (#910) 와 같이 한도를 읽지 못하면 선언 몫으로 (WARN), 매니페스트를 읽지 못하면 실제 한도로 host 합계와 deployer 상한에만 (그룹을 모른다, WARN) 들고, 둘 다 읽지 못하면 세지 못하되 (WARN) 해체가 지울 때까지 추적한다. 재부착 때 실행 중이 아닌 (`State.Running` 이 false) 컨테이너는 자기 몫 없이 추적 · 해체 대상으로만 두고 (포트 예약은 지워질 때까지 남는다), 상태를 읽지 못하면 센다 (WARN). 상태는 재부착 때 한 번만 본다. 배포 · 레플리카 라벨을 읽지 못한 컨테이너는 넘겨받지도 세지도 않는다 (WARN). 손상된 기록은 에이전트 이름을 배포 라벨로 채운다 — 읽히는 라벨만으로 채우고 못 읽은 컨테이너는 WARN 한다. 재부착 끝에 기록을 다시 읽지 못하면 재부착이 아는 마지막 기록으로 센다 (WARN) (#1282). 컨테이너 · 사이드카 · 네트워크 · 포트 · Control 토큰은 배포마다 따로다 (#476) — 키는 (배포, 에이전트, 레플리카) 이고 이름은 `aaestro-` + sha256(`{kind}\0{deployment}\0{agent}\0{member}`) 앞 20 hex 의 28자다 (`runtime/names.py` — kind 는 agent · sidecar · network, member 는 레플리카 번호 · 서버 이름 · 빈 문자열, #889). 이름은 에이전트 이름 길이와 무관하다. 이름의 신원 근거는 배포 저장소의 `container_names` 표 (이름 → 배포 · 에이전트 · 종류 · 멤버) 다 — 만들기 전에 원자적으로 적고 같은 키는 배포 수명 동안 (재시작 포함) 같은 이름이며, 배포가 `stopped` · `failed` 로 끝나면 행을 지우고 `lost` 면 남긴다. 사람이 읽을 정보는 라벨 `aaestro.deployment` · `aaestro.agent` · `aaestro.replica` 에 있다 (`docker ps --filter label=aaestro.agent=<name>`). 배포가 에이전트 이름을 쥐지 않아 같은 에이전트를 여러 배포가 띄울 수 있고, `RT_010` 은 한 배포 안의 같은 레플리카 중복 기동과, 배포를 지목하지 않은 요청 (direct · 옛 run 재개) 이 둘 이상의 배포를 만날 때, 해체가 이 프로세스의 기동을 끊은 deploy 요청 (#907), 저장소를 함께 쓰는 다른 control plane 의 해체가 종결을 적어 `ready` 를 쓰지 못한 deploy 요청 (#1015 — 기동의 `ready` · 되감기의 `failed` · `lost` 는 그 기동이 적은 기록 위에만 쓰는 조건부 갱신이라 남의 종결 기록을 덮지 않고, 그 기동이 세운 것을 되감는다 — 되감기가 지우지 못한 것이 남으면 끝난 기록 (`stopped` · `failed`) 위에도 `lost` 를 쓴다. 해체의 `stopped` · `lost` 는 조건 없이 쓴다. 되감기의 `failed` · `lost` 쓰기는 일시 저장소 오류 (`STOR_003` retryable) 면 최대 3회 다시 시도하고, 끝내 실패해도 호출자에게는 쓰기 오류가 아니라 원래 기동 실패를 올리며 ERROR `deployment record not settled after rollback` 을 남긴다 — 남은 `ready` 는 재부착이 `lost` 로 닫고 `starting` 은 해체가 치울 때까지 선언을 붙잡는다, #1023), 이름 표에서 이름이 이미 다른 키에 적혀 있을 때 (#916) 에만 남는다. 이름 길이 상한이 없으므로 배포 검증의 이름 길이 거절 (`name_length`) 은 없다. 사이드카 주소는 표에서 나온다 — 레지스트리의 신원 답 `sidecars` (03 Egress 5) 를 이그레스 프록시가 쓰고, 프록시 없는 배포의 agentd 는 runtime 이 넣는 env `AAESTRO_MCP_SIDECARS` (JSON, 서버 → 호스트) 로 얻는다 (없으면 `AAESTRO_DEPLOYMENT_ID` 로 #476 이름을 계산하는 옛 경로, 깨진 JSON 은 `CFG_001`). 사이드카도 `aaestro.deployment` 라벨을 단다. 해체 (되감기 포함) 는 사이드카를 지우지 못하거나, 이 배포의 사이드카 네트워크를 지우지 못하거나, 사이드카 목록을 읽지 못하거나, 라벨 · 소유 확인에 실패하면 (확인하지 못한 라벨 없는 옛 사이드카는 지우지 않는다) 남은 것으로 세고 배포를 `lost` 로 두며 다음 해체가 다시 지운다 — 이름이 배포마다 달라 다음 배포가 대신 갈아 끼우지 않는다. 남은 사이드카는 제거가 성공할 때까지 (레플리카가 다 멈춘 뒤에도, `lost` 로 남아도) launcher 가 (배포, 에이전트) 별 몫 (재부착 때 읽은 실제 한도와 선언 중 큰 쪽) 을 host · group quota 에 센다 — 이 예약은 메모리에 있어, control plane 이 재시작하면 재부착이 그 배포의 처리를 끝낸 시점에 기록이 `lost` (처음부터든 이번 재부착이 닫았든) 나 `starting` 이면 (에이전트가 종료됐어도) 남은 사이드카 (에이전트 · 역할 라벨로 찾고 배포 라벨이 그 배포인 것, 이름이 빈 옛 기록은 그래프의 노드 에이전트) 를 다시 세어 해체가 지울 때까지 예약한다 (#910). 한도를 읽지 못한 사이드카는 선언 몫으로 (WARN), 매니페스트를 읽지 못한 에이전트는 실제 한도로 host 합계에만 (WARN) 들고, 둘 다 읽지 못한 사이드카는 세지 못한다 (WARN). 목록을 읽지 못하면 예약을 되살리지 못하고 (WARN), 라벨 하나를 읽지 못하면 그 사이드카만 건너뛰고 나머지로 되살린다 (WARN). 두 경우 모두 남은 에이전트 컨테이너가 (종료됐어도) 선언한 사이드카 몫을 쥔다 — 예약과는 큰 쪽 하나로 센다. 그 컨테이너가 없거나 매니페스트도 읽지 못하면 읽지 못한 사이드카는 세지 못한다. 배포 라벨이 없는 옛 사이드카는 로그 없이 세지 않는다. 옛 이름 (#476 이전) 의 사이드카는 라벨이 이 배포와 같거나, 라벨이 없고 이 배포가 그 에이전트를 선언한 유일한 살아 있는 배포일 때만 (그 네트워크와 함께) 지운다. 옛 공용 네트워크 (`aaestro-{agent}--mcp`) 의 삭제 실패는 세지 않는다 — 다음 해체가 그 네트워크를 다시 지우러 오지 않는다. 재부착은 표에 행이 없는 레플리카 · 사이드카 (#889 이전 배포) 에 대해 #476 이름 `aaestro-{dep}-{agent}-{replica}` 를, 그다음 #476 이전 이름 `aaestro-{agent}-{replica}` 를 찾아 라벨 (배포 · 에이전트 · 레플리카) 이 맞을 때만 넘겨받는다 (배포 라벨이 없으면 그 에이전트를 선언한 살아 있는 배포가 이 하나뿐일 때만). 넘겨받은 것은 그 **옛 이름 그대로** 표에 올라 재시작 · peers · 사이드카 주소가 그 이름을 계속 쓰므로 A2A 가 끊기지 않는다. 라벨이 맞지 않으면 넘겨받지 않고 WARN 한다 — 에이전트 이름이 `dep-<hex>-x` 꼴이어도 다른 배포의 이름과 겹치지 않는다. 전환기에는 새 사이드카와 옛 이름 사이드카가 함께 돌 수 있고 quota 에는 둘 다 센다. 배포 기록은 배포한 주체 `deployer` (계정 이름, 운영자는 `@operator` — 그 열이 없던 옛 기록도) 를 싣는다 (#1109). 배포 기록은 배포 id 단위의 원자적 생성이다 (#794) — 충돌하면 retryable `STOR_003` 이고 아무것도 기동하지 않는다. 배포 기록 행에 읽지 못하는 열 (깨진 JSON · 틀린 타입 · UTF-8 이 아닌 글 · 모르는 상태) 이 있으면 저장된 상태가 무엇이었든 (`stopped` 포함) 그 배포만 `lost` 로 읽힌다 — 목록 · 단건 · 배포 수 검사 모두 (`error` `deployment row could not be decoded: <열 이름들>`). 재부착은 그 배포를 붙이지 않고 신원을 회수하며 ERROR `deployment row could not be decoded; kept as lost until torn down` (`deployment_id` · `columns` · `error_code`) 를 남긴다. 행은 해체 전까지 고쳐 쓰지 않는다. 해체는 배포 라벨 (`aaestro.deployment=<id>`) 로 컨테이너를 찾아 행 · `container_names` 표에서 읽은 에이전트 이름에 더하고, 컨테이너 · 사이드카를 지워 `stopped` 로 만든다. 주체 (`deployer`) 를 못 읽으면 운영자 것으로 보인다. 컨테이너 목록 · 라벨을 읽지 못하거나 에이전트 라벨이 없는 컨테이너가 있으면 신원만 회수하고 `STOR_003` (`containers of a corrupted deployment could not be identified`) 으로 실패하며 행은 그대로다. 배포 기록이나 이름 표의 행이 손상됐으면 해체가 그 배포의 읽히는 이름 행은 (넘겨받은 옛 이름 포함) 그대로 두고 손상 · 누락된 키만 해시 이름으로 채우는 것을 한 트랜잭션으로 하고 끝까지 간다 (`lost` 기록 — 손상된 기록 포함 — 인데 정리를 시작하기 전에 이름 표 조회가 실패하면 아무것도 지우지 않고 신원만 회수하고 그 오류로 멈춘다 — 정리 도중의 실패는 같은 오류로 끝나도 이미 지운 것이 있고, `ready` · `starting` 이던 기록도 `lost` 로 남는다. 신원 회수 실패도 같아 `stopped` 로 닫지 않고 다음 해체가 다시 회수한다 (`agent identities not revoked`). 배포 라벨이 없는 컨테이너의 주인을 배포 저장소에서 확인하지 못하면 라벨을 읽지 못한 것과 같이 지우지 않고 신원을 회수한 뒤 `lost` 로 둔다 (#1310). 되감기의 확인 · 회수 실패도 `lost` 이고 호출자는 원래 기동 실패를 받는다. 해체의 `lost` · `stopped` 쓰기도 되감기처럼 일시 저장소 오류에 최대 3회 시도하고, 끝내 실패하면 기록은 이전 상태로 남는다 — `stopped` 면 컨테이너는 이미 없고, 다시 해체하면 닫힌다, #1300 · #1310. `ready` 배포의 해체가 시작할 때 기록을 지금 컨테이너로 맞추는 쓰기도 최대 3회 시도하지만, 끝내 실패해도 WARN (`deployment record not refreshed; teardown continues`) 만 남기고 맞춘 값으로 해체를 계속한다 (#1317)). `lost` 기록의 해체는 손상 여부와 무관하게 기록의 이름에 launcher 가 그 배포로 쥔 이름 (`agents_held` — 고아 · 정리 중인 기동 · 사이드카 예약) 과 배포 라벨 · 읽히는 이름 행에서 찾은 이름을 더해 정리하고, 끝에 launcher 와 라벨을 다시 보아 하나라도 남으면 그 이름을 사유와 기록의 `declared` 에 실어 `lost` 로 둔다. 손상되지 않은 `lost` 기록은 라벨 조회가 실패해도 아는 이름을 정리한 뒤 `lost` (`deployment containers could not be listed`) 로 남아 다음 해체가 다시 본다. 시작할 때 기록에 없던 이름을 찾았으면 무엇이든 지우기 전에 그 이름을 기록의 `declared` 에 적는다 — 컨테이너만 지우고 끊긴 해체 (이름 표 조회 실패 포함) 도 다음 해체가 그 에이전트의 네트워크를 찾는다. 적지 못하면 신원만 회수하고 그 오류로 멈춘다. 네트워크 행이 없는 에이전트는 해시 이름과 #476 이름의 네트워크를 둘 다 지우고, 하나라도 지우지 못하거나 행을 읽지 못하면 `lost` 로 남는다 (#1283). 한계: 에이전트를 기록 · launcher · 라벨 (컨테이너가 하나도 남지 않음) · 이름 행 (그 에이전트의 행이 모두 어느 열이든 손상됐거나 없음) 어디서도 알 수 없으면 해체가 그 사이드카 네트워크를 남긴 채 `stopped` 로 끝난다. 배포 id 열이 손상된 이름 행은 어느 배포의 것인지 알 수 없어 해체 뒤에도 표에 남는다. `graph` 열을 읽지 못한 배포는 그래프 선언의 `in_use` 보호에 들지 않는다 (에이전트 선언은 이름이 있으면 보호된다). 배포 id 자체가 문자열이 아닌 행은 격리하지 못해 기동을 막는다 (`STOR_003`) (#1261)
6. **Restart Policy**: Unhealthy 시 exponential backoff 재시작 (1s → 2s → 4s... max 60s),
   10분 내 5회 초과 시 Failed 로 전환하고 알림. 재기동(컨테이너 기동) 자체가 일시 장애
   (`retryable`) 로 실패하면 한 번의 재시작으로 세고 다음 backoff 로 다시 시도한다 — 그 동안
   레플리카는 Unhealthy 로 남는다. 재시도 불가 실패 (`retryable=False` — 스펙 · 이미지 같은 설정
   문제) 는 다시 시도하지 않고 바로 Failed 로 전환한다 (05 Retry Rules 2)

### Hot Reload

- **Promptset / Skillset 교체**: `POST /reload` 로 무중단 리로드 지원 (신규 태스크부터 적용)
  - 다시 읽는 것: promptset 선언(템플릿 목록·변수·출력 키), skillset 선언과 코드, decisionset
    선언(질문·구간), 광고 도구와 AgentCard. 템플릿 **본문**은 렌더할 때마다 읽으므로 리로드와
    무관하다
  - 진행 중 태스크는 시작할 때 잡은 모듈 묶음으로 끝까지 간다 — 한 태스크 안에서 옛·새 모듈이 섞이지 않는다
  - 새 묶음을 끝까지 조립한 뒤 교체한다. 실패하면 typed 에러로 답하고 이전 상태를 유지한다
  - 메모리·peer·MCP 연결과 결정 provider 클라이언트는 모듈이 아니라 배선이라 유지한다
  - 리로드할 모듈이 없는 실행기(커스텀 entrypoint, echo)는 `unsupported` 로 답한다
  - 모듈은 선언한 ref 의 **버전 디렉토리** 단위로 마운트된다 (#435). 리로드는 그 자리 파일 수정과 디렉토리
    안의 원자적 파일 교체만 반영한다 — 버전 디렉토리를 통째로 갈아 끼우면 (rename) 바인드가 옛 디렉토리를
    계속 보여 떠 있는 컨테이너는 **옛 내용을 조용히 읽는다**. 그때는 재배포한다. 다른 ref 를 쓰려면 manifest
    변경이므로 재배포다
- **Manifest 변경**: 리로드 불가 — 새 버전으로 재배포 (컨테이너 교체)
- **MCP 서버 목록 변경**: manifest 변경에 해당 — 재배포

## Agent Control API

agentd 가 컨테이너 내부 8080 포트로 서빙하는 표준 API. Runtime layer 외 직접 호출 금지.

```
POST /v1/invoke          # TaskRequest → TaskResult (동기)
POST /v1/stream          # TaskRequest → SSE(TaskEvent 스트림)
GET  /v1/health          # HealthStatus (모델/MCP/모듈 종합)
GET  /v1/card            # A2A AgentCard
POST /v1/cancel/{task_id}# 진행 중 태스크 취소
POST /v1/steer/{task_id} # 진행 중 태스크의 다음 턴 경계에 운영자 지시 대기 ({"text", "by", "id"?})
GET  /v1/tasks           # 이 레플리카에서 진행 중인 태스크 전부 ({"tasks": [TaskProgress]})
POST /v1/tasks/{ref}/steer # ref 로 지목한 실행에 지시 대기 ({"text", "by", "id"?}) → 202 queued
GET  /v1/steers/{id}     # 개입 레코드 SteerRecord — queued | applied | dropped (본문 없음)
POST /v1/reload          # promptset/skillset hot reload
POST /v1/drain           # graceful drain 개시
```

### API Rules

1. 모든 응답은 pydantic 모델의 JSON 직렬화 — ad-hoc dict 금지
2. `/invoke` 는 202 + polling 이 아닌 동기 응답 (LangGraph node 실행 모델과 일치).
   장시간 태스크는 `/stream` 사용
3. 인증: runtime 이 발급한 per-agent token 을 `Authorization` 헤더로 요구.
   토큰 없이는 기동하지 않는다 (`CFG_001`) — 무인증은 `AAESTRO_ALLOW_UNAUTHENTICATED=1` opt-in
   이면서 loopback 바인드일 때만 (`http_auth.resolve_required_token`).
   토큰은 **본문을 읽기 전에** 본다 (`http_auth.admit_first`) — `Depends` 는 본문 파싱보다 늦어
   깨진 JSON · UTF-8 본문이 인증보다 먼저 거절된다 (#462). 토큰이 없으면 본문과 무관하게 같은 401 이다.
   라우팅보다도 먼저 본다 (`http_auth.AdmitBeforeRouting`) — 토큰이 없으면 없는 경로 · 틀린 메서드도
   같은 401 이라 404 · 405 + `Allow` 로 라우트 표가 새지 않는다
   `/invoke` · `/stream` 의 식별자 (`task_id` · `run_id` · `node_id` · `trace` 의 `trace_id` · `span_id` ·
   `graph`) 는 A2A 본문과 같은 규칙 (`core.identifiers`) 으로 거르고, 어긋나면 `VAL_002` (400) 이다 —
   `details` 에는 필드 이름과 사유 종류만 싣고 받은 값은 싣지 않는다. `/cancel/{task_id}` · `/steer/{task_id}` 의
   경로 `task_id` 도 같다 — 형식이 맞고 진행 중이 아닌 id 만 `NF_001` 이다 (steer 미지원 501 보다 먼저 본다)
4. `GET /health` 는 무인증 — Docker healthcheck 가 직접 호출. 검사하는 라우터 밖에 둔 유일한 라우트이고,
   API 문서 경로는 열지 않는다. 다른 메서드(`HEAD` 포함)는 닫힌 경로와 같은 401 이다
5. `/steer` 의 `queued` 는 **접수이지 반영이 아니다** (Execution Loop — Steering). 진행 중이
   아닌(끝났거나 모르는) 태스크는 `NF_001` (404), 상한 초과는 `VAL_002` (400). steer 를
   받지 못하는 실행기(`intervene` 을 구현하지 않은 커스텀 실행기, echo)는 `/reload` 와 같은 `unsupported` 본문을
   **501** 로 답한다 — 200 으로 삼키지 않는다
6. `/cancel` 은 `/invoke` 와 `/stream` 태스크 모두에 닿는다 (#395). 둘 다 응답 헤더 **전에** 추적한다 —
   `/stream` 은 실행을 시작 · 추적한 뒤 응답을 돌려주고, 본문이 한 번도 돌지 않으면 (헤더를 보내다 끊김)
   응답이 끝날 때 실행을 끊는다 (#750). 스트림은 끊기지 않고
   `status: canceled` 의 `done` 이벤트로 끝난다. 스트림의 종료 이벤트는 하나다 (#639): 실행기가 종료
   이벤트 뒤에 더 낸 이벤트 (두 번째 `done` · `error` 포함) 는 버리고 WARN 을 한 번 남기며, 종료 이벤트
   뒤에 던진 예외도 WARN 으로만 남는다. 닫기 (`aclose`) 의 `GeneratorExit` 을 무시하는 실행기 (규약
   위반) 도 `canceled` `done` 으로 끝나며 WARN 이 남는다 — 그 밖의 닫기 오류 (`already running` 등) 는
   실패로 올라간다. 소비자가 떠나면 실행을 **한 번** 끊고 (`/cancel` 이 먼저 끊었으면 다시 끊지
   않는다), 정리 (`finally`) 는 끝까지 돈다 — 응답은 먼저 끝날 수 있고 그 동안 태스크는 추적에 남아
   drain 이 기다린다. 응답이 떠난 뒤의 정리 실패는 WARN 으로 남는다. A2A 로 받은 태스크는 대상이
   아니다 — 키 공간이 다르다 (03 A2A Client Rules 8). 그것은 호출자의 마감으로 멈춘다 (03 A2A Client Rules 4).
   runtime 의 cancel 요청은 태스크 timeout 이 아니라 전용 짧은 상한 (`DEFAULT_CANCEL_TIMEOUT_S`, 10초) 을 쓴다
7. 본문에는 상한이 있다 (#774, `core/body_caps.py` `AGENTD_BODY_MAX_BYTES`, 4 MiB) — Control API 의 모든 인증 경로에
   적용되고, 토큰 확인 **뒤** 첫 본문 읽기에서 본다 (`body_limit.BodyCap`). 넘칠 때의 **공용 규칙** 은
   control plane · agentd · Memory Service · 이그레스 프록시 · A2A 서버가 같다 (#1263): 총 수신량
   `상한 + min(상한, 16 MiB)` 까지, 버리기 시작한 뒤 5초까지 읽어 버리고 `413` + `VAL_002` (`connection: close`)
   이다 — 읽지 않고 닫으면 커널의 RST 로 클라이언트가 413 대신 끊김을 본다. 선언한 `Content-Length` 가 그
   한도를 넘으면 한 바이트도 읽지 않는다. 한도를 넘으면 클라이언트는 413 대신 끊김을 볼 수 있다 (A2A 의
   응답 모양과 읽어 버리는 조건은 03 A2A Client Rules 1). 읽다가 끊긴 요청은 본문 해독 실패와 같은 `400`
   이다. 값은 JSON 본문 크기 기준이고 렌더의 태스크 입력 전송 상한
   (`RENDER_INPUT_MAX_BYTES`, 약 4 MB, 직렬화 크기) 과 단위가 다르다 (JSON 이스케이프로 최대 6배) —
   노드 입력은 크기 상한이 없는 graph state 에서 오므로 control plane 의 1 MiB (`CONTROL_PLANE_BODY_MAX_BYTES`)
   보다 클 수 있다. 보내는 쪽도 같은 상수로 전송 전에 잰다 (`refuse_oversized` 훅 — runtime `ControlClient`,
   `HttpMemoryAccess`, A2A 호출자, `ResponseDelivery`): 비재시도 `VAL_002` (`details.kind: too_large`,
   `size_bytes` · `limit`, 값 없음)
8. runtime 은 agentd 의 typed 4xx 를 닫힌 집합 (`VAL_001` · `VAL_002` × 400 · 405 · 413) 만 그 코드로 복원하고 (비재시도, 문구는 runtime 고정 — 에이전트의 message · details 는 올리지 않는다), 그 밖의 코드 · 형식은 `RT_002` 다 (#791). `/stream` 은 그 상태일 때만 상한까지 본문을 읽고, 그 밖의 경로는 비2xx 본문을 상한 (`CONTROL_REFUSAL_BODY_MAX_BYTES`, 16 KiB) 까지만 읽는다 — 넘으면 복원 없이 `RT_002` 다. 해석할 수 없는 2xx 본문 · 스트림 프레임 (JSON · UTF-8 · 검증 · 깊은 중첩, 모양 · 상한을 어긴 `signals` 포함 — 필드가 없거나 null 인 응답은 그대로 받는다, #1093) 도 받은 값을 싣지 않는 비재시도 `RT_002` 이고, 결과를 쓰지 않는 `cancel` · `reload` · `drain` 은 2xx 본문을 해석하지 않는다 (#762). 스트림이 아닌 2xx 본문 (모든 경로 — `cancel` · `reload` · `drain` 포함) 은 상한 (`CONTROL_RESPONSE_BODY_MAX_BYTES`, 4 MiB — 요청 상한 `AGENTD_BODY_MAX_BYTES` 와 값은 같지만 방향이 다른 별개의 상한이다) 까지만 읽는다: 선언한 `Content-Length` 가 넘으면 읽지 않고, 선언이 없거나 ASCII 숫자가 아니면 누적이 넘는 청크에서 멈춘다 (`kind: body`). `/stream` 의 2xx 는 길이 선언을 보지 않고 프레임 (SSE 한 줄 — CR · LF · CRLF 사이의 바이트) 하나의 길이만 같은 상한으로 본다 — 줄 끝 없이 넘으면 그 청크에서 멈춘다 (`kind: frame`). 스트림 전체 길이는 태스크 timeout 이 묶는다. 넘으면 연결을 닫고 받은 값을 싣지 않는 비재시도 `RT_002` (`details`: `kind` · `size_bytes` · `limit`) 다 (#1221). Control API 응답의 identity 가 아닌 `content-encoding` 은 상태와 무관하게 풀지 않고 `RT_002` 다 (요청은 `accept-encoding: identity`)

## Execution Loop (agentd internals)

에이전트 내부 실행 루프의 표준 구조:

```python
async def execute(self, task: TaskRequest) -> TaskResult:
    prompt = self.promptset.render(task.node_id, **task.input)
    tools = [*self.skillset.tools(), *self.mcp.tools()]

    async with task_span(task):  # tracing + 로그 컨텍스트
        for turn in range(self.config.max_turns):
            response = await self.model.run(prompt, tools=tools)

            if not response.tool_calls:
                return TaskResult.completed(task, output=response.content)

            results = await self.run_tools(response.tool_calls, task)
            prompt = prompt.extend(response, results)

    raise AaestroError(category=ErrorCategory.MODEL, code="LLM_005",
                       message="max turns exceeded", retryable=False)
```

### Loop Rules

1. **Max Turns**: tool loop 는 상한 필수 (기본 20) — 무한 루프 방지
2. **Tool Timeout**: 개별 tool 호출 timeout (기본 60s) — 예외: 프록시를 거치는 원격 (stdio 아닌) MCP 서버의 도구는 `ask` 보류를 견디도록 `max(60s, ask 상한 + 30s)` (executor · 세션 층 모두, 03 Egress ask 보류). stdio MCP · skillset tool 상한은 그대로다
3. **Parallel Tools**: 독립 tool call 은 `asyncio.gather` 로 병렬 실행
4. **Usage Tracking**: 매 모델 호출의 토큰 사용량 누적 → TaskResult.usage
5. **Event Emission**: 스트리밍 모드에서 turn 별 tool_call/tool_result 이벤트 발행 —
   운영자 지시가 대화에 들어간 턴 경계에서는 steer 이벤트 (Steering),
   대화 컴팩션 단계가 반영됐을 때는 compaction 이벤트 (Loop Rules 12)
6. **Model Failover**: 모델 호출의 재시도가 소진되면 `spec.model.fallbacks` 중 실패 부류가
   `on` 에 든 다음 모델로 같은 턴을 보낸다 — 전환 주체는 agentd (05 Retry Layering).
   circuit open 인 모델은 건너뛴다. 프록시의 본문 상한을 넘는 모델 요청은 보내기 전에 `VAL_002` 로 태스크가
   실패하고 재시도 · fallback 하지 않는다 ([03](03-protocol-integration.md) Egress, #1243)
7. **System Prefix**: 모델 호출의 시스템 자리는 프레임워크의 고정 경계 지시가 promptset `system`
   렌더보다 먼저 온다 ([04](04-module-system.md) Promptset Rules 6) — 매 턴 같은 문자열이다
8. **Tool Failure Is a Result**: tool 호출의 실패 (skill 예외 `SKILL_001`, MCP `MCP_00x`, tool
   timeout `TO_002`, 미등록 tool, tool 이 던진 `AaestroError`, 결과를 모델에 실을 수 없음) 는
   태스크를 끝내지 않는다 — 같은 턴의 tool 결과에 `is_error` 로 실려 모델에 돌아가고, 모델이
   인자를 고치거나 다른 길을 택한다. 결과를 실을 수 없는 경우 (직렬화 실패) 는 출처의 코드
   (`SKILL_001` / `MCP_003`) 를 쓰되 message 가 `tool result not serializable: <name>` 이다 —
   도구는 이미 실행됐으므로, 호출 실패로 읽혀 부수효과 도구가 같은 인자로 다시 불리지 않게
   (05 Retry Rules 5 와 같은 결). 본문은 JSON `{"error": {code, category, retryable, message,
   cause?}}` 이다. `cause` 는 원인 예외의 `type` 이름과 문자열이다 (`AaestroError` 원인과
   문자열이 빈 원인은 싣지 않는다). `OSError` 계열 원인은 경로가 섞이므로 `type` 만 싣고 `message` 는 싣지 않는다 (#946). 그 밖의 원인 예외 문자열에는 경로가 남을 수 있다 — 받아들인 한계이고, 도구 작성자가 경로를 메시지에 싣지 않는다. tool 이 던진 구조화 에러는 원인 체인을 보존한 채 넘어온다 —
   MCP 서버 · 프록시의 사유가 원인에 있다. `details` 는 싣지 않는다 — 값이 섞인다. tool 쪽이 쓴
   글 (`message` · `cause.message`) 은 신뢰하지 않는 데이터라 로그와 같은 비밀값 마스킹을 지나고
   `MAX_TOOL_FAILURE_TEXT_CHARS` (1000자) 로 잘리며, 본문 전체가 `defang` 을 지난다 (짝 없는 surrogate 는 그 전에 `?` 로 치환 — Rule 10 과 같다). 실패 표시는
   `is_error` 로만 한다 — 본문에 머리말을 붙이지 않고 표현은 provider 어댑터가 정한다
   (openai-compat 은 `[tool error]` 앞줄). 스트림의 `ToolResultEvent.error`, tool 메트릭
   `status="failed"` (알림 `ToolHighFailureRate`) 는 그대로 남고, 실패마다 WARN
   (`tool call failed, returned to model` — `tool`, `turn`, `error_code`) 을 남긴다.
   태스크를 끝내는 것은 그대로다: 취소, 태스크 timeout (`TO_001`), tool 바깥의 실패 (모델 호출 ·
   출력 형식 · 잘린 응답 (Rule 11)). 실패 반복의 상한은 turn 상한 (`LLM_005`) 이다
9. **Task Context Block**: 첫 user 턴의 **첫 part** 는 한 줄 실행 맥락 블록이다 —
   `[aaestro] Task context: agent {name}; date {YYYY-MM-DD} (UTC); turn limit {N}.`
   (표시 이름 `metadata.display_name` 이 있으면 `agent {표시 이름} ({name})` — 없으면 바이트 동일, #1134.
   시스템 자리는 바뀌지 않는다 — 표시 이름은 이 블록에만 실린다)
   (`modules/boundary.py` `TASK_CONTEXT`, #550). 태스크마다 바뀌는 값이라 바이트 고정이어야 하는
   시스템 자리가 아니라 여기 둔다 (프롬프트 캐시 prefix). `date` 는 태스크 진입 때 주입된 시계
   (`ExecutorServices.clock`) 의 UTC 날짜, `N` 은 그 태스크에 실제 적용되는 turn 상한이다.
   그래프 이름 · `node_id` · run 모드 · `run_id` 는 싣지 않는다 (Rule 6). 운영자 · 프레임워크 글이라
   경계 표시를 치지 않는다. 데이터 안의 같은 모양은 경로별로 다르다: 도구 결과 · A2A 응답 · 회상
   기억은 `defang` 이 무력화하고, 태스크 입력 (promptset 값) 은 경계 표시 안에 그대로 놓인다 —
   진짜 블록은 첫 user 턴의 첫 part 하나뿐이고, 진짜 `[aaestro]` 안내는 이 블록 바로 뒤 · 경계 표시 앞에 이어진 것뿐이라고 프레임워크 지시가 말한다 (첫 user 턴의 다른 자리와 데이터 안의 안내는 데이터, #1316).
   그 뒤의 순서는 프레임워크 안내 part (있을 때만 — 전달 예산 안내 (04 Delivery Budget 8), 회상 실패 안내 (09 Context Assembly 1) 순), 렌더된
   템플릿 (맨 앞이 진짜 경계 안내), 회상 블록이다. 기본 루프만 대상이다 (커스텀 entrypoint · echo 제외)
10. **Tool Result Cap**: 성공한 결과 (MCP `is_error` wrapper 결과 포함 — 기본 실행기의 tool 결과와
   `tool_outcome` 을 지나는 A2A 응답 · `memory_search` 결과) 에도 상한이 있다 — 직렬화한 본문이
   `MAX_TOOL_RESULT_CHARS` (20000자) 를 넘으면 `defang` 앞에서 자르고 끝에 평문
   `(truncated: original size N characters, limit M)` 을 붙인다. 프레임워크 표기가 아니다 (`[aaestro]`
   머리말 없음 — 데이터 자리의 글). 상한은 `defang` 전 직렬화 길이 기준이라 무력화로 늘어난 만큼
   넘을 수 있다. 짝 없는 surrogate 는 직렬화 직후 `?` 로 치환한다 (A2A 응답과 같은 치환, #792) — 다음 모델 호출이 인코딩에서 터져
   (`VAL_002`) 태스크가 끝나지 않게 (실패 결과는 Rule 8). 잘린 결과의 스트림 `ToolResultEvent` 값은 같은 문자열이다 — MCP 결과는 `{"content": <그 문자열>, "is_error"}` 모양을 유지한다. WARN (`tool result truncated` — `agent`, `task_id`,
   `tool`, `original_chars`, `limit`, 값은 싣지 않는다) 을 남긴다. 한 결과가 컨텍스트와 비용을 통째로
   차지하지 않게 하는 상한이다 — 큰 산출물은 artifact 참조로 (Output Discipline)
11. **Truncated Response**: 모델 응답이 출력 토큰 상한에서 끊기면 (`max_tokens` / `length`) 최종 답이든 tool 호출이든 실행하지 않고 `LLM_004` 로 실패시킨다 — 잘린 산출물이 state 로 병합되지 않는다
12. **Conversation Compaction**: 기본 실행기는 대화가 모델 컨텍스트 창에 닿기 전에 줄인다 (#1219). 오케스트레이터의
    state 압축 (04 State Compaction) · 메모리 compaction (09) 과는 다른 기능이다 — 이쪽은 한 태스크의 tool loop 안 대화만 다룬다.
    - **선언**: `spec.model.context` — `window_tokens` (양의 정수, 기본 200000), `compact_at` (0 초과 1 이하, 기본 0.8 — 임계는
      `int(창 × 비율)`), `compaction` (불리언, 기본 `true` — 선언이 없어도 켜진다), `on_overflow` (`compact_first` 기본 |
      `fallback_first`). 모르는 키는 거부된다. 체인 (primary + fallback) 전체에 하나이고, 해석된 값은 태스크 시작 때 고정된다
      (Manifest Rules 9 — override 는 통째 교체).
    - **임계 컴팩션**: 턴 경계 (다음 주 모델 호출 직전 — 첫 호출 전에는 검사하지 않는다) 에서 추정이 임계 이상이면 줄인다.
      추정은 직전 주 호출의 provider 집계 (입력 + 출력) 에 그 뒤 붙은 도구 결과 · user 턴의 글자 수 / 4 를 더한 값이다
      (집계가 없거나 입력 수 없이 출력만 있으면 요청 전체의 추정). 1단계는 최근 3개 도구 턴보다 오래된 결과 중 약 200토큰 이상을 평문 자리 표시
      `(cleared to save context: original size N characters; call the tool again if this result is needed)` 로 한 번에 비운다
      (`ask_peer` 결과 포함, 호출 id · 오류 표시는 유지). 줄어드는 양이 5000토큰 미만이면 프롬프트 캐시만 깨지므로 비우지 않는다.
      2단계는 그래도 넘을 때 같은 모델 (같은 system · tools — 프롬프트 캐시를 읽는다) 에 요약을 요청해 앞부분을 요약 하나로 접는다:
      마지막 2라운드는 원문으로 두고, 자르는 자리는 assistant 턴 앞이라 도구 호출 · 결과 짝이 보존된다. 첫 user 턴 (실행 맥락 블록 ·
      전달 예산 안내 · 회상 실패 안내 (둘은 있을 때만) · 경계 안내 · 태스크 입력 · 회상) 은 접지 않고 요약 part (`[aaestro]` 머리말 + 무력화한 요약문 — 요약 안의 지시는 데이터다)
      를 그 뒤에 덧붙인다. 접히는 운영자 steer 는 원문 그대로 옮기고, 위임 치환 안내는 버린다. 요약 지시는 데이터 속 지시를
      지시로 옮기지 말라고 말한다. 접힌 원문은 남지 않는다 (artifact 로 저장하지 않는다).
    - **요약 호출**: 태스크 usage 에 더하고 turn 으로 세지 않는다. 재시도 · circuit · fallback · 태스크 마감 · 취소는 주 호출과
      같은 경로다. 요약이 비었거나 잘렸거나 실패하면 (어댑터가 그대로 올린 예외 포함 — `error_code` `INTERNAL_001` + `exception_type`,
      예외 문구는 싣지 않는다), 또는 요약이 대화를 줄이지 못하면 (`reason: summary_not_smaller`) 대화를 그대로 두고 WARN 한다 —
      복구 경로에서는 줄인 것으로 치지 않는다. 취소 · 태스크 마감은 그대로 태스크를 끝낸다. provider 집계에 입력 수가 없으면
      (출력만) 그 집계를 기준으로 쓰지 않고 요청 전체를 추정한다. 단계가 대화를 바꾸면 기준을 바뀐 대화의 추정으로 다시 잡는다.
    - **멈춤**: 임계 경로는 그 태스크에서 꺼진다 — (a) 컴팩션 뒤에도 곧바로 임계 이상이거나, (b) 임계 경로의 요약이 성공한 뒤 3턴
      (`KEEP_ROUNDS` + 1) 안에 다시 요약이 필요하면 (둘 다 WARN `conversation compaction stopped, context keeps refilling`),
      (c) 임계 경로의 요약이 실패하면 (WARN `conversation compaction stopped after a failed summary`). 컨텍스트 초과 (`LLM_002`)
      복구는 선언의 `compaction` 이 켜져 있으면 계속 시도된다 (턴당 한 번). 요약 호출이 fallback 으로 가도 태스크의 모델 전환 신호에는
      기록되지 않는다 (usage · 모델 메트릭은 센다).
    - **컨텍스트 초과 (`LLM_002`)**: `compact_first` (기본) 는 줄일 것이 있을 때만 (비울 결과 · 접을 라운드) 줄이고 같은 모델에
      한 번 다시 보낸다 — 그래도 넘치거나 줄일 것이 없으면 선언된 `context_overflow` fallback 으로 가고 (없으면 `LLM_002`),
      `fallback_first` 는 선언된 fallback 을 먼저 쓰고 체인이 끝까지 `LLM_002` 면 줄여서 한 번 다시 보낸다. 턴당 줄이기는 많아야
      한 번이다. `compaction: false` 인 에이전트는 이전 동작 그대로다.
    - **관측**: 메트릭 `aaestro_conversation_compactions_total{agent, stage, trigger, status}` (05), 스트림 이벤트 `compaction`
      (`CompactionEvent` — `stage` · `trigger` · `turn` · `tokens_before` · `tokens_after` (추정) · `cleared` · `folded_messages`, 대화 · 요약문 ·
      에러 문구는 싣지 않는다. 성공한 단계만 — 임계 경로는 그 턴의 모델 호출 앞 턴 경계, 복구 경로는 그 호출이 성공한 뒤 출력 전이고 종료 이벤트 뒤에는
      없다. 스트림을 읽는 것은 direct 스트림뿐이다), 진행 중 태스크 표의 `compactions` · `last_compaction` (Steering 9, #1237 — 수치와 닫힌 어휘만, 같은 단계 기준 (성공한 단계만). 스트림을 읽지 않는 호출자 — 그래프 노드 · A2A 수신 · CLI `agent-tasks` · Web UI Run 탭 — 도 이 표로 본다. 진행 중에만 있다: 끝난 태스크의 컴팩션은 TaskResult · run 타임라인에 남지 않고 로그 · 메트릭이 남는다), INFO `conversation compacted`,
      WARN `conversation compaction failed` · 멈춤 WARN. 본문은 싣지 않는다.
    - **한계**: 기본 루프만 대상이다 (커스텀 entrypoint · echo 제외). 기본 켜짐이라 기본 루프 에이전트의 동작이 모듈 version bump
      없이 바뀐다 — 프레임워크 버전으로 추적한다 (04 Promptset Rules 5 의 프레임워크 렌더 규칙과 같은 결). 비운 `ask_peer` 결과
      안의 `artifact_ref` 는 대화에서 사라진다. 추정이 글자 수 / 4 라 글자당 토큰이 많은 언어에서는 토큰을 적게 센다 (단계의 실제 절감은 추정보다 크고, 입력 수가 없으면 임계에 늦게 닿는다). fallback
      모델의 창이 더 작으면 운영자가 작은 `window_tokens` 를 적는다. 추정이 provider 실측과 글자 수 / 4 를 섞어서 요약 뒤 `tokens_after` 가 크게 잡히면 임계 경로가 일찍 멈출 수 있다.
      **업그레이드**: 두 방향이 반대다 — 새 control plane + 옛 agentd 는 모델 선언에 실린 `context` 를 모르는 키로 거절하고, 새 agentd + 옛
      control plane (runtime) 은 컴팩션이 일어난 direct 스트림에서 모르는 이벤트로 `RT_002` 를 내 그 스트림이 끝난다. agentd 이미지
      (커스텀 이미지는 다시 굽기) 를 먼저 올리고 control plane 을 곧바로 이어 올린다 — 그 사이에는 direct 스트림의 컴팩션이 스트림을 끊을 수 있다.

### Steering — 턴 경계의 운영자 지시

진행 중인 태스크의 방향을 **지금까지의 작업을 버리지 않고** 바꾼다. 취소(`/cancel`)는 처음부터
다시 돌게 한다 — steer 는 대화에 지시 하나를 더한다.

```python
messages.append(AssistantTurn(response.content, response.tool_calls, raw=response.raw))
messages.append(ToolTurn(outcomes))
if pending_steers:                                   # 턴 경계 — tool 결과가 붙은 직후
    messages.append(UserTurn(parts=[f"[operator steer]\n{s.text}" for s in pending_steers]))
    emit(SteerEvent(...) for each)                   # 반영 시점 — 접수 시점이 아니다
```

1. **턴 경계에서만**: `assistant(tool_calls) → tool → user(steer)`. 모델 호출 도중에 끼어들지
   않고, 이미 보낸 메시지를 고쳐 쓰지 않는다. 즉시 중단이 필요하면 취소 후 재제출한다.
   최종 응답 (tool 호출 없음) 직후도 턴 경계다 (#935): 지시가 기다리고 turn 상한이 한 턴을 남기면
   `assistant(최종 내용) → user(steer)` 를 붙여 한 턴 더 돈다 — 출력 (`TaskResult.output`, 하나뿐인
   `DoneEvent`) 은 마지막 응답의 것이다. 대체된 최종 답의 글은 이미 `TokenEvent` 로 나갔으므로 스트림
   소비자는 마지막 `done` 의 출력을 기준으로 삼는다. 글이 비거나 공백뿐인 최종 응답은 붙이지 않는다 — 그런 assistant
   메시지를 provider 가 거절하므로 그 응답을 대화에서 지우고, 직전이 user 턴이면 그 parts 뒤에 합친다
   (이미 보낸 메시지를 고쳐 쓰지 않는다는 원칙의 유일한 예외 — 앞 parts 는 그대로 두고 뒤에 덧붙이기만 한다)
2. **user 턴이다, system 이 아니다**: 운영자 지시지만 system 을 바꾸면 그 태스크의 프롬프트
   캐시 prefix 가 깨진다. 머리말 `[operator steer]` 로 태스크 입력·도구 결과와 구분한다 —
   untrusted 경계 표시는 붙이지 않는다 (운영자 입력이다)
3. **한 경계의 여러 건은 user 턴 하나**: parts 로 합친다. wire 의 역할 교대는 **provider 어댑터가
   맞춘다** — 도구 결과를 `user` 역할로 보내는 provider 에서는 steer 가 연속된 `user` 메시지가
   되므로 어댑터가 한 메시지로 합친다 (`tool_result` 블록 먼저, steer 의 text 가 그 뒤). 연속된
   같은 역할을 받아 주는 것에 기대지 않는다
   같은 경계에는 치환된 `ask_peer` 응답의 프레임워크 안내 (`PEER_DELIVERY_NOTICE`, 04 Delivery Budget 8) 도 실린다 —
   steer 가 함께 있으면 한 user 턴의 parts 다
4. **steer 가 없으면 아무것도 바뀌지 않는다**: 모델에 가는 `messages` 가 바이트 단위로 같다
5. **접수는 반영 보장이 아니다**: 다음 모델 호출이 없는 경계 (마지막 허용 회차의 최종 응답 · tool
   결과) 에서 기다린 지시는 `dropped` (`turn_limit`) 이고 WARN `steer dropped, turn limit reached` 를 남긴다 —
   모델 호출은 turn 상한을 넘지 않는다. 모델 호출 실패·취소·timeout 으로 끝난 태스크의 지시는
   `dropped` (`task_ended`) 다 (tool 실패는 태스크를 끝내지 않는다 — Loop Rules 8). 둘 다 `agent`, `task_id`
   를 실은 WARN 을 남긴다 — 접수해 놓고 조용히 버리지 않는다. 종료 이벤트는 대기열을 닫은
   **뒤에** 낸다: `done` 을 본 뒤의 steer 는 404 다
6. **대기열은 태스크 수명**: 루프 진입 때 생기고 종료(완료·실패·취소·timeout) 때 지워진다 —
   invoke 간 상태가 아니다 (Statelessness). 태스크당 대기 건수와 본문 길이에 상한을 두고 넘으면
   `VAL_002`. 완료 캐시로 답하는 재호출은 루프를 돌지 않으므로 steer 를 받지 않는다.
   같은 `task_id` 가 겹쳐 돌면 **먼저 시작한 실행이 접수 창구를 유지한다** — 나중 실행은 steer 를
   받지 못하고, 끝나면서 먼저 것의 창구를 지우지도 않는다
7. **본문은 로그에 남기지 않는다**: 길이(`text_chars`)와 누가 냈는지(`steered_by` — 한 건의
   문자열. 여러 건을 묶은 줄은 `issuers` 목록)만. `SteerEvent` 에는 본문이 실린다 — 스트림
   소비자가 무엇이 대화에 들어갔는지 본다. `by` 는 **호출자의 주장이지 인증된 신원이 아니다** —
   감사 단서로만 쓰고, 로그 줄을 위조하지 못하게 제어문자·개행은 `VAL_002` 로 거절한다.
   control plane 도 감사 로그를 남기기 **전에** 같은 규칙 (`core.agent.steer_issuer_problem`) 으로,
   `node` 와 기록 없는 direct 분기의 run id 는 식별자 규칙 (`core.identifiers`) 으로 거절한다 —
   거절된 값은 runtime · 에이전트로 가지 않는다 (#763).
   거절된 steer 도 control plane 이 남긴다 — 그 줄에는 검증을 통과한 필드만 싣고 거절된 값 대신 사유를 싣는다
8. **경로**: 운영자 → control plane `POST /v1/runs/{run_id}/steer` → runtime 이 그 태스크를
   **받은** 레플리카의 Control API 로 전달한다. direct 스트림 태스크도 같다 — run 저장소를 먼저 보고,
   기록 없는 `direct-` run id 만 진행 중 direct 태스크 표로 가며 (#763), 노드가 없으므로 `node` 를 지정하면 `NF_001` 이다. Control API 는 runtime 만 닿는다 (Network) —
   A2A 포트에는 steer 가 없다. peer 가 진행 중인 `task_id` 로 태스크를 보내도 접수 창구는
   먼저 시작한 실행의 것이라(6) 운영자 지시를 가로채지 못한다. runtime 은 에이전트가 쓴 거절
   본문을 그대로 올리지 않는다 — `NF_001` · `VAL_002` 만 구분하고 나머지 필드는 runtime 이
   정한다. 운영자에게 보이는 문구도 그렇다: `VAL_002` 의 구체 사유는 닫힌 집합
   (`SteerProblem`) 의 원소와 정확히 같을 때만 옮기고, 아니면 코드별 고정 문구다
9. **ref 와 개입 레코드** (#934): agentd 는 진행 중 태스크를 실행마다 발급한 불투명 `ref` 로 추적표에
   올린다 — 그래프 노드 · direct · A2A 로 받은 peer 태스크 모두다. `ref` 는 권한 경계가 아니다 (runtime
   토큰 뒤에만 있다). peer 태스크는 키가 (호출자, `task_id`) 라 `task_id` 만으로 가리킬 수 없으므로 (03 A2A
   Client Rules 8) `ref` 로 지목한다. `ref` 로 보낸 개입은 그 실행의 키 (호출자, `task_id`) 대기열로 가고 같은
   `task_id` 의 Control 태스크에는 들어가지 않는다. 같은 키가 겹쳐 돌면 먼저 시작한 실행이 창구를 쥔다 (6 그대로)
   - `GET /v1/tasks` 의 `TaskProgress`: `ref`, `task_id`, `source` (`graph` | `direct` | `peer` — 호출자가 있으면
     peer, run id 가 `direct-` 면 direct, 나머지 graph), `a2a_caller`, `run_id`, `node_id`, `graph`, `started_at`,
     `turn` (0 부터, steer 이벤트의 `turn` 과 같다), `max_turns`, `phase` (`waiting` | `model` | `tools` | null),
     `last_tool` (이름만 — 인자는 싣지 않는다), `steerable`, `unsteerable` (`executor_unsupported` |
     `decision_task` | `turn_limit` | `queue_full` | `not_started`), `pending_steers`, `compactions` (정수, 기본 0 — 그 실행에서 대화에
     반영된 컴팩션 단계 수, Loop Rules 12 · #1237), `last_compaction` (없으면 null — `{stage, trigger, turn, tokens_before, tokens_after}`)
   - `POST /v1/tasks/{ref}/steer` 의 `id` 는 선택이다 — 없으면 202 이고 레코드를 남기지 않는다 (`GET /v1/steers/{id}` 로 결말을 볼 수 없다)
   - `POST /v1/tasks/{ref}/steer` 의 실패: 모르는 `ref` 는 `NF_001` (404), 기존 steer 상한 사유 · 형식이 틀린
     `ref` / `id` · 이미 쓴 `id` (`details` `field: id`, `reason: duplicate`) 는 `VAL_002` (400), steer 를 모르는
     실행기는 `unsupported` (501). `POST /v1/steer/{task_id}` 도 선택 필드 `id` 를 받아 있으면 같은 레코드를
     남긴다 — 응답은 그대로다
   - `GET /v1/steers/{id}` 의 `SteerRecord`: `steer_id`, `task_id`, `ref`, `state` (`queued` | `applied` |
     `dropped`), `turn` (applied), `reason` (dropped: `task_ended` | `turn_limit`), `text_chars`, `queued_at`,
     `resolved_at`. 본문은 싣지 않는다. 모르는 id 는 `NF_001`
   - `steerable` · `unsteerable` 은 참고 정보이지 강제 조건이 아니다: 칸을 기다리는 중 (`not_started`) 인 `ref` 는 실행기
     창구가 아직 없어 `NF_001` (404) 이고, `turn_limit` 인 실행에 보낸 지시는 202 로 접수되지만 반영되지 않는다 —
     기본 실행기는 `dropped` (`turn_limit`) 이되 그 마지막 모델 호출이 실패 · 취소 · timeout 으로 끝나면 `dropped`
     (`task_ended`) 이고, 커스텀 실행기는 `intervene` 으로 알리지 않으면 태스크가 끝날 때 `dropped` (`task_ended`) 다. 같은 키가 겹쳐 돌면 레코드의 `ref` 는 보낸 `ref` 이고 실제로 반영하는 것은
     먼저 시작한 실행일 수 있다
   - 레코드는 agentd 가 쥔다 — steer id 는 호출자가 발급하고 control plane 은 저장하지 않는다. 종결 상태
     (applied · dropped) 는 FIFO 상한 `MAX_STEER_RECORDS` (256) 로 오래된 것부터 버리고, 컨테이너가 재시작하면
     사라진다 (Statelessness — 감사 기록이 아니다. 감사는 로그)
   - applied 는 실행기가 반영한 회차와 함께 알린다. 태스크가 끝날 때 남은 queued 는 `dropped` (`task_ended`) 다 —
     기본 실행기와 커스텀 실행기가 agentd 의 같은 추적표를 쓴다. `turn_limit` 은 기본 실행기 (Rule 5) 와 그것을 알린
     커스텀 실행기가 쓴다
   - 로그: `steer queued` 에 `steer_id`, `steer applied` · `steer dropped, turn limit reached` · `steer dropped,
     task ended before the next turn boundary` 에 `steer_ids`. 본문은 여전히 남기지 않는다
   - runtime fan-out (#936, `runtime/tasks.py` `ReplicaTasks`): 에이전트의 살아 있는 레플리카 전부에 동시에 묻고 (레플리카마다
     `REPLICA_QUERY_TIMEOUT_S`, 3초) 목록을 합친다. 답하지 못한 곳은 `unreachable`, 코드 없는 404 (옛 agentd) 는
     `agentd_outdated` 로 결과에 실리고 한 곳의 실패가 fan-out 조회를 실패시키지 않는다. steer 는 그 `ref` 를 가진 레플리카
     하나에만 보낸다 (없으면 `NF_001`, POST 의 실패는 그대로 올린다). 경로에 실리는 id (와 본문으로 보내 경로로 다시 읽는
     steer id) 는 한 segment 로 라우팅돼야 한다 — `/` 를 담거나 `.` · `..` 이면 보내기 전에 `VAL_002` (`reason: not_a_segment`). 레코드 조회는 답한 레플리카 어디에도 없고 일부가 답하지 않았으면 `record: null` (모름) 이다 — 답한
     레플리카 하나에 있으면 다른 레플리카가 답하지 않아도 그 레코드다 —, 모두 답했는데 없을 때만
     `NF_001` 이다. 레플리카가 낸 식별자가 규칙 (`core.identifiers`, 경로로 다시 보내는 `ref` · steer id 는 한
     segment 도) 을 어기면 계약 밖 본문 (`RT_002`, 받은 값은 싣지 않는다) 으로 보고 `unreachable` 에 둔다. 배포 지목은 direct 와 같다 (`RT_010`)
   - **커스텀 실행기의 `intervene`** (#940): `BaseAgent.intervene(key, intervention)` 은 선택 훅이다. 두 개입
     라우트 (`/v1/steer/{task_id}` · `/v1/tasks/{ref}/steer`) 는 실행기에 `steer` 가 없고 이 훅을 재정의했으면
     (BaseAgent 를 상속하지 않은 실행기는 메서드가 있으면) 지시를 훅에 넘긴다 — `steer` 가 있으면 그 길이 이긴다.
     커스텀 실행기가 `steer` 를 직접 구현하면 control plane 경로가 늘 보내는 개입 id 때문에 agentd 가 키워드 `steer_id` · `on_applied` · `on_dropped` (A2A 태스크면 `caller` 도) 를 넘기므로 이를 받아야 한다 (`**kwargs` 도 된다) — 아니면 `intervene` 훅을 쓴다. `steer(task_id, text, *, by)` 만 받는 실행기는 `TypeError` 로 실패한다 (데모 단계라 호환 분기를 두지 않는다).
     훅에 넘기기 전에 agentd 가 키가 진행 중인지 (아니면 실행기에 묻지 않고 `NF_001`) 와 기본 실행기와 같은 상한
     (`VAL_002`, 같은 문구 · `details`) 을 본다. 훅이 던진 `AaestroError` 는 그대로 올라가고 그 지시는 기록에 남지
     않는다. `Intervention` 은 `text` · `by` · `steer_id` 를 싣고 (`repr` 에 본문이 없다), 실행기는 대화에 넣으면
     `intervention.applied(turn)`, 넣지 못하면 `intervention.dropped(reason)` 로 알린다 — 처음 알림만 센다.
     알리지 않은 지시는 그 키의 모든 실행이 끝날 때 `dropped` (`task_ended`) 다. 알리지 않은 지시가 대기 건수
     상한과 `pending_steers` 에 든다 — 실행기가 `progress()` 를 알려도 대기 수는 agentd 가 센 값이다. 칸을
     기다리는 실행은 기본 경로와 같다: `not_started` 로 보고하고 훅에 넘기지 않는다 (ref 는 그 실행이, `task_id`
     는 그 키의 어느 실행이든 시작 전이면 `NF_001`). 같은 키가 겹쳐 돌면 먼저 시작한 실행에 반영하는 것은
     실행기 몫이다 (6) — agentd 는 그 키의 모든 실행이 끝날 때까지 기록을 queued 로 둔다. 훅을 재정의하지 않은
     실행기와 echo 는 `unsupported` (501) 그대로다. 로그는 기본 실행기와 같은 메시지 · 필드다 — `steer queued`
     (`run_id` · `pending`), 결말마다 한 번 `steer applied` · `steer dropped, turn limit reached` · `steer dropped,
     task ended before the next turn boundary` (`steer_ids`, id 없는 개입은 빈 목록). `steer queued` 는 훅을 부르기 전에
     남기고, 훅이 던지면 WARN `steer refused by executor` (`error_code`, `AaestroError` 가 아니면 `exception_type`) 가
     결말이다. 본문은 남기지 않는다
   - control plane 라우트 (#937) 는 구현됐다 — 운영자 토큰만 닿는다: `GET /v1/agents/{name}/tasks` · `GET /v1/tasks`
     (진행 중 태스크 — 답하지 못한 레플리카는 `unreachable` · 옛 agentd 는 `agentd_outdated`, 전체 목록은 묻지 못한
     쌍을 `skipped`), `POST /v1/agents/{name}/steer` (본문 `task` = `ref`, 생략하면 진행 중 태스크가 하나이고 모든
     레플리카가 답했을 때만 — 모든 레플리카가 답했는데 태스크가 없으면 `NF_001`, 태스크가 여럿이면 `VAL_002`
     `ambiguous`, 답하지 못한 레플리카가 있으면 `VAL_002` `replicas_unanswered`, 일괄 개입은 없다. 202 · steer 를
     모르는 실행기는 501 `unsupported`), `GET /v1/agents/{name}/steers/{id}` (일부가 답하지 못해 못 찾으면 `record: null`).
     `steer_id` 는 control plane 이 발급하고 저장하지 않는다 (레코드는 agentd). run steer 응답도 `steer_id` 를 싣는다.
     CLI (`agent-tasks` · `agent-steer` · `agent-steer-status`, #938) 와 Web UI (#939) 도 구현됐다

### Decision Hooks — 루프 안의 결정 모델

> **구현 상태**: 회상 필터와 도구 결과의 입력 판별 (`[untrusted: instructions detected]`) 은 구현됐다 (#596) — 질문은 기동 · 리로드 때 decisionset 에서 해석하고 (`agentd/bootstrap.py` `decision_uses`, 해석 실패 `MOD_001` · 조각 불일치 `MOD_004`), 판정은 `decision/uses.py` 가 한다. 회상 필터는 `min_score` 를 넘은 기억을 한 요청에 묻고 (질문을 기억마다 복제) 예산 전에 거른다. 묶어 묻는 모양 — state 하나에 `task` 와 번호 붙인 기억 k 개, `ask` 끝에 ` (memory i)` — 은 단건 `{task, memory}` 모양과 다르므로 묶음 라벨 세트 (`calibration/<question>.bundled.jsonl`) 로 따로 보정하고, 구간은 decisionset 질문의 `use_bands.recall_filter` 로 쓰임별로 선언한다 (#989, 04 Decisionset Rules 2 · 06 Calibration). 회상 기억에 대한 입력 판별 (메트릭 `use` · 로그 `decision_use` 는 `memory_screen` — 같은 manifest `input_screen` 선언 하나가 도구 결과 판별 `input_screen` 과 이것을 함께 켠다, 같은 질문에 구간만 쓰임별) 도 구현됐다 (#785, 09 Context Assembly 6) — 회상 필터 뒤에 필터가 남긴 기억을 같은 묶음 모양 (`{"text": {"1": …}}`, ` (memory i)`) 의 한 요청으로 묻고, `act` 인 기억의 출처 줄에 표시를 붙인다. 도구 게이트도 구현됐다 (#597) — 처음 맞는 게이트 하나가 호출마다 실행 전에 한 번 묻고 (state 는 태스크 입력 · 호출 이름 · 인자, `_fit` 로 자른다), 차단은 `gated: <사유>` 의 `is_error` 결과로 모델에 돌아가며 그 호출은 tool 메트릭에 세지 않는다. 차단 횟수는 태스크 수명의 카운터라 병렬 호출이 같은 차단 수를 볼 수 있다 (같은 턴의 호출은 각자 묻는다).

`spec.decision` 이 있으면 루프의 세 자리에서 결정 모델을 부른다. 셋 다 **원래 경로를 바꾸지
않는 층**이다 — provider 가 없거나 `uncertain` 이면 결정 모델이 없을 때와 같이 동작한다 (예외는 도구 게이트다 — 그 게이트의 `uncertain` (기본 `block`) · `unavailable` (기본 `allow`) 선언을 따른다)
([01-architecture.md](01-architecture.md) Decision Models).

```python
# 1. 회상 필터 — 태스크 진입, auto-recall 직후 (09 Context Assembly)
hits = await self.recall(task)                                   # 검색은 인덱스가
if self.decision.recall_filter:
    hits = await self.decision.filter_relevant(task, hits)        # 상위 k 를 한 번에 물어 act/keep 만 남긴다

# 2. 입력 판별 — tool 결과 / A2A 응답이 대화에 들어가기 직전
outcome = tool_outcome(call, result)
if self.decision.input_screen and await self.decision.looks_like_instructions(outcome):
    outcome = outcome.flagged()                                  # 경계 표시를 강화하고 WARN + 메트릭. 버리지 않는다

# 3. 도구 게이트 — 부수효과 도구를 실행하기 직전
gate = self.decision.gate_for(call.name)
if gate is not None:
    verdict = await self.decision.gate(task, call, gate)          # act → 실행 / reject·uncertain(block) → 실행하지 않는다
    if verdict.blocked:
        return ToolOutcome(call.id, content=f"gated: {verdict.reason}", is_error=True)  # 모델이 다시 생각할 수 있게 결과로 돌려준다
```

1. **호출 횟수**: 회상 필터는 태스크당 1회(상위 k 를 한 요청에), 입력 판별은 결과당 1회, 게이트는
   게이트된 호출당 1회. 루프의 turn 마다 반복하지 않는다
2. **게이트는 편의다**: 컨테이너 안의 검사이므로 강제 수단이 아니다 (01 Access Control).
   부수효과의 진짜 통제는 이그레스 판정과 도구 주입 여부다. 그래서 `unavailable` 기본값은
   `allow` + WARN — provider 장애가 에이전트 전체를 멈추게 두지 않는다. `block` 은 그 도구의
   부수효과가 provider 장애보다 비싼 경우에만 선언한다
3. **차단은 태스크 실패가 아니다**: 게이트에 걸린 호출은 `is_error` 결과로 모델에 돌아간다 —
   모델이 인자를 고치거나 다른 길을 택할 수 있다. 같은 도구가 한 태스크에서 두 번 차단되면 그
   태스크의 이후 호출도 차단한다 (게이트를 두드리는 루프 방지)
4. **판별은 신호다**: 입력 판별의 `act` 는 경계 표시(`[untrusted: instructions detected]`)와
   `error_code` 없는 WARN 로그, `aaestro_decision_bands_total{use="input_screen"}` 로 남는다.
   결과를 버리거나 태스크를 멈추지 않는다 — 03/09 의 경계 규칙은 결정 모델 없이도 유지된다
5. **게이트에 넣는 state**: 태스크 입력(렌더된 프롬프트가 아니라 `TaskRequest.input`)과 도구
   호출(이름·인자)만. 대화 전체를 보내지 않는다 — 비용이자 외부 반출이다
6. **결정은 타임아웃이 짧다**: `decision.timeout_s`(기본 5초) — 넘기면 `unavailable` 로 취급한다.
   판정이 생성만큼 느리면 두는 의미가 없다. 태스크의 취소 · 마감은 unavailable 이 아니다 — provider 가 취소를
   삼키거나 다른 예외로 가려도 결정 클라이언트가 되살려 올린다 (#1316)

## Decision Tasks — 그래프 decision 노드

그래프가 노드를 `decision:` 으로 선언하면 ([04-module-system.md](04-module-system.md)) 그 노드의
태스크는 LLM 루프를 타지 않는다. agentd 는 `TaskRequest.decision` 을 보고 결정 한 번으로 답한다.

```python
async def decide(self, task: TaskRequest) -> TaskResult:
    ask = task.decision                                          # alias.question + 어느 입력 키를 state 로 보낼지
    question = self.decisionsets.resolve(ask.question)
    state = render_state(task.input, ask.fields)                 # 선언된 키만 텍스트로 — 프롬프트 템플릿 없음
    decision = await self.decision_model.decide(state, [question])
    return TaskResult.completed(task, output={
        "value": decision.value,             # predicate: bool / rating: 등급 / choice: 보기
        "band": decision.band,               # act | uncertain | reject
        "probability": decision.probability,
        "distribution": decision.distribution,
    })
```

1. **같은 계약**: TaskRequest/TaskResult, 멱등성, timeout, 로깅·메트릭은 그래프 태스크와 같다.
   usage 는 0 토큰이다
2. **에이전트가 provider 를 가진다**: 노드는 `agent:` 로 결정을 내릴 에이전트를 가리키고, 그
   에이전트의 `spec.decision` 이 provider 와 decisionset 을 정한다. `spec.decision` 없는
   에이전트에 decision 노드를 물리면 배포 검증 실패 (`MOD_001`)
3. **답은 state 로**: 결과는 `output_map` 으로 state 에 병합된다. edge 조건은 state 를 읽는다 —
   조건 안에서 결정 모델을 부르지 않는다 (재개 시 재판정 금지, 01 Decision Models 3)
4. **unavailable 은 실패가 아니라 uncertain 이다**: provider 가 닿지 않으면 `band: uncertain`,
   `value: null` 로 답하고 WARN 을 남긴다 — 그래프의 기본 edge 가 원래 경로(LLM 노드)로 보낸다.
   그래서 decision 노드에는 조건 없는 기본 edge 가 하나 있어야 한다 (04 검증).
   태스크 자신의 마감 (`config.timeout_s`) 이 결정 전에 지나도 같다 — 칸 대기 · 같은 키 실행의 합류 대기 ·
   결정 호출 도중 어디서든 agentd 는 `TO_001` 대신 같은 `uncertain` 출력의 `completed` 로 답하고 WARN
   (`agent`, `task_id`, `decision_use`, `question`) 과, 결정 클라이언트가 있으면 (없으면 WARN 만) `aaestro_decision_unavailable_total{reason="timeout"}` 을
   남긴다 (`/invoke` · `/stream` 같음, #912). 취소 (`canceled`) · drain 거절 (`RT_005`) · 검증 거절은 그대로다.
   마감으로 낸 uncertain 은 완료 캐시에 남지 않아 같은 태스크의 재호출은 다시 결정한다 (provider unavailable 의 uncertain 은 남는다)
5. **decide 분기가 없는 실행기**: 커스텀 entrypoint · echo 실행기는 decision 태스크를 받지 못한다 — agentd 서버가
   실행기에 넘기지 않고 `completed` + `band: uncertain` (`value` · `probability` · `distribution` null, 4 와 같은
   모양) 으로 답하고 WARN (`agent`, `task_id`) 을 남긴다. 배포 검증은 정적으로 아는 커스텀 entrypoint 만
   decision 노드에서 `MOD_002` 로 거절한다 (echo 는 이미지라 알 수 없다)
6. **direct 요청에는 없다**: `decision` 은 그래프 노드가 넣는다. direct 요청은 항상 LLM 경로다 —
   Control API 는 `node_id` 없이 `decision` 을 실은 태스크를 `VAL_002` (400, details 는 `field` · `reason`
   만) 로 거절하고, A2A 수신은 본문의 `decision` 을 버린다

## Direct Requests — 인터랙티브 직접 호출

모든 에이전트는 그래프 run 과 무관하게 **직접 요청**을 받을 수 있다.
클라이언트가 특정 에이전트를 지목해 단독 태스크를 실행하거나 스트리밍 대화를 나누는 경로다.

```
Client → Control Plane → Runtime → 대상 에이전트 Control API (/invoke | /stream)
```

### Direct Request Rules

1. **동일 계약**: direct 태스크도 TaskRequest — `node_id=None`,
   `run_id` 는 runtime 이 발급한 `direct-` prefix 의 ad-hoc id — 그래프 run 제출 (control plane ·
   `aaestro run --run-id`) 은 이 접두사의 id 를 `VAL_002` 로 거절한다 (#763)
   - 경로는 control plane `POST /v1/agents/{name}/invoke` · `/stream` 이다 (#396, `runtime/direct.py`
     `DirectDispatcher`). 본문은 `input` 과 `config` 의 `timeout_s` · `max_turns` · `locale` 뿐 — 그 밖의
     키 (`task_id` · `run_id` · `trace` · 모델 등) 는 `VAL_002`. 운영자 토큰만 닿는다.
     같은 에이전트를 둘 이상의 배포가 띄우면 쿼리 `?deployment=<id>` (CLI `agent-invoke --deployment`) 로 하나를
     지목해야 하고 (#476), 지목하지 않으면 `409` `RT_010` (`details.deployments`) 이다. 지목한 배포가 그 에이전트를
     띄우지 않으면 `NF_001`, 하나만 띄우면 선택자는 선택이다
   - 배포 id · run id 는 프레임워크가 발급하면 ULID (소문자 Crockford base32 26자, `core/identifiers.py`) 이고 direct run 은 `direct-` + ULID 다. 운영자가 지정한 run id 는 식별자 규칙만 지난다 (#1131)
   - `run_id` (`direct-<ulid>`) 와 `task_id` (UUID) 는 runtime 이 발급하고, `trace.graph` 는 `None` 이다 —
     에이전트 메트릭은 `"direct"` 로 센다. 배포되지 않은 에이전트는 `NF_001`, 준비된 레플리카가 없으면 `RT_009`
   - run 저장소 · checkpointer 에 기록하지 않는다 (Rule 3). control plane 의 `max_concurrent_runs` 에도 세지 않는다
   - 실행 중 steer 는 `/stream` 이 본문보다 먼저 응답 헤더 `x-aaestro-run` · `x-aaestro-task` 로 알린 run id 로
     한다 — 동기 `/invoke` 의 호출자는 응답 전에 id 를 모른다
   - 진행 중 direct 태스크의 추적 (run id → 받은 레플리카) 은 control plane 프로세스 메모리다 — 스트림은
     id 를 헤더로 알리기 **전에** 올리고 응답이 끝날 때 (본문이 시작되지 않은 끊김 포함) 지운다. control plane
     재시작 뒤나 다른 인스턴스에서는 그 id 의 steer · 취소가 `NF_001` 이다. 에이전트가 스트림 요청에 답하기
     전 (agentd 는 응답 헤더 전에 추적한다 — API Rules 6) 의 steer 는 에이전트의 `NF_001` 그대로다 — 보관하지 않는다 (남은 한계). 그 `NF_001` 을 받았을 때만 다시 보낸다 (느렸을 뿐인 steer 는 이미 접수됐을 수 있다)
   - 실행 중 취소는 control plane `POST /v1/runs/{run_id}/cancel` (본문 없음, #750) — steer 와 같은 순서로
     run 저장소를 먼저 보고, 기록 없는 `direct-` id 만 그 태스크를 **받은** 레플리카의 `/v1/cancel/{task_id}`
     로 보낸다 (다시 라우팅하지 않는다). 응답은 접수 (`202` `cancel_requested`) 이고 결과는 원래 invoke
     (`status: canceled`) · stream (`done` / `canceled`) 이 정한다. 스트림을 에이전트가 아직 추적하지 않아
     (스트림 요청에 답하기 전) 404 면 취소를 보관하고 같은 `202` 다 — 업스트림을 열기 전이면 열지 않고
     `canceled` 로 끝내고, 열었으면 에이전트가 답하자마자 (응답 헤더 — 취소가 404 를 기다리는 사이 답이 왔으면
     그 자리에서) 다시 보내고 또 404 면 이후 이벤트마다 다시 보낸다 — 그때는 다음 이벤트까지 늦다 (수명은
     태스크와 같다). 이미 끝났지만 마지막 이벤트를 중계 중인 태스크도 보관되고 `202` 다
     (결과는 `completed`). 다시 보내기가 404 가 아닌 이유 (timeout · 연결) 로 실패하면 보관을 버리고 WARN 한 번 —
     취소가 반영됐는지는 알 수 없다 (에이전트가 실패 전에 받아들였을 수 있다 — 스트림의 종료 결과로 판단한다). 끝났거나 모르는 id · invoke 에 대한 에이전트의 404 는 `NF_001`, 형식이 틀린 id 는 `VAL_002` (값 없음),
     그래프 run 은 `501` (drain 으로 멈춘다).
     CLI `aaestro agent-invoke` 는 동기 invoke 만이라 실행 중 취소가 없다 — 취소하려면 stream 으로 보낸다
2. **템플릿 선택**: `node_id` 가 없으므로 promptset 의 `default` 템플릿 사용
   ([04-module-system.md](04-module-system.md) 호환성 규칙)
3. **Graph State 불간섭**: direct 태스크는 어떤 graph run 의 state 도 읽거나 쓰지 않는다
4. **동등한 규칙 적용**: timeout / max_turns / usage 집계 / 로깅 — 그래프 태스크와 동일.
   Direct 요청 중에도 allowlist 내 peer A2A 호출 가능
5. **동시성**: direct 태스크와 그래프 태스크는 같은 큐에서 처리 — 에이전트별 동시 실행
   상한(`max_concurrent_tasks`, 기본 4) 공유. 상주 그래프에 붙은 에이전트도
   직접 요청에 응답 가능해야 한다. 같은 키 (호출자, `task_id`) 의 진행 중 실행에 합류해 기다리는
   동안은 칸을 빌려주고, 결과를 받으면 놓으며, 앞선 실행이 취소돼 재실행할 때만 되잡는다 — 합류
   호출도 합류를 알아채기 전에는 칸 대기열에 한 번 선다 (#754)
6. **인터랙티브 세션**: 멀티턴 대화는 클라이언트가 대화 이력을 재전송하는 stateless 방식
   기본 — 에이전트가 세션 상태를 메모리에 쥐지 않는다

## Registering Agents

### Declaration Keys (#1133)

에이전트 선언의 식별자 (키) 는 서버가 발급하는 ULID (소문자 Crockford base32 26자, `core/identifiers.py`
`new_ulid`) 다. 키는 선언 계보마다 하나이고 버전은 `metadata.version` 이다. 키는 `metadata.name` 자리에 그대로
놓인다 (이름 정규식을 만족한다) — 볼륨 · 이미지 태그 · secret 경로 · 기억 · 권한 · 메트릭 라벨이 쓰는 값이 그 키다.
자원은 키로만 가리킨다 (그래프의 `agents/<키>@<버전>`, 채널 binding, API 경로, CLI 인자). 표시 이름
`metadata.display_name` (#1132) 은 겹쳐도 되는 표시용 값이다.

- 만들기: `POST /v1/agents` · `POST /v1/graphs` — 본문은 `PUT` 과 같은 선언이되 `metadata.name` 이 없어야 한다
  (있으면 `VAL_002`, 값은 싣지 않는다). 서버가 키를 발급해 같은 검증 · 저장 경로로 쓰고 `201` + `{"name", "path"}`.
  파일은 없을 때만 만든다 — 이미 있으면 덮어쓰지 않고 `STOR_003` (retryable — 다시 부르면 새 키).
- 갱신: `PUT /v1/{agents,graphs}/{키}` 와 `PUT /v1/declarations` 는 갱신 전용이다 — 카탈로그에 없는 키는 `NF_001` (404) 이고
  아무것도 쓰지 않는다. 새 선언은 만들기 라우트를 에이전트 → 그래프 순으로 부른다 (원자적 일괄 생성은 없다).
- ULID 만 받는다 (#1137): 카탈로그는 ULID 모양이 아닌 키의 에이전트 · 그래프 선언을 목록에서 빼고 (`Problem` `VAL_002`) 단건 조회 · 저장 · 삭제를 `VAL_002` 로 거절한다. 옛 이름 선언의 이주는 `docs/en/runbooks/declaration-keys.md`.

### Agent Registry

```
agents/                     # 선언만 — 빌드 입력은 두지 않는다
├── 01mahhb0e8wr7ksc8j61hcqqw0/   # display_name: planner (디렉토리 이름 = 선언 키)
│   └── manifest.yaml
├── 01mahhb0eaer0t736vv14ktctf/   # display_name: researcher
│   └── manifest.yaml       # spec.entrypoint: agent:ResearchAgent
└── 01mahhb0ec1fe7jhz6v2hb62sg/   # display_name: writer
    └── manifest.yaml

Material store (agent, version) → files      # 커스텀 에이전트의 빌드 재료
├── Dockerfile              # 선택 — 없으면 스켈레톤
└── src/
    └── agent.py            # BaseAgent 커스텀 구현
```

1. **Declarative Agent** (기본): manifest 만으로 정의 — agentd 의 기본 실행 루프 사용.
   base 이미지에 선언(manifest, modules)을 읽기 전용으로 마운트해 돈다. 빌드 없음.
   대부분의 에이전트는 promptset + skillset 조합으로 충분해야 한다.
   `requirements.txt` 가 있는 skillset 은 declarative agent 에 붙일 수 없다 — 설치는 이미지 빌드만 하므로
   배포 검증이 `MOD_002` 로 거절한다 (선언 저장 · 초안 검증은 거절하지 않는다 — 재료는 저장된 선언 버전에만
   올릴 수 있다) (#436, 04 Loading Isolation). 재료를 올려 커스텀 이미지로 굽는다
2. **Custom Agent**: 빌드 재료의 `src/agent.py` 에 `BaseAgent` 서브클래스 제공. 에이전트 이미지는 allowlist 만
   싣고 (Container Standards 2), 커스텀 에이전트가 기대도 되는 공개 표면은 `image-sources.toml` `[agent].roots` 다:
   `aaestro.core.{agent,errors,events,skill,tools,manifest}` · `aaestro.observability.logging` ·
   `aaestro.modules.boundary` (`fence_input`) 와 `AgentContext` 로 주입되는 타입. 그 밖의 이미지 안
   모듈은 프레임워크 내부라 안정 계약이 아니다 — 재료의 `src/` 에서 import 하지 않는다. manifest 의
   `spec.entrypoint: agent:ResearchAgent` 로 지정. 커스텀 구현도 모든 계약 규칙 준수
3. **Build Materials**: 커스텀 에이전트의 `Dockerfile` 과 `src/` 는 저장소가 아니라
   **재료 스토어**에 `(에이전트, 버전)` 단위로 둔다 (`PUT /v1/agents/{name}/materials`,
   `aaestro agent-push`). 같은 버전의 재료는 불변이고, 배포 중인 에이전트의 재료는 바꾸지
   못한다. 굽는 것은 명시적 단계다 (`POST /v1/agents/{name}/image`, `aaestro agent-build`):
   임시 디렉토리에 선언과 재료를 조립해 `aaestro/agent-<name>:<version>` 으로 굽고 지운다.
   manifest 가 `runtime.image` 를 선언하면 그 태그와 같아야 한다 (다르면 `VAL_002`)
4. 그래프는 에이전트를 `agents/{name}@{version}` 으로만 참조

## Monitoring per Agent

에이전트 단위로 반드시 수집하는 지표 (구현은 [05-error-handling.md](05-error-handling.md)):

- 태스크 성공/실패율, 태스크 latency (p50/p95)
- 모델 토큰 사용량, tool 호출 횟수/실패율
- 결정 호출 횟수·지연, 쓰임별 구간 분포 (`uncertain` 비율), 게이트 차단 횟수
- 컨테이너 재시작 횟수, health check 실패율
- MCP 세션 상태, A2A 호출 성공률
