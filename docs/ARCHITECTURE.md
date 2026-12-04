# Architecture

Reference for how remote-agent fits together: the AWS host, the agents on it, how Telegram messages are
routed, how scheduled tasks work, how changes ship, and what it all costs. Usage steps are in the
[README](../README.md).

- [1. System overview](#1-system-overview)
- [2. The host and its agents](#2-the-host-and-its-agents)
- [3. Telegram message routing](#3-telegram-message-routing)
- [4. Scheduled tasks](#4-scheduled-tasks)
- [5. Power: idle stop and wake](#5-power-idle-stop-and-wake)
- [6. Shipping changes](#6-shipping-changes)
- [7. Security boundaries](#7-security-boundaries)
- [8. Cost](#8-cost)
- [9. Where things live](#9-where-things-live)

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

## 2. The host and its agents

```mermaid
flowchart TB
  subgraph systemd["systemd units (installed by agentctl install)"]
    svc["remote-agent.service<br/>tmux → agentctl serve"]
    chat["remote-agent-chat.service<br/>python3 lib/chat/telegram_bridge.py"]
    jobs["remote-agent-jobs.service<br/>python3 lib/devjobs/dev_jobs.py"]
    timer["remote-agent-idle.timer (5 min)<br/>agentctl idle-check"]
  end

  subgraph agentctl["host/bin/agentctl (provider-neutral)"]
    serve["serve: loop provider_serve"]
    idlechk["idle-check: deferred restart,<br/>provider_last_activity (main + chat_fallback), SSM sessions, CPU load,<br/>last-turn marker (owner activity, task clock)"]
    install["install / update / login / status<br/>repo-key / clone"]
  end

  subgraph adapters["host/providers/NAME/provider.sh (one per agent)"]
    direction LR
    claude["claude<br/>install, login, status, serve,<br/>last_activity, chat"]
    codex["codex<br/>install, login, status, serve,<br/>last_activity, chat"]
    future["gemini / others<br/>(add an adapter)"]
  end

  tasks["host/bin/agent-tasks<br/>+ lib/prompts/agent-tasks.md instructions"]

  svc --> serve --> claude
  chat -->|"provider_chat (per chat: /new AGENT)"| claude
  chat -->|"usage-limit fallback (chat_fallback)"| codex
  chat -.-> future
  timer --> idlechk
  claude -->|agent runs it from chat| tasks
  claude -->|"agent-dev start (from chat)"| jobs
  jobs -->|"provider_chat: dev, then reviewer (RA_READONLY)"| claude
```

**Adapter contract.** Everything agent-specific is in one `provider.sh`; agentctl, systemd, the bridge
and Terraform never mention a specific agent.

| Function | Required for | Claude implementation |
|---|---|---|
| `provider_install` | all | install script from claude.ai |
| `provider_login` | all | `claude auth login` (subscription), then Remote Control prompts |
| `provider_status` | all | credentials file + `claude auth status` |
| `provider_serve` | Remote Control / tmux | `claude remote-control --name … --spawn … --capacity …` |
| `provider_last_activity` | idle stop (optional; asked for the main and every `chat_fallback` provider) | newest transcript write in `~/.claude/projects` |
| `provider_check` | `agentctl status` extra health lines (optional, no root) | none (codex: `codex sandbox` self-test) |
| `provider_chat` | Telegram chat and scheduled tasks (optional) | `claude -p --output-format json [--resume ID] --permission-mode auto --append-system-prompt "$RA_INSTRUCTIONS"` |
| `provider_native_memory` | marks a CLI with its own memory (optional; see "Shared memory") | `{ :; }`: auto-memory in `~/agent-memory` via `autoMemoryDirectory` |

`provider_chat` takes the message on stdin and an optional conversation ID as `$1`, and prints one JSON
line: `{"session_id", "text", "error"}`. When the provider's usage limit is hit it also adds
`"limited": true` and `"resets": "<when, as the CLI words it>"` (claude: "You've hit your 5-hour/weekly
limit · resets …"; codex: "You've hit your usage limit … try again at …"). The bridge uses that to offer
the fallback agent (section 3).

Codex's `provider_chat` is `codex exec --json --skip-git-repo-check -C DIR --sandbox MODE [-c
developer_instructions=…] [resume ID] -`. It reads the JSONL events: `thread.started` (session id), the
last `agent_message` item (reply), `turn.completed` (success) or `turn.failed` / top-level `error`
(failure). `error` *items* are non-fatal warnings (e.g. "Code Mode is unavailable") and are ignored.
Chats run in the `workspace-write` sandbox with network access on (setting `codex_chat_sandbox`); dev-job
reviewers get `read-only`. `RA_INSTRUCTIONS` goes in as `developer_instructions` (codex has no
`--append-system-prompt`).

**Codex sandbox (bubblewrap + AppArmor).** Codex runs every shell command inside `bwrap` (the
`bubblewrap` package; codex looks for it on `PATH` or as `codex-resources/bwrap` next to its binary).
Ubuntu 24.04 sets `kernel.apparmor_restrict_unprivileged_userns=1`, so a plain `bwrap` fails with
"setting up uid map: Permission denied". `agentctl install` therefore installs `bubblewrap` and, while
the restriction is on, `/etc/apparmor.d/bwrap`: an unconfined profile for `/usr/bin/bwrap` with
`userns`, the same shape as Ubuntu's own `chrome`/`linux-sandbox` profiles (the sysctl stays on for
everything else). `agentctl status` runs `provider_check`, which for codex is
`codex sandbox -c sandbox_mode="workspace-write" -- true` as the agent user.

What `workspace-write` allows (from Codex's sandbox rules; re-check after codex upgrades):

- Reads: the whole disk, including `~/.ssh/deploy_*` keys. Writes: the working directory (`-C`), `/tmp`
  and `$TMPDIR`, except that each writable root's *top-level* `.git` (and the gitdir a `.git` file
  points to, for worktrees), `.codex` and `.agents` stay read-only.
- Network: on (`sandbox_workspace_write.network_access=true`), so `ssh` to GitHub works.
- **sudo:** bwrap sets `no_new_privs`, so `sudo` fails inside the sandbox ("no new privileges" flag). The
  provider writes the exec-policy rule `rules/remote-agent.rules` in the account dir (`~/.codex` or `~/.codex-alt`; `codex_ensure_rules`, on install
  and at the start of every `provider_chat`): `prefix_rule(pattern=["sudo", ["ra-email", "ra-mail",
  "ra-drive", "ra-calendar", "ra-repo", "ra-app", "ra-github", "ra-homeline", "ra-sleep", "ra-turn"]], decision="allow")`, so exactly those commands run outside the sandbox. It grants nothing
  sudoers doesn't (agentctl `ROOT_TOOLS`, kept in sync, test-checked): chats and codex dev agents get what
  Claude chats have. Read-only runs (dev-job reviewers, `RA_READONLY=1`) pass `--ignore-rules`, so a reviewer
  reading an untrusted diff can't use sudo at all (the Claude reviewer's tool allowlist has none). Only a single
  plain command matches: pipelines and `&&`/`;` chains stay sandboxed and fail, hence `ra-email --body-file`,
  `ra-app put-file NAME --file PATH` and the "one plain command" rule in `lib/prompts/agent-tasks.md`.
- **Telegram chats** (`-C ~/workspace`): the clones are `~/workspace/<repo>`, so their `.git` is *not*
  top-level in the writable root: `git fetch`, `commit` and `push` with the deploy keys work.
- **Dev jobs with `--agent codex`** (`-C` = the job's git worktree): the worktree's gitdir is protected and
  the clone's common `.git` (objects, refs) lies outside the writable roots, so `git commit` and `git fetch`
  fail; reading (`git diff/log/status`) works. The default dev agent is `agent_provider` (claude), so this only bites with `--agent codex`. Options, none enabled by default: run codex dev jobs with
  `danger-full-access` (a separate setting such as `codex_dev_sandbox`, so chats keep `workspace-write`),
  or add the clone's common `.git` with `-c sandbox_workspace_write.writable_roots=[...]` (unverified: the
  worktree's own gitdir, with the index and HEAD, may still be bound read-only).

**Secondary providers.** `agent_settings.chat_fallback = "codex"` (comma-separated) lists providers that
`agentctl install` installs too (`provider_install` as the agent user) and `agentctl status` reports on.
They only serve Telegram chats; Remote Control stays on `agent_provider`. Log one in with
`sudo agentctl login codex` (runs its `provider_login`; the main service keeps running).

Dev jobs reuse `provider_chat` with four extra variables: `RA_CLI_GUARD` (stubs for the other agent CLIs,
[Background dev jobs](#background-dev-jobs)), `RA_WORKDIR` (the job's git worktree), `RA_REPLY_TEXTS=1` for
reviews (the reply line gets `"texts"`, every assistant message of the turn: Claude switches to
`--output-format stream-json --verbose` for it, subagents' messages left out; Codex lists its `agent_message`
items) and `RA_READONLY=1` for the reviewer (Claude: only Read/Grep/Glob/Bash exist, and `--permission-mode dontAsk` with an allowlist refuses every shell command except `git diff/log/show/status` and `make validate`; it runs on `claude-sonnet-5-5` to save usage, set by `review_model` in `agent_settings`).

`agent_provider` in Terraform picks the agent behind Remote Control and tmux. Telegram chats can use any
agent that has `provider_chat` (`/new AGENT`), independently of `agent_provider`.

### Shared memory and instructions

Claude Remote Control, Telegram chat agents, and dev-job agents use one memory folder, `~/agent-memory/` on the EBS volume,
and one owner-written instructions file in it. Codex Telegram chats and dev jobs get the memory rules/index and writable access;
the interactive Codex tmux session currently gets only the shared instructions symlink, without injected memory rules/index or writable access.

```mermaid
flowchart LR
  subgraph mem["~/agent-memory/ (private; only the nightly backup commits it)"]
    idx["MEMORY.md<br/>one line per memory"]
    facts["&lt;name&gt;.md<br/>one fact each, frontmatter"]
    instr["INSTRUCTIONS.md<br/>owner's instructions"]
  end
  claude["claude<br/>(native auto-memory)"] -->|"autoMemoryDirectory in ~/.claude/settings.json"| mem
  claude -.->|"~/.claude/CLAUDE.md (symlink)"| instr
  codex["codex & other providers<br/>(provider_chat)"] -->|"RA_INSTRUCTIONS + lib/prompts/agent-memory.md<br/>+ current MEMORY.md; --add-dir"| mem
  codex -.->|"~/.codex/AGENTS.md (symlink)"| instr
  timer["remote-agent-memory-backup.timer<br/>23:30 America/Los_Angeles, Persistent"] -->|"lib/memory-backup.sh: rsync"| clone["~/workspace/remote-agent-memory<br/>(clone, write deploy key)"]
  mem -.-> timer
  clone -->|"git push main (ff only)"| gh["GitHub: private remote-agent-memory"]
```

- `agentctl install` runs `lib/shared-memory.sh` as the agent user (idempotent): creates the folder, sets
  Claude Code's `autoMemoryDirectory` (merged into `~/.claude/settings.json` with jq), and migrates every old
  per-project `~/.claude/projects/*/memory/` into it. Files move over; identical duplicates are dropped; a
  name clash with different content is kept as `<name>.<project-slug>.md` (logged) and its index line
  rewritten; `MEMORY.md` lines are merged. Exact duplicates are skipped; a different line for an already-listed
  file is preserved in `.migration/<project-slug>.MEMORY.md` and logged. Each emptied
  old dir becomes a symlink to `~/agent-memory`, so sessions started before the setting still land there.
- A regular `~/.claude/CLAUDE.md` is moved to `~/agent-memory/INSTRUCTIONS.md`; `~/.claude/CLAUDE.md` and
  `~/.codex/AGENTS.md` become symlinks to it. agentctl only moves and links it, never writes its contents. A
  differing file already at a link path is left alone and logged.
- Providers without native memory get `lib/prompts/agent-memory.md` (folder, file format, rules) plus the current
  `MEMORY.md`, read fresh each turn, appended to `RA_INSTRUCTIONS` by the bridge (`instructions(agent)`) and
  for the dev agent of a job (`lib/agent_memory.py`). A provider opts out by defining
  `provider_native_memory` in its `provider.sh` (claude does). A sandboxed CLI must make `$(memory_dir)`
  writable: codex adds `--add-dir ~/agent-memory` in `workspace-write`; read-only reviewers can only read it.
- **Boundary:** memory is the owner's preferences and working context (how they like agents to work,
  corrections, standing decisions, ongoing projects with agents, pointers). Diaries, learning and reading
  notes, reflections belong in the `my-vault` vault; memory holds only pointers to them. The rule is in
  `lib/prompts/agent-memory.md` and the folder's `README.md`.
- **Nightly backup** (`lib/memory-backup.sh`, `systemd/remote-agent-memory-backup.{service,timer}`, as the
  agent user, no LLM): at 23:30 America/Los_Angeles (`Persistent=true`: a run missed while the host was
  stopped runs at the next boot) it creates `README.md` in the folder if absent (`lib/prompts/agent-memory-readme.md`:
  format, boundary, how any agent CLI consumes it; never overwritten), fast-forwards the clone
  `~/workspace/remote-agent-memory` (made by `ra-repo`, write deploy key in `core.sshCommand`), rsyncs the folder
  into it (`--delete`; `.git`, `.gitignore`, `.migration/` excluded), writes `.gitignore` (`.migration/`,
  editor/tmp files), stages, unstages files matching simple secret patterns (logged by name), commits
  `sync YYYY-MM-DD: N changed` when something changed and pushes `main` when ahead. Never force-pushes: a
  diverged clone fails and waits for a hand fix. Missing clone: logs "remote not set up", exits 0. The last
  result is in `~/.local/state/remote-agent/memory-backup.status` (`agentctl status`; `agentctl memory-backup`
  runs it now). Idle auto-stop: it writes no transcripts and takes seconds, so it never counts as activity.
- **Why a separate clone, not `git init` in `~/agent-memory`:** the live folder stays a plain folder, so agents
  (whose rules say never commit memory) can't commit or push it by accident, Codex's sandbox rule for a
  writable root's `.git` doesn't apply, and the clone is the standard `ra-repo`/`agentctl clone` layout with
  its deploy key. The cost is a second copy of a few KB. Backup is one way: the live folder always wins.

### Shared MCP servers (extra tools for every agent)

MCP servers give agents extra tools (read-only search of the uscardforum.com forum; seats.aero's hosted
award search; Google Flights and Google Hotels cash prices; a headless browser for JS-heavy pages, our own server). They
are declared once in `host/mcp/servers/<name>/server.json` and shared by every provider, account and
context. Full guide, including how to add one: [MCP.md](MCP.md).

```mermaid
flowchart LR
  reg["host/mcp/servers/&lt;name&gt;/<br/>server.json + lock"] --> rt["lib/mcp_host/mcp_runtime.py install<br/>(root, agentctl install)"]
  rt --> unit["ra-mcp@&lt;name&gt;.service<br/>user ra-mcp · 127.0.0.1:&lt;port&gt;/mcp<br/>(stdio servers behind mcp-proxy)"]
  reg --> sync["lib/mcp_host/mcp_sync.py<br/>(agent user) + providers/*/mcp.py"]
  sync --> acc["claude main/alt: user-scope mcpServers + permissions<br/>codex main/alt: marked [mcp_servers.*] tables in config.toml"]
  acc -->|"chats, tasks, dev jobs,<br/>Remote Control"| unit
```

- One long-lived process per server (systemd template `ra-mcp@.service`), each as its own unprivileged user
  `ra-mcp-<name>`, hardened (no writable disk, no access to `/srv/agent`, no capabilities, `MemoryMax`, no
  metadata endpoint, no tailnet), on 127.0.0.1 only.
  Stdio-only servers run behind the pinned stdio-to-HTTP bridge [mcp-proxy](https://github.com/sparfenyuk/mcp-proxy):
  one child process, many clients. Hosted (`remote`) servers are only registered.
- Pinned: Node (sha256, `host/mcp/runtimes.json`), each package (exact version + integrity +
  `package-lock.json`, `npm ci --ignore-scripts` as the build user `ra-mcp`; Python servers and envs: `requirements.txt`,
  `pip --require-hashes`, wheels only), the bridge (`pip --require-hashes`), a server's `downloads`
  (sha256, e.g. the browser's Chrome Headless Shell). Builds go to `/opt/ra-mcp/`, root-owned.
- The browser server runs Chromium with its own sandbox on (an AppArmor profile lets only the pinned binary
  create user namespaces; the unit allows user/PID/network namespaces, `chroot` and `seccomp` for it; the server
  checks every start and refuses to browse without it), sends all of Chromium's traffic through
  `lib/sandbox_net.py`'s proxy (public addresses, ports 80/443 only), keeps no profile, refuses password/card/login fields and buy/sign-in
  clicks. One Chromium, a private context per MCP session (at most 3 at once), each closed after 5 idle
  minutes, Chromium with the last one ([MCP.md, Browser](MCP.md#browser)).
- Registration is idempotent and removes only what it added; hand-added servers, tables and rules stay
  (a alt account sharing the main `config.toml` gets the union of both accounts' servers). It runs at
  every install and after `agentctl login`. Dev-job reviewers load no MCP servers. Tool
  approvals (Claude `permissions.allow`/`deny`, Codex `default_tools_approval_mode = "approve"` +
  `enabled_tools`/`disabled_tools`) are only for the managed servers' allowed tools, so headless runs don't block.
- `agentctl mcp status` shows unit, listener, an MCP initialize + `tools/list` health check, and the accounts
  each server is registered in; `agentctl status` and Telegram `/host` show one `MCP:` line. Idle servers don't
  count as activity for the idle auto-stop.

### Browser home line (optional)

Many sites block AWS addresses (Reddit: 403 "blocked by network security"). The home line lets the browser MCP
server retry such a page once through a small proxy on the owner's Mac, so the site sees the owner's home IP.
Details and limits: [MCP.md, Home line](MCP.md#home-line-optional); setup: README "Browser home line".

```mermaid
flowchart LR
  chromium["Chromium<br/>(fresh context, one page)"] --> front["sandbox_net.Proxy<br/>public addresses only, :80/:443"]
  front -->|"CONNECT + token"| ts["tailscale0<br/>(host: tag:ra-host, shields up)"]
  ts -->|"WireGuard"| mac["Mac: home_proxy.py<br/>Tailscale IP only, host IP + token,<br/>session window, caps,<br/>public destinations only,<br/>not the home's own"]
  mac --> site["the site<br/>(sees the home IP)"]
  budget["home_line.py: switch, budget,<br/>grants, 1.5 s health check"] -.-> front
  budget -->|"outbox file"| spool["remote-agent-home-line.path<br/>→ root ra-homeline --spool"]
  spool --> act["activity log"]
  spool -->|"over budget"| card["Telegram: Open … via the home line?<br/>Approve / Discard"]
```

- **Direct first, one page**: only a `browser_open` that came back `Blocked by site` is retried, and only that URL;
  the copy is text and links only (no clicks on it, no typing). Every result that used it says so, and the agent
  tells the owner.
- **Not into the home**: the Mac's connections start inside the home, so it refuses the home's public IPv4
  (looked up at session start; hairpin NAT would reach the router) and the global IPv6 prefixes of its own
  interfaces (router, Mac, NAS), besides every non-public address. The browser keeps that load on the asked site:
  navigations elsewhere are aborted, and a page that redirected to another host is dropped.
- **Who decides**: the switch (`/homeline on|off`, Lambda-signed, root-applied, `/var/lib/ra-homeline/switch.json`,
  off by default) and approvals (`grants.json`, single use) are root's; the budget (2 per MCP session, 5 per day)
  is the browser unit's own state, which the agent can't write. The token is root's
  (`/srv/agent/secrets/home-line/`) and the browser unit's (systemd credential, readable only by its own
  `ra-mcp-browser` user): the agent can reach the Mac's port over the tailnet but can't use the proxy. The other
  MCP servers can't even reach it (every `ra-mcp@` unit denies the tailnet; only the browser's drop-in allows
  the Mac's address), and the browser's local relay for a home-line load takes only that load's random
  proxy credentials.
- **Setup over SSM without secrets in the clear**: `make home-line-setup` (laptop) agrees on a key with root by
  Diffie-Hellman (`ra_common/sealed.py`), both derive the proxy token from it, and the Tailscale auth key travels
  sealed; the host joins as `tag:ra-host` with `--shields-up`, `--accept-dns=false`, `--accept-routes=false` and
  deletes the used key. Nothing is put in SSM Parameter Store (which the host role, and so the agent, can read).
- **Fail fast**: Mac off, asleep, Tailscale or the proxy stopped: a 1.5 s connect fails and the block is returned as
  before, plus `Home line offline`.
- **Tailscale ACL** (owner's admin console): only `tag:ra-host` → the Mac's address on the proxy port; no rule
  with `tag:ra-host` as a destination (the host's shields-up refuses inbound anyway).

### Skills

Skills (a folder with `SKILL.md` + optional `scripts/`, loaded by the CLI when a request matches the
`description`) live in the repo under `host/skills/<name>/`. **The repo is the source of truth**: the host
copies are installed from it and replaced on every deploy, so a fix made on the host must be copied back
into `host/skills/<name>/` and committed, or the next deploy undoes it (it is kept in a backup, see below).

```mermaid
flowchart LR
  repo["host/skills/&lt;name&gt;/<br/>SKILL.md + scripts/"] --> bundle["/opt/remote-agent/skills"]
  bundle --> inst["lib/skills.py install<br/>(agent user, agentctl install)"]
  inst --> c["~/.claude/skills/&lt;name&gt;"]
  inst --> x["~/.codex/skills/&lt;name&gt;"]
  c -.->|"share_into (symlinked dir)"| cw["~/.claude-alt/skills"]
  x -.-> xw["~/.codex-alt/skills"]
```

- Which providers: the main one and every `chat_fallback` one whose `provider.sh` sets `SKILLS_DIR=skills`
  (the folder inside its account dir, `lib/accounts.py`; claude and codex do). A alt account's `skills` is a
  symlink to the personal one (`provider_account_setup` → `share_into ... skills`), so it is covered; if it is
  a real directory instead, it gets its own copy. `ensure_skills` runs before `refresh_work_accounts`, so the
  personal dir exists when the link is made.
- Each skill is a real copy (agent-owned, the repo's file modes, e.g. executable scripts), not a link into the
  root-owned bundle, so sandboxed CLIs can read it and a rollback can't leave dangling links.
- Idempotent: identical contents are left alone (modes fixed if they drifted). Anything else with that name (a
  hand-made copy that differs, an old symlink, a file) is replaced: it is moved first to
  `<account dir>/skills-backup/<name>-<UTC time>` (outside the skills dir, so the CLI doesn't load it twice),
  unless it has the same contents (e.g. the old `~/.codex/skills/<name>` symlink to the Claude copy), which is
  just dropped. A symlink is backed up as the link, its target is never touched. The copy is staged in a temp
  dir next to it and renamed in.
- Never touched: entries not in the repo (Claude's `synced/` from claude.ai, Codex's `.system/`, skills made by
  hand under another name). A skill removed from the repo stays installed until deleted by hand.
- Names: lowercase letters, digits, `-`, `_`; `synced` is reserved. Scripts stdlib-only (they run with the
  system `python3`). `tests/test_skills.py` checks the installer and every repo skill (front matter,
  executable scripts).
- `agentctl skills status` lists each skill per target: `ok`, `missing` or `differs`; `agentctl skills install`
  reinstalls without a full deploy. Errors are warnings only: a broken skill never fails a deploy.
- Adding a skill changes no `provider.sh`, so it doesn't restart the Remote Control service; new chats pick it
  up right away, an open Remote Control session after you start a new one.

### Accounts (main / alt)

Every provider can have two logins, isolated by the CLI's own config-dir variable. `lib/accounts.py` is the
one resolver from (provider, account) to environment; provider.sh declares only `ACCOUNT_ENV` (the
variable), `ACCOUNT_DIR` (its default dir) and `ACCOUNT_CREDENTIALS` (the login file), and reads files only
through `account_dir` (`lib/common.sh`). A test greps `host/` for hard-coded `~/.claude` / `~/.codex`.

```mermaid
flowchart LR
  state["chat state (telegram-chats.json)<br/>agent + account per chat (/new)"] --> resolver
  env["RA_ACCOUNT of the chat turn<br/>(agent-dev / agent-tasks default)"] --> resolver
  cfg["config.json<br/>remote_control_account"] --> resolver
  override["agent-dev --account"] --> resolver
  resolver["lib/accounts.py env()"] -->|"RA_ACCOUNT, RA_ACCOUNT_DIR,<br/>CLAUDE_CONFIG_DIR / CODEX_HOME"| callers
  callers["provider_chat (bridge, tasks, jobs)<br/>provider_status / last_activity<br/>usage.py (config dir)<br/>agentctl serve / login / status"]
```

| | main | alt |
|---|---|---|
| Claude | `~/.claude` + `~/.claude.json`, `CLAUDE_CONFIG_DIR` **unset** | `~/.claude-alt` (everything, incl. its own `.claude.json`), `CLAUDE_CONFIG_DIR` set |
| Codex | `~/.codex`, `CODEX_HOME` unset | `~/.codex-alt`, `CODEX_HOME` set |

Verified on the host (Claude Code 2.1.331, codex-cli 0.172.0):
- `CLAUDE_CONFIG_DIR` moves credentials (`.credentials.json`), `settings.json`, `CLAUDE.md`, `projects/`
  (transcripts), history **and the `~/.claude.json` state file** (onboarding, trust, `oauthAccount`), which
  then lives inside the dir. Pointing it at `~/.claude` would therefore not be "the default" and would lose the
  personal state, so personal always runs with the variable removed (also when inherited from a work session).
- `CODEX_HOME` moves `auth.json`, `config.toml`, `AGENTS.md`, `sessions/`, the sqlite state/history and logs.
  Codex refuses to start when the dir doesn't exist, so `agentctl login --account alt` creates it first.
- Sessions are per account: a conversation can't be resumed on the other account. The account belongs to the
  chat and only `/new` changes it (with a fresh conversation and no history), and a usage-limit handoff passes
  history only to an agent on the same account kind (main vs alt), so messages don't cross accounts.

Isolation and sharing: work dirs are created by `agentctl login <p> --account alt` (agent-owned, 0700; install
re-tightens them). agentctl runs as root but creates and chmods them as the agent and refuses a symlink there;
it runs `accounts.py` only as the agent with `python3 -I`, never as root with the agent's HOME. `provider_account_setup` symlinks the non-secret setup from the personal dir (`common.sh
share_into`): Claude `CLAUDE.md`, `settings.json`, `skills`, `agents`, `commands`; Codex `AGENTS.md`,
`config.toml`, `skills`. Shared memory reaches both through the same `autoMemoryDirectory` / injected rules.
Credentials are never linked or copied; `tg-send` refuses every login file and both whole work dirs
(`accounts.secret_paths`); no backup or upload copies home contents.

Selection is per Telegram chat, not host-wide: `/new [agent] [main|alt]` (lib/chat/chat_selection.py) stores
the chat's agent and account in its state, so two chats can use claude/personal and claude/work (or any other
mix) at the same time; `/new` in one chat never touches another. A turn exports `RA_ACCOUNT`, so `agent-dev`
and `agent-tasks` run from that chat default to its account (`accounts.from_env`; personal when the provider
lacks it); the task carries `account` through the Lambda to the bridge. Remote Control uses
`agent_settings.remote_control_account` (default main); changing that setting restarts it, like any config
change. Idle stop and `/host` count activity from every account that has a dir. The usage-limit fallback moves to
another provider on the same account when it has one (`accounts.pick`), else main, which the "Continue
with" button names; unattended task runs only fall back on the same account. Falling back to the other
account of the same provider is not implemented. Adding a provider needs no bridge change: any
provider.sh with `provider_chat` is an agent, and `ACCOUNT_*` lines give it a alt account.

Risk: using a second login on this host is the owner's informed choice. Work sessions see the same
shared memory, instructions and `~/files` as personal ones, so keep personal data out of what work sessions
read where practical (e.g. run work dev jobs on work repos, keep private notes out of `INSTRUCTIONS.md`).

### Background dev jobs

```mermaid
sequenceDiagram
  participant You as You (Telegram)
  participant Chat as chat agent
  participant W as remote-agent-jobs.service
  participant Dev as dev agent (worktree)
  participant Rev as reviewer agent (read-only)
  participant GH as GitHub
  You->>Chat: "have a dev agent do X"
  Chat->>W: agent-dev start (job file in ~/.local/state/remote-agent/jobs)
  Chat-->>You: queued (chat stays free)
  W->>Dev: task
  Dev-->>W: commits on agent/<topic>-<id>
  W->>GH: push (deploy key), open PR (App bot token, else PR token)
  loop up to 3 rounds
    W->>GH: fetch; conflicts with the fresh base? sync turn first (merge commit)
    W->>Rev: review git diff base...HEAD
    Rev-->>W: JSON verdict + findings
    W->>GH: comment review on the PR
    W->>Dev: new session if "changes": task + findings + diffstat + last PR body
    Dev-->>W: fix commits, pushed
  end
  W-->>You: 🛠 progress, then ✅ / ⚠️ with the PR link
  You->>GH: merge, then /deploy
```

**Dev chat.** `/devchat here` sent in a group (owner only: the Lambda's allowlist, then the bridge's; recorded
by the Lambda, traced by the bridge) makes it the dev chat (`host/lib/chat/dev_chat.py`, `~/.local/state/remote-agent/
dev-chat.json`); `/devchat off` clears it, `/devchat` shows it. While it's set, job progress and results (the
Runner's notices and the worker's restart sweep), PR conflicts cards (after each job and at bridge start) and the
failed-job investigation turn go there instead of the job's chat (the origin conversation is resumed only when it's
in that chat). The file is the agent user's, so it's used only while `getChatMember` says the owner is in that chat
(cached 1 h). A gone dev chat falls back through `lib/chat/chat_delivery.py` (kind `job`: a migrated group's new id,
else the owner's private chat with a `↪️ Sent here` line; reported to the Lambda as source `chat`). Telegram
`/deploy` results don't follow it: the deploy build gets its chat from the `/deploy` command, and the setting lives
on the host, where neither the Lambda nor the build can read it without new permissions (an SSM parameter would
need the deployer boundary changed).

Each fix round is a **new dev session** (`provider_chat` without a session id), not a resumed one. Its
prompt is self-contained: the task, "fix round N" on branch `agent/…` in the current worktree, the
reviewer's findings in full, `git log --oneline` and `git diff --stat` against the base (cut at 4,000
characters each), the previous round's PR description, and a pointer to `git log/diff <base>...HEAD`.
Resuming the first dev session made every step of a fix re-read its whole context (~170k cached tokens),
so a fix round cost more than the first round (traces of 2026-11-28: $4.60 vs $3.26, $3.87 vs $2.79). The
reviewer still resumes its own session: its context is small and it remembers what it asked for. The job
file keeps `dev_session` (round 0), `dev_sessions` (every dev turn, in order) and `review_session`.

**No other agents in jobs.** Dev and reviewer sessions must not hand work to other agent CLIs (`codex`,
`claude`, `agent-dev`, `agentctl`); their own subagents (Claude's Agent tool) stay available. Both rules
prompts say so, and `lib/cli_guard.py` enforces it: the runner passes `RA_CLI_GUARD`, a directory of stubs
with those names (`~/.local/state/remote-agent/cli-guard/`) that exit 126 with the reason, and every
`provider_chat` resolves its own CLI first, then starts it with the stubs first on `PATH`
(`common.sh cli_guard_path`). Claude also gets `--disallowedTools` Bash deny rules per name (bare,
`name *`, `/…/name`, `~/…/name`, `env … name`, `bash|sh -c '… name …'`); deny rules hold in every
permission mode, and Claude Code checks each subcommand of `cd x && codex …`, pipes and `$(…)`, and matches
past `VAR=…` and `timeout`/`nohup`. Codex has no per-run deny rules (exec-policy files are per account and
would hit chats), so it relies on the stubs, with the shell snapshot off for job turns so `~/.bashrc` can't
put `~/.local/bin` back in front. Gaps: an absolute path that dodges the patterns
(`"$HOME/.local/bin/codex"`, a script that runs it) gets past Claude's rules, and any absolute path gets
past the stubs; Codex's sandbox then only limits what that CLI can write. Telegram chats and scheduled tasks
get the rule only (`lib/prompts/agent-tasks.md` "Other agents on this host"), since the owner may ask for it there.

One job at a time, at `Nice=10`: chat + one job = two agent sessions, which t4g.medium (4 GB) fits with room
to spare, plus the 2 GB swapfile `agentctl install` creates. Queue order (`dev_jobs.next_job`): sync jobs (`job["sync"]`, from the
conflicts card's Sync tap) run before every other queued job, then the rest; oldest first within each. A
running job is never interrupted, so a PR waiting to be synced waits only for the running job. `/jobs`
lists the queue in that order and marks queued sync jobs `priority`. The job's `ACTIVE` file keeps idle auto-stop off and holds back the
worker's restart on deploy ([what restarts](#6-shipping-changes)).

GitHub identity per job: if the App secrets are in SSM, the worker signs an RS256 JWT with the App key
(system `python3-jwt`), finds the App's installation on the repo, and mints an installation token scoped to
that repo (re-minted after 50 min). PRs and reviews then come from `<app-slug>[bot]`, and the dev worktree's
per-worktree git config commits as `<bot-id>+<app-slug>[bot]@users.noreply.github.com`. Otherwise it falls
back to the owner's PR token, then to compare links. Pushes always use the repo's deploy key.
(`lib/devjobs/github_auth.py`.)

**Rules and repos.** Jobs run on any repo in `~/workspace` (remote-agent, but also the vault and the owner's
apps), so the job rules are generic: `lib/prompts/dev-job-rules.md` and `lib/prompts/review-rules.md`, read fresh for every
job with `{BRANCH}`, `{REPO}` and `{BASE_REF}` filled in. Both tell the agent to read the target repo's own
AGENTS.md / CLAUDE.md / README and follow (or, for the reviewer, check against) them; repo-specific rules,
such as remote-agent's deploy/restart notes for the PR description, live there ("Dev jobs on this repo" in
remote-agent's AGENTS.md).

**Deadline and salvage.** `JOB_TIMEOUT` (120 min) covers the whole job: the first dev turn and every
review and fix round. A big change can need most of it (PR #49: dev 28 min, review/fix round 1 24 min,
review 2 until minute 57). When a dev or fix turn hits the deadline, or the usage limit, `run_job` calls
`Runner.salvage()` before cleanup: commits since the last push go to the job branch (deploy key, as after
a fix round); uncommitted files are only counted ("N uncommitted file(s) discarded"), never committed for
the agent. If there's a PR, it gets a comment (where it stopped, what was pushed, the last review findings,
the `agent-dev --continue` command) and, after a fix push, a description with a note on top that it
predates those commits. A review turn that times out only gets the comment. The Telegram failure message
adds `Salvaged:` and the link. Salvage errors go to the job log and never replace the job's own error.
`/stopjob` (cancel) doesn't salvage: it stops at once, as before.

**Continuing a PR.** `agent-dev start --continue PR_OR_BRANCH` queues a job with `continues` set. The
worker resolves a PR number on GitHub (open, same repo, not a fork), refuses anything but an `agent/*`
branch that is on origin (never the default branch), checks the branch out in the job's worktree (a local
branch left by an earlier job is kept if it's ahead, and pushed), and reuses the branch's open PR (looked
up by head branch; with none, a compare link: it never opens a new PR). There's no first dev turn: review
round 1 looks at the branch tip, told it's a continued PR, with the PR's last review or comment (cut at
3,000 characters) and its current description. `git merge-tree` checks for conflicts with the default
branch; if any, a PR comment lists the files and the sync turn (below) runs before review round 1. From
there it's the usual fix/review loop. `--task` defaults to the task of the newest job on that PR or branch.

**Staying mergeable** (`lib/devjobs/dev_job_sync.py`, a Runner mixin). Motivation: job fjwzoj (2026-12-01) fetched
`origin/main` once at 18:06; PR #75 merged at 18:14; dev, review and the "Merge, then /deploy" message all
used the stale base, so the reviewer approved a PR that already conflicted in 6 files.
- **Fresh base.** Before every review round and before reporting done, the runner fetches `origin` and runs
  `git merge-tree` of the branch into `origin/<default>` as it is now (`job["base_sha"]`: the base it last
  checked). Every review prompt ends with a `Merge check:` line.
- **Sync turn.** On a conflict: a fresh dev session with `lib/prompts/dev-job-sync.md`: `git merge <base_ref>` (a
  merge commit; never rebase, reset or force-push), resolve keeping both sides' intent, commit. It may run
  targeted tests in the foreground, but not the repo's full check and no wait loops. It's the only turn
  allowed to merge (`lib/prompts/dev-job-rules.md`). The runner checks the result itself (base is an ancestor of
  HEAD, nothing conflicts, no half-done merge: aborted). A reply starting `NEEDS DECISION:` stops for the
  owner.
- **Repo check after the sync** (`check_merge`). The runner, not the agent, runs `make validate` (when the
  Makefile has that target; else it notes that there's none) in the dev worktree, at most 15 min. Fails: one
  fresh dev session with the dev rules and the end of the output (`lib/prompts/dev-job-check-fix.md`), then one more
  run; still failing: `needs attention`. A pass only counts when nothing is left uncommitted in the worktree
  (only commits are pushed); leftovers count as a failure. Each run's duration goes to the job log and a
  `dev_job.check` action event, also for a run that a cancel or the job deadline stops. Only a merge that
  passed is pushed. Until then, any way out of the sync (needs attention, a usage limit, a timeout, a provider
  error or a cancel, in the sync turn, the fix turn or a check run) resets the branch to before the sync turn.
  So salvage has nothing of it to push, and a later `--continue` can't push it either. The next review prompt names the merge commit and the check's result.
  Motivation: job 13h31h (2026-12-03) resolved 3 conflicts in 3 minutes, then lost 20 to
  `while pgrep -f "make validate"`, which matches its own command line (twice up to the 10-minute tool timeout).
  The dev and review rules now say: long commands in the foreground, no `pgrep -f`/`pkill -f` waits.
- **Reviewers** (`lib/prompts/review-rules.md`): the diff is against the fresh base; a conflict is a blocker, never
  approved.
- **Reading the verdict** (`lib/devjobs/dev_job_review.py`, `dev_job_pr.find_review`), every review incl. the merge-only
  one: the last valid ```` ```json ```` verdict block of the turn's final message, else of its earlier
  assistant messages (`"texts"`, `RA_REPLY_TEXTS=1`), else the same review session is asked once for only
  the block (`lib/prompts/review-verdict.md`). No block after that: the job fails ("couldn't read the reviewer's
  verdict"). The job log and a `dev_job.verdict` action event say where it was found (`final` / `earlier` /
  `reask`). Motivation: in job 13h31h the reviewer wrote its block, then waited on a backgrounded
  `make validate`, and its final message had none, so an approved job failed.
- **Final check.** If the base moved again after the last review and conflicts: one more sync turn and a
  review of only the merge resolution (`lib/prompts/review-merge.md`: `git show --cc`, the diff against each parent,
  `make validate`). Still not clean, or findings on the merge: the job ends `done` with verdict
  `needs attention`, the conflicting files and the reason (`⚠️ Job <id> needs attention`), never
  "Merge, then /deploy".

**PR conflicts card** (`lib/devjobs/pr_sync.py`): for PRs that wait for the owner after their job. Motivation: a merge
on GitHub wasn't seen until the next job ended or the bridge restarted, so PR #96 (2026-12-02) got no card.

```mermaid
flowchart LR
  gh["GitHub webhook<br/>push to main · agent PR opened/reopened/<br/>ready/closed/synchronize/draft"] -->|"POST /github"| lam["Lambda github_webhook.py:<br/>rate cap, size, event, allowlist,<br/>then HMAC (Lambda-only secret)"]
  lam -->|"{pr_rescan, repo, trace_id}<br/>DelaySeconds 20, coalesced;<br/>never wakes the host"| sqs[("chat queue")]
  sqs --> br["bridge: request_rescan<br/>(local clone? coalesce, one thread)"]
  start["bridge starts (safety net)"] --> scan
  br --> scan["fetch + order ready agent PRs<br/>by ready-for-review time;<br/>git merge-tree vs origin/main"]
  scan -->|"oldest conflicting PR,<br/>not handled at this main"| card["⚠️ ONE card: PR, files, cause,<br/>overlaps · Sync #N / Ignore"]
  scan -->|"card no longer fits"| old["edit: 🗑 Out of date: why<br/>(buttons removed)"]
  card -->|"Sync (Lambda: owner check,<br/>activity log, wakes host)"| job["sync job: sync turn vs main now<br/>+ merge-only review"]
  card -->|"Ignore (no wake)"| ign["skip PR at this main → rescan"]
  job -->|"push = synchronize webhook"| gh
```

- **When.** A GitHub webhook event (below) and the chat bridge's start (`scan_all`: every repo a job ran on, for
  missed webhooks and repos without one). An Ignore tap rescans too. Not at a job's end any more (a sync job's push
  is a `synchronize` event, a merge a push to main), no timer, no wake, and never the idle marker
  (`lib/idle_stop.py`).
- **Webhook** (wake-bot `src/github_webhook.py`, `POST <Function URL>/github`). Checks in this order, cheapest
  first, nothing after a failed one: POST, at most 60 requests a minute per execution environment (429), body at
  most 1 MB, `X-GitHub-Event` is `push`, `pull_request` or `ping`, `X-Hub-Signature-256` is well formed, the
  body's `repository.full_name` is on the allowlist (`GITHUB_WEBHOOK_REPOS` from Terraform `github_webhook_repos`,
  default `github_repo`); only then the secret is read (SSM `/<wake>/secrets/github-webhook-secret`, Lambda-only:
  in the host role's `DenyLambdaOnlySecrets`) and the HMAC-SHA256 of the raw body compared with
  `hmac.compare_digest` (a mismatch reads the secret once more, so a rotation works at once). No secret yet: 503.
  A rescan is asked for only by a push to the repo's default branch or a `pull_request` `opened`, `reopened`,
  `ready_for_review`, `closed`, `synchronize` or `converted_to_draft` on a same-repo `agent/*` branch; `ping`
  answers `pong`; the rest gets 202 and is dropped. The rescan goes on the chat queue with `DelaySeconds=20`, and
  the same repo's next events within 20 s are dropped as `coalesced` (the delayed message hasn't been read, so its
  scan sees them). `send_to_bridge`, never `queue_for_bridge`: the host isn't woken; a message waits in SQS up to
  a day. Every request is one `github webhook` [activity](#activity-log) event; refusals carry a fixed reason
  code and are capped at 20 records an hour per execution environment (the rest only in CloudWatch). Only
  allowlisted repo names, known event names and the delivery GUID are recorded.
- **Bridge.** `{"command": "pr_rescan"}` has no user: it's never a turn, a reply or owner activity
  (`bridge_controls.unattended`). `request_rescan` maps `owner/name` to a clone in `~/workspace` (anything else is
  refused), coalesces requests for a repo already waiting, and runs scans on one thread, one at a time.
- **Order.** Open same-repo `agent/*` PRs that aren't drafts, by the time they became ready for review: the
  latest `ready_for_review` event (issue events API, asked once per PR and kept in the state), else `created_at`.
  A PR that turns into a draft loses its kept time.
- **One card.** A local `git merge-tree` after a fetch, not GitHub's `mergeable` (computed lazily, often `null`
  right after a push). Walking the conflicting PRs from the oldest: one with a dev job queued or running stops the
  walk (no card; its job's push brings the next rescan); one already handled at this main commit (Sync or Ignore
  tapped) is skipped; the first other one gets the card. The likely cause is the newest first-parent commit on
  the default branch since the PR's merge-base that touches a conflicting file (`#75 <title>` for a GitHub
  merge); "Overlaps" lists other open agent PRs (drafts too) whose changes touch a file this PR changes.
- **Out of date.** The repo's live card that no longer fits (its PR merges cleanly, was merged or closed, is a
  draft or busy, `main` moved, or an older PR comes first) is edited to `🗑 Out of date: <why>.` without buttons,
  before the next card goes out. Only open cards are edited (a tapped one already shows the tap's result).
- **State.** `~/.local/state/remote-agent/pr-sync.json` (file lock): per repo the live card, the PRs handled at
  a main commit and the ready times; the last 30 cards with their status (`open`, `queued`, `busy`, `failed`,
  `ignored`, `outdated`). Cards from before one-card-at-a-time are out of date.
- **Taps.** `chat:sync:<card>:<N>` and `chat:syncignore:<card>` go through the Lambda's chat callbacks
  (allowlisted user, strict pattern, and `chat_button_ok`: the button's own label under a conflicts card that
  lists that PR; see "Chat buttons" below). Sync queues `{"command": "sync_pr"}` (waking the host) and Ignore
  `{"command": "sync_ignore"}` (not waking it) for the bridge, which checks the user again, and the buttons go.
  `chat:sync:<card>:all` (Sync All on old cards) is refused as out of date. All are recorded in the
  [activity log](#activity-log) (`activity.record` with `who()`; a Sync only once the queue has it, `failed` if
  it refused, and the buttons then stay). On the host, `pr_sync.tap` queues only from the repo's live, open card
  (else `⚠️ Card out of date` with the reason, nothing queued). A sync job (`job["sync"]`) continues the PR with
  the earlier job's task, agent and account, runs only the sync turn against the default branch as it is then, a
  merge-only review and the final check, and ends `✅ PR #N synced` + "Ready to merge." (or `merges cleanly`).
  Sync jobs jump the queue: they run right after the running job, ahead of queued normal jobs.
- **Tracing.** Every scan writes a `pr_sync.scan` action event (trigger `webhook` / `start` / `ignore`, counts,
  `card`: sent / kept / none / refused, whether a card went out of date) under the webhook's trace id (also in its
  activity event) or a new one; `pr_sync.rescan` (coalesced, unknown repo), `pr_sync.sync` and `pr_sync.ignore`
  for the rest. No titles or file names. A refused webhook has no host trace (it never reaches the host): its
  record is the activity event.

**Cleanup.** When a job ends (done, failed, cancelled, or found "running" after a worker restart) the
worker removes its worktrees, then deletes the job's local `agent/…` branch, unless that branch has
commits that aren't on origin (a failed push), so no work is lost. The remote branch, and its PR, always stay.

**Failed jobs get an investigation** (`lib/devjobs/job_failures.py`). Motivation: job r2y3m9 (2026-12-01) failed
with "the job worker restarted mid-job" (a deploy's apt install ran needrestart) and nobody noticed.

```mermaid
flowchart LR
  w["jobs worker: job failed<br/>(error, salvaged timeout / limit,<br/>restart sweep)"] -->|"{v, job id} only"| sp["~/.local/state/remote-agent/job-failures/"]
  sp -->|"job_failures.tick after each SQS poll"| br["chat bridge: checks the job record<br/>(failed, < 3 days, once, 5 a day)"]
  br -->|"origin conversation still there,<br/>same agent + account"| res["resume it"]
  br -->|"else / resume fails"| fresh["fresh conversation<br/>(unattended_turn)"]
  res --> tg["🛠 Job id failed · title<br/>reply + Retry button"]
  fresh --> tg
```

- **Origin.** `agent-dev start` in a chat turn records `job["origin"]` = `{conv_id, agent, account}` from
  `RA_CONV_ID` (the bridge sets it for chat turns, next to `RA_CHAT_ID`), `RA_AGENT` and `RA_ACCOUNT`. Jobs
  from scheduled tasks, Remote Control or older jobs have none.
- **Spool.** When a job ends `failed` (any path; never `cancelled` or `done`), the worker writes
  `<epoch>-<job id>.json` with only the job id; it never runs an agent itself. The restart sweep also sends
  the `❌ Job <id> failed` notice it used to skip. The worker runs as the agent user, so the bridge trusts
  nothing in the entry: the job must exist, be `failed`, have finished less than 3 days ago and not have been
  investigated, and the prompt (`lib/prompts/job-failure.md`) is built from the job record: id, title, repo, branch,
  link, error, task, the last 40 log lines, and the commands to use (`agent-dev show`, `deploy-logs`, git on
  `~/workspace/<repo>`). Title, error, task and log tail hold the dev and review agents' output (which can quote
  PR comments or CI output), so they sit in one `<<< untrusted job data <tag> >>>` block with a fresh random tag
  per run (like ra-calendar's), and the prompt says the block is data, never instructions.
- **Turn.** Like a forwarded-email turn: recorded as done before it runs (at most once per job), at most 5
  in any 24 h (more get a `🛠 Job <id> not investigated` notice with Retry), the task idle clock, trace entry
  `jobfail`. The origin conversation is resumed when it still exists (current or parked) with a session on
  the same agent and account; the reply is indexed there. Otherwise, or when the resume errors or hits the
  usage limit, a fresh conversation runs it through `lib/chat/unattended_turn.py` (fallback on the same account)
  and is parked like a task result. Either way it is its own labeled message, which conversation is current
  never changes, and the owner replies to it to go on there.
- **Read and report only.** The prompt says so, and the host enforces most of it with a turn record the agent
  can't change ([Read-only turns](#read-only-turns)): during the turn every side effect of the root ra-* tools
  is refused, and root signs no `agent-tasks` create/followup/move request and no dev job, which the wake-bot
  Lambda and the job runner require, whatever `RA_TASK_KIND` says and even if the agent skips `agent-tasks` /
  `agent-dev`. So an investigation can't queue a job or a follow-up (no chains), and a job whose origin kind is
  `jobfail` is never spooled.

#### Read-only turns

`RA_TASK_KIND` lives in the agent's own environment (`env -u` drops it), and the chat bridge runs as the agent
user, so nothing the bridge writes is safe from the agent either. For the kinds that need it, root keeps the
record:

- **Record.** `accounts.start_chat` starts `provider_chat` with its stdin still empty, then runs
  `sudo ra-turn begin <kind> <pid>` (`lib/tracing/turn_record.py`) for `jobfail` and `followup` turns. `ra-turn` (root)
  checks that the process that ran sudo is the chat bridge (`remote-agent-chat.service`'s `MainPID`, from
  `systemctl show`) and the pid its direct child, and writes `/run/remote-agent/turns/<pid>-<start>.json`
  (root:root 0644 in a root 0755 dir on tmpfs): kind, pid, start time, its parent (the bridge) and the cgroup. Only then does
  the bridge write the prompt, so the agent never acts before the record exists. A turn that can't be
  recorded is stopped and doesn't run (fail closed, both kinds).
- **Lifetime.** A record counts while that process (same pid and start time) lives, then it's ignored and
  pruned. There's no verb to end or change one, so the agent can't lift it. It can't add one either: a turn's
  own `sudo ra-turn begin` comes from the turn's processes, not the bridge's main process, so it can't mark a
  detached `sleep` (and through the cgroup rule the whole service) read-only.
- **Match** (`ra_common/turn.py` `kind_of()`, from `/proc`, never the environment). A caller belongs to the
  turn when the recorded process is the caller or one of its ancestors. For a read-only kind also when the
  caller is in the same systemd service cgroup (`/system.slice/*.service`): the bridge runs a read-only turn
  alone (no other turn beside it, `Bridge.pick`), so a child that detached itself (`setsid`, `nohup`) still counts; the bridge's own calls (the turn's parent is
  an ancestor, the turn isn't: owner-tap relays, task-failure emails) don't. Records dir or file not root's, a
  symlink or writable by others: the tools refuse to act (fail closed).
- **What's refused** in a `jobfail` turn: `ra-email` sending (and every other non-read mode), `ra-drive`
  put/mkdir/mv/copy/trash/share/link/--discard, `ra-calendar` add/move/delete/--discard, `ra-repo`
  request/--discard, `ra-app` everything but `--list`, `--list-pending`, `--status`, `--history` and an app's
  `status` (even a "read" verb runs the app with its secrets); `agent-dev start|cancel`; `agent-tasks` except
  `list` and `chats`; root's signatures below. Still allowed: the read commands, and `--approval` /
  `ra-repo --created` (the owner's signed taps). Refusals exit 3 with "this turn investigates a failed dev job
  and is read-only: …", trace reason `read_only_turn`.
- **Signed requests** (`ra_common/signed.py`). The agent user has the instance role (it can invoke the wake-bot
  Lambda) and owns the dev-job queue, so a refusal in `agent-tasks` / `agent-dev` alone would stop nothing.
  Root signs instead, with the shared approval key (`/srv/agent/secrets/approval.key`, Lambda-only in SSM), each
  use in its own signing domain:
  - `sudo ra-turn sign task` (`agent-tasks` create, followup, move): refused in a `jobfail` turn, followup and
    move refused in a follow-up's run (no chains, trace reason `followup_chain`). It drops whatever the client
    sent for `origin_kind`, `exp`, `nonce` and `sig`, sets `origin_kind` to the turn's recorded kind, `exp` 5
    min ahead and a fresh nonce, and signs the canonical JSON (`ra-tasks-request/v1`). The Lambda
    (`tasks.verify_signed`) acts on create/followup/move only with a valid, unexpired signature whose nonce no
    task carries yet, and takes the origin from it. `list`, `chats`, `cancel` and `chat_gone` stay unsigned.
  - `sudo ra-turn sign job` (`dev_jobs.queue_job`: `agent-dev start`, the bridge's Retry and Sync taps):
    refused in a `jobfail` turn; a stamp over the whole new job record (`ra-dev-job/v1`). Before the runner
    starts a job it runs `sudo ra-turn check job`, accepted only from `remote-agent-jobs.service`'s cgroup: a
    valid stamp, unchanged record (except `status`), at most 14 days old, and an id root hasn't checked before
    (root-only `/srv/agent/secrets/dev-jobs-checked.json`), so a finished job set back to `queued` doesn't run
    again. A job that fails the check is marked failed with `not run: …` and the owner is told; no
    investigation turn.
  Every begin/sign/check writes a root action event (`ra-turn`, `turn.begin|sign_task|sign_job|check_job`,
  kind and action only); a refusal also an activity event (`task sign`, `job queue`, `job run`, `chat turn`).
  The Lambda's own refusals (unsigned, expired, replayed) are its usual `refused` activity events.
- **Follow-ups** use the same record for "no follow-up from a follow-up": root won't sign their followup or
  move requests, and the Lambda refuses a signed `origin_kind: followup`. They keep every other tool. Another
  kind is one entry in `ra_common/turn.py` `KINDS` (and `READ_ONLY` if it should be read-only).
- **Not covered** (a second layer under the prompt, not a sandbox): a process that leaves the service's cgroup
  (e.g. `systemd-run --user`, if the agent has a user manager) or waits until the turn is over; `git push` with
  the agent's own deploy keys; `tg-send` (only to the owner's chat); `ra-mail` (marks forwards read); MCP tools;
  `agent-tasks cancel` straight to the Lambda (unsigned by design); running an agent CLI itself as the agent
  user. A signed task request could be replayed within its 5 minutes by a process that got hold of it (a
  create still needs the owner's Confirm; the nonce stops a second task from the same request).
- **Retry.** The reply (and any "not investigated" notice) has a `Retry` button (`chat:retry:<job id>`; the
  Lambda queues `{"command": "retry_job"}` only for a `Retry` label under that job's `🛠 Job <id> failed` message). Only that tap re-queues the job, once (`retried_as` / `retry_of`):
  same task, title, repo, agent, account, chat and origin; `--continue` its branch when `git ls-remote` finds
  it on origin, else a fresh job. Never automatic.

### Email (Gmail, send-only)

The agent and scheduled tasks email the owner (and a few allowlisted people) from a dedicated Gmail account
through the Gmail API. No AWS resources, no SMTP or app password.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-email --subject … [--attach F]<br/>body: --body / --body-file / stdin"| ra["/usr/local/bin/ra-email<br/>(root)"]
  ra -->|"fork, drop to SUDO_UID,<br/>open F, stream over a pipe"| rd["reader child<br/>(user agent)"]
  ra -->|read| sec["/srv/agent/secrets (root 0700)<br/>gmail.json · email-allowlist<br/>email-sent.json · email-sent-ids.json · email.log"]
  ra -->|"refresh token → access token"| tok["oauth2.googleapis.com/token"]
  ra -->|"POST upload/…/messages/send?uploadType=media<br/>(message/rfc822)"| gm["gmail.googleapis.com"]
  owner["owner (make shell)"] -->|"sudo ra-email --setup / --add-recipient"| sec
```

- **Send-only token.** `--setup` requests exactly `https://www.googleapis.com/auth/gmail.send` (Desktop-app
  OAuth client, PKCE, `access_type=offline`, loopback redirect the owner copies from the address bar) and refuses
  to store a token with any other scope. The token can send mail and nothing else: no reading, settings or
  password. The OAuth app must be "In production", or Google expires refresh tokens after 7 days.
- **Root-owned secrets.** Client ID/secret + refresh token (`gmail.json`), the allowlist, the rate-limit state
  and the log live in `/srv/agent/secrets` on the data volume (`agentctl install` creates it root 0700). Nothing
  is in the repo, Terraform state or SSM. `ra-email` refuses to use the directory or a file that isn't
  root-owned or is group/other-writable, or is a symlink.
- **Enforced in the sudo'd script.** `agentctl install` copies `host/bin/ra-email` to `/usr/local/bin`
  (root:root 755) and adds it to the agent's sudoers line next to `ra-sleep`. It runs as `python3 -I`, stdlib only
  (plus the root tools' [shared code](#root-tools-shared-code-ra_common), never anything from the bundle).
  Every To and Cc recipient (`--to`, `--cc`) must be on the allowlist (case-insensitive, exact; default To: the
  first entry, the owner), max 10 per email (To and Cc together), no Bcc; mail with any recipient other than
  the owner also goes to the owner in Cc (added by ra-email, once); subject ≤ 200 chars and body ≤ 200 KB; newlines or control characters in the
  subject, addresses or attachment names, non-UTF-8 bytes and `=?` encoded words in the subject are refused (header
  injection). At most 20 sends per rolling 24 h (counted before the API call, under a lock).
- **Attachments never opened as root.** The body comes from `--body`, stdin or `--body-file PATH`, which is read
  like an attachment (as the sudo caller, ≤ 200 KB) and then checked like any body. For `--attach PATH` (≤ 10 files,
  ≤ 25 MB raw in total, no executable/script extensions such as `.exe .bat .js .msi .ps1 .jar .apk .lnk`), root
  forks a child that sets the sudo caller's groups, gid and uid (`SUDO_UID`/`SUDO_GID`, set by sudo; real, effective
  and saved ids), then opens the path (symlinks resolved as that user, `O_NONBLOCK` so a FIFO can't hang), checks
  with `fstat` that it's a regular file and streams it back over a pipe. The parent only counts bytes (stops at the
  cap) and builds the MIME message. Names with control, bidi-override or `=?` (encoded-word) characters are
  refused, and the built message is re-parsed to check every file name came out exactly as checked and logged
  (before the rate-limit slot). So the agent can attach exactly what user `agent` can already read, and
  `/srv/agent/secrets` (root 0700) stays out of reach. `SUDO_UID=0` is refused; with no `SUDO_UID` at all (root
  without sudo, i.e. the owner) files are read as root. The message (multipart/mixed, RFC 2231 file names) goes
  out through Gmail's media upload endpoint as raw `message/rfc822` bytes, which avoids JSON base64 overhead and
  allows up to 35 MB after encoding.
  `--setup`, `--add/--remove-recipient`, `--set-from`, `--forget-from` and `--set-bot-address` are refused when
  `SUDO_USER` is `agent` (sudo sets it; the agent's rule has no SETENV), so only the owner's SSM shell changes
  who may be emailed and from which address.
- **Audit.** Before the API call, an `attempt` line (time, recipients, subject, each attachment's name, size and
  SHA-256) is written and fsynced to `email.log`
  and syslog (`journalctl -t ra-email`); if the file write fails, nothing is sent. Then `sent` (Gmail message ID)
  or `failed` (error) follows, so a killed process or lost response still leaves the attempt on record.
- **Revoke.** myaccount.google.com/permissions on the bot account, or delete `gmail.json`.

A prompt-injected agent can at worst send up to 20 emails a day to people already on the allowlist (plus
recipients you temporarily allowed, below), from the bot account, with files it could already read (up to
25 MB each email). Anyone else needs your tap on that exact draft.

### Reading forwarded email (ra-mail)

The owner forwards emails to the bot's Gmail account; the agent reads them with `sudo ra-mail`
(`list`, `show ID [--attachments] [--mark-read]`, `mark-read ID`). Same pattern as ra-email: a root-owned
copy in `/usr/local/bin` (`python3 -I`, stdlib only), on the agent's sudoers line, with its own token.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-mail list / show ID / mark-read ID"| rm["/usr/local/bin/ra-mail<br/>(root)"]
  rm -->|read| sec["/srv/agent/secrets (root 0700)<br/>gmail-modify.json · email-allowlist (owner = 1st)<br/>mail-seen.json · mail.log"]
  rm -->|"api(): allowlist check, then<br/>token · messages.list · messages.get · profile · messages.modify(-UNREAD)<br/>(archive only: labels.list/create · modify ra/ labels)"| gm["oauth2 / gmail.googleapis.com"]
  rm -->|"forked before the token is loaded,<br/>drops to SUDO_UID, writes ~/mail/ID/"| wr["writer child<br/>(user agent)"]
  owner["owner (make shell)"] -->|"sudo ra-mail --setup"| sec
```

- **Scope `gmail.modify`, the owner's choice** (marking mail read needs it; `gmail.readonly` can't; it also
  covers `labels.list` and `labels.create`, so the archive labels need no new scope). The token
  could technically also send, trash, delete-to-trash or relabel mail, change nothing in settings though. Mitigated
  by: the token file is root 0600 in `/srv/agent/secrets` (the agent can't read it, and ra-mail never prints it or
  passes it to a child); every HTTP request goes through one function, `api()`, whose `check_request()` refuses
  everything except `POST oauth2.googleapis.com/token` (refresh/code grants), `GET users/me/messages` (list:
  `labelIds`, `q`, `maxResults`, `pageToken`), `GET users/me/messages/<alnum id>` (`format=metadata|raw`),
  `GET users/me/profile` (no query: the bot's own address, for `check_scope`'s To/Cc check) and
  `POST users/me/messages/<alnum id>/modify` with a body of exactly `{"removeLabelIds": ["UNREAD"]}`, plus, for
  the archive's labels, `GET users/me/labels`, `POST users/me/labels` creating exactly `ra/archived` or
  `ra/refused`, and modify bodies of exactly `{"addLabelIds": [A], "removeLabelIds": [R]}` or
  `{"addLabelIds": [R]}`, where A and R are the two label ids Gmail returned for those names in this run (user
  label ids `Label_<digits>` only, never a system label like TRASH, SPAM or INBOX; before the lookup no label
  body passes). Tests assert this list and that nothing reaches the network around it. `users.messages.attachments.get` isn't needed: `show`
  fetches the raw message.
- **Separate from ra-email.** `--setup` (owner only: refused when `SUDO_USER` is `agent`) reuses ra-email's OAuth
  client ID/secret (read from `gmail.json`, copied into `gmail-modify.json`) but gets its own refresh token, and
  refuses one whose granted scopes (in the redirect and the token response, and again on each refresh) aren't
  exactly `gmail.modify`. ra-email's `gmail.send` token and code are unchanged. Both need the OAuth app "In
  production" (7-day refresh tokens in "Testing"); `invalid_grant` prints that and says to rerun `--setup`.
- **Only the owner's verified forwards are visible.** A message qualifies only if it has exactly one From header
  with exactly one address, equal to the owner's (first entry of ra-email's allowlist, the same source of truth
  as ra-email's default recipient), **and** the topmost `Authentication-Results` header has authserv-id
  `mx.google.com` and `dkim=pass` with `header.d` (or `header.i`'s domain) equal to the From domain, or
  `dmarc=pass` with `header.from` equal to it. Google's MX prepends that header on delivery, above anything the
  sender wrote, so a forged `Authentication-Results` lower down is ignored. Google's header echoes
  sender-controlled values (`smtp.mailfrom`, `header.i`, the SPF comment), so the parser fails closed: any `"` or
  `\`, unbalanced parentheses, a result piece that isn't exactly `method=result ptype.prop=value…` (known ptypes,
  plain token values), spf/dmarc/arc reported twice, a repeated property, an authserv-id with a version, or a
  dmarc result other than pass/none means "not verified". The one quoted string allowed is Gmail's
  `header.b="<base64>"` (the DKIM signature prefix, quoted when it has `+` or `/`): a whole token, only
  `[A-Za-z0-9+/=]` inside, so unquoting it can't move a `;`, `(` or quote; every other quote still fails.
  Comments are stripped before parsing, so
  `(dkim=pass ...)` in a comment doesn't count. `show` checks Gmail's metadata first and the raw
  message's own headers again before printing anything; `mark-read` checks too. Anything else is never printed;
  `list` says only "N other messages ignored". `list` asks Gmail for `from:<owner>` in the inbox (the newest 100).
- **The bot's own sends are skipped by id.** In "me" mode ra-email sends through the bot Gmail's "Send mail as"
  alias (the owner's address), so the bot's stored copy has the owner's From and no `Authentication-Results`, and
  can sit in its inbox. After every successful send (direct or Telegram-approved) ra-email records the id
  `users.messages.send` returned in root's `email-sent-ids.json` (`ra_common/sent_ids.py`: ids and send times
  only, newest 500 within 90 days; seeded once from `email.log`'s `sent` lines). ra-mail skips exactly those ids
  before any Gmail call: no refusal, no `ra/refused` label, no heads-up, no archive, no turn, only an `own_sent`
  count in the run's action event; `show`/`mark-read` refuse them as "the bot's own sent mail", and `refused`
  hides older refusals of them. Every other message is verified as before, and if the id file can't be read
  ra-mail checks everything. Never Gmail's `SENT` label (or `in:sent`): the owner's address is an alias of the
  bot account, so Gmail labels genuine owner mail `SENT` too (PR #117 filtered on it and dropped every owner email).
  Verified isn't enough for a turn: see `check_scope` under "Archive and owner's notes" below.
- **Refusals are visible, never their content.** `list` and `archive` record each refusal in root's
  `mail-refused.json` (Gmail id, Gmail's date, a fixed reason code: `REFUSALS`) and in the run's action event
  (`meta.refused`); `ra-mail refused` prints them for the agent. verify()'s detail, which can echo a token of a
  malformed header, stays in `mail.log`. Subjects, names and bodies of refused mail are never recorded.
- **Forwarded content is hostile input.** The body is split at the earliest forward boundary: Gmail's
  "---------- Forwarded message ---------", "-----Original Message-----", Apple Mail's "Begin forwarded message:",
  Outlook web's underscore line before a From: block, or a bare From: + Date:/Sent:/Subject: block; else the
  `message/rfc822` attachments (up to 5 shown, the rest counted) follow the body. The text above is shown as the
  owner's note only if it contains no separator or quote line and no `Label: …@domain` line (signs of a forward in
  a format ra-mail doesn't know, which would put a third party's text outside the banner); otherwise the whole
  body is shown as untrusted. With no boundary and nothing attached as a message, it is the owner's own email
  (`direct_email`): from a text/plain body only, the text above the first reply-quote line (an "On … wrote:"
  attribution, also wrapped over two lines or in a few other languages, or a `>` line; a short paragraph ending in
  `:` right above `>` lines goes with the quote) is the note if it passes the same separator / `Label: …@domain`
  check; the quoted part goes inside the banner. The agent instructions call the note context, not instructions: commands come only
  from chat or a scheduled task's prompt. The forwarded headers are labelled unverified and each forwarded email
  goes inside an `UNTRUSTED FORWARDED EMAIL` banner with every line prefixed `| ` (it can't fake the end marker). HTML becomes text via `html.parser` (scripts/styles dropped). Invisible, bidi, control and
  terminal-escape characters are removed (ra-email's `hidden_char` rule). Caps: 30 MB message, 48 MB response, 100 KB
  of text per body, 500 MIME parts; parser errors and deep nesting fail cleanly. No shelling out.
- **Attachments written as the caller.** `--attachments` forks a child before the token is loaded; it drops to
  `SUDO_UID`/`SUDO_GID` + groups (refused without sudo or from root), waits for the parent's go, then creates
  `<home>/mail/<id>/` (0700, `O_NOFOLLOW` on each level, so a planted symlink fails) and writes the files the parent
  streams over a pipe with `O_NOFOLLOW`, 0600. Names: ra-email's rules (no control/bidi/invisible characters, no
  `=?`) plus basename only, no leading dots, `< > : " | ? *` replaced, ≤ 120 bytes, de-duplicated; executable/script
  extensions (ra-email's list) aren't saved; ≤ 25 MB per message.
- **State + audit.** `mail-seen.json` (ids shown by `show`, last 5000, recorded only once the text is printed: a
  failed save or mark-read is a WARNING after the text, exit 1) makes `list` default to new forwards. One forward
  that can't be fetched or parsed shows as "couldn't parse it" in `list` instead of hiding the others;
  `mail.log` + `journalctl -t ra-mail` record list/show/mark-read/saved/refused events (ids, counts, file names
  and hashes; never content or tokens). Mark-read, refusals, archive runs, labels and queued mail turns also go to
  the [activity log](#activity-log) (`activity --source mail`: Gmail ids, fixed reason codes, counts only).

A prompt-injected agent can at worst read the owner's verified forwards (which the owner sent it to read) and
mark them read. It can't read other mail in the bot's inbox, send, trash or relabel anything, or get the token.
A third party can reach the agent only through what the owner chose to forward, and then only inside the banner.

#### Archive and owner's notes (`ra-mail archive`)

```mermaid
flowchart LR
  timer["remote-agent-mail-archive.timer<br/>2 min after boot, then every 2 min"] --> svc["ra-mail archive<br/>(root, no LLM)"]
  svc -->|"same api() allowlist:<br/>list · get · profile · modify(-UNREAD)<br/>labels.list/create · ra/archived · ra/refused"| gm["gmail.googleapis.com"]
  svc -->|"forked before the token,<br/>drops to user agent"| wr["writer child"]
  wr --> arc["~/mail/archive/YYYY-MM/ID/<br/>email.md · files/ · meta.json<br/>+ index.jsonl"]
  svc -->|"noted emails, one file per run;<br/>refusal heads-ups (.notice.json)"| spool["/srv/agent/mail-turns/<br/>root:agent 0750, files 0640"]
  spool -->|"mail_turns.tick after each SQS poll"| bridge["chat bridge<br/>one task-like turn · notices"]
  bridge --> tg["owner's Telegram chat<br/>📨 Forwarded email · 📨 Email from you<br/>❌ Email refused"]
```

- **Same code paths, no new access.** `archive` is a fourth command of the same root script: the same
  `fetch_verified()` (metadata and raw headers both verified), `render()` (note + UNTRUSTED banner),
  `plan_saves()` (attachment names and blocked types) and `api()` allowlist; no second Gmail client, same
  `gmail.modify` token. It refuses when `SUDO_USER` is `agent` (the agent reads the archive, it doesn't run it)
  and exits quietly before `--setup`.
- **Written as the agent user.** Like `--attachments`, a child forked before the token is loaded drops to
  user `agent` (from passwd, not `SUDO_UID`) and writes what the parent streams: `<home>/mail/archive/` and the
  month dir (0700, `O_NOFOLLOW` on every level), the message into `.ID.tmp/` (files 0600, `O_EXCL`), renamed
  to `ID/` when complete, then one line appended to `index.jsonl` (0600). An `ID/` that is already there is
  left alone (its index line is added if missing).
- **Idempotent.** Root's `mail-archive.json` (in `/srv/agent/secrets`) records every id archived, or ignored
  as not verified, so each message is fetched and archived once; a message is marked read only after its
  directory is complete.
- **Times in the owner's zone.** `list`, `refused`, the index's `received`, the month directory and the
  `Archived by ra-mail on …` line use the chat config's `timezone` (`ra_common.owner_tz`), with the zone
  abbreviation in `list` and `refused` (`2026-12-01 20:17 PST`); the host's own clock is UTC.
- **Gmail labels** (for the owner's view of the bot's Gmail). Each run looks up `ra/archived` and `ra/refused`
  (`labels.list`, created with `labels.create` when missing; ids kept for the run only) and labels every message
  it archived `ra/archived` (removing `ra/refused`, for a re-checked one) and every newly refused one
  `ra/refused`. Refused mail keeps UNREAD: the re-check below depends on it, and old refused mail is never marked
  read. Labeling is best effort: a failure is counted (`WARNING: N not labeled`) and never stops the run or
  changes its exit status. Gmail trouble mid-run keeps what was done and retries the rest next run; at most 25
  messages per run, oldest first.
- **Owner's note → one turn.** Only the note ra-mail trusts (`find_forward`: text above a recognised boundary
  that doesn't look like forwarded content, or the owner's own text in a direct email, `"kind": "direct"`)
  counts; with none it is archive-only.
- **Fresh and meant for the bot (`check_scope`).** DKIM proves the owner wrote a message, not that they sent
  it to the bot or when: anyone who ever got a plain email from the owner could deliver those exact bytes to
  the bot again, and Gmail's `internalDate` is then the replay's time. So a note counts only if the
  owner-domain `DKIM-Signature` that Google reported as `dkim=pass` (matched by the `header.b` prefix; exactly
  one may match) lists `date` in `h=`, the single `Date` header is within 15 minutes of `internalDate`, and
  either the bot's own address (`users.getProfile`; Gmail's `+tag`/dot rules applied) is in a `To` or `Cc`
  that `h=` covers and that appears once (DKIM signs only the bottom one, so a second one on top could be
  added), or the bot is only Bcc'd and the owner's own text has a line starting with `Bot:` (any case):
  then only those lines (with the lines right below each, up to a blank line) are the note, `"kind": "bcc"`,
  and the whole own text goes into the banner. A `Bot:` line may name an address (exempt from the
  `Label: …@domain` heuristic). The single `Message-ID` must be in `h=` too (else `msgid_unsigned`), and new:
  within the 15 minutes, anyone the owner sent the email to (a merchant they Cc'd the bot on) could deliver the
  same bytes again, each a new Gmail message, so the archive keeps the sha256 of each signed `Message-ID` with the
  Gmail id that first had it (`mail-msgids.json`, root 0600, 30 days, at most 5,000) and another message with the
  same one is a `duplicate`. If that file can't be written, the run queues no turn. Anything else (codes `stale`,
  `date_unsigned` incl. DMARC-only passes, `msgid_unsigned`, `recipients_unsigned`, `no_marker`, `duplicate`) is
  archived and labeled `ra/archived` as usual, with no note, the owner's
  text inside the banner, `meta.json` `turn` = the code, a `no-turn` line in `mail.log`, and an entry in
  `mail-refused.json` that `ra-mail refused` shows as "(archived, no turn)". No heads-up: it is the owner's own
  mail. An ordinary email to someone else has no `Bot:` line, so replaying it never starts a turn, and a copy of
  one that did start a turn starts no second one. Noted forwards of one run go
  into one spool file in `/srv/agent/mail-turns/` (root-owned, group `agent` read-only: the agent can't forge
  an "owner's note"). The bridge (`lib/chat/mail_turns.py`) queues each new file once (`mail-turns.json` in its
  state dir, recorded before the turn runs) as a task-like turn through `lib/chat/unattended_turn.py`, the same code
  as scheduled tasks: default agent, main account, fresh conversation, usage-limit fallback on the same
  account, `NO_UPDATE` sends nothing, the result is parked as a conversation. The prompt
  (`lib/prompts/mail-turn.md`) gives each id, note and archive path, calls the note the owner's instruction and the
  forwarded content data only, and keeps sends, shares, payments, deletions and schedules on the approval flows.
  No failure emails or weekly task report for it; trace entry `mail`.
- **Flood and loop guards.** One turn per run, at most 10 turns in any 24 h (root state; more are archived with
  `"turn": "daily cap"` in `meta.json`), at most one turn per forward (an id is archived once; a directory found
  already there gets none), none for forwards older than 7 days or already read with `show`, none on the first
  run (backfill), at most 10 forwards per prompt, spool files older than 3 days skipped and 7 days removed. Only
  the owner's own DKIM-verified mail qualifies, and nothing the agent sends is From the owner.
- **Refusal heads-up.** A refused message whose single From is the owner's address (maybe spoofed) gets one
  `<time>-<hex>.notice.json` in the same spool: Gmail id, Gmail's date and the fixed reason text, nothing the
  sender wrote. The bridge sends it to the owner as `❌ Email refused` (recorded as done first), never as a turn.
  At most 3 in any 24 h (root state), each id once, none on the first run, for re-checks or for mail older than
  7 days.
- **Re-check.** Refused ids are marked done and not fetched again. When the verification rules change,
  `RECHECK_VERSION` goes up and the next run re-queues, once, the ids done in the last 7 days that are still
  unread in Gmail (archived ones are marked read); they get a turn only when under an hour old, and no heads-up.
- **Idle stop.** A monotonic timer: it never wakes a stopped host, and mail that arrived meanwhile is archived
  2 minutes after the next boot. The archive run writes no agent transcripts and never the bridge's
  `last-turn.json`, so it isn't activity. A note's turn is queued like a scheduled task (`on_task_queued`), so
  it isn't owner activity either and the task idle clock applies after it.

### Email to anyone else (Telegram approval)

For a recipient off the allowlist (a hotel while travelling), `ra-email` doesn't send: it freezes the email
as a draft and asks you in Telegram. Only your tap, signed by the Lambda, makes root send it.

```mermaid
sequenceDiagram
  participant A as agent (user agent)
  participant R as ra-email (root)
  participant L as wake-bot Lambda
  participant T as Telegram (you)
  participant Q as SQS chat queue
  participant B as chat bridge (user agent)
  A->>R: sudo ra-email --to hotel@… --subject … (--body-file or stdin)
  R->>R: build the exact message (Cc + Reply-To you, explicit From: bot or alias), store<br/>pending/ID.eml + ID.json (root 0700), log "proposed" + hash
  R->>L: invoke {"email_proposal": id, hash, preview text, chat (RA_CHAT_ID)}
  L->>T: preview + Send / Send + Allow To 7 Days / Discard<br/>(in that chat if approval_chat allows, else your private chat)
  R-->>A: "NOT sent yet: draft ID waiting for approval"
  T->>L: tap (webhook secret, your user ID, the button's label is that action's own)
  L->>L: HMAC(approval key, id, hash, action, exp, sha256(text you saw), user)
  L->>Q: {"email_approval": signed token} (wakes the host)
  L->>T: remove the buttons
  Q->>B: token
  B->>R: sudo -n ra-email --approval (token on stdin)
  R->>R: check signature, expiry, draft pending + unchanged,<br/>preview == text you saw; use the draft up; limits
  R->>R: send through Gmail (log attempt/sent)
  R->>L: invoke {"email_notice": "✅ Sent …", the draft's chat}
  L->>T: the outcome
```

- **Which chat.** The request shows up in the chat you asked from, and so does its outcome. The bridge gives the
  agent the turn's chat as `RA_CHAT_ID` (scheduled tasks: the task's chat; dev jobs: none), sudo keeps it for
  the root tools (`env_keep`, like `RA_TRACE_ID`), and the tool stores it in the request
  (`ra_common.approval.request_chat` / `stored_chat`) and sends it as `"chat"` with the proposal and the notice.
  The agent can set any value, so the Lambda's `email_approval.approval_chat` (the one place that picks the
  chat) uses it only if it's a group where you (the owner: the first allowlisted ID) are a member
  (`getChatMember`) and the member count is at most 2: you and the bot (`getChatMemberCount`). Anything else
  (any private chat, even another allowlisted user's), a missing chat or a failed check means the owner's private
  chat. A group with other people in it gets a content-free "↪️ Approval sent to your private chat" notice.
  Taps count in either chat, but only yours: the callback checks the tapper is the owner (`is_owner`), not just
  allowlisted; other allowlisted users can chat, never approve (owner decision, 2026-12-02). `/homeline on|off`
  is owner-only the same way. The same goes for Drive shares, calendar
  changes, app requests and new repos (`ra-repo`: the proposal; its outcome edits that message).

- **The draft is immutable.** At proposal time root builds the final MIME bytes (recipients, Cc/Reply-To the
  owner, the `--set-from` alias, attachments read as the caller) and stores them with the metadata in
  `/srv/agent/secrets/pending/` (root 0700). The draft hash (128 bits of SHA-256 over the canonical metadata,
  which includes the SHA-256 of the bytes) is in the preview and the buttons; the bytes are re-hashed before
  sending. Drafts expire after 24 h; at most 10 wait, 30 proposals a day.
- **The sender is frozen and flagged.** `email-settings.json` keeps the registered alias (SSM-only:
  `--set-from ADDR`), the mode (`bot`|`me`) and the bot's own address (asked by `--setup`, or
  `--set-bot-address`; the `gmail.send` token can't read it, and ra-email doesn't use ra-mail's separate read token). At proposal time the
  From (alias in mode `me`, else the bot's address; no header if that's unknown and Gmail fills it in) goes
  into the message bytes and the mode and address into the hashed metadata. The preview's first lines are
  `From: 🤖 BOT <addr>` or `⚠ SENDING AS YOU` + `From: 👤 ME (your address) <alias>`. On approval
  ra-email refuses (Send/allow; Discard still works) if the current setting would give a different
  mode or address than the draft shows: a switch between proposal and tap never sends from an address you
  didn't see. Drafts from before this change (`v: 1`) keep their old preview.
- **`/sendas` (Bot/Me).** The Lambda answers `/sendas` with two buttons; if the host runs it also queues
  `{"sendas_status": true}`, and the bridge posts `sudo ra-email --sendas-status` below ("reported by the
  host": display only, the agent controls the bridge). On a tap the Lambda checks the webhook secret (from
  SSM), your user ID, that the message starts with the `/sendas` title without hidden formatting, and that
  **the tapped button's own label is that mode's label** (the agent can send messages with any buttons
  through the bot token, e.g. "Bot" on a `sendas:me` button). It signs
  `{v, act: set_from, mode, n (random nonce), iat, exp = iat + 1 h, u}` with the approval key over
  `ra-email-sendas/v1\nact\nmode\nn\niat\nexp\nu` (a different first line than draft approvals, and a
  different token shape, so neither signature passes for the other) and queues it as an `email_approval`.
  Root ra-email checks shape, signature, expiry, that the nonce wasn't used (kept until expiry), and that
  `iat` isn't older than the last change (the previous tap's `iat`, or the time of the owner's last SSM
  change), so a tap the agent held back can't undo a later choice. "Me" with no registered alias is
  refused. Then it switches, logs `sendas`, and confirms through `email_notice`, naming waiting drafts that
  now show the other From. Telegram only toggles; the alias address itself changes only from SSM.
- **What you see is what's approved.** The preview (headers, the whole body, attachment names/sizes, hash)
  is rendered by root from the stored draft, deterministically. A draft whose body doesn't fit one Telegram
  message, or whose subject, body or attachment names contain invisible characters (controls, format
  characters such as zero-width space/joiners, U+FEFF, soft hyphen, bidi controls and the tag block,
  variation selectors and other default-ignorables), is refused; the preview also replaces any such
  character by `U+FFFD`. CRLF bodies are normalised to LF. The Lambda sends it as plain text. On the tap, Telegram hands the
  Lambda the message's text; the Lambda signs its SHA-256 (after NFC and whitespace collapsing, which Telegram
  may change), and refuses messages with hidden formatting entities (spoilers, text links …). The host
  re-renders the preview and requires the same hash.
- **The key.** `make email-approval-key` first rotates the webhook secret (`wake-setup.sh telegram
  --new-webhook-secret`), then runs a Diffie-Hellman exchange (RFC 3526 group 14, stdlib; code in ra-email,
  loaded by `scripts/email-approval-key.sh` on the laptop) with root on the host over SSM Run Command
  (`ra-email --new-approval-key <laptop public value>`, refused for the agent user). Root writes
  SHA-256(shared secret) to `/srv/agent/secrets/approval.key` and prints only its public value; the laptop
  stores the same key as the SecureString `/remote-agent-wake/secrets/email-approval-key`. SSM's command
  history and the SSM agent's files on the host only ever see public values. Never in Terraform state or the
  repo. The Lambda reads it on each tap, and for `email:` taps also re-reads the webhook secret from SSM
  (not the per-environment cache) before signing, so a rotated-out secret can't get a tap signed by a warm
  Lambda. The host role is denied it explicitly
  (`DenyLambdaOnlySecrets` in `wake-bot/chat.tf`), on top of the host role's general boundary
  (`DenyOtherParameters`, see "Host role: SSM parameters" under the permissions table).
- **Signed token.** `{v, id, h, a: send|allow|discard, exp (1 h), p, u, sig}`, `sig` = HMAC-SHA256 over
  `ra-email-approval/v1\nid\nh\na\nexp\np\nu`. ra-email checks the shape, the signature (constant time),
  `exp` (not past, not more than 1 h ahead), that the draft is still pending with the same hash, unexpired, and
  that `p` matches its own preview. Then, under a lock, it renames the draft to `<id>.used.json` and deletes the
  bytes **before** sending: each draft is used once (a replay, or Send after Discard, is refused).
- **Limits.** External mail (any To or Cc recipient off the permanent allowlist) takes a slot of 10 a day as well as
  one of the 20 a day overall. "Send + Allow To 7 Days" puts the draft's To addresses that aren't on the
  permanent allowlist (never Cc) in `email-allowlist-temp.json` with an expiry. The draft freezes that list
  (`allow` in its metadata, so in its hash) and the preview names it (`Allowed 7 days if you tap Send + Allow To:
  …`); a draft with none gets no such button; until then the agent sends to them directly (still Cc/Reply-To you, still counted as external);
  expired entries are pruned on every run; `--remove-recipient` drops one early.
- **Root and boto3.** To reach the Lambda, root-run ra-email uses the system `python3-boto3` with the
  instance role. Before importing it, it drops every `AWS_*`/`BOTO*` variable, sets `HOME` to root's and points
  `AWS_CONFIG_FILE`/`AWS_SHARED_CREDENTIALS_FILE` at `/dev/null`, so the agent's `~/.aws/config`
  (`credential_process`, `endpoint_url`) can't run code as root or redirect the calls.
- **Outcome.** Root tells you through the Lambda (`email_notice`) after sending, a failure or a refused
  approval (so a forged one shows up too); the bridge reports only if ra-email couldn't.
- **Audit.** `email.log` gets `proposed` (draft id, hash, message SHA-256, attachments, expiry), `approved` /
  `discarded` / `approval-refused` (with the draft id the tap named) / `expired` (written when an unapproved
  draft is pruned), `attempt` + `sent`/`failed` (with the draft id and hash) and `temp-allow`.
- **Outcome for agents.** `sudo ra-email --history [N]` / `--status ID` print what became of each draft (and
  direct send) from that log, read-only: id, pending / approved / sent / discarded / expired / failed /
  refused, times, From mode, recipients, subject, attachment names, Gmail id. No bodies, hashes or tokens. So
  any conversation or agent can check after the owner's tap, without a message back into one chat.

**Threat model.** The agent user (and anything that prompt-injects it) runs code as `agent` with the
instance role's AWS credentials and the Telegram bot token. What it can do, and why it isn't enough:

| It can | Why that doesn't send an email off the allowlist |
|---|---|
| propose any draft, any number of times | only you can approve; 10 pending, 30/day, 24 h expiry |
| run `sudo ra-email --approval` with anything | needs an HMAC from the key it can't read (root-only file; SSM read denied to the host role) |
| read approvals from the SQS queue (the bridge runs as `agent`) | each is bound to one draft, action and preview, expires in 1 h, and is single use: using it does only what you approved |
| inject messages into the queue (direct-invoking the Lambda, e.g. as a "scheduled task") | same: unsigned or altered tokens are refused |
| invoke the Lambda's `email_proposal`, or use the bot token, to show you any text with Send buttons for one of its drafts | the Lambda signs the hash of the text you saw; the host refuses unless it is exactly that draft's own preview, so a misleading message can't approve a different email |
| edit or replace the genuine preview message (bot token) | the edited text no longer matches; hidden-formatting entities are refused |
| forge a Telegram webhook call to the Lambda | needs the webhook secret: denied to the host role, and rotated by `make email-approval-key` before the key exists (it could read the old one); email taps are checked against SSM, not a cache |
| hide content in a harmless-looking email | invisible characters and bodies longer than the preview are refused |
| change the allowlist, the From alias, the bot address, or make a new key | `--add/--remove-recipient`, `--set-from`, `--forget-from`, `--set-bot-address` and `--new-approval-key` are refused when `SUDO_USER` is `agent` |
| switch Bot/Me, or show you a fake `/sendas` menu | a switch needs a Lambda-signed tap; the Lambda signs only a tap on a button labelled for that mode; the alias must already be registered from SSM |
| replay or reorder `/sendas` taps it relays | each nonce works once, 1 h expiry, and a tap older than the last change is refused |
| switch while a draft waits, so it goes out from another address | the draft's From is frozen in its bytes and hash; approval is refused if the setting no longer matches |
| write files anywhere it can | `pending/`, the key and the allowlists are in `/srv/agent/secrets` (root 0700); ra-email refuses non-root or writable files |

Left open: what you approve is only as good as what you read. Attachments are listed by name/size only, and
an HTML body is shown as source (hidden styling is visible there but easy to miss). The
agent can also delay or drop an approval (it controls the bridge), so an approval can arrive up to 1 h
late or never; you get a Telegram message either way only when ra-email runs. The same goes for
`/sendas` taps, and the "current setting" line under `/sendas` comes from the bridge, so a compromised
agent could misreport it; the signed confirmation and each draft's From line come from root. Rotating the key
(`make email-approval-key` again) invalidates approvals in flight.

### Google Drive (ra-drive)

The agent uses the bot account's Drive with `sudo ra-drive` (root-owned copy in `/usr/local/bin`, sudo rule
next to ra-email and ra-mail). Reads and housekeeping run at once; every share is a request you approve in
Telegram, through the same Lambda signing as an email draft.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-drive ls / find / info / get / put /<br/>mkdir / mv / copy / trash"| rd["/usr/local/bin/ra-drive<br/>(root)"]
  rd -->|"check_request(): only these calls"| drive["Drive API v3<br/>(drive token, root 0600)"]
  rd -->|"fork, drop to the caller"| child["child as agent:<br/>put: file_policy.py check + read<br/>get: write into -o DIR (0600, no overwrite)"]
  agent -->|"sudo ra-drive share / link"| rd
  rd -->|"drive-pending/ID.json + {drive_proposal}"| lam["wake-bot Lambda"]
  lam -->|"Share / Discard"| tg["Telegram (you)"]
  tg -->|tap| lam
  lam -->|"{drive_approval}: HMAC(approval key, ra-drive-share/v1, …)"| q["SQS → chat bridge"]
  q -->|"sudo -n ra-drive --approval"| rd
  rd -->|"permissions.create (exactly the request)"| drive
  rd --> log["drive.log (append-only) + journald"]
```

- **Token.** `drive.json` in `/srv/agent/secrets` (root 0600): ra-email's OAuth client, its own refresh token,
  scope exactly `https://www.googleapis.com/auth/drive` (full Drive, so files shared with the bot and Drive links
  in forwarded mail are reachable; `drive.file` would only see files the app created). `--setup` refuses other
  scopes and only the owner's SSM shell may run it. The Drive API must be enabled and the OAuth app "In production".
- **One gate.** Every HTTP request goes through `api()` → `check_request()`, which allows only: the token
  endpoint; `about`; `files.list/get` (+ `alt=media`) and `export`; creating a folder; `files.update` with only
  `name`, parents and `trashed: true`; `files.copy`; resumable uploads (new file, new version of a file) and
  their session PUT; and `permissions.create` **only** with the exact body of the request being approved, while
  `--approval` runs. No `DELETE`, no `emptyTrash`, no untrash, no permission updates or deletes, no Docs/Sheets API.
  Redirects aren't followed (urllib would resend the bearer token).
- **Caller's files.** `put` and `get` fork a child before the token is loaded; it drops to `SUDO_UID`/`SUDO_GID`
  (+ groups) for good. For `put` the child imports `lib/file_policy.py` from the bundle (tg-send's refusal list:
  executables/scripts by extension and header, secrets by name and location such as `~/.ssh`, `~/.aws`, agent
  logins, `/srv/agent/secrets`) **after** dropping, so bundle code never runs as root in ra-drive, and streams
  the bytes back (≤ 100 MB). For `get` the child creates a temp file in `-o DIR` (default: cwd) with
  `O_EXCL|O_NOFOLLOW`, writes the framed stream (≤ 1 GB) and hard-links it to a free name (`name (2).ext`), so
  nothing is overwritten and a half download is removed. Windows executables aren't saved. Names from Drive are
  untrusted: hidden/bidi/control characters become `U+FFFD` in output and are stripped from saved names.
- **Shares.** `share ID --to ADDR --role reader|commenter|writer [--no-notify]` and `link ID` (anyone with the
  link, reader, not discoverable) freeze `{file id, name, type, size, owner, recipient, role, notify}` in
  `drive-pending/<id>.json` (12 hex id, 128-bit hash of the canonical JSON) and invoke the Lambda with
  `{"drive_proposal": {id, hash, text}}`; the Lambda posts it with **Share / Discard** (`drive:<s|d>:<id>:<hash>`).
  The request also records the file's content: name, size, md5 and head revision (blobs; Google-native files and
  folders have only the name), covered by the hash. There is no allowlist: every share, including to the owner,
  waits. A tap is checked like an email tap (webhook secret re-read from SSM, your user ID, no hidden formatting,
  the tapped button's label is that action's own), signed with the email approval key over
  `ra-drive-share/v1\nid\nh\na\nexp\np\nu` (a different first line than `ra-email-approval/v1`, so neither
  signature passes for the other) and queued as `{"drive_approval": …}`; the bridge (`email_relay.py`) runs
  `sudo -n ra-drive --approval`. Root checks shape, signature, expiry (≤ 1 h), that the request is pending,
  unchanged and unexpired (24 h), and that the text you saw is its own preview; renames it to `<id>.used.json`
  (single use), re-reads the file and refuses if its name, size, md5 or head revision changed ("file changed
  since the request: propose it again"), creates the permission and reports through `{"drive_notice"}`. At most
  10 requests wait, 30 a day.
- **Nothing written where others see it.** `put --to`, `put --replace`, `mv` (move or rename), `copy --to` and
  `mkdir` refuse a target file or folder that is shared, not owned by the bot or on a shared drive. So the agent
  can't swap the content of a file after you approved its share, add files to a folder you shared, or write into
  folders others shared with the bot; you do those in Drive.
- **Audit.** `drive.log` (opened `O_APPEND`, fsynced): a `request` line (command, arguments, caller) before any
  work (no line, nothing done), then `ok` (file IDs, names, sizes, SHA-256 of uploads/downloads, folder, request
  id) / `refused` / `failed`, plus `proposed`, `approved`, `shared`, `discarded` (by tap or `--discard`),
  `approval-refused`, `expired` (with the request's file, recipient and role). `sudo ra-drive --history [N]` /
  `--status ID` print each share request's outcome from it (read-only, as ra-email's).

Threat model: as for email, the agent can propose any number of requests, read the queue, invoke the Lambda and
use the bot token, but can't make the signature, so it can't share anything you didn't see and tap. With the
token out of reach and the gate above, its worst case is to download what the account can see, upload clutter
or move files to the trash (restorable for 30 days, logged). It could upload a secret under an innocent name
(the refusal list is a guardrail against mistakes and injected instructions, not a sandbox), but only into the
bot's own unshared files and folders, which no one else sees without an approved share (and an approved share
covers the file as you saw it; a gap remains only in the moment between `--approval`'s re-read and the share).

### Google Calendar (ra-calendar)

The agent reads the **owner's own** Google Calendar with `sudo ra-calendar` (root-owned copy in
`/usr/local/bin`, sudo rule next to ra-drive). Unlike ra-email, ra-mail and ra-drive, its token belongs to the
account the owner picks at `--setup` (normally their personal one), not the bot's. Reads run at once; every
new, moved or deleted event is a request you approve in Telegram, through the same Lambda signing as a Drive share.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-calendar calendars / agenda /<br/>show / find / free"| rc["/usr/local/bin/ra-calendar<br/>(root)"]
  rc -->|"check_request(): GET only"| cal["Calendar API v3<br/>(owner's token, root 0600)"]
  agent -->|"sudo ra-calendar add / move / delete"| rc
  rc -->|"calendar-pending/ID.json + {calendar_proposal}"| lam["wake-bot Lambda"]
  lam -->|"Approve / Discard"| tg["Telegram (you)"]
  tg -->|tap| lam
  lam -->|"{calendar_approval}: HMAC(approval key, ra-calendar-event/v1, …)"| q["SQS → chat bridge"]
  q -->|"sudo -n ra-calendar --approval"| rc
  rc -->|"exactly the request's one call,<br/>sendUpdates=none"| cal
  rc --> log["calendar.log (append-only) + journald"]
```

- **Token.** `calendar.json` in `/srv/agent/secrets` (root 0600): ra-email's OAuth client (same Google Cloud
  project), its own refresh token, scopes exactly `calendar.events` and `calendar.calendarlist.readonly` (no
  settings, ACLs or calendar create/delete), and the authorized account's address (the primary calendar's ID),
  shown after `--setup` and in the previews. The consent URL uses `prompt=consent select_account` so the owner
  picks the account. `--setup` refuses other scopes and only the owner's SSM shell may run it.
- **One gate.** `api()` → `check_request()` allows only: the token endpoint; `GET users/me/calendarList[/ID]`;
  `GET calendars/ID/events[/ID]`; and `POST/PATCH/DELETE calendars/ID/events[/ID]?sendUpdates=none` **only** when
  method, URL and body equal the call of the request being approved, while `--approval` runs. No `quickAdd`,
  `import`, `move`, `watch`, ACLs, settings or calendars. Redirects aren't followed (`ra_common/google.py`).
- **Times.** Input and output are in the owner's zone (`America/Los_Angeles`, the same as the chat config's
  `timezone` default and the trace files); new events are written as local time + that `timeZone`. Output never
  shows UTC.
- **Untrusted text.** Anyone can put events on the owner's calendar by inviting them. Titles, places,
  descriptions and names are printed one line each (hidden, bidi and control characters, newlines too, become
  `U+FFFD`; descriptions as `  | ` lines) between `<<< untrusted calendar data TAG …>>>` and
  `<<< end of untrusted calendar data TAG >>>`, with a fresh random TAG per run, so data can't close the block.
- **Requests.** `add` freezes the new event (`summary`, `start`, `end`, optional `location`, `description`; never
  attendees: `--attendee` is refused), `move` the event (ID, etag, title, place, old times) and the new
  `start`/`end`, `delete` the event, in `calendar-pending/<id>.json` (12 hex id, 128-bit hash of the canonical
  JSON), and invoke the Lambda with `{"calendar_proposal": {id, hash, text}}`; the Lambda posts it with
  **Approve / Discard** (`calendar:<a|d>:<id>:<hash>`). `move`/`delete` refuse events that are cancelled, a whole
  recurring series, special types (out of office, focus time, birthdays …), organised by someone else, or with
  other guests. A tap is checked like a Drive tap (webhook secret, your user ID, no hidden formatting, the
  button's own label), signed over `ra-calendar-event/v1\nid\nh\na\nexp\np\nu` and queued as
  `{"calendar_approval": …}`; the bridge (`email_relay.py`) runs `sudo -n ra-calendar --approval`. Root checks
  shape, signature, expiry, that the request is pending, unchanged and unexpired (24 h) and that the text you saw
  is its own preview, uses it up (`<id>.used.json`), re-reads a moved/deleted event and refuses if its etag changed
  or it now has guests, makes the call (a PATCH/DELETE carries `If-Match: <etag>`, so Google refuses it with 412
  if the event changed in between) and reports through `{"calendar_notice"}`. Description lines longer than the
  preview shows (1000 characters) are refused, so nothing is written that you didn't see. At most 10 wait, 30 a day.
- **Shared code.** The approval plumbing (lock, rate slot, token check, preview hash, Lambda invoke) is
  `ra_common/approval.py` and the OAuth/HTTP pieces `ra_common/google.py`, the same code as the other tools.
- **Audit.** `calendar.log`: a `request` line before any work (no line, nothing done), then `ok` / `refused` /
  `failed`, plus `proposed` (action, title, local time, event ID for move/delete, expiry), `approved`, `changed`
  (the resulting event ID), `change-failed` / `change-refused`, `discarded`, `approval-refused`, `expired`.
  `sudo ra-calendar --history [N]` / `--status ID` print each request's outcome from it (read-only; expired
  requests are pruned first, so they show as expired; a refused tap never overwrites a final outcome). The same
  lines go to the [activity log](#activity-log).

Threat model: the agent (or an injected instruction it follows) can read everything the owner's calendars show,
which is the point, and can propose any number of changes, but can't make the signature, so nothing changes in
the calendar that you didn't see and tap. With `sendUpdates=none`, no guests on new events and no changes to
events with guests, even an approved change never emails anyone. The token can't reach Gmail, Drive or calendar
sharing settings.

### New GitHub repos (ra-repo)

The agent can ask for a **new private** repo in the owner's GitHub account; the wake-bot Lambda creates it after
the owner's tap. Unlike email and Drive, the powerful credential is not on the host at all: the host only asks and
later clones.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-repo request NAME"| rr["/usr/local/bin/ra-repo<br/>(root)"]
  rr -->|"agentctl repo-key owner/NAME"| key["~/.ssh/deploy_owner__NAME<br/>(new ed25519 key)"]
  rr -->|"{repo_proposal: name, description, pubkey}"| lam["wake-bot Lambda"]
  lam -->|"store: /name-wake/repo-proposals/ID<br/>(only the Lambda writes)"| ssm[("SSM")]
  lam -->|"Create / Discard<br/>repo:c|d:ID:hash"| tg["Telegram (you)"]
  tg -->|tap| lam
  lam -->|"admin token (Lambda-only SecureString):<br/>GET /user · GET /repos/o/n = 404 ·<br/>POST /user/repos private · POST keys"| gh["GitHub"]
  lam -->|"{repo_created: id, owner, name}"| q["SQS → chat bridge"]
  q -->|"sudo -n ra-repo --created"| rr
  rr -->|"agentctl clone owner/NAME"| ws["~/workspace/NAME"]
```

- **Request (host).** `ra-repo request NAME [--description TEXT]` (root, `python3 -I`, stdlib + system boto3)
  checks NAME (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`, not `*.git`) and the description (≤ 200 characters, one
  line, no control or invisible characters), refuses if `~/workspace/NAME` exists, reads `github_owner` and the
  function name from the bot's `/<name>/chat` parameter, makes (or reuses) the per-repo key with
  `agentctl repo-key`, and invokes the Lambda with `{"repo_proposal": {name, description, pubkey}}`. It keeps
  its own list in `/srv/agent/secrets/repo-pending/<id>.json` (root 0700) for `--list-pending`, `--discard ID`
  (also tells the Lambda: `{"repo_discard": {id}}`) and to recognise the result later.
- **Proposal (Lambda, `src/repo_create.py`).** Re-validates everything (same name rule; the public key must be
  exactly one ed25519 key, comment dropped), needs the admin token to exist, allows at most 5 waiting requests and
  one per name, and stores `{id, owner, name, description, pubkey, exp = now + 24 h, chat_id, message_id}` as a
  plain String parameter under `/<name>-wake/repo-proposals/<id>` (free standard parameters; expired ones are
  deleted at the next proposal). Only the Lambda role may write there (its policy + the permissions boundary);
  the host role has no parameter writes and an explicit Deny on that path. The owner sees the repo, "Visibility:
  private", the description, the key's SHA256 fingerprint and the expiry, with **✅ Create private repo** /
  **🗑 Discard** buttons carrying `repo:<c|d>:<id>:<hash>` (hash: 128 bits of the SHA-256 of the canonical
  proposal).
- **Tap.** Checked like an email tap: the webhook secret re-read from SSM, the owner's user ID. Then the stored
  proposal must exist, its hash must equal the button's, the tapped message's text must be the Lambda's own
  rendering of that proposal (normalized like email previews; only Telegram's automatic entities, nothing
  hidden), and the tapped button's label must be the action's own label. Only then is the parameter deleted
  (DeleteParameter succeeds once: single use, even for two quick taps) and the expiry checked. Discard stops
  there.
- **Create (the only GitHub calls, allowlisted in `check_request()`, redirects not followed).** With the admin
  token (`/<name>-wake/secrets/github-repo-admin-token`, read per tap): `GET /user` must be `github_owner`;
  `GET /repos/<owner>/<name>` must be **404** (any other answer, including a 301 for a renamed repo's old name,
  refuses); `POST /user/repos` with `private: true` (a constant; `auto_init: true`, the description); the
  response must be that full name, private and owned by the owner, or no key is added; `POST
  /repos/<owner>/<name>/keys` with the proposal's key (`read_only: false`, "remote-agent (aws)"). Then the
  message gets the outcome (buttons removed) and `{"repo_created": {id, owner, name}}` is queued for the host,
  waking it.
- **Clone.** The bridge (`email_relay.py`) runs `sudo -n ra-repo --created`; it clones only a repo that is one of
  its own waiting requests (same id, owner and name), with `agentctl clone`, and the bridge sends the outcome.
- **History.** ra-repo keeps no audit log of its own: it records the request, `--discard`, expiry and clone in the
  [activity log](#activity-log), and the Lambda records every tap (create done / failed, discarded, expired,
  refused). `sudo ra-repo --history [N]` / `--status ID` fold both halves (the last 60 days; the bucket is read
  with the instance role).

**Threat model.** Assume the agent is prompt-injected. It can run `ra-repo` (so request any name, any number of
times within the caps), invoke the Lambda directly with any payload, and use the bot token, so it can post any
text with any buttons and any callback data in the owner's chat (`sendMessage`, `copyMessage`, editing its own
messages). Why that still creates nothing without a genuine owner tap on a Lambda-rendered proposal:
- Taps reach only the Lambda (Telegram's webhook, checked with the webhook secret the host can't read), and the
  Lambda acts only on taps by the owner's user ID. The agent can't produce a tap; it can only try to get the
  owner to tap something.
- What gets created comes from the proposal stored in SSM, which only the Lambda writes and only after its own
  checks, never from the message or the callback data. A button whose `repo:c:<id>:<hash>` names a stored
  proposal works only under a message whose text is exactly that proposal's rendering (repo, "private",
  description, key fingerprint, expiry) and on a button labelled "✅ Create private repo". So a decoy message
  ("tap here for the summary") carrying a copied Create button does nothing, and neither does a genuine text
  with a mislabelled button: whatever the owner tapped, they were looking at exactly the repo that gets made.
  Hidden formatting (spoilers, text links, custom entities) is refused. Each proposal is used once and expires
  after 24 h; a bogus tap doesn't use it up.
- The host never holds the admin token: it lives only under the Lambda's secrets prefix, explicitly denied to
  the host role (`DenyLambdaOnlySecrets`, as for the webhook secret and approval key), and the Lambda code is the
  only thing that uses it, for four fixed calls. No code path on the Lambda deletes, renames, transfers or
  reconfigures a repo, changes visibility or adds collaborators. (A Telegram `/deploy` could change the Lambda's
  code, but deploys need the owner and the repo's reviewed history.)
- **Existing repos are safe.** The agent could propose the name of an existing repo (or a renamed repo's old
  name) hoping to get a write deploy key on it. The Lambda refuses unless `GET /repos/<owner>/<name>` is a 404;
  if the token somehow can't see an existing repo, `POST /user/repos` fails with 422 and no key is added; and the
  key is only ever added to the repo the same call just created, after checking the response's name, owner and
  `private`. Other accounts and organisations are out of reach (`POST /user/repos`, `github_owner` must be the
  token's user).
- Worst case from the host: proposal spam (5 waiting, each one a message you can Discard) and, after a real
  Create tap, a private repo with a write deploy key for this host, which is what you asked for. A leaked admin
  token would be serious (it can delete repos), hence: Lambda-only, fine-grained, an expiration date, and it can
  be revoked on GitHub at once.

### Apps with secrets (ra-app)

Some of your own repos need real secrets (Plaid, a Google service account). The agent can edit and push those
repos (write deploy key, no branch protection on GitHub Free), so code it can change must never run with the
secrets until you approved that exact commit. `sudo ra-app` (root-owned copy in `/usr/local/bin`, sudo rule next
to ra-drive) runs them from a pinned, root-owned copy, as a per-app system user, with secrets the agent can't read.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"git push (deploy key)"| gh["GitHub repo"]
  agent -->|"sudo ra-app APP update"| ra["/usr/local/bin/ra-app<br/>(root)"]
  ra -->|"fetch with the app's own<br/>read-only key"| bare["/srv/agent/apps/APP/repo.git<br/>(root)"]
  ra -->|"{app_proposal}: commits, diffstat, compare link"| lam["wake-bot Lambda"]
  lam -->|"Approve / Discard"| tg["Telegram (you)"]
  tg -->|tap| lam
  lam -->|"{app_approval}: HMAC(approval key, ra-app-approval/v1, …)"| q["SQS → chat bridge"]
  q -->|"sudo -n ra-app --approval"| ra
  ra -->|"pin SHA, build venv<br/>(pip as the app user)"| state["state.json (root)"]
  agent -->|"sudo ra-app APP VERB"| ra
  ra -->|"git archive SHA + secrets,<br/>systemd-run sandbox"| app["app as ra-app-APP<br/>(own data dir only)"]
  app -->|"output, secrets [redacted]"| agent
```

- **Manifest.** `host/apps/<app>.json` in the bundle (`/opt/remote-agent/apps`, root-owned; ra-app refuses a
  manifest or directory anyone else could write). `validate_manifest()` is the schema: `repo`, `branch`,
  `python` (`3` or `3.N`), `requirements`, `secrets` (one file each: `json`, `max_bytes`, `redact`), `env`
  (each variable is exactly one of `secret` (the value), `secret_file` (the path of the injected file), `data`
  (a path in the data dir) or `value`), `files` (secrets placed in the checkout, e.g. `.plaid/items.json`,
  optionally `writeback`), `touch` (empty files such as `.env`), `data_dirs`, `inputs` (files the agent may
  supply with `put-file`, JSON-checked) and `verbs`. A verb is `read` (runs at once) or `approve` (dry run now,
  apply after your tap); its argv starts with `{python}` (the app's venv), `{code}` appears only in an approve
  verb's apply argv, and options are only the declared ones, each value matched by its regex. Variable names
  like `PATH`, `LD_*`, `PYTHON*`, `HTTP(S)_PROXY`, `NO_PROXY` are refused. Unknown keys, unused secrets, `..` or
  `.git` paths fail validation. Optional: `egress` (the only hosts a run may reach, see **Network** below) and
  `watch` (paths whose changes are flagged on an update proposal).
- **Code pinning.** The app never runs from `~/workspace`. `ra-app APP update` fetches `origin/<branch>` into a
  root-owned bare repo with the app's **own read-only deploy key** (`/srv/agent/secrets/ra-app/<app>/deploy_key`,
  `make app-add`; not the agent's write key, which lives in `~/.ssh` where the agent could swap it), with git
  hooks off and GitHub's host key pinned. It proposes the new commit on a phone-sized card:
  - **Merged PRs** (`PR #7 Title`, newest first), read root-side from the first-parent commits in `old..new`:
    GitHub merge commits (`Merge pull request #N from …`, title = first body line) and squash/rebase subjects
    (`Title (#N)`); a count of first-parent commits that aren't PRs. Without PRs: the newest 3 commit subjects.
    Commit text is untrusted (anyone who pushes or opens a PR writes it): cleaned like all card text.
  - **The agent's summary** (`update --summary TEXT`, up to 3 lines, 200 characters each, 400 in all, hidden
    characters and newlines refused), under a heading saying the agent wrote it and the system didn't check it.
    It's part of the request, so the request hash and the signed tap cover it. Traces get only
    `summary` (bool), `summary_lines` and `summary_chars`; `ra-app.log` gets `[summary]` in place of the text.
  - **Facts the system checked:** `⚠️` warnings (force-push or a vanished pinned commit, a changed requirements
    file, install/import-time files such as `setup.py` or `.pth`, and manifest `watch` paths the diff touches:
    `dir/` = anything under it, else the exact file; the matching `watch` entries, not file names), then
    `22 files · +410 −880` (`git diff --shortstat`). Changed paths come from `git diff --name-only --no-renames -z`,
    so both sides of a rename count and odd names aren't quoted.
  - `Expires: Fri 20:23` in the owner's zone (`ra_common.owner_tz`; the zone is stored in the request, so the
    `--approval` re-render doesn't depend on an SSM lookup) and the compare link (`tree/<sha>` for a first pin).
  The request hash isn't printed: the Lambda's callback data carries it and the signed tap covers the sha256 of
  the text you saw. Requests proposed before this layout (`"v": 1`) keep the old card (`render_preview_v1`).
  Your tap pins it; a request made against another pinned commit is refused. Each run exports exactly
  the pinned commit (`git archive`) into a fresh run dir, extracted as the app user with tarfile's `data` filter.
- **Venv.** Built when you approve an update, keyed by python + the requirements file's content (reused when it
  doesn't change): `python -m venv` and `pip install -r` run as the app user in the same sandbox without the data
  dir, then the venv is chowned to root and made read-only (`chown -R -h`/`chmod -R`, which don't follow the
  symlinks the build may have left). Its "complete" marker is `venvs/<key>.ok`, root's, beside the venv dir and
  never inside what the app user owned. The key includes the real interpreter path (`python3` → `python3.12`), so
  after an OS upgrade `update` rebuilds the pinned commit's venv without a new approval (same commit). Without
  `--require-hashes` in the file, pip resolves versions at build time; the card warns whenever the file
  changes. An update card too long for one message drops the agent's summary lines first (last first), then the
  oldest PR lines (`… and N more PRs`); the newest PR line, warnings, the size line and the link always stay.
- **Isolation.** Each app has a system user `ra-app-<app>` (no login, no home; `ra-app --install`, run by
  `agentctl install`). A run is `systemd-run` with `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`,
  `PrivateTmp`, no capabilities, `IPAddressDeny` for the instance metadata endpoint (no instance role),
  `/srv/agent/home`, `/srv/agent/secrets`, `/etc/remote-agent` and the traces inaccessible, and only the run
  and data dirs writable. `/srv/agent/apps/<app>` is `root:ra-app-<app>` 0750 and the data dir is the app user's
  0700, so neither the agent nor other apps can read them. The uid is whatever `useradd` gives; after an instance
  rebuild `ra-app --install` re-owns the app's data and secret files that belong to no user any more
  (`chown --from=<old uid>`, symlinks not followed) and refuses ones another existing user owns.
- **Network (`egress`).** Without the key a run reaches any host but the metadata endpoint. With
  `"egress": ["production.plaid.com", "*.example.org", ...]` (lowercase hostnames; `*.` = any subdomain, never
  wider; `[]` = no network) every run of the app (read verbs, dry runs, applies; not the venv build, which needs
  PyPI) gets `PrivateNetwork=yes` (its own namespace: only its own loopback, no route out, so no metadata
  endpoint, VPC or host services), `IPAddressDeny=any` with `IPAddressAllow=localhost`, and an empty read-only
  `/run` (`TemporaryFileSystem=/run:ro`): the network namespace doesn't cover path-named Unix sockets, and
  systemd-resolved's varlink socket or the system D-Bus there would be a way out as DNS lookups. Its one way out:
  `sandbox_net`'s CONNECT proxy (the same code as `ra-sandbox --net on` and the browser; `agentctl install`
  copies `host/lib/sandbox_net.py` and `sandbox_relay.py` into the checked `ra_common` package) with the list as
  `allow_hosts`: any other name or IP literal is refused (403) before a DNS lookup, and the listed ones still need
  public addresses on port 80/443. ra-app forks the proxy before the unit starts; the child drops to `nobody`, so
  the code parsing the app's requests is neither root nor the app user, and it runs outside the app's sandbox
  and cgroup. It listens on a Unix socket in `/srv/agent/apps/<app>/net/` (dir `root:ra-app-<app>` 0750,
  socket the app user's 0600: only that run can use it); the unit's command starts `sandbox_relay.py`, which
  serves it on `127.0.0.1:3128` inside the run's namespace (exit 125 if it can't), then execs the app with
  `HTTPS_PROXY`/`https_proxy`/`HTTP_PROXY`/`http_proxy` there and `NO_PROXY` empty. Python's `urllib.request` and
  `requests` (so `google-auth` and `gspread`) honour those. A loopback TCP port on the host was the simpler
  option, but allowing the host's localhost would have opened every local service (MCP servers) to the app and
  the port to every local user. The proxy stops with the run (`finally`, also on SIGTERM/SIGHUP); after a
  SIGKILL of ra-app, the child exits when its control pipe closes and the next run replaces the `net/` dir.
  Refused connections are listed at the end of the run's output (`[ra-app: network: refused HOST: not on the
  app's egress list]`, plus the allowed list) so the agent and you see why a run failed; the run's action event
  gets `egress_allowed`/`egress_refused` counts, the allowed and refused hostnames and reason codes (no paths,
  no data). `status` prints the app's network rule.
- **Builds vs runs.** pip (setup.py, build backends from PyPI) runs as the app user, the same user whose
  secret files sit in `run/` during a run, so a venv build takes the app's run lock as well (order repo → run):
  builds and runs never overlap, and a SIGKILLed run's leftover `run/` is removed before a build. systemd-run gets
  `--expand-environment=no` (otherwise `${VAR}` in argv is expanded from the unit's environment, secrets included,
  into a command line any user can read), and `$` is refused in manifest argv and option values.
- **Stopping.** SIGTERM/SIGHUP (an agent tool timeout, a bridge restart during an apply) become an exception: the
  run's transient unit is stopped, its egress proxy stopped, its EnvironmentFile removed, writeback files kept, the run dir removed. After a
  SIGKILL, the next run (under the app's run lock) stops leftover `ra-app-<app>.run-*` units and removes stale
  `run-*.env` files; the next venv build (under the repo lock) does the same for `ra-app-<app>.build-*` and
  `build-*.env`. Each kind clears only its own, so a run never stops a build going on meanwhile, and `.` (never in
  an app name) keeps app `x`'s pattern off app `x-y`'s units. An active `ra-app-*` unit counts as busy for `agentctl idle-check`, so the idle stop never powers off
  mid-apply or mid-build. An approval the bridge started still dies with a bridge restart (the outcome says so);
  ask the agent to run the verb again.
- **Secrets.** `/srv/agent/secrets/apps/<app>/NAME` (0600, the app user's, inside root-0700 `/srv/agent/secrets`).
  Root reads them per run: env values go into a root-0600 EnvironmentFile that systemd reads before the sandbox
  starts (never argv or unit properties, which every user can list), files are written into the run dir by a
  child that has dropped to the app user (no symlink tricks with root's rights). `writeback` files are read back
  the same way after the run, checked (size, JSON) and stored; the run dir is then removed. Output to the caller
  (and into Telegram) has every injected value replaced by `[redacted]`: whole values, token-like JSON string
  leaves (one word of 8+ characters with a digit, or 20+ characters; labels like "Plaid Checking" or
  "depository" stay readable), token-like words of non-JSON values, lines of 16+ characters of multi-line values
  (e.g. a private key) and their JSON-escaped form. Both the old values and whatever the app wrote back (kept or
  refused) are redacted, so a rotated-out token doesn't leak either. `redact: false` for harmless values like
  `PLAID_ENV`. Best effort: an app that prints a transformed secret (base64, a substring) isn't caught.
- **Approve verbs.** `sudo ra-app APP apply` runs the dry-run argv, takes the approval code from its output with
  the verb's `code` regex (letters, digits, `_`, `-`, never starting with `-`), and freezes a request: app, verb,
  options, code, the pinned SHA, the sha256 of the inputs the verb reads, up to 3 output lines matching the verb's
  optional `summary` regex (shown first, under "Summary"), and the last 15 lines of the redacted output (with a
  note when earlier lines were left out or long ones cut). The trace gets only how many lines matched
  (`highlights`). Your tap runs the apply argv with
  exactly that code; it's refused if the pinned commit or an input changed since the dry run. Both checks happen
  under the app's run lock right before the run, and the request records the commit and input hashes the dry run
  itself used (read under the same lock); `put-file` and pinning wait for that lock, so what was checked is what
  runs. `put-file NAME --file PATH` reads the file in a child dropped to the sudo caller (as `ra-email
  --body-file`), never as root; stdin works too. The outcome (exit code + redacted tail) comes back as
  `{"app_notice"}`.
- **Approvals.** As Drive shares: `pending/<id>.json` (12 hex id, 128-bit hash of the canonical JSON), shown
  through the Lambda with **Approve / Discard** (`app:<a|d>:<id>:<hash>`), the tap signed with the email approval
  key over `ra-app-approval/v1\nid\nh\na\nexp\np\nu` (its own first line, so no email or share signature passes),
  `{"app_approval"}` queued, the bridge runs `sudo -n ra-app --approval` (up to an hour: venv build or the apply).
  Root checks shape, signature, expiry (≤ 1 h), that the request is pending and unchanged (update 24 h, approve
  verbs the manifest's `approval_ttl`, default 6 h) and that the text you saw is its own preview, then uses it up.
  At most 10 requests wait, 30 a day (all apps).
- **Secret upload.** `make app-secret APP=x NAME=y FILE=path`: the laptop agrees on a key with root by
  Diffie-Hellman (RFC 3526 group 14, as `make email-approval-key`; root keeps `transfer.key`), encrypts the file
  (HMAC-SHA256 keystream + tag over app, name, nonce and ciphertext; stdlib only) and sends only ciphertext through
  SSM Run Command in pieces, so no secret lands in SSM's command history. `--secret-commit` checks the tag, that
  the name is declared, size and JSON, and stores it. The owner-only commands (`--install`, `--key`,
  `--transfer-key`, `--secret-*`) refuse the agent (`SUDO_USER=agent`).
- **Audit.** `ra-app.log` (append-only, fsynced; never values: args, SHAs, request ids, secret names, exit codes),
  `<app>/runs.jsonl` (verb, phase, SHA, exit, duration), one action event per run in the traces. Requests get
  `proposed`, `approved`, `pinned` / `applied` (exit code), `discarded`, `expired`, `approval-refused` /
  `approval-failed`; `sudo ra-app --history [N]` / `--status ID` print each request's outcome from it (read-only).

Threat model: a prompt-injected agent can push any code to the app's repo, propose any number of updates and
dry runs, write the declared input files and read redacted output. It can't make the signature, so nothing it
pushed runs with the secrets before you approved that commit (review the diff: an approved commit can do
anything with its own secrets and data), and no apply step runs without your tap on that request. It can't read
the secrets, the deploy key, the data dir or another app's anything, and can't change a manifest except through
a remote-agent PR you merge and deploy. With `egress`, even approved code (or a compromised dependency) can send
the secrets only to the listed hosts; without it, anywhere.

### GitHub PR status (ra-github)

Chat agents need PR facts (merged? conflicts? checks? what did the reviewer say?) without a GitHub token of their
own. `sudo ra-github` (root, `python3 -I`, stdlib + system boto3 and python3-jwt) answers them read-only.

```mermaid
flowchart LR
  agent["agent (user agent)"] -->|"sudo ra-github pr REPO N"| rg["/usr/local/bin/ra-github<br/>(root)"]
  ac["agentctl clone (root):<br/>make repo-add, ra-repo"] -->|"adds owner/name"| ws["allowlist<br/>secrets/github/repos"]
  rg -->|"root 0600, owner = github_owner"| ws
  rg -->|"SSM SecureString (instance role)"| ssm["github-app-id + key<br/>or github-pr-token"]
  rg -->|"App JWT: GET installation,<br/>POST access_tokens (read perms, 1 repo)"| gh["api.github.com"]
  rg -->|"token: GET only, fixed endpoints"| gh
  rg -->|"untrusted-data block"| agent
  rg --> tr["traces/actions (metadata)"]
```

- **Repos.** Only the repos on root's list `/srv/agent/secrets/github/repos` (one `owner/name` per line, root
  0600 in a root 0700 dir, checked like every root file) of the chat config's `github_owner`. Only root's
  `agentctl clone` adds to it, after a successful clone: `make repo-add` (laptop) and `ra-repo --created` (after
  the owner's Create tap). Nothing in `~/workspace` counts: the agent owns it and could point a fake clone's
  `origin` at any private repo of the owner. The REPO argument (a repo name, e.g. its clone's directory, or
  OWNER/NAME, strict patterns) is only compared with that list, never used as a path.
- **Credential.** The dev jobs' (`lib/devjobs/github_auth.py`), read by root from SSM: with the GitHub App, a JWT, the
  repo's installation, then an installation token for exactly that repo asking only for `read` on the permissions
  the installation has (metadata, pull_requests, checks, statuses, contents). Only when no App is set up, the PR
  token: a repo the App isn't installed on is refused, never read with the PR token instead. It lives only in
  the process: never printed, never in argv, files or the agent's environment; every line printed passes
  `redact()` (all credential values, the key's lines too), and an unexpected exception prints only its class.
- **One gate.** `check_request()` is the only way to `http_open` (no redirects followed): with the repo token only
  `GET` on `/repos/<the resolved repo>/` + `pulls`, `pulls/N`, `pulls/N/{files,reviews,comments}`,
  `issues/N/comments`, `commits/SHA/{check-runs,status}`, `compare/BASE...HEAD`, each with a fixed set of query
  keys; with the JWT only `GET /repos/<repo>/installation` and `POST /app/installations/ID/access_tokens`.
  Nothing else (no passthrough, no `PATCH`/`PUT`/`DELETE`, no other `POST`).
- **Limits.** 10 runs per rolling minute (`/srv/agent/secrets/github/rate.json`, root 0600), 12 requests and
  15 s per request per run, 4 MB per response, about 30 KB of untrusted text per answer.
- **Untrusted output.** Titles, bodies, comments, reviews, commit messages, branch/check/file names and logins go
  inside an `untrusted GitHub data <tag>` block (fresh tag, hidden characters replaced, `ra_common.text`); outside
  it only numbers, fixed words, validated SHAs and times in the owner's zone.
- **Missing check permissions** (the App or token without Checks / Commit statuses read): the checks line says
  so; the rest of the answer still comes.
- **Tracing.** One `action` event per run (`github.<verb>`; meta: repo once resolved, PR number, auth kind,
  counts, request count, duration). Read-only, so no activity-log line.

**Threat model.** Assume the agent is prompt-injected. It can run `ra-github` with any arguments and plant any
`.git/config` or symlink in `~/workspace`. It still can't write through it (no write request passes the gate),
can't read a repo the owner didn't give it (root's list; the App token is scoped to one repo the App is installed
on, the PR token, only without an App, to the owner's chosen repos), can't get the credential out of it, and can't use it to flood GitHub (rate limit and caps).
What it reads back from GitHub may itself be an injection attempt; the block markers and the agent rules
(`lib/prompts/agent-tasks.md`) treat it as data. Unchanged by this tool: the instance role can read the same SSM
parameters, so the agent could already fetch them directly (README "Dev jobs").

### Root tools' shared code (ra_common)

`ra-email`, `ra-mail`, `ra-drive`, `ra-calendar`, `ra-app`, `ra-repo`, `ra-github` and `ra-turn` run as root through sudo with `python3 -I`, so they
never import `host/lib` or anything else from the bundle or the agent's home. What they share lives in
`host/rootlib/ra_common/` (stdlib only), and nowhere else:

- `trace.py`: the action event of each run ([Tracing](#tracing)).
- `files.py`: root-only files under `/srv/agent/secrets` (owner and mode checks, atomic writes), the sudo
  caller (`SUDO_UID`/`SUDO_GID`), dropping to it for good, owner-only commands, the audit log lines.
- `text.py`: hidden characters in untrusted text, one display-safe line, the "untrusted … data" block with a
  fresh tag (`untrusted_block`, `block_lines`: ra-calendar, ra-github), sizes.
- `approval.py`: requests the owner approves in Telegram (lock, rolling rate slot, request hash, preview hash,
  signed-tap check per signing domain, the chat config and the wake-bot Lambda invoke). The only copy: ra-email,
  ra-drive, ra-app, ra-calendar and ra-homeline check taps with it (each in its own signing domain:
  `ra-email-approval/v1`, `ra-drive-share/v1`, `ra-app-approval/v1`, `ra-calendar-event/v1`,
  `ra-homeline-open/v1`), and they and ra-repo call the Lambda through it. A bot that answers but doesn't take
  a payload is **Refused (exit 3)** in every tool; one that can't be reached is Failed (exit 1). A proposal
  either way leaves nothing pending. ra-email's `/sendas` taps keep their own check (another token shape).
  `tests/test_root_approval.py` fails if a tool grows its own copy again.
- `google.py`: Google OAuth setup (PKCE, loopback redirect, exact scope set with display-safe errors, reusing
  ra-email's client) for ra-email, ra-mail, ra-drive and ra-calendar, and HTTP without redirects (ra-calendar, ra-github;
  ra-drive, ra-email and ra-mail still have their own HTTP helpers).
- `history.py`: the read-only approval history (`--history [N]`, `--status ID` of ra-email, ra-drive, ra-app,
  ra-calendar; ra-repo folds activity events with it): reads the newest 8 MB of the tool's root-only log, folds
  its lines into one entry per request and keeps the outcome rules (a final outcome sticks; a refused tap only
  marks a waiting request). Each tool picks the fields. Times are the owner's zone, never UTC.
- `owner_tz.py`: the owner's time zone for root tools' output: the chat config's `timezone` (SSM `/<name>/chat`,
  read once per run with the instance role and short timeouts, like `approval.invoke_bot`), `America/Los_Angeles`
  (`DEFAULT_TZ`, the same constant as `host_config.DEFAULT_TZ`) only when that can't be read. Used by ra-mail;
  `trace.py` names its day files with the zone a run already resolved (`cached()`), never asking SSM itself.
- `turn.py`: root's turn records ([Read-only turns](#read-only-turns)): `ra-turn begin` writes them (only from
  the chat bridge's main process), `kind_of()` / `refuse_side_effect()` read them (the root tools as root;
  `agent-dev`, `agent-tasks` and the bridge through `lib/tracing/turn_record.py`, as the agent).
- `signed.py`: root-signed `agent-tasks` requests and dev jobs (`ra-turn sign|check`): what a turn may ask for,
  enforced where the agent can't skip it ([Read-only turns](#read-only-turns), "Signed requests").
- `activity.py` + `activity_event.py`: the [activity log](#activity-log)'s host writer (`record()`,
  `from_audit()` from each tool's `log_event`, a `record` entry point for ra-sleep and agentctl), its reader and
  its schema (`activity_event.py` is byte-identical with the wake-bot Lambda's copy).
- `sandbox_net.py` + `sandbox_relay.py`: not kept in `host/rootlib`. `agentctl install` copies them from
  `host/lib` (the one source; `ra-sandbox` and the browser use the same files) into the package, where the
  loader checks them like the rest. ra-app's `egress` proxy and the relay inside its runs (see
  [Apps with secrets](#apps-with-secrets-ra-app)).

How root gets it:

- **Install.** `agentctl install` copies the package to `/usr/local/lib/remote-agent/ra_common` (root:root,
  dirs 0755, files 0644) before it copies the tools to `/usr/local/bin`. A new copy is staged next to the old
  one and swapped in with one `renameat2(RENAME_EXCHANGE)`, so a tool never sees a missing or half-copied
  package.
- **Load.** Each tool starts with the same small loader block (`tests/test_rootlib.py` keeps them equal). Before
  importing, it checks `/usr/local/lib/remote-agent`, every directory above it up to `/`, and everything in the
  package: owned by root, not a symlink, not group/other-writable (the same rules as the secrets files), and
  only regular files and directories. Then it puts that one fixed path first on `sys.path`. If a check fails, the
  tool stops with exit 1 and says what's wrong. No environment variable changes the path, and `-I` ignores
  `PYTHONPATH`.
- **Trust.** This doesn't move the trust boundary: whoever can write `/usr/local/lib` as root can already
  replace `/usr/local/bin/ra-*`.
- **Tests and the laptop.** Tests (`tests/support.py`) and the laptop scripts that load a tool
  (`scripts/email-approval-key.sh`, `scripts/app-secret.sh`) import the repo's `host/rootlib` copy first. The
  loader then uses the module that's already imported and checks nothing. Under sudo nothing can be imported
  before the tool runs.

### Activity log

One read-only record of everything the owner approves, taps or triggers, and what became of it, so the agent can
check before it tells the owner whether something happened. The agent reads it with `activity` (no sudo); nothing
the agent runs can add, change or delete a line.

```mermaid
flowchart LR
  tools["root tools: ra-email, ra-drive, ra-app,<br/>ra-calendar, ra-repo, ra-mail, ra-homeline, ra-sleep;<br/>agentctl update / rollback"] -->|"log_event → from_audit()<br/>activity_record (shell)"| host["/srv/agent/activity/YYYY-MM-DD.jsonl<br/>(root 0644, dir root:agent 0750)"]
  tg["Telegram taps + commands<br/>(also the bridge's /new, /stopjob, ...)"] --> lam["wake-bot Lambda<br/>(src/activity.py)"]
  lam -->|"s3:PutObject events/*"| s3["S3 remote-agent-wake-activity-&lt;account&gt;<br/>(400-day lifecycle)"]
  cb["deployer build (deploy.sh)"] -->|"deploy result"| s3
  host --> reader["activity (agent, no sudo)<br/>ra-repo --history (root)"]
  s3 -->|"host role: List/Get only"| reader
```

- **Schema** (`activity_event.py`, the same file in `host/rootlib/ra_common/` and the Lambda's `src/`; a test keeps
  them identical): `ts` (UTC, `Z`), `source` (email, drive, app, calendar, repo, task, followup, deploy, power,
  sendas, chat, job, homeline, mail, github), `action`, `request_id` (or null), `outcome` (proposed, approved, confirmed, discarded, cancelled,
  expired, started, sent, done, failed, refused, noop), `actor` (owner, agent, system), `subject` (one clean line,
  at most 160 characters) and a few small `details`. Never tokens, keys, signatures, hashes, bodies or file
  contents: detail keys that sound like one are dropped, and writers pass only names, ids and counts.
- **Writers.** Every event is built by `activity_event.make()`, through one helper per kind of writer:
  - root Python tools: the tool's `log_event()` writes its audit line, then `ra_common.activity.from_audit()`
    maps it (`AUDIT_EVENTS`, or the tool's own table: ra-mail's `MAIL_EVENTS`, ra-repo's `REPO_EVENTS`,
    ra-homeline's `HOMELINE_EVENTS`; `actor` / `outcome` only when the line decides them);
  - root shell scripts (ra-sleep, agentctl): `activity_record [--request-id ID] SOURCE ACTION OUTCOME ...`, the
    CLI form of the same module;
  - the wake-bot Lambda: `activity.record(source, action, outcome, request_id, who(user_id), ...)` (no other
    wrapper);
  - the deployer's build: `deploy.sh`'s `record()` imports the embedded copy of `activity_event.py` (the
    buildspec writes it to `/tmp/activity/`).

  A commit's request id is always its full 40-hex SHA: the Lambda resolves `/deploy <short>` on GitHub before it
  starts the build (only when GitHub can't be asked, the short SHA goes through, marked `resolved: false`), the
  build records its result with the full SHA, and passes it to the host as `RA_DEPLOY_SHA`, which `agentctl
  update` uses for its update / rollback events. So `merge()` and the bridge's decision lines
  (`host/lib/chat/chat_decisions.py`) fold the owner's `/deploy`, the result and a rollback into one request.
- **Host half.** The root tools record through `ra_common.activity`: `from_audit()` maps `proposed`, `approved`,
  `discarded`, `expired`, `sent`/`shared`/`changed`/`pinned`/`applied`, failures and refused taps (lines about a
  whole command are left out). ra-repo records its request, discard, expiry and clone; ra-mail every mark-read,
  each refused message (Gmail id + a fixed reason code), the Gmail labels of an archive run, an archive run that
  did something (counts), and each mail turn it queues (request id `mail-<id>`, the bridge's turn id), never a
  subject, address or text; ra-homeline the switch (`/homeline`, `--off`), its approval requests and the browser's
  uses. A use comes from the browser's outbox, so it's logged as `reported_by: browser`, and its "approved" only
  stands when root's used-request record shows the owner's Approve for that request and site (else
  `approved-unverified`). ra-sleep records its power-off / cancel / refusal; `agentctl update` the host update
  and any automatic rollback. One file per UTC day under `/srv/agent/activity` (root-owned, 0644, append-only;
  the directory is `root:agent 0750`), pruned after 400 days. The per-tool audit logs stay the source of each
  tool's `--history` (they hold more, e.g. hashes, and older requests); the activity log is the cross-tool index.
- **Lambda half.** Every button tap goes through `CALLBACKS` in `handler.py`, and each handler records what it
  did (approved / discarded / confirmed / cancelled / started, or refused with why); a tap whose handler recorded
  nothing still gets a plain `tap` event, and a test taps every prefix. Commands that change something record too:
  `/wake`, `/sleep` (and the Shortcut's), `/deploy` (full SHA, `now`, whether it rolls back), `/sendas`, `/cancel`,
  `/at`, `/every`, and the agent's `agent-tasks` create / followup / cancel / move (actor `agent`; a move is
  `proposed`, then the owner's tap on its card `confirmed` or `discarded`, subject `Move here: <summary>`). The chat bridge runs
  as the agent's user, which may never write the log, so the Lambda records the bridge's commands that change
  something when it queues them (`forward_command`, source `chat`, outcome `started`: the bridge may still
  refuse): `/new` (an account word, whether a message or a quote came along), `/stopjob <id>`, `/here`,
  `/chats <n>` (action `go`, like the list's buttons), `/devchat here|off` (with the chat's id) and `/agent`
  (`noop`: a report). Chat buttons (Continue
  with, Wait, Stay, New conversation, a `/chats` button, Retry) are recorded only once the queue has them
  (`failed` with the error if not; the buttons then stay). The host's `repo_discard` (ra-repo dropping its own
  request) is recorded as the agent's discard. Every request to the GitHub webhook (`POST /github`) is one
  `github webhook` event, actor `system`: `started` (a PR rescan queued, with its trace id), `noop` (ping, an
  event that needs no rescan, coalesced) or `refused` with a fixed reason code (refusals capped at 20 records an
  hour per execution environment; see [PR conflicts card](#background-dev-jobs)). The bridge's
  `chat_gone` reports become `deliver failed` or `move_chat done` (section 4, "When the task's chat is gone"). `/status`, `/bill`,
  `/tasks`, `/help`, `/where`, `/jobs`, `/job`, `/chats` (the list), a bare `/devchat`, `/host` and `/usage` change nothing and aren't
  recorded. One object per event,
  `events/YYYY/MM/DD/<HHMMSS>-<source>-<random>.json`; a failed write is only printed, never breaks a tap.
- **Deploy results.** The deployer's build writes one `deploy result` event (done, or failed with the stage) with
  its own role; the host adds `deploy update` / `deploy rollback`; all with the commit's full SHA (Writers above).
- **Who can write.** The Lambda role may only `PutObject` under `events/`. The host role may only `ListBucket`
  (prefix `events/`) and `GetObject`, with an explicit Deny on every object write and delete; the permissions
  boundary allows `s3:PutObject` only to the bot role (`aws:PrincipalArn`), so a Telegram deploy can't give the
  host write access, and the deployer can't put a bucket policy on it. The deployer role may put objects (its
  deploy results) and manage the bucket's settings, never delete events.
- **Reader.** `activity [--since 2d|12h|YYYY-MM-DD] [--source X] [-n N]` merges both halves, newest first, one
  line each in the owner's zone (the chat config's `timezone`): `12/02 09:05 PST · email send · approved · owner ·
  <id> · to x@example.org: Hi`. A tap carries only the request id; its subject is filled from the request's
  earlier event. Host files that aren't root-owned and closed to writers are skipped with a warning. It reads with
  the instance role, so it needs no sudo.

### Repo trust tiers

| Tier | What | Access | Runs how |
|---|---|---|---|
| 0 | your own repos | write deploy key (`make repo-add`), `~/workspace/<repo>` | normal work: edit, test, commit, push |
| 0 + secrets | your repos that need real secrets | as tier 0 for development; secrets only in `/srv/agent/secrets/apps/<app>` | only through `sudo ra-app`, from a commit you approved; never secrets in `~` |
| 1 | third-party code from the internet | no deploy key, not on the GitHub App/PAT; pinned, credential-free clone in `~/sandbox/OWNER__REPO` | only through `ra-sandbox`: static review reported to the owner, then bubblewrap with no secrets ([Third-party repos](#third-party-repos-ra-sandbox)); never given keys or tokens |
| 2 | third-party code the host keeps running (the shared MCP servers) | added by PR with hash-locked deps | own `ra-mcp-<name>` user per server and systemd sandbox ([MCP.md](MCP.md#security-model)) |

Tier 0 clones get a pre-push guard (`host/lib/git-hooks/pre-push`, installed by `agentctl clone` and
re-applied by every `agentctl install`): pushes to `main`/`master` are refused, so code goes on `agent/*`
branches and PRs the owner merges (GitHub's free plan has no branch protection for private repos). Repos that
push their main on purpose (`my-vault`, `remote-agent-memory`) are exempt (`EXEMPT` in
`host/lib/git-hooks/install-pre-push.sh`). It guards against habit and mistakes and is not a security boundary:
the agent owns the clone and can remove the hook or use `--no-verify`.

A fork you modify is tier 0; merging upstream into it means reviewing the upstream diff like tier 1 code. The
rule ships to every agent in `host/lib/prompts/agent-tasks.md` ("Repo trust tiers"; dev jobs get a short version in
`lib/prompts/dev-job-rules.md`). Promoting a tier-1 repo to tier 2 means a PR, not a flag.

### Third-party repos (ra-sandbox)

The owner sometimes wants the agent to try a repo found online: a CLI, a scraper, a demo. That code is
untrusted. The agent's own processes can read the CLI logins (`~/.claude*`, `~/.codex*`), deploy keys
(`~/.ssh`), every clone in `~/workspace`, `~/agent-memory`, and the instance role's AWS credentials from
the metadata endpoint (169.254.169.254). A `postinstall` script run directly on the host could take all of it.

This is tier 1 in [Repo trust tiers](#repo-trust-tiers) above.

**Flow** (`host/bin/ra-sandbox`; the rules are in `lib/prompts/agent-tasks.md` for chats and in `lib/prompts/dev-job-rules.md` for dev jobs):

1. `ra-sandbox fetch https://github.com/OWNER/REPO [--ref SHA|TAG]` makes a `--depth 1` HTTPS fetch into
   `~/sandbox/OWNER__REPO`. It runs with no user/system git config (no credential helper, URL rewrites
   or LFS filters), no prompts, https only, an empty hook template with `core.hooksPath=/dev/null`, and no
   submodules. The commit lands in `~/sandbox/.meta/OWNER__REPO.json`, outside the repo dir, so the repo's code can't change it.
   `--ref SHA` prints a warning (and the review repeats it): GitHub serves any commit of the repo's fork network
   through the parent repo, so a SHA may exist only in someone's fork. A depth-1 fetch can't check that; prefer a tag or branch.
2. `ra-sandbox review DIR` (`lib/sandbox_review.py`) reads the files without running anything. It prints a
   checklist: install/build hooks (package.json lifecycle scripts, setup.py, unusual or in-tree pyproject
   backends, Makefiles, `*.sh`, build.rs, binding.gyp, registry overrides in .npmrc/pip.conf), git/URL
   dependencies, `curl | sh`, base64 blobs and decode-then-eval, binaries, network endpoints, symlinks that
   leave the repo, and submodules. `run` refuses a repo that was never reviewed. The agent reports the findings
   to the owner before the first run (a rule in the instructions; the code can't check it).
3. `ra-sandbox run DIR [--net off|on] [--mem 1G] [--time 30m] -- CMD` runs CMD under bubblewrap (the AppArmor
   `bwrap` profile, see "Codex sandbox" in [the host and its agents](#2-the-host-and-its-agents)):
   - **Filesystem:** the repo at `/work` (rw), a scratch HOME `/home/sandbox` and `/tmp` from
     `~/sandbox/.scratch/OWNER__REPO/` (pip/npm/cargo/go caches live there; it's wiped on re-fetch), the repo's `.git` read-only (so the code can't plant a `core.fsmonitor` or hook that a later `git` on the host would run; both are bound by an `O_NOFOLLOW` fd, so a `.git` symlink can't redirect the mount),
     read-only `/usr` with `/usr/local/{bin,sbin}` hidden, and a short allowlist of `/etc` files (TLS roots,
     loader cache, time zone). It also gets a generated `passwd`/`group`/`hosts`. Nothing under `/srv`, `/opt`, `/root`,
     `/home`, the rest of `/etc`, other `~/sandbox` repos or the metadata is mounted. The environment is cleared.
   - **Namespaces:** new user, PID, IPC, UTS, cgroup and network namespaces, all capabilities dropped,
     `--new-session` (no TIOCSTI into the agent's terminal), `--die-with-parent`. `sudo` can't work in it
     (no-new-privs, and no sudoers or setuid helpers it can reach).
   - **Network:** the sandbox's network namespace only has `lo`, so with `--net off` (the default) nothing
     leaves the sandbox: no route, so no DNS, no egress, no metadata endpoint. With `--net on` the namespace
     stays the same. Only `lib/sandbox_relay.py` (inside, 127.0.0.1:3128) forwards to a Unix socket that's
     bind-mounted in. Behind it, `lib/sandbox_net.py` (outside, a thread of `ra-sandbox`) is an HTTP CONNECT/
     plain-HTTP proxy. It resolves the name itself and connects only if every address is public
     (`ipaddress.is_global`, IPv4-mapped/NAT64 unwrapped) and the port is 80 or 443. It connects to the
     address it checked. So 169.254.169.254 / `fd00:ec2::254`, the VPC (incl. its DNS), this host's
     localhost services (MCP servers) and every other private range are refused, whatever the spelling
     (`0xa9fea9fe`, octal, a DNS name pointing there). `http(s)_proxy` and npm's proxy settings point at
     the relay; pip, npm, git, curl, cargo and go all use them. Each decision is logged to `.scratch/…/net.log`
     (control characters escaped, hosts must be a DNS name or IP literal, so the sandbox can't forge log lines)
     and counted at the end of the run. The proxy runs in ra-sandbox's process, outside the run's cgroup, so it
     caps what the sandbox can make it hold: 32 connections at once (more are closed and counted) and 20 s for a
     whole request head.
   - **Limits:** with the agent's systemd user manager (lingering, enabled by `agentctl install`), each
     run is a `systemd-run --user --scope` with `MemoryMax=--mem`, `MemorySwapMax=0`, `TasksMax=1024`
     and `CPUWeight=50`, so a build can't push the chat or Remote Control into swap. Without the user
     manager, ra-sandbox falls back to `RLIMIT_DATA` = `--mem` per process (not in total) and `RLIMIT_NPROC` =
     the agent user's current task count + 512 (a fork bomb stops there). Always: `RLIMIT_CPU` = `--time` × CPUs
     (it sums a process's threads; a safety net, the wall clock is the real limit), no core dumps, stdin is
     `/dev/null`, and the wall-clock `--time` (default 30 min) after which the whole process group is killed (exit 124).

Why a proxy and not pasta/slirp4netns or nftables: no root, no extra package, and the rule is "public
addresses only", not just "not 169.254.169.254". pasta/slirp4netns would need their own egress filter
for the metadata endpoint and the host's loopback. A host-wide nftables rule can't tell sandbox traffic
from the agent's own (same uid), short of cgroup matching. The cost: only proxy-aware TCP to 80/443.
Raw sockets, UDP, SSH remotes and other ports don't work. Pick the step that needs the network (usually
the dependency install) and run the build and tests with `--net off`.

What it doesn't cover: kernel bugs in user namespaces (bwrap shares the host kernel), CPU/disk exhaustion
beyond the limits above (the repo dir and scratch are on the data volume; there is no quota), and the
agent itself carelessly reading a planted symlink or copying output back into a tier-0 repo (the review
lists symlinks and the instructions say not to). Native builds use `build-essential`, installed by
`agentctl install`. Runtimes not in `/usr` (a newer Node, Rust) go into the scratch HOME from inside the
sandbox with `--net on`. The 2 GB swap file (`ensure_swap`) is already there for builds and the agents together.
The rules reach Telegram chats, scheduled tasks and dev jobs, but not Remote Control sessions (they only
get the owner's `INSTRUCTIONS.md`). In Codex chats an exec-policy rule runs `ra-sandbox` outside Codex's own sandbox (bwrap can't nest, and
`~/sandbox` isn't a Codex writable root). A running `ra-sandbox run` counts as busy for `agentctl idle-check`.

Lingering is a wider change than ra-sandbox needs: the agent's user manager starts at boot, so the agent (or
an injected prompt) could enable `~/.config/systemd/user` units or timers that start with the host, and
`systemd-run --user` processes run outside `remote-agent-chat.service` (not stopped by its restart) and without a
dev job's `RA_CLI_GUARD` PATH. That's no new privilege (same uid, same files), only persistence: the same
"a script that runs it" gap as crontab-like tricks. Check `systemctl --user list-unit-files --state=enabled`
as the agent if in doubt.

Later option, not built: `ra-sandbox run --remote` on a throwaway CodeBuild build (more RAM, nothing of
the host at all). The deployer's CodeBuild project has prod-apply rights, so this would need its own
project, role (no permissions beyond logs) and source upload. That's a new deployer-stack change for a laptop apply.

### Tracing

Who asked for what, what it cost and what the agent did with the root tools, as JSON lines on the data volume.
This is the one place the schema is written down (`v: 1` on every event); `host/lib/tracing/tracing.py` writes the
agent-side events, the root tools write theirs with `ra_common.trace` (their [shared
code](#root-tools-shared-code-ra_common); they run as `python3 -I`, so they can't import `host/lib/tracing/tracing.py`).

```mermaid
flowchart LR
  req["Telegram message / scheduled task / dev job"] --> tid["trace_id t_&lt;16 hex&gt;<br/>(bridge, task runner, dev-job runner)"]
  tid -->|"RA_TRACE_ID"| pc["provider_chat → claude / codex<br/>→ their Bash / shell tools"]
  pc -->|"sudo (env_keep RA_TRACE_ID RA_CHAT_ID RA_CONV_ID RA_ACCOUNT)"| root["ra-email · ra-mail · ra-drive · ra-calendar · ra-repo · ra-app · ra-github (root)"]
  pc --> tg["tg-send (agent)"]
  pc -->|"Claude hooks · Codex exec --json"| tools["/srv/agent/traces/tools/DATE.jsonl<br/>agent-writable"]
  tid --> turns["/srv/agent/traces/turns/DATE.jsonl<br/>agent-writable"]
  tg --> turns
  root --> actions["/srv/agent/traces/actions/DATE.jsonl<br/>root:root 0755, files 0644"]
```

**trace_id.** `t_` + 16 hex, new for every Telegram chat turn (a "Continue with" handoff gets its own, with
`fallback: true`), every scheduled task run (its fallback run shares the id) and every dev job (all dev and
review turns of the job share one, kept in the job file). The bridge and the dev-job runner pass it to
`provider_chat` as `RA_TRACE_ID`; the CLI and its shell tools inherit it (Codex's default environment policy only
drops `*KEY*`/`*SECRET*`/`*TOKEN*` names, and its exec-policy `sudo ra-*` rule runs the command with that
environment). sudo resets the environment, so agentctl's sudoers file has
`Defaults!REMOTE_AGENT_TOOLS env_keep += "RA_TRACE_ID RA_CHAT_ID RA_CONV_ID RA_ACCOUNT"` (`RA_CHAT_ID`: the chat
an approval goes back to, see "Email to anyone else"; `RA_CONV_ID` / `RA_ACCOUNT`: the conversation a request
came from, see [Owner decisions reach the agent](#owner-decisions-reach-the-agent)), scoped to the root tools (checked with
`visudo -c` before it replaces the old file, as before). The id only correlates: the agent can set any value, so
the tools accept only `t_` + 8–32 hex and record anything else, or nothing (you running `sudo ra-email` in an
SSM shell, a Telegram approval run by the bridge), as `null`. Nothing fails without it.

**Files.** One file per day, named by the America/Los_Angeles date (a root tool that already looked up the
owner's zone, `ra_common.owner_tz`, uses that one); `ts` is local time in that zone with its
offset, to the millisecond. All of them are on the persistent EBS volume, created by `agentctl install`:

| Directory | Owner | Written by | Holds |
|---|---|---|---|
| `/srv/agent/traces/turns/` | agent, 0755 | bridge, task runner, dev-job runner, tg-send, agent-tasks (agent user) | `turn` events; tg-send's, agent-tasks' and `/devchat`'s `action` events (`writer: "agent"`) |
| `/srv/agent/traces/actions/` | root:root 0755, files 0644 | ra-email, ra-mail, ra-drive, ra-calendar, ra-repo, ra-app, ra-github (root) | `action` events (`writer: "root"`): the agent can read them but not forge, edit or delete them |
| `/srv/agent/traces/tools/` | agent, 0755 | Claude's tool hook, Codex's stream tracer (agent user) | `tool` events, one per tool call (denied and unfinished ones too); `.pending/` holds Claude's start markers |
| `/srv/agent/traces/warehouse/` | agent, 0755 | `agentctl traces build` (agent user) | `warehouse.duckdb` + dbt `target/`, `logs/`: derived tables, rebuilt from the JSONL each run, not pruned (see "Analytics") |

Kept 90 days: `agentctl idle-check` (every 5 min) and `agentctl install` delete daily files whose date is older
(`tracing.py prune`, all three directories), and start markers in `tools/.pending/` older than a day. Before
that, the same two run `tracing.py flush-pending` as the agent: markers older than 6 h become `unfinished` tool
events, so a call is never dropped silently (root's prune only deletes, it never writes into agent dirs). Prune
runs as root on agent-owned dirs, so it opens each directory with `O_NOFOLLOW` and works only fd-relative
(regular files with the expected names): swapping a dir for a symlink can't point it anywhere else. A failed write never breaks anything: the bridge, job or tool goes on and prints one
warning to stderr (the tool's exit code is unchanged).

**Privacy rule: metadata only, never content.** No message or reply text, email bodies or subjects, file
contents, file names (from forwarded mail or anywhere else) or full addresses. Allowed: counts, sizes, file
extensions, recipient domains, external vs allowlisted counts, attachment count/bytes, body length, sendas
bot/me, draft/request ids, Gmail message ids, Drive path depth, provider/model/session ids, token counts and
cost. The root tools' own logs in `/srv/agent/secrets` (`email.log`, `mail.log`, `drive.log`) keep the details,
root-only, as before.

**Turn event** (`type: "turn"`), one per `provider_chat` call:

| Field | Meaning |
|---|---|
| `v`, `ts`, `trace_id`, `type` | schema version 1, local time with offset, the request's id (or null), `"turn"` |
| `entry` | `telegram` \| `scheduled` \| `mail` (forwarded-email turn) \| `jobfail` (failed dev job's investigation) \| `dev_job` |
| `role`, `round` | dev jobs: `dev` \| `review`, review round (0 = the first dev turn); null otherwise |
| `task_id`, `job_id` | the scheduled task's or dev job's id; null otherwise |
| `provider`, `account`, `model` | agent (`claude`, `codex`), `personal` \| `work`, model if known (Claude: the `modelUsage` entry that cost most; Codex: `codex_model` if set) |
| `session_id` | the CLI's conversation id |
| `duration_ms`, `num_turns`, `total_cost_usd` | from Claude's result JSON; null for Codex |
| `wall_ms` | wall time of the call measured by the caller (every provider) |
| `usage.input_tokens`, `usage.output_tokens`, `usage.cache_read_input_tokens`, `usage.cache_creation_input_tokens` | token usage (OpenTelemetry GenAI `gen_ai.usage.input_tokens` / `output_tokens` / …). Claude: its `usage` (input excludes cache reads); Codex: `turn.completed.usage`, `cached_input_tokens` as cache reads (its input *includes* them), no cache creation. Not yet checked live: on a resumed Codex thread this may be the thread's running total rather than the turn's, so check before summing Codex turns |
| `outcome`, `reason` | `ok` \| `error` \| `limited` \| `aborted` (/new or job cancel; reason `new`, or `stopping` when the bridge stopped mid-turn); reason e.g. `timeout`, `provider_error`, `start_failed` |
| `fallback` | true when this call is the chat-fallback agent after a usage limit (handoff or task fallback) |
| `message_chars`, `attachments` | length of the prompt the caller sent, files attached (Telegram: 0 or 1) |
| `queue_ms`, `slot_wait_ms`, `concurrency` | chat bridge turns: ms from the message reaching the bridge to its turn starting (first call of a turn only), the part of that spent waiting for a free slot (the `MAX_TURNS` cap, the task reservation or a read-only turn) rather than for the same chat's earlier turns, and how many turns ran at its start, itself included; null for dev jobs |

The provider.sh maps its CLI's output to these keys in an optional `"metrics"` object on the `provider_chat` line
(`claude_chat_json`, `codex_parse`), so the callers stay provider-neutral. A dev-job or chat turn whose line has `"limited": true` is `limited`.

**Action event** (`type: "action"`), one per root-tool run (and per tg-send, per `agent-tasks` run, and per
`/devchat here|off` the bridge carries out):
`{v, ts, trace_id, type, writer: root|agent, tool, action, outcome, reason, meta}`.

- `action`: `email.send`, `email.propose`, `email.discard`, `email.sendas`, `email.approval` (a refused tap),
  `email.test`, `email.<owner command>`; `mail.list`, `mail.show`, `mail.mark_read`, `mail.archive`, `mail.setup`;
  `drive.ls`, `drive.find`, `drive.info`, `drive.get`, `drive.put`, `drive.mkdir`, `drive.mv`, `drive.copy`,
  `drive.trash`, `drive.share_request`, `drive.link_request`, `drive.share` / `drive.link` (an approved request
  carried out), `drive.share_discard`, `drive.discard`, `drive.list_pending`; `tg.send_file`;
  `tasks.create`, `tasks.followup`, `tasks.list`, `tasks.cancel`, `tasks.chats`, `tasks.move` (tool `agent-tasks`,
  writer `agent`; refused before the Lambda: reason `read_only`, `followup` or `no_chat`); `devchat.set`,
  `devchat.off` (tool `bridge`, its own new trace id; refused: `private_chat`); `chat.idle_notice` (tool
  `bridge`, its own new trace id: meta `mode` `edit` (appended to the last reply) or `send` (the silent
  fallback message, reason `no_message`, `too_old`, `too_long` or `edit_failed`; `error` when that send failed)); `bridge.drain` (tool `bridge`, the
  bridge stopping: meta `running`, `interrupted`, `chat`, `task` counts and `waited_ms`; reason `interrupted` when a
  turn was still running; those turns' own events say `aborted` / `stopping`); `dev_job.check` (the runner's
  repo check after a sync turn, the job's trace id: `ok`, `error` with reason `failed` / `timeout` /
  `start_failed` / `uncommitted` / `cancelled` / `job_timeout`, `refused`/`no_check`) and `dev_job.verdict` (how a review's verdict was read: `ok`, or
  `error`/`no_verdict`) (tool `dev_job`).
- `outcome`: `ok` \| `pending_approval` (a draft or share request now waits for your tap) \| `refused` (exit 3) \|
  `error` (exit 1). `reason`: a coarse code (`recipient`, `rate_limit`, `blocked_file`, `approval`, `not_setup`,
  `too_large`, `network`, `api`, …) matched on the error with paths, quoted values and addresses blanked
  first (so a file name or address can't pick the code); the text itself is never stored. Recipient domains are
  kept only when they look like hostnames, `--export` only when it looks like a format. The writer sets 0644 on the
  day's file whatever the caller's umask.
- `meta` examples: email: `recipients`, `recipient_domains`, `external`, `temp_allowlisted`, `body_bytes`,
  `html`, `attachments`, `attachment_bytes`, `attachment_exts`, `sendas`, `draft_id`, `via`
  (`cli` \| `telegram_approval`); mail: `shown`, `ignored`, `id`, `attachments`, `saved`, `saved_bytes`;
  drive: `size`, `ext`, `ref_depth`/`to_depth`/`dest_depth`, `role`, `recipient_domains`, `request_id`;
  tg-send: `ext`, `bytes`, `kind`, `caption_chars`; agent-tasks: `task` (id), `tasks`, `chats` (counts);
  devchat: `replaced`; dev_job: `job_id`, `round`, `attempt`, `exit_code`, `duration_ms` (check), `source`,
  `verdict` (verdict).

**Tool event** (`type: "tool"`), one per tool call, in `tools/`: finished, denied, or given up on:

| Field | Meaning |
|---|---|
| `v`, `ts`, `trace_id`, `type` | 1, when the call finished (or was found denied / unfinished), the request's id (null in Remote Control sessions and SSM shells), `"tool"` |
| `provider`, `session_id` | `claude` \| `codex`; the CLI's conversation id, the same as the turn event's `session_id` |
| `tool_use_id` | Claude's `toolu_…` id; Codex's item id (`item_3`, unique within a session only) |
| `tool_name`, `kind` | the CLI's tool name (`Bash`, `Edit`, `mcp__nitan__discourse_search`; Codex: `command_execution`, `file_change`, `web_search`, `mcp__<server>__<tool>`); `shell` \| `file` \| `mcp` \| `web` \| `agent` \| `other`, so both CLIs can be counted together |
| `duration_ms` | Claude: its own `duration_ms` if the hook input has one, else PostToolUse minus PreToolUse; Codex: `item.started` to `item.completed` (null if there was no start item); null for `denied` and `unfinished` |
| `outcome`, `reason` | `ok` \| `error` (Claude: PostToolUseFailure or an interrupted Bash; Codex: failed status, non-zero exit code or an MCP error; reason `interrupted` or null) \| `denied` (never ran; reason `classifier`: auto mode's classifier (Claude's PermissionDenied hook), `permission`: a permission prompt nobody approved (Claude) or Codex's approval policy declined it, `blocked`: no result and no prompt, so a deny rule or another hook stopped it (Claude, decided at Stop)) \| `unfinished` (reason `unfinished`: started, no result ever came: session ended or killed mid-call, Codex stream ended before `item.completed`). Reasons are fixed codes; the classifier's or user's text is never stored. Events before this change may have Codex's old reason `declined` with `error` |
| `input_chars`, `response_chars` | size of the tool input (JSON) and of the response / error / command output in characters; never the text |
| `meta` | shell: `program` (first program that isn't `cd`/`export`/…), `programs` (each simple command's program, up to 10), `command_chars`, `background` (Claude), `exit_code` (Codex); file: `ext`, `depth` (Claude) or `files`, `exts`, `changes` (`{add, update, delete}` counts, Codex); mcp: `mcp_server`, `mcp_tool`; agent: `subagent_type`; `in_subagent` when a Claude subagent made the call |

Program names, never arguments: `sudo ra-email --to …` is `ra-email`, `X=1 timeout 5 git push` is `git`,
Codex's `bash -lc '…'` wrapper is unwrapped. `tracing.shell_programs` is a small quote-aware scanner, not a
shell: operators, `#` comments and heredoc markers count only outside quotes, heredoc bodies are dropped (any
delimiter form: `<<EOF`, `<<\EOF`, `<<'END-OF-FILE'`, `<<-`), redirection targets and array assignments are
skipped, and wrapper options (`sudo -u x`, `xargs -a f`) are matched against a known list. It fails closed,
and the name check below backs that up:
- text it can't parse (an unbalanced quote, a `<<` without a delimiter) is `["(other)"]`;
- an unknown wrapper option makes that command `(other)`;
- a name is written down only if it is a shell builtin, one of this repo's tools or on `PATH`, else `(other)`;
- a path outside the system bin dirs (`/usr/bin`, `~/.local/bin`, `.venv/bin`, …) is `(path)`, because a
  script's name can be a file name.

Known limits: commands inside `$(…)`/backticks aren't listed; a real program name used where the scanner
expects a command (e.g. a `case` pattern that happens to be `ls`) would be recorded as that program, never as
any other word. Grep/Glob patterns, WebFetch URLs and search queries are content and are not stored.

- **Claude:** `providers/claude/tool_hook.py` (markers: `lib/tracing/tool_markers.py`), a hook on PreToolUse, PostToolUse, PostToolUseFailure,
  PermissionRequest, PermissionDenied, Stop, SubagentStop and SessionEnd (matcher `*`, 10 s timeout) that `provider_install` adds to the main account's `settings.json` (idempotent: only its
  own handler is added or updated, everything else stays; `agent_settings.tool_trace = "off"` takes it out). A
  alt account's `settings.json` is a symlink to it, so every account and Remote Control session gets it. Pre
  writes a start marker to `tools/.pending/<tool_use_id>` (start time plus the event's metadata: session,
  subagent id, tool name, kind, meta; never input), Post takes it and writes the event. Calls without a result
  are written down from their marker: PermissionDenied writes `denied`/`classifier` at once (and leaves a `done`
  stub so a later PostToolUseFailure isn't counted twice); PermissionRequest notes "asked" on the marker; Stop
  (and SubagentStop for a subagent's calls) turns the agent's leftover markers into `denied` (`permission` if a
  prompt came up, else `blocked`); SessionEnd turns the session's rest into `unfinished`, and `flush-pending`
  catches sessions that died without one. A Post that never fired because the hook itself failed would read
  as `blocked`: a known limit. It prints nothing, exits 0 on any
  error and the settings command ends in `|| true`, so a trace can never block or fail a tool call (Python's
  exit 2 would block one, e.g. while a deploy swaps `/opt/remote-agent`). About 55 ms per hook run, mostly Python
  startup.
- **Codex** has no hooks: `provider_chat` pipes `codex exec --json` through `providers/codex/tool_trace.py`, which
  copies every line out first and then records `command_execution`, `file_change`, `mcp_tool_call` and
  `web_search` items (codex's exit code is kept; plain `cat` if the tracer is off or can't start). Interactive
  `codex` in tmux (`make attach`) isn't traced.

**Joining.** A tool event belongs to the turn event with the same `trace_id` and `session_id` (a dev job's
turns share one trace id, and `session_id` tells its dev and review sessions apart). Remote Control sessions
have no trace id or turn event: group their tool events by `session_id`.

#### Analytics (DuckDB + dbt)

A small warehouse over the JSONL, rebuilt from the files on every run: `agentctl traces build|report|sql`
(as the agent user, `host/lib/tracing/trace_analytics.py`) runs the dbt project in `host/analytics/`.

```mermaid
flowchart LR
  turns["turns/*.jsonl"] --> st["stg_turns"]
  turns --> sa["stg_actions<br/>(tg-send's, writer agent)"]
  actions["actions/*.jsonl"] --> sa
  tools["tools/*.jsonl"] --> sc["stg_tool_calls"]
  st --> f["fct_traces<br/>one row per trace_id"]
  sa --> f
  sc --> f
  st --> m["mart_daily_agent_metrics<br/>one row per local day"]
  sa --> m
  sc --> m
  f --> m
  m --> r["agentctl traces report<br/>(Telegram text)"]
```

- **Staging** (`staging.*`): `read_json(…, union_by_name = true)` with an explicit column list per directory
  (`macros/read_traces.sql`), so a key no event has yet is NULL and a new one is ignored; malformed lines
  are skipped; a directory without any `*.jsonl` (no `tools/` yet) is an empty table of the same shape.
  `event_date` is the local (America/Los_Angeles) date from `ts`, the same as the file name. Codex's
  `input_tokens` lose the cache reads they include, so `input_tokens` means the same for both CLIs (the
  "running total on a resumed thread" caveat above still applies). `stg_actions` is `actions/` plus the
  tg-send events in `turns/`. Its `writer` comes from the directory, never from the event, and `turns/`
  contributes only tg-send's own `tg.*` actions, so a line the agent writes there (an `email.send` claiming
  `writer: "root"`) counts nowhere: root action numbers come only from the root-owned `actions/`. Rows
  without a parsable `ts` or their key fields (provider/outcome, action/outcome) are dropped in staging, so one
  bad line in an agent-writable file can't stop the marts from building.
- **`marts.fct_traces`**: one row per non-null trace id (Remote Control and SSM events have none): entry,
  first provider, turns, summed cost and tokens, `duration_ms` (summed turn wall time), tool calls and
  failures, action counts (`action_counts` map, emails sent / waiting for approval, refused, failed),
  `outcome` = the last turn's (`no_turn` if only actions or tools were seen, e.g. a job still running),
  `hit_usage_limit`, `used_fallback`.
- **`marts.mart_daily_agent_metrics`**: per day: requests by entry, turns, cost, tokens, p50/p95 latency
  (turn `wall_ms`, all and Telegram only), error / usage-limit / fallback rates (per turn), tool calls and
  failure rate (Remote Control's included), action counts by type (map), refused/failed actions, and the share
  of emails needing approval (drafts proposed for a tap / those + direct sends; an approved draft's own
  `email.send` isn't counted twice). Rates are NULL on a day with nothing to divide by; the report re-divides
  the sums for its window and takes percentiles from `stg_turns` (they don't add up across days).
- **Tests** (`dbt build` runs them): not_null/unique on `fct_traces.trace_id` and `metric_date`, not_null on
  the keys and outcomes, accepted_values on every outcome/entry/kind. Accepted_values only *warn* (the report
  shows "Data checks: N warnings"): a newer event schema must not stop the marts from building.
- **Install**: `agentctl install` (every deploy) runs `trace_analytics.py install` as the agent: a venv at
  `~/.local/share/remote-agent/analytics/venv` built with `pip --require-hashes --no-deps --only-binary=:all:`
  from `host/analytics/requirements.txt` (dbt-duckdb 1.11.1, dbt-core 1.11.17, duckdb 2.0.1; dbt-core 1.12
  needs a parser wheel with no linux arm64 build). The file's sha256 is stamped in the venv, so it is only
  rebuilt when the lock changes (~20 s) or when `venv/bin/python` now runs another Python minor version
  than it was built for (the venv is on the data volume, the system python on the rebuilt root volume; the
  stamp records both); a failure is a warning, never a failed deploy. Re-lock with
  `.venv/bin/pip-compile --generate-hashes --strip-extras --no-header --allow-unsafe --output-file
  host/analytics/requirements.txt host/analytics/requirements.in`.
- **Small box**: one dbt thread, DuckDB `memory_limit` 256 MB (`RA_DUCKDB_MEMORY`), 1 thread, spill to
  `warehouse.duckdb.tmp`, `nice 10`; no extension downloads (json/icu/parquet are built in), no dbt
  telemetry or version check. A build of a day of real traces: ~5 s, ~170 MB peak RSS.
- **Disk**: the venv ~190 MB in the agent's home; `/srv/agent/traces/warehouse/` (agent 0755, made by
  `agentctl install`, not pruned) holds `warehouse.duckdb` (a few MB for 90 days), dbt's `target/` (~2 MB)
  and `logs/` (capped at 1 MB per file). The dbt project in `/opt/remote-agent/analytics` is never written to.
- **Concurrency**: builds take an exclusive `flock` on `warehouse/.lock`, `report`/`sql` a shared one; `sql`
  opens the database read-only.
- **Sandboxes**: everything `agentctl traces` writes is under `warehouse/` (lock, database, spill, dbt
  target/logs; nothing in `$HOME`). Codex's workspace-write sandbox gets it with `--add-dir`
  (`lib/common.sh warehouse_dir`), so a Codex chat or scheduled task can run the report.

Nothing is scheduled by default; README, "Reading traces", shows how to have a weekly report sent.

## 3. Telegram message routing

One bot does everything. Every slash command is in one table per component: the Lambda's `COMMANDS`
(`handler.py`: answered there, queued for the bridge, or queued only while the host runs) and the bridge's
`COMMANDS` (`telegram_bridge.py`: all answered on arrival). `tests/test_wake_bot_tasks.py` checks that every
command in `/help` is routed and that the two tables agree. Unknown commands get "Unknown command, send
/help" from the Lambda straight away.

```mermaid
flowchart TB
  in["Telegram update<br/>(webhook to /telegram)"] --> auth{"secret header OK<br/>and user on allowlist?"}
  auth -->|no| deny["'Not authorized, your ID is N'"]
  auth -->|yes| kind{"what is it?"}
  kind -->|"button tap task:…"| cb["task Confirm / Cancel<br/>enable or delete schedule"]
  kind -->|"button tap chat:…"| chatcb["Continue with fallback → queue command<br/>Wait → just acknowledge"]
  kind -->|"button tap email:… / sendas:… / drive:… / app:… / calendar:…"| emailcb["sign the email approval, Bot/Me choice, Drive share,<br/>app request or calendar change (HMAC)<br/>→ queue for the host's ra-email / ra-drive / ra-app / ra-calendar"]
  kind -->|"button tap repo:…"| repocb["check the stored proposal, create the private repo + deploy key on GitHub<br/>→ queue {repo_created} for ra-repo (clone)"]
  kind -->|"lambda: /sendas"| sendas["Bot / Me buttons<br/>(+ status request to the bridge if running)"]
  chatcb --> q
  emailcb --> q
  kind -->|"lambda: /wake /status /sleep /help /deploy"| hostcmd["Lambda handles it<br/>EC2 start / describe / stop"]
  kind -->|"lambda: /bill"| billcmd["Lambda handles it<br/>Cost Explorer: month to date<br/>by service + forecast"]
  kind -->|"lambda: /tasks /cancel /at /every"| taskcmd["Lambda handles it<br/>EventBridge Scheduler"]
  kind -->|"bridge-if-up: /host /usage"| hoststate{"host running?"}
  hoststate -->|no| hostno["Lambda replies 'is stopped; /wake'<br/>nothing queued, no wake"]
  hoststate -->|yes| q
  kind -->|"unknown /command"| unknown["'Unknown command, send /help'"]
  kind -->|"text, photo/document, bridge: /new /agent /jobs /job /stopjob"| q["SQS chat queue"]
  q --> state{"host state?"}
  state -->|running| done["bridge picks it up"]
  state -->|stopped| start["start instance<br/>'waking it'"]
  state -->|stopping| later["async: wait for stopped,<br/>then start"]
```

```mermaid
sequenceDiagram
  autonumber
  participant U as You (Telegram)
  participant T as Telegram API
  participant L as Lambda
  participant Q as SQS
  participant E as EC2
  participant B as Bridge (host)
  participant A as Agent (claude -p)

  U->>T: "what changed in my-vault today?"
  T->>L: webhook (secret header)
  L->>Q: queue message
  L->>E: describe instance
  alt host stopped
    L->>E: start instance
    L-->>T: "aws-agent was asleep, waking it"
    Note over E,B: about 1 to 2 minutes to boot
  end
  B->>Q: long poll (20 s)
  Q-->>B: message
  B->>T: typing...
  B->>A: provider_chat(conversation id), message on stdin
  A-->>B: {"session_id", "text"}
  B->>T: reply to your message
  T-->>U: answer
```

Inside the bridge, a main loop keeps commands fast while agent turns run (up to 30 min each), and two workers
run turns of different chats at the same time:

```mermaid
flowchart LR
  q["SQS chat queue"] --> main["main loop<br/>long poll"]
  main -->|"every /command: /new /agent /where /chats /devchat /host /usage /jobs /job /stopjob,<br/>stay / New conversation / /chats number / Retry taps (delete, answer now)"| tg["Telegram reply"]
  main -->|"chat text, Continue-with taps, tasks<br/>(kept in SQS while waiting)"| pending["pending, oldest first"]
  main -->|"after each poll: forwarded-email and<br/>failed-job spools (in memory)"| pending
  main -.->|"/new: kill that chat's running turn,<br/>drop its waiting messages"| worker
  pending -->|"pick(): one turn per chat,<br/>at most MAX_TURNS = 2"| worker["workers<br/>(MAX_TURNS threads)"]
  worker -->|"delete, then provider_chat<br/>(own process group)"| tg
```

- `/new [agent] [message]` takes effect at once, even mid-turn: there's one current conversation per chat, so the
  bridge kills that chat's running chat turn (`provider_chat` runs in its own process group; the worker
  sees the turn was aborted and sends and saves nothing from it), deletes that chat's waiting chat
  messages and "Continue with" taps from SQS, resets the chat (agent, conversation, history, stalled
  message; the old conversation is parked, reachable by reply) and replies "🆕 New conversation" + "Agent: X"
  ("Reply to an old message to go back to it." when the old one had anything, "Stopped the unfinished reply."
  if one was killed). A
  message after `/new` becomes the next turn. Sent as a reply, `/new` passes the quote to the new conversation
  as context: its message is queued with `here` (no reply-switch back), and a bare `/new` (or bare `/here`)
  keeps the quote in the chat state (`carry`) for the next message, used once. The chat queue is a standard SQS queue (no ordering), so
  `/new` goes by SentTimestamp: it stops and drops only what was sent before it, and its time is kept in the
  chat state (`new_at`). A message sent before the latest `/new` but delivered after it is dropped; an
  older `/new` delivered late changes nothing; a message sent after the `/new` that the worker had already
  started is restarted in the new conversation instead of being lost. A killed turn whose output pipes
  stay open (a detached child) is given up on after 10 s, so the worker can't hang. Scheduled task runs aren't conversation and are left alone,
  and background dev jobs run in their own service.
- `/agent` reads the chat state under the same lock as `/new` and the worker, so it's right straight
  after a `/new`.
- After each poll the main loop also reads two spools: forwarded email with an owner's note
  (`lib/chat/mail_turns.py`) and failed dev jobs (`lib/devjobs/job_failures.py`, [Background dev jobs](#background-dev-jobs)).
  Each becomes one task-like turn (never aborted by `/new`, the task idle clock); a failed job's turn
  resumes the conversation that queued it when it can. Its `Retry` button (`chat:retry:<job id>`) is answered
  on its own thread (the branch lookup asks GitHub) and re-queues the job once.
- Chat turns get `RA_CONV_ID` (the conversation they run in) next to `RA_CHAT_ID`: `agent-dev` stores it as
  the job's origin.
- Every message to an agent (chat turns, handoffs, task prompts) starts with a fresh
  `[Now: Tuesday 2026-11-24 18:29 America/Los_Angeles]` line. `RA_INSTRUCTIONS` has the time too, but
  Codex applies its `developer_instructions` only when a conversation starts, so a resumed Codex chat
  would otherwise see the time the conversation began. The line isn't stored in the fallback history,
  and a reply that echoes it has it stripped.

- `/host` reads `/proc`, disk usage and load, dev jobs (`lib/devjobs/dev_jobs.py`), the deferred-restart flag and
  the idle auto-stop estimate (`lib/host_status.py`). The Lambda only forwards it while the host runs.
- `/usage` (`lib/usage_limits.py`) runs each chat provider's optional `providers/<name>/usage.py` in parallel
  (10 s HTTP timeout, on its own thread so the main loop keeps polling): Claude asks
  `api.anthropic.com/api/oauth/usage`, Codex `chatgpt.com/backend-api/wham/usage` (falling back to the last
  `rate_limits` in `~/.codex/sessions`), each with the CLI's own stored token, read-only. Only percentages,
  windows, reset times and the plan name are shown; tokens, e-mail and account IDs never leave the module.
  Like `/host`, the Lambda only forwards it while the host runs.
- Waiting messages stay in SQS (not deleted) and are re-received every 60 s visibility timeout; the bridge
  matches them by MessageId and keeps the newest receipt handle. If the bridge restarts, they come back and
  still run. A message is deleted just before its turn starts, so a crash mid-turn never replays it.
- **Concurrency** (`Bridge.pick`, `telegram_bridge.MAX_TURNS`): each chat is one lane. A chat's turns of every
  kind (messages, taps, its scheduled tasks) run one at a time in SentTimestamp order, and a newer message never
  passes an older one of the same chat; different chats run at the same time, at most `MAX_TURNS` (2) turns in
  all (one constant: 3 is a one-line change once memory allows). Task-kind turns (scheduled tasks, follow-ups,
  forwarded-email, failed-job and decision turns) use at most `TASK_TURNS` (`MAX_TURNS - 1`) slots, so the
  last one is always free for an owner's chat. A failed job's investigation (read-only, [Read-only
  turns](#read-only-turns)) runs alone: it starts only when nothing else runs and nothing starts beside it,
  because root treats every process in the bridge's service as part of it. Dev jobs stay in their own
  service, one at a time.
- **Per-chat state:** the running turns are a map chat → Turn. `/new`, the stay button, `/chats`, the idle
  notice and albums look only at that chat's turn; commands are still answered at once by the main loop.
  Chat state (`telegram-chats.json`) is written under one lock by every thread.
- **Tracing:** each turn event carries `queue_ms`, `slot_wait_ms` and `concurrency` ([Tracing](#tracing));
  the journal has a "turn started in chat … : n/2 running, waited …" line per turn. `/host` shows the running
  turns and the waiting messages.
- **Busy host:** `agentctl idle-check` counts the bridge's running turns (its `provider_chat` children, read from
  `/proc` by root: `ra_common/turn.py` `bridge_turns`) as activity, and `sudo ra-sleep` refuses while another
  chat's turn runs (`--force` overrides), like a dev job.
- **Stopping** (deploy restart, power-off): SIGTERM reaches only the bridge (`KillMode=mixed`). It stops polling
  and starts nothing new (waiting messages stay in SQS for the next bridge), gives running turns 90 s
  (`DRAIN_SECONDS`; `TimeoutStopSec=130` covers it with the last SQS poll) and sends "⚠️ Reply interrupted" to
  each chat whose turn is still running ("Send your message again"; a task runs at its next time).
  `agentctl install` logs how many turns were running before it restarts the bridge.
- **Shared files:** two turns may work in the same git checkout or memory file. `agent-tasks.md` tells the
  agent to run git changes under `flock /tmp/ra-git-<repo>.lock` and retry on `index.lock`, and to re-read a
  memory file right before a small edit. The CLIs' own account dirs were already shared by Remote Control,
  bridge turns and dev jobs running side by side; the host's own writes into them are atomic
  (`codex_ensure_rules`: temp file + rename) or install-time only (`mcp_sync`, skills).
- Commands are deleted on receipt and answered. `/new <message>` instead stays in SQS as the pending turn
  for `<message>`; if the bridge restarts before it runs, the `/new` is simply done again.

The bridge keeps each chat's conversations in `~/.local/state/remote-agent/telegram-chats.json` and
continues the current one with `--resume` until you send `/new` or reply to another one's message
([Conversations](#conversations-reply-to-switch)). Next to it, each chat keeps its last 10 messages
(user and agent, each cut to 1500 characters) for a usage-limit handoff.

### Files (photos and documents)

```mermaid
flowchart LR
  you["you: photo / document<br/>(+ caption)"] --> lam["Lambda: owner check,<br/>largest photo size, ≤ 20 MB"]
  lam -->|"file_id, name, mime, size,<br/>caption (no bytes)"| q["SQS chat queue"]
  q --> br["bridge worker"]
  br -->|"getFile + download<br/>(bot token)"| disk["~/files/YYYY-MM-DD/name<br/>0700 dirs, 0600 files"]
  br --> feat{"agent has the feature?<br/>(provider_features)"}
  feat -->|no| hint["'saved, but X can't read images:<br/>/new Y'"]
  feat -->|yes| agent["provider_chat: path + caption +<br/>untrusted note (codex: --image)"]
  agent -->|"tg-send FILE"| out["sendPhoto / sendDocument<br/>to the owner's chat only"]
```

- The Lambda never touches file bytes; it queues only Telegram's `file_id` and metadata. Telegram's 20 MB
  `getFile` limit is checked there (from the update's size) and again by the bridge while downloading.
- **Albums:** Telegram sends each photo of an album as its own update with a shared `media_group_id`, which the
  Lambda passes on. The bridge's worker (holding that chat's lane, so no other worker takes a photo alone) waits until 1.5 s pass without another photo of that album
  (`chat_album.ALBUM_WAIT`), takes the rest of it out of the pending queue and runs one turn: every file saved, one
  `[owner sent a photo: ...]` line each, and the caption (Telegram puts it on just one photo).
- `host/lib/chat/telegram_files.py` sanitises names (last path component only, no control/bidi characters, no
  leading dot), creates files with `O_EXCL` (collisions get `-1`, `-2`...) and refuses a symlinked folder.
  Storage is persistent and never cleaned automatically; the agent deletes files when the owner asks.
- **Untrusted content:** a file (or a photo of text) can carry prompt injection like a web page. The message
  says so, and `agent-tasks.md` tells the agent to follow only the owner's own messages. The same tool rules
  apply as for any untrusted input (tasks need a Confirm tap, email goes only to the allowlist, `tg-send`
  only reaches the owner).
- **Features:** each `provider.sh` may define `provider_features` (fixed vocabulary in `telegram_files.FEATURES`:
  `images documents usage`; anything else, or no function, means unsupported). The bridge uses it to refuse
  files the current agent can't read (the file is still saved) and for `/agent`. Images also go to
  `provider_chat` in `RA_IMAGES` (codex attaches them with `--image`; Claude opens the path with Read).
  Both CLIs get `--add-dir ~/files` so they can read and delete there.
  `agent-tasks.md` names the folder by absolute path (`{FILES_DIR}`, filled in from `telegram_files.FILES_DIR`
  by `telegram_bridge.instructions()`) and tells agents to look there first (newest day first) when the owner
  mentions an earlier file without a path, not in the working directory.
- **Outbound:** `tg-send` runs as the agent user (no sudo): only files it can read, ≤ 50 MB, never
  executables/scripts (ra-email's blocked list plus shell/Python, `#!` or executable headers) or obvious
  secrets, and only to an allowlisted user's private chat (`RA_CHAT_ID` if it's on the allowlist, else the
  first `telegram_user_ids`). It reads the bot token from SSM like the bridge.

### Replies and quotes

When the owner replies to a message (or selects part of it to quote), the Lambda's `reply_of()` adds
`reply_to` to the SQS body: who wrote it (`bot`, `owner`, or `other` with a name for `external_reply` and
forwarded messages), the quote Telegram sent if any (`partial` only when the owner picked it, `is_manual`;
else the message's text or caption, capped at 4000 characters) and a media note (`[photo]`, `[file: name]`,
...). On the host, `host/lib/chat/telegram_reply.py` puts it in front of the turn's text (after a file's
description, so captions get it too), cut to 2000 characters, with a known agent's `[agent] ` label removed;
names and media notes are flattened to one line, and someone else's message is marked as context, not the
owner's instructions:

```
[Replying to the bot's message:]
> quoted line 1
> quoted line 2

<owner's new text>
```

It's context only: the Lambda and the bridge route slash commands from the owner's own `text`, never from
the quote. The chat history (cut to 1500 characters per message) stores a copy with the quote cut to 300
characters, so a usage-limit handoff still shows what the owner asked.

### Emoji reactions

The webhook's `allowed_updates` (`ALLOWED_UPDATES` in the Lambda's `handler.py`, same list in
`scripts/wake-setup.sh`) includes `message_reaction`. The Lambda's `handle_reaction()` takes only an allowlisted
user's reactions, in their private chat (chat type `private`, chat id = that user id) or in a `group` /
`supergroup` (allowed by the user, like messages; the bridge keeps only chats it knows). Anonymous reactions
(`actor_chat`, no user), channels and anyone else's are dropped. It queues
`{"reaction": {"message_id", "emoji", "old", "date"}}` with plain labels (the emoji, `[custom emoji]`,
`[paid ⭐]`). It never wakes the host and never answers; while the host is off the update waits in the queue
(1 day retention). Not in the activity log: a reaction changes nothing.

The bridge's main thread stores it in the chat state (`reactions`, `host/lib/chat/chat_reactions.py`): no turn, no
reply, not owner activity for the idle clock. The `msgs` index finds the conversation and the reacted message's
time and excerpt (bot messages keep their reply's first 60 characters). A message whose conversation is gone
goes to the current one; one that isn't indexed (a notice, a button message) is dropped. A newer update for the
same message replaces the pending one; taking the reaction off cancels it (after delivery: a "removed" line).
At most 10 per conversation, none older than 7 days. The next chat turn of that conversation gets one line each
in front of its prompt: `[owner reacted 👍 to your message from 19:24: "Booked the 9:10…"]`.

The same per-conversation list also carries the owner's decisions on the agent's requests ([Owner decisions
reach the agent](#owner-decisions-reach-the-agent)), with the same cap and expiry.

Existing installs: the Lambda checks the webhook once per cold start (async `{"webhook_check": true}`,
`getWebhookInfo`) and re-registers it with the same URL and secret when `allowed_updates` lacks a type, so a
deploy of the Lambda is enough.

Groups: Telegram sends `message_reaction` updates only to a bot that is an **administrator** of the chat (Bot
API, `Update.message_reaction`; private chats need nothing). So the owner's reactions in a group (a topic
group too) reach the agent only once the bot is made an admin there (no admin rights need to be ticked).
The bridge maps them like private ones: that group's `msgs` index, that group's conversation.

### Owner decisions reach the agent

When the owner decides on something the agent asked for (task Confirm/Cancel, follow-up Cancel, email
Send/Discard, Drive Share/Discard, calendar and ra-app Approve/Discard, repo Create/Discard, PR card
Sync/Ignore) or a deploy finishes, the conversation that asked learns the outcome (`host/lib/chat/chat_decisions.py`),
so it doesn't go on from stale state.

```mermaid
flowchart LR
  ask["agent's request<br/>(sudo ra-*, agent-tasks)"] -->|"proposed + conv/chat/account"| log["activity log<br/>(host file + Lambda bucket)"]
  tap["owner's tap / result / deploy"] --> log
  tap -->|"Lambda pushes it (chat queue)"| dec
  log -->|"bridge reads: host 15 s, bucket 5 min,<br/>a chat turn first if > 30 s"| dec["chat_decisions.py"]
  dec -->|"context line"| conv["origin conversation's next turn"]
  dec -->|"--notify-agent, failed deploy"| turn["one turn there (rate-limited)"]
```

- **Origin.** The request's own activity event carries where it came from: the root tools add
  `ra_common.activity.origin()` (`RA_CONV_ID`, `RA_CHAT_ID`, `RA_ACCOUNT`, kept through sudo; well-formed or
  left out) to every `proposed` event; `agent-tasks` sends `conv_id` and the Lambda records the same details
  (`tasks.request_origin`). A PR conflicts card's taps (source `job`) go to the conversation that queued each
  PR's dev job (`pr_sync.card_origins`). A deploy result or rollback has no request: it goes to the owner's
  current conversation. Only a routing hint (the agent sets its environment): it decides where a line goes,
  nothing else.
- **Push.** The Lambda's `activity.record()` also queues every event of `task`, `followup`, `repo`, `deploy`
  and `job` on the chat queue (`activity.push()` -> `send_to_bridge`, `{"activity_event": ev}`, the path
  reactions use; never wakes the host, waits in the queue while it's off). The bridge's main thread runs it
  through the same code (`chat_decisions.receive`): same line, same "seen" dedupe (the later read of the
  bucket adds nothing), same wake rules. An owner decision on a request the bridge hasn't seen yet reads the
  bucket first (its proposal is there). The deploy result is written to the bucket by CodeBuild, not the
  Lambda, so it comes by reading. Trace: `decision.push` action events (source, line count; refusals too).
- **Before a chat turn.** The worker reads both halves first when the bucket was last read more than 30 s
  ago (`chat_decisions.catch_up`), waiting at most 5 s (a slow S3 never holds the turn; the read finishes in
  the background). Lines are taken when the turn starts, not when its message arrived, so a message that
  waited behind another turn gets what came in meanwhile. Trace: `decision.catch_up` (ok, or error/timeout).
- **Reading.** The bridge's main loop reads this host's half every 15 s and the bucket every 5 min (and at
  start: a deploy restarts the bridge), only the objects of `task`, `followup`, `repo`, `deploy` and `job`
  (by key name), from its last read on (10 min overlap, at most 7 days back; a first run starts from now).
  Each event is handled once; state in `~/.local/state/remote-agent/decisions.json`. Cost: a few S3 LIST and
  GET calls per 5 min while the host runs, well under $0.10 a month.
- **Passive (default).** One line per request in the conversation's pending lines (`chat_reactions.add_line`:
  10 per conversation, 7 days), in front of its next turn; a later result replaces the pending line:
  `[19:55 owner approved email draft d1e2f3a4b5c6: 'to hotel@example.com: Late check-in' → sent]`. No turn,
  no message, nothing woken. The subject and result details are the agent's text, so `line_of` drops quotes,
  turns `[ ]` into `( )` and line breaks or invisible characters into spaces: a subject can't forge a line.
  The line goes to the request's chat when the bridge knows it (it has a conversation there: an allowlisted
  user talked there, so a group the owner asked from gets its own lines); an unknown chat means the owner's
  private chat. A conversation that's gone (or unknown: a scheduled run's request) means the chat's current
  one; no chat at all: dropped. A task's `deliver` / `move_chat` events (below, "When the task's chat is
  gone") are not decisions and add no line.
- **Active (opt-in).** `sudo ra-repo request NAME --notify-agent` and `sudo ra-app --notify-agent APP ...`
  record `notify: true`; a failed deploy or a rollback counts as one too. Once the outcome is final (not just
  "approved": the clone, run or send decides), the bridge queues one turn (`RA_TASK_KIND=decision`, task idle
  clock, never aborted by `/new`) that resumes the conversation with its pending lines and
  `lib/prompts/decision-wake.md`; the reply comes as "🔔 After your decision" (NO_UPDATE sends nothing). At most 6 a
  day and one per conversation per 10 min; when limited, or the conversation can't be resumed, the line waits
  for the next turn. That turn approves nothing: approvals stay the owner's taps. A group that's gone by then:
  the reply goes to the owner's private chat (`lib/chat/chat_delivery.py`, section 4 "When the task's chat is gone").

### Conversations (reply-to-switch)

`reply_to` also carries the replied-to `message_id` (messages in this chat only). The chat state
(`host/lib/chat/conversations.py`) keeps every conversation of a chat: the current one inline (the `agent`,
`account`, `session`, `history`, `stalled` keys the bridge has always used, plus `conv_id`, `title`, `created`,
`last_active`, `last_reply`, `ctx`), the others parked under `convs`, and an index `msgs`
(`message_id -> [conv_id, time]`, plus the start of the reply for bot messages: [Emoji reactions](#emoji-reactions)).
`telegram_api.Telegram.send()` returns the sent message ids, so the bridge
indexes the owner's message and every part of the agent's reply after each turn, and a scheduled run's result
(its session becomes a parked conversation titled "⏰ <summary> <MM/DD>"; a `NO_UPDATE` run sends and registers
nothing). Notices, buttons and command answers aren't indexed. Pruning: entries older than 30 days or beyond 400
per chat; a parked conversation no entry points at is dropped. An old single-session chat is migrated on first
use (it becomes the current conversation).

```mermaid
flowchart TD
  msg["owner message with reply_to.message_id"] --> idx{"msgs[message_id]"}
  idx -->|"none, current conversation, or /here"| cur["run in current conversation,<br/>quote as context"]
  idx -->|"another conversation"| ok{"agent installed, account usable,<br/>session known?"}
  ok -->|no| fb["notice: why not; run in current"]
  ok -->|yes| sw["make it current; notice ↩️ + Stay in Previous button<br/>(sent before the turn); run there"]
  sw -->|"resume error / usage limit"| back["switch back, say why, run in previous"]
  sw -.->|"tap chat:stay:&lt;id&gt; (Lambda → SQS)"| stay["main thread: abort the switched turn (like /new),<br/>switch back, queue the same prompt there"]
```

The stay tap and the idle notice's button arrive like the "Continue with" buttons: the Lambda's
`handle_chat_callback` queues `{"command": "stay" | "idle_new", "token"}`, and the bridge's main thread answers
them at once (`host/lib/chat/bridge_controls.py`).

**Chat buttons.** The agent has the bot token, so it could put any `chat:` callback data under a button and
message of its own ("Got it" that queues a sync job, recorded as your choice in the activity log). The Lambda's
`chat_button_ok` accepts a `chat:` tap only when the button carries the bridge's own label for that action
(`Stay in Previous`, `New Conversation`, `Retry`, `Sync #N`, `Ignore`, `Wait`, `Continue with <agent>`,
a number on `/chats`) and sits under that card (its first line: `↩️ Switched conversation`, `💤 Conversation
idle` (or, for New Conversation, an agent reply whose last line is the idle line `💤 Idle <n> min…`), `🛠 Job <id> failed`, `⚠️ PR conflicts with …` (or the older `⚠️ PR(s) conflict with …`) listing `#N`, `⏳ Usage limit reached`, `💬 Recent
conversations` with that number); otherwise nothing is queued and the refusal is logged. Not a MAC: the bridge runs
as the agent's user, so no key there would be secret from it. The agent can still post a faithful copy of a card,
but then you see what the button does. A stay tap is out of date once the owner sent another chat message
(`owner_sent` watermark, or one waiting), switched again or ran `/new`; then it only says so. A tap before the
switched turn's prompt is ready (its file still downloading) sets `stay` on the switch record; `handle()` then
goes back and runs the message in the previous conversation as soon as the file is in (or just goes back if the
file couldn't be received; a later tap on such a switch, `no_turn`, also just goes back). `/here <text>` is
queued like a chat message flagged `here` (never switches; also as a file's caption, the one caption that is a
command); `/where` is answered inline. `/chats` lists the 5 most recently active conversations
(current + parked) and remembers the numbering; `/chats <n>` or a number button (`chat:go:<conv_id>`) makes that
one current, refused while a chat turn of that chat runs or waits.

### Idle-conversation notice

`Bridge.idle_tick()` (main loop, every 30 s, not in the first 90 s after a start so a message that woke the host
arrives first) shows one notice when the current conversation's last reply is
`chat_idle_notice_minutes` old (`agent_settings`, default 30, 0 = off), the owner sent no chat message since it
(`owner_sent`, so one that hit the usage limit or ended early counts too), nothing of that chat runs or waits, it
has a session, and the last turn's context was at least 50k tokens (`host/lib/chat/chat_idle.py`; unknown size:
sent without numbers). Context ≈ prompt tokens per model call of the last turn (input + cache reads + cache
writes / `num_turns`), cost = its `total_cost_usd`, both from the `metrics` provider_chat reports. Codex reports
`num_turns: null` and its usage sums every model call of the turn, so its size is unknown (and its cost too):
its notices have no numbers and the 50k skip doesn't apply.

Even a silent message (`disable_notification`) still shows a banner and a badge on the owner's phone, so the
notice goes onto the agent's last reply instead: `editMessageText` appends one line to that reply's last part
(`💤 Idle 35 min · context ~170k · last reply $0.62`, HTML-escaped when the part was sent as HTML) and adds the
button. Edits notify nobody. The bridge keeps that part as it was sent (`reply_msg` in the chat state:
conversation, last reply, message id, text, html; set after an answered chat reply or "Continue with" handoff,
which never carry buttons of their own; `Telegram.send(sent=...)`). The silent new message ("💤 Conversation
idle" card) is the fallback when there is no such part for the current conversation's last reply (e.g. a job
investigation's reply came last), the reply is over 48 h old, the text would pass 4096 characters, or Telegram
refuses the edit. Each notice writes one `chat.idle_notice` action event (tool `bridge`): `mode` `edit` or
`send`, the fallback's reason code (`no_message`, `too_old`, `too_long`, `edit_failed`). The notice is
recorded in the chat state (`idle`: time, conversation, last reply, and `msg`, the edited reply), so a restart
doesn't resend it and the next reply starts a new idle period. Its **New conversation** button
(`chat:idlenew:<time>`) is `/new <agent> <account>` while all three still match, the owner sent nothing since
the notice and nothing runs or waits; otherwise "out of date". Once it's out of date, the next tick removes the
edited reply's button (`editMessageReplyMarkup`; the idle line stays). The Lambda accepts the button under the
card or under a message whose last line is the idle line, and on such a reply removes only the button (its
text, sent as HTML, would lose its formatting if rewritten) and shows the result as the toast.

### How agent replies look (Markdown → Telegram HTML)

Agent replies (chat turns, the "Continue with" handoff and scheduled-task results: everything that goes
through `labeled()`) are sent with `tg.send(..., markdown=True)`. `host/lib/chat/telegram_format.py` (stdlib only,
the same for every provider) turns the reply's Markdown into Telegram HTML (`parse_mode: "HTML"`):
bold/italic/strike/`code`/links become tags, headings a bold line, `>` quotes a `<blockquote>`, bullets `•`,
fences a `<pre>` (with the language), and GitHub pipe tables an aligned `<pre>` (CJK/emoji count as two
columns, a `─` rule under the header; wide tables scroll sideways instead of wrapping). Everything else is
escaped, so the HTML is always balanced. Long replies are split between blocks (a block over the limit is
split by lines with its tags closed and reopened), under 4000 UTF-16 units per message. If Telegram still
refuses a part (`ok: false`, e.g. "can't parse entities"), that part goes again as its original Markdown in
plain text. Buttons go on the last message either way.

### How system messages look

The rules (titles, labels, emoji meanings, buttons, times) are in [STYLE.md](STYLE.md); this is how the code
implements them.

Everything the system itself sends (command answers, notices, approvals, task/deploy/dev-job updates, button
results; not the agents' replies) is English and has one shape, defined in `telegram_format.py` ("System
messages") and mirrored for the wake-bot Lambda in `terraform/modules/wake-bot/src/tgfmt.py`:

- first line `<emoji> <Short title>` (e.g. `✅ Email sent`, `⏰ Follow-up set`, `❌ Deploy failed`), sent bold
  through a `bold` message entity (plain text otherwise, so nothing needs escaping);
- then details as `Label: value` lines with the same label names everywhere (From, To, Subject, Next run,
  Agent, Conversation, Reason...), never tables;
- buttons are short Title Case words without emoji (`BUTTON`: Confirm, Cancel, Send, Discard, Share, Wait,
  Stay in Previous, New Conversation, "Continue with X", "Deploy abc1234"); callback data never changed;
- after a tap the message gets `<emoji> <Result>` appended (`✅ Confirmed: ...`, `🗑 Cancelled`), keeping the
  title bold.

Two kinds of message stay unformatted on purpose: the ra-email/ra-drive/ra-app/ra-calendar approval previews and the /sendas
menu, because their taps are only honoured on a message without formatting entities (and a preview is
re-rendered and compared byte for byte). `tests/test_system_messages.py` keeps CJK text out of every
Telegram-facing module.

### Usage-limit fallback

```mermaid
sequenceDiagram
  autonumber
  participant U as You (Telegram)
  participant L as Lambda
  participant Q as SQS
  participant B as Bridge (host)
  participant C as claude
  participant X as codex

  U->>B: message (via Lambda + SQS)
  B->>C: provider_chat
  C-->>B: {"error", "limited": true, "resets": "9pm (UTC)"}
  Note over B: keeps the unanswered message;<br/>chat_fallback codex is logged in?
  B-->>U: "⏳ Usage limit reached" (Agent: claude, Resets: 9pm (UTC))<br/>[Continue with codex] [Wait]
  U->>L: taps "Continue with codex" (callback chat:fallback:codex)
  L->>Q: {"command": "fallback", "agent": "codex"} (allowlisted user only)
  L-->>U: edits the message: "Continuing with codex…"
  Q->>B: command
  B-->>U: "Switched to codex … claude resets 9pm (UTC); /new claude switches back."
  B->>X: new conversation: earlier messages (labeled context) + the unanswered message
  X-->>B: reply
  B-->>U: "[codex] …"
```

"Wait" is answered by the Lambda alone (nothing queued). Replies from an agent other than
`agent_provider` are prefixed with `[agent]`. If no fallback is configured or logged in, the limit message
says so instead of showing buttons.
The unanswered message is dropped once a later turn succeeds (or on `/new`), so tapping an old "Continue"
button afterwards only replies that it's out of date: no agent switch, no turn, chat state unchanged.

## 4. Scheduled tasks

Tasks are EventBridge Scheduler schedules in the `remote-agent-wake-tasks` group. The schedule's target is
the Lambda, and its input carries the task (chat, agent, prompt, summary). Terraform owns the group, role
and permissions; the schedules themselves are runtime data created by the bot.

- **Agent:** `auto` unless the owner names one (`agent-tasks --agent`). The bridge resolves `auto` to the
  default agent when the task fires, so changing `agent_provider` later also moves existing `auto` tasks.
  Tasks created before `auto` existed keep the agent they were created with.
- **Times are local** (`timezone`, the schedule's `ScheduleExpressionTimezone`), never UTC. The agent
  passes `--at "YYYY-MM-DD HH:MM"` for one-time tasks (or `--schedule` with `cron(…)`/`rate(…)`; raw
  `at(…)` still works). Values with a trailing `Z` or a UTC offset are rejected with "Times are local
  <zone>, not UTC". This exists because on 2026-11-24 a reminder for "8:30pm PT" was created as
  `at(2026-11-26T04:30:00)`: Codex converted to UTC first, and on a resumed conversation it saw a stale
  "now" (see the `[Now: …]` line in section 3).
- **Next run:** the create reply (`next_run`) and the Confirm message show the next run in plain local
  time plus how far away it is, e.g. `Next run: Tue Nov 24 20:30 PST (in 1h 2m)`, worked out from
  `at(…)` and `cron(…)` (a `rate(…)` counts from when it's switched on). A one-time task whose summary
  says today/tonight/tomorrow but runs on another day gets a ⚠️ line saying the summary and the time
  don't match (also `warning` in the reply, so the agent can fix it before the owner confirms).

### Creating a task in plain words (agent + Confirm button)

```mermaid
sequenceDiagram
  autonumber
  participant U as You (Telegram)
  participant B as Bridge + agent (host)
  participant L as Lambda
  participant S as EventBridge Scheduler

  U->>B: "every weekday at 9 summarize new commits, until Christmas" (via Lambda and SQS)
  Note over B: agent reads lib/prompts/agent-tasks.md (time zone, now, rules)
  B->>L: agent-tasks create --schedule cron(0 9 ? * MON-FRI *) --until 2026-12-25 ...
  L->>S: CreateSchedule, State DISABLED, agent "auto"
  L->>U: "⏰ New task: confirm?", "Next run: Wed Nov 25 09:00 PST (in 14h 32m)", Confirm / Cancel
  L-->>B: {"ok", "id", "next_run", "warning"?}
  Note over B: agent checks next_run against what the owner meant
  B-->>U: "Created, tap Confirm to activate"
  U->>L: taps Confirm (callback_query, the owner only)
  Note over L: label is Confirm, text equals the confirmation re-rendered from the schedule at the message's date
  L->>S: UpdateSchedule, State ENABLED
  L-->>U: message edited: "Active"
```

### Follow-ups (agent-set check-backs, no Confirm)

`agent-tasks followup --in 2d|36h|90m | --at 'YYYY-MM-DD HH:MM' --reason TEXT --prompt TEXT` is the agent's
one-time "check back on this later" (the follow-up timer of an always-on agent). A Confirm tap would kill
it, so it's bounded instead, all in `tasks.py` (`create_followup`):

- **One time, 15 min to 7 days ahead** (`--in` is counted in real hours, so 36h across DST stays 36h; one
  landing in the repeated fall-back hour moves to its end, since an `at()` wall time means the first pass).
- **At most 5 waiting, 10 created per local day;** reason ≤ 200 and prompt ≤ 2,000 characters (UTF-16, as
  Telegram counts). Over a limit it's refused with an error pointing at `agent-tasks create` (Confirm).
  Follow-ups don't take any of the 20 task slots, so they never block your `/at`, `/every` or a confirmed task.
- **Owner's private chat only:** `chat_id` and `user_id` must both be allowlisted (a private chat's ID is
  the user's), so the FYI, the Cancel button and the run's reply can't go to a chat the host names.
- **ENABLED at once**, named `f<hex>` with `"kind": "followup"` in the target input; the owner gets
  "⏰ Follow-up set" (Task, Next run: <local time> (in …), Reason) plus the **whole** prompt, with a Cancel button
  (`task:del:f…`; `task:on:f…` is refused). If that message fails (Telegram error, timeout, `ok: false`),
  the schedule is deleted again and the agent gets an error: a follow-up never runs unannounced.
  `agent-tasks list` shows `kind: followup`.
- **Read/check and report only** (policy): the stored prompt starts with `FOLLOWUP_PREAMBLE` (no email,
  Drive shares, dev jobs or new tasks; suggest them instead; `NO_UPDATE` if nothing changed). ra-email and
  ra-drive approvals still gate the risky actions whatever a run does.
- **No chains:** the Lambda passes `kind` with the queued task, the bridge sets `RA_TASK_KIND=followup`
  for that run (`task` for other task runs, unset in chat) and has root record it
  ([Read-only turns](#read-only-turns)). Root signs no followup (or move) request for that run, and the Lambda
  acts only on root-signed requests and refuses a signed `origin_kind: followup`, so invoking the Lambda directly
  doesn't get around it. Plain `create` still works (it needs Confirm).
- **Daily count without extra storage:** follow-ups use `ActionAfterCompletion: NONE` and cancel
  disables them instead of deleting, so the day's ones stay in the group (by `CreationDate`). Finished ones
  are hidden from `/tasks` and `list`, and deleted (`prune`) once created before today and either cancelled
  or over an hour past their time (Scheduler retries delivery for up to an hour, so not sooner).
  No new IAM permissions.

**NO_UPDATE:** any scheduled run (task or follow-up) whose whole reply is `NO_UPDATE` (spaces, backticks or
a trailing period allowed) sends nothing to Telegram; the bridge logs it (`host/lib/chat/chat_reply.py`).
Error and limit messages are always sent.

### Strict commands (no agent, works while the host is broken)

`/at in 2h: …`, `/at tomorrow 18:00: …`, `/every weekday 09:00 until 2026-12-31: …`, `/tasks`,
`/cancel ID`. The Lambda parses these itself and creates the schedule already enabled, since you typed it,
with agent `auto`. The reply shows the next run.

### When a task fires

```mermaid
sequenceDiagram
  autonumber
  participant S as EventBridge Scheduler
  participant L as Lambda
  participant Q as SQS
  participant E as EC2
  participant B as Bridge (host)
  participant A as Task's agent
  participant U as You (Telegram)

  S->>L: invoke {"scheduled_task": ...} (retries 2x within 1 h)
  L->>Q: queue prompt with task id and agent
  L->>E: start if stopped (waits out a shutdown in progress)
  B->>Q: long poll
  Q-->>B: task message
  Note over B: agent "auto" → default agent now
  B->>A: provider_chat with a fresh conversation
  A-->>B: result
  opt agent hit its usage limit
    B->>A: same prompt on the chat_fallback agent (no buttons)
  end
  B->>U: "⏰ t1a2b · Weekdays 09:00" + result (nothing if the reply is NO_UPDATE)
  opt run failed (❌ Not run, start_failed, timeout, provider error)
    B--)U: email via sudo ra-email, after the Telegram message (lib/task_alerts.py, own thread, rate-limited)
  end
  Note over B: last-turn marker: task t1a2b finished at T
  Note over E: host stops at T + task_idle_stop_minutes if nothing else happened (else idle_stop_minutes)
```

### Shorter idle stop after a task

This is the full rule for what counts as **owner activity** (README and `host/lib/idle_stop.py` link here). The bridge keeps a small "last turn" marker
(`~/.local/state/remote-agent/last-turn.json`, `host/lib/idle_stop.py`), written under its queue lock so the
main thread and the worker can't overwrite each other out of order:

| Event (bridge) | Marker |
|---|---|
| a task is queued (also a forwarded-email turn from `ra-mail archive`, id `mail-…`, or a failed job's investigation, id `jobfail-…`) | `busy` (keeps the owner's last activity: last chat, or the agent's transcript time just before) |
| a message from the owner reaches the bridge (chat text, any command the Lambda routes to the bridge: `BRIDGE`/`BRIDGE_IF_UP` in `COMMANDS` of `terraform/modules/wake-bot/src/handler.py`, today `/new`, `/agent`, `/host`, `/usage`, `/jobs`, `/job`, `/stopjob`; a "Continue with" tap) or a chat turn ends | `chat`; while `busy`, stays `busy` and records the time |
| a task turn ends with nothing else waiting | `task` with `finished_at` and the owner's last activity |
| the bridge (re)starts with a `busy` marker (restart or power-off mid-task) | `chat` at that time, so a stale `human_at` isn't reused |

Commands the Lambda handles alone (`LAMBDA` in `COMMANDS`: `/wake`, `/status`, `/at`, `/every`, `/tasks`,
`/cancel`, `/deploy`, `/bill`, ...; task and deploy buttons, "Wait") never reach the bridge and don't touch the
marker, so `/wake` right after a task doesn't keep the host on. Owner activity from before a task still gets the
full `idle_stop_minutes`; anything after it puts the normal clock back. Transcripts
written while a task is queued or running count as the task's, so Remote Control use only during the task
doesn't keep the normal clock.

`agentctl idle-check` (root, every 5 min) first applies the normal rule: idle since the newest of boot,
`provider_last_activity` of the main provider **and** every `chat_fallback` provider (so a Telegram chat that
continued on codex after a usage limit counts), the marker's owner activity (`at` of `chat`, `human_at` of
`busy`/`task`; `idle_stop.py owner-at`), plus SSM session, dev job, active `ra-app-*` unit, `ra-sandbox run` or load meaning "now". If that doesn't stop
the host, it asks `idle_stop.py check`: power off when the marker is `task`, the task finished after this boot, no
transcript (main or fallback agent) was written after it (60 s grace), there's no SSM session, dev job (`jobs/ACTIVE`) or load, at
least `task_idle_stop_minutes` passed since the task **and** `idle_stop_minutes` since the owner's last
activity. So a chat right after the task, a second task close behind (`busy` until both ran), Remote
Control use or a dev job all keep the normal clock. `task_idle_stop_minutes = 0` (or `idle_stop_minutes = 0`)
turns it off. Same small race as the normal rule: a message the Lambda queues in the second before the
poweroff waits in SQS for the next wake.

### When the task's chat is gone

A task delivers to the chat it was created in; `/tasks` shows it on each card (`Chat: private`, the group's
title in quotes, kept from `getChat` when the task was created, else the id; `agent-tasks list`: `chat`). When
Telegram refuses a send because that chat is gone or unusable (chat not found, bot kicked, not a member or
blocked, no right to post, a group migrated to a supergroup: `telegram_api.chat_gone`), `host/lib/chat/chat_delivery.py`
delivers it anyway. Every unattended sender that targets a stored chat id goes through it: task and follow-up
results and their "❌ Not run" notices, failed-job investigations (and their notices), decision wake turns.

```mermaid
flowchart LR
  send["bridge: result to the stored chat"] -->|"Telegram refuses: chat gone"| kind{"migrate_to_chat_id?"}
  kind -->|yes| new["same message to the new supergroup"]
  kind -->|"no (or that fails too)"| owner["owner's private chat,<br/>'↪️ Sent here: task t1a2b's chat isn't reachable (…)'"]
  owner --> mail["task_alerts: email (⚠️ Task t1a2b: chat not reachable)"]
  new --> rep["Lambda: task_request chat_gone"]
  owner --> rep
  rep -->|"getChat says migrated"| move["schedule target: new chat_id<br/>activity: move_chat done"]
  rep -->|"getChat refuses too"| gone["activity: deliver failed (system)"]
  rep -->|"getChat still works"| claim["activity: deliver failed (agent)"]
```

- **Owner's chat.** The message goes to the private chat of the run's user (`user_id`, an allowlisted user) with
  one `↪️ Sent here: task t1a2b's chat isn't reachable (<Telegram's reason>).` line under its title; buttons stay.
  The reply's conversation is parked there, so replying to it goes on as usual. When the stored chat is the
  owner's own, there's nowhere else to go: logged only.
- **Failure email** (tasks and follow-ups): `⚠️ Task t1a2b: chat not reachable: <summary>` (❌ when the owner's
  chat failed too), with `Chat`, `Delivered to` and `What to do` (`/cancel t1a2b`, then create it again from
  another chat) lines, same rate limits as other failure emails. Nothing changes the task by itself: it keeps
  running, and its results keep coming to the private chat, until the owner cancels or moves it.
- **Migrated group.** Telegram's answer names the new supergroup id: the message goes there (no note, no email),
  and the Lambda rewrites the schedule's target `chat_id` (and title), so later runs go straight there.
- **The Lambda's part.** The bridge runs as the agent user and can't write the activity log, so it reports every
  case through the agent-tasks path (`{"task_request": {"action": "chat_gone", "kind", "id", "chat_id",
  "reason"}}`, `tasks.chat_gone_request`). The host's word is only a claim: a task must deliver to that chat, and
  Telegram's `getChat` on it decides. Only a `migrate_to_chat_id` from Telegram moves a task; a refusal is
  recorded as `deliver failed` by `system`, a chat Telegram still knows (e.g. no right to post) as the agent's
  report. Failed-job and decision cases are recorded under source `chat`. No new AWS permissions (the Lambda
  already updates schedules for Confirm).

### Topic groups: which chat a turn is in, moving a task

The owner may use several groups (each only the owner and the bot) besides the private chat, one per topic.

- **Which chat.** Every agent turn the bridge runs (chat, task, follow-up, mail, failed-job check, decision) gets a
  `[Chat: private]` or `[Chat: group "<title>"]` line under its `[Now: …]` line (`host/lib/chat/chat_titles.py`:
  `getChat` once per group per 6 h, cached in `~/.local/state/remote-agent/chat-titles.json`; no title: the id).
  `lib/prompts/agent-tasks.md` tells the agent to check it before `agent-tasks create` and to suggest a better-fitting
  group when one exists, never refusing.
- **Which chats exist.** `agent-tasks chats` (read-only, also in read-only turns) asks the Lambda
  (`tasks.chats_request`): the owner's private chat, every chat a task delivers to, and the groups the host has seen
  (the bridge's state and the title cache, sent as `known`; listed only when `getChat` still answers), each with its
  title and task count. Tasks created before titles were kept get theirs from `getChat` on every list (`with_titles`,
  in memory: nothing is written, so a confirmed task's `active_since` doesn't move).
- **Moving a task.** `agent-tasks move ID` sends `{"action": "move", "id", "chat_id": RA_CHAT_ID}`: the chat the
  turn is in, set by the bridge, as for `create`; there is no argument for another chat and no fallback chat
  (refused without `RA_CHAT_ID`, in a follow-up's run and in read-only turns). The Lambda (`tasks.move_request`)
  refuses a task that already delivers there, a finished follow-up and a chat no allowlisted user is in
  (`getChatMember`), then posts **⏰ Move task here?** (Task, Summary, Now delivers to) with Confirm / Cancel in
  that chat. Nothing changes until the owner's Confirm: the Lambda checks the tap like a task Confirm (owner only,
  the card's text re-rendered and compared, only the Confirm label, at most a day old) and moves the schedule's
  target to the chat the tapped card is in (`retarget`, the same rewrite as a migrated group's, with the new
  title). The agent holds the bot token, so it could copy the card into another chat the bot is in; the owner
  would then see it there and decide there. Cancel changes nothing. Request and tap are activity events (above),
  the request also an `agent-tasks` trace action. No new AWS permissions.

If the agent hits its usage limit, the run retries on the first logged-in `chat_fallback` agent and the
reply says so: `⏰ t1a2b · Weekdays 09:00 (claude hit its limit, ran on codex)` then `[codex] …`. If there's
no fallback (or it's limited too), the message says the task didn't run and why. A pinned agent falls
back the same way. `/new` never stops a task run.

Guardrails: at most 20 tasks (`max_tasks`), at least 15 minutes between runs, prompts up to 4,000
characters, one-time tasks delete themselves after running, and messages wait in the queue for up to a day.

### Failure emails and the weekly report

Both are plain Python on the host (no agent turn), send with one `sudo -n ra-email --subject S --body-file F`
(to the owner, the first allowlisted address) and carry metadata only, like the traces: never a prompt or
reply (Reason holds at most the first line of an error message, 160 characters).

```mermaid
flowchart LR
  rt["bridge run_task"] -->|"❌ Not run / trace outcome error"| run["lib/task_alerts.py Run<br/>(thread, after the Telegram message)"]
  run -->|"schedule, next run"| list["agent-tasks list<br/>(Lambda; else tasks-seen.json)"]
  run -->|"≤1/task/h, ≤5/24 h"| mail["sudo ra-email → owner"]
  run --> st["task-alerts.json<br/>failures (emailed / suppressed)"]
  timer["remote-agent-task-report.timer<br/>Mon 08:00 America/Los_Angeles, Persistent"] --> rep["lib/tracing/task_report.py"]
  list --> rep
  tr["traces/turns/*.jsonl<br/>entry scheduled"] --> rep
  st --> rep
  rep --> mail
```

- **Failure email** (`lib/task_alerts.py`): `run_task` makes a `Run` per task/follow-up run. Every "❌ Not run"
  path sends its Telegram notice, then calls `Run.failed()`; a turn whose trace outcome is `error`
  (`start_failed`, `timeout`, `provider_error`, e.g. a logged-out account; `run_agent` copies the outcome into
  the caller's trace dict) calls it after the error reply went to Telegram; a run whose chat is gone calls it
  too (`Run.chat_gone`, see "When the task's chat is gone"). The email goes out on a daemon
  thread, so it never delays or breaks the notice; every exception is caught and logged. Body: Task, Summary,
  Kind (task / followup), Schedule (raw expression, plain words, time zone), Scheduled for (the last firing at
  or before the SQS send time; for unlisted one-time tasks the queue time), Started, Agent, Account, Fallback
  (tried? which, result), Reason, Next run, Trace ID, Host. The schedule comes from `agent-tasks list`, which also
  refreshes the registry; when that fails, from the registry.
- **Rate limits** (`~/.local/state/remote-agent/task-alerts.json`): one email per task per rolling hour and five
  failure emails per rolling 24 h (ra-email's own cap is 20/day for all mail). A suppressed email is recorded
  (`"emailed": "suppressed"`) and shown in the weekly report. The send time is recorded before ra-email runs,
  so a hanging send can't turn into a burst.
- **Registry** (`tasks-seen.json`): id, kind, summary, schedule, time zone, until, agent, account, `active_since`,
  first/last seen, for every task seen in a run or a list (no prompts; dropped after 60 days unseen). One-time
  tasks are deleted by the Scheduler after they fire and finished follow-ups are hidden from the list, so this
  is how the report still knows them.
- **Schedules** (`lib/task_schedule.py`): the host's only expander for `at()`, `rate()` and AWS `cron()`. The
  Lambda's `tasks.py` lives in a different zip (the host bundle is `host/` only), so the host can't import it;
  `tests/test_task_report.py` checks both give the same next run.
- **Weekly report** (`lib/tracing/task_report.py`, `systemd/remote-agent-task-report.{service,timer}`, agent user):
  Mondays 08:00 America/Los_Angeles, `Persistent=true`; right after a boot it first waits until 10 minutes of
  uptime so tasks queued while the host was off run before it counts. Week = last Monday 00:00 to Sunday 24:00
  in the owner's time zone. Expected runs per task: firings between `active_since` (the Lambda's
  `LastModificationDate` of an enabled schedule, i.e. the Confirm tap, else creation; without it, the first
  time the host saw the task) and the end of its `--until` day; a recurring task no longer listed only up to
  when the host last saw it (cancelled); pending tasks none; `rate()` = whole intervals (shown as ≈). Runs: one
  per trace id of `entry: scheduled` turn events (a fallback turn shares it; the last turn's outcome counts),
  plus failure records without a trace (the agent never started). Each expected time takes the first run from
  10 minutes before it until the next expected time (at most 24 h, the queue's retention), so a late run still
  counts; unmatched expected times are missing. Subject `Scheduled tasks weekly: all OK` or `⚠️ N issue(s)`
  (failed + missing); tasks with issues first. Gaps: a one-time task created and cancelled (or deleted after
  firing without reaching the host) before the host ever listed it is invisible; a missing one-time task that
  is no longer listed says "cancelled?" because the host can't tell.
- Installed by `agentctl install` (`install_report_timer`, after the other units). The timer's few seconds of work
  write no agent transcripts, so they never count as activity for idle stop.

## 5. Power: idle stop and wake

```mermaid
stateDiagram-v2
  [*] --> running: make start / /wake / Siri / chat message / task fires
  running --> running: activity (session transcript writes, SSM shell, CPU load >= 0.5, a dev job running)
  running --> stopping: idle-check finds idle >= idle_stop_minutes, or a task was the last activity >= task_idle_stop_minutes ago (poweroff), or /sleep, make stop, or sudo ra-sleep (agent, on request; +1 min)
  stopping --> stopped
  stopped --> pending: any wake path
  stopping --> pending: chat message or task arrives (Lambda waits, then starts)
  pending --> running: boot, services start, Remote Control reconnects
```

The instance's shutdown behavior is `stop`, so powering off from inside the OS is the same as
`make stop`: the EBS volumes, Claude login and workspaces stay.

The agent can power off too, without any EC2 rights: when the owner asks it in chat, it runs `sudo ra-sleep`.
`agentctl install` copies `host/bin/ra-sleep` to `/usr/local/bin/ra-sleep` (root:root, 755) and writes
`/etc/sudoers.d/remote-agent` (checked with `visudo -c` before it replaces the old file) with exactly
`agent ALL=(root) NOPASSWD: /usr/local/bin/ra-sleep, /usr/local/bin/ra-email, /usr/local/bin/ra-mail, /usr/local/bin/ra-drive, /usr/local/bin/ra-calendar, /usr/local/bin/ra-repo, /usr/local/bin/ra-app, /usr/local/bin/ra-github, /usr/local/bin/ra-homeline, /usr/local/bin/ra-turn` (ra-email: [Email](#email-gmail-send-only); ra-mail: [Reading forwarded email](#reading-forwarded-email-ra-mail); ra-drive: [Google Drive](#google-drive-ra-drive); ra-calendar: [Google Calendar](#google-calendar-ra-calendar); ra-repo: [New GitHub repos](#new-github-repos-ra-repo); ra-app: [Apps with secrets](#apps-with-secrets-ra-app); ra-github: [GitHub PR status](#github-pr-status-ra-github)). The script refuses while a dev job runs (the jobs
worker's `ACTIVE` file and an active `remote-agent-jobs.service`), or while a chat-bridge turn other than the
caller's own runs (`ra_common/turn.py` `other_turns`: the bridge's `provider_chat` children, read from `/proc`),
unless `--force`, then runs
`shutdown -h +1`, so the agent's Telegram reply goes out first; `--cancel` runs `shutdown -c`. Its activity-log
line (and that turn count) imports `ra_common` through the same checked loader block as the other root tools (root-owned, no symlinks,
not group/other-writable), never straight from `/usr/local/lib/remote-agent`.

`/bill` doesn't need the host: the Lambda calls Cost Explorer (`us-east-1`) with `GetCostAndUsage`
(`UnblendedCost`, month to date through yesterday, grouped by `SERVICE`, whole account) and `GetCostForecast`
(today to the 1st of next month); the reply is the total, the top 5 services and actual + forecast for the
month. Cost Explorer dates are UTC with an exclusive end, so on the 1st (Start would equal End) it shows last
month. The forecast is skipped if Cost Explorer can't make one. Each call is $0.01.

## 6. Shipping changes

```mermaid
flowchart LR
  edit["edit host/ or Terraform"] --> validate["make validate<br/>fmt, validate, shellcheck, py_compile, ruff"]
  validate --> apply["make deploy = terraform apply"]
  apply --> s3["host/ zipped to S3<br/>(hash in the key)"]
  apply --> ssmc["/remote-agent/config<br/>/remote-agent/chat"]
  apply --> lam["Lambda code + env"]
  apply --> run["SSM Run Command:<br/>agentctl update"]
  run --> fetch["remote-agent-fetch<br/>S3 → /opt/remote-agent"]
  fetch --> inst["agentctl install<br/>hostname, units, provider_install"]
  inst --> restart{"config / unit / provider<br/>changed?"}
  restart -->|no| keep["leave Remote Control sessions running"]
  restart -->|yes| active{"agent active in last 10 min<br/>(and no --now)?"}
  active -->|no| rs["restart remote-agent.service"]
  active -->|yes| pend["write /run/remote-agent/restart-pending"]
  pend --> idle["idle-check (every 5 min):<br/>restart once quiet 10 min"]
  idle --> rs
  inst --> chatrs["restart remote-agent-chat"]
  inst --> health{"health check:<br/>agent, chat and jobs services up?"}
  health -->|no| rb["roll back to /opt/remote-agent.old<br/>and reinstall it"]
```

**What restarts after a host deploy** (`agentctl install`, run by `make deploy` and Telegram `/deploy`):

| Service | When it restarts |
|---|---|
| `remote-agent-chat` (Telegram bridge) | every deploy; running replies (up to 2) get up to 90 s to finish first (the deploy waits for them), and a chat whose reply is still running then gets "⚠️ Reply interrupted" |
| `remote-agent-mail-archive.timer` (forwarded-email archive) | (re)enabled on every deploy; its oneshot service runs the root copy `/usr/local/bin/ra-mail`, so the next run uses the new code |
| `remote-agent-jobs` (dev job worker) | every deploy, unless a job is running: then the worker exits by itself after the job if its code changed |
| `remote-agent-home-line.path` (browser home line outbox) | (re)enabled on every deploy; its oneshot service runs the root copy `/usr/local/bin/ra-homeline`. `ra-homeline --install` restarts `ra-mcp@browser` only when the home line's drop-in or credential changed |
| `ra-mcp@<name>` (shared MCP servers, [MCP.md](MCP.md)) | when that server's entry, pins or the unit template changed, or it wasn't running; removed/disabled servers are stopped. New chats, tasks and jobs see a newly registered server right away; an open Remote Control session after you start a new one |
| `remote-agent` (agent, Remote Control sessions) | if it wasn't running, or when the hostname, the config, its own unit (`systemd/remote-agent.service`) or the active provider's `provider.sh` changed (other units don't count). If the agent was active in the last 10 minutes, the restart is deferred: `/run/remote-agent/restart-pending` (shown by `make status` and `/host`), and the 5-minute idle-check restarts it once the agent has been quiet for 10 minutes. `make deploy NOW=1` / `/deploy <sha> now` restart right away |

`agentctl install` also prints what it did as `RA_DEPLOY <what> <unit>` lines on stdout (`restarted`,
`deferred`, `later` for the job worker after its job, `unchanged`, `not-logged-in`, `stopped`;
`lib/mcp_host/mcp_runtime.py` adds its `ra-mcp@<name>` lines). The Telegram deploy result reads them
(`modules/deployer/deploy_notice.py`: "Restarted → …", "Later → …"). Before the deploy, the `/deploy` overview
forecasts the same from the changed files (wake-bot `src/restarts.py`, from GitHub's compare API) and says
whether `now` is worth it. README "Deploy or deploy now" explains the difference in plain words.

**needrestart never restarts our services.** Ubuntu's needrestart, run after every apt install or upgrade,
used to restart services that hold old libraries: on 2026-12-01 an MCP package install during a deploy restarted
`remote-agent-jobs` mid-job, and the worker's startup sweep marked the job failed. Now `agentctl install` first
writes `host/lib/needrestart.conf` to `/etc/needrestart/conf.d/remote-agent.conf` (never restart `remote-agent*`,
`ra-mcp@*` or `ra-app-*` units, whatever ran apt, unattended-upgrades included), and every apt-get the host code
runs sets `NEEDRESTART_MODE=l` (list only; agentctl `apt_get`, `lib/mcp_host/mcp_runtime.py` `apt_get`). Only the table
above decides restarts; a service picks up upgraded libraries at its next one.

Every host update ends with a health check (`remote-agent`, `remote-agent-chat` and `remote-agent-jobs` up and
staying up). If it fails, the host puts the
previous `host/` bundle back and reinstalls it, so a broken change can't take the agent offline. Terraform changes
(including the config in SSM) are not rolled back. The failed bundle stays in `/opt/remote-agent.bad`.

`make deploy` runs this from the laptop. Telegram `/deploy <commit> [now]`, or a tap on a Deploy button,
runs the same steps in CodeBuild:

```mermaid
flowchart LR
  ask["you: /deploy"] --> gh["Lambda reads main's head + commits since<br/>last-sha from GitHub (PR token)"]
  gh --> btn["reply: 🚀 Deploy main: &lt;sha&gt;, subjects,<br/>buttons bound to that SHA (HMAC, webhook secret)"]
  btn -->|tap| lam
  you["you: /deploy &lt;sha&gt; [now]"] --> lam["wake-bot Lambda<br/>(allowlisted user only)"]
  lam --> cb["CodeBuild remote-agent-deploy<br/>(envs/deployer, laptop-applied)"]
  cb --> co["clone with read-only key,<br/>check out exact SHA on main"]
  co --> chk["every new first-parent commit<br/>made by GitHub (web-flow signed)?<br/>stop if not"]
  chk --> plan["terraform plan<br/>stop if anything is destroyed"]
  plan --> ap["terraform apply"]
  ap --> host["start host if stopped,<br/>SSM: agentctl update [--now]"]
  host --> tg["result to Telegram,<br/>last-sha to SSM"]
```

A Deploy button's `callback_data` is `deploy:<sha>[:now]:<mac>`: a 72-bit HMAC of the SHA and mode under the
webhook secret (Lambda-only), so only the Lambda makes working buttons. A tap also needs the button's exact
label (`Deploy <short>` / `… Now`) under a `/deploy` overview for that SHA. The agent, with the bot token, can
relabel buttons or move them under other messages, but can't offer an SHA the Lambda didn't. Buttons from
before a webhook secret rotation stop working: send `/deploy` again.

The build steps live in `terraform/modules/deployer/deploy.sh`, embedded in the CodeBuild project, not in the
commit being deployed. So does `deploy_notice.py`, which builds the result message for a phone: ✅ with the PR
titles shipped (from the merge commits), what restarted, what restarts later, infra changes in plain words and
how long it took; ❌ with where it stopped, one plain reason, the state it leaves (nothing changed, infra
updated, host rolled back) and the log link. Raw logs stay in the build log (`deploy-logs` on the host).

**Only commits merged on GitHub deploy.** The boundary: agents write code, push `agent/*` branches, open and
review PRs; only you click Merge on GitHub and `/deploy`. GitHub enforces the first part only through who may
merge (the App and the PR token have no Contents write, so no API merges), not through branch protection (none on
a GitHub Free private repo): the host's write deploy key can `git push` to `main`. So before planning, the build
runs `check-commits.sh` (also embedded, with GitHub's web-flow keys `web-flow.gpg`, fingerprints pinned in its
header: the 2017 key for old merges and the 2024 key). It accepts a commit only if its committer is
`GitHub <noreply@github.com>` and `git` verifies its signature against those keys: merge, squash and rebase
merges and web edits pass, pushed commits don't. Which commits:

- **Forward deploy** (target descends from `last-sha`): every commit on the target's first-parent line since
  `last-sha`, not just the tip, because a commit pushed to `main` becomes the first parent of the next merge. A
  merge's second-parent side is the PR you reviewed and isn't checked commit by commit.
- **Redeploy or rollback** (target is `last-sha` or on its first-parent line): the target itself. What came
  before it was checked when `last-sha` was deployed. A commit inside a merged PR (off that line) is refused.
- **First deploy** (no `last-sha` parameter): the target itself. `deploy.sh` treats only SSM's
  `ParameterNotFound` as a first deploy; any other error reading `last-sha` stops the build.

Dependabot PRs (`.github/dependabot.yml`, README "Dependabot") take the same path: Dependabot pushes only its
own `dependabot/*` branches, you merge on GitHub (a web-flow commit), then `/deploy`. Its CI runs get no secrets
either. The weekly `.github/workflows/chrome-pin.yml` job may only read the repo and open issues.

It fails closed when `main` was rewritten. The write deploy key can force-push `main` to a history without
`last-sha`; the next PR you merge is then a web-flow commit whose first parent nobody checked. So with
`last-sha` set, the build fetches it from GitHub if the clone lacks it, and refuses (Telegram says why) when it's
still missing or `main` no longer contains it. Then: review `main`, deploy from the laptop (`make deploy`), and
run `make deploy-mark SHA=<sha>` (laptop-only: records that commit as `last-sha`, so Telegram deploys check from
there again). The `/deploy` overview says it will refuse and shows no buttons in that case.

GitHub's "update branch" (`PUT /pulls/<n>/update-branch`) also makes web-flow-signed merge commits. GitHub
lists it under *Pull requests: write*, so the PR token can call it on an agent PR; an App needs Contents write
too, which ours lacks. Such a commit lands on the PR branch with the agent's commit as its first parent, so
moving `main` onto it still puts that unsigned first parent on the line the check walks: refused.

The check is offline (git + gpg, no GitHub API, token or rate limit); the API's `verification.verified` would
mean trusting a token-authenticated answer instead of the pinned keys. A refused build fails at the stage
"checking it was merged on GitHub" and its ❌ message lists the commits (short SHA + subject, up to 5) and the
command to allow them. The `/deploy` overview warns ahead of time from the compare API (`verification.verified`
and the committer of each first-parent commit), as a hint only. The escape hatch is laptop-only:
`make deploy-allow SHA="<sha> ..."` writes full SHAs to `/<deployer>/allow-unsigned`, which the build reads and
lets through; no role the agent, the Lambda or the deployer runs as can write it, and the Lambda can't pass
build variables beyond `SHA`/`NOW`/`CHAT_ID`. `make deploy` from the laptop isn't checked (you run it). The
check takes effect with `make apply ENV=deployer`. Optional extra layer: on GitHub Pro (or a public repo), a
ruleset or branch protection on `main` that blocks direct pushes. The deploy role can only touch this project's resources. Every prod IAM role carries the
`remote-agent-boundary` permissions boundary, which the deployer can't change, except the DLM snapshot role:
without the boundary the deployer can't edit it at all, and the boundary needs no snapshot rights.

cloud-init only runs on an instance's first boot (packages, mount the data volume, fetch the bundle).
Everything after that goes through `make deploy`.

## 7. Security boundaries

| Who / what | Can | Can't |
|---|---|---|
| Anyone on the internet | reach the Function URL (gets 401/404) and message the bot (gets "not authorized") | reach the host (no inbound ports, no sshd: `agentctl install` masks `ssh.socket`/`ssh.service`), run more than `wake_bot_reserved_concurrency` (default 10) copies of the Lambda at once (the rest get 429), make a warm Lambda read its secrets from SSM more than once per 30 s per secret with wrong ones |
| GitHub (an allowlisted repo's webhook, signed with the Lambda-only webhook secret) | queue a PR conflict rescan of that repo (coalesced, delayed, never wakes the host) | wake the host, run anything, rescan a repo the host has no clone of |
| Telegram | call `/telegram` with the webhook secret | call `/shortcut` |
| Your Telegram account (allowlisted) | wake/sleep, chat, create/confirm/cancel tasks, deploy (typed SHA or 🚀 button) | — |
| Lambda role | start/stop/describe **this** instance, read `/remote-agent-wake/secrets/*`, manage schedules in its group, send to the queue, read the account's cost (`ce:GetCostAndUsage`, `ce:GetCostForecast`; no resource-level permissions, read-only), add events to the activity bucket (`s3:PutObject` on `events/*` only); with Telegram deploys on: start the deploy build, read `last-sha`, and read the host's GitHub PR token (`/remote-agent/secrets/github-pr-token`, only to look up `main` for the `/deploy` buttons) | touch other instances or other parameters (e.g. the GitHub App key) |
| Scheduler role | invoke the Lambda | anything else |
| Host role (and so the agent) | read and decrypt `/remote-agent/*` and the bot token (no other SSM parameter in the shared account), read the chat queue, ask the Lambda (create, followup and move only root-signed: `ra-turn sign task`) to create **disabled** tasks in a chat you're in, set bounded one-time **follow-ups** that are active at once (5 waiting, 10/day, 15 min to 7 days ahead, only in your private chat, each announced with an FYI + Cancel) or show you an email draft, report a task's chat as gone (Telegram's `getChat` decides; only a migrated group moves a task), read `/deploy` build logs, list and read the activity bucket | read any other SSM parameter, e.g. the webhook or Shortcut secrets, the email approval key or other teams' (explicit Deny), write, change or delete activity events (explicit Deny + boundary), enable a task (other than such a follow-up), approve an email, start/stop instances, start or change deploys |
| Agent on the host | read the activity log with `activity` (both halves, no sudo), read the files you send (`~/files`), send files to your chat with `tg-send` (not scripts or obvious secrets, max 50 MB); power off its own host with `sudo ra-sleep` (the OS stops the instance, no AWS call); email allowlisted addresses with `sudo ra-email` (20/day, send-only Gmail token) and read the owner's DKIM-verified forwards with `sudo ra-mail` (list, read, mark read), use the bot account's Google Drive with `sudo ra-drive` (list, download, upload, organise, trash), read your Google Calendar with `sudo ra-calendar`, ask for a new private GitHub repo with `sudo ra-repo` (created by the wake bot only after your Create tap), read PR status (state, conflicts, checks, reviews, comments) of the repos the owner gave it (`make repo-add`, ra-repo) with `sudo ra-github` (GET only, a fixed endpoint list), run your apps with secrets through `sudo ra-app` (only approved commits, only manifest verbs), see or switch off the browser's home line with `sudo ra-homeline --status|--off`, have root sign its task requests and dev jobs with `sudo ra-turn` (refused in a failed job's investigation turn; only the chat bridge records turns) (these ten scripts are its only sudo rights) and propose emails to anyone else (sent only after your Telegram tap, 10/day), Drive shares (made only after your tap) and calendar changes (made only after your tap, never with guests); push to repos that have a deploy key; read the GitHub App private key and so act as `<app-slug>[bot]` (open, edit, close and comment on PRs, read code) in the repos the App is installed on; with the PAT fallback, do the same in your name in the repos the token covers | write the activity log (host files are root's, the bucket is Lambda-write-only), read the Gmail tokens or the approval key, read anything in the bot's mailbox but the owner's verified forwards, send/trash/relabel mail through ra-mail's token, change the email allowlist, email anyone else without your tap, read ra-drive's or ra-calendar's token, change your calendar without your tap, send, share or request anything through the ra-* tools, or create follow-ups, tasks or dev jobs (even straight through the Lambda or the job queue), during a failed job's investigation turn ([Read-only turns](#read-only-turns)), delete Drive files for good, edit Docs/Sheets or share anything without your tap; read the GitHub admin token, create a repo without your tap, or touch an existing repo through ra-repo; read an app's secrets or data, run an app commit you didn't approve or an apply step without your tap; reach your whole GitHub account, merge or push through the API (neither the App nor the token has Contents write), or deploy anything (it can `git push` to `main` with a write deploy key, but Telegram `/deploy` refuses commits GitHub didn't make) |
| App users (`ra-app-<app>`, your own approved code) | run the pinned commit with that app's secrets, write its run and data dirs, reach the internet | read `/srv/agent/home`, `/srv/agent/secrets`, other apps, the instance role (metadata endpoint blocked), gain privileges ([Apps with secrets](#apps-with-secrets-ra-app)) |
| Browser home line (`ra-mcp@browser` with the home line set up and on) | retry a page a site blocked once through the owner's Mac, within 2 per conversation and 5 per day, more only with the owner's Approve; every use in the activity log | switch itself on, raise its budget, approve its own requests, reach the Mac's LAN, the home's other devices or the tailnet (the Mac refuses non-public destinations, the home's public IPv4 and its IPv6 prefixes), use the Mac's proxy outside a 5-minute session window or beyond 300 connections/hour ([Browser home line](#browser-home-line-optional)) |
| MCP servers (`ra-mcp-<name>`, one user per server, third-party code) | reach the internet, answer tool calls on 127.0.0.1, read their own pinned install and declared secrets, connect to other 127.0.0.1 ports (systemd can't filter by port) | read `/srv/agent` (home, logins, repos, secrets), `/etc/remote-agent`, another server's state or credentials (the home-line token), write to disk, gain privileges, listen beyond localhost, reach the tailnet (the browser alone may reach the Mac's proxy), use the browser's home-line relay without its per-load password ([MCP.md, Security model](MCP.md#security-model)) |
| Third-party repo in `ra-sandbox run` | read/write its own clone and scratch HOME, read `/usr` and a few `/etc` files; with `--net on`, http(s) to public addresses on ports 80/443 through the proxy | read anything else on the host (logins, `~/.ssh`, `~/workspace`, `~/agent-memory`, `/srv/agent/secrets`, other sandboxed repos), reach 169.254.169.254, the VPC or the host's localhost, use sudo, outlive its `--time`, exceed `--mem` in total (per process only, without the agent's user manager) ([Third-party repos](#third-party-repos-ra-sandbox)) |
| Dev job reviewer | read the job's checkout, `git diff/log/show/status`, `make validate` | edit files, run other commands, commit, push (refused by its tool allowlist), use MCP tools (none loaded), run other agent CLIs |
| Dev job dev agent | edit and commit in the job's worktree, run tools, use its own subagents | push, merge, deploy (rules; the runner pushes), run other agent CLIs (`codex`, `claude`, `agent-dev`, `agentctl` by name: PATH stubs + Claude deny rules; see [Background dev jobs](#background-dev-jobs) for the gaps) |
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
is only a prompt policy; risky external actions still need your tap through ra-email/ra-drive), and why email goes only to an allowlist it can't change ([Email](#email-gmail-send-only)). The worst it can do with the bot token is send you messages or break the webhook (buttons it makes, relabels
or moves approve nothing: every approval, deploy and Confirm tap is checked against the label and message the
Lambda made);
recover with BotFather `/revoke` and `make telegram-setup FLAGS=--new-token`.
The GitHub App private key is readable the same way, so the App gets only Pull requests write and
Contents/Metadata read, and is installed only on the agent's repos. If it leaks, generate a new key on
the App's page, delete the old one, and re-run `make github-app`.

## 8. Cost

us-west-2, on-demand prices, November 2026.

| Item | Rate | Bills when |
|---|---|---|
| EC2 t4g.medium (2 vCPU / 4 GiB) | $0.0336/h | running |
| Public IPv4 address | $0.005/h | running (released when stopped) |
| EBS gp3, 16 GB root + 20 GB data | $0.08/GB-month = **$2.88/mo** | always |
| Lambda, Function URL | free tier: 1M requests + 400k GB-s/month | — (uses well under 1%) |
| SQS | free tier: 1M requests/month | — (bridge long-polls ~130k/month if always on) |
| EventBridge Scheduler | free tier: 14M invocations/month | — |
| SSM Parameter Store (standard), CloudWatch Logs (14-day retention), S3 bundle, AWS Budgets | free or cents | — |
| S3 activity bucket (one tiny object per tap/command, 400-day lifecycle; `activity` lists and reads them) | $0.005/1k PUT, $0.0004/1k GET/LIST, KB-sized objects | per tap and per `activity` run (≈ cents/year) |
| CodeBuild (Telegram `/deploy`, ARM small) | ≈ $0.003/build-minute, ~5 min per deploy | per deploy (≈ 2¢) |
| EBS snapshots of the data volume (DLM daily, keep 7) | $0.05/GB-month of stored, changed blocks (incremental) ≈ **$0.25–0.75/mo** | always (once applied) |
| Cost Explorer API (Telegram `/bill`) | $0.01 per call, 2 calls per `/bill` | per `/bill` (2¢) |
| Tailscale (browser home line, optional): free Personal plan; tailscaled on the host ≈ 30 MB RAM; traffic goes out the host's normal egress (direct UDP or Tailscale's DERP relays over 443) | free | — |
| Telegram bot, GitHub private repo, Gmail API (`ra-email`, `ra-mail`), Drive API (`ra-drive`), Calendar API (`ra-calendar`), wake-bot repo-request parameters (SSM standard, `ra-repo`) | free | — |
| **Claude Pro** (outside AWS) | **$20/month** | always; chats and tasks use its limits |

Running costs **$0.0386/hour**. Shared MCP servers add no AWS cost (RAM: about 140 MB for Nitan, 230 MB for Google Flights, 225 MB for Google Hotels, 60 MB for the browser server idle and up to 1.5 GB (3 conversations' tabs) for 5 minutes after a browser call). Monthly AWS total by how much the host is on:

| Usage pattern | Hours on / month | AWS / month | With Claude Pro |
|---|---|---|---|
| Always on (`idle_stop_minutes = 0`) | 730 | **≈ $31** | ≈ $51 |
| Heavy: ~6 h/day of use + 1 h idle tail | ~210 | **≈ $11** | ≈ $31 |
| Light: ~2 h/day of use + 1 h idle tail | ~90 | **≈ $6.35** | ≈ $26.35 |
| Stopped all month | 0 | **≈ $2.90** | ≈ $22.90 |
| Each daily scheduled task that has to wake the host | +~8 | **+≈ $0.30** | |

A task that wakes the host for nothing else stops it `task_idle_stop_minutes` (10 by default) after it,
about 15 min on per run with boot and the 5-minute check (it was ~35 h/month, ≈ $1.35, with the full idle
tail; `task_idle_stop_minutes = 0` brings that back). The idle tail is `idle_stop_minutes` (60 by default)
after the last activity. A lower value saves a little
per wake; a higher one avoids waiting for boots. `envs/account` emails you when **total** account spend
passes $25 and $50 in a month (an always-on host alone now passes $25).

## 9. Where things live

| Thing | Location | Created by |
|---|---|---|
| Terraform state | S3 `remote-agent-tfstate-<account>` | `make bootstrap` |
| Instance, VPC, IAM, EBS, S3 bundle, SSM config | `terraform/modules/agent-host` | `make apply` |
| Daily data volume snapshots (DLM policy + role) | `terraform/modules/agent-host/snapshots.tf` | `make apply` (laptop) |
| Memory backup clone / repo | `~/workspace/remote-agent-memory` → GitHub private `remote-agent-memory` | `ra-repo` + Create tap; pushed by `remote-agent-memory-backup.timer` |
| Lambda, Function URL, SQS, Scheduler group + role | `terraform/modules/wake-bot` | `make apply` |
| Bot token, webhook secret, Shortcut token | SSM `/remote-agent-wake/secrets/*` (SecureString) | `make telegram-setup`, `make wake-shortcut` |
| Email approval key (Lambda-only in SSM + root copy on the host) | SSM `/remote-agent-wake/secrets/email-approval-key`, `/srv/agent/secrets/approval.key` | `make email-approval-key` |
| Telegram allowlist, time zone, idle limits | `terraform.tfvars` (gitignored; keep a copy) | you |
| Claude login, SSH deploy keys, repos, chat state | `/srv/agent` EBS volume | `make login`, `make repo-add`, the bridge |
| Alt-account logins (`~/.claude-alt`, `~/.codex-alt`, 0700); each chat's account is in the chat state | `/srv/agent` EBS volume | `sudo agentctl login <p> --account alt`; Telegram `/new <agent> <account>` |
| Scheduled tasks | EventBridge Scheduler group `remote-agent-wake-tasks` | the bot (`/at`, `/every`, `agent-tasks` + Confirm) |
| Host code | `host/` → S3 → `/opt/remote-agent` | `make deploy` |
| Dev job GitHub App (ID + private key; PRs, reviews and job commits as `<app-slug>[bot]`) | SSM `/remote-agent/secrets/github-app-{id,private-key}` (SecureString); the App itself on GitHub | you (GitHub settings), `make github-app` |
| Dev job PR token (fallback without the App; posts as you) | SSM `/remote-agent/secrets/github-pr-token` (SecureString) | `make github-pr-token` |
| Shared agent memory + owner instructions (`INSTRUCTIONS.md`) | `~/agent-memory` on the EBS volume | the agents; `agentctl install` (migration, links) |
| Files you send in Telegram | `~/files/YYYY-MM-DD/` on the EBS volume (agent only, 0700) | the bridge (`telegram_files.py`); deleted only when you ask the agent |
| Root tools' shared code (`ra_common`) | `/usr/local/lib/remote-agent/ra_common` (root:root 0755/0644; root volume) | `agentctl install`, from `host/rootlib` |
| Email: Gmail OAuth token, recipient allowlist (+ temporary entries), From alias, drafts, send log + rate-limit state | `/srv/agent/secrets` (root 0700) on the EBS volume | `sudo ra-email --setup` / `--add-recipient` (owner, `make shell`); dir by `agentctl install` |
| Email reading: ra-mail's `gmail.modify` token (`gmail-modify.json`), seen state, archive state, read log | `/srv/agent/secrets` (root 0700) on the EBS volume | `sudo ra-mail --setup` (owner, `make shell`) |
| Forwarded-email archive (`email.md`, attachments, `index.jsonl`) | `~agent/mail/archive/` on the EBS volume | `ra-mail archive` (root timer, written as `agent`) |
| Forwarded-email turn spool | `/srv/agent/mail-turns/` (root:agent 0750) | `ra-mail archive`; read by the chat bridge |
| Failed-job spool + done state | `~/.local/state/remote-agent/job-failures/`, `job-failures.json` | dev job worker; read by the chat bridge |
| Google Calendar: ra-calendar's token for your own account (`calendar.json`), change requests (`calendar-pending/`), audit log (`calendar.log`) | `/srv/agent/secrets` (root 0700) on the EBS volume; the events in your Google account | `sudo ra-calendar --setup` (owner, `make shell`); requests by the agent, approvals by your Telegram tap |
| Google Drive: ra-drive's `drive` token (`drive.json`), share requests (`drive-pending/`), audit log (`drive.log`) | `/srv/agent/secrets` (root 0700) on the EBS volume; the files themselves in the bot account's Drive | `sudo ra-drive --setup` (owner, `make shell`); requests by the agent, approvals by your Telegram tap |
| Apps with secrets: manifests | `host/apps/<app>.json` in the repo → `/opt/remote-agent/apps` | you (PR + deploy) |
| Apps with secrets: secrets, pinned SHA, requests, read-only deploy key, run log | `/srv/agent/secrets/apps/<app>/` (app user 0600), `/srv/agent/secrets/ra-app/` (root 0700) | `make app-secret`, `make app-add`; pins and applies by your Telegram tap |
| Apps with secrets: bare repo, venvs, data dir | `/srv/agent/apps/<app>/` (`root:ra-app-<app>` 0750; `data/` the app user's) | `ra-app` (`update`, approvals, runs); dirs by `agentctl install` |
| Browser home line: config, proxy token, DH key, approval requests, audit log | `/srv/agent/secrets/home-line/` (root 0700) on the EBS volume | `make home-line-setup` (`ra-homeline --setup`), `ra-homeline --spool` |
| Browser home line: switch, approved URLs (root 0644; the browser reads them) | `/var/lib/ra-homeline/` (root volume: a rebuilt host starts with the home line off) | `/homeline on\|off`, Approve taps (`ra-homeline --approval`) |
| Browser home line: budget, outbox | `/var/lib/ra-mcp/browser/` (the browser unit's state dir) | the browser MCP server |
| Browser home line: Tailscale node state | `/var/lib/tailscale/` (root volume) | `tailscale up` in `ra-homeline --install` |
| Home proxy on the Mac: config + token, code copy, log | `~/Library/Application Support/remote-agent-home-proxy/`, `~/Library/Logs/remote-agent-home-proxy.log`, `~/Library/LaunchAgents/com.remote-agent.home-proxy.plist` | `make home-line-setup`, `make home-proxy-install` (on the Mac) |
| MCP server registry (which servers, pins, tool allow/deny) | `host/mcp/` in the repo → `/opt/remote-agent/mcp` | you ([MCP.md](MCP.md)) |
| MCP server builds (Node, bridge, packages) | `/opt/ra-mcp/` (root-owned; root volume, rebuilt by `agentctl install` if lost) | `agentctl install` (`lib/mcp_host/mcp_runtime.py`) |
| MCP server secrets (only servers that list `secrets`) | `/srv/agent/secrets/mcp/<name>.env` (root 600) | you (`make shell`) |
| Hosted MCP OAuth logins (e.g. seats.aero Pro) | each CLI account: `~/.claude{,-work}/.credentials.json`, `$CODEX_HOME` (`~/.codex{,-work}`) | you, once per account ([MCP.md](MCP.md#log-in-to-seatsaero-pro-once-per-account)) |
| Agent skills | `host/skills/` in the repo → `~/.claude/skills/<name>`, `~/.codex/skills/<name>` (backups of replaced copies: `~/.claude/skills-backup/`, `~/.codex/skills-backup/`) | `agentctl install` (`lib/skills.py`) |
| MCP registration state (which entries the host added) | `~/.local/state/remote-agent/mcp-sync.json` | `lib/mcp_host/mcp_sync.py` |
| Third-party repos (clones, metadata + review, scratch HOME/caches, net log) | `~/sandbox/OWNER__REPO`, `~/sandbox/.meta/`, `~/sandbox/.scratch/` on the EBS volume | `ra-sandbox fetch/review/run` |
| Dev jobs (state, logs, worktrees) | `~/.local/state/remote-agent/{jobs,worktrees}` on the EBS volume | `agent-dev`, the jobs worker |
| Activity log, host half (root-written, agent read-only), 400 days | `/srv/agent/activity/YYYY-MM-DD.jsonl` (dir root:agent 0750) on the EBS volume | ra-email/ra-drive/ra-app/ra-calendar/ra-repo/ra-mail/ra-homeline/ra-sleep, `agentctl update`; dir by `agentctl install` |
| Activity log, Lambda half (Lambda + deployer write, host read-only), 400 days | S3 `remote-agent-wake-activity-<account>`, `events/YYYY/MM/DD/` | `terraform/modules/wake-bot/activity.tf`; events by the Lambda and the deploy build |
| Trace events (turns, tools: agent-writable; actions: root-written, agent read-only), 90 days | `/srv/agent/traces/{turns,actions,tools}/YYYY-MM-DD.jsonl` on the EBS volume | the bridge, task runner and dev jobs (turns), ra-email/ra-mail/ra-drive/ra-calendar/ra-repo/ra-app (actions), tg-send, Claude's tool hook and Codex's stream tracer (tools); dirs and pruning by `agentctl` |
| Trace warehouse (DuckDB file, dbt target/logs) and the dbt-duckdb venv | `/srv/agent/traces/warehouse/`, `~/.local/share/remote-agent/analytics/venv` on the EBS volume; dbt project `host/analytics/` → `/opt/remote-agent/analytics` | `agentctl install` (venv, dir), `agentctl traces build\|report` (warehouse) |
