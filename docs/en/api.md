# Control Plane API

**[한국어](../ko/api.md)** | English

The Control Plane is the one process that owns everything outside an agent container: the
catalog of declarations, the authoring surface that writes them, the deployments that turn a
graph into running containers, and the runs that drive those containers. The
[Web UI](ui.md) is a client of this API and nothing more — every screen is one of the calls
below.

```bash
python -m aaestro.orchestrator
```

It reads `configs/{AAESTRO_ENV}.yaml`. Which surfaces open depends on that file:

| Surface | Opens when |
|---|---|
| Runs (read, drain) | always |
| Catalog, authoring | always — `registry.roots` resolves against `AAESTRO_REPO_ROOT` |
| Deployments, run submission, resume, steer, direct requests, agent task and steer routes | `orchestrator.deployment_store` is set — otherwise the direct request routes are absent (`404`) |
| Build materials | `orchestrator.material_store` is set — otherwise the routes answer `400` (`CFG_001`) |
| Image builds, and the deploy gate on custom agents | `orchestrator.material_store` **and** `orchestrator.build_store` are set — otherwise the image routes are absent (`404`) |
| Access registry | `orchestrator.access_store` is set — otherwise the routes are absent (`404`) |
| Web UI at `/ui` | always |

Without `orchestrator.deployment_store` the process refuses to start containers and answers
`POST /v1/runs/{id}/resume` and `POST /v1/runs/{id}/steer` with `501` — it reads the run store
but does not drive runs.

With `orchestrator.deployment_store` set, the process opens the configured checkpointer
(`orchestrator.checkpointer`, `redis` or `postgres`) at startup. If it cannot reach it, the process
refuses to start: it logs one critical line (`checkpointer unavailable`, `STOR_002`) and exits,
rather than starting and failing at the first run. `aaestro run` likewise opens the checkpointer
before it submits, so an unreachable checkpointer fails the command with `STOR_002` before any run
record is written.

**One Docker daemon, one set of stores.** Several control planes can drive the same Docker daemon
only if they share `orchestrator.deployment_store` (and the run, access, material and build
stores). Container, sidecar and network names are fixed-length hashes (`aaestro-` + 20 hex characters,
28 in all) of the deployment, agent and replica or server, recorded in the deployment store's name table,
so deployments never collide on them — whichever control plane made them. Read what a container is from
its labels (`aaestro.deployment`, `aaestro.agent`, `aaestro.replica`), e.g.
`docker ps --filter label=aaestro.agent=<name>`; the name itself says nothing. Volumes are named by the agent alone (`aaestro-<agent>.<volume>`), so every deployment of
an agent, from any control plane, mounts the same ones. Control planes with **different** stores on
one daemon are still not supported, and nothing detects that setup: neither sees the other's
deployments, so neither counts the other's containers toward a group quota. With shared stores, the image build
claim (`RT_011`) is a lease in the build store: only one control plane builds an agent version at a
time, and if the one building dies, the claim frees up when its 30-second lease runs out. The
builder renews the lease every 10 seconds. If it cannot renew before the 30-second lease from its
last successful renewal runs out, as measured by the other control plane's clock, the other control
plane can take the claim and bake the same tag a second time. That leaves a margin of about 20
seconds, and clock skew between hosts, a slow store and a blocked event loop all count against it.
The build that lost its claim cannot overwrite the new build's record.

