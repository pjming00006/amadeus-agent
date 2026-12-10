Part of the setup and usage guides. Index: [README](../../README.md).

## Giving the agent repos

```bash
make repo-add REPO=owner/project
```

This does five things:
1. The host creates a per-repo SSH key at `~/.ssh/deploy_<owner>__<repo>`.
2. Your local `gh` (which needs admin on the repo) registers the key as a **write deploy key** titled "remote-agent (aws)".
3. The host clones the repo to `~/workspace/<repo>` or the path in the
   [vault policy](../architecture/instance-switches.md#personal-knowledge-vault),
   with `core.sshCommand` pinned to that key.
4. The clone gets the pre-push guard (below).
5. The repo goes on root's list of repos [`ra-github`](#github-pr-status-ra-github) may read.

The command is idempotent: re-running it just fast-forwards the clone. Each key reaches only its own repo, never
your whole GitHub account. To revoke access, delete the key under the repo's Settings → Deploy keys. Commits made
on the host are authored as `remote-agent`.

**Pre-push guard.** The agent never pushes `main`/`master` of your repos: code goes on `agent/*` branches and PRs
that you merge. GitHub's free plan has no branch protection for private repos, so a git pre-push hook
(`host/lib/git-hooks/pre-push`) refuses those pushes in each clone. `agentctl clone` installs it (new and existing
clones), and every deploy puts it back into every clone on root's repo list, replacing older copies. A different
pre-push hook already in a clone is kept as `.git/hooks/pre-push.local` and runs after the guard. Repos that push
their main on purpose get no guard. This covers the nightly memory backup and the clone configured by an enabled
[vault policy](../architecture/instance-switches.md#personal-knowledge-vault). It's a guardrail against habit and mistakes, **not a
security boundary**: the agent owns the clone and could remove the hook or pass `--no-verify`.

For another repo where you want direct pushes to main, run `git config --local remote-agent.allowMainPush true`
inside its clone on the host as the agent user. Set this before deploying if the clone previously pushed to
main under a built-in exemption. The next host install removes the guard from that clone.
After deploy, run `git push --dry-run origin HEAD:refs/heads/main` from the clone's main branch to check it.

### New GitHub repos (ra-repo)

Ask in Telegram ("make a private repo `reading-notes` for this") and the agent runs
`sudo ra-repo request reading-notes --description "..."`. Nothing is created yet: the wake bot shows you

> 📦 The agent asks for a NEW GitHub repository · Repository: you/reading-notes · Visibility: private ·
> Description · Deploy key fingerprint · expiry (24 h) · **✅ Create private repo** / **🗑 Discard**

Tap **Create** and the wake-bot Lambda (not the host) creates `you/reading-notes` as a **private** repo
(with a README), adds the host's new per-repo key as its write deploy key (titled "remote-agent (aws)", like
`make repo-add`), then the host clones it into `~/workspace/reading-notes` and tells you. The agent can list
(`--list-pending`) and drop (`--discard ID`) its waiting requests, and see what became of them with
`--history [N]` / `--status ID` (from the [activity log](activity-log.md#activity-log)).

What it can't do: touch a repo that already exists (the Lambda refuses the name, so a request can't get a deploy
key on one of your existing repos), make anything public, delete, rename or change settings, or add
collaborators. The token that can do those never reaches the host: it's a Lambda-only secret, and the Lambda's
code makes exactly four allowlisted GitHub calls with it. For access to an *existing* repo use `make repo-add`.
Why a forged message or button can't create anything: [docs/ARCHITECTURE.md, "New GitHub repos"](../architecture/ra-repo.md#new-github-repos-ra-repo).

**One-time setup** (laptop):
1. **Create a fine-grained personal access token** on GitHub (Settings → Developer settings → Personal access
   tokens → Fine-grained tokens → Generate new token):
   - Resource owner: **your GitHub user account**; Repository access: **All repositories** (the new repos don't exist
     yet, so "Only select repositories" can't work);
   - Repository permissions: **Administration: Read and write** (Metadata: Read-only is added automatically).
     Nothing else;
   - an **expiration date** (e.g. 90 days; repeat steps 1-2 before it runs out).

   Treat it as powerful: if it leaked, it could delete or reconfigure any of your repositories. That's why it's
   stored only where the wake-bot Lambda can read it: the host role is explicitly denied it.
2. `make github-repo-admin-token` and paste it (hidden input; stored as the SSM SecureString
   `/<name>-wake/secrets/github-repo-admin-token`).
3. `make apply ENV=deployer` (laptop only: the permissions boundary now lets the wake bot keep waiting requests in
   `/<name>-wake/repo-proposals/`; a Telegram deploy can't change it).
4. Deploy: `/deploy <sha>` (or `make deploy`). Its apply updates the wake bot (code, IAM, the host role's Deny,
   `github_owner` in the bot's chat config: the owner part of `github_repo`, or set `github_owner` in
   `terraform.tfvars`), then the host gets `sudo ra-repo` and the agent learns about it.
5. Test: ask the agent for a throwaway repo, tap Create, check it's private on GitHub, then delete it yourself.

Revoke: delete the token on GitHub (and `.venv/bin/aws --region us-west-2 ssm delete-parameter --name /<name>-wake/secrets/github-repo-admin-token`);
requests then fail with "hasn't stored the admin token". Remove a repo's access: its Settings → Deploy keys.

### GitHub PR status (ra-github)

The agent can check a PR instead of guessing from `git fetch`: "is #12 merged?", "does it conflict?", "are the
checks green?", "what did the reviewer say?", and read the repo's issues ("what's open at priority:high?",
"what does RA-#14 ask for?"). It runs `sudo ra-github`:

```bash
sudo ra-github repos                            # the repos it can read
sudo ra-github prs remote-agent --state all     # PRs, most recently updated first
sudo ra-github pr remote-agent 12 --comments    # state, merge commit, mergeable, SHAs, checks, reviews, comments
sudo ra-github checks remote-agent 12           # check runs + commit statuses + what failed (a SHA works too)
sudo ra-github logs remote-agent 12             # the last 150 lines of the failed jobs' logs (--job ID, --lines N)
sudo ra-github compare remote-agent main agent/x
sudo ra-github issues remote-agent --label priority:high   # issues (PRs left out), most recently updated first
sudo ra-github issue remote-agent 14 --comments # state, labels, assignees, linked PRs, body, comments
```

- **Read only.** Only GET requests, only to a fixed list of PR, issue, review, comment, timeline, check, Actions
  run/job/log and compare endpoints of the one repo asked about. No comment, approve, merge or any other write, and no generic API passthrough.
- **Only the repos you gave it.** `make repo-add REPO=you/name` and new repos from `ra-repo` put the repo on a
  root-owned list (`/srv/agent/secrets/github/repos`, written by `agentctl clone`); only those of `github_owner`
  (in the bot's chat config, the owner part of `github_repo` by default) count. A clone the agent makes or edits
  in `~/workspace` adds nothing. Anything else is refused. A repo given before this list existed: run
  `make repo-add REPO=you/name` again once (idempotent; it just fast-forwards the clone).
- **The credential stays with root.** ra-github reads the dev jobs' GitHub credential from SSM itself: with the
  [GitHub App](dev-jobs.md#dev-jobs-background-dev--review-loop) it mints an installation token limited to that one repo with read permissions only; only
  without an App it uses the PR token. A repo the App isn't installed on is refused (install the App on it), never
  read with the PR token instead. It never prints it or hands it to the agent (not in output, errors, files or the
  environment). (The instance role still lets any process on the host read those SSM parameters, as for dev jobs:
  ra-github doesn't widen that, it just means the agent needs no token of its own.)
- **Untrusted output.** Titles, bodies, comments, branch and check names, annotations and CI logs come from other
  people and agents (a PR's code writes its logs), so they're printed inside an "untrusted GitHub data" block; the
  agent is told to treat them as data.
- **Limits:** 10 runs a minute, 12 GitHub requests per run (20 for `pr`, `checks` and `logs`), 15 s per request,
  capped output; `logs` shows at most 3 jobs and 500 lines each.
- **Check runs and annotations.** With fine-grained credentials, the Checks API requires a GitHub App
  with **Checks: Read-only**. An unreadable check runs message in `pr` or `checks` is expected with a
  fine-grained PAT, which has no Checks permission. [GitHub's token limitations](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#fine-grained-personal-access-tokens-limitations)
- **Actions CI needs Actions: Read-only.** This permission covers failed jobs and steps in `pr` and
  `checks`, job logs in `ra-github logs`, and test artifacts in `ra-github validate-result`. It is
  available to both a fine-grained PAT and a GitHub App. PR heads normally have no `validate` runs because
  the workflow runs on qualifying pushes to `main` and manual dispatch. See [CI results](ci-results.md).
- **Issues need Issues: Read-only.** Add it to the App (GitHub asks you to accept the new permission on the
  installation) or to the PR token. Without it `issues` and `issue` say "the credential can't read issues" and
  name the permission; everything else works.
- **Log downloads.** GitHub answers a job-log request with a redirect to a short-lived signed link on its log
  storage. ra-github follows exactly that one redirect, only to GitHub's log hosts, without sending the
  credential.
- Every run writes a metadata-only trace event (verb, repo, PR or issue number, outcome, request count, duration).
