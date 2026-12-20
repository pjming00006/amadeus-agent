"""Bot API replies and delivery policy. Standalone stdlib for the host, wake bot and setup."""

import json
import sys
import time
import urllib.error
import urllib.request
from typing import NamedTuple, Optional


class Decision(NamedTuple):
    outcome: str
    delay: int = 0
    retry: bool = False
    reason: str = ""
    moved_to: Optional[int] = None
    chat_reason: str = ""
    unavailable: bool = False
    missing: bool = False
    recheck_permission: bool = False
    message_id: Optional[int] = None

    @property
    def ok(self):
        return self.outcome == "ok"

    @property
    def edited(self):
        """False allows a replacement. None withholds it."""
        return None if self.outcome in ("unknown", "limited") else self.ok

    @property
    def refused(self):
        return self.outcome in ("refused", "limited", "plain")


def receive(request):
    """One request. Never let an HTTP error masquerade as success, or a proxy's 5xx as a refusal."""
    try:
        answer = request()
        return answer if isinstance(answer, dict) else None
    except Exception as error:  # noqa: BLE001
        return error_answer(error)


def error_answer(error):
    if isinstance(error, urllib.error.HTTPError):
        try:
            with error:
                if 400 <= error.code < 500:
                    answer = json.loads(error.read())
                    if answer.get("ok") is False and answer.get("error_code") == error.code:
                        return answer
        except Exception:  # noqa: BLE001 (unreadable or malformed body)
            pass
    return None


def post(url, params, timeout):
    req = urllib.request.Request(url, data=json.dumps(params).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read())


def _chat_error(code, desc, params):
    """Fixed labels only. Service descriptions can contain request content."""
    new = params.get("migrate_to_chat_id")
    if code == 400 and (new is not None or "upgraded to a supergroup" in desc):
        return Decision("refused", reason="group upgraded to a supergroup", chat_reason="migrated",
                        moved_to=new)
    for part in ("bot was kicked", "bot is not a member", "bot was blocked"):
        if part in desc:
            return Decision("refused", reason=part, chat_reason="bot_removed", unavailable=True)
    for part in ("chat not found", "chat was deleted", "user is deactivated"):
        if part in desc:
            return Decision("refused", reason=part, chat_reason="check_failed", unavailable=True)
    if code == 403 or "rights to send" in desc or "chat_write_forbidden" in desc:
        return Decision("refused", reason="cannot post in this chat", chat_reason="cannot_post")
    return None


def decide(operation, answer, *, formatted=False, retried=False):
    """Interpret one answer. Only the reply path opts into bounded retries."""
    unknown = Decision("unknown", retry=operation in ("edit", "draft") and not retried, reason="outcome unknown")
    if not isinstance(answer, dict):
        return unknown
    result = answer.get("result")
    code = answer.get("error_code")
    if answer.get("ok") is True and "error_code" not in answer and "parameters" not in answer:
        mid = result.get("message_id") if isinstance(result, dict) else None
        if type(mid) is not int or mid <= 0:
            mid = None
        if operation in ("create", "card", "upload"):
            return Decision("ok", message_id=mid) if mid else unknown
        if operation == "edit":
            return Decision("ok", message_id=mid) if mid or result is True else unknown
        if operation == "read":
            return Decision("ok") if (isinstance(result, dict) and result) or type(result) is int else unknown
        return Decision("ok") if result is True else unknown
    if (answer.get("ok") is not False or type(code) is not int or not 400 <= code < 500
            or code == 408 or "result" in answer):
        return unknown
    params = answer.get("parameters", {})
    desc = answer.get("description", "")
    if not isinstance(params, dict) or not isinstance(desc, str):
        return unknown
    if "migrate_to_chat_id" in params:
        new = params["migrate_to_chat_id"]
        if code != 400 or type(new) is not int or new >= 0:
            return unknown
    if "retry_after" in params and code != 429:
        return unknown
    desc = desc.lower()
    if code == 429:
        delay = params.get("retry_after")
        if type(delay) is int and delay > 2**31 - 1:
            return unknown
        delay = delay if type(delay) is int and delay > 0 else 1
        return Decision("limited", delay, operation in ("create", "edit", "draft", "delete") and not retried,
                        f"rate limited for {delay} seconds")
    if code in (400, 403):
        chat = _chat_error(code, desc, params)
        if chat:
            return chat._replace(recheck_permission=True)
    if code == 400:
        if operation == "edit" and "message is not modified" in desc:
            return Decision("ok", reason="unchanged")
        missing = any(part in desc for part in ("message to edit not found", "message to pin not found",
                                                "message not found"))
        if operation == "unpin_missing_ok" and (missing or "message to unpin not found" in desc
                                                or "message is not pinned" in desc):
            return Decision("ok", reason="already unpinned")
        if missing:
            return Decision("refused", reason="message not found", missing=True)
        if formatted and operation in ("create", "card", "edit") and any(reason in desc for reason in (
                "can't parse entities", "can't parse entity", "unsupported start tag",
                "can't find end tag", "entity offset", "entity length", "entities too long")):
            return Decision("plain", reason="formatting rejected")
    return Decision("refused", reason=f"request rejected ({code})", recheck_permission=code == 400)


def membership_status(answer):
    """None leaves membership unverified, including a restricted member without is_member."""
    member = answer["result"] if decide("read", answer).ok else None
    if not isinstance(member, dict):
        return None
    status = member.get("status")
    if status == "restricted":
        value = member.get("is_member")
        return value if type(value) is bool else None
    if status in ("left", "kicked"):
        return False
    return True if status in ("creator", "administrator", "member") else None


def chat_failure_reason(answer):
    return decide("read", answer).chat_reason or "check_failed"


def with_entities(operation, request, params):
    """Only strip optional entities. Keep the exact preview, buttons and destination."""
    answer = request(**params)
    if params.get("entities") and decide(operation, answer, formatted=True).outcome == "plain":
        return request(**{k: v for k, v in params.items() if k != "entities"})
    return answer


def deliver(operation, request, *, formatted=False, flood=None):
    """Synchronous delivery outside locks. A refusal after a lost edit cannot prove the edit failed."""
    uncertain = False
    for retried in (False, True):
        answer = request()
        decision = decide(operation, answer, formatted=formatted, retried=retried)
        if decision.delay:
            if flood:
                if flood(decision):  # interrupted while waiting
                    return None if uncertain else answer
            elif decision.retry:
                time.sleep(decision.delay)
        if not decision.retry:
            if uncertain and not decision.ok:
                return None
            return answer
        uncertain = decision.outcome == "unknown"


def script(method, stream):
    """Laptop setup and CodeBuild. Read secrets on stdin, print only a validated bot name or fixed error."""
    import re

    token = stream.readline().strip()
    try:
        params = json.load(stream)
        if not isinstance(params, dict):
            return "Invalid request."
    except ValueError:
        return "Invalid request."
    url = f"https://api.telegram.org/bot{token}/{method}"

    def call(**kwargs):
        return receive(lambda: post(url, kwargs, 20))

    if method == "sendMessage":
        status = decide("card", with_entities("card", call, params))
    else:
        answer = call(**params)
        status = decide("read" if method == "getMe" else "setup", answer)
        if method == "getMe" and status.ok:
            info = answer["result"]
            name = info.get("username") if isinstance(info, dict) else None
            if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_]+", name):
                return "Invalid bot name."
            print(name)
    if not status.ok:
        return f"Telegram {method} failed: {status.reason}"


if __name__ == "__main__":
    sys.exit(script(sys.argv[1], sys.stdin))
