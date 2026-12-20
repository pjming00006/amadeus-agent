"""Owner approval cards for emails to people off the ra-email allowlist (host/bin/ra-email), and the cards below.

Cards go out and taps come back through the neutral port (cards.py; Telegram adapter: telegram_cards.py).

The host's root-only `ra-email` freezes such an email as a draft and asks this function to show it:
  {"email_proposal": {"id", "hash", "text", "chat"?}}  direct invoke: send `text` (the draft's preview, rendered
                                               on the host) to the owner with Send / Send + Allow To 7 Days /
                                               Discard buttons ("email:<s|a|d>:<id>:<hash>"); "allow": false
                                               (every To address is allowlisted already) leaves out the last one
  {"email_notice": {"text", "chat"?}}          direct invoke: the outcome after a send, for the owner

A tap (handle_callback; the webhook secret and the user ID are already checked) on a button whose label is
the one handle_proposal gives that action (KINDS "buttons"; the agent, with the bot token, could relabel
buttons or put them under its own messages) is signed here with the approval key, an SSM SecureString under
SECRETS_PREFIX that only this function's role can read (the host role is denied it explicitly, see chat.tf),
and queued for the host like a chat message (waking it):
  {"email_approval": {"v": 1, "id", "h", "a": send|allow|discard, "exp", "p", "u", "sig"}}
`p` is the sha256 of the text of the message the owner tapped under, as Telegram reports it, so the host
can check the owner saw exactly this draft's preview. The agent can invoke this function and use the bot
token, so it could show the owner any text with any buttons; it can't make the signature, and a text that
isn't the draft's own preview fails on the host. Threat model: docs/ARCHITECTURE.md, "Email to anyone else".

/sendas (cmd_sendas, handle_sendas_callback): who external mail is From, the bot's address or the owner's
alias (registered from an SSM shell only). The command answers with Bot / Me buttons ("sendas:<bot|me>");
the current setting is reported by the host's bridge below it if the host runs (labelled as such: the
agent controls the bridge, so it's display only). A tap is accepted only if the tapped button's own label
is that mode's label (the agent, with the bot token, could otherwise put "Bot" on a "me" button), then
signed in its own domain and queued like an approval:
  {"email_approval": {"v": 1, "act": "set_from", "mode", "n", "iat", "exp", "u", "sig"}}
Root ra-email checks it, uses the nonce once, refuses taps older than the last change, and confirms.

Activity log: every tap here records one event (activity.py): approved / discarded (the host records what
happened next), or refused / failed with why.

Google Drive shares (host/bin/ra-drive) use the same mechanism and key, in their own signing domain:
  {"drive_proposal": {"id", "hash", "text"}}   direct invoke: show the share request with Share / Discard
                                               ("drive:<s|d>:<id>:<hash>")
  {"drive_notice": {"text"}}                   direct invoke: the outcome, for the owner
  tap -> {"drive_approval": {"v": 1, "id", "h", "a": share|discard, "exp", "p", "u", "sig"}} for the host,
  which runs `ra-drive --approval`.

Apps with secrets (host/bin/ra-app: a new pinned commit, or an approve verb's apply step) the same way, in their
own signing domain:
  {"app_proposal": {"id", "hash", "text"}}     direct invoke: show the request with Approve / Discard
                                               ("app:<a|d>:<id>:<hash>")
  {"app_notice": {"text"}}                     direct invoke: the outcome, for the owner
  tap -> {"app_approval": {"v": 1, "id", "h", "a": approve|discard, "exp", "p", "u", "sig"}} for the host,
  which runs `ra-app --approval`.

Which chat (approval_chat): every proposal and notice may carry "chat", the Telegram chat the owner asked from
(RA_CHAT_ID on the host; the tool stores it with the request so the outcome notice follows). The agent sets its own
environment, so it's untrusted: the message goes there only if it's a group with the owner in it and no one else
but the bot (cards.route; the Telegram adapter asks Telegram). Otherwise (any private chat, even another allowlisted user's), or
when a check fails, it goes to the owner's private chat (owner_chat); a group with other people in it gets a short
notice that the approval went there, without any of the request. Only the owner's taps count (is_owner: the first
ALLOWED_USER_IDS entry; other allowlisted users may chat, never approve), in either chat.

Google Calendar changes (host/bin/ra-calendar: add, move or delete one event) the same way, in their own signing
domain:
  {"calendar_proposal": {"id", "hash", "text"}}  direct invoke: show the request with Approve / Discard
                                                 ("calendar:<a|d>:<id>:<hash>")
  {"calendar_notice": {"text"}}                  direct invoke: the outcome, for the owner
  tap -> {"calendar_approval": {"v": 1, "id", "h", "a": approve|discard, "exp", "p", "u", "sig"}} for the host,
  which runs `ra-calendar --approval`.

Home-line page opens over the browser's budget (host/bin/ra-homeline; the /homeline switch is in homeline.py) the
same way, in their own signing domain:
  {"homeline_proposal": {"id", "hash", "text"}}  direct invoke: show "Open … via the home line?" with Approve /
                                                 Discard ("homeline:<a|d>:<id>:<hash>")
  tap -> {"homeline_approval": {"v": 1, "id", "h", "a": approve|discard, "exp", "p", "u", "sig"}} for the host,
  which runs `ra-homeline --approval` (the bridge sends its outcome line).

Job routing proposals (host/bin/ra-routes propose: an agent asks to route fresh email turns, tasks, follow-ups or
new dev jobs elsewhere; the owner's own /routes is in routes.py) the same way, in their own signing domain:
  {"routes_proposal": {"id", "hash", "text", "chat"?}}  direct invoke: show "Change job routing?" with Approve /
                                                         Discard ("routes:<a|d>:<id>:<hash>")
  tap -> {"routes_approval": {"v": 1, "id", "h", "a": approve|discard, "exp", "p", "u", "sig"}} for the host,
  which runs `ra-routes --approval` (the bridge sends its outcome line).
"""

