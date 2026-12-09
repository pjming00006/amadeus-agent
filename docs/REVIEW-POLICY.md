# Review policy

Use this policy to grade findings in this repo. The owner set it on 2026-12-08 after 165 jobs in
five days drew 432 findings, including 219 majors or blockers. Of those jobs, 27 needed all three
review rounds.

## Operating assumptions

Review for one owner on one host, with at most two concurrent turns plus one dev job. The owner
deploys when the host is idle and mainly uses Telegram. Grade against that workload and deployment
practice.

## Severity by effect and trigger

For each finding, name what goes wrong and what has to happen first. Normal use includes routine
inputs and expected errors. Rare triggers include a kill, crash, restart, timeout, race, out-of-order
delivery, concurrent taps, a deploy mid-run, an external API edge case or legacy data. Grade those
triggers as normal if the affected workflow routinely encounters them.

- **Security, privacy, approval bypass or duplicate/skipped side-effecting execution** → `blocker`
  on any plausible trigger. Examples include sending an email, creating a task or running a tool
  twice, or silently failing to carry out an authorized action.
- **Functional bug, data loss or wrong data** → `major` in normal use, `followup` on a rare trigger.
  For money or owner data, keep at least `major` on any plausible trigger. Loss of owner data is a
  `blocker`.
- **Incidental observability gap** → `minor` in normal use, `followup` on a rare trigger.
  Grade a missing or incorrect metric or record that the brief explicitly asks to deliver as a
  functional bug.
- **Docs, PR description or `Restart:` line** → `minor`. If following the instruction would break
  a deploy, grade it `blocker`.

Broken deploys and merge conflicts are blockers. Require fixes for blockers and majors. Minors and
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
  chat or leak content. Grade those effects at normal severity.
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
- **R-STRICT-1 · Applies everywhere.** `**`. The severity rules above take precedence over every
  area allowance for security, sandbox boundaries, secrets, owner-only approvals, replay, duplicate
  or skipped side-effecting execution, money (including `ra-app` accounting), owner data (vault,
  mail, Drive), and normal-path functional bugs.

## Task overrides

If the brief explicitly requires durability or handling a rare condition, grade failures of that
requirement as normal use. Failure to retain records the brief explicitly requires the feature
to keep is a functional bug. Apply the same bar to tests for those requirements.

## Calibration examples

- **Followup** · The bridge timeout kills the process group before the diagnostic summary is saved.
  [PR #212](https://github.com/pjming00006/remote-agent/pull/212)
- **Blocker** · A zero-output quota error reports `server_tool_use.web_search_requests: 1` but is
  still marked safe to retry. The retry can repeat tool execution.
  [PR #212](https://github.com/pjming00006/remote-agent/pull/212)
- **Followup** · A card tap arrives before its proposal, so the trace lacks the origin.
  [PR #170, job jvzmms](https://github.com/pjming00006/remote-agent/pull/170)
- **Minor** · The PR's `Restart:` line omits the Slack bridge restart when Slack is enabled.
  [PR #212](https://github.com/pjming00006/remote-agent/pull/212)
- **Major** · A restart drops an acknowledged Slack mention. The brief explicitly requires durable
  acceptance and continuity across restarts.
  [PR #210](https://github.com/pjming00006/remote-agent/pull/210)
- **Followup** · If posting a review fails while GitHub still accepts PR body updates, the failure
  handler can drop the existing follow-ups from the PR body.
  [PR #199](https://github.com/pjming00006/remote-agent/pull/199)
- **Major** · Routine dev and review turns using the model gateway share a trace ID, so analytics
  omit the starting-context measurements that the brief requires for both turn kinds.
  [PR #200](https://github.com/pjming00006/remote-agent/pull/200)
- **Major** · The test runner treats a supported wildcard selector as a literal test name and
  fails to load the requested tests.
  [PR #203](https://github.com/pjming00006/remote-agent/pull/203)
- **Followup** · A rare S3 conditional-write conflict leaves a CI completion receipt missing until
  someone requests webhook redelivery.
  [PR #206](https://github.com/pjming00006/remote-agent/pull/206)
