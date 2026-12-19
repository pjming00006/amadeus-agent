# PR subscriptions

Part of the [architecture reference](../ARCHITECTURE.md). The owner tells a chat conversation to follow a PR;
the PR's events and its dev jobs' results come back into that conversation, which decides whether to act.
Code: `host/lib/devjobs/pr_subscriptions.py` (store, binding, events), `host/lib/devjobs/pr_sub_turns.py`
(card, turns, Revoke), `host/bin/pr-sub`, `agent-dev start --subscribe`. Setup for a repo:
[setup](../setup/pr-subscriptions.md).

## Setting one up

- `pr-sub subscribe --repo NAME (--pr N | --job ID | --branch agent/...) --note "owner's words" [--grant pr.review]`,
  or `agent-dev start ... --subscribe [--note ...] [--grant pr.review]` (keyed by the new job's id).
- Only from the owner's own chat turn. The client refuses early, and root decides: `sudo ra-turn sign sub`
  (`ra_common/signed.py` `sign_sub`) signs only when the caller has no recorded turn kind and runs under one of the
  chat bridge's turns. A scheduled run, a check-in, an event or investigation turn, a dev or review job and a Remote
  Control session are refused.
- Root keeps its own signed copy (`/srv/agent/secrets/pr-subscriptions/<id>.json`). That copy is what counts for the
  note, the grant and where events go (`origin`: chat, conversation, agent, account, as `job["origin"]` records
  them). The agent-owned record (`~/.local/state/remote-agent/pr-subscriptions.json`) keeps the binding and what the
  subscription has seen.
- No Confirm card. Like a follow-up, the bridge sends an FYI card (`📡 PR subscription <id>`, its repo, PR, grant and
  note) with a **Revoke** button to the subscribing chat; it counts only once that card is out, and ends if it
  can't go out. Revoke (`chat:subrevoke:<id>`, checked by the wake bot like Retry), `pr-sub cancel ID`, a merge or
  close, and a session that is gone end it (root's copy too: `sudo ra-turn end sub`). The card then shows why.

## Binding

Deterministic, read again on each rescan until it binds:
- `--pr N`: that PR (checked at subscribe time: open, same repo, an `agent/*` head).
- `--job ID`: the PR the job opens (`pr_number` in its record). A job that ends without one ends the subscription.
- `--branch agent/...`: the one open same-repo PR whose head ref is exactly that branch.

Any repo cloned in `~/workspace` whose GitHub webhook reaches this host and is on the webhook allowlist. The webhook
forwards same-repo `agent/*` PRs only, so other branches never bind.

## Events

One trace id per event: `pr_sub.received`, `pr_sub.matched`, `pr_sub.turn` (started, or skipped with a reason code)
and `pr_sub.action` (the review job). Metadata only; silent events too ([tracing](tracing.md)).

- **PR changes.** After every `pr_sync` scan (the webhook's `pr_rescan`, the bridge start), `observe()` reads each
  bound PR from GitHub (head SHA, draft, state) and compares it with what the subscription last saw. A new head SHA,
  ready for review, merged or closed is one event; what one rescan finds together is one event. Each SHA counts once.
  A push while a dev job for that PR is queued or running starts no turn: it is kept (job id, commit count,
  old -> new head) and listed in the next event's prompt. Merged or closed is the last event.
- **Dev jobs.** `job_queue.finish_job` calls `job_ended()` (the worker). A subscribed PR's job that ends approved,
  with findings left or failed is one event with its pushes. A failed job's event replaces its investigation turn
  (`job_failures.why_not`) and its reply carries Retry. A job that needs the owner's decision gets no turn here: its
  decision turn resumes the subscribing conversation instead of a fresh one (`job_failures.subscribed_decision`),
  with the same card, buttons and choices.

## Delivery

`pr_sub_turns.tick()` (the bridge's main thread) queues one turn per subscription at a time. `run()` takes the event
off the record, reads root's copy back (`sudo ra-turn verify sub`) and resumes the subscribing conversation with
`lib/prompts/pr-subscription.md`: the stored note, repo, PR, event, head SHA, author and compare link; the PR's
title and body, and a failed job's error, in an untrusted-data block with a fresh tag. A reply of exactly
`NO_UPDATE` sends nothing; anything else is labeled `📡 #N · <event>` and indexed in that conversation. When the
conversation can't be resumed (gone, no session, its profile unavailable, an error or usage limit), the chat gets
one notice, `📡 #N changed, session gone, subscription ended`, and the subscription ends.

## Read-only, and the pr.review grant

Root records the event turn as `prsub` ([read-only turns](dev-jobs.md#read-only-turns)): root tools refuse side
effects and root signs no task request or dev job. One exception, checked in one place (`ra_common/signed.py`
`review_grant`, the grant from `ra_common/grants.py`): when root's copy holds `pr.review` and the event is a new head
or ready for review, the bridge records the turn with `SUB/PR`, and root signs exactly `agent-dev start --repo NAME
--continue <that PR> --review-only`, once per event turn. Grants are set only at creation from the owner's chat turn;
the same module holds the task grant `checkin.create` (the wake bot zips it as `grants.py`).

## Accepted risks

Owner decision 2026-12-19: events lost or repeated on a restart, crash or webhook loss are followups, and so is
anything beyond the notice for a session that can't be resumed. Not handled: PR comments and reviews as events, a
card for review-only jobs, the agent picking decision choices, merge or deploy, non-`agent/*` branches, waking the
host.
