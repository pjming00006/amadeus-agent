"""The open-loops board: one short list, shared by every owner conversation, of what is in progress, waiting, not to
be touched or unfinished (docs/architecture/open-loops.md).

- board/store.py: the items, their expiry, the order and cap a turn shows, and which turn kinds may write.
- board/context.py: the one turn-context provider: the block an owner turn gets in front of its message.
- host/bin/loops: the read/write command (`loops list|add|update|close`, JSON out).

Nothing here knows a chat platform: which conversations share the board is the chat adapter's answer
(lib/chat/board_share.py), and an item's space is a neutral label only.
"""
