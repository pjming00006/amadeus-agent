"""Telegram replies/quotes, for the chat bridge.

When the owner replies to (or quotes part of) a message, the wake-bot Lambda adds "reply_to" to
the SQS body (reply_of() in its handler.py): {"from": "bot"|"owner"|"other", "name", "text",
"partial", "media"}. with_reply() turns it into a prefix on the agent's prompt, e.g.

    [Replying to the bot's message:]
    > quoted line 1
    > quoted line 2

    <owner's new text>

It's only context: slash commands are parsed from the owner's own text before this runs.
"""

import re

REPLY_QUOTE_MAX = 2000
# The "[codex] " / "[claude (alt)] " prefix the bridge puts on replies (labeled() in telegram_bridge.py).
LABEL = re.compile(r"\A\[[a-z0-9_-]{1,32}(?: \([a-z0-9_-]{1,32}\))?\] ")


def with_reply(text, reply):
    """text with the quoted message in front (unchanged when reply is empty). The quote is cut to
    REPLY_QUOTE_MAX chars and a bot message loses its agent label."""
    if not isinstance(reply, dict):
        return text
    who = reply.get("from")
    quoted = str(reply.get("text") or "").strip()
    if who == "bot":
        quoted = LABEL.sub("", quoted, count=1)
    if len(quoted) > REPLY_QUOTE_MAX:
        quoted = quoted[:REPLY_QUOTE_MAX].rstrip() + " … [quote truncated]"
    media = str(reply.get("media") or "")
    lines = ([media] if media else []) + (quoted.splitlines() if quoted else [])
    if not lines:
        return text
    whose = ("the bot's message" if who == "bot" else "your earlier message" if who == "owner" else
             f"a message from {reply['name']}" if reply.get("name") else "a message")
    head = f"[Replying to {'part of ' if reply.get('partial') else ''}{whose}:]"
    block = "\n".join([head] + [f"> {line}".rstrip() for line in lines])
    return f"{block}\n\n{text}" if text else block
