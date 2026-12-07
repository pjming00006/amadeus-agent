"""Local provider: MCP server registration for lib/mcp_host/mcp_sync.py. The local provider runs Codex, so its
account's config.toml takes the same tables as the codex provider's: this runs providers/codex/mcp.py's code
in this module (one copy of the format; contract in mcp_sync's docstring).

Lean prompt (lib/prompt_profile.py): every MCP server's tool schemas go into every request, and the self-hosted
model's context window is small, so with the lean profile only the servers in agent_settings.local_mcp_servers
are registered (comma-separated names; "all" = every server meant for local; "none" = none). Default: LEAN.
The full profile registers every server meant for local unless local_mcp_servers says otherwise. Servers taken
out are removed from config.toml by the next sync (they're in the sync's state).

PROVIDER: whose settings these are (<PROVIDER>_mcp_servers, <PROVIDER>_prompt_profile); providers/deepseek/mcp.py
runs this file's code and sets its own name."""

import pathlib

_CODEX = pathlib.Path(__file__).resolve().parent.parent / "codex" / "mcp.py"
exec(compile(_CODEX.read_text(), str(_CODEX), "exec"))  # noqa: S102 (our own code, as mcp_sync loads it)

PROVIDER = "local"
LEAN = ("browser",)  # the general one: read any public page
_codex_sync = sync  # noqa: F821 (defined by the exec above)


def chosen(settings, profile):
    """The server names to register, or None for all of them."""
    raw = str(settings.get(f"{PROVIDER}_mcp_servers", "")).strip().lower()
    if raw == "all" or (not raw and profile != "lean"):
        return None
    if raw == "none":
        return set()
    names = {n.strip() for n in raw.replace(" ", ",").split(",") if n.strip()}
    return names or set(LEAN)


def sync(ctx, servers, state, settings=None):  # noqa: F811 (wraps codex's sync)
    import host_config  # host/lib is on sys.path in mcp_sync
    import prompt_profile
    settings = host_config.settings() if settings is None else settings
    keep = chosen(settings, prompt_profile.profile(PROVIDER, settings))
    if keep is not None:
        ctx.log(f"{PROVIDER} {ctx.account}: lean MCP set: {', '.join(sorted(keep)) or 'none'} "
                f"(agent_settings.{PROVIDER}_mcp_servers)")
        servers = [s for s in servers if s["name"] in keep]
    return _codex_sync(ctx, servers, state)
