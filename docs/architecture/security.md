Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## 7. Security boundaries

| Who / what | Can | Can't |
|---|---|---|
| Anyone on the internet | reach the Function URL (gets 401/404) and message the bot (gets "not authorized") | reach the host (no inbound ports, no sshd: `agentctl install` masks `ssh.socket`/`ssh.service`), run more than `wake_bot_reserved_concurrency` (default 10) copies of the Lambda at once (the rest get 429), make a warm Lambda read its secrets from SSM more than once per 30 s per secret with wrong ones |
| GitHub (an allowlisted repo's webhook, signed with the Lambda-only webhook secret) | queue a PR conflict rescan of that repo (coalesced, delayed, never wakes the host) | wake the host, run anything, rescan a repo the host has no clone of |
| Telegram | call `/telegram` with the webhook secret | call `/shortcut` |
| Registered mail correspondent | provide untrusted email data after Google verifies DKIM for the configured address and signing domain | start a turn, give the agent instructions, approve an outbound email or change a rule |
| Your Telegram account (allowlisted) | wake/sleep, chat, create/confirm/cancel tasks, deploy (typed SHA or 🚀 button) | — |
| Lambda role | start/stop/describe **this** instance (and the [GPU model box](gpu-model.md#who-can-start-it) when it exists), read `/remote-agent-wake/secrets/*`, manage schedules in its group, send to the queue, read the account's cost (`ce:GetCostAndUsage`, `ce:GetCostForecast`; no resource-level permissions, read-only), add events to the activity bucket (`s3:PutObject` on `events/*` only); with Telegram deploys on: start the deploy build, read `last-sha`, and read the host's GitHub PR token (`/remote-agent/secrets/github-pr-token`, only to look up `main` for the `/deploy` buttons) | touch other instances or other parameters (e.g. the GitHub App key) |
| Scheduler role | invoke the Lambda | anything else |
| Host role (and so the agent) | read and decrypt `/remote-agent/*` and the bot token (no other SSM parameter in the shared account), read the chat queue, ask the Lambda (create, followup and move only root-signed: `ra-turn sign task`) to create **disabled** tasks in a chat you're in, set bounded one-time **follow-ups** that are active at once (5 waiting, 10/day, 15 min to 7 days ahead, only in your private chat, each announced with an FYI + Cancel) or show you an email draft, report a task's chat as gone (Telegram's `getChat` decides; only a migrated group moves a task), read `/deploy` build logs, list and read the activity bucket | read any other SSM parameter, e.g. the webhook or Shortcut secrets, the email approval key or other teams' (explicit Deny), write, change or delete activity events (explicit Deny + boundary), enable a task (other than such a follow-up), create, change or delete a schedule (explicit Deny), run a task by invoking the Lambda with a made-up `scheduled_task` (only the id counts: the Lambda runs the stored, active, due schedule), approve an email, start/stop instances, start or change deploys |
| Agent on the host | read the activity log with `activity` (both halves, no sudo), read the files you send (`~/files`), send files to your chat with `tg-send` (not scripts or obvious secrets, max 50 MB); power off its own host with `sudo ra-sleep` (the OS stops the instance, no AWS call); email allowlisted addresses with `sudo ra-email` (20/day, send-only Gmail token) and read the owner's DKIM-verified forwards with `sudo ra-mail` (list, read, mark read), use the bot account's Google Drive with `sudo ra-drive` (list, download, upload, organise, trash), read your Google Calendar with `sudo ra-calendar`, ask for a new private GitHub repo with `sudo ra-repo` (created by the wake bot only after your Create tap), read PR status (state, conflicts, checks, reviews, comments) of the repos the owner gave it (`make repo-add`, ra-repo) with `sudo ra-github` (GET only, a fixed endpoint list), run your apps with secrets through `sudo ra-app` (only approved commits, only manifest verbs), see or switch off the browser's home line and the laptop browser with `sudo ra-homeline --status|--off|--laptop-status|--laptop-off` (only your `/homeline on` and `/laptop on` switch them on), have root sign its task requests and dev jobs with `sudo ra-turn` (refused in a failed job's investigation turn; only the chat bridge records turns) (these ten scripts are its only sudo rights) and propose emails to anyone else (sent only after your Telegram tap, 10/day), Drive shares (made only after your tap) and calendar changes (made only after your tap, never with guests); push to repos that have a deploy key; read the GitHub App private key and so act as `<app-slug>[bot]` (open, edit, close and comment on PRs, read code) in the repos the App is installed on; with the PAT fallback, do the same in your name in the repos the token covers | write the activity log (host files are root's, the bucket is Lambda-write-only), read the Gmail tokens or the approval key, read unverified mail or mail from senders outside the registry, send/trash/relabel mail through ra-mail's token, change the mail rules or email allowlist, email anyone else without your tap, read ra-drive's or ra-calendar's token, change your calendar without your tap, send, share or request anything through the ra-* tools, or create follow-ups, tasks or dev jobs (even straight through the Lambda or the job queue), during a failed job's investigation turn ([Read-only turns](dev-jobs.md#read-only-turns)), delete Drive files for good, edit Docs/Sheets or share anything without your tap; read the GitHub admin token, create a repo without your tap, or touch an existing repo through ra-repo; read an app's secrets or data, run an app commit you didn't approve or an apply step without your tap; reach your whole GitHub account, merge or push through the API (neither the App nor the token has Contents write), or deploy anything (it can `git push` to `main` with a write deploy key, but Telegram `/deploy` refuses commits GitHub didn't make) |
| App users (`ra-app-<app>`, your own approved code) | run the pinned commit with that app's secrets, write its run and data dirs, reach the internet | read `/srv/agent/home`, `/srv/agent/secrets`, other apps, the instance role (metadata endpoint blocked), gain privileges ([Apps with secrets](ra-app.md#apps-with-secrets-ra-app)) |
| Browser home line (`ra-mcp@browser` with the home line set up and on) | retry a page a site blocked once through the owner's Mac, within 2 per conversation and 5 per day, more only with the owner's Approve; every use in the activity log | switch itself on, raise its budget, approve its own requests, reach the Mac's LAN, the home's other devices or the tailnet (the Mac refuses non-public destinations, the home's public IPv4 and its IPv6 prefixes), use the Mac's proxy outside a 5-minute session window or beyond 300 connections/hour ([Browser home line](mcp.md#browser-home-line-optional)) |
| MCP servers (`ra-mcp-<name>`, one user per server, third-party code) | reach the internet, answer tool calls on 127.0.0.1, read their own pinned install and declared secrets, connect to other 127.0.0.1 ports (systemd can't filter by port) | read `/srv/agent` (home, logins, repos, secrets), `/etc/remote-agent`, another server's state or credentials (the home-line token), write to disk, gain privileges, listen beyond localhost, reach the tailnet (the browser alone may reach the Mac's proxy), use the browser's home-line relay without its per-load password ([MCP.md, Security model](../MCP.md#security-model)) |
| Third-party repo in `ra-sandbox run` | read/write its own clone and scratch HOME, read `/usr` and a few `/etc` files; with `--net on`, http(s) to public addresses on ports 80/443 through the proxy | read anything else on the host (logins, `~/.ssh`, `~/workspace`, `~/agent-memory`, `/srv/agent/secrets`, other sandboxed repos), reach 169.254.169.254, the VPC or the host's localhost, use sudo, outlive its `--time`, exceed `--mem` in total (per process only, without the agent's user manager) ([Third-party repos](trust-tiers.md#third-party-repos-ra-sandbox)) |
| Dev job reviewer | read the job's checkout, `git diff/log/show/status`, `make validate` | edit files, run other commands, commit, push (refused by its tool allowlist), use MCP tools (none loaded), run other agent CLIs |
| Dev job dev agent | edit and commit in the job's worktree, run tools, use its own subagents | push, merge, deploy (rules; the runner pushes), run other agent CLIs (`codex`, `claude`, `agent-dev`, `agentctl` by name: PATH stubs + Claude deny rules; see [Background dev jobs](dev-jobs.md#background-dev-jobs) for the gaps) |
| Deployer (CodeBuild) | apply the prod stack for a commit you picked that was merged on GitHub (or you allowed from the laptop), update the host, read the DLM snapshot policy, record each deploy result in the activity bucket | deploy a commit pushed straight to `main` (web-flow signature check), create IAM roles, change trust policies or the boundary, change itself, run/terminate instances, delete volumes, open inbound ports, destroy anything, create or change the snapshot policy |
| DLM role (`remote-agent-dlm`, AWS managed `AWSDataLifecycleManagerServiceRole`, assumed only by `dlm.amazonaws.com`) | create, tag and delete EBS snapshots for the daily policy on the `Backup`-tagged data volume | be assumed by the host or anyone else; it has no permissions boundary, so a Telegram deploy can't edit it |

**Host role: SSM parameters.** The AWS account is shared with other teams. `AmazonSSMManagedInstanceCore`
stays on the host role (Session Manager for `make shell`/`attach`, Run Command for `make deploy`), but it
allows `ssm:GetParameter*` on every parameter in the account. Instead of a hand-written copy of that managed
policy, the role's inline policy (`terraform/modules/agent-host/iam.tf`) adds:

- `DenyOtherParameters`: an explicit Deny of `ssm:GetParameter`, `GetParameters`, `GetParametersByPath` and
  `GetParameterHistory` on everything except `/remote-agent/*` and `extra_readable_parameters` (prod: only
  the bot token, `/remote-agent-wake/secrets/telegram-bot-token`, from the wake-bot module's output). A Deny
  wins over any Allow, so a new parameter elsewhere, another team's or a new Lambda-only secret, is
  unreadable without anyone having to list it.
- `DecryptOwnSecureStrings`: `kms:Decrypt` only via SSM and only when `kms:EncryptionContext:PARAMETER_ARN`
  is one of those same parameters, so the role can't decrypt other SecureStrings on the shared `aws/ssm` key.
- The wake bot's named Deny (`DenyLambdaOnlySecrets`) stays as a second layer.

Every SSM read on the host is `/<name>/config`, `/<name>/chat`, `/<name>/host/artifact`,
`/<name>/secrets/github-*` or the bot token named in the chat config; `tests/test_host_iam.py` keeps the
host code and the policy in step. The AMI lookup (`/aws/service/canonical/...`) runs in Terraform on the
laptop or CodeBuild, not on the host.

**Wake bot secrets in a warm Lambda.** `handler.secret()` caches each SSM secret for 5 minutes
(`SECRET_TTL`), so a rotated-out webhook secret or Shortcut token stops working within 5 minutes of the
rotation. On a mismatch (`matches_secret`, and the GitHub webhook's signature check) it reads the secret once
more, so a fresh rotation works at once, but at most once per 30 s per secret (`recheck_secret`): a flood of
bad requests costs at most one SSM call per window. With the reserved concurrency (`reserved_concurrent_executions`
in `terraform/modules/wake-bot/main.tf`) that bounds what an anonymous flood on the public URL can cost.
Long async runs (a `/wake` follow-up, a scheduled task waiting out a shutdown) hold a slot for minutes; over the
cap Telegram and GitHub retry their webhooks (429) and async invokes wait in Lambda's queue, so 10 leaves room.

**Agent CLIs are pinned.** `provider_install` downloads Claude Code and Codex only at the version in
`host/providers/<name>/cli-pin.json` and only when the sha256 matches (`pinned_download`, `lib/common.sh`).
Claude Code keeps its own auto-updater after the first install; Codex is reinstalled at the pin on every
deploy where it differs. README "Agent CLI versions".

Prompt injection is the main risk, since the agent reads untrusted content. That's why tasks it creates
need your Confirm tap (the one exception, follow-ups, is bounded and announced instead: a prompt-injected
agent can still schedule a later unattended run within those limits, and the follow-up's read-only rule
is only a prompt policy; risky external actions still need your tap through ra-email/ra-drive), and why email goes only to an allowlist it can't change ([Email](email.md#email-gmail-send-only)). The worst it can do with the bot token is send you messages or break the webhook (buttons it makes, relabels
or moves approve nothing: every approval, deploy and Confirm tap is checked against the label and message the
Lambda made);
recover with BotFather `/revoke` and `make telegram-setup FLAGS=--new-token`.
The GitHub App private key is readable the same way, so the App gets only Pull requests write and
Contents/Metadata read, and is installed only on the agent's repos. If it leaks, generate a new key on
the App's page, delete the old one, and re-run `make github-app`.
