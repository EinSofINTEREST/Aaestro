# 아키텍처 개요

한국어 | **[English](../en/architecture.md)**

Aaestro 는 LangGraph state graph 로 여러 AI 에이전트를 오케스트레이션하며, 각 에이전트를
독립 Docker 컨테이너로 격리합니다. 본 문서는 요약본이며, 규범 규칙은
[01-architecture.md](../../.claude/rules/01-architecture.md) 에 있습니다.

## 계층 구조

```
┌──────────────────────────────────────────────┐
│  Control Plane Layer                         │  API / CLI / 그래프 lifecycle
├──────────────────────────────────────────────┤
│  Orchestration Layer (LangGraph)             │  StateGraph 빌드, 라우팅, checkpoint
├──────────────────────────────────────────────┤
│  Agent Runtime Layer (Docker)                │  컨테이너 lifecycle, Agent Control API
├──────────────────────────────────────────────┤
│  Protocol Layer — 에이전트별 격리            │  A2A server/client, MCP client + servers
├──────────────────────────────────────────────┤
│  Module Layer                                │  스킬셋, 프롬프트셋, 메모리셋, 그래프
├──────────────────────────────────────────────┤
│  Storage & Observability Layer               │  checkpoint, 메모리 + 인덱스, 로그, 메트릭
└──────────────────────────────────────────────┘
```

## 상호작용 모델 — 동등한 에이전트

에이전트는 **동등한 peer** 입니다. 우열/계층이 없고, 모든 에이전트는 직접 요청 가능합니다.
세 가지 접근 경로:

1. **Orchestrated run** — 그래프가 edges/조건에 따라 에이전트를 호출.
   순서는 배선의 결과일 뿐 서열이 아닙니다.
2. **Direct request** — 클라이언트가 그래프 run 과 무관하게 어느 에이전트든 인터랙티브하게
   직접 호출 (`node_id=None`, `default` 프롬프트 템플릿, graph state 불간섭).
3. **Peer call (A2A)** — 그래프 `connections` allowlist 에 선언된 쌍만 위임/질의 가능.
   대칭적 — 어느 방향이든 선언하면 허용, 상호 선언 시 양방향 협업.

오케스트레이터는 라우터일 뿐 "슈퍼 에이전트"가 아닙니다 — 협업 구조는 전적으로 배선이
정의합니다.

## 실행 모드

| | **Mission (달성형)** | **Service (상주형)** |
|---|---|---|
| 목표 | 특정 산출물/기능 완성 | 무한히 반복되는 과업 |
| 종료 | END 도달 시 결과 반환 | 운영자 stop / 명시적 stop 조건 |
| 토폴로지 | END 필수, cycle 은 `max_iterations` 필수 | 좌동 + idle 정책 필수 — 반복은 그래프가 아니라 runner 소유 |
| Checkpoint | node 단위 | node + iteration 단위 (재시작 시 이어서) |

Service 의 한 iteration 은 `START → … → END` 한 바퀴입니다. 반복은 그래프가 아니라
runner 가 소유합니다 — 그래프가 스스로 순환하면 한 번의 실행이 끝나지 않아
checkpoint 를 남길 iteration 경계 자체가 없습니다.

Service 그래프는 유휴 시 exponential backoff 로 대기하고 (모델 호출 busy-loop 금지),
연속 실패 임계 초과 시 정지 + 알림됩니다. Iteration 간 state 공유가 불필요하면 스케줄
반복 mission 을 사용합니다.

## 리소스 스코프 — Global / Group / Local

에이전트 리소스(secrets, 메모리 space, artifact, quota)는 3계층 스코프로 관리합니다:

```
global  ─ 모든 에이전트            (groups/global.yaml — 예약 그룹)
group   ─ 소속 그룹 멤버           (groups/<name>.yaml)
local   ─ 개별 에이전트            (agents/<name>/manifest.yaml)
```

- 그룹은 **리소스 경계이지 서열이 아닙니다** — 호출 권한을 부여하지 않고 계층도 만들지
  않습니다. 배선(edges/connections)과 스코프는 직교하는 두 축입니다.
- 에이전트는 최대 하나의 그룹에 소속 (`metadata.group`), 모두가 예약 그룹 `global` 의
  암묵적 멤버입니다.
- 이름 충돌은 **local > group > global** 순으로 가까운 스코프가 우선합니다.
- secrets 는 설정 `runtime.secrets` 의 원천에서 옵니다 — 저장소 밖 디렉토리의 `global/`,
  `groups/<group>/`, `agents/<agent>/` 아래 키마다 파일 하나 (레거시 `env` 원천은 control plane 의
  환경변수를 읽습니다). 검증과 기동이 같은 해석 계획을 씁니다.

## 권한 통제 — 컨테이너 밖에서 판정한다

에이전트 컨테이너 안에는 모든 권한이 있을 수 있으므로, 거기서 하는 검사는 편의이지 경계가 아닙니다.
실행 중에 바뀌는 권한은 **통제받는 컨테이너 밖에서, 요청마다** 판정합니다:

