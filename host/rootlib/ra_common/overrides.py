"""Owner overrides: what the owner decided in chat about a PR's review findings (docs/architecture/dev-jobs.md
"Owner overrides"). One record per clone and PR, kept by root (ra-turn: `sign override`, `verify override`):

  {"v": 1, "id", "repo", "pr", "findings": [{"finding", "decision"}, ...], "note", "origin": {"chat_id", "conv_id"},
   "iat", "trace_id", "sig"}

  id        new with every recording: what the facts override_recorded / override_applied name (loop_events.py)
  findings  the standing decisions, latest last. A later decision for the same finding (same words: key()) replaces
            the earlier one. They hold for every head until the owner changes them.
  note      one standing scope note. A later note replaces it, an empty one clears it.

Only the owner's chat turn may record (ra-turn checks the caller, sign() the shape). Every reader gets root's copy:
dev and review jobs, Subscription event turns, the PR comment. Stdlib only.
"""

import re
import secrets

from ra_common import Refused, signed
from ra_common.activity_event import clean
from ra_common.trace import current_trace_id

DOMAIN = "ra-owner-override/v1"
DECISIONS = ("fix", "followup", "ignore")
MARKER = "[owner-override]"  # the first line of the rendered list, on the PR and in every prompt (AGENTS.md names it)
APPLIED = re.compile(r"^[ \t>*-]*Owner overrides seen/applied:[ \t]*`?([0-9a-f]{8})`?"
                     r"(?:[ \t]*\(decisions:[ \t]*([0-9]{1,2})\b.*)?[ \t]*\r?$\n?", re.M | re.I)
ID = re.compile(r"[0-9a-f]{8}").fullmatch
FINDING_MAX = 300
NOTE_MAX = 1000
MAX_FINDINGS = 50


def key(text):
    """What makes two findings the same: their words, case and spacing aside."""
    return " ".join(text.split()).casefold() if isinstance(text, str) else ""


def line(value, limit, what):
    """value as one display-safe line. Refused when it's longer than limit: a decision is never cut."""
    text = clean(value, limit + 1) if isinstance(value, str) and len(value) <= 4 * limit else None
    if text is None or len(text) > limit:
        raise Refused(f"{what} takes at most {limit} characters")
    return text


def check_target(req):
    repo, pr = req.get("repo"), req.get("pr")
    if not (isinstance(repo, str) and signed.REPO_NAME(repo) and type(pr) is int and 0 < pr < 10**9):
        raise Refused("an owner override needs a clone's name and a PR number")
    return repo, pr


def sign(key_, kept, req, now):
    """The new record: the kept one (None: none yet) with the request's decisions and note applied, signed.
    req: {"repo", "pr", "findings": [{"finding", "decision"}], "note" (None: unchanged), "origin"}."""
    repo, pr = check_target(req)
    asked, note = req.get("findings") or [], req.get("note")
    if not isinstance(asked, list) or (not asked and note is None):
        raise Refused("nothing to record: give a decision or a note")
    new = {}
    for item in asked:
        decision = item.get("decision") if isinstance(item, dict) else None
        text = line(item.get("finding"), FINDING_MAX, "a finding") if decision in DECISIONS else ""
        if not text:
            raise Refused(f"each decision needs a finding and one of {', '.join(DECISIONS)}")
        if key(text) in new:
            raise Refused("the same finding has two decisions")
        new[key(text)] = {"finding": text, "decision": decision}
    findings = [f for f in (kept or {}).get("findings", []) if key(f["finding"]) not in new] + list(new.values())
    if len(findings) > MAX_FINDINGS:
        raise Refused(f"a PR takes at most {MAX_FINDINGS} decisions")
    origin = req.get("origin") if isinstance(req.get("origin"), dict) else {}
    out = {"v": 1, "id": secrets.token_hex(4), "repo": repo, "pr": pr, "findings": findings,
           "note": (kept or {}).get("note", "") if note is None else line(note, NOTE_MAX, "the note"),
           "origin": {k: str(origin.get(k) or "")[:32] for k in ("chat_id", "conv_id")}, "iat": int(now)}
    if trace_id := current_trace_id():
        out["trace_id"] = trace_id
    out["sig"] = signed.mac(key_, DOMAIN, signed.canonical(out))
    return out


def check(key_, record, repo, pr):
    """Root's kept record when its signature is root's and it is about this PR. Refused otherwise."""
    body = {k: v for k, v in record.items() if k != "sig"} if isinstance(record, dict) else {}
    sig = record.get("sig") if isinstance(record, dict) else None
    if ((body.get("repo"), body.get("pr")) != (repo, pr) or not isinstance(sig, str) or not signed.HEX64(sig)
            or not signed.matches(signed.mac(key_, DOMAIN, signed.canonical(body)), sig)):
        raise Refused("root has no valid copy of this PR's owner overrides")
    return record


def applied_line(oid, decisions):
    """What a PR body says once its author applied record `oid`: the runner writes it for a dev job, an outside author
    copies it from the rendered list."""
    return f"Owner overrides seen/applied: `{oid}` (decisions: {decisions}, self-reported)"


def applied_in(body):
    """(record id, decisions or None) from the last such line in a PR body, or None. The author's claim, no check."""
    found = APPLIED.findall(body if isinstance(body, str) else "")
    return (found[-1][0].lower(), int(found[-1][1]) if found[-1][1] else None) if found else None


def lines(record):
    """The standing decisions and the note, one Markdown list line each: the same words for every reader."""
    out = [f"- {f['decision']}: {f['finding']}" for f in record["findings"]]
    return out + ([f"- note: {record['note']}"] if record["note"] else [])
