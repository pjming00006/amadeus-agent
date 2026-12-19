"""Profile and launch setting shown on a chat answer, and recognized in later quotes."""

import re
from dataclasses import dataclass

SEPARATOR = " · "
# A native level is a token, independent of the provider's current vocabulary.
_PREFIX = re.compile(r"\[(?P<profile>[\w.:-]+(?: [\w.:-]+)*(?: \([a-z0-9_-]{1,32}\))?)"
                     rf"(?:{re.escape(SEPARATOR)}(?P<reasoning>[^\s\[\]·]+))?\](?= |\n|$)")


@dataclass(frozen=True)
class Prefix:
    profile: str
    reasoning: str | None = None

    def apply(self, text: str) -> str:
        fields = (self.profile, self.reasoning)
        return f"[{SEPARATOR.join(field for field in fields if field)}] {text}"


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


def strip_known(text, labels):
    """Remove one known bot prefix, including older [agent (account)] labels and labels above blocks."""
    prefix = match(text)
    if not prefix or prefix.end() == len(text):
        return text
    profile = prefix["profile"]
    if profile not in labels and profile.partition(" (")[0] not in labels:
        return text
    rest = text[prefix.end():]
    return rest[1:] if rest.startswith(" ") else rest.lstrip("\n")
