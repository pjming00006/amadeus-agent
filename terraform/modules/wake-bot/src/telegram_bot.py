"""Telegram adapter for the wake bot's entry: the Bot API client and the Telegram webhook (POST /telegram).

Bot API: telegram_api() calls a method with the bot token (raises on any failure); telegram_answer() is the same but
a refusal (HTTP 4xx) comes back as Telegram's own JSON answer, and None when Telegram couldn't be reached.
webhook_call() is a Bot API call as the webhook's response body instead (no extra request, no bot token).
telegram_cards.py and telegram_chats.py call these; handler.py has no Bot API client or update parsing.

Webhook: handle_telegram() checks the webhook secret header (401 otherwise), asks once per execution environment
for ensure_webhook(), and then hands a message, reaction or membership change to inbound_rules (telegram_inbound
parses it) or a button tap (callback_query) to handler.handle_tap as a neutral cards.Tap (telegram_cards.parse,
once per tap). handler.dispatch answers 200 "error" for an exception here, so Telegram doesn't retry the update.

ALLOWED_UPDATES is the update list Telegram sends us; ensure_webhook() re-registers it once per cold start when
the webhook has an older list, so a new update type needs no manual `make telegram-setup`
(scripts/wake-setup.sh registers the same list; a test checks).

Tap answers (telegram_cards.py uses them): answer_callback / answer_ok (a toast), append_result (the tapped message
plus a result line), chat_body (the bridge's queue body about the tapped message).
"""

import json
import os
import urllib.error
import urllib.request

import handler as h
from telegram_inbound import group_chat
from tgfmt import result_edit, title_entities

# The update types Telegram sends to the webhook (scripts/wake-setup.sh registers the same list; a test checks).
ALLOWED_UPDATES = ["message", "callback_query", "message_reaction", "my_chat_member", "stopped_message_generation"]

_webhook_checked = False  # ensure_webhook() asked for in this execution environment


# --- Bot API ------------------------------------------------------------------------------------------

def telegram_api(method, **params):
    token = h.secret("telegram-bot-token")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    return json.loads(urllib.request.urlopen(req, timeout=10).read())


def telegram_answer(method, **params):
    """telegram_api, but a refusal (HTTP 4xx) comes back as Telegram's JSON answer ({"ok": false, "description",
    "parameters": {"migrate_to_chat_id"}}) instead of raising. None when Telegram couldn't be reached."""
    try:
        return telegram_api(method, **params)
    except urllib.error.HTTPError as e:
        try:
            answer = json.loads(e.read())
        except Exception:  # noqa: BLE001
            answer = None
        return answer if isinstance(answer, dict) else {"ok": False, "error_code": e.code,
                                                        "description": f"HTTP {e.code}"}
    except Exception as e:  # noqa: BLE001
        print(f"{method} failed: {e.__class__.__name__}")
        return None


def titled(text, extra):
    """The system-message title (first line) in bold (tgfmt), unless the text has its own markup
    (parse_mode / entities) or title=False."""
    if extra.pop("title", True) and "parse_mode" not in extra and "entities" not in extra:
        bold = title_entities(text)
        if bold:
            extra["entities"] = bold
    return extra


def webhook_call(method, **params):
    """A Bot API call as the webhook's response body (no extra request, no bot token)."""
    return h.http(200, json.dumps({"method": method, **params}), "application/json")


# --- button taps ----------------------------------------------------------------------------------------

def answer_callback(cq, text):
    """Acknowledge a button tap (Telegram shows `text` as a toast; it allows 200 characters)."""
    return telegram_api("answerCallbackQuery", callback_query_id=cq.get("id"), text=text[:190])


def callback_parts(cq):
    """A button tap -> (user_id as str, the message it was under (dict), that message's chat id or None)."""
    msg = cq.get("message") or {}
    return str((cq.get("from") or {}).get("id", "")), msg, (msg.get("chat") or {}).get("id")


