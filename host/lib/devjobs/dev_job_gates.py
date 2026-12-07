"""Persistent PR status and owner releases for the dev-job scheduler."""

import json

from chat.telegram_format import BUTTON, notice
from devjobs import dev_job_leases as leases
from devjobs.dev_job_cards import parse_time
from devjobs.job_queue import job_action, job_claim_lock
import host_config
from tracing import tracing


def _path():
    from devjobs import dev_jobs
    return dev_jobs.JOBS_DIR / "gates" / "prs.json"


def load():
    try:
        return json.loads(_path().read_text())
    except FileNotFoundError:
        return {}


def pr_key(job):
    number = job.get("pr_number")
    return (job.get("repo"), number) if type(number) is int and number > 0 and job.get("repo") else None


def pr_status(state, key):
    return state.get("prs", {}).get(key[0], {}).get(str(key[1])) if key else None


def github_status(pr):
    if pr.get("merged"):
        return "merged"
    return pr.get("state") if pr.get("state") in ("open", "closed") else None


def unresolved(job):
    return (job.get("status") == "failed" or
            (job.get("status") == "done" and job.get("verdict") in ("changes", "needs attention")))


def full_approval(job):
    return not job.get("sync") and job.get("status") == "done" and job.get("verdict") == "approve"


def held_leases(jobs, state):
    """The most recent resolution decision for each PR. Old records already have the required fields."""
    decisions = {}
    finished = sorted(jobs, key=lambda j: (j.get("finished") or j.get("created", ""), j.get("lease_decided_at", 0),
                                          j.get("started") or "", j.get("created") or "", j["id"]))
    for job in finished:
        key = pr_key(job)
        if key and (unresolved(job) or full_approval(job)):
            decisions[key] = job
    released = state.get("released_leases", {})
    return [job for key, job in decisions.items()
            if unresolved(job) and job["id"] not in released and pr_status(state, key) not in ("merged", "closed")]


def dependency_wait(job, by_id, state):
    if job["id"] in state.get("released_dependencies", {}):
        return None
    closed = state.get("closed_dependencies", {}).get(job["id"], {})
    waiting = None
    for jid in job.get("after", ()):
        dep = by_id.get(jid)
        if dep is None:
            return "Blocked", f"{jid} is missing"
        if dep.get("status") == "cancelled":
            return "Blocked", f"{jid} cancelled"
        if jid in closed:
            return "Blocked", f"{jid} (#{closed[jid]} closed without merging)"
        key = pr_key(dep)
        status = pr_status(state, key)
        if status == "closed":
            return "Blocked", f"{jid} (#{key[1]} closed without merging)"
        if status != "merged" and waiting is None:
            waiting = ("Waits", f"after {jid} (#{key[1]} not merged)" if key else f"after {jid} (waiting for a PR)")
    return waiting


def tracked_prs(jobs, state):
    """Only PRs with a held lease, running jobs with PRs, and active dependencies need GitHub reads."""
    by_id = {job["id"]: job for job in jobs}
    tracked = held_leases(jobs, state) + [job for job in jobs if job.get("status") == "running"]
    for job in jobs:
        if job.get("status") == "queued" and job["id"] not in state.get("released_dependencies", {}):
            tracked.extend(by_id[jid] for jid in job.get("after", ()) if jid in by_id)
    return {key for job in tracked if (key := pr_key(job)) and pr_status(state, key) != "merged"}


def record_unmerged_close(repo, number, closed_at, trace_id):
    record_pr_states(repo, {number: "closed"}, closed_at, trace_id, webhook_close=number)


def record_pr_states(repo, statuses, observed, trace_id, *, webhook_close=None, closures=None):
    """Apply verified GitHub states atomically with owner releases, discarding older observations."""
    if not statuses:
        return
    from devjobs import dev_jobs

    with job_claim_lock():
        state = load()
        jobs = dev_jobs.list_jobs()
        held = {job["pr_number"]: job for job in held_leases(jobs, state) if job["repo"] == repo}
        prs = state.setdefault("prs", {}).setdefault(repo, {})
        seen = state.setdefault("observed", {}).setdefault(repo, {})
        releases, dependency_cutoffs, closure_times = [], {}, {}
        for number, status in statuses.items():
            key = str(number)
            if prs.get(key) == "merged" or (status != "merged" and seen.get(key, 0) > observed):
                continue
            if status == "closed":
                dependency_cutoffs[number] = observed
            prs[key], seen[key] = status, observed
            if status in ("closed", "merged") and number in held and number != webhook_close:
                job = held.pop(number)
                state.setdefault("released_leases", {})[job["id"]] = True
                releases.append((job, status))
        if webhook_close is not None:
            dependency_cutoffs[webhook_close] = closure_times[webhook_close] = observed
        # A recovered closure releases the old lease. Jobs queued before reopening stay blocked.
        for number, windows in (closures or {}).items():
            for close_stamp, reopen_stamp in windows:
                closed_at, reopened_at = parse_time(close_stamp), parse_time(reopen_stamp)
                if closed_at and reopened_at:
                    closure_times[number] = max(closure_times.get(number, 0), closed_at.timestamp())
                    dependency_cutoffs[number] = max(dependency_cutoffs.get(number, 0), reopened_at.timestamp())
        remember_closed_dependencies(jobs, state, repo, dependency_cutoffs)
        for number, at in closure_times.items():
            holder = held.get(number)
            finished = parse_time(holder.get("finished")) if holder else None
            if finished and finished.timestamp() <= at:
                state.setdefault("released_leases", {})[holder["id"]] = True
                releases.append((holder, "closed"))
        host_config.write_json(_path(), state)
    if webhook_close is not None:
        tracing.write_action("pr_sync", "pr_sync.job_pr", "ok", "unmerged_close", trace_id, pr=webhook_close)
    for job, status in releases:
        job_action(job, "lease", "ok", "release", pr=job["pr_number"], trigger=status, origin_trace_id=trace_id)


