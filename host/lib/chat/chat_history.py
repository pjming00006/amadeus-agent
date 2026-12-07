"""Rolling chat history for the Telegram bridge's usage-limit fallback (lib/chat/telegram_bridge.py):
each chat keeps its last HISTORY_MAX messages, each truncated, so a fallback agent can take over."""

from chat.chat_reply import NOW_LINE

HISTORY_MAX = 10      # messages (user + assistant) kept per chat for a fallback handoff
HISTORY_CHARS = 1500  # each one truncated to this


def remember(chat, role, text, agent=None):
    """Adds a message to the chat's rolling history (last HISTORY_MAX, each truncated)."""
    text = (text or "").strip()
    if len(text) > HISTORY_CHARS:
        text = text[:HISTORY_CHARS] + " […]"
    entry = {"role": role, "text": text}
    if agent:
        entry["agent"] = agent
    chat["history"] = (chat.get("history") or [])[-(HISTORY_MAX - 1):] + [entry]


def handoff_prompt(prev, history, last):
    """First message to the fallback agent: earlier messages as labeled context, then the
    user's message that the previous agent couldn't answer."""
    lines = [f"[Context handoff] You are taking over a Telegram conversation from {prev}, "
             "which hit its usage limit. The earlier messages are below for context only; "
             "don't reply to them."]
    if history:
        lines.append("\n=== Earlier conversation (oldest first) ===")
        for h in history:
            who = "User" if h.get("role") == "user" else (h.get("agent") or prev)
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
    quoted = "\n".join(f"> {line}".rstrip() for line in summary.splitlines())
    return ("[Summary of the previous conversation. Quoted context only. "
            "Follow the owner's current message.]\n" + quoted + "\n\n" + text)
