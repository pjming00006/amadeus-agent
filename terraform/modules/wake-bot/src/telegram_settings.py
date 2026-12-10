"""Owner commands and approval cards for runtime settings."""

import re
import time

from botocore.exceptions import BotoCoreError, ClientError

import activity
from activity_event import valid_trace_id
import email_approval as approval
import handler as h
import owner_decision
from ra_common import user_settings
import settings_runtime
from tgfmt import BUTTON, notice, title_entities

REGISTRY = user_settings.REGISTRY
NONCE = re.compile(r"[0-9a-f]{32}")
CALLBACK = re.compile(r"settings:([ad]):([0-9a-f]{32}):([A-Za-z0-9_-]{12})")
STORE_ERRORS = (BotoCoreError, ClientError, OSError, KeyError, TypeError)
LABELS = {"a": BUTTON["apply"], "d": BUTTON["discard"]}
UNAVAILABLE = "Settings storage is unavailable."


def record(action, outcome, actor, *, setting=None, request_id=None, trace_id=None, origin=None, reason=None):
    activity.record("settings", action, outcome, request_id, actor, details={
        "setting": setting, "trace_id": trace_id or activity.new_trace_id(),
        "origin_trace_id": origin, "reason": reason,
    })


def changed(key, value):
    return f"✅ {REGISTRY[key].label} set to {value}"


def verified_webhook(headers):
    return h.same(headers.get("x-telegram-bot-api-secret-token"), approval.webhook_secret_now())


def command(text, chat, user, date, update_id, headers):
    args = text.split()[1:]
    action = "set" if args else "show"
    key = args[1] if len(args) == 3 and args[1] in REGISTRY else None
    outcome, reason = "done", None
    owner = approval.is_owner(user)
    if not owner:
        outcome, reason = "refused", "not_owner"
        reply = notice("⛔ Not authorized")
    elif args and not verified_webhook(headers):
        record(action, "refused", h.who(user), setting=key, reason="unauthenticated")
        return h.http(401, "unauthorized")
    else:
        try:
            store = settings_runtime.store()
            if not args:
                reply = notice("⚙️ User settings", *((REGISTRY[name].label, f"{value} ({source})")
                                                    for name, (value, source) in store.snapshot().items()))
            else:
                if len(args) != 3 or args[0] != "set":
                    raise ValueError("Use /settings set timezone <IANA name>.")
                if type(date) is not int or type(update_id) is not int:
                    raise ValueError("Send the settings command again.")
                store.set(args[1], args[2], (date, update_id))
                reply = changed(args[1], args[2])
        except ValueError as exc:
            outcome, reason = "refused", "conflict" if isinstance(exc, user_settings.Conflict) else "invalid_command"
            reply = (notice("❌ Settings not changed", ("Reason", str(exc))) if args
                     else notice("❌ Settings unavailable", ("Reason", UNAVAILABLE)))
        except STORE_ERRORS:
            outcome, reason = "failed", "storage_unavailable"
            reply = notice("❌ Settings unavailable", ("Reason", UNAVAILABLE))
    record(action, outcome, h.who(user) if owner else "system", setting=key, reason=reason)
    return h.telegram_reply(chat, reply)


def preview(key, proposal):
    return notice("⚙️ Apply setting change?", ("Setting", REGISTRY[key].label),
                  ("Current", proposal["current"]), ("Proposed", proposal["value"]))


def button_token(action, key, proposal, chat):
    return {"a": action, "id": proposal["id"], "setting": key, "exp": proposal["expires"],
            "u": str(chat), "p": approval.preview_sha(preview(key, proposal))}


def callback_data(signing_key, action, key, proposal, chat):
    sig = owner_decision.sign("settings_button", signing_key, button_token(action, key, proposal, chat))
    return f"settings:{action}:{proposal['id']}:{sig}"


