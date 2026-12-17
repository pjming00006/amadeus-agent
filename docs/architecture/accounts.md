Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Login accounts

The install's accounts are `agent_settings.accounts`, an ordered comma-separated list read by
`ra_common/account_list.py` (unset: one account, `main`). The first is the default account. Every provider
with `ACCOUNT_BINDINGS=multi` has one login per account, isolated by the CLI's own config-dir variable. `lib/accounts.py` is the
one resolver from (provider, account) to environment; provider.sh declares only `ACCOUNT_ENV` (the
variable), `ACCOUNT_DIR` (its default dir) and `ACCOUNT_CREDENTIALS` (the login file), and reads files only
through `account_dir` (`lib/common.sh`). A test greps `host/` for hard-coded `~/.claude` / `~/.codex`.

```mermaid
flowchart LR
  state["chat state (telegram-chats.json)<br/>agent + account per chat (/new)"] --> resolver
  cfg["config.json<br/>remote_control_account"] --> resolver
  route["Background routing profile"] --> resolver
  resolver["lib/accounts.py env()"] -->|"RA_ACCOUNT, RA_ACCOUNT_DIR,<br/>CLAUDE_CONFIG_DIR / CODEX_HOME"| callers
  callers["provider_chat (bridge, tasks, jobs)<br/>provider_status / last_activity<br/>usage.py (config dir)<br/>agentctl serve / login / status"]
```

| | default account (first) | any other account `NAME` |
|---|---|---|
| Claude | `~/.claude` + `~/.claude.json`, `CLAUDE_CONFIG_DIR` **unset** | `~/.claude-NAME` (everything, incl. its own `.claude.json`), `CLAUDE_CONFIG_DIR` set |
| Codex | `~/.codex`, `CODEX_HOME` unset | `~/.codex-NAME`, `CODEX_HOME` set |

The built-in profile IDs follow the list (`destinations.builtins`): `claude-NAME` and `codex-NAME` for each
account, plus the gateway profiles (`deepseek-flash`, `deepseek-pro`, `local`). IDs are persisted in chat
state, routes, task and job pins and traces, so an install keeps its account names once they are in use.

Verified on the host (Claude Code 2.1.331, codex-cli 0.172.0):
- `CLAUDE_CONFIG_DIR` moves credentials (`.credentials.json`), `settings.json`, `CLAUDE.md`, `projects/`
  (transcripts), history **and the `~/.claude.json` state file** (onboarding, trust, `oauthAccount`), which
  then lives inside the dir. Pointing it at `~/.claude` would therefore not be "the default" and would lose the
  default state, so the default account always runs with the variable removed (also when inherited from another
  account's session).
- `CODEX_HOME` moves `auth.json`, `config.toml`, `AGENTS.md`, `sessions/`, the sqlite state/history and logs.
  Codex refuses to start when the dir doesn't exist, so `agentctl login --account NAME` creates it first.
- Sessions are per account: a conversation can't be resumed on the other account. The account belongs to the
  chat and only `/new` changes it (with a fresh conversation and no history), and a usage-limit handoff passes
  history only to an agent on the same account, so messages don't cross accounts.

Isolation and sharing: other accounts' dirs are created by `agentctl login <p> --account NAME` (agent-owned, 0700; install
re-tightens them). agentctl runs as root but creates and chmods them as the agent and refuses a symlink there;
it runs `accounts.py` only as the agent with `python3 -I`, never as root with the agent's HOME. `provider_account_setup` symlinks the non-secret setup from the default dir (`common.sh
share_into`): Claude `CLAUDE.md`, `settings.json`, `skills`, `agents`, `commands`; Codex `AGENTS.md`,
`config.toml`, `skills`. Shared memory reaches every account through the same `autoMemoryDirectory` / injected rules.
Credentials are never linked or copied; `tg-send` refuses every login file and the whole dir of every non-default account
(`accounts.secret_paths`); no backup or upload copies home contents.

Each chat selects a profile with `/new PROFILE`. The bridge resolves the profile's login binding
for the conversation. See [Profiles](../setup/agent-profiles.md).

Remote Control uses `agent_settings.remote_control_account` (default: the default account). Changing it restarts
the service. Idle stop and `/host` count activity across all logins. A chat handoff uses the next profile's binding. A provider can declare an additional login with
`ACCOUNT_*` settings in `provider.sh`.

Risk: every account's sessions see the same shared memory, instructions and `~/files`, so keep data out of
what another account's sessions read where that matters (e.g. keep private notes out of `INSTRUCTIONS.md`).
