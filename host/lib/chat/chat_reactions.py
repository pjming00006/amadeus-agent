"""The owner's emoji reactions to the bot's messages (Telegram message_reaction), for the chat bridge.

The wake-bot Lambda queues the owner's reactions in their private chat or a group (handle_reaction in its
handler.py; Telegram sends group reactions only while the bot is an administrator there) as
{"chat_id", "user_id", "reaction": {"message_id", "emoji": [labels now], "old": [labels before], "date"}},
without waking the host. The bridge's main thread stores them here (note): no turn, no reply. The next chat
turn of the reacted message's conversation gets one context line per reaction in front of its prompt (take,
with_lines), e.g.

    [owner reacted 👍 to your message from 19:24: "Booked the 9:10 flight to Kyoto, seat 32A…"]

Which conversation: that chat's message index (lib/chat/conversations.py "msgs", which keeps the start of each
bot reply). A message whose conversation is gone goes to the current one (with its excerpt); a message that isn't indexed
(a notice, a button message, older than the index) is dropped quietly.

Chat state "reactions": pending, oldest first: [{"mid", "conv_id", "emoji": [..], "removed": bool,
"at" (epoch of the reaction), "msg_at" (epoch of the reacted message), "excerpt"}]. A newer update for the
same message replaces its pending one; taking all reactions off a message cancels its pending one (or, when
it was already delivered, queues a "removed" line). At most PER_CONV per conversation, none older than MAX_DAYS.
The same list also holds ready-made context lines from other features (add_line: {"key", "conv_id", "line",
"at"}, e.g. the owner's decisions on the agent's requests, lib/chat/chat_decisions.py): same cap, expiry and turn.

Pure functions on the chat dict: the bridge holds its state lock and saves.
"""

import time
from datetime import datetime

from chat import chat_kind, conversations
import host_config  # same directory
from tracing import tracing

log = host_config.log

PER_CONV = 10
MAX_DAYS = 7
LABELS_MAX = 5
LABEL_CHARS = 16


def labels(values):
    """The Lambda's reaction labels, cleaned: one line each, short, at most LABELS_MAX."""
    out = []
    for v in values if isinstance(values, list) else []:
        v = " ".join(str(v or "").split())[:LABEL_CHARS]
        if v and v not in out:
            out.append(v)
    return out[:LABELS_MAX]


def note(chat, reaction, t=None):
    """Store one message_reaction update for its conversation's next turn. -> the pending entry, or None
    (cancelled, or the message isn't known)."""
    t = t or int(time.time())
    mid = reaction.get("message_id") if isinstance(reaction, dict) else None
    if not isinstance(mid, int):
        return None
    new, old = labels(reaction.get("emoji")), labels(reaction.get("old"))
    pending = [r for r in chat.get("reactions") or [] if isinstance(r, dict)]
    had = any(r.get("mid") == mid for r in pending)
    pending = [r for r in pending if r.get("mid") != mid]  # the newest state of a message wins
    entry = None
    found = conversations.entry_of(chat, mid)
    if found and (new or (old and not had)):
        conv_id, msg_at, short = found
        if conv_id != chat.get("conv_id") and conv_id not in (chat.get("convs") or {}):
            conv_id = chat.get("conv_id")  # its conversation is gone: the current one
        if conv_id:
            at = reaction.get("date") if isinstance(reaction.get("date"), int) else t
            entry = {"mid": mid, "conv_id": conv_id, "emoji": new or old, "removed": not new, "at": at,
                     "msg_at": msg_at, "excerpt": short}
            pending.append(entry)
    chat["reactions"] = prune(pending, t)
    if not chat["reactions"]:
        chat.pop("reactions")
    return entry


def add_line(chat, conv_id, key, text, t=None):
    """Keep a ready context line for conversation conv_id's next turn; a pending line with the same key is
    replaced (its newer state wins)."""
    t = t or int(time.time())
    pending = [r for r in chat.get("reactions") or [] if isinstance(r, dict) and not (key and r.get("key") == key)]
    pending.append({"key": key, "conv_id": conv_id, "line": str(text), "at": t})
    chat["reactions"] = prune(pending, t)


