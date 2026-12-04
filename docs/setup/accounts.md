Part of the setup and usage guides. Index: [README](../../README.md).

## Main and alt accounts

Each agent CLI can have two logins on the host: **main** (the original `make login`, in `~/.claude` /
`~/.codex`) and **alt** (a second set of Claude and ChatGPT logins, in `~/.claude-alt` / `~/.codex-alt`,
agent-only, mode 700). Using a second login here is your call; they're meant for simple dev jobs.

**Log in to the alt accounts once** (after this change is deployed): `make shell`, then
```
sudo agentctl login claude --account alt   # URL -> laptop browser, paste the code back
sudo agentctl login codex --account alt    # device code: open the link in a PRIVATE browser window
sudo agentctl status                        # "claude alt: logged in" etc.
```
Codex's device login only worked in a private window last time (a window signed in to another OpenAI
account gets in the way); the same trick helps with Claude. Logging in to a alt account doesn't touch
Remote Control or your main logins.

**Pick per chat from Telegram:** every Telegram chat (your DM with the bot, a group, ...) has its own agent
*and* account, so one chat can talk to claude/personal while another talks to claude/work.
`/new codex work`, `/new work`, `/new claude` (words in either order; what you leave out is kept, the
account falling back to main when the new agent doesn't have it) start a fresh conversation in that chat
only. It's refused, with the login command, when the alt account isn't set up. `/agent` shows this chat's
agent and account (▶), whether every agent's accounts are logged in, and what each agent supports.

**What uses which account:**

| Caller | Account |
|---|---|
| Telegram chat turns | the chat's account, picked with `/new` and kept until the next `/new`; replies on work are labeled `[claude (alt)]` |
| The usage-limit fallback | the same account on the fallback provider when it has one, else personal (then without the chat history, and the button says so: "Continue with codex (main)"); scheduled tasks never fall back onto another account |
| Scheduled tasks | the account of the chat that created it (`agent-tasks --account` overrides; `/at` and `/every` typed in Telegram: personal) |
| Dev jobs | `agent-dev start --account alt\|personal`, else the account of the chat that queued it; stored in the job (shown in `/jobs`, `/job`) |
| Remote Control (Claude app) | `agent_settings.remote_control_account` (default `main`); `/new` never changes or restarts it |
| `/agent`, `/usage` | show the account; `/usage` lists each logged-in account |

The work dirs get your non-secret setup as symlinks to the personal one: `CLAUDE.md` / `AGENTS.md`
(→ `~/agent-memory/INSTRUCTIONS.md`), Claude's `settings.json` (permissions, shared memory folder), skills.
Logins are never shared or copied. Shared memory (`~/agent-memory`) is the same for both accounts, so
avoid putting anything there (or in `INSTRUCTIONS.md`) you don't want in a alt-account session.
