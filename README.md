# amadeus-agent

A self-hosted personal AI agent with memory, driven from a chat app, that waits for the owner's approval tap
before any risky action.

The code, paths and commands still use the project's working name, `remote-agent`.

```mermaid
flowchart LR
  phone["Phone<br/>chat app"] -->|webhook| lambda["Lambda<br/>wake bot"]
  lambda -->|start| host
  lambda --> queue[("SQS")]
  sched["Scheduler"] --> lambda
  queue --> bridge
  subgraph host["EC2 host: no inbound ports, stops when idle"]
    bridge["chat bridge"] --> agent["coding agent<br/>(Claude Code, Codex, gateway models)"]
    agent --> memory[("shared memory")]
    agent -->|narrow sudo| tools["root tools: email, calendar,<br/>Drive, repos, apps"]
  end
  tools -->|approval card| phone
```

- **Approval by construction:** the agent runs unprivileged; root-owned tools hold the credentials and only an
  owner tap completes an outward action ([highlight 1](docs/HIGHLIGHTS.md#1-human-in-the-loop-by-construction-not-by-prompt),
  [security boundaries](docs/architecture/security.md#7-security-boundaries)).
- **Untrusted input stays data:** mail, web pages and third-party code are labelled, sandboxed and
  egress-limited ([highlight 2](docs/HIGHLIGHTS.md#2-treating-every-input-as-untrusted)).
- **Agents build it:** dev agents write PRs, reviewer agents grade them against a written review policy, the
  owner merges and deploys from the phone with auto-rollback
  ([highlight 3](docs/HIGHLIGHTS.md#3-agents-building-the-system-that-runs-them),
  [shipping changes](docs/architecture/shipping.md#6-shipping-changes)).
- **Traced end to end:** every turn, tool call and approval is a metadata-only trace event, queried with DuckDB
  ([highlight 4](docs/HIGHLIGHTS.md#4-observability-for-agents-not-just-for-me),
  [tracing](docs/architecture/tracing.md#tracing)).
- **Neutral by design:** agent provider, chat platform and owner settings are swappable config
  ([highlight 5](docs/HIGHLIGHTS.md#5-provider--and-platform-neutral-down-to-a-self-hosted-model)).

How it fits together: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). How it was built: [HISTORY.md](HISTORY.md).
License: [Apache-2.0](LICENSE).

## Running it

A low-cost AWS host runs the coding agent on your **subscription** (interactive login, no API keys), reachable
from the **Claude app** (Remote Control) and from **Telegram**. It wakes from your phone. Admin access is through
AWS SSM Session Manager, with no SSH keys.

## Docs

- **[docs/HIGHLIGHTS.md](docs/HIGHLIGHTS.md)**: what it does and why it's interesting.
- **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**: how it fits together (routing, scheduling, power, deploys,
  security boundaries, costs); one file per subsystem in [docs/architecture/](docs/architecture/).
- [docs/MCP.md](docs/MCP.md): shared MCP servers. [docs/STYLE.md](docs/STYLE.md): the style guide for
  everything the owner sees.
- Setup and usage guides, one file per feature in [docs/setup/](docs/setup/). A new feature gets its own file
  there and one line here, so unrelated changes don't edit the same file:

  - [Architecture](docs/setup/overview.md#architecture)
  - [Layout](docs/setup/layout.md#layout)
  - [Testing](docs/setup/testing.md#testing)
  - [CI results](docs/setup/ci-results.md) for pushes to `main` (docs-only pushes are skipped), manual runs
    and host pre-merge checks
  - [Cost (us-west-2, on-demand)](docs/setup/cost.md#cost-us-west-2-on-demand)
  - [Account budget alerts](docs/setup/budget-alerts.md#account-budget-alerts)
  - [Data volume snapshots](docs/setup/snapshots.md#data-volume-snapshots)
    - [Restore from a snapshot](docs/setup/snapshots.md#restore-from-a-snapshot)
  - [Day to day](docs/setup/day-to-day.md#day-to-day)
  - [Model capabilities and settings](docs/architecture/model-capabilities.md#model-capabilities-and-settings)
  - [Deploying from Telegram](docs/setup/telegram-deploy.md#deploying-from-telegram)
    - [Deploy or deploy now](docs/setup/telegram-deploy.md#deploy-or-deploy-now)
  - [Waking from your phone](docs/setup/wake.md#waking-from-your-phone)
    - [AWS bill from Telegram](docs/setup/wake.md#aws-bill-from-telegram)
    - [Telegram bot (one-time)](docs/setup/telegram.md#telegram-bot-one-time)
    - [Chatting from Telegram](docs/setup/telegram.md#chatting-from-telegram)
      - [Conversations: reply-to-switch and the idle notice](docs/setup/telegram.md#conversations-reply-to-switch-and-the-idle-notice)
      - [Group conversation card](docs/setup/group-cards.md#group-conversation-card)
      - [Files: photos and documents](docs/setup/telegram.md#files-photos-and-documents)
      - [Chat fallback](docs/setup/telegram.md#chat-fallback)
    - [Scheduled tasks](docs/setup/scheduled-tasks.md#scheduled-tasks)
    - [Check-ins](docs/setup/check-ins.md)
    - [Dev jobs (background dev ⇄ review loop)](docs/setup/dev-jobs.md#dev-jobs-background-dev--review-loop)
    - [Add a repo for Subscriptions](docs/setup/pr-subscriptions.md)
    - [Dependabot (dependency updates)](docs/setup/dependabot.md#dependabot-dependency-updates)
    - [iOS Shortcut / Siri (optional)](docs/setup/ios-shortcut.md#ios-shortcut--siri-optional)
  - [User settings](docs/setup/user-settings.md)
  - [Instance switches](docs/architecture/instance-switches.md)
  - [Slack mention pilot](docs/setup/slack-pilot.md)
  - [Login accounts](docs/setup/accounts.md#login-accounts)
  - [Optional host tools](docs/setup/host-tools.md)
  - [Job routing (/routes)](docs/setup/routing.md#job-routing-routes)
    - [Smoke test after deploy](docs/setup/routing.md#smoke-test-after-deploy)
  - [Named agent profiles](docs/setup/agent-profiles.md)
  - [Reasoning effort in chat](docs/setup/chat-reasoning.md)
  - [Agent CLI versions](docs/setup/cli-versions.md#agent-cli-versions)
  - [Switching agent provider](docs/setup/switching-provider.md#switching-agent-provider)
  - [Shared agent memory](docs/setup/memory.md#shared-agent-memory)
    - [Nightly backup to GitHub](docs/setup/memory.md#nightly-backup-to-github)
  - [MCP servers (extra tools for the agents)](docs/setup/mcp.md#mcp-servers-extra-tools-for-the-agents)
  - [Model gateway (LiteLLM)](docs/setup/model-gateway.md#model-gateway-litellm)
    - [Chat with it from Telegram (the `local` agent)](docs/setup/model-gateway.md#chat-with-it-from-telegram)
    - [DeepSeek (the `deepseek` agent)](docs/setup/model-gateway.md#deepseek-the-deepseek-agent)
  - [Browser home line](docs/setup/home-line.md#browser-home-line)
    - [One-time setup (after this change is deployed; on the Mac, from this checkout)](docs/setup/home-line.md#one-time-setup-after-this-change-is-deployed-on-the-mac-from-this-checkout)
  - [Laptop agent browser](docs/setup/laptop-browser.md#laptop-agent-browser)
    - [Trial checklist (not verified before you run it)](docs/setup/laptop-browser.md#trial-checklist-not-verified-before-you-run-it)
  - [GPU model box (on-demand, off by default)](docs/setup/gpu-model.md#gpu-model-box-on-demand-off-by-default)
  - [Skills (reusable agent instructions)](docs/setup/skills.md#skills-reusable-agent-instructions)
  - [Giving the agent repos](docs/setup/repos.md#giving-the-agent-repos)
    - [New GitHub repos (ra-repo)](docs/setup/repos.md#new-github-repos-ra-repo)
    - [GitHub PR status (ra-github)](docs/setup/repos.md#github-pr-status-ra-github)
  - [Email (Gmail)](docs/setup/email.md#email-gmail)
    - [One-time setup (laptop browser + `make shell`)](docs/setup/email.md#one-time-setup-laptop-browser--make-shell)
    - [Email to anyone else (you approve in Telegram)](docs/setup/email.md#email-to-anyone-else-you-approve-in-telegram)
  - [Reading forwarded email (ra-mail)](docs/setup/mail.md#reading-forwarded-email-ra-mail)
    - [Archive and notes (automatic)](docs/setup/mail.md#archive-and-notes-automatic)
    - [One-time setup (after Email (Gmail) is set up and this change is deployed)](docs/setup/mail.md#one-time-setup-after-email-gmail-is-set-up-and-this-change-is-deployed)
  - [Mail correspondents](docs/setup/mail-correspondents.md#mail-correspondents)
  - [Google Drive (ra-drive)](docs/setup/drive.md#google-drive-ra-drive)
    - [One-time setup (after Email (Gmail) is set up and this change is deployed)](docs/setup/drive.md#one-time-setup-after-email-gmail-is-set-up-and-this-change-is-deployed)
  - [Google Calendar (ra-calendar)](docs/setup/calendar.md#google-calendar-ra-calendar)
    - [One-time setup (after Email (Gmail) is set up and this change is deployed)](docs/setup/calendar.md#one-time-setup-after-email-gmail-is-set-up-and-this-change-is-deployed)
  - [Apps with secrets (ra-app)](docs/setup/ra-app.md#apps-with-secrets-ra-app)
    - [Repo trust tiers](docs/setup/ra-app.md#repo-trust-tiers)
    - [Add a new app](docs/setup/ra-app.md#add-a-new-app)
    - [Optional app modules](host/modules/)
  - [Activity log](docs/setup/activity-log.md#activity-log)
  - [Reading traces](docs/setup/traces.md#reading-traces)
    - [Metrics with DuckDB](docs/setup/traces.md#metrics-with-duckdb)
    - [First-turn recall measurements](docs/setup/recall-shadow.md)
  - [Security notes](docs/setup/security.md#security-notes)

Quick start: the two sections below, then [Day to day](docs/setup/day-to-day.md#day-to-day).

## Prerequisites (laptop)

Install `curl` and the Python minor version in [`.python-version`](.python-version).
It matches the host's Python 3.12. Any patch release works.
On macOS, run `brew install python@3.12`. On Ubuntu 24.04, run
`sudo apt install python3.12 python3.12-venv`.

```bash
make dev    # Python deps from requirements-dev.txt + Terraform (.terraform-version) + AWS CLI v2 + SSM plugin
```

Setup looks for `python3.12` on `PATH`, then in Homebrew's usual locations on macOS.
If `.venv` uses another minor version, setup rebuilds it. For Python tools alone, run
`make dev-code`. It keeps any existing Terraform, AWS CLI v2 and Session Manager plugin.
Laptop scripts use `.venv/bin/python` even when you run them outside Make.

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
