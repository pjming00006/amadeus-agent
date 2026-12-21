# Subscription and PR Subscription Feed

Part of the [architecture reference](../ARCHITECTURE.md). A Subscription links one conversation to one PR.
The PR Subscription Feed brings PR events, dev job progress and results back to that conversation.
See [adding a repo](../setup/pr-subscriptions.md) for setup.

## Setting one up

- Run `pr-sub subscribe --repo NAME (--pr N | --job ID | --branch agent/...) [--note TEXT] [--grant pr.review]`.
  The note keeps the owner's instructions for later events.
- `agent-dev start ... --subscribe [--note TEXT] [--grant pr.review]` follows the new job's PR. The note defaults
  to the job title. The Subscription is signed and saved before queueing. A refusal queues nothing. If queueing
  fails, the CLI cancels the Subscription or leaves it inactive and gives the owner its ID to retry cancellation.
- `pr-sub list` reads a snapshot without rewriting state. `pr-sub cancel ID` asks root to end the Subscription.
  These commands and Subscription creation run only in the owner's chat turn. The client checks the turn.
  Root checks ancestry and recorded turn kinds before signing or accepting a cancellation. Deploy decisions
  have a quiet turn kind for this check (`ra_common/turn.py`, `kind_of(quiet=True)`).
- Root keeps the signed repository, binding, note, grants and origin (chat, conversation, agent and account).
  The bridge verifies that copy and sends an FYI card with **Revoke** to the recorded chat. Delivery starts
  once the card is out. There is no confirmation step.
- The wake bot verifies the owner and the Revoke button and queues the tap without waking the host. The bridge
  checks the card's chat and message and processes the tap before scheduling turns. A failed cancellation keeps
  the button and pauses delivery. A queued tap expires after 24 hours. Only a closed card confirms cancellation.
  The bridge checks the recorded reason and chat with root before editing the card. If it stays open
  after 24 hours, tap **Revoke** again. This retries a failed edit without cancelling twice.

## What other conversations see

