"""Telegram albums for the chat bridge (lib/chat/chat_bridge.py, lib/chat/turn_core.py).

Telegram sends an album (several photos or documents in one message) as one update per item,
all with the same media_group_id; the wake-bot Lambda queues each separately and passes that
id on. The bridge's worker runs them as ONE turn: when it takes the first one it waits until
ALBUM_WAIT seconds pass without another item of that album arriving, takes the rest out of
the pending queue and merges them into one body with "files" (telegram_files.receive_many
saves each and lists every path). SQS bookkeeping stays per message: every member's MessageId
goes into `done` and its receipt handle into the item's "handles", deleted before the turn runs.
"""

import time

from host_config import log  # same directory

ALBUM_WAIT = 1.5  # s of quiet after an album's latest item before it runs


def key(body):
    """(chat, media_group_id) for one item of a Telegram album, else None."""
    gid = body.get("media_group_id")
    if gid and isinstance(body.get("file"), dict) and not body.get("task"):
        return str(body.get("chat_id")), str(gid)
    return None


def arrived(seen, body):
    """The main thread queued body: note when its album last got an item."""
    k = key(body)
    if k:
        seen[k] = time.monotonic()


def merge(bodies):
    """An album's queued messages (in message order) -> one body with "files". Telegram puts
    the caption on just one of them (not always the first), so it's whichever has one; a
    reply/quote likewise."""
    caption = "\n".join(t for t in ((b.get("text") or "").strip() for b in bodies) if t)
    merged = {k: v for k, v in bodies[0].items() if k not in ("file", "media_group_id")}
    merged.update(text=caption, files=[b["file"] for b in bodies])
    reply = next((b["reply_to"] for b in bodies if b.get("reply_to")), None)
    if reply:
        merged["reply_to"] = reply
    return merged


def gather(bridge, item, mid, turn):
    """Call with bridge.cond held (the worker just took `item`, MessageId `mid`, as `turn`).
    Waits for the album to go quiet, then -> one item for the whole album ("handles": every
    member's SQS receipt handle), or `item` itself if nothing else belongs to it."""
    group = key(item["body"])
    while True:
        left = bridge.album_seen.get(group, 0) + ALBUM_WAIT - time.monotonic()
        if left <= 0:
            break
        bridge.cond.wait(left)  # releases cond: the main thread keeps queueing
    bridge.album_seen.pop(group, None)
    if turn.aborted:  # a /new threw it away while we waited: the rest run (or are dropped) on their own
        return item
    members = [(mid, item)]
    for other in [k for k, v in bridge.pending.items() if key(v["body"]) == group]:
        members.append((other, bridge.pending.pop(other)))
        bridge.done.append(other)
    if len(members) == 1:
        return item
    members.sort(key=lambda m: (m[1]["body"].get("message_id") or 0, m[1]["sent"]))
    body = merge([m["body"] for _, m in members])
    turn.body, turn.sent = body, min(m["sent"] for _, m in members)
    log(f"chat {group[0]}: album of {len(members)} files as one turn")
    return {"handle": item["handle"], "handles": [m["handle"] for _, m in members], "sent": turn.sent,
            "body": body}
