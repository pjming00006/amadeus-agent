#!/usr/bin/env python3
"""Context budget: how many tokens each kind of agent turn spends on fixed context before any work, against
budgets, with a dated snapshot for the nightly review (on the host; docs/architecture/context-budget.md).

  python3 scripts/context-budget.py [--no-live] [--check] [--out-dir DIR] [--no-write]

Items (ids in the snapshot):
- chat.full.<agent>: a full-profile chat turn of each installed agent (claude, codex, local), per part
- chat.lean.<agent>: a lean-profile chat turn of each agent whose profile is lean (local)
- host_instructions.full / host_instructions.lean: the host instructions alone (lib/prompts/agent-tasks.md, the
  core, or agent-tasks-lean.md, filled in); part of every chat item too
- host_tools: the host tool files the agent reads on demand (lib/prompts/host-tools/*.md), one part each; not
  loaded up front, so not in any chat item
- dev_job / review_job: a job turn's fixed repo context: AGENTS.md + lib/prompts/dev-job-rules.md or review-rules.md
- agents_md: AGENTS.md alone; memory_index: ~/agent-memory/MEMORY.md
- mcp.<server>: one MCP server's tool schemas (tools/list over 127.0.0.1)
The per-part measuring is scripts/prompt-size.py's (measure()); this adds the items, budgets
(scripts/context-budget.json), the week-over-week trend and the snapshot
(~/reports/context-budget/YYYY-MM-DD.json, the owner's local date). What only a CLI knows (Claude Code's system
prompt, skills list and built-in tools) is "not measured", never guessed. Metadata only: names and sizes, never
file contents. Exit 0, even on red; --check exits 1 when an item is red (CI-style use). Stdlib only.
"""

import argparse
import datetime
import fnmatch
import importlib.util
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("prompt_size", ROOT / "scripts/prompt-size.py")
ps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ps)  # puts host/lib on sys.path
import accounts  # noqa: E402
import agent_memory  # noqa: E402
import host_config  # noqa: E402
import prompt_profile  # noqa: E402

BUDGETS = ROOT / "scripts/context-budget.json"
MODELS = ROOT / "host/gateway/models.json"
AGENTS_MD = ROOT / "AGENTS.md"
JOB_RULES = {"dev_job": ROOT / "host/lib/prompts/dev-job-rules.md",
             "review_job": ROOT / "host/lib/prompts/review-rules.md"}
SNAPSHOT_VERSION = 1
TEXT = f"chars/{ps.TEXT_CHARS_PER_TOKEN:g}"
JSON_EST = f"chars/{ps.JSON_CHARS_PER_TOKEN:g}"
FIXED = "fixed estimate"
MIXED = "sum of parts"


def reports_dir():
    return pathlib.Path.home() / "reports/context-budget"


def item(id_, label, chars, tokens, estimator, note="", parts=None):
    out = {"id": id_, "label": label, "chars": chars, "tokens": tokens, "estimator": estimator,
           "measured": tokens is not None}
    if note:
        out["note"] = note
    if parts is not None:
        out["parts"] = parts
        out["partial"] = any(not p["measured"] for p in parts)
    return out


def file_item(id_, label, paths):
    chars = sum(len(pathlib.Path(p).read_text(encoding="utf-8", errors="replace")) for p in paths)
    return item(id_, label, chars, ps.tokens(chars), TEXT)


def part_estimator(part, chars, tokens):
    if tokens is None:
        return None
    if chars is None:
        return FIXED
    return JSON_EST if part.startswith("MCP tools") else TEXT


def chat_item(agent, profile, rows):
    """One chat item from prompt-size's rows; the total counts the measured parts only (partial: true otherwise)."""
    parts = [{"part": part, "chars": chars, "tokens": toks, "estimator": part_estimator(part, chars, toks),
              "measured": toks is not None, **({"note": note} if note else {})}
             for part, chars, toks, note in rows]
    chars = sum(p["chars"] or 0 for p in parts)
    tokens = sum(p["tokens"] or 0 for p in parts)
    return item(f"chat.{profile}.{agent}", f"Chat {profile} ({agent})", chars, tokens, MIXED, parts=parts)


