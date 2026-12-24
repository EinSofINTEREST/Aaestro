# Channel Gateway

**[한국어](../ko/channels.md)** | English

The channel gateway connects chat platforms (Slack, Telegram) to Aaestro. A message in an
allowed conversation starts a graph run or a direct agent call, and an agent's answer goes back to
the conversation. Rule-level wording lives in
[`.claude/rules/03-protocol-integration.md`](../../.claude/rules/03-protocol-integration.md);
this page is the operator guide.

## 1. What it is and where its boundary is

The gateway is a separate process (`python -m aaestro.channels`). It is a **forwarding-only
boundary**, like the egress proxy:

- It hosts no tools and holds no agent or protocol sessions (no A2A, no MCP).
- Platform credentials (Slack tokens, Telegram bot token) are held by this process only. Agents,
  the control plane and the declaration files never contain a value — the declaration names an
  environment key, the process reads it.
- It reaches the control plane with a **channel-scoped token** for a short, fixed list of routes (section 5).
  It never talks to an agent container directly; direct calls go through the control plane's
  direct-invoke route.
- The text of a message is untrusted input (section 8).

```
Slack / Telegram ──▶ gateway ──▶ control plane ──▶ graph run   (POST /v1/runs)
                       ▲                      └──▶ agent       (POST /v1/agents/{name}/invoke)
                       └──────── reply (direct invoke only) ◀──┘
```

## 2. Declaring a channel

A channel is a declaration file `channels/<name>.yaml` (the catalog root is `registry.roots.channels`,
`./channels` in the shipped configs). One gateway process runs one adapter per declaration found there;
startup fails when there is none.

Slack (Socket Mode):

```yaml
apiVersion: aaestro/v1
kind: Channel
metadata:
  name: ops-slack
  version: 0.1.0
  description: Slack workspace entry point

spec:
  platform: slack
  secrets:
    app: SLACK_APP_TOKEN          # xapp- token — opens the Socket Mode connection
    bot: SLACK_BOT_TOKEN          # xoxb- token — sends replies
  bindings:
    - match: {chat: C0123456789}  # a channel id
      target:
        graph: research-pipeline
        input_key: query
        result_key: report        # state field sent back when the run completes
      deliver: [run_result, run_failed]
    - match: {direct: true}       # direct messages to the bot
      target:
        agent: researcher
        input_key: query
        reply_key: findings
  users:
    allow: [U0123456789]
```

Telegram (long polling):

```yaml
apiVersion: aaestro/v1
kind: Channel
metadata:
  name: ops-telegram
  version: 0.1.0
  description: Telegram bot entry point

spec:
  platform: telegram
  secrets:
    bot: TELEGRAM_BOT_TOKEN
  bindings:
    - match: {direct: true}
      target:
        agent: researcher
        input_key: query
        reply_key: findings
  users:
    allow: ["123456789"]
```

Both files validate against `ChannelManifest` (`src/aaestro/core/channel.py`):

```bash
uv run python -c "import yaml; from aaestro.core.channel import ChannelManifest; \
ChannelManifest.model_validate(yaml.safe_load(open('channels/ops-slack.yaml')))"
```

### Fields

| Field | Meaning |
|---|---|
| `spec.platform` | `slack` or `telegram` |
| `spec.secrets.bot` | Name of the env key holding the bot token. Required |
| `spec.secrets.app` | Name of the env key holding the Slack app-level token. Required for `slack`, forbidden for `telegram` |
| `spec.bindings[]` | At least one. `match` picks conversations, `target` says what a message starts |
| `match.chat` | A platform chat id (Slack channel id, Telegram chat id) |
| `match.direct` | `true` — direct conversations. Exactly one of `chat` / `direct` per binding |
| `target.graph` / `target.agent` | Exactly one. A graph starts a run; an agent is called directly |
| `target.deployment` | Optional deployment id to submit to or invoke on |
| `target.input_key` | Required. The message text is sent as the value of this input key |
| `target.reply_key` | Optional, agent targets only. The output key whose value is sent back |
| `target.result_key` | Optional, graph targets only. The final state field sent back by `deliver: [run_result]` |
| `deliver` | Optional, graph targets only, default `[]`. What the gateway sends back when a run it submitted ends: `run_result` (needs `target.result_key`) and/or `run_failed` (section 3, step 9) and/or `approval_request` — an approval gate notice (step 10) |
| `spec.users.allow` | Platform user ids allowed to use the channel. An empty list allows nobody |
| `spec.users.approvers` | Optional, default `[]`. Users who may press approve / reject on a gate notice. Must be a subset of `allow` (no repeats). Empty means notices carry no buttons |

