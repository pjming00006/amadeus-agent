Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Background dev jobs

```mermaid
sequenceDiagram
  participant You as You (Telegram)
  participant Chat as chat agent
  participant W as remote-agent-jobs.service
  participant Dev as dev agent (worktree)
  participant Rev as reviewer agent (read-only)
  participant GH as GitHub
  You->>Chat: "have a dev agent do X"
  Chat->>W: agent-dev start (job file in ~/.local/state/remote-agent/jobs)
  Chat-->>You: queued (chat stays free)
  W->>Dev: task
  Dev-->>W: commits on agent/<topic>-<id>
  W->>GH: push (deploy key), open PR (App bot token, else PR token)
  loop until approval or the round limit
    W->>GH: fetch; conflicts with the fresh base? sync turn first (merge commit)
    W->>Rev: review numbered diff pieces
    Rev-->>W: JSON verdict + findings
    W->>GH: comment review on the PR
    W->>Dev: new session if "changes": task + blocking findings + diffstat + last PR body
    Dev-->>W: fix commits, pushed
  end
  W-->>You: 🛠 progress, then ✅ / ⚠️ with the PR link
  You->>GH: merge, then /deploy
```

**Internal loop.** The jobs worker runs one controller for each claimed job
(`lib/devjobs/loop_controller.py`). The first job ID is the `loop_id`, even before a PR exists.
The active job has its own ID, signed request, trace and review budget.

- The worker saves `loop_id` with the job. A lease handoff follows the signed `continuation_of`
  link and the parent's matching `continuation_id` and trace. The child waits for the holder and
  gets only the remaining rounds. Root checks its signature and consumes its own job ID once.
- An owner continuation gets a fresh budget. Once the worker resolves the PR, it uses the existing
  development loop for that repo and PR if it can identify one. A branch name alone cannot link
  an owner continuation. The worker looks up the branch's PR before a lease can defer the job.
  An ambiguous match starts a separate loop. Standalone reviews and Sync
  keep separate IDs. Their published findings can still supply a fix after verification.
- The loop ID grants no permission. Only the running step reports its outcome to the controller.
  The controller matches the active job, action, round and commit before counting a review.
  A final merge review updates the reviewed commit and verdict without using another round.
  The controller chooses the next step using the verdict, remaining rounds and verified controls. The worker
  checks controls under the claim lock before closing the job or handing it off.
- The runner owns Git, validation, model calls, publication and sync. It keeps full reports in
  the job record and writes metadata to [Activity](activity-log.md#loop-events) for both Feeds.
  Progress never waits for a Subscription, a chat reply or a successful activity write.

**Status from any owner chat.** Run `agent-dev status ab12cd` with a loop or linked job ID,
or `agent-dev status --repo example --pr 42` for a development PR. The lookup uses job records,
the saved controller step, queue waits and the host's last PR observation. It works before a PR
exists and after the original conversation ends. It makes no GitHub call. If the running checkout
and the last PR observation disagree, status shows both commits. A different head needs
its own review. Only an observed merge confirms a merge.

- A queued continuation already identifies its loop and PR. A signed PR number and repository
  keep that link even if the job ends before checkout. Multiple matching loops or conflicting jobs require
  inspection with `agent-dev list`. An older job ID follows the loop for reads only.
- Stop and round requests name the active job. For a finished PR, use the latest job ID,
  for example `agent-dev continue ef34gh --rounds 2 --profile main`. The new job uses the normal
  dev route unless the owner pins a profile. It inherits the task and hold choice. The requesting
  chat becomes the new job's origin. Dev chat routing and existing Subscriptions still apply.
- `--repo` must be the exact clone name. Other spellings are refused before any lookup.
- Both continuation commands recheck the development PR under the claim lock. A known branch
  goes through the same checks. A reused branch needs a PR number. Branch recovery still works
  before a PR exists. Its newest earlier job is the source, and the queue rechecks it under the lock.
  With no development history, `start --continue` can inherit a manual
  review task. Automatic Subscription reviews never supply a task or authorize fixes.
  Root requires the owner's interactive turn
  and checks the inherited fields and branch against its signed copy. If that copy has expired, check the PR
  and supply the owner's task with `start --repo NAME --continue PR_OR_BRANCH --task TEXT`.
  Every development continuation, with or without a PR, is signed with the clone's verified
  repository. It must match the repository earlier jobs recorded. The worker checks
  that repository and any PR before checkout and all push destinations again under the Git lock.
  Neither Feed issues controls.

**Findings from any owner chat.** The Feed and the activity log carry one line per review: push summary,
pull detail. `agent-dev findings ab12cd [--round N|merge [--head SHA]] [--json]` (or `--repo example --pr 42`)
prints that job's full stored review reports through `loop_content` (`reviews()` without `--round`, else
`report()`): job, PR, round, reviewed head, verdict and each finding with every stored field, then the PR's owner
overrides, labelled as owner decisions. A linked job ID names that job. A loop ID or `--repo/--pr` takes the latest
job with stored reviews (on the PR also its review-only and sync jobs). Older jobs show their last digest. It is
read only: no job record writes, no GitHub call, no Activity event, one `dev_job.findings` trace action (job id,
round, outcome). A missing job or round is a one-line refusal that lists the job's rounds.

**Worker restart.** The worker saves `loop_state` in the atomic job record. It includes the
controller phase, step, round, head and remaining work. A local review is marked unpublished
before the GitHub call. Only a successful response lets the worker save a published review.
The controller still checks the reviewed step and commit before counting the round.

- Only the jobs worker’s main process can use `ra-turn boundary job`. Root checks the job ID
  and trace against the checked job and keeps a digest of the exact snapshot. Both live dispatch
  and recovery consume the same permission once under the claim and root locks. Replacing a
  job file, reading activity or copying a PR comment cannot grant another step.
- At startup, each interrupted job keeps its lease and worker slot. The worker checks the
  saved deadline, controls, checkout, repository, open PR, target, branch and head. Completed
  lease waits extend the deadline. Time offline counts against it. GitHub
  reads run in job threads. A confirmed development step can go to review, and a published
  review can finish acceptance without posting again. An accepted round keeps its count.
  The controller decides whether to fix, check the merge or finish. A settled result skips
  the PR edit. A later review resumes the completed reviewer session on the same profile
  and login. No new job signature or extra round is issued.
- Before pushing a fix, the worker saves its report and intended commit. It records a successful
  push before editing the PR description. After a Git error, timeout or restart, the worker
  checks the exact PR, target, repository, branch and commit on GitHub. A confirmed push gets
  its own activity fact even when the PR edit remains uncertain. For a description-only fix,
  the worker can reconstruct the step if root recorded its report after the edit. It never
  repeats the push or edit. Check the description before continuing.
- A missing or spent permission, uncertain push or review post, changed head or unverifiable
  budget ends the run with **needs attention**. The worker never restarts an in-flight model
  session. Check the job with `agent-dev show ID`, inspect the PR’s commits and reviews and
  save any changes in a retained worktree before removing it. If work remains, start an
  explicit `agent-dev start --repo REPO --continue PR` with a fresh budget. Add
  `--review-only` for a review without fixes.
- Root keeps a separate digest for report repair. A terminal outcome needs its own evidence:
  a settled review for approval, or the worker's report of the actual end for a failure. Running
  steps never confirm a failure in advance. The worker saves the terminal record with `facts_pending` before root closes the run.
  A restart on either side of the close can verify the result.
- If root is unavailable at startup, the job stops with **needs attention**. The worker retries
  verification of the saved reports without running another step. If the outcome cannot be
  verified, the worker can still restore the facts for reports that match root’s running record.
  It skips the finish in that case. The job then shows **needs attention** with the check to run,
  and keeps the rejected outcome in `unverified_outcome`.
- The worker retries missing [facts](activity-log.md#loop-events) for interrupted jobs and terminal
  records marked `facts_pending`. It reuses activity IDs without scanning historical activity.
  Repair is best effort while root still has matching evidence. If root rejects the reports,
  the worker marks them `facts_unverified` and stops retrying. Check the worktree and GitHub
  directly in that case.

**Dev chat.** `/devchat here` sent in a group (owner only: the Lambda's allowlist, then the bridge's; recorded
by the Lambda, traced by the bridge) makes it the dev chat (`host/lib/chat/dev_chat.py`, `~/.local/state/remote-agent/
dev-chat.json`); `/devchat off` clears it, `/devchat` shows it. While it's set, job progress and results (the
Runner's notices and the worker's restart sweep), PR conflicts cards (after each job and at bridge start), the
pre-merge check status and the failed-job investigation turn go there instead of the job's chat (the origin
conversation is resumed only when it's in that chat). The file is the agent user's, so `dev_chat.route()` asks
`getChatMember` whether the owner is in that chat first:
- a member: the dev chat (cached 1 h);
- `left` or `kicked`: not used (cached 1 h); the message goes to the job's chat with one line under its title,
  `↪️ Sent here: dev chat "Dev" is not usable (owner not in it); Run /devchat here in the group.`
