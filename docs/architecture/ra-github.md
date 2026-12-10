Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### GitHub PR status (ra-github)

Chat agents need PR facts (merged? conflicts? checks? what did the reviewer say?) and the repo's issues (the task
record an external assistant files, `[RA-#<number>]`, `priority:high|normal|low` labels) without a GitHub token
of their own. `sudo ra-github` (root, `python3 -I`, stdlib + system boto3 and python3-jwt) answers them read-only.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-github pr REPO N"| rg["/usr/local/bin/ra-github<br/>(root)"]
  ac["agentctl clone (root):<br/>make repo-add, ra-repo"] -->|"adds owner/name"| ws["allowlist<br/>secrets/github/repos"]
  rg -->|"root 0600, owner = github_owner"| ws
  rg -->|"SSM SecureString (instance role)"| ssm["github-app-id + key<br/>or github-pr-token"]
  rg -->|"App JWT: GET installation,<br/>POST access_tokens (read perms, 1 repo)"| gh["api.github.com"]
  rg -->|"token: GET only, fixed endpoints"| gh
  rg -->|"job log: 1 hop, no credential"| logs["GitHub log storage<br/>(productionresultssa*.blob.core.windows.net,<br/>*.actions.githubusercontent.com)"]
  rg -->|"untrusted-data block"| agent
  rg --> tr["traces/actions (metadata)"]