def prune(pending, t=None):
    """Drop reactions older than MAX_DAYS, then all but the newest PER_CONV of each conversation."""
    t = t or int(time.time())
    fresh = [r for r in pending if t - (r.get("at") or 0) <= MAX_DAYS * 86400]
    kept, seen = [], {}
    for r in reversed(fresh):
        seen[r.get("conv_id")] = seen.get(r.get("conv_id"), 0) + 1
        if seen[r.get("conv_id")] <= PER_CONV:
            kept.append(r)
    return kept[::-1]


def take(chat, conv_id, tz=None, t=None):
    """The context lines for conversation conv_id's turn that starts now (removed from the chat). -> [str]."""
    pending = prune([r for r in chat.get("reactions") or [] if isinstance(r, dict)], t)
    mine = [r for r in pending if conv_id and r.get("conv_id") == conv_id]
    rest = [r for r in pending if r not in mine]
    if rest:
        chat["reactions"] = rest
    else:
        chat.pop("reactions", None)
    return [line(r, tz, t) for r in mine]


def when(epoch, tz=None, t=None):
    """"19:24" today, else "12/01 19:24" (owner's local time)."""
    zone = host_config.zone(tz or "UTC")
    at = datetime.fromtimestamp(epoch or 0, zone)
    today = datetime.fromtimestamp(t or time.time(), zone).date()
    return at.strftime("%H:%M" if at.date() == today else "%m/%d %H:%M")


def line(r, tz=None, t=None):
    """One pending reaction (or ready-made line, add_line) as the agent's context line."""
    if r.get("line"):
        return r["line"]
    emoji = " ".join(labels(r.get("emoji"))) or "?"
    short = r.get("excerpt")
    what = (f'your message from {when(r.get("msg_at"), tz, t)}: "{short}"' if short else
            f'a message from {when(r.get("msg_at"), tz, t)}')
    if r.get("removed"):
        return f"[owner removed their {emoji} reaction from {what}]"
    return f"[owner reacted {emoji} to {what}]"


def with_lines(text, lines):
    """text with the context lines in front (unchanged without any)."""
    if not lines:
        return text
    return "\n".join(lines) + (f"\n\n{text}" if text else "")


# --- The bridge's two calls ------------------------------------------------------------------------

def receive(bridge, body, save):
    """Main thread: a queued reaction (the SQS message is already deleted). Only the owner's count; a chat
    the bridge doesn't know yet has nothing to react to."""
    reaction = body.get("reaction") if isinstance(body.get("reaction"), dict) else {}
    # the trace: counts and flags only, never the emoji or the message's text
    meta = {"group": chat_kind.is_group(body.get("chat_id") or ""), "emoji": len(labels(reaction.get("emoji"))),
            "emoji_before": len(labels(reaction.get("old")))}
    if str(body.get("user_id")) not in bridge.allowed:
        log(f"ignored reaction from user {body.get('user_id')}")
        tracing.write_action("bridge", "chat.reaction", "refused", "not_owner", tracing.new_trace_id(), **meta)
        return
    with bridge.lock:
        chat = bridge.state.get(str(body.get("chat_id")))
        kept = note(chat, reaction) if chat is not None else None
        save(bridge.state)
    log(f"chat {body.get('chat_id')}: reaction to message {reaction.get('message_id')} "
        f"{'kept for conversation ' + kept['conv_id'] if kept else 'not kept'}")
    reason = None if kept else ("unknown_chat" if chat is None else "not_kept")
    tracing.write_action("bridge", "chat.reaction", "ok", reason, tracing.new_trace_id(), kept=bool(kept),
                         removed=bool(kept and kept["removed"]), **meta)


def for_turn(state, key, turn, text, tz, save):
    """Worker: the chat turn's prompt, with the reactions waiting for its conversation (turn.conv_id) in front."""
    with turn.lock:
        lines = [] if turn.aborted else take(state.get(key) or {}, turn.conv_id, tz)
        if lines:
            save(state)
    return with_lines(text, lines)
