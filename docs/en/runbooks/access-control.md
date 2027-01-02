# Access Control Operations

**[한국어](../../ko/runbooks/access-control.md)** | English

Revoking permissions from running agents, and what happens when the access registry is unreachable.
Background: [Access control](../architecture.md#access-control--decided-outside-the-container).

## Emergency Revocation

Something an agent can reach must stop now — a leaked memory space, an outside host, a remote MCP
tool, a connection to another agent.

1. **Revoke the permission.** In the UI: **권한** tab → pick the agent → write the reason → press
   **회수** (or **쓰기 회수** / **전체 회수** for memory) on the declared permission. Through the API:

   ```bash
   curl -X POST -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" -H 'content-type: application/json' \
     -d '{"agent": "researcher", "kind": "egress", "target": "api.search.example.com",
          "reason": "incident 311"}' \
     http://127.0.0.1:8700/v1/access/revocations
   ```

   | What to stop | `kind` | `target` | `mode` |
   |---|---|---|---|
   | writing a memory space, keep reading | `memory` | space id, e.g. `group:research:knowledge` | `rw` |
   | any use of a memory space | `memory` | space id | omit |
   | an outside host | `egress` | `host` or `host:port` (`:443` omitted) | omit |
   | one remote MCP tool | `mcp_tool` | `server/tool` | omit |
   | a whole remote MCP server | `egress` | the server's host | omit |
   | calls to another agent | `a2a` | the callee's name | omit |
   | model API calls (the operator's key) | `model` | the provider name, e.g. `anthropic` | omit |

   A revocation beats declarations and grants, and applies to the agent's **next request**. No
   restart, no redeploy.

2. **Confirm it applies.** The agent's next attempt appears under **최근 거부** with
   `decided_by: operator`, or in `GET /v1/access/agents/{name}` → `denials`. Enforcement points
   log the refusal (`decision: deny`), and `aaestro_access_grants_total{op="revoke"}` counts the
   revocation.

3. **If it must stop everything the agent does,** tear its deployment down
   (`DELETE /v1/deployments/{id}` or **해체**). The agents drain and stop, then the deployment's
   identities are revoked — so even a container that failed to stop is refused by every
   enforcement point. Draining waits for in-flight tasks, so revoke the specific permission first
   (step 1) when seconds matter.

4. **Undo when resolved.** **되돌리기** in the tab, or `DELETE /v1/access/rules/{rule_id}`. The
   record stays with `lifted_at` set.

### What a revocation does not reach

- Data the agent already has: memory it read, responses it received, files it wrote inside its
  container.
- Effects that stay inside the container, including a stdio MCP server's local actions.
- Secrets injected as environment variables. Revoke them by rotating the secret and redeploying.
  The model key and remote MCP credentials are not among them — the egress proxy holds those.
- A widened permission's source. If a permission agent granted it, revoke it here and check
  [AccessGrantRefusalsSpike](incident-response.md#accessgrantrefusalsspike) for the requests that
  led there.

## Asking Before a Call

A remote MCP tool or an outside host the agent may use, but that a person should approve call by
call (#1071). Mark it **ask** — same body and credential as a revocation:

```bash
curl -X POST -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" -H 'content-type: application/json' \
  -d '{"agent": "researcher", "kind": "mcp_tool", "target": "mail/send", "reason": "review outgoing mail"}' \
  http://127.0.0.1:8700/v1/access/asks
```

- Only `mcp_tool` and `egress` can be asked; any other kind is `400` (`VAL_002`).
- The next decision for that target is `ask`. A revocation still wins, and a target the agent is
  not allowed stays `deny` — an ask only narrows.
- **The egress proxy holds the call until an operator decides** (#1073). It records a held call
  (`POST /v1/access/pending`) and waits up to `access.ask_timeout_s` (default 300 s). Approved: the call is
  sent unchanged. Rejected, expired, or no decision obtainable (registry unreachable while holding): nothing is sent;
  the agent gets `403` `ACC_001` (a held-call record that cannot be made is `503` `ACC_002`) — a single MCP
  JSON-RPC request with an id gets HTTP `200` with JSON-RPC error `-32001` (`ACC_001` / `ACC_002` in the message)
  instead — and your reason, if any, as untrusted tool-failure text (only through that JSON-RPC error; batches and
  notifications get an HTTP error body the model does not see). Proxy log lines `access ask held` / `access ask settled` carry
  `pending_id`, `status`, `decided`, `duration_ms` (never arguments or reason); outcomes are counted by
  `aaestro_access_asks_total`, and `aaestro_access_decisions_total{decision="ask"}` counts the decisions. In
  record mode the call is recorded and passed, not held.
- Limits: raising `access.ask_timeout_s` does not reach agents already running or re-attached after a control
  plane restart (they keep the env they started with, so the remote MCP tool limit stays `max(60 s, old value + 30 s)`
  and an approved call can end in `TO_002`): redeploy the affected agents. Lowering it is harmless. An agentd image
  that does not read `AAESTRO_ACCESS_ASK_TIMEOUT_S` must be rebuilt and redeployed. The task deadline (`config.timeout_s`, default 300 s) is not raised — a task with a shorter deadline ends
  with `TO_001` while its call waits. Skill code making external HTTPS calls may be cut by its own timeouts
  (httpx connect default 5 s) while held. An `ask` on an MCP server's host holds every request to it, `initialize`
  and `tools/list` included — unsupported: startup limits (deployment ready wait 60 s, health startup grace 45 s,
  image healthcheck start-period, MCP startup 15 s) are shorter than the hold (300 s default), so startup can end in
  `MCP_001`, a rollback, or a restart loop. Put `ask` on the server's tools (`mcp_tool`), not its host. Held calls left by a rejected batch stay in the list until their deadline.
- **Remember an approval for one task** (#1074): approve with `"remember": "task"`
  (`POST /v1/access/pending/{pending_id}/decisions`) and the next held call of the same agent, kind,
  target and task is approved without asking for `access.ask_remember_s` (default 600 s) after your
  decision. A task is (caller, task id): the same id sent by another A2A caller — or by the Control API
  instead of a peer — is another task and is asked again; the held call shows the caller as
  `claimed_caller`. agentd sends both with each remote MCP call (`X-Aaestro-Task`, base64url of a JSON
  pair) — only on the path the
  proxy terminates (a deployment without the proxy sends none); the proxy never forwards it to the MCP server. A call without a task id, from another task, through a CONNECT tunnel,
  after the window, or after an approval without `remember` is asked again. Each remembered call still
  leaves its own approved record (`decided_by: "system:remembered"`). Limit: the caller and task id are the
  container's **claim** — a convenience, not enforcement. A container that forges it gains only another
  call of the same agent to the same target, and only within the window. Asking the target again discards
  the remembered approvals of calls held before the new ask.
- **Approve for good** (#1075): approve with `"remember": "always"` and the ask on that agent and target is
  lifted (only asks set no later than the hold — an ask set after it stays) — the next calls are not held. The rule stays with `lifted_at` set and the log
  `access ask lifted by approval` names who decided. It adds no permission: revocation and default deny still
  apply. To be asked again, ask the target again. A remote MCP call held as `mcp_tool` and upstream `egress`
  needs a decision for each. If the lift fails midway the approval is already recorded: read the agent's rules (`GET /v1/access/agents/{name}`) and lift every remaining matching ask set no later than the hold with `DELETE /v1/access/rules/{rule_id}`; leave a newer ask.
- Lift it like a revocation: `DELETE /v1/access/rules/{rule_id}`. The next decision is `allow`.

## When the Registry Is Unreachable

Alert: [AccessRegistryUnreachable](incident-response.md#accessregistryunreachable).

While an enforcement point cannot reach the registry:

| Decision | Behaviour |
|---|---|
| not yet cached | **denied** (`ACC_002` — `503` at the proxy and the Memory Service; the task-entry auto-recall is skipped with a warning instead of failing the task) |
| cached allow from a declaration | keeps working |
| cached allow from a grant | keeps working until its `valid_until`, then denied while the outage lasts |
| cached deny from a temporary revocation | stays denied until its `valid_until`, then denied anyway while the outage lasts |
| a revocation made during the outage | **not applied** until the registry is reachable |

This is deliberate: agents keep doing what they were already allowed to do, and nothing new is
allowed. The cost is that revoking does not work during the outage.

1. Restore the control plane, or the network between it and the `component` named in the alert.
   Enforcement points reconnect on their own. If the registry's version moved while they were cut
   off — a revocation made during the outage — they drop their cached decisions, and the
   revocation applies from the next request.
2. If a revocation cannot wait, stop the affected agents without the control plane:
   list the containers with
   `docker ps --filter label=aaestro.agent=<agent> --format '{{.Names}}\t{{.Label "aaestro.deployment"}}'`
   (every replica of every deployment, including re-attached containers that keep the older
   `aaestro-<agent>-<replica>` name) and `docker stop` the names whose label is the affected
   deployment. A container with an empty label predates the deployment label and the name does
   not say whose it is (the runtime treats it as the deployment's only when no other live
   deployment holds that agent); if the revocation is urgent, stop it too. When the control plane is back, tear the deployment down so its record matches.
3. A registry that answers but **rejects** an enforcement point (a wrong enforcer token) is not an
   outage: that enforcement point drops its cache and denies everything. Fix the token; the
   alert is [AccessRegistryRejected](incident-response.md#accessregistryrejected).

## Closing the Host Gateway

With the egress proxy on, agents sit on an internal network with no route out — except to the host
itself, which is the network's gateway. Any host service listening on all interfaces is reachable
from agents without passing through the proxy. Close it once per agent network, on the host:

```bash
sudo deployments/docker/isolate-agent-network.sh apply aaestro-net     # runtime.network
sudo deployments/docker/isolate-agent-network.sh status aaestro-net
```

- It adds a chain to `INPUT` for that network's bridge: connections agents **open** to the host are
  dropped; replies to connections the host opened (the control plane calling an agent's Control API)
  pass. IPv6 gets the same rule when `ip6tables` is present.
- Apply it **after** the network exists (the control plane creates it on the first isolated
  deployment) and again after a reboot or a firewall reload — the rule is not persistent.
- Services agents must reach (the egress proxy, the Memory Service, whatever answers
  `orchestrator.access_agent_url`) belong **on the agent network**, not on the host. After this rule
  they cannot be reached through the gateway.
- `remove` takes it out. The script refuses to `apply` to a network that is not internal.

The control plane warns at startup (`control plane is reachable from isolated agents through the
network gateway`) when the proxy is on and it binds anything but loopback. Bind it to loopback, or
apply the rule.

## Model Provider Records from Before #399

Before #399 the model termination was decided as `egress` on the provider's logical host
(`api.anthropic.com`, `openai-compat.invalid`). It is now `model` on the provider name. Records already in
the access store are not rewritten:

- **Revocations** (`effect: deny`) of `egress` on one of those two hosts still cut the model
  termination — the registry counts them as a `model` revocation of that provider, so an upgrade does
  not silently lift them. They also still cut a CONNECT tunnel to `api.anthropic.com`. To move to the
  new form, revoke `model` / `anthropic` (or `openai-compat`) for the same agent, then lift the old
  record (**되돌리기** or `DELETE /v1/access/rules/{rule_id}`).
- **Grants** (`effect: allow`) of `egress` on those hosts no longer open the model termination — that
  was the defect. They expire on their own (every grant has a TTL); until then they only open a CONNECT
  tunnel to `api.anthropic.com`, as before. Nothing to do, but lift them if the tunnel is not wanted.
- An agent that reached the model only through `runtime.egress` or such a grant, without declaring the
  provider in `spec.model`, now gets `403 ACC_001` on its model calls. Declare the provider and redeploy.
- Remove `api.anthropic.com` / `openai-compat.invalid` from a ceiling's `egress` unless the CONNECT
  tunnel is what you mean — it no longer has anything to do with model access.

This holds for an `egress` revocation on `api.anthropic.com` or `openai-compat.invalid` **whenever it
was made**, before or after the upgrade: it also cuts that provider's `model` decision. There is no
revocation that cuts only the tunnel. To stop just the tunnel, take the host out of the agent's
`runtime.egress` (a declaration change) and lift any grant of it — and leave the model alone.

When a model call is refused and you look for the cause: **최근 거부** / `denials` show kind `model`,
target the provider name, `decided_by: operator`, but `rules` has no `model` record — the revocation
is the `egress` record on the provider's old host.

To find the records: `GET /v1/access/agents/{name}` → `rules`, kind `egress`, target one of the two hosts.

## Decision Provider Records from Before #740

Before #740 the decision provider termination was decided as `egress` on
`<provider>.decision.invalid`. It is now `decision` on the provider name (`jev`), declared only by the
manifest's `spec.decision.provider`. Records already in the access store are not rewritten:

- **Revocations** (`effect: deny`) of `egress` on `<provider>.decision.invalid` still cut that
  decision provider — the registry counts them as a `decision` revocation, so an upgrade does not
  silently lift them. This holds whenever the revocation was made. To move to the new form, revoke
  `decision` / `<provider>` for the same agent, then lift the old record.
- **Grants** (`effect: allow`) of `egress` on `<provider>.decision.invalid` no longer open the decision
  termination. They open nothing else either — the CONNECT listener refuses every `.invalid`
  destination. They expire on their own; lift them if you want the list clean.
- An agent that reached a decision provider only through `runtime.egress: [<provider>.decision.invalid]`
  or such a grant, without `spec.decision`, now gets `403 ACC_001`; its uses fall back to the original
  path (unavailable). Declare `spec.decision` and redeploy if it should decide.
- Remove `<provider>.decision.invalid` from `runtime.egress` and from a ceiling's `egress` — it means
  nothing there now.

When a decision call is refused and `rules` has no `decision` record, the revocation is the `egress`
record on `<provider>.decision.invalid`.

## Moving Egress from Record to Enforce

Turn enforcement on in two steps so an undeclared destination shows up as a log line, not an outage.
The proxy reads `AAESTRO_EGRESS_MODE` at start (`record` or `enforce`, default `enforce`; any other
value fails startup). Behavior of each mode: [Egress enforcement](../api.md#egress-enforcement) in the API reference.

1. **Run in `record`.** Set `AAESTRO_EGRESS_MODE=record` on the egress proxy and restart it. Keep it
   there for a full usage cycle of every deployed agent (a period that covers the slowest periodic
   job). A denied call still goes through.
2. **Collect the denials.** The proxy logs each one as a WARN, one message per path:
   - `egress denied but recorded only` (CONNECT destinations, field `mode_egress=record`)
   - `mcp call denied but recorded only` (remote MCP tools)
   - `provider call denied but recorded only` (model and decision providers)

   Group them by `agent`, `resource` and `target` (all three are log fields, with `decision=deny`,
   `decision_source`, `decided_by`). Each distinct triple with `decided_by=default` is one missing
   declaration; any other `decided_by` (`operator`, or a permission agent's name) is a revocation that
   `record` mode is letting through (see the warning below). Calls with an
   unknown identity (`... identity refused`) or an unreachable registry (`... undecidable`,
   `ACC_002`) are refused in both modes and are not part of this list.
3. **Declare what is legitimate.** For an `egress` target add the host to the agent manifest's
   `runtime.egress` and redeploy that agent (a new manifest version). Model and decision providers
   are declared by `spec.model` / `spec.decision.provider` only, not by `runtime.egress`. Do not
   declare destinations you cannot explain — find what called them first.
4. **Repeat until quiet.** Keep `record` until a full cycle produces no `recorded only` line for a
   destination you intend to allow.
5. **Switch to `enforce`.** Set `AAESTRO_EGRESS_MODE=enforce` (or remove the variable) and restart the
   proxy. Denials now log `egress denied` (`mcp call denied`, `provider call denied`) with
   `error_code=ACC_001` and the caller gets `403`.

### Rolling back

Within the first hours after the switch, watch the `ACC_001` denial lines and
`aaestro_access_decisions_total{decision="deny"}`. If legitimate traffic is being refused, set
`AAESTRO_EGRESS_MODE=record` again and restart the proxy — calls pass again and the denials keep being
logged — then repeat step 2 to find the missing declaration. Do not use `AccessGrantRefusalsSpike`
as the trigger: it counts refused *grants* (`aaestro_access_grants_total{op="refuse"}`), not
egress denials; see [incident-response.md](incident-response.md#accessgrantrefusalsspike).
**`record` mode lets revoked traffic through.** The proxy forwards every denial from a known agent in
`record` mode, whatever decided it — a destination, MCP tool or provider that an operator revoked
(Emergency Revocation above) is reachable again for as long as the proxy stays in `record`. The
revocation records stay in the registry and apply again as soon as the proxy is back in `enforce`.
Before switching to `record`, check `GET /v1/access/agents/{name}` → `rules` for active revocations; if
one must hold, stop the affected agent instead (`docker stop`, or tear its deployment down). Use
`record` as a short diagnostic window, not as the steady state.

## Widening a Permission

Operators do not grant. A worker agent asks the permission agent over A2A, and the registry limits
what it can grant to the expansion ceiling in the group's `spec.access.ceiling` (and `global`'s).
To allow more, change the ceiling in the group declaration — the permission agent cannot change it,
and neither can a request. See [The permission agent](../api.md#the-permission-agent).

A widening aimed at a **user agent** is not applied at once (#1183): it waits as a pending record
(`effect: "pending"`, visible in `rules` of `GET /v1/access/agents/{name}`). Approve it with
`POST /v1/access/rules/{rule_id}/approve` (the ceiling, the TTL and revocations are checked again), or refuse it
with `DELETE /v1/access/rules/{rule_id}` (`409` `ACC_004` if the pending record is already closed — check the
agent's `rules` for the allow record an approval left). A pending record that nobody decides stops being approvable at its
`expires_at` or after `access.ask_timeout_s`, whichever is first (`409` `ACC_004`).

To see what is waiting (#1207): the **Permissions** tab of the Web UI lists pending grants with their
deadline; the API is `GET /v1/access/pending-grants`; the CLI is `aaestro grant-pending`, then
`aaestro grant-approve <rule_id>` or `aaestro grant-reject <rule_id>` (the `DELETE`). Approving a grant whose
agent was deleted meanwhile is `404` `NF_001` with `details.missing: "agent"` — reject it instead.

## See Also

- [incident-response.md](incident-response.md) — alerts and first response
- [Access registry API](../api.md#access-registry)
