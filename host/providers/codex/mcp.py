"""Codex: MCP server registration for lib/mcp_host/mcp_sync.py (contract in its docstring).

Servers go into the account's config.toml ($CODEX_HOME/config.toml; another account's is by
default a symlink to the default one, written through) as one table each, marked by a comment:

    # remote-agent MCP server nitan (host/mcp/servers; changes are overwritten)
    [mcp_servers.nitan]
    url = "http://127.0.0.1:39101/mcp"
    default_tools_approval_mode = "approve"   # no approval prompt: `codex exec` can't answer one
    enabled_tools = [...]                     # tools.allow (only these are loaded)
    disabled_tools = [...]                    # tools.deny

Ownership: a server is ours when this file wrote it (the names are kept in the returned state)
or its table carries the marker comment (in case the state is lost). Sync replaces managed
entries, including dotted assignments and inline members. Pruning removes entries for disabled
server names regardless of ownership. Both preserve unrelated values and comments, and verify
the parsed result before writing.
"""

import json
import re
import tomllib

MARK = "# remote-agent MCP server {name} (host/mcp/servers; changes are overwritten)"
MARK_RE = re.compile(r"^# remote-agent MCP server ([A-Za-z0-9_-]+) \(host/mcp/servers; changes are overwritten\)\s*$")

# lib/mcp_host/mcp_sync.py: link the default account's file into another account that has none.
SHARED = ("config.toml",)


def config_file(ctx):
    return ctx.account_dir / "config.toml"


def toml_str(s):
    return json.dumps(s, ensure_ascii=True)  # a JSON string is a valid TOML basic string


def toml_list(items):
    return "[" + ", ".join(toml_str(i) for i in items) + "]"


def table(server):
    lines = [MARK.format(name=server["name"]), f"[mcp_servers.{server['name']}]",
             f"url = {toml_str(server['url'])}", 'default_tools_approval_mode = "approve"']
    if server["allow"]:
        lines.append(f"enabled_tools = {toml_list(server['allow'])}")
    if server["deny"]:
        lines.append(f"disabled_tools = {toml_list(server['deny'])}")
    if server.get("startup_timeout_sec"):
        lines.append(f"startup_timeout_sec = {int(server['startup_timeout_sec'])}")
    if server.get("headers"):
        pairs = ", ".join(f"{toml_str(k)} = {toml_str(v)}" for k, v in sorted(server["headers"].items()))
        lines.append(f"http_headers = {{ {pairs} }}")
    if header := server.get("trace_header"):
        lines.append(f'env_http_headers = {{ {toml_str(header)} = "RA_TRACE_ID" }}')
    return "\n".join(lines)


def marked(text):
    return {m.group(1) for statement, parsed in statements(text)
            if not parsed and (m := MARK_RE.match(statement))}


def sync(ctx, servers, state):
    return _sync(ctx, servers, state)


def prune(ctx, blocked, state):
    return _sync(ctx, [], state, blocked=blocked)


def statements(text):
    """Use TOML parsing to keep multiline values together, even when they contain table headers."""
    pending = ""
    for line in text.splitlines(keepends=True):
        pending += line
        try:
            parsed = tomllib.loads(pending)
        except tomllib.TOMLDecodeError:
            continue
        yield pending, parsed
        pending = ""
    if pending:
        raise ValueError("Could not isolate TOML statements")


def prune_inline(statement, blocked):
    """Expand a top-level inline MCP table into dotted assignments so sync can add tables later."""
    remainder = statement.split("=", 1)[1].lstrip()[1:]
    kept = []
    while not remainder.lstrip().startswith("}"):
        for end in re.finditer(r"[,}]", remainder):
            member = remainder[:end.start()].strip()
            try:
                parsed = tomllib.loads("mcp_servers = {" + member + "}")["mcp_servers"]
            except tomllib.TOMLDecodeError:
                continue
            if parsed.keys() - blocked:
                kept.append(f"mcp_servers.{member}\n")
            remainder = remainder[end.start() + (end.group() == ","):]
            break
        else:
            raise ValueError("Could not isolate inline MCP entries")
    tail = remainder.lstrip()[1:]
    if tail.strip():  # keep the inline table's trailing comment
        kept.append(tail.lstrip(" \t"))
    return "".join(kept)


def prune_tables(text, removed):
    """Remove selected entries while preserving unrelated comments and values."""
    kept = []
    at_root = True
    in_mcp = drop_table = False
    for statement, parsed in statements(text):
        if not parsed:
            marker = MARK_RE.match(statement)
            if marker is None or marker.group(1) not in removed:
                kept.append(statement)
        elif statement.lstrip().startswith("["):
            at_root = False
            mcp = parsed.get("mcp_servers")
            in_mcp = isinstance(mcp, dict) and not mcp
            drop_table = isinstance(mcp, dict) and bool(mcp.keys() & removed)
            if not drop_table:
                kept.append(statement)
        elif not drop_table:
            mcp = parsed if in_mcp else parsed.get("mcp_servers", {}) if at_root else {}
            if not isinstance(mcp, dict) or not mcp.keys() & removed:
                kept.append(statement)
            elif not in_mcp and statement.split("=", 1)[1].lstrip().startswith("{") and (
                tomllib.loads(statement.split("=", 1)[0] + " = true") == {"mcp_servers": True}
            ):
                kept.append(prune_inline(statement, removed))
    return "".join(kept)


def _sync(ctx, servers, state, *, blocked=None):
    path = config_file(ctx)
    text = ctx.read_text(path) or ""
    before = tomllib.loads(text)  # unparseable: mcp_sync leaves the account alone
    existing = before.get("mcp_servers", {}) if isinstance(before.get("mcp_servers"), dict) else {}
    managed = set(state.get("servers", [])) | marked(text)
    ours = (managed if blocked is None else blocked) & set(existing)
    if blocked is not None and not ours:
        return {"servers": sorted(managed - blocked)}
    theirs = set(existing) - ours
    keep = []
    for s in servers:
        if s["name"] in theirs:
            ctx.log(f"codex {ctx.account}: MCP server {s['name']} is defined by hand in {path}; left alone")
        else:
            keep.append(s)
    new = prune_tables(text, managed if blocked is None else blocked)
    if blocked is None:
        tables = "\n\n".join(table(s) for s in keep)
        new = "\n\n".join(p for p in (new.strip("\n"), tables) if p)
        new = new + "\n" if new else ""
    after = tomllib.loads(new)  # raises before anything is written
    expect = {k: v for k, v in before.items() if k != "mcp_servers"}
    got = {k: v for k, v in after.items() if k != "mcp_servers"}
    want_servers = {n: v for n, v in existing.items() if n in theirs}
    want_servers.update({s["name"]: tomllib.loads(table(s))["mcp_servers"][s["name"]] for s in keep})
    if got != expect or after.get("mcp_servers", {}) != want_servers:
        raise ValueError(f"merging into {path} would change more than its remote-agent MCP servers")
    if new != text:
        ctx.write_text(path, new)
        names = sorted(ours) if blocked is not None else [s["name"] for s in keep]
        action = "removed disabled MCP servers" if blocked is not None else f"MCP servers in {path}"
        ctx.log(f"codex {ctx.account}: {action}: {', '.join(names) or 'none'}")
    if blocked is not None:
        return {"servers": sorted(managed - blocked)}
    return {"servers": sorted(s["name"] for s in keep)}


def registered(ctx):
    text = ctx.read_text(config_file(ctx)) or ""
    servers = tomllib.loads(text).get("mcp_servers", {})
    return set(servers) if isinstance(servers, dict) else set()
