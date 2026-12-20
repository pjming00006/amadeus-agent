"""Platform-neutral text for system messages and cards (notices, buttons, lists). Stdlib only.

Everything the system itself sends (not the agents' replies) follows one format (docs/STYLE.md "System messages"):
  <emoji> <Short title>          first line, shown bold by the chat adapter
  Label: value                   details, one per line, the same label names everywhere
  Free text                      (optional) one short sentence per line
Buttons are short English Title Case verbs without emoji (BUTTON); after a tap the message gets
"<emoji> <Result>" appended (✅ Confirmed, 🗑 Discarded...).

Cards built as Markdown (the pinned overview) use **bold** and md_escape() for literal text; the chat adapter
renders them (Telegram: telegram_format.card_html). The wake-bot Lambda can't import host code:
terraform/modules/wake-bot/src/tgfmt.py mirrors this module (keep the two in step).
"""

import re

import host_config  # noqa: F401  (sets up the host’s ra_common import path)
from ra_common.text import Detailed as Detailed  # shared by host notices, root previews and the wake bot

# The characters md_escape() puts a backslash before (a regex character class body). Chat adapters that render the
# Markdown read the same set back (Telegram: telegram_format.BACKSLASH).
MD_SPECIAL = r"\\`*_{}\[\]()#+\-.!|~>"

# --- System messages --------------------------------------------------------------

BUTTON = {
    "stop_reply": "Stop",
    "confirm": "Confirm", "cancel": "Cancel", "send": "Send", "discard": "Discard", "apply": "Apply", "share": "Share",
    "approve": "Approve",
    "stay": "Stay in Previous", "new_conversation": "New Conversation", "retry": "Retry", "release": "Release",
    # The reply buttons' model menu (lib/chat/chat_handoff.py): a submenu opener and its way back, marked by
    # arrows (docs/STYLE.md "Buttons").
    "switch_model": "Switch model ▸", "back": "◂ Back",
    "ignore": "Ignore", "capabilities": "View Capabilities", "revoke": "Revoke",
}


def sync_button(number):
    """The PR conflicts card's button for one PR (lib/devjobs/pr_sync.py)."""
    return f"Sync #{number}"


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


def md_escape(text):
    """Literal text inside Markdown sent with markdown=True (e.g. a task's summary in a title)."""
    return re.sub(f"([{MD_SPECIAL}])", r"\\\1", str(text))


# --- Lists (/jobs, /tasks) ------------------------------------------------------------
# One card per item, cards separated by a blank line (docs/STYLE.md "Lists"). Titles are shown in full;
# only very long ones are cut, at a word boundary. A list too long for one message is split between cards
# by the chat adapter (Telegram: telegram_format.split_messages).

TITLE_MAX = 200


def shorten(text, limit=TITLE_MAX):
    """text on one line; over `limit` characters it is cut at the last word boundary with "…"."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit - 1]
    return cut.rstrip(" ,;:·-") + "…"


def compact_duration(seconds):
    """"45s", "26m", "1h12m", "2d3h" (None for a missing or negative value)."""
    if seconds is None or seconds < 0:
        return None
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h{m}m" if m else f"{h}h"
    d, h = divmod(h, 24)
    return f"{d}d{h}h" if h else f"{d}d"
