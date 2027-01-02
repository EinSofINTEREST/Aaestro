# Protocol Integration Rules — A2A and MCP

## Core Principle: Per-Agent Isolation

프로토콜 자원은 **에이전트 단위로 격리**된다. 이것이 Aaestro 프로토콜 계층의 제1원칙이다.

1. **소유권**: 모든 A2A 엔드포인트와 MCP 서버/세션은 정확히 하나의 에이전트에 속한다
2. **공유 금지**:
   - 여러 에이전트가 하나의 MCP 서버 프로세스를 공유하는 것 금지
   - 에이전트 컨테이너 밖의 "글로벌 MCP 허브" / "공용 tool 게이트웨이" 금지
   - A2A 엔드포인트를 우회하는 에이전트 간 직통 채널 금지
   - **예외 — egress proxy**: 공유 프록시는 도구를 **호스팅하지 않고** MCP 세션도 갖지 않는다.
     에이전트가 연 호출을 요청 단위로 판정하고 전달만 한다. MCP 서버는 여전히 에이전트별
     (stdio / 전용 사이드카 / external) 이고, 프록시는 그 사이의 강제 지점일 뿐이다
     (아래 Egress 절)
   - **예외 — 채널 게이트웨이** (`python -m aaestro.channels`): 메신저 (Slack · Telegram) 와 control plane 사이의
     **전달 전용 경계** 다. 도구를 호스팅하지 않고 에이전트 · 프로토콜 (A2A · MCP) 세션을 갖지 않는다.
     플랫폼 자격은 이 프로세스만 쥐고 (선언은 env 키 이름만), control plane 에는 채널 범위 토큰으로
     세션 만들기 · 인증 확인 (`GET /v1/auth`, 본문 없는 204 — 토큰 증명만) 과, **채널이 만든 세션에 한해** 세션 조회 · 메시지 보내기, **채널이 제출한 run 에 한해** run 조회 · 게이트 조회 · 게이트 결정 · steer · 평가 (`POST /v1/runs/{id}/feedback` — 피드백 조회는 운영자 전용, #1092) 에만 닿는다
     (run 제출 · direct invoke · 배포 목록 · 세션 목록과 닫기는 운영자 전용이고, 운영자의 세션 · run 이나 모르는 것은 다른 운영자 라우트와 같은 401). 대화마다 세션 하나 — 이력 · 큐 · run 은 control plane 이 쥔다 — 에이전트 컨테이너에 직접 닿지 않는다.
     메시지 본문은 untrusted input 이라 바인딩의 `input_key` 값으로만 전달된다
     (`docs/en/channels.md`). 채널은 운영자 자산이고 그룹에 속하지 않는다 — 그룹은 리소스 스코프이지
     연결 권한이 아니다 (Group Neutrality 와 같은 결). 어느 그룹의 그래프 · 에이전트든 바인딩 대상이 된다.
     대상 배포의 존재는 기동 때가 아니라 메시지를 넘기는 시점에 확인하고, 없으면 그 대화에 고정 안내만 보낸다
3. **선언 필수**: 에이전트가 사용하는 모든 프로토콜 자원은 manifest 에 선언되어야 한다
4. **격리 경계 = 컨테이너 경계**: MCP 서버는 소유 에이전트의 컨테이너 내부(stdio) 또는
   해당 에이전트 전용 사이드카로만 실행된다

### Why

- 에이전트별 권한 경계가 명확해진다 — 에이전트 A 의 filesystem MCP 가 B 의 데이터를 볼 수 없음
- 에이전트를 그래프에서 분리하면 그 프로토콜 자원도 함께 정리된다 (누수 없음)
- 장애 격리 — 한 에이전트의 MCP 서버 crash 가 다른 에이전트에 전파되지 않음
- 모듈형 연결/분리 목표와 일치 — 에이전트는 자신의 자원을 전부 들고 이동하는 단위

## A2A (Agent2Agent) Integration

### A2A Server Rules

각 에이전트는 자신의 A2A 서버를 컨테이너 내부에서 직접 노출한다.

1. **AgentCard**
   - manifest 로부터 자동 생성이 기본 (`name`, `description`, `capabilities`, skills 요약)
   - Card 의 skill 목록은 실제 로드된 skillset 과 일치해야 함 — 수동 작성 금지
   - `GET /v1/card` (Control API) 와 A2A well-known 경로 양쪽에서 같은 정보 제공 (표시 이름 포함 — 아래 줄의 `name` 자리 차이만 예외)
   - 표시 이름 (`metadata.display_name`, #1134): Control 카드는 `name` = 키 그대로에 선택 필드 `display_name` (없으면 필드 자체가 없다),
     well-known 카드 (a2a-sdk protobuf — 사람이 읽는 이름 자리가 `name` 하나뿐) 는 `name` = 표시 이름 (없으면 키). 두 카드가 같은 표시 이름을 싣는다

2. **Port Assignment**
   - Runtime 이 `protocols.a2a.port_range` 에서 **레플리카마다** 포트 하나씩 할당 (#853 — 에이전트당 하나가 아니다)
   - 에이전트 코드는 포트를 하드코딩하지 않고 `AgentContext.a2a_port` 사용

3. **Task Lifecycle Mapping**
   - A2A task 상태를 내부 TaskStatus 로 매핑:
     `submitted → working → completed | failed | canceled`
   - 스트리밍 지원 시 A2A 이벤트 ↔ 내부 TaskEvent 1:1 매핑 유지

### A2A Client Rules — Connection Allowlist

에이전트 간 A2A 호출은 **그래프 config 의 `connections` 에 선언된 쌍만** 허용된다.

```yaml
# graphs/01mahhb0eqs7775ke3eyh7cr37.yaml (발췌)
spec:
  connections:
    - caller: researcher
      callee: planner
      # researcher → planner 방향 호출만 허용. 역방향은 별도 선언 필요.
```

1. **Enforcement**
   - **Callee 측이 강제 지점이다**: 피호출자 A2A 서버는 호출마다 호출자의 에이전트 신원으로
     레지스트리에 `a2a` 판정을 묻고, 거부면 `A2A_004`. 연결을 회수하면 재배포 없이 다음
     호출부터 거부된다. 통제받는 주체는 **호출자**이고 피호출자의 서버는 호출자 컨테이너 밖에
     있으므로 01 의 원칙을 만족한다 ([01-architecture.md](01-architecture.md) Access Control)
   - 호출자 신원은 호출자 컨테이너가 위조할 수 없어야 한다 — 피호출자는 호출자가 내민 자격을
     레지스트리로 확인하고, 그 자격은 다른 강제 지점에서 재사용할 수 없게 호출 대상에 묶는다
     — 대상은 피호출자의 이름과 **배포** 다: 다른 배포의 같은 이름 에이전트는 그 표를 거절한다
     (`A2A_004`, #933). 권한 에이전트만 예외이고 (연결이 없으므로 응답 예산도 없다), 배포 간 통신은 각 배포의 코디네이터 경유로 따로 다룬다 (범위 밖)
   - 레지스트리 없이 배포가 공유하는 서명 키로 호출자를 확인하는 **토큰 모드** 는 강제 지점이
     아니다 — 키를 쥔 모든 에이전트가 다른 에이전트 행세를 할 수 있다. 명시적 opt-in
     (`AAESTRO_ALLOW_A2A_TOKEN_MODE=1`) 이 있을 때만 받는다 (Rule 8, #415)
   - Caller 측: agentd 가 allowlist 에 없는 callee 로의 호출을 `A2A_004` 로 먼저 거부한다 —
     헛호출을 줄이는 **편의**이지 강제 수단이 아니다 (컨테이너 안의 검사)
   - 그래프 `connections` 선언이 기본 권한이고, 운영자는 그것을 실시간으로 회수할 수 있다
   - **A2A 포트가 여는 것은 둘뿐이다**: 자격 없이 읽는 AgentCard (well-known 경로) 와 JSON-RPC
     엔드포인트. JSON-RPC 에서는 새 태스크를 보내는 요청 (`SendMessage` / `SendStreamingMessage`)
     만 검사를 거쳐 연다 — 두 모드 모두 SDK 가 태스크를 만들기 **전에** 호출자를 확인한다.
     SDK 가 여는 나머지 — 태스크 조회·목록·구독·취소, push 설정, 확장 카드, 기존 태스크에 잇는
     메시지 — 는 누가 묻든 같은 응답으로 거절한다 (존재 여부도 알려 주지 않는다). 문서 라우트 ·
     REST 바인딩 · 구버전 호환은 켜지 않는다. SDK 가 요청 메서드를 추가하면 열지 거절할지
     분류하기 전에는 구조 테스트가 통과하지 않는다
   - **태스크 store 는 끝난 태스크를 쥐지 않는다**: 읽는 창구가 없으므로 store 는 태스크를 실행
     중에만 들고, 끝나면 (성공·실패·거부) 버린다 — 요청 수만큼 쌓이는 상태는 02 Statelessness
     위반이다. 에이전트 안에서 새어 나온 취소로 끝난 실행은 `canceled` 로 답한다 — SDK producer 가
     취소를 삼키면 종결 상태 없이 끝나 활성 태스크 레지스트리에 본문을 든 채 남는다 (#420). SDK 가
     실행을 끊는 취소 (레지스트리 종료) 는 그대로 전파한다
   - **거절은 피호출자가 센다**: `aaestro_a2a_refusals_total{callee, reason}` — guard 가 거절한
     요청과, SDK 가 JSON-RPC 오류 코드로 거절한 요청 (깨진 JSON · JSON-RPC 모양이 아닌 요청 ·
     잘못된 params · 틀린 `A2A-Version` 은 `malformed`, 없는 메서드는 `unsupported` — 응답 코드로
     세므로 guard 를 지난 뒤 SDK 가 낸 같은 코드도 든다) 을 함께 센다 (#724). 되돌릴 수 없는 `id` (짝 없는 surrogate) 는 실행하지 않고 `-32600` · `id: null` 로 답한다 (`malformed`, #1277). `params` 의 어느 자리든 (키 포함) 짝 없는 surrogate 가 있으면 호출자 확인 전에 받은 값 없이 `-32602` 로 답한다 (`malformed`, #1296) — SDK 는 오류에 받은 값을 되실어 자리에 따라 -32603 · ERROR 가 된다. 배치 (최상위가 배열) 도 원소를 보지 않고 `-32600` · `id: null` 로 여기서 답한다 (`malformed`, #1296). 그 밖에 SDK 가 이 코드들로 거절한 응답은 SDK 가 `data` · `message` 에 받은 값 (params 조각 · 모르는 필드 이름 · `A2A-Version` 헤더) 을 되실어 코드와 `id` 만 남기고 코드별 고정 오류로 바꿔 내보낸다 (#1304). 본문은 1 MiB (`A2A_BODY_MAX_BYTES`) 까지 — 호출자 확인보다 먼저 보고, 넘으면 HTTP 200 의 `-32600` 으로 답한다 (`malformed` 로만 센다, #744). 넘친 요청만 헤더로 호출자를 확인해 (`InboundGuard.recognizes` — 세지 않고 남기지 않는다) 확인된 호출자의 본문은 02 API Rules 7 의 한도로 읽어 버리고, 확인되지 않았거나 판정할 수 없으면 더 읽지 않고 닫는다 (#1263). guard 가 거절한 send 는 `-32004` 와 코드 · 피호출자만 실은 고정 메시지로 답한다 — 헤더의 호출자 이름은 응답에도 로그에도 싣지 않고, 내부 오류 (-32603) 가 아니라 요청마다 ERROR 로 남지 않는다 — 레지스트리가 피호출자 자신의 자격을 거절한 `misconfigured` (운영자가 고칠 설정) 만 ERROR 다 (#744) — 그것도 상태가 나빠질 때 한 번 (그 뒤 레지스트리가 새로 확인한 (`fresh`) 통과가 있으면 다시 — 캐시 적중은 세지 않는다) 이고 반복은 메트릭만 센다 (#773). 자격을 통과한 send 의 깨진 본문 (`VAL_001` · `VAL_002`) · 깊이 초과 (`A2A_005`) 도 태스크를 만들기 전에 같은 `-32004` 로 답하고 `malformed` · `too_deep` 으로 센다 — 실행기에서 거절하면 SDK 가 -32603 과 요청마다 ERROR 를 낸다 (#773). 수신 거절이 만드는 에러 객체에도 확인되지 않은 호출자 이름을 싣지 않는다 (`unknown`, #773). 상한 거절은 본문이 남았을 수 있어 `connection: close` 로 연결을 닫는다. 해석할 수 없는 본문은 SDK 에 넘기지 않고 앱이 `-32700` 으로 답하며, SDK 가 직접 거절한 요청에
     요청마다 남기는 로그 (ERROR · traceback 포함) 는 버린다 — 집계는 메트릭이 한다. SDK 의 내부
     오류 ERROR 는 그대로다. 호출자 이름은 라벨이 아니고 거절 로그의 `a2a_caller` 도 아니다 (확인되지 않은
     주장이다). 레지스트리에 닿지 못해 판정하지 못한 호출 (`unreachable`) 은 거부
     (`A2A_004`) 가 아니라 `ACC_002` (network, retryable) 로 돌려보내고 호출자가 그 코드를 그대로 살린다 —
     레지스트리가 피호출자 자신의 자격을 거절한 경우 (`misconfigured`) 는 도달 불가와 따로 세고 상태가 바뀔 때 한 번 ERROR 로 남긴다.
     카드 둘 (Control `/v1/card` ·
     A2A well-known) 은 push 를 광고하지 않는다 — push 설정 요청을 전부 거절하므로
2. **Discovery**: 에이전트는 peer 의 주소를 직접 알지 못한다 —
   `AgentContext.peers` 로 주입된 (allowlist 기반) 목록만 조회 가능. 주입하는 주소 (`AAESTRO_A2A_PEERS`) 는
   `name=host:port|host:port,...` — 피호출자 **레플리카 전부** 를 레플리카 순서로 싣는다 (레플리카 1 이면 이전 형식과 같다).
   빈 항목 · 깨진 항목 · 중복 이름은 agentd 기동이 `CFG_001` 로 거절한다 (위치만 싣는다). 권한 에이전트 조회도
   처음 찾은 READY 배포의 정지되지 않은 레플리카 전부다 (#853)
3. **No Transitive Calls**: A 가 B 를 호출하고 B 가 C 를 호출하는 것은 각각의 선언이 있을 때만
   가능 — caller 의 권한이 전파되지 않는다
4. **Timeout & Retry**: A2A 호출은 timeout 필수 (기본 120s), 재시도는 caller 의
   `A2A_CALL_RETRY` (`NETWORK_RETRY` 의 백오프 + 카테고리 `a2a`, 최대 3회) — [05-error-handling.md](05-error-handling.md).
   전송 전 실패 (`A2A_001` · `A2A_002` — 호출 표 발급 실패 포함, 표는 시도마다 다시 받는다 · `ACC_002`) 만 다시 보내고
   `A2A_003` (cutoff · 호출 timeout) · `A2A_004` · `A2A_005` · `VAL_*` 는 재시도하지 않는다. 레플리카 넘어가기 (#853) 는 한 시도
   안에서 돌고, 전부 연결 전 실패일 때만 대기 뒤 다음 시도다. 재시도는 위임 태스크의 마감 (호출 시작 +
   `min(태스크 timeout_s, 호출 timeout)`) 안에서만 — 다음 대기가 남은 시간 이상이면 기다리지 않고 마지막 실패를 올리며,
   재시도한 시도는 호출 timeout 과 `config.timeout_s` 를 남은 시간으로 줄이고 같은 `task_id` 를 쓴다. circuit breaker 는
   호출당 한 번만 센다 (표 발급 실패와, 피호출자 상한을 넘는 본문의 전송 전 거절 `VAL_002` `too_large` 는 세지 않는다 — 재시도도 하지 않는다). 재시도마다 WARN `operation failed, retrying` (05 Retry Rules 4).
   위임 태스크의 마감 (`config.timeout_s`) 은 호출 timeout 이하로 실려 가고, 피호출자는 본문의
   `config` 중 그 값 하나만 읽어 자기 상한을 **줄이기만** 한다 — 호출자가 포기한 태스크가 피호출자에서
   끝까지 돌지 않게 (#395). 양수가 아니면 `VAL_002`
   - **레플리카 선택과 넘어가기** (#853): 호출자는 위임 `task_id` 의 rendezvous 해시 (`core.routing.rendezvous`,
     노드 태스크와 같은 함수) 로 집 레플리카부터 순위를 매기고, 고른 레플리카가 **전송 전 도달 불가** (`A2A_002`) 일 때만
     다음 순위로 넘어간다 (최대 레플리카 수, 넘어갈 때마다 WARN). `A2A_003` (cutoff 포함) · 4xx · `A2A_004` · `A2A_005` ·
     `ACC_002` 는 넘어가지 않는다. circuit breaker 는 edge 별 그대로 — 모든 후보가 실패할 때만 센다.
     알려진 한계: 집에서 끊긴 (cutoff) 위임을 다시 부를 때 집이 `A2A_002` 면 다음 레플리카에서 겹쳐 실행될 수 있다
     (합류 · 완료 캐시는 레플리카마다)
5. **Depth Limit**: A2A 호출 체인 깊이 상한 (기본 3) — `TraceContext.depth` 로 전파/검증,
   초과 시 `A2A_005` (순환 위임 방지)
6. **Peer Symmetry (우열 없음)**: A2A 연결에 상위/하위 개념이 없다 — 호출 방향은
   순전히 선언의 문제이며, 역방향도 선언하면 허용된다. 상호 선언 시 양방향 협업
   (교차 질의/위임) 가능 — 폭주는 depth limit 과 timeout 으로만 방지
7. **Group Neutrality**: 그룹 소속 ([01-architecture.md](01-architecture.md)) 은 연결에
   어떤 자동 권한도 부여하지 않는다 — 같은 그룹이라도 allowlist 선언 없는 호출은
   `A2A_004`. 그룹은 리소스 스코프, 연결은 그래프 배선 — 두 축은 직교한다
8. **Task Id Is Caller-Chosen**: A2A 태스크의 `task_id` 는 보낸 쪽이 고른다. 프레임워크는 그 값이
   다른 호출자에게 추측 불가능하다고 가정하지 않는다. 그래서 피호출자는
   (레플리카를 `task_id` 로 고정하는 이유도 이것이다 — 같은 위임이 같은 레플리카로 가야 (호출자, `task_id`) 합류 · 완료 캐시가 성립한다. AgentCard · SDK 클라이언트는 레플리카마다 둔다 — 카드 URL 이 레플리카 자기 주소다)
   - **본문을 형식으로 거른다**: peer 본문의 식별자 (`task_id`, `run_id`, `node_id`, `trace` 의
     `trace_id` · `span_id` · `graph`) 는 문자열 · 비어 있지 않음 · 128자 이하 · 출력 가능한 문자만 ·
     앞뒤 공백 없음. 본문이 JSON 객체가 아니거나 필드 형태가 틀리면 `VAL_002`, 필수 필드가 없으면
     `VAL_001`. 거절 사유와 로그에는 필드 이름과 사유 종류만 싣고 **받은 값은 싣지 않는다**
   - **태스크별 상태의 키를 (호출자, `task_id`) 로 잡는다** (`TaskRequest.key`): 멱등 캐시와 진행 중
     태스크 표. Control API 로 온 그래프 · direct 태스크는 호출자가 없는 별도 공간이다. 같은 호출자의
     같은 id 재호출만 멱등이다. `task_id` 로 상태를 쥐는 새 자리는 반드시 이 키를 쓴다
   - **보장은 호출자 확인만큼이다**: 두 모드 공통으로 peer 는 Control 공간(`caller=None`)의 결과 ·
     상태에 닿지 못한다. peer 와 peer 사이의 분리는 레지스트리 모드에서만 성립한다 — 토큰 모드의
     호출자는 배포가 공유하는 서명 키로 확인한 헤더 주장이라 다른 peer 가 그 이름을 댈 수 있다.
     그래서 토큰 모드는 개발 · 단일 신뢰 영역 전용이다 (#415): 레지스트리 없이 양끝이 에이전트
     노드인 연결을 이으려면 `AAESTRO_ALLOW_A2A_TOKEN_MODE=1` opt-in 이 control plane 과 agentd 에
     있어야 하고, 없으면 배포는 컨테이너를 띄우기 전에, agentd 는 기동에서 `CFG_001` 로 거절한다.
     opt-in 이 있으면 사칭을 막지 못한다는 WARN 을 남긴다. opt-in 은 control plane 에 허용이 있을
     때만 에이전트에 넘긴다 — 게이트를 거치지 않는 재부착 · 재시작에서 허용이 없으면 넘기지 않아
     agentd 가 거절한다 (fail closed, WARN 에 graph · agent). `AAESTRO_*` 키는 매니페스트
     `env_allowlist` 에 적을 수 없다. 레지스트리 모드에는 opt-in 이 필요 없다. SDK 의 task 조회 · 취소 메서드(`GetTask` / `ListTasks` / `CancelTask`)는 이 분리의
     밖이다 (#414)
   - **`run_id` 도 보낸 쪽이 고른다**: 레지스트리 모드의 피호출자는 태스크를 실행하기 전에 표와 run id 로
     호출자가 그 run 의 노드인지 묻고 (`POST /v1/access/a2a/runs`, 피호출자 자신의 신원), 참일 때만 기억
     접근 (skill 의 `TaskMemory` · `memory_search` · auto-recall) 에 그 run 을 싣는다 (`TaskRequest.caller_in_run`, #765).
     아니거나 판정할 수 없으면 거절하지 않고 run 없이 진행하고 INFO (`a2a_caller` · `run_id` · `reason` ·
     `decision_source`) 를 남긴다. `direct-` run 은 묻지 않는다. 토큰 모드는 묻지 않으므로 늘 run 없이 간다.
     Control API 본문의 `caller_in_run` 은 `caller` 와 같이 버린다 (01 Access Control 권한 모델 7).
     레지스트리의 답은 표의 만료 (`valid_until`) 를 싣고 캐시는 그 뒤에 쓰지 않는다. run 이 확인되지 않은
     태스크가 다시 위임하면 본문에 부정 표식 `run_unconfirmed: true` 가 실리고, 피호출자는 그것이 있으면 묻지
     않고 run 을 싣지 않는다 — 좁히기만 하므로 본문에서 읽는다 (null 은 없음, 불리언이 아니면 `VAL_002`) — 이때도
     INFO 를 남기고 `reason` (`unconfirmed_upstream` / 레지스트리가 아니라고 한 `not_in_run`) 으로 가른다. 긍정 주장은 읽지 않는다.
     위임 id 는 호출자와 기억 범위를 seed 에 넣는다 — 범위가 다른 위임이 (B, id) 완료 캐시를 같이 쓰지 않게.
     알려진 한계: 체인의 모든 에이전트 이미지가 이 버전 이상일 때만 닫힌다 (배포 검증은 강제하지 않는다)
   - 로그 · 메트릭 · 응답의 `task_id` / `a2a_task_id` 는 보낸 쪽이 준 그대로다 — 갈리는 것은 내부
     키뿐이다
9. **Response Budget** (#372): 연결이 `response_budget` 을 선언하면 (04 Delivery Budget) 피호출자의 응답은
   호출자 컨테이너에 닿기 **전에** 예산을 지난다. 피호출자의 A2A 서버가 완료된 응답의 `output` 을 control plane
   `POST /v1/access/a2a/deliver` (`{ticket_hash, run_id, a2a_task_id, output}` — `caller` · 배포 필드는 없고 있으면 400)
   에 넘긴다. 호출자 신원 · 배포 · 그래프는 피호출자의 주장이 아니라 **레지스트리 기록** 에서 정한다 — 이 피호출자가
   확인 (verify, 허용) 한 표의 기록이고, 표 만료 + 태스크 최대 마감 (`VERIFIED_TICKET_KEEP_S`) 동안 남는다.
   기록이 없거나 만료됐거나 다른 피호출자의 것이거나, 지어낸 해시 · 회수된 호출자 · 호출자 그래프에 연결 없음은 모두
   `ACC_001` 이다. 예산은 호출자 신원 배포 그래프의 `caller → callee` 연결에서 고르고, 자격은 피호출자 자신의 신원이다.
   A2A 입구 (레지스트리 모드) 가 확인한 표 해시를 전달에 넘기고, 표가 없는 태스크는 원본 대신 `ACC_001` 로 실패한다.
   예산 값은 피호출자가 아니라 control plane 만 안다 (피호출자는 env `AAESTRO_A2A_BUDGETED` 의 호출자 이름으로 넘길지만
   가른다, 02 Secrets Injection). `reference` 의 원문은 **호출자 배포의** 전달 디렉토리 (배포 간 호출이면 호출자 쪽) 에만
   쓰이고 호출자만 ro 로 읽는다 — connection 밖의 에이전트는 그 디렉토리가 마운트되지 않아 읽지 못한다.
   피호출자 자신이 받은 원문을 가리키는 참조가 응답에 실리면 그 원문을 호출자 디렉토리로 복사하고 참조를 다시 쓴다
   (원문이 없는 참조는 원시 값으로 예산을 다시 받는다).
   - **전달 실패는 태스크 실패다**: deliver 가 실패하면 (`ACC_001` · `VAL_002` · `GRAPH_001` · 닿지 못함) 원본을
     보내지 않고 태스크를 실패로 끝낸다 — 마감은 태스크의 남은 시간이고 넘으면 `TO_001`. 조용히 원본을 흘리지 않는다
   - **확인된 호출자만**: 레지스트리 모드의 호출자만 대상이다. 토큰 모드의 호출자 이름은 사칭될 수 있어 적용할 수
     없으므로, 토큰 모드 배포가 `response_budget` 을 선언하면 배포 검증이 `VAL_002` 로 거절한다 (재부착 · 재시작도 같다)
   - **여러 예산 중 가장 작은 것이 이긴다**: 같은 (호출자, 피호출자) 에이전트 쌍을 잇는 연결이 둘 이상이면 (노드 id 만
     다르다) 예산이 있는 것 중 `tokens` 가 가장 작은 쪽을 쓴다 — 선언 순서로 느슨한 쪽이 이기지 않게

### When to Use A2A vs Graph Edge

| 상황 | 사용 |
|---|---|
| 워크플로의 정해진 다음 단계로 데이터 전달 | **Graph edge** (state 경유) |
| 실행 도중 peer 에이전트에게 부분 작업 위임 후 결과를 이어서 사용 | **A2A call** |
| 다른 에이전트에게 질의만 하고 즉시 응답 필요 | **A2A call** |
| 산출물을 여러 후속 노드가 소비 | **Graph edge** (state 경유) |
| LLM 판단이 필요 없는 하위 능력 | **Skillset tool** (에이전트 남발 금지) |

A2A 는 위임/질의용이다. 파이프라인 데이터 흐름을 A2A 로 구현하는 것은 안티패턴 —
checkpoint/재개가 불가능해진다.

## MCP (Model Context Protocol) Integration

### MCP Server Declaration

에이전트가 사용할 MCP 서버는 manifest 의 `spec.mcp.servers` 에 선언한다.

```yaml
spec:
  mcp:
    servers:
      # 패턴 1 — stdio: 에이전트 컨테이너 내부에서 자식 프로세스로 실행 (기본)
      - name: filesystem
        transport: stdio
        command: ["mcp-server-filesystem", "/workspace"]
        env_allowlist: []                # 서버 프로세스에 전달할 env 키

      # 패턴 2 — sidecar: 에이전트 전용 사이드카 컨테이너 (HTTP 계열 transport)
      - name: browser
        transport: streamable-http
        sidecar:
          image: mcp/playwright:1.2.0
          resources: {cpu: "0.5", memory: 512Mi}
        # URL 은 runtime 이 사이드카 기동 후 주입 — 수동 URL 기입 금지
        # 사이드카 이름은 해시 (aaestro- + 20 hex) 이고 주소는 배포 저장소의 이름 표에서 나온다 (#889)

      # 패턴 3 — external: 외부 원격 MCP 서버 (명시적 URL)
      - name: corp-search
        transport: streamable-http
        url: https://mcp.internal.example.com/search
        auth:
          type: bearer
          token_env: CORP_SEARCH_TOKEN   # env_allowlist 에도 등록 필요
```

### MCP Rules

1. **Placement**
   - stdio 서버: 소유 에이전트 컨테이너 내부에서만 실행
   - sidecar 서버: 소유 에이전트 (한 배포 안의) 와 1:1 — 다른 에이전트가 같은 사이드카에 접속 금지.
     사이드카 lifecycle 은 소유 에이전트를 따름 (에이전트 stop 시 함께 정리)
   - external 서버: 접속은 허용하되, 자격증명은 에이전트별로 분리 발급 권장

2. **Session Management**
   - `initialize()` 에서 세션 수립, 실패 시 에이전트 unhealthy (`MCP_001`)
   - 세션 단절 감지 시 자동 재연결 (backoff), 재연결 실패 누적 시 unhealthy
   - `shutdown()` 에서 세션/자식 프로세스 정리 — 좀비 프로세스 금지

3. **Tool Namespacing**
   - MCP tool 은 `mcp__{server}__{tool}` 로 네임스페이스 — skillset tool 과 충돌 방지
   - 동일 서버 이름 중복 선언 금지 (manifest 검증에서 차단)
   - 전체 이름이 선언된 모델 체인 (primary + fallback) 의 어느 provider 의 함수 이름 제약
     (OpenAI `{1,64}` · Anthropic `{1,128}`, 어댑터의 `TOOL_NAME_PATTERN`) 이라도 넘으면 광고하지 않고 WARN —
     기동은 막지 않고 이름은 자르거나 바꾸지 않는다
   - tool description 은 서버가 준 설명을 쓰되 **untrusted input** 이다 — 유니코드 범주 `C*`
     (폭 없는 문자 · bidi 제어 포함, 탭 · 개행 제외) 와 줄 · 문단 구분자는 공백으로,
     `core.markers.defang`, 1024자 상한 (`MCP_DESCRIPTION_MAX_CHARS`), 뒤에 출처
     `(from MCP server {server})`. 설명이 없으면 `MCP tool from {server}`.
     정리 순서는 공백 치환 → strip → 상한 자르기 → defang 이다 (자른 꼬리가 표기가 되지 못하게;
     상한은 defang 전 길이 기준이라 결과는 무력화 접미사만큼 길 수 있다).
     서버 inputSchema 는 **스키마 위치** 와 **데이터 위치** 를 구분해 정리한다 (출처 꼬리 없음).
     값을 통째로 보존: `enum` · `const` · `default` · `pattern` · `format` · `required` ·
     `dependentRequired` · `$ref` · `$id` · `$schema` · `$anchor` · `$dynamicRef` ·
     `$dynamicAnchor`. 하위 스키마로 재귀 (맵은 키 이름 그대로): `properties` ·
     `patternProperties` · `$defs` · `definitions` · `dependentSchemas` · `items` · `prefixItems` ·
     `additionalProperties` · `unevaluated*` · `propertyNames` · `contains` · `not` · `if` ·
     `then` · `else` · `allOf` · `anyOf` · `oneOf`. 그 밖의 모든 키 (`description` · `title` ·
     `examples` · `$comment` · `x-*` · 모르는 키) 는 데이터 위치라 안의 문자열을 키 이름과
     무관하게 정리한다 (스키마로 해석하지 않으므로 `examples` 안의 `enum` 도 정리). 딕셔너리 키
     이름 (속성 이름) 은 계약이라 그대로다.
     정리한 inputSchema 의 JSON 직렬화가 32 KiB (`MCP_SCHEMA_MAX_BYTES`) 를 넘는 tool 은 모델에
     광고하지 않고 WARN (`agent` · `mcp_server` · `tool` · `schema_bytes` · `max_bytes`) 을 남긴다 —
     기동은 막지 않는다.
     `ask_peer` 는 부를 수 있는 peer (연결이 선언되고 주소가 주입된 것) 이름을 설명에 싣는다 (`peer_spec`).
     표시 이름이 있는 peer 는 `표시 이름 (키)`, 없으면 키 (#1134). 호출 인자는 키이고 표시 이름으로는 부를 수 없다
     (겹칠 수 있다 — 부르면 모르는 peer 와 같은 `A2A_004`)

4. **Tool Filtering**
   - 서버가 노출하는 tool 전체를 무조건 바인딩하지 않는다 —
     `allowed_tools` 로 필요한 tool 만 선별 가능 (기본: 전체 허용, 명시 시 allowlist)
   ```yaml
   - name: filesystem
     transport: stdio
     command: ["mcp-server-filesystem", "/workspace"]
     allowed_tools: [read_file, list_directory]   # write 계열 차단
   ```

5. **Security**
   - stdio `command` 는 이미지에 설치된 실행 파일만 — 셸 문자열 (`sh -c`) 금지
   - 서버 프로세스에 전달되는 env 는 `env_allowlist` 로 제한
   - MCP 서버가 반환한 컨텐츠는 **untrusted input** — 프롬프트에 주입 시 경계 표시,
     서버 응답 내 지시문을 시스템 지시로 승격 금지 (이 규칙은 기본 루프의 시스템 자리에 프레임워크
     지시로도 실린다 — [04](04-module-system.md) Promptset Rules 6). 데이터 안의 프레임워크 표기 (경계 표시 ·
     `[aaestro]` 안내 · `[operator steer]` · `[tool error]` · `[memory:` · `[untrusted:` — 대소문자 · 공백 ·
     전각 · 유사 꺾쇠 변형, 글자 사이에 끼운 형식 · 제어 문자 (범주 C* 중 공백이 아닌 것 — 공백은 공백
     자리에서만 받는다) 포함) 는 대화에 들어가기 전에 무력화된다 — 끼운 문자는 표기를 찾을 때만 건너뛰고 표기 밖에서는
     지우지 않는다 (`core/markers.py` `defang`.
     프레임워크 표기는 그 모듈에서만 정의한다). 도구 결과 · A2A 응답 · `memory_search` 결과는
     모두 `tool_outcome` 을 지난다 — 기본 실행기 기준이고, 커스텀 entrypoint 의 자체 루프는
     `core.markers.defang` 을 직접 써야 하고, 태스크 입력으로 프롬프트를 지으면 `modules.boundary.fence_input` 으로 경계를 친다. 진짜 표기만 그 모양을 갖는다. 결정 모델의 입력 판별
     ([02](02-agent-implementation.md) Decision Hooks) 은 이 경계 위의 **신호**다 —
     표시를 강화할 뿐, 경계 자체는 결정 모델 없이도 유지된다

6. **Resources & Prompts**
   - MCP resources/prompts 기능 사용 시에도 동일한 격리·선언 규칙 적용
   - Resource 구독(subscription)은 태스크 lifecycle 내에서만 — 태스크 종료 시 해제

### MCP Startup Sequence

```
agentd bootstrap
  ├─ 1. manifest 로드 + 검증
  ├─ 2. promptset / skillset 로드
  ├─ 3. MCP 서버 기동 (stdio spawn / sidecar 대기 / external 접속)
  │     └─ 각 서버 initialize + tool 목록 수집 (timeout: 15s/서버)
  ├─ 4. tool registry 구성 (skillset + mcp, 네임스페이스 충돌 검사)
  ├─ 5. A2A 서버 기동 (enabled 시)
  └─ 6. health Ready 보고
```

- 3단계에서 하나라도 실패하면 Ready 로 전환하지 않는다 (부분 기동 금지)
- 단, manifest 에 `optional: true` 로 표시된 서버는 실패해도 기동 지속 + WARN 로그

## Egress — 외부로 나가는 모든 호출

에이전트는 외부 경로가 없는 내부 네트워크에만 있다 ([02-agent-implementation.md](02-agent-implementation.md)
Network). 외부로 나가는 호출은 전부 **egress proxy** 를 거치고, 프록시가 요청마다
레지스트리 판정을 적용한다.

### 무엇을 어디까지 보는가

| 대상 | 프록시 동작 | 판정 단위 |
|---|---|---|
| 모델 API | base URL 로 **종단** — 에이전트는 프록시를 provider 로 부른다 | 요청 — provider 이름 (`model`, #399 — `egress` 와 다른 판정 공간이라 `runtime.egress` 의 호스트가 종단을 열지 않고, provider 선언이 같은 호스트의 CONNECT 를 열지 않는다), 자격증명 주입 |
| 결정 모델 API | **HTTPS** base URL 로 종단 — 모델 API 와 같은 규칙 ([01](01-architecture.md) Decision Models). HTTP 는 명시된 private 목적지와 명시적 plaintext opt-in(테스트 대역·내부망)에서만 — 둘 다 있어야 하고 루프백도 예외가 아니다 (#595) | 요청 — 결정 provider 이름 (`decision`, #740 — `model` 과 같은 규칙: 선언은 `spec.decision.provider` 뿐, `runtime.egress` · 확장 상한으로 열리지 않는다), 자격증명 주입 |
| 원격 MCP (sidecar / external) | base URL 로 **종단** | **도구 이름** (`mcp_tool`), 자격증명 주입 |
| 그 밖의 외부 HTTPS | CONNECT 터널 | 목적지 호스트 (`egress`) |
| 구독 직결 모델 호출 (`spec.model.credential: subscription`, #1099) | CONNECT 터널 — 종단 · 키 주입 없음 | 프록시가 있는 배포에서 목적지 호스트 (`egress` — `runtime.egress` 선언, 프록시 없는 배포는 판정 없음 — 배포 검증 경고). `model` 판정은 없다 — 운영자 구독 토큰이 에이전트 env 에 있다 (02 Secrets Injection) |

판정 `ask` (#1071): 원격 MCP 도구 (`mcp_tool`) 와 CONNECT 목적지 (`egress`) 는 운영자가 물어보기로 지정할 수
있다 (01 Access Control 권한 모델 2). 로그의 `decision` 이 `ask` 로 가른다. record 모드에서는
거부처럼 기록만 하고 통과한다. 강제 모드의 동작은 아래 ask 보류다.

**ask 보류** (#1073): 강제 모드에서 판정이 `ask` 인 원격 MCP `tools/call`, MCP 서버 호스트의 `egress` 판정,
CONNECT 목적지는 거절하지 않고 **보류** 한다 — 프록시가 레지스트리에 보류 기록 (`POST /v1/access/pending`,
요약은 `tools/call` 인자의 JSON 을 1000자까지, CONNECT 는 목적지. run id 는 싣지 않는다 — 프록시는 run 을
모른다) 을 만들고 결정을 롱폴링으로 기다린다 (`egress/mcp.py`, `egress/connect.py` `hold`).
- **승인**이면 upstream 으로 그대로 보낸다. **반려 · 만료 · 보류 중 레지스트리 불가**면 보내지 않고
   `403` `ACC_001` 이다 (id 있는 MCP JSON-RPC 요청 하나는 HTTP `200` + JSON-RPC 오류 `-32001`, 메시지 `ACC_001: …` — 보류 기록 실패면 `ACC_002: …`. MCP 서버 호스트의 `egress` 거절도 같다 — MCP SDK 가 비2xx 의 다른 본문을 일반 문구로 바꾸기 때문이다. HTTP 상태만으로 판단하지 않는다. 403 · 503 은 CONNECT 와, 알림 · batch · GET 의 HTTP 오류 본문에만 해당한다). 보류 기록을 만들지 못하면
   `503` `ACC_002` 다. 메시지는 고정 문구 (`<kind> denied by an operator: <target>` · `<kind> held until it
   expired without a decision: <target>` · `<kind> held but no decision could be obtained: <target>`) 에
   운영자 reason 이 있으면 ` (reason: …)` 가 붙는다. 이 거절에는 모델 API 종단의 `x-aaestro-egress-error-code`
   헤더가 없다. reason 은 단일 요청의 JSON-RPC 오류 경로에서만 에이전트의 tool 실패 본문 (`cause.message` — 마스킹 · 1000자 · defang) 으로 모델에
   닿는다 — 신뢰하지 않는 글이다. batch · 알림은 HTTP 오류 본문이라 모델에 닿지 않는다
- **승인 기억** (#1074): 운영자가 `remember: "task"` 로 승인하면 (`POST /v1/access/pending/{id}/decisions`, 반려와 함께면
   `VAL_002`) 같은 (에이전트, 종류, 대상, 주장한 호출자, 주장한 태스크 id) 의 다음 보류는 그 승인 뒤 `access.ask_remember_s` (기본 600초)
   동안 기다리지 않고 승인된다 — 레지스트리가 `approved` (`decided_by: system:remembered`) 인 보류 기록을 새로 남기고
   (로그 `access ask remembered`) 프록시는 바로 보낸다. 태스크는 태스크 상태의 키와 같은 (호출자, 태스크 id) 다
   (A2A Client Rules 8 — 호출자는 A2A 로 받은 태스크의 호출자, Control 공간이면 null, 보류 기록의 `claimed_caller`).
   agentd 가 원격 MCP 호출 메시지마다 싣는 헤더 `X-Aaestro-Task` 의 값은 UTF-8 JSON 배열 `[caller, task_id]` 의 패딩
   없는 base64url 이다 (`core.tools.encode_task_claim` — 태스크 id 는 출력 가능한 유니코드라 그대로는 헤더가 되지 않는다).
   프록시 종단 경로에서만 싣는다 — 프록시 없는 배포의 직접 접속은 싣지 않는다. 프록시는 그 요청의 모든 보류 (`mcp_tool` ·
   upstream 호스트 `egress`) 에 넘기고, 상한 (`MAX_TASK_CLAIM_CHARS`, 2048자 — 디코딩 전) · 엄격한 base64url · UTF-8 · JSON ·
   길이 2 배열 · 식별자 규칙 (`core.identifiers`) 중 하나라도 어기면 거절하지 않고 없는 것으로 본다 (값은 로그에 싣지 않는다). upstream 허용 목록
   (`_FORWARDED`) 밖이라 MCP 서버로 나가지 않는다. CONNECT 터널 · 헤더 없음 · 다른 태스크 (같은 id 의 다른 호출자 포함) · 기간 경과 · `remember` 없는
   승인은 다시 묻는다. **한계**: 호출자 · 태스크 id 는 컨테이너의 주장이라 강제가 아니라 편의다 (01 Access Control) — 위조로
   얻는 것은 같은 에이전트의 같은 대상 재호출뿐이고 기간으로 묶인다
- **영구 승인** (#1075): `remember: "always"` (승인만) 는 그 보류의 (에이전트, 종류, 대상) 에 걸리고 보류보다 늦지 않게 지정된 ask 규칙만 `lift` 로 해제한다 (보류 뒤에 지정된 ask 는 남는다)
   (로그 `access ask lifted by approval` — `decided_by` · `pending_id` · `grant_id`). 새 권한이 아니다 (회수 · 기본 거부 그대로). 다시 묻게 하려면
   다시 ask 지정, `mcp_tool` · `egress` 로 나뉜 보류는 각자 결정, 해제 실패 시 승인은 남고 오류가 돌아간다 (맞는 ask 가 여럿일 수 있어 규칙을 조회해 보류보다 늦지 않은 남은 ask 를 모두 `DELETE` 로 해제)
- 기록만 하는 모드는 `ask` 를 보류하지 않고 기존처럼 기록만 한다 (#1071). 같은 서버의 `allow` 도구는 보류하지 않는다
- **batch** 는 하나라도 거부면 아무것도 보내지 않고, `ask` 여럿은 모두 승인돼야 보낸다 — 하나가 거부되면 나머지
   대기를 끊는다 (남은 보류 기록은 마감으로 만료된다 — 강제 지점이 닫는 API 는 없고 운영자 목록에는 마감까지 남는다).
   대기 중 에이전트가 끊으면 대기를 끝낸다 — CONNECT 는 응답 없이 닫고, 200 전에 클라이언트가 보낸 바이트는 보존해 터널을 열면 목적지에 먼저 보낸다 (16 KiB `MAX_HEADER_BYTES` 를 넘으면 대기를 끝내고 닫는다)
- 로그 `access ask held` · `access ask settled` (`pending_id`, `status`, `decided`, `duration_ms` + access 필수
   필드 — 인자 · 요약 · reason 은 싣지 않는다). 결말 수는 레지스트리의 `aaestro_access_asks_total` 이 센다 —
   보류 중 레지스트리 불가는 레지스트리가 모르는 결말이라 프록시 로그의 `decided=false` 에만 남는다
- **한계**: 보류가 길어지므로 에이전트 쪽 상한이 따라와야 한다 — runtime 이 프록시를 쓰는 배포의 agentd 에
   배선 키 `AAESTRO_ACCESS_ASK_TIMEOUT_S` (설정 `access.ask_timeout_s`, 기본 300) 를 넣고, agentd 는 프록시를
   거치는 원격 (stdio 아닌) MCP 서버의 도구 상한을 `max(기본 도구 timeout 60초, ask 상한 + 30초)` 로 둔다
   (02 Loop Rules 2). 이 상한은 컨테이너 기동 때 env 로 정해진다 — `access.ask_timeout_s` 를 늘려도 떠 있거나 재부착된
   에이전트는 옛 값의 상한 (`max(60, 옛 값 + 30)`) 을 계속 쓰므로 승인된 호출이 `TO_002` 로 끝날 수 있다 — 영향받는 에이전트를
   재배포한다 (줄이는 것은 이 실패를 만들지 않는다). 이 키를 읽지 않는 옛 agentd 이미지는 다시 구워 재배포한다. 태스크 마감 `TO_001` (`config.timeout_s`, 기본 300초) 은 늘리지 않으므로 마감이 보류보다
   짧으면 태스크가 `TO_001` 로 끝난다. CONNECT 로 가는 그 밖의 도구 (스킬 코드의 외부 HTTPS) 는 skill tool
   timeout 이나 HTTP 클라이언트의 connect timeout (httpx 기본 5초) 이 보류보다 먼저 끊을 수 있다 — 늘리지 않는다.
   MCP 서버 호스트 자체가 `ask` 면 그 서버로 가는 모든 요청 (initialize · tools/list 포함) 이 각각 보류된다
   — 지원하지 않는 구성이다. 기동 상한이 모두 보류 상한 (`access.ask_timeout_s`, 기본 300초) 보다 짧아서
   (배포 Ready 대기 `orchestrator.deployment_ready_timeout_s` 60초 · health 기동 유예 `runtime.health_check.startup_grace_s`
   45초 · 이미지 healthcheck start-period · MCP 기동 상한 15초) 기동이 `MCP_001` · 배포 롤백 · 재시작 루프 중 하나로
   끝날 수 있다. 원격 MCP 서버에는 `ask` 를 호스트 (`egress`) 가 아니라 도구 (`mcp_tool`) 단위로 건다

0. **중계 목록**: provider 창구의 `GET /v1/providers` (무인증) 는 upstream (키) 이 있는 provider 이름만
   정렬해 `providers` 로 답하고, 결정 provider 의 실제 upstream 은 별도 키 `decision_providers` 로 더한다
   (하위 호환 — #713; 이 키가 없는 옛 프록시는 결정 provider 를 중계하지 않는 것으로 보고 거절하되 문구가 옛 프록시를 가리킨다) — 배포가 기동 전에 한 번 묻고 둘 다 대조한다 (01 Contract Validation 9 · 10, #644).
   catch-all 보다 먼저 붙는다
1. **TLS 가로채기는 하지 않는다**: 종단하지 않는 HTTPS 는 CONNECT 목적지까지만 본다.
   에이전트에 프록시 CA 를 심지 않는다
2. **자격증명은 프록시가 주입한다**: 종단하는 서비스의 키는 에이전트 env 에 없다
   ([02-agent-implementation.md](02-agent-implementation.md) Secrets Injection).
   모델 · 결정 provider 는 키를 여럿 쥘 수 있다 (자격 풀, #360): 차례로 돌려 쓰고, 429 를 받은 키는
   `Retry-After` 동안 쉬며 같은 요청을 쉬지 않는 다른 키로 **한 번만** 다시 보낸다 (재시도는 그대로 agentd 의 몫 —
   05 Retry Layering). 모든 키가 쉬면 가장 먼저 풀리는 키로 요청을 한 번 보내고 그 응답 (429 포함) 을 그대로 돌려준다 — 재전송하지 않는다. 응답 가림은 풀의 모든 키에 적용된다.
   주입한 값은 응답으로도 돌아가지 않는다 (#390, `egress/redact.py`): 모델 API 와 원격 MCP 의 응답
   헤더는 허용 목록이고 (원격 MCP 는 `egress/mcp.py` `RETURNED_HEADERS` — `mcp` SDK 가 읽고 내는 헤더가
   근거, #636), 남는 헤더 값의 키 · 식별 가능한 조각은 가린다 (대소문자
   무시, `%XX` · base64 형태 포함, 자격의 UTF-8 · latin-1 바이트 둘 다 — 프록시는 latin-1 로 보낸다, #1281. base64 가림이 원문을 지키는 최소 길이 (`MIN_SECRET_BYTES`, 8 바이트) 보다
   짧은 키 · MCP 자격은 기동이 `CFG_001` 로 거절한다 — 두 형태 중 짧은 쪽으로 재고 위치만 싣는다, #903. latin-1 로 쓸 수 없는 글자 (한글 등) 가 든 자격도 같은 거절이다 — 헤더에 실을 수 없다. 제어 문자 (탭 포함, 범주 `Cc` 전부) 가 든 자격도 거절한다 — 자격에 있을 수 없는 글자라 오설정으로 본다 (개행 · CR · NUL 은 전송도 되지 않는다), #1285). 프록시 밖에서도 같다: 자격을 헤더에 싣는 모든 클라이언트는 `core.startup.refuse_unsendable_credential` 로 기동에서 거절하고 `bearer_headers` (SDK 는 헤더를 latin-1 로 다시 쓴다) 로 받아들인 자격을 latin-1 바이트로 보낸다 (#1308). 비-2xx 본문은 상한 안에서 읽어 (압축은 프록시가 상한까지만 푼다)
   가리고 (401 · 403 은 메시지를 고정 문구로, 에러 `type` · `code` 는 보존), JSON 이 아니거나 상한을
   넘거나 읽기 · 해제가 실패하면 상태 코드와 허용 헤더를 남긴 고정 본문이다. 원격 MCP 의 세션 id 에
   자격이 들면 가릴 수 없어 `502` 로 거절한다. 허용된 응답 헤더 값은 ASCII 가 아니어도 받은 바이트 그대로
   돌려주고, 가림은 latin-1 · UTF-8 두 해석으로 본다 — 두 결과가 다르면 값 전체를 가린다 (#1281). 2xx 는 스트리밍을 지키려 그대로 흘린다 — 성공
   본문에 요청을 되비추는 upstream 은 위협 모델 밖이다.
   모델 API 에 대한 프록시 **자신의** 거절 (403 `ACC_001` · 503 `ACC_002`) 은 응답 헤더
   `x-aaestro-egress-error-code` 를 싣고, agentd 의 모델 어댑터는 본문이 아니라 이 헤더로 그것을
   provider 실패와 가른다 (`agentd/providers/egress_refusal.py`, #398) — 본문 모양은 upstream 이 흉내 낼
   수 있지만 이 헤더는 응답 허용 목록 밖이라 upstream 에서 오지 않는다. 둘 다 모델 fallback 과 모델
   circuit breaker 를 움직이지 않는다 (다른 모델도 같은 프록시가 막는다). `ACC_002` 는 agentd 의 network
   재시도를 탄다. 결정 provider 경로도 같다 — 결정 어댑터가 같은 헤더로 `ACC_00x` 를 올리고 결정 circuit
   에 세지 않는다 (쓰임은 unavailable, #595)
   프록시 **자신의** HTTP 거절 본문 (provider 창구 · 원격 MCP · CONNECT) 은 전부 typed 봉투
   (`{"error": <AaestroError payload>}`) 이고 코드가 필수다 (`egress/connect.py` `refusal_body`, #1201) — 코드 없는
   404 는 라우트 부재뿐이다. JSON-RPC `-32001` 의 `error.data` 도 같은 payload 다 (`details` 는 비어 있고 message
   형식 `<code>: …` 은 그대로). 헤더가 실리는 자리는 위 둘 그대로이고, 본문은 upstream 이 흉내 낼 수 있으므로
   판별 근거로 쓰지 않는다
3. **stdio MCP 와 스킬 코드**: 그 외부 효과는 목적지 판정으로 통제된다. 로컬 효과만 있는
   동작은 실시간 통제 대상이 아니다
   **인코딩할 수 없는 호스트 이름** (#1249 — 63자를 넘는 레이블 · 빈 레이블 · IDNA 로 바꿀 수 없는 글자 · 역슬래시 — 해석기가 DNS 이스케이프 `\DDD` 를 풀어 다른 이름을 찾는다, #1301): CONNECT 목적지는 `400` `VAL_002` 로 레지스트리에 묻지 않고 거절하고,
   프록시 설정의 모델 · 결정 provider upstream 은 기동이 `CFG_001` 로 거절한다 (설정 이름만 싣는다). https upstream 은 httpx 가 되돌려 읽지 못하는 `xn--` 이름도 (요청마다 실패한다) 같고, 호스트 탓이 아니어도 요청을 만들 수 없는 URL 은 다른 문구의 `CFG_001` 이다 (예외: 앞에 공백이 든 https URL 은 기동하고 요청마다 `502` 다). 쿼리 · 조각이 든 upstream 은 빈 것 (`https://h?`, `https://h#`) 도 `CFG_001` 이다 — 뒤에 붙인 API 경로를 삼킨다 (#1301). 설정 `decision.providers` 의 `base_url` 도 로드에서 같은 것을 거절한다 (#1312). 원격 MCP 서버 주소는 선언에서 요청마다 읽으므로 그 요청이 `502` `NET_001` 이다.
   선언된 원격 MCP · provider 의 인코딩되는 비ASCII 이름 (`한글.example`) 은 받고, ASCII 이름 (`xn--…`) 을 `Host` (https 는 SNI 도) 에 싣는다 — 변환하는 것은 `urlsplit` 이 준 호스트 이름 하나이고 URL 전체를 다시 풀지 않는다.
   원격 MCP 서버 호스트의 판정 대상 (`access/baselines.py` `url_target`) 도 같은 ASCII 이름이다 (`core/manifest.py` `ascii_host`) — 적힌 표기로 판정하면 전각 `ｅvil.example` 이 `evil.example` 의 회수를 비껴간다. 바꾼 뒤 다른 호스트로 읽히는 이름 (전각 대괄호) 은 인코딩할 수 없는 이름이고, 레지스트리에 묻지도 해석하지도 않는다. 공백 · 제어 · 서식 문자 (범주 `C*`) 가 든 `url` 은 스키마가 거절한다 (#1303) — 파서가 탭 · 개행을 지워 적힌 호스트와 연결하는 호스트가 달라진다.
   사설 목적지 목록 (`AAESTRO_EGRESS_PRIVATE_DESTINATIONS`) 은 변환하지 않으므로 ASCII 이름으로, 주소는 표준형으로, 포트가 붙은 IPv6 는 `[주소]:포트` 로 적는다.
   **숫자 주소** (#1312): 해석기 (`getaddrinfo`) 가 주소로 읽는 호스트 — 숫자 하나 (`1572395042`), 16진 (`0x5db8d822`), 8진 (`0135.0270.0330.042`), 점 셋 미만 (`93.12113954`), 압축하지 않은 IPv6 — 의 판정 대상은 표준형 (`93.184.216.34`, `2001:db8::1`) 이다. 선언 · 운영자 규칙 · CONNECT 가 같은 함수 (`access/baselines.py` `egress_target`) 를 지나고, 주소인지는 해석기에 DNS 질의 없이 (`AI_NUMERICHOST`) 묻는다 — 이름으로 읽는 것 (`1.2.3.4.example`) 은 적힌 대로다. 예외로 끝 점이 붙은 숫자 주소 (`93.184.216.34.`, `1572395042.`) 는 거절한다 — 대상은 주소인데 해석기는 DNS 이름으로 묻는다 (규칙 `VAL_002`, CONNECT `400`, 원격 MCP 선언은 대상 없음). 평범한 이름의 끝 점 (`evil.example.`) 은 떼고 받는다. 같은 호스트에 닿는 표기도 한 이름이다: IPv4 매핑 주소 (`::ffff:a.b.c.d`) 는 안쪽 IPv4 이고, 링크 로컬이 아닌 주소의 zone (`2606:2800:220:1::1%0`) 은 뗀다. 링크 로컬의 zone 은 호스트를 가르므로 남기고, NAT64 주소는 합치지 않는다.
   **대상의 글자** (#1312): 포트가 붙은 IPv6 대상은 `[주소]:포트` 다 (443 은 대괄호 없는 주소) — 이어 붙이면 다른 IPv6 주소와 글자가 같다. 선언 · CONNECT 가 낸 대상을 규칙에 그대로 적으면 같은 대상이 된다 (웹 UI 의 회수 버튼이 표시된 대상을 그대로 보낸다). 호스트와 포트는 세 곳이 같은 검사 (`target_host` · `target_port`) 를 지난다: 콜론이 든 호스트는 IPv6 뿐이고 (`[v1.a:b]` · `evil.example:8443:443` 거절), URL 구분자 (`/?#@[]`) 를 받지 않으며, 포트는 ASCII 숫자만이다 (`4_43` · `+443` · 전각 숫자 거절). 그런 이름의 원격 MCP 선언은 아무 목적지도 열지 않는다. `runtime.egress` 의 63자를 넘는 레이블은 매니페스트 검증이 거절한다.
   **사설 주소 판정** (`egress/connect.py` `is_public`): IPv4 매핑 주소와 NAT64 주소 (`64:ff9b::/96`) 는 안쪽 IPv4 로 본다 — `64:ff9b::7f00:1` 은 `127.0.0.1` 이라 사설이다 (#1312).
   CONNECT 는 요청 줄을 latin-1 로 풀므로 UTF-8 로 온 비ASCII 이름은 거절되거나 다른 이름으로 판정된다 — ASCII 형태 (`xn--…`) 로 보낸다.
   CONNECT 의 판정 대상 · 로그 · 해석하는 이름은 변환한 ASCII 이름이다 (`evªil.example` → `evail.example`, #1312) — 적힌 표기나 변환한 이름이 target 규칙을 어기면 `400` 이다.
   예약 이름 (`.invalid`) 검사는 해석기가 찾는 ASCII 이름으로 한다 — `x.invªlid` 도 `403` `ACC_001` 이고, 이스케이프로 적은 `x.inv\097lid` 는 그 전에 인코딩할 수 없는 이름으로 `400` 이다 (#1301)
4. **프록시 자체의 격리**: 프록시는 비밀값을 모두 쥐므로 최소 권한으로 따로 격리한다.
   도구 코드를 실행하지 않고, 에이전트 네트워크 쪽에는 프록시 포트만 연다
5. **사이드카 주소는 배포 저장소의 이름 표에서 나온다** (#476 · #889): 같은 에이전트를 여러 배포가 띄워도 사이드카 · 네트워크가
   겹치지 않는다 (이름은 해시, 02 Lifecycle Rules 5). 프록시는 요청의 에이전트 신원을 레지스트리에 묻고
   (`POST /v1/access/identities`) 그 답의 `sidecars` (서버 → 호스트) 를 쓴다 — 키가 있는데 그 서버가 없으면 거절하고
   WARN 한다. `sidecars` 키가 없으면 (옛 레지스트리) 답의 `deployment_id` 로 #476 이름을 계산하고, 그 키도 없으면 그 이전 이름
   (`aaestro-{agent}--mcp-{server}`) 으로 가며 로그를 남기고, `deployment_id` 가 `null` 이면 거절한다. 프록시 없는 배포의 agentd 는
   runtime 이 넣는 env `AAESTRO_MCP_SIDECARS` (JSON) 로 주소를 얻고, 없으면 `AAESTRO_DEPLOYMENT_ID` 로 옛 계산을 하며, 깨진 JSON 은 `CFG_001` 이다. 원격 MCP 세션 id 는
   (에이전트, 서버, 배포) 에 묶어 봉인하므로 한 배포의 신원으로 연 세션은 다른 배포에서 거절된다. 업그레이드는
   control plane (레지스트리) 다음 이그레스 프록시 순이고, 프록시를 올리기 전에는 사이드카를 가진 배포를 새로 만들거나
   재배포하지 않는다 — 새로 띄운 사이드카는 해시 이름뿐이라 옛 프록시 · 옛 agentd 이미지 (프록시 없는 배포) 는
   #476 이름을 계산해 닿지 못한다 (커스텀 이미지는 새 base 로 다시 굽는다). 넘겨받은 옛 이름 사이드카는 옛 구성과도 맞다
6. **요청 본문에는 상한이 있다** (#1243): 모델 · 결정 provider 중계는 16 MiB, 원격 MCP 는 4 MiB
   (`core/body_caps.py` `EGRESS_PROVIDER_BODY_MAX_BYTES` · `EGRESS_MCP_BODY_MAX_BYTES`, 설정 키 없음).
   상한과 같은 크기는 통과한다. 자격 확인 (신원, provider 창구는 판정까지) 뒤에 본다 — 신원이 없는 요청은 본문과 무관하게
   같은 `401` 이다. 넘는 본문은 읽어 버린 뒤 `413` + `VAL_002` (`connection: close`,
   `x-aaestro-egress-error-code` 헤더 없음) 이다. 읽어 버리는 한도와 끊김은 공용 규칙 (02 API Rules 7,
   `body_limit.BodyCap`) 이다. 버리는 조각은 쌓지 않는다 (그때까지 받은 상한 안의 조각은 거절할 때까지
   메모리에 남는다). 받다가 끊긴 요청은 `400` `VAL_002` 다.
   CONNECT 터널은 본문을 해석하지 않으므로 대상이 아니다.
   **agentd 는 보내기 전에 거절한다**: 프록시를 거치는 배포 (`AAESTRO_MCP_PROXY_URL`) 에서 모델 요청 (anthropic ·
   openai-compat) 과 원격 MCP `tools/call` 의 직렬화한 본문이 같은 상한을 넘으면 `VAL_002` 다
   (`details.kind: too_large`, `size_bytes` · `limit`, 값 없음). 재시도 · 모델 fallback · circuit 을 움직이지 않는다 —
   모델 요청이면 태스크 실패, MCP 는 tool 실패로 모델에 돌아간다. 프록시 없는 배포와 stdio MCP,
   모델 호출이 직결인 구독 자격 에이전트의 anthropic 은 재지 않는다.
   MCP 는 JSON-RPC 메시지를 재므로 id 자릿수 · `_meta` 안의 값 (수백 바이트) 만큼 작을 수 있고 그 틈은 프록시의
   413 이 받는다. 결정 provider 요청은 state 상한 (`max_state_chars`) · 질문 수 상한이 묶으므로 agentd 가 재지
   않는다 (프록시의 413 은 어댑터가 영구 `DEC_003` 으로 올린다)

### 공유 프록시에서 사이드카로 옮기는 계기

v0.1 은 **전달 전용 공유 프록시** 하나로 시작한다. 격리 요구가 커지면 에이전트별 사이드카
프록시로 옮긴다 — 강제 지점의 계약(판정 조회·캐시·장애 시 동작)은 같다. 계기 예:

- 서로 신뢰하지 않는 테넌트의 에이전트가 한 호스트에 올라올 때
- 프록시 침해의 영향 범위(모든 에이전트의 자격증명)를 받아들일 수 없을 때
- 에이전트마다 이그레스 규칙이 크게 갈라져 공유 프록시 설정이 복잡해질 때

## Protocol Error Mapping

프로토콜 계층에서 발생하는 에러는 boundary 에서 `AaestroError` 로 변환한다.
상세 규칙은 [05-error-handling.md](05-error-handling.md).

| 상황 | Category | Code | Retryable |
|---|---|---|---|
| MCP 서버 기동 실패 | `mcp` | `MCP_001` | 아니오 (설정 문제) |
| MCP tool 미존재 | `mcp` | `MCP_002` | 아니오 |
| MCP tool 실행 실패 | `mcp` | `MCP_003` | tool 에 따라 |
| MCP transport 단절 | `mcp` | `MCP_004` | 예 (재연결 후) |
| A2A task 제출 실패 (시작 전임이 확인된 거절만) | `a2a` | `A2A_001` | 예 |
| A2A peer 도달 불가 (전송 전의 일시 장애 — 연결 · AgentCard 5xx · 408 · 429 · 스트림 열기 전 408 · 429 · 503, raw 소켓 오류 중 연결 수립 실패로 보는 errno — ECONNREFUSED · EHOSTUNREACH · ENETUNREACH · DNS 실패 (EHOSTUNREACH · ENETUNREACH 는 연결 뒤에도 드물게 날 수 있으나 감수한다). 영구 오류 4xx 는 `A2A_003` 비재시도 · cutoff 없음, 그 밖의 5xx 와 연결 뒤에도 나는 ECONNRESET · EPIPE · ETIMEDOUT · ENETDOWN 은 cutoff) | `a2a` | `A2A_002` | 예 |
| A2A task 거부/실패 (전송 뒤 끊김 — 종결 상태 없는 응답 · 스트림 도중 네트워크 · 호출 timeout · 프레임 해석 실패, 시작 여부를 알 수 없음, `details.cutoff` — 포함) | `a2a` | `A2A_003` | 아니오 |
| A2A allowlist 위반 | `a2a` | `A2A_004` | 아니오 |
| A2A 호출 깊이 초과 | `a2a` | `A2A_005` | 아니오 |
| A2A 본문 필수 필드 누락 (callee 측 거절) | `validation` | `VAL_001` | 아니오 |
| A2A 본문 · 식별자 형식 오류 (callee 측 거절) | `validation` | `VAL_002` | 아니오 |
| 보낼 본문을 인코딩할 수 없음 — A2A 위임 입력 · MCP tool 인자 · 결정 provider 요청 · 모델 요청 · 임베딩 요청 · Memory 클라이언트 요청 (caller 측 전송 전 거절 — 짝 없는 surrogate · JSON 이 아닌 값, `details.kind: not_encodable`, 값 없음, circuit breaker 에 세지 않음. MCP 는 tool 실패로 모델에 돌아가고 결정 쓰임은 unavailable 로 원래 경로) | `validation` | `VAL_002` | 아니오 |
| 보낼 본문이 받는 쪽의 상한을 넘음 — 모델 요청 · 원격 MCP `tools/call` (이그레스 프록시), Agent Control API · Memory Service · A2A 위임 · 응답 전달 요청 (caller 측 전송 전 거절, `details.kind: too_large`, 값 없음, 재시도하지 않고 A2A circuit breaker 에 세지 않음. MCP 는 tool 실패로 모델에 돌아감) | `validation` | `VAL_002` | 아니오 |
| 이그레스 목적지·원격 MCP 도구·모델 provider·결정 provider 판정 거부 | `forbidden` | `ACC_001` | 아니오 |
| 판정 불가 (레지스트리 도달 불가, 캐시 없음) | `network` | `ACC_002` | 예 |
| 강제 지점이 받은 판정 대상 (CONNECT 목적지 · 원격 MCP 도구 이름) 이 target 규칙 (1–512자, 공백 · 제어 · 서식 문자 (범주 C*) 없음) 을 어김, 또는 CONNECT 호스트 이름을 해석용으로 인코딩할 수 없음 (63자 넘는 레이블 · 빈 레이블 등, #1249) — 레지스트리에 묻지 않고 거절 | `validation` | `VAL_002` | 아니오 |
| 선언된 원격 MCP 서버의 호스트 이름을 해석하지 못함 — 인코딩할 수 없는 이름 포함 (이그레스 프록시 HTTP 502, #1249) | `network` | `NET_001` | 예 |

호출자 쪽 A2A 실패는 `raise ... from err` 의 예외다 (05 Error Handling Principles 2): 원인 사슬은 모델 본문에
실리므로 URL 이 든 SDK 클라이언트 예외를 두지 않고, 정리된 사유 (`PeerTaskError` — 예외 종류 · 원인 종류 ·
HTTP 상태) 만 남긴다 (#792).

## Version Pinning

1. **SDK Versions**: `a2a-sdk`, `mcp` 패키지는 lockfile 로 고정 — 프로토콜 SDK 의
   자동 업그레이드 금지 (breaking change 빈도 높음)
2. **Protocol Version Negotiation**
   - MCP: initialize 시 서버가 제시한 protocol version 기록 (로그 + 메트릭)
   - 지원 범위 밖 버전이면 `MCP_001` 로 실패 — silent degradation 금지
3. **Sidecar Images**: MCP 사이드카 이미지는 semver 태그 고정 — `latest` 금지

## Observability Requirements

프로토콜 계층의 모든 원격 호출은 다음을 남긴다:

```python
log.info(
    "mcp tool call completed",
    agent=self.name,
    mcp_server="filesystem",
    tool="read_file",
    duration_ms=elapsed_ms,
    task_id=task.task_id,
)
```

- **A2A**: caller, callee, a2a_task_id, duration_ms, status
- **A2A 수신**: 피호출자 서버는 받은 태스크가 끝날 때 INFO `a2a inbound task completed`
  (`a2a_callee`, `a2a_task_id`, `status`, `duration_ms`; `a2a_caller` 는 레지스트리가 확인한 호출자일 때만) 를 남긴다 —
  어느 레플리카가 받았는지 운영자가 센다 (#853)
- **MCP**: mcp_server, tool, duration_ms, status
- 메트릭: `aaestro_a2a_calls_total{caller,callee,status}`,
  `aaestro_mcp_tool_calls_total{agent,server,tool,status}`
- Trace: TraceContext 를 A2A 호출에 전파 — run 전체를 단일 trace 로 연결
