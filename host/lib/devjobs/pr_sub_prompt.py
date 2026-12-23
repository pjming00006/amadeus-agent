"""Render PR subscription events with a separate block for untrusted data."""

import pathlib
import re
import secrets

from devjobs import pr_subscriptions as core
from devjobs.dev_job_cards import result_words, review_rounds, short_head
from devjobs import loop_content, pr_overrides
from devjobs.dev_job_pr import format_review_reports, format_reviews
from devjobs.pr_sub_binding import GITHUB_LOGIN, SHA
from ra_common import grants, loop_events
from ra_common import signed as ra_signed

PROMPTS = pathlib.Path(__file__).resolve().parent.parent / "prompts"
PROMPT = PROMPTS / "pr-subscription.md"
FACTS = PROMPTS / "pr-subscription-facts.md"
DATA = PROMPTS / "pr-subscription-data.md"
PUSHES_SHOWN = 20  # more pushes than this: the first and last ten, the rest counted
TITLE_CHARS, BODY_CHARS, ERROR_CHARS = 300, 3000, 1500
EVENT_WORDS = {"push": "new commits", "ready": "ready for review", "merged": "merged",
               "closed": "closed without merging"}
JOB_WORDS = {"approved": "approved", "findings": "ended with findings left", "failed": "failed"}
MISSING = "The review's findings are not available on this host."  # a job record that's gone (loop_content)
MISSING_STEP = "The step's summary is not available on this host."


def job_words(ev):
    if ev.get("outcome"):
        words = result_words(ev)
        return "approved" if words == "review approved" else words
    return JOB_WORDS.get(ev.get("result"), "ended")


def event_words(ev):
    if ev["kind"] == "dev_completed":
        rnd = ev.get("round")
        if ev.get("stage") == "fix" and type(rnd) is int:
            return f"fix after review {rnd} published" if rnd else "fix for previous job published"
        return "initial changes published"
    if ev["kind"] == "review_completed":
        if ev.get("round") == loop_events.OUTSIDE:
            return "outside review completed (self-reported)"
        return f"review {ev['round']} completed" if type(ev.get("round")) is int else "review completed"
    if ev["kind"] in core.OVERRIDE_EVENTS:
        n = ev.get("decisions") or 0
        who = f"job {ev['job']}" if ev.get("job") else "the PR's author"
        done = "recorded" if ev["kind"] == "override_recorded" else f"applied by {who} (self-reported)"
        return f"owner override {done}, {n} decision{'s' if n != 1 else ''}"
    if ev["kind"] == "job":
        return f"dev job {ev['job']} {job_words(ev)}"
    if ev["kind"] == "ended":
        return "its job ended without a PR"
    return ", ".join(EVENT_WORDS[c] for c in ev.get("changes") or [ev["kind"]])


def push_line(p):
    n = p.get("commits")
    who = f"job {p['job']}" if ra_signed.JOB_ID(str(p.get("job") or "")) else "a push"
    what = f"{n} commit{'s' if n != 1 else ''}" if isinstance(n, int) else "commits"
    return f"- {who}: {what}, {short_head(p.get('old'))} -> {short_head(p.get('new'))}"


def pushes_text(pushes):
    """Every push recorded since the last event (the first and last ten of more than PUSHES_SHOWN, the rest
    counted), with the totals."""
    if not pushes:
        return ""
    if len(pushes) <= PUSHES_SHOWN:
        lines = [push_line(p) for p in pushes]
    else:
        half = PUSHES_SHOWN // 2
        middle = pushes[half:-half]
        known = [p["commits"] for p in middle if isinstance(p.get("commits"), int)]
        lines = [*(push_line(p) for p in pushes[:half]),
                 f"- {len(middle)} more pushes ({sum(known)} commits"
                 + (f", {len(middle) - len(known)} uncounted" if len(known) < len(middle) else "") + ")",
                 *(push_line(p) for p in pushes[-half:])]
    counted = [p["commits"] for p in pushes if isinstance(p.get("commits"), int)]
    total = f"{len(pushes)} push{'es' if len(pushes) != 1 else ''}, {sum(counted)} commits" + (
        " counted" if len(counted) < len(pushes) else "")
    first, last = pushes[0].get("old"), pushes[-1].get("new")
    return (f"Pushes since the last event ({total}, {short_head(first)} -> {short_head(last)}):\n"
            + "\n".join(lines) + "\n")


def compare_link(url, old, new):
    m = re.match(r"(https://github\.com/[^/]+/[^/]+)/pull/\d+$", url or "")
    if m and old and new and old != new and SHA.fullmatch(old) and SHA.fullmatch(new):
        return f"{m[1]}/compare/{old}...{new}"
    return url or "-"


def first_old(ev):
    """The head before the first change this event reports: the oldest recorded push's, else the event's."""
    pushes = ev.get("pushes") or []
    return (pushes[0].get("old") if pushes else None) or ev.get("old")


def untrusted(text):
    return core.job_failures().untrusted(text)


def fill(path, values):
    return re.sub(r"\{([A-Z]+)\}", lambda m: values.get(m.group(1), m.group(0)), path.read_text())


def overrides_text(ev, read):
    """The PR's current owner overrides for the facts block. read: loop_content.overrides()'s answer."""
    record, problem = read
    if problem:
        return "Owner overrides: could not be read just now. Say so if your advice depends on them.\n"
    note = ""
    if ev.get("override") and ev["override"] != (record or {}).get("id"):
        note = f"The owner changed the overrides after {ev['override']}. This is the current list.\n"
    return f"\n{note}{pr_overrides.render(record)}\n" if record else ""


