# Recovery

**[한국어](../../ko/runbooks/recovery.md)** | English

Restoring runs, checkpoints, and memory indexes after a failure. Normative rules:
[05-error-handling.md](../../../.claude/rules/05-error-handling.md).

## Checkpoint Failures

`STOR_001` (save) or `STOR_002` (restore) means run recovery is at risk — a run that
cannot checkpoint cannot resume.

1. Check the checkpointer backend first (Redis/PostgreSQL connectivity, disk space).
2. Runs already in flight keep executing; they lose only the ability to resume.
3. Once the backend is healthy, resume from the last good checkpoint:
   `aaestro run-resume <run_id>`.

Saves (`aput`, `aput_writes`) and restores (`aget_tuple`) are counted on the checkpointer the orchestrator hands to LangGraph, and their failures surface as `STOR_001` / `STOR_002`. The `failed` series for each operation is exposed at 0 when that instrumentation is attached at startup, so the first failure still fires the alert.

Do not delete checkpoints to "clear" the error — they are the only path back to a
consistent state.

## Service Run Halted

`GRAPH_005` means a service run exceeded `max_failure_streak` and stopped deliberately,
so a crash loop cannot burn model quota indefinitely.

1. Read the halted run's error-code distribution — the streak has one dominant cause
   far more often than not.
2. Fix that cause (provider quota, MCP server, topology).
3. Resume from the last iteration checkpoint: `aaestro run-resume <run_id>`.

The alert has two branches. The graph exposes its `halted` series at 0 when it records its first iteration result; once that 0 has been scraped at least once, a halt is a change from 0 to 1 and `increase()` fires on it for the next 10 minutes. A fast crash loop can halt before that first scrape, so the series first appears already at 1 — `increase()` never sees a series' first sample. The second branch catches that: a `halted` series above 0 with no sample at all in the window 10 to 20 minutes ago fires for 10 minutes after it appears. After a control-plane restart the new 0 is measured as a counter reset, so a halt after it is seen the same way. What is not seen: the previous process left the series at 1, the restart came within about 10 minutes of that series' last scrape, and the new process halts before its 0 is scraped — the samples on either side are both 1 and the gap is too short to count as a new series. The series is not exposed earlier because a zero series right after start makes `ServiceRunStalled` fire before the first iteration ends. Scrape gaps shorter than 10 minutes do not re-fire an earlier halt; after a Prometheus gap longer than that, an earlier halt fires the alert once more. A halt that lands inside a scrape gap of 10 to 20 minutes is delayed: the second branch stays blocked until 20 minutes after the series' last sample before the gap, and then fires for only (gap − 10) minutes — with promtool 2.37, an 11-minute gap fires once at 41m and a restart plus a 12-minute gap fires at 41–42m. The same delay applies when a restart leaves the series at 1 and the run halts again 10 to 20 minutes later. The window edges depend on the Prometheus version (3.x makes the left edge of a range selector open); the promtool test was run on 2.x only. The expression is pinned by `deployments/monitoring/alerts_test.yaml` (`promtool test rules deployments/monitoring/alerts_test.yaml`).

