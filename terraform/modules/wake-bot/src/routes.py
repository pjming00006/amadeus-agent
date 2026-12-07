"""/routes: the owner's job routing rules (which provider and account runs fresh email turns, scheduled tasks,
follow-ups and new dev jobs; kept on the host by root's host/bin/ra-routes, docs/architecture/routing.md).

  /routes                               the rules, from the running host's bridge ({"routes_status": true}); a
                                        stopped host isn't woken for it
  /routes set KIND AGENT [ACCOUNT]      route KIND to AGENT on ACCOUNT (default main): strict, no fallback
  /routes reset KIND|all                drop KIND's rule (or every rule): back to the default behaviour

set / reset come only from the owner (email_approval.is_owner): signed here with the approval key in their own domain
(COMMAND_DOMAIN) and queued for the host like a chat message (waking it):
  {"routes_approval": {"v": 1, "act": "routes", "op", "kind", "agent", "account", "n", "iat", "exp", "u", "sig"}}
The chat bridge hands it to `sudo -n ra-routes --approval`, which checks the signature, that it's newer than the last
change and that its nonce is new, checks the agent can do that work, writes the rule and replies. The agent, with the
bot token, can't make the signature. An agent's proposal (`sudo ra-routes propose`) is an email_approval KINDS entry
("routes": Approve / Discard under the exact preview).

Activity log: set / reset record one event here (approved by the owner, or refused / failed with why); the host
records the change itself (source "routes").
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

COMMAND_DOMAIN = "ra-routes-command/v1"
KINDS = ("email", "task", "followup", "dev")
ACCOUNTS = ("main", "alt")
AGENT_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
USAGE = "/routes, /routes set KIND AGENT [ACCOUNT], /routes reset KIND|all"
KINDS_LINE = "Kinds: email (fresh email turns), task, followup, dev (new dev jobs)."


def signing_input(t):
    """Same as command_signing_input() in host/bin/ra-routes."""
    return "\n".join([COMMAND_DOMAIN, t["act"], t["op"], t["kind"], t["agent"], t["account"], t["n"], str(t["iat"]),
                      str(t["exp"]), t["u"]]).encode()


def sign(key, token):
    return hmac.new(key, signing_input(token), hashlib.sha256).hexdigest()


def parse(text):
    """'/routes ...' -> (op, kind, agent, account) or None when it isn't a valid command. op: status | set | reset."""
    words = text.lower().split()[1:]
    if not words or words == ["status"]:
        return "status", "", "", ""
    if words[0] == "set" and len(words) in (3, 4) and words[1] in KINDS and AGENT_RE.fullmatch(words[2]) \
            and (len(words) == 3 or words[3] in ACCOUNTS):
        return "set", words[1], words[2], words[3] if len(words) == 4 else "main"
    if words[0] == "reset" and len(words) == 2 and words[1] in (*KINDS, "all"):
        return "reset", words[1], "", ""
    return None


def cmd_routes(text, chat_id, user_id):
    parsed = parse(text)
    if parsed is None:
        return h.telegram_reply(chat_id, notice("❓ Unknown /routes option", ("Usage", USAGE), KINDS_LINE))
    op, kind, agent, account = parsed
    said = f"/routes {op} {kind} {agent} {account if agent else ''}".strip()
    details = {"kind": kind or None, "agent": agent or None, "account": account or None}
    if not h.CHAT_QUEUE_URL:
        if op != "status":
            activity.record("routes", op, "failed", None, h.who(user_id), said,
                            dict(details, reason="Telegram chat isn't set up"))
        return h.telegram_reply(chat_id, notice("⚠️ Telegram chat isn't set up", "The host can't get it."))
    if op == "status":
        state = h.instance()["State"]["Name"]
        if state == "running":
            h.send_to_bridge({"routes_status": True, "chat_id": chat_id, "user_id": user_id, "text": ""})
            return h.http(200, "ok")  # the bridge answers within seconds
        return h.telegram_reply(chat_id, notice("🧭 Job routing", ("Status", f"unknown ({h.HOST_LABEL} is {state})"),
                                                "The rules are kept on the host; /wake, then /routes."))
    if not is_owner(user_id):  # routing is the owner's alone, like every approval
        activity.record("routes", op, "refused", None, h.who(user_id), said, dict(details, reason="not the owner"))
        return h.telegram_reply(chat_id, notice("⛔ Not allowed", "Only the owner can change job routing."))
    key = approval_key()
    if not key or not str(user_id).isdigit():
        activity.record("routes", op, "failed", None, h.who(user_id), said,
                        dict(details, reason="approvals aren't set up"))
        return h.telegram_reply(chat_id, notice("❌ Routing not changed", ("Reason", "approvals aren't set up"),
                                                "Run make email-approval-key on the laptop."))
    now = int(time.time())
    token = {"v": 1, "act": "routes", "op": op, "kind": kind, "agent": agent, "account": account if agent else "",
             "n": secrets.token_hex(16), "iat": now, "exp": now + APPROVAL_TTL, "u": str(user_id)}
    token["sig"] = sign(key, token)
    activity.record("routes", op, "approved", None, h.who(user_id), said, details)
    print(f"routes {op} {kind} by {user_id}")
    note = h.queue_for_bridge({"routes_approval": token, "chat_id": chat_id, "user_id": user_id, "text": ""})
    return h.telegram_reply(chat_id, note) if note else h.http(200, "ok")  # running: the host confirms
