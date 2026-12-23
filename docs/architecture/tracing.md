Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Tracing

Who asked for what, what it cost and what the agent did with the root tools, as JSON lines on the data volume.
This is the one place the schema is written down (`v: 1` on every event); `host/lib/tracing/tracing.py` writes the
agent-side events, the root tools write theirs with `ra_common.trace` (their [shared
code](#root-tools-shared-code-ra_common); they run as `python3 -I`, so they can't import `host/lib/tracing/tracing.py`).

```mermaid
flowchart LR
  req["Telegram message / scheduled task / dev job"] --> tid["trace_id t_&lt;16 hex&gt;<br/>(bridge, task runner, dev-job runner)"]
  tid -->|"RA_TRACE_ID"| pc["provider_chat → claude / codex<br/>→ their Bash / shell tools"]
  pc -->|"sudo (env_keep RA_TRACE_ID RA_CHAT_ID RA_PLATFORM RA_CONV_ID RA_ACCOUNT)"| root["ra-email · ra-mail · ra-drive · ra-calendar · ra-repo · ra-app · ra-github (root)"]
  pc --> tg["tg-send (agent)"]
  pc -->|"Claude hooks · Codex exec --json"| tools["/srv/agent/traces/tools/DATE.jsonl<br/>agent-writable"]
  tid --> turns["/srv/agent/traces/turns/DATE.jsonl<br/>agent-writable"]
  tg --> turns
  root --> actions["/srv/agent/traces/actions/DATE.jsonl<br/>root:root 0755, files 0644"]
```

**trace_id.** `t_` + 16 hex, new for each Telegram request, scheduled task run and dev job.
An immediate fallback shares the original trace and writes a second turn with `fallback: true`.
A later Continue tap starts its own trace. All dev and review turns of a job share the id in the job file. The bridge and the dev-job runner pass it to
`provider_chat` as `RA_TRACE_ID`; the CLI and its shell tools inherit it (Codex's default environment policy only
drops `*KEY*`/`*SECRET*`/`*TOKEN*` names, and its exec-policy `sudo ra-*` rule runs the command with that
environment). sudo resets the environment, so agentctl's sudoers file has
`Defaults!REMOTE_AGENT_TOOLS env_keep += "RA_TRACE_ID RA_CHAT_ID RA_PLATFORM RA_CONV_ID RA_ACCOUNT"` (`RA_CHAT_ID`: the chat
an approval goes back to, see "Email to anyone else"; `RA_PLATFORM`: that chat's platform, kept with it and
not read root-side yet; `RA_CONV_ID` / `RA_ACCOUNT`: the conversation a request
came from, see [Owner decisions reach the agent](telegram.md#owner-decisions-reach-the-agent)), scoped to the root tools (checked with
`visudo -c` before it replaces the old file, as before). The id only correlates: the agent can set any value, so
the tools accept only `t_` + 8–32 hex and record anything else, or nothing (you running `sudo ra-email` in an
SSM shell), as `null`. Nothing fails without it.

Approval activity joins on source and request ID. Proposal activity carries `details.trace_id`.
Root tools keep `origin_trace_id` in their pending requests and recover it after validating a signed tap
against the request. The Lambda records the tap and sends its trace ID to the bridge, which uses it for the
root action and the result notice. The Lambda records SQS acceptance as `dispatch`, host wake failures as
`wake`, and Telegram acknowledgment failures as `notify`. Repo creation and the later host clone have
separate traces, linked by the request ID and `decision_trace_id`. Task
proposals carry a trace in the signed request, and each schedule firing links its own trace to the stored
proposal. Move cards also carry a chat and message ID in `card_id` to distinguish proposals for the same task.
The bridge holds an early move decision until its card's proposal arrives, for up to seven days.
Decision pushes and optional decision turns keep their own trace IDs and link to the proposal when available.
Older requests and requests made without a turn still join by request ID.

The bridge's command outcomes use the trace from the Lambda's queue event. A queued `/here` records the worker's
handling outcome or the `/new` that dropped it. The provider's result is in the turn event. A task failure email inherits the
run trace. A mail archive action with a queued turn records `meta.turn_id`, which matches the mail turn's
`task_id`. These links contain IDs only.

**Files.** One file per day, named by the owner's local date. The `ts` field records local time
with its offset, to the millisecond. All of them are on the persistent EBS volume, created by `agentctl install`:

| Directory | Owner | Written by | Holds |
|---|---|---|---|
| `/srv/agent/traces/turns/` | agent, 0755 | bridge, task runner, dev-job runner, PR sync/validate, tg-send, agent-tasks, the pre-push guard (agent user) | `turn` events; the agent side's `action` events (`writer: "agent"`): tg-send, agent-tasks, the bridge's commands and housekeeping, the dev-job runner, PR sync/validate, refused pushes (list below) |
| `/srv/agent/traces/actions/` | root:root 0755, files 0644 | ra-email, ra-mail, ra-drive, ra-calendar, ra-repo, ra-app, ra-github, ra-turn, ra-homeline, ra-gpu (root) | `action` events (`writer: "root"`): the agent can read them but not forge, edit or delete them |
| `/srv/agent/traces/tools/` | agent, 0755 | Claude's tool hook, Codex's stream tracer (agent user) | `tool` events, one per tool call (denied and unfinished ones too); `.pending/` holds Claude's start markers |
| `/srv/agent/traces/models/` | root:ra-gateway 2775, files 0664 | the model gateway (LiteLLM hooks, its egress proxy) | `model_call` events, one per request (refusals too), and egress refusals; metadata only ([model-gateway.md](model-gateway.md#logging-tracing)) |
| `/srv/agent/traces/warehouse/` | agent, 0755 | `agentctl traces build` (agent user) | `warehouse.duckdb`: derived tables, rebuilt from the JSONL each run, not pruned (see "Analytics") |

Kept 90 days: `agentctl idle-check` (every 5 min) and `agentctl install` delete daily files whose date is older
(`tracing.py prune`, all four directories), and start markers in `tools/.pending/` older than a day. Before
that, the same two run `tracing.py flush-pending` as the agent: markers older than 6 h become `unfinished` tool
events, so a call is never dropped silently (root's prune only deletes, it never writes into agent dirs). Prune
runs as root on agent-owned dirs, so it opens each directory with `O_NOFOLLOW` and works only fd-relative
(regular files with the expected names): swapping a dir for a symlink can't point it anywhere else. A failed write never breaks anything: the bridge, job or tool goes on and prints one
warning to stderr (the tool's exit code is unchanged).

**Privacy rule: metadata only, never content.** No message or reply text, email bodies or subjects, file
contents, file names (from forwarded mail or anywhere else) or full addresses. Allowed: counts, sizes, file
extensions, recipient domains, external vs allowlisted counts, attachment count/bytes, body length, sendas
bot/me, draft/request ids, Gmail message ids, Drive path depth, provider/model/session ids, token counts and
cost. One exception (owner decision 2026-12-16): tool events name the shared agent-memory files a call
touched (basenames only, see `memory_files` below), so memory use can be analysed from traces. The root tools' own logs in `/srv/agent/secrets` (`email.log`, `mail.log`, `drive.log`) keep the details,
root-only, as before.

**Turn event** (`type: "turn"`), one per `provider_chat` call:

| Field | Meaning |
|---|---|
| `v`, `ts`, `trace_id`, `type` | schema version 1, local time with offset, the request's id (or null), `"turn"` |
| `entry` | `telegram` \| `scheduled` \| `mail` (owner mail and older peer turns) \| `peer_mail` (new or resumed correspondent turn) \| `jobfail` (failed dev job's investigation) \| `decision` (an owner decision or failed deploy) \| `dev_job` \| `eval` (LLM eval harness) |
| `role`, `round` | Dev jobs use `dev`, `review` or `sync` and the review round (0 = the first dev turn). Older sync turns can be `dev`. |
| `task_id`, `job_id` | task, mail batch or dev job ID, when present |
| `origin_trace_id` | optional proposal trace on a later scheduled or decision turn |
| `provider`, `account`, `model` | agent (a `host/providers/<name>/` directory), the account name (`agent_settings.accounts`), model if known (Claude: the `modelUsage` entry that cost most; Codex-based providers: a `model rerouted` notice, else the configured model, else the `turn_context` model in the session's rollout file (`providers/codex/rollout.py`); `CLI-managed` or null when none of these says) |
| `session_id`, `resumed` | CLI conversation id and whether the caller supplied an existing session. Older events lack `resumed`. |
| `duration_ms`, `num_turns` | from Claude's result JSON; null for Codex |
| `total_cost_usd`, `cost_kind`, `cost_status` | USD for the turn and how it was found ([Per-turn LLM cost](cost.md#per-turn-llm-cost), `lib/tracing/turn_cost.py`). `cost_kind`: `reported` (the CLI said it), `billed_estimate` (a metered API priced from the tokens), `subscription_equivalent` (a subscription login priced at the API list price; nobody is billed per token). `cost_status`: `reported` or `priced` when there is a cost, else why not: `unknown_model`, `unpriced_model`, `no_usage`, `price_error`. Older events have neither field. |
| `cost_usage` | optional, same keys as `usage`: the tokens the cost was priced from when the provider's `usage` is a running session total (Codex: the turn's own tokens from the rollout file; null when unknown, then `cost_status` is `no_usage`). Absent: `usage` was priced. |
| `wall_ms` | wall time of the call measured by the caller (every provider) |
| `usage.input_tokens`, `usage.output_tokens`, `usage.cache_read_input_tokens`, `usage.cache_creation_input_tokens` | CLI usage. Claude reports cache reads and writes separately from its input counter. Codex includes cache reads in input and returns thread totals in `turn.completed.usage`. The host parser leaves Codex's cache writes null. [Token sources and coverage](../setup/traces.md#token-sources-and-coverage) |
| `outcome`, `reason` | `ok` \| `error` \| `limited` \| `aborted` (/new or job cancel; reason `new`, or `stopping` when the bridge stopped mid-turn); reason e.g. `timeout`, `provider_error`, `start_failed` |
| `fallback` | true for a fallback after a usage limit or an unavailable model |
| `message_chars`, `attachments` | length of the prompt the caller sent, files attached (Telegram: 0 or 1) |
| `queue_ms`, `slot_wait_ms`, `concurrency` | chat bridge turns: ms from the message reaching the bridge to its turn starting (first call of a turn only), the part of that spent waiting for a free slot (the `MAX_TURNS` cap, the task reservation or a read-only turn) rather than for the same chat's earlier turns, and how many turns ran at its start, itself included; null for dev jobs |

The provider.sh maps its CLI's output to these keys in an optional `"metrics"` object on the `provider_chat` line
(`claude_chat_json`, `codex_parse`), so the callers stay provider-neutral. A dev-job or chat turn whose line has `"limited": true` is `limited`.

**Action event** (`type: "action"`), one per root-tool run (in `actions/`), and one per agent-side side effect or
bridge/runner step (in `turns/`: tg-send, `agent-tasks`, the bridge's commands and housekeeping, the dev-job
runner, PR sync/validate, the pre-push guard):
`{v, ts, trace_id, type, writer: root|agent, tool, action, outcome, reason, meta}`.

- `action`: `email.send`, `email.propose`, `email.discard`, `email.sendas`, `email.approval` (a refused tap),
  `email.test`, `email.<owner command>`; `mail.list`, `mail.show`, `mail.mark_read`, `mail.archive`, `mail.setup`;
  `drive.ls`, `drive.find`, `drive.info`, `drive.get`, `drive.put`, `drive.mkdir`, `drive.mv`, `drive.copy`,
  `drive.trash`, `drive.share_request`, `drive.link_request`, `drive.share` / `drive.link` (an approved request
  carried out), `drive.share_discard`, `drive.discard`, `drive.list_pending`; `tg.send_file`;
  `mcp.start`, `mcp.stop`, `mcp.registration.prune`, `mcp.registration.sync` and `mcp.skill.disable`
  record switch checks, service stops and cleanup of provider accounts and skills;
  `vault.hook.reconcile` records pre-push guard setup for the configured clone. `vault.skill.disable`
  records removal of a managed skill when the vault is off. `vault.identity.retain` records saving the
  applied vault identity. `vault.repo.refuse` records requests for Git access to a disconnected vault.
  `tasks.create`, `tasks.followup`, `tasks.list`, `tasks.cancel`, `tasks.chats`, `tasks.move` (tool `agent-tasks`,
  writer `agent`; refused before the Lambda: reason `read_only`, `followup` or `no_chat`); `chats.migrated` (tool
  `chat_titles`: the host recorded a group's supergroup migration, meta `old` and `new` chat ids, once per pair); `devchat.set`,
  `devchat.off` (tool `bridge`, its own new trace id; refused: `private_chat`), `devchat.migrated` (tool `bridge`: the
  dev chat's group became a supergroup; meta `old`, `new`: the chat ids); `overview.refresh` (tool `bridge`,
  the pinned overview: meta `mode` `create` / `edit` / `recreate` / `repin` / `unchanged` and `waiting`,
  `running`, `queued`, `due` counts. Unchanged successful refreshes are quiet, including safety edits that only
  move the Updated line. Failures keep fixed reason codes), `overview.on`, `overview.off`
  (reason `unpin_failed`), `overview.set` (refused: `bad_option`);
  `group_card.membership`, `group_card.observe`, `group_card.migration`, `group_card.command`,
  `group_card.tap`, `group_card.usage`, `group_card.refresh` (tool `bridge`, fixed outcome and reason
  codes. A queued lifecycle update or tap uses the webhook's trace ID); `group_card.todo_fire`,
  `group_card.todo_clear` (a to-do firing and a card's Clear tap: reasons `delivered`, `fell_back`, `duplicate`,
  `cleared`, `already_cleared`, `not_owner`, `unknown_todo`, `other_chat`, `stale_card`; the menu's Clear also
  writes `group_card.todo_clear` with meta `via` `pin`), `group_card.todo_card` (a to-do card sent: meta `task_id`,
  `occurrence`, `fire` (the firing's own card, counted as the task's run by the weekly report), `recurring`;
  reason `send_failed`, `fell_back`, `moved`);
  `owner_notice.named_group` records delivery to a group selected by title. It records fixed reasons
  `unknown_or_ambiguous_group`, `title_unverified`, `membership_unverified`, `lookup_failed` and
  `delivery_failed` without message text or group titles.
  It contributes to action analytics and does not count as a standalone request.
  `owner_notice.task_failure_email` records delivery of the task email quota notice with the task's trace ID.
  `owner_notice.task_report_email` records the weekly report quota notice with the timer's email attempt trace ID.
  Both record `send_failed` if delivery fails.
  `bridge.reply` (tool `bridge`, the owner chat turn's trace id, `ok`; only when the turn had earlier
  messages or a repaired final): meta `process_kept`, `process_dropped_equal`, `process_dropped_contained`,
  `process_dropped_similar`, `process_dropped_repeat`, `process_chars` (characters kept), `process_truncated`
  (the channel showed only the newest part) and `final_repaired` (1 when the result text had U+FFFD and the
  last message is used instead); counts only, never text.
  `chat.idle_notice` (tool
  `bridge`, its own new trace id: meta `mode` `edit` (appended to the last reply) or `send` (the silent
  fallback message, reason `no_message`, `too_old`, `too_long` or `edit_failed`; `error` when that send failed)); `bridge.drain` (tool `bridge`, the
  bridge stopping: meta `running`, `interrupted`, `chat`, `task` counts and `waited_ms`; reason `interrupted` when a
  turn was still running; those turns' own events say `aborted` / `stopping`); `bridge.kill_strays` (tool `bridge`,
  the turn's trace id: processes a turn left detached in the bridge's service were killed at its end, meta
  `count`); `dev_job.retry` (the owner's Retry tap, its own trace id: `ok` with meta `job_id`, `new_job`,
  `continued`, or `refused` with a reason code), `dev_job.root_check` (a queued job root wouldn't run, the job's
  trace id: `refused`/`root_refused`, `error`/`root_unavailable`; meta `job_id`); `dev_job.check` (the runner's
  repo check after a sync, dev or fix turn, the job's trace id; meta `stage` `sync` / `dev` / `fix`, `round`,
  `attempt`, `exit_code`, `duration_ms`: `ok`, `error` with reason `failed` / `timeout` /
  `start_failed` / `uncommitted` / `cancelled` / `job_timeout`, `refused`/`no_check`), `dev_job.git_merge` (the merge the
  runner starts before a sync turn: `ok` with reason `resolved` (no agent turn needed) or `conflicts`, `error`/
  `not_started`; meta `conflicts`, `rerere`, `left` counts), `dev_job.timing` (terminal status, job id and
  measured queue and execution milliseconds), `dev_job.lease` (parallel jobs' file-scope leases, reason
  `grant` / `widen` / `pause` / `resume` / `overlap` / `hold` / `release`; meta counts and job ids only, never globs or
  file names: [dev-jobs](dev-jobs.md)) and `dev_job.verdict` (`ok` or `error` with reason
  `no_verdict` or `missing_receipts`. Full reviews include `pieces_read` and `pieces_total`) (tool `dev_job`).
  More root actions (`actions/`): `calendar.calendars`, `calendar.agenda`, `calendar.show`, `calendar.find`,
  `calendar.free`, `calendar.add_request`, `calendar.move_request`, `calendar.delete_request`,
  `calendar.approval` (a refused tap), `calendar.add` / `calendar.move` / `calendar.delete` (an approved change
  carried out), `calendar.discard` (ra-calendar); `app.status`, `app.run`, `app.update_request`, `app.put_file`,
  `app.<owner option>` (ra-app); `repo.request`, `repo.list_pending`, `repo.discard`, `repo.clone`,
  `repo.history`, `repo.status` (ra-repo); `github.prs`, `github.pr`, `github.checks`, `github.logs`, `github.compare`,
  `github.issues`, `github.issue` (ra-github); `turn.begin`, `turn.sign_task`, `turn.sign_job`, `turn.continue_job`, `turn.check_job`,
  `turn.verify_job`, `turn.migrate_job`, `turn.sign_override`, `turn.verify_override` (ra-turn); `transcript.append` (meta `bytes`: the written line's size,
  `scrubbed`: secret-shape replacements; `days_removed` when it pruned) and `transcript.prune` (ra-transcript); `gateway.secret` (sealed gateway key setup, with the key name only); `homeline.on`,
  `homeline.off`, `laptop_browser.on`, `laptop_browser.off` (meta `via`: telegram / cli),
  `laptop_browser.status`, `homeline.approve`, `homeline.discard`, `homeline.spool`, `homeline.status`,
  `homeline.setup`, `homeline.install`, `homeline.spool_laptop`, and per reported laptop-browser event
  `laptop_browser.call` (meta `tool`, `domain`, `level: laptop`, `result`) and `laptop_browser.session` (meta
  `phase`, `sites`, counts; [laptop-browser](laptop-browser.md#tracing-and-the-activity-log)), and per reported
  full-browser retry `browser.full_browser` (meta `level: fullbrowser`, `domain`, `result` opened / blocked /
  failed / busy, `block_kind`, `load_ms`, `peak_mb`; [MCP.md](../MCP.md#full-browser)) (ra-homeline); `gpu.status`, `gpu.start` (meta `from_state`, `started`,
  `result` healthy / starting / timeout / stopped, `waited_s`), `gpu.stop`, `gpu.refresh` (ra-gpu; the bridge's
  own wait is the agent action `bridge.gpu_wake`). `mail.archive` (root's 2-minute timer) is written only
  for a run that did something, like its `mail.log` line.
  `power.idle_stop` records the host's idle shutdown request and whether systemd accepted it.
  `power.idle_set` / `power.idle_reset` (ra_common/awake.py change(), tool `ra-idle`: meta `setting`, `value`,
  `previous`, `source`, `via`) record an owner's /idle change; ra-idle's own run is `idle.command` (refusals:
  `approval` for a bad signature, expiry or replay) or `idle.status`. The bridge and the jobs worker write the
  agent actions `awake.hold` / `awake.release` (tool `awake`: meta `source`, `holds`; refreshes aren't traced) and
  `awake.sync` (error `write_failed`) for their keep-awake holds.
  `power.sleep` and `power.cancel` use the ra-sleep caller's trace ID.
  The wake-bot records automatic host wakes as system activity, including failures. The asynchronous wait
  and EC2 start share a trace ID. Accepted requests do not assert that the host reached its target state.
  `gpu.refresh` links to a system activity event when a tracked run is observed stopped. EC2 can identify a
  guest shutdown, but the observer uses `unknown` without that signal and does not infer idle or cap timing.
  More agent actions (`turns/`): `decision.push` (the Lambda pushed an owner decision: meta `source`, `lines`;
  refused `off` / `bad_event`), `decision.reconcile` (a delayed move proposal links to the original push trace
  through `origin_trace_id`, `request_id` and `card_id`), and `decision.catch_up` (the read of the activity log before a chat turn; `error`
  on a timeout) (tool `bridge`). Two bridge actions share the turn's `trace_id` for joins to tokens and cost.
  `elsewhere.digest` records Feed `chars`, `items` shown, `more` omitted, `subscriptions` among those shown and
  `chat_kind` (`private` or `non-private`). An empty Feed has zero counts. A disabled Feed records
  `skipped` with reason `setting_off`. `board.context` records Open loops `chars`, `shown`, `total` and counts
  by author among those shown (`system`, `agent`, `owner`). Neither includes item text. Errors carry the
  exception class. The command records `loops.list`, `loops.add`, `loops.update`,
  `loops.close` (tool `loops`, one per run of the `loops` command: meta `turn_kind`, `author`, `chars`, `total`,
  `owner` counts; refused `bad_args`, `read_only`, `not_owner_turn`, `turn_kind`, `sandboxed`, `not_found`, `text_too_long`,
  `board_full` ...; never the item's text, id or space; [Open loops](open-loops.md)); `chat.reaction` (tool `bridge`, its own new trace id: one per owner reaction, private
  or group; meta `group`, `emoji` and `emoji_before` (how many emoji now and before), `kept`, `removed`; reason
  `not_kept` (not an indexed message, or it cancelled a pending one) or `unknown_chat`; refused `not_owner`;
  never the emoji or the message's text); `pr_sync.scan`, `pr_sync.rescan`, `pr_sync.sync`, `pr_sync.ignore`,
  `pr_sync.review` (tool `pr_sync`: the conflict scan, the Sync / Ignore taps and each submitted PR review: meta `pr`,
  and for one that counts `review`, `verdict`, `findings`, [dev-jobs](dev-jobs.md#outside-reviews)); `pr_validate.run`,
  `pr_validate.wait`, `pr_validate.status`, `pr_validate.notify` (tool `pr_validate`); `ci.run` and
  `ci.collect` (tool `ci_results`) correlate GitHub and host validate attempts with their source trace.
  GitHub attempts come from filtered pushes to `main` and manual runs. Host attempts come from pre-merge checks.
  `ci.replay` records inbox work and failures, and `ci.week` traces the weekly warehouse build and query.
  Root's `github.validate-result` records the artifact read and fixed outcome codes. See
  [CI results](../setup/ci-results.md) for fields and analytics. `git.push_refused` (tool
  `git`: the pre-push guard refused a push to main/master; reason `protected_branch`, the caller's
  `RA_TRACE_ID`, no ref or branch names; written with `tracing.py action`, best effort).
  `recall.search` (tool `recall`: a search of the protected transcripts; meta `hits`, `shown`,
  `oldest_hit_days`, age buckets over all hits `d0_7`, `d8_30`, `d31_60`, `d61_90` (older records not yet pruned
  count as `d61_90`), `result_chars`, `filters` (the names of `since` / `until` / `chat` / `kind` used), `skipped`
  (malformed lines)), `recall.day` (one local day: meta `records`, `shown`, `capped`, `filters` (`chat` / `kind` /
  `from` / `until`), `skipped`, `result_chars`) and `recall.show` (one conversation: meta `records`, `result_chars`, `age_days` of its
  oldest record, `skipped`); refused `bad_args`, error `store_missing` / `store_unreadable` (`recall.command`
  when no subcommand was given). Never the terms, conversation ids or any text
  ([chat-channels](chat-channels.md#searching-transcripts-recall)).
  The separate `bridge.recall_shadow` action uses the chat turn trace ID and stays out of
  `mart_recall_daily`. Its metadata includes the exclusive cutoff `before` (epoch seconds),
  `elapsed_ms`, `documents` sampled on success, candidate `count`, `estimated_chars` (full
  candidate text without formatting), and per-candidate `source` (`recent` or `bm25`),
  `age_hours` and weighted `score`. No query, terms, excerpts or source IDs.
  Success reasons are `empty`, `no_match` (zero scores), `recent_only` (only the newest turn
  scored) and `matched` (additional matches). Blank or oversized input
  gives `refused/invalid_query`. Errors use `budget` (scan or time limit), `store_unreadable`
  or `failed`. Trace append warnings include only the event category and exception type.
  See [first-week inspection and replay](../setup/recall-shadow.md).
  `pr_sub.subscribe`, `pr_sub.list`, `pr_sub.cancel` (tool `pr-sub` / `agent-dev`: meta `sub`, `bound`, `grant`;
  list `count`, `live`; refused with a fixed reason such as `not_owner_turn`), then one trace id per PR Subscription Feed
  event: `pr_sub.received` (meta `trigger`: `rescan` / `job_end`, `origin_trace_id`), `pr_sub.matched` (`sub`,
  `event`, `pr`; refused `pin_refused` when root won't pin the PR found), `pr_sub.turn` (ok `started` / `delivered`
  / `no_update`, skipped `job_running` / `not_resumable` / `unverified` / `chat_unavailable` / `chat_mismatch`
  / `github_error`, or error `usage_limit` / `provider_error` / `session_gone` / `delivery_failed`),
  `pr_sub.action` (from the bridge or its separate `agent-dev` command,
  under the event's trace id: `job_id`, `grant`, `pr`, with refusal codes such as `not_eligible` and `root_refused`); also `pr_sub.card` and
  `pr_sub.end` (`sub` and a fixed reason). Never the note, PR text or branch names
  ([PR Subscription Feed](pr-subscriptions.md)). On job events, `pr_sub.turn` records `findings` and
  `finding_chars` at start, the count and total length of the supplied finding texts.
  Owner overrides: `dev_job.override` (the command) and `pr_override.record` / `pr_override.comment` /
  `pr_override.fact` / `pr_override.read` (failures only) (meta `pr`, `override`, `decisions`; never a finding or the note).
  `elsewhere.add` (tool `bridge`) tracks each Feed entry the bridge notes from the activity log, including dev
  jobs and Subscriptions (`sub` for a Subscription's); `elsewhere.drop` each queued job entry taken out when the
  job starts or the owner stops it (meta `items`, on the line's trace id). `dev_job.activity` (on the job trace, meta `event`:
  queued / done / failed) and `pr_sub.note` (refused or error only: `sub`, `event` (a Subscription event code, else `other`), `stage`) record whether root
  wrote a job's or a Subscription event's activity line; `dev_job.content` (outcome `error`, reason `no_job` /
  `no_round` or the exception's class, meta `job_id`) a review report the event turn couldn't read.
  Root's own `turn.note_job` event carries `job` and `event`. `board.add`, `board.update` and `board.close`
  track the system item's lifecycle. These actions record the `item` ID, `sub` ID when applicable,
  outcome and any failure reason. A full board records `refused` with reason `board_full` and no item ID.
  `site_ladder.get`, `site_ladder.record`, `site_ladder.list`, `site_ladder.forget`, `site_ladder.usage` (tool
  `site-ladder`: the web ladder's per-site memory; meta `domain`, `level`, `result`, `start`; refused
  `bad_argument` / `usage`; never URLs).
  `capabilities.read` (tool `agent-capabilities`) and `bridge.capabilities` record only built-in IDs
  and fixed outcome codes. Telegram links the read to the button tap with the same trace ID.
  `sandbox.fetch`, `sandbox.review`, `sandbox.run` carry the caller's trace ID and fixed outcome codes.
  `memory_backup.readme`, `memory_backup.prepare` (refusals and errors), `memory_backup.commit` and
  `memory_backup.push` share a trace ID within each backup run.
  `raw-log-retention` `prune` / `dry_run` (one per nightly or manual run of lib/raw_log_retention.py: meta `days`,
  `source` setting / override, `homes_failed`, and per kind `claude_*` / `codex_*` `homes`, `files`, `bytes`,
  `errors`; error `setting_unavailable` or `home_failed`) and `cli_settings` (agentctl install: `homes`,
  `homes_failed`). Never paths or session ids ([chat-channels](chat-channels.md#raw-cli-log-retention)).
  Job routing ([routing](routing.md)): `route.resolve` (tool `bridge` for chats, fresh email turns, tasks,
  follow-ups and failed-job investigations, `dev_job` for a dev job's first turn, `agent-dev` for new dev jobs:
  meta `kind`, `agent`, `account`, `agent_source` / `account_source` explicit / route / default, `strict`,
  `candidate`, `mode`, `position`, `task_id` or `job_id`; outcomes skipped, started, retry and the final one;
  error `rules_unreadable`), `route.exhausted` (refused `no_eligible_candidate`: meta `kind`, `candidates`),
  both written by lib/route_dispatch.py for every entry,
  `route.fallback` (refused `strict_route`: a routed run hit a usage limit or an unavailable model, no fallback),
  `route.status` (tool `bridge`: /routes). Root's `routes.list`, `routes.propose`, `routes.command`, `routes.approve`,
  `routes.set`, `routes.reset`, `routes.discard` (ra-routes: meta `kind`, `agent`, `account`, `op`, `via`, `request_id`;
  refused `untrusted_turn` for a proposal from an email, scheduled, follow-up or jobfail turn).
- `outcome`: `ok`, `pending_approval` (waits for a tap), `refused` (exit 3), `error` or `failed`
  (exit 1), `noop` (no change) or `skipped` (an inapplicable step). `reason` holds a coarse code
  (`recipient`, `rate_limit`, `blocked_file`, `approval`, `not_setup`,
  `too_large`, `network`, `api`, …) matched on the error with paths, quoted values and addresses blanked
  first (so a file name or address can't pick the code); the text itself is never stored. Recipient domains are
  kept only when they look like hostnames, `--export` only when it looks like a format. The writer sets 0644 on the
  day's file whatever the caller's umask.
- `meta` examples: email: `recipients`, `recipient_domains`, `external`, `temp_allowlisted`, `body_bytes`,
  `html`, `attachments`, `attachment_bytes`, `attachment_exts`, `sendas` (bot \| me), `sendas_choice` (agent:
  `--from`, \| default: `/sendas`), `draft_id`, `via`
  (`cli` \| `telegram_approval`); mail: `shown`, `ignored`, `id`, `attachments`, `saved`, `saved_bytes`;
  drive: `size`, `ext`, `ref_depth`/`to_depth`/`dest_depth`, `role`, `recipient_domains`, `request_id`;
  tg-send: `ext`, `bytes`, `kind`, `caption_chars`; agent-tasks: `task` (id), `tasks`, `chats` (counts);
  devchat: `replaced`, `old`/`new` (migrated); chat.reaction: `group`, `emoji`, `emoji_before`, `kept`,
  `removed` (counts and flags); dev_job: `job_id`, `round`, `attempt`, `exit_code`, `duration_ms` (check), `source`,
  `verdict` (verdict).

**Tool event** (`type: "tool"`), one per tool call, in `tools/`: finished, denied, or given up on:

| Field | Meaning |
|---|---|
| `v`, `ts`, `trace_id`, `type` | 1, when the call finished (or was found denied / unfinished), the request's id (null in Remote Control sessions and SSM shells), `"tool"` |
| `provider`, `session_id` | `claude` \| `codex`; the CLI's conversation id, the same as the turn event's `session_id` |
| `tool_use_id` | Claude's `toolu_…` id; Codex's item id (`item_3`, unique within a session only) |
| `tool_name`, `kind` | the CLI's tool name (`Bash`, `Edit`, `mcp__nitan__discourse_search`; Codex: `command_execution`, `file_change`, `web_search`, `mcp__<server>__<tool>`); `shell` \| `file` \| `mcp` \| `web` \| `agent` \| `other`, so both CLIs can be counted together |
| `duration_ms` | Claude: its own `duration_ms` if the hook input has one, else PostToolUse minus PreToolUse; Codex: `item.started` to `item.completed` (null if there was no start item); null for `denied` and `unfinished` |
| `outcome`, `reason` | `ok` \| `error` (Claude: PostToolUseFailure or an interrupted Bash; Codex: failed status, non-zero exit code or an MCP error; reason `interrupted` or null) \| `denied` (never ran; reason `classifier`: auto mode's classifier (Claude's PermissionDenied hook), `permission`: a permission prompt nobody approved (Claude) or Codex's approval policy declined it, `blocked`: no result and no prompt, so a deny rule or another hook stopped it (Claude, decided at Stop)) \| `unfinished` (reason `unfinished`: started, no result ever came: session ended or killed mid-call, Codex stream ended before `item.completed`). Reasons are fixed codes; the classifier's or user's text is never stored. Events before this change may have Codex's old reason `declined` with `error` |
| `input_chars`, `response_chars` | size of the tool input (JSON) and of the response / error / command output in characters; never the text |
| `meta` | shell: `program` (first program that isn't `cd`/`export`/…), `programs` (each simple command's program, up to 10), `command_chars`, `background` (Claude), `exit_code` (Codex); file: `ext`, `depth` (Claude) or `files`, `exts`, `changes` (`{add, update, delete}` counts, Codex); mcp: `mcp_server`, `mcp_tool`; agent: `subagent_type`; `in_subagent` when a Claude subagent made the call; `memory_files`, `memory_op` when the call touched the shared agent memory (below) |

Program names, never arguments: `sudo ra-email --to …` is `ra-email`, `X=1 timeout 5 git push` is `git`,
Codex's `bash -lc '…'` wrapper is unwrapped. `tracing.shell_programs` is a small quote-aware scanner, not a
shell: operators, `#` comments and heredoc markers count only outside quotes, heredoc bodies are dropped (any
delimiter form: `<<EOF`, `<<\EOF`, `<<'END-OF-FILE'`, `<<-`), redirection targets and array assignments are
skipped, and wrapper options (`sudo -u x`, `xargs -a f`) are matched against a known list. It fails closed,
and the name check below backs that up:
- text it can't parse (an unbalanced quote, a `<<` without a delimiter) is `["(other)"]`;
- an unknown wrapper option makes that command `(other)`;
- a name is written down only if it is a shell builtin, one of this repo's tools or on `PATH`, else `(other)`;
- a path outside the system bin dirs (`/usr/bin`, `~/.local/bin`, `.venv/bin`, …) is `(path)`, because a
  script's name can be a file name.

Known limits: commands inside `$(…)`/backticks aren't listed; a real program name used where the scanner
expects a command (e.g. a `case` pattern that happens to be `ls`) would be recorded as that program, never as
any other word. Grep/Glob patterns, WebFetch URLs and search queries are content and are not stored.

**Memory files** (`lib/tracing/memory_files.py`): a call that names a file directly in the shared agent-memory
folder (`agent_memory.memory_dir()`, `~/agent-memory`, and the folder behind it if that is a symlink) adds
`memory_files` (sorted unique basenames, at most 20) and `memory_op` (`read` \| `write`) to `meta`; other
calls get neither key. Only names matching `[A-Za-z0-9._-]+\.md` are kept: the folder itself, a glob in it or
Grep/Glob/LS over it is `"*"`, a subfolder or any other name is `"other"`; never other paths, content or
command text. Covered: Claude's Read, NotebookRead, Grep, Glob, LS (read) and Write, Edit, MultiEdit,
NotebookEdit (write); shell calls of both providers (Claude Bash, Codex `command_execution`) whose arguments
or redirection targets resolve into the folder as an absolute path, `~/…`, `$HOME/…` or `${HOME}/…` (also
after `--opt=`), and Codex `file_change` paths (write). A shell call is `write` if a known writer touches the
file (a redirection into the folder, `sed -i`, `perl -i`, `tee`, `mv`, `rm`, `touch`, `truncate`, the last
argument of `cp`/`install`/`rsync`/`ln`), else `read`; `cd`, `echo` and `printf` arguments don't count.
Missed (accepted, followup): relative paths after `cd`, variables other than `HOME`, scripts that open the files
themselves, text the scanner can't parse. The warehouse has them as `stg_tool_calls.memory_files` /
`memory_op` (per-day counts: `unnest(memory_files)` by `event_date`) and `marts.mart_memory_files` (per file:
reads, writes, sessions, first and last day).

- **Claude:** `providers/claude/tool_hook.py` (markers: `lib/tracing/tool_markers.py`), a hook on PreToolUse, PostToolUse, PostToolUseFailure,
  PermissionRequest, PermissionDenied, Stop, SubagentStop and SessionEnd (matcher `*`, 10 s timeout) that `provider_install` adds to the default account's `settings.json` (idempotent: only its
  own handler is added or updated, everything else stays; `agent_settings.tool_trace = "off"` takes it out). Another
  account's `settings.json` is a symlink to it, so every account and Remote Control session gets it. Pre
  writes a start marker to `tools/.pending/<tool_use_id>` (start time plus the event's metadata: session,
  subagent id, tool name, kind, meta; never input), Post takes it and writes the event. Calls without a result
  are written down from their marker: PermissionDenied writes `denied`/`classifier` at once (and leaves a `done`
  stub so a later PostToolUseFailure isn't counted twice); PermissionRequest notes "asked" on the marker; Stop
  (and SubagentStop for a subagent's calls) turns the agent's leftover markers into `denied` (`permission` if a
  prompt came up, else `blocked`); SessionEnd turns the session's rest into `unfinished`, and `flush-pending`
  catches sessions that died without one. A Post that never fired because the hook itself failed would read
  as `blocked`: a known limit. It prints nothing, exits 0 on any
  error and the settings command ends in `|| true`, so a trace can never block or fail a tool call (Python's
  exit 2 would block one, e.g. while a deploy swaps `/opt/remote-agent`). About 55 ms per hook run, mostly Python
  startup.
- **Codex** has no hooks: `provider_chat` pipes `codex exec --json` through `providers/codex/tool_trace.py`, which
  copies every line out first and then records `command_execution`, `file_change`, `mcp_tool_call` and
  `web_search` items (codex's exit code is kept; plain `cat` if the tracer is off or can't start). Interactive
  `codex` in tmux (`make attach`) isn't traced.

**Joining.** A tool event belongs to the turn event with the same `trace_id` and `session_id` (a dev job's
turns share one trace id, and `session_id` tells its dev and review sessions apart). Remote Control sessions
have no trace id or turn event: group their tool events by `session_id`.

#### Browser MCP correlation

The host browser and laptop-browser services use Streamable HTTP on loopback. Their managed entries
send `x-ra-trace-id` with requests from a chat CLI process. Each headless chat or task runs a fresh CLI
process, including when it resumes a conversation. Dev job calls inherit the job's trace ID.

- **Claude Code** expands `${RA_TRACE_ID:-untracked}` in the managed user config.
  [Claude Code MCP header expansion](https://code.claude.com/docs/en/mcp#environment-variable-expansion-in-mcpjson)
- **Codex** uses `mcp_servers.<name>.env_http_headers`. The MCP client resolves `RA_TRACE_ID` when
  building the HTTP transport and skips an unset or empty value.
  [Pinned Codex MCP client](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/rmcp-client/src/utils.rs)
- **Local** uses the Codex MCP client and config. The lean profile registers only the host browser by
  default. The model gateway has its own header configuration.

The ID is read from each tool request, checked again by the root outbox reader and used only for
correlation. Missing or malformed values become null. Remote Control and shell sessions launched
without a turn ID stay unlinked. Privileges, tab identity and approval checks use their existing inputs.

- The browser reports `browser.full_browser` and `browser.call`. A policy refusal during a host browser
  call has outcome `refused`, the tool name, and a fixed reason code. Chromium sandbox refusals use
  `sandbox_policy` at both browser levels. Route and proxy policy decisions
  are attributed to the active call on that tab at the time of the decision, at most once per reason.
  Ordinary DNS and connection errors, routine audio/video filtering, and requests between tool calls
  produce no refusal trace. A separate timer drains up to 50 refusal records once a minute. Excess
  records from that batch are dropped. The drain runs only while the active bundle includes its service
  definition. The home-line approval watcher has its own outbox and
  activation limit. Producers stage completed records outside the watched directories before
  moving them into place.
- `homeline.request` uses the proposing turn's ID. A signed owner decision links back through
  `meta.origin_trace_id` and `meta.request_id`. `homeline.use` uses the turn that opens the page and
  includes the request ID when using a grant. Browser-reported approval continues to be checked against
  the root record.
- `laptop_browser.call` uses the ID on that call. Each logical laptop-browser session inside an MCP
  session emits one start, attributed to the call that first connects to the Mac. Reconnects keep
  that session ID and cumulative counts. The end event has a null trace ID and still records totals
  if the Mac connection dropped before close. Join the start, call and end events on `meta.session_id`
  where present. Loopback auth refusals are unlinked.

For a post-deploy smoke test, start a fresh chat on each enabled provider and use `browser_open` with
a harmless non-web address such as `about:blank`. Confirm that the refusal event's `trace_id` matches
the turn in `/srv/agent/traces/turns/` after the timer drains the refusal outbox. Check the full-browser
retry on a normal browsing turn that naturally reaches that level. Smoke-test home-line request,
decision and use, and laptop open, read
and close only with the corresponding owner switch and authorization. Compare the browser actions in
`/srv/agent/traces/actions/` with the originating turns, request IDs and laptop session ID.

#### Analytics (DuckDB)

`marts.mart_turn_start_context` includes `feed_chars_per_turn` and `open_loops_chars_per_turn`.
Each is the daily mean by entry, role, provider and model. Only the original chat attempt gets these
blocks. Automatic fallbacks carry the owner's message and conversation history, so both sizes count
as zero for them. Missing sizes also count as zero, including turns before size tracking began.

A small warehouse over the JSONL, rebuilt from the files on every run: `agentctl traces build|report|sql`
(as the agent user, `host/lib/tracing/trace_analytics.py`) runs the SQL in `host/analytics/`: each
`models/NN_<name>.sql` in file name order (one `create or replace table` each), then its
`checks/NN_<name>.sql`, in one child process on the venv's python.

```mermaid
flowchart LR
  turns["turns/*.jsonl"] --> st["stg_turns"]
  turns --> sa["stg_actions<br/>(the agent's own families, writer agent)"]
  actions["actions/*.jsonl"] --> sa
  tools["tools/*.jsonl"] --> sc["stg_tool_calls"]
  models["models/*.jsonl"] --> sm["stg_model_calls"]
  st --> u["fct_usage"]
  sm --> u
  sm --> f
  u --> f
  st --> f["fct_traces<br/>one row per trace_id"]
  sa --> f
  sc --> f
  st --> m["mart_daily_agent_metrics<br/>one row per local day"]
  sa --> m
  sc --> m
  u --> m
  u --> j["mart_dev_job_usage"]
  sa --> rc["mart_recall_daily"]
  sc --> mf["mart_memory_files"]
  f --> m
  m --> r["agentctl traces report<br/>(Telegram text)"]
```

- **Staging** (`staging.*`): `read_json(…, union_by_name = true)` with an explicit column list per directory
  (written out in each staging model), so a key no event has yet is NULL and a new one is ignored; malformed
  lines are skipped; a directory without any `*.jsonl` (no `tools/` yet) is an empty table of the same shape.
  `event_date` is the date from `ts` in the configured owner time zone (the `owner_timezone` variable the
  build sets). `stg_turns`
  keeps the reported input
  alongside the CLI's input after removing known cache reads. `stg_model_calls` keeps one row per
  gateway call from `models/`, including refusals and calls whose trace ID is missing or unmatched.
  Gateway egress actions remain in the raw files. `stg_actions` is `actions/` plus the
  agent's action events in `turns/`. Its `writer` comes from the directory, never from the event, and `turns/`
  contributes only actions whose family is on an explicit list of agent families (the list marked
  `agent action families` in `models/02_stg_actions.sql`), which includes `group_card`. A test checks the
  list against the code's `write_action` calls. Root action counts come only from the root-owned `actions/` directory.
  `counts_as_request` is true for root actions, the agent's own side effects (`tg`, `tasks`) and
  terminal job timing events and `bridge.scheduled` refusals. Staging drops rows without a parsable `ts`
  or their key fields (provider/outcome, action/outcome). `stg_actions.meta` is NULL when the JSON is over
  64 KiB (a `ci.run` with its test lists, ~0.5 MB): any JSON function on such a column parses a whole
  2048-row vector of those documents at once.
- **CI marts** (`mart_ci_runs`, `fct_ci_tests`, `mart_ci_tests`): read `ci.run` straight from `turns/`
  with its meta typed in the JSON reader, which parses a bounded buffer at a time.
  `mart_ci_runs` keeps one row per run without the per-test lists. `fct_ci_tests` unnests those lists from
  the files, one row per run and case. See the [CI results guide](../setup/ci-results.md#query-results).
- **`marts.fct_traces`** has one row per trace ID with a turn, a tool call or a `counts_as_request` action.
  It joins per-trace aggregates for usage, model calls, actions and tools. Housekeeping actions and
  model calls can enrich a trace. A model call alone creates no run. `outcome` is the last turn's
  outcome, `refused` for a schedule blocked before its first turn, or `no_turn` for other requests
  without a turn. Terminal dev job status, if observed, has its own field.
- **`marts.fct_usage`** stores one record per non-local CLI invocation or model call matched to a local
  turn's trace. Local CLI counters are excluded. Fresh Codex and Claude usage can contribute tokens.
  Each trace reports coverage separately for input, output and cache. See the
  [usage guide](../setup/traces.md#token-sources-and-coverage).
- **`marts.mart_dev_job_usage`** totals usage and coverage by job ID and phase.
  **`marts.fct_trace_stages`** exposes individual turn, queue, runner, tool and gateway timing events.
- **`marts.mart_recall_daily`** has one row per local day with `recall` use: searches, day listings, shows, zero-hit
  searches, the four age buckets summed over successful searches, the largest `oldest_hit_days`, summed
  `result_chars` and failed runs. It is for judging later whether 90 days of transcripts is enough.
- **`marts.mart_memory_files`** has one row per shared agent-memory file name in tool events (`*` the whole
  folder, `other` a subfolder or odd name): reads, writes, distinct CLI sessions, first and last local day.
- **`marts.mart_daily_agent_metrics`** groups requests, turns, CLI cost, observed token sums, p50/p95
  turn latency (all and Telegram), error, usage-limit and fallback rates (per turn), tool calls and
  failure rate (Remote Control's included), action counts by type (map), refused/failed actions, and the share
  of emails needing approval (drafts proposed for a tap / those + direct sends; an approved draft's own
  `email.send` isn't counted twice). Rates are NULL on a day with nothing to divide by; the report re-divides
  the sums for its window and takes percentiles from the underlying turns and runs.
- **Checks** (`checks/NN_<name>.sql`, run after their model; one row per check with its failure count):
  not_null/unique on `fct_traces.trace_id` and each daily mart's `metric_date`, not_null on the keys and
  outcomes, accepted_values on every outcome/entry/kind. Accepted_values only *warn* (the report shows
  "Data checks: N warnings"): a newer event schema must not stop the marts from building. Any other failing
  check, or a model that fails, fails the build.
- **Install**: `agentctl install` (every deploy) runs `trace_analytics.py install` as the agent: a venv at
  `~/.local/share/remote-agent/analytics/venv` built with `pip --require-hashes --no-deps --only-binary=:all:`
  from `host/analytics/requirements.txt` (duckdb 2.0.1, nothing else). The file's sha256 is stamped in the venv,
  so it is only rebuilt when the lock changes (~20 s) or when `venv/bin/python` now runs another Python minor version
  than it was built for (the venv is on the data volume, the system python on the rebuilt root volume; the
  stamp records both); a failure is a warning, never a failed deploy. Re-lock with
  `.venv/bin/pip-compile --generate-hashes --strip-extras --no-header --allow-unsafe --output-file
  host/analytics/requirements.txt host/analytics/requirements.in`.
- **Small box**: DuckDB `memory_limit` 256 MB (`RA_DUCKDB_MEMORY`), 1 thread, spill to
  `warehouse.duckdb.tmp`, `nice 10`; no extension downloads (json/icu/parquet are built in). The build opens
  one connection and sets the spill directory when the database opens: DuckDB refuses to change
  `temp_directory` once a query has spilled.
- **Measured** (2026-12-12, every model and check): 15 days of real traces (36 MB of JSONL, 37 `ci.run`): ~8-9 s,
  ~250 MB peak RSS. With 20 times as many `ci.run` events (740, about 80 days at
  the current rate): ~23 s, ~530 MB peak RSS. Most of that comes from `fct_ci_tests` (1.26M rows), which
  spills to disk.
- **Disk**: the venv ~80 MB in the agent's home; `/srv/agent/traces/warehouse/` (agent 0755, made by
  `agentctl install`, not pruned) holds `warehouse.duckdb` (a few MB for 90 days). The SQL in
  `/opt/remote-agent/analytics` is never written to.
- **Concurrency**: builds take an exclusive `flock` on `warehouse/.lock`, `report`/`sql` a shared one; `sql`
  opens the database read-only.
- **History**: until 2026-12-18 a dbt-duckdb project (dbt-core 1.11) built these tables; 1.11's support ended
  then and 1.12 needs a parser published only as source, which the hash-locked install can't take, so the models
  became plain SQL with the same tables and columns. The "Measured" timings are from that build, and
  `tests/fixtures/trace_analytics` holds rows captured from it (on main at 33b1bdd) that the new build must match.
- **Sandboxes**: everything `agentctl traces` writes is under `warehouse/` (lock, database, spill; nothing
  in `$HOME`). Codex's workspace-write sandbox gets it with `--add-dir`
  (`lib/common.sh warehouse_dir`), so a Codex chat or scheduled task can run the report.

Nothing is scheduled by default; README, "Reading traces", shows how to have a weekly report sent.


`mail.inbound` records the Gmail ID, rule, verification and match results, final action and
applicable budget or loop state. `mail.card_process`, `mail.card_hold`, `mail.card_ignore`,
and `mail.peer_off`, `mail.peer_on`, `mail.peer_resume` record signed taps and commands on
the host. `peer.tap` records the Lambda’s result, including refusals before signing, from the
activity event: the bridge takes the Lambda's push (no wake) or, if that push is lost, reads it
from the activity log, and traces each tap once. `mailchat.set`, `mailchat.off` and `mailchat.status` record bridge commands
(`superseded`: a newer `/mailchat` change came first).
Reply mappings: ra-email's send trace adds `delegation` (`recorded`, `no_origin`, `several_peers`,
`record_failed`); `mail.delegation_confirm` records the Message-ID read-back (`rewritten`, or a
refused `no_message_id`); `mail.peer_match` records each card's match result (`matched`,
`no_in_reply_to`, `no_match`, `ambiguous`, `expired`, `closed`, `duplicate`, `store_unavailable`);
`mail.card_resume` the signed Resume tap on the host. In the bridge, `peer.resume` records a resumed
turn and `peer.fallback` (refused, with a fixed reason and `at`: `card` or `dispatch`) a destination
that couldn't take it.
Email send traces include the peer count and round-trip count when applicable. These events
carry no email subject, body or address.

#### Scheduled execution attempts

The scheduled bridge resolves task preferences after destination selection. It uses destination defaults,
task overrides, and the provider controls and host bounds from the shared capability report. Each fallback
resolves from the original overrides. A candidate that lacks a required control records
`bridge.task_settings` before any provider starts. Ordered dispatch also records each candidate's skip
or retry. If the chain runs out of candidates, one `bridge.scheduled` refusal records the logical task
outcome whether or not an earlier provider ran.

The trace retains the logical task ID and trace ID across attempts. Each invocation has its own `attempt_id`.
The turn event carries a metadata-only snapshot of the selected destination, requested settings, sources
and reasons, and effective launch settings. Local CLI tools carry the attempt ID. Claude's persisted tool
start markers also carry it so that deferred verdicts keep their association.

The version 1 configuration ID is `v1_` followed by SHA-256 over the domain `execution-config/v1`, a newline,
and compact, ASCII JSON with sorted keys. The input is the stable destination ID, provider, optional login
label, exact model alias where available, and allowlisted effective values. These include host and provider
deadlines, gateway context and compaction values, and the CLI reasoning override. The applied model-side
reasoning remains null when the provider does not confirm it. Accountless gateways use null for the login.
Display names, requested values, setting sources, attempt IDs, prompts, and credentials do not affect the hash.
An unavailable stable ID leaves the configuration ID null. Ordered dispatch uses the selected registry ID
and exact alias. Legacy dispatch resolves the same built-in identity using the shared routing registry.

`marts.dim_execution_configs` has one snapshot per configuration ID. `marts.fct_execution_attempts` aggregates
tools and gateway model calls before joining to the turn. Gateway Codex sends an attempt header for the
invocation. The gateway records it alongside the existing trace header. Only model events that match both IDs
and the alias contribute gateway usage, cost or model latency to an attempt. Gateway CLI usage is excluded
from those totals. Historical model calls and clients without the attempt header remain at trace grain.
