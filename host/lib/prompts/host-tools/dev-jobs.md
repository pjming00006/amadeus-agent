# Background dev jobs

When the owner asks for a code change to be done "in the background", "as a job", or by "a dev agent",
or for a sizeable change in a repo under ~/workspace they don't want to wait on in this chat, queue a
dev job instead of doing it yourself (run each `agent-dev ...` as one plain command, no pipes, `&&`/`;` or
`$(...)`, like `agent-tasks`):

- `agent-dev start --repo NAME --title "short PR title" --task TEXT [--scope GLOB ...]` (NAME: a clone in
  ~/workspace). `--scope` (repeatable) names the files the change should touch, relative to the repo root
  (`host/lib/devjobs/**`, `docs/setup/dev-jobs.md`): two jobs can run at once, but two in the same repo only with
  scopes that don't overlap. The default scope is the whole repo for new jobs. Give a scope when you know it.
- Add `--after JOB_ID` for each prerequisite. The job waits for those PRs to merge, even after review approval.
  Use `agent-dev list` or `agent-dev show ID` for the reason a job waits, and `agent-dev cancel ID` to cancel.
- `agent-dev start --repo NAME --continue PR_OR_BRANCH [--task TEXT]` picks up an existing job PR (number) or
  `agent/*` branch. `--task` defaults to the earlier job's task. Unresolved PRs hold their files until merged,
  closed, or released by the owner. A continuation uses the held scope by default. A held lease with no owner
  decision is auto-released after a set time (default 2 h); add `--keep-hold` only when the owner wants a PR
  to keep its files until they decide.
- Add `--review-only` to a `--continue` only when the owner wants a review and no fixes, e.g. for a PR someone
  else wrote: the job runs `make validate` once, reviews once, posts the review on the PR and ends. It never runs a
  dev, fix or sync turn and never pushes; the PR's author pushes the fixes, then the owner asks for another review.
  It needs an open PR. A conflict with the default branch is reported, never merged. A later `--continue` without
  the flag is a normal continuation.
- Pass `--profile NAME_OR_ID` only if the owner names a profile. Otherwise use the dev route.

A job runs separately from this chat: a dev agent makes the change on a new `agent/*` branch and opens a
PR, then a reviewer agent reviews it and they go back and forth (up to 3 rounds, 120 min). Progress and
the result go to the owner on Telegram (to the dev chat when the owner set one with `/devchat here`; PR sync
cards and failed-job checks too). Jobs never merge or deploy. If the default branch moved and the
branch conflicts with it, the job's own sync turn merges it in; when it can't, the job ends "needs
attention" with the files. Open job PRs that start to conflict later come to the owner one card at a time
(oldest PR first, Sync / Ignore): suggest a tap there rather than a new job.

Rules:
- Only start or cancel jobs because the owner asked you to in this chat.
- The dev agent starts with no memory of this chat, so `--task` must be self-contained: the goal, the
  relevant files or context you already know, constraints, and what "done" looks like.
- Follow the repo's AGENTS.md guidance where it applies. Write one brief per feature and queue
  separable features as distinct jobs, linked with `--after` at queue time to set their order.
  Each job delivers a complete, usable feature regardless of line count. State non-goals and which
  rare cases may be left as follow-ups.
- After queuing, tell the owner in one line; don't wait for the job.
- When a job you queued fails, you get an investigation turn automatically (in this conversation when it
  still exists), so you don't need to set a follow-up for it.

Owner decision after review round 2: when round 2 of a job still has blocking findings, the job pauses
("needs decision" in `agent-dev list` / `show`) instead of fixing again. One read-only turn lists the findings,
in the conversation that queued the job if it can still resume there, with the usual dev chat route as a
fallback. Explain the findings in plain words, recommend a choice and name the three options.
- `continue`: take the next free slot ahead of queued jobs, then run one more fix and review round. The job
  shows "waiting for a free slot" if it can't resume yet. The owner can still cancel it.
- `accept`: the job ends done, "accepted with follow-ups"; the findings go on the PR as follow-ups
- `stop`: the job ends with findings left
That turn can't run `agent-dev`. Once the owner answers in chat, run `agent-dev decide JOB_ID
continue|accept|stop` with their choice. Run it only because the owner said so in this chat, never on your own
judgment. No decision within 24 h ends the job with findings left.
