# PR subscriptions

Part of the [architecture reference](../ARCHITECTURE.md). The owner tells a chat conversation to follow a PR;
the PR's events and its dev jobs' results come back into that conversation, which decides whether to act.
Code: `host/lib/devjobs/pr_subscriptions.py` (store, binding, events), `host/lib/devjobs/pr_sub_turns.py`
(card, turns, prompts, Revoke), `host/bin/pr-sub`, `agent-dev start --subscribe`. Setup for a repo:
[setup](../setup/pr-subscriptions.md).

## Setting one up

- `pr-sub subscribe --repo NAME (--pr N | --job ID | --branch agent/...) --note "owner's words" [--grant pr.review]`,
  or `agent-dev start ... --subscribe [--note ...] [--grant pr.review]` (keyed by the new job's id; the subscription
  is signed and saved before the job is queued, and a job root won't queue ends it again, so nothing is left half
  done). `pr-sub list` and `pr-sub cancel ID` work only in the same turns.
- Only from the owner's own chat turn. The client refuses early, and root decides: `sudo ra-turn sign sub`
  (`ra_common/signed.py` `sign_sub`) signs only when the caller has no recorded turn kind and runs under one of the
  chat bridge's turns. A scheduled run, a check-in, a deploy decision turn, an event or investigation turn, a dev or
  review job and a Remote Control session are refused. A deploy decision turn (`lib/chat/chat_decisions.py`) is
  recorded for this as a quiet kind (`ra_common/turn.py` `QUIET_KINDS`): `kind_of(quiet=True)` sees it, every other
  check still sees no kind, so nothing else changes for it.
- Root keeps its own signed copy (`/srv/agent/secrets/pr-subscriptions/<id>.json`). That copy is what counts for the
  binding, the note, the grant and where events go (`origin`: chat, conversation, agent, account, as
  `job["origin"]` records them, `dev_job_recovery.origin_from_env`). The agent-owned record
  (`~/.local/state/remote-agent/pr-subscriptions.json`) keeps what the subscription has seen and its waiting
  events; the bridge goes by root's copy wherever the two could differ (the card's chat, the turn's chat and
  conversation, the PR).
