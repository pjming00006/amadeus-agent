"""Mail correspondents: who may email the host and what happens to their mail (ra-mail inbound, ra-email
outbound). One registry for both tools, so a new mailbox with the same trust boundary is one more entry, never
new code.

RULES_FILE in RULES_DIR (root:root, dir 0755, file 0644): the agent can read it (who it may hear from), only
root writes it, and only from the owner's SSM shell (`sudo ra-mail --add-correspondent ...`, refused for the
agent user). {"v": 1, "correspondents": [entry, ...]}, each entry:

  name            short id: lower-case letters, digits, '-' ("owner", "muse"); /peer off NAME uses it
  role            "owner" (at most one) or "peer"
  address         the one From address it matches, exactly (lower-cased)
  activated_at    epoch milliseconds when a peer was registered (optional on existing entries)
  signing_domain  the DKIM d= Google must report as dkim=pass for a peer. The owner retains the existing
                  aligned DMARC fallback. Every rule names a verified sender: there is no rule by
                  subject or by domain alone.
  receive         the receive template's fields: action (owner: "turn"; peer: "card" | "archive" | "drop"),
                  daily_inbound (peers: emails a day that get a card; null: no cap, the owner's own caps stay),
                  subject_id ("ra": [RA-#123] / [NEW] thread ids, loop guard; "none")
  send            the send template's fields: daily_outbound (peers: approved emails a day in the peer's own
                  bucket; null: ra-email's normal buckets) and approval ("allowlist": ra-email's allowlist
                  rules; "always": every email needs the owner's tap, the peer is never on the allowlist)

TEMPLATES holds the defaults per role; an entry fills one receive and one send template. load() validates the
whole file and fails closed: a file that isn't valid gives no peers (and no owner entry: ra-mail falls back to
the first line of ra-email's allowlist, as before the registry existed).

Thread ids and round trips (the loop guard): thread_id() reads "[RA-#123]" (a GitHub issue number) or "[NEW]"
from a subject; TRIPS_FILE (root-only, in the tools' secrets dir) keeps the times of each id's inbound and
outbound emails for 24 h. ra-mail counts an inbound one, ra-email an approved send to a peer.
"""

import json
import os
import re
import time

from ra_common import Failed, Refused, files
from ra_common.approval import Lock

RULES_DIR = "/srv/agent/mail-rules"
RULES_FILE = "correspondents.json"
TRIPS_FILE = "mail-trips.json"
TRIPS_LOCK = "mail-trips.lock"
ROLES = ("owner", "peer")
OWNER_ACTIONS = ("turn",)
PEER_ACTIONS = ("card", "archive", "drop")
SUBJECT_IDS = ("ra", "none")
APPROVALS = ("allowlist", "always")
NAME = re.compile(r"[a-z][a-z0-9-]{0,23}")
ADDRESS = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}")
DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}")
THREAD = re.compile(r"\[(?:RA-#([0-9]{1,9})|(NEW))\]", re.I)
THREAD_ARG = re.compile(r"RA-#?([0-9]{1,9})", re.I)
MAX_BUDGET = 500
MAX_ENTRIES = 20
TRIP_WINDOW = 86400
LOOP_TRIPS = 6  # more round trips (in + out) than this for one thread id in 24 h: paused

# The two templates: the defaults an entry is filled from, per role. The owner's mail keeps ra-mail's own caps
# (TURNS_PER_DAY) and ra-email's buckets (20 a day, 10 external); a peer gets a card per email, its own budgets
# and an owner tap for every email to it.
TEMPLATES = {
    "receive": {"owner": {"action": "turn", "daily_inbound": None, "subject_id": "none"},
                "peer": {"action": "card", "daily_inbound": 20, "subject_id": "ra"}},
    "send": {"owner": {"daily_outbound": None, "approval": "allowlist"},
             "peer": {"daily_outbound": 20, "approval": "always"}},
}


class Entry:
    def __init__(self, d):
        self.name, self.role, self.address = d["name"], d["role"], d["address"]
        self.signing_domain = d["signing_domain"]
        self.activated_at = d.get("activated_at")
        self.receive, self.send = dict(d["receive"]), dict(d["send"])

    @property
    def peer(self):
        return self.role == "peer"

    def to_json(self):
        data = {"name": self.name, "role": self.role, "address": self.address,
                "signing_domain": self.signing_domain, "receive": self.receive, "send": self.send}
        if self.activated_at is not None:
            data["activated_at"] = self.activated_at
        return data


