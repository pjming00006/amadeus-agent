# Architecture

Reference for how remote-agent fits together: the AWS host, the agents on it, how Telegram messages are
routed, how scheduled tasks work, how changes ship, and what it all costs. Usage steps are in the
[README](../README.md). The [glossary](GLOSSARY.md) explains shared context and [where to look](GLOSSARY.md#where-to-look).

This page is the index: section 1 is here, every other section has its own file in
[docs/architecture/](architecture/). A new subsystem gets its own file there and one line below, so
unrelated changes don't edit the same file.

- [1. System overview](#1-system-overview)
- [2. The host and its agents](architecture/host.md#2-the-host-and-its-agents)
  - [Shared memory and instructions](architecture/memory.md#shared-memory-and-instructions)
  - [Shared MCP servers (extra tools for every agent)](architecture/mcp.md#shared-mcp-servers-extra-tools-for-every-agent)
  - [Browser home line (optional)](architecture/mcp.md#browser-home-line-optional)
  - [Skills](architecture/skills.md#skills)
  - [Login accounts](architecture/accounts.md#login-accounts)
  - [Background dev jobs](architecture/dev-jobs.md#background-dev-jobs)
    - [Read-only turns](architecture/dev-jobs.md#read-only-turns)
    - [Subscription and PR Subscription Feed](architecture/pr-subscriptions.md)
  - [Email (Gmail, send-only)](architecture/email.md#email-gmail-send-only)
  - [Reading forwarded email (ra-mail)](architecture/mail.md#reading-forwarded-email-ra-mail)
    - [Archive and owner's notes (`ra-mail archive`)](architecture/mail.md#archive-and-owners-notes-ra-mail-archive)
  - [Email to anyone else (Telegram approval)](architecture/email-approval.md#email-to-anyone-else-telegram-approval)
  - [Google Drive (ra-drive)](architecture/drive.md#google-drive-ra-drive)
  - [Google Calendar (ra-calendar)](architecture/calendar.md#google-calendar-ra-calendar)
  - [New GitHub repos (ra-repo)](architecture/ra-repo.md#new-github-repos-ra-repo)
  - [Apps with secrets (ra-app)](architecture/ra-app.md#apps-with-secrets-ra-app)
  - [GitHub PR status (ra-github)](architecture/ra-github.md#github-pr-status-ra-github)
  - [Root tools' shared code (ra_common)](architecture/root-tools.md#root-tools-shared-code-ra_common)
  - [Activity log](architecture/activity-log.md#activity-log)
  - [Repo trust tiers](architecture/trust-tiers.md#repo-trust-tiers)
  - [Third-party repos (ra-sandbox)](architecture/trust-tiers.md#third-party-repos-ra-sandbox)
  - [Tracing](architecture/tracing.md#tracing)
    - [Analytics (DuckDB)](architecture/tracing.md#analytics-duckdb)
  - [GPU model box (on-demand, off by default)](architecture/gpu-model.md#gpu-model-box-on-demand-off-by-default)
    - [GPU model server (on-demand, self-hosted LLM)](architecture/gpu-model-server.md#gpu-model-server-on-demand-self-hosted-llm)
  - [Model gateway (LiteLLM on the host)](architecture/model-gateway.md#model-gateway-litellm-on-the-host)
  - [Local model provider (`local`: Codex on the model gateway)](architecture/local-provider.md#local-model-provider-local-codex-on-the-model-gateway)
  - [DeepSeek provider (`deepseek`: Codex on the model gateway, DeepSeek's API)](architecture/deepseek-provider.md#deepseek-provider-deepseek-codex-on-the-model-gateway-deepseeks-api)
  - [Model capabilities and settings](architecture/model-capabilities.md#model-capabilities-and-settings)
  - [Context budget](architecture/context-budget.md#context-budget)
  - [Chat compaction](architecture/chat-compaction.md#chat-compaction)
  - [Host instructions (core + on-demand tool files)](architecture/host-instructions.md#host-instructions-core--on-demand-tool-files)
  - [User settings](architecture/user-settings.md)
  - [Open loops](architecture/open-loops.md)
  - [Job routing](architecture/routing.md#job-routing)
- [3. Telegram message routing](architecture/telegram.md#3-telegram-message-routing)
  - [Files (photos and documents)](architecture/telegram.md#files-photos-and-documents)
  - [Replies and quotes](architecture/telegram.md#replies-and-quotes)
  - [Emoji reactions](architecture/telegram.md#emoji-reactions)
  - [Owner decisions reach the agent](architecture/telegram.md#owner-decisions-reach-the-agent)
  - [Feed](architecture/telegram.md#feed)
  - [Conversations (reply-to-switch)](architecture/telegram.md#conversations-reply-to-switch)
  - [Idle-conversation notice](architecture/telegram.md#idle-conversation-notice)
  - [How agent replies look (Markdown → Telegram HTML)](architecture/telegram.md#how-agent-replies-look-markdown--telegram-html)
  - [How system messages look](architecture/telegram.md#how-system-messages-look)
  - [Usage-limit fallback](architecture/telegram.md#usage-limit-fallback)
  - [Chat channels design](architecture/chat-channels.md)
- [4. Scheduled tasks](architecture/scheduled-tasks.md#4-scheduled-tasks)
  - [Creating a task in plain words (agent + Confirm button)](architecture/scheduled-tasks.md#creating-a-task-in-plain-words-agent--confirm-button)
  - [Follow-ups (agent-set check-backs, no Confirm)](architecture/scheduled-tasks.md#follow-ups-agent-set-check-backs-no-confirm)
  - [Strict commands (no agent, works while the host is broken)](architecture/scheduled-tasks.md#strict-commands-no-agent-works-while-the-host-is-broken)
  - [When a task fires](architecture/scheduled-tasks.md#when-a-task-fires)
  - [Shorter idle stop after a task](architecture/scheduled-tasks.md#shorter-idle-stop-after-a-task)
  - [When the task's chat is gone](architecture/scheduled-tasks.md#when-the-tasks-chat-is-gone)
  - [Topic groups: which chat a turn is in, moving a task](architecture/scheduled-tasks.md#topic-groups-which-chat-a-turn-is-in-moving-a-task)
  - [Failure emails and the weekly report](architecture/scheduled-tasks.md#failure-emails-and-the-weekly-report)
- [5. Power: idle stop and wake](architecture/power.md#5-power-idle-stop-and-wake)
  - [Keep-awake holds and idle settings](architecture/power.md#keep-awake-holds-and-idle-settings)
- [6. Shipping changes](architecture/shipping.md#6-shipping-changes)
- [7. Security boundaries](architecture/security.md#7-security-boundaries)
- [8. Cost](architecture/cost.md#8-cost)
- [9. Where things live](architecture/where-things-live.md#9-where-things-live)
- [Code map](architecture/code-map.md)

## 1. System overview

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

Three ways in, all without inbound ports on the host:

| Entry | Path | Needs the host awake? |
|---|---|---|
| Claude app (Remote Control) | App ↔ Anthropic relay ↔ `claude remote-control` (the host dials out) | Yes. Wake it first from Telegram or Siri |
| Telegram chat | Telegram → Lambda → SQS → bridge on the host → Telegram | No. A message wakes it and waits in the queue |
| Wake / status / sleep | Telegram or Shortcut → Lambda → EC2 API | No |
| `/host` (RAM, disk, load, jobs) | Telegram → Lambda → SQS → bridge answers at once, even mid agent turn | Yes. Otherwise the Lambda says so |
| `/usage` (agents' usage limits) | Telegram → Lambda → SQS → bridge asks each provider's usage API, answers within ~10 s | Yes. Otherwise the Lambda says so |
| Scheduled tasks | Scheduler → Lambda → SQS → bridge | No. The Lambda wakes it |
