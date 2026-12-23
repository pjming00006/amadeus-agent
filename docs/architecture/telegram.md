Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## 3. Telegram message routing

One bot does everything. Every slash command is in one table per component: the Lambda's `COMMANDS`
(`handler.py`: answered there, queued for the bridge, or queued only while the host runs) and the bridge's
`COMMANDS` (`bridge_controls.py`: all answered on arrival). `tests/test_wake_bot_tasks.py` checks that every
command in `/help` is routed and that the two tables agree. Unknown commands get "Unknown command, send
/help" from the Lambda straight away.

In the Lambda, `telegram_bot.py` is the Telegram adapter for the webhook: the Bot API client, the webhook secret
check and `ALLOWED_UPDATES`. It parses an update once and hands a neutral event to `inbound_rules.py`
(`telegram_inbound.py` parses it) or a button tap, as a `cards.Tap` (`telegram_cards.parse`), to
`handler.handle_tap`, which routes it by kind (`CALLBACKS`). `handler.py` has no Telegram transport or update
parsing (no Bot API client, webhook or raw update fields); the card port (`cards.py`) still picks the Telegram
adapter, `telegram_cards.py`, for card sends and `cards.bridge_chat`.

```mermaid
flowchart TB
  in["Telegram update<br/>(webhook to /telegram)"] --> auth{"secret header OK<br/>and user on allowlist?"}
  auth -->|no| deny["'Not authorized, your ID is N'"]
  auth -->|yes| kind{"what is it?"}
  kind -->|"button tap task:…"| cb["task Confirm / Cancel<br/>enable or delete schedule"]
  kind -->|"button tap chat:…"| chatcb["reply buttons, Stay, /chats, Retry → queue command<br/>old Continue with / Wait → out of date"]
  kind -->|"button tap email:… / sendas:… / drive:… / app:… / calendar:…"| emailcb["sign the email approval, Bot/Me choice, Drive share,<br/>app request or calendar change (HMAC)<br/>→ queue for the host's ra-email / ra-drive / ra-app / ra-calendar"]
  kind -->|"button tap repo:…"| repocb["check the stored proposal, create the private repo + deploy key on GitHub<br/>→ queue {repo_created} for ra-repo (clone)"]
  kind -->|"lambda: /sendas"| sendas["Bot / Me buttons<br/>(+ status request to the bridge if running)"]
  chatcb --> q
  emailcb --> q
  kind -->|"lambda: /wake /status /sleep /help /deploy"| hostcmd["Lambda handles it<br/>EC2 start / describe / stop"]
  kind -->|"lambda: /bill"| billcmd["Lambda handles it<br/>Cost Explorer: month to date<br/>by service + forecast"]
  kind -->|"lambda: /tasks /cancel /at /every"| taskcmd["Lambda handles it<br/>EventBridge Scheduler"]
  kind -->|"bridge-if-up: /host /usage"| hoststate{"host running?"}
  hoststate -->|no| hostno["Lambda replies 'is stopped; /wake'<br/>nothing queued, no wake"]
  hoststate -->|yes| q
  kind -->|"unknown /command"| unknown["'Unknown command, send /help'"]
  kind -->|"text, photo/document, bridge: /new /agent /jobs /job /stopjob"| q["SQS chat queue"]
  q --> state{"host state?"}
  state -->|running| done["bridge picks it up"]
  state -->|stopped| start["start instance<br/>'waking it'"]
  state -->|stopping| later["async: wait for stopped,<br/>then start"]
```

```mermaid
sequenceDiagram
  autonumber
  participant U as You (Telegram)
  participant T as Telegram API
  participant L as Lambda
  participant Q as SQS
  participant E as EC2
  participant B as Bridge (host)
  participant A as Agent (claude -p)

  U->>T: "what changed in the project today?"
  T->>L: webhook (secret header)
  L->>Q: queue message
  L->>E: describe instance
  alt host stopped
    L->>E: start instance
    L-->>T: "aws-agent was asleep, waking it"
    Note over E,B: about 1 to 2 minutes to boot
  end
  B->>Q: long poll (20 s)
  Q-->>B: message
  B->>T: typing...
  B->>A: provider_chat(conversation id), message on stdin
  A-->>B: {"session_id", "text"}
  B->>T: reply to your message
  T-->>U: answer
```

Inside the bridge (queue loop: `chat_bridge.py`; turns: `turn_core.py`), a main loop keeps commands fast while
agent turns run (up to 30 min each), and two workers run turns of different chats at the same time:

```mermaid
flowchart LR
  q["SQS chat queue"] --> main["main loop<br/>long poll"]
  main -->|"every /command: /new /agent /where /chats /devchat /overview /host /usage /jobs /job /stopjob,<br/>stay / New conversation / /chats number / Retry taps (delete, answer now)"| tg["Telegram reply"]
  main -->|"chat text, Continue-with taps, tasks<br/>(kept in SQS while waiting)"| pending["pending, oldest first"]
  main -->|"after each poll: forwarded-email and<br/>failed-job spools (in memory)"| pending
  main -.->|"/new: kill that chat's running turn,<br/>drop its waiting messages"| worker
  pending -->|"pick(): one turn per chat,<br/>at most MAX_TURNS = 2"| worker["workers<br/>(MAX_TURNS threads)"]
  worker -->|"delete, then provider_chat<br/>(own process group)"| tg
```