A channel belongs to no group: the declaration has no group field and there is no group
reachability rule. It is an operator asset that only forwards; a group is a resource scope, not a
connection permission. A binding may target a graph or agent of any group.

### Validation rules

- Unknown keys are rejected everywhere. Ids (`chat`, user ids, `deployment`, keys) must be non-empty,
  at most 128 characters, printable, with no surrounding whitespace.
- `secrets.app` and `secrets.bot` must be different keys, and a key must not start with `AAESTRO_`,
  contain whitespace, `=` or NUL.
- Bindings are matched top to bottom, first match wins. Repeating an earlier `match` is rejected as
  unreachable. A message that matches no binding is dropped and counted as `denied`.
- `direct` matches direct conversations only. Slack group DMs and channels are not direct.
- `deliver` and `result_key` are refused on agent targets, `deliver` may not repeat a kind, and
  `run_result` without `target.result_key` is refused.

## 3. What happens to a message

1. The adapter receives the message and the gateway records it durably in its store **before**
   asking the platform for the next one. A redelivered message (same platform id) is ignored.
2. The sender must be in `users.allow`. Otherwise nothing is sent back; the message is only logged
   (`CHAN_001`, with `text_chars`, never the text) and counted as `denied`.
3. The first matching binding decides the target.
4. **Graph target** — every message starts a **new run**. The run id is deterministic:
   `ch-` plus the first 32 hex characters of `sha256(<channel name> NUL <delivery key>)`, so
   submitting the same message twice is refused by the control plane with `GRAPH_006` and
   counted as already submitted. The input is `{<input_key>: <message text>}`.
   - With `target.deployment` the run goes to that deployment.
   - Without it the gateway lists deployments and needs **exactly one** deployment of the graph
     that is `ready` or `degraded`. Zero or several, or a `target.deployment` that does not exist,
     is a missing target (see step 6).
5. **Agent target** — the gateway calls the agent through the control plane's direct invoke
   (`?deployment=` when `target.deployment` is set); `NF_001` or `RT_010` from it is a missing target
   (step 6). When the task completes and `reply_key` is set,
   the output value under that key is sent back to the same conversation (Slack: in the original
   thread; Telegram: as a reply to the message). A non-string value is sent as JSON; text is cut to
   fit 3500 characters and the platform's message limit, and ends with `(truncated)`. No
   `reply_key`, or a missing key in the output, means no reply (a missing key is logged as a
   warning).
6. **Missing target.** The existence of the target deployment is checked when a message is handed
   over, not at startup (a deployment may come up later). When there is none — for a graph target
   the control plane answers `NF_001` or `RT_010` to the submission, or the deployment list has zero or several matches; for an
   agent target direct invoke answers `NF_001` or `RT_010` — the gateway sends the conversation the
   fixed text `The target of this channel is not deployed right now.` (nothing from the control
   plane, no retry), logs the warning `channel target is not deployed` (`target_kind`:
   `graph` | `agent`, `error_code`) once, and counts the message as
   `aaestro_channel_messages_total{direction="inbound", status="failed"}`. Graph targets get this
   notice too.
7. If an agent task fails (or the call itself fails) the gateway replies to the chat the message came from (the group, for a group binding) with a short notice
   `The request could not be completed (<error code>).`. The code appears only when it is a known
   Aaestro code. Nothing else — no message, details or text — is sent. Any other graph failure sends no notice.
