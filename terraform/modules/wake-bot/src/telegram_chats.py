"""Telegram adapter for task destinations and chat lookups (chats.py).

Ids: an int; a group's is negative and a private chat's is the user's id. Stored and sent as int (some old tasks may
hold the same digits as text, which stays as it is).

A group that became a supergroup has a new id. Telegram names it as parameters.migrate_to_chat_id on a refusal
(migrated_to), and in a service message: migrate_to_chat_id in the old group, migrate_from_chat_id in the new one
(parse_move; both may come).
"""

import re

import handler as h
from chats import Destination, State
from tgfmt import shorten

PLATFORM = "telegram"
CHAT_ID = re.compile(r"-?[0-9]{1,20}")
MEMBER = ("creator", "administrator", "member", "restricted")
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
    title = (answer.get("result") or {}).get("title") if isinstance(answer, dict) and answer.get("ok") else None
    return shorten(" ".join(str(title).split()), TITLE_MAX) if title else None


def title(destination):
    if not group(destination):
        return None
    return title_of(h.telegram_answer("getChat", chat_id=int(str(destination))))


def owner_chats():
    return [d for d in map(parse, sorted(h.ALLOWED_USER_IDS)) if d]


def owner_in(destination):
    if destination in owner_chats():
        return True
    if not group(destination):
        return False
    for uid in sorted(h.ALLOWED_USER_IDS):
        r = h.telegram_answer("getChatMember", chat_id=int(str(destination)), user_id=int(uid))
        status = ((r or {}).get("result") or {}).get("status") if isinstance(r, dict) and r.get("ok") else None
        if status in MEMBER:
            return True
    return False


def migrated_to(destination, answer):
    """A group that became a supergroup -> its new Destination, else None. answer: getChat's on the old id.
    Telegram's migrate_to_chat_id on a getChat refusal, or, when getChat still answers for a basic group (type
    "group" or none), on getChatMember's refusal for an allowlisted user: the one call seen to carry it live
    (2026-12-04, the dev chat). Whether getChat refuses an old group is unverified."""
    if not answer.get("ok"):
        new = (answer.get("parameters") or {}).get("migrate_to_chat_id")
    elif (answer.get("result") or {}).get("type") not in (None, "group") or not h.ALLOWED_USER_IDS:
        return None
    else:
        r = h.telegram_answer("getChatMember", chat_id=int(str(destination)),
                              user_id=int(sorted(h.ALLOWED_USER_IDS)[0]))
        new = (r.get("parameters") or {}).get("migrate_to_chat_id") \
            if isinstance(r, dict) and not r.get("ok") else None
    new = parse(new) if new else None
    return new if new != destination else None


def state(destination, *, follow=True):
    if parse(destination) is None:
        return State()
    answer = h.telegram_answer("getChat", chat_id=int(str(destination)))
    if not isinstance(answer, dict):
        return State()
    new = migrated_to(destination, answer) if follow else None
    if answer.get("ok"):
        return State(title_of(answer), not new, new)
    return State(None, False, new, answer.get("description"))


def parse_move(message):
    chat = (message.get("chat") or {}).get("id")
    old, new = (chat, message.get("migrate_to_chat_id")) if message.get("migrate_to_chat_id") else \
        (message.get("migrate_from_chat_id"), chat)
    if not (isinstance(old, int) and isinstance(new, int) and old < 0 and new < 0 and old != new):
        return None
    return Destination(PLATFORM, old), Destination(PLATFORM, new)
