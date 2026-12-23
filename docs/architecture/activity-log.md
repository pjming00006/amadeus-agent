Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Activity log

One read-only record of everything the owner approves, taps or triggers, and what became of it, so the agent can
check before it tells the owner whether something happened. The agent reads it with `activity` (no sudo); nothing
the agent runs can add, change or delete a line.

```mermaid
flowchart LR
  tools["root tools: ra-email, ra-drive, ra-app,<br/>ra-calendar, ra-repo, ra-mail, ra-homeline, ra-sleep;<br/>agentctl update / rollback"] -->|"log_event → from_audit()<br/>activity_record (shell)"| host["/srv/agent/activity/YYYY-MM-DD.jsonl<br/>(root 0644, dir root:agent 0750)"]
  tg["Telegram taps + commands<br/>(also the bridge's /new, /stopjob, ...)"] --> lam["wake-bot Lambda<br/>(src/activity.py)"]
  lam -->|"s3:PutObject events/*"| s3["S3 remote-agent-wake-activity-&lt;account&gt;<br/>(400-day lifecycle)"]
  cb["deployer build (deploy.sh)"] -->|"deploy result"| s3
  host --> reader["activity (agent, no sudo)<br/>ra-repo --history (root)"]
  s3 -->|"host role: List/Get only"| reader
```

- **Schema** (`activity_event.py`, the same file in `host/rootlib/ra_common/` and the Lambda's `src/`; a test keeps
  them identical): `ts` (UTC, `Z`), `source` (email, drive, app, calendar, repo, task, followup, deploy, power,
  sendas, chat, job, homeline, mail, github, gateway, gpu, peer, routes), `action`, `request_id` (or null), `outcome` (proposed, approved, confirmed, discarded, cancelled,
  expired, started, sent, done, failed, refused, noop), `actor` (owner, agent, system), `subject` (one clean line,
  at most 160 characters) and a few small `details`. Never tokens, keys, signatures, hashes, bodies or file
  contents: detail keys that sound like one are dropped, and writers pass only names, ids and counts.
