"""One event of the owner's activity log: the shared schema (docs/ARCHITECTURE.md "Activity log").

Every approval, tap and Telegram command that changes something becomes one JSON object:
  {"v": 1, "ts": "2026-12-02T17:05:09Z", "source": "email", "action": "send", "request_id": "a1b2c3d4e5f6",
   "outcome": "approved", "actor": "owner", "subject": "to hotel@example.com: Late check-in", "details": {...}}
  ts          UTC, ISO 8601 with Z (shown in the owner's zone by the reader)
  source      which feature (SOURCES)
  action      what was asked or tapped: a short lower-case verb (send, discard, confirm, deploy, ...)
  request_id  the request/draft/task/commit it belongs to, or null (a commit: always the full 40-hex SHA,
              so the Lambda's /deploy, the deployer's result and the host's update line up)
  outcome     what became of it (OUTCOMES)
  actor       who did it: owner (a tap or a command), agent (the host's agent), system (expiry, a result)
  subject     one display-safe line, at most SUBJECT_MAX characters ("" when there is nothing to say)
  details     a few small fields (at most DETAILS_MAX entries; strings, numbers, booleans, short lists)
Never secrets, tokens, approval keys, signatures, hashes, email bodies or file contents: make() drops keys
that sound like one (FORBIDDEN), and writers pass only names, ids and counts.

Byte-identical copies: host/rootlib/ra_common/activity_event.py (the root tools, ra_common/activity.py) and
terraform/modules/wake-bot/src/activity_event.py (the Lambda, src/activity.py); tests/test_activity.py
checks they match. Stdlib only, no imports from either side.
"""

import datetime
import re
import unicodedata

VERSION = 1
SOURCES = ("email", "drive", "app", "calendar", "repo", "task", "followup", "deploy", "power", "sendas", "chat",
           "job", "homeline", "mail", "github", "gateway", "gpu", "peer", "routes", "settings")
OUTCOMES = ("proposed", "approved", "confirmed", "discarded", "cancelled", "expired", "started", "sent", "done",
            "failed", "refused", "noop")
ACTORS = ("owner", "agent", "system")
FIELDS = ("v", "ts", "source", "action", "request_id", "outcome", "actor", "subject", "details")
SUBJECT_MAX = 160
DETAILS_MAX = 12
VALUE_MAX = 200
LIST_MAX = 10
ACTION = re.compile(r"[a-z][a-z0-9_-]{0,31}")
REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
TRACE_ID = re.compile(r"t_[0-9a-f]{8,32}")
DETAIL_KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")
TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
FORBIDDEN = re.compile(r"token|secret|password|passwd|key|sig|hmac|hash|body|content|text|prompt|cookie|auth")


def valid_trace_id(value):
    return value if isinstance(value, str) and TRACE_ID.fullmatch(value) else None


def clean(value, limit):
    """value as one display-safe line: control, format and other invisible characters become spaces,
    whitespace runs one space, cut to `limit` characters (ending in "…")."""
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") else c
                   for c in str("" if value is None else value))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def now_ts():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def detail_value(v):
    if v is None or isinstance(v, bool) or (isinstance(v, (int, float)) and abs(v) < 1e15):
        return v
    if isinstance(v, (list, tuple)):
        return [clean(x, VALUE_MAX) for x in list(v)[:LIST_MAX] if x not in (None, "")]
    return clean(v, VALUE_MAX)


def make(source, action, outcome, request_id=None, actor="system", subject="", details=None, ts=None):
    """A checked event (dict, FIELDS order). ValueError for an unknown source, outcome or actor, or an action
    or request id that doesn't fit; subject and details are cleaned, secret-sounding detail keys dropped."""
    if source not in SOURCES:
        raise ValueError(f"unknown activity source {source!r}")
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown activity outcome {outcome!r}")
    if actor not in ACTORS:
        raise ValueError(f"unknown activity actor {actor!r}")
    if not isinstance(action, str) or not ACTION.fullmatch(action):
        raise ValueError(f"bad activity action {action!r}")
    if request_id in ("", None):
        request_id = None
    elif not REQUEST_ID.fullmatch(str(request_id)):
        raise ValueError("bad activity request id")
    out = {}
    for k, v in (details or {}).items():
        if len(out) >= DETAILS_MAX:
            break
        if isinstance(k, str) and DETAIL_KEY.fullmatch(k) and not FORBIDDEN.search(k) and v not in ("", None, []):
            if k in ("trace_id", "origin_trace_id"):
                if valid_trace_id(v):
                    out[k] = v
            else:
                out[k] = detail_value(v)
    return {"v": VERSION, "ts": ts or now_ts(), "source": source, "action": action,
            "request_id": None if request_id is None else str(request_id), "outcome": outcome, "actor": actor,
            "subject": clean(subject, SUBJECT_MAX), "details": out}


def check(ev):
    """ev if it is a well-formed event (what make() writes), else None. Readers skip anything else."""
    if not isinstance(ev, dict) or set(ev) != set(FIELDS) or ev.get("v") != VERSION:
        return None
    if not (isinstance(ev["ts"], str) and TS.fullmatch(ev["ts"]) and isinstance(ev["details"], dict)
            and isinstance(ev["subject"], str) and len(ev["subject"]) <= SUBJECT_MAX):
        return None
    try:
        again = make(ev["source"], ev["action"], ev["outcome"], ev["request_id"], ev["actor"], ev["subject"],
                     ev["details"], ev["ts"])
    except (ValueError, TypeError, AttributeError):
        return None
    return ev if again == ev else None


def object_key(ev, suffix):
    """Where the Lambda (and the deployer's build) store one event in the activity bucket:
    events/YYYY/MM/DD/<HHMMSS>-<source>-<suffix>.json, so a day lists under one prefix, in time order."""
    d, t = ev["ts"][:10], ev["ts"][11:19].replace(":", "")
    return f"events/{d[:4]}/{d[5:7]}/{d[8:10]}/{t}-{ev['source']}-{suffix}.json"