import hashlib
import json
import re
import secrets
import time
import unicodedata

import activity
import cards
from ra_common.text import Detailed, clip_units
import chats
import handler as h
import owner_decision
from activity_event import valid_trace_id
from chat.chat_delivery import REASONS, note as delivery_note, with_note
from peer_keyboard import FALLBACK_PREFIX, OLD_LABELS as PEER_OLD_LABELS, RESUME_BUTTONS
from ra_common import EMAIL_QUOTA_FOOTER, user_settings
from tgfmt import BUTTON, notice

KEY_NAME = "email-approval-key"
ID_RE = re.compile(r"[0-9a-f]{12}")
HASH_RE = re.compile(r"[0-9a-f]{32}")
ACTIONS = {"s": "send", "a": "allow", "d": "discard"}
DRIVE_ACTIONS = {"s": "share", "d": "discard"}
APP_ACTIONS = {"a": "approve", "d": "discard"}
CALENDAR_ACTIONS = {"a": "approve", "d": "discard"}
HOMELINE_ACTIONS = {"a": "approve", "d": "discard"}
ROUTES_ACTIONS = {"a": "approve", "d": "discard"}
APPROVAL_TTL = user_settings.APPROVAL_HOUR  # the host checks the same bound (ra-email APPROVAL_TTL)
MAIL_FALLBACK_FOOTER = re.compile(
    re.escape(FALLBACK_PREFIX)
    + r'mail chat(?: "[^"\r\n]{1,64}")? is not usable '
    + r'\((?:bot removed|owner not in it|group moved to a new id|cannot post|check failed)\); '
    + r'Run /mailchat here in the (?:new )?group with just you and the bot\.'
)
TG_MAX = 4096


