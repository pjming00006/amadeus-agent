#!/usr/bin/env python3
"""How big a chat turn's prompt is before any work, per part, for an agent's prompt profiles (on the host).

  python3 scripts/prompt-size.py [--agent local] [--codex-home DIR] [--no-live]

Prints one row per part with characters and estimated tokens, for the full and the lean profile
(lib/prompt_profile.py), and the totals. The parts a Codex-based agent (local, codex) sends:
- Codex base prompt: Codex's own instructions, from the newest session in CODEX_HOME (session_meta
  base_instructions); "unknown" before the first turn
- host instructions: lib/prompts/agent-tasks.md (the core) or agent-tasks-lean.md, filled in. The host tool files
  (lib/prompts/host-tools/*.md) are read on demand: listed after the total as "not loaded", not counted in it
- memory: lib/prompts/agent-memory.md + the MEMORY.md index, or agent-memory-lean.md (lib/agent_memory.py)
- skills list, permissions + environment context: from that newest session's messages (Codex writes them)
- Codex built-in tools (shell, apply_patch, update_plan, ...): a fixed estimate (Codex doesn't log them)
- global instructions file: the CLI's own CLAUDE.md / AGENTS.md in the account dir (shared INSTRUCTIONS.md)
- MCP tools, one row per server: the tool schemas each registered server lists (tools/list over 127.0.0.1,
  only its allowed tools); --no-live or a server that's down: "not measured"
Claude (not Codex-based): its own system prompt, skills list and built-in tools are "not measured"; its memory
index is MEMORY.md as the CLI loads it (native memory).
scripts/context-budget.py builds on this (budgets, snapshots, trend). Tokens are estimates: characters / 4 for text, / 3.2 for JSON schemas (no tokenizer on the host). Good enough to
compare parts and profiles; vLLM's own count can differ by ~10-20%. Reads files and local ports only; prints
sizes, never content. Stdlib only.
"""

import argparse
import json
import os
import pathlib
import sys
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
LIB = ROOT / "host/lib"
sys.path.insert(0, str(LIB))
import agent_memory  # noqa: E402
import host_config  # noqa: E402
import laptop_mcp_auth  # noqa: E402
import prompt_profile  # noqa: E402
from mcp_host import mcp_registry, mcp_sync  # noqa: E402

TEXT_CHARS_PER_TOKEN = 4.0
JSON_CHARS_PER_TOKEN = 3.2
CODEX_TOOLS_TOKENS = 2500  # Codex's built-in tool schemas (estimate)


def tokens(chars, json_like=False):
    return round(chars / (JSON_CHARS_PER_TOKEN if json_like else TEXT_CHARS_PER_TOKEN))


def newest_session(codex_home):
    sessions = sorted(pathlib.Path(codex_home).glob("sessions/*/*/*/rollout-*.jsonl"), key=lambda p: p.stat().st_mtime)
    return sessions[-1] if sessions else None


def session_parts(path):
    """{part: chars} from a Codex rollout: base prompt, skills list, permissions + environment context."""
    out = {}
    if not path:
        return out
    for line in path.read_text(errors="replace").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        p = d.get("payload") or {}
        if d.get("type") == "session_meta" and "base_instructions" in p:
            b = p["base_instructions"]
            out["codex_base"] = len(b.get("text", "") if isinstance(b, dict) else str(b))
        if d.get("type") == "response_item" and p.get("type") == "message" and p.get("role") in ("developer", "user"):
            for c in p.get("content", []):
                t = c.get("text", "")
                if t.lstrip().startswith("<skills_instructions>"):
                    out["skills"] = len(t)
                elif t.lstrip().startswith(("<permissions instructions>", "<environment_context>")):
                    out["context"] = out.get("context", 0) + len(t)
        if "codex_base" in out and d.get("type") == "turn_context":
            break  # the first turn's prompt is complete
    return out


