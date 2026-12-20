"""System-message format for the wake bot: a minimal mirror of host/lib/chat/notice_format.py's
"System messages" section and telegram_format.title_entities (the Lambda can't import host code; keep them in step).

  <emoji> <Short title>          first line, bold (a "bold" entity: nothing to escape)
  Label: value                   details, the same label names everywhere
Buttons: short English Title Case words without emoji. After a tap the message gets
"<emoji> <Result>" appended (✅ Confirmed, 🗑 Discarded...), keeping the title bold (result_edit).
"""

from ra_common.text import clip_units

BUTTON = {
    "stop_reply": "Stop",
    "confirm": "Confirm", "cancel": "Cancel", "send": "Send", "discard": "Discard", "apply": "Apply", "share": "Share",
    "approve": "Approve",
    # The bridge's own buttons (host lib/chat/notice_format.py): bridge_taps.chat_button_ok checks a tap's label.
    "stay": "Stay in Previous", "new_conversation": "New Conversation", "retry": "Retry", "release": "Release",
    # The reply buttons' model menu (lib/chat/chat_handoff.py): a submenu opener and its way back, marked by
    # arrows (docs/STYLE.md "Buttons").
    "switch_model": "Switch model ▸", "back": "◂ Back",
    "ignore": "Ignore", "capabilities": "View Capabilities", "revoke": "Revoke",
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


def result_edit(msg, result):
    """Keep the outcome visible even at the limit. Never extend a quote over it."""
    tail = "\n\n" + clip_units(result, 4093)
    text = clip_units(msg.get("text") or "", 4096 - size(tail))
    entities = [e for e in msg.get("entities") or [] if isinstance(e, dict)
                and e.get("type") in ("bold", "expandable_blockquote")
                and type(e.get("offset")) is int and type(e.get("length")) is int
                and 0 <= e["offset"] < e["offset"] + e["length"] <= size(text)]
    return {"entities": entities, "text": text + tail}


# Lists (/tasks): mirror of notice_format.py's "Lists" section.
TITLE_MAX = 200


def shorten(text, limit=TITLE_MAX):
    """text on one line; over `limit` characters it is cut at the last word boundary with "…"."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit - 1]
    return cut.rstrip(" ,;:·-") + "…"


def split_messages(text, limit=4000):
    """Plain text -> Telegram-sized parts, split between blocks (blank lines), then lines (hard cut last)."""
    text = text.strip()
    if size(text) <= limit:
        return [text] if text else []
    out, cur = [], ""
    for block in text.split("\n\n"):
        units = [block] if size(block) <= limit else [ln[i:i + limit // 2] for ln in block.split("\n")
                                                      for i in range(0, max(len(ln), 1), limit // 2)]
        for unit in units:
            joined = f"{cur}\n\n{unit}" if cur else unit
            if size(joined) <= limit:
                cur = joined
            else:
                out.append(cur)
                cur = unit
    if cur:
        out.append(cur)
    return out
