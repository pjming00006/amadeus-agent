Part of the setup and usage guides. Index: [README](../../README.md).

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
  with a lower limit (`.venv/bin/aws --region us-west-2 lambda get-account-settings`), set `wake_bot_reserved_concurrency = null`.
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
