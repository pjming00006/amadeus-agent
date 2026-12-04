Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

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
