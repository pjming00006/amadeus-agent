"""Codex: MCP server registration for lib/mcp_sync.py (contract in its docstring).

Servers go into the account's config.toml ($CODEX_HOME/config.toml; a alt account's may be a
symlink to the personal one, written through) as [mcp_servers.<name>] tables inside ONE marked
block at the end of the file, which this file rewrites as a whole:

    # BEGIN remote-agent MCP servers ...
    [mcp_servers.nitan]
    url = "http://127.0.0.1:39101/mcp"
    default_tools_approval_mode = "approve"   # no approval prompt: `codex exec` can't answer one
    enabled_tools = [...]                     # tools.allow (only these are loaded)
    disabled_tools = [...]                    # tools.deny
    # END remote-agent MCP servers

Everything outside the block is the owner's and never changes; a server the owner defined
outside it wins (skipped here). The result must parse (tomllib) or nothing is written.
"""

import json
import re
import tomllib

BEGIN = "# BEGIN remote-agent MCP servers (host/lib/mcp_sync.py from host/mcp/servers; edits here are overwritten)"
END = "# END remote-agent MCP servers"
BLOCK_RE = re.compile(r"\n*^# BEGIN remote-agent MCP servers.*?^# END remote-agent MCP servers[^\n]*\n?",
                      re.M | re.S)


def config_file(ctx):
    return ctx.account_dir / "config.toml"


def split(text):
    """(the owner's part, our block or "")."""
    m = BLOCK_RE.search(text)
    if not m:
        return text, ""
    return text[:m.start()] + text[m.end():], m.group(0)


def toml_str(s):
    return json.dumps(s, ensure_ascii=True)  # a JSON string is a valid TOML basic string


def toml_list(items):
    return "[" + ", ".join(toml_str(i) for i in items) + "]"


def table(server):
    lines = [f"[mcp_servers.{server['name']}]", f"url = {toml_str(server['url'])}",
             'default_tools_approval_mode = "approve"']
    if server["allow"]:
        lines.append(f"enabled_tools = {toml_list(server['allow'])}")
    if server["deny"]:
        lines.append(f"disabled_tools = {toml_list(server['deny'])}")
    if server.get("startup_timeout_sec"):
        lines.append(f"startup_timeout_sec = {int(server['startup_timeout_sec'])}")
    if server.get("headers"):
        pairs = ", ".join(f"{toml_str(k)} = {toml_str(v)}" for k, v in sorted(server["headers"].items()))
        lines.append(f"http_headers = {{ {pairs} }}")
    return "\n".join(lines)


def sync(ctx, servers, state):
    ctx.share("config.toml")
    path = config_file(ctx)
    text = ctx.read_text(path) or ""
    rest, _old = split(text)
    owner = tomllib.loads(rest)  # unparseable: mcp_sync leaves the account alone
    theirs = owner.get("mcp_servers", {}) if isinstance(owner.get("mcp_servers"), dict) else {}
    tables = []
    for s in servers:
        if s["name"] in theirs:
            ctx.log(f"codex {ctx.account}: MCP server {s['name']} is defined by hand in {path}; left alone")
            continue
        tables.append(table(s))
    body = rest.rstrip("\n")
    if tables:
        block = "\n".join([BEGIN, "\n\n".join(tables), END])
        new = (body + "\n\n" if body else "") + block + "\n"
    else:
        new = body + "\n" if body else ""
    if new != text:
        parsed = tomllib.loads(new)  # raises before anything is written
        for s in servers:
            if s["name"] not in theirs and s["name"] not in parsed.get("mcp_servers", {}):
                raise ValueError(f"{s['name']} missing after the merge")
        if new or text:
            ctx.write_text(path, new)
        names = sorted(s["name"] for s in servers if s["name"] not in theirs)
        ctx.log(f"codex {ctx.account}: MCP servers in {path}: {', '.join(names) or 'none'}")
    return {}


def registered(ctx):
    text = ctx.read_text(config_file(ctx)) or ""
    servers = tomllib.loads(text).get("mcp_servers", {})
    return set(servers) if isinstance(servers, dict) else set()
