# 채널 게이트웨이

한국어 | **[English](../en/channels.md)**

채널 게이트웨이는 메신저 (Slack, Telegram) 를 Aaestro 에 잇는다. 허용된 대화의 메시지 하나가
그래프 run 이나 에이전트 직접 호출을 시작하고, 에이전트의 답은 그 대화로 돌아간다. 규칙 수준의
문구는 [`.claude/rules/03-protocol-integration.md`](../../.claude/rules/03-protocol-integration.md)
에 있고, 이 문서는 운영자 안내다.

## 1. 무엇이고 경계는 어디인가

게이트웨이는 별도 프로세스 (`python -m aaestro.channels`) 다. 이그레스 프록시처럼 **전달 전용
경계** 다:

- 도구를 호스팅하지 않고 에이전트 · 프로토콜 세션 (A2A, MCP) 을 갖지 않는다.
- 플랫폼 자격 (Slack 토큰, Telegram 봇 토큰) 은 이 프로세스만 쥔다. 에이전트 · control plane ·
  선언 파일에는 값이 없다 — 선언은 환경 변수 키 이름만 적고, 프로세스가 그것을 읽는다.
- control plane 에는 **채널 범위 토큰** 으로 정해진 몇 라우트만 닿는다 (5절). 에이전트 컨테이너와는
  직접 통신하지 않고, 직접 호출도 control plane 의 direct invoke 라우트를 거친다.
- 메시지 본문은 신뢰하지 않는 입력이다 (8절).

```
Slack / Telegram ──▶ 게이트웨이 ──▶ control plane ──▶ 그래프 run   (POST /v1/runs)
                          ▲                      └──▶ 에이전트     (POST /v1/agents/{name}/invoke)
                          └──────── 응답 (direct invoke 만) ◀──────┘
```

## 2. 채널 선언

채널은 선언 파일 `channels/<name>.yaml` 이다 (카탈로그 루트는 `registry.roots.channels` 이고 제공되는
설정에서는 `./channels`). 게이트웨이 프로세스 하나가 거기서 찾은 선언마다 adapter 하나를 돌린다.
선언이 하나도 없으면 기동하지 않는다.

Slack (Socket Mode):

```yaml
apiVersion: aaestro/v1
kind: Channel
metadata:
  name: ops-slack
  version: 0.1.0
  description: Slack workspace entry point

spec:
  platform: slack
  secrets:
    app: SLACK_APP_TOKEN          # xapp- token — opens the Socket Mode connection
    bot: SLACK_BOT_TOKEN          # xoxb- token — sends replies
  bindings:
    - match: {chat: C0123456789}  # a channel id
      target:
        graph: research-pipeline
        input_key: query
        result_key: report        # state field sent back when the run completes
      deliver: [run_result, run_failed]
    - match: {direct: true}       # direct messages to the bot
      target:
        agent: researcher
        input_key: query
        reply_key: findings
  users:
    allow: [U0123456789]
```

Telegram (long polling):

```yaml
apiVersion: aaestro/v1
kind: Channel
metadata:
  name: ops-telegram
  version: 0.1.0
  description: Telegram bot entry point

spec:
  platform: telegram
  secrets:
    bot: TELEGRAM_BOT_TOKEN
  bindings:
    - match: {direct: true}
      target:
        agent: researcher
        input_key: query
        reply_key: findings
  users:
    allow: ["123456789"]
```

두 파일 모두 `ChannelManifest` (`src/aaestro/core/channel.py`) 검증을 통과한다:

```bash
uv run python -c "import yaml; from aaestro.core.channel import ChannelManifest; \
ChannelManifest.model_validate(yaml.safe_load(open('channels/ops-slack.yaml')))"
```

### 필드

