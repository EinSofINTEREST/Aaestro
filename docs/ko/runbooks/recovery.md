# 복구

한국어 | **[English](../../en/runbooks/recovery.md)**

장애 후 run, checkpoint, 메모리 인덱스를 복구하는 절차. 규범 규칙:
[05-error-handling.md](../../../.claude/rules/05-error-handling.md).

## Checkpoint 실패

`STOR_001` (저장) 또는 `STOR_002` (복원) 은 run 복구가 위태롭다는 신호다 —
checkpoint 를 남기지 못하는 run 은 재개할 수 없다.

1. checkpointer 백엔드를 먼저 확인한다 (Redis/PostgreSQL 연결, 디스크 여유).
2. 이미 진행 중인 run 은 계속 실행된다 — 잃는 것은 재개 능력뿐이다.
3. 백엔드가 정상화되면 마지막 정상 checkpoint 에서 재개한다:
   `aaestro run-resume <run_id>`.

저장 (`aput`, `aput_writes`) 과 복원 (`aget_tuple`) 은 오케스트레이터가 LangGraph 에 넘기는 checkpointer 에서 세고, 그 실패는 `STOR_001` / `STOR_002` 로 올라온다. operation 별 `failed` 시계열은 기동 때 그 계측을 붙이면서 0 으로 먼저 노출되므로 첫 실패도 알림을 울린다.

에러를 "지우려고" checkpoint 를 삭제하지 않는다 — 일관된 상태로 돌아가는 유일한
경로다.

## Service Run 정지 (halted)

`GRAPH_005` 는 service run 이 `max_failure_streak` 를 넘겨 **의도적으로** 멈췄다는
뜻이다. crash loop 가 모델 quota 를 무한히 태우지 않게 하는 장치다.

1. 정지된 run 의 에러 코드 분포를 읽는다 — 연속 실패는 대개 단일 원인이 지배한다.
2. 그 원인을 해소한다 (provider quota, MCP 서버, 토폴로지).
3. 마지막 iteration checkpoint 에서 재개한다: `aaestro run-resume <run_id>`.

이 알림의 식은 두 갈래다. 그래프는 첫 iteration 결과를 기록할 때 `halted` 시계열을 0 으로 노출한다 — 그 0 이 한 번이라도 스크레이프됐으면 정지는 0 에서 1 로의 변화이고 `increase()` 가 그 뒤 10분 동안 알림을 울린다. 빠른 crash loop 는 그 첫 스크레이프 전에 정지할 수 있어 시계열이 처음부터 1 로 나타난다 — `increase()` 는 시계열의 첫 샘플을 보지 못한다. 둘째 갈래가 그것을 잡는다: 10~20분 전 창에 샘플이 하나도 없던 0 보다 큰 `halted` 시계열은 나타난 뒤 10분 동안 알림을 울린다. control plane 재시작 뒤의 새 0 은 카운터 리셋으로 재어지므로 그 뒤의 정지도 같은 방식으로 보인다. 보이지 않는 경우: 이전 프로세스가 시계열을 1 로 남겼고, 그 시계열의 마지막 스크레이프로부터 약 10분 안에 재시작했고, 새 프로세스가 그 0 이 스크레이프되기 전에 정지한 경우 — 앞뒤 샘플이 모두 1 이고 공백이 짧아 새 시계열로 세지 않는다. 더 일찍 노출하지 않는 이유: 시작 직후 0 시계열이 있으면 첫 iteration 이 끝나기 전에 `ServiceRunStalled` 가 울린다. 10분보다 짧은 스크레이프 공백은 이전 정지로 알림을 다시 울리지 않는다 — Prometheus 가 그보다 길게 끊겼다가 돌아오면 이전 정지로 알림이 한 번 더 울린다. 10~20분짜리 스크레이프 공백 안에 든 정지는 늦게 알린다: 둘째 갈래가 공백 직전 마지막 샘플 + 20분까지 막혀 있다가, 그 뒤 (공백 − 10)분 동안만 울린다 — promtool 2.37 실측으로 공백 11분은 41분에 한 번, 재시작 + 공백 12분은 41~42분에 울렸다. 재시작으로 시계열이 1 로 남은 채 10~20분 뒤 다시 정지하는 경우도 같은 지연을 받는다. 창의 경계는 Prometheus 버전에 따라 다를 수 있다 (3.x 는 범위 선택자의 왼쪽 경계가 열려 있다) — promtool 테스트는 2.x 로만 확인했다. 식은 `deployments/monitoring/alerts_test.yaml` 이 고정한다 (`promtool test rules deployments/monitoring/alerts_test.yaml`).

