"""Chat bridges, turn handling and channel adapters."""


def configured_notice_adapter():
    """Select the host notice binding. Telegram is the only notice adapter today."""
    from chat import telegram_notices

    return telegram_notices
