Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## 4. Scheduled tasks

Tasks are EventBridge Scheduler schedules in the `remote-agent-wake-tasks` group. The schedule's target is
the Lambda, and its input carries the task (chat, optional profile ID, prompt, summary). Terraform owns the group, role
and permissions; the schedules themselves are runtime data created by the bot.

- **Rules and storage are separate:** `tasks.py` holds the rules and `task_settings.py` the approved settings. Both
  reach schedules only through the port `schedule_store.py`: a neutral record (id, expression, time zone, enabled,
  end, created, modified, task), list / get / create / update / delete, and the errors `NotFound` and `Rejected`.
  `eventbridge_schedules.py` is the only adapter. It owns the Scheduler client, the group, role, target and retry
  policy, and `ActionAfterCompletion`.
- **Destination:** a task delivers to a platform plus an opaque chat id, and chat lookups go through the port
  `chats.py`. [Task destinations](chat-channels.md#task-destinations)
- **Schedule format:** `at(…)`, `cron(…)` and `rate(…)` are the project's own format, so another scheduler's adapter
  would have to accept them.
- **Profile:** `--profile NAME_OR_ID` pins a task or follow-up. With no pin, the bridge follows the
  kind default or the global chain. [Routing design](routing.md#design)
- **Times are local.** Each new task saves the [current time zone](user-settings.md) in its
  `ScheduleExpressionTimezone`. The agent
  passes `--at "YYYY-MM-DD HH:MM"` for one-time tasks (or `--schedule` with `cron(…)`/`rate(…)`; raw
  `at(…)` still works). Values with a trailing `Z` or a UTC offset are rejected with "Times are local
  <zone>, not UTC". This exists because on 2026-11-24 a reminder for "8:30pm PT" was created as
  `at(2026-11-26T04:30:00)`: Codex converted to UTC first, and on a resumed conversation it saw a stale
  "now" (see the `[Now: …]` line in section 3).
- **Next run:** the create reply (`next_run`) and the Confirm message show the next run in plain local
  time plus how far away it is, e.g. `Next run: Tue Nov 24 20:30 PST (in 1h 2m)`, worked out from
  `at(…)` and `cron(…)` (a `rate(…)` counts from when it's switched on). A one-time task whose summary
  says today/tonight/tomorrow but runs on another day gets a ⚠️ line saying the summary and the time
  don't match (also `warning` in the reply, so the agent can fix it before the owner confirms).

### Creating a task in plain words (agent + Confirm button)

```mermaid
sequenceDiagram
  autonumber
  participant U as You (Telegram)
  participant B as Bridge + agent (host)
  participant L as Lambda
  participant S as EventBridge Scheduler

  U->>B: "every weekday at 9 summarize new commits, until Christmas" (via Lambda and SQS)
  Note over B: agent has lib/prompts/agent-tasks.md (time zone, now, rules), reads host-tools/tasks.md
  B->>L: agent-tasks create --schedule cron(0 9 ? * MON-FRI *) --until 2026-12-25 ...
  L->>S: CreateSchedule, State DISABLED, no profile pin
  L->>U: "⏰ New task: confirm?", "Next run: Wed Nov 25 09:00 PST (in 14h 32m)", Confirm / Cancel
  L-->>B: {"ok", "id", "next_run", "warning"?}
  Note over B: agent checks next_run against what the owner meant
  B-->>U: "Created, tap Confirm to activate"
  U->>L: taps Confirm (callback_query, the owner only)
  Note over L: label is Confirm, text equals the confirmation re-rendered from the schedule at the message's date
  L->>S: UpdateSchedule, State ENABLED
  L-->>U: message edited: "Active"
```

### Follow-ups (agent-set check-backs, no Confirm)

`agent-tasks followup --in 2d|36h|90m | --at 'YYYY-MM-DD HH:MM' --reason TEXT --prompt TEXT` is the agent's
one-time "check back on this later" (the follow-up timer of an always-on agent). A Confirm tap would kill
it, so it's bounded instead, all in `tasks.py` (`create_followup`):

- **One time, 15 min to 7 days ahead** (`--in` is counted in real hours, so 36h across DST stays 36h; one
  landing in the repeated fall-back hour moves to its end, since an `at()` wall time means the first pass).
- **At most 5 waiting, 10 created per local day;** reason ≤ 200 and prompt ≤ 2,000 characters (UTF-16, as
  Telegram counts). Over a limit it's refused with an error pointing at `agent-tasks create` (Confirm).
  Follow-ups don't take any of the 20 task slots, so they never block your `/at`, `/every` or a confirmed task.
- **Owner chats.** The user must be allowlisted and the owner must be in the delivery chat. The FYI, Cancel
  button and reply go to the asking chat by default. Use `--chat` to choose another chat, with the same names
  and IDs as `agent-tasks create --chat`.
- **ENABLED at once**, named `f<hex>` with `"kind": "followup"` in the target input; the owner gets
  "⏰ Follow-up set" (Task, Next run, Profile, Reason) plus the **whole** prompt, with a Cancel button
  (`task:del:f…`; `task:on:f…` is refused). If that message fails (Telegram error, timeout, `ok: false`),
  the schedule is deleted again and the agent gets an error: a follow-up never runs unannounced.
  `agent-tasks list` shows `kind: followup`.
- **Read/check and report only** (policy): the stored prompt starts with `FOLLOWUP_PREAMBLE` (no email,
  Drive shares, dev jobs or new tasks; suggest them instead; `NO_UPDATE` if nothing changed). ra-email and
  ra-drive approvals still gate the risky actions whatever a run does.
- **No chains:** the Lambda passes `kind` with the queued task, the bridge sets `RA_TASK_KIND=followup`
  for that run (`task` for other task runs, unset in chat) and has root record it
  ([Read-only turns](dev-jobs.md#read-only-turns)). Root signs no followup (or move) request for that run, and the Lambda
  acts only on root-signed requests and refuses a signed `origin_kind: followup`, so invoking the Lambda directly
  doesn't get around it. Plain `create` still works (it needs Confirm).
- **Daily count without extra storage:** follow-ups use `ActionAfterCompletion: NONE` and cancel
  disables them instead of deleting, so the day's ones stay in the group (by `CreationDate`). Finished ones
  are hidden from `/tasks` and `list`, and deleted (`prune`) once created before today and either cancelled
  or over an hour past their time (Scheduler retries delivery for up to an hour, so not sooner).
  No new IAM permissions.

**NO_UPDATE:** any scheduled run (task or follow-up) whose whole reply is `NO_UPDATE` (spaces, backticks or
a trailing period allowed) sends nothing to Telegram; the bridge logs it (`host/lib/chat/chat_reply.py`).
Error and limit messages are always sent.

### To-dos (owner action items, no agent run)

`agent-tasks create --todo` (with `--at` or a `cron()` schedule; not `rate()`) makes a task with `"kind": "todo"` in
its target input; `--prompt` is the to-do's text (max 1,000 characters). The kind is set only by that request
(root signs it with the rest) and never inferred later; anything without it stays an ordinary task. The Confirm card
says **⏰ New to-do: confirm?** and shows the text; `agent-tasks list` shows `kind: todo` and `/tasks` "to-do".
Confirm, `--chat`, move and cancel work as for any task.

When it fires, `handle_scheduled` queues `{"group_card_event": "todo_fire", "todo": {id, text, summary, due,
recurring}}` instead of a prompt (`tasks.todo_body`), records `task fire started` with `kind: todo`, deletes a
one-time schedule as usual and starts the host. `due` is the occurrence's scheduled time in UTC. A one-time
to-do uses its `at()` time, and a new recurring to-do uses the timestamp sent by Scheduler. The host's bridge
delivers the card and keeps the occurrence until the owner clears it
([Owner to-dos on the group card](telegram.md#owner-to-dos-on-the-group-card)). The delivered card is the run for
the weekly report (`group_card.todo_card` with `fire`).

### Task grants (what a task's own runs may do)

A task may carry grants: dotted action names its own runs may use beyond an ordinary scheduled run. v1 knows one,
`checkin.create` (the run may set check-ins, `agent-tasks checkin`, with every check-in limit unchanged). The rules
live in `host/rootlib/ra_common/grants.py` (zipped into the wake bot as `grants.py`) (`grants_of(task)`, `may(run, action)`, `child_grants(parent)`); callers ask it
and never read a task's grant list themselves.

- **Set once, by the owner.** `agent-tasks create --grant NAME` from the owner's own chat turn (root's signed
  `origin_kind` is null); any other origin asks for none (`child_grants`). Unknown names, to-dos and one-time
  tasks are refused. The Confirm card shows a `Grants:` line in its summary, and the task is off until the owner
  taps Confirm under that exact text. Nothing changes a task's grants afterwards (edit, move and migration keep
  them).
- **One enforcement point.** For a scheduled run the bridge passes the firing task's id (`RA_TASK_ID`) to
  `sudo ra-turn begin`, root keeps it in the turn's record, and `ra-turn sign task` signs it as `origin_task` next
  to `origin_kind`. The Lambda (`tasks.create_checkin`) loads that task as stored now (it must still exist and be
  enabled) and asks `grants.may`. The agent's environment (`RA_TASK_KIND`, `RA_TASK_ID`) never counts. A one-time
  task's schedule is deleted once it fires, so grants are for recurring tasks.
- **Children get nothing.** Whatever a task, follow-up or check-in run creates records `created_by: {kind, id}`
  and gets no grants. Follow-up and check-in runs still can't set check-ins.
- **Shown and logged.** `agent-tasks list` shows `grants` and `created_by`. A check-in decided by a grant records
  `grant` and `grant_outcome` (`used` / `refused`) in its activity event and in agent-tasks' trace action event;
  a task created with grants records their names. Names only, no prompt text.

### Strict commands (no agent, works while the host is broken)

`/at in 2h: …`, `/at tomorrow 18:00: …`, `/every weekday 09:00 until 2026-12-31: …`, `/tasks`,
`/cancel ID`. The Lambda parses these itself and creates the schedule already enabled, since you typed it,
with agent `auto`. The reply shows the next run.

### When a task fires

```mermaid
sequenceDiagram
  autonumber
  participant S as EventBridge Scheduler
  participant L as Lambda
  participant Q as SQS
  participant E as EC2
  participant B as Bridge (host)
  participant A as Task's agent
  participant U as You (Telegram)

  S->>L: invoke {"scheduled_task": ...} (retries 2x within 1 h)
  L->>L: read the stored schedule by id (in the task group, ENABLED, due now), else refuse
  L->>Q: queue the stored prompt with task id and agent
  L->>E: start if stopped (waits out a shutdown in progress)
  B->>Q: long poll
  Q-->>B: task message
  Note over B: agent "auto" → default agent now
  B->>A: provider_chat with a fresh conversation
  A-->>B: result
  opt agent hit its usage limit
    B->>A: same prompt on the chat_fallback agent (no buttons)
  end
  B->>U: "⏰ t1a2b · Weekdays 09:00" + result (nothing if the reply is NO_UPDATE)
  opt run failed (❌ Not run, start_failed, timeout, provider error)
    B--)U: email via sudo ra-email, after the Telegram message (lib/task_alerts.py, own thread, rate-limited)
  end
  Note over B: last-turn marker: task t1a2b finished at T
  Note over E: host stops at T + task_idle_stop_minutes if nothing else happened (else idle_stop_minutes)
```

The host's instance role may invoke the Lambda (`agent-tasks`). `handle_scheduled` uses the event's id to
load the task stored in that schedule's target input (`tasks.fired`), including the prompt, destination,
user, agent, account and kind.
It refuses (no message queued; a `task`/`followup` `fire` activity event with the id and a fixed reason code,
never the prompt) when the id isn't `t<hex>`/`f<hex>`, the schedule isn't in the task group, isn't ENABLED
(not confirmed or cancelled), or isn't due: an `at()` must be between 5 min before and 1 h 10 min after its
time (Scheduler's retries), a `cron()` must have a firing time in that window (`rate()` isn't checked), and an
`--until` must not be over. Only the Lambda writes schedules: the host role has no scheduler permissions,
and wake-bot `chat.tf` explicitly denies it reads of schedule inputs and writes to schedules in the group.

New recurring to-dos include a private key in their Scheduler target input. The Lambda requires that key
before accepting Scheduler's occurrence timestamp within the allowed firing window. Retries carry the same
timestamp, so the bridge can distinguish closely spaced occurrences and still send each card once.
Recurring to-dos created before this change keep their existing time-based fallback.

So the schedule must still exist when the Lambda runs: one-time tasks use `ActionAfterCompletion: NONE`
(not DELETE, which may remove the schedule before the async invoke is handled), and the Lambda deletes a
one-time task itself right after queuing it (`after_fire`; `prune` and `live` drop any left over an hour
past its time). One-time tasks created before this used DELETE; `eventbridge_schedules.migrate_one_time` switches them to NONE
once per Lambda execution environment, on the first firing or webhook check (any Telegram message) after a
deploy.

### Shorter idle stop after a task

This is the full rule for what counts as **owner activity** (README and `host/lib/idle_stop.py` link here). The bridge keeps a small "last turn" marker
(`~/.local/state/remote-agent/last-turn.json`, `host/lib/idle_stop.py`), written under its queue lock so the
main thread and the worker can't overwrite each other out of order:

| Event (bridge) | Marker |
|---|---|
| a task is queued (also a forwarded-email turn from `ra-mail archive`, id `mail-…`, or a failed job's investigation, id `jobfail-…`) | `busy` (keeps the owner's last activity: last chat, or the agent's transcript time just before) |
| a message from the owner reaches the bridge (chat text, any command the Lambda routes to the bridge: `BRIDGE`/`BRIDGE_IF_UP` in `COMMANDS` of `terraform/modules/wake-bot/src/handler.py`, today `/new`, `/agent`, `/host`, `/usage`, `/jobs`, `/job`, `/stopjob`; a reply-button tap) or a chat turn ends | `chat`; while `busy`, stays `busy` and records the time |
| a task turn ends with nothing else waiting | `task` with `finished_at` and the owner's last activity |
| the bridge (re)starts with a `busy` marker (restart or power-off mid-task) | `chat` at that time, so a stale `human_at` isn't reused |

Commands the Lambda handles alone (`LAMBDA` in `COMMANDS`: `/wake`, `/status`, `/at`, `/every`, `/tasks`,
`/cancel`, `/deploy`, `/bill`, ...; task and deploy buttons) never reach the bridge and don't touch the
marker, so `/wake` right after a task doesn't keep the host on. Owner activity from before a task still gets the
full `idle_stop_minutes`; anything after it puts the normal clock back. Transcripts
written while a task is queued or running count as the task's, so Remote Control use only during the task
doesn't keep the normal clock.

`agentctl idle-check` (root, every 5 min) first applies the normal rule: idle since the newest of boot,
`provider_last_activity` of the main provider **and** every `chat_fallback` provider (so a Telegram chat that
continued on codex after a usage limit counts), the marker's owner activity (`at` of `chat`, `human_at` of
`busy`/`task`; `idle_stop.py owner-at`), plus SSM session, an active keep-awake hold (a running dev job, turns
queued or running in the bridge: [Keep-awake holds](power.md#keep-awake-holds-and-idle-settings)), active
`ra-app-*` unit, `ra-sandbox run` or load meaning "now". If that doesn't stop
the host, it asks `idle_stop.py check`: power off when the marker is `task`, the task finished after this boot, no
transcript (main or fallback agent) was written after it (60 s grace), there's no SSM session, hold or load, at
least `task_idle_stop_minutes` passed since the task **and** `idle_stop_minutes` since the owner's last
activity. So a chat right after the task, a second task close behind (`busy` until both ran), Remote
Control use or a dev job all keep the normal clock. `task_idle_stop_minutes = 0` (or `idle_stop_minutes = 0`)
turns it off; the owner can change both with `/idle` ([idle settings](power.md#keep-awake-holds-and-idle-settings)). Same small race as the normal rule: a message the Lambda queues in the second before the
poweroff waits in SQS for the next wake.

### When the task's chat is gone

A task delivers to the chat it was created in; `/tasks` shows it on each card (`Chat: private`, the group's
title in quotes, kept from `getChat` when the task was created, else the id; `agent-tasks list`: `chat`). When
Telegram refuses a send because that chat is gone or unusable (chat not found, bot kicked, not a member or
blocked, no right to post, a group migrated to a supergroup: `telegram_api.chat_gone`), `host/lib/chat/chat_delivery.py`
delivers it anyway. Task and follow-up results and failure notices, to-do cards, job investigations,
decision wake replies, dev status and PR checks, and mail all use the same fallback line.

```mermaid
flowchart LR
  send["bridge: result to the stored chat"] -->|"Telegram refuses: chat gone"| kind{"migrate_to_chat_id?"}
  kind -->|yes| new["same message to the new supergroup"]
  kind -->|"no (or that fails too)"| owner["owner's private chat,<br/>'↪️ Sent here: task t1a2b chat is not usable (…)'"]
  owner --> mail["task_alerts: email (⚠️ Task t1a2b: chat not reachable)"]
  new --> rep["Lambda: task_request chat_gone"]
  owner --> rep
  rep -->|"getChat says migrated"| move["EVERY live task on the old id: new chat_id<br/>activity: move_chat done, one each"]
  rep -->|"getChat refuses too"| gone["activity: deliver failed (system)"]
  rep -->|"getChat still works"| claim["activity: deliver failed (agent)"]
```

- **Owner's chat.** The message goes to the private chat of the run's user (`user_id`, an allowlisted user) with
  one line with the destination, a plain reason and a repair hint. For example, `↪️ Sent here: task t1a2b chat
  "Trips" is not usable (bot removed); Ask the agent to move the task to the group.` Buttons stay.
  Scheduled turns and to-do cards carry the title from Scheduler when it has one. A known migration points
  the hint to the new group.
  The reply's conversation is parked there, so replying to it goes on as usual. When the stored chat is the
  owner's own, there's nowhere else to go: logged only.
- **Failure email** (tasks and follow-ups): `⚠️ Task t1a2b: chat not reachable: <summary>` (❌ when the owner's
  chat failed too), with `Chat`, `Delivered to` and `What to do` (`/cancel t1a2b`, then create it again from
  another chat) lines, same rate limits as other failure emails. Nothing changes the task by itself: it keeps
  running, and its results keep coming to the private chat, until the owner cancels or moves it.
- **Migrated group.** Telegram's answer names the new supergroup id: the same message goes there at once (no
  note, no email; the owner's chat only if that send fails too), so the result isn't lost. The Lambda then
  rewrites the target `chat_id` (and title) of **every** live task and follow-up on the old id, not only the one
  that reported it (`tasks.move_chat_tasks`, one `move_chat done` event each; the others carry `reported_by`), so
  later runs of all of them go straight there. This works too when the reporter is a one-time task the Scheduler
  already deleted after it fired, a failed-job turn or a dev-chat message (the reporter itself then gets a
  `deliver failed` event with `to`, the new id).
- **Migrated group, before any run.** When a group becomes a supergroup Telegram posts a service message
  (`migrate_to_chat_id` in the old group, `migrate_from_chat_id` in the new one; whether a bot's webhook gets
  both is unverified). The Lambda (`inbound_rules.handle_moved` -> `tasks.chat_migrated`) checks it with Telegram
  (`telegram_chats.migrated_to`, below), which must name the same new id for the old one, then moves every live task of the
  old id there (`move_chat_tasks`), one `move_chat done` activity event each (actor `system`). Not confirmed: one
  `move_chat refused` event per task on the old id (reason `not confirmed`), nothing moves. No Confirm: Telegram itself says it's the same group, as
  on delivery. If that service message never reached this code (the 2026-12-03/04 migrations happened before
  `chat_migrated` was deployed on 2026-12-04), the first refused delivery to the old id moves all of that group's
  tasks at once (above); until 2026-12-05 it moved only the reporting task.
- **How a migration is detected.** `telegram_chats.migrated_to`: `migrate_to_chat_id` on a `getChat` refusal, or, when
  `getChat` still answers for a basic group (type `group`), on a `getChatMember` refusal for the owner. The only
  shape seen live (2026-12-04, the dev chat, #131) is the `getChatMember` one; whether `getChat` refuses an old
  group is unverified. `chats`, `chat_migrated` and `chat_gone_request` all use it.
- **The host's record.** Whenever the host learns a migration (a send refused with `migrate_to_chat_id`, a
  `getChat` in `chat_titles.title_of`, the dev chat's `getChatMember` refusal in `dev_chat.follow`, or the Lambda's
  `chats` answer), `chat_titles.record_migration` keeps
  `migrated_to` on the old entry of `chat-titles.json` (the new entry gets its title) and writes one
  `chats.migrated` trace action. `known()` then sends the new id only.
- **The Lambda's part.** The bridge sends at most one ordinary fallback report per stored chat per UTC day.
  A send refusal that identifies a migration can still reach the existing migration check after that report.
  A cached migration only affects the wording of the fallback line. Reports go through the agent-tasks path
  (`{"task_request": {"action": "chat_gone", "kind", "id", "chat_id",
  "reason", "sent_to"}}`, `tasks.chat_gone_request`; `sent_to`: where the message went instead, only recorded).
  The host's word is only a claim: a task must deliver to that chat, and Telegram's `getChat` on it decides. Only
  a `migrate_to_chat_id` from Telegram moves tasks (all of the old id's); a refusal is
  recorded as `deliver failed` by `system`, a chat Telegram still knows (e.g. no right to post) as the agent's
  report. Fallbacks selected before a send report the routing outcome without asking the Lambda to move tasks.
  Each delivery attempt still gets a reason-code trace action. Failed-job and decision cases are recorded
  under source `chat`.

### Topic groups: which chat a turn is in, moving a task

The owner may use several groups (each only the owner and the bot) besides the private chat, one per topic.

- **Which chat.** Every agent turn the bridge runs (chat, task, follow-up, mail, failed-job check, decision) gets a
  `[Chat: private]` or `[Chat: group (untrusted title) "<title>"]` line under its `[Now: …]` line (`host/lib/chat/chat_titles.py`:
  `getChat` once per group per 6 h, cached in `~/.local/state/remote-agent/chat-titles.json`; no title: the id).
  `lib/prompts/host-tools/tasks.md` tells the agent to check it before `agent-tasks create` and, when another group fits
  better, to create the task there with `--chat` (below) instead of asking the owner to repeat the request; never
  refusing.
- **Which chats exist.** `agent-tasks chats` (read-only, also in read-only turns) asks the Lambda
  (`tasks.chats_request`): the owner's private chat, every chat a task delivers to, and the groups the host has seen
  (the bridge's state and the title cache, sent as `known`; listed only when `getChat` still answers), each with its
  title and task count. Every group gets one `getChat` per call (`chats.state`): `reachable` is true only when
  Telegram answers with the chat (false on a refusal, null when Telegram couldn't be reached); the title comes from
  that answer, else from the tasks' kept title. A group that became a supergroup (`migrated_to` above; its old id is
  never `reachable`) is one entry under the new id: the old id under `was`, the old id's tasks counted and
  listed there (they still deliver to the old id until their next run or Telegram's service message moves them).
  Still read-only: nothing is written. The host folds the same way for a pair only it knows (an older Lambda, or
  a pair learned from a send): the old entry's tasks go onto the new one, its id under `was`; an old id whose new
  id isn't listed gets `reachable: false` and `migrated_to`.
- **Moving a task.** `agent-tasks move ID` sends `{"action": "move", "id", "chat_id": RA_CHAT_ID}`: the chat the
  turn is in, set by the bridge, as for `create`; there is no argument for another chat and no fallback chat
  (refused without `RA_CHAT_ID`, in a follow-up's run and in read-only turns). The Lambda (`tasks.move_request`)
  refuses a task that already delivers there, a finished follow-up and a chat no allowlisted user is in
  (`getChatMember`), then posts **⏰ Move task here?** (Task, Summary, Now delivers to) with Confirm / Cancel in
  that chat. Nothing changes until the owner's Confirm: the Lambda checks the tap like a task Confirm (owner only,
  the card's text re-rendered and compared, only the Confirm label, at most a day old) and moves the schedule's
  target to the chat the tapped card is in (`retarget`, the same rewrite as a migrated group's, with the new
  title). The agent holds the bot token, so it could copy the card into another chat the bot is in; the owner
  would then see it there and decide there. Cancel changes nothing. Request and tap are activity events (above),
  the request also an `agent-tasks` trace action. No new AWS permissions.

- **Creating a task for another chat.** `agent-tasks create ... --chat CHAT` resolves CHAT on the host against the
  Lambda's `chats` list (the same one `agent-tasks chats` prints): a group title (exact, case-insensitive, spaces
  collapsed), `private` (the owner's private chat), or a chat id from that list (a migrated group's old id means
its new one). A title that only an old/new migration pair shares (folded by the Lambda, or both listed and the host
has the pair in `chat_titles.migrations()`) means the new id; two different groups with the same title stay
ambiguous. Unknown or ambiguous: an error
  listing the known chats, nothing sent to the Lambda but the read-only `chats` call. Otherwise the request carries
  `chat_id` = the target and `from_chat_id` = `RA_CHAT_ID` (left out when the target is this chat), and root signs
  all of it (`sudo ra-turn sign task`), so neither can be changed afterwards; read-only turns get no signature, as
  for every create. The Lambda (`tasks.create_request`) treats the target like any create's chat: an allowlisted
  user must be in it (`getChatMember`, which also fails when the bot isn't), the task is created `DISABLED` with
  the target as its delivery chat (and title), and the **⏰ New task: confirm?** card goes to the target chat only.
  If Telegram doesn't take the card (any create, not just `--chat`), the schedule is deleted again and the reply
  says why, so no task waits for a Confirm nobody can tap. Confirm / Cancel are the usual task callbacks (owner
  only, the card re-rendered and compared), tapped in the target chat. `from_chat_id` only routes: the activity
  event's `chat` is the asking chat (so that conversation gets the owner's decision line,
  `host/lib/chat/chat_decisions.py`), plus `to` (the target's id) and `to_title`; the CLI's trace action adds
  `to_chat` (the id), and its reply a `note` ("Confirm card sent to "Reminders"") for the asking chat. No prompt
  text in either. `agent-tasks followup --chat` uses the same destination resolution, membership check and signed
  chat fields. The follow-up posts its FYI with Cancel in the delivery chat.

If the agent hits its usage limit, the run retries on the first logged-in `chat_fallback` agent and the
reply says so: `⏰ t1a2b · Weekdays 09:00 (claude hit its limit, ran on codex)` then `[codex] …`. If there's
no fallback (or it's limited too), the message says the task didn't run and why. A pinned agent falls
back the same way. `/new` never stops a task run.

Guardrails: at most 20 tasks (`max_tasks`), at least 15 minutes between runs, prompts up to 4,000
characters, one-time tasks delete themselves after running, and messages wait in the queue for up to a day.

### Failure emails and the weekly report

Both are plain Python on the host (no agent turn), send with one `sudo -n ra-email --subject S --body-file F`
(to the owner, the first allowlisted address) and carry metadata only, like the traces: never a prompt or
reply (Reason holds at most the first line of an error message, 160 characters).

```mermaid
flowchart LR
  rt["bridge run_task"] -->|"❌ Not run / trace outcome error"| run["lib/task_alerts.py Run<br/>(thread, after the Telegram message)"]
  run -->|"schedule, next run"| list["agent-tasks list<br/>(Lambda; else tasks-seen.json)"]
  run -->|"≤1/task/h, ≤5/24 h"| mail["sudo ra-email → owner"]
  run --> st["task-alerts.json<br/>failures (emailed / suppressed)"]
  timer["remote-agent-task-report.timer<br/>Mon 08:00 local, Persistent"] --> rep["lib/tracing/task_report.py"]
  list --> rep
  tr["traces/turns/*.jsonl<br/>entry scheduled"] --> rep
  st --> rep
  rep --> mail
```

- **Failure email** (`lib/task_alerts.py`): `run_task` makes a `Run` per task/follow-up run. Every "❌ Not run"
  path sends its Telegram notice, then calls `Run.failed()`; a turn whose trace outcome is `error`
  (`start_failed`, `timeout`, `provider_error`, e.g. a logged-out account; `run_agent` copies the outcome into
  the caller's trace dict) calls it after the error reply went to Telegram; a run whose chat is gone calls it
  too (`Run.chat_gone`, see "When the task's chat is gone"). The email goes out on a daemon
  thread, so it never delays or breaks the notice; every exception is caught and logged. Body: Task, Summary,
  Kind (task / followup), Schedule (raw expression, plain words, time zone), Scheduled for (the last firing at
  or before the SQS send time; for unlisted one-time tasks the queue time), Started, Agent, Account, Fallback
  (tried? which, result), Reason, Next run, Trace ID, Host. The schedule comes from `agent-tasks list`, which also
  refreshes the registry; when that fails, from the registry.
- **Rate limits** (`~/.local/state/remote-agent/task-alerts.json`): one email per task per rolling hour and five
  failure emails per rolling 24 h (ra-email's own cap is 20/day for all mail). A suppressed email is recorded
  (`"emailed": "suppressed"`) and shown in the weekly report. The send time is recorded before ra-email runs,
  so a hanging send can't turn into a burst.
- **Registry** (`tasks-seen.json`): id, kind, summary, schedule, time zone, until, agent, account, `active_since`,
  first/last seen, for every task seen in a run or a list (no prompts; dropped after 60 days unseen). One-time
  tasks are deleted by the Scheduler after they fire and finished follow-ups are hidden from the list, so this
  is how the report still knows them.
- **Schedules** (`lib/task_schedule.py`): the host's only expander for `at()`, `rate()` and AWS `cron()`. The
  Lambda's `tasks.py` lives in a different zip (the host bundle is `host/` only), so the host can't import it;
  `tests/test_task_report.py` checks both give the same next run.
- **Weekly report** (`lib/tracing/task_report.py`, `systemd/remote-agent-task-report.{service,timer}`, agent user):
  Mondays at 08:00 in the owner's time zone, `Persistent=true`. Host install renders the zone into the timer.
  Right after a boot the report waits until 10 minutes of
  uptime so tasks queued while the host was off run before it counts. Week = last Monday 00:00 to Sunday 24:00
  in the owner's time zone. Expected runs per task: firings between `active_since` (the Lambda's
  `LastModificationDate` of an enabled schedule, i.e. the Confirm tap, else creation; without it, the first
  time the host saw the task) and the end of its `--until` day; a recurring task no longer listed only up to
  when the host last saw it (cancelled); pending tasks none; `rate()` = whole intervals (shown as ≈). Runs: one
  per trace id of `entry: scheduled` turn events (a fallback turn shares it; the last turn's outcome counts),
  plus failure records without a trace (the agent never started). Each expected time takes the first run from
  10 minutes before it until the next expected time (at most 24 h, the queue's retention), so a late run still
  counts; unmatched expected times are missing. Subject `Scheduled tasks weekly: all OK` or `⚠️ N issue(s)`
  (failed + missing); tasks with issues first. Gaps: a one-time task created and cancelled (or deleted after
  firing without reaching the host) before the host ever listed it is invisible; a missing one-time task that
  is no longer listed says "cancelled?" because the host can't tell.
- Installed by `agentctl install` (`install_report_timer`, after the other units). The timer's few seconds of work
  write no agent transcripts, so they never count as activity for idle stop.
