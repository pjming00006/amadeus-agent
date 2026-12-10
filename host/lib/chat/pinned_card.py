"""Message result checks shared by the private overview and group conversation cards."""

NOT_FOUND = ("message to edit not found", "message to pin not found", "message not found")
NOT_MODIFIED = "message is not modified"


def ok(answer):
    return isinstance(answer, dict) and bool(answer.get("ok"))


def description(answer):
    return str(answer.get("description") or "").lower() if isinstance(answer, dict) else ""


def gone(answer):
    return any(t in description(answer) for t in NOT_FOUND)


def edit_ok(answer):
    return ok(answer) or NOT_MODIFIED in description(answer)


def message_id(answer):
    return (answer.get("result") or {}).get("message_id") if ok(answer) else None
