"""The web ladder's per-site memory (docs/architecture/laptop-browser.md, "Fallback ladder"; the agents' rule is
host/skills/web-ladder/SKILL.md): which level last worked for a site, so the next task starts there.

Levels, cheapest and safest first (LEVELS):
  fetch    an API, an MCP server or plain web fetch
  browser  the host's headless browser (the browser MCP server)
  fullbrowser  full Chrome headed on a virtual display, on the host (the browser retries a blocked page there itself)
  home     the browser through the owner's home line (it retries a page blocked in both there itself)
  laptop   the owner's laptop agent Chrome (the laptop-browser MCP server)
  owner    nothing automatic worked: the owner does it (CAPTCHA, login, a block on every level)
A host success selects that level. A block can advance the starting level up to "home".
Only laptop-browser records laptop outcomes. Records expire after STALE_DAYS.

Metadata only: a site's host name, levels, fixed outcomes and dates. The agent owns STATE and systemd
gives the laptop-browser service write access to LAPTOP_STATE. Each store keeps at most MAX_SITES sites.
The CLI is host/bin/site-ladder.
"""

import datetime
import json
import pathlib
import re
import time
import urllib.parse

import host_config

STATE = pathlib.Path.home() / ".local/state/remote-agent/site-ladder.json"
LAPTOP_FILE = "site-ladder.json"
LAPTOP_STATE = pathlib.Path("/var/lib/ra-mcp/laptop-browser") / LAPTOP_FILE
LEVELS = ("fetch", "browser", "fullbrowser", "home", "laptop", "owner")
HOST_LEVELS = LEVELS[:LEVELS.index("laptop")]
LAPTOP_RESULTS = ("ok", "blocked")
RESULTS = ("ok", "blocked", "offline", "failed")
STALE_DAYS = 60
MAX_SITES = 500
DOMAIN = re.compile(r"(?=.{1,100}$)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")


def site(text):
    """The site key for a domain or URL: lower case, no www., no port; ValueError if it isn't a host name."""
    text = str(text or "").strip().lower()
    host = urllib.parse.urlsplit(text).hostname if "://" in text else text.split("/", 1)[0].split(":", 1)[0]
    host = (host or "").rstrip(".")
    host = host[4:] if host.startswith("www.") else host
    if not DOMAIN.fullmatch(host):
        raise ValueError(f"{text[:100]!r} isn't a site's host name (like zocdoc.com)")
    return host


def load(path=None, *, laptop=False):
    try:
        data = json.loads(pathlib.Path(path or (LAPTOP_STATE if laptop else STATE)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    sites = data.get("sites") if isinstance(data, dict) else None
    clean = {}
    for key, entry in (sites.items() if isinstance(sites, dict) else ()):
        if not DOMAIN.fullmatch(key) or not isinstance(entry, dict):
            continue
        updated = entry.get("updated")
        if not valid_time(updated):
            continue
        if laptop:
            if entry.get("result") in LAPTOP_RESULTS:
                clean[key] = {"result": entry["result"], "updated": updated}
        else:
            levels = entry.get("levels")
            levels = {k: {"result": v["result"], "at": v["at"]} for k, v in
                      (levels.items() if isinstance(levels, dict) else ()) if k in HOST_LEVELS
                      and isinstance(v, dict) and v.get("result") in RESULTS and valid_time(v.get("at"))}
            last_ok = entry.get("last_ok")
            if not valid_time(last_ok):
                last_ok = max((v["at"] for v in levels.values() if v["result"] == "ok"), default=0)
            clean[key] = {"updated": updated, "last_ok": last_ok, "levels": levels,
                          "start": entry["start"] if entry.get("start") in HOST_LEVELS else HOST_LEVELS[-1]}
    return {"v": 1, "sites": clean}


def valid_time(value):
    return type(value) is int and 0 <= value <= 253402214399  # valid UTC date through year 9999


def fresh(entry, now):
    return entry and 0 <= now - entry["updated"] < STALE_DAYS * 86400


def start(domain, path=None, now=None, *, states=None):
    """(level to start at, the site's record or None), combining host and trusted laptop results."""
    now = time.time() if now is None else now
    key = site(domain)
    host, laptop = states if states is not None else (load(path)["sites"], load(laptop=True)["sites"])
    entry = host.get(key)
    if not fresh(entry, now):
        entry = None
    laptop_entry = laptop.get(key)
    if fresh(laptop_entry, now):
        at = laptop_entry["updated"]
        levels = dict(entry["levels"]) if entry else {}
        levels["laptop"] = {"result": laptop_entry["result"], "at": at}
        # A more recent host success means this site can use a lower level again.
        if not entry or entry["last_ok"] <= at:
            level = "laptop" if laptop_entry["result"] == "ok" else "owner"
            return level, {"start": level, "levels": levels}
        return entry["start"], {**entry, "levels": levels}
    return (entry["start"], entry) if entry else ("fetch", None)


def write_sites(path, data, *, mode=None):
    data["sites"] = dict(sorted(data["sites"].items(), key=lambda kv: kv[1]["updated"])[-MAX_SITES:])
    host_config.write_json(pathlib.Path(path), data, mode=mode)


def record(domain, level, result, path=None, now=None):
    """Note a host attempt. The agent-owned file can only select host levels."""
    if level not in HOST_LEVELS:
        raise ValueError(f"level must be one of {', '.join(HOST_LEVELS)}")
    if result not in RESULTS:
        raise ValueError(f"result must be one of {', '.join(RESULTS)}")
    now = time.time() if now is None else now
    key = site(domain)
    data = load(path)
    entry = data["sites"].get(key)
    if not fresh(entry, now):
        entry = {"start": "fetch", "levels": {}}
    entry["levels"][level] = {"result": result, "at": int(now)}
    if result == "ok":
        entry["start"] = level
        entry["last_ok"] = int(now)
    elif result in ("blocked", "failed") and HOST_LEVELS.index(level) >= HOST_LEVELS.index(entry["start"]):
        entry["start"] = HOST_LEVELS[min(HOST_LEVELS.index(level) + 1, len(HOST_LEVELS) - 1)]
    entry["updated"] = int(now)
    data["sites"][key] = entry
    write_sites(path or STATE, data)
    return entry["start"]


def record_laptop(domain, result, state_dir, now=None):
    """Called under the laptop service's lock. Its state directory grants write access to that user."""
    if result not in LAPTOP_RESULTS:
        raise ValueError("A laptop result must be ok or blocked.")
    path = pathlib.Path(state_dir) / LAPTOP_FILE
    data = load(path, laptop=True)
    data["sites"][site(domain)] = {"result": result, "updated": int(time.time() if now is None else now)}
    write_sites(path, data, mode=0o644)


def forget(domain, path=None):
    data = load(path)
    gone = data["sites"].pop(site(domain), None) is not None
    if gone:
        host_config.write_json(pathlib.Path(path or STATE), data)
    return gone


def describe(domain, entry, level):
    """One line: where to start and why."""
    if not entry:
        return f"{domain}: start at fetch (no record in the last {STALE_DAYS} days)"
    seen = sorted(((v.get("at", 0), k, v.get("result")) for k, v in (entry.get("levels") or {}).items()
                   if isinstance(v, dict)), reverse=True)
    when = datetime.timezone.utc
    why = "; ".join(f"{k} {r} {datetime.datetime.fromtimestamp(at, when).date().isoformat()}"
                    for at, k, r in seen[:4])
    return f"{domain}: start at {level}" + (f" ({why})" if why else "")