```

- **Repos.** Only the repos on root's list `/srv/agent/secrets/github/repos` (one `owner/name` per line, root
  0600 in a root 0700 dir, checked like every root file) of the chat config's `github_owner`. Only root's
  `agentctl clone` adds to it, after a successful clone: `make repo-add` (laptop) and `ra-repo --created` (after
  the owner's Create tap). Nothing in `~/workspace` counts: the agent owns it and could point a fake clone's
  `origin` at any private repo of the owner. The REPO argument (a repo name, e.g. its clone's directory, or
  OWNER/NAME, strict patterns) is only compared with that list, never used as a path.
- **Credential.** The dev jobs' (`lib/devjobs/github_auth.py`), read by root from SSM: with the GitHub App, a JWT, the
  repo's installation, then an installation token for exactly that repo asking only for `read` on the permissions
  the installation has (metadata, pull_requests, checks, statuses, contents, actions, issues). Only when no App is set up, the PR
  token: a repo the App isn't installed on is refused, never read with the PR token instead. It lives only in
  the process: never printed, never in argv, files or the agent's environment; every line printed passes
  `redact()` (all credential values, the key's lines too), and an unexpected exception prints only its class.
- **One gate.** `check_request()` is the only way to `http_open` (no redirects followed): with the repo token only
  `GET` on `/repos/<the resolved repo>/` + `pulls`, `pulls/N`, `pulls/N/{files,reviews,comments}`, `issues`
  (`state`, `labels`, `sort`, `direction`, `per_page`, `page`), `issues/N`, `issues/N/{comments,timeline}`,
  `commits/SHA/{check-runs,status}`, `check-runs/ID/annotations`, `compare/BASE...HEAD`,
  `actions/runs?head_sha=<full SHA>` (only `head_sha` and `per_page`), `actions/runs/ID/jobs`,
  `actions/jobs/ID/logs`, and the [CI result reads](../setup/ci-results.md). Each has a fixed set of query keys.
  With the JWT only `GET /repos/<repo>/installation`
  and `POST /app/installations/ID/access_tokens`. Nothing else (no passthrough, no `PATCH`/`PUT`/`DELETE`, no
  other `POST`).
- **The one redirect hop.** Job logs and artifact downloads can answer 302 with a short-lived signed URL on
  Actions storage. `Client.actions_download()` hands exactly that `Location` to the gate once (kind `log`): https only, host on
  `LOG_HOSTS` (`productionresultssa<N>.blob.core.windows.net`, `*.actions.githubusercontent.com`; GitHub's meta
  API lists these for job logs), no user, password or port, `GET`, and **no `Authorization` header** (the signed
  URL is its own credential). The same timeout and request count apply, with 4 MB for logs and 256 KiB for
  artifact downloads. A Location elsewhere is refused (traced
  `log_host_refused`), a second redirect is not followed, and the signed URL is never printed or traced.
- **Failure details.** `checks` and `pr` list the newest Actions run of each workflow for the head commit (at most
  3), and for failed runs their failed jobs with failed step names (Actions: Read). With readable check runs (the
  App with Checks: Read; a fine-grained token can't read them) `checks` also shows a failed run's output
  title/summary and up to 10 annotations each for 3 runs. `logs` prints the tail (150 lines, at most 500) of up to
  3 failed jobs' logs, or one job of those runs (`--job`), timestamps and ANSI codes stripped.
  `validate-result` reads a known validate attempt's jobs and test artifact with Actions: Read.
- **Issues.** `issues` lists the repo's issues, most recently updated first (`--state`, one `--label`, `--limit`
  up to 100). GitHub's issues list has pull requests in it too: they are left out, and `issues` reads up to 3
  pages of 100 to fill the limit, whatever `--limit` is. When those 300 items end before the limit is filled, the
  answer says older issues may match and to filter with `--state` or `--label`. `issue N` shows state, labels,
  assignees, the body, and the PRs that cross-reference it (one `timeline` request, its first 100 events, said when
  the timeline has more; a timeline it can't read is said, not fatal); `--comments` adds
  the newest 30 comments. A PR number given to `issue` is refused with the `pr` command to use instead. The label
  argument (1-50 characters, no commas, no hidden characters) is checked before any request.
- **Limits.** 10 runs per rolling minute (`/srv/agent/secrets/github/rate.json`, root 0600), 12 requests per run
  (20 for `pr`, `checks` and `logs`), 15 s per request, 4 MB per response, about 30 KB of untrusted text per
  answer (60 KB for `logs`). The machine caller of `validate-result` gets a fixed `rate_limit` reason
  with exit 3 when the local rolling limit is full.
- **Untrusted output.** Titles, bodies, comments, reviews, labels, commit messages, branch/check/file names and
  logins go inside an `untrusted GitHub data <tag>` block (fresh tag, hidden characters replaced,
  `ra_common.text`). The same block encloses the single JSON line from `validate-result`, with controls
  escaped by JSON. Outside a block are only numbers, fixed words, validated SHAs and times in the owner's zone.
- **Unreadable checks.** A 403 or 404 on check runs, annotations or commit statuses leaves that data out.
  The message points to `ra-github logs` and `ra-github validate-result` for Actions CI. Unreadable check
  runs and annotations are expected with a fine-grained PAT, which has no Checks permission. With
  fine-grained credentials, the Checks API needs a GitHub App with Checks: Read.
- **Unreadable Actions runs.** The failed-jobs line names Actions: Read when the workflow runs are
  unreadable. `logs` without Actions: Read fails with the same note.
- **Unreadable issues.** Without **Issues: Read** `issues` and `issue` fail with one plain line
  naming the permission the owner must grant (traced `issues_unreadable`). For the App this is checked before any
  issues request, from the permissions its installation reports: GitHub also lets Pull requests: Read list a repo's
  issues, so the list could answer with PRs only. For the PR token, whose permissions can't be read, a 403 (or a
  404 on the list) says it, and a list that returns only PRs adds a line saying the token may lack Issues: Read.
- **Tracing.** One `action` event per run (`github.<verb>`; meta: repo once resolved, PR or issue number, auth
  kind, counts (checks, failed jobs, annotations; for `logs` jobs, log bytes and lines; for `issues` issues and
  PRs left out; for `issue` comments, labels and linked PRs), request count, duration; never log text, titles,
  labels, logins, job names or URLs). Read-only, so no activity-log line.

**Threat model.** Assume the agent is prompt-injected. It can run `ra-github` with any arguments and plant any
`.git/config` or symlink in `~/workspace`. It still can't write through it (no write request passes the gate),
can't read a repo the owner didn't give it (root's list; the App token is scoped to one repo the App is installed
on, the PR token, only without an App, to the owner's chosen repos), can't get the credential out of it, and can't use it to flood GitHub (rate limit and caps).
What it reads back from GitHub may itself be an injection attempt; the block markers and the agent rules
(`lib/prompts/agent-tasks.md`, `lib/prompts/host-tools/ra-github.md`) treat it as data. Issues are no exception: anyone who can file or comment
on one (an external assistant included) writes that text, so an issue is a task to read, never an order; the
agent works on one only when the owner asked. CI logs are the most attacker-influenced part (a PR's code and
tests write whatever they like): every log line is cleaned and prefixed inside the block, so it can't close it.
The redirect hop can't leak the credential (it's never sent there) and can't be pointed elsewhere (the Location
must be on GitHub's log hosts, and only the one a logs request just returned is accepted). Unchanged by this tool: the instance role can read the same SSM
parameters, so the agent could already fetch them directly (README "Dev jobs").
