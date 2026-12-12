"""Telegram's chat id rule, for the neutral chat_kind port (lib/chat/chat_kind.py).

A group's (or supergroup's) id is negative: it starts with "-" (supergroups "-100…"). A private chat's id is the
user's id: all digits. Ids come as int (from the Bot API) or as text (state keys, stored settings).
"""

import re


def is_group(chat_id):
    """Any id that starts with "-" (the loose check the bridge uses on chat keys)."""
    return str(chat_id).startswith("-")


def is_group_text(text):
    """is_group for a caller that only ever has text: a str method on the value as given (a non-str raises)."""
    return text.startswith("-")


def is_group_int(value):
    """An int id (as the Bot API gives it) that is a group's: compared by sign, so any size works."""
    return type(value) is int and value < 0


def is_private(chat_id):
    return str(chat_id or "").isdigit()


def group_id(value):
    """The group id as text when value is "-" and digits, else None."""
    v = str(value or "")
    return v if v.startswith("-") and v[1:].isdigit() else None


def saved_group_id(text):
    """text when it is "-" and ASCII digits (a saved setting's strict form), else None."""
    return text if re.fullmatch(r"-[0-9]+", text) else None
