"""Chat bridges, turn handling and channel adapters."""

DEFAULT_PLATFORM = "telegram"  # a chat id with no platform (old requests, tasks and state) is a Telegram chat


def configured_notice_adapter(platform=DEFAULT_PLATFORM):
    """The host notice binding for this chat platform, or None when the platform has none.

    Telegram is the only notice adapter today; callers refuse a platform with None (never send it to Telegram).
    """
    if platform == "telegram":
        from chat import telegram_notices
        return telegram_notices
    return None