- a group that became a supergroup (Telegram's `parameters.migrate_to_chat_id`): `dev-chat.json` moves to the new id
  (title and `set_at` kept, `migrated_at` and `migrated_from` added), one `devchat.migrated` trace action (old and
  new id), a `chat_gone` report to the Lambda (kind `devchat`, source `chat`: the activity log), then the new id is
  checked and used;
- any other answer (Telegram unreachable, chat not found, bot kicked): unknown and not cached; the dev chat is used
  and delivery handles it.

Every send to the dev chat goes through `dev_chat.deliver()` and so `lib/chat/chat_delivery.py`: a migrated group
gets the message at its new id (and `dev-chat.json` follows), a gone one falls back to the owner's private chat with
one `↪️ Sent here` line. Job progress and results, worker restart and queue notices, investigations,
PR conflict cards and pre-merge status and failure notices all use the shared line. Pre-merge updates
carry it through later sends and edits in the same run. A PR conflict card keeps its delivery chat for taps
and edits. A job investigation that already had to skip its stored origin group also names that group
when it goes to private chat.
Telegram
`/deploy` results don't follow it: the deploy build gets its chat from the `/deploy` command, and the setting lives
on the host, where neither the Lambda nor the build can read it without new permissions (an SSM parameter would
need the deployer boundary changed).

Each fix round is a **new dev session** (`provider_chat` without a session id), not a resumed one. Its
prompt is self-contained: the task, "fix round N" on branch `agent/…` in the current worktree, the
reviewer's blocking findings, `git log --oneline` and `git diff --stat` against the base (cut at 4,000
characters each), the previous round's PR description, and a pointer to `git log/diff <base>...HEAD`.
Resuming the first dev session made every step of a fix re-read its whole context (~170k cached tokens),
so a fix round cost more than the first round (traces of 2026-11-28: $4.60 vs $3.26, $3.87 vs $2.79). The
reviewer still resumes its own session: its context is small and it remembers what it asked for. The job
file keeps `dev_session` (round 0), `dev_sessions` (every dev turn, in order) and `review_session`.

The shared route dispatcher chooses the profile at the first agent turn. The worker keeps that provider,
account and the profile's model pins for later turns. The dev pin applies to dev, fix, sync and check-fix
turns. Claude review uses the review pin, then `review_model`, then `claude-opus-5-5`. Codex review uses the
review pin, then `codex_review_model`, then the dev model. A refused review model goes through ordinary
job failure, including when a continuation opens with a review. A replay-safe quota refusal at the first
turn can advance the whole job through the saved chain. A later quota refusal stops the job.
Turn traces carry the role, provider, account and model metadata. Job details show the models reported
by successful turns or their requested pins when the provider omits the model. Codex reports a model
from a reroute notice when present. Turns without a notice or a model override show `CLI-managed`.

The default review rules reserve blocking findings for blockers and major issues. Minor findings and
follow-ups are advisory. Later rounds check previous fixes and changed code. A new finding on code
unchanged since round 1 can block only at blocker severity. The reviewer carries forward open
follow-ups. At the end, the runner lists them under **Follow-ups** in the PR description and shows the
count on the job card. A merge-only review can add follow-ups while retaining those from the full review.

**Review policy.** When the target base contains the machine-readable block in
[REVIEW-POLICY.md](../REVIEW-POLICY.md), the worker matches changed paths against its globs and
supplies the matching rules and global rules. Merge-only reviews select rules from conflict paths,
merge resolution edits and later fixes. The reviewer reports the effect, trigger, reason for a rare
trigger and applicable rule ID. The worker applies
the policy matrix and brief overrides, logs the model and computed severities, and uses the computed
grade in the PR comment and approval gate. Findings from older reviewers use their proposed
severity. A malformed findings list follows the verdict retry flow. Repos without a machine-readable
policy keep the generic review flow.

The offline tests check 25 labelled findings from prior reviews against the matrix. To measure how
a gateway model classifies the same findings, run
`python3 scripts/llm-eval/run.py review --alias <gateway-alias>` from this checkout. It sends the
paraphrased findings and brief context to the selected model, withholds the labels, and prints
agreement for both computed and proposed severity. This evaluation is opt-in and uses the model
gateway's normal billing. CI runs the offline tests.

