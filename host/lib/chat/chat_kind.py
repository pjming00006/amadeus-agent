"""Is a chat a group or a private chat? Platform-neutral code asks here, never reads the id itself.

The answer is the chat platform's rule. Today that is Telegram's (lib/chat/telegram_chat_ids.py: a group's id
starts with "-", a private chat's is all digits). Ids of other platforms (a Slack id such as "C0123") are neither
a group nor private under it, as before this port; a second platform plugs its own rule in here.
"""

from chat import telegram_chat_ids as _rule


def is_group(chat_id):
    """A group chat's id (the loose check: anything that starts the way the platform's group ids do)."""
    return _rule.is_group(chat_id)


def is_private(chat_id):
    """A private (one-to-one) chat's id."""
    return _rule.is_private(chat_id)


def group_id(value):
    """The well-formed group id as text, else None."""
    return _rule.group_id(value)
