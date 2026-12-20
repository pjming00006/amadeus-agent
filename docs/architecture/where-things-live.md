Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## 9. Where things live

| Thing | Location | Created by |
|---|---|---|
| Terraform state | S3 `remote-agent-tfstate-<account>` | `make bootstrap` |
| Instance, VPC, IAM, EBS, S3 bundle, SSM config | `terraform/modules/agent-host` | `make apply` |
| Daily data volume snapshots (DLM policy + role) | `terraform/modules/agent-host/snapshots.tf` | `make apply` (laptop) |
| Memory backup clone / repo | Configured checkout → private GitHub repo (for example, `OWNER/memory-backup`) | [Memory backup setup](instance-switches.md#shared-memory-and-backup); pushed by `remote-agent-memory-backup.timer` |
| Lambda, Function URL, SQS, Scheduler group + role | `terraform/modules/wake-bot` | `make apply` |
| Bot token, webhook secret, Shortcut token | SSM `/remote-agent-wake/secrets/*` (SecureString) | `make telegram-setup`, `make wake-shortcut` |
| Email approval key (Lambda-only in SSM + root copy on the host) | SSM `/remote-agent-wake/secrets/email-approval-key`, `/srv/agent/secrets/approval.key` | `make email-approval-key` |
| Telegram allowlist, time zone, idle limits | `terraform.tfvars` (gitignored; keep a copy) | you |
| Claude login, SSH deploy keys, repos, chat state | `/srv/agent` EBS volume | `make login`, `make repo-add`, the bridge |
| Logins of non-default accounts (`~/.claude-NAME`, `~/.codex-NAME`, 0700; `agent_settings.accounts`); chat state stores a profile ID | `/srv/agent` EBS volume | `sudo agentctl login <p> --account NAME`; Telegram `/new PROFILE` |
| Scheduled tasks | EventBridge Scheduler group `remote-agent-wake-tasks` | the bot (`/at`, `/every`, `agent-tasks` + Confirm) |
| Host code | `host/` → S3 → `/opt/remote-agent` | `make deploy` |
| Dev job GitHub App (ID + private key; PRs, reviews and job commits as `<app-slug>[bot]`) | SSM `/remote-agent/secrets/github-app-{id,private-key}` (SecureString); the App itself on GitHub | you (GitHub settings), `make github-app` |
| Dev job PR token (fallback without the App; posts as you) | SSM `/remote-agent/secrets/github-pr-token` (SecureString) | `make github-pr-token` |
| Shared agent memory + owner instructions (`INSTRUCTIONS.md`) | `~/agent-memory` on the EBS volume | the agents; `agentctl install` (migration, links) |
| Files you send in Telegram | `~/files/YYYY-MM-DD/` on the EBS volume (agent only, 0700) | the bridge (`chat_files.py`); deleted only when you ask the agent |
| Root tools' shared code (`ra_common`) | `/usr/local/lib/remote-agent/ra_common` (root:root 0755/0644; root volume) | `agentctl install`, from `host/rootlib` |
| Email: Gmail OAuth token, recipient allowlist (+ temporary entries), From alias, drafts, send log + rate-limit state | `/srv/agent/secrets` (root 0700) on the EBS volume | `sudo ra-email --setup` / `--add-recipient` (owner, `make shell`); dir by `agentctl install` |
| Email reading: ra-mail's `gmail.modify` token (`gmail-modify.json`), seen state, archive state, read log | `/srv/agent/secrets` (root 0700) on the EBS volume | `sudo ra-mail --setup` (owner, `make shell`) |
| Forwarded-email archive (`email.md`, attachments, `index.jsonl`) | `~agent/mail/archive/` on the EBS volume | `ra-mail archive` (root timer, written as `agent`) |
| Forwarded-email turn spool | `/srv/agent/mail-turns/` (root:agent 0750) | `ra-mail archive`; read by the chat bridge |
| Failed-job spool + done state | `~/.local/state/remote-agent/job-failures/`, `job-failures.json` | dev job worker; read by the chat bridge |
| Google Calendar: ra-calendar's token for your own account (`calendar.json`), change requests (`calendar-pending/`), audit log (`calendar.log`) | `/srv/agent/secrets` (root 0700) on the EBS volume; the events in your Google account | `sudo ra-calendar --setup` (owner, `make shell`); requests by the agent, approvals by your Telegram tap |
| Google Drive: ra-drive's `drive` token (`drive.json`), share requests (`drive-pending/`), audit log (`drive.log`) | `/srv/agent/secrets` (root 0700) on the EBS volume; the files themselves in the bot account's Drive | `sudo ra-drive --setup` (owner, `make shell`); requests by the agent, approvals by your Telegram tap |
| Apps with secrets: manifests | `host/apps/` and `host/modules/*/apps/` → same paths under `/opt/remote-agent/` | you (PR + deploy) |
| Apps with secrets: secrets, pinned SHA, requests, read-only deploy key, run log | `/srv/agent/secrets/apps/<app>/` (app user 0600), `/srv/agent/secrets/ra-app/` (root 0700) | `make app-secret`, `make app-add`; pins and applies by your Telegram tap |
| Apps with secrets: bare repo, venvs, data dir | `/srv/agent/apps/<app>/` (`root:ra-app-<app>` 0750; `data/` the app user's) | `ra-app` (`update`, approvals, runs); dirs by `agentctl install` |
| Browser home line: config, proxy token, DH key, approval requests, audit log | `/srv/agent/secrets/home-line/` (root 0700) on the EBS volume | `make home-line-setup` (`ra-homeline --setup`), `ra-homeline --spool` |
| Browser home line: switch, approved URLs (root 0644; the browser reads them) | `/var/lib/ra-homeline/` (root volume: a rebuilt host starts with the home line off) | `/homeline on\|off`, Approve taps (`ra-homeline --approval`) |
| Browser home line: budget, outbox | `/var/lib/ra-mcp/browser/` (the browser unit's state dir) | the browser MCP server |
| Browser home line: Tailscale node state | `/var/lib/tailscale/` (root volume) | `tailscale up` in `ra-homeline --install` |
| Home proxy on the Mac: config + token, code copy, log | `~/Library/Application Support/remote-agent-home-proxy/`, `~/Library/Logs/remote-agent-home-proxy.log`, `~/Library/LaunchAgents/com.remote-agent.home-proxy.plist` | `make home-line-setup`, `make home-proxy-install` (on the Mac) |
| MCP server registry (which servers, pins, tool allow/deny) | `host/mcp/` in the repo → `/opt/remote-agent/mcp` | you ([MCP.md](../MCP.md)) |
| MCP server builds (Node, bridge, packages) | `/opt/ra-mcp/` (root-owned; root volume, rebuilt by `agentctl install` if lost) | `agentctl install` (`lib/mcp_host/mcp_runtime.py`) |
| MCP server secrets (only servers that list `secrets`) | `/srv/agent/secrets/mcp/<name>.env` (root 600) | you (`make shell`) |
| Hosted MCP OAuth logins (e.g. seats.aero Pro) | each CLI account: `~/.claude{,-NAME}/.credentials.json`, `$CODEX_HOME` (`~/.codex{,-NAME}`) | you, once per account ([MCP.md](../MCP.md#log-in-to-seatsaero-pro-once-per-account)) |
| Agent skills | `host/skills/` in the repo → `~/.claude/skills/<name>`, `~/.codex/skills/<name>` (backups of replaced copies: `~/.claude/skills-backup/`, `~/.codex/skills-backup/`) | `agentctl install` (`lib/skills.py`) |
| MCP registration state (which entries the host added) | `~/.local/state/remote-agent/mcp-sync.json` | `lib/mcp_host/mcp_sync.py` |
| Third-party repos (clones, metadata + review, scratch HOME/caches, net log) | `~/sandbox/OWNER__REPO`, `~/sandbox/.meta/`, `~/sandbox/.scratch/` on the EBS volume | `ra-sandbox fetch/review/run` |
| Dev jobs (state, logs, worktrees) | `~/.local/state/remote-agent/{jobs,worktrees}` on the EBS volume | `agent-dev`, the jobs worker |
| Activity log, host half (root-written, agent read-only), 400 days | `/srv/agent/activity/YYYY-MM-DD.jsonl` (dir root:agent 0750) on the EBS volume | ra-email/ra-drive/ra-app/ra-calendar/ra-repo/ra-mail/ra-homeline/ra-sleep, `agentctl update`; dir by `agentctl install` |
| Activity log, Lambda half (Lambda + deployer write, host read-only), 400 days | S3 `remote-agent-wake-activity-<account>`, `events/YYYY/MM/DD/` | `terraform/modules/wake-bot/activity.tf`; events by the Lambda and the deploy build |
| Trace events (turns, tools: agent-writable; actions: root-written, agent read-only), 90 days | `/srv/agent/traces/{turns,actions,tools}/YYYY-MM-DD.jsonl` on the EBS volume | the bridge, task runner and dev jobs (turns), ra-email/ra-mail/ra-drive/ra-calendar/ra-repo/ra-app (actions), tg-send, Claude's tool hook and Codex's stream tracer (tools); dirs and pruning by `agentctl` |
| Trace warehouse (DuckDB file) and the duckdb venv | `/srv/agent/traces/warehouse/`, `~/.local/share/remote-agent/analytics/venv` on the EBS volume; SQL models and checks `host/analytics/` → `/opt/remote-agent/analytics` | `agentctl install` (venv, dir), `agentctl traces build\|report` (warehouse) |
