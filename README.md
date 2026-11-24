# remote-agent

An always-on, low-cost AWS host that runs a coding agent (Claude Code by default) on your
**subscription**, reachable from the **Claude mobile app** via Remote Control.
No inbound ports, no SSH keys: admin access is through AWS SSM Session Manager.

```
 Phone (Claude app) ──HTTPS──▶ Anthropic ◀──outbound HTTPS── EC2 t4g.small
 Laptop (make ...)  ──AWS SSM──────────────────────────────▶   └─ tmux ─ agentctl serve ─ claude remote-control
                                                               /srv/agent (persistent EBS: logins, workspaces)
```

## Layout

```
terraform/
  bootstrap/            one-time S3 state bucket (local state)
  modules/agent-host/   VPC, SG (no ingress), IAM, EC2, persistent EBS, S3 artifacts, SSM config
  envs/prod/            root module: backend + module call + tfvars
  envs/account/         account-wide guardrails: monthly budget emails at $25 / $50 (all spend)
host/                   everything that runs on the box (zipped to S3 by Terraform)
  bin/agentctl          provider-agnostic control script
  lib/common.sh         helpers for providers
  providers/<name>/     one provider.sh per agent (claude, codex)
  systemd/              remote-agent.service (runs agentctl serve inside tmux)
```

## Cost (us-west-2, on-demand)

| State   | What bills                                   | ≈ / month |
|---------|----------------------------------------------|-----------|
| Running | t4g.small $12.3 + public IPv4 $3.7 + 36 GB gp3 $2.9 | **~$19** |
| Stopped | 36 GB gp3 only                               | **~$3**   |

Use `t4g.micro` (1 GiB) to save ~$6/mo if you only run one session at a time.

## Prerequisites (laptop)

Only `python3` and `curl`. Every other tool is pinned and installed into `.venv/`:

```bash
make dev    # Python deps from requirements-dev.txt + Terraform (.terraform-version) + SSM plugin
```

Change Python deps in `requirements-dev.in`, then run `make dev-lock` and `make dev`.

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

## Day to day

| Command        | Does                                                    |
|----------------|---------------------------------------------------------|
| `make stop`    | Stop the instance (keeps disk + login)                  |
| `make start`   | Start it; the agent service comes back on its own       |
| `make state`   | running / stopped                                       |
| `make status`  | Service + auth status                                   |
| `make attach`  | Watch the agent's tmux console (detach: `Ctrl-b d`)     |
| `make deploy`  | Ship changes to `host/` or `agent_settings`/provider    |
| `make repo-add REPO=o/r` | Give the agent write access to one repo + clone it |
| `make shell`   | Root-capable shell (then `sudo -iu agent`)              |

From your phone you can also start/stop the instance in the AWS Console app.

## Switching agent provider

1. Add `host/providers/<name>/provider.sh` with `provider_install`, `provider_login`,
   `provider_status` and `provider_serve` (see `claude/` and `codex/`).
2. Set `agent_provider = "<name>"` in `terraform.tfvars`.
3. `make deploy && make login`.

Nothing else changes: the infra, power controls, persistent volume and `make` targets are
provider-agnostic. Both providers' logins can coexist on the volume, so switching back is
just steps 2–3 without the login.

Caveat: phone access through the Claude app is a Claude Code feature. Other providers run in
the same tmux service, and you reach them with `make attach` (or their own remote feature, if
they have one).

## Giving the agent repos

```bash
make repo-add REPO=pjming00006/my-vault
```

This does three things:
1. The host creates a per-repo SSH key at `~/.ssh/deploy_<owner>__<repo>`.
2. Your local `gh` (which needs admin on the repo) registers the key as a **write deploy key** titled "remote-agent (aws)".
3. The host clones the repo to `~/workspace/<repo>`, with `core.sshCommand` pinned to that key.

The command is idempotent: re-running it just fast-forwards the clone. Each key reaches only its own repo, never
your whole GitHub account. To revoke access, delete the key under the repo's Settings → Deploy keys. Commits made
on the host are authored as `remote-agent`.

## Security notes

- The security group has no ingress rules, IMDSv2 is required, and every volume is encrypted.
- The instance role can only read its own S3 bundle and its own `/remote-agent/*` SSM parameters.
- Your Claude login sits in `/srv/agent/home/.claude/.credentials.json` (mode 600) on the
  encrypted volume. Anyone with SSM access to the account can reach it, so protect your AWS
  account with MFA.
- The agent reads untrusted web content. Give it only the repo keys it needs.
