"""The open-loops board's turn-context provider: the short block an owner turn gets in front of its message.

    [Open loops, shared by the owner's chats (owner items first, 3 of 11; `loops list` for all):
    - a1b2c3 · owner · 12/18 22:10 · wait until the migration is done before deploying
    - d4e5f6 · agent · 12/19 08:02 · [ops] Ask the owner before merging PR #331
    - …]

Owner items come first, then the rest, each most recently updated first, at most board_items_per_turn (default 8;
0 turns the block off). Each line is at most store.TEXT_MAX characters of text plus a short head, so the block stays
under block_limit(n). An empty or missing board adds nothing and doesn't read the settings.

Which conversations get it is the caller's: the chat bridge asks its platform's adapter
(lib/chat/board_share.py) and passes the answer as `shares`. Nothing here knows a platform or a group.

Never fails a turn: any problem is logged and traced (action "board.context", outcome "error", the exception's
class name) and the turn goes on without the block. A turn with a block traces "ok" with the size and item counts.
"""

import time

import host_config  # host/lib
from board import store
from tracing import tracing

HEAD = "[Open loops, shared by the owner's chats (owner items first, {shown} of {total}; `loops list` for all):"
LINE_HEAD = 48  # "- " + id + author + local time + separators + "[space] " brackets, without the space's own text


def block_limit(n):
    """The most characters a block of n items can have."""
    head = len(HEAD.format(shown=n, total=store.MAX_LIVE))
    return head + n * (LINE_HEAD + 64 + store.TEXT_MAX + 1) + 2


def line(item, tz_name, now):
    space = f"[{item['space']}] " if item.get("space") else ""
    return f"- {item['id']} · {item['author']} · {host_config.compact_time(item['updated'], tz_name, now)} · {space}{item['text']}"


def block(items, per_turn, tz_name, now):
    """(block text or "", shown, total) for the live, ordered items."""
    if per_turn <= 0 or not items:
        return "", 0, len(items)
    shown = items[:per_turn]
    lines = [HEAD.format(shown=len(shown), total=len(items)), *(line(i, tz_name, now) for i in shown)]
    return "\n".join(lines) + "]", len(shown), len(items)


def for_turn(text, shares, tz_name, trace_id=None, now=None, board=None, cfg=None):
    """text with the board's block in front when this conversation shares the board and the board has items."""
    if not shares:
        return text
    now = int(now or time.time())
    trace_id = tracing.valid_trace_id(trace_id) or tracing.new_trace_id()
    try:
        board = board or store.Board()
        stored = board.read()
        if not stored:
            return text
        cfg = cfg or store.settings()
        items = store.ordered(store.live(stored, cfg, now))
        out, shown, total = block(items, cfg.per_turn, tz_name, now)
        if not out:
            return text
        tracing.write_action("bridge", "board.context", "ok", None, trace_id, shown=shown, total=total,
                             chars=len(out), system=sum(i["author"] == "system" for i in items[:shown]),
                             agent=sum(i["author"] == "agent" for i in items[:shown]),
                             owner=sum(i["author"] == "owner" for i in items[:shown]))
        return f"{out}\n{text}"
    except Exception as e:  # noqa: BLE001  (background context only: never fail a turn)
        host_config.log(f"board: no block for this turn: {e!r}")
        tracing.write_action("bridge", "board.context", "error", e.__class__.__name__, trace_id)
        return text
