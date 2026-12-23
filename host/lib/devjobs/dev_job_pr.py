"""Dev jobs (lib/devjobs/dev_jobs.py): the PR description and the reviewer's verdict.

The dev agent's final reply is the PR body (## Why / What / Validation / Deployment, see lib/prompts/dev-job-rules.md);
pr_body() adds the task and footer (and an optional note on top, e.g. after a timed-out fix round), or wraps a
reply without the format; extract_pr_body() drops them again, so a body read back from GitHub (a continued
PR) can be reused. parse_review() reads the
reviewer's fenced JSON verdict; format_findings() turns it into text for the PR and the next dev session.

Where the verdict is (find_review): the review turn's final message, else the last valid block in an earlier
assistant message of the same turn (the provider_chat line's "texts", RA_REPLY_TEXTS=1). Job 13h31h
(2026-12-03): the reviewer wrote its block, then waited on a backgrounded `make validate`, and its final
message had none. With no block anywhere the Runner asks the same review session once more (review_turn).
"""

import json
import re

from ra_common import loop_events, overrides

PR_SECTIONS = ("Why", "What", "Validation", "Deployment")
TASK_BLOCK_START = "<details><summary>Task (dev job "
PR_FOOTER = "Opened by the remote-agent dev job runner. A reviewer agent posts its reviews below."
FOLLOWUPS_SECTION = "\n\n## Follow-ups\n\n<!-- remote-agent review follow-ups -->\n"


def _heading_re(name):
    return re.compile(rf"^##[ \t]+{name}[ \t]*:?[ \t]*$", re.M | re.I)


def has_pr_sections(text):
    """True when text has all four `## Why/What/Validation/Deployment` headings, in that order."""
    pos = -1
    for name in PR_SECTIONS:
        m = _heading_re(name).search(text or "", pos + 1)
        if not m:
            return False
        pos = m.start()
    return True


def extract_pr_body(text):
    """The PR body inside an agent reply: from the last `## Why` heading on, or None if it's not all there.
    The last one, so a fix reply that quotes the old body before the new one yields the new one."""
    starts = [m.start() for m in _heading_re("Why").finditer(text or "")]
    if not starts:
        return None
    body = text[starts[-1]:].partition(FOLLOWUPS_SECTION)[0].strip()
    # A body read back from a PR the runner wrote: drop its task block and footer (pr_body adds them again).
    extras = body.find(TASK_BLOCK_START)
    if extras != -1:
        body = body[:extras].rstrip()
    # A body the agent wrapped in a ``` fence: the opening fence was before ## Why; drop the closing
    # one, or it would turn the appended task block and footer into code.
    if len(re.findall(r"^[ \t]*```", body, re.M)) % 2:
        body = re.sub(r"\n[ \t]*```[ \t]*$", "", body).rstrip()
    return body if has_pr_sections(body) else None


def pr_body(reply, job, note=None):
    """The full PR description: the agent's four-section body (or its reply wrapped under ## What with
    placeholders when it didn't follow the format), then the task in a collapsed block and the footer.
    A note goes on top as a quote (dropped again by extract_pr_body). The owner overrides the job applied get one
    line before the footer."""
    body = extract_pr_body(reply)
    if body is None:
        note = "_The dev agent didn't use the PR body format; its reply is under What._"
        body = (f"## Why\n\n{note}\n\n## What\n\n{(reply or '').strip() or '(empty reply)'}\n\n"
                "## Validation\n\n_Not provided._\n\n## Deployment\n\n_Not provided._")
    top = f"> {note}\n\n" if note else ""
    line = ""
    if applied := job.get("overrides_applied"):
        body = overrides.APPLIED.sub("", body).rstrip()  # the runner's line replaces one the agent copied
        line = overrides.applied_line(applied["id"], applied["decisions"]) + "\n\n"
    return (f"{top}{body}\n\n{TASK_BLOCK_START}{job['id']})</summary>\n\n{job['task']}\n\n"
            f"</details>\n\n{line}{PR_FOOTER}")


def with_applied_line(body, applied):
    """A PR body read from GitHub with only the job's applied line changed: it replaces any old one."""
    body, sep, followups = (body or "").partition(FOLLOWUPS_SECTION)
    body = overrides.APPLIED.sub("", body).rstrip()
    footer = f"\n\n{PR_FOOTER}" if body.endswith(PR_FOOTER) else ""
    body = body.removesuffix(PR_FOOTER).rstrip()
    return f"{body}\n\n{overrides.applied_line(applied['id'], applied['decisions'])}{footer}{sep}{followups}"


VERDICTS = ("approve", "changes")
SEVERITIES = ("followup", "minor", "major", "blocker")
# How find_review found the verdict (job log, dev_job.verdict trace event).
FINAL, EARLIER, REASK = "final message", "earlier message", "re-ask"


def blocking_findings(result):
    return [f for f in result["findings"] if f.get("severity") not in ("minor", "followup")]