8. The message is marked done whatever the result, so a restart does not replay failures.
9. **Run results** (#1081). When the binding declares `deliver`, a submitted run (also one the control
   plane already had, `GRAPH_006`) is recorded as watched. A separate task asks the control plane
   `GET /v1/runs/{run_id}` for every watched run — every 5 seconds for the first minute of a run's
   watch, then at a doubling interval (10, 20, 40, up to 60 seconds) so a run that never ends (a service
   run, a long approval wait) is not polled every tick; inbound messages are received,
   recorded and submitted independently of it, and a failed poll is logged (WARN `channel run
   delivery check failed`, `error_code`) and tried again on the next cycle. The control plane never
   calls the gateway: a run completes whether the gateway is up or not. When the run has ended, the
   **current** declaration's binding for that conversation decides:
   - `completed` with `run_result` declared — the value of the final state field `target.result_key`
     is sent to the conversation (as plain text — the adapter escapes it; a non-string value is sent
     as JSON). Text the platform cannot carry whole (Telegram: 4096 UTF-16 units; Slack: 4000
     characters after escaping `&` `<` `>`) is cut so that it still fits with the mark and ends with
     `(truncated)`. A missing or null field sends `The run completed, but its result is not available.`.
   - `failed` with `run_failed` declared — `The request could not be completed (<error code>).`, the
     code only when it is a known Aaestro code. No message, details or trace.
   - Anything else (the kind not in `deliver`, a binding that no longer matches, `stopped`, `halted`,
     a run the control plane does not know — `NF_001`) ends the watch without sending.
10. **Approval gates** (#1083). A binding that declares `deliver: [approval_request]` gets one notice
    when a run it submitted becomes `waiting_human` (`approval_request` alone is enough to watch the
    run; the run stays watched). The notice is plain text with the node id, the gate kind
    (`before` / `after`), the deadline (UTC ISO, when there is one) and, when
    `AAESTRO_CHANNEL_UI_URL` is set, the UI address (dropped if the platform limit would be
    exceeded). **No state value is sent or logged.** The run view's `pending` tells the gateway
    whether it already announced that wait, so `GET /v1/runs/{run_id}/gate` is called once per
    gate, not on every poll; a `NF_001` there (decided meanwhile) is skipped. The next gate of the
    same run (another node, the next service iteration) is announced again.
    - If `spec.users.approvers` is non-empty the notice carries two buttons, `Approve` and
      `Reject` (values `approve:<gate_id>` / `reject:<gate_id>`).
    - A press is handled only from an approver. A user on `allow` but not in `approvers` is logged
      (WARN `channel decision from a user outside the approvers`, `error_code=CHAN_001`), counted
      `denied` and gets no reply. The press must name a gate this channel announced in that same
      chat; anything else is logged and counted `failed` and never reaches the control plane.
    - An approver's press calls `POST /v1/runs/{run_id}/decisions` once (`gate_id`, `verdict`
      `approve` | `reject`, `by` = `channel:<channel name>:<platform user id>`) — no retry, since a
      retry after the decision was accepted would be `GRAPH_006`. On success the thread gets
      `Decision recorded: <verdict>.`; on `GRAPH_006` (already decided, or no longer waiting) it gets
      `This approval has already been decided.`; any other failure is logged (code only) and counted
      `failed` with no reply. `edit` is not offered by buttons.

