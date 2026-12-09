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
         "/routes reset KIND|chat|all, /routes set chain PROFILE …|empty, /routes reset chain")
CHAIN_LINE = "Use /profiles to find names and IDs."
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
            return "set", kind, destinations.chain_argument(args), "", ""
        if kind in RULE_KINDS:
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


def cmd_profiles(text, chat_id, user_id):
    trace_id = activity.new_trace_id()

    def record(outcome, reason=None):
        activity.record("routes", "profile_request" if words else "profiles", outcome, actor=h.who(user_id),
                        details={"trace_id": trace_id, "reason": reason})

    try:
        words = shlex.split(text)[1:]
    except ValueError:
        words = ["invalid"]
    if not is_owner(user_id):
        record("refused", "not_owner")
        return h.telegram_reply(chat_id, notice("⛔ Owner only"))
    body = {"chat_id": chat_id, "user_id": user_id, "text": "", "trace_id": trace_id}
    if not words:
        body["profiles_status"] = True
    elif (len(words) == 3 and words[0] in ("create", "rename")
          and all(destinations.valid_profile_name(word) for word in words[1:])):
        key = approval_key()
        if not key or not str(user_id).isdigit():
            record("failed", "missing_approval_key")
            return h.telegram_reply(chat_id, notice("❌ Profile request failed", "Approval is unavailable."))
        now = int(time.time())
        token = {"v": 1, "act": "profiles", "op": words[0], "source": words[1], "name": words[2],
                 "n": secrets.token_hex(16), "iat": now, "exp": now + APPROVAL_TTL, "u": str(user_id)}
        token["sig"] = hmac.new(key, destinations.profile_command_input(token), hashlib.sha256).hexdigest()
        body["routes_approval"] = token
    else:
        record("refused", "invalid_command")
        return h.telegram_reply(chat_id, notice("❓ Profile commands", "/profiles",
                                                "/profiles create PROFILE NAME", "/profiles rename PROFILE NAME"))
    if not h.CHAT_QUEUE_URL:
        record("failed", "missing_chat_queue")
        return h.telegram_reply(chat_id, notice("⚠️ Chat queue unavailable"))
    try:
        note = h.queue_for_bridge(body)
    except Exception:
        record("failed", "dispatch_failed")
        raise
    record("started")
    return h.telegram_reply(chat_id, note) if note else h.http(200, "ok")
