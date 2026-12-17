Part of the setup and usage guides. Index: [README](../../README.md).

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
Which actions count as yours: [owner activity](../architecture/scheduled-tasks.md#shorter-idle-stop-after-a-task).
With `idle_stop_minutes = 0` (always on) neither clock stops the host.

You can also ask the agent in chat to shut the server down. It runs `sudo ra-sleep`, which powers off one
minute later (so its reply still reaches you), the same stop as `/sleep`. The agent user's only sudo rights are
that root-owned script (`/usr/local/bin/ra-sleep`, installed by `agentctl install` with a rule in
`/etc/sudoers.d/remote-agent`) and [`ra-email`](email.md#email-gmail); the host's IAM role still can't stop instances. It refuses while a dev job runs
or another chat's reply is still running, unless you confirm (`--force`), and `sudo ra-sleep --cancel` undoes it within the minute. The agent is told
to use it only when you ask. Codex works too: its sandbox blocks sudo, so the Codex provider writes an
exec-policy rule (`~/.codex/rules/remote-agent.rules`; every other account has its own in `~/.codex-NAME`) that runs a plain `sudo ra-sleep|ra-email|ra-mail|ra-drive|ra-calendar|ra-repo|ra-app|ra-github ...`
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
