# Subscription and PR Subscription Feed

Part of the [architecture reference](../ARCHITECTURE.md). A Subscription links one conversation to one PR.
The PR Subscription Feed brings PR events, dev job progress and results back to that conversation.
See [adding a repo](../setup/pr-subscriptions.md) for setup.

## Setting one up

- Run `pr-sub subscribe --repo NAME (--pr N | --job ID | --branch agent/...) [--note TEXT] [--grant pr.review]
  [--grant loop.extend]`.
  The note keeps the owner's instructions for later events.
- `agent-dev start ... --subscribe [--note TEXT] [--grant NAME]` follows the new job's PR. The note defaults
  to the job title. The Subscription is signed and saved before queueing. A refusal queues nothing. If queueing
  fails, the CLI cancels the Subscription or leaves it inactive and gives the owner its ID to retry cancellation.
- `pr-sub list` reads a snapshot without rewriting state. `pr-sub cancel ID` asks root to end the Subscription.
  These commands and Subscription creation run only in the owner's chat turn. The client checks the turn.
  Root checks ancestry and recorded turn kinds before signing or accepting a cancellation. Deploy decisions
  have a quiet turn kind for this check (`ra_common/turn.py`, `kind_of(quiet=True)`).
- Root keeps the signed repository, binding, note, grants and origin (chat, conversation, agent and account).
  With `loop.extend` it also signs N, the owner's `dev_review_rounds` when the grant is attached. A later
  settings change doesn't affect an existing Subscription. The card shows `loop.extend (once, up to N rounds)`.
  The bridge verifies that copy and sends an FYI card with **Revoke** to the recorded chat. Delivery starts
  once the card is out. There is no confirmation step.
- The wake bot verifies the owner and the Revoke button and queues the tap without waking the host. The bridge
  checks the card's chat and message and processes the tap before scheduling turns. A failed cancellation keeps
  the button and pauses delivery. A queued tap expires after 24 hours. Only a closed card confirms cancellation.
  The bridge checks the recorded reason and chat with root before editing the card. If it stays open
  after 24 hours, tap **Revoke** again. This retries a failed edit without cancelling twice.

## What other conversations see

