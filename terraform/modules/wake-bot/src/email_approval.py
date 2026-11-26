"""Telegram approval for emails to people off the ra-email allowlist (host/bin/ra-email).

The host's root-only `ra-email` freezes such an email as a draft and asks this function to show it:
  {"email_proposal": {"id", "hash", "text"}}   direct invoke: send `text` (the draft's preview, rendered
                                               on the host) to the owner with Send / Send + allow 7 days /
                                               Discard buttons ("email:<s|a|d>:<id>:<hash>")
  {"email_notice": {"text"}}                   direct invoke: the outcome after a send, for the owner

A tap (handle_callback; the webhook secret and the user ID are already checked) is signed here with the
approval key, an SSM SecureString under SECRETS_PREFIX that only this function's role can read (the host
role is denied it explicitly, see chat.tf), and queued for the host like a chat message (waking it):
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
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import time
import unicodedata

import handler as h

KEY_NAME = "email-approval-key"
CALLBACK_RE = re.compile(r"email:([sad]):([0-9a-f]{12}):([0-9a-f]{32})")
ID_RE = re.compile(r"[0-9a-f]{12}")
HASH_RE = re.compile(r"[0-9a-f]{32}")
ACTIONS = {"s": "send", "a": "allow", "d": "discard"}
APPROVAL_TTL = 3600  # the host checks the same bound (ra-email APPROVAL_TTL)
# Entities Telegram adds by itself to plain text. Anything else (spoiler, text_link, custom emoji,
# expandable blockquote, ...) can hide or disguise text, and the proposal message never has it.
AUTO_ENTITIES = {"url", "email", "phone_number", "mention", "hashtag", "cashtag", "bot_command"}
TG_MAX = 4096


def normalize(text):
    """What both sides hash: NFC, whitespace runs collapsed (Telegram trims and may rewrite line ends).
    Same as normalize_preview() in host/bin/ra-email."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def preview_sha(text):
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def signing_input(t):
    """Same as signing_input() in host/bin/ra-email."""
    return "\n".join(["ra-email-approval/v1", t["id"], t["h"], t["a"], str(t["exp"]), t["p"], t["u"]]).encode()


def sign(key, token):
    return hmac.new(key, signing_input(token), hashlib.sha256).hexdigest()


def sendas_signing_input(t):
    """Same as sendas_signing_input() in host/bin/ra-email: its own first line (domain separation)."""
    return "\n".join(["ra-email-sendas/v1", t["act"], t["mode"], t["n"], str(t["iat"]), str(t["exp"]),
                      t["u"]]).encode()


def sign_sendas(key, token):
    return hmac.new(key, sendas_signing_input(token), hashlib.sha256).hexdigest()


def approval_key():
    """The shared key, read on every tap (taps are rare; a rotated key works at once). None: not set up."""
    try:
        v = h.ssm.get_parameter(Name=f"{h.SECRETS_PREFIX}/{KEY_NAME}", WithDecryption=True)["Parameter"]["Value"]
    except h.ssm.exceptions.ParameterNotFound:
        return None
    try:
        key = bytes.fromhex(v.strip())
    except ValueError:
        return None
    return key if len(key) >= 32 else None


def webhook_secret_now():
    """The webhook secret straight from SSM, not the per-environment cache: after a rotation a warm
    environment could otherwise still accept the old one, which the host could read before the IAM Deny."""
    try:
        return h.ssm.get_parameter(Name=f"{h.SECRETS_PREFIX}/telegram-webhook-secret",
                                   WithDecryption=True)["Parameter"]["Value"]
    except h.ssm.exceptions.ParameterNotFound:
        return None