- `/new [PROFILE] [-- message]` takes effect at once, even mid-turn: there's one current conversation per chat, so the
  bridge kills that chat's running chat turn (`provider_chat` runs in its own process group; the worker
  sees the turn was aborted and sends and saves nothing from it), deletes that chat's waiting chat
  messages from SQS, resets the chat (profile, conversation, history, stalled
  message; the old conversation is parked, reachable by reply) and replies "🆕 New conversation" + "Profile: X"
  ("Reply to an old message to go back to it." when the old one had anything, "Stopped the unfinished reply."
  if one was killed). A
  message after `/new` becomes the next turn. Sent as a reply, `/new` passes the quote to the new conversation
  as context: its message is queued with `here` (no reply-switch back), and a bare `/new` (or bare `/here`)
  keeps the quote in the chat state (`carry`) for the next message, used once. The chat queue is a standard SQS queue (no ordering), so
  `/new` uses SentTimestamp and saves it in the chat state (`new_at`). It drops messages sent before
  the latest `/new` and ignores older resets. If a newer message started first, the bridge moves it
  to the new conversation only before provider dispatch or after a confirmed safe refusal. Otherwise
  it stops the reply and leaves completed actions in place. A killed turn whose output pipes
  stay open (a detached child) is given up on after 10 s, so the worker can't hang. Scheduled task runs aren't conversation and are left alone,
  and background dev jobs run in their own service.
- Each conversation stores its profile ID. The bridge resolves launch settings and file capabilities
  from the profile before dispatch.
- `/agent` reads the chat state under the same lock as `/new` and the worker, so it's right straight
  after a `/new`.