```
                 ┌──────────── Control Plane ────────────┐
                 │  권한 레지스트리 — 신원, 선언,          │
                 │  부여, 확장 상한, 변경 알림             │
                 └───▲──────────────▲──────────────▲──────┘
             판정    │              │              │  + 변경 알림
         ┌───────────┴──┐  ┌────────┴──────┐  ┌────┴────────────────┐
         │ Memory       │  │ 이그레스 프록시 │  │ 피호출자의 A2A 서버  │   강제 지점
         │ Service      │  │ 모델 API,      │  │                     │
         │              │  │ CONNECT, MCP   │  │                     │
         └───────▲──────┘  └────────▲──────┘  └────▲────────────────┘
                 │                  │              │
         ┌───────┴──────────────────┴──────────────┴───┐
         │ 에이전트 컨테이너 — 내부 네트워크에만         │
         └──────────────────────────────────────────────┘
```

| 통제받는 것 | 강제 지점 | 판정 단위 |
|---|---|---|
| 메모리 접근 | Memory Service | space id 에 대한 `memory`, `ro` / `rw` |
| 외부 호출 | 이그레스 프록시 | `host[:port]` 에 대한 `egress` |
| 원격 MCP 도구 | 이그레스 프록시 (서버를 종단) | `server/tool` 에 대한 `mcp_tool` |
| 모델 API 호출 (운영자 키) | 이그레스 프록시 (provider 를 종단) | provider 이름에 대한 `model` |
| 결정 provider 호출 (운영자 키) | 이그레스 프록시 (provider 를 종단) | 결정 provider 이름에 대한 `decision` |
| 호출자의 A2A 호출 | 피호출자의 A2A 서버 | 피호출자에 대한 `a2a` |

