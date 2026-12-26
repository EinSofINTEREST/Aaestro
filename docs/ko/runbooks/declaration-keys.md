# 사이트를 ULID 선언 키로 옮기기

한국어 | **[English](../../en/runbooks/declaration-keys.md)**

#1133 / #1137 부터 에이전트 · 그래프 선언의 키는 ULID (소문자 Crockford base32 26자) 다. 옛 이름은
`metadata.display_name` 으로만 남는다. 카탈로그는 ULID 가 아닌 키의 선언을 목록에서 빼고 (`Problem`,
`VAL_002`), 그 선언의 단건 조회 · 저장 · 삭제를 `VAL_002` 로 거절한다. 옛 이름으로 배포한 사이트는 상태가
아직 옛 이름 아래에 있다. 이 문서는 그 상태를 옮기는 절차다.

**이주 코드는 없다** (데모 단계 — 이전 버전 호환 없음). 아래는 모두 사이트 운영자가 손으로 하는 작업이고,
돌아가는 사이트에 적용하는 것은 소유자의 확인 뒤다. 이 문서를 쓰는 동안 아무것도 실행하지 않았다 —
명령은 코드 (아래 파일:줄) 에서 도출했고 사이트나 Docker daemon 에는 돌려 보지 않았다. 값은 적지 않는다 —
경로와 키 이름뿐이다.

## 옛 키 → 새 키

| 종류 | 옛 이름 | 새 키 |
|---|---|---|
| 에이전트 | `claude-code` | `01mahhb0e23cht4wvny9h03mfe` |
| 에이전트 | `echo` | `01mahhb0e4j6r9zyyk12jnj3wx` |
| 에이전트 | `permission-agent` | `01mahhb0e6ky6d72f9t5p2frj1` |
| 에이전트 | `planner` | `01mahhb0e8wr7ksc8j61hcqqw0` |
| 에이전트 | `researcher` | `01mahhb0eaer0t736vv14ktctf` |
| 에이전트 | `writer` | `01mahhb0ec1fe7jhz6v2hb62sg` |
| 그래프 | `draft-review` | `01mahhb0ef2m7fx1gfzbye4drh` |
| 그래프 | `feed-monitor` | `01mahhb0ehs2zmpt23xmn5c2r1` |
| 그래프 | `permissions` | `01mahhb0en79wdega0wggbks4p` |
| 그래프 | `research-pipeline` | `01mahhb0eqs7775ke3eyh7cr37` |

그래프 **노드 id** (`nodes[].id`, edge `from` / `to`, connection `caller` / `callee`) 는 선언 키가 아니라
바뀌지 않았다. 그룹 이름도 그대로다.

## 옛 이름 아래에 있는 상태

| 상태 | 키 | 근거 |
|---|---|---|
| local secret | `<dir>/agents/<agent>/<KEY>` | `src/aaestro/runtime/secret_source.py:49` (`SCOPE_DIRS`). `global/` · `groups/<group>/` 은 그대로 |
| 선언 볼륨 | `aaestro-<agent>.<volume>`, artifact local 볼륨 `aaestro-<agent>.artifacts` | `src/aaestro/core/manifest.py:855` |
| local 기억 | space id `local:<agent>:<alias>`, 그리고 `agent` 열 (출처) | `src/aaestro/access/baselines.py:209`, `src/aaestro/memory/store.py:31-43` |
| 커스텀 이미지 재료 · 빌드 기록 | 기본키 `(agent, version)`, 이미지 태그 `aaestro/agent-<agent>:<version>` | `src/aaestro/materials.py:182-187`, `src/aaestro/runtime/images.py:211-213`, `:469-479` |
| 권한 규칙 (부여 · 회수 · 물어보기) | `rules.agent`, `a2a` · local `memory` 의 `rules.target`, `rules.decided_by` / `requested_by`, `pending_asks.agent` | `src/aaestro/access/store.py:297-350` |
| 신원 | `identities.agent`, `identities.graph` (배포가 다시 발급) | `src/aaestro/access/store.py:317-324` |
| 배포 | `deployments.graph`, `container_names.agent` | `src/aaestro/runtime/deployments.py:321-342` |
| run | `runs.graph` | `src/aaestro/orchestrator/runstore.py:33-35` |
| CLI run 명령의 토큰 | env `AAESTRO_AGENT_TOKEN_<KEY>`, 키를 대문자로 | [시작하기](../getting-started.md) |
| 채널 binding | `channels/<name>.yaml` 이 가리키는 그래프 | [채널](../channels.md) |
| 권한 에이전트 | 설정 파일의 `access_stewards: [<agent>]` | [API 레퍼런스](../api.md) |

