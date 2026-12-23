# Review policy

Use this policy to grade findings in this repo. The owner set it on 2026-12-08 after 165 jobs in
five days drew 432 findings, including 219 majors or blockers. Of those jobs, 27 needed all three
review rounds.

## Operating assumptions

Review for one owner on one host, with at most two concurrent turns plus one dev job. The owner
deploys when the host is idle and mainly uses Telegram. Grade against that workload and deployment
practice.

**One human, the owner.** The only people in any chat are the owner and the bot (owner decision
2026-12-12). Do not raise findings about other humans: guests in group chats, a second allowlisted
user, shared or multi-tenant use, or one user reading another's data. Data the owner's own agents,
tasks and dev jobs can read is not a privacy finding. This does not relax: owner-only approvals,
third-party content as untrusted data (web pages, mail, files, GitHub text, `ra-sandbox`), secrets,
or existing guards that refuse non-owners (keep them; just don't ask for new ones). A brief that
explicitly asks for multi-user handling overrides this.

**The owner's own mid-turn actions** (owner decision 2026-12-15). Changes to settings are handled
centrally: a per-chat barrier (`host/lib/chat/settings_barrier.py`) holds later messages until a
setting applies, and each turn or launch reads its settings once at the start. Do not raise findings
or ask for fixes or regression tests when only the owner's own action during a turn or job can
trigger them. Such actions include changing a setting, model, profile or route, switching accounts or
logins, tapping a card, sending another command, or deploying. A one-line follow-up is enough. If the
change bypasses the barrier or re-reads settings mid-turn, grade it normally. This does not relax:
losing an owner action, approval bypass or other security issues, duplicate or skipped side-effecting
execution, or loss of owner data. Grade those by `R-STRICT-1`. A brief that explicitly requires
handling a specific race overrides this.

## Severity by effect and trigger

For each finding, name what goes wrong and what has to happen first. Normal use includes routine
inputs and expected errors. Rare triggers include a kill, crash, restart, timeout, race, out-of-order
delivery, concurrent taps, a deploy mid-run, an external API edge case or legacy data. Grade those
triggers as normal if the affected workflow routinely encounters them.

- **Security, privacy, approval bypass or duplicate/skipped side-effecting execution** → `blocker`
  on any plausible trigger, subject to the two exceptions in `R-STRICT-1`. Examples include sending
  an email, creating a task or running a tool twice, or silently failing to carry out an authorized action.
- **Functional bug, data loss or wrong data** → `major` in normal use, `followup` on a rare trigger.
  For money or owner data, keep at least `major` on any plausible trigger. Loss of owner data is a
  `blocker`.
- **Incidental observability gap** → `minor` in normal use, `followup` on a rare trigger.
  Grade a missing or incorrect metric or record that the brief explicitly asks to deliver as a
  functional bug.
- **Docs, PR description or `Restart:` line** → `minor`. If following the instruction would break
  a deploy, grade it `blocker`.

Broken deploys, merge conflicts and disclosures of the owner's setup (`R-PRIV-1`) are blockers. Require fixes for blockers and majors. Minors and
follow-ups can ship.

## Rules by area

- **R-OBS-1 · Observability.** `host/lib/tracing/**`, `host/analytics/**`, `host/lib/devjobs/ci_results.py`,
  `host/bin/activity`, `host/rootlib/ra_common/{activity*,trace.py}`,
  `terraform/modules/wake-bot/{activity.tf,src/activity*,src/github_webhook.py}`, and other activity
  or warehouse readers and writers. Normal-path records must be complete and correct. Incidental
  gaps from races, crashes, restarts, failed best-effort pushes or history predating instrumentation
  are `followup`. Loss of incidental diagnostics on kill, crash or timeout is at most `followup`.
- **R-CHAT-1 · Chat bridge.** `host/lib/chat/**`. Races between taps, messages or commands and
  out-of-order queue delivery are `followup` unless they lose an owner action, deliver to the wrong
  chat or leak content. Grade those effects at normal severity, subject to `R-STRICT-1`.
- **R-DEV-1 · Dev jobs.** `host/lib/devjobs/**`, `host/bin/agent-dev`, `host/lib/prompts/review-*.md`
  and `host/lib/prompts/dev-job-rules.md`. Keep normal job and review paths correct. The owner can
  see failures, cancel and rerun. Treat rare stuck states as `followup` and ask for at most a manual
  way to recover.
- **R-LEGACY-1 · Legacy data and deploys.** `**`. For older records, mapping at read time and a
  one-line warning are enough. Work caught in flight during a deploy is `followup`, subject to
  `R-STRICT-1` and task overrides. A deploy that drops an authorized email send or task creation
  is a `blocker`.
- **R-API-1 · External APIs.** `**` where the change calls or depends on GitHub, Telegram, Slack,
  AWS, Gmail or Plaid. Mark behavior that could not be checked live as unverified in the PR's
  Validation section. Lack of live verification alone does not block approval. Grade demonstrated
  bugs by effect and trigger.
- **R-TEST-1 · Tests.** `**`, including `tests/**` and `Makefile`. `make validate` must pass,
  and tests must cover requested behavior. Missing requested coverage or a failing check is at
  least `major`. Missing tests for rare paths are `followup` when the brief leaves them out.
  If a new or changed test takes more than 5 seconds and the PR gives no reason, report a
  `followup` with effect `slow_test`. Use this effect only for the timing warning.
- **R-ENV-1 · Runtime environment.** `host/rootlib/ra_common/**`, `host/lib/common.sh`,
  `host/systemd/**`, `scripts/**`, `laptop/**` and `Makefile`. Code runs in more places than the
  dev worktree: systemd sandboxes (`DynamicUser`, `ProtectHome`, `InaccessiblePaths`), Codex's
  bubblewrap, `ra-sandbox`, and the owner's Mac (bash 3.2, BSD tools). When a change gives a shared
  module new file, directory, network or privilege access, the PR lists each caller, the sandbox
  it runs in, and whether it can reach the new path. Laptop scripts must work in macOS bash 3.2 (no
  `"${a[@]}"` of a possibly empty array under `set -u`, no `mapfile` or `declare -A`). Grade a
  missed caller or incompatibility on the normal path as a functional bug in normal use; if it
  crashes a service the deploy health check covers, it is a broken deploy.
- **R-PRIV-1 · Owner setup stays out of the repo.** `**`, including tests, fixtures, docs and
  commit messages. Never describe the owner's real setup: their account names or kinds, employer,
  profile short names, or which services or plans they use. Use neutral examples (`main`, `alt`,
  `claude-alt`); per-install values come from config. A violation is a `blocker`, whatever its trigger
  (policy case `owner_setup_disclosure`).
- **R-STRICT-1 · Applies everywhere.** `**`. The severity rules above take precedence over every
  area allowance for security, sandbox boundaries, secrets, owner-only approvals, replay, duplicate
  or skipped side-effecting execution, money (including `ra-app` accounting), owner data (vault,
  mail, Drive), and normal-path functional bugs. Security, privacy and approval findings grade
  `followup` on a rare trigger only the owner can cause, unless the brief requires strict grading
  for the trigger. An explicit acceptance in the brief caps the specific finding at `followup`
  as described below. Merge conflicts always block.

## Task overrides

If the brief explicitly requires durability or handling a rare condition, grade failures of that
requirement as normal use. Failure to retain records the brief explicitly requires the feature
to keep is a functional bug. Apply the same bar to tests for those requirements.

Write an acceptance on its own line in the original brief. Name the risk in a directive such as
`Grade the Claude preflight race as followup.` or `Accept the Claude preflight race as followup.`
An `Owner decision` can also state the grade directly, as in
`Owner decision 2026-12-09: The Claude preflight race is a followup.` The date is optional.
For the matching finding, quote the entire instruction verbatim in `accepted_by_brief`. The runner
checks the wording and the exact line outside fenced blocks and block quotes, then caps the grade
at `followup` even in a strict review. Keep each open accepted risk in the PR's follow-ups.

When the prompt ends with an `[owner-override]` block, those decisions come after this policy and win over its
grades ([Owner overrides](architecture/dev-jobs.md#owner-overrides)). Merge conflicts still block.

Use `owner_only_rare` when the rare trigger requires the owner's own action on their host. If a
third party, web content, email, repo content or another agent can trigger it, report `normal` or
`rare` as usual.

## Calibration examples

- **Followup** · The owner switches their own Claude login or installs managed policy between
  the provider preflight and CLI startup. (PR #229)
- **Followup** · Only the owner can cause a reply to land in the wrong chat by racing two of their
  own commands. The brief leaves this race outside its strict requirements.
- **Blocker** · An approval bypass can be triggered by a third party during a rare delivery race.
- **Followup, no new test** · The owner switches model in the same chat while a turn is running, and
  the running turn keeps the model it started with.
- **Followup** · The bridge timeout kills the process group before the diagnostic summary is saved.
  (PR #212)
- **Blocker** · A zero-output quota error reports `server_tool_use.web_search_requests: 1` but is
  still marked safe to retry. The retry can repeat tool execution.
  (PR #212)
- **Followup** · A card tap arrives before its proposal, so the trace lacks the origin.
  (PR #170, job jvzmms)
- **Minor** · The PR's `Restart:` line omits the Slack bridge restart when Slack is enabled.
  (PR #212)
- **Major** · A restart drops an acknowledged Slack mention. The brief explicitly requires durable
  acceptance and continuity across restarts.
  (PR #210)
- **Followup** · If posting a review fails while GitHub still accepts PR body updates, the failure
  handler can drop the existing follow-ups from the PR body.
  (PR #199)
- **Major** · Routine dev and review turns using the model gateway share a trace ID, so analytics
  omit the starting-context measurements that the brief requires for both turn kinds.
  (PR #200)
- **Major** · The test runner treats a supported wildcard selector as a literal test name and
  fails to load the requested tests.
  (PR #203)
- **Followup** · A rare S3 conditional-write conflict leaves a CI completion receipt missing until
  someone requests webhook redelivery.
  (PR #206)
- **Blocker** · `instance_switches.load()` starts reading `/srv/agent/vault-identity.json`, which the
  Slack bridge's sandbox hides, so the bridge crash-loops and every deploy fails its health check.
  (PR #223)
- **Major** · `scripts/apply-prod.sh` expands an empty array under `set -u`, which macOS bash 3.2
  treats as unbound, so `make apply` fails before applying.
  (PR #223)

## How the runner computes severity

The runner reads this policy from the review base and selects area rules using the changed paths.
The external API globs cover integrations and design docs that depend on those APIs.
The reviewer reports the effect, trigger and any special policy case. The runner looks up the
severity, applies minimums and verified brief acceptance, and uses the result for approval. Put
`Review: strict rare cases` on its own line in a brief to grade rare triggers as normal. A
requirement for a particular rare condition applies to that finding alone.

```json review-policy
{
  "strict_rare_marker": "Review: strict rare cases",
  "honor_brief_acceptance": true,
  "rules": {
    "R-OBS-1": {
      "global": false,
      "globs": ["host/lib/tracing/**", "host/analytics/**", "host/lib/devjobs/ci_results.py",
        "host/bin/activity", "host/rootlib/ra_common/activity*", "host/rootlib/ra_common/trace.py",
        "terraform/modules/wake-bot/activity.tf", "terraform/modules/wake-bot/src/activity*",
        "terraform/modules/wake-bot/src/github_webhook.py", "host/lib/common.sh",
        "host/lib/chat/chat_decisions.py", "host/lib/chat/overview.py", "host/lib/gateway/model_gateway.py",
        "host/bin/agentctl", "host/bin/ra-app", "host/bin/ra-calendar", "host/bin/ra-drive",
        "host/bin/ra-email", "host/bin/ra-gpu", "host/bin/ra-homeline", "host/bin/ra-mail",
        "host/bin/ra-repo", "host/bin/ra-routes", "host/bin/ra-sleep", "host/bin/ra-turn", "host/bin/ra-idle",
        "host/rootlib/ra_common/awake.py", "terraform/modules/wake-bot/src/idle.py",
        "terraform/modules/wake-bot/src/deploy.py", "terraform/modules/wake-bot/src/email_approval.py",
        "terraform/modules/wake-bot/src/handler.py", "terraform/modules/wake-bot/src/homeline.py",
        "terraform/modules/wake-bot/src/repo_create.py", "terraform/modules/wake-bot/src/routes.py",
        "terraform/modules/wake-bot/src/task_settings.py", "terraform/modules/wake-bot/src/tasks.py"]
    },
    "R-CHAT-1": {"global": false, "globs": ["host/lib/chat/**"]},
    "R-DEV-1": {
      "global": false,
      "globs": ["host/lib/devjobs/**", "host/bin/agent-dev", "host/lib/prompts/review-*.md",
        "host/lib/prompts/dev-job-rules.md"]
    },
    "R-LEGACY-1": {"global": true, "globs": ["**"]},
    "R-API-1": {
      "global": false,
      "globs": ["host/apps/**", "host/bin/agentctl", "host/bin/ra-app", "host/bin/ra-calendar",
        "host/bin/ra-drive", "host/bin/ra-email", "host/bin/ra-github", "host/bin/ra-gpu",
        "host/bin/ra-mail", "host/bin/ra-repo", "host/bin/tg-send", "host/lib/host_config.py",
        "host/lib/chat/slack_api.py", "host/lib/chat/slack_bridge.py", "host/lib/chat/telegram_api.py",
        "host/lib/chat/telegram_bridge.py", "host/lib/chat/chat_bridge.py",
        "host/lib/chat/turn_core.py", "host/lib/chat/chat_files.py", "host/lib/chat/email_relay.py",
        "host/lib/devjobs/github_auth.py", "host/lib/devjobs/ci_results.py", "host/lib/devjobs/dev_jobs.py",
        "host/lib/devjobs/dev_job_review.py", "host/lib/devjobs/pr_sync.py", "host/lib/devjobs/pr_validate.py",
        "host/rootlib/ra_common/approval.py", "host/rootlib/ra_common/google.py",
        "host/llm-eval/run.py", "scripts/wake-setup.sh",
        "terraform/**/*.tf", "terraform/modules/wake-bot/src/**", "terraform/modules/deployer/*.py",
        "terraform/modules/deployer/deploy.sh", ".github/workflows/**", "docs/architecture/chat-channels.md"]
    },
    "R-ENV-1": {
      "global": false,
      "globs": ["host/rootlib/ra_common/**", "host/lib/common.sh", "host/systemd/**", "scripts/**",
        "laptop/**", "Makefile"]
    },
    "R-TEST-1": {"global": true, "globs": ["**"]},
    "R-PRIV-1": {"global": true, "globs": ["**"]},
    "R-STRICT-1": {"global": true, "globs": ["**"]}
  },
  "matrix": {
    "security": {"normal": "blocker", "rare": "blocker", "owner_only_rare": "followup"},
    "duplicate_or_skipped_execution": {"normal": "blocker", "rare": "blocker"},
    "data": {"normal": "major", "rare": "followup"},
    "functional": {"normal": "major", "rare": "followup"},
    "observability": {"normal": "minor", "rare": "followup"},
    "slow_test": {"normal": "followup", "rare": "followup"},
    "docs": {"normal": "minor", "rare": "minor"}
  },
  "cases": {
    "money_or_owner_data": {"minimum": "major"},
    "owner_data_loss": {"minimum": "blocker"},
    "broken_deploy": {"minimum": "blocker"},
    "merge_conflict": {"minimum": "blocker"},
    "owner_setup_disclosure": {"minimum": "blocker"},
    "wrong_chat": {"trigger": "normal"},
    "required_record": {"effects": {"observability": "functional"}},
    "required_behavior": {"trigger": "normal", "effects": {"observability": "functional"}},
    "required_tests": {"minimum": "major"}
  }
}
```
