# 시크릿

한국어 | **[English](../../en/runbooks/secrets.md)**

에이전트 시크릿의 출처, 회전 절차, 레거시 env 원천에서 벗어나는 방법.
배경: [Secrets injection](../../../.claude/rules/02-agent-implementation.md).

에이전트는 자기 `env_allowlist` 에 선언한 키만 받는다. 키마다 **local > group > global** 순으로
해석하고 먼저 있는 스코프가 이긴다. group 키는 그 그룹의 `secrets` 목록에, global 키는
`groups/global.yaml` 의 `secrets` 에 있어야 한다 — 디렉토리에 있어도 목록에 없으면 해석하지 않는다.
실패는 `CFG_002` 이고 키 이름이 아니라 `env_allowlist` 의 위치를 싣는다.

이그레스 프록시를 쓰는 배포에서 모델 · 결정 provider · 원격 MCP 자격증명은 여기에 속하지 않는다. 프록시가
자기 env 로 쥐므로 ([이그레스 강제](../api.md#이그레스-강제)) 그 키는 이 원천에서 읽지 않는다. 프록시가 없는
배포에는 종단하는 곳이 없으므로 `env_allowlist` 에 있는 키는 다른 키처럼 이 원천에서 읽어 env 로 넣는다.

## 원천 설정

`configs/<env>.yaml` 의 `runtime.secrets`:

```yaml
runtime:
  secrets:
    source: files          # env (기본, 레거시) | files
    dir: /etc/aaestro/secrets   # 절대 경로, files 일 때 필수
```

`files` 배치 — 키마다 파일 하나 (키는 env 이름):

```
<dir>/global/<KEY>
<dir>/groups/<group>/<KEY>
<dir>/agents/<agent>/<KEY>
```

- 파일은 UTF-8 값 하나, 최대 64 KiB, NUL 금지. 끝 개행 하나는 제거된다. 값이 쉘 기록에 남지 않게
  파일이나 편집기로 쓰는 편이 낫다 (`echo <value> > KEY` 도 동작한다).
- `dir` 은 저장소 밖이어야 한다 (아니면 기동 때 `CFG_001`).
- 해석할 때마다 읽는다 — 캐시가 없다.
- 배포 검증과 `aaestro validate` 는 키 이름과, 계획된 키의 파일 메타데이터 (정규 파일 · group/other 쓰기 금지 · 소유자) 만
  보고 계획에 없는 파일은 보지 않는다. **내용** 은 읽지 않는다 — 크기 상한 · NUL · UTF-8 문제와 control plane 이 열 수 없는 파일 (읽기 권한) 은 컨테이너를 기동할 때 `CFG_002` 로 처음 드러난다.

## secret 회전

1. 같은 디렉토리에 새 값을 쓰고 원자적으로 교체한다:

   ```bash
   umask 077
   printf '%s' "$NEW_VALUE" > <dir>/groups/<group>/.<KEY>.new   # 값은 파일이나 프롬프트에서, 명령줄에 직접 적지 않는다
   mv <dir>/groups/<group>/.<KEY>.new <dir>/groups/<group>/<KEY>
   ```

   점으로 시작하는 임시 이름은 원천이 건너뛴다 (`KEY_PATTERN` 은 env 이름).
2. 재배포한다. 시크릿은 컨테이너를 만들 때 env 로 들어가므로 떠 있는 컨테이너는 옛 값을 쥔다. 먼저 옛 배포의
   `model_overrides` 를 읽는다 (`GET /v1/deployments/<id>`) — 빼고 POST 하면 빈 맵으로 새 배포가 생겨 모델이
   바뀐다. 읽은 맵을 그대로 싣는다:

   ```bash
   curl -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" \
     http://127.0.0.1:8700/v1/deployments/<id>          # "model_overrides" 를 적어 둔다
   curl -X DELETE -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" \
     http://127.0.0.1:8700/v1/deployments/<id>
   curl -X POST -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" -H 'content-type: application/json' \
     -d '{"graph": "<graph>", "model_overrides": <첫 호출의 맵, 비어 있었으면 {}>}' \
     http://127.0.0.1:8700/v1/deployments
   ```

3. 폐기하기 전에 두 응답을 확인한다. DELETE 는 `status: "stopped"` 여야 한다 — `lost` 면 컨테이너가 옛 값을 쥔 채
   남았을 수 있으니 DELETE 를 다시 보낸다. POST 는 `ready` 여야 한다
   ([배포 상태](../api.md#post-v1deployments)). 아니면 아직 폐기하지 않는다.
4. 발급처에서 옛 값을 폐기한다.

control plane 을 재시작하면: 재부착이 에이전트 env 를 원천에서 다시 만들지만 이미 떠 있는 컨테이너는
건드리지 않는다. 런타임이 나중에 다시 세우는 레플리카 (unhealthy 재시작) 만 마지막 기동 · 재부착 때 읽은
값으로 만들어진다. 재시작은 회전이 아니다 — 재배포한다. 함께 보기:
[회수가 닿지 않는 것](access-control.md#회수가-닿지-않는-것).

재부착 때 원천을 읽지 못하면 (파일 없음, 권한 불량) 배포는 `cannot rebuild from declarations` 와 함께
`lost` 로 보인다. 파일을 고친 뒤 해체하거나 다시 배포한다.

## 레거시 env 원천에서 옮기기

`source: env` (기본) 에서 group · global 스코프는 control plane 프로세스 env 에서 `AAESTRO_*` 를 뺀 것이고
local 은 비어 있다. 기동 때 `legacy env secret source is deprecated` 가 남는다.

1. 쓰는 `env_allowlist` 키마다 스코프를 찾는다: local 키는 `<dir>/agents/<agent>/<KEY>`, 그룹의
   `secrets` 에 있는 키는 `<dir>/groups/<group>/<KEY>`, `groups/global.yaml` 에 있는 키는
   `<dir>/global/<KEY>`. 그룹 파일의 키 목록은 그대로 둔다.
2. [파일 권한](#파일-권한) 규칙대로 파일을 만든다.
3. 설정 파일 (`configs/<env>.yaml`) 에 `runtime.secrets.source: files` 와 `dir` 을 적는다.
4. `aaestro validate [--env <env>] [--config-dir <dir>]` ([시작하기](../getting-started.md)) 로 그 설정을 검증하고
   결과와 경고를 모두 해소한다. `files` 원천을 읽을 수 있으면 CLI 가 그것으로 `env_allowlist` 를 검증한다. 이
   호스트 · 사용자에서 원천을 읽을 수 없거나 (디렉토리 없음 · 읽기 권한 없음), CLI 사용자가 `dir` 을 소유하지 않아
   control plane 사용자와 다를 수 있을 때의 남의 소유 파일만 그 검사를 건너뛰고 경고한다. 사용자가 `dir` 을
   소유하면 다른 non-root 사용자 소유의 스코프 디렉토리 · 파일은 경고가 아니라 실패다. 없는 키도 실패다.
5. 그다음에야 control plane 을 재시작하고 그래프를 재배포한다 (떠 있는 컨테이너는 만들 때의 env 를 쥔다).
   재시작 때 재부착이 원천을 다시 읽으므로 그 시점에 빠진 키는 배포를 `lost` 로 만든다.
6. control plane 환경에서 시크릿을 제거한다.

## 파일 권한

원천은 믿을 수 없는 파일을 거절한다 (`dir` 은 기동 때 `CFG_001`, 해석 중에는 `CFG_002`):

- `dir`, 키까지 거치는 모든 디렉토리, 키 파일은 group · other 가 쓸 수 없어야 하고 root 나 control plane
  을 돌리는 사용자 소유여야 한다. 다른 사용자 소유 파일은 거절된다.
- other 가 읽을 수 있는 파일은 거절하지 **않고** 경로마다 한 번 `secret file is readable by others` 를
  남긴다. Docker Compose bind mount 는 mode 를 정하지 못하므로 가능하면 `0400`/`0600` 을 쓴다.
- 링크는 `dir` 안에 머무를 때만 (상대 경로) 따라간다 — `dir` 아래로 풀리는 `..data` 링크는 따라간다.
  원천은 sticky 예외 없이 group · other 쓰기 가능 디렉토리를 거절하고, Kubernetes Secret · projected 볼륨의
  마운트 지점 자체가 group · other 쓰기 가능 (`1777`) 일 수 있다. 그런 마운트 지점을 `dir` 로 두지 말고,
  `dir` 을 소유한 하위 디렉토리로 두거나 운영자 소유 디렉토리로 파일을 옮긴다. 볼륨의 기본 파일 mode `0644`
  는 other 읽기 경고만 낸다. `defaultMode: 0400` 이면 경고가 없다.
- 일반 파일이 아닌 것 (디렉토리, FIFO, 장치) 은 거절된다.