The run continues from the **next** iteration; completed iterations are not repeated.
Its state is read back from the checkpointer, even after the control plane restarted: the
output of the last iteration if it finished, or the input of the last iteration if it failed
(a failed iteration's partial results are dropped, as in a live run). A run that left no
iteration checkpoint cannot be resumed (`STOR_002`) — start a new run instead.

## Node Failure Mid-Run

A node failure (`GRAPH_002`) does not corrupt graph state — the failed node's output is
never merged.

1. Find the failing node and its `task_id` in the logs of the control plane / orchestrator, filtered by `run_id` (a run trace command is not in the CLI yet). To redo the run from an earlier checkpoint, list them with `aaestro run-checkpoints <run_id>` and fork with `aaestro run-fork <run_id> --checkpoint <checkpoint_id>`.
2. Reproducing an agent in isolation from the stored request is not in the CLI yet.
3. After fixing, resume: `aaestro run-resume <run_id>`. Nodes that already succeeded do
   not re-execute. A fix that bumps the graph version cannot be resumed (`409` `GRAPH_006`) —
   the run finishes on the version it started with, so submit a new run instead.

## Memory Index Corruption

`MEM_003` (indexing backlog, or an embedding failure — at indexing or query time, including an embedding response that could not be interpreted) or `MEM_004` (query or search failure / corrupt index).

These codes do not show up as failed tasks when the task-entry auto-recall hits them: the task continues without recalled
memory, and the only trace in the agent is the agentd warning `auto-recall failed, task continues without recalled memory`
(`agent`, `task_id`, `error_code`). Search the agent logs for it to find the affected tasks.

1. Check `aaestro_memory_index_lag_seconds`. Sustained lag means the indexing queue is
   not draining — usually the embedding provider.
2. Rebuild a corrupt index of one space (`space` is the space id, e.g. `local:<agent>:<alias>` or
   `run:<run_id>:<alias>`):

   ```bash
   read -rs AAESTRO_MEMORY_ADMIN_TOKEN && export AAESTRO_MEMORY_ADMIN_TOKEN   # the service's operator credential, typed without echo or history; the CLI has no flag for it, so it never appears in a command line
   aaestro memory-reindex local:researcher:longterm
   ```

   The service address is `--memory-url`, else `$AAESTRO_MEMORY_URL`, else `http://127.0.0.1:8090`
   (an empty `$AAESTRO_MEMORY_URL` counts as unset and the default is used, but an explicitly empty
   `--memory-url` is refused, not replaced; an address with a user, password, query or fragment is
   refused too). Any space id works, including an
   alias with `/` — the id goes in the request body.
   The output is `space`, `entries` (how many entries were actually indexed) and `status: reindexed`
   (`--json` is supported). Without the credential, with an address that is not a plain http(s) URL or
   with a space id outside the identifier rule (empty, whitespace or control characters, over 512
   characters) the command does not call the service (`CFG_001` / `CFG_001` / `VAL_002`); a service it
   cannot reach is `NET_001`; a service that predates the route is `NF_001` with `kind: no_route`; the service's typed errors are shown as they are
   (`MEM_001` for a wrong credential, `VAL_002` for a malformed space id, `NF_001` for a space with no
   stored entry and no index, `MEM_003` when the build fails or indexing is off — the old index stays
   in place).
3. What the command does: it rebuilds the space's index from **all** its stored entries (deactivated
   ones included — hiding is a search-time filter) with the service's **current** embedder, then swaps
   it in at once. The snapshot, build and swap are one job on the store worker, so **search and append
   on that service wait until it finishes** (a known limit, like a long indexing drain); a search sees
   either the old index or the new one, never a half-replaced one. There is no timeout on the wait
   (connecting is capped at 30 s) — a large space takes a while, and if you interrupt the command the
   service still finishes the job.
4. Changing the **embedding model** is not this command's job: the embedder is one per service, taken
   from the first declared memoryset. Bump the memoryset version, redeploy, and restart the service —
   the warm-up below re-embeds every stored entry with the new embedder.
5. Hide, restore or delete one entry, or preview a curation pass, through the control plane (needs
   only the control plane token; the control plane must have `AAESTRO_MEMORY_URL` and
   `AAESTRO_MEMORY_ADMIN_TOKEN` in its own environment, else `CFG_001`):

   ```bash
   aaestro memory-curate local:researcher:longterm --dry-run          # judgments only, nothing recorded
   aaestro memory-deactivate <entry_id> --reason "duplicate fact"
   aaestro memory-restore <entry_id> --reason "kept after review"
   aaestro memory-delete <entry_id>                                   # permanent
   ```

   `memory-curate` refuses to run without `--dry-run`. Look at `status` first: `below_trigger` (the space is not past `trigger_entries`) or `halted` means
   `would_deactivate` is empty and nothing would be applied. A service that cannot be reached is `MEM_004`
   (`details.reason: unreachable`, retryable); an answer that does not match the request is `MEM_004`
   (`details.reason: unreadable`) — the action is not reported as done. Details: [API](../api.md) "Operator actions on memory entries".

### After a Memory Service restart

The search index lives in the service's memory; the entries live in the store. On start the
service queues every stored entry for indexing (`memory index warm-up queued`, with the entry
count) and the normal indexing loop rebuilds the index. Until `memory index warm-up completed`
is logged, older memories may be missing from search results. Progress shows in
`aaestro_memory_index_lag_seconds`, measured from the restart rather than from when each entry
was stored. Every restart embeds every entry again — with a paid embedding provider, that cost
grows with the store.

## Upgrading to per-deployment names

