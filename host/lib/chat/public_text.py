"""Screen optional assistant messages and verified final-answer candidates."""

import html
import json
import re

from chat import chat_reply, markdown_inline
from ra_common import transcript_scrub

# Reject control messages even inside public text. Only the provider adapter may select public fields.
CONTROL = re.compile(
    r"<\||</?(?:think(?:ing)?|analysis|reasoning|tool(?:_call|_result|_use)?|system|debug|developer|prompt|function_calls)\b"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY", re.I)
# Bridge context is a bracketed envelope. Reject the whole message, including any
# quote, caption or prompt following a header. Decisions can lack an owner field.
CONTEXT = re.compile(
    r"\[\s*(?:(?:Now|Chat|Context):|Feed since\b|Open loops,|Record of this conversation before the switch\b"
    r"|Replying to\b|owner\b|(?:\d\d/\d\d )?\d\d:\d\d\s|The file(?:'s|s') contents\b|no caption:)", re.I)
LINE_START = r"(?:^|\n)\s*(?:>\s*|#{1,6}\s+)?"
DEBUG_PREFIX = re.compile(LINE_START + r"debug\b", re.I)
PRIVATE = re.compile(
    r"NO_UPDATE"
    rf"|{LINE_START}(?:\[debug\b|(?-i:DEBUG)\b|debug\b\s*[:=]|traceback|API Error"
    r"|system prompt|developer message|tool (?:input|output))"
    r"|[\[{,]\s*[\x22'](?:tool_result|tool_use|tool_calls?|function_call)[\x22']\s*:"
    r"|[{,]\s*[\x22']role[\x22']\s*:\s*[\x22'](?:system|developer|assistant|user|tool|function)[\x22']"
    r"|[{,]\s*[\x22']type[\x22']\s*:\s*[\x22'](?:tool_result|tool_use|tool_calls?|function_call|thinking|reasoning|debug)[\x22']"
    r"|\bBearer\b(?=\s|<|\x60|\*)", re.I)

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
    rf"(?:<[^>]*|(?<![a-z0-9])(?:{'|'.join(PARTIAL_STARTS)})"
    rf"|(?:{'|'.join(map(re.escape, TOKEN_STARTS))})[\w-]*"
    r"|\[[^\]\n]*|\{\s*|//[^/\s?#]*|&(?:#?\w*)|\\"
    r"|\d[ -]?|\d{6,16}:[\w-]*|-----BEGIN [A-Z0-9 ]*|\bNO_\w*)\Z", re.I)


def markdown_sources(text):
    source = text.replace("\x00", "")
    plain = re.sub(transcript_scrub.MARKUP, "", html.unescape(source), flags=re.I)
    return source, plain


def candidates(text):
    # Screen both literal and rendered spellings, including prefixes split at
    # a Markdown escape. Keep the original for code spans and plain retries.
    source, plain = markdown_sources(text)
    values = {text, plain}
    for value in {source, plain}:
        values.add(markdown_inline.unmarked(value))
        if "](" in value:  # Keep both the link destination and what the label joins on screen.
            values.update(markdown_inline.normalized_target(m["target"]) for m in re.finditer(markdown_inline.LINK, value))
            values.add(markdown_inline.unmarked(re.sub(markdown_inline.LINK, r"\g<label>", value)))
    return values


def private(text):
    return (CONTROL.search(text) or CONTEXT.search(text) or PRIVATE.search(text) or chat_reply.usage_limit(text)
            or transcript_scrub.scrub_counted(text)[1])


OBJECT = re.compile(r'\{\s*"')
PROPERTIES = re.compile(r'"properties"\s*:\s*\{\s*')
FIELD = re.compile(r'\s*(:)\s*')
NEXT_FIELD = re.compile(r'\s*,\s*')
DECODER = json.JSONDecoder()

# Only recognize typed declarations with schema keywords. A properties map
# can also hold real credentials, even ones labelled with type "string".
SCHEMA_TYPES = ("string", "number", "integer", "boolean", "object", "array", "null")
SCHEMA_ANNOTATIONS = {"title": str, "description": str, "format": str, "pattern": str,
                      "minLength": int, "maxLength": int, "nullable": bool, "readOnly": bool,
                      "writeOnly": bool, "deprecated": bool}


def incomplete_object(text):
    """Wait for the whole JSON object. A trailing field can identify a tool call."""
    pos = 0
    while match := OBJECT.search(text, pos):
        try:
            _, pos = DECODER.raw_decode(text, match.start())
        except (ValueError, RecursionError):
            return True
    return False


def blocked(text):
    """Optional progress also excludes uncertain assignment and diagnostic prefixes."""
    return any(DEBUG_PREFIX.search(v) or ASSIGNMENT.search(v) or private(v) for v in candidates(text))


def private_block(text):
    """Keep definite exclusions even if joining blocks erases a word boundary."""
    return any(private(v) for v in candidates(text))


def schema_definition(value):
    if not isinstance(value, dict):
        return False
    types = value.get("type")
    if not isinstance(types, list):
        types = [types]
    return (bool(types) and all(t in SCHEMA_TYPES for t in types)
            and all(type(v) is SCHEMA_ANNOTATIONS.get(k) for k, v in value.items() if k != "type"))


def schema_declarations(text):
    """Locate property separators in the original JSON, before Markdown unescaping."""
    for properties in PROPERTIES.finditer(text):
        pos = properties.end()
        try:
            while text.startswith('"', pos):
                _, end = DECODER.raw_decode(text, pos)
                if not (field := FIELD.match(text, end)):
                    break
                definition, end = DECODER.raw_decode(text, field.end())
                if schema_definition(definition):
                    yield field.start(1)
                if not (comma := NEXT_FIELD.match(text, end)):
                    break
                pos = comma.end()
        except (ValueError, RecursionError):
            continue


def recoverable(text):
    """Check assignments only after assembling the entire answer. A schema can span events."""
    if incomplete_object(text) or private_block(text):
        return False
    # Mask only the verified colons for the assignment check. Screen all values
    # and other occurrences of the same key in every rendered spelling.
    source = list(text)
    for colon in schema_declarations(text):
        source[colon] = " "
    return not any(ASSIGNMENT.search(v) for v in candidates("".join(source)))


def ready(text, *, partial=False):
    """Incomplete structures stay private even when a stream ends early."""
    # Spaces can be part of Markdown userinfo. Wait for a whole link before
    # trusting the URL. Parse before unescaping parentheses, as the renderer does.
    if partial and any("](" in v and "](" in re.sub(markdown_inline.LINK, "", v)
                       for v in set(markdown_sources(text))):
        return False
    # Parse the original JSON only. Stripping Markdown escapes can invalidate quoted strings.
    return not incomplete_object(text) and (not partial or not any(PENDING.search(v) for v in candidates(text)))


def allowed(text, *, partial=False):
    return not blocked(text) and ready(text, partial=partial)
