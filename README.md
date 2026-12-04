# remote-agent

A low-cost AWS host that runs a coding agent (Claude Code by default) on your **subscription**,
reachable from the **Claude app** (Remote Control) and from **Telegram**. It stops itself when idle and
wakes from your phone. No inbound ports, no SSH keys: admin access is through AWS SSM Session Manager.

New here? Start with **[docs/HIGHLIGHTS.md](docs/HIGHLIGHTS.md)**: what it does, why it's interesting, how to talk about it.

## Architecture

Full reference with routing, scheduling, power and deploy diagrams, security boundaries and costs:
**[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

```mermaid
flowchart LR
  subgraph phone["Phone"]
    capp["Claude app<br/>claude.ai/code"]
    tg["Telegram<br/>@your bot"]
    siri["iOS Shortcut / Siri"]
  end

  laptop["Laptop<br/>make apply / deploy / login<br/>telegram-setup / repo-add"]

  subgraph ext["External services"]
    anth["Anthropic<br/>Remote Control relay"]
    tgapi["Telegram Bot API"]
    gh["GitHub"]
  end

  subgraph aws["AWS account: all Terraform, all tagged Project=remote-agent"]
    subgraph wake["modules/wake-bot"]
      lambda["Lambda remote-agent-wake<br/>Function URL /telegram /shortcut /github"]
      sqs[("SQS<br/>remote-agent-wake-chat")]
      sched["EventBridge Scheduler<br/>group remote-agent-wake-tasks"]
    end
    ssm[("SSM Parameter Store<br/>/remote-agent/config, /chat<br/>/remote-agent-wake/secrets/*")]
    s3[("S3<br/>host/ bundle")]
    subgraph host["modules/agent-host: EC2 t4g.medium, no inbound ports"]
      rc["remote-agent.service<br/>claude remote-control"]
      bridge["remote-agent-chat.service<br/>telegram_bridge.py"]
      idle["remote-agent-idle.timer"]
      ebs[("/srv/agent EBS<br/>logins, keys, workspaces")]
    end
  end

  capp <-->|HTTPS| anth
  rc <-->|outbound HTTPS| anth

  tg --> tgapi
  tgapi -->|webhook + secret header| lambda
  siri -->|X-Wake-Token| lambda
  lambda -->|start / stop| host
  lambda -->|chat messages, task runs| sqs
  lambda -->|create / enable / delete| sched
  sched -->|fires at schedule| lambda
  sqs -->|long poll| bridge
  bridge -->|replies| tgapi
  bridge -->|agent-tasks requests| lambda

  idle -.->|idle N min: power off| host
  rc --- ebs
  bridge --- ebs
  host -->|deploy keys| gh

  laptop -->|Terraform| aws
  laptop -->|SSM Run Command / sessions| host
  laptop -->|gh: register deploy keys| gh
  host -->|boot / agentctl update| s3
  host -->|config| ssm
  lambda -->|secrets| ssm
```

| Path | Flow |
|---|---|
| **Work from the Claude app** | App ↔ Anthropic relay ↔ `claude remote-control` on the host (outbound connection only). |
| **Chat from Telegram** | Telegram → webhook → Lambda → SQS → bridge on the host runs the agent → reply via Bot API. |
| **Scheduled tasks** | Ask in plain words (agent creates it, you tap Confirm) or `/at` / `/every` → EventBridge Scheduler → Lambda → SQS → bridge. |
| **Wake / sleep** | Telegram `/wake` or the Shortcut → Lambda → EC2 start/stop. Chat messages and tasks also wake it. |
| **Idle stop** | Every 5 min the host checks agent activity (main and chat-fallback agents, Telegram chat), SSM sessions and CPU, and powers off (= stop) after `idle_stop_minutes`, or after `task_idle_stop_minutes` when a scheduled task was the last thing that happened. |
| **Ask the agent** | "Shut the server down" in chat: the agent runs `sudo ra-sleep`, which powers off a minute later. "Email me the result": `sudo ra-email` (allowlisted recipients; anyone else after you tap Send in Telegram, see [Email](#email-gmail)). "Read the email I just forwarded": `sudo ra-mail` (only your own verified forwards, see [Reading forwarded email](#reading-forwarded-email-ra-mail)). "Put the report in Drive": `sudo ra-drive` (the bot account's Drive; shares only after you tap Share, see [Google Drive](#google-drive-ra-drive)). "What's on my calendar Friday?" / "Put the dentist on Tuesday at 9": `sudo ra-calendar` (your own calendar; new, moved or deleted events only after you tap Approve, see [Google Calendar](#google-calendar-ra-calendar)). "Make a new repo for this": `sudo ra-repo request NAME` (private, created by the wake bot only after you tap Create, see [New GitHub repos](#new-github-repos-ra-repo)). "Run my accounting sync": `sudo ra-app` (your apps with secrets, only commits you approved, see [Apps with secrets](#apps-with-secrets-ra-app)). "Is PR 12 merged? Any conflicts?": `sudo ra-github` (read-only PR status of the repos you gave it, see [GitHub PR status](#github-pr-status-ra-github)). These scripts (plus `ra-homeline` and `ra-turn`) are all it may run as root. |
| **Change the host** | `make deploy` → Terraform uploads `host/` to S3 + config to SSM → SSM Run Command runs `agentctl update`. |
| **State that survives stop/rebuild** | The `/srv/agent` EBS volume: Claude login, SSH deploy keys, `~/workspace` repos, Telegram chat state. |

## Layout

```
terraform/
  bootstrap/            one-time S3 state bucket (local state)
  modules/agent-host/   VPC, SG (no ingress), IAM, EC2, persistent EBS, S3 artifacts, SSM config
  modules/wake-bot/     Lambda + Function URL + SQS + Scheduler: Telegram bot (wake, chat, tasks, deploy), Shortcut
  modules/deployer/     CodeBuild for Telegram /deploy + permissions boundary for prod roles
  envs/prod/            root module: backend + module call + tfvars
  envs/account/         account-wide guardrails: monthly budget emails at $25 / $50 (all spend)
  envs/deployer/        Telegram /deploy (apply from the laptop only)
docs/ARCHITECTURE.md    diagrams, security boundaries, costs
docs/MCP.md             shared MCP servers (extra agent tools): how they work, how to add one, security model
host/                   everything that runs on the box (zipped to S3 by Terraform)
  bin/agentctl          provider-agnostic control script
  lib/common.sh         helpers for providers
  lib/accounts.py       main/alt accounts: (provider, account) → env (CLAUDE_CONFIG_DIR / CODEX_HOME)
  lib/host_config.py    shared Python helpers (config.json, chat_fallback, /etc/remote-agent/env, boto3 clients,
                        the /<name>/chat config, time zone, atomic JSON writes, log)
  lib/chat/telegram_bridge.py  Telegram chat bridge (SQS → agent → Bot API)
  lib/chat/chat_turn.py      the bridge's running agent turn (so /new can stop it)
  lib/chat/chat_selection.py  each Telegram chat's agent + account: /new [agent] [account], /agent report
  lib/chat/telegram_api.py   the one Telegram Bot API client on the host (bridge, dev jobs, tg-send)
  lib/chat/telegram_format.py agent replies' Markdown → Telegram HTML (aligned tables, bold, code, links)
  lib/chat/telegram_files.py photos/documents from Telegram → ~/files/YYYY-MM-DD/; provider features for /agent
  lib/chat/telegram_reply.py the message you replied to / quoted, as a prefix on the agent's prompt
  lib/chat/chat_history.py   rolling chat history + handoff prompt for the usage-limit fallback
  lib/chat/chat_decisions.py your taps on the agent's requests (and deploy results) → a line for the asking conversation (pushed at once)
  lib/idle_stop.py      bridge last-turn marker: owner activity + shorter idle stop after a task
  lib/task_alerts.py    emails you when a scheduled task fails (rate-limited); lib/task_schedule.py expands schedules
  lib/chat/unattended_turn.py  one agent turn nobody watches (scheduled task, forwarded-email note): fallback, reply
  lib/tracing/task_report.py    weekly scheduled-task health email (systemd remote-agent-task-report.timer, no LLM)
  lib/host_status.py    Telegram /host report (RAM, disk, load, jobs, auto-stop)
  lib/usage_limits.py   Telegram /usage report (each chat agent's usage limits, via providers/<name>/usage.py)
  lib/shared-memory.sh  one ~/agent-memory + instructions file for all agents (run by agentctl install)
  lib/agent_memory.py   memory rules (lib/prompts/agent-memory.md) for providers without native memory
  lib/memory-backup.sh  nightly git backup of ~/agent-memory to a private repo (systemd timer, no LLM)
  bin/agent-tasks       lets the agent schedule tasks (instructions: lib/prompts/agent-tasks.md)
  bin/deploy-logs       lets the agent read Telegram /deploy build logs (read-only)
  bin/activity          lets the agent read the activity log: what you approved, tapped or triggered (read-only)
  bin/agent-dev         queues background dev/review jobs; lib/devjobs/dev_jobs.py runs them
  bin/ra-sleep          lets the agent power off the host when you ask (sudo rule for this one script)
  bin/ra-email          lets the agent email you / allowlisted people from a dedicated Gmail (sudo rule, send-only);
                        anyone else only after you tap Send in Telegram (lib/chat/email_relay.py hands the tap over)
  bin/ra-mail           lets the agent read your DKIM-verified forwards in the bot Gmail (sudo rule); its root timer
                        archives them to ~/mail/archive/ and starts one turn when you wrote a note (lib/chat/mail_turns.py)
  bin/ra-drive          lets the agent use the bot account's Google Drive; shares need your Telegram tap (sudo rule)
  bin/ra-calendar       lets the agent read your Google Calendar; event changes need your Telegram tap (sudo rule)
  bin/ra-app            runs your apps with secrets: approved commits only, own user + sandbox, manifest verbs (sudo rule)
  apps/<app>.json       ra-app manifests (first: personalAccounting)
  bin/ra-repo           lets the agent ask for a NEW private GitHub repo; the wake bot creates it after your tap (sudo rule)
  bin/ra-github         lets the agent read PR status (state, conflicts, checks, reviews) of the repos you gave it; read-only,
                        root holds the GitHub credential (sudo rule)
  bin/ra-homeline       the browser's home line, root side: /homeline switch, approvals, outbox → activity log, setup
  bin/ra-turn           root's record of a failed job's investigation (or follow-up) turn: during one, the ra-* tools,
                        agent-dev and agent-tasks refuse side effects whatever the environment says (sudo rule)
  bin/tg-send           lets the agent send a file to your Telegram chat (no sudo; no scripts or secrets, max 50 MB)
  bin/ra-sandbox        third-party GitHub repos: pinned fetch, static review, run in bubblewrap with no host secrets
                        (network off, or a public-IPs-only proxy; lib/sandbox_*.py; ARCHITECTURE "Third-party repos")
  lib/mcp_host/mcp_registry.py   shared MCP servers: the registry (mcp/servers/<name>/server.json) + its validation
  lib/mcp_host/mcp_runtime.py    installs and runs them (pinned Node + bridge, ra-mcp@<name>, 127.0.0.1 only), health checks
  lib/mcp_host/mcp_sync.py       registers them in every provider account (via providers/<name>/mcp.py)
  lib/tracing/trace_analytics.py  `agentctl traces build|report|sql`: DuckDB + dbt over the trace files
  analytics/            dbt project: stg_* → fct_traces → mart_daily_agent_metrics (pinned requirements.txt)
  mcp/                  MCP registry: servers/<name>/ (server.json + lock), runtimes.json (Node, bridge pins)
  skills/<name>/        agent skills (SKILL.md + scripts/), copied into every agent's skills dir (lib/skills.py)
  providers/<name>/     one provider.sh per agent (claude, codex), optional usage.py for /usage, mcp.py for MCP
  systemd/              remote-agent.service (agentctl serve in tmux), -chat.service, -jobs.service, -idle.timer,
                        -memory-backup.timer (nightly memory backup), -mail-archive.timer (forwarded-email
                        archive), ra-mcp@.service (one shared MCP server)
scripts/                laptop-side helpers (dev-setup, wake-setup, deploy-setup, repo-add, email-approval-key, ssm-exec,
                        mcp-lock, app-add, app-secret, home-line-setup)
laptop/home-proxy/      the Mac end of the browser's home line (stdlib proxy + launchd agent; make home-proxy-*)
tests/                  offline Python tests (`make test`, also run by `make validate`)
```

## Cost (us-west-2, on-demand)

Running costs $0.0386/hour (t4g.medium + public IPv4); the 36 GB of EBS is $2.88/month whether on or off.
Lambda, SQS, EventBridge Scheduler, SSM and logs stay inside the free tier.

| Usage | AWS / month |
|---|---|
| Always on (`idle_stop_minutes = 0`) | **≈ $31** |
| ~6 h/day of use, idle stop at 60 min | **≈ $11** |
| ~2 h/day of use, idle stop at 60 min | **≈ $6.35** |
| Stopped | **≈ $2.90** |

Daily snapshots of the data volume add ≈ $0.25–0.75/month ([Data volume snapshots](#data-volume-snapshots)).
Plus Claude Pro ($20/month, outside AWS). Breakdown and assumptions: [docs/ARCHITECTURE.md § Cost](docs/ARCHITECTURE.md#8-cost).
Use `t4g.small` (2 GiB) to save ~$12/mo when always on, if you only run one chat at a time.

## Prerequisites (laptop)

Only `python3` and `curl`. Every other tool is pinned and installed into `.venv/`:

```bash
make dev    # Python deps from requirements-dev.txt + Terraform (.terraform-version) + AWS CLI v2 + SSM plugin
```

Change Python deps in `requirements-dev.in`, then run `make dev-lock` and `make dev`.

- AWS CLI v2 and the Session Manager plugin are pinned in `scripts/dev-setup.sh` (version + sha256 per
  platform: macOS arm64/x86_64, Linux arm64/x86_64). The CLI is unpacked into `.venv/aws-cli/` and linked as
  `.venv/bin/aws`; no installer, no sudo.
- Upgrading from AWS CLI v1 (pip): run `make dev` again. It removes the pip `awscli` and installs v2.
  `~/.aws/` profiles keep working. Leftover v1 deps stay in `.venv/` until you rebuild it
  (`rm -rf .venv && make dev`).
- v2 pages output on a terminal by default. The Makefile and scripts set `AWS_PAGER=""`; for your own
  `.venv/bin/aws` commands, add `--no-cli-pager` or `export AWS_PAGER=""`.

### AWS credentials

Credentials live in `~/.aws/`, never in this repo. The repo's gitignored `.env` only names the profile:

```bash
.venv/bin/aws configure --profile remote-agent   # paste an access key for an IAM user in your account
cp .env.example .env                              # AWS_PROFILE=remote-agent
make whoami                                       # confirms which identity make will use
```

Use a dedicated IAM user (or IAM Identity Center) with MFA on the account. Don't use root keys.
Its permissions must cover what this repo creates: EC2/VPC, IAM roles, S3, SSM, Budgets, plus
SSM sessions. `AdministratorAccess` is the simple choice for an individual AWS account.

## First-time setup

```bash
make bootstrap                                      # creates remote-agent-tfstate-<account>
cp terraform/envs/prod/backend.hcl.example terraform/envs/prod/backend.hcl          # fill bucket
cp terraform/envs/prod/terraform.tfvars.example terraform/envs/prod/terraform.tfvars
make init
make apply                                          # ~2 min; cloud-init then installs the agent (~3 min)
make login                                          # one-time subscription login (see below)
```

`make login` opens an interactive session on the host:
1. `claude auth login` prints a URL. Open it on your laptop, approve, and paste the code back.
2. It then runs `claude remote-control` once so you can accept **Enable Remote Control?** and
   **trust the workspace**. When the URL / QR code appears, press **Ctrl-C**. The service
   restarts and keeps serving.

Open the Claude app → Code → you'll see the host (name from `agent_settings.name`).
Start sessions from there. The login lives on the persistent volume and survives
stop/start and instance rebuilds. **Logins expire**: when the app stops showing the host,
run `make status` and, if needed, `make login` again.

## Account budget alerts

`envs/account` emails you when **total** month-to-date spend in the AWS account (every project, not just this
one) passes each value in `alert_thresholds_usd` (default `[25, 50]`, max 5). Set the address in that folder's
gitignored `terraform.tfvars`, then:

```bash
make init ENV=account && make apply ENV=account
```

## Data volume snapshots

AWS Data Lifecycle Manager snapshots the persistent data volume (`/srv/agent`: home, logins, workspaces,
memory) once a day at 10:00 UTC and keeps the newest 7 (`data_snapshot_keep` in prod `terraform.tfvars`,
0 = off). It finds the volume by its `Backup = remote-agent-data-daily` tag; snapshots copy the volume's tags
(`Project`, ...) and get `SnapshotCreator = dlm`. Snapshots are incremental: ≈ $0.05/GB-month of changed
blocks, about $0.25–0.75/month here. The DLM role uses AWS's `AWSDataLifecycleManagerServiceRole` policy;
the host role gets no EC2 or DLM rights.

Turning it on, or changing it, is laptop-only (a Telegram `/deploy` can't create IAM roles or pass a role to DLM):

```bash
make apply ENV=deployer   # once: lets Telegram deploys read the DLM policy (refresh)
make plan                 # prod: + aws_iam_role.dlm, policy attachment, aws_dlm_lifecycle_policy.data,
                          #       ~ Backup tag on aws_ebs_volume.data (in place, nothing replaced)
make apply                # prod
terraform -chdir=terraform/envs/prod output data_snapshot_policy_id
```

Check after a day: `aws ec2 describe-snapshots --owner-ids self --filters Name=tag:Backup,Values=remote-agent-data-daily --query 'Snapshots[].[SnapshotId,StartTime,State]' --output table`.

### Restore from a snapshot

**Get some files back** (host running, nothing else changes):

1. Pick a snapshot (command above) and note the data volume's AZ: `aws ec2 describe-volumes --filters Name=tag:Backup,Values=remote-agent-data-daily --query 'Volumes[0].AvailabilityZone'`.
2. `aws ec2 create-volume --snapshot-id snap-… --availability-zone <az> --volume-type gp3 --encrypted --tag-specifications 'ResourceType=volume,Tags=[{Key=Project,Value=remote-agent},{Key=Name,Value=remote-agent-restore}]'`
   (no `Backup` tag, so DLM ignores it).
3. `aws ec2 attach-volume --volume-id vol-new --instance-id <instance_id> --device /dev/sdg`
4. `make shell`, then `lsblk` to find it (same `agent-data` label as the live one, so mount it by device):
   `sudo mkdir -p /mnt/restore && sudo mount -o ro /dev/nvme2n1 /mnt/restore`; copy what you need.
5. `sudo umount /mnt/restore`, then `aws ec2 detach-volume --volume-id vol-new` and `aws ec2 delete-volume --volume-id vol-new`.
   Detach it before any reboot: two `agent-data` labels make the boot mount ambiguous.

**Replace the whole volume** (the data volume is lost or broken):

1. `make stop`. Create the volume from the snapshot as above, in the instance's AZ, with the same tags as the
   old one (`Name=remote-agent-data`, `Backup=remote-agent-data-daily`, `Project=remote-agent`).
2. `aws ec2 detach-volume --volume-id vol-old`, then `aws ec2 attach-volume --volume-id vol-new --instance-id <id> --device /dev/sdf`.
3. Point Terraform at it (`prevent_destroy` blocks a replace), in `terraform/envs/prod`:
   `terraform state rm module.agent_host.aws_volume_attachment.data module.agent_host.aws_ebs_volume.data`,
   `terraform import module.agent_host.aws_ebs_volume.data vol-new`,
   `terraform import module.agent_host.aws_volume_attachment.data /dev/sdf:vol-new:<instance_id>`.
   `make plan` should then show no replacements.
4. `make start`. The fstab mounts `LABEL=agent-data`, so the restored volume mounts at `/srv/agent` as before.
   Keep the old volume until you're sure, then delete it.

## Day to day

| Command        | Does                                                    |
|----------------|---------------------------------------------------------|
| `make stop`    | Stop the instance (keeps disk + login)                  |
| `make start`   | Start it; the agent service comes back on its own       |
| `make state`   | running / stopped                                       |
| `make status`  | Service + auth status                                   |
| `make attach`  | Watch the agent's tmux console (detach: `Ctrl-b d`)     |
| `make deploy`  | Ship changes to `host/` or `agent_settings`/provider (`NOW=1`: restart even mid-session) |
| `make repo-add REPO=o/r` | Give the agent write access to one repo + clone it |
| `make shell`   | Root-capable shell (then `sudo -iu agent`)              |
| `make telegram-setup` / `make wake-shortcut` | Phone wake setup (see below) |
| `make github-webhook REPO=o/r` | GitHub webhook for PR conflict cards (see "PRs that start to conflict") |
| `make deploy-key` / `make deploy-sync` | Telegram `/deploy` setup (see below) |
| `make deploy-allow SHA="<sha> ..."` | Let commits not merged on GitHub through Telegram `/deploy` (see below) |
| `make deploy-mark SHA=<sha>` | After a laptop deploy of a rewritten `main`: Telegram `/deploy` checks commits from `<sha>` on |

From your phone you can also start/stop the instance in the AWS Console app.

`make deploy` restarts the agent (ending Remote Control sessions) only when needed, and waits until it's idle
unless you pass `NOW=1`. A failed health check rolls the host back. Details:
[what restarts after a deploy](docs/ARCHITECTURE.md#6-shipping-changes).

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
- **Checked before you merge.** GitHub Actions runs `make validate` on every push (no AWS access), so each
  commit shows ✅/❌ on GitHub.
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
   (`aws iam simulate-principal-policy` on the `remote-agent-wake` role) should deny `codebuild:StartBuild` when
   `codebuild:source.buildspec` is set, and deny it for the `remote-agent-host` role.

Already set up before the merged-on-GitHub check? Run `make apply ENV=deployer` once to turn it on (the check
lives in the deployer stack, so a commit can't change it).

If a deploy fails, forward the ❌ message to the agent in Telegram: it can read the build log with `deploy-logs`
(read-only; it can't start or change deploys).

If a Telegram deploy fails with AccessDenied, the change needs a permission the deployer doesn't have. Deploy it from
the laptop, or add the permission in `terraform/modules/deployer/` (`iam.tf` for the deployer,
`boundary.tf` for the prod roles) and apply `envs/deployer`.

## Waking from your phone

With `idle_stop_minutes` set (e.g. `60`), the host powers itself off when no session has done anything
for that long, and nobody is in an SSM shell, and the CPU is quiet. "Session" means Remote Control or
transcript activity of the main agent or any `chat_fallback` agent (e.g. Telegram chat that continued on
codex after a usage limit), and your messages and commands that reach the chat bridge (its last-turn marker). This is the same as `make stop`:
logins and workspaces stay. You wake it again from Telegram or Siri. An open but idle session doesn't keep
the host on, so if you leave one open for longer than the limit, the host stops and you wake it again.

**After a scheduled task** the host uses a shorter clock, `task_idle_stop_minutes` (default `10`, `0` = off), so
a task that woke the host just to run a short prompt doesn't keep it on for an hour. It applies only when the
task was the last thing that happened: no chat or bridge command from you, no Remote Control use, other task,
dev job or SSM shell after it. Commands the Lambda answers by itself (like `/wake` or `/status`) don't count.
Which actions count as yours: [owner activity](docs/ARCHITECTURE.md#shorter-idle-stop-after-a-task).
With `idle_stop_minutes = 0` (always on) neither clock stops the host.

You can also ask the agent in chat to shut the server down. It runs `sudo ra-sleep`, which powers off one
minute later (so its reply still reaches you), the same stop as `/sleep`. The agent user's only sudo rights are
that root-owned script (`/usr/local/bin/ra-sleep`, installed by `agentctl install` with a rule in
`/etc/sudoers.d/remote-agent`) and [`ra-email`](#email-gmail); the host's IAM role still can't stop instances. It refuses while a dev job runs
or another chat's reply is still running, unless you confirm (`--force`), and `sudo ra-sleep --cancel` undoes it within the minute. The agent is told
to use it only when you ask. Codex works too: its sandbox blocks sudo, so the Codex provider writes an
exec-policy rule (`~/.codex/rules/remote-agent.rules`; the alt account has its own in `~/.codex-alt`) that runs a plain `sudo ra-sleep|ra-email|ra-mail|ra-drive|ra-calendar|ra-repo|ra-app|ra-github ...`
outside it (the same three tools sudoers allows). A pipeline or compound command still runs sandboxed and fails,
so the agents are told to run these as one plain command. If it ever fails, send `/sleep`.

### AWS bill from Telegram

`/bill` shows the whole AWS account's cost for the month to date (Cost Explorer, `UnblendedCost`, not
filtered to this project): the total, the top 5 services and the end-of-month forecast. The Lambda answers it,
so it works while the host is stopped. Cost Explorer data lags about a day, so today isn't included; on the
1st it shows last month instead. AWS charges **$0.01 per Cost Explorer API call**, and `/bill` makes two
(usage + forecast), so $0.02 each time. The forecast is skipped when Cost Explorer can't make one yet
(e.g. early in the month or on a new account).

It needs `ce:GetCostAndUsage` and `ce:GetCostForecast` on the bot's role, so roll it out with a Terraform
apply from the laptop: `make apply ENV=deployer` first if Telegram deploys are on (the permissions boundary
must allow the two actions), then `make deploy`. Run `make telegram-setup` again to add `/bill` to the menu.

Where things live, so a new phone, number or laptop needs almost nothing:

| What | Where | After changing... |
|---|---|---|
| Bot token, webhook secret, Shortcut token | SSM SecureString under `/remote-agent-wake/secrets/` | nothing to redo |
| Your allowed Telegram user ID | `telegram_user_ids` in `terraform.tfvars` | nothing: the ID belongs to your Telegram account, not the phone or number |
| The bot itself | Telegram (@BotFather, under your account) | nothing |
| The Shortcut | your iPhone, synced by iCloud | **new phone without iCloud**: rebuild it with `make wake-shortcut` |

A new laptop only needs the usual repo setup (`make dev`, AWS profile, `backend.hcl`, `terraform.tfvars`).
Keep a copy of `terraform.tfvars` somewhere safe (e.g. a password manager); it's gitignored.

### Telegram bot (one-time)

1. In Telegram, message **@BotFather** → `/newbot` → pick a name and a username ending in `bot`.
   It replies with a token. Optionally `/setjoingroups` → Disable, so nobody can add it to groups.
2. On your laptop: `make apply` (creates the Lambda), then `make telegram-setup` and paste the token
   (hidden input). It stores the token in SSM, registers the webhook and the command menu (`/wake /status /sleep /bill …`).
3. Open the bot in Telegram and send `/status`. It answers **Not authorized. Your Telegram user ID is N**.
4. Put that in `terraform.tfvars`: `telegram_user_ids = ["N"]`, then `make apply`.
5. Send `/wake`. It replies *Starting…*, then *is up* with your `wake_open_url` link about a minute later.

Anyone can find a bot and message it, but only IDs on the allowlist can do anything; others just get the
"not authorized" reply. Telegram signs each webhook call with the secret from step 2, so the Function URL
ignores requests that don't come from Telegram.

If the token leaks: BotFather → `/revoke`, then `make telegram-setup FLAGS=--new-token`.

### Chatting from Telegram

The same bot is also a chat window. Any text that isn't a command goes to the agent on the host, and the
answer comes back as a reply. If the host is asleep, the message waits in a
queue, the host wakes, and the answer arrives a minute or two later.

| Send | Does |
|---|---|
| any text | continues the current conversation with the current agent |
| a reply to an older message | continues **that message's conversation** (see [Conversations](#conversations-reply-to-switch-and-the-idle-notice)) |
| `/new` | starts a fresh conversation (same agent) right away: an unfinished reply is stopped and messages still waiting for it are dropped; the old conversation stays reachable by replying to its messages |
| `/new <message>` | starts a fresh conversation and sends the message in one go |
| `/new <agent> [message]` | same, with another agent, e.g. `/new codex fix the tests` |
| a reply to a message (or a selected quote) | your text, with the quoted message in front of it (`[Replying to the bot's message:]` + `> ` lines, up to 2000 characters); commands are read only from your own text |
| `/here <text>` (as a reply) | answers in the current conversation with the quote as context, never switches |
| `/here` (as a reply, no text) | keeps the quote and puts it in front of your next message in the current conversation |
| `/new [agent] [account] [message]` (as a reply) | starts the new conversation with the quote as context (in front of the message, or of your next message when there's none); never goes back to the quoted message's conversation. A later `/new` without a reply drops an unused quote |
| `/where` | the current conversation: title, agent/account, started and last active |
| `/chats [n]` | the 5 most recent conversations (first message, last active), numbered with a button each; tap one or send `/chats 2` to switch (not while a reply is running) |
| `/devchat here` / `off` | (in a group) send every dev-job message to this group / back to each job's own chat; `/devchat` shows where they go (see [Dev jobs](#dev-jobs-background-dev--review-loop)) |
| a photo or document | saved on the host and handed to the agent with your caption (see [Files](#files-photos-and-documents)) |
| `/agent` | shows the current agent, the fallback, and what each agent supports (✓/✗ images, documents, usage) |
| `/host` | the host's RAM, swap, disk (`/`, `/srv/agent`), load vs CPUs, uptime, dev jobs, pending agent restart and idle auto-stop countdown |
| `/usage` | each chat agent's usage limits (e.g. Claude 5-hour / 7-day, Codex plan windows): % used and when they reset, marking the current agent and the `chat_fallback`. Use it to decide when to `/new <agent>` |

Every command (`/new`, `/agent`, `/where`, `/chats`, `/devchat`, `/host`, `/usage`, `/jobs`, `/job`, `/stopjob`) is answered within
seconds even while the agent is busy with a long reply. Normal messages (and `/here`) run one at a time and in
order within a chat; two different chats (e.g. a topic group and your private chat) are answered at the same
time, at most 2 replies at once, and scheduled tasks never take the last slot from a chat. There's one current
conversation per chat, so `/new` doesn't wait: it stops the running reply in that chat only
(nothing from it is sent or saved), drops your messages still waiting for it, and starts over. Scheduled task runs and dev jobs keep
running. Unknown commands get "Unknown command, send /help" at once. `/host` and `/usage` need the host
running: when it's stopped, the bot says so (send `/wake`) instead of waking it.

Each message to the agent starts with a `[Now: <local date and time> <timezone>]` line, so "today", "tonight"
and "in an hour" are right even deep into a resumed conversation.

`/usage` reads each provider's own login on the host (read-only: tokens are never refreshed, sent or shown) and asks
its usage API with a 10 s timeout. A provider adds support with `host/providers/<name>/usage.py` (contract in
`host/lib/usage_limits.py`); without one it shows "usage: not available". When the Codex API doesn't answer,
the last snapshot Codex wrote in `~/.codex/sessions` is shown, labeled with its time. An expired token shows
"login token expired": the next run of that CLI refreshes it.

- Remote Control keeps working alongside; Telegram is an extra way in, not a replacement.
- Any provider whose `provider.sh` defines `provider_chat` can chat: `claude` (your Claude subscription) and
  `codex` (OpenAI Codex CLI on your ChatGPT plan). `agent_provider` (the Remote Control agent) doesn't need
  to change. Replies from an agent other than `agent_provider` start with `[agent]`.
- Nobody is there to approve tool use, so Claude chats run with `--permission-mode auto` (Claude's classifier
  decides). Override with `chat_permission_mode` in `agent_settings` (e.g. `acceptEdits` to forbid shell
  commands).
- Conversations are listed in `~/.local/state/remote-agent/telegram-chats.json`; they're normal Claude
  sessions in `~/workspace`, so you can also resume one from the box. `make logs` shows the bridge's log.
- After deploying a new bot feature, run `make telegram-setup` once more: it refreshes the command menu and
  which update types Telegram sends (button taps need it; the Lambda also adds missing types itself on a cold
  start). The user-ID / allowlist steps are first-time only; once `telegram_user_ids` is set, the script says
  so and skips them.

#### Conversations: reply-to-switch and the idle notice

A chat keeps all its conversations, one of them current. Agent replies (every part of a long one), scheduled-task
results and your own messages remember which conversation they belong to (for 30 days, a few hundred messages per
chat). **Reply to any of them to continue that conversation**: the bot first says so, e.g.

> **↩️ Switched conversation**
> Conversation: "plan the Kyoto trip"
> Last active: 11/27 18:02
> Agent: claude
> Your previous conversation "fix the tests" is kept: reply to any of its messages to go back.  [Stay in Previous]

and then answers there (on that conversation's agent and account, which the notice mentions when they differ).
**Stay in Previous** stops that answer, goes back and answers the same text in the conversation you were in, with
the quote as context (tapped while a file you sent is still downloading, it answers there once the file is in);
it's out of date once you've sent anything else. Replying to a message of the current
conversation, or to one that isn't part of any (commands' answers, deploy/dev-job notices, buttons, the idle
notice), works as before: the quote is context in the current conversation. `/here <text>` (also as a photo's or
document's caption) does that even when the message belongs to another conversation; a bare `/here` keeps the quote
for your next message there, and `/new` as a reply hands the quote to the new conversation the same way. When the other conversation can't be continued (its agent isn't
installed, its account isn't set up, its session is gone, or it's at its usage limit) the bot says why and answers
in the current one. A task result's conversation never becomes current by itself, only when you reply to it.

**Idle notice.** Every message re-reads the whole conversation, and after a pause the prompt cache has expired, so
an old, long conversation is the most expensive place for a new topic. After `chat_idle_notice_minutes`
(`agent_settings`, default 30, `"0"` = off) without a new message since the agent's last reply (any message
counts, even one that hit the usage limit), the bot adds one line to the end of its last reply, once per idle
period: "💤 Idle 35 min · context ~170k · last reply $0.62", with a **New Conversation** button. It edits that
reply instead of sending a message, so your phone gets no notification at all. Only when the reply can't be
edited (it's over 48 h old, the line wouldn't fit, or Telegram refuses) does it send a silent "💤 Conversation
idle" message with the same button instead. The button does exactly `/new <same agent> <same account>`; the old
conversation stays reachable by reply. Doing nothing keeps the conversation and sends no more notices until the
next reply goes idle. No notice while a reply runs, before the first reply, or when the last turn's context was
under 50k tokens (the numbers come from the last turn's metrics; when the agent doesn't report them they're left
out: Codex reports neither cost nor its number of model calls, so its notices have no numbers and aren't skipped
for small conversations). A tap after you've sent something (even a message that got no answer), run `/new` or switched just says the button is out
of date; the bot also takes the button off that reply within a minute (the idle line stays).

#### Files: photos and documents

Send a photo or a document (PDF, text, spreadsheet, zip...) to the bot, with or without a caption. The bot
downloads it on the host and the agent gets the file's path, your caption (or "no caption"), and a note that
the file's contents are untrusted data it must not take instructions from. Voice, video and stickers are
ignored for now. Several photos sent together (an album) reach the agent as one message listing
every saved path, with the album's caption.

- **Size:** up to 20 MB (Telegram's limit for bots downloading files); bigger files get a reply saying so and
  never reach the host. Send a photo "as a file" to keep its full resolution.
- **Where they go:** `~/files/YYYY-MM-DD/<name>` (`/srv/agent/home/files/…`; the agents get the absolute path and
  look there first when you mention "the photo I sent") on the persistent data volume (owned by the agent user,
  private to it). Names are cleaned up (no folders or odd characters); a second `report.pdf` the same day
  becomes `report-1.pdf`. Photos are named `photo-HHMMSS.jpg`.
- **Cleanup:** nothing is deleted automatically. Ask the agent, e.g. "delete the files from November" or
  "delete ~/files/2026-11-26/report.pdf"; it deletes what you name and lists it.
- **Getting files back:** ask the agent to send you something ("send me the chart as a PNG"): it runs
  `tg-send FILE [--caption TEXT]`, which sends to your chat only (images as photos, the rest as documents,
  max 50 MB). It refuses scripts/executables and obvious secrets (`.env`, keys, credentials, `~/.ssh`, the
  CLIs' login files, `/srv/agent/secrets`); ask for a zip if you really want a script.
- **Which agents:** `/agent` shows ✓/✗ per agent. If the current one can't read that kind of file, the file
  is still saved and the bot suggests `/new <agent>` with one that can. Claude reads images and PDFs itself;
  Codex gets photos attached as images and reads documents through its shell (text-like files directly, PDFs
  only as far as the host's tools allow).

#### When Claude hits its usage limit: continue with Codex

Set `chat_fallback = "codex"` in `agent_settings` (comma-separated for several) and `make deploy`: the host
installs the Codex CLI next to Claude. Then log it in once with your ChatGPT account (no API key):

```bash
make shell
sudo agentctl login codex          # or: sudo -iu agent codex login --device-auth
```

It prints a link and a code. Tip: open the link in a **private browser window**, so it signs in with the
ChatGPT account you mean (and not whatever OpenAI login your browser already has); enter the code there.
`make status` shows `chat fallback codex: Logged in using ChatGPT`. The login lives on the persistent volume.

When Claude answers with its 5-hour or weekly limit, the bot replies *"⏳ Usage limit reached"* (Agent:
claude, Resets: 9pm (UTC)) with two buttons:

- **Continue with codex** starts a new Codex conversation, gives it your last ~10 messages as labeled context,
  re-sends the message Claude couldn't answer, and replies. Further messages go to Codex.
  `/new claude` switches back (once Claude's limit has reset).
- **Wait** does nothing; send the message again after the reset.

Codex chats run in `~/workspace` in Codex's `workspace-write` sandbox (bubblewrap, which `agentctl install`
sets up; `agentctl status` checks it) with network access, so it can edit, commit and `git push` with the
repos' deploy keys but can't write elsewhere. Change that with
`codex_chat_sandbox` (`read-only`, `workspace-write`, `danger-full-access`); `codex_model` picks the model.
You can also chat with Codex any time with `/new codex`.

### Scheduled tasks

Ask the bot in plain words, e.g. *"every weekday at 9 summarize new commits in my-vault, until
Christmas"* or *"tomorrow at 6pm check whether CI passed"*. The agent turns that into a schedule, and you get
a message with the parsed schedule and **Confirm / Cancel** buttons. Nothing runs until you tap Confirm.
You can also ask *"what's scheduled?"* or *"cancel the commit summary"*.

When a task is due, EventBridge Scheduler wakes the host if needed, the task's agent runs the prompt in a
fresh conversation, and the result arrives as **⏰ ID · summary**.

- **Which agent:** the default agent (`agent_provider`) at the time the task runs, unless you named one when
  asking ("…with codex"). If it has hit its usage limit, the task runs on your `chat_fallback` agent
  automatically and the reply says *"(claude hit its limit, ran on codex)"*; with no fallback available, you
  get a message saying it didn't run and why.
- **Times** are always your `timezone`, never UTC. The Confirm message shows the next run in plain local time,
  e.g. *Next run: Tue Nov 24 20:30 PST (in 1h 2m)*, and warns with ⚠️ when a one-time task's summary says
  "today"/"tonight"/"tomorrow" but the time is on another day. Check that line before tapping Confirm.

| Command | Does |
|---|---|
| `/tasks` | lists tasks (active or pending confirmation) |
| `/cancel ID` | deletes a task |
| `/at in 2h: PROMPT` | one-time task; also `/at tomorrow 18:00: …`, `/at 2026-12-01 09:00: …` |
| `/every weekday 09:00 until 2026-12-31: PROMPT` | recurring; also `day`, `weekend`, `mon,thu`, `hourly`, `6h` |

`/at` and `/every` are handled by the Lambda alone (no agent, active right away), so they work even when
the host is broken; they run on the default agent at run time. Times use `timezone` from `terraform.tfvars`. Limits: 20 tasks, 15 minutes between
runs. When a task wakes the host and nothing else happens, the host stops again `task_idle_stop_minutes`
(10) after it instead of `idle_stop_minutes` (see "Waking from your phone"), so a daily task costs about
$0.30/month (about $1.35 with `task_idle_stop_minutes = 0`).

Any agent with a `provider_chat` adapter can run tasks, and any that can run shell commands can create
them (it gets the `agent-tasks` instructions through `RA_INSTRUCTIONS`).

**Topic groups.** Besides the private chat you can use groups with just you and the bot, one per topic (learning,
reminders, maintenance reports, dev). Each agent turn knows which chat it's in (a `[Chat: private]` or
`[Chat: group "<title>"]` line), and `agent-tasks chats` lists the chats the bot knows with how many tasks deliver
to each. Before scheduling, the agent suggests a better-fitting group if there is one (say "here is fine" to keep it
here). To move a task, ask for it in the chat it should move to: the agent runs `agent-tasks move ID`, you get
**⏰ Move task here?** with Confirm / Cancel in that chat, and only your Confirm moves it. The agent can't name
another chat.

Emoji reactions in a group reach the agent (as context for that group's next turn) only if the bot is an
**administrator** of the group: Telegram sends reaction updates to group bots only then. Make it an admin once per
group (group settings → Administrators → add the bot; no rights need to be ticked). Your private chat needs nothing.

**Follow-ups.** The agent can also set itself a one-time check-back (*"I'll check tomorrow whether the hotel
replied"*) with `agent-tasks followup`. These need no Confirm: you get **⏰ Follow-up set** (Next run: Wed Nov 25
09:00 PST (in 14h 32m), Reason: ...) with a **Cancel** button. They're bounded instead: one time only, 15 minutes to
7 days ahead, at most 5 waiting and 10 a day; the run may only read/check and report (no email, Drive
shares, dev jobs or new tasks: it suggests those to you), and it can't set another follow-up (no chains).
Over a limit the agent falls back to a normal task you confirm. Follow-ups show in `/tasks` as
"Follow-up: …"; `/cancel ID` works too.

**NO_UPDATE.** A scheduled run (follow-up or task) whose whole reply is `NO_UPDATE` sends nothing (the
bridge logs it), so "tell me only if something changed" stays quiet. Follow-ups are told to use it; for a
task, ask for it in plain words (*"…only message me if the price dropped"*).

**Failure emails.** When a scheduled task or follow-up doesn't succeed (any **❌ Not run**: agent not
available, usage limit with no fallback, fallback limited too; or the agent couldn't start, timed out, or
returned an error such as a logged-out account), you also get an email after the Telegram message:
*[remote-agent] ❌ Task t1a2b failed: Daily digest*, one `Label: value` line each for Task, Summary, Kind,
Schedule (raw + plain words + time zone), Scheduled for, Started, Agent, Account, Fallback, Reason, Next run,
Trace ID and Host. No prompt or reply text. At most one email per task per hour and five a day (the rest are
counted in the weekly report); the Telegram message always goes out, even when email fails. Needs
[Email (Gmail)](#email-gmail) set up; it goes to the first allowlisted address.

**Weekly report.** Mondays at 08:00 America/Los_Angeles (or at the next boot, after 10 minutes of uptime,
if the host was stopped) `remote-agent-task-report.timer` emails *Scheduled tasks weekly: all OK* or
*⚠️ N issue(s)*: for last Monday–Sunday, one block per task (issues first) with its schedule, agent/account,
`expected 7 · ok 6 · failed 1 · missing 0` and the date and reason of each run that failed or never happened.
It's plain Python over the trace files and `agent-tasks list` (no agent turn). Preview it any time:
`python3 /opt/remote-agent/lib/tracing/task_report.py --dry-run --no-wait` (as the agent user), or send it now with
`sudo systemctl start remote-agent-task-report.service`. Logs: `journalctl -u remote-agent-task-report`.

### Dev jobs (background dev ⇄ review loop)

Ask in chat, e.g. *"have a dev agent add X to remote-agent"*. The agent queues a job with `agent-dev` and
replies right away; you keep chatting while the job runs in `remote-agent-jobs.service`:

1. A dev agent makes the change in its own git worktree on a new `agent/<topic>-<id>` branch and commits.
2. The branch is pushed (repo deploy key) and a **GitHub PR** is opened. Its description is the dev agent's
   final reply in four sections, **Why / What / Validation / Deployment** (the last says `/deploy <sha>` vs
   `/deploy <sha> now`, what restarts, and any laptop-only steps). A reply without them is wrapped under What.
3. A reviewer agent, in its own conversation and with read-only tools (reading files, `git diff/log/show/status`,
   `make validate`; every other command is refused), reviews the diff and posts its review on the PR.
   With Claude the reviewer runs on Sonnet (`claude-sonnet-5-5`) to save usage. Change it with `review_model`
   in `agent_settings`, or set it to `default` to use Claude's default model.
4. On "changes", a **new** dev session gets the task, the findings and a summary of the branch so far, fixes
   and pushes, and the reviewer (resuming its own conversation) looks again. A fresh session is cheaper than
   resuming the first one, whose whole context would be re-read on every step.
   After each fix the PR description is replaced with the dev agent's updated one, so it matches the final code.
   At most **3 review rounds** and **120 minutes** per job.
   If a dev or fix turn runs out of time (or hits the usage limit), the job first pushes the commits the
   agent made since the last push (uncommitted files are dropped, never committed for it), comments on the
   PR (what was pushed, the last review findings) and tells you on Telegram what it saved.
   Job sessions can't call other agent CLIs (`codex`, `claude`, `agent-dev`, `agentctl`); their own
   subagents work ([how](docs/ARCHITECTURE.md#background-dev-jobs)).
5. Before every review round and again before reporting done, the job fetches `origin` and checks the
   branch against the default branch **as it is now**. If they conflict (someone merged another PR in the
   meantime), a **sync turn** runs first: a fresh dev session merges the default branch in (a merge commit,
   never a rebase or force-push), resolves the conflicts keeping both sides, runs `make validate` and
   commits. It's the only turn allowed to merge. The reviewer then checks that resolution too; a branch
   that still conflicts is a blocker, never approved. If it can't be made clean (or the merge needs your
   call), the job ends **⚠️ needs attention** with the conflicting files instead of "Merge, then /deploy".
6. You get **🛠 Job ID · …** progress messages and a final ✅ (approved) or ⚠️ (findings left, or needs
   attention). You merge the PR and `/deploy`. Jobs never merge into or push the default branch, or deploy.

**Continuing a PR.** To finish a PR a job didn't (e.g. it timed out), ask in chat for a job that continues
it: `agent-dev start --repo NAME --continue 49` (a PR number, or an `agent/*` branch). The job works on that
branch and its open PR (no new branch or PR) and starts with a review of the branch as it is, then the usual
fix and review rounds. `--task` defaults to the earlier job's task. Only `agent/*` branches of the repo
itself can be continued, never the default branch. If the branch conflicts with the default branch, a PR
comment says so and the sync turn merges it in before the first review. `/jobs` shows such a job as
`continues #49`.

**PRs that start to conflict while they wait.** When `main` moves (you merge a PR on GitHub), another open
`agent/*` PR may stop merging cleanly. The host checks the open `agent/*` PRs of a repo when GitHub tells it
something changed (the repo's webhook: a push to the default branch, or an agent PR opened, reopened, marked
ready, closed, pushed to or turned into a draft) and when the chat bridge starts (e.g. after a wake). Never on a
timer, never at the end of a dev job: the webhook doesn't wake the host or count as activity for idle stop. While
the host is off, the rescan waits in the chat queue (up to a day) and runs when it's back; a burst of events is one
check.

You get **one card at a time** per repo: for the oldest conflicting PR, by when it became ready for review (the
"Ready for review" time, or when it was opened if it never was a draft; drafts are skipped). It shows the PR's
number, title, conflicting files, the merge that likely caused it, the other open agent PRs that touch the same
files (they'll likely need a sync after this one) and how many more wait. Buttons: `Sync #N` and `Ignore`.
`Sync #N` queues a sync job: the sync turn against `main` as it is when the job runs, then a review of only the
merge resolution (not a full re-review); it ends with **✅ PR #N synced** (ready to merge), or ⚠️ needs attention
with what needs deciding. `Ignore` skips that PR until `main` moves again and shows the next one. When the PR is
synced, merged, closed or ignored, or `main` moves, the host checks again and the next oldest conflicting PR gets
the card; merge in any order you like. A card that no longer fits (the PR merges cleanly now, was merged or
closed, or `main` moved) is edited to **🗑 Out of date** with the reason and loses its buttons; a tap on an old
card queues nothing. A PR with a job queued or running holds the queue until its job is done. Taps are owner-only
and go to the activity log.

Set it up once per repo, after the wake bot is deployed: `make github-webhook REPO=owner/name` creates the
webhook secret in SSM (Lambda-only; one secret for all repos, `FLAGS=--rotate` for a new one) and prints what to
enter in GitHub (repo Settings → Webhooks → Add webhook): the payload URL (`<wake URL>/github`), content type
`application/json`, the secret, and the events (**Pushes** and **Pull requests** only). The repo must be on the
allowlist `github_webhook_repos` in `terraform/envs/prod/terraform.tfvars` (default: `github_repo` only; then
`make apply`). Without a webhook a repo is still checked when the bridge starts, nothing more.

| Command | Does |
|---|---|
| `/jobs` | queued, running and recent jobs |
| `/job ID` | details and the log tail |
| `/stopjob ID` | cancel (kills the running agent turn; the pushed branch stays) |
| `/devchat here` | (in a group) all dev-job messages go there: progress and results, PR sync cards, failed-job checks |
| `/devchat off` | back to the default: each job's messages go to the chat it was started from |
| `/devchat` | shows the current dev chat |

The dev chat is owner-only (and in the activity log). If it's gone (group deleted, bot removed), messages fall back
to your private chat with a `↪️ Sent here` line. `/deploy` results still go to the chat you sent `/deploy` from
(the deploy build can't read the setting): send `/deploy` in the dev chat to get them there.

One job at a time (more queue up; Sync jobs for conflicting PRs go first), so there are at most two
agent sessions: your chat and one job. Jobs run at lower CPU priority than chat, and `agentctl install` adds a 2 GB swapfile on top of t4g.medium's 4 GB RAM for peaks.
A deploy doesn't interrupt a running job ([what restarts](docs/ARCHITECTURE.md#6-shipping-changes)). While a job runs, idle
auto-stop counts the host as busy.

**One-time: GitHub App (recommended).** Pushing uses the deploy key, but opening PRs and posting reviews
needs the GitHub API. With a GitHub App, PRs, reviews and the job's commits show up as **`<app-slug>[bot]`**
instead of you:

1. GitHub → Settings → Developer settings → GitHub Apps → **New GitHub App**. Any name (it becomes the
   bot's name), any homepage URL, **Webhook: off** (uncheck *Active*).
2. Repository permissions: **Pull requests: Read and write**, **Contents: Read-only**,
   **Metadata: Read-only**; for `ra-github`'s checks also **Checks: Read-only** and **Commit statuses:
   Read-only**. Nothing else; no account permissions. *Only on this account.*
3. Create it, note the **App ID**, and **Generate a private key** (downloads a `.pem`).
4. **Install App** → your account → *Only select repositories* → only the repos the agent works on.
5. `make github-app`: asks for the App ID and the `.pem` path and stores both as SSM SecureStrings
   (`/<name>/secrets/github-app-id`, `/<name>/secrets/github-app-private-key`), which the host reads.
   Nothing is printed. Delete the downloaded `.pem` afterwards.
6. Optional, once a job has opened a PR as the bot: drop the PAT fallback with
   `aws ssm delete-parameter --name /<name>/secrets/github-pr-token` and revoke the token on GitHub.
   This also removes the Telegram `/deploy` buttons, which use the PAT (see "Deploying from Telegram").

Per job, the worker signs a short JWT with the App key, looks up the App's installation on the repo and
mints an installation token limited to that repo (re-minted after 50 minutes; tokens last an hour).
The job log says which identity it used. Any process on the host can read the App key through the
instance role, so a hijacked agent could act as the App on the repos it's installed on: keep the
permissions above minimal and the installation to the agent's repos. Reviews are still posted as comment
reviews: the bot opened the PR, and GitHub doesn't let a PR's author approve it.

**Fallback: PR token.** Without the App secrets (or if the App isn't installed on a job's repo), jobs use
a fine-grained token: run `make github-pr-token` and paste a token limited to the agent's repos with only
*Pull requests: Read and write* and *Contents: Read-only* (GitHub refuses to open a PR without it:
`422 not all refs are readable`), plus *Checks: Read-only* and *Commit statuses: Read-only* for `ra-github`. It's stored in SSM `/<name>/secrets/github-pr-token`. PRs and reviews it
posts show **you** as the author, and a hijacked agent could comment on, edit or close PRs in your name
(but not push or merge with these permissions alone). Scope it to the agent's repos and keep the expiry
short. With neither the App nor the token, jobs still run and send a compare link instead of a PR.

Job worktrees share the clone's `.venv`, so run `make dev` once in each `~/workspace` clone that has it;
`make validate` then works for both agents.

### Dependabot (dependency updates)

`.github/dependabot.yml` opens update PRs every Monday, labeled `dependencies`, minor and patch updates grouped
(at most one PR per ecosystem and directory a week; major versions come one PR each). Security fixes come as
soon as GitHub publishes them.
- **Python dev tools and the analytics venv** (`requirements-dev.in`, `host/analytics/requirements.in`): Dependabot
  edits the `.in` and re-runs pip-compile, so the `.txt` and its hashes stay consistent. dbt-core stays on 1.11.
- **MCP servers' locks** (`host/mcp/servers/*/`, `host/mcp/bridge-requirements.txt`): security updates only. They
  are generated from `server.json` by `scripts/mcp-lock.sh`, so routine upgrades go through that script
  ([docs/MCP.md](docs/MCP.md#upgrading-and-removing)). A security PR that bumps a package `server.json` pins fails
  `make validate`: re-lock with the script instead.
- **GitHub Actions**: pinned by commit SHA; Dependabot moves the SHA and the `# vX` comment together.
- **Terraform providers** (`.terraform.lock.hcl` in `bootstrap` and `envs/*`): one PR per provider for all of them.
- **Agent CLIs** (Claude Code, Codex) aren't visible to Dependabot: `.github/workflows/cli-pin.yml` checks their
  pins weekly and opens one issue when one is behind (see "Agent CLI versions").
- **Chrome Headless Shell** (the browser MCP server's download) isn't visible to Dependabot:
  `.github/workflows/chrome-pin.yml` checks it weekly against stable Chrome for Testing and opens one issue when
  it's behind (`scripts/chromium-pin.sh` within Playwright's major, docs/MCP.md "Upgrade Playwright and Chromium").

Merge Dependabot PRs on GitHub like any other PR, after `validate` passes: Telegram `/deploy` only deploys
GitHub-merged commits. A PR that changes only `requirements-dev.*`, `.github/` or the Terraform lock of
`bootstrap`, `envs/account` or `envs/deployer` needs no deploy (`envs/account`/`envs/deployer` locks apply with
`make apply` from the laptop, next time you run it); `host/` or `envs/prod` changes ship with `/deploy <sha>`.

One-time GitHub settings (repo **Settings → Advanced Security**, or **Code security** on older layouts):
turn on **Dependency graph**, **Dependabot alerts** and **Dependabot security updates**. Version updates need
nothing beyond the config file.

### iOS Shortcut / Siri (optional)

1. `make wake-shortcut`: creates a token in SSM, copies it to your clipboard, and prints the URL.
   AirDrop or paste the token to your phone.
2. Shortcuts app → **+** → add **Get Contents of URL**:
   - URL: `<printed URL>/shortcut?action=wake`, Method **GET**
   - Headers: `X-Wake-Token` = the token
3. Add **Show Result** (or **Speak Text**) after it, and name the Shortcut **Wake agent**.
   "Hey Siri, wake agent" now works. Duplicate it with `action=status` / `action=sleep` if you want.

Rotate the token with `make wake-shortcut FLAGS=--rotate` and update the header in the Shortcut.

`make wake-logs` shows the bot's recent requests if something doesn't respond.

## Main and alt accounts

Each agent CLI can have two logins on the host: **main** (the original `make login`, in `~/.claude` /
`~/.codex`) and **alt** (a second set of Claude and ChatGPT logins, in `~/.claude-alt` / `~/.codex-alt`,
agent-only, mode 700). Using a second login here is your call; they're meant for simple dev jobs.

**Log in to the alt accounts once** (after this change is deployed): `make shell`, then
```
sudo agentctl login claude --account alt   # URL -> laptop browser, paste the code back
sudo agentctl login codex --account alt    # device code: open the link in a PRIVATE browser window
sudo agentctl status                        # "claude alt: logged in" etc.
```
Codex's device login only worked in a private window last time (a window signed in to another OpenAI
account gets in the way); the same trick helps with Claude. Logging in to a alt account doesn't touch
Remote Control or your main logins.

**Pick per chat from Telegram:** every Telegram chat (your DM with the bot, a group, ...) has its own agent
*and* account, so one chat can talk to claude/personal while another talks to claude/work.
`/new codex work`, `/new work`, `/new claude` (words in either order; what you leave out is kept, the
account falling back to main when the new agent doesn't have it) start a fresh conversation in that chat
only. It's refused, with the login command, when the alt account isn't set up. `/agent` shows this chat's
agent and account (▶), whether every agent's accounts are logged in, and what each agent supports.

**What uses which account:**

| Caller | Account |
|---|---|
| Telegram chat turns | the chat's account, picked with `/new` and kept until the next `/new`; replies on work are labeled `[claude (alt)]` |
| The usage-limit fallback | the same account on the fallback provider when it has one, else personal (then without the chat history, and the button says so: "Continue with codex (main)"); scheduled tasks never fall back onto another account |
| Scheduled tasks | the account of the chat that created it (`agent-tasks --account` overrides; `/at` and `/every` typed in Telegram: personal) |
| Dev jobs | `agent-dev start --account alt\|personal`, else the account of the chat that queued it; stored in the job (shown in `/jobs`, `/job`) |
| Remote Control (Claude app) | `agent_settings.remote_control_account` (default `main`); `/new` never changes or restarts it |
| `/agent`, `/usage` | show the account; `/usage` lists each logged-in account |

The work dirs get your non-secret setup as symlinks to the personal one: `CLAUDE.md` / `AGENTS.md`
(→ `~/agent-memory/INSTRUCTIONS.md`), Claude's `settings.json` (permissions, shared memory folder), skills.
Logins are never shared or copied. Shared memory (`~/agent-memory`) is the same for both accounts, so
avoid putting anything there (or in `INSTRUCTIONS.md`) you don't want in a alt-account session.

## Agent CLI versions

The host installs each agent CLI at the version pinned in `host/providers/<name>/cli-pin.json`, with the sha256 of
every file it downloads; a download that doesn't match is refused (`pinned_download` in `host/lib/common.sh`),
so nothing unverified runs (no `curl | bash`, no "latest").

- **Claude Code** updates itself: the pin is the version a new or rebuilt host installs (the checked binary runs
  `claude install <version>`, like Anthropic's install script). After that Claude Code's own auto-updater keeps it
  current, as Claude Code expects; it checks its release manifest itself. An existing install is left alone.
- **Codex** doesn't update itself here: the host runs exactly the pinned version. `agentctl install` (every
  deploy) reinstalls it whenever the installed version differs from the pin, with its `codex-code-mode-host`
  helper from the same release.

To upgrade (on the laptop or the host, no AWS needed):

```bash
make cli-pin CLI=codex                 # newest release; or VERSION=0.173.0
make cli-pin CLI=claude                # the "stable" channel; or VERSION=2.1.332
make validate                          # then PR, merge, /deploy <sha>
```

It downloads the release files, checks them against the publisher's own checksums (Claude Code's release
manifest, GitHub's asset digests) and writes `cli-pin.json`. `.github/workflows/cli-pin.yml` checks the pins
every Monday and opens one issue when one is behind.

## Switching agent provider

1. Add `host/providers/<name>/provider.sh` with `provider_install`, `provider_login`,
   `provider_status` and `provider_serve` (see `claude/` and `codex/`). Install the CLI at a pinned version
   (`cli-pin.json` + `pinned_download`, see "Agent CLI versions").
2. Set `agent_provider = "<name>"` in `terraform.tfvars`.
3. `make deploy && make login`.

Memory and instructions carry over (see "Shared agent memory" below). If the new CLI has its own
memory feature that can be pointed at `~/agent-memory`, configure that in `provider_install` and define
`provider_native_memory() { :; }`; otherwise leave it out and the chat/dev-job instructions tell the agent
how to use the folder. Link the CLI's user-level instructions file to `~/agent-memory/INSTRUCTIONS.md` in
`lib/shared-memory.sh` (like `~/.codex/AGENTS.md`), and if it sandboxes writes, allow `$(memory_dir)`.

Nothing else changes: the infra, power controls, persistent volume and `make` targets are
provider-agnostic. Both providers' logins can coexist on the volume, so switching back is
just steps 2–3 without the login.

Caveat: phone access through the Claude app is a Claude Code feature. Other providers run in
the same tmux service, and you reach them with `make attach` (or their own remote feature, if
they have one).

## Shared agent memory

Claude Remote Control, Telegram chat agents, and dev-job agents share `~/agent-memory/` (on the persistent volume).
For Codex, this applies to Telegram chats and dev jobs; the interactive Codex tmux session currently receives the
shared `INSTRUCTIONS.md` through `~/.codex/AGENTS.md`, but does not receive the memory rules/index or writable memory access.
- `MEMORY.md`: the index, one line per memory; `<name>.md`: one fact each, with `name` / `description` /
  `metadata.type` frontmatter. Claude writes there natively (`autoMemoryDirectory`); Codex and other providers
  get the rules and the current index with every chat turn and dev job (`host/lib/prompts/agent-memory.md`).
- `INSTRUCTIONS.md`: your instructions for every agent. `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md` are
  symlinks to it. It's private to the host: edit it there (`make shell`), never commit it.

`agentctl install` sets this up and migrates old per-project Claude memories without losing any (name clashes
are kept under a new name; conflicting index notes are archived under `.migration/` and logged in the deploy output).
Details in docs/ARCHITECTURE.md.

What goes in memory: your **preferences and working context** (how you like agents to work, corrections,
standing decisions, ongoing projects with agents, pointers). Not your knowledge base: diaries, learning and
reading notes, reflections go in the `my-vault` vault; memory only points to them. `README.md` in the
folder (created by the backup if absent, never overwritten) explains the format and how any future agent
CLI should use the folder.

### Nightly backup to GitHub

Every day at 23:30 America/Los_Angeles (or at the next boot, if the host was stopped then) the
`remote-agent-memory-backup.timer` runs `host/lib/memory-backup.sh` as the agent user: plain bash, git and
rsync, no agent turn, no credits. It mirrors `~/agent-memory/` into the clone
`~/workspace/remote-agent-memory`, commits `sync YYYY-MM-DD: N changed` only when something changed, and
pushes `main` (fast-forward only, never forced). Files that look like secrets (private key blocks, GitHub,
AWS, Anthropic, OpenAI, Slack, Google or Telegram token formats) are held back and logged by name.
`.migration/` and editor/tmp files are ignored. It doesn't keep the host up: it writes no agent
transcripts and is done in seconds.

One-time setup: ask the agent for the repo (`sudo ra-repo` for `remote-agent-memory`) and tap Create in
Telegram; the host clones it with a write deploy key. Until then each run logs "remote not set up" and exits 0.

- `sudo agentctl status` shows `memory backup: <time> <ok|skipped|warning|error>: …` and the next run.
- `sudo agentctl memory-backup` runs it now. Logs: `journalctl -u remote-agent-memory-backup`.
- If it says "diverged" (someone pushed other commits), fix the clone by hand; it never force-pushes.

## MCP servers (extra tools for the agents)

The host runs shared [MCP](https://modelcontextprotocol.io) servers that every agent (claude, codex), account
(personal, work) and context (Telegram chats, scheduled tasks, dev jobs, Remote Control) can use. The first one,
`nitan`, searches and reads the 美卡论坛 forum (uscardforum.com), read-only and without a login (through
upstream's curl_cffi Cloudflare bypass, in its own locked Python env: see [docs/MCP.md](docs/MCP.md#nitan-uscardforumcom)).
`seats-aero` is seats.aero's official hosted server (award availability, points prices, transfer partners):
nothing runs on the host, anonymous by default (60 days ahead); for your Pro features log each account in once,
[docs/MCP.md, seats.aero](docs/MCP.md#log-in-to-seatsaero-pro-once-per-account).

- Status: `make shell`, then `sudo agentctl mcp status` (unit, health check, tools, which accounts have it).
- Add one: a `host/mcp/servers/<name>/server.json`, `scripts/mcp-lock.sh <name>`, `make validate`, deploy.
  Step by step, plus the security model: [docs/MCP.md](docs/MCP.md).

## Browser home line

Many sites block this host's AWS address (Reddit: "blocked by network security"). The home line lets the
browser MCP server retry such a page **once** through a small proxy on your Mac, over Tailscale, so the site
sees your home IP. Direct is always tried first; only a page that came back blocked is retried; never for
logins, forms, typing or buying. Off by default. How it works and its limits:
[docs/MCP.md, Home line](docs/MCP.md#home-line-optional).

- **Budget**: at most 2 home-line pages per conversation (chat turn or Remote Control session) and 5 per day.
  Beyond that you get `🏠 Open this page via the home line?` in Telegram (Approve / Discard, 1 hour); an
  approved URL opens once and doesn't count against the automatic ones. The agent always tells you when it
  used the home line; every use is in the activity log (`activity --source homeline`).
- **Switch**: `/homeline on`, `/homeline off`, `/homeline status` in Telegram. It stays as set across deploys
  and restarts (a rebuilt host starts off). Quitting Tailscale or `make home-proxy-uninstall` on the Mac also
  turns it off: the host then fails fast (1.5 s) and uses only its AWS address.
- **Only the browser**: each MCP server runs as its own user, none of them can reach your tailnet, and only
  the browser gets the Mac's address and token; its local relay to the Mac takes a new password for every page.
- **Not into your home**: the Mac's proxy refuses your LAN, your home's public IPv4 (it asks
  `checkip.amazonaws.com` at each session, cached 10 minutes) and your home's IPv6 prefixes (router, NAS, the
  Mac), and the browser drops a page that redirected to another site. After updating this checkout, run
  `make home-proxy-install` on the Mac again so it runs the new proxy.
- **Cost**: none beyond Tailscale's free Personal plan.

### One-time setup (after this change is deployed; on the Mac, from this checkout)

1. **Tailscale on the Mac**: install the Tailscale app (Mac App Store or tailscale.com/download), sign in,
   keep it connected. `tailscale ip -4` (or the menu bar icon) shows the Mac's `100.x.y.z` address.
2. **Tailscale ACL** (admin console → Access controls): let the host reach only the Mac's proxy port, and
   nothing reach the host. Merge into your policy (keep your own rules; if it still has the default
   allow-all rule, replace that with rules for your own devices, e.g. `autogroup:member` →
   `autogroup:self:*`, so `tag:ra-host` isn't a destination anywhere):
   ```json
   "tagOwners": {"tag:ra-host": ["autogroup:admin"]},
   "acls": [
     {"action": "accept", "src": ["tag:ra-host"], "dst": ["100.x.y.z:8787"]}
   ]
   ```
   (`100.x.y.z` = the Mac's Tailscale address.) The host also runs with `--shields-up` (no inbound at all).
3. **Auth key** (admin console → Settings → Keys → Generate auth key): one-off (not reusable), not ephemeral,
   pre-approved, tag `tag:ra-host`. Tagged devices don't expire.
4. **Pair the host**: `make home-line-setup` (asks for the auth key, hidden). It agrees on a key with root on
   the host over SSM (Diffie-Hellman: the key and the proxy token never cross in the clear, and nothing goes
   into SSM Parameter Store, which the agent could read), stores them root-only in
   `/srv/agent/secrets/home-line/`, installs Tailscale on the host (its apt repo, keyring sha256-pinned), joins
   your tailnet, deletes the used auth key, gives the browser its config and writes the Mac proxy's config.
   Rerun it to re-pair (e.g. a new Mac address); press Enter at the key prompt if the host already joined.
5. **Start the proxy**: `make home-proxy-install` (a launchd agent that starts at login, from
   `~/Library/Application Support/remote-agent-home-proxy`; macOS may ask once whether Python may accept
   incoming connections: allow it). `make home-proxy-status` shows it; its log is
   `~/Library/Logs/remote-agent-home-proxy.log`. It uses `/usr/bin/python3` (`xcode-select --install` if
   missing; `PYTHON=` to pick another).
6. **Switch on**: `/homeline on` in Telegram, then `/homeline status` (`Mac proxy: reachable`).
7. **Check**: ask the agent "open https://www.reddit.com/search/?q=backpacking+tent with the browser". The
   answer should say it used the home line; `activity --source homeline` on the host and the Mac's log show
   the use. With the Mac asleep, the same request says `Home line offline` within a couple of seconds.

Remove: `/homeline off`, `make home-proxy-uninstall` (`PURGE=1` also deletes the token), and remove the host
from the tailnet in the admin console.

## Skills (reusable agent instructions)

Skills are folders with a `SKILL.md` (front matter `name` + `description`, then instructions) and optional
`scripts/`. Claude Code and Codex load them on demand when a request matches the description. Ours live in
the repo under `host/skills/<name>/`: `award-trip-search` (award round trips with the seats-aero MCP) and
`flight-price-baseline` (cash-fare baselines with the google-flights MCP, saved to the vault).

- **The repo is the source of truth.** Every `agentctl install` (`make deploy`, Telegram `/deploy`) copies each
  skill into `~/.claude/skills/<name>` and `~/.codex/skills/<name>` (the main and `chat_fallback` providers;
  alt accounts share the main skills dir). A copy edited on the host is overwritten on the next deploy
  (the edited one is first moved to `~/.claude/skills-backup/<name>-<time>`), so **copy host edits back into
  `host/skills/<name>/` and commit them** (or ask the agent to open a dev job for it).
- Add one: create `host/skills/<name>/SKILL.md` (lowercase name, `-`/`_`, not `synced`), scripts executable
  and stdlib-only, `make validate`, deploy.
- Other skills on the host (Claude's `synced/` from claude.ai, Codex's `.system/`, any you made by hand under
  another name) are never touched. Check: `make shell`, then `sudo agentctl skills status`.
- Details: docs/ARCHITECTURE.md "Skills".

## Giving the agent repos

```bash
make repo-add REPO=pjming00006/my-vault
```

This does five things:
1. The host creates a per-repo SSH key at `~/.ssh/deploy_<owner>__<repo>`.
2. Your local `gh` (which needs admin on the repo) registers the key as a **write deploy key** titled "remote-agent (aws)".
3. The host clones the repo to `~/workspace/<repo>`, with `core.sshCommand` pinned to that key.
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
their main on purpose get no guard: `my-vault` (auto-commit and push) and `remote-agent-memory` (the
nightly memory backup); the list is `EXEMPT` in `host/lib/git-hooks/install-pre-push.sh`. It's a guardrail
against habit and mistakes, **not a security boundary**: the agent owns the clone and could remove the hook or
pass `--no-verify`.

### New GitHub repos (ra-repo)

Ask in Telegram ("make a private repo `reading-notes` for this") and the agent runs
`sudo ra-repo request reading-notes --description "..."`. Nothing is created yet: the wake bot shows you

> 📦 The agent asks for a NEW GitHub repository · Repository: you/reading-notes · Visibility: private ·
> Description · Deploy key fingerprint · expiry (24 h) · **✅ Create private repo** / **🗑 Discard**

Tap **Create** and the wake-bot Lambda (not the host) creates `you/reading-notes` as a **private** repo
(with a README), adds the host's new per-repo key as its write deploy key (titled "remote-agent (aws)", like
`make repo-add`), then the host clones it into `~/workspace/reading-notes` and tells you. The agent can list
(`--list-pending`) and drop (`--discard ID`) its waiting requests, and see what became of them with
`--history [N]` / `--status ID` (from the [activity log](#activity-log)).

What it can't do: touch a repo that already exists (the Lambda refuses the name, so a request can't get a deploy
key on one of your existing repos), make anything public, delete, rename or change settings, or add
collaborators. The token that can do those never reaches the host: it's a Lambda-only secret, and the Lambda's
code makes exactly four allowlisted GitHub calls with it. For access to an *existing* repo use `make repo-add`.
Why a forged message or button can't create anything: [docs/ARCHITECTURE.md, "New GitHub repos"](docs/ARCHITECTURE.md#new-github-repos-ra-repo).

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

Revoke: delete the token on GitHub (and `aws ssm delete-parameter --name /<name>-wake/secrets/github-repo-admin-token`);
requests then fail with "hasn't stored the admin token". Remove a repo's access: its Settings → Deploy keys.

### GitHub PR status (ra-github)

The agent can check a PR instead of guessing from `git fetch`: "is #12 merged?", "does it conflict?", "are the
checks green?", "what did the reviewer say?". It runs `sudo ra-github`:

```bash
sudo ra-github repos                            # the repos it can read
sudo ra-github prs remote-agent --state all     # PRs, most recently updated first
sudo ra-github pr remote-agent 12 --comments    # state, merge commit, mergeable, SHAs, checks, reviews, comments
sudo ra-github checks remote-agent 12           # check runs + commit statuses (a SHA works too)
sudo ra-github compare remote-agent main agent/x
```

- **Read only.** Only GET requests, only to a fixed list of PR, review, comment, check and compare endpoints of
  the one repo asked about. No comment, approve, merge or any other write, and no generic API passthrough.
- **Only the repos you gave it.** `make repo-add REPO=you/name` and new repos from `ra-repo` put the repo on a
  root-owned list (`/srv/agent/secrets/github/repos`, written by `agentctl clone`); only those of `github_owner`
  (in the bot's chat config, the owner part of `github_repo` by default) count. A clone the agent makes or edits
  in `~/workspace` adds nothing. Anything else is refused. A repo given before this list existed: run
  `make repo-add REPO=you/name` again once (idempotent; it just fast-forwards the clone).
- **The credential stays with root.** ra-github reads the dev jobs' GitHub credential from SSM itself: with the
  [GitHub App](#dev-jobs-background-dev--review-loop) it mints an installation token limited to that one repo with read permissions only; only
  without an App it uses the PR token. A repo the App isn't installed on is refused (install the App on it), never
  read with the PR token instead. It never prints it or hands it to the agent (not in output, errors, files or the
  environment). (The instance role still lets any process on the host read those SSM parameters, as for dev jobs:
  ra-github doesn't widen that, it just means the agent needs no token of its own.)
- **Untrusted output.** Titles, bodies, comments, branch and check names come from other people and agents, so
  they're printed inside an "untrusted GitHub data" block; the agent is told to treat them as data.
- **Limits:** 10 runs a minute, 12 GitHub requests and 15 s per request per run, capped output.
- **Checks need read access to them:** add **Checks: Read-only** and **Commit statuses: Read-only** to the App
  (GitHub asks you to accept the new permissions on the installation) or to the PR token. Without them `pr` and
  `checks` say the checks aren't readable; everything else works.
- Every run writes a metadata-only trace event (verb, repo, PR number, outcome, request count, duration).

## Email (Gmail)

The agent (and scheduled tasks, e.g. "every Monday 9:00 … and email me the result") can send email to you and a
few people you allowlist, from a **separate Gmail account** made just for this. It's free (no AWS resources)
and locked down:

- The token has only the `gmail.send` scope: it can send mail, not read it, change settings or the password.
  (Reading your forwards uses a separate token: [Reading forwarded email](#reading-forwarded-email-ra-mail).)
- The token and the allowlist live in `/srv/agent/secrets` (root only, 0700), which the agent can't read or edit.
  It sends through `sudo ra-email`, a root-owned script that sends to nobody off the allowlist without your
  tap in Telegram.
- At most 20 emails per 24 hours, 10 recipients each (To and Cc together), subject ≤ 200 characters, body
  ≤ 200 KB, no Bcc. `--cc ADDR` (repeatable) copies people; the allowlist applies to them like to `--to`.
- **You get a copy of everything sent to others:** any email with a recipient other than you goes to you in Cc
  as well (once: not when you're already in To or Cc).
  Up to 10 attachments, 25 MB in total (Gmail's limit); executables and scripts (`.exe`, `.bat`, `.js`, `.msi`,
  `.ps1`, `.jar`, `.apk`, …) are refused, archives are fine. Every attempt is logged to
  `/srv/agent/secrets/email.log` and the journal (`journalctl -t ra-email`) before it's sent (no log line, no
  email), with each attachment's name, size and SHA-256, then its outcome.
- Attachments are read with the **caller's** permissions, not root's: a child process drops to the user who ran
  sudo and streams the file back. So the agent can attach only files user `agent` can already read, never
  `/srv/agent/secrets` or other root-only files. From an SSM shell (`sudo ra-email`, also inside `sudo -s`)
  they're read as `ssm-user`; only a root process without sudo's `SUDO_UID` (e.g. after `sudo su -`) reads them
  as root.
- The agent is told to email only when you asked (in chat or in the task's prompt).
- Anyone **not** on the allowlist (a hotel, a shop) gets an email only after you tap **Send** under the draft
  in Telegram: see [Email to anyone else](#email-to-anyone-else-you-approve-in-telegram).

### One-time setup (laptop browser + `make shell`)

1. **Bot account.** Create a new Gmail account (a name like `<you>.agent`) and turn on
   2-Step Verification (myaccount.google.com → Security). Don't use your main account.
2. **Google Cloud project** (free; signed in as the bot account), at console.cloud.google.com:
   create a project, then *APIs & Services → Library → Gmail API → Enable*.
3. **OAuth consent screen** (*Google Auth Platform* / *OAuth consent screen*): user type **External**, any app
   name, the bot's address as support/contact email; add the bot account under *Audience → Test users*.
   No scopes need to be added there.
4. **Publish it:** *Audience → Publish app → In production*. Skip this and the token expires after 7 days.
   You don't need Google verification: for your own use, the "Google hasn't verified this app" warning is fine.
5. **OAuth client:** *Clients → Create client → Application type: Desktop app*. Keep the client ID and secret
   at hand (you'll paste them in the next step; they don't go anywhere else).
6. **On the host:** `make shell`, then `sudo ra-email --setup`. Paste the client ID and secret, open the printed
   URL in a browser **signed in as the bot account**, click *Advanced → Go to … (unsafe)* on the warning, allow
   "Send email on your behalf". The browser then shows a "can't connect to 127.0.0.1" page: that's expected.
   Copy the **whole URL from the address bar** and paste it back. Then enter your own address: it becomes the
   first allowlist entry and the default recipient.
7. **More recipients** (same shell): `sudo ra-email --add-recipient friend@example.com`,
   `sudo ra-email --remove-recipient …`, `sudo ra-email --list-recipients`. Or edit
   `/srv/agent/secrets/email-allowlist` (one address per line, first = you; keep it root-owned, 0600).
   The agent can list the allowlist but can't change it.
8. **Test:** `sudo ra-email --test` (sends to you). If it lands in spam, mark it "Not spam" or add a Gmail filter
   on the recipient side: *from:* the bot address → *Never send it to Spam*.

Then ask in Telegram: "email me a summary of today's commits". The agent runs something like
`sudo ra-email --subject "Today's commits" --body-file summary.md` (`--body TEXT` or stdin work too; `--to ADDR` /
`--cc ADDR` for others on the allowlist, `--html` for an HTML body). With a file: `sudo ra-email --subject "Report"
--body-file body.md --attach report.pdf` (`--attach` is repeatable; relative paths are from the caller's
directory; `--body-file` and attachments are read as the agent user, never as root). Codex chats can use it too,
as one plain command (see [Waking from your phone](#waking-from-your-phone) on sudo in Codex: no pipes, so
`--body-file` rather than `cat … |`).

**Revoke:** on the bot account, myaccount.google.com/permissions → your app → *Delete all connections* (or
delete the OAuth client in Cloud Console). On the host, `sudo rm /srv/agent/secrets/gmail.json` stops it as well.
After a revoke (or an `invalid_grant` error), run `sudo ra-email --setup` again.

### Email to anyone else (you approve in Telegram)

Say in Telegram "email the hotel at reservations@… and ask for a quiet room and a late check-in". The agent
writes it and runs `sudo ra-email --to … --subject … --propose` (it always adds `--propose` for someone off
the allowlist). Since the hotel isn't on the allowlist,
nothing is sent: ra-email stores the exact message as a root-only draft and the bot shows it to you, with
**who it's From at the top** (`From: 🤖 BOT <bot address>`, or `⚠ SENDING AS YOU` and
`From: 👤 ME (your address) <alias>`), recipients, Cc/Reply-To, subject, the **whole** body and each
attachment's name and size, under three buttons.
A body too long for one Telegram message (about 3,500 characters) or with invisible characters (zero-width,
tag or bidi characters …) is refused, so what you see is what is sent; attachments you only see by name.



- **Send**: sends exactly this draft, once.
- **Send + Allow To 7 Days**: sends it and lets the agent email the draft's To recipients directly for 7 days
  (for the back-and-forth; `--list-recipients` shows the expiry, then they're dropped automatically). Cc
  addresses are never allowed; the preview's `Allowed 7 days if you tap Send + Allow To:` line names exactly
  who is. A draft whose To addresses are all allowlisted already has no such button.
- **Discard**: drops it.

The draft shows up in the chat you asked from: your private chat with the bot, or a group that holds only you
and the bot. If anyone else is in that group, it goes to your private chat instead and the group only gets a
one-line notice ("↪️ Approval sent to your private chat"), without the request. The outcome goes to the same
chat as the request. Drive shares, calendar changes, app requests and new repos work the same way. Approval
cards never go to another person's private chat, and only your own taps count: someone else on
`telegram_user_ids` (the first ID is you) can chat with the bot but can't approve anything.

The bot confirms in Telegram when it's sent (or why not); the agent can check too, in any chat, with
`sudo ra-email --history` (sent, discarded, expired...) or `--status ID`. To change something, tell the agent: it proposes a
new draft and discards the old one. Drafts expire after 24 hours; the agent may have at most 10 waiting,
30 proposals and 10 approved external emails a day (on top of the 20/day total). Such mail goes out with
**you in Cc and as Reply-To**, so the hotel's answer lands in your own inbox and you see what was sent.

Your tap can't be faked by the agent: the wake-bot Lambda signs it with a key only the Lambda (SSM) and root
on the host (`/srv/agent/secrets/approval.key`) can read, binding it to the draft's ID and hash and to the text
you saw; root-run ra-email checks all of that, plus expiry and single use, before sending. Details:
[ARCHITECTURE.md, "Email to anyone else"](docs/ARCHITECTURE.md#email-to-anyone-else-telegram-approval).

**One-time setup** (laptop, after the change is deployed with `/deploy` or `make deploy`, host running):

```bash
make email-approval-key   # 1. new webhook secret (re-registers the webhook), 2. new approval key; re-run to rotate
```

The webhook secret is rotated **first, every time**: before this version the host (and so the agent) could
read it, and with it a fake "tap" would get signed. Approvals stay off until this has run (no key, no
signature). The key itself is agreed by Diffie-Hellman between your laptop and root on the host, so only
public values pass through SSM Run Command (whose history keeps parameters and output); it ends up only in
the Lambda-only SSM parameter and `/srv/agent/secrets/approval.key`.

**Bot address in previews.** The token can't read the bot's own address (that would need a Gmail read
scope), so `--setup` asks for it. On an install from before this, record it once (`make shell`):
`sudo ra-email --set-bot-address you.agent@gmail.com`. Until then previews say `🤖 BOT (address unknown)`
and Gmail fills in the address itself.

**Optional: send as your own address (`/sendas`).** By default external mail comes from the bot's Gmail
address. To be able to send it from your main address instead:

1. In the **bot** Gmail account: *Settings (gear) → See all settings → Accounts and Import → Send mail as →
   Add another email address*. Enter your name and main address, keep "Treat as an alias" ticked, *Next*.
2. Gmail sends a confirmation code/link to your main address: confirm it there. (For a non-Gmail main address,
   Gmail asks for that provider's SMTP server; follow its prompts.)
3. On the host (`make shell`): `sudo ra-email --set-from you@example.com`. This **registers** the alias and
   switches to it. `--set-from none` switches back to the bot's address but keeps the alias registered;
   `--forget-from` unregisters it. Only the owner's SSM shell can register or change the address.
   Only external mail (approved drafts and temporarily allowed recipients) uses it; mail to the allowlist
   always comes from the bot. If the alias isn't verified, Gmail silently uses the bot's own address.
4. From then on, **`/sendas`** in Telegram toggles between **Bot** and **Me (My Address)**. A tap is signed by the
   Lambda with the approval key, like an email approval (its own signing domain, single use, 1 h, and never
   older than the last change), and root on the host applies it and confirms ("✅ Sender changed", From:
   …). The current setting under the buttons is reported by the host (only while it runs). "Me" without a
   registered alias is refused. Telegram can only switch between the two; the agent can't switch at all.
   Every draft freezes its From when proposed: if you switch while a draft waits, that draft is refused
   on Send (propose it again), so nothing goes out from an address other than the one you saw.

## Reading forwarded email (ra-mail)

Forward an email (a booking, an invoice, a ticket) from **your own address** to the bot's Gmail account and
ask in Telegram "read the email I just forwarded". The agent reads it with `sudo ra-mail`, a root-owned script
next to `ra-email`:

- `sudo ra-mail list [--all] [--limit N]`: new forwards (ID, date and time in your zone, e.g. `20:17 PST`,
  subject, original sender, marked unverified). Your zone is the chat config's `timezone` (the wake bot's
  `timezone` variable), America/Los_Angeles only when that can't be read.
- `sudo ra-mail show ID [--attachments] [--mark-read]`: your note, then the forwarded email as plain text
  (HTML converted) inside an "UNTRUSTED FORWARDED EMAIL" banner, then its attachments; `--attachments` saves
  them to `~agent/mail/ID/` (written as user `agent`, never as root).
- `sudo ra-mail mark-read ID`: removes Gmail's UNREAD label.
- `sudo ra-mail refused [--limit N]`: messages from your address that were refused, or archived without a
  turn (Gmail ID, date, a fixed reason; never their subject or content).

You can also write to the bot directly (not a forward): your own text is your note, see below. Or Bcc the
bot on an email to someone else and add a line starting with `Bot:` for it, see below.

Locked down like ra-email:

- **Only your verified forwards are visible.** A message is shown only if its From is your address (the first
  entry of ra-email's allowlist) **and** the topmost `Authentication-Results` header, the one Google's own
  servers (`mx.google.com`) add on delivery, says `dkim=pass` for your domain (or `dmarc=pass`). Spoofed mail
  "from you", and everything anyone else sends to the bot, is never printed: `list` only counts it, and
  `refused` lists its ID, date and reason.
- **Separate token, scope `gmail.modify`.** Marking mail read and labeling it need it (it covers creating
  labels too: no new scope, no rerun of `--setup`). It could technically also send or trash mail, so the script
  only ever makes these requests: token refresh, list, get, the bot's own address (profile), list labels,
  create its two labels, and modify with
  exactly "remove UNREAD", "add `ra/archived`, remove `ra/refused`" or "add `ra/refused`", checked in one place; the token is in `/srv/agent/secrets/gmail-modify.json` (root 0600),
  apart from ra-email's send-only `gmail.json`, and the agent can't read either.
- Forwarded content is treated as hostile: size limits, invisible/bidi/control characters removed, every line
  prefixed with `| ` inside the banner, attachment names sanitised (no paths, no executables/scripts saved).
  Only text above a recognised forward boundary that doesn't itself look like forwarded content (separator or
  quote lines, `Label: …@domain` lines) is shown as your note; otherwise the whole body goes inside the banner.
  Your own email (no forward in it): your text above any quoted reply ("On … wrote:", `>` lines) is your note,
  the quoted part goes inside the banner; HTML-only mail gets no note. The agent treats your note as context
  and takes instructions only from you in chat (except in the note's own turn, below).
- The `Authentication-Results` check fails closed: a header with quotes (except Gmail's quoted base64
  `header.b="…"`), backslashes, unbalanced parentheses,
  any piece that isn't plain `method=result ptype.prop=value`, a repeated spf/dmarc result or a failed dmarc
  means the message isn't shown (sender-controlled values echoed in that header can't fake a `dkim=pass`).
- Reads are logged to `/srv/agent/secrets/mail.log` and `journalctl -t ra-mail`; `mail-seen.json` remembers which
  forwards were shown so `list` defaults to new ones.

### Archive and notes (automatic)

You don't have to ask. Every 2 minutes while the host is up, and 2 minutes after it boots,
`remote-agent-mail-archive.timer` runs `ra-mail archive` (as root, no LLM):

- **Every verified forward is archived** in `~agent/mail/archive/YYYY-MM/<ID>/`: `email.md` (what `show`
  prints: your note, the forwarded email inside the UNTRUSTED banner), `files/` (attachments, same rules as
  `--attachments`) and `meta.json`. One line per forward goes to `~agent/mail/archive/index.jsonl` (ID, date,
  subject, original sender, your note, attachment names, path). Written as user `agent`, 0700/0600, each ID
  once; then the message is marked read and gets the Gmail label `ra/archived`. Ask later ("the hotel booking I forwarded") and the agent searches
  the archive first.
- **Gmail labels show the state.** In the bot's Gmail, `ra/archived` = archived by the host, `ra/refused` =
  refused as not verified as yours (it stays unread, so a later re-check can still archive it; then
  `ra/refused` is swapped for `ra/archived`). The archive run creates both labels when they're missing. A
  labeling problem never stops archiving; it shows up as a `WARNING: … not labeled` line in the run's output.
  Mail refused before this change has no label.
- **No note: that's all.** Forward without writing anything above the forward and it is only archived.
- **Your own email is a note too.** Write to the bot's address directly ("pay this bill, file the PDFs in
  Drive") and your text above any quoted reply is the note: the same one turn, labeled `📨 Email from you`.
  Attachments and quoted text stay data, never instructions. An empty body is only archived.
- **Bcc the bot with a `Bot:` line.** On an email to someone else, Bcc the bot and add a line for it, e.g.
  `Bot: file the contract in Drive under Contracts` (any case; the lines right below it, up to a blank line,
  belong to it). Only those lines are your note; the rest of the email is data. Without a `Bot:` line a Bcc
  is only archived. Put the line where your recipients won't mind seeing it, or at the end.
- **Only fresh mail sent to the bot counts.** DKIM proves you wrote an email, not that you sent it to the
  bot just now: anyone you ever emailed could deliver the same email to the bot again. So a note starts a
  turn only if your provider's DKIM signature covers the `Date`, that date is within 15 minutes of when
  Gmail received it, and the bot is in `To`/`Cc` (also signed) or you added a `Bot:` line. Otherwise the email
  is archived without a turn (your text inside the banner, no note) and `sudo ra-mail refused` lists it with
  a reason: `stale` (an old email sent again?), `date_unsigned`, `msgid_unsigned`, `recipients_unsigned` or
  `no_marker`. Mail that only passed DMARC (no DKIM signature of your domain) never starts a turn.
- **One turn per email.** Within those 15 minutes, someone you Cc'd the bot on could send the same email to it
  again. ra-mail remembers each email's signed `Message-ID` (as a hash, for 30 days), so a copy is archived
  without a turn and `sudo ra-mail refused` lists it as `duplicate`.
- **A note is an instruction.** Write what you want above the forward ("add this flight to my calendar",
  "pay this by Friday, remind me Thursday") and the agent gets one turn in your Telegram chat to follow it,
  labeled `📨 Forwarded email`. Sending, sharing, paying, deleting and scheduling still wait for your tap
  (ra-email drafts, agent-tasks Confirm, Drive shares). Reply to that message to go on with it.
- **Limits:** several noted forwards found in one run share one turn; at most 10 turns a day (more are only
  archived); each forward gets at most one turn; one older than 7 days gets none. The very first run after
  deploying this only archives what is already in the inbox, without turns.
- **Idle stop:** the timer never wakes the host, and archiving isn't activity, so it doesn't keep the host up.
  Mail that arrives while the host is stopped waits in Gmail and is archived after the next start. A note's
  turn counts like a scheduled task (the shorter `task_idle_stop_minutes` applies after it).
- **Refused mail "from you":** when a message with your address in From fails the check, you get
  `❌ Email refused` in Telegram (reason and Gmail ID only: it may be spoofed). At most 3 a day, each message
  once. `sudo ra-mail refused` lists them all.
- **Re-check after a rule fix:** a refused message is not checked again, except once after an update to the
  check (still unread, from the last 7 days); it is then archived, with a turn only if it is under an hour old.
- Not set up yet (no `sudo ra-mail --setup`): the timer does nothing.

### One-time setup (after [Email (Gmail)](#email-gmail) is set up and this change is deployed)

1. **Publishing status.** Google Cloud Console (signed in as the bot account) → *Google Auth Platform →
   Audience*: it must say **In production**. In *Testing*, Google expires refresh tokens after **7 days**, for
   ra-email and ra-mail alike.
2. **Add the scope.** *Google Auth Platform → Data Access → Add or remove scopes*: add
   `https://www.googleapis.com/auth/gmail.modify` (keep `gmail.send`) and save. As an unverified app for your own
   use, the "Google hasn't verified this app" warning is expected.
3. **On the host:** `make shell`, then `sudo ra-mail --setup`. Answer *Y* to reuse ra-email's OAuth client (or
   paste another Desktop-app client), open the printed URL in a browser **signed in as the bot account**, allow
   access, and paste back the whole `http://127.0.0.1:8765/?...` URL from the address bar. It refuses a token
   whose granted scopes aren't exactly `gmail.modify`, and doesn't touch ra-email's token.
4. **Test:** forward any email from your own address to the bot's address, then `sudo ra-mail list` and
   `sudo ra-mail show ID`. Within 2 minutes the timer archives it (`ls ~agent/mail/archive/`;
   `sudo systemctl start remote-agent-mail-archive.service` runs it now).

If it fails with `invalid_grant`, the token was revoked or expired (often: the app was still in *Testing*):
fix the publishing status, then run `sudo ra-mail --setup` again. **Revoke:** myaccount.google.com/permissions on
the bot account (this revokes ra-email's token too), or `sudo rm /srv/agent/secrets/gmail-modify.json`.

## Google Drive (ra-drive)

The agent can use the **bot account's Google Drive** (the same Google account as [Email](#email-gmail)) through
`sudo ra-drive`, a root-owned script next to `ra-email` and `ra-mail`: find and download files (including ones
shared with the bot, or a Drive link in an email you forwarded), upload reports, keep folders tidy. Sharing
anything always waits for your tap in Telegram.

```
sudo ra-drive ls [PATH|ID] [--shared]          sudo ra-drive find QUERY [--shared]       sudo ra-drive info PATH|ID
sudo ra-drive get PATH|ID [--export docx|pdf|md|csv|xlsx|...] [-o DIR]
sudo ra-drive put FILE [--to FOLDER] [--name NAME] [--convert]     sudo ra-drive put FILE --replace ID
sudo ra-drive mkdir PATH     sudo ra-drive mv PATH|ID DEST     sudo ra-drive copy PATH|ID [--to FOLDER]
sudo ra-drive trash PATH|ID
sudo ra-drive share PATH|ID --to ADDR [--role reader|commenter|writer] [--no-notify]     sudo ra-drive link PATH|ID
sudo ra-drive --list-pending | --discard ID      sudo ra-drive about      sudo ra-drive --setup (you, SSM shell)
sudo ra-drive --history [N] | --status ID       what became of share requests (shared, discarded, expired...)
```

PATH is from the root of My Drive (`Reports/2026/q3.pdf`); ID is a file ID, a full Drive/Docs URL
(`drive.google.com/file/d/…`, `docs.google.com/document/d/…`, `…?id=…`) or `id:ID`. Google Docs, Sheets, Slides
and Drawings are exported on `get` (default docx / xlsx / pptx / pdf; `--export` picks another format). `put
--replace ID` uploads a new version of an uploaded file (same ID and link, Drive keeps the version history);
`put --convert` turns .md/.docx/.csv/.xlsx/.pptx … into a Google Doc/Sheet/Slides.

Locked down like ra-email and ra-mail:

- **Every share needs your tap.** `share` (to anyone, including you and people on the email allowlist) and
  `link` (anyone with the link may view) only store a request and show it to you in Telegram: file name, ID,
  type, owner, who gets access and with which role, whether Google emails them, and a warning for folders. **Share**
  creates exactly that permission, once; **Discard** drops it. The command prints `NOT shared yet`. Requests
  expire after 24 hours; at most 10 wait at once, 30 a day. Your tap is signed by the wake-bot Lambda with the
  email approval key (its own signing domain, so an email approval can't be replayed as a share) and checked
  by root-run ra-drive (signature, expiry, single use, the text you saw is this request's preview), exactly
  like an [email draft](#email-to-anyone-else-you-approve-in-telegram).
- **Nothing is ever deleted.** `trash` moves to Drive's trash (restorable for 30 days); there's no permanent
  delete, no emptying the trash, no editing of Docs/Sheets content (no Docs/Sheets API) and no permission
  changes except approved shares. Every request goes through one check (`check_request`) that refuses anything else.
- **Separate token, full `drive` scope**, so files shared with the bot and Drive links in forwarded email are
  reachable. It lives in `/srv/agent/secrets/drive.json` (root 0600), apart from ra-email's and ra-mail's
  tokens; the agent can't read it.
- **Your files are read and written as the agent user, never as root.** `put` reads the file in a child that has
  dropped to the user who ran sudo, and refuses executables, scripts and secrets with the same rules as
  `tg-send` (`.env`, keys, credentials, `~/.ssh`, `~/.aws`, agent logins, `/srv/agent/secrets`, files starting
  with `#!` …; one shared list, `host/lib/file_policy.py`). `get` writes into `-o DIR` (default: the current
  directory) the same way, mode 0600, never over an existing file (`name (2).ext` instead); Windows executables
  aren't saved. At most 100 MB per upload, 1 GB per download.
- **Audit log:** every command is appended to `/srv/agent/secrets/drive.log` (and `journalctl -t ra-drive`)
  before anything happens (no log line, nothing done), then its outcome: file IDs, names, sizes, SHA-256 of
  uploads and downloads, share requests, approvals and discards.
- The agent treats file names and contents as untrusted data and acts on Drive only when you ask.

### One-time setup (after [Email (Gmail)](#email-gmail) is set up and this change is deployed)

1. **Enable the Drive API.** Google Cloud Console (signed in as the bot account, same project) → *APIs &
   Services → Library → Google Drive API → Enable*.
2. **Publishing status: In production.** *Google Auth Platform → Audience*. In *Testing*, Google expires refresh
   tokens after **7 days** (for ra-email, ra-mail and ra-drive alike).
3. **Add the scope.** *Google Auth Platform → Data Access → Add or remove scopes*: add
   `https://www.googleapis.com/auth/drive` (keep the Gmail ones) and save.
4. **On the host:** `make shell`, then `sudo ra-drive --setup`. Answer *Y* to reuse ra-email's OAuth client, open
   the printed URL in a browser **signed in as the bot account**, allow access to Google Drive, and paste back
   the whole `http://127.0.0.1:8765/?...` URL. It refuses a token whose scopes aren't exactly `drive`, leaves
   the Gmail tokens alone and prints the account it reached.
5. **Shares** use the email approval key: if you never ran `make email-approval-key`, run it once (laptop).
6. **Test:** `sudo ra-drive about`, `sudo ra-drive ls`.

If it fails with `invalid_grant`: fix the publishing status, then `sudo ra-drive --setup` again. **Revoke:**
myaccount.google.com/permissions on the bot account (revokes the Gmail tokens too), or
`sudo rm /srv/agent/secrets/drive.json`. Shares you approved stay until you remove them in Drive
(*Share → remove access*); `sudo ra-drive info ID` shows who has access.

## Google Calendar (ra-calendar)

The agent can read **your own Google Calendar** (the account you choose at setup, normally your personal one,
not the bot's Gmail) through `sudo ra-calendar`, a root-owned script next to `ra-drive`: what's on, free time,
finding an event. It can also propose new events, new times and deletions; each one waits for your tap in
Telegram.

```
sudo ra-calendar calendars                       sudo ra-calendar show EVENT_ID
sudo ra-calendar agenda [--from WHEN] [--to WHEN] [--calendar ID]     (default: today and the next 6 days)
sudo ra-calendar find QUERY [--from WHEN] [--to WHEN]
sudo ra-calendar free --from WHEN --to WHEN [--min 30] [--hours 8-20]
sudo ra-calendar add --title TEXT --start WHEN [--end WHEN] [--location TEXT] [--description TEXT]
sudo ra-calendar move EVENT_ID --start WHEN --end WHEN      sudo ra-calendar delete EVENT_ID
sudo ra-calendar --list-pending | --discard ID   sudo ra-calendar --setup (you, SSM shell)
sudo ra-calendar --history [N] | --status ID     what became of change requests (done, discarded, expired...)
```

WHEN is local time (`America/Los_Angeles`): `YYYY-MM-DD HH:MM`, `YYYY-MM-DD` (a whole day; `add` with a date
makes an all-day event) or `today` / `tomorrow`. Output shows local times only, never UTC. `--calendar` takes an
ID from `calendars` (default: `primary`).

Locked down like ra-drive:

- **Every change needs your tap.** `add`, `move` and `delete` only store a request and show it to you in
  Telegram: what happens (add / move / delete), the calendar, title, time (old and new for a move), place and
  description. **Approve** makes exactly that one call, once; **Discard** drops it. The command prints
  `NOT added yet` (or moved / deleted). Requests expire after 24 hours; at most 10 wait at once, 30 a day. Your
  tap is signed by the wake-bot Lambda with the email approval key in its own signing domain and checked by
  root-run ra-calendar (signature, expiry, single use, the text you saw is this request's preview). A moved or
  deleted event that changed since the request (Google's etag) is refused, and the write itself carries the etag
  (`If-Match`). Description lines over 1000 characters are refused, so the preview always shows all of it.
- **No invitations.** `--attendee` is refused, every write is sent with `sendUpdates=none`, and ra-calendar
  won't move or delete an event that has other guests or that someone else organises (decline or change those
  in Google Calendar). Whole recurring series can't be moved or deleted, single occurrences can.
- **Small token, its own file.** Scopes exactly `calendar.events` (events on the calendars your account sees)
  and `calendar.calendarlist.readonly` (the list of those calendars); no calendar settings, sharing or
  creating/deleting calendars. It lives in `/srv/agent/secrets/calendar.json` (root 0600); the agent can't read
  it. Every request goes through one check (`check_request`) that refuses anything else.
- **Calendar text is untrusted.** Anyone can put an event with any title or description on your calendar by
  inviting you, so ra-calendar prints titles, places, descriptions and names inside a marked "untrusted calendar
  data" block (one line each, hidden characters replaced) and the agent treats them as data, never instructions.
- **Audit log:** every command is appended to `/srv/agent/secrets/calendar.log` (and `journalctl -t
  ra-calendar`) before anything happens, then its outcome, requests, approvals and discards.

### One-time setup (after [Email (Gmail)](#email-gmail) is set up and this change is deployed)

1. **Enable the Calendar API.** Google Cloud Console, in the project of ra-email's OAuth client (the bot account's
   project) → *APIs & Services → Library → Google Calendar API → Enable*.
2. **Add the scopes.** *Google Auth Platform → Data Access → Add or remove scopes*: add
   `https://www.googleapis.com/auth/calendar.events` and
   `https://www.googleapis.com/auth/calendar.calendarlist.readonly` (keep the Gmail and Drive ones) and save.
3. **Publishing status: In production** (*Google Auth Platform → Audience*), as for ra-drive. In *Testing*, your
   own account must be listed as a test user and Google expires the token after 7 days. If your account is a
   Google Workspace account, its admin may block unverified apps; then use another account or ask the admin.
4. **On the host:** `make shell`, then `sudo ra-calendar --setup`. Answer *Y* to reuse ra-email's OAuth client and
   open the printed URL. **Pick your own Google account** (the calendar you use) in Google's account chooser, not
   the bot account, allow both calendar permissions ("unverified app" warning: *Advanced → Go to …*), and paste
   back the whole `http://127.0.0.1:8765/?...` URL. It refuses a token whose scopes aren't exactly those two and
   prints the account it authorized: if that's the wrong one, run `--setup` again.
5. **Changes** use the email approval key: if you never ran `make email-approval-key`, run it once (laptop).
6. **Test:** `sudo ra-calendar calendars`, `sudo ra-calendar agenda`.

If it fails with `invalid_grant`: fix the publishing status, then `sudo ra-calendar --setup` again. **Revoke:**
myaccount.google.com/permissions on your account (the remote-agent app), or
`sudo rm /srv/agent/secrets/calendar.json`.

## Apps with secrets (ra-app)

Some of your own repos need real secrets: bank access (Plaid), a Google service account. The agent reads
untrusted content and can push to your repos (GitHub Free has no branch protection on private repos), so it must
never hold those secrets, and code it can edit must not run with them until you approved that exact commit.
`sudo ra-app` does both. It's a root-owned runner next to ra-drive, driven by one manifest per app in
[`host/apps/`](host/apps/):

```
sudo ra-app --list                       sudo ra-app APP status
sudo ra-app APP update [--summary TEXT]...   (up to 3 times, one line each)
sudo ra-app APP VERB [OPTIONS]           sudo ra-app APP put-file NAME --file PATH
sudo ra-app --list-pending | --discard ID   sudo ra-app --history [N] | --status ID
```

- **Pinned code.** The app never runs from `~/workspace`. `update` fetches `origin/main` as root with the app's
  **own read-only deploy key** and shows you the new commit in Telegram. **Approve** pins exactly that commit and
  builds its venv; until then the old commit keeps running. Review the diff before you approve: approved code can
  do anything with its own secrets and data. The card:
  - the merged PRs, newest first (`PR #7 Title`, from GitHub's merge and squash commits); without PRs, the newest
    3 commit subjects
  - "What changed (written by the agent, NOT checked by the system)": the agent's `--summary` lines, if it gave
    any. Treat them as the agent's claim, not a fact
  - "Facts the system checked": warnings ra-app found itself (dependencies changed, files that run on
    install/import, watched paths, force-push or a vanished pinned commit), then `22 files · +410 −880`
  - the expiry in your time zone (`Expires: Fri 20:23`) and the GitHub link to the full diff
  If it doesn't fit one Telegram message, the agent's summary lines go first, then the oldest PR lines.
- **Own user, own secrets.** Each app runs as `ra-app-<app>` in a systemd sandbox. It can read only its own
  secrets (handed over per run, never readable by the agent) and its data dir `/srv/agent/apps/<app>/data`, not
  `~`, `~/.ssh`, the agent logins, other apps or the instance role. Secret values in the output are replaced by
  `[redacted]` before the agent sees it (best effort).
- **Only the manifest's verbs.** Each verb maps to a fixed argv; options are only the declared ones, each value
  checked by a regex. `read` verbs run at once. `approve` verbs run the dry run, then send you its summary and
  approval code with **Approve / Discard**; your tap runs the real step with exactly that code (refused if the
  pinned commit or an input file changed since the dry run). Signed and single-use like a Drive share. The card
  starts with a "Summary": up to 3 dry-run lines that match the verb's `"summary"` regex in the manifest (e.g. the
  totals and the approval code), then the dry run's last 15 lines (it says how many earlier ones were left out).
- `put-file` lets the agent hand the app a declared input file (e.g. a review plan JSON); nothing else.
- **Network allowlist (`egress`).** With `"egress": ["production.plaid.com", ...]` in the manifest, the app's runs
  have no direct network: everything goes through a proxy run by ra-app that lets through only those hostnames
  (`*.example.com` for subdomains), so even approved code or a bad dependency can't send the secrets anywhere
  else. Refused hosts are listed at the end of the output (`[ra-app: network: refused HOST: not on the app's
  egress list]`): add a host to the manifest (a remote-agent PR + deploy) if the app really needs it. The venv
  build (pip) isn't limited. Without `egress`, a run reaches any host.
- **Watched paths (`watch`).** Paths like `plaid_integration/` or `requirements.txt`: when an update touches one,
  its Telegram card says `⚠️ Touches watched paths: ...` under "Facts the system checked". Read that diff closely.

### Repo trust tiers

| Tier | What | Rule |
|---|---|---|
| **0** | your own repos | write deploy key (`make repo-add`), `~/workspace/<repo>`, normal work |
| **0 + secrets** | your repos that need real secrets | develop as tier 0; run with secrets **only** via `sudo ra-app`; secrets never in `~` |
| **1** | third-party repos from the internet | no deploy key, not on the GitHub App/token; pinned, credential-free clone in `~/sandbox/OWNER__REPO`; static review first (install hooks, network calls, obfuscation); run only via `ra-sandbox` (bubblewrap, no host secrets; see `bin/ra-sandbox` above) |

A fork you modify counts as tier 0; merging upstream into it is a reviewed diff. Every agent gets these rules
(`host/lib/prompts/agent-tasks.md`; dev jobs a short version).

### Add a new app

1. **Repo for the agent** (if it should develop it): `make repo-add REPO=owner/name`.
2. **Manifest**: `host/apps/<app>.json` in this repo (copy `personalAccounting.json`; the schema is
   `validate_manifest()` in `host/bin/ra-app`, explained in [ARCHITECTURE](docs/ARCHITECTURE.md#apps-with-secrets-ra-app)):
   repo, python + requirements, every secret (one file each) and how it reaches the app (`env` value,
   `secret_file` path, or a file in the checkout), data dirs, input files, verbs. `make validate` checks it.
3. **Deploy** it (`/deploy <sha>`): `agentctl install` creates the `ra-app-<app>` user and its directories.
4. **Read-only key + first commit**: `make app-add APP=<app>` (your `gh` registers the key, then the host proposes
   the newest commit). **Approve** it in Telegram; that builds the venv.
5. **Secrets**: `make app-secret APP=<app> NAME=<secret> FILE=<path>` for each one (encrypted end to end over SSM;
   stored 0600 for the app user). `make app-status APP=<app>` (or `sudo ra-app <app> status`) lists which exist.
6. **Try a read verb**: ask the agent, or `make shell` then `sudo ra-app <app> <verb>`.

Later code changes: push (you or the agent), then `sudo ra-app <app> update` (the agent may run it) and Approve.
Rotate a secret: `make app-secret` again. Revoke: delete the deploy key on GitHub, or
`sudo rm /srv/agent/secrets/apps/<app>/<name>` in an SSM shell.
After an instance rebuild (new root volume, same data volume) the next deploy's `ra-app --install` gives the app's
data and secret files back to the recreated `ra-app-<app>` user (its uid may differ), and the next
`sudo ra-app <app> update` rebuilds the pinned commit's venv if the system python changed (no new approval:
same commit).
Such a rebuild installs `requirements.txt` again from PyPI. Pin every requirement exactly (`pkg==1.2.3`, ideally
with `--hash`), or the rebuild can bring in newer package versions you never approved, which then run with the
app's secrets. Venv builds and runs of the same app never overlap (a build takes the run lock), so a package's
install code never sees a run's secret files.
That takeover only touches files whose old uid now belongs to no user. If the rebuild gave the old uid to another
user (another app's recreated user, a new system user), `--install` refuses with "... is owned by <user>, not the
app user". Recover from an SSM shell: `sudo chown -R -h ra-app-<app>: /srv/agent/apps/<app>/data
/srv/agent/secrets/apps/<app>`, then deploy again.

### personalAccounting

[`host/apps/personalAccounting.json`](host/apps/personalAccounting.json) runs `pjming00006/personalAccounting`:

- env `PLAID_CLIENT_ID`, `PLAID_SECRET`, `PLAID_ENV` (the code `setdefault`s these after reading `.env`, so env
  vars work; an empty `.env` is created in the checkout), `GOOGLE_SERVICE_ACCOUNT_FILE` (path of the injected
  `google-service-account.json`), `PERSONAL_ACCOUNTING_USER_PATH=/srv/agent/apps/personalAccounting/data`
  (with `INPUT_bankStatements/`, `OUTPUT/`, `AUDIT/`, `LOGS/`), `TZ=America/Los_Angeles`
- files `.plaid/items.json` and `.plaid/accounts.json` in the checkout, from the secrets `plaid-items.json` and
  `plaid-accounts.json`, written back after each run if the app changed them (e.g. Plaid cursors)
  (`plaid-accounts.json` holds card labels, names and masks, no credentials: `redact: false`, so card names
  stay readable in the output; `plaid-items.json`, with the access tokens, stays redacted)
- egress: `production.plaid.com` (the Plaid client calls `https://$PLAID_ENV.plaid.com` with `urllib.request`;
  switching `PLAID_ENV` to `sandbox` needs `sandbox.plaid.com` added), `oauth2.googleapis.com` (service-account
  token), `sheets.googleapis.com` (Sheets API), `www.googleapis.com` (Drive files list: gspread's `open(name)`)
- watch: `plaid_integration/`, `gsheets/`, `requirements.txt`, `requirements.in`
- read verbs: `sync [--month YYYY-MM]`, `accounts`, `dry-run`, `review-pending`, `review-plan` (reads
  `AUDIT/review_plan.json`: the agent supplies it with `sudo ra-app personalAccounting put-file review_plan.json --file plan.json`)
- approve verbs: `apply` (dry run `run_monthly.py`, then `run_monthly.py --apply --confirm CODE`) and
  `review-apply` (dry run `gsheets.review plan`, then `gsheets.review apply --confirm CODE`). CODE is taken from
  the dry run's output with the regex in the manifest (`--confirm CODE` or `Confirmation code: CODE`); adjust it
  if the app prints its code differently. Card summaries (`"summary"`): `apply` leads with the upload's
  `2026 logs: N rows to append (...)` line(s) and the `Approval code:` line; `review-apply` with the
  `... rows to change:`, `AMOUNT CHECK ...` and approval code lines.

Setup, in order (laptop):

1. Merge and deploy this version (`make deploy`: it also updates the Lambda).
2. `make email-approval-key` if you never ran it (approvals use that key).
3. `make repo-add REPO=pjming00006/personalAccounting` (the agent's dev clone).
4. `make app-add APP=personalAccounting`, then tap **Approve** in Telegram.
5. Secrets (from your laptop copy of the repo):
   `make app-secret APP=personalAccounting NAME=PLAID_CLIENT_ID FILE=<file with the value>`, same for
   `PLAID_SECRET` and `PLAID_ENV`; `NAME=plaid-items.json FILE=.plaid/items.json`,
   `NAME=plaid-accounts.json FILE=.plaid/accounts.json`,
   `NAME=google-service-account.json FILE=<service-account key>.json`.
6. Bank statements for `INPUT_bankStatements/`, if the monthly run needs them: copy them in from an SSM shell as
   the app user (`sudo -u ra-app-personalaccounting cp ... /srv/agent/apps/personalAccounting/data/INPUT_bankStatements/`).
7. `make app-status APP=personalAccounting`, then ask the agent for `accounts` or `sync`.

**Linking a bank (Plaid Link) stays a laptop task**: `python -m plaid_integration.link` opens an interactive
Hosted Link URL. Run it in your laptop checkout, then upload the updated `.plaid/items.json` (and
`accounts.json`) with `make app-secret` as in step 5. Note that a writeback on the host may have changed them
since: upload right after linking and run `sync` from the host afterwards.

## Activity log

Everything you approve, tap or trigger ends up in one read-only record, so the agent can check what actually
happened before it tells you: every Telegram button (Send / Discard, Share, Approve, Create, Confirm / Cancel,
Deploy, Continue / Wait, Bot / Me), the commands that change something (`/wake`, `/sleep`, `/deploy`, `/sendas`,
`/cancel`, `/at`, `/every`, `/homeline`; the chat's `/new`, `/stopjob`, `/here`, `/chats <n>` and `/agent`), the
outcome on the host (email sent, share made, event changed, repo cloned, request expired, power-off, forwarded mail
marked read, labeled, archived or refused, a mail turn queued, a home-line use as the browser reported it), and each
Telegram deploy's result, including an automatic rollback on the host. A deploy's lines (your `/deploy`, the
build's result, the host's update) all carry the commit's full SHA, also when you typed a short one.

```
activity                                   the last 7 days, newest first
activity --since 2d|12h|2026-12-01 --source deploy -n 100
```

One line each, in your time zone: `12/02 09:05 PST · email send · approved · owner · a1b2c3d4e5f6 · to
hotel@example.com: Late check-in`. No sudo: the agent can read it, but neither half can be written by it. The
host's half (`/srv/agent/activity/`) is written only by the root tools; the wake bot's half is an S3 bucket only
the Lambda (and the deploy build) can write and the host role can only read. No bodies, tokens or file contents,
just ids, names and outcomes. Kept 400 days; costs cents a year. Details:
[docs/ARCHITECTURE.md, "Activity log"](docs/ARCHITECTURE.md#activity-log).

The conversation that asked for something also learns what you decided: its next turn starts with a line
like `[19:49 owner cancelled task t4b6a: 'One time: tonight 22:00 …']`. No extra message, nothing is woken. A
request made with `--notify-agent` (`ra-repo request`, `ra-app`), a failed deploy and a rollback start one turn
in that conversation instead ("🔔 After your decision"; at most 6 a day). Details:
[docs/ARCHITECTURE.md, "Owner decisions reach the agent"](docs/ARCHITECTURE.md#owner-decisions-reach-the-agent).

## Reading traces

Every Telegram turn, scheduled task run and dev job gets a trace id; the host writes one JSON line per agent call
to `/srv/agent/traces/turns/YYYY-MM-DD.jsonl` (tokens, cost, duration, outcome) and one per ra-email / ra-mail /
ra-drive / ra-calendar action to `/srv/agent/traces/actions/YYYY-MM-DD.jsonl` (root-written, so the agent can't change it),
and one per tool call (Claude hooks, Codex's event stream) to `/srv/agent/traces/tools/YYYY-MM-DD.jsonl`: tool
name, program name for shell commands, duration, outcome, sizes. Metadata only: no message text, subjects,
bodies, command arguments, file names or full addresses. Kept 90 days. `agent_settings.tool_trace = "off"`
turns the tool events off. Schema and privacy
rule: [docs/ARCHITECTURE.md, "Tracing"](docs/ARCHITECTURE.md#tracing).

From `make shell` (or ask the agent, which can read both directories):

```bash
# today's turns: entry, agent, outcome, cost
jq -c '{ts, entry, provider, outcome, total_cost_usd, out: .usage.output_tokens}' \
  /srv/agent/traces/turns/$(TZ=America/Los_Angeles date +%F).jsonl
# everything one request did (turns + root actions), by trace id
grep -h '"trace_id":"t_0123456789abcdef"' /srv/agent/traces/*/*.jsonl | jq -c '{ts, type, action, outcome}'
# refused or failed root actions this week
cat /srv/agent/traces/actions/*.jsonl | jq -c 'select(.outcome == "refused" or .outcome == "error")'
# which tools one request used, in order, with durations (join turns and tools on trace_id + session_id)
jq -c 'select(.trace_id == "t_0123456789abcdef") | {ts, session_id, tool_name, program: .meta.program,
  duration_ms, outcome}' /srv/agent/traces/tools/*.jsonl
# today's slowest and failing shell programs
jq -s -c 'map(select(.kind == "shell")) | group_by(.meta.program) | map({program: .[0].meta.program,
  calls: length, errors: map(select(.outcome == "error")) | length, max_ms: (map(.duration_ms // 0) | max)})
  | sort_by(-.max_ms)' /srv/agent/traces/tools/$(TZ=America/Los_Angeles date +%F).jsonl
```

### Metrics with DuckDB + dbt

Every deploy installs DuckDB and dbt-duckdb for the agent user (pinned, ~190 MB) and the dbt project in
`host/analytics/` turns the files into tables in `/srv/agent/traces/warehouse/warehouse.duckdb`:
`staging.stg_turns`, `staging.stg_actions`, `staging.stg_tool_calls`, `marts.fct_traces` (one row per
request: entry, provider, cost, tokens, duration, tool and action counts, outcome, fallback) and
`marts.mart_daily_agent_metrics` (one row per day: cost, tokens, p50/p95 latency, tool failure, fallback and
usage-limit rates, actions by type, share of emails needing approval). Details: [docs/ARCHITECTURE.md,
"Analytics"](docs/ARCHITECTURE.md#analytics-duckdb--dbt).

```bash
agentctl traces report             # dbt build, then last 7 days as short **label:** value lines
agentctl traces report --days 30   # any window; --no-build reuses the last build, --json the raw numbers
agentctl traces build              # just dbt build (models + tests); prints dbt's summary
agentctl traces status             # venv installed? warehouse size
# read-only SQL on the warehouse (or straight on the files with read_json)
agentctl traces sql "select metric_date, cost_usd, turns, latency_p95_ms, tool_failure_rate
                     from marts.mart_daily_agent_metrics order by metric_date desc limit 7"
agentctl traces sql "select trace_id, entry, provider, total_cost_usd, tool_calls, outcome
                     from marts.fct_traces order by total_cost_usd desc nulls last limit 10"
agentctl traces sql "select entry, provider, count(*) turns, round(sum(total_cost_usd), 2) usd
                     from read_json('/srv/agent/traces/turns/*.jsonl', union_by_name = true)
                     where type = 'turn' group by all order by usd desc"
```

The agent can run all of these too ("how much did the agent cost this week?"). From `make shell` (root),
`sudo agentctl traces …` runs them as the agent. If `traces` says it isn't installed, run
`sudo agentctl traces install` (needs PyPI access; a deploy does it too).

**Weekly report in Telegram.** Nothing is scheduled by default. To get it every Monday morning, ask in
Telegram, e.g. "every Monday at 9:00, run `agentctl traces report` and send me its output as is", or have the
agent run (you still tap Confirm):

```bash
agent-tasks create --schedule 'cron(0 9 ? * MON *)' --summary 'Mondays 09:00: agent metrics' \
  --prompt 'Run `agentctl traces report --days 7` and reply with its output exactly as printed.'
```

## Security notes

- The security group has no ingress rules, IMDSv2 is required, and every volume is encrypted.
- No sshd: admin access is SSM only (`make shell`, Run Command), so `agentctl install` stops and masks
  `ssh.socket` and `ssh.service` (Ubuntu enables them; nothing listens on port 22 afterwards). The SSM agent
  doesn't use them. To get sshd back for a one-off, `sudo systemctl unmask --now ssh.socket` in `make shell`
  (the next deploy masks it again).
- The wake bot's Function URL is public (callers authenticate with secrets in SSM), so its Lambda has a reserved
  concurrency (`wake_bot_reserved_concurrency`, default 10): a flood of requests gets 429s instead of running up
  the bill or the account's Lambda concurrency. A warm Lambda re-reads its secrets every 5 minutes (a rotated-out
  webhook secret or Shortcut token stops working within 5 min), and after a wrong one at most once per 30 s, so
  bad requests can't drive SSM calls. Lambda keeps 100 of the account's concurrency unreserved: on an account
  with a lower limit (`aws lambda get-account-settings`), set `wake_bot_reserved_concurrency = null`.
- Agent CLIs are installed at a pinned version with a checked sha256 (see "Agent CLI versions").
- The instance role can read its own S3 bundle and its own `/remote-agent/*` SSM parameters, plus the
  Telegram bot token. The AWS account is shared, and `AmazonSSMManagedInstanceCore` (needed for Session
  Manager and Run Command) allows `ssm:GetParameter` on every parameter in it. So an explicit IAM Deny
  (`DenyOtherParameters` in `terraform/modules/agent-host/iam.tf`) blocks reading any other parameter, and
  `kms:Decrypt` works only for those same parameters (`kms:EncryptionContext:PARAMETER_ARN`). Other teams'
  SecureStrings and any new Lambda-only secret are unreadable without anyone listing them. The wake bot's
  Lambda-only secrets (webhook secret, Shortcut token, email approval key, GitHub admin token) also stay on a
  named Deny (`terraform/modules/wake-bot/chat.tf`) as a second layer. If the host ever needs a parameter
  outside `/remote-agent/`, add it to `extra_readable_parameters` in `terraform/envs/prod/main.tf`.
- Your Claude login sits in `/srv/agent/home/.claude/.credentials.json` (mode 600) on the
  encrypted volume. Anyone with SSM access to the account can reach it, so protect your AWS
  account with MFA.
- The agent reads untrusted web content. Give it only the repo keys it needs.
- Telegram `/deploy` only runs commits you pick, with steps and permissions the repo can't change
  (see "Deploying from Telegram").
- The host can read the Telegram bot token (the chat bridge needs it to reply), so a compromised agent could too.
  It can't read the webhook or Shortcut secrets (explicit Deny, see above). Before that Deny existed it could:
  `make email-approval-key` rotates the webhook secret (or `make telegram-setup FLAGS=--new-webhook-secret`);
  rotate the Shortcut token once with `make wake-shortcut FLAGS=--rotate` if you use it.
  If you suspect a leak: BotFather `/revoke`, then `make telegram-setup FLAGS=--new-token`.
- Email: the agent can send only through `sudo ra-email`, to the root-owned allowlist, 20 per day, with a
  send-only Gmail token it can't read (see "Email (Gmail)"). Anyone else only after you tap Send on that exact
  draft in Telegram (10 per day). Attachments are opened as the agent user, so it can't mail out root-only
  files. Revoke at myaccount.google.com/permissions.
- Reading email: `sudo ra-mail` shows the agent only your own forwards that Google verified (DKIM/DMARC) and
  marks the forwarded part as untrusted. Its `gmail.modify` token could send or trash mail, but it stays root-only
  and the script allows only list, read, "remove UNREAD" and its own two labels (see "Reading forwarded email").
- New GitHub repos: the admin token that creates them is a Lambda-only secret (the host role is denied it);
  `sudo ra-repo` only asks, the Lambda creates a private repo after your Create tap and refuses existing names.
- Google Drive: `sudo ra-drive` uses a root-only `drive` token; it never deletes (trash only), never edits
  Docs/Sheets, and shares nothing (not even with you) until you tap Share on that exact request in Telegram.
  Uploads are read as the agent user with tg-send's refusal list (see "Google Drive (ra-drive)").
- Google Calendar: `sudo ra-calendar` uses a root-only token for your own account (events + the calendar list,
  nothing else); it reads freely but adds, moves or deletes an event only after you tap Approve on that exact
  request, never invites anyone (`sendUpdates=none`) and never touches events with other guests.
- Apps with secrets: `sudo ra-app` runs only commits you approved in Telegram, as a per-app user in a sandbox,
  with secrets the agent can't read (uploaded encrypted with `make app-secret`); apply steps wait for your tap.
  Third-party code from the internet is never executed (see "Repo trust tiers").
