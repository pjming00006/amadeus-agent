"""Telegram adapter for the send port (cards.py): the only wake-bot module that renders cards, command answers and
notices to Telegram.

Rendering: a Card's Actions become an inline keyboard; each button's callback data is
"<kind>:<action>[:<request_id>[:<token>]]" (Telegram allows 64 bytes; the deploy card's is the longest at 62).
PLAIN cards omit title styling, TITLED cards bold the first line. Either can designate one secondary
section. HTML cards use parse_mode HTML. Every card is sent without link previews.

Answers: a reply is the webhook's response body, so it needs no extra request and no bot token. answer_long() splits
a text over REPLY_TEXT_MAX UTF-16 units between its blank-line blocks, sends the first parts and returns the last.

Taps: parse() turns a callback query into a cards.Tap. Its labels are those of every button in the tapped message
that carries the same callback data (the agent holds the bot token, so it could relabel buttons or copy them under
a message of its own: producers check labels and text). Its markup is PLAIN when the message has only Telegram's
automatic entities, TITLED when it also has exactly the bold title, else FORMATTED (spoilers, hidden links and
the like can disguise text). Its place is GROUP, PRIVATE or OTHER from the tapped message's chat type ("" with
no chat), and its formatting is the message's entities, kept opaque for append_result(). authentic() re-reads the
webhook secret from SSM and compares it with the request's header (a rotated secret takes effect at once, unlike the
per-environment cache the webhook entry uses).

Routing: route() is the owner-only group check for approvals (getChatMember, getChatMemberCount): a group is used
only when the owner is in it and it has no one else but the bot; otherwise the owner's private chat (a private
chat's id is the user's id), and a group with other people in it gets MOVED_NOTICE.

Bridge buttons (bridge_taps.py): append_result() adds a line under the tapped message, keeping its bold title and
buttons as they were (telegram_bot.append_result); bridge_chat() is the tapped message's chat id as the bridge's queue
messages carry it.
"""

import re

import handler as h
import telegram_bot as tb
from cards import FORMATTED, GROUP, HTML, OTHER, PLAIN, PRIVATE, TITLED, Sent, Tap
from chat.telegram_failures import chat_failure_reason
from telegram_inbound import REPLY_TEXT_MAX, group_chat
from tgfmt import notice, result_edit, size, split_messages, title_entities

DATA = re.compile(r"([a-z]{1,16}):([A-Za-z0-9_-]{1,40})(?::([A-Za-z0-9_-]{1,64}))?(?::([A-Za-z0-9_-]{1,64}))?")
# Entities Telegram adds by itself to plain text. Anything else (spoiler, text_link, custom emoji,
# expandable blockquote, ...) can hide or disguise text, so only a producer with a matching range can accept a fold.
AUTO_ENTITIES = {"url", "email", "phone_number", "mention", "hashtag", "cashtag", "bot_command"}
TEXT_MAX = 4096
MEMBER_STATUSES = {"creator", "administrator", "member"}
OWNER_ONLY_GROUP = 2  # the owner and the bot
MOVED_NOTICE = notice("↪️ Approval sent to your private chat", ("Reason", "this group has other members."))


# --- rendering and sending ---------------------------------------------------------------------------

def telegram_send(chat_id, text, **extra):
    """sendMessage (no link previews, bold title) -> the Bot API's answer. extra: reply_markup, title=False, ..."""
    # Read HTTP refusals for optional card entities so send() can retry fully visible text.
    call = tb.telegram_answer if "entities" in extra else tb.telegram_api
    return call("sendMessage", chat_id=chat_id, text=text, disable_web_page_preview=True, **tb.titled(text, extra))


def telegram_reply(chat_id, text, **extra):
    # Telegram accepts a Bot API call as the webhook's response body, so a
    # reply needs no extra request (and no bot token). extra: parse_mode, reply_markup, title=False.
    return tb.webhook_call("sendMessage", chat_id=chat_id, text=text, disable_web_page_preview=True,
                           **tb.titled(text, extra))


def callback_data(action):
    return ":".join(part for part in (action.kind, action.action, action.request_id, action.token) if part)


def keyboard(card):
    return {"inline_keyboard": [[{"text": a.label, "callback_data": callback_data(a)} for a in row]
                                for row in card.actions]}


def quote(text, detail):
    if not detail or not text or text.count(detail) != 1:
        return []
    before, _, after = text.partition(detail)
    if not before.endswith("\n") or (after and not after.startswith("\n")):
        return []
    return [{"type": "expandable_blockquote", "offset": size(before), "length": size(detail)}]


