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

Pick a profile with `/new codex-alt` or `/new claude-main`. Use `/profiles` to see its current name.
`/agent` shows the selected profile's login. `/usage` reports usage for each login.

When a chat's profile hits its usage limit, the chat switches to the next profile in the chain by itself, on its
own login. The new conversation carries the earlier turns (from the transcript store) and the previous summary,
also from one login to another.
Background work uses its own [routing](routing.md). Remote Control keeps
`agent_settings.remote_control_account` (default `main`).

The work dirs get your non-secret setup as symlinks to the personal one: `CLAUDE.md` / `AGENTS.md`
(→ `~/agent-memory/INSTRUCTIONS.md`), Claude's `settings.json` (permissions, shared memory folder), skills.
Logins are never shared or copied. Shared memory (`~/agent-memory`) is the same for both accounts, so
avoid putting anything there (or in `INSTRUCTIONS.md`) you don't want in a alt-account session.
