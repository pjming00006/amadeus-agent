Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## 6. Shipping changes

```mermaid
flowchart LR
  edit["edit host/ or Terraform"] --> validate["make validate<br/>fmt, validate, shellcheck, py_compile, ruff"]
  validate --> apply["make deploy = terraform apply"]
  apply --> s3["host/ zipped to S3<br/>(hash in the key)"]
  apply --> ssmc["/remote-agent/config<br/>/remote-agent/chat"]
  apply --> lam["Lambda code + env"]
  apply --> run["SSM Run Command:<br/>agentctl update"]
  run --> fetch["remote-agent-fetch<br/>S3 → /opt/remote-agent"]
  fetch --> inst["agentctl install<br/>hostname, units, provider_install"]
  inst --> restart{"config / unit / provider<br/>changed?"}
  restart -->|no| keep["leave Remote Control sessions running"]
  restart -->|yes| active{"agent active in last 10 min<br/>(and no --now)?"}
  active -->|no| rs["restart remote-agent.service"]
  active -->|yes| pend["write /run/remote-agent/restart-pending"]
  pend --> idle["idle-check (every 5 min):<br/>restart once quiet 10 min"]
  idle --> rs
  inst --> chatrs["restart remote-agent-chat"]
  inst --> health{"health check:<br/>agent, chat and jobs services up?"}
  health -->|no| rb["roll back to /opt/remote-agent.old<br/>and reinstall it"]
```

**What restarts after a host deploy** (`agentctl install`, run by `make deploy` and Telegram `/deploy`):

