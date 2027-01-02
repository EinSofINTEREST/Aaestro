# Control Plane API

한국어 | **[English](../en/api.md)**

Control Plane 은 에이전트 컨테이너 **바깥의 모든 것**을 소유하는 단일 프로세스다 — 선언
카탈로그, 그것을 쓰는 저작 표면, 그래프를 실제 컨테이너로 만드는 배포, 그 컨테이너를
구동하는 run. [Web UI](ui.md) 는 이 API 의 클라이언트일 뿐이며, 모든 화면은 아래 호출 중
하나다.

```bash
python -m aaestro.orchestrator
```

`configs/{AAESTRO_ENV}.yaml` 을 읽는다. 어떤 표면이 열리는지는 그 파일이 정한다:

| 표면 | 열리는 조건 |
|---|---|
| Run 조회·drain | 항상 |
| 카탈로그·저작 | 항상 — `registry.roots` 는 `AAESTRO_REPO_ROOT` 기준으로 해석된다 |
| 배포·run 제출·재개·steer·direct 요청·에이전트 태스크 · steer 라우트 | `orchestrator.deployment_store` 가 설정된 경우 — 아니면 direct 요청 라우트가 없다 (`404`) |
| 빌드 재료 | `orchestrator.material_store` 가 설정된 경우 — 아니면 라우트가 `400` (`CFG_001`) 로 답한다 |
| 이미지 빌드, 커스텀 에이전트의 배포 게이트 | `orchestrator.material_store` **와** `orchestrator.build_store` 가 모두 설정된 경우 — 아니면 이미지 라우트가 없다 (`404`) |
| 권한 레지스트리 | `orchestrator.access_store` 가 설정된 경우 — 아니면 라우트가 없다 (`404`) |
| `/ui` 의 Web UI | 항상 |

`orchestrator.deployment_store` 가 없으면 컨테이너를 띄우지 않고
`POST /v1/runs/{id}/resume` 과 `POST /v1/runs/{id}/steer` 에 `501` 로 답한다 — run 기록을 읽기만 하고 구동하지는 않기
때문이다.

`orchestrator.deployment_store` 가 있으면 기동할 때 설정된 checkpointer (`orchestrator.checkpointer`,
`redis` 나 `postgres`) 를 연다. 닿지 못하면 기동하지 않는다 — critical 로그 한 줄
(`checkpointer unavailable`, `STOR_002`) 을 남기고 끝난다. 떠 있다가 첫 run 에서 실패하지 않는다.
`aaestro run` 도 제출하기 전에 checkpointer 를 열므로, 닿지 못하면 run 기록을 쓰기 전에 `STOR_002` 로
실패한다.

**Docker daemon 하나에 저장소 한 벌.** 여러 control plane 이 같은 Docker daemon 을 쓰려면
`orchestrator.deployment_store` (와 run · 권한 · 재료 · 빌드 저장소) 를 함께 써야 한다. 컨테이너 ·
사이드카 · 네트워크 이름은 배포 · 에이전트 · 레플리카 (또는 서버) 의 고정 길이 해시
(`aaestro-` + 16진수 20자, 모두 28자) 이고 배포 저장소의 이름 표에 적힌다. 그래서 배포끼리 그 이름이 겹치지
않는다 — 어느 control plane 이 만들었든 같다. 컨테이너가 무엇인지는 라벨 (`aaestro.deployment` ·
`aaestro.agent` · `aaestro.replica`) 로 읽는다 — 예: `docker ps --filter label=aaestro.agent=<name>`. 이름 자체는
아무것도 말해 주지 않는다.
볼륨은 에이전트 이름만으로 정해지므로 (`aaestro-<agent>.<volume>`) 한 에이전트의 모든 배포가, 어느 control
plane 의 것이든, 같은 볼륨을 마운트한다. 저장소가 **다른** control plane 둘이 한 daemon 을 쓰는 구성은 여전히
지원하지 않고, 그 구성을 알아채는 장치도 없다: 어느 쪽도 다른 쪽의 배포를 보지 못하므로 다른 쪽의 컨테이너를
그룹 quota 에 세지 않는다. 저장소를 함께 쓰면
이미지 빌드 점유 (`RT_011`) 는 빌드 저장소의 임대다: 한 에이전트 버전은 한 번에 한 control plane 만 굽고, 굽던
쪽이 죽으면 30초 임대가 끝난 뒤 점유가 풀린다. 굽는 쪽은 임대를 10초마다 미룬다. 마지막으로 갱신에 성공한 때부터
30초 임대가 (다른 control plane 의 시계로) 끝날 때까지 갱신하지 못하면, 다른 control plane 이 점유를 가져가 같은
태그를 한 번 더 구울 수 있다. 여유는 약 20초이고, 호스트 간 시계 차이 · 느린 저장소 · 막힌 이벤트 루프가 모두 그
여유를 먹는다. 점유를 잃은 빌드는 새 빌드의 기록을 덮지 못한다.

**v0.1 은 단일 호스트 구성이다.** control plane 의 저장소 다섯 (run · 배포 · 권한 · 빌드 · 재료) 은 그 호스트의
control plane 들이 함께 쓰는 SQLite 파일이고, 일부 상태는 프로세스 메모리에 있다: `RunService.results` (끝난 mission 의
최근 결과 — 끝난 run 은 run 기록과 checkpointer 로도 답한다, #1079), 권한 레지스트리의 최근 거부 기록, `TokenIssuer`, `A2APortAllocator`. control plane 을 여러 호스트로 나누는 구성은
지원하지 않는다. run 임대와 원자적 생성은 저장소 하나를 함께 쓰는 프로세스끼리의 안전을 지킬 뿐, 저장소를 네트워크로
공유하게 해 주지는 않는다. 여러 호스트로 나눌 계기가 생기면 구현한다: 저장소 Protocol 뒤의 Postgres 구현, 그리고 공유가
필요한 상태 (임대 · 판정 캐시) 에는 Memcached · Redis 도 후보다.

## 인증

**인증은 `orchestrator.control_token` 을 설정했을 때만 켜진다.** 토큰이 있으면 모든
`/v1/*` 라우트가 그것을 bearer 토큰으로 요구한다:

```bash
curl -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" http://127.0.0.1:8700/v1/graphs
```

**토큰이 없으면 검사가 꺼지고 모든 라우트가 열린다.** 이 구성은 loopback 바인드에서만
허용된다 — 다른 주소에 토큰 없이 바인드하면 기동을 거부하고 (`CFG_001`), 토큰 없이 뜰
때는 경고를 남긴다. 운영자 한 명의 기계가 아니라면 토큰을 설정한다.

토큰을 설정해도 무인증인 라우트가 둘 있다: `GET /v1/health` (Docker healthcheck 가 직접
부른다) 와 `/ui` 의 정적 파일 (화면 자체는 데이터를 갖고 있지 않다). 열린 것은 `GET` 뿐이다 —
다른 메서드(`HEAD` 포함)는 닫힌 경로와 같은 `401` 을 받는다.

토큰이 없거나 틀리면 `401` 이며, 이 응답은 아래의 에러 봉투가 **아니다**. FastAPI 자체의
`{"detail": "invalid control plane token"}` 과 `WWW-Authenticate` 헤더로 나간다. **검사는 요청
본문을 읽기 전에 돈다** — 유효한 자격이 없으면 본문이 깨진 JSON 이든 깨진 UTF-8 이든 형식이
틀렸든 비어 있든 같은 답이다. 권한 라우트도 자기 자격 (enforcer 토큰, 에이전트 신원) 을 같은
방식으로 확인한다. API 문서 경로 (`/docs`, `/redoc`, `/openapi.json`) 는 열지 않고, 끝에 붙은
`/` 를 정식 경로로 리다이렉트하지 않는다. 이것은 토큰 `401` 에만 해당한다 — 로그인 · 가입 라우트의
`401` (`LOGIN_001`, `LOGIN_003`) 은 에러 봉투**다**.

**자격은 라우팅보다 먼저 확인하고, 자기 청중의 경로만 연다.** control plane 토큰은 모든 경로에,
enforcer 토큰은 강제 지점 라우트 (판정 · 신원 · 변경 알림) 에, 살아 있는 에이전트 신원은 에이전트가
쓰는 라우트 (변경 알림 · 호출 표 · 확인 · 부여) 에 닿는다. `GET /v1/health`, `GET /`, `GET /ui` 밖의 그 밖의
요청 — 자격이 없거나, 모르는 자격이거나, 유효하지만 자기 청중 밖인 요청 — 은 경로 · 메서드와 무관하게
위의 `401` 을 받는다: 있는 라우트, 없는 라우트, 틀린 메서드, 끝에 붙은 `/` 가 모두 같은 답이라 라우트
표를 열거할 수 없다. 거절 문구는 청중과 무관하게 하나다. 그 뒤 라우트마다 자기 호출자로 더 좁힌다.

채널 토큰 ([channels.md](channels.md#채널-토큰)) 은 세션 만들기 (`POST /v1/sessions`) 와 인증 확인 (`GET /v1/auth` —
본문 없는 `204`, 토큰을 증명할 뿐이다. 운영자 토큰 · operator 로그인 세션도 같다) 에 닿고, **채널이 만든
세션** (`created_by`) 에 한해 세션 조회 · 메시지 보내기 (`GET /v1/sessions/{id}`, `POST /v1/sessions/{id}/messages`) 에,
**채널이 제출한 run** (run 기록의 `submitted_by` — 채널 세션의 run 이 이것을 단다) 에 한해 run 조회 · 게이트 조회 ·
게이트 결정 · steer · 평가 (`POST /v1/runs/{id}/feedback`, 피드백 조회는 아니다) 에 닿는다. 운영자의 세션 · run, 모르는 것, 형식이 틀린 id, 기록 없는 `direct-` run 에 이 라우트들을 부르면
토큰이 닿지 못하는 다른 라우트와 같은 `401` 이라 있는지 드러나지 않는다. run 제출 · direct invoke · 배포 목록 ·
세션 목록과 닫기는 운영자 전용이다. 세션 조회는 `carried_to` 를 싣는다 — 조용해진 이 세션을 이어받은 세션의 id, 없으면
`null`. 이어받은 세션은 `created_by` 를 물려받으므로 채널 토큰은 이미 읽을 수 있는 id 만 본다. control plane 을 채널
게이트웨이보다 먼저 올린다 (옛 control plane 에는 둘 다 없다).

### 로그인 세션 (웹 UI)

`orchestrator.login_users_file` 을 설정하면 (#1101) control plane 은 control token 을 받는 모든 곳에서
`operator` **세션 쿠키** 도 같은 권한으로 받는다 (`user` 세션은 훨씬 좁다 — 아래 가입 계정). 설정이 없으면 아래 라우트는 없다 — 다른 없는 경로와 같이 답하고,
그 밖에 바뀌는 것은 없다.

| 라우트 | 자격 | 답 |
|---|---|---|
| `GET /v1/login` | 없음 | `{"enabled": true, "signup": <bool>, "user": <이름 또는 null>, "role": "operator" \| "user" \| null}` — `signup` 은 `POST /v1/signup` 이 있는지, `user` · `role` 은 이 요청이 낸 쿠키의 것. `unavailable: true` (아니면 키 없음) 는 `user` 세션의 계정 저장소를 읽지 못했다는 뜻이다 — 세션 없음이 아니다. `user` · `role` 은 `null`, 세션은 남고 보호 라우트는 그대로 `401` |
| `POST /v1/login` | 없음 (헤더 `X-Aaestro-Request: 1`) | 본문 `{"username", "password"}`, `204` 와 `Set-Cookie: aaestro_session=…; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=<ttl>` |
| `POST /v1/logout` | 없음 (헤더 `X-Aaestro-Request: 1`) | `204` — 세션을 잊고 쿠키를 만료시킨다 |
| `POST /v1/signup` | 없음 (헤더 `X-Aaestro-Request: 1`) | 가입을 켰을 때만 (아래). 본문 `{"code", "username", "password"}`, `204` 와 로그인과 같은 `Set-Cookie` — `user` 세션 |

- 틀린 비밀번호와 모르는 이름은 같은 `401` `LOGIN_001` (`invalid username or password`) 이다. 비밀번호가
  틀린 시도는 이름과 무관하게 같은 순서의 같은 작업을 한다 — 계정 저장소가 있으면 scrypt 해시 · 저장소 읽기 ·
  해시, 없으면 해시 한 번.
- 계정 저장소를 읽지 못하는 동안 실패한 로그인은 이름과 무관하게 같은 `401` 이다 (가입 계정은 맞는
  비밀번호여도 이 답이다). 계정 파일의 계정은 맞는 비밀번호로 계속 로그인된다. 운영자는 WARN 로그 `account store failed` 와 메트릭
  `aaestro_login_store_failures_total` 로 안다. 계정 행 하나가 손상된 경우 (세션 세대 · 비밀번호 해시의
  타입이 틀리거나 모르는 상태 값) 도 그 이름만 같은 `401` · WARN · 메트릭이다.
- 실패는 제출된 이름마다 센다 — 아는 이름이든 아니든 같은 규칙이라 답으로 계정의 존재를 가를 수 없다.
  한 이름으로 15분 안에 다섯 번 실패하면 그 15분이 끝날 때까지 그 이름은 `429` `LOGIN_002` (`Retry-After: 900`) 다.
  시도는 해시를 시작하기 전에 실패로 먼저 세므로 동시 시도로 상한을 넘을 수 없다. 세는 이름은 아는 · 모르는 이름을 한 장부에
  4096개까지이고, 가득 차면 창이 지난 이름을 먼저 지우며 그 밖에는 이미 장부에 있는 어떤 이름도 밀어내지
  않는다 — 다섯 번에 못 미치는 실패만 있는 이름도 마찬가지라, 계정이든 아니든 다른 이름을 쏟아부어도
  잠금을 풀지 못하고 진행 중인 실패 횟수도 되돌리지 못한다. 해시는 동시에 넷까지 돌고, 넘는 시도는 기다리지 않고 바로 `429` `LOGIN_002` 다 —
  `details.kind: busy` 와 `Retry-After: 1` 로, 이름별 잠금 (`details.kind: throttled`,
  `Retry-After: 900`) 과 갈린다. 창이 지난 이름을 지워도 여전히 가득 찬 장부는 새 이름 (아는 이름이든
  아니든) 도 기록하지 않고 이 busy `429` 로 답한다. 이 거절은 이름과 무관해 계정에 대해 아무것도 알려 주지
  않는다. 남는 한계: 서로 다른 이름 4096개가 한 번씩 실패하면 (시도 4096번) 장부가 차고 새 이름의 로그인이
  최대 15분 busy 다 — 이미 장부에 있는 이름 (잠긴 계정 포함) 은 영향이 없다.
- 비밀번호는 1024자, 이름은 256자까지다 (넘으면 `VAL_002`). `aaestro login-hash` 도 같은 길이의 비밀번호를 거절한다.
- 계정 파일은 기동 때 시험 실행한다 — 이 호스트가 돌리지 못하는 scrypt 매개변수 (OpenSSL 이 거절) 의 해시는
  기동을 `CFG_001` 로 멈추고 줄 번호만 싣는다.
- 본문 상한은 다른 라우트와 같다 (1 MiB). 너무 긴 필드는 `VAL_002` 다.
- `Authorization` 을 보낸 요청은 토큰으로만 판정한다 — 쿠키를 보지 않는다.
- 쿠키로 인증한 상태 변경 요청 (`GET` · `HEAD` · `OPTIONS` 가 아닌 것) 은 본문 유무와 무관하게 헤더
  `X-Aaestro-Request: 1` 을 보내야 하고, `POST /v1/login` · `POST /v1/logout` 도 같다. 없으면 `400`
  `VAL_002` (details `{"field": "x-aaestro-request", "reason": "missing"}`) 다. 교차 사이트 요청 방어다 —
  CORS 를 열지 않았으므로 다른 출처 (`SameSite=Strict` 가 막지 못하는 같은 사이트의 하위 도메인 포함) 는
  이 헤더를 보낼 수 없다. 웹 UI 는 모든 호출에 싣는다.
- 계정 파일은 계정마다 `이름:scrypt$n$r$p$salt$hash` 한 줄이다 (`aaestro login-hash <이름>` 이 한 줄을
  낸다). 일반 파일이고 group · other 가 쓸 수 없어야 하며 소유자는 root 거나 control plane 사용자다.
  형식이 틀린 줄 · 겹친 이름 · 빈 파일 · 틀린 권한은 기동을 `CFG_001` 로 멈추고, 에러는 줄 번호만 싣는다.
- 세션과 실패 수는 프로세스 메모리에 있다 — 재시작하면 모두 로그아웃되고, control plane 프로세스 둘은
  나누지 않는다. 로그 (`login succeeded` · `login failed` · `login throttled`) 의 `username` 은 계정 파일
  (`login failed` · `login succeeded` 는 계정 저장소도) 에 있는 이름일 때만 그 이름이고 아니면 `unknown` 이다. 비밀번호 · 토큰 · 쿠키는 싣지 않는다. 에이전트 ·
  Memory Service · 이그레스 프록시 API 는 쿠키를 받지 않는다.

**가입 계정 (#1104).** 세션에는 역할이 실린다. 계정 파일의 계정은 `operator` — 위에 적은 권한이다.
`orchestrator.account_store` (sqlite 파일, `run_store` 와 같은 파일 경로 규칙) 를 설정하면 거기에 초대
코드로 만든 계정도 로그인하고 `user` 를 받는다. `user` 세션은 `GET /v1/login` · `POST /v1/logout` 과 아래 "사용자 선언" 에 적은 카탈로그 ·
authoring 라우트 (#1108), "사용자 배포와 상한" 의 배포 라우트 (#1109) 말고는 운영자 라우트 (자격이 필요한 모든 라우트) 에 닿지 않는다 — 그 밖의 라우트는 자격 없는 요청과 똑같이 (`401`)
답하므로 (토큰 없는 control plane 에서도) 답이 역할을 드러내지 않는다. 자격 없이 열린 경로 (`GET /v1/health`, UI 경로, 켜진
`POST /v1/signup`) 는 전처럼 누구에게나 열려 있다.
로그인은 계정 파일을 먼저, 저장소를 다음에 본다.

- `orchestrator.signup_enabled: true` (기본 `false`) 가 `POST /v1/signup` 을 연다. 없으면 그 라우트는
  없다 — 계정 파일 없는 로그인과 같다. 기동은 `login_users_file` · `account_store` 없는 `signup_enabled`,
  `login_users_file` 이나 `control_token` 없는 `account_store` 를 거절한다 (`CFG_001` — 토큰 없는
  control plane 은 자격 없는 요청에도 운영자 라우트를 연다).
- 초대 코드는 한 번 쓰고, 발급할 때 정한 시각에 만료된다 (기본 7일, 최대 30일). 이름에 묶이지 않는다.
  sha256 만 저장하고 코드는 256비트 난수다. 운영자는 아래 관리 라우트로 코드를 발급 · 폐기한다 (#1105).
- 답: 모르는 · 쓴 · 만료된 · 폐기된 코드는 한 가지 `401` `LOGIN_003` 이고, 이미 있는 이름
  (저장소든 계정 파일이든) 은 `409` `LOGIN_004` 다 — 코드가 유효할 때만 보므로
  코드 없는 호출자는 운영자 이름을 알아내지 못한다. `orchestrator.signup_max_accounts` (기본 100) 를 넘는
  가입은 `403` `LOGIN_005` 다. 거절된 가입은 코드를 쓰지 않고, 같은 코드의 가입
  둘 중 하나만 성공한다. 가입 중 계정 저장소가 실패하면 `500` (일시 장애면 `503`) `STOR_003` 이고
  파일 경로는 싣지 않는다.
- 이름은 계정 파일 규칙 (`[a-z0-9_.-]{1,64}`) 이되 `.` 과 `..` 는 받지 않고 (계정 관리 라우트의 경로 segment 가 된다), 비밀번호는 12 ~ 1024자, 코드는 128자까지이고 그 밖은
  `VAL_002` 다. 가입은 로그인의 방어를 함께 쓴다 — 요청 헤더, 이름별 실패 수 (가입은 성공할 때까지 실패로
  센다), 동시 해시 네 개 상한과 같은 두 `429`. 비밀번호를 코드 검사보다 먼저 해시하므로 걸린 시간이 코드의
  유효 여부를 가르지 않는다.
- 로그는 `signup succeeded` (`username`) 와 `signup refused` (`reason`, `username` 은 `unknown`) 다.
  비밀번호 · 코드 · 쿠키는 싣지 않는다.

**초대 · 계정 관리 (#1105).** 운영자 라우트다 (control plane 토큰 또는 `operator` 세션). `user` 세션과 자격
없는 요청은 같은 `401` 을 받는다. `orchestrator.account_store` 가 있을 때만 있고, 없으면 다른 없는 라우트와
같이 코드 없는 `404` 다.

| 라우트 | 본문 → 답 |
|---|---|
| `POST /v1/invites` | `{ttl_s?}` → `201` `{id, code, expires_at}`. `ttl_s` 는 정수, 기본 7일, 최대 30일이고 어기면 `VAL_002`. |
| `GET /v1/invites` | → `{invites: [{id, created_at, expires_at, state, used_by, used_at}]}`. `state` 는 `unused` · `used` · `expired` · `revoked` 이고 코드와 해시는 나오지 않는다. |
| `POST /v1/invites/{id}/revoke` | → `200` `{id, state}`. |
| `GET /v1/accounts` | → `{accounts: [{name, status, created_at, damaged}]}`. 읽을 수 없는 열은 `null` 이고 그 행만 `damaged: true` 다. |
| `POST /v1/accounts/{name}/deactivate` · `/activate` | → `200` `{name, status}`. |

- 코드 원문은 `POST /v1/invites` 의 답에만 나오고 서버는 해시만 저장한다. `id` (16 hex) 로 다른 라우트가
  초대를 가리킨다.
- 폐기는 행을 지우지 않고 표시를 남긴다. 이미 쓴 코드는 `VAL_002` (`reason: already_used`), 이미 폐기됐거나
  만료된 코드는 `200` (만료된 코드는 `expired` 그대로), 모르는 id 는 `NF_001`, 16 hex 가 아닌 id 는 `VAL_002`
  다. 폐기된 코드로 가입하면 모르는 코드와 같다 (`401`).
- 비활성화하면 그 사용자의 세션이 즉시 거절된다 — 이 프로세스든 다른 control plane 프로세스든 같다. `user`
  세션은 요청마다 저장소에서 계정 상태를 확인한다. 다시 활성화해도 옛 세션은 살아나지 않고 사용자는 새로
  로그인한다. 비활성 계정의 로그인은 모르는 계정과 같은 응답으로 거절된다. 저장소를 읽지 못하면 `user` 세션을
  거절한다 (fail closed) — `operator` 세션과 토큰은 영향이 없다.
- 비활성 계정도 `signup_max_accounts` 에 계속 세고 이름도 계속 점유한다. 두 전환 모두 상태가 같아도 `200` 이고,
  저장소에 없는 이름은 — 계정 파일의 운영자 이름도 — `NF_001` 이다. 세션 세대가 손상된 행은 `500` `STOR_003`
  이고 아무것도 바뀌지 않는다 — 계정 저장소 파일에서 그 행을 직접 고친다.
- 손상된 계정 행 (글이 아닌 이름, `active` · `inactive` 가 아닌 상태, 유한한 수가 아닌 가입 시각) 은 목록도 다른
  계정의 상한 조회도 실패시키지 않는다. 이름이 깨진 행은 이름 없는 손상 행으로만 보인다. 이름이 깨진 행과 가입
  시각이 깨진 행 (활성화 · 비활성화로 고쳐지지 않는다) 은 계정 저장소 파일에서 고쳐야 한다. 상태가 깨진 것은 활성화 ·
  비활성화로 고쳐지며, 비활성화하면 옛 세션도 끊기고 활성화만 하면 세션 세대가 오르지 않는다.
- 손상된 초대 행 (유한한 수가 아닌 시각, 글이 아닌 `id` · `used_by`) 이 있으면 목록 — 그리고 손상된 열을 읽는
  폐기 · 가입 — 은 저장된 값 없이 `500` `STOR_003` 이고 아무것도 쓰지 않는다.
- 비활성화는 run 을 drain 하거나 배포를 해체하지 않는다 — 그 사용자가 제출한 것은 남는다 (정리는 #1115).
- 로그: `invite issued` · `invite revoked` 는 초대 `id`, `account status changed` 는 `username` · `status` 를
  싣는다. 코드 · 해시는 싣지 않는다.
- CLI: `aaestro invite-create [--days N]` (기본 7, 1 ~ 30), `invite-list`, `invite-revoke ID`, `account-list`,
  `account-deactivate NAME`, `account-activate NAME` — 모두 `--control-url` · `--control-token` 을 받는다.
  `invite-create` 는 코드를 한 번만 출력한다. 다시 볼 방법이 없으니 바로 전달한다.
- 업그레이드: #1104 로 만든 계정 저장소 파일에는 초대 `id` · 폐기 컬럼과 계정의 세션 세대 컬럼이 없어 관리
  라우트 · 가입 · user 로그인이 실패한다. 이 단계에서는 이주가 없다 — 새 파일로 시작한다.

**소유자 기록 (#1107).** `orchestrator.account_store` 가 있으면 `POST /v1/agents` · `POST /v1/graphs` 가 발급한
키를 누가 만들었는지 같은 계정 저장소 파일의 `owners` 표에 선언을 쓰기 전에 기록한다. 처음 만든 주체가 주인이고
뒤의 기록은 주인을 바꾸지 않는다. control plane 토큰 · `operator` 세션 · 채널 토큰으로 만든 것은 운영자
(`@operator` — 어떤 사용자 이름과도 겹치지 않는다) 로 기록된다. 선언을 지워도 행은 남는다. run 에는 따로 행이
없고 그 그래프의 주인을 따른다. 배포는 그래프 주인이 아니라 배포한 주체 (`deployer`, #1109) 의 것이다. 계정 저장소가 없으면 아무것도 기록하지 않고 만들기는 이전과 같다.

- **가입을 켜기 전에** 알아 둔다: 행이 없는 선언 · run · 배포 — 이 변경 전에 만든 것과 계정 저장소 없이 만든 것
  전부 — 는 모두 운영자의 것으로 본다.
- 지운 키의 되살리기: 선언 파일이 없는 키에 `PUT /v1/graphs/{name}` · `PUT /v1/agents/{name}` 을 보내면 그 키에
  소유자 행이 있고 요청 주체가 그 주인일 때만 다시 쓴다 (운영자도 자기 행이 있어야 한다). 행이 없는 키 (옛 선언 ·
  계정 저장소 없이 만든 선언 · 발급된 적 없는 키), 다른 주인의 키, 계정 저장소가 없는 control plane 은 이전과 같은
  `NF_001` 이다. 주인은 바뀌지 않는다. 일괄 `PUT /v1/declarations` 는 갱신 전용이라 지운 키를 되살리지 않는다.

**사용자 선언 (#1108).** `orchestrator.account_store` 가 있으면 `user` 세션은 카탈로그 읽기 라우트
(`GET /v1/agents` · `/v1/graphs` · `/v1/groups` · `/v1/modules/…` 와 단건 형태,
`GET /v1/agents/{name}/external-access`) 와 authoring 라우트 (`POST /v1/validate`, `PUT /v1/declarations`,
`/v1/agents` · `/v1/graphs` 의 `POST` · `PUT` · `DELETE`) 에 닿는다. 빌드 재료 라우트는 운영자 전용 그대로다.
운영자와 토큰은 전처럼 전부 본다.

- **가시성.** 에이전트 · 그래프 목록에는 사용자 자기 키만, 그룹 목록에는 멤버인 그룹만 (계정 저장소의
  `group_members` 표 — 채우는 경로는 #1159 라 그때까지 비어 있다) 보인다. 게시된 모듈은 전부 보인다.
  남의 키 · 운영자의 키 · 멤버가 아닌 그룹의 단건 조회는 없는 키와 똑같이 `404` `NF_001` 이다.
- **수정.** `PUT` · `DELETE` · 일괄 `PUT /v1/declarations` 는 그 키의 소유자만 (아니면 `NF_001`). 사용자가 저장하는
  그래프는 자기 에이전트 · 그래프만 가리킬 수 있다 — 노드 `agent` · 서브그래프 `graph` · `state.compaction` 의
  `compactor`. 운영자의 키도 `NF_001` 이다. 같은 초안 · 일괄에 든 키는 자기 것으로 센다.
  에이전트 저장 — 단건 (`PUT /v1/agents/{name}`) 이든 일괄 `PUT /v1/declarations` (묶음의 에이전트를 모두 반영한 상태로
  판정) 든 — 은 그 에이전트를 참조하지만 사용자에게 보이지 않는 (운영자) 그래프도 검사한다 — 그 그래프를 새로
  깨뜨리면 고정 문구 "agent change would break graphs that use it" (`VAL_002`) 로 거절한다. `details` 에는 바꾼 자기
  에이전트 키 (`agents`) 만 싣고 그래프 이름 · 개수는 싣지 않는다 (#1183).
- **에이전트 필드.** `metadata.group` 은 멤버인 그룹이어야 한다 (`NF_001`). `spec.runtime.image` 는 미선언 ·
  agent base 이미지 · 이 에이전트의 빌드 태그 (`aaestro/agent-<name>:<version>`) 만 받고 아니면 `VAL_002`
  (`details.field: runtime.image`, `reason: not_allowed`, 받은 값은 싣지 않는다).
- **Secrets.** 사용자 에이전트의 `env_allowlist` 는 local · 소속 그룹에서만 해석한다. global 에만 있는 키는
  해석되지 않은 키라 배포 검증 · 기동이 `CFG_002` 로 실패한다.
- **Global 기억.** 레지스트리는 사용자 에이전트의 모든 global memory space 를 `writers` · 부여와 무관하게
  거부한다. 계정 저장소 (`orchestrator.account_store`) 가 있는 구성에서 토큰 모드 Memory Service 는
  기동을 거절한다 (`CFG_001`) — 지원하지 않는 구성이다.
- **운영자의 키.** 소유자 행이 없는 키 (계정 저장소 이전의 모든 것) 는 운영자 것이다.
- **합계.** 합계 검사 (A2A 포트 · 그룹 · 호스트 quota) 는 사용자 검증도 저장된 전체를 세고, finding 에는 숨긴 에이전트 · 그룹 이름을 싣지 않는다.

**외부 접속 승인 (#1108).** 사용자가 소유한 에이전트가 외부 접속을 선언하면 배포 전에 운영자의 승인이
필요하다. 대상은 `spec.runtime.egress` 호스트, `url` 이 있는 (외부) MCP 서버, 모든 `sidecar` 이미지다.
승인은 (에이전트 키, 정렬한 대상 집합의 지문 — 정규 JSON 의 sha256) 쌍이고 계정 저장소의
`external_approvals` 표에 둔다. 대상이 바뀌면 지문이 바뀌어 다시 승인하기 전까지 승인이 풀린다.
운영자 소유 에이전트는 승인 대상이 아니다.

대상은 `{kind, target}` (`mcp` · `sidecar` 는 `server` 도) 이고 `target` 은 선언에 적힌 그대로다. `egress` · `mcp` 의
호스트 표기가 실제로 판정하고 연결하는 이름과 다르면 그 이름을 `connects_to` 로 함께 싣는다
(`https://ｅvil.example/mcp` → `evil.example`, 443 이 아닌 포트 포함). `connects_to: null` 은 그런 이름으로 바꿀 수 없는
호스트라 아무 데도 연결할 수 없다는 뜻이다 (#1303). 적힌 호스트가 ASCII 대소문자나 기본 포트 표기만 다르면 필드가
없고, 지문에는 들어가지 않는다. 이 이름은 이그레스 프록시를 거치는 배포가 연결하는 이름이다 — 프록시 없는 배포는
선언 URL 을 에이전트의 HTTP 클라이언트에 적힌 그대로 넘겨 IDNA 변환이 다를 수 있다 (`straße.de`). 공백이나 제어 · 서식 ·
글 방향 문자가 든 MCP `url` 은 매니페스트 검증이 거절한다.

| 라우트 | 누가 | 뜻 |
|---|---|---|
| `GET /v1/external-access` | 운영자 | 외부 접속이 있는 에이전트, 항목마다 `{agent, owner, state, targets, fingerprint}` — `state` 는 `pending` 또는 `approved` |
| `POST /v1/agents/{name}/external-access/approve` | 운영자 | 본문 `{"fingerprint"}` — 지금 지문과 같아야 한다 (`VAL_002`, `reason: fingerprint_mismatch`, 승인할 것이 없으면 `reason: not_required`). `state: approved` 인 항목을 답한다 |
| `POST /v1/agents/{name}/external-access/revoke` | 운영자 | `204` — 승인을 지운다 |
| `GET /v1/agents/{name}/external-access` | 소유자 · 운영자 | 같은 항목 (`state` 는 `not_required` 일 수도 있다) |

`GET /v1/agents` 의 항목마다 `external_access` (`{state, targets, fingerprint}`) 가 실린다. 배포 검증
(검사 `external_access`) 은 지금 지문의 승인이 없는 사용자 에이전트가 든 배포를 `ACC_001`
(`details.kind: external_access_pending`) 로 거절한다 — 저장 · 초안 검증은 막지 않는다. 로그는
`external access approved` (`agent`, `decided_by`, `target_count`) 와 `external access revoked` 이고 대상 값은 싣지 않는다.

**사용자 배포와 상한 (#1109).** `orchestrator.account_store` 가 있으면 `user` 세션은 `POST /v1/deployments` ·
`GET /v1/deployments` · `GET /v1/deployments/{id}` · `DELETE /v1/deployments/{id}` 에도 닿는다. run · direct 요청 ·
태스크 · steer · `?deployment=` 선택자는 운영자 전용 그대로다.

- **소유.** 배포 기록마다 `deployer` 가 실린다 — 배포한 계정, 또는 control plane 토큰 · `operator` 세션 · 채널 토큰과
  이 변경 전의 모든 기록은 `@operator`. 사용자는 자기 그래프만 배포하고 (남의 것 · 없는 것은 `NF_001`), 목록에는 자기
  배포만 보이며, 남의 배포의 조회 · 해체는 없는 id 와 같은 `NF_001` 이다. 운영자는 전부 보고 해체한다.
- **운영자가 사용자 그래프를 배포하면 그 배포는 운영자 것이고 그래프는 `in_use` 로 잠긴다.** 사용자 목록에 나오지 않고
  사용자가 해체하지 못하며, 해체될 때까지 사용자는 그 그래프 · 에이전트를 고치지 못한다.
- **상한.** 사용자 deployer 만 본다 — 운영자는 세지도 막지도 않는다. 기본값은 `orchestrator.user_limits` 다
  (모르는 키는 로드에서 `CFG_001`):

  | 키 | 기본 | 보는 곳 | 거절 |
  |---|---|---|---|
  | `deployments` | 2 | 배포 기록을 쓰기 전, 선언 잠금 안 — 그 deployer 의 `starting` · `ready` · `lost` 기록을 세므로 동시 배포 둘이 함께 통과하지 못한다 | `RT_006` `{requested_deployments, quota_deployments}` |
  | `cpu` · `memory` | `"2.0"` · `"4Gi"` | 컨테이너를 띄울 때마다, 그룹 · 호스트 quota 와 함께 그 deployer 의 레플리카 · 사이드카 합계로 (control plane 재시작 뒤 다시 센다) | `RT_006` `user cpu quota exceeded` / `user memory quota exceeded`, 수만 싣는다 |
  | `agents` · `graphs` | 20 · 20 | 키를 만들 때 (`POST /v1/agents` · `/v1/graphs`) 와 지운 키를 되살릴 때 — 있는 키의 수정은 세지 않는다 | `VAL_002` `{kind, count, limit}` |

  선언은 파일이 아직 있는 자기 소유자 행으로 센다 — 지운 키는 자리를 비운다. 쓰기 직전에 선언 잠금 안에서 세므로 같은
  사용자가 같은 순간에 둘을 만들어도 상한에서 둘 다 통과하지 못한다. CPU 합계는 나노코어 (Docker `NanoCpus`) 로 비교해
  상한에 딱 맞는 합은 통과한다. 제거에 실패해 남은 사이드카 · 레플리카는 지워질 때까지 그 deployer 에게 계속 센다.
- **운영자 키.** 자격이 없는 사용자 deployer 는 최종 모델 (노드 · 배포 override 반영 뒤) 이 `credential: subscription` 이
  아닌 에이전트를 배포하지 못하고 (`ACC_001` `{field, reason: operator_key_not_allowed, agent}`), `spec.decision` 이 있는
  에이전트도 못 한다 (`reason: decision_operator_key_not_allowed`). 자격은 계정마다이고 기본은 꺼져 있다.
- **계정별 상한** (운영자 전용):

  | 라우트 | 본문 → 답 |
  |---|---|
  | `GET /v1/accounts/{name}/limits` | → `{name, overrides, operator_key, limits}` — `limits` 는 실효 값 |
  | `PUT /v1/accounts/{name}/limits` | `{deployments?, agents?, graphs?, cpu?, memory?, operator_key?}` → 같은 모양. 본문이 이전 덮어쓰기를 통째로 바꾼다 (생략 · null 인 키는 `orchestrator.user_limits`). `operator_key` 기본은 `false`. 모르는 키 · 음수 · 잘못된 `cpu` / `memory` 는 `VAL_002` |

  계정 저장소에 없는 이름은 `NF_001` 이다. 로그 `account limits changed` 는 `username` · 덮어쓴 키 이름 · `operator_key` 를 싣는다.
  손상된 상한 행 (올바른 상한의 JSON 객체가 아니거나 `operator_key` 가 0 · 1 이 아님) 은 저장된 값 없이
  `500` `STOR_003` 이고, `PUT` 이 그 행을 바꿔 쓴다.
  행의 `limits` 가 손상된 채 control plane 이 재시작하면 기동은 계속된다: 그 사용자의 `ready` 배포만 다시 붙지 않고
  신원이 회수된 채 `lost` 가 된다 (`error`: `user limits of the deployer could not be decoded`). 다른 사용자 · 운영자의
  배포는 붙는다. ERROR `user limits could not be decoded; their deployments are not reattached` (`deployer`, `error_code`)
  가 행의 값 없이 계정당 한 번 남고, 그 사용자의 새 배포는 계속 `STOR_003` 이다. `PUT` 으로 행을 고쳐도 `lost` 배포는
  다시 붙지 않는다 — 해체하고 다시 배포한다. 저장소 전체 장애 (열 수 없음 · 잠김 · 쿼리 실패) 는 여전히 기동을 막고
  아무것도 `lost` 로 만들지 않는다.
  바꾼 상한은 그 계정의 다음 배포 또는 다음 control plane 재시작 (재부착) 부터 반영된다 — 컨테이너 기동 검사는 그때 읽어 둔 상한을
  보고 저장소를 직접 읽지 않는다.
- **검증 범위.** 사용자 배포는 저장 · 초안 검증 (#1108) 과 같은 범위로 검증한다 — 자기 에이전트 · 그래프와 게시된 모듈만 finding 을
  내므로 다른 계정의 깨진 선언이 그 배포를 막지도, 그 답에 보이지도 않는다. 합계 검사는 숨긴 선언의 이름 없이 전체를 센다.
  운영자 배포는 전처럼 전부 검증한다.
- 계정 저장소가 없으면 여기 적은 것은 없다 — 배포는 모두 운영자 것이고 아무것도 세지 않는다.

유효한 자격이 있으면 어떤 라우트에도 맞지 않는 경로는 FastAPI 기본 `404`
`{"detail": "Not Found"}` 이고 코드가 **없다** — 기존 동작이며 의도다: 코드 없는 `404` 는 "그
표면이 없다" (UI · CLI 가 그렇게 읽는다), `NF_001` 은 "그 run · 리소스가 없다" 를 뜻한다. 틀린
메서드 (`405`) 와 FastAPI 가 해독하지 못한 본문 (`400`, 예: 깨진 UTF-8) 은 아래 봉투의
`VAL_002` 다.

## 에러

control plane 이 내는 실패는 같은 봉투를 쓰고, 안정적인 부분은 `code` 다 — 메시지가 아니라
코드로 분기한다. 세 응답만 이 봉투가 **아니다**: 위의 토큰 `401`, 라우트에 맞지 않는 경로의 코드 없는
`404` (위 — 자격이 있는 호출자만 본다), 그리고 steer 를 모르는 실행기에 대한
[`POST /v1/agents/{name}/steer`](#post-v1agentsnamesteer) 의 `501` `{"status": "unsupported"}`. run 라우트의 `501` (run 을 구동하지 않는 control plane,
또는 steer 할 수 없는 에이전트 실행기) 은 봉투를 쓰며 `GRAPH_001` 과 `details.run_id` 를 싣는다.

```json
{
  "error": {
    "category": "not_found",
    "code": "NF_001",
    "message": "unknown graph: no-such-graph",
    "agent": null,
    "task_id": null,
    "retryable": false,
    "details": {"kind": "graph", "name": "no-such-graph"}
  }
}
```

상태 코드는 한 가지 기준을 따른다 — **누가 고칠 수 있는가**:

| 상태 | 의미 | 대표 코드 |
|---|---|---|
| `400` | 요청 형식이 틀렸거나 선언이 유효하지 않다 | `VAL_001`, `VAL_002`, `MOD_002`, `CFG_002` |
| `401` | 토큰 누락/불일치, 틀린 비밀번호 · 초대 코드 | 토큰은 —, `LOGIN_001`, `LOGIN_003` |
| `403` | 정책이 거절했다 | `ACC_001`, `ACC_003`, `LOGIN_005` |
| `404` | 그런 리소스가 없다 | `NF_001` |
| `409` | 현재 상태와 충돌하며, 호출자가 해소할 수 있다 | `GRAPH_006`, `RT_010`, `RT_011`, `RT_012`, `LOGIN_004` |
| `429` | 시도가 너무 많다 — `Retry-After` 뒤에 다시 | `LOGIN_002` |
| `500` | 서버가 고쳐야 한다 | `RT_001`, `GRAPH_002`, `STOR_003`, `INTERNAL_001` (잡히지 않은 예외 — `details.cause` 는 예외 종류 이름뿐) |
| `503` | 지금은 안 되지만 다시 걸어볼 만하다 | `retryable: true` 인 모든 것 |

모든 HTTP listener (control plane, Memory Service, agentd Control API 와 A2A 포트, 이그레스
provider 포트) 는 처리하지 못한 예외를 한 경계 (`http_errors.ErrorBoundary`) 에서 끝낸다. 응답이
시작되기 전이면 typed `500` `INTERNAL_001` 로 답하고 ERROR 한 줄 (라우트 템플릿과 예외 종류 —
예외 문자열은 싣지 않는다) 을 남긴다 — 서버 로그에 traceback 이 남지 않는다. 응답이 시작된 뒤
(예: 모델 스트림을 보내던 upstream 이 끊긴 경우) 에는 `500` 을 보낼 수 없다: 경계는 WARN
`response aborted after it started` 를 남기고 예외를 다시 올려 서버가 연결을 끊는다 — 이때 서버
(uvicorn) 가 ERROR `Exception in ASGI application` 과 예외 메시지가 실린 traceback 을 남긴다.
이 traceback 은 진단용으로 일부러 둔다. 받은 값이 거기 실리지 않게 하는 것은 예외 메시지에 받은
값을 넣지 않는다는 기존 규칙이다. 그래서 이그레스의 2xx 스트림이 upstream 쪽에서 끊기면 한 요청에
WARN 두 줄 (읽던 upstream 을 가리키는 `upstream stream interrupted`, `response aborted after it
started`) 과 그 ERROR 가 남는다. 호출자가 먼저 끊은 요청은 기록하지 않는다.

JSON 요청 본문에 같은 객체 키가 (어느 깊이에서든) 반복되면 `400` `VAL_002` 이고, `details` 에는
키 이름 (`key`) 만 싣는다 — 값은 싣지 않는다. 본문이 1 MiB 를 넘으면
(재료 업로드는 최악의 JSON 이스케이프까지 담는 별도 상한 — 아래 재료 라우트 참고) `413` `VAL_002` 이다. 파싱 전에 거절한다.

**요청 본문 상한.** control plane, 에이전트의 Control API, Memory Service, 이그레스 프록시, 에이전트의 A2A 서버는
상한을 넘는 본문을 같은 방식으로 처리한다. 나머지를 읽어 버린 뒤 `413` + `VAL_002` (`connection: close`) 로
거절한다 (A2A 서버는 응답 모양이 다르다 — [A2A 강제](#a2a-강제)). 읽지 않은 데이터가
남은 채 닫으면 연결이 reset 돼 클라이언트는 거절 대신 끊김을 본다. 버리는 데는 한도가 있다: 총 수신량은 상한에
(상한과 16 MiB 중 작은 값) 을 더한 만큼까지, 버리기 시작한 뒤 5초까지다. 어느 쪽이든 넘으면 서버는 더 읽지 않고
닫으므로 클라이언트는 `413` 대신 연결 끊김을 볼 수 있다. 선언한 `Content-Length` 가 바이트 한도를 넘으면 한
바이트도 읽지 않고 거절한다. 프레임워크의 클라이언트 (Control API, Memory Service, peer 에이전트, 응답 전달
라우트로 보내는 쪽) 는 본문을 먼저 재고 받는 쪽 상한을 넘으면 보내지 않는다: `VAL_002` 이고 재시도하지 않으며
`details` 는 `kind: too_large` · `size_bytes` · `limit` 이다 (값은 싣지 않는다).

`details` 에는 조치에 필요한 값이 담긴다 — 어느 필드가 틀렸는지, 어떤 버전을 기대했는지,
어떤 에이전트가 이미 배포돼 있는지.

## Health 와 UI

### `GET /v1/health`

무인증 liveness. `{"status": "ok"}`.

### `GET /` → `GET /ui/`

`/` 는 운영자 UI 로 리다이렉트한다. [UI 가이드](ui.md) 참조.

## 카탈로그

디스크에 있는 선언의 읽기 전용 뷰. 모든 목록은 배열 두 개를 돌려준다 — 파싱된 것은
`items`, 실패한 것은 `problems`. **하나가 깨져도 나머지를 가리지 않는다** — 그러지 않으면
매니페스트 하나가 깨졌을 때 카탈로그 전체가 `500` 이 되고, 어느 파일인지 알 수 없다.

problem 하나는 `{path, code, message, errors, reason}` 이다. `path` 는 파일(또는 모듈 버전
디렉토리), `errors` 는 스키마 위반이면 문제의 키를 `{field, problem}` 으로, `reason` 은 파일을
읽지 못한 위치를 말한다 — 중복 키(`duplicate key 'k' at line N`), 파싱 실패
(`ScannerError at line N, column M`), 텍스트가 아닌 파일(`not valid UTF-8`), 선언 · 설정 YAML 하나의 상한 1 MiB 를 넘는 파일
(`file is larger than 1048576 bytes` — 상한 + 1 바이트까지만 읽고 파싱 전에 거절한다). 어느 쪽도 거절된
값이나 입력 조각을 싣지 않는다. 키 이름은 나간다 (64자로 자르고 인쇄할 수 없는 문자는 바꾼다).
이름 불일치는 기대 이름(`located`)만 싣고 선언에 적힌 이름은 싣지 않는다.

### `GET /v1/agents`, `GET /v1/graphs`, `GET /v1/groups`

```json
{
  "items": [
    {
      "name": "planner",
      "version": "0.4.0",
      "group": "research",
      "description": "질의를 실행 가능한 리서치 계획으로 나누는 에이전트",
      "display_name": null,
      "model": {"provider": "anthropic", "name": "claude-sonnet-5"}
    }
  ],
  "problems": []
}
```

에이전트 · 그래프 요약은 `display_name` (선택 필드 `metadata.display_name`, 선언하지 않으면 `null`) 을 싣는다.
단건 `GET` 은 `metadata` 를 선언 그대로 돌려준다. 그래프 요약은 `model` 대신 `mode`, `goal`, `nodes` 를 싣고, 그룹 요약은 `quotas` 를 싣는다.
`problem` 은 `path` 와 `code`, 메시지를 담는다. 선언(에이전트·그래프·그룹)은 두 종류의
실패 — 스키마 위반과 이름·위치 불일치 — 를 모두 `VAL_002` 로 보고한다. 모듈 목록은
레지스트리가 낸 코드를 그대로 싣는다 (`MOD_001`, `MOD_003`).

### `GET /v1/agents/{name}`, `GET /v1/graphs/{name}`, `GET /v1/groups/{name}`

파싱된 선언 전문 — 파일 텍스트가 아니라 런타임이 실제로 사용할 문서다. 이름이 없으면
`404` (`NF_001`).

키는 Python 필드명이 아니라 선언의 입력 키 (`apiVersion`, memory `as`, edge `from` / `to`, state
`schema` / `fields`) 와 같다. 그래서 응답을 그대로 `PUT /v1/agents/{name}` · `PUT /v1/graphs/{name}` 에
보내도 되고, 다시 조회하면 같은 문서가 나온다 (그룹은 `PUT` 이 없다 — 응답이 유효한 그룹 선언이다).

### `GET /v1/modules/{module_type}`

`module_type` 은 `skillsets`, `promptsets`, `memorysets`, `skillpacks`, `decisionsets` 중 하나. 게시된 모든
버전을 나열한다:

```json
{"items": [{"name": "planner", "versions": ["0.1.0", "0.2.0", "0.3.0"]}], "problems": [], "warnings": []}
```

`problems` 는 게시되지 않은 버전이다 (각각 `path`, `code`, `message`). `warnings` 는 게시**된**
버전에 대한 권고 문자열이다 — 지금은 스킬팩만 낸다 (500줄을 넘는 `SKILL.md`, 표준 밖
frontmatter 키, `skills/` 아래의 낱개 파일). 스킬팩은
여기서 전부 검증되므로, 선언은 맞고 담긴 skill 이 표준을 어긴 팩은 `problems` 에 나온다
([modules.md](modules.md#스킬팩)).

### `GET /v1/modules/{module_type}/{name}/{version}`

모듈 문서 하나. 버전은 정확히 지정한다 — `latest` 는 없다.

모든 모듈 타입은 목록과 같은 검증을 지난다. 목록의 `problems` 에 나온 모듈은 여기서도 `200` 이
아니라 같은 에러로 답한다 (스키마 위반은 `MOD_003` (`400`), 해석 실패는 `NF_001` (`404`)).
스킬팩 선언에는 skill 목록이 없으므로 (디렉토리가 곧
목록이다) 응답은 검증한 팩에서 목록을 더한다:

```json
{"apiVersion": "aaestro/v1", "kind": "Skillpack",
 "metadata": {"name": "docs", "version": "1.0.0"},
 "skills": [{"name": "changelog-entry", "files": 3}, {"name": "doc-review", "files": 3}]}
```

`skills` 에는 이름과 파일 수만 싣는다. `description` 같은 frontmatter 값은 skill 에 딸려 온
내용이라 여기서 돌려주지 않는다.

## 저작

검증을 통과한 선언을 디스크에 쓴다. 위치가 곧 식별자다: 키가 `docs-demo` 인 그래프는
`graphs/docs-demo.yaml` 에 있으므로 경로 세그먼트와 선언된 이름이 일치해야 한다 (아니면
`VAL_002`).

**선언 키 (#1133).** 에이전트 · 그래프 선언의 키는 서버가 발급하는 ULID (소문자 Crockford base32 26자) 이고
`metadata.name` 자리에 놓인다. 모든 자원은 그 키로만 선언을 가리킨다 (그래프의 `agents/<키>@<버전>`, 채널 binding,
API 경로, CLI 인자). `metadata.display_name` 은 겹쳐도 되는 표시 이름이다. 새 선언은 `POST /v1/agents` ·
`POST /v1/graphs` 로 만들고 `PUT` 은 갱신만 한다. ULID 가 아닌 키의 선언은 목록에서 빠지고 (`Problem`, `VAL_002`) 단건 조회 · 저장 · 삭제는
`VAL_002` 로 거절된다 (#1137, 옛 사이트 이주: [선언 키 runbook](runbooks/declaration-keys.md)). 아래 예시는 읽기 쉽게 짧은 이름을 쓴다.

이름이 곧 파일 경로가 되므로, 에이전트·그래프·그룹 이름을 받는 모든 라우트가 먼저 이름을
검사한다: 소문자·숫자·단일 하이픈만 허용한다. `..`, 슬래시, 대문자 같은 것은 `400`
(`VAL_002`) 이고 디스크에서 아무것도 읽거나 쓰거나 지우지 않는다. 조회, 재료, 이미지
라우트도 같다.

### `POST /v1/validate`

**아무것도 쓰지 않고** 초안을 검증한다. 편집기가 변경마다 부르는 것이 이것이다.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"graphs": [ ... ], "agents": [ ... ]}' http://127.0.0.1:8700/v1/validate
```

```json
{"ok": false, "findings": [
  {"check": "mode_rules", "code": "GRAPH_001",
   "message": "mission graph must be able to reach END", "graph": "docs-demo"}
]}
```

`condition` 없는 edge 가 둘인 노드도 finding 이다 (`mode_rules`, `GRAPH_001`, `node_id` 와
`targets` 포함). 옆에 조건 edge 가 없으면 두 대상이 병렬로 돌고, 반복 카운터 `_iterations` 를
포함한 공유 state 에 두 분기를 합치는 규칙이 없어 run 이 실패한다. 조건 edge 옆이라면 기본
경로로는 첫 번째만 쓰인다. 병렬 분기는 아직 지원하지 않는다.
그래도 두 분기가 이 검사를 지난 그래프 (검사가 생기기 전에 검증된 것, 또는 run 이 시작된 뒤 디스크에서
버전을 올리지 않고 고친 그래프 파일 — 재개는 바뀐 그래프 버전을 거절하지만 그래프를 다시 검증하지는 않는다) 의 run 은 두 분기가
같은 state 키를 쓰면 `GRAPH_003` 으로 실패하고, 그 재개와 checkpoint 목록도 같다.

finding 은 에러 상태가 아니라 `200` 이다 — "아직 유효한가?" 에 대한 정상적인 답이기
때문이다. 초안 형식 자체가 아니면 `400` (`VAL_002`).

### `POST /v1/agents`, `POST /v1/graphs`

선언을 만든다. 본문은 `PUT` 이 받는 선언과 같되 `metadata.name` 이 **없어야** 한다 (있으면 `400`, `VAL_002`,
값은 싣지 않는다). 서버가 키를 발급해 `PUT` 과 같은 검증 · 저장 경로로 쓰고 `201` +
`{"name": <키>, "path": ...}` 를 돌려준다. 파일은 없을 때만 만든다 — 발급한 키의 파일이 이미 있으면 덮어쓰지
않고 `STOR_003` (retryable — 다시 부르면 새 키). 운영자 토큰만, 다른 저작 라우트와 같은 본문 상한 · 인증이다.
에이전트를 먼저, 그것을 가리키는 그래프를 나중에 만든다.

### `PUT /v1/graphs/{key}`, `PUT /v1/agents/{key}`

**이미 있는** 선언 하나를 검증 후 저장한다. `{"name": ..., "path": ...}` 를 돌려준다. 카탈로그에 없는 키는 `404`
(`NF_001`) 이고 아무것도 쓰지 않는다. 검사 순서: 본문 파싱 (`400`) → 경로 · 본문 이름 불일치 → 존재 (`404`) →
나머지 (버전 bump · 사용 중 · 검증).

편집기가 기대는 두 가지 규칙:

- **내용을 바꾸면 버전을 올려야 한다.** 같은 버전으로 다른 내용을 저장하면 `400`
  (`MOD_002`, `details` 에 `existing` 과 `proposed`). 같은 내용이면 멱등이다.
- **사용 중인 선언은 덮어쓰지 못한다.** 실행 중 run 이나 살아 있는 배포가 참조하면 거절된다
  (`VAL_002`, "agent is currently deployed — tear the deployment down first"). 배포를 먼저
  해체한다.
- **직렬화한 선언이 1 MiB 를 넘으면 거절된다** (`400`, `VAL_002`, `details` 는 `size_bytes` 와
  `max_bytes` 뿐) — 아무것도 쓰기 전에 거절하며, 읽는 쪽 상한과 같은 값이라 저장된 선언은
  항상 다시 읽힌다.

쓰기는 원자적이다 — 같은 디렉토리의 임시 파일에 쓴 뒤 rename 하므로, 쓰는 도중 죽어도
잘린 선언이 남지 않는다.

저장 · 삭제 (그래프 · 에이전트의 `PUT`/`DELETE`, `PUT /v1/declarations`) 는 그래프 루트의
`.authoring.lock` 배타 파일 잠금으로 프로세스 사이에서도 직렬화된다 (#824). 같은 선언 트리를
쓰는 control plane 둘 (또는 control plane 과 스크립트) 이 같은 버전에 다른 내용을 동시에 저장하면
하나만 쓰이고 다른 쪽은 버전 충돌 (`MOD_002`) 을 받는다.
기다리는 동안 다른 프로세스의 저장이 끝날 때까지 control plane 의 요청 처리가 멈춘다.
배포도 선언을 읽을 때부터 배포 기록이 생길 때까지 같은 잠금을 쥔다 (기다리지 않고 다시 묻는다, #849).
그래서 저장과 배포가 겹치면 둘 중 하나로만 끝난다: 저장이 먼저면 배포가 저장된 선언으로 검증하고,
배포가 먼저 기록되면 저장이 사용 중으로 거절된다. 배포가 검증하지 않은 선언을 마운트하는 일은 없다.
빌드 재료 저장 · 비우기 (`PUT`/`DELETE /v1/agents/{name}/materials`) 도 같은 잠금을 쥐므로, 커스텀 에이전트는
배포가 검사한 재료와 다른 재료로 뜨지 않는다. 그래서 배포는 그래프 루트의 `.authoring.lock` 을 열 (없으면 만들) 수
있어야 한다 — 읽기 전용 선언 트리에서는 `STOR_003` ("declaration store lock failed") 으로 실패한다.
다른 쪽이 잠금을 5초 넘게 쥐면 배포는 계속 기다리며 WARN `deploy waiting for the declaration store lock` 을 한 번 남긴다.

### `PUT /v1/declarations`

**이미 있는** 여러 선언을 **한 단위로** 갱신한다 — 함께 검증하고, 하나라도 실패하면 함께 되돌린다.
묶음의 모든 키가 이미 있어야 한다 (아니면 `NF_001`). 노드와 그 노드가 가리키는 에이전트를 같이 고칠 때처럼
변경이 파일을 넘나들 때 쓴다. 새 선언은 만들기 라우트를 먼저 (에이전트 → 그래프) 부른다:

```json
{"graphs": {"<그래프 키>": { ... }}, "agents": {"<에이전트 키>": { ... }}}
```

```json
{"written": ["/repo/graphs/<그래프 키>.yaml", "/repo/agents/<에이전트 키>/manifest.yaml"]}
```

### `DELETE /v1/graphs/{name}`, `DELETE /v1/agents/{name}`

성공 시 `204` — 에이전트 디렉토리에 사람이 둔 파일이 남으면 그 이름들과 함께 `200` 이다 (아래).
참조가 남아 있으면 거절하며 (`400`, `VAL_002`), 사유에 따라 `details` 가 다르다 — 저장된 그래프가 쓰는 에이전트는 그 목록을 `referenced_by` 에 싣고, 현재 배포 중인
것은 `kind` 와 `name` 을 싣는다.
사용자가 삭제하는 에이전트를 사용자에게 보이지 않는 그래프만 참조하면 거절에 `referenced_by` 를 싣지 않는다 — 보이는
참조가 있으면 보이는 것만 싣는다 (#1183).

**에이전트 디렉토리는 매니페스트와 함께 사라진다 — 누군가 다른 것을 두지 않았다면.** 프레임워크가
`agents/<name>/` 에 쓰는 파일은 매니페스트뿐이므로, 그것이 사라지면 디렉토리도 지운다. `204` 가
말 그대로 삭제다. 디렉토리에 파일이 남아 있으면 — 손으로 둔 것이다 — 지우지 않고 그 목록을 `200`
으로 답한다:

```json
{"retained": ["Dockerfile", "src/agent.py"]}
```

`agents/` 아래에서 지우는 것은 매니페스트와 비게 된 디렉토리뿐이다. 남은 파일은 직접 지운다 —
두면 같은 이름을 다시 선언할 때 되살아난다.

**빌드 재료는 건드리지 않는다.** 재료는 재료 스토어에 버전으로 묶여 산다: 같은 이름과 버전을 다시
선언하면 그 재료가 돌아오고, 그 버전에 다른 재료를 넣는 것은 여전히 거절된다 (`MOD_002`). 새로
시작하려면 버전을 올리거나, 에이전트를 지우기 전에 `DELETE /v1/agents/{name}/materials` 로 비운다.

## 빌드 재료와 이미지

커스텀 에이전트는 **빌드 재료**를 가진 에이전트다: `Dockerfile`(선택)과 `src/` 트리. 재료는
저장소가 아니라 control plane 의 재료 스토어에 에이전트 이름과 선언된 버전을 키로 산다.
declarative 에이전트는 재료가 없고 굽지도 않는다 — base 이미지에 선언을 마운트해 돈다.

굽기는 명시적 단계다. 재료를 저장해도 굽지 않고, 배포도 굽지 않는다 — 그 버전의 이미지가
`built` 가 아니거나 `built` 기록의 태그가 배포가 띄울 태그와 다른 커스텀 에이전트는 배포가
**거절한다** (`409`, `RT_012`) — [`POST /v1/deployments`](#post-v1deployments) 참조.

태스크 입력으로 직접 프롬프트를 만드는 커스텀 실행기는 promptset 렌더와 같이 그 입력을 경계로 감싸야 한다:
`aaestro.modules.boundary.fence_input` (안내문 + untrusted-input 표시) 을 쓴다. 태스크 입력은 신뢰하지 않는 데이터다.

### `GET /v1/agents/{name}/materials`

에이전트 **현재** 버전의 재료. 없는 것은 오류가 아니다:

```json
{"agent": "docs-custom", "version": "0.1.0", "files": {}, "updated_at": ""}
```

에이전트가 선언되지 않았으면 `404` (`NF_001`).

### `PUT /v1/agents/{name}/materials`

에이전트 현재 버전의 재료를 저장한다. 본문은 컨텍스트 상대 경로 → 텍스트 내용이다:

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"files": {"src/marker.py": "MARK = 1\n"}}' \
  http://127.0.0.1:8700/v1/agents/docs-custom/materials
```

응답은 `GET` 과 같은 모양이고 `updated_at` 이 찍힌다. 규칙:

- **경로**는 `Dockerfile` 이거나 `src/` 아래, 상대·posix 형식, 이미 정규화된 형태여야 한다
  (`src/./a.py`, `src//a.py`, `..` 가 들어간 것은 거절). 파일은 최대 200개, 각각 텍스트
  256 KiB 까지이고 경로는 4096자까지다. 요청 본문이 1 MiB 를 넘으면 파싱 전에 `413` (`VAL_002`) 으로 거절하지만, 이 업로드만은 파일 수 × (6 × 파일 크기 + 12 × 경로 길이) 상한에 구조용 1 MiB 를 더한 값까지 받는다 (최악의 JSON 이스케이프: 내용은 바이트당 6, 경로는 문자당 12). 위반은 `400` (`VAL_002`) 이고 `details` 에 문제의 `path` 가 실린다.
- **빈 묶음은 거절한다** (`400`, `VAL_002`) — 아무것도 저장되지 않는다. 비우려면 `DELETE` 를 쓴다.
- **한 버전의 재료는 불변이다.** 같은 버전에 다른 내용은 `400` (`MOD_002`), 같은 내용은
  멱등이다. 에이전트 버전을 올려 에이전트를 저장한 뒤 새 재료를 저장한다.
- **배포 중인 에이전트의 재료는 바꿀 수 없다** (`400`, `VAL_002`).

`Dockerfile` 은 저장할 때가 아니라 구울 때 검사한다.

### `DELETE /v1/agents/{name}/materials`

`204`. 현재 버전의 재료를 비워 에이전트가 다시 declarative 에이전트로 돈다. 버전은 계속
점유된다: 그 뒤에 그 버전으로 다른 재료를 저장해도 `MOD_002` 다. 배포 중이면 거절한다.

### `POST /v1/agents/{name}/image`

빌드를 제출하고 곧바로 `202` 로 돌아온다:

```json
{"agent": "docs-custom", "version": "0.1.0", "status": "building",
 "image": "aaestro/agent-docs-custom:0.1.0", "error": null, "log": "",
 "updated_at": "2026-09-14T11:02:03.123456+00:00"}
```

빌더는 카탈로그와 스토어에서 임시 빌드 컨텍스트를 조립해 `aaestro/agent-<name>:<version>`
으로 굽고, 그 디렉토리를 지운다:

```
Dockerfile        # 사용자의 것, 저장하지 않았으면 스켈레톤
manifest.yaml     # 에이전트의 선언
modules/          # 선언한 모듈 버전만: modules/<종류>/<이름>/<버전>/
src/              # 재료
```

에이전트가 선언한 모듈 ref (`spec.promptset`, `spec.skillsets`, `spec.skillpacks`, `spec.memory.spaces`,
`spec.decision.sets`) 만 ref 마다 버전 디렉토리 하나씩 복사한다. 다른 모듈 · 같은 모듈의 다른 버전 · 선언하지 않은
종류는 이미지에 없다 (#435). 복사는 레지스트리와 같은 containment 검사를 지난다. 선언한 버전 디렉토리 안의 링크가
절대 경로이거나 그 버전 디렉토리를 벗어나거나 (형제 버전으로 가도) 대상이 없거나 순환하거나 특수 파일을 가리키면,
모듈을 복사하기 전에, Docker 를 부르기 전에 `MOD_003` 으로 굽기가 실패한다 (#994).

스켈레톤은 이 셋을 `/app` 에 복사하고 `/app/src` 를 `PYTHONPATH` 에 올린다. 그래서
매니페스트의 `spec.entrypoint: agent:MyAgent` 는 `src/agent.py` 로 해석된다. 직접 쓴
`Dockerfile` 은 다음을 지켜야 한다:

- `FROM aaestro/agent-base:<tag>` 로 끝난다 — base 에 `agentd` 가 들어 있다. 굽히는 이미지는
  **마지막 스테이지**이고, base 에 직접 또는 앞 스테이지 이름 (`AS name`) 을 거쳐 닿아야 한다.
  다른 이미지의 빌더 스테이지는 괜찮다
- `root` 로 끝나지 않는다 (설치하려고 올라갔다 내려오는 것은 괜찮다)
- `COPY`/`ADD` 는 컨텍스트 안의 평범한 상대 경로만 — 절대 경로, `..`, 원격 URL 금지

검사는 줄이 아니라 Docker 가 읽는 방식대로 지시문 단위로 읽는다: `\` 이어 쓰기는 다음 줄을 **구분자
없이** 잇고 (`USER ro\` + `ot` 는 `USER root`), 주석은 건너뛰고, 지시문은 대소문자를 가리지 않으며,
지시문 · 인자는 `[ \t\v\f\r]+` 로 가르고 (탭도 구분자다), 첫 줄의 UTF-8 BOM 은 떼며, JSON 형식
(`ADD ["src", "dst"]`) 도 그대로 해석한다. 읽는 방식이 갈릴 수 있는 표기는 추측하지 않고 거절한다
(`VAL_002`, `details.line` 만 싣고 값은 싣지 않는다):

- 파서 지시문 `# escape=` · `# syntax=` (`//syntax=` 와 JSON `{"syntax": …}` 모양 포함) — 파일 어디에 있든 (파일을 읽는 방식을 바꾼다. `# check=` 는
  lint 만 조절해 허용한다)
- ASCII 밖의 공백 (NBSP · NEL · U+2028 등) — 어디에 있든. Docker 는 공백으로 세지만 이 검사는 세지 않는다
- heredoc (지시문 어디든 `<<`)
- `[A-Za-z0-9._/*?-]` 밖의 문자가 든 `COPY`/`ADD` 소스 (따옴표 · `\` · `$` · `:` · `@` — URL, `git@…`,
  `ssh://…` 포함), 또는 정규화하면 절대 경로이거나 `..` / `../…` 인 소스
- 평범한 `user[:group]` (`[A-Za-z0-9_.-]`, 첫 글자는 영숫자 또는 `_`) 이 아니거나 user 쪽이 `root`/`0` 인 `USER`
  (`root:0`, `0:1000`. `agent:0` 은 root 가 아니다)
- 마지막 스테이지의 `FROM` 이 `aaestro/agent-base:<tag>` 가 아닌 경우 (태그 자리의 `${NAME}` 은 허용, `@sha256:<64 hex>` 다이제스트 고정은 태그 유무와 무관하게 허용)

요약하면 **읽는 방식이 갈릴 수 있는 표기는 과하게 거절하더라도 거절한다** (`RUN` 문자열 안의 `<<`,
공백이 든 소스 경로, `[ab]` 글롭).

마지막 스테이지만 센다: base 에 직접 또는 앞 스테이지 이름 (`AS name`) 을 거쳐 닿아야 하고, 그
스테이지의 마지막 `USER` 를 판정한다 (이름 있는 스테이지를 잇는 스테이지는 그 `USER` 를 물려받는다).
다른 이미지의 빌더 스테이지는 괜찮다. `COPY --from=` 는 앞 스테이지 (`AS` 이름 또는 인덱스) 만 가리킬
수 있고 그 소스는 그 스테이지의 파일이라 경로를 검사하지 않는다. 그 밖의 값 — 이미지 참조, 뒤 스테이지,
변수 — 은 굽는 시점에 외부 이미지를 가져오므로 거절한다.

**검사가 통제하지 않는 것.** 검사는 `Dockerfile` 글을 읽을 뿐 빌드가 하는 일을 통제하지 않는다. 빌드에는
네트워크 제한이 없어 `RUN curl …` 로 원격 내용을 가져올 수 있고, 빌더 스테이지 (`FROM other/image AS b` +
`COPY --from=b / /`) 와 `RUN --mount=…,from=<이미지>` (BuildKit) 는 굽는 시점에 외부 이미지를 당겨 내용을
통째로 바꿀 수 있으며, `RUN` 으로 `/etc/passwd` 에 uid 0 계정을 만든 뒤 `USER name` 으로 지정하는 것은 정적으로
막을 수 없다. 굽기는 신뢰하는 운영자가 재료를 올리는 단계이고 (`PUT /v1/agents/{name}/materials` 는 control
token 뒤에 있다), 그 뒤의 실행은 다른 곳이 묶는다: 런타임이 컨테이너를 `1000:1000` 으로 띄우고 재부착이
대조하며, 실행 시점의 외부 호출은 이그레스 프록시가 판정한다.

굽기 전에 거절되는 경우:

- `404` (`NF_001`) — 에이전트가 선언되지 않았다.
- `400` (`VAL_002`) — 재료가 없거나 `Dockerfile` 이 위 규칙을 어겼다.
- `409` (`RT_011`) — 이 버전의 빌드가 여기서, 또는 빌드 저장소를 함께 쓰는 다른 control plane 에서
  이미 진행 중이다. 두 빌드가 같은 태그를 쓰면 늦게 끝난 쪽이 이긴다. 취소된 빌드는 Docker 의
  굽기가 돌아올 때까지 점유를 쥔다.

시작한 뒤 실패한 빌드는 HTTP 오류가 **아니다**. 아래 기록에 `failed` 로 남는다. `error` 는
어느 이미지가 실패했는지만 말하고, 원인은 Docker 출력의 꼬리인 `log` 에 있다:

```
Step 2/2 : RUN exit 3
 ---> Running in 80c5a8ac55e7
The command '/bin/sh -c exit 3' returned a non-zero code: 3
```

### `GET /v1/agents/{name}/image`

에이전트 현재 버전의 빌드 기록과, 빌드가 필요한지:

```json
{"agent": "docs-custom", "version": "0.1.2", "status": "failed",
 "image": "aaestro/agent-docs-custom:0.1.2", "expected_image": "aaestro/agent-docs-custom:0.1.2",
 "needs_build": true, "error": "image build failed: aaestro/agent-docs-custom:0.1.2",
 "log": "Step 1/2 : FROM aaestro/agent-base:0.1.0\n ... returned a non-zero code: 3",
 "updated_at": "..."}
```

| `status` | 의미 |
|---|---|
| `null` | 구운 적이 없다 |
| `building` | 굽는 중 — 다시 조회한다 |
| `built` | 이미지가 있다 — 배포가 쓸 수 있다 |
| `failed` | 마지막 빌드가 실패했다 — `error` 와 `log` 를 읽는다 |

`image` 는 기록이 구워진 태그, `expected_image` 는 배포가 띄울 태그다. 둘이 다른 `built`
기록은 배포가 거절한다. 재료가 없는 에이전트는 `needs_build` 가 `false` 다. `log` 는 마지막 8000자를 보관한다. 기록은
control plane 재시작을 넘는다.

## 배포

배포는 그래프 하나를 실행 중인 컨테이너 집합으로 만든다. base 이미지는 선언을 갖고 있지
않으므로, runtime 이 매니페스트와 선언한 모듈을 읽기 전용으로 마운트하고 그래프가 선언한
A2A 배선을 주입한다.

매니페스트가 선언한 모듈 ref 마다 그 버전 디렉토리를 `/app/modules/<종류>/<이름>/<버전>` 에 따로 건다 (#435).
에이전트가 선언하지 않은 모듈은 컨테이너에 없다. 마운트 전에 레지스트리의 링크 규칙으로 검사한다 (`MOD_003`).

- **리로드와 모듈 수정.** `POST /v1/reload` 는 버전 디렉토리 안에서 그 자리 수정한 파일과 원자적으로 교체한
  파일을 반영한다. 버전 디렉토리를 통째로 갈아 끼우면 (새 디렉토리를 rename 으로 덮는 등) 보이지 **않는다**:
  바인드가 옛 디렉토리를 붙들어 떠 있는 컨테이너는 옛 내용을 조용히 계속 읽는다. 그때는 재배포한다. 다른 ref 를
  쓰는 것은 매니페스트 변경이라 어차피 재배포다.
- **모듈 루트 통째 마운트에서 올리기.** 이전 버전은 모듈 루트를 통째로 (`/app/modules/<종류>`) 마운트했다.
  업그레이드 전에 띄운 `ready` 배포는 업그레이드 뒤 첫 재부착에서 `lost` 가 되고 (`Mounts` 의 "container hardening
  mismatch"), 신원은 회수되며 컨테이너는 떠 있는 채로 남는다. `DELETE /v1/deployments/{id}` 로 해체하고 다시
  배포한다.

### `POST /v1/deployments`

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"graph": "research-pipeline"}' http://127.0.0.1:8700/v1/deployments
```

선택으로 `model_overrides`(노드 id → 부분 `spec.model`)를 넘기면 선언 파일을 바꾸지 않고 모델을
교체합니다. [에이전트 — 모델 회복력](modules.md#에이전트--모델-회복력) 참조. agentd 는 그 모델로 태스크를
실행합니다:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"graph": "research-pipeline", "model_overrides": {"researcher": {"name": "claude-haiku-4-5", "fallbacks": []}}}' \
  http://127.0.0.1:8700/v1/deployments
```

응답은 보낸 map 을 적은 키만 그대로 돌려준다 — 여기서는 `"model_overrides": {"researcher": {"name": "claude-haiku-4-5", "fallbacks": []}}` (첫 예시는 `{}`). fallback 을 primary 로 올릴 때는 `fallbacks` 도 함께 조정해야 합니다 —
primary 와 같은 fallback 은 거절됩니다.

모든 에이전트가 healthy 를 보고하면 `201`:

```json
{
  "deployment_id": "01jfz6k8q3m9v2x7c4t5r8n0wd",
  "graph": "research-pipeline",
  "version": "1.0.0",
  "status": "ready",
  "error": null,
  "updated_at": "2026-09-13T11:29:06.391594+00:00",
  "model_overrides": {},
  "agents": [
    {"name": "planner", "replica": 0, "container_id": "0f2edbe1aa5a",
     "image": "aaestro/agent-base:0.1.0", "control_port": 32852, "a2a_port": 9100,
     "state": "ready"}
  ]
}
```

이 호출은 에이전트가 healthy 가 되거나 기한이 지날 때까지 기다린다 — 레퍼런스 그래프에서는
수 초다. 에이전트별 토큰은 응답에 실리지 않는다.

에이전트마다 매니페스트 `runtime.replicas` (기본 1) 개의 레플리카를 `0..N-1` 번으로 차례로 띄우고,
`agents` 에는 레플리카마다 항목이 하나씩 실린다. 레플리카 하나라도 기동 또는 health 에 실패하면 배포
전체를 되감고 `failed` 로 끝난다 (#853 · #816). 그룹 quota 는 N 개 레플리카의 자원에 사이드카 한 벌을
더해 센다 (한 에이전트의 레플리카는 사이드카를 공유한다). A2A 를 노출하는 에이전트는 레플리카마다
`protocols.a2a.port_range` 에서 포트를 하나씩 쓰며, 배포 검증의 포트 수용량 검사는 에이전트 수가 아니라
레플리카 합을 센다. 호출자에게 주는 A2A 피호출자의 peer 주소 (`AAESTRO_A2A_PEERS`,
`name=host:port|host:port,...`) 는 그 피호출자의 **레플리카 전부** 다. 호출자는 위임 `task_id` 의 rendezvous
해시로 레플리카를 골라 같은 위임이 같은 레플리카로 가게 하고, 고른 레플리카가 전송 전 도달 불가
(`A2A_002`) 일 때만 다음 순위로 넘어간다 (#853). 호출자는 전송 전에 실패한 위임 (`A2A_001` · `A2A_002` · `ACC_002`) 을 `A2A_CALL_RETRY` (최대 3회, 1초 시작, 상한 30초, ×2, jitter) 로 다시 보낸다: 한 번의 시도가 레플리카를 순위대로 다 돌고, 전부 연결 전에 실패할 때만 기다렸다 다음 시도를 한다. 재시도는 위임 태스크의 마감 (호출 시작 + `min(태스크 timeout_s, 호출 timeout)`) 안에서만 하고, 재시도한 시도는 호출 timeout 과 보내는 `config.timeout_s` 를 남은 시간으로 줄이며 같은 `task_id` 를 쓴다. `A2A_003` · `A2A_004` · `A2A_005` 는 재시도하지 않는다. 중간에 끊겨 다시 부른 위임은 집 레플리카가 도달 불가이면
겹쳐 실행될 수 있다 (알려진 한계). 피호출자는 받은 태스크마다 INFO `a2a inbound task completed` 를 남긴다. Control API
라우팅 (direct 요청 · 그래프 노드 태스크) 은 준비된 모든 레플리카를 후보로 본다. peer 표시 이름 (`metadata.display_name`) 은 따로 `AAESTRO_A2A_PEER_NAMES` (JSON `{peer name: 표시 이름}`, 표시 이름이 있는 peer 가 없으면 넣지 않는다) 로 간다 (#1134).

`status` 는 다음 중 하나다:

| 상태 | 의미 |
|---|---|
| `starting` | 컨테이너가 올라오는 중 |
| `ready` | 모든 에이전트가 health 를 통과해 태스크를 받는다 |
| `degraded` | 배포는 `ready` 지만 지금 레플리카 하나 이상이 그렇지 않다 (아래 `state`) |
| `failed` | 어느 단계가 실패했고, **이 배포가 띄운 것은 전부 다시 내려갔다** |
| `stopped` | `DELETE` 로 해체됨 |
| `lost` | 재시작 후 컨테이너 중 하나 이상이 사라져 있었다 — 또는 컨테이너를 지우지 못했거나, 되감긴 기동을 엔진이 아직 정리 중이었거나, 재부착 때 배포한 사용자의 상한 행을 읽지 못했거나, 배포 기록 행 자체가 손상됐거나, 해체가 배포의 컨테이너 목록을 읽지 못했거나, 해체 · 되감긴 기동이 신원을 회수하지 못했거나 끝의 확인에서 이름 표를 읽지 못했다. 다시 해체하면 마무리된다 |

`degraded` 는 저장되지 않는다. 배포를 읽을 때 레플리카의 감시 상태로 계산하고, 레플리카가
회복하면 저절로 `ready` 로 돌아온다. 배포에 작용하는 쪽은 모두 여전히 `ready` 를 본다: run 을
받고, `DELETE` 는 컨테이너를 멈춘다. `lost` 배포는 `lost` 그대로다 —
`degraded` 로 보이지 않는다.

`agents` 의 항목마다 같은 방식으로 읽은 레플리카의 `state` 가 실린다:

| 상태 | 의미 |
|---|---|
| `ready` | 태스크를 받는다 — health 를 통과한 뒤로 연속 실패가 3회 미만이다 (한 번 실패했다고 빠지지 않는다) |
| `starting` | 떠 있지만 아직 healthy 가 아니다 — 교체 컨테이너가 올라오는 중이거나, control plane 재시작 뒤 다시 붙은 컨테이너가 첫 health 전이다 |
| `unhealthy` | health 에 실패했다. 감시가 재시작하는 중이다 |
| `draining` | 새 태스크를 받지 않고, 멈추기 전에 진행 중인 태스크를 기다린다 |
| `failed` | 재시작 상한에 닿아 감시가 포기했다. 배포를 해체하고 다시 배포한다 |
| `absent` | 이 자리에 쥔 레플리카가 없다 — 컨테이너를 교체하는 중이거나, 끝나지 못한 해체 · 정리로 멈췄다. 둘을 가르지 않는다. 돌아오지 않으면 배포를 해체한다 |
| `null` | 모른다 — 이 조립은 감시가 꺼져 있거나, 배포가 `ready` · `lost` 가 아니거나, 배포가 해체 중이다. 그때는 모든 레플리카가 `null` 이고 status 는 저장된 값이다 |

`null` 은 "모른다" 에만 쓴다. 그 밖의 값은 레플리카에 대한 사실이고, `ready` 가 아닌 값이 하나라도
있으면 `ready` 배포는 `degraded` 다. 감시가 꺼져 있으면 레플리카 상태를 갱신하는 쪽이 없으므로,
배포는 추측하지 않고 저장된 상태를 보여 준다.

실패해도 유령 컨테이너는 남지 않는다. 어떤 종류의 실패인지는 응답이 알려준다:

- `404` (`NF_001`) — 그런 그래프가 없다.
- `400` (`VAL_001`) — 그래프가 검증을 통과하지 못했다. 아무것도 기동하지 않았다. `model_providers`
  검사도 여기에 해당한다: 모르는 provider, `runtime.egress_proxy.providers` 에 없는 provider,
  manifest 의 provider 집합을 벗어나는 override — 사유는 `details.findings` 에 실린다.
- `400` (`VAL_002`) — 배포가 쓰는 provider 가 지금 이그레스 프록시에 upstream 이 없다 (`details.agent`,
  `details.provider`). `503` / `500` (`NET_001`, `NET_002`) — 프록시가 중계하는 provider 를 답하지 못했다.
  아무것도 기동하지 않았다. [이그레스 강제](#이그레스-강제) 참조.
- `400` (`VAL_002`) — 빌드 재료가 있는 에이전트가 빌드 태그(`aaestro/agent-<name>:<version>`)
  와 다른 `runtime.image` 를 선언했다. 두 곳이 다른 이미지를 가리키면 무엇이 도는지 알 수 없다.
- `400` (`VAL_002`) — `model_overrides` 가 그래프에 없는 노드를 가리키거나 override 본문이 잘못됐다
  (provider 만 적음, 모르는 키). 아무것도 기동하지 않았다.
- `409` (`RT_012`) — (재료 저장소는 있는데 이미지 빌더 (`orchestrator.build_store`) 가 없어 굽지 못하는 구성도 같습니다 — `build_status` 는 `null`.) 빌드 재료가 있는 에이전트에 그 버전의 `built` 이미지가 없다: 굽힌 적이
  없거나, 마지막 빌드가 실패했거나, 아직 굽는 중이거나, 기록의 태그가 배포가 띄울 태그와 다르다.
  `details` 에 `image` (기대 태그), `build_status`, `build_error` 가 실리고, 태그가 다르면
  `recorded_image` 도 실린다. 구운 뒤 다시 배포한다 — 배포는 대신 굽지 않는다. 이미지 빌더가 없어 `build_status` 가
  `null` 이면 구울 수 없다 — `orchestrator.build_store` 설정을 먼저 넣는다. 이미지 태그
  규칙이 바뀐 뒤에는 이전에 구운 커스텀 에이전트를 다시 구워야 한다. 아무것도 기동하지
  않았고 배포 기록도 남지 않는다. 재료가 없는 에이전트는 base 이미지로 돌며 게이트를 거치지
  않는다.
- 배포는 에이전트 이름을 쥐지 않는다. 같은 그래프 — 또는 에이전트를 공유하는 다른 그래프 — 를 첫 배포가
  살아 있는 동안 다시 배포할 수 있다: 배포마다 자기 id · 컨테이너 · MCP 사이드카 · 사이드카 네트워크 · A2A
  포트 · 토큰을 갖는다. 그룹 quota 는 배포마다 실제 자원으로 센다. `409` (`RT_010`) 는 다섯 경우만 남는다: 같은
  레플리카를 **한 배포 안에서** 두 번 띄운 것 (`details.replica`), 여러 배포가 에이전트를 띄우는데 배포를
  지목하지 않은 요청 (direct 요청, 옛 run 기록의 재개), 해체가 기동을 끊은 deploy 요청
  (`details.deployment_id`, 아래 `DELETE` 참조), 저장소를 함께 쓰는 다른 control plane 이 기동 중에 해체한
  deploy 요청 (`details.deployment_id`, 아래 `DELETE` 참조), 그리고 이름 표가 이미 다른 키에 적어 둔 컨테이너 이름 (해시 충돌이거나 넘겨받은 옛 이름). 배포 id 는 배포 저장소에 아직 없을 때만
  만들어진다. 충돌하면 배포가 retryable `STOR_003` 으로 실패하고 아무것도 기동하지 않았다 — 다시 보내면 새
  id 를 받는다.
- `503` (`RT_002`) — 기한 안에 healthy 가 되지 못했다. retryable 로 표시된다: 컨테이너는
  되감겼으므로 다시 시도해도 안전하다.

### `GET /v1/deployments`, `GET /v1/deployments/{id}`

목록은 `{"items": [...]}`, 단건 조회는 기록 자체다. 각 기록은 배포 생성 때 받은
`model_overrides` 를 담는다 (없으면 `{}`). 둘 다 **지금 실제로 서 있는**
컨테이너를 반영한다 — 감시가 죽은 컨테이너를 다시 세웠다면 기록은 새 id 와 포트를 보여준다.

### `DELETE /v1/deployments/{id}`

에이전트마다 drain 을 청해 진행 중 태스크를 기다린 뒤 컨테이너를 정지·제거한다.
`status: "stopped"` 인 기록을 돌려주며, 이력을 읽을 수 있도록 기록 자체는 남긴다. 이미
`stopped` 나 `failed` 인 배포는 그대로 돌려준다.
해체 중인 배포에 대한 두 번째 요청 (재시도 · 이중 클릭) 은 진행 중인 해체에 합류해 같은 기록을
받는다 — 에이전트는 한 번만 drain · 정지된다. 부른 쪽이 기다리기를 그만둬도 (클라이언트
타임아웃) 해체는 멈추지 않고 끝까지 간다.
기록을 마지막으로 쓴 뒤 감시가 컨테이너를 갈아 끼웠으면 해체는 먼저 기록을 새 id 와 포트로 맞춰 쓴다.
이 쓰기의 실패는 해체를 막지 않는다: 일시 저장소 오류 (`STOR_003`, retryable) 는 최대 3회 시도하고,
끝내 실패하면 WARN `deployment record not refreshed; teardown continues` 를 남기고 지금 컨테이너 기준으로
해체를 계속한다.
이 control plane 이 아직 기동 중인 배포를 해체하면 기동을 먼저 끊고 그 되감기를 기다린 뒤 평소대로
해체한다 — 기록은 `stopped` (지우지 못한 것이 있으면 `lost`) 로 끝난다. deploy 요청이 받는 답은 기동이
어디까지 갔는지에 따른다: 해체가 기동을 끊었으면 늦은 `ready` 대신 `409` (`RT_010`), 다른 실패로 이미
되감는 중이었으면 해체가 그 되감기를 끊지 않고 기다리므로 그 실패의 코드, `ready` 를 쓴 직후였으면 `ready`
(기록은 그래도 `stopped`) 다. 다른 프로세스가 구동 중이거나 죽은 프로세스가 남긴 `starting` 배포는 여기서
끊을 기동이 없어 전과 같이 해체된다. 저장소를 함께 쓰는 다른 control plane 의 기동은 `ready` (되감기는
`failed` · `lost`) 를 자기가 적은 기록 위에만 쓰므로 이 해체가 적은 `stopped` · `lost` 를 덮지 않는다 — 대신
자기가 세운 것을 되감고 그 deploy 요청은 `409` (`RT_010`) 를 받는다. 그 되감기가 세운 것을 지우지 못하면
이 해체가 적은 `stopped` 위에 `lost` 를 써 다음 해체가 남은 것을 지운다. 그때까지 (길어야 그 기동의 health 기한까지)
그 컨테이너는 떠 있을 수 있다.
실패한 기동의 되감기가 `failed` (또는 `lost`) 를 쓸 때 저장소가 일시 오류 (`STOR_003`, retryable) 로 실패하면
최대 3회 시도한다. 모두 실패해도 호출자가 받는 것은 쓰기 오류가 아니라 원래의 기동 실패이고, ERROR
`deployment record not settled after rollback` 이 남는다 — 되감기가 지운 컨테이너는 이미 없다 (지우지 못한 것이 남아 `lost` 쓰기까지
실패하면 그 컨테이너는 다음 해체가 라벨로 찾을 때까지 남는다). `ready` 로 남은 기록은 다음
재부착이 (컨테이너 없음) `lost` 로 닫고, `starting` 으로 남은 기록은 그 배포를 해체할 때까지 선언을 붙잡는다 (#1023).
control plane 을 멈출 때도 진행 중인 해체가 끝나기를 기다린 뒤 종료한다 — 종료는 처리 중인
요청을 상한 없이 끝까지 기다리고, 해체도 그 요청 안에서 돈다. 그 전에 프로세스가
강제로 죽으면 그 배포는 `stopped` 로 기록되지 않는다 — 재시작 뒤 다시 붙거나 `lost` 로 보이고,
다시 해체하면 남은 것을 지운다 (컨테이너는 에이전트 라벨로 찾는다). `aaestro.deployment` 라벨이
다른 배포를 가리키는 컨테이너는 건드리지 않고, 라벨이 없는 컨테이너 (라벨 도입 전에 뜬 것) 는
그 에이전트를 선언한 다른 살아 있는 배포가 없을 때만 지운다. 라벨을 읽지 못하거나, 라벨이 없는데
그것을 배포 저장소에서 확인하지 못한 컨테이너도 지우지 않는다 — 신원은 회수하고
배포가 `lost` 로 남고 다음 해체가 다시 본다. `lost` 배포의 해체는 기록이 손상됐든 아니든 기록의 에이전트 이름만 믿지 않는다:
control plane 이 그 배포로 아직 쥔 에이전트 (지우지 못한 컨테이너 · 정리 중인 기동 · 사이드카 몫),
`aaestro.deployment=<id>` 라벨을 단 컨테이너의 에이전트, 읽히는 `container_names` 행의 에이전트를 더해 정리한다. 이렇게 찾은
에이전트는 무엇이든 지우기 전에 기록에 적으므로 도중에 끊긴 해체 뒤에도 다음 해체가 그 이름을 안다. 정리를 시작하기 전에
이름을 읽거나 적지 못하면 그 배포의 신원만 회수한다 — 아무것도 지우지 않고, 배포는 `lost` 로 남고, 요청은 `STOR_003` 으로 실패한다.
정리 도중에 이름 표를 읽지 못하게 되면 컨테이너를 이미 지운 뒤에 같은 코드로 실패하고, 배포는 원래 상태가 무엇이었든 (`ready` · `starting` 포함) `lost` 로 남는다. 신원을 회수하지 못해도 같고 (`error` `agent identities not revoked` — 다른 사유가 함께 있으면 그 뒤에 `; ` 로 덧붙는다) 다음 해체가 다시 회수한다. 그 `lost` 쓰기까지 끝내 실패하면 (일시 저장소 오류는 최대 3회 시도) 기록은 이전 상태로 남는다 — 요청은 실패하고, 다시 해체하면 다시 시도한다. 마지막의 `stopped` 쓰기도 같다 (그때 컨테이너는 이미 없다). 끝에는 쥔 에이전트와
라벨을 다시 본다. 남은 것은 기록에 더하고 `error` (`agent containers not removed: <에이전트들>`) 에 이름이 실린다. 손상되지 않은 기록에서 끝에 컨테이너 목록 · 라벨을 읽지
못하거나 `aaestro.agent` 라벨이 없는 컨테이너가 있으면, 아는 것은 지우고 배포는 `lost` 로 남는다. 그 밖에 남은 것을 모르면
`error` 는 `deployment containers could not be listed` 다. 그 라벨이 없는 컨테이너는 직접 지운 뒤 다시 해체한다. MCP 사이드카와 사이드카 네트워크도 배포의 것이다: 해체 (와 되감긴
기동) 가 사이드카나 이 배포의 사이드카 네트워크를 지우지 못하거나, 사이드카 목록을 읽지 못하거나, 사이드카의
라벨을 읽지 못하면 (소유를 확인하지 못한 라벨 없는 옛 사이드카는 지우지 않는다) 배포는
`stopped` 가 아니라 `lost` 로 남고, 다시 해체하면 다시 본다. 남은 사이드카는 제거가 성공할 때까지 — 레플리카가
다 멈춘 뒤에도, 배포가 `lost` 인 동안에도 — host · group quota 에 센다: launcher 가 (배포, 에이전트) 별로 재부착 때 읽은
실제 한도와 선언 몫 중 큰 쪽을 예약한다. 이 예약은 메모리에 있어, control plane 이 재시작하면 재부착이 `lost` 나
`starting` 배포에 남은 사이드카 (에이전트 · 역할 라벨로 찾고 이 배포의 라벨을 단 것) 를 다시 세어 해체가 지울 때까지 예약한다. 처음부터
`lost` 였든 이번 재부착이 `lost` 로 닫았든 같고, 에이전트 이름이 없는 기록은 그래프에서 이름을 얻는다. 한도를 읽지 못한
사이드카는 선언 몫으로 세고 (경고 로그), 매니페스트를 읽지 못한 에이전트는 사이드카의 한도로 host 합계에만 든다 (경고
로그) — 둘 다 읽지 못하면 그 사이드카는 세지 않는다. 배포 라벨이 없는 것 (#476 이전) 은 로그 없이
건너뛴다. 에이전트의 사이드카가 하나라도 남아 있으면 선언한 사이드카 몫 전체 (실제 한도의 합이 더 크면 그쪽) 를 센다 — 이미
지워진 것의 몫도 든다. 모두 지워졌을 때만 0 이다. 사이드카 목록을 읽지 못하면 아무것도 되살리지 못한다 (경고 로그
`share not restored`). 사이드카 하나의 라벨을 읽지 못하면 그것만 건너뛰고 (경고 로그 `those sidecars not restored`) 나머지는
위와 같이 되살린다. 두 경우 모두 남은 에이전트 컨테이너가 — 실행 중이든 종료됐든 — 선언한 사이드카 몫을 쥐고, 되살린 예약과는
둘 중 큰 쪽으로 한 번만 센다. 그런 컨테이너가 없거나 매니페스트도 읽지 못하면 읽지 못한 사이드카는 세지 않는다. 배포 id 도입 전의 사이드카
(`aaestro-<agent>--mcp-<server>`, #476 이전 이름) 는 라벨이 이 배포를 가리키거나, 라벨이 없고 이 배포가 그 에이전트를 선언한
유일한 살아 있는 배포일 때만 그 네트워크와 함께 지운다. 그 옛 공용 네트워크의 삭제 실패는 남은 것으로 세지 않는다 —
다음 해체가 그 네트워크를 다시 지우러 오지 않는다.

### 선언한 볼륨

매니페스트 `spec.runtime.volumes` 의 볼륨은 선언한 이름으로 마운트되지 않는다. runtime 은
`aaestro-<agent>.<name>` 을 마운트하므로 두 에이전트가 모두 `work` 를 선언해도 볼륨은 둘이다
(`aaestro-a.work`, `aaestro-b.work`). `.` 은 에이전트 이름에 올 수 없어 에이전트 `a` 의 `b-work` 와
에이전트 `a-b` 의 `work` 가 겹치지 않는다. 한 에이전트의 레플리카는 그 볼륨을 함께 쓰고, 그 에이전트의 **모든 배포** 도 그렇다: 볼륨 이름은 배포가 아니라 에이전트로 정해지므로 살아 있는 두 배포가 동시에 쓸 수 있다. 합친 이름이
Docker 상한 255자를 넘는 선언은 검증에서 거절된다 (`VAL_002` — 메시지는 이름이 아니라 위치를 말한다).

`mount_path` 가 runtime 이 소유한 경로 (`/app` 과 그 아래 선언 · 모듈 마운트, `/artifacts` 스코프 마운트,
tmpfs `/tmp` · `/workspace`) 와 같거나 · 그 상위이거나 · 그 하위이면 배포가 `VAL_002` 로 거절한다
(`details` 는 필드와 runtime 경로의 종류를 말한다). tmpfs 의 하위는 허용한다 (`/tmp/.claude`).

### Secret 원천

에이전트의 `env_allowlist` 키는 설정 `runtime.secrets` 의 원천에서 local > group > global 순으로 해석된다.
`source: env` (기본, 레거시) 는 local secret 이 없고 group · global 키는 control plane 자신의 환경변수
(`AAESTRO_*` 제외) 에서 오며 기동 때 deprecated 경고를 남긴다. `source: files` 는 저장소 밖의 절대 경로 `dir`
이 필요하고 키마다 파일 하나를 읽는다: `<dir>/global/<KEY>`, `<dir>/groups/<group>/<KEY>`,
`<dir>/agents/<agent>/<KEY>` (끝 개행 하나 제거, 64 KiB 이하, UTF-8, NUL 금지). 디렉토리 · 하위 디렉토리 · 파일은
group/other 쓰기가 금지이고 소유자는 root 거나 control plane 사용자여야 한다. other 읽기 가능한 파일은 경고만 남긴다.
링크는 `dir` 안에 머무를 때만 따라간다. 값은 해석할 때마다 읽는다 (캐시 없음). group · global 키는 그룹 (또는
`groups/global.yaml`) 의 `secrets` 목록에 있을 때만 제공되고, 이그레스 프록시를 쓰는 배포에서는 프록시가 종단하는 키를 먼저 뺀다. 배포 검증과
기동이 같은 계획을 쓰므로 키가 어느 스코프에서 해석되는지와 없는 키는 둘이 일치한다. 검증은 키 이름과, 계획된 키의 파일
메타데이터 (정규 파일 · group/other 쓰기 금지 · 소유자) 만 보고 내용은 읽지 않으며 계획에 없는 파일은 보지 않는다 — 크기 상한 · NUL · UTF-8 은
기동 때 값을 읽을 때 확인하고 거기서 실패한다. 실패는 `CFG_002` 이고 키나 값이 아니라 `env_allowlist` 의
위치를 싣는다. 회전은 파일을 바꾸고 재배포하는 것이다 — 떠 있는 컨테이너의 env 는 바뀌지 않지만
control plane 재시작 뒤의 재시작은 원천을 다시 읽는다 (지워진 키는 그 배포를 `lost` 로 만든다).
[secrets runbook](runbooks/secrets.md) 을 참조하세요.

### Artifact 스코프 볼륨

선언한 볼륨과 별개로, runtime 은 에이전트가 닿을 수 있는 artifact 스코프 (01 Scoped Resources) 를
고정 디렉토리에 마운트하고 `AAESTRO_ARTIFACT_ROOT=/artifacts` 를 넣는다:

| 스코프 | 볼륨 | 마운트 | 모드 |
|---|---|---|---|
| local | `aaestro-<agent>.artifacts` | `/artifacts/local` | `rw` |
| group (멤버만) | `aaestro.group.<group>.artifacts` | `/artifacts/group` | `rw` — 그룹 멤버가 함께 쓴다 |
| global | `aaestro.global.artifacts` | `/artifacts/global` | `ro` — 컨테이너 밖에서 강제된다 |

마운트 지점은 스코프 이름이 아니라 **종류**다: base 이미지가 `/artifacts/local` · `/artifacts/group` ·
`/artifacts/global` 을 uid 1000 소유로 만들어 두고, 새 named volume 이 그 소유권을 물려받는다 — 없으면
새 볼륨은 root 소유라 에이전트가 쓰지 못한다. agentd 의 참조 형식 `artifact://<에이전트|그룹|global>/<key>`
은 그대로이고 파일은 한 디렉토리 아래에 놓인다 (`/artifacts/local/<agent>/<key>`). 이 변경을 받은 뒤에는
base 이미지를 다시 굽는다 (`make build`) — 옛 이미지에는 그 디렉토리가 없다. **재료 스토어로 구운 커스텀 에이전트 이미지도 다시 굽는다**
(`aaestro agent-build`): 옛 base 위에 구운 이미지는 빌드 기록 검사 (`RT_012`) 를 통과하지만 새 볼륨이 root
소유라 첫 `put` 이 `STOR_003` 로 실패한다. agentd 는 기동 때 쓰기 가능 스코프를 한 번 확인하고, 실패하면
WARN `artifact scope not writable` (`agent`, `scope`) 을 남기고 health 를 `degraded` 로 보고한다 (기동은
막지 않는다 — artifact 를 안 쓰는 에이전트까지 죽이지 않는다).

에이전트 이름은 자기 그룹 이름 및 `global` 과 달라야 한다 (`VAL_002` — 필드 위치만 말하고 값은 싣지 않는다):
참조 `artifact://<이름>/<key>` 는 스코프의 **이름**만 싣고 local → group → global 순으로 맞추므로, 이름이
같으면 group · global 산출물의 참조가 local 로 읽힌다. 참조 형식은 노드 간 전달 계약이라 바꾸지 않는다.

artifact key 는 512자 이하이고 `/` 로 나뉜 조각은 각 255자 이하, 참조는 779자 (스코프는 255자) 이하다 — 넘으면 저장소 API (put · get · delete · 참조 해석) 가 `VAL_002` 로 거절한다 (값은 싣지 않고 사유와 상한만 싣는다).

그 밖의 저장소 에러도 key · 참조를 싣지 않는다. 싣는 것은 많아야 스코프 이름 (`ART_001`, 다른 스코프를 가리킨 참조의 `NF_001`) 과 예외 종류 (`STOR_003`) 뿐이고, 없는 artifact 의 `NF_001` 은 details 가 비어 있다. 문자열이 아닌 key · 참조도 `VAL_002` 다.

group · global 은 "에이전트 간 볼륨 공유 금지" 의 예외다: 소속이 접근 경계이고 비멤버는 group 볼륨을
받지 않는다. 이름은 선언 볼륨 (`aaestro-<agent>.<name>`) 과 겹칠 수 없다: group · global 은 `aaestro.` 로
시작하고, 매니페스트는 `artifacts` 라는 볼륨을 선언할 수 없다 (`VAL_002` — local 볼륨 이름이다).
컨테이너가 `groups/*.yaml` 에서 읽을 수 없는 quota 는
`AAESTRO_ARTIFACT_QUOTAS=group=<바이트>` 로 넘긴다 — 그룹이 `spec.artifacts.quota` 를 선언했을 때만 싣는다
(선언이 없으면 키도 없다. local 은 선언 필드가 없고 global 은 읽기 전용이라 싣지 않는다).
**quota 는 agentd 안의 쓰기 검사이지 볼륨의 디스크 상한이 아니다** — 컨테이너 안 코드가 볼륨에 직접 쓰면
넘을 수 있다 (01 Access Control: 통제받는 컨테이너 안의 검사는 강제가 아니다). 검사는 컨테이너마다 돌고
볼륨은 배포를 넘어 이름으로 공유되므로, 에이전트를 N 번 배포하면 그룹 quota 의 N 배까지 쓸 수 있다. global 스코프를 미리
채우려면 볼륨 `aaestro.global.artifacts` 를 만들어 그 안의 `global/` 디렉토리 아래에 파일을 복사한다 —
선언 볼륨의 미리 채우기와 같은 방식이다 (위 참고).
artifact 볼륨 이름도 선언 볼륨처럼 Docker 의 255자 상한을 받는다: 에이전트 · 그룹 이름이 길어
`aaestro-<agent>.artifacts` · `aaestro.group.<group>.artifacts` 가 넘으면 배포 검증이 거절한다 (`VAL_002`). quota 잠금 (`.quota.lock`) 은 group 디렉토리의 `flock` 이고
볼륨을 함께 쓰는 컨테이너 사이에서도 유효하다. 기동 · 재시작 · 재부착이 같은 스펙 빌더를 지난다. 이 마운트가
생기기 전에 뜬 컨테이너는 재부착 대조 (`Mounts`) 에서 걸려 배포가 `lost` 가 된다 — 다시 배포한다.

- **미리 채우는 볼륨은 마운트되는 이름으로 채운다.** 없는 이름 있는 볼륨은 Docker 가 기동 때 빈 채로
  만들고, 빈 볼륨을 `read_only` 로 붙이면 에이전트 안에서 에러 없이 실패한다. 에이전트 `<agent>` 가
  선언한 볼륨 `<name>` 은 이렇게 채운다:

  ```bash
  docker volume create aaestro-<agent>.<name>
  docker run --rm --user 0 --entrypoint sh \
    -v aaestro-<agent>.<name>:/dst -v "/path/to/files:/src:ro" \
    aaestro/agent-base:0.1.0 -c 'cp -a /src/. /dst/ && chown -R 1000:1000 /dst'
  ```

  `chown` 이 필요하다 — 에이전트는 `1000:1000` 으로 돈다.
- **참조 에이전트 `claude-code` 는 볼륨이 아니라 구독 토큰을 쓴다** (#1099). 매니페스트가
  `spec.model.credential: subscription` 을 선언하므로, 이그레스 프록시가 넣는 운영자 키 대신 운영자 자신의
  Claude 구독으로 Anthropic 에 직접 닿는다. 자기 머신에서 `claude setup-token` 으로 토큰을 만들고, 출력된 값을
  에이전트의 local 비밀값 파일에 넣은 뒤 다시 배포한다:

  ```bash
  # $SECRETS 는 runtime.secrets.dir (사이트 디렉토리의 agents/ — 사이트 runbook 참고)
  install -d -m 700 "$SECRETS/agents/01mahhb0e23cht4wvny9h03mfe"
  ( umask 077; $EDITOR "$SECRETS/agents/01mahhb0e23cht4wvny9h03mfe/CLAUDE_CODE_OAUTH_TOKEN" )   # 토큰을 붙여 넣는다
  # 소유자: control plane 프로세스의 uid (사이트 스택은 1000) — 자기가 그 uid 면 건너뛴다
  sudo chown -R 1000:1000 "$SECRETS/agents/01mahhb0e23cht4wvny9h03mfe"
  ```

  파일은 `agents/01mahhb0e23cht4wvny9h03mfe/` 아래에만 둔다 — `global/` · `groups/` 아래에 두면 그 키를 allowlist 에
  넣은 모든 에이전트가 받게 된다.
  파일은 다른 비밀값 파일처럼 모드 `0600` 이고 소유자는 control plane 프로세스의 uid (또는 root) 다 — 사이트 스택은 1000. 토큰은 컨테이너에
  `CLAUDE_CODE_OAUTH_TOKEN` 으로 들어가고, runtime 은 그 에이전트의 env 에서 `ANTHROPIC_API_KEY` ·
  `ANTHROPIC_AUTH_TOKEN` · `ANTHROPIC_BASE_URL` 을 뺀다 (비밀값 · `runtime.agent_env` 에서 온 것도) —
  있으면 Claude Code 가 토큰 대신 그것을 쓰기 때문이다. 이그레스 프록시가 있는 배포에서 호출은 프록시의
  CONNECT 터널로 나가고 호스트 단위로 판정된다 (`runtime.egress`: `api.anthropic.com`, `platform.claude.com`). `model` 판정과 프록시
  키는 없다. 프록시가 없으면 호스트를 판정하는 곳이 없고 배포 검증이 경고한다 (`model_credential`). 토큰이 컨테이너 env 에 있으므로 회수하려면 다시 배포한다. Anthropic 약관: 자기 구독으로
  수정하지 않은 Claude Code 를 쓰고, 다른 사람의 요청을 자기 구독으로 대신 처리하지 않는다
  ([legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)).
- **접두사 없던 이름에서 올라올 때.** 이전 버전은 선언한 이름을 그대로 마운트했다. 기존 볼륨은 옮기지도
  지우지도 않는다 — 내용이 필요하면 위와 같이 새 이름으로 복사한다 (옛 볼륨을 `/src` 로 마운트).
  볼륨을 선언한 에이전트의 `ready` 배포는 업그레이드 뒤 첫 재부착에서 `lost` 가 된다 (`Mounts` 가
  붙은 "container hardening mismatch" — 컨테이너가 아직 옛 이름을 마운트하고 있다). 신원은 회수되고
  컨테이너는 남는다. `DELETE /v1/deployments/{id}` 로 해체하고 다시 배포하면 새 컨테이너가 접두사
  붙은 볼륨을 마운트한다.

### 전달 원문 (`/artifacts/delivered`)

`orchestrator.state_artifact_root` 가 설정돼 있으면 runtime 은 디렉토리 하나를 더 읽기 전용으로
마운트한다: `/artifacts/delivered`. 전달 예산 (노드의 `input_budget`, 연결의 `response_budget` —
[모듈 시스템](modules.md) 참조) 이 발췌로 갈아 끼운 값의 원문이 여기 있다. 디렉토리는
`<state_artifact_root>/orchestrator--delivered/<배포>/<에이전트>` — (배포, 에이전트) 마다 하나이고 레플리카가
함께 보며, 다른 에이전트 · 다른 배포의 디렉토리는 마운트되지 않는다. 쓰는 쪽은 control plane 뿐이다
(디렉토리 `0755`, 파일 `0644`. state 압축 원문은 그대로 `0700` / `0600` 이고 심볼릭 링크는 거절한다).
받는 에이전트는 프레임워크 도구 `artifact_read` (`ref` = 치환된 값의 `artifact://orchestrator--delivered/…`
참조, 선택 `offset`) 로 읽고, 다른 스코프는 `ART_001` 이다. 설정은 state 압축이 쓰는 디렉토리와 같다
(네임스페이스가 `orchestrator--state` 와 `orchestrator--delivered` 로 다르다). 설정이 없으면
`overflow: reference` 를 선언한 그래프는 배포 검증과 run 시작에서 `GRAPH_001` 로 거절되고, 로컬
`aaestro run` 은 그런 노드를 실행하지 못한다 (원문을 둘 배포가 없다). 전달 원문은 `aaestro state-artifacts-prune` 이 `orchestrator.state_artifact_retention_days` (기본 30) 가 지난 것부터 지운다 — state 압축 원문과 같다: 끝나지 않은 run 의 원문은 남고, run 기록이 없는 (예: `direct-` run) 원문은 기간이 지나면 지워지며, (배포, 에이전트) 디렉토리는 ro 마운트 소스라 남는다. 지워진 원문의 `artifact_read` 는 `NF_001` 로 실패한다. orchestrator 가 run 을 재개하는 중에는 돌리지 않는다.
설정이 생기기 전에 띄운 컨테이너에는 이 마운트가 없다 — 다시 배포한다.

## Run

Run 은 배포된 그래프를 구동한다. 배포가 에이전트의 위치를 알고 있으므로, run 제출에는
주소가 아니라 `deployment_id` 를 준다.

### `POST /v1/runs`

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"deployment_id": "01jfz6k8q3m9v2x7c4t5r8n0wd", "input": {"query": "..."}}' \
  http://127.0.0.1:8700/v1/runs
```

즉시 `202` — run 은 수 분이 걸릴 수 있고, 그동안 HTTP 요청을 붙잡고 있어 봐야 누구에게도
도움이 되지 않는다:

```json
{"run_id": "01jfz6m2h5x8a4b9pe3dq7ysvr", "graph": "research-pipeline", "mode": "mission",
 "status": "running", "iteration": 0, "failure_streak": 0,
 "drain_requested": false, "updated_at": "..."}
```

`mode` 는 호출자가 아니라 그래프가 정한다. 선택 필드: 아이디를 지정하는 `run_id`, 그래프의
모드를 단언하는 `mode` (불일치는 `400`). `direct-` 로 시작하는 `run_id` 는 `400` (`VAL_002`) 이다 —
runtime 이 [direct 태스크](#direct-요청) 에 발급하는 접두사이고, `aaestro run --run-id` 도 거절한다.
식별자가 아닌 `run_id` (빈 문자열 — `--run-id ""` 포함 · 128자 초과 · 제어문자 포함 · 앞뒤 공백) 도 `400` (`VAL_002`) 이고,
`aaestro run --run-id` 는 usage error 로 거절한다. 받은 값은 응답에 싣지 않는다.
이 검사 전에 저장된 run 기록은 그대로 둔다.

`degraded` 배포도 run 을 받는다 — 바탕은 `ready` 이고, 요청은 준비된 레플리카로 간다. 준비된
레플리카가 없는 에이전트의 노드는 `GRAPH_002` (`no running container for agent`) 로 실패한다 — run 의 배포 안에서 센다.

run 은 제출한 배포에 묶인다: 기록에 `deployment_id` 가 남고, run 의 모든 노드 태스크는 그 배포의 레플리카로만
가며 같은 에이전트를 띄운 다른 배포로는 가지 않는다. 배포가 기록되지 않은 run 의 노드는 어디로도 보내지 않고
`GRAPH_002` 로 실패하고, 배포가 해체된 run 의 노드도 그렇다.

거절: 배포가 없거나 `ready` 가 아니면 `404` (`NF_001`). 디스크의 그래프가 배포된 것과 다른
버전으로 편집됐으면 `400` (`VAL_002`) — 먼저 재배포한다. 그러지 않으면 다른 선언으로 만든
컨테이너를 구동하게 된다.

이미 run 기록이 있는 `run_id` 는 — 끝났든 아니든, mission 이든 service 든, 이 프로세스의 것이든 앞선
프로세스가 남긴 것이든 — `409` (`GRAPH_006`) 다: 옛 checkpoint thread 를 다시 쓰게 된다. 새 id 를 쓰거나
run 을 재개한다 (`POST /v1/runs/{run_id}/resume`). 확인과 기록은 run 저장소의 원자적 생성 한 연산이라, 두
제출자 (control plane 둘, 또는 control plane 과 `aaestro run --run-id`) 가 같은 id 로 경합하면 하나만 이기고
나머지는 `409` 다.

### `GET /v1/runs`, `GET /v1/runs/{run_id}`

목록은 `?mode=mission|service` 를 받는다. 각 run 은 `deployment_id` 를 싣는다 — run 이 도는 배포이고, 배포를
기록하기 전에 저장된 기록은 `null` 이다. 승인 게이트의 결정을 기다리는 run (`waiting_human`) 은 `pending` 을
싣는다 — 게이트 id · 노드 · 요청 시각이고 값은 없다. 대기 중이 아니면 `null` 이다. 단건 조회는 끝난 (`completed` · `failed` · `stopped`)
**mission** run 에 두 필드를 더 싣는다 — `state` (최종 그래프 state) 와 `error`. 이 프로세스가 구동한 run 은 메모리 (최근 256건)
에서 답한다. 그 밖에는 — control plane 재시작 뒤, 저장소를 함께 쓰는 다른 프로세스가 구동한 run — run 기록과 영속
checkpointer 로 답한다 (#1079). `state` 는 `completed` 면 마지막 checkpoint 의 최종 state (예약 채널 제외), `failed` ·
`stopped` 면 `{}`, checkpointer 가 `memory` 면 `null` 이다. 기록에서 답할 때 run 이 시작한 그래프 버전과 카탈로그의 현재 버전이
다르면 `state` 는 `null` 이다 (재개와 같은 대조, #975) — 버전을 올리지 않고 고친 그래프는 잡지 못한다. `error` 는 `failed` 일 때만 있다: 메모리에서는 전체 payload,
기록에서는 `message` · `details` 없이 `{code, category, retryable}` 이고, 실패 코드를 기록하기 전의 기록은 `null` 이다.
진행 중 · `waiting_human` run 과 service run 에는 두 키가 없다.

### `POST /v1/runs/{run_id}/drain`

현재 iteration 을 마친 뒤 정지하도록 요청하고 `drain_requested: true` 와 함께 즉시
돌아온다. run 은 스스로 `stopped` 에 도달하므로 `GET` 으로 확인한다. service run 을
멈추는 방법은 drain 이다 — 강제 종료는 없다. 승인 게이트에서 기다리는 run 은 구동하는 프로세스가 없다 —
drain 하면 게이트를 `drained` 로 닫고 run 은 바로 `stopped` 가 된다.

### `POST /v1/runs/{run_id}/resume`

멈춘 자리에서 이어간다. 재개는 run 기록의 배포에서 이어지고, `halted` service run 의 `:resumed` 기록도 그것을
물려받는다. 그 배포가 해체됐어도 재개는 받아들여지고 노드가 실패한다 (`GRAPH_002`). 배포가 기록되지 않은
기록 (그것을 기록하기 전에 저장된 것) 은 그 그래프의 `ready` 배포가 하나일 때만 거기서 이어진다: 여럿이면
`409` (`RT_010`, `details.deployments`), 없으면 `409` (`GRAPH_006`).

run 은 시작한 그래프의 `metadata.version` 을 기록한다 (fork 는 fork 하는 시점의 그래프 버전). 카탈로그의
그래프 버전이 그와 다르면 재개는 임대를 가져가거나 기록을 건드리기 전에 `409` (`GRAPH_006`,
`details.recorded` · `details.current`) 다 — checkpoint 를 다른 토폴로지로 잇게 된다. 새 버전에는 새 run 을
제출한다. 버전을 기록하기 전의 기록은 대조하지 않는다. 버전을 올리지 않고 고친 그래프는 잡지 못한다.

그 의미는 모드마다 다르다:

- **service run** 은 마지막 iteration 부터, 두 상태에서만 이어간다. `halted` — service 그래프가
  연속 실패 임계를 넘어 도달하는 상태 (`GRAPH_005`) — 는 새 run id (`<run_id>:resumed`) 로 잇는다.
  같은 halted run 을 다시 재개하면 그 `:resumed` 기록이 이미 있어 `409` 다 — 그때는 `:resumed` 쪽을
  재개한다.
  구동하던 프로세스가 죽어 `running` 으로 남은 run 은 소유자의 임대가 만료된 뒤 **같은 run id** 로
  잇는다: service run 을 구동하는 프로세스는 기록에 자신을 소유자로 남기고 임대 (30초, 10초마다
  갱신) 를 계속 미루므로, 임대가 지난 `running` run 은 아무도 구동하지 않는 run 이다. 재개는 조건부
  갱신 한 번으로 run 을 가져온다 — 두 재개가 겨루면 하나만 이긴다. 죽은 소유자가 돌던 회차는 실패한
  회차로 세고, 연속 실패 횟수는 기록의 값을 잇는다 (halted 뒤의 재개는 0 부터 센다). 그 외의 상태는 `409` (`GRAPH_006`): 임대가 살아
  있는 run (어느 프로세스든), drain 중인 run, 의도적으로 drain 한 run — 이것은 재개가 아니라 새로
  제출하는 것이 맞다. 가져온 뒤 재개가 실패하면 임대를 놓는다 — 다음 시도가 30초를 기다리지 않는다.
  임대가 생기기 전에 기록된 run 은 임대가 없어 만료로 본다 — **업그레이드 중에는 옛 프로세스를 모두
  멈춘 뒤 resume 한다**. 아니면 옛 프로세스가 아직 구동하는 run 을 그 밑에서 가져간다. 이미 기록이
  있는 run id 로 service run 을 시작하면 — 다른 프로세스가 소유했든 (mission · service run), 소유자가 없든 (임대
  이전의 run) — 곧바로 멈추거나 기록을 넘겨받는 run 이 아니라 `409` (`GRAPH_006`) 다. run 을 넘겨받는 것은
  재개뿐이다.
  한 회차가 두 번 돌지 않는다는 보장은 **fencing 이 아니라 시간 여유** 다 — checkpoint 쓰기에는
  소유자 확인이 없다. 갱신하지 못하는 소유자는 자기가 쓴 만료 시각보다 갱신 주기 (10초) **먼저**
  진행 중 회차를 취소하고 스스로 멈추고, 다른 쪽은 그 만료 시각이 **지나야** 가져간다. 임대를
  빼앗긴 소유자도 같이 멈추고, 저장소는 어느 경우든 그 기록 갱신을 받지 않는다. 이것은 run 저장소를
  공유하는 호스트들의 시계 차이 + run 저장소 호출 한 번의 지연 (동기 호출이라 소유자의 이벤트 루프를
  막는다 — 잠긴 SQLite 파일은 최대 5초 기다린다) + 그 밖의 루프 정지가 그 10초보다 작은 동안
  성립한다 — 그 밖에서는 한 회차가 두 번 돌 수 있다. 이렇게 스스로 멈춘 run 은 누군가 재개하기 전까지
  `running` 으로 보인다 (API · UI · run space 접근 · 메트릭).
- **mission run** 은 마지막 checkpoint 부터 이어가며 service run 과 **같은 임대** 를 쓴다: mission 을 제출하거나
  재개한 프로세스가 소유자로 기록되고, 구동하는 동안 임대를 미루며, run 이 끝나면 놓는다. 재개는 run 이
  끝났거나, `running` · `draining` 이어도 소유자의 임대가 만료됐으면 (소유자가 죽었다) 가져온다 — 조건부
  갱신 한 번이라 같은 run 을 두 재개 (control plane 둘, 또는 control plane 과 CLI) 가 동시에 시도해도 하나만
  이기고 이긴 쪽만 구동한다. run id 는 그대로다. 임대가 살아 있는 run 은 (이 프로세스의 것이라도) `409`
  (`GRAPH_006`) 다. mission 에 임대가 생기기 전에 기록된 run 은 소유자가 없어 만료로 보므로, 업그레이드로
  고아가 된 run 을 재개할 수 있다 — 옛 프로세스를 먼저 모두 멈춘다. 무엇을 이어갈지는 checkpointer 가
  정하므로 이미 완주한 run 을 재개하면 그 checkpoint 부터 다시 구동된다. 임대를 잃은 소유자는 run 을
  멈추고 기록을 다음 소유자를 위해 `running` 으로 남긴다 — service run 과 같은 시간 여유의 전제가
  붙는다. 접근할 수 있는 checkpoint 가 없으면 이어갈 지점 자체가 없다 (`STOR_002`). 프로세스 재시작 뒤
  복구에는 영속 checkpointer 가 필요하다.
- **재개한 노드는 죽은 소유자가 남긴 태스크에 합류한다.** 노드 태스크의 `task_id` 는 무작위가 아니다:
  run id, run 의 *nonce* (run 기록을 처음 만들 때 정한 무작위 값 — 저장소가 초기화됐거나 없는 채로 같은 run id 를
  다시 쓰는 run 이 앞선 run 의 결과에 합류하지 않게), run 의 *epoch*, 그 노드가 받는 입력 (service run 은 입력이 나온 회차와 그 입력을 다시 돈 횟수),
  노드의 통과 수로 유도한다. 소유자의 임대가 만료된 run 을 가져간 재개는 죽은 소유자가 보낸 것과 같은 id 를
  같은 레플리카로 보내므로 (노드 태스크의 레플리카는 round-robin 이 아니라 task id 해시로 고른다) 에이전트는
  한 번만 실행한다 — 같은 id 의 두 번째 호출자는 진행 중인 실행을 기다리거나, 끝난 실행이 성공 · 영구 실패였으면 그 결과를 받는다
  (재시도할 수 있는 실패는 기억하지 않아 다시 실행된다) (#743).
  합류해 기다리는 동안에는 태스크 칸 (`max_concurrent_tasks`) 을 빌려주고 결과를 받으면 놓는다 — 앞선 실행이
  취소돼 다시 실행할 때만 칸을 되잡는다. 합류 호출도 합류를 알아채기 전에는 칸 대기열에 한 번 선다 (#754).
  epoch 는 **끝난** mission 을 재개할 때만 올라 그 재개는 실패한 노드를 캐시된 실패로 돌려받지 않고 다시
  실행한다. 실패한 회차 뒤의 service 재시도도 새 id 다. 임대를 잃어도 원격 cancel 은 보내지 않는다. 덮지
  못하는 것: 두 전송 사이에 준비된 레플리카 집합이 바뀐 경우, 그 사이 에이전트가 재시작한 경우 (결과 캐시는
  메모리다), 그리고 합류는 입력을 비교하지 않는다.

`501` 은 이 control plane 에 배포 표면이 없다는 뜻이다 — run 을 읽기만 하고 구동하지 않는데
`200` 을 주면 운영자가 재개됐다고 믿는다.

### `GET /v1/runs/{run_id}/checkpoints`

run 을 fork 할 수 있는 checkpoint 를 최신순으로 나열한다 (#365). **노드 경계** checkpoint 만 나온다 —
아직 실행할 그래프 노드가 있는 것이다. 끝난 checkpoint 와 입력을 적용하기 전 지점은 fork 지점이 아니다.
service run 은 **최근 10개 iteration** 의 checkpoint 를 나열하고, 선택 쿼리 `?iteration=N` (0 이상의 정수,
service run 전용) 을 주면 그 iteration 만 나열한다. service run 을 fork 한 run 의 목록에는 fork 한 iteration 의
복사된 입력 지점도 보인다.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/checkpoints
```

`200`, 배열이다. 항목:

| 필드 | |
|---|---|
| `checkpoint` | checkpoint id — `fork` 가 받는 값. |
| `next` | 이 지점에서 다음에 실행할 노드. |
| `created_at` | checkpoint 가 기록된 시각. |
| `iteration` | checkpoint 가 속한 service iteration, mission run 은 `null`. |
| `state` | state 키 → 그 값의 JSON 길이 (글자 수). 값 자체는 돌려주지 않고, 예약 채널 (`_` 로 시작하는 이름) 은 뺀다. |

거절: 모르는 run 은 `404` (`NF_001`), mission run 에 `iteration` 을 주거나 음수 · 정수가 아니면 `400` (`VAL_002`),
목록을 읽다가 checkpointer 가 실패하면 `500` (`STOR_002`), control plane 의 checkpointer 가 durable 이 아니면
(`orchestrator.checkpointer: memory`) `501` (`GRAPH_001`, [에러](#에러)) — 나열하거나 fork 할 것이
남지 않는다.

### `POST /v1/runs/{run_id}/fork`

이 run 의 checkpoint 에서 state 에 patch 를 얹어 **새 run** 을 시작한다. 재개가 같은 run 을 잇는 것과 달리
fork 는 원본을 건드리지 않는다 — 원본의 기록 · checkpoint 는 바뀌지 않고, 아직 실행 중인 run 도 fork 할 수 있다.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"checkpoint": "1ef4…", "state_patch": {"plan": "use the 2024 figures"}}' \
  http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/fork
```

| 필드 | |
|---|---|
| `checkpoint` | 위 목록의 checkpoint id. 필수. |
| `state_patch` | checkpoint 의 state 에 **얕게** 병합되는 객체 — 각 키가 그 채널의 값을 통째로 바꾼다. 저장되는 값은 state schema 가 변환한 값이다 (불리언 필드에 `"no"` 를 주면 `false` 가 저장된다). 기본 `{}`. |
| `run_id` | 새 run 의 id. 생략하면 ULID. run 제출과 같은 규칙이다: 올바른 식별자, `direct-` 접두사 금지 (`VAL_002`), 이미 기록이 있는 run id 는 `409` (`GRAPH_006`). |
| `iteration` | service run 전용: checkpoint 를 찾을 iteration (정수 ≥ 0). mission run 에 주면 `400` (`VAL_002`). 선택. |
| `inherit_run_memory` | `true` 면 fork run 이 원본 run 의 run scope space 를 `run:<원본 run id>:<별칭>` 으로 **읽기 전용** 으로 읽는다 (아래). 기본 `false`: 상속 없음. |

본문의 모르는 키는 `400` (`VAL_002`) 이다. 답은 `202` 와 **새** run 의 run view 에 `forked_from` 을 더한 것이다:

```json
{"run_id": "01jfz7c0n4t6w1ke8gjr5mhzxa", "status": "running", "…": "…",
 "forked_from": {"run_id": "01jfz6m2h5x8a4b9pe3dq7ysvr", "checkpoint": "1ef4…"},
 "inherited_memory": ["run:01jfz6m2h5x8a4b9pe3dq7ysvr:scratch"]}
```

`inherited_memory` 는 이어받은 space 의 [참조](#메모리-space-참조) 목록이고, 상속하지 않았으면 `[]` 다. fork 답에만
실린다.

`inherit_run_memory: true` 면 fork run 의 노드는 원본 run 의 run space 를 `run:<원본 run id>:<별칭>` 으로, 읽기
전용으로 본다. 권한의 근거는 run 저장소가 fork 기록과 한 트랜잭션에서 쓰는 행이고 바뀌지 않는다 — 판정은 그 run 의
행만 읽고 `forked_from` 계보를 따라가지 않는다. 다단 fork 는 평탄화한다: fork 의 fork 는 원본이 이어받은
space 도 싣는다 (A → B → C: C 는 B 의 space 를 `run:<B>:<b 별칭>`, A 의 space 를 `run:<A>:<a 별칭>` 으로 본다).
fork run 자신의 space 는 `run::<별칭>` 그대로라 별칭이 같아도 겹치지 않는다. space id 가 형식 규칙을 넘으면 기록을
만들기 전에 `400` (`VAL_002`, `details.field: inherit_run_memory`, `reason: alias_invalid`) 다.

**#1324 이전에 만든 fork 는 이어받은 space 를 잃는다.** 행은 새 표 (`inherited_run_spaces`) 에 두고 옛 표
(`inherited_spaces`) 의 행은 옮기지 않으므로, 그런 fork 와 그 fork 를 다시 fork 한 run 은 원본 run 의 space 를 더
보지 못한다. 기억 자체는 그대로다. 다시 읽으려면 원본 run 을 `inherit_run_memory: true` 로 새로 fork 한다.

`GET /v1/runs/{run_id}` 도 fork 된 run 에는 같은 `forked_from` 을, 그 밖의 run 에는 `null` 을 싣는다.

service run 의 checkpoint 는 목록이 보여 주는 것과 같은 iteration 에서 찾는다 — 최근 10개, 또는 `iteration` 을
주면 그것만. 그래서 더 오래된 iteration 의 checkpoint 는 `iteration` 이 필요하고, 없으면 `404` (`NF_001`) 다.

- checkpoint 는 새 run 자신의 thread 로 복사되고 그 위에 patch 가 얹혀, run 이 **그 지점부터** 이어진다 —
  그 앞의 노드는 다시 호출되지 않는다. patch 를 checkpoint 의 state 에 병합한 결과를 state schema 로 검증한다.
- **patch 는 다음에 실행할 노드를 바꾸지 않는다.** checkpoint 의 다음 노드는 그대로이고, 그 앞 노드의 edge
  조건을 patch 된 state 로 다시 평가하지 않는다. 경로를 바꾸려면 더 앞선 checkpoint 에서 fork 한다.
- **mission** run 은 거기서 `END` 까지 간다. **service** run 은 그 iteration 의 나머지를 마친 뒤 다음
  iteration 들로 이어 가는 새 service run 이 된다. 그 iteration 이 실패하면 원본 iteration 의 입력에 patch 를
  얹은 값으로 재시도하며, fork 한 run 의 `resume` 도 같은 입력을 쓴다. service 슬롯은 새 service run 과 같이 센다.
- 새 run 은 원본 기록의 모델 override · 배포를 이어받는다. fork 를 접수한 control plane 프로세스가 새 run 의
  소유자로서 새로 제출한 run 과 같이 임대를 쥐고 구동한다.

거절:

| 상태 | 코드 | 언제 |
|---|---|---|
| `400` | `VAL_002` | 본문 형식이 틀렸거나 모르는 키가 있다. `inherit_run_memory` 를 지킬 수 없다 (`details.reason`: `alias_invalid` — 이어받을 space id 가 형식 규칙을 넘는다). `checkpoint` 가 올바른 식별자가 아니다 (값은 싣지 않는다). `state_patch` 가 객체가 아니다. patch 키가 `_` 로 시작 (예약 채널) 하거나 state schema 밖이다. patch 한 state 가 schema 를 어긴다. service run 을 fork 할 때 그 iteration 의 입력에 patch 를 얹은 값이 현재 state schema 를 어긴다. `iteration` 을 mission run 에 줬거나 0 이상의 정수가 아니다. checkpoint 에 실행할 노드가 남지 않았다 (끝난 checkpoint). patch 값은 응답에 싣지 않고, 기록은 남지 않는다. |
| `404` | `NF_001` | 모르는 run 이거나, 찾는 iteration 안에서 checkpoint 가 **이 run 의 것이** 아니다 (다른 run 의 id 포함). |
| `409` | `GRAPH_006` | 새 `run_id` 에 이미 기록이 있다. |
| `500` | `STOR_001` / `STOR_002` | checkpoint 복사가 실패했다. 복사는 응답 **전에** 일어나므로 `202` 가 아니라 이 응답이 나가고, 새 run 의 기록은 `failed` 로 남는다. |
| `501` | 봉투, `GRAPH_001` ([에러](#에러)) | checkpointer 가 durable 이 아니다 (`orchestrator.checkpointer: memory`). |

#### fork 가 되돌리지 않는 것

fork 는 **graph state** 만 되돌리고 그 밖에는 아무것도 되돌리지 않는다. fork 지점 앞의 노드가 이미 한 일은
그대로 남는다:

- 그 노드가 append 한 **메모리 항목** — local · group · global space 와 원본 run 의 run space — 은 남는다.
  메모리는 append-only 다.
- **외부 효과** — 보낸 메시지, 부수효과가 있는 도구, 쓴 artifact — 도 남는다.
- **fork run 은 자기만의 빈 run space 로 시작한다.** run scope 메모리는 run id 로 구분되므로
  `inherit_run_memory` 가 없으면 fork 는 원본 run 이 자기 run space 에 넣은 것을 보지 못한다. 있으면 그 space 를
  `run:<원본 run id>:<별칭>` 으로 읽기 전용으로 읽는다 — 원본 space 를 보는 창이지 **분기 시점의 사본이 아니다**: 원본이
  분기 뒤에 쓴 (지금 쓰고 있는) 기억도 보이므로, 다시 도는 노드는 자기가 처음에 남긴 기억을 회상할 수 있다.
  쓰기와 항목의 `source.run_id` 는 fork run 자신의 것이고, 이어받은 space 에 쓰면 `MEM_001` 이다.
- **fork 지점 뒤의 노드는 fork run 에서 다시 실행된다.** 그래서 그 외부 효과는 원본 run 의 것 위에 **두 번**
  일어난다. 노드 태스크 id 는 run 마다 달라 에이전트의 멱등 캐시가 둘을 합치지 않는다.
- 원본 run 은 그대로 남는다 — fork 는 원본을 멈추거나 지우지 않는다.

patch 하는 것은 state 이지 세상이 아니다: fork 지점 앞의 노드가 보내지 말아야 할 것을 보냈더라도 fork 가
그것을 거두지는 않는다.

### `GET /v1/runs/{run_id}/gate`

run 이 기다리는 승인 게이트와 결정할 state 의 미리보기를 보여 준다. 노드가 `approval: before`
([modules.md](modules.md#노드-승인)) 를 선언하면 그 노드는 실행되기 전에 멈추고 run 은 `waiting_human` 이 된다.
`approval: after` 를 선언한 노드는 실행된 뒤 멈추고 그 출력을 결정까지 보류한다.

```bash
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/gate
```

응답은 `run_id`, `gate_id`, `node_id`, `kind`, `iteration`, `requested_at`, `deadline` (노드가
`approval_timeout_s` 를 선언했을 때만 값이 있다 — 지나면 control plane 이 게이트를 `timeout` 으로 닫는다, 아래), `state` 를 싣는다.
`state` 는 state 필드마다 `{preview, truncated, tokens}` 이고 `preview` 는 필드 JSON 의 앞 2000 자다. 예약 채널
(이름이 `_` 로 시작) 은 뺀다. `after` 게이트의 미리보기에는 보류된 출력이 들어 있다 — `approve` 가 병합할 state 다.
값은 이 응답에만 실리고 로그에 남지 않는다. checkpointer 가 영속이 아니면
미리보기는 비어 있다. 없는 run 이거나 대기 중이 아니면 `404` (`NF_001`) 다. 다른 run 라우트처럼
`orchestrator.deployment_store` 가 없으면 이 라우트도 없다.

### `POST /v1/runs/{run_id}/decisions`

run 이 기다리는 게이트에 사람의 결정을 기록하고 즉시 돌아온다.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"gate_id": "…", "verdict": "edit", "by": "alice", "state_patch": {"plan": "use 2024"}}' \
  http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/decisions
```

| 필드 | |
|---|---|
| `gate_id` | 결정할 게이트 — `GET …/gate` 에서 얻는다. 필수이고 올바른 식별자여야 한다. 게이트 id 는 대기마다 새것이다. |
| `verdict` | `approve`, `reject`, `edit`. |
| `by` | 감사용으로 누가 결정하는지. 필수이고, [steer](#post-v1runsrun_idsteer) 의 `by` 와 같은 규칙 · 같은 한계 (호출자의 주장) 다. |
| `reason` | 선택, 1000 자 이하, 제어 문자 없음. |
| `state_patch` | 선택 객체, `edit` 용. 결정을 기록하기 **전에** [fork](#post-v1runsrun_idfork) 의 patch 와 같은 검증을 지난다. |

`202`: `{"run_id", "gate_id", "verdict", "decided_at", "status"}`. `status` 는 `approve` · `edit` 면 `running` (같은
thread 가 게이트 노드부터 이어진다 — 앞 노드는 다시 돌지 않고 노드 task id 도 그대로다), `reject` 면 `stopped` 다.
게이트마다 결정은 하나만 이긴다. 감사 로그 `approval decision recorded` 에는 필드 이름만 싣고 patch · 사유는 싣지 않는다.

| 상태 | 코드 | 언제 |
|---|---|---|
| `404` | `NF_001` | 없는 run. |
| `409` | `GRAPH_006` | run 이 대기 중이 아니거나, 기다리는 것과 다른 게이트이거나, 이미 결정된 게이트이거나, 동시에 낸 다른 결정에 졌다. |
| `409` | `GRAPH_001` | run 을 이을 슬롯이 없다. 결정은 기록되지 **않는다** — 다시 시도한다. |
| `400` | `VAL_002` | 본문이 틀렸거나 모르는 키가 있다, `by` · `gate_id` 가 규칙을 어긴다, `reason` 이 길다, `state_patch` 가 fork 검증을 통과하지 못한다. |

대기 중인 run 은 임대도 슬롯도 쥐지 않는다. [재개](#post-v1runsrun_idresume) 는 대기 중인 run 을 가져가지 않는다
(`409`, `GRAPH_006`) — 결정만 이어 준다. `aaestro_approval_decisions_total{graph, verdict}` 가 결정 수를 센다
(`approve` · `reject` · `edit`, drain 된 대기는 `drained`, 만료된 대기는 `timeout`).

`deadline` 이 지난 게이트는 control plane 이 닫는다: 15초마다 훑어 `timeout` 결정 (`decided_by: system:timeout`) 을
기록하고 run 은 `stopped` 가 된다 — mission · service 모두. 닫기는 사람의 결정과 같은 조건부 갱신이라 사람이 같은 때
결정하거나 control plane 여럿이 run 저장소를 함께 써도 결정은 하나만 기록되고, 진 사람은 `409` `GRAPH_006` 을 받는다.
게이트는 마감보다 훑기 주기 (15초) 만큼, 훑기가 실패하면 그 이상 늦게 닫힐 수 있다. `approval_timeout_s` 가 없는 게이트는 만료되지 않는다.

`on_reject: skip_iteration` 으로 선언한 service 게이트는 `reject` · 만료에도 run 을 멈추지 않는다: 결정은 같은 방식으로
기록되고 (이력에 `skipped` 표시), run 은 `running` 으로 남아 건너뛴 iteration 의 시작 입력에서 다음 iteration 으로 가며
`aaestro_service_iterations_total{status="skipped"}` 로 한 번 센다. 이런 게이트의 반려는 run 슬롯을 먼저 잡고, 빈 슬롯이
없으면 아무것도 기록하지 않고 `GRAPH_001` 이다. 슬롯이 없는 만료는 게이트를 열어 두고 다음 훑기에 다시 한다
([modules](modules.md#노드-승인)).

### `POST /v1/runs/{run_id}/feedback`, `GET /v1/runs/{run_id}/feedback`, `GET /v1/feedback`

mission run 의 피드백: 그래프가 `spec.feedback` 에 선언한 신호 ([modules](modules.md#피드백-수집)) 와 사람의 평가를
checkpoint 밖, run 저장소와 같은 sqlite 파일 (`orchestrator.run_store`, 별도 표) 에 둔다. 기록은 `feedback` 을 선언한 그래프의
run 을 제출하거나 fork 할 때 만든다 (재개는 만들지 않는다) — 그래서 진행 중인 run 도 평가할 수 있다. 기록은 그때 그래프가
선언한 신호 이름을 함께 남긴다: 나중에 그래프를 바꾸거나 지워도 이 run 이 어떤 신호를 보이고 평가를 받는지는 그대로다. 다만 종료 신호를 읽으려면 run 을
시작한 버전의 그래프가 있어야 한다 — run 이 끝날 때 버전이 바뀌었거나 그래프가 없으면 저장하지 않는다 (쓰기 실패와 같은 WARN). run 이 `completed` ·
`failed` · `stopped` 로 끝나면 (구동기 종료, 구동기를 끊는 control plane 종료, reject, 대기 중 drain, 게이트 만료) 선언한 신호를 checkpoint 에서 읽어 저장한다.
fork run 의 기록은 원본 checkpoint 의 횟수를 이어받으므로 fork 지점 이전 원본의 시도 · 통과가 신호에 든다. fork 준비가 실패해 `failed` 로 닫힌 run 도 종료 신호를 남긴다. 기록 쓰기 실패는 run 결과를 바꾸지 않고 WARN `run feedback not recorded` 만 남긴다. 종료 신호를 기록하는 도중 온 취소 (control plane 종료 등) 는 기록을 기다리지만 두 번째 취소 (종료 timeout) 는 읽기를 끊고, checkpoint 읽기는 10초까지만 기다린다 (넘으면 같은 WARN) — 그때나 그 사이 프로세스가 강제로 끝나면 신호는 저장되지 않고 다시 기록하는 경로는 없다. 그 사이 같은 control plane 의 재개가 run 을 가져가면 앞 시도의 신호는 버린다 — 다른 control plane 의 재개는 알아채지 못한다. 운영자 토큰만 닿는다 — 예외로 `POST` 는 채널이 제출한 run 에 한해 채널 토큰도 받는다
([channels](channels.md#채널-토큰)). 그 밖의 run 과 두 `GET` 에서 채널 토큰은 거절된다 (`401`).

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"rating": "down", "by": "alice", "comment": "wrong source"}' \
  http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/feedback
```

| 필드 | |
|---|---|
| `rating` | `up` 또는 `down`. |
| `by` | 평가한 사람 — 감사용. 필수이고 [steer](#post-v1runsrun_idsteer) 의 `by` 와 같은 규칙 · 같은 한계 (호출자의 주장) 다. 채팅 채널의 코멘트에서는 답글을 단 사람이고, 그 사람은 평가한 적이 없을 수 있다. |
| `comment` | 선택, 1000자 이하, 제어 문자 없음. 저장하되 응답 · 로그에는 싣지 않는다 — `comment_chars` (글자 수) 만 나간다. |

`201`: `{"run_id", "seq"}`. 평가는 추가만 된다. `seq` 는 저장소 전체의 카운터이고 기록이 바뀔 때마다 새 값이 된다. 응답의 `seq` 는 이 평가가 만든 값이다. run 을 시작할 때 그래프가
`human_rating` 을 선언하지 않았으면 평가를 받지 않는다 (`NF_001`, 저장하지 않음).

`GET /v1/runs/{run_id}/feedback` 은 기록 하나를 돌려준다:
`{run_id, graph, seq, created_at, expires_at, signals, decisions, ratings}`.

| 필드 | |
|---|---|
| `signals` | run 을 시작할 때 그래프가 선언한 이름만. `retries`: `{node: {attempts, error_codes}}`. `revision_count`: `{node: {passes, max_iterations, reached}}` — 키는 `max_iterations` 를 선언한 edge 의 source 노드. `errors`: `{run, nodes}` — run 의 에러 코드 (기록에 코드가 없으면 `null` — control plane 종료로 끊겨 `failed` 로 닫힌 run 도 그렇다) 와 노드별 `tool_failures` · `model_switches`. 값은 코드 · 식별자 · 수뿐이다. |
| `decisions` | run 을 시작할 때 `decisions` 를 선언했을 때만, 조회 때 결정 이력에서 합친다: `{gate_id, node_id, verdict, decided_by, decided_at, patched_fields}`. `patched_fields` 는 키 이름만 — 사유 · patch 값은 없다. 선언이 없으면 `[]`. |
| `ratings` | run 을 시작할 때 `human_rating` 을 선언했을 때만: 평가마다 `{rating, by, at, comment_chars}`. 아니면 `[]`. |

`GET /v1/feedback?graph=&after_seq=&rating=&limit=` 은 `seq > after_seq` 인 기록을 `seq` 오름차순으로 나열한다
(`graph` · `rating` 은 선택 필터, `limit` 은 1–200, 기본 50, `after_seq` 는 0 ~ 2^63-1 이고 벗어나면 `VAL_002`). 응답은 `{"records": [...], "next_seq"}` 이고 `next_seq` 를
다음 `after_seq` 로 넘겨 이어 읽는다 (페이지가 비면 `after_seq` 와 같다).

| 상태 | 코드 | 언제 |
|---|---|---|
| `404` | `NF_001` | 기록이 없다 — run 을 모르거나, 기록이 `aaestro feedback-prune` 으로 정리됐거나, 시작할 때 그 그래프가 `feedback` 을 선언하지 않았다 (평가는 `human_rating` 을 선언하지 않았을 때도). |
| `400` | `VAL_002` | 본문이 깨졌거나 모르는 키가 있다, `rating` 이 `up` · `down` 이 아니다, `by` 가 규칙을 어겼다, `comment` 가 너무 길거나 제어 문자가 있다. 받은 값은 싣지 않는다. |

감사 로그 `run feedback rating recorded` 는 `run_id` · `graph` · `rating` · `comment_chars` · `requested_by` (`operator` | `channel`, 요청한
토큰) · `submitted_by` (run 의 제출 주체) 를 싣는다. `retention_days` 가 지난
기록은 라우트가 아니라 [`aaestro feedback-prune`](modules.md#피드백-수집) 이 지운다. 채팅 채널의 평가 (`by` 가 `channel:` 로 시작)
도 같은 `POST` 로 온다: [channels](channels.md#3-메시지에-일어나는-일) 11. 거기서 단 코멘트는 `comment` 를 실은 같은 등급의 평가 한 건이다.
그 `by` 는 평가한 사람이 아니라 답글을 단 사람이므로, `by` 로 평가자를 세면 코멘트만 단 사람 (`comment_chars` 가 0 보다 큰 것) 도 든다.

### `POST /v1/runs/{run_id}/steer`

run 이 실행 중인 태스크의 방향을 **지금까지의 작업을 버리지 않고** 바꾼다. 취소 후 재제출은
처음부터 다시 돈다 — steer 는 에이전트가 이미 진행 중인 대화에 지시 하나를 더한다.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"text": "2023 이 아니라 2024 수치를 쓴다.", "by": "alice"}' \
  http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/steer
```

| 필드 | |
|---|---|
| `text` | 지시. 필수, 최대 4000자. |
| `by` | 누가 냈는지 — 감사용. 기본값 `operator`, 출력 가능한 문자 최대 200자. **호출자의 주장**이지 인증된 신원이 아니다 — control plane 토큰은 사람을 가르지 않는다. |
| `node` | steer 할 노드. 생략하면 지금 실행 중인 노드. 노드 이름은 식별자 형식 (출력 가능한 문자, 128자 이하, 앞뒤 공백 없음) 이어야 하고 아니면 `400` (`VAL_002`) 이다. |

`202` — 지시는 **접수된 것이지 반영된 것이 아니다**:

```json
{"run_id": "01jfz6m2h5x8a4b9pe3dq7ysvr", "node": "researcher", "task_id": "…",
 "agent": "researcher", "steer_id": "…", "status": "queued"}
```

`steer_id` 는 control plane 이 발급하고 저장하지는 않는다. 지시가 어떻게 됐는지는
`GET /v1/agents/{agent}/steers/{steer_id}` ([아래](#get-v1agentsnamesteersid)) 로 본다. 같은 `steer_id` 가
runtime 의 `steer forwarded to agent` 로그 줄에도 실리고, id 를 발급한 뒤 control plane 이 거절하면 `run steer refused` 에도 실린다 (발급 전에 거절된 요청 — 깨진 본문 · 잘못된 `by` · `node` · 모르는 run — 의 줄에는 `steer_id` 가 없다).

**언제 반영되나.** 에이전트는 다음 *턴 경계* — 현재 턴의 tool 결과 바로 뒤 — 에 지시를 user
턴으로 넣는다 (`assistant(tool 호출) → tool 결과 → user(steer)`). 진행 중인 모델 호출에는
끼어들지 않고, 이미 보낸 메시지를 고쳐 쓰지 않으며, system 프롬프트를 건드리지 않는다 (건드리면
그 태스크의 프롬프트 캐시 prefix 가 깨진다). 같은 경계에 쌓인 여러 지시는 user 턴 하나가 된다.
모델이 태스크 입력과 구분할 수 있게 각 지시 앞에 `[operator steer]` 가 붙는다. tool 결과가 이미
`user` 역할로 가는 provider 에서는 지시를 두 번째 `user` 메시지로 보내지 않고 그 메시지 뒤에 붙인다.
모델이 최종 답 (tool 호출 없음) 을 돌려준 순간도 턴 경계다: 지시가 기다리고 있고 turn 상한이 한 턴을
더 남기면, 에이전트는 그 답을 assistant 턴으로 두고 지시를 user 턴으로 붙여 모델을 한 번 더 부른다.
태스크의 출력 — 그리고 스트림의 하나뿐인 `done` 이벤트 — 은 그 마지막 호출의 답이고, 대체된 답이 아니다.
대체된 답의 글은 이미 `token` 이벤트로 나갔으므로 스트림 소비자는 마지막 `done` 의 출력을 결과로 삼는다.
글이 없거나 공백뿐인 답은 모델에 되돌려 보내지 않고, 지시가 바로 앞 턴에 이어 붙는다.

**반영되지 않을 수도 있다.** 기다린 경계 뒤에 모델 호출이 없거나 — turn 상한에 닿았거나 — 다음
턴 경계가 오기 전에 태스크가 끝나면 — 모델 호출이 실패했거나, 태스크가 취소됐거나 timeout 이면 —
지시는 버려진다 (tool 호출의 실패는 태스크를 끝내지 않는다 — 오류 결과로 모델에 돌아간다).
`queued` 는 약속이 아니다. 에이전트는 `WARN` 을 남기고 (`steer dropped, turn limit reached` 또는
`steer dropped, task ended before the next turn boundary` — `agent`, `task_id`, `run_id`, 누가
냈는지) 그 밖의 일은 일어나지 않는다.
run 의 결과를 확인하고, 방향이 중요했다면 다시 제출한다. 스트림 소비자는 지시가 대화에 들어간
순간 `steer` 이벤트를 보고, 버려졌으면 보지 못한다. 이벤트는 지시가 대화에 붙었다는 것까지만
말한다 — 모델은 다음 호출에서 읽고, 그 호출은 실패할 수 있다.

거절:

| 상태 | 코드 | 언제 |
|---|---|---|
| `404` | `NF_001` | 모르는 run 이거나, 진행 중인 태스크가 없거나 (끝났거나 두 노드 사이), 지목한 `node` 가 실행 중이 아니거나, 에이전트가 아직 루프에 들어가지 않았거나 (노드가 방금 배정됐다 — 다시 시도한다), 지시가 닿기 직전에 태스크가 끝났다. 어느 것인지는 `message` 가 말한다. |
| `400` | `VAL_002` | 본문이 형식에 맞지 않거나 모르는 키가 있다. `text` 가 비었거나 4000자를 넘는다. `by` 가 비었거나 공백뿐이거나 200자를 넘거나 제어문자·개행을 담았다. 그 태스크에 이미 8건이 대기 중이다. 여러 노드가 실행 중인데 `node` 를 생략했다 (details 의 `running` 에 목록). 그 노드에 진행 중인 태스크가 둘 이상이라 노드 이름으로 가를 수 없다 (`task_ids` 에 목록). |
| `501` | 봉투, `GRAPH_001` ([에러](#에러)) | 이 control plane 이 그 run 을 구동하지 않거나 (위 resume 참고), 에이전트의 실행기가 steer 를 지원하지 않는다 — `intervene` 훅을 구현하지 않은 커스텀 `spec.entrypoint`. `200` 으로 답하는 일은 없다. |

**Direct 태스크.** `direct-` run id ([direct 스트림](#direct-요청) 의 `x-aaestro-run` 헤더) 도
같은 방법으로 steer 한다. run 저장소를 먼저 본다 — 거기에 기록이 있으면 (새 제출은 `direct-…` id 를
거절하지만 그 전에 저장된 기록에는 있을 수 있다) 그래프 run 으로 steer 한다. run 기록이 없는 id 만 이 control plane
프로세스가 진행 중으로 쥔 direct 태스크에서 찾고, 지시는 그 태스크를 받은 레플리카로 간다.
응답의 `node` 는 항상 `null` 이다 —
direct 태스크에는 노드가 없으므로 `node` 를 지정하면 `404` (`NF_001`) 다. 끝났거나 모르는 `direct-`
id 도 `404` (`NF_001`) 이고, 다른 control plane 인스턴스에서 시작했거나 재시작 전에 시작한 direct
태스크도 그렇다 (표가 프로세스 메모리에 있다). 에이전트가 control plane 의 스트림 요청에 아직 답하기 전
(답하기 전에 추적한다) 의 steer 는 에이전트의 `NF_001` 을 받는다 — 취소와 달리 보관하지 않는다. 그 `NF_001` 을 받았을
때만 다시 보낸다 (단지 응답이 느렸던 steer 는 이미 접수됐을 수 있어 다시 보내면 지시가 두 번 들어간다).
run 저장소를 읽지 못하면 `direct-` id 도 direct 표로 넘어가지 않고 저장소의 에러 (`STOR_003`) 로
실패한다 — 그래프 run 인지 가를 수 없어서다 (fail closed).

steer 할 수 없는 것: 턴 경계는 LLM tool 루프에만 있고, 에이전트가 A2A 로 peer 에게 위임한
태스크는 run 으로는 지목할 수 없다 — 위임한 노드를 steer 하거나, peer 의 태스크를
[`POST /v1/agents/{name}/steer`](#post-v1agentsnamesteer) 로 지목한다. 거절된 지시도 control plane 이
누가 시도했는지와 함께 로그에 남긴다 (`run steer refused`). control plane 은 로그를 남기거나 전달하기 전에
`by` (에이전트와 같은 규칙) 와 `node` · direct 태스크의 run id (식별자 규칙) 를 본다 — 형식이 틀린 값은
거기서 `400` (`VAL_002`) 으로 거절되고 (모르는 · 끝난 `direct-` id 의 `404` 와 `501` 보다 먼저), 에이전트에
닿지 않으며, 그 로그 줄에는 사유만 있고 값은 없다 (`node` · `run_id` 는 `details` 에 필드 이름). 지시 본문은 로그에 남기지 않는다
(길이만). 태스크 스트림의 `steer` 이벤트에는 실린다.

#### 에이전트 쪽 태스크 표와 steer 레코드

control plane 아래, 에이전트 자신의 Control API (runtime 토큰만 — 다른 라우트와 같은 인증 · 식별자
검증 · 4 MiB 본문 상한) 에는 실행 중인 태스크를 참조로 지목하고 지시가 어떻게 됐는지 따라가는 라우트
셋이 있다. runtime 은 이것을 모든 레플리카에 묻고 (아래), control plane 은 이 절 뒤의
[에이전트 태스크 · steer 라우트](#에이전트-태스크--steer-라우트) 로 노출한다.

| 에이전트 라우트 | |
|---|---|
| `GET /v1/tasks` | `{"tasks": [TaskProgress]}` — 이 레플리카에서 실행 중인 태스크 전부: 그래프 노드, direct 태스크, A2A 로 peer 에게서 받은 태스크. |
| `POST /v1/tasks/{ref}/steer` | 본문 `{"text", "by", "id"}` (`id` 는 선택 — 없으면 접수 (`202`) 되지만 레코드를 남기지 않아 `GET /v1/steers/{id}` 로 결말을 볼 수 없다), `202` `{"status": "queued"}`. 모르는 `ref` 는 `404` (`NF_001`), 기존 steer 상한 · 형식이 틀린 `ref` / `id` · 이미 쓴 `id` (`details`: `field: id`, `reason: duplicate`) 는 `400` (`VAL_002`), steer 를 모르는 실행기는 `501` (`unsupported`). |
| `GET /v1/steers/{id}` | `SteerRecord`. 모르는 id 는 `404` (`NF_001`). |
| `POST /v1/steer/{task_id}` | 그대로이되 선택 필드 `id` 를 받는다 — 있으면 같은 레코드를 남긴다. |

`TaskProgress` 필드: `ref`, `task_id`, `source` (`graph` · `direct` · `peer` — 호출자가 있으면
`peer`, run id 가 `direct-` 로 시작하면 `direct`, 나머지는 `graph`), `a2a_caller`, `run_id`,
`node_id`, `graph`, `started_at`, `turn` (0 부터, `steer` 이벤트가 싣는 번호와 같다), `max_turns`,
`phase` (`waiting` · `model` · `tools` · `null`), `last_tool` (이름만 — 인자는 싣지 않는다),
`steerable`, `unsteerable` (안 되는 이유: `executor_unsupported` · `decision_task` · `turn_limit` ·
`queue_full` · `not_started`), `pending_steers`, `compactions` (정수, 기본 0 — 이 실행에서 대화에 반영된
대화 컴팩션 단계 수, `clear` · `summarize` 를 각각 세고 실패한 단계는 세지 않는다 — `compaction` 스트림
이벤트와 같은 기준), `last_compaction` (없으면 `null` — `{stage, trigger, turn, tokens_before,
tokens_after}`, 토큰은 추정) 이다. 수치와 닫힌 어휘만 싣고 대화 · 요약문 · 에러 문구는 싣지 않는다. 진행 중
태스크에만 있다: 끝난 태스크의 컴팩션은 run 타임라인 · `TaskResult` 에 남지 않는다 (로그 · 메트릭이 남긴다).
스트림을 읽지 않는 호출자 (그래프 노드 · CLI · Web UI) 는 컴팩션을 여기서 본다. 업그레이드 순서: 제약
없음 — 옛 control plane 은 두 필드를 버려 컴팩션을 보여 주지 않을 뿐이고, 옛 agentd 의 답은 새 control plane 이
기본값 (0 · `null`) 으로 받는다. 보려면 control plane 과 agentd 를 모두 올린다 (커스텀 이미지는 새 base 로 다시 굽는다).

`ref` 는 에이전트가 실행마다 발급하는 불투명한 값이다. 권한 경계가 아니다 — runtime 토큰 뒤에서만
닿는다. peer 에게서 받은 태스크는 `task_id` 만으로 가리킬 수 없으므로 (키가 호출자와 `task_id` 다)
`ref` 로 지목한다. `ref` 로 보낸 지시는 그 실행의 대기열로 가고, 우연히 같은 `task_id` 를 가진
Control 태스크에는 들어가지 않는다. 같은 키가 겹쳐 돌면 다른 steer 와 같이 먼저 시작한 실행이
창구를 쥔다. 에이전트가 peer 에게 위임한 태스크를 지목할 수 있는 곳은 여기뿐이다 — control plane 은
`POST /v1/agents/{name}/steer` 의 `task` 에 그 `ref` 를 실어 닿는다.

`SteerRecord` 필드: `steer_id`, `task_id`, `ref`, `state` (`queued` · `applied` · `dropped`), `turn`
(applied 일 때 — 실행기가 지시를 넣은 회차), `reason` (dropped 일 때: `task_ended` · `turn_limit`),
`text_chars`, `queued_at`, `resolved_at`. 본문은 레코드에 없다. 기본 실행기는 다음 모델 호출이 없는
경계 (최종 답, 마지막 허용 회차의 tool 결과) 에서 기다린 지시를 `turn_limit` 으로 남긴다. 태스크가
끝날 때 남은 `queued` 는 `dropped` (`task_ended`) 가 된다 — 기본 실행기와 커스텀 실행기가 에이전트의
같은 추적을 쓴다.

`steerable` · `unsteerable` 은 참고 정보이지 강제 조건이 아니다. 칸을 기다리는 중 (`not_started`) 인 `ref` 는
실행기 창구가 아직 없어 `404` (`NF_001`) 다. `turn_limit` 인 실행에 보낸 지시는 `202` 로 접수되지만 반영되지
않는다 — 기본 실행기는 `dropped` (`turn_limit`) 로 남기되 그 마지막 모델 호출이 실패 · 취소 · timeout 으로 끝나면
`dropped` (`task_ended`) 이고, 커스텀 실행기는 `intervene` 으로 달리 알리지 않으면 태스크가 끝날 때 `dropped` (`task_ended`) 로 남긴다. 같은 키가 겹쳐 돌면 레코드의 `ref` 는 보낸 `ref` 이고
실제로 지시를 반영하는 것은 먼저 시작한 실행일 수 있다.

커스텀 실행기 (`spec.entrypoint`) 는 선택 훅 `BaseAgent.intervene(key, intervention)` 으로 지시를 받는다
(#940). 실행기에 `steer` 메서드가 없고 이 훅을 재정의했으면 (`BaseAgent` 를 상속하지 않은 실행기는 메서드만
있으면) 두 steer 라우트가 지시를 훅에 넘긴다. 실행기가 `steer` 를 직접 구현하면 키워드 `steer_id` · `on_applied` ·
`on_dropped` (A2A 태스크면 `caller` 도) 를 받아야 한다 — control plane 라우트는 늘 개입 id 를 보내므로 agentd 가
넘긴다 (`**kwargs` 도 된다). 아니면 `intervene` 훅을 쓴다. `steer(task_id, text, *, by)` 만 받는 실행기는
`TypeError` 로 실패하며 호환 분기는 두지 않는다. 훅에 넘기기 전에 에이전트가 키가 실행 중인지 (아니면 실행기에 묻지 않고
`404` `NF_001`) 보고, 기본 실행기와 같은 상한 (`400` `VAL_002`, 같은 문구 · `details`) 을 적용한다. 훅이 던진
`AaestroError` 는 그대로 돌아가고 그 지시는 기록에 남지 않는다. `Intervention` 은 `text` · `by` · `steer_id` 를
싣고 (`repr` 에 본문이 없다), 실행기는 지시를 대화에 넣으면 `intervention.applied(turn)`, 넣지 못하면
`intervention.dropped(reason)` 로 알린다 — 처음 알림만 센다. 알리지 않은 지시는 그 키의 모든 실행이 끝나면
`dropped` (`task_ended`) 다. 알리지 않은 지시는 대기 건수 상한과 `pending_steers` 에 든다 — 실행기가
`progress()` 를 알려도 대기 수는 에이전트가 센 값이다. 칸을 기다리는 실행은 기본 경로와 같다: `not_started` 로
보고하고 훅에 넘기지 않는다 (그 `ref`, 그리고 어느 실행도 시작하지 않은 `task_id` 는 `404` `NF_001`). 같은 키가
겹쳐 돌면 실행기는 (다른 steer 와 같이) 먼저 시작한 실행에 지시를 반영해야 한다 — 에이전트는 그 키의 모든
실행이 끝날 때까지 기록을 `queued` 로 둔다. 훅 경로의 로그는 기본 실행기와 같고 본문은 없다: `steer queued`
(`run_id` · `pending` 포함), 그리고 결말마다 한 번 `steer applied` · `steer dropped, turn limit reached` ·
`steer dropped, task ended before the next turn boundary` (`steer_ids` 포함, id 없는 지시는 빈 목록).
`steer queued` 는 훅을 부르기 전에 남기고, 훅이 던지면 WARN `steer refused by executor` (`error_code`,
`AaestroError` 가 아니면 `exception_type`) 가 결말이다. 기본 훅을
그대로 둔 실행기와 echo 실행기는 여전히 `501` 이다.

레코드는 에이전트가 쥔다 — id 는 호출자가 발급하고 control plane 은 저장하지 않는다. 종결된 레코드
(`applied` · `dropped`) 는 `MAX_STEER_RECORDS` (256) 까지 먼저 들어온 것부터 버리고, 컨테이너가
재시작하면 사라진다 — 감사 기록이 아니다 (감사는 로그: `steer queued` 는 `steer_id`, `steer applied` ·
`steer dropped, turn limit reached` · `steer dropped, task ended before the next turn boundary` 는
`steer_ids` 를 싣는다). 태스크 스트림의
`steer` 이벤트는 이제 보고하는 지시의 `steer_id` 를 싣는다.

runtime (`runtime/tasks.py` `ReplicaTasks`, #936) 은 에이전트의 살아 있는 레플리카 전부에 동시에 묻고,
레플리카마다 짧은 상한 (`REPLICA_QUERY_TIMEOUT_S`, 3초) 을 둔다. 배포는 direct 요청과 같은 규칙으로
고른다: 배포가 여럿인데 지목하지 않으면 `RT_010` (`details.deployments`), 살아 있는 레플리카가 없거나
지목한 배포에 없으면 `NF_001` 이고, 제거에 실패해 `Stopped` 로 남은 레플리카에는 묻지 않는다 — `Stopped` 레플리카만 남은 에이전트도 `NF_001` 이다. 한
레플리카의 실패가 fan-out 조회를 실패시키지 않는다 — 그 뒤의 steer POST 는 실패를 그대로 올린다 (`500` 이면 `RT_002`):

- **목록** 은 `tasks` (`TaskProgress` 에 `deployment_id` · `replica` 를 더한 것), `unreachable`,
  `agentd_outdated` (각각 `{deployment_id, replica, error_code}` — 코드만, 값은 없다) 를 돌려준다. 식별자가 식별자 규칙을
  어기는 본문 (경로로 다시 보내는 `ref` · steer id 는 한 segment 로 라우팅되지 않는 값도) 은 해석할 수 없는 본문
  (`RT_002`, 필드 이름만) 이다. 시간
  안에 답하지 않음 · 전송 실패 · 해석할 수 없는 본문 · 그 밖의 거절 (`401` · `403` · `5xx` · 예상 밖 오류) 은 `unreachable`, 코드 없는 `404` (이 라우트보다
  옛 agentd) 는 `agentd_outdated` 다 — 거절 본문 상한 (`CONTROL_REFUSAL_BODY_MAX_BYTES`) 을 넘는 `404` 도 읽지
  않으므로 같다.
- **steer** 는 목록에 그 `ref` 가 있는 레플리카를 찾아 그 하나에만 보낸다 — 재시도하지 않는다.
  `task_id` · `deployment_id` · `replica` · `supported` (steer 를 모르는 실행기 `501` 이면 `false`) 를
  돌려준다. 답한 레플리카 어디에도 그 `ref` 가 없으면 `NF_001` 이고 `details` 에 답하지 못한 · 옛
  레플리카 수가 실린다. 중복 id 는 따로 가려지는 `VAL_002` (`details` `{field: id, reason: duplicate}`,
  고정 문구) 다. 로그 `steer forwarded to agent` 에는 `agent` · `task_id` · `deployment_id` · `replica` ·
  `steer_id` · `steered_by` · `text_chars` · `supported` 가 실리고 본문은 없다. `by` 는 보내기 전에
  control plane 과 같은 발행자 규칙으로 거르고 (`VAL_002`, `details` `{field: by, reason}`), 식별자 규칙을
  지나지 못하는 에이전트의 `task_id` 는 로그에서 빼고 `null` 로 돌려준다.
- **레코드** 는 처음 찾은 레코드를 `deployment_id` · `replica` 와 함께 돌려준다. 답한 레플리카에는 없고
  일부가 답하지 않았으면 `record` 가 `null` 이고 `unreachable` · `agentd_outdated` 목록이 실린다 — 없음이
  아니라 모름이다. 모두 답했는데 없을 때만 `NF_001` 이다.

`ref` 와 steer id 는 레플리카에 묻기 전에 식별자 규칙으로 거른다 (`VAL_002`, 필드와 사유만).
경로 id 는 한 segment 로 라우팅돼야 한다 — `.` · `..` 와 `/` 가 든 값은 거절한다 (`reason: not_a_segment`).
HTTP 클라이언트가 점 segment 를 접고 에이전트는 `%2F` 를 디코드한 뒤 라우팅하기 때문이다. Control API 경로의
id (`cancel` · `steer` · `tasks/{ref}/steer` · `steers/{id}`) 와 본문으로 보내고 경로로 다시 읽는 steer id 를
보내기 전에 거른다.

### 에이전트 태스크 · steer 라우트

run 이 아니라 **에이전트** 로 실행 중인 태스크를 지목하는 라우트 넷이다. run steer 가 닿지 못하는
태스크 — 다른 곳에서 시작한 direct 태스크, 에이전트가 peer 에게서 A2A 로 받은 태스크 — 에 닿는다.
운영자 토큰만 닿는다: 에이전트 신원 토큰 · A2A 자격 · 채널 토큰은 거절한다. direct 요청 라우트처럼
`orchestrator.deployment_store` 가 설정돼 있을 때만 있다 (아니면 `404`). `?deployment=` 는
[direct 요청](#direct-요청) 과 같은 규칙이다: 여러 배포가 띄우는 에이전트는 지목해야 하고 (없으면 `409`
`RT_010`), 그 에이전트를 띄우지 않는 배포는 `404` (`NF_001`) 다. 태스크 · 레코드 필드는 위 에이전트 쪽
`TaskProgress` · `SteerRecord` 와 같다.

| 라우트 | |
|---|---|
| `GET /v1/agents/{name}/tasks?deployment=` | `{"agent", "tasks", "unreachable", "agentd_outdated"}`. 태스크는 `TaskProgress` 에 `deployment_id` · `replica` 를 더한 것이다. `unreachable` 은 답하지 못한 레플리카, `agentd_outdated` 는 이 라우트를 모르는 옛 agentd 의 레플리카 (각각 `{deployment_id, replica, error_code}`) — "태스크 없음" 과 "묻지 못함" 이 갈린다. |
| `GET /v1/tasks` | 배포된 모든 (배포, 에이전트) 쌍에 묻고 평평하게 합친다: `tasks` · `unreachable` · `agentd_outdated` 의 각 항목에 `agent` 가 더해진다. 아예 묻지 못한 쌍은 `skipped: [{agent, deployment_id, error_code}]` 다. 여러 배포가 띄우는 에이전트도 `409` 가 아니라 배포마다 묻는다. |
| `POST /v1/agents/{name}/steer?deployment=` | 태스크 하나에 지시를 대기시킨다. |
| `GET /v1/agents/{name}/steers/{id}?deployment=` | 지시가 어떻게 됐는지. |

#### `POST /v1/agents/{name}/steer`

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"text": "2024 수치를 쓴다.", "by": "alice", "task": "<ref>"}' \
  "http://127.0.0.1:8700/v1/agents/01mahhb0eaer0t736vv14ktctf/steer?deployment=<id>"
```

본문 `{"text", "by"?, "task"?}` — `text` · `by` 는 run steer 와 같은 상한이고, `task` 는 에이전트가
발급한 `ref` 다 (`GET /v1/agents/{name}/tasks`). 모르는 키는 `400` 이다. `task` 를 생략하면
진행 중 태스크가 정확히 하나이고 모든 레플리카가 답했을 때만 그리로 간다. 모든 태스크에 한꺼번에
steer 하는 방법은 없다.

`202` — 접수된 것이지 **반영된 것이 아니다**:

```json
{"steer_id": "…", "agent": "researcher", "deployment_id": "…", "replica": 0,
 "ref": "…", "task_id": "…", "status": "queued"}
```

| 상태 | 코드 | 언제 |
|---|---|---|
| `404` | `NF_001` | `task` 를 생략했는데 실행 중인 태스크가 없다. `task` 가 어느 레플리카에도 없다. 태스크가 아직 칸을 기다리는 중이다. |
| `400` | `VAL_002` | 본문이 깨졌거나 모르는 키가 있다. `text` · `by` · `task` 가 상한을 어긴다. `task` 를 생략했는데 대상이 하나로 정해지지 않을 때도 이 코드다: `details.reason` 이 `ambiguous` (태스크가 여럿) 또는 `replicas_unanswered` (답하지 못한 레플리카가 있다 — 보이는 태스크 수와 무관). 둘 다 `details.tasks` (태스크마다 `ref` · `task_id` · `source` · `run_id` · `node_id` · `a2a_caller` · `deployment_id` · `replica` — 지시 본문은 없다) 와 정수인 `details.unreachable` · `details.agentd_outdated` 를 싣는다. |
| `409` | `RT_010` | 여러 배포가 띄우는 에이전트인데 `?deployment=` 가 없다. |
| `501` | `{"status": "unsupported"}` | 그 태스크의 실행기가 steer 를 모른다. |

`steer_id` 는 control plane 이 발급하고 저장하지 않는다 — 레코드는 에이전트가 쥐고 컨테이너가 재시작하면
사라진다. 요청마다 로그가 남는다: `agent steer queued` (INFO) · `agent steer refused` (WARN) 에
`agent` · `deployment_id` · `replica` · `ref` · `task_id` · `steer_id` · `steered_by` · `text_chars` 가
실린다 — 지시 본문은 없고, 거절된 요청도 남는다 (검증을 통과한 필드만).

#### `GET /v1/agents/{name}/steers/{id}`

`{"agent", "record", "deployment_id", "replica", "unreachable", "agentd_outdated"}` — `record` 는
`SteerRecord` (`queued` · `applied` · `dropped`) 다. 모든 레플리카가 답했는데 없을 때만 `404`
(`NF_001`) 다. 일부가 답하지 못해 찾지 못하면 `200` 에 `record: null` 이다 — 없음이 아니라 모름이고,
누가 답하지 못했는지는 `unreachable` · `agentd_outdated` 에 있다.

### `POST /v1/runs/{run_id}/cancel`

지금 진행 중인 [direct 태스크](#direct-요청) 를 취소한다. 본문은 없다 — 보내도 무시된다: 내용은
보지 않고 (중복 키 · 깊은 중첩 · 깨진 JSON 이 취소를 막지 않는다) 1 MiB 본문 상한만 적용된다
(`413` `VAL_002`).

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8700/v1/runs/direct-5f0c…/cancel
```

응답은 `202` 다 — **취소를 보냈다는 것이지 반영됐다는 것이 아니다**:

```json
{"run_id": "direct-5f0c…", "task_id": "…", "agent": "researcher", "status": "cancel_requested"}
```

결과는 원래 호출이 정한다: 취소된 `invoke` 는 `200` 과 `"status": "canceled"` 로 답하고, 취소된
`stream` 은 `status` 가 `canceled` 인 `done` 이벤트 하나로 끝난다. 취소가 닿기 전에 끝난 태스크는
자기 결과 (`completed`) 를 그대로 둔다. steer 와 같이 run 저장소를 먼저 본다 — run 기록이 없고
`direct-` 접두사인 id 만 이 control plane 프로세스가 진행 중으로 쥔 direct 태스크에서 찾고, 취소는
그 태스크를 받은 레플리카로 간다 (다시 라우팅하지 않는다). 태스크는 그 `invoke` · `stream` 이 끝날
때까지 표에 남는다. 스트림은 id 를 헤더로 내보내기 **전에** 표에 오르고, 응답이 끝날 때 빠진다 — 본문이
시작되기 전에 클라이언트가 떠나도 그렇다.

run 저장소를 읽지 못하면 `direct-` id 도 direct 표로 넘어가지 않고 저장소의 에러 (`STOR_003`) 로
실패한다 — 그래프 run 인지 가를 수 없어서다 (fail closed).

에이전트는 스트림 요청에 답하기 전 (응답 헤더 전) 에 태스크를 추적한다. 그래서 취소가 빗나가는 것은
control plane 의 스트림 요청에 아직 답이 오지 않은 동안뿐이다. 그 창의 취소는 에이전트의 `404` 를 받고,
control plane 은 취소를 **보관** 하고 그대로 `202` 로 답한다. 스트림 요청을 아직 보내지 않았으면 보내지
않는다 — 스트림은 `status: canceled` 인 `done` 이벤트 하나로 끝난다. 보냈으면 에이전트가 스트림 요청에
답하자마자 보관한 취소를 다시 보낸다 — 취소가 `404` 를 기다리는 사이 그 답이 왔으면 (에이전트가 취소를
스트림 요청보다 먼저 처리했다) 그 자리에서 다시 보낸다. 다시 보낸 것에도 에이전트가 `404` 로 답하면 이후
이벤트마다 다시 보낸다 — 그때는 다음 이벤트가 와야 취소가 닿는다.
보관은 태스크 수명 동안만이다. 에이전트가 이미 끝냈지만 control plane 이 마지막 이벤트를 중계하는 중인
태스크에 온 취소도 같이 보관되고 `202` 다 — 태스크는 자기 결과 (`completed`) 를 그대로 둔다. 보관한 취소를
다시 보내다 다른 이유 (timeout · 연결) 로 실패하면 보관을 버리고 `held cancel not delivered` 경고를 한 번
남긴다 — 취소가 반영됐는지는 알 수 없다 (실패 전에 에이전트가 이미 받아들였을 수 있다). 스트림의 종료 결과로
판단한다. 동기 `invoke` 는 보관하지 않는다 — 거기서 에이전트의 `404` 는
`NF_001` 이다.

| 상태 | 코드 | 언제 |
|---|---|---|
| `404` | `NF_001` | `direct-` id 를 모르거나 태스크가 이미 끝났다 (`invoke` 태스크에 에이전트가 `404` 로 답한 경우 포함 — `stream` 태스크는 위처럼 취소를 보관한다). direct 라우트가 열려 있지 않거나, 다른 control plane 인스턴스에서 · 재시작 전에 시작한 태스크도 그렇다. 메시지는 `direct task is not in flight` 다. 기록이 없고 `direct-` 접두사도 아닌 run id 는 `unknown run` 이다. |
| `400` | `VAL_002` | `direct-` run id 의 형식이 틀렸다 (식별자 규칙) — run 저장소 조회 뒤, direct 표를 찾기 전에 본다. 거절 줄과 `details` 에는 필드 이름과 사유만 있고 값은 없다. |
| `501` | 봉투, `GRAPH_001` ([에러](#에러)) | 그래프 run 이다. 그래프 run 의 취소는 지원하지 않는다 — drain 한다 ([`POST /v1/runs/{id}/drain`](#post-v1runsrun_iddrain)). |
| [에러](#에러) 규칙 | `NET_001` · `NET_002` · `RT_002` | 레플리카에 닿지 못했거나, 취소 요청이 시간을 넘겼거나 (retryable), 에이전트가 그 밖의 방식으로 거절했다. |

control plane 은 `cancel forwarded to agent` (`agent`, `graph="direct"`, `run_id`, `task_id`) 를,
거절은 `run cancel refused` (`graph`, `error_code`, 식별자 규칙을 지난 `run_id` 만) 로 남긴다.

### 태스크 스트림의 도구 결과

`tool_result` 이벤트는 모델이 읽는 것과 같은 방식으로 JSON 변환한 도구 결과를 싣는다 (문자열은 그대로이고, 그 밖의 값은 JSON 직렬화를 한 번 거치며 JSON 타입이 아닌 것은 `str()` 로 쓴다). MCP 결과는 `{"content", "is_error"}` 모양을 유지해 소비자가 도구가 보고한 오류를 볼 수 있다. JSON 이 담지 못하는 수 (`NaN`, `±inf`) 는 이벤트에서 `null` 이고 모델 본문에는 그대로 남는다. `MAX_TOOL_RESULT_CHARS` (20000자) 를 넘는 결과는 잘리며, 이때 이벤트 값은 원래 객체가 아니라 무력화된 잘린 문자열 (`(truncated: …)` 꼬리 포함) 이다. MCP 결과는 `{"content": <그 문자열>, "is_error"}` 를 유지한다. 상한 이하 결과는 원값 그대로다. 그래도 직렬화할 수 없는 이벤트는 스트림을 끊지 않고 종류별로 대체한다. `tool_result` 는 `result` 없이 `error` (MCP 도구는 `MCP_003`, 그 밖은 `SKILL_001`, `tool result not serializable: <tool>`) 를 실어 보내고, `tool_call` 은 `arguments` 를 비워 보내고, `done` · `error` 는 스트림을 끝내는 `error` 이벤트 하나 (`INTERNAL_001`) 로 바꾸고, 그 밖의 이벤트 (`token` · `steer` 등) 는 `WARN` 만 남기고 건너뛴다. 실패를 알리는 것은 종료 이벤트의 대체뿐이라, 스트림이 태스크 실패를 알린 뒤 계속 이어지지 않는다.

`compaction` 이벤트는 기본 루프가 적용한 대화 컴팩션 단계를 알린다 ([대화 컴팩션](modules.md#대화-컴팩션-context)). 필드는 `stage` (`clear` 또는 `summarize`), `trigger` (`threshold` 또는 `overflow`), `turn`, `tokens_before` · `tokens_after` (추정), `cleared` (비운 도구 결과 수), `folded_messages` 이다. 대화 · 요약문 · 에러 문구는 싣지 않는다. 성공한 단계만 알리고 실패 · 건너뜀은 로그 · 메트릭에만 남는다. 임계 단계는 그 턴의 모델 호출 앞 턴 경계 (`steer` 이벤트와 같은 자리) 에서, 초과 복구 단계는 그 턴의 호출이 성공한 뒤 출력 전에 나온다. 종료 이벤트 뒤에는 없다. direct 스트림 (`POST /v1/agents/{name}/stream`, agentd `/v1/stream`) 만 이 이벤트를 본다. 그래프 노드 태스크 · A2A 수신 · `agent-invoke` (동기) · Web UI Run 탭 (`GET /v1/tasks` 폴링) 은 스트림을 쓰지 않는다 — 진행 중 태스크 표 (`TaskProgress` 의 `compactions` · `last_compaction`, 진행 중에만) 로 본다.

## Direct 요청

배포된 에이전트는 어느 graph run 에도 속하지 않는 단독 태스크도 받는다 — 질문 하나, 또는 스트리밍
대화 한 턴 (02 Direct Requests). control plane 이 id 를 발급하고, 준비된 레플리카를 골라 그 에이전트의
Control API 를 부른다. run 저장소 · checkpointer 에는 아무것도 쓰지 않는다: direct 태스크는 어떤 graph
run 의 state 도 읽거나 쓰지 않고, `orchestrator.max_concurrent_runs` 에 세지 않는다. 에이전트 자신의
태스크 칸 (`max_concurrent_tasks`) 은 그래프 태스크와 함께 쓴다.

에이전트의 Control API 는 인증이 필요한 모든 라우트의 요청 본문을 4 MiB
(`AGENTD_BODY_MAX_BYTES`, #774) 로 제한한다. JSON 본문 크기 기준이다. 태스크 입력의 렌더 전송
상한 (`RENDER_INPUT_MAX_BYTES`, 직렬화 데이터 약 4 MB) 과는 단위가 다르다: JSON 이스케이프로 본문이
담은 데이터보다 최대 6배 커질 수 있다. 그래프 노드의 입력은 크기 상한이 없는 그래프 state 에서 오므로
control plane 자신의 본문 상한 1 MiB 보다 클 수 있다. 상한은 토큰 확인 뒤에 보고 (토큰이 없으면 `401`),
넘는 본문은 [에러](#에러) 의 방식으로 처리한다. 본문을 읽다가 끊긴 요청은 `400` (`VAL_002`) 이다.

### `POST /v1/agents/{name}/invoke`, `POST /v1/agents/{name}/stream`

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"input": {"query": "What changed in 2024?"}, "config": {"max_turns": 5}}' \
  http://127.0.0.1:8700/v1/agents/01mahhb0eaer0t736vv14ktctf/invoke
```

| 필드 | |
|---|---|
| `input` | 태스크 입력 — 에이전트 `default` 템플릿의 변수. 필수. |
| `config.timeout_s` | 태스크 timeout (초), 양수. 기본 300. |
| `config.max_turns` | turn 상한, 양의 정수. 기본 20. |
| `config.locale` | promptset locale. |

`?deployment=<id>` 는 두 경로의 선택 쿼리 파라미터다: 태스크를 받을 레플리카가 속한 배포. 에이전트를 띄운 배포가
하나뿐이면 생략한다. 둘 이상이면 하나를 지목할 때까지 요청이 거절된다 (`RT_010`, 아래). 본문 필드가 아니라
쿼리 파라미터이므로 아래 본문 규칙은 그대로다.

그 밖의 키 — `task_id` · `run_id` · `node_id` · `trace` · `caller` · 모델 · 도구 timeout — 는 `400`
(`VAL_002`) 이다. 에이전트가 받는 태스크는 `run_id` 가 `direct-<ulid>`, `task_id` 가 새 UUID 이고,
`node_id` 가 `null` (그래서 promptset 의 `default` 템플릿이 렌더된다), trace 에 그래프가 없다 (에이전트
메트릭은 `graph="direct"` 로 센다). 에이전트 자신의 실패 — `default` 템플릿 부재, 모델 오류 — 는 HTTP
에러가 아니라 `failed` 결과로 돌아온다.

`invoke` 는 태스크가 끝나면 `200` 으로, 태스크 결과에 발급한 id 를 더해 답한다:

```json
{"run_id": "direct-5f0c…", "agent": "researcher", "task_id": "…", "status": "completed",
 "output": {"…": "…"}, "usage": {"input_tokens": 812, "output_tokens": 140}, "error": null,
 "completed_at": "…"}
```

`stream` 은 `200` 과 `text/event-stream` 으로 답한다 — 에이전트의 태스크 이벤트를 `data: <json>` 프레임
하나씩 중계하고, `task_id` 는 발급한 값으로 맞춘다. id 는 본문보다 **먼저** 응답 헤더 `x-aaestro-run` ·
`x-aaestro-task` 로 온다. 실행 중에 [steer](#post-v1runsrun_idsteer) 하려면 그 run id 를 쓴다. 동기 `invoke`
는 실행 중에 steer 할 수 없다 — 호출자는 응답을 받고서야 id 를 안다. 헤더가 나간 뒤의 실패 (에이전트가
거절했거나 닿지 않음) 는 에러 payload 를 실은 `error` 이벤트 하나로 스트림을 끝낸다 — 상태 코드가 아니다.
스트림은 언제나 종료 이벤트 (`done` 또는 `error`) **하나** 로 끝난다: 에이전트가 첫 종료 이벤트 뒤에
보낸 것은 중계하지 않고, 계약 밖의 에이전트 이벤트 (파싱되지 않는 프레임, 모르는 이벤트 종류) 나 종료
이벤트 없이 멈춘 에이전트 스트림은 `error` 이벤트 하나 (`RT_002`) 로 끝난다. 계약 밖 이벤트는
`details.cause` 에 예외 종류 이름만 싣고 에이전트가 쓴 글은 싣지 않는다. 종료 이벤트 없이 멈춘 스트림은
`details` 가 비어 있다. `TaskResult` (와 스트림의 `done` / `error` 이벤트) 는 선택 필드 `signals` 요약
(`tool_failures`: 에러 코드 → 횟수, `model_switches`: provider · name 만, #1093) 을 실을 수 있다 — 없거나 null 이면 그대로
받고, 모양 · 상한을 어기면 받은 값 없이 `RT_002` 다. `TaskResult` 계약 밖의 `invoke` 응답도 같은 `RT_002` (`details.cause`) 이고, HTTP
에러로 나간다. runtime 은 에이전트의 `invoke` `2xx` 본문을 `CONTROL_RESPONSE_BODY_MAX_BYTES` (4 MiB, agentd 요청 본문
상한과 같은 값) 까지만 읽는다 — 선언한 `Content-Length` 가 넘으면 읽지 않고, 아니면 넘는 청크에서 멈춘다 (`kind: body`).
`stream` 은 길이 선언을 보지 않고 프레임 (SSE 한 줄) 하나를 같은 상한으로 보며 넘는 청크에서 멈춘다 (`kind: frame`) — 스트림
전체 길이는 태스크 timeout 이 묶는다. 어느 쪽이든 비재시도 `RT_002` 다 (`details`: `kind`, `size_bytes`, `limit` — 받은 값은
싣지 않는다, #1221). 에이전트로의 연결을 닫다가 난 실패는 이미 받은 결과를 바꾸지 않는다 — `WARN`
(`direct task upstream close failed`) 으로 남는다.
클라이언트가 연결을 끊으면 중계가 끝나고 에이전트로의 연결도 닫는다.

거절:

| 상태 | 코드 | 언제 |
|---|---|---|
| `400` | `VAL_002` | 본문이 형식에 맞지 않거나 모르는 키가 있거나, `config` 값이 범위 밖이거나, `name` 이 에이전트 이름 규칙에 맞지 않는다. |
| `404` | `NF_001` | 그 에이전트가 여기 배포돼 있지 않다 (카탈로그에 없거나, 어떤 배포에도 없다). 또는 `?deployment=` 가 그 에이전트를 띄우지 않는 배포를 가리킨다. |
| `409` | `RT_010` | 둘 이상의 배포가 그 에이전트를 띄우는데 요청이 배포를 지목하지 않았다. `details.deployments` 가 그 배포들을 적는다. `?deployment=<id>` (CLI: `--deployment`) 를 보낸다. 배포가 하나면 선택자는 선택이다. |
| `503` | `RT_009` | 배포돼 있지만 준비된 레플리카가 없다 (retryable). |
| `400` | `VAL_001` · `VAL_002` | `invoke` 만: 에이전트의 Control API 가 본문을 거절했다 (닫힌 집합에서 복원 — 문구는 에이전트가 아니라 runtime 의 것이다). |
| [에러](#에러) 규칙 | `RT_002` · `NET_*` | `invoke` 만: 에이전트의 Control API 가 그 밖의 방식으로 거절했거나 닿지 않았다. 16 KiB 를 넘는 거절 본문은 복원하지 않고 `RT_002` 다. `stream` 에서는 마지막 `error` 이벤트다. |

이 라우트에는 운영자 토큰만 닿는다 — 에이전트 신원도, 강제 지점 토큰도 아니다. 진행 중 direct 태스크는
[`POST /v1/runs/{run_id}/cancel`](#post-v1runsrun_idcancel) 로 취소한다. 실행 도중 취소할 수 있는 것은
`stream` 호출자뿐이다 — `invoke` 호출자는 run id 를 응답에서야 안다. `invoke` 의 CLI 대응은
`aaestro agent-invoke` 다. control plane 은 `direct task completed` 를 `graph="direct"`, `run_id`,
`task_id`, `agent`, `status`, 토큰 수, `duration_ms` 와 함께 남긴다 — 입력 · 출력은 싣지 않는다.

## 권한 레지스트리

에이전트가 도는 동안 바뀌는 권한은 **에이전트 컨테이너 밖에서, 요청마다** 판정한다 — 에이전트는
자기 컨테이너 안에서 모든 권한을 가질 수 있으므로, 거기서 하는 검사는 편의일 뿐 경계가 아니다.
레지스트리는 그 판정을 내리는 곳이고, 강제 지점(Memory Service, 이그레스 프록시, 피호출자의
A2A 서버)이 여기에 묻고 답을 캐시한다.

`orchestrator.access_store` 가 설정되면 열린다:

```yaml
orchestrator:
  access_store: ./var/access.db          # 신원·부여·회수 — 재시작을 넘어 남는다
  access_enforcer_token: ${ENFORCER}     # control_token 과 달라야 한다
  access_agent_url: http://control-plane:8700   # 에이전트 컨테이너에서 닿는 control plane 주소
  access_stewards: [01mahhb0e6ky6d72f9t5p2frj1]    # 부여할 수 있는 에이전트는 이들뿐
```

`access_store` 를 켜고 `access_enforcer_token` 없이 loopback 이 아닌 주소에 바인드하면 기동을
거부한다 (`CFG_001`) — control plane 토큰을 요구하는 것과 같은 이유다. `access_agent_url` 없이
`access_store` 만 켜도 기동을 거부한다 (`CFG_001`): 에이전트는 A2A 호출에서 자기가 누구인지
증명할 때 이 주소가 필요하고, 없으면 그래프의 모든 에이전트가 쥐는 서명 키로 되돌아가야 한다.

**레지스트리가 없으면 A2A 는 토큰 모드다 — 개발 · 단일 신뢰 영역 전용.** 배포는 그래프의 모든
에이전트에 같은 서명 키 하나를 주므로 누구든 다른 에이전트 이름으로 토큰을 만들 수 있다. 그래서
호출자와 피호출자가 모두 에이전트 노드인 연결이 있는 그래프는 control plane 이
`AAESTRO_ALLOW_A2A_TOKEN_MODE=1` 로 떠 있을 때만 레지스트리 없이 배포되고, 아니면 컨테이너를 하나도
띄우기 전에 거절한다 (`CFG_001`, `details.setting` 이 그 변수를 가리킨다). opt-in 이 있으면 지금처럼
배포하되 토큰 모드가 peer 사칭을 막지 못한다는 경고를 남기고, 그 opt-in 을 에이전트에도 넘긴다.
agentd 도 기동 때 같은 변수를 본다: 레지스트리 없이 A2A 서명 키만 있고 opt-in 이 없으면 기동을
거부한다 (`CFG_001`). opt-in 은 control plane 자신에게 있을 때만 넘긴다 — 레지스트리도 opt-in 도 없는
control plane 이 재부착한 배포 (예: 레지스트리 모드로 배포한 것) 는 서명 키만 받고 opt-in 은 받지
못하므로 다음 컨테이너 재시작이 거절된다. 이때 control plane 이 그래프와 에이전트를 밝힌 경고를 남긴다.
`1` · `true` · `0` · `false` 밖의 값은 거절한다. 레지스트리 모드에는 opt-in 이 필요 없다.
`AAESTRO_*` 이름은 프레임워크의 것이라 매니페스트의 `spec.runtime.env_allowlist` 에 적을 수 없다
(매니페스트가 거절된다) — 그러지 않으면 control plane 의 서명 키나 opt-in 이 allowlist 를 타고
에이전트에 들어간다.

**에이전트는 이 주소로 자격을 보낸다.** 평문 `http` 는 에이전트와 프레임워크 서비스만 쓰는 사설
네트워크용이다 — Agent Control API, Memory Service 와 같은 신뢰 경계다. 에이전트 트래픽이 호스트를
넘거나 통제하지 않는 네트워크를 지나면 control plane 앞에서 TLS 를 종단하고 `https` 를 쓴다. 주소는
`http(s)://host[:port]` 만 받는다 — 자격·경로·쿼리가 들어 있으면 거부한다 (`CFG_001`).

**강제는 지점별로 차례차례 들어온다.** 메모리, A2A 호출, 프록시를 거친 이그레스는 지금 강제된다 —
레지스트리 모드의 Memory Service, 피호출자의 A2A 서버, 이그레스 프록시가 요청마다 묻는다
([메모리 강제](#메모리-강제), [A2A 강제](#a2a-강제), [이그레스 강제](#이그레스-강제) 참조). 프록시를
켜면 에이전트는 외부 경로 없는 네트워크에 있으므로 나가는 길은 프록시뿐이고, 원격 MCP 도구는 도구 하나씩
판정한다 ([원격 MCP 도구](#원격-mcp-도구) 참조).

### 호출자 셋, 자격 셋

토큰 하나로 묶으면 강제 지점이 운영자 권한을, 권한 에이전트가 모든 판정 조회 권한을 덤으로
갖는다. 그래서 각자 자기 자격으로 인증한다:

| 호출자 | 자격 | 라우트 |
|---|---|---|
| 운영자 | control plane 토큰 | 기록 조회, 회수, 기록 종료 |
| 권한 에이전트 | **자기 에이전트 신원** | 부여 |
| 모든 에이전트 (A2A) | **자기 에이전트 신원** | 호출 표, 받은 표 확인, 변경 알림 |
| 강제 지점 | `access_enforcer_token` | 판정, 신원, 변경 알림 |

### 에이전트 신원

배포는 에이전트마다 신원을 하나씩 발급해 `AAESTRO_ACCESS_CREDENTIAL` 로 주입한다. 레지스트리는
SHA-256 해시만 저장하며, 값은 어떤 API 응답에도 실리지 않는다. 신원은 control plane 재시작을
넘어 유지되고, 감독이 컨테이너를 교체하면 다시 주입되며, 배포를 해체하거나 되감는 순간 통하지
않게 된다. 요청 헤더에 실을 수 없는 신원 (latin-1 밖의 글자 · 제어 문자 · 양끝 공백) 이면 에이전트는 기동을
거부한다 (`CFG_001`, 설정 이름만 싣는다).

프레임워크 프로세스가 요청 헤더에 싣는 모든 자격이 같은 규칙이다: 메모리 토큰, 모델 provider 키, 직접 접속하는 MCP
서버의 `auth.token_env`, 임베딩 · 정리 키, 운영자 · 채널 토큰, 채널의 플랫폼 토큰. 보낼 수 없는 자격은 프로세스 기동
(CLI 는 명령 시작) 에서 설정 이름만 싣고 거절하고, 받아들인 자격은 latin-1 바이트로 나간다. Telegram 봇 토큰만 다르다 — 기동 규칙은 같지만 헤더가 아니라
URL 경로에 퍼센트 인코딩으로 실린다.

### 요청 판정 순서

위에서부터, 먼저 맞는 것이 이긴다:

1. 요청을 덮는 운영자 **회수**가 살아 있다 → `deny`
2. 에이전트 **선언**이 허용한다 → `allow`, `decided_by: "declaration"`
3. 요청을 덮는 **부여**가 살아 있다 → `allow`, `decided_by: <권한 에이전트>`
4. 그 밖 → `deny`, `decided_by: "default"`

따라서 회수는 선언과 부여를 모두 이긴다. 메모리에 `mode: "rw"` 로 회수하면 쓰기만 막고 읽기는
남는다.

2단계는 강제 지점이 갖춰진 자원 종류에만 적용된다 — 지금은 여섯 모두: `memory`, `a2a`, `egress`,
`mcp_tool`, `model`, `decision`. `a2a` 의 선언은 호출자가 **지금 배포된** 그래프의 `connections` 다. 저장소에 있어도 배포되지
않은 그래프는 아무것도 허용하지 않는다. `egress` 의 선언은 매니페스트의 `runtime.egress` 와
external MCP 서버 호스트다 — 실제로 해석 · 연결하는 ASCII 이름이라 `https://한글.example` 은 `xn--bj0bj06e.example`,
전각 `https://ｅvil.example` 은 `evil.example` 로 판정한다 (#1249). 해석기가 주소로 읽는 호스트는 표준형으로 판정한다 — `https://1572395042` 는
`93.184.216.34` 다 (#1312). `model`(provider 이름 — `anthropic`, `openai-compat`) 의 선언은
매니페스트 `spec.model` 의 provider (fallback 포함) 뿐이고, `runtime.egress` 는 그것을 선언하지 않는다 (#399).
`decision`(설정 `decision.providers` 의 결정 provider 이름 — `jev`) 의 선언은 매니페스트
`spec.decision.provider` 뿐이고, `runtime.egress` 는 그것을 선언하지 않는다 (#740). `mcp_tool`(`server/tool`) 의 선언은 매니페스트가 선언한 원격 서버의
모든 도구, `allowed_tools` 를 적었으면 그 목록이다. 종류별 선언 판정은 그것을
쓰는 강제 지점과 함께 연결되므로, 선언과 강제가 따로 놀 수 없다. 그 전까지는 해당 종류에서 선언이
아무것도 허용하지 않고, 부여가 없는 요청은 `decided_by: "default"` 로 `deny` 된다.

선언은 판정마다 읽으므로 바뀌면 재시작 없이 반영된다. 레지스트리는 에이전트 매니페스트·그룹
파일·그래프 파일(그래프의 `connections` 가 A2A 선언이라 연결 회수도 즉시 보인다)을 지켜보다가 바뀌면 버전을 올려 강제 지점이 캐시한 판정을 버리게 한다. 기동할 때도 한 번
올린다 — 멈춘 동안 무엇이 바뀌었는지 알 수 없기 때문이다.

### 확장 상한

권한 에이전트는 운영자가 그 에이전트의 그룹이나 `global` 에 선언한 **상한** 안에서만 권한을
넓힐 수 있다. 제한하는 것은 레지스트리다 — 권한 에이전트가 처리하는 요청은 untrusted input
이므로, 한계를 그 판단에 맡기지 않는다.

```yaml
# groups/research.yaml
spec:
  access:
    ceiling:
      max_ttl_s: 3600                                   # 모든 부여는 늦어도 이만큼 뒤에 만료
      memory:
        - {space: "group:research:knowledge", mode: ro}
      egress: [api.search.example.com]
      mcp_tool: []
      a2a: []
```

상한이 없는 그룹은 확장도 없다. 그룹 상한과 `global` 이 같은 요청을 함께 덮으면 더 작은
`max_ttl_s` 가 적용된다. 메모리 space 는 명시적인 영구 space id(`local|group|global:<소유자>:<별칭>`)
여야 하고, 어떤 대상도 비어 있거나 와일드카드를 담을 수 없다. 상한 변경은 선언 변경이며, 권한
에이전트는 자기 상한을 바꾸지 못한다.

### `POST /v1/access/grants` — 권한 에이전트

```bash
curl -X POST -H "Authorization: Bearer $AAESTRO_ACCESS_CREDENTIAL" \
  -H 'content-type: application/json' \
  -d '{"agent": "researcher", "kind": "egress", "target": "api.search.example.com",
       "ttl_s": 600, "reason": "fetch sources for run r-12", "requested_by": "researcher"}' \
  http://127.0.0.1:8700/v1/access/grants
```

`kind` 는 `memory`, `egress`, `mcp_tool`, `a2a`, `model`, `decision` 중 하나다 (`model` · `decision` 은 운영자가
회수할 수 있고, 어떤 상한에도 없으므로 권한 에이전트의 두 종류 부여는 언제나 `403 ACC_003` 이다). `mode`(`ro`/`rw`)는 메모리에는 필수,
나머지에는 없어야 한다. 종류에 맞지 않는 mode 는 회수·판정을 포함한 모든 권한 라우트에서 `400`
(`VAL_002`) 이다. `201` 로 기록을 돌려준다 (운영자 에이전트 대상일 때 — 사용자 에이전트는
[아래](#사용자-에이전트에-주는-부여는-승인을-기다린다) 참조):

```json
{
  "rule_id": "rule-7c1e0a9b2d3f4e5a", "agent": "researcher", "kind": "egress",
  "target": "api.search.example.com", "mode": null, "effect": "allow",
  "decided_by": "permission-agent", "requested_by": "researcher",
  "reason": "fetch sources for run r-12",
  "created_at": 1789381200.0, "expires_at": 1789381800.0, "lifted_at": null
}
```

거절은 `403` + `ACC_003` 이며 로그와 계측(`aaestro_access_grants_total{op="refuse"}`)에 남는다.
호출자가 `access_stewards` 에 없을 때, 자기 자신에게 부여할 때, 메모리 권한에 mode 를 빠뜨렸을
때, 상한이나 `max_ttl_s` 를 넘을 때, 운영자가 회수한 것을 요청할 때 (회수를 되돌리는
것은 운영자뿐이다), 대상 에이전트가 부를 수 없는 메모리 space 를 적었을 때 거절한다 — 자기 것
(`local:<에이전트>:…`) · 소속 그룹 (`group:<그룹>:…`) · 전역 (`global:global:…`) 밖의 space 는 부를
[참조](#메모리-space-참조) 가 없으므로 상한에 적혀 있어도 거절한다. 회수는 어떤 메모리 대상이든 받는다. 이 라우트에 닿는 청중의 자격이 없는 호출자 (모르거나 폐기된 신원, enforcer 토큰) 는
라우팅 전에 [인증](#인증) 의 `401` 로 거절하고, 없는 에이전트는 `404` 다. 권한
에이전트가 아닌 호출자는 **본문을 읽기 전에** 거절하므로 무엇을 보내든 `ACC_003` 이고, 거절은
여전히 로그와 계측에 남는다 — 자원 종류를 적은 본문을 읽지 않으므로 `resource="unknown"` 이다.

#### 사용자 에이전트에 주는 부여는 승인을 기다린다

대상이 **사용자 에이전트** (일반 사용자가 소유한 에이전트, #1183) 인 넓히기 부여는 상한 검사를 지나도
(넘으면 `ACC_003`) 바로 적용되지 않는다. 대기 기록 (`effect: "pending"`) 으로 저장하고 `202` 와 같은 rule
모양으로 답한다. 대기 기록은 어떤 판정에도 쓰이지 않는다. 같은 (agent, kind, target, mode) 의 살아 있는
대기가 있으면 새로 만들지 않고 그것을 돌려준다. 대기의 `expires_at` 은 요청 TTL 의 끝이고, 승인할 수 있는
기간은 그것과 `access.ask_timeout_s` 중 먼저 끝나는 쪽까지다. 운영자 에이전트 대상은 그대로 `201` · 즉시
허용이다. 이때 권한 에이전트의 태스크 출력은 `granted: false, pending: true` 다. 운영자는
`POST /v1/access/rules/{rule_id}/approve` 로 승인하고 `DELETE /v1/access/rules/{rule_id}` 로 거절한다.
대기 기록은 에이전트의 운영자 화면 (아래 `GET` 권한 조회) 의 `rules` 에 `effect: "pending"` 으로 보인다. 사용자 에이전트의
`global:` 메모리 space 는 부여하지 않는다 (`ACC_003` — 판정이 늘 거부한다).

### 권한 에이전트

작업 에이전트는 부여 경로를 부르지 않는다. A2A 로 **권한 에이전트**에게 요청하고, 권한 에이전트가
자기 신원으로 그 경로를 부른다. 참조 구현은 `agents/01mahhb0e6ky6d72f9t5p2frj1`
(`aaestro.access.steward:PermissionAgent`) 이고 `graphs/01mahhb0en79wdega0wggbks4p.yaml` 로 배포한다. 규칙만으로
결정하며 매니페스트에 선언된 모델을 부르지 않는다 — 요청 문구로 무엇을 넘기도록 설득할 수 없다.
어느 쪽이든 상한은 레지스트리가 강제한다.

배선:

- `orchestrator.access_stewards` 에 올린다. 모든 에이전트는 목록의 권한 에이전트를 부를 수 있다:
  권한 에이전트는 모든 호출자의 선언에서 허용된 `a2a` 대상이고, 레지스트리가 설정되어 있으면
  runtime 이 떠 있는 권한 에이전트를 모든 에이전트의 peer 에 넣는다.
- **요청할 에이전트의 그래프보다 `permissions` 를 먼저 배포한다.** 에이전트는 기동할 때 peer 를
  받는다. 권한 에이전트가 뜨기 전에 기동한 에이전트는 재배포할 때까지 권한 에이전트에 닿는 길이
  없다.

태스크 입력은 요청 자체이거나 `{"request": "<같은 요청의 JSON 문자열>"}` 이다 — `ask_peer` 가
보내는 모양이다:

```json
{"kind": "memory", "target": "global:global:org", "mode": "rw", "ttl_s": 300,
 "reason": "record the findings of run r-12"}
```

모르는 필드는 거절하고, `agent` 필드는 없다: 부여는 언제나 피호출자 A2A 서버가 티켓으로 확인한
호출자에게 간다 — 다른 에이전트를 대신해 요청할 수 없다. 확인된 호출자가 없는 태스크(직접 요청,
그래프 노드)는 레지스트리에 묻지 않고 거절한다. 부여되면 이렇게 답한다:

```json
{"granted": true, "rule_id": "rule-7c1e0a9b2d3f4e5a", "kind": "memory",
 "target": "global:global:org", "mode": "rw", "expires_at": 1789381500.0}
```

실패는 호출자에게 `A2A_003` 으로 가고, 권한 에이전트의 에러가 `details.peer_error` 에 실린다:

| `peer_error.code` | 언제 | 재시도 |
|---|---|---|
| `ACC_003` | 레지스트리가 거절했다 — 레지스트리의 코드는 `details.registry_code` 에 | 아니오 |
| `VAL_002` | 확장 요청의 모양이 맞지 않는다 | 아니오 |
| `ACC_002` | 레지스트리에 닿지 않았다 | 예 |

같은 task id 를 다시 보내면 부여를 두 번 기록하지 않고 첫 답을 돌려준다. `ACC_002` 답은 기억하지
않으므로 재시도는 다시 묻는다. 권한 에이전트를 멈추면 새 부여만 멈춘다 — 이미 준 부여는 만료까지
유효하고, 운영자 회수도 그대로 동작한다.

**부여받은 메모리 space 부르기.** 부여는 space id 를 대상으로 하고, 에이전트는 선언한 space 와 같이
[참조](#메모리-space-참조) 로 부른다 — `global:global:org` 를 부여받았으면 Memory Service 요청에
`{"space": "global::org"}` 이고, Memory Service 는 다른 space 와 똑같이 판정한다. 소유자는 신원이 정하므로
자기 · 소속 그룹 · 전역의 space 만 부를 수 있다: 다른 그룹 · 다른 에이전트의 space 부여는
요청할 때 거절한다 (`ACC_003`).

### `POST /v1/access/decisions` — 강제 지점

```json
{"credential": "<강제 지점에 제시된 신원>",
 "kind": "egress", "target": "api.search.example.com"}
```

```json
{"agent": "researcher", "decision": "allow", "decided_by": "permission-agent", "version": 42,
 "valid_until": 1789381800.0}
```

`valid_until` 은 이 판정의 근거가 된 기록 중 가장 이른 만료 시각이며, 없으면 `null` 이다. 만료는
레지스트리 버전을 올리지 않으므로, 강제 지점은 `valid_until` 이 지난 캐시 판정을 쓰면 안 된다 —
레지스트리에 닿지 않는 동안에도 자기 시계로 알 수 있다. 메모리 판정에는 `mode` 가 필요하다.

`decision` 은 `allow` · `deny` · `ask` 다 (#1071). `ask` 는 허용된 대상이지만 운영자가 호출마다 사람의
승인을 요구한 것이다 (`POST /v1/access/asks`). 회수가 여전히 이기고, 허용되지 않은 대상은 ask 지정이
있어도 `deny` 다. 강제 모드에서 호출을 통과시키는 것은 `allow` 뿐이다. 이그레스 프록시는 `ask` 를 거절하지 않고 호출 (원격
MCP `tools/call`, MCP 서버 호스트의 `egress` 판정, CONNECT 목적지) 을 **붙잡는다** — `POST /v1/access/pending`
으로 기록하고 결정을 기다린다 (#1073). 승인이면 upstream 으로 그대로 보낸다. 반려 · 만료 · 붙잡는 동안 레지스트리에
닿지 못해 결정을 얻지 못한 경우는 보내지 않고 `403` `ACC_001` 이다. 붙잡은 호출을 기록하지 못하면 `503` `ACC_002` 다.
id 있는 MCP JSON-RPC 요청 하나 (MCP 서버 호스트의 `egress` 거절 포함) 는 HTTP `200` + JSON-RPC 오류 `-32001` 로
답하고 메시지가 `ACC_001` (또는 `ACC_002`) 로 시작하며 `error.data` 가 typed 에러 객체 ([에러](#에러) 의 `error` 필드, `details` 는 비어 있다) 다 — HTTP 상태만으로 판단하지 않는다. `403` · `503` 은 CONNECT 와
알림 · batch · GET 의 HTTP 오류 본문에 해당한다. 메시지는 고정 문구에 운영자 reason 이 있으면 `(reason: …)` 를
더한 것이다. reason 은 단일 요청의 JSON-RPC 오류 경로에서만 신뢰하지 않는 글로 모델에 tool 실패 본문으로 닿고,
batch · 알림은 HTTP 오류 본문이라 모델에 닿지 않는다. 기록만 하는 모드의 이그레스 프록시는
거부와 같이 기록만 하고 통과시킨다. `ask` 판정은 거부와 같이 캐시된다.

붙잡기의 한계: 프록시를 거치는 원격 MCP 서버의 도구 상한 (에이전트 쪽) 은 `max(60초, access.ask_timeout_s + 30초)`
다 (agentd 가 컨테이너 기동 때 `AAESTRO_ACCESS_ASK_TIMEOUT_S` 로 받는다 — `access.ask_timeout_s` 를 늘려도 떠 있거나
재부착된 에이전트는 옛 상한을 계속 써 승인된 호출이 `TO_002` 로 끝날 수 있으니 영향받는 에이전트를 재배포한다.
줄이는 것은 무해하다. 이 키를 읽지 않는 옛 agentd 이미지는 다시 구워 재배포한다). 태스크 마감 (`config.timeout_s`, 기본 300초) 은 늘리지
않으므로 마감이 붙잡기보다 짧으면 태스크가 `TO_001` 로 끝난다. CONNECT 로 나가는 그 밖의 도구 (스킬 코드의 외부
HTTPS) 는 붙잡힌 동안 skill tool timeout 이나 HTTP 클라이언트의 connect timeout (httpx 기본 5초) 이 먼저 끊을 수
있다. MCP 서버 호스트 자체가 `ask` 면 그 서버로 가는 모든 요청 (`initialize` · `tools/list` 포함) 이 각각 붙잡힌다.
지원하지 않는 구성이다 — 기동 상한이 모두 붙잡기 (`access.ask_timeout_s`, 기본 300초) 보다 짧아서
(배포 Ready 대기 `orchestrator.deployment_ready_timeout_s` 60초 · health 기동 유예 `runtime.health_check.startup_grace_s`
45초 · 이미지 healthcheck start-period · MCP 기동 상한 15초) 기동이 `MCP_001` · 배포 롤백 · 재시작 루프 중 하나로
끝날 수 있다. 원격 MCP 서버에는 `ask` 를 호스트가 아니라 도구 (`mcp_tool`) 단위로 건다.
batch 에서 하나라도 거부되면 아무것도 보내지 않고 나머지 대기를 끝낸다 — 그 보류 기록은 마감까지 운영자 목록에 남는다.

`credential` 은 여기와 `POST /v1/access/identities` · `POST /v1/access/runs` 에서 1–512자다. 강제
지점 (이그레스 프록시 · Memory Service) 은 그보다 긴 자격을 레지스트리에 묻지 않고 자격이 없는 요청과
같이 거절한다 (407 / 401, #775).

`target` 은 1–512자이고 유니코드 공백과 제어 · 서식 문자 (범주 C* — C0 · DEL · C1 · bidi 제어 · 사설 영역 · 미할당 · 짝 없는 surrogate) 가 없어야 한다 — 규칙은
`target_is_valid` (`core/identifiers.py`, `access.model` 이 다시 내보낸다) 하나이고 레지스트리 요청 모델 · 확장 요청 ·
상한 선언 · 강제 지점이 같이 쓴다. 이 규칙을 어긴 CONNECT
목적지나 원격 MCP `tools/call` 의 도구 이름은 레지스트리에 묻지 않고 `400` (`VAL_002`) 으로 거절한다 (#790).

run scope 대상 (`run:<run_id>:<alias>`, #608) 은 선언 파일이 아니라 run 기록으로 판정한다: run 이
시작할 때의 그래프에서 에이전트가 노드였고 그 그래프가 `alias` 를 선언했으면 허용한다 — run 이 진행
중이거나 drain 중이면 `rw`, 끝났으면 `ro`. 모르는 run · `direct-` run · 노드가 아닌 에이전트 · 다른
그래프로 배포된 신원은 거부한다. run 의 시작 · 종료가 레지스트리 버전을 올려 캐시된 판정이 버려진다.

모르거나 폐기된 신원은 에러가 아니다: `200` 에
`{"agent": null, "decision": "deny", "decided_by": "unknown-identity"}` 로 답해, 강제 지점이 다른
답과 똑같이 거부를 캐시할 수 있게 한다.

### `POST /v1/access/identities` — 강제 지점

```json
{"credential": "<강제 지점에 제시된 신원>"}
```

```json
{"agent": "researcher", "deployment_id": "01jfz6k8q3m9v2x7c4t5r8n0wd", "version": 42}
```

판정을 묻기 전에 이름을 해석해야 하는 강제 지점이 먼저 누가 묻는지 알아낸다 — Memory Service 는
에이전트의 신원으로 space 참조를 space id 로 바꾼다. 모르거나 폐기된 신원은 `200` 에 `"agent": null`, `"deployment_id": null` 이며,
거부와 똑같이 캐시할 수 있다.

`deployment_id` 는 그 신원을 발급한 배포이고, `sidecars` 는 그 에이전트의 MCP 서버마다 사이드카 호스트를
배포 저장소의 이름 표에서 읽어 맵으로 준다. 이그레스 프록시는 `sidecars` 로 사이드카 주소를 정하고, MCP 세션을
이 배포에 봉인한다: 한 배포의 신원으로 연 세션 id 는 다른 배포의 신원으로는 거절된다. `sidecars` 키는 있는데 그
서버가 없으면 프록시는 거절하고 WARN 을 남긴다. `sidecars` 키 자체가 없으면 옛 레지스트리다 — 프록시는 그때
`deployment_id` 로 #889 이전 이름 (`aaestro-<deployment>-<agent>--mcp-<server>`) 을 계산하고, 그 키도 없으면 배포 id
도입 전 이름 (`aaestro-<agent>--mcp-<server>`) 으로 찾으며 로그를 남긴다. 살아 있는 에이전트의
`deployment_id` 가 `null` 이면 거절한다. **control
plane (레지스트리) 을 먼저 업그레이드하고** 프록시를 그 뒤에 올린다. 프록시를 올리기 전에는 사이드카를 가진 배포를 새로 만들거나 재배포하지 않는다 — 새 control plane 이 띄운 사이드카는 해시 이름뿐이라 옛 프록시 (프록시 없는 배포는 옛 agentd 이미지) 가 그 주소를 계산하지 못한다. 커스텀 이미지는 새 base 로 다시 굽는다.

### `POST /v1/access/runs` — 강제 지점

```json
{"credential": "<강제 지점에 제시된 신원>", "run_id": "run-1"}
```

```json
{"agent": "planner", "node": true, "spaces": {"scratch": "memorysets/run-scratch@0.2.0"},
 "inherited": [{"run_id": "run-0", "alias": "scratch"}], "version": 42}
```

이 신원이 그 run 의 노드인지와, run 시작 때 남긴 스냅샷 (#608) 의 run scope space 를 답한다 — Memory
Service 가 이것으로 run space 후보를 만든다 (#609). 권한이 아니다: space 마다 여전히
`POST /v1/access/decisions` 로 판정하므로 회수된 run space 는 계속 거부된다. 모르는 run · `direct-` run ·
노드가 아닌 에이전트 · 다른 그래프로 배포된 신원 · 모르거나 폐기된 신원은 모두 `200` 에 `"node": false`
와 빈 `spaces` (`"inherited": []` 포함) 이며, 거부와 똑같이 캐시할 수 있다. `run_id` 는 식별자 규칙을 따른다
(`VAL_002`).

`inherited` 는 `inherit_run_memory` 로 만든 fork run 의 노드에게만 실린다: 이어받은 space 마다 원본 run 과 별칭
한 항목이고, Memory Service 가 이것을 `run:<원본 run>:<별칭>` 으로 후보에 올린다 — 다른 space 처럼 판정하되
읽기 전용이다 (쓰기 요청도 `ro` 로 묻고, 쓰면 `MEM_001`). 그 밖에는 `[]` 다.

### `GET /v1/access/changes?after=<version>&wait_s=<seconds>` — 강제 지점 또는 에이전트

긴 폴링. 레지스트리 버전이 `after` 를 넘는 즉시, 또는 `wait_s`(최대 30)가 지나면
`{"version": N}` 으로 답한다. 부여·회수·물어보기·기록 종료와 배포 해체(그 신원이 통하지 않게 된다)는 모두
버전을 올리며, 강제 지점은 새 버전을 보면 캐시를 버린다. bearer 는 `access_enforcer_token` 또는 살아
있는 에이전트 신원이다 — 피호출자가 캐시한 A2A 판정을 버리려고 따라오며, 알림에는 버전 번호뿐이다.

### `GET /v1/access/agents/{name}` — 운영자

운영자가 한 에이전트의 권한을 좁히는 데 필요한 것 전부를 한 응답으로 — [권한 탭](ui.md)이 보여 주는
것이 이것이다:

```json
{
  "agent": "researcher",
  "version": 42,
  "rules": [
    {"rule_id": "rule-7c1e0a9b2d3f4e5a", "agent": "researcher", "kind": "memory",
     "target": "local:researcher:longterm", "mode": "rw", "effect": "deny",
     "decided_by": "operator", "requested_by": "", "reason": "incident 311",
     "created_at": 1789381200.0, "expires_at": null, "lifted_at": null}
  ],
  "declared": [
    {"kind": "memory", "target": "local:researcher:longterm", "mode": "rw"},
    {"kind": "memory", "target": "global:global:org", "mode": "ro"},
    {"kind": "a2a", "target": "planner", "mode": null},
    {"kind": "model", "target": "anthropic", "mode": null},
    {"kind": "mcp_tool", "target": "corp/*", "mode": null}
  ],
  "ceilings": [
    {"group": "research", "max_ttl_s": 3600, "memory": [], "egress": ["api.search.example.com"],
     "mcp_tool": [], "a2a": []}
  ],
  "denials": [
    {"kind": "memory", "target": "local:researcher:longterm", "mode": "rw",
     "decided_by": "operator", "at": 1789381260.0}
  ]
}
```

- `rules` — 기록 전부, 살아 있는 것·만료된 것·종료된 것. 기록은 지워지지 않으므로 누가 무엇을 왜
  결정했는지의 이력이다. `requested_by` 는 운영자 회수에서는 비어 있고, 부여에는 요청한 에이전트가
  실린다. `effect: "pending"` 인 기록에는 `approve_until` (epoch 초, `GET /v1/access/pending-grants` 와 같은
  값) 도 실린다 — 그 뒤에는 승인할 수 없다.
- `declared` — 강제 지점이 갖춰진 종류마다, 선언이 오늘 이 에이전트에게 주는 것. 판정이 읽는 그
  선언에서 만들므로 목록과 2단계 허용이 어긋나지 않는다. 사용자 에이전트에서는 판정이 늘 거부하는 `global:`
  메모리 space 를 싣지 않는다 (#1183). `ceilings` 도 사용자 에이전트의 상한에서 `global:` 메모리 space 를 뺀다 —
  나머지 상한 항목은 남는다. `server/*` 는 `allowed_tools` 없는 원격 MCP
  서버의 모든 도구를 뜻하는 표시이고 회수 대상이 아니다 — `server/tool` 이나 그 서버의 호스트를
  회수한다.
- `ceilings` — 소속 그룹과 `global` 의 확장 상한을, 선언한 그룹 이름과 함께. 상한은 정규화된 대상과
  적힌 그대로 비교하므로 정규형이 아닌 `egress` 항목 (`api.example:443`, `API.example`, `2001:DB8::1`, 비ASCII 이름) 은
  아무것도 덮지 않는다. 그때 `egress_connects_to` (항목 → 대신 적을 이름, `host[:port]` 로 읽히지 않으면 `null`) 도
  실린다 (#1303).
- `denials` — 레지스트리가 이 에이전트에게 내린 최근 거부 50건, 새것부터. control plane 의 메모리에만
  있어 재시작하면 비어 있다. 강제 지점이 캐시로 답한 거부는 여기 오지 않는다.

### `POST /v1/access/revocations` — 운영자

```json
{"agent": "researcher", "kind": "memory", "target": "group:research:knowledge",
 "mode": "rw", "reason": "incident 311", "expires_in_s": 3600}
```

`201` 로 `effect: "deny"`, `decided_by: "operator"` 인 기록을 돌려준다. `expires_in_s` 는
선택이며, 없으면 종료할 때까지 유지된다.

`egress` 대상은 판정이 쓰는 이름으로 저장된다: `:443` 과 빈 포트 (`host:`) 를 떼고 비ASCII 호스트는 ASCII (`xn--…`) 형태가 된다.
물어보기와 부여도 같다. 해석기가 주소로 읽는 호스트는 표준형이 된다 (`1572395042` · `0x5db8d822` → `93.184.216.34`,
`2001:db8:0:0::1` → `2001:db8::1`). IPv4 매핑 주소는 안쪽 IPv4 가 되고 (`::ffff:93.184.216.34` → `93.184.216.34`),
링크 로컬이 아닌 주소의 zone 은 뗀다. `host[:port]` 로 읽히지 않는 대상 (`evil.example::`, `evil.example:https`,
`evil.example/path`) 과 끝 점이 붙은 숫자 주소 (`93.184.216.34.` — 해석기가 이름으로 묻는다) 는 `400` (`VAL_002`, 값은 싣지 않는다) 이고 아무것도 기록하지 않는다 — 어떤 판정과도 맞을 수 없다
(#1312). 포트가 있는 IPv6 주소는 대괄호로 저장하고 표시하며 (`[2001:db8::1]:8443`, 443 은 대괄호 없이), 포트는
ASCII 숫자만 받는다. `declared` 나 로그에 보이는 대상은 그대로 다시 보낼 수 있다.

이 변경들 전에 기록한 규칙은 고쳐 쓰지 않는다. #1249 전에 비ASCII 호스트로 적은 규칙과, #1312 전에 주소를 표준형이 아닌 숫자
표기 (`1572395042`) · 압축하지 않은 IPv6 · IPv4 매핑 주소 · zone 이 붙은 주소 · 포트가 붙은 IPv6 (`2001:db8::1:8443`) 로 적은 규칙은 더는
맞지 않는다 — **그런 옛 회수는 더 막지 못하므로 다시 기록한다**. 확장 상한의 `egress` 항목은 적힌 그대로 비교하므로 ASCII 형태로, 주소는 표준형으로 (포트가 붙은 IPv6 는 `[2001:db8::1]:8443`), `:443` 이나
끝 콜론 없이 적는다.

### `POST /v1/access/asks` — 운영자

```json
{"agent": "researcher", "kind": "mcp_tool", "target": "mail/send", "reason": "review outgoing mail",
 "expires_in_s": 3600}
```

허용된 대상을 "사람의 승인이 필요" 로 지정한다 (#1071) — 다음 요청부터 판정이 `ask` 가 되고 재배포는
없다. 본문 · 자격 · 기록은 회수와 같다 — `201` 로 `effect: "ask"`, `decided_by: "operator"` 인 기록을
돌려준다. `mcp_tool` · `egress` 만 지정할 수 있고 그 밖의 종류는 `400` (`VAL_002`) 이다. 해제는
`DELETE /v1/access/rules/{rule_id}` 다.

### `POST /v1/access/pending` — 강제 지점

```json
{"agent": "researcher", "kind": "mcp_tool", "target": "mail/send",
 "summary": "to: ops@example.com, subject: weekly report"}
```

판정이 `ask` 라 강제 지점이 붙잡은 호출을 기록한다 (#1072). `201` 로 붙잡힌 호출을 돌려준다:
`pending_id` (레지스트리가 발급), `agent`, `kind`, `target`, `summary`, `created_at`,
`deadline`, `status: "pending"` 과 빈 `decided_by` · `decided_at` · `reason`. 마감은 `created_at` 에
레지스트리 설정 `access.ask_timeout_s` (기본 300) 를 더한 것이고 호출자가 고르지 않는다. `mcp_tool` ·
`egress` 만 붙잡을 수 있다 (`400` `VAL_002`). `summary` 는 신뢰하지 않는 글이다 — 레지스트리가 비밀값으로
보이는 값을 가리고 1000자로 자르며 로그에 싣지 않는다. run id 필드는 없다 (#1173): `claimed_run_id` 를 실은 본문은
`400` `VAL_002` 이므로 이그레스 프록시와 control plane 을 같은 버전으로 올린다. `claimed_task_id` (선택) 는 agentd 가
주장한 태스크 id 다 (#1074) — 승인 기억의 열쇠이고 마찬가지로 인증되지 않았다. `claimed_caller` (선택) 는
agentd 가 주장한 그 태스크의 A2A 호출자이고 Control API 로 온 태스크면 `null` 이다 — 태스크의 키는 (호출자,
태스크 id) 라 다른 호출자의 같은 id 는 다른 태스크다. agentd 는 둘을 메시지별 헤더 `X-Aaestro-Task` 로 프록시의
MCP 종단에만 싣는다 (MCP 서버에 직접 보내지 않는다) — 값은 UTF-8 JSON 배열 `[caller, task_id]` 의 패딩 없는
base64url 이다 (태스크 id 는 출력 가능한 유니코드면 된다). 프록시는 upstream 으로 넘기지 않고, 2048자를 넘거나 ·
엄격한 base64url 이 아니거나 · UTF-8 JSON 이 아니거나 · 길이 2 배열이 아니거나 · 식별자 규칙을 어기는 헤더는 태스크가
없는 것으로 본다 (거절하지 않고 값은 로그에 싣지 않는다). 같은 `agent` · `kind` · `target` · `claimed_caller` ·
`claimed_task_id` 에 `remember: "task"` 로 결정한 승인이 `access.ask_remember_s` (기본 600) 안에
있으면 레지스트리는 붙잡지 않는다: 이미 `approved` 인 호출 (`decided_by: "system:remembered"`, 로그
`access ask remembered` 의 `remembered_pending_id` 에 원래 id) 을 새로 기록해 돌려주고, 강제 지점은 호출을
바로 보낸다. 식별자는 평소 규칙을 따르고 틀리면 값 없이 `400` (`VAL_002`) 이다.

### `POST /v1/access/pending/wait` — 강제 지점

```json
{"pending_id": "8c1e…", "wait_s": 25}
```

긴 폴링이다: 결정되면, 마감이 지나면 (그때는 `expired`, `decided_by: "system:timeout"`), 또는 `wait_s`
(양수, 30 이하) 가 지나면 (아직 `pending`) 붙잡힌 호출로 답한다. 경로가 고정이도록 id 는 본문에 싣는다.
없는 id 는 `404` (`NF_001`).

### `GET /v1/access/pending` — 운영자

결정을 기다리는 호출 (`status: "pending"`) 만 오래된 순으로 `{"pending": [...]}` 에 싣는다. 마감이 지난
호출은 목록을 읽기 전에 `expired` 가 되어 빠지고, 결정된 호출도 싣지 않는다 — 주기 태스크는 없고, 목록 ·
결정 · 대기가 게으르게 만료시킨다.

### `GET /v1/access/pending-grants` — 운영자

운영자의 결정을 기다리는 부여 (#1207) 를 `{"pending_grants": [...]}` 로 돌려준다: rule 모양에 `approve_until`
(epoch 초 — 요청의 `expires_at` 과 `created_at + access.ask_timeout_s` 중 이른 쪽, 그 뒤 승인은 `409` `ACC_004`) 을
더했다. 살아 있는 대기만, 에이전트를 넘어 오래된 순이다. 승인은 `POST /v1/access/rules/{rule_id}/approve`,
거절은 `DELETE /v1/access/rules/{rule_id}`.

### `POST /v1/access/pending/{pending_id}/decisions` — 운영자

```json
{"verdict": "approve", "reason": "expected weekly mail", "remember": "task"}
```

붙잡힌 호출을 승인 · 거부한다 (`verdict`: `approve` | `deny`; `reason` 은 선택, 1000자 이하, 제어 문자
없음, 로그에 싣지 않음). `200` 으로 결정된 호출을 돌려준다 (`decided_by: "operator"`). `remember: "task"`
(승인만 — `deny` 와 함께면 `400` `VAL_002`) 는 승인을 기억한다: 이 결정 뒤 `access.ask_remember_s` (기본
600초) 동안 같은 에이전트 · 종류 · 대상 · 주장한 태스크 id 의 다음 보류는 묻지 않고 승인된다
(`POST /v1/access/pending` 참조). 태스크 id 가 없거나 · 다른 태스크이거나 · CONNECT 터널이거나 · 기간이 지난
호출은 다시 묻는다. 태스크 id 는 에이전트 컨테이너의 **주장** 이다 — 강제가 아니라 편의다: 위조한 컨테이너가
얻는 것은 같은 에이전트의 같은 대상 재호출뿐이고, 그것도 기간으로 묶인다. 대상을 다시 ask 로 지정하면 다시 지정하기 전에 붙잡힌 호출의 승인 기억은 쓰지 않는다. `remember: "always"` (승인만, #1075) 는
그 에이전트의 ask 규칙 중 붙잡힌 호출의 종류 · 대상에 걸리고 보류보다 늦지 않게 지정된 것을 해제한다 (보류 뒤에 지정된 ask 는 승인보다 먼저여도 남는다) (`DELETE /v1/access/rules/{rule_id}`
와 같다 — `lifted_at` 이 채워지고, 로그 `access ask lifted by approval` 에 `decided_by` · `pending_id` · 규칙 id
(`grant_id`) 가 남는다): 이후 호출은 붙잡지 않는다. 새 권한이 아니다 — 원래 허용되던 호출이 묻지 않고 지날
뿐이고, 회수 · 기본 거부는 그대로이며, 같은 대상을 다시 ask 로 지정하면 다시 붙잡는다. `mcp_tool` 과 upstream
`egress` 로 나뉘어 붙잡힌 원격 MCP 호출은 보류마다 따로 결정한다. 해제가 실패하면 승인은 기록된 채 오류가
돌아간다. 맞는 ask 가 여럿일 수 있으므로 그 에이전트의 규칙을 조회해 (`GET /v1/access/agents/{name}`) 보류보다 늦지 않게 지정된 맞는 ask 중 남은 것을 모두 `DELETE /v1/access/rules/{rule_id}` 로 해제한다. 더 새 ask 는 해제하지 않는다. 조건부 갱신이다 —
두 결정 중 하나만 이기고, 진 쪽은 이미 결정되거나 만료된 호출에 대한 결정과 같이 `409` (`ACC_004`) 다. 없는
id 는 `404` (`NF_001`). 결말마다 `aaestro_access_asks_total{resource, outcome}` 을 한 번 세고
`access ask decided` 를 남긴다.

### `POST /v1/access/rules/{rule_id}/approve` — 운영자

대기 중인 부여를 승인한다 (#1183, [위](#사용자-에이전트에-주는-부여는-승인을-기다린다) 참조). 본문 없음. `201` 로
새 허용 기록을 돌려준다 (rule 모양, `decided_by: "operator"`, 요청자 · 사유는 유지, `expires_at` 은 승인
시각 + 요청 TTL). 승인 시점에 상한 · TTL · 운영자 회수 · 메모리 space 를 부를 수 있는지를 다시 검사하며, 실패하면 `ACC_003` 이고 아무것도
부여하지 않는다 — `aaestro_access_grants_total{op="refuse"}` 에는 세지 않고 WARN `access grant refused`
(`decided_by: operator`) 만 남긴다. 없는 id 는 `404` (`NF_001`, `details.missing: "rule"`), 대기 뒤 대상 에이전트가 삭제됐으면 역시 `404` (`NF_001`,
`details.missing: "agent"` 와 `agent`). 살아 있는 대기가 아니면 (닫힘 · 만료 · 대기 기록이 아님 · 경쟁에서
짐) `409` (`ACC_004`) 다. 대기를 닫는 것과 허용 기록을 남기는 것은 같은 쓰기이고, 승인과 거절
(`DELETE /v1/access/rules/{rule_id}`) 이 겹치면 하나만 이긴다. `aaestro_access_grants_total` 은 대기를 만들 때가
아니라 여기서 `op="grant"` 로 센다.

### `DELETE /v1/access/rules/{rule_id}` — 운영자

회수 · 물어보기를 되돌리거나 대기 중인 부여를 거절하거나 부여를 일찍 끝낸다. 이미 닫힌 (승인 · 거절됐거나
동시 결정에 진) 대기 기록을 거절하면 `409` (`ACC_004`) 다 — 승인이 이겼다면 허용 기록이 남아 있다는 것을
운영자가 알아야 한다. 다른 종류의 기록은 지금처럼 멱등이다. 기록은 `lifted_at` 이 채워진 채 남는다. 없는 id 는 `404`
(`NF_001`).

### 메모리 강제

Memory Service 는 환경에 아래 둘이 **모두** 있으면 **레지스트리 모드**로 뜬다 (하나만 있으면
`CFG_001` 로 기동을 거부한다. 요청 헤더에 실을 수 없는 토큰 — latin-1 밖의 글자 · 제어 문자 · 양끝 공백 — 도 같고,
에러에는 설정 이름만 싣는다):

| 변수 | 값 |
|---|---|
| `AAESTRO_ACCESS_URL` | Memory Service 에서 닿는 control plane 주소 |
| `AAESTRO_ACCESS_ENFORCER_TOKEN` | control plane 의 `access_enforcer_token` |

레지스트리 모드에서는:

- **메모리 토큰을 발급하지 않는다.** 에이전트는 배포가 주입한 신원을 내민다. 레지스트리가 설정된
  control plane 은 그 신원을 `AAESTRO_MEMORY_TOKEN` 으로 넣으며, 정적 토큰으로 되돌아가지 않는다.
- **모든 요청을 판정한다.** 서비스는 에이전트의 신원과 현재 선언으로 [참조](#메모리-space-참조) 를 해석한 뒤 그 space id 에 대해
  `ro`(읽기·검색·latest) 또는 `rw`(append) 를 묻는다. 거부는 기존과 같은 `401` + `MEM_001` 이고
  감사 로그에 남는다.
- **회수는 떠 있는 에이전트의 다음 요청부터 적용된다.** `rw`→`ro` 강등도 같다 — 읽기는 계속되고
  쓰기는 멈춘다. 아무것도 재시작하지 않는다.
- **space 를 지정하지 않은 검색은 지금 허용되지 않은 space 를 건너뛴다** — 검색 전체를 실패시키지
  않는다. `GET /v1/spaces` 는 선언 · 상속 space 중 지금 허용된 것을 실제로 허용된 mode 와 함께 보여 준다.
- **신원은 Memory Service 재시작을 넘는다.** 신원은 control plane 에 있다.
- **신원 확인은 요청 본문을 읽기 전에 한다.** 인식되는 신원이 없으면 본문이 무엇이든 모든 라우트가
  같은 `401` + `MEM_001` 로 답한다. 예외로, 레지스트리가 판정하지 못한 신원 (닿지 않고 캐시도 없음) 은 `503` + `ACC_002` 다. 신원 없이 열린 라우트는 `GET /v1/health`(liveness 만) 뿐이고, API
  문서 경로는 열지 않는다. 없는 라우트(`404`)와 메서드(`405`)는 신원보다 먼저 답한다: `405` 는 typed 에러 모양(`VAL_002`), `404` 는 control plane · agentd 와 같이 코드 없는 기본 응답(`{"detail":"Not Found"}`)이다.
- **요청 본문은 1 MiB 까지다** (`MEMORY_BODY_MAX_BYTES`) — 본문을 받는 모든 라우트가 같고 운영자 라우트도 포함이다. 자격 확인 뒤, 본문을 파싱하기 전에 본다. 넘는 본문은 `413` + `VAL_002` (`connection: close`) 이고 [에러](#에러) 의 방식으로 처리한다. 자격이 없는 호출자는 크기와 무관하게 `401` 이 먼저다. 신원이 확인된 에이전트의 이 거절 (깨진 UTF-8 본문 포함) 은 깨진 본문과 같이 감사 줄 · 메트릭 (`undeclared` · `failed`) 한 줄을 남긴다.
- **요청 본문의 모르는 키는 거절한다** (`400` + `VAL_002`, 받은 값은 싣지 않는다). `spaces` · `kinds` 같은
  좁히는 필드의 오타가 조용히 빠져 더 넓게 읽는 일이 없다. **배포 순서:** 새 agentd 가 보내는 필드를 옛
  Memory Service 가 거절할 수 있으므로 에이전트를 Memory Service 보다 먼저 올리지 않는다. 스코프 붙인 참조로의 업그레이드
  (#1324) 는 단계적으로 할 수 없다 — [아래](#스코프-붙인-참조로-업그레이드-1324) 참조.
- **`content` 와 검색 `query` 의 NUL 문자는 거절한다** (`400` + `VAL_002`, 받은 값은 싣지 않는다. 검색 `query` 의 거절은 space 판정 뒤에 오므로 판정에서 거부된 요청은 `MEM_001` 그대로) — PostgreSQL text 는 NUL 을 담지 못해, 거절하지 않으면 같은 입력이 SQLite 에서는 저장되고 PostgreSQL 에서는 저장 장애가 된다. 태그 · 출처 id · `supersedes` 는 출력 불가 문자라 이미 거절된다.
- **레지스트리에 닿지 않는 동안** 이미 캐시된 판정은 계속 동작하고, 아직 판정하지 않은 것은
  거부된다. 캐시된 판정도 `valid_until` 이 지나면 버린다. 이 거부는 `MEM_001` 이 아니라 `503` + `ACC_002`
  (`network`, retryable) 다 (#1319) — 레지스트리가 판정하지 못한 신원 · space, 그리고 요청의 run 을 조회하지
  못했을 때 해석되지 않는 `run:` 참조가 그렇다. 참조를 지정한 검색에 확정된 거부가 섞이면 `MEM_001` 이다. 지정하지 않은
  검색과 `GET /v1/spaces` 는 허용된 space 로 답하고, 허용된 것이 없고 판정하지 못한 것이 있을 때만 `ACC_002` 다.
  `source.run_id` 를 실은 append 는 요청의 run 을 조회하지 못했으면 `VAL_002` 가 아니라 `ACC_002` 이고, 싣지 않은 append 는 run 없이 저장된다. 판정하지 못한 space 의 감사 줄은
  `denied` 이고 `decision_source` 가 `unreachable` 이다. run 조회 때문에 닫힌 미지정 검색은 `undeclared` 로 그런 줄을 남긴다. auto-recall 은 `ACC_002` 를 회상 실패로 다루고 (태스크는
  계속된다), `memory_search` 와 skill 은 도구 호출 실패로 받는다.
- **run scope space 는 `X-Aaestro-Run` 헤더로 고른다** (#609) — 모든 라우트 (search · append · read ·
  latest · spaces) 가 같다. 헤더는 비밀이 아니라 선택자다: 서비스는 레지스트리 (`POST /v1/access/runs`)
  에 이 신원이 그 run 의 노드인지와 run 시작 시점 스냅샷이 선언한 run scope 별칭을 묻고, 그 별칭을
  `run:<run_id>:<alias>` 로 후보에 넣은 뒤 다른 space 와 같이 하나씩 판정한다 — run 이 진행 중이면 `rw`,
  끝났으면 `ro` 다. `direct-` run · 모르는 run · 노드가 아닌 에이전트에게는 run 도 run space 도 없고,
  레지스트리에 닿지 않으면서 캐시도 없을 때도 같다. 헤더 값은 run id 의 UTF-8 퍼센트 인코딩 정규형
  (`quote(run_id, safe="")` — 비ASCII id 도 헤더에 실린다) 이고 아니면 `400` + `VAL_002`
  (`reason: not_percent_encoded`) 다. 신원을 먼저 보고, 디코딩한 id 가 식별자가 아니면 (비어 있음 ·
  128자 초과 · 출력 불가 문자 · 앞뒤 공백) 는 그 뒤에 `400` + `VAL_002` 다 (`details` 에는 헤더 이름과
  사유만, 값은 싣지 않는다). 항목의 `source.run_id` 는 레지스트리가 그 run 의 노드라고 답할 때만 — run
  space 선언 여부와 무관하게, run 이 끝난 뒤에도 (노드였다는 사실이 출처다 — 끝나면 run space 쓰기만
  막힌다) — 헤더의 run 이고, 아니면 비어 있다. 레지스트리 답에서 모양이 틀린 run space 는 후보에서
  빠진다 (`MEM_001` 로 거부, 값 없이 경고 로그). 토큰 모드 Memory Service 는 헤더를
  무시한다 — run scope 를 싣지 않는다 (아래). agentd 는 태스크마다 그 태스크의 `run_id` 를 그 태스크의
  auto-recall 과 `memory_search` 호출, skill 이 `SkillContext.memory` 로 하는 검색 · append (#695) 에
  싣는다 (#610) — A2A 로 받은 태스크는 예외, 아래 —
  한 에이전트가 태스크를 동시에 처리하므로 클라이언트가 아니라 호출마다다. 커스텀 실행기는 공유
  클라이언트를 `initialize(ctx)` 의 `AgentContext.memory` 로 받는다. 이 클라이언트는 run 을 모른다 —
  그대로 `append` 하면 run 없는 쓰기이고 run space 에는 닿지 않는다 — 그래서 태스크마다
  `TaskMemory(ctx.memory, task.memory_run_id)` 로 묶어 쓴다 — `TaskMemory` 는 `search` 와 `append` 만
  감싼다. A2A 로 받은 태스크 (`task.caller` 있음) 의 run id 는 peer 가 고른 값이다: 레지스트리 모드의
  피호출자는 실행 전에 호출자가 그 run 의 노드인지 레지스트리에 묻고 (`POST /v1/access/a2a/runs`), 참일
  때만 `task.caller_in_run` 을 켜 `memory_run_id` 가 그 run 이 된다 (#765). 아니면 `TaskMemory` 의 읽기 ·
  쓰기, `memory_search` 도구, auto-recall 모두 run 을 싣지 않는다 (run space 는 검색되지 않고, `run:`
  참조를 지정하면 `MEM_001`). 토큰 모드는 묻지 않으므로 늘 run 없이 간다. 확인되지 않은 run 은 체인을 따라
  닫힌 채 간다: 그런 태스크가 다시 위임하면 (`ask_peer`) 본문에 `"run_unconfirmed": true` 가 실리고, 다음
  피호출자는 위임한 에이전트를 확인할 수 있더라도 묻지도 싣지도 않는다 (A→B→C 에서 B · C 만 노드인 경우).
  표식은 좁히기만 하므로 피호출자가 본문에서 읽는다 — 긍정 주장은 읽지 않는다. `run_id` 자체는 로그 · trace
  를 위해 그대로 간다. 자체 `TaskRequest` 로 위임하는 커스텀 실행기는 `run_unconfirmed=task.memory_run_id is None`
  을 실어야 한다. 알려진 한계: 체인의 모든 에이전트 이미지가 이 버전 이상일 때만 닫힌다 — 가운데의 옛
  agentd 는 표식을 싣지 않아 다음 피호출자가 그 에이전트를 확인하고 run 을 연다. 배포 검증은 이것을 강제하지
  않는다. 위임 id 에는 호출자와 이 기억 범위도 들어가 범위가 다른 두 위임이 피호출자의 완료 캐시를 같이 쓰지
  않는다. skill 과 auto-recall 은 자동이다.
  커스텀 실행기가 `initialize(ctx)` 를 정의하면 agentd 가 기동 때 한 번 부르고, 실패하면 기동이
  막힌다 (`CFG_001`). `direct-` run 은 싣지 않고 (direct 태스크에는 run 이 없다), 서비스도 `direct-` 헤더는 레지스트리에 묻지 않고 run 없음으로 본다.

서비스는 도는 동안 변경 알림을 따라간다. 알림이 끊겼지만 레지스트리가 답하는 동안에는 2초가 지난
캐시 판정을 다시 묻는다.

**run scope 는 레지스트리 모드가 필요하다.** 토큰 모드 Memory Service 는 run 없이 토큰을 발급하므로
run scope space 를 실을 수 없다. 카탈로그의 그래프가 `spec.memory.spaces` 를 선언했으면 토큰 모드
Memory Service 는 그 space 를 조용히 뺀 채 뜨지 않고 기동에서 실패한다 (`CFG_001`, 에러에는 그래프
이름 · space 별칭과 읽지 못한 선언의 저장소 기준 상대 위치만 실린다). 읽지 못한 그래프도 거부한다 —
그 안에 run scope 선언이 없다는 것을 증명할 수 없다. 검사는 기동 때 한 번뿐이라, 뜬 뒤에
`PUT /v1/graphs` 로 저장된 그래프는 떠 있는 서비스가 모른다. 토큰 모드 배포를 막는 일은 배포
검증 (PR #471 이후) 의 몫이다.

**양쪽을 함께 켠다.** `access_store` 를 켠 control plane 은 신원을 메모리 토큰으로 넣는데, 토큰 모드로
남은 Memory Service 는 그 신원을 몰라 모든 에이전트를 거부한다. 반대로 레지스트리 모드 Memory Service
와 레지스트리 없는 control plane 도 신원을 발급하는 곳이 없어 모든 에이전트를 거부한다.

#### 메모리 space 참조

space 를 지목하는 모든 자리 — `/v1/append` · `/v1/read` · `/v1/latest`, `/v1/search` 의 `spaces`,
`SkillContext.memory`, `TaskMemory`, `memory_search` 도구 — 는 한 형식만 받는다: `<스코프>:<소유자>:<별칭>`.
자기 것은 소유자를 비운다 (#1324). 별칭은 선언의 `as` 이름이다.

| 참조 | space |
|---|---|
| `local::longterm` | 에이전트 자신의 것 |
| `group::knowledge` | 소속 그룹의 것 |
| `global::org` | 전역의 것 |
| `run::scratch` | 요청의 run (`X-Aaestro-Run`) 의 것 |
| `run:<원본 run id>:scratch` | fork 가 이어받은 원본 run 의 것, 읽기 전용 |

- 참조는 다른 스코프의 space 에 닿지 않는다: 그 스코프에 그 space 가 없으면, 다른 스코프가 같은 별칭을 써도
  `MEM_001` 이다. 요청의 run 을 조회하지 못하는 동안 `run:` 참조는 `ACC_002` 다.
- 맨 별칭 · 모르는 스코프 · 빈 별칭 · `run` 이 아닌 스코프의 소유자는 `400` + `VAL_002` 다. message 가 형식을 알려 주고
  `details.field` 가 필드를 가리키며 값은 싣지 않는다. 자기 run id 를 적으면 (`run:<자기 run id>:scratch`) `MEM_001` 이다.
- `spaces` 를 생략한 검색은 **선언한 space 와 이어받은 space** 중 지금 읽을 수 있는 것을 본다. 선언 없이 부여받은
  space 는 참조를 적어야 검색된다. 빈 목록이나 목록이 아닌 값은 `VAL_002` 이고, 같은 참조를 두 번 적으면 한 번만
  검색한다.
- `GET /v1/spaces` 는 `[{"space": "local::longterm", "scope": "local", "mode": "rw"}, …]` 로 답하고 이어받은 space 도
  싣는다. 검색 결과, 회상 기억의 출처 표시 (`[memory:local::longterm 2026-08-01]`), 감사 로그의 `memory_space` 도 같은
  형식이다. 저장된 항목 자신의 `space`, 권한 대상, 메트릭 라벨, 운영자 라우트는 space id 를 쓴다.
- `GET /v1/spaces?modes=false` 는 `mode` 를 빼고 레지스트리에 읽기 판정만 묻는다. agentd 가 이것을 쓰므로 쓸 수 없는
  space 의 쓰기 거부가 태스크마다 남지 않는다.
- 목록 (`GET /v1/spaces`, `memory_search` 설명) 은 선언한 space 와 이어받은 space 만 싣는다. 선언 없이
  [부여받은](#post-v1accessgrants--권한-에이전트) space 는 부를 수 있지만 목록에 나오지 않는다.
- agentd 는 태스크가 부를 수 있는 참조를 `memory_search` 설명에 싣는다 — 태스크마다 `GET /v1/spaces` 를 한 번 묻는다.
  실패하거나 5초를 넘으면 경고를 남기고 목록 없는 설명으로 간다.

##### 스코프 붙인 참조로 업그레이드 (#1324)

control plane · Memory Service · 에이전트 이미지를 **함께** 전환한다: 옛 것을 모두 멈춘 뒤 새 것을 띄운다. 재시작한
control plane 은 떠 있는 에이전트 컨테이너를 그대로 넘겨받으므로 에이전트도 다시 배포한다. 단계적으로 올리면 두 곳이 깨진다:

- 옛 에이전트 · skill · 커스텀 실행기는 맨 별칭을 보내고, 새 Memory Service 는 그것을 거절한다 (`VAL_002`). 옛 Memory
  Service 는 새 참조를 모른다.
- run 에 대한 control plane 의 답 모양이 바뀌었다 (`inherited` 가 목록이다). 둘 중 하나만 올리면 Memory Service 는 그런
  답을 모두 — 이어받은 것이 없는 run 도 — 형식이 틀린 것으로 읽고 run 을 판정하지 못한 것으로 다룬다: `run:` 참조는
  `ACC_002` 이고 run space 는 검색에서 빠진다.

전환 전에 skill 과 커스텀 실행기의 space 이름을 참조로 고치고 (`longterm` → `local::longterm`, `scratch` →
`run::scratch`) 커스텀 이미지는 새 base 로 다시 굽는다.

### 메모리 항목의 운영자 조작

Memory Service 는 운영자 라우트 셋을 연다 (#1031). 자격은 에이전트 신원이 아니라 서비스 환경의
`AAESTRO_MEMORY_ADMIN_TOKEN` 에 둔 운영자 자격이다 (`Authorization: Bearer …`) — 에이전트의 토큰
(토큰 모드) · 신원 (레지스트리 모드) 은 `401` `MEM_001` 로 거절된다. 이 변수가 없으면 라우트는 누구에게나
같은 `401` 로 닫혀 있다. 자격은 본문을 읽기 전에 확인한다.

| 라우트 | 본문 | 효과 |
|---|---|---|
| `POST /v1/admin/entries/{entry_id}/deactivate` | `{"reason": "중복된 사실"}` | 항목을 숨긴다 |
| `POST /v1/admin/entries/{entry_id}/restore` | `{"reason": "중복된 사실"}` | 다시 보이게 한다 |
| `DELETE /v1/admin/entries/{entry_id}` | — | 저장소와 space 색인에서 영구히 지운다 |

- **비활성화는 수정이 아니라 기록이다.** 항목은 저장된 그대로이고, append-only 표가 `deactivate` /
  `restore` 를 사유 · `decided_by: operator` · 시각과 함께 적으며, 항목의 마지막 기록이 그 상태다. 같은
  조작을 반복하면 기록이 한 줄 더 쌓인다.
- **비활성 항목은 모든 읽기에서 숨는다**: `/v1/search` · auto-recall · `memory_search` (색인이 상위 `k`
  를 고르기 전에 비활성 항목을 빼므로 결과 자리를 차지하지 않는다 — 정정은 hit 을 구체화한 뒤에 걸러진다),
  `/v1/read`, `/v1/latest` (체인의 최신이 비활성이면 `null` — 앞 항목으로 물러나지 않는다).
- **비활성화된 정정도 원본을 계속 가린다.** 정정 해석은 비활성화를 보지 않는다 — 정정을 복원하면
  체인이 그대로 돌아온다.
- **삭제** 는 그 항목의 기록과 색인 큐에 남은 사본도 지운다. 되돌릴 수 없다. 저장소에서 먼저 지우므로
  뒤이은 색인 정리가 실패하면 저장소에서는 이미 지워졌고 색인에 사본이 남을 수 있다. 검색은 저장소에 없는
  hit 을 버리므로 내용은 나오지 않고, 다시 delete 하면 `404` `NF_001` 이며, 서비스를 재시작하면 색인을
  저장소 기준으로 다시 만든다.
- **아직 저장된 항목을 대체하고 있는 항목 (`supersedes` 대상이 같은 space 에 남아 있는 항목 — 정정은 같은 space 안에서만 대체한다) 의 삭제는 거절한다**:
  `400` `VAL_002` (`details` 는 `{"field": "entry_id", "reason": "supersedes_stored_entry"}`), 아무것도 바뀌지
  않는다. 지우면 가려 두던 옛 내용이 되살아난다. 오래된 쪽부터 지우거나 비활성화를 쓴다.
- `reason` 은 필수이고 1–500자 (`MAX_REASON_CHARS`) 이며 NUL 을 담을 수 없고 (`400` `VAL_002`, 기록 없음)
  로그에 남지 않는다. 식별자가 아닌 `entry_id` 는
  `400` `VAL_002` (`details` 는 필드와 사유만, 값은 싣지 않는다), 없는 항목은 `404` `NF_001` 이다. 서비스에 닿은
  조작마다 `memory operator action` (실패는 `error_code` 를 실은 `memory operator action failed` — 저장소 밖 단계 (색인 정리) 의 실패는
  `error_code` 대신 `exception_type` 을 싣는다) 이
  `memory_space` · `op` · `entry_id` · `decided_by` 와 함께 남는다. 형식이 틀린 `entry_id` 의 거절도 빈
  `memory_space` 와 `entry_id` 없이 실패로 남는다. 본문 검증 (`reason`) 의 거절은 서비스 전에 답하므로 남지 않는다. 운영자 조작은 메모리 메트릭에 세지 않는다.
- 이 세 라우트의 CLI 는 control plane 을 거친다 (아래).

#### control plane 경유 (#1238)

운영자 CLI 는 같은 조작을 control plane 으로 중계해 닿는다 — control plane 토큰만 쓰고 Memory Service
자격은 쓰지 않는다. 이 라우트는 운영자 라우터에만 붙는다 — 운영자 토큰 또는 operator 세션이어야 하고,
에이전트 신원 · 채널 토큰 · user 세션은 `401` 이다.

| control plane 라우트 | 본문 | 중계 대상 |
|---|---|---|
| `POST /v1/memory/entries/{entry_id}/deactivate` · `/restore` | `{"reason": "…"}` | 같은 이름의 `/v1/admin/entries/…` 라우트 |
| `DELETE /v1/memory/entries/{entry_id}` | — | `DELETE /v1/admin/entries/{entry_id}` |
| `POST /v1/memory/curation/preview` | `{"space": "<space id>"}` | `POST /v1/admin/curation/preview` |

CLI: `aaestro memory-deactivate <entry_id> --reason …`, `memory-restore <entry_id> --reason …`,
`memory-delete <entry_id>`, `memory-curate <space> --dry-run` (`--dry-run` 이 없으면 종료 코드 `2` 이고
아무것도 호출하지 않는다). 다른 운영자 명령처럼 `--control-url` · `--control-token` (없으면
`$AAESTRO_CONTROL_TOKEN`) 을 받는다. `memory-reindex` 는 그대로이고 여전히 Memory Service 를 직접 부른다.

- control plane 은 Memory Service 주소와 운영자 자격을 자기 프로세스 env `AAESTRO_MEMORY_URL` ·
  `AAESTRO_MEMORY_ADMIN_TOKEN` 에서 읽는다. 둘 중 하나가 없으면 중계는 `503` `CFG_001` 이고
  `details.settings` 에 빠진 변수 이름이 실린다. Memory Service 가 자격을 거절해도 `CFG_001` 이다.
  요청 헤더에 실을 수 없는 관리 토큰 (latin-1 밖의 글자 · 제어 문자 · 양끝 공백) 이면 control plane 이
  기동을 거부한다 (`CFG_001`, 변수 이름만 싣는다).
- Memory Service 의 거절 중 닫힌 집합 — `VAL_001` · `VAL_002` · `NF_001` · `MEM_002` · `MEM_004` — 만
  옮기고 문구는 control plane 이 고정한다. `VAL_002` 의 `details.reason` 은 닫힌 집합에 있을 때만
  (지금은 delete 의 `supersedes_stored_entry`) 옮기고 아니면 details 가 없다. 닿지 못함 · 알아볼 수 없는 답 · 집합 밖의 코드는 고정
  `MEM_004` 이고 `details.reason` 이 `unreachable` (retryable) 또는 `unreadable` 이다. `2xx` 답도 검사한다:
  항목 조작은 요청한 `entry_id` 와 조작에 맞는 `state` (`deactivate` · `restore` · `deleted`) 를, 미리보기는
  요청한 `space` 와 형태가 맞는 필드를 돌려줘야 하고, 아니면 성공이 아니라 `MEM_004` `unreadable` 이다.
- 경로의 `entry_id` 는 보내기 전에 한 segment 이고 식별자 규칙을 지나야 한다 (`VAL_002`).
  Memory Service 로 보낼 때는 퍼센트 인코딩한다.
- 중계한 조작마다 감사 로그 `memory operator action relayed` 가 `op` · `status` · `error_code` 와
  `entry_id` 또는 `memory_space` 를 싣고 남는다 — reason · 응답 값 · 비밀은 싣지 않는다.

#### 정리 회차 미리보기

`POST /v1/admin/curation/preview` (운영자 자격, 본문 `{"space": "<space id>"}`) 는 space 의 정리 회차를
판정 기록 · 비활성화 · 삭제 없이, 회차 메트릭 없이 돌려 본다 (결정 호출 자체는 결정 메트릭에 센다).
정리 대상이 아닌 space 는 `404` `NF_001`, 본문 형식 위반은 `400` `VAL_002` 다. 판정은 `trigger_entries` 를
넘었는지와 무관하게 돌지만 그 이하면 적용될 것은 없다. 응답에 기억 본문은 없다: `space` · `question` · `status`
(`below_trigger` | `unavailable` | `halted` | `completed`, 이 우선순위) · `trigger_entries` · `stored_entries` · `max_tombstones_per_pass` ·
`reject_ratio_limit` · `min_ratio_sample` · `judgments` (`entry_id` · `kind` · `age_days` · `band` ·
`probability`) · `would_deactivate` · `deferred`. `below_trigger` (저장된 항목 ≤ `trigger_entries`) 나 `halted` 면 `would_deactivate` 는 비고
`deferred` 는 0 이며, `unavailable` 이면 이미 저장된 pending reject 만 보인다. 운영자가 이미 비활성화했거나
복원한 항목의 새 reject 는 실제 enforce 회차도 적용하지 않으므로 `would_deactivate` 에서 뺀다.
미리보기가 결정 모델을 기다리는 사이 지워진 항목과 같은 질문으로 실제 회차가 판정을 기록한 항목도 같다 —
그렇게 기록된 reject 는 저장된 pending reject 로 한 번만 보인다.

#### space 색인 재구축

`POST /v1/admin/reindex` (본문 `{"space": "<space id>"}`) 도 같은 운영자 자격 (`AAESTRO_MEMORY_ADMIN_TOKEN`,
`Authorization: Bearer …`) 을 받고, 그 space 의 저장된 항목 전부 (숨김은 검색 시점 필터라 비활성화된 항목도
포함) 로 서비스의 현재 임베더를 써서 인덱스를 새로 만들어 한 번에 바꿔 끼운다. 응답은
`{"space": …, "entries": N}` 이고 `N` 은 실제로 색인한 항목 수다. 별칭이 `/` · `..` 를 받을 수 있어
경로 조각으로는 닿지 않으므로 id 를 본문에 싣는다. CLI 는
`aaestro memory-reindex <space> [--memory-url URL]` 이며 자격은 `$AAESTRO_MEMORY_ADMIN_TOKEN` 에서만 읽는다.

- 자격이 없거나 틀리거나 에이전트 자격이면 `401` `MEM_001` (서비스에 운영자 자격이 없으면 닫혀 있다) 이고
  본문을 읽기 전에 본다. 형식이 틀린 space id · 모르는 본문 키 · 타입이 틀린 필드는 `400` `VAL_002`,
  `space` 가 없으면 `400` `VAL_001` (값은 싣지 않는다), 저장된 항목도 인덱스도 없는 space 는
  `404` `NF_001`, 빌드 실패 (임베딩 오류 등) 나 색인을 끈 서비스는 `MEM_003` 이고 옛 인덱스는 그대로 남는다.
  CLI 는 같은 규칙 밖의 space id 를 부르기 전에 `VAL_002` 로, 평범한 http(s) URL 이 아닌 `--memory-url`
  (또는 `$AAESTRO_MEMORY_URL`) 을 `CFG_001` (`field: memory_url`, 값은 싣지 않는다 — 사용자 · 비밀번호 ·
  query · fragment 가 든 주소도 거절하고, 경로 접두는 받는다) 로, 이 라우트가 없는 서비스를 `NF_001`
  `kind: no_route` 로 거절한다. 빈 `$AAESTRO_MEMORY_URL` 은 미설정으로 보고 기본 주소로 가지만, 명시한 빈
  `--memory-url` 은 `CFG_001` 로 거절한다.
- 스냅샷 · 빌드 · 교체가 저장소 worker 의 작업 하나라 **끝날 때까지 그 서비스의 검색 · append 가 기다리고**,
  검색은 옛 인덱스 또는 새 인덱스만 보며 반쯤 바뀐 것을 보지 않는다. 색인 큐에 남은 같은 항목은 교체 뒤
  큐에서 뺀다.
- 위 라우트와 같은 운영자 조작 로그 줄 (`op=reindex`) 을 남기고 메모리 메트릭에는 세지 않는다. 복구 절차:
  [recovery](runbooks/recovery.md).

### 이그레스 강제

이그레스 프록시(`python -m aaestro.egress`, 이미지 `aaestro/egress-proxy`)는 에이전트가 바깥으로 나가는
길이다. 도구를 호스팅하지 않고, 판정하고 전달만 한다.

| 창구 | 에이전트가 보내는 것 | 판정 |
|---|---|---|
| CONNECT (`8080`) | `HTTPS_PROXY` 를 통한 HTTPS, 프록시 자격으로 신원 | `host[:port]` 에 대한 `egress` — `:443` 은 생략 |
| Provider (`8081`) | `ANTHROPIC_BASE_URL` / `OPENAI_COMPAT_BASE_URL` 로 가는 모델 API 호출, 키 자리에 신원 | provider 이름(`anthropic`, `openai-compat`) 에 대한 `model` |
| Provider (`8081`) `/decision/{name}/…` | 결정 provider 호출, `Authorization: Bearer` 에 신원 | 결정 provider 이름(`jev`) 에 대한 `decision` (#740) |

프록시는 TLS 안을 보지 않는다. 모델 호출에서는 에이전트 신원을 떼고 자기가 쥔 키를 붙인 뒤 provider 의
응답을 그대로 흘려보내므로, **에이전트 환경에는 모델 키가 없고** 모델 접근 회수에 재배포가 필요 없다.

provider 마다 모델 호출에 필요한 경로만 연다 — `anthropic` 은 `POST v1/messages`,
`POST v1/messages/count_tokens`, `GET v1/models`, `openai-compat` 은 `POST v1/chat/completions`.
그 밖의 경로는 키를 붙이기 전에 `403 ACC_001` 로 거절하고, 맞춰 본 경로를 그대로 전달한다.
`openai-compat` 의 키는 `Authorization: Bearer <key>` 로 나간다. 에이전트가 보낸 `Authorization` 은
신원이라 항상 먼저 뗀다.

요청 헤더는 provider 별 허용 목록이다: `content-type`, `accept`, `accept-encoding`, `user-agent`,
그리고 `anthropic` 은 `anthropic-version` · `anthropic-beta`. 에이전트가 넣은 그 밖의 헤더는 떼어 낸다 —
컨테이너 안에서 고른 헤더가 운영자의 키와 함께 나가면 안 된다. 쿠키는 어느 방향으로도 건너지 않고,
프록시는 호출 사이에 쿠키를 기억하지 않는다: 한 에이전트의 upstream 세션이 다른 에이전트의 요청에
실리지 않는다.

키는 돌아오지도 않는다. 응답 헤더도 허용 목록이다 (`content-type`, `content-encoding`,
`request-id` / `x-request-id`, `retry-after` / `retry-after-ms`, `x-should-retry`,
`anthropic-ratelimit-*`, `x-ratelimit-*`) — 그 값에 든 키 전체나 식별 가능한 조각은 가린다. 대소문자를
바꾼 것, `%XX` 로 인코딩한 것, 표준 · URL-safe base64 안에 든 것도 같다. 인코딩된
바이트가 키의 UTF-8 형태든 latin-1 형태든 (프록시는 latin-1 로 보낸다) 가린다. base64
가림이 원문 복원을 막을 수 있는 최소 길이인 8 바이트보다 짧은 provider 키 · 원격 MCP 토큰으로는 프록시가
기동하지 않는다 (`CFG_001` — 설정 이름과 위치만 싣는다). ASCII 가 아닌 글자가 든 키는 UTF-8 과 latin-1 형태 중 짧은 쪽으로 잰다. latin-1 밖의 글자 (한글 등) 가 든 provider 키 · 토큰도 기동에서 똑같이 거절한다 — 요청 헤더에 실을 수 없다. 제어 문자 (탭 포함) 가 든 것도 거절한다 — 자격에 있을 수 없는 글자라 오설정으로 본다 (개행 · CR · NUL 은 전송도 되지 않는다). 허용된 헤더 값은 ASCII 가 아니어도 upstream 이 보낸
바이트 그대로 돌려준다. 키가 들었는지는 latin-1 과 UTF-8 두 해석으로 보고, 가린 결과가 서로 다르면 값 전체를 가린다. 빈 값으로 둔 허용 목록의 MCP 토큰은 기동을 막지 않는다 — 그 토큰이 필요한 요청이 `CFG_002` 로 실패한다. 성공 (2xx) 응답은 그대로
흘려보낸다. 그 밖의 응답은 (64 KiB 까지 — `gzip` / `deflate` 는 프록시가 직접 그 상한까지만 푼다) 읽어
JSON 본문의 모든 문자열을 가리고, `401` / `403` 은 메시지를 고정 문구로 바꾸되 에러 `type` · `code` 는
남긴다. JSON 객체가 아니거나, 그보다 크거나, 읽기 · 해제가 실패하거나, 다른 인코딩이거나, JSON 이 싣지
못하는 수 (`1e999`, `NaN`) 가 든 본문은 고정 에러 본문으로 바꾼다 (상태 코드와 허용 헤더 — `retry-after` —
는 그대로). 프록시가 토큰을 붙이는 원격 MCP 서버의 비-2xx 본문과 헤더 값도 같이 가리고,
`mcp-session-id` 에 토큰이 든 응답은 `502` 로 거절한다.

Provider 리스너에서 프록시 **자신이** 판정으로 거절한 응답은 응답 헤더 `x-aaestro-egress-error-code`
(`403` 이면 `ACC_001`, `503` 이면 `ACC_002`) 를 싣는다. 에이전트의 모델 어댑터는 본문이 아니라 이 헤더를
읽는다 — 모델 API 를 회수하면 태스크는 `ACC_001` (`forbidden`, 재시도 없음) 로, 레지스트리 장애는
`ACC_002` (`network`, 에이전트가 재시도) 로 실패하고, 둘 다 모델 fallback 과 모델 circuit breaker 를
움직이지 않는다. 이 헤더는 응답 허용 목록 밖이라, upstream 이 같은 헤더나 프록시와 같은 모양의 에러 본문을
보내도 provider 의 응답으로 읽힌다. 어댑터가 헤더로 가르는 이유가 이것이다 — 본문은 upstream 이 흉내 낼 수 있다.

프록시가 스스로 내는 HTTP 거절 (provider 창구 · 원격 MCP · CONNECT) 은 모두 [에러](#에러) 의 typed 봉투이고
코드가 있다. 헤더는 provider 창구의 `403` `ACC_001` · `503` `ACC_002` 에만 실린다. 코드 없는 `404` 는 라우트가
없는 것뿐이다.

| 코드 | 상태 | 언제 |
|---|---|---|
| `ACC_001` | `403`; `401` (provider 창구, 원격 MCP), `407` (CONNECT) | 판정 · 정책의 거절, 신원이 없거나 거절됨 |
| `ACC_002` | `503` | 판정 불가 — 레지스트리에 닿지 않는다 |
| `VAL_002` | `400`, `405`, `413`, `431` | 형식이 틀렸거나 본문을 읽다가 끊긴 요청, 틀린 메서드, 상한을 넘는 본문 (아래), 헤더가 너무 크다 |
| `NF_001` | `404` | 모르는 provider · 원격 MCP 서버 · MCP 세션 |
| `NET_001` | `502` (retryable) | CONNECT 목적지 · 원격 MCP 서버 · 평문 `http` provider 가 해석되지 않는다, 목적지 · provider · 원격 MCP 서버에 연결하지 못한다 |
| `CFG_001` | `502` | 평문 `http` 거절, 원격 MCP 서버가 프록시의 자격을 되비췄다 |
| `CFG_002` | `502` | 선언된 MCP 자격이 프록시에 주어지지 않았다 |

요청 본문에는 상한이 있다 (#1243): 모델 · 결정 provider 호출은 16 MiB, 원격 MCP 서버는 4 MiB 다. 설정 키는
없고, 상한과 같은 크기는 통과한다. 상한은 호출자를 확인한 뒤에 본다 — provider 창구는 판정까지 마친 뒤다. 그래서
신원이 없는 요청은 본문과 무관하게 같은 `401` 이다. 상한을 넘는 본문은 읽어 버린 뒤 `413` +
`VAL_002` (`connection: close`) 로 답한다. 이 응답에는 `x-aaestro-egress-error-code` 헤더가 없다. 버리는 한도는
공용 한도다 ([에러](#에러)). 본문을 받다가 끊긴 요청은 `400` `VAL_002` 다. CONNECT 터널은 대상이 아니다 — 프록시는 그 안을
해석하지 않는다.

프록시를 거치는 배포에서 에이전트는 모델 요청 (`anthropic` · `openai-compat`) 과 원격 MCP `tools/call` 요청을 같은
상한으로 재고, 넘으면 보내지 않는다: `VAL_002` 이고 `details` 는 `kind: too_large` · `size_bytes` · `limit` 이다
(값은 싣지 않는다). 재시도 · 모델 fallback · circuit breaker 를 움직이지 않는다. 모델 요청이 넘으면 태스크가
실패하고, MCP 호출이 넘으면 tool 실패로 모델에 돌아간다. 프록시 없는 배포와 stdio MCP 서버, 구독 자격 에이전트의 직결 모델 호출은
재지 않는다. MCP
측정은 실제로 보내는 크기보다 수백 바이트 작을 수 있고, 그 틈은 프록시의 `413` 이 받는다. 결정 provider 요청은
state · 질문 수 상한이 묶으므로 에이전트가 재지 않는다.

업그레이드: control plane 과 Web UI 는 한 이미지라 함께 바뀐다 (열려 있던 화면은 새로고침한다). 이그레스
프록시와 agentd 이미지는 서로 순서가 없다 — agentd 는 헤더와 JSON-RPC message 를 읽고 둘 다 그대로다.
옛 `{"detail": …}` 이나 `{"type": "error", …}` 본문을 읽던 외부 클라이언트는 `error.code` 로 옮긴다.

모델 호출은 호스트에 대한 `egress` 가 아니라 provider 이름에 대한 `model` 로 판정한다 (#399): 운영자가
회수하는 것은 이 배치가 어디를 가리키든 "그 provider 의 모델 API" 다. 두 판정 공간은 갈려 있다 —
`runtime.egress: [api.anthropic.com]` 은 (운영자 키가 붙는) 종단을 열지 않고, provider 선언은 그 호스트로의
CONNECT 터널을 열지 않는다. provider 를 선언하는 것은 `spec.model` 뿐이고 어떤 확장 상한에도 없으므로
권한 에이전트도 모델 접근을 내주지 못한다. #399 이전에서 올리는 경우는
[#399 이전의 모델 provider 기록](runbooks/access-control.md#399-이전의-모델-provider-기록) 참조.

결정 provider 호출도 같은 규칙으로 provider 이름에 대한 `decision` 이다 (#740) — 전에는
`<provider>.decision.invalid` 에 대한 `egress` 라 `spec.decision` 이 없는 에이전트도 `runtime.egress` 나 상한의
`egress` 로 열 수 있었다. 선언은 `spec.decision.provider` 뿐이고 어떤 상한에도 없다. 올리는 경우는
[#740 이전의 결정 provider 기록](runbooks/access-control.md#740-이전의-결정-provider-기록) 참조.

control plane 에서 켠다:

```yaml
runtime:
  host_limits: {cpu: "8.0", memory: 16Gi}   # 선택 — 모든 에이전트 합계의 호스트 상한. 없으면 호스트 합계를 검사하지 않는다
  egress_proxy:
    connect_url: http://aaestro-egress:8080
    providers_url: http://aaestro-egress:8081
    control_url: http://127.0.0.1:18095   # 선택 — control plane 이 provider 창구에 닿는 주소 (기본값: providers_url)
    container: aaestro-egress   # MCP 사이드카를 쓸 때만 필요 — 아래 참조
    providers: [anthropic]      # 프록시가 종단하는 provider — upstream 을 설정했으면 openai-compat 을 더한다 (기본값 [anthropic])
```

배포 검증은 `providers` 에 없는 모델 provider(primary·fallback)를 거절한다 (`400 VAL_001`, finding `model_providers`).
이 목록은 선언일 뿐 프록시가 provider 마다 키를 쥐었다는 증거가 아니다. 그래서 배포마다 프록시에도 묻는다:
`control_url` (없으면 `providers_url`) 의 `GET /v1/providers` 가 `{"providers": [...], "decision_providers": [...]}` — 지금 upstream (키) 이 있는 모델 · 결정 provider 를 각각 정렬해 —
로 답한다. 신원이 필요 없고 키는 싣지 않는다. 배포가 쓰는 provider (primary · fallback · 노드 `model` · 배포
`model_overrides`) 가 그 답에 없으면 컨테이너를 띄우기 전에 거절한다 (`400 VAL_002`, `details.agent` ·
`details.provider`). `spec.decision.provider` 가 `decision_providers` 에 없는 에이전트도 같게 거절한다
(`400 VAL_002`). `decision_providers` 키가 없는 옛 프록시는 중계하지 않는 것으로 보고, 메시지가 프록시가 결정 upstream 을 알리지 않는다고 말한다. 프록시가 없으면 `spec.decision` 은 거절하지 않고 배포 검증이 경고하며 원래 경로로 돈다.
프록시가 답하지 못해도 거절한다 — 선언 목록으로 물러나지 않는다: 연결 거부
`503 NET_001` 과 timeout `503 NET_002` (둘 다 retryable — 조회 전체에 5초 마감이 있다), `5xx` 는 `503 NET_001`
(retryable), 그 밖의 상태나 모양이 틀리거나 64 KiB 를 넘거나 압축된 본문 (control plane 은 `identity` 를
청하고 받은 바이트 그대로 세므로 응답을 풀지 않는다) 은 `500 NET_001` (retryable 아님 —
이 엔드포인트가 없는 프록시는 `404` 로 답한다). 프록시에는 그래프와 선언을 읽기 전에 묻으므로, 프록시에 닿지
않으면 없는 그래프도 이렇게 거절된다.
그러므로 control plane 도 프록시의 provider 창구에 닿아야 한다 — `control_url` (없으면 `providers_url`).
`providers_url` 은 에이전트 네트워크에서 에이전트가 쓰는 주소라, 그 네트워크 밖 (호스트) 의 control plane 은
이름을 풀지 못한다. 그럴 때는 `control_url` 에 control plane 이 닿는 주소 (예: loopback 에 publish 한 창구) 를
둔다. 에이전트에는 `control_url` 이 전달되지 않는다.

그러면 배포가 에이전트마다 `HTTPS_PROXY`(자기 신원을 자격으로), 프록시를 가리키는 `ANTHROPIC_BASE_URL`
과 `OPENAI_COMPAT_BASE_URL`, 그리고 `ANTHROPIC_API_KEY` / `OPENAI_COMPAT_API_KEY` 자리에 신원을 넣는다 —
manifest 가 `env_allowlist` 에 올려도 실 키는 프록시에만 있다. 평문 `http` 는 프록시로 보내지 않는다 — 에이전트
네트워크의 프레임워크 서비스는 그대로 직접 닿는다. `orchestrator.access_store` 없이
`runtime.egress_proxy` 를 켜면 기동을 거부한다 (`CFG_001`).

#### 네트워크 격리

에이전트가 돌아갈 수 있는 프록시는 아무것도 판정하지 못한다. 그래서 **프록시를 켜면 에이전트 네트워크가
격리된다**. `runtime.network` 는 외부 경로 없는 내부 Docker 네트워크(`--internal`)가 된다: 에이전트
컨테이너 안에서 그 네트워크 밖의 이름은 풀리지 않고, 밖의 주소로 직접 연결하면 실패한다. 나가는 길은
프록시뿐이다.

- **두 네트워크에 함께 붙는 것은 프록시와 프레임워크 서비스뿐이다.** 이그레스 프록시, Memory Service,
  `orchestrator.access_agent_url` 에 답하는 것을 에이전트 네트워크와 외부 경로가 있는 네트워크에 함께
  붙인다. 에이전트는 에이전트 네트워크에서 이름으로 닿는다.
- **이미 있는 네트워크는 내부 네트워크여야 한다.** 없으면 control plane 이 만든다. 이미 있는
  네트워크의 격리가 다르면 재사용하지 않고 에이전트 기동을 거부한다 (`RT_001`, 재시도 불가) — 외부
  경로가 있는 네트워크라면 에이전트가 프록시를 우회할 수 있다. 그 네트워크를 지우거나 다시 만든다.
- **재부착도 격리를 확인한다.** 재시작 뒤 배포는 에이전트 네트워크가 내부 네트워크이고 각 컨테이너가 그
  네트워크에만 붙어 있고, 기동 스펙이 거는 경화 설정(`CapDrop` 에 `ALL`, 읽기 전용 루트 파일시스템,
  사용자 `1000:1000`, PID limit (`DEFAULT_PID_LIMIT`, 256), 키별 유효값이 스펙과 같은
  `security_opt` — 항목을 더하거나 뒤에서 덮으면 거절, PID 1 의 init 프로세스(`Init`))이 그대로이며 그것을 무력화하는 설정
  (privileged, 추가 capability, 호스트 PID · IPC · user · 네트워크 · UTS · cgroup 네임스페이스,
  비어 있는 `MaskedPaths` 또는 `ReadonlyPaths`, 기동 스펙이 걸지 않은 `Devices` · `DeviceRequests` ·
  `DeviceCgroupRules`)이 없고, OCI runtime(`Runtime`)이 기동 때 기록한 daemon 기본값(`docker info` 의 `DefaultRuntime`, 생성 인자에도 명시)과 같으며(다르면 거절, 기본값을 읽지 못하면 대조를 끄고 WARN 을 남긴다), 마운트가 기동 스펙이 건 것(읽기 전용 선언 마운트, 선언한 볼륨,
  `tmpfs` 경로)과 정확히 같을 때만 재부착한다. 스펙이 선언하지 않은 바인드(호스트 경로,
  `/var/run/docker.sock`), 쓰기 가능으로 바뀌거나 다른 곳을 가리키는 선언 마운트, 더하거나 빠진 `tmpfs`
  는 거절된다 (`Mounts` / `Tmpfs` — 사유에는 필드 이름만 싣고 경로는 싣지 않는다). 경로는 정규화해
  비교한다 (`/cache/` 는 `/cache`). 예외는 이미지가 `VOLUME` 으로 선언한 경로에 Docker 가 만든 익명 볼륨
  하나다 — 그 경로는 컨테이너의 `Config.Volumes`(생성 때 더한 볼륨도 들어간다)가 아니라 이미지에서
  읽고, 이미지를 inspect 하지 못하면 예외가 없다. 선언했든 익명이든 모든 볼륨은 일반 `local` 볼륨이어야
  한다 — 같은 이름으로 `device` · `bind`
  옵션을 붙여 다시 만든 볼륨은 호스트 경로를 열므로 거절되고, inspect 하지 못한 볼륨도 거절된다. 아니면 배포는 `lost`("network isolation mismatch", 경화는 어긋난 필드 이름이 붙은
  "container hardening mismatch")가 되고
  아무것도 붙이지 않으며 그 에이전트 신원을 회수한다 — 외부 경로가 남은 컨테이너는 메모리·peer·모델에
  닿지 못한다. 컨테이너는 원인을 보고 해체하도록 남겨 둔다.
  **기동 시점에도 같은 대조를 한다.** 컨테이너 (에이전트 · 사이드카) 를 만든 직후, 띄우기 전에 같은
  기동 인자로 같은 대조를 돌린다. 어긋나면 컨테이너를 지우고 `RT_001` (`details.kind` 는 `hardening`,
  `details.fields` 는 필드 이름, 재시도 불가) 로 기동이 실패한다 — 설정을 조용히 버리는 호스트 (pids
  cgroup 이 없어 PID limit 이 빠짐) 가 다음 control plane 재시작에 모든 배포를 `lost` 로 만드는 대신
  배포 시점에 드러난다. 여기서 컨테이너 · 볼륨 · 이미지 inspect 가 실패하면 불일치가 아니다 — 컨테이너를
  지우고 사유가 예외 종류 이름인 재시도 가능한 `RT_001` 로 기동이 실패한다 (재부착은 여전히 불일치로
  읽는다). 재시작이 여기에 걸리면 실패한 재시작으로 센다. 기동마다 컨테이너 inspect 가 한 번, 볼륨마다
  한 번, 이미지 inspect 가 한 번 더 든다.
  선언으로 다시 만들 수 없는 배포 (매니페스트가 없거나 그래프에서 노드가 빠짐) 도 `lost`("cannot
  rebuild from declarations")가 되고 신원이 회수된다.
- **에이전트는 포트를 게시하지 않는다.** 내부 네트워크에서는 포트를 게시할 수 없으므로 control plane 은
  그 네트워크에서의 컨테이너 주소로 Control API 에 닿고, 재시작 뒤 재부착도 주소를 다시 구한다. control
  plane 이 그 주소에 닿아야 한다: 에이전트 네트워크 안에서 돌리거나, 그 네트워크의 브리지를 가진 Linux
  호스트에서 돌린다.
- **에이전트는 여전히 호스트에 닿는다.** 여느 브리지 네트워크처럼 에이전트 네트워크의 게이트웨이
  주소로 닿는다 — 모든 인터페이스에서 받는 호스트 서비스는 프록시가 보지 못하는 출구다.
  `deployments/docker/isolate-agent-network.sh apply <network>` (root) 로 닫는다: 에이전트가 호스트로
  여는 연결은 막고, 호스트가 연 연결의 응답은 통과시키므로 control plane 은 계속 에이전트에 닿는다.
  [runbook](runbooks/access-control.md#호스트-게이트웨이-닫기) 참조. 프록시를 켰는데 control plane 이
  루프백이 아닌 주소에 바인드하면 기동 시 경고한다 — 그 자신이 그런 서비스이기 때문이다.

`runtime.egress_proxy` 가 없으면 에이전트는 예전처럼 루프백에 포트를 게시하는 일반 네트워크에 있다.

목적지는 매니페스트에 선언한다 — 호스트 또는 `host:port`, 와일드카드·스킴·경로는 받지 않는다:

```yaml
spec:
  runtime:
    egress: [api.search.example.com, feeds.example.com:8443]
```

프록시 프로세스 설정:

| 변수 | 의미 |
|---|---|
| `AAESTRO_ACCESS_URL`, `AAESTRO_ACCESS_ENFORCER_TOKEN` | 레지스트리 — 둘 다 필수, 없으면 기동 거부. 요청 헤더에 실을 수 없는 토큰 (latin-1 밖의 글자 · 제어 문자 · 양끝 공백) 도 기동 거부 (`CFG_001`, 설정 이름만 싣는다) |
| `ANTHROPIC_API_KEY` | 프록시가 모델 호출에 붙이는 키 |
| `AAESTRO_EGRESS_ANTHROPIC_UPSTREAM` | 모델 호출이 가는 곳 (기본 `https://api.anthropic.com`) |
| `OPENAI_COMPAT_API_KEY` | 프록시가 `openai-compat` 호출에 `Authorization: Bearer` 로 붙이는 키. 키가 필요 없는 로컬 서버도 자리는 채운다. 설정했는데 공백뿐인 provider 키는 기동을 거부한다 (`CFG_001`) — `ANTHROPIC_API_KEY` 도 같다 |
| `AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM` | `openai-compat` 호출이 가는 곳 — **`/v1` 앞까지**: `https://api.openai.com`, `http://vllm:8000`, `https://gateway.example.com/llm`. 기본값이 없다. 키와 함께 두거나 둘 다 두지 않는다. 하나만 있거나 `/v1` 로 끝나면 기동을 거부한다 (`CFG_001`). 아래 평문 `http` 규칙이 적용된다 |
| `AAESTRO_EGRESS_DECISION_PROVIDERS` | 프록시가 종단하는 결정 provider — 설정 `decision.providers` 와 같은 모양의 JSON 객체 (`{"jev": {"kind": "jev", "base_url": "https://api.typesafe.ai", "locales": ["en"]}}`). 프록시는 설정 파일을 읽지 않으므로 배포가 같은 블록을 넘긴다. 없으면 결정 provider 를 종단하지 않는다 (`404`). 형식이 틀리면 기동을 거부한다 (`CFG_001`, 값은 되비추지 않는다) |
| `AAESTRO_EGRESS_DECISION_KEY_<NAME>` | 그 provider 호출에 `Authorization: Bearer` 로 붙이는 키 — `<NAME>` 은 provider 이름 대문자, `-` 는 `_` (`jev` → `AAESTRO_EGRESS_DECISION_KEY_JEV`). 키가 없는 provider 는 기동을 거부한다 (`CFG_001`). 평문 `http` `base_url` 은 그 provider 의 `allow_plaintext: true` **와** 목적지의 `AAESTRO_EGRESS_PRIVATE_DESTINATIONS` 명시가 둘 다 필요하다 — 루프백도 같다. 아래 전역 스위치는 결정 provider 에 쓰이지 않는다 |
| `ANTHROPIC_API_KEYS`, `OPENAI_COMPAT_API_KEYS`, `AAESTRO_EGRESS_DECISION_KEYS_<NAME>` | 단수 키 대신 쓰는 자격 풀 — 쉼표로 나눈 키들. 프록시가 차례로 돌려 쓰고, `429` 를 받은 키는 응답의 `retry-after-ms` / `retry-after` (초. 날짜이거나 읽을 수 없으면 60초, 최대 3600초) 만큼 쉬게 한 뒤 같은 요청을 쉬지 않는 다음 키로 한 번 더 보낸다. 모든 키가 쉬는 중이면 가장 먼저 풀리는 키로 요청을 한 번 보내고 그 응답 (`429` 포함) 을 그대로 돌려준다 — 그 사이 다른 키가 풀려도 재전송하지 않는다. 나중에 온 `429` 가 진행 중인 쉬는 시간을 줄이지는 않는다. 스트리밍 응답은 헤더가 오면 성공으로 보고, 권한 판정은 그대로 요청당 한 번이다. 돌려주는 헤더 · 오류 본문에서는 풀의 모든 키를 가린다. 같은 provider 의 단수 · 복수를 함께 두거나 (단수가 빈 값이어도) 목록에 빈 항목 · 같은 키가 반복되면 기동을 거부한다 (`CFG_001`, 키는 되비추지 않는다). `AAESTRO_EGRESS_DECISION_PROVIDERS` 의 어느 provider 와도 맞지 않는 `AAESTRO_EGRESS_DECISION_KEY_*` / `AAESTRO_EGRESS_DECISION_KEYS_*` 이름도 같다 — 에러에는 값이 아니라 설정 이름이 실린다. provider 별 쉬는 키 수는 게이지 `aaestro_egress_key_cooldown{provider}` (결정 provider 는 `decision:<name>`), 키를 넘길 때마다 WARN 이 `key_id` / `next_key_id` — 키 SHA-256 의 앞 8자리, 키 자체는 아님 — 를 남긴다 |
| `AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM` | `true` 이고 목적지가 `AAESTRO_EGRESS_PRIVATE_DESTINATIONS` 에도 **있을 때만** 평문 `http` 를 받는다 — 사설망의 테스트 대역용. 요청마다 이름을 풀어 사설 주소로만 붙고, 목록의 이름이 공인 주소로 풀리면 거부한다(`502`). 공인 주소로는 설정을 어떻게 해도 평문이 나가지 않는다 |
| `AAESTRO_EGRESS_PORT`, `AAESTRO_EGRESS_PROVIDER_PORT` | CONNECT 창구와 provider 창구 (기본 `8080`, `8081`) |
| `AAESTRO_EGRESS_MODE` | `enforce`(기본) 또는 `record` |
| `AAESTRO_EGRESS_PRIVATE_DESTINATIONS` | 사설 주소로 풀려도 되는 목적지, 쉼표로. 사설 목적지 규칙은 평문 `http` upstream 에만 적용된다 — 운영자가 설정한 `https` upstream 은 주소 검사를 하지 않는다. 적힌 그대로 비교한다 — 비ASCII 호스트는 ASCII (`xn--…`) 형태로, 주소는 표준형 (`93.184.216.34`, `2001:db8::1`, 포트가 붙으면 `[2001:db8::1]:8443`) 으로 적는다 |

응답: 거부된 목적지는 `403`(`ACC_001`), 레지스트리에 닿지 않고 캐시도 없어 판정하지 못하면
`503`(`ACC_002`), 형식이 틀린 CONNECT 권한부 · 목적지는 신원 확인보다 먼저 레지스트리에 묻지 않고 `400` (`VAL_002`) 이며, 신원이 없거나 모르는 신원이면 CONNECT 는 `407`, provider 창구는 `401` 이다.
해석용으로 인코딩할 수 없는 호스트 이름 — 63자를 넘는 레이블, 빈 레이블 (`a..b`), IDNA 로 바꿀 수 없는 글자,
역슬래시 (해석기가 `\105` 같은 DNS 이스케이프를 풀어 다른 이름을 찾는다) — 은
형식이 틀린 CONNECT 목적지로 본다. 모델 · 결정 provider 의 upstream 이 그러면 기동을 거부하고 (`CFG_001`, 설정
이름만 싣는다), `https` upstream 은 올바른 이름으로 디코드되지 않는 `xn--` 이름도 같다. 다른 이유로 요청을 만들 수
없는 upstream URL (경로의 제어 문자, `https://999.1.1.1`) 도 기동을 거부하되 문구가 다르다 — 예외로 `https://` 앞에 공백이 든 URL 은 기동하고
요청마다 `502` 다. 쿼리나 조각이 든 upstream URL 은 빈 것 (`https://h?`, `https://h#`) 도 기동을 거부한다. 요청마다 읽는 원격 MCP
서버의 선언 URL 에 인코딩할 수 없는 이름이 있으면 `502` (`NET_001`) 다. provider upstream 과 MCP URL 의 그 밖의
비ASCII 이름은 쓸 수 있고 ASCII (`xn--…`) 형태로 나간다. CONNECT 는 다르다: 요청 줄을 latin-1 로 읽으므로 UTF-8 로
보낸 비ASCII 이름은 거절되거나 다른 이름으로 판정된다 — `xn--…` 형태로 보낸다. 끝 점이 붙은 숫자 주소 (`93.184.216.34.`) 도 형식이 틀린 목적지다 (`400`). CONNECT 는 ASCII 형태로 판정 · 기록 ·
해석하고, 주소는 표준형으로 판정 · 기록한다 (#1312). ASCII 형태가
예약 이름 `.invalid` 인 목적지 (`x.invªlid`) 는 `403` (`ACC_001`) 이다. 설정 형식이
틀리면 기동을 거부하고(`CFG_001`), 판정 피드나 두 창구 중 하나가 끝나도 프로세스가 멈춘다 — 재시작
정책 아래에서 돌린다.

provider 창구는 라우팅 전에 호출자를 확인한다 — 신원이 없는 요청은 경로 · 메서드 · 슬래시와 무관하게
같은 `401` 이고, 문서 경로 (`/docs`, `/redoc`, `/openapi.json`) 는 닫혀 있다. 열린 곳은
`GET /v1/providers` 하나다. 신원 판정은 엔드포인트 허용 검사보다 먼저라서, 막힌 엔드포인트도
레지스트리에 닿지 않는 동안에는 `503` (`ACC_002`) 이고, 위조한 신원은 허용 · 막힌 엔드포인트
어디서나 같은 `401` 이다.

**사설 주소.** 프록시는 외부 네트워크에 있으므로 에이전트가 닿지 못하는 곳 — 클라우드 메타데이터 주소,
호스트의 서비스 — 에 닿을 수 있다. 사설·루프백·링크 로컬·공유(CGNAT) 주소로 풀리는 목적지는 — NAT64 (`64:ff9b::/96`) 주소 안의 IPv4 가 그런 경우도 —
`AAESTRO_EGRESS_PRIVATE_DESTINATIONS` 에 없으면 거부하고, 프록시는 확인한 주소로 연결하므로 판정과 연결
사이에 이름이 다른 주소로 바뀌지 못한다.

**기록 모드.** `record` 는 거부를 로그(`egress denied but recorded only`)로 남기고 통과시킨다. 강제하기
전에 선언되지 않은 목적지를 드러낼 때 쓴다. 신원이 없거나 모르는 신원, 판정할 수 없는 경우는 두 모드
모두 거부한다 — 기록할 에이전트가 없다.

#### 원격 MCP 도구

프록시는 원격 MCP 서버(`url` 이 있는 `streamable-http`)도 종단한다. `runtime.egress_proxy` 를 켜면 agentd 는
선언된 URL 대신 `http://<proxy>:8081/mcp/<server>` 로 접속하고, 서버 자격 자리에 자기 신원을 싣는다. 프록시는
요청마다:

1. 신원으로 에이전트를 알고 **그 에이전트의 선언**에서 서버 URL 과 `auth.token_env` 를 찾는다 — 요청은 서버
   이름만 담으므로 에이전트가 프록시의 자격을 다른 주소로 보내지 못한다
2. `server/tool` 이 target 규칙을 어긴 `tools/call` 은 판정을 묻기 전에 `400` (`VAL_002`) 으로 거절하고 (하나라도 있으면 배치 전체), 서버 호스트를 `egress` 로, `tools/call` 마다 `server/tool` 을 `mcp_tool` 로 판정한다
3. 신원을 떼고 자격을 붙여, 확인한 주소로 연결한다

도구 하나를 회수하면 그 도구의 다음 호출이 거부되고 같은 서버의 다른 도구는 계속 동작한다:

```json
{"agent": "researcher", "kind": "mcp_tool", "target": "corp/search", "reason": "incident 311"}
```

거부된 도구 호출은 JSON-RPC 에러(`ACC_001: mcp_tool denied: corp/search`)로 답하고, 에이전트에는
`MCP_003` 으로, 사유는 `details.detail` 에 실려 닿는다. 거부된 호출이 섞인 배치는 통째로 거부한다
(`403`). 에이전트가 선언하지 않은 서버는 `404` 다.

이를 위해 프록시에 설정이 둘 더 필요하다:

| 변수 | 의미 |
|---|---|
| `AAESTRO_REPO_ROOT` | 읽기 전용으로 마운트한 선언 — 없으면 원격 MCP 호출은 `404` |
| `AAESTRO_EGRESS_MCP_TOKENS` | 프록시가 MCP 서버에 보내도 되는 자격 이름, 쉼표로. 각 값은 프록시 env 에 둔다 |
| `AAESTRO_REGISTRY_ROOT_<TYPE>` | 선언의 `registry.roots` 항목 (`AGENTS`, `GRAPHS`, `GROUPS` …), `AAESTRO_REPO_ROOT` 기준 상대 경로. 없으면 기본 배치. 프록시는 설정 파일을 읽지 않으므로 배포가 설정한 루트를 실어 준다. 모르는 종류 · 빈 값 · `AAESTRO_REPO_ROOT` 없는 루트는 기동을 거부한다 (`CFG_001`) |

**목록에 있는 자격 이름만 보낸다.** 선언이 다른 비밀을 `auth.token_env` 로 적으면 그 값 대신
`502`(`CFG_002`) 로 답한다. 목록에도 프록시가 다른 용도로 쥔 비밀은 올리지 못한다 — `ANTHROPIC_API_KEY`, `OPENAI_COMPAT_API_KEY`, 그 `…_KEYS` 목록이나
`AAESTRO_*` 이름이 있으면 기동을 거부한다(`CFG_001`). 원격 MCP 서버는 `https` 여야 한다: 평문 `http` 는
`AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM=true` 이고 **동시에** 그 서버가 `AAESTRO_EGRESS_PRIVATE_DESTINATIONS`
에 있을 때만 받고, 아니면 거부한다(`502`). 스위치 하나로는 아무것도 열리지 않으므로 운영 설정에 스위치가 남아
있어도 공인 호스트로 자격이 평문으로 나가지 않는다. 사설 주소로 풀리는 서버는 여느 목적지처럼 그 목록에 있어야
한다.

**세션은 한 에이전트와 한 서버의 것이다.** 모든 에이전트가 같은 프록시 자격으로 서버에 닿으므로 서버는 세션
주인을 가리지 못한다. 프록시는 돌려주는 `mcp-session-id` 마다 발급받은 에이전트·서버로 서명을 붙이고,
들어올 때 서명을 확인해 벗긴다. 다른 에이전트가, 다른 서버에 쓰거나, 고친 세션 id 는 `404` 다 — MCP
명세가 모르는 세션에 정한 응답이다. 서명 키는 프록시의 레지스트리 자격에서 끌어내므로 프록시를 재시작해도 세션이
유지된다.

배포는 원격 MCP 자격을 에이전트 env 에 넣지 않는다. 검증이 해석할 수 있도록 평소처럼 스코프에
선언한다(`env_allowlist` 와 그룹 또는 global `secrets` 목록). 원격 서버의 `auth.token_env` 를 stdio 서버의
`env_allowlist` 에 함께 적으면 매니페스트를 거부한다 — 프록시가 쥔 자격이 컨테이너 안 프로세스로 간다.

닿지 않는 것: stdio MCP 서버는 에이전트 컨테이너 안에서 돌기 때문에 도구 하나씩 판정하지 않는다 — 외부 효과는
프록시의 목적지 판정을 거치고, 로컬 효과는 실시간 통제 대상이 아니다.

**agentd 가 이제 선언된 MCP 세션을 연다.** 도구가 카드에 광고되고 첫 태스크부터 실행된다. 필수 서버가
실패하면 기동이 멈추고(`MCP_001`), 리로드는 떠 있는 세션을 유지한다.

#### MCP 사이드카

`sidecar` 로 선언한 서버는 에이전트 하나가 소유하는 별도 컨테이너에서 돈다:

```yaml
spec:
  mcp:
    servers:
      - name: browser
        transport: streamable-http
        sidecar:
          image: mcp/playwright:1.2.0   # 고정 태그
          resources: {cpu: "0.5", memory: 512Mi}
          port: 8000                    # 기본값
          path: /mcp                    # 기본값
        allowed_tools: [navigate, screenshot]
```

runtime 이 에이전트보다 먼저 해시 이름 (`aaestro-` + 16진수 20자) 으로 띄우고, 배포를 해체하거나 되감을 때 지운다.
주소는 배포 저장소의 이름 표에서 나온다 — 사이드카는 URL 을 선언하지 않는다. 배포가 이름의 해시에 들어 있어
한 에이전트의 두 배포는 각자 사이드카를 띄우고 서로의 것을 건드리지 않는다. runtime 은 그 주소를 에이전트
컨테이너에 `AAESTRO_MCP_SIDECARS` (JSON, 서버 → 호스트. 예약된 `AAESTRO_*` 키라 매니페스트가 적을 수 없다) 로
넣고, 프록시 없는 에이전트는 그것에서 사이드카 주소를 읽는다 (깨진 값은 `CFG_001`, 없으면
`AAESTRO_DEPLOYMENT_ID` 로 옛 이름을 계산한다). 프록시는 레지스트리의 답에서 주소를 얻는다
([`POST /v1/access/identities`](#post-v1accessidentities--강제-지점) 참조).

- **자기 네트워크.** 한 배포의 한 에이전트 사이드카는 에이전트 네트워크가 아니라 내부 네트워크
  (사이드카처럼 해시 이름) 에 있다. `runtime.egress_proxy` 를 켜면 거기 함께 붙는 컨테이너는 프록시뿐이다: 에이전트는 원격 서버처럼
  `…/mcp/<server>` 를 부르고, 프록시가 `tools/call` 마다 `mcp_tool` 을 판정한다. 도구 하나를 회수하면 그
  도구의 다음 호출이 거부되고 같은 서버의 다른 도구는 계속 동작하며, 아무것도 재시작하지 않는다. 사이드카는
  바깥 목적지가 아니므로 `egress` 판정은 없다. 프록시가 없으면 소유 에이전트의 레플리카가 그 네트워크에 직접
  붙고, 다른 에이전트는 여전히 닿지 못한다.
- **프록시를 붙여야 한다.** `runtime.egress_proxy.container` 에 프록시 컨테이너 이름을 적는다. runtime 이
  사이드카 네트워크마다 그 컨테이너를 `connect_url` 의 호스트 이름으로 붙인다. 이 설정 없이 프록시 뒤에서
  사이드카를 쓰는 그래프는 거부한다(`CFG_001`) — 에이전트를 사이드카에 직접 이으면 도구 판정이 에이전트
  컨테이너 안의 검사로 떨어지기 때문이다.
- **에이전트와 같은 방호.** 에이전트와 사이드카는 같은 경화 집합을 한 곳(`runtime/spec.py`)에서 가져온다. uid 1000, 쓸 수 있는 `/tmp`(`HOME` 도 여기)만 둔 읽기 전용 루트 파일시스템,
  `cap-drop ALL`, `no-new-privileges`, PID 상한, PID 1 의 init 프로세스(`--init` — `SIGTERM` 을 전달하고
  좀비를 거둬, 기동 직후의 정지가 정지 유예를 다 쓰지 않는다). init 이 경화 집합에 들기 전에 만든
  컨테이너는 첫 재부착에서 `Init` 대조에 걸려 다른 경화 불일치와 같이 다뤄진다. 네트워크는 다르다 — 에이전트 자신의 control·(선택)
  A2A 포트는 루프백에 바인딩하고, 사이드카는 포트 매핑이 전혀 없다. 선언하지 않은 리소스는 에이전트
  기본값(CPU 1, 1Gi)이고, 사이드카는 레플리카 수와 무관하게 하나씩 그룹 quota 에 합산된다.
  배포는 사이드카를 세우기 전에 에이전트와 사이드카의 몫을 예약하므로, 사이드카를 세우는 동안 들어온
  다른 기동도 그 몫을 센다. 실패 · 취소된 기동은 되감기가 사이드카를 지울 때까지 그 몫을 계속 센다 (#908).
  control plane 재시작 뒤의 재부착이 사라진 사이드카를 다시 세울 때도 quota 로 거절하지 않고
  사이드카 몫을 먼저 예약한다 — 선언 몫으로 잡고, 떠 있는 사이드카는 선언과 실제 한도 중 큰 쪽으로
  넓힌다 (읽지 못하면 선언 그대로). 레플리카를 넘겨받으면 읽어 낸 실제 몫이 그 자리를 잇고, 배포가
  lost 로 남으면 해체가 사이드카를 지울 때까지 그 몫을 센다. 되살리고 예약하는 것은 배포 기록의
  에이전트뿐이다 — 배포 뒤 그래프에 더해진 에이전트는 그 배포가 띄우지 않고 해체도 치우지 않는다 (#1041).
  재부착은 **시작할 때** 다시 붙일 `ready` 배포 중 선언을 읽을 수 있는 것의 레플리카 · 사이드카 선언 몫도 quota 로 거절하지
  않고 먼저 잡는다 — 재부착이 한 배포를 기다리는 동안 들어온 기동이 아직 넘겨받지 않은 레플리카와 아직
  차례가 오지 않은 배포를 센다. 배포의 처리가 끝나면 (붙임 · lost · 되돌림 · 예외 · 취소) 레플리카 몫은
  놓고 (넘겨받은 레플리카는 실제 몫이 센다), 사이드카 몫은 위의 사이드카 되살리기가 시작됐으면 그쪽이
  이어받고 아니면 놓는다. 재부착이 잡지 않은 예약 (이미 있던 것 · 그 사이 해체가 다시 잡은 것) 은
  건드리지 않는다. 읽지 못한 그래프 · 매니페스트는 세지 못한다 — 그 몫만 빠지고 WARN
  (`deployment not prereserved, graph unreadable` · `agent not prereserved, manifest unreadable`) 을
  남긴다 (#1050).
- **환경.** 서버의 `env_allowlist` 만, 그리고 프록시가 켜져 있으면 소유 에이전트의 `HTTPS_PROXY` — 사이드카의
  바깥 호출은 그 에이전트의 신원으로 목적지마다 판정된다. 프록시가 없으면 사이드카에는 바깥 길이 없다.
- **평문 http, 사설 주소만.** 사이드카는 자격을 싣지 않으므로(사이드카에는 `auth` 를 선언할 수 없다) 프록시는
  `http` 로 부르고, 사설 주소로 풀릴 때만 보낸다.
- **해체와 업그레이드.** 해체는 배포의 사이드카와 네트워크를 지운다. 지우지 못하거나 (이 배포의 사이드카 네트워크 포함),
  목록을 읽지 못하거나, 라벨을 읽지 못한 사이드카는 남고 배포는 `lost` 가 된다 (되감긴 기동도 같다). 다시 해체한다. 이름 표의 그 배포 행은
  `stopped` · `failed` 로 끝나면 지우고 `lost` 인 동안 남긴다. 배포 id 도입 전에
  뜬 사이드카는 옛 이름 (`aaestro-<agent>--mcp-<server>`) 을 쓴다 —
  [업그레이드 runbook](runbooks/recovery.md#배포별-이름으로-업그레이드) 참조.
- **재시작.** 오류로 끝난 사이드카는 Docker 가 다섯 번까지 다시 띄운다. control plane 이 재시작하면 재부착이
  사라지거나 멈췄거나 기동 인자(경화 · 네트워크 · 마운트)와 어긋난 사이드카를 새로 세운다. 되살리지
  못하면 배포는 `lost` ("mcp sidecars not restored") 가 되고, 아무것도 붙이지 않으며 그 에이전트 신원을
  회수한다. 새로 세우는 사이드카도 띄우기 전에 같은 대조를 거친다 (`RT_001`,
  `kind: hardening`). agentd 는 아직 뜨는 중인 사이드카를 10초쯤 기다린다 — 원격 서버는 기다리지 않는다.

### A2A 강제

레지스트리가 없으면 피호출자는 runtime 이 **그래프의 모든 에이전트에게** 준 키로 서명한 HMAC 토큰을
확인한다 — 누구든 다른 에이전트 행세의 토큰을 만들 수 있다. 레지스트리가 있으면 피호출자가 호출마다
직접 판정한다:

1. 호출자는 **자기 신원**으로 인증해 피호출자 하나에 쓸 **표**를 레지스트리에서 받는다. 표는 5분
   살고, 만료 30초 전까지 재사용한다.
2. 호출자는 표를 `x-aaestro-a2a-ticket` 에 실어 보낸다. 호출자 신원 자체는 피호출자에게 가지 않는다.
3. 피호출자의 A2A 서버는 **자기 신원**으로 인증해 표를 레지스트리에 보낸다. 레지스트리는 다른
   피호출자의 표, 호출자가 피호출자와 다른 배포인 표 (배포 간 직접 호출은 거절하고 권한 에이전트만 예외 — #933),
   만료된 표, 호출자 신원이 폐기된 표를 거부하고, 그 밖에는 (호출자, 피호출자) 에 대해
   `a2a` 를 판정한다.
4. 거부 — 또는 레지스트리에 닿지 않고 캐시도 없어 판정하지 못한 경우 — 는 태스크가 에이전트에 닿기
   전에 `A2A_004` 다. 피호출자는 판정을 캐시하고 자기 신원으로 변경 알림을 따라가며, 표의 만료를 넘겨
   캐시하지 않는다.

그래서:

- **연결을 회수하면 떠 있는 호출자의 다음 호출부터 적용된다.** 되돌리면 재배포 없이 호출이 돌아온다.
  아무것도 재시작하지 않는다.
- **호출자 쪽 검사를 건너뛰어도 소용없다.** edge token 으로, 다른 에이전트 이름으로, 또는 표 없이 포트를
  직접 부르면 피호출자가 거부한다.
- **표는 다른 곳에서 쓸모가 없다.** 표는 신원이 아니다: Memory Service 는 받지 않고, 다른 에이전트는
  피호출자가 달라 거부한다.

호출자도 선언된 연결을 먼저 확인한다 — 왕복을 아끼고 로컬에서 분명한 `A2A_004` 를 주지만, 그 검사는
편의이지 경계가 아니다.

레지스트리가 있든 없든 에이전트의 A2A 포트가 답하는 것은 둘뿐이다: 에이전트 카드
(`GET /.well-known/agent-card.json`, 자격 없이 읽는다) 와 `POST /` 의 JSON-RPC.

- **새 태스크만 받는다.** 처리하는 요청은 `SendMessage` 와 `SendStreamingMessage` 뿐이고, 태스크를
  만들기 전에 호출자를 확인한다 — 유효한 토큰이나 표가 없는 요청은 피호출자에 태스크를 만들지 못하고
  에이전트에 닿지 않는다.
  거절한 send 는 `-32004` 와 코드 · 피호출자만 실은 고정 메시지로 답한다 —
  `[a2a:A2A_004] a2a call not admitted by planner`, 레지스트리에 닿지 못했으면 `[network:ACC_002] …`.
  요청 헤더의 호출자 이름은 확인되지 않은 주장이라 응답에도 로그에도 싣지 않고, 이 거절은 ERROR 로
  남지 않는다 — 레지스트리가 피호출자 자신의 자격을 거절한 `misconfigured` (운영자가 고칠 설정) 만
  ERROR 다. 그것도 상태가 나빠질 때 한 번 (그 뒤 레지스트리가 새로 확인한 통과가 있으면 다시 — 캐시 적중은 세지 않는다) 이고 그다음은 세기만 한다
  (#744, #773). 자격을 통과한 호출자도 본문이 깨졌거나 (`[validation:VAL_001]` · `[validation:VAL_002]`)
  위임 체인이 너무 깊으면 (`[a2a:A2A_005]`) 태스크를 만들기 전에 같은 `-32004` 로 거절하고
  `malformed` · `too_deep` 으로 센다 (#773).
- **요청 본문은 1 MiB 까지다** (`A2A_BODY_MAX_BYTES`). 상한은 호출자 확인보다 먼저 본다. 응답은 HTTP `200` 의
  `-32600` ("request body too large") 이고 `malformed` 로만 세며 연결을 닫는다 (`connection: close`, #744).
  상한을 넘은 요청만 헤더로 호출자를 확인하고 (이 확인은 세지도 남기지도 않는다), 받아들이는 호출자의 본문만
  [에러](#에러) 의 한도 안에서 읽어 버린다. 받아들이지 않거나 판정할 수 없으면 더 읽지 않는다. 호출자
  에이전트는 넘는 위임을 아예 보내지 않는다 (`VAL_002`, `too_large` — 재시도하지 않고 circuit breaker 에 세지
  않는다).
- **태스크를 다시 읽거나 취소할 수 없다.** `GetTask`, `ListTasks`, `SubscribeToTask`, `CancelTask`,
  push 알림 설정 요청, `GetExtendedAgentCard` 는 "This operation is not supported" (`-32004`) 로
  거절한다. 응답은 누가 묻든, 어떤 task id 든 같으므로 태스크가 있는지 알려 주지 않는다.
- **위임 태스크는 호출자가 기다리기를 멈추면 멈춘다.** 메시지는 호출자의 마감 (`config.timeout_s` —
  호출자의 A2A 호출 timeout, 기본 120초) 을 싣는다. 피호출자는 그것으로 자기 태스크 상한을 줄이기만 하고
  늘리지 않으며, 마감을 넘긴 태스크는 `TO_001` 로 실패한다. 양수가 아닌 마감은 `VAL_002` 다.
- **위임 태스크는 피호출자의 동시 실행 상한을 함께 쓴다.** Control API 태스크처럼 `max_concurrent_tasks`
  칸을 기다리고, drain 중인 에이전트는 시작하지 않는다. 시작 전에 거절된 태스크 — 칸을 기다리다 마감이
  지남 (`TO_001`), drain 중 (`RT_005`) — 는 `details.started: false` 를 싣고, 호출자는 이를 `A2A_001`
  (재시도 가능) 로 받는다. 태스크를 보낸 뒤의 실패는 시작 여부를 알 수 없어 `A2A_003` (재시도 없음, circuit breaker 가 센다) 이다 — 종결 상태 없이 끝난 응답, 호출 timeout, 스트림 도중 연결 끊김, 해석할 수 없는 스트림 프레임. 태스크를 보내기 전의 일시 장애 (연결 실패, AgentCard 의 5xx · 408 · 429, 스트림 요청의 408 · 429 · 503 거절, 연결 수립 실패로 보는 raw 소켓 errno — `ECONNREFUSED` · `EHOSTUNREACH` · `ENETUNREACH` · DNS 실패. 뒤의 errno 둘은 연결 뒤에도 드물게 날 수 있으나 감수한다) 만 `A2A_002` (재시도 가능) 다. 영구 오류 (4xx, 해석할 수 없는 AgentCard) 는 `details.cutoff` 없는 `A2A_003` 이다 — 다시 보내도 같은 답이다. 스트림의 그 밖의 5xx 는 끊김이다. 시작한 뒤의 실패는 피호출자가 retryable 로 표시해도 `A2A_003` 그대로다 —
  부수효과가 났을 수 있다. peer 를 기다리는 동안에는 칸을 놓으므로, 같은 에이전트로 되돌아오는 위임이
  교착하지 않는다.
- **기존 태스크에 메시지를 이을 수 없다.** `taskId` 를 지정한 send 도 같은 응답으로 거절한다. 위임은
  늘 새 태스크다.
- **태스크 store 는 끝난 태스크를 쥐지 않는다.** 태스크를 실행 중에만 들고, 완료·실패·거부되면
  store 에서 버린다 — 결과는 응답으로만 간다. 에이전트 안에서 취소로 끝난 실행은 `canceled` 태스크로
  답하므로 SDK 내부의 활성 태스크 레지스트리에도 남지 않는다 (#420).
- **거절은 피호출자가 센다.** `aaestro_a2a_refusals_total{callee, reason}` 이 피호출자가
  돌려보낸 요청을 사유별로 센다 — `no_credential`, `denied`, `unreachable` (레지스트리에 닿지 못함 — 호출자는 `A2A_004` 가 아니라 재시도 가능한
  `ACC_002` 를 받는다), `misconfigured` (레지스트리가 피호출자 자신의 자격을 거절 — 운영자가 고칠
  설정이고 상태가 바뀔 때 한 번 ERROR 로그), `malformed` (지나치게 긴 표도 여기서 센다), `too_deep`, `unsupported`. SDK 가 JSON-RPC 오류 코드로 거절한 요청도 센다 (#724) — 해석할
  수 없는 JSON, JSON-RPC 모양이 아닌 요청, 잘못된 params, 틀린 `A2A-Version` 은 `malformed`, 없는
  메서드는 `unsupported`. 응답 코드로 세므로 검사를 지난 뒤 SDK 가 낸 같은 코드도 든다. 위의 본문 상한 말고도 다음 넷은 SDK 에 닿기 전,
  호출자 확인보다 먼저 답하고 모두 `malformed` 로 세며 받은 값을 싣지 않는다: 해석할 수 없는 본문 (`-32700`, `id: null`),
  배치 — 최상위가 배열인 모든 요청 (`-32600`, `id: null`, #1296), 짝 없는 surrogate 가 든 요청 `id` (`-32600`, `id: null`, #1277), 짝 없는 surrogate 가 어느 자리든 (키 포함) 든
  `params` (`-32602`, #1296). SDK 가 직접 거절한 요청의 응답은 SDK 의 오류 코드와 요청 `id` 만 남기고
  나머지를 코드별 고정 오류로 바꾼다 — SDK 는 `data` 나 `message` 에 받은 값을 되싣는다 (#1304). 그런
  요청에 SDK 가 요청마다 남기는 로그 (일부는 traceback 이 붙은 ERROR) 는 버린다 — 집계는 메트릭이 한다.
  SDK 의 내부 오류는 그대로 ERROR 로 남는다. 호출자 이름은 라벨이 아니다 —
  확인되지 않은 주장이다. Control API 와 A2A 포트의 에이전트 카드는 둘 다 push 알림을
  광고하지 않는다 — 서버가 push 설정 요청을 전부 거절한다.

### `POST /v1/access/a2a/tickets` — 모든 에이전트

```json
{"callee": "planner"}
```

`201` 에 `{"ticket": "...", "callee": "planner", "expires_at": 1789381500.0}`. 표는 신원 증명이지
허가가 아니다: 회수된 연결에도 발급되며, 피호출자가 호출을 거부한다. 살아 있는 에이전트 신원이 아닌
bearer (모르거나 폐기된 신원, enforcer 토큰) 는 라우팅 전에 [인증](#인증) 의 `401` 이고, control plane
토큰은 라우트까지 닿아 `403` (`ACC_001`) 이다. 없는 피호출자는 `404` 다.

### `POST /v1/access/a2a/verify` — 피호출자

```json
{"ticket": "<호출자가 보낸 표>"}
```

```json
{"agent": "researcher", "decision": "allow", "decided_by": "declaration", "version": 42,
 "valid_until": 1789381500.0}
```

이 피호출자의 것이 아니거나, 호출자가 피호출자와 다른 배포인 (권한 에이전트 제외, 배포 간 직접 호출은 거절 — #933), 만료됐거나, 위조됐거나, 호출자 신원이 폐기된 표는 `200` 에
`"agent": null, "decision": "deny", "decided_by": "invalid-ticket"` 이다. bearer 는 살아 있는 에이전트
신원이어야 한다 — 아니면 라우팅 전에 [인증](#인증) 의 `401`, control plane 토큰이면 `403` (`ACC_001`).

### `POST /v1/access/a2a/runs` — 피호출자

```json
{"ticket": "<호출자가 보낸 표>", "run_id": "<위임 태스크의 run_id>"}
```

```json
{"agent": "researcher", "node": true, "version": 42, "valid_until": 1767225600.0}
```

표의 호출자가 그 run 의 노드인가 (#765). 위임 태스크의 `run_id` 는 호출자가 고른 값이라, 피호출자는
이 답이 `"node": true` 일 때만 기억 접근 (skill · `memory_search`) 에 그 run 을 싣는다 — 아니면 태스크는
run 없이 그대로 돈다. 표 검사는 `verify` 와 같다. 이 피호출자의 것이 아니거나, 만료됐거나, 위조됐거나,
호출자 신원이 폐기된 표, 호출자가 노드가 아닌 run (모르는 run · `direct-`), 표의 호출자 신원이 다른 그래프의
배포인 경우는 모두 `200` 에 `"node": false` 다 — 판정처럼 캐시된다. `valid_until` 은 표의 만료 (epoch 초,
쓸 수 없는 표면 `null`) 다: 답이 표에 기대므로 피호출자는 변경 알림이 건강해도 캐시된 참여를 표의 만료 뒤에
쓰지 않는다. `valid_until` 없는 `"node": true` 는 형태 오류로 보고 노드가 아니다. control plane (레지스트리) 을 먼저
올린다: 옛 레지스트리는 `valid_until` 없이 `"node": true` 를 주므로, 새 강제 지점은 그런 호출마다
`access registry answer malformed` (ERROR) 를 남기고 레지스트리를 올릴 때까지
`aaestro_access_registry_reachable` 가 0 이 된다. 형식이 틀린 `run_id` 는 `400` (`VAL_002`).
bearer 는 `verify` 와 같이 피호출자 자신의 신원이다.

### `POST /v1/access/a2a/deliver` — 피호출자

```json
{"ticket_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "run_id": "<위임 태스크의 run_id>", "a2a_task_id": "<태스크 id>", "output": {"findings": "…"}}
```

```json
{"output": {"findings": {"summary": "…", "artifact_ref": "artifact://orchestrator--delivered/…", "tokens": 9120}}}
```

본문은 `{ticket_hash, run_id, a2a_task_id, output}` 이다 (`ticket_hash` 는 sha256 hex 64자, `caller` · 배포 필드는
`400` 으로 거절한다). 연결이 `response_budget` 을 선언하면 피호출자는 완료된 A2A 응답의 `output` 을 답하기 전에 여기로 넘긴다
(#372). 어느 호출자가 예산 대상인지는 runtime 이 넣는 `AAESTRO_A2A_BUDGETED` 로 안다 (이름만 — 예산 값은
control plane 만 안다). control plane 이 호출자 신원의 그래프에서 `caller → callee` 연결의 예산을 적용해
`{"output": …}` 로 돌려준다:

- 예산 안이거나 예산이 없으면 `output` 은 그대로다. 넘으면 최상위 값 중 큰 것부터
  `{summary, artifact_ref, tokens}` (`reference`, 요약은 앞 200자) 또는 `{summary, tokens}` (`truncate`) 로
  치환하고, `fail` 은 `VAL_002` (`details.kind: budget`) 이다. 같은 두 에이전트를 잇는 연결이 여럿이면
  `tokens` 가 가장 작은 것이 이긴다.
- `reference` 는 원문을 **호출자 배포의** 호출자 전달 디렉토리 (위 참조, 배포 간 호출이면 호출자 쪽) 에 쓰므로
  호출자만 읽는다. `orchestrator.state_artifact_root` 나 배포를 알 수 없으면 `GRAPH_001` 이다. 응답에 피호출자 자신이
  받은 원문을 가리키는 참조가 실리면 그 원문을 호출자 디렉토리로 복사하고 참조를 다시 쓴다 (원문이 없는 참조는 원시
  값으로 예산을 다시 받는다).
- bearer 는 피호출자 자신의 신원이다. 호출자 · 배포 · 그래프는 피호출자의 주장이 아니라 이 피호출자가 확인 (허용) 한
  표의 레지스트리 기록에서 정하고, 기록은 표 만료 + 태스크 최대 마감 (`VERIFIED_TICKET_KEEP_S`) 동안 남는다. 기록이
  없거나 만료됐거나 다른 피호출자의 것, 지어낸 해시, 회수된 호출자, 호출자 그래프에 연결 없음은 `403` (`ACC_001`) 이다.
  A2A 입구 (레지스트리 모드) 가 확인한 표 해시를 넘기고, 표가 없는 태스크는 원본 대신 `ACC_001` 로 실패한다.
  배포 너머로 불린 권한 에이전트는 연결 예산이 없다 — 응답은 원문 그대로 나간다 (#933).
  본문 상한은 4 MiB 다. 피호출자는 넘는 본문을 보내지 않는다 (`VAL_002`, `too_large`).
- 전달 실패는 태스크 실패다 — 피호출자는 원본을 대신 보내지 않는다. 마감은 태스크의 남은 시간 (`TO_001`) 이다.
- 토큰 모드 (레지스트리 없음) 배포가 `response_budget` 을 선언하면 `VAL_002` 로 거절한다 (배포 · 재부착 · 재시작
  모두) — 거기서는 호출자 이름을 믿을 수 없다.
- control plane (이 라우트) 을 먼저 올린다. 실행 중인 그래프에 예산을 더하려면 다시 배포한다: 피호출자의 env 는
  기동 때 정해지고, 옛 agentd 이미지의 피호출자는 이를 읽지 않아 예산 없이 답한다 (커스텀 이미지는 새 base 로
  다시 굽는다).

## 운영 시 알아 둘 것

- **한 에이전트가 여러 배포에서 돌 수 있다.** 배포마다 컨테이너 · 사이드카 · 토큰 · A2A 포트가 따로이고,
  run 은 제출한 배포에 묶인다 (run 기록의 `deployment_id`). 볼륨만 에이전트 이름으로 공유된다. 둘 이상의 배포가
  띄운 에이전트에 direct 요청을 보내려면 하나를 지목해야 한다 ([direct 요청](#direct-요청) 참조).
- **배포 중에는 편집이 막힌다.** 의도된 동작이다 — 컨테이너는 특정 선언으로 만들어졌고,
  파일이 따로 흘러가면 그 배포를 재현할 수 없게 된다.
- **살아 있는 시스템을 수정한다**는 것은: 새 버전을 배포하고 옛것을 해체하는 것이다.
  실행 중 배포의 in-place 패치는 지원하지 않는다.
- **재시작하면 다시 붙는다.** 기동 시 기록과 Docker 를 대조해 컨테이너를 health 감시까지
  포함해 다시 잡는다. 컨테이너가 사라진 기록은 조용히 지우지 않고 `lost` 로 표시한다.
  재부착은 기록된 A2A 포트도 할당기에 잡아 둔다 — 살아남은 컨테이너가 쥔 포트를 새 배포가 받지 못하고,
  `lost` 배포는 컨테이너가 실제로 제거될 때까지 쥔다 (기록된 포트를 다른 레플리카가 이미 쥐고
  있으면 그 배포는 `lost` 다). 다시 붙지 않은 배포 — `starting` 에서 끊겼거나, 처음부터든 이번
  재부착이 닫았든 `lost` 인 것 — 의 컨테이너는 그대로 남는다. 에이전트 라벨로
  찾아 `aaestro.deployment` 라벨이 그 배포를 가리키는 것만 넘겨받는다. 재부착 때 실행 중인 것은 지워질 때까지 호스트 · 그룹
  quota 와 그 deployer 의 상한에 센다. 종료된 것은 자기 몫이 없어 (사이드카 몫은 센다), 호스트가 재시작한 뒤 `lost` 배포의 종료된 에이전트가
  재배포를 막지 않는다. 상태는 한 번만 읽고, 읽지 못하면 실행 중으로 센다 (WARN
  `left agent container state unreadable; counted as running`). 실행 중이든 아니든 A2A 포트 (라벨 `aaestro.a2a_port`) 를 할당기에 잡고, 그 에이전트의 다음 정지
  (해체) 나 그 레플리카의 다음 기동이 지운다. 세기만 한다 — 요청을 보내지도 health 를 감시하지도 않고 신원도 되살리지
  않는다. 몫은 선언과 실제 한도 중 큰 쪽이다. 한도를 읽지 못하면 선언으로 세고 (WARN
  `left agent container limits unreadable`, `counted_by`), 매니페스트를 읽지 못하면 실제 한도로 호스트 합계와 deployer
  상한에만 센다 (WARN `left agent manifest unreadable; its containers counted by their limits`). 둘 다 읽지 못하면 세지
  못하지만 해체는 그래도 지운다. 라벨이 없는 컨테이너 (라벨 도입 전에 뜬 것) 는 넘겨받지 않고 WARN 으로
  알린다 — 해체는 그래도 지운다. 그런 컨테이너를 해체가 지우지 못하면 배포는 `stopped` 가 아니라
  `lost` 로 남는다.
  손상된 행은 자기 몫만 멈춘다. 배포 기록 행에 읽지 못하는 열 (깨진 JSON · 틀린 타입 · UTF-8 이 아닌 글 · 모르는 상태) 이
  있으면 저장된 상태가 무엇이었든 (`stopped` 포함) `lost` 로 읽힌다 — 목록 · 단건 · 배포 수 검사 모두. `error` 는
  `deployment row could not be decoded: <열 이름들>` 이고, 다시 붙지 않으며, 기동 때 신원을 회수하고 ERROR
  `deployment row could not be decoded; kept as lost until torn down` (`deployment_id`, `columns`, `error_code`) 를 남긴다.
  행은 해체 전까지 고쳐 쓰지 않는다: `DELETE /v1/deployments/{id}` 가 `aaestro.deployment` 라벨로 컨테이너를 찾아 (그 에이전트
  이름을 행 · `container_names` 에서 읽은 것에 더한다) 컨테이너 · 사이드카를 지우고 `stopped` 를 적는다. 손상된
  `container_names` 행은 그 과정에서 다시 적는다. 컨테이너나 라벨을 읽지 못하거나 에이전트 라벨이 없는 컨테이너가 있으면
  신원만 회수하고 행은 그대로 둔 채 `STOR_003` (`containers of a corrupted deployment could not be identified`) 으로
  실패한다. `graph` 열을 읽지 못한 배포는 그래프 선언을 `in_use` 로 붙잡지 않는다 (에이전트 선언은 이름이 있으면 보호된다). `deployer` 를 읽지 못한 기록은 운영자 것으로 보인다.
  상한 행이 손상된 deployer 는 `ready` 배포만 같은 방식으로 다룬다 (인증 절의 상한 문단 참조). 배포 id 가 글이 아닌 행이나
  저장소 전체 장애는 기동을 막는다 (`STOR_003`). [복구 런북](runbooks/recovery.md#lost-에-걸린-배포) 참조.
- **엔진이 아직 정리 중인 기동은 포트를 쥔다.** 컨테이너를 만드는 도중 배포가 실패하거나
  끊기면 엔진이 그 기동의 정리를 뒤에서 끝낸다. 그 전까지는 컨테이너가 생길 수 있고 A2A 포트도 예약된
  채 남는다. 되감긴 배포는 `failed` 가 아니라 `lost` 로 기록된다. 같은 에이전트의 새 배포는 막히지 않는다 —
  자기 이름을 갖는다. 정리가 끝나기를 기다린 뒤 `lost` 배포를 해체한다 (`stopped` 가 되며, 정리가 지우지
  못한 컨테이너는 그 해체가 지운다). 정리가 끝나기 전에 해체하면 `lost` 로 남는다.

## CLI 대응

| API | CLI |
|---|---|
| `POST /v1/runs` | `aaestro run --deployment <id> --input '{...}'` |
| `GET /v1/runs` | `aaestro run-list [--mode service]` |
| `POST /v1/runs/{id}/drain` | `aaestro run-drain <id>` |
| `POST /v1/runs/{id}/resume` | `aaestro run-resume <id>` |
| `GET /v1/runs/{id}/checkpoints` | `aaestro run-checkpoints <id> [--iteration N]` |
| `POST /v1/runs/{id}/fork` | `aaestro run-fork <id> --checkpoint <id> [--patch '<json object>'] [--run-id <new id>] [--iteration N] [--inherit-run-memory]` |
| `POST /v1/runs/{id}/steer` | `aaestro run-steer <id> "<text>" [--node <node>] [--by <who>]` |
| `GET /v1/runs/{id}/gate` | `aaestro run-gate <id>` |
| `POST /v1/runs/{id}/decisions` | `aaestro run-decide <id> --verdict approve\|reject\|edit [--by <who>] [--gate <id>] [--reason <text>] [--patch '<json object>']` |
| `POST /v1/agents` | `aaestro agent-create <file>` (발급된 키를 출력, `--json`) |
| `POST /v1/graphs` | `aaestro graph-create <file>` (발급된 키를 출력, `--json`) |
| `PUT /v1/agents/{name}/materials` | `aaestro agent-push <name> <directory>` |
| `POST` + `GET /v1/agents/{name}/image` | `aaestro agent-build <name> [--wait]` |
| `POST /v1/agents/{name}/invoke` | `aaestro agent-invoke <name> [--input '{...}'] [--timeout-s N] [--max-turns N] [--locale L] [--deployment <id>]` |
| `GET /v1/tasks` · `GET /v1/agents/{name}/tasks` | `aaestro agent-tasks [<name>] [--deployment <id>]` |
| `POST /v1/agents/{name}/steer` | `aaestro agent-steer <name> "<text>" [--task <ref>] [--by <who>] [--deployment <id>]` |
| `GET /v1/agents/{name}/steers/{id}` | `aaestro agent-steer-status <name> <steer id> [--deployment <id>]` |
| `POST /v1/sessions` | `aaestro session-create (--graph <key> \| --agent <key>) --input-key <key> [--deployment <id>] [--history-key <key>] [--reply-key <key>] [--result-key <key>] [--history-turns N] [--idle-close-s S] [--compactor <agent> --compactor-template <template>]` |
| `GET /v1/sessions` | `aaestro session-list [--status <status>]` |
| `GET /v1/sessions/{id}` | `aaestro session-show <id>` |
| `POST /v1/sessions/{id}/messages` | `aaestro session-send <id> "<text>" [--followup steer\|new_run\|ignore] [--message-id <id>] [--by <who>]` |
| `POST /v1/sessions/{id}/close` | `aaestro session-close <id>` |

`run-decide` 는 `--gate` 를 생략하면 run 이 기다리는 게이트를 먼저 조회해 그 게이트를 결정하고, `--by` 의 기본값은
`operator` 다. `aaestro run --deployment …` 로 run 을 기다리다 run 이 `waiting_human` 이 되면 멈추고 종료 코드 `3` 으로
끝난다 — 성공도 실패도 아니다. `run-gate` 와 `run-decide` 로 결정한다.

이 명령들은 `--control-url` 과 `--control-token` (또는 `AAESTRO_CONTROL_TOKEN`) 을 받는다.
`agent-push` 는 디렉토리를 읽되 `__pycache__` 같은 캐시 디렉토리는 건너뛰고 심볼릭 링크는
거절한다. `agent-build --wait` 은 빌드가 실패하면 로그 꼬리를 출력하고 0 이 아닌 코드로
끝난다. `agent-invoke` 는 동기 direct 태스크를 보내 태스크 timeout 에 여유를 더한 만큼 기다리고,
`run_id` · `task_id` · `agent` · `status` · `output` · `usage` · `error` 를 출력하며, 상태가
`completed` 가 아니면 0 이 아닌 코드로 끝난다. `--input` (여기와 `run`) 은 수가 유한한 JSON 객체여야
한다 — `NaN` · `Infinity` · 무한으로 넘치는 수 (`1e400`) 는 사용법 오류 (종료 코드 `2`) 이고 아무것도
보내지 않는다. 실행 도중 취소는 못 한다 (run id 가 응답과 함께 온다) —
취소하려면 `stream` 으로 보낸다. `stream` 은 응답 헤더 `x-aaestro-run` 으로 id 를 먼저 주고, 그 id 로
`POST /v1/runs/{run_id}/cancel` 을 부른다.

`agent-tasks` 는 서버의 답 (`tasks` · `unreachable` · `agentd_outdated`, 전체 조회는 `skipped` 도) 을 그대로
출력하고, `--deployment` 는 에이전트와 함께만 받는다. `agent-steer` 는 접수만 한다 — 영수증과 결말을 확인할
`agent-steer-status` 명령을 출력한다. steer 를 모르는 실행기 (501) 와 모호한 대상 (`ambiguous` ·
`replicas_unanswered`, 후보 `tasks` 포함) 은 0 이 아닌 코드로 끝나며 후자는 hint 를 함께 낸다 — 후보가 있으면
`--task <ref>` 로 다시 보내라는 것, `replicas_unanswered` 인데 후보가 비었으면 레플리카가 회복된 뒤 `agent-tasks` 를 다시 돌리라는 것이다. `agent-steer-status` 는 답한 레플리카 어디에도 기록이 없고 동시에 답하지 않은 레플리카가 있을 때만 `record: null` 과 안내를 출력한다 — 답한 레플리카 하나에 기록이 있으면 다른 레플리카가 답하지 않아도 그 레코드를 돌려준다.

`session-create` 는 준 플래그만 세션 대상에 싣는다. `--compactor` 와 `--compactor-template` 은 함께 준다 (하나만
주면 사용법 오류, 종료 코드 `2` 이고 아무것도 보내지 않는다). 그 밖의 검사는 서버가 한다 — 거절된 대상은 서버의
`VAL_002` 로 돌아온다. `session-send` 는 다른 값을 주지 않으면 `--followup new_run` 을 보낸다. 세션 명령은 서버의
답을 그대로 출력하고, 서버의 typed 에러는 `error_code` 를 출력하며 0 이 아닌 코드로 끝난다. 경로 한 segment 가
아닌 세션 id (`a/b` · `.` · `..`) 는 보내기 전에 `VAL_002` 로 거절한다. 메시지 본문은 에러에 다시 싣지 않는다.

`aaestro validate` 를 표에서 뺀 것은 의도적이다 — 저장소를 직접 읽는 **로컬** 명령이고
control plane 플래그를 받지 않는다. 저장하지 않은 초안을 검증하는 원격 대응이
`POST /v1/validate` 다. 전체 명령 레퍼런스는 [루트 README](../../README.md#commands) 참조.
