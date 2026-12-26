# Moving a site to ULID declaration keys

**[한국어](../../ko/runbooks/declaration-keys.md)** | English

Since #1133 / #1137 the key of an agent or graph declaration is a ULID (26 lowercase Crockford
base32 characters). The old name survives only as `metadata.display_name`. The catalog leaves a
declaration whose key is not a ULID out of its listings (a `Problem`, `VAL_002`) and rejects a
single read, write or delete of it with `VAL_002`. A site that was deployed under the old names
therefore has state that is still filed under them. This runbook moves that state.

There is **no migration code** (demo stage — no backward compatibility). Every step below is a
manual operation by the site operator, and applying it to the running site waits for the owner's
go-ahead. Nothing here was executed while writing it: the commands were derived from the code
(file:line below) and not run against a site or a Docker daemon. Values are never written here —
only paths and key names.

## Old key to new key

| Kind | Old name | New key |
|---|---|---|
| agent | `claude-code` | `01mahhb0e23cht4wvny9h03mfe` |
| agent | `echo` | `01mahhb0e4j6r9zyyk12jnj3wx` |
| agent | `permission-agent` | `01mahhb0e6ky6d72f9t5p2frj1` |
| agent | `planner` | `01mahhb0e8wr7ksc8j61hcqqw0` |
| agent | `researcher` | `01mahhb0eaer0t736vv14ktctf` |
| agent | `writer` | `01mahhb0ec1fe7jhz6v2hb62sg` |
| graph | `draft-review` | `01mahhb0ef2m7fx1gfzbye4drh` |
| graph | `feed-monitor` | `01mahhb0ehs2zmpt23xmn5c2r1` |
| graph | `permissions` | `01mahhb0en79wdega0wggbks4p` |
| graph | `research-pipeline` | `01mahhb0eqs7775ke3eyh7cr37` |

Graph **node ids** (`nodes[].id`, edge `from` / `to`, connection `caller` / `callee`) are not
declaration keys and did not change. Group names did not change either.

## What is filed under the old name

| State | Keyed by | Where (evidence) |
|---|---|---|
| Local secrets | `<dir>/agents/<agent>/<KEY>` | `src/aaestro/runtime/secret_source.py:49` (`SCOPE_DIRS`). `global/` and `groups/<group>/` are unchanged |
| Declared volumes | `aaestro-<agent>.<volume>`, artifact local volume `aaestro-<agent>.artifacts` | `src/aaestro/core/manifest.py:855` |
| Local memory | space id `local:<agent>:<alias>`, and the `agent` column (provenance) | `src/aaestro/access/baselines.py:209`, `src/aaestro/memory/store.py:31-43` |
| Custom image materials and build records | primary key `(agent, version)`, image tag `aaestro/agent-<agent>:<version>` | `src/aaestro/materials.py:182-187`, `src/aaestro/runtime/images.py:211-213`, `:469-479` |
| Permission rules (grants, revocations, asks) | `rules.agent`, `rules.target` for `a2a` and local `memory`, `rules.decided_by` / `requested_by`; `pending_asks.agent` | `src/aaestro/access/store.py:297-350` |
| Identities | `identities.agent`, `identities.graph` (re-issued by a deploy) | `src/aaestro/access/store.py:317-324` |
| Deployments | `deployments.graph`, `container_names.agent` | `src/aaestro/runtime/deployments.py:321-342` |
| Runs | `runs.graph` | `src/aaestro/orchestrator/runstore.py:33-35` |
| Control tokens for the CLI run command | env `AAESTRO_AGENT_TOKEN_<KEY>`, key upper-cased | [getting started](../getting-started.md) |
| Channel bindings | the graph a binding points at, in `channels/<name>.yaml` | [channels](../channels.md) |
| Permission steward | `access_stewards: [<agent>]` in the settings file | [API reference](../api.md) |

Container names, sidecar names and networks are hashes of the deployment id, key and member
(`src/aaestro/runtime/names.py`), so nothing to carry over there — a new deployment gets new ones.

## Order

Run the compose commands through the `site()` function from [site.md](site.md) section 2.
`SITE=~/.config/aaestro-site`, project `aaestro-site`. Pick the step's agents from the table.

1. **Update the checkout.** Pull the commit that renames `agents/` and `graphs/` to the keys
   (and `examples/materials/claude-code` to `examples/materials/01mahhb0e23cht4wvny9h03mfe`).
   Check: `ls agents graphs` lists only ULIDs and `uv run aaestro validate` exits 0.

