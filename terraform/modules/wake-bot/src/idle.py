"""/idle stop|task|hold MINUTES and /idle reset [stop|task|hold|all]: the owner's idle-stop settings, signed here
for the host's root-run ra-idle (docs/architecture/power.md "Keep-awake holds and idle settings").

Only the owner may change them: a typed /idle reaches this through the webhook (secret and user allowlist checked by
handler.handle_telegram; changes only from the owner, email_approval.is_owner), is signed with the approval key in
its own domain (COMMAND_DOMAIN) and queued for the host like a chat message (waking it); the chat bridge hands it to
`sudo -n ra-idle --approval`, which checks the signature, expiry, nonce and order, then the bounds (the host's
ra_common/awake.py is the only place that knows them), applies it and replies. This only checks the shape:
  {"idle_approval": {"v": 1, "act": "idle", "op": set|reset, "name": stop|task|hold|all, "value": "60"|"",
                     "n", "iat", "exp", "u", "sig"}}
Bare /idle shows the usage; the current values are in /host.

Activity: source "power", actions "idle-set" / "idle-reset" (approved here; the host records the change itself).
"""

import hashlib
import hmac
import re
import secrets
import time

import activity
import handler as h
from email_approval import APPROVAL_TTL, approval_key, is_owner
from tgfmt import notice

COMMAND_DOMAIN = "ra-idle-command/v1"
WORDS = ("stop", "task", "hold")
VALUE = re.compile(r"[0-9]{1,6}")
USAGE = "/idle stop|task|hold MINUTES, /idle reset [stop|task|hold|all]"
EXPLAIN = ("stop: minutes without activity before the host stops (0 = off). task: minutes after a scheduled task "
           "(0 = off). hold: the most one keep-awake hold can keep the host up. Current values: /host.")


def signing_input(t):
    """Same as command_signing_input() in host/bin/ra-idle."""
    return "\n".join([COMMAND_DOMAIN, t["act"], t["op"], t["name"], t["value"], t["n"], str(t["iat"]),
                      str(t["exp"]), t["u"]]).encode()


def sign(key, token):
    return hmac.new(key, signing_input(token), hashlib.sha256).hexdigest()


def parse(text):
    """-> (op, name, value) for a well-formed change, else None."""
    words = [w.lower() for w in text.split()[1:]]
    if len(words) == 2 and words[0] in WORDS and VALUE.fullmatch(words[1]):
        return "set", words[0], str(int(words[1]))
    if words and words[0] == "reset" and len(words) <= 2:
        name = words[1] if len(words) == 2 else "all"
        if name in (*WORDS, "all"):
            return "reset", name, ""
    return None


def cmd_idle(text, chat_id, user_id):
    parsed = parse(text)
    if parsed is None:
        return h.telegram_reply(chat_id, notice("⏱ Idle settings", ("Usage", USAGE), EXPLAIN))
    op, name, value = parsed
    action, said = f"idle-{op}", " ".join(filter(None, ("/idle", "reset" if op == "reset" else "", name, value)))
    details = {"setting": name, "value": value or None}
    if not h.CHAT_QUEUE_URL:
        activity.record("power", action, "failed", None, h.who(user_id), said,
                        dict(details, reason="Telegram chat isn't set up"))
        return h.telegram_reply(chat_id, notice("⚠️ Telegram chat isn't set up", "The host can't get it."))
    if not is_owner(user_id):  # the owner's alone, like every approval
        activity.record("power", action, "refused", None, h.who(user_id), said, dict(details, reason="not the owner"))
        return h.telegram_reply(chat_id, notice("⛔ Not allowed", "Only the owner can change the idle settings."))
    key = approval_key()
    if not key or not str(user_id).isdigit():
        activity.record("power", action, "failed", None, h.who(user_id), said,
                        dict(details, reason="approvals aren't set up"))
        return h.telegram_reply(chat_id, notice("❌ Idle settings not changed", ("Reason", "approvals aren't set up"),
                                                "Run make email-approval-key on the laptop."))
    now = int(time.time())
    token = {"v": 1, "act": "idle", "op": op, "name": name, "value": value, "n": secrets.token_hex(16), "iat": now,
             "exp": now + APPROVAL_TTL, "u": str(user_id)}
    token["sig"] = sign(key, token)
    activity.record("power", action, "approved", None, h.who(user_id), said, details)
    print(f"idle {op} {name} by {user_id}")
    note = h.queue_for_bridge({"idle_approval": token, "chat_id": chat_id, "user_id": user_id, "text": ""})
    return h.telegram_reply(chat_id, note) if note else h.http(200, "ok")  # running: the host confirms