def normalize(text):
    """What both sides hash: NFC, whitespace runs collapsed (Telegram trims and may rewrite line ends).
    Same as normalize_preview() in host/rootlib/ra_common/approval.py."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def preview_sha(text):
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def approval_key():
    """The shared key, read on every tap (taps are rare; a rotated key works at once). None: not set up."""
    v = h.ssm_value(f"{h.SECRETS_PREFIX}/{KEY_NAME}")
    if v is None:
        return None
    try:
        key = bytes.fromhex(v.strip())
    except ValueError:
        return None
    return key if len(key) >= 32 else None


def owner_id():
    """The owner: the first allowlisted user id, as opaque text (any platform's), or None."""
    ids = h.allowed_user_ids()
    return ids[0] if ids else None


def owner_chat():
    """The owner's private Telegram chat, as the Telegram adapter names it (a private chat's ID is the user's ID),
    for the approvals that answer a bare Telegram chat id. None when there is no owner or the owner's id isn't a
    Telegram id."""
    destination = chats.parse(owner_id(), chats.DEFAULT_PLATFORM)
    return destination.chat_id if destination else None


def is_owner(user_id):
    """Whether a tap (or a signed command) comes from the owner: approvals are theirs alone, not any allowlisted
    user's (the owner's decision of 2026-12-02). Ids compare as text, on every platform."""
    owner = owner_id()
    return owner is not None and str(user_id) == owner


def approval_route(asked):
    """The request's destination, group to notify, and a reason if its group check failed (cards.route)."""
    return cards.route(asked, owner_chat())


def approval_chat(asked):
    """For a live proposal, use the group only when it holds the owner and the bot."""
    chat, moved_from, _ = approval_route(asked)
    return chat, moved_from


tell_moved = cards.tell_moved


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def send_routed(card, *, asked, kind, reason, trace_id, separate_line=None):
    """Send an approval card (cards.send -> Sent) and record the private fallback, including refused sends."""
    if reason is None:
        return cards.send(card)
    sent = False
    trace_id = valid_trace_id(trace_id) or activity.new_trace_id()
    try:
        if separate_line:
            result = cards.send(cards.Card(card.destination, separate_line))
            if not result.ok:
                return result
        result = cards.send(card)
        sent = result.ok
        return result
    finally:
        print(json.dumps({"type": "action", "action": "approval.fallback", "trace_id": trace_id,
                          "kind": kind, "outcome": "ok" if sent else "error", "reason": reason}))
        activity.record("chat", "deliver", "failed", actor="system",
                        details={"chat": str(asked), "sent_to": str(card.destination) if sent else None,
                                 "reason": reason, "trace_id": trace_id, "daily_fallback": True})


def handle_proposal(req, kind="email"):
    """Direct invoke from the host: show a draft (email), share request (drive), app request (app) or calendar
    change (calendar) to the owner with its buttons."""
    k = KINDS[kind]
    req = req if isinstance(req, dict) else {}
    did, dh, text = req.get("id"), req.get("hash"), req.get("text")
    if not (isinstance(did, str) and ID_RE.fullmatch(did) and isinstance(dh, str) and HASH_RE.fullmatch(dh)
            and isinstance(text, str) and text.strip() and utf16_len(text) <= TG_MAX):
        return {"ok": False, "error": f"bad {kind}_proposal"}
    asked = req.get("chat")
    chat, moved_from, reason = approval_route(asked)
    if not chat:
        return {"ok": False, "error": "no Telegram user is allowlisted"}
    # An email draft whose To addresses are all allowlisted already gets no "Send + Allow To" button
    # (ra-email says so with "allow": false; the preview names the addresses it would allow).
    rows = [row for row in k["buttons"] if not (kind == "email" and req.get("allow") is False
                                                and any(letter == "a" for letter, _ in row))]
    detail = cards.detail_section(text) if req.get("detailed") is True else ""
    separate_line = None
    if reason:
        line = delivery_note(("approval", kind), reason)
        if utf16_len(text) + 1 + utf16_len(line) <= TG_MAX:
            text = f"{text}\n{line}"
        else:
            separate_line = line  # Keep a full-size preview intact and show its routing line just before it.
    card = cards.Card(chat, text, cards.actions(kind, rows, did, dh), detail=detail)
    r = send_routed(card, asked=asked, kind=kind, reason=reason, trace_id=req.get("trace_id"),
                    separate_line=separate_line)
    if not r.ok:
        return {"ok": False, "error": f"Card delivery failed: {r.error}"}
    tell_moved(moved_from)
    print(f"{kind} request {did} shown to the owner in chat {chat}")
    return {"ok": True, "message_id": r.message}


def handle_notice(req, kind="email"):
    """Direct invoke from the host: the outcome of an approval (email_notice / drive_notice / app_notice /
    calendar_notice), in the request's chat when approval_chat allows it (no group notice: the proposal gave it)."""
    req = req if isinstance(req, dict) else {}
    text, asked = req.get("text"), req.get("chat")
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "error": "bad notice"}
    chat, _, reason = approval_route(asked)
    if not chat:
        return {"ok": False, "error": "bad notice"}
    line = delivery_note(("approval", kind), reason) if reason else None
    room = TG_MAX - (1 + utf16_len(line) if line else 0)
    text = clip_units(text, room)
    detail = cards.detail_section(text) if req.get("detailed") is True else ""
    if line:
        text = with_note(text, line)
    result = send_routed(cards.Card(chat, text, style=cards.TITLED, detail=detail), asked=asked, kind=kind, reason=reason,
                         trace_id=req.get("trace_id"))
    # The bridge can only repeat a refused notice in the very same verified chat.
    if result.refused and not result.retry_after and chat == asked:
        return {"ok": False, "fallback_safe": True}
    return {"ok": result.ok}


