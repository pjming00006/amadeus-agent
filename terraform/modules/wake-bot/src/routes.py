"""Owner-only signed routing commands for the host and read-only routing status."""

import hashlib
import hmac
import secrets
import shlex
import time

import activity
import destinations
import handler as h
from email_approval import APPROVAL_TTL, approval_key, is_owner
from tgfmt import notice

COMMAND_DOMAIN = "ra-routes-command/v1"
KINDS = ("email", "task", "followup", "dev")
RULE_KINDS = (*KINDS, destinations.CHAT)
USAGE = ("/routes, /routes set KIND PROFILE [down|top|none], /routes set chat down|top|none, "
         "/routes reset KIND|chat|all, /routes set chain ID …|empty, /routes reset chain")
CHAIN_LINE = "IDs: claude-alt, codex-alt, claude-main, deepseek-flash, deepseek-pro, codex-main, local."
KINDS_LINE = "Kinds: email (fresh email turns), task, followup, dev (new dev jobs)."


def signing_input(t):
    """Same as command_signing_input() in host/bin/ra-routes."""
    return "\n".join([COMMAND_DOMAIN, t["act"], t["op"], t["kind"], t["agent"], t["account"], t["n"], str(t["iat"]),
                      str(t["exp"]), t["u"], *([t["mode"]] if "mode" in t else [])]).encode()


def sign(key, token):
    return hmac.new(key, signing_input(token), hashlib.sha256).hexdigest()


def parse(text):
    """Return (operation, kind, destination, account, mode) for a valid command."""
    try:
        words = shlex.split(text)[1:]
    except ValueError:
        return None
    words[:2] = [word.lower() for word in words[:2]]
    if not words or words == ["status"]:
        return "status", "", "", "", ""
    if words[0] == "reset" and len(words) == 2 and words[1] in (*RULE_KINDS, "all", destinations.CHAIN):
        return "reset", words[1], "", "", ""
    if words[0] != "set" or len(words) < 3:
        return None
    kind, args = words[1], words[2:]
    try:
        if kind == destinations.CHAIN:
            return "set", kind, destinations.chain_argument([arg.lower() for arg in args]), "", ""
        if kind in RULE_KINDS:
            # Keep old one-word IDs and login shorthands case-insensitive.
            normalized = [arg.lower() for arg in args]
            if len(args) > 1 and normalized[-1] in destinations.FALLBACK_MODES:
                args[-1] = normalized[-1]
            if (kind == destinations.CHAT or destinations.ID.fullmatch(normalized[0])
                    and (len(args) == 1 or normalized[1] in (*destinations.FALLBACK_MODES,
                                                             "main", "alt", "flash", "pro"))):
                args = normalized
            return "set", kind, *destinations.route_argument(kind, args)
    except ValueError:
        pass
    return None


def cmd_routes(text, chat_id, user_id):
    parsed = parse(text)
    if parsed is None:
        return h.telegram_reply(chat_id, notice("❓ Unknown /routes option", ("Usage", USAGE), KINDS_LINE, CHAIN_LINE))
    op, kind, agent, account, mode = parsed
    said = " ".join(filter(None, ("/routes", op, kind, agent, account, mode)))
    details = ({"kind": kind, "chain": agent.split(",") if agent else []} if kind == destinations.CHAIN
               else {"kind": kind or None, "agent": agent or None, "account": account or None})
    if mode:
        details["mode"] = mode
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
    if mode:
        token["mode"] = mode
    token["sig"] = sign(key, token)
    activity.record("routes", op, "approved", None, h.who(user_id), said, details)
    print(f"routes {op} {kind} by {user_id}")
    note = h.queue_for_bridge({"routes_approval": token, "chat_id": chat_id, "user_id": user_id, "text": ""})
    return h.telegram_reply(chat_id, note) if note else h.http(200, "ok")  # running: the host confirms
