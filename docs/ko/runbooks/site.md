# 상시 사이트

한국어 | **[English](../../en/runbooks/site.md)**

Aaestro 를 한 호스트에서 nginx 뒤 `https://aaestro.einsof.shop` 으로 상시 띄우는 방법이다. 웹 UI 를 포함한
control plane, Memory Service, 이그레스 프록시, checkpoint DB 를 `docker compose` 명령 하나로 띄우고, 재부팅 뒤에는
Docker 가 다시 띄운다.

파일: [`deployments/docker/compose.site.yaml`](../../../deployments/docker/compose.site.yaml),
[`configs/site.yaml`](../../../configs/site.yaml),
[`deployments/nginx/aaestro.conf`](../../../deployments/nginx/aaestro.conf).

**(sudo — 검토 중 실행 안 함)** 으로 표시한 단계는 호스트 root 가 필요해 이 runbook 을 쓸 때 실행하지 않았다.
나머지 명령은 운영 사이트에서 돌리지 않았다 — 같은 명령을 별도 프로젝트 `aaestro-site-check` (자기 사이트 디렉토리,
호스트 포트 18700, 대역 모델 provider — [실 모델 없이 확인하기](#실-모델-없이-확인하기)) 에서 돌렸다. 아래 예시는
그 명령을 운영 값 (`~/.config/aaestro-site`, 포트 8700) 으로 옮긴 것이다.

## 무엇이 도는가

| 서비스 | 이미지 | 네트워크 | 호스트 포트 |
|---|---|---|---|
| `control-plane` | `aaestro/control-plane` | agents, site | `127.0.0.1:${AAESTRO_SITE_PORT:-8700}` |
| `memory-service` | `aaestro/memory-service` | agents, site | 없음 |
| `egress-proxy` | `aaestro/egress-proxy` | agents, site | 없음 |
| `checkpoint-db` | `postgres:16-alpine` | site | 없음 |

- `agents` 는 내부 네트워크 (외부 경로 없음) 다. control plane 이 띄운 에이전트 컨테이너가 여기 붙고, 밖으로
  나가는 길은 이그레스 프록시뿐이다. `site` 는 일반 bridge 네트워크다.
- 모든 서비스에 `restart: unless-stopped` 가 있다. 에이전트 컨테이너는 compose 가 아니라 control plane 이
  띄우고 Docker 재시작 정책이 없다. 다시 만든 control plane 은 아직 도는 에이전트 컨테이너에 다시 붙는다
  (7단계에서 확인). 호스트 재부팅 뒤에는 그 컨테이너가 스스로 뜨지 않고, 그때 control plane 이 그 배포를 어떻게
  기록하는지는 확인하지 않았다. 배포가 `lost` 로 보이면 [복구](recovery.md#lost-에-걸린-배포) 를 보고 다시 배포한다.
- `127.0.0.1` 밖으로 게시하는 것은 없다. 공개 입구는 nginx 하나다.

### 시작 전에 받아들일 위험

- **control plane 은 Docker 소켓을 마운트한다. 호스트 root 와 같다.** control token 을 가진 사람은 누구나
  컨테이너를 띄울 수 있다. 토큰을 root 비밀번호처럼 다룬다. 에이전트 컨테이너에는 소켓이 가지 않는다.
- **에이전트 컨테이너가 control plane 에 닿는다.** 에이전트는 신원을 받으려고 control plane 이 필요해
  (`access_agent_url`) 에이전트 네트워크에 함께 있다. API 는 여전히 control token 이 있어야 하고, 기동 로그가
  `control plane is reachable from isolated agents through the network gateway` 로 알린다.
- 사이트가 가리키는 checkout (`AAESTRO_SITE_REPO`) 은 읽기 · 쓰기로 마운트된다 — 웹 UI 에서 저장한 선언이 거기
  쓰이고, 에이전트 컨테이너는 거기서 선언을 마운트한다. 사이트가 도는 동안 손으로 고치지 않는 checkout 을 쓴다.
- 실 모델 호출은 비용이 든다. [비용](#비용) 을 본다.

## 1. DNS — (검토 중 실행 안 함)

`aaestro.einsof.shop` 의 `A` (IPv6 를 쓰면 `AAAA` 도) 레코드를 이 호스트로 둔다. 확인:

```bash
dig +short aaestro.einsof.shop
```

## 2. 사이트 디렉토리 (비밀값)

비밀값은 전부 **저장소 밖** 디렉토리 하나에 두고 나만 읽게 한다. compose 파일은 그 안의 파일 이름만 적는다.
값은 저장소 · compose 파일 · 설정 파일 어디에도 들어가지 않는다.

이 절의 명령은 uid 가 1000 인 사용자로 실행한다 (`id -u` 로 확인). control plane 컨테이너는
`1000:1000` 으로 돌고 `$SITE/agents` 를 읽기 전용으로 마운트한다. 비밀값 원천은 소유자가 root 이거나
그 uid 인 파일만 받고, 디렉토리는 `0700` · 파일은 `0600` 이라 소유자가 다르면 배포가 실패한다.
다른 uid 로 만들었다면 에이전트 비밀값 디렉토리만 uid 1000 에 넘기고 권한은 그대로 둔다:

```bash
sudo chown -R 1000:1000 "$SITE/agents"
```

`*.env` 파일은 compose 가 호스트에서 읽으므로 소유자를 바꿀 필요가 없다.
(이 문서를 쓰는 동안 uid 1000 호스트에서 따로 실행해 확인하지 않았다.)

```bash
SITE=~/.config/aaestro-site        # 저장소 밖의 아무 절대 경로
REPO=/path/to/aaestro              # 사이트가 도는 checkout
umask 077
mkdir -p "$SITE/agents/global" "$SITE/agents/groups/research"
gen() { openssl rand -hex 32; }
CONTROL_TOKEN=$(gen); ENFORCER_TOKEN=$(gen); DB_PASSWORD=$(gen); MEMORY_ADMIN_TOKEN=$(gen)

cat > "$SITE/site.env" <<EOF
AAESTRO_SITE_NAME=aaestro-site
AAESTRO_SITE_PORT=8700
AAESTRO_SITE_REPO=$REPO
AAESTRO_SITE_SECRETS=$SITE
AAESTRO_SITE_DOCKER_GID=$(getent group docker | cut -d: -f3)
EOF
cat > "$SITE/control-plane.env" <<EOF
AAESTRO_ORCHESTRATOR__CONTROL_TOKEN=$CONTROL_TOKEN
AAESTRO_ORCHESTRATOR__ACCESS_ENFORCER_TOKEN=$ENFORCER_TOKEN
AAESTRO_ORCHESTRATOR__CHECKPOINTER_URL=postgresql://aaestro:$DB_PASSWORD@checkpoint-db:5432/aaestro
EOF
cat > "$SITE/memory-service.env" <<EOF
AAESTRO_ACCESS_ENFORCER_TOKEN=$ENFORCER_TOKEN
AAESTRO_MEMORY_ADMIN_TOKEN=$MEMORY_ADMIN_TOKEN
EOF
cat > "$SITE/egress-proxy.env" <<EOF
AAESTRO_ACCESS_ENFORCER_TOKEN=$ENFORCER_TOKEN
EOF
echo "POSTGRES_PASSWORD=$DB_PASSWORD" > "$SITE/checkpoint-db.env"
chmod 700 "$SITE" "$SITE/agents" "$SITE/agents/global" "$SITE/agents/groups" "$SITE/agents/groups/research"
chmod 600 "$SITE"/*.env
```

그다음 나만 가진 값을 편집기로 넣는다 (셸 기록에 남지 않게):

| 파일 | 줄 | 무엇 |
|---|---|---|
| `egress-proxy.env` | `ANTHROPIC_API_KEY=...` | 모델 키. 이그레스 프록시만 쥔다 — 에이전트는 보지 못한다. |
| `memory-service.env` | `AAESTRO_EMBEDDING_BASE_URL=...`, `AAESTRO_EMBEDDING_API_KEY=...` | 선택. 없으면 Memory Service 가 해시 임베더로 돌고 경고를 남긴다. |
| `agents/groups/research/SEARCH_API_KEY` | 파일 내용 | `research` 그룹 에이전트 (`researcher`) 가 요구한다. 키마다 파일 하나, 권한 `0600`. |

에이전트 secret 은 [Secrets](secrets.md) 를 따른다: 사이트 디렉토리 아래 `agents/global/<KEY>`,
`agents/groups/<group>/<KEY>`, `agents/agents/<agent>/<KEY>` (control plane 은 `$SITE/agents` 를
`/run/aaestro/agent-secrets` 로 본다).

### 웹 UI 계정

control plane 은 `$SITE/login-users` 를 읽기 전용으로 마운트하고 **그 파일 없이는 뜨지 않는다** — compose
가 만들어 주지 않고, 빈 파일은 거절된다 (`CFG_001`). `site up` 전에 계정을 하나 이상 만든다.
`aaestro login-hash` 는 비밀번호를 터미널에서 두 번 묻고 (인자로 받지 않는다) `이름:scrypt$…` 한 줄을
낸다:

```bash
cd "$REPO"
( umask 077; uv run aaestro login-hash alice >> "$SITE/login-users" )
chmod 600 "$SITE/login-users"
sudo chown 1000:1000 "$SITE/login-users"   # uid 1000 이 아닐 때만
```

파일은 group · other 가 쓸 수 없는 일반 파일이고 소유자는 root 거나 uid 1000 (컨테이너 사용자) 이어야 한다 —
control plane 이 기동 때 보고 어기면 `CFG_001` 로 멈춘다 (에러는 줄 번호만 싣는다). 파일은 기동 때 한 번
읽는다:

| 하려는 것 | 할 일 |
|---|---|
| 계정 추가 | 위처럼 줄을 덧붙이고 `site restart control-plane` |
| 비밀번호 변경 | 그 이름의 줄을 지우고 새 줄을 덧붙인 뒤 `site restart control-plane` |
| 계정 회수 | 그 이름의 줄을 지우고 `site restart control-plane` |

재시작하면 모든 세션이 로그아웃된다. 쓰는 동안 실 사이트에서는 실행하지 않았다 — 파일 규칙과
`login-hash` 줄의 로그인은 유닛 테스트가 확인한다.

`site.env` 에는 비밀값이 없다 — compose 에 위치를 알려 줄 뿐이다. 아래 명령은 모두 `--env-file` 로 넘긴다.
줄이려면 (셸에 `SITE` 가 설정돼 있어야 한다 — 새 셸에서는 다시 설정한다):

```bash
cd "$REPO"
site() {
  env -u AAESTRO_SITE_NAME -u AAESTRO_SITE_PORT -u AAESTRO_SITE_REPO -u AAESTRO_SITE_SECRETS -u AAESTRO_SITE_DOCKER_GID \
    docker compose --env-file "$SITE/site.env" -f deployments/docker/compose.site.yaml "$@"
}
```

compose 는 `--env-file` 의 값보다 셸에 export 된 값을 우선한다. 그래서 `site()` 가 셸의 `AAESTRO_SITE_*` 를
지우고 부른다 — compose 와 (파일을 읽는) `check_site_dirs` 가 같은 경로를 보게 하려는 것이다. 이후의 모든
명령은 고정 경로가 아니라 `$SITE` 를 쓴다.

`docker compose config` 를 `-q` 없이 돌리지 않는다 — env 파일의 값을 출력한다. `site config -q` 는 파일만 검사한다.

사이트 디렉토리가 checkout **밖** 에 있는지 확인한다. 컨테이너 안의 secret 원천은 호스트 경로를 보지 못하므로,
`AAESTRO_SITE_REPO` 아래의 사이트 디렉토리를 막는 것은 이 검사뿐이다. `site up` 마다 먼저 돌린다 —
`AAESTRO_SITE_SECRETS` 가 checkout 과 같거나 그 아래면 exit 1 로 멈춘다 (심볼릭 링크와 `..` 는 먼저 푼다):

```bash
check_site_dirs() {
  ( set -a; . "$1"; set +a
    repo=$(realpath -m -- "$AAESTRO_SITE_REPO"); secrets=$(realpath -m -- "$AAESTRO_SITE_SECRETS")
    case "$secrets/" in
      "$repo/"*) echo "refused: AAESTRO_SITE_SECRETS is inside AAESTRO_SITE_REPO" >&2; exit 1 ;;
    esac
    echo "ok: secrets directory is outside the repository" )
}
check_site_dirs "$SITE/site.env"
```

확인함: checkout 과 같은 경로, 그 아래, `..` 로 닿는 경로, 심볼릭 링크로 닿는 경로는 거절했고, 밖의 경로
(checkout 이름으로 시작하는 형제 디렉토리 포함) 는 통과시켰다.

## 3. 이미지 빌드

```bash
make build-site
```

`runtime-wheels` (프레임워크 휠 스테이지 — 역할 이미지는 휠을 BuildKit 마운트로만 읽는다), `runtime-common`
(서드파티 의존성만), `agent-base` (에이전트가 그 위에서 돈다) 를 굽고, 이어서 `control-plane`,
`memory-service`, `egress-proxy` 를 굽는다. 태그는 모두 `IMAGE_TAG` (기본 `0.1.0`). 빌드 재료가 없는 에이전트는
`aaestro/agent-base:<IMAGE_TAG>` 로 뜬다: compose 가 같은 `IMAGE_TAG` 로 control plane 의
`AAESTRO_RUNTIME__AGENT_BASE_IMAGE` (설정 키 `runtime.agent_base_image`) 를 채운다.
다른 태그를 쓰려면 `make build-site IMAGE_TAG=<태그>` 와 컨테이너를 만드는 모든 `site` 명령 (`site up`) 에 **같은 값** 을
넘긴다 — 거기서 `IMAGE_TAG` 가 빠지면 compose 는 `0.1.0` 으로 물러나 에이전트가 엉뚱한 이미지로 뜬다. 사이트에 붙여 두려면
`site.env` 에 `IMAGE_TAG=<태그>` 를 둔다 (셸에 export 한 `IMAGE_TAG` 가 파일보다 먼저고 `site()` 는 지우지 않는다).
빌드 재료가 있는 커스텀 에이전트는 자기 이미지 (`aaestro/agent-<name>:<version>`) 로 뜨므로 영향 없다.

## 4. 기동

```bash
check_site_dirs "$SITE/site.env" && site up -d --wait
```

로컬에서 확인:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8700/ui/              # 200
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8700/v1/deployments   # 401
# 토큰은 파일에서 읽어 stdin 으로 curl 에 넘긴다 — 인자에도 셸 기록에도 남지 않는다
TOKEN=$(sed -n 's/^AAESTRO_ORCHESTRATOR__CONTROL_TOKEN=//p' "$SITE/control-plane.env")
api() { curl -s -K- "$@" <<< "header = \"Authorization: Bearer $TOKEN\""; }
api -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8700/v1/deployments     # 200
docker inspect -f '{{.Config.User}}' aaestro-site-control-plane-1               # 1000:1000
```

그래프를 배포하고 돌린다 (실 모델을 부른다):

```bash
# 위의 api() 와 TOKEN — 토큰을 명령줄에 치지 않는다
api -X POST -H 'content-type: application/json' \
  -d '{"graph":"research-pipeline"}' http://127.0.0.1:8700/v1/deployments
api -X POST -H 'content-type: application/json' \
  -d '{"deployment_id":"<id>","input":{"query":"..."}}' http://127.0.0.1:8700/v1/runs
api http://127.0.0.1:8700/v1/runs/<run_id>
```

`curl -K-` 는 설정 (여기서는 헤더) 을 stdin 에서 읽는다. here-string 은 프로세스 인자가 아니고, 셸 기록에는 값이
아니라 `$TOKEN` 이 남는다. 검토 중의 배포 · run 호출은 `aaestro-site-check` 에 토큰을 `-H` 인자로 넘겨 (이것이
대체하는 형태) 했고, `api` 래퍼는 curl 8.5.0 으로 닫힌 로컬 포트에 대해 문법만 확인했다.

`/ui/` 의 웹 UI 는 토큰 없이 열린다 — `$SITE/login-users` 의 계정으로 로그인하거나, **토큰으로 연결** 을
펼쳐 control token 을 넣고 **연결** 을 누른다 ([Web UI](../ui.md)).

## 5. 인증서 — (sudo — 검토 중 실행 안 함)

nginx 예시를 설치하기 전에 인증서를 받는다 — 예시가 가리키는 인증서 파일이 없으면 `nginx -t` 가 실패한다.
그때까지 이 이름의 80 포트 요청은 다른 사이트의 80 포트 블록이 받고, 그 블록들은 `/.well-known/acme-challenge/`
를 `/var/www/html` 에서 내준다. 먼저 확인하고 발급한다:

```bash
echo ok | sudo tee /var/www/html/.well-known/acme-challenge/aaestro-check
curl -s http://aaestro.einsof.shop/.well-known/acme-challenge/aaestro-check   # ok
sudo rm /var/www/html/.well-known/acme-challenge/aaestro-check
sudo certbot certonly --webroot -w /var/www/html -d aaestro.einsof.shop
```

인증서는 예시가 기대하는 `/etc/letsencrypt/live/aaestro.einsof.shop/` 에 생긴다.

## 6. nginx — (sudo — 검토 중 실행 안 함)

이 호스트의 443 은 stream 블록이 받아 SNI 를 읽고 모든 TLS 연결을 PROXY 헤더와 함께 `127.0.0.1:8443` 으로 넘긴다.
예시는 다른 사이트처럼 거기서 받는다 — stream 블록은 고칠 것이 없다.

```bash
sudo cp deployments/nginx/aaestro.conf /etc/nginx/sites-available/aaestro.conf
sudo ln -s /etc/nginx/sites-available/aaestro.conf /etc/nginx/sites-enabled/aaestro.conf
sudo nginx -t && sudo systemctl reload nginx
curl -s -o /dev/null -w '%{http_code}\n' https://aaestro.einsof.shop/ui/   # 200
```

예시는 클라이언트 주소마다 요청 수를 묶고 (초당 20, burst 60), 본문을 1 MiB (control plane 자신의 상한) 로
자르고, direct 스트림을 위해 SSE 를 버퍼링하지 않고 읽기 timeout 을 600초로 두며, HSTS 를 보낸다. 로그 형식에
`$http_authorization` 을 넣지 않는다.

## 7. 토큰 회전

사이트 디렉토리의 값을 고치고, compose 가 env 파일이 바뀐 서비스만 다시 만들게 한다:

| 토큰 | 고칠 곳 | 그다음 |
|---|---|---|
| control token | `control-plane.env` | `check_site_dirs "$SITE/site.env" && site up -d --wait` — `control-plane` 만 다시 만든다. 클라이언트와 웹 UI 는 새 값을 넣는다 |
| enforcer token | `control-plane.env` · `memory-service.env` · `egress-proxy.env` 에 같은 값 | `check_site_dirs "$SITE/site.env" && site up -d --wait` — 셋을 다시 만든다 |
| 모델 키 | `egress-proxy.env` | `check_site_dirs "$SITE/site.env" && site up -d --wait` — `egress-proxy` 를 다시 만든다. 도는 에이전트는 키를 쥔 적이 없어 그대로 일한다 |
| 에이전트 secret | `agents/` 아래 파일 | 그래프를 다시 배포한다 — [Secrets](secrets.md#secret-회전) |

확인함: control token 을 바꾸고 `site up -d --wait` 를 돌리자 옛 토큰은 401, 새 토큰은 200 이었고, 도는 배포는
`ready` 그대로였으며 새 run 이 완료됐다. 나머지 세 줄은 실행해 보지 않았다.

## 8. 정지 · 기동 · 갱신

| 무엇 | 명령 |
|---|---|
| 모두 멈추되 데이터는 남긴다 | 먼저 배포를 해체 (`DELETE /v1/deployments/<id>`) 하고 `site down`. 에이전트 컨테이너는 compose 서비스가 아니라, 하나라도 붙어 있으면 compose 가 에이전트 네트워크를 지우지 못한다. |
| 다시 띄운다 | `check_site_dirs "$SITE/site.env" && site up -d --wait` — run · 배포 기록은 볼륨에 남아 있다. |
| 갱신 | checkout 에서 `git pull`, `make build-site` (사이트에 `IMAGE_TAG` 를 정했다면 그 값으로), `check_site_dirs "$SITE/site.env" && site up -d --wait`. 도는 에이전트는 그래프를 다시 배포할 때까지 옛 이미지 그대로다 (재시작 · control plane 재시작 뒤 재부착은 배포 기록의 이미지를 잇는다). |
| **데이터까지** 모두 지운다 | 먼저 배포를 해체 (`DELETE /v1/deployments/<id>`) 하고 `site down -v` — 이유는 위와 같다. run · 배포 · 부여 · 기억 · checkpoint 를 지운다. |

확인함: `DELETE`, `site down`, `site up -d --wait` 뒤에도 완료된 run 의 기록이 남았다.

## 비용

- 모든 모델 호출은 `egress-proxy.env` 의 키로 이그레스 프록시를 지나고 그 키에 과금된다. `service` 그래프는
  멈출 때까지 돌고, idle backoff 가 유일한 제동이다.
- 당장 지출을 멈추려면 프록시를 멈춘다: `site stop egress-proxy` — 에이전트는 다른 출구가 없어 모델 호출이
  실패한다. `site start egress-proxy` 로 되돌린다. (검토 중 실행 안 함.)
- provider 쪽에 지출 상한을 건다 — 스택에는 자체 예산이 없다.

## API 키 대신 Claude 구독

참조 에이전트 `claude-code` 는 위의 모델 키를 쓰지 않는다. 매니페스트가 `spec.model.credential:
subscription` 을 선언한다 (#1099): **운영자 자신의** Claude 구독으로 Anthropic 에 직접 닿고, 그 호출은
`egress-proxy.env` 의 키가 아니라 그 구독에 청구된다. 이그레스 프록시는 목적지 호스트를 그대로 판정하지만
(`runtime.egress`: `api.anthropic.com`, `platform.claude.com`) 키는 쥐지 않는다.

1. 자기 머신에서 `claude setup-token` 을 실행하고 출력된 토큰을 복사한다.
2. 편집기로 `$SITE/agents/agents/01mahhb0e23cht4wvny9h03mfe/CLAUDE_CODE_OAUTH_TOKEN` 에 넣는다
   (디렉토리 `0700`, 파일 `0600`, 소유자 uid 1000 — 2절과 같은 규칙). `global/` · `groups/` 아래에는
   두지 않는다 — 그 키를 allowlist 에 넣은 모든 에이전트가 받게 된다.
3. 저장소 체크아웃에서 에이전트를 올려 굽고 그래프를 배포한다. CLI 는 control token 을
   `AAESTRO_CONTROL_TOKEN` 에서 읽는다 — 값이 셸 기록에 남지 않게 4절의 `TOKEN` 을 재사용한다
   (`AAESTRO_SITE_PORT` 가 8700 이 아니면 `--control-url` 도 준다):

   ```bash
   AAESTRO_CONTROL_TOKEN="$TOKEN" uv run aaestro agent-push 01mahhb0e23cht4wvny9h03mfe examples/materials/01mahhb0e23cht4wvny9h03mfe
   AAESTRO_CONTROL_TOKEN="$TOKEN" uv run aaestro agent-build 01mahhb0e23cht4wvny9h03mfe --wait
   ```

파일이 없으면 배포가 `CFG_002` 로 실패한다. 토큰은 컨테이너 env 에 있으므로 떠 있는 에이전트는 시작할 때의
값을 계속 쓴다.

- **교체:** [secret 회전](secrets.md#secret-회전) 절차를 따른다 — 새 값을 쓰고, 다시 배포하고, 옛 배포가
  해체됐는지 확인한다.
- **회수:** 그 에이전트를 띄운 배포를 모두 해체하고 (`DELETE /v1/deployments/<id>`), `stopped` 인지 확인한
  뒤 (`GET /v1/deployments/<id>`), 발급처 (자기 Claude 계정) 에서 토큰을 무효화하고, 마지막으로 파일을
  지운다. 파일만 지우면 이미 떠 있는 것은 멈추지 않는다 — 다음 배포만 막힌다.

Anthropic 약관이 적용된다: 자기 구독으로 수정하지 않은 Claude Code 를 쓰고, 다른 사람의 요청을 자기
구독으로 대신 처리하지 않는다 ([legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)).
다른 사용자가 이 에이전트에 run 을 제출할 수 있는 공개 사이트가 바로 그 경우다 — 이 에이전트의 그래프는
자기 용도로만 둔다.

이 그래프에 run 을 제출할 수 있는 사람 — control token 보유자, 채널 바인딩의 사용자 — 은 에이전트 출력으로
토큰을 빼내려 할 수 있다 (CLI 는 `bypassPermissions` 로 돌아 자기 env 를 출력할 수 있다). 구독 에이전트는
운영자 본인만 쓰고 채널 바인딩에 다른 사용자를 넣지 않는다. 실행기는 결과 · 이벤트 · 오류의 토큰을
`[redacted]` 로 바꾸지만 정확히 같은 문자열만 가린다 — 인코딩하거나 나눠 쓴 출력은 막지 못한다.

## 실 모델 없이 확인하기

비용 없이 변경을 확인하려면 대역 provider 를 끼운 별도 프로젝트를 띄운다. 이 override 와 두 번째 사이트
디렉토리 (다른 `AAESTRO_SITE_NAME` — 예: `aaestro-site-check` — 와 다른 `AAESTRO_SITE_PORT`) 를 저장소 밖에 둔다. 그 `egress-proxy.env` 에는 진짜 키가 아니라
`ANTHROPIC_API_KEY=fake-key-for-check` 같은 대역 값을 넣는다 — 대역 provider 가 받은 키를 저장하고 인증 없이
돌려준다.

```yaml
services:
  fake-provider:
    image: aaestro/fake-provider:0.1.0
    build: {context: /path/to/aaestro, dockerfile: deployments/docker/fake-provider.Dockerfile}
    restart: unless-stopped
    read_only: true
    user: "1000:1000"
    cap_drop: [ALL]
    environment: {FAKE_EMBEDDING_DIMENSIONS: "1536"}
    networks: [site]
    tmpfs: ["/tmp:size=16m"]
  egress-proxy:
    environment:
      AAESTRO_EGRESS_ANTHROPIC_UPSTREAM: http://fake-provider:8000
      AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM: "true"
      AAESTRO_EGRESS_PRIVATE_DESTINATIONS: fake-provider:8000
    depends_on: {fake-provider: {condition: service_healthy}}
  memory-service:
    environment: {AAESTRO_EMBEDDING_BASE_URL: http://fake-provider:8000}
```

compose 파일은 `aaestro/*` 이미지를 `image:` 로만 가리킨다 (`build:` 없음) — `--build` 는 그 이미지들을 굽지
않는다 (override 가 더한 `fake-provider` 같은 서비스만 굽는다). 먼저 같은 `IMAGE_TAG` 로 `make build-site` 를
돌린다.

```bash
docker compose -p aaestro-site-check --env-file <check-dir>/site.env \
  -f deployments/docker/compose.site.yaml -f <override> up -d --build --wait
# ... 배포 · run · 배포 DELETE ...
docker compose -p aaestro-site-check --env-file <check-dir>/site.env \
  -f deployments/docker/compose.site.yaml -f <override> down -v
```

## 한계

- `orchestrator.state_artifact_root` 를 설정하지 않았다: `summarize` state 압축이나 `reference` 전달 예산을
  쓰는 그래프는 거절된다 (`GRAPH_001`). 저장소에 실린 그래프는 쓰지 않는다.
- 기억은 볼륨 안의 SQLite 다. `postgres` 메모리 백엔드는 pgvector 가 필요한데 `postgres:16-alpine` 에는 없다.
- 호스트 하나뿐이다 ([아키텍처](../../../.claude/rules/01-architecture.md) Horizontal Scaling 3).
- 에이전트 artifact 볼륨은 사이트가 아니라 에이전트 이름으로 정해진다 (`aaestro-<agent>.artifacts`) — 같은
  Docker daemon 의 다른 control plane (예: E2E 실행) 이 같이 쓴다.
- 볼륨은 [복구](recovery.md) 처럼 백업한다: `aaestro-site_checkpoint-data`, `aaestro-site_control-data`,
  `aaestro-site_memory-data`.
- 에이전트 · 그래프 선언은 #1133 부터 ULID 키다. 옛 이름으로 배포된 사이트는
  [선언 키](declaration-keys.md) 절차로 옮긴다.
