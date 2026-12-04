"""Local provider: MCP server registration for lib/mcp_host/mcp_sync.py. The local provider runs Codex, so its
account's config.toml takes the same tables as the codex provider's: this runs providers/codex/mcp.py's code
in this module (one copy of the format; contract in mcp_sync's docstring)."""

import pathlib

_CODEX = pathlib.Path(__file__).resolve().parent.parent / "codex" / "mcp.py"
exec(compile(_CODEX.read_text(), str(_CODEX), "exec"))  # noqa: S102 (our own code, as mcp_sync loads it)
