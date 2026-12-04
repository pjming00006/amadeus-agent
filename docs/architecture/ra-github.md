Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### GitHub PR status (ra-github)

Chat agents need PR facts (merged? conflicts? checks? what did the reviewer say?) without a GitHub token of their
own. `sudo ra-github` (root, `python3 -I`, stdlib + system boto3 and python3-jwt) answers them read-only.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-github pr REPO N"| rg["/usr/local/bin/ra-github<br/>(root)"]
  ac["agentctl clone (root):<br/>make repo-add, ra-repo"] -->|"adds owner/name"| ws["allowlist<br/>secrets/github/repos"]
  rg -->|"root 0600, owner = github_owner"| ws
  rg -->|"SSM SecureString (instance role)"| ssm["github-app-id + key<br/>or github-pr-token"]
  rg -->|"App JWT: GET installation,<br/>POST access_tokens (read perms, 1 repo)"| gh["api.github.com"]
  rg -->|"token: GET only, fixed endpoints"| gh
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
  the installation has (metadata, pull_requests, checks, statuses, contents). Only when no App is set up, the PR
  token: a repo the App isn't installed on is refused, never read with the PR token instead. It lives only in
  the process: never printed, never in argv, files or the agent's environment; every line printed passes
  `redact()` (all credential values, the key's lines too), and an unexpected exception prints only its class.
- **One gate.** `check_request()` is the only way to `http_open` (no redirects followed): with the repo token only
  `GET` on `/repos/<the resolved repo>/` + `pulls`, `pulls/N`, `pulls/N/{files,reviews,comments}`,
  `issues/N/comments`, `commits/SHA/{check-runs,status}`, `compare/BASE...HEAD`, each with a fixed set of query
  keys; with the JWT only `GET /repos/<repo>/installation` and `POST /app/installations/ID/access_tokens`.
  Nothing else (no passthrough, no `PATCH`/`PUT`/`DELETE`, no other `POST`).
- **Limits.** 10 runs per rolling minute (`/srv/agent/secrets/github/rate.json`, root 0600), 12 requests and
  15 s per request per run, 4 MB per response, about 30 KB of untrusted text per answer.
- **Untrusted output.** Titles, bodies, comments, reviews, commit messages, branch/check/file names and logins go
  inside an `untrusted GitHub data <tag>` block (fresh tag, hidden characters replaced, `ra_common.text`); outside
  it only numbers, fixed words, validated SHAs and times in the owner's zone.
- **Missing check permissions** (the App or token without Checks / Commit statuses read): the checks line says
  so; the rest of the answer still comes.
- **Tracing.** One `action` event per run (`github.<verb>`; meta: repo once resolved, PR number, auth kind,
  counts, request count, duration). Read-only, so no activity-log line.

**Threat model.** Assume the agent is prompt-injected. It can run `ra-github` with any arguments and plant any
`.git/config` or symlink in `~/workspace`. It still can't write through it (no write request passes the gate),
can't read a repo the owner didn't give it (root's list; the App token is scoped to one repo the App is installed
on, the PR token, only without an App, to the owner's chosen repos), can't get the credential out of it, and can't use it to flood GitHub (rate limit and caps).
What it reads back from GitHub may itself be an injection attempt; the block markers and the agent rules
(`lib/prompts/agent-tasks.md`) treat it as data. Unchanged by this tool: the instance role can read the same SSM
parameters, so the agent could already fetch them directly (README "Dev jobs").
