# Testing

Run `make dev` once to install the pinned tools. The validate workflow checks the runner's
`python3` against [`.python-version`](../../.python-version) before restoring the cached environment.
Use `make test` for the offline Python suite.
Without Terraform, `make dev-code` installs only the Python packages, which is enough for `make test` and
`make validate-code`.
To run only the tests you need while editing, pass one or more paths, modules, classes, or methods.
Use shell-style wildcards (`*`, `?`, or `[abc]`) to match a top-level test module name or a full dotted test ID.
Quote the `T` value so the shell passes the patterns to the runner. When selectors overlap, each test
runs once, in the order the selectors first match it.

```bash
make test T=tests/test_mail_turns.py
make test T="test_mail_turns.SpoolTest test_telegram_bridge.ConcurrencyTest.test_cap_holds_with_three_chats"
make test T='test_mail_turns.SpoolTest.test_*'
```

Run `make validate` before committing or handing off for review. It runs two halves, Terraform first:

- `make validate-terraform`: `terraform fmt` check, `init` + `validate` of every root module (no backend),
  and the offline plan tests. Needs `make dev` and access to the Terraform registry.
- `make validate-code`: the unlinted-file check, ShellCheck, Python syntax, Ruff, and the full Python suite.
  Needs only `make dev-code`.

An outside environment that can't download Terraform may run `make validate-code` alone. Say in the PR
that the Terraform checks were not run. Dev jobs and host pre-merge checks always run the full `make validate`.

## Python test results

Each completed run replaces the gitignored `.build/test-results.json` and prints a final
`RA_TEST_SUMMARY ` line followed by compact JSON. Unittest still prints its usual progress and
failure details to the console and sets the exit code.

The summary line uses schema version `v: 1`. The file uses `v: 2` and adds explicit pass IDs.

- `started` is the UTC timestamp at the start of suite execution. `duration_s` is elapsed seconds for
  that execution, including suite fixtures but excluding discovery.
- `ran` is unittest's test count. `passed` counts successful test cases. `skipped`,
  `expected_failures`, and `unexpected_successes` are unittest's outcome counts.
- `failed` and `errors` list distinct dotted unittest IDs for failures and errors in each category.
  Subtests use their parent case ID. Suite fixture errors use the dotted module or class name with
  the fixture method appended.
- `python` gives the Python version. `slowest` contains up to 20 entries sorted by elapsed time, each
  with a test `id` and seconds `s`.
- Only the summary line includes `budget_s` (5 seconds) and `over_budget`. The latter lists every
  test that took longer, with the same `id` and `s` fields. Each prints a warning without changing
  the exit code. Explain in the PR why any new or changed test needs more time.
- The file also has `durations`, an object mapping each executed test's ID to seconds, including
  skipped cases. Timings cover each case's setup, test, teardown, and cleanup.
- The file's `passed_tests` lists the IDs that unittest marked successful. Skipped cases, expected
  failures and unexpected successes have separate outcomes.

The runner trims the summary line to 4 KiB when possible. Long failure and error lists end with a
`+N more` string, and the slowest list can be shorter to fit. The line grows past 4 KiB only to
keep all budget warnings. The file keeps every failure and error ID and every test timing.
Both outputs contain metadata only.
