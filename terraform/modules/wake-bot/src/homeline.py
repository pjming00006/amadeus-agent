"""/homeline on | off | status: the owner's switch for the browser's home line (host/bin/ra-homeline).

The home line lets the host's browser retry a page a site blocked once through a small proxy on the owner's Mac
(docs/MCP.md "Home line"). Only the owner may switch it on: a typed /homeline on|off reaches this function through
the webhook (its secret and the user allowlist are checked by handler.handle_telegram; on|off only from the owner,
email_approval.is_owner), is signed here with the
approval key (email_approval.approval_key, its own signing domain SWITCH_DOMAIN) and queued for the host like a
chat message (waking it); the chat bridge hands it to `sudo -n ra-homeline --approval`, which checks the signature,
that it's newer than the last change and that its nonce is new, sets the switch and replies. The agent, with the
bot token, can't make the signature, so it can't switch the home line on.
  {"homeline_approval": {"v": 1, "act": "switch", "mode": on|off, "n", "iat", "exp", "u", "sig"}}
/homeline status asks the running host's bridge ({"homeline_status": true}: `sudo -n ra-homeline --status`);
a stopped host isn't woken for it.

Over-budget page opens (the "Open … via the home line?" Approve / Discard card) are an email_approval KINDS entry
("homeline"), like calendar changes.

Activity log: on/off record one event here (approved by the owner); the host records the change itself.
"""

import hashlib
import hmac
import secrets
import time

import activity
import handler as h
from email_approval import APPROVAL_TTL, approval_key, is_owner
from tgfmt import notice

SWITCH_DOMAIN = "ra-homeline-switch/v1"
TITLE = "🏠 Home line"
MODES = ("on", "off", "status")
USAGE = notice("❓ Unknown /homeline option", ("Usage", "/homeline on | off | status"))


def switch_signing_input(t):
    """Same as switch_signing_input() in host/bin/ra-homeline."""
    return "\n".join([SWITCH_DOMAIN, t["act"], t["mode"], t["n"], str(t["iat"]), str(t["exp"]), t["u"]]).encode()


def sign_switch(key, token):
    return hmac.new(key, switch_signing_input(token), hashlib.sha256).hexdigest()


def cmd_homeline(text, chat_id, user_id):
    parts = text.split()
    mode = parts[1].lower() if len(parts) > 1 else "status"
    if mode not in MODES or len(parts) > 2:
        return h.telegram_reply(chat_id, USAGE)
    if not h.CHAT_QUEUE_URL:
        if mode != "status":
            activity.record("homeline", mode, "failed", None, h.who(user_id), f"/homeline {mode}",
                            {"reason": "Telegram chat isn't set up"})
        return h.telegram_reply(chat_id, notice("⚠️ Telegram chat isn't set up", "The host can't get it."))
    if mode == "status":
        state = h.instance()["State"]["Name"]
        if state == "running":
            h.send_to_bridge({"homeline_status": True, "chat_id": chat_id, "user_id": user_id, "text": ""})
            return h.http(200, "ok")  # the bridge answers within seconds
        return h.telegram_reply(chat_id, notice(TITLE, ("Status", f"unknown ({h.HOST_LABEL} is {state})"),
                                                "The switch is kept on the host; nothing is opened while it's off."))
    if not is_owner(user_id):  # the switch is the owner's alone, like every approval
        activity.record("homeline", mode, "refused", None, h.who(user_id), f"/homeline {mode}",
                        {"reason": "not the owner"})
        return h.telegram_reply(chat_id, notice("⛔ Not allowed", "Only the owner can switch the home line."))
    key = approval_key()
    if not key or not str(user_id).isdigit():
        activity.record("homeline", mode, "failed", None, h.who(user_id), f"/homeline {mode}",
                        {"reason": "approvals aren't set up"})
        return h.telegram_reply(chat_id, notice("❌ Home line not changed",
                                                ("Reason", "approvals aren't set up"),
                                                "Run make email-approval-key on the laptop."))
    now = int(time.time())
    token = {"v": 1, "act": "switch", "mode": mode, "n": secrets.token_hex(16), "iat": now,
             "exp": now + APPROVAL_TTL, "u": str(user_id)}
    token["sig"] = sign_switch(key, token)
    activity.record("homeline", mode, "approved", None, h.who(user_id), f"/homeline {mode}")
    print(f"homeline {mode} by {user_id}")
    note = h.queue_for_bridge({"homeline_approval": token, "chat_id": chat_id, "user_id": user_id, "text": ""})
    return h.telegram_reply(chat_id, note) if note else h.http(200, "ok")  # running: the host confirms
