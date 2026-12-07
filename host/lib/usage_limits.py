"""Telegram /usage: usage-limit status of every chat agent (runs inside the chat bridge).

Provider-neutral. Each provider can ship host/providers/<name>/usage.py defining

    NAME = "Claude"                      # display name (optional; default: provider name)
    def usage(fetch, config_dir, now) -> dict
    def usage(fetch, config_dir, now, tz) -> dict   # or this: tz = the owner's tzinfo (None: look it up)

  fetch(url, headers)  GET with a short timeout -> (HTTP status, parsed JSON or None);
                       raises OSError (URLError, timeout) when there's no answer at all
  config_dir           the account's CLI config dir (pathlib.Path, lib/accounts.py config_dir;
                       the agent user's home for a provider without accounts)
  now                  epoch seconds

and returning
    {"plan": "max" | None,
     "windows": [{"label": "5-hour" (or "window_seconds": 18000), "used_percent": 65.0,
                  "resets_at": epoch | None}, ...],
     "limited": True | absent,                       # the provider says the limit is reached
     "as_of": epoch, "as_of_label": "last Codex run" # data isn't live (a cached snapshot)
     "note": "..." | absent,                         # one extra line
     "logged_out": True | absent,                    # no login in that dir (work blocks are hidden)
     "error": "..." | None,
     "not_applicable": "<why>" | absent,               # no usage limits at all: "usage: not applicable (why)"
     "lines": ["Spend this month: $1.20", ...] | absent,
     "by_alias": {alias: [attributed usage lines]} | absent,
     "shared_lines": [coverage or shared usage lines] | absent}  # plain lines after the windows (e.g. pay-as-you-go
                                                         # spend); with lines, no windows is not worth a line

Reports query each credential binding once and render destinations in routing order. A model alias
can have its own attributed data. Shared lines are rendered once per binding.

A provider without usage.py shows "usage: not available". usage.py must never put
tokens, e-mail addresses or account IDs in what it returns, and must not refresh
OAuth tokens (that could log the CLI out). Providers are queried in parallel and one
failing never hides another. Stdlib only, nothing is logged.
"""

import concurrent.futures
import inspect
import json
import pathlib
import time
import types
import urllib.error
import urllib.request
from collections import OrderedDict
from datetime import datetime

import accounts  # same directory
import job_routes
from host_config import zone  # noqa: F401  (same directory; one time-zone rule for the bridge, files and /usage)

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


def query(name, mod, config_dir, now, fetcher, tz=None):
    if mod is None or not hasattr(mod, "usage"):
        return None
    try:
        wants_tz = "tz" in inspect.signature(mod.usage).parameters
        result = mod.usage(fetcher, config_dir, now, tz=tz) if wants_tz else mod.usage(fetcher, config_dir, now)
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


def window_line(window, reset):
    label = window.get("label") or window_label(window.get("window_seconds") or 0)
    line = f"{label}: {percent(float(window.get('used_percent') or 0))}% used"
    if window.get("resets_at"):
        line += f", resets {reset(float(window['resets_at']))}"
    return line


def block(name, display, result, now, tz, current, fallbacks, account=None, is_current=True):
    """is_current: this block's account is the one the chat uses (its own, or the fallback's)."""
    tags = []
    if result and result.get("plan"):
        tags.append(f"{result['plan']} plan")
    if name == current and is_current:
        tags.append("current chat agent")
    if name in fallbacks and is_current:
        tags.append("usage-limit fallback")
    title = f"{display} · {account}" if account else display
    lines = [f"{title} ({', '.join(tags)})" if tags else title]
    if result is None:
        lines.append("usage: not available")
        return lines
    if result.get("not_applicable"):
        lines.append(f"usage: not applicable ({result['not_applicable']})")
        return lines
    if result.get("error"):
        lines.append(f"{name}: {result['error']}")
        return lines
    if result.get("limited"):
        lines.append("limit reached")
    for w in result.get("windows") or []:
        lines.append(window_line(w, lambda ts: when(ts, now, tz)))
    if not result.get("windows") and not result.get("lines"):
        lines.append("no usage windows reported")
    if result.get("as_of"):
        lines.append(f"as of {result.get('as_of_label') or 'last check'} {stamp(float(result['as_of']), now, tz)}")
    lines += [str(line) for line in result.get("lines") or []]
    if result.get("note"):
        lines.append(result["note"])
    return lines


