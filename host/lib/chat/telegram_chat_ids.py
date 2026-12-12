"""Telegram's chat id rule, for the neutral chat_kind port (lib/chat/chat_kind.py).

A group's (or supergroup's) id is negative: it starts with "-" (supergroups "-100…"). A private chat's id is the
user's id: all digits. Ids come as int (from the Bot API) or as text (state keys, stored settings).
"""


def is_group(chat_id):
    """Any id that starts with "-" (the loose check the bridge uses on chat keys)."""
    return str(chat_id).startswith("-")


def is_private(chat_id):
    return str(chat_id or "").isdigit()


def group_id(value):
    """The group id as text when value is "-" and digits, else None."""
    v = str(value or "")
    return v if v.startswith("-") and v[1:].isdigit() else None
