"""Explicit owner text only. Never search a prompt, quote, attachment or forwarded message."""

import re

from task_preferences import EFFORTS

LEVEL = "|".join(EFFORTS)
# Keep the original task slice, including internal whitespace and punctuation.
ONCE = re.compile(
    rf"(?:\u8fd9\u6b21\u7528\s*({LEVEL})\s*\u601d\u8003"
    # A bare level after "this time use" could start a filename or a list.
    rf"|(?:this time|for this turn),? use ({LEVEL}) reasoning(?: effort)?"
    rf"|use ({LEVEL})(?: reasoning(?: effort)?)? (?:this time|for this turn))"
    r"(?:[ \t]*(?:[,\uff0c:\uff1a\u3002]|\.(?=\s|$))\s*|\s*\n\s*|\s*$)", re.IGNORECASE)
SET = re.compile(rf"(?:\u63a5\u4e0b\u6765\u90fd\u7528\s*({LEVEL})(?:\s*\u601d\u8003)?|use ({LEVEL})(?: reasoning(?: effort)?)? "
                 rf"(?:from now on|for this conversation)|from now on,? use ({LEVEL})(?: reasoning(?: effort)?)?)[.\u3002]?", re.IGNORECASE)
RESET = re.compile(r"(?:\u6062\u590d\u9ed8\u8ba4\u63a8\u7406\u5f3a\u5ea6|reset reasoning(?: effort)?(?: to default)?)[.\u3002]?", re.IGNORECASE)
STATUS = re.compile(r"(?:\u5f53\u524d\u63a8\u7406\u5f3a\u5ea6|reasoning(?: effort)? status)[?\uff1f]?", re.IGNORECASE)


def parse(text):
    """Return a bounded setting and the offset of any task. None means ordinary chat."""
    if match := ONCE.match(text):
        return {"mode": "once", "level": match[match.lastindex].lower(), "offset": match.end()}
    if match := SET.fullmatch(text):
        return {"mode": "set", "level": match[match.lastindex].lower(), "offset": len(text)}
    if RESET.fullmatch(text):
        return {"mode": "reset", "offset": len(text)}
    if STATUS.fullmatch(text):
        return {"mode": "status", "offset": len(text)}
    if not re.match(r"/reasoning(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return None
    words = text.lower().split()
    if len(words) == 1 or words[1:] in (["status"], ["reset"]):
        return {"mode": words[1] if len(words) > 1 else "status", "offset": len(text)}
    match = re.fullmatch(rf"\S+\s+(once|set)\s+({LEVEL})(?:\s+(?:--\s+)?(?P<task>.+))?", text, re.IGNORECASE | re.DOTALL)
    if match and (not match["task"] or match[1].lower() == "once"):
        return {"mode": match[1].lower(), "level": match[2].lower(),
                "offset": match.start("task") if match["task"] else len(text)}
    return {"mode": "invalid", "offset": len(text)}
