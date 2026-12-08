"""Telegram approval for emails to people off the ra-email allowlist (host/bin/ra-email).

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
but the bot (getChatMember, getChatMemberCount). Otherwise (any private chat, even another allowlisted user's), or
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
import hmac
import json
import re
import secrets
import time
import unicodedata

import activity
import handler as h
from activity_event import valid_trace_id
from chat.chat_delivery import REASONS, note as delivery_note, with_note
from chat.telegram_failures import chat_failure_reason
from peer_keyboard import FALLBACK_PREFIX, OLD_LABELS as PEER_OLD_LABELS, RESUME_BUTTONS
from tgfmt import BUTTON, notice

KEY_NAME = "email-approval-key"
CALLBACK_RE = re.compile(r"email:([sad]):([0-9a-f]{12}):([0-9a-f]{32})")
ID_RE = re.compile(r"[0-9a-f]{12}")
HASH_RE = re.compile(r"[0-9a-f]{32}")
ACTIONS = {"s": "send", "a": "allow", "d": "discard"}
DRIVE_CALLBACK_RE = re.compile(r"drive:([sd]):([0-9a-f]{12}):([0-9a-f]{32})")
DRIVE_ACTIONS = {"s": "share", "d": "discard"}
APP_CALLBACK_RE = re.compile(r"app:([ad]):([0-9a-f]{12}):([0-9a-f]{32})")
APP_ACTIONS = {"a": "approve", "d": "discard"}
CALENDAR_CALLBACK_RE = re.compile(r"calendar:([ad]):([0-9a-f]{12}):([0-9a-f]{32})")
CALENDAR_ACTIONS = {"a": "approve", "d": "discard"}
HOMELINE_CALLBACK_RE = re.compile(r"homeline:([ad]):([0-9a-f]{12}):([0-9a-f]{32})")
HOMELINE_ACTIONS = {"a": "approve", "d": "discard"}
ROUTES_CALLBACK_RE = re.compile(r"routes:([ad]):([0-9a-f]{12}):([0-9a-f]{32})")
ROUTES_ACTIONS = {"a": "approve", "d": "discard"}
APPROVAL_TTL = 3600  # the host checks the same bound (ra-email APPROVAL_TTL)
MAIL_FALLBACK_FOOTER = re.compile(
    re.escape(FALLBACK_PREFIX)
    + r'mail chat(?: "[^"\r\n]{1,64}")? is not usable '
    + r'\((?:bot removed|owner not in it|group moved to a new id|cannot post|check failed)\); '
    + r'Run /mailchat here in the (?:new )?group with just you and the bot\.'
)
# Entities Telegram adds by itself to plain text. Anything else (spoiler, text_link, custom emoji,
# expandable blockquote, ...) can hide or disguise text, and the proposal message never has it.
AUTO_ENTITIES = {"url", "email", "phone_number", "mention", "hashtag", "cashtag", "bot_command"}
TG_MAX = 4096


def normalize(text):
    """What both sides hash: NFC, whitespace runs collapsed (Telegram trims and may rewrite line ends).
    Same as normalize_preview() in host/rootlib/ra_common/approval.py."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def preview_sha(text):
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def signing_input(t):
    """Same as ra_common.approval.signing_input() in ra-email's domain ("ra-email-approval/v1")."""
    return "\n".join(["ra-email-approval/v1", t["id"], t["h"], t["a"], str(t["exp"]), t["p"], t["u"]]).encode()


def sign(key, token):
    return hmac.new(key, signing_input(token), hashlib.sha256).hexdigest()


def drive_signing_input(t):
    """Same as ra_common.approval.signing_input() in ra-drive's domain: its own first line (domain separation)."""
    return "\n".join(["ra-drive-share/v1", t["id"], t["h"], t["a"], str(t["exp"]), t["p"], t["u"]]).encode()


def sign_drive(key, token):
    return hmac.new(key, drive_signing_input(token), hashlib.sha256).hexdigest()


def app_signing_input(t):
    """Same as ra_common.approval.signing_input() in ra-app's domain: its own first line (domain separation)."""
    return "\n".join(["ra-app-approval/v1", t["id"], t["h"], t["a"], str(t["exp"]), t["p"], t["u"]]).encode()


def sign_app(key, token):
    return hmac.new(key, app_signing_input(token), hashlib.sha256).hexdigest()


