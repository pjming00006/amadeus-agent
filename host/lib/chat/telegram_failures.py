"""Telegram delivery policy shared by the host and the wake bot."""

import time
from typing import NamedTuple


class Decision(NamedTuple):
    outcome: str
    delay: int = 0
    retry: bool = False


def decide(operation, answer, *, formatted=False, retried=False):
    """Pure Bot API policy. Only a known target can retry an unknown outcome."""
    response = answer if isinstance(answer, dict) else {}
    if response.get("ok") is True:
        return Decision("ok")
    code = response.get("error_code")
    description = str(response.get("description") or "").lower()
    if code == 429:
        params = response.get("parameters")
        delay = params.get("retry_after") if isinstance(params, dict) else None
        return Decision("limited", delay if type(delay) is int and delay > 0 else 1, not retried)
    if code == 400:
        if operation == "edit" and "message is not modified" in description:
            return Decision("ok")
        if formatted and any(reason in description for reason in (
                "can't parse entities", "can't parse entity", "unsupported start tag",
                "can't find end tag", "entity offset", "entity length", "entities too long")):
            return Decision("plain")
    if code in (400, 401, 403, 404):
        return Decision("refused")
    return Decision("unknown", retry=operation in ("edit", "draft") and not retried)


def deliver(operation, request, *, formatted=False, flood=None):
    """Synchronous delivery outside locks. A refusal after a lost edit cannot prove the edit failed."""
    uncertain = False
    for retried in (False, True):
        answer = request()
        decision = decide(operation, answer, formatted=formatted, retried=retried)
        if decision.delay:
            if flood:
                if flood(decision):  # interrupted while waiting
                    return None
            elif decision.retry:
                time.sleep(decision.delay)
        if not decision.retry:
            if uncertain and decision.outcome != "ok":
                return None
            return answer
        uncertain = decision.outcome == "unknown"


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