def matches_detail(tap, detail, *, titled=False):
    expected = quote(tap.text, detail)
    if not expected or not isinstance(tap.formatting, list):
        return False
    if titled:
        expected = title_entities(tap.text) + expected
    explicit = [e for e in tap.formatting if not isinstance(e, dict) or e.get("type") not in AUTO_ENTITIES]
    return explicit == expected and all(type(e[k]) is int for e in explicit for k in ("offset", "length"))


def legacy_deploy_markup(tap, sha):
    """Old HTML overview: only the known title, short head and exact commit could be styled."""
    allowed = []
    for kind, label, value in (("bold", "🚀 ", "Deploy main"), ("bold", "\nMain: ", sha[:7]),
                               ("code", "\nCommit: ", sha)):
        before, sep, _ = tap.text.partition(label + value)
        if sep:
            allowed.append({"type": kind, "offset": size(before + label), "length": size(value)})
    return all(isinstance(e, dict) and (e in allowed or e.get("type") in AUTO_ENTITIES)
               for e in tap.formatting or [])


def extra(card):
    """sendMessage options for telegram_send / telegram_reply (which add the bold title unless title=False)."""
    out = {"parse_mode": "HTML"} if card.style == HTML else {} if card.style == TITLED else {"title": False}
    if card.detail and (fold := quote(card.text, card.detail)):
        out["entities"] = (title_entities(card.text) if card.style == TITLED else []) + fold
    if card.actions:
        out["reply_markup"] = keyboard(card)
    return out


def sent(answer):
    if not isinstance(answer, dict):
        return Sent(False)
    ok = bool(answer.get("ok"))
    code = answer.get("error_code", 400)
    return Sent(ok, (answer.get("result") or {}).get("message_id") if ok else None, answer.get("description"),
                answer.get("ok") is False and type(code) is int and 400 <= code < 500)


def send(card):
    options = extra(card)
    result = sent(telegram_send(card.destination, card.text, **options))
    if result.refused and "entities" in options and "entit" in (result.error or "").lower():
        # Only retry definite formatting refusals. Never duplicate an ambiguous send.
        options.pop("entities")
        return sent(telegram_send(card.destination, card.text, **options))
    return result


def try_send(card):
    options = extra(card)
    return sent(tb.telegram_answer("sendMessage", chat_id=card.destination, text=card.text,
                                   disable_web_page_preview=True, **tb.titled(card.text, options)))


def reply(card):
    return telegram_reply(card.destination, card.text, **extra(card))


def answer_long(destination, text):
    """The first parts are sent now, the last is the webhook response (Telegram runs it after this invocation, so
    the parts stay in order). Split between cards."""
    parts = split_messages(text, REPLY_TEXT_MAX) or [text]
    for n, part in enumerate(parts[:-1]):
        telegram_send(destination, part, title=n == 0)
    return telegram_reply(destination, parts[-1], **({} if len(parts) == 1 else {"title": False}))


def clear_sent(destination, message):
    return tb.telegram_api("editMessageReplyMarkup", chat_id=destination, message_id=message,
                           reply_markup={"inline_keyboard": []})


def edit_sent(destination, message, text):
    return tb.telegram_api("editMessageText", chat_id=destination, message_id=message, text=text,
                           disable_web_page_preview=True)


# --- routing -----------------------------------------------------------------------------------------

def route(asked, owner):
    if type(asked) is not int or asked >= 0 or owner is None:
        return owner, None, None
    answer = tb.telegram_answer("getChatMember", chat_id=asked, user_id=owner)
    member = answer.get("result") if isinstance(answer, dict) and answer.get("ok") else None
    status = member.get("status") if isinstance(member, dict) else None
    allowed = status in MEMBER_STATUSES or (status == "restricted" and member.get("is_member") is True)
    if not allowed:
        absent = status in ("left", "kicked") or (status == "restricted" and member.get("is_member") is False)
        return owner, None, "owner_absent" if absent else chat_failure_reason(answer)
    answer = tb.telegram_answer("getChatMemberCount", chat_id=asked)
    count = answer.get("result") if isinstance(answer, dict) and answer.get("ok") else None
    if type(count) is int:
        if 0 < count <= OWNER_ONLY_GROUP:
            return asked, None, None
        return owner, asked, "cannot_post"
    return owner, None, chat_failure_reason(answer)


def tell_moved(group):
    if not group:
        return
    try:
        telegram_send(group, MOVED_NOTICE)
    except Exception as e:  # noqa: BLE001 (the request itself is shown already)
        print(f"moved notice to {group} failed: {e.__class__.__name__}")


# --- taps --------------------------------------------------------------------------------------------

