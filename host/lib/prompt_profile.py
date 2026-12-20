"""Prompt profiles: how much host context a provider's chat turns carry (docs/architecture/local-provider.md
"Lean prompt").

- full (default): lib/prompts/agent-tasks.md (the core: reply style, the rules every turn needs, one line per host
  tool), plus lib/prompts/agent-memory.md with the MEMORY.md index for providers without native memory
  (lib/agent_memory.py), and every MCP server meant for the provider.
- lean: for a model with a small context window (the self-hosted one): lib/prompts/agent-tasks-lean.md (the
  reply rules + where the full rules are) and
  lib/prompts/agent-memory-lean.md (no index inline: the agent reads MEMORY.md when it needs it); its
  providers/<name>/mcp.py may register fewer MCP servers (providers/local/mcp.py).

Both profiles load only that much up front. Each host tool's how-to is its own file in lib/prompts/host-tools/
(TOOLS_DIR, SECTIONS), named by absolute path in the prompt; the agent reads a tool's file before it uses the tool
(on demand, any CLI with a file-reading or shell tool: claude, codex, local). Those files are read as they are, so
they have no {PLACEHOLDERS} (a test checks).

A provider opts in with `PROMPT_PROFILE=lean` in its provider.sh; agent_settings.<agent>_prompt_profile
(full | lean) overrides that. scripts/prompt-size.py measures both. Stdlib only.
"""

import json
import pathlib
import re

import accounts
import host_config
from mcp_host import mcp_registry

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
PROMPTS = RA_ROOT / "lib/prompts"
PROFILES = ("full", "lean")
TASKS = {"full": PROMPTS / "agent-tasks.md", "lean": PROMPTS / "agent-tasks-lean.md"}
MEMORY = {"full": PROMPTS / "agent-memory.md", "lean": PROMPTS / "agent-memory-lean.md"}
TOOLS_DIR = PROMPTS / "host-tools"
# Keep the unfiltered guide outside the directory agents are sent to for on-demand reads.
MCP_GUIDE = PROMPTS / "mcp.md"


def sections(tools_dir=TOOLS_DIR):
    """{name: path} of the on-demand host tool files (lib/prompts/host-tools/<name>.md), sorted by name."""
    return {p.stem: p for p in sorted(pathlib.Path(tools_dir).glob("*.md"))}


def declared(agent, root=RA_ROOT):
    """PROMPT_PROFILE=... in providers/<agent>/provider.sh, or "full"."""
    text = accounts.provider_text(agent, pathlib.Path(root))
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


def app_guidance(settings):
    """Only advertise configured apps. Detailed tool instructions stay on demand."""
    for path in sorted((RA_ROOT / "modules").glob("*/apps/*.json")):
        try:
            manifest = json.loads(path.read_text())
            hint = manifest["guidance"]
            # As in ra-app, a manifest without "requires" is enabled by its presence.
            if "requires" in manifest:
                required = manifest["requires"].values()
                if not required or not all(settings.get(key) for key in required):
                    continue
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            continue  # A broken app is diagnosed by ra-app, never a reason to lose chat.
        guide = path.with_suffix(".md")
        yield f"- {hint}" + (f" Read {guide}." if guide.is_file() else "")


def instructions(agent, timezone, now, files_dir, settings=None):
    """The chat instructions template of the agent's profile, filled in (without the memory section)."""
    switches = host_config.instance_policy()
    policy = switches.load()
    allowed = switches.mcp_allowlist(policy)
    telegram = (policy or {}).get("channels", {}).get("telegram") is not False
    if telegram:
        if settings is None:
            settings = host_config.settings()
        text = TASKS[profile(agent, settings)].read_text()
        hints = list(app_guidance(settings))
        if hints:
            text += "\n# Apps with secrets (read ra-app.md first)\n\n" + "\n".join(hints) + "\n"
    else:
        text = (PROMPTS / "channel-independent.md").read_text()
    guide_link = f"- MCP tools and `sudo ra-homeline`: read {MCP_GUIDE}." if telegram and allowed is None else ""
    text = text.replace("{MCP_GUIDE}\n", guide_link + "\n" if guide_link else "")
    if allowed is not None:
        enabled = {s["name"] for s in mcp_registry.enabled(mcp_registry.load(allowlist=allowed))}
        if enabled:
            text += "\n" + mcp_registry.filter_guidance(MCP_GUIDE.read_text(), enabled)
    return (text.replace("{TIMEZONE}", timezone).replace("{NOW}", now).replace("{FILES_DIR}", str(files_dir))
            .replace("{CORE_RULES}", str(TASKS["full"])).replace("{TOOLS_DIR}", str(TOOLS_DIR)))