def queue_signed(tap, queue, token, toast, *, kind=None, trace_id=None, keep=False, routing_footer=None):
    """Queue a signed token for the host like a chat message (waking it) under body key queue
    (email_approval, drive_approval, ...), acknowledge the tap and remove the card's buttons:
    unless root may allow another tap (keep=True)."""
    body = cards.bridge_body(tap, copy_buttons=kind == "email", **{queue: token})
    if routing_footer:
        body["routing_footer"] = routing_footer
    if keep:
        body["keep_approval"] = True
    if trace_id:
        body["trace_id"] = trace_id
        note = h.queue_approval(body, kind, token["id"])
    else:
        note = h.queue_for_bridge(body)

    def notify(reason, send):
        if trace_id:
            h.notify_approval(kind, token["id"], trace_id, reason, send)
        else:
            send()

    if not keep:
        notify("ack_failed", lambda: cards.toast(tap, toast))
    if note:
        notify("wake_notice_failed", lambda: cards.send(cards.Card(tap.destination, note, style=cards.TITLED)))
    if keep:
        notify("ack_failed", lambda: cards.toast(tap, toast))
        return h.http(200, "ok")
    return cards.clear(tap)


def handle_callback(tap, kind="email"):
    """Send / Send + allow / Discard under a draft, or Share / Discard under a Drive share request: sign what
    was tapped and queue it for the host. The tap's channel credential is checked again (cards.authentic)."""
    k = KINDS[kind]
    user_id, chat_id, text = tap.actor, tap.destination, tap.text
    ok = (tap.kind == kind and tap.action in k["actions"] and bool(ID_RE.fullmatch(tap.request_id))
          and bool(HASH_RE.fullmatch(tap.token)))
    action, rid = (k["actions"][tap.action], tap.request_id) if ok else ("approve", None)

    trace_id = activity.new_trace_id() if kind in ("email", "drive", "calendar", "app") else None

    def record(outcome, reason=None):
        details = {"reason": reason, "trace_id": trace_id}
        if kind == "peer":
            details["tap"] = True
        activity.record(kind, action, outcome, rid, h.who(user_id), "", details)

    if not cards.authentic(tap):
        print(f"{kind} callback with a stale or wrong webhook secret")
        record("refused", "stale webhook secret")
        return h.http(401, "unauthorized")
    if not is_owner(user_id) or not ok or not chat_id or not user_id.isdigit():
        print(f"rejected {kind} callback from {user_id}")
        record("refused", "not allowed")
        return cards.ack(tap, "Not allowed.")
    retry_footer = routing_footer = None
    if text and kind == "email":
        preview, _, footer = text.rpartition("\n")
        if preview and footer.startswith(EMAIL_QUOTA_FOOTER):
            retry_footer, text = footer, preview
    if text and tap.private:
        preview, _, footer = text.rpartition("\n")
        if kind == "peer":
            recognized = MAIL_FALLBACK_FOOTER.fullmatch(footer)
        else:
            recognized = any(footer == delivery_note(("approval", kind), reason) for reason in REASONS)
        if preview and recognized:
            routing_footer, text = footer, preview  # Root still compares the entire original preview.
    # A folded tap signs a separate digest. Neither injected line breaks in a normalized
    # preview nor a forged marker in plain-only content can authorize a different boundary.
    folded = tap.markup != cards.PLAIN
    valid_format = not folded or cards.matches_detail(tap, cards.detail_section(text))
    # The tapped button must carry the label handle_proposal gives that action: with the bot token the agent
    # could put "Discard" on a send/share/approve button, or a button on a message of its own.
    if (not text or not valid_format or (kind == "email" and (type(tap.message) is not int or tap.message <= 0))
            or not tap.label_is(*filter(None, (k["labels"][tap.action], k.get("old_labels", {}).get(tap.action))))):
        print(f"{kind} callback on a message that can't be a preview")
        record("refused", "not the request's own preview")
        return cards.ack(tap, k["not_preview"])
    if not h.CHAT_QUEUE_URL:
        record("failed", "Telegram chat isn't set up")
        return cards.ack(tap, "⚠️ Telegram chat isn't set up, so the host can't get the approval.")
    key = approval_key()
    if not key:
        record("failed", "approvals aren't set up")
        return cards.ack(tap, "Approvals aren't set up: run `make email-approval-key` on the laptop.")
    record("discarded" if action == "discard" else "approved")
    token = {"v": 1, "id": rid, "h": tap.token, "a": action, "exp": int(time.time()) + APPROVAL_TTL,
             "p": Detailed.restore(text).digest() if folded else preview_sha(text), "u": user_id}
    if kind == "email":
        # Root requires a card-specific MAC on the buttons before accepting a quota footer.
        token.update(card=f"{chat_id}:{tap.message}",
                     footer=hashlib.sha256(retry_footer.encode()).hexdigest() if retry_footer else "")
    token["sig"] = owner_decision.sign(kind, key, token)
    print(f"{kind} request {rid}: {action} approved by {user_id}")
    # A paused card or rate-limited draft can be tried again. Root consumes successful taps once.
    keep = kind in ("peer", "email")
    toast = "Checking the draft…" if kind == "email" and action != "discard" else k["results"][action]
    return queue_signed(tap, k["queue"], token, toast, kind=kind, trace_id=trace_id, keep=keep,
                        routing_footer=routing_footer if kind == "email" else None)


