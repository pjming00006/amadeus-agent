"""Does a conversation share the open-loops board (lib/board/)? Each chat platform's adapter answers; the bridge
asks here and passes the answer to the board's turn-context provider (board/context.py for_turn).

The board itself knows no platform, chat type or group: who sees it is only this answer. Telegram's adapter
(lib/chat/telegram_board.py) says yes for every owner chat. A platform without an adapter (Slack today) shares
nothing. FEED_ADAPTERS also selects which Feed switch applies, independently of board sharing.
"""

from chat import DEFAULT_PLATFORM


def _telegram(chat_key):
    from chat import telegram_board
    return telegram_board.shares_board(chat_key)


def _telegram_feed(chat_key):
    from chat import telegram_board
    return telegram_board.feed_kind(chat_key)


ADAPTERS = {"telegram": _telegram}
FEED_ADAPTERS = {"telegram": _telegram_feed}


def feed_kind(platform, chat_key):
    """Return the Feed setting group for an owner chat, or None for an unsupported destination."""
    adapter = FEED_ADAPTERS.get(platform or DEFAULT_PLATFORM)
    return adapter(chat_key) if adapter else None


def shares(platform, chat_key):
    """True when this platform's adapter says the conversation shares the board. No adapter, or an error: False."""
    adapter = ADAPTERS.get(platform or DEFAULT_PLATFORM)
    try:
        return bool(adapter(chat_key)) if adapter else False
    except Exception:  # noqa: BLE001  (background context only: never fail a turn)
        return False
