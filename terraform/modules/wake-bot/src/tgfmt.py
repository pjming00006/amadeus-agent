"""System-message format for the wake bot: a minimal mirror of host/lib/telegram_format.py's
"System messages" section (the Lambda can't import host code; keep the two in step).

  <emoji> <Short title>          first line, bold (a "bold" entity: nothing to escape)
  Label: value                   details, the same label names everywhere
Buttons: short English Title Case words without emoji. After a tap the message gets
"<emoji> <Result>" appended (✅ Confirmed, 🗑 Discarded...), keeping the title bold (kept_bold).
"""

BUTTON = {
    "confirm": "Confirm", "cancel": "Cancel", "send": "Send", "discard": "Discard", "share": "Share",
    "approve": "Approve",
}


def size(text):
    """Telegram counts in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def notice(head, *lines):
    """head ("<emoji> <Title>") + detail lines: strings, or (label, value) pairs shown as "Label: value".
    None, "" and pairs whose value is None or "" are left out."""
    out = [head]
    for line in lines:
        if isinstance(line, tuple):
            label, value = line
            if value not in (None, ""):
                out.append(f"{label}: {value}")
        elif line:
            out.append(line)
    return "\n".join(out)


def title_entities(text):
    """A bold entity over the message's first line (its title), for sendMessage's "entities"."""
    first = (text or "").split("\n", 1)[0].rstrip()
    n = size(first)
    return [{"type": "bold", "offset": 0, "length": n}] if n else []


def kept_bold(msg):
    """The tapped message's bold entities, for an editMessageText that appends to its text (offsets stay)."""
    return [e for e in (msg or {}).get("entities") or [] if isinstance(e, dict) and e.get("type") == "bold"]
