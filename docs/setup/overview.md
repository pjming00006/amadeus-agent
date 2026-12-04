Part of the setup and usage guides. Index: [README](../../README.md).

## Architecture

Full reference with routing, scheduling, power and deploy diagrams, security boundaries and costs:
**[docs/ARCHITECTURE.md](../ARCHITECTURE.md)**.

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
| **Ask the agent** | "Shut the server down" in chat: the agent runs `sudo ra-sleep`, which powers off a minute later. "Email me the result": `sudo ra-email` (allowlisted recipients; anyone else after you tap Send in Telegram, see [Email](email.md#email-gmail)). "Read the email I just forwarded": `sudo ra-mail` (only your own verified forwards, see [Reading forwarded email](mail.md#reading-forwarded-email-ra-mail)). "Put the report in Drive": `sudo ra-drive` (the bot account's Drive; shares only after you tap Share, see [Google Drive](drive.md#google-drive-ra-drive)). "What's on my calendar Friday?" / "Put the dentist on Tuesday at 9": `sudo ra-calendar` (your own calendar; new, moved or deleted events only after you tap Approve, see [Google Calendar](calendar.md#google-calendar-ra-calendar)). "Make a new repo for this": `sudo ra-repo request NAME` (private, created by the wake bot only after you tap Create, see [New GitHub repos](repos.md#new-github-repos-ra-repo)). "Run my accounting sync": `sudo ra-app` (your apps with secrets, only commits you approved, see [Apps with secrets](ra-app.md#apps-with-secrets-ra-app)). "Is PR 12 merged? Any conflicts?": `sudo ra-github` (read-only PR status of the repos you gave it, see [GitHub PR status](repos.md#github-pr-status-ra-github)). These scripts (plus `ra-homeline` and `ra-turn`) are all it may run as root. |
| **Change the host** | `make deploy` → Terraform uploads `host/` to S3 + config to SSM → SSM Run Command runs `agentctl update`. |
| **State that survives stop/rebuild** | The `/srv/agent` EBS volume: Claude login, SSH deploy keys, `~/workspace` repos, Telegram chat state. |