`pr_sub_context.py` adds an item to the [Feed](telegram.md#feed) on activation, each delivered event and
the confirmed end. A merge or close and its ending share one entry. The bridge skips the originating
conversation. It keeps up to 300 recent entries in the Subscription state under `elsewhere`.
Only fixed words, IDs and counts cross over. The PR title, body, findings, owner's note and replies stay out.

The host also maintains one [Open loops](open-loops.md) item by ID for each active Subscription. It starts
with the repo and chat, even if the PR hasn't opened yet. On activation or backfill, the host checks the
latest job for that PR and commit, including any pending decision. A newer queued event takes priority.
The host updates the item with review rounds, finding counts and decisions. A clean sync means the branch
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

`pr_sync` checks the current head, draft flag and state on webhook rescans and at bridge startup. Startup
includes repos followed by live Subscriptions. No periodic polling fallback is installed.

- A new SHA, becoming ready for review, merging or closing produces one event. Changes found together share
  one event. Each head counts once. A merge or close is final. Root retains the state and event trace ID
  so delivery can finish during a GitHub outage. A queued event alone cannot end a Subscription.
- A waiting `--branch` or `--job` Subscription gets one `ready` event if the PR opens ready for review.
  This works with or without a grant. An existing PR or a draft sets the baseline. When a running job
  opens the PR, its first progress update covers the opening without a separate ready event or review. If the job
  finished before the PR opened, the Subscription still gets the event even on the same SHA.
- Pushes while a matching job is queued or running wait for the next prompt. Each carries the job ID,
  commit count when available, and old and new heads. A newly opened PR uses the job base when known,
  whether a scan, progress update or job result arrives first. While a branch waits for a match, the
  worker tracks each candidate PR's pushes separately. Only the matching PR's heads count after binding.
  A continuation uses the branch's initial remote head. The worker saves the final remote head with
  terminal status so a concurrent scan can attribute it.
  Beyond twenty pushes the prompt shows the first and last ten and totals for the rest.
- The worker calls `pr_subscriptions.job_progress` after opening the PR and after each published fix.
  Each `dev_completed` event saves that step's summary, check result and commit. A successful edit to
  the PR description counts even when the commit stays the same. A check fix goes with the step it fixed.
  If another PR holds a lease, the parent job reports the fix once it pushes to its existing PR.
- Before the worker starts another fix, `review_completed` saves the independent review's round, verdict,
  reviewed commit and full findings. The final review travels with the job result, including a clean
  approval and any merge review. Each review keeps its own commit. If a job stops for a lease or
  cancellation after review, a separate update carries the review because there is no result event.
- The worker only queues progress. It never waits for an assessment, delivery or reply. The bridge
  checks the saved job and PR binding before resuming the conversation. It uses the queued step even
  if the next fix has changed the PR description or a later review has replaced the job's report.
  Progress cannot request a review, control the job or count as delivery of the final result.
- `job_queue` calls `pr_subscriptions.job_ended` for job results. Approval, findings or failure produces
  one event. A failed job's event replaces the investigation. Its reply or fallback notice carries **Retry**.
  The investigation waits on the spool during activation. If the FYI card fails, normal failure handling resumes.
- When a job needs a decision the oldest Subscription resumes its conversation for the assessment
  after taking any earlier progress events for that job. The owner
  gets the usual card and choices in that chat. Other Subscriptions report where the decision is pending.
  A skipped assessment leaves one card with the findings, reason and buttons. Only the owner chooses.
  The Subscription that took the decision gets the outcome in the same chat, including retries and
  the end of the four-hour hold. The bridge sends each `decision` event as a notice on its next poll,
  without an agent turn. If the Subscription ends or its chat is unavailable, the notice goes through
  the usual dev chat route. A partial send, lost acknowledgement or flood limit stops delivery there.
  With `/devchat off`, if the job started in the same unavailable group,
  the owner gets the notice privately. `pr_sub.decision` records the destination and delivery status.
  For a job with a compare link and no PR, the decision card is the Subscription's last event.

The [trace](tracing.md) runs from `pr_sub.received` and `pr_sub.matched` through the turn and any review
request. Root writes [activity](activity-log.md) for events and granted reviews with the same trace ID.
These records contain metadata only.

## Delivery

`pr_sub_turns` verifies root's copy again when taking an event. It resumes the recorded agent and account in
the original conversation. The prompt includes the owner's note, repo, PR, event, head, author, compare link
and retained pushes. PR text, job errors and review findings share one untrusted block with a fresh tag.
Subscribed decisions read that context before the decision request.

Before posting a review, `dev_job_review.py` saves the round, commit, verdict and every graded finding in
`review_reports`. A review stays marked unpublished until GitHub accepts it. If publication fails, the
job's failure report includes that review. The PR Subscription Feed gets the latest full round and any
later merge review, including suggested fixes and advisory findings even on approval. It includes the job's followup count
when present. If a job ends with only a compare link, the same review is marked unpublished.
The agent can advise on each finding without tools. Finding count and length are uncapped.
Older jobs may have only a shortened digest of blocking findings in `review_history` or `decision.history`.

An exact `NO_UPDATE` reply, ignoring surrounding whitespace, sends no event message. The GPU readiness check
runs without a warming notice. If the provider reports a missing session or the profile no longer matches,
the owner gets one notice and the Subscription ends. A usage limit or
provider error skips this event with one notice. A nonterminal Subscription stays active. There is no
provider fallback for these turns because the owner subscribed from a specific session.
If GitHub is unavailable after matching, the bridge sends a notice or decision digest to the verified
destination without offering a review. Before the first pin, the signed branch and verified job suffice for
a failure notice with **Retry** or a decision digest with buttons. Both omit unverified PR details.
A binding mismatch or a refused pin still blocks the event turn.

## Read-only and the pr.review grant

Both event and subscribed decision turns run as [read-only](dev-jobs.md#read-only-turns) `prsub` turns.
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

The signed job and deferred continuations carry the expected GitHub repository and SHA. The worker checks
the PR and checkout before commenting, reviewing and publishing. Stale work fails without claiming approval
or publishing a review of another head. A granted review leaves pending decisions, signed choices and
the PR's file lease and release timer intact.

## Who reads and writes what

| Path | Writer | Readers |
| --- | --- | --- |
| `/etc/remote-agent/config.json` | Host deploy | Bridge, CLI, jobs worker and root tools read the shared webhook allowlist |
| `/srv/agent/secrets/pr-subscriptions/<id>.json` and lock, root 0600 | `ra-turn` | Root only. The bridge gets copies through `verify sub` and `pin sub` |
| `~/.local/state/remote-agent/pr-subscriptions.json` and lock, agent-owned | Bridge, jobs worker and owner-turn CLIs | The same processes. Local records hold events and delivery state |
| `/run/remote-agent/turns/*.json`, root 0644 | `ra-turn begin` | Root tools and `turn_record.current` |

Only the bridge process may use `sudo ra-turn verify sub`, `pin sub` and `note sub`. Root accepts `end sub`
from the bridge or a cancellation from the owner's chat turn. In a normal Codex chat the `pr-sub` prefix rule
lets the CLI run outside the sandbox.

## Accepted risks

Owner decisions on 2026-12-19 leave three followups. Restarts, crashes and lost webhooks can lose or repeat
events. A missing session gets no recovery beyond the notice. An event skipped for a usage limit or provider
error is not retried. Comments and reviews do not trigger events. Subscriptions never start fixes or make
decisions. Review-only jobs have no decision card.