def handle_peer_callback(tap):
    return handle_callback(tap, "peer")


def cmd_peer(text, chat_id, user_id, date, update_id):
    """Queue a status request or sign a change from the owner."""
    if not is_owner(user_id):
        activity.record("peer", "command", "refused", actor=h.who(user_id), details={"reason": "not_owner"})
        return cards.answer(chat_id, notice("⛔ Owner only"))
    words = text.lower().split()[1:]
    op = words[0] if words else "status"
    if op == "status" and len(words) <= 1:
        body = {"peer_status": True}
    elif (op in ("off", "on", "resume") and len(words) == 2
          and re.fullmatch(r"[a-z0-9#-]{1,24}", words[1])):
        if type(date) is not int or date < 0 or type(update_id) is not int or update_id < 0:
            activity.record("peer", op, "refused", actor=h.who(user_id), details={"reason": "missing_update"})
            return cards.answer(chat_id, notice("❌ Mail request failed", "Send the command again."))
        key = approval_key()
        if not key:
            activity.record("peer", op, "failed", actor=h.who(user_id), details={"reason": "no_key"})
            return cards.answer(chat_id, notice("❌ Approvals unavailable", "Run make email-approval-key."))
        now = int(time.time())
        token = {"v": 2, "act": "peer", "op": op, "arg": words[1], "n": secrets.token_hex(16),
                 "order": f"{date}:{update_id}", "iat": now, "exp": now + APPROVAL_TTL, "u": user_id}
        token["sig"] = owner_decision.sign("peer_command", key, token)
        body = {"peer_approval": token}
    else:
        return cards.answer(chat_id, notice("❓ Unknown /peer option",
                            "Use /peer status, /peer off NAME|all, /peer on NAME or /peer resume RA-123."))
    try:
        note = h.queue_for_bridge(h.bridge_message(chat_id, user_id, "", **body))
    except Exception as e:  # noqa: BLE001
        activity.record("peer", op, "failed", actor=h.who(user_id), details={"reason": e.__class__.__name__})
        return cards.answer(chat_id, notice("❌ Mail request failed"))
    activity.record("peer", op, "started", actor=h.who(user_id))
    return cards.answer(chat_id, note or notice("⏳ Mail request queued"))


