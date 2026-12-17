"""Claude Code: MCP server registration for lib/mcp_host/mcp_sync.py (contract in its docstring).

Servers: user scope, i.e. "mcpServers" in the account's state file: "<default dir name>.json" in
$HOME for the default account (CLAUDE_CONFIG_DIR unset), the same name inside the account dir for
any other account (CLAUDE_CONFIG_DIR set). Same place `claude mcp add --scope user` writes; every session of the account loads it
(`claude -p` chats, tasks and dev jobs, Remote Control). Entry: {"type": "http", "url": ...}.

Permissions: the account's settings.json "permissions" (another account's is a symlink to the
default one, written through): allow "mcp__<name>" (all its tools) or one "mcp__<name>__<tool>"
per allowed tool; deny "mcp__<name>__<tool>" per denied tool. Headless runs then never stop at a
permission prompt for them.

Ownership: the state remembers which servers (and the exact entry) and which rules this file
added. It only ever removes those, and leaves an entry the owner changed or added alone.
An explicit instance opt-out also removes registration entries that the owner added. Permission
rules still use the ownership ledger.
"""

import json

# lib/mcp_host/mcp_sync.py: link the default account's settings into another account that has none. The
# file stays shared; the per-account state below keeps each account's rules apart.
SHARED = ("settings.json",)


def state_file(ctx):
    name = f"{ctx.default_dir.name}.json"
    return ctx.home / name if ctx.account_dir == ctx.default_dir else ctx.account_dir / name


def _load(ctx, path):
    text = ctx.read_text(path)
    if text is None or not text.strip():
        return {}
    data = json.loads(text)  # invalid JSON raises: mcp_sync leaves the account alone
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def entry(server):
    e = {"type": "http", "url": server["url"]}
    headers = dict(server.get("headers", {}))
    if header := server.get("trace_header"):
        headers[header] = "${RA_TRACE_ID:-untracked}"
    if headers:
        e["headers"] = headers
    return e


def rules(server):
    n = server["name"]
    allow = [f"mcp__{n}__{t}" for t in server["allow"]] or [f"mcp__{n}"]
    return allow, [f"mcp__{n}__{t}" for t in server["deny"]]


def sync(ctx, servers, state):
    return _sync(ctx, servers, state, set())


def prune(ctx, blocked, state):
    return _sync(ctx, None, state, blocked)


def _sync(ctx, servers, state, blocked):
    path = state_file(ctx)
    cfg = _load(ctx, path)
    current = cfg.get("mcpServers")
    current = dict(current) if isinstance(current, dict) else {}
    ours = dict(state.get("servers", {}))
    for name in blocked:
        if name in current:
            del current[name]
            ctx.log(f"claude {ctx.account}: removed disabled MCP server {name}")
        ours.pop(name, None)
    wanted = {s["name"] for s in servers} if servers is not None else set(ours)
    for name in list(ours):
        if name not in wanted:
            if current.get(name) == ours[name]:
                del current[name]
                ctx.log(f"claude {ctx.account}: removed MCP server {name}")
            del ours[name]
    for s in servers or []:
        want = entry(s)
        have = current.get(s["name"])
        if have is not None and s["name"] not in ours and have != want:
            ctx.log(f"claude {ctx.account}: MCP server {s['name']} was added by hand; left alone")
            continue
        if have != want:
            current[s["name"]] = want
            ctx.log(f"claude {ctx.account}: registered MCP server {s['name']} ({s['url']})")
        ours[s["name"]] = want
    if current != (cfg.get("mcpServers") or {}):
        cfg["mcpServers"] = current
        ctx.write_text(path, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")

    added = {"allow": list(state.get("allow", [])), "deny": list(state.get("deny", []))}
    settings_path = ctx.account_dir / "settings.json"
    settings = _load(ctx, settings_path)
    perms = settings.get("permissions")
    perms = dict(perms) if isinstance(perms, dict) else {}
    before = json.dumps(perms, sort_keys=True)
    prefixes = {"mcp__" + name for name in blocked}

    def allowed(rule):
        return "__".join(rule.split("__", 2)[:2]) not in prefixes

    for kind, idx in (("allow", 0), ("deny", 1)):
        want = ([r for s in servers if s["name"] in ours for r in rules(s)[idx]]
                if servers is not None else added[kind])
        want = [r for r in want if allowed(r)]
        have = [r for r in perms.get(kind, []) if isinstance(r, str)] if isinstance(perms.get(kind), list) else []
        others = [r for r in perms.get(kind, []) if not isinstance(r, str)] if isinstance(perms.get(kind), list) else []
        mine = [r for r in added[kind] if r in want]  # ours and still wanted
        have = [r for r in have if r in want or r not in added[kind]]  # drop ours that aren't wanted
        for r in want if servers is not None else []:
            if r not in have:
                have.append(r)
                mine.append(r)
        added[kind] = sorted(set(mine))
        if have or others or kind in perms:
            perms[kind] = have + others
    if json.dumps(perms, sort_keys=True) != before:
        settings["permissions"] = perms
        ctx.write_text(settings_path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
    return {"servers": ours, "allow": added["allow"], "deny": added["deny"]}


def registered(ctx):
    servers = _load(ctx, state_file(ctx)).get("mcpServers")
    return set(servers) if isinstance(servers, dict) else set()