def answer_ok(cq, text):
    """Acknowledge a tap with a toast and nothing else (the message and its buttons stay)."""
    answer_callback(cq, text)
    return h.http(200, "ok")


def append_result(chat_id, msg, result, **extra):
    """Edit the tapped message to its text plus "\n\n<result>" (its bold title kept); without
    reply_markup in extra that also removes its buttons, so they can't be tapped twice."""
    return webhook_call("editMessageText", chat_id=chat_id, message_id=msg.get("message_id"),
                        **result_edit(msg, result), **extra)


def chat_body(chat_id, user_id, msg, text, **extra):
    """An SQS body for the bridge about the message a button was under (handler.bridge_message with that message's
    id and date). A chat message's is inbound_rules.body."""
    if group_chat(msg.get("chat")) and not msg.get("sender_chat"):
        extra["group_interaction"] = True
    return h.bridge_message(chat_id, user_id, text, msg.get("message_id"), msg.get("date"), **extra)


def handle_callback_query(cq, headers):
    """A button tap -> the neutral cards.Tap (parsed once) -> handler.handle_tap. A tap that won't parse still gets
    its plain "tap" activity event (handler.unreadable_tap), then the error goes on to dispatch's 200 "error"."""
    import telegram_cards
    # Read the kind first, as before the move: callback data that isn't text raises here, before any activity.
    kind = (cq.get("data") or "").split(":", 1)[0]
    try:
        tap = telegram_cards.parse(cq, headers)
    except Exception:
        h.unreadable_tap(kind, (cq.get("from") or {}).get("id", ""))
        raise
    return h.handle_tap(tap)


# --- webhook ------------------------------------------------------------------------------------------------

def handle_telegram(event, headers):
    if not h.matches_secret(headers.get("x-telegram-bot-api-secret-token"), "telegram-webhook-secret"):
        return h.http(401, "unauthorized")
    check_webhook_once()
    update = json.loads(h.body_of(event) or "{}")
    if "stopped_message_generation" in update:
        import bridge_taps
        # MessageGenerationStopped has no sender. Only the private chat identifies the user.
        event = update["stopped_message_generation"]
        event = event if isinstance(event, dict) else {}
        chat = event.get("chat")
        chat = chat if isinstance(chat, dict) else {}
        user, draft = chat.get("id"), event.get("draft_id")
        valid = (chat.get("type") == "private" and type(user) is int and user > 0
                 and type(draft) is int and draft > 0)
        return bridge_taps.stop_reply(str(user) if valid else "", user, str(draft) if valid else "")
    if update.get("callback_query"):
        return handle_callback_query(update["callback_query"], headers)
    import inbound_rules
    import telegram_inbound
    return inbound_rules.handle(telegram_inbound.parse(update), headers)


def check_webhook_once():
    """Ask (async) for ensure_webhook() once per execution environment. Only in a real Lambda."""
    global _webhook_checked
    if _webhook_checked or not os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return
    _webhook_checked = True
    try:
        h.invoke_self({"webhook_check": True})
    except Exception as e:  # noqa: BLE001  (a reply to the owner matters more)
        print(f"webhook check not started: {e!r}")


def ensure_webhook():
    """Re-register the webhook (same URL and secret) when Telegram's allowed_updates lacks one of
    ALLOWED_UPDATES, e.g. message_reaction on an install set up before reactions. No drop_pending_updates:
    nothing queued at Telegram is lost. -> True if it re-registered."""
    info = telegram_api("getWebhookInfo").get("result") or {}
    url, have = info.get("url") or "", info.get("allowed_updates")
    if not url.endswith("/telegram") or (have and set(ALLOWED_UPDATES) <= set(have)):
        return False
    r = telegram_api("setWebhook", url=url, secret_token=h.secret("telegram-webhook-secret"),
                     allowed_updates=ALLOWED_UPDATES)
    print(f"webhook re-registered with allowed_updates {ALLOWED_UPDATES}: {r.get('ok')}")
    return bool(r.get("ok"))
