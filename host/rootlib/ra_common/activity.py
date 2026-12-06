"""The owner's activity log, host side: the one way the root tools record an approval, tap or result
(record()), and the one reader of both halves of the log (read_local(), read_remote(), report()), used by
`activity` (host/bin/activity, as the agent) and `ra-repo --history` (root). docs/ARCHITECTURE.md
"Activity log".

Two stores, one schema (activity_event.py, the same file as the wake-bot Lambda's):
  host    ACTIVITY_DIR/YYYY-MM-DD.jsonl (UTC day), written only by root (the ra-* tools, ra-sleep, agentctl's
          rollback): dir root:agent 0750 (agentctl install), files root 0644 and append-only. The agent reads
          it without sudo but can't add, change or delete a line.
  Lambda  the activity bucket (/<name>/chat "activity_bucket"), one object per event under events/: written
          only by the wake-bot Lambda and the deployer's build; the host role may only list and read it
          (an explicit Deny on writes, and the permissions boundary caps it).
record() never raises: a tool's work never depends on the log (it warns on stderr). Stdlib only; read_remote()
gets a boto3 S3 client from its caller.

Writers: every event is built by activity_event.make(), through exactly one helper per kind of writer
(docs/ARCHITECTURE.md "Activity log" > "Writers"):
  root Python tools  their log_event() writes the audit line, then from_audit() maps it (AUDIT_EVENTS, or the
                     tool's own `events` table: ra-mail, ra-repo, ra-homeline)
  root shell scripts the activity_record helper (ra-sleep, agentctl) -> main(): `record [--request-id ID] ...`
  wake-bot Lambda    activity.record(source, action, outcome, request_id, who(user_id), ...) (src/activity.py)
  deployer build     deploy.sh's record(): activity_event.make() from the embedded copy of activity_event.py
A commit's request id is always its full 40-hex SHA.
"""

import concurrent.futures
import datetime
import json
import os
import re
import stat
import sys
import zoneinfo

from ra_common import activity_event
from ra_common.trace import TRACE, TRACE_TZ, current_trace_id

ACTIVITY_DIR = "/srv/agent/activity"
ACTIVITY_OWNER = 0  # who must own the host files for the reader to trust them: root (tests: themselves)
KEEP_DAYS = 400  # the bucket's lifecycle keeps events as long
DAY_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl")
READ_LIMIT = 4 * 1024 * 1024  # per day file
REMOTE_MAX = 3000  # objects read from the bucket per call
REMOTE_PREFIX = "events/"
DEFAULT_SINCE = "7d"
DEFAULT_COUNT = 50
MAX_COUNT = 1000


# ---- writing (root) ------------------------------------------------------------------------------

def warn(tool, text):
    print(f"{tool}: warning: {text}", file=sys.stderr)


CONV_ID = re.compile(r"[0-9a-f]{8}")
CHAT_ID = re.compile(r"-?[0-9]{1,20}")
ACCOUNT = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def origin(environ=None):
    """Which chat conversation an agent's request came from, for the bridge's decision lines
    (host/lib/chat/chat_decisions.py): {"conv": RA_CONV_ID, "chat": RA_CHAT_ID, "account": RA_ACCOUNT}, each only
    when well-formed (sudo keeps them: agentctl's env_keep). Only a routing hint: the agent sets its own
    environment, so nothing trusts it beyond where a context line goes."""
    env = os.environ if environ is None else environ
    out = {}
    for key, var, pattern in (("conv", "RA_CONV_ID", CONV_ID), ("chat", "RA_CHAT_ID", CHAT_ID),
                              ("account", "RA_ACCOUNT", ACCOUNT)):
        v = str(env.get(var) or "").strip()
        if pattern.fullmatch(v):
            out[key] = v
    return out


def record(source, action, outcome, request_id=None, actor="agent", subject="", details=None, tool="ra-*"):
    """Append one event to today's host file. Returns the event, or None when it couldn't be recorded
    (a warning on stderr; never an exception). The agent's own request ("proposed") also gets its
    origin() conversation in details (a caller's "notify": true asks the bridge to wake it on the decision)."""
    if actor == "agent" and outcome == "proposed":
        details = dict(origin(), **(details or {}))
    try:
        ev = activity_event.make(source, action, outcome, request_id, actor, subject, details)
    except ValueError as e:
        warn(tool, f"activity event not recorded ({e})")
        return None
    try:
        write_local(ev)
    except Exception as e:  # noqa: BLE001 (the log must never change what a tool did)
        warn(tool, f"couldn't write the activity log ({e.__class__.__name__}: {e})")
        return None
    return ev


