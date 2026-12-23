# remote-agent: agent guide

Terraform + host scripts for an always-on agent server on AWS. Read README.md for usage.

## Requirements (owner's, don't regress)
1. **Always on, cheap, can be switched off.** Smallest workable instance: t4g.medium (4 GB), for room for 2 concurrent chat sessions + a dev job + Chromium. `make stop` and `make start` must
   keep the login and workspaces (persistent data volume). No NAT gateways, load balancers or other always-billing extras.
2. **All AWS infra goes through Terraform** in the layout below. No console-created resources.
3. **Agent provider is swappable.** Changing `agent_provider` + `make deploy` + `make login` is the whole switch.
   Auth uses the owner's **subscription** (interactive login), never API keys.
4. **Reachable from the Claude phone app** (Claude Code Remote Control). No inbound ports. Admin access through SSM only.
5. **Shared AWS account.** Every resource is tagged so it's identifiable as this project's.
6. **Generic, not built for one platform or one owner.** The goal is that the host can later be deployed for other
   people (one box per person). So it stays:
   - **agent-agnostic**: see 3; no feature may only work with one provider unless it's marked as provider-specific.
   - **chat-platform-agnostic**: Telegram is one chat channel, not the system; Slack, Discord and others should be
     able to plug in later. Keep Telegram API calls in the chat adapter and the wake bot.
     Describe approvals, cards, buttons and commands in platform-neutral terms in new code and
     prompts. A change that deepens Telegram coupling must say so in its PR.
   - **owner-agnostic**: no owner-specific values in code or prompts (names, emails, repos, chat IDs, time zone,
     personal apps); read them from per-install config. Existing hardcoded ones are known debt, not a pattern.
     Code, docs, tests, fixtures and commit messages never describe the owner's real setup (account names
     or kinds, employer, profile short names, which services or plans they use): use neutral examples
     (`main`, `alt`); reviewers grade a violation as blocking (docs/REVIEW-POLICY.md `R-PRIV-1`).
     Owner-agnostic means one owner per install, not many users per install: assume the only people in any chat
     are the owner and the bot, and don't design for guests or other users unless the brief asks (see
     docs/REVIEW-POLICY.md "Operating assumptions"; owner decision 2026-12-12).
   - **cloud-service-agnostic logic**: new business logic calls cloud services through an adapter module (example:
     the wake bot's `schedule_store.py`), not directly. Existing direct calls are known debt. The AWS deployment
     itself (Terraform, IAM) is not abstracted.

## Layout

- `terraform/bootstrap/` creates the state bucket once with local state.
- `terraform/modules/` holds reusable modules with `versions.tf`, `variables.tf`, `outputs.tf` and files split by concern.
- `terraform/envs/` holds root modules with `backend.tf`, `providers.tf` (`local.tags`), `main.tf`, `variables.tf` and `outputs.tf`.
- `terraform/modules/wake-bot/src/` holds the Telegram and scheduling Lambda.
- `host/bin/` holds host control scripts and CLIs.
- `host/providers/` holds agent provider adapters.
- `host/lib/` holds generic host helpers and packages.
- `host/lib/chat/` handles the Telegram bridge.
- `host/lib/devjobs/` handles dev jobs, reviews and GitHub PRs.
- `host/lib/mcp_host/` manages shared MCP servers.
- `host/lib/tracing/` handles trace events, analytics and turn records.
- `host/lib/prompts/` holds prompts and agent rules.
- `host/lib/gateway/` manages the model gateway.
- `host/rootlib/ra_common/` holds shared code for root tools.
- `host/systemd/` holds service and timer units.
- `host/mcp/` holds MCP server definitions, code and runtime pins.
- `host/gateway/` holds the model gateway's registry and dependency pins.
- `host/skills/` holds reusable agent skills.
- `host/analytics/` holds the trace analytics SQL (models and checks, run by `host/lib/tracing/trace_analytics.py`).
- `host/apps/` holds app manifests.
- `laptop/` holds laptop-side services.
- `scripts/` holds setup and maintenance helpers.
- `tests/` holds offline tests and shared fakes.
- `docs/` holds architecture, setup and style guides.
- `.github/` holds CI, dependency updates and PR templates.

Open the [code map](docs/architecture/code-map.md) to locate a specific file or module, and add a line there for each new tool or module.

## Conventions
- **Tooling:** everything comes from `.venv/` (`make dev`; `make dev-code` installs only the Python packages).
  Python deps go in `requirements-dev.in`, then `make dev-lock` to pin them. The Terraform version is in `.terraform-version`. Don't use system or Homebrew tools.
- **Credentials:** AWS keys live in `~/.aws/`. `.env` (gitignored) holds only `AWS_PROFILE`. Never write or print secrets.
  No secrets in Terraform either, since they would end up in state. Use SSM SecureString under `/<name>/secrets/` or `make login`.
- **Tags:** `Project`, `Environment`, `ManagedBy`, `Repository`, `Stack`, set in provider `default_tags`. Where those
  don't reach (inline volumes, launch templates), merge `var.tags`.
- **Provider isolation:** provider-specific code goes only in `host/providers/<name>/` (`provider.sh`, plus the optional
  `usage.py` for `/usage` and `mcp.py` for MCP registration). agentctl, systemd,
  the bridge and Terraform stay provider-neutral. Extra chat-only providers come from `agent_settings.chat_fallback`
  (installed by `agentctl install`, used for the Telegram usage-limit fallback).
- **Host changes** ship through `make deploy` (S3 bundle + SSM). cloud-init is first-boot only and kept minimal.
- **Terraform style:** typed variables with descriptions, `prevent_destroy` on stateful resources,
  `ignore_changes` on AMI and user_data so the instance isn't rebuilt by accident.
- **Before committing:** `make validate` must pass. It runs `make validate-terraform` (fmt, root modules,
  plan tests), then `make validate-code` (unlinted files, ShellCheck, Python syntax, Ruff, tests). On the
  agent host, run `make dev` once in your clone first. Our own dev jobs and pre-merge checks run the full
  `make validate`.
- **Without Terraform:** an outside environment that can't download Terraform or its providers may run
  `make dev-code` and `make validate-code` instead, and must say in the PR that the Terraform checks were not run.
- **CI:** GitHub Actions checks `main` nightly against each workflow's last successful nightly or manual run.
  `validate.yml` runs `make validate-code` for changes outside the documentation filters. `terraform.yml` runs
  `make validate-terraform` for changes to `terraform/**`, `.terraform-version`, `Makefile`, `scripts/dev-setup.sh`,
  `scripts/validate-step.sh` or that workflow. Manual runs always check the selected branch. Use
  `gh workflow run validate.yml` or `gh workflow run terraform.yml`. See [CI results](docs/setup/ci-results.md).
- **Dependency updates:** Dependabot PRs (`.github/dependabot.yml`) are merged by the owner on GitHub like any other
  PR; Telegram `/deploy` only deploys GitHub-merged commits. A new lock file (pip-compile pair, `requirements*.txt`,
  `.terraform.lock.hcl`) gets a line there (tests/test_dependabot.py checks). Actions stay pinned by commit SHA.
- **Design principles:** read [docs/PRINCIPLES.md](docs/PRINCIPLES.md) before designing a change. It guides
  design only; reviewers grade findings by the review policy, not by the principles.
- **User-visible text:** read `docs/STYLE.md` before writing or changing anything the owner sees (Telegram
  messages and buttons, agent instructions about replies, email, CLI output, commit messages, PR bodies, docs).
  It is the one source for those rules; a style change edits only that file.
- **PR descriptions:** four sections, Why / What / Validation / Deployment, as in
  `.github/pull_request_template.md`. Deployment says `/deploy <sha>` vs `/deploy <sha> now`, what restarts
  ("What restarts after a host deploy" in docs/ARCHITECTURE.md §6), and any laptop-only steps (or "no deploy needed").
  Dev jobs write the same format (`host/lib/prompts/dev-job-rules.md`; this repo's details in "Dev jobs on this repo").
- **Owner overrides (outside authors):** a PR comment whose first line is `[owner-override]` (GitHub lists it with
  the PR's reviews), from the owner's account or the one that opens this repo's dev job PRs, holds what the owner
  decided about the review findings. The latest one is the whole current list. It wins over review grades and holds
  for later commits. Read it again before each push. When the change follows it, put its "Owner overrides
  seen/applied" line in the PR body before you push: the host logs it. Dev jobs and reviews on the host get the same
  text in their prompt ([Owner overrides](docs/architecture/dev-jobs.md#owner-overrides)).
- **Outside reviews (reviewers that aren't a dev job here):** review an `agent/*` PR with one GitHub PR review: event
  `COMMENT`, `commit_id` the PR's current head, and `[outside-review]` as the body's first line. Read the diff and grade
  by the [review policy](docs/REVIEW-POLICY.md) and the newest `[owner-override]` comment. Below the marker, write what
  you like and end with one block in the format our review jobs use:

  ```json
  {"verdict": "approve" | "changes", "summary": "one paragraph",
    "findings": [{"file": "path", "line": 0, "issue": "...", "fix": "...",
      "effect": "...", "trigger": "...", "trigger_reason": "...", "rule": "...", "policy_case": "...",
      "owner_override": "..."}]}
  ```

  `host/lib/prompts/review-rules.md` explains each field (skip its `receipts` and `accepted_by_brief`). The host
  computes the severity and the verdict from `effect`, `trigger` and `policy_case`; a finding without `effect`,
  `trigger` or `rule` counts as at least major, and only an owner override lowers a grade. A review without the marker,
  without a readable block, on an older commit or on a PR that doesn't target the default branch is ignored, so review
  again after a push. The latest one counts, and the next dev job continuing the PR fixes its blockers and majors first
  ([Outside reviews](docs/architecture/dev-jobs.md#outside-reviews)).
- **CI never gets AWS access:** no secrets, OIDC roles or deploy steps in `.github/workflows/`. Deploys start
  outside GitHub (laptop or Telegram `/deploy`).
- **New AWS permissions** for prod roles must also be allowed by `modules/deployer/boundary.tf`, or they're silently
  capped once Telegram deploys are on. Telegram deploys can't change the deployer, so say it needs a laptop apply.
- **Activity log:** every new approval, button, or Telegram/host command that changes something records through the
  one activity interface (docs/ARCHITECTURE.md "Activity log" > "Writers"): `activity.record(..., who(user_id))` in
  the Lambda (a new callback prefix goes into `CALLBACKS` in handler.py; a bridge command into
  `bridge_command_event`), the tool's `log_event()` -> `ra_common.activity.from_audit()` in a root tool, the
  `activity_record [--request-id ID]` helper in root shell scripts. A commit's request id is its full SHA. Add a test that the path records its event
  (tests/test_activity.py taps every `CALLBACKS` prefix). The agent may read the log, never write it: no host-side
  writer that runs as the agent, no host write access to the activity bucket.
- **Tracing:** every new entry point or side-effecting path (Telegram command or button, Lambda path, `ra-*` tool,
  `agent-*` CLI, job/task/turn type, timer) emits trace events in the right layer (docs/ARCHITECTURE.md "Tracing"):
  a `turn` event per agent call (`tracing.write_turn`), an `action` event per side effect (`ra_common/trace.py` in
  root tools, `tracing.write_action` as the agent), `tool` events per tool call (provider hooks / stream
  tracers), including refused, denied and unfinished ones. Pass the trace id through (`RA_TRACE_ID`, kept through
  sudo), metadata only (names, counts, sizes, fixed reason codes; never arguments, text or file names), and add a
  test that the path writes its event.

## Where code goes
Shared helpers already exist; use them, and extend the shared one when it's missing something. Don't copy-paste
a helper (or a near-copy with a tweak) into a new file.
- `host/lib/host_config.py`: config.json and settings, SSM parameters/secrets, boto3 clients, chat config,
  time zone, `log()`, atomic JSON writes.
- `host/lib/chat/owner_notice.py`: send host notices and files, edit messages and manage pins using logical
  destinations. Keep direct Telegram access in the adapter files listed in [Chat channels](docs/architecture/chat-channels.md#host-owner-notices).
- `host/lib/chat/notice_format.py`: platform-neutral notice text (`notice()`, `BUTTON`, `md_escape()`, `shorten()`).
- `host/lib/chat/telegram_api.py` (Bot API client), `telegram_format.py` (Markdown -> Telegram HTML).
- `host/lib/accounts.py`: provider/account env, and `provider_script`/`start_chat` for calling provider.sh.
- `host/lib/chat/chat_turn.py`, `chat_reply.py`: running a chat turn and parsing provider_chat replies.
- `host/lib/tracing/tracing.py`: trace ids and events. `host/lib/devjobs/github_auth.py`: GitHub identity and PR calls.
- `host/lib/common.sh`: shell helpers for provider.sh.
- Prompts and agent rules are Markdown files in `host/lib/prompts/`, not Python strings.
- `host/lib/` folders (each a package; import as `from chat import telegram_api`, never the flat name):
  - top level: generic helpers (host_config, accounts, common.sh, file_policy, cli_guard, sandbox_*, skills,
    task_schedule, task_alerts, idle_stop, host_status, usage_limits, agent_memory, the memory shell scripts).
  - `chat/`: the Telegram bridge and its turns, conversations, Telegram API/format/files, email relay, mail turns.
  - `devjobs/`: dev ⇄ review jobs (dev_jobs, dev_job_*), job_failures, pr_sync, github_auth.
  - `mcp_host/`: MCP registry, runtime (ra-mcp@), account sync, AppArmor (not `mcp/`: that would hide the MCP SDK).
  - `tracing/`: trace events, tool markers, trace analytics, turn records, the weekly task report.
  - `prompts/`: every agent prompt and rules file the code loads.
  A module run as a script from a package (systemd, agentctl) puts host/lib on sys.path first.
- Root tools (`ra-email`, `ra-mail`, `ra-drive`, `ra-calendar`, `ra-app`, `ra-repo`, `ra-github`) can't import `host/lib`: they share code
  only through `host/rootlib/ra_common/` (stdlib only, imported by their loader block). Put a helper two of them
  need there, not a copy in each tool; tool-specific wording stays in the tool as arguments.

## Dev jobs on this repo
Background dev jobs (`agent-dev`) follow the generic `host/lib/prompts/dev-job-rules.md` / `review-rules.md`; these are
this repo's details for them (and for anyone writing a PR here).
- Dev agents and reviewers use the [review policy](docs/REVIEW-POLICY.md) to grade findings.
- File leases at pushes and syncs already prevent textual conflicts between running jobs. Keep waits for
  running holders in memory. A job blocked by an unresolved PR saves its branch and ends. A signed
  continuation starts after the holder's PR merges.
- **Validation:** while iterating, run the tests for the files you touched with `make test T="tests/test_example.py"`.
  In a dev job, the runner runs the full `make validate` (fmt, validate, ruff, shellcheck, tests) once after
  each dev or fix turn, before the push and the review; the agent doesn't, and reviewers rely on that result.
  Outside dev jobs, run it before each push. Say what was NOT tested (e.g. "not run against real AWS/GitHub/Telegram").
- **Deployment section of the PR description:**
  - Only docs, tests, `.github/` or laptop-side `scripts/` changed: "No deploy needed".
  - `host/` or `terraform/envs/prod` (or modules it uses) changed: "`/deploy <merge sha>` after merge"
    (Telegram; or `make deploy` from the laptop). Say what it restarts: the chat bridge restarts on every host
    deploy; the jobs worker restarts once no job runs; the agent service (Remote Control sessions)
    restarts only when the config/hostname, its own unit (`systemd/remote-agent.service`) or the active
    provider's `provider.sh` changed (other units don't), and waits until the agent is idle unless the owner
    uses "`/deploy <merge sha> now`". Say which one fits and why.
  - End with one `Restart:` line in plain words, from the table in docs/ARCHITECTURE.md §6, e.g.
    "Restart: chat bridge only, plain /deploy is enough" or "Restart: the agent (remote-agent.service) needs a
    restart for this to take effect; plain /deploy defers it until the agent is quiet for 10 min; use
    `/deploy <sha> now` if you want it right away (ends an open Remote Control session)".
  - Laptop-only steps, if any: `make apply ENV=deployer` (changes to `envs/deployer` or `modules/deployer`,
    incl. the permissions boundary for new prod IAM permissions), `make apply ENV=account`,
    `make telegram-setup`, `make github-pr-token`, new SSM secrets, etc.
  - New always-billing AWS resources or cost changes.
- **Reviewers** check that section against the diff: e.g. a change to the active provider's `provider.sh` or
  `systemd/remote-agent.service` restarts the agent service and needs a restart note (other units don't);
  Terraform IAM changes for prod roles may need the deployer boundary and a laptop `make apply ENV=deployer`;
  docs-only changes need no deploy.
- **Reviewers** also check the Tracing convention: a new entry point or side-effecting path without its trace
  event (or one that records content, or drops the trace id) is a finding, as is a path whose refusals or
  failures leave no event.
- Jobs never deploy, apply Terraform or start/stop the host (Guardrails below).

## Guardrails
Ask the owner before running `apply`, `deploy`, `start`, `stop`, `destroy`, or anything else that costs money or changes
live infrastructure. `plan`, `validate` and read-only `aws` calls are fine.
