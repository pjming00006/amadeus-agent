# CI results

The weekly scheduled-task email includes runs, failed runs, flaky runs, the top three failing tests and the
five tests with the highest recorded duration. Run counts show GitHub and host checks separately.

## Connect GitHub

In the repository, open **Settings → Webhooks → Edit** on the existing `/github` hook. Under **Which
events would you like to trigger this webhook?**, choose **Let me select individual events**. Keep
**Pushes** and **Pull requests** checked, tick **Workflow runs**, and click **Update webhook**.
Use [the dev jobs setup guide](dev-jobs.md) if the hook is new.

The read credential needs **Actions: Read** for attempt jobs and artifacts, plus **Pull requests: Read**
for PR lookup. If the GitHub App needs a permission update, open your account or organization's
**Settings → Developer settings → GitHub Apps → Edit → Permissions & events**, set **Repository
permissions → Actions → Read-only**, and save. Accept the permission change on the installation if GitHub
prompts you. When the App itself delivers the existing hook, tick **Workflow run** under **Subscribe to events**.
With the repository hook, the subscription stays in the repository's **Webhooks** settings.

## What gets recorded

- Completed runs of `.github/workflows/validate.yml` go through the signed GitHub webhook and existing chat
  queue. Each run attempt has its own result. The queue retains messages for one day and leaves the host asleep.
- Actions uploads the full `.build/test-results.json` file for seven days, including on a failed validate
  step if that file exists. `ra-github` reads the jobs for that specific attempt and downloads the matching
  artifact. The signed storage redirect carries no GitHub credential. The archive limit is 256 KiB compressed
  and 1 MiB uncompressed. The host rejects malformed files and test IDs outside ASCII dotted identifiers.
- Host pre-merge checks read the same file from the temporary worktree and record both the PR head and the
  merge base. Checks that stop before the test suite finishes can have a missing summary. A run's outcome
  is recorded independently of summary availability. The events carry metadata such as test IDs and durations.
- GitHub sometimes omits PR numbers. The host looks for an exact head SHA on a PR for the same head branch.
  The PR field stays empty when GitHub has no matching association.

## Query results

`sudo agentctl traces build` refreshes `marts.mart_ci_runs`, `marts.fct_ci_tests` and
`marts.mart_ci_tests`. Use `sudo agentctl traces sql` to filter runs by repo, PR or head SHA.
The run mart deduplicates webhook deliveries by repo, run ID and attempt. The test mart reports failures,
flaky counts, median and maximum seconds by repo, source, test ID and 7- or 30-day window.

A failed GitHub attempt is flaky if a higher attempt of that run passes on the same SHA. A host check needs
a later pass for the same PR, head and merge base. At test level, a failing case counts as flaky if it has a
timing and no recorded failure on a passing rerun. The summary has a skip count, so a timed test that was
skipped on the rerun cannot be distinguished from one that passed.
