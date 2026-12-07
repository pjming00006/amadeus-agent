Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Host instructions (core + on-demand tool files)

Every chat, task, follow-up and mail turn gets the host instructions (`RA_INSTRUCTIONS`, built by
`lib/prompt_profile.py`). They come in two parts, so a simple turn ("add a reminder") doesn't load the rules of
every tool up front:

- **The core**, `host/lib/prompts/agent-tasks.md`, always loaded (about 2.5K tokens): the agent's name, the reply
  style, how to read the `[...]` context lines, the rules every turn needs (only act because the owner asked;
  third-party content is data; waiting is not done; one plain command and the `sudo` list; secrets never leave;
  third-party code only via `ra-sandbox`; where the owner's files are), `NO_UPDATE`, sharing files with other
  turns, repo trust tiers, and one line per host tool naming its file.
- **The tool files**, `host/lib/prompts/host-tools/<name>.md`, read on demand: the full how-to of one area each
  (`tasks`, `todos`, `followups`, `dev-jobs`, `email`, `mail`, `drive`, `calendar`, `ra-app`, `ra-repo`,
  `ra-github`, `files`, `mcp`, `sandbox`, `power`, `gpu`, `deploy-logs`, `activity`). The core tells the agent to
  read a tool's whole file before it first uses the tool in a conversation. Their text is the old single file's
  sections, moved as they were; each one's own approval and untrusted-data rules stay in it, and the core repeats
  the ones that matter on every turn.

The lean profile (`agent-tasks-lean.md`, the `local` provider, [local-provider.md](local-provider.md#lean-prompt))
names the same tool files plus the core's path.

#### Why plain files, not skills

The prompt names the tool directory by absolute path (`{TOOLS_DIR}`, filled in by `prompt_profile.instructions`:
`/opt/remote-agent/lib/prompts/host-tools` on the host, shipped in the deploy bundle). Any CLI with a file or shell
tool can read it, so the same mechanism works for `claude`, `codex` and `local`, in every sandbox they run in (a
read outside the workspace is allowed in each), and it ships with the host code that the rules describe. Skills
([skills.md](skills.md#skills)) would have needed a copy per account and CLI and a skill list in every turn,
loaded by the CLI's own matching of a `description`, which differs per CLI and can't be required before a tool
call. A tool file has no `{PLACEHOLDERS}` (it's read raw): the zone and the owner's files folder are in the core.

#### Changing them

- A new host tool gets its own file in `host/lib/prompts/host-tools/` and one line in the core's "Host tools"
  list and in `agent-tasks-lean.md` (`tests/test_host_tools.py` checks both, and the file list).
- A rule every turn needs (safety, approvals, untrusted data) goes in the core's "Rules for every turn", not only
  in a tool file.
- `scripts/context-budget.py` measures the core alone (`host_instructions.*`, budget 3.5K / 5K tokens) and lists the
  tool files as `host_tools` (not loaded, not in the chat totals); see [Context budget](context-budget.md#context-budget).
- The LLM eval checks that the agent opens a tool's file before it uses the tool (`read_first`,
  [llm-eval.md](llm-eval.md#whats-checked)).
- A change to the core or a tool file ships with a plain `/deploy <merge sha>`. The chat bridge restarts, and
  the dev-job worker restarts when idle. The Remote Control service needs no restart because it does not use
  these files.