def calendar_signing_input(t):
    """Same as signing_input() in host/bin/ra-calendar (ra_common.approval, domain "ra-calendar-event/v1")."""
    return "\n".join(["ra-calendar-event/v1", t["id"], t["h"], t["a"], str(t["exp"]), t["p"], t["u"]]).encode()


def sign_calendar(key, token):
    return hmac.new(key, calendar_signing_input(token), hashlib.sha256).hexdigest()


def homeline_signing_input(t):
    """Same as the open approvals' signing_input() in host/bin/ra-homeline (domain "ra-homeline-open/v1")."""
    return "\n".join(["ra-homeline-open/v1", t["id"], t["h"], t["a"], str(t["exp"]), t["p"], t["u"]]).encode()


def sign_homeline(key, token):
    return hmac.new(key, homeline_signing_input(token), hashlib.sha256).hexdigest()


def routes_signing_input(t):
    """Same as ra_common.approval.signing_input() in host/bin/ra-routes' proposal domain ("ra-routes-proposal/v1")."""
    return "\n".join(["ra-routes-proposal/v1", t["id"], t["h"], t["a"], str(t["exp"]), t["p"], t["u"]]).encode()


def sign_routes(key, token):
    return hmac.new(key, routes_signing_input(token), hashlib.sha256).hexdigest()


def sign_peer(key, token):
    signed = "\n".join(["ra-mail-peer/v1", token["id"], token["h"], token["a"], str(token["exp"]),
                        token["p"], token["u"]]).encode()
    return hmac.new(key, signed, hashlib.sha256).hexdigest()


def sendas_signing_input(t):
    """Same as sendas_signing_input() in host/bin/ra-email: its own first line (domain separation)."""
    return "\n".join(["ra-email-sendas/v1", t["act"], t["mode"], t["n"], str(t["iat"]), str(t["exp"]),
                      t["u"]]).encode()


def sign_sendas(key, token):
    return hmac.new(key, sendas_signing_input(token), hashlib.sha256).hexdigest()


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


def webhook_secret_now():
    """The webhook secret straight from SSM, not the per-environment cache: after a rotation a warm
    environment could otherwise still accept the old one, which the host could read before the IAM Deny."""
    return h.ssm_value(f"{h.SECRETS_PREFIX}/telegram-webhook-secret")


def owner_chat():
    """The first allowlisted Telegram user (a private chat's ID is the user's ID)."""
    ids = h.allowed_user_ids()
    return int(ids[0]) if ids else None


def is_owner(user_id):
    """Whether a tap (or a signed command) comes from the owner: approvals are theirs alone, not any allowlisted
    user's (the owner's decision of 2026-12-02)."""
    owner = owner_chat()
    return owner is not None and str(user_id) == str(owner)


MEMBER_STATUSES = {"creator", "administrator", "member"}
OWNER_ONLY_GROUP = 2  # the owner and the bot


def approval_route(asked):
    """The request's destination, group to notify, and a reason if its group check failed."""
    owner = owner_chat()
    if type(asked) is not int or asked >= 0 or owner is None:
        return owner, None, None
    answer = h.telegram_answer("getChatMember", chat_id=asked, user_id=owner)
    member = answer.get("result") if isinstance(answer, dict) and answer.get("ok") else None
    status = member.get("status") if isinstance(member, dict) else None
    allowed = status in MEMBER_STATUSES or (status == "restricted" and member.get("is_member") is True)
    if not allowed:
        absent = status in ("left", "kicked") or (status == "restricted" and member.get("is_member") is False)
        return owner, None, "owner_absent" if absent else chat_failure_reason(answer)
    answer = h.telegram_answer("getChatMemberCount", chat_id=asked)
    count = answer.get("result") if isinstance(answer, dict) and answer.get("ok") else None
    if type(count) is int:
        if 0 < count <= OWNER_ONLY_GROUP:
            return asked, None, None
        return owner, asked, "cannot_post"
    return owner, None, chat_failure_reason(answer)


def approval_chat(asked):
    """For a live proposal, use the group only when it holds the owner and the bot."""
    chat, moved_from, _ = approval_route(asked)
    return chat, moved_from


MOVED_NOTICE = notice("↪️ Approval sent to your private chat", ("Reason", "this group has other members."))


