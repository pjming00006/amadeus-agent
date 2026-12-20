"""Inline Markdown syntax shared by reply rendering and public text screening."""

import re
import string

PUNCT_ESCAPE = re.compile(r"\\([" + re.escape(string.punctuation) + "])")

# Recognize whole links on the source line, before escaping or measuring prefixes.
# Prefer a final Markdown title over treating its separating space as part of an unquoted path.
_TITLE = r"""(?:"(?:\\.|[^\\"\n])*"|'(?:\\.|[^\\'\n])*'|\((?:\\.|[^\\()\n])*\))"""
LINK = (r"(?P<image>!)?\[(?P<label>(?:\\.|[^\\\[\]\n]|\[(?:\\.|[^\\\[\]\n])*\])*)\]"
        r"\((?P<target>[ \t]*<(?:\\.|[^\\<>\n])+>|(?:\\.|[^\\()\n]|\((?:\\.|[^\\()\n])*\))+?)"
        rf"(?:(?<![ \t])[ \t]+{_TITLE}[ \t]*)?\)")

# Applied in this order to escaped text. Single-char markers need a non-word, non-path neighbour
# outside (so snake_case, a/_b_/c and 2*3*4 stay literal) and a non-space one inside (lone * bullets).
EMPHASIS = [
    # ** never touches a path separator, nor sits between two ASCII alphanumerics (src/**/*.ts, x**2);
    # CJK neighbours are fine (bold between two CJK characters, see tests/test_telegram_format.py).
    ("b", re.compile(r"(?<![*/\\])(?:(?<![A-Za-z0-9])\*\*|\*\*(?![A-Za-z0-9]))(?=[^\s/\\])(.+?)"
                     r"(?<=[^\s/\\])(?:\*\*(?![A-Za-z0-9])|(?<![A-Za-z0-9])\*\*)(?![*/\\])")),
    ("b", re.compile(r"(?<![\w/\\])__(?=\S)(.+?)(?<=\S)__(?![\w/\\]|\.\w)")),
    ("s", re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")),
    ("i", re.compile(r"(?<![\w*/\\])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*/\\])")),
    ("i", re.compile(r"(?<![\w/\\])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![\w/\\]|\.\w)")),
]


def normalized_target(target):
    """The destination as it will appear in a rendered link."""
    target = target.strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1]
    return PUNCT_ESCAPE.sub(r"\1", target).replace(" ", "%20")


def unmarked(text):
    """A conservative plain view. Keep link destinations available for screening."""
    for _, pattern in EMPHASIS:
        text = pattern.sub(r"\1", text)
    return PUNCT_ESCAPE.sub(r"\1", text)