# A root tool's audit-log event name -> (activity action, outcome, actor). None for action: the line's own
# "action" field (send/allow, share/link, add/move/delete), else "approve"; None for actor: from the line.
# Only these become activity: "request", "ok", "attempt" and every line about a whole command are left out.
AUDIT_EVENTS = {
    "proposed": ("request", "proposed", "agent"),
    "approved": (None, "approved", "owner"),
    "discarded": ("discard", "discarded", None),
    "expired": ("expire", "expired", "system"),
    "sent": ("send", "sent", None),
    "shared": (None, "done", "system"),
    "changed": (None, "done", "system"),
    "pinned": ("pin", "done", "system"),
    "applied": ("apply", "done", "system"),
    "temp-allow": ("allow", "done", "owner"),
    "sendas": ("switch", "done", "owner"),
    "failed": ("send", "failed", "system"),
    "share-failed": (None, "failed", "system"),
    "change-failed": (None, "failed", "system"),
    "approval-failed": ("approve", "failed", "system"),
    "proposal-undelivered": ("request", "failed", "system"),
    "approval-refused": ("approve", "refused", "system"),
    "share-refused": (None, "refused", "system"),
    "change-refused": (None, "refused", "system"),
}


def from_audit(source, event, fields, request_id=None, subject="", details=None, tool="ra-*", events=None,
               actor=None, outcome=None):
    """Record the activity event for one audit-log line of a root tool (its log_event calls this), or nothing
    when the line isn't one (AUDIT_EVENTS, or `events`: a tool's own {event: (action, outcome, actor)} table,
    used instead; lines about a whole command carry "command" and are skipped). actor / outcome: set when the
    line itself decides them (ra-homeline: who switched it off, whether a page opened)."""
    table = AUDIT_EVENTS if events is None else events
    if event not in table or "command" in fields:
        return None
    action, default_outcome, default_actor = table[event]
    outcome = outcome or default_outcome
    actor = actor or default_actor
    if action is None:
        action = fields.get("action") if isinstance(fields.get("action"), str) else "approve"
    if actor is None:
        by = fields.get("by")
        actor = ("owner" if "by_telegram" in fields or by == "telegram" or (event == "discarded" and str(by).isdigit())
                 else "system" if event == "sent" and request_id else "agent")
    if event == "sendas":
        source, action = "sendas", str(fields.get("mode") or "switch")
    meta = TRACE.get("meta", {})
    origin_trace_id = fields.get("origin_trace_id")
    if not origin_trace_id and request_id and request_id == meta.get("request_id"):
        origin_trace_id = meta.get("origin_trace_id")
    details = {"trace_id": current_trace_id(), "origin_trace_id": origin_trace_id, **(details or {})}
    return record(source, action, outcome, request_id, actor, subject, details, tool)


def ensure_activity_dir(base=None):
    """ACTIVITY_DIR, created root 0750 when missing (agentctl install gives it to the agent group), and checked:
    ours, not a symlink, not group/other-writable."""
    base = base or ACTIVITY_DIR
    if not os.path.lexists(base):
        os.makedirs(base, 0o750, exist_ok=True)
    st = os.lstat(base)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise OSError(f"{base} must be a directory owned by root and not writable by others")
    return base