**v0.1 is a single-host setup.** The five control plane stores (run, deployment, access, build and
material) are SQLite files that the control planes on that host share, and some state lives in
process memory: `RunService.results` (the latest finished mission results — a finished run is also answered from the run record and the checkpointer, #1079), the access registry's recent-denials
list, `TokenIssuer` and `A2APortAllocator`. Splitting control planes across several hosts is not
supported. The run lease and the atomic create keep processes that share one store safe from each
other; they do not make the stores network-shared. We will build this when there is a reason to
spread across hosts: a Postgres implementation behind the store protocols, and for state that needs
sharing (leases, decision caches) Memcached or Redis are also candidates.

## Authentication

**Authentication is on only when `orchestrator.control_token` is set.** With a token, every
`/v1/*` route requires it as a bearer token:

```bash
curl -H "Authorization: Bearer $AAESTRO_CONTROL_TOKEN" http://127.0.0.1:8700/v1/graphs
```

**Without a token the guard is off and every route is open.** That configuration is allowed
only on a loopback bind: the process refuses to start when it binds any other address without
a token (`CFG_001`), and it logs a warning when it starts without one. Set a token for
anything but a single-operator machine.

Two routes are unauthenticated by design even with a token set: `GET /v1/health` (Docker
healthchecks call it) and the static UI under `/ui` (the page holds no data of its own). Only `GET` is open on them —
any other method (`HEAD` included) gets the same `401` as a closed path.

A missing or wrong token is `401` — and that response is **not** the error envelope below.
It is FastAPI's own `{"detail": "invalid control plane token"}` with a `WWW-Authenticate`
header. **The check runs before the request body is read**, so without a valid credential the
answer is the same whatever the body holds — broken JSON, broken UTF-8, a wrong shape or no body
at all. The access routes check their own credential (enforcer token, agent identity) the same
way. The API documentation paths (`/docs`, `/redoc`, `/openapi.json`) are not served, and a
trailing slash is not redirected to the real route. This is about the token `401` only: the
`401` of the login and signup routes (`LOGIN_001`, `LOGIN_003`) **is** the envelope.

**A credential is checked before the request is routed, and it only opens its own audience's
paths.** The control plane token reaches every path; the enforcer token reaches the enforcer
routes (decisions, identities, change feed); a live agent identity reaches the routes agents
use (change feed, tickets, verify, grants). Outside `GET /v1/health`, `GET /` and `GET /ui`, any other
request — no credential, an unknown one, or a valid one outside its audience — gets the `401`
above whatever the path or method: a route that exists, one that does not, a wrong method and a
trailing slash all answer alike, so the route table cannot be enumerated. The refusal text is
the same for every audience. Each route then narrows further to its own caller.

The channel token ([channels.md](channels.md#the-channel-token)) reaches session creation
(`POST /v1/sessions`), the auth check (`GET /v1/auth` — `204` with no body, it only proves the token; the
operator token and an operator login session get the same) and — only for a session the channel created (`created_by`) — session lookup and
posting a message (`GET /v1/sessions/{id}`, `POST /v1/sessions/{id}/messages`), and — only for a run the channel
submitted (the run record's `submitted_by`, which the runs of a channel session carry) — run lookup, gate
lookup, gate decisions, steer and rating (`POST /v1/runs/{id}/feedback`, not reading feedback). For any other session or run (an operator's, an unknown one, a malformed
id, a `direct-` run with no record) those routes answer the same `401` as any other route the token does not
reach, so the existence is not revealed. Run submission, direct invoke, the deployment list and session
listing and closing are operator-only. Session lookup carries `carried_to`: the id of the session that took this
one over when it went quiet, or `null` — that session inherits `created_by`, so the channel token sees only an id
it can already read. Upgrade the control plane before the channel gateway (an older one has neither).

### Login sessions (web UI)

When `orchestrator.login_users_file` is set (#1101), the control plane also accepts an `operator`
**session cookie** wherever it accepts the control token, with the same rights (`user` sessions get
far less — see Signed-up accounts below). Without that setting the
routes below do not exist — they answer like any other unknown path — and nothing else changes.

| Route | Credential | Answer |
|---|---|---|
| `GET /v1/login` | none | `{"enabled": true, "signup": <bool>, "user": <name or null>, "role": "operator" \| "user" \| null}` — `signup` says whether `POST /v1/signup` exists; `user` and `role` belong to the cookie this request carried. `unavailable: true` (key absent otherwise) means the account store could not be read for a `user` session — not "no session"; `user` and `role` are `null`, the session stays, and protected routes still answer `401` |
| `POST /v1/login` | none (header `X-Aaestro-Request: 1`) | body `{"username", "password"}`; `204` with `Set-Cookie: aaestro_session=…; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=<ttl>` |
| `POST /v1/logout` | none (header `X-Aaestro-Request: 1`) | `204`; forgets the session and expires the cookie |
| `POST /v1/signup` | none (header `X-Aaestro-Request: 1`) | only when signup is on (below); body `{"code", "username", "password"}`; `204` with the same `Set-Cookie` as login, for a `user` session |

- A wrong password and an unknown name get the same `401` `LOGIN_001` (`invalid username or password`).
  Every attempt with a wrong password does the same work in the same order, whatever the name: with
  an account store, a hash, a store read and another hash; without one, a single hash.
- While the account store cannot be read, a failed login is that same `401` for every name (a
  signed-up account gets it even with the right password); accounts in the account file still log in
  with the right password. Operators learn of the failure from the WARN log `account store failed` and the metric
  `aaestro_login_store_failures_total`. A single damaged account row (session generation or
  password hash of the wrong type, or an unknown status) does the same for that name only.
- Failures are counted per submitted name, known or not, so the answers never tell an account
  from a non-account. After five failures for a name within 15 minutes, that name gets `429` `LOGIN_002` with
  `Retry-After: 900` until the 15 minutes are over. An attempt is counted as a failure before its
  hash starts, so concurrent attempts cannot get past the limit. At most 4096 names are tracked,
  known and unknown in one ledger; when it is full, names whose window has passed are cleared first,
  and no name already in the ledger is dropped otherwise — not even one with fewer than five
  failures — so flooding other names can neither unlock a locked name nor reset an account's partial
  failure count, account or not. At most four hashes run at once; an attempt
  beyond that gets `429` `LOGIN_002` at once instead of waiting — with `details.kind: busy` and
  `Retry-After: 1`, unlike the per-name lock (`details.kind: throttled`, `Retry-After: 900`).
  A ledger that stays full after clearing expired names also answers a new name — known or
  unknown — with this busy `429`, and does not record it. The busy answer does not depend on the
  name, so it tells nothing about accounts. Limit left: 4096 different names failing once each
  (4096 attempts) fill the ledger and keep new names busy for up to 15 minutes; names already in the
  ledger, locked accounts included, are not affected.
- The password is at most 1024 characters and the name at most 256 (`VAL_002` beyond);
  `aaestro login-hash` refuses the same over-long password.
- The account file is test-run at start: a hash whose scrypt parameters this host cannot run
  (OpenSSL refuses them) stops the start with `CFG_001` naming the line only.
- The body is capped like every other route (1 MiB). Over-long fields are `VAL_002`.
- A request that sends `Authorization` is judged by its token alone; the cookie is not consulted.
- A cookie-authenticated request that changes state (not `GET`, `HEAD`, `OPTIONS`) — with or
  without a body — must send the header `X-Aaestro-Request: 1`, and so must `POST /v1/login` and
  `POST /v1/logout`. Without it the answer is `400` `VAL_002` with details
  `{"field": "x-aaestro-request", "reason": "missing"}`. This is the cross-site request guard: CORS
  is not enabled, so another origin — including a sibling subdomain that `SameSite=Strict` does
  not stop — cannot send the header. The web UI sends it on every call.
- The account file holds one `name:scrypt$n$r$p$salt$hash` line per account (`aaestro login-hash
  <name>` prints one). It must be a regular file that group and others cannot write, owned by
  root or the control plane's user. A malformed line, a repeated name, an empty file or a wrong
  mode stops the start with `CFG_001`; the error names the line number only.
- Sessions and failure counts live in process memory: a restart logs everybody out, and two
  control plane processes do not share them. Logs (`login succeeded` · `login failed` ·
  `login throttled`) carry `username` only for names in the account file (and, for `login failed` · `login succeeded`, the account store), otherwise `unknown`;
  never a password, token or cookie. Agent, Memory Service and egress proxy APIs do not accept the cookie.

**Signed-up accounts (#1104).** A session carries a role. Accounts in the account file get
`operator` — the rights described above. With `orchestrator.account_store` set (an sqlite file,
same file-path rule as `run_store`), accounts created there with an invite code can log in too and
get `user`. A `user` session reaches no operator route (every route that needs a credential) other
than `GET /v1/login`, `POST /v1/logout`, the catalog and authoring routes listed under
"User declarations" below (#1108) and the deployment routes under "User deployments and limits" (#1109): every other route answers it exactly like a request with no
credential (`401`) — even on a control plane without a token — so the answer does not reveal the role. Open routes (`GET /v1/health`, the UI
paths, `POST /v1/signup` when it is on) stay open to everyone, as before. Login looks at the account file first, then the store.

- `orchestrator.signup_enabled: true` (default `false`) opens `POST /v1/signup`; without it the
  route does not exist, like login without the account file. Starting refuses (`CFG_001`)
  `signup_enabled` without `login_users_file` and `account_store`, and `account_store` without
  `login_users_file` or without `control_token` (a control plane without a token opens every operator route to callers with no credential).
- An invite code is used once and expires at the time set when it was issued (default 7 days, at
  most 30). It is not tied to a name. Only its sha256 is stored; the code is 256 random bits.
  Operators issue and revoke codes through the admin routes below (#1105).
- Answers: an unknown, used, expired or revoked code is one `401` `LOGIN_003`; a
  name already taken — in the store or in the account file — is `409` `LOGIN_004`, checked only after the code is valid, so a caller without a code cannot learn operator
  names; more than `orchestrator.signup_max_accounts` (default 100) accounts is `403`
  `LOGIN_005`. A refused signup does not spend the code; of two signups
  with the same code only one succeeds. When the account store fails during signup the answer is
  `500`, or `503` if the failure is temporary, with `STOR_003`, and it carries no file path.
- The name follows the account-file rule (`[a-z0-9_.-]{1,64}`) except that `.` and `..` are refused
  (they become a path segment of the account routes), the password is 12 to 1024
  characters, the code at most 128; anything else is `VAL_002`. Signup shares login's guards: the
  request header, the per-name failure count (a signup counts as a failure until it succeeds) and
  the cap of four concurrent hashes, with the same two `429` answers. The password is hashed before
  the code is checked, so the time taken does not tell a valid code from an invalid one.
- Logs are `signup succeeded` (`username`) and `signup refused` (`reason`, `username` is
  `unknown`); never the password, the code or the cookie.

**Invite and account admin (#1105).** These routes are operator routes (the control plane token or an
`operator` session). A `user` session and a request with no credential get the same `401`. They exist
only when `orchestrator.account_store` is set; without it they answer the codeless `404` like any
other absent route.

| Route | Body → answer |
|---|---|
| `POST /v1/invites` | `{ttl_s?}` → `201` `{id, code, expires_at}`. `ttl_s` is an integer, default 7 days, at most 30 days; anything else is `VAL_002`. |
| `GET /v1/invites` | → `{invites: [{id, created_at, expires_at, state, used_by, used_at}]}`. `state` is `unused`, `used`, `expired` or `revoked`; the code and its hash are never listed. |
| `POST /v1/invites/{id}/revoke` | → `200` `{id, state}`. |
| `GET /v1/accounts` | → `{accounts: [{name, status, created_at, damaged}]}`. A column that cannot be read is `null` and marks only its row `damaged: true`. |
| `POST /v1/accounts/{name}/deactivate` · `/activate` | → `200` `{name, status}`. |

- The code appears only in the `POST /v1/invites` answer; the server keeps its hash. The `id` (16 hex)
  is what the other routes use to point at an invite.
- Revoking marks the row instead of deleting it. An already used invite is `VAL_002`
  (`reason: already_used`); one already revoked or expired answers `200` (an expired one stays
  `expired`); an unknown id is `NF_001`; an id that is not 16 hex characters is `VAL_002`. A revoked
  code signs up exactly like an unknown one (`401`).
- Deactivating ends that user's sessions at once, on this control plane process and on any other
  one: a `user` session checks the account's status in the store on every request. Activating again
  does not revive old sessions — the user logs in anew. Login for a deactivated account is refused
  like an unknown account. If the store cannot be read, `user` sessions are refused (fail closed);
  `operator` sessions and the token are not affected.
- A deactivated account still counts toward `signup_max_accounts` and keeps its name. Both
  transitions answer `200` even when the status does not change; a name not in the store — an
  operator in the account file included — is `NF_001`. A row with a damaged session generation
  answers `500` `STOR_003` and nothing changes — fix that row in the account store file.
- A damaged account row (a name that is not text, a status other than `active` / `inactive`, or a
  creation time that is not a finite number) does not fail the list or other accounts' limits. A row
  with a damaged name shows only as a nameless damaged row. It, and a damaged creation time (which
  activating or deactivating does not repair), have to be fixed in the account store file. A damaged
  status is repaired by activating or deactivating; deactivating also ends older sessions, while
  activating alone does not raise the session generation.
- A damaged invite row (a time that is not a finite number, an `id` or `used_by` that is not text) makes
  the list — and a revoke or signup that reads the damaged column — answer `500` `STOR_003` without the
  stored value; nothing is written.
- Deactivating does not drain runs or tear down deployments; what the user submitted stays
  (cleanup is #1115).
- Logs: `invite issued` and `invite revoked` carry the invite `id`, `account status changed` carries
  `username` and `status`; never a code or its hash.
- CLI: `aaestro invite-create [--days N]` (default 7, 1 to 30), `invite-list`, `invite-revoke ID`,
  `account-list`, `account-deactivate NAME`, `account-activate NAME`; all take `--control-url` and
  `--control-token`. `invite-create` prints the code once — there is no way to see it again, so hand
  it over right away.
- Upgrading: an account store file made under #1104 lacks the invite `id` and revocation columns and
  the account session generation column, so the admin routes, signup and user login fail on it. There is no migration at this
  stage; start with a new file.

**Owner records (#1107).** With `orchestrator.account_store` set, `POST /v1/agents` and
`POST /v1/graphs` record who created the issued key in the `owners` table of the same account store
file, before the declaration is written. The first creator is the owner and a later record never
changes it. Requests made with the control plane token, an `operator` session or the channel token
are recorded as the operator (`@operator`, which no username can match). Deleting the declaration
keeps the row. Runs have no row of their own; they belong to the owner of their graph. A deployment
belongs to whoever deployed it (its `deployer`, #1109), not to the graph owner. Without an account
store nothing is recorded and creation works as before.

- **Before enabling signup**, know that every declaration, run and deployment without a row — all of
  those created before this change, and all of those created while no account store was set — is
  treated as the operator's.
- Reviving a deleted key: `PUT /v1/graphs/{name}` and `PUT /v1/agents/{name}` on a key whose
  declaration file is gone write it again only when the key has an owner row and the caller is that
  owner (the operator too needs its own row). A key without a row (an older declaration, one created
  without an account store, a key never issued), a key owned by someone else, or a control plane
  without an account store gets the same `NF_001` as before. The owner does not change. The batch
  `PUT /v1/declarations` stays update-only and never revives a deleted key.

**User declarations (#1108).** With `orchestrator.account_store` set, a `user` session reaches the catalog read
routes (`GET /v1/agents`, `/v1/graphs`, `/v1/groups`, `/v1/modules/…` and their single-item forms,
`GET /v1/agents/{name}/external-access`) and the authoring routes (`POST /v1/validate`,
`PUT /v1/declarations`, `POST` · `PUT` · `DELETE` on `/v1/agents` and `/v1/graphs`). Build materials routes stay operator-only. The operator and the token see everything as before.

- **Visibility.** The agent and graph lists show only the user's own keys; the group list only the groups the user is a member of
  (the `group_members` table of the account store — the route that fills it is #1159, so the list is empty until then);
  published modules are all visible. Another user's key, an operator's key and a group the user is not in answer a single-item read
  exactly like a missing key: `404` `NF_001`.
- **Edit.** `PUT` · `DELETE` · the batch `PUT /v1/declarations` need the key's owner (a user's own key; else `NF_001`).
  A graph a user saves may point only at the user's own agents and graphs — node `agent`, subgraph `graph` and the
  `state.compaction` `compactor` — an operator's key is `NF_001` too. Keys in the same draft or batch count as the user's own.
  Saving agents — one by one (`PUT /v1/agents/{name}`) or in the batch `PUT /v1/declarations`, judged with every agent of
  the batch applied — also checks the graphs that reference them but that the user cannot see (operator graphs): if the
  change would newly break one, the save is refused with the fixed message "agent change would break graphs that use it"
  (`VAL_002`; `details` carry only the user's changed agent keys as `agents`, no graph name or count; #1183).
- **Agent fields.** `metadata.group` must be a group the user is a member of (`NF_001`). `spec.runtime.image` must be unset,
  the agent base image or this agent's own build tag (`aaestro/agent-<name>:<version>`), else `VAL_002`
  (`details.field: runtime.image`, `reason: not_allowed`; the value is not echoed).
- **Secrets.** A user agent's `env_allowlist` is resolved in local and its own group only. A key that exists only in global is
  unresolved: deploy validation and start fail with `CFG_002`.
- **Global memory.** The registry denies a user agent every global memory space whatever its `writers` or grants say. With an account
  store (`orchestrator.account_store`) a token-mode Memory Service refuses to start (`CFG_001`) — an unsupported
  configuration.
- **Operator keys.** A key with no owner row (everything from before the account store) is the operator's.
- **Sums.** The sum checks (A2A ports, group and host quota) count every saved agent in a user's validation too, and a finding never names a hidden agent or group.

**External access approval (#1108).** An agent a user owns that declares outside reach needs an operator's approval
before it can be deployed. The targets are the `spec.runtime.egress` hosts, every MCP server with a `url`
(external) and every `sidecar` image. The approval is for the pair (agent key, fingerprint of the sorted target set; a
sha256 of the canonical JSON) and is kept in the account store's `external_approvals` table. Change a target and the
fingerprint changes, so the approval is gone until it is given again. An operator-owned agent needs none.

Each target is `{kind, target}` (plus `server` for `mcp` and `sidecar`), with `target` exactly as declared. When an
`egress` or `mcp` host is written differently from the name that is actually decided and connected to, the target also
carries `connects_to` with that name (`https://ｅvil.example/mcp` → `evil.example`, a port other than 443 included);
`connects_to: null` means the host has no such name, so nothing can connect to it (#1303). The field is absent when the
written host differs at most in ASCII case or the default port, and it is not part of the fingerprint. The name is the
one a deployment behind the egress proxy connects to: without the proxy the declared URL goes to the agent's HTTP client
as written, whose IDNA conversion may differ (`straße.de`). An MCP
`url` with whitespace or control, format or text-direction characters is refused when the manifest is validated.

| Route | Who | Meaning |
|---|---|---|
| `GET /v1/external-access` | operator | agents with outside reach, each `{agent, owner, state, targets, fingerprint}` — `state` is `pending` or `approved` |
| `POST /v1/agents/{name}/external-access/approve` | operator | body `{"fingerprint"}`; must equal the current fingerprint (`VAL_002`, `reason: fingerprint_mismatch`; an agent with nothing to approve is `reason: not_required`); answers the item with `state: approved` |
| `POST /v1/agents/{name}/external-access/revoke` | operator | `204`; forgets the approval |
| `GET /v1/agents/{name}/external-access` | owner or operator | the same item (`state` may also be `not_required`) |

`GET /v1/agents` carries `external_access` (`{state, targets, fingerprint}`) on each item. Deploy validation (check
`external_access`) refuses a deployment that includes a user agent without the current approval with `ACC_001`
(`details.kind: external_access_pending`); saving and draft validation are not blocked. Logs are `external access approved`
(`agent`, `decided_by`, `target_count`) and `external access revoked` — never the target values.

**User deployments and limits (#1109).** With `orchestrator.account_store` set, a `user` session also reaches
`POST /v1/deployments`, `GET /v1/deployments`, `GET /v1/deployments/{id}` and `DELETE /v1/deployments/{id}`. Runs,
direct requests, tasks, steer and `?deployment=` selectors stay operator-only.

- **Ownership.** Each deployment record carries `deployer` — the account that deployed it, or `@operator` for the control
  plane token, an `operator` session, the channel token and every record made before this change. A user may deploy only
  their own graph (anyone else's or a missing one is `NF_001`), lists only their own deployments, and gets `NF_001` — the
  same answer as for a missing id — when fetching or tearing down anyone else's. The operator sees and tears down all.
- **An operator deploying a user's graph.** That deployment is the operator's: it is not in the user's list and the user
  cannot tear it down. While it runs the graph and its agents are `in_use` — the user cannot edit them until it is torn down.
- **Limits.** Checked for user deployers only; the operator is never counted or checked. Defaults come from
  `orchestrator.user_limits` (unknown keys are refused at load, `CFG_001`):

  | Key | Default | Checked where | Refusal |
  |---|---|---|---|
  | `deployments` | 2 | before the deployment record is written, under the declaration lock — `starting` · `ready` · `lost` records of that deployer count, so two concurrent deploys cannot both pass | `RT_006` `{requested_deployments, quota_deployments}` |
  | `cpu` · `memory` | `"2.0"` · `"4Gi"` | at every container start, summed over that deployer's replicas and sidecars next to the group and host quotas (re-counted after a control plane restart) | `RT_006` `user cpu quota exceeded` / `user memory quota exceeded` with numbers only |
  | `agents` · `graphs` | 20 · 20 | creating a key (`POST /v1/agents` · `/v1/graphs`) or reviving a deleted one; edits of an existing key are not counted | `VAL_002` `{kind, count, limit}` |

  Declarations are counted by the user's owner rows whose file still exists, so a deleted key frees its place. The count is
  taken under the declaration lock right before the write, so two creates by the same user at the same instant cannot both
  pass at the limit. CPU totals are compared in nanocores (Docker's `NanoCpus`), so parts that add up exactly to a ceiling
  pass. A sidecar or replica left behind by a failed removal keeps counting against its deployer until it is removed.
- **Operator keys.** A user deployer without the grant cannot deploy an agent whose final model (after node and deployment
  overrides) is not `credential: subscription` — `ACC_001` `{field, reason: operator_key_not_allowed, agent}` — nor an agent
  with `spec.decision` — `reason: decision_operator_key_not_allowed`. The grant is per account and off by default.
- **Per-account limits** (operator only):

  | Route | Body → answer |
  |---|---|
  | `GET /v1/accounts/{name}/limits` | → `{name, overrides, operator_key, limits}` — `limits` is the effective set |
  | `PUT /v1/accounts/{name}/limits` | `{deployments?, agents?, graphs?, cpu?, memory?, operator_key?}` → same shape. The body replaces the previous overrides (an omitted or null key falls back to `orchestrator.user_limits`); `operator_key` defaults to `false`. Unknown keys, negative counts and a bad `cpu` / `memory` are `VAL_002` |

  A name not in the account store is `NF_001`. The log `account limits changed` carries `username`, the overridden key names
  and `operator_key`.
  A damaged limits row (not a JSON object of valid limits, or an `operator_key` other than 0 / 1) answers
  `500` `STOR_003` without the stored value; `PUT` replaces the row.
  If the control plane restarts while the row's `limits` are damaged, startup continues: only that user's `ready` deployments
  are not reattached and become `lost` with their identities revoked (`error`: `user limits of the deployer could not be
  decoded`). Other users' and operator deployments reattach. The ERROR `user limits could not be decoded; their deployments
  are not reattached` (`deployer`, `error_code`) is logged once per account, without the row's value, and that user's new
  deployments keep answering `STOR_003`. Fixing the row with `PUT` does not reattach the `lost` deployments — tear them down
  and deploy again. A store-wide failure (cannot open, locked, failed query) still stops startup and marks nothing `lost`.
  A changed limit takes effect from that account's next deployment or the next control plane restart (reattach): the container
  start check uses the limits read then, never the store itself.
- **Validation scope.** A user's deployment is validated like their saves and drafts (#1108): only their own agents and graphs
  and the published modules raise findings, so another account's broken declaration neither blocks it nor shows up in its
  answer. The sum checks still count everything without naming hidden declarations. An operator deployment validates everything as before.
- Without an account store, nothing here applies: every deployment is the operator's and nothing is counted.

With a valid credential, a path that matches no route stays FastAPI's plain `404`
`{"detail": "Not Found"}` with **no** code — unchanged, and on purpose: a codeless `404` means
"this surface is absent" (the UI and the CLI read it that way), while `NF_001` means "that run or
resource does not exist". A wrong method (`405`) and a body FastAPI cannot decode (`400`, e.g.
broken UTF-8) are `VAL_002` in the envelope below.

## Errors

Failures raised by the control plane share one envelope, and the `code` is the stable part —
match on it rather than on the message. Three responses do **not** use it: the token `401` (above), the
codeless `404` for a path that matches no route (above, credentialed callers only), and the `501`
`{"status": "unsupported"}` of [`POST /v1/agents/{name}/steer`](#post-v1agentsnamesteer) for an
executor that does not steer. The `501` from the run routes (a control plane that drives no runs, or an agent executor that cannot be steered)
uses it as `GRAPH_001` with `details.run_id`.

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

Status codes follow one rule — **who can fix it**:

| Status | Meaning | Typical codes |
|---|---|---|
| `400` | the request is malformed or the declaration is invalid | `VAL_001`, `VAL_002`, `MOD_002`, `CFG_002` |
| `401` | missing or wrong token; wrong password or invite code | — for the token; `LOGIN_001`, `LOGIN_003` |
| `403` | refused by policy | `ACC_001`, `ACC_003`, `LOGIN_005` |
| `404` | no such resource | `NF_001` |
| `409` | the request conflicts with current state, and you can resolve it | `GRAPH_006`, `RT_010`, `RT_011`, `RT_012`, `LOGIN_004` |
| `429` | too many attempts — retry after `Retry-After` | `LOGIN_002` |
| `500` | the server has to fix it | `RT_001`, `GRAPH_002`, `STOR_003`, `INTERNAL_001` (an uncaught exception — `details.cause` is the exception type only) |
| `503` | not now, but worth retrying | anything with `retryable: true` |

Every HTTP listener (control plane, Memory Service, agentd Control API and A2A port, egress
provider port) ends an unhandled exception at one boundary (`http_errors.ErrorBoundary`). Before
the response has started, it answers the typed `500` `INTERNAL_001` and logs one ERROR line (the
route template and the exception type, never the exception text) — the server log gets no
traceback. After the response has started (a stream cut part-way, for example an upstream that
drops a model stream), no `500` can be sent: the boundary logs the WARN `response aborted after it
started` and re-raises it, so the server closes the connection — and the server (uvicorn) then logs
its own ERROR `Exception in ASGI application` with a traceback that carries the exception message.
That traceback is kept on purpose, for diagnosis; what keeps received values out of it is the
existing rule that exception messages never carry them. An egress 2xx stream cut by its upstream
therefore leaves, for one request, two WARN lines (`upstream stream interrupted`, naming the
upstream it was reading from, and `response aborted after it started`) plus that ERROR. A caller
that hangs up first is not logged.

A JSON request body that repeats an object key (at any depth) is `400` `VAL_002`, with the
`key` in `details` — never the value. A body over 1 MiB (the
materials upload has its own cap that holds worst-case JSON escaping — see the materials route below) is `413`
`VAL_002`; it is refused before parsing.

**Request body caps.** The control plane, the agent's Control API, the Memory Service, the egress
proxy and an agent's A2A server handle a body over their cap the same way. The rest is read and
discarded, then the request is refused — `413` with `VAL_002` and `connection: close` (the A2A server
answers differently, see [A2A enforcement](#a2a-enforcement)). Closing with unread data
would reset the connection, and the client would see a dropped connection instead of the refusal.
Discarding is bounded: at most the cap plus the smaller of the cap and 16 MiB is received in total,
for up to 5 seconds from when discarding starts. Past either bound the server stops reading and
closes, so the client may see a dropped connection instead of the `413`; a declared `Content-Length`
above the byte bound is refused without reading a byte. The framework's own clients (to the Control
API, the Memory Service, a peer agent and the response delivery route) measure the body first and do
not send one over the receiver's cap: `VAL_002`, not retried, with `details` `kind: too_large`,
`size_bytes` and `limit` (no values).

`details` carries the specifics you need to act: which field failed, which version was
expected, which agent is already deployed.

## Health and UI

### `GET /v1/health`

Unauthenticated liveness. `{"status": "ok"}`.

### `GET /` → `GET /ui/`

`/` redirects to the operator UI. See [the UI guide](ui.md).

## Catalog

Read-only views of the declarations on disk. Every listing returns two arrays: `items` for
what parsed, and `problems` for what did not. **A broken file never hides the rest** — one
unparseable manifest would otherwise turn the whole catalog into a `500` with no clue which
file to fix.

Each problem is `{path, code, message, errors, reason}`: `path` is the file (or module version
directory), `errors` lists the offending keys as `{field, problem}` for a schema violation, and
`reason` says where a file could not be read — a repeated key (`duplicate key 'k' at line N`),
a parse failure (`ScannerError at line N, column M`), a file that is not text
(`not valid UTF-8`), or a file over the 1 MiB limit for one declaration or settings YAML
(`file is larger than 1048576 bytes` — at most the limit plus one byte is read, and it is rejected before parsing). Neither carries the rejected value or a piece of the input; key names are
reported (cut to 64 characters, non-printable characters replaced). A name mismatch carries the
expected name (`located`), not the declared one.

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

Agent and graph summaries carry `display_name` (the optional `metadata.display_name`, `null` when
not declared; a single `GET` returns `metadata` as declared). Graph summaries carry `mode`, `goal`, and `nodes` instead of `model`; group summaries carry
`quotas`. A `problem` names the `path`, a `code`, and the message. Declarations (agents,
graphs, groups) report `VAL_002` for both kinds of failure — a schema violation and a name
that does not match its location. Module listings report what the registry raised instead
(`MOD_001`, `MOD_003`).

### `GET /v1/agents/{name}`, `GET /v1/graphs/{name}`, `GET /v1/groups/{name}`

The whole declaration as parsed — the same document the runtime will act on, not the file
text. `404` (`NF_001`) when the name is unknown.

Keys are the declaration's own input keys (`apiVersion`, memory `as`, edge `from` / `to`, state
`schema` / `fields`), not the Python field names. A response can therefore be sent back as-is: `PUT`
it to `/v1/agents/{name}` or `/v1/graphs/{name}` and the result reads back unchanged (groups have no
`PUT`; the response is a valid group declaration).

### `GET /v1/modules/{module_type}`

`module_type` is `skillsets`, `promptsets`, `memorysets`, `skillpacks`, or `decisionsets`. Lists every
published version:

```json
{"items": [{"name": "planner", "versions": ["0.1.0", "0.2.0", "0.3.0"]}], "problems": [], "warnings": []}
```

`problems` are versions that are not published (each with `path`, `code`, `message`).
`warnings` are advisory strings about versions that **are** published — today only skillpacks
produce them (a `SKILL.md` over 500 lines, a frontmatter key outside the standard, a stray file
under `skills/`). A skillpack is validated in full here, so a pack
whose declaration is fine but whose skill breaks the standard appears under `problems`
([modules.md](modules.md#skillpacks)).

### `GET /v1/modules/{module_type}/{name}/{version}`

One module document. Versions are exact — there is no `latest`.

Every module type goes through the same validation as the listing, so a module listed under
`problems` answers here with the same error instead of `200` (a schema violation is `MOD_003`,
`400`; an unresolvable ref is `NF_001`, `404`). A skillpack's declaration has no
skill list — the directories are the list — so the response adds one from the validated pack:

```json
{"apiVersion": "aaestro/v1", "kind": "Skillpack",
 "metadata": {"name": "docs", "version": "1.0.0"},
 "skills": [{"name": "changelog-entry", "files": 3}, {"name": "doc-review", "files": 3}]}
```

`skills` carries names and file counts only. Frontmatter values such as `description` are
content that came with the skill, and are not returned here.

## Authoring

Writes declarations to disk after validating them. Location is identity: a graph keyed
`docs-demo` lives at `graphs/docs-demo.yaml`, so the path segment and the declared name must
agree (`VAL_002` otherwise).

**Declaration keys (#1133).** The key of an agent or graph declaration is a ULID the server
issues (26 lowercase Crockford base32 characters); it sits where `metadata.name` is, and every
resource points at a declaration by that key alone (graph `agents/<key>@<version>`, channel
bindings, API paths, CLI arguments). `metadata.display_name` is the display label and may repeat.
New declarations are created with `POST /v1/agents` and `POST /v1/graphs`; `PUT` only updates.
A declaration whose key is not a ULID is left out of the listings (a `Problem`, `VAL_002`) and a single
read, write or delete of it is `VAL_002` (#1137; moving old sites: [declaration keys runbook](runbooks/declaration-keys.md)).
The examples below use short names for readability.

Because a name becomes a file path, every route that takes an agent, graph or group name
checks it first: lowercase letters, digits and single hyphens only. Anything else, such as
`..`, a slash or an uppercase letter, is `400` (`VAL_002`) and nothing on disk is read, written
or deleted. The same holds for reads, material routes and image routes.

### `POST /v1/validate`

Validates drafts **without writing anything**. This is what the editor calls on every change.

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

A node with two edges and no `condition` on either is a finding too (`mode_rules`,
`GRAPH_001`, with `node_id` and `targets`). With no conditional edge beside them, both targets
would run in parallel, and the run would fail because shared state (including the iteration
counter `_iterations`) has no rule for merging two branches. Beside conditional edges, only
the first would ever be taken as the fallback. Parallel branches are not supported yet.
A run whose graph got two branches past this check anyway (one validated before the check
existed, or a graph file edited on disk after the run started without a version bump — resume
refuses a changed graph version but does not validate the graph again) fails with `GRAPH_003` when
both write the same state key, and so do its resume and its checkpoint listing.

Findings are `200`, not an error status — an invalid draft is a normal answer to "is this
valid yet?". A body that is not a draft at all is `400` (`VAL_002`).

### `POST /v1/agents`, `POST /v1/graphs`

Creates a declaration. The body is the same declaration `PUT` takes, **without** `metadata.name`
(present → `400`, `VAL_002`, the value is not echoed). The server issues the key, validates and
saves through the same path as `PUT`, and answers `201` with `{"name": <key>, "path": ...}`. The
file is created only if absent: if the issued key's file already exists nothing is overwritten
and the answer is `STOR_003` (retryable — calling again issues a new key). Operator token only,
with the same body limit and authentication as the other authoring routes. Create agents before
the graphs that reference them.

### `PUT /v1/graphs/{key}`, `PUT /v1/agents/{key}`

Validates and saves **an existing** declaration. Returns `{"name": ..., "path": ...}`. A key
that is not in the catalog is `404` (`NF_001`) and nothing is written. Order of checks: body
parse (`400`) → path / body name mismatch → existence (`404`) → the rest (version bump, in use,
validation).

Two rules the editor depends on:

- **Changing content requires a version bump.** Saving different content under the same
  version is `400` (`MOD_002`, with `existing` and `proposed` in `details`). Saving identical
  content is idempotent.
- **A declaration in use cannot be replaced.** If a running run or a live deployment
  references it, the save is refused (`VAL_002`, "agent is currently deployed — tear the
  deployment down first"). Tear the deployment down first.
- **A serialized declaration over 1 MiB is refused** (`400`, `VAL_002`, `details` carry only
  `size_bytes` and `max_bytes`) before anything is written — the same limit the reader applies,
  so a saved declaration can always be read back.

Writes are atomic: the file is written beside its target and renamed, so a crash mid-write
cannot leave a truncated declaration.

Saves and deletes (`PUT`/`DELETE` on graphs and agents, `PUT /v1/declarations`) are
serialized across processes by an exclusive file lock, `.authoring.lock` in the graphs root
(#824). When two control planes (or a control plane and a script) sharing the same declaration
tree save different content under the same version at the same time, only one is written and the
other gets the version conflict (`MOD_002`). The wait blocks the control plane's request handling
while the other process's save runs.
Deploys take the same lock (without waiting on it — they poll) from reading the declarations
until the deployment is recorded (#849). A save and a deploy racing each other therefore end one
of two ways: the save lands first and the deploy validates the saved declaration, or the deploy
records first and the save is refused as in use. A deploy never mounts a declaration it did not
validate. Saving or clearing build materials (`PUT`/`DELETE /v1/agents/{name}/materials`) takes
the same lock, so a custom agent never starts from materials other than the ones its deploy
checked. A deploy therefore has to be able to open (and create) `.authoring.lock` in the graphs
root — on a read-only declaration tree it fails with `STOR_003` ("declaration store lock failed").
If another holder keeps the lock for more than 5 seconds the deploy keeps waiting and logs one
`deploy waiting for the declaration store lock` warning.

### `PUT /v1/declarations`

Updates several **existing** declarations **as one unit** — validated together, and rolled back
together if any of them fails. Every key in the bundle must already exist (`NF_001` otherwise).
Use it when a change spans files, such as editing a node and the agent it points at. To add new
declarations, call the create routes first (agents, then graphs), then bundle later changes:

```json
{"graphs": {"<graph key>": { ... }}, "agents": {"<agent key>": { ... }}}
```

```json
{"written": ["/repo/graphs/<graph key>.yaml", "/repo/agents/<agent key>/manifest.yaml"]}
```

### `DELETE /v1/graphs/{name}`, `DELETE /v1/agents/{name}`

`204` on success — except when an agent's directory still holds files someone put there, which
answers `200` with their names (below). Refused while something references the declaration
(`400`, `VAL_002`), and the `details` differ by reason: an agent still used by saved graphs lists
them in `referenced_by`, while anything currently deployed reports `kind` and `name` instead.
When a user deletes an agent that only graphs the user cannot see still reference, the refusal carries no
`referenced_by`; with visible references, only the visible ones are listed (#1183).

**An agent's directory goes with its manifest, unless someone else put something there.** The
only file the framework writes under `agents/<name>/` is the manifest, so once that is gone the
directory is removed too and `204` means what it says. If the directory still holds files —
something you put there by hand — they are kept, and the answer is `200` naming them instead:

```json
{"retained": ["Dockerfile", "src/agent.py"]}
```

Nothing under `agents/` is ever deleted except the manifest and now-empty directories. Delete
retained files yourself; leaving them means that declaring the same name again brings them back.

**Build materials are not touched.** They live in the material store, bound to their version: if
you declare the same name and version again, you get those materials back, and different
materials under that version are still refused (`MOD_002`). Bump the version to start over, or
clear them with `DELETE /v1/agents/{name}/materials` before deleting the agent.

## Build materials and images

A custom agent is an agent with **build materials**: a `Dockerfile` (optional) and a `src/`
tree. They live in the control plane's material store, keyed by the agent's name and its
declared version, not in the repository. Declarative agents have none and never build: they
run on the base image with their declarations mounted.

Building is an explicit step. Saving materials does not build, and deploying does not build
either — a deploy **refuses** a custom agent whose image for that version is not `built`
(`409`, `RT_012`; see [`POST /v1/deployments`](#post-v1deployments)) — or whose `built` record
names a different tag than the one a deploy would run.

A custom executor that builds its own prompt from the task input must fence that input like a
promptset render does: use `aaestro.modules.boundary.fence_input` (the notice plus untrusted-input
markers); the task input is untrusted data.

### `GET /v1/agents/{name}/materials`

The materials for the agent's **current** version. An agent without any is not an error:

```json
{"agent": "docs-custom", "version": "0.1.0", "files": {}, "updated_at": ""}
```

`404` (`NF_001`) if the agent is not declared.

### `PUT /v1/agents/{name}/materials`

Stores the materials for the agent's current version. The body maps context-relative paths
to text content:

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"files": {"src/marker.py": "MARK = 1\n"}}' \
  http://127.0.0.1:8700/v1/agents/docs-custom/materials
```

The response has the same shape as `GET`, with `updated_at` stamped. The rules:

- **Paths** are `Dockerfile` or under `src/`, relative, posix-style, and already normalised
  (`src/./a.py` and `src//a.py` are refused, as is anything with `..`). At most 200 files,
  each at most 256 KiB of text, and each path at most 4096 characters. A request body over 1 MiB is refused with `413` (`VAL_002`) before parsing, except this upload, whose cap is file-count × (6 × file-size + 12 × path-length) plus 1 MiB of structure, which holds the worst-case JSON escaping (6 bytes per content byte, 12 per path character). Violations are `400` (`VAL_002`) with the offending `path`
  in `details`.
- **An empty set is refused** (`400`, `VAL_002`) and nothing is stored — use `DELETE` to clear.
- **A version's materials are immutable.** Different content under the same version is `400`
  (`MOD_002`); identical content is idempotent. Bump the agent's version, save the agent,
  then save the new materials.
- **Materials of a deployed agent cannot change** (`400`, `VAL_002`).

The `Dockerfile` is checked when you build, not when you save.

### `DELETE /v1/agents/{name}/materials`

`204`. Clears the materials of the current version, so the agent runs as a declarative agent
again. The version stays taken: saving different materials under it afterwards is still
`MOD_002`. Refused while the agent is deployed.

### `POST /v1/agents/{name}/image`

Submits a build and returns at once with `202`:

```json
{"agent": "docs-custom", "version": "0.1.0", "status": "building",
 "image": "aaestro/agent-docs-custom:0.1.0", "error": null, "log": "",
 "updated_at": "2026-09-14T11:02:03.123456+00:00"}
```

The builder assembles a temporary build context from the catalog and the store, bakes it as
`aaestro/agent-<name>:<version>`, and deletes the directory:

```
Dockerfile        # yours, or the skeleton when you saved none
manifest.yaml     # the agent's declaration
modules/          # only the declared module versions: modules/<type>/<name>/<version>/
src/              # your materials
```

Only the module refs the agent declares (`spec.promptset`, `spec.skillsets`, `spec.skillpacks`,
`spec.memory.spaces`, `spec.decision.sets`) are copied, one version directory each; other modules,
other versions of the same module and undeclared kinds are not in the image (#435). Copying goes
through the same containment check as the registry: a link in a declared version directory that is
absolute, leaves that version directory (even into a sibling version), dangles, loops, or names a
special file fails the build with `MOD_003` before the modules are copied and before Docker is
called (#994).

The skeleton copies those three into `/app` and puts `/app/src` on `PYTHONPATH`, so a manifest
`spec.entrypoint: agent:MyAgent` resolves to `src/agent.py`. A `Dockerfile` of your own must:

- end on `FROM aaestro/agent-base:<tag>` — the base carries `agentd`. The image that gets baked is the
  **last stage**; it must reach the base directly or through earlier stage names (`AS name`). Builder
  stages from other images are fine;
- not end as `root` (going up to install and back down is fine);
- `COPY`/`ADD` only from plain relative paths inside the context — no absolute paths, no `..`, no remote
  URLs.

The check reads instructions the way Docker does, not lines: a `\` continuation joins the next line
with **no separator** (`USER ro\` + `ot` is `USER root`), comments are skipped, keywords are
case-insensitive, instructions and arguments are split on `[ \t\v\f\r]+` (a tab works), a leading
UTF-8 BOM is dropped, and the JSON form (`ADD ["src", "dst"]`) is read as such. Notations whose reading
could differ are refused rather than guessed (`VAL_002`, `details.line` only, never the value):

- parser directives `# escape=` and `# syntax=` (also the `//syntax=` and JSON `{"syntax": …}` shapes) anywhere in the file (they change how the file is read;
  `# check=` only tunes linting and is allowed);
- whitespace outside ASCII (NBSP, NEL, U+2028, …) anywhere — Docker counts it as whitespace, this check
  does not;
- heredocs (`<<` in any instruction);
- a `COPY`/`ADD` source that is not made of `[A-Za-z0-9._/*?-]` (so no quotes, `\`, `$`, `:` or `@` —
  URLs, `git@…`, `ssh://…`), or that normalizes to an absolute path or to `..`/`../…`;
- a `USER` value that is not a plain `user[:group]` of `[A-Za-z0-9_.-]` starting with a letter, digit or `_`, or whose user part is `root`/`0`
  (`root:0`, `0:1000`; `agent:0` is not root);
- a final-image `FROM` that is not `aaestro/agent-base:<tag>` (the tag may be `${NAME}`; a `@sha256:<64 hex>` digest pin is accepted, with or without a tag).

In short: **notations whose reading could differ are refused, even when this over-refuses** (a `<<` inside
a `RUN` string, a source path with a space, a `[ab]` glob).

Only the last stage counts: it must reach the base directly or through earlier stage names (`AS name`),
and its last `USER` (a stage inheriting from a named stage inherits its `USER`) is the one judged.
Builder stages from other images are fine. `COPY --from=` must name an earlier stage (its `AS` name or
index); its sources are files of that stage and are not path-checked. Any other value — an image
reference, a later stage, a variable — is refused, since it would pull an outside image at build time.

**What the check does not govern.** It reads the `Dockerfile` text; it does not control what the build
does. The build has no network restriction, so `RUN curl …` can fetch remote content; a builder stage
(`FROM other/image AS b` + `COPY --from=b / /`) and `RUN --mount=…,from=<image>` (BuildKit) pull an outside image
at build time and can replace the contents wholesale; and a `RUN` that adds a uid 0 account to `/etc/passwd`
before `USER name` cannot be caught statically. Baking is a step where a trusted operator
uploads the materials (`PUT /v1/agents/{name}/materials` sits behind the control token), and what runs
afterwards is bounded elsewhere: the runtime starts the container as `1000:1000` and re-attachment checks
it, and outbound calls at run time are decided by the egress proxy.

What is refused before anything is built:

- `404` (`NF_001`) — the agent is not declared.
- `400` (`VAL_002`) — the agent has no materials, or the `Dockerfile` breaks one of the rules
  above.
- `409` (`RT_011`) — a build of this version is already running, here or in another control plane
  that shares the build store. Two builds would write the same tag, and the one that finished last
  would win. A canceled build keeps the claim until Docker's build returns.

A build that starts and then fails is **not** an HTTP error. It ends as `failed` in the
record below. `error` only says which image failed; the cause is in `log`, the tail of
Docker's output:

```
Step 2/2 : RUN exit 3
 ---> Running in 80c5a8ac55e7
The command '/bin/sh -c exit 3' returned a non-zero code: 3
```

### `GET /v1/agents/{name}/image`

The build record for the agent's current version, plus whether it needs one:

```json
{"agent": "docs-custom", "version": "0.1.2", "status": "failed",
 "image": "aaestro/agent-docs-custom:0.1.2", "expected_image": "aaestro/agent-docs-custom:0.1.2",
 "needs_build": true, "error": "image build failed: aaestro/agent-docs-custom:0.1.2",
 "log": "Step 1/2 : FROM aaestro/agent-base:0.1.0\n ... returned a non-zero code: 3",
 "updated_at": "..."}
```

| `status` | Meaning |
|---|---|
| `null` | never built |
| `building` | a build is running — poll again |
| `built` | the image exists; a deploy may use it |
| `failed` | the last build failed — read `error` and `log` |

`image` is the tag the record was built under; `expected_image` is the tag a deploy would run. A
`built` record whose two differ is refused by a deploy. `needs_build` is `false` for an agent
without materials. `log` keeps the last 8000 characters.
Records survive a control plane restart.

## Deployments

A deployment turns one graph into a set of running containers. The base image carries no
declarations, so the runtime mounts the manifest and the declared modules read-only and injects
the A2A wiring the graph declares.

Each module ref the manifest declares is mounted as its own version directory at
`/app/modules/<type>/<name>/<version>` (#435); modules the agent does not declare are not in the
container. The mount is checked with the registry's link rules first (`MOD_003`).

- **Reload and module edits.** `POST /v1/reload` picks up files edited in place in a version
  directory and files atomically replaced inside it. Replacing the whole version directory (for
  example renaming a new directory over it) is **not** seen: the bind keeps the old directory, so the
  running container silently keeps reading the old content. Redeploy after that. Using another ref is a
  manifest change and needs a redeploy anyway.
- **Upgrading from whole module-root mounts.** Earlier versions mounted each module root
  (`/app/modules/<type>`). A `ready` deployment started before the upgrade becomes `lost` on the
  first reattach after it ("container hardening mismatch" with `Mounts`), its identities are revoked
  and its containers are left running. Tear it down with `DELETE /v1/deployments/{id}` and deploy
  again.

### `POST /v1/deployments`

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"graph": "research-pipeline"}' http://127.0.0.1:8700/v1/deployments
```

Optionally pass `model_overrides` (node id → partial `spec.model`) to swap models without editing
any declaration; see [Agents — model resilience](modules.md#agents--model-resilience). agentd runs
the task with that model:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"graph": "research-pipeline", "model_overrides": {"researcher": {"name": "claude-haiku-4-5", "fallbacks": []}}}' \
  http://127.0.0.1:8700/v1/deployments
```

The response echoes the map you sent, only the keys you set — here `"model_overrides": {"researcher": {"name": "claude-haiku-4-5", "fallbacks": []}}` (`{}` for the first example). Promoting a fallback to primary also needs `fallbacks` adjusted —
a fallback equal to the primary is refused.

`201` once every agent reports healthy:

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

The call blocks until the agents are healthy or the deadline passes — a few seconds for the
reference graph. Per-agent tokens are never in a response.

Each agent starts `runtime.replicas` replicas (manifest, default 1), numbered `0..N-1`, one after the
other; `agents` has one entry per replica. If any replica fails to start or to become healthy, the
whole deployment is rolled back and ends `failed` (#853 · #816). The group quota counts N replicas'
resources plus one sidecar set (replicas of an agent share its sidecars), and each replica of an
agent that exposes A2A takes its own port from `protocols.a2a.port_range` — the validation's port
capacity check sums the replicas, not the agents. The peer addresses a caller is given for an A2A callee
(`AAESTRO_A2A_PEERS`, `name=host:port|host:port,...`) cover **all** of that callee's replicas. The caller
picks a replica by rendezvous hash of the delegation `task_id`, so the same delegation reaches the same
replica, and moves to the next-ranked replica only when the chosen one is unreachable before sending
(`A2A_002`) (#853). The caller retries a delegation that failed before it was sent (`A2A_001`, `A2A_002`, `ACC_002`) with `A2A_CALL_RETRY` (up to 3 attempts, 1 s start, 30 s cap, ×2, jitter): one attempt walks every replica in rank order, and only when all of them fail before connecting does it wait and try again. Retries stay inside the delegated task's deadline (call start + `min(task timeout_s, call timeout)`); a retry shortens the call timeout and the `config.timeout_s` it sends to the remaining time and reuses the same `task_id`. `A2A_003`, `A2A_004` and `A2A_005` are not retried. A delegation cut off mid-flight and retried may run twice if its home replica is then
unreachable (known limitation). The callee logs INFO `a2a inbound task completed` per received task. Control API routing (direct requests, graph node tasks) considers every
ready replica. Peer display names (`metadata.display_name`) travel separately in `AAESTRO_A2A_PEER_NAMES`, a JSON `{peer name: display name}` that is absent when no peer has one (#1134).

`status` is one of:

| Status | Meaning |
|---|---|
| `starting` | containers are coming up |
| `ready` | every agent passed a health check and accepts tasks |
| `degraded` | the deployment is `ready`, but at least one replica is not right now (see `state` below) |
| `failed` | a step failed; **everything this deployment started was stopped again** |
| `stopped` | torn down through `DELETE` |
| `lost` | after a restart, at least one container was gone — or a container could not be removed, or a rolled-back start was still being cleaned up by the engine, or the deployer's limits row could not be decoded at reattach, or the deployment record row itself is damaged, or a teardown could not list the deployment's containers, or a teardown or rolled-back start could not revoke the deployment's identities or read its name table in the final check; tear it down again to finish |

`degraded` is never stored. It is computed when the deployment is read, from the supervision
state of its replicas, and turns back into `ready` by itself once they recover. Everything that
acts on a deployment still sees `ready`: runs are accepted and `DELETE` stops its containers. A `lost` deployment stays `lost` — it is not shown as `degraded`.

Each entry in `agents` carries the replica's `state`, read the same way:

| State | Meaning |
|---|---|
| `ready` | accepts tasks — it has passed a health check, and fewer than 3 health checks in a row have failed since (a single failed check does not take it out) |
| `starting` | up but not yet healthy — a replacement container coming up, or a container re-attached after a control plane restart before its first health check |
| `unhealthy` | failed health checks; supervision is restarting it |
| `draining` | stopped taking new tasks and is waiting for the ones in flight before it stops |
| `failed` | the restart limit was hit; supervision gave up. Tear the deployment down and deploy again |
| `absent` | no replica is held for this slot — its container is being replaced, or it was stopped by a teardown or cleanup that did not finish. Which one is not told apart; if it does not come back, tear the deployment down |
| `null` | unknown — supervision is off in this assembly, the deployment is not `ready` or `lost`, or the deployment is being torn down. Then every replica is `null` and the status is the stored one |

`null` means "unknown" and nothing else; every other value is a fact about the replica, and any
value other than `ready` makes a `ready` deployment `degraded`. With supervision off nothing
updates the replica state, so the deployment shows its stored status rather than guessing.

Failures leave no ghost containers. What you get back tells you which kind it was:

- `404` (`NF_001`) — no such graph.
- `400` (`VAL_001`) — the graph does not validate; nothing was started. This includes the
  `model_providers` check: an unknown provider, a provider missing from
  `runtime.egress_proxy.providers`, or an override leaving the manifest's provider set — the finding
  is in `details.findings`.
- `400` (`VAL_002`) — a provider the deployment uses has no upstream on the egress proxy right now
  (`details.agent`, `details.provider`); `503` / `500` (`NET_001`, `NET_002`) — the proxy did not
  answer which providers it relays. Nothing was started. See [Egress enforcement](#egress-enforcement).
- `400` (`VAL_002`) — an agent with build materials declares a `runtime.image` other than the
  tag its build produces (`aaestro/agent-<name>:<version>`). Two places naming two images
  leave no way to tell what runs.
- `400` (`VAL_002`) — `model_overrides` names a node that is not in the graph, or an override
  body is malformed (provider without name, unknown key). Nothing was started.
- `409` (`RT_012`) — an agent with build materials has no `built` image for its version: never
  built, the last build failed, a build is still running, or the record's tag differs from the
  tag a deploy would run — or the orchestrator has a material store but no image builder (no `orchestrator.build_store`), so nothing can be built (`build_status` is `null`). `details` carries `image` (the expected tag), `build_status` and
  `build_error`, plus `recorded_image` when the tag differs. Build it, then deploy again — a
  deploy never builds for you. When `build_status` is `null` because no image builder is configured, building
  is impossible: set `orchestrator.build_store` first. After the image tag rule changes, rebuild custom agents built
  earlier. Nothing was started and no deployment was recorded. Agents without materials run on
  the base image and are never gated.
- Deployments do not hold agent names. The same graph — or another graph that shares an agent — can
  be deployed again while the first deployment is live: each deployment gets its own id, containers,
  MCP sidecars, sidecar networks, A2A ports and tokens. The group quota counts each deployment's
  real resources. `409` (`RT_010`) is left for five cases: the same replica launched twice **inside one
  deployment** (`details.replica`), a request that names no deployment when several run the agent
  (direct requests, resuming an old run record), a deploy whose start a teardown cancelled
  (`details.deployment_id`, see `DELETE` below), a deploy that another control plane sharing the store
  tore down while it was starting (`details.deployment_id`, see `DELETE` below), and a container name the name table already holds for another key (a hash collision or an adopted former name). A deployment id is created in the deployment store only if it is
  not there yet; on a collision the deploy fails with a retryable `STOR_003` and nothing was started —
  send it again for a new id.
- `503` (`RT_002`) — an agent never became healthy before the deadline. Marked retryable:
  the containers were rolled back, so a second attempt is safe.

### `GET /v1/deployments`, `GET /v1/deployments/{id}`

The listing is `{"items": [...]}`; a single fetch is the record itself. Each record carries the
`model_overrides` the deployment was created with (`{}` when none). Both reflect the
containers that are actually there right now — if supervision replaced a container after a
crash, the record shows the new id and port.

### `DELETE /v1/deployments/{id}`

Drains each agent, waits for in-flight tasks, then stops and removes the containers. Returns
the record with `status: "stopped"`; the record stays so the history remains readable. A
deployment already `stopped` or `failed` is returned unchanged.
A second request for a deployment that is still being torn down (a retry, a double click)
joins the teardown in progress and gets the same record — the agents are drained and stopped
once. A caller that gives up (client timeout) does not stop the teardown; it runs to the end.
If supervision replaced a container since the record was last written, the teardown first updates the
record to the new id and port. A failure of that write does not stop the teardown: a transient store
error (`STOR_003`, retryable) is tried up to 3 times, and if it still fails the teardown logs the WARN
`deployment record not refreshed; teardown continues` and goes on with the current containers.
Tearing down a deployment that this control plane is still starting cancels the start first, waits
for its rollback, then tears down as usual — the record ends `stopped` (or `lost` if something could
not be removed). What the deploy request gets depends on where the start was: if the teardown cut it
off, `409` (`RT_010`) instead of a late `ready`; if it was already rolling back from another failure,
the teardown does not cut that rollback but waits for it, and the deploy gets that failure's own code;
if it had just written `ready`, the deploy gets `ready` and the record still ends `stopped`. A `starting`
deployment driven by another process, or left by one that died, has no start here to cancel: the
teardown runs as before. A start in another control plane sharing the store writes `ready` (and its
rollback writes `failed` or `lost`) only over the record it wrote itself, so it never overwrites the
`stopped` or `lost` this teardown recorded: it rolls back what it started instead, and its deploy request
gets `409` (`RT_010`). If that rollback cannot remove what it started, it writes `lost` over this
teardown's `stopped` so the next teardown removes the rest. Until then its containers can run — at most until its health deadline.
A failed start's rollback writes `failed` (or `lost`) with up to 3 attempts when the store fails transiently
(`STOR_003`, retryable). If every attempt fails, the caller still gets the original start failure (not the
write error) and an ERROR `deployment record not settled after rollback` is logged; the containers the rollback could remove are already
gone (when it could not remove some and the `lost` write fails too, those containers stay until the next
teardown finds them by label). A record left `ready` becomes `lost` on the next reattach (containers missing); one left `starting`
keeps holding its declarations until the deployment is torn down (#1023).
Stopping the control plane also waits for teardowns in progress before it exits — shutdown
waits, without a limit, for every request still being served, a teardown included. If the
process is killed before they finish, the deployment is not recorded as `stopped`: after the
restart it is reattached or shown as `lost`, and tearing it down again removes what is left —
containers are found by their agent label. A container whose `aaestro.deployment` label names
another deployment is left alone; one without the label (started before it existed) is removed
only if no other live deployment declares that agent. A container whose labels cannot be read,
or an unlabeled one for which the deployment store cannot answer that, is
not removed either: the identities are revoked, the deployment stays `lost` and the next teardown looks again. The teardown of a `lost`
deployment, damaged record or not, does not rely on the recorded agent names alone: it adds the agents the
control plane still holds for that deployment (containers it failed to remove, starts still being cleaned up,
sidecar shares), those of the containers labeled `aaestro.deployment=<id>` and those in the readable `container_names` rows.
Agents found this way are written to the record before anything is removed, so a teardown cut short still leaves their
names for the next one. If the names cannot be read or written before the cleanup starts, only the deployment's identities are
revoked: nothing is removed, the deployment stays `lost` and the request fails with `STOR_003`. A name table that becomes
unreadable during the cleanup fails the request with the same code after containers were removed; the deployment ends `lost`,
whatever its status was (`ready` and `starting` included). Identities that cannot be revoked end the same way
(`error` `agent identities not revoked`, appended after `; ` when another reason is recorded too), and the next teardown revokes them again.
If that `lost` write keeps failing too (three attempts for a transient store error), the record keeps its earlier status;
the request still fails and tearing down again retries. The final `stopped` write behaves the same
(the containers are already gone by then). At the end the teardown looks at the held agents
and the labels again; whatever is left is added to the record and named in `error` (`agent containers not removed: <agents>`). When an undamaged record's
containers or labels cannot be read at the end, or one has no `aaestro.agent` label, the teardown still removes what
it knows and the deployment stays `lost`; if nothing else is known to be left, `error` is
`deployment containers could not be listed`. Remove a container without that label by hand, then tear down again. The MCP sidecars
and the sidecar network belong to the deployment too: a teardown (and a rolled-back start) that
cannot remove a sidecar or this deployment's sidecar network, cannot list the sidecars, or cannot
read a sidecar's label (a label-less old sidecar whose owner cannot be checked is not removed) leaves the
deployment `lost` rather than `stopped`, and tearing it down again looks again. A leftover sidecar
keeps counting toward the host and group quota until it is removed, even after every replica has
stopped and while the deployment is `lost`: the launcher reserves its share per (deployment, agent), the
larger of the limit read at reattach and the declared share. The reservation lives in memory, so after
a control plane restart the reattach counts again the sidecars a `lost` or `starting` deployment left behind (found by
agent and role label, carrying this deployment's label), until a teardown removes them. This holds
whether the deployment was already `lost` or this reattach marked it `lost`; a record without agent
names takes them from its graph. A leftover sidecar whose limit cannot be read counts by its declared
share (with a warning). An agent whose manifest cannot be read counts by its sidecars' limits, toward
the host total only (with a warning); if neither can be read, that sidecar is not counted. A sidecar
with no deployment label (before #476) is skipped without a log line. As long as one sidecar of the agent is
left, the whole declared sidecar share counts (or the actual limits, if larger), including sidecars already removed; the
share is zero only when all of them are gone. If the sidecar list cannot be read, nothing is
restored (with a warning, `share not restored`). If one sidecar's label cannot be read, only that one is skipped (with a
warning, `those sidecars not restored`) and the others are restored as above. In both cases the agent's own leftover
container, running or exited, keeps the declared sidecar share; it and a restored reservation count once, as the larger
of the two. Without such a container, or if the manifest cannot be read either, the unread sidecars are not counted.
A sidecar from before
deployment ids (`aaestro-<agent>--mcp-<server>`, before #476 names) is removed, with its network, only if its label
names this deployment, or it has no label and this deployment is the only live one that declares the
agent. Failing to remove that old shared network is not counted as a leftover: the next teardown would
not come back for it.

### Declared volumes

A volume in a manifest's `spec.runtime.volumes` is not mounted under the name it declares. The
runtime mounts `aaestro-<agent>.<name>`, so two agents that both declare `work` get two volumes
(`aaestro-a.work`, `aaestro-b.work`). The `.` cannot appear in an agent name, so agent `a`'s
`b-work` and agent `a-b`'s `work` never collide. Replicas of one agent share its volume, and so do **all deployments** of that agent: the volume is
named by the agent, not by the deployment, so two live deployments of an agent can write to it at the
same time. A
declaration whose combined name exceeds Docker's 255 characters fails validation (`VAL_002`,
the message names the position, not the name).

A `mount_path` equal to, above, or inside a path the runtime owns (`/app` with its declaration and
module mounts, the `/artifacts` scope mounts, the `/tmp` and `/workspace` tmpfs) fails deployment
with `VAL_002` (`details` names the field and the kind of runtime path). Paths inside the tmpfs are
allowed (`/tmp/.claude`).

### Secret sources

An agent's `env_allowlist` keys resolve local > group > global from the source set by
`runtime.secrets`. `source: env` (default, legacy) has no local secrets; group and global keys come from
the control plane's own environment (minus `AAESTRO_*`) and startup logs a deprecation warning.
`source: files` (needs an absolute `dir`, outside the repository) reads one file per key:
`<dir>/global/<KEY>`, `<dir>/groups/<group>/<KEY>`, `<dir>/agents/<agent>/<KEY>` (one trailing newline
dropped, 64 KiB at most, UTF-8, no NUL). The directory, subdirectories and files must not be writable by
group or other and must be owned by root or the control plane's user; a file readable by other only logs a
warning. Links are followed only while they stay inside `dir`. Values are read at every resolution (no
cache). Group and global keys are offered only if the group's (or `groups/global.yaml`) `secrets` list names
them, and, in a deployment that uses the egress proxy, keys the proxy terminates are removed first. Deploy validation and startup use the same
plan, so which scope a key resolves from, and a key that is missing, agree between them. Validation checks
key names and, for the planned keys only, the file metadata (regular file, not group/other writable, owner) but does not read the content and does not look at files outside the plan;
the size limit, NUL and UTF-8 are checked when the value is read at startup and fail there. A failure is
`CFG_002` naming the position in `env_allowlist`, never the key or value. Rotating means replacing the file and redeploying — a running
container's env does not change, though a restart after the control plane restarted re-reads the source (a
deleted key marks that deployment `lost`). See the [secrets runbook](runbooks/secrets.md).

### Artifact scope volumes

Besides the declared volumes, the runtime mounts the artifact scopes an agent can reach
(01 Scoped Resources) at fixed directories and sets `AAESTRO_ARTIFACT_ROOT=/artifacts`:

| Scope | Volume | Mount | Mode |
|---|---|---|---|
| local | `aaestro-<agent>.artifacts` | `/artifacts/local` | `rw` |
| group (members only) | `aaestro.group.<group>.artifacts` | `/artifacts/group` | `rw` — shared by the group's members |
| global | `aaestro.global.artifacts` | `/artifacts/global` | `ro` — enforced outside the container |

The mount points are the scope *kinds*, not names: the base image creates `/artifacts/local`,
`/artifacts/group` and `/artifacts/global` owned by uid 1000, and a new named volume inherits that
ownership — without it a fresh volume is root-owned and the agent cannot write. agentd keeps the
`artifact://<agent|group|global>/<key>` reference form; the files sit one directory deeper
(`/artifacts/local/<agent>/<key>`). Rebuild the base image (`make build`) after pulling this change —
an older base image has no such directories. **Custom agent images baked from the material store
are rebuilt too** (`aaestro agent-build`): an image built on an older base keeps passing the build
record check (`RT_012`), but its fresh volumes are root-owned, so the first `put` fails with
`STOR_003`. agentd checks the writable scopes once at startup — on failure it logs the WARN
`artifact scope not writable` (`agent`, `scope`) and reports `degraded` health (the agent still
starts, so agents that never use artifacts are not killed).

An agent name must differ from its own group's name and from `global` (`VAL_002`, the field is named,
the value is not echoed): the reference `artifact://<name>/<key>` carries only the scope *name* and is
resolved local → group → global, so equal names would read a group or global artifact from the local
scope. The reference format is the contract between nodes and is not changed.

An artifact key is at most 512 characters with each `/`-separated segment at most 255, and a reference at most 779 with a scope of at most 255; anything longer is `VAL_002` from the store API (put, get, delete and reference parsing — the value is not echoed, only the reason and the limit).

The other store errors carry no key or reference either. At most they carry the scope name (`ART_001`, and `NF_001` for a reference to another scope) or the exception type (`STOR_003`); `NF_001` for an unknown artifact has empty details. A key or reference that is not a string is `VAL_002` as well.

Group and global are the exception to "no volume sharing between agents": membership is the access
boundary, and a non-member never gets the group volume. The names cannot collide with a declared
volume (`aaestro-<agent>.<name>`): group and global start with `aaestro.`, and a manifest cannot
declare a volume named `artifacts` (`VAL_002`, it would be the local volume). The quotas the
container cannot read from `groups/*.yaml` are passed as
`AAESTRO_ARTIFACT_QUOTAS=group=<bytes>` — only when the group declares `spec.artifacts.quota`
(no declaration, no key; local has no declaration and global is read-only, so neither is passed).
**The quota is a write check inside agentd, not a disk limit on the volume** — code inside the
container that writes to the volume directly can exceed it (01 Access Control: a check inside the
controlled container is not enforcement). The check runs per container, and volumes are shared by
name across deployments, so an agent deployed N times can write up to N times the group quota. To pre-fill the global scope, create the volume
`aaestro.global.artifacts` and copy the files under its `global/` directory, the same way as a
declared volume (see above).
The artifact volume names count against Docker's 255-character limit like declared ones: an agent or
group name that makes `aaestro-<agent>.artifacts` or `aaestro.group.<group>.artifacts` too long fails
deployment validation (`VAL_002`). The quota lock (`.quota.lock`) is a `flock` in the
group directory, and it holds between containers sharing the volume. Start, restart and reattach
all go through the same spec builder; a container started before these mounts existed fails the
reattach check (`Mounts`) and the deployment becomes `lost` — redeploy it.

- **Fill a pre-populated volume under the mounted name.** Docker creates a missing named volume
  empty at start, and a `read_only` mount of an empty volume fails quietly inside the agent. For a
  volume `<name>` declared by agent `<agent>`:

  ```bash
  docker volume create aaestro-<agent>.<name>
  docker run --rm --user 0 --entrypoint sh \
    -v aaestro-<agent>.<name>:/dst -v "/path/to/files:/src:ro" \
    aaestro/agent-base:0.1.0 -c 'cp -a /src/. /dst/ && chown -R 1000:1000 /dst'
  ```

  The `chown` matters: agents run as `1000:1000`.
- **The reference `claude-code` agent uses a subscription token, not a volume** (#1099). Its
  manifest declares `spec.model.credential: subscription`, so it reaches Anthropic directly with
  your own Claude subscription instead of the operator key the egress proxy injects. Create the
  token on your machine with `claude setup-token`, put the printed value in the agent's local secret
  file, and redeploy:

  ```bash
  # $SECRETS is runtime.secrets.dir (the site directory's agents/ — see the site runbook)
  install -d -m 700 "$SECRETS/agents/01mahhb0e23cht4wvny9h03mfe"
  ( umask 077; $EDITOR "$SECRETS/agents/01mahhb0e23cht4wvny9h03mfe/CLAUDE_CODE_OAUTH_TOKEN" )   # paste the token
  # owner: the uid the control plane runs as (1000 in the site stack) — skip if that is you
  sudo chown -R 1000:1000 "$SECRETS/agents/01mahhb0e23cht4wvny9h03mfe"
  ```

  Keep the file under `agents/01mahhb0e23cht4wvny9h03mfe/` only — never under `global/` or `groups/`, where every
  agent that lists the key in its allowlist would receive it.
  The file is mode `0600` and owned by the control plane process's uid (or root) — 1000 in the site
  stack — like every secret file. The token
  reaches the container as `CLAUDE_CODE_OAUTH_TOKEN`; the runtime removes `ANTHROPIC_API_KEY`,
  `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_BASE_URL` from that agent's environment (from secrets and
  `runtime.agent_env` too), because Claude Code would use them instead of the token. In a deployment
  with the egress proxy, calls leave through its CONNECT tunnel and are decided per host (`runtime.egress`:
  `api.anthropic.com`, `platform.claude.com`); there is no `model` decision and no proxy key. Without the proxy nothing decides the hosts, and
  deploy validation warns (`model_credential`).
  The token is in the container environment, so revoking it takes a redeploy. Anthropic's terms:
  use your own subscription with the unmodified Claude Code, and do not serve other people's
  requests with it ([legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)).
- **Upgrading from unprefixed names.** Earlier versions mounted the declared name as is. Existing
  volumes are not moved or deleted; copy their contents into the new name as above (mount the old
  volume as `/src`) if you need them. A `ready` deployment of an agent that declares a volume
  becomes `lost` on the first reattach after the upgrade ("container hardening mismatch" with
  `Mounts` — its container still mounts the old name), its identities are revoked and its
  containers are left running. Tear it down with `DELETE /v1/deployments/{id}` and deploy again;
  the new containers mount the prefixed volume.

### Delivered originals (`/artifacts/delivered`)

When `orchestrator.state_artifact_root` is set, the runtime mounts one more directory, read-only:
`/artifacts/delivered`. It holds the originals that a delivery budget (`input_budget` on a node,
`response_budget` on a connection — see the [module system](modules.md)) replaced by an excerpt.
The directory is `<state_artifact_root>/orchestrator--delivered/<deployment>/<agent>`: one per
(deployment, agent), shared by the agent's replicas, and no other agent's or deployment's directory
is mounted. Only the control plane writes it (directories `0755`, files `0644`; the state-compaction
originals stay `0700` / `0600`, and a symbolic link is refused). The receiving agent reads it with the
framework tool `artifact_read` (`ref` = the `artifact://orchestrator--delivered/…` reference in the
substituted value, optional `offset`); any other scope is `ART_001`. The setting is the same
directory that state compaction uses (the namespaces differ: `orchestrator--state` vs
`orchestrator--delivered`). Without it, a graph that declares `overflow: reference` is refused
(`GRAPH_001`) at deploy validation and when a run starts, and local `aaestro run` cannot run such a
node (it has no deployment to keep the original for). Delivered originals are pruned by `aaestro state-artifacts-prune` after
`orchestrator.state_artifact_retention_days` (default 30), like state compaction originals: originals of unfinished
runs are kept, files without a run record (e.g. `direct-` runs) are deleted once old enough, the per-(deployment,
agent) directories stay (they are the read-only mount source), and an `artifact_read` of a pruned original fails
with `NF_001`. Do not run it while the orchestrator resumes runs. A container started before the setting existed has no such mount — redeploy.

## Runs

A run drives a deployed graph. Because the deployment knows where its agents are, submitting
a run takes a `deployment_id` — never an address.

### `POST /v1/runs`

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"deployment_id": "01jfz6k8q3m9v2x7c4t5r8n0wd", "input": {"query": "..."}}' \
  http://127.0.0.1:8700/v1/runs
```

`202` immediately — a run can take minutes, and holding an HTTP request open for it helps
nobody:

```json
{"run_id": "01jfz6m2h5x8a4b9pe3dq7ysvr", "graph": "research-pipeline", "mode": "mission",
 "status": "running", "iteration": 0, "failure_streak": 0,
 "drain_requested": false, "updated_at": "..."}
```

`mode` comes from the graph, not from the caller. Optional fields: `run_id` to choose the id,
`mode` to assert the graph's mode (a mismatch is `400`). A `run_id` starting with `direct-` is
`400` (`VAL_002`) — that prefix is what the runtime issues to [direct tasks](#direct-requests), and
`aaestro run --run-id` refuses it too. A `run_id` that is not a valid identifier (empty — also `--run-id ""` —, longer than
128 characters, containing control characters, or with leading or trailing whitespace) is `400`
(`VAL_002`) as well, and `aaestro run --run-id` refuses it as a usage error; the value is never echoed. Run records stored before this check are left as they are.

A `degraded` deployment accepts runs — it is `ready` underneath, and requests are routed to the
replicas that are ready. A node whose agent has no ready replica in the run's deployment fails with `GRAPH_002` (`no running container for agent`).

A run is bound to the deployment it was submitted to: the record keeps its `deployment_id`, and every
node task of the run goes to that deployment's replicas, never to another deployment that runs the
same agent. A node of a run whose record has no deployment is not sent anywhere and fails with
`GRAPH_002`, and so does a node of a run whose deployment was torn down.

Refusals: `404` (`NF_001`) when the deployment is unknown or not `ready`; `400` (`VAL_002`)
when the graph on disk has been edited to a different version than the one deployed —
redeploy before running, or the run would drive containers built from another declaration.

A `run_id` that already has a run record — finished or not, mission or service, in this process or
left by an earlier one — is `409` (`GRAPH_006`): it would reuse the old checkpoint threads. Pick a new id,
or resume the run (`POST /v1/runs/{run_id}/resume`). The check and the record are one atomic create in the
run store, so when two submitters (two control planes, or a control plane and `aaestro run --run-id`) race
with the same id, exactly one wins and the other gets `409`.

### `GET /v1/runs`, `GET /v1/runs/{run_id}`

The listing takes `?mode=mission|service`. Each run carries `deployment_id` — the deployment it runs
on, `null` for a record stored before deployments were recorded. A run waiting on an approval gate
(`waiting_human`) carries `pending` — the gate's id, node and request time, without any values; it is `null`
otherwise. A single **mission** run adds two fields once it has finished (`completed`, `failed` or `stopped`):
`state` (the final graph state) and `error`. A run this process drove answers from memory (the latest
256). Otherwise — after a control plane restart, or a run another process sharing the store drove —
the run record and the persistent checkpointer answer (#1079). `state` is the last checkpoint's final
state (reserved channels left out) for `completed`, `{}` for `failed` and `stopped`, and `null` when
the checkpointer is `memory`. From the record, `state` is also `null` when the run's starting graph version
differs from the catalog's current version (the same check as resume, #975) — a graph fixed without bumping
its version is not caught. `error` is set only for `failed`: from memory it is the full payload; from
the record it is `{code, category, retryable}` without `message` and `details`, and `null` for a
record that predates the stored failure code. A running or `waiting_human` run and a service run carry
neither key.

### `POST /v1/runs/{run_id}/drain`

Asks a run to stop after its current iteration and returns immediately with
`drain_requested: true`. The run reaches `stopped` on its own; poll `GET` to see it. Draining
is how a service run is stopped — there is no kill. A run waiting on an approval gate has no process
driving it: draining it closes the gate as `drained` and the run goes straight to `stopped`.

### `POST /v1/runs/{run_id}/resume`

Continues a run from where it stopped. What that means differs by mode:

A resume continues on the deployment in the run's record, and a `halted` service run's `:resumed`
record keeps it. If that deployment was torn down, the resume is accepted and its nodes fail
(`GRAPH_002`). A record without a deployment (stored before this was recorded) continues on the only
`ready` deployment of its graph: `409` (`RT_010`, `details.deployments`) if several are ready,
`409` (`GRAPH_006`) if none is.

A run records the `metadata.version` of the graph it started with (a fork records the version it
forks onto). A resume whose catalog graph now has another version is `409` (`GRAPH_006`,
`details.recorded` and `details.current`) before it takes the lease or touches the record — the
checkpoint would continue on a different topology. Submit a new run on the new version instead.
A record from before versions were recorded is not checked. A graph edited without a version bump
is not caught.

- **Service runs** resume from their last iteration, and only from two states. `halted` — the
  state a service graph reaches after too many consecutive failures (`GRAPH_005`) — continues
  under a new run id (`<run_id>:resumed`); resuming the same halted run a second time is `409`
  because that `:resumed` record already exists — resume the `:resumed` run instead. A run left `running` by a process that died continues
  under **the same run id**, once its owner's lease has expired: the process driving a service
  run records itself as the owner and keeps pushing a lease forward (30 seconds, renewed every
  10), so a `running` run whose lease is past is one nobody is driving. The resume takes the run
  over with a single conditional update — two resumes racing for it get one winner — and the
  iteration the dead owner was in the middle of counts as a failed one, and the failure streak
  continues from the value on the record (a resumed `halted` run counts from zero). Any other state is `409` (`GRAPH_006`): a run whose lease is still
  alive (in any process), a draining run, or a run you drained on purpose, which is submitted
  again rather than resumed. If the resume fails after taking the run over, it lets the lease
  go, so the next attempt does not wait out the 30 seconds. A run recorded before leases existed
  has none and counts as expired — **during an upgrade, stop every old process before resuming**,
  or a run an old process is still driving is taken over under it. Starting a service run under
  an id that already has a record — owned by another process (a mission or a service run), or
  ownerless (a run from before leases) — is `409` (`GRAPH_006`) rather than a run that stops at once or takes the
  record over; only resume takes a run over.
  The guarantee that one iteration never runs twice is **timing, not fencing**: checkpoint writes
  carry no owner check. An owner that cannot renew stops itself, cancelling the iteration in
  progress, one renewal period (10 seconds) **before** the expiry it wrote, while a successor can
  take the run only **after** that expiry; an owner that finds its lease taken stops the same
  way, and the run store refuses its record updates either way. That holds while the clock
  difference between the hosts sharing the run store, plus the delay of one run store call
  (calls are synchronous and block the owner's event loop — a locked SQLite file waits up to
  5 seconds), plus any other stall of that loop, stays under those 10 seconds — outside that, an
  iteration can run twice. A run whose owner stopped itself this way still reads `running` (API,
  UI, run space access, metrics) until someone resumes it.
- **Mission runs** resume from the last checkpoint and use the **same lease** as service runs:
  the process that submits or resumes a mission records itself as the owner, keeps pushing the
  lease forward while it drives the run, and lets it go when the run ends. A resume takes the run
  when it has ended, or when it is still `running` or `draining` but its owner's lease has expired
  (the owner died) — with a single conditional update, so two resumes of the same run (two control
  planes, or a control plane and the CLI) get one winner, and only the winner drives it. The run
  keeps its run id. A run whose lease is still alive — in any process, this one included — is `409`
  (`GRAPH_006`). A mission recorded before missions had leases has no owner and counts as expired,
  so a run orphaned by an upgrade can be resumed — stop every old process first. The checkpointer
  decides what continuing means, so resuming one that already finished re-drives it from that
  checkpoint. An owner that loses its lease stops the run and leaves the record `running` for the
  next owner; the same timing caveat as service runs applies. Without an accessible checkpoint there
  is nothing to continue from (`STOR_002`); recovering after a process restart needs a durable
  checkpointer.
- **A resumed node joins the task its dead owner left running.** A node task's `task_id` is not
  random: it is derived from the run id, the run's *nonce* (a random value fixed when the run's record
  is first created, so a run that reuses an id after the run store was reset or without a store never
  joins an earlier run's result), the run's *epoch*, the input it runs on (service runs: the
  iteration the input came from and how many times that input was retried) and the node's pass
  count. A resume that takes over a run whose owner's lease expired sends the node the same id the
  dead owner sent, to the same replica (replicas are picked by a hash of the task id, not
  round-robin), so the agent runs it once — a second caller with the same id waits for the running
  task or gets its result if it succeeded or failed permanently (a retryable failure is not kept,
  so it runs again) (#743). While it waits it lends its task slot (`max_concurrent_tasks`) and returns it
  with the result; it takes a slot again only to rerun after the earlier run was canceled. A joining call
  also queues for a slot once before it notices the join (#754). The epoch goes up only when an **ended** mission is
  resumed, so that resume runs the failed node again rather than getting its cached failure back;
  a service retry after a failed iteration likewise gets new ids. No remote cancel is sent when a
  lease is lost. What this does not cover: a change in the set of ready replicas between the two
  sends, an agent restarted in between (its result cache is memory), and a join does not compare
  inputs.

`501` means this control plane has no deployment surface: it can read runs but does not drive
them, and answering `200` would leave an operator believing a resume happened.

### `GET /v1/runs/{run_id}/checkpoints`

Lists the checkpoints a run can be forked from, newest first (#365). Only **node-boundary**
checkpoints appear — ones with a graph node still to run; the finished checkpoint and the point
before the input was applied are not fork points. A service run lists the checkpoints of its **10 most recent iterations**; the optional query
`?iteration=N` (an integer ≥ 0, service runs only) lists just that iteration. On a fork of a service
run, the list also shows the copied input point of the iteration that was forked.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/checkpoints
```

`200`, an array. Each item:

| Field | |
|---|---|
| `checkpoint` | The checkpoint id — what `fork` takes. |
| `next` | The nodes that would run next from this point. |
| `created_at` | When the checkpoint was written. |
| `iteration` | The service iteration the checkpoint belongs to; `null` for a mission run. |
| `state` | State key → the length of that value's JSON (characters). The values themselves are not returned, and reserved channels (names starting with `_`) are left out. |

Refusals: `404` (`NF_001`) for an unknown run; `400` (`VAL_002`) when `iteration` is given for a
mission run, is negative, or is not an integer; `500` (`STOR_002`) when the checkpointer fails while
the list is read; `501` (`GRAPH_001`, [Errors](#errors)) when the
control plane's checkpointer is not durable (`orchestrator.checkpointer: memory`) — nothing
survives to list or fork from.

### `POST /v1/runs/{run_id}/fork`

Starts a **new run** from a checkpoint of this one, with a patch applied to the state. Where a
resume continues the same run, a fork leaves the original untouched — its record and checkpoints
do not change, and it can be forked while it is still running.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"checkpoint": "1ef4…", "state_patch": {"plan": "use the 2024 figures"}}' \
  http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/fork
```

| Field | |
|---|---|
| `checkpoint` | A checkpoint id from the list above. Required. |
| `state_patch` | An object merged **shallowly** into the checkpoint's state — each key replaces that channel's value whole. The value stored is the one the state schema produced (a boolean field given `"no"` holds `false`). Defaults to `{}`. |
| `run_id` | The new run's id. Omit it for a ULID. The same rules as run submission: a well-formed identifier, no `direct-` prefix (`VAL_002`), and a run id that already has a record is `409` (`GRAPH_006`). |
| `iteration` | Service runs only: the iteration whose checkpoints to search (an integer ≥ 0). Given for a mission run it is `400` (`VAL_002`). Optional. |
| `inherit_run_memory` | `true` lets the fork run read the original run's run-scope spaces **read-only**, as `run:<original run id>:<alias>` (see below). Defaults to `false`: no inheritance. |

An unknown key in the body is `400` (`VAL_002`). The answer is `202` and the run view of the
**new** run, plus `forked_from`:

```json
{"run_id": "01jfz7c0n4t6w1ke8gjr5mhzxa", "status": "running", "…": "…",
 "forked_from": {"run_id": "01jfz6m2h5x8a4b9pe3dq7ysvr", "checkpoint": "1ef4…"},
 "inherited_memory": ["run:01jfz6m2h5x8a4b9pe3dq7ysvr:scratch"]}
```

`inherited_memory` lists the [references](#memory-space-references) of the inherited spaces, and is
`[]` when the fork did not inherit. Only the fork answer carries it.

With `inherit_run_memory: true` the fork run's nodes see the original run's run space as
`run:<original run id>:<alias>`, read-only. The grant comes from rows the run store writes in the same
transaction as the fork's record and never changes; decisions read only that run's rows, not the
`forked_from` lineage. Forks flatten: a fork of a fork also lists the spaces the original inherited
(A → B → C: C sees B's space as `run:<B>:<b alias>` and A's as `run:<A>:<a alias>`). The fork run's
own space stays `run::<alias>`, so equal aliases do not clash. A space id that breaks the format
rules is `400` (`VAL_002`, `details.field: inherit_run_memory`, `reason: alias_invalid`) before any
record is made.

**Forks made before #1324 lose their inherited spaces.** The rows are kept in a new table
(`inherited_run_spaces`) and the old ones (`inherited_spaces`) are not carried over, so such a fork — and a
later fork of it — no longer sees the original run's spaces. The entries themselves are untouched. To read them
again, fork the original run again with `inherit_run_memory: true`.

`GET /v1/runs/{run_id}` carries the same `forked_from` on a forked run, and `null` on any other.

On a service run the checkpoint is looked up in the same iterations the list shows — the 10 most
recent, or just `iteration` when it is given — so a checkpoint from an older iteration needs
`iteration`, and without it is `404` (`NF_001`).

- The checkpoint is copied into the new run's own thread, the patch is laid over it, and the run
  continues **from that point**: the nodes before it are not called again. The state schema
  validates the patch merged into the checkpoint's state.
- **The patch does not change which node runs next.** The checkpoint's next node is kept; the
  edge conditions of the node before it are not evaluated again against the patched state. To
  steer the route, fork from an earlier checkpoint.
- A **mission** run goes from there to `END`. A **service** run finishes the rest of that
  iteration, then continues with the next ones as a new service run; if that iteration fails it
  is retried from the original iteration's input with the patch laid over it — and a `resume` of
  the fork uses the same input. The service slot
  is counted like a new service run's.
- The new run takes the original record's model overrides and deployment. The control plane
  process that accepted the fork owns the new run and drives it under a lease, exactly as for a
  freshly submitted run.

Refusals:

| Status | Code | When |
|---|---|---|
| `400` | `VAL_002` | The body is malformed or has an unknown key; `inherit_run_memory` cannot be honoured (`details.reason`: `alias_invalid` — an inherited space id breaks the format rules); `checkpoint` is not a well-formed identifier (the value is not echoed); `state_patch` is not an object; a patch key starts with `_` (reserved channel) or is outside the state schema; the patched state breaks the schema; forking a service run, that iteration's input with the patch laid over it no longer satisfies the current state schema; `iteration` is given for a mission run or is not an integer ≥ 0; or the checkpoint has no node left to run (a finished one). The patch values are never echoed, and no record is left. |
| `404` | `NF_001` | The run is unknown, or the checkpoint is not one of **this run's** (another run's id included) within the searched iterations. |
| `409` | `GRAPH_006` | The new `run_id` already has a record. |
| `500` | `STOR_001` / `STOR_002` | The checkpoint copy failed. The copy happens **before** the answer, so this is the response rather than a `202`, and the new run's record is left `failed`. |
| `501` | envelope, `GRAPH_001` ([Errors](#errors)) | The checkpointer is not durable (`orchestrator.checkpointer: memory`). |

#### What a fork does not undo

A fork rewinds the **graph state** and nothing else. What the nodes before the fork point already
did stays done:

- **Memory entries** they appended — to local, group and global spaces, and to the original run's
  run space — remain. Memory is append-only.
- **External effects** — messages sent, tools with side effects, artifacts written — remain.
- **The fork run starts with an empty run space of its own.** Run-scope memory is keyed by run
  id, so without `inherit_run_memory` the fork cannot see what the original run put in its run
  space. With it, the fork reads that space read-only as `run:<original run id>:<alias>` — a window onto the
  original space, **not a copy taken at the fork point**: what the original run writes after the
  fork point (or is writing right now) is visible too, so a node that runs again can recall what
  it left there the first time. Writes, and the `source.run_id` of an entry, are the fork run's own;
  a write to an inherited space is `MEM_001`.
- **The nodes after the fork point run again, in the fork run**, so their external effects happen
  a second time, on top of the original run's. Node task ids differ between runs, so an agent's
  idempotency cache does not merge the two.
- The original run goes on existing: a fork neither stops nor deletes it.

Patch the state, not the world: if a node before the fork point sent something it should not have,
the fork does not retract it.

### `GET /v1/runs/{run_id}/gate`

Shows the approval gate a run waits on, with a preview of the state to decide on. A node that declares
`approval: before` ([modules.md](modules.md#node-approval)) stops before it runs and the run becomes
`waiting_human`; a node that declares `approval: after` stops after it runs, its output held until the decision.

```bash
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/gate
```

The answer carries `run_id`, `gate_id`, `node_id`, `kind`, `iteration`, `requested_at`, `deadline` (set only
when the node declares `approval_timeout_s` — once it passes, the control plane closes the gate as `timeout`, see
below) and `state`: for every state
field `{preview, truncated, tokens}`, where `preview` is the first 2000 characters of the field's JSON. Reserved
channels (names starting with `_`) are left out. For an `after` gate the preview includes the held output — the
state that `approve` would merge. The values are in this response only — they are not logged.
When the checkpointer is not durable the preview is empty. A run that is unknown or not waiting is `404`
(`NF_001`). Like the other run routes it is absent without `orchestrator.deployment_store`.

### `POST /v1/runs/{run_id}/decisions`

Records a human decision on the gate a run waits on, and returns at once.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"gate_id": "…", "verdict": "edit", "by": "alice", "state_patch": {"plan": "use 2024"}}' \
  http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/decisions
```

| Field | |
|---|---|
| `gate_id` | The gate being decided — from `GET …/gate`. Required, a well-formed identifier. A gate id is new for every wait. |
| `verdict` | `approve`, `reject` or `edit`. |
| `by` | Who decides, for the audit trail. Required; the same rule and the same caveat as the `by` of a [steer](#post-v1runsrun_idsteer) (the caller's claim). |
| `reason` | Optional, at most 1000 characters, no control characters. |
| `state_patch` | Optional object, for `edit`. It goes through the same checks as a [fork](#post-v1runsrun_idfork) patch **before** the decision is recorded. |

`202`: `{"run_id", "gate_id", "verdict", "decided_at", "status"}`. `status` is `running` for `approve` and `edit`
(the same thread continues from the gate node — the nodes before it do not run again, and node task ids stay the
same) and `stopped` for `reject`. Only one decision wins per gate. The audit log line `approval decision recorded`
carries field names, never the patch or the reason.

| Status | Code | When |
|---|---|---|
| `404` | `NF_001` | The run is unknown. |
| `409` | `GRAPH_006` | The run is not waiting, the gate id is not the one it waits on, the gate was already decided, or this decision lost a race with another. |
| `409` | `GRAPH_001` | No run slot is free to continue the run. The decision is **not** recorded — try again. |
| `400` | `VAL_002` | The body is malformed or has an unknown key, `by` or `gate_id` breaks its rule, `reason` is too long, or the `state_patch` fails the fork checks. |

While a run waits it holds no lease and no slot. A [resume](#post-v1runsrun_idresume) does not take a waiting run
(`409`, `GRAPH_006`) — only a decision continues it. `aaestro_approval_decisions_total{graph, verdict}` counts
decisions (`approve`, `reject`, `edit`, `drained` for a drained wait, and `timeout` for an expired one).

A gate whose `deadline` has passed is closed by the control plane: a sweep every 15 seconds records a `timeout`
decision (`decided_by: system:timeout`) and the run goes to `stopped` — mission and service alike. The close is the
same conditional update as a human decision, so when a person decides at the same moment, or several control planes
share the run store, only one decision is recorded; a person who loses gets `409` `GRAPH_006`. A gate can close about
one sweep period (15 seconds) after its deadline, and later than that when a sweep fails. A gate without `approval_timeout_s` never expires.

A service gate declared with `on_reject: skip_iteration` does not stop the run on `reject` or expiry: the decision is
recorded the same way (marked `skipped` in the history), the run stays `running` and goes on to the next iteration
from the skipped iteration's start input, counted once as `aaestro_service_iterations_total{status="skipped"}`. A
reject on such a gate takes a run slot first and is `GRAPH_001` with nothing recorded when none is free; an expiry
that finds no slot leaves the gate open and is retried on the next sweep ([modules](modules.md#node-approval)).

### `POST /v1/runs/{run_id}/feedback`, `GET /v1/runs/{run_id}/feedback`, `GET /v1/feedback`

Feedback of a mission run: the signals the graph declared in `spec.feedback` ([modules](modules.md#feedback-collection))
and the human ratings, kept outside the checkpoint in the run store's sqlite file (`orchestrator.run_store`, separate
tables). The record is created when a run of a graph that declares `feedback` is submitted or forked (a resume does not
create one), so a run can be rated while it is still running. It keeps the signal names the graph declared at that
point: changing or removing the graph later does not change which signals this run shows or whether it accepts ratings. The end
signals still need the graph at the version the run started with — if the version changed or the graph is gone when the
run ends, they are not stored (the same WARN as a failed write). When the run ends as `completed`, `failed` or `stopped`
(driver exit, a control plane shutdown that stops the driver, reject, a drain of a waiting run, gate expiry) the declared signals are read from the checkpoint and
stored. A run of a fork continues the source checkpoint's counts, so the attempts and passes of the source before the fork point are part of its signals. A run that closes as `failed` because its fork could not be prepared also records its end signals. A failed write does not change the run's result — it is a WARN `run feedback not recorded`; a cancellation (such as a control plane shutdown) that arrives while the end signals are being recorded waits for them, but a second one (the shutdown timeout) stops the read, and reading the checkpoint is limited to 10 seconds (past it, the same WARN); then, or when the process is killed meanwhile, they are not stored and nothing records them again. When a resume in the same control plane takes the run over meanwhile, the signals of the earlier attempt are dropped; a resume by another control plane is not detected. Operator token
only, except that the `POST` also takes the channel token for a run the channel submitted
([channels](channels.md#the-channel-token)); for any other run, and for both `GET`s, the channel token is refused (`401`).

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"rating": "down", "by": "alice", "comment": "wrong source"}' \
  http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/feedback
```

| Field | |
|---|---|
| `rating` | `up` or `down`. |
| `by` | Who rates, for the audit trail. Required; the same rule and caveat as the `by` of a [steer](#post-v1runsrun_idsteer). For a comment from a chat channel it is the person who replied, who may never have rated. |
| `comment` | Optional, at most 1000 characters, no control characters. It is stored but never returned or logged — responses carry `comment_chars` only. |

`201`: `{"run_id", "seq"}`. Ratings are append-only. `seq` is a store-wide counter that moves to a new value on every
change of a record; the `seq` in the response is the one this rating created. A run whose graph did not declare
`human_rating` when the run started takes no ratings (`NF_001`, nothing stored).

`GET /v1/runs/{run_id}/feedback` returns one record:
`{run_id, graph, seq, created_at, expires_at, signals, decisions, ratings}`.

| Field | |
|---|---|
| `signals` | Only the names the graph declared when the run started. `retries`: `{node: {attempts, error_codes}}`. `revision_count`: `{node: {passes, max_iterations, reached}}`, keyed by the source node of each edge that declares `max_iterations`. `errors`: `{run, nodes}` — the run's error code (`null` when the record has none, including a run closed as `failed` by a control plane shutdown) and, per node, `tool_failures` and `model_switches`. Values are codes, identifiers and counts only. |
| `decisions` | Present when `decisions` was declared when the run started; merged from the decision history at read time: `{gate_id, node_id, verdict, decided_by, decided_at, patched_fields}`. `patched_fields` is key names only — no reason, no patch values. Otherwise `[]`. |
| `ratings` | Present when `human_rating` was declared when the run started: `{rating, by, at, comment_chars}` per rating. Otherwise `[]`. |

`GET /v1/feedback?graph=&after_seq=&rating=&limit=` lists records in ascending `seq` with `seq > after_seq`
(`graph` and `rating` are optional filters; `limit` is 1–200, default 50; `after_seq` is 0 to 2^63-1, anything else is `VAL_002`). The response is
`{"records": [...], "next_seq"}` — pass `next_seq` as `after_seq` to read on (it equals `after_seq` when the page is
empty).

| Status | Code | When |
|---|---|---|
| `404` | `NF_001` | There is no record: the run is unknown, the record was pruned by `aaestro feedback-prune`, or its graph did not declare `feedback` when it started (for a rating: or did not declare `human_rating`). |
| `400` | `VAL_002` | The body is malformed or has an unknown key, `rating` is not `up` or `down`, `by` breaks its rule, or `comment` is too long or has control characters. The received value is not echoed. |

The audit log line `run feedback rating recorded` carries `run_id`, `graph`, `rating`, `comment_chars`,
`requested_by` (`operator` | `channel`, the token that asked) and `submitted_by` (who submitted the run). Records past
`retention_days` are deleted by [`aaestro feedback-prune`](modules.md#feedback-collection), not by these routes. Ratings from
a chat channel (`by` starts with `channel:`) come through the same `POST`: see [channels](channels.md#3-what-happens-to-a-message), step 11.
A comment added there is one more rating with the same value and the `comment`. Its `by` is the person who replied, not
the one who rated, so counting raters by `by` also counts people who only commented (`comment_chars` above 0).

### `POST /v1/runs/{run_id}/steer`

Redirects the task a run is executing **without discarding the work done so far**. Cancelling
and resubmitting starts over; a steer adds one instruction to the conversation the agent is
already in.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"text": "Use the 2024 figures, not 2023.", "by": "alice"}' \
  http://127.0.0.1:8700/v1/runs/01jfz6m2h5x8a4b9pe3dq7ysvr/steer
```

| Field | |
|---|---|
| `text` | The instruction. Required, at most 4000 characters. |
| `by` | Who issued it, for the audit trail. Defaults to `operator`; at most 200 printable characters. It is the **caller's claim**, not an authenticated identity — the control plane token does not tell people apart. |
| `node` | The node to steer. Omit it to steer the node running right now. A node name must be a well-formed identifier (printable, at most 128 characters, no surrounding spaces) or the steer is `400` (`VAL_002`). |

`202` — the instruction is **queued, not applied**:

```json
{"run_id": "01jfz6m2h5x8a4b9pe3dq7ysvr", "node": "researcher", "task_id": "…",
 "agent": "researcher", "steer_id": "…", "status": "queued"}
```

`steer_id` is issued by the control plane (and not stored there). Follow what became of the
instruction with `GET /v1/agents/{agent}/steers/{steer_id}`
([below](#get-v1agentsnamesteersid)). The same `steer_id` is in the runtime's `steer forwarded to agent` log line, and in `run steer refused` when the control plane refuses the request after issuing the id (a request refused before that — malformed body, bad `by` or `node`, unknown run — has no `steer_id` in its line).

**When it takes effect.** The agent adds the instruction at its next *turn boundary* — right
after the tool results of the current turn, as a user turn
(`assistant(tool calls) → tool results → user(steer)`). It never interrupts a model call in
progress, never rewrites a message already sent, and never touches the system prompt (that
would break the task's prompt-cache prefix). Several instructions waiting at the same boundary
become one user turn. Each one is prefixed with `[operator steer]` so the model can tell it
from the task input. On providers where tool results already travel in the `user` role, the
instruction is appended to that same message rather than sent as a second `user` message.
The moment the model returns its final answer (no tool calls) is a turn boundary too: if an
instruction is waiting and the turn limit leaves another turn, the agent keeps that answer as an
assistant turn, adds the instruction as a user turn and calls the model once more. The task's
output — and the stream's single `done` event — is the answer of that last call, not the one it
replaced. The replaced answer's text has already gone out as `token` events, so a stream
consumer takes the final `done` output as the result. An answer with no text, or only whitespace, is not sent back
to the model; the instruction simply follows the previous turn.

**It may not take effect at all.** If the boundary it waits for has no next model call — the
turn limit was reached — or the task ends before another turn boundary — a model call failed,
the task was cancelled or timed out (a failed tool call does not end the task — it goes back to
the model as an error result) — the instruction is dropped. `queued` is not a promise. The agent
logs a `WARN` (`steer dropped, turn limit reached` or `steer dropped, task ended before the next
turn boundary`, with `agent`, `task_id`, `run_id`, and who issued it) and nothing else happens; check the run's output, and resubmit
if the direction mattered. A stream consumer sees a `steer` event at the moment an
instruction enters the conversation, and none if it was dropped. The event says the
instruction was added — the model reads it on its next call, and that call can still fail.

Refusals:

| Status | Code | When |
|---|---|---|
| `404` | `NF_001` | The run is unknown; or it has no task in flight (finished, or between two nodes); or the named `node` is not running; or the agent has not entered its loop yet (the node was dispatched a moment ago — try again); or the task ended just before the instruction arrived. The `message` says which. |
| `400` | `VAL_002` | The body is malformed or has an unknown key; `text` is empty or longer than 4000 characters; `by` is empty or only whitespace, longer than 200 characters, or contains control characters or a line break; 8 instructions are already waiting on that task; several nodes are running and `node` was omitted (`running` in the details lists them); or the node has more than one task in flight, which a node name cannot tell apart (`task_ids` lists them). |
| `501` | envelope, `GRAPH_001` ([Errors](#errors)) | This control plane does not drive the run (see resume above), or the agent's executor does not support steering — a custom `spec.entrypoint` that does not implement the `intervene` hook. Never answered as `200`. |

**Direct tasks.** A `direct-` run id (from the `x-aaestro-run` header of a [direct
stream](#direct-requests)) is steered the same way. The run store is checked first: a graph run
recorded there (new submissions refuse `direct-…` ids, but a record stored before that check may
still have one) is steered as a graph run. Only an id with no run record is looked up among the direct tasks this
control plane process has in flight, and the instruction goes to the replica that took the task.
`node` is always `null` in the answer; naming a `node` is `404` (`NF_001`) because a direct task has
no node. A finished or unknown `direct-` id is `404` (`NF_001`) as well, and so is a direct task
started through another control plane instance or before a restart (the table lives in process
memory). A steer sent before the agent has answered the control plane's stream request (it tracks
the task before answering) gets the agent's `NF_001` — unlike a cancel it is not held; send it
again only if it got that `NF_001` (a steer that was merely slow may already have been accepted, and
sending it again would put the instruction in twice). If the run store cannot be read, a `direct-` id is not handed to the direct table either —
it fails with the store's error (`STOR_003`), because the control plane cannot tell whether it is a
graph run (fail closed).

What cannot be steered: only the LLM tool loop has turn boundaries, and a task an agent
delegated to a peer over A2A is not addressable through a run — steer the node that delegated, or
name the peer's task with [`POST /v1/agents/{name}/steer`](#post-v1agentsnamesteer).
Refused instructions are logged by the control plane too (`run steer refused`), with who tried.
The control plane checks `by` (with the agent's rule), `node`, and the run id of a direct task (with
the identifier rule) before it logs or forwards anything. A malformed value is refused with `400`
(`VAL_002`) there — before the `404` for an unknown or finished `direct-` id and before a `501` —
never reaches the agent, and its log line carries the reason but not the value (`details` names the
field for `node` and `run_id`). The instruction text is not written to logs (only its length); the `steer` event
on the task stream carries it.

#### Agent-side task table and steer records

Below the control plane, the agent's own Control API (runtime token only — the same
authentication, identifier checks and 4 MiB body limit as its other routes) has three routes
for addressing a running task by reference and following what became of an instruction. The
runtime asks every replica for them (below), and the control plane exposes them as the
[agent task and steer routes](#agent-task-and-steer-routes) that follow this section.

| Agent route | |
|---|---|
| `GET /v1/tasks` | `{"tasks": [TaskProgress]}` — every task running on this replica: graph nodes, direct tasks and tasks received from a peer over A2A. |
| `POST /v1/tasks/{ref}/steer` | Body `{"text", "by", "id"}` (`id` is optional — without it the instruction is accepted, `202`, but no record is kept, so `GET /v1/steers/{id}` cannot show its outcome); `202` `{"status": "queued"}`. `404` (`NF_001`) for an unknown `ref`; `400` (`VAL_002`) for the usual steer limits, a malformed `ref` or `id`, or an `id` already used (`details`: `field: id`, `reason: duplicate`); `501` (`unsupported`) from an executor that does not steer. |
| `GET /v1/steers/{id}` | A `SteerRecord`. `404` (`NF_001`) for an unknown id. |
| `POST /v1/steer/{task_id}` | Unchanged, but takes an optional `id`; with it the agent keeps the same record. |

`TaskProgress` fields: `ref`, `task_id`, `source` (`graph`, `direct` or `peer` — `peer` when the
task has a caller, `direct` when the run id starts with `direct-`, otherwise `graph`),
`a2a_caller`, `run_id`, `node_id`, `graph`, `started_at`, `turn` (0-based, the same number a
`steer` event carries), `max_turns`, `phase` (`waiting`, `model`, `tools` or `null`),
`last_tool` (the name only, never the arguments), `steerable`, `unsteerable` (why not:
`executor_unsupported`, `decision_task`, `turn_limit`, `queue_full` or `not_started`),
`pending_steers`, `compactions` (integer, default 0 — the conversation-compaction steps applied to the
conversation in this execution, `clear` and `summarize` counted separately, failed steps not counted —
the same basis as the `compaction` stream event) and `last_compaction` (`null` if none — `{stage, trigger,
turn, tokens_before, tokens_after}`, tokens are estimates). Numbers and closed vocabulary only — no
conversation text, summary or error message. They exist for running tasks only: a finished task's
compaction is not kept in the run timeline or `TaskResult` (logs and the metric keep it). Callers that
do not read the stream (graph nodes, the CLI, the Web UI) see compaction here. Upgrade order: no
constraint — an old control plane drops the two fields (compaction is simply not shown), and an old agentd's
answer is accepted by a new control plane with the defaults (0 · `null`). To see compaction, upgrade the
control plane and the agentd (rebuild custom images on the new base).

`ref` is an opaque value the agent issues for each execution. It is not an authorization
boundary — it is only reachable behind the runtime token. A task received from a peer cannot be
named by `task_id` alone (its key is the caller and the `task_id`), so it is addressed by `ref`;
an instruction sent by `ref` goes to that execution's queue and never to a Control task that
happens to share the `task_id`. If the same key runs twice at once, the execution that started
first keeps the queue, as for any steer. This is the one place a task an agent delegated
to a peer can be addressed; the control plane reaches it through `POST /v1/agents/{name}/steer`
with `task` set to the `ref`.

`SteerRecord` fields: `steer_id`, `task_id`, `ref`, `state` (`queued`, `applied` or
`dropped`), `turn` (when applied — the turn the executor added it at), `reason` (when dropped:
`task_ended` or `turn_limit`), `text_chars`, `queued_at` and `resolved_at`. The text is never in
the record. The default executor records `turn_limit` when the instruction waits at a boundary
with no next model call (the final answer or the tool results of the last allowed turn).
Whatever is still `queued` when the task ends becomes `dropped` (`task_ended`) — the default
and custom executors share the same tracking in the agent.

`steerable` and `unsteerable` are information, not enforced conditions. A `ref` whose task is still
waiting for a slot (`not_started`) has no executor queue yet, so a steer to it is `404`
(`NF_001`). An instruction sent to an execution at `turn_limit` is accepted (`202`) but not
applied: the default executor records it `dropped` (`turn_limit`) — or `dropped` (`task_ended`)
if that last model call fails, is cancelled or times out — and a custom executor records it
`dropped` (`task_ended`) when the task ends unless it reports otherwise through `intervene`. If the same key runs twice
at once, the record's `ref` is the one you sent, while the execution that actually applies the
instruction may be the one that started first.

A custom executor (`spec.entrypoint`) receives steers through the optional
`BaseAgent.intervene(key, intervention)` hook (#940). When the executor has no `steer` method and
overrides the hook (an executor that does not subclass `BaseAgent` only needs the method), both
steer routes hand the instruction to it. An executor that implements `steer` itself must accept the keywords
`steer_id`, `on_applied` and `on_dropped` (plus `caller` for an A2A task) — the control plane routes always send an
intervention id, so agentd passes them (`**kwargs` works); otherwise use the `intervene` hook. A `steer(task_id, text, *, by)`
that takes nothing else fails with `TypeError`; no compatibility branch is kept. Before handing an instruction to the hook, the agent checks that the key is running
(`404` `NF_001` otherwise, without asking the executor) and applies the same limits as the default
executor (`400` `VAL_002`, same messages and `details`). An `AaestroError` raised by the hook is
returned as is and the instruction is not recorded. `Intervention` carries `text`, `by` and
`steer_id` (its `repr` leaves the text out); the executor calls `intervention.applied(turn)` when
the instruction enters its conversation and `intervention.dropped(reason)` when it cannot — only
the first call counts. An instruction it never reports becomes `dropped` (`task_ended`) once every
execution of that key has ended. Unreported instructions count toward the pending limit and
`pending_steers` — the agent's own count, even when the executor also reports `progress()`. An
execution still waiting for a slot behaves as on the default path: it is reported `not_started`
and is never handed to the hook (`404` `NF_001` for its `ref`, and for a `task_id` none of whose
executions has started). If the same key runs twice at once, the executor must apply the
instruction to the execution that started first (as any steer) — the agent keeps the record
`queued` until every execution of that key has ended. The hook path logs what the default executor
logs, without the text: `steer queued` (with `run_id` and `pending`), then once per outcome
`steer applied`, `steer dropped, turn limit reached` or `steer dropped, task ended before the next
turn boundary` (with `steer_ids`, empty for an instruction without an id). `steer queued` is written
before the hook is called; if the hook raises, the outcome is a warning `steer refused by executor`
(with `error_code`, or `exception_type` for an exception that is not an `AaestroError`). An executor that keeps
`BaseAgent`'s default hook, and the echo executor, still answer `501`.

The agent holds the records; the control plane does not store them (the caller issues the id).
Resolved records (`applied`, `dropped`) are kept first-in-first-out up to
`MAX_STEER_RECORDS` (256), and are gone when the container restarts — they are not an audit
trail (the logs are: `steer queued` carries `steer_id`; `steer applied`,
`steer dropped, turn limit reached` and `steer dropped, task ended before the next turn
boundary` carry `steer_ids`). A `steer` event on
a task stream now carries the `steer_id` of the instruction it reports.

The runtime (`runtime/tasks.py` `ReplicaTasks`, #936) asks every live replica of an agent at once,
with a short per-replica limit (`REPLICA_QUERY_TIMEOUT_S`, 3 seconds). It picks the deployment the
same way direct requests do: with several deployments and none named it is `RT_010`
(`details.deployments`), an agent with no live replica (or none in the named deployment) is
`NF_001`, and replicas left `Stopped` after a failed removal are not asked — an agent with only
`Stopped` replicas left is `NF_001` too. One replica's failure does not fail the fan-out query —
the steer post that follows it does propagate its failure (a `500` is `RT_002`):

- **List** returns `tasks` (each `TaskProgress` plus `deployment_id` and `replica`), `unreachable`
  and `agentd_outdated` (each `{deployment_id, replica, error_code}` — the code only, no value).
  A body whose identifiers break the identifier rules (or, for a `ref` / steer id the runtime sends
  back in a path, do not route as one segment) is an unparseable body (`RT_002`, field name only).
  No answer in time, a transport failure, an unparseable body or any other refusal (`401`,
  `403`, `5xx`, an unexpected error) is `unreachable`; a codeless `404` (an agentd older than
  these routes) is `agentd_outdated` — so is a `404` whose body exceeds the refusal body limit
  (`CONTROL_REFUSAL_BODY_MAX_BYTES`), since it is not read.
- **Steer** finds the replica whose list has the `ref` and posts only to it — no retry. It returns
  `task_id`, `deployment_id`, `replica` and `supported` (`false` for an executor without steer,
  `501`). No replica that answered has the `ref`: `NF_001` with the counts of unreachable and
  outdated replicas in `details`. A duplicate id stays a distinct `VAL_002`
  (`details` `{field: id, reason: duplicate}`, fixed wording). The log line `steer forwarded to
  agent` carries `agent`, `task_id`, `deployment_id`, `replica`, `steer_id`, `steered_by`,
  `text_chars` and `supported` — never the text. `by` is checked with the control plane's issuer
  rule before the post (`VAL_002`, `details` `{field: by, reason}`), and an agent-reported `task_id`
  that fails the identifier rules is left out of the log and returned as `null`.
- **Record** returns the first record found with its `deployment_id` and `replica`. When it is
  missing on the replicas that answered but some did not, `record` is `null` with the
  `unreachable` / `agentd_outdated` lists — unknown, not absent. Only when every replica answered
  and none has it is it `NF_001`.

`ref` and steer id are checked with the identifier rules before any replica is asked (`VAL_002`,
the field and reason only). A path id must route as one segment — `.`, `..` and any value with
`/` are refused (`reason: not_a_segment`): HTTP clients fold dot segments and the agent decodes
`%2F` before routing. Every Control API path id (`cancel`, `steer`, `tasks/{ref}/steer`,
`steers/{id}`) and the steer id sent in a body (read back by path) are checked before sending.

### Agent task and steer routes

Four routes address a running task by **agent** instead of by run. They reach tasks a run steer
cannot — direct tasks started elsewhere, and tasks an agent received from a peer over A2A. Only the
operator token reaches them: an agent identity token, an A2A credential or a channel token is
refused. They exist only when `orchestrator.deployment_store` is set, like the direct request
routes (otherwise `404`). `?deployment=` follows the [direct request](#direct-requests) rule: an
agent that several deployments run needs it (`409` `RT_010` without it), and a deployment that does
not run the agent is `404` (`NF_001`). The per-task and per-record fields are the agent-side
`TaskProgress` and `SteerRecord` above.

| Route | |
|---|---|
| `GET /v1/agents/{name}/tasks?deployment=` | `{"agent", "tasks", "unreachable", "agentd_outdated"}`. Each task is a `TaskProgress` plus `deployment_id` and `replica`. `unreachable` lists replicas that did not answer, `agentd_outdated` those whose agentd does not know this route (`{deployment_id, replica, error_code}` each) — so "no tasks" and "could not ask" stay apart. |
| `GET /v1/tasks` | Asks every deployed (deployment, agent) pair and merges the answers flat: `tasks`, `unreachable` and `agentd_outdated` entries each gain `agent`. A pair that could not be asked at all is in `skipped: [{agent, deployment_id, error_code}]`. An agent run by several deployments is asked once per deployment, not `409`. |
| `POST /v1/agents/{name}/steer?deployment=` | Queues an instruction for one task. |
| `GET /v1/agents/{name}/steers/{id}?deployment=` | What became of an instruction. |

#### `POST /v1/agents/{name}/steer`

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"text": "Use the 2024 figures.", "by": "alice", "task": "<ref>"}' \
  "http://127.0.0.1:8700/v1/agents/01mahhb0eaer0t736vv14ktctf/steer?deployment=<id>"
```

Body `{"text", "by"?, "task"?}` — `text` and `by` follow the run steer limits; `task` is the `ref`
the agent issued (see `GET /v1/agents/{name}/tasks`). An unknown key is `400`. Without `task` the
instruction goes to the only task in flight, and only if every replica answered; there is no way to
steer all tasks at once.

`202` — queued, **not applied**:

```json
{"steer_id": "…", "agent": "researcher", "deployment_id": "…", "replica": 0,
 "ref": "…", "task_id": "…", "status": "queued"}
```

| Status | Code | When |
|---|---|---|
| `404` | `NF_001` | `task` was omitted and no task is running; `task` names no task on any replica; or the task is still waiting for a slot. |
| `400` | `VAL_002` | The body is malformed or has an unknown key, or `text` / `by` / `task` break their limits. Also when `task` was omitted and the target is not unique: `details.reason` is `ambiguous` (several tasks) or `replicas_unanswered` (some replica did not answer — whatever number of tasks is visible). Both carry `details.tasks` (per task `ref`, `task_id`, `source`, `run_id`, `node_id`, `a2a_caller`, `deployment_id`, `replica` — never the instruction), and `details.unreachable` and `details.agentd_outdated` as counts. |
| `409` | `RT_010` | Several deployments run the agent and `?deployment=` is missing. |
| `501` | `{"status": "unsupported"}` | The task's executor does not steer. |

The control plane issues `steer_id` and does not store it; the agent holds the record, and it is
gone when the container restarts. Each request is logged: `agent steer queued` (INFO) or
`agent steer refused` (WARN) with `agent`, `deployment_id`, `replica`, `ref`, `task_id`,
`steer_id`, `steered_by` and `text_chars` — never the instruction text, and refused requests too
(only the fields that passed validation).

#### `GET /v1/agents/{name}/steers/{id}`

`{"agent", "record", "deployment_id", "replica", "unreachable", "agentd_outdated"}`, where `record`
is a `SteerRecord` (`queued`, `applied` or `dropped`). `404` (`NF_001`) only when every replica
answered and none has it. If some replica did not answer and the record was not found, the answer is
`200` with `record: null` — "unknown", not "absent" — and `unreachable` / `agentd_outdated` say who
did not answer.

### `POST /v1/runs/{run_id}/cancel`

Cancels a [direct task](#direct-requests) that is running right now. There is no body — a body
that is sent is ignored: its content is not checked (a repeated key, deep nesting or broken JSON
does not stop the cancel), only the 1 MiB body limit applies (`413` `VAL_002`).

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8700/v1/runs/direct-5f0c…/cancel
```

The answer is `202` — **the cancel was sent, not applied**:

```json
{"run_id": "direct-5f0c…", "task_id": "…", "agent": "researcher", "status": "cancel_requested"}
```

The result comes from the original call: a cancelled `invoke` answers `200` with
`"status": "canceled"`, and a cancelled `stream` ends with one `done` event whose `status` is
`canceled`. A task that ends before the cancel lands keeps its own result (`completed`). The run
store is checked first, as for steer: only an id with no run record and the `direct-` prefix is
looked up among the direct tasks this control plane process has in flight, and the cancel goes to
the replica that took the task (it is not routed again). The task stays in that table until its
`invoke` or `stream` ends; a stream is in the table **before** its id goes out in the headers, and
leaves it when the response ends, even if the client leaves before the body starts.

If the run store cannot be read, a `direct-` id is not handed to the direct table either — it fails
with the store's error (`STOR_003`), because the control plane cannot tell whether it is a graph run
(fail closed).

The agent tracks a stream task before it answers the stream request (before its response headers),
so a cancel only misses it while the control plane's stream request has not been answered yet. A
cancel in that window gets the agent's `404`; the control plane then **holds** the cancel and still
answers `202`. If the stream request has not been sent yet, it is not sent — the stream ends with one
`done` event, `status: canceled`. Otherwise the held cancel is sent again as soon as the agent
answers the stream request — or right away, if that answer came while the cancel was waiting for
its `404` (the agent handled the cancel before the stream request) — and again on each later event
while the agent still answers `404`; in that last case the cancel lands only with the next event. The
hold lives as long as the task. A cancel that reaches a task the agent has already finished while
the control plane is still relaying its last event is held the same way and answered `202`; the task
keeps its own result (`completed`). If sending a held cancel again fails in another way (timeout,
connection), the hold is dropped with one `held cancel not delivered` warning — whether the cancel
took effect is unknown (the agent may have accepted it before the failure), so judge by the stream's
final result. A synchronous `invoke` does not hold: the agent's `404` there is `NF_001`.

| Status | Code | When |
|---|---|---|
| `404` | `NF_001` | The `direct-` id is unknown or the task already ended (also when the agent answers `404` for an `invoke` task — a `stream` task holds the cancel instead, see above); the direct routes are not mounted; or the task was started through another control plane instance or before a restart. The message is `direct task is not in flight`. A run id with no record and no `direct-` prefix is `unknown run`. |
| `400` | `VAL_002` | The `direct-` run id is malformed (identifier rule) — checked after the run store lookup and before the direct table is searched; the log line and `details` name the field and the reason, never the value. |
| `501` | envelope, `GRAPH_001` ([Errors](#errors)) | The id is a graph run. Cancelling a graph run is not supported — drain it ([`POST /v1/runs/{id}/drain`](#post-v1runsrun_iddrain)). |
| per [Errors](#errors) | `NET_001` · `NET_002` · `RT_002` | The replica could not be reached, the cancel request timed out (retryable), or the agent refused it in another way. |

The control plane logs `cancel forwarded to agent` (`agent`, `graph="direct"`, `run_id`,
`task_id`) and refusals as `run cancel refused` (`graph`, `error_code`, and `run_id` only once it
passed the identifier rule).

### Tool results on the task stream

A `tool_result` event carries the tool's result converted to JSON the same way the model reads it (a string stays a string; other values go through one JSON serialization, with anything that is not a JSON type written as its `str()`). An MCP result keeps its `{"content", "is_error"}` shape so a consumer can see a tool-reported error. Numbers JSON cannot carry (`NaN`, `±inf`) are `null` in the event while the model's text keeps them. A result over `MAX_TOOL_RESULT_CHARS` (20000 characters) is cut: its event value is then the neutralized, cut string (with the `(truncated: …)` suffix), not the original object; an MCP result keeps `{"content": <that string>, "is_error"}`. Results under the limit keep their original value. If an event still cannot be serialized, the stream does not break: the event is replaced by kind: a `tool_result` is sent with no `result` and an `error` (`MCP_003` for an MCP tool, otherwise `SKILL_001`; `tool result not serializable: <tool>`); a `tool_call` is sent with empty `arguments`; a `done` or `error` is replaced by one `error` event (`INTERNAL_001`) that ends the stream; any other event (such as `token` or `steer`) is skipped with a `WARN`. Only the terminal replacement reports a failure, so a stream never says the task failed and then keeps going.

A `compaction` event reports a conversation-compaction step that the default loop applied ([Conversation compaction](modules.md#conversation-compaction-context)): `stage` (`clear` or `summarize`), `trigger` (`threshold` or `overflow`), `turn`, `tokens_before` and `tokens_after` (estimates), `cleared` (tool results cleared) and `folded_messages`. It carries no conversation text, summary or error message. Only a step that succeeded is reported — failed or skipped steps appear in logs and the metric only. A threshold step is reported at the turn boundary before that turn's model call (where `steer` events appear); an overflow recovery step after that turn's call succeeded, before its output. None follows the terminal event. Only a direct stream (`POST /v1/agents/{name}/stream`, agentd `/v1/stream`) shows it: graph node tasks, A2A-received tasks, `agent-invoke` (synchronous) and the Web UI Run tab (polls `GET /v1/tasks`) do not use the stream — they see it in the running-task table (`compactions` · `last_compaction` of `TaskProgress`, running tasks only).

## Direct requests

Any deployed agent also takes a single task outside every graph run — one question, or one
streamed conversation turn (02 Direct Requests). The control plane issues the ids, picks a ready
replica and calls that agent's Control API. Nothing is written to the run store or a
checkpointer: a direct task reads and writes no graph run's state, and does not count against
`orchestrator.max_concurrent_runs`. It shares the agent's own task slots
(`max_concurrent_tasks`) with graph tasks.

The agent's Control API caps the request body of every authenticated route at 4 MiB
(`AGENTD_BODY_MAX_BYTES`, #774), measured on the JSON body. That is not the unit of the
promptset render's transfer cap for a task input (`RENDER_INPUT_MAX_BYTES`, about 4 MB of
serialized data): JSON escaping can make a body up to 6 times larger than the data it carries. A
graph node's input comes from graph state, which has no size cap, so it can be larger than the
control plane's own 1 MiB body cap. The cap is checked after the token check (no token, `401`); an
oversized body is handled as in [Errors](#errors). A request cut off while its body is read gets
`400` (`VAL_002`).

### `POST /v1/agents/{name}/invoke`, `POST /v1/agents/{name}/stream`

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"input": {"query": "What changed in 2024?"}, "config": {"max_turns": 5}}' \
  http://127.0.0.1:8700/v1/agents/01mahhb0eaer0t736vv14ktctf/invoke
```

| Field | |
|---|---|
| `input` | The task input — the variables of the agent's `default` template. Required. |
| `config.timeout_s` | Task timeout in seconds, a positive number. Defaults to 300. |
| `config.max_turns` | Turn limit, a positive integer. Defaults to 20. |
| `config.locale` | Promptset locale. |

`?deployment=<id>` is an optional query parameter on both routes: the deployment whose replica takes
the task. Leave it out when only one deployment runs the agent. When two or more do, the request is
refused (`RT_010`, below) until it names one. It is a query parameter, not a body field, so the body
rule below is unchanged.

Any other key — `task_id`, `run_id`, `node_id`, `trace`, `caller`, a model or tool timeout — is
`400` (`VAL_002`). The agent receives a task whose `run_id` is `direct-<ulid>`, whose `task_id` is
a fresh UUID, with `node_id` `null` (so the promptset's `default` template renders) and no graph in
its trace (agent metrics label it `graph="direct"`). The agent's own failures — a missing
`default` template, a model error — come back as a `failed` result, not as an HTTP error.

`invoke` answers `200` when the task ends, with the task result plus the issued ids:

```json
{"run_id": "direct-5f0c…", "agent": "researcher", "task_id": "…", "status": "completed",
 "output": {"…": "…"}, "usage": {"input_tokens": 812, "output_tokens": 140}, "error": null,
 "completed_at": "…"}
```

`stream` answers `200` with `text/event-stream` — the agent's task events relayed one per
`data: <json>` frame, with `task_id` set to the issued one. The ids arrive **before** the body, in
the response headers `x-aaestro-run` and `x-aaestro-task`; use the run id to
[steer](#post-v1runsrun_idsteer) the task while it runs. A synchronous `invoke` cannot be steered
mid-flight — its caller learns the ids only from the answer. A failure after the headers went out
(the agent refused or became unreachable) ends the stream with one `error` event carrying the
error payload; it is not a status code. The stream always ends with exactly one terminal event
(`done` or `error`): nothing the agent sends after its first terminal event is relayed, and an agent
event outside the contract (an unparseable frame, an unknown event type) or an agent stream that
stops without a terminal event ends it with one `error` event (`RT_002`). For an event outside the
contract, `details.cause` names only the exception kind — never the agent's text; for a stream that
stopped without a terminal event, `details` is empty. `TaskResult` (and the `done` / `error` stream events) may carry an optional `signals` summary
(`tool_failures`: error code → count, `model_switches`: provider and name only; #1093) — absent or null is accepted, one
over its shape or caps is `RT_002` without the received value. An `invoke` answer outside the `TaskResult`
contract is the same `RT_002` with `details.cause`, as an HTTP error. The runtime reads an agent's `invoke`
`2xx` body only up to `CONTROL_RESPONSE_BODY_MAX_BYTES` (4 MiB, the same value as the agentd request body cap): a
declared `Content-Length` over it is not read, otherwise reading stops at the chunk that crosses it (`kind: body`).
A `stream` ignores the declared length and checks each frame (one SSE line) against the same cap, stopping at the
chunk that crosses it (`kind: frame`); the stream's total length is bounded by the task timeout. Either way the answer
is a non-retryable `RT_002` (`details`: `kind`, `size_bytes`, `limit` — no received value; #1221). A failure while closing the
connection to the agent does not change a result already received — it is logged as a `WARN`
(`direct task upstream close failed`). A client that disconnects ends the relay and closes the
connection to the agent.

Refusals:

| Status | Code | When |
|---|---|---|
| `400` | `VAL_002` | The body is malformed or has an unknown key, a `config` value is out of range, or `name` is not a valid agent name. |
| `404` | `NF_001` | The agent is not deployed here (unknown to the catalog, or not part of any deployment), or `?deployment=` names a deployment that does not run it. |
| `409` | `RT_010` | More than one deployment runs the agent and the request names none. `details.deployments` lists them; send `?deployment=<id>` (CLI: `--deployment`). With one deployment the selector is optional. |
| `503` | `RT_009` | The agent is deployed but no replica is ready (retryable). |
| `400` | `VAL_001` · `VAL_002` | `invoke` only: the agent's Control API rejected the body (restored from a closed set; the wording is the runtime's, not the agent's). |
| per [Errors](#errors) | `RT_002` · `NET_*` | `invoke` only: the agent's Control API refused in any other way or could not be reached. A refusal body over 16 KiB is never restored and stays `RT_002`. On `stream` this is the closing `error` event. |

Only the operator token reaches these routes — not an agent identity, not the enforcement point
token. A direct task in flight is cancelled with
[`POST /v1/runs/{run_id}/cancel`](#post-v1runsrun_idcancel); only a `stream` caller can do that
mid-flight, because an `invoke` caller learns the run id only from the answer. The CLI equivalent
of `invoke` is `aaestro agent-invoke`. The control plane logs
`direct task completed` with `graph="direct"`, `run_id`, `task_id`, `agent`, `status`, the token
counts and `duration_ms` — never the input or output.

## Access registry

Permissions that change while agents run are decided **outside the agent's container, per
request** — an agent may hold every permission inside its own container, so a check there is
a convenience, not a boundary. The registry is where those decisions are made; the enforcement
points (Memory Service, egress proxy, a callee's A2A server) ask it and cache the answer.

The surface opens when `orchestrator.access_store` is set:

```yaml
orchestrator:
  access_store: ./var/access.db          # identities, grants, revocations — survives restarts
  access_enforcer_token: ${ENFORCER}     # must differ from control_token
  access_agent_url: http://control-plane:8700   # the control plane as agent containers reach it
  access_stewards: [01mahhb0e6ky6d72f9t5p2frj1]    # the only agents that may grant
```

Binding a non-loopback address with `access_store` but no `access_enforcer_token` refuses to
start (`CFG_001`), for the same reason the control token is required there. `access_store`
without `access_agent_url` also refuses to start (`CFG_001`): agents need it to prove who they
are on A2A calls, and without it they would fall back to a signing key every agent in the graph
holds.

**Without the registry, A2A runs in token mode — development or a single trust domain only.** The
deployment hands every agent in the graph one shared signing key, so any of them can mint a token in
another agent's name. A graph with a connection whose caller and callee are both agent nodes
therefore deploys without the registry only when the control plane runs with
`AAESTRO_ALLOW_A2A_TOKEN_MODE=1`; otherwise the deployment is refused before any container starts
(`CFG_001`, `details.setting` names the variable). With the opt-in the deployment proceeds as
before, logs a warning that token mode does not stop peer impersonation, and passes the opt-in to
its agents. agentd checks the same variable at startup: an A2A signing key without the registry and
without the opt-in refuses to start (`CFG_001`). The opt-in is passed only while the control plane
itself has it — a deployment reattached by a control plane without the registry and without the
opt-in (for example one deployed in registry mode) gets the signing key but not the opt-in, so its
next container restart is refused; the control plane logs a warning naming the graph and agent.
Values other than `1`, `true`, `0` and `false` are refused. Registry mode needs no opt-in.
`AAESTRO_*` names belong to the framework and cannot be listed in a manifest's
`spec.runtime.env_allowlist` (the manifest is refused) — otherwise the control plane's own signing
key or opt-in could reach an agent through the allowlist.

**Agents present credentials over this URL.** Plain `http` is for the private network that only
agents and framework services share — the same trust boundary as the Agent Control API and the
Memory Service. When agent traffic crosses hosts or any network you do not control, terminate TLS
in front of the control plane and use `https`. The URL must be `http(s)://host[:port]` with nothing
else — credentials, paths and queries in it are refused (`CFG_001`).

**Enforcement is being rolled out point by point.** Memory, A2A calls and egress through the proxy
are enforced today — the Memory Service in registry mode, each callee's A2A server and the egress
proxy ask for every request (see [Memory enforcement](#memory-enforcement),
[A2A enforcement](#a2a-enforcement) and [Egress enforcement](#egress-enforcement)). With the proxy
on, agents sit on a network with no external route, so the proxy is the only way out, and remote MCP
tools are decided one by one (see [Remote MCP tools](#remote-mcp-tools)).

### Three callers, three credentials

One token for everyone would hand the enforcement points operator powers, and the permission
agent the ability to read every decision. So each audience authenticates as itself:

| Caller | Credential | Routes |
|---|---|---|
| Operator | control plane token | read records, revoke, lift |
| Permission agent | **its own agent identity** | grant |
| Any agent (A2A) | **its own agent identity** | call tickets, verify a received ticket, change feed |
| Enforcement point | `access_enforcer_token` | decide, identities, change feed |

### Agent identity

Every deployment issues one identity per agent and injects it as
`AAESTRO_ACCESS_CREDENTIAL`. The registry stores only its SHA-256 hash; the value appears in no
API response. Identities survive control plane restarts, are re-injected when supervision
replaces a container, and stop working the moment the deployment is torn down or rolled back.
An agent refuses to start (`CFG_001`, naming only the setting) with an identity a request header cannot
carry — a character outside latin-1, a control character, or leading or trailing whitespace.

The same rule holds for every credential a framework process sends in a request header: the memory
token, a model provider key, a direct MCP server's `auth.token_env`, the embedding and curation keys,
the operator and channel tokens and the channels' platform tokens. One that cannot be sent is refused
when the process starts (for the CLI, when the command starts), naming only the setting; one that is
accepted goes out as its latin-1 bytes. A Telegram bot token is the exception: it is held to the same
startup rule, but it travels percent-encoded in the URL path, not in a header.

### How a request is decided

In order, first match wins:

1. an active operator **revocation** covering the request → `deny`
2. the agent's **declaration** allows it → `allow`, `decided_by: "declaration"`
3. an active **grant** covering it → `allow`, `decided_by: <permission agent>`
4. otherwise → `deny`, `decided_by: "default"`

A revocation therefore beats both the declaration and any grant. For memory, revoking with
`mode: "rw"` removes writing only — reading stays.

Step 2 counts only for a resource kind whose enforcement point is in place — today, all six:
`memory`, `a2a`, `egress`, `mcp_tool`, `model` and `decision`. For `a2a` the declaration is the `connections` of the graph
the caller is **currently deployed in**; a graph on disk that is not deployed grants nothing. For
`egress` it is the manifest's `runtime.egress` and any external MCP server's host — by the ASCII name that is
resolved and connected to, so `https://한글.example` is decided as `xn--bj0bj06e.example` and a full-width
`https://ｅvil.example` as `evil.example` (#1249); a host the resolver reads as an address is decided by its
standard form, `https://1572395042` as `93.184.216.34` (#1312). For `model` (the
provider name — `anthropic`, `openai-compat`) it is the providers in the manifest's `spec.model`,
fallbacks included; `runtime.egress` never declares one (#399). For `decision` (the decision provider
name from the configuration's `decision.providers` — `jev`) it is the manifest's
`spec.decision.provider` only; `runtime.egress` never declares one (#740). For `mcp_tool` (`server/tool`) it is every tool of a remote server the manifest
declares, or only its `allowed_tools` when those are listed.
Each kind's declaration check is wired together with the enforcement point that uses it, so the
declaration and its enforcement cannot drift apart. Until then, a declaration contributes
nothing for that kind, and a request with no grant is `deny` with `decided_by: "default"`.

Declarations are read on every decision, so a change takes effect without a restart. The
registry watches the agent manifests, group files and graph files (a graph's `connections` are
the A2A declarations, so revoking a connection is seen at once) and moves its version when one changes,
which makes enforcement points drop cached decisions. It also moves the version once when it
starts, because it cannot know what changed while it was down.

### Expansion ceilings

A permission agent can widen an agent's permissions only inside the **ceiling** the operator
declared for that agent's group or for `global`. The registry enforces it; the permission
agent's judgement is not the limit, because the request it acts on is untrusted input.

```yaml
# groups/research.yaml
spec:
  access:
    ceiling:
      max_ttl_s: 3600                                   # every grant expires, at most this late
      memory:
        - {space: "group:research:knowledge", mode: ro}
      egress: [api.search.example.com]
      mcp_tool: []
      a2a: []
```

A group without a ceiling gets no expansion. When the group's ceiling and `global` both
cover a request, the smaller `max_ttl_s` applies. Memory spaces must be explicit persistent
space ids (`local|group|global:<owner>:<alias>`), and no target may be blank or contain a
wildcard. Changing a ceiling is a declaration change; a permission agent cannot change its own.

### `POST /v1/access/grants` — permission agent

```bash
curl -X POST -H "Authorization: Bearer $AAESTRO_ACCESS_CREDENTIAL" \
  -H 'content-type: application/json' \
  -d '{"agent": "researcher", "kind": "egress", "target": "api.search.example.com",
       "ttl_s": 600, "reason": "fetch sources for run r-12", "requested_by": "researcher"}' \
  http://127.0.0.1:8700/v1/access/grants
```

`kind` is `memory`, `egress`, `mcp_tool`, `a2a`, `model` or `decision` (operators may revoke `model`
and `decision`; no ceiling lists them, so a permission agent's grant of either is always
`403 ACC_003`); `mode` (`ro`/`rw`) is required for memory
and must be absent otherwise. A mode that does not fit the kind is `400` (`VAL_002`) on every
access route, including revocations and decisions. `201` returns the record (for an operator
agent as the target; for a user agent see [below](#grants-to-a-user-agent-wait-for-approval)):

```json
{
  "rule_id": "rule-7c1e0a9b2d3f4e5a", "agent": "researcher", "kind": "egress",
  "target": "api.search.example.com", "mode": null, "effect": "allow",
  "decided_by": "permission-agent", "requested_by": "researcher",
  "reason": "fetch sources for run r-12",
  "created_at": 1789381200.0, "expires_at": 1789381800.0, "lifted_at": null
}
```

A refusal is `403` with `ACC_003`, and it is logged and counted
(`aaestro_access_grants_total{op="refuse"}`). It is refused when the caller is not listed in
`access_stewards`, grants to itself, names a memory permission without a mode, exceeds the
ceiling or its `max_ttl_s`, asks for something an operator revoked — only an operator
undoes a revocation — or names a memory space the target agent cannot call: anything but its own
(`local:<agent>:…`), its group's (`group:<group>:…`) or a global (`global:global:…`) space is refused
even when a ceiling lists it, because the agent has no [reference](#memory-space-references) for it.
Revocations accept any memory target. A caller with no credential of an audience that reaches this route
(unknown, revoked, or the enforcer token) is refused before routing with the `401` of
[Authentication](#authentication); an unknown agent is `404`. A caller that is not a permission agent is refused **before the body is read**, so it
is `ACC_003` whatever it sends, and the refusal is still logged and counted — with
`resource="unknown"`, because the body that names the resource is never read.

#### Grants to a user agent wait for approval

A widening grant whose target is a **user agent** (one an ordinary user owns, #1183) does not take effect
when it passes the ceiling check (`ACC_003` otherwise). It is stored as a pending record
(`effect: "pending"`) and answered with `202` and the same rule shape. A pending record is not read by
any decision. If a live pending record for the same (agent, kind, target, mode) exists, that one is
returned instead of a second. Its `expires_at` is the end of the requested TTL; it can be approved until
the earlier of that and `access.ask_timeout_s`. A grant to an operator agent is unchanged: `201`, allowed
at once. The permission agent's task output then reads `granted: false, pending: true`. An operator
approves with `POST /v1/access/rules/{rule_id}/approve` or refuses with
`DELETE /v1/access/rules/{rule_id}`; pending records show up in `rules` of
the operator view of the agent (below) with `effect: "pending"`. A user agent's `global:` memory spaces are never
granted (`ACC_003` — decisions always refuse them).

### The permission agent

Workers do not call the grant route; they ask the **permission agent** over A2A, and it calls the
route with its own identity. The reference agent is `agents/01mahhb0e6ky6d72f9t5p2frj1`
(`aaestro.access.steward:PermissionAgent`), deployed by `graphs/01mahhb0en79wdega0wggbks4p.yaml`. It decides by
rules only — it never calls the model its manifest declares — so the text of a request cannot talk
it past anything. The ceiling is enforced by the registry either way.

Wiring:

- List it in `orchestrator.access_stewards`. Every agent may call a listed steward: the steward is
  an allowed `a2a` target in every caller's declaration, and when a registry is configured the
  runtime adds each running steward to every agent's peers.
- **Deploy `permissions` before the graphs whose agents will ask.** Agents learn their peers when
  they start; an agent started before the steward was running has no route to it until it is
  redeployed.

The task input is the request itself, or `{"request": "<the same request as a JSON string>"}` —
what `ask_peer` sends:

```json
{"kind": "memory", "target": "global:global:org", "mode": "rw", "ttl_s": 300,
 "reason": "record the findings of run r-12"}
```

Unknown fields are refused, and there is no `agent` field: the grant always goes to the caller the
callee's A2A server verified from its ticket, so an agent cannot ask on another's behalf. A task
with no verified caller — a direct request, a graph node — is refused without asking the registry.
A granted answer is:

```json
{"granted": true, "rule_id": "rule-7c1e0a9b2d3f4e5a", "kind": "memory",
 "target": "global:global:org", "mode": "rw", "expires_at": 1789381500.0}
```

A failure reaches the caller as `A2A_003` with the permission agent's error in
`details.peer_error`:

| `peer_error.code` | When | Retry |
|---|---|---|
| `ACC_003` | the registry refused — its own code is in `details.registry_code` | no |
| `VAL_002` | the request is not a well-formed expansion request | no |
| `ACC_002` | the registry was unreachable | yes |

Repeating a task id returns the first answer instead of recording a second grant; an `ACC_002`
answer is not remembered, so a retry asks again. Stopping the permission agent stops new grants
only — existing grants run to their expiry and operator revocations keep working.

**Addressing a granted memory space.** The grant names a space id; the agent calls the space with a
[reference](#memory-space-references), like a declared one — a grant on `global:global:org` is
`{"space": "global::org"}` in a Memory Service request, and the Memory Service decides it like any
other space. The owner comes from the identity, so only the agent's own, its group's and the global
spaces can be called: a grant on another group's or another agent's space is refused when it is
requested (`ACC_003`).

### `POST /v1/access/decisions` — enforcement point

```json
{"credential": "<the identity presented to the enforcement point>",
 "kind": "egress", "target": "api.search.example.com"}
```

```json
{"agent": "researcher", "decision": "allow", "decided_by": "permission-agent", "version": 42,
 "valid_until": 1789381800.0}
```

`valid_until` is the earliest expiry among the records behind this decision, or `null`.
Expiry does not move the registry version, so an enforcement point must not use a cached
decision past `valid_until` — its own clock tells it when, even while the registry is
unreachable. Memory decisions require `mode`.

`decision` is `allow`, `deny` or `ask` (#1071). `ask` means the target is allowed but an operator
wants a human to approve each call (`POST /v1/access/asks`); a revocation still wins, and a target
that is not allowed stays `deny` whatever the ask says. In enforcing mode only `allow` lets a call through. The egress proxy does not refuse an `ask`: it
holds the call (a remote MCP `tools/call`, the MCP server host's `egress` decision, a CONNECT
destination), records it with `POST /v1/access/pending` and waits for the decision (#1073). Approved: the
call goes to the upstream unchanged. Rejected, expired, or no decision obtainable because the registry is
unreachable while holding: nothing is sent and the answer is `403` `ACC_001`; if the held call cannot be recorded, `503` `ACC_002`.
A single MCP JSON-RPC request with an id (also for a rejected `egress` decision on the MCP server host) is
answered with HTTP `200` and JSON-RPC error `-32001` whose message starts with `ACC_001` (or `ACC_002`) and whose
`error.data` is the typed error object (the fields of `error` in [Errors](#errors), `details` empty), so do not
judge by the HTTP status alone; the `403` / `503` applies to CONNECT and to the HTTP error body that notifications,
batches and GETs get. The message is fixed text plus the operator's reason, if any (`… (reason: …)`). The reason
reaches the model as untrusted tool-failure text only through the single-request JSON-RPC error; a batch or a
notification gets an HTTP error body, which the model does not see. A
record-only egress proxy records an `ask` and lets it through, as it does a denial. An `ask` decision is
cached like a denial.

Limits of holding: the agent-side tool timeout of a remote MCP server behind the proxy is
`max(60 s, access.ask_timeout_s + 30 s)` (agentd gets it as `AAESTRO_ACCESS_ASK_TIMEOUT_S` when the container starts, so raising `access.ask_timeout_s`
does not reach a running or re-attached agent: it keeps the old limit and an approved call can end in `TO_002` —
redeploy the affected agents; lowering it causes no such failure; an agentd image that does not read the key must be rebuilt and redeployed); the task
deadline (`config.timeout_s`, default 300 s) is not raised, so a task whose deadline is shorter than the hold
ends with `TO_001`. Other tools reaching out over CONNECT (skill code making external HTTPS calls) may be cut
by the skill tool timeout or the HTTP client's connect timeout (httpx default 5 s) while held. If the MCP
server host itself is `ask`, every request to it (`initialize`, `tools/list` included) is held. This is an unsupported configuration: the
startup limits are all shorter than the hold (`access.ask_timeout_s`, default 300 s) — deployment ready wait
`orchestrator.deployment_ready_timeout_s` (60 s), health startup grace `runtime.health_check.startup_grace_s` (45 s),
the image healthcheck start-period, the MCP startup limit (15 s) — so startup can end in `MCP_001`, a deployment
rollback, or a restart loop. Put `ask` on a remote MCP server's tools (`mcp_tool`), not on its host. In a batch,
one rejection sends nothing and ends the other waits; their held calls stay in the operator list until
their deadline.

`credential` is 1–512 characters here and in `POST /v1/access/identities` and
`POST /v1/access/runs`. The enforcement points (the egress proxy, the Memory Service) do not ask
the registry about a longer credential — they refuse it like a request with no credential
(407 / 401, #775).

`target` is 1–512 characters with no whitespace (Unicode) or control, format or other category-C
character (C0, DEL, C1, bidi controls, private-use, unassigned; an unpaired surrogate is refused
too) — one rule, `target_is_valid` (`core/identifiers.py`, re-exported by `access.model`), shared by
the registry request models, the expansion request, the ceiling declarations and the enforcement
points. A CONNECT destination or a remote MCP `tools/call` tool name that
breaks it is refused `400` (`VAL_002`) without asking the registry (#790).

A run-scope target (`run:<run_id>:<alias>`, #608) is decided from the run record, not from a
declaration file: it is allowed when the agent was a node of the run's graph at run start and that
graph declared `alias` — `rw` while the run is running or draining, `ro` once it has ended. An
unknown run, a `direct-` run, an agent that is not a node, and an identity deployed for another
graph are denied. A run starting or ending moves the registry version, so a cached decision is
dropped.

An unknown or revoked identity is not an error: it is answered `200` with
`{"agent": null, "decision": "deny", "decided_by": "unknown-identity"}`, so the enforcement
point can cache the refusal like any other answer.

### `POST /v1/access/identities` — enforcement point

```json
{"credential": "<the identity presented to the enforcement point>"}
```

```json
{"agent": "researcher", "deployment_id": "01jfz6k8q3m9v2x7c4t5r8n0wd", "version": 42}
```

An enforcement point that must resolve a name before it can ask for a decision — the Memory
Service turns a space reference into a space id through the agent's identity — first learns who is
asking. An unknown or revoked identity is `200` with `"agent": null` and `"deployment_id": null`,
cacheable like a denial.

`deployment_id` is the deployment that issued the identity, and `sidecars` maps each of the agent's MCP
servers to its sidecar host, read from the deployment store's name table. The egress proxy addresses
the sidecar with `sidecars` and seals MCP sessions to the deployment: a session id opened under one
deployment's identity is refused under another's. If `sidecars` has the key but not the server, the
proxy refuses and logs a warning. An answer without the `sidecars` key is an older registry — the proxy
then computes the pre-hash name from `deployment_id` (`aaestro-<deployment>-<agent>--mcp-<server>`),
and without that key too, the name before deployment ids (`aaestro-<agent>--mcp-<server>`), and logs
it. A `null` `deployment_id` for a live agent is refused. **Upgrade the
control plane (the registry) first**, then the proxy, and do not create or redeploy a deployment with sidecars before the proxy is upgraded: a sidecar the new control plane starts has a hashed name only, which an old proxy (or an old agentd image without the proxy) cannot compute. Rebuild custom images on the new base.

### `POST /v1/access/runs` — enforcement point

```json
{"credential": "<the identity presented to the enforcement point>", "run_id": "run-1"}
```

```json
{"agent": "planner", "node": true, "spaces": {"scratch": "memorysets/run-scratch@0.2.0"},
 "inherited": [{"run_id": "run-0", "alias": "scratch"}], "version": 42}
```

Whether this identity is a node of the run, and the run-scope spaces of that run's snapshot taken
at run start (#608) — the Memory Service builds its run-space candidates from this (#609). It is
not a permission: each space is still decided by `POST /v1/access/decisions`, so a revoked run
space stays refused. An unknown run, a `direct-` run, an agent that is not a node, an identity
deployed for another graph and an unknown or revoked identity are all `200` with `"node": false`
and empty `spaces` (and `"inherited": []`), cacheable like a denial. `run_id` follows the
identifier rule (`VAL_002`).

`inherited` is only for a node of a forked run that used `inherit_run_memory`: one entry per inherited
space, the original run and alias. The Memory Service offers it as `run:<original run>:<alias>` —
decided like any space but read-only (a write request is asked as `ro`, and a write is `MEM_001`).
It is `[]` otherwise.

### `GET /v1/access/changes?after=<version>&wait_s=<seconds>` — enforcement point or agent

Long-poll. Answers `{"version": N}` as soon as the registry version moves past `after`, or when
`wait_s` (at most 30) passes. Every grant, revocation, ask and lift moves the version, and so does
tearing down a deployment (its identities stop working); an enforcement point drops its cache
when it sees a new one. The bearer is `access_enforcer_token` or a live agent identity — a callee
follows the feed to drop cached A2A decisions, and the feed carries only version numbers.

### `GET /v1/access/agents/{name}` — operator

Everything the operator needs to narrow one agent's permissions, in one answer — this is what the
[permissions tab](ui.md) shows:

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

- `rules` — every record, active, expired and lifted. Records are never deleted, so this is the
  history of who decided what and why. `requested_by` is empty for an operator's revocation; a grant
  carries the agent that asked. A record with `effect: "pending"` also carries `approve_until` (epoch
  seconds, the same value as in `GET /v1/access/pending-grants`); past it the grant is no longer approvable.
- `declared` — what the declarations give the agent today, for each kind whose enforcement point is
  in place. It is built from the same declarations the decisions read, so what is listed is exactly
  what step 2 allows. For a user agent it leaves out `global:` memory spaces, which decisions always
  refuse (#1183). `ceilings` likewise drops the `global:` memory spaces from a user agent's ceilings; the other
  ceiling entries stay. `server/*` stands for every tool of a remote MCP server without
  `allowed_tools`; it is not a target you can revoke — revoke `server/tool` or the server's host.
- `ceilings` — the expansion ceilings of the agent's group and `global`, by the group that declares
  them. Ceilings are compared as written with the normalized target, so an `egress` entry that is not
  in normalized form (`api.example:443`, `API.example`, `2001:DB8::1`, a non-ASCII name) covers nothing. The ceiling then
  also carries `egress_connects_to` (entry → the name to write instead, or `null` when it does not read as
  `host[:port]`, #1303).
- `denials` — the last 50 refusals the registry decided for this agent, newest first. They live in
  the control plane's memory and start empty after a restart. A refusal an enforcement point
  answered from its cache is not here.

### `POST /v1/access/revocations` — operator

```json
{"agent": "researcher", "kind": "memory", "target": "group:research:knowledge",
 "mode": "rw", "reason": "incident 311", "expires_in_s": 3600}
```

`201` with the record, `effect: "deny"`, `decided_by: "operator"`. `expires_in_s` is optional;
without it the revocation lasts until lifted.

An `egress` target is stored under the name decisions use: `:443` and an empty port (`host:`) are dropped and a
non-ASCII host becomes its ASCII (`xn--…`) form; the same goes for asks and grants. A host the resolver reads as an
address becomes its standard form (`1572395042` and `0x5db8d822` → `93.184.216.34`, `2001:db8:0:0::1` → `2001:db8::1`);
an IPv4-mapped address becomes the IPv4 one (`::ffff:93.184.216.34` → `93.184.216.34`) and a zone is dropped unless the
address is link-local. A target that does not read as `host[:port]` (`evil.example::`, `evil.example:https`, `evil.example/path`),
or is a numeric address with a trailing dot (`93.184.216.34.` — the resolver would look it up as a name), is `400`
(`VAL_002`, without the value) and nothing is recorded — it could never match a decision (#1312). An IPv6 address with a port is
stored and shown in brackets (`[2001:db8::1]:8443`; without brackets on 443), and the port takes ASCII digits only. A target
shown in `declared` or a log can be sent back as it is.

Rules recorded before these changes are not rewritten. A rule with a non-ASCII host from before #1249, and one from before
#1312 that spells an address in a non-standard numeric form (`1572395042`), as an uncompressed IPv6, as an IPv4-mapped
address, with a zone, or as an IPv6 address with a port (`2001:db8::1:8443`) no longer matches — **an old revocation like
that stops blocking, so record it again**. An expansion ceiling's
`egress` entries are compared as written, so write the ASCII form there — an address in its standard
form, an IPv6 address with a port as `[2001:db8::1]:8443` — without `:443` or a trailing colon.

### `POST /v1/access/asks` — operator

```json
{"agent": "researcher", "kind": "mcp_tool", "target": "mail/send", "reason": "review outgoing mail",
 "expires_in_s": 3600}
```

Marks an allowed target as needing a human approval (#1071): its decisions become `ask` from the
next request, with no redeploy. Same body, credential and record as a revocation — `201` with
`effect: "ask"`, `decided_by: "operator"`. Only `mcp_tool` and `egress` can be asked; any other
kind is `400` (`VAL_002`). Lift it with `DELETE /v1/access/rules/{rule_id}`.

### `POST /v1/access/pending` — enforcement point

```json
{"agent": "researcher", "kind": "mcp_tool", "target": "mail/send",
 "summary": "to: ops@example.com, subject: weekly report"}
```

Records a call the enforcement point holds because its decision is `ask` (#1072). `201` with the
held call: `pending_id` (issued by the registry), `agent`, `kind`, `target`, `summary`,
`created_at`, `deadline`, `status: "pending"` and empty `decided_by` ·
`decided_at` · `reason`. The deadline is `created_at` plus the registry setting
`access.ask_timeout_s` (default 300) — the caller does not choose it. Only `mcp_tool` and `egress`
can be held (`400` `VAL_002`). `summary` is untrusted text: the registry masks secret-looking
values, cuts it to 1000 characters and never logs it. There is no run id field (#1173): a body carrying
`claimed_run_id` is `400` `VAL_002`, so upgrade the egress proxy and the control plane together.
`claimed_task_id` (optional) is the task id agentd claims (#1074) — the key of a remembered
approval, equally unauthenticated. `claimed_caller` (optional) is the A2A caller of that task as
agentd claims it, `null` for a task from the Control API — a task is keyed by (caller, task id), so
the same id from another caller is another task. agentd sends both as the per-message header
`X-Aaestro-Task` only to the proxy's MCP termination (never directly to an MCP server): its value is
the unpadded base64url of the UTF-8 JSON array `[caller, task_id]`, because a task id may be any
printable Unicode. The proxy does not forward it upstream, and reads a header longer than 2048
characters, not strict base64url, not UTF-8 JSON, not a two-item array, or with an identifier that
breaks the rule as no task at all (no refusal, the value is not logged). When the same `agent`,
`kind`, `target`, `claimed_caller` and `claimed_task_id`
have an approval decided with `remember: "task"` less than `access.ask_remember_s` (default 600)
ago, the registry does not hold the call: it records a new call already `approved`
(`decided_by: "system:remembered"`, logged as `access ask remembered` with the original id in
`remembered_pending_id`) and answers with it, and the enforcement point sends the call at once.
Identifiers follow the usual rule and a bad one is `400` (`VAL_002`) without the value.

### `POST /v1/access/pending/wait` — enforcement point

```json
{"pending_id": "8c1e…", "wait_s": 25}
```

Long poll: answers with the held call once it is decided, when its deadline passes (it is then
`expired`, `decided_by: "system:timeout"`), or after `wait_s` (positive, at most 30) with the call
still `pending`. The id is in the body so the path stays fixed. An unknown id is `404` (`NF_001`).

### `GET /v1/access/pending` — operator

The calls still waiting for a decision (`status: "pending"`), oldest first, as
`{"pending": [...]}`. Calls past their deadline are marked `expired` before the list is read and
drop out of it, as do decided calls — there is no background sweeper; listing, deciding and
waiting expire lazily.

### `GET /v1/access/pending-grants` — operator

The grants waiting for an operator decision (#1207), as `{"pending_grants": [...]}`: the rule shape plus
`approve_until` (epoch seconds — the earlier of the request's `expires_at` and `created_at + access.ask_timeout_s`,
after which approving is `409` `ACC_004`). Only live pending records, across agents, oldest first. Approve with
`POST /v1/access/rules/{rule_id}/approve`, refuse with `DELETE /v1/access/rules/{rule_id}`.

### `POST /v1/access/pending/{pending_id}/decisions` — operator

```json
{"verdict": "approve", "reason": "expected weekly mail", "remember": "task"}
```

Approves or denies a held call (`verdict`: `approve` | `deny`; `reason` optional, at most 1000
characters, no control characters, never logged). `200` with the settled call (`decided_by:
"operator"`). `remember: "task"` (approve only — with `deny` it is `400` `VAL_002`) remembers the
approval: for `access.ask_remember_s` (default 600 s) after this decision, the next held call of the
same agent, kind, target and claimed task id is approved without asking (see
`POST /v1/access/pending`). A call without a task id, from another task, through a CONNECT tunnel,
or after the window is asked again. The task id is what the agent's container **claims** — a
convenience, not enforcement: a container that forges it gains only another call of the same
agent to the same target, bounded by the window. Asking the target again discards the remembered approvals of calls held before the new ask. `remember: "always"` (approve only, #1075) lifts the ask rules of that agent
that cover the held call's kind and target and were set no later than the hold (an ask set after the hold stays, even if set before the approval; as `DELETE /v1/access/rules/{rule_id}` does — `lifted_at` is
set, logged as `access ask lifted by approval` with `decided_by`, `pending_id` and the rule id as
`grant_id`): later calls are no longer held. It is no new permission — a call that was allowed before
passes without asking; revocation and default deny are unchanged, and asking the target again holds it
again. A remote MCP call held as both `mcp_tool` and upstream `egress` is decided per held call. If the
lift fails the approval stays recorded and the error is returned, and several asks may match — read the agent's rules (`GET /v1/access/agents/{name}`) and lift every remaining matching ask set no later than the hold with `DELETE /v1/access/rules/{rule_id}`; do not lift a newer ask. The update is conditional: of two decisions only one wins, and the other — like a
decision on a call already decided or expired — is `409` (`ACC_004`). An unknown id is `404`
(`NF_001`). Each outcome counts once in `aaestro_access_asks_total{resource, outcome}` and logs
`access ask decided`.

### `POST /v1/access/rules/{rule_id}/approve` — operator

Approves a pending grant (#1183, see [above](#grants-to-a-user-agent-wait-for-approval)); no body. `201` with
the new allow record (rule shape; `decided_by: "operator"`, the requester and reason are kept,
`expires_at` is the approval time plus the requested TTL). The ceiling, the TTL, operator revocations
and whether the agent can call the memory space are checked again at approval time — a failure is `ACC_003` and nothing is granted; it is not counted in
`aaestro_access_grants_total{op="refuse"}` and only logs the WARN `access grant refused` (`decided_by: operator`). An unknown id is `404`
(`NF_001`, `details.missing: "rule"`); a pending grant whose agent has since been deleted is also `404` (`NF_001`,
`details.missing: "agent"` with `agent`). A record that is not a live pending one (closed, expired, not a pending record, or lost the race)
is `409` (`ACC_004`). The pending record is closed and the allow record written in the same write; of an
approval and a refusal (`DELETE /v1/access/rules/{rule_id}`) racing, only one wins.
`aaestro_access_grants_total` is not counted when the pending record is created but here, with `op="grant"`.

### `DELETE /v1/access/rules/{rule_id}` — operator

Lifts a revocation or an ask, refuses a pending grant, or ends a grant early. Refusing a pending record that is
already closed (approved, refused, or lost to a concurrent decision) is `409` (`ACC_004`) — an approval that won
left an allow record the operator must know about; any other kind of record stays idempotent. The record stays, with `lifted_at` set. `404`
(`NF_001`) for an unknown id.

### Memory enforcement

The Memory Service switches to **registry mode** when both of these are set in its environment
(one without the other refuses to start, `CFG_001`, and so does a token with a character outside latin-1,
a control character, or leading or trailing whitespace, which a request header
cannot carry — the error names only the setting):

| Variable | Value |
|---|---|
| `AAESTRO_ACCESS_URL` | the control plane, reachable from the Memory Service |
| `AAESTRO_ACCESS_ENFORCER_TOKEN` | the control plane's `access_enforcer_token` |

In registry mode:

- **No memory tokens are issued.** An agent presents the identity its deployment injected;
  the control plane passes it as `AAESTRO_MEMORY_TOKEN` when a registry is configured, and never
  falls back to a static token.
- **Every request is decided.** The service resolves the [reference](#memory-space-references) through
  the agent's identity and current declarations, then asks for `ro` (read, search, latest) or `rw` (append) on that space id.
  A denial is the usual `401` with `MEM_001`, and the audit log records it.
- **A revocation applies to the next request** of a running agent, and so does a `rw`→`ro`
  demotion — reads keep working, writes stop. Nothing restarts.
- **Searching without naming spaces skips spaces that are not allowed now**, rather than failing
  the whole search. `GET /v1/spaces` lists the declared and inherited spaces allowed now, with the mode actually permitted.
- **The identity outlives a Memory Service restart.** It lives in the control plane.
- **Identity is checked before the request body is read.** Without a recognised identity every
  route answers the same `401` with `MEM_001`, whatever the body contains — except that an identity the
  registry could not decide (unreachable, nothing cached) is `503` with `ACC_002`. The only route open
  without identity is `GET /v1/health` (liveness only); the API documentation paths are not served.
  Unknown routes (`404`) and methods (`405`) are answered before identity: `405` in the typed error shape (`VAL_002`), `404` as the plain, code-less default response (`{"detail":"Not Found"}`), the same as the control plane and agentd.
- **Request bodies are capped at 1 MiB** (`MEMORY_BODY_MAX_BYTES`), on every route that takes one, operator routes included. The cap is checked after the credential and before the body is parsed; a larger body is `413` with `VAL_002` and `connection: close`, handled as in [Errors](#errors). A caller without a credential gets `401` first, whatever the size. For an identified agent the refusal (and an unreadable UTF-8 body) is audited and counted like any malformed body: one `undeclared` / `failed` line.
- **Request bodies reject unknown keys** (`400` with `VAL_002`; the received value is not echoed). A typo in a
  narrowing field such as `spaces` or `kinds` is refused, not silently widened. **Deploy order:** a newer agentd
  may send a field an older Memory Service refuses, so never start the agents before the Memory Service. The
  upgrade to scoped references (#1324) cannot be staged at all — see
  [below](#upgrading-to-scoped-references-1324).
- **A NUL character in `content` or in a search `query` is refused** (`400` with `VAL_002`, the value is not echoed; the check comes after the space decision, so a request denied there stays `MEM_001`) — PostgreSQL text cannot hold it, so the same input would otherwise store on SQLite and fail as a storage error on PostgreSQL. Tags, source ids and `supersedes` already refuse it as unprintable.
- **While the registry is unreachable**, decisions already cached keep working and anything not
  yet decided is denied. A cached decision is still dropped at its `valid_until`. That refusal is `503`
  with `ACC_002` (`network`, retryable), not `MEM_001` (#1319) — for an identity or a space the registry
  could not decide, and for an unresolved `run:` reference when the request's run could not be looked up. A named
  search that also hits a confirmed denial stays `MEM_001`. An unscoped search and `GET /v1/spaces` answer from the spaces
  that are allowed, and are `ACC_002` only when none is and some could not be decided. An append that claims a
  `source.run_id` is `ACC_002`, not `VAL_002`, when the request's run could not be looked up; one without a claim is stored without a run. The audit line of an undecided space is
  `denied` with `decision_source: unreachable`; an unscoped search closed by the run lookup leaves such a line under `undeclared`. Auto-recall treats `ACC_002` as a failed recall (the
  task continues); `memory_search` and skills get it as a failed tool call.
- **Run scope spaces are selected by the `X-Aaestro-Run` header** (#609) — on every route
  (search, append, read, latest, spaces). The header is a selector, not a secret: the service asks
  the registry (`POST /v1/access/runs`) whether the identity is a node of that run and which
  run-scope aliases the run's start-time snapshot declares, offers those as `run:<run_id>:<alias>`,
  and then decides each one like any other space — `rw` while the run is live, `ro` once it has
  ended. A `direct-` run, an unknown run and a non-node get no run and no run space; while the
  registry is unreachable with nothing cached, neither. The header value is the run id in canonical
  UTF-8 percent-encoding (`quote(run_id, safe="")`, so non-ASCII ids fit in a header); anything else
  is `400` with `VAL_002` (`reason: not_percent_encoded`). Identity is checked first; a decoded id that
  is not an identifier (empty, longer than 128 characters, unprintable, surrounding whitespace) is
  then `400` with `VAL_002` (`details` names the header and the reason, not the value). An entry's
  `source.run_id` is the header's run only when the registry says the agent is a node of it —
  whether or not the run declares run spaces, and also after the run has ended (having been a node
  is the provenance; only writes to the run spaces stop); otherwise it is empty. A run space whose
  entry in the registry's answer is malformed is left out (refused with `MEM_001`, logged as a
  warning without the value). A token-mode Memory Service
  ignores the header — it carries no run scope (below). agentd sends each task's own `run_id` on
  that task's auto-recall and `memory_search` calls (#610), and on the searches and appends a skill
  makes through `SkillContext.memory` (#695) — except for a task received over A2A, below — per
  call, not per client, because one agent serves concurrent tasks.
  A custom executor gets the shared client as `AgentContext.memory` through `initialize(ctx)`. That
  client knows no run — appending through it directly is a write without a run and never reaches a run
  space — so bind it per task with `TaskMemory(ctx.memory, task.memory_run_id)`, which wraps only
  `search` and `append`. A task received over A2A (`task.caller` set) carries a run id the peer chose:
  in registry mode the callee asks the registry whether the caller is a node of that run
  (`POST /v1/access/a2a/runs`) before running it, and only then sets `task.caller_in_run`, so
  `memory_run_id` is the run (#765). Otherwise the `TaskMemory` reads and writes, the
  `memory_search` tool and auto-recall all go without the run (run spaces are not searched; naming a
  `run:` reference is `MEM_001`); token mode never asks, so its delegations always go without it.
  A run left unconfirmed stays closed down the chain: when such a task delegates again (`ask_peer`),
  the body carries `"run_unconfirmed": true`, and the next callee then neither asks nor carries the
  run, even if it would confirm the delegating agent (A→B→C, where only B and C are nodes). The
  marker only narrows, so the callee reads it from the body; it never reads a positive claim. The
  `run_id` itself still travels for logs and traces. A custom executor that delegates through its
  own `TaskRequest` should set `run_unconfirmed=task.memory_run_id is None`. Known limit: the chain
  is closed only when every agent image on it is at this version or later — an older agentd in the
  middle sends no marker, so the next callee confirms that agent and opens the run. Deployment
  validation does not enforce this. The delegation id also covers the caller and this memory scope,
  so two delegations with different scopes never share the callee's completion cache.
  Skills and auto-recall get this automatically. If a
  custom executor defines `initialize(ctx)`, agentd calls it once at startup; a failure there refuses
  to start (`CFG_001`). A `direct-` run is not sent (a direct task has no run), and the service also treats a `direct-` header as no run without asking the registry.

The service follows the change feed while it runs. When the feed is lost but the registry still
answers, cached decisions older than two seconds are asked again.

**Run scope needs registry mode.** A token-mode Memory Service issues its tokens without a run, so
run-scope spaces cannot be carried. If any graph in the catalog declares `spec.memory.spaces`, a
token-mode Memory Service refuses to start (`CFG_001`; the error names only graphs and space
aliases, plus the repository-relative location of any unreadable declaration) instead of coming up
with those spaces silently missing. A graph that cannot be read is refused too: nothing proves it
declares no run scope. The check runs once at startup — a graph saved later through
`PUT /v1/graphs` is not seen by a running service; blocking token-mode deployments belongs to
deployment validation (after PR #471).

**Turn both sides on together.** A control plane with `access_store` injects identities as memory
tokens; a Memory Service still in token mode does not know them and refuses every agent. The
reverse — a registry-mode Memory Service with a control plane that has no registry — refuses
every agent too, because nothing issues identities.

#### Memory space references

Every place that names a space — `/v1/append`, `/v1/read`, `/v1/latest`, the `spaces` of `/v1/search`,
`SkillContext.memory`, `TaskMemory` and the `memory_search` tool — takes one form,
`<scope>:<owner>:<alias>`, with the owner left empty for the agent's own (#1324). `alias` is the `as`
name of the declaration.

| Reference | Space |
|---|---|
| `local::longterm` | the agent's own |
| `group::knowledge` | its group's |
| `global::org` | the global one |
| `run::scratch` | the run of the request (`X-Aaestro-Run`) |
| `run:<original run id>:scratch` | the original run's space a fork inherited, read-only |

- A reference never reaches a space of another scope: if that scope has no such space the answer is
  `MEM_001`, even when another scope uses the same alias. While the request's run cannot be looked up, a
  `run:` reference is `ACC_002`.
- A bare alias, an unknown scope, an empty alias and an owner on a scope other than `run` are `400` with
  `VAL_002`; the message states the form, `details.field` names the field, and the value is not echoed.
  Writing one's own run id (`run:<own run id>:scratch`) is `MEM_001`.
- A search that omits `spaces` covers the agent's **declared and inherited** spaces it may read now. A space granted
  without a declaration is searched only when its reference is named. An empty list or a value that is not a list is
  `VAL_002`; a reference named twice is searched once.
- `GET /v1/spaces` answers `[{"space": "local::longterm", "scope": "local", "mode": "rw"}, …]`, inherited
  spaces included. Search results, the provenance of a recalled memory (`[memory:local::longterm 2026-08-01]`)
  and the audit log's `memory_space` carry the same form. A stored entry's own `space`, permission targets,
  metric labels and the operator routes use the space id.
- `GET /v1/spaces?modes=false` leaves `mode` out and asks the registry for read decisions only. agentd uses it, so a
  space the agent cannot write does not leave a write denial per task.
- The list — `GET /v1/spaces` and the `memory_search` description — holds declared and inherited spaces only. A space
  [granted](#post-v1accessgrants--permission-agent) without a declaration can be called but is not listed.
- agentd lists the references a task may use in the `memory_search` description, asking `GET /v1/spaces`
  once per task. If that fails or takes more than five seconds it logs a warning and the description
  has no list.

##### Upgrading to scoped references (#1324)

Switch the control plane, the Memory Service and the agent images **together**: stop the old ones, then start the
new ones. A restarted control plane takes running agent containers back as they are, so redeploy the agents too.
A staged upgrade breaks in two places:

- An older agent, skill or custom executor sends bare aliases, which the new Memory Service refuses (`VAL_002`).
  An older Memory Service does not know the new references.
- The control plane's answer about a run changed shape (`inherited` is now a list). With only one of the two
  upgraded, the Memory Service reads every such answer as malformed — even for a run that inherited nothing — and
  treats the run as undecided: a `run:` reference is `ACC_002` and run spaces drop out of searches.

Before the switch, rewrite the space names in skills and custom executors to references (`longterm` →
`local::longterm`, `scratch` → `run::scratch`) and rebuild custom images on the new base.

### Operator actions on memory entries

The Memory Service serves three operator routes (#1031). They take the operator credential set in
the service's environment as `AAESTRO_MEMORY_ADMIN_TOKEN` (`Authorization: Bearer …`), not an agent
identity — an agent's token (token mode) or identity (registry mode) is refused with `401`
`MEM_001`. Without that variable the routes are closed to everyone with the same `401`. The
credential is checked before the body is read.

| Route | Body | Effect |
|---|---|---|
| `POST /v1/admin/entries/{entry_id}/deactivate` | `{"reason": "duplicate fact"}` | hides the entry |
| `POST /v1/admin/entries/{entry_id}/restore` | `{"reason": "duplicate fact"}` | shows it again |
| `DELETE /v1/admin/entries/{entry_id}` | — | removes it for good, from the store and the space index |

- **Deactivation is a record, not an edit.** The entry stays stored; an append-only table records
  `deactivate` / `restore` with the reason, `decided_by: operator` and the time, and the entry's last
  record is its state. Repeating an action adds a record.
- **A deactivated entry is hidden from every read**: `/v1/search`, auto-recall and `memory_search`
  (the index drops deactivated entries before it picks the top `k`, so they take no result slot —
  unlike corrections, which are filtered after the hits are materialised), `/v1/read`, and
  `/v1/latest` (a chain whose newest entry is deactivated answers `null`; it does not fall back to an
  older one).
- **A deactivated correction still hides its original.** Correction resolution ignores
  deactivation; restoring the correction brings the chain back unchanged.
- **Delete** also removes the entry's records and any copy still waiting in the index queue. It cannot
  be undone. The store goes first: if cleaning the index then fails, the entry is already gone from the
  store and a copy may stay in the index. Searches drop hits that are not in the store, so its content
  does not come back; a second delete answers `404` `NF_001`, and a service restart rebuilds the indexes
  from the store.
- **Delete refuses an entry that still replaces a stored entry** (its `supersedes` target is still
  stored in the same space — corrections only replace within one space): `400` `VAL_002` with `details` `{"field": "entry_id", "reason": "supersedes_stored_entry"}`,
  nothing changes. Deleting it would bring the older content back. Delete the oldest first, or deactivate.
- `reason` is required, 1–500 characters (`MAX_REASON_CHARS`), must not contain NUL (`400` `VAL_002`,
  nothing recorded), and is never logged. An `entry_id`
  that is not an identifier is `400` `VAL_002` (`details` names the field and the reason, not the
  value); an unknown entry is `404` `NF_001`. Each action that reaches the service logs
  `memory operator action` (or `memory operator action failed` with `error_code`, or with
  `exception_type` when a step outside the store — index cleanup — fails) with `memory_space`,
  `op`, `entry_id` and `decided_by`; a refused `entry_id` logs the failure with an empty
  `memory_space` and no `entry_id`. A `reason` refused by body validation is answered before the
  service and is not logged. Operator actions are not counted in the memory metrics.
- The CLI for these three routes goes through the control plane (below).

#### Through the control plane (#1238)

The operator CLI reaches the same actions through the control plane, so it needs the control plane
token and never the Memory Service credential. The routes exist on the operator router only — an
operator token or an operator session; an agent identity, a channel token or a user session is `401`.

| Control plane route | Body | Relays to |
|---|---|---|
| `POST /v1/memory/entries/{entry_id}/deactivate` · `/restore` | `{"reason": "…"}` | the same-named `/v1/admin/entries/…` route |
| `DELETE /v1/memory/entries/{entry_id}` | — | `DELETE /v1/admin/entries/{entry_id}` |
| `POST /v1/memory/curation/preview` | `{"space": "<space id>"}` | `POST /v1/admin/curation/preview` |

CLI: `aaestro memory-deactivate <entry_id> --reason …`, `memory-restore <entry_id> --reason …`,
`memory-delete <entry_id>`, `memory-curate <space> --dry-run` (without `--dry-run` it exits `2` and
calls nothing). They take `--control-url` and `--control-token` (else `$AAESTRO_CONTROL_TOKEN`) like
the other operator commands; `memory-reindex` is unchanged and still calls the Memory Service itself.

- The control plane reads the Memory Service address and operator credential from its own process
  environment, `AAESTRO_MEMORY_URL` and `AAESTRO_MEMORY_ADMIN_TOKEN`. When either is missing the relay
  answers `503` `CFG_001` with `details.settings` naming the missing variable; a Memory Service that
  refuses the credential is also `CFG_001`. An admin token no request header can carry (a character outside
  latin-1, a control character, or leading or trailing whitespace) stops the control plane from starting
  (`CFG_001`, with the variable name only).
- Only a closed set of Memory Service refusals is carried over — `VAL_001`, `VAL_002`, `NF_001`,
  `MEM_002`, `MEM_004` — with the control plane's fixed wording. A `VAL_002` carries its
  `details.reason` over only when it is in a closed set (today delete's `supersedes_stored_entry`);
  otherwise there are no details. Not reachable, an answer that cannot
  be read, or a code outside the set is a fixed `MEM_004` with `details.reason` `unreachable`
  (retryable) or `unreadable`. A `2xx` answer is checked too: an entry action must echo the
  requested `entry_id` with the matching `state` (`deactivate`, `restore`, `deleted`) and the preview
  must echo the requested `space` with its fields in shape — otherwise it is `MEM_004` `unreadable`,
  not a success.
- The path `entry_id` must be one path segment and pass the identifier rule before anything is sent
  (`VAL_002`); it is then percent-encoded when sent to the Memory Service.
- Each relayed action logs `memory operator action relayed` with `op`, `status`, `error_code` and
  `entry_id` or `memory_space` — never the reason, a response value or a secret.

#### Previewing a curation pass

`POST /v1/admin/curation/preview` (operator credential, body `{"space": "<space id>"}`) runs one
curation pass over a space without writing judgments, deactivating or deleting anything, and without
the pass metrics (the decision calls still count in the decision metrics). A space that is not a
curation target is `404` `NF_001`; a malformed body is `400` `VAL_002`. The judgments run whether or not the space
is past `trigger_entries`, but at or below it nothing would be applied. The answer has no memory content: `space`, `question`, `status`
(`below_trigger` | `unavailable` | `halted` | `completed`, in that priority), `trigger_entries`, `stored_entries`,
`max_tombstones_per_pass`, `reject_ratio_limit`, `min_ratio_sample`, `judgments` (`entry_id`, `kind`,
`age_days`, `band`, `probability`), `would_deactivate` and `deferred`. When `below_trigger` (stored entries ≤ `trigger_entries`) or `halted`, `would_deactivate`
is empty and `deferred` is 0; when `unavailable`, only the already stored pending rejects show. A new reject
for an entry the operator has already deactivated or restored is left out of `would_deactivate`,
because the real enforce pass would not apply it either. The same goes for an entry that is deleted,
or judged by a real pass on the same question, while the preview waits on the decision model — a
reject recorded that way shows once, as a stored pending reject.

#### Rebuilding a space's index

`POST /v1/admin/reindex` with body `{"space": "<space id>"}` takes the same operator credential
(`AAESTRO_MEMORY_ADMIN_TOKEN`, `Authorization: Bearer …`) and rebuilds one space's index from all its
stored entries — deactivated ones included, since hiding is a search-time filter — with the service's
current embedder, then swaps it in at once. Answer: `{"space": …, "entries": N}`, `N` being the entries
actually indexed. The id travels in the body because an alias may hold `/` or `..`, which a path
segment cannot carry. CLI: `aaestro memory-reindex <space> [--memory-url URL]`, credential from
`$AAESTRO_MEMORY_ADMIN_TOKEN` only.

- A missing, wrong or agent credential is `401` `MEM_001` (closed when the service has no operator
  credential), checked before the body is read. A malformed space id, an unknown body key or a field of
the wrong type is `400` `VAL_002` and a missing `space` is `400` `VAL_001` (the value is not echoed); a space with neither
  stored entries nor an index is `404` `NF_001`; a failed build (e.g. an embedding error) or a service
  with indexing off is `MEM_003`, and the old index stays in place. The CLI refuses a space id outside
  the same rule before calling (`VAL_002`), a `--memory-url` (or `$AAESTRO_MEMORY_URL`) that is not a
  plain http(s) URL with `CFG_001` (`field: memory_url`, the value is not echoed) — a user, password,
  query or fragment in it is refused too; a path prefix is kept — and a service without this route with
  `NF_001` `kind: no_route`. An empty `$AAESTRO_MEMORY_URL` counts as unset (the default address is
  used), while an explicitly empty `--memory-url` is refused with `CFG_001`.
- The snapshot, build and swap are one job on the store worker: **search and append on that service
  wait until it finishes**, and a search sees the old index or the new one, never a half-replaced one.
  The same entries still waiting in the index queue are dropped from it after the swap.
- It logs the same operator-action line as the routes above (`op=reindex`) and is not counted in the
  memory metrics. Recovery steps: [recovery](runbooks/recovery.md#memory-index-corruption).

### Egress enforcement

The egress proxy (`python -m aaestro.egress`, image `aaestro/egress-proxy`) is the path agents take
to anything outside. It hosts no tools; it decides and forwards.

| Listener | What agents send | Decided as |
|---|---|---|
| CONNECT (`8080`) | HTTPS through `HTTPS_PROXY`, identity as proxy credentials | `egress` on `host[:port]` — `:443` is left out |
| Provider (`8081`) | model API calls to `ANTHROPIC_BASE_URL` / `OPENAI_COMPAT_BASE_URL`, identity in place of the key | `model` on the provider name (`anthropic`, `openai-compat`) |
| Provider (`8081`) `/decision/{name}/…` | decision provider calls, identity as `Authorization: Bearer` | `decision` on the decision provider name (`jev`, #740) |

The proxy never looks inside TLS. For model calls it removes the agent's identity, adds the key it
holds, and streams the provider's answer back, so **the agent's environment never has the model key**
and revoking model access needs no redeploy.

Each provider opens only the paths a model call needs — `POST v1/messages`,
`POST v1/messages/count_tokens`, `GET v1/models` for `anthropic`; `POST v1/chat/completions` for
`openai-compat`. Anything else is refused with `403 ACC_001` before the key is attached, and the
path that was matched is the path that is forwarded. For `openai-compat` the key goes out as
`Authorization: Bearer <key>`; the `Authorization` the agent sent is its identity and is always
removed first.

Request headers are an allowlist per provider: `content-type`, `accept`, `accept-encoding`,
`user-agent`, plus `anthropic-version` and `anthropic-beta` for `anthropic`. Everything else the
agent sets is dropped — a header chosen inside the container must not ride along with the
operator's key. Cookies cross in neither direction, and the proxy keeps none between calls: one
agent's upstream session is never attached to another agent's request.

The key does not come back either. Response headers are an allowlist too (`content-type`,
`content-encoding`, `request-id` / `x-request-id`, `retry-after` / `retry-after-ms`,
`x-should-retry`, `anthropic-ratelimit-*`, `x-ratelimit-*`), and any copy or identifiable fragment
of the key in their values is masked — also in another letter case, percent-encoded, or inside
standard or URL-safe base64, whether the encoded bytes are the UTF-8 or the latin-1 form of the key
(the proxy sends latin-1). The proxy refuses to start (`CFG_001`, naming only the setting and
position) with a provider key or remote MCP token shorter than 8 bytes, the shortest the base64
masking can keep from being decoded back; a key with non-ASCII characters is measured by the shorter of its UTF-8 and
latin-1 forms. A provider key or token with a character outside latin-1 (Hangul, for example) is refused at
startup the same way, because a request header cannot carry it. So is one with a control character (tab included):
no credential contains one, so it is treated as a misconfiguration (newline, CR and NUL could not be sent at all). An allowed header value that is not ASCII comes back with
the bytes the upstream sent; it is checked for the key both as latin-1 and as UTF-8, and if the two
readings mask differently the whole value is masked. An allowlisted MCP token set to an empty string does not stop startup;
a request that needs it fails with `CFG_002` instead. A successful (2xx) answer streams through unchanged; any other answer is
read (up to 64 KiB, decompressed by the proxy itself for `gzip` / `deflate` and only up to that cap),
every string in its JSON body is masked, and for `401` / `403` the message is replaced with a fixed
one while the error `type` and `code` stay. A body that is not a JSON object, is larger than that,
fails to read or decompress, uses another encoding, or holds a number JSON cannot carry (`1e999`,
`NaN`) is replaced with a fixed error body; the status code and the allowed headers (`retry-after`)
are kept. A remote MCP server that the proxy adds a token to gets the same masking of non-2xx bodies
and header values, and an answer whose `mcp-session-id` carries the token is refused with `502`.

The proxy's own access refusals on the provider listener carry the response header
`x-aaestro-egress-error-code` (`ACC_001` on `403`, `ACC_002` on `503`). The agent's model adapters
read that header, not the body, so a revoked model API fails the task with `ACC_001` (`forbidden`,
not retried) and a registry outage with `ACC_002` (`network`, retried by the agent) — neither moves
the model fallback or the model circuit breaker. The header is outside the response allowlist, so an
upstream that sends it, or an error body shaped like the proxy's, is still read as a provider answer.
That is why the adapters judge by the header: an upstream can imitate the body.

Every HTTP refusal the proxy makes itself (provider listener, remote MCP, CONNECT) is the typed
envelope of [Errors](#errors) and carries a code. The header goes only with the provider listener's
`403` `ACC_001` and `503` `ACC_002`. The only codeless `404` is an absent route.

| Code | Status | When |
|---|---|---|
| `ACC_001` | `403`; `401` (provider listener, remote MCP), `407` (CONNECT) | refused by decision or policy; missing or refused identity |
| `ACC_002` | `503` | no decision — the registry is unreachable |
| `VAL_002` | `400`, `405`, `413`, `431` | malformed request or one cut off while its body was read, wrong method, body over the cap (below), headers too large |
| `NF_001` | `404` | unknown provider, remote MCP server or MCP session |
| `NET_001` | `502` (retryable) | a CONNECT destination, remote MCP server or plain-`http` provider does not resolve; a destination, provider or remote MCP server cannot be connected to |
| `CFG_001` | `502` | plain `http` refused; the remote MCP server echoed the proxy's credential |
| `CFG_002` | `502` | the declared MCP credential is not provided to the proxy |

Request bodies are capped (#1243): 16 MiB for model and decision provider calls and 4 MiB for remote
MCP servers. There is no setting; a body of exactly the cap is accepted. The cap is checked after the
caller is identified — on the provider listener, after the decision too — so a request without an
identity gets the same `401` whatever its body. A larger body is read and discarded, then answered
`413` with `VAL_002` and `connection: close`, without the `x-aaestro-egress-error-code` header. The
bounds on discarding are the shared ones ([Errors](#errors)). A request cut off while its body was
being received is `400` `VAL_002`. CONNECT tunnels are not affected: the proxy does not interpret what goes through them.

In a deployment that goes through the proxy, the agent measures model requests (`anthropic`,
`openai-compat`) and remote MCP `tools/call` requests against the same caps and does not send one that
is over: it is `VAL_002` with `details` `kind: too_large`, `size_bytes` and `limit` (no values), and
moves neither retries, the model fallback nor a circuit breaker. An oversized model request fails the
task; an oversized MCP call is a tool failure returned to the model. Deployments without the proxy,
stdio MCP servers and the direct model calls of subscription-credential agents are not measured. The MCP measurement can be a few hundred bytes short of what is
sent; the proxy's `413` covers that gap. Decision provider requests are bounded by the state and
question limits and are not measured by the agent.

Upgrading: the control plane and the web UI ship in one image and change together (reload pages that
were already open). The egress proxy and agentd images can be upgraded in either order — agentd reads
the header and the JSON-RPC message, and both are unchanged. An external client that read the old
`{"detail": …}` or `{"type": "error", …}` body should read `error.code`.

Model calls are decided as `model` on the provider name, not as `egress` on a host (#399): what an
operator revokes is "this provider's model API", wherever this deployment points it. The two are
separate spaces — `runtime.egress: [api.anthropic.com]` does not open the termination (where the
operator's key is attached), and declaring a provider does not open a CONNECT tunnel to its host.
Only `spec.model` declares a provider, and no expansion ceiling lists one, so a permission agent
cannot hand out model access either. Upgrading from before #399: see
[Model provider records from before #399](runbooks/access-control.md#model-provider-records-from-before-399).

Decision provider calls follow the same rule as `decision` on the provider name (#740) — before, they
were `egress` on `<provider>.decision.invalid`, so `runtime.egress` or a ceiling's `egress` could open
them for an agent with no `spec.decision`. Only `spec.decision.provider` declares one, and no ceiling
lists it. Upgrading: see
[Decision provider records from before #740](runbooks/access-control.md#decision-provider-records-from-before-740).

Turn it on in the control plane:

```yaml
runtime:
  host_limits: {cpu: "8.0", memory: 16Gi}   # optional — host-wide ceiling for all agents together; unset means no host check
  egress_proxy:
    connect_url: http://aaestro-egress:8080
    providers_url: http://aaestro-egress:8081
    control_url: http://127.0.0.1:18095   # optional — where the control plane reaches the provider listener (default: providers_url)
    container: aaestro-egress   # needed only for MCP sidecars — see below
    providers: [anthropic]      # providers the proxy terminates — add openai-compat when its upstream is set (default [anthropic])
```

Deployment validation refuses a model provider (primary or fallback) that is not in `providers`
(`400 VAL_001`, finding `model_providers`). That list is what you declare; it does not prove the proxy
holds a key for each provider. So every deploy also asks the proxy itself: `GET /v1/providers` on
`control_url` (or `providers_url` when it is not set) answers `{"providers": [...], "decision_providers": [...]}` — the model providers and the decision providers that have an upstream (a key) right now,
each sorted. It needs no identity and names no keys. A provider the deployment uses — primary, fallback,
node `model` or a deploy `model_overrides` — that is not in that answer refuses the deploy before any
container starts (`400 VAL_002`, `details.agent` · `details.provider`). An agent whose `spec.decision.provider` is not in `decision_providers` is refused the same way
(`400 VAL_002`); an older proxy that lacks the `decision_providers` key is treated as relaying none, and the message says the proxy does not report decision upstreams. Without a proxy a `spec.decision` is not refused: validation warns and the agent runs its original path.
If the proxy does not answer,
the deploy is refused too — it never falls back to the declared list: connection refused `503 NET_001`
and timeout `503 NET_002` (both retryable — the whole query has a 5-second deadline), a `5xx`
`503 NET_001` (retryable), and any other status or a body of the wrong shape, over 64 KiB or compressed (the
control plane asks for `identity` and counts the bytes as received, so it never inflates an answer)
`500 NET_001` (not retryable — a proxy without this endpoint answers `404`). The proxy is
asked before the graph and its declarations are read, so with the proxy unreachable even an unknown
graph is refused this way.
The control plane therefore has to reach the proxy's provider listener. `providers_url` is the
address agents use on the agent network; a control plane outside that network (on the host) cannot
resolve it, so set `control_url` to an address it can reach — for example the listener published on
loopback. Without `control_url` the control plane asks `providers_url`. Agents never see `control_url`.

Deployments then give each agent `HTTPS_PROXY` (its own identity as credentials),
`ANTHROPIC_BASE_URL` and `OPENAI_COMPAT_BASE_URL` pointing at the proxy, and its identity where
`ANTHROPIC_API_KEY` / `OPENAI_COMPAT_API_KEY` were — the real keys stay with the proxy even if a
manifest lists them in `env_allowlist`. Plain
`http` is not proxied — framework services on the agent network stay direct. `runtime.egress_proxy`
without `orchestrator.access_store` refuses to start (`CFG_001`).

#### Network isolation

A proxy that agents can walk around decides nothing, so **turning the proxy on isolates the agent
network**. `runtime.network` becomes an internal Docker network (`--internal`) with no route out:
inside an agent container, a name outside that network does not resolve and a direct connection to an
outside address fails. The proxy is the only way out.

- **Only the proxy and the framework services join both networks.** Attach the egress proxy, the
  Memory Service, and whatever answers `orchestrator.access_agent_url` to the agent network and to a
  network with a route out. Agents reach them by name on the agent network.
- **An existing network must already be internal.** The control plane creates the network when it
  is missing. It refuses to start an agent on an existing network whose isolation differs (`RT_001`,
  not retryable) instead of reusing it: a network with a route out would let agents bypass the proxy.
  Remove or recreate that network.
- **Reattaching checks isolation too.** After a restart, a deployment is reattached only when the
  agent network is internal and each of its containers is attached to that network alone, and the
  container still carries the hardening the start spec sets (`CapDrop` has `ALL`, a read-only root
  filesystem, user `1000:1000`, the PID limit (`DEFAULT_PID_LIMIT`, 256), and a `security_opt` whose
  effective value per key equals the spec's — adding an entry or overriding one later is refused,
  and an init process as PID 1 (`Init`) and nothing that voids it (privileged, added capabilities, host PID / IPC / user / network /
  UTS / cgroup namespaces, an empty `MaskedPaths` or `ReadonlyPaths`, and `Devices`,
  `DeviceRequests` or `DeviceCgroupRules` the start spec did not set). The OCI runtime (`Runtime`) must be the daemon default recorded at start (`docker info` `DefaultRuntime`, named in the create arguments too); a different one is refused, and if the default cannot be read the check is off and a warning is logged. Its mounts must be exactly
  the ones the start spec sets: the read-only declaration mounts, the declared volumes and the
  `tmpfs` paths. A bind the spec did not declare (a host path, `/var/run/docker.sock`), a declared
  mount made writable or pointed elsewhere, and an extra or missing `tmpfs` are refused (`Mounts` /
  `Tmpfs`; the reason names the field, never the path). Paths are compared normalized (`/cache/` is
  `/cache`). The one exception is the anonymous volume Docker creates for a path the image declares
  with `VOLUME` — read from the image itself, not from the container's `Config.Volumes`, which also
  lists volumes added at creation; if the image cannot be inspected there is no exception. Every volume, declared or anonymous, must also be a plain `local` volume: one
  recreated under the same name with a `device` or `bind` option opens a host path and is refused,
  and so is a volume that cannot be inspected. Otherwise
  the deployment becomes `lost` ("network isolation mismatch", or "container hardening mismatch"
  with the field names), nothing is attached, and its agent
  identities are revoked, so containers with a route out lose their memory, peer and model access.
  The containers are left running for you to inspect and tear down.
  **Starting runs the same check.** Right after a container (agent or sidecar) is created, and
  before it is started, the same comparison against the same start arguments runs. A mismatch
  removes the container and fails the start with `RT_001` (`details.kind` is `hardening`,
  `details.fields` names the fields, not retryable), so a host that silently drops a setting (no
  pids cgroup, so no PID limit) fails at deploy time instead of turning every deployment `lost` at
  the next control plane restart. A container, volume or image inspect that fails here is not a
  mismatch: the container is removed and the start fails with a retryable `RT_001` whose reason is
  the error type (reattaching still reads it as a mismatch). A restart that hits it counts as a
  failed restart. Each start costs one more container inspect, plus one inspect per volume and one
  for the image.
  A deployment that cannot be rebuilt from its declarations (a manifest is gone, or a node left the
  graph) also becomes `lost` ("cannot rebuild from declarations") and its identities are revoked.
- **Agents publish no ports.** Ports cannot be published from an internal network, so the control
  plane reaches each agent's Control API at the container's address on that network, and reattaching
  after a restart looks the address up again. The control plane must be able to reach that
  address: run it on the agent network, or on the Linux host that owns the network's bridge.
- **The host is still reachable from agents** at the agent network's gateway address, like any
  bridge network — a host service listening on all interfaces is a way out the proxy never sees.
  Close it with `deployments/docker/isolate-agent-network.sh apply <network>` (root): it drops
  connections agents open to the host and keeps the replies to connections the host opens, so the
  control plane still reaches each agent. See the
  [runbook](runbooks/access-control.md#closing-the-host-gateway). The control plane logs a warning at
  startup when the proxy is on and it binds anything but loopback, because it is then one of those
  services.

Without `runtime.egress_proxy`, agents stay on a regular network with ports published on loopback, as
before.

Declare destinations in the manifest — host or `host:port`, no wildcards, schemes or paths:

```yaml
spec:
  runtime:
    egress: [api.search.example.com, feeds.example.com:8443]
```

The proxy process takes:

| Variable | Meaning |
|---|---|
| `AAESTRO_ACCESS_URL`, `AAESTRO_ACCESS_ENFORCER_TOKEN` | the registry — both required, or it refuses to start. So does a token a request header cannot carry: a character outside latin-1, a control character, or leading or trailing whitespace (`CFG_001`, naming only the setting) |
| `ANTHROPIC_API_KEY` | the key the proxy adds to model calls |
| `AAESTRO_EGRESS_ANTHROPIC_UPSTREAM` | where model calls go (default `https://api.anthropic.com`) |
| `OPENAI_COMPAT_API_KEY` | the key the proxy adds to `openai-compat` calls as `Authorization: Bearer`. A keyless local server still needs a placeholder. A provider key that is set but blank refuses to start (`CFG_001`) — this applies to `ANTHROPIC_API_KEY` too |
| `AAESTRO_EGRESS_OPENAI_COMPAT_UPSTREAM` | where `openai-compat` calls go — **up to, not including, `/v1`**: `https://api.openai.com`, `http://vllm:8000`, `https://gateway.example.com/llm`. No default. Set together with the key or not at all; one without the other, or a value ending in `/v1`, refuses to start (`CFG_001`). The plain-`http` rule below applies |
| `AAESTRO_EGRESS_DECISION_PROVIDERS` | decision providers the proxy terminates — a JSON object with the same shape as the configuration's `decision.providers` (`{"jev": {"kind": "jev", "base_url": "https://api.typesafe.ai", "locales": ["en"]}}`). The proxy does not read the config file, so the deployment passes the same block. Unset means no decision provider is terminated (`404`). A malformed value refuses to start (`CFG_001`, without echoing the value) |
| `AAESTRO_EGRESS_DECISION_KEY_<NAME>` | the key the proxy adds to that provider's calls as `Authorization: Bearer` — `<NAME>` is the provider name upper-cased, `-` as `_` (`jev` → `AAESTRO_EGRESS_DECISION_KEY_JEV`). A configured provider without its key refuses to start (`CFG_001`). A plain-`http` `base_url` needs that provider's `allow_plaintext: true` **and** the destination listed in `AAESTRO_EGRESS_PRIVATE_DESTINATIONS` — loopback included; the global switch below does not apply to decision providers |
| `ANTHROPIC_API_KEYS`, `OPENAI_COMPAT_API_KEYS`, `AAESTRO_EGRESS_DECISION_KEYS_<NAME>` | a credential pool instead of the single key — comma-separated keys. The proxy uses them round-robin; when a key gets `429` it rests for the response's `retry-after-ms` / `retry-after` (seconds; a date or an unreadable value means 60 s, at most 3600 s) and the same request is sent once more with the next key that is not resting. If every key is resting, the request goes once with the key that frees up first and its answer (a `429` included) comes back unchanged — no resend, even if another key frees up meanwhile. A later `429` never shortens a rest already running. A streamed response counts once its headers arrive, and the access decision is still one per request. Every key in the pool is masked in returned headers and error bodies. Setting both the single and the list form of the same provider (even with the single one empty), or a list with a blank or repeated entry, refuses to start (`CFG_001`, without echoing keys). So does an `AAESTRO_EGRESS_DECISION_KEY_*` / `AAESTRO_EGRESS_DECISION_KEYS_*` name that matches no provider in `AAESTRO_EGRESS_DECISION_PROVIDERS` — the error names the setting, not its value. The resting count per provider is the gauge `aaestro_egress_key_cooldown{provider}` (decision providers as `decision:<name>`); each switch logs a WARN with `key_id` / `next_key_id` — the first 8 hex digits of the key's SHA-256, never the key |
| `AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM` | `true` to accept plain `http` to a destination **also listed** in `AAESTRO_EGRESS_PRIVATE_DESTINATIONS` — for a test double on a private network. Each request resolves the name and connects only to a private address; a listed name that resolves publicly is refused (`502`). A public address is never reached over plain `http`, whatever the settings |
| `AAESTRO_EGRESS_PORT`, `AAESTRO_EGRESS_PROVIDER_PORT` | the CONNECT and provider listeners (default `8080`, `8081`) |
| `AAESTRO_EGRESS_MODE` | `enforce` (default) or `record` |
| `AAESTRO_EGRESS_PRIVATE_DESTINATIONS` | comma-separated targets allowed to resolve to private addresses. The private-destination rule applies only to plain `http` upstreams — an `https` upstream the operator configured gets no address check. Entries are compared as written — give a non-ASCII host in its ASCII (`xn--…`) form and an address in its standard form (`93.184.216.34`, `2001:db8::1`, with a port `[2001:db8::1]:8443`) |

Responses: a denied destination is `403` (`ACC_001`); no decision while the registry is unreachable
and nothing is cached is `503` (`ACC_002`); a malformed CONNECT authority or destination (`400`, `VAL_002`, without asking the registry) is refused before the identity is checked; a missing or unknown identity is `407` on CONNECT and
`401` on the provider listener. A host name that cannot be encoded for resolution — a label over 63
characters, an empty label (`a..b`), characters IDNA cannot convert, a
backslash (the resolver would expand a DNS escape such as `\105` into another name) — counts as a malformed CONNECT
destination. In the upstream of a model or decision provider it refuses to start (`CFG_001`, naming only
the setting), and for an `https` upstream so does an `xn--` name that does not decode to a valid one. An
upstream URL that no request can use for another reason (a control character in the path, `https://999.1.1.1`)
also refuses to start, with a different message; the exception is a leading space before `https://`, which
starts and fails each request with `502`. An upstream URL with a query or fragment — an empty one
(`https://h?`, `https://h#`) included — refuses to start as well. In the declared URL of a remote MCP server, which is read
per request, an unencodable name is `502` (`NET_001`). Other non-ASCII names in provider upstreams and MCP
URLs work and go out in their ASCII (`xn--…`) form. CONNECT is different: the request line is read as
latin-1, so a non-ASCII name sent as UTF-8 is refused or decided as another name — send the `xn--…` form. A numeric address with a trailing dot
(`93.184.216.34.`) is a malformed destination too (`400`). The ASCII form is what CONNECT decides, logs and
resolves; an address is decided and logged by its standard form (#1312). A destination whose ASCII form is a
reserved `.invalid` name (`x.invªlid`) is `403` (`ACC_001`). A malformed setting refuses to start (`CFG_001`), and so does the proxy
when its registry feed or either listener ends — run it under a restart policy.

The provider listener checks the caller before routing: a request with no identity gets the same `401`
whatever the path, method or trailing slash, and the docs routes (`/docs`, `/redoc`, `/openapi.json`)
are closed. Only `GET /v1/providers` is open. The identity is decided before the endpoint allow-list, so
a blocked endpoint is also `503` (`ACC_002`) while the registry is unreachable, and a forged identity
gets the same `401` on allowed and blocked endpoints.

**Private addresses.** The proxy sits on the external network, so it can reach what agents cannot —
cloud metadata addresses, services on the host. A destination that resolves to a private, loopback,
link-local or shared (CGNAT) address — an IPv4 one inside a NAT64 (`64:ff9b::/96`) address included — is refused unless it is listed in
`AAESTRO_EGRESS_PRIVATE_DESTINATIONS`, and the proxy connects to the address it checked, so a name
cannot be re-pointed between the decision and the connection.

**Record mode.** `record` logs a denial (`egress denied but recorded only`) and lets the call
through. Use it to surface undeclared destinations before enforcing. A missing or unknown identity,
or a registry that cannot decide, is refused in both modes — there is no agent to record.

#### Remote MCP tools

The proxy also terminates remote MCP servers (`streamable-http` with a `url`). With
`runtime.egress_proxy` on, agentd connects to `http://<proxy>:8081/mcp/<server>` instead of the declared
URL and presents its identity where the server credential was. For every request the proxy:

1. learns the agent from the identity and looks up **that agent's declaration** for the server's URL and
   `auth.token_env` — the request names only the server, so an agent cannot point the proxy's
   credential at another address;
2. refuses a `tools/call` whose `server/tool` breaks the target rule (`400`, `VAL_002`, before any decision is asked — one such call refuses the whole batch), then decides `egress` on the server's host and `mcp_tool` on `server/tool` for every `tools/call`;
3. drops the identity, adds the credential, and connects to the address it checked.

Revoking one tool refuses the next call to it and leaves the server's other tools working:

```json
{"agent": "researcher", "kind": "mcp_tool", "target": "corp/search", "reason": "incident 311"}
```

A refused tool call is answered as a JSON-RPC error (`ACC_001: mcp_tool denied: corp/search`), which
reaches the agent as `MCP_003` with the reason in `details.detail`. A batch containing a refused call is
refused whole (`403`). A server the agent did not declare is `404`.

The proxy needs two more settings for this:

| Variable | Meaning |
|---|---|
| `AAESTRO_REPO_ROOT` | the declarations, mounted read-only — without it, remote MCP calls are `404` |
| `AAESTRO_EGRESS_MCP_TOKENS` | comma-separated credential names the proxy may send to MCP servers, each set in the proxy's environment |
| `AAESTRO_REGISTRY_ROOT_<TYPE>` | a `registry.roots` entry for the declarations (`AGENTS`, `GRAPHS`, `GROUPS`, …), relative to `AAESTRO_REPO_ROOT`; unset means the default layout. The proxy does not read the config file, so the deployment passes the roots it configured. An unknown type, an empty value, or a root without `AAESTRO_REPO_ROOT` refuses to start (`CFG_001`) |

**Only listed credential names are sent.** A declaration that names another secret as
`auth.token_env` gets `502` (`CFG_002`) instead of that value. The list itself may not name secrets the
proxy holds for other purposes — `ANTHROPIC_API_KEY`, `OPENAI_COMPAT_API_KEY`, their `…_KEYS` lists or any `AAESTRO_*` name refuses to start
(`CFG_001`). A remote MCP server must use `https`: plain `http` is refused (`502`) unless
`AAESTRO_EGRESS_ALLOW_PLAINTEXT_UPSTREAM=true` **and** the server is listed in
`AAESTRO_EGRESS_PRIVATE_DESTINATIONS` — the switch alone opens nothing, so a switch left on in a
production config cannot send a credential in the clear to a public host. A server that resolves to a
private address must be listed there too, like any destination.

**Sessions belong to one agent and one server.** Every agent reaches a server with the same proxy
credential, so the server cannot tell their sessions apart. The proxy signs each `mcp-session-id` it
returns with the agent and server it was issued to, and strips and checks the signature on the way in.
A session id used by another agent, for another server, or altered is `404` — what the MCP
specification prescribes for an unknown session. The signing key is derived from the proxy's registry credential, so sessions
survive a proxy restart.

Deployments leave remote MCP credentials out of the agent's environment. Declare them in a scope as
usual (`env_allowlist` and a group or global `secrets` list) so validation can resolve them. A remote
server's `auth.token_env` may not also appear in a stdio server's `env_allowlist` — the manifest is
rejected, since the proxy-held credential would reach a process inside the container.

Not covered: stdio MCP servers run inside the agent container, so their tools are not decided one by
one — their outside effects go through the proxy's destination decisions, and local effects are not
controlled at run time.

**agentd now starts the declared MCP sessions.** The tools are advertised on the card and run from the
first task. A required server that fails stops startup (`MCP_001`), and reload keeps the live sessions.

#### MCP sidecars

A server declared with `sidecar` runs in a container of its own, owned by one agent:

```yaml
spec:
  mcp:
    servers:
      - name: browser
        transport: streamable-http
        sidecar:
          image: mcp/playwright:1.2.0   # a pinned tag
          resources: {cpu: "0.5", memory: 512Mi}
          port: 8000                    # default
          path: /mcp                    # default
        allowed_tools: [navigate, screenshot]
```

The runtime starts it before the agent under a hashed name (`aaestro-` + 20 hex characters) and removes
it when the deployment is torn down or rolled back. The address comes from the deployment store's name
table; a sidecar never declares a URL. The deployment is part of the name's hash, so two deployments of
one agent each run their own sidecar and never touch each other's. The runtime puts the addresses in
each agent container as `AAESTRO_MCP_SIDECARS` (JSON, server to host; a reserved `AAESTRO_*` key — a
manifest cannot list it), and an agent without the proxy reads its sidecar address from it (a malformed
value is `CFG_001`; without it, the agent computes the old name from `AAESTRO_DEPLOYMENT_ID`). The proxy
takes the addresses from the registry's answer (see
[`POST /v1/access/identities`](#post-v1accessidentities--enforcement-point)).

- **A network of its own.** A deployment's sidecars for one agent sit on an internal network,
  (hashed name, like the sidecar's), never on the agent network. With `runtime.egress_proxy`, the only other container on it is the
  proxy: the agent calls `…/mcp/<server>` as it would a remote server, and the proxy decides
  `mcp_tool` for every `tools/call`. Revoking one tool refuses its next call, the server's other tools
  keep working, and nothing restarts. There is no `egress` decision, because a sidecar is not an
  outside destination. Without the proxy, the owning agent's replicas join that network directly, and
  other agents still cannot reach it.
- **The proxy has to be attached.** Set `runtime.egress_proxy.container` to the proxy's container name;
  the runtime attaches it to each sidecar network under the host name of `connect_url`. A graph with a
  sidecar behind the proxy is refused without this setting (`CFG_001`), because joining the agent to its
  sidecar directly would leave the tool decisions to a check inside the agent's container.
- **Hardened like an agent.** Agents and sidecars take the same hardening set from one place
  (`runtime/spec.py`): uid 1000, a read-only root filesystem with a writable `/tmp` (also
  `HOME`), `cap-drop ALL`, `no-new-privileges`, a PID limit, and an init process as PID 1
  (`--init` — it forwards `SIGTERM` and reaps zombies, so a stop right after start does not wait
  out the grace period). Containers created before init joined the set fail the `Init` check on
  their first reattach and are treated like any other hardening mismatch. Networking differs: the agent's
  own control and optional A2A ports bind to loopback, while a sidecar has no port mapping at all.
  Undeclared
  resources default to the agent default (1 CPU, 1Gi), and each sidecar counts toward the group quota
  once, whatever the replica count. A deploy reserves the agent's and its sidecars' share before it
  starts the sidecars, so another launch during sidecar startup counts them; a failed or canceled
  launch keeps counting its sidecars until the rollback removes them (#908). A reattach after a
  control plane restart that restarts a missing sidecar reserves the deployment's sidecar share
  first, without refusing on the quota — the declared share, widened to the larger of declared and
  actual limits for sidecars still running (declared only if the limits cannot be read); adopting
  the replica swaps it for the share read back, and if the deployment ends up lost the share stays
  counted until a teardown removes the sidecar. Only agents in the deployment record get their
  sidecars restored and reserved — an agent added to the graph after the deploy is not run by that
  deployment, and its teardown would not remove them (#1041). A reattach also reserves, when it
  starts, the declared share of every replica and sidecar of the `ready` deployments it is about to
  reattach whose declarations it can read, without refusing on the quota — a launch that arrives while the reattach waits on one
  deployment counts the replicas not yet adopted and the deployments not yet reached. When a
  deployment is done (reattached, lost, rolled back, or cut short by an error or a cancel) its
  replica share is released (an adopted replica is counted by its actual share), and its sidecar
  share either passes to the sidecar restore above, if that started, or is released. A reservation
  it did not make (one already held, or one a teardown reserved again meanwhile) is left alone. An
  unreadable graph or agent manifest is not counted — only that share is skipped, with a WARN
  (`deployment not prereserved, graph unreadable` · `agent not prereserved, manifest unreadable`)
  (#1050).
- **Environment.** Only the server's `env_allowlist`, plus the owning agent's `HTTPS_PROXY` when the
  proxy is on, so the sidecar's outside calls are decided per destination under the agent's identity.
  Without the proxy a sidecar has no way out.
- **Plain http, private addresses only.** A sidecar carries no credential (`auth` is rejected for
  sidecars), so the proxy calls it over `http`, and only at an address that resolves privately.
- **Teardown and upgrade.** A teardown removes the deployment's sidecars and network. One it cannot
  remove, list or read the label of (or the deployment's own network it cannot remove) is left, and the
  deployment becomes `lost` (a rolled-back start
  does the same); tear it down again. The deployment's rows in the name table are dropped when it ends
  `stopped` or `failed` and kept while it is `lost`. Sidecars started before deployment ids carry the old
  names (`aaestro-<agent>--mcp-<server>`); see the [upgrade runbook](runbooks/recovery.md#upgrading-to-per-deployment-names).
- **Restarts.** Docker restarts a sidecar that exits with an error, up to five times. After a control
  plane restart, reattach brings back a sidecar that is gone or stopped, or that no longer matches
  its start arguments (hardening, networks, mounts). If it cannot, the deployment becomes `lost`
  ("mcp sidecars not restored"), nothing is attached, and its agent identities are revoked.
  A new sidecar is checked against its start arguments before it starts, the same way (`RT_001`,
  `kind: hardening`). agentd waits up to about ten seconds for a sidecar that is still starting; a
  remote server is not waited for.

### A2A enforcement

Without a registry, a callee checks an HMAC token signed with a key the runtime gives **every
agent in the graph** — any of them can mint a token claiming to be any other. With a registry,
the callee decides each call itself:

1. The caller asks the registry for a **ticket** for one callee, authenticating with its own
   identity. The ticket lives five minutes and is reused until thirty seconds before it expires.
2. The caller sends the ticket in `x-aaestro-a2a-ticket`. Its identity never leaves for the callee.
3. The callee's A2A server sends the ticket to the registry, authenticating with **its own**
   identity. The registry refuses a ticket issued for another callee, a ticket whose caller
   runs in another deployment than the callee (direct cross-deployment calls are refused, except
   to a permission agent; #933), an expired one, and one whose caller identity was revoked; otherwise it decides `a2a` for (caller, callee).
4. A denial — or no decision while the registry is unreachable and nothing is cached — is
   `A2A_004`, before the task reaches the agent. The callee caches decisions, follows the change
   feed with its own identity, and never keeps one past the ticket's expiry.

What this gives you:

- **Revoking a connection applies to the next call** of a running caller; lifting it restores
  calls without a redeploy. Nothing restarts.
- **Skipping the caller's own check does not help.** A caller that calls a port directly with an
  edge token, with another agent's name, or without a ticket is refused by the callee.
- **A ticket is useless elsewhere.** It is not an identity: the Memory Service does not accept it,
  and another agent rejects it because it names a different callee.

The caller still checks the declared connections first — it spares a round trip and gives a clear
`A2A_004` locally — but that check is a convenience, not the boundary.

With or without a registry, an agent's A2A port answers two things only: the agent card
(`GET /.well-known/agent-card.json`, readable without a credential) and JSON-RPC on `POST /`.

- **Only new tasks are taken.** `SendMessage` and `SendStreamingMessage` are the only requests
  served, and the caller is checked before a task is created — a request without a valid token or
  ticket costs the callee no task and never reaches the agent.
  A refused send is answered with `-32004` and a fixed message that carries only the code and the
  callee — `[a2a:A2A_004] a2a call not admitted by planner`, or `[network:ACC_002] …` when the
  registry could not be reached. The caller name in the request headers is an unverified claim, so
  it appears in neither the answer nor the logs, and the refusal is not logged at ERROR — except `misconfigured`, where the registry rejected the
  callee's own credential, which needs an operator: it is logged at ERROR once when the state turns
  bad (again after the registry freshly admits a later call — a cached
  decision does not count) and only counted after that (#744, #773). A caller that
  passed the credential check is still refused before a task is created when its body is malformed
  (`[validation:VAL_001]` / `[validation:VAL_002]`) or its delegation chain is too deep
  (`[a2a:A2A_005]`) — the same `-32004` answer, counted as `malformed` / `too_deep` (#773).
- **Request bodies are capped at 1 MiB** (`A2A_BODY_MAX_BYTES`). The cap is checked before the caller
  is. The answer is `-32600` ("request body too large") over HTTP `200`, counted as `malformed` only,
  and it closes the connection (`connection: close`, #744). For an oversized request alone, the server
  then checks the caller from the headers (nothing is counted or logged for that check) and discards
  the rest only for a caller it accepts, within the bounds in [Errors](#errors). If the caller is not
  accepted or cannot be judged, it stops reading. A calling agent does not send an oversized
  delegation at all (`VAL_002`, `too_large`; not retried and not counted by its circuit breaker).
- **Tasks cannot be read back or cancelled.** `GetTask`, `ListTasks`, `SubscribeToTask`,
  `CancelTask`, the push-notification config requests and `GetExtendedAgentCard` are refused with
  "This operation is not supported" (`-32004`). The answer is the same for every caller and for
  any task id, so it does not tell whether a task exists.
- **A delegated task stops when its caller stops waiting.** The message carries the caller's
  deadline (`config.timeout_s` — the caller's A2A call timeout, 120 s by default). The callee only
  shortens its own task limit with it, never extends it, and a task past it fails with `TO_001`.
  A deadline that is not a positive number is `VAL_002`.
- **A delegated task shares the callee's task limit.** It waits for a slot under
  `max_concurrent_tasks` like a Control API task, and a draining agent does not start it. A task
  refused before it started — its deadline passed while waiting for a slot (`TO_001`), or the agent
  is draining (`RT_005`) — carries `details.started: false`, and the caller gets it as `A2A_001`
  (retryable). A failure after the task was sent is `A2A_003` (not retryable, counted by the circuit breaker) — whether the task started is unknown: a response that ends without a terminal task state, a call timeout, a connection cut mid-stream, an unparseable stream frame. Only a transient failure before the task was sent (the connection could not be made, the AgentCard answered 5xx / 408 / 429, the stream request was refused with 408 / 429 / 503, a raw socket error treated as a failed connect — `ECONNREFUSED` / `EHOSTUNREACH` / `ENETUNREACH` / a DNS failure; the latter two can rarely occur after connecting, which is accepted) is `A2A_002` (retryable). A permanent error (a 4xx, an unparseable AgentCard) is `A2A_003` without `details.cutoff` — resending gets the same answer; any other 5xx on the stream is a cutoff. A failure after the task started stays `A2A_003`, even when the callee marked it
  retryable: it may have had side effects. While a task waits on a peer it gives its slot back, so a
  delegation that calls back into the same agent does not deadlock.
- **A message cannot be addressed to an existing task.** A send that names a `taskId` is refused
  the same way; every delegation is a new task.
- **The task store keeps no finished task.** It holds a task only while it runs; once the task
  completes, fails or is refused, the store drops it — the result travels in the response and
  nowhere else. An agent run that ends by cancellation from inside the agent is answered as a
  `canceled` task, so the SDK's internal registry of active tasks lets it go too (#420).
- **Refusals are counted on the callee.** `aaestro_a2a_refusals_total{callee, reason}` counts the
  requests the callee turned away — `no_credential`, `denied`, `unreachable`
  (the registry could not be reached — the caller gets a retryable `ACC_002`, not `A2A_004`), `misconfigured`
  (the registry rejected the callee's own credential — an operator fix, logged at ERROR once per state change), `malformed` (an over-long ticket counts here too), `too_deep`, `unsupported`. Requests the SDK
  rejects with a JSON-RPC error code are counted too (#724): unparseable JSON, a request that is
  not JSON-RPC, invalid params and a wrong `A2A-Version` as `malformed`, an unknown method as
  `unsupported`. They are counted by the response code, so the same codes raised by the SDK after
  the guard admitted a request count as well. Besides the size cap above, four refusals are answered before the request reaches the SDK
  and before the caller is checked, all counted as `malformed` and none carrying the received value: an unparseable body
  (`-32700`, `id: null`), a batch — any top-level array (`-32600`, `id: null`, #1296), a request `id` with an unpaired surrogate (`-32600`, `id: null`, #1277), and `params` with an
  unpaired surrogate anywhere, keys included (`-32602`, #1296). A request the
  SDK itself refuses keeps the SDK's error code and the request `id`, but the rest of the error is replaced by a fixed
  one per code — the SDK would echo received values in `data` or `message` (#1304). For those requests, the SDK's per-request logs (ERROR with a traceback for some) are dropped — the
  metric does the counting. The SDK's internal errors are still logged at ERROR. The caller's name is not a label: it is an unverified claim. The agent card on
  both the Control API and the A2A port advertises no push notifications, since the server refuses
  every push configuration request.

### `POST /v1/access/a2a/tickets` — any agent

```json
{"callee": "planner"}
```

`201` with `{"ticket": "...", "callee": "planner", "expires_at": 1789381500.0}`. A ticket is proof
of identity, not permission: it is issued even for a revoked connection, and the callee refuses
the call. A bearer that is not a live agent identity (unknown, revoked, or the enforcer token) is
refused before routing with the `401` of [Authentication](#authentication); the control plane
token reaches the route and is `403` (`ACC_001`). An unknown callee is `404`.

### `POST /v1/access/a2a/verify` — the callee

```json
{"ticket": "<the ticket the caller sent>"}
```

```json
{"agent": "researcher", "decision": "allow", "decided_by": "declaration", "version": 42,
 "valid_until": 1789381500.0}
```

A ticket that is not for this callee, whose caller runs in another deployment than the callee
(except for a permission agent; #933), expired, forged, or from a revoked caller is `200` with
`"agent": null, "decision": "deny", "decided_by": "invalid-ticket"`. The bearer must be a live
agent identity — otherwise the `401` of [Authentication](#authentication) before routing, or
`403` (`ACC_001`) for the control plane token.

### `POST /v1/access/a2a/runs` — the callee

```json
{"ticket": "<the ticket the caller sent>", "run_id": "<the delegated task's run_id>"}
```

```json
{"agent": "researcher", "node": true, "version": 42, "valid_until": 1767225600.0}
```

Whether the caller behind the ticket is a node of that run (#765). A delegated task's `run_id`
is chosen by the caller, so the callee carries it on its memory access (skills and
`memory_search`) only when this answers `"node": true`; otherwise the task still runs, without
the run. The ticket is checked as in `verify`. A ticket that is not for this callee, expired,
forged, or from a revoked caller, a run the caller is not a node of (unknown or `direct-`), and a
caller whose ticket identity belongs to another graph's deployment are all `200` with `"node": false` — the answer is cached
like a decision. `valid_until` is the ticket's expiry (epoch seconds, `null` when the ticket is not
usable): the answer rests on the ticket, so the callee never uses a cached participation past it,
even while the change feed is healthy. A `"node": true` without `valid_until` is treated as a
malformed answer (not a node). Upgrade the control plane (the registry) first: an older registry
answers `"node": true` without `valid_until`, and a newer enforcement point then logs
`access registry answer malformed` (ERROR) on every such call and drops
`aaestro_access_registry_reachable` to 0 until the registry is upgraded. A malformed `run_id` is `400` (`VAL_002`). The bearer is the callee's own
identity, as in `verify`.

### `POST /v1/access/a2a/deliver` — the callee

```json
{"ticket_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "run_id": "<the delegated task's run_id>", "a2a_task_id": "<task id>", "output": {"findings": "…"}}
```

```json
{"output": {"findings": {"summary": "…", "artifact_ref": "artifact://orchestrator--delivered/…", "tokens": 9120}}}
```

The body is `{ticket_hash, run_id, a2a_task_id, output}` (`ticket_hash` is 64 hex characters of sha256;
a `caller` or deployment field is refused with `400`). The callee hands a completed A2A answer's
`output` here before replying, when its connection declares a `response_budget` (#372); the callee knows which callers are budgeted from the runtime's
`AAESTRO_A2A_BUDGETED` (names only — the budget values are the control plane's). The control plane
applies the budget of the `caller → callee` connection in the caller's graph and returns `{"output": …}`:

- Within budget (or no budget), `output` comes back unchanged. Over budget, the biggest top-level
  values are replaced by `{summary, artifact_ref, tokens}` (`reference`, the summary is the first
  200 characters) or `{summary, tokens}` (`truncate`); `fail` is `VAL_002` (`details.kind: budget`).
  If several connections join the same two agents, the smallest `tokens` wins.
- `reference` writes the original into the **caller's** delivered directory, in the caller's
  deployment (see above; for a cross-deployment call, the caller's side), so only the caller can read
  it. Without `orchestrator.state_artifact_root` or a deployment, it is `GRAPH_001`. A reference in
  the answer to an original the callee itself received is copied into the caller's directory and
  rewritten; a reference with no original behind it is treated as a raw value and budgeted again.
- The bearer is the callee's own identity. The caller, its deployment and its graph are not claimed
  by the callee: they come from the registry's record of the ticket this callee verified (allowed),
  kept until the ticket's expiry plus the longest task deadline (`VERIFIED_TICKET_KEEP_S`). A missing
  or expired record, another callee's record, an invented hash, a revoked caller, or no connection
  from the caller's graph is `403` (`ACC_001`). The A2A entry (registry mode) passes the verified
  ticket hash along; a task without a ticket fails with `ACC_001` instead of sending the original.
  A permission agent called across deployments has no connection budget: its answer goes out as is (#933).
  The body limit is 4 MiB; a callee does not send a larger one (`VAL_002`, `too_large`).
- Delivery failure fails the task: the callee never sends the original instead. The task's
  remaining time is the deadline (`TO_001`).
- A deployment in token mode (no registry) that declares a `response_budget` is refused with
  `VAL_002` (at deployment, re-attach and restart alike) — the caller name there cannot be trusted.
- Upgrade the control plane (this route) first. A budget is added to a running graph by
  redeploying it: the callee's env is fixed at start, and a callee on an older agentd image ignores
  it and answers without a budget (rebuild custom images on the new base).

## Operational notes

- **An agent can run in several deployments.** Every deployment has its own containers, sidecars,
  tokens and A2A ports, and a run is bound to the deployment it was submitted to (`deployment_id` in
  the run record). Only volumes are shared, by agent name. A direct request to an agent that more than
  one deployment runs has to name one (see [direct requests](#direct-requests)).
- **Editing is blocked while deployed.** This is deliberate: the containers were built from a
  specific declaration, and letting the file drift would make the deployment unreproducible.
- **Modifying a live system** means: deploy the new version, then tear the old one down.
  In-place patching of a running deployment is not supported.
- **Restarts reattach.** On startup the control plane matches its records against Docker and
  picks the containers back up, health monitoring included. Records whose containers are gone
  become `lost` rather than being deleted quietly. Reattaching also reserves the recorded A2A ports,
  so a new deployment cannot be given a port a surviving container still holds; a `lost` deployment
  keeps them until its containers are actually removed (a recorded port already held by another
  replica makes the deployment `lost`). The containers of a deployment that is not picked up — one
  interrupted while `starting`, or one that is `lost`, whether it already was or this reattach marked it — are left
  in place. They are found by agent label and kept only when their
  `aaestro.deployment` label names that deployment. The ones running at the reattach count toward the host and group quota and the
  deployer's limits until they are removed; an exited one holds no share of its own (its sidecars still count), so after a host restart the `lost` deployments'
  exited agents do not block a redeploy. The state is read once, and one that cannot be read counts as running (WARN
  `left agent container state unreadable; counted as running`). Running or not, their A2A port
  (label `aaestro.a2a_port`) is reserved, and the next stop of the agent (a teardown) or the next
  start of that replica removes them. Counting is all: they get no traffic, no health monitoring and no
  identity back. Each counts as the larger of its declared and actual limits. If the limits cannot be read it counts by its
  declaration (WARN `left agent container limits unreadable`, `counted_by`); if the manifest cannot be read, by its
  actual limits toward the host total and the deployer's limits only (WARN `left agent manifest unreadable; its
  containers counted by their limits`); if neither can be read it is not counted, but the teardown still removes it. A container without the label (started before it existed) is
  not kept; a warning names it, and tearing the deployment down still removes it. A teardown that
  cannot remove such a container leaves the deployment `lost` instead of `stopped`.
  A damaged row stops only what it belongs to. A deployment record row with an unreadable column (broken JSON, wrong type,
  text that is not UTF-8, unknown status) reads as `lost` whatever status was stored, `stopped` included — in the list, in a
  single read and in the deployment count. Its `error` is `deployment row could not be decoded: <column names>`; it is not
  reattached, its identities are revoked at startup and the ERROR `deployment row could not be decoded; kept as lost until
  torn down` (`deployment_id`, `columns`, `error_code`) is logged. The row is not rewritten until teardown:
  `DELETE /v1/deployments/{id}` finds the containers by the `aaestro.deployment` label (adding their agent names to those read
  from the row and `container_names`), removes containers and sidecars and records `stopped`; damaged `container_names` rows
  are rewritten on the way. If the containers or their labels cannot be read, or one has no agent label, only the identities
  are revoked, the row stays and the request fails with `STOR_003` (`containers of a corrupted deployment could not be
  identified`). A deployment whose `graph` column is unreadable does not keep its graph declaration `in_use` (agent
  declarations stay protected when their names are known). A record whose `deployer` is unreadable shows as the operator's. A deployer
  whose limits row is damaged is handled the same way for their `ready` deployments only (see the limits paragraphs under Authentication). A row
  whose deployment id is not text, or a failure of the whole store, stops startup (`STOR_003`). See the
  [recovery runbook](runbooks/recovery.md#deployment-stuck-in-lost).
- **A cancelled start still being cleaned up keeps its ports.** When a deploy fails or is cut
  while a container is still being created, the engine finishes cleaning that start up in the
  background; until then the container may still appear and its A2A port stays reserved. The
  rolled-back deployment is recorded `lost` rather than `failed`. A new deployment of the same agent
  is not blocked — it gets its own names. Wait for the cleanup to finish, then tear the `lost`
  deployment down (it becomes `stopped`; a container the cleanup could not remove is removed by that
  teardown). A teardown before the cleanup ends leaves it `lost`.

## CLI equivalents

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
| `POST /v1/agents` | `aaestro agent-create <file>` (prints the issued key; `--json`) |
| `POST /v1/graphs` | `aaestro graph-create <file>` (prints the issued key; `--json`) |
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

`run-decide` without `--gate` first reads the gate the run waits on and decides that one; `--by` defaults to
`operator`. `aaestro run --deployment …` that is waiting for the run stops when the run becomes
`waiting_human` and exits with code `3`, neither a success nor a failure — decide with `run-gate` and `run-decide`.

These commands take `--control-url` and `--control-token` (or `AAESTRO_CONTROL_TOKEN`).
`agent-push` reads a directory, skips cache directories such as `__pycache__`, and refuses
symbolic links. `agent-build --wait` exits non-zero when the build fails and prints the log
tail. `agent-invoke` sends a synchronous direct task, waits for the task timeout plus a margin,
prints `run_id`, `task_id`, `agent`, `status`, `output`, `usage` and `error`, and exits non-zero
unless the status is `completed`. `--input` (here and on `run`) must be a JSON object whose
numbers are finite — `NaN`, `Infinity` and numbers that overflow to infinity (`1e400`) are a usage
error (exit `2`) and nothing is sent. It cannot cancel the task mid-flight (the run id arrives with
the answer) — to cancel, send the task with `stream`, which gives the id first in the
`x-aaestro-run` response header, and use `POST /v1/runs/{run_id}/cancel`.

`agent-tasks` prints the server's answer as is (`tasks`, `unreachable`, `agentd_outdated`, and `skipped` for
the all-agents listing); `--deployment` needs an agent. `agent-steer` only queues — it prints the receipt and
the `agent-steer-status` command to check the outcome; an unsupported executor (501) and an ambiguous target
(`ambiguous` · `replicas_unanswered`, with the candidate `tasks`) exit non-zero, the latter with a hint: resend
with `--task <ref>` when candidates are listed, or rerun `agent-tasks` once the replicas recover when
`replicas_unanswered` comes with an empty candidate list. `agent-steer-status` prints `record: null` with a note only when no answering replica has the record and some replicas did not answer; a record found on one answering replica is returned even if others did not answer.

`session-create` puts only the flags you give into the session target; `--compactor` and
`--compactor-template` go together (one without the other is a usage error, exit `2`, and nothing is
sent). Every other check is the server's — a refused target comes back as the server's `VAL_002`.
`session-send` sends `--followup new_run` unless you give another value. The session commands print
the server's answer as is; a typed server error prints its `error_code` and exits non-zero. A session
id that is not one path segment (`a/b`, `.`, `..`) is refused with `VAL_002` before anything is sent.
The message text is never printed back in an error.

`aaestro validate` is deliberately absent from that table: it is a **local** command that
reads the repository directly and takes no control-plane flags. `POST /v1/validate` is the
remote equivalent, and it validates a draft you have not saved. See the
[root README](../../README.md#commands) for the full command reference.
