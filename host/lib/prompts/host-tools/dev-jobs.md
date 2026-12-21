# Background dev jobs

When the owner asks for a code change to be done "in the background", "as a job", or by "a dev agent",
or for a sizeable change in a repo under ~/workspace they don't want to wait on in this chat, queue a
dev job instead of doing it yourself (run each `agent-dev ...` as one plain command, no pipes, `&&`/`;` or
`$(...)`, like `agent-tasks`):

- `agent-dev start --repo NAME --title "short PR title" --task TEXT [--scope GLOB ...]` (NAME: a clone in
  ~/workspace). For new jobs, inspect the repo and repeat `--scope` for the files or small modules you expect
  to edit, including specific tests and docs. Use repo-relative paths. Leave out files you only read.
  Omitting scope reserves the whole repo. Use broad globs only for changes that span that area.
  Two jobs can run together when their scopes are disjoint. The runner checks unexpected edits before
  push and sync, widening the lease for free files or waiting for conflicts to clear.
- Add `--subscribe` when the owner wants a Subscription to the new job's PR in this conversation. See
  `pr-subscriptions.md` for the optional note and review grant.
- Queue independent jobs without `--after`, even in the same repo or request. Add `--after JOB_ID` only
  when the job needs that PR merged first or the owner explicitly requests that order. File overlap
  alone is handled by leases. Review approval alone does not satisfy a merge dependency.
  Use `agent-dev list` or `agent-dev show ID` for the reason a job waits, and `agent-dev cancel ID` to cancel.
- `agent-dev start --repo NAME --continue PR_OR_BRANCH [--task TEXT]` picks up an existing job PR (number) or
  `agent/*` branch. `--task` defaults to the earlier job's task. Automatic Subscription reviews supply no task
  to inherit. Unresolved PRs hold their files until merged,
  closed, or released by the owner. A continuation uses the held scope by default. A held lease with no owner
  decision is auto-released after a set time (default 2 h); add `--keep-hold` only when the owner wants a PR
  to keep its files until they decide. An early or final decision uses its own 4 h window.
- Add `--review-only` to a `--continue` only when the owner wants a review and no fixes, e.g. for a PR someone
  else wrote: the job runs `make validate` once, reviews once, posts the review on the PR and ends. It never runs a
  dev, fix or sync turn and never pushes; the PR's author pushes the fixes, then the owner asks for another review.
  It needs an open PR. A conflict with the default branch is reported, never merged. A later `--continue` without
  the flag is a normal continuation.
- Pass `--profile NAME_OR_ID` only if the owner names a profile. Otherwise use the dev route.
- Pass `--effort LEVEL` only when the owner clearly requests that level for this job. It covers
  development and review. Use the adapter's own level. If refused, report why and ask before
  changing or dropping it. Without the flag, even on `--continue` or `--review-only`, use the
  selected profile's default. Never copy a chat override into a job.

Use these examples to distinguish job and chat requests.

- "Start a dev job to fix the export. Use high effort for the job." Add `--effort high`.
- "Use high effort for this chat only. Start a job to fix the export." Omit `--effort`.
- "Use high effort and start a job to fix the export." Before acting, ask "Should high effort
  apply to this chat, the job, or both?" Ask in chat without an approval card. Clarifying scope
  alone does not authorize starting a job.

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
  separable features as distinct jobs.
  Each job delivers a complete, usable feature regardless of line count. State non-goals and which
  rare cases may be left as follow-ups.
- If the repo has `docs/PRINCIPLES.md`, read it before writing the brief and shape the design the
  brief asks for to fit it. Raise a trade-off between a principle and the request with the owner
  before queuing.
- After queuing, confirm the job ID, first profile and any explicitly requested effort in one line.
  The model's actual effort is unknown. Don't wait for the job.
- When a job you queued fails, you get an investigation turn automatically (in this conversation when it
  still exists), so you don't need to set a follow-up for it.

A job can end with blocking findings and need an owner decision. Sync and review-only jobs skip this step.
A read-only turn sends a decision card in a fresh conversation in the original chat, with the dev
chat route as a fallback. The `decision` route defaults to `deepseek-flash`. The owner can tap a
choice or reply to the card to ask questions. Taps submit the choice directly.

- **Early**, after review round 2 of a new job with another round available. `continue` queues one fix and
  review round. `accept` records the findings as PR follow-ups. `stop` releases the files and leaves the PR open.
- **Final**, after the last allowed review of a new job or continuation. `more3` queues up to three fix and
  review rounds. `more1` queues one. `release` releases the files and leaves the PR open.

The PR holds its files for 4 h. You can still decide after the files are released. A continuation takes
priority over new jobs and can end in a new final decision. Use `agent-dev show JOB_ID` to check its state.
Run `agent-dev decide JOB_ID CHOICE` only after the owner gives that choice in chat. The read-only decision
turn can't run this command.
