"""Telegram adapter for task destinations and chat lookups (chats.py).

Ids: an int; a group's is negative and a private chat's is the user's id. Stored and sent as int (some old tasks may
hold the same digits as text, which stays as it is).

A group that became a supergroup has a new id. Telegram names it as parameters.migrate_to_chat_id on a refusal
(migrated_to). Its service message about the same thing is read by telegram_inbound.moved.
"""

import re

import handler as h
import telegram_bot as tb
from chat.telegram_failures import decide, membership_status
from chats import Destination, State
from tgfmt import shorten

PLATFORM = "telegram"
CHAT_ID = re.compile(r"-?[0-9]{1,20}")
TITLE_MAX = 64


def parse(value):
    text = str(value if value is not None else "").strip()
    return Destination(PLATFORM, int(text)) if CHAT_ID.fullmatch(text) else None


def private(destination):
    return str(destination).isdigit()


def group(destination):
    return str(destination).startswith("-") and parse(destination) is not None


def title_of(answer):
    """The title in getChat's answer, on one line."""
    info = answer["result"] if decide("read", answer).ok else None
    title = info.get("title") if isinstance(info, dict) else None
    return shorten(" ".join(str(title).split()), TITLE_MAX) if title else None


def title(destination):
    if not group(destination):
        return None
    return title_of(tb.telegram_answer("getChat", chat_id=int(str(destination))))


def owner_chats():
    return [d for d in map(parse, sorted(h.ALLOWED_USER_IDS)) if d]


def owner_in(destination):
    if destination in owner_chats():
        return True
    if not group(destination):
        return False
    for uid in sorted(h.ALLOWED_USER_IDS):
        r = tb.telegram_answer("getChatMember", chat_id=int(str(destination)), user_id=int(uid))
        if decide("read", r).delay:
            return False
        if membership_status(r):
            return True
    return False


def migrated_to(destination, answer):
    """A group that became a supergroup -> its new Destination, else None. answer: getChat's on the old id.
    Telegram's migrate_to_chat_id on a getChat refusal, or, when getChat still answers for a basic group (type
    "group" or none), on getChatMember's refusal for an allowlisted user: the one call seen to carry it live
    (2026-12-04, the dev chat). Whether getChat refuses an old group is unverified."""
    status = decide("read", answer)
    if status.ok:
        info = answer["result"]
        if not isinstance(info, dict) or info.get("type") not in (None, "group") or not h.ALLOWED_USER_IDS:
            return None
        member = tb.telegram_answer("getChatMember", chat_id=int(str(destination)),
                                    user_id=int(sorted(h.ALLOWED_USER_IDS)[0]))
        status = decide("read", member)
    new = status.moved_to
    new = parse(new) if new else None
    return new if new != destination else None


def state(destination, *, follow=True):
    if parse(destination) is None:
        return State()
    answer = tb.telegram_answer("getChat", chat_id=int(str(destination)))
    status = decide("read", answer)
    if status.outcome in ("unknown", "limited") or (status.ok and not isinstance(answer["result"], dict)):
        return State()
    new = migrated_to(destination, answer) if follow else None
    if status.ok:
        return State(title_of(answer), not new, new)
    # A refusal can concern the request itself, without saying anything about the destination.
    reachable = False if status.unavailable or status.chat_reason == "migrated" else None
    return State(None, reachable, new, status.reason)