def agents(home=None):
    """[(agent, installed)] for every provider in the repo: installed = its default account dir exists."""
    out = []
    for sh in sorted((ROOT / "host/providers").glob("*/provider.sh")):
        name = sh.parent.name
        d = accounts.config_dir(name, accounts.default(), home)
        out.append((name, d is not None and d.is_dir()))
    return out


def measure_all(settings, live=True, home=None, tool_chars=ps.tool_schema_chars):
    """Every item, measured on this host. tool_chars: server -> chars (memoized: each server is asked once)."""
    cache = {}

    def chars_of(server):
        name = server["name"]
        if name not in cache:
            try:
                cache[name] = tool_chars(server)
            except (OSError, ValueError, KeyError, TypeError) as e:
                cache[name] = e
        if isinstance(cache[name], Exception):
            raise cache[name]
        return cache[name]

    items, servers = [], {}
    for agent, installed in agents(home):
        if not installed:
            items.append(item(f"chat.full.{agent}", f"Chat full ({agent})", None, None, MIXED, note="not installed"))
            continue
        session = {}
        if ps.codex_based(agent):
            session = ps.session_parts(ps.newest_session(accounts.config_dir(agent, accounts.default(), home)))
        profiles = ["full"] + (["lean"] if prompt_profile.profile(agent, settings) == "lean" else [])
        for profile in profiles:
            rows = ps.measure(agent, profile, session, settings, live, tool_chars=chars_of, home=home)
            items.append(chat_item(agent, profile, rows))
        for s in ps.mcp_servers(agent, "full", settings):
            servers.setdefault(s["name"], s)
    for profile in prompt_profile.PROFILES:
        text = instructions_text(profile)
        items.append(item(f"host_instructions.{profile}", f"Host instructions {profile}", len(text),
                          ps.tokens(len(text)), TEXT))
    items.append(host_tools_item())
    items.append(file_item("dev_job", "Dev job fixed context", [AGENTS_MD, JOB_RULES["dev_job"]]))
    items.append(file_item("review_job", "Review job fixed context", [AGENTS_MD, JOB_RULES["review_job"]]))
    items.append(file_item("agents_md", "AGENTS.md", [AGENTS_MD]))
    index = agent_memory.memory_dir() / "MEMORY.md"
    items.append(file_item("memory_index", "Memory index", [index]) if index.is_file()
                 else item("memory_index", "Memory index", None, None, TEXT, note="no MEMORY.md"))
    for name in sorted(servers):
        label = f"MCP tools: {name}"
        if not live:
            items.append(item(f"mcp.{name}", label, None, None, JSON_EST, note="not measured (--no-live)"))
            continue
        try:
            chars = chars_of(servers[name])
            items.append(item(f"mcp.{name}", label, chars, ps.tokens(chars, json_like=True), JSON_EST))
        except (OSError, ValueError, KeyError, TypeError) as e:
            items.append(item(f"mcp.{name}", label, None, None, JSON_EST, note=f"not measured ({type(e).__name__})"))
    return items


def instructions_text(profile, agent="claude"):
    """The host instructions of a profile, filled in as the bridge does (the agent only picks the profile here)."""
    s = {f"{agent}_prompt_profile": profile}
    return prompt_profile.instructions(agent, host_config.owner_tz.installed(), "Sat 2026-12-05 14:00", "/srv/agent/home/files", s)


def host_tools_item(tools_dir=None):
    """The on-demand host tool files: one part each (read before a tool is used, never loaded up front)."""
    parts = [{"part": name, "chars": chars, "tokens": toks, "estimator": TEXT, "measured": True,
              "note": "on demand"} for name, chars, toks in ps.on_demand_rows(tools_dir)]
    out = item("host_tools", "Host tool files (on demand, not loaded)", sum(p["chars"] for p in parts),
               sum(p["tokens"] for p in parts), MIXED, note="read on demand; not in the chat totals", parts=parts)
    out["largest"] = max(parts, key=lambda p: p["tokens"])["part"] if parts else None
    return out