run 은 **다음** iteration 부터 이어진다 — 완료된 iteration 은 반복되지 않는다.
state 는 control plane 이 재시작한 뒤라도 checkpointer 에서 읽는다: 마지막 iteration 이 끝났으면
그 출력, 실패했으면 그 입력이다 (살아 있는 run 과 같이 실패한 회차의 부분 결과는 버린다).
iteration checkpoint 를 남기지 않은 run 은 재개할 수 없다 (`STOR_002`) — 새 run 을 시작한다.

## Run 도중 노드 실패

노드 실패(`GRAPH_002`)는 graph state 를 오염시키지 않는다 — 실패한 노드의 출력은
병합되지 않는다.

1. control plane · orchestrator 로그를 `run_id` 로 걸러 실패 노드와 그 `task_id` 를 찾는다 (run 타임라인 명령은 CLI 에 아직 없다). 이전 checkpoint 부터 다시 실행하려면 `aaestro run-checkpoints <run_id>` 로 목록을 보고 `aaestro run-fork <run_id> --checkpoint <checkpoint_id>` 로 fork 한다.
2. 저장된 요청으로 에이전트를 단독 재현하는 명령은 CLI 에 아직 없다.
3. 수정 후 재개한다: `aaestro run-resume <run_id>`. 이미 성공한 노드는 다시 실행되지
   않는다. 그래프 버전을 올린 수정은 재개되지 않는다 (`409` `GRAPH_006`) — run 은 시작한 버전으로
   완주하므로 새 run 을 제출한다.

## 메모리 인덱스 손상

`MEM_003` (인덱싱 적체, 또는 임베딩 실패 — 색인 · 질의 시점, provider 응답을 해석하지 못한 경우 포함) 또는 `MEM_004` (조회 · 검색 실패 / 인덱스 손상).

태스크 진입의 auto-recall 이 이 코드로 실패하면 태스크 실패로 보이지 않는다: 태스크는 회상 없이 진행하고, 에이전트 쪽
흔적은 agentd 의 WARN `auto-recall failed, task continues without recalled memory` (`agent`, `task_id`, `error_code`)
뿐이다. 영향을 받은 태스크는 에이전트 로그에서 이 메시지로 찾는다.

1. `aaestro_memory_index_lag_seconds` 를 확인한다. 지연이 지속되면 인덱싱 큐가
   빠지지 않는 것이며 대개 embedding provider 가 원인이다.
2. 한 space 의 손상된 인덱스를 재구축한다 (`space` 는 space id — 예 `local:<agent>:<alias>`,
   run space 는 `run:<run_id>:<alias>`):

   ```bash
   read -rs AAESTRO_MEMORY_ADMIN_TOKEN && export AAESTRO_MEMORY_ADMIN_TOKEN   # 서비스의 운영자 자격 — 화면 · 셸 기록에 남지 않게 입력한다. CLI 에 플래그가 없어 명령줄 인자로도 새지 않는다
   aaestro memory-reindex local:researcher:longterm
   ```

   서비스 주소는 `--memory-url`, 없으면 `$AAESTRO_MEMORY_URL`, 그것도 없으면 `http://127.0.0.1:8090` 이다
   (빈 `$AAESTRO_MEMORY_URL` 은 미설정으로 보고 기본 주소로 가지만, 명시한 빈 `--memory-url` 은 바꿔 쓰지 않고
   거절한다. 사용자 · 비밀번호 · query · fragment 가 든 주소도 거절한다). id 는 요청 본문으로 가므로 `/` 가 든 별칭의 space 도 된다.
   출력은 `space`, `entries` (실제로 색인한 항목 수), `status: reindexed` 다 (`--json` 지원). 자격이 없거나,
   주소가 평범한 http(s) URL 이 아니거나, space id 가 식별자 규칙 밖이면 (비었거나 · 공백 · 제어 문자 · 512자 초과)
   서비스를 부르지 않고 각각 `CFG_001` · `CFG_001` · `VAL_002`, 서비스에 닿지 못하면 `NET_001`, 이 라우트가 없는
   옛 서비스면 `NF_001` (`kind: no_route`) 이며, 서비스의 typed 에러는 그대로 보인다
   (자격이 틀리면 `MEM_001`, 형식이 틀린 space id 는 `VAL_002`, 저장된 항목도 인덱스도 없는 space 는
   `NF_001`, 빌드가 실패하거나 색인이 꺼져 있으면 `MEM_003` — 옛 인덱스는 그대로 남는다).
