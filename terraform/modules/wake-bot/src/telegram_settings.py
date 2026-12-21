"""Owner commands and approval cards for runtime settings."""

import re
import time

from botocore.exceptions import BotoCoreError, ClientError

import activity
import cards
from activity_event import valid_trace_id
import email_approval as approval
import handler as h
import owner_decision
from ra_common import user_settings
from ra_common.text import Detailed
import settings_runtime
from tgfmt import BUTTON, notice

REGISTRY = user_settings.REGISTRY
NONCE = re.compile(r"[0-9a-f]{32}")
SIGNATURE = re.compile(r"[A-Za-z0-9_-]{12}")
STORE_ERRORS = (BotoCoreError, ClientError, OSError, KeyError, TypeError)
LABELS = {"a": BUTTON["apply"], "d": BUTTON["discard"]}
UNAVAILABLE = "Settings storage is unavailable."


def record(action, outcome, actor, *, setting=None, request_id=None, trace_id=None, origin=None, reason=None):
    activity.record("settings", action, outcome, request_id, actor, details={
        "setting": setting, "trace_id": trace_id or activity.new_trace_id(),
        "origin_trace_id": origin, "reason": reason,
    })


def changed(key, value):
    spec = REGISTRY[key]
    if spec.scope:
        return notice("✅ Quota changed", ("Setting", key), ("Limit", user_settings.limit_text(key, value)))
    return f"✅ {spec.label} set to {value}"


def verified_webhook(headers):
    """A command's webhook request carries the current secret (re-read; taps use cards.authentic)."""
    import telegram_cards  # commands arrive through Telegram's webhook entry with its headers
    return telegram_cards.authentic_request(headers)


def command(text, chat, user, date, update_id, headers):
    args = text.split()[1:]
    show_limits = args == ["limits"]
    action = "set" if args and not show_limits else "show"
    key = args[1] if len(args) == 3 and args[1] in REGISTRY else None
    outcome, reason = "done", None
    owner = approval.is_owner(user)
    if not owner:
        outcome, reason = "refused", "not_owner"
        reply = notice("⛔ Not authorized")
    elif action == "set" and not verified_webhook(headers):
        record(action, "refused", h.who(user), setting=key, reason="unauthenticated")
        return h.http(401, "unauthorized")
    else:
        try:
            store = settings_runtime.store()
            if show_limits:
                quotas = user_settings.limit_lines(store.snapshot(), compact=True)
                summary = notice("⚙️ Operational limits", ("Editable quotas", len(quotas)),
                                 "Edit a quota with /settings set SETTING VALUE.",
                                 "See details for current values, setting names and read-only ceilings.")
                reply = Detailed.build(summary, "\n\n".join(quotas) + "\n\nSystem ceilings (read-only)\n"
                                       + "\n".join(user_settings.SYSTEM_CEILINGS))
            elif not args:
                reply = notice("⚙️ User settings", *store.preferences(),
                               "See /settings limits for operational quotas.")
            else:
                if len(args) != 3 or args[0] != "set":
                    raise ValueError("Use /settings set SETTING VALUE. See /settings limits for quotas.")
                if type(date) is not int or type(update_id) is not int:
                    raise ValueError("Send the settings command again.")
                value = user_settings.parse(args[1], args[2])
                store.set(args[1], value, (date, update_id))
                reply = changed(args[1], value)
        except user_settings.CommitmentConflict as exc:
            outcome, reason = "refused", "commitment_conflict"
            reply = notice("❌ Settings not changed", ("Reason", str(exc)))
        except ValueError as exc:
            outcome, reason = "refused", "conflict" if isinstance(exc, user_settings.Conflict) else "invalid_command"
            reply = (notice("❌ Settings not changed", ("Reason", str(exc))) if action == "set"
                     else notice("❌ Settings unavailable", ("Reason", UNAVAILABLE)))
        except STORE_ERRORS:
            outcome, reason = "failed", "storage_unavailable"
            reply = notice("❌ Settings unavailable", ("Reason", UNAVAILABLE))
    record(action, outcome, h.who(user) if owner else "system", setting=key, reason=reason)
    return cards.answer(chat, reply)


def preview(key, proposal):
    spec = REGISTRY[key]
    if proposal.get("reset"):
        return notice("⚙️ Restore default?", ("Setting", key if spec.scope else spec.label),
                      ("Scope", spec.scope), ("Current", proposal["current"]), ("Default", proposal["value"]),
                      ("Takes effect", spec.effective), "Remove the saved value and follow future defaults.")
    return notice("⚙️ Apply setting change?", ("Setting", key if spec.scope else spec.label),
                  ("Scope", spec.scope), ("Current", proposal["current"]), ("Proposed", proposal["value"]),
                  ("Takes effect", spec.effective))


def button_token(action, key, proposal, chat):
    return {"a": action, "id": proposal["id"], "setting": key, "exp": proposal["expires"],
            "u": str(chat), "p": approval.preview_sha(preview(key, proposal))}


def button(signing_key, action, key, proposal, chat):
    sig = owner_decision.sign("settings_button", signing_key, button_token(action, key, proposal, chat))
    return cards.Action(LABELS[action], "settings", action, proposal["id"], sig)


