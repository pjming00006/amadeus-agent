"""Dev jobs (lib/dev_jobs.py): the PR description and the reviewer's verdict.

The dev agent's final reply is the PR body (## Why / What / Validation / Deployment, see lib/dev-job-rules.md);
pr_body() adds the task and footer (and an optional note on top, e.g. after a timed-out fix round), or wraps a
reply without the format; extract_pr_body() drops them again, so a body read back from GitHub (a continued
PR) can be reused. parse_review() reads the
reviewer's fenced JSON verdict; format_findings() turns it into text for the PR and the next dev session.
"""

import json
import re

PR_SECTIONS = ("Why", "What", "Validation", "Deployment")
TASK_BLOCK_START = "<details><summary>Task (dev job "
PR_FOOTER = "Opened by the remote-agent dev job runner. A reviewer agent posts its reviews below."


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
    body = text[starts[-1]:].strip()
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
    A note goes on top as a quote (dropped again by extract_pr_body)."""
    body = extract_pr_body(reply)
    if body is None:
        note = "_The dev agent didn't use the PR body format; its reply is under What._"
        body = (f"## Why\n\n{note}\n\n## What\n\n{(reply or '').strip() or '(empty reply)'}\n\n"
                "## Validation\n\n_Not provided._\n\n## Deployment\n\n_Not provided._")
    top = f"> {note}\n\n" if note else ""
    return (f"{top}{body}\n\n{TASK_BLOCK_START}{job['id']})</summary>\n\n{job['task']}\n\n"
            f"</details>\n\n{PR_FOOTER}")


def parse_review(text):
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", text, re.S)
    for raw in reversed(blocks):
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        verdict = str(r.get("verdict", "")).lower()
        findings = r.get("findings") if isinstance(r.get("findings"), list) else []
        return {"verdict": verdict, "summary": str(r.get("summary") or ""),
                "findings": [f for f in findings if isinstance(f, dict)]}
    return {"verdict": "unknown", "summary": text[-1500:], "findings": []}


def format_findings(result):
    out = [f"Reviewer summary: {result['summary']}", ""]
    for i, f in enumerate(result["findings"], 1):
        loc = f.get("file") or "?"
        if f.get("line"):
            loc += f":{f['line']}"
        out.append(f"{i}. [{f.get('severity', '?')}] {loc}: {f.get('issue', '')}")
        if f.get("fix"):
            out.append(f"   Suggested fix: {f['fix']}")
    return "\n".join(out)