def context(kept, sub, ev, pr=None, job=None, tag=None, overrides=(None, None)):
    """(facts, data, counts) for the event turn: the owner's note,
    repo, PR, event, head, author, compare range and pushes (lib/prompts/pr-subscription-facts.md); the PR's title
    and description, review findings and job errors as untrusted data (pr-subscription-data.md). overrides: the
    owner's own decisions, from root's record (loop_content.overrides), so they stand with the facts. pr: the PR as GitHub
    shows it now (its author, title and description), else what the subscription last saw."""
    tag = tag or secrets.token_hex(4)
    pr = pr or {}
    rec = sub.get("pr") or {}
    number = pr.get("number") or rec.get("number")
    url = pr.get("html_url") or rec.get("url") or ""
    author = str((pr.get("user") or {}).get("login") or rec.get("author") or "")
    head = ev.get("head") or (pr.get("head") or {}).get("sha") or "-"
    job_line = ""
    body = ""
    counts = {}
    if ev["kind"] in core.PROGRESS_EVENTS:
        job_line = f"Job: {ev['job']} (progress update)\n"
        if ev["kind"] == "dev_completed":
            # The step's summary and check stay in the job's record. The fact points at them (job, round, head).
            step = loop_content.step(ev["job"], ev.get("round"), ev.get("head"), trace_id=ev.get("trace_id"),
                                     job=job)
            body = f"Changes:\n{step['summary']}\n\nRunner check: {step['check']}" if step else MISSING_STEP
            if step and step.get("check_fix"):
                body += f"\nCheck fix: {step['check_fix']}"
        else:
            if ev.get("round") == loop_events.OUTSIDE:
                job_line = "Reviewer: an agent outside this host (self-reported). This host graded the findings.\n"
            job_line += f"Review: {result_words(ev)} at {short_head(ev.get('head'))}\n"
            # The full findings stay in the job's record. The event points at them (job, round, reviewed head).
            report = loop_content.report(ev["job"], ev.get("round"), ev.get("head"), trace_id=ev.get("trace_id"),
                                         job=job)
            body, counts = format_reviews([report], {}) if report else (MISSING, {})
    elif ev["kind"] == "job":
        words = job_words(ev)
        job_line = f"Job: {ev['job']} ({words})\n"
        if ev.get("phase") == "exhausted" or (not ev.get("phase") and job and ev["result"] == "findings"
                and not job.get("review_only")
                and not job.get("sync") and job.get("round") == review_rounds(job)
                and job.get("verdict") == "changes"):
            job_line += "All review rounds used. Findings remain.\n"
        if job and ev.get("result") == "failed":
            body = f"Job {ev['job']} error:\n{str(job.get('error') or '-')[:ERROR_CHARS]}\n\n"
        if job:
            review, counts = format_review_reports(job)
            if review:
                body += f"Job {ev['job']} review:\n{review}\n\n"
                if pr.get("body"):
                    body += "PR description:\n"
    if ev["kind"] in (*core.PROGRESS_EVENTS, "job"):
        reviewed = ev.get("reviewed_head") or ev.get("head")
        current = (pr.get("head") or {}).get("sha")
        if reviewed and current and reviewed != current:
            job_line += f"Earlier head: {short_head(reviewed)}. Current PR head: {short_head(current)}.\n"
        if ev.get("outcome") == "approve":
            job_line += "Review approval alone does not confirm a merge.\n"
    # A later fix may already have replaced the PR description.
    if ev["kind"] not in core.PROGRESS_EVENTS:
        body += str(pr.get("body") or "")[:BODY_CHARS]
    facts = fill(FACTS, {"SUB": kept["id"], "NOTE": kept["note"], "REPO": kept["repo"], "PR": str(number or "?"),
                         "EVENT": event_words(ev), "HEAD": head if SHA.fullmatch(head) else "-",
                         "AUTHOR": author if GITHUB_LOGIN.fullmatch(author) else "-",
                         "LINK": compare_link(url, first_old(ev), ev.get("head")), "JOB": job_line,
                         "PUSHES": pushes_text(ev.get("pushes")), "OVERRIDES": overrides_text(ev, overrides)})
    data = fill(DATA, {"TITLE": untrusted(str(pr.get("title") or rec.get("title") or "-")[:TITLE_CHARS]),
                       "BODY": untrusted(body or "-"), "TAG": tag})
    return facts, data, counts


def prompt(kept, sub, ev, may_review, pr=None, job=None, tag=None, *, may_extend=False, overrides=(None, None)):
    """The event turn's prompt (lib/prompts/pr-subscription.md, with context()). may_review: the pr.review choice
    (pr-subscription-review.md); may_extend: the loop.extend choice (pr-subscription-extend.md, with its limit)."""
    facts, data, counts = context(kept, sub, ev, pr, job, tag, overrides)
    review = (PROMPTS / "pr-subscription-review.md").read_text() if may_review else ""
    extend = fill(PROMPTS / "pr-subscription-extend.md", {"ROUNDS": str(kept.get(grants.EXTEND_ROUNDS))}) \
        if may_extend else ""
    return fill(PROMPT, {"FACTS": facts, "DATA": data, "REVIEW": review, "EXTEND": extend}), counts
