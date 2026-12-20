"""Best-effort redaction of secret shapes in transcript fields."""

import re


def passes_luhn(number):
    digits = [int(digit) for digit in number]
    doubled = [n * 2 for n in digits[-2::-2]]
    total = sum(digits[::-2]) + sum(n - 9 if n > 9 else n for n in doubled)
    return total % 10 == 0


DIGIT_GROUP = re.compile(r"[0-9]+")
CARD_GROUPS = {
    (4, 4, 5), (4, 6, 4), (4, 6, 5),
    (4, 4, 4, 1), (4, 4, 4, 2), (4, 4, 4, 3), (4, 4, 4, 4),
    (4, 4, 4, 4, 1), (4, 4, 4, 4, 2), (4, 4, 4, 4, 3),
}


def card_replacement(match):
    run = match[0]
    groups = list(DIGIT_GROUP.finditer(run))
    parts, redacted_until = [], 0
    for start, first in enumerate(groups):
        # A hyphenated number is one field. Spaces can also separate adjacent fields.
        if start and run[first.start() - 1] == "-":
            continue
        separator = run[first.end():first.end() + 1]
        number, widths, card_end = "", [], 0
        for group in groups[start:start + 5]:
            if widths and run[group.start() - 1] != separator:
                break
            width = group.end() - group.start()
            if len(number) + width > 19:
                break
            number += group[0]
            widths.append(width)
            if run[group.end():group.end() + 1] == "-":
                continue
            if len(number) >= 13 and (len(widths) == 1 or tuple(widths) in CARD_GROUPS) and passes_luhn(number):
                card_end = group.end()
        if not card_end:
            continue
        # Merge overlapping card candidates to redact every digit they cover.
        if first.start() >= redacted_until:
            parts.extend((run[redacted_until:first.start()], REDACTED))
        redacted_until = max(redacted_until, card_end)
    return "".join(parts) + run[redacted_until:]


REDACTED = "[redacted]"
# Delivered replies can contain HTML, with Markdown retained when HTML delivery is refused.
MARKUP = r"</?(?:code|pre|b|strong|i|em|u|s|del|blockquote)>|`|\*\*"
FORMATTING = rf"[ \t]*(?:(?:{MARKUP})[ \t]*)*"
AWS_SEPARATOR = rf"""[ \t]*(?:(?:{MARKUP}|["':=]|&quot;|&#x27;)[ \t]*)*"""
BEARER_VALUE = r"[A-Za-z0-9._~+/=-]"
KEEP_PREFIX = r"\g<1>" + REDACTED
RULES = (
    (r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", REDACTED),
    (rf"(?i)(\bAuthorization{FORMATTING}:{FORMATTING}Bearer\b{FORMATTING}){BEARER_VALUE}+", KEEP_PREFIX),
    (rf"(?i)(\bBearer\b{FORMATTING}(?:<code>|`)){BEARER_VALUE}+(?=</code>|`)", KEEP_PREFIX),
    # For bare text, require a token-like value to preserve ordinary prose.
    (rf"(?i)(\bBearer\b{FORMATTING})(?={BEARER_VALUE}{{16}})"
     rf"(?={BEARER_VALUE}*[0-9._~+/=]){BEARER_VALUE}+", KEEP_PREFIX),
    (r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])", REDACTED),
    (rf"(?i)(\baws_secret(?:_access_key)?\b{AWS_SEPARATOR})"
     r"[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])", KEEP_PREFIX),
    (r"(?<![A-Za-z0-9])(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}", REDACTED),
    (r"(?<![A-Za-z0-9])(?:AIza[A-Za-z0-9_-]{35}|ya29\.[A-Za-z0-9_-]{20,})", REDACTED),
    (r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}", REDACTED),
    (r"(?i)(?<![A-Za-z0-9])xapp-[\w-]+", REDACTED),
    # The authority starts at //, including network paths and Markdown-wrapped schemes.
    (r"(//)[^/\s?#]+@", KEEP_PREFIX + "@"),
    (r"(?<![A-Za-z0-9])xox[a-z]-(?:[A-Za-z0-9-]{10,}|[A-Za-z0-9]{8,})", REDACTED),
    (r"(?<![0-9])[0-9]{6,16}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])", REDACTED),
    # An adjacent MM/YY or MM/YYYY expiry starts a separate numeric field.
    (r"(?<![0-9])[0-9]+(?:[ -](?![0-9]{1,2}/(?:[0-9]{2}|[0-9]{4})(?![0-9]))[0-9]+)*", card_replacement),
)
_COMPILED = tuple((re.compile(pattern), replacement) for pattern, replacement in RULES)


def scrub_counted(text, *, cards=True):
    """(scrubbed text, number of redactions): each matched secret shape and each redacted card number count once."""
    total = 0
    for pattern, replacement in _COMPILED:
        if replacement is card_replacement:
            if not cards:
                continue
            redacted = []  # a digit run can hold no card (unchanged) or several

            def counted(match):
                out = card_replacement(match)
                redacted.append(out.count(REDACTED))  # the run itself is digits and separators only
                return out

            text = pattern.sub(counted, text)
            total += sum(redacted)
        else:
            text, n = pattern.subn(replacement, text)
            total += n
    return text, total


def scrub(text, *, cards=True):
    return scrub_counted(text, cards=cards)[0]