| 필드 | 뜻 |
|---|---|
| `spec.platform` | `slack` 또는 `telegram` |
| `spec.secrets.bot` | 봇 토큰을 담은 env 키 이름. 필수 |
| `spec.secrets.app` | Slack 앱 수준 토큰을 담은 env 키 이름. `slack` 은 필수, `telegram` 은 금지 |
| `spec.bindings[]` | 하나 이상. `match` 가 대화를 고르고 `target` 이 메시지가 시작할 일을 정한다 |
| `match.chat` | 플랫폼 chat id (Slack 채널 id, Telegram chat id) |
| `match.direct` | `true` — 다이렉트 대화. 바인딩마다 `chat` / `direct` 중 정확히 하나 |
| `target.graph` / `target.agent` | 정확히 하나. 그래프는 run 을 시작하고, 에이전트는 직접 호출한다 |
| `target.deployment` | 선택. 제출하거나 호출할 배포 id |
| `target.input_key` | 필수. 메시지 본문이 이 입력 키의 값으로 간다 |
| `target.reply_key` | 선택, 에이전트 대상만. 이 출력 키의 값을 대화로 돌려보낸다 |
| `target.result_key` | 선택, 그래프 대상만. `deliver: [run_result]` 가 돌려보내는 최종 state 필드 |
| `deliver` | 선택, 그래프 대상만, 기본 `[]`. 게이트웨이가 제출한 run 이 끝났을 때 돌려보낼 것: `run_result` (`target.result_key` 필요) · `run_failed` (3절 9) · `approval_request` — 승인 게이트 알림 (10) |
| `spec.users.allow` | 채널을 쓸 수 있는 플랫폼 사용자 id. 빈 목록은 아무도 허용하지 않는다 |
| `spec.users.approvers` | 선택, 기본 `[]`. 게이트 알림의 승인 · 반려 버튼을 누를 수 있는 사용자. `allow` 의 부분집합이어야 하고 중복은 안 된다. 비어 있으면 알림에 버튼이 없다 |

채널은 그룹에 속하지 않는다: 선언에 그룹 필드가 없고 그룹 도달성 규칙도 없다. 채널은 전달만 하는 운영자
자산이고, 그룹은 리소스 스코프이지 연결 권한이 아니다. 바인딩은 어느 그룹의 그래프 · 에이전트든 대상으로 삼는다.

### 검증 규칙

- 모르는 키는 어디서든 거절한다. id (`chat`, 사용자 id, `deployment`, 키) 는 비어 있지 않고 128자
  이하이며 출력 가능한 문자만, 앞뒤 공백 없음이어야 한다.
- `secrets.app` 과 `secrets.bot` 은 서로 다른 키여야 하고, 키는 `AAESTRO_` 로 시작하거나 공백 ·
  `=` · NUL 을 담을 수 없다.
- 바인딩은 위에서부터 맞추고 첫 매치가 이긴다. 앞선 `match` 를 되풀이하면 닿지 않는 선언이라 거절한다.
  어느 바인딩에도 맞지 않는 메시지는 버려지고 `denied` 로 센다.
- `direct` 는 다이렉트 대화만 맞춘다. Slack 그룹 DM 과 채널은 direct 가 아니다.
- `deliver` 와 `result_key` 는 에이전트 대상에서 거절하고, `deliver` 는 같은 종류를 되풀이할 수 없으며,
  `target.result_key` 없는 `run_result` 는 거절한다.

## 3. 메시지에 일어나는 일

1. adapter 가 메시지를 받고, 게이트웨이는 플랫폼에 다음 메시지를 요청하기 **전에** 저장소에
   durable 하게 기록한다. 재전달된 메시지 (같은 플랫폼 id) 는 무시한다.
2. 보낸 사람이 `users.allow` 에 있어야 한다. 아니면 아무것도 돌려보내지 않고 로그 (`CHAN_001`,
   `text_chars` 만 — 본문은 싣지 않는다) 만 남기고 `denied` 로 센다.
3. 처음 맞는 바인딩이 대상을 정한다.
4. **그래프 대상** — 메시지마다 **새 run** 이다. run id 는 결정적이다: `ch-` + `sha256(<채널 이름> NUL
   <delivery key>)` 의 앞 32 hex 문자. 같은 메시지를 다시 제출하면 control plane 이 `GRAPH_006` 으로
   거절하고, 이미 제출된 것으로 센다. 입력은 `{<input_key>: <메시지 본문>}` 이다.
   - `target.deployment` 가 있으면 그 배포로 간다.
   - 없으면 배포 목록을 읽어 그 그래프의 `ready` 또는 `degraded` 배포가 **정확히 하나** 여야 한다.
     없거나 여럿이거나, `target.deployment` 가 없는 배포면 대상 없음이다 (6 참조).
