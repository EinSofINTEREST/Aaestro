# 채널 게이트웨이

한국어 | **[English](../en/channels.md)**

채널 게이트웨이는 메신저 (Slack, Telegram) 를 Aaestro 에 잇는다. 대화 (스레드 · 토픽 · chat 전체) 하나는
control plane **세션** (로그인 세션 · MCP 세션이 아니다) 하나에 묶이고, 허용된 대화의 메시지는 그 세션에
전달돼 그래프 run 이나 에이전트 직접 호출을 시작한다. run 결과와 에이전트의 답은 그 대화로 돌아간다. 규칙 수준의
문구는 [`.claude/rules/03-protocol-integration.md`](../../.claude/rules/03-protocol-integration.md)
에 있고, 이 문서는 운영자 안내다.

## 1. 무엇이고 경계는 어디인가

게이트웨이는 별도 프로세스 (`python -m aaestro.channels`) 다. 이그레스 프록시처럼 **전달 전용
경계** 다:

- 도구를 호스팅하지 않고 에이전트 · 프로토콜 세션 (A2A, MCP) 을 갖지 않는다.
- 플랫폼 자격 (Slack 토큰, Telegram 봇 토큰) 은 이 프로세스만 쥔다. 에이전트 · control plane ·
  선언 파일에는 값이 없다 — 선언은 환경 변수 키 이름만 적고, 프로세스가 그것을 읽는다.
- control plane 에는 **채널 범위 토큰** 으로 정해진 몇 라우트만 닿는다 (5절). 에이전트 컨테이너와는
  직접 통신하지 않고, 모든 메시지는 이력 · 큐 · run 을 쥔 control plane 의 세션 라우트를 거친다.
- 메시지 본문은 신뢰하지 않는 입력이다 (8절).

