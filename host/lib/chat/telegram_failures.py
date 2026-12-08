"""Telegram refusal reasons shared by the host and the wake bot."""


def chat_failure_reason(answer):
    """Map a Telegram refusal to a delivery reason without exposing service text."""
    answer = answer if isinstance(answer, dict) else {}
    desc = str(answer.get("description") or "").lower()
    if (answer.get("parameters") or {}).get("migrate_to_chat_id") or "upgraded to a supergroup" in desc:
        return "migrated"
    if any(text in desc for text in ("bot was kicked", "bot is not a member", "bot was blocked")):
        return "bot_removed"
    if any(text in desc for text in ("rights to send", "chat_write_forbidden")) or answer.get("error_code") == 403:
        return "cannot_post"
    return "check_failed"
