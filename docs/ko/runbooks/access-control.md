# 권한 통제 운영

한국어 | **[English](../../en/runbooks/access-control.md)**

떠 있는 에이전트의 권한을 회수하는 절차와, 권한 레지스트리에 닿지 않을 때의 동작.
배경: [권한 통제](../architecture.md#권한-통제--컨테이너-밖에서-판정한다).

## 긴급 회수

에이전트가 닿는 무언가를 지금 끊어야 한다 — 새어 나간 memory space, 외부 호스트, 원격 MCP 도구,
다른 에이전트로의 연결.

1. **권한을 회수한다.** 화면에서: **권한** 탭 → 에이전트 선택 → 사유 입력 → 선언 권한 줄의
   **회수**(메모리는 **쓰기 회수** / **전체 회수**). API 로:

   ```bash
   curl -X POST -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" -H 'content-type: application/json' \
     -d '{"agent": "researcher", "kind": "egress", "target": "api.search.example.com",
          "reason": "incident 311"}' \
     http://127.0.0.1:8700/v1/access/revocations
   ```

   | 끊을 것 | `kind` | `target` | `mode` |
   |---|---|---|---|
   | memory space 쓰기만, 읽기는 유지 | `memory` | space id, 예: `group:research:knowledge` | `rw` |
   | memory space 전체 | `memory` | space id | 생략 |
   | 외부 호스트 | `egress` | `host` 또는 `host:port` (`:443` 은 생략) | 생략 |
   | 원격 MCP 도구 하나 | `mcp_tool` | `server/tool` | 생략 |
   | 원격 MCP 서버 전체 | `egress` | 그 서버의 호스트 | 생략 |
   | 다른 에이전트 호출 | `a2a` | 피호출자 이름 | 생략 |
   | 모델 API 호출 (운영자 키) | `model` | provider 이름, 예: `anthropic` | 생략 |

   회수는 선언과 부여를 모두 이기고, 그 에이전트의 **다음 요청**부터 적용된다. 재시작도 재배포도
   없다.

2. **적용을 확인한다.** 에이전트의 다음 시도가 **최근 거부** 에 `decided_by: operator` 로 뜨거나
   `GET /v1/access/agents/{name}` 의 `denials` 에 보인다. 강제 지점은 거부를 로그로 남기고
   (`decision: deny`), `aaestro_access_grants_total{op="revoke"}` 가 회수를 센다.

3. **그 에이전트가 하는 모든 것을 멈춰야 하면** 배포를 해체한다 (`DELETE /v1/deployments/{id}` 또는
   **해체**). 에이전트가 drain 후 정지하고 나면 그 배포의 신원이 폐기된다 — 정지에 실패한 컨테이너도
   모든 강제 지점에서 거부된다. drain 은 진행 중 태스크를 기다리므로, 초가 급하면 1번의 권한 회수를
   먼저 한다.

4. **해소되면 되돌린다.** 탭의 **되돌리기**, 또는 `DELETE /v1/access/rules/{rule_id}`. 기록은
   `lifted_at` 과 함께 남는다.

### 회수가 닿지 않는 것

- 에이전트가 이미 가진 것: 읽어 둔 기억, 받은 응답, 컨테이너 안에 쓴 파일.
- 컨테이너 안에 머무는 효과 — stdio MCP 서버의 로컬 동작을 포함해서.
- 환경변수로 주입된 secrets. 회수하려면 비밀을 교체하고 재배포한다. 모델 키와 원격 MCP 자격은 여기
  해당하지 않는다 — 이그레스 프록시가 쥔다.
- 넓혀진 권한의 출처. 권한 에이전트가 준 것이면 여기서 회수하고, 그 요청들은
  [AccessGrantRefusalsSpike](incident-response.md#accessgrantrefusalsspike) 로 살핀다.

## 호출 전에 묻기

에이전트가 쓸 수 있지만 호출마다 사람이 승인해야 하는 원격 MCP 도구나 외부 호스트 (#1071). **ask** 로
지정한다 — 본문과 자격은 회수와 같다:

```bash
curl -X POST -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" -H 'content-type: application/json' \
  -d '{"agent": "researcher", "kind": "mcp_tool", "target": "mail/send", "reason": "review outgoing mail"}' \
  http://127.0.0.1:8700/v1/access/asks
```

- `mcp_tool` 과 `egress` 만 지정할 수 있다. 그 밖의 종류는 `400` (`VAL_002`) 이다.
- 그 대상의 다음 판정은 `ask` 다. 회수가 여전히 이기고, 에이전트가 허용받지 않은 대상은 그대로 `deny` 다 —
  ask 는 좁히기만 한다.
- **이그레스 프록시는 운영자가 결정할 때까지 호출을 붙잡는다** (#1073). 붙잡은 호출을 기록하고
  (`POST /v1/access/pending`) 최대 `access.ask_timeout_s` (기본 300초) 까지 기다린다. 승인이면 호출을 그대로 보낸다.
  반려 · 만료 · 결정을 얻지 못함 (붙잡는 동안 레지스트리 불가) 이면 보내지 않고, 에이전트는 `403` `ACC_001`
  (붙잡은 호출을 기록하지 못하면 `503` `ACC_002`) 을 받는다 — id 있는 MCP JSON-RPC 요청 하나는 대신 HTTP `200` +
  JSON-RPC 오류 `-32001` (메시지에 `ACC_001` / `ACC_002`) 이다. 운영자 reason 은 신뢰하지 않는 tool 실패 글로
  받는다 (그 JSON-RPC 오류 경로에서만 — batch · 알림은 모델에 닿지 않는 HTTP 오류 본문).
  프록시 로그 `access ask held` / `access ask settled` 는 `pending_id` · `status` · `decided` · `duration_ms` 를
  싣고 (인자 · reason 은 싣지 않는다), 결말은 `aaestro_access_asks_total`, 판정은
  `aaestro_access_decisions_total{decision="ask"}` 가 센다. 기록 모드에서는 붙잡지 않고 기록만 하고 통과시킨다.
- 한계: `access.ask_timeout_s` 를 늘려도 이미 떠 있거나 control plane 재시작 뒤 재부착된 에이전트에는 닿지 않는다
  (기동 때 받은 env 를 그대로 써서 원격 MCP 도구 상한이 `max(60초, 옛 값 + 30초)` 로 남고 승인된 호출이 `TO_002` 로
  끝날 수 있다) — 영향받는 에이전트를 재배포한다. 줄이는 것은 무해하다. `AAESTRO_ACCESS_ASK_TIMEOUT_S` 를 읽지 않는
  옛 agentd 이미지는 다시 구워 재배포한다. 태스크 마감 (`config.timeout_s`, 기본 300초) 은 늘리지 않는다 — 마감이 더 짧은 태스크는 호출이 기다리는 동안
  `TO_001` 로 끝난다. 스킬 코드의 외부 HTTPS 호출은 붙잡힌 동안 자체 timeout (httpx connect 기본 5초) 에 끊길 수
  있다. MCP 서버 호스트에 건 `ask` 는 그 서버로 가는 모든 요청 (`initialize` · `tools/list` 포함) 을 붙잡는다 — 지원하지 않는 구성이다. 기동 상한 (배포 Ready 대기 60초 ·
  health 기동 유예 45초 · 이미지 healthcheck start-period · MCP 기동 15초) 이 붙잡기 (기본 300초) 보다 짧아 기동이
  `MCP_001` · 롤백 · 재시작 루프로 끝날 수 있다. 호스트가 아니라 도구 (`mcp_tool`) 에 건다.
  거부된 batch 가 남긴 보류 기록은 마감까지 목록에 남는다.
- **한 태스크의 승인 기억** (#1074): `"remember": "task"` 로 승인하면
  (`POST /v1/access/pending/{pending_id}/decisions`) 결정 뒤 `access.ask_remember_s` (기본 600초) 동안 같은
  에이전트 · 종류 · 대상 · 태스크의 다음 보류는 묻지 않고 승인된다. 태스크는 (호출자, 태스크 id) 다 — 다른 A2A
  호출자가 보낸 (또는 peer 대신 Control API 로 온) 같은 id 는 다른 태스크라 다시 묻는다. 보류 기록의 `claimed_caller`
  가 그 호출자다. agentd 가 원격 MCP 호출마다 둘을 싣고 (`X-Aaestro-Task` — JSON 쌍의 base64url, 프록시가 종단하는 경로에서만, 프록시 없는 배포는 싣지 않는다), 프록시는 그것을 MCP
  서버로 넘기지 않는다. 태스크 id 가 없거나 · 다른 태스크이거나 ·
  CONNECT 터널이거나 · 기간이 지났거나 · `remember` 없이 승인한 경우는 다시 묻는다. 기억으로 통과한 호출도 저마다
  승인 기록을 남긴다 (`decided_by: "system:remembered"`). 한계: 호출자 · 태스크 id 는 컨테이너의 **주장** 이다 — 강제가
  아니라 편의다. 위조한 컨테이너가 얻는 것은 같은 에이전트의 같은 대상 재호출뿐이고, 그것도 기간 안에서만이다.
  대상을 다시 ask 로 지정하면 다시 지정하기 전에 붙잡힌 호출의 승인 기억은 쓰지 않는다.
- **영구 승인** (#1075): `"remember": "always"` 로 승인하면 그 에이전트 · 대상의 ask (보류보다 늦지 않게 지정된 것만 — 보류 뒤에 지정된 ask 는 남는다) 가 해제되어 다음
  호출부터 붙잡지 않는다. 규칙은 `lifted_at` 이 채워진 채 남고 로그 `access ask lifted by approval` 이 결정한 쪽을
  남긴다. 새 권한이 아니다 — 회수 · 기본 거부는 그대로다. 다시 묻게 하려면 그 대상을 다시 ask 로 지정한다.
  `mcp_tool` 과 upstream `egress` 로 나뉘어 붙잡힌 원격 MCP 호출은 각각 결정해야 한다. 해제가 실패하면 승인은 이미
  기록된 뒤다: 그 에이전트의 규칙을 조회해 (`GET /v1/access/agents/{name}`) 보류보다 늦지 않게 지정된 맞는 ask 중 남은 것을 모두 `DELETE /v1/access/rules/{rule_id}` 로 해제한다. 더 새 ask 는 해제하지 않는다.
- 해제는 회수와 같다: `DELETE /v1/access/rules/{rule_id}`. 다음 판정은 `allow` 다.

## 레지스트리에 닿지 않을 때

알림: [AccessRegistryUnreachable](incident-response.md#accessregistryunreachable).

강제 지점이 레지스트리에 닿지 못하는 동안:

| 판정 | 동작 |
|---|---|
| 아직 캐시에 없음 | **거부** (`ACC_002` — 프록시와 Memory Service 는 `503`. 태스크 진입의 auto-recall 은 태스크를 실패시키지 않고 WARN 과 함께 건너뛴다) |
| 선언이 근거인 캐시된 허용 | 계속 동작 |
| 부여가 근거인 캐시된 허용 | `valid_until` 까지 동작하고, 그 뒤로는 장애가 끝날 때까지 거부 |
| 기한부 회수가 근거인 캐시된 거부 | `valid_until` 까지 거부이고, 그 뒤로도 장애 동안은 거부 |
| 장애 중에 한 회수 | 레지스트리에 다시 닿기 전까지 **반영되지 않음** |

의도한 동작이다: 에이전트는 이미 허용된 일을 계속하고, 새로 허용되는 것은 없다. 대가는 장애 중에
회수가 되지 않는다는 것이다.

1. control plane 을, 또는 알림의 `component` 와 그 사이의 네트워크를 복구한다. 강제 지점은 스스로
   다시 붙는다. 끊긴 동안 레지스트리 버전이 움직였다면(장애 중에 한 회수) 캐시를 버리고, 그 회수가
   다음 요청부터 적용된다.
2. 회수를 기다릴 수 없으면 control plane 없이 해당 에이전트를 멈춘다:
   `docker ps --filter label=aaestro.agent=<agent> --format '{{.Names}}\t{{.Label "aaestro.deployment"}}'` 로
   컨테이너를 나열하고 (모든 배포의 모든 레플리카 — 옛 이름 `aaestro-<agent>-<replica>` 로 재부착된
   컨테이너 포함), 라벨이 영향받는 배포인 이름을 `docker stop` 한다. 라벨이 빈 컨테이너는 배포 라벨 도입
   전의 것이라 이름만으로 주인을 알 수 없다 (런타임은 그 에이전트를 쥔 다른 살아 있는 배포가 없을 때만
   그 배포의 것으로 본다) — 회수가 급하면 함께 멈춘다. control plane 이 돌아오면 배포를 해체해 기록을 맞춘다.
3. 레지스트리가 답하면서 강제 지점을 **거절**하는 경우(강제 지점 토큰이 틀림)는 장애가 아니다: 그
   강제 지점은 캐시를 버리고 모두 거부한다. 토큰을 고친다 — 알림은 [AccessRegistryRejected](incident-response.md#accessregistryrejected).

## 호스트 게이트웨이 닫기

이그레스 프록시를 켜면 에이전트는 외부 경로 없는 내부 네트워크에 있다 — 단, 그 네트워크의 게이트웨이인
호스트 자신에게는 닿는다. 모든 인터페이스에서 받는 호스트 서비스는 프록시를 거치지 않고 에이전트가 닿을
수 있다. 에이전트 네트워크마다 한 번, 호스트에서 닫는다:

```bash
sudo deployments/docker/isolate-agent-network.sh apply aaestro-net     # runtime.network
sudo deployments/docker/isolate-agent-network.sh status aaestro-net
```

- 그 네트워크 브리지에 대해 `INPUT` 에 체인을 하나 더한다: 에이전트가 호스트로 **여는** 연결은 버리고,
  호스트가 연 연결의 응답(control plane 이 에이전트 Control API 를 부르는 것)은 통과한다. `ip6tables`
  가 있으면 IPv6 에도 같은 규칙을 건다.
- 네트워크가 생긴 **뒤에** 적용한다 (첫 격리 배포 때 control plane 이 만든다). 재부팅이나 방화벽 재적재
  뒤에도 다시 적용한다 — 규칙은 영속되지 않는다.
- 에이전트가 닿아야 하는 서비스(이그레스 프록시, Memory Service, `orchestrator.access_agent_url` 에 답하는
  것)는 호스트가 아니라 **에이전트 네트워크 위에** 둔다. 이 규칙 뒤에는 게이트웨이로 닿지 않는다.
- `remove` 로 뺀다. 내부 네트워크가 아닌 곳에는 `apply` 를 거부한다.

프록시를 켰는데 control plane 이 루프백이 아닌 주소에 바인드하면 기동 시 경고한다 (`control plane is
reachable from isolated agents through the network gateway`). 루프백에 바인드하거나 규칙을 적용한다.

## #399 이전의 모델 provider 기록

#399 전에는 모델 종단을 provider 의 논리 호스트(`api.anthropic.com`, `openai-compat.invalid`) 에 대한
`egress` 로 판정했다. 지금은 provider 이름에 대한 `model` 이다. 권한 저장소에 이미 있는 기록은 고쳐 쓰지
않는다:

- 두 호스트에 대한 `egress` **회수** (`effect: deny`) 는 여전히 모델 종단을 끊는다 — 레지스트리가 그것을
  그 provider 의 `model` 회수로 세므로 업그레이드가 회수를 조용히 풀지 않는다. `api.anthropic.com` 으로의
  CONNECT 터널도 여전히 끊는다. 새 형식으로 옮기려면 같은 에이전트에 `model` / `anthropic`
  (또는 `openai-compat`) 을 회수한 뒤 옛 기록을 되돌린다 (**되돌리기** 또는
  `DELETE /v1/access/rules/{rule_id}`).
- 두 호스트에 대한 `egress` **부여** (`effect: allow`) 는 더 이상 모델 종단을 열지 않는다 — 그것이 결함이었다.
  부여는 모두 만료가 있어 스스로 끝나고, 그때까지는 예전처럼 `api.anthropic.com` 으로의 CONNECT 터널만
  연다. 할 일은 없지만 터널이 필요 없으면 되돌린다.
- `spec.model` 에 provider 를 선언하지 않고 `runtime.egress` 나 그런 부여로만 모델에 닿던 에이전트는 이제
  모델 호출이 `403 ACC_001` 이다. provider 를 선언하고 재배포한다.
- 상한의 `egress` 에 `api.anthropic.com` / `openai-compat.invalid` 가 있으면, CONNECT 터널을 뜻한 것이 아니라면
  지운다 — 이제 모델 접근과 무관하다.

이것은 `api.anthropic.com` · `openai-compat.invalid` 에 대한 `egress` 회수라면 **만든 시점과 무관하다** —
업그레이드 전이든 뒤든 그 provider 의 `model` 판정도 막는다. 터널만 막는 회수는 없다. 터널만 막으려면
그 호스트를 에이전트의 `runtime.egress` 에서 빼고 (선언 변경) 그 호스트에 대한 부여를 되돌린다 — 모델은
건드리지 않는다.

모델 호출이 거부돼 원인을 찾을 때: **최근 거부** / `denials` 에는 kind `model`, target 은 provider 이름,
`decided_by: operator` 로 뜨지만 `rules` 에는 `model` 기록이 없다 — 회수는 provider 의 옛 호스트에 대한
`egress` 기록이다.

기록 찾기: `GET /v1/access/agents/{name}` 의 `rules` 에서 kind 가 `egress` 이고 target 이 두 호스트 중 하나인 것.

## #740 이전의 결정 provider 기록

#740 전에는 결정 provider 종단을 `<provider>.decision.invalid` 에 대한 `egress` 로 판정했다. 지금은
provider 이름 (`jev`) 에 대한 `decision` 이고, 선언은 매니페스트의 `spec.decision.provider` 뿐이다. 권한
저장소에 이미 있는 기록은 고쳐 쓰지 않는다:

- `<provider>.decision.invalid` 에 대한 `egress` **회수** (`effect: deny`) 는 여전히 그 결정 provider 를
  끊는다 — 레지스트리가 그것을 `decision` 회수로 세므로 업그레이드가 회수를 조용히 풀지 않는다. 만든 시점과
  무관하다. 새 형식으로 옮기려면 같은 에이전트에 `decision` / `<provider>` 를 회수한 뒤 옛 기록을 되돌린다.
- `<provider>.decision.invalid` 에 대한 `egress` **부여** (`effect: allow`) 는 더 이상 결정 종단을 열지 않는다.
  다른 것도 열지 않는다 — CONNECT 창구는 `.invalid` 목적지를 모두 거절한다. 스스로 만료되며, 목록을 정리하고
  싶으면 되돌린다.
- `spec.decision` 없이 `runtime.egress: [<provider>.decision.invalid]` 나 그런 부여로만 결정 provider 에 닿던
  에이전트는 이제 `403 ACC_001` 이고 쓰임은 원래 경로로 간다 (unavailable). 판정이 필요하면 `spec.decision` 을
  선언하고 재배포한다.
- `runtime.egress` 와 상한의 `egress` 에 있는 `<provider>.decision.invalid` 는 지운다 — 이제 아무 뜻이 없다.

결정 호출이 거부됐는데 `rules` 에 `decision` 기록이 없으면 회수는 `<provider>.decision.invalid` 에 대한
`egress` 기록이다.

## 이그레스를 기록 모드에서 강제 모드로 옮기기

강제를 두 단계로 켜서, 선언되지 않은 목적지가 장애가 아니라 로그 줄로 드러나게 한다. 프록시는 기동 때
`AAESTRO_EGRESS_MODE` (`record` 또는 `enforce`, 기본 `enforce`, 그 밖의 값은 기동 실패) 를 읽는다. 모드별
동작은 API 문서의 [이그레스 강제](../api.md#이그레스-강제) 절.

1. **`record` 로 운영한다.** 이그레스 프록시에 `AAESTRO_EGRESS_MODE=record` 를 주고 다시 띄운다. 배포된
   모든 에이전트의 사용 주기 하나를 다 지날 때까지 둔다 (가장 느린 주기 작업을 덮는 기간). 거부된 호출도
   통과한다.
2. **거부를 모은다.** 프록시가 거부마다 경로별 WARN 한 줄을 남긴다:
   - `egress denied but recorded only` (CONNECT 목적지, 필드 `mode_egress=record`)
   - `mcp call denied but recorded only` (원격 MCP 도구)
   - `provider call denied but recorded only` (모델 · 결정 provider)

   `agent` · `resource` · `target` (모두 로그 필드이고 `decision=deny`, `decision_source`, `decided_by` 가
   함께 실린다) 로 묶는다. `decided_by=default` 인 서로 다른 세 값의 조합 하나가 빠진 선언 하나다.
   그 밖의 `decided_by` (`operator` 또는 권한 에이전트 이름) 는 `record` 모드가 통과시키고 있는 회수다 (아래 경고). 신원을 모르는 호출
   (`... identity refused`) 과 레지스트리에 닿지 못한 호출 (`... undecidable`, `ACC_002`) 은 두 모드 모두
   거부하므로 이 목록에 들지 않는다.
3. **정당한 것을 선언한다.** `egress` 대상은 에이전트 매니페스트의 `runtime.egress` 에 호스트를 더하고 그
   에이전트를 다시 배포한다 (매니페스트 새 버전). 모델 · 결정 provider 는 `runtime.egress` 가 아니라
   `spec.model` / `spec.decision.provider` 로만 선언한다. 설명할 수 없는 목적지는 선언하지 말고 무엇이
   불렀는지 먼저 찾는다.
4. **조용해질 때까지 반복한다.** 허용하려는 목적지에 대해 한 주기 동안 `recorded only` 줄이 나오지 않을
   때까지 `record` 를 유지한다.
5. **`enforce` 로 바꾼다.** `AAESTRO_EGRESS_MODE=enforce` 로 두거나 변수를 지우고 프록시를 다시 띄운다.
   이제 거부는 `egress denied` (`mcp call denied`, `provider call denied`) 와 `error_code=ACC_001` 로
   남고 호출자는 `403` 을 받는다.

### 되돌리기

전환 직후 몇 시간은 `ACC_001` 거부 줄과 `aaestro_access_decisions_total{decision="deny"}` 를 본다. 정당한
트래픽이 거부되면 `AAESTRO_EGRESS_MODE=record` 로 다시 두고 프록시를 다시 띄운다 — 호출은 다시 통과하고
거부는 계속 기록된다 — 그리고 2 단계로 돌아가 빠진 선언을 찾는다. `AccessGrantRefusalsSpike` 를 계기로
삼지 않는다: 그 알림은 이그레스 거부가 아니라 거절된 *부여* (`aaestro_access_grants_total{op="refuse"}`) 를
센다 ([incident-response.md](incident-response.md#accessgrantrefusalsspike)).

**`record` 모드는 회수한 트래픽도 통과시킨다.** `record` 모드의 프록시는 신원이 확인된 에이전트의 거부를
무엇이 내렸든 모두 통과시킨다 — 운영자가 회수한 목적지 · MCP 도구 · provider (위의 긴급 회수) 도 프록시가
`record` 인 동안 다시 닿는다. 회수 기록은 레지스트리에 그대로 남고, 프록시가 `enforce` 로 돌아가면 다시
적용된다. `record` 로 바꾸기 전에 `GET /v1/access/agents/{name}` → `rules` 에서 살아 있는 회수를 확인하고,
반드시 막혀 있어야 하는 회수가 있으면 해당 에이전트를 대신 멈춘다 (`docker stop` 또는 배포 해체). `record` 는
상시 상태가 아니라 짧은 진단 구간으로만 쓴다.

## 권한을 넓힐 때

운영자는 부여하지 않는다. 작업 에이전트가 A2A 로 권한 에이전트에게 요청하고, 레지스트리가 줄 수 있는
범위를 그룹의 `spec.access.ceiling`(과 `global` 의 것) 안으로 제한한다. 더 허용하려면 그룹 선언의
상한을 바꾼다 — 권한 에이전트도, 요청도 그것을 바꾸지 못한다.
[권한 에이전트](../api.md#권한-에이전트) 참조.

**사용자 에이전트**를 겨냥한 넓히기는 바로 적용되지 않는다 (#1183): 대기 기록 (`effect: "pending"`,
`GET /v1/access/agents/{name}` 의 `rules` 에 보인다) 으로 기다린다. `POST /v1/access/rules/{rule_id}/approve`
로 승인하거나 (상한 · TTL · 회수를 다시 검사한다) `DELETE /v1/access/rules/{rule_id}` 로 거절한다 (이미 닫힌 대기면 `409` `ACC_004` — 승인이 남긴 허용 기록이 있는지
그 에이전트의 `rules` 로 확인한다). 아무도
결정하지 않은 대기는 `expires_at` 과 `access.ask_timeout_s` 중 먼저 오는 때부터 승인할 수 없다 (`409` `ACC_004`).

무엇이 기다리는지 보려면 (#1207): Web UI 의 **권한** 탭이 승인 대기 부여를 마감과 함께 보여 주고, API 는
`GET /v1/access/pending-grants`, CLI 는 `aaestro grant-pending` 뒤에 `aaestro grant-approve <rule_id>` 또는
`aaestro grant-reject <rule_id>` (`DELETE`) 다. 그 사이 대상 에이전트가 삭제된 부여의 승인은 `404` `NF_001`
(`details.missing: "agent"`) 이므로 거절한다.

## 함께 보기

- [incident-response.md](incident-response.md) — 알림과 1차 대응
- [권한 레지스트리 API](../api.md#권한-레지스트리)