def static_lean(agent="local"):
    """Tokens of a lean chat turn's parts that come from repo files only (lean instructions + lean memory rules +
    Codex's built-in tools estimate): a floor the validate-time test keeps under the lean budget."""
    s = {f"{agent}_prompt_profile": "lean"}
    text = prompt_profile.instructions(agent, host_config.owner_tz.installed(), "Sat 2026-12-05 14:00", "/srv/agent/home/files", s)
    return ps.tokens(len(text)) + ps.tokens(len(agent_memory.memory_section(agent, "lean"))) + ps.CODEX_TOOLS_TOKENS


def load_budgets(path=BUDGETS, models=MODELS):
    """The budget file with each rule's effective green_max (capped by its model window)."""
    data = json.loads(pathlib.Path(path).read_text())
    aliases = json.loads(pathlib.Path(models).read_text())["aliases"]
    for rule in data["budgets"]:
        rule["effective_green_max"] = rule["green_max"]
        w = rule.get("window")
        if w:
            window = aliases[w["alias"]]["context_window"]
            rule["context_window"] = window
            rule["effective_green_max"] = min(rule["green_max"], int(window * w["max_share"]))
    return data


def rule_for(item_id, budgets):
    return next((r for r in budgets["budgets"] if fnmatch.fnmatchcase(item_id, r["items"])), None)


def status(tokens, rule):
    if rule is None:
        return "no budget"
    if tokens is None:
        return "not measured"
    if tokens <= rule["effective_green_max"]:
        return "green"
    if rule.get("yellow_max") is not None and tokens <= rule["yellow_max"]:
        return "yellow"
    return "red"


def evaluate(items, budgets):
    """Adds "status" and "budget" ({green_max, yellow_max}) to each item, in place."""
    for it in items:
        rule = rule_for(it["id"], budgets)
        it["status"] = status(it["tokens"], rule)
        if rule is not None:
            it["budget"] = {"green_max": rule["effective_green_max"], "yellow_max": rule.get("yellow_max")}
    return items


def snapshot_dates(out_dir):
    dates = []
    for f in pathlib.Path(out_dir).glob("*.json"):
        try:
            dates.append((datetime.date.fromisoformat(f.stem), f))
        except ValueError:
            continue
    return sorted(dates)


def baseline(out_dir, today):
    """(date, snapshot) of the earlier snapshot nearest 7 days before today (the older one on a tie), or None."""
    earlier = [(d, f) for d, f in snapshot_dates(out_dir) if d < today]
    if not earlier:
        return None
    d, f = min(earlier, key=lambda x: (abs((today - x[0]).days - 7), x[0]))
    try:
        return d, json.loads(f.read_text())
    except (OSError, ValueError):
        return None


def trend(items, base, growth_warn):
    """Adds previous_tokens, growth (share, 3 decimals) and grew (> growth_warn) to items found in base."""
    if base is None:
        return items
    previous = {i["id"]: i.get("tokens") for i in base[1].get("items", [])}
    for it in items:
        prev = previous.get(it["id"])
        if prev is None or it["tokens"] is None:
            continue
        it["previous_tokens"] = prev
        if prev > 0:
            it["growth"] = round((it["tokens"] - prev) / prev, 3)
            it["grew"] = it["growth"] > growth_warn
    return items