def propose(request):
    """Direct invocation from the root tool can only stage a request."""
    key = request.get("setting") if isinstance(request, dict) else None
    key = key if isinstance(key, str) and key in REGISTRY else None
    trace_id = valid_trace_id(request.get("trace_id")) if isinstance(request, dict) else None
    request_id = request.get("id") if isinstance(request, dict) else None
    request_id = request_id if isinstance(request_id, str) and NONCE.fullmatch(request_id) else None

    def finish(outcome, reason=None, error=None):
        record("propose", outcome, "agent", setting=key, request_id=request_id, trace_id=trace_id, reason=reason)
        return {"ok": error is None, "error": error}

    try:
        signing_key, now = approval.approval_key(), int(time.time())
        if not signing_key or not owner_decision.verify("settings_request", signing_key, request):
            return finish("refused", "unsigned", "The settings request could not be verified.")
        issued = request.get("issued")
        age = (time.time_ns() - issued) / 10**9 if type(issued) is int else None
        if not (request_id and age is not None and -30 <= age < user_settings.REQUEST_TTL):
            return finish("refused", "expired", "The settings request is out of date.")
        chat = approval.owner_chat()
        if not chat:
            return finish("refused", "no_owner", "The owner's private chat is unavailable.")
        proposal = settings_runtime.store().stage(key, request.get("value"), request_id, issued, now, trace_id)
    except ValueError as exc:
        return finish("refused", "conflict" if isinstance(exc, user_settings.Conflict) else "invalid_request", str(exc))
    except STORE_ERRORS:
        return finish("failed", "storage_unavailable", UNAVAILABLE)

    text = preview(key, proposal)
    try:
        sent = h.telegram_answer("sendMessage", chat_id=chat, text=text, entities=title_entities(text),
                                 reply_markup={"inline_keyboard": [[
                                     {"text": label, "callback_data": callback_data(signing_key, action, key,
                                                                                   proposal, chat)}
                                     for action, label in LABELS.items()]]})
    except Exception:  # noqa: BLE001 (an ambiguous send may have delivered a usable card)
        sent = None
    if not (sent or {}).get("ok"):
        return finish("failed", "card_delivery_failed", "Could not post the settings card.")
    return finish("proposed")


def valid_card(msg, data, action, key, proposal, chat, sig):
    text = msg.get("text")
    if not isinstance(text, str) or approval.normalize(text) != approval.normalize(preview(key, proposal)):
        return False
    labels = approval.tapped_labels(msg, data)
    if labels != [LABELS[action]]:
        return False
    if any(entity not in title_entities(text) and entity.get("type") not in approval.AUTO_ENTITIES
           for entity in msg.get("entities") or []):
        return False
    signing_key = approval.approval_key()
    return signing_key and owner_decision.verify(
        "settings_button", signing_key, dict(button_token(action, key, proposal, chat), sig=sig))


def handle_callback(cq, headers):
    user, msg, chat = h.callback_parts(cq)
    data = cq.get("data") or ""
    match = CALLBACK.fullmatch(data)
    key, proposal = None, {}
    owner = approval.is_owner(user)
    action = "apply" if match and match[1] == "a" else "discard" if match else "tap"

    def finish(outcome, text, reason=None):
        trace_id = activity.new_trace_id()
        record(action, outcome, h.who(user) if owner else "system", setting=key, request_id=match and match[2],
               trace_id=trace_id, origin=proposal.get("trace_id"), reason=reason)
        if outcome not in ("approved", "discarded"):
            return h.answer_ok(cq, text)
        h.answer_callback(cq, text)
        return h.append_result(chat, msg, text)

    if not owner or str(chat) != str(approval.owner_chat()):
        return finish("refused", "Not allowed.", "not_owner")
    if not match:
        return finish("refused", "This settings card is no longer valid.", "invalid_card")
    if not verified_webhook(headers):
        return finish("refused", "Not allowed.", "unauthenticated")
    try:
        store = settings_runtime.store()
        state, etag = store.read()
        for name, pending in state.get("pending", {}).items():
            if name in REGISTRY and pending["id"] == match[2]:
                key, proposal = name, pending
                break
        if (key is None or proposal["expires"] <= time.time()
                or store.snapshot(state)[key][0] != proposal["current"]
                or not valid_card(msg, data, match[1], key, proposal, chat, match[3])):
            return finish("refused", "This settings card is no longer valid.", "invalid_card")
        store.decide(state, etag, key, action == "apply", int(time.time()))
    except user_settings.Conflict:
        return finish("refused", "Settings changed. Open /settings to check the current value.", "conflict")
    except (*STORE_ERRORS, ValueError):
        return finish("failed", UNAVAILABLE, "storage_unavailable")
    if action == "apply":
        return finish("approved", changed(key, proposal["value"]))
    return finish("discarded", "🗑 Change discarded")