- After each poll the main loop also reads two spools: forwarded email with an owner's note
  (`lib/chat/mail_turns.py`) and failed dev jobs (`lib/devjobs/job_failures.py`, [Background dev jobs](dev-jobs.md#background-dev-jobs)).
  Each becomes one task-like turn (never aborted by `/new`, the task idle clock); a failed job's turn
  resumes the conversation that queued it when it can. Its `Retry` button (`chat:retry:<job id>`) is answered
  on its own thread (the branch lookup asks GitHub) and re-queues the job once.
- Chat turns get `RA_CONV_ID` (the conversation they run in) next to `RA_CHAT_ID`: `agent-dev` stores it as
  the job's origin.
- Every message to an agent (chat turns, handoffs, task prompts) starts with a fresh
  `[Now: Tuesday 2026-11-24 18:29 Europe/Paris]` line. `RA_INSTRUCTIONS` has the time too, but
  Codex applies its `developer_instructions` only when a conversation starts, so a resumed Codex chat
  would otherwise see the time the conversation began. The line isn't stored in the chat history,
  and a reply that echoes it has it stripped.

- `/host` reads `/proc`, disk usage and load, dev jobs (`lib/devjobs/dev_jobs.py`), the deferred-restart flag and
  the idle auto-stop estimate (`lib/host_status.py`). The Lambda only forwards it while the host runs.
- `/usage` (`lib/usage_limits.py`) runs each chat provider's optional `providers/<name>/usage.py` in parallel
  (10 s HTTP timeout, on its own thread so the main loop keeps polling): Claude asks
  `api.anthropic.com/api/oauth/usage`, Codex `chatgpt.com/backend-api/wham/usage` (falling back to the last
  `rate_limits` in `~/.codex/sessions`), each with the CLI's own stored token, read-only. Only percentages,
  windows, reset times and the plan name are shown; tokens, e-mail and account IDs never leave the module.
  DeepSeek has no limits: it shows this month's spend, a gateway estimate from the trace events
  ([deepseek-provider.md](deepseek-provider.md) "Monthly spend in /usage").
  Like `/host`, the Lambda only forwards it while the host runs.
- Waiting messages stay in SQS (not deleted) and are re-received every 60 s visibility timeout; the bridge
  matches them by MessageId and keeps the newest receipt handle. If the bridge restarts, they come back and
  still run. A message is deleted just before its turn starts, so a crash mid-turn never replays it.
- **Concurrency** (`Bridge.pick`, `bridge_workers.MAX_TURNS`): each chat is one lane. A chat's turns of every
  kind (messages, taps, its scheduled tasks) run one at a time in SentTimestamp order, and a newer message never
  passes an older one of the same chat; different chats run at the same time, at most `MAX_TURNS` (2) turns in
  all (one constant: 3 is a one-line change once memory allows). Task-kind turns (scheduled tasks, follow-ups,
  forwarded-email, failed-job and decision turns) use at most `TASK_TURNS` (`MAX_TURNS - 1`) slots, so the
  last one is always free for an owner's chat. A failed job's investigation (read-only, [Read-only
  turns](#read-only-turns)) runs alone: it starts only when nothing else runs and nothing starts beside it,
  because root treats every process in the bridge's service as part of it. Dev jobs stay in their own
  service, one at a time.
- **Per-chat state:** the running turns are a map chat → Turn. Settings changes hold later turns in their
  own chat for up to 10 seconds. A Switch model ▸ profile tap has no such deadline: it waits in its chat's turn lane
  like a message. Slow profile checks run outside the bridge state lock. The bridge
  saves conversation changes with one atomic write under the state lock and publishes them in memory
  after the save succeeds. A failed write leaves the previous conversation in effect and sends one
  failure notice. A stalled write can delay dispatch past the deadline in any chat.
- **Tracing:** each turn event carries `queue_ms`, `slot_wait_ms` and `concurrency` ([Tracing](tracing.md#tracing));
  the journal has a "turn started in chat … : n/2 running, waited …" line per turn. `/host` shows the running
  turns and the waiting messages.
- **Busy host:** `agentctl idle-check` counts the bridge's running turns (its `provider_chat` children, read from
  `/proc` by root: `ra_common/turn.py` `bridge_turns`) as activity, and `sudo ra-sleep` refuses while another
  chat's turn runs (`--force` overrides), like a dev job.
- **Stopping** (deploy restart, power-off): SIGTERM reaches only the bridge (`KillMode=mixed`). It stops polling
  and starts nothing new (waiting messages stay in SQS for the next bridge), gives running turns 90 s
  (`DRAIN_SECONDS`; `TimeoutStopSec=130` covers it with the last SQS poll) and sends "⚠️ Reply interrupted" to
  each chat whose turn is still running ("Send your message again"; a task runs at its next time).
  `agentctl install` logs how many turns were running before it restarts the bridge.
- **Shared files:** two turns may work in the same git checkout or memory file. `agent-tasks.md` tells the
  agent to run git changes under `flock /tmp/ra-git-<repo>.lock` and retry on `index.lock`, and to re-read a
  memory file right before a small edit. The CLIs' own account dirs were already shared by Remote Control,
  bridge turns and dev jobs running side by side; the host's own writes into them are atomic
  (`codex_ensure_rules`: temp file + rename) or install-time only (`mcp_sync`, skills).
- Commands are deleted on receipt and answered. `/new PROFILE -- message` instead stays in SQS as the pending turn
  for `<message>`; if the bridge restarts before it runs, the `/new` is simply done again.

The bridge keeps each chat's conversations in `~/.local/state/remote-agent/telegram-chats.json` and
continues the current one with `--resume` until you send `/new` or reply to another one's message
([Conversations](#conversations-reply-to-switch)). Next to it, each chat keeps its last 10 messages
(user and agent, each cut to 1500 characters) for `/chats` titles and whether a conversation is worth parking; a
profile switch (Switch model ▸ or the usage-limit fallback) carries the history from the transcript store instead.

### Files (photos and documents)

```mermaid
flowchart LR
  you["you: photo / document<br/>(+ caption)"] --> lam["Lambda: owner check,<br/>largest photo size, ≤ 20 MB"]
  lam -->|"file_id, name, mime, size,<br/>caption (no bytes)"| q["SQS chat queue"]
  q --> br["bridge worker"]
  br -->|"getFile + download<br/>(bot token)"| disk["~/files/YYYY-MM-DD/name<br/>0700 dirs, 0600 files"]
  br --> feat{"agent has the feature?<br/>(provider_features)"}
  feat -->|no| hint["'saved, but X can't read images:<br/>/new Y'"]
  feat -->|yes| agent["provider_chat: path + caption +<br/>untrusted note (codex: --image)"]
  agent -->|"tg-send FILE"| out["sendPhoto / sendDocument<br/>to the owner's chat only"]
```

- The Lambda never touches file bytes; it queues only Telegram's `file_id` and metadata. Telegram's 20 MB
  `getFile` limit is checked there (from the update's size) and again by the bridge while downloading.
- **Albums:** Telegram sends each photo of an album as its own update with a shared `media_group_id`, which the
  Lambda passes on. The bridge's worker (holding that chat's lane, so no other worker takes a photo alone) waits until 1.5 s pass without another photo of that album
  (`chat_album.ALBUM_WAIT`), takes the rest of it out of the pending queue and runs one turn: every file saved, one
  `[owner sent a photo: ...]` line each, and the caption (Telegram puts it on just one photo).
- `host/lib/chat/chat_files.py` sanitises names (last path component only, no control/bidi characters, no
  leading dot), creates files with `O_EXCL` (collisions get `-1`, `-2`...) and refuses a symlinked folder.
  Storage is persistent and never cleaned automatically; the agent deletes files when the owner asks.
- **Untrusted content:** a file (or a photo of text) can carry prompt injection like a web page. The message
  says so, and `agent-tasks.md` tells the agent to follow only the owner's own messages. The same tool rules
  apply as for any untrusted input (tasks need a Confirm tap, email goes only to the allowlist, `tg-send`
  only reaches the owner).
- **Features:** each `provider.sh` may define `provider_features` (fixed vocabulary in `chat_files.FEATURES`:
  `images documents usage`; anything else, or no function, means unsupported). The bridge uses it to refuse
  files the current agent can't read (the file is still saved) and for `/agent`. Images also go to
  `provider_chat` in `RA_IMAGES` (codex attaches them with `--image`; Claude opens the path with Read).
  Both CLIs get `--add-dir ~/files` so they can read and delete there.
  `agent-tasks.md` names the folder by absolute path (`{FILES_DIR}`, filled in from `chat_files.FILES_DIR`
  by `turn_core.instructions()`) and tells agents to look there first (newest day first) when the owner
  mentions an earlier file without a path, not in the working directory.
- **Outbound:** `tg-send` runs as the agent user (no sudo): only files it can read, ≤ 50 MB, never
  executables/scripts (ra-email's blocked list plus shell/Python, `#!` or executable headers) or obvious
  secrets, and only to an allowlisted user's private chat (`RA_CHAT_ID` if it's on the allowlist, else the
  first `telegram_user_ids`). It reads the bot token from SSM like the bridge.

### Replies and quotes

When the owner replies to a message (or selects part of it to quote), the Lambda (`telegram_inbound.quote_of()`) adds
`reply_to` to the SQS body: who wrote it (`bot`, `owner`, or `other` with a name for `external_reply` and
forwarded messages), the quote Telegram sent if any (`partial` only when the owner picked it, `is_manual`;
else the message's text or caption, capped at 4000 characters) and a media note (`[photo]`, `[file: name]`,
...). On the host, `host/lib/chat/chat_quotes.py` puts it in front of the turn's text (after a file's
description, so captions get it too), cut to 2000 characters, with a known agent's `[agent] ` label removed;
names and media notes are flattened to one line, and someone else's message is marked as context, not the
owner's instructions:

```
[Replying to the bot's message:]
> quoted line 1
> quoted line 2

<owner's new text>
```

It's context only: the Lambda and the bridge route slash commands from the owner's own `text`, never from
the quote. The chat history (cut to 1500 characters per message) stores a copy with the quote cut to 300
characters, so a `/chats` title still shows what the owner asked.

### Emoji reactions

The webhook's `allowed_updates` (`ALLOWED_UPDATES` in the Lambda's `telegram_bot.py`, same list in
`scripts/wake-setup.sh`) includes `message_reaction`. The Lambda (`telegram_inbound.reaction()`, `inbound_rules.handle_reaction()`) takes only an allowlisted
user's reactions, in their private chat (chat type `private`, chat id = that user id) or in a `group` /
`supergroup` (allowed by the user, like messages; the bridge keeps only chats it knows). Anonymous reactions
(`actor_chat`, no user), channels and anyone else's are dropped. It queues
`{"reaction": {"message_id", "emoji", "old", "date"}}` with plain labels (the emoji, `[custom emoji]`,
`[paid ⭐]`). It never wakes the host and never answers; while the host is off the update waits in the queue
(1 day retention). Not in the activity log: a reaction changes nothing.

The bridge's main thread stores it in the chat state (`reactions`, `host/lib/chat/chat_reactions.py`): no turn, no
reply, not owner activity for the idle clock. The `msgs` index finds the conversation and the reacted message's
time and excerpt (bot messages keep their reply's first 60 characters). A message whose conversation is gone
goes to the current one; one that isn't indexed (a notice, a button message) is dropped. A newer update for the
same message replaces the pending one; taking the reaction off cancels it (after delivery: a "removed" line).
At most 10 per conversation, none older than 7 days. The next chat turn of that conversation gets one line each
in front of its prompt: `[owner reacted 👍 to your message from 19:24: "Booked the 9:10…"]`.

The same per-conversation list also carries the owner's decisions on the agent's requests ([Owner decisions
reach the agent](#owner-decisions-reach-the-agent)), with the same cap and expiry.

Existing installs: the Lambda checks the webhook once per cold start (async `{"webhook_check": true}`,
`telegram_bot.ensure_webhook`: `getWebhookInfo`) and re-registers it with the same URL and secret when `allowed_updates` lacks a type, so a
deploy of the Lambda is enough.

Groups: Telegram sends `message_reaction` updates only to a bot that is an **administrator** of the chat (Bot
API, `Update.message_reaction`; private chats need nothing). So the owner's reactions in a group (a topic
group too) reach the agent only once the bot is made an admin there (no admin rights need to be ticked).
The bridge maps them like private ones: that group's `msgs` index, that group's conversation.

### Owner decisions reach the agent

When the owner decides on something the agent asked for (task Confirm/Cancel, follow-up Cancel, email
Send/Discard, Drive Share/Discard, calendar and ra-app Approve/Discard, repo Create/Discard, PR card
Sync/Ignore) or a deploy finishes, the conversation that asked learns the outcome (`host/lib/chat/chat_decisions.py`),
so it doesn't go on from stale state.

```mermaid
flowchart LR
  ask["agent's request<br/>(sudo ra-*, agent-tasks)"] -->|"proposed + conv/chat/account"| log["activity log<br/>(host file + Lambda bucket)"]
  tap["owner's tap / result / deploy"] --> log
  tap -->|"Lambda pushes it (chat queue)"| dec
  log -->|"bridge reads: host 15 s, bucket 5 min,<br/>a chat turn first if > 30 s"| dec["chat_decisions.py"]
  dec -->|"context line"| conv["origin conversation's next turn"]
  dec -->|"--notify-agent, failed deploy"| turn["one turn there (rate-limited)"]
```

- **Origin.** The request's own activity event carries where it came from: the root tools add
  `ra_common.activity.origin()` (`RA_CONV_ID`, `RA_CHAT_ID`, `RA_ACCOUNT`, kept through sudo; well-formed or
  left out) to every `proposed` event; `agent-tasks` sends `conv_id` and the Lambda records the same details
  (`tasks.request_origin`). A PR conflicts card's taps (source `job`) go to the conversation that queued each
  PR's dev job (`pr_sync.card_origins`). A deploy result or rollback has no request: it goes to the owner's
  current conversation. Only a routing hint (the agent sets its environment): it decides where a line goes,
  nothing else.
- **Push.** The Lambda's `activity.record()` also queues every event of `task`, `followup`, `repo`, `deploy`
  and `job` on the chat queue (`activity.push()` -> `send_to_bridge`, `{"activity_event": ev}`, the path
  reactions use; never wakes the host, waits in the queue while it's off). The bridge's main thread runs it
  through the same code (`chat_decisions.receive`): same line, same "seen" dedupe (the later read of the
  bucket adds nothing), same wake rules. An owner decision on a request the bridge hasn't seen yet reads the
  bucket first (its proposal is there). The deploy result is written to the bucket by CodeBuild, not the
  Lambda, so it comes by reading. Trace: `decision.push` action events (source, line count; refusals too).
- **Before a chat turn.** The worker reads both halves first when the bucket was last read more than 30 s
  ago (`chat_decisions.catch_up`), waiting at most 5 s (a slow S3 never holds the turn; the read finishes in
  the background). Lines are taken when the turn starts, not when its message arrived, so a message that
  waited behind another turn gets what came in meanwhile. Trace: `decision.catch_up` (ok, or error/timeout).
- **Reading.** The bridge's main loop reads this host's half every 15 s and the bucket every 5 min (and at
  start: a deploy restarts the bridge), only the objects of `task`, `followup`, `repo`, `deploy` and `job`
  (by key name), from its last read on (10 min overlap, at most 7 days back; a first run starts from now).
  Each event is handled once; state in `~/.local/state/remote-agent/decisions.json`. Cost: a few S3 LIST and
  GET calls per 5 min while the host runs, well under $0.10 a month.
- **Passive (default).** One line per request in the conversation's pending lines (`chat_reactions.add_line`:
  10 per conversation, 7 days), in front of its next turn; a later result replaces the pending line:
  `[19:55 owner approved email draft d1e2f3a4b5c6: 'to hotel@example.com: Late check-in' → sent]`. No turn,
  no message, nothing woken. The subject and result details are the agent's text, so `line_of` drops quotes,
  turns `[ ]` into `( )` and line breaks or invisible characters into spaces: a subject can't forge a line.
  The line goes to the request's chat when the bridge knows it (it has a conversation there: an allowlisted
  user talked there, so a group the owner asked from gets its own lines); an unknown chat means the owner's
  private chat. A conversation that's gone (or unknown: a scheduled run's request) means the chat's current
  one; no chat at all: dropped. A task's `deliver` / `move_chat` events (below, "When the task's chat is
  gone") are not decisions and add no line.
- **Active (opt-in).** `sudo ra-repo request NAME --notify-agent` and `sudo ra-app --notify-agent APP ...`
  record `notify: true`; a failed deploy or a rollback counts as one too. Once the outcome is final (not just
  "approved": the clone, run or send decides), the bridge queues one turn (`RA_TASK_KIND=decision`, task idle
  clock, never aborted by `/new`) that resumes the conversation with its pending lines and
  `lib/prompts/decision-wake.md`; the reply comes as "🔔 After your decision" (NO_UPDATE sends nothing). At most 6 a
  day and one per conversation per 10 min; when limited, or the conversation can't be resumed, the line waits
  for the next turn. That turn approves nothing: approvals stay the owner's taps. If the stored group
  is unknown or the send fails because the group is unusable, the private reply gets one `↪️ Sent here` line
  with a reason and where to make the next request.

### Feed

In owner chats, the Feed summarizes other chats and conversations since this conversation's
last turn (`host/lib/chat/chat_elsewhere.py`). When there are updates, this line follows the chat headers
and any [Open loops](open-loops.md) block. The platform adapter selects the [setting](user-settings.md)
through `board_share.feed_kind`. Telegram uses `feed_private` for private chats and `feed_non_private` for
groups. Both default to `on`. Platforms without an adapter get no Feed.

```
[Feed since 22:40: 23:12 deploy 253e53b ok · 23:10 job m1lke7 review approved at abc1234 (example #125) · 23:05 task t9a1 confirmed in group (untrusted title) "Reminders" · +2 more]
```

- **What counts** (`RELEVANT`, a constant): task created / confirmed / moved / cancelled, follow-up set /
  cancelled, deploy result and rollback, email sent / discarded, Drive share done, calendar change approved,
  repo created, ra-app request approved, direct app writes done or failed (app and verb only),
  dev jobs queued / done / failed, and [Subscription](pr-subscriptions.md)
  starts, delivered events and endings, and the latest [owner override](dev-jobs.md#owner-overrides) recorded or
  applied per PR (id and count, never its text), and the latest [outside review](dev-jobs.md#outside-reviews) per PR
  (outcome and count, marked self-reported). Each Subscription appears only outside its own conversation. A queued
  job's entry goes once it starts or the owner stops it, and nothing shows for either.
- **Not repeated here:** a request made in this conversation (its decision lines say it) and anything
  `chat_decisions` put in this conversation as a line (e.g. a deploy result in the owner's current one).
- Each item shows a source, ID, outcome, PR number when available and where it happened. Cached group titles
  are quoted, capped at 64 characters and marked as untrusted.
- **Where it comes from, fast:** the activity log only, no S3 read of its own. `chat_decisions` already reads
  both halves of the log (this host's files on a bridge poll at most every 15 s, the bucket every 5 min, the pushes,
  plus a turn's catch-up) and hands every new event to `chat_elsewhere.note()` (an item reaches the Feed at the next
  bridge poll that reads it), which keeps a small digest (300 items, 24 h) in `decisions.json`. The turn
  reads that file only (written atomically, so no lock and no wait on a running S3 read). Dev jobs and
  Subscriptions reach the log through root ([Loop events](activity-log.md#loop-events)). An event's origin: the
  agent's request carries its conversation and chat (`RA_CONV_ID` / `RA_CHAT_ID` via
  `ra_common.activity.origin()` and the Lambda's `tasks.request_origin`); a job or Subscription line carries the
  one root took from its signed copy; the owner's tap only carries the request id and takes its request's
  origin. The owner's own commands (`/at`, `/every`, `/deploy`) have none: they show in every conversation.
- **Watermark** per conversation in the chat state (`"elsewhere": {conv_id: epoch}`), moved at each enabled chat turn;
  an item counts when the bridge noted it after that (an event read late still shows once). Both times are the
  same clock with fractions of a second, so an item noted in the second of a turn's read shows in the next turn. A fresh
  conversation looks back 2 h, none more than 24 h. At most 5 items, newest first, `+N more` for the rest, times
  in the owner's zone.
- **Never fails a turn:** any problem is logged and traced (`elsewhere.digest`, outcome `error`, the exception's
  class), and the turn goes on without the line. Enabled turns [trace](tracing.md) the size and counts. Disabled turns trace `setting_off`.
  Only chat turns get it (not scheduled tasks, mail, job-failure or decision turns).
- The agent's instructions (`lib/prompts/agent-tasks.md`) call it background, not a request.

### Conversations (reply-to-switch)

`reply_to` also carries the replied-to `message_id` (messages in this chat only). The chat state
(`host/lib/chat/conversations.py`) keeps every conversation of a chat: the current one inline (the `agent`,
`account`, `session`, `history`, `stalled` keys the bridge has always used, plus `conv_id`, `title`, `created`,
`last_active`, `last_reply`, `ctx`), the others parked under `convs`, and an index `msgs`
(`message_id -> [conv_id, time]`, plus the start of the reply for bot messages: [Emoji reactions](#emoji-reactions)).
`telegram_api.Telegram.send()` returns the sent message ids, so the bridge
indexes the owner's message and every part of the agent's reply after each turn, and a scheduled run's result
(its session becomes a parked conversation titled "⏰ <summary> <MM/DD>"; a `NO_UPDATE` run sends and registers
nothing). Notices, buttons and command answers aren't indexed. Pruning: entries older than 30 days or beyond 400
per chat; a parked conversation no entry points at is dropped. An old single-session chat is migrated on first
use (it becomes the current conversation).

```mermaid
flowchart TD
  msg["owner message with reply_to.message_id"] --> idx{"msgs[message_id]"}
  idx -->|"none, current conversation, or /here"| cur["run in current conversation,<br/>quote as context"]
  idx -->|"another conversation"| ok{"agent installed, account usable,<br/>session known?"}
  ok -->|no| fb["notice: why not; run in current"]
  ok -->|yes| sw["make it current; notice ↩️ + Stay in Previous button<br/>(sent before the turn); run there"]
  sw -->|"resume error / usage limit"| back["switch back, say why, run in previous"]
  sw -.->|"tap chat:stay:&lt;id&gt; (Lambda → SQS)"| stay["main thread: abort the switched turn (like /new),<br/>switch back, queue the same prompt there"]
```

The stay tap and the answers' New Conversation button arrive the same way: the Lambda's `handle_chat_callback` (`bridge_taps.py`, on the neutral `cards.Tap` like the other bridge buttons)
queues `{"command": "stay", "token"}` or, for the answers' buttons, only the envelope
`{"command": "new", "chat_id", "user_id", "trace_id", "platform"}` (`reply_envelope`: nothing from
the tapped answer, so their result and failure notices are new messages, not replies to it), and the bridge answers
them through `host/lib/chat/bridge_buttons.py` (`bridge_controls.py` has the handlers).

**Chat buttons.** The agent has the bot token, so it could put any `chat:` callback data under a button and
message of its own ("Got it" that queues a sync job, recorded as your choice in the activity log). The Lambda's
`chat_button_ok` (`bridge_taps.py`: it reads the tap's labels and text, never Telegram's own fields) accepts a `chat:` tap only when the button carries the bridge's own label for that action
(`Stay in Previous`, `Retry`, `Sync #N`, `Ignore`, a number on `/chats`) and sits under that card (its first line: `↩️ Switched conversation`, `🛠 Job <id> failed`, `⚠️ PR conflicts with …` (or the older `⚠️ PR(s) conflict with …`) listing `#N`, `💬 Recent
conversations` with that number); otherwise nothing is queued and the refusal is logged. `New Conversation`
(`chat:new`, on every agent answer), `Switch model ▸` and `◂ Back` (`chat:model`,
`chat:back`) need only their own label and an allowed user in a chat (a profile in that menu, `chat:sw:<profile ID>`,
needs the owner; the host checks its label, docs/architecture/chat-channels.md): they carry no state, and a copy does no more than typing `/new`. Not a MAC: the bridge runs
as the agent's user, so no key there would be secret from it. The agent can still post a faithful copy of a card,
but then you see what the button does. A stay tap is out of date once the owner sent another chat message
(`owner_sent` watermark, or one waiting), switched again or ran `/new`; then it only says so. A tap before the
switched turn's prompt is ready (its file still downloading) sets `stay` on the switch record; `handle()` then
goes back and runs the message in the previous conversation as soon as the file is in (or just goes back if the
file couldn't be received; a later tap on such a switch, `no_turn`, also just goes back). `/here <text>` is
queued like a chat message flagged `here` (never switches; also as a file's caption, the one caption that is a
command); `/where` is answered inline. `/chats` lists the most recently active conversations
(current + parked) and remembers the numbering. The [display preferences](user-settings.md#agent-requests)
default to five conversations and 15 title characters. `/chats <n>` or a number button (`chat:go:<conv_id>`) makes that
one current, refused while a chat turn of that chat runs or waits.

### Idle-conversation notice

`Bridge.idle_tick()` (main loop, every 30 s, not in the first 90 s after a start so a message that woke the host
arrives first) shows one notice when the current conversation's last reply is
`chat_idle_notice_minutes` old (`agent_settings`, default 30, 0 = off), the owner sent no chat message since it
(`owner_sent`, so one that hit the usage limit or ended early counts too), nothing of that chat runs or waits, it
has a session, and the last turn's context was at least 50k tokens (`host/lib/chat/chat_idle.py`; unknown size:
sent without numbers). Context ≈ prompt tokens per model call of the last turn (input + cache reads + cache
writes / `num_turns`), cost = its `total_cost_usd`, both from the `metrics` provider_chat reports. Codex reports
`num_turns: null` and its usage sums every model call of the turn, so its size is unknown (and its cost too):
its notices have no numbers and the 50k skip doesn't apply.

Even a silent message (`disable_notification`) still shows a banner and a badge on the owner's phone, so the
notice goes onto the agent's last reply instead: `editMessageText` appends one line to that reply's last part
(`💤 Idle 35 min · context ~170k · last reply $0.62`, HTML-escaped when the part was sent as HTML), keeping the
New Conversation / Switch model ▸ pair the answer already has: the notice has no buttons of its own. Edits notify
nobody. The bridge keeps that part as it was sent (`reply_msg` in the chat state: conversation, last reply, message
id, text, html, and whether it carries the pair: an error reply gets the line and no buttons; set after an answered chat reply, a fallback's answer included; `Telegram.send(sent=...)`). The silent new message ("💤 Conversation
idle" card, with the same pair) is the fallback when there is no such part for the current conversation's last reply (e.g. a job
investigation's reply came last), the reply is over 48 h old, the text would pass 4096 characters, or Telegram
definitively refuses the edit. A flood limit or lost acknowledgement stops delivery without a new
message. Each notice writes one `chat.idle_notice` action event (tool `bridge`) with `mode` `edit` or
`send`, the fallback's reason code (`no_message`, `too_old`, `too_long`, `edit_failed`). The notice is
recorded in the chat state (`idle`: time, conversation, last reply), so a restart doesn't resend it and the next
reply starts a new idle period.

A reply whose context is at least 25% above the [requested compaction point](chat-compaction.md#long-chat-nudge)
uses that same edit path immediately. Each conversation keeps the highest threshold it reached, starting there
and increasing in steps of 80,000. The old `agent_settings.chat_context_nudge_tokens` is ignored. A reply can
pass several thresholds and shows one nudge for the highest.
Unknown context skips the nudge. The size nudge counts as the notice for that reply. It writes a
`chat.context_nudge` action with the threshold, token estimate and delivery mode. A subsequent chat turn
receives `[Context: ~150K tokens per call]` under the time and chat headers if the previous reply's estimate
was at least 80,000. The bridge omits this header from fallback history and strips it from echoed replies.

**New Conversation** (`chat:new`, command `new`) is exactly `/new` on the chat as it is when the tap is handled
(the same barrier, the same stop of an uncommitted turn, the same notice). **New + Summary** (`chat:newsum`) was removed
(owner decision 2026-12-15: auto-compaction handles long chats, and Switch model ▸ and the usage-limit fallback carry
the raw history across profiles). On an answer or idle card sent before that, its tap gets the Lambda's toast "This
button was removed." and queues nothing (`bridge_taps.REMOVED_DATA`); a `previous_summary` saved in the chat state is
ignored. A New Conversation tap can arrive while the worker that sent the reply is still publishing its size notice: it
waits for it. The idle notice's older buttons (`chat:idlenew:<token>`, `chat:idlesummary:<token>`) are refused by
the Lambda as out of date and change nothing.

### Pinned overview

One message in the owner's **private** chat with the bot (never a group), pinned and edited in place
(`host/lib/chat/overview.py`): what waits for the owner's tap (email drafts, Drive shares, calendar changes, ra-app
requests, repo requests, tasks waiting for Confirm, the live PR sync card; up to 8 lines, then "+N more"), dev jobs
(running: id, phase, minutes, title; queued: count and the next 3), active tasks firing in the next 24 h (local
time) and an "Updated HH:MM" line. Bold labels (HTML), no tables (docs/STYLE.md).

- **Sources, all read-only and without sudo.** Approvals come from the owner's activity log
  ([Activity log](activity-log.md)): a root tool's `proposed` event with no later closing event (approved, sent,
  done, discarded, expired, failed ...) and less than 24 h old (every tool drops a request then). The host half is
  read from its files; the Lambda's half only for `repo` objects (Create/Discard taps), at most every 10 min or
  after a push. The tools' own pending dirs are root 0700 under `/srv/agent/secrets`, and five `sudo ra-* --list-pending`
  runs per refresh would each write audit lines and action events, so the log (which already holds every request
  and outcome) is the source. Tasks: `agent-tasks list` (the Lambda; at most every 10 min, or after a task or
  follow-up event reached the bridge). PR cards: `pr-sync.json` (a repo's live card while it's open). Jobs: the
  job files. Shown: subjects, summaries and titles only, never bodies or prompts.
- **When.** The main loop's tick (after each SQS poll) compares the mtimes of the job files, `pr-sync.json` and
  today's activity files, plus a flag `chat_decisions` sets for every event it pushes or reads; a change starts
  a refresh on its own thread, at most one per 20 s. A safety refresh runs every 10 min. A refresh whose text
  (without the "Updated" line) is unchanged edits nothing, except the safety refresh. Nothing here is a turn,
  queues anything for the Lambda, wakes the host or counts as owner activity for idle stop.
- **The message.** Sent with `disable_notification`, then `pinChatMessage` with `disable_notification: true`; its
  id is in `~/.local/state/remote-agent/overview.json` (with on/off and the last text). An edit Telegram answers
  "message to edit not found" (deleted) sends and pins a new one; on the safety refresh, a private chat with no
  pinned message at all (unpinned by hand) gets ours pinned again (a pin of the owner's own is left alone).
- **`/overview on|off`** (Lambda: a bridge command, recorded in the activity log as `chat overview started`
  with `set`; the bridge checks the user again): `off` unpins it, forgets it and stops updating; `on` (the
  default) sends a new one at the next tick; bare `/overview` shows the setting.
- **Failures** never touch chat turns: each source is guarded (a failed one is left out, the event's reason
  `partial`; tasks show "unavailable"). A refresh that changed something, repaired the pin or failed writes one
  `overview.refresh` action event (tool `bridge`; meta `mode` `create` / `edit` / `recreate` / `repin` /
  `unchanged` and counts; `error` with a fixed reason such as `partial`, `pin_failed`, `refresh_failed`); an
  unchanged successful refresh writes none. `/overview on|off` writes `overview.on` / `overview.off`
  ([Tracing](tracing.md)).

### How agent replies look (Markdown → Telegram HTML)

Agent replies (chat turns, a usage-limit fallback's answer and scheduled-task results: everything that goes
through `labeled()`) are sent with `tg.send(..., markdown=True)`. `host/lib/chat/telegram_format.py` (stdlib only,
the same for every provider) turns the reply's Markdown into Telegram HTML (`parse_mode: "HTML"`):
bold/italic/strike/`code`/links become tags, headings a bold line, `>` quotes a `<blockquote>`, bullets `•`,
fences a `<pre>` (with the language), and GitHub pipe tables an aligned `<pre>` (CJK/emoji count as two
columns, a `─` rule under the header; wide tables scroll sideways instead of wrapping). Everything else is
escaped, so the HTML is always balanced. Long replies are split between blocks (a block over the limit is
split by lines with its tags closed and reopened), under 4000 UTF-16 units per message. If Telegram still
refuses a part (`ok: false`, e.g. "can't parse entities"), that part goes again as its original Markdown in
plain text. Buttons go on the last message either way.

An owner chat answer with earlier messages of the turn (the process, [chat channels](chat-channels.md)
`send_answer`) starts with them collapsed: a bold "Earlier messages" line, then one `<blockquote expandable>`
(`telegram_format.process_block`) with the newest ~1500 characters of them, "… older part cut" on its first
line when older ones were left out. Inside, lines keep their inline formatting; headings are bold, and quote
markers and code fences are dropped, as a blockquote holds no other block. The block shares the first
message with the final answer when both fit under the limit, else it is a message of its own; the final
answer is split exactly as without it, replies to the owner's message from the first message and carries the
buttons on the last. With no process the answer is the same as before.

### How system messages look

The rules (titles, labels, emoji meanings, buttons, times) are in [STYLE.md](../STYLE.md); this is how the code
implements them.

Everything the system itself sends (command answers, notices, approvals, task/deploy/dev-job updates, button
results; not the agents' replies) is English and has one shape, defined in `notice_format.py` (platform-neutral:
`notice()`, `BUTTON`, `md_escape()`, `shorten()`; `telegram_format.py` "System messages and cards" draws it for
Telegram) and mirrored for the wake-bot Lambda in `terraform/modules/wake-bot/src/tgfmt.py`:

- first line `<emoji> <Short title>` (e.g. `✅ Email sent`, `⏰ Follow-up set`, `❌ Deploy failed`), sent bold
  through a `bold` message entity (plain text otherwise, so nothing needs escaping);
- then details as `Label: value` lines with the same label names everywhere (From, To, Subject, Next run,
  Agent, Conversation, Reason...), never tables;
- buttons are short Title Case words without emoji (`BUTTON`: Confirm, Cancel, Send, Discard, Share,
  Stay in Previous, New Conversation, "Deploy abc1234"); callback data never changed;
- after a tap the message gets `<emoji> <Result>` appended (`✅ Confirmed: ...`, `🗑 Cancelled`), keeping the
  title bold.

Keep the decision, target, warnings and outcome visible. A card can mark one secondary section
for an expandable blockquote. Approval taps must match the producer's exact range and preview.
The `/sendas` menu and repo creation preview stay plain. `tests/test_system_messages.py` keeps CJK text out of every
Telegram-facing module.

### Usage-limit fallback

The bridge uses [chat fallback](routing.md#resolution-and-dispatch) after every replay-safe rejection, a usage limit
included, for every profile: it switches to the next eligible profile at once, with no buttons, and runs the
owner's stalled message there. The notice is "🔀 Switched profile" with `Profile`, `Reason` (for example
`claude-alt hit its usage limit (resets 9pm)`) and the command that switches back. The new conversation gets the
same handoff pointer as Switch model ▸ ([chat-channels.md](chat-channels.md#where-host-button-taps-enter)), on the same login or
another, so its first turn quotes the earlier turns from the transcript store; a pending pointer of the old
conversation (a Switch model ▸ whose first turn hit the limit) is chained, not dropped.
A fallback that refuses safely walks on (A → B → C, C's pointer covers A and B). With the chain used up, mode
`none`, unreadable rules or profiles, or a refusal that isn't replay-safe, one notice ("⏳ Usage limit reached" or
"⚠️ Profile unavailable", with Resets), no buttons, and the message stays stalled. The previous conversation stays
reachable by reply. Old cards' Continue with / Wait taps (`chat:fallback:…`, `chat:wait`) are refused as out of date.

### Group conversation cards

The secret-verified webhook forwards `my_chat_member` and group migration service updates to the
bridge without waking the host. An owner invite or an owner interaction authorizes the group.
Before sending a card, the bridge verifies the bot's current `can_pin_messages` right with
`getChatMember`. Permission changes trigger another check. Membership dates and update IDs let
the bridge ignore redeliveries and older changes. [Telegram Bot API](https://core.telegram.org/bots/api#update)

The bridge keeps each group's setting, tracked message ID and current menu in `group-cards.json`.
It stores the ID before pinning and retries a failed pin on the same message. If a send's outcome is
unknown, it waits for the owner to reconcile it. On supergroup migration, it carries the setting
and conversations forward and obtains a message ID in the new chat. It saves the old-to-new
mapping even before a group is authorized. Delayed authorization and pin commands follow that
mapping in Telegram event order. An explicit `/overview on` re-pins the tracked message silently
even when another pin is visible.

While the host runs, one card worker coalesces edits and checks for changed conversations and quotas.
Quota snapshots share a bounded cache by provider and account. It checks the same provider adapter
as `/usage` at most once per five minutes for a healthy account and retries failures after a minute.
It labels retained data stale and drops snapshots older than a day. Reset times use the owner's
local zone with a rounded countdown.

Menu callbacks are acknowledged by the webhook and processed in place by the bridge. The bridge
checks the owner, group, card message ID and menu revision. A conversation selection also checks the
latest list and uses the existing switch route. Activity records and traces carry outcomes, fixed
reason codes and trace IDs.

### Owner to-dos on the group card

A confirmed to-do (`agent-tasks create --todo`, [Scheduled tasks](scheduled-tasks.md#to-dos-owner-action-items-no-agent-run))
fires as `{"group_card_event": "todo_fire"}` with its text and scheduled time; no agent runs. The card worker
(`lib/chat/todos.py`, state in `todos.json`, written only by the worker) keeps one occurrence per
(task, scheduled time), sends its **⏰ To-do** card with **Clear** through `chat_delivery`
(private fallbacks explain how to move the to-do), and lists the group's open ones under the pinned card's **To-dos** menu (5 per page,
**Previous** / **Next**, an item opens its detail with **Clear**, **Resend** and **Back**). A final choice that
works (**Clear**, **Resend**, or a conversation picked under **Conversations**) closes the menu: the card goes back
to its main view. A Resend whose card reached nobody keeps the to-do's detail open; navigation (**To-dos**, a page,
an item, **Back**) works as before.

- The occurrence is saved before its card goes out. A retried firing, an SQS re-delivery or a restart finds it and
  sends nothing. A confirmed refusal leaves the queue message for another try. If the send is unconfirmed,
  the item stays open and only **Resend** sends another copy. A cleared occurrence stays as a
  tombstone for 14 days, so a late retry can't bring it back. Open occurrences never expire, and the deleted
  one-time schedule doesn't matter.
- **Clear** on a card (`todo:clear:<occurrence>`) counts only for the owner, in the occurrence's own chat, on a
  card message it lists (delivery or Resend). The menu's **Clear** goes through the card's revision check like
  every menu tap. Both save the occurrence as cleared first, then mark every card it lists `✅ Cleared` without
  buttons (a gone message is skipped) and refresh the pin. A repeat or stale tap changes nothing.
- A recurring to-do's firings are separate occurrences: clearing one leaves the others and later firings.
- The Lambda queues a card's Clear even while the host is off and starts a stopped host for it; menu taps still
  need a running host. Nothing wakes the host to refresh a card.
- A group migration moves its occurrences to the new id (old message ids are dropped).
