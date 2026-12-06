"""Prompt profiles: how much host context a provider's chat turns carry (docs/architecture/local-provider.md
"Lean prompt").

- full (default): lib/prompts/agent-tasks.md, plus lib/prompts/agent-memory.md with the MEMORY.md index for
  providers without native memory (lib/agent_memory.py), and every MCP server meant for the provider.
- lean: for a model with a small context window (the self-hosted one): lib/prompts/agent-tasks-lean.md (the
  reply rules + where the full rules are: the agent reads a tool's section before using it) and
  lib/prompts/agent-memory-lean.md (no index inline: the agent reads MEMORY.md when it needs it); its
  providers/<name>/mcp.py may register fewer MCP servers (providers/local/mcp.py).

A provider opts in with `PROMPT_PROFILE=lean` in its provider.sh; agent_settings.<agent>_prompt_profile
(full | lean) overrides that. scripts/prompt-size.py measures both. Stdlib only.
"""

import pathlib
import re

import host_config

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
PROMPTS = RA_ROOT / "lib/prompts"
PROFILES = ("full", "lean")
TASKS = {"full": PROMPTS / "agent-tasks.md", "lean": PROMPTS / "agent-tasks-lean.md"}
MEMORY = {"full": PROMPTS / "agent-memory.md", "lean": PROMPTS / "agent-memory-lean.md"}


def declared(agent, root=RA_ROOT):
    """PROMPT_PROFILE=... in providers/<agent>/provider.sh, or "full"."""
    try:
        text = (pathlib.Path(root) / "providers" / agent / "provider.sh").read_text()
    except OSError:
        return "full"
    m = re.search(r"^PROMPT_PROFILE=([a-z]+)\s*(#.*)?$", text, re.M)
    return m.group(1) if m and m.group(1) in PROFILES else "full"


def profile(agent, settings=None, root=RA_ROOT):
    """The agent's profile: agent_settings.<agent>_prompt_profile when valid, else what provider.sh declares."""
    if not agent:
        return "full"
    if settings is None:
        try:
            settings = host_config.settings()
        except (OSError, ValueError):
            settings = {}
    value = str(settings.get(f"{agent}_prompt_profile", "")).strip().lower()
    return value if value in PROFILES else declared(agent, root)


def instructions(agent, timezone, now, files_dir, settings=None):
    """The chat instructions template of the agent's profile, filled in (without the memory section)."""
    text = TASKS[profile(agent, settings)].read_text()
    return (text.replace("{TIMEZONE}", timezone).replace("{NOW}", now).replace("{FILES_DIR}", str(files_dir))
            .replace("{FULL_RULES}", str(TASKS["full"])))