2. **Stop and tear down.** List deployments, tear each one down, then stop the control plane so
   nothing writes during the move:

   ```bash
   curl -s -H "authorization: Bearer $TOKEN" http://127.0.0.1:8700/v1/deployments
   curl -s -X DELETE -H "authorization: Bearer $TOKEN" http://127.0.0.1:8700/v1/deployments/<id>
   site stop control-plane memory-service
   ```

   Check: `docker ps --filter label=aaestro.agent` shows no agent container.

3. **Secrets.** Move the local secret directory of every agent that has one (the site has one for
   `claude-code`; the others only if you created them), keeping modes `0700` / `0600` and owner
   uid 1000:

   ```bash
   mv "$SITE/agents/agents/claude-code" "$SITE/agents/agents/01mahhb0e23cht4wvny9h03mfe"
   ls -ld "$SITE/agents/agents/"*; ls -l "$SITE/agents/agents/01mahhb0e23cht4wvny9h03mfe"
   ```

   Check: names only (never `cat` a value); mode `drwx------` and `-rw-------`, owner uid 1000.

4. **Volumes.** For every old volume that exists (`docker volume ls --filter name=aaestro-<old>.`),
   copy it into the new name. `--user 0` is needed to keep the ownership (the volume content is
   uid 1000). The image's entrypoint is the agent daemon (`python -m aaestro.agentd`,
   `deployments/docker/agent-base.Dockerfile`), so `--entrypoint sh` replaces it; `sh`, `cp`, `find`
   and `md5sum` come from the `python:3.12-slim` base. Example for the `claude-code` artifact volume:

   ```bash
   OLD=aaestro-claude-code.artifacts; NEW=aaestro-01mahhb0e23cht4wvny9h03mfe.artifacts
   docker volume create "$NEW"
   docker run --rm --user 0 --entrypoint sh -v "$OLD":/from:ro -v "$NEW":/to \
     aaestro/agent-base:0.1.0 -c 'cp -a /from/. /to/'
   docker run --rm --entrypoint sh -v "$OLD":/a:ro -v "$NEW":/b:ro aaestro/agent-base:0.1.0 \
     -c 'cd /a && find . | sort | md5sum; cd /b && find . | sort | md5sum'
   ```

   Check: the two checksums are equal. Repeat for each `aaestro-<old>.<name>` volume. The group
   and global artifact volumes (`aaestro.group.<group>.artifacts`, `aaestro.global.artifacts`)
   are not keyed by an agent — skip them.

