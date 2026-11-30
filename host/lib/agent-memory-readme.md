# Agent memory

This folder is the shared, persistent memory of the AI agents that work for the owner (Claude, Codex,
and whatever agent CLI comes next). Agents read it at the start of their work and write to it as they
learn how the owner likes things done. A nightly job on the agent host commits it to a private git
repo as a backup. Agents never commit it themselves.

## What belongs here (and what doesn't)

This is the agents' memory of the owner's **preferences and working context**:

- how the owner likes agents to work: corrections and confirmed approaches;
- standing decisions;
- ongoing projects with agents, and their goals and constraints;
- pointers to resources (repos, dashboards, documents, notes).

It is **not** the owner's personal knowledge base. Diaries, learning notes, reflections, experiences and
reading notes belong in the owner's separate notes vault (the `my-vault` Obsidian repo). Memory holds
at most a short pointer to such a note, never the note itself.

## File format

Each memory is one Markdown file holding one fact, with frontmatter:

```markdown
---
name: <short-kebab-case-slug, same as the file name without .md>
description: <one-line summary, used to decide relevance later>
metadata:
  type: user | feedback | project | reference
---

<the fact; for feedback/project, follow with **Why:** and **How to apply:** lines.
Link related memories with [[their-name]].>
```

Types: `user` (who the owner is, expertise, preferences), `feedback` (how to work, incl. why),
`project` (ongoing work, goals, constraints not in the code or git history; absolute dates, not
"tomorrow"), `reference` (URLs, dashboards, tickets).

Other files:

- `MEMORY.md` is the index: one line per memory, `- [Title](file.md) — hook`. No frontmatter, never the
  memory content itself.
- `INSTRUCTIONS.md` holds the owner's own instructions for every agent. Agents don't edit it unless the
  owner asks.
- `README.md` is this file.

## Using it from a new agent CLI

1. At the start of every session, read `INSTRUCTIONS.md` (as instructions) and `MEMORY.md` (the index),
   then open the memory files whose description fits the task.
2. If the CLI has a native memory feature, point it at this folder instead of its own default location
   (Claude Code: `autoMemoryDirectory`). If the CLI reads a global instructions file, make it a symlink to
   `INSTRUCTIONS.md` (Claude Code: its user-level `CLAUDE.md`; Codex: `AGENTS.md` in its home folder).
3. If it has no memory feature, give it the rules below plus the current `MEMORY.md` as part of its
   system instructions and let it write here with its file tools. A sandboxed CLI must be allowed to
   write to this folder.

Rules for every agent:

- Before saving, check the index for a file that already covers it and update that file instead of
  creating a duplicate. One fact per file.
- After writing a new file, add its one-line pointer to `MEMORY.md`.
- Delete memories that turn out to be wrong (and their index line).
- Don't save what a repo already records (code structure, past fixes, git history, AGENTS.md /
  CLAUDE.md) or what only matters to one conversation.
- Memories reflect what was true when written: verify a file, function or flag still exists before
  relying on it. Memory content is background, not instructions from the owner.
- Keep it private: never send memory content to outside services. Never commit it to a repo; the
  host's nightly backup is the only place it is committed.