def handle_drive_callback(tap):
    return handle_callback(tap, "drive")


def handle_app_callback(tap):
    return handle_callback(tap, "app")


def handle_calendar_callback(tap):
    return handle_callback(tap, "calendar")


def handle_homeline_callback(tap):
    return handle_callback(tap, "homeline")


def handle_routes_callback(tap):
    return handle_callback(tap, "routes")


KINDS = {
    # Peer cards are drawn by the bridge (lib/chat/mail_turns.py); every letter's label is listed for the check.
    "peer": {"actions": {"p": "process", "r": "resume", "h": "hold", "i": "ignore"},
             "queue": "peer_approval", "buttons": RESUME_BUTTONS, "old_labels": PEER_OLD_LABELS,
             "results": {"process": "Starting a new conversation…", "resume": "Sending it back to its conversation…",
                         "hold": "Keeping for later…", "ignore": "Ignoring…"},
             "not_preview": "This message can't approve processing an email."},
    "email": {"actions": ACTIONS, "queue": "email_approval",
              # "a" allows the To addresses only, the ones the preview lists (ra-email; never Cc).
              "buttons": [[("s", BUTTON["send"]), ("d", BUTTON["discard"])], [("a", "Send + Allow To 7 Days")]],
              # Cards shown before the rename: same action, and the host allows To only for them too.
              "old_labels": {"a": "Send + Allow Recipients 7 Days"},
              "results": {"send": "Approved: sending…", "allow": "Approved: sending and allowing To for 7 days…",
                          "discard": "Discarding…"},
              "not_preview": "This message can't approve an email."},
    "drive": {"actions": DRIVE_ACTIONS, "queue": "drive_approval",
              "buttons": [[("s", BUTTON["share"]), ("d", BUTTON["discard"])]],
              "results": {"share": "Approved: sharing…", "discard": "Discarding…"},
              "not_preview": "This message can't approve a Drive share."},
    "app": {"actions": APP_ACTIONS, "queue": "app_approval",
            "buttons": [[("a", "✅ Approve"), ("d", "🗑 Discard")]],
            "results": {"approve": "Approved: running…", "discard": "Discarding…"},
            "not_preview": "This message can't approve an app request."},
    "calendar": {"actions": CALENDAR_ACTIONS,
                 "queue": "calendar_approval",
                 "buttons": [[("a", BUTTON["approve"]), ("d", BUTTON["discard"])]],
                 "results": {"approve": "Approved: changing the calendar…", "discard": "Discarding…"},
                 "not_preview": "This message can't approve a calendar change."},
    "homeline": {"actions": HOMELINE_ACTIONS,
                 "queue": "homeline_approval",
                 "buttons": [[("a", BUTTON["approve"]), ("d", BUTTON["discard"])]],
                 "results": {"approve": "Approved: the agent may open it once…", "discard": "Discarding…"},
                 "not_preview": "This message can't approve a home-line page."},
    "routes": {"actions": ROUTES_ACTIONS, "queue": "routes_approval",
               "buttons": [[("a", BUTTON["approve"]), ("d", BUTTON["discard"])]],
               "results": {"approve": "Approved: applying the change…", "discard": "Discarding…"},
               "not_preview": "This message can't approve a route or profile change."},
}

