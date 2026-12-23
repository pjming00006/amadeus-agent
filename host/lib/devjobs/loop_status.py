"""Resolve a controller snapshot for an owner request. Feed events never select a job."""

import subprocess
from dataclasses import dataclass

from devjobs import dev_job_cards as cards, dev_job_gates as gates, dev_job_leases as leases
from devjobs import loop_controller, loop_facts
from devjobs.pr_sub_binding import job_pr
from ra_common import loop_events, signed

ACTIVE = ("running", "queued")
AMBIGUOUS = "multiple loops match. Check agent-dev list and specify a job ID."
CONFLICT = "conflicting jobs on this PR. Check agent-dev list before changing a job."
STALE = "the target changed. Check agent-dev status again before acting."
NO_MATCH = "no matching loop. Check agent-dev list for the repo and job ID."


def root_id(job, jobs):
    # A queued continuation has no controller yet. Project the same lineage as record_pr
    # without editing the signed queue or treating a branch name alone as a PR.
    if job.get("loop_id") and job["loop_id"] != job["id"]:
        return job["loop_id"]
    if job.get("continues") and not job.get("pr_number") and (
            job.get("continuation_of") or job_pr(job)):
        return loop_controller.lineage(dict(job, pr_number=job_pr(job)), jobs)
    return job.get("loop_id") or job["id"]


@dataclass(frozen=True)
class Target:
    loop: str
    job: dict
    history: list
    pr: int | None
    remote: str | None

    @property
    def active(self):
        return self.job["status"] in ACTIVE

    def observation(self):
        if not self.pr:
            return {}, None
        repo = self.job["repo"]
        seen = loop_facts.load_state()["prs"].get(f"{repo}#{self.pr}", {})
        gate = gates.pr_status(gates.load(), (repo, self.pr))
        return seen, gate if gate in ("merged", "closed") else seen.get("state") or gate

    def continuation(self, jobs, *, new_task=False):
        if self.active:
            raise ValueError("a job is still active. Wait for its result or stop it first.")
        if not self.pr or loop_controller.mode(self.job) != "development":
            raise ValueError("choose a development job with a PR. Check agent-dev list.")
        if not self.remote:
            raise ValueError("missing repository identity. Check the clone and PR before continuing.")
        self.check_source(new_task)
        if resolve(jobs, repo=self.job["repo"], pr=self.pr).loop != self.loop:
            raise ValueError(STALE)

    def check_inheritance(self):
        if not self.job.get("task") or not self.job.get("trace_id"):
            raise ValueError("missing job identity or task. Check the PR and use start with an explicit task.")

    def check_source(self, new_task):
        if not new_task:
            self.check_inheritance()
        if self.observation()[1] in ("merged", "closed"):
            raise ValueError("the PR is closed. Check its state before starting more work.")


def pr_numbers(jobs):
    return {n for j in jobs for n in (j.get("pr_number"), (j.get("continues") or {}).get("pr")) if n}


def repositories(jobs):
    return {name.lower(): name for j in jobs for name in
            (j.get("github_repo"), j.get("expected_repo"), j.get("target_repo")) if name}


