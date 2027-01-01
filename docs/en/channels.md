# Channel Gateway

**[한국어](../ko/channels.md)** | English

The channel gateway connects chat platforms (Slack, Telegram) to Aaestro. A conversation (a
thread, a topic or a whole chat) is mapped to a control plane **session** (not a login session or an
MCP session); a message in an allowed conversation is posted to that session, which starts a graph
run or a direct agent call, and the run result or the agent's answer goes back to the conversation. Rule-level wording lives in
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
  It never talks to an agent container directly; every message goes through the control plane's
  session routes, which keep the history, the queue and the runs.
- The text of a message is untrusted input (section 8).

```
Slack / Telegram ──▶ gateway ──▶ control plane ──▶ graph run   (POST /v1/sessions/{id}/messages)
                       ▲                      └──▶ agent       (the same route, direct task)
                       └── run result / agent answer (polled from the session and the run) ◀──┘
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
        history_key: history      # optional — the conversation so far is sent under this key
        history_turns: 20         # optional — keep this many recent turns, fold the rest
        result_key: report        # state field sent back when the run completes
      deliver: [run_result, run_failed]
      followup: steer             # what a message does while a run is in progress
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
| `target.graph` / `target.agent` | Exactly one. A graph starts a run per turn; an agent is called directly per turn |
| `target.deployment` | Optional deployment id to submit to or invoke on |
| `target.input_key` | Required. The message text is sent as the value of this input key |
| `target.history_key` | Optional. The earlier turns of the session (and, after a takeover, the carried-over part) are sent as a list under this key. Must differ from `input_key` |
| `target.history_turns` | Optional, 1..1000, needs `history_key`. Only this many recent turns are sent. With a `compactor` the older ones are folded into a summary that is sent too; without one they are left out |
| `target.compactor` / `target.compactor_template` | Optional, together, need `history_key`. The agent and its promptset template that write the summary |
| `target.idle_close_s` | Optional, > 0 (seconds). A session quiet for this long is closed by the control plane and taken over by a new one (section 3, step 5) |
| `target.reply_key` | Optional, agent targets only. The output key whose value is sent back |
| `target.result_key` | Optional, graph targets only. The final state field sent back by `deliver: [run_result]` |
| `followup` | Optional, `new_run` (default) · `steer` · `ignore`. What a message does when the session already has a run in progress (below). An agent target accepts `new_run` only |
| `deliver` | Optional, graph targets only, default `[]`. What the gateway sends back when a run it submitted ends: `run_result` (needs `target.result_key`) and/or `run_failed` (section 3, step 9) and/or `approval_request` — an approval gate notice (step 10) and/or `feedback_prompt` — rating buttons on the completion message (step 11) |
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
4. **Session.** The gateway maps the conversation to a control plane session. The key is the
   `session_key` the adapter derives from the message:
   - a Slack thread or a Telegram forum topic is its own session (`<channel>:<thread_ts>`,
     `<chat>:<message_thread_id>`);
   - a conversation without threads uses the whole chat — a Telegram chat or DM, a top-level Slack DM;
   - a top-level message in a Slack channel roots a thread, so it opens a session of its own
     (`<channel>:<ts>`) and replies in that thread continue it.

   The gateway keeps only this `(channel, session_key) → session id` map. The history, the queue,
   the summary and the runs belong to the control plane (`GET /v1/sessions/{id}` shows them). A first
   message creates the session (`POST /v1/sessions`, with the binding's `target`) and **the map is written before the message is
   sent**; a crash in between leaves one empty session and the replay sends once to a new one. The message goes to
   `POST /v1/sessions/{id}/messages` with a `message_id` derived from the platform message
   (`ch-` plus the first 32 hex characters of `sha256(<channel name> NUL <delivery key>)`), so a
   redelivery or a restart gets the turn that already exists and **no second run starts**. `by` is
   `channel:<channel name>:<platform user id>`. The input of a run is `{<input_key>: <message text>}`,
   plus `<history_key>` (earlier turns) when declared. The target deployment is picked as follows:
   - With `target.deployment` the session goes to that deployment.
   - Without it the control plane needs **exactly one** deployment of the graph (or of the agent)
     that is `ready` or `degraded`. Zero or several, or a `target.deployment` that does not exist,
     is a missing target (step 7). A session of a binding that does not name a deployment stays bound to the
     deployment it was created on; when that deployment is gone (`NF_001` / `RT_010`) a **graph** binding opens a new session
     once, on the deployment that is ready now. An agent binding keeps its session while the agent is not deployed and only sends the
     not-deployed notice (step 7).

   Messages of the **same conversation** are handled in the order they were taken off the queue; different
   conversations run in parallel. The order is kept inside one gateway process only. **One gateway per channel
   store** — running two gateways on the same store is not supported (pending recovery would queue the same
   message in both, so notices and counts would double).
5. **Messages during a run, and takeover.** A session has one run in progress; a message that arrives meanwhile follows the
   binding's `followup`:
   - `new_run` (default) — the message is queued and becomes the next run when the current one ends. The
     gateway then watches the queued turn and moves to watching the run only once the run is visible to the
     channel token (the control plane writes the run id on the turn before the run record exists).
   - `steer` — the message is passed to the run in progress (accepted at the next turn boundary — it is not a
     guarantee that it lands). The gateway answers `Your message was passed to the task in progress.`. When
     the run cannot take it (an approval wait, between nodes, a node that does not support it) the message is
     **not** started as a new run; the gateway answers `The task in progress cannot take your message right now; it was not started as a new request.`.
     Only an instruction the run accepted enters the session history of later runs. While it is being passed
     the turn reads `steered`; if the run ends meanwhile, the next run waits for the outcome before it is
     assembled (up to 20 seconds — the steer call is cut at 10 seconds in total, plus 10 seconds for the
     outcome write: the session store's 5-second lock wait and slack).
     The periodic check does not wait: it leaves such a session to its next pass. An instruction the run
     refused, a steer call that ran past its 10 seconds (its outcome is unknown), and one still unsettled
     after the 20 seconds (the passing process died) are settled as `ignored` (`ignored_by: followup`) and
     stay out of the history (#1197).
   - `ignore` — the message is recorded and dropped, with no notice.

   A session whose `idle_close_s` has passed without activity is closed by the control plane and the
   message goes into the session that takes over (the response's `session_id`). When that differs from
   the mapped one, the gateway moves the map. The closed session is summarized when a `compactor` is
   declared; the new session carries that summary (or the last turns of the old one) in `history_key`.
   A message to a session that is closed with no successor (or unknown to the channel token) makes the
   gateway open one new session, once, and send there — on its first send only. The gateway writes the session a
   message is sent to on its inbox row (`session_id`) **before** the post, and a resend goes to that session, not to
   the conversation's current map (the control plane's `message_id` check covers the given session and the
   sessions that took over from it, not a session another message opened). A resend whose session is closed with no
   successor (`GRAPH_006`) also opens one new session and sends there: the control plane answers that only after it
   looked for the `message_id` in the whole chain, so the earlier send was never accepted. The new session is written
   on the inbox row before the post. The switch happens once per handling — if the new session is closed too, that
   error is the result. A later cycle may switch again from the session now recorded, which is safe for the same
   reason (each such `GRAPH_006` proves the message is in no session of that chain). Only the closed answer counts:
   the control plane marks it `details.reason: closed` and not retryable. A `GRAPH_006` that is retryable
   (`reason: contended` — carry-overs kept racing until the control plane's retry cap, so it never saw the end of the
   chain) or that has no such reason (a run's conflict raised by the submission on an open session) opens no new
   session, first send or resend: a retryable one is retried and then leaves the message `pending` (ERROR `channel
   message not confirmed, message left pending`); the other is a permanent failure (step 8). A resend whose session answers `401`
   opens no new session (a deleted session and a refused token look the same): the message stays `pending` (WARN
   `channel session of an earlier send is gone, message left pending`) and the cap below settles it. A vanished
   deployment still switches a resend to a new session — that answer means the message's turn ended `ignored` without
   a run.
6. **Answers.** A graph target's run result is delivered as in step 9. An agent target is a direct
   task per turn; when the turn is done the gateway reads the answer from the session — the assistant turn of
   that run, made from the output value under `reply_key`. The check is a poll (every 5 seconds at first, then
   slower as in step 9), so the answer can lag by up to the poll interval. Text is cut to fit 3500
   characters and the platform's message limit and ends with `(truncated)` (a non-string output value was
   already turned into JSON text by the control plane; Slack: sent in the original thread, except for a direct message outside a thread, which is answered at the top level because the whole chat is one session; Telegram: as a reply to the message). An empty answer cannot be told from a
   failed task — both send the failure notice of step 8. No `reply_key` means no reply.
7. **Missing target.** The existence of the target deployment is checked when a message is handed
   over, not at startup (a deployment may come up later). When there is none — the control plane
   answers `NF_001` or `RT_010` to the session creation or to the message — the gateway sends the conversation the
   fixed text `The target of this channel is not deployed right now.` (nothing from the control
   plane, no retry), logs the warning `channel target is not deployed` (`target_kind`:
   `graph` | `agent`, `error_code`) once, and counts the message as
   `aaestro_channel_messages_total{direction="inbound", status="failed"}`. Graph targets get this
   notice too.
8. **Failures.** A failure after which the control plane may have accepted the message (any retryable error,
   a response timeout included) is retried with the same `message_id`. If the retries run out, the message is
   **not** closed as failed: it stays `pending` with no notice (ERROR `channel message not confirmed, message left pending`),
   and the gateway handles it again while it runs (Pending recovery, below). Only a permanent error is a failure. For an agent target, or a graph
   binding that declares `deliver: [run_failed]`, the gateway replies to the chat the message came from (the group, for a group binding) with a short notice
   `The request could not be completed (<error code>).`. The code appears only when it is a known
   Aaestro code. Nothing else — no message, details or text — is sent (a missing target has its own notice, step 7).
   Another graph binding sends no failure notice. Whatever the permanent result, the message is marked done, so a restart does not replay failures.
   Every reply of a handling (this notice, the not-deployed notice of step 7, the steer notices of step 5, the
   answer to a decision, a rating or a comment) is sent only **after** the message is marked done, and only by the handling that
   closed it: if closing fails the message stays `pending` with nothing sent, and the next handling sends its own
   reply once (a resend that the control plane answers from the turn may send a different one — for example a
   failure notice instead of the not-deployed notice). A reply whose send fails after the close is not resent.
   Replies go out after the conversation's order lock is released, so in one conversation a later message's reply
   can arrive before an earlier one's (each reply still answers its own message through `reply_to`).
   A resend (Pending recovery) that is answered `ignored` because the queued submission of the message failed
   permanently while its answer was lost is a failure too. The control plane records why a turn ended `ignored`
   on the turn (`ignored_by` in `GET /v1/sessions/{id}`, present on ignored turns only): `submission` — it never
   became a run (a permanent submission failure, or the queue of a session that was closed) — or `followup` — an
   intended drop (`followup: ignore` while a run is busy, a steer that could not be passed). On `submission` the
   gateway logs ERROR `channel message failed` (`result` `ignored`, no code), counts `inbound`/`failed` and sends
   the notice without a code under the same rule, whatever the binding's `followup`. The notice comes from the
   turn's watch, which records the delivery before it sends: the gateway uses the watch the turn already has (the
   first handling was answered `queued`) or writes one now — if it cannot, the message stays `pending` and nothing
   is sent — so the conversation gets it once even if the message is handled again. `followup`, a missing value (a turn stored before the field existed) or an unknown one is not a failure:
   the message is closed as handled, and a watched turn that ends that way is closed without a notice.
9. **Run results** (#1081). When the binding declares `deliver`, the run of a message (also one the
   control plane already had, a replay) is recorded as watched. A separate task asks the control plane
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
    - If the gateway's store cannot be read when a press arrives, the message stays `pending` (ERROR
      `channel gate notice not read, message left pending`) and is handled again later; nothing was sent
      to the control plane. If the gate was decided meanwhile, the press gets the already-decided answer.
      Section 9 lists the limits of a kept press.
11. **Ratings** (#1092). A binding that declares `deliver: [feedback_prompt]` puts two buttons, 👍 and 👎
    (values `rate-up:<run_id>` / `rate-down:<run_id>`), on the message of a run that `completed`: on the result
    when `run_result` is declared too, otherwise on the fixed text `The run completed. How was the result?`. A
    failed or stopped run gets no buttons. The graph must collect `human_rating`
    ([modules](modules.md#feedback-collection)), or every press is refused.
    - Anyone in `users.allow` may rate; `approvers` does not matter here. The press must name a run whose
      completion this channel sent to that same chat; anything else is logged (WARN) and counted `failed`,
      gets no reply and never reaches the control plane.
    - A press calls `POST /v1/runs/{run_id}/feedback` once (`rating`, `by` = `channel:<channel name>:<platform
      user id>`) — no retry, since ratings are append-only and a repeat would be stored twice. The answer is
      `Rating recorded: up. Reply to this message to add a comment.` (or `down`), `This run does not take
      ratings.` (`NF_001`) or `Your rating may not have been recorded.` (anything else, logged with the code).
    - **Comments.** A reply to that `Rating recorded` message is stored as a comment and does not start a run. In
      Telegram reply to the message, in Slack write in its thread. Anyone in `users.allow` may comment, not only
      the person who rated. The same rating is posted once more with the `comment` (line breaks and repeated spaces
      become one space), and `by` is the person who replied. Several replies are all kept. Answers:
      `Comment recorded.`; `Your comment was not recorded: it must be at most 1000 characters without control
      characters.` (also for a blank one); `This run does not take ratings.`; `Your comment may not have been recorded.`.
      The comment text is never logged, only its length (`text_chars`). A reply to any other message, the result
      included, is an ordinary message.
    - If the gateway's store cannot be read when a press or a reply arrives, the message stays `pending` (ERROR
      `channel run delivery not read, message left pending` / `channel rating prompt not read, message left
      pending`) and is handled again later; a reply does not start a run.

## 4. Delivery guarantees

- **At-least-once receive, deduplicated.** The inbox key is (channel, platform message id). The
  adapter acknowledges a message to the platform only on the *next* receive call, after the gateway
  recorded it; if recording fails the gateway stops instead of receiving again.
- **Pending recovery.** Messages still `pending` in the store are processed again at start and then
  every 60 seconds while the gateway runs (`PENDING_RETRY_INTERVAL_S` — one handling makes at most twelve
  calls: creating a session and posting, plus the create and post of the redeploy switch, three attempts each —
  so a message knocks on the control plane at most twelve times a minute; an `ignored` answer adds one session read). A message already queued
  or being handled is not queued again, and requeued messages go in the order they were received and pass
  the same per-conversation order lock (button presses do not take it, see section 9). Limit: while an earlier message of a conversation is `pending`, a
  later one of the same conversation can be handled first. A message still `pending` an hour after it
  was received (`PENDING_MAX_AGE_S` — counted from the inbox `received_at`, written with the store clock, so
  a restart does not start the count again and an old message never becomes a late run after a restart) is
  not sent again — at start and while running alike (messages queued or being handled are left out). A requeued
  message that passes the hour while it waits for a worker or its conversation's lock, or between post
  retries, is checked again right before every post attempt and is not posted either; it goes to the same check
  (a newly received message is not re-checked, nor is a button press, see section 9). Before closing it the gateway checks whether the control plane
  already took it: with no session recorded on its inbox row it was never sent and is closed without a lookup —
  after the same gates as a new message (step 3: a sender outside `users.allow`, or no matching binding, closes it
  as `inbound`/`denied` with no notice; a message that may have missed them because closing failed or the gateway
  was down sends nothing to such a chat);
  otherwise it reads the session it was first sent to (`GET /v1/sessions/{id}`, one call per such message per
  cycle) and looks for the turn with the message's `message_id`. If that session has no such turn but was carried
  over (`carried_to` in the session view), the gateway follows the chain — the session that took over, then the one
  that took over from it — through at most 8 sessions that took over and finds the turn there; if none of them holds
  it the message is closed as failed even when the chain is longer (a known limit); a `401` on a later session means it is gone (an
  earlier lookup of the same call proved the token) and ends the chain, any other failure is a failed check. If the
  turn exists the message is **not** a
  failure: the gateway puts the same watch as the normal path on it (the result goes back to the original
  conversation), marks it done and counts it `inbound`/`completed` like a handled message (INFO `channel message
  pending too long was accepted, closed`). A turn that ended `ignored` with `ignored_by: submission` (step 8) is a
  failed submission: it is closed as failed (ERROR `channel message failed`, `result`
  `ignored`) with the notice without a code (left to the turn's watch when it has one, so it is sent once). If there is no turn it is closed as failed (ERROR
  `channel message pending too long, closed`, `error_code` `TO_001`, counted
  `inbound`/`failed`), with the failure notice of step 8 under the same rule (agent targets, graph
  bindings that declare `deliver: [run_failed]`) — never for a button press. Any failure of the check (the map cannot be read, or the session
  lookup fails — unreachable control plane, any error) is a failed check: nothing is closed or sent: WARN
  `channel pending message not checked` and the next cycle checks again, with no cap of its own. A recorded session
  that answers `401` is decided at the end of the cycle, like a watch's `401` (Limitations): if another lookup of the
  same cycle proved the token — another message's stale check, or a watch check of the `poll_runs` round that follows
  — or, with no such lookup, one auth check (`GET /v1/auth`) at the end of the cycle answers `204`, the session is
  taken as gone and the message is closed as failed like a message without a turn (`TO_001`, one notice). If the
  auth check fails too (`401`, a timeout, any other answer) nothing is closed and the next cycle checks again. The
  `401` itself is not counted as proof, so a wrong token closes nothing. If closing cannot be recorded,
  nothing is sent and the next cycle checks again; a message that another handling finished in the meantime
  is left as it is (the close only changes a row that is still `pending`). A failed requeue cycle (the store cannot be read) is a WARN
  (`channel pending messages not retried`) and the watch loop goes on. The
  message is **idempotent in the control plane**: the `message_id` is derived from the platform message, so posting
  it again answers with the turn that exists and no second run (or direct task) starts. The map from
  the conversation to the session, and the session on the message's inbox row, are written before the message is
  sent. If either cannot be written, or the delivery watch (below) cannot be recorded after the message went in,
  the message is left `pending` (ERROR `channel session not recorded, message left pending` / `channel delivery not
  recorded, message left pending`) and the next requeue cycle posts it again to the same session.
- **Retries.** Creating a session and posting a message retry any retryable failure, whatever its category (three
  attempts — the `message_id` makes the repeat safe; a session created by a lost response stays empty). When they
  are used up the message stays `pending` (step 8). Reply
  and notice sends are not retried. A reply failure is logged and counted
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
- **Agent answers are at-most-once too.** The `turn_watches` row is marked `sending` before the send,
  with the same rules for resending as run results.
- The store keeps the delivery keys (to deduplicate) and the conversation → session map; see section 9 for
  what is pruned. Message bodies are deleted when the message is done.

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

**Upgrading from a gateway before sessions (#1166).** Prerequisite: set `orchestrator.session_store` on the
control plane to a persistent file path **before** starting the upgraded control plane. Without it the control
plane opens no session routes (WARN `conversation sessions disabled — orchestrator.session_store is not set` at its
start), the channel token gets `401` on `POST /v1/sessions`, and every message fails permanently: ERROR `channel
message failed` (`error_code` `ACC_001`, `http_status` `401`), counted `inbound`/`failed`, with the failure notice of
step 8 where that rule applies — the same signs as a wrong channel token. Nothing piles up as `pending`.
The store schema changed (#1092 added the inbox column `replied_to` and the `rating_prompts` table, so a store
file made before it needs the same step; #1166 changed inbox `conversation_key` → `session_key` and a new `session_id` column; the
`conversations` table became `sessions` and `turn_watches`) and there is no migration:
stop the gateway and **delete the store file** (the path in `AAESTRO_CHANNEL_STORE`, `/var/lib/aaestro/channels.db` in the image)
before starting the new one. Messages still `pending` in the old file are lost, and the de-duplication of
the old delivery keys starts over. Upgrade the control plane first — the gateway needs its session routes and the narrower channel scope.

### The channel token

Set `orchestrator.channel_token` on the control plane (environment override
`AAESTRO_ORCHESTRATOR__CHANNEL_TOKEN`) and give the same value to the gateway as
`AAESTRO_CHANNEL_TOKEN`. It reaches exactly these routes and nothing else (any other route answers
`401`):

- `POST /v1/sessions` — the session is recorded as created by the channel (`created_by`)
- `GET /v1/auth` — answers `204` with no body; it only proves the token (the gateway uses it to tell a vanished
  session or run from a refused token)

and, **only for a session the channel itself created**:

- `GET /v1/sessions/{session_id}`
- `POST /v1/sessions/{session_id}/messages`

For an operator's session, an unknown id and a malformed id these answer the same `401` as any
other route the token does not reach — whether the session exists is not revealed (the control plane logs WARN
`channel session access refused`). Session listing and closing are operator-only. The session view carries
`carried_to`, the id of the session that took this one over (or `null`); that session inherits `created_by`, so it
is always one the channel can already read. Upgrade the control plane before the gateway — an older control plane
has neither `GET /v1/auth` nor `carried_to`.

and, **only for a run the channel itself submitted** (`submitted_by=channel` in the run record — the
runs of a channel session carry it):

- `GET /v1/runs/{run_id}`
- `GET /v1/runs/{run_id}/gate`
- `POST /v1/runs/{run_id}/decisions`
- `POST /v1/runs/{run_id}/steer`
- `POST /v1/runs/{run_id}/feedback` (reading feedback stays operator-only)

For a run an operator submitted, an unknown run or a `direct-` run with no record, these five answer
the same `401` the channel token gets on any other operator route — whether the run exists is not
revealed, so a leaked channel token cannot read, decide or rate an operator's run. Run listing, drain,
cancel, resume, fork and checkpoints stay closed to the channel token. **Run submission
(`POST /v1/runs`), direct invoke (`POST /v1/agents/{name}/invoke`) and the deployment list
(`GET /v1/deployments`) are operator-only now** — a channel reaches the graph or the agent only through its own sessions. The gateway uses the session routes for every message
and for agent answers, the first two run routes for run results (#1081) and gate notices (#1083)
the decisions route for approver buttons and the feedback route for ratings and comments (#1092); steer is still unused (#1084).

What that scope still allows: it can create a session on **any** graph or agent (and deployment) the
control plane accepts for a session target, post messages that start runs of its own sessions, and read
the turns of the sessions it created. It cannot read the deployment list or an operator's run. Treat it as a credential of the gateway process.

Rules:

- It must differ from `orchestrator.control_token` and `orchestrator.access_enforcer_token`; equal
  values fail config loading.
- Sessions it creates are recorded with `created_by=channel`, and the graph runs
  of those sessions carry `submitted_by=channel` in the run record and the control plane log
  (`operator` for the operator token). A direct task of an agent session is not kept in the run store and its log has no
  `submitted_by`; the session's `created_by=channel` tells who it belongs to. The run record keeps the submitter (`submitted_by`:
  `operator` | `channel`) from its first write; resume does not overwrite it. A fork run is the
  operator's (fork is operator-only), and a record without the field is the operator's.
- Decision, steer and rating audit lines carry `submitted_by` (who submitted the run) and `requested_by`
  (`channel` | `operator`, the token that asked). For decisions and steers this includes the lines for refused request bodies
  (body that is not JSON or has duplicate keys, a bad `by` or `gate_id`). When the run has no record
  (an operator request for an unknown run), only `requested_by` is logged. The values (`reason`,
  steer text, rating comment) are not logged. For a decision,
  `requested_by` is `system` when the gate was closed by expiry (`approval_timeout_s`) and `operator`
  when a drain of the waiting run closed it. A steer also logs an INFO line `run steer queued` on
  acceptance, with the same fields as the refusal line.
- When the channel token is refused (`401`) on one of the five run routes for an operator's run or an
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
4. Replies are plain text (markup disabled, `&`, `<`, `>` escaped) in the original thread. A direct message
   outside a thread (and a button press in one) is answered at the top level, not in a thread: the whole chat is one session,
   and a thread under the message would be another session. The `Rating recorded` answer to a rating button is
   posted at the **top level of the channel** too, not in the run's thread: Slack threads have one level, so only a
   message outside a thread can have replies of its own, and those replies are the comments (section 3, step 11).
5. To receive button presses, turn on **Interactivity & Shortcuts** in the app settings (with Socket
   Mode no Request URL is needed). Presses arrive as `interactive` envelopes, are acknowledged like
   messages, and the sender must be on the allow list (`CHAN_001` otherwise). Button labels are at most
   64 characters (and at most 75 after Slack escaping of `&`, `<`, `>`) and values at most 64 bytes;
   longer ones are refused, not cut, before sending (`VAL_002`). A press by an approver
   (`spec.users.approvers`) decides the gate (section 3, step 10), a rating press by any allowed user rates the run (step 11); any other press is ignored.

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
  messages handed to a session add `session_id`, run delivery lines add `run_id`. Failures carry `error_code`. Message text
  is never logged — only its length (`text_chars`). Run result sends are counted as
  `outbound`/`completed` or `outbound`/`failed`; their lines are `channel run delivered`,
  `channel run delivery failed`, `channel run ended, nothing to deliver` and
  `channel run delivery check failed` (no result text, never the value).
- Error codes: `CHAN_001` (user outside the allow list — logged, never raised), `CHAN_002` (platform
  rate limit, HTTP 429, retryable; a reply send is not retried). Startup refusals: `CFG_001` (unknown
  setting, unreadable or missing declarations, unsupported platform, Telegram polling conflict),
  `CFG_002` (credential not set or refused by the platform). Store failures are `STOR_003`.
- Audit: the graph runs of the sessions the gateway created carry `submitted_by=channel`; the sessions themselves carry `created_by=channel` (also for agent sessions, whose direct tasks leave no run record).

## 8. Security notes

- The message text is untrusted. It is passed only as the value of the binding's `input_key`; it never
  selects a graph, agent, deployment or run id.
- The text and the tokens are not logged. Error details carry key names and counts, never values.
- The store file is created with mode `0600`; a message body is removed when the message is done.
- An empty `users.allow` denies everyone. Sender ids are checked before a binding is even looked up.
- The gateway has no network path to agents; everything goes through the control plane routes in
  section 5.

## 9. Known limits and follow-ups

- The `steer` follow-up is passed to the control plane's session; whether it lands is up to the run (accepted at the
  next turn boundary, not guaranteed). An agent target accepts the `new_run` follow-up only.
- A steer can be settled as `ignored` although the agent of that run may have read it; later runs then do not see it in
  their history. This happens when the steer call ran past its 10-second total limit, when the outcome could not be
  written (a storage failure right after the agent accepted it — the turn stays unsettled until the 20-second limit),
  or when the control plane that passed it died or stalled. A next run waits up to 20 seconds for an unsettled steer
  before it starts.
- A session that takes over a closed one carries an excerpt of the old turns; a steer of the old session that was still
  unsettled when the excerpt was taken is left out of it.
- A watched session, turn or run that answers `401` (or `NF_001`) is treated as gone and its watch is closed — at the end of
  the poll cycle. The control plane answers the same `401` when the channel token itself is refused (a wrong or rotated token), so the
  gateway cannot tell a vanished session from a refused token. If **every** answer of a cycle is `401` and the auth check below fails too, it takes it for a token problem and
  closes nothing (ERROR `channel token refused for every watch, nothing closed`); only a cycle with at least one answer
  that proves the token closes its `401` watches — a check that succeeded, or a typed control plane `4xx` other than
  `401` / `403` (`NF_001`, `GRAPH_006`, … come only after the token passed; a formless `4xx`, such as a proxy page,
  does not count). A timeout, a connection failure, a `5xx`, a
  response of an unexpected shape or a defect in the check proves nothing. A cycle with no such answer (a single
  watch, say) calls the auth check (`GET /v1/auth`) once at its end and closes its `401` watches only when it answers
  `204`.
- An agent's answer is read from the session by polling, so it can arrive up to the poll interval (5 seconds at
  first, up to 60) after the task ends.
- A watched service run never ends, so it stays watched, at a 60-second poll interval. The interval is
  kept in memory, so after a gateway restart every run is polled every 5 seconds again for a minute. An
  approval notice, a run end or a resend can be up to 60 seconds late for a run watched that long.
- Approval buttons only approve or reject; editing state from a conversation is not offered.
- An approval press kept `pending` because the store could not be read (section 3, step 10):
  - Still `pending` an hour after it was received (`PENDING_MAX_AGE_S`), it is closed without a decision (ERROR
    `channel message pending too long, closed`, `TO_001`) and the approver is told nothing, even when the binding
    declares `run_failed`.
  - A press that passes the hour while it waits in the requeue can still be sent as a decision: the age is checked
    when a message is requeued and right before a session post, and a press makes no session post.
  - If both Approve and Reject of one gate were pressed and kept, they are not guaranteed to be decided in the order
    they were pressed (several workers, no order lock for presses). The control plane accepts one; the other gets
    `This approval has already been decided.`
- Ratings (#1092):
  - 7 days after the completion message was sent, a press gets no reply (WARN only); 7 days after the `Rating
    recorded` message, a reply to it is an ordinary message and starts a new request.
  - If the gateway dies after the control plane accepted a rating or comment and before the message is closed, the
    recovery sends it again and one more is stored. While the gateway cannot write the close to its store, the recovery
    sends it again about every minute and each time one more is stored; it stops an hour after the message was received
    (Pending recovery). `may not have been recorded` in an answer means no confirmation came back (an error or a timeout): it may
    be stored, and pressing or replying again adds another.
  - A message that reaches that hour is closed as failed (`TO_001`) even if its rating or comment was stored. For a
    press nothing is sent. For a reply the conversation gets `The request could not be completed (TO_001).` when the
    binding declares `run_failed`, otherwise nothing.
  - A comment is stored as one more rating with the same value, so a count of ratings includes the ones that carry a
    comment (`comment_chars` above 0). Pressing several times stores every press.
  - A comment on someone else's rating is stored with that rating's value under the name of the person who replied, even
    if they never rated, so the counts of `up` and `down` can grow without another press.
  - A reply to a `Rating recorded` message starts a new request when the gateway has not recorded that message: it
    died right after sending it, could not write the record (WARN `channel rating prompt not recorded`), does not know
    whether the send worked (a timeout, say, WARN `channel button reply failed` — the message may still be visible), or the
    reply came before the record was written.
  - Slack: a thread reply that carries a `subtype`, such as one also sent to the channel (`thread_broadcast`), is
    skipped like any other message with a subtype, so it is not stored as a comment. This was not checked against a
    real Slack workspace.
  - `aaestro` does not check that a graph declares `human_rating`: with `feedback_prompt` on such a graph the buttons
    appear and the press is answered `This run does not take ratings.`.
  - Agent targets have no ratings (`deliver` is for graph targets).
- Finished rows are pruned: right after start and then hourly, rows older than 7 days are deleted — `done`
  inbox rows, `sent` / `failed` / `closed` run deliveries, and `sent` / `failed` gate notices (a notice of a
  run still watched is kept), `rating_prompts` rows (which `Rating recorded` message belongs to which rating), `sent` / `failed` / `closed` turn watches, and `sessions` map rows that were not used for 7 days and whose
  conversation has no `pending` message (the next message of that conversation opens a new session). The run delivery and turn watch rows are
  kept while a message older than that is still `pending`, because the check before closing it (Pending
  recovery) can put its watch on again. A running gateway settles a message an hour after receiving it, so
  such a message is left only by a gateway that was down longer than that or that cannot check or record the close. `pending`, `watching`, `retry` and `sending` rows are never
  deleted. The 7 days exceed the platform redelivery window (Slack envelope retries last minutes;
  Telegram does not resend acknowledged updates and keeps unacknowledged ones for at most 24 hours), so a
  pruned key's message does not arrive again. A redelivery beyond that window is handled as a new message
  (not guaranteed against).
- `aaestro validate` does not check channel declarations yet; the gateway reads and rejects bad
  declarations at startup.