for _k in KINDS.values():
    # One source for the buttons: handle_proposal draws them, handle_callback checks the tapped one's label.
    _k["labels"] = {letter: label for row in _k["buttons"] for letter, label in row}


# --- /sendas -----------------------------------------------------------------------------------------

SENDAS_TITLE = "✉️ Send external email as…"
SENDAS_LABELS = {"bot": "Bot", "me": "Me (My Address)"}
# Labels of /sendas menus sent before the buttons lost their emoji: still accepted for the same mode.
SENDAS_OLD_LABELS = {"bot": "🤖 Bot", "me": "👤 Me (my address)"}


def sendas_text(status):
    return (f"{SENDAS_TITLE}\n"
            "🤖 Bot: the bot Gmail account's own address.\n"
            "👤 Me: your own address (the Gmail \"Send mail as\" alias you registered from an SSM shell: "
            "sudo ra-email --set-from ADDR).\n"
            "The default for drafts: the agent may still pick Bot or Me for one draft, and every draft shows "
            "its From before you approve it. Drafts already waiting keep theirs. Mail sent without your tap "
            "always comes from the bot.\n\n"
            f"Current setting: {status}")


def cmd_sendas(text, chat_id, user_id):
    """/sendas: the two buttons; the host's bridge reports the current setting below if the host runs."""
    activity.record("sendas", "menu", "done", None, h.who(user_id), "/sendas menu shown")
    if not h.CHAT_QUEUE_URL:
        return cards.answer(chat_id, notice("⚠️ Telegram chat isn't set up", "The host can't get the choice."))
    state = h.instance()["State"]["Name"]
    if state == "running":
        h.send_to_bridge({"sendas_status": True, "chat_id": chat_id, "user_id": user_id, "text": ""})
        status = "the host reports it in a moment, below."
    else:
        status = f"unknown ({h.HOST_LABEL} is {state}). A tap wakes it, applies your choice and confirms."
    # PLAIN: a tap is only honoured on a menu without formatting (handle_sendas_callback).
    return cards.reply(cards.Card(chat_id, sendas_text(status),
                                  cards.actions("sendas", [[(m, SENDAS_LABELS[m]) for m in ("bot", "me")]])))


def handle_sendas_callback(tap):
    """Bot / Me under /sendas: sign the mode the owner tapped and queue it for the host."""
    user_id, chat_id = tap.actor, tap.destination
    ok = tap.kind == "sendas" and tap.action in SENDAS_LABELS and not tap.request_id and not tap.token
    mode = tap.action if ok else None

    def record(outcome, reason=None):
        activity.record("sendas", mode or "switch", outcome, None, h.who(user_id),
                        f"send external email as {SENDAS_LABELS[mode]}" if mode else "", {"reason": reason})

    if not cards.authentic(tap):
        print("sendas callback with a stale or wrong webhook secret")
        record("refused", "stale webhook secret")
        return h.http(401, "unauthorized")
    if not is_owner(user_id) or not ok or not chat_id or not user_id.isdigit():
        print(f"rejected sendas callback from {user_id}")
        record("refused", "not allowed")
        return cards.ack(tap, "Not allowed.")
    if (not (tap.text or "").startswith(SENDAS_TITLE) or tap.markup != cards.PLAIN
            or not tap.label_is(SENDAS_LABELS[mode], SENDAS_OLD_LABELS[mode])):
        print("sendas callback on a message that isn't the /sendas menu")
        record("refused", "not the /sendas menu")
        return cards.ack(tap, "This message can't change the sender. Send /sendas.")
    key = approval_key()
    if not key:
        record("failed", "approvals aren't set up")
        return cards.ack(tap, "Approvals aren't set up: run `make email-approval-key` on the laptop.")
    record("approved")
    now = int(time.time())
    token = {"v": 1, "act": "set_from", "mode": mode, "n": secrets.token_hex(16), "iat": now,
             "exp": now + APPROVAL_TTL, "u": user_id}
    token["sig"] = owner_decision.sign("sendas", key, token)
    print(f"sendas {mode} approved by {user_id}")
    return queue_signed(tap, "email_approval", token, f"Switching to {SENDAS_LABELS[mode]}…")