def tell_moved(group):
    """The content-free notice in a group whose request went to the private chat (best effort)."""
    if not group:
        return
    try:
        h.telegram_send(group, MOVED_NOTICE)
    except Exception as e:  # noqa: BLE001 (the request itself is shown already)
        print(f"moved notice to {group} failed: {e.__class__.__name__}")


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def send_routed(chat, text, *, asked, kind, reason, trace_id, separate_line=None, **extra):
    """Send an approval and record the private fallback, including refused sends."""
    if reason is None:
        return h.telegram_send(chat, text, **extra)
    sent = False
    trace_id = valid_trace_id(trace_id) or activity.new_trace_id()
    try:
        if separate_line:
            result = h.telegram_send(chat, separate_line, title=False)
            if not (result or {}).get("ok"):
                return result
        result = h.telegram_send(chat, text, **extra)
        sent = bool((result or {}).get("ok"))
        return result
    finally:
        print(json.dumps({"type": "action", "action": "approval.fallback", "trace_id": trace_id,
                          "kind": kind, "outcome": "ok" if sent else "error", "reason": reason}))
        activity.record("chat", "deliver", "failed", actor="system",
                        details={"chat": str(asked), "sent_to": str(chat) if sent else None, "reason": reason,
                                 "trace_id": trace_id, "daily_fallback": True})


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
    buttons = [[{"text": label, "callback_data": f"{kind}:{letter}:{did}:{dh}"} for letter, label in row]
               for row in rows]
    separate_line = None
    if reason:
        line = delivery_note(("approval", kind), reason)
        if utf16_len(text) + 1 + utf16_len(line) <= TG_MAX:
            text = f"{text}\n{line}"
        else:
            separate_line = line  # Keep a full-size preview intact and show its routing line just before it.
    # No bold title: the tap checks the preview has only Telegram's automatic entities.
    r = send_routed(chat, text, asked=asked, kind=kind, reason=reason, trace_id=req.get("trace_id"),
                    separate_line=separate_line, title=False, reply_markup={"inline_keyboard": buttons})
    if not (r or {}).get("ok"):
        return {"ok": False, "error": f"Telegram refused the message: {(r or {}).get('description')}"}
    tell_moved(moved_from)
    print(f"{kind} request {did} shown to the owner in chat {chat}")
    return {"ok": True, "message_id": r["result"].get("message_id")}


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
    text = text.encode("utf-16-le")[:2 * room].decode("utf-16-le", errors="ignore")
    if line:
        text = with_note(text, line)
    result = send_routed(chat, text, asked=asked, kind=kind, reason=reason, trace_id=req.get("trace_id"))
    return {"ok": bool((result or {}).get("ok"))}


def answer(cq, text):
    return h.answer_ok(cq, text)


def queue_signed(cq, chat_id, user_id, msg, queue, token, toast, *, kind=None, trace_id=None, keep=False):
    """Queue a signed token for the host like a chat message (waking it) under body key queue
    (email_approval, drive_approval, ...), acknowledge the tap and remove the message's buttons:
    unless root may allow another tap (keep=True)."""
    body = h.chat_body(chat_id, user_id, msg, "", **{queue: token})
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
        notify("ack_failed", lambda: h.answer_callback(cq, toast))
    if note:
        notify("wake_notice_failed", lambda: h.telegram_send(chat_id, note))
    if keep:
        notify("ack_failed", lambda: h.answer_callback(cq, toast))
        return h.http(200, "ok")
    return h.webhook_call("editMessageReplyMarkup", chat_id=chat_id, message_id=msg.get("message_id"),
                          reply_markup={"inline_keyboard": []})