- **선언이 기본 권한입니다.** 매니페스트·그룹·배포된 그래프가 기본값을 주고, 운영자는 언제든 좁힙니다
  (회수, `rw`→`ro`, 또는 원격 MCP 도구 · 외부 호스트를 `ask` 로 지정 — 사람의 승인이 필요한 판정이고, 강제 모드의
  이그레스 프록시는 운영자가 결정할 때까지 호출을 붙잡는다 — 기록만 하는 모드에서는 기록만, #1071 · #1073). 넓히는 것은 전용 권한 에이전트뿐이며, 레지스트리가 강제하는 확장 상한 안에서만
  가능합니다.
- **다음 요청부터, 재시작 없이.** 강제 지점은 판정을 짧게 캐시하고 레지스트리 버전이 움직이면 버립니다.
- **에이전트의 A2A 서버는 새 태스크만 받습니다.** 태스크 조회·목록·구독·취소, push 알림 설정, 확장
  카드, 기존 태스크에 잇는 메시지는 누가 묻든 같은 응답으로 거절합니다 — peer 는 다른 호출자가 맡긴
  일을 보거나 취소할 수 없고, 태스크가 있는지도 알 수 없습니다.
- **레지스트리에 닿지 않으면** 캐시에 없는 판정은 거부되고, 캐시된 허용은 만료까지 유지됩니다 — 장애
  중에 한 회수는 레지스트리가 돌아올 때까지 반영되지 않을 수 있습니다.
- **나가는 길은 프록시뿐입니다.** 프록시를 켜면 에이전트는 내부 Docker 네트워크에 있고, 모델 키와 원격
  MCP 자격은 프록시가 쥐므로 에이전트에는 없습니다.
- **task id 는 보낸 쪽의 것입니다.** `task_id` 는 보낸 쪽이 고르며, 프레임워크는 그 값이 추측
  불가능하다고 가정하지 않습니다. 그래서 에이전트는 태스크별 상태(멱등 캐시, `/v1/cancel` 뒤의 진행 중
  태스크 표)의 키를 호출자와 id 를 함께 묶어 잡고, Control API 로 온 태스크는 별도 공간으로 둡니다 —
  peer 는 그래프 · direct 태스크의 결과와 상태에 닿지 못합니다. peer 와 peer 사이의 분리는 레지스트리
  모드에서만 성립합니다 — 토큰 모드의 호출자는 배포가 공유하는 서명 키로 확인한 헤더라 한 peer 가 다른
  peer 의 이름을 댈 수 있습니다. 그래서 토큰 모드는 개발 · 단일 신뢰 영역 전용이고 명시적 opt-in
  (`AAESTRO_ALLOW_A2A_TOKEN_MODE=1`, [API 레퍼런스](api.md#권한-레지스트리) 참조) 이 있어야 합니다 — 그리고 SDK 의 task 조회 · 취소 메서드는 아직 여기에 들지 않습니다.
  같은 id 의 재시도는 같은 호출자에게만 멱등입니다. peer 의 본문은 에이전트가 돌기 전에 검사합니다:
  필수 필드가 없으면 `VAL_001`, 본문이나 식별자의 형식이 틀리면 (빈 값, 128자 초과, 출력할 수 없는
  문자, 앞뒤 공백) `VAL_002` 로 거절하고, 거절 사유에 그 값을 되풀이하지 않습니다. 로그와 응답의 id 는
  호출자가 보낸 그대로입니다.

실행 중 통제가 닿지 않는 것: 컨테이너 안에 머무는 효과, 에이전트가 이미 읽은 데이터, 환경변수로 주입된
secrets (재배포가 필요합니다 — secret 파일을 바꿔 회전합니다, [Secret 원천](api.md#secret-원천)과
[secrets runbook](runbooks/secrets.md) 참조). [API 레퍼런스](api.md#권한-레지스트리)와
[runbook](runbooks/access-control.md) 을 참조하세요.

## 컨텍스트 메모리

에이전트는 선언된 memory space (스코프: `run` / `local` / `group` / `global`) 에 검색
가능한 컨텍스트를 축적합니다:

- Space 별 하이브리드 인덱스: vector(임베딩) + lexical(BM25) + 메타데이터 필터, RRF 병합
- 검색 hit 은 저장소 id 점조회로 항목이 됩니다 — space 가 커져도 인덱스에 남은 오래된
  기억이 가려지지 않습니다 (scan 지평선 없음). 정정 해석도 같은 방식이라 대체된 기억은 모든
  검색 경로에서 빠집니다
- 태스크 진입 시 토큰 예산 기반 auto-recall, 이후는 명시적 tool 로 검색
- Append-only + 출처(provenance) 필수, memoryset 별 정리 (`curation`, 결정 모델 판정) 선언
- 에이전트 쪽 클라이언트(`memory/client.py`)는 서버 코드(store, service, index)를 import 하지
  않으므로 agent 데몬은 저장소 의존성을 갖지 않음

상세: [09-memory-context.md](../../.claude/rules/09-memory-context.md).

## 제어 흐름 (Graph Run)

```
Client → Control Plane → Orchestrator (StateGraph)
                             │ node 실행
                             ▼
                       Runtime Layer ──HTTP──▶ Agent Container (agentd)
                             │                   ├─ promptset 렌더
                             ▼                   ├─ 모델 호출 + tool loop
                       Checkpointer              ├─ skillset / MCP tools
                             │                   └─ A2A peer 호출 (allowlist)
                             ▼
                       edge 평가 → 다음 node / END / 다음 iteration
```

각 노드의 출력은 `output_map` 으로 graph state 에 병합되고, 그 갱신 하나는 직렬화한 JSON 으로 1 MiB 가
상한이다 (`MAX_NODE_OUTPUT_BYTES`, #793 — runtime 이 Agent Control API 로 보내는 것과 같은 압축 UTF-8 모양이고,
그 API 의 본문 상한은 4 MiB 다). 상한과 같은 갱신은 그대로 병합되고, 넘는 갱신은 병합되지 않고 노드가
`GRAPH_003` (`details.kind: size` — 가장 큰 `field`, `size_bytes`, `limit`, `node_id` 를 싣고 값은 싣지 않는다) 으로
실패한다. 에이전트 노드 · decision 노드 · `approval: after` 게이트가 보류할 출력 모두 같은 검사를 지나고,
`state.compaction` 보다 먼저다. 실패는 기존 노드 규칙을 따른다 (mission run 실패, service 는 iteration 실패로
`max_failure_streak` 에 센다). 재개로는 풀리지 않는다 — 에이전트의 완료 캐시나 노드를 다시 돌린 결과로 같은
출력이 돌아온다 — 에이전트나 그래프를 고쳐 버전을 올리고 새 run 을 제출한다. 여러 노드에 걸친 누적은 여기서
막지 않는다 — `input_budget` 과 `state.compaction` 의 몫이다
([04-module-system.md](../../.claude/rules/04-module-system.md) Graph Rules 4).

## 기술 스택

| 영역 | 선택 |
|---|---|
| 언어 / 패키징 | Python 3.12+, uv |
| 오케스트레이션 | LangGraph + langchain-core |
| 프로토콜 | `a2a-sdk`, `mcp` (공식 SDK, lockfile 고정) |
| 런타임 | Docker Engine 24+, `docker` SDK; 컨테이너 내부 FastAPI |
| Checkpoint | in-memory (dev) → Redis / PostgreSQL (prod) |
| 메모리 & 인덱스 | SQLite + sqlite-vec/FTS5 (dev) → PostgreSQL + pgvector (prod) |
| 관측 | structlog, prometheus-client |
| 품질 | ruff, mypy, pytest (+ testcontainers) |
| 이미지 | `aaestro/runtime-common` (공통 서드파티 의존성만 — aaestro 소스 없음). 프레임워크 휠은 별도 `wheels` 스테이지 (`aaestro/runtime-wheels`) 가 굽고, `agent-base` · `egress-proxy` · `memory-service` · `channel-gateway` 가 BuildKit bind mount 로 그 휠을 읽어 자기 pyproject extra (`[agent]` · `[egress]` · `[memory]` · `[channels]`) 만 설치한 뒤 allowlist (`deployments/docker/image-sources.toml`) 밖의 aaestro 파일을 지운다. control plane 은 `[control]` 로 전체 설치한다 |