def owner_chat():
    """The first allowlisted Telegram user (a private chat's ID is the user's ID)."""
    ids = [s.strip() for s in os.environ.get("ALLOWED_USER_IDS", "").split(",") if s.strip()]
    return int(ids[0]) if ids else None


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def handle_proposal(req):
    """Direct invoke from the host: show a draft to the owner with the three buttons."""
    req = req if isinstance(req, dict) else {}
    did, dh, text = req.get("id"), req.get("hash"), req.get("text")
    if not (isinstance(did, str) and ID_RE.fullmatch(did) and isinstance(dh, str) and HASH_RE.fullmatch(dh)
            and isinstance(text, str) and text.strip() and utf16_len(text) <= TG_MAX):
        return {"ok": False, "error": "bad email_proposal"}
    chat = owner_chat()
    if not chat:
        return {"ok": False, "error": "no Telegram user is allowlisted"}
    buttons = [[{"text": "✅ Send", "callback_data": f"email:s:{did}:{dh}"},
                {"text": "🗑 Discard", "callback_data": f"email:d:{did}:{dh}"}],
               [{"text": "✅ Send + allow these recipients 7 days", "callback_data": f"email:a:{did}:{dh}"}]]
    r = h.telegram_api("sendMessage", chat_id=chat, text=text, disable_web_page_preview=True,
                       reply_markup={"inline_keyboard": buttons})
    if not (r or {}).get("ok"):
        return {"ok": False, "error": f"Telegram refused the message: {(r or {}).get('description')}"}
    print(f"email draft {did} shown to the owner")
    return {"ok": True, "message_id": r["result"].get("message_id")}


def handle_notice(req):
    """Direct invoke from the host: the outcome of an approval."""
    text = (req or {}).get("text") if isinstance(req, dict) else None
    chat = owner_chat()
    if not isinstance(text, str) or not text.strip() or not chat:
        return {"ok": False, "error": "bad email_notice"}
    r = h.telegram_api("sendMessage", chat_id=chat, text=text[:TG_MAX], disable_web_page_preview=True)
    return {"ok": bool((r or {}).get("ok"))}


def answer(cq, text):
    h.telegram_api("answerCallbackQuery", callback_query_id=cq.get("id"), text=text[:190])
    return h.http(200, "ok")


def handle_callback(cq, headers):
    """Send / Send + allow / Discard under a draft: sign what was tapped and queue it for the host.
    headers: the webhook request's (lower-cased); the secret is checked again against SSM itself."""
    if not h.same(headers.get("x-telegram-bot-api-secret-token"), webhook_secret_now()):
        print("email callback with a stale or wrong webhook secret")
        return h.http(401, "unauthorized")
    user_id = str((cq.get("from") or {}).get("id", ""))
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    m = CALLBACK_RE.fullmatch(cq.get("data") or "")
    if user_id not in h.ALLOWED_USER_IDS or not m or not chat_id or not user_id.isdigit():
        print(f"rejected email callback from {user_id}")
        return answer(cq, "Not allowed.")
    text = msg.get("text")
    entities = msg.get("entities") or []
    if not isinstance(text, str) or not text or any((e or {}).get("type") not in AUTO_ENTITIES for e in entities):
        print("email callback on a message that can't be a draft preview")
        return answer(cq, "This message can't approve an email.")
    if not h.CHAT_QUEUE_URL:
        return answer(cq, "Telegram chat isn't set up, so the host can't get the approval.")
    key = approval_key()
    if not key:
        return answer(cq, "Email approvals aren't set up: run `make email-approval-key` on the laptop.")
    action = ACTIONS[m[1]]
    token = {"v": 1, "id": m[2], "h": m[3], "a": action, "exp": int(time.time()) + APPROVAL_TTL,
             "p": preview_sha(text), "u": user_id}
    token["sig"] = sign(key, token)
    note = h.queue_for_bridge({"email_approval": token, "chat_id": chat_id, "user_id": user_id, "text": "",
                               "message_id": msg.get("message_id"), "date": msg.get("date")})
    print(f"email draft {m[2]}: {action} approved by {user_id}")
    result = {"send": "Approved: sending…", "allow": "Approved: sending and allowing for 7 days…",
              "discard": "Discarding…"}[action]
    h.telegram_api("answerCallbackQuery", callback_query_id=cq.get("id"), text=result)
    if note:
        h.telegram_send(chat_id, note)
    # No more buttons on this message: one tap per draft (the host also uses each draft up once).
    return h.http(200, json.dumps({"method": "editMessageReplyMarkup", "chat_id": chat_id,
                                   "message_id": msg.get("message_id"),
                                   "reply_markup": {"inline_keyboard": []}}), "application/json")


# --- /sendas -----------------------------------------------------------------------------------------

SENDAS_RE = re.compile(r"sendas:(bot|me)")
SENDAS_TITLE = "✉️ Send external email as…"
SENDAS_LABELS = {"bot": "🤖 Bot", "me": "👤 Me (my address)"}


