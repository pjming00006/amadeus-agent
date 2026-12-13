"""Best-effort redaction of secret shapes in transcript fields."""

import re


def card_replacement(match):
    digits = [int(c) for c in match[0] if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return match[0]
    doubled = [n * 2 for n in digits[-2::-2]]
    total = sum(digits[::-2]) + sum(n - 9 if n > 9 else n for n in doubled)
    return REDACTED if total % 10 == 0 else match[0]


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
    (r"(?<![0-9])[0-9]+(?:[ -][0-9]+)*(?![0-9])", card_replacement),
)
_COMPILED = tuple((re.compile(pattern), replacement) for pattern, replacement in RULES)


def scrub(text):
    for pattern, replacement in _COMPILED:
        text = pattern.sub(replacement, text)
    return text