def resolve(jobs, jid=None, *, repo=None, pr=None, write=False):
    """Reads follow an old ID. Writes always name the exact active or latest job."""
    if jid is not None:
        if repo is not None or pr is not None or not signed.JOB_ID(jid):
            raise ValueError("use one loop or job ID, or --repo NAME --pr N.")
    elif not (repo and signed.REPO_NAME(repo) and loop_events.pr_number(pr)):
        raise ValueError("use a loop or job ID, or both --repo NAME and --pr N.")

    roots = {j["id"]: root_id(j, jobs) for j in jobs}
    if jid is not None:
        matches = {root for key, root in roots.items() if jid in (key, root)}
    else:
        matches = {roots[j["id"]] for j in jobs if j.get("repo") == repo and job_pr(j) == pr
                   and loop_controller.mode(j) == "development"}
    if not matches:
        raise ValueError(NO_MATCH)
    if len(matches) != 1:
        raise ValueError(AMBIGUOUS)
    loop = matches.pop()
    history = [j for j in jobs if roots[j["id"]] == loop]
    repos = {j.get("repo") for j in history}
    numbers, remotes = pr_numbers(history), repositories(history)
    if (not signed.JOB_ID(loop) or len(repos) != 1 or not loop_events.repo_of(history[0])
            or len(numbers) > 1 or any(not loop_events.pr_number(n) for n in numbers) or len(remotes) > 1
            or any(j.get("status") not in (*ACTIVE, "done", "failed", "cancelled") for j in history)):
        raise ValueError("inconsistent loop identity. Check the repo and job IDs in agent-dev list.")
    number = next(iter(numbers), None)
    active = [j for j in history if j["status"] in ACTIVE]
    if len(active) > 1:
        raise ValueError(CONFLICT)
    # Older stamps have only second precision. Never break a tie by directory order.
    parents = {j.get("continuation_of") or j.get("owner_continue") for j in history}
    latest = active or [j for j in history if j["id"] not in parents]
    if not latest:
        raise ValueError(STALE)

    job = newest_job(latest)
    if write:
        if jid != job["id"]:
            raise ValueError(STALE)
        if any(other["id"] != jid and other["status"] in ACTIVE and leases.same_pr(job, other)
               for other in jobs):
            raise ValueError(CONFLICT)
    return Target(loop, job, history, number, next(iter(remotes.values()), None))


def newest_job(records):
    def order(record):
        return (record.get("finished") or "", record.get("lease_decided_at") or 0, record.get("created") or "")

    newest = max(map(order, records))
    candidates = [j for j in records if order(j) == newest]
    if len(candidates) != 1:
        raise ValueError("cannot identify the latest job. Check agent-dev list and the PR.")
    return candidates[0]


def uses_branch(job, branch):
    return bool(branch) and branch in (job.get("branch"), (job.get("continues") or {}).get("branch"))


def on_branch(jobs, repo, branch):
    return [j for j in jobs if j.get("repo") == repo and uses_branch(j, branch)]


def known_remote(jobs, repo, pr=None, branch=None):
    """The repository earlier jobs on this PR or branch recorded, or None."""
    matches = [j for j in jobs if j.get("repo") == repo and (
        (pr and job_pr(j) == pr) or uses_branch(j, branch))]
    remotes = repositories(matches)
    if len(remotes) > 1:
        raise ValueError("this branch has multiple repositories. Check the clone and PR before continuing.")
    return next(iter(remotes.values()), None)


def branch_pr(jobs, repo, branch):
    """Resolve a branch alias only in this clone. Reused branches need a PR number."""
    matches = on_branch(jobs, repo, branch)
    numbers = pr_numbers(matches)
    known_remote(jobs, repo, branch=branch)
    if len(numbers) > 1:
        raise ValueError("multiple PRs used this branch. Check agent-dev list and specify a PR number.")
    if any(j["status"] in ACTIVE and not job_pr(j) for j in matches):
        raise ValueError("a job on this branch is still active. Wait for its result or stop it first.")
    return next(iter(numbers), None)


def branch_target(jobs, repo, branch, *, new_task):
    """A recovery branch before its PR exists. The newest owner-queued job on it is the source.
    A granted review's fixed brief or a worker's sync never supplies the task."""
    matches = on_branch(jobs, repo, branch)
    sources = [j for j in matches if not j.get("expected_head") and not j.get("sync")]
    if not sources:
        return None
    source = newest_job(sources)
    if source["status"] in ACTIVE:
        raise ValueError("a job on this branch is still active. Wait for its result or stop it first.")
    target = Target(root_id(source, jobs), source, matches, None, known_remote(jobs, repo, branch=branch))
    target.check_source(new_task)
    return target


