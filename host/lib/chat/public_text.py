"""Screen optional assistant messages before display or inclusion in a reply."""

import html
import re

from chat import chat_reply
from ra_common import transcript_scrub

# Reject control messages even inside public text. Only the provider adapter may select public fields.
CONTROL = re.compile(
    r"<\||</?(?:think(?:ing)?|analysis|reasoning|tool(?:_call|_result|_use)?|system|debug|developer|prompt|function_calls)\b"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY", re.I)
PRIVATE = re.compile(
    r"NO_UPDATE|\[(?:(?:Now|Chat|Context):|Feed since\b|Open loops,|Record of this conversation before the switch\b)"
    r"|(?:^|\n)\s*(?:\[?debug\b|traceback|API Error|system prompt|developer message|tool (?:input|output))"
    r"|[\[{,]\s*[\x22'](?:role|type|tool_result|tool_use|tool_call)[\x22']\s*:"
    r"|\bBearer\b(?=\s|<|\x60|\*)|\bsk-[\w-]{10,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", re.I)

# Reject the assignment before the value arrives. The transcript scrubber can
# also recognize an AWS secret with just whitespace between the name and value.
ASSIGNMENT = re.compile(
    r"\baws_secret(?:_access_key)?\b"
    r"|(?:(?:api|access|private)[_ -]?key|password|passwd|secret(?:[_ -]?(?:access[_ -]?)?key)?|token|authorization)"
    r"""\\?["']?\s*[:=]""", re.I)

# Hold even a split prefix, and digits up to and including a possible card group separator.
# Never release a suffix after dropping a delta (it could be the body of a reasoning block or a key).
TOKEN_STARTS = ("github_pat_", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "sk-", "xox", "xapp-", "AKIA", "ASIA", "AIza", "ya29.")
PARTIAL_STARTS = sorted({re.escape(token[:i]) for token in TOKEN_STARTS for i in range(1, len(token))})
PENDING = re.compile(
    rf"(?:<[^>]*|\[[^\]]*|(?<![a-z0-9])(?:{'|'.join(PARTIAL_STARTS)})"
    rf"|(?:{'|'.join(map(re.escape, TOKEN_STARTS))})[\w-]*"
    r"|\b[a-z][a-z0-9+.-]*://[^/\s?#]*|&(?:#?\w*)|\{[^}]*"
    r"|\d[ -]?|\d{6,16}:[\w-]*|-----BEGIN [A-Z0-9 ]*|\bNO_\w*)\Z", re.I)


def candidates(text):
    plain = re.sub(transcript_scrub.MARKUP, "", html.unescape(text), flags=re.I)
    return (text, plain) if plain != text else (text,)


def unsafe(text):
    return (ASSIGNMENT.search(text) or PRIVATE.search(text) or chat_reply.usage_limit(text)
            or transcript_scrub.scrub_counted(text)[1])


def allowed(text, *, partial=False):
    """An incomplete value may become safe later. Always recheck the entire logical message."""
    return all(not (CONTROL.search(value) or unsafe(value) or (partial and PENDING.search(value)))
               for value in candidates(text))