> **Not implemented yet (#367):** a follow-up message in the same thread starts another run instead
> of steering the running one.

## 4. Delivery guarantees

- **At-least-once receive, deduplicated.** The inbox key is (channel, platform message id). The
  adapter acknowledges a message to the platform only on the *next* receive call, after the gateway
  recorded it; if recording fails the gateway stops instead of receiving again.
- **Restart recovery.** Messages still `pending` in the store are processed again after a restart. A
  graph submit is idempotent (same run id). A direct invoke is **at-most-once**: the gateway marks
  the message `invoking` before the call, and a restart that finds such a message does not call the
  agent again — it closes the message and then sends a failure notice to the conversation (at most once). The cost: a
  crash after the mark but before the call also loses that message (the user gets the notice). If
  the message cannot be closed the notice is not sent (the next restart tries again); a crash
  after closing but before the notice, or a failed notice send, loses the notice. If the mark
  cannot be written, nothing is called and the message stays `pending` for the next restart.
- **Retries.** Listing deployments and submitting a run retry transient network failures (three
  attempts). A direct invoke and reply sends are not retried. A reply failure is logged and counted
  (`outbound`/`failed`) and does not undo the handled message.
- **Gate notices are at-most-once too.** The notice row (`gate_notices`) is written before the send;
  only a send the platform certainly did not receive is sent again on the next poll, and only while
  that gate is still the run's pending one.
- **Run results are at-most-once.** The gateway writes `sending` for the run to its store **before**
  the send; if that write fails nothing is sent, and a restart never resends a run left in
  `sending`. Only a send the platform certainly did not receive — `CHAN_002` (HTTP 429) or a failure
  before the connection was made (`details.cause` `ConnectError` / `ConnectTimeout`) — is sent again,
  on the next poll cycle (up to 60 seconds late for a run watched for over a minute). Any other failure (a timeout, an error after the request left) is logged
  (WARN `channel run delivery failed`, `kind`, `error_code`, `cause`, `retried`), counted
  `outbound`/`failed` and not resent.
- If recording a submitted run (the conversation → run map or the watch) fails, the message is left
  `pending` instead of done (ERROR `channel run not recorded, message left pending`, `run_id`,
  `error_code`); the next restart submits it again, gets `GRAPH_006` and records the watch then.
- The store keeps the delivery keys (to deduplicate), the conversation → run map and the run
  delivery rows forever; message bodies are deleted when the message is done.

## 5. Running it

```bash
uv sync --extra channels            # websockets for Slack Socket Mode
python -m aaestro.channels
```

### Image

`make build` builds `aaestro/channel-gateway:<IMAGE_TAG>` from `deployments/docker/channel-gateway.Dockerfile`
(`runtime-common` plus the `channels` extra; only the aaestro sources listed under `[channels]` in
`deployments/docker/image-sources.toml` remain in the image). The image runs as uid 1000 with
`python -m aaestro.channels` as the entrypoint and these defaults: `AAESTRO_REPO_ROOT=/repo` and
`AAESTRO_CHANNEL_STORE=/var/lib/aaestro/channels.db`.

- Mount the repository (the declarations) at `/repo` read-only; the gateway only reads it.
- Mount a volume at `/var/lib/aaestro`. Without one the store is lost on container replacement and
  redelivered messages are no longer de-duplicated.
- The healthcheck requests `/metrics` on `AAESTRO_METRICS_PORT` (default `9090`).

```yaml
# compose fragment — values in <angle brackets> are placeholders
services:
  channel-gateway:
    image: aaestro/channel-gateway:<IMAGE_TAG>
    read_only: true
    user: "1000:1000"
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    environment:
      AAESTRO_CHANNEL_CONTROL_URL: <control plane URL reachable from this container>
      AAESTRO_CHANNEL_TOKEN: <channel token>
      SLACK_APP_TOKEN: <app-level token>     # key names come from the declaration
      SLACK_BOT_TOKEN: <bot token>
    volumes:
      - <repo checkout>:/repo:ro             # channels/<name>.yaml is read from here
      - channel-data:/var/lib/aaestro        # keeps de-duplication across restarts
    tmpfs:
      - /tmp:size=16m
volumes:
  channel-data:
```

### Environment

All settings come from the environment; the process reads no config file. An unknown
`AAESTRO_CHANNEL_*` key stops startup (`CFG_001`), as does a missing required key.

| Key | Required | Meaning |
|---|---|---|
| `AAESTRO_CHANNEL_CONTROL_URL` | yes | Control plane base URL |
| `AAESTRO_CHANNEL_TOKEN` | yes | The channel token (see below) |
| `AAESTRO_CHANNEL_STORE` | yes | SQLite file of the gateway store (created `0600`) |
| `AAESTRO_CHANNEL_UI_URL` | no | UI address shown in approval gate notices (the UI front page, no per-run link). `http://` / `https://` only, otherwise `CFG_001`. Unset leaves the link out |
| `AAESTRO_CHANNEL_TELEGRAM_API_BASE` | no | Base URL of a self-hosted Telegram Bot API server. Only `http://` and `https://` are accepted, anything else is `CFG_001`. Unset means `https://api.telegram.org` |
| `AAESTRO_REPO_ROOT` | yes | Repository root the declarations are read from |
| `AAESTRO_REGISTRY_ROOT_<NAME>` | no | Override a registry root, e.g. `AAESTRO_REGISTRY_ROOT_CHANNELS`; an unknown name or empty value is `CFG_001` |
| `AAESTRO_METRICS_PORT` | no | Metrics port (default `9090`, `0` = ephemeral) |
| `AAESTRO_LOG_LEVEL` / `AAESTRO_LOG_FORMAT` | no | Log level (default `INFO`) and format (`json` is the default; any other value gives pretty console output) |
| each declared `secrets.app` / `secrets.bot` key | yes | The platform credentials. A missing one stops startup with `CFG_002` (key names only) |

### The channel token

Set `orchestrator.channel_token` on the control plane (environment override
`AAESTRO_ORCHESTRATOR__CHANNEL_TOKEN`) and give the same value to the gateway as
`AAESTRO_CHANNEL_TOKEN`. It reaches exactly these routes and nothing else (any other route answers
`401`):

- `GET /v1/deployments`
- `POST /v1/runs`
- `POST /v1/agents/{name}/invoke`

and, **only for a run the channel itself submitted** (`submitted_by=channel` in the run record):

- `GET /v1/runs/{run_id}`
- `GET /v1/runs/{run_id}/gate`
- `POST /v1/runs/{run_id}/decisions`
- `POST /v1/runs/{run_id}/steer`

For a run an operator submitted, an unknown run or a `direct-` run with no record, these four answer
the same `401` the channel token gets on any other operator route — whether the run exists is not
revealed, so a leaked channel token cannot read or decide an operator's run. Run listing, drain,
cancel, resume, fork and checkpoints stay closed to the channel token. The gateway uses the first two for run results (#1081) and gate
notices (#1083) and the decisions route for approver buttons; steer is still unused (#1084).

What that scope still allows: it can submit a run to **any** deployment, choose the run id, call
**any** agent directly, and read the deployment list, which includes container ids, images and
ports. Treat it as a credential of the gateway process.

Rules:

- It must differ from `orchestrator.control_token` and `orchestrator.access_enforcer_token`; equal
  values fail config loading.
- Runs and direct calls it makes are logged by the control plane with `submitted_by=channel`
  (`operator` for the operator token). The run record keeps the submitter (`submitted_by`:
  `operator` | `channel`) from its first write; resume does not overwrite it. A fork run is the
  operator's (fork is operator-only), and a record without the field is the operator's.
- Decision and steer audit lines carry `submitted_by` (who submitted the run) and `requested_by`
  (`channel` | `operator`, the token that asked). This includes the lines for refused request bodies
  (body that is not JSON or has duplicate keys, a bad `by` or `gate_id`). When the run has no record
  (an operator request for an unknown run), only `requested_by` is logged. The values (`reason`,
  steer text) are not logged. For a decision,
  `requested_by` is `system` when the gate was closed by expiry (`approval_timeout_s`) and `operator`
  when a drain of the waiting run closed it. A steer also logs an INFO line `run steer queued` on
  acceptance, with the same fields as the refusal line.
- When the channel token is refused (`401`) on one of the four run routes for an operator's run or an
  unknown run, the control plane logs WARN `channel run access refused` with `requested_by=channel`
  and `reason`. The run id from the path is an unverified caller string and is not logged.
- A control plane without a control token logs a warning when a channel token is set: every caller
  reaches every route, so the scope means nothing.

## 6. Preparing the platform

**Slack** (Socket Mode, no public URL needed). The tokens, event subscriptions and scopes below are settings in the Slack app (per Slack's documentation); the gateway does not check them, it only fails when Slack refuses the token or Socket Mode:

1. Enable Socket Mode and create an app-level token (`xapp-…`) — it only opens the connection
   (`secrets.app`).
2. Install the app to the workspace to get the bot token (`xoxb-…`) — it only sends replies
   (`secrets.bot`). Grant the `chat:write` scope.
3. Subscribe to the bot events `message.channels`, `message.groups`, `message.im` and
   `message.mpim`, and invite the bot to the channels it should listen in.
4. Replies are plain text (markup disabled, `&`, `<`, `>` escaped) in the original thread.
5. To receive button presses, turn on **Interactivity & Shortcuts** in the app settings (with Socket
   Mode no Request URL is needed). Presses arrive as `interactive` envelopes, are acknowledged like
   messages, and the sender must be on the allow list (`CHAN_001` otherwise). Button labels are at most
   64 characters (and at most 75 after Slack escaping of `&`, `<`, `>`) and values at most 64 bytes;
   longer ones are refused, not cut, before sending (`VAL_002`). A press by an approver
   (`spec.users.approvers`) decides the gate (section 3, step 10); any other press is ignored.

Slack messages that are skipped without a trace in the store: edits, deletions, joins and other
subtypes, messages from bots (including the gateway's own replies), and empty text. If Socket Mode
is disabled for the app, startup fails with `CFG_002`.

**Telegram** (long polling via `getUpdates`; no webhook):

1. Create the bot and take its token (`secrets.bot`).
2. The bot must have no webhook set and no other consumer polling it. Telegram answers `409` in that
   case and the gateway stops with `CFG_001`.
3. To use a self-hosted Bot API server set `AAESTRO_CHANNEL_TELEGRAM_API_BASE`. The bot token is part of the request URL path (`/bot<token>/…`), so an `http://` base sends it in plain text — use `http://` only on a trusted internal network.
4. Only text messages from humans are received; other updates and bot senders are skipped.
   Replies are plain text, as a reply to the original message (in the same topic for forum topics),
   and are cut at 4096 UTF-16 units.

## 7. Observability

- Metric: `aaestro_channel_messages_total{platform, direction, status}` — `direction` is `inbound` or
  `outbound`, `status` is `completed`, `denied` or `failed` (`denied` = user outside the allow list,
  or no matching binding). Series are exposed at startup.
- Log fields: `channel`, `platform` on every line; message lines add `chat` and `platform_user`;
  run submissions add `run_id`, agent calls add `agent`. Failures carry `error_code`. Message text
  is never logged — only its length (`text_chars`). Run result sends are counted as
  `outbound`/`completed` or `outbound`/`failed`; their lines are `channel run delivered`,
  `channel run delivery failed`, `channel run ended, nothing to deliver` and
  `channel run delivery check failed` (no result text, never the value).
- Error codes: `CHAN_001` (user outside the allow list — logged, never raised), `CHAN_002` (platform
  rate limit, HTTP 429, retryable; a reply send is not retried). Startup refusals: `CFG_001` (unknown
  setting, unreadable or missing declarations, unsupported platform, Telegram polling conflict),
  `CFG_002` (credential not set or refused by the platform). Store failures are `STOR_003`.
- Audit: the control plane logs `submitted_by=channel` for runs and direct invokes made by the gateway.

## 8. Security notes

- The message text is untrusted. It is passed only as the value of the binding's `input_key`; it never
  selects a graph, agent, deployment or run id.
- The text and the tokens are not logged. Error details carry key names and counts, never values.
- The store file is created with mode `0600`; a message body is removed when the message is done.
- An empty `users.allow` denies everyone. Sender ids are checked before a binding is even looked up.
- The gateway has no network path to agents; everything goes through the control plane routes in
  section 5.

## 9. Known limits and follow-ups

- Thread follow-ups do not steer a running run (#367).
- A watched service run never ends, so it stays watched, at a 60-second poll interval. The interval is
  kept in memory, so after a gateway restart every run is polled every 5 seconds again for a minute. An
  approval notice, a run end or a resend can be up to 60 seconds late for a run watched that long.
- Approval buttons only approve or reject; editing state from a conversation is not offered.
- Finished rows are pruned: right after start and then hourly, rows older than 7 days are deleted — `done`
  inbox rows, `sent` / `failed` / `closed` run deliveries, and `sent` / `failed` gate notices (a notice of a
  run still watched is kept). The run delivery rows of a message that is still `pending` or `invoking` are
  kept until that message is closed, because a restart resubmits it under the same run id. `pending`, `invoking`, `watching`, `retry` and `sending` rows are never
  deleted, and neither are the `conversations` rows. The 7 days exceed the platform redelivery window (Slack envelope retries last minutes;
  Telegram does not resend acknowledged updates and keeps unacknowledged ones for at most 24 hours), so a
  pruned key's message does not arrive again. A redelivery beyond that window is handled as a new message
  (not guaranteed against).
- `aaestro validate` does not check channel declarations yet; the gateway reads and rejects bad
  declarations at startup.
