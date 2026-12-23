Part of the setup and usage guides. Index: [README](../../README.md).

### Dev jobs (background dev ⇄ review loop)

Ask in chat, e.g. *"have a dev agent add X to remote-agent"*. The agent queues a job with `agent-dev` and
replies right away; you keep chatting while the job runs in `remote-agent-jobs.service`:

1. A dev agent makes the change in its own git worktree on a new `agent/<topic>-<id>` branch, runs the
   targeted tests and commits. The job then runs `make validate` itself, once after each dev or fix turn;
   a failure goes back to a fresh dev session to fix, and the reviewer sees the result.
   It reads code in a targeted way (search first, then line ranges) and reviews its own diff with the
   reviewer's rules before handing off, in the first turn and in each fix turn
   ([why](../architecture/dev-jobs.md#background-dev-jobs)).
2. The branch is pushed (repo deploy key) and a **GitHub PR** is opened. Its description is the dev agent's
   final reply in four sections, **Why / What / Validation / Deployment** (the last says `/deploy <sha>` vs
   `/deploy <sha> now`, what restarts, and any laptop-only steps). A reply without them is wrapped under What.
3. A reviewer agent, in its own conversation and with read-only tools (reading files, `git diff/log/show/status`,
   `make validate`; every other command is refused), reads the diff in numbered pieces. Round 1 covers the
   whole change. Later rounds cover changes since the previous review and include any pieces still unread
   from earlier rounds. The reviewer samples recorded test
   fixtures, lock files and binaries. The PR review shows how many pieces the reviewer read.
   If any receipts are missing, the runner asks the reviewer once to finish reading. If any are still
   missing, an approval ends as **needs attention** with the unread files. A review asking for changes
   lists the unread files on the PR and follows the usual fix process. The same rule applies to review-only jobs.
4. On "changes", a **new** dev session gets the task, the blocking findings and a summary of the branch so far.
   It fixes and pushes, then the reviewer checks the fixes and changed code. A fresh session is cheaper than
   resuming the first one, whose whole context would be re-read on every step.
   After each fix the PR description is replaced with the dev agent's updated one, so it matches the final code.
   The default is **3 review rounds**, with a **120 minute** time limit per job.
   Ask in chat to [change the defaults](user-settings.md#dev-jobs). Each run gets at most 5 rounds.
   If a dev or fix turn runs out of time (or hits the usage limit), the job first pushes the commits the
   agent made since the last push (uncommitted files are dropped, never committed for it), comments on the
   PR (what was pushed, the last review findings) and tells you on Telegram what it saved.
   Job sessions can't call other agent CLIs (`codex`, `claude`, `agent-dev`, `agentctl`); their own
   subagents work ([how](../architecture/dev-jobs.md#background-dev-jobs)).
5. Before every review round and again before reporting done, the job fetches `origin` and checks the
   branch against the default branch **as it is now**. If they conflict (someone merged another PR in the
   meantime), git merges the default branch in first (rerere replays conflicts some job resolved before),
   then a **sync turn** for what git couldn't: a fresh dev session finishes the merge (a merge commit,
   never a rebase or force-push), resolves the remaining conflicts keeping both sides and commits; the
   runner then runs `make validate`. It's the only turn allowed to merge. The reviewer then checks that resolution too; a branch
   that still conflicts is a blocker, never approved. If it can't be made clean (or the merge needs your
   call), the job ends **⚠️ needs attention** with the conflicting files instead of "Merge, then /deploy".
6. You get **🛠 Job ID · …** progress messages and a final ✅ (approved) or ⚠️ (findings left, or needs
   attention). Minor findings and rare issues marked as follow-ups can ship with approval. The final card
   shows how many follow-ups remain and the PR description lists them. You merge the PR and `/deploy`.
   Jobs never merge into or push the default branch, or deploy.

**Reviewer model.** All turns in a job share one agent and login. The job can try the next profile in its
saved route before work starts. Once work starts, a usage limit stops the job.

Use a custom Claude or Codex profile to choose a cheaper review model. Ask in chat for the change or have
the agent run `sudo ra-routes profiles propose review-model PROFILE MODEL`, then tap **Approve**.
Use `--clear` in place of the model to restore the provider default. When creating a profile, pass
`--review-model MODEL`. The proposal uses the same model check as a dev model pin, including the
[managed Claude login exception](agent-profiles.md).

- Claude uses `agent_settings.review_model` when the profile has no review pin. It defaults to
  `claude-opus-5-5`. Set it to `default` to use Claude's own default.
- Codex uses `agent_settings.codex_review_model` when the profile has no review pin. Leave it
  unset to use the dev model.
- Dev fixes, syncs and fixes after a failed repo check use the dev model. If the account refuses the
  review model at launch, the job fails with the model name. `/job ID` shows the models after their turns run.

**Reasoning effort.** Add `--effort LEVEL` to `agent-dev start` to override the
[profile’s effort](agent-profiles.md) for one job. For example,
`agent-dev start --repo demo --continue 49 --review-only --effort high` requests a high-effort review.
The queue confirmation names the job ID, first profile and requested level.

- “Start a job to fix the export. Use high effort for the job.” The agent adds `--effort high`.
- “Use high effort for this chat only. Start a job to fix the export.” The job uses its profile default.
- “Use high effort and start a job to fix the export.” The agent asks whether you mean chat, the job
  or both before proceeding.

The job keeps its request through fixes, sync turns, reviews and retries. Each manual `--continue`
starts a new job. Omit the flag to use the selected profile’s default, even after fallback.
Without a profile setting, the provider chooses. [Chat effort](chat-reasoning.md) stays separate.

Use a native level supported by the job’s adapter. The CLI checks the first profile’s developer
and reviewer models when known, or just the reviewer for `--review-only`. The worker skips incompatible
profiles before work starts. If a later turn cannot send the requested level, the job stops.

The turn trace records the request in `execution.requested.reasoning_effort` and the CLI setting
in `execution.effective.launch_reasoning_effort`.
An unsupported profile default is skipped with `control_unverified`. The trace leaves `execution.effective.reasoning_effort`
unknown because passing the option does not confirm what the model used.

Queue one complete feature per job. State non-goals and any rare cases that can wait.
Queue independent features without `--after`, even in the same repo. Use it only when a job needs
another PR merged first or you explicitly want that order. The scheduler handles file overlap.

#### Control a run

Ask in chat for a round count when you start or continue a job. The chat agent uses
`agent-dev start --repo NAME --task TEXT --rounds 3` or `agent-dev start --repo NAME --continue 49 --rounds 1`.
Choose 1 to 5. Omit `--rounds` to use the configured default. Each round includes development or
a fix followed by independent review. The job stops on approval, exhaustion, failure or your stop request.
The result links to the PR and reports any remaining findings.

- Check `/jobs` or `/job ID` for remaining rounds.
- Ask in chat to replace the remaining count. `agent-dev rounds ID 2` gives that job two rounds
  from the next step, up to five total. A review in progress finishes before the new count applies.
- Ask to stop now (`agent-dev stop ID now`) to interrupt a turn or check. This overrides a pending
  stop. Published work and ordinary local commits stay. Cleanup discards uncommitted edits and
  rolls back an unchecked Sync merge. A push already in progress may finish.
- Ask to stop after this round (`agent-dev stop ID after-round`) to finish development or the
  current fix, checks and independent review. If review is underway, it finishes with its verdict,
  findings and PR link. No new fix round starts. This is the default for an unspecified stop
  of a running development job.
- `/stopjob ID` and `agent-dev cancel ID` still stop after the current step. All three options cancel
  queued jobs immediately. Check `/job ID` for the pending request or final result.
- To resume later, start a continuation with a new budget. Put guidance in `--task`.
  Review-only jobs always run one review and don't take `--rounds`.

**Continuing a PR.** To finish a PR a job didn't (e.g. it timed out), ask in chat for a job that continues
it: `agent-dev start --repo NAME --continue 49` (a PR number, or an `agent/*` branch). The job works on that
branch. It checks any unpublished commits from a stopped fix before pushing them. If it can verify
the latest published blocking findings against the current head, it fixes them before the first review.
This includes findings on a merge resolution. Otherwise it reviews the branch first. With GitHub write credentials it reuses or opens a PR.
Without credentials, continue by branch name to get a compare link and the local review result.
`--task` defaults to the earlier job's task. You can continue the repo's own `agent/*` branches. A PR must
target the repository's default branch. If the branch conflicts with the default branch, the sync turn
merges it in before the first review. The merge prompt requires a published approval for the current head
of an open PR that still targets the default branch. `/jobs` shows a job continued by PR number as `continues #49`.

**Review only.** For a PR whose author makes the fixes (someone outside the dev loop), ask for a review-only
job: `agent-dev start --repo NAME --continue 49 --review-only`. The job runs `make validate` once on the branch
tip and gives the reviewer the result (a failure is reviewed too, with no fix turn), runs one review round and
posts it on the PR, then ends. It never runs a dev, fix or sync turn and never pushes. With findings, the final
⚠️ message says the review is on the PR and the author pushes the fixes; then you ask for the next review the
same way (nothing re-reviews on its own). Approval ends as any approved job does. It needs an open PR (it never
opens one) and fails if the host's clone has commits for that branch that aren't on origin. If the branch
conflicts with the default branch, before or during the review, the review still runs and the job ends ⚠️ needs
attention with the files: the author merges the default branch in. The flag stays when the job waits behind a
held PR and when you tap Retry. A later `--continue` without it is a normal continuation. `/jobs` and
`agent-dev show` say `review only`.

**Decide review findings.** After a review, tell the chat what to fix, leave for later or ignore, for example "fix 1,
2 can wait, ignore 3". The agent runs `agent-dev override --repo NAME --pr 49 --fix "..." --followup "..."
--ignore "..."` (add `--note` for a scope note). Your decisions hold for that PR until you change them. Every later
dev job and review gets them, automatic reviews too, and they go on the PR as a comment for authors outside the host.
Run the command with only `--repo` and `--pr` to see the current list.

**Reviews from outside.** Another agent, one that isn't a dev job here, can review an `agent/*` PR on GitHub in the
format AGENTS.md gives. The host grades its findings and shows the review, marked self-reported. Then start a
continuation of the PR: it fixes the blockers and majors first, as long as nobody pushed after the review. For a PR
written outside the host, store its brief first, or pass `--task TEXT` instead:

```bash
agent-dev brief --repo NAME --branch agent/SLUG --file PATH
agent-dev start --repo NAME --continue 49
```

Neither is needed when the PR has an earlier dev job, or a review-only job you asked for: the continuation uses that
job's task. A sync, or a review that a Subscription requested, supplies none.

The repo's webhook needs the event **Pull request reviews**: on an existing hook, tick it under Settings → Webhooks →
Edit.

**PRs that start to conflict while they wait.** When `main` moves (you merge a PR on GitHub), another open
`agent/*` PR may stop merging cleanly. The host checks the open `agent/*` PRs of a repo when GitHub tells it
something changed (the repo's webhook: a push to the default branch, or an agent PR opened, reopened, marked
ready, closed, pushed to or turned into a draft) and when the chat bridge starts (e.g. after a wake). Never on a
timer, never at the end of a dev job: the webhook doesn't wake the host or count as activity for idle stop. While
the host is off, the rescan waits in the chat queue (up to a day) and runs when it's back; a burst of events is one
check.

You get **one card at a time** per repo: for the oldest conflicting PR, by when it became ready for review (the
"Ready for review" time, or when it was opened if it never was a draft; drafts are skipped). It shows the PR's
number, title, conflicting files, the merge that likely caused it, the other open agent PRs that touch the same
files (they'll likely need a sync after this one) and how many more wait. Buttons: `Sync #N` and `Ignore`.
`Sync #N` queues a sync job: the sync turn against `main` as it is when the job runs, then a review of only the
merge resolution (not a full re-review); it ends with **✅ PR #N synced** (ready to merge), or ⚠️ needs attention
with what needs deciding. `Ignore` skips that PR until `main` moves again and shows the next one. When the PR is
synced, merged, closed or ignored, or `main` moves, the host checks again and the next oldest conflicting PR gets
the card; merge in any order you like. A card that no longer fits (the PR merges cleanly now, was merged or
closed, or `main` moved) is edited to **🗑 Out of date** with the reason and loses its buttons; a tap on an old
card queues nothing. A PR with a job queued or running holds the queue until its job is done. Taps are owner-only
and go to the activity log.

**Pre-merge checks.** On the same events, the host runs `make validate` on `main` + each clean agent PR (the
merge result) and keeps one silent **🛠 Pre-merge checks** message per repo in the dev chat, edited in place:
`#76 ✅ validate passed on main 4a1b28c`, `#77 ❌ failed: <first failing test>`, `⏳ running`, `⚠️ conflicts
(see Sync card)`. It re-runs when `main` or the PR moves, never twice for the same pair. A PR that starts failing
also sends one normal message. Merging stays yours on GitHub
([details](../architecture/dev-jobs.md#background-dev-jobs)).

GitHub Actions runs `validate` on pushes to `main` that include more than documentation changes. You
can also run it by hand on a branch. Pre-merge checks use the repo webhook and show their results in
the dev chat. See [CI results](ci-results.md).

Set it up once per repo, after the wake bot is deployed: `make github-webhook REPO=owner/name` creates the
webhook secret in SSM (Lambda-only; one secret for all repos, `FLAGS=--rotate` for a new one) and prints what to
enter in GitHub (repo Settings → Webhooks → Add webhook): the payload URL (`<wake URL>/github`), content type
`application/json`, the secret, and the events (**Pushes**, **Pull requests**, **Pull request
reviews** for [outside reviews](../architecture/dev-jobs.md#outside-reviews), and **Workflow runs** for
[CI results](ci-results.md)). The repo must be on the
allowlist `github_webhook_repos` in `terraform/envs/prod/terraform.tfvars` (default `github_repo` only).
Run `make deploy` from the laptop to update the webhook and the host allowlist for
[Subscriptions](pr-subscriptions.md). Without a webhook, the bridge still scans for conflicts and requests
pre-merge checks at startup. The worker checks individual PRs for `--after` waits separately.

| Command | Does |
|---|---|
| `/jobs` | queued, running and recent jobs |
| `/job ID` | details and the log tail |
| `/stopjob ID` | stop after the current step and keep the pushed branch |
| `/devchat here` | (in a group) send progress and results, PR sync cards, pre-merge checks and failed-job checks there |
| `/devchat off` | back to the default: each job's messages go to the chat it was started from |
| `/devchat` | shows the current dev chat |

The dev chat is owner-only (and in the activity log). If the group becomes a supergroup, the dev chat follows it to
the new id. If it's gone (group deleted, bot removed) or you left it, messages fall back to your private chat (or the
job's chat) with a `↪️ Sent here` line. `/deploy` results still go to the chat you sent `/deploy` from
(the deploy build can't read the setting): send `/deploy` in the dev chat to get them there.

**Parallel jobs.** By default, up to two jobs run at once. Sync jobs go first, then `--continue` jobs, then
new jobs. Each group runs oldest first. Jobs in **different repos** have separate leases. Jobs in the **same repo** run
together only when their scopes don't overlap: `agent-dev start ... --scope GLOB` (repeatable, relative to the
repo root, e.g. `--scope 'host/lib/devjobs/**' --scope docs/setup/dev-jobs.md`; a plain path covers what's under
it). Without `--scope`, a continuation uses its PR's held lease and other jobs default to the whole repo.
For new jobs, name the files or small modules you expect to edit, including specific tests and docs.
For example, a lease fix might use `--scope host/lib/devjobs/dev_job_leases.py` and
`--scope tests/test_dev_job_leases.py`. Leave out files you only read. Reserve a whole directory
only when the work spans it.

An explicit scope adds to any held lease. Use `--scope '**'` for the whole repo. Sync jobs take the PR's
changed files. A second job also needs 1.2 GB of free memory (MemAvailable). A job that can't start doesn't hold
up a later one that can, and keeps its place in line.

While a job runs, the runner checks the files the branch changed before every push and every sync. Files
outside the scope that no other running job holds are added to its lease. Files another running job holds:
the job pauses (**⏸️ Job ID paused**, the worktree stays) until that job ends, then syncs with the default branch
and goes on if the files are free.

`agent-dev list` and `/jobs` show each running job's lease (`Lease: host/lib/devjobs/**`), a paused job's
reason (`Paused: waits for m1lke7: …`), and why a queued job waits (`Waits: lease overlap with m1lke7 in
remote-agent`, `Waits: memory (900 MB free, needs 1200 MB)`, `Waits: 2 jobs running (limit 2)`).

**Open PRs.** An open development PR keeps its files after approval, exhaustion, failure or a stop.
A continuation inherits the held files without a gap. Merge, close or **Release** frees them early. Tap **Release** on
the result notice or under `/job ID` to let overlapping jobs start. If a running job reaches files
held by another PR, it waits for any running holders, pushes its branch and ends. This also happens when a
a running holder finishes with an open PR. A continuation of a Sync job still reviews only the merge resolution.
The worker queues a continuation that starts after the holder's PR merges. The notice names the PR and the
continuation ID. Use `/stopjob ID` or `agent-dev cancel ID` to cancel the continuation. It shows `Blocked` if
the holder's PR closes unmerged. You can waive the continuation's dependency with
**Release** under `/job ID`.

**Auto-release.** A hold takes no worker slot. A continuation queued during the hold keeps the files
and starts a fresh window when it ends. After expiry a continuation acquires files normally.
After `dev_jobs_auto_release_minutes` (default `60`, `0` = never), the worker releases
its lease as if you had tapped **Release**, also on its first pass after the host was off past that time. You
get one line where the result notice went: the job, the PR, that overlapping jobs may start now and that the PR
may need a Sync later. `--after` dependencies on that PR still wait for its merge. While a release is pending
and a queued job waits for that lease, the host stays awake until a few minutes past the release time (a
`dev-jobs` keep-awake hold in `/host`). `agent-dev start --keep-hold` opts a job out: its PR's lease waits for
you as before, with no keep-awake hold. Continuations keep the earlier job's choice (`--no-keep-hold` turns it
off). `/job ID` and `agent-dev show ID` show `Keep hold` and when a held lease is auto-released.

**Wait for another job.** Add `--after io3858` to `agent-dev start`. Repeat it for each prerequisite job.
The new job waits until each PR merges, even if the review is already approved. `/jobs` and `agent-dev show ID`
tell you why it is waiting. If a prerequisite is cancelled or its PR closes without merging, the job shows
`Blocked` even if the PR later merges. Use `/stopjob ID` to cancel it or tap **Release** under `/job ID` to
waive the dependencies.

While the host is awake, the worker checks outstanding `--after` PRs every 30 seconds, even across repos.
If a webhook is missing or delayed, the next check can pick up a merge. The normal scheduler then decides
when the job can start. A failed check leaves the job waiting. GitHub rate limits can delay the next check.

The worker checks each waiting PR once per pass. With no PRs to wait for, it makes no GitHub requests.
These checks don't wake the host, keep it awake, scan the repo for conflicts or run pre-merge checks.

Set the installation defaults for parallel jobs and hold duration in `agent_settings` in
`terraform.tfvars`. [User settings](user-settings.md#dev-jobs) override them without a deploy.
The memory gate stays in `agent_settings.dev_jobs_min_free_mb` (default `1200`).
The 1.2 GB threshold is an estimate for two jobs plus two chat turns on a t4g.medium. Jobs run at lower CPU priority than
chat, and `agentctl install` adds a 2 GB swapfile on top of the 4 GB RAM for peaks.
A deploy doesn't interrupt running jobs: the worker restarts once none runs
([what restarts](../architecture/shipping.md#6-shipping-changes)). While a job runs, idle auto-stop counts the
host as busy.

**One-time: GitHub App (recommended).** Pushing uses the deploy key, but opening PRs and posting reviews
needs the GitHub API. With a GitHub App, PRs, reviews and the job's commits show up as **`<app-slug>[bot]`**
instead of you:

1. GitHub → Settings → Developer settings → GitHub Apps → **New GitHub App**. Any name (it becomes the
   bot's name), any homepage URL, **Webhook: off** (uncheck *Active*).
2. Repository permissions: **Pull requests: Read and write**, **Contents: Read-only**,
   **Metadata: Read-only**; for `ra-github`'s checks also **Checks: Read-only**, **Commit statuses:
   Read-only**, **Actions: Read-only** (failed jobs and their logs) and **Issues: Read-only** (its `issues` and
   `issue` commands). Nothing else; no account permissions. *Only on this account.*
3. Create it, note the **App ID**, and **Generate a private key** (downloads a `.pem`).
4. **Install App** → your account → *Only select repositories* → only the repos the agent works on.
5. `make github-app`: asks for the App ID and the `.pem` path and stores both as SSM SecureStrings
   (`/<name>/secrets/github-app-id`, `/<name>/secrets/github-app-private-key`), which the host reads.
   Nothing is printed. Delete the downloaded `.pem` afterwards.
6. Optional, once a job has opened a PR as the bot: drop the PAT fallback with
   `.venv/bin/aws --region us-west-2 ssm delete-parameter --name /<name>/secrets/github-pr-token` and revoke the token on GitHub.
   This also removes the Telegram `/deploy` buttons, which use the PAT (see "Deploying from Telegram").

Per job, the worker signs a short JWT with the App key, looks up the App's installation on the repo and
mints an installation token limited to that repo (re-minted after 50 minutes; tokens last an hour).
The job log says which identity it used. Any process on the host can read the App key through the
instance role, so a hijacked agent could act as the App on the repos it's installed on: keep the
permissions above minimal and the installation to the agent's repos. Reviews are still posted as comment
reviews: the bot opened the PR, and GitHub doesn't let a PR's author approve it.

**Fallback: PR token.** Without the App secrets (or if the App isn't installed on a job's repo), jobs use
a fine-grained token: run `make github-pr-token` and paste a token limited to the agent's repos with only
*Pull requests: Read and write* and *Contents: Read-only* (GitHub refuses to open a PR without it:
`422 not all refs are readable`), plus *Checks: Read-only*, *Commit statuses: Read-only*, *Actions: Read-only* and *Issues: Read-only* for `ra-github`. It's stored in SSM `/<name>/secrets/github-pr-token`. PRs and reviews it
posts show **you** as the author, and a hijacked agent could comment on, edit or close PRs in your name
(but not push or merge with these permissions alone). Scope it to the agent's repos and keep the expiry
short. With neither the App nor the token, jobs still run and send a compare link instead of a PR.

Job worktrees share the clone's `.venv`, so run `make dev` once in each `~/workspace` clone that has it;
`make validate` then works for both agents. Terraform providers come from one shared cache,
`~/.cache/remote-agent/terraform-plugins` (the Makefile's default `TF_PLUGIN_CACHE_DIR`, also set for job turns and
checks): each worktree's `.terraform` holds symlinks, not a ~740 MB AWS provider per root module.

`make validate` is quiet by default. It prints short results for passing checks and shows the diagnostics
when a check fails. Run `make validate V=1` to stream the full output.
