Part of the setup and usage guides. Index: [README](../../README.md).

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
  lib/accounts.py       login accounts (agent_settings.accounts): (provider, account) → env (CLAUDE_CONFIG_DIR / CODEX_HOME)
  lib/host_config.py    shared Python helpers (config.json, chat_fallback, /etc/remote-agent/env, boto3 clients,
                        the /<name>/chat config, time zone, atomic JSON writes, log)
  lib/chat/telegram_bridge.py  Telegram chat bridge startup (SQS → agent → Bot API)
  lib/chat/chat_bridge.py    the bridge's platform-neutral queue loop
  lib/chat/turn_core.py      the bridge's platform-neutral turn core (state, run_agent, handle)
  lib/chat/chat_turn.py      the bridge's running agent turn (so /new can stop it)
  lib/chat/chat_selection.py  each chat's profile selection and readiness
  lib/chat/telegram_api.py   the one Telegram Bot API client on the host (bridge, dev jobs, tg-send)
  lib/chat/notice_format.py  the system's own messages: notice(), button names, md_escape() (any chat platform)
  lib/chat/telegram_format.py agent replies' Markdown → Telegram HTML (aligned tables, bold, code, links)
  lib/chat/chat_files.py     photos/documents from the chat platform (Telegram for now) → ~/files/YYYY-MM-DD/; provider features for /agent
  lib/chat/chat_quotes.py    the message you replied to / quoted, as a prefix on the agent's prompt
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
  lib/raw_log_retention.py  nightly prune of raw CLI session logs (systemd timer, no LLM)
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
  apps/<app>.json       ra-app manifests
  bin/ra-repo           lets the agent ask for a NEW private GitHub repo; the wake bot creates it after your tap (sudo rule)
  bin/ra-github         lets the agent read PR status (state, conflicts, checks, what failed, CI logs, reviews) and issues of the repos you gave it; read-only,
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
  lib/tracing/trace_analytics.py  `agentctl traces build|report|sql`: DuckDB SQL over the trace files
  analytics/            SQL models (stg_* → fct_traces → mart_daily_agent_metrics) and checks (pinned requirements.txt)
  mcp/                  MCP registry: servers/<name>/ (server.json + lock), runtimes.json (Node, bridge pins)
  skills/<name>/        agent skills (SKILL.md + scripts/), copied into every agent's skills dir (lib/skills.py)
  providers/<name>/     one provider.sh per agent (claude, codex), optional usage.py for /usage, mcp.py for MCP
  systemd/              remote-agent.service (agentctl serve in tmux), -chat.service, -jobs.service, -idle.timer,
                        -memory-backup.timer (nightly memory backup), -mail-archive.timer (forwarded-email
                        archive), -raw-log-retention.timer (nightly raw CLI log prune), ra-mcp@.service (one shared MCP server)
scripts/                laptop-side helpers (dev-setup, wake-setup, deploy-setup, repo-add, email-approval-key, ssm-exec,
                        mcp-lock, app-add, app-secret, home-line-setup)
laptop/home-proxy/      the Mac end of the browser's home line (stdlib proxy + launchd agent; make home-proxy-*)
tests/                  offline Python tests (`make test`, also run by `make validate`)
```