3. 동작: 그 space 의 저장된 항목 **전부** (비활성화된 항목 포함 — 숨김은 검색 시점 필터다) 로 서비스의
   **현재** 임베더를 써서 인덱스를 새로 만들고 한 번에 바꿔 끼운다. 스냅샷 · 빌드 · 교체가 저장소 worker 의
   작업 하나라 **끝날 때까지 그 서비스의 검색 · append 가 기다린다** (감수한 한계 — 긴 색인 drain 과 같은
   결). 검색은 옛 인덱스 또는 새 인덱스만 보고 반쯤 바뀐 것을 보지 않는다. 응답 대기에는 상한이 없고
   (연결만 30초) 큰 space 는 오래 걸리며, 명령을 끊어도 서비스는 작업을 끝까지 돈다.
4. **임베딩 모델** 교체는 이 명령의 일이 아니다: 임베더는 서비스 전체에 하나이고 선언된 첫 memoryset 에서
   온다. memoryset 버전을 올리고 재배포한 뒤 서비스를 재시작한다 — 아래 warm-up 이 저장된 항목 전부를 새
   임베더로 다시 색인한다.
5. 항목 하나를 숨기거나 · 복원하거나 · 지우거나 정리 회차를 미리 보려면 control plane 을 거친다 (control plane 토큰만
   쓴다. control plane 자신의 환경에 `AAESTRO_MEMORY_URL` · `AAESTRO_MEMORY_ADMIN_TOKEN` 이 있어야 하고 없으면 `CFG_001`):

   ```bash
   aaestro memory-curate local:researcher:longterm --dry-run          # 판정만 보여 주고 기록하지 않는다
   aaestro memory-deactivate <entry_id> --reason "중복된 사실"
   aaestro memory-restore <entry_id> --reason "검토 뒤 유지"
   aaestro memory-delete <entry_id>                                   # 되돌릴 수 없다
   ```

   `memory-curate` 는 `--dry-run` 없이는 실행을 거절한다. 먼저 `status` 를 본다: `below_trigger` (space 가 `trigger_entries` 를 넘지 않음) 나 `halted` 면
   `would_deactivate` 는 비어 있고 적용될 것은 없다. 서비스에 닿지 못하면 `MEM_004` (`details.reason: unreachable`,
   retryable) 이고, 요청과 맞지 않는 답은 `MEM_004` (`details.reason: unreadable`) 다 — 조작이 끝난 것으로
   보고하지 않는다. 자세한 것은 [API](../api.md) "메모리 항목의 운영자 조작".

### Memory Service 재시작 뒤

검색 인덱스는 서비스 메모리에, 항목은 저장소에 있다. 기동하면 서비스가 저장된 항목 전부를 색인
큐에 넣고(`memory index warm-up queued`, 항목 수 포함) 평소의 색인 루프가 인덱스를 다시 채운다.
`memory index warm-up completed` 가 찍히기 전에는 오래된 기억이 검색 결과에서 빠질 수 있다.
진행은 `aaestro_memory_index_lag_seconds` 로 보이며, 각 항목의 저장 시각이 아니라 재시작
시각부터 잰다. 재시작할 때마다 모든 항목을 다시 임베딩한다 — 유료 embedding provider 라면 그
비용은 저장소 크기에 비례한다.

## 배포별 이름으로 업그레이드

컨테이너 · 사이드카 · 네트워크 이름은 이제 고정 길이 해시 (`aaestro-` + 16진수 20자) 이고 배포 저장소의 이름
표에 적힌다 — 이름에 에이전트가 보이지 않는다. 컨테이너는 라벨로 찾는다:
`docker ps -a --filter label=aaestro.agent=<agent>` (`aaestro.deployment` · `aaestro.replica` 도 있다).
업그레이드 전에 뜬 컨테이너는 그때의 이름을 그대로 쓴다 — 배포 id 가 든
`aaestro-<deployment>-<agent>-<replica>` / `aaestro-<deployment>-<agent>--mcp-<server>` 이거나 더 옛
`aaestro-<agent>-<replica>` / `aaestro-<agent>--mcp-<server>` 이다.