| Service | When it restarts |
|---|---|
| `remote-agent-chat` (Telegram bridge) | every deploy while Telegram is enabled; running replies (up to 2) get up to 90 s to finish first (the deploy waits for them), and a chat whose reply is still running then gets "⚠️ Reply interrupted" |
| `remote-agent-slack` (Slack pilot) | every deploy when opted in through the [instance switches](instance-switches.md) or enabled in systemd on a legacy install. Shutdown gives the current operation up to 60 s to finish. Queued turns, interrupted model work and saved replies resume from disk |
| `remote-agent-mail-archive.timer` (forwarded-email archive) | (re)enabled on every deploy; its oneshot service runs the root copy `/usr/local/bin/ra-mail`, so the next run uses the new code |
| `remote-agent-raw-log-retention.timer` (nightly raw CLI log prune) | (re)enabled on every deploy; its oneshot service runs the new bundle's `lib/raw_log_retention.py` at the next run. The install also sets Claude's `cleanupPeriodDays` (no restart) |
| `remote-agent-task-report.timer` (weekly task report) | host install renders the configured time zone into the timer, reloads systemd and restarts the timer |
| `remote-agent-jobs` (dev job worker) | every deploy, unless a job is running: then the worker starts no new job and exits by itself once no job runs, if its code changed |
| `remote-agent-home-line.path` (browser home line outbox) | (re)enabled on every deploy; its oneshot service runs the root copy `/usr/local/bin/ra-homeline`. `ra-homeline --install` restarts `ra-mcp@browser` only when the home line's drop-in or credential changed |
| `ra-mcp@<name>` (shared MCP servers, [MCP.md](../MCP.md)) | when that server's entry, pins or the unit template changed, or it wasn't running; removed/disabled servers are stopped. New chats, tasks and jobs see a newly registered server right away; an open Remote Control session after you start a new one |
| `remote-agent` (agent, Remote Control sessions) | if it wasn't running, or when the hostname, the config, its own unit (`systemd/remote-agent.service`) or the active provider's `provider.sh` changed (other units don't count). If the agent was active in the last 10 minutes, the restart is deferred: `/run/remote-agent/restart-pending` (shown by `make status` and `/host`), and the 5-minute idle-check restarts it once the agent has been quiet for 10 minutes. `make deploy NOW=1` / `/deploy <sha> now` restart right away |

The installed agent unit records the active provider script's checksum. This lets install detect changes
after the bundle is swapped. The first deploy that adds the checksum also triggers the normal restart decision.

`agentctl install` also prints what it did as `RA_DEPLOY <what> <unit>` lines on stdout (`restarted`,
`deferred`, `later` for the job worker after its job, `unchanged`, `not-logged-in`, `stopped`;
`lib/mcp_host/mcp_runtime.py` adds its `ra-mcp@<name>` lines). The Telegram deploy result reads them
(`modules/deployer/deploy_notice.py`: "Restarted → …", "Later → …"). Before the deploy, the `/deploy` overview
forecasts the same from the changed files (wake-bot `src/restarts.py`, from GitHub's compare API) and says
whether `now` is worth it. README "Deploy or deploy now" explains the difference in plain words.

**needrestart never restarts our services.** Ubuntu's needrestart, run after every apt install or upgrade,
used to restart services that hold old libraries: on 2026-12-01 an MCP package install during a deploy restarted
`remote-agent-jobs` mid-job, and the worker's startup sweep marked the job failed. Now `agentctl install` first
writes `host/lib/needrestart.conf` to `/etc/needrestart/conf.d/remote-agent.conf` (never restart `remote-agent*`,
`ra-mcp@*` or `ra-app-*` units, whatever ran apt, unattended-upgrades included), and every apt-get the host code
runs sets `NEEDRESTART_MODE=l` (list only; agentctl `apt_get`, `lib/mcp_host/mcp_runtime.py` `apt_get`). Only the table
above decides restarts; a service picks up upgraded libraries at its next one.

Every host update checks that `remote-agent`, `remote-agent-jobs`, the enabled Telegram bridge
and Slack when explicitly opted in stay up. If that check fails, the host reinstalls the previous
`host/` bundle and leaves the failed bundle in `/opt/remote-agent.bad` when the previous bundle
supports the current channel policy. An explicit switch requires a switch-aware rollback target.
The local switch file and Terraform changes stay in place. Check legacy Slack separately.

`make deploy` runs this from the laptop. Telegram `/deploy <commit> [now]`, or a tap on a Deploy button,
runs the same steps in CodeBuild:

```mermaid
flowchart LR
  ask["you: /deploy"] --> gh["Lambda reads main's head + commits since<br/>last-sha from GitHub (PR token)"]
  gh --> btn["reply: 🚀 Deploy main: &lt;sha&gt;, subjects,<br/>buttons bound to that SHA (HMAC, webhook secret)"]
  btn -->|tap| lam
  you["you: /deploy &lt;sha&gt; [now]"] --> lam["wake-bot Lambda<br/>(allowlisted user only)"]
  lam --> cb["CodeBuild remote-agent-deploy<br/>(envs/deployer, laptop-applied)"]
  cb --> co["clone with read-only key,<br/>check out exact SHA on main"]
  co --> chk["every new first-parent commit<br/>made by GitHub (web-flow signed)?<br/>stop if not"]
  chk --> plan["terraform plan<br/>check resource destruction and the host's Telegram restriction"]
  plan --> ap["terraform apply"]
  ap --> host["start host if stopped,<br/>SSM: agentctl update [--now]"]
  host --> tg["result to Telegram,<br/>last-sha to SSM"]
```

A Deploy button's action is `deploy:<d|n>:<sha>:<mac>` (d waits for idle, n is now): a 72-bit HMAC of the SHA, mode and full overview text under the
webhook secret (Lambda-only), so only the Lambda makes working buttons. A tap also needs the button's exact
label (`Deploy <short>` / `… Now`) and the expected formatting. Older buttons sign only the SHA and mode
and cannot authorize a folded overview. The agent, with the bot token, can
relabel buttons or move them under other messages, but can't offer an SHA the Lambda didn't. Buttons from
before a webhook secret rotation stop working: send `/deploy` again.

The build steps live in `terraform/modules/deployer/deploy.sh`, embedded in the CodeBuild project, not in the
commit being deployed. So does `deploy_notice.py`, which builds the result message for a phone: ✅ with the PR
titles shipped (from the merge commits), what restarted, what restarts later, infra changes in plain words and
how long it took; ❌ with where it stopped, one plain reason, the state it leaves (nothing changed, infra
updated, host rolled back) and the log link. Raw logs stay in the build log (`deploy-logs` on the host).

The compressed build script also embeds the activity schema and the shared
[Telegram delivery rules](chat-channels.md#other-telegram-callers) from the laptop checkout.
CodeBuild runs the embedded copy with isolated Python. To update it, run `make apply ENV=deployer`
from the merged checkout on the laptop before `/deploy <merge sha>`. The host and wake bot
get their copies with the regular deploy. No webhook setup rerun is needed.

CodeBuild and laptop prod applies check the saved Terraform plan before applying it. A
rollback that would restore the host role's Telegram access stops before any changes.
Use the [instance switch instructions](instance-switches.md#aws-access-and-rollback)
when deploying an older checkout from the laptop or intentionally restoring access.

**Only commits merged on GitHub deploy.** The boundary: agents write code, push `agent/*` branches, open and
review PRs; only you click Merge on GitHub and `/deploy`. GitHub enforces the first part only through who may
merge (the App and the PR token have no Contents write, so no API merges), not through branch protection (none on
a GitHub Free private repo): the host's write deploy key can `git push` to `main`. So before planning, the build
runs `check-commits.sh` (also embedded, with GitHub's web-flow keys `web-flow.gpg`, fingerprints pinned in its
header: the 2017 key for old merges and the 2024 key). It accepts a commit only if its committer is
`GitHub <noreply@github.com>` and `git` verifies its signature against those keys: merge, squash and rebase
merges and web edits pass, pushed commits don't. Which commits:

- **Forward deploy** (target descends from `last-sha`): every commit on the target's first-parent line since
  `last-sha`, not just the tip, because a commit pushed to `main` becomes the first parent of the next merge. A
  merge's second-parent side is the PR you reviewed and isn't checked commit by commit.
- **Redeploy or rollback** (target is `last-sha` or on its first-parent line): the target itself. What came
  before it was checked when `last-sha` was deployed. A commit inside a merged PR (off that line) is refused.
- **First deploy** (no `last-sha` parameter): the target itself. `deploy.sh` treats only SSM's
  `ParameterNotFound` as a first deploy; any other error reading `last-sha` stops the build.

Dependabot PRs (`.github/dependabot.yml`) take the same path. Dependabot pushes only its own `dependabot/*`
branches. You merge on GitHub (a web-flow commit), the push to `main` runs `validate`, and you use `/deploy`
if the change needs it. See [Dependabot](../setup/dependabot.md). The weekly `.github/workflows/chrome-pin.yml`
job may only read the repo and open issues.

It fails closed when `main` was rewritten. The write deploy key can force-push `main` to a history without
`last-sha`; the next PR you merge is then a web-flow commit whose first parent nobody checked. So with
`last-sha` set, the build fetches it from GitHub if the clone lacks it, and refuses (Telegram says why) when it's
still missing or `main` no longer contains it. Then: review `main`, deploy from the laptop (`make deploy`), and
run `make deploy-mark SHA=<sha>` (laptop-only: records that commit as `last-sha`, so Telegram deploys check from
there again). The `/deploy` overview says it will refuse and shows no buttons in that case.

GitHub's "update branch" (`PUT /pulls/<n>/update-branch`) also makes web-flow-signed merge commits. GitHub
lists it under *Pull requests: write*, so the PR token can call it on an agent PR; an App needs Contents write
too, which ours lacks. Such a commit lands on the PR branch with the agent's commit as its first parent, so
moving `main` onto it still puts that unsigned first parent on the line the check walks: refused.

The check is offline (git + gpg, no GitHub API, token or rate limit); the API's `verification.verified` would
mean trusting a token-authenticated answer instead of the pinned keys. A refused build fails at the stage
"checking it was merged on GitHub" and its ❌ message lists the commits (short SHA + subject, up to 5) and the
command to allow them. The `/deploy` overview warns ahead of time from the compare API (`verification.verified`
and the committer of each first-parent commit), as a hint only. The escape hatch is laptop-only:
`make deploy-allow SHA="<sha> ..."` writes full SHAs to `/<deployer>/allow-unsigned`, which the build reads and
lets through; no role the agent, the Lambda or the deployer runs as can write it, and the Lambda can't pass
build variables beyond `SHA`/`NOW`/`CHAT_ID`. `make deploy` from the laptop isn't checked (you run it). The
check takes effect with `make apply ENV=deployer`. Optional extra layer: on GitHub Pro (or a public repo), a
ruleset or branch protection on `main` that blocks direct pushes. The deploy role can only touch this project's resources. Every prod IAM role carries the
`remote-agent-boundary` permissions boundary, which the deployer can't change, except the DLM snapshot role:
without the boundary the deployer can't edit it at all, and the boundary needs no snapshot rights.

cloud-init only runs on an instance's first boot (packages, mount the data volume, fetch the bundle).
Everything after that goes through `make deploy`.
