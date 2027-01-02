# Architecture and Design Principles

## Core Architecture

### System Overview
- **Purpose**: Modular multi-agent orchestration framework
- **Foundation**: LangGraph state graphs over Docker-isolated agents
- **Composition Model**: 목표(goal) 단위 그래프 = **동등한 에이전트들의 유기적 연결** —
  에이전트 간 우열/계층 없음, 모든 에이전트는 직접 요청 가능한 독립 실행 단위
- **Resource Model**: 에이전트 리소스는 **전역(global) / 소속 그룹(group) / 로컬(local)**
  3계층 스코프로 관리
- **Execution Model**: 달성형(**mission**) run 과 무한 반복형(**service**) run 모두 지원
- **Judgment Model**: 생성은 LLM 이, **타입이 정해진 판정**(예/아니오·등급·선택)은 결정 모델이
  맡는다 — 결정 모델은 LLM 경로 위의 가속기·필터이며 없어도 시스템은 같은 답에 이른다
  (Decision Models 절)
- **Design Philosophy**: Isolation, composability, explicit contracts — everything is a module

### Architectural Layers

```
┌──────────────────────────────────────────────┐
│  Control Plane Layer                         │
│  (API / CLI / Graph lifecycle management)    │
├──────────────────────────────────────────────┤
│  Orchestration Layer (LangGraph)             │
│  (StateGraph build, config-driven wiring,    │
│   checkpointing, run management)             │
├──────────────────────────────────────────────┤
│  Agent Runtime Layer (Docker)                │
│  (Container lifecycle, Agent Control API,    │
│   resource limits, health monitoring)        │
├──────────────────────────────────────────────┤
│  Protocol Layer — per-agent isolated         │
│  (A2A server/client, MCP client + servers)   │
├──────────────────────────────────────────────┤
│  Module Layer                                │
│  (Skillsets, Promptsets, Memorysets,         │
│   Decisionsets, Skillpacks, Graph modules,   │
│   Registry)                                  │
├──────────────────────────────────────────────┤
│  Storage & Observability Layer               │
│  (Checkpoints, Memory store + index,         │
│   Registry DB, Logs, Metrics)                │
└──────────────────────────────────────────────┘
```

### Layer Responsibilities

1. **Control Plane Layer**
   - Graph deployment / start / stop / status API
   - Agent registration and module registry management
   - Run submission and result retrieval
   - **Access registry** — agent identity, declared permissions, grants, expansion ceilings,
     change notification (Access Control 절)

2. **Orchestration Layer**
   - Build LangGraph `StateGraph` from graph topology config (YAML)
   - Route state between agent nodes; evaluate edge conditions
   - Persist state via checkpointer (resume, replay, time-travel)
   - Owns the **graph state**; agents never share state outside it

3. **Agent Runtime Layer**
   - One agent = one Docker container
   - Build, start, health-check, drain, stop containers
   - Expose each agent through a standard **Agent Control API**
   - Enforce resource limits and network policy
   - Attach agents to an internal network with no external route; run the **egress proxy**
     as the only path out

4. **Protocol Layer** (per-agent isolated)
   - Each agent owns its A2A server endpoint and its MCP client sessions
   - MCP servers run inside (or as sidecars of) the owning agent's container
   - No protocol resource is shared across agents

5. **Module Layer**
   - Skillsets (tool bundles), promptsets (prompt bundles), memorysets (memory
     policies), decisionsets (typed questions + bands), skillpacks (Agent Skills
     directories, carried unmodified), graph modules
   - Versioned, independently deployable, swappable at agent restart

6. **Storage & Observability Layer**
   - Graph checkpoints, run history, module registry
   - Memory Service: context memory spaces + hybrid search index
     ([09-memory-context.md](09-memory-context.md))
   - Structured logs, metrics, traces

## Design Principles

### 1. Isolation
- Each agent MUST run in its own Docker container
- Protocol resources (A2A endpoint, MCP servers) MUST belong to exactly one agent
- Agents MUST NOT share filesystem, process space, or in-memory state
- The only shared data paths are: graph state (via orchestrator), A2A messages,
  and declared scoped memory spaces (group/global)
- Resource access is bounded by scope — **local > group > global** 의 소속 기반 경계

### 2. Composability (Modular Wiring)
- Agent-to-agent connections are **declared in graph config**, never hardcoded
- Attaching / detaching an agent from a graph MUST be a config change only
- Any agent satisfying the agent contract can be placed at any compatible node
- 에이전트 간 관계는 전부 **대등한 peer 연결** — 우열/소속 선언이 존재하지 않는다

### 3. Explicit Contracts
- Every agent ships a **manifest** declaring model, modules, protocols, resources
- Every graph ships a **topology** declaring nodes, edges, and A2A connection allowlist
- Contracts are validated at deploy time, before any container starts

### 4. Extensibility
- New agents, skillsets, promptsets are added as modules — no core changes
- Protocol adapters (A2A, MCP) are pluggable behind stable interfaces
- Configuration-driven behavior over code-driven behavior

### 5. Reliability
- Agent failure MUST NOT corrupt graph state (checkpoint before/after node execution)
- Unhealthy agents are circuit-broken and restarted by the runtime
- All external calls have timeouts and typed errors

### 6. Decide Cheaply, Generate Deliberately
- 값 집합이 미리 정해진 판정은 **결정 모델**에, 산출물·설명·계획은 **LLM** 에 맡긴다
- 결정 모델의 답은 항상 **값 + 보정 확률**이고, 확률은 선언된 구간(act / uncertain / reject)으로
  읽는다 — 값만 보고 행동하지 않는다
- 결정 모델이 없거나 `uncertain` 이면 **원래 경로(LLM 또는 기본 동작)** 로 간다. 결정 모델은
  정확성이 아니라 비용·지연·노이즈를 줄이는 층이다

## Interaction Model — 동등한 에이전트, 세 가지 접근

그래프는 **goal(목표) 단위**로 구성된다. 목표를 달성하기 위해 여러 에이전트가 노드로
배치되고 유기적으로 연결되지만, **에이전트 간 우열/계층 관계는 존재하지 않는다** —
모든 에이전트는 동등한 peer 이며, 각각 직접 요청을 받을 수 있는 독립 실행 단위다.

```
        Graph = goal 단위 ("research-pipeline", "feed-monitor", ...)

   START ──▶ [ planner ] ──▶ [ researcher ] ──▶ [ writer ] ──▶ END / loop
                  ▲                │  ▲
                  └── A2A peer ────┘  │ (connections 선언 기반, 방향 자유)
                                      │
   Client ────────── direct request ──┘ (그래프와 무관하게 어느 에이전트든 직접 호출)
```

### Interaction Rules

1. **Orchestrated run**: 그래프가 edges/조건에 따라 에이전트를 호출 (mission / service).
   순서는 배선의 결과일 뿐 — 앞 노드가 뒤 노드의 상위가 아니다
2. **Direct request**: 클라이언트는 그래프 run 과 무관하게 **어느 에이전트에게든
   인터랙티브하게 직접 요청**할 수 있다 (단독 태스크 / 스트리밍 대화).
   Control Plane → Runtime → 해당 에이전트의 Control API 경로 사용
3. **Peer call**: 실행 중 에이전트는 allowlist 에 선언된 peer 에게 A2A 로 위임/질의한다.
   호출자와 피호출자는 대등하다 — 어느 방향이든 선언만 하면 허용되며,
   상호 선언 시 양방향 협업도 가능 (깊이 상한으로 폭주만 방지)
4. **오케스트레이터는 라우터일 뿐**: 라우팅과 state 관리를 담당하는 인프라이지
   에이전트 위에 군림하는 "슈퍼 에이전트"가 아니다 — 협업 구조는 전적으로
   배선(edges/connections)이 정의한다
5. **격리 유지**: 모든 에이전트는 독립 컨테이너 — 프로세스/파일시스템 공유 금지

배선 스펙은 [04-module-system.md](04-module-system.md), 직접 요청 계약은
[02-agent-implementation.md](02-agent-implementation.md) 참조.

## Execution Modes — Mission and Service

목표의 성격에 따라 그래프는 두 가지 모드로 실행된다. 모드는 그래프 config 에 선언한다.

| | **Mission (달성형)** | **Service (상주형)** |
|---|---|---|
| 목표 | 특정 기능/산출물 완성을 위한 오케스트레이션 | 무한히 반복해야 할 과업 |
| 종료 | END 도달 시 완료, 결과 반환 | 자연 종료 없음 — 운영자 stop / 명시적 stop 조건 |
| 토폴로지 | END 필수, cycle 은 `max_iterations` 필수 | 좌동 + idle 정책 필수 — 반복은 그래프가 아니라 runner 소유 |
| Checkpoint | node 단위 | node + iteration 단위 (재시작 시 이어서) |
| 예시 | 리서치 보고서 생성, 기능 구현 파이프라인 | 피드 감시, 큐 소비, 주기 리포팅 |

### Mode Rules

