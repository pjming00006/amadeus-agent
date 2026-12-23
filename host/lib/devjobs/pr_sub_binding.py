"""Resolve a PR subscription's signed PR, job or branch binding for rescans and delivery."""

import re

from devjobs import dev_job_leases, loop_facts
from devjobs.dev_job_cards import parse_time
from ra_common import overrides
from ra_common import signed as ra_signed
from tracing import turn_record

GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?")
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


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


def pr_facts(pr, gh_repo):
    """PR identity and live GitHub facts for matching and delivery."""
    head = pr.get("head") or {}
    created = parse_time(pr.get("created_at"))
    author = str((pr.get("user") or {}).get("login") or "")
    state = "merged" if pr.get("merged") or pr.get("merged_at") else str(pr.get("state") or "")
    base = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
    return {"number": pr["number"], "url": f"https://github.com/{gh_repo}/pull/{pr['number']}",
            "branch": head.get("ref") or "", "created_at": int(created.timestamp()) if created else None,
            "author": author if GITHUB_LOGIN.fullmatch(author) else "", "title": str(pr.get("title") or ""),
            "same_repo": ((head.get("repo") or {}).get("full_name") or "").lower() == gh_repo.lower()
                         and (base or "").lower() == gh_repo.lower(),
            "head": head.get("sha") or "", "draft": bool(pr.get("draft")), "state": state,
            "applied": overrides.applied_in(pr.get("body"))}


def adopt(sub, facts, base=None):
    """Start at the job base when known. Only changed() consumes a merge or close, even on the first lookup."""
    sub["pr"] = {k: facts[k] for k in ("number", "url", "branch", "author", "title", "created_at")}
    # Only use progress from the matching PR. Leave any newer push for changed().
    heads = sub.pop("candidate_heads", {}).get(str(facts["number"]), [])
    if SHA.fullmatch(base or ""):
        heads.insert(0, base)
    heads = heads or [facts["head"]]
    sub["seen"] = {"head": heads[-1], "draft": facts["draft"], "state": "open"}
    for head in heads:
        if head and head not in sub["shas"]:
            sub["shas"].append(head)
    # The PR's facts before this match are its baseline (lib/devjobs/pr_sub_feed.py); so is this observation for
    # the facts' producer when no scan saw the PR yet.
    sub["bound_at"] = loop_facts.position()
    if facts.get("head"):
        loop_facts.seed(sub["repo"], dict(facts, state="open"))  # as seen: its merge or close is still a fact


def agent_pr_problem(facts):
    prefix = dev_jobs().JOB_BRANCH_PREFIX
    if not facts["same_repo"] or not facts["branch"].startswith(prefix) or not SHA.fullmatch(facts["head"]):
        return f"#{facts['number']} isn't a same-repo {prefix}* PR (only those send events here)"
    if facts["state"] != "open":
        return f"#{facts['number']} is already {facts['state']}"
    return None


def job_pr(job):
    """The PR a job opened or continues, or None."""
    return job.get("pr_number") or (job.get("continues") or {}).get("pr") or None


def bound_pr(sub):
    return (sub.get("pr") or {}).get("number")


def follows(repo, number, branch):
    """A job-like record for dev_job_leases.same_pr: a known PR number wins over the branch."""
    return {"repo": repo, "pr_number": number, "branch": branch}


def running_job(repo, number, branch, head=None, since=0):
    """The job responsible for a push. Its final head remains attributable across the terminal save."""
    me = follows(repo, number, branch)
    finished = queued = None
    active = dev_job_leases.active_ids(dev_jobs().JOBS_DIR)
    for j in dev_jobs().list_jobs():
        if not dev_job_leases.same_pr(j, me):
            continue
        if j.get("status") == "running" or (head and j["id"] in active):
            return j["id"]
        if j.get("status") == "queued":
            queued = queued or j["id"]
        # The final head is saved with terminal status. A scan between that save and job_ended
        # still attributes the push to the job. A later ready transition is independent.
        if (head and head == j.get("finished_head") and branch == j.get("branch")
                and job_failures().finished_at(j) >= since):
            finished = j["id"]
    return finished or queued


def finished_before_open(job, facts):
    """A job can account for the branch head without having seen the PR that later used it."""
    created = facts.get("created_at")
    return (type(created) is int and job is not None and job.get("status") in ("done", "failed", "cancelled")
            and 0 < job_failures().finished_at(job) < created)


def terminal_without_pr(kept, job):
    """Only the signed job binding can end without a PR. Never take finality from a queued event."""
    return bool(job and kept["bind"].get("job") == job.get("id") and job.get("repo") == kept["repo"]
                and ra_signed.matches_job_repo(job, kept["full_name"])
                and not (ra_signed.bound_pr(kept) or kept.get("initial") or job_pr(job))
                and job.get("status") in ("done", "cancelled", "failed"))


def job_base(job):
    return job.get("initial_head") if job.get("continues") else job.get("base_sha")


def branch_pr(gh, branch):
    """The one open same-repo PR whose head ref is exactly `branch` (GitHub's head filter), or None (none, or more
    than one)."""
    found = [pr for pr in gh.open_prs_with_head(branch) if (pr.get("head") or {}).get("ref") == branch
             and ((pr.get("head") or {}).get("repo") or {}).get("full_name", "").lower() == gh.repo.lower()]
    return found[0] if len(found) == 1 else None


def verify_branch_job(kept, candidate, job, trace_id):
    """A worker match is a hint. Check the saved result and the original job before trusting the association."""
    branch, number = kept["bind"]["branch"], candidate.get("number")
    if (not job or job.get("status") not in ("running", "done", "failed", "cancelled")
            or (job.get("status") == "running" and job_pr(job) != number)
            or job.get("repo") != kept["repo"] or candidate.get("branch") != branch
            or not ra_signed.matches_job_repo(job, kept["full_name"])
            or (job.get("branch") or (job.get("continues") or {}).get("branch")) != branch
            or type(number) is not int or not 0 < number < 10**9 or (job_pr(job) and job_pr(job) != number)):
        raise Refused("wrong_pr", "the worker match does not belong to this job and branch")
    signed, problem, _ = turn_record.verify_job(job, trace_id=trace_id)  # sends only the signed fields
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
