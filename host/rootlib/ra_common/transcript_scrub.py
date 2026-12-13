"""Best-effort redaction of secret shapes in transcript fields."""

import re


def passes_luhn(number):
    digits = [int(digit) for digit in number]
    doubled = [n * 2 for n in digits[-2::-2]]
    total = sum(digits[::-2]) + sum(n - 9 if n > 9 else n for n in doubled)
    return total % 10 == 0


DIGIT_GROUP = re.compile(r"[0-9]+")


def card_replacement(match):
    run = match[0]
    groups = list(DIGIT_GROUP.finditer(run))
    parts, redacted_until = [], 0
    for start, first in enumerate(groups):
        # Check complete digit groups. A nearby numeric field can make the whole run fail Luhn.
        number, card_end = "", 0
        for end in range(start, len(groups)):
            group = groups[end]
            if len(number) + group.end() - group.start() > 19:
                break
            number += group[0]
            if len(number) >= 13 and passes_luhn(number):
                card_end = group.end()
        if not card_end:
            continue
        # Merge overlapping matches so a match with an adjacent field can't leave part of a card behind.
        if first.start() >= redacted_until:
            parts.extend((run[redacted_until:first.start()], REDACTED))
        redacted_until = max(redacted_until, card_end)
    return "".join(parts) + run[redacted_until:]


REDACTED = "[redacted]"
RULES = (
    (r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", REDACTED),
    (r"(?i)\bBearer[ \t]+[A-Za-z0-9._~+/=-]+", REDACTED),
    (r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])", REDACTED),
    (r"""(?i)(\baws_secret(?:_access_key)?["']?(?:[ \t]*[:=][ \t]*|[ \t]+)["']?)"""
     r"[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])",
     r"\g<1>" + REDACTED),
    (r"(?<![A-Za-z0-9])(?:ghp_|gho_|github_pat_)[A-Za-z0-9_]{20,}", REDACTED),
    (r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}", REDACTED),
    (r"(?<![A-Za-z0-9])xox[a-z]-(?:[A-Za-z0-9]+-)*[A-Za-z0-9]{8,}", REDACTED),
    (r"(?<![0-9])[0-9]{6,16}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])", REDACTED),
    # An adjacent MM/YY or MM/YYYY expiry starts a separate numeric field.
    (r"(?<![0-9])[0-9]+(?:[ -](?![0-9]{1,2}/(?:[0-9]{2}|[0-9]{4})(?![0-9]))[0-9]+)*", card_replacement),
)
_COMPILED = tuple((re.compile(pattern), replacement) for pattern, replacement in RULES)


def scrub(text, *, cards=True):
    for pattern, replacement in _COMPILED:
        if not cards and replacement is card_replacement:
            continue
        text = pattern.sub(replacement, text)
    return text