def write_local(ev, base=None):
    base = ensure_activity_dir(base)
    p = os.path.join(base, f"{ev['ts'][:10]}.jsonl")
    new_day = not os.path.lexists(p)
    line = (json.dumps(ev, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise OSError(f"{p} isn't a regular file owned by root")
        os.fchmod(fd, 0o644)  # whatever the caller's umask: the agent must read it
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)
    if new_day:
        prune(base, ev["ts"][:10])


def prune(base, today):
    """Drop day files older than KEEP_DAYS (once a day, on its first event)."""
    cutoff = (datetime.date.fromisoformat(today) - datetime.timedelta(days=KEEP_DAYS)).isoformat()
    for name in os.listdir(base):
        m = DAY_FILE.fullmatch(name)
        if m and m[1] < cutoff:
            try:
                os.unlink(os.path.join(base, name))
            except OSError:
                pass


def main(argv=None):
    """For root shell scripts (ra-sleep, agentctl):
    record [--request-id ID] SOURCE ACTION OUTCOME [ACTOR [SUBJECT [k=v ...]]] (an empty ID: none).
    Exit 0 even when nothing could be recorded (a warning says so)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    request_id = None
    if len(argv) > 2 and argv[0] == "record" and argv[1] == "--request-id":
        request_id = argv[2] or None
        del argv[1:3]
    if len(argv) < 4 or argv[0] != "record":
        print("usage: record [--request-id ID] SOURCE ACTION OUTCOME [ACTOR [SUBJECT [KEY=VALUE ...]]]",
              file=sys.stderr)
        return 2
    source, action, outcome = argv[1:4]
    actor = argv[4] if len(argv) > 4 else "agent"
    subject = argv[5] if len(argv) > 5 else ""
    details = dict(a.split("=", 1) for a in argv[6:] if "=" in a)
    record(source, action, outcome, request_id, actor, subject, details, tool=f"activity ({source})")
    return 0


# ---- reading (the agent, or root for ra-repo --history) ------------------------------------------

def parse_since(text, now=None, tz_name=TRACE_TZ):
    """--since: "2d", "12h", "90m" back from now, or a local date "YYYY-MM-DD" (from its midnight).
    Returns an aware UTC datetime; ValueError otherwise."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    text = (text or "").strip().lower()
    m = re.fullmatch(r"(\d{1,4})\s*([dhm])", text)
    if m:
        n = int(m[1])
        delta = {"d": datetime.timedelta(days=n), "h": datetime.timedelta(hours=n), "m": datetime.timedelta(minutes=n)}
        return now - delta[m[2]]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        day = datetime.date.fromisoformat(text)
        local = datetime.datetime(day.year, day.month, day.day, tzinfo=zoneinfo.ZoneInfo(tz_name))
        return local.astimezone(datetime.timezone.utc)
    raise ValueError("--since takes 2d, 12h, 90m or a date YYYY-MM-DD")


def ts_of(ev):
    return datetime.datetime.strptime(ev["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)


def days(since, now=None):
    """The UTC dates from since's to now's, oldest first."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    d, end, out = since.date(), now.date(), []
    while d <= end:
        out.append(d)
        d += datetime.timedelta(days=1)
    return out


def safe_file(p, owner_uid):
    """Why the host file p can't be trusted (one line), or None: it must be a regular file owned by root,
    not a symlink and not writable by group or others (anyone else could have forged its lines)."""
    st = os.lstat(p)
    if not stat.S_ISREG(st.st_mode):
        return f"{p} isn't a regular file"
    if st.st_uid != owner_uid or st.st_mode & 0o022:
        return f"{p} isn't root-owned and read-only for others"
    return None


def read_local(since, base=None, owner_uid=None, problems=None, now=None):
    """Host events at or after `since` (aware datetime), oldest first. Untrusted or unreadable files are
    skipped and named in `problems` (a list), never read."""
    base = base or ACTIVITY_DIR
    owner_uid = ACTIVITY_OWNER if owner_uid is None else owner_uid
    problems = [] if problems is None else problems
    out = []
    if not os.path.lexists(base):
        return out
    try:
        st = os.lstat(base)
        why = (f"{base} isn't a root-owned directory closed to writers"
               if not stat.S_ISDIR(st.st_mode) or st.st_uid != owner_uid or st.st_mode & 0o022 else None)
    except OSError as e:
        why = f"{base}: {e.strerror or e}"
    if why:
        problems.append(why)
        return out
    for d in days(since, now):
        p = os.path.join(base, f"{d.isoformat()}.jsonl")
        if not os.path.lexists(p):
            continue
        try:
            why = safe_file(p, owner_uid)
            if why:
                problems.append(why)
                continue
            with open(p, "rb") as f:
                size = os.fstat(f.fileno()).st_size
                if size > READ_LIMIT:
                    f.seek(size - READ_LIMIT)
                    f.readline()
                data = f.read()
        except OSError as e:
            problems.append(f"{p}: {e.strerror or e}")
            continue
        for raw in data.splitlines():
            try:
                ev = activity_event.check(json.loads(raw))
            except ValueError:
                continue
            if ev and ts_of(ev) >= since:
                out.append(ev)
    return out


def read_remote(s3, bucket, since, problems=None, now=None, limit=REMOTE_MAX, keep=None):
    """The Lambda's events at or after `since`, oldest first: one prefix per UTC day under events/, each object
    read and checked (malformed ones skipped). Read errors go into `problems`. keep(key) -> bool: only those
    objects are read (the chat bridge reads a few sources only, by the key's name: object_key())."""
    problems = [] if problems is None else problems
    keys = []
    try:
        for d in days(since, now):
            prefix = f"{REMOTE_PREFIX}{d:%Y/%m/%d}/"
            token = None
            while True:
                kw = {"Bucket": bucket, "Prefix": prefix}
                if token:
                    kw["ContinuationToken"] = token
                r = s3.list_objects_v2(**kw)
                keys += [o["Key"] for o in r.get("Contents") or [] if o.get("Key", "").endswith(".json")
                         and (keep is None or keep(o["Key"]))]
                token = r.get("NextContinuationToken") if r.get("IsTruncated") else None
                if not token:
                    break
    except Exception as e:  # noqa: BLE001 (botocore errors: no access, no network)
        problems.append(f"couldn't list the Telegram-side log ({e.__class__.__name__}: {e})")
    if len(keys) > limit:
        problems.append(f"only the newest {limit} Telegram-side events were read")
        keys = sorted(keys)[-limit:]

    def get(key):
        try:
            body = s3.get_object(Bucket=bucket, Key=key)["Body"].read(64 * 1024)
            return activity_event.check(json.loads(body))
        except Exception:  # noqa: BLE001
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        events = [ev for ev in pool.map(get, keys) if ev]
    return sorted((ev for ev in events if ts_of(ev) >= since), key=lambda ev: ev["ts"])


def merge(*groups):
    """All events, oldest first, each with an empty subject filled from an earlier event of the same request
    (a tap carries only the request id; the host's "proposed" line has the subject)."""
    events = sorted((ev for g in groups for ev in g), key=lambda ev: ev["ts"])
    seen, out = {}, []
    for ev in events:
        k = (ev["source"], ev["request_id"])
        if ev["request_id"] and ev["subject"]:
            seen.setdefault(k, ev["subject"])
        elif ev["request_id"] and k in seen:
            ev = dict(ev, subject=seen[k])
        out.append(ev)
    return out


def local_time(ts, tz_name=TRACE_TZ, fmt="%m/%d %H:%M %Z"):
    """An event's UTC ts in the owner's zone: "12/02 09:05 PST"."""
    t = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    try:
        zone = zoneinfo.ZoneInfo(tz_name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        zone = zoneinfo.ZoneInfo(TRACE_TZ)
    return t.astimezone(zone).strftime(fmt)


def line(ev, tz_name=TRACE_TZ):
    """One event as one line: time · source action · outcome · actor · request · subject · details."""
    parts = [local_time(ev["ts"], tz_name), f"{ev['source']} {ev['action']}", ev["outcome"], ev["actor"]]
    if ev["request_id"]:
        parts.append(ev["request_id"])
    if ev["subject"]:
        parts.append(ev["subject"])
    if ev["details"]:
        parts.append(", ".join(f"{k} {'/'.join(map(str, v)) if isinstance(v, list) else v}"
                               for k, v in ev["details"].items()))
    return " · ".join(str(p) for p in parts)


def count(arg, default=DEFAULT_COUNT):
    try:
        n = int(default if arg is None else arg)
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= MAX_COUNT:
        raise ValueError(f"-n takes a number from 1 to {MAX_COUNT}")
    return n


def report(events, n, tz_name=TRACE_TZ, source=None, problems=()):
    """The newest n events (of `source`, if given), newest first, one line each, then any problems."""
    if source:
        events = [ev for ev in events if ev["source"] == source]
    shown = events[-n:][::-1]
    lines = [line(ev, tz_name) for ev in shown] or ["(nothing in the activity log for this period)"]
    if len(events) > len(shown):
        lines.append(f"({len(events) - len(shown)} older; -n N or --since shows more)")
    lines += [f"⚠️ {p}" for p in problems]
    return "\n".join(lines)
