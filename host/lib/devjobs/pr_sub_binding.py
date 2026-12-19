"""Resolve a PR subscription's signed PR, job or branch binding for rescans and delivery."""

from ra_common import signed as ra_signed
from tracing import turn_record


class Refused(Exception):
    """Nothing done: reason is a fixed code (traces), the message says why."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


# Both modules depend on pr_subscriptions. Defer their imports until the binding needs job data.
def dev_jobs():
    from devjobs import dev_jobs as dj
    return dj


def job_failures():
    from devjobs import job_failures as jf
    return jf


def job_pr(job):
    """The PR a job opened or continues, or None."""
    return job.get("pr_number") or (job.get("continues") or {}).get("pr") or None


def branch_pr(gh, branch):
    """The one open same-repo PR whose head ref is exactly `branch` (GitHub's head filter), or None (none, or more
    than one)."""
    found = [pr for pr in gh.open_prs_with_head(branch) if (pr.get("head") or {}).get("ref") == branch
             and ((pr.get("head") or {}).get("repo") or {}).get("full_name", "").lower() == gh.repo.lower()]
    return found[0] if len(found) == 1 else None


def verify_branch_job(kept, candidate, job, trace_id):
    """A worker match is a hint. Check the saved result and the original job before trusting the association."""
    branch, number = kept["bind"]["branch"], candidate.get("number")
    if (not job or job.get("status") not in ("done", "failed", "cancelled")
            or job.get("repo") != kept["repo"] or candidate.get("branch") != branch
            or (job.get("expected_repo") or kept["full_name"]).lower() != kept["full_name"].lower()
            or (job.get("branch") or (job.get("continues") or {}).get("branch")) != branch
            or type(number) is not int or not 0 < number < 10**9 or (job_pr(job) and job_pr(job) != number)):
        raise Refused("wrong_pr", "the worker match does not belong to this job and branch")
    # Only the signed fields matter. Completed jobs may contain large assessments and logs.
    signed, problem, _ = turn_record.verify_job({k: job[k] for k in ra_signed.RETRY_FIELDS if k in job},
                                               trace_id=trace_id)
    if problem or not signed:
        raise Refused("unverified", "could not verify the worker job")
    cont = signed.get("continues") or {}
    if ((job_pr(signed) and job_pr(signed) != number) or (cont.get("branch") and cont["branch"] != branch)
            or (not cont.get("pr") and not cont.get("branch") and ra_signed.job_branch(signed) != branch)):
        raise Refused("wrong_pr", "the signed job does not match the PR")


def waiting_branch(kept):
    return "branch" in kept["bind"] and not (kept.get("initial") or kept.get("pin"))


def binding(sub, kept, trace_id, event_job=None):
    """Return the exact number to check on GitHub and any end reason. Only a waiting branch may search by ref."""
    number = ra_signed.bound_pr(kept) or (kept.get("initial") or {}).get("pr")
    if number is None and "job" in kept["bind"]:
        try:
            job = dev_jobs().load_job(kept["bind"]["job"])
        except (OSError, ValueError):
            return None, None  # start --subscribe signs before queueing
        if job.get("repo") != kept["repo"] or job.get("id") != kept["bind"]["job"]:
            raise Refused("wrong_repo", "the job does not match this subscription")
        number = job_pr(job)
        if not number:
            return None, ("no_pr" if job.get("status") in ("done", "failed", "cancelled") else None)
    if waiting_branch(kept) and (candidate := sub.get("pr")):
        jid = candidate.get("job")
        if not isinstance(jid, str) or not ra_signed.JOB_ID(jid):
            raise Refused("unverified", "the worker match has no job")
        if not event_job or event_job["id"] != jid:
            verify_branch_job(kept, candidate, job_failures().load(jid), trace_id)
        if event_job:  # A second result can arrive before the bridge pins the first match.
            verify_branch_job(kept, candidate, event_job, trace_id)
        number = candidate["number"]
    return number, None


def lookup(kept, gh, number):
    """Check the exact PR last so a closure during the branch search wins over branch reuse."""
    worker = waiting_branch(kept)
    match = branch_pr(gh, kept["bind"]["branch"]) if worker else None
    pr = gh.get_pr(number)
    if pr is None:
        raise OSError("GitHub returned no PR")
    if pr.get("number") != number:
        raise Refused("wrong_pr", "the PR number does not match")
    if worker and pr.get("state") == "open" and (not match or match["number"] != number):
        raise Refused("wrong_pr", "the worker match is not the unique open PR on this branch")
    return pr
