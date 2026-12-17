Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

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
  c -.->|"share_into (symlinked dir)"| cw["~/.claude-NAME/skills"]
  x -.-> xw["~/.codex-NAME/skills"]
```

- Which providers: the main one and every `chat_fallback` one whose `provider.sh` sets `SKILLS_DIR=skills`
  (the folder inside its account dir, `lib/accounts.py`; claude and codex do). Another account's `skills` is a
  symlink to the default one (`provider_account_setup` → `share_into ... skills`), so it is covered; if it is
  a real directory instead, it gets its own copy. `ensure_skills` runs before `refresh_extra_accounts`, so the
  default dir exists when the link is made.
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
