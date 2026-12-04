"""The Gmail message ids of the bot account's own sends (ra-email), so ra-mail can tell them apart.

In "me" mode ra-email sends through the bot Gmail's "Send mail as" alias, the owner's address. The bot's own
stored copy then has the owner's From and no Authentication-Results (it never passed Google's inbound MX), and
it can sit in the bot's INBOX, where ra-mail's scan finds it and would refuse it as a spoof. ra-email records
the id users.messages.send returned (the id of the stored copy) here after every successful send, direct or
Telegram-approved; ra-mail skips exactly those ids and verifies everything else as before.

The signal is the id alone, never a Gmail label: the owner's address is an alias of the bot account, so Gmail
also labels genuine inbound mail from the owner SENT (PR #117 filtered on that and dropped every owner email).

FILE, in the root tools' secrets dir (root 0700): {gmail id: send time (epoch seconds)}, ids and times only,
no content; the newest KEEP within MAX_AGE. Both tools run as root; the agent can't read or change it.
When FILE doesn't exist yet, load() seeds it once from ra-email's email.log ("sent" lines carry gmail_id),
so sends from before this record existed are covered too.
"""

import datetime
import json
import os
import re
import time

from ra_common import Failed, files
from ra_common.approval import Lock

FILE = "email-sent-ids.json"
LOCK = "email-sent-ids.lock"
LOG = "email.log"  # ra-email's audit log: the seed
KEEP = 500
MAX_AGE = 90 * 86400
MSG_ID = re.compile(r"[0-9A-Za-z]{1,64}")


def _prune(ids, now):
    fresh = {k: v for k, v in ids.items() if now - v < MAX_AGE}
    return dict(sorted(fresh.items(), key=lambda kv: (kv[1], kv[0]))[-KEEP:])


def _read(secrets_dir):
    """FILE's entries, or None when it doesn't exist. Bad entries are dropped; an unreadable JSON is {}."""
    p = os.path.join(secrets_dir, FILE)
    if not os.path.lexists(p):
        return None
    try:
        data = json.loads(files.read_private(p, secrets_dir, text=True))
    except ValueError:
        return {}
    return {k: v for k, v in (data.items() if isinstance(data, dict) else ())
            if isinstance(k, str) and MSG_ID.fullmatch(k) and type(v) is int}


def _from_log(secrets_dir):
    """{gmail id: time} from email.log's "sent" lines (only those two fields are read)."""
    p = os.path.join(secrets_dir, LOG)
    if not os.path.lexists(p):
        return {}
    out = {}
    for line in files.read_private(p, secrets_dir, text=True).splitlines():
        try:
            ev = json.loads(line)
            when = int(datetime.datetime.fromisoformat(ev["time"]).timestamp())
        except (ValueError, TypeError, KeyError):
            continue
        gid = ev.get("gmail_id") if isinstance(ev, dict) and ev.get("event") == "sent" else None
        if isinstance(gid, str) and MSG_ID.fullmatch(gid):
            out[gid] = when
    return out


def _write(secrets_dir, ids):
    files.write_private(os.path.join(secrets_dir, FILE), json.dumps(ids, indent=0, sort_keys=True) + "\n")


def record(secrets_dir, msg_id, now=None):
    """Add one sent message's Gmail id (ra-email, after a successful send). Raises OSError/Failed on trouble."""
    if not isinstance(msg_id, str) or not MSG_ID.fullmatch(msg_id):
        return
    now = int(time.time() if now is None else now)
    files.ensure_dir(secrets_dir)
    with Lock(os.path.join(secrets_dir, LOCK)):
        ids = _read(secrets_dir)
        if ids is None:
            ids = _from_log(secrets_dir)
        ids[msg_id] = now
        _write(secrets_dir, _prune(ids, now))


def load(secrets_dir, now=None):
    """The set of Gmail ids the bot account sent itself (ra-mail). Seeds FILE from email.log the first time;
    a failed seed write still returns the seeded ids. Raises OSError/Failed when FILE can't be read."""
    now = int(time.time() if now is None else now)
    ids = _read(secrets_dir)
    if ids is None:
        with Lock(os.path.join(secrets_dir, LOCK)):
            ids = _read(secrets_dir)
            if ids is None:
                ids = _prune(_from_log(secrets_dir), now)
                try:
                    _write(secrets_dir, ids)
                except (OSError, Failed):  # the ids still count for this run
                    pass
    return set(_prune(ids, now))
