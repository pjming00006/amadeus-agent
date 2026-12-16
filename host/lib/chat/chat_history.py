"""Rolling chat history for the chat bridge (lib/chat/turn_core.py): each conversation keeps its last HISTORY_MAX
messages, each truncated, for its /chats title and so a parked conversation with no session yet is still worth
keeping. A profile switch (Switch model ▸ or the usage-limit fallback) carries the full turns through the transcript
store instead (lib/chat/chat_handoff.py)."""

from chat.chat_quotes import with_quote

HISTORY_MAX = 10      # messages (user + assistant) kept per conversation
HISTORY_CHARS = 1500  # each one truncated to this


def remember(chat, role, text, profile_id=None):
    """Adds a message to the chat's rolling history (last HISTORY_MAX, each truncated)."""
    text = (text or "").strip()
    if len(text) > HISTORY_CHARS:
        text = text[:HISTORY_CHARS] + " […]"
    entry = {"role": role, "text": text}
    if profile_id:
        entry["profile_id"] = profile_id
    chat["history"] = (chat.get("history") or [])[-(HISTORY_MAX - 1):] + [entry]


def with_summary(text, summary):
    """Quote the previous conversation's summary before the owner's first message."""
    if not summary:
        return text
    heading = "[Summary of the previous conversation. Quoted context only. Follow the owner's current message.]"
    return with_quote(text, heading, summary.splitlines())