class Registry:
    """The validated entries (error: why the file wasn't used, or None)."""

    def __init__(self, entries=(), error=None):
        self.entries, self.error = list(entries), error

    @property
    def owner(self):
        return next((e for e in self.entries if e.role == "owner"), None)

    @property
    def peers(self):
        return [e for e in self.entries if e.peer]

    def by_address(self, addr):
        a = (addr or "").lower()
        return next((e for e in self.entries if e.address == a), None)

    def by_name(self, name):
        return next((e for e in self.entries if e.name == (name or "").lower()), None)

    def is_peer_address(self, addr):
        e = self.by_address(addr)
        return bool(e and e.peer)


def _budget(v, what):
    if v is None:
        return None
    if type(v) is not int or not 0 <= v <= MAX_BUDGET:
        raise ValueError(f"{what} must be a whole number 0-{MAX_BUDGET} or null")
    return v


def check_entry(d):
    """A validated Entry from one JSON object; ValueError says what's wrong."""
    if not isinstance(d, dict):
        raise ValueError("an entry isn't a JSON object")
    name, role = d.get("name"), d.get("role")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError(f"name {name!r}: lower-case letters, digits and '-', at most 24")
    if role not in ROLES:
        raise ValueError(f"{name}: role must be one of {', '.join(ROLES)}")
    address, domain = d.get("address"), d.get("signing_domain")
    if not isinstance(address, str) or not ADDRESS.fullmatch(address) or len(address) > 254:
        raise ValueError(f"{name}: address must be one plain lower-case address")
    if not isinstance(domain, str) or not DOMAIN.fullmatch(domain):
        raise ValueError(f"{name}: signing_domain must be a plain domain")
    receive, send = d.get("receive"), d.get("send")
    if not isinstance(receive, dict) or set(receive) != set(TEMPLATES["receive"][role]):
        raise ValueError(f"{name}: receive must have exactly {sorted(TEMPLATES['receive'][role])}")
    if not isinstance(send, dict) or set(send) != set(TEMPLATES["send"][role]):
        raise ValueError(f"{name}: send must have exactly {sorted(TEMPLATES['send'][role])}")
    actions = OWNER_ACTIONS if role == "owner" else PEER_ACTIONS
    if receive["action"] not in actions:
        raise ValueError(f"{name}: a {role}'s action must be one of {', '.join(actions)} (a peer's mail never "
                         "starts a turn by itself: the owner taps Process)")
    if receive["subject_id"] not in SUBJECT_IDS:
        raise ValueError(f"{name}: subject_id must be one of {', '.join(SUBJECT_IDS)}")
    _budget(receive["daily_inbound"], f"{name}: daily_inbound")
    _budget(send["daily_outbound"], f"{name}: daily_outbound")
    if send["approval"] not in APPROVALS or (role == "peer" and send["approval"] != "always"):
        raise ValueError(f"{name}: a peer's send approval is always \"always\" (never on the allowlist)")
    if "activated_at" in d and (type(d["activated_at"]) is not int or d["activated_at"] < 0 or role != "peer"):
        raise ValueError(f"{name}: activated_at must be an epoch timestamp in milliseconds for a peer")
    extra = set(d) - {"name", "role", "address", "signing_domain", "receive", "send", "activated_at"}
    if extra:
        raise ValueError(f"{name}: unknown fields {sorted(extra)}")
    return Entry(d)


def parse(data):
    """A Registry from the file's JSON; ValueError when it isn't valid (as a whole)."""
    if not isinstance(data, dict) or data.get("v") != 1 or not isinstance(data.get("correspondents"), list):
        raise ValueError('not {"v": 1, "correspondents": [...]}')
    if len(data["correspondents"]) > MAX_ENTRIES:
        raise ValueError(f"more than {MAX_ENTRIES} entries")
    entries = [check_entry(d) for d in data["correspondents"]]
    for what in ("name", "address"):
        seen = [getattr(e, what) for e in entries]
        if len(seen) != len(set(seen)):
            raise ValueError(f"two entries have the same {what}")
    if sum(e.role == "owner" for e in entries) > 1:
        raise ValueError("more than one owner entry")
    return Registry(entries)


def rules_path(rules_dir=None):
    return os.path.join(rules_dir or RULES_DIR, RULES_FILE)


def load(rules_dir=None):
    """The registry (an empty one when there is no file). A file that isn't root's own and closed to writers, or
    isn't valid, gives an empty Registry with .error set: fail closed (no peers)."""
    rules_dir = rules_dir or RULES_DIR
    p = rules_path(rules_dir)
    if not os.path.lexists(p):
        return Registry()
    try:
        data = json.loads(files.read_private(p, rules_dir, limit=64 * 1024).decode("utf-8"))
        return parse(data)
    except (ValueError, UnicodeDecodeError) as e:
        return Registry(error=f"{p}: not valid ({e})")
    except (Failed, OSError) as e:
        return Registry(error=str(e))


