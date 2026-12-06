"""Mail delegations: which Telegram conversation sent an email to a correspondent, so the peer's direct reply
can go back there on the owner's tap (ra-email records, ra-mail confirms, matches and closes).

DELEGATIONS_FILE (root-only, in the tools' secrets dir, under DELEGATIONS_LOCK): {"v": 1, "delegations":
{draft id: record}, "inbound": {key: [draft id, time]}}. A record:

  id            the ra-email draft id (one send per draft)
  peer, address the correspondent's registry name and exact address at send time
  gmail_id, gmail_thread  what Gmail's send call answered
  set_id        the Message-ID ra-email put in the message
  rfc_id        the Message-ID Gmail actually kept, read back from the sent message by ra-mail (confirm());
                None until then. Only rfc_id is ever matched: a rewritten or missing header means no match
  checks        read-back attempts (MAX_CHECKS, then it stays unconfirmed and never matches)
  origin        {"chat", "conv", "account", "agent"}: the conversation that proposed the draft (see ra-email:
                the environment of an ordinary chat turn, root's own turn record for a correspondent-mail
                turn). A record without a conversation is never written
  thread        "RA-123" from the subject, or None (a link to the GitHub issue; never used for matching)
  sent, expires (sent + TTL), closed (time or None), close_reason

Matching (match()): only a verified peer's In-Reply-To, exactly one msg-id, equal to a confirmed rfc_id of an
open, unexpired record sent to the same peer name and address. Subjects, Gmail thread ids, References, ids
quoted in the body and [RA-#n] tags never select a record. More than one record with that id: ambiguous, no
match. "inbound" dedupes by the inbound message's own Message-ID (and Gmail id): a second copy doesn't match.
Nothing here holds a subject or a body.
"""

import hashlib
import json
import os
import re
import time

from ra_common import files
from ra_common.approval import Lock

DELEGATIONS_FILE = "mail-delegations.json"
DELEGATIONS_LOCK = "mail-delegations.lock"
TTL = 30 * 86400          # a mapping expires 30 days after its send
KEEP = 7 * 86400          # expired or closed records are kept this much longer (listing, dedupe)
MAX_RECORDS = 500
MAX_INBOUND = 2000
MAX_CHECKS = 20           # read-back attempts (one per archive run)
DRAFT_ID = re.compile(r"[0-9a-f]{12}")
GMAIL_ID = re.compile(r"[0-9A-Za-z]{1,64}")
CONV_ID = re.compile(r"[0-9a-f]{8}")
CHAT_ID = re.compile(r"-?[0-9]{1,20}")
ACCOUNT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
AGENT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
# One RFC 5322 msg-id: "<" id-left "@" id-right ">", no spaces or angle brackets inside, at most 250 chars.
MSG_ID = re.compile(r"<[^<>\s@]{1,200}@[^<>\s@]{1,200}>")
CLOSE_REASONS = ("owner", "agent", "done", "peer_removed")


def clean_origin(o):
    """The origin dict with only well-formed fields, or None when it can't name a conversation."""
    if not isinstance(o, dict):
        return None
    out = {}
    for key, pattern in (("chat", CHAT_ID), ("conv", CONV_ID), ("account", ACCOUNT), ("agent", AGENT)):
        v = str(o.get(key) or "").strip()
        if pattern.fullmatch(v):
            out[key] = v
    return out if "chat" in out and "conv" in out and "account" in out else None


def msg_ids(value):
    """The msg-ids in a header value (comments and folding allowed around them), in order."""
    return MSG_ID.findall(str(value or "")) if len(str(value or "")) <= 4000 else []


def one_msg_id(values):
    """The single msg-id of a header that must hold exactly one (In-Reply-To, Message-ID): values is every
    occurrence of that header. None when it is missing, repeated, or holds zero or several ids."""
    if len(values) != 1:
        return None
    ids = msg_ids(values[0])
    rest = MSG_ID.sub("", str(values[0])).strip()
    return ids[0] if len(ids) == 1 and not rest else None


def inbound_key(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:32]


def _path(secrets_dir):
    return os.path.join(secrets_dir, DELEGATIONS_FILE)


def _lock(secrets_dir):
    return Lock(os.path.join(secrets_dir, DELEGATIONS_LOCK))


def _clean(rec):
    if not isinstance(rec, dict) or not DRAFT_ID.fullmatch(str(rec.get("id"))):
        return None
    origin = clean_origin(rec.get("origin"))
    if origin is None or type(rec.get("sent")) is not int or type(rec.get("expires")) is not int:
        return None
    rfc = rec.get("rfc_id")
    return dict(rec, origin=origin, rfc_id=rfc if isinstance(rfc, str) and MSG_ID.fullmatch(rfc) else None,
                checks=rec["checks"] if type(rec.get("checks")) is int else 0,
                closed=rec["closed"] if type(rec.get("closed")) is int else None)


def load(secrets_dir, now=None):
    """The store, with records past expiry + KEEP (and old inbound keys) left out."""
    now = int(time.time() if now is None else now)
    p = _path(secrets_dir)
    empty = {"v": 1, "delegations": {}, "inbound": {}}
    if not os.path.lexists(p):
        return empty
    try:
        data = json.loads(files.read_private(p, secrets_dir, text=True))
    except ValueError:
        return empty
    if not isinstance(data, dict):
        return empty
    recs = {}
    for k, v in (data["delegations"].items() if isinstance(data.get("delegations"), dict) else ()):
        rec = _clean(v)
        if rec and rec["id"] == k and max(rec["expires"], rec["closed"] or 0) + KEEP > now:
            recs[k] = rec
    raw = data.get("inbound") if isinstance(data.get("inbound"), dict) else {}
    inbound = {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, list) and len(v) == 2 and type(v[1]) is int
               and v[1] > now - TTL - KEEP}
    return {"v": 1, "delegations": recs, "inbound": inbound}