- No Confirm card. Like a follow-up, the bridge sends an FYI card (`📡 PR subscription <id>`, its repo, PR, grant and
  note) with a **Revoke** button to root's chat; it counts only once that card is out, and ends if it can't go out.
  Revoke (`chat:subrevoke:<id>`, checked by the wake bot like Retry; the bridge also checks the card's chat and
  message), `pr-sub cancel ID`, a merge or close, and a session that is gone end it (root's copy too: `sudo ra-turn
  end sub`). The card then shows why.

## Binding

Deterministic, read again on each rescan until it binds:
- `--pr N`: that PR (checked at subscribe time: open, same repo, an `agent/*` head).
- `--job ID`: the PR the job opens or continues (`pr_number`, or the PR it continues). A job that already has one
  binds at subscribe time, so its next change is an event. A job that ends without one ends the subscription.
- `--branch agent/...`: the one open same-repo PR whose head ref is exactly that branch (GitHub's head filter, not
  the newest open PRs); two or none: not yet. A job's result on that branch binds it the same way first.

For `--job` and `--branch` the bridge pins what it found with root (`sudo ra-turn pin sub`): root checks the PR's
branch against the branch it signed (`--branch`) or against its own kept copy of the job (`--job`: the job's
branch, or the PR it continues), and keeps it. From then on only that PR counts, whatever the agent-owned record or
the job record says. A dev job covers a subscription when it is the bound job or works on the same PR; a known PR
number on both sides wins over a reused branch name (`dev_job_leases.same_pr`).

Any repo cloned in `~/workspace` whose GitHub webhook reaches this host and is on the webhook allowlist. The webhook
forwards same-repo `agent/*` PRs only, so other branches never bind.

## Events

One trace id per event: `pr_sub.received`, `pr_sub.matched`, `pr_sub.turn` (started, or skipped with a reason code)
and `pr_sub.action` (the review job). Metadata only; silent events too ([tracing](tracing.md)). Root writes the
activity lines ([activity log](activity-log.md)): `github pr_event` from the bridge (`sudo ra-turn note sub`:
matched, a push recorded while a job runs, delivered, `NO_UPDATE`, failed, a notice; fixed codes and ids only) and
`github pr_review` when it signs a review under the grant.

- **PR changes.** After every `pr_sync` scan (the webhook's `pr_rescan`, the bridge start, which scans every repo a
  dev job ran on or a live subscription follows), `observe()` reads each PR root knows from GitHub (head SHA, draft,
  state) and compares it with what the subscription last saw. A new head SHA, ready for review, merged or closed is
  one event; what one rescan finds together is one event. Each SHA counts once for the subscription's life. A push
  while a dev job for that PR is queued or running starts no turn: it is kept (job id, commit count, old -> new head)
  and listed in the next event's prompt. Merged or closed is the last event. Nothing is dropped by count: waiting
  events, seen SHAs and kept pushes last as long as the subscription (a prompt shows the first and last ten of more
  than twenty pushes and counts the rest).
- **Dev jobs.** `job_queue.finish_job` calls `job_ended()` (the worker). A subscribed PR's job that ends approved,
  with findings left or failed is one event with its pushes. A failed job's event replaces its investigation turn
  (`job_failures.why_not`) and its reply carries Retry under the label the wake bot checks (`🛠 Job <id> failed ·
  📡 #N`). A job that needs the owner's decision: the oldest subscription following the PR holds its decision turn,
  which resumes that conversation instead of a fresh one (`job_failures.subscribed_decision`), with the same card,
  buttons and choices; the card goes to that conversation's chat, and the turn runs under the event's trace id (the
  decision's own is its parent). Any other subscription on the PR gets an ordinary event that says the card is in
  another conversation.

## Delivery

`pr_sub_turns.tick()` (the bridge's main thread) queues one turn per subscription at a time, in root's chat. `run()`
takes the event off the record, reads root's copy back (`sudo ra-turn verify sub`), skips a turn queued for another
chat than root's, reads the PR from GitHub, and resumes the subscribing conversation with
`lib/prompts/pr-subscription.md`. The prompt has the stored note, repo, PR, event, head SHA, author and the compare
range from the head before the first reported push to the new head (`pr-subscription-facts.md`). The PR's title and
description, and a failed job's error, go in an untrusted-data block with a fresh tag (`pr-subscription-data.md`).
A subscribed decision turn reads the same two parts before the decision request (`pr-subscription-decision.md`).

A reply of exactly `NO_UPDATE` (spaces around it aside) sends nothing; anything else is labeled `📡 #N · <event>` and
indexed in that conversation. When the conversation can't be resumed (gone, no session, switched to another agent
or account than root recorded, its profile unavailable), the chat gets one notice, `📡 #N changed, session gone,
subscription ended`, and the subscription ends. A usage limit or a provider error is not that: the chat gets one
notice (`📡 #N changed, not handled (usage limit)` or `(provider error)`), the event is left unhandled, and the
subscription stays for the next one. The usage-limit fallback to another chat provider isn't used: it would answer
under another identity than the one the owner subscribed from.

## Read-only, and the pr.review grant

Root records the event turn as `prsub` ([read-only turns](dev-jobs.md#read-only-turns)): root tools refuse side
effects and root signs no task request or dev job. One exception, checked in one place (`ra_common/signed.py`
`review_grant`, the grant from `ra_common/grants.py`): when root's copy holds `pr.review`, the event is a new head or
ready for review, and GitHub still shows that head on the open PR root knows, the bridge records the turn with
`SUB/PR/HEAD`. Root then signs exactly `agent-dev start --repo NAME --continue <that PR> --review-only`, once per
head: it checks the PR against its own copy (`--pr`, or the pin) and claims the head under the subscription lock, so
two requests from one turn, or a made-up event for a head already reviewed, get nothing. When no job on this host
had a task for that PR, `agent-dev` uses a fixed review brief. Grants are set only at creation from the owner's chat
turn; the same module holds the task grant `checkin.create` (the wake bot zips it as `grants.py`).

## Who reads and writes what

| Path | Owner, mode | Written by | Read by |
| --- | --- | --- | --- |
| `/srv/agent/secrets/pr-subscriptions/<id>.json`, `pr-subscriptions.lock` | root, 0600 | `ra-turn` (sign, pin, end, a review's head) | `ra-turn` only; the bridge gets copies via `verify sub` / `pin sub` |
| `~/.local/state/remote-agent/pr-subscriptions.json` (+ `.lock`) | agent, 0600 | the bridge (rescan, tick, turns), the jobs worker (`job_ended`), `pr-sub` / `agent-dev` in the owner's turn | the same; never trusted for the binding, chat or grant |
| `/run/remote-agent/turns/*.json` | root, 0644 | `ra-turn begin` (the bridge) | root tools; the agent may read them (`turn_record.current`) |

`sudo ra-turn verify sub`, `pin sub` and `note sub` answer only the chat bridge's main process; `sign sub` only the
owner's chat turn; `end sub` the bridge, or the owner's turn with the reason `cancelled`. A Codex sandboxed turn
reaches `pr-sub` through its prefix rule; a read-only sandbox (reviews) can't write the agent-owned state.

## Accepted risks

Owner decisions 2026-12-19, graded as followups: events lost or repeated on a restart, crash or webhook loss
(an event is taken off the record before its turn runs); nothing beyond the notice for a session that can't be
resumed; one event left unhandled when the provider fails or reaches a usage limit. Not handled: PR comments and
reviews as events, a card for review-only jobs, the agent picking decision choices, merge or deploy, non-`agent/*`
branches, waking the host.