1. **control plane 을 먼저 업그레이드하고, 이그레스 프록시와 에이전트 이미지는 그 뒤에 올린다. 프록시를
   올리기 전에는 사이드카를 가진 배포를 새로 만들거나 재배포하지 않는다.** 레지스트리가 이제
   `POST /v1/access/identities` 에 `deployment_id` 와 `sidecars` 를 답한다. 새 control plane 이 새로 띄우는
   사이드카는 해시 이름 하나뿐이다. 옛 프록시는 `sidecars` 를 읽지 않고 #476 이름을 계산하고, 옛 agentd 이미지
   (옛 base 위에 구운 커스텀 이미지 포함, 프록시 없는 배포) 도 `AAESTRO_MCP_SIDECARS` 를 무시하고 같은 계산을 하므로
   그 배포의 사이드카 MCP 호출이 실패한다. 커스텀 이미지는 새 base 로 다시 구운 뒤 배포한다. 업그레이드 전에서
   넘겨받은 옛 이름 사이드카는 이름이 그대로라 옛 프록시 · 옛 agentd 와도 맞는다.
2. 재시작한 control plane 은 옛 컨테이너를 재부착한다: 이름 표에 행이 없는 레플리카 · 사이드카는 옛 이름의
   컨테이너를 찾아 라벨 (배포 · 에이전트 · 레플리카) 이 맞을 때만 넘겨받는다 (배포 라벨이 없는 컨테이너는 그
   에이전트를 선언한 다른 살아 있는 배포가 없을 때만). 라벨이 맞지 않으면 넘겨받지 않고 WARN 을 남긴다. 넘겨받은
   컨테이너는 **옛 이름 그대로** 표에 오르고, 재시작 · peers · 사이드카 주소가 그 이름을 계속 쓴다.
3. 업그레이드 전에 시작한 배포의 A2A 연결은 이어진다: peer 가 표에 적힌 옛 이름을 쓴다. 이 때문에 그 배포를
   해체할 필요는 없다.
4. 한동안 에이전트 하나에 사이드카가 둘 돌 수 있다 — 새 것과 옛 이름의 것. 둘 다 그룹 quota 에 센다. 해체가
   옛 것도, 그 네트워크도 지운다.