Container, sidecar and network names are now fixed-length hashes (`aaestro-` + 20 hex characters)
recorded in the deployment store's name table, so they no longer show the agent. Find containers by
label instead: `docker ps -a --filter label=aaestro.agent=<agent>` (also `aaestro.deployment`,
`aaestro.replica`). Containers started before the upgrade keep the names they had, either
`aaestro-<deployment>-<agent>-<replica>` / `aaestro-<deployment>-<agent>--mcp-<server>` (deployment ids)
or the older `aaestro-<agent>-<replica>` / `aaestro-<agent>--mcp-<server>`.

1. **Upgrade the control plane first, then the egress proxy and agent images — and do not create or
   redeploy a deployment that has sidecars until the proxy is upgraded.** The registry now answers
   `deployment_id` and `sidecars` on `POST /v1/access/identities`. A sidecar the new control plane
   starts has a hashed name only. An old proxy ignores `sidecars` and computes the #476 name, and an old
   agentd image (including a custom image baked on an old base, in a deployment without the proxy)
   ignores `AAESTRO_MCP_SIDECARS` and does the same, so that deployment's sidecar MCP calls fail.
   Rebuild custom images on the new base before deploying them. An old-named sidecar taken over from
   before the upgrade keeps its name and still works with an old proxy and an old agentd.
2. After the restart the control plane reattaches old containers: for a replica or sidecar with
   no row in the name table it looks for the old-named container and takes it over only if its labels
   (deployment, agent, replica) match (a container with no deployment label only if no other live
   deployment declares that agent). A container whose labels do not match is not taken over, and a
   warning is logged. The taken-over container goes into the table under its **old name**, and restarts,
   peers and sidecar addresses keep using it.
3. A2A links of a deployment that was started before the upgrade keep working: peers use the old name
   the table records. There is no need to tear such a deployment down for this.
4. For a while two sidecars can run for one agent — the new one and the old-named one. Both count toward
   the group quota. Teardown removes the old one, and its network, too.
