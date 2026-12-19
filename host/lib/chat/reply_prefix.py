"""Profile and launch setting shown on a chat answer, and recognized in later quotes."""

import re
from dataclasses import dataclass

from chat.markdown_table import starts_table

SEPARATOR = " · "
PROCESS_LABEL = "Earlier messages"
# A native level is a token, independent of the provider's current vocabulary.
_PREFIX = re.compile(r"\[(?P<profile>[\w.:-]+(?: [\w.:-]+)*(?: \([a-z0-9_-]{1,32}\))?)"
                     rf"(?:{re.escape(SEPARATOR)}(?P<reasoning>[^\s\[\]·]+))?\](?= |\n|$)")


@dataclass(frozen=True)
class Prefix:
    profile: str
    reasoning: str | None = None

    def label(self) -> str:
        fields = (self.profile, self.reasoning)
        return f"[{SEPARATOR.join(field for field in fields if field)}]"

    def apply(self, text: str) -> str:
        # Only the caller adding the label can distinguish it from a bracketed first cell.
        header, _, rest = text.partition("\n")
        gap = "\n\n" if starts_table(header, rest.partition("\n")[0]) else " "
        return self.label() + gap + text


def for_attempt(profile: str, trace: dict, *, is_default=False) -> Prefix | None:
    """Use only the answering attempt. Fallback always identifies the profile it switched to."""
    if trace.get("outcome") == "error" or (is_default and not trace.get("effort_source")):
        return None
    execution = trace.get("execution") or {}
    # Legacy sessions can launch without execution settings. Without a launch record keep just the profile.
    effort = None
    if execution or "effort_launch" in trace:
        effort = execution.get("effective", {}).get("launch_reasoning_effort") or "default"
    return Prefix(profile, effort)


def match(text):
    """Match a literal prefix at the start of a displayed line."""
    return _PREFIX.match(text)


def strip_known(text, labels, leading_block_end=None):
    """Remove one known bot prefix, including older [agent (account)] labels and labels above blocks."""
    start = 0
    if text.startswith(PROCESS_LABEL + "\n"):
        # An expandable block can itself contain blank lines and examples of labels.
        # Plain-text retries have no block metadata. Look for the answer after a paragraph break.
        if leading_block_end is None:
            leading_block_end = text.find("\n\n[")
        if leading_block_end < 0 or not text.startswith("\n", leading_block_end):
            return text
        start = leading_block_end
        while text.startswith("\n", start):
            start += 1
    prefix = _PREFIX.match(text, start)
    if not prefix or prefix.end() == len(text):
        return text
    profile = prefix["profile"]
    if profile not in labels and profile.partition(" (")[0] not in labels:
        return text
    rest = text[prefix.end():]
    return text[:start] + (rest[1:] if rest.startswith(" ") else rest.lstrip("\n"))