def targets(name, home, root):
    """[(account or None, config dir)] to query for one provider: personal always, work if its dir exists."""
    if not accounts.spec(name, root):
        return [(None, home)]
    out = []
    for acct in accounts.ACCOUNTS:
        d = accounts.config_dir(name, acct, home, root)
        if acct == accounts.DEFAULT or d.is_dir():
            out.append((acct, d))
    return out


def chat_report(chat, agents, fallbacks, tz_name, default):
    """Report usage for this conversation's resolved destination."""
    from chat import chat_selection

    agent = chat_selection.chat_agent(chat, default)
    return report(agents, current=agent, current_account=chat_selection.chat_account(chat, default),
                  current_model=chat_selection.chat_model(chat, agent), fallbacks=fallbacks, tz_name=tz_name)


def report(providers, current=None, fallbacks=(), tz_name="UTC", home=None, now=None,
           fetcher=fetch, root=RA_ROOT, current_account=None, current_model=None):
    """The /usage reply. providers: names (chat agents) in display order. current /
    current_account: the asking chat's agent and account (the fallback would use the same
    account where it has one)."""
    now = time.time() if now is None else now
    home = pathlib.Path.home() if home is None else home
    current_account = current_account or accounts.DEFAULT

    tz = zone(tz_name)
    mods = {name: load_for_report(name, root) for name in providers}
    results = {}
    jobs = [(name, acct, d) for name in providers for acct, d in targets(name, home, root)]
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(len(jobs), 1))
    try:
        futures = {(name, acct): pool.submit(query, name, mods[name], d, now, fetcher, tz) for name, acct, d in jobs}
        deadline = time.monotonic() + OVERALL_TIMEOUT
        for key, fut in futures.items():
            try:
                results[key] = fut.result(timeout=max(deadline - time.monotonic(), 0.1))
            except concurrent.futures.TimeoutError:
                results[key] = {"error": "usage check timed out"}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    shown = [(name, acct) for name, acct, _ in jobs
             if acct in (None, accounts.DEFAULT) or not (results[(name, acct)] or {}).get("logged_out")]
    by_binding = {(agent, acct or accounts.DEFAULT): results[(agent, acct)] for agent, acct in shown}
    chain = job_routes.ui_chain()
    entries = [d for d in job_routes.ui_destinations(providers, root)
               if (d.agent, d.binding) in by_binding or d.ref.id in (chain or ())]
    return destination_report(entries, chain, by_binding, current, current_account,
                              current_model, fallbacks, now, tz, root)


def alias_lines(result, alias):
    """Attribution first. Legacy aggregate lines are shared only when there's no breakdown."""
    by_alias = result.get("by_alias")
    shared = result.get("shared_lines", result.get("lines", []) if by_alias is None else [])
    return (by_alias or {}).get(alias), shared


def destination_report(entries, chain, results, current, account, alias, fallbacks, now, tz, root=RA_ROOT,
                       scoped=False):
    """Render live results in private chats and full cache snapshots in authorized groups."""
    from chat import chat_selection

    model = alias or chat_selection.default_model(current, root)
    active = job_routes.destination(current, account, model, root)
    out = ["📊 Usage"]
    if chain == []:
        out.append("Global chain: empty")
    shared = set()
    for dest, rank in job_routes.ordered(entries, chain):
        key = dest.agent, dest.binding
        marks = []
        if dest.agent in fallbacks and dest.binding == accounts.pick(dest.agent, account, root) and (
            not dest.alias or dest.alias == chat_selection.default_model(dest.agent, root)
        ):
            marks.append("usage-limit fallback")
        if scoped:
            snapshot = results.get(key)
            result = snapshot[0] if snapshot else None
        else:
            result = results.get(key)
        if not scoped and result and result.get("plan"):
            marks.append(f"{result['plan']} plan")
        marker = "▶ " if dest.ref == active.ref else ""
        title = marker + job_routes.display_order(rank, chain) + dest.label
        out.append(title + (f" ({', '.join(marks)})" if marks else ""))
        if scoped and key not in results:
            out.append("Usage: private chat")
            continue
        details = None
        if dest.alias and result:
            attributed, shared_lines = alias_lines(result, dest.alias)
            details = attributed or ["Usage: no separate data"]
            if key not in shared:
                shared.add(key)
                if shared_lines:
                    details = [*details, "Shared: " + " · ".join(shared_lines)]
                elif result.get("error"):
                    details = [result["error"]]
        if scoped:
            details = account_lines(snapshot, now, tz, detailed=True, extra_lines=details)
        elif details is None:
            details = block(dest.agent, dest.label, result, now, tz, None, ())[1:]
        out.append(" · ".join(details))
    if fallbacks and not scoped:
        out.append(f"Chat fallback: {', '.join(fallbacks)}")
    return "\n".join(out)