```
Slack / Telegram ──▶ 게이트웨이 ──▶ control plane ──▶ 그래프 run   (POST /v1/sessions/{id}/messages)
                          ▲                      └──▶ 에이전트     (같은 라우트, direct 태스크)
                          └── run 결과 · 에이전트 답 (세션과 run 을 폴링) ◀──┘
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
        history_key: history      # optional — the conversation so far is sent under this key
        history_turns: 20         # optional — keep this many recent turns, fold the rest
        result_key: report        # state field sent back when the run completes
      deliver: [run_result, run_failed]
      followup: steer             # what a message does while a run is in progress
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
| `target.graph` / `target.agent` | 정확히 하나. 그래프는 턴마다 run 을 시작하고, 에이전트는 턴마다 직접 호출한다 |
| `target.deployment` | 선택. 제출하거나 호출할 배포 id |
| `target.input_key` | 필수. 메시지 본문이 이 입력 키의 값으로 간다 |
| `target.history_key` | 선택. 세션의 앞선 턴 (이어받은 뒤에는 이어받은 몫 포함) 이 이 키 아래 목록으로 간다. `input_key` 와 달라야 한다 |
| `target.history_turns` | 선택, 1..1000, `history_key` 필요. 최근 이만큼의 턴만 보낸다. `compactor` 가 있으면 그보다 오래된 턴을 요약으로 접어 함께 보내고, 없으면 뺀다 |
| `target.compactor` / `target.compactor_template` | 선택, 함께, `history_key` 필요. 요약을 쓰는 에이전트와 그 promptset 템플릿 |
| `target.idle_close_s` | 선택, 0 초과 (초). 이만큼 조용한 세션은 control plane 이 닫고 새 세션이 이어받는다 (3절 5) |
| `target.reply_key` | 선택, 에이전트 대상만. 이 출력 키의 값을 대화로 돌려보낸다 |
| `target.result_key` | 선택, 그래프 대상만. `deliver: [run_result]` 가 돌려보내는 최종 state 필드 |
| `followup` | 선택, `new_run` (기본) · `steer` · `ignore`. 세션에 진행 중인 run 이 있을 때 메시지가 하는 일 (아래). 에이전트 대상은 `new_run` 만 받는다 |
| `deliver` | 선택, 그래프 대상만, 기본 `[]`. 게이트웨이가 제출한 run 이 끝났을 때 돌려보낼 것: `run_result` (`target.result_key` 필요) · `run_failed` (3절 9) · `approval_request` — 승인 게이트 알림 (10) · `feedback_prompt` — 완료 메시지의 평가 버튼 (11) |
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
4. **세션.** 게이트웨이는 대화를 control plane 세션에 묶는다. 키는 adapter 가 메시지에서 만드는 `session_key` 다:
   - Slack 스레드 · Telegram 포럼 토픽은 그 자체가 세션이다 (`<채널>:<thread_ts>`, `<chat>:<message_thread_id>`).
   - 스레드가 없는 대화는 chat 전체다 — Telegram chat · DM, Slack 최상위 DM.
   - Slack 채널의 최상위 메시지는 스레드의 뿌리가 되므로 자기 세션 (`<채널>:<ts>`) 을 열고, 그 스레드의 답이 이어간다.

   게이트웨이가 쥐는 것은 `(채널, session_key) → 세션 id` 매핑뿐이다. 이력 · 큐 · 요약 · run 은 control plane
   소관이다 (`GET /v1/sessions/{id}`). 첫 메시지는 세션을 만들고 (`POST /v1/sessions`, 바인딩의 `target`)
   **매핑을 메시지를 보내기 전에 쓴다** — 그 사이에 죽으면 빈 세션 하나가 남고 재처리는 새 세션에 한 번 보낸다.
   메시지는 플랫폼 메시지에서 유도한 `message_id` (`ch-` + `sha256(<채널 이름> NUL <delivery key>)` 의 앞 32 hex
   문자) 로 `POST /v1/sessions/{id}/messages` 에 간다 — 재전달 · 재시작은 이미 있는 턴으로 답을 받고
   **run 이 두 번 뜨지 않는다.** `by` 는 `channel:<채널 이름>:<플랫폼 사용자 id>` 다. run 입력은
   `{<input_key>: <메시지 본문>}` 이고, 선언했으면 `<history_key>` (앞선 턴) 가 더해진다. 대상 배포는 이렇게 정해진다:
   - `target.deployment` 가 있으면 그 배포로 간다.
   - 없으면 control plane 이 그 그래프 (또는 에이전트) 의 `ready` 또는 `degraded` 배포가 **정확히 하나** 여야 한다.
     없거나 여럿이거나, `target.deployment` 가 없는 배포면 대상 없음이다 (7 참조). 배포를 고르지 않은 바인딩의 세션은
     만들 때의 배포에 묶인다. 그 배포가 사라지면 (`NF_001` · `RT_010`) **graph** 바인딩은 지금 준비된 배포로 새 세션을 한 번 연다.
     에이전트 바인딩은 에이전트가 배포되지 않은 동안 세션을 그대로 두고 대상 없음 안내만 보낸다 (7).

   **같은 대화** 의 메시지는 큐에서 꺼낸 순서대로 처리하고, 서로 다른 대화는 병렬이다. 순서는 게이트웨이 프로세스
   하나 안에서만 지킨다. **채널 저장소 하나에는 게이트웨이 하나** — 같은 저장소에 게이트웨이를 둘 이상 띄우는 구성은
   지원하지 않는다 (pending 복구가 같은 메시지를 양쪽에 넣어 안내 · 계수가 두 번 난다).
5. **run 진행 중의 메시지와 이어받기.** 세션의 진행 중 run 은 하나이고, 그동안 온 메시지는 바인딩의 `followup` 을 따른다:
   - `new_run` (기본) — 메시지를 큐에 넣고 현재 run 이 끝나면 다음 run 이 된다. 게이트웨이는 큐에서 기다리는 턴을
     지켜보다가 run 이 채널 토큰에 보인 뒤에만 run 감시로 옮긴다 (control plane 은 턴에 run id 를 쓴 뒤 run 기록을 만든다).
   - `steer` — 진행 중 run 에 메시지를 넘긴다 (다음 턴 경계에서 접수 — 반영 보장은 아니다). 게이트웨이는
     `Your message was passed to the task in progress.` 로 답한다. run 이 받을 수 없으면 (승인 대기 · 노드 사이 ·
     미지원) 새 run 으로 **시작하지 않고** `The task in progress cannot take your message right now; it was not started as a new request.` 로 답한다.
     run 이 접수한 지시만 이후 run 의 세션 이력에 실린다. 전달하는 동안 턴은 `steered` 로 보이고, 그 사이 run 이
     끝나면 다음 run 은 결과를 기다린 뒤 조립된다 (최대 20초 — steer 호출을 총 10초에서 끊고 결과 쓰기 몫 10초 (세션 저장소의 잠금 대기 5초 + 여유) 를
     더했다). 주기 확인은 기다리지 않고 그 세션을 다음 주기로 미룬다. run 이 거절한 지시, 10초를 넘긴 steer 호출 (결과를
     모른다), 20초가 지나도 정해지지 않은 지시 (전달하던 프로세스가 죽음) 는 `ignored` (`ignored_by: followup`) 로
     확정되고 이력에 실리지 않는다 (#1197).
   - `ignore` — 메시지를 기록하고 버린다. 안내는 없다.

   `idle_close_s` 가 지나도록 활동이 없던 세션은 control plane 이 닫고, 메시지는 이어받는 세션에 들어간다
   (응답의 `session_id`). 매핑된 것과 다르면 게이트웨이가 매핑을 옮긴다. 닫힌 세션은 `compactor` 를 선언했으면
   요약되고, 새 세션은 그 요약 (또는 앞 세션의 마지막 몇 턴) 을 `history_key` 에 싣는다. 이어받는 세션 없이 닫혔거나
   (채널 토큰에게 모르는 세션이라 닫혀 있는 경우 포함) 한 세션에 보내면 게이트웨이가 새 세션을 한 번만 열어 거기로 보낸다 —
   처음 보낼 때만이다. 게이트웨이는 메시지를 보낼 세션을 보내기 **전에** inbox 행 (`session_id`) 에 쓰고, 다시 보낼 때는
   대화의 지금 매핑이 아니라 그 세션으로 보낸다 (control plane 의 `message_id` 중복 확인은 준 세션과 그것을 이어받은
   세션만 보고, 다른 메시지가 연 세션은 보지 않는다). 다시 보낼 세션이 이어받는 세션 없이 닫혔으면 (`GRAPH_006`) 새 세션을
   한 번 열어 거기로 보낸다 — control plane 은 사슬 전체에서 `message_id` 를 찾지 못한 뒤에만 그렇게 답하므로 앞선 보내기는
   접수된 적이 없다. 새 세션은 보내기 전에 inbox 행에 쓴다. 갈아 끼우기는 한 번의 처리에 한 번이다 — 새 세션도 닫혔으면 그
   오류가 결과다. 다음 주기가 지금 기록된 세션에서 다시 갈아 끼울 수 있고, 같은 이유로 안전하다 (`GRAPH_006` 마다 그 사슬의
   어느 세션에도 메시지가 없음을 보인다). 닫힘을 확인한 답만 그렇다: control plane 은 그 답에 `details.reason: closed` 를
   싣고 retryable 이 아니다. retryable 인 `GRAPH_006` (`reason: contended` — 넘기기 경합이 control plane 의 재시도 상한까지
   이어져 사슬 끝을 보지 못했다) 이나 그 사유가 없는 `GRAPH_006` (열린 세션에서 제출이 낸 run 의 충돌) 은 처음 보낼 때든
   다시 보낼 때든 새 세션을 열지 않는다: retryable 은 재시도 뒤 메시지를 `pending` 으로 두고 (ERROR `channel message not
   confirmed, message left pending`), 나머지는 영구 실패다 (8). 다시 보낼 세션이 `401` 로 답하면 새 세션을 열지 않는다 (지워진 세션과 거절된
   토큰이 같아 보인다): 메시지는 `pending` 으로 남고 (WARN `channel session of an earlier send is gone, message left pending`)
   아래 상한이 판정한다. 배포가 사라진 경우는 다시 보낼 때도 새 세션으로 갈아 끼운다 — 그 답은 이 메시지의 턴이 run 없이
   `ignored` 로 끝났다는 뜻이다.
6. **답.** 그래프 대상의 run 결과는 9 와 같이 전달한다. 에이전트 대상은 턴마다 direct 태스크이고, 턴이 done 이
   되면 게이트웨이가 세션에서 답을 읽는다 — 그 run 의 assistant 턴이고 `reply_key` 의 출력 값으로 만든다. 확인은
   폴링 (처음 5초 주기, 이후 9 처럼 느려진다) 이라 답이 폴링 간격만큼 늦을 수 있다. 본문은 3500자와 플랫폼 메시지
   한도 안에서 자르고 끝에 `(truncated)` 를 붙인다 (문자열이 아닌 출력 값은 control plane 이 이미 JSON 글로
   바꿨다. Slack: 원래 스레드에 — 스레드 밖 다이렉트 메시지는 chat 전체가 한 세션이라 최상위로 답한다. Telegram: 원 메시지에 대한 답장으로). 빈 답과 실패한 태스크는 구분되지 않는다 —
   둘 다 8 의 실패 안내를 보낸다. `reply_key` 가 없으면 응답이 없다.
7. **대상 없음.** 대상 배포의 존재는 기동 때가 아니라 메시지를 넘기는 시점에 확인한다 (배포는 나중에 뜰
   수 있다). 없으면 — control plane 이 세션 생성 또는 메시지에 `NF_001` · `RT_010` 으로 답한다 — 게이트웨이는 그 대화에 고정 문구
   `The target of this channel is not deployed right now.` 만 보내고 (control plane 의 것은 싣지 않고,
   재전송 없음), 경고 로그 `channel target is not deployed` (`target_kind`: `graph` | `agent`,
   `error_code`) 를 한 번 남기며 `aaestro_channel_messages_total{direction="inbound", status="failed"}`
   로 센다. 그래프 대상도 이 경우에는 안내를 보낸다.
8. **실패.** control plane 이 메시지를 접수했을 수 있는 실패 (retryable 이면 카테고리와 무관, 응답 timeout 포함) 는 같은
   `message_id` 로 재시도한다. 재시도를 다 쓰면 메시지를 실패로 **닫지 않고** 안내 없이 `pending` 으로 둔다 (ERROR
   `channel message not confirmed, message left pending`). 게이트웨이가 도는 동안 다시 처리한다 (아래 pending 복구). 영구 오류만 실패다. 에이전트 대상이거나
   `deliver: [run_failed]` 를 선언한 그래프 바인딩이면 그 메시지가 온 chat (그룹 바인딩이면 그룹) 으로 짧은 안내 `The request could not be completed
   (<에러 코드>).` 를 보낸다. 코드는 알려진 Aaestro 코드일 때만 붙는다. 그 밖의 것 — 메시지 ·
   details · 본문 — 은 보내지 않는다 (대상 없음은 7 의 별도 안내). 다른 그래프 바인딩은 실패 안내를 보내지 않는다.
   영구 실패는 결과와 무관하게 done 으로 표시된다 — 재시작이 실패한 메시지를 되풀이하지 않게.
   처리 한 번의 회신 (이 안내, 7 의 미배포 안내, 5 의 steer 안내, 결정 · 평가 · 코멘트의 답) 은 메시지를 done 으로 닫은 **뒤에**, 닫은
   처리만 보낸다: 닫기가 실패하면 아무것도 보내지 않고 `pending` 으로 남으며, 다음 처리가 자기 회신을 한 번 보낸다 (control
   plane 이 턴으로 답하는 재전송은 다른 회신을 보낼 수 있다 — 예를 들어 미배포 안내 대신 실패 안내). 닫은 뒤 보내기가
   실패한 회신은 다시 보내지 않는다. 회신은 대화 순서 잠금을 놓은 뒤에 나가므로 한 대화에서 뒤 메시지의 회신이 앞 메시지의
   회신보다 먼저 갈 수 있다 (회신은 `reply_to` 로 자기 메시지에 묶인다).
   응답을 잃은 사이 큐잉된 제출이 영구 실패해 재전송 (pending 복구) 이 `ignored` 를 받은 것도 실패다. control plane 은
   턴이 `ignored` 로 끝난 이유를 턴에 남긴다 (`GET /v1/sessions/{id}` 의 `ignored_by`, ignored 턴에만 있다): `submission` —
   run 이 되지 못했다 (영구 제출 실패, 닫힌 세션의 큐) — 또는 `followup` — 의도된 무시 (run 이 도는 동안의
   `followup: ignore`, 보내지 못한 steer). `submission` 이면 게이트웨이는 바인딩의 `followup` 과 무관하게 ERROR
   `channel message failed` (`result` `ignored`, 코드 없음) 를 남기고 `inbound`/`failed` 로 세며, 같은 규칙으로 코드 없는
   안내를 보낸다. 안내는 그 턴의 감시가 보낸다 (전달을 기록한 뒤 보낸다): 턴에 이미 감시가 있으면 (첫 처리가 `queued` 를
   받았다) 그것을, 없으면 지금 만든다 — 만들지 못하면 `pending` 으로 두고 아무것도 보내지 않는다 — 그래서 메시지를 다시
   처리해도 대화는 안내를 한 번 받는다. `followup` · 값 없음 (필드가 생기기 전에 저장된 턴) · 모르는 값은 실패가 아니다: 처리한 메시지로 닫고, 그렇게
   끝난 감시 중인 턴도 안내 없이 닫는다.
9. **run 결과** (#1081). 바인딩이 `deliver` 를 선언하면 메시지의 run (control plane 에 이미 있던 run,
   재처리도) 을 지켜볼 목록에 기록한다. 별도 태스크가 지켜보는 run 마다 control plane 에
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
    - 눌림이 왔을 때 게이트웨이 저장소를 읽지 못하면 메시지를 `pending` 으로 두고 (ERROR `channel gate notice
      not read, message left pending`) 나중에 다시 처리한다. control plane 에는 아무것도 보내지 않은
      상태다. 그 사이 게이트가 결정됐으면 이미 결정됐다는 답이 간다.
      보관된 눌림의 한계는 9절에 있다.
11. **평가** (#1092). 바인딩이 `deliver: [feedback_prompt]` 를 선언하면 `completed` 로 끝난 run 의 메시지에 👍 · 👎
    버튼 둘이 붙는다 (값 `rate-up:<run_id>` · `rate-down:<run_id>`): `run_result` 도 선언했으면 결과 글에, 아니면 고정 문구
    `The run completed. How was the result?` 에 붙는다. 실패하거나 멈춘 run 에는 버튼이 없다. 그래프가 `human_rating` 을
    수집해야 한다 ([modules](modules.md#피드백-수집)) — 아니면 눌림이 모두 거절된다.
    - `users.allow` 의 누구나 평가한다. `approvers` 는 상관없다. 눌림은 이 채널이 그 대화에 완료를 전한 run 이어야 한다 —
      아니면 로그 (WARN) 와 `failed` 계수만 남고 응답이 없으며 control plane 에 닿지 않는다.
    - 눌림은 `POST /v1/runs/{run_id}/feedback` 을 한 번 부른다 (`rating`, `by` = `channel:<채널 이름>:<플랫폼 사용자 id>`).
      평가는 추가만 되어 다시 보내면 두 번 남으므로 재시도하지 않는다. 답은 `Rating recorded: up. Reply to this message to
      add a comment.` (또는 `down`), `This run does not take ratings.` (`NF_001`), `Your rating may not have been recorded.` (그
      밖, 로그에 코드) 이다.
    - **코멘트.** 그 `Rating recorded` 메시지에 단 답글은 코멘트로 남고 run 을 시작하지 않는다. Telegram 에서는 그 메시지에
      답장하고 Slack 에서는 그 메시지의 스레드에 쓴다. 평가한 사람만이 아니라 `users.allow` 의 누구나 코멘트한다.
      같은 평가를 `comment` 와 함께 한 번 더 보내고 (개행과 연속 공백은 공백 하나가 된다) `by` 는 답글을 단 사람이다.
      답글이 여럿이면 모두 남는다. 답은 `Comment recorded.`, `Your comment was not recorded: it must be at most
      1000 characters without control characters.` (빈 글도), `This run does not take ratings.`, `Your comment may
      not have been recorded.` 이다.
      코멘트 본문은 로그에 남기지 않고 길이 (`text_chars`) 만 남긴다. 결과 메시지를 포함해 다른 메시지에 단 답글은 보통
      메시지다.
    - 눌림이나 답글이 왔을 때 게이트웨이 저장소를 읽지 못하면 메시지를 `pending` 으로 두고 (ERROR `channel run delivery not
      read, message left pending` / `channel rating prompt not read, message left pending`) 나중에 다시 처리한다. 답글이
      run 을 시작하지는 않는다.

## 4. 전달 보장

- **최소 한 번 수신 + 중복 제거.** inbox 키는 (채널, 플랫폼 메시지 id) 다. adapter 는 게이트웨이가
  기록한 뒤 **다음** receive 호출에서야 플랫폼에 확인한다. 기록이 실패하면 게이트웨이는 다시
  받지 않고 멈춘다.
- **pending 복구.** 저장소에 `pending` 으로 남은 메시지는 기동 때와, 게이트웨이가 도는 동안 60초마다 다시 처리한다
  (`PENDING_RETRY_INTERVAL_S` — 한 번의 처리는 세션 만들기 · 보내기와 재배포 교체의 만들기 · 보내기가 각각 세 번이라
  많아야 열두 번 부르므로 메시지 하나가 control plane 을 두드리는 것은 분당 열두 번까지다. `ignored` 답은 세션 조회 한 번을 더한다). 이미 큐에 있거나 처리 중인 메시지는 다시 넣지 않고, 다시 넣는 메시지는 받은 순서대로 들어가 같은 대화
  순서 잠금을 지난다 (버튼 눌림은 이 잠금을 지나지 않는다, 9절). 한계: 한 대화의 앞 메시지가 `pending` 인 동안 뒤 메시지가 먼저 처리될 수 있다. 받은 뒤 한 시간이
  지나도 `pending` 인 메시지 (`PENDING_MAX_AGE_S` — 저장소 시계로 기록한 inbox `received_at` 부터 잰다. 재시작해도 다시
  세지 않으므로 오래된 메시지가 재시작 뒤 늦게 run 이 되지 않는다) 는 기동 때든 도는 중이든 다시 보내지 않는다 (큐에 있거나 처리 중인 메시지는 빼고).
  다시 넣은 메시지가 작업자 · 대화 잠금을 기다리거나 보내기 재시도 사이에 한 시간을 넘기면 보내기 시도마다 직전에 다시 보고
  역시 보내지 않으며 같은 확인으로 간다 (새로 받은 메시지와 버튼 눌림은 다시 보지 않는다, 9절).
  닫기 전에 control plane 이 이미 받았는지 확인한다: inbox 행에 기록한 세션이 없으면 보낸 적이 없으므로 조회 없이 닫는다 —
  새 메시지와 같은 관문을 지난 뒤다 (3: `users.allow` 밖 보낸 사람이나 맞는 바인딩이 없으면 안내 없이 `inbound`/`denied` 로
  닫는다. 닫기 실패 · 게이트웨이 중단으로 관문을 지나지 못했을 수 있는 메시지가 그런 대화에 아무것도 보내지 않게). 있으면
  처음 보낸 그 세션을 읽어 (`GET /v1/sessions/{id}`, 주기마다 그런 메시지 하나당 한 번) 그 메시지의 `message_id` 턴을 찾는다.
  그 세션에 턴이 없고 이어받은 세션이 있으면 (세션 조회의 `carried_to`) 사슬을 따라간다 — 뒤를 이은 세션, 그 세션을 이은
  세션 순으로 이어받은 세션을 8개까지 따라가 거기서 턴을 찾고, 그 안에서 찾지 못하면 (사슬이 더 길어도) 실패로 닫는다 (알려진 한계). 뒤 세션의 `401` 은 같은 호출의 앞 조회가 토큰을 증명했으므로 사라진 세션이라
  사슬을 끝내고, 그 밖의 실패는 확인 실패다. 턴이 있으면 실패가 **아니다**: 정상 경로와 같은 감시를 걸고 (결과는 원래 대화로 간다) done 으로 닫으며 처리한 메시지처럼
  `inbound`/`completed` 로 센다 (INFO `channel message pending too long was accepted, closed`). `ignored_by: submission` 으로
  `ignored` 가 된 턴 (8) 은 제출 실패다: 실패로 닫고 (ERROR `channel message failed`, `result` `ignored`)
  코드 없는 안내를 보낸다 (그 턴에 감시가 있으면 감시에 맡겨 한 번만 간다). 턴이 없으면
  실패로 닫는다 (ERROR `channel message pending too long, closed`, `error_code` `TO_001`, `inbound`/`failed` 로 센다).
  안내는 8 과 같은 규칙 (에이전트 대상, `deliver: [run_failed]` 를 선언한 그래프 바인딩) 일 때만 보내고, 버튼 눌림에는 보내지 않는다. 확인의 실패
  (매핑을 읽지 못함 · 세션 조회 실패 — control plane 에 닿지 못함 · 그 밖의 오류) 는 확인 실패다 — 닫지도 보내지도 않는다 — WARN `channel pending message not
  checked` 를 남기고 다음 주기에 다시 본다 (따로 상한은 없다). 기록한 세션이 `401` 로 답하면 감시의 `401` 과 같이 (한계 절)
  주기 끝에 판정한다: 같은 주기의 다른 조회 — 다른 메시지의 상한 확인, 또는 이어지는 `poll_runs` 회차의 감시 확인 — 가 토큰을
  증명했거나, 그런 조회가 없으면 주기 끝의 인증 확인 (`GET /v1/auth`) 한 번이 `204` 로 답하면 세션이 사라진 것으로 보고 턴이
  없는 메시지처럼 실패로 닫는다 (`TO_001`, 안내 한 번). 인증 확인도 실패하면 (`401` · timeout · 그 밖의 답) 닫지 않고 다음
  주기에 다시 본다. `401` 자체는 근거가 아니므로 토큰이 틀리면 아무것도 닫지 않는다.
  닫기를 기록하지 못하면 아무것도 보내지 않고 다음 주기에 다시 본다. 그 사이 다른 처리가 끝낸 메시지는 그대로 둔다 (닫기는 아직
  `pending` 인 행만 바꾼다). 재처리 한 주기의 실패 (저장소를 읽지 못함) 는 WARN (`channel pending messages not
  retried`) 으로 남기고 감시 루프는 계속 돈다. 메시지는 control plane 에서
  **멱등** 이다: `message_id` 가 플랫폼 메시지에서 유도되므로 다시 보내면 이미 있는 턴으로 답이 오고 run (또는
  direct 태스크) 이 두 번 뜨지 않는다. 대화 → 세션 매핑과 메시지의 inbox 행의 세션은 메시지를 보내기 전에 쓴다. 둘 중 하나를 쓰지 못하거나 메시지가
  들어간 뒤 감시 (아래) 를 기록하지 못하면 메시지를 `pending` 으로 둔다 (ERROR `channel session not recorded,
  message left pending` / `channel delivery not recorded, message left pending`). 다음 재처리 주기가 같은 세션에 다시 보낸다.
- **재시도.** 세션 만들기와 메시지 보내기는 retryable 실패를 카테고리와 무관하게 재시도한다 (세 번 — `message_id` 가 반복을
  안전하게 한다. 응답을 잃은 시도가 만든 세션은 빈 채 남는다). 다 쓰면 메시지는 `pending` 으로 남는다 (8). 응답 · 안내 전송은 재시도하지 않는다. 응답 실패는
  로그와 지표 (`outbound`/`failed`) 로 남고, 처리한 메시지를 되돌리지 않는다.
- **게이트 알림도 at-most-once 다.** 보내기 전에 알림 행 (`gate_notices`) 을 쓴다. 플랫폼이 받지 않은 것이
  확실한 실패만 다음 조회 주기에 다시 보내고, 그 게이트가 아직 run 의 대기 게이트일 때만이다.
- **run 결과는 at-most-once 다.** 게이트웨이는 보내기 **전에** 그 run 을 저장소에 `sending` 으로 쓴다.
  쓰지 못하면 보내지 않고, 재시작은 `sending` 으로 남은 run 을 다시 보내지 않는다. 플랫폼이 받지 않은 것이
  확실한 실패 — `CHAN_002` (HTTP 429) 또는 연결 전 실패 (`details.cause` 가 `ConnectError` / `ConnectTimeout`)
  — 만 다음 조회 주기에 다시 보낸다 (1분 넘게 지켜본 run 은 최대 60초 늦을 수 있다). 그 밖의 실패 (timeout, 요청이 나간 뒤의 오류) 는 로그 (WARN
  `channel run delivery failed`, `kind` · `error_code` · `cause` · `retried`) 와 지표 (`outbound`/`failed`)
  로만 남고 다시 보내지 않는다.
- **에이전트 답도 at-most-once 다.** 보내기 전에 `turn_watches` 행을 `sending` 으로 쓰고, 다시 보내는 규칙은
  run 결과와 같다.
- 저장소는 중복 제거용 delivery key 와 대화 → 세션 매핑을 보관한다. 무엇을 정리하는지는 9절을 본다. 메시지
  본문은 done 이 되면 지운다.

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

**세션 이전 게이트웨이에서 올릴 때 (#1166).** 선행 조건: 올린 control plane 을 띄우기 **전에** control plane 의
`orchestrator.session_store` 를 영속 파일 경로로 설정한다. 없으면 control plane 은 세션 라우트를 열지 않고 (기동 때 WARN
`conversation sessions disabled — orchestrator.session_store is not set`), 채널 토큰은 `POST /v1/sessions` 에서 `401` 을
받아 모든 메시지가 영구 실패한다: ERROR `channel message failed` (`error_code` `ACC_001`, `http_status` `401`),
`inbound`/`failed` 계수, 그 규칙이 맞는 곳에서 8 의 실패 안내 — 틀린 채널 토큰과 같은 신호다. `pending` 으로 쌓이지는 않는다.
저장소 스키마가 바뀌었고 (#1092 가 inbox 열 `replied_to` 와 `rating_prompts` 표를 더했으므로 그 전에 만든 저장소 파일도 같은
절차가 필요하다. #1166 은 inbox `conversation_key` → `session_key` 와 새 `session_id` 열, `conversations` 표는
`sessions` · `turn_watches` 로) 이전 도구는 없다: 게이트웨이를 멈추고
**저장소 파일을 지운** 뒤 (`AAESTRO_CHANNEL_STORE` 의 경로, 이미지에서는 `/var/lib/aaestro/channels.db`) 새 것을
띄운다. 옛 파일에 `pending` 으로 남은 메시지는 사라지고 옛 delivery key 의 중복 제거는 처음부터 다시 시작한다. control plane 을 먼저
올린다 — 게이트웨이는 세션 라우트와 좁아진 채널 범위가 필요하다.

### 채널 토큰

control plane 의 `orchestrator.channel_token` (환경 override `AAESTRO_ORCHESTRATOR__CHANNEL_TOKEN`) 을
정하고 같은 값을 게이트웨이에 `AAESTRO_CHANNEL_TOKEN` 으로 준다. 이 토큰은 아래 라우트에만 닿고, 다른
라우트는 `401` 이다:

- `POST /v1/sessions` — 세션은 채널이 만든 것으로 기록된다 (`created_by`)
- `GET /v1/auth` — 본문 없이 `204` 로 답한다. 토큰을 증명할 뿐이다 (게이트웨이가 사라진 세션 · run 과 거절된 토큰을 가른다)

그리고 **채널이 직접 만든 세션** 에 한해:

- `GET /v1/sessions/{session_id}`
- `POST /v1/sessions/{session_id}/messages`

운영자의 세션 · 모르는 id · 형식이 틀린 id 에 부르면 채널 토큰이 닿지 않는 다른 라우트와 같은 `401` 이다 —
세션이 있는지 드러나지 않는다 (control plane 은 WARN `channel session access refused` 를 남긴다). 세션 목록 · 닫기는 운영자 전용이다.
세션 조회는 `carried_to` 를 싣는다 — 이 세션을 이어받은 세션의 id (없으면 `null`). 이어받은 세션은 `created_by` 를 물려받으므로
채널이 이미 읽을 수 있는 세션이다. control plane 을 게이트웨이보다 먼저 올린다 — 옛 control plane 에는 `GET /v1/auth` 도
`carried_to` 도 없다.

그리고 **채널이 직접 제출한 run** (run 기록의 `submitted_by=channel` — 채널 세션의 run 이 이것을 단다) 에 한해:

- `GET /v1/runs/{run_id}`
- `GET /v1/runs/{run_id}/gate`
- `POST /v1/runs/{run_id}/decisions`
- `POST /v1/runs/{run_id}/steer`
- `POST /v1/runs/{run_id}/feedback` (피드백 조회는 운영자 전용이다)

운영자가 제출한 run · 모르는 run · 기록이 없는 `direct-` run 에 이 다섯을 부르면 채널 토큰이 다른 운영자
라우트에서 받는 것과 같은 `401` 이다 — run 이 있는지 드러나지 않으므로 채널 토큰이 유출돼도 운영자의
run 은 보거나 결정하거나 평가하지 못한다. run 목록 · drain · cancel · resume · fork · checkpoints 는 여전히 채널
토큰에 닫혀 있다. **run 제출 (`POST /v1/runs`) · direct invoke (`POST /v1/agents/{name}/invoke`) · 배포 목록
(`GET /v1/deployments`) 은 이제 운영자 전용이다** — 채널은 자기 세션을 통해서만 그래프 · 에이전트에 닿는다. 게이트웨이는
모든 메시지와 에이전트 답에 세션 라우트를, run 결과 (#1081) · 게이트 알림 (#1083) 에 run 라우트의 앞 둘을, 승인자 버튼에
결정 라우트를, 평가와 코멘트 (#1092) 에 피드백 라우트를 쓴다. steer 는 아직 쓰지 않는다 (#1084).

이 범위로도 할 수 있는 것: control plane 이 세션 대상으로 받아 주는 **어느** 그래프 · 에이전트 (배포) 에든 세션을 만들고,
자기 세션에 메시지를 보내 run 을 띄우고, 자기가 만든 세션의 턴을 읽는다. 배포 목록이나 운영자의 run 은 읽지 못한다.
게이트웨이 프로세스의 자격으로 다룬다.

규칙:

- `orchestrator.control_token` · `orchestrator.access_enforcer_token` 과 **달라야** 한다. 같으면 설정
  로드가 실패한다.
- 게이트웨이가 만든 세션은 `created_by=channel` 로 기록되고, 그 세션의 graph run 은 run 기록과 control plane 로그에 `submitted_by=channel` 을 단다 (운영자
  토큰은 `operator`). 에이전트 세션의 direct 태스크는 run 저장소에 남지 않고 로그에도 `submitted_by` 가 없다 — 누구 것인지는 세션의
  `created_by=channel` 로 안다. run 기록은 제출 주체 (`submitted_by`: `operator` | `channel`) 를 처음 기록 때
  남기고 재개가 덮지 않는다. fork run 은 운영자 것 (fork 는 운영자 전용) 이고, 필드가 없던 옛 기록도
  운영자 것이다.
- 결정 · steer · 평가 감사 로그 줄에는 `submitted_by` (run 의 제출 주체) 와 `requested_by` (`channel` |
  `operator`, 요청한 토큰) 가 실린다. 결정 · steer 는 본문을 거절한 줄 (JSON 이 아니거나 키가 중복된 본문, 잘못된
  `by` · `gate_id`) 도 같다. run 의 기록이 없으면 (운영자가 모르는 run 에 보낸 요청) `requested_by` 만
  싣는다. 값 (`reason` · steer 본문 · 평가 코멘트) 은 싣지 않는다. 결정의
  `requested_by` 는 만료 (`approval_timeout_s`) 로 닫힌 게이트면 `system`, 대기 중 run 의 drain 이 닫은
  게이트면 `operator` 다. steer 는 접수 때 INFO `run steer queued` 줄도 남기고 거절 줄과 같은 필드를 싣는다.
- 채널 토큰이 운영자의 run · 모르는 run 에 다섯 라우트를 불러 `401` 로 거절되면 control plane 이 WARN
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
4. 응답은 평문이고 (마크업 끔, `&` `<` `>` 이스케이프) 원래 스레드에 달린다. 스레드 밖 다이렉트 메시지 (와 그 안의 버튼
   눌림) 는 스레드가 아니라 최상위로 답한다: chat 전체가 한 세션이라 메시지 아래 스레드는 다른 세션이 되기 때문이다.
   평가 버튼에 답하는 `Rating recorded` 도 run 의 스레드가 아니라 **채널 최상위에** 올라온다: Slack 의 스레드는 한 겹이라
   스레드 밖의 메시지만 자기 답글을 가질 수 있고, 그 답글이 코멘트다 (3절 11).
5. 버튼 입력을 받으려면 앱 설정에서 **Interactivity & Shortcuts** 를 켠다 (Socket Mode 에서는 Request
   URL 이 필요 없다). 눌림은 `interactive` envelope 으로 오고 메시지와 같이 확인되며, 보낸 사용자가
   허용 목록에 있어야 한다 (아니면 `CHAN_001`). 버튼 라벨은 64자 (Slack 이스케이프 `&` `<` `>` 뒤에는
   75자) 이하, 값은 64바이트 이하이고 넘으면 자르지 않고 보내기 전에 거절한다 (`VAL_002`). 승인자
   (`spec.users.approvers`) 의 눌림은 게이트를 결정하고 (3절 10), 허용된 사용자의 평가 눌림은 run 을 평가하며 (3절 11), 그 밖의 눌림은 무시한다.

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
- 로그 필드: 모든 줄에 `channel`, `platform`. 메시지 줄은 `chat`, `platform_user` 를 더하고 세션에 넘긴 메시지는
  `session_id`, run 전달 줄은 `run_id` 를 더한다. 실패는 `error_code` 를 싣는다. 메시지 본문은 로그에
  싣지 않고 길이 (`text_chars`) 만 싣는다. run 결과 전송은 `outbound`/`completed` · `outbound`/`failed` 로
  센다. 그 줄은 `channel run delivered` · `channel run delivery failed` · `channel run ended, nothing to
  deliver` · `channel run delivery check failed` 이고 결과 값은 싣지 않는다.
- 에러 코드: `CHAN_001` (허용 목록 밖 사용자 — 로그에만 남고 던지지 않는다), `CHAN_002` (플랫폼 rate
  limit, HTTP 429, retryable, 응답 전송은 재시도하지 않는다). 기동 거부: `CFG_001` (모르는 설정, 읽을
  수 없거나 없는 선언, 지원하지 않는 플랫폼, Telegram polling 충돌), `CFG_002` (자격 미설정 또는
  플랫폼이 거절). 저장소 실패는 `STOR_003`.
- 감사: 게이트웨이가 만든 세션의 graph run 은 `submitted_by=channel` 을 달고, 세션은 `created_by=channel` 이다 (direct 태스크만 있는 에이전트 세션도 같다 — run 기록은 없다).

## 8. 보안 메모

- 메시지 본문은 신뢰하지 않는다. 바인딩의 `input_key` 값으로만 전달되고, 그래프 · 에이전트 · 배포 ·
  run id 를 고르지 못한다.
- 본문과 토큰은 로그에 남기지 않는다. 에러 details 에는 키 이름과 개수만 싣고 값은 싣지 않는다.
- 저장소 파일은 `0600` 으로 만들고, 메시지 본문은 done 이 되면 지운다.
- `users.allow` 가 비어 있으면 아무도 허용하지 않는다. 발신자 id 는 바인딩을 찾기 전에 먼저 검사한다.
- 게이트웨이에서 에이전트로 가는 네트워크 경로는 없다. 모든 것은 5절의 control plane 라우트를 거친다.

## 9. 알려진 한계와 후속

- `steer` 후속 메시지는 control plane 의 세션에 넘겨지고 반영 여부는 run 이 정한다 (다음 턴 경계에서 접수, 보장 아님).
  에이전트 대상은 `new_run` 후속만 받는다.
- 그 run 의 에이전트가 보았을 수 있는 steer 도 `ignored` 로 확정될 수 있고, 그러면 이후 run 의 이력에서 빠진다.
  steer 호출이 총 10초 상한을 넘긴 경우, 에이전트가 접수한 직후 결과를 쓰지 못한 경우 (저장소 장애 — 20초 상한까지
  정해지지 않은 채 남는다), 전달한 control plane 이 죽거나 멈춘 경우다. 다음 run 은 정해지지 않은 steer 를 최대 20초
  기다린 뒤 시작한다.
- 닫힌 세션을 이어받은 세션은 옛 턴의 발췌를 싣는다 — 발췌를 뜰 때 아직 정해지지 않은 옛 세션의 steer 는 빠진다.
- 세션 · 턴 · run 감시가 `401` (또는 `NF_001`) 로 답하면 사라진 것으로 보고 주기 끝에 그 감시를 닫는다. 채널 토큰 자체가 거절돼도
  (틀리거나 바뀐 토큰) control plane 은 같은 `401` 로 답하므로 게이트웨이는 사라진 세션과 거절된 토큰을 구별하지 못한다.
  한 주기의 답이 **전부** `401` 이고 아래의 인증 확인도 실패하면 토큰 문제로 보고 아무것도 닫지 않는다 (ERROR `channel token refused for every watch,
  nothing closed`). 토큰이 통했음을 보이는 답이 하나라도 있는 주기에만 `401` 감시를 닫는다 —
  성공한 확인, 또는 `401` · `403` 이 아닌 control plane 의 typed `4xx` (`NF_001` · `GRAPH_006` … 은 토큰을 통과해야 나온다.
  앞단 프록시 페이지 같은 형식 없는 `4xx` 는 치지 않는다).
  timeout · 연결 실패 · `5xx` · 모양이 틀린 응답 · 확인의 결함은 근거가 아니다. 그런 답이 없는 주기 (감시가 하나뿐일 때 등) 는
  끝에서 인증 확인 (`GET /v1/auth`) 을 한 번 부르고 `204` 일 때만 `401` 감시를 닫는다.
- 에이전트의 답은 폴링으로 세션에서 읽으므로 태스크가 끝난 뒤 폴링 간격 (처음 5초, 최대 60초) 만큼 늦을 수 있다.
- 지켜보는 service run 은 끝나지 않으므로 60초 간격으로 계속 지켜본다. 간격은 메모리에만 있어 게이트웨이를 재시작하면
  모든 run 을 다시 1분 동안 5초 주기로 묻는다. 그만큼 오래 지켜본 run 의 승인 알림 · 종료 전달 · 재전송은 최대 60초
  늦을 수 있다.
- 승인 버튼은 승인 · 반려만 한다. 대화에서 state 를 고치는 `edit` 는 제공하지 않는다.
- 저장소를 읽지 못해 `pending` 으로 보관된 승인 눌림 (3절 10):
  - 받은 지 한 시간 (`PENDING_MAX_AGE_S`) 이 지나도 `pending` 이면 결정 없이 닫히고 (ERROR `channel message pending too
    long, closed`, `TO_001`) 승인자에게 아무것도 보내지 않는다. 바인딩이 `run_failed` 를 선언했어도 같다.
  - 재처리 큐에서 기다리다 한 시간을 넘긴 눌림은 결정이 전달될 수 있다. 상한은 다시 큐에 넣을 때와 세션에 보내기 직전에만
    보는데, 눌림은 세션에 보내지 않는다.
  - 한 게이트의 Approve 와 Reject 를 모두 눌러 둘 다 보관되면 누른 순서대로 결정된다는 보장이 없다 (작업자가 여럿이고
    눌림은 순서 잠금을 지나지 않는다). control plane 은 하나만 받고, 다른 쪽은 `This approval has already been decided.`
    를 받는다.
- 평가 (#1092):
  - 완료 메시지를 보낸 지 7일이 지나면 눌림에 응답이 없다 (WARN 만). `Rating recorded` 메시지를 보낸 지 7일이 지나면 그
    답글은 보통 메시지라 새 요청을 시작한다.
  - control plane 이 평가 · 코멘트를 받은 뒤 메시지를 닫기 전에 게이트웨이가 죽으면 복구가 다시 보내 한 건이 더 남는다.
    저장소에 닫기를 쓰지 못하는 동안에는 복구가 약 1분마다 다시 보내 그때마다 한 건씩 더 남고, 메시지를 받은 지 한 시간이
    지나면 멈춘다 (pending 복구). 답의 `may not have been recorded` 는 확인을 받지 못했다는 뜻이다 (오류 · timeout): 이미 남았을 수
    있고, 다시 누르거나 답하면 한 건이 더해진다.
  - 그 한 시간에 닿은 메시지는 평가 · 코멘트가 이미 남았더라도 실패 (`TO_001`) 로 닫힌다. 눌림에는 아무것도 보내지 않는다.
    답글은 바인딩이 `run_failed` 를 선언했을 때만 대화에 `The request could not be completed (TO_001).` 가 간다.
  - 코멘트는 같은 등급의 평가가 한 건 더 남는 형식이다. 그래서 평가 수에는 코멘트가 든 기록 (`comment_chars` 가 0 보다 큰 것)
    도 든다. 여러 번 누르면 모두 남는다.
  - 남의 평가에 단 코멘트는 그 평가의 등급 그대로 답글을 단 사람의 이름으로 남는다. 그 사람이 평가한 적이 없어도 그렇다.
    그래서 누름이 더 없어도 `up` · `down` 집계가 늘 수 있다.
  - 게이트웨이가 `Rating recorded` 메시지를 기록하지 못했으면 그 메시지의 답글은 새 요청을 시작한다: 보낸 직후 죽었거나,
    기록을 쓰지 못했거나 (WARN `channel rating prompt not recorded`), 전송 결과를 모르거나 (timeout 등, WARN `channel button
    reply failed` — 메시지는 화면에 보일 수 있다), 기록이 끝나기 전에 답글이 온 경우다.
  - Slack: `subtype` 이 붙은 스레드 답글 (예: 채널에도 보낸 `thread_broadcast`) 은 subtype 이 있는 다른 메시지처럼 건너뛰므로
    코멘트로 남지 않는다. 실제 Slack 에서 확인하지는 않았다.
  - 그래프가 `human_rating` 을 선언했는지는 검사하지 않는다: 선언하지 않은 그래프에 `feedback_prompt` 를 쓰면 버튼은 붙고
    누를 때 `This run does not take ratings.` 로 답한다.
  - 에이전트 대상에는 평가가 없다 (`deliver` 는 그래프 대상용이다).
- 끝난 행은 정리한다: 시작 직후와 이후 한 시간마다 7일이 지난 행을 지운다 — `done` inbox 행, `sent` / `failed` /
  `closed` run 전달 행, `sent` / `failed` 게이트 알림 (아직 지켜보는 run 의 알림은 남긴다), `rating_prompts` 행 (어느 `Rating recorded` 메시지가 어느 평가의 것인지), `sent` / `failed` / `closed` 턴 감시 행, 7일 동안 쓰이지 않았고 그 대화에
  `pending` 메시지가 없는 `sessions` 매핑 행 (그 대화의 다음 메시지는 새 세션을 연다). 7일보다 오래 `pending` 으로 남은 메시지가 있으면 run 전달 · 턴 감시 행을 지우지 않는다 —
  닫기 전 확인 (pending 복구) 이 그 감시를 다시 걸 수 있기 때문이다. 도는 게이트웨이는 받은 뒤 한 시간이 지난 메시지를
  판정하므로 그런 메시지는 그보다 오래 내려가 있었거나 확인 · 닫기를 기록하지 못한 게이트웨이에만 남는다. `pending` · `watching` · `retry` · `sending` 행은 지우지 않는다. 7일은 플랫폼 재전달 창
  (Slack 봉투 재시도는 몇 분, Telegram 은 확인한 update 를 다시 주지 않고 확인 안 된 것도 최대 24시간만 둔다) 보다
  길어 지운 키의 메시지는 다시 오지 않는다. 그 창을 넘는 재전달은 새 메시지로 처리된다 (보장 밖).
- `aaestro validate` 는 아직 채널 선언을 검사하지 않는다. 잘못된 선언은 게이트웨이가 기동 때 읽고
  거절한다.
