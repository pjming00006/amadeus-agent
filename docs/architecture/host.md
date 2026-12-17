Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## 2. The host and its agents

```mermaid
flowchart TB
  subgraph systemd["systemd units (installed by agentctl install)"]
    svc["remote-agent.service<br/>tmux → agentctl serve"]
    chat["remote-agent-chat.service<br/>python3 lib/chat/telegram_bridge.py<br/>(loop: chat_bridge.py, turns: turn_core.py)"]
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
  chat -->|"provider_chat (per chat: /new PROFILE)"| claude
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
For ordered routes, Claude emits a JSON event stream. The adapter checks the full stream and CLI exit
status for safe replay. It writes a redacted diagnostic summary after the CLI and parser exit.
See [Job routing](routing.md).

Codex's `provider_chat` is `codex exec --json --skip-git-repo-check -C DIR --sandbox MODE [-c
developer_instructions=…] [resume ID] -`. It reads the JSONL events: `thread.started` (session id), the
last `agent_message` item (reply), `turn.completed` (success) or `turn.failed` / top-level `error`
(failure). `error` *items* are non-fatal warnings (e.g. "Code Mode is unavailable") and are ignored.
Codex, DeepSeek and local turns use their [profile's sandbox level](../setup/agent-profiles.md#sandbox).
By default, they inherit the provider's deprecated `*_chat_sandbox` setting if present, or use
`workspace-write` with network access. Dev-job reviewers and all `RA_READONLY=1` turns use
`--sandbox read-only --ignore-rules`. `RA_INSTRUCTIONS` goes in as `developer_instructions` (codex has no
`--append-system-prompt`).

**Codex sandbox (bubblewrap + AppArmor).** Codex uses `bwrap` to sandbox shell commands (the
`bubblewrap` package; codex looks for it on `PATH` or as `codex-resources/bwrap` next to its binary).
Ubuntu 24.04 sets `kernel.apparmor_restrict_unprivileged_userns=1`, so a plain `bwrap` fails with
"setting up uid map: Permission denied". `agentctl install` therefore installs `bubblewrap` and, while
the restriction is on, `/etc/apparmor.d/bwrap`: an unconfined profile for `/usr/bin/bwrap` with
`userns`, the same shape as Ubuntu's own `chrome`/`linux-sandbox` profiles (the sysctl stays on for
everything else). `agentctl status` runs `provider_check`, which for codex is
`codex sandbox -c sandbox_mode="workspace-write" -- true` as the agent user.
The check still runs with full-access profiles because reviewers and `ra-sandbox` still use bubblewrap.

`danger-full-access` turns off Codex's sandbox. Commands run as the host's agent user, with the
host's usual sudo permissions and owner approvals.

What `workspace-write` allows (from Codex's sandbox rules; re-check after codex upgrades):

- Reads: the whole disk, including `~/.ssh/deploy_*` keys. Writes: the working directory (`-C`), `/tmp`
  and `$TMPDIR`, except that each writable root's *top-level* `.git` (and the gitdir a `.git` file
  points to, for worktrees), `.codex` and `.agents` stay read-only.
- Network: on (`sandbox_workspace_write.network_access=true`), so `ssh` to GitHub works.
- **sudo:** bwrap sets `no_new_privs`, so `sudo` fails inside the sandbox ("no new privileges" flag). The
  provider writes the exec-policy rule `rules/remote-agent.rules` in the account dir (`~/.codex` or `~/.codex-NAME`; `codex_ensure_rules`, on install
  and at the start of every `provider_chat`): `prefix_rule(pattern=["sudo", ["ra-email", "ra-mail",
  "ra-drive", "ra-calendar", "ra-repo", "ra-app", "ra-github", "ra-homeline", "ra-gpu", "ra-sleep", "ra-turn"]], decision="allow")`, so exactly those commands run outside the sandbox. It grants nothing
  sudoers doesn't (agentctl `ROOT_TOOLS`, kept in sync, test-checked): chats and codex dev agents get what
  Claude chats have. Read-only runs (dev-job reviewers, `RA_READONLY=1`) pass `--ignore-rules`, so a reviewer
  reading an untrusted diff can't use sudo at all (the Claude reviewer's tool allowlist has none). Only a single
  plain command matches: pipelines and `&&`/`;` chains stay sandboxed and fail, hence `ra-email --body-file`,
  `ra-app put-file NAME --file PATH` and the "one plain command" rule in `lib/prompts/agent-tasks.md`.
- **Also outside the sandbox** (same rule file, plain command only): `ra-sandbox` (its own bwrap, which can't
  nest), and `agent-tasks`, `agent-dev` and `activity`. Those three check root-owned state: the turn records
  (`ra_common/turn.py`, `/proc` ancestry and cgroups) and the activity log's host files. The sandbox's user + PID
  namespaces show root's files as uid 65534 and hide the real pids, so inside it every `agent-tasks create` and
  `agent-dev start` was refused as read-only and `activity` dropped this host's half; `agent-tasks` and
  `agent-dev` also run `sudo ra-turn sign`. Outside it a failed-job investigation turn is still refused (their
  own check and root's `ra-turn sign`). Read-only runs (`--ignore-rules`) get none of this.
- **Telegram chats** (`-C ~/workspace`): the clones are `~/workspace/<repo>`, so their `.git` is *not*
  top-level in the writable root: `git fetch`, `commit` and `push` with the deploy keys work.
- **Dev jobs using `workspace-write`** (`-C` = the job's git worktree): the worktree's gitdir is protected and
  the clone's common `.git` (objects, refs) lies outside the writable roots, so `git commit` and `git fetch`
  fail. Reading (`git diff/log/status`) works. A dev turn on a `danger-full-access` profile can write to
  the gitdir with the agent user's normal permissions.

**Secondary providers.** `agent_settings.chat_fallback = "codex"` (comma-separated) lists providers that
`agentctl install` installs too (`provider_install` as the agent user) and `agentctl status` reports on.
They only serve Telegram chats; Remote Control stays on `agent_provider`. Log one in with
`sudo agentctl login codex` (runs its `provider_login`; the main service keeps running).

Dev jobs reuse `provider_chat` with four extra variables: `RA_CLI_GUARD` (stubs for the other agent CLIs,
[Background dev jobs](dev-jobs.md#background-dev-jobs)), `RA_WORKDIR` (the job's git worktree), `RA_REPLY_TEXTS=1` for
reviews (the reply line gets `"texts"`, every assistant message of the turn: Claude switches to
`--output-format stream-json --verbose` for it, subagents' messages left out; Codex lists its `agent_message`
items; owner chat turns ask for it too, [Turn channel](chat-channels.md#turn-channel)) and `RA_READONLY=1` for the reviewer. For Claude, this limits tools to Read, Grep, Glob and Bash.
`--permission-mode dontAsk` and the allowlist limit shell commands to `git diff/log/show/status` and
`make validate`. Claude uses the profile's review pin, then `agent_settings.review_model`, then
`claude-opus-5-5`.

`agent_provider` in Terraform picks the agent behind Remote Control and tmux. Telegram chats can use any
agent that has `provider_chat` (`/new PROFILE`), independently of `agent_provider`.