def handle_callback(cq, headers, kind="email"):
    """Send / Send + allow / Discard under a draft, or Share / Discard under a Drive share request: sign what
    was tapped and queue it for the host. headers: the webhook request's (lower-cased); the secret is checked
    again against SSM itself."""
    k = KINDS[kind]
    user_id, msg, chat_id = h.callback_parts(cq)
    m = k["re"].fullmatch(cq.get("data") or "")
    action, rid = (k["actions"][m[1]], m[2]) if m else ("approve", None)

    trace_id = activity.new_trace_id() if kind in ("email", "drive", "calendar", "app") else None

    def record(outcome, reason=None):
        details = {"reason": reason, "trace_id": trace_id}
        if kind == "peer":
            details["tap"] = True
        activity.record(kind, action, outcome, rid, h.who(user_id), "", details)

    if not h.same(headers.get("x-telegram-bot-api-secret-token"), webhook_secret_now()):
        print(f"{kind} callback with a stale or wrong webhook secret")
        record("refused", "stale webhook secret")
        return h.http(401, "unauthorized")
    if not is_owner(user_id) or not m or not chat_id or not user_id.isdigit():
        print(f"rejected {kind} callback from {user_id}")
        record("refused", "not allowed")
        return answer(cq, "Not allowed.")
    text = msg.get("text")
    entities = msg.get("entities") or []
    # The tapped button must carry the label handle_proposal gives that action: with the bot token the agent
    # could put "Discard" on a send/share/approve button, or a button on a message of its own.
    labels = tapped_labels(msg, cq.get("data"))
    if (not isinstance(text, str) or not text or any((e or {}).get("type") not in AUTO_ENTITIES for e in entities)
            or not labels or any(label not in (k["labels"][m[1]], k.get("old_labels", {}).get(m[1]))
                                 for label in labels)):
        print(f"{kind} callback on a message that can't be a preview")
        record("refused", "not the request's own preview")
        return answer(cq, k["not_preview"])
    if not h.CHAT_QUEUE_URL:
        record("failed", "Telegram chat isn't set up")
        return answer(cq, "⚠️ Telegram chat isn't set up, so the host can't get the approval.")
    key = approval_key()
    if not key:
        record("failed", "approvals aren't set up")
        return answer(cq, "Approvals aren't set up: run `make email-approval-key` on the laptop.")
    record("discarded" if action == "discard" else "approved")
    if str(chat_id) == str(user_id):
        preview, _, footer = text.rpartition("\n")
        if kind == "peer":
            recognized = MAIL_FALLBACK_FOOTER.fullmatch(footer)
        else:
            recognized = any(footer == delivery_note(("approval", kind), reason) for reason in REASONS)
        if preview and recognized:
            text = preview  # Root compares the signed hash with its complete original preview.
    token = {"v": 1, "id": m[2], "h": m[3], "a": action, "exp": int(time.time()) + APPROVAL_TTL,
             "p": preview_sha(text), "u": user_id}
    token["sig"] = k["sign"](key, token)
    print(f"{kind} request {m[2]}: {action} approved by {user_id}")
    # A paused card or rate-limited draft can be tried again. Root consumes successful taps once.
    keep = kind == "peer" or (kind == "email" and "Correspondent: Owner approval required" in text.splitlines())
    toast = "Checking the draft…" if keep and kind == "email" and action == "send" else k["results"][action]
    return queue_signed(cq, chat_id, user_id, msg, k["queue"], token, toast, kind=kind, trace_id=trace_id, keep=keep)


def handle_peer_callback(cq, headers):
    return handle_callback(cq, headers, "peer")


def cmd_peer(text, chat_id, user_id, date, update_id):
    """Queue a status request or sign a change from the owner."""
    if not is_owner(user_id):
        activity.record("peer", "command", "refused", actor=h.who(user_id), details={"reason": "not_owner"})
        return h.telegram_reply(chat_id, notice("⛔ Owner only"))
    words = text.lower().split()[1:]
    op = words[0] if words else "status"
    if op == "status" and len(words) <= 1:
        body = {"peer_status": True}
    elif (op in ("off", "on", "resume") and len(words) == 2
          and re.fullmatch(r"[a-z0-9#-]{1,24}", words[1])):
        if type(date) is not int or date < 0 or type(update_id) is not int or update_id < 0:
            activity.record("peer", op, "refused", actor=h.who(user_id), details={"reason": "missing_update"})
            return h.telegram_reply(chat_id, notice("❌ Mail request failed", "Send the command again."))
        key = approval_key()
        if not key:
            activity.record("peer", op, "failed", actor=h.who(user_id), details={"reason": "no_key"})
            return h.telegram_reply(chat_id, notice("❌ Approvals unavailable", "Run make email-approval-key."))
        now = int(time.time())
        token = {"v": 2, "act": "peer", "op": op, "arg": words[1], "n": secrets.token_hex(16),
                 "order": f"{date}:{update_id}", "iat": now, "exp": now + APPROVAL_TTL, "u": user_id}
        signed = "\n".join(["ra-mail-peer-switch/v2", "peer", op, words[1], token["n"], token["order"],
                            str(now), str(token["exp"]), user_id]).encode()
        token["sig"] = hmac.new(key, signed, hashlib.sha256).hexdigest()
        body = {"peer_approval": token}
    else:
        return h.telegram_reply(chat_id, notice("❓ Unknown /peer option",
                                "Use /peer status, /peer off NAME|all, /peer on NAME or /peer resume RA-123."))
    try:
        note = h.queue_for_bridge(h.chat_body(chat_id, user_id, {}, "", **body))
    except Exception as e:  # noqa: BLE001
        activity.record("peer", op, "failed", actor=h.who(user_id), details={"reason": e.__class__.__name__})
        return h.telegram_reply(chat_id, notice("❌ Mail request failed"))
    activity.record("peer", op, "started", actor=h.who(user_id))
    return h.telegram_reply(chat_id, note or notice("⏳ Mail request queued"))