5. **에이전트 대상** — control plane 의 direct invoke 로 에이전트를 부른다 (`target.deployment` 가
   있으면 `?deployment=`). 여기서 `NF_001` · `RT_010` 이 나면 대상 없음이다 (6 참조). 태스크가 완료되고 `reply_key` 가 있으면 그 키의 출력 값을 같은 대화로
   돌려보낸다 (Slack: 원래 스레드에, Telegram: 원 메시지에 대한 답장으로). 문자열이 아닌 값은 JSON 으로
   보내고 본문은 3500자와 플랫폼 메시지 한도 안에서 자르고 끝에 `(truncated)` 를
   붙인다. `reply_key` 가 없거나 출력에 그 키가 없으면 응답이 없다 (키가 없는 경우는 경고 로그).
6. **대상 없음.** 대상 배포의 존재는 기동 때가 아니라 메시지를 넘기는 시점에 확인한다 (배포는 나중에 뜰
   수 있다). 없으면 — 그래프 대상은 제출에 대한 control plane 의 `NF_001` · `RT_010` 이거나 배포 목록의 일치가 0개 또는 여럿,
   에이전트 대상은 direct invoke 의 `NF_001` · `RT_010` — 게이트웨이는 그 대화에 고정 문구
   `The target of this channel is not deployed right now.` 만 보내고 (control plane 의 것은 싣지 않고,
   재전송 없음), 경고 로그 `channel target is not deployed` (`target_kind`: `graph` | `agent`,
   `error_code`) 를 한 번 남기며 `aaestro_channel_messages_total{direction="inbound", status="failed"}`
   로 센다. 그래프 대상도 이 경우에는 안내를 보낸다.
7. 에이전트 태스크 (또는 호출 자체) 가 실패하면 그 메시지가 온 chat (그룹 바인딩이면 그룹) 으로 짧은 안내 `The request could not be completed
   (<에러 코드>).` 를 보낸다. 코드는 알려진 Aaestro 코드일 때만 붙는다. 그 밖의 것 — 메시지 ·
   details · 본문 — 은 보내지 않는다. 그 밖의 그래프 실패는 안내를 보내지 않는다.
8. 결과와 무관하게 메시지는 done 으로 표시된다 — 재시작이 실패한 메시지를 되풀이하지 않게.
9. **run 결과** (#1081). 바인딩이 `deliver` 를 선언하면 제출한 run (control plane 에 이미 있던 run,
   `GRAPH_006` 도) 을 지켜볼 목록에 기록한다. 별도 태스크가 지켜보는 run 마다 control plane 에
   `GET /v1/runs/{run_id}` 를 묻는다 — 감시를 시작하고 첫 1분은 5초 주기, 그 뒤는 간격을 두 배씩 (10 · 20 · 40초,
   최대 60초) 늘려 끝나지 않는 run (service run · 긴 승인 대기) 을 매 주기 묻지 않는다. 수신 · 기록 · 제출은 이 태스크와 따로 돌고, 조회 실패는 로그
   (WARN `channel run delivery check failed`, `error_code`) 를 남기고 다음 주기에 다시 묻는다. control
   plane 은 게이트웨이를 부르지 않는다 — 게이트웨이가 죽어 있어도 run 은 끝난다. run 이 끝났으면 그 대화에
   대한 **현재** 선언의 바인딩이 정한다:
   - `completed` 이고 `run_result` 를 선언했으면 — 최종 state 필드 `target.result_key` 의 값을 대화로
     보낸다 (평문 — 이스케이프는 adapter 가 한다. 문자열이 아닌 값은 JSON). 플랫폼이 통째로 싣지 못하는
     글 (Telegram: UTF-16 4096 단위, Slack: `&` `<` `>` 이스케이프 뒤 4000자) 은 표시까지 들어가게 잘리고
     `(truncated)` 로 끝난다. 필드가 없거나 null 이면 `The run completed, but its result is not available.`
     을 보낸다.
   - `failed` 이고 `run_failed` 를 선언했으면 — `The request could not be completed (<error code>).`. 코드는
     알려진 Aaestro 코드일 때만. message · details · trace 는 보내지 않는다.
   - 그 밖 (`deliver` 에 없는 종류, 더는 맞지 않는 바인딩, `stopped`, `halted`, control plane 이 모르는
     run — `NF_001`) 은 보내지 않고 지켜보기를 끝낸다.
