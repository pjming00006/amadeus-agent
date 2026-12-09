"""Shared agent memory: one folder (~/agent-memory) for every agent on the host.

agentctl install (lib/shared-memory.sh) creates the folder, points Claude Code's
autoMemoryDirectory at it and links the shared instructions file. Providers whose
CLI has its own memory feature declare it in provider.sh:

    provider_native_memory() { :; }

and get nothing extra. Every other provider gets memory_section(): the rules and
file format (lib/prompts/agent-memory.md) plus the current MEMORY.md index, read fresh on
each turn, appended to RA_INSTRUCTIONS by the Telegram bridge and dev jobs (the lean prompt profile:
lib/prompts/agent-memory-lean.md, no index; lib/prompt_profile.py).
"""

import os
import pathlib
import re

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATE = RA_ROOT / "lib/prompts/agent-memory.md"
INDEX_MAX_CHARS = 12000  # keeps a runaway index from swamping the prompt


def memory_dir():
    """Same default as lib/shared-memory.sh and common.sh's memory_dir."""
    return pathlib.Path(os.environ.get("RA_MEMORY_DIR") or pathlib.Path.home() / "agent-memory")


def native_memory(agent):
    """True when providers/<agent>/provider.sh declares provider_native_memory."""
    try:
        text = (RA_ROOT / "providers" / agent / "provider.sh").read_text()
    except OSError:
        return False
    return re.search(r"^provider_native_memory\(\)", text, re.M) is not None


def memory_section(agent, profile=None):
    """Memory instructions for agents without native memory, or "" (native, or no template). An agent with the
    lean prompt profile (lib/prompt_profile.py) gets the short rules without the index (it reads MEMORY.md)."""
    if native_memory(agent):
        return ""
    import prompt_profile  # same directory; imported here: host_config isn't needed for native agents
    from host_config import instance_policy

    switches = instance_policy()
    vault = switches.vault(switches.load())
    lean = (profile or prompt_profile.profile(agent)) == "lean"
    try:
        template = (prompt_profile.MEMORY["lean"] if lean else TEMPLATE).read_text()
    except OSError:
        return ""
    notes = ""
    if vault["enabled"]:
        notes = TEMPLATE.with_name("agent-memory-vault.md").read_text().replace(
            "{VAULT_REPO}", vault["repo"].split("/")[1]).replace("{VAULT_PATH}", vault["clone_path"])
    template = template.replace("{PERSONAL_NOTES}\n", notes)
    if lean:
        return template.replace("{MEMORY_DIR}", str(memory_dir())).replace("{FULL_RULES}", str(TEMPLATE))
    d = memory_dir()
    try:
        index = (d / "MEMORY.md").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        index = ""
    if len(index) > INDEX_MAX_CHARS:
        index = index[:INDEX_MAX_CHARS] + "\n… (index truncated; read the file for the rest)"
    return template.replace("{MEMORY_DIR}", str(d)).replace("{INDEX}", index or "(empty: no memories yet)")


def with_memory(agent, instructions):
    """instructions plus the memory section when the agent needs it."""
    section = memory_section(agent)
    return f"{instructions.rstrip()}\n\n{section}" if section else instructions
