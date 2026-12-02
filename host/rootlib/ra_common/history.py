"""Read-only approval history from a root tool's audit log (ra-email --history, ra-drive --history,
ra-app --history): the newest requests, one line each, with what became of them after the owner's tap.

The log stays root-only; the agent sees only what a tool prints from it through sudo. Each tool folds its own
events into entries (fold() with its own step function) and chooses the fields; this module reads the log,
keeps the outcome rules and prints. Printed values are display-safe single lines (text.one_line); tools never
pass bodies, tokens, keys or full hashes.
"""

import datetime
import json
import os
import zoneinfo

from ra_common import Refused, files
from ra_common.text import one_line
from ra_common.trace import TRACE_TZ

READ_LIMIT = 8 * 1024 * 1024  # only the log's newest bytes are read (older requests drop out of the history)
DEFAULT_COUNT = 20
MAX_COUNT = 200


def read_events(p, limit=READ_LIMIT):
    """The JSON-line events in the root-only log p, oldest first: its last `limit` bytes, unreadable lines
    skipped. [] when there is no log yet."""
    if not os.path.lexists(p):
        return []
    files.check_private(p, "file")
    with open(p, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size > limit:
            f.seek(size - limit)
            f.readline()  # a partial line
        data = f.read()
    out = []
    for line in data.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and isinstance(ev.get("event"), str):
            out.append(ev)
    return out


def local(t):
    """An aware datetime or a Unix time in the owner's zone (TRACE_TZ): "YYYY-MM-DD HH:MM PST"."""
    if isinstance(t, (int, float)):
        t = datetime.datetime.fromtimestamp(t, datetime.timezone.utc)
    return t.astimezone(zoneinfo.ZoneInfo(TRACE_TZ)).strftime("%Y-%m-%d %H:%M %Z")


def when(ev):
    """The event's time in the owner's zone, "YYYY-MM-DD HH:MM PST" ("" if it has none)."""
    try:
        t = datetime.datetime.fromisoformat(str(ev.get("time")))
    except ValueError:
        return ""
    if t.tzinfo is None:
        t = t.astimezone()
    return local(t)


def count(arg, default=DEFAULT_COUNT):
    """--history [N]: N as an int in 1..MAX_COUNT."""
    if arg is None:
        return default
    try:
        n = int(arg)
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= MAX_COUNT:
        raise Refused(f"--history takes a number from 1 to {MAX_COUNT}")
    return n


class Entry:
    """One request: its id, outcome ("pending" until an event settles it), when it was made and decided, and
    the tool's fields (label -> value, shown in the tool's order)."""

    def __init__(self, eid, ev):
        self.id, self.outcome, self.final = eid, "pending", False
        self.proposed, self.decided = "", ""
        self.fields = {}
        self.first = when(ev)

    def set(self, label, value, limit=200):
        """A field, as a display-safe line; empty values are left out."""
        if isinstance(value, (list, tuple)):
            value = ", ".join(str(v) for v in value if v not in (None, ""))
        if value not in (None, ""):
            self.fields[label] = one_line(value, limit)

    def settle(self, outcome, ev, final=True):
        """The request's outcome after `ev`. A final one (sent, discarded, expired, failed...) sticks: a later
        refused tap or a replay doesn't change it."""
        if self.final:
            return
        self.outcome, self.final = outcome, final
        self.decided = self.decided or when(ev)


def fold(events, key, step, opens):
    """Entries from the events, oldest first: key(ev) names the entry an event belongs to (None: not one);
    step(entry, ev) applies it. Only events named in `opens` (the request itself, or its expiry, which repeats
    what it was) start an entry: a later line naming an id the log never proposed (a forged tap, a request
    older than the part read) is left out."""
    entries = {}
    for ev in events:
        eid = key(ev)
        if eid is None:
            continue
        e = entries.get(eid)
        if e is None:
            if ev["event"] not in opens:
                continue
            e = entries[eid] = Entry(eid, ev)
        step(e, ev)
    return list(entries.values())


def line(e, order):
    """One entry as one line: id · outcome · times · fields (in `order`, then any others)."""
    parts = [e.id, e.outcome]
    if e.proposed:
        parts.append(f"requested {e.proposed}")
    if e.decided:
        parts.append(f"{'decided' if e.outcome != 'expired' else 'expired'} {e.decided}")
    labels = list(order) + [k for k in e.fields if k not in order]
    parts += [f"{k.lower()} {e.fields[k]}" for k in labels if k in e.fields]
    return " · ".join(parts)


def report(entries, n, order, empty, header):
    """The newest n entries, newest first."""
    if not entries:
        return empty
    shown = entries[-n:][::-1]
    more = len(entries) - len(shown)
    lines = [header] + [line(e, order) for e in shown]
    if more:
        lines.append(f"({more} older; --history N shows more)")
    return "\n".join(lines)


def status(entries, eid, order, what):
    """One entry as Label: value lines, or Refused when the log has no such id."""
    e = next((x for x in entries if x.id == eid), None)
    if e is None:
        raise Refused(f"no {what} {eid} in the log (only the newest part of the log is read)")
    rows = [("Status", e.outcome), ("Requested", e.proposed), ("Decided", e.decided)]
    labels = list(order) + [k for k in e.fields if k not in order]
    rows += [(k, e.fields[k]) for k in labels if k in e.fields]
    return "\n".join([f"{what.capitalize()} {e.id}"] + [f"{k}: {v}" for k, v in rows if v])
