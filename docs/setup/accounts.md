Part of the setup and usage guides. Index: [README](../../README.md).

## Login accounts

Each agent CLI has one login per **account** on the host. The install's accounts are an ordered list in
`agent_settings.accounts` (comma-separated, in your private `terraform.tfvars`). Without it, the install has
one account, `main`. The first account is the default: it uses the CLI's own dir (`~/.claude` / `~/.codex`,
the original `make login`). Every other account `NAME` gets its own dir, `~/.claude-NAME` / `~/.codex-NAME`
(agent-only, mode 700). Names are 1 to 16 lowercase letters and digits, starting with a letter.

**Add a second login account:**
1. In `terraform/envs/prod/terraform.tfvars`, list the accounts, the default first:
   ```hcl
   agent_settings = {
     # ...
     accounts = "main,alt"
   }
   ```
   Keep the existing default name first: the built-in profile IDs (`claude-main`, `codex-main`) and the
   saved chats, tasks and routes that use them follow these names.
2. Deploy (`make deploy`, or `/deploy` from Telegram).
3. Log in once: `make shell`, then
   ```
   sudo agentctl login claude --account alt   # URL -> laptop browser, paste the code back
   sudo agentctl login codex --account alt    # device code: open the link in a PRIVATE browser window
   sudo agentctl status                       # "claude alt: logged in" etc.
   ```
Codex's device login works best in a private window (a window signed in to another OpenAI account gets in
the way); the same trick helps with Claude. Logging in to another account doesn't touch Remote Control or the
default logins.

Each account adds the built-in profiles `claude-NAME` and `codex-NAME`. Pick one with `/new codex-alt` or
`/new claude-main`. Use `/profiles` to see its current name. `/agent` shows the selected profile's login.
`/usage` reports usage for each login.

When a chat's profile hits its usage limit, the chat switches to the next profile in the chain by itself, on its
own login. The new conversation carries the earlier turns (from the transcript store) and the previous summary,
also from one login to another.
Background work uses its own [routing](routing.md). Remote Control keeps
`agent_settings.remote_control_account` (default: the default account).

Other account dirs get your non-secret setup as symlinks to the default one: `CLAUDE.md` / `AGENTS.md`
(→ `~/agent-memory/INSTRUCTIONS.md`), Claude's `settings.json` (permissions, shared memory folder), skills.
Logins are never shared or copied. Shared memory (`~/agent-memory`) is the same for every account, so
avoid putting anything there (or in `INSTRUCTIONS.md`) you don't want in another account's sessions.
