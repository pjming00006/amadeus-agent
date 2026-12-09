Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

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
  notes and reflections belong where the owner specifies. Memory holds only pointers to them. If the
  [personal vault](instance-switches.md#personal-knowledge-vault) is enabled, the memory prompt names it.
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
