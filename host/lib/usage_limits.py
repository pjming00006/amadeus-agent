"""Telegram /usage: usage-limit status of every chat agent (runs inside the chat bridge).

Provider-neutral. Each provider can ship host/providers/<name>/usage.py defining

    NAME = "Claude"                      # display name (optional; default: provider name)
    def usage(fetch, home, now) -> dict

  fetch(url, headers)  GET with a short timeout -> (HTTP status, parsed JSON or None);
                       raises OSError (URLError, timeout) when there's no answer at all
  home                 the agent user's home (pathlib.Path)
  now                  epoch seconds

and returning
    {"plan": "max" | None,
     "windows": [{"label": "5-hour" (or "window_seconds": 18000), "used_percent": 65.0,
                  "resets_at": epoch | None}, ...],
     "limited": True | absent,                       # the provider says the limit is reached
     "as_of": epoch, "as_of_label": "last Codex run" # data isn't live (a cached snapshot)
     "note": "..." | absent,                         # one extra line
     "error": "..." | None}

A provider without usage.py shows "usage: not available". usage.py must never put
tokens, e-mail addresses or account IDs in what it returns, and must not refresh
OAuth tokens (that could log the CLI out). Providers are queried in parallel and one
failing never hides another. Stdlib only, nothing is logged.
"""

import concurrent.futures
import json
import pathlib
import time
import types
import urllib.error
import urllib.request
from datetime import datetime

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
TIMEOUT = 10          # seconds per HTTP request
OVERALL_TIMEOUT = 15  # seconds for the whole report


def fetch(url, headers, timeout=TIMEOUT):
    """GET url -> (status, JSON or None). Error bodies are never read (they could echo
    account details); only the status code is kept."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, None


def load_provider(name, root=RA_ROOT):
    """providers/<name>/usage.py as a module, or None. exec'd from source so nothing
    (no __pycache__) is written next to the deployed code."""
    path = root / "providers" / name / "usage.py"
    if not path.is_file():
        return None
    mod = types.ModuleType(f"ra_usage_{name}")
    mod.__file__ = str(path)
    exec(compile(path.read_text(), str(path), "exec"), mod.__dict__)  # noqa: S102 (our own code)
    return mod


def query(name, mod, home, now, fetcher):
    if mod is None or not hasattr(mod, "usage"):
        return None
    try:
        result = mod.usage(fetcher, home, now)
        return result if isinstance(result, dict) else {"error": "usage: unexpected result"}
    except OSError as e:  # URLError, socket timeout: no answer at all
        return {"error": f"usage request failed ({describe_error(getattr(e, 'reason', None) or e)})"}
    except Exception as e:  # noqa: BLE001  a provider bug must not break /usage
        return {"error": f"usage check failed ({describe_error(e)})"}


def describe_error(e):
    """Short, secret-free description: the exception type, or the timeout/socket reason."""
    if isinstance(e, str):
        return e[:80]
    if isinstance(e, OSError) and "timed out" in str(e):
        return "timed out"
    return type(e).__name__


# --- Formatting ------------------------------------------------------------------

def zone(tz_name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001
        from datetime import timezone
        return timezone.utc


def window_label(seconds):
    s = int(seconds)
    if s and s % 86400 == 0:
        return f"{s // 86400}-day"
    if s and s % 3600 == 0:
        return f"{s // 3600}-hour"
    return f"{max(s // 60, 1)}-min"


def relative(seconds):
    m = int(seconds // 60)
    if m < 60:
        return f"{m}m"
    if m < 24 * 60:
        return f"{m // 60}h {m % 60}m"
    d, h = m // 1440, m % 1440 // 60
    return f"{d}d" if d >= 7 or not h else f"{d}d {h}h"


def clock(dt):
    return f"{dt.hour % 12 or 12}:{dt:%M %p}"


def when(ts, now, tz):
    """'8:29 PM (in 2h 10m)', 'Tue Dec 1 12:59 PM (in 5d 3h)' or 'Dec 24 (in 29d)'."""
    dt, today = datetime.fromtimestamp(ts, tz), datetime.fromtimestamp(now, tz)
    delta = ts - now
    if delta <= 60:
        return "now"
    if dt.date() == today.date():
        text = clock(dt)
    elif delta < 7 * 86400:
        text = f"{dt:%a %b} {dt.day} {clock(dt)}"
    else:
        text = f"{dt:%b} {dt.day}"
    return f"{text} (in {relative(delta)})"


def stamp(ts, now, tz):
    """A past moment: '3:12 PM' today, else 'Mon Nov 23 3:12 PM'."""
    dt, today = datetime.fromtimestamp(ts, tz), datetime.fromtimestamp(now, tz)
    return clock(dt) if dt.date() == today.date() else f"{dt:%a %b} {dt.day} {clock(dt)}"


def percent(p):
    return f"{p:.1f}".rstrip("0").rstrip(".") if 0 < p < 1 else f"{p:.0f}"


def block(name, display, result, now, tz, current, fallbacks):
    tags = []
    if result and result.get("plan"):
        tags.append(f"{result['plan']} plan")
    if name == current:
        tags.append("current chat agent")
    if name in fallbacks:
        tags.append("usage-limit fallback")
    lines = [f"{display} ({', '.join(tags)})" if tags else display]
    if result is None:
        lines.append("usage: not available")
        return lines
    if result.get("error"):
        lines.append(f"{name}: {result['error']}")
        return lines
    if result.get("limited"):
        lines.append("limit reached")
    for w in result.get("windows") or []:
        label = w.get("label") or window_label(w.get("window_seconds") or 0)
        line = f"{label}: {percent(float(w.get('used_percent') or 0))}% used"
        if w.get("resets_at"):
            line += f", resets {when(float(w['resets_at']), now, tz)}"
        lines.append(line)
    if not result.get("windows"):
        lines.append("no usage windows reported")
    if result.get("as_of"):
        lines.append(f"as of {result.get('as_of_label') or 'last check'} {stamp(float(result['as_of']), now, tz)}")
    if result.get("note"):
        lines.append(result["note"])
    return lines


def report(providers, current=None, fallbacks=(), tz_name="UTC", home=None, now=None,
           fetcher=fetch, root=RA_ROOT):
    """The /usage reply. providers: names (chat agents) in display order."""
    now = time.time() if now is None else now
    home = pathlib.Path.home() if home is None else home
    tz = zone(tz_name)
    mods, results = {}, {}
    for name in providers:
        try:
            mods[name] = load_provider(name, root)
        except Exception as e:  # noqa: BLE001
            mods[name] = types.SimpleNamespace(usage=lambda *a, _e=e: {"error": f"usage.py failed ({describe_error(_e)})"})
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(len(providers), 1))
    try:
        futures = {name: pool.submit(query, name, mods[name], home, now, fetcher) for name in providers}
        deadline = time.monotonic() + OVERALL_TIMEOUT
        for name, fut in futures.items():
            try:
                results[name] = fut.result(timeout=max(deadline - time.monotonic(), 0.1))
            except concurrent.futures.TimeoutError:
                results[name] = {"error": "usage check timed out"}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    out = []
    for name in providers:
        display = getattr(mods[name], "NAME", None) or name.capitalize()
        out += block(name, display, results[name], now, tz, current, fallbacks)
        out.append("")
    extra = [a for a in fallbacks if a != current]
    if extra:
        out.append(f"Usage-limit fallback (chat_fallback): {', '.join(extra)}")
    out.append("Switch with /new <agent>.")
    return "\n".join(out).strip()