def mcp_call(url, body, sid=None, timeout=10, *, auth=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if sid:
        headers.update({"Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-06-18"})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    for key, value in (auth or {}).items():
        req.add_unredirected_header(key, value)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw, sid = r.read().decode("utf-8", "replace"), r.headers.get("Mcp-Session-Id") or sid
    if raw.lstrip().startswith("{"):
        return json.loads(raw), sid
    for ln in raw.splitlines():
        if ln.startswith("data:"):
            return json.loads(ln[5:]), sid
    return None, sid


def tool_schema_chars(server):
    """Characters of the server's allowed tools as tools/list returns them (what the CLI turns into schemas)."""
    url = server["url"]
    auth = laptop_mcp_auth.client_headers(server)
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "prompt-size", "version": "1"}}}
    _, sid = mcp_call(url, init, auth=auth)
    try:
        mcp_call(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid, auth=auth)
    except (OSError, ValueError):
        pass
    res, _ = mcp_call(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid, auth=auth)
    tools = [t for t in res["result"]["tools"]
             if (not server["allow"] or t["name"] in server["allow"]) and t["name"] not in server["deny"]]
    return len(json.dumps(tools))


def mcp_servers(agent, profile, settings):
    """The servers mcp_sync would register for the agent's default account with this profile."""
    import accounts
    servers = mcp_sync.desired(mcp_registry.load(LIB.parent), agent, accounts.default())
    mod = mcp_sync.load_provider(agent, LIB.parent)
    if mod is not None and hasattr(mod, "chosen"):
        keep = mod.chosen(dict(settings, **{f"{agent}_prompt_profile": profile}), profile)
        if keep is not None:
            servers = [s for s in servers if s["name"] in keep]
    return servers


def codex_based(agent):
    """True when the agent's CLI is Codex (its account dir is a CODEX_HOME: codex, local)."""
    import accounts
    return (accounts.spec(agent) or {}).get("env") == "CODEX_HOME"


def instructions_file(agent, home=None):
    """The CLI's own global instructions file in the default account dir (Claude: CLAUDE.md, Codex: AGENTS.md),
    or None. On this host both link to the shared ~/agent-memory/INSTRUCTIONS.md (lib/shared-memory.sh)."""
    import accounts
    d = accounts.config_dir(agent, accounts.default(), home)
    if d is None:
        return None
    f = d / ("AGENTS.md" if codex_based(agent) else "CLAUDE.md")
    return f if f.is_file() else None


def measure(agent, profile, session, settings, live=True, tool_chars=tool_schema_chars, home=None):
    """[(part, chars or None, tokens or None, note)] for one profile. Codex-based agents (codex, local) get Codex's
    parts from the session file; other CLIs (claude) get "not measured" rows for what only the CLI knows."""
    s = dict(settings, **{f"{agent}_prompt_profile": profile})
    codex = codex_based(agent)
    rows = []

    def add(part, chars, json_like=False, note=""):
        rows.append((part, chars, None if chars is None else tokens(chars, json_like), note))

    if codex:
        add("Codex base prompt", session.get("codex_base"), note="" if "codex_base" in session else "no session yet")
    else:
        add("CLI system prompt", None, note="not measured")
    add("Host instructions", len(prompt_profile.instructions(agent, host_config.owner_tz.installed(), "Sat 2026-12-05 14:00",
                                                             "/srv/agent/home/files", s)))
    if agent_memory.native_memory(agent):
        index = agent_memory.memory_dir() / "MEMORY.md"
        add("Memory index (CLI's own)", len(index.read_text(errors="replace")) if index.is_file() else 0,
            note="loaded by the CLI")
    else:
        add("Memory rules + index", len(agent_memory.memory_section(agent, profile)))
    shared = instructions_file(agent, home)
    if shared is not None:
        add("Global instructions file", len(shared.read_text(errors="replace")))
    if codex:
        add("Skills list", session.get("skills"), note="" if "skills" in session else "no session yet")
        add("Permissions + environment", session.get("context"), note="" if "context" in session else "no session yet")
        rows.append(("Codex built-in tools", None, CODEX_TOOLS_TOKENS, "estimate"))
    else:
        add("Skills list", None, note="not measured")
        add("CLI built-in tools", None, note="not measured")
    for server in mcp_servers(agent, profile, settings):
        chars, note = None, "not measured (--no-live)"
        if live:
            try:
                chars, note = tool_chars(server), ""
            except (OSError, ValueError, KeyError, TypeError) as e:
                note = f"not measured ({type(e).__name__})"
        add(f"MCP tools: {server['name']}", chars, json_like=True, note=note)
    return rows