def _save(secrets_dir, store):
    recs = sorted(store["delegations"].values(), key=lambda r: r["sent"])[-MAX_RECORDS:]
    inbound = dict(sorted(store["inbound"].items(), key=lambda kv: kv[1][1])[-MAX_INBOUND:])
    files.write_private(_path(secrets_dir), json.dumps({"v": 1, "delegations": {r["id"]: r for r in recs},
                                                        "inbound": inbound}, sort_keys=True) + "\n")


def record(secrets_dir, *, draft, peer, address, gmail_id, gmail_thread, set_id, origin, thread, now=None):
    """A sent draft to a peer -> its record (None when the origin names no conversation: nothing recorded)."""
    now = int(time.time() if now is None else now)
    origin = clean_origin(origin)
    if origin is None or not DRAFT_ID.fullmatch(str(draft)):
        return None
    rec = {"id": draft, "peer": peer, "address": address,
           "gmail_id": gmail_id if GMAIL_ID.fullmatch(str(gmail_id or "")) else None,
           "gmail_thread": gmail_thread if GMAIL_ID.fullmatch(str(gmail_thread or "")) else None,
           "set_id": set_id if isinstance(set_id, str) and MSG_ID.fullmatch(set_id) else None,
           "rfc_id": None, "checks": 0, "origin": origin, "thread": thread, "sent": now, "expires": now + TTL,
           "closed": None, "close_reason": None}
    with _lock(secrets_dir):
        store = load(secrets_dir, now)
        store["delegations"][draft] = rec
        _save(secrets_dir, store)
    return rec


def unconfirmed(store, now=None):
    """Records still waiting for their read-back (open, unexpired, with a Gmail id, under MAX_CHECKS)."""
    now = int(time.time() if now is None else now)
    return [r for r in store["delegations"].values() if r["rfc_id"] is None and r["gmail_id"]
            and r["checks"] < MAX_CHECKS and r["closed"] is None and r["expires"] > now]


def confirm(secrets_dir, draft, rfc_id, now=None):
    """Store the Message-ID read back from the sent message (None: this attempt found none). -> the record."""
    now = int(time.time() if now is None else now)
    with _lock(secrets_dir):
        store = load(secrets_dir, now)
        rec = store["delegations"].get(draft)
        if rec is None:
            return None
        rec["checks"] += 1
        if isinstance(rfc_id, str) and MSG_ID.fullmatch(rfc_id):
            rec["rfc_id"] = rfc_id
            rec["confirmed"] = now
        _save(secrets_dir, store)
        return rec


def match(store, peer, address, in_reply_to, now=None):
    """(record, reason): the one open record this verified peer email replies to, or (None, a fixed reason):
    no_in_reply_to, no_match, expired, closed, ambiguous. Read-only."""
    now = int(time.time() if now is None else now)
    if not in_reply_to:
        return None, "no_in_reply_to"
    same = [r for r in store["delegations"].values() if r["rfc_id"] == in_reply_to
            and r["peer"] == peer and r["address"] == address]
    if not same:
        return None, "no_match"
    if len(same) > 1:
        return None, "ambiguous"
    rec = same[0]
    if rec["closed"] is not None:
        return None, "closed"
    if rec["expires"] <= now:
        return None, "expired"
    return rec, "matched"


def claim_inbound(secrets_dir, keys, draft, now=None):
    """Remember that this inbound email (keys: its Gmail id and, when it has one, its own Message-ID) matched
    `draft`. -> False when any key was claimed before by another email (a duplicate: no match)."""
    now = int(time.time() if now is None else now)
    keys = [inbound_key(k) for k in keys if k]
    with _lock(secrets_dir):
        store = load(secrets_dir, now)
        seen = [store["inbound"].get(k) for k in keys]
        if any(seen) and not all(s and s[0] == draft for s in seen):
            return False
        if any(seen):
            return True  # the same email again (a retried card): still its match
        for k in keys:
            store["inbound"][k] = [draft, now]
        _save(secrets_dir, store)
        return True


def get(secrets_dir, draft, now=None):
    return load(secrets_dir, now)["delegations"].get(draft)


def usable(rec, now=None):
    """None when the record may still be resumed, else a fixed reason (closed, expired, gone)."""
    now = int(time.time() if now is None else now)
    if rec is None:
        return "gone"
    if rec["closed"] is not None:
        return "closed"
    if rec["expires"] <= now:
        return "expired"
    return None


def close(secrets_dir, draft, reason, now=None):
    """Close a mapping: no later reply matches it. -> the record, or None when there is no such one."""
    now = int(time.time() if now is None else now)
    if reason not in CLOSE_REASONS:
        reason = "owner"
    with _lock(secrets_dir):
        store = load(secrets_dir, now)
        rec = store["delegations"].get(draft)
        if rec is None:
            return None
        if rec["closed"] is None:
            rec["closed"], rec["close_reason"] = now, reason
            _save(secrets_dir, store)
        return rec
