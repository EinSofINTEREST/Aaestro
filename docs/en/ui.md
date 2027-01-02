# Web UI

**[한국어](../ko/ui.md)** | English

The Control Plane serves an operator UI at `/ui`. It exists so that assembling, deploying,
and running an agent system is a thing you do in a browser rather than a sequence of `curl`
calls. There is no build step and no second process — the page ships with the package and
talks to the [Control Plane API](api.md) over `fetch`, nothing else. It never touches the
filesystem or Docker; anything the UI can do, the API can do.

```bash
python -m aaestro.orchestrator      # serves both the API and the UI
```

Open `http://127.0.0.1:8700/` — `/` redirects to `/ui/`.

## Connecting

The page loads without a token. Whether it can read anything without one depends on the
control plane.

**Log in** (#1101). When the control plane has an account file (`orchestrator.login_users_file`),
the header shows **아이디** and **비밀번호** fields and a **로그인** button. A correct login sets a
session cookie; the header then shows your account name and a **로그아웃** button, and the page
loads its data. The session has the same rights as the control token and lasts
`orchestrator.login_session_ttl_s` (12 hours by default). When it ends — expiry, logout, or a
control plane restart — the next protected call gets `401`, whichever part of the page made it (the
running-tasks refresh included), and the login form comes back with 로그인 필요. A successful login
drops any token saved under **토큰으로 연결**, so a stale token cannot shadow the new session. **로그아웃** also
forgets a token entered under **토큰으로 연결**, so nothing stays signed in. When a
session ends (logout or `401`) the page reloads itself, so nothing of the previous account's
screen — editor forms, loaded declarations, lists — stays behind; the reason is shown in the
indicator after the reload. The same holds when a `user` session expires and when you log in or sign up while connected with a token. If the control plane cannot read its account store (`unavailable` in `GET /v1/login`), the page cannot tell an ended session from an outage, so it keeps the screen as it is. While there is no session, the periodic refreshes send no requests. Five wrong attempts
for one name within 15 minutes lock that name until the 15 minutes are over. Accounts
are made with `aaestro login-hash` (see the [site runbook](runbooks/site.md)).

**Sign up with an invite code** (#1106). When the control plane opens signup
(`orchestrator.signup_enabled` with `orchestrator.account_store`), the header also shows
**초대 코드로 가입** while nobody is logged in. Open it and fill **초대 코드**, **아이디**
(lowercase letters, digits, `_` `.` `-`, 1–64 characters; not `.` or `..`) and **비밀번호** (12–1024
characters), then press **가입**. A successful signup logs you in as a `user` account: the header
shows the name and **로그아웃**, and the indicator reads 로그인됨 (일반 사용자). A `user` session
cannot read operator data, so the page loads nothing else, and its `401`s from operator routes do
not sign it out. A refusal shows its reason under the form (see Troubleshooting) and clears the
password field. The invite code is not stored. Operators issue codes in the **계정** tab.

**Connect with the token.** Under **토큰으로 연결**, paste the control token into the **토큰**
field and press **연결**. When the control plane has no account file this is the only way in, and
the section is open from the start. A token, when set, is sent instead of the session. When no
token is configured at all (allowed only on a loopback bind) the API is open and the page loads
its data straight away. The indicator reports the result:

| Indicator | Meaning |
|---|---|
| 미연결 | nothing has been submitted yet |
| 연결됨 | the session or the token works; catalog, deployments, and runs have loaded |
| 로그인 필요 | login is on and there is no valid session or token (`401`) |
| 로그인됨 (일반 사용자) | a signed-up `user` account is logged in; operator data is not loaded |
| 로그아웃됨 | you pressed **로그아웃** |
| 토큰 거부 | the token is missing or wrong (`401`). When login is on and a session is active, that rejection does not sign the session out — its name and 로그아웃 stay shown |
| 연결 실패 | the control plane is unreachable |

The token is kept in `sessionStorage`, so it survives a reload and disappears when the tab
closes. It is never written to disk. The session cookie is `HttpOnly`, so the page's scripts
cannot read it.

## The eight tabs

### 카탈로그 — what you can build with

Four lists: agents, graphs, groups, and modules. Selecting an agent or graph shows its parsed
declaration; selecting a group or module shows its catalog entry.

The module list includes skillsets, promptsets, memorysets, skillpacks, and decisionsets.
Catalog warnings, including skillpack warnings, appear below the lists with a warning label.
If one module type cannot load, the other catalog lists still refresh. The failed type has no
entries in the list, and its type, error code, and message appear below as a catalog problem.

Declarations that failed to parse appear in a separate list at the bottom with their file
path, error code, and message — a schema violation also lists each offending `field: problem`
(never the value), and an unreadable file shows where and why — rather than being silently missing. That distinction matters: an empty
agent list means "none declared", while a problem entry means "this file needs fixing".

### 그래프 편집기 — wiring

A form, not a canvas. The metadata block covers name, version, description, mode, goal, and
the state — its fields as JSON (`{"query": {"type": "string", "required": true}}`), or the
deprecated schema reference; three tables below it hold the moving parts:

- **노드** — an id plus the agent it binds to. The agent comes from a dropdown of the
  catalog, so a node cannot point at something that does not exist.
- **엣지** — `from`, `to`, an optional condition (an expression such as
  `state.needs_research`, see [modules.md](modules.md)), and `max_iterations` for cycles.
- **connections** — the A2A allowlist. Declaring `caller`/`callee` is what permits one agent
  to delegate to another at runtime; without it the call is refused.

Choosing `service` mode reveals the idle policy fields — a service graph without backoff
would spin the model in a busy loop, so the fields are required for that mode.

Description and goal use vertically resizable multiline fields. Saving preserves internal
line breaks and trims leading and trailing whitespace. Idle delays accept fractional seconds;
validation requires `min_delay_s > 0` and `max_delay_s >= min_delay_s`.
`max_failure_streak` remains an integer of at least 1.

**검증** sends the draft to `POST /v1/validate` and lists every finding with its check name
and code. **저장** validates first and refuses to write if anything fails, so an invalid
graph never reaches disk through the UI. A new declaration is created through `POST /v1/agents` /
`POST /v1/graphs` and the editor keeps the key the server issues (the key field is read-only — there is no name to type, #1133, #1136;
it shows the issued key after the first save); an existing one is updated with `PUT`. The
human-readable **표시 이름** (`metadata.display_name`, up to 64 characters) is a separate
field that can be edited at any time.
Validation (validate) warnings appear in amber and do not block saving or deploying; they are separate from the build warnings on the deploy tab, which do lock deployment.

**카탈로그에서 불러오기** loads the graph picked in the dropdown beside the button (no name
prompt) and bumps its patch version, because saving changed content under the same version is
refused — the version is how a deployment stays reproducible. **새로 만들기** clears the form
so that the next save creates a new declaration with a new key.

Wherever the UI lets you pick or lists an agent or graph — the catalog lists, the node agent
dropdown, the load dropdowns, the deploy graph, the deployment and run tables, the run
deployment dropdown, the permissions agent, the steer target and running-task tables, and the
unbuilt-image warning — it shows `표시 이름@버전`; the option's value stays the key. Without a
display name the key is shown. When names collide within one list, ` · ` and the leading part
of the key is appended; its length is the shortest that tells the colliding keys apart (at
least 8 characters).

Saving keeps what the form has no field for, as declared and without cleaning it up: a node's
`model` override (explicit `null`s included), `retry`, `timeout_s`, or subgraph target (`graph:`),
`spec.memory`, `state.checkpointer`, and the service `idle.multiplier`. Other displayed values
(nodes by id, edges, connections, mode, goal, state, idle delays) come from the form, so a
row deleted in the form stays deleted.

Untouched `input_map` and `output_map` fields keep their original values and types. Non-string
values are displayed as JSON after `key=`. A map that cannot round-trip exactly through the
`key=value` text format is read-only, with a visible explanation beside the field; saving keeps
the original map even if the field's text changes. This includes non-string values, keys or
values containing `,` or `=`, empty string values, and whitespace that the text parser would
remove. Maps that round-trip exactly remain editable; edited fields are parsed as `key=value`
string pairs. Map fields retain the source loaded into them; **새로 만들기** drops that source,
so a new graph starts from the form alone and copies no hidden declarations or maps.

Hidden node declarations are matched by id: renaming a node's id in the form
makes it a new node, and its hidden declarations (`model`, `retry`, `timeout_s`) do not follow.
The base for hidden declarations is the loaded declaration; **새로 만들기** starts without a
base, so the new graph is built from the form alone (hidden declarations are not copied and a
subgraph node must be bound there again). After a successful save the saved document becomes the base for the next one.

### 에이전트 편집기 — manifests

The same shape for agent manifests: metadata and group, the model, module references, and the
runtime block (image, entrypoint, `env_allowlist`, whether A2A is exposed).

Declarations the form does not cover (`model.fallbacks` · `retry` · `circuit` · `effort` ·
`max_tokens`, `mcp`, `runtime.resources` · `egress` · `volumes`, `a2a.capabilities`, …) are kept
on save, so the editor lists them in a read-only **declarations not in the form** block (JSON) under
the form (including a memory space's `as` and `mode`). The block shows the declaration a save
would start from: the loaded agent's. It is hidden after **새로 만들기**, which starts without a base.
Because they are kept, changing the model leaves the hidden `fallbacks` in place: when the declaration has hidden `fallbacks`, a warning
appears as soon as the model changes, and a second one when the new primary equals a hidden fallback (the
server would refuse it as `fallback repeats the primary`) — remove that entry from
`model.fallbacks` through the API or CLI. Top-level schema defaults the server fills in for a block the agent does not declare (`runtime.resources`, `replicas`, `a2a.capabilities`, a memory space's default `mode`, …) are not listed, so an agent with nothing outside the form shows no block; a memory space deselected in the form is dropped too, since saving removes it. Defaults inside a block the agent does declare (volumes, MCP servers, `decision`, …) are still shown as they are. The block is display only and shows no secret values (a
manifest holds key names only).

The key field is read-only here too, and **표시 이름** and the load dropdown with **새로 만들기**
work as in the graph editor (the load dropdown lists agents).

The description also uses a vertically resizable multiline field; saving preserves internal
line breaks and trims leading and trailing whitespace.

Module references are dropdowns built from the catalog's published versions. There is no free
text and no `latest` — every reference is pinned to a version that exists.

#### 빌드 재료 — custom agents

Below the manifest form is the material editor. It works on the **saved** agent named in the
form, at its current version, so save the agent first.

1. **재료 불러오기** loads what the store holds for that version and shows the build status.
2. **+ 파일** adds a row: a path and its content. Paths must be `Dockerfile` or under `src/`.
   A path that breaks the rule is listed in red **as you type**, and **재료 저장** refuses to
   send anything while one is listed.
3. **재료 저장** stores the rows. Leave the `Dockerfile` out to build on the skeleton, which
   puts `src/` on the import path — set **entrypoint** to `agent:MyAgent` to run a class from
   `src/agent.py`. Leave **image** empty: a custom agent runs as `aaestro/agent-<name>:<version>`,
   and naming a different image makes deploys refuse it.
4. **빌드** submits the build and follows it until it ends:

| Status line | Meaning |
|---|---|
| 재료 없음 | no materials — a declarative agent, nothing to build |
| 아직 굽지 않음 | materials saved, never built |
| building | the build is running |
| built | the image exists and deploys may use it |
| failed | Docker's output tail opens below the line — the cause is at its end |

A version's materials cannot change once saved. To fix a failed build, bump the version, save
the agent, then save and build the new materials. When a graph already references the agent,
change both together through `PUT /v1/declarations` (both already exist), because saving either one alone breaks
the reference.

Loading another agent, **새로 만들기**, deleting the agent on screen and logging out all empty the
material rows and the build status, and a slower response of the agent you left never repaints them.
Materials of a loaded agent are not filled in for you — load is a patch bump, so save first, then
press **재료 불러오기**.

### 배포 — containers

Pick a graph, press **배포**, and the row appears with each agent's container id, ports, and
the deployment status (`starting` → `ready`, or `failed` with the reason). **해체** drains
and stops the containers; the record stays visible as `stopped`.

Picking a graph also checks its agents' builds. If one of them has materials but no `built`
image for its version (or a `built` record under a different tag than a deploy would run), the tab lists it under the form and disables **배포** until it is
built. The control plane enforces the same rule on its own (`409`, `RT_012`); the tab just
shows it before you press the button.

Two refusals show up here often, and both are the system protecting a live deployment:

- Deploying a graph whose agents already run under another deployment is refused (`409`).
  Tear that deployment down first.
- Saving an agent or graph that a live deployment uses is refused in the editors. To change a
  deployed system: deploy the new version, then tear the old one down.

### Run — driving it

Pick a ready deployment, give the initial state as JSON, and submit. The submission returns
immediately with a `run_id`; the table polls until the run finishes and then shows the final
state.

Rows carry the controls that apply to their state: **보기** for the full record, **drain**
for a running service run (it stops after the current iteration), and **재개** for a run that
is `halted` or `failed`. What resuming means depends on the mode — a service run continues
from its last iteration, a mission run from its last checkpoint. See the
[API reference](api.md#post-v1runsrun_idresume) for the exact contract.

#### 실행 중 작업 — steering a running task

Below the runs table, **실행 중 작업** lists every task the agents are running right now
(graph nodes, direct requests and peer tasks), refreshed every two seconds while the Run tab
is open: agent, deployment and replica, source, run and node, turn, and phase. A note above
the table says when some replicas could not be asked. The **컴팩션** column (between the phase and
**개입** columns) shows the conversation-compaction count and last step (`compactions` ·
`last_compaction`), e.g. `2회 · 요약 (임계) t5 · 18,400→6,100` (count · last stage · trigger · turn ·
estimated tokens before→after); it is empty when there has been none. Running tasks only — once a task
ends they are gone (logs and the metric keep them).

To steer, pick one task, write one instruction and press **개입**. The instruction joins the
conversation at the next turn boundary — it does not interrupt a model call. The sent
instruction appears in the table below with its state: `queued` until the agent applies it,
then `applied (turn N)`, or `dropped (reason)` if the task ended or ran out of turns first.
There is no bulk steer: one task, one instruction.

The input is disabled, with the reason next to it, when the selected task cannot take an
instruction — a decision-node task, a task at its turn limit, a full queue, a task still
waiting for a slot — or when its executor answered that it does not support steering. See
[Agent task and steer routes](api.md#agent-task-and-steer-routes) for the contract.

#### 승인 게이트 — deciding a paused run

A run whose status is `waiting_human` is paused at an approval gate. Press **보기** on that
row — or watch a run you just submitted until it stops there — and an **승인 게이트** panel
opens under the run detail. It shows the gate's node id, its kind (`before` — the node has
not run yet; `after` — the node has run and its output is held back from the state), the
iteration, when it was requested and its deadline if it has one, and a per-field state
preview (field, preview, estimated tokens; a value cut at 2000 characters is marked
"(잘림)"). For an `after` gate the preview is the state with the held node output applied.

Three actions decide the gate: **승인** (approve), **수정 후 승인** (edit — type a JSON object
into the input and it is sent as the `state_patch`) and **반려** (reject — the run ends as
`stopped`). The decider name `by` (default `operator`; a claim for the audit trail, not an
authenticated identity) and an optional `reason` (up to 1000 characters) are sent with the
decision. A value that is not a JSON object is refused before anything is sent.

Once the decision is accepted the panel closes and the run detail and the table show the new
state; after approve or edit the run keeps going and the screen follows it until it ends or
reaches the next gate. A failure shows as a line under the panel
while it stays open: `VAL_002` (400) for bad input, `GRAPH_006` (409) when the gate was
already decided, is a different gate, or the run is no longer waiting — on a 409 the screen
re-reads the run and the gate. If the re-read shows the run is no longer waiting, the panel
closes and the message moves to the status line at the top of the screen. If the gate closed
before the panel opened (it expired, or another operator decided it), there is no panel: the
status line says the gate is no longer open and the run is re-read. A waiting run has no **재개** button: only a decision continues it. See
[`GET /v1/runs/{run_id}/gate`](api.md#get-v1runsrun_idgate) and
[`POST /v1/runs/{run_id}/decisions`](api.md#post-v1runsrun_iddecisions) for the contract.

### 세션 — conversations that keep their history

A session is a conversation with one graph or agent: the control plane keeps its turns, queues
the messages, and submits each one as a run. The tab is for operators; a user-role login does
not see it.

**새 세션** at the top creates one. Pick the target kind (`graph` or `agent`) and a name from
the ready deployments (a graph target needs a `ready` deployment; an agent target also takes a
`degraded` one), optionally a deployment (needed only when the same name runs in more
than one), the required `input_key`, and optionally `history_key` and `result_key` (graph) or
`reply_key` (agent). Empty optional fields are not sent. After **만들기** the list refreshes
and the new session opens. When no deployment is ready the form says so and cannot be sent.

The list shows each session's id, target, status, active run and last activity. **보기** opens
the detail: a summary line and the turns in order — sequence, role, state, time, run id, and
the text, shown as plain text. A turn the session ignored carries the reason: `followup` — either
a run was active and the message's followup was `ignore`, or (on a `steer` turn) the instruction
could not be delivered to the active run — or `submission` (the run could not be submitted).

Below the turns, write a message and press **보내기**. The **followup** choice — what to do
with the message when a run is still active — can be chosen only while the session has an
active run: `new_run` (the default; a new run after the current one), `steer` (an instruction
for the active run) or `ignore`. Without an active run it is disabled and not sent; the message
becomes a new run. **세션 닫기** closes the session. After sending or closing, the detail and
the list refresh. Sending to a session the server already closed shows
"세션이 닫혔습니다" and the screen switches to the closed state. When the server closed the
session for being idle and put the message into the session that carries it on, the status line
says "새 세션 <id> 로 이어졌습니다" and the screen opens that new session.
Creating a new session or picking another one clears the message draft you were writing — this is
intended; drafts are not kept per session.

A failed action stays as a line above the list until the next action or **닫기**; a failed list
or detail load is cleared by the next successful one. Switching sessions, reconnecting with a
token, or logging in as another account clears what was on screen (after a token reconnect the
open tab is drawn again from the new connection), and a slow answer for a session or list that
is no longer current is dropped.

### 권한 — who may do what

Open only when the control plane runs the access registry (`orchestrator.access_store`); otherwise
the tab says the registry is off. Pick an agent to see four things:

| Section | What it shows |
|---|---|
| 선언 권한 | what the manifest, the agent's group, `global`, and the graphs it is deployed in give it — memory spaces with their mode, A2A callees, egress destinations, remote MCP tools, model providers, decision providers |
| 부여·회수 기록 | every revocation and grant, with who decided (`operator` or a permission agent), who asked, why, until when, and whether it is `active`, `expired` or `lifted` |
| 확장 상한 | the most a permission agent may grant this agent, from its group and `global` |
| 최근 거부 | the latest refusals the registry decided for this agent |

**Revoking.** Write a reason (it is recorded) and press the button on a declared permission.
A writable memory space offers two: **쓰기 회수** stops writing and keeps reading, **전체 회수**
stops both. Every other permission has one **회수**. The revocation applies to the agent's **next
request** — the container is not restarted or redeployed.

**Undoing.** An active record has a button: **되돌리기** lifts a revocation, **끝내기** ends a grant
early. The record stays, marked `lifted`.

Widening is not here. Grants come from a permission agent within the ceiling, and the ceiling is
changed in the group declaration. For an emergency, see the
[access control runbook](runbooks/access-control.md).

#### Held calls (#1076)

At the top of the operator's **권한** tab, **보류 중인 호출** lists calls waiting for an
access decision, oldest first. Each card shows the agent, call kind, target, argument summary,
time remaining, and any claimed task and caller. Claimed values are not authenticated. The list
refreshes every two seconds while the tab is visible; a refresh preserves the reason and selected
scope. An empty list says there are no held calls.

Enter an optional reason, then choose **한 번만** to approve this call only, **이 태스크** to
remember the same agent, kind, target and claimed task briefly (unavailable without a claimed task
id), or **계속** to lift the existing ask designation for this target. **계속** grants no new
permission. **반려** denies the call and never sends a remember scope. If another decision wins or
the deadline passes, the panel reports the conflict and refreshes the list. See
[list held calls](api.md#get-v1accesspending--operator) and
[decide a held call](api.md#post-v1accesspendingpending_iddecisions--operator).

#### Pending grants (#1207)

Below the held calls, **승인 대기 부여** lists grants a permission agent asked to give to an agent a
signed-up user owns. Such a grant is stored as a `pending` rule and has no effect until an operator
approves it. Each card shows the agent, kind, target, mode, the permission agent (`decided_by`) and the
requester (`requested_by`), the reason, and the approval deadline with a countdown. Reasons, targets and
names are shown as plain text. The list refreshes every two seconds while the tab is visible, only with a
session, and is not shown to signed-up user accounts.

**승인** approves the grant (it becomes an active `allow` for the requested TTL, re-checked against today's
ceiling); **거절** closes the pending rule (the record stays, marked lifted). The buttons of a grant (card and table row alike) are disabled until its request and the list refresh finish.
`ACC_004` (already decided or past the deadline) and `ACC_003` (a ceiling, TTL or revocation no longer
allows it) show a message and refresh the list. A deleted agent (`NF_001`) tells the operator to clean up
with **거절**: the server list still holds that pending rule. A network failure keeps the card and shows
the error with the grant's target and rule id until the next approve or reject or until **닫기** next to it is
pressed — a later list refresh does not clear it (a failed list refresh shows its own error, cleared by the
next successful one). While the tab stays open the two-second refresh also checks deadlines with the
browser clock: a card past its approval deadline disables its buttons even while the list request fails
(the next successful refresh drops or updates it). In the per-agent rules table a pending rule is marked
**대기** (not `active`) and its row offers **승인** and **거절**; once its approval deadline has passed it shows as
expired without buttons. Switching the agent, connecting again, or a catalog reload that changes the
selection clears the table until the new answer arrives; a late answer for an earlier request, another
agent or the previous connection is dropped. See [pending grants](api.md#get-v1accesspending-grants--operator).

#### External access approval (#1108)

An operator connection has an approval panel for agents that signed-up users own and that declare outside
reach (egress hosts, remote MCP servers, sidecar images): it lists the targets and the state (`pending` /
`approved`) and has **승인** and **회수** buttons. The agent list carries a badge with the approval state. An
agent that is `pending` cannot be deployed (`ACC_001`). When a host is written differently from the name that is
actually connected to (`https://ｅvil.example/mcp`), a separate highlighted line below the target shows
that name (**실제 연결** `evil.example`), or says that the host name cannot be connected to; invisible and
text-direction characters in the written value are shown as `\u202e`. The name is the one a deployment behind the
egress proxy connects to. The written value has its own box, so text inside it cannot pass for the
highlighted line. The same lines appear under the declaration in the
catalog and in the agent editor's **declarations not in the form** block (#1303); if the server's declared targets
no longer match the declaration on screen, a notice to load the agent again takes their place. The page and the routes behind it are in
[External access approval](api.md#login-sessions-web-ui). A `user` session sees only its own agents, graphs and member
groups in the catalog; screen details are still moving.

### 계정 — invite codes and signed-up accounts

Shown only on an operator connection (an operator login or the control token); a `user` session
and a logged-out page do not see the tab. It needs the account store
(`orchestrator.account_store`); without it the tab says the account store is off.

**Issuing a code.** Set **만료 (일)** (1–30, 7 by default) and press **발급**. The new code is shown
once, right there — copy it and hand it over. It is never shown again: the page keeps it only on
screen and forgets it on the next issue, when the tab is opened again, and on logout. One code
makes one account.

| Section | What it shows |
|---|---|
| 초대 목록 | every code by id — `unused`, `used`, `expired` or `revoked`, when it was issued and expires, who used it and when. An `unused` code has **폐기** |
| 가입 계정 | every signed-up account with its status and signup time. **비활성화** ends the account's sessions at once and refuses its logins; **활성화** lets it log in again. A damaged row shows 손상됨 in the status cell; a row with a damaged name shows as (이름 없음) with no buttons, and one with a damaged status offers both buttons |

Operator accounts from the account file are not listed and cannot be deactivated here. The API
behind the tab is [invites and accounts](api.md#login-sessions-web-ui).

## The full loop

Everything the main goal asks for is these tabs in order:

1. **카탈로그** — see which agents and modules exist.
2. **에이전트 편집기** — add or adjust an agent; save. For a custom agent, save its build
   materials and press **빌드** until it reads `built`.
3. **그래프 편집기** — place the nodes, wire the edges, declare the A2A connections; validate
   until clean; save.
4. **배포** — deploy the graph and watch the agents turn healthy.
5. **Run** — submit input, watch the result.
6. **권한** — while it runs, narrow what an agent may reach: revoke a permission and the agent's
   next request is refused, with no restart.

Destroying is the same path in reverse: tear the deployment down, then delete the graph or
agent (deletion is refused while anything still references it).

## What the UI deliberately does not do

- **No drag-and-drop canvas.** Wiring is a table. A canvas needs a frontend toolchain, which
  is a dependency decision that has not been made yet (issue #252).
- **No in-place edit of a running system.** Every change goes through save → deploy → tear
  down, so what runs always matches a declaration on disk.
- **No secrets.** The UI never shows agent tokens or secret values. Secrets reach containers
  from the control plane's environment through `env_allowlist`.

## Troubleshooting

| Symptom | Cause |
|---|---|
| 토큰 거부 after entering a token | it does not match `orchestrator.control_token`; a session active at the time stays signed in |
| Login answers "아이디 또는 비밀번호가 틀렸습니다" for a right password | the line for that name is not in the account file the control plane read at start — it reads the file only once (restart it) |
| Login answers "로그인 시도가 너무 많습니다 — 15분 뒤 다시 시도하세요" | five failures for that name in 15 minutes — wait for the window to end |
| Login answers "로그인 요청이 몰렸습니다 — 잠시 뒤 다시 시도하세요" | four logins are being checked at once, or the failure ledger is full (locked names or not) — try again shortly |
| Login answers "로그인 서버에 연결하지 못했습니다" | the request failed for a reason other than the password — unreachable, a server error, or a refused request (`400`) |
| 배포 tab shows nothing and deploy fails | `orchestrator.deployment_store` is not configured, so the deployment surface is closed |
| Save refused with a version message | the content changed but the version did not — bump it |
| Save refused with "currently deployed" | tear the deployment down first |
| A run ends immediately with `GRAPH_002` | an agent could not run the node; open its container logs |
| 실행 중 작업 says the tasks cannot be listed | `orchestrator.deployment_store` is not configured |
| 배포 is disabled with a build warning | an agent in the graph has materials but no `built` image — build it in the agent editor |
| **빌드** answers "agent has no build materials" | save materials first; declarative agents do not build |
| Material save refused with a version message | that version's materials are immutable — bump the agent's version |
| No build status and **빌드** fails with `404` | `orchestrator.material_store` or `orchestrator.build_store` is not configured |
| 권한 says the registry is off | `orchestrator.access_store` is not configured |
| No **초대 코드로 가입** in the header | `orchestrator.signup_enabled` is off, or someone is logged in |
| Signup answers "초대 코드가 맞지 않습니다" | the code is unknown, already used, revoked or expired — they get the same answer; ask for a new one |
| Signup answers "이미 쓰이는 아이디입니다" | that name already has an account (or is an operator name) — pick another |
| Signup answers "가입할 수 있는 계정 수가 다 찼습니다" | `orchestrator.signup_max_accounts` accounts exist, deactivated ones included |
| Signup answers "형식이 맞지 않습니다" | the name or password breaks the rule shown under Connecting (`400`) |
| 계정 says the account store is off | `orchestrator.account_store` is not configured |
| A revocation shows `active` but the agent still acts | the enforcement point cannot reach the registry and keeps its cached allow — see the [runbook](runbooks/access-control.md#when-the-registry-is-unreachable) |

For the exact status codes and payloads behind each screen, see the
[Control Plane API](api.md).