The [Feed](telegram.md#feed) reads a Subscription's activation, each delivered event and the confirmed end
from the [activity log](activity-log.md#loop-events) only: root's `github pr_event` lines (event `subscribed` when
the card goes out) and its `unsubscribe` line, marked `active` once the card had gone out. A merge or close and its
ending share one entry. The originating conversation is skipped. The Subscription state keeps no Feed list of its
own. Only fixed words, IDs and counts cross over. The PR title, body, findings, owner's note and replies stay out.

The host also maintains one [Open loops](open-loops.md) item by ID for each active Subscription. It starts
with the repo and chat, even if the PR hasn't opened yet. On activation or backfill, the host checks the
latest job for that PR and commit. A newer queued event takes priority.
The host updates the item with review rounds and finding counts. A clean sync means the branch
merges cleanly. Only a review can report approval. A slow or silent event turn cannot undo a newer update.
The host closes it when the Subscription ends, including cancellation, revocation and session loss.
Board writes are best effort. If the board is full, the host logs and traces the refusal and tries again
on the next change.

## Binding

The clone under `~/workspace` must have a GitHub origin on `github_webhook_repos`. Root checks this allowlist.
The bridge rechecks the clone, signed repository, GitHub client and both sides of the PR before delivery.

- `--pr N` follows an open same-repo PR with an `agent/*` head.
- `--job ID` follows the PR the job opens or continues. Root checks the repository and PR or branch against
  its kept job. For older jobs whose signed copy has expired, use `--pr N` directly. A terminal job without
  a PR cannot be subscribed to. If a followed job ends without a PR,
  the Subscription ends after any final result, including a failure before the worker starts.
- `--branch agent/...` follows the unique open same-repo PR with that exact head ref. Zero or multiple matches
  leave it waiting. The bridge checks again when it sends the FYI card, using GitHub's head filter.

The signed initial match contains only the PR number and branch. This includes jobs continuing an existing
branch. Before activation the bridge checks that PR on GitHub and pins it with root. The bridge establishes
the head and draft flag independently. If the worker finds a match first, the bridge checks the saved job
against root's copy and looks up that exact PR on GitHub, even after a close or merge. The bridge pins
the number and branch before an event turn. The pin survives closure and branch reuse. Known PR numbers win
over matching branches when deciding which jobs are covered (`dev_job_leases.same_pr`).

## Events

A Subscription keeps no events of its own. Producers log each [loop fact](activity-log.md#loop-events) once,
whether or not anything follows the PR, and every Subscription reads the same facts from the activity log
(`pr_sub_feed.py`). Its record keeps a cursor (the last fact it handled), one delivery (pending, delivered or
failed, with a try count) and its binding and push accounting.

- `pr_sync` checks the open agent PRs on webhook rescans and at bridge startup (startup includes repos followed
  by live Subscriptions; no periodic polling). `pr_subscriptions.observe()` logs their facts and each
  subscribed PR's (`loop_facts.observe_prs`): a new head (`pr_push`, with the job queued or running on the PR),
  draft to ready (`pr_ready`; `opened` when first seen ready), merged or closed. Then it updates each live
  Subscription's binding and root's observation.
- The dev-job worker logs `dev_completed` after opening the PR and after each published fix (its summary, check
  result and commit go into the job's `step_reports`). Each PR review gets a `review_completed` fact with its
  round, verdict, reviewed commit, publication status and finding count. Findings stay in `review_reports`.
  The worker logs `job_pr` when it opens or adopts the PR. A job's result is its `job finish` line. A successful edit to the PR description counts
  even when the commit stays the same. A check fix goes with the step it fixed. If another PR holds a lease, the
  parent job reports the fix once it pushes to its existing PR. The worker never waits for a delivery or reply.
- **Owner overrides.** `override_recorded` (the owner recorded a decision in chat) and `override_applied` (the
  PR's author, a dev job or not, says it applied it) reach every Subscription on the PR by repo and PR, like a finished
  review. The fact carries an id and a count, and the turn gets the text from root's record
  ([Owner overrides](dev-jobs.md#owner-overrides)). Neither can request a review or an extension.
- **Outside reviews.** A review an agent outside this host left on the PR is a `review_completed` fact too, with round
  `outside`. The chat bridge logs it after grading the findings, and they are read from the review's own record. The
  event is labelled self-reported and, like any finished review, can't request a review or an extension
  ([Outside reviews](dev-jobs.md#outside-reviews)).
- **Matching.** A PR fact counts for a Subscription by repo and pinned PR, after the scan that pinned it (that
  scan's own facts are its baseline). A job fact counts through its job: the job the Subscription was set for, or
  the PR the job works on (its record, or the `job_pr` link when the record is gone), as
  `pr_subscriptions.covers()` checks. Known PR numbers win over matching branches (`dev_job_leases.same_pr`).
- **One event per observation.** Facts from one scan for one PR make one event (merged, closed, ready, push, in
  that order, listing every change). Each head counts once. A merge or close is final. Root retains the state and
  the event's trace ID (derived from the fact, so the scan and the delivery agree on it) so delivery can finish
  during a GitHub outage. A fact alone cannot end a Subscription.
- A waiting `--branch` or `--job` Subscription gets one `ready` event if the PR opens ready for review after
  the Subscription. This works with or without a grant. An existing PR or a draft sets the baseline. When a
  running job opens the PR, its first progress update covers the opening without a separate ready event or
  review. If the job finished before the PR opened, the Subscription still gets the event even on the same SHA.
  A match that sees the PR already merged or closed delivers that ending.
- Pushes while a matching job is queued or running are noted as suppressed and wait for the next prompt. Each
  carries the job ID, commit count when available, and old and new heads. A newly opened PR uses the job base
  when known. While a branch waits for a match, each candidate PR's pushes are tracked separately. Only the
  matching PR's heads count after binding. A continuation uses the branch's initial remote head. The worker saves
  the final remote head with terminal status so a concurrent scan can attribute it.
  Beyond twenty pushes the prompt shows the first and last ten and totals for the rest.
- **Delivery state.** On each bridge poll an active Subscription without a pending delivery reads the facts after
  its cursor and moves to the next one it delivers. The turn counts one try, then marks the delivery delivered (a
  reply or `NO_UPDATE`) or failed. A delivery still pending after a bridge restart is queued again, at most three
  times. The same fact written or read twice is one fact, and a job's result is delivered once.
- The bridge checks the saved job and PR binding before resuming the conversation. It uses the fact's step even
  if the next fix has changed the PR description or a later review has been added to the job's reports.
  Reviews marked `final_published` or `final_local` travel only with the job result, even when the two facts
  arrive in different polls or in reverse order. Neither fact can request another review.
  If the job's record is gone, a progress review is still delivered when the Subscription and the PR it
  names can be verified, and the prompt says the findings aren't available (logged and traced as
  `dev_job.content`). Progress cannot request a review, control the job or count as delivery of the final result.
- A job result (approval, findings or failure) produces one event. A failed job's event replaces the
  investigation. Its reply or fallback notice carries **Retry**. If the finish line is missing, the bridge
  can take the investigation or send its limit notice. It records that choice under the Subscription
  lock so a later repair cannot trigger a second report. The investigation waits on the spool during
  activation. If the FYI card fails, normal failure handling resumes. A `--job` Subscription whose job ends
  without a PR and without a result ends.

The [trace](tracing.md) runs from `pr_sub.received` and `pr_sub.matched` through the turn and any review
request. Root writes [activity](activity-log.md) for events and granted reviews with the same trace ID.
These records contain metadata only.

## Delivery

`pr_sub_turns` verifies root's copy again when taking a delivery. It resumes the recorded agent and account in
the original conversation. The prompt includes the owner's note, repo, PR, event, head, author, compare link
and retained pushes, and the PR's current [owner overrides](dev-jobs.md#owner-overrides) from root's record, so
advice and the `EXTEND_LOOP` choice start from what the owner already decided. PR text, job errors and review
findings share one untrusted block with a fresh tag.

Before posting a review, `dev_job_review.py` saves the round, commit, verdict and every graded finding in
`review_reports`, after the earlier rounds. A review stays marked unpublished until GitHub accepts it. If
publication fails, the job's failure report includes that review. For a job result the PR Subscription Feed
gets the latest full round and any later merge review (`loop_content.reviews`), including suggested fixes and
advisory findings even on approval. It includes the job's followup count
when present. If a job ends with only a compare link, the same review is marked unpublished.
The agent can advise on each finding without tools. Finding count and length are uncapped.
Older jobs may have only a shortened digest of blocking findings in `review_history` or `decision.history`.

An exact `NO_UPDATE` reply, ignoring surrounding whitespace, sends no event message. The GPU readiness check
runs without a warming notice. If the provider reports a missing session or the profile no longer matches,
the owner gets one notice and the Subscription ends. A usage limit or
provider error skips this event with one notice. A nonterminal Subscription stays active. There is no
provider fallback for these turns because the owner subscribed from a specific session.
If GitHub is unavailable after matching, the bridge sends a notice to the verified destination without
offering a review. Before the first pin, the signed branch and verified job suffice for a failure
notice with **Retry**. It omits unverified PR details.
A binding mismatch or a refused pin still blocks the event turn.

## Read-only and the grants

Event turns run as [read-only](dev-jobs.md#read-only-turns) `prsub` turns.
The bridge requires the provider's no-tools launch mode. If unavailable, the assessment fails closed. The
provider gets no shell, MCP tools or grant credentials.

Only the bridge can attest a fresh GitHub observation to root. Root compares it with its protected baseline
and records eligibility for an observed new head or ready transition on an open PR under the event trace ID.
For a first observation, root checks that the signed Subscription had no initial PR and that GitHub's
`created_at` is later than the signed Subscription time. A missing timestamp or a tie counts as a baseline.
Baselines, job results, suppressed pushes and queue entries alone cannot authorize reviews.

With `pr.review` and the same live head, the prompt offers the exact reply `REQUEST_PR_REVIEW`. The bridge
then registers a separate child with `SUB/PR/HEAD` and runs only
`agent-dev start --repo NAME --continue N --review-only`. Under the Subscription lock root checks the pin,
grant, trace and fixed job fields and consumes the head once. The brief is fixed. Event text cannot supply
risk decisions, dependencies or lease options. Finishing an event clears unused eligibility.

With `loop.extend`, the final result of the internal dev loop on the bound PR can extend that loop once. The
event is eligible only when the loop's last job ended with all rounds used and findings left (finish phase
`exhausted`), not after an approval, an owner stop, a failure, a merge or close, or a review-only job. The
grant must be unused and the PR open. The prompt then explains the choice. A reply whose first line is exactly
`EXTEND_LOOP n` (1 <= n <= N) extends the loop, and the rest of the reply goes to the owner. Any other reply is
a normal message. The bridge registers a separate child with `SUB/PR/HEAD` (HEAD: the job's finish head) and
runs only `agent-dev continue JOB --rounds n`. It uses the loop's own signed task and the same checkout. The
request carries no routing fields: like a granted review, the worker resolves the dev routing default and
fallback at the first turn, so a retired first profile falls back to the next. It also carries the finish head
as `start_head`, the way a review carries `expected_head`: before it starts, the worker checks that the PR, origin
and the local branch are still at that head, and fails without any work if anyone pushed after the loop ended.
Later fixes in the extension move the branch as usual, and a lease handoff or the owner's Retry of a failed
extension continues from the current head. Eligibility reuses `pr.review`'s protected slot: when the
bridge notes the matched job event (`ra-turn note sub`, step `matched`) root records it for that job, head and
event trace if the Subscription is active and root's kept finish of that job is exhausted, on the bound PR and
later than the Subscription was signed. Any later step under that trace (delivered, silent, failed, skipped)
retires it, so the request can't be replayed after the event ended. Each decision is bound to its head, once per
head like `pr.review`'s `reviewed`: an extension, or a turn that answered without extending (delivered or
silent), records the head in root's `extend_decided`, and root refuses (`extend_decided`) or records no
eligibility for that head again. A failed or skipped delivery decided nothing. Right before it runs the command
the bridge reads GitHub again and extends only if the PR head is still the finish head (one writer per branch is
assumed); the child's `SUB/PR/HEAD` carries that head. Under the Subscription lock root checks every
condition in one place (`signed.extend_grant`). It checks the grant, that the Subscription hasn't ended, the same
PR and loop, the first use and n <= N. It checks the finish snapshot root kept from the worker's `note job done`,
owner controls (`ra-turn control job` on that job or the job it handed off from) and this event's eligibility.
The request must have exactly the expected fields. Root then records the use. Refusals write a trace and an
Activity line with fixed `extend_*` codes. The bridge reads the command from the provider's own final text,
before display cleanup drops echoed metadata lines; only a CRLF line ending is stripped.

The signed job and deferred continuations carry the expected GitHub repository and SHA. The worker checks
the PR and checkout before commenting, reviewing and publishing. Stale work fails without claiming approval
or publishing a review of another head. A granted review leaves the PR's file lease and release timer intact.

## Who reads and writes what

| Path | Writer | Readers |
| --- | --- | --- |
| `/etc/remote-agent/config.json` | Host deploy | Bridge, CLI, jobs worker and root tools read the shared webhook allowlist |
| `/srv/agent/secrets/pr-subscriptions/<id>.json` and lock, root 0600 | `ra-turn` | Root only. The bridge gets copies through `verify sub` and `pin sub` |
| `~/.local/state/remote-agent/pr-subscriptions.json` and lock, agent-owned | Bridge, jobs worker and owner-turn CLIs | The same processes. Local records hold the binding, cursor and delivery state, no events |
| `/srv/agent/secrets/pr-overrides/<repo>#<pr>.json` and lock, root 0600 | `ra-turn sign override` | Root only. Everyone else reads through `verify override` (`loop_content.overrides`) |
| `/srv/agent/activity/*.jsonl` (loop facts), root 0644 | `ra-turn note fact` | The bridge's Subscriptions (`pr_sub_feed`), `activity` |
| `/run/remote-agent/turns/*.json`, root 0644 | `ra-turn begin` | Root tools and `turn_record.current` |

Only the bridge process may use `sudo ra-turn verify sub`, `pin sub` and `note sub`, and `note fact` for PR facts
(job facts: the dev-job worker only, except an outside review: the bridge only; `override_applied`: either;
`override_recorded`: the owner's chat turn that recorded it). `note job` (dev jobs'
lifecycle lines) is described in [Loop events](activity-log.md#loop-events). Root accepts `end sub`
from the bridge or a cancellation from the owner's chat turn. In a normal Codex chat the `pr-sub` prefix rule
lets the CLI run outside the sandbox.

## Accepted risks

An owner decision on 2026-12-22 grades `loop.extend` attached in an owner chat turn without an Approve tap
(FYI card with Revoke only) as a followup.
Owner decisions on 2026-12-19 leave three followups. Restarts, crashes and lost webhooks can lose or repeat
events. A missing session gets no recovery beyond the notice. An event skipped for a usage limit or provider
error is not retried. Comments and reviews do not trigger events, except an [outside
review](dev-jobs.md#outside-reviews). Without `loop.extend`, Subscriptions never
start fixes or make decisions. With it, an event turn may decide once to continue an exhausted dev loop, which
then makes fixes on the PR.
Follow-ups from review rounds 2 and 3 (owner decisions 2026-12-22): root records the `loop.extend` use when it
signs, so a failed queue write after signing uses the grant up without an extension (the owner continues by hand).
Root stamps a finish when it receives the worker's note, so a finish note first lost and then resent by
`loop_recovery.repair` after the Subscription began counts as newer than it. Jobs that finished before this deploy
have no finish snapshot in root's copy and can't be extended.
An owner decision on 2026-12-21 accepts a one-time gap for Subscriptions and queued events that exist at the
deploy that moved Subscriptions onto facts. Facts that are lost are not rebuilt from GitHub or job files, and a
PR fact keeps its id when the same head becomes ready or closes twice (the second time is not a new fact).