1. **Mission**: `START → ... → END`. 완료 시 최종 state 반환, run 종료
2. **Service**: iteration loop 로 영구 실행
   - **한 iteration = `START → ... → END` 한 바퀴**. 반복은 그래프 안의 순환이 아니라
     `ServiceRunner` 가 소유한다 — 그래프가 스스로 순환하면 한 번의 실행이 끝나지 않아
     iteration 경계 자체가 성립하지 않는다
   - Iteration 마다 checkpoint — 프로세스/호스트 재시작 시 마지막 iteration 에서 재개.
     기동 시 자동 재개는 없고 명시적 resume 이다. 죽은 run 의 판정은 **임대** 다 (#662): run 저장소는
     control plane · CLI · 여러 orchestrator 인스턴스가 함께 쓰므로 "이 프로세스가 모른다" 로는 죽은
     run 과 남이 구동 중인 run 을 가르지 못한다. 구동하는 소유자가 기록의 임대 (`RunLease`, 기본
     30초) 를 별도 태스크로 계속 미루고, 임대가 지난 `running` run 만 재개가 조건부 갱신
     (compare-and-set) 으로 가져가 같은 run id 로 잇는다. 저장소는 소유자가 아닌 쪽의 기록 갱신을
     받지 않는다. 한 회차가 두 번 돌지 않는 것은 **시간 여유** 로 보장한다 (checkpoint fencing 없음):
     갱신하지 못하는 소유자는 자기가 쓴 만료보다 `margin_s` (갱신 주기) 먼저 진행 중 회차를 취소하고
     멈추며, 다른 쪽은 만료가 지나야 가져간다 — 전제는 호스트 간 시계 차이 + run 저장소 호출 지연
     (동기 호출, sqlite 잠금 대기 최대 5초) + 이벤트 루프 정지가 margin 보다 작다는 것이다. 스스로
     멈춘 run 은 재개 전까지 `running` 으로 보인다. 임대 없는 옛 기록은 만료로 보므로 업그레이드
     중에는 옛 프로세스를 모두 멈춘 뒤 resume 한다. 새 제출 (mission · service) 이 이미 있는 기록
     (소유자 · 상태와 무관) 을 만나면 `GRAPH_006` 이다 — 넘겨받는 것은 재개 (service `claim` · mission `reopen`) 뿐이고, 끝난 run 의
     id 는 다시 쓰지 않는다 (#663). 확인과 기록은 run 저장소의 원자적 생성 (`RunStore.create`, 없을 때만 만든다) 한 연산이라 프로세스 사이 (control plane 둘, control plane 과 CLI) 의 같은 id 동시 제출도 하나만 이긴다 (#711).
     **mission run 도 같은 임대를 쓴다** (#723): 제출 · 재개한 프로세스가 소유자가 되어 구동하는 동안 임대를
     미루고, 끝나면 놓는다. 재개는 끝난 run 이거나 임대가 만료된 `running` · `draining` run 을 한 번의
     조건부 갱신 (`RunStore.reopen`) 으로 가져와 같은 run id 로 잇는다 — 동시 재개는 하나만 이기고, 임대가
     살아 있으면 (이 프로세스의 것이라도) `GRAPH_006` 이다. 소유자 없는 옛 mission 기록은 만료로 본다.
     재개 (두 모드) 는 run 기록의 시작 그래프 버전이 카탈로그의 현재 버전과 다르면 임대를 가져가기 전에
     `GRAPH_006` 으로 거절한다 (#975) — 버전을 기록하기 전의 기록은 대조하지 않고, 버전을 올리지 않고 고친
     그래프는 잡지 못한다
   - 노드 `approval` 이 멈춘 run 은 `waiting_human` 이다. 대기 중에는 임대와 슬롯을 쥐지 않고, 결정의
     조건부 갱신 (`RunStore.decide` — 같은 게이트의 결정은 하나만 이기고 이력 한 줄과 한 트랜잭션) 이 임대를
     가져와 checkpoint 에서 잇는다. 한 대기에 결정은 하나이고 게이트 id 는 대기마다 새것이다 — `park` 가
     이미 결정된 id 를 거절해 앞선 대기를 겨냥한 늦은 결정이 다음 대기를 결정하지 못한다. 재개 (`claim` · `reopen`) 는 대기 중인 run 을 가져가지 않는다 (`GRAPH_006`).
     > **구현 상태**: mission 그래프의 `approval: before` 와 결정 API 가 구현됐다 (#1001) — 노드가 실행되기 전
     > interrupt 로 멈추고 (`orchestrator/builder.py` `_gated`), 구동기 (`submit.py` `_drive`) 가 게이트를 기록하고
     > (`park`) 임대 · 슬롯을 놓으며, `POST /v1/runs/{run_id}/decisions` 가 approve · edit 면 같은 thread 를
     > `Command(resume=…)` 로 잇고 (게이트 노드부터 — 앞 노드는 다시 돌지 않고 #743 task_id 는 그대로) reject 면 run 을
     > `stopped` 로 끝낸다. 결정은 슬롯을 먼저 잡고 (없으면 `GRAPH_001`, 결정은 기록하지 않는다), edit 의
     > `state_patch` 는 fork 와 같은 검증을 기록 전에 지난다 (`VAL_002`). 대기 중인 run 을 drain 하면 게이트가
     > `drained` 로 닫히고 run 은 `stopped` 다. 결정 대기는 영속 checkpointer 가 있어야 하므로 `approval` 노드가 있는
     > 그래프는 `orchestrator.checkpointer: memory` 에서 `GRAPH_001` 로 거절된다 (배포 검증 · run 제출 · 재개 · fork).
     > `approval: after` 도 구현됐다 (#1002) — 에이전트 노드 뒤의 게이트 노드 (`builder.py` `_held_until_approved`) 가
     > 노드 출력을 예약 채널 `_approval_pending` 에 보류한 채 멈추고, approve · edit 면 병합해 노드의 out-edge 로 간다
     > (에이전트를 다시 부르지 않는다). 04 Node Approval.
     > service 그래프의 게이트도 구현됐다 (#1003) — 기다리는 iteration 은 실패 연속 · idle · iteration 메트릭을
     > 움직이지 않고, approve · edit 는 그 iteration 을 마친 뒤 다음 iteration 으로, reject 는 `stopped` 다 (04 Node Approval 7).
     > `on_reject: skip_iteration` 게이트의 반려 · 만료는 run 을 멈추지 않고 그 iteration 만 건너뛴다 (#998 — 04 Node Approval 8).
     > `approval_timeout_s` 의 만료도 구현됐다 (#1004) — control plane 의 주기 태스크가 마감이 지난 게이트를 `timeout`
     > (`decided_by: system:timeout`) 으로 닫고 run 은 `stopped` 다 (조건부 갱신이라 사람의 결정과 겹쳐도 하나만 이긴다,
     > 04 Node Approval 6). Web UI 의 승인 · 수정 · 반려도 구현됐다 (#1005 — Run 탭의 승인 게이트 패널)
   - 누적하는 리스트 state 는 그래프의 `state.compaction` 선언으로 **iteration 사이에서만**
     압축한다 — 끝난 iteration 의 state 를 압축한 것이 다음 iteration 의 입력이고, 끝난
     iteration 의 checkpoint 는 고치지 않는다
     ([04-module-system.md](04-module-system.md) State Compaction)
   - **Idle 정책 필수**: 처리할 작업이 없으면 exponential backoff —
     busy-loop 로 모델 호출을 낭비하는 것 금지
   - 중단은 drain 방식 — 진행 중 iteration 완료 후 정지
   - 연속 실패 임계(`max_failure_streak`) 초과 시 run 정지 + 알림 (crash loop 방지). 임대 만료로
     가져온 재개는 기록의 실패 연속을 잇고, halted 뒤의 명시적 재개는 0 부터 센다 (#1045)
3. **Recurring mission** (스케줄 반복): iteration 간 state 연속성이 **불필요**하면 service
   대신 control plane 스케줄러로 mission run 을 반복 실행한다.
   연속성 필요(누적 상태, 중복 방지 등) → **service** / 매회 독립 → **recurring mission**

## Resource Scoping — Global / Group / Local

에이전트를 위한 리소스(secrets, 메모리 space, artifact 저장, 리소스 quota)는
**전역(global) / 소속 그룹(group) / 로컬(local)** 3계층 스코프로 관리한다.

```
global  ─ 모든 에이전트                (groups/global.yaml — 예약 그룹)
group   ─ 소속 그룹 멤버               (groups/<name>.yaml)
local   ─ 개별 에이전트                (agents/<name>/manifest.yaml)
```

### Group Concept

1. **그룹 = 리소스 경계, 우열 아님**: 그룹은 에이전트의 소속 단위이자 리소스 관리
   경계일 뿐이다 — 그룹 간에도, 그룹 내에서도 에이전트 우열 관계를 만들지 않는다
   (peer 원칙 유지)
2. **소속**: 에이전트는 manifest `metadata.group` 으로 **최대 하나의 그룹**에 소속.
   미선언 시 global 에만 속한다. 모든 에이전트는 암묵적으로 예약 그룹 `global` 의 멤버
3. **그룹은 연결이 아니다**: 같은 그룹이라도 A2A 자동 허용 없음 — 연결은 여전히
   그래프 `connections` 선언만 ([03-protocol-integration.md](03-protocol-integration.md)).
   그래프는 서로 다른 그룹의 에이전트를 자유롭게 배선한다 (cross-group wiring 허용)
4. **해석 순서**: 동일 키/이름의 리소스는 **local > group > global** —
   가까운 스코프가 우선 (shadowing 허용). memory space 는 예외다: 부를 때 스코프를 적으므로 (`local::<별칭>`)
   같은 별칭이 서로 가리지 않는다 (09 Space References)

### Scoped Resources

| 리소스 | global | group | local |
|---|---|---|---|
| Secrets (env) | 전사 공용 키 | 그룹 공용 키 (멤버만) | 에이전트 전용 키 |
| Memory space | 전역 지식 (기본 ro) | 그룹 지식 베이스 (멤버 rw 기본) | 에이전트 장기 기억 |
| Artifact 저장 | 전역 공유 산출물 | 그룹 산출물 | 에이전트 산출물 |
| 전달된 원문 (전달 예산이 치환한 값 · A2A 응답 원문, 04 Delivery Budget) | — | — | 받는 에이전트 전용 ro — (배포, 에이전트) 단위, 쓰는 쪽은 오케스트레이터 |
| Resource quota | 호스트 총량 | 그룹 합계 상한 | manifest limit |

상세 규칙: secrets 는 [02-agent-implementation.md](02-agent-implementation.md),
memory 는 [09-memory-context.md](09-memory-context.md). Artifact 저장은 runtime 이 스코프별 볼륨
(local · 소속 group rw, global ro) 과 group · global 의 `spec.artifacts.quota` 를 컨테이너에 넣는다
(02 Volumes).

### Group Specification

```yaml
# groups/research.yaml
apiVersion: aaestro/v1
kind: Group
metadata:
  name: research
  description: 리서치 도메인 에이전트 그룹

spec:
  quotas:                        # 소속 에이전트 리소스 합계 상한 (배포/기동 시 검증)
    cpu: "8.0"
    memory: 16Gi
    max_agents: 10

  secrets:                       # 그룹 스코프 secret 키 — 멤버 에이전트만 주입 가능
    - SEARCH_API_KEY

  memory:                        # 그룹 스코프 memory space — 09 참조
    spaces:
      - ref: memorysets/domain-knowledge@0.2.0
        as: knowledge
        mode: rw                 # 멤버 기본 권한 (rw | ro)

  artifacts:
    quota: 50Gi

  access:                        # 실행 중 권한 확장의 상한 — Access Control 절
    ceiling:                     # 권한 에이전트가 이 그룹 멤버에게 줄 수 있는 최대 범위
      max_ttl_s: 3600            # 부여 만료 상한 — 만료 없는 부여 금지
      memory:
        - {space: "group:research:knowledge", mode: ro}   # Memory Service space id
      egress:
        - api.search.example.com
      mcp_tool: []
      a2a: []
```

### Group Rules

1. 예약 그룹 `global` (`groups/global.yaml`) 은 전역 스코프 리소스 선언 전용 —
   에이전트가 `metadata.group: global` 로 직접 소속을 선언하는 것은 금지 (검증 차단)
2. 그룹 이동 = manifest 변경 (version bump + 재배포) — 레지스트리 판정이 새 소속을 따르므로
   이전 그룹 리소스 접근은 즉시 상실, local 리소스는 유지
3. **확장 상한 없는 그룹은 확장이 없다**: `spec.access.ceiling` 을 선언하지 않은 그룹의 멤버에게
   권한 에이전트는 아무것도 줄 수 없다. 상한 변경은 그룹 선언 변경이다 (권한 에이전트 자신은
   바꾸지 못한다)
4. Quota 는 배포 검증 + 기동 시 재검증 — 그룹 합계 초과 시 기동 거부 (`RT_006`)
5. 그룹 정의 삭제는 소속 에이전트가 0이 될 때만 허용
6. 채널 (게이트웨이) 은 그룹에 속하지 않는다 — 선언에 그룹 필드도 그룹 도달성 규칙도 없다 (채널은 운영자 자산)

## Access Control — 판정은 컨테이너 밖에서, 요청마다

에이전트 컨테이너 안에는 모든 권한을 줄 수 있다 (컨테이너 안 Claude Code 등). 그래서
**통제받는 주체의 컨테이너 안에서 하는 검사는 강제 수단이 아니다** — 자기 도구 목록, 호출자
쪽 allowlist, 자기 env 는 편의이자 기본값일 뿐이다. 실시간으로 부여·회수할 수 있는 권한은
반드시 **통제받는 주체의 컨테이너 밖에서**, 요청마다 판정한다.

강제 지점이 누구의 밖이어야 하는지는 **누구를 통제하느냐**로 정한다:

| 통제받는 주체 | 강제 지점 | 주체의 밖인가 |
|---|---|---|
| 에이전트의 메모리 접근 | Memory Service | 예 |
| 에이전트의 외부 호출 | Egress Proxy | 예 |
| **호출자** 에이전트의 A2A 호출 | **피호출자** 의 A2A 서버 | 예 — 호출자 컨테이너 밖 |

A2A 에서 피호출자는 통제받는 쪽이 아니라 **보호받는 쪽**이다. 피호출자가 자기 검사를
건너뛰는 것은 피호출자가 침해된 경우와 같고, 침해된 에이전트는 어차피 자기 권한 안의 일은
무엇이든 할 수 있다 — 권한 모델이 막을 수 있는 대상이 아니다. 호출자는 피호출자의 A2A 포트에
직접 닿더라도 피호출자의 판정을 우회할 수 없다.

```
            ┌────────────────────── Control Plane ──────────────────────┐
            │  권한 레지스트리 (판정 지점)                                 │
            │  에이전트 신원 · 선언 권한 · 부여 기록 · 확장 상한 · 변경 알림   │
            └──────▲────────────────────▲────────────────────▲──────────┘
                   │ 판정 조회 + 캐시      │                    │
        ┌──────────┴───────┐  ┌─────────┴────────┐  ┌────────┴─────────┐
        │  Memory Service  │  │  Egress Proxy    │  │  A2A 피호출자 검증 │   ← 강제 지점
        └──────────▲───────┘  └─────────▲────────┘  └────────▲─────────┘
                   │                    │                    │
        ┌──────────┴────────────────────┴────────────────────┴─────────┐
        │  에이전트 컨테이너 — 외부 경로 없는 내부 네트워크에만 연결       │
        └──────────────────────────────────────────────────────────────┘
```

### 권한 모델

| 자원 종류 | 대상 | 모드 | 강제 지점 |
|---|---|---|---|
| `memory` | space (참조가 해석된 space id. run scope 는 `run:<run_id>:<alias>` — run 기록으로 판정, fork 가 이어받은 원본 run space 는 상속 표로 `ro` 만, 09 Access Enforcement) | `ro` / `rw` | Memory Service |
| `egress` | 목적지 `host[:port]` — URL 로 선언된 목적지 (외부 MCP) 는 실제로 해석 · 연결하는 ASCII 이름이다 (`https://ｅvil.example` → `evil.example`, `한글.example` → `xn--bj0bj06e.example`, #1249). 회수 · 부여 · 물어보기의 대상도 기록할 때 같은 이름이 되고 `:443` 과 빈 포트 (`host:`) 를 뗀다 (#1301). 해석기가 주소로 읽는 호스트는 선언 · 규칙 · CONNECT 모두 표준형이다 (`1572395042` · `0x5db8d822` → `93.184.216.34`, `2001:db8:0:0::1` → `2001:db8::1`, `::ffff:93.184.216.34` → `93.184.216.34`). 포트가 붙은 IPv6 대상은 `[주소]:포트` 다 (443 은 대괄호 없는 주소). 표시된 대상을 그대로 규칙에 적으면 같은 대상이다. `host[:port]` 로 읽히지 않는 회수 · 부여 · 물어보기 대상 (`evil.example::`, `evil.example:https`) 은 기록하지 않고 `VAL_002` 로 거절한다 (#1312) | — | Egress Proxy |
| `mcp_tool` | `server/tool` (원격 MCP 만) | — | Egress Proxy (base URL 종단) |
| `model` | 모델 provider 이름 (`anthropic`, `openai-compat`) — 선언은 manifest `spec.model` (primary · fallback) 뿐, `runtime.egress` 와 확장 상한은 열지 못한다 (#399) | — | Egress Proxy (base URL 종단, 운영자 키 주입) |
| `decision` | 결정 provider 이름 (설정 `decision.providers` 의 키 — `jev`) — 선언은 manifest `spec.decision.provider` 뿐, `runtime.egress` 와 확장 상한은 열지 못한다. 모델 provider 와 이름 공간이 겹칠 수 있어 `model` 과도 갈린다 (#740) | — | Egress Proxy (base URL 종단, 운영자 키 주입) |
| `a2a` | 피호출자 에이전트 | — | 피호출자 A2A 서버 |

1. **선언이 기본 권한이다**: 매니페스트·그룹·그래프(`connections`)가 선언한 권한이 배포 시점의
   기본값이다. 선언되지 않은 자원 사용 금지(02 No Hidden Dependencies)는 그대로 유지된다
2. **좁히기는 운영자가 언제든**: 회수, `rw`→`ro` 강등은 선언된 권한에도 적용된다.
   재배포 없이 다음 요청부터 반영된다. 운영자는 허용된 대상을 **물어보기** (`ask`) 로도 좁힐 수 있다
   (`POST /v1/access/asks`, #1071) — 회수와 같은 경로 · 자격 · 기록 · 해제이고, 대상 종류는 `mcp_tool` ·
   `egress` 뿐이다 (그 밖은 `VAL_002`). 판정은 셋 (`allow` · `deny` · `ask`) 이고 순서는 회수 > 물어보기 >
   허용이다 — 선언 · 부여가 없는 대상은 물어보기가 있어도 `deny` 다. 강제 모드의 이그레스 프록시는 `ask`
   호출을 **보류** 하고 운영자 결정을 기다린다 (#1073 — 승인이면 보내고, 반려 · 만료 · 결정을 못 얻으면 `ACC_001`,
   03 Egress). 기록만 하는 모드에서는 보류 없이 거부와 같이 기록만 한다.
   강제 지점의 캐시도 `ask` 를 거부와 같이 쥔다
3. **넓히기는 권한 에이전트만**: 실행 중 확장은 작업 에이전트 밖의 전용 **권한 에이전트**가
   맡는다. 작업 에이전트는 A2A 로 요청만 하고, 부여 API 를 직접 부를 수 없다.
   사용자 에이전트 대상 넓히기는 운영자 승인을 거친다 — 그 전에는 대기 기록이다 (#1183)
4. **확장 상한은 결정적이다**: 권한 에이전트가 줄 수 있는 범위는 운영자가 선언한 **확장 상한**
   (group.yaml / groups/global.yaml 의 `spec.access.ceiling`) 안으로 **레지스트리가** 제한한다.
   요청 내용은 untrusted input 이므로 한계를 에이전트의 판단에 맡기지 않는다
5. **부여에는 만료와 출처가 있다**: 모든 부여는 만료 시각, 요청자, 사유, 결정 주체
   (`operator` / 권한 에이전트 이름)를 남긴다. 권한 에이전트는 자기 자신에게 부여하거나
   자기 상한을 바꾸지 못한다
6. **에이전트 신원은 control plane 이 발급한다**: 강제 지점은 요청의 에이전트 신원으로
   판정한다. 신원은 control plane·Memory Service 재시작을 넘어 유지된다.
   A2A 호출 표는 호출자와 피호출자의 배포가 같을 때만 통한다 — 배포 간 직접 호출은 거절하고
   권한 에이전트만 예외다 (#933).
   신원의 배포가 고르는 선언은 그래프 쪽 (A2A `connections`, run space) 뿐이고, egress · model ·
   decision · mcp_tool · 영구 memory 선언은 선언 키당 하나인 매니페스트 (· 그룹 선언) 에서 나온다 (#757).
   에이전트 · 그래프 선언의 키는 서버가 발급하는 ULID 이고 `metadata.name` 자리에 놓인다 (#1133) —
   표시 이름은 `metadata.display_name` 이다.
   한 키의 매니페스트는 카탈로그에 하나이고 배포 중에는 수정하지 못한다 (`in_use`) — 같은 에이전트를
   여러 배포가 띄워도 그 선언은 같다. 배포가 이름을 쥐는 것은 아니다: 컨테이너 · 사이드카 · 포트 · 토큰은
   배포마다 따로다 (#476)
7. **run 은 신원이 아니라 선택자다**: run space 를 고르는 run id 는 agentd 가 태스크의 `run_id` 를
   요청마다 싣는다 (`X-Aaestro-Run`, #609 · #610). A2A 위임 태스크의 run id 는 호출자가 보낸 값이라
   인증된 것이 아니다. 그래서 레지스트리 모드의 피호출자는 A2A 수신 입구에서 **호출자 참여를 확인한
   run 만** 기억 접근에 싣는다 (#765): 표와 run id 로 레지스트리에 묻고 (`POST /v1/access/a2a/runs`, 자격은
   피호출자 자신의 신원 — 표의 주인이 그 run 의 노드인가), 참이면 `TaskRequest.caller_in_run` 이 켜지고
   `memory_run_id` 가 run 을 낸다. 아니거나 (모르는 run · 다른 그래프의 신원 · 남의 표) 판정할 수 없으면
   거절하지 않고 run 없이 진행한다 (INFO). `direct-` run 은 묻지 않는다. 토큰 모드는 묻지 않으므로 늘 run
   없이 간다. skill ·
   커스텀 실행기의 `TaskMemory`, 모델 도구 `memory_search`, auto-recall 이 모두 이 값을 쓴다 — 노드인
   다른 run 의 id 를 대는 위임 (#468) 은 호출자 참여 확인으로 닫힌다 (09 Access Enforcement 7).
   판정 캐시는 (호출자, run, 표) 를 키로 판정과 같이 버려지고, 답에 실린 표의 만료 (`valid_until`) 를 넘겨
   쓰지 않는다 (변경 알림이 건강해도). 확인되지 않은 run 은 이후 위임에도 닫힌다 — 위임하는 쪽이 부정 표식
   `run_unconfirmed` 를 싣고, 피호출자는 그것이 있으면 묻지 않고 run 을 싣지 않는다 (A→B→C 에서 A 가 노드가
   아니면 B · C 가 노드여도 C 에 run 이 실리지 않는다). 표식은 좁히기만 하므로 본문에서 읽는다. 위임 id 에는
   호출자와 기억 범위가 들어간다 — 범위가 다른 두 위임이 피호출자의 완료 캐시를 같이 쓰지 않게.
   알려진 한계: 체인의 모든 에이전트 이미지가 이 버전 이상일 때만 닫힌다 (가운데의 옛 agentd 는 표식을
   싣지 않는다) — 배포 검증은 강제하지 않는다. 업그레이드는 control plane (레지스트리) 먼저다
   fork 의 `inherit_run_memory` (#365) 는 이 선택자에 원본 run 의 space 를 더하지 않는다 — run 저장소의 상속 표가
   fork run 의 노드에게 원본 space id 를 **읽기 전용** 으로 열 뿐이고, 판정은 그 표의 행만 읽는다 (09 Access
   Enforcement 9). 부르는 참조도 그 space id 다 (`run:<원본 run id>:<별칭>`). 원본 space 를 보는 창이지 사본이 아니다

**웹 UI 로그인 세션의 역할** (#1101 · #1104): 계정 파일 (`orchestrator.login_users_file`) 의 계정은 `operator` 세션 —
control plane 토큰과 같은 권한이다. 계정 저장소 (`orchestrator.account_store`, 초대 코드 가입) 의 계정은 `user` 세션이고
`GET /v1/login` · `POST /v1/logout` 과 카탈로그 읽기 · authoring 라우트 (`user_api`, #1108) 말고는 어떤 운영자 라우트에도 닿지 않는다 — 그 밖은 자격 없는 요청과 같은 401 이다. 강제 지점은
control plane 의 인증 경계 (라우팅 전 · 라우트 검사) 다 — 라우트 검사는 control token 과 무관하게 user 세션을 거절한다
(토큰 없는 구성에는 라우팅 전 검사가 없다). 운영자는 계정을 비활성화할 수 있고 (#1105) user 세션은 요청마다 저장소의 계정 상태 (세션 세대) 로 확인한다 —
비활성화하면 어느 프로세스의 세션이든 즉시 거절되고 다시 활성화해도 옛 세션은 살아나지 않으며, 저장소를 읽지 못하면 거절한다.
저장소를 읽지 못한 로그인은 틀린 비밀번호와 같은 401 이고, 비밀번호가 틀린 시도는 이름과 무관하게 같은 순서의 같은 작업을 한다 — 계정 저장소가 있으면 해시 · 읽기 · 해시, 없으면 해시 한 번 (#1247)

**사용자 선언의 경계** (#1108): 일반 사용자는 자기 에이전트 · 그래프만 만들고 고치며, 목록에는 자기 키 · 멤버 그룹 · 게시된 모듈만 보인다.
남의 키 · 운영자의 키 · 비멤버 그룹은 없는 키와 같은 `NF_001` 이다. 그래프 노드 `agent` · 서브그래프 · compactor 는 자기 키만 가리킬 수 있고
`metadata.group` 은 멤버 그룹만, `runtime.image` 는 미선언 · agent base · 자기 빌드 태그만 받는다 (`VAL_002`). 소유자 행이 없는 키는 운영자 것이다.
사용자 에이전트는 global 스코프를 얻지 못한다 — secrets 는 local · 소속 group 만 해석하고 (02 Secrets Injection), global memory space 는 레지스트리가
선언 (`writers`) · 부여와 무관하게 거부한다 (09 Access Enforcement). 외부 접속 (`runtime.egress` 호스트 · url 이 있는 외부 MCP · sidecar 이미지) 은
운영자가 (에이전트, 대상 집합 지문) 으로 승인해야 배포된다 — 미승인 배포는 검증이 `ACC_001` (`kind: external_access_pending`) 로 거절하고, 저장 · 초안 검증은 막지 않는다.
승인은 계정 저장소의 `external_approvals` 에 있고 운영자 소유 에이전트는 대상이 아니다.
대상을 보이는 응답 · 화면은 적힌 표기에 실제 판정 · 연결 이름이 다를 때만 `connects_to` 를 더한다 (바꿀 수 없는 호스트는 `null`, #1303) — 지문에는 넣지 않는다.
합계 검사 (A2A 포트 · 그룹 · 호스트 quota) 는 사용자 검증도 저장된 전체를 세고, finding 에는 숨긴 이름을 싣지 않는다.

**사용자 배포** (#1109): 사용자는 자기 그래프만 배포 · 해체하고 자기 배포만 본다 — 배포는 그래프 주인이 아니라 배포한 주체 (`deployer`) 의 것이고 남의 배포는 없는 것과 같은 `NF_001` 이다.
운영자가 사용자 그래프를 배포하면 그 배포는 운영자 것이고 그래프는 `in_use` 로 잠긴다. 사용자 deployer 에게는 상한 (배포 수 · cpu · memory, 선언 수는 소유자) 과
운영자 키 자격 (기본 꺼짐 — 구독 직결이 아닌 모델 · `spec.decision` 은 `ACC_001`) 이 있고 운영자는 보지 않는다.

### 판정 캐시와 장애 시 동작

1. **캐시 + 변경 알림**: 강제 지점은 판정을 짧게 캐시하고, 레지스트리의 변경 알림을 받으면
   즉시 버린다. 알림이 끊겼지만 레지스트리에 닿는 동안에는 짧은 주기(기본 2초)로 재확인한다.
   선언 변경 알림은 매니페스트·그룹·**그래프** 파일을 본다 — 그래프의 `connections` 회수도 같은 즉시성이다
2. **레지스트리에 닿지 않으면**: 캐시에 없는 판정은 **거부**한다. 이미 허용되어 캐시된 판정은 (허용 캐시의 상한 안에서 — 거부는 따로 쥐어 허용을 밀어내지 못한다)
   만료나 무효화를 강제하지 않고 그대로 쓴다 — 그것을 제어하는 비용이 이득보다 크다.
   결과적으로 레지스트리 장애 중에는 회수가 반영되지 않을 수 있고, 이는 감수한다
3. **지연 예산**: 캐시 적중 판정은 Control API 오버헤드 목표(50ms 미만) 안에 들어와야 한다

### 실시간 통제가 닿지 않는 것

- 로컬 효과만 있는 도구 (컨테이너 안 파일시스템 조작, stdio MCP 의 로컬 동작)
- 이미 받은 것 (읽어 둔 기억, 열린 파일 핸들, 받은 응답)
- env 로 주입된 비밀값 — 회수하려면 재배포한다. 프록시가 종단하는 서비스의 자격증명은
  env 가 아니라 프록시에서 주입한다 (02 Secrets Injection)

## Decision Models — 판정은 결정 모델로, 생성은 LLM 으로

LLM 은 생성·도구 호출·다단계 계획에 쓴다. 그러나 시스템 곳곳에는 답이 **미리 정한 값 중 하나**인
판정이 있다 — 이 기억이 지금 태스크와 관련 있는가, 이 도구 결과에 지시문이 섞였는가, 초안이
기준을 넘는가. 이런 판정에 생성 모델을 돌리면 느리고 비싸며, 무엇보다 확률이 보정되지 않는다.

**결정 모델**(decision model)은 텍스트 state 와 타입이 정해진 질문을 받아, 선언된 값 중 하나를
**보정된 확률**과 함께 돌려준다. 생성·도구 호출·대화·정확한 계산은 하지 못한다. 첫 provider 는
TypeSafe 의 Jev 이지만, 시스템은 Jev 가 아니라 **`DecisionModel` 계약**에 의존한다 — provider 는
어댑터 하나로 바뀐다.

```
            ┌─────────────────── 에이전트 컨테이너 (agentd) ────────────────────┐
            │   LLM 경로  ──▶ promptset ▶ model ▶ tools ▶ output                │
            │      ▲                                                            │
            │      │ uncertain / unavailable → 원래 경로로                      │
            │      │                                                            │
            │   결정 모델 ──▶ 회상 필터 · 입력 판별 · 결정 노드 · 도구 게이트   │
            │      │  (DecisionModel 계약 — decisionset 의 질문·구간)           │
            └──────┼────────────────────────────────────────────────────────────┘
                   ▼
            Egress Proxy ──▶ decision provider API (Jev …) — 자격증명은 프록시가 주입
```

### 계약

| 질문 종류 | 답 | 확률 |
|---|---|---|
| `predicate` | 명제가 참인가 (`true` / `false`) | 참일 확률 하나 |
| `rating` | 서열 등급 하나 (최대 10단계) | 등급별 분포 + 기대 등급 |
| `choice` | 보기 하나 | 보기별 분포 |

결과는 `Decision(value, probability, distribution, band)` 이고, `band` 는 decisionset 이 선언한
구간으로 확률을 읽은 것이다:

| band | 뜻 | 기본 동작 |
|---|---|---|
| `act` | 확률이 `act_at` 이상 — 결정대로 행동한다 | 필터 통과·게이트 허용·분기 확정 |
| `uncertain` | 그 사이 — 결정 모델이 답하지 못한 것 | **원래 경로** (LLM 판단 / 기본 동작) |
| `reject` | 확률이 `reject_at` 이하 — 반대가 있는 질문은 반대로 행동한다 | 필터 탈락·게이트 차단·분기 확정 |

`reject` 의 뜻은 질문 종류가 정한다: `predicate` 는 명제의 부정, `rating` 은 `act_level` 미만.
`choice` 에는 반대 보기가 없다 — 1위 보기의 확률이 `reject_at` 이하라는 것은 "어느 보기도
믿을 수 없다" 이므로 `uncertain` 과 같이 **원래 경로**로 간다.

### 원칙

1. **가속기이지 강제 수단이 아니다**: 결정은 에이전트 **컨테이너 안에서** 만든다. 01 Access
   Control 의 기준으로 컨테이너 안의 검사는 강제가 아니므로, 도구 게이트·입력 판별은 편의이자
   신호다. 권한은 여전히 레지스트리와 강제 지점이 쥔다
2. **없어도 같은 답에 이른다**: provider 가 없거나 닿지 않으면 `uncertain` 과 같이 취급해
   원래 경로로 간다. 결정 모델을 빼도 정확성은 같고 비용·지연·노이즈만 달라져야 한다 —
   그렇지 않은 쓰임은 결정 모델의 자리가 아니다
3. **결정은 기록된다**: 결정 노드의 답은 graph state 에, 회상 필터·메모리 정리의 답은 로그와
   메트릭에 남는다. **edge 조건 안에서 결정 모델을 부르지 않는다** — checkpoint 에서 재개할 때
   다시 판정하면 같은 run 이 다른 길로 간다
4. **질문은 모듈이다**: 질문 문구·보기·등급·구간은 `decisionsets/{name}@{version}` 으로 버전
   고정한다 ([04-module-system.md](04-module-system.md)). 문구 수정은 version bump 이고, 구간은
   라벨 데이터로 정한다 ([06-testing.md](06-testing.md))
5. **외부 호출이다**: provider 는 호스팅 API 다. 모델 API 와 같이 egress proxy 가 base URL 로
   종단하고 자격증명을 주입한다 ([03-protocol-integration.md](03-protocol-integration.md)).
   state 로 보내는 텍스트(기억·도구 결과)가 외부로 나간다는 점을 선언으로 받아들인다
6. **선택지는 적게**: provider 는 보기가 많을수록 정확도가 떨어진다. `choice` 는 한 자리 수의
   보기로 두고, 그 이상은 계층화하거나 LLM 에 맡긴다

### 쓰임 — 어디에 두는가

| 쓰임 | 질문 종류 | 선언 위치 | `uncertain` 일 때 | 규정 |
|---|---|---|---|---|
| 회상 필터 — 검색 상위 k 가 지금 태스크와 관련 있는가 | predicate | manifest `spec.decision.recall_filter` | 유지 (주입) | [09](09-memory-context.md) |
| 입력 판별 — 도구 결과·A2A 응답·기억에 지시문이 섞였는가 | predicate | manifest `spec.decision.input_screen` | 표시 없음 | [02](02-agent-implementation.md), [09](09-memory-context.md) |
| 리뷰 1차 판정 — 초안이 기준을 넘는가 | rating / predicate | 그래프 decision 노드 | LLM 리뷰어로 | [04](04-module-system.md) |
| 분기 판정 — 조건이 읽을 불리언·소수 선택지 | predicate / choice | 그래프 decision 노드 | 기본 edge 로 | [04](04-module-system.md) |
| 메모리 정리 — 이 기억이 남길 가치가 있는가 | predicate | memoryset `curation.question` | 남김 (`reject` 만 비활성화) | [09](09-memory-context.md) |
| 도구 게이트 — 부수효과 호출이 태스크 입력과 맞는가 | predicate | manifest `spec.decision.tool_gates` | 차단 + 사유 (설정) | [02](02-agent-implementation.md) |

### 쓰지 않는 곳

- **권한 에이전트**: 규칙만으로 결정한다 (`access/steward.py`, 결정 D1). 확장 상한·allowlist·
  레지스트리 판정은 결정적이어야 한다
- **실행 루프 본체**: 생성과 도구 호출은 LLM 의 일이다
- **결정적 검증**: 토폴로지·manifest·state 스키마·에러 분류·idle backoff·health — 규칙이 정확하다
- **기억 검색 자체**: 결정 모델은 임베더가 아니다. 인덱스가 찾고, 결정 모델은 그 위에서 거른다
- **선택지가 많은 라우팅**: 에이전트가 늘수록 정확도가 떨어지고, 에이전트 간 우열을 두지 않는
  원칙과도 어긋난다

## Current Implementation Status

### 📋 Planned (v0.1.0 — bootstrap)

> **구현 상태**: 아래 "Decision Models" 항목의 선언 중 memoryset `curation` (메모리 정리, #599 · #1223) 은 스키마 · 배포 검증을 받고, 정리 루프가 Memory Service 에 등록됐다 (#1232 — 설정 `memory.curation`, 기본 `off`, 09 Curation). 옛 키 `retention` 은 모르는 키로 거절된다 (`MOD_003`). 그래프 노드 `decision` 은 구현됐다 (#598 — 04 Decision Nodes). 구간 보정 명령 `aaestro decision calibrate` 도 구현됐다 (#601 — 06 Calibration) — 단건 · 묶음 두 모양을 보정하고 구간은 쓰임별로 선언할 수 있다 (#989, 04 Decisionset Rules 2). manifest `spec.decision` 과 설정 `decision:` 은 스키마 · 배포 검증까지 받는다 (#593). 이그레스 프록시의 결정 provider 종단과 agentd 의 provider 클라이언트 생성은 있다 (#595). 회상 필터와 도구 결과의 입력 판별 (#596), 회상 기억의 입력 판별 (#785 — 태스크당 묶음 한 요청), 도구 게이트 (#597) 가 그 클라이언트를 부른다 — manifest 쓰임은 모두 연결됐다.

- **Core Framework**
  - Agent interface + manifest schema (pydantic)
  - Graph topology schema + validation (mission/service 모드 포함)
  - Group schema + 리소스 스코프 해석 (global/group/local)
  - LangGraph orchestrator (config → StateGraph)
  - Service run loop (iteration checkpoint + idle backoff)
- **Agent Runtime**
  - Docker container lifecycle management
  - Agent Control API (invoke / stream / health / card)
  - Agent base image
- **Protocol Layer**
  - Per-agent MCP client + server declaration
  - Per-agent A2A server + connection allowlist
- **Module System**
  - Skillset / promptset / memoryset / decisionset / skillpack loaders + local registry
- **Decision Models**
  - `DecisionModel` 계약 + Jev provider 어댑터 + 판정 구간
  - 회상 필터 · 입력 판별 · 그래프 decision 노드 · 도구 게이트 · 메모리 정리
- **Memory System**
  - Memory Service (space + access token) / 하이브리드 인덱스 (vector + lexical)
  - Auto-recall + `memory_search` tool
- **Observability**
  - structlog structured logging
  - Prometheus metrics
- **Quality**
  - pytest infrastructure, testcontainers, CI

### 🔭 Future
- Control plane REST API + Web dashboard
- Remote module registry
- Kubernetes runtime backend (alternative to local Docker) — 권한 통제는 Docker 로 먼저 도입한다.
  **규모가 커지면 검토한다.** 계기 예: 여러 호스트로 에이전트를 분산할 때, 네트워크 규칙을
  선언형 정책(NetworkPolicy)으로 관리할 만큼 연결이 많아질 때, Pod 신원(ServiceAccount 토큰)이
  자체 신원 발급보다 유리해질 때. 강제 지점은 런타임과 무관한 서비스로 두어 그대로 옮긴다
- Multi-host agent distribution
- Multi-host control plane — Postgres 저장소 구현 (+ 공유 상태용 Memcached · Redis 검토), Horizontal Scaling 3 참조
- 전용 vector DB backend (Qdrant 등 — MemoryStore 구현 추가)

## Directory Structure

```
aaestro/
├── src/
│   └── aaestro/
│       ├── core/                # 프레임워크 핵심 계약 (모든 레이어가 의존)
│       │   ├── agent.py         # BaseAgent, AgentContext, TaskRequest/Result
│       │   ├── manifest.py      # AgentManifest 스키마 (pydantic)
│       │   ├── skill.py         # @skill 데코레이터 + SkillContext
│       │   ├── decision.py      # DecisionModel 계약, Question/Decision, 판정 구간(Band)
│       │   ├── topology.py      # GraphTopology 스키마 + 검증 (pure — langgraph 무관, egress·memory 프로세스도 import)
│       │   ├── compaction.py    # state 압축 정책 스키마 (pure) — topology 가 참조, 적용은 orchestrator/compaction.py
│       │   ├── markers.py       # 프레임워크 표기 (경계 · 안내 · 머리말) 단일 정의 + 데이터 안 무력화 (defang) — jinja2 없이
│       │   ├── errors.py        # AaestroError + ErrorCategory + 코드 상수
│       │   └── events.py        # TaskEvent, 스트리밍 이벤트 모델
│       │
│       ├── orchestrator/        # LangGraph 오케스트레이션
│       │   ├── builder.py       # Graph config → StateGraph 빌드 (토폴로지 스키마는 core/topology.py)
│       │   ├── state.py         # 공통 state schema 유틸
│       │   └── checkpoint.py    # Checkpointer 설정 (memory/redis/postgres)
│       │
│       ├── runtime/             # Docker 에이전트 런타임
│       │   ├── docker/          # Docker SDK 기반 컨테이너 제어
│       │   ├── control.py       # Agent Control API 클라이언트
│       │   ├── lifecycle.py     # start/drain/stop/restart 정책
│       │   └── health.py        # health check + circuit breaker
│       │
│       ├── protocols/           # 프로토콜 어댑터 (per-agent)
│       │   ├── a2a/             # A2A server/client, AgentCard 생성
│       │   └── mcp/             # MCP client, server launcher, tool 브릿지
│       │
│       ├── modules/             # 모듈 시스템
│       │   ├── skillset.py      # Skillset 스키마 + 로더
│       │   ├── promptset.py     # Promptset 렌더러 + 로더 (Jinja2)
│       │   ├── promptset_schema.py  # Promptset 선언 스키마 (jinja2 없이)
│       │   ├── promptset_source.py  # 템플릿 원문 읽기 · 구문 검사 · 게시 검증
│       │   ├── memoryset.py     # Memoryset 스키마 (정책 선언)
│       │   ├── decisionset.py   # Decisionset 스키마 + 로더 (질문·구간)
│       │   ├── skillpack.py     # Skillpack 스키마 + 로더 (Agent Skills 표준 검증 — 실행 없음)
│       │   ├── skilltree.py     # skill 디렉토리 경로 격리 · 상한 검사
│       │   └── registry.py      # 모듈 해석 (ref@version → 경로)
│       │
│       ├── decision/            # 결정 모델 — 계약 뒤의 provider 와 판정 (에이전트 컨테이너 안에서 실행)
│       │   ├── bands.py         # 확률 → act/uncertain/reject
│       │   ├── uses.py          # 회상 필터 · 입력 판별 · 도구 게이트 · 노드 판정 (계약만 쓴다)
│       │   └── providers/       # jev.py (첫 provider), fake.py (테스트 대역)
│       │
│       ├── memory/              # Memory Service (컨텍스트 메모리 + 인덱스)
│       │   ├── client.py        # 에이전트 쪽 클라이언트 — 서버 코드를 import 하지 않는다 (agentd 가 쓴다)
│       │   ├── service.py       # space 관리 + access 토큰 검증 API
│       │   ├── store.py         # MemoryStore 추상 + sqlite/postgres 구현
│       │   ├── tokens.py        # 선언 → 접근 토큰 조립 (control plane 과 Memory Service 공용 — runtime 에 의존하지 않는다)
│       │   ├── index.py         # 하이브리드 인덱스 (vector + lexical + filter)
│       │   └── recall.py        # 검색/병합(RRF) + 컨텍스트 주입 예산
│       │
│       ├── access/              # 권한 레지스트리 — 신원, 부여, 판정, 변경 알림 (판정 지점)
│       │   ├── registry.py      # 선언 권한 + 부여 기록 + 확장 상한 → 판정
│       │   ├── store.py         # 부여 기록 저장소 (SQLite)
│       │   └── client.py        # 강제 지점용 판정 클라이언트 (캐시 + 무효화 + 장애 시 동작)
│       │
│       ├── egress/              # 이그레스 프록시 (강제 지점) — 전달 전용, 도구를 호스팅하지 않음
│       │
│       ├── agentd/              # 에이전트 컨테이너 내부 실행 데몬
│       │   ├── server.py        # Agent Control API 서버 (FastAPI)
│       │   ├── executor.py      # 모델 호출 + tool 실행 루프
│       │   └── bootstrap.py     # manifest 로드 → 모듈/프로토콜 초기화
│       │
│       ├── graphs/              # 그래프 배선용 Python 계약 모음
│       │   ├── schemas.py       # 그래프 state pydantic 모델 (topology 의 state.schema ref 대상)
│       │   └── conditions.py    # conditional edge 조건 함수 (edges 의 condition ref 대상)
│       │
│       └── cli/                 # aaestro CLI (deploy/run/status/logs)
│
├── agents/                      # 에이전트 선언 — 빌드 입력은 재료 스토어에 (02)
│   └── <agent-name>/
│       └── manifest.yaml        # 에이전트 계약 선언
│
├── examples/materials/          # 시드 빌드 재료 — 프레임워크는 읽지 않는다 (agent-push 로 올림)
│
├── modules/                     # 배포 가능한 모듈 저장소 (로컬 레지스트리)
│   ├── skillsets/<name>/        # skillset.yaml + skills/
│   ├── promptsets/<name>/       # promptset.yaml + templates/
│   ├── memorysets/<name>/       # memoryset.yaml (메모리 정책)
│   ├── decisionsets/<name>/     # decisionset.yaml (질문·보기·구간)
│   └── skillpacks/<name>/       # skillpack.yaml + skills/<skill>/SKILL.md (Agent Skills 표준 그대로)
│
├── graphs/                      # 그래프 토폴로지 정의
│   └── <graph-name>.yaml
│
├── groups/                      # 그룹 정의 (리소스 스코프 경계)
│   ├── global.yaml              # 예약 그룹 — 전역 스코프 리소스 선언
│   └── <group-name>.yaml
│
├── tests/                       # 모든 테스트 (src 구조 미러링)
│   ├── unit/
│   ├── integration/
│   └── e2e/
│
├── configs/                     # 환경별 설정 (dev/staging/prod)
├── deployments/
│   └── docker/                  # base image, compose, 네트워크 정의
├── scripts/                     # 개발/운영 스크립트
├── docs/
│   ├── en/                      # English docs (primary)
│   └── ko/                      # Korean translation
├── .claude/
│   └── rules/                   # 본 룰셋
├── pyproject.toml               # 프로젝트 정의 (uv 관리)
├── uv.lock
├── Makefile                     # lint / test / build / up 자동화
└── README.md
```

### Directory Purposes

**`src/aaestro/core/`**: Framework contracts
- Depended on by every other layer; depends on nothing internal
- Pure schemas, interfaces, and errors — no I/O. Exceptions: the `importlib` in condition resolution (`resolve_import_ref`) is limited to `aaestro.graphs`; logging is structlog only

**`src/aaestro/orchestrator/`**: Graph brain
- The only layer that touches LangGraph APIs directly
- Never talks to Docker or protocols directly — goes through `runtime/`

**`src/aaestro/runtime/`**: Container muscle
- The only layer that touches the Docker SDK
- Exposes agents to the orchestrator as async callables

**`src/aaestro/agentd/`**: In-container daemon
- Ships inside the agent base image (`aaestro/runtime-common` + extra `[agent]` — no control plane
  dependencies such as LangGraph or the Docker SDK)
- The image carries only the aaestro sources the agent needs (#434): the `agentd` · `modules` ·
  `observability` · `protocols` packages plus a short list of `core` · `access` · `artifacts` ·
  `decision` · `memory` client modules. `orchestrator` · `runtime` · `cli` · `deploy` · the memory
  server · `egress` · `channels` are not in it. The single source is
  `deployments/docker/image-sources.toml` (`[agent]` `roots` · `allow`) — the image build
  (`prune_image_sources.py`) deletes everything else and the unit import contract tests read the same file
- Loads manifest → initializes promptset/skillset/MCP/A2A → serves Control API

**`agents/`, `modules/`, `graphs/`**: Deployable artifacts
- Pure declaration + assets; framework code lives in `src/` only

**`tests/`**: All test files
- Mirrors the source structure (`tests/unit/orchestrator/`, etc.)
- No test files inside `src/`

## Technology Stack

### Core
- **Language**: Python 3.12+
- **Package Manager**: uv (lockfile 커밋 필수)
- **Orchestration**: LangGraph (latest stable) + langchain-core
- **Schema/Validation**: pydantic v2
- **Async**: asyncio (전 계층 async-first)

### Protocols
- **A2A**: `a2a-sdk` (Agent2Agent protocol)
- **MCP**: `mcp` (official Model Context Protocol Python SDK)

### Models
- **Generation**: provider 어댑터 뒤의 모델 API — Anthropic Messages API (`anthropic` SDK, provider
  재시도는 끄고 agentd 가 재시도) 와 OpenAI Chat Completions 호환 API (`openai-compat`, SDK 없이
  HTTP 로 — 프록시가 종단하는 base URL 하나면 충분하고 어댑터 안에 재시도가 없다). provider 이름 →
  어댑터는 `agentd/bootstrap.py` 의 테이블 하나다. fallback 은 provider 를 넘을 수 있다
- **Decision**: `DecisionModel` 계약 뒤의 provider — v0.1 은 TypeSafe Jev (호스팅 API, 가중치
  비공개). SDK 가 아니라 HTTP 로 부른다 — 프록시가 종단하는 base URL 하나면 충분하고, provider
  SDK 의 자체 재시도·전송이 끼지 않는다

### Runtime
- **Isolation**: Docker Engine 24+, `docker` Python SDK
- **Agent Control API**: FastAPI + uvicorn (컨테이너 내부)
- **Base Image**: `python:3.12-slim` 기반 `aaestro/runtime-common` (공통 서드파티 의존성만 — aaestro 소스 · 휠 없음) —
  프레임워크 휠은 별도 `wheels` 스테이지 (`aaestro/runtime-wheels`) 가 굽고, 역할 이미지 `aaestro/agent-base` · `egress-proxy` ·
  `memory-service` · `channel-gateway` 가 그 휠을 BuildKit bind mount 로만 읽어 pyproject extras
  (`[agent]` · `[egress]` · `[memory]` · `[channels]`) 만 설치한다. 설치 뒤 `image-sources.toml` allowlist 밖의
  aaestro 파일은 지운다 (#434). control plane 은 `[control]` 로 전체 설치 (#433)

### Storage
- **Checkpoints**: In-memory (dev) → Redis 7+ / PostgreSQL 15+ (prod)
- **Memory & Index**: SQLite + sqlite-vec/FTS5 (dev) → PostgreSQL + pgvector (prod)
- **Module Registry**: Local filesystem (v0.1) → PostgreSQL (future)

### Observability
- **Logging**: structlog (JSON output)
- **Metrics**: prometheus-client
- **Tracing**: OpenTelemetry (planned)

### Quality
- **Testing**: pytest + pytest-asyncio + testcontainers
- **Lint/Format**: ruff (lint + format)
- **Type Check**: mypy (strict on `src/aaestro/core/`)

## Control Flow

### Graph Run

```
Client → Control Plane → Orchestrator(StateGraph)
                              │
                              ▼ (node 실행)
                        Runtime Layer ──HTTP──▶ Agent Container
                                                  ├── agentd (Control API)
                                                  ├── promptset render
                                                  ├── model call (LLM)
                                                  ├── decision model (typed judgments)
                                                  ├── skillset tools
                                                  └── MCP servers (stdio/sidecar)
                              │
                              ▼
                        Checkpointer (state 저장)
                              │
                              ▼ (edge 평가)
                        다음 node 또는 END
```

### Stage Definitions

1. **Deploy**: Graph topology + agent manifests 검증 → 컨테이너 기동 → health 확인
2. **Invoke**: 클라이언트가 run 제출 → orchestrator 가 initial state 구성
3. **Node Execution**: orchestrator → runtime → 해당 agent 의 Control API `/invoke`
4. **Tool Loop**: 에이전트 내부에서 모델 ↔ skillset/MCP tool 실행 루프 — 회상 필터·입력 판별·
   도구 게이트는 이 안에서 결정 모델을 부른다. decision 노드는 루프 없이 결정 한 번으로 끝난다
5. **Peer Call** (선택): 에이전트가 allowlist 내 peer 에이전트를 A2A 로 직접 호출
   (위임/질의 — 어느 쪽도 상위가 아님)
6. **Checkpoint**: node 완료마다 state 저장 (실패 시 마지막 checkpoint 에서 재개)
7. **Edge Evaluation**: 조건 함수 평가 → 다음 node 라우팅
8. **Complete / Iterate**: mission 은 END 도달 → 결과 반환, run 기록 저장.
   service 는 iteration checkpoint 후 다음 iteration 으로 순환 (idle 시 backoff).
   state 압축은 이 경계 (mission 은 순환 edge 로의 재진입) 에서만 일어난다

### Communication & Access Paths — 반드시 구분

| 경로 | 용도 | 매체 | 규칙 |
|---|---|---|---|
| **Graph state** | 워크플로 단계 간 데이터 전달 | Orchestrator + Checkpointer | 기본 경로. 모든 노드 산출물은 state 로 |
| **A2A peer call** | 실행 중 peer 에이전트에게 위임/질의 (대등) | A2A protocol | 그래프 config 의 `connections` allowlist 에 선언된 방향만 허용 |
| **Direct request** | 클라이언트 → 특정 에이전트 직접 요청 (인터랙티브 포함) | Control Plane → Agent Control API | 그래프 run 과 독립된 단독 태스크 — graph state 를 건드리지 않음 |
| **Scoped memory** | group/global space 를 통한 지식 축적/공유 | Memory Service | memoryset 선언 + 소속 기반 접근 ([09-memory-context.md](09-memory-context.md)) |
| **Egress** | 모델 API · 결정 모델 API · 외부 HTTP · 원격 MCP 호출 | Egress Proxy | 에이전트는 외부 경로가 없다 — 모든 외부 호출은 프록시가 요청마다 판정 (Access Control) |

Graph state 를 우회하는 사이드채널 (공유 파일, 공유 DB 테이블, 전역 큐) 은 금지.
유일한 예외는 **선언된 group/global memory space** — 소속과 스코프로 접근이 검증되는
공유 경로다.

## Configuration Strategy

### Multi-Environment Support
- Development, Staging, Production configs (`configs/{env}.yaml`)
- Environment variable overrides (`AAESTRO_` prefix)
- Secrets 는 이미지 · 저장소에 저장 금지 — 스코프별 원천은 설정 `runtime.secrets` (`env` 레거시 | `files`, 02 Secrets Injection)

### Framework Configuration

```yaml
# configs/dev.yaml
runtime:
  backend: docker
  network: aaestro-net
  agent_base_image: aaestro/agent-base:0.1.0
  default_resources:
    cpu: "1.0"
    memory: 1Gi
  health_check:
    interval_s: 10
    timeout_s: 3
    unhealthy_threshold: 3

orchestrator:
  checkpointer: memory        # memory | redis | postgres
  max_concurrent_runs: 10     # mission run 동시 실행 상한
  max_service_runs: 5         # 상주(service) run 상한 — 장기 점유 슬롯 분리 관리
  node_timeout_s: 300
  # state_artifact_root: ./var/state-artifacts   # state 압축(summarize) 원문 저장소 — 오케스트레이터 전용 (04)
  service_defaults:
    idle_min_delay_s: 30
    idle_max_delay_s: 600
    max_failure_streak: 5

protocols:
  a2a:
    port_range: [9100, 9199]  # 레플리카별 A2A 포트 할당 범위 (#853)
  mcp:
    startup_timeout_s: 15

registry:
  backend: filesystem
  roots:                        # ref type 별 해석 루트 — registry.resolve 가 모든 타입 커버
    skillsets: ./modules/skillsets
    promptsets: ./modules/promptsets
    memorysets: ./modules/memorysets
    decisionsets: ./modules/decisionsets
    skillpacks: ./modules/skillpacks
    agents: ./agents
    graphs: ./graphs

decision:
  timeout_s: 5                  # 결정 호출 상한 — 판정은 생성보다 훨씬 빨라야 의미가 있다
  providers:                    # 이름 → 어댑터 kind + 옵션. 여럿 둘 수 있다 — 프록시가 종단하고 자격증명을 주입한다
    jev:
      kind: jev                 # 어댑터 레지스트리 (decision/providers/registry.py) 의 kind — 모르는 kind 는 CFG_001
      base_url: https://api.typesafe.ai
      locales: [en]             # 검증된 언어만 — decisionset 의 locale 과 대조 (06 Calibration)
    # posek: {kind: jev, base_url: http://posek.internal:8000, locales: [en], allow_plaintext: true}   # Jev 와 같은 와이어 — http 는 opt-in

memory:
  backend: sqlite               # sqlite (dev) | postgres (prod)
  index_lag_target_s: 5         # 비동기 인덱싱 목표 지연
  curation:                     # 메모리 정리 루프 (09 Curation) — 생략하면 off
    mode: record                # off (기본) | record (판정만) | enforce (비활성화 + 유예 뒤 삭제)
    interval_s: 3600
    provider: jev               # decision.providers 의 키 — 없으면 결정 모델 없이 돈다
    model: jev-1.13
    key_env: CURATION_JEV_KEY   # provider 키를 담은 env 이름 — 값은 설정에 두지 않는다

observability:
  log_level: DEBUG
  log_format: pretty          # pretty (dev) | json (prod)
  metrics_port: 9090
```

### Contract Validation at Deploy Time

배포 시점에 다음을 검증하고, 하나라도 실패하면 컨테이너를 기동하지 않는다:

1. Graph topology 의 모든 `agent` ref 가 존재하는 manifest 를 가리키는가
2. 모든 manifest 의 skillset/promptset/memoryset/skillpack ref 가 registry 에서 해석되는가 —
   skillpack 은 담긴 skill 전부가 표준 검증을 통과해야 해석된 것이다 (04 Skillpack Rules)
3. 모든 manifest 의 `group` 이 존재하는 그룹을 가리키는가 (`global` 직접 소속 금지)
4. `env_allowlist` 의 각 키가 스코프 체인 (local > group > global) 에서 해석되는가
5. `connections` 의 caller/callee 가 모두 그래프 노드인가
6. Mode 별 토폴로지 규칙 충족 (mission: END 도달 / service: idle 정책 선언)
7. A2A 포트 충돌이 없는가 — 수용량 검사는 노출 에이전트 수가 아니라 그 레플리카 합 (`runtime.replicas`) 을 센다 (#853)
8. 그룹별 리소스 합계가 quota 이내인가, 전체 합계가 호스트 한도 내인가 (`runtime.host_limits` 를 설정했을 때, 초과 시 경고/거부)
9. 결정 모델 선언이 닫혀 있는가 — manifest·memoryset·그래프가 참조하는 decisionset ref 와
   질문이 해석되고, 그 질문을 쓰는 에이전트가 `spec.decision.provider` 를 선언했으며, provider 가
   decisionset 의 `locale` 을 지원하는가. 그래프 decision 노드의 `output_map` 이 `decision.` 키만
   읽는가 — manifest 쓰임은 alias · 질문 해석 `MOD_001`, 질문 종류 · locale `MOD_003`, 질문 state 조각이 쓰임의 슬롯과 다름 `MOD_004`, 설정에 없는
   provider `VAL_002` (02 Manifest Rules 8). memoryset 의 `curation.question` 도 모든 부착 위치 (manifest · group · global · 그래프) 에서 같이 해석한다 —
   decisionset · 질문이 없으면 `MOD_001`, predicate 가 아니면 `MOD_003`
10. 모든 모델 provider (primary · fallback · 노드/배포 override) 가 프록시가 종단하는 provider 이고 (`MODEL_PROVIDERS`),
    프록시를 쓰면 `runtime.egress_proxy.providers` 에 있으며, override 의 provider 는 manifest 가
    선언한 집합 안인가. 프록시를 쓰면 그 provider 에 프록시의 **실제 upstream** 이 있는가 — 배포마다
    프록시의 `GET /v1/providers` (`runtime.egress_proxy.control_url`, 없으면 `providers_url`) 에 묻고, 없으면 `VAL_002`, 답하지 못하면 `NET_001` / `NET_002` 로
    거절한다 (설정 목록으로 물러나지 않는다, #644). 같은 조회의 `decision_providers` 로
    `spec.decision.provider` 도 대조한다 (9 — 없으면 `VAL_002`, #713). 프록시가 없는 배포의
    `spec.decision` 은 거절이 아니라 배포 검증 경고다 — 결정 모델 없이 원래 경로로 돈다 (원칙 2)
11. `spec.entrypoint` 없는 에이전트(기본 LLM 루프 — echo 이미지처럼 모델을 부르지 않는 실행기도
    배포 검증은 알 수 없어 포함된다)의 promptset 이 `system` 템플릿을 선언하는가 (`MOD_002`).
    템플릿 본문은 읽지 않는다 — 빈 렌더는 agentd 기동이 거절한다 (`MOD_003`)
12. memory 부착 선언이 memoryset 정책과 맞는가 — 그룹 · 그래프가 부착한 ref 가 해석되고 (`MOD_001`),
    부착 위치 (manifest · group · global · 그래프) 가 memoryset 의 `spec.scope` 와 같으며 (`MOD_003`),
    영구 스코프 (local · group · global) memoryset 과 service 그래프가 부착한 run scope memoryset 이 `curation` 을 선언하는가 (`MOD_003`)

## Scalability Considerations

### Horizontal Scaling

1. **Agent Layer**
   - 동일 manifest 의 에이전트를 N개 replica 로 기동 가능 (stateless 계약 전제) — 배포는 `runtime.replicas` (기본 1) 만큼
     레플리카 0..N-1 을 차례로 띄우고, 하나라도 기동 · health 실패면 배포 전체를 되감고 FAILED 다 (#853 · #816)
   - Runtime 이 replica 간 round-robin 라우팅 — 그래프 노드 태스크만 task_id 의 rendezvous 해시로
     레플리카를 고정한다 (같은 id 가 같은 레플리카로 가야 agentd 합류가 재개의 겹친 실행을 합친다, #743)
   - 에이전트 내부 상태 저장 금지 — 상태는 graph state 또는 외부 저장소로

2. **Orchestrator**
   - Run 단위 병렬 실행 (`max_concurrent_runs`)
   - run 은 제출한 배포에 묶인다 (`RunRecord.deployment_id`) — 노드 태스크는 그 배포의 레플리카로만 가고,
     같은 에이전트를 띄운 다른 배포로 가지 않는다. 재개도 기록의 배포로 잇는다 (배포가 기록되지 않은 옛
     기록은 그 그래프의 `ready` 배포가 하나일 때만)
   - Checkpointer 를 외부화(Redis/Postgres)하면 orchestrator 다중 인스턴스 가능
   - 한 Docker daemon 을 쓰는 control plane 들은 저장소 (배포 · run · 권한 · 재료 · 빌드) 를 함께 쓴다 —
     서로의 배포를 아는 길이 배포 저장소뿐이다 (그룹 quota 의 합산 · 재부착). 컨테이너 · 사이드카 · 네트워크
     이름에는 배포 id 가 들어가 (#476) 배포끼리 겹치지 않지만, 볼륨은 에이전트 이름으로 정해져 모든 배포가
     공유한다. 저장소가 다른 control plane 이 한 daemon 을 쓰는 구성은 지원하지 않는다 (서로의 컨테이너를
     quota 에 세지 못한다, 감지 장치 없음, #798 — `docs/en/api.md`). 이미지 빌드 점유 (`RT_011`) 는 빌드
     저장소의 소유자 임대다 (#850) — 같은 에이전트 · 버전은 하나만 굽고, 굽던 프로세스가 죽으면 임대
     (30초) 가 끝난 뒤 다른 쪽이 가져간다. 겹치지 않음은 시간 여유로만 보장한다: 마지막 갱신에서 30초 임대가
     (가져가는 쪽 시계로) 끝날 때까지 갱신하지 못하면 — 갱신은 10초마다라 여유는 약 20초이고 시계 차이 ·
     저장소 지연 · 루프 정지가 그 안에 든다 — 같은 태그를 두 번 구울 수 있다. 점유를 잃은 쪽은 결과 기록을
     덮지 못한다

3. **Runtime Backend**
   - v0.1: 단일 호스트 Docker
   - v0.1 은 **SQLite 저장소를 함께 쓰는 단일 호스트** 구성이다 — control plane 의 저장소 다섯 (run · 배포 · 권한 · 빌드 · 재료)
     은 SQLite 이고, `RunService.results` (최근 256건의 메모리 결과 — 끝난 mission 의 최종 state · 실패 코드는 run 기록과 영속 checkpointer 로도 조회된다, #1079) · 권한 레지스트리의 최근 거부 기록 · `TokenIssuer` · `A2APortAllocator` 는
     프로세스 메모리다. 그래서 control plane 을 여러 호스트로 나누는 구성은 지원하지 않는다 (run 임대 · 원자적 생성은
     저장소를 함께 쓰는 프로세스 사이의 안전이다). 여러 호스트로 나눌 계기가 생기면 저장소 Protocol 뒤의 Postgres 구현을
     만들고, 임대 · 판정 캐시처럼 공유 상태가 필요한 자리에는 Memcached · Redis 도 고려한다 (#327)
   - 향후: runtime 인터페이스 뒤에 Kubernetes backend 교체 (계약 변경 없음) —
     검토 계기는 Future 절 참조

### Performance Targets (v0.1 기준)

1. **Latency**
   - Agent Control API 오버헤드 < 50ms (모델 호출 제외)
   - Node 간 전이 오버헤드 < 100ms (checkpoint 포함)
   - 컨테이너 cold start < 10s, warm 재시작 < 3s

2. **Availability**
   - 에이전트 crash 시 자동 재시작 (백오프 포함)
   - Run 은 마지막 checkpoint 에서 재개 가능 — 데이터 손실 없음

### Resource Management

1. **Agent Containers**
   - 기본 limit: CPU 1.0 / Memory 1Gi (manifest 로 override)
   - OOM kill 감지 → `RT_003` 에러로 보고 + 재시작 정책 적용

2. **Host**
   - 총 컨테이너 리소스 예약량 모니터링
   - 디스크: 이미지/로그 정리 정책 (dangling image prune)

3. **Model API**
   - Provider rate limit 을 에이전트별 세마포어로 제어
   - 토큰 사용량 metric 수집 (`aaestro_model_tokens_total`)

4. **Decision API**
   - 호출 수와 구간 분포를 쓰임별로 수집 (`aaestro_decision_calls_total`,
     `aaestro_decision_bands_total`) — `uncertain` 비율이 높으면 구간이나 질문이 잘못된 것이다
   - 회상 필터는 태스크당 1회, 도구 게이트는 게이트된 호출당 1회 — 루프마다 부르지 않는다
