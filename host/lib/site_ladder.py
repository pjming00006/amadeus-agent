"""The web ladder's per-site memory (docs/architecture/laptop-browser.md, "Fallback ladder"; the agents' rule is
host/skills/web-ladder/SKILL.md): which level last worked for a site, so the next task starts there.

Levels, cheapest and safest first (LEVELS):
  fetch    an API, an MCP server or plain web fetch
  browser  the host's headless browser (the browser MCP server)
  fullbrowser  full Chrome headed on a virtual display, on the host (the browser retries a blocked page there itself)
  home     the browser through the owner's home line (it retries a page blocked in both there itself)
  laptop   the owner's laptop agent Chrome (the laptop-browser MCP server)
  owner    nothing automatic worked: the owner does it (CAPTCHA, login, a block on every level)
One attempt per level. A result moves the site's start level: "ok" at a level starts there next time; "blocked"
at the start level (or below it) starts one level higher. A record older than STALE_DAYS is forgotten (sites
change their bot checks), so the site starts from "fetch" again. "offline" (the Mac asleep) changes nothing.

Metadata only: a site's host name, levels, results and dates; never URLs, page text or what was searched.
Stored as the agent user in STATE (~/.local/state/remote-agent/site-ladder.json), at most MAX_SITES sites.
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
LEVELS = ("fetch", "browser", "fullbrowser", "home", "laptop", "owner")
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


def load(path=None):
    try:
        data = json.loads(pathlib.Path(path or STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"v": 1, "sites": {}}
    sites = data.get("sites") if isinstance(data, dict) else None
    return {"v": 1, "sites": {k: v for k, v in sites.items() if isinstance(v, dict) and DOMAIN.fullmatch(k)}
            if isinstance(sites, dict) else {}}


def fresh(entry, now):
    return isinstance(entry.get("updated"), (int, float)) and now - entry["updated"] < STALE_DAYS * 86400


def start(domain, path=None, now=None):
    """(level to start at, the site's record or None)."""
    now = time.time() if now is None else now
    entry = load(path)["sites"].get(site(domain))
    if not entry or not fresh(entry, now) or entry.get("start") not in LEVELS:
        return "fetch", None
    return entry["start"], entry


def record(domain, level, result, path=None, now=None):
    """Note one attempt's result; returns the site's new start level."""
    if level not in LEVELS[:-1]:
        raise ValueError(f"level must be one of {', '.join(LEVELS[:-1])}")
    if result not in RESULTS:
        raise ValueError(f"result must be one of {', '.join(RESULTS)}")
    now = time.time() if now is None else now
    key = site(domain)
    data = load(path)
    entry = data["sites"].get(key)
    if not entry or not fresh(entry, now):
        entry = {"start": "fetch", "levels": {}}
    entry.setdefault("levels", {})[level] = {"result": result, "at": int(now)}
    cur = entry.get("start") if entry.get("start") in LEVELS else "fetch"
    if result == "ok":
        entry["start"] = level
    elif result in ("blocked", "failed") and LEVELS.index(level) >= LEVELS.index(cur):
        entry["start"] = LEVELS[LEVELS.index(level) + 1]
    entry["updated"] = int(now)
    data["sites"][key] = entry
    data["sites"] = dict(sorted(data["sites"].items(), key=lambda kv: kv[1].get("updated", 0))[-MAX_SITES:])
    host_config.write_json(pathlib.Path(path or STATE), data)
    return entry["start"]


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
    why = "; ".join(f"{k} {r} {datetime.date.fromtimestamp(at).isoformat()}" for at, k, r in seen[:4])
    return f"{domain}: start at {level}" + (f" ({why})" if why else "")
