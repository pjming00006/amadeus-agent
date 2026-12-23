# Shared context

## Feed

The Feed summarizes recent activity in the owner's other chats and conversations. When there are updates,
[`chat_elsewhere.py`](../host/lib/chat/chat_elsewhere.py) adds a `[Feed since …]` line to the agent's
next owner chat turn. Private and non-private chats have separate switches, both on by default.
The line includes dev jobs and short Subscription updates from other conversations. It reads only the
[activity log](architecture/activity-log.md#loop-events). See [what the Feed includes](architecture/telegram.md#feed).

Not to be confused with the **PR Subscription Feed**, which reports on one PR in one conversation.

Not to be confused with **Open loops**, which keeps unfinished work visible even when nothing has changed.

## Open loops

Open loops is the owner's shared list of work in progress, things to wait for and things to leave alone.
[`host/lib/board/`](../host/lib/board/) puts the top items in owner chat turns across conversations.
The host keeps one item per active Subscription. See [Open loops](architecture/open-loops.md) for sharing, ordering and expiry.

## Subscription

A Subscription lets one conversation follow one PR. The owner can ask the agent to set one up with
`pr-sub` and gets a **Revoke** card in that chat. [`pr_subscriptions.py`](../host/lib/devjobs/pr_subscriptions.py)
keeps the link; it keeps no events of its own and reads the PR's facts from the activity log after its cursor
([`pr_sub_feed.py`](../host/lib/devjobs/pr_sub_feed.py)). See [setting up a Subscription](architecture/pr-subscriptions.md#setting-one-up).

## PR Subscription Feed

The PR Subscription Feed is the stream of PR changes and dev job results a Subscription delivers only to
its original conversation. [`pr_sub_turns.py`](../host/lib/devjobs/pr_sub_turns.py) resumes that conversation
for read-only `prsub` turns. Full review findings come from the job's own record through
[`loop_content.py`](../host/lib/devjobs/loop_content.py). See [delivery](architecture/pr-subscriptions.md#delivery).

## Internal development loop

A development job and its linked continuations share the first job's ID. Each run has its own
job ID, profile and round limit. From any owner chat, `agent-dev status ID` follows the loop.
Controls name the exact job. The loop runs independently of Subscriptions and the Open loops board.
See [owner controls](architecture/dev-jobs.md#background-dev-jobs).

## Subscription grants

What a Subscription's event turns may ask for beyond reporting, set only from the owner's chat turn and shown
on its card ([`grants.py`](../host/rootlib/ra_common/grants.py)). `pr.review`: one review-only job per eligible
head. `loop.extend`: once, when the internal development loop on the PR ends with all rounds used and findings
left, continue that loop with up to N more rounds (N: the owner's dev review rounds when the grant was attached).
Root checks both ([`signed.py`](../host/rootlib/ra_common/signed.py)). See
[the grants](architecture/pr-subscriptions.md#read-only-and-the-grants).

## Owner overrides

What the owner decided in chat about a PR's review findings: `fix`, `followup` or `ignore` per finding, plus one
scope note. Recorded with `agent-dev override`, only from the owner's chat turn. Root keeps one standing record per
PR ([`overrides.py`](../host/rootlib/ra_common/overrides.py)), which holds across commits until the owner changes it.
Dev jobs, reviews and Subscription turns get it in their prompt, and outside authors read the same text in the PR
comment that starts with `[owner-override]`. See [Owner overrides](architecture/dev-jobs.md#owner-overrides).

## Outside review

A review of an `agent/*` PR by an agent outside this host: a GitHub PR review that starts with `[outside-review]`, on the
PR's current head. The host grades its findings itself and uses them like a review job's; the next continuation fixes
them first. Its loop fact is self-reported. See [Outside reviews](architecture/dev-jobs.md#outside-reviews).

## Loop events

The activity log's dev job and Subscription lines, written only by root: a job queued, started, done or failed
(and the owner's stop), a Subscription's start, events and end, and the loop's **facts**: a PR's push, ready,
merge or close, a job's published step, finished review and PR link, and an owner override recorded or applied. A fact
is logged once with a stable id, whether or not anything follows it. They are the one layer under the Feed and every
Subscription. They hold codes, IDs and counts; the findings they point at stay in the job's record. See
[Loop events](architecture/activity-log.md#loop-events).

## Where to look

- What happened recently in other chats? → **Feed**, included in enabled owner chats when there are updates.
- What's unfinished, waiting or off limits? → **Open loops** in owner turns. Run `loops list` for all items.
- Where does a development PR stand? → `agent-dev status --repo NAME --pr N` from any owner conversation.
- What changed on a followed PR? → **PR Subscription Feed**, delivered to the subscribing conversation.
- What was said earlier? → Search [`recall`](architecture/chat-channels.md#searching-transcripts-recall) for 90 days of owner messages and delivered replies, without tool output.
- What did the owner approve or what actually happened? → Check [`activity`](architecture/activity-log.md), a source for the Feed.
- Which decisions and preferences should last? → Keep them in [agent memory](setup/memory.md).
- What action metadata supports audits and nightly review? → Use [traces](architecture/tracing.md). Keep them out of conversation context.