def build(items, budgets, today, base, tz_name, now=None):
    evaluate(items, budgets)
    trend(items, base, budgets["growth_warn"])
    now = now or datetime.datetime.now(datetime.timezone.utc)

    def ids(pred):
        return [i["id"] for i in items if pred(i)]

    def why(note):  # "not measured (HTTPError)" -> "HTTPError"
        return note[len("not measured ("):-1] if note.startswith("not measured (") else note or "not measured"

    not_measured = [f"{i['id']}: {why(i.get('note', ''))}" for i in items if not i["measured"]]
    not_measured += [f"{i['id']}: {p['part']}" for i in items for p in i.get("parts", []) if not p["measured"]]
    return {
        "version": SNAPSHOT_VERSION,
        "date": today.isoformat(),
        "timezone": tz_name,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "budgets_version": budgets["version"],
        "growth_warn": budgets["growth_warn"],
        "estimators": {TEXT: "text", JSON_EST: "JSON tool schemas", FIXED: "Codex built-in tools, not logged",
                       MIXED: "chat totals: the measured parts added up"},
        "baseline": {"date": base[0].isoformat(), "days": (today - base[0]).days} if base else None,
        "summary": {"red": ids(lambda i: i["status"] == "red"), "yellow": ids(lambda i: i["status"] == "yellow"),
                    "grew": ids(lambda i: i.get("grew")), "not_measured": not_measured},
        "items": items,
    }


def k(tokens):
    return f"{tokens / 1000:.1f}K"


def summary(snap, path=None):
    """Short plain text, bold label -> value lines (docs/STYLE.md: no tables)."""
    items = snap["items"]
    counts = {s: sum(1 for i in items if i["status"] == s) for s in ("red", "yellow", "green")}
    lines = [f"**Context budget {snap['date']}** → {counts['red']} red · {counts['yellow']} yellow · "
             f"{counts['green']} green"]
    if snap["baseline"]:
        b = snap["baseline"]
        lines.append(f"**Compared with** → {b['date']} ({b['days']} days earlier): "
                     f"{len(snap['summary']['grew'])} grew over {snap['growth_warn']:.0%}")
    else:
        lines.append("**Compared with** → no earlier snapshot")
    order = {"red": 0, "yellow": 1, "green": 2, "no budget": 3, "not measured": 4}
    for i in sorted(items, key=lambda i: order[i["status"]]):
        if not i["measured"]:
            continue
        value = f"{k(i['tokens'])} tokens · {i['status']}"
        if i.get("budget"):
            b = i["budget"]
            value += f" (green ≤{k(b['green_max'])}, red >{k(b['yellow_max'] or b['green_max'])})"
        if i.get("partial"):
            value += " · partial"
        if "growth" in i:
            value += f" · {i['growth']:+.0%} vs {k(i['previous_tokens'])}"
        lines.append(f"**{i['label']}** → {value}")
    missing = {}
    for entry in snap["summary"]["not_measured"]:
        id_, _, what = entry.partition(": ")
        missing.setdefault(id_, []).append(what)
    if missing:
        lines.append("**Not measured** → " + "; ".join(f"{i}: {', '.join(w)}" for i, w in missing.items()))
    if path:
        lines.append(f"**Snapshot** → {path}")
    return "\n".join(lines) + "\n"


def main(argv=None):
    a = argparse.ArgumentParser(description="Measure fixed context per turn kind against budgets")
    a.add_argument("--no-live", action="store_true", help="don't ask the MCP servers for their tools")
    a.add_argument("--check", action="store_true", help="exit 1 when an item is red")
    a.add_argument("--out-dir", type=pathlib.Path, help="default: ~/reports/context-budget")
    a.add_argument("--no-write", action="store_true", help="print only, no snapshot file")
    args = a.parse_args(argv)
    try:
        settings = host_config.settings()
    except (OSError, ValueError):
        settings = {}
    tz_name = host_config.owner_tz_name()
    today = datetime.datetime.now(host_config.zone(tz_name)).date()
    out_dir = args.out_dir or reports_dir()
    budgets = load_budgets()
    snap = build(measure_all(settings, not args.no_live), budgets, today, baseline(out_dir, today), tz_name)
    path = None
    if not args.no_write:
        path = out_dir / f"{today.isoformat()}.json"
        host_config.write_json(path, snap, indent=1)
    print(summary(snap, path), end="")
    return 1 if args.check and snap["summary"]["red"] else 0


if __name__ == "__main__":
    sys.exit(main())