5. 해체가 배포를 `lost` 로 남기면 [lost 에 걸린 배포](#lost-에-걸린-배포) 를 본다.
6. **옛 버전으로 롤백하기 전에는 모든 배포를 해체한다.** 옛 코드는 옛 이름으로 컨테이너를 찾으므로 배포 id 가 든
   이름의 컨테이너를 보지 못하거나 지워 버린다.

## ref 단위 모듈 마운트로 업그레이드

컨테이너는 이제 매니페스트가 선언한 모듈 버전만 받는다 — ref 마다 `/app/modules/<종류>/<이름>/<버전>` 에 바인드
하나다 (#435). 이전 버전은 모듈 루트를 통째로 마운트했다.

1. 업그레이드 뒤 옛 버전이 띄운 `ready` 배포는 모두 첫 재부착에서 `lost` 가 된다 (`container hardening mismatch` —
   `Mounts` 가 다르다). 옛 배치를 받아 주는 길은 없다. 배포마다 `DELETE /v1/deployments/{id}` 로 해체하고 다시
   배포한다.
2. 모듈 버전 디렉토리를 통째로 갈아 끼우면 (새 디렉토리를 rename 으로 덮으면) 떠 있는 컨테이너는 보지 못하고 옛
   내용을 계속 읽는다. 파일을 그 자리에서 고치거나 재배포한다.

## lost 에 걸린 배포

런타임이 배포가 깨끗하다는 것도 사라졌다는 것도 확인하지 못하면 배포는 `lost` 다. 원인은 기록의 `error`
필드 (`GET /v1/deployments/{id}`) 와 WARN 로그 `deployment lost` (`reason`) 에 있다.

**언제 생기나**

재부착이 배포를 `lost` 로 닫으면 아무것도 붙이지 않고 그 배포의 에이전트 신원을 회수한다. 재시작 전부터
이미 `lost` 였던 배포는 다시 회수하지 않는다 (기록 행이 손상된 배포는 예외).

| `reason` 의 시작 | 원인 |
|---|---|
| `agent containers not removed: …` | 해체 · 되감긴 기동이 레플리카를 지우지 못했거나, 컨테이너의 라벨을 읽지 못했거나 배포 라벨이 없는 컨테이너의 주인을 배포 저장소에서 확인하지 못했거나 (둘 다 지우지 않는다. 뒤는 WARN `container owner could not be checked; left for the next teardown`), 되감긴 기동의 엔진 정리가 아직 끝나지 않았다. 정리하는 동안 이름 표 (`container_names`) 조회가 계속 실패해도 이 사유다: 적힌 에이전트의 컨테이너는 없을 수 있다 (사이드카 네트워크 이름을 찾지 못한 것뿐이다) — 배포 저장소를 되살린 뒤 다시 해체한다 |
| `agent identities not revoked` (다른 사유 뒤에도 붙는다: `…; agent identities not revoked`) | 해체나 되감긴 기동이 신원을 회수하지 못했다 (ERROR `deployment identities not revoked`) — 그 신원이 강제 지점을 아직 통과할 수 있다. 권한 저장소를 되살린 뒤 다시 해체한다 |
| `deployment containers could not be listed` | `lost` 배포의 해체가 아는 것은 지웠지만 그 배포의 컨테이너 목록 · 라벨을 읽지 못했거나 `aaestro.agent` 라벨이 없는 컨테이너가 있다. Docker 를 확인하고 (2번으로 찾는다), 그 라벨이 없는 컨테이너는 먼저 직접 지운 뒤 (해체는 그 라벨로만 지운다) 다시 해체한다. 해체나 되감긴 기동이 끝의 확인에서만 이름 표 (`container_names`) 를 읽지 못한 경우도 이 사유다: 해체 요청은 그 오류 (`STOR_003`) 로 실패한다 — 배포 저장소를 되살린 뒤 다시 해체한다 |
| (자기 reason 없음 — 위 줄로 나타난다) | 사이드카나 이 배포의 사이드카 네트워크를 지우지 못했거나, 사이드카 목록 · 사이드카의 라벨 · 네트워크 이름을 읽지 못했다: 로그에 `mcp sidecar removal failed`, `mcp sidecars could not be listed`, `mcp sidecar owner could not be checked`, `mcp sidecar network name could not be read` 가 남는다 |
| `containers missing: …` | control plane 재시작 뒤 레플리카 컨테이너가 없거나 조회하지 못했다 |
| `mcp sidecars not restored: …` | 재부착이 사이드카를 되살리지 못했다 |
| `container hardening mismatch` / `network isolation mismatch` / `network isolation unverifiable` | 재부착이 컨테이너의 격리를 확인하지 못했다 — 컨테이너는 건드리지 않고 신원을 회수한다 |
| `cannot rebuild from declarations: …` | 배포에 필요한 매니페스트 · secret 키 · 그래프 노드가 사라졌다 |
| `a2a port already held: …` / `former container names not adopted` | 재부착이 포트 충돌을 만났거나 옛 이름의 컨테이너를 넘겨받지 못했다 |
| `user limits of the deployer could not be decoded` | 재부착이 배포한 사용자의 상한 행을 읽지 못했다 — 그 사용자의 `ready` 배포만 해당하고 신원을 회수한다. ERROR `user limits could not be decoded; their deployments are not reattached` (`deployer`) |
| `deployment row could not be decoded: <열 이름>` (`error`) | 배포 기록 행에 읽지 못하는 열이 있다 — 저장된 상태와 무관하게 `lost` 로 읽힌다. `deployment lost` WARN 은 없고, 기동 때 ERROR `deployment row could not be decoded; kept as lost until torn down` (`deployment_id`, `columns`) 가 남는다 |

옛 공용 사이드카 네트워크 (`aaestro-<agent>--mcp`) 의 삭제 실패는 배포를 `lost` 로 만들지 **않는다**.

`lost` 배포의 에이전트 컨테이너는 그대로 남는다. 실행 중인 것은 해체가 지울 때까지 — control plane 을 재시작한 뒤에도 —
호스트 · 그룹 quota 와 그 deployer 의 상한에 세고, control plane 이 뜰 때 이미 종료돼 있던 것은 세지 않는다. 요청은 가지 않는다. 새 배포가 `RT_006` 으로 거절되면 `lost` 배포부터 해체한다.

**해소 절차**

1. 원인을 읽는다: `GET /v1/deployments/{id}` 의 `error`, 위 경고가 있는지 control plane 로그.
2. 남은 것을 찾는다: `docker ps -a --filter label=aaestro.deployment=<id>` (`--filter label=aaestro.agent=<name>`
   으로 좁힌다). 사이드카도 같은 라벨을 단다.
3. 원인을 없앤다 (Docker daemon 에 닿지 않음, 멈춘 컨테이너, 사라진 매니페스트 · secret). 경화 불일치 · 컨테이너
   없음 같은 원인은 제자리에서 고치지 말고 재배포한다.
4. 다시 해체한다: `DELETE /v1/deployments/{id}` (CLI 명령은 없다). 해체가 다시 보고 남은 것을 지운다 —
   기록이 `stopped` 가 될 때까지 반복한다. 이미 `stopped` · `failed` 인 기록은 그대로 돌아온다.
   상한 행이 손상됐으면 `PUT /v1/accounts/{name}/limits` 로 먼저 고친다. 고쳐도 `lost` 배포는 다시 붙지 않으므로
   해체하고 다시 배포한다. 배포 기록 행이 손상됐으면 해체한다 — 제자리에서 고치지 않는다. 손상된 행의 해체는 배포 라벨로
   컨테이너를 찾고, 손상된 `container_names` 행은 다시 적는다. `containers of a corrupted deployment could not be
   identified` (`STOR_003`) 로 실패하면 Docker 를 확인하고 다시 해체한다 — `aaestro.agent` 라벨이 없는 컨테이너는 먼저
   직접 지운다 (2번으로 찾는다).
   한계: 더는 어디에도 이름이 없는 에이전트의 사이드카 네트워크는 해체가 남긴 채 `stopped` 로 끝난다 — 기록에 없고, 그
   컨테이너가 하나도 남지 않았고, 그 에이전트의 `container_names` 행이 모두 없거나 (어느 열이든) 손상된 경우다. 배포 id 열이
   손상된 행은 해체 뒤에도 표에 남는다. `docker network ls --filter name=aaestro-` 로 확인한다 — 네트워크에는 라벨이 없고, 이름은
   `aaestro-` 에 `printf '%s\0' network <id> <agent> | sha256sum | cut -c1-20` 의 출력을 붙인 것이다.
   `docker network rm <이름>` 으로 지운다 (이그레스 프록시가 아직 붙어 있으면 먼저 `docker network disconnect <이름>
   <프록시 컨테이너>`).
5. quota: 남은 사이드카는 배포가 `lost` 인 동안, 해체가 지울 때까지 호스트 · 그룹 quota 에 센다. control plane 을
   재시작하면 재부착이 다시 센다. 세지 못하는 것은 배포 라벨이 없는 사이드카 (#476 이전 — 로그 없이 건너뛴다),
   에이전트 컨테이너가 남아 있지 않거나 매니페스트를 읽지 못하는데 라벨 (또는 사이드카 목록) 까지 읽지 못한 사이드카
   (그 밖에는 남은 에이전트 컨테이너가 — 실행 중이든 종료됐든 — 선언한 사이드카 몫을 쥔다), 한도와 매니페스트를 둘 다 읽지 못한 사이드카다 (뒤의 둘은 로그에 경고가 남는다). quota 를
   비우려면 위 절차로 사이드카를 지운다.

## 백업과 복원

| 자산 | 주기 | 비고 |
|---|---|---|
| Checkpointer DB | 일 단위 | run 재개에 필수 |
| 모듈 레지스트리 | Git | `modules/`, `graphs/`, `agents/`, `groups/` 전부 커밋 대상 |
| 설정 | Git | `configs/` |

보존: run 기록·usage 1년, checkpoint 는 완료 후 30일, 로그 30일.
복구 리허설은 분기별로 수행한다 — 검증하지 않은 백업은 백업이 아니다.

## 함께 보기

- [incident-response.md](incident-response.md) — 알림 발생 시 분류