def handle_drive_callback(cq, headers):
    return handle_callback(cq, headers, "drive")


def handle_app_callback(cq, headers):
    return handle_callback(cq, headers, "app")


def handle_calendar_callback(cq, headers):
    return handle_callback(cq, headers, "calendar")


def handle_homeline_callback(cq, headers):
    return handle_callback(cq, headers, "homeline")


def handle_routes_callback(cq, headers):
    return handle_callback(cq, headers, "routes")


KINDS = {
    # Peer cards are drawn by the bridge (lib/chat/mail_turns.py); every letter's label is listed for the check.
    "peer": {"re": re.compile(r"peer:([prhi]):([0-9a-f]{12}):([0-9a-f]{32})"),
             "actions": {"p": "process", "r": "resume", "h": "hold", "i": "ignore"}, "sign": sign_peer,
             "queue": "peer_approval", "buttons": RESUME_BUTTONS, "old_labels": PEER_OLD_LABELS,
             "results": {"process": "Starting a new conversation…", "resume": "Sending it back to its conversation…",
                         "hold": "Keeping for later…", "ignore": "Ignoring…"},
             "not_preview": "This message can't approve processing an email."},
    "email": {"re": CALLBACK_RE, "actions": ACTIONS, "sign": sign, "queue": "email_approval",
              # "a" allows the To addresses only, the ones the preview lists (ra-email; never Cc).
              "buttons": [[("s", BUTTON["send"]), ("d", BUTTON["discard"])], [("a", "Send + Allow To 7 Days")]],
              # Cards shown before the rename: same action, and the host allows To only for them too.
              "old_labels": {"a": "Send + Allow Recipients 7 Days"},
              "results": {"send": "Approved: sending…", "allow": "Approved: sending and allowing To for 7 days…",
                          "discard": "Discarding…"},
              "not_preview": "This message can't approve an email."},
    "drive": {"re": DRIVE_CALLBACK_RE, "actions": DRIVE_ACTIONS, "sign": sign_drive, "queue": "drive_approval",
              "buttons": [[("s", BUTTON["share"]), ("d", BUTTON["discard"])]],
              "results": {"share": "Approved: sharing…", "discard": "Discarding…"},
              "not_preview": "This message can't approve a Drive share."},
    "app": {"re": APP_CALLBACK_RE, "actions": APP_ACTIONS, "sign": sign_app, "queue": "app_approval",
            "buttons": [[("a", "✅ Approve"), ("d", "🗑 Discard")]],
            "results": {"approve": "Approved: running…", "discard": "Discarding…"},
            "not_preview": "This message can't approve an app request."},
    "calendar": {"re": CALENDAR_CALLBACK_RE, "actions": CALENDAR_ACTIONS, "sign": sign_calendar,
                 "queue": "calendar_approval",
                 "buttons": [[("a", BUTTON["approve"]), ("d", BUTTON["discard"])]],
                 "results": {"approve": "Approved: changing the calendar…", "discard": "Discarding…"},
                 "not_preview": "This message can't approve a calendar change."},
    "homeline": {"re": HOMELINE_CALLBACK_RE, "actions": HOMELINE_ACTIONS, "sign": sign_homeline,
                 "queue": "homeline_approval",
                 "buttons": [[("a", BUTTON["approve"]), ("d", BUTTON["discard"])]],
                 "results": {"approve": "Approved: the agent may open it once…", "discard": "Discarding…"},
                 "not_preview": "This message can't approve a home-line page."},
    "routes": {"re": ROUTES_CALLBACK_RE, "actions": ROUTES_ACTIONS, "sign": sign_routes, "queue": "routes_approval",
               "buttons": [[("a", BUTTON["approve"]), ("d", BUTTON["discard"])]],
               "results": {"approve": "Approved: applying the change…", "discard": "Discarding…"},
               "not_preview": "This message can't approve a route or profile change."},
}

