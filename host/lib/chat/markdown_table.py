"""Recognize Markdown pipe tables when labeling a reply and when rendering it."""

import re

SEP_CELL = re.compile(r"\s*:?-+:?\s*")
CELL_SPLIT = re.compile(r"(?<!\\)\|")


def split_row(line):
    s = line.strip().removeprefix("|")
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip().replace("\\|", "|") for c in CELL_SPLIT.split(s)]


def starts_table(header, separator):
    return ("|" in header and "|" in separator and "-" in separator
            and all(SEP_CELL.fullmatch(c) for c in split_row(separator)))