def save(reg, rules_dir=None):
    """Write the registry (root:root 0644 in a root 0755 dir: the agent reads it, never writes it)."""
    parse({"v": 1, "correspondents": [e.to_json() for e in reg.entries]})  # never write what load() would refuse
    rules_dir = rules_dir or RULES_DIR
    files.ensure_dir(rules_dir, mode=0o755)
    files.write_private(rules_path(rules_dir), json.dumps(
        {"v": 1, "correspondents": [e.to_json() for e in reg.entries]}, indent=1, sort_keys=True) + "\n", 0o644)


def new_entry(name, role, address, signing_domain=None, action=None, inbound=None, outbound=None,
              subject_id=None):
    """An Entry from the role's templates, with the given fields filled in (None: the template's). Refused
    when it isn't valid."""
    if role not in ROLES:
        raise Refused(f"role must be one of {', '.join(ROLES)}")
    address = (address or "").strip().lower()
    receive = dict(TEMPLATES["receive"][role])
    send = dict(TEMPLATES["send"][role])
    for k, v in (("action", action), ("daily_inbound", inbound), ("subject_id", subject_id)):
        if v is not None:
            receive[k] = v
    if outbound is not None:
        send["daily_outbound"] = outbound
    try:
        return check_entry({"name": (name or "").lower(), "role": role, "address": address,
                            "signing_domain": (signing_domain or address.rpartition("@")[2]).lower(),
                            "receive": receive, "send": send})
    except ValueError as e:
        raise Refused(str(e)) from None


# ---- thread ids and round trips (loop guard) ---------------------------------------------------------------

def thread_id(subject):
    """"RA-123" for a subject with [RA-#123], "NEW" for [NEW], else None (the first one in the subject)."""
    m = THREAD.search(subject or "")
    if not m:
        return None
    return f"RA-{int(m.group(1))}" if m.group(1) else "NEW"


def thread_arg(text):
    """"RA-123" from what the owner typed (RA-123, RA-#123, ra-123), else None."""
    m = THREAD_ARG.fullmatch((text or "").strip())
    return f"RA-{int(m.group(1))}" if m else None


def _read_trips(secrets_dir, now):
    p = os.path.join(secrets_dir, TRIPS_FILE)
    if not os.path.lexists(p):
        return {}
    try:
        data = json.loads(files.read_private(p, secrets_dir, text=True))
    except ValueError:
        return {}
    out = {}
    for k, v in (data.items() if isinstance(data, dict) else ()):
        if isinstance(k, str) and re.fullmatch(r"RA-[0-9]{1,9}", k) and isinstance(v, list):
            times = [x for x in v if isinstance(x, list) and len(x) in (2, 3) and type(x[0]) is int
                     and x[1] in ("in", "out") and 0 <= now - x[0] < TRIP_WINDOW]
            if times:
                out[k] = times
    return out


def round_trips(events):
    """Each round trip requires an inbound and an outbound leg within the window."""
    return min(sum(row[1] == direction for row in events) for direction in ("in", "out"))


def trips(secrets_dir, thread, now=None):
    now = int(time.time() if now is None else now)
    return round_trips(_read_trips(secrets_dir, now).get(thread, [])) if thread and thread != "NEW" else 0


def record_trip(secrets_dir, thread, direction, now=None, message_id=None):
    now = int(time.time() if now is None else now)
    if not thread or thread == "NEW":
        return 0
    with Lock(os.path.join(secrets_dir, TRIPS_LOCK)):
        store = _read_trips(secrets_dir, now)
        events = store.setdefault(thread, [])
        if message_id is None or not any(row[1:] == [direction, message_id] for row in events):
            events.append([now, direction, message_id])
            files.write_private(os.path.join(secrets_dir, TRIPS_FILE), json.dumps(store, sort_keys=True) + "\n")
        return round_trips(events)


def clear_trips(secrets_dir, thread, now=None):
    """Forget a thread's round trips when the owner resumes it."""
    with Lock(os.path.join(secrets_dir, TRIPS_LOCK)):
        store = _read_trips(secrets_dir, int(time.time() if now is None else now))
        if store.pop(thread, None) is not None:
            files.write_private(os.path.join(secrets_dir, TRIPS_FILE), json.dumps(store, sort_keys=True) + "\n")