def remember_closed_dependencies(jobs, state, repo, cutoffs):
    if not cutoffs:
        return
    by_id = {job["id"]: job for job in jobs}
    for job in queue_order(jobs):
        created = parse_time(job.get("created"))
        if job["id"] in state.get("released_dependencies", {}):
            continue
        for jid in job.get("after", ()):
            key = pr_key(by_id.get(jid, {}))
            if key and key[0] == repo and key[1] in cutoffs and (created is None or created.timestamp() < cutoffs[key[1]]):
                state.setdefault("closed_dependencies", {}).setdefault(job["id"], {})[jid] = key[1]


def hold_notice(job):
    return f"Lease: held by PR #{job['pr_number']}"


def release_buttons(job, kind):
    return [(BUTTON["release"], f"joblease:{kind}:{job['id']}")]


def release_card(job_id):
    """Offer the owner a release from /job, including jobs queued before this feature."""
    from devjobs import dev_jobs
    jobs, state = dev_jobs.list_jobs(), load()
    by_id = {j["id"]: j for j in jobs}
    job = by_id.get(job_id)
    if not job:
        return None
    if job in held_leases(jobs, state):
        return (notice(f"🛠 Job {job_id} lease", hold_notice(job),
                       "Release lets overlapping jobs start."), release_buttons(job, "lease"))
    if job.get("status") == "queued" and (wait := dependency_wait(job, by_id, state)):
        return (notice(f"🛠 Job {job_id} dependencies", wait,
                       "Release lets this job start without waiting for its dependencies."), release_buttons(job, "after"))
    return None


def request_release(job_id, kind, trace_id):
    """Owner tap. A stale tap cannot release a successor's lease or a different kind of wait."""
    from devjobs import dev_jobs

    def result(outcome, reason, title):
        tracing.write_action("dev_job", "dev_job.release", outcome, reason, trace_id,
                             job_id=job_id if dev_jobs.ID_RE.fullmatch(job_id) else None,
                             kind=kind if kind in ("lease", "after") else None)
        return notice(title, ("Job", job_id))

    if kind not in ("lease", "after") or not dev_jobs.ID_RE.fullmatch(job_id):
        return result("refused", "invalid_request", "❌ Release failed")
    try:
        with job_claim_lock():
            jobs, state = dev_jobs.list_jobs(), load()
            job = next((record for record in jobs if record["id"] == job_id), None)
            if not job:
                return result("refused", "not_found", "❓ Job not found")
            if kind == "lease" and job in held_leases(jobs, state):
                field, title = "released_leases", "✅ Lease released"
            elif (kind == "after" and job["status"] == "queued"
                  and dependency_wait(job, {j["id"]: j for j in jobs}, state)):
                field, title = "released_dependencies", "✅ Dependencies released"
            else:
                return result("refused", "nothing_to_release", "ℹ️ Nothing to release")
            state.setdefault(field, {})[job_id] = True
            if kind == "after":
                state.get("closed_dependencies", {}).pop(job_id, None)
            host_config.write_json(_path(), state)
    except (OSError, ValueError):
        return result("error", "state_write_failed", "❌ Release failed")
    if kind == "lease":
        job_action(job, "lease", "ok", "release", pr=job["pr_number"], trigger="owner", origin_trace_id=trace_id)
    return result("ok", None, title)


def inherited_scope(job, held):
    scope = list(job.get("scope") or ())
    for holder in held:
        if leases.same_pr(job, holder):
            scope.extend(leases.lease_of(holder))
    return [leases.WHOLE_REPO] if not scope or leases.WHOLE_REPO in scope else list(dict.fromkeys(scope))


def queue_order(jobs):
    """Queue sync jobs first, then continuations, then new jobs. Keep FIFO within each group."""
    return sorted((j for j in jobs if j.get("status") == "queued"),
                  key=lambda j: (not j.get("sync"), not j.get("continues"), j.get("created", "")))


def running_jobs(jobs):
    return [j for j in jobs if j.get("status") == "running"]


def scheduling_jobs(jobs):
    """A checkpoint claimed for resumption counts as active while the runner restores it."""
    from devjobs import dev_jobs

    running = running_jobs(jobs)
    if not any(job.get("checkpoint") for job in running):
        return running
    active = set(dev_jobs.active_ids())
    return [dict(job, checkpoint=None, waiting=None) if job.get("checkpoint") and job["id"] in active else job
            for job in running]


def startable(jobs, mem_mb=None, limit=None):
    """dev_job_leases.schedule() over the job records: (queued jobs that may start now in queue order,
    {job id: why it waits}). mem_mb: MemAvailable now (None: not measured yet)."""
    state = load()
    held = held_leases(jobs, state)
    by_id = {j["id"]: j for j in jobs}
    ready, waits = [], {}
    for job in queue_order(jobs):
        wait = dependency_wait(job, by_id, state)
        if wait:
            waits[job["id"]] = wait[1] if wait[0] == "Waits" else f"Blocked: {wait[1]}"
        else:
            ready.append(dict(job, lease=inherited_scope(job, held)))
    start, lease_waits = leases.schedule(ready, scheduling_jobs(jobs), limit or leases.max_parallel(), mem_mb,
                                       leases.min_free_mb(), held=held)
    # The worker sends the unchanged, signed queue record to root before claiming it.
    return [by_id[j["id"]] for j in start], {**waits, **lease_waits}
