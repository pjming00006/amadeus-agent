# CI results

The weekly scheduled-task email includes runs, failed runs, flaky runs, the top three failing tests and the
five tests with the highest recorded duration. Run counts show GitHub and host checks separately.

GitHub Actions checks `main` nightly. Pushes and PRs do not start either workflow.
Each workflow compares its checkout with its own last successful scheduled or manual run on `main`.
If nothing relevant changed, it finishes successfully before installing tools. If it has no previous
success or cannot compare the commits, it runs the checks.

- **validate** runs `make validate-code` for ShellCheck, Python syntax, Ruff and the Python suite.
  It ignores files under `docs/` and files ending in `.md`, `.markdown` or `.rst`.
  Its results are the ones recorded below.
- **terraform** is scheduled seven minutes later. It runs `make validate-terraform` for changes to `terraform/**`,
  `.terraform-version`, `Makefile`, `scripts/dev-setup.sh`, `scripts/validate-step.sh` or the workflow
  itself. It is not recorded in CI results.

To run either by hand, open **Actions → validate** (or **terraform**) **→ Run workflow** and select a
branch. From a checkout, use `gh workflow run validate.yml` or `gh workflow run terraform.yml`.
Add `--ref <branch>` to check another branch. Manual runs always run the checks.
Dev jobs and host pre-merge checks still run the full `make validate`.

PRs get no automatic Actions validation. Expect no validate runs in `ra-github checks` or `ra-github logs`
for a PR unless its head has a manual or historical run. Host pre-merge results for eligible agent PRs
appear in the dev chat. See [pre-merge checks](dev-jobs.md).

## Connect GitHub

In the repository, open **Settings → Webhooks → Edit** on the existing `/github` hook. Under **Which
events would you like to trigger this webhook?**, choose **Let me select individual events**. Keep
**Pushes**, **Pull requests** and **Pull request reviews** checked, tick **Workflow runs**, and click **Update webhook**.
Use [the dev jobs setup guide](dev-jobs.md) if the hook is new.

The read credential needs **Actions: Read** for attempt jobs and artifacts, plus **Pull requests: Read**
for PR lookup. If the GitHub App needs a permission update, open your account or organization's
**Settings → Developer settings → GitHub Apps → Edit → Permissions & events**, set **Repository
permissions → Actions → Read-only**, and save. Accept the permission change on the installation if GitHub
prompts you. When the App itself delivers the existing hook, tick **Workflow run** under **Subscribe to events**.
With the repository hook, the subscription stays in the repository's **Webhooks** settings.

## What gets recorded

- The signed GitHub webhook saves each completed validate attempt in a 30-day inbox in the existing
  activity bucket, then notifies the host through the chat queue. This leaves the host asleep. The bridge
  replays the inbox when it runs, even after the one-day queue message or the artifact has expired.
  A local receipt prevents repeat collection after a successful or terminal read. The host waits a minute
  after local throttling and backs off transient read failures for up to an hour between attempts.
- A nightly run that skips validation counts as a successful attempt with no test summary.
  Actions uploads the full `.build/test-results.json` file for seven days, including on a failed validate
  step if that file exists. `ra-github` reads the jobs for that specific attempt and downloads the matching
  artifact. The signed storage redirect carries no GitHub credential. The archive limit is 256 KiB compressed
  and 1 MiB uncompressed. The root reader marks its response as untrusted data. The host rejects malformed
  files and test IDs outside ASCII dotted identifiers.
- Host pre-merge checks read the same file from the temporary worktree and record both the PR head and the
  merge base. Checks that stop before the test suite finishes can have a missing summary. A run's outcome
  is recorded independently of summary availability. The events carry metadata such as test IDs and durations.
- When GitHub omits PR numbers, the host looks up PRs associated with the historical commit and matches
  the head repository and branch on non-default branches and historical PR runs. The host records nightly
  and manual runs by commit and attempt, including failures. The event field is empty for both.
  The PR field stays empty on `main` when the webhook has no PR association.

## Query results

`sudo agentctl traces build` refreshes `marts.mart_ci_runs`, `marts.fct_ci_tests` and
`marts.mart_ci_tests`. Use `sudo agentctl traces sql` to filter runs by repo, PR or head SHA.
The run mart deduplicates webhook deliveries by repo, run ID and attempt. It has no per-test lists:
`marts.fct_ci_tests` has one row per run and test case. The test mart reports failures,
flaky counts, median and maximum seconds by repo, source, test ID and 7- or 30-day window.

A failed GitHub attempt is flaky if a higher attempt of that run passes on the same SHA. A host check needs
a later pass for the same PR, head and merge base. A failed case counts as flaky only with an explicit pass
for that case on a passing rerun. Older result files leave case recovery unknown.
