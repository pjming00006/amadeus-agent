"""The content under the activity log's job and Subscription events: full review findings, read from the job's
own record (job["review_reports"], written by dev_job_review.py post_review). No copy and no store of its own: the
log (ra_common/loop_events.py) carries the job id, round and counts; this reads the findings they point at.

reviews(job)               the latest full review and any merge review after it (what a job's result reports);
                           older jobs: their last digest (review_history / decision.history), legacy=True
report(job_id, rnd, head)  one round's full report ({"round", "head", "verdict", "findings", ...}), or None
outside_reviews()          the reviews agents outside this host left on PRs (lib/devjobs/outside_review.py), as finished
                           review records in the job records' own shape. They are kept next to the job records, never
                           among them, so no queue, list or loop sees a job that never ran. load() reads them by id
rounds(job)                the review rounds a job's record holds (1, 2, ..., "merge"), each once, in order
step(job_id, rnd, head)    one published step ({"round", "stage", "head", "summary", "check", "check_fix"}) from
                           job["step_reports"] (add_step keeps every published step), or None
overrides(repo, pr)        the PR's owner overrides from root's record (ra_common/overrides.py): the one reader of
                           their text, for the jobs' prompts, event turns, the PR comment and agent-dev
summary(job)               {"outcome", "round", "findings"} of a job's result (codes and counts only)

Push summary, pull detail: the Feed and the activity log carry one line per event; `agent-dev findings ID
[--round N|merge]` prints the full report behind it (reviews() or report(), plus overrides()) in any conversation,
read only, no Subscription needed.

A job keeps every round's report (a review never drops an earlier round), so a delivery that comes after the
next round still finds its own. Missing content never blocks anything: report() logs and traces it
(action "dev_job.content", outcome "error") and returns None. docs/architecture/activity-log.md "Loop events".
"""

import json

import host_config
from ra_common import loop_events
from tracing import tracing, turn_record

REVIEWS = ("approve", "changes")
RESULTS = ("approve", "changes", "clean", "needs attention", "failed", "accepted")
log = host_config.log


def reviews(job):
    """(reports, legacy): the latest full round and the merge reviews after it, or the last digest on older jobs."""
    stored = job.get("review_reports")
    if stored is None:
        decision = job.get("decision") or {}
        history = job.get("review_history") or decision.get("history")
        return (history[-1:] if history else [decision]), True
    stored = [r for r in stored if isinstance(r, dict)]
    last = max((i for i, r in enumerate(stored) if r.get("round") != "merge"), default=0)
    return stored[last:], False


def rounds(job):
    """The review rounds job["review_reports"] holds, each once, in order ([] for jobs older than review_reports)."""
    stored = job.get("review_reports") or []
    return list(dict.fromkeys(r.get("round") for r in stored if isinstance(r, dict)
                              and (type(r.get("round")) is int or r.get("round") == "merge")))


def summary(job):
    """A result's outcome, round and finding count. The delivery result groups clean syncs with approvals:
    only actual reviews get a round."""
    verdict = "failed" if job.get("status") == "failed" else job.get("verdict")
    if verdict not in REVIEWS:
        return {"outcome": verdict if verdict in RESULTS else "unknown", "round": None, "findings": None}
    reports, _ = reviews(job)
    last = reports[-1] if reports else {}
    rnd = last.get("round", "merge" if job.get("sync") else job.get("round"))
    findings = last.get("findings")
    return {"outcome": verdict, "round": rnd if type(rnd) is int or rnd == "merge" else None,
            "findings": len(findings) if isinstance(findings, list) else None}


def overrides(repo, pr, trace_id=None):
    """(record or None, problem or None): the PR's owner overrides as root keeps them now."""
    record, problem, _ = turn_record.verify_override(repo, pr, trace_id=trace_id)
    if problem:
        log(f"owner overrides of {repo} #{pr}: not read ({problem})")
        tracing.write_action("pr_override", "pr_override.read", "error", "root_unavailable",
                             tracing.valid_trace_id(trace_id), pr=pr)
        return None, problem
    return record or None, None


def outside_dir():
    from devjobs import dev_jobs  # lazily: it's heavy
    return dev_jobs.JOBS_DIR / "outside"


def save_outside(record):
    outside_dir().mkdir(parents=True, exist_ok=True)
    host_config.write_json(outside_dir() / f"{record['id']}.json", record, indent=1)


def load_outside(review_id):
    try:
        record = json.loads((outside_dir() / f"{review_id}.json").read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("id") == review_id else None


def outside_reviews():
    found = (load_outside(path.stem) for path in outside_dir().glob("*.json") if loop_events.OUTSIDE_ID(path.stem))
    return [record for record in found if record]


def load(job_id):
    if isinstance(job_id, str) and loop_events.OUTSIDE_ID(job_id):
        return load_outside(job_id)
    from devjobs import job_failures  # lazily: it imports dev_jobs
    return job_failures.load(job_id)


def _missing(job_id, what, rnd, reason, trace_id):
    log(f"job {job_id}: no {what} for round {rnd} ({reason})")
    tracing.write_action("dev_job", "dev_job.content", "error", reason, tracing.valid_trace_id(trace_id),
                         job_id=job_id if isinstance(job_id, str) else None)


def add_step(job, head, *, fix_round=None, summary=None, check=None, check_fix=None):
    report = {"round": fix_round, "stage": "dev" if fix_round is None else "fix", "head": head,
              "summary": summary, "check": check}
    if check_fix:
        report["check_fix"] = check_fix
    job.setdefault("step_reports", []).append(report)
    return report


def step(job_id, rnd, head, *, trace_id=None, job=None):
    """Job `job_id`'s published step of fix round `rnd` (None: its initial changes) at commit `head`. None when the
    job or the step is gone (logged and traced, never raises)."""
    try:
        record = job if isinstance(job, dict) and job.get("id") == job_id else load(job_id)
        if not record:
            reason = "no_job"
        else:
            found = [s for s in record.get("step_reports") or []
                     if isinstance(s, dict) and s.get("round") == rnd and s.get("head") == head]
            if found:
                return found[-1]
            reason = "no_step"
    except Exception as exc:  # noqa: BLE001 (content is best effort)
        reason = type(exc).__name__
    _missing(job_id, "step", rnd, reason, trace_id)
    return None


def report(job_id, rnd, head=None, *, trace_id=None, job=None):
    """Job `job_id`'s report of review round `rnd` (a number or "merge"); with `head`, the one of that reviewed
    commit (a job can have more than one merge review). job: the record when the caller has it. None when the job
    or the round is gone (logged and traced, never raises)."""
    reason = None
    try:
        record = job if isinstance(job, dict) and job.get("id") == job_id else load(job_id)
        if not record:
            reason = "no_job"
        else:
            found = [r for r in record.get("review_reports") or []
                     if isinstance(r, dict) and r.get("round") == rnd and (head is None or r.get("head") == head)]
            if found:
                return found[-1]
            reason = "no_round"
    except Exception as exc:  # noqa: BLE001 (content is best effort: the delivery goes on without it)
        reason = type(exc).__name__
    _missing(job_id, "review report", rnd, reason, trace_id)
    return None