**No other agents in jobs.** Dev and reviewer sessions must not hand work to other agent CLIs (`codex`,
`claude`, `agent-dev`, `agentctl`); their own subagents (Claude's Agent tool) stay available. Both rules
prompts say so, and `lib/cli_guard.py` enforces it: the runner passes `RA_CLI_GUARD`, a directory of stubs
with those names (`~/.local/state/remote-agent/cli-guard/`) that exit 126 with the reason, and every
`provider_chat` resolves its own CLI first, then starts it with the stubs first on `PATH`
(`common.sh cli_guard_path`). Claude also gets `--disallowedTools` Bash deny rules per name (bare,
`name *`, `/…/name`, `~/…/name`, `env … name`, `bash|sh -c '… name …'`); deny rules hold in every
permission mode, and Claude Code checks each subcommand of `cd x && codex …`, pipes and `$(…)`, and matches
past `VAR=…` and `timeout`/`nohup`. Codex has no per-run deny rules (exec-policy files are per account and
would hit chats), so it relies on the stubs, with the shell snapshot off for job turns so `~/.bashrc` can't
put `~/.local/bin` back in front. Gaps: an absolute path that dodges the patterns
(`"$HOME/.local/bin/codex"`, a script that runs it) gets past Claude's rules, and any absolute path gets
past the stubs; Codex's sandbox then only limits what that CLI can write. Telegram chats and scheduled tasks
get the rule only (`lib/prompts/agent-tasks.md` "Other agents on this host"), since the owner may ask for it there.

**Parallel jobs on file-scope leases** (`lib/devjobs/dev_job_leases.py`). Each admission reads
[dev job settings](../setup/user-settings.md#dev-jobs) once. `dev_jobs_parallel` (default 2) limits
new starts. Jobs run in separate worker threads at `Nice=10`. The memory gate below still applies.

- **Declare.** `agent-dev start --scope GLOB` (repeatable) -> `job["scope"]`, a list of globs relative to the
  repo root, signed by root with the rest of the record (`ra-turn sign job` signs every field but `status`).
  A continuation with no `--scope` uses its PR's held lease. An explicit scope adds to the held files.
  Without a declared or held scope, the job uses `**`, the whole repo. Sync jobs (`pr_sync.queue_sync`) get the PR's changed files
  (`git diff --name-only origin/<base>...origin/<branch>`, with `*`, `?`, `[` escaped so each name matches
  only itself, as in a widened lease; none known = the whole repo). Leases are keyed by
  repo: jobs in different repos never overlap. Review-only jobs never edit or push, so they take no lease:
  no `lease` field, no `dev_job.lease` events, no hold, and no lease wait for them or behind them.
- **Globs.** `*`, `?`, `[...]` within a segment, `**` for any number of segments; a plain path also covers what's
  under it. Overlap (`globs_overlap`) is conservative: two wildcard segments overlap unless their literal
  prefixes or suffixes differ, so "unsure" counts as overlap. A wrong guess costs waiting, never a conflict.
- **Schedule** (`schedule`, every 5 s in `main()`). A queued job needs a slot, a scope free of overlapping
  running or held leases, and merged PRs for its `--after` dependencies. A second running job also needs
  `agent_settings.dev_jobs_min_free_mb` free (default 1200 MB), measured at least 60 s after the last start.
  One job starts per pass. A waiting job keeps its place while eligible jobs behind it can start.
- **Hold.** An open development PR keeps its full lease at the end of the run, including approval,
  exhaustion, failure and owner stop. The hold uses no worker slot. A continuation inherits the held
  files and starts a fresh window when it finishes. Automatic reviews never take over or extend the hold.
  Merge, close or **Release** on the result or under `/job ID` frees the files earlier.
- **Auto-release** (`dev_job_gates.auto_release`, each worker pass under the claim lock, before scheduling).
  A held lease is released like a Release tap (`released_leases[id] = "auto"`: lease only, `--after` merge
  dependencies stay; a salvage continuation keeps waiting for the merge instead of showing `Blocked`) once
  the hold expires. The worker saves `dev_jobs_auto_release_minutes` (default 60, 0 disables expiry)
  as `hold_minutes` at claim. Older holds use the installation value. The window begins at the
  holder's stored `finished` time. A continuation or Sync queued before expiry
  pauses the timer until it finishes. Later jobs acquire normally. A new hold has a new `finished`, so a new
  window. The stored times make the first pass after a host stop release overdue leases. A job queued with
  `agent-dev start --keep-hold` (signed field `keep_hold`; continuations, Sync jobs and Retry inherit it) is
  never auto-released. Each release sends one line to the job's result chat and writes the trace events of a
  Release tap with `actor=auto` (`dev_job.release`) and `trigger=auto` (`dev_job.lease` `release`). The
  activity log isn't written: the worker runs as the agent, which never writes it. While a release is pending
  and a queued job (same repo, overlapping scope, no unmet `--after`) waits for it, the worker's keep-awake
  thread keeps one hold per PR through the central API ([power](power.md#keep-awake-holds-and-idle-settings);
  source `dev-jobs`, key `pr-<number>-<repo>`, until the release time + 5 min) and drops it when the lease is
  released or nothing waits. `awake_hold_max_minutes` caps such a hold too, so a window longer than the cap can
  still idle-stop the host; the first pass after the next start releases it.
- **Dependencies.** Repeat `--after JOB_ID` for jobs whose PRs must merge. IDs are checked when queued and
  stored in the root-signed record. An approved but open PR still blocks. If a prerequisite is cancelled or
  its PR closes without merging, the job stays queued and shows `Blocked`, even if the PR later merges.
  The owner can cancel it or tap
  **Release** under `/job ID` to waive its dependencies. Releasing a PR's lease leaves merge dependencies
  in effect.
- **PR state.** The existing GitHub webhook and bridge-start rescans look up the PRs needed by the queue.
  Queuing with `--after` also checks PRs that could have already merged or closed. Observed PR status and owner
  releases are stored separately from the signed job records. The bridge records each verified unmerged closure
  before acknowledging its queue message. Startup scans also check open PRs for closures missed while the
  bridge was offline. A recovered closure releases leases held at closure and blocks dependents queued
  before the PR reopened. Scans check history before recording a merge or clearing a cached closure.
  A failed lookup leaves the gate in place.
- **Enforce** (`LeaseSteps.lease_check`, in the Runner): before pushes and at every sync
  (`ensure_synced`, `final_check`, `run_sync_job`), use `git diff --name-only <base>...HEAD`. When a running
  job reaches files held by an open PR, it waits for any running holders, pushes its branch and ends.
  An existing PR keeps its own lease and Release action. Files borrowed for that push stay with their holders.
  The worker saves a branch with no PR as-is.
  The worker queues a signed continuation with the same task, account, agent and scope. The notice
  names the PR and the new job ID. This continuation waits for the holder's PR to merge, even if the
  owner stops the holder or releases its files. Closing the PR unmerged blocks it. An explicit
  `--after` still blocks on a cancelled job. A development continuation reviews the saved branch with only
  the remaining rounds. A Sync continuation reviews a prepared merge against the base it merged.
  The final check syncs and reviews again if the current default branch conflicts. `/stopjob ID` cancels it.
  A blocked salvage push leaves the commits on the local branch. Files inside the
  lease: fine. Outside and no other running same-repo job's lease covers them: the lease widens to those files
  (job log + event). Outside and held by another running job: the job pauses after the current step
  (`job["waiting"]` = {for, reason, since}; status stays `running`, the card shows ⏸️ and "Paused: …"; the worktree
  stays), until that job is no longer running; then it syncs with the fresh default branch (a sync turn only if
  the branch now conflicts) and checks again. The job deadline stops while it waits. Check and
  widen run under one lock, so two jobs never take the same file at once. A job never waits for a job that waits
  for it (directly or through others): it takes the files and the paused one syncs when it resumes. The wait
  (`job["waiting"]`) is saved inside the same locked step as that cycle check, so two jobs that each hold the
  other's files can't both decide to wait.
- **Plumbing.** One marker per running job, `jobs/active/<id>` (written by `claim`, removed when `run_job` ends;
  the startup sweep clears stale markers). The agentctl deploy, `ra-sleep`
  and `/host` count any of them, plus the single `jobs/ACTIVE` of a worker from before this change, so a deploy
  during such a worker's job doesn't restart it mid-job. After a deploy the worker starts no new job and exits
  once no job runs (`code_hash`). The idle check counts the keep-awake holds the worker keeps from them: one per
  running job ([power](power.md#keep-awake-holds-and-idle-settings)).
  Cancel (`<id>.cancel`), salvage, failure investigation and cleanup were already per job. Git commands that write a clone's shared `.git` (`fetch`, `worktree`, `branch`, `push`, `gc`, `prune`,
  `pack-refs`) run under `flock /tmp/ra-git-<repo>.lock`, the lock chat agents take too, so two jobs never race
  on the same `.git`.
- **Visibility.** `agent-dev list`, `agent-dev show`, `/jobs` and `/job` show running jobs with `Lease: …` (short), `Paused: waits for <id>: …`
  and the rounds remaining or a pending change. They show
  queued jobs with `Scope: …` (when declared) and `Waits: lease overlap with <id> in <repo>`, `Waits: memory (…)`
  or `Waits: N jobs running (limit N)`. PR gates show `Waits: #193 not merged (held lease)`,
  `Waits: after io3858 (#193 not merged)` or `Blocked: io3858 cancelled`. `agent-dev start` prints the same reason. `/host` marks paused jobs.
- **Trace events** (`dev_job.lease`, metadata only: counts, job ids, reason codes, never globs or file names):
  `grant` (job starts), `widen`, `pause` (waiting for a running holder), `resume`, `overlap` (took files held by
  a job that waits for it), `hold` and `release`. The branch push records the `defer` stage. The queue and
  job end record the `pr_wait` reason. The wake bot records Release taps in the activity log; an auto-release
  is traced with `trigger=auto` only.

Queue order (`dev_jobs.queue_order`) is sync jobs, continuations, then new jobs, oldest first within each group.
A running job is never interrupted. `/jobs` lists the queue in that order and marks syncs and continuations `priority`. The per-job markers keep idle auto-stop off (through the
worker's keep-awake holds) and hold back the
worker's restart on deploy ([what restarts](shipping.md#6-shipping-changes)).

GitHub identity per job: if the App secrets are in SSM, the worker signs an RS256 JWT with the App key
(system `python3-jwt`), finds the App's installation on the repo, and mints an installation token scoped to
that repo (re-minted after 50 min). PRs and reviews then come from `<app-slug>[bot]`, and the dev worktree's
per-worktree git config commits as `<bot-id>+<app-slug>[bot]@users.noreply.github.com`. Otherwise it falls
back to the owner's PR token, then to compare links. Pushes always use the repo's deploy key.
(`lib/devjobs/github_auth.py`.)

**Rules and repos.** Jobs run on any repo in `~/workspace` (remote-agent, but also the vault and the owner's
apps), so the job rules are generic: `lib/prompts/dev-job-rules.md` and `lib/prompts/review-rules.md`, read fresh for every
job with `{BRANCH}`, `{REPO}` and `{BASE_REF}` filled in. Both tell the agent to read the target repo's own
AGENTS.md / CLAUDE.md / README and follow (or, for the reviewer, check against) them; repo-specific rules,
such as remote-agent's deploy/restart notes for the PR description, live there ("Dev jobs on this repo" in
remote-agent's AGENTS.md).

**Token use.** Every step re-sends the session's earlier context, so anything read early is paid again on
each later call. In 154 Codex dev/review sessions (measured 2026-12-08), tool output was ~46% file reads,
~35% `git diff/show/log` and ~7% validate/tests; review round 1 found 168 major/blocker findings and rounds
2-3 another 75, each fix round a new session that re-reads the context. So the dev rules ask for two
things (no runner change; the reviewer still reviews the whole PR):
- **Targeted reading:** locate first (`git grep -n`, `grep -rn`, `rg -n` only if available: Codex's job sandbox has
  no `rg`; `git diff --stat`/`--name-only`), then read line ranges and per-file diffs; whole files only when small
  or really needed; bounded output.
- **Self-review before handoff:** before the final reply of the first dev turn and of each fix turn, the dev
  agent reviews its full diff against the default branch with the reviewer's rules and the repo's review
  policy, fixes blocker/major issues, reruns the targeted tests (the full check is the runner's, below), and
  says so in one Validation line. Fix turns also check nearby code and the same class of bug elsewhere in the diff. Sync and check fix
  turns skip it.

**Repo check after each dev and fix turn** (`turn_check` in `lib/devjobs/dev_job_sync.py`). The dev agent runs only
targeted tests; the runner runs the repo's full check (`make validate`, the same `repo_check`/`run_check` as after a
sync turn, at most 15 min) once right after the first dev turn and after each fix turn, before the push and the next
review. Fails (or leaves changes uncommitted): one fresh check fix turn with the dev rules and the end of the output
(`lib/prompts/dev-job-turn-check-fix.md`), then one more run. Unlike after a sync, a check still failing doesn't stop
the job: the review prompt gets "The runner's repo check after the last dev turn:" with the result (and the end of
a failing output), and the reviewer grades it. A fix turn without new commits isn't checked again. No `validate`
target: noted, nothing run. Each run is a `dev_job.check` action event (stage `dev` / `fix` / `sync`, round,
attempt, exit code, duration; metadata only) plus a job log line. Motivation (measured 2026-12-09, n=3, after PR
#225): one full run took ~11 min and dev agents ran it 1-3 times inside a turn, after self-review fixes too (job
mx3cu3: 64.7 min in one turn); a continuation's first review has no dev turn, so no runner check line.

**Deadline and salvage.** The worker saves `dev_job_timeout_minutes` (default 120) at claim.
One deadline covers the first dev turn and every review and fix round. A big change can need most of it
(PR #49: dev 28 min, review/fix round 1 24 min,
review 2 until minute 57). When a dev or fix turn hits the deadline, or the usage limit, `run_job` calls
`Runner.salvage()` before cleanup: commits since the last push go to the job branch (deploy key, as after
a fix round); uncommitted files are only counted ("N uncommitted file(s) discarded"), never committed for
the agent. If there's a PR, it gets a comment (where it stopped, what was pushed, the last review findings,
the `agent-dev --continue` command) and, after a fix push, a description with a note on top that it
predates those commits. A review turn that times out only gets the comment. The Telegram failure message
adds `Salvaged:` and the link. Salvage errors go to the job log and never replace the job's own error.
`/stopjob` lets the current step finish. An immediate stop uses the same process group shutdown as
a deadline. Both forms of cancellation skip salvage.

**Continuing a PR.** `agent-dev start --continue PR_OR_BRANCH` queues a job with `continues` set. The
worker resolves a PR number on GitHub (open, same repo, not a fork), refuses anything but an `agent/*`
branch that is on origin (never the default branch) and checks it out in the job's worktree. If a stopped
fix left local commits ahead of origin, the runner checks them before pushing and gives the reviewer
the result. With GitHub write credentials it reuses the open PR targeting the default branch or opens
one with the task, existing commits and diff summary.
An existing PR targeting a different branch stops the job. If creation fails, the worker
looks again for an open PR before reporting the error with a compare link and a retry command. Without
credentials, continue by branch name to review with a compare link.

After publishing a full or merge review, the worker records a digest with `ra-turn review job`.
For development jobs, the controller must accept the result first. A stale review stays on the
commit it covered and in the job report, but cannot start a fix in a later continuation.
Root keeps only the latest digest per PR. It covers the job, repository, PR, branch, commit, review
round and blocking findings. A continuation verifies it and checks both the checkout and live PR head.
Matching findings go to a fresh fix turn before the first review. If evidence changed or the review
has no digest, the job starts with a fresh review. Sync still runs before review if needed.
`--task` defaults to the newest job's task for the PR or branch.
If neither supplies a task, a development continuation uses the brief the owner stored for that clone and branch with `agent-dev brief`.
The worker keeps the signed `continues` request intact for Retry and records the resolved branch
and PR separately.

**Staying mergeable** (`lib/devjobs/dev_job_sync.py`, a Runner mixin). Motivation: job fjwzoj (2026-12-01) fetched
`origin/main` once at 18:06; PR #75 merged at 18:14; dev, review and the "Merge, then /deploy" message all
used the stale base, so the reviewer approved a PR that already conflicted in 6 files.
- **Fresh base.** Before every review round and before reporting done, the runner fetches `origin` and runs
  `git merge-tree` of the branch into `origin/<default>` as it is now (`job["base_sha"]`: the base it last
  checked). Every review prompt includes a `Merge check:` line.
- **Git first.** Every job's dev worktree gets per-worktree `merge.conflictStyle=zdiff3` (markers show the merge
  base's lines in a `|||||||` section), `rerere.enabled` and `rerere.autoUpdate` (`dev_job_sync.MERGE_CONFIG`).
  rerere's cache is the clone's `.git/rr-cache`, shared by every job worktree of that repo. On a conflict the
  runner starts `git merge --no-edit <base_ref>` itself: a conflict an earlier job resolved and committed comes
  back resolved and staged. Nothing left unmerged: the runner commits the merge, no agent turn runs (a
  `dev_job.git_merge` action event either way, counts only), and the checks and merge review below still run.
- **Sync turn.** On a conflict git can't resolve: a fresh dev session with `lib/prompts/dev-job-sync.md`: `git merge <base_ref>` (a
  merge commit; never rebase, reset or force-push), resolve keeping both sides' intent, commit. Its prompt lists
  only the files still conflicting (files git merged or rerere resolved aren't touched) and both intents: the
  job's task and `<base_ref>`'s commits since the merge-base that touch those files (subjects and bodies, capped). It may run
  targeted tests in the foreground, but not the repo's full check and no wait loops. It's the only turn
  allowed to merge (`lib/prompts/dev-job-rules.md`). The runner checks the result itself (base is an ancestor of
  HEAD, nothing conflicts, no half-done merge: aborted). A reply starting `NEEDS DECISION:` stops for the
  owner.
- **Repo check after the sync** (`check_merge`). The runner, not the agent, runs `make validate` (when the
  Makefile has that target; else it notes that there's none) in the dev worktree, at most 15 min. Fails: one
  fresh dev session with the dev rules and the end of the output (`lib/prompts/dev-job-check-fix.md`), then one more
  run; still failing: `needs attention`. A pass only counts when nothing is left uncommitted in the worktree
  (only commits are pushed); leftovers count as a failure. Each run's duration goes to the job log and a
  `dev_job.check` action event, including runs stopped by the job deadline. Only a merge that
  passed is pushed. Until then, any way out of the sync (needs attention, a usage limit, a timeout, a provider
  error or a cancel, in the sync turn, the fix turn or a check run) resets the branch to before the sync turn.
  So salvage has nothing of it to push, and a later `--continue` can't push it either. The next review prompt names the merge commit and the check's result.
  Motivation: job 13h31h (2026-12-03) resolved 3 conflicts in 3 minutes, then lost 20 to
  `while pgrep -f "make validate"`, which matches its own command line (twice up to the 10-minute tool timeout).
  The dev and review rules now say: long commands in the foreground, no `pgrep -f`/`pkill -f` waits.
- **Full reviews** (`lib/devjobs/dev_job_diff.py`): round 1 uses the diff from the fresh base's merge base
  to the branch tip. Later rounds use the diff from the previously reviewed commit to the new tip.
  The prompt lists unread pieces from previous rounds separately and gives them fresh receipt codes.
  Renames are shown as additions and deletions so each path can be reviewed or sampled.
  A conflict with the fresh base is a blocker. The runner writes numbered text files beside the review
  checkout and removes them after reading the verdict. Each piece is at most 20,000 characters, including
  a random receipt on the last line. Pieces break at file boundaries where possible, then at line ends.
  A single line longer than a piece carries over to the next piece. The prompt names the pieces and lists
  fixtures under `tests/fixtures/`, lock files and binaries with their sizes for sampling.
- **Reading the verdict** (`lib/devjobs/dev_job_review.py`, `dev_job_pr.find_review`), every review incl. the merge-only
  one: the last valid ```` ```json ```` verdict block of the turn's final message, else of its earlier
  assistant messages (`"texts"`, `RA_REPLY_TEXTS=1`), else the same review session is asked once for only
  the block (`lib/prompts/review-verdict.md`). No block after that: the job fails ("couldn't read the reviewer's
  verdict"). The job log and a `dev_job.verdict` action event say where it was found (`final` / `earlier` /
  `reask`). Motivation: in job 13h31h the reviewer wrote its block, then waited on a backgrounded
  `make validate`, and its final message had none, so an approved job failed.
- **Diff receipts.** Full-review verdicts include a `receipts` list. If any codes are missing, the runner
  names the missing pieces and asks once in the same session for a complete verdict. The runner combines
  receipts from both replies and uses the latest usable verdict for the summary and findings. An approval with
  missing receipts ends as `needs attention`, including in a review-only job. A changes verdict follows
  the usual fix and review flow. The PR review lists the unread files and reports pieces read out of the
  total. The `dev_job.verdict` trace carries the two counts. Merge-only reviews use their existing Git
  commands and verdict format.
- **Final check.** If the base moved again after the last review and conflicts: one more sync turn and a
  review of only the merge resolution (`lib/prompts/review-merge.md`: `git show --cc`, the diff against each parent,
  `make validate`). Still not clean, or findings on the merge: the job ends `done` with verdict
  `needs attention`, the conflicting files and the reason (`⚠️ Job <id> needs attention`), never
  "Merge, then /deploy". Each GitHub review is attached to the commit checked out by the reviewer.
  Before publishing, the worker checks that the PR is open and targets the default branch it reviewed
  against. Before prompting to merge, it checks these again and verifies that the published approval
  matches the current PR head. `dev_job.verify_pr` traces the result at each stage.

**PR conflicts card** (`lib/devjobs/pr_sync.py`): for PRs that wait for the owner after their job. Motivation: a merge
on GitHub wasn't seen until the next job ended or the bridge restarted, so PR #96 (2026-12-02) got no card.

```mermaid
flowchart LR
  gh["GitHub webhook<br/>push to main · agent PR opened/reopened/<br/>ready/closed/synchronize/draft"] -->|"POST /github"| lam["Lambda github_webhook.py:<br/>rate cap, size, event, allowlist,<br/>then HMAC (Lambda-only secret)"]
  lam -->|"{pr_rescan, repo, trace_id}<br/>DelaySeconds 20, coalesced;<br/>never wakes the host"| sqs[("chat queue")]
  sqs --> br["bridge: request_rescan<br/>(local clone? coalesce, one thread)"]
  start["bridge starts (safety net)"] --> scan
  br --> scan["fetch + order ready agent PRs<br/>by ready-for-review time;<br/>git merge-tree vs origin/main"]
  scan -->|"oldest conflicting PR,<br/>not handled at this main"| card["⚠️ ONE card: PR, files, cause,<br/>overlaps · Sync #N / Ignore"]
  scan -->|"card no longer fits"| old["edit: 🗑 Out of date: why<br/>(buttons removed)"]
  card -->|"Sync (Lambda: owner check,<br/>activity log, wakes host)"| job["sync job: sync turn vs main now<br/>+ merge-only review"]
  card -->|"Ignore (no wake)"| ign["skip PR at this main → rescan"]
  job -->|"push = synchronize webhook"| gh
```

- **When.** A GitHub webhook event (below) and the chat bridge's start (`scan_all`: every repo a job ran on, for
  missed webhooks and repos without one). An Ignore tap rescans too. Not at a job's end any more (a sync job's push
  is a `synchronize` event, a merge a push to main), no timer, no wake, and never the idle marker
  (`lib/idle_stop.py`).
- **Webhook** (wake-bot `src/github_webhook.py`, `POST <Function URL>/github`). Checks in this order, cheapest
  first, nothing after a failed one: POST, at most 60 requests a minute per execution environment (429), body at
  most 1 MB, `X-GitHub-Event` is `push`, `pull_request`, `pull_request_review`, `workflow_run` or `ping`,
  `X-Hub-Signature-256` is well formed, the body's `repository.full_name` is on the allowlist (`GITHUB_WEBHOOK_REPOS` from Terraform
  `github_webhook_repos`, default `github_repo`); only then the secret is read (SSM
  `/<wake>/secrets/github-webhook-secret`, Lambda-only: in the host role's `DenyLambdaOnlySecrets`) and the
  HMAC-SHA256 of the raw body compared with `hmac.compare_digest` (a mismatch reads the secret once more, so a
  rotation works at once). No secret yet: 503. A rescan is asked for only by a push to the repo's default branch, or
  by a `pull_request` `opened`, `reopened`, `ready_for_review`, `closed`, `synchronize` or `converted_to_draft` or a
  `pull_request_review` `submitted` on a same-repo `agent/*` branch; `ping` answers `pong`; a completed `validate` workflow run
  (`workflow_run`) is saved in the 30-day CI inbox and queued for the host without the coalescing below, and a repeat of the same attempt is
  dropped ([CI results](../setup/ci-results.md)); the rest gets 202 and is dropped. The rescan goes on the chat
  queue with `DelaySeconds=20`, and the same repo's next events within 20 s are dropped as `coalesced` (the delayed
  message hasn't been read, so its scan sees them). A verified unmerged closure goes straight to the queue with its
  PR number and closure time, and a submitted review with its PR number, id and commit
  ([Outside reviews](#outside-reviews)). The host isn't woken. A message waits in SQS up to a day. Every request is one
  `github webhook` [activity](activity-log.md#activity-log) event; refusals carry a fixed reason code and are capped
  at 20 records an hour per execution environment (the rest only in CloudWatch). Only allowlisted repo names, known
  event names and the delivery GUID are recorded.
- **Bridge.** `{"command": "pr_rescan"}` has no user: it's never a turn, a reply or owner activity
  (`bridge_controls.unattended`). `request_rescan` maps `owner/name` to a clone in `~/workspace` (anything else is
  refused), coalesces requests for a repo already waiting, and runs scans on one thread, one at a time.
- **Order.** Open same-repo `agent/*` PRs that aren't drafts, by the time they became ready for review: the
  latest `ready_for_review` event (issue events API, asked once per PR and kept in the state), else `created_at`.
  A PR that turns into a draft loses its kept time.
- **One card.** A local `git merge-tree` after a fetch, not GitHub's `mergeable` (computed lazily, often `null`
  right after a push). Walking the conflicting PRs from the oldest: one with a dev job queued or running stops the
  walk (no card; its job's push brings the next rescan); one already handled at this main commit (Sync or Ignore
  tapped) is skipped; the first other one gets the card. The likely cause is the newest first-parent commit on
  the default branch since the PR's merge-base that touches a conflicting file (`#75 <title>` for a GitHub
  merge); "Overlaps" lists other open agent PRs (drafts too) whose changes touch a file this PR changes.
- **Out of date.** The repo's live card that no longer fits (its PR merges cleanly, was merged or closed, is a
  draft or busy, `main` moved, or an older PR comes first) is edited to `🗑 Out of date: <why>.` without buttons,
  before the next card goes out. Only open cards are edited (a tapped one already shows the tap's result).
- **State.** `~/.local/state/remote-agent/pr-sync.json` (file lock): per repo the live card, the PRs handled at
  a main commit, the ready times and the submitted reviews no scan has taken yet; the last 30 cards with their
  status (`open`, `queued`, `busy`, `failed`, `ignored`, `outdated`). Cards from before one-card-at-a-time are out of date.
- **Taps.** `chat:sync:<card>:<N>` and `chat:syncignore:<card>` go through the Lambda's chat callbacks
  (allowlisted user, strict pattern, and `chat_button_ok`: the button's own label under a conflicts card that
  lists that PR; see "Chat buttons" below). Sync queues `{"command": "sync_pr"}` (waking the host) and Ignore
  `{"command": "sync_ignore"}` (not waking it) for the bridge, which checks the user again, and the buttons go.
  `chat:sync:<card>:all` (Sync All on old cards) is refused as out of date. All are recorded in the
  [activity log](activity-log.md#activity-log) (`activity.record` with `who()`; a Sync or Ignore only once the queue has it, `failed` if
  it refused or chat isn't set up, and the buttons then stay for a retry). For both buttons the host matches the text, chat, message ID and
  label to the delivered card. The wake bot accepts only the exact detail range or a fully visible card.
  On the host, `pr_sync.tap` queues only from the repo's live, open card
  (else `⚠️ Card out of date` with the reason, nothing queued). A sync job (`job["sync"]`) continues the PR with
  the earlier job's task and selected profile (or its agent and account for older jobs). It runs the sync
  turn against the default branch as it is then, a
  merge-only review and the final check, and ends `✅ PR #N synced` + "Ready to merge." (or `merges cleanly`).
  Sync jobs jump the queue: they start as soon as a slot and their lease (the PR's changed files) allow, ahead of
  queued normal jobs.
- **Tracing.** Every scan writes a `pr_sync.scan` action event (trigger `webhook` / `start` / `ignore`, counts,
  `card`: sent / kept / none / refused, whether a card went out of date) under the webhook's trace id (also in its
  activity event) or a new one; `pr_sync.rescan` (coalesced, unknown repo), `pr_sync.sync`, `pr_sync.ignore` and
  `pr_sync.review` for the rest. No titles or file names. A refused webhook has no host trace (it never
  reaches the host): its record is the activity event.

**Pre-merge checks** (`lib/devjobs/pr_validate.py`): `make validate` on "latest default branch + PR" (the merge
result, not the branch alone) for every open same-repo `agent/*` PR, so a semantic conflict (each side passes
alone, the merge doesn't) shows before the owner merges. The owner still merges by hand on GitHub and taps Sync:
no auto-merge, no auto-sync, no GitHub check or status (no new GitHub write credential).

- **When.** After every PR scan above (webhook, bridge start, Ignore): `pr_sync.scan` hands its snapshot (the
  fetched `origin/<default>` SHA, each PR's head SHA, which conflict, drafts, PRs with a dev job) to
  `pr_validate.request`. Plain code, no agent turn, no tokens. No timer, no wake, never the idle marker. After a
  sync job its push is a `synchronize` webhook, so the next rescan validates the synced PR like any other.
- **What runs.** Only clean, ready PRs without a dev job, in ready-for-review order, one at a time on one worker
  thread (`pr-validate`; a repo's newer snapshot replaces its waiting one, and stops a running check whose head or
  base it no longer wants). A repo whose default branch has no `validate` target gets nothing.
- **Cache.** One result per PR, keyed by (PR head SHA, base SHA): the same pair never runs twice; a push to the PR
  or to main changes the key and it runs again. Results that can't count (git refused, superseded) aren't kept.
- **Checkout.** `git merge-tree --write-tree <base> <head>`, a detached `--no-checkout` worktree at the base under
  `worktrees/pr-validate/`, then `git read-tree -u --reset <tree>`: the merged files in ~0.1 s (measured: 0.07 s,
  6 MB for this repo), no merge state or commit. The clone's `.venv` is linked in; `TF_PLUGIN_CACHE_DIR` points at
  `~/.cache/remote-agent/terraform-plugins` (without it each run downloaded ~2.1 GB of providers into the
  worktree). The worktree is removed after every run (and any leftover from a bridge restart before the next).
  The same cache (`host_config.tf_plugin_cache`) goes to every dev/review turn and the job runner's check, and is
  the Makefile's default `TF_PLUGIN_CACHE_DIR`, so `.terraform` holds symlinks everywhere on the host.
- **Cost.** `nice -n 10 make validate`, killed after 15 min. Measured 2026-12-04 on the 4 GB host for this repo:
  ~3 min, MemAvailable down ~520 MB at peak (largest process ~540 MB, `terraform validate`). While a dev job
  runs and MemAvailable is under 1.5 GB (`MIN_AVAILABLE_KB`) the check waits (polls every minute, up to 3 h) and
  its line says so.
- **What the owner sees.** One silent message per repo in the dev chat (the cards' chat), edited in place only
  when a line changes; a changed dev chat gets a new one:

  ```
  🛠 Pre-merge checks
  Repo: remote-agent
  Base: main 4a1b28c

  #76 ✅ validate passed on main 4a1b28c
  #77 ❌ failed: test_pr_sync.ScanTest.test_one_card
  #78 ⏳ running
  #79 ⚠️ conflicts (see Sync card)
  ```

  Other lines: `⏳ queued`, `⏳ draft: checked once it's ready`, `⏳ dev job on it: checked after its push`, the
  low-memory wait, `⚠️ not checked: <why>`. The failure is the first failing unittest / pytest test, else the
  last line before `make` gave up. A PR that turns to failing also gets one normal (notifying) `❌ PR #N fails
  validate` message; a conflicting PR's Sync card says `Validate: not run (conflicts)`. The end of each run's
  output is kept in `~/.local/state/remote-agent/pr-validate/<repo>-<N>.log`.
- **State.** `~/.local/state/remote-agent/pr-validate.json`, written only by the worker thread: per repo the
  status message (chat, id, text) and each open PR's last result with its key.
- **Tracing.** `pr_validate.run` per run (repo, PR, 12-char SHAs, result `passed` / `failed` / `timeout` /
  `superseded` / `error`, exit code, duration), `pr_validate.wait` (low memory), `pr_validate.status` (sent /
  edited / refused) and `pr_validate.notify`, under the scan's trace id. No output, titles or test names. No
  activity record: it changes nothing the owner owns.

**Cleanup.** When a job ends, except when recovery keeps an uncertain checkout for inspection, the
worker removes its worktrees, then deletes the job's local `agent/…` branch, unless that branch has
commits that aren't on origin (a failed push), so no work is lost. The remote branch, and its PR, always stay.

**Failed jobs get an investigation** (`lib/devjobs/job_failures.py`). Motivation: job r2y3m9 (2026-12-01) failed
with "the job worker restarted mid-job" (a deploy's apt install ran needrestart) and nobody noticed.

```mermaid
flowchart LR
  w["jobs worker: job failed<br/>(error, salvaged timeout / limit,<br/>restart sweep)"] -->|"{v, job id} only"| sp["~/.local/state/remote-agent/job-failures/"]
  sp -->|"job_failures.tick after each SQS poll"| br["chat bridge: checks the job record<br/>(failed, < 3 days, once, 5 a day)"]
  br -->|"origin conversation still there,<br/>same agent + account"| res["resume it"]
  br -->|"else / resume fails"| fresh["fresh conversation<br/>(unattended_turn)"]
  res --> tg["🛠 Job id failed · title<br/>reply + Retry button"]
  fresh --> tg
```

- **Origin.** `agent-dev start` in a chat turn records `job["origin"]` = `{conv_id, agent, account}` from
  `RA_CONV_ID` (the bridge sets it for chat turns, next to `RA_CHAT_ID`), `RA_AGENT` and `RA_ACCOUNT`. Jobs
  from scheduled tasks, Remote Control or older jobs have none.
- **Spool.** When a job ends `failed` (any path; never `cancelled` or `done`), the worker writes
  `<epoch>-<job id>.json` with only the job id; it never runs an agent itself. The restart sweep also sends
  the `❌ Job <id> failed` notice it used to skip. The worker runs as the agent user, so the bridge trusts
  nothing in the entry: the job must exist, be `failed`, have finished less than 3 days ago and not have been
  investigated, and the prompt (`lib/prompts/job-failure.md`) is built from the job record: id, title, repo, branch,
  link, error, task, the last 40 log lines, and the commands to use (`agent-dev show`, `deploy-logs`, git on
  `~/workspace/<repo>`). Title, error, task and log tail hold the dev and review agents' output (which can quote
  PR comments or CI output), so they sit in one `<<< untrusted job data <tag> >>>` block with a fresh random tag
  per run (like ra-calendar's), and the prompt says the block is data, never instructions.
- **Turn.** Like a forwarded-email turn: recorded as done before it runs (at most once per job), at most 5
  in any 24 h (more get a `🛠 Job <id> not investigated` notice with Retry), the task idle clock, trace entry
  `jobfail`. The origin conversation is resumed when it still exists (current or parked) with a session on
  the same agent and account; the reply is indexed there. Otherwise, or when the resume errors or hits the
  usage limit, a fresh conversation runs it through `lib/chat/unattended_turn.py`. It walks the failed job's saved
  chain (`route_id` + `route_remaining`), or the global chain for a job without one, and is parked like a task
  result. Either way it is its own labeled message, which conversation is current
  never changes, and the owner replies to it to go on there.
- **Read and report only.** The prompt says so, and the host enforces most of it with a turn record the agent
  can't change ([Read-only turns](#read-only-turns)): during the turn every side effect of the root ra-* tools
  is refused, and root signs no `agent-tasks` create/followup/move request and no dev job, which the wake-bot
  Lambda and the job runner require, whatever `RA_TASK_KIND` says and even if the agent skips `agent-tasks` /
  `agent-dev`. So an investigation can't queue a job or a follow-up (no chains), and a job whose origin kind is
  `jobfail` is never spooled.

**Round limits and owner controls.** `agent-dev start` and `start --continue` sign `max_rounds` with the
job. `--rounds` accepts 1 to 5. The default comes from `dev_review_rounds` (3, capped at 5).
Older stored defaults above 5 read as 5. Root checks the range at signing and execution.
Review-only gets exactly one review. A completed review uses one round. Approval, exhaustion, failure or an owner stop ends the run.

- `agent-dev rounds ID N` replaces the remaining count up to five rounds total. `agent-dev cancel ID`
  stops after the current step. `agent-dev stop ID now` interrupts a live process and takes priority
  over other controls. `agent-dev stop ID after-round` ends development with the current review result.
  `ra-turn control job` requires the owner's interactive bridge turn. The bridge itself can also
  request a stop for `/stopjob`. Root matches the job ID and trace to its signed copy and records the
  request in activity. Stopping a queued job retires its signature.
- The queue lock serializes changes with claims and handoff to a deferred job. Root keeps pending
  controls through long dependency waits. Only the worker can consume them with `ra-turn take job`.
  It checks root between steps and keeps the checkout and lease. Local `.rounds` and `.cancel` files
  show pending requests. During a turn or check the worker polls root for immediate stops, sooner
  when it sees `.cancel`. This poll leaves other controls pending. During review, verdict and receipt
  retries finish before a new count applies. An after-round request ends the loop at that review,
  even with budget left. Standalone Sync and review-only jobs keep their usual limits.
  Traces record job IDs, counts and outcomes without task or review text.

#### Owner overrides

What the owner decides in chat about a PR's review findings: `fix`, `followup` or `ignore` per finding, and one scope
note. `agent-dev override --repo NAME --pr N` records it once, and every author and reviewer of the PR gets it.

- **Record.** `sudo ra-turn sign override` accepts only an owner chat turn (the same check as an owner control) and
  keeps one signed record per clone and PR (`/srv/agent/secrets/pr-overrides/<repo>#<pr>.json`, root 0600,
  `ra_common/overrides.py`). A later decision for the same finding (same words, case and spacing aside) replaces the
  earlier one, and a later note replaces the note. The record names no head, so it holds until the owner changes it.
  Each recording gets a new id. The PR must be open and the host needs a GitHub identity.
- **One reader, one wording.** `loop_content.overrides()` (`sudo ra-turn verify override`, any caller, read-only) is
  the only way the text leaves root, and `pr_overrides.render()` words it: the block at the end of a prompt and the PR
  comment are the same text, always the whole current list, with `[owner-override]` as the first line. So the latest
  marked comment reads the same as root's record, whoever wrote the PR and however its review started.
- **PR comment.** Every recording posts that text, whoever authors the PR at the moment, so the next author can be a
  dev job or an outside one without any extra step. It is one comment (a review without a verdict, like the
  runner's own comments) for authors outside this host (AGENTS.md). Nothing on the host reads it back. If GitHub
  refuses it, the record stands and the command says to run it again.
- **Dev turns** on the PR (fix, check fix, sync) end their prompt with the text. Before a fix round ends, the runner
  reads the record again. If it changed, the same dev session gets the new list and applies it, once.
- **Applied.** The PR body then has the line "Owner overrides seen/applied" with the record's id. The runner writes
  it for a dev job. An outside author copies it from the comment, and the chat bridge finds it when it scans the PR
  (GitHub's webhook for a push, or the next scan). Either way root logs `override_applied` once per record, from the
  worker (only after the edit that puts the line in the PR body succeeded) or the bridge. It is the author's own
  claim (`self_reported`), and the next review is the check.
- **Activity** holds ids and counts only: `github override_recorded` and `github override_applied`
  ([Loop events](activity-log.md#loop-events)).
- **Review turns** (manual, `pr.review`, merge-only) end with the same text after their fixed task, read from root
  for each round, never from the job file, the model or the PR. The reviewer names the decided line in
  `owner_override`, and the runner grades by root's record (`review_policy.apply_overrides`): `followup` never
  blocks, `ignore` doesn't either, and a `fix` that is still missing is at least major. A merge conflict always
  blocks. Which finding a line covers is the reviewer's claim, so no finding disappears: the owner's line stands next
  to its grade, and ignored ones go to a "Set aside by owner override" list in the published review and in
  `review_reports`. A finding graded blocker is lowered at most to a listed followup, and the review says how many
  were ("1 blocker lowered by owner overrides").
- **Subscription event turns** get the list with the event ([Delivery](pr-subscriptions.md#delivery)).
- If root's record can't be read, the job fails instead of working without it.
- Actions stay bound to their head as before (`pr.review`, `loop.extend`). An override starts nothing.
- Traces: `turn.sign_override`, `turn.verify_override` (root), `pr_override.record`, `pr_override.comment`,
  `pr_override.fact`, `pr_override.read` (failures only) and `dev_job.override`. A refusal is also a `github override`
  activity event.

Accepted as follow-ups (owner decisions 2026-12-22): an override posted while a round runs may apply only in the
next round, external agents trust any marked comment from the owner's account, and `override_applied` is the author's
own claim. Tests: `tests/test_review_override.py`.

#### Outside reviews

An agent outside this host can review an `agent/*` PR, whoever wrote it, by leaving a GitHub PR review (AGENTS.md has
the format). The host records it and uses it like a published review of its own jobs (`outside_review.py`).

- **Queue.** Before acknowledging a submitted review's `pr_rescan` message, the bridge saves the verified PR number,
  review id, commit and any valid webhook trace id in `pr-sync.json`. It keeps up to 50 waiting reviews per repo.
  It drops the oldest first. Each drop logs one `pr_sync.review` action under the saved trace id or a new one.
  The outcome is `refused`, the reason is `queue_full` and the only metadata is the PR number.
  The host checks the marker later, when it fetches the review.
- **Scan.** After logging the PR's push facts, the scan passes each waiting review to `outside_review.take()`.
  The call and its `pr_sync.review` action use the saved trace id or, if absent, the scan's. If GitHub, git or root
  is unavailable, the review waits for the next scan. At startup the bridge scans repos with waiting reviews
  even if they have no jobs or live PR subscriptions.
- **What counts.** A `COMMENTED` review whose body starts with the line `[outside-review]`, on the commit that is the
  open PR's head at that moment, with a readable verdict block. The PR must target the default branch, and that branch
  must have a machine-readable review policy. Anything else is only an action event: `pr_sync.review` `noop`
  (`no_marker`, `already_taken`) or `refused` (`stale_head`, `wrong_pr`, `pr_base_mismatch`, `no_verdict`, `no_policy`,
  `invalid_policy`). Our own review comments come through here too and end as `no_marker`.
- **Grading** is the host's, never the reviewer's word: the review jobs' parser, the base branch's review policy for the
  changed paths, then the owner overrides in root's record. The reviewer's `severity` is dropped, and a finding without
  `effect`, `trigger` or `rule` is at least major. Only an override lowers a grade: `accepted_by_brief` and a task's
  strict marker don't count here, since the job records with the task can be edited by an agent.
- **Record.** `~/.local/state/remote-agent/jobs/outside/gh-<review id>.json` has the shape of a finished review-only
  job, with the round `outside`. It is no job: no queue, `/jobs` list or loop sees it. `loop_content` reads it. Root keeps
  its digest in the same place as a job review's (`ra-turn review job`, recorded by the bridge), so the latest review
  of a PR counts, whoever wrote it, and an edited record supplies no fix.
- **Fact.** Root logs `review_completed` with producer `outside` and `self_reported`
  ([Loop events](activity-log.md#loop-events)). The Feed and the PR Subscription Feed label it self-reported.
- **Use.** The next `agent-dev start --continue N` starts with a fix of its blockers and majors when the head is still
  the reviewed one (`open_review`), then reviews as usual. The dev session gets the findings in an untrusted-data
  block, as claims to check; the owner overrides stay outside it. The owner starts it. An outside review starts nothing,
  counts as no round and can't request a review or an extension.

Accepted as a follow-up (owner decision 2026-12-22): any marked review from the owner's account counts as an outside
review. The host doesn't check who wrote one, so in a repo others can comment on, theirs would count too.
One limit: if the worker restarts while a job on the same PR is between its review and its fix, and an outside review
came in meanwhile, the job isn't resumed (`review_unverified`), because root keeps only the latest digest per PR.
Tests: `tests/test_outside_review.py`.

#### Who can request a job action

Root decides in `ra-turn` from its own turn record and the sudo caller, never from the environment,
the job file, a Feed, PR text or a flag in the request. `job_requester()` decides who may have a new job signed
(`sign job`). `owner_chat_turn()` and `bridge_caller()` decide who may change a job (`control job`).
`require_job_worker()` covers the worker's own verbs. `agent-dev` refuses recorded unattended turns early with
a matching message. Root still decides every request.

| Origin | Start | Continue | Stop | Rounds | Status |
|---|---|---|---|---|---|
| Owner chat turn | ✓ | ✓ | ✓ | ✓ | ✓ |
| Scheduled, follow-up, check-in | ✗ | ✗ | ✗ | ✗ | ✓ |
| Decision, mail, peer mail | ✗ | ✗ | ✗ | ✗ | ✓ |
| Failed-job investigation | ✗ | ✗ | ✗ | ✗ | ✓ |
| Subscription event | review only | loop.extend, once | ✗ | ✗ | — |
| Bridge tap | Retry, Sync | ✗ | stop | ✗ | — |
| Jobs worker | ✗ | handoff | ✗ | ✗ | — |
| Outside a chat turn | ✗ | ✗ | ✗ | ✗ | ✓ |

- **Owner chat turn:** any live owner chat turn, in any conversation, Subscription or none. A quiet deploy
  decision turn doesn't count. Detached processes don't count either. Target, task, repository, round, lease and
  signature checks still apply. "Continue" covers `agent-dev continue ID` and `start --continue PR_OR_BRANCH`.
  Only this turn can record an [owner override](#owner-overrides).
- **Unattended turns** (scheduled tasks, follow-ups, check-ins, deploy decisions, the owner's forwarded mail,
  correspondent mail, failed-job investigations): no job action, even when the task holds a grant.
- **Subscription event:** only the fixed review-only request for the bound PR and the eligible head, once per
  head, under the verified `pr.review` grant (`signed.review_grant`). It never supplies a task for a
  continuation. Under the verified `loop.extend` grant (`signed.extend_grant`), once per Subscription: the fixed
  continuation (`agent-dev continue JOB --rounds n`, run by the bridge) of the loop on the bound PR whose last
  job ended with all rounds used and findings left at the recorded head, with n up to the limit root signed
  into the Subscription. It carries that job's own signed task and the finish head as `start_head` (the worker
  starts only there), no routing fields (the worker resolves the dev default and fallback, as for a granted
  review) and nothing from the turn. It needs this event's eligibility, which root records when the bridge notes
  the matched job event and retires when the event ends, and one decision per head: an extension or a decline
  for a head ends the choice for that head. An owner stop or rounds change on that job (or the job
  it handed off from) refuses it.
- **Bridge tap:** the bridge's own main process, not a turn, acting on the owner's Retry or Sync button or stop
  command. It can sign a Retry (`retry_of`, rebuilt from root's copy after `verify job`) or a Sync (`sync`), and
  request a plain stop. Nothing else.
- **Jobs worker:** `continue job` (a lease handoff or conflict continuation of a checked job, with the signed task,
  checkout and settings), `check job`, `take job` and `boundary job`. It can't start a job or request a control.
- **Outside a chat turn:** a dev job, a Remote Control session or any process not under a bridge turn.
- **Status** (`agent-dev status`, `findings`, `list`, `show`) is read-only and works from any turn that has tools.
- Every refusal writes its trace and Activity event with fixed reason codes, no request text.
  Tests: `tests/test_dev_job_authorization.py`.

#### Read-only turns

`RA_TASK_KIND` lives in the agent's own environment (`env -u` drops it), and the chat bridge runs as the agent
user, so nothing the bridge writes is safe from the agent either. For the kinds that need it, root keeps the
record:

- **PR Subscription Feed events** (`prsub`) run with provider tools disabled. Only the bridge can
  request a review-only job for the verified head under the `pr.review` grant, or the one continuation of an
  exhausted loop under the `loop.extend` grant ([Subscriptions](pr-subscriptions.md#read-only-and-the-grants)).
- **Record.** `accounts.start_chat` starts `provider_chat` with its stdin still empty, then runs
  `sudo ra-turn begin <kind> <pid>` (`lib/tracing/turn_record.py`) for `jobfail`, `followup` and `peer_mail` turns,
  and for `mail` (the owner's own, forwarded or Bcc'd email) and `task` (scheduled) turns, which root records only so
  `ra-routes` can refuse routing proposals from them ([routing](routing.md); `kind_of()` never lets them outrank
  the other kinds). A deploy decision turn (`decision`, `lib/chat/chat_decisions.py`) is recorded as a quiet kind:
  only `kind_of(quiet=True)` sees it, so it can't set or end a
  [Subscription](pr-subscriptions.md#setting-one-up) and nothing else changes for it. `ra-turn` (root)
  checks that the process that ran sudo is the chat bridge (`remote-agent-chat.service`'s `MainPID`, from
  `systemctl show`) and the pid its direct child, and writes `/run/remote-agent/turns/<pid>-<start>.json`
  (root:root 0644 in a root 0755 dir on tmpfs): kind, pid, start time, its parent (the bridge) and the cgroup. Only then does
  the bridge write the prompt, so the agent never acts before the record exists. A turn that can't be
  recorded is stopped and doesn't run (fail closed, both kinds).
- **Lifetime.** A record counts while that process (same pid and start time) lives, then it's ignored and
  pruned. There's no verb to end or change one, so the agent can't lift it. It can't add one either: a turn's
  own `sudo ra-turn begin` comes from the turn's processes, not the bridge's main process, so it can't mark a
  detached `sleep` (and through the cgroup rule the whole service) read-only.
- **Match** (`ra_common/turn.py` `kind_of()`, from `/proc`, never the environment). A caller belongs to the
  turn when the recorded process is the caller or one of its ancestors, or when it is in the same systemd
  service cgroup (`/system.slice/*.service`) but no longer under the bridge: a child that detached itself
  (`setsid`, `nohup`, its parent gone) still counts, for both kinds. Everything still under the bridge is matched
  by ancestry only: the bridge's own calls (owner-tap relays, task-failure emails) and a concurrent turn next to a
  follow-up's run don't count as the turn (a read-only turn runs alone, `Bridge.pick`). Records dir or file not
  root's, a symlink or writable by others: the tools refuse to act (fail closed). Inside Codex's sandbox (a user
  + PID namespace) root's files show as uid 65534 and `/proc` stops at the sandbox, so this check always fails
  there; Codex's exec-policy rule runs a plain `agent-tasks` / `agent-dev` outside it ([host](host.md)), and a
  refusal from inside one says "can't verify the turn kind inside a sandbox" (trace reason `sandboxed`).
- **Detached processes.** Root signs nothing (`ra-turn sign`, trace reason `detached`) for a process in
  `remote-agent-chat.service` that isn't under the bridge's `MainPID` (`turn.detached()`; an unknown `MainPID`
  counts as detached), turn or no turn. And after every turn the bridge kills the agent user's processes in its
  service that aren't under it any more (`turn_record.kill_strays()`: SIGKILL, up to 5 rounds; action
  `bridge.kill_strays`, meta `count`), so a `setsid nohup sh -c 'sleep 5; agent-tasks followup …'` neither
  signs during the turn nor outlives it. Processes still under the bridge (the bridge, its own calls, a
  concurrent turn) are never touched.
- **What's refused** in a `jobfail` turn: `ra-email` sending (and every other non-read mode), `ra-drive`
  put/mkdir/mv/copy/trash/share/link/--discard, `ra-calendar` add/move/delete/--discard, `ra-repo`
  request/--discard, `ra-app` everything but `--list`, `--list-pending`, `--status`, `--history` and an app's
  `status` (even a "read" verb runs the app with its secrets); `agent-dev start|continue|cancel|stop|rounds|override`;
  `agent-tasks` except `list` and `chats`; root's signatures below. Still allowed: the read commands, and `--approval` /
  `ra-repo --created` (the owner's signed taps). Refusals exit 3 with "this turn investigates a failed dev job
  and is read-only: …", trace reason `read_only_turn`.
- **Signed requests** (`ra_common/signed.py`). The agent user has the instance role (it can invoke the wake-bot
  Lambda) and owns the dev-job queue, so a refusal in `agent-tasks` / `agent-dev` alone would stop nothing.
  Root signs instead, with the shared approval key (`/srv/agent/secrets/approval.key`, Lambda-only in SSM), each
  use in its own signing domain:
  - `sudo ra-turn sign task` (`agent-tasks` create, followup, move): refused in a `jobfail` turn, followup and
    move refused in a follow-up's run (no chains, trace reason `followup_chain`). It drops whatever the client
    sent for `origin_kind`, `origin_task`, `exp`, `nonce` and `sig`, sets `origin_kind` to the turn's recorded
    kind (and `origin_task` to a scheduled run's recorded task id: [task grants](scheduled-tasks.md)), `exp` 5
    min ahead and a fresh nonce, and signs the canonical JSON (`ra-tasks-request/v1`). The Lambda
    (`tasks.verify_signed`) acts on create/followup/move only with a valid, unexpired signature whose nonce no
    task carries yet, and takes the origin from it. `list`, `chats`, `cancel` and `chat_gone` stay unsigned.
  - `sudo ra-turn sign job` (`dev_jobs.queue_job`, including owner continuations and the bridge's Retry and Sync taps):
    Root signs the whole new job record (`ra-dev-job/v2`) only for an interactive owner chat,
    the bridge itself, the narrow `pr.review` grant (one review-only job) or the `loop.extend` grant (one
    continuation of an exhausted dev loop, which makes fixes). Scheduled tasks cannot start jobs. Before the runner
    starts a job it runs `sudo ra-turn check job`, accepted only from `remote-agent-jobs.service`'s cgroup: a
    valid stamp, unchanged record (except `status`), and an ID root hasn't checked before. New stamps remain
    valid through long queue waits. Legacy v1 stamps still expire after 14 days. Root keeps checked IDs in
    `/srv/agent/secrets/dev-jobs-checked.json` so each job runs once. A job that fails the check is marked
    failed with `not run: …` and the owner is told. `sign job` and `check job` keep root's own copy of the
    signed record for Retry (`/srv/agent/secrets/dev-jobs-signed/<id>.json`, root 0600, pruned after 15 days).
  - `sudo ra-turn verify job` (the bridge's Retry tap only: the sudo caller must be the bridge's `MainPID`):
    root's copy of the failed job, when the record's task, repo, title, agent, account, chat, origin and
    `continues` and `after` are still what root signed; else refused (trace reason `unsigned`). Check only: the job's
    run-once id isn't touched.
  - `sudo ra-turn continue job` accepts only the worker's `MainPID`. Root checks that the original job ran,
    verifies that the continuation preserves the signed task, checkout and settings, and issues a fresh stamp.
  - `sudo ra-turn sign override` (`agent-dev override`): an owner chat turn only. See [Owner
    overrides](#owner-overrides).
  - On startup the worker converts legacy checkpoints only when root verifies the record's digest
    (`sudo ra-turn migrate job`) and the checkout matches the saved branch and head. Root clears the retired
    digests after the migration pass.
  Every begin/sign/check/verify/continue/migrate writes a root action event (`ra-turn`,
  `turn.begin|sign_task|sign_job|check_job|verify_job|continue_job|migrate_job`, kind, the action and the job id only when they are a
  signed action / a job id, else `other`); a refusal also an activity event (`task sign`, `job queue`,
  `job run`, `job retry` (actor owner), `chat turn`). The runner traces a job root wouldn't run as
  `dev_job.root_check` (`refused`/`root_refused` or `error`/`root_unavailable`, the job's trace id).
  `queue_job` gives every new job its trace id (`trace_id`) and the queuing turn's (`origin_trace_id`:
  `RA_TRACE_ID`, or the tap's own id) before root signs it, and passes `RA_TRACE_ID` through sudo, so root's
  `turn.sign_job` / `turn.check_job` / `turn.verify_job` / `turn.continue_job` events share the job's or the queuing trace.
  The Lambda's own refusals (unsigned, expired, replayed) are its usual `refused` activity events.
- **Follow-ups** use the same record for "no follow-up from a follow-up": root won't sign their followup or
  move requests, and the Lambda refuses a signed `origin_kind: followup`. They keep every other tool. Another
  kind is one entry in `ra_common/turn.py` `KINDS` (and `READ_ONLY` if it should be read-only).
- **Not covered** (a second layer under the prompt, not a sandbox): a process that leaves the service's cgroup
  (e.g. `systemd-run --user`: the agent user has linger, so its user manager runs; such a unit is neither
  matched, nor refused as detached, nor killed at turn end); `git push` with
  the agent's own deploy keys; `tg-send` (only to the owner's chat); `ra-mail` (marks forwards read); MCP tools;
  `agent-tasks cancel` straight to the Lambda (unsigned by design); running an agent CLI itself as the agent
  user. A signed task request could be replayed within its 5 minutes by a process that got hold of it (a
  create still needs the owner's Confirm; the nonce stops a second task from the same request).
- **Retry.** The reply (and any "not investigated" notice) has a `Retry` button (`chat:retry:<job id>`; the
  Lambda queues `{"command": "retry_job"}` only for a `Retry` label under that job's `🛠 Job <id> failed` message). Only that tap re-queues the job, once (`retried_as` / `retry_of`):
  same task, title, repo, agent, account, chat and origin; `--continue` its branch when `git ls-remote` finds
  it on origin, else a fresh job. Never automatic. Any turn (the investigation too) can write the job file, so
  the new job is built from root's copy (`ra-turn verify job` above), never from the file: a record whose task,
  repo, agent, account, chat or origin changed since root signed it is not retried (`⚠️ Not retried`, root's
  `job retry refused` activity entry). The branch is continued only when it is the job's own
  (`agent/<slug>-<id>`) or the one root's copy continued; a job that continued a PR continues that PR again.
  One `dev_job.retry` action per tap (`ok`, meta `job_id`, `new_job`, `continued`; or `refused` with
  `not_found`, `not_failed`, `already_retried`, `unverified`, `root_unavailable`, `not_logged_in`,
  `not_signed`).
