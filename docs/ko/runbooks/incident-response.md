# 인시던트 대응

한국어 | **[English](../../en/runbooks/incident-response.md)**

Aaestro 알림이 울렸을 때의 대응 절차. 규범 규칙:
[05-error-handling.md](../../../.claude/rules/05-error-handling.md).

## 심각도

| 등급 | 의미 | 예시 |
|---|---|---|
| **P0** | 전체 시스템 장애 | 모든 run 실패, checkpoint 유실 |
| **P1** | 핵심 기능 정지 | 핵심 에이전트 다운, 실패율 >50% |
| **P2** | 성능 저하 | 단일 에이전트 지연, 특정 tool 실패 |
| **P3** | 경미 | 소폭 품질 저하 |

## 처음 5분

1. **Overview** 대시보드를 연다 — 특정 에이전트인가, 특정 그래프인가, 호스트인가?
2. `run_id` 로 로그를 필터링한다 — id 하나가 orchestrator → runtime → agentd →
   protocol 을 관통한다.
3. **에러 코드 분포**를 본다. 접두사가 대응을 결정한다:
   `LLM_*` (provider), `RT_*` (컨테이너), `MCP_*` / `A2A_*` (프로토콜),
   `GRAPH_*` (토폴로지/state), `STOR_*` (checkpoint).

## 알림별 대응

### AgentHighFailureRate

한 에이전트의 태스크 실패율이 10% 를 넘었다.