def on_demand_rows(tools_dir=None):
    """[(file name, chars, tokens)] of the host tool files the agent reads on demand (not loaded up front)."""
    found = prompt_profile.sections(tools_dir) if tools_dir else prompt_profile.sections()
    rows = []
    for name, path in found.items():
        chars = len(path.read_text(errors="replace"))
        rows.append((f"{name}.md", chars, tokens(chars)))
    return rows


def on_demand_table(rows):
    """The on-demand files as text lines: not loaded up front, so not in the totals above."""
    lines = ["Read on demand (not loaded up front, not in the total): lib/prompts/host-tools/"]
    for name, chars, toks in rows:
        lines.append(f"  {name:<26}{chars:>13,}{toks:>14,}  not loaded")
    lines.append(f"  {'All files':<26}{sum(r[1] for r in rows):>13,}{sum(r[2] for r in rows):>14,}")
    return "\n".join(lines) + "\n"


def table(agent, results):
    """results: {profile: rows} -> the text table (laptop/terminal output)."""
    profiles = list(results)
    parts = list(dict.fromkeys(r[0] for rows in results.values() for r in rows))
    lines = [f"Prompt before any work: agent {agent} (tokens are estimates)",
             f"{'Part':<28}" + "".join(f"{p + ' chars':>13}{p + ' tokens':>14}" for p in profiles) + "  Note"]
    totals = {p: [0, 0] for p in profiles}
    for part in parts:
        cells, notes = "", []
        for p in profiles:
            row = next((r for r in results[p] if r[0] == part), None)
            if row is None:
                cells += f"{'-':>13}{'-':>14}"
                continue
            _, chars, toks, note = row
            cells += f"{'' if chars is None else f'{chars:,}':>13}{'' if toks is None else f'{toks:,}':>14}"
            totals[p][0] += chars or 0
            totals[p][1] += toks or 0
            if note and note not in notes:
                notes.append(note)
        lines.append(f"{part:<28}{cells}  {'; '.join(notes)}")
    lines.append(f"{'Total':<28}" + "".join(f"{totals[p][0]:>13,}{totals[p][1]:>14,}" for p in profiles))
    return "\n".join(lines) + "\n"


def main(argv=None):
    a = argparse.ArgumentParser(description="Measure a chat turn's prompt size per part")
    a.add_argument("--agent", default="local")
    a.add_argument("--codex-home", help="default: the agent's default-account CODEX_HOME (~/.codex-local for local)")
    a.add_argument("--no-live", action="store_true", help="don't ask the MCP servers for their tools")
    args = a.parse_args(argv)
    import accounts
    try:
        settings = host_config.settings()
    except (OSError, ValueError):
        settings = {}
    home = args.codex_home or accounts.config_dir(args.agent, accounts.default(), pathlib.Path.home()) or \
        pathlib.Path(os.environ.get("CODEX_HOME", pathlib.Path.home() / ".codex"))
    session = session_parts(newest_session(home))
    results = {p: measure(args.agent, p, session, settings, not args.no_live) for p in prompt_profile.PROFILES}
    print(table(args.agent, results), end="")
    print(on_demand_table(on_demand_rows()), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