def continuation_target(jobs, repo, cont, *, new_task):
    """One resolution for a PR number, a branch linked to a PR and a pre-PR recovery branch.
    Sets cont["pr"] when the branch has one. Admission repeats it under the claim lock."""
    if not signed.REPO_NAME(repo or ""):
        raise ValueError("use the exact clone name under ~/workspace.")
    if (branch := cont.get("branch")) and "pr" not in cont and (number := branch_pr(jobs, repo, branch)):
        cont["pr"] = number
    if "pr" in cont:
        return pr_target(jobs, repo, cont["pr"], new_task=new_task)
    return branch_target(jobs, repo, branch, new_task=new_task)


def continuation_brief(repo, cont):
    """Return the branch's task and any GitHub repository used to resolve it before signing."""
    from devjobs import dev_jobs as dj

    if not dj.brief_dir(repo).is_dir():
        return None, None
    if branch := cont.get("branch"):
        return dj.load_brief(repo, branch), None

    # Normally the worker resolves a PR number. Pin the same repository and branch
    # in the signed request so the worker checks both again before using this task.
    repo_dir = dj.WORKSPACE / repo
    try:
        disabled = dj.dev_job_git.vault_git_disabled(repo_dir)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ValueError("couldn't check the vault policy for this clone") from None
    if disabled:
        raise ValueError("the personal knowledge vault is disabled on this install")
    try:
        remote = dj.dev_job_git.target_repo(repo_dir, None)
        auth = dj.GitHubAuth(remote, lambda _: None, polling=True)
        pr = dj.GitHub(auth, remote).get_pr(cont["pr"]) if auth.mode else None
    except Exception:  # noqa: BLE001 (never print GitHub or credential errors)
        pr = None
    if not pr:
        raise ValueError(f"couldn't check PR #{cont['pr']}. Use --continue with the branch name or pass --task.")
    head = pr.get("head") or {}
    if (pr.get("number") != cont["pr"] or pr.get("state") != "open"
            or ((head.get("repo") or {}).get("full_name") or "").lower() != remote.lower()):
        raise ValueError("choose an open PR from this repository")
    cont["branch"] = head.get("ref")
    return dj.load_brief(repo, cont["branch"]), remote


def pr_target(jobs, repo, pr, *, new_task):
    """An owner can also name a PR with no development history and supply a new task."""
    if not loop_events.pr_number(pr) or not signed.REPO_NAME(repo):
        raise ValueError("use the exact clone name and a positive PR number.")
    matches = [j for j in jobs if j.get("repo") == repo and job_pr(j) == pr]
    if not any(loop_controller.mode(j) == "development" for j in matches):
        if any(j["status"] in ACTIVE for j in matches):
            raise ValueError(CONFLICT)
        # Legacy start can reuse an owner's manual review brief. A granted review has
        # a fixed task and expected_head. Neither kind of review starts a development loop.
        manual = [j for j in matches if j.get("review_only") and not j.get("expected_head")]
        if not manual:
            return None
        source = resolve(jobs, newest_job(manual)["id"], write=True)
        source.check_source(new_task)
        return source
    target = resolve(jobs, repo=repo, pr=pr)
    target.continuation(jobs, new_task=new_task)
    return target


