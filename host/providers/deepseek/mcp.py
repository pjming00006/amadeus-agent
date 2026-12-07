"""DeepSeek provider: MCP server registration for lib/mcp_host/mcp_sync.py. It runs Codex like the local
provider, so this runs providers/local/mcp.py's code (which runs codex's: one copy of the format) under its own
name: agent_settings.deepseek_mcp_servers picks the servers ("all" / "none" / names). Its prompt profile is full
by default, so every server meant for deepseek is registered unless that setting says otherwise."""

import pathlib

_LOCAL = pathlib.Path(__file__).resolve().parent.parent / "local" / "mcp.py"
exec(compile(_LOCAL.read_text(), str(_LOCAL), "exec"))  # noqa: S102 (our own code, as mcp_sync loads it)

PROVIDER = "deepseek"