1. `docker ps -a --filter label=aaestro.agent=<agent> --filter label=aaestro.replica` 로 컨테이너를 찾고 (`replica` 라벨은 에이전트 컨테이너에만 있어 `aaestro.role=mcp-sidecar` 인 MCP 사이드카는 빠진다. `--filter label=aaestro.deployment=<id>` 로 더 좁힌다), `docker logs <container>` 에서 지배적인 `error_code` 를 확인한다.
2. `LLM_001` (rate limit) → [ModelRateLimited](#modelratelimited) 참조.
   `LLM_005` (max turns) → 프롬프트가 루프에 빠졌을 가능성이 높다, promptset 버전 확인.
   tool 실패는 여기에 잡히지 않는다: 실패는 오류 결과로 모델에 돌아가고, 모델이 포기했을 때만
   (흔히 `LLM_005`) 태스크가 실패한다. [ToolHighFailureRate](#toolhighfailurerate) 참조.
3. 최근 배포와 상관관계가 있으면 모듈 버전을 롤백한다 — 모듈 버저닝 덕에 즉시 가능하다.

### ToolHighFailureRate

한 에이전트에서 한 tool 의 호출 중 20% 넘게가 10분간 실패했다. tool 실패는 태스크를 실패시키지
않고 오류 결과로 모델에 돌아가므로, 고장 난 tool 은 [AgentHighFailureRate](#agenthighfailurerate)
가 아니라 이 알림으로 드러난다.

1. `docker ps -a --filter label=aaestro.agent=<agent> --filter label=aaestro.replica` 로 컨테이너를 찾고 (`--filter label=aaestro.deployment=<id>` 로 한 배포로 좁힌다) `docker logs <container>` 에서 `tool call failed, returned to model` 을 걸러 알림의 `tool` 의
   `error_code` 를 읽는다.
2. `SKILL_001` → skill 이 예외를 던진다, skillset 버전과 입력 확인.
   `TO_002` → tool 이 느리거나 멈췄다, timeout 과 뒤의 서비스 확인.
   `MCP_002` / `MOD_001` → 에이전트에 없는 tool 을 모델이 부른다, promptset 과 선언된 skillset ·
   MCP 서버 대조.
   `MCP_003` / `MCP_004` → MCP 서버가 실패하거나 전송이 끊긴다, Protocol 대시보드 확인.
3. 최근 배포와 상관관계가 있으면 skillset 또는 MCP 사이드카 이미지 버전을 롤백한다.

### AgentDown

> 표시 이름으로 에이전트 찾기: `aaestro_agent_info{agent, display_name}` 가 에이전트 키를 표시 이름에 잇는다 (Overview 대시보드의 "Agent keys and display names"). 표시 이름을 선언한 에이전트의 로그에는 `agent_display_name` 이 실린다. 정보 메트릭은 그 에이전트의 레플리카가 스크레이프되는 동안만 있다 — 모든 레플리카가 죽으면 시계열이 사라지므로 control plane 라우트 `GET /v1/agents/{agent}` (운영자 토큰, 카탈로그를 읽고 레플리카에 닿지 않는다) 가 돌려주는 manifest 의 `metadata.display_name` 을 읽는다.

`aaestro_agent_health == 0` 이 3분간 지속. 게이지는 레플리카별 (`agent`, `replica`, `deployment` 라벨) 이라 다른 레플리카가 healthy 여도 unhealthy 한 레플리카 하나로 발화한다. 같은 에이전트의 배포마다 레플리카 번호가 0 부터 다시 시작하므로 `deployment` 로 가른다.

1. 알림 라벨의 `replica` · `deployment` 로 `docker ps -a --filter label=aaestro.agent=<agent> --filter label=aaestro.replica=<n> --filter label=aaestro.deployment=<id>` 를 돌려 그 컨테이너를 찾는다. `docker logs` 에서 기동 실패의 `error_code` (`MCP_001`, `CFG_002` — 2단계 참고) 로 무엇이 로드되지 않았는지 본다. 에이전트 inspect 명령은 CLI 에 아직 없다.
2. `initialize()` 실패는 컨테이너를 Ready 로 보내지 않는다. 흔한 원인은
   `MCP_001` (필수 MCP 서버 기동 실패) 과 `CFG_002` (secret 키가 어느 스코프에서도
   해석되지 않음) 이다.
3. 해당 에이전트만 재시작한다 — 진행 중 그래프는 checkpoint 에서 재개된다.

### ContainerRestartLoop

10분 내 재시작 5회 초과.

1. `aaestro_container_restarts_total` 의 `reason` 을 확인한다: `unhealthy` (health 실패로
   교체됨), `failed` (교체가 이뤄지지 않음 — 새 컨테이너가 기동하지 못했거나 옛 컨테이너를 지우지
   못함 — 다음 backoff 뒤 다시 시도), `gave_up`
   (상한 도달 — [AgentFailed](#agentfailed) 참고). OOM 도 `unhealthy` 로 세지만, runtime 은
   컨테이너를 교체하기 전에 `error_code="RT_003"` 을 실은 WARN `agent container was oom killed;
   restarting` 을 남긴다 — Docker 가 `State.OOMKilled` 를 보고할 때만이다 (종료 코드 137 은 SIGKILL 이면
   다 나오므로 그것만으로는 남기지 않는다). 이 로그나
   `docker events --filter event=oom` 의 `oom` 이 보이면 `runtime.resources.memory` 를 올리거나
   동시성을 낮춘다 — 재시작으로는 풀리지 않는다.
2. `failed` 가 반복되면 교체가 다시 시도하면 풀릴 수 있는 오류로 계속 실패하는 것이다 — 재시도
   가능한 `RT_001` (컨테이너가 기동하지 못함) 이나 `RT_004` (daemon · 레지스트리가 답하지 않아
   이미지를 가져오지 못함). 메시지가 `previous container not removed; replacement not started` 인
   `RT_001` 은 다르다: daemon 이 옛 컨테이너 제거를 거절해 runtime 이 그 옆에 새 컨테이너를 세우지
   않은 것이다 — 이미지가 아니라 daemon 과 그 컨테이너 (`docker ps -a --filter label=aaestro.agent=<agent>`)
   를 본다. 재시도 동안 그 레플리카는 **Unhealthy** 로 남고 태스크를 받지 않는다. 상한 (10분 내
   5회) 에 닿으면 레플리카는 **Failed** 가 되고, 지우지 못한 컨테이너는 handle 과 함께 목록에 남아
   다음 정지 · 재배포가 지운다.
   이미지가 없거나 runtime 이 거절하는 스펙은 아예 다시 시도하지 않는다 —
   `reason="permanent"` 로 [AgentFailed](#agentfailed) 에 간다.
3. 재시도 가능한 오류로 기동에 실패한 재시작도 센다. 10분 내 5회를 넘기면 runtime 이 에이전트를
   **Failed** 로 전환하고 재시도를 멈춘다. 원인을 고친 뒤 재배포한다.
4. **기동 중에** 재시작되는 에이전트(한 번도 healthy 인 적 없이 `interval_s × unhealthy_threshold`
   에서 재시작)는 에이전트 문제가 아니라 기동 유예가 짧은 것이다.
   `runtime.health_check.startup_grace_s` 와 `orchestrator.deployment_ready_timeout_s` 를 함께
   올린다 — 유예만 올리면 배포가 먼저 `RT_002` 로 끝난다.

**사이드카는 세지 않는다.** MCP 사이드카 (`sidecar:` 블록이 있는 transport) 는 runtime 이 아니라
Docker 가 다시 세운다: `on-failure`, 최대 5회 (`SIDECAR_RESTART`). Docker 의 횟수는 시간 창이 없고
컨테이너가 다시 만들어질 때만 초기화된다 — 에이전트의 10분 내 5회 상한과 다르다. runtime 은 이
재시작을 세지 않는다: `aaestro_container_restarts_total` 은 에이전트 컨테이너만 담으므로 Docker 의
사이드카 재시도만으로는 `ContainerRestartLoop` 도 `AgentFailed` 도 울리지 않는다. 다만 **필수**
사이드카는 둘 다 간접으로 울릴 수 있다 — 에이전트의 재연결이 소진되면 health 가 `unhealthy` 가 되고,
runtime 이 에이전트를 재시작하며, 그 재시작은 센다 (끝은 `gave_up`). 에이전트 재시작 루프에서
`mcp:<server>` 가 unhealthy 면 에이전트보다 그 사이드카를 먼저 본다. `optional: true` 사이드카는
에이전트를 degraded 로만 만들고 어느 알림도 울리지 않는다.

1. 직접 본다: `docker ps -a --filter label=aaestro.role=mcp-sidecar --filter label=aaestro.agent=<agent>`
   로 찾고 `docker inspect -f '{{.RestartCount}} {{.State.Status}}' <container>` 를 본다.
   `RestartCount` 가 5 에 가깝고 `exited` 면 Docker 가 포기한 것이다.
2. Docker 가 포기하면 그 에이전트의 서버는 사라진다. tool 호출은 `MCP_004` 로 실패하고, 재연결을
   다 쓰면 health 컴포넌트 `mcp:<server>` 가 `unhealthy` 다 (`optional: true` 서버는 대신
   `optional server unavailable` 의 `degraded` 로 보이고, 에이전트는 그것 때문에 재시작되지 않는다).
3. 원인을 고치고 (`docker logs <container>`) 배포를 해체하고 다시 배포한다 — 사이드카는 배포마다 따로라 새 배포가 자기 것을 세운다 (컨테이너의 `aaestro.deployment` 라벨이 소유 배포를 알려 준다).

### AgentFailed

레플리카의 재시작이 **Failed** 로 끝났다 — runtime 은 더 이상 재시작하지 않는다.

1. `aaestro_container_restarts_total` 의 `reason` 을 확인한다: `gave_up` (10분 내 재시작 5회 —
   원인은 [ContainerRestartLoop](#containerrestartloop)) 또는 `permanent` (교체가 재시도 불가
   오류로 실패해 다시 시도하지 않음).
2. `permanent` 면 `agent restart failed permanently` 로그의 `error_code` 를 본다. `RT_004` 는
   이미지가 로컬에도 레지스트리에도 없다는 뜻이다 — 굽거나 push 한다. `RT_001` 은 컨테이너 스펙이나
   에이전트 네트워크가 runtime 과 맞지 않는다는 뜻이다. 다시 시도해도 같은 실패다.
3. 원인을 고친 뒤 재배포한다. Failed 레플리카는 태스크를 받지 않고 health 확인도 받지 않는다.

### ModelRateLimited

Provider 가 요청을 거절하고 있다.

1. 에이전트별 세마포어를 줄여 동시 호출 수를 낮춘다.
2. 그래프가 허용한다면 fallback 모델로 전환한다.
3. `RATE_LIMIT_RETRY` 가 이미 최대 300s 까지 백오프한다 — 알림이 지속된다면
   재시도가 없어서가 아니라 quota 자체가 부족한 것이다.

### DecisionModelMostlyUncertain

decisionset 질문이 절반 넘게 `uncertain` 으로 답해, 결정 모델이 대부분의 일을 LLM 경로로
되돌리고 있다.

1. `aaestro_decision_bands_total` 을 질문별로 본다 — 한 질문인가, 전부인가? 한 질문이면 문구나
   구간의 문제이고, 전부면 provider 나 locale 의 문제다.
2. 그 decisionset 버전의 calibration 을 다시 돌려(`aaestro decision calibrate <ref> --live ...` —
   06 Calibration, 모듈의 `calibration/` 라벨 세트. `--live` 는 provider 를 부르며 비용이 든다)
   `calibration/report.json` 을 선언된 `act_at` / `reject_at` 과 비교한다.
3. 구간을 고친 새 버전(patch) 또는 문구를 고친 새 버전(minor)을 게시한다. 그동안 시스템은
   그대로 돈다 — `uncertain` 은 언제나 원래 경로로 간다.

### DecisionModelUnavailable

provider 의 timeout·오류·circuit open 으로 결정이 원래 경로로 되돌아가고 있다.

1. 사용자에게 깨진 것은 없다: 모든 쓰임이 `unavailable` 을 `uncertain` 으로 취급한다. 비용은
   LLM 작업이 늘고 필터가 줄어드는 것이지, 틀린 답이 아니다.
2. 이그레스 프록시 로그에서 provider base URL 의 결과(`DEC_001` / `DEC_002` / `TO_004`)와
   provider 상태 페이지를 본다.
3. provider 장애가 길면 `decision.timeout_s` 를 낮추거나 가장 바쁜 에이전트의
   `spec.decision` 을 끈다 — 판정마다 timeout 을 기다리며 태스크가 느려지지 않게.

### ServiceRunStalled

Service run 이 활성인데 30분간 진행이 없다.

1. `aaestro_service_idle_delay_seconds` 를 확인한다 — idle 상한에 머물러 있다면
   입력이 실제로 없는 경우이며 **설계대로 동작 중**이다.
2. 입력이 있는데도 멈춰 있다면 watcher 노드가 조용히 실패하고 있을 가능성이 높다.
   iteration 로그(`iteration` 필드)를 읽고 `is_idle` 판정이 항상 참이 아닌지 확인한다.
3. `on_reject: skip_iteration` 게이트가 건너뛴 iteration 도 진행으로 세므로, 모든 iteration 이 반려 · 만료되는 동안에는
   이 알림이 울리지 않는다. `increase(aaestro_service_iterations_total{status="skipped"}[1h])` 를
   `aaestro_approval_decisions_total{verdict=~"reject|timeout"}` 와 함께 본다 — `completed` 없이 skipped 만 계속 오르는
   그래프는 아무도 승인하지 않는 게이트에서 기다리는 중이다.

### AccessRegistryUnreachable

강제 지점(Memory Service, 이그레스 프록시, A2A 서버)이 control plane 의 권한 레지스트리에 닿지
못한다.

1. 이 알림이 켜져 있는 동안 캐시에 없는 판정은 **거부**되고, 이미 허용된 권한은 계속 동작한다 —
   판정에 `valid_until` 이 있으면(근거가 부여) 그 시각까지, 없으면(근거가 선언) 기한 없이.
   지금 한 회수는 레지스트리에 다시 닿기 전까지 **반영되지 않는다**. 레지스트리가 답하면서 강제 지점을
   **거절**하는 경우(강제 지점 토큰이 틀림)는 장애가 아니다: 강제 지점은 캐시를 버리고 모두 거부한다 —
   [AccessRegistryRejected](#accessregistryrejected) 를 본다. 답의 형태가 틀린 경우(JSON 이 아님, 필드 누락)는
   도달 불가로 센다 — control plane 버전과 `access registry answer malformed` 로그를 확인한다.
2. control plane 프로세스와, 알림의 `component` 와 그 사이의 네트워크를 확인한다.
3. 회수가 급하면 해당 에이전트의 컨테이너를 멈춘다 — 레지스트리와 무관하게 동작한다.
   [access-control.md](access-control.md#레지스트리에-닿지-않을-때) 참조.

### AccessRegistryRejected

권한 레지스트리가 강제 지점(Memory Service, 이그레스 프록시)에 401 또는 403 으로 답했다 —
강제 지점의 자격이 거절된다. 장애가 아니라 설정 오류이므로 `aaestro_access_registry_reachable` 은 1 이다.
A2A 서버의 자격 거절은 여기서 세지 않는다 — [A2aInboundMisconfigured](#a2ainboundmisconfigured) 가 맡는다.

1. 강제 지점은 캐시를 버리고 자격이 통할 때까지 모든 판정을 거부한다.
2. 알림의 `component` 와 `access registry rejected the request` 로그를 확인한다. 강제 지점 토큰을
   고치고 해당 컴포넌트를 재배포한다.
3. 알림 구간 동안 거절이 더 세어지지 않으면 해소된다.
4. 카운터는 강제 지점이 뜰 때 0 으로 먼저 노출되므로, 기동 뒤 첫 거절도 알림을 울린다.

### A2aInboundMisconfigured

A2A 서버가 호출자를 확인하는 중에 권한 레지스트리가 서버 자신의 자격을 거절했다
(`aaestro_a2a_refusals_total{reason="misconfigured"}`). 레지스트리 장애가 아니라 피호출자의 설정
오류이며, 그 `callee` 로 오는 모든 호출이 실패한다.

1. 피호출자 로그의 `a2a inbound undecidable, registry rejected the callee credential` ERROR 를 찾는다 — 상태가 바뀔 때 한 번만 남으므로
   지속 시간은 로그 양이 아니라 카운터로 본다.
2. 피호출자가 레지스트리에 내미는 에이전트 신원을 고치고 해당 에이전트를 재배포한다.
3. 알림 구간 동안 거절이 더 세어지지 않으면 해소된다.
4. 모든 `reason` 시계열이 피호출자가 뜰 때 0 으로 먼저 노출되므로, 기동 뒤 첫 거절도 알림을 울린다.

### AccessGrantRefusalsSpike

10분 동안 레지스트리가 부여를 많이 거절했다: 확장 상한을 넘는 요청, 권한 에이전트의 자기 부여,
작업 에이전트의 부여 API 직접 호출, 참조로 부를 수 없는 memory space 부여 (자기 · 소속 그룹 · 전역이
아닌 것, #1324).

1. 로그에서 거절을 요청자별로 묶는다 (`decided_by`, `resource`, `target`).
2. 한 작업 에이전트가 대부분이라면 신뢰할 수 없는 입력에 조종당하고 있을 가능성이 높다.
   그 에이전트의 남은 부여를 회수하고 요청을 일으킨 run 을 살핀다.
3. 거절은 상한이 제 역할을 한 것이다. 상한은 그룹 선언 변경으로만 올리고, 이 알림을 끄려고
   올리지 않는다.

### MemoryCurationHalted

메모리 정리 회차가 새 후보를 10건 이상 판정했고 그 절반 넘게 `reject` 로 판정해 아무것도 기록 · 비활성화하지 않고
멈췄다 (새 판정이 10건 미만인 회차는 멈추지 않는다).
건강한 질문은 소수만 reject 한다 — 그 space 에 대해 정리 질문이나 구간이 틀린 것이다.

1. 로그에서 회차를 찾는다: ERROR `memory curation pass halted, reject ratio above limit`
   (`memory_space`, `question`, `act`, `uncertain`, `reject`). 기억 본문은 로그에 없다.
2. 정지는 그 회차 하나에만 걸린다. 멈춘 회차는 아무것도 저장 · 비활성화하지 않았지만 다음 회차는
   다시 판정하고 적용한다 — 후보 구성이 달라져 비율이 상한 아래로 내려갈 수 있고, 새 판정이 10건
   미만인 회차는 비율을 보지 않으며, 앞선 회차가 저장한 reject 는 결정 모델에 묻지 않고 비율도 보지
   않은 채 비활성화된다. 조사하는 동안 space 를 그대로 두려면 정리를 `record` 모드로 돌린다 — 프레임워크
   설정에 `memory.curation.mode: record` 를 두고 Memory Service 를 재시작한다.
   `record` 는 판정을 저장만 하고 아무것도 비활성화 · 삭제하지 않는다. `record` 로 돌리고 재시작해도
   멈추는 것은 종료가 끝난 뒤의 변경뿐이다 — 이미 저장소 worker 에 넘긴 비활성화 · 삭제는 종료 중에
   끝까지 도므로, 재시작 무렵의 변경은 그 space 의 비활성화 기록으로 따로 확인한다.
3. 질문을 재보정하거나 고치고 (06 Calibration) 새 decisionset 버전으로 게시한다. decisionset 버전만
   올려서는 아무것도 바뀌지 않는다 — 루프는 memoryset 의 `curation.question` (버전이 고정된 전체 ref) 을
   읽는다. 게시된 버전은 불변이므로 `curation.question` 이 새 ref 를 가리키는 새 memoryset 버전을 게시하고,
   부착 (manifest · group · global) 을 그 버전으로 옮긴 뒤 Memory Service 를 재시작한다 — 대상은 기동 때
   한 번 조립된다. 판정은 질문 ref 마다 저장되므로 새 ref 는 모든 항목을 다시 묻는다.
   알림을 끄려고 비율 상한을 올리지 않는다.

## 에스컬레이션

P0/P1 은 호출한다. P2/P3 는 `run_id` 와 에러 코드 분포를 첨부해 이슈로 남긴다 —
이 둘이 있어야 재현이 가능하다.

## 함께 보기

- [recovery.md](recovery.md) — run 복구와 메모리 재인덱싱
- [access-control.md](access-control.md) — 긴급 회수와 레지스트리 장애