def queue_continuation(target, job, *, new_task=False, branch=None):
    """Bind the verified clone repository to every development continuation, with or without a PR."""
    from devjobs import dev_jobs as dj, job_queue
    repo, cont = job["repo"], job["continues"]
    pr = cont.get("pr")
    if not signed.REPO_NAME(repo):
        raise ValueError("use the exact clone name under ~/workspace.")
    expected = target.remote if target else known_remote(dj.list_jobs(), repo, pr, cont.get("branch"))
    try:
        remote = dj.dev_job_git.target_repo(dj.WORKSPACE / repo, expected)
    except dj.JobError as exc:
        raise ValueError(str(exc)) from None
    if not signed.matches_job_repo(job, remote):
        raise ValueError(STALE)
    job["target_repo"] = remote
    if target and not new_task:
        job.update(owner_continue=target.job["id"], source_trace_id=target.job["trace_id"])
    with job_queue.job_claim_lock():
        jobs = dj.list_jobs()
        # A recovery branch can acquire a PR or a repository between selection and admission.
        if branch and branch_pr(jobs, repo, branch) != pr:
            raise ValueError(STALE)
        if (known := known_remote(jobs, repo, pr, cont.get("branch"))) and known.lower() != remote.lower():
            raise ValueError(STALE)
        if not pr:
            if branch_target(jobs, repo, cont.get("branch"), new_task=new_task) != target:
                raise ValueError(STALE)
            return dj.queue_job(job, locked=True)
        if target is None:
            if pr_target(jobs, repo, pr, new_task=new_task):
                raise ValueError(STALE)
            return dj.queue_job(job, locked=True)
        current = resolve(jobs, target.job["id"], write=True)
        if target.job.get("review_only"):
            if pr_target(jobs, repo, pr, new_task=new_task) != current:
                raise ValueError(STALE)
        else:
            current.continuation(jobs, new_task=new_task)
            # Keep the selected root even if this job is cancelled before claim.
            job["loop_id"] = current.loop
        if (current.loop != target.loop or current.pr != target.pr or current.remote != target.remote
                or any(current.job.get(k) != target.job.get(k)
                       for k in ("repo", "trace_id", "task", "title", "branch", "continues", "keep_hold", "status",
                                 "review_only", "expected_head"))):
            raise ValueError(STALE)
        dj.queue_job(job, locked=True)


def status(target, jobs):
    from devjobs import dev_jobs as dj

    job = dj.with_control_status(target.job)
    seen, pr_state = target.observation()
    label = "Active" if target.active else "Latest"
    repo = job["repo"] + (f" #{target.pr}" if target.pr else " · no PR yet")
    history = sorted(target.history, key=lambda j: (j is target.job, j.get("finished", "")), reverse=True)
    last = next((j for j in history if cards.job_head(j)), job)
    head = cards.job_head(last)
    finished = cards.parse_time(last.get("finished"))
    # A running checkout and the bridge's last observation can each be ahead of the other.
    observed = seen.get("head") if target.active and last is target.job and head else None
    if seen.get("head") and (not head or (finished and seen.get("at", 0) >= finished.timestamp())):
        head = seen["head"]
    review = None
    for record in history:
        if record.get("facts_unverified"):
            break
        if review := cards.last_review(record):
            break
    stage, actor = cards.progress(job)
    if job["status"] == "queued":
        _, waits = dj.startable(jobs, leases.mem_available_mb())
        if wait := waits.get(job["id"]):
            actor = wait if wait.startswith("Blocked: ") else f"waiting for {wait}"
    if pr_state in ("merged", "closed"):
        repo += " · PR merged" if pr_state == "merged" else " · PR closed without merging"
        if not target.active and job.get("verdict") != "needs attention" and not job.get("facts_unverified"):
            actor = "no further steps"
    elif (job["status"] == "done" and job.get("verdict") == "approve" and review and head and review[1]
          and head != review[1] and not job.get("facts_unverified")):
        stage, actor = "earlier review approved", "owner requests review of the new head"
    lines = [f"Loop: {target.loop} · {label} job: {job['id']} · {repo}",
             f"Stage: {stage} · round {cards.round_label(job)} · Next: {actor}"]
    if target.active and (pending := cards.pending_control(job)):
        lines.append(pending)
    if job.get("facts_pending"):
        lines.append("Activity update pending")
    if not target.active and job.get("pending_push"):
        lines.append("Push unconfirmed. Check the PR and saved worktree.")
    words = "none recorded"
    if review:
        verdict, reviewed, local = review
        words = f"{verdict} at {cards.short_head(reviewed)}"
        if local:
            words += " (unpublished)"
        if head and reviewed and reviewed != head:
            words += " (older head)"
        elif observed and reviewed and reviewed != observed:
            words += " (different from observed PR head)"
    if observed and observed != head:
        lines.append(f"Worker head: {cards.short_head(head)} · Observed PR head: {cards.short_head(observed)}")
        lines.append(f"Last review: {words}")
    else:
        lines.append(f"Last known head: {cards.short_head(head)} · Last review: {words}")
    return "\n".join(lines)