컨테이너 · 사이드카 · 네트워크 이름은 배포 id · 키 · 멤버의 해시다 (`src/aaestro/runtime/names.py`) — 옮길 것이
없고 새 배포가 새 이름을 받는다.

## 순서

compose 명령은 [site.md](site.md) 2절의 `site()` 함수로 돌린다. `SITE=~/.config/aaestro-site`, 프로젝트
`aaestro-site`. 단계마다 위 표에서 해당 에이전트를 고른다.

1. **체크아웃 갱신.** `agents/` · `graphs/` 를 키로 바꾼 커밋 (그리고 `examples/materials/claude-code` →
   `examples/materials/01mahhb0e23cht4wvny9h03mfe`) 을 받는다. 확인: `ls agents graphs` 가 ULID 만 보이고
   `uv run aaestro validate` 가 0 으로 끝난다.

2. **정지와 해체.** 배포를 나열해 하나씩 해체하고, 옮기는 동안 아무것도 쓰지 않게 control plane 을 세운다:

   ```bash
   curl -s -H "authorization: Bearer $TOKEN" http://127.0.0.1:8700/v1/deployments
   curl -s -X DELETE -H "authorization: Bearer $TOKEN" http://127.0.0.1:8700/v1/deployments/<id>
   site stop control-plane memory-service
   ```

   확인: `docker ps --filter label=aaestro.agent` 에 에이전트 컨테이너가 없다.

3. **secret.** local secret 디렉토리가 있는 에이전트마다 옮긴다 (사이트에는 `claude-code` 용이 있고, 나머지는
   만들었을 때만). 모드 `0700` / `0600` 과 소유자 uid 1000 을 지킨다:

   ```bash
   mv "$SITE/agents/agents/claude-code" "$SITE/agents/agents/01mahhb0e23cht4wvny9h03mfe"
   ls -ld "$SITE/agents/agents/"*; ls -l "$SITE/agents/agents/01mahhb0e23cht4wvny9h03mfe"
   ```

   확인: 이름만 본다 (값은 `cat` 하지 않는다). 모드 `drwx------` · `-rw-------`, 소유자 uid 1000.

4. **볼륨.** 있는 옛 볼륨마다 (`docker volume ls --filter name=aaestro-<옛 이름>.`) 새 이름으로 복사한다.
   소유권을 지키려면 `--user 0` 이 필요하다 (볼륨 내용은 uid 1000 소유). 이미지의 entrypoint 는 에이전트 데몬
   (`python -m aaestro.agentd`, `deployments/docker/agent-base.Dockerfile`) 이라 `--entrypoint sh` 로 바꾼다 — `sh` ·
   `cp` · `find` · `md5sum` 은 `python:3.12-slim` base 에 있다. `claude-code` artifact 볼륨 예:

   ```bash
   OLD=aaestro-claude-code.artifacts; NEW=aaestro-01mahhb0e23cht4wvny9h03mfe.artifacts
   docker volume create "$NEW"
   docker run --rm --user 0 --entrypoint sh -v "$OLD":/from:ro -v "$NEW":/to \
     aaestro/agent-base:0.1.0 -c 'cp -a /from/. /to/'
   docker run --rm --entrypoint sh -v "$OLD":/a:ro -v "$NEW":/b:ro aaestro/agent-base:0.1.0 \
     -c 'cd /a && find . | sort | md5sum; cd /b && find . | sort | md5sum'
   ```

   확인: 두 체크섬이 같다. `aaestro-<옛 이름>.<name>` 볼륨마다 반복한다. 그룹 · global artifact 볼륨
   (`aaestro.group.<group>.artifacts`, `aaestro.global.artifacts`) 은 에이전트 키가 아니므로 건너뛴다.