def sendas_text(status):
    return (f"{SENDAS_TITLE}\n"
            "🤖 Bot: the bot Gmail account's own address.\n"
            "👤 Me: your own address (the Gmail \"Send mail as\" alias you registered from an SSM shell: "
            "sudo ra-email --set-from ADDR).\n"
            "Only mail to people off the allowlist; every draft still shows its From before you approve it. "
            "Drafts waiting with the other From can't be sent after a switch.\n\n"
            f"Current setting: {status}")


def cmd_sendas(text, chat_id, user_id):
    """/sendas: the two buttons; the host's bridge reports the current setting below if the host runs."""
    if not h.CHAT_QUEUE_URL:
        return h.telegram_reply(chat_id, "Telegram chat isn't set up, so the host can't get the choice.")
    state = h.instance()["State"]["Name"]
    if state == "running":
        h.sqs.send_message(QueueUrl=h.CHAT_QUEUE_URL, MessageBody=json.dumps(
            {"sendas_status": True, "chat_id": chat_id, "user_id": user_id, "text": ""}))
        status = "the host reports it in a moment, below."
    else:
        status = f"unknown ({h.HOST_LABEL} is {state}). A tap wakes it, applies your choice and confirms."
    buttons = [[{"text": SENDAS_LABELS[m], "callback_data": f"sendas:{m}"} for m in ("bot", "me")]]
    return h.telegram_reply(chat_id, sendas_text(status), reply_markup={"inline_keyboard": buttons})


def tapped_labels(msg, data):
    """Labels of the buttons carrying `data` in the message the owner tapped (as Telegram reports it)."""
    rows = ((msg.get("reply_markup") or {}).get("inline_keyboard") or []) if isinstance(msg, dict) else []
    return [b.get("text") for row in rows if isinstance(row, list) for b in row
            if isinstance(b, dict) and b.get("callback_data") == data]


def handle_sendas_callback(cq, headers):
    """Bot / Me under /sendas: sign the mode the owner tapped and queue it for the host."""
    if not h.same(headers.get("x-telegram-bot-api-secret-token"), webhook_secret_now()):
        print("sendas callback with a stale or wrong webhook secret")
        return h.http(401, "unauthorized")
    user_id = str((cq.get("from") or {}).get("id", ""))
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    data = cq.get("data") or ""
    m = SENDAS_RE.fullmatch(data)
    if user_id not in h.ALLOWED_USER_IDS or not m or not chat_id or not user_id.isdigit():
        print(f"rejected sendas callback from {user_id}")
        return answer(cq, "Not allowed.")
    mode = m[1]
    text = msg.get("text")
    labels = tapped_labels(msg, data)
    if (not isinstance(text, str) or not text.startswith(SENDAS_TITLE) or not labels
            or any(label != SENDAS_LABELS[mode] for label in labels)
            or any((e or {}).get("type") not in AUTO_ENTITIES for e in msg.get("entities") or [])):
        print("sendas callback on a message that isn't the /sendas menu")
        return answer(cq, "This message can't change the sender. Send /sendas.")
    key = approval_key()
    if not key:
        return answer(cq, "Approvals aren't set up: run `make email-approval-key` on the laptop.")
    now = int(time.time())
    token = {"v": 1, "act": "set_from", "mode": mode, "n": secrets.token_hex(16), "iat": now,
             "exp": now + APPROVAL_TTL, "u": user_id}
    token["sig"] = sign_sendas(key, token)
    note = h.queue_for_bridge({"email_approval": token, "chat_id": chat_id, "user_id": user_id, "text": "",
                               "message_id": msg.get("message_id"), "date": msg.get("date")})
    print(f"sendas {mode} approved by {user_id}")
    h.telegram_api("answerCallbackQuery", callback_query_id=cq.get("id"),
                   text=f"Switching to {SENDAS_LABELS[mode]}…")
    if note:
        h.telegram_send(chat_id, note)
    return h.http(200, json.dumps({"method": "editMessageReplyMarkup", "chat_id": chat_id,
                                   "message_id": msg.get("message_id"),
                                   "reply_markup": {"inline_keyboard": []}}), "application/json")
