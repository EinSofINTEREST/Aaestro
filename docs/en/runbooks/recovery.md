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
   `aaestro run resume <run_id>`.

Saves (`aput`, `aput_writes`) and restores (`aget_tuple`) are counted on the checkpointer the orchestrator hands to LangGraph, and their failures surface as `STOR_001` / `STOR_002`. The `failed` series for each operation is exposed at 0 when that instrumentation is attached at startup, so the first failure still fires the alert.

Do not delete checkpoints to "clear" the error — they are the only path back to a
consistent state.

## Service Run Halted

`GRAPH_005` means a service run exceeded `max_failure_streak` and stopped deliberately,
so a crash loop cannot burn model quota indefinitely.

1. Read the halted run's error-code distribution — the streak has one dominant cause
   far more often than not.
2. Fix that cause (provider quota, MCP server, topology).
3. Resume from the last iteration checkpoint: `aaestro run resume <run_id>`.

The alert has two branches. The graph exposes its `halted` series at 0 when it records its first iteration result; once that 0 has been scraped at least once, a halt is a change from 0 to 1 and `increase()` fires on it for the next 10 minutes. A fast crash loop can halt before that first scrape, so the series first appears already at 1 — `increase()` never sees a series' first sample. The second branch catches that: a `halted` series above 0 with no sample at all in the window 10 to 20 minutes ago fires for 10 minutes after it appears. After a control-plane restart the new 0 is measured as a counter reset, so a halt after it is seen the same way. What is not seen: the previous process left the series at 1, the restart came within about 10 minutes of that series' last scrape, and the new process halts before its 0 is scraped — the samples on either side are both 1 and the gap is too short to count as a new series. The series is not exposed earlier because a zero series right after start makes `ServiceRunStalled` fire before the first iteration ends. Scrape gaps shorter than 10 minutes do not re-fire an earlier halt; after a Prometheus gap longer than that, an earlier halt fires the alert once more. A halt that lands inside a scrape gap of 10 to 20 minutes is delayed: the second branch stays blocked until 20 minutes after the series' last sample before the gap, and then fires for only (gap − 10) minutes — with promtool 2.37, an 11-minute gap fires once at 41m and a restart plus a 12-minute gap fires at 41–42m. The same delay applies when a restart leaves the series at 1 and the run halts again 10 to 20 minutes later. The window edges depend on the Prometheus version (3.x makes the left edge of a range selector open); the promtool test was run on 2.x only. The expression is pinned by `deployments/monitoring/alerts_test.yaml` (`promtool test rules deployments/monitoring/alerts_test.yaml`).

The run continues from the **next** iteration; completed iterations are not repeated.
Its state is read back from the checkpointer, even after the control plane restarted: the
output of the last iteration if it finished, or the input of the last iteration if it failed
(a failed iteration's partial results are dropped, as in a live run). A run that left no
iteration checkpoint cannot be resumed (`STOR_002`) — start a new run instead.

## Node Failure Mid-Run

A node failure (`GRAPH_002`) does not corrupt graph state — the failed node's output is
never merged.

1. `aaestro run trace <run_id>` — find the failing node and its `task_id`.
2. Reproduce the agent in isolation with the stored request: `aaestro replay <task>`.
3. After fixing, resume: `aaestro run resume <run_id>`. Nodes that already succeeded do
   not re-execute.

## Memory Index Corruption

`MEM_003` (indexing backlog, or an embedding failure — at indexing or query time, including an embedding response that could not be interpreted) or `MEM_004` (query or search failure / corrupt index).

1. Check `aaestro_memory_index_lag_seconds`. Sustained lag means the indexing queue is
   not draining — usually the embedding provider.
2. Rebuild when the index is corrupt or the embedding model changed:
   `aaestro memory reindex <space>`.
3. Search keeps serving from the **old** index during a rebuild, switching atomically on
   completion — reindexing does not take memory offline.

### After a Memory Service restart

The search index lives in the service's memory; the entries live in the store. On start the
service queues every stored entry for indexing (`memory index warm-up queued`, with the entry
count) and the normal indexing loop rebuilds the index. Until `memory index warm-up completed`
is logged, older memories may be missing from search results. Progress shows in
`aaestro_memory_index_lag_seconds`, measured from the restart rather than from when each entry
was stored. Every restart embeds every entry again — with a paid embedding provider, that cost
grows with the store.

## Upgrading to per-deployment names

Container, sidecar and network names now carry the deployment id
(`aaestro-<deployment>-<agent>-<replica>`, `aaestro-<deployment>-<agent>--mcp-<server>`,
`aaestro-<deployment>-<agent>--mcp`). Containers started before the upgrade keep the old names
(`aaestro-<agent>-<replica>`, `aaestro-<agent>--mcp-<server>`).

1. **Upgrade the control plane first, then the egress proxy and agent images.** The registry now
   answers `deployment_id` on `POST /v1/access/identities`; a proxy that does not get the key still
   addresses sidecars by their old names, which is the right address for a sidecar started before the
   upgrade.
2. After the restart the control plane reattaches old containers: it looks for the new name, and
   if there is none, takes over the old-named container whose `aaestro.deployment` label is this
   deployment (a container with no label only if no other live deployment declares that agent). The
   next restart of that replica gives it the new name.
3. **A2A links of a deployment that was started before the upgrade can break.** Peers and the A2A host
   always use the new name, but a taken-over container still has the old one. Tear such a deployment
   down after the upgrade and deploy it again; until you do, its A2A calls may fail.
4. For a while two sidecars can run for one agent — the new one and the old-named one. Both count toward
   the group quota. Teardown removes the old one, and its network, too.
5. If a teardown leaves a deployment `lost` (a sidecar or container it could not remove or read), tear
   it down again until it is `stopped`.
6. **Before rolling back to an older version, tear down every deployment.** The older code finds
   containers by the old names and would not see, or would remove, the ones named with deployment ids.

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
