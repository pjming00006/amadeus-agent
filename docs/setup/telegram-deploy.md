Part of the setup and usage guides. Index: [README](../../README.md).

## Deploying from Telegram

`/deploy <commit>` ships a commit from your phone. It does what `make deploy` does: plan, apply, then update the host
(waking it if it's stopped), and replies with the result. `/deploy <commit> now` restarts the agent right away if the
change needs a restart; without `now`, the restart waits until the agent is idle, like `make deploy`.

### Deploy or deploy now

Most deploys need only plain `/deploy` (or the **Deploy `<short>`** button). In plain words:
- **Every deploy** restarts the chat bridge (a Telegram reply in progress is cut off) and the job worker (or,
  if a dev job is running, the worker restarts after that job). MCP servers restart when their own files change.
- **The agent** (Remote Control sessions) restarts only when its unit, the active provider's `provider.sh` or
  the host config changed. Plain deploy waits until the agent has been quiet for 10 minutes, then restarts it.
- **Now** (`/deploy <sha> now`, **Deploy `<short>` Now**, `make deploy NOW=1`) changes only that last case:
  the agent restarts right away and an open Remote Control session ends. Use it when you need the change in
  the agent at once; otherwise it makes no difference.

The `/deploy` overview says which of these the commits will trigger (`Restarts`, `Agent`, `Advice`), and the
✅ result says what restarted and what restarts later (with the `now` command if it was deferred).

`/deploy` alone is the one-tap path: it shows where `main` is (short SHA, commit subject, and the full SHA in
monospace, tap to copy), up to 10 commit subjects since the last Telegram deploy (or "nothing new"), a GitHub review
link, and two buttons: **Deploy `<short>`** and **Deploy `<short>` Now**. Each button carries the exact SHA
that was shown, so a commit pushed to `main` after the message can't slip in. A tap starts the build and removes the
buttons, so it can't be tapped twice. Tapping an older message deploys that older commit (a rollback); the
confirmation then says it's older than `main`.

To look up `main`, the bot reads the dev jobs' PR token (`make github-pr-token`, see "Dev jobs") from
`/<name>/secrets/github-pr-token`: its IAM role can read that one parameter and nothing else of the host's. If the
token is missing or GitHub doesn't answer, `/deploy` falls back to the plain reply (last deploy, review link, no
buttons) with a one-line reason. So **deleting the PAT** when you move dev jobs to the GitHub App **removes the
buttons**; `/deploy <commit>` still works. The bot can't use the App key instead: the Lambda runtime has no JWT/RSA
library to sign App tokens.

How it stays safe when the agent writes the code:
- **Validation.** Dev jobs run `make validate` locally, and the host checks the merge result for eligible agent
  PRs before you merge. GitHub Actions checks pushes to `main` outside the documentation filters, and you
  can run it by hand on a branch. See [CI results](ci-results.md).
- **You pick the commit.** Only your allowlisted Telegram account can trigger a deploy, for an exact commit on `main`
  you reviewed. The agent can push code but can't deploy it. GitHub Actions never gets AWS credentials.
- **Only what you merged on GitHub.** The agent's deploy key can push to `main` (a private repo on GitHub Free has no
  branch protection), so the build checks every commit the deploy adds: each one on `main`'s first-parent line since
  the last deploy must be made by GitHub itself (committer `GitHub <noreply@github.com>`, signed with GitHub's
  web-flow key, kept in `terraform/modules/deployer/web-flow.gpg`). The Merge button does that; a `git push` can't,
  and the GitHub App and PR token have no Contents write, so the agent can't merge. Not just the tip: a commit
  pushed to `main` becomes the first parent of your next merge. A rollback or redeploy checks the target commit
  (rollbacks only to commits on `main`'s first-parent line); the first deploy checks only the target. Refused
  deploys name the commits (`/deploy` also warns about them). If `main` was rewritten (it no longer contains the
  last deploy, or the last deploy can't be read), Telegram `/deploy` refuses: review `main`, deploy from the
  laptop (`make deploy`), then `make deploy-mark SHA=<sha>` so Telegram deploys check from that commit on.
  To ship your own direct pushes, review them and run `make deploy-allow SHA="<sha> ..."` (no `SHA` clears the
  list); `make deploy` from the laptop isn't checked. Optional extra layer on GitHub Pro or a public repo: a
  ruleset or branch protection on `main` that blocks direct pushes.
- **The deploy steps aren't in the repo.** A CodeBuild project in a separate stack (`envs/deployer`, applied from
  the laptop only) runs them, so a commit can't change how it's deployed. The permissions boundary lets only the
  bot start builds, and only with a commit, `now` and the chat ID: no overriding the build steps, source or image.
- **Limited permissions.** The deploy role can only change this project's resources. A permissions boundary caps
  every prod IAM role, so a commit can't give the host or the bot more access. Laptop-only: new IAM roles or trust
  policies, the boundary, the deployer itself, new or terminated instances, deleted volumes, inbound ports.
- **No destroys.** If the plan would destroy or replace anything, the deploy stops and tells you to use the laptop.
  (Except the host code bundle in S3, which is replaced on every `host/` change by design.)

One-time setup (laptop):
1. `cp terraform/envs/deployer/backend.hcl.example terraform/envs/deployer/backend.hcl` and the same for
   `terraform.tfvars.example`. Fill in the state bucket and `github_repo`.
2. `make init ENV=deployer && make apply ENV=deployer`. This creates the CodeBuild project and the boundary.
3. `make deploy-key`. This creates a **read-only** GitHub deploy key for CodeBuild (with your `gh`) and keeps the
   private half only in SSM.
4. In `terraform/envs/prod/terraform.tfvars`, set `telegram_deploy = true` and `github_repo = "owner/repo"`.
   Then run `make deploy`. This adds the boundary to the prod roles and turns on `/deploy`. From then on, every
   `make apply` also copies your prod `terraform.tfvars` to SSM, so Telegram deploys use the same settings.
5. Run `make telegram-setup` again to add `/deploy` to the bot's menu. For the Deploy buttons, also store the PR
   token (`make github-pr-token`) if you haven't for dev jobs.
6. Check the guardrails once: `/deploy <commit>` should work, and the IAM policy simulator
   (`.venv/bin/aws iam simulate-principal-policy` on the `remote-agent-wake` role) should deny `codebuild:StartBuild` when
   `codebuild:source.buildspec` is set, and deny it for the `remote-agent-host` role.

Already set up before the merged-on-GitHub check? Run `make apply ENV=deployer` once to turn it on (the check
lives in the deployer stack, so a commit can't change it).

If a deploy fails, forward the ❌ message to the agent in Telegram: it can read the build log with `deploy-logs`
(read-only; it can't start or change deploys).

If a Telegram deploy fails with AccessDenied, the change needs a permission the deployer doesn't have. Deploy it from
the laptop, or add the permission in `terraform/modules/deployer/` (`iam.tf` for the deployer,
`boundary.tf` for the prod roles) and apply `envs/deployer`.