5. **local 기억.** Memory Service 는 항목을 한 저장소에 둔다 (기본 sqlite, `memory-data` 볼륨, 설정
   `memory.path`). local space 이름은 `local:<agent>:<alias>` 이고 group · global · run space 는 영향이 없다.
   표는 append-only 라 트리거가 모든 `UPDATE` 를 막는다 (`src/aaestro/memory/store.py:50`, postgres
   `src/aaestro/memory/postgres.py:62`) — 갱신하는 동안 트리거를 지우고, 서비스가 다음에 뜰 때
   `CREATE TRIGGER IF NOT EXISTS` 가 다시 만든다. 벡터 · lexical 색인은 서비스 프로세스 메모리에 있고 기동 때
   저장소에서 다시 만들므로 (`indexer.warm`, `src/aaestro/memory/bootstrap.py:207`) 따로 재색인하지 않는다.
   먼저 데이터베이스 파일을 복사해 두고, 서비스를 세운 채 (2단계) 에이전트마다 한 번씩:

   ```bash
   python3 - <<'PY'
   import sqlite3
   old, new, db = "claude-code", "01mahhb0e23cht4wvny9h03mfe", "/path/to/memory.db"
   c = sqlite3.connect(db)
   c.execute("DROP TRIGGER IF EXISTS memory_entries_no_update")
   c.execute("DROP TRIGGER IF EXISTS memory_tombstones_no_update")
   c.execute("DROP TRIGGER IF EXISTS memory_judgments_no_update")
   tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
   for t in ("memory_entries", "memory_tombstones", "memory_judgments"):
       if t not in tables:  # 옛 서비스가 만든 DB 에는 뒤의 두 표가 아직 없다
           continue
       c.execute(f"UPDATE {t} SET space = 'local:' || ? || substr(space, ?) "
                 "WHERE space LIKE 'local:' || ? || ':%'", (new, len("local:" + old) + 1, old))
   c.execute("UPDATE memory_entries SET agent = ? WHERE agent = ?", (new, old))
   c.commit()
   print(c.execute("SELECT count(*) FROM memory_entries WHERE space LIKE ?",
                   (f"local:{old}:%",)).fetchone())
   PY
   ```

   확인: 출력이 `(0,)` 이고 `site start memory-service` 뒤 새 space 검색이 옛 항목을 돌려준다. 사이트가 postgres
   백엔드를 쓰면 같은 문장을 그 트리거 이름으로 적용한다. 한 space 의 색인은 `aaestro memory-reindex <space>` 로
   바로 다시 만들 수도 있다 ([recovery](recovery.md) 참고).

6. **권한 규칙 · 신원.** 접근 저장소 (`control-data` 볼륨의 `/var/lib/aaestro/access.db`,
   `configs/site.yaml` 의 `access_store`) 가 부여 · 회수 · 물어보기를 에이전트 키로 쥔다
   (`src/aaestro/access/store.py:297-350`). 기록은 대상이 정확히 같은 요청에만 맞으므로 (`Rule.covers`,
   `src/aaestro/access/model.py:145`) `rules.agent` 만이 아니라 대상 (target) 안의 키도 옮겨야 한다 — 아니면 회수가
   조용히 풀린다. 키가 든 대상:

   | 종류 | 대상 | 키가 드나 | 근거 |
   |---|---|---|---|
   | `a2a` | 피호출자 에이전트 | 예 — 대상 전체 | `src/aaestro/access/baselines.py:258-268` |
   | `memory` | `local:<agent>:<alias>` | 예 — local space | `src/aaestro/access/baselines.py:209` |
   | `memory` | `group:<group>:<alias>`, `global:global:<alias>`, `run:<run_id>:<alias>` | 아니오 | `src/aaestro/access/baselines.py:38-47` |
   | `mcp_tool` | `server/tool` | 아니오 | `src/aaestro/access/baselines.py:527` |
   | `egress` | `host[:port]` | 아니오 | |
   | `model`, `decision` | provider 이름 | 아니오 | |

   그 밖의 열: `rules.decided_by` / `rules.requested_by` 에 권한 에이전트의 키가 들 수 있고, `pending_asks.agent` 는
   붙잡힌 호출의 에이전트다 (그 대상은 `mcp_tool` · `egress` 뿐이고 `decided_by` 는 `operator` · `system:timeout`).
   신원 · 티켓은 새 배포가 다시 발급하고 `verified_tickets` 는 해시만 쥐므로 할 일이 없다. control plane 을 세운 채
   에이전트마다 한 번씩 (이 저장소에는 `UPDATE` 트리거가 없다):

   ```sql
   BEGIN;
   UPDATE rules SET agent = '<새 키>' WHERE agent = '<옛 이름>';
   UPDATE rules SET target = '<새 키>' WHERE kind = 'a2a' AND target = '<옛 이름>';
   UPDATE rules SET target = 'local:<새 키>:' || substr(target, length('local:<옛 이름>:') + 1)
     WHERE kind = 'memory' AND target LIKE 'local:<옛 이름>:%';
   UPDATE rules SET decided_by = '<새 키>' WHERE decided_by = '<옛 이름>';
   UPDATE rules SET requested_by = '<새 키>' WHERE requested_by = '<옛 이름>';
   UPDATE pending_asks SET agent = '<새 키>' WHERE agent = '<옛 이름>';
   COMMIT;
   ```

   설정 파일의 `access_stewards: [permission-agent]` 도 권한 에이전트의 새 키로 바꾼다. 확인 — 넷 다 0:

   ```sql
   SELECT count(*) FROM rules WHERE agent = '<옛 이름>' OR decided_by = '<옛 이름>' OR requested_by = '<옛 이름>';
   SELECT count(*) FROM rules WHERE kind = 'a2a' AND target = '<옛 이름>';
   SELECT count(*) FROM rules WHERE kind = 'memory' AND target LIKE 'local:<옛 이름>:%';
   SELECT count(*) FROM pending_asks WHERE agent = '<옛 이름>';
   ```