def propose(request):
    """Verify the root attestation, then enforce the local registry before any write."""
    key = request.get("setting") if isinstance(request, dict) else None
    key = key if isinstance(key, str) and key in REGISTRY else None
    trace_id = valid_trace_id(request.get("trace_id")) if isinstance(request, dict) else None
    request_id = request.get("id") if isinstance(request, dict) else None
    request_id = request_id if isinstance(request_id, str) and NONCE.fullmatch(request_id) else None

    action = "propose"

    def finish(outcome, reason=None, error=None):
        record(action, outcome, "agent", setting=key, request_id=request_id, trace_id=trace_id, reason=reason)
        if error is not None:
            return {"ok": False, "error": error, "status": outcome}
        return {"ok": True, "status": "applied" if outcome == "done" else "waiting", "id": request_id}

    try:
        signing_key, now = approval.approval_key(), int(time.time())
        if not signing_key or not owner_decision.verify("settings_request", signing_key, request):
            return finish("refused", "unsigned", "The settings request could not be verified.")
        issued = request.get("issued")
        age = (time.time_ns() - issued) / 10**9 if type(issued) is int else None
        if not (request_id and age is not None and -30 <= age < user_settings.REQUEST_TTL):
            return finish("refused", "expired", "The settings request is out of date.")
        if not approval.owner_id():
            return finish("refused", "no_owner", "The owner is unavailable.")
        reset = request.get("reset") is True
        fields = {"setting", "reset" if reset else "value", "id", "issued", "trace_id", "sig"}
        value = user_settings.RESET if reset else request.get("value")
        if reset:
            action = "propose_reset"
        if set(request) == fields | {"owner_order", "base_etag"}:
            action = "direct_reset" if reset else "direct"
            settings_runtime.store().apply_direct(
                key, value, request["owner_order"], request_id, issued, request["base_etag"], now)
            return finish("done")
        if set(request) != fields:
            return finish("refused", "invalid_request", "Invalid settings request.")
        chat = approval.owner_chat()
        if not chat:
            return finish("refused", "no_owner", "The owner's private chat is unavailable.")
        proposal = settings_runtime.store().stage(key, value, request_id, issued, now, trace_id)
    except ValueError as exc:
        return finish("refused", "conflict" if isinstance(exc, user_settings.Conflict) else "invalid_request", str(exc))
    except STORE_ERRORS:
        return finish("failed", "storage_unavailable", UNAVAILABLE)

    card = cards.Card(chat, preview(key, proposal),
                      (tuple(button(signing_key, action, key, proposal, chat) for action in LABELS),), cards.TITLED)
    try:
        sent = cards.try_send(card).ok
    except Exception:  # noqa: BLE001 (an ambiguous send may have delivered a usable card)
        sent = False
    if not sent:
        return finish("failed", "card_delivery_failed", "Could not post the settings card.")
    return finish("proposed")


def valid_card(tap, key, proposal):
    text = tap.text
    if text is None or approval.normalize(text) != approval.normalize(preview(key, proposal)):
        return False
    if tap.labels != (LABELS[tap.action],) or tap.markup == cards.FORMATTED:
        return False
    signing_key = approval.approval_key()
    return signing_key and owner_decision.verify(
        "settings_button", signing_key, dict(button_token(tap.action, key, proposal, tap.destination), sig=tap.token))


def handle_callback(tap):
    user, chat = tap.actor, tap.destination
    match = (tap.kind == "settings" and tap.action in LABELS and bool(NONCE.fullmatch(tap.request_id))
             and bool(SIGNATURE.fullmatch(tap.token)))
    key, proposal = None, {}
    owner = approval.is_owner(user)
    action = "apply" if match and tap.action == "a" else "discard" if match else "tap"

    def finish(outcome, text, reason=None):
        trace_id = activity.new_trace_id()
        record(action, outcome, h.who(user) if owner else "system", setting=key,
               request_id=tap.request_id if match else None,
               trace_id=trace_id, origin=proposal.get("trace_id"), reason=reason)
        if outcome not in ("approved", "discarded") and reason != "commitment_conflict":
            return cards.ack(tap, text)
        cards.toast(tap, text.splitlines()[0])
        return cards.finish(tap, text)

    if not owner or str(chat) != str(approval.owner_chat()):
        return finish("refused", "Not allowed.", "not_owner")
    if not match:
        return finish("refused", "This settings card is no longer valid.", "invalid_card")
    if not cards.authentic(tap):
        return finish("refused", "Not allowed.", "unauthenticated")
    try:
        store = settings_runtime.store()
        state, etag = store.read()
        for name, pending in state.get("pending", {}).items():
            if name in REGISTRY and pending["id"] == tap.request_id:
                key, proposal = name, pending
                break
        if (key is None or proposal["expires"] <= time.time()
                or store.effective(key, state)[0] != proposal["current"]
                or not valid_card(tap, key, proposal)):
            return finish("refused", "This settings card is no longer valid.", "invalid_card")
        if proposal.get("reset"):
            action += "_reset"
        store.decide(state, etag, key, tap.action == "a", int(time.time()))
    except user_settings.CommitmentConflict as exc:
        return finish("refused", notice("❌ Settings not changed", ("Reason", str(exc))), "commitment_conflict")
    except user_settings.Conflict:
        return finish("refused", "Settings changed. Open /settings to check the current value.", "conflict")
    except (*STORE_ERRORS, ValueError):
        return finish("failed", UNAVAILABLE, "storage_unavailable")
    if action == "apply_reset":
        return finish("approved", notice("✅ Default restored", ("Setting", key), ("Default", proposal["value"])))
    if action == "apply":
        return finish("approved", changed(key, proposal["value"]))
    return finish("discarded", "🗑 Change discarded")