def verdict_block(text):
    """The last fenced ```json block in text with a verdict of VERDICTS, parsed; None when there is none."""
    for raw in reversed(re.findall(r"```json\s*(\{.*?\})\s*```", text or "", re.S)):
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        verdict = str(r.get("verdict", "")).strip().lower()
        if verdict not in VERDICTS:
            continue
        findings = r.get("findings")
        if not isinstance(findings, list) or any(not isinstance(f, dict) for f in findings):
            continue
        if verdict == "changes" and not findings:
            continue
        for finding in findings:
            finding.pop("owner_decision", None)  # the runner's own field (review_policy.apply_overrides)
        result = {"verdict": verdict, "summary": str(r.get("summary") or ""), "findings": findings}
        if isinstance(receipts := r.get("receipts"), list):
            result["receipts"] = [code for code in receipts if isinstance(code, str)]
        if findings:
            result["verdict"] = "changes" if blocking_findings(result) else "approve"
        return result
    return None


def parse_review(text):
    """The verdict in one reply, or verdict "unknown" with the reply's tail as the summary."""
    return verdict_block(text) or {"verdict": "unknown", "summary": (text or "")[-1500:], "findings": []}


def find_review(final, texts=()):
    """The verdict of a review turn: in its final message, else the last one in its earlier assistant
    messages (`texts`, in order). -> (parsed review, FINAL | EARLIER), or (parse_review(final), None)."""
    found = verdict_block(final)
    if found:
        return found, FINAL
    for text in reversed(list(texts or [])):
        found = verdict_block(text)
        if found:
            return found, EARLIER
    return parse_review(final), None


def finding_location(finding):
    file, line = finding.get("file") or "?", finding.get("line")
    return f"{file}:{line}" if line else file


def finding_texts(findings):
    """One complete string per finding, as graded and printed on the PR."""
    out = []
    for i, f in enumerate(findings, 1):
        rule = f" · {f['rule']}" if "model_severity" in f and "rule" in f else ""
        owner = f" · owner override \"{f['owner_decision']}\"" if f.get("owner_decision") else ""
        text = f"{i}. [{f.get('severity', '?')}{rule}{owner}] {finding_location(f)}: {f.get('issue', '')}"
        if f.get("fix"):
            text += f"\n   Suggested fix: {f['fix']}"
        out.append(text)
    return out


def set_aside_texts(findings):
    """The short list of findings matched to an owner override that ignores them, as printed on the PR."""
    return ["Set aside by owner override", *(f"- {finding_location(f)}: {f.get('issue', '')} "
                                             f"(\"{f['owner_decision']}\")" for f in findings)] if findings else []


def review_report(rnd, head, result):
    """One graded review as kept in review_reports (lib/devjobs/loop_content.py reads it)."""
    report = {"round": rnd, "head": head, "verdict": result["verdict"], "findings": finding_texts(result["findings"])}
    if result.get("set_aside"):
        report["set_aside"] = set_aside_texts(result["set_aside"])
    return report


def format_findings(result, *, blocking_only=False):
    findings = blocking_findings(result) if blocking_only else result["findings"]
    out = [f"Reviewer summary: {result['summary']}", ""] if findings == result["findings"] else []
    aside = [] if blocking_only else set_aside_texts(result.get("set_aside"))
    return "\n".join(out + finding_texts(findings) + ([""] if aside and findings else []) + aside)


def format_reviews(reviews, job, legacy=False):
    """Review text and trace counts for the PR Subscription Feed, from reports the content reader returned
    (loop_content.reviews or report). Older jobs have only a digest."""
    parts = []
    count = chars = 0
    for review in reviews:
        findings = review.get("findings") or []
        if not findings and not review.get("head"):
            continue
        rnd = review.get("round", job.get("round", "?"))
        label = {"merge": "Merge review", loop_events.OUTSIDE: "Outside review (self-reported)"}.get(
            rnd, f"Review round {rnd}")
        if review.get("unpublished"):
            label += " (not published to GitHub)"
        if legacy:
            label += f" (older digest, may be incomplete) · job verdict: {job.get('verdict') or 'unknown'}"
        else:
            label += f" · verdict: {review['verdict']}"
        if review.get("head"):
            label += f" · reviewed head: {review['head']}"
        parts.extend([label, *findings, *(review.get("set_aside") or [])])
        count += len(findings)
        chars += sum(map(len, findings))
    if job.get("followups"):
        parts.append(f"Accepted findings / followups: {job['followups']}")
    return "\n".join(parts), {"findings": count, "finding_chars": chars}


def format_review_reports(job):
    """A job result's review text: its latest full round and later merge reviews (loop_content.reviews)."""
    from devjobs import loop_content
    reviews, legacy = loop_content.reviews(job)
    return format_reviews(reviews, job, legacy)


def add_followups(body, findings, *, keep_existing=False):
    """Replace the runner's final section, or retain it when reviewing only a merge resolution."""
    body, _, previous = body.partition(FOLLOWUPS_SECTION)
    lines = previous.splitlines() if keep_existing else []
    for finding in findings:
        issue = f"{finding_location(finding)}: {finding.get('issue', '')}"
        lines.append("- " + " ".join(issue.split()))
    lines = list(dict.fromkeys(lines))
    if lines:
        return body.rstrip() + FOLLOWUPS_SECTION + "\n".join(lines)
    return body