- **Writers.** Every event is built by `activity_event.make()`, through one helper per kind of writer:
  - root Python tools: the tool's `log_event()` writes its audit line, then `ra_common.activity.from_audit()`
    maps it (`AUDIT_EVENTS`, or the tool's own table: ra-mail's `MAIL_EVENTS`, ra-repo's `REPO_EVENTS`,
    ra-homeline's `HOMELINE_EVENTS`; `actor` / `outcome` only when the line decides them);
  - root shell scripts: `activity_record [--request-id ID] SOURCE ACTION OUTCOME ...`, the CLI form of the same
    module (`agentctl update`); ra-sleep's `power_event` and agentctl's idle stop (`idle_stop_event`) call
    `ra_common.activity.record` and `trace.trace_write` in one embedded Python step, so each power outcome has its
    activity line and its action event (`power.sleep` / `power.cancel` / `power.idle_stop`) under one trace id;
  - `ra-gpu` (root): `ra_common.activity.record("gpu", start | stop, started | done | refused, ...)`: a start
    that changed something, a refused start, a stop asked (`started`), the stop it later observed (`done`,
    actor `system`, once per run) and the stop asked at the host's power-off;
  - `ra-turn` (root) for [Subscriptions](pr-subscriptions.md): `github subscribe` (started) and `unsubscribe`
    (cancelled or done, with the reason), `github pr_review` (started, request id the review job's id) when it signs
    a review under the `pr.review` grant, `github loop_extend` (started, request id the new job's id; details
    `sub`, `pr`, `grant`, `job` (the job it continues), `rounds`, `trace_id`) when it signs a continuation under
    the `loop.extend` grant, and `github pr_event` lines the chat bridge asks for (`sudo ra-turn note
    sub`, the bridge's main process only): `started` when an event matches, `noop` for a push kept while a job runs,
    a silent `NO_UPDATE` or a skipped turn, `sent`, `failed`, `done` for a notice (event `subscribed`: the card went
    out); request id the Subscription's id, details fixed codes, ids and counts only (`event`, `step`, `reason`,
    `job`, `pr`, `trace_id`, `round`, `verdict`, `findings`, and `chat`, `conv`, `repo` from root's copy; see
    [Loop events](#loop-events));
  - `ra-turn` (root) for dev jobs: `job queue` (started), `job start` (started, from `check job`) and
    `job finish` (done or failed), see
    [Loop events](#loop-events);
  - `ra-turn note fact` (root) for the loop's facts: `github pr_push|pr_ready|pr_merged|pr_closed` from the chat
    bridge, `job dev_completed|review_completed|job_pr` from the dev-job worker (outcome done, actor system; an outside
    review's `review_completed` from the bridge),
    `github override_recorded` from the owner's chat turn and `github override_applied` from the worker or the bridge,
    each fact once (see [Loop events](#loop-events));
  - `agentctl gateway secret` (`host/lib/gateway/model_gateway.py`, root, from `make gateway-secret`):
    `ra_common.activity.record("gateway", "secret", done | refused, actor="owner")`, the key's name only;
  - the wake-bot Lambda: `activity.record(source, action, outcome, request_id, who(user_id), ...)` (no other
    wrapper); automatic wakes (a queued message or a fired task found the host off) record system `power wake`
    / `wake_wait` events under the wake's own trace id, with `via` (`queue` / `schedule`), a fixed `reason` on
    failure or refusal, and `origin_trace_id`: the trace id of the message or task that caused the wake;
  - the deployer's build: `deploy.sh`'s `record()` imports the embedded copy of `activity_event.py` (the
    buildspec writes it to `/tmp/activity/`).

  A commit's request id is always its full 40-hex SHA: the Lambda resolves `/deploy <short>` on GitHub before it
  starts the build (only when GitHub can't be asked, the short SHA goes through, marked `resolved: false`), the
  build records its result with the full SHA, and passes it to the host as `RA_DEPLOY_SHA`, which `agentctl
  update` uses for its update / rollback events. So `merge()` and the bridge's decision lines
  (`host/lib/chat/chat_decisions.py`) fold the owner's `/deploy`, the result and a rollback into one request.
- **In owner chats with the Feed on.** The same reads supply the "[Feed since …]" line with IDs, outcomes and
  chat labels (`host/lib/chat/chat_elsewhere.py`, [telegram.md](telegram.md#feed)). The agent's own request events
  carry their origin (`conv`, `chat`), and so do job and Subscription events (root takes it from its signed copy).
  An owner's tap carries just the request id, so it's matched to its request, and owner commands and deploy results
  have no origin.
- **Host half.** The root tools record through `ra_common.activity`: `from_audit()` maps `proposed`, `approved`,
  `discarded`, `expired`, `sent`/`shared`/`changed`/`pinned`/`applied`, failures and refused taps (lines about a
  whole command are left out). ra-repo records its request, discard, expiry and clone; ra-mail every mark-read,
  each refused message (Gmail id + a fixed reason code), the Gmail labels of an archive run, an archive run that
  did something (counts), and each mail turn it queues (request id `mail-<id>`, the bridge's turn id), never a
  subject, address or text; ra-homeline the switches (`/homeline`, `--off`; `/laptop`, `--laptop-off`: actions
  `laptop-on` / `laptop-off`), its approval requests and the browser's
  uses. A use comes from the browser's outbox, so it's logged as `reported_by: browser`, and its "approved" only
  stands when root's used-request record shows the owner's Approve for that request and site (else
  `approved-unverified`). ra-sleep records its power-off / cancel / refusal / failure; agentctl's idle stop its
  request, acceptance or failure; ra-idle the owner's idle setting changes (`power` `idle-set` / `idle-reset`,
  outcome done; the wake bot records the signed `/idle` as approved, or refused / failed); `agentctl update` the host update
  and any automatic rollback. One file per UTC day under `/srv/agent/activity` (root-owned, 0644, append-only;
  the directory is `root:agent 0750`), pruned after 400 days. The per-tool audit logs stay the source of each
  tool's `--history` (they hold more, e.g. hashes, and older requests); the activity log is the cross-tool index.
- **Lambda half.** Every button tap goes through `CALLBACKS` in `handler.py` (`handle_tap`, on the neutral
  `cards.Tap` that the Telegram adapter `telegram_bot.py` hands it), and each handler records what it
  did (approved / discarded / confirmed / cancelled / started, or refused with why); a tap whose handler recorded
  nothing still gets a plain `tap` event, and a test taps every prefix. Commands that change something record too:
  `/wake`, `/sleep` (and the Shortcut's), `/deploy` (full SHA, `now`, whether it rolls back), `/sendas`, `/cancel`,
  `/at`, `/every`, and the agent's `agent-tasks` create / followup / cancel / move (actor `agent`; a move is
  `proposed`, then the owner's tap on its card `confirmed` or `discarded`, subject `Move here: <summary>`). The chat bridge runs
  as the agent's user, which may never write the log, so the Lambda records the bridge's commands that change
  something when it queues them (`inbound_rules.forward_command`, source `chat`, outcome `started`: the bridge may still
  refuse): `/new` (an account word, whether a message or a quote came along), `/stopjob <id>`, `/here`,
  `/chats <n>` (action `go`, like the list's buttons), `/devchat here|off` (with the chat's id), `/overview on|off`
  (action `overview`, `set`) and `/agent`
  (`noop`: a report). Chat buttons (Continue
  with, Wait, Stay, New conversation, a `/chats` button, Retry) are recorded only once the queue has them
  (`failed` with the error if not; the buttons then stay). The host's `repo_discard` (ra-repo dropping its own
  request) is recorded as the agent's discard. Every request to the GitHub webhook (`POST /github`) is one
  `github webhook` event, actor `system`: `started` (a PR rescan queued, with its trace id), `noop` (ping, an
  event that needs no rescan, coalesced) or `refused` with a fixed reason code (refusals capped at 20 records an
  hour per execution environment; see [PR conflicts card](dev-jobs.md#background-dev-jobs)). The bridge's
  `chat_gone` reports become `deliver failed` or `move_chat done` (section 4, "When the task's chat is gone"), and
Telegram's migrate service message for a group that became a supergroup one `move_chat done` (actor `system`) per
task it moves, or `move_chat refused` (reason `not confirmed`) per task on the old id when Telegram doesn't confirm it. `/status`, `/bill`,
  `/tasks`, `/help`, `/where`, `/jobs`, `/job`, `/chats` (the list), a bare `/devchat` or `/overview`, `/host` and `/usage` change nothing and aren't
  recorded. One object per event,
  `events/YYYY/MM/DD/<HHMMSS>-<source>-<random>.json`; a failed write is only printed, never breaks a tap.
- **Deploy results.** The deployer's build writes one `deploy result` event (done, or failed with the stage) with
  its own role; the host adds `deploy update` / `deploy rollback`; all with the commit's full SHA (Writers above).
- **Who can write.** The Lambda role may only `PutObject` under `events/`. The host role may only `ListBucket`
  (prefix `events/`) and `GetObject`, with an explicit Deny on every object write and delete; the permissions
  boundary allows `s3:PutObject` only to the bot role (`aws:PrincipalArn`), so a Telegram deploy can't give the
  host write access, and the deployer can't put a bucket policy on it. The deployer role may put objects (its
  deploy results) and manage the bucket's settings, never delete events.
- **Reader.** `activity [--since 2d|12h|YYYY-MM-DD] [--source X] [-n N]` merges both halves, newest first, one
  line each in the owner's [current time zone](user-settings.md): `12/02 09:05 PST · email send · approved · owner ·
  <id> · to x@example.org: Hi`. A tap carries only the request id; its subject is filled from the request's
  earlier event. Host files that aren't root-owned and closed to writers are skipped with a warning. It reads with
  the instance role, so it needs no sudo.

### Loop events

Dev jobs and [Subscriptions](pr-subscriptions.md) have one record: these activity events. The
[Feed](telegram.md#feed) and every Subscription read only them; full review findings and step summaries stay in
the job's own record and are read through one content reader. `host/rootlib/ra_common/loop_events.py` defines the
details root writes and how readers take them. Push summary, pull detail: any owner conversation can read the
findings behind an event with `agent-dev findings ID [--round N|merge]` (read only, no Subscription; see
[dev-jobs.md](dev-jobs.md)).

| Event | Who asks root | What root checks |
| --- | --- | --- |
| `job queue` started (request id: the job id) | whoever queued it: `job_queue.queue_job` after the save, under the claim lock (`agent-dev start`, Retry, Sync, a continuation, a granted review) | root signed the job, it never ran, and it isn't in the log yet (once per job) |
| `job start` started | nobody: root writes it in `check job`, when it lets the worker run the job (best effort, never stops the run) | the job's stamp and run-once ledger, as `check job` always does |
| `job control` started, `rounds` stop / now / after-round (actor owner) | the owner's stop (`control job`, existing event) | as before; for a queued job root retires its stamp, so it never runs |
| `job finish` done / failed | the dev-job worker's main process (`finish_job`, `root_checked`); cancelled jobs aren't noted | done: the job ran (root's run-once ledger) |
| `github pr_event` (event `subscribed`, step `notice`) | the chat bridge, once the FYI card is out | root marks its copy `active` (not signed: a root field); a delivered event does too, for a Subscription active before this record existed |
| `github pr_event` (each step of an event) | the chat bridge (`sudo ra-turn note sub`) | as before; the new codes and counts are checked too |
| `github unsubscribe` | root itself (`end sub`) | `active: true` when the card had gone out |
| `github pr_push` / `pr_ready` / `pr_merged` / `pr_closed` done (facts) | the chat bridge after each PR scan (`loop_facts.observe_prs`: the open agent PRs `pr_sync` lists and every subscribed PR) | repo, PR, head; a push's job and a ready's `opened` |
| `job dev_completed` / `review_completed` done (facts, request id: the job id) | the dev-job worker after a published step or a finished review (`pr_subscriptions.job_progress`) | root signed the job; repo, origin and producer (the job's agent) from root's copy; PR, round, head, verdict, findings checked |
| `job review_completed` done with round `outside` (fact, `self_reported`, request id: `gh-<GitHub's review id>`) | the chat bridge, once it graded an [outside review](dev-jobs.md#outside-reviews) | the caller; repo, PR, head, verdict and findings checked; producer `outside`. There is no job or origin behind it |
| `github override_recorded` done (fact) | the owner's chat turn that recorded it (`agent-dev override`) | an owner chat turn; the override id is the one in root's current record, and the count and origin come from it |
| `github override_applied` done (fact, `self_reported`) | the dev-job worker after publishing a fix, or the chat bridge when a scanned PR's body has an outside author's "Owner overrides seen/applied" line | root has overrides for that PR; the override id; the count and origin come from root's record (an earlier record's count is the author's). For a job, as for `dev_completed`, with `job` in the details. It is the author's claim, not a check |
| `job job_pr` done (fact) | the dev-job worker when the job opens or adopts its PR (`record_pr`) | as above; a continuation's PR must be the one root signed |

- **Details.** The origin (`chat`, `conv`) and the clone (`repo`) come from root's own signed copy of the job or the
  Subscription, never from the request. The caller passes only fixed codes, ids and counts, which root checks:
  `pr`, `round` (0-99, `merge` or `outside`), `verdict` (approve, changes, clean, needs_attention, accepted,
  failed, pr_wait, unknown), `findings` (a count). A queued job's PR (`pr` once it has one, `continues` for a continuation) comes
  from root's copy too. On finish the worker can include the last known `head`, `reviewed_head`
  and `phase` (ended, exhausted, stopped or unpublished). Root checks commit IDs and phase codes.
  A Subscription delivery stores these three values in order in one `finish` list, with `-` for
  missing values, to fit the 12-field limit. No titles, tasks, notes, PR text or findings.
- **The Feed** takes a job's queued / done / failed and a Subscription's start, delivered events and ending
  (once its card went out) from these lines (`loop_events.feed_item()`). Job summaries use the
  outcome and reviewed commit at event time. The PR Subscription Feed uses the same outcome
  and includes the full matching findings. Neither Feed requests an extra turn to check status.
  A merge or close and the ending after it share one entry. A job's `start` or the owner's stop only takes its
  queued entry out (`chat_elsewhere.drop()`), for every conversation, also one that reads the Feed later; nothing
  shows until it's done or failed. `chat_decisions` tells two Subscription events in one second apart by their own
  trace id.
- **Facts.** What happened, never what to do next: `review_completed` only says a review finished (the dev-job
  runner and a Subscription's `REQUEST_PR_REVIEW` still decide a next round). A fact is logged once, when it
  happens, whether or not anything follows the PR. Its id (`fact`, `loop_events.fact_id()`) comes from its
  content: a PR fact's kind, clone, PR and head; a job fact's kind, job, round and head (`job_pr`: job and PR); an
  override fact's kind, clone, PR and override id. Root keeps the ids it wrote for 30 days
  (`/srv/agent/secrets/loop-facts.json`) and writes each once; readers take each id once (`loop_events.loop_facts()`).
  A push carries the job queued or running on the PR, a ready `opened` when the PR was first seen already ready. The
  bridge's producer state (`~/.local/state/remote-agent/loop-facts.json`, the last head, draft flag and state per PR)
  moves on only once a PR's facts are in the log. The next scan retries a failed write. The worker retries job facts at
  the next step. A terminal save includes a pending marker until root acknowledges the facts and finish. The worker
  [checks pending records and interrupted jobs](dev-jobs.md#background-dev-jobs) against root's report digest.
  Root records the finish once per job. Readers also deduplicate by `finish:ID` if an acknowledgement is lost.
- **Readers.** A Subscription reads the facts after its cursor (`pr_sub_feed.py`, see
  [Subscriptions](pr-subscriptions.md#events)); `activity --repo NAME --pr N` lists every line about one PR,
  including the lines of jobs linked to it (`loop_events.about_pr()`: a job line naming the PR or a `job_pr`
  fact). Individual facts stay out of the ordinary Feed, except `override_recorded` and `override_applied`: the
  Feed shows the latest of them per PR with its count. The text stays in root's record
  ([Owner overrides](dev-jobs.md#owner-overrides)). An outside review's `review_completed` shows the same way, with its
  outcome and finding count, marked self-reported.
- **Content.** `host/lib/devjobs/loop_content.py` reads what a line points at: `report(job, round, head)` from the
  job's `review_reports`, which keeps every round (a later round never drops an earlier one), `step(job, round,
  head)` from its `step_reports` (each published step's summary and check), and `reviews(job)`, the latest full
  round and later merge reviews, for a job's result. There is no other copy: a `review_completed` fact carries the
  job, round and reviewed head. Its `review_status` records `published` or `local` (publication unconfirmed).
  The `final_` prefix groups the review with the Subscription’s job result. The review keeps its own
  verdict even when the job fails.
- **Best effort.** A line root can't write (sudo unavailable, a refusal, or root's own write failing: `note job`
  and `note sub` then exit 1, keeping the queued or active mark they set) or content that's gone never stops a job,
  a delivery or a turn: it is logged and traced (`dev_job.activity`, `pr_sub.note`, `dev_job.content`,
  `pr_sync.fact`, `dev_job.fact`).

Use `activity --source mail` for owner mail decisions and `activity --source peer` for
correspondent decisions, cards, taps, rule edits, switches and loop pauses, and reply
mappings (`delegate` after a send, `confirm` for the Message-ID read-back, `match` per card,
`resume`, `fallback`, `close`). Decisions record
IDs, verification and match results, disposition and budget or loop state. The activity log
omits mail content. Telegram records `/mailchat here|off` as `chat mailchat`.
