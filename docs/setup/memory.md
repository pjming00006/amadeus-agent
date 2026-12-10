Part of the setup and usage guides. Index: [README](../../README.md).

## Shared agent memory

Claude Remote Control, Telegram chat agents, and dev-job agents share `~/agent-memory/` (on the persistent volume).
For Codex, this applies to Telegram chats and dev jobs; the interactive Codex tmux session currently receives the
shared `INSTRUCTIONS.md` through `~/.codex/AGENTS.md`, but does not receive the memory rules/index or writable memory access.
- `MEMORY.md`: the index, one line per memory; `<name>.md`: one fact each, with `name` / `description` /
  `metadata.type` frontmatter. Claude writes there natively (`autoMemoryDirectory`); Codex and other providers
  get the rules and the current index with every chat turn and dev job (`host/lib/prompts/agent-memory.md`).
- `INSTRUCTIONS.md`: your instructions for every agent. `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md` are
  symlinks to it. It's private to the host: edit it there (`make shell`), never commit it.

`agentctl install` sets this up and migrates old per-project Claude memories without losing any (name clashes
are kept under a new name; conflicting index notes are archived under `.migration/` and logged in the deploy output).
Details in docs/ARCHITECTURE.md.

Use the [instance switches](../architecture/instance-switches.md#shared-memory-and-backup)
to keep shared memory local, set a backup target or turn off shared memory.

What goes in memory: your **preferences and working context** (how you like agents to work, corrections,
standing decisions, ongoing projects with agents, pointers). Not your knowledge base: diaries, learning and
reading notes and reflections go where you specify. Memory only points to them. `README.md` in the
folder explains the format and how any future agent CLI should use the folder. The host creates it if
absent and refreshes its generated notes guidance when the vault setting changes. It preserves owner edits.

### Nightly backup to GitHub

With the default policy, every day at 23:30 in the owner's time zone (or at the next boot, if the host was stopped then) the
`remote-agent-memory-backup.timer` runs `host/lib/memory-backup.sh` as the agent user: plain bash, git and
rsync, no agent turn, no credits. It mirrors `~/agent-memory/` into the clone
`~/workspace/remote-agent-memory`, commits `sync YYYY-MM-DD: N changed` only when something changed, and
pushes `main` (fast-forward only, never forced). Files that look like secrets (private key blocks, GitHub,
AWS, Anthropic, OpenAI, Slack, Google or Telegram token formats) are held back and logged by name.
`.migration/` and editor/tmp files are ignored. It doesn't keep the host up: it writes no agent
transcripts and is done in seconds.

For new backups, set `memory.repo` to your private GitHub repo, for example `OWNER/memory-backup`, and follow
the [checkout and credential setup](../architecture/instance-switches.md#shared-memory-and-backup).
The legacy policy still uses the existing checkout above and its configured Git origin.
If that checkout is missing, the legacy run logs "remote not set up" and exits 0.

- `sudo agentctl status` shows `memory backup: <time> <ok|skipped|warning|error>: …` and the next run.
- `sudo agentctl memory-backup` runs it now. Logs: `journalctl -u remote-agent-memory-backup`.
- If it says "diverged" (someone pushed other commits), fix the clone by hand; it never force-pushes.

### Manual export

Run `sudo agentctl memory export DIRECTORY` with an existing directory writable by the agent
outside the shared memory folder. It prints the path of the dated, unencrypted `tar.gz` archive.
The archive includes the entire folder, including hidden files, and preserves symlinks as links.
The command works with nightly backup disabled.
