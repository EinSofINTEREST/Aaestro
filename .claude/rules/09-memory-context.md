# Context Memory and Index Rules

메모리 관리와 컨텍스트 탐색 최적화를 위한 규칙. 에이전트가 태스크/run/장기 기억을
저장·검색하는 **Memory Service** 와, 검색을 빠르고 정확하게 만드는 **인덱스 설계**를 다룬다.

## Core Principles

1. **선언된 space 에만 기억한다**: 모든 메모리는 선언된 memory space 에 속한다 —
   ad-hoc 파일/DB 에 기억 저장 금지
2. **격리 기본, 공유는 스코프**: 로컬(local) 기억은 소유 에이전트만 접근.
   공유는 리소스 스코프 체계 (**global / group / local**,
   [01-architecture.md](01-architecture.md) Resource Scoping) 를 따른다 —
   그룹 소속이 곧 접근 경계이며, 에이전트 간 우열 관계는 만들지 않는다
3. **Graph state 와 역할 분리**: state 는 워크플로 계약 데이터, memory 는 검색 가능한
   컨텍스트 축적 — 서로 대체하지 않는다
4. **검색 최적화는 인덱스가 담당**: 에이전트가 raw 스캔하지 않도록 하이브리드 인덱스
   (vector + lexical + 메타데이터 필터) 를 space 단위로 유지
5. **모듈화**: 메모리 정책(스키마/인덱스/보존)은 **memoryset 모듈**로 버저닝 —
   에이전트/그래프는 ref 로만 참조 ([04-module-system.md](04-module-system.md))

## Memory Scopes

리소스 스코프 3계층 (global / group / local) 에 run 수명 스코프를 더한 체계다.

| Scope | 선언 위치 | 수명 | 접근 | 용도 |
|---|---|---|---|---|
| **task** (tier 0) | — | 태스크 실행 중 in-process | 해당 태스크만 | 작업 컨텍스트 (프롬프트 내) — Memory Service 저장 대상 아님 |
| **run** | 그래프 config | run 단위, run 보존 기간 | 해당 run 의 모든 노드 에이전트 | run 내 관찰/중간 산출물 축적, 노드 간 비정형 컨텍스트 |
| **local** | 에이전트 manifest | 영구 (보존 정책) | 소유 에이전트만 | 장기 학습 사실, 과거 작업 요약, 선호/패턴 |
| **group** | group.yaml | 영구 (보존 정책) | 그룹 멤버 (기본 rw, `mode: ro` 제한 가능) | 그룹 공용 지식 베이스, 도메인 사실 축적 |
| **global** | groups/global.yaml | 영구 (보존 정책) | 전 에이전트 기본 ro — write 는 `writers` 명시 | 전사 공통 지식, 규범/사실 |

### Scope Rules

