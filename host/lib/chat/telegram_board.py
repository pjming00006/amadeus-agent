"""Telegram's answer for the open-loops board (lib/chat/board_share.py): every owner chat shares it.

The bridge only runs turns for the owner's own chats (their private chat and the groups it is allowed in), so any
Telegram chat that is a private chat or a group (the chat_kind port's Telegram rule) is one of them.
"""

from chat import chat_kind


def shares_board(chat_key):
    return feed_kind(chat_key) is not None


def feed_kind(chat_key):
    return {"private": "private", "group": "non-private"}.get(chat_kind.classify("telegram", chat_key))