10. **승인 게이트** (#1083). 바인딩이 `deliver: [approval_request]` 를 선언하면 제출한 run 이
    `waiting_human` 이 될 때 알림이 한 번 간다 (`approval_request` 만 선언해도 run 을 지켜본다 — 계속
    지켜본다). 알림은 평문이고 노드 id · 게이트 종류 (`before` / `after`) · 마감 (있으면 UTC ISO) ·
    `AAESTRO_CHANNEL_UI_URL` 이 있으면 UI 주소를 싣는다 (플랫폼 한도를 넘으면 링크를 뺀다). **state 값은
    보내지도 로그에 남기지도 않는다.** run 조회의 `pending` 으로 이미 알린 대기인지 판단하므로
    `GET /v1/runs/{run_id}/gate` 는 게이트마다 한 번만 부르고 (조회 주기마다 부르지 않는다), 그 사이
    결정돼 `NF_001` 이면 조용히 넘어간다. 같은 run 의 다음 게이트 (다른 노드 · service 의 다음
    iteration) 는 다시 알린다.
    - `spec.users.approvers` 가 비어 있지 않으면 알림에 `Approve` · `Reject` 버튼 둘이 붙는다 (값
      `approve:<gate_id>` · `reject:<gate_id>`).
    - 눌림은 승인자만 처리한다. `allow` 에는 있지만 `approvers` 에 없는 사용자는 로그 (WARN `channel
      decision from a user outside the approvers`, `error_code=CHAN_001`) 와 `denied` 계수만 남고 응답이
      없다. 눌림은 이 채널이 그 대화에 알린 게이트여야 한다 — 아니면 로그와 `failed` 계수만 남고
      control plane 에 닿지 않는다.
    - 승인자의 눌림은 `POST /v1/runs/{run_id}/decisions` 를 한 번 부른다 (`gate_id`, `verdict`
      `approve` | `reject`, `by` = `channel:<채널 이름>:<플랫폼 사용자 id>`). 재시도하지 않는다 — 접수된 뒤의
      재시도는 `GRAPH_006` 이 된다. 성공하면 스레드에 `Decision recorded: <verdict>.`, `GRAPH_006` (이미
      결정 · 대기 아님) 이면 `This approval has already been decided.` 를 보낸다. 그 밖의 실패는 로그
      (코드만) 와 `failed` 계수만 남고 응답이 없다. 버튼은 `edit` 를 제공하지 않는다.

> **아직 구현되지 않음 (#367):** 같은 스레드의 후속 메시지는 진행 중인 run 을 steer 하지 않고 또 하나의
> run 을 시작한다.

## 4. 전달 보장

- **최소 한 번 수신 + 중복 제거.** inbox 키는 (채널, 플랫폼 메시지 id) 다. adapter 는 게이트웨이가
  기록한 뒤 **다음** receive 호출에서야 플랫폼에 확인한다. 기록이 실패하면 게이트웨이는 다시
  받지 않고 멈춘다.
- **재시작 복구.** 저장소에 `pending` 으로 남은 메시지는 재시작 뒤 다시 처리한다. 그래프 제출은 멱등
  (같은 run id) 이다. direct invoke 는 **at-most-once** 다: 호출 전에 메시지를 `invoking` 으로
  표시하고, 재시작이 그 표시가 남은 메시지를 만나면 에이전트를 다시 부르지 않고 먼저 닫은 뒤 대화에 실패 안내를
  많아야 한 번 보낸다. 대가: 표시 뒤 호출 전에 죽어도 그 메시지는 처리되지 않는다 (안내만 간다). 닫지 못하면
  안내를 보내지 않고 다음 재시작이 다시 시도한다. 닫은 뒤 안내 전에 죽거나 안내 전송이 실패하면 안내가
  유실된다. 표시를 쓰지 못하면 아무것도 부르지 않고 메시지는 `pending` 으로 남아 다음 재시작이 처리한다.
- **재시도.** 배포 목록 읽기와 run 제출은 일시적 네트워크 실패를 재시도한다 (세 번). direct invoke 와
  응답 전송은 재시도하지 않는다. 응답 실패는 로그와 지표 (`outbound`/`failed`) 로 남고, 처리한
  메시지를 되돌리지 않는다.
- **게이트 알림도 at-most-once 다.** 보내기 전에 알림 행 (`gate_notices`) 을 쓴다. 플랫폼이 받지 않은 것이
  확실한 실패만 다음 조회 주기에 다시 보내고, 그 게이트가 아직 run 의 대기 게이트일 때만이다.
- **run 결과는 at-most-once 다.** 게이트웨이는 보내기 **전에** 그 run 을 저장소에 `sending` 으로 쓴다.
  쓰지 못하면 보내지 않고, 재시작은 `sending` 으로 남은 run 을 다시 보내지 않는다. 플랫폼이 받지 않은 것이
  확실한 실패 — `CHAN_002` (HTTP 429) 또는 연결 전 실패 (`details.cause` 가 `ConnectError` / `ConnectTimeout`)
  — 만 다음 조회 주기에 다시 보낸다 (1분 넘게 지켜본 run 은 최대 60초 늦을 수 있다). 그 밖의 실패 (timeout, 요청이 나간 뒤의 오류) 는 로그 (WARN
  `channel run delivery failed`, `kind` · `error_code` · `cause` · `retried`) 와 지표 (`outbound`/`failed`)
  로만 남고 다시 보내지 않는다.
- 제출이 접수된 run 의 기록 (대화 → run 매핑이나 감시) 이 실패하면 메시지를 done 으로 닫지 않고 `pending`
  으로 둔다 (ERROR `channel run not recorded, message left pending`, `run_id` · `error_code`). 다음 재시작이
  같은 run id 로 다시 제출해 `GRAPH_006` 을 받고 그때 감시를 기록한다.
- 저장소는 중복 제거용 delivery key, 대화 → run 매핑, run 전달 행을 계속 보관한다. 메시지 본문은 done 이
  되면 지운다.

## 5. 실행

```bash
uv sync --extra channels            # Slack Socket Mode 용 websockets
python -m aaestro.channels
```

### 이미지

`make build` 가 `deployments/docker/channel-gateway.Dockerfile` 로 `aaestro/channel-gateway:<IMAGE_TAG>` 를
굽는다 (`runtime-common` 에 `channels` extra — 이미지에는 `deployments/docker/image-sources.toml` 의
`[channels]` 에 적힌 aaestro 소스만 남는다). uid 1000 으로 돌고 진입점은 `python -m aaestro.channels`,
이미지 기본 env 는 `AAESTRO_REPO_ROOT=/repo` · `AAESTRO_CHANNEL_STORE=/var/lib/aaestro/channels.db` 다.

- 저장소 (선언) 를 `/repo` 에 읽기 전용으로 마운트한다. 게이트웨이는 읽기만 한다.
- `/var/lib/aaestro` 에 볼륨을 마운트한다. 없으면 컨테이너를 교체할 때 저장소가 사라져 재전달된 메시지의
  중복 제거가 유지되지 않는다.
- HEALTHCHECK 는 `AAESTRO_METRICS_PORT` (기본 `9090`) 의 `/metrics` 를 요청한다.

```yaml
# compose 조각 — <꺾쇠> 값은 자리 표시
services:
  channel-gateway:
    image: aaestro/channel-gateway:<IMAGE_TAG>
    read_only: true
    user: "1000:1000"
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    environment:
      AAESTRO_CHANNEL_CONTROL_URL: <이 컨테이너에서 닿는 control plane URL>
      AAESTRO_CHANNEL_TOKEN: <채널 토큰>
      SLACK_APP_TOKEN: <앱 수준 토큰>     # 키 이름은 선언이 정한다
      SLACK_BOT_TOKEN: <봇 토큰>
    volumes:
      - <저장소 체크아웃>:/repo:ro             # channels/<name>.yaml 을 여기서 읽는다
      - channel-data:/var/lib/aaestro        # 재시작을 넘어 중복 제거를 유지
    tmpfs:
      - /tmp:size=16m
volumes:
  channel-data:
```

### 환경 변수

설정은 전부 환경에서 읽고 설정 파일은 읽지 않는다. 모르는 `AAESTRO_CHANNEL_*` 키나 빠진 필수 키는
기동을 막는다 (`CFG_001`).

| 키 | 필수 | 뜻 |
|---|---|---|
| `AAESTRO_CHANNEL_CONTROL_URL` | 예 | control plane 기본 URL |
| `AAESTRO_CHANNEL_TOKEN` | 예 | 채널 토큰 (아래) |
| `AAESTRO_CHANNEL_STORE` | 예 | 게이트웨이 저장소 SQLite 파일 (`0600` 으로 만든다) |
| `AAESTRO_CHANNEL_UI_URL` | 아니오 | 승인 게이트 알림에 싣는 UI 주소 (UI 첫 화면, run 별 링크 없음). `http://` · `https://` 만 받고 그 밖은 `CFG_001`. 없으면 링크를 뺀다 |
| `AAESTRO_CHANNEL_TELEGRAM_API_BASE` | 아니오 | 자체 호스팅 Telegram Bot API 서버의 기본 URL. `http://` · `https://` 만 받고 그 밖은 `CFG_001`. 없으면 `https://api.telegram.org` |
| `AAESTRO_REPO_ROOT` | 예 | 선언을 읽을 저장소 루트 |
| `AAESTRO_REGISTRY_ROOT_<NAME>` | 아니오 | 레지스트리 루트 재지정. 예: `AAESTRO_REGISTRY_ROOT_CHANNELS`. 모르는 이름이나 빈 값은 `CFG_001` |
| `AAESTRO_METRICS_PORT` | 아니오 | 메트릭 포트 (기본 `9090`, `0` 은 임시 포트) |
| `AAESTRO_LOG_LEVEL` / `AAESTRO_LOG_FORMAT` | 아니오 | 로그 레벨 (기본 `INFO`) 과 형식 (기본 `json`, 다른 값은 콘솔용 pretty 출력) |
| 선언한 `secrets.app` / `secrets.bot` 키 | 예 | 플랫폼 자격. 빠지면 `CFG_002` 로 기동이 멈춘다 (키 이름만 싣는다) |

### 채널 토큰

control plane 의 `orchestrator.channel_token` (환경 override `AAESTRO_ORCHESTRATOR__CHANNEL_TOKEN`) 을
정하고 같은 값을 게이트웨이에 `AAESTRO_CHANNEL_TOKEN` 으로 준다. 이 토큰은 아래 라우트에만 닿고, 다른
라우트는 `401` 이다:

- `GET /v1/deployments`
- `POST /v1/runs`
- `POST /v1/agents/{name}/invoke`

그리고 **채널이 직접 제출한 run** (run 기록의 `submitted_by=channel`) 에 한해:

- `GET /v1/runs/{run_id}`
- `GET /v1/runs/{run_id}/gate`
- `POST /v1/runs/{run_id}/decisions`
- `POST /v1/runs/{run_id}/steer`

운영자가 제출한 run · 모르는 run · 기록이 없는 `direct-` run 에 이 넷을 부르면 채널 토큰이 다른 운영자
라우트에서 받는 것과 같은 `401` 이다 — run 이 있는지 드러나지 않으므로 채널 토큰이 유출돼도 운영자의
run 은 보거나 결정하지 못한다. run 목록 · drain · cancel · resume · fork · checkpoints 는 여전히 채널
토큰에 닫혀 있다. 게이트웨이는 run 결과 (#1081) · 게이트 알림 (#1083) 에 앞의 둘을, 승인자 버튼에
결정 라우트를 쓴다. steer 는 아직 쓰지 않는다 (#1084).

이 범위로도 할 수 있는 것: **어느** 배포에든 run 을 제출하고, run id 를 고르고, **어느** 에이전트든
직접 호출하고, 컨테이너 id · 이미지 · 포트가 든 배포 목록을 본다. 게이트웨이 프로세스의 자격으로
다룬다.

규칙:

- `orchestrator.control_token` · `orchestrator.access_enforcer_token` 과 **달라야** 한다. 같으면 설정
  로드가 실패한다.
- 게이트웨이가 낸 run · direct 호출은 control plane 로그에 `submitted_by=channel` 로 남는다 (운영자
  토큰은 `operator`). run 기록은 제출 주체 (`submitted_by`: `operator` | `channel`) 를 처음 기록 때
  남기고 재개가 덮지 않는다. fork run 은 운영자 것 (fork 는 운영자 전용) 이고, 필드가 없던 옛 기록도
  운영자 것이다.
- 결정 · steer 감사 로그 줄에는 `submitted_by` (run 의 제출 주체) 와 `requested_by` (`channel` |
  `operator`, 요청한 토큰) 가 실린다. 본문을 거절한 줄 (JSON 이 아니거나 키가 중복된 본문, 잘못된
  `by` · `gate_id`) 도 같다. run 의 기록이 없으면 (운영자가 모르는 run 에 보낸 요청) `requested_by` 만
  싣는다. 값 (`reason` · steer 본문) 은 싣지 않는다. 결정의
  `requested_by` 는 만료 (`approval_timeout_s`) 로 닫힌 게이트면 `system`, 대기 중 run 의 drain 이 닫은
  게이트면 `operator` 다. steer 는 접수 때 INFO `run steer queued` 줄도 남기고 거절 줄과 같은 필드를 싣는다.
- 채널 토큰이 운영자의 run · 모르는 run 에 네 라우트를 불러 `401` 로 거절되면 control plane 이 WARN
  `channel run access refused` (`requested_by=channel`, `reason`) 를 남긴다. 경로의 run id 는 확인되지 않은
  호출자 문자열이라 싣지 않는다.
- control token 이 없는 control plane 에 채널 토큰을 두면 경고를 남긴다: 모든 호출자가 모든 라우트에
  닿으므로 범위가 의미 없다.

## 6. 플랫폼 준비

**Slack** (Socket Mode, 공개 URL 불필요). 아래 토큰 · 이벤트 구독 · 권한은 Slack 앱 설정에서 필요한 것이다 (Slack 문서 기준). 게이트웨이는 이를 검사하지 않고, Slack 이 토큰이나 Socket Mode 를 거절할 때만 실패한다:

1. Socket Mode 를 켜고 앱 수준 토큰 (`xapp-…`) 을 만든다 — 연결을 여는 데만 쓴다 (`secrets.app`).
2. 앱을 워크스페이스에 설치해 봇 토큰 (`xoxb-…`) 을 받는다 — 응답 전송에만 쓴다 (`secrets.bot`).
   `chat:write` 권한을 준다.
3. 봇 이벤트 `message.channels`, `message.groups`, `message.im`, `message.mpim` 을 구독하고, 봇을
   들을 채널에 초대한다.
4. 응답은 평문이고 (마크업 끔, `&` `<` `>` 이스케이프) 원래 스레드에 달린다.
5. 버튼 입력을 받으려면 앱 설정에서 **Interactivity & Shortcuts** 를 켠다 (Socket Mode 에서는 Request
   URL 이 필요 없다). 눌림은 `interactive` envelope 으로 오고 메시지와 같이 확인되며, 보낸 사용자가
   허용 목록에 있어야 한다 (아니면 `CHAN_001`). 버튼 라벨은 64자 (Slack 이스케이프 `&` `<` `>` 뒤에는
   75자) 이하, 값은 64바이트 이하이고 넘으면 자르지 않고 보내기 전에 거절한다 (`VAL_002`). 승인자
   (`spec.users.approvers`) 의 눌림은 게이트를 결정하고 (3절 10), 그 밖의 눌림은 무시한다.

저장소에 흔적 없이 건너뛰는 Slack 메시지: 편집 · 삭제 · 입장 등 subtype 이 있는 것, 봇이 쓴 글
(게이트웨이 자신의 응답 포함), 빈 본문. 앱에서 Socket Mode 가 꺼져 있으면 `CFG_002` 로 기동이 실패한다.

**Telegram** (`getUpdates` long polling, webhook 없음):

1. 봇을 만들고 토큰을 받는다 (`secrets.bot`).
2. 봇에 webhook 이 설정돼 있거나 다른 소비자가 polling 하면 안 된다. 그러면 Telegram 이 `409` 로
   답하고 게이트웨이는 `CFG_001` 로 멈춘다.
3. 자체 호스팅 Bot API 서버를 쓰려면 `AAESTRO_CHANNEL_TELEGRAM_API_BASE` 를 정한다. 봇 토큰은 요청 URL 경로 (`/bot<token>/…`) 에 들어가므로 `http://` 기본 URL 은 토큰을 평문으로 보낸다 — 신뢰하는 내부망에서만 `http://` 를 쓴다.
4. 사람이 보낸 텍스트 메시지만 받고, 그 밖의 update 와 봇이 보낸 것은 건너뛴다. 응답은 평문이고 원
   메시지에 대한 답장이며 (포럼 토픽이면 같은 토픽), UTF-16 4096 단위에서 자른다.

## 7. 관측

- 지표: `aaestro_channel_messages_total{platform, direction, status}` — `direction` 은 `inbound` ·
  `outbound`, `status` 는 `completed` · `denied` · `failed` (`denied` 는 허용 목록 밖 사용자 또는 맞는
  바인딩 없음). 시리즈는 기동 때 미리 노출한다.
- 로그 필드: 모든 줄에 `channel`, `platform`. 메시지 줄은 `chat`, `platform_user` 를 더하고 run 제출은
  `run_id`, 에이전트 호출은 `agent` 를 더한다. 실패는 `error_code` 를 싣는다. 메시지 본문은 로그에
  싣지 않고 길이 (`text_chars`) 만 싣는다. run 결과 전송은 `outbound`/`completed` · `outbound`/`failed` 로
  센다. 그 줄은 `channel run delivered` · `channel run delivery failed` · `channel run ended, nothing to
  deliver` · `channel run delivery check failed` 이고 결과 값은 싣지 않는다.
- 에러 코드: `CHAN_001` (허용 목록 밖 사용자 — 로그에만 남고 던지지 않는다), `CHAN_002` (플랫폼 rate
  limit, HTTP 429, retryable, 응답 전송은 재시도하지 않는다). 기동 거부: `CFG_001` (모르는 설정, 읽을
  수 없거나 없는 선언, 지원하지 않는 플랫폼, Telegram polling 충돌), `CFG_002` (자격 미설정 또는
  플랫폼이 거절). 저장소 실패는 `STOR_003`.
- 감사: control plane 이 게이트웨이가 낸 run · direct invoke 를 `submitted_by=channel` 로 남긴다.

## 8. 보안 메모

- 메시지 본문은 신뢰하지 않는다. 바인딩의 `input_key` 값으로만 전달되고, 그래프 · 에이전트 · 배포 ·
  run id 를 고르지 못한다.
- 본문과 토큰은 로그에 남기지 않는다. 에러 details 에는 키 이름과 개수만 싣고 값은 싣지 않는다.
- 저장소 파일은 `0600` 으로 만들고, 메시지 본문은 done 이 되면 지운다.
- `users.allow` 가 비어 있으면 아무도 허용하지 않는다. 발신자 id 는 바인딩을 찾기 전에 먼저 검사한다.
- 게이트웨이에서 에이전트로 가는 네트워크 경로는 없다. 모든 것은 5절의 control plane 라우트를 거친다.

## 9. 알려진 한계와 후속

- 스레드 후속 메시지는 진행 중 run 을 steer 하지 않는다 (#367).
- 지켜보는 service run 은 끝나지 않으므로 60초 간격으로 계속 지켜본다. 간격은 메모리에만 있어 게이트웨이를 재시작하면
  모든 run 을 다시 1분 동안 5초 주기로 묻는다. 그만큼 오래 지켜본 run 의 승인 알림 · 종료 전달 · 재전송은 최대 60초
  늦을 수 있다.
- 승인 버튼은 승인 · 반려만 한다. 대화에서 state 를 고치는 `edit` 는 제공하지 않는다.
- 끝난 행은 정리한다: 시작 직후와 이후 한 시간마다 7일이 지난 행을 지운다 — `done` inbox 행, `sent` / `failed` /
  `closed` run 전달 행, `sent` / `failed` 게이트 알림 (아직 지켜보는 run 의 알림은 남긴다). 아직 처리되지 않은 (`pending` · `invoking`) 메시지의 run 전달 행은
  그 메시지가 닫힐 때까지 남긴다 — 재시작이 같은 run id 로 다시 제출하기 때문이다. `pending` ·
  `invoking` · `watching` · `retry` · `sending` 행과 `conversations` 행은 지우지 않는다. 7일은 플랫폼 재전달 창
  (Slack 봉투 재시도는 몇 분, Telegram 은 확인한 update 를 다시 주지 않고 확인 안 된 것도 최대 24시간만 둔다) 보다
  길어 지운 키의 메시지는 다시 오지 않는다. 그 창을 넘는 재전달은 새 메시지로 처리된다 (보장 밖).
- `aaestro validate` 는 아직 채널 선언을 검사하지 않는다. 잘못된 선언은 게이트웨이가 기동 때 읽고
  거절한다.
