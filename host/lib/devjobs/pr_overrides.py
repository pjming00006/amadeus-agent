"""Owner overrides on a PR (ra_common/overrides.py: root's record, one per clone and PR): recording them from the
owner's chat (`agent-dev override`) and wording them for the PR comment and the prompts.

record() has root sign the new record (`ra-turn sign override`, the owner's chat turn only), posts render() on the PR
as one comment (for authors outside this host: AGENTS.md), and logs the fact override_recorded (ids and counts). The
text has one reader, loop_content.overrides(), and one wording, render(), so the newest marked comment reads the same
as root's record. A comment that can't be posted leaves the record in place: jobs and reviews on this host read root's
record, never the comment.
"""

import pathlib
import re

from devjobs import pr_subscriptions as core
from ra_common import overrides
from tracing import tracing, turn_record

TEXT = pathlib.Path(__file__).resolve().parent.parent / "prompts/owner-overrides.md"


def text(record):
    return "\n".join(overrides.lines(record)) or "- none"


def render(record):
    """The one wording of root's record ("" for none): the block at the end of every job's and event turn's prompt and
    the PR comment are this text, always the whole current list. Its first line is overrides.MARKER."""
    if not record:
        return ""
    values = {"ID": record["id"], "DECISIONS": text(record),
              "APPLIED": overrides.applied_line(record["id"], len(record["findings"]))}
    return re.sub(r"\{([A-Z]+)\}", lambda m: values.get(m.group(1), m.group(0)), TEXT.read_text().strip())


def record(repo, pr, findings, note, env):
    """Record the owner's decisions (findings: [(decision, finding)]; note: None leaves it) and tell the PR.
    -> (root's record, what went wrong afterwards or None). core.Refused / ValueError: nothing recorded."""
    trace_id = tracing.current_trace_id() or tracing.new_trace_id()

    def trace(step, outcome, reason=None, **meta):
        tracing.write_action("pr_override", f"pr_override.{step}", outcome, reason, trace_id, pr=pr, **meta)

    try:
        gh = core.github(repo)
        try:
            found = gh.get_pr(pr)
        except Exception as e:  # noqa: BLE001  (GitHub down or no such PR: nothing recorded)
            raise core.Refused("github_error", f"couldn't check PR #{pr} on GitHub ({type(e).__name__})") from None
        if found.get("state") != "open":
            raise core.Refused("pr_closed", f"PR #{pr} isn't open")
        origin = core.origin_from_env(env)
        out, problem, refused = turn_record.sign("override", {
            "repo": repo, "pr": pr, "note": note, "origin": origin,
            "findings": [{"finding": finding, "decision": decision} for decision, finding in findings],
        }, trace_id=trace_id)
        if problem:
            raise core.Refused("root_refused" if refused else "root_unavailable", problem)
    except core.Refused as e:
        trace("record", "refused", e.reason)
        raise
    trace("record", "ok", override=out["id"], decisions=len(out["findings"]))
    problems = []
    try:
        gh.comment(pr, render(out))
        trace("comment", "ok", override=out["id"])
    except Exception as e:  # noqa: BLE001  (the record stands: jobs here read it, not the comment)
        trace("comment", "error", "github_error", override=out["id"])
        problems.append(f"Not posted on the PR ({type(e).__name__}). Run the same command again to post it.")
    _, problem, _ = turn_record.note_fact("override_recorded", trace_id=trace_id, repo=repo, pr=pr, override=out["id"])
    if problem:
        trace("fact", "error", "root_unavailable", override=out["id"])
        problems.append("Not in the activity log.")
    return out, " ".join(problems) or None
