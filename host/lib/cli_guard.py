"""Dev-job guard against other agent CLIs (RA_CLI_GUARD).

Background dev jobs (lib/devjobs/dev_jobs.py) must not hand work to other agents: the dev and reviewer
sessions get RA_CLI_GUARD, a directory of stubs named after the agent CLIs that print why and exit
126. Every provider_chat puts it first on its CLI's PATH (lib/common.sh cli_guard_path, after
resolving its own CLI), and providers that have deny rules add them per stub name (claude:
--disallowedTools Bash rules). Not a sandbox: an absolute path to a real CLI gets past the stubs.
Telegram chats and scheduled tasks don't get it; there agent-tasks.md asks the agent not to, unless
the owner explicitly asks. Built-in subagents (Claude's Agent tool) are never affected.
"""

import pathlib
import re

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent

# Commands a dev-job session must not run: every provider's CLI (host/providers/<name>/ is named after
# it: claude, codex; a provider that runs another one's CLI says so with CLI_COMMAND=<name> in its provider.sh,
# e.g. local runs codex) plus the host tools that start agent sessions (agent-dev queues a job, agentctl
# serves and logs in). Telegram chats and scheduled tasks don't get the guard: there the owner may ask.
WRAPPER_CLIS = ("agent-dev", "agentctl")
CLI_GUARD_STUB = """#!/bin/sh
echo "{name}: blocked in remote-agent background dev jobs. Don't hand work to other agent CLIs \\
(codex, claude, agent-dev, agentctl); do it yourself, or use your own built-in subagents." >&2
exit 126
"""


def names(root=RA_ROOT):
    """The guarded command names: every provider's CLI plus WRAPPER_CLIS, sorted."""
    providers = set()
    for p in (pathlib.Path(root) / "providers").glob("*/provider.sh"):
        m = re.search(r"^CLI_COMMAND=([A-Za-z0-9_.-]+)\s*$", p.read_text(), re.M)
        providers.add(m.group(1) if m else p.parent.name)
    return sorted(providers | set(WRAPPER_CLIS))


def ensure(guard_dir, guarded=None):
    """Writes the RA_CLI_GUARD directory: one executable stub per guarded CLI name that prints why and exits
    126. Providers put it first on the agent's PATH for dev-job turns (lib/common.sh cli_guard_path),
    and the claude provider turns each name into --disallowedTools Bash rules. Rewritten only when
    it differs; stubs for names no longer guarded are removed. Returns the directory."""
    guard_dir = pathlib.Path(guard_dir)
    guarded = names() if guarded is None else guarded
    guard_dir.mkdir(parents=True, exist_ok=True)
    for name in guarded:
        stub, text = guard_dir / name, CLI_GUARD_STUB.format(name=name)
        if not (stub.is_file() and stub.read_text() == text):
            tmp = guard_dir / f".{name}.tmp"
            tmp.write_text(text)
            tmp.chmod(0o755)
            tmp.replace(stub)
    for old in guard_dir.iterdir():
        if old.name not in guarded and not old.name.startswith("."):
            old.unlink(missing_ok=True)
    return guard_dir
