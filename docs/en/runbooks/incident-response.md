# Incident Response

**[한국어](../../ko/runbooks/incident-response.md)** | English

How to respond when an Aaestro alert fires. Normative rules:
[05-error-handling.md](../../../.claude/rules/05-error-handling.md).

## Severity

| Level | Meaning | Examples |
|---|---|---|
| **P0** | Whole-system failure | All runs failing, checkpoint loss |
| **P1** | Core capability down | Key agent down, >50% failure rate |
| **P2** | Degraded | Single agent slow, one tool failing |
| **P3** | Minor | Small quality regression |

## First Five Minutes

1. Open the **Overview** dashboard — is this one agent, one graph, or the host?
2. Filter logs by `run_id` — one id links orchestrator → runtime → agentd → protocol.
3. Check the **error code distribution**. The prefix decides the response:
   `LLM_*` (provider), `RT_*` (container), `MCP_*` / `A2A_*` (protocol),
   `GRAPH_*` (topology/state), `STOR_*` (checkpoint).

## By Alert

### AgentHighFailureRate

Task failures exceed 10% for one agent.

1. Find the container with `docker ps -a --filter label=aaestro.agent=<agent> --filter label=aaestro.replica` (the `replica` label exists only on agent containers, so MCP sidecars, which carry `aaestro.role=mcp-sidecar`, are left out; narrow further with `--filter label=aaestro.deployment=<id>`), then run `docker logs <container>` and note the dominant `error_code`.
2. `LLM_001` (rate limit) → see [ModelRateLimited](#modelratelimited).
   `LLM_005` (max turns) → the prompt is likely looping; check the promptset version.
   A failing tool does not show up here: its failure goes back to the model as an error
   result, and the task fails only if the model then gives up (often `LLM_005`). See
   [ToolHighFailureRate](#toolhighfailurerate).
3. If a recent deploy correlates, roll back the module version — module versioning
   makes this immediate.

### ToolHighFailureRate

More than 20% of one tool's calls on one agent failed for 10 minutes. Tool failures do not
fail the task — each one goes back to the model as an error result — so this alert, not
[AgentHighFailureRate](#agenthighfailurerate), is where a broken tool shows up.

1. Find the container with `docker ps -a --filter label=aaestro.agent=<agent> --filter label=aaestro.replica` (add `--filter label=aaestro.deployment=<id>` to narrow to one deployment), run `docker logs <container>`, filter `tool call failed, returned to model` and read
   `error_code` for the `tool` in the alert.
2. `SKILL_001` → the skill raises; check the skillset version and its inputs.
   `TO_002` → the tool is slow or hanging; check its timeout and the service behind it.
   `MCP_002` / `MOD_001` → the model calls a tool the agent does not have; check the
   promptset against the declared skillsets and MCP servers.
   `MCP_003` / `MCP_004` → the MCP server fails or the transport drops; see the Protocol
   dashboard.
3. If a recent deploy correlates, roll back the skillset or the MCP sidecar image version.

### AgentDown

> Looking up an agent by display name: `aaestro_agent_info{agent, display_name}` maps the agent key to its display name (Overview dashboard, "Agent keys and display names"). Logs of an agent that declares a display name carry `agent_display_name`. The info metric exists only while a replica of that agent is being scraped — when every replica is down the series is gone, so read `metadata.display_name` from the stored manifest with the control plane route `GET /v1/agents/{agent}` (operator token; it reads the catalog and does not reach a replica).

`aaestro_agent_health == 0` for 3 minutes. The gauge is per replica (`agent`, `replica`, `deployment` labels), so one unhealthy replica fires even when its siblings are healthy. Replica numbers restart at 0 in every deployment of the same agent; `deployment` tells them apart.

1. Take `replica` and `deployment` from the alert labels and find that container with `docker ps -a --filter label=aaestro.agent=<agent> --filter label=aaestro.replica=<n> --filter label=aaestro.deployment=<id>`. Read its `docker logs` for a failed start: the `error_code` (`MCP_001`, `CFG_002`; see step 2) shows what did not load. An agent inspect command is not in the CLI yet.
2. A failed `initialize()` keeps the container from reaching Ready. The usual causes are
   `MCP_001` (a required MCP server failed to start) and `CFG_002` (a secret key does
   not resolve in any scope).
3. Restart only the affected agent — running graphs resume from their checkpoints.

### ContainerRestartLoop

More than five restarts in ten minutes.

1. Check `reason` on `aaestro_container_restarts_total`: `unhealthy` (replaced after failing
   health checks), `failed` (the replacement did not happen — the new container did not start, or
   the old one could not be removed — retried after the next backoff), `gave_up` (the ceiling was hit — see [AgentFailed](#agentfailed)). An OOM kill still
   counts as `unhealthy`, but before replacing the container the runtime logs a WARN
   `agent container was oom killed; restarting` with `error_code="RT_003"` when Docker reports
   `State.OOMKilled` (exit code 137 alone is any SIGKILL and is not logged). If you see it — or
   `oom` in `docker events --filter event=oom` — raise `runtime.resources.memory` or lower
   concurrency; restarting does not fix it.
2. Repeated `failed` means the replacement keeps failing with an error that a retry could clear —
   a retryable `RT_001` (the container did not start) or `RT_004` (the image could not be fetched
   because the daemon or the registry did not answer). `RT_001` with the message
   `previous container not removed; replacement not started` is different: the daemon refused to
   remove the old container, so the runtime did not start a new one beside it — check the daemon
   and the container (`docker ps -a --filter label=aaestro.agent=<agent>`), not the image. While it
   retries, the replica stays listed as **Unhealthy** and receives no tasks. If the ceiling (five
   restarts in ten minutes) is hit, the replica goes **Failed**; a container that was never removed
   stays listed with its handle, and the next stop or redeploy removes it. A missing image or a spec the runtime refuses is not
   retried at all — it ends in [AgentFailed](#agentfailed) with `reason="permanent"`.
3. A restart whose container fails to start with a retryable error still counts. After five
   restarts in ten minutes the runtime marks the agent **Failed** and stops retrying. Fix the
   cause, then redeploy.
4. An agent that is restarted **while it is still starting** — never healthy, restarted at
   `interval_s × unhealthy_threshold` — needs a longer startup grace, not a fix to the agent. Raise
   `runtime.health_check.startup_grace_s` and `orchestrator.deployment_ready_timeout_s` together;
   raising only the grace lets the deployment give up first (`RT_002`).

**Sidecars are not counted.** An MCP sidecar (`transport` with a `sidecar:` block) is restarted by
Docker, not by the runtime: `on-failure` with at most five retries (`SIDECAR_RESTART`). Docker's
count has no time window and is only reset when the container is recreated, unlike the agent's
five-in-ten-minutes ceiling. The runtime does not count these restarts:
`aaestro_container_restarts_total` covers agent containers only, so Docker's sidecar retries never
raise `ContainerRestartLoop` or `AgentFailed` by themselves. A **required** sidecar can still cause
both indirectly — once the agent's reconnects are exhausted its health turns `unhealthy`, the
runtime restarts the agent, and those agent restarts are counted (ending in `gave_up`). When an agent
restart loop shows `mcp:<server>` unhealthy, check its sidecar before the agent. An `optional: true`
sidecar only degrades the agent and triggers neither.

1. Look for it directly: `docker ps -a --filter label=aaestro.role=mcp-sidecar --filter label=aaestro.agent=<agent>`,
   then `docker inspect -f '{{.RestartCount}} {{.State.Status}}' <container>`. `RestartCount` near 5
   with `exited` means Docker gave up.
2. Once Docker gives up, the server is gone for that agent. Tool calls fail with `MCP_004`; after
   reconnect attempts are exhausted the health component `mcp:<server>` is `unhealthy` (an
   `optional: true` server is reported `degraded` with `optional server unavailable` instead, so the
   agent is not restarted for it).
3. Fix the cause (`docker logs <container>`), then tear the deployment down and deploy it again — sidecars are per deployment, so the new deployment starts its own (the container's `aaestro.deployment` label tells which deployment owns it).

### AgentFailed

A replica's restarts ended in **Failed** — the runtime will not restart it again.

1. Check `reason` on `aaestro_container_restarts_total`: `gave_up` (five restarts in ten minutes
   — the cause is in [ContainerRestartLoop](#containerrestartloop)) or `permanent` (the
   replacement failed with a non-retryable error, so it was not retried).
2. For `permanent`, the `agent restart failed permanently` log carries the `error_code`. `RT_004`
   means the image exists neither locally nor in its registry — build or push it. `RT_001` means
   the container spec or the agent network does not match the runtime. Retrying would fail the
   same way.
3. Fix the cause, then redeploy. A Failed replica receives no tasks and is no longer health-checked.

### ModelRateLimited

The provider is rejecting requests.

1. Reduce the per-agent semaphore so fewer calls are in flight.
2. Switch to a fallback model if the graph tolerates it.
3. `RATE_LIMIT_RETRY` already backs off up to 300s — sustained alerts mean the quota
   itself is too small, not that retries are missing.

### DecisionModelMostlyUncertain

A decisionset question answers `uncertain` more than half the time, so the decision model is
mostly handing work back to the LLM path.

1. Check `aaestro_decision_bands_total` per question — one question, or all of them? One
   question means its wording or bands; all of them means the provider or the locale.
2. Re-run the calibration for that decisionset version (`aaestro decision calibrate <ref> --live ...` —
   06 Calibration, the labeled set under the module's `calibration/`; `--live` calls the provider and
   costs money) and compare `calibration/report.json` with the declared `act_at` / `reject_at`.
3. Publish a new decisionset version with corrected bands (patch) or wording (minor). The
   system keeps working meanwhile — `uncertain` always takes the original path.

### DecisionModelUnavailable

Decisions are falling back because the provider times out, errors, or its circuit is open.

1. Nothing is broken for users: every use treats `unavailable` as `uncertain`. The cost is
   more LLM work and less filtering, not wrong answers.
2. Check the egress proxy logs for the provider's base URL (`DEC_001` / `DEC_002` / `TO_004`)
   and the provider's status page.
3. If the provider is down for long, lower `decision.timeout_s` or disable `spec.decision`
   on the busiest agents so tasks stop paying the timeout on every judgment.

### ServiceRunStalled

A service run is active but has made no progress for 30 minutes.

1. Check `aaestro_service_idle_delay_seconds` — a run sitting at the idle ceiling is
   **working as designed** if there is genuinely no input.
2. If input exists, the watcher node is likely failing silently. Read the iteration logs
   (`iteration` field) and confirm the `is_idle` predicate is not always true.
3. Iterations skipped by an `on_reject: skip_iteration` gate count as progress, so this alert stays quiet
   while every iteration is being rejected or expiring. Watch
   `increase(aaestro_service_iterations_total{status="skipped"}[1h])` next to
   `aaestro_approval_decisions_total{verdict=~"reject|timeout"}`: a graph whose skipped count keeps rising
   with no `completed` is waiting on a gate nobody approves.

### AccessRegistryUnreachable

An enforcement point (Memory Service, egress proxy, or an A2A server) cannot reach the access
registry in the control plane.

1. While this fires, decisions that are not already cached are **denied** and permissions
   that were already allowed keep working — until the decision's `valid_until` when it has one
   (a grant behind it), with no deadline otherwise (a declaration). A
   revocation made now is **not applied** until the registry is reachable again. A registry that
   answers but **rejects** the enforcement point (a wrong enforcer token) is not an outage: the
   enforcement point drops its cache and denies everything — see
   [AccessRegistryRejected](#accessregistryrejected). An answer whose shape is wrong (not JSON,
   missing fields) counts as unreachable: look at the control plane's version and the
   `access registry answer malformed` log line.
2. Check the control plane process and the network between it and the `component` in the
   alert.
3. If a revocation is urgent, stop the affected agent's containers — that does not depend on
   the registry. See [access-control.md](access-control.md#when-the-registry-is-unreachable).

### AccessRegistryRejected

The access registry answered an enforcement point (Memory Service or egress proxy) with 401 or
403: its credential is refused. This is a configuration error, not an outage, so
`aaestro_access_registry_reachable` stays 1. An A2A server's refused credential is not counted
here — [A2aInboundMisconfigured](#a2ainboundmisconfigured) covers it.

1. The enforcement point drops its cache and denies every decision until the credential works.
2. Check the `component` label and the `access registry rejected the request` log line. Fix the
   enforcer token and redeploy that component.
3. The alert clears once no refusal has been counted for the alert window.
4. The counter is exposed at 0 when the enforcement point starts, so the very first refusal after a start still fires the alert.

### A2aInboundMisconfigured

An A2A server's own credential was refused by the access registry while it was verifying a
caller (`aaestro_a2a_refusals_total{reason="misconfigured"}`). This is a configuration error on
the callee, not an outage of the registry: every inbound call to that `callee` fails.

1. Look for the `a2a inbound undecidable, registry rejected the callee credential` ERROR in the callee's logs — it is written once per
   state change, so the counter, not the log volume, shows how long it lasts.
2. Fix the agent identity the callee presents to the registry and redeploy that agent.
3. The alert clears once no refusal has been counted for the alert window.
4. Every `reason` series is exposed at 0 when the callee starts, so the very first refusal after a start still fires the alert.

### AccessGrantRefusalsSpike

The registry refused many grants in ten minutes: requests above an expansion ceiling, a
permission agent granting to itself, a worker agent calling the grant API directly, or a grant of a
memory space the agent has no reference for (not its own, its group's or global, #1324).

1. Group the refusals by requester in the logs (`decided_by`, `resource`, `target`).
2. A single worker agent behind most refusals is likely being steered by untrusted input.
   Revoke its outstanding grants and inspect the run that triggered the requests.
3. Refusals are the ceiling doing its job. Raise a ceiling only by changing the group
   declaration, never to silence this alert.

### MemoryCurationHalted

A memory curation pass judged ten or more new candidates, more than half of them `reject`,
and stopped without recording or deactivating anything (passes with fewer than ten new
judgments never halt). A healthy question rejects a minority; this means the curation
question or its bands are wrong for that space.

1. Find the pass in the logs: ERROR `memory curation pass halted, reject ratio above limit`
   (`memory_space`, `question`, `act`, `uncertain`, `reject`). No memory text is logged.
2. The halt covers that one pass only. The halted pass stored and deactivated nothing, but the
   next pass judges and applies again: a different mix of candidates can bring the ratio under
   the limit, a pass with fewer than ten new judgments never checks it, and rejects stored by
   earlier passes are deactivated without asking the decision model or checking the ratio.
   To keep the space as it is while you investigate, run curation in `record` mode — set
   `memory.curation.mode: record` in the framework config and restart the Memory Service;
   `record` stores judgments without deactivating or purging anything. Switching to `record`
   and restarting only stops changes made after shutdown completes: deactivations and purges
   already handed to the store worker finish during shutdown, so check the space's
   tombstones for changes made around the restart separately.
3. Recalibrate or rewrite the question (06 Calibration) and publish it as a new decisionset
   version. Bumping the decisionset alone changes nothing: the loop reads the memoryset's
   `curation.question`, a full versioned ref. Published versions are immutable, so publish a
   new memoryset version whose `curation.question` points to the new ref, move the attachments
   (manifest · group · global) to it, and restart the Memory Service — targets are built once
   at startup. Judgments are stored per question ref, so the new ref re-asks every entry.
   Do not raise the ratio limit to silence the alert.

## Escalation

Page for P0/P1. For P2/P3, file an issue with the `run_id` and the error-code
distribution attached — those two make the failure reproducible.

## See Also

- [recovery.md](recovery.md) — restoring runs and reindexing memory
- [access-control.md](access-control.md) — emergency revocation and registry outages
