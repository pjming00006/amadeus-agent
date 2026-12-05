"""/homeline on | off | status and /laptop on | off | status: the owner's switches for the browser's home line and
for the laptop browser (both kept by host/bin/ra-homeline).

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

/laptop is the same for the laptop browser (the agents' laptop_* tools, docs/setup/laptop-browser.md): its own
signing domain LAPTOP_SWITCH_DOMAIN, "act": "laptop" in the same {"homeline_approval": ...} body, and
{"homeline_status": true, "laptop": true} for /laptop status (`sudo -n ra-homeline --laptop-status`). Activity:
source "homeline", actions "laptop-on" / "laptop-off".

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
LAPTOP_SWITCH_DOMAIN = "ra-laptop-switch/v1"
MODES = ("on", "off", "status")
# Per command: token "act", signing domain, titles, the name in messages, the activity action's prefix, what
# /<command> status says about a stopped host.
SWITCHES = {
    "homeline": {"act": "switch", "domain": SWITCH_DOMAIN, "title": "🏠 Home line", "label": "Home line",
                 "name": "the home line", "action": "",
                 "stopped": "The switch is kept on the host; nothing is opened while it's off."},
    "laptop": {"act": "laptop", "domain": LAPTOP_SWITCH_DOMAIN, "title": "💻 Laptop browser",
               "label": "Laptop browser", "name": "the laptop browser", "action": "laptop-",
               "stopped": "The switch is kept on the host; agents can't use your Mac while it's off."},
}
DOMAINS = {sw["act"]: sw["domain"] for sw in SWITCHES.values()}


def switch_signing_input(t):
    """Same as switch_signing_input() in host/bin/ra-homeline (the domain follows the act)."""
    return "\n".join([DOMAINS[t["act"]], t["act"], t["mode"], t["n"], str(t["iat"]), str(t["exp"]),
                      t["u"]]).encode()


def sign_switch(key, token):
    return hmac.new(key, switch_signing_input(token), hashlib.sha256).hexdigest()


def cmd_homeline(text, chat_id, user_id):
    return cmd_switch("homeline", text, chat_id, user_id)


def cmd_laptop(text, chat_id, user_id):
    return cmd_switch("laptop", text, chat_id, user_id)


def cmd_switch(command, text, chat_id, user_id):
    sw = SWITCHES[command]
    parts = text.split()
    mode = parts[1].lower() if len(parts) > 1 else "status"
    if mode not in MODES or len(parts) > 2:
        return h.telegram_reply(chat_id, notice(f"❓ Unknown /{command} option",
                                                ("Usage", f"/{command} on | off | status")))
    action, said = sw["action"] + mode, f"/{command} {mode}"
    if not h.CHAT_QUEUE_URL:
        if mode != "status":
            activity.record("homeline", action, "failed", None, h.who(user_id), said,
                            {"reason": "Telegram chat isn't set up"})
        return h.telegram_reply(chat_id, notice("⚠️ Telegram chat isn't set up", "The host can't get it."))
    if mode == "status":
        state = h.instance()["State"]["Name"]
        if state == "running":
            body = {"homeline_status": True, "chat_id": chat_id, "user_id": user_id, "text": ""}
            if command == "laptop":
                body["laptop"] = True
            h.send_to_bridge(body)
            return h.http(200, "ok")  # the bridge answers within seconds
        return h.telegram_reply(chat_id, notice(sw["title"], ("Status", f"unknown ({h.HOST_LABEL} is {state})"),
                                                sw["stopped"]))
    if not is_owner(user_id):  # the switch is the owner's alone, like every approval
        activity.record("homeline", action, "refused", None, h.who(user_id), said, {"reason": "not the owner"})
        return h.telegram_reply(chat_id, notice("⛔ Not allowed", f"Only the owner can switch {sw['name']}."))
    key = approval_key()
    if not key or not str(user_id).isdigit():
        activity.record("homeline", action, "failed", None, h.who(user_id), said,
                        {"reason": "approvals aren't set up"})
        return h.telegram_reply(chat_id, notice(f"❌ {sw['label']} not changed",
                                                ("Reason", "approvals aren't set up"),
                                                "Run make email-approval-key on the laptop."))
    now = int(time.time())
    token = {"v": 1, "act": sw["act"], "mode": mode, "n": secrets.token_hex(16), "iat": now,
             "exp": now + APPROVAL_TTL, "u": str(user_id)}
    token["sig"] = sign_switch(key, token)
    activity.record("homeline", action, "approved", None, h.who(user_id), said)
    print(f"{command} {mode} by {user_id}")
    note = h.queue_for_bridge({"homeline_approval": token, "chat_id": chat_id, "user_id": user_id, "text": ""})
    return h.telegram_reply(chat_id, note) if note else h.http(200, "ok")  # running: the host confirms