def load_for_report(name, root):
    try:
        return load_provider(name, root)
    except Exception as e:  # noqa: BLE001
        return types.SimpleNamespace(usage=lambda *a, _e=e: {"error": f"usage.py failed ({describe_error(_e)})"})


def live_limit(agent, account, root=RA_ROOT):
    """Only an explicit current quota refusal can rule out a candidate before dispatch."""
    directory = accounts.config_dir(agent, account, root=root)
    result = query(agent, load_for_report(agent, root), directory, time.time(), fetch) if directory else None
    return bool(result and not result.get("as_of") and not result.get("error") and result.get("limited") is True)


class AccountCache:
    """Quota snapshots for group cards, owned by the bridge's group-card worker."""

    FRESH = 300
    RETRY = 60
    MAX_AGE = 86400
    MAX_ACCOUNTS = 16

    def __init__(self, root=RA_ROOT, home=None, fetcher=fetch):
        self.root, self.home, self.fetcher = root, home or pathlib.Path.home(), fetcher
        self.entries = OrderedDict()

    def get(self, agent, account, now, tz=None):
        key = agent, account
        entry = self.entries.pop(key, None)
        if entry is None or now >= entry[0]:
            _, previous, observed, _ = entry or (0, None, 0, False)
            directory = accounts.config_dir(agent, account, self.home, self.root) or self.home
            result = query(agent, load_for_report(agent, self.root), directory, now, self.fetcher, tz)
            failed = bool(result and result.get("error"))
            if result and not failed:
                source_at = min(float(result.get("as_of") or now), now)
                if source_at >= observed:
                    previous, observed = result, source_at
                else:
                    failed = True
            elif not failed or result.get("logged_out"):
                previous, observed = None, 0
            entry = now + (self.RETRY if failed else self.FRESH), previous, observed, failed
        _, result, observed, failed = entry
        if now - observed > self.MAX_AGE:
            result, observed = None, 0
            entry = entry[0], result, observed, failed
        self.entries[key] = entry
        if len(self.entries) > self.MAX_ACCOUNTS:
            self.entries.popitem(last=False)
        return result, observed, failed


def account_lines(snapshot, now, tz, detailed=False, alias=None, extra_lines=None):
    """Cached windows for one account, with a coarse countdown for future resets."""
    result, observed, failed = snapshot
    if not result:
        return ["Usage: unavailable"]
    if result.get("not_applicable"):
        return ["Usage: not applicable"] + ([result["not_applicable"].capitalize() + "."] if detailed else [])
    windows = result.get("windows") or []
    stale = (failed or bool(result.get("as_of")) or now - observed >= AccountCache.FRESH
             or any(w.get("resets_at") and float(w["resets_at"]) <= now for w in windows))

    def local(ts):
        dt = datetime.fromtimestamp(ts, tz)
        return f"{dt:%a %b} {dt.day} {dt:%H:%M %Z}"

    def reset(ts):
        absolute = local(ts)
        delta = ts - now
        if delta <= 0:
            return absolute
        if delta < 900:
            return f"{absolute} (in under 15 min)"
        # Round to the nearest quarter hour, or hour for resets a day or more
        # away. The card's digest coalesces updates within each bucket.
        step = 900 if delta < 86400 else 3600
        days, rest = divmod(int((delta + step / 2) // step) * step, 86400)
        hours, mins = divmod(rest // 60, 60)
        parts = [f"{value} {unit}" for value, unit in ((days, "d"), (hours, "h"), (mins, "min")) if value]
        return f"{absolute} (in about {' '.join(parts)})"

    lines = [f"Usage: {'stale' if stale else 'cached'} · {local(observed)}"]
    if detailed and result.get("plan"):
        lines.append(f"Plan: {result['plan']}")
    if detailed and result.get("limited"):
        lines.append("Limit reached at last check" if stale else "Limit reached")
    lines.extend(window_line(w, reset) for w in windows[:12 if detailed else 4])
    if extra_lines is not None:
        extra = extra_lines
    elif alias:
        attributed, shared = alias_lines(result, alias)
        extra = attributed or (["Shared: " + " · ".join(shared)] if shared else [])
    else:
        extra = [str(line) for line in result.get("lines") or []]
    lines.extend(extra if detailed else extra[:1])
    if not windows and not extra:
        lines.append("No usage windows reported.")
    return lines