def tapped_labels(msg, data):
    """Labels of the buttons carrying `data` in the message the owner tapped (as Telegram reports it)."""
    rows = ((msg.get("reply_markup") or {}).get("inline_keyboard") or []) if isinstance(msg, dict) else []
    return [b.get("text") for row in rows if isinstance(row, list) for b in row
            if isinstance(b, dict) and b.get("callback_data") == data]


def markup(text, entities):
    if not isinstance(entities, list):
        return FORMATTED
    if all(isinstance(e, dict) and e.get("type") in AUTO_ENTITIES for e in entities):
        return PLAIN
    explicit = [e for e in entities if not isinstance(e, dict) or e.get("type") not in AUTO_ENTITIES]
    if explicit == title_entities(text):
        return TITLED
    return FORMATTED


def place(chat):
    """GROUP for a group or supergroup, PRIVATE for a one-to-one chat, OTHER for a channel or anything else; "" for
    no chat (or a falsy chat id)."""
    if not isinstance(chat, dict) or not chat.get("id"):
        return ""
    return GROUP if group_chat(chat) else PRIVATE if chat.get("type") == "private" else OTHER


def parse(cq, headers=None):
    cq = cq if isinstance(cq, dict) else {}
    data = cq.get("data") if isinstance(cq.get("data"), str) else ""
    msg = cq.get("message") if isinstance(cq.get("message"), dict) else {}
    chat = (msg.get("chat") or {}).get("id") if isinstance(msg.get("chat"), dict) else None
    m = DATA.fullmatch(data)
    kind, action, request_id, token = (m[1], m[2], m[3] or "", m[4] or "") if m else (data.split(":", 1)[0], "", "", "")
    text = msg.get("text") if isinstance(msg.get("text"), str) else None
    date = msg.get("date")
    return Tap(kind=kind, action=action, request_id=request_id, token=token, data=data,
               actor=str((cq.get("from") or {}).get("id", "")), destination="" if chat is None else str(chat),
               message=msg.get("message_id"), text=text, shown_at=date if type(date) is int else None,
               labels=tuple(tapped_labels(msg, data)), markup=markup(text, msg.get("entities") or []),
               place=place(msg.get("chat")), formatting=msg.get("entities"), raw=(cq, headers or {}),
               posted_as_chat=bool(msg.get("sender_chat")))


def webhook_secret_now():
    """The webhook secret straight from SSM, not the per-environment cache: after a rotation a warm
    environment could otherwise still accept the old one, which the host could read before the IAM Deny."""
    return h.ssm_value(f"{h.SECRETS_PREFIX}/telegram-webhook-secret")


def authentic_request(headers):
    """The webhook request carries the current secret (also for commands that change something)."""
    return h.same((headers or {}).get("x-telegram-bot-api-secret-token"), webhook_secret_now())


def authentic(tap):
    return authentic_request(tap.raw[1])


def _query(tap):
    cq, _ = tap.raw
    msg = cq.get("message") if isinstance(cq.get("message"), dict) else {}
    return cq, msg, (msg.get("chat") or {}).get("id") if isinstance(msg.get("chat"), dict) else None


def toast(tap, text):
    return tb.answer_callback(_query(tap)[0], text)


def ack(tap, text):
    return tb.answer_ok(_query(tap)[0], text)


def finish(tap, line):
    _, msg, chat = _query(tap)
    return tb.webhook_call("editMessageText", chat_id=chat, message_id=msg.get("message_id"),
                           **result_edit(msg, line), disable_web_page_preview=True)


def clear(tap):
    _, msg, chat = _query(tap)
    return tb.webhook_call("editMessageReplyMarkup", chat_id=chat, message_id=msg.get("message_id"),
                           reply_markup={"inline_keyboard": []})


def append_result(tap, line):
    _, msg, chat = _query(tap)
    return tb.append_result(chat, msg, line)


def bridge_chat(tap):
    return _query(tap)[2]


def bridge_body(tap, *, about_card=True, copy_buttons=False, **extra_fields):
    _, msg, chat = _query(tap)
    if not about_card:
        return {"chat_id": chat, "user_id": tap.actor, "text": "", **extra_fields}
    if copy_buttons:
        rows = (msg.get("reply_markup") or {}).get("inline_keyboard", [])
        buttons = []
        for row in rows:
            pairs = []
            for button in row:
                data = button.get("callback_data", "")
                match = DATA.fullmatch(data)
                if match and (match[1], match[3], match[4]) == (tap.kind, tap.request_id, tap.token):
                    pairs.append((button["text"], data))
            if pairs:
                buttons.append(pairs)
        extra_fields["card_buttons"] = buttons
    return tb.chat_body(chat, tap.actor, msg, "", **extra_fields)
