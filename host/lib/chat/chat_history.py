"""Rolling chat history for the Telegram bridge's usage-limit fallback (lib/chat/telegram_bridge.py):
each chat keeps its last HISTORY_MAX messages, each truncated, so a fallback agent can take over."""

from chat import chat_selection
from chat.chat_reply import NOW_LINE
from chat.telegram_reply import with_quote

HISTORY_MAX = 10      # messages (user + assistant) kept per chat for a fallback handoff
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


def handoff_prompt(prev, history, last, *, registry=None):
    """First message to the fallback agent: earlier messages as labeled context, then the
    user's message that the previous agent couldn't answer."""
    lines = [f"[Context handoff] This conversation was running on {prev}. "
             "The earlier messages are included as context. Answer the owner's latest message."]
    if history:
        lines.append("\n=== Earlier conversation (oldest first) ===")
        for h in history:
            who = "User" if h.get("role") == "user" else prev
            if id_ := h.get("profile_id"):
                who = chat_selection.name(id_, registry)
            text = h.get("text", "")
            lines.append(f"--- {who}:\n{text if h.get('role') == 'user' else NOW_LINE.sub('', text)}")
        lines.append("=== End of earlier conversation ===")
    else:
        lines.append("(No earlier messages were kept.)")
    if last:
        lines.append(f"\nThe user's latest message, not answered yet. Answer it now:\n\n{last}")
    else:
        lines.append("\nThere's no unanswered message. Reply in one short sentence that you're ready to continue.")
    return "\n".join(lines)


def with_summary(text, summary):
    """Quote the previous conversation's summary before the owner's first message."""
    if not summary:
        return text
    heading = "[Summary of the previous conversation. Quoted context only. Follow the owner's current message.]"
    return with_quote(text, heading, summary.splitlines())
