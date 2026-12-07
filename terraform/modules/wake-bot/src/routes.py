"""Owner-only signed routing commands for the host and read-only routing status."""

import hashlib
import hmac
import re
import secrets
import time

import activity
import destinations
import handler as h
from email_approval import APPROVAL_TTL, approval_key, is_owner
from tgfmt import notice

COMMAND_DOMAIN = "ra-routes-command/v1"
KINDS = ("email", "task", "followup", "dev")
ACCOUNTS = ("main", "alt")
AGENT_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
USAGE = ("/routes, /routes set KIND DESTINATION, /routes reset KIND|all, "
         "/routes set chain ID …|empty, /routes reset chain")
CHAIN_LINE = "IDs: claude-alt, codex-alt, claude-main, deepseek-flash, deepseek-pro, codex-main, local."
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
    if words[:2] == ["set", destinations.CHAIN] and len(words) > 2:
        try:
            return "set", destinations.CHAIN, destinations.chain_argument(words[2:]), ""
        except ValueError:
            return None
    if len(words) == 4 and words[0] == "set" and words[1] in KINDS and words[2] == "deepseek":
        alias = {"flash": "deepseek-flash", "pro": "deepseek-pro"}.get(words[3])
        if alias:
            return "set", words[1], alias, ""
    if words[0] == "set" and len(words) in (3, 4) and words[1] in KINDS and AGENT_RE.fullmatch(words[2]) \
            and (len(words) == 3 or words[3] in ACCOUNTS):
        return "set", words[1], words[2], words[3] if len(words) == 4 else ""
    if words[0] == "reset" and len(words) == 2 and words[1] in (*KINDS, "all", destinations.CHAIN):
        return "reset", words[1], "", ""
    return None


def cmd_routes(text, chat_id, user_id):
    parsed = parse(text)
    if parsed is None:
        return h.telegram_reply(chat_id, notice("❓ Unknown /routes option", ("Usage", USAGE), KINDS_LINE, CHAIN_LINE))
    op, kind, agent, account = parsed
    said = f"/routes {op} {kind} {agent} {account if agent else ''}".strip()
    details = ({"kind": kind, "chain": agent.split(",") if agent else []} if kind == destinations.CHAIN
               else {"kind": kind or None, "agent": agent or None, "account": account or None})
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
