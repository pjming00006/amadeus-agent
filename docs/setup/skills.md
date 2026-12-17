Part of the setup and usage guides. Index: [README](../../README.md).

## Skills (reusable agent instructions)

Skills are folders with a `SKILL.md` (front matter `name` + `description`, then instructions) and optional
`scripts/`. Claude Code and Codex load them on demand when a request matches the description. Ours live in
the repo under `host/skills/<name>/`: `award-trip-search` (award round trips with the seats-aero MCP) and
`flight-price-baseline` (cash-fare baselines with the google-flights MCP, saved to the vault).

- **The repo is the source of truth.** Every `agentctl install` (`make deploy`, Telegram `/deploy`) copies each
  skill into `~/.claude/skills/<name>` and `~/.codex/skills/<name>` (the main and `chat_fallback` providers;
  other accounts share the default skills dir). A copy edited on the host is overwritten on the next deploy
  (the edited one is first moved to `~/.claude/skills-backup/<name>-<time>`), so **copy host edits back into
  `host/skills/<name>/` and commit them** (or ask the agent to open a dev job for it).
- Add one: create `host/skills/<name>/SKILL.md` (lowercase name, `-`/`_`, not `synced`), scripts executable
  and stdlib-only, `make validate`, deploy.
- Other skills on the host (Claude's `synced/` from claude.ai, Codex's `.system/`, any you made by hand under
  another name) are never touched. Check: `make shell`, then `sudo agentctl skills status`.
- Details: docs/ARCHITECTURE.md "Skills".