for _k in KINDS.values():
    # One source for the buttons: handle_proposal draws them, handle_callback checks the tapped one's label.
    _k["labels"] = {letter: label for row in _k["buttons"] for letter, label in row}


# --- /sendas -----------------------------------------------------------------------------------------

SENDAS_RE = re.compile(r"sendas:(bot|me)")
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
        return h.telegram_reply(chat_id, notice("⚠️ Telegram chat isn't set up", "The host can't get the choice."))
    state = h.instance()["State"]["Name"]
    if state == "running":
        h.send_to_bridge({"sendas_status": True, "chat_id": chat_id, "user_id": user_id, "text": ""})
        status = "the host reports it in a moment, below."
    else:
        status = f"unknown ({h.HOST_LABEL} is {state}). A tap wakes it, applies your choice and confirms."
    buttons = [[{"text": SENDAS_LABELS[m], "callback_data": f"sendas:{m}"} for m in ("bot", "me")]]
    # Not bolded: a tap is only honoured on a menu without formatting entities (handle_sendas_callback).
    return h.telegram_reply(chat_id, sendas_text(status), reply_markup={"inline_keyboard": buttons}, title=False)


def tapped_labels(msg, data):
    """Labels of the buttons carrying `data` in the message the owner tapped (as Telegram reports it)."""
    rows = ((msg.get("reply_markup") or {}).get("inline_keyboard") or []) if isinstance(msg, dict) else []
    return [b.get("text") for row in rows if isinstance(row, list) for b in row
            if isinstance(b, dict) and b.get("callback_data") == data]


def handle_sendas_callback(cq, headers):
    """Bot / Me under /sendas: sign the mode the owner tapped and queue it for the host."""
    user_id, msg, chat_id = h.callback_parts(cq)
    data = cq.get("data") or ""
    m = SENDAS_RE.fullmatch(data)

    def record(outcome, reason=None):
        activity.record("sendas", m[1] if m else "switch", outcome, None, h.who(user_id),
                        f"send external email as {SENDAS_LABELS[m[1]]}" if m else "", {"reason": reason})

    if not h.same(headers.get("x-telegram-bot-api-secret-token"), webhook_secret_now()):
        print("sendas callback with a stale or wrong webhook secret")
        record("refused", "stale webhook secret")
        return h.http(401, "unauthorized")
    if not is_owner(user_id) or not m or not chat_id or not user_id.isdigit():
        print(f"rejected sendas callback from {user_id}")
        record("refused", "not allowed")
        return answer(cq, "Not allowed.")
    mode = m[1]
    text = msg.get("text")
    labels = tapped_labels(msg, data)
    if (not isinstance(text, str) or not text.startswith(SENDAS_TITLE) or not labels
            or any(label not in (SENDAS_LABELS[mode], SENDAS_OLD_LABELS[mode]) for label in labels)
            or any((e or {}).get("type") not in AUTO_ENTITIES for e in msg.get("entities") or [])):
        print("sendas callback on a message that isn't the /sendas menu")
        record("refused", "not the /sendas menu")
        return answer(cq, "This message can't change the sender. Send /sendas.")
    key = approval_key()
    if not key:
        record("failed", "approvals aren't set up")
        return answer(cq, "Approvals aren't set up: run `make email-approval-key` on the laptop.")
    record("approved")
    now = int(time.time())
    token = {"v": 1, "act": "set_from", "mode": mode, "n": secrets.token_hex(16), "iat": now,
             "exp": now + APPROVAL_TTL, "u": user_id}
    token["sig"] = sign_sendas(key, token)
    print(f"sendas {mode} approved by {user_id}")
    return queue_signed(cq, chat_id, user_id, msg, "email_approval", token, f"Switching to {SENDAS_LABELS[mode]}…")