5. **Local memory.** The Memory Service keeps entries in one store (sqlite by default, the
   `memory-data` volume; `memory.path` in the settings). Local spaces are named
   `local:<agent>:<alias>`; group and global spaces and run spaces are not affected. The table is
   append-only: a trigger aborts every `UPDATE` (`src/aaestro/memory/store.py:50`, postgres
   `src/aaestro/memory/postgres.py:62`), so the trigger is dropped for the update and the next
   service start recreates it (`CREATE TRIGGER IF NOT EXISTS`). The vector / lexical index lives in
   the service's memory and is rebuilt from the store on start (`indexer.warm`,
   `src/aaestro/memory/bootstrap.py:207`), so no separate reindex is needed. Take a copy of the
   database file first, then with the service stopped (step 2), once per agent:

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
       if t not in tables:  # a database made by an older service lacks the last two tables
           continue
       c.execute(f"UPDATE {t} SET space = 'local:' || ? || substr(space, ?) "
                 "WHERE space LIKE 'local:' || ? || ':%'", (new, len("local:" + old) + 1, old))
   c.execute("UPDATE memory_entries SET agent = ? WHERE agent = ?", (new, old))
   c.commit()
   print(c.execute("SELECT count(*) FROM memory_entries WHERE space LIKE ?",
                   (f"local:{old}:%",)).fetchone())
   PY
   ```

   Check: the printed count is `(0,)`, and after `site start memory-service` a search in the new
   space returns the old entries. If the site runs the postgres backend, the same statements
   apply with its trigger names. A single space's index can also be rebuilt
   on demand with `aaestro memory-reindex <space>` (see [recovery](recovery.md)).

6. **Permission rules and identities.** The access store (`/var/lib/aaestro/access.db` in the
   `control-data` volume, `access_store` in `configs/site.yaml`) holds grants, revocations and
   asks by agent key (`src/aaestro/access/store.py:297-350`). A rule only matches a request whose
   target is exactly its own (`Rule.covers`, `src/aaestro/access/model.py:145`), so the key has to
   move in the target too, not only in `rules.agent` — otherwise a revocation silently stops
   applying. Which targets carry a key:

   | Kind | Target | Carries a key | Evidence |
   |---|---|---|---|
   | `a2a` | the callee agent | yes — the whole target | `src/aaestro/access/baselines.py:258-268` |
   | `memory` | `local:<agent>:<alias>` | yes — local spaces | `src/aaestro/access/baselines.py:209` |
   | `memory` | `group:<group>:<alias>`, `global:global:<alias>`, `run:<run_id>:<alias>` | no | `src/aaestro/access/baselines.py:38-47` |
   | `mcp_tool` | `server/tool` | no | `src/aaestro/access/baselines.py:527` |
   | `egress` | `host[:port]` | no | |
   | `model`, `decision` | provider name | no | |

   Other columns: `rules.decided_by` / `rules.requested_by` can hold the permission agent's key;
   `pending_asks.agent` holds the agent of a held call (its target is only `mcp_tool` / `egress`,
   its `decided_by` is `operator` or `system:timeout`). Identities and tickets are re-issued by
   the new deployment, and `verified_tickets` holds hashes only — nothing to do there. With the
   control plane stopped, once per agent (the store has no `UPDATE` trigger):

   ```sql
   BEGIN;
   UPDATE rules SET agent = '<new>' WHERE agent = '<old>';
   UPDATE rules SET target = '<new>' WHERE kind = 'a2a' AND target = '<old>';
   UPDATE rules SET target = 'local:<new>:' || substr(target, length('local:<old>:') + 1)
     WHERE kind = 'memory' AND target LIKE 'local:<old>:%';
   UPDATE rules SET decided_by = '<new>' WHERE decided_by = '<old>';
   UPDATE rules SET requested_by = '<new>' WHERE requested_by = '<old>';
   UPDATE pending_asks SET agent = '<new>' WHERE agent = '<old>';
   COMMIT;
   ```

   Also change `access_stewards: [permission-agent]` in the settings file to the new key of the
   permission agent. Check — all four are 0:

   ```sql
   SELECT count(*) FROM rules WHERE agent = '<old>' OR decided_by = '<old>' OR requested_by = '<old>';
   SELECT count(*) FROM rules WHERE kind = 'a2a' AND target = '<old>';
   SELECT count(*) FROM rules WHERE kind = 'memory' AND target LIKE 'local:<old>:%';
   SELECT count(*) FROM pending_asks WHERE agent = '<old>';
   ```

7. **Start the control plane and Memory Service.** `site start control-plane memory-service`. The
   next step calls the control API, which was stopped in step 2. Check: `curl -s http://127.0.0.1:8700/v1/health`
   answers and the memory search from step 5 finds the old entries.

8. **Materials and build.** Materials and build records are keyed by the old name and are not
   renamed; push the new directory under the new key and build again (the old image tag is not
   reused):

   ```bash
   AAESTRO_CONTROL_TOKEN="$TOKEN" uv run aaestro agent-push 01mahhb0e23cht4wvny9h03mfe \
     examples/materials/01mahhb0e23cht4wvny9h03mfe
   AAESTRO_CONTROL_TOKEN="$TOKEN" uv run aaestro agent-build 01mahhb0e23cht4wvny9h03mfe --wait
   ```

   Check: the build record says `built` and `docker image ls aaestro/agent-01mahhb0e23cht4wvny9h03mfe`
   shows the tag.

9. **Environment and channels.** Rename every exported `AAESTRO_AGENT_TOKEN_<NAME>` to the
   upper-cased key (`AAESTRO_AGENT_TOKEN_01MAHHB0E8WR7KSC8J61HCQQW0` for the planner). In every
   `channels/*.yaml` change the bound graph to the new graph key. Check:
   `uv run aaestro validate` exits 0.

10. **Deploy under the new keys.** Deploy
   each graph by its key (`POST /v1/deployments`). Runs
   started under an old graph name stay in the run store as history; they cannot be resumed
   because the old graph key is no longer in the catalog (expected, not exercised). Submit new
   runs by the new key. Check: every deployment reaches `ready`, a direct invoke of an agent by its
   key answers, and the memory search from step 5 finds old entries.

11. **Clean up — after you are satisfied.** Destructive, so the operator decides: delete the old
    volumes (`docker volume rm aaestro-<old>.<name>`), old images (`docker image rm
    aaestro/agent-<old>:<version>`), the old `rules` rows (none are left after step 6), the old
    materials and build rows, the old `agents/<old>` secret directories (step 3 moved them), and
    the database copy from step 5.

## If something is wrong

Steps 3, 4 and 5 copy or rename without deleting the old data (except the in-place SQL, which is
why the file is copied first), so a failed move is undone by restoring the copy and moving the
secret directory back, then going back to the old commit.