7. **control plane · Memory Service 기동.** `site start control-plane memory-service`. 다음 단계는 2단계에서 세운
   control API 를 부른다. 확인: `curl -s http://127.0.0.1:8700/v1/health` 가 답하고 5단계의 기억 검색이 옛 항목을 찾는다.

8. **재료와 빌드.** 재료 · 빌드 기록은 옛 이름이 키라 이름이 바뀌지 않는다 — 새 키로 새 디렉토리를 올리고 다시
   굽는다 (옛 이미지 태그는 재사용하지 않는다):

   ```bash
   AAESTRO_CONTROL_TOKEN="$TOKEN" uv run aaestro agent-push 01mahhb0e23cht4wvny9h03mfe \
     examples/materials/01mahhb0e23cht4wvny9h03mfe
   AAESTRO_CONTROL_TOKEN="$TOKEN" uv run aaestro agent-build 01mahhb0e23cht4wvny9h03mfe --wait
   ```

   확인: 빌드 기록이 `built` 이고 `docker image ls aaestro/agent-01mahhb0e23cht4wvny9h03mfe` 에 태그가 있다.

9. **환경 변수 · 채널.** export 해 둔 `AAESTRO_AGENT_TOKEN_<NAME>` 을 키를 대문자로 한 이름으로 바꾼다
   (planner 는 `AAESTRO_AGENT_TOKEN_01MAHHB0E8WR7KSC8J61HCQQW0`). 모든 `channels/*.yaml` 의 대상 그래프를 새
   그래프 키로 고친다. 확인: `uv run aaestro validate` 가 0 으로 끝난다.

10. **새 키로 배포.** 그래프를 키로 배포한다
   (`POST /v1/deployments`). 옛 그래프 이름으로 시작한 run 은 이력으로
   run 저장소에 남는다 — 옛 그래프 키가 카탈로그에 없으므로 재개할 수 없다 (예상이고 확인하지 않았다). 새
   run 은 새 키로 제출한다. 확인: 모든 배포가 `ready` 가 되고, 에이전트를 키로 direct invoke 하면 답하며, 5단계의
   기억 검색이 옛 항목을 찾는다.

11. **정리 — 충분히 확인한 뒤.** destructive 라 운영자가 정한다: 옛 볼륨 (`docker volume rm
    aaestro-<옛 이름>.<name>`), 옛 이미지 (`docker image rm aaestro/agent-<옛 이름>:<version>`), 옛 재료 ·
    빌드 행, 옛 `agents/<옛 이름>` secret 디렉토리 (3단계가 옮겼다), 5단계의 데이터베이스 복사본. 옛 `rules`
    행은 6단계 뒤 남지 않는다.

## 잘못됐을 때

3 · 4 · 5단계는 옛 데이터를 지우지 않고 복사 · 이름 변경만 한다 (제자리 SQL 은 예외 — 그래서 파일을 먼저
복사한다). 실패하면 복사본을 되돌리고 secret 디렉토리를 되돌린 뒤 옛 커밋으로 돌아간다.