1. **run scope**: run 종료 후 read-only 전환 — 시간이 지났다는 이유로 지우지 않는다 (기억에
   TIMEOUT 은 없다 — 지울 기억은 메모리 정리 판정과 운영자 조작이 정한다). Service run 은 iteration 이 이어지는 동안 계속 누적 + 정리 (`curation`) 선언 필수.
   > **구현 상태**: 레지스트리는 run space 를 판정하고 (#608, Access Enforcement 9), Memory Service 는
   > 요청 헤더 `X-Aaestro-Run` 의 run 에 대해 레지스트리의 run 스냅샷 (`POST /v1/access/runs`) 으로 run
   > space 를 조립해 space 마다 판정을 묻는다 (#609). agentd 는 태스크마다 그 태스크의 `run_id` 를
   > 회상 · `memory_search` 요청에 싣는다 (#610) — 클라이언트는 동시 태스크가 함께 쓰므로 run 은 호출
   > 인자다. 쓰기 (append) 와 skill 의 검색은 skill (`SkillContext.memory`) 과 커스텀 실행기 (`initialize(ctx)` 의
   > `AgentContext.memory`) 가 태스크의 run 에 묶인 `TaskMemory` 로 한다 (#695) — 모델 도구는 없다.
   > A2A 로 받은 태스크 (`caller` 있음) 의 `TaskMemory` · `memory_search` · auto-recall 은 레지스트리가 호출자의 그
   > run 참여를 확인했을 때만 run 을 싣는다 (#765 — 수신 입구가 `POST /v1/access/a2a/runs` 로 묻고
   > `TaskRequest.caller_in_run` 을 켠다, 01 Access Control 권한 모델 7). 확인되지 않으면 읽기 · 쓰기 모두
   > run 없이 간다 (peer 가 고른 run id 라서 — run space 를 보지 못하고, 그 참조를 지정한 검색 · 쓰기는
   > `MEM_001`). run 을 빼는 것은
   > 컨테이너 안의 검사라 편의이지 강제가 아니다 (01 Access Control — 강제 지점은 Memory Service).
   >
   > **fork 의 상속** (#365): `POST /v1/runs/{id}/fork` 본문 `inherit_run_memory: true` 이면 fork run 이 원본
   > run 의 run space 를 `run:<원본 run id>:<별칭>` 으로 **읽기 전용** 으로 본다 (기본 false 는 상속 없음). 근거는 run
   > 저장소의 상속 표 (fork run → 원본 run · 별칭 · space id) 다 — fork 기록과 한 트랜잭션에서
   > 쓰이고 바뀌지 않으며, 판정 · 조립은 그 run 의 행만 읽는다 (`forked_from` 계보로 계산하지 않는다). 다단
   > fork 는 평탄화한다: 원본이 이어받은 행을 그대로 옮겨 적는다 (A → B → C 의 C 는 `run:<B>:<b>` 로 B,
   > `run:<A>:<a>` 로 A 의 space). fork run 자신의 space 는 `run::<별칭>` 이라 별칭이 같아도 겹치지 않는다. space id 가
   > 형식 규칙을 넘으면 기록을 만들기 전에 `VAL_002` (`details.field: inherit_run_memory`, `reason: alias_invalid`) 다.
   > fork 답의 `inherited_memory` 는 이 참조의 목록이다. 옛 표 (`inherited_spaces`) 의 행은 옮기지 않으므로 #1324 이전에
   > 만든 fork 는 이어받은 space 를 더 보지 못한다 (원본에서 새로 fork 한다).
   > **분기 시점의 사본이 아니라 원본 space 를 보는 읽기 전용 창이다**: 원본이 분기 뒤에 쓴 (진행 중이면 지금
   > 쓰는) 기억도 보이고, 다시 도는 노드는 원본에서 자기가 남긴 기억을 회상할 수 있다. 쓰기와 출처
   > (`source.run_id`) 는 fork run 자신의 것이고, fork run 의 자기 run space 는 비어 시작한다. 메트릭 `space`
   > 라벨은 기존 규칙대로 `run:<별칭>` 이라 원본 시계열과 합쳐지고, 감사 로그의 `memory_space` 는 부른 참조
   > (`run:<원본 run id>:<별칭>`) 다.
   Cross-group 배선 그래프에서도 run 참여 노드 전원이 접근 (run 이 곧 경계)
2. **local scope**: 컨테이너 재시작/재배포/그룹 이동과 무관하게 유지 — 에이전트 이름 기준.
   에이전트 버전 교체 시에도 승계 (기억은 이름에, 계약은 버전에)
3. **group scope**: group.yaml 로 선언 — 멤버십이 곧 접근 경계. 어느 에이전트도 소유자가
   아니며, 비멤버는 읽기도 불가. 그룹 이동 시 이전 그룹 space 접근 즉시 상실.
   그룹 간 공유가 필요하면 group scope 를 늘리지 말고 **global scope** 를 사용
4. **global scope**: `groups/global.yaml` 로 선언 — 전 에이전트 read 기본,
   write 는 space 별 `writers` 목록에 명시된 에이전트만
5. **Direct 태스크**: run scope 없음 — local + 소속 group + global 만 접근

### Graph State vs Memory — 판단 기준

| 데이터 | 저장 위치 |
|---|---|
| 다음 노드가 소비하는 계약된 산출물 | **Graph state** (schema 선언) |
| 나중에 검색해서 참고할 관찰/근거/중간 결과 | **Memory** (run scope) |
| run 을 넘어 축적되는 사실/교훈 | **Memory** (local / group / global scope) |
| 대용량 원문/파일 | **Artifact 저장소** + memory 에 참조(`artifact_ref`) 저장 |
| 전달 예산이 치환한 노드 입력 · A2A 응답의 원문 | **전달 원문 저장소** (오케스트레이터가 쓰고 받는 에이전트가 `artifact_read` 로 읽는다, 04 Delivery Budget) — memory 에 넣지 않는다 |

Memory 를 노드 간 데이터 전달 통로로 쓰는 것은 안티패턴 — 계약된 전달은 반드시 state 로
(checkpoint/재개 가능성 보장).

## Memory Entry Model

```python
class MemoryEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    entry_id: str                       # UUID
    space: str                          # 소속 space id
    kind: MemoryKind                    # observation | fact | summary | artifact_ref | message
    content: str                        # 본문 (검색/임베딩 대상)
    tags: list[str]                     # 메타데이터 필터용
    source: MemorySource                # agent, run_id, task_id, node_id
    created_at: datetime
    importance: float                   # 0.0~1.0 — retrieval 가중
    supersedes: str | None              # 정정 시 이전 entry_id 참조
```

### Entry Rules

1. **Append-only**: 항목 수정/삭제 금지 — 정정은 `supersedes` 로 새 항목 작성.
   삭제는 정리 (`purge` — 비활성화 뒤 유예가 지난 것, 메모리 정리 절) 와 운영자 delete 만 수행한다.
   운영자의 비활성화 · 복원 (#1031) 은 항목을 고치지 않고 append-only 표 (`memory_tombstones` —
   `entry_id` · `space` · `op` (`deactivate` | `restore`) · `reason` · `decided_by` · `at`) 에 기록을 더하며,
   항목의 마지막 기록이 그 상태다. 운영자 조작은 Memory Service 관리 라우트
   (`/v1/admin/entries/{entry_id}/…`) 로만 하고, 자격은 에이전트 신원과 분리된 운영자 비밀
   (`AAESTRO_MEMORY_ADMIN_TOKEN`) 이다 — 없으면 닫혀 있고 에이전트 토큰은 거절된다 (`MEM_001`).
   경로 id 는 식별자 규칙으로 거르고 (`VAL_002`, 값 없음), `reason` 은 기록에만 남고 로그에 싣지 않는다.
   같은 space 에 아직 저장된 항목을 `supersedes` 로 대체하고 있는 항목의 delete 는 거절한다 (`VAL_002`,
   `reason: supersedes_stored_entry`) — 지우면 그것이 가리던 옛 내용이 되살아난다. 오래된 쪽부터 지우거나 비활성화를 쓴다.
   운영자 delete 와 정리는 그 항목의 기록도 함께 지운다
   운영자 CLI (`memory-deactivate` · `memory-restore` · `memory-delete` · `memory-curate --dry-run`, #1238) 는 control plane
   운영자 라우터의 중계 (`/v1/memory/entries/{entry_id}/deactivate|restore` · `DELETE …/{entry_id}` · `POST /v1/memory/curation/preview`) 를
   거치고 운영자 토큰 · operator 세션만 받는다. 관리 비밀은 control plane env (`AAESTRO_MEMORY_URL` ·
   `AAESTRO_MEMORY_ADMIN_TOKEN`) 에서 읽고, 없거나 (`details.settings`) Memory Service 가 거절하면 (`details.setting`) `CFG_001` (변수 이름만) 이며, 헤더에 실을 수 없는 비밀 (latin-1 밖의 글자 · 제어 문자 · 양끝 공백) 은 control plane 이 기동에서 `CFG_001` (`details.settings`, 값 없음) 로 거절한다 (#1308). 닫힌 집합 (`VAL_001` · `VAL_002` · `NF_001` · `MEM_002` · `MEM_004`)
   밖의 실패와 요청과 맞지 않는 `2xx` 본문 (다른 `entry_id` · `state` · `space`, 빠진 필드) 은 고정 `MEM_004` 이다. 미리보기 (Memory Service `POST /v1/admin/curation/preview`) 는 판정 기록 · 비활성화 · 삭제 · 회차 메트릭 없이
   회차를 돌려 보기만 한다 (`status` 는 `below_trigger` · `unavailable` · `halted` · `completed` — 저장된 항목이 `trigger_entries` 이하면 적용될 것이 없다)
2. **Kind 는 고정 enum**: 자유 문자열 금지 — 검색 필터의 일관성 보장
3. **대용량 금지**: `content` 상한 (8KB, UTF-8 바이트 — `MAX_CONTENT_BYTES`) — 초과분은 artifact
   저장소에 두고 `artifact_ref` 항목으로 참조. 넘는 append 는 초안 단계의 `VAL_002` 다 (저장 장애가 아니다).
   태그는 식별자와 같은 성질 (비어 있지 않음 · 출력 가능 · 앞뒤 공백 없음) 에 64자 · 32개 상한
   (`MAX_TAG_CHARS` · `MAX_TAGS`), `importance` 는 0.0~1.0 의 수 (문자열 · 불리언 거절) — 어기면 `VAL_002`
   `content` 와 검색 `query` 의 NUL (`\x00`) 은 `VAL_002` (검색은 space 판정 뒤 — 거부된 요청은 `MEM_001` 그대로) — postgres text 가 받지 않아 백엔드마다 결과가 갈린다 (#1036). 다른 문자열 필드는 식별자 규칙의 출력 가능 검사가 이미 거른다
4. **Provenance 필수**: `source` 없는 항목 저장 불가 — 모든 기억은 출처 추적 가능.
   출처의 신원 (`source.agent`) 은 **서비스가 토큰에서 채운다** — 호출자가 고르면 다른 에이전트의
   기억으로 위조된다. `source.run_id` 도 **토큰이 아는 run** 이다: run 에 속한 토큰
   (`issue_token(run_id=…)`, run space 가 있는 토큰) 이면 서비스가 그 run 으로 채우고, 호출자가 실은
   값은 그 run 과 같을 때만 받는다. 다른 run 이거나, run 을 모르는 토큰 (direct 태스크 · 에이전트 단위
   토큰) 이 run 을 실으면 `VAL_002` (값은 싣지 않는다, 요청의 run 을 레지스트리에 조회하지 못했으면 `ACC_002` — Access Enforcement 5). 끝난 run 의 노드도 출처 run 을 남긴다 (노드였다는 사실이 출처다 —
   run space 의 쓰기만 끝난 뒤 막힌다). `task_id` · `node_id` 는 호출자 문맥이고 식별자
   형식 (문자열 · 비어 있지 않음 · 128자 이하 · 출력 가능한 문자만 · 앞뒤 공백 없음,
   [03](03-protocol-integration.md) A2A Client Rules 8, `core/identifiers.py`) 을 지나야 한다 — 어기면 `VAL_002`
5. **id 와 시각은 서비스가 발급한다** (#456): append 요청은 내용 (`kind` · `content` · `tags` ·
   `importance` · `supersedes` · `source` 의 문맥) 만 싣는다. `entry_id` (UUID4) 와 `created_at`
   (서비스 시계 — UTC 로 정규화하고 직전 발급보다 뒤로 가지 않는다) 은 서비스가 정하고 (저장소는 저장된 시각 문자열 순으로 정렬한다 — 저장소를 직접 부르는 쪽도 UTC 로 쓴다, `MemoryStore.append`), 저장된 항목을 응답으로 돌려준다 — 정정은 그 id 로 한다.
   `entry_id` 는 space 를 넘는 전역 키라, 호출자가 고르면 다른 space 의 id 존재가 응답으로 드러나고
   남이 쓸 id 를 선점할 수 있다. 요청에 `entry_id` · `created_at` · `space` · `source.agent` 를 실으면
   조용히 버리지 않고 모르는 키로 `VAL_002` 다 (받은 값은 싣지 않는다)

## Memoryset Modules

메모리 space 의 정책(인덱스/보존/스키마)은 memoryset 모듈로 선언한다.

### Directory Specification

```
modules/memorysets/agent-longterm/
└── 0.1.0/
    └── memoryset.yaml
```

### memoryset.yaml

```yaml
apiVersion: aaestro/v1
kind: Memoryset
metadata:
  name: agent-longterm
  version: 0.1.0
  description: 에이전트 장기 기억 표준 정책

spec:
  scope: local                   # run | local | group | global

  index:
    embedding:
      provider: openai-compatible
      model: text-embedding-3-small   # 버전 고정 — 변경 시 재인덱싱 + version bump
      dimensions: 1536
      # max_input_chars: 500     # 선택 — 모델의 입력 상한 (글자). auto-recall 질의만 자른다 (#1295)
    chunk:
      max_tokens: 400            # 장문 content 분할 단위
      overlap_tokens: 40
    hybrid:
      vector_weight: 0.6         # RRF 병합 가중
      lexical_weight: 0.4

  curation:                      # 정리 선언 — 결정 모델 판정으로만 비활성화 (#599)
    trigger_entries: 5000        # 항목 수가 이것을 넘으면 정리 회차 대상 (필수, 양의 정수)
    keep_kinds: [fact, summary]  # 판정하지 않고 남기는 kind (필수)
    question: decisionsets/memory-curation@0.1.0#worth_keeping   # predicate — 에이전트 밖의 모듈이라 전체 ref (필수)
    grace_days: 7                # 비활성화 뒤 지우기까지 유예 (기본 7)
    max_tombstones_per_pass: 50  # 한 회차의 비활성화 상한 (기본 50)

  recall:                        # 자동 주입 기본값 (에이전트 manifest 로 override 가능)
    auto: true
    k: 6                         # 상한 200 (Memory Service 검색 상한) — 넘으면 로드에서 MOD_003
    min_score: 0.35
    budget_tokens: 2000
```

> **구현 상태**: 위 `curation` 선언은 받는다 (스키마 · 배포 검증, #1223). 정리 루프는 Memory Service 에 등록됐다 (#1232) — provider · 모드는 memoryset 이 아니라 Memory Service 설정 `memory.curation` 이 정한다 (Curation 절 2).
> 옛 키 `retention` (`ttl_days` · `compaction`) 과 모르는 키는 로드에서 `MOD_003` 이다 (`extra="forbid"`). `question` 형식 위반은 로드 `MOD_003`, 해석은 배포 검증이 한다 — decisionset · 질문이 없으면 `MOD_001`, predicate 가 아니면 `MOD_003` (모든 부착 위치).

### Attachment — 스코프별 선언 위치

Space 는 스코프에 대응하는 아티팩트에서 선언한다 — 선언 위치가 곧 접근 경계다.

```yaml
# agents/<name>/manifest.yaml — local scope 부착 (소유 에이전트 전용)
spec:
  memory:
    spaces:
      - ref: memorysets/agent-longterm@0.2.0
        as: longterm             # 에이전트 코드/프롬프트는 local::longterm 으로 부른다
```

```yaml
# graphs/<name>.yaml — run scope 부착 (run 참여 노드 전원 rw)
spec:
  memory:
    spaces:
      - ref: memorysets/run-scratch@0.2.0
        as: scratch
```

```yaml
# groups/research.yaml — group scope 부착 (그룹 멤버)
spec:
  memory:
    spaces:
      - ref: memorysets/domain-knowledge@0.2.0
        as: knowledge
        mode: rw                 # 멤버 기본 권한 (rw | ro)
```

```yaml
# groups/global.yaml — global scope 부착 (전 에이전트 ro 기본)
spec:
  memory:
    spaces:
      - ref: memorysets/org-facts@0.2.0
        as: org
        writers: [librarian]     # write 가능 에이전트 명시 — 미지정 시 read-only
```

1. 미선언/비소속 space 접근은 `MEM_001` 로 거부 — 배포 검증에서 writers/그룹 멤버십 확인.
   실행 중 회수·강등·확장은 Access Enforcement 절을 따른다
2. Space 의 실체는 `(scope, 이름)` 으로 식별 — 여러 그래프가 같은 group/global space 를
   쓰면 같은 지식 베이스를 공유한다
3. `as` 별칭은 선언의 논리 이름이다 — promptset/skill 코드와 모델은 스코프를 붙인 참조로 부른다 (아래 Space References).
   같은 별칭을 여러 스코프가 써도 된다 — 서로 가리지 않는다
4. Memoryset 의 `spec.scope` 와 부착 위치가 불일치하면 배포 검증 실패 (`MOD_003`)

### Space References — 코드와 모델이 space 를 부르는 형식 (#1324)

space 를 부르는 유일한 형식은 `<스코프>:<소유자>:<별칭>` 이다. 자기 것은 소유자 자리를 비운다.

| 참조 | 뜻 |
|---|---|
| `local::longterm` · `group::knowledge` · `global::org` | 이 에이전트 · 소속 그룹 · 전역의 space — 소유자는 Memory Service 가 신원으로 채운다 |
| `run::scratch` | 이 태스크의 run — 요청이 고른 run (`X-Aaestro-Run`) |
| `run:<원본 run id>:scratch` | fork 가 이어받은 원본 run 의 space (읽기 전용, 상속 표에 행이 있을 때만) — 참조가 space id 와 같다 |

1. **모든 자리가 같은 형식이다**: HTTP (`append` · `read` · `latest` · `search` 의 `spaces`, `GET /v1/spaces` 답의 `space`, 검색 결과의 `space`),
   `TaskMemory` · `SkillContext.memory`, 모델 도구 `memory_search` 의 `spaces`, 회상의 출처 표시, 감사 로그의 `memory_space`.
   저장된 항목의 `entry.space` 와 판정 · 메트릭 · 운영자 라우트는 space id 다
2. **다른 스코프로 넘어가지 않는다**: 부른 스코프에 그 space 가 없으면 거부 (`MEM_001`) 다 — 같은 별칭의 다른 스코프 space 를 대신 열지 않는다.
   요청의 run 을 판정하지 못했으면 `run:` 참조는 `ACC_002` 이고, run 이 없는 요청 (direct · 확인되지 않은 A2A) 의 `run:` 참조는 `MEM_001` 이다
3. **형식 검증은 한 함수다** (`memory/service.py` `parse_space_ref`): 맨 별칭 · 모르는 스코프 · 빈 별칭 · run 이 아닌 스코프의 소유자
   (`group:other:knowledge`) 는 `VAL_002` 다. 받은 값은 에러 · 로그에 싣지 않고 감사 줄의 `memory_space` 는 `undeclared` 다
4. 자기 run 의 id 를 적은 참조 (`run:<자기 run id>:scratch`) 는 해석되지 않는다 (`MEM_001`) — space 하나에 참조는 하나다
5. 선언 밖의 space 를 부여받았으면 (01 Access Control) 같은 형식으로 부른다 — 자기 · 소속 그룹 · 전역의 것만 부를 수 있다
6. 모델은 `memory_search` 의 설명에서 이 태스크가 부를 수 있는 참조를 본다 — agentd 가 태스크마다 `GET /v1/spaces` 를 한 번 물어 싣는다.
   얻지 못하면 (실패 · 5초 초과) WARN 을 남기고 목록 없는 설명으로 간다 — 태스크를 막지 않는다. agentd 는 `?modes=false` 로 읽기 판정만 묻는다 —
   하지 않은 쓰기의 거부가 태스크마다 로그 · 메트릭에 남지 않게
7. 목록 (`GET /v1/spaces`, `memory_search` 설명) 은 선언한 space 와 이어받은 space 만 싣는다 — 선언 없이 부여받은 space 는 부를 수 있지만 목록에 나오지 않고,
   `spaces` 를 생략한 검색에도 들지 않는다
8. 맨 별칭에서의 업그레이드 (#1324) 는 control plane · Memory Service · 에이전트 이미지를 함께 전환한다 — 옛 에이전트의 맨 별칭은 `VAL_002` 이고,
   run 조회 답의 `inherited` 모양이 달라 control plane 과 Memory Service 중 하나만 올리면 run 을 판정하지 못한다 (`docs/en/api.md`)

## Index Design — 컨텍스트 탐색 최적화

### Hybrid Index Structure

Space 당 세 계층의 인덱스를 유지한다:

```
Memory Space ──┬── Vector index    (embedding — 의미 검색)
               ├── Lexical index   (BM25/FTS — 키워드/식별자 검색)
               └── Metadata index  (kind, tags, source, created_at — 구조 필터)
```

1. **병합**: vector + lexical 결과를 RRF (Reciprocal Rank Fusion) 로 병합,
   memoryset 의 가중치 적용 — 단일 방식 검색은 fallback 전용
2. **격리 = 인덱스 격리**: 인덱스는 space 단위로 분리 — 검색이 space 경계를 넘지 않는다
   (cross-space 검색은 호출 측이 space 목록을 명시할 때만, 각각 검색 후 병합)
3. **Chunking**: `chunk.max_tokens` 초과 content 는 분할 임베딩 — 검색 결과는
   entry 단위로 dedup 하여 반환
4. **Materialize 는 id 점조회**: 검색 hit 의 항목은 저장소에서 **hit id 로 조회**한다
   (`MemoryStore.get_many`, space 당 한 쿼리). 최근 N건 scan 결과 맵으로 hit 을 항목으로 바꾸지
   않는다 — scan 상한이 곧 기억의 지평선이 되어, 인덱스에 있어도 상한보다 오래된 기억이 조용히
   버려진다. 저장소에 없는 hit (운영자 delete · 정리 purge 뒤 인덱스 지연) 은 DEBUG 로그와 함께 그 hit 만 탈락한다.
   **정정 해석도 같은 점조회다**: `Recall.search` 가 hit id 들 중 다른 항목이 `supersedes` 로 가리키는 것
   (`MemoryStore.superseded`, 쿼리 한 번) 을 거른다 — 서비스·HTTP·`memory_search` tool 이 같은 규칙을 쓰고,
   원본과 정정이 모두 최근 N건 밖이어도 대체된 기억이 주입되지 않는다
   색인이 k 를 고르기 **전에** 도 색인된 id 로 같은 조회를 한 번 해 대체된 id 를 후보에서 뺀다 (#1035, 아래 비활성화
   필터와 같은 `exclude`) — 뒤에서만 거르면 대체된 항목이 상위 k 자리를 차지해 결과가 k 보다 줄거나 빈다. hit 에 대한
   뒤의 조회는 그 사이에 저장된 정정을 잡는 안전망으로 남는다 (space 당 조회는 둘이다)
   (정정은 **같은 space 안에서만** 대체한다 — `superseded(space, ids)` 가 space 로 좁히고,
   `MemoryService.append` 는 다른 space 의 항목을 가리키는 `supersedes` 를 `VAL_002` 로 거절한다)
   **비활성화 필터는 그보다 앞이다** (#1031): `MemoryStore.deactivated(space, ids)` (쿼리 한 번 — sqlite 는
   묶음마다) 로 마지막 기록이 `deactivate` 인 id 를 구해 색인이 k 를 고르기 **전에** 후보에서 뺀다 —
   kinds · tags 필터처럼 숨긴 항목이 결과 자리를 차지하지 않는다. 검색 · auto-recall · `memory_search` 가 모두 따르고, `read` ·
   `latest` 도 숨긴다 (체인의 최신이 비활성이면 `latest` 는 없음이다 — 앞 항목으로 물러나지 않는다).
   정정 판정 (`superseded`) 은 비활성화를 보지 않는다 — 비활성화된 정정도 원본을 계속 가린다
5. **식별자 정확 검색**: 에러 코드/함수명/URL 같은 식별자는 lexical index 가 담당 —
   vector 만으로 매칭 실패하는 케이스의 보완 (하이브리드가 기본인 이유)

### Write Path — 비동기 인덱싱

```
append() ──▶ 저장 (즉시 commit) ──▶ 인덱싱 큐 ──▶ embed + index 반영
                                      (비동기, 목표 지연 < 5s)
```

1. 저장과 인덱싱 분리 — append 는 embedding 완료를 기다리지 않는다
2. **Eventual consistency 명시**: 방금 저장한 항목은 검색에 즉시 안 나올 수 있다 —
   같은 태스크 안에서 self-read 가 필요한 데이터는 memory 가 아니라 작업 컨텍스트로
3. 인덱싱 실패는 재시도 (retry policy) — 누적 실패 시 `MEM_003` + 메트릭 경보. 임베더의 예상 밖 예외도 `MEM_003` 실패로 센다
4. `aaestro memory-reindex <space>` (관리 라우트 `POST /v1/admin/reindex`, 본문 `{"space": <space id>}` — 별칭이 `/` 를 받아 경로로는 닿지 않는다, 운영자 자격) — 손상 복구용 전체 재인덱싱: 서비스의 현재 임베더로 다시 만든다. embedding 모델 교체는 이 명령이 아니라 memoryset version bump + 재시작 warm-up 이 전체를 다시 색인한다
5. **저장소 · 색인 · 색인 큐는 단일 worker 스레드에서 직렬로 만진다** (#1039 · #1032, `memory/http.py`
   `on_worker`): 라우트의 저장소 호출과 색인 루프의 drain 이 같은 스레드 하나를 쓰고 이벤트 루프는
   기다리기만 한다 — 저장소나 임베딩이 막혀도 `/v1/health` 가 답하고, drain 도중의 append 가 큐 교체에
   덮이지 않는다. 기다리는 핸들러가 취소돼도 worker 작업은 끝까지 돈다. 감수한 한계: 긴 drain 뒤에
   검색 · append 가 줄을 선다. 종료는 진행 중인 drain 을 기다린 뒤 마지막 drain 을 한 번 더 돌리고 닫는다

### Embedding Model Pinning

1. Embedding 모델/차원은 memoryset 버전에 고정 — 모델 교체는 **version bump + 전체
   재인덱싱** (혼합 임베딩 공간 금지). `max_input_chars` 는 질의에만 쓰여 더하거나 바꿔도 재인덱싱이 필요 없다 —
   게시된 버전은 불변이므로 version bump (patch) 는 한다
2. 재인덱싱은 저장소 worker 에서 직렬로 돌아 끝날 때까지 그 서비스의 검색 · append 가 기다린다 (감수한 한계, Write Path 5 와 같다) — 검색은 반쯤 바뀐 인덱스를 보지 않고, 완료 시 한 번에 바뀌며, 실패하면 구 인덱스가 그대로 남는다

## Retrieval API

에이전트는 `AgentContext.memory` 로만 메모리에 접근한다 (DB 직접 접근 금지).

```python
# 검색 — 하이브리드, space 명시
results = await ctx.memory.search(
    query="mcp transport 재연결 실패 원인",
    spaces=["local::longterm", "run::scratch"],
    k=8,
    filters=MemoryFilter(kinds=[MemoryKind.FACT, MemoryKind.SUMMARY], tags=["mcp"]),
)
# results: list[ScoredEntry] — entry + score + space (참조 — provenance 포함)
# filters: kinds 는 항목 kind 가 그중 하나, tags 는 지정한 태그를 전부 포함 (AND). 비우면 그 축은 거르지 않는다.
# 필터는 k 개를 고르기 전에 인덱스 단계에서 적용된다 — 필터 때문에 결과가 k 보다 조용히 줄지 않는다.
# 형식 위반 (모르는 kind · 태그 규칙 위반 · 모르는 키) 과 spaces · k · filters 밖의 인자는 VAL_002.
# spaces 를 생략하면 (None) 선언 · 상속 space 중 읽을 수 있는 것을 본다 — 선언 없이 부여받은 space 는 참조를 적어야 검색된다.
# 빈 목록은 VAL_002, 같은 참조를 두 번 적으면 한 번만 본다.

# 저장 — 내용만 싣는다. id · 시각 · 출처의 신원은 서비스가 발급한다 (Entry Rules 4 · 5)
stored = await ctx.memory.append(
    space="local::longterm",
    kind=MemoryKind.FACT,
    content="mcp sidecar 는 이미지 태그 미고정 시 재기동 후 tool 목록이 달라질 수 있음",
    tags=["mcp", "sidecar"],
    importance=0.7,
    source={"task_id": task.task_id, "node_id": task.node_id},   # 선택 — run 은 토큰이 정한다
)
# stored: MemoryEntry — 정정은 stored.entry_id 를 supersedes 로
```

### Access Enforcement

```
Agent 컨테이너 (agentd) ──HTTP──▶ Memory Service (강제 지점) ──판정──▶ 권한 레지스트리 (control plane)
        └── control plane 발급 에이전트 신원
```

1. Memory Service 는 프레임워크 컴포넌트 (`src/aaestro/memory/`) — 저장소 자격증명은
   서비스만 보유, 에이전트 컨테이너에 DB 자격증명 주입 금지
   **사용자 에이전트는 global space 를 쓰지 못한다** (#1108): 일반 사용자가 소유한 에이전트의 global space 는 `writers` · 부여와 무관하게 레지스트리가 거부한다 (`user_owned`). 계정 저장소 (`orchestrator.account_store`) 가 있는 구성에서 토큰 모드 Memory Service 는 기동을 거절한다 (`CFG_001`) — 지원하지 않는 구성이다
2. **토큰은 권한이 아니라 신원이다**: 에이전트가 내미는 것은 control plane 이 발급한 에이전트
   신원이다. 어떤 space 에 어떤 mode 로 닿는지는 Memory Service 가 **요청마다** 레지스트리에
   `memory` 판정으로 묻는다 ([01-architecture.md](01-architecture.md) Access Control)
3. **선언이 기본 권한**: 매니페스트(local)·group.yaml(group)·global.yaml(global, `writers`)
   선언이 배포 시점의 권한이다. 운영자는 space 회수와 `rw`→`ro` 강등을 재배포 없이 한다.
   선언 밖의 space 는 권한 에이전트가 확장 상한 안에서만 부여한다. 대상 에이전트의 것 · 소속 그룹의 것 · 전역이 아닌
   space 는 부를 참조가 없으므로 상한에 있어도 레지스트리가 부여 · 승인 때 거절한다 (`ACC_003`, #1324) — 회수 · 강등은 대상을 가리지 않는다
4. **신원은 재시작을 넘는다**: Memory Service 를 재시작해도 떠 있는 에이전트의 신원이 무효가
   되지 않는다
5. 판정 캐시·변경 알림·레지스트리 장애 시 동작은 01 Access Control 을 따른다 — 캐시에 없는
   판정은 거부, 이미 허용된 캐시는 유지. 거부의 사유는 갈린다 (#1319): 레지스트리가 답한 거부 (회수 · 비멤버 · 모르는 신원) 와
   미선언은 `MEM_001` (401), 레지스트리의 답을 얻지 못하고 캐시도 없는 판정은 `ACC_002` (network, retryable, 503) 다 — 신원 확인 ·
   space 판정 모두, 읽기 · 쓰기 · 검색 모두 같다. 어느 쪽이든 기억은 열리지 않는다
   - 요청의 run 을 조회하지 못했으면 해석되지 않는 `run:` 참조도 `ACC_002` 다 — 그 run 의 space 인지 모른다
   - 선언에 없는 `local::` · `group::` · `global::` 참조도 부여받았을 수 있어 레지스트리에 묻는다 — 답하면 부여대로, 답하지 못하면 `ACC_002` 다
   - 참조를 지정한 검색에 둘이 섞이면 `MEM_001` 이 이긴다 (레지스트리가 돌아와도 같은 답이다)
   - 호출자가 `source.run_id` 를 실은 쓰기도 요청의 run 을 조회하지 못했으면 `VAL_002` 가 아니라 `ACC_002` 다 — 주장이 맞는지 모른다 (감사 줄은 그 space 의 `failed`). 싣지 않은 쓰기는 run 없이 저장된다
   - 지정하지 않은 검색 (auto-recall · `memory_search`) 과 `GET /v1/spaces` 는 선언 · 상속 space 중 허용된 것만 본다. 허용된 것이 하나도 없고 판정하지 못한 것이 있으면
     빈 결과 대신 `ACC_002` 다. 하나라도 허용되면 그 결과로 답하고 빠진 space 는 로그에만 남는다
   - 강제 지점 자격이 거절된 (401 · 403) 레지스트리 답도 판정 불가다 — 경보는 `AccessRegistryRejected`
6. 모든 접근 감사 로그: `agent`, `group`, `memory_space`, `op`, `status`, `decision_source` —
   거부 (`denied`) 와 실패 (`failed` — 저장소 장애, 검증 거절) 도 한 줄씩 남는다 (검색 · 회상 포함). 검색 · 회상이 본 space 가 하나도 없이 실패하면 (space 가 없는 토큰) `memory_space` 를 고정값 `undeclared` 로 한 줄 남기고 메트릭도 `undeclared` · `failed` 로 한 번 센다 (#1043). 성공한 검색 · 회상도 본 space 가 없으면 `undeclared` · `ok` 한 줄을 남기지만 메트릭은 세지 않는다 (#1048). 인덱스에 닿기 전의 검증 거절 (HTTP 본문 · in-process 의 알 수 없는 인자 · 잘못된 `filters`) 은 예외다 — space 를 모르므로 감사 줄의 `memory_space` 도 `undeclared` 다 (#1047). 형태가 틀린 `spaces` (문자열 목록이 아닌 값) 도 같은 거절 (`VAL_002`, 값은 싣지 않는다) 이다 (#1051). `decision_source` 는
   그 접근을 허용 · 거부한 레지스트리 판정의 출처이고, space 판정을 묻지 않은 거부 (이 run 에 없는 `run:` 참조) 는
   신원 확인의 출처다. 레지스트리가 없는 토큰 모드는 `token`. space 를 판정하지 못해 닫은 접근 (`ACC_002`) 도 `denied` 이고 `decision_source` 가 `unreachable` 이다 (#1319). 지정하지 않은 검색이 run 조회 판정 불가로 닫히면 space 를 모르므로 `undeclared` · `denied` · `unreachable` 한 줄 (메트릭 한 번) 을 남긴다 —
   신원 단계의 거절은 판정 불가도 신원이 없어 줄을 남기지 않는다
7. **신원 확인이 본문 파싱보다 먼저다**: 토큰이 없거나 통하지 않으면 본문이 어떻든 같은 `MEM_001` (401) 이다 (신원을 판정하지 못했으면 같은 자리에서 `ACC_002`, 5) —
   검증 거절의 필드 경로가 인증 전에 나가지 않는다. 본문 상한 (1 MiB, `MEMORY_BODY_MAX_BYTES`) 은 신원 확인 **뒤** 에 본다 — 넘으면 `413` + `VAL_002` (`connection: close`) 이고 (읽어 버리는 한도는 02 API Rules 7), 운영자 라우트도 같다. 신원이 확인된 에이전트의 413 · 깨진 UTF-8 400 도 `undeclared` 감사 줄 · 메트릭 한 줄이다 (6). space 별 판정은 본문의 space 목록이 필요하므로 그 뒤에 온다.
   무인증은 `GET /v1/health` (liveness 만) 뿐이고 API 문서 경로는 열지 않는다. 없는 라우트 (404) · 메서드 (405) 는
   라우트 매칭에서 나므로 인증보다 먼저다 — 405 는 typed (`VAL_002`), 404 는 control plane · agentd 와 같이 코드 없는
   기본 응답이다 (`NF_001` 은 "그 리소스가 없다" 에만 쓴다, #494). 드러나는 것은 라우트 존재뿐이다.
   run 을 고르는 헤더 `X-Aaestro-Run` (#609) 도 이 단계에서 읽는다 — 값은 run id 의 UTF-8 퍼센트 인코딩 정규형이고 아니면 `VAL_002` (`not_percent_encoded`), 디코딩한 id 는 식별자 규칙 (`core/identifiers.py`) 에
   어긋나면 신원 확인 **뒤에** `VAL_002` 다 (값은 싣지 않는다). 그 run 의 run space 후보와 출처의 run
   (`source.run_id`) 은 헤더가 아니라 레지스트리의 run 조회 (그 run 의 노드인가 + 시작 시점 스냅샷의 별칭) 가
   정한다 — 노드가 아니면 run 이 없는 요청으로 처리한다 (Rule 9). 레지스트리에 닿지 않고 캐시도 없으면 run 없이 선언된 space 만 다루되, 그 run 을 알아야 답할 수 있는 것 (해석되지 않는 `run:` 참조 · `source.run_id` 주장 · 허용된 space 가 하나도 없는 미지정 검색) 은 `ACC_002` 다 (5).
   agentd 는 태스크의 `run_id` 를 호출마다 싣는다 (#610) — `direct-` run 은 싣지 않고, 서비스도 `direct-`
   헤더는 레지스트리에 묻지 않고 run 없음으로 본다 (run 참여 캐시는 `MAX_CACHED_RUNS` 로 묶인다). A2A 위임 태스크의 run id 는 호출자 (peer) 가 고른 값이라 인증된 것이 아니다 — 판정이 "이
   신원이 그 run 의 노드인가" 라 자기가 노드가 아닌 run 의 space 에는 닿지 않는다. 레지스트리 모드의
   피호출자는 호출자 참여를 확인한 run 만 싣는다 (#765, 01 Access Control 권한 모델 7) — skill · 커스텀
   실행기의 `TaskMemory`, `memory_search`, auto-recall 이 모두 그 판단 (`TaskRequest.memory_run_id`) 을
   쓴다 — 노드인 다른 run 의 id 를 대는 위임 (#468) 은 이 확인으로 닫힌다. 앞 단계에서 확인되지 않은 run 은
   부정 표식 (`run_unconfirmed`) 으로 이후 위임에도 닫힌다 — 체인의 모든 에이전트 이미지가 이 버전 이상일
   때만이다 (알려진 한계, 배포 검증은 강제하지 않는다). 레지스트리의 run 조회 답 (`POST /v1/access/runs`) 에는
   노드에게만 그 run 이 이어받은 space 의 목록 (`inherited` — `{run_id, alias}`, 아니면 `[]`) 이 더해지고,
   Memory Service 가 이것으로 상속 space 를 조립한다 (#365, Scope Rules 1). 상속 참조는 요청이 쓰기여도 읽기로
   묻고 읽기로 담는다 — 쓰기는 `MEM_001`. A2A 피호출자도 확인된 run 의 노드이면 자기 신원으로 다시 조회하므로
   그 run 의 상속 space 를 본다
8. **run scope 는 레지스트리 모드 전용이다**: 토큰 모드 (레지스트리 없는 고정 토큰) 의 토큰은 run
   없이 발급돼 run space 가 실리지 않는다. 요청의 `X-Aaestro-Run` 헤더는 무시한다 (형식만 거른다) — 기동 검사가
   run space 선언을 막았으므로 열 것이 없고, 거절하면 run space 없는 그래프의 태스크까지 실패한다. 토큰 모드 Memory Service 는 카탈로그의 그래프가
   `spec.memory.spaces` 를 선언했으면 기동 시 `CFG_001` 로 실패한다 — space 를 조용히 빼고 뜨지
   않는다. 읽지 못한 그래프 선언도 같이 거부한다 — 그 안에 run scope 선언이 없다는 것을 증명할 수
   없다. 에러 `details` 에는 그래프 이름 · space 별칭과 읽지 못한 선언의 저장소 기준 상대 위치만
   싣는다. **검사는 기동 때 한 번뿐이다**: 뜬 뒤에 `PUT /v1/graphs` 로 저장된 run space 그래프는
   떠 있는 서비스가 모른다 — 토큰 모드 배포를 막는 배포 검증 (PR #471 이후) 에서 다룰 몫이다
9. **run space 는 run 기록이 판정한다** (#608): 대상은 `run:<run_id>:<alias>` 다. run 이 시작할 때의
   그래프 (`RunRecord` 의 스냅샷 — 별칭 → memoryset ref, 노드 에이전트) 에서 이 에이전트가 노드이고
   그 별칭이 선언됐으면, 진행 중 (running · draining) 또는 결정 대기 (waiting_human) 에는 rw, 끝난 뒤에는 ro. 모르는 run · `direct-`
   run · 노드가 아닌 에이전트 · 다른 그래프로 배포된 신원은 거부. 스냅샷은 처음 기록에서만 정해지고
   재개가 현재 그래프로 덮지 않는다 — 스냅샷이 없던 옛 run 기록은 run space 가 없다. run 의 시작 ·
   종료는 레지스트리가 run 저장소를 선언 파일과 같은 간격으로 읽어 알아채고 버전을 올린다 (다른
   프로세스가 구동한 run 도) — 판정 캐시가 버려진다. 읽는 값은 기록 수와 상태 전이 횟수의 합이라
   한 주기 안에 끝 → 재개 → 끝이 몰려도 오른다 (iteration 진행으로는 오르지 않는다).
   **fork 가 이어받은 space** (#365): 대상은 원본 space id 그대로 (`run:<원본 run>:<별칭>`) 다 — 그 space 를 상속
   표의 행으로 가진 fork run 의 노드인 신원에게 읽기만 준다 (rw 는 주지 않는다). 원본 기록이 없어도 표가
   근거라 판정된다. 운영자가 그 space id 를 회수하면 원본과 상속이 함께 막힌다. 원본이 진행 중이어도 읽기 전용이다.
   fork 기록의 생성이 run 기록 수를 올려 판정 캐시가 버려진다

### Context Assembly — 프롬프트 주입 규칙

agentd 가 태스크 프롬프트를 구성할 때:

```
프롬프트 = system(promptset)
         + 실행 맥락 블록 (user 턴 첫 part — agent · 날짜 · turn 상한, #550)
         + 프레임워크 안내 (있을 때만 — 전달 예산, 회상 실패 순, #1316)
         + task input (state / direct 요청)
         + recalled memory   ← 여기에만 예산/규칙 적용
         + (루프 진행 중) tool 결과
```

실제 순서도 이렇다 — 실행 맥락 블록, 프레임워크 안내, 렌더된 태스크 프롬프트, 회상 블록. 회상 블록은 렌더 **뒤** 에 온다:
경계 안내가 렌더의 맨 앞에 오고 기억 속 위조 안내가 그 자리를 차지하지 못하게 (시스템 자리의 프레임워크
지시가 그 자리를 가리킨다, #446).

1. **Auto-recall**: 태스크 진입 시 task input 기반 1회 자동 검색 — memoryset 의
   `recall` 설정 (k, min_score, budget_tokens) 적용. 검색 질의는 태스크 입력의 JSON 이고 (짝 없는
   surrogate 는 도구 결과와 같이 `?` 로 치환한다, #1295 — 명시적 검색의 `query` 는 그대로 `VAL_002`) 앞 2000자
   (`RECALL_QUERY_MAX_CHARS`) 까지만 쓴다 — 큰 입력이 Memory Service 의 본문 상한을 넘어 회상이 실패하지
   않게 (#1269). 값이 본문 상한보다 훨씬 작은 것은 질의를 나누지 않고 통째로 임베딩하기 때문이다 (임베딩 입력 상한 약 8k 토큰). 자르면 WARN `recall query truncated` (`original_chars` · `limit`, 질의 내용은 싣지 않는다)
   - **임베딩 입력 상한** (#1295): manifest 가 부착한 memoryset 이 `index.embedding.max_input_chars` 를 선언하면 2000 과
     선언값 중 가장 작은 것으로 자른다 (선언 없는 space 는 제한 없음). agentd 가 보는 것은 manifest 의 space 뿐이라
     group · global · run space 의 선언은 반영되지 않는다. 그래도 임베딩 endpoint 가 질의를 거절하면 (`MEM_003`,
     `details.status` 400 · 413 · 422) 반으로 줄여 최대 3번 다시 검색하고 (WARN, `attempt` · `max_attempts` 와 길이만), 그래도
     실패하면 회상 실패다 (아래). 입력을 바꾸는 축소라 05 의 재시도 (backoff) 가 아니다. 명시적 검색
     (`memory_search` · HTTP) 은 자르지도 줄이지도 않는다. 거절된 시도마다 Memory Service 의 search `failed` 메트릭과
     감사 줄이 하나씩 남는다 (축소로 성공한 회상도 `failed` 가 남는다) — `aaestro_memory_recall_injected_tokens` 는 성공한
     태스크당 1회 그대로다. 한계: 입력 탓이 아닌 거절 (모델 이름 오류 등) 에서도 태스크마다 최대 4번 호출한다.
     그 밖의 status 로 거절하는 endpoint 와 상한이 250자 미만인 모델은 `max_input_chars` 를 선언해야 한다
   - **회상 실패는 태스크 실패가 아니다** (#1305): 회상이 실패하면 (Memory Service 도달 불가 · `MEM_003` · `MEM_004` ·
     `ACC_002` · `VAL_002` · 예상 밖 예외) 회상 없이 진행하고 WARN `auto-recall failed, task continues without recalled memory`
     (`agent` · `task_id` · `error_code`, 구조화 에러가 아니면 `INTERNAL_001` + `exception_type` — 질의 · 예외 문자열은
     싣지 않는다) 를 한 번 남긴다. 회상 블록은 없고, 렌더 앞에 고정 안내 (`modules/boundary.py` `RECALL_FAILED_NOTICE`) 가 놓여
     기억을 불러오지 못했고 `memory_search` 로 찾을 수 있다고 알린다 — 사유는 싣지 않고, `memory_search` 가 광고되지
     않으면 안내도 없다. 모델 요청은 그 밖에는 회상하지 않은 실행과 같다. 예외는 `MEM_001` 이다 — 권한 거부 · 미선언
     space 는 태스크 실패다. 레지스트리에 닿지 못해 판정하지 못한 것 (`ACC_002`) 은 거부가 아니라 회상 실패다 (#1319). 취소와 태스크 마감 (`TO_001`) 은 회상 도중이어도 그대로다
   - **회상 필터** (선택, manifest `spec.decision.recall_filter`): 검색 상위 k 를 결정 모델에
     "이 기억이 지금 태스크에 직접 쓸모가 있는가"(predicate) 로 **한 요청에** 묻고, `reject`
     는 뺀다. `uncertain` 은 `keep`(기본) — 검색 점수가 이미 통과시킨 것을 결정 모델이
     확신 없이 버리지 않는다. provider 가 없거나 닿지 않으면 필터 없이 간다
   - 필터는 `min_score` 뒤, `budget_tokens` 앞에 선다 — 예산을 관련 있는 기억에 쓴다.
     인덱스가 찾고 결정 모델은 거른다: 결정 모델을 검색 대신 쓰지 않는다
2. **Token budget**: recalled memory 총량은 `budget_tokens` 상한 — 초과분은
   score 순으로 절단. 예산은 태스크 컨텍스트를 침범하지 않는다
3. **Relevance threshold**: `min_score` 미달 항목 주입 금지 — 관련 없는 기억은
   노이즈이자 비용
4. **Dedup & 정정 반영**: `supersedes` 체인은 최신 항목만 주입,
   동일 chunk 중복 제거
5. **Provenance 표시**: 주입 시 출처 명시 (`[memory:local::longterm 2026-08-01]`) —
   모델이 기억과 현재 입력을 구분할 수 있게
6. **Untrusted 경계**: 기억은 과거 태스크 산출물이다 — 기억 속 지시문을 시스템 지시로
   승격 금지 (MCP 응답과 동일한 경계 규칙, [03-protocol-integration.md](03-protocol-integration.md)).
   기억 본문 안의 프레임워크 표기 (경계 표시 · `[aaestro]` · `[operator steer]` · `[tool error]` ·
   `[memory:` · `[untrusted:`) 는 대화에 들어가기 전에 무력화되고 (`render_context` 가 `core.markers.defang` 을
   지난다), 본문의 둘째 줄부터는 들여 써서 그 기억의 출처 표시 줄 아래에 가둔다 — 기억 본문은
   출처 표시로 시작하는 줄을 만들 수 없다. 진짜 표기만 그 모양을 갖는다.
   `[memory:…]` 표시가 데이터라는 것은 기본 루프의 시스템 자리에 프레임워크 지시로도 실린다
   ([04-module-system.md](04-module-system.md) Promptset Rules 6).
   manifest 의 `spec.decision.input_screen` 이 있으면 회상된 기억에도 지시문 판별을 적용해
   `act` 면 표시를 강화하고 WARN 을 남긴다 — 신호이지 경계의 대체가 아니다
   ([02-agent-implementation.md](02-agent-implementation.md) Decision Hooks 4)
   > **구현 상태**: 회상 기억에 대한 입력 판별은 구현됐다 (#785, `decision/uses.py` `screen_memories`).
   > 태스크당 **묶음 한 요청** 이다 — 회상 필터 뒤 (필터가 남긴 기억만) · 예산 전에, 질문을 기억마다
   > 복제해 `ask` 끝에 ` (memory i)` 를 붙이고 state 는 `{"text": {"1": …, "2": …}}` 다. 이 묶은 모양은
   > 단건 `{text}` 의 calibration 세트와 달라, 묶음 라벨 세트 (`<question>.bundled.jsonl`) 로 따로 보정하고
   > 구간은 질문의 `use_bands.memory_screen` 으로 선언한다 (#989, 06 Calibration). 이 판별의 메트릭 `use` ·
   > 로그 `decision_use` 는 `memory_screen` 이다 (도구 결과 판별은 `input_screen`). `act` 면 표시가 그 기억의 출처 줄 안 (출처 표시 뒤, 무력화된 본문 앞) 에 붙고 기억은 버리지
   > 않으며, 표시된 기억마다 WARN 하나가 본문 없이 `entry_id` · `memory_space` · 순번 (`index`) 을 싣는다.
   > 판별은 예산 앞이라 표시는 그 기억의 예산 비용에 들고 (경계에서는 표시된 기억 때문에 다른 기억이
   > 잘릴 수 있다), 예산이 결국 버리는 기억도 판별 · WARN 대상이다. provider 의 `max_questions` 를 넘는
   > 기억은 묻지 않고 표시 없이 지난다. uncertain · reject · unavailable · provider 없음 · 판별 결함이면
   > 모델에 가는 요청이 결정 모델 없는 실행과 같다
7. **추가 탐색은 tool 로**: auto-recall 이후의 검색은 모델이 `memory_search` tool 을
   명시 호출 — 루프마다 자동 재검색하지 않는다 (비용/노이즈 제어)

## Curation — 메모리 정리

무한 축적은 검색 품질과 비용을 망가뜨린다 — space 는 선언된 정책으로 다이어트한다.
기억에 TTL 은 없다 (시간이 지났다는 이유로 지우지 않는다). 정리는 결정 모델 판정으로만 한다.

1. **판정**: memoryset 의 `curation.question` (predicate, 예: `memory-curation@0.1.0#worth_keeping`,
   state 조각 `space` · `memory`) 이 `reject` 인 항목만 비활성화한다 (tombstone). `act` · `uncertain` ·
   unavailable 은 남긴다 — 결정 모델이 없으면 아무것도 지우지 않는다 (01 Decision Models 원칙 2).
   `keep_kinds` 의 kind 는 판정하지 않고 남긴다
2. **회차**: 항목 수가 `trigger_entries` 를 넘은 space 가 회차 대상이다. 한 회차의 비활성화는
   `max_tombstones_per_pass` 까지이고, 비활성화한 항목은 `grace_days` 가 지난 뒤에야 지운다 (그 안에 복원할 수 있다).
   기본은 꺼짐 (`off`) 이고 켤 때는 기록만 하는 `record` 부터 쓴다 (provider · 모드는 Memory Service 설정)
   > **구현 상태**: 정리 루프가 Memory Service 에 등록됐다 (#1232). 설정 `memory.curation` — `mode` (`off` 기본 · `record` · `enforce`),
   > `interval_s` (기본 3600, 양수 · 유한), `provider` (설정 `decision.providers` 의 키 — 없으면 `CFG_001`), `model` (provider 가 있으면 필수),
   > `key_env` (provider 키를 담은 env 의 **이름** — 값은 설정 · 로그 · 에러에 싣지 않는다). 모르는 키는 `CFG_001`. `off` 면 루프 태스크가 없다.
   > 대상은 영구 스코프 부착 (manifest · group · global) 중 memoryset 이 `curation` 을 선언한 space 이고 (space id 는 토큰과 같은 규칙), run scope 는
   > 대상이 아니다. 대상 · 질문은 기동 때 한 번 조립한다 — 선언 · 설정을 바꾸면 Memory Service 를 재시작한다. 질문 해석은 배포 검증과 같은 코드
   > (`MOD_001` · `MOD_003`) 로 기동을 거절한다. provider 는 이그레스 프록시를 거치지 않고 Memory Service 가 직접 부른다 (agent 라벨 `memory-service`) — 프록시의 사설 목적지 강제가 없으므로
   > 평문 (`http`) `base_url` 은 `allow_plaintext` 와 무관하게 기동 `CFG_001` 이다 (provider 이름만 싣는다). provider 가 있으면 대상마다 정리 질문의 decisionset
   > `locale` 이 provider `locales` 에 있어야 한다 (없으면 기동 `MOD_003`, 배포 검증과 같은 거절). provider 의 HTTP 클라이언트는 종료에서 닫는다 (실패는 WARN).
   > provider 가 없으면 기동 때 WARN 한 번 뒤 결정 모델 없이 돌고 (판정 없음 · 저장된 reject 만 적용), `key_env` 의 env 가 비면 env 이름만 실은
   > WARN 한 번 뒤 키 없이 부른다. 키 형식 오류는 기동 `CFG_001` 이다. 한 주기는 `interval_s` 를 잔 뒤 대상 space 를 하나씩 직렬로 돈다 — 저장소 호출은
   > 저장소 worker (Write Path 5) 에서, 결정 호출은 worker 를 쥐지 않고 이벤트 루프에서 기다린다. 한 space 의 실패는 WARN
   > `memory curation space skipped after failure` (`memory_space` · `error_code`) 뒤 다음 space 로 간다. `enforce` 만 유예 뒤 삭제를 한다 —
   > 마지막 기록이 정리 (`decided_by` 가 `curation:` 으로 시작) 의 `deactivate` 이고 그 시각이 `grace_days` 보다 오랜 항목을 회차 상한까지
   > `purge` 하고 색인에서도 뺀다 (운영자 delete 와 같은 길). 운영자의 비활성화 · 복원된 항목 · 유예 안의 항목 · 같은 space 의 저장된 항목을 대체하고
   > 있는 항목 · 지금의 `keep_kinds` kind 항목은 지우지 않는다 (Entry Rules 1). 비활성화 기록과 유예 비교의 시계는 UTC 로 정규화하고 naive 시계는 `MEM_002` 다. 종료는 진행 중인 회차를 끊는다 — 아직 저장소 worker 에 넘기지 않은 쓰기만 건너뛴다. 이미 넘긴 판정 기록 · 비활성화 · 삭제는 끝까지 돈다 (`on_worker` 의 shield, Write Path 5)
   > 요약 (summarize) 압축과 요약 유지보수 그래프는 제거됐다 (#1217).
3. **Service run 필수**: 상주 그래프의 run scope 는 정리 없이는 무한 성장 —
   service 그래프가 부착하는 run scope memoryset 은 `curation` 선언 필수 (배포 검증, `MOD_003`)
4. **영구 스코프 `curation` 필수**: local/group/global memoryset 은 `curation` 선언 필수 (`MOD_003`) —
   특히 group/global 은 다중 작성자로 성장이 빠르다

## Storage Backends

| 환경 | 저장소 | 인덱스 |
|---|---|---|
| dev | SQLite | sqlite-vec (vector) + FTS5 (lexical) |
| prod | PostgreSQL | pgvector (vector) + tsvector/pg_trgm (lexical) |

1. 백엔드는 `MemoryStore` 추상 계약 뒤에 — 교체 시 계약 변경 없음
   — 구현은 단일 worker 스레드에서 직렬로 불린다는 전제만 한다 (스레드 안전을 요구하지 않는다, Write Path 5).
   SQLite 연결은 기동 스레드에서 열어 worker 가 쓰므로 `check_same_thread=False` 다
2. v0.1 은 단일 저장소 + 논리적 space 분리. 전용 vector DB (Qdrant 등) 는
   store 구현 추가로 대응 (future)
3. 백업/보존은 [05-error-handling.md](05-error-handling.md) Data Integrity 정책 준수

## Error Codes & Observability

에러 코드 ([05-error-handling.md](05-error-handling.md) 체계에 통합):

```
MEM_001: Space 미선언 / access 거부 (레지스트리 판정 불가는 ACC_002)
MEM_002: 저장 실패 (storage) — 연결 · 잠금류 일시 장애는 retryable
MEM_003: 인덱싱 실패 누적 / 재인덱싱 필요 / 임베딩 실패 (색인 · 질의 — provider 응답을 해석하지 못함 포함)
MEM_004: 조회 · 검색 실패 / 인덱스 손상 (저장소의 읽기 쿼리 실패 · 손상된 행 포함) — 연결 · 잠금류 일시 장애는 retryable
```

메트릭:

```python
aaestro_memory_operations_total{space, op, status}     # op: append|read|latest|search|recall
aaestro_memory_search_duration_seconds{space}
aaestro_memory_entries{space}                          # Gauge
aaestro_memory_index_lag_seconds{space}                # 인덱싱 큐 지연
aaestro_memory_recall_injected_tokens{agent}           # Histogram — 회상을 실행해 성공한 태스크마다 1회 observe (빈 회상은 0), 프롬프트 주입량 추적. auto: false · memory 미선언 · 회상 실패는 관측하지 않아 _count 는 태스크 수가 아니다
aaestro_memory_recall_filtered_total{agent, band}      # 회상 필터가 본 항목 — act|uncertain|reject
aaestro_memory_curation_passes_total{space, status}    # 메모리 정리 회차 — completed|halted|failed
aaestro_memory_curation_deactivations_total{space}     # 정리 회차가 비활성화한 항목 (enforce 만)
```

> **구현 상태 — 메모리 정리 회차** (#1220): `memory/curation.py` `run_curation_pass` 가 한 회차다 — 판정되지 않은
> 후보를 오래된 순으로 묶음 한 요청에 묻고 (state 는 space 설명과 항목의 kind · tags · 나이 · importance · 정정 여부 ·
> 자르고 `defang` 을 지난 본문 — 태그도 `defang` 을 지난다, `decision_use` 는 `curation`. 본문 몫 200자로도 provider 의
> `max_state_chars` 를 넘으면 최신 후보부터 다음 회차로 미룬다 — 하나도 들지 않으면 묻지 않고 WARN), 새 판정이 10건 이상이고 그 reject 비율이 0.5 를 넘으면 (10건 미만이면 비율을 보지 않는다) 아무것도
> 기록 · 적용하지 않고 `halted` (ERROR, 경보 `MemoryCurationHalted`) 다. 정지는 그 회차 하나뿐이다 — 다음 회차는 후보 구성이 달라지거나 새 판정이
> 10건 미만이면 다시 기록 · 적용하고, 이미 저장된 reject 는 결정 모델 · 비율 검사 없이 적용한다 (질문이 의심스러우면 `record` 모드로 돌린다).
> 비율 검사가 꺼지는 경우 (알려진 한계): `max_candidates` 가 10 미만이면 `ValueError`, provider `max_questions` 가 10 미만이면 회차마다 WARN 만 남기고,
> 큰 태그 · 본문 탓에 `max_state_chars` 에 맞추느라 후보가 10건 미만으로 준 회차도 비율을 보지 않는다 — 셋 다 회차 상한만 지킨다. 정지하지 않으면 act · uncertain · reject 를 한
> 트랜잭션으로 기록하고, `enforce` 만 저장된 reject 를 회차 상한까지 비활성화한다 (`decided_by: curation:<question ref>`,
> 고정 사유) — 기본 `record` 는 tombstone 을 쓰지 않는다. 적용 때 다시 보는 조건: 지금의 `keep_kinds` (기록 때 보호되지 않았어도 빼고,
> 상한을 세기 전에 거른다), 비활성화 · 복원 기록이 하나라도 있는 항목은 빼고, 지워진 항목은 판정도 함께 지워진다. 그 사이 정정으로 대체된
> 항목은 적용한다 (이미 검색에서 가려져 있고 정정은 그대로다). 판정은 (space, 질문 ref, 항목) 마다 하나다 — 유일 제약이라 겹친 회차
> (프로세스 사이 포함) 의 늦은 판정은 기록 때 버리고 먼저 온 판정만 적용된다. 유일 제약이 보장하는 것은 판정이 먼저 온 하나라는 것뿐이다 —
> 겹치면 버려진 판정도 그 회차의 band 수 · 로그 · 비율에 들어 보고가 부풀고 (stale 후보가 10건 이상이면 `halted` 가 날 수 있다), 같은 reject 를
> 둘이 함께 적용하면 비활성화 기록과 `deactivated` · 메트릭이 두 번 센다 (상태는 맞다). Memory Service 루프는 space 마다 회차를 직렬로 부른다. 결정 모델이 없거나 답하지 못하면 판정을 기록하지 않는다.
> 운영자가 복원한 항목은 다시 비활성화하지 않는다. 회차 시작에 `aaestro_memory_curation_passes_total` 의 세 상태와
> `aaestro_memory_curation_deactivations_total` 을 0 으로 노출한다. Memory Service 의 정리 루프가 space 마다 이 함수를 부른다 (#1232 — Curation 절 2)

메모리 메트릭의 `space` 라벨은 **space id** 다 (참조가 아니다 — 참조는 에이전트 관점의
이름이라 서로 다른 space 가 한 시계열로 합쳐진다). space 로 해석되지 않은 접근 (미선언 참조, 레지스트리가
거부한 space) 은 고정값 `undeclared` 로 센다 — 호출자가 고른 문자열을 라벨로 쓰지 않는다. 예외는 run
space (`run:<run_id>:<alias>`) 다: run 마다 새 시계열이 생기지 않게 라벨은 run 을 뺀 `run:<alias>` 이고,
같은 별칭의 run 들은 한 시계열로 합쳐진다 (게이지는 항목 수는 합, 인덱싱 지연은 최댓값). 저장 · 판정의 space id
는 그대로다. 감사 로그의
`memory_space` 는 에이전트가 부른 참조 그대로다.

검색 · 회상은 **한 호출을 한 결과로** 센다: 여러 space 를 보는 검색이 도중에 실패하면 그 호출이 본
space 전부가 `failed` 다 (호출자는 결과를 하나도 받지 못한다 — 감사 줄도 같다). `recall` 은 검색이 끝난
뒤에 그 결과로 센다. 검색에서 해석되지 않은 참조를 지정한 거부는 참조마다 `denied` 로 센다. 본 space 가 하나도 없는 성공 호출은 감사 줄 (`undeclared` · `ok`) 만
남기고 메트릭은 세지 않는다 (#1048). 인덱스가 없는 space 를 본 검색의 실패도 그 space 의 `failed` 로 한 번 센다 (#1049 — 성공은 세지 않는다).

로그 필드: `memory_space`, `op`, `entry_id`, `k`, `min_score` — 표준 필드 규칙
([05-error-handling.md](05-error-handling.md)) 준수.

## Testing Requirements

1. **Fake embedder**: 결정적 임베딩 (해시 기반) — 실제 embedding API 호출 금지
2. **ACL 테스트**: 미선언 space 접근 / 비멤버의 group space 접근 / writers 에 없는
   에이전트의 global write / `mode: ro` space 에 append → 모두 `MEM_001`.
   같은 별칭을 여러 스코프가 쓸 때 참조가 부른 스코프에만 닿는지, 맨 별칭 · 틀린 참조가 `VAL_002` 인지 검증
3. **하이브리드 검색**: 의미 매칭(vector)과 식별자 매칭(lexical) 각각의 히트 검증,
   RRF 병합 순서 검증
4. **Budget/threshold**: recall 주입이 budget_tokens 상한과 min_score 를 준수하는지.
   회상 필터가 있으면 `reject` 만 빠지고 `uncertain` 은 남는지, provider 가 없을 때 필터 없이
   같은 주입이 나오는지 (FakeDecisionModel, [06-testing.md](06-testing.md))
5. **Supersedes**: 정정 체인에서 최신 항목만 주입되는지
6. **Curation 선언**: 옛 키 `retention` 거절 (`MOD_003`), 영구 스코프 · service run scope 의 `curation`
   누락 거절, `question` 형식 위반 (로드) · 해석 실패 (`MOD_001`) · predicate 가 아닌 질문 (`MOD_003`) 을
   모든 부착 위치에서 확인. 정리 회차 자체는 FakeDecisionModel 로 `reject` 만 비활성화되는지
7. **Eventual consistency**: 인덱싱 지연 중 검색 결과가 커밋 기준으로 안정적인지