5. If a teardown leaves a deployment `lost`, see [Deployment stuck in lost](#deployment-stuck-in-lost).
6. **Before rolling back to an older version, tear down every deployment.** The older code finds
   containers by the old names and would not see, or would remove, the ones named with deployment ids.

## Upgrading to per-ref module mounts

Containers now get only the module versions their manifest declares, one bind per ref at
`/app/modules/<type>/<name>/<version>` (#435); earlier versions mounted whole module roots.

1. After the upgrade, every `ready` deployment started by the old version becomes `lost` on the first
   reattach (`container hardening mismatch` — its `Mounts` differ). There is no fallback for the old
   layout. Tear each one down with `DELETE /v1/deployments/{id}` and deploy it again.
2. Replacing a whole module version directory (renaming a new directory over it) is not seen by a
   running container — it keeps reading the old content. Edit files in place, or redeploy.

## Deployment stuck in lost

A deployment is `lost` when the runtime cannot prove it is clean or gone. Its `error` field (in
`GET /v1/deployments/{id}`) and the WARN log `deployment lost` (`reason`) carry the cause.

**When it happens**

When reattach closes a deployment as `lost`, it attaches nothing and revokes that deployment's agent
identities. A deployment that was already `lost` before the restart is not revoked again (except one
whose record row is damaged).

| `reason` starts with | Cause |
|---|---|
| `agent containers not removed: …` | a teardown or a rolled-back start could not remove a replica, could not read a container's labels or check in the deployment store who owns one without a deployment label (it is not removed in either case; the latter logs WARN `container owner could not be checked; left for the next teardown`), or an engine cleanup of a rolled-back start is still pending. Also when the name table (`container_names`) kept failing during the cleanup: the named agents may have no container left (only their sidecar network could not be looked up); restore the deployment store and tear down again |
| `agent identities not revoked` (also after another reason: `…; agent identities not revoked`) | a teardown or a rolled-back start could not revoke the identities (ERROR `deployment identities not revoked`); they may still pass the enforcement points. Restore the access store and tear down again |
| `deployment containers could not be listed` | the teardown of a `lost` deployment removed what it knew but could not read the containers or labels of that deployment, or one has no `aaestro.agent` label. Check Docker (step 2 lists them), remove a container without that label by hand first — the teardown only removes containers by it — and tear down again. Also any teardown or rolled-back start where only the final check could not read the name table (`container_names`): the teardown request fails with that error (`STOR_003`); restore the deployment store and tear down again |
| (no own reason — appears as the one above) | a sidecar or this deployment's sidecar network could not be removed, the sidecar list or a sidecar's label / network name could not be read: the log shows `mcp sidecar removal failed`, `mcp sidecars could not be listed`, `mcp sidecar owner could not be checked` or `mcp sidecar network name could not be read` |
| `containers missing: …` | after a control plane restart a replica container was gone or could not be looked up |
| `mcp sidecars not restored: …` | reattach could not bring the sidecars back |
| `container hardening mismatch` / `network isolation mismatch` / `network isolation unverifiable` | reattach could not confirm the container's isolation; it is left alone and its identity is revoked |
| `cannot rebuild from declarations: …` | a manifest, a secret key or a graph node the deployment needs is gone |
| `a2a port already held: …` / `former container names not adopted` | reattach found a port conflict or could not take over old-named containers |
| `user limits of the deployer could not be decoded` | reattach could not read the deploying user's limits row; only that user's `ready` deployments are affected and their identities are revoked. ERROR `user limits could not be decoded; their deployments are not reattached` (`deployer`) |
| `deployment row could not be decoded: <columns>` (in `error`) | the deployment record row has unreadable columns; it reads as `lost` whatever was stored. There is no `deployment lost` WARN — the ERROR `deployment row could not be decoded; kept as lost until torn down` (`deployment_id`, `columns`) is logged at startup |

The old shared sidecar network (`aaestro-<agent>--mcp`) failing to delete does **not** make a
deployment `lost`.

The agent containers of a `lost` deployment are left in place. The running ones keep counting toward the host and group quota
and the deployer's limits until a teardown removes them, also after a control plane restart; one that had already exited when
the control plane started does not count. They get no traffic. If new deployments are
refused with `RT_006`, tear the `lost` ones down first.

**Resolve it**

1. Read the cause: `GET /v1/deployments/{id}` (`error`), and the control plane log for the warnings above.
2. Find what is left: `docker ps -a --filter label=aaestro.deployment=<id>` (add
   `--filter label=aaestro.agent=<name>` to narrow it). Sidecars carry the same label.
3. Remove the cause (Docker daemon unreachable, a container stuck, a missing manifest or secret).
   For hardening, mismatch or missing-container causes, redeploy instead of fixing in place.
4. Tear it down again: `DELETE /v1/deployments/{id}` (there is no CLI command for it). The
   teardown looks again and removes what is left; repeat until the record shows `stopped`. A
   `stopped` or `failed` record is returned unchanged.
   For a damaged limits row, fix it first with `PUT /v1/accounts/{name}/limits`; the fix does not reattach the `lost`
   deployments, so tear them down and deploy again. For a damaged deployment row, tear it down — it is not repaired in place.
   The teardown of a damaged row finds containers by the deployment label, and rewrites damaged `container_names` rows. If it
   fails with `containers of a corrupted deployment could not be identified` (`STOR_003`), check Docker and tear down again;
   a container without an `aaestro.agent` label has to be removed by hand first (step 2 lists them).
   Limitation: the teardown ends `stopped` but leaves the sidecar network of an agent that nothing names any more: it is not in
   the record, no container of it is left, and every `container_names` row of it is gone or damaged (in any column). A row whose
   deployment id column is damaged stays in the table after the teardown. Check `docker network ls --filter name=aaestro-`: the
   network has no labels, its name is `aaestro-` plus the output of `printf '%s\0' network <id> <agent> | sha256sum | cut -c1-20`.
   Remove it with `docker network rm <name>` (if the egress proxy is still attached, `docker network disconnect <name>
   <proxy container>` first).
5. Quota: a sidecar that is left behind keeps counting toward the host and group quota while the
   deployment is `lost`, until a teardown removes it. After a control plane restart the reattach counts it
   again. Not counted: a sidecar without the deployment label (from before #476, skipped without a log line),
   one whose label (or the sidecar list) cannot be read when no container of the agent is left or its manifest cannot be
   read (otherwise that container, running or exited, keeps the declared sidecar share), and one whose limits and manifest are both unreadable (these two leave a
   warning in the log). Free the quota by removing the sidecar with the steps above.

## Backup and Restore

| Asset | Cadence | Notes |
|---|---|---|
| Checkpointer DB | Daily | Required for run resume |
| Module registry | Git | `modules/`, `graphs/`, `agents/`, `groups/` are all committed |
| Config | Git | `configs/` |

Retention: run records and usage 1 year, checkpoints 30 days after completion, logs 30
days. Rehearse restores quarterly — an untested backup is not a backup.

## See Also

- [incident-response.md](incident-response.md) — triage when an alert fires
