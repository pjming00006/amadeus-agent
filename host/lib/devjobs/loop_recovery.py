"""Persist one worker-attested step. Only a successful root take can resume execution."""

import time
from dataclasses import asdict

from devjobs import loop_controller, loop_facts
from devjobs.dev_job_cards import parse_time
from devjobs.dev_job_recovery import check_job_branch, merge_in_progress, uncommitted_paths
from devjobs.job_queue import apply_control, job_action, job_claim_lock, note_activity
from tracing import turn_record


class UnverifiedStep(Exception):
    """No further work or PR edits until the owner checks the interrupted step."""


def attest(job, stage):
    try:
        problem, refused = turn_record.job_boundary(job, stage)
    except (OSError, ValueError, TypeError):
        problem, refused = True, False
    if problem:
        job_action(job, "recovery", "refused" if refused else "error",
                   "boundary_refused" if refused else "root_unavailable", stage=stage)
    return not problem


def save(runner, stage, *, resume=False):
    """The live runner seals the exact input to the next transition before announcing progress."""
    from devjobs import dev_jobs

    job = runner.job
    state = runner.loop.refresh(job)
    step = state.step
    if stage in ("accepted", "settled") and state.kind != "development":
        step = loop_controller.Step(job["id"], "finish", job["round"], job["review_commit"])
    if stage in ("publication_pending", "published"):
        report = job["review_reports"][-1]
        action = "merge_review" if report["round"] == "merge" else "review"
        step = loop_controller.Step(job["id"], action, job["round"], report["head"])
    job["loop_state"] = {"state": asdict(state), "step": asdict(step), "stage": stage}
    if resume:
        job["loop_state"].update(summary=runner.summary, check=runner.check_line, result=runner.result,
                                 followups=runner.followup_findings, first=runner.first_review_commit,
                                 unread=runner.unread_patches, comment=runner.last_comment)
    ok = attest(job, "arm" if resume else "record")
    dev_jobs.save_job(job)
    if resume and not ok:
        raise UnverifiedStep("Could not save the next job step. Check the saved worktree and PR before continuing.")


def take(job):
    """Live dispatch and restart consume the same one-use permission."""
    with job_claim_lock():
        if not attest(job, "take"):
            raise UnverifiedStep("Could not verify the next job step. Check the saved worktree and PR before continuing.")


def restore(runner):
    """Called only after take. Never recreate a checkout or run a model to find out what happened."""
    from devjobs import dev_jobs as dj

    job = runner.job
    saved = job["loop_state"]
    runner.loop = state = loop_controller.State(**saved["state"])
    runner.last_comment = saved["comment"]
    runner.summary, runner.check_line, runner.result = saved["summary"], saved["check"], saved["result"]
    runner.followup_findings, runner.first_review_commit = saved["followups"], saved["first"]
    runner.unread_patches = saved["unread"]
    runner.pending_review = len(job.get("review_reports", [])) > job.get("progress_reviews", 0)
    runner.deadline = time.monotonic() + parse_time(job["started"]).timestamp() + runner.timeout_minutes * 60 - time.time()
    if saved["stage"] == "published":
        # Poll for an immediate or step stop without applying a replacement before counting this review.
        apply_control(job, stop_only=True)
    else:
        runner.check_cancel()
    runner.loop = state.refresh(job)
    if runner.deadline <= time.monotonic():
        return "deadline"
    repo = runner.repo_dir = dj.WORKSPACE / job["repo"]
    root = dj.WORKTREES / job["id"]
    dev = runner.dev_dir = root / "dev"
    runner.review_dir = root / "review"
    runner.base, runner.branch, runner.pr_number = job["base"], state.branch, state.pr
    runner.base_ref = f"origin/{runner.base}"
    check_job_branch(state.branch, runner.base)
    name = dj.github_repo(repo)
    head = saved["step"]["head"]
    if saved["stage"] == "published" and state.kind == "development" and saved["step"] != asdict(state.step):
        return "unexpected_review"
    if (not state.pr or name != job["github_repo"] or dj.default_branch(repo) != runner.base
            or dj.git(dev, "rev-parse", "--path-format=absolute", "--git-common-dir")
            != dj.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            or dj.git(dev, "symbolic-ref", "--short", "HEAD") != state.branch
            or dj.git(dev, "rev-parse", "HEAD") != head or dj.github_repo(dev) != name
            or merge_in_progress(dev) or uncommitted_paths(dev)):
        return "checkout_changed"
    auth = dj.GitHubAuth(name, runner.note)
    if not auth.mode:
        return "no_identity"
    runner.gh = dj.GitHub(auth, name)
    pr = runner.recovered_pr = runner.verify_pr("recover")
    tip = pr.get("head") or {}
    if (pr.get("number") != state.pr or tip.get("ref") != state.branch or tip.get("sha") != head
            or (tip.get("repo") or {}).get("full_name", "").lower() != name.lower()):
        return "pr_changed"
    if (saved["stage"] in ("reviewed", "accepted") and runner.loop.action == "fix"
            and not turn_record.review_evidence(job, record=False, trace_id=job["trace_id"])):
        return "review_unverified"
    runner.dev_rules = dj.load_rules(dj.DEV_RULES_FILE, branch=state.branch, repo=name)
    if runner.loop.kind == "development" and runner.loop.action == "review" and runner.loop.step.round > runner.loop.limit:
        return "round_limit"
    if saved["stage"] == "continued" and state.action == "fix":
        prior = runner.open_review()
        if not prior or prior["open_findings"] != runner.result["findings"]:
            return "review_unverified"
    if runner.deadline <= time.monotonic():
        return "deadline"
    if job.get("run_profile_id"):
        runner.resume_profile = job["run_profile_id"]
    job_action(job, "recovery", "ok", "resumed")
    return None


def write_reports(job, *, repair):
    """A report error must not prevent dispatch or the independent finish write."""
    try:
        if loop_facts.report_facts(job, repair=repair):
            return True
    except Exception:  # noqa: BLE001 (the fact writer is best effort)
        job_action(job, "recovery", "error", "writer_error")
    job["retry_facts"] = True
    return False


def terminal_facts(job, *, repair=False):
    """A failed note leaves the marker in the terminal save. Never repeat an owner delivery here."""
    from devjobs import dev_jobs as dj

    try:
        ok = write_reports(job, repair=repair or job.get("retry_facts"))
        if job["status"] in ("done", "failed"):
            ok &= note_activity(job, job["status"])
        if ok:
            with job_claim_lock():
                current = dj.load_job(job["id"])
                if current.get("finished") == job["finished"] and current.get("facts_pending"):
                    current.pop("facts_pending")
                    current.pop("retry_facts", None)
                    dj.save_job(current)
                    job.pop("facts_pending", None)
                    job.pop("retry_facts", None)
        if repair or not ok:
            job_action(job, "recovery", "ok" if ok else "error", "facts_repaired" if ok else "writer_error")
    except Exception:  # noqa: BLE001 (no writer can fail the job)
        job_action(job, "recovery", "error", "writer_error")


def pending(job):
    return job.get("facts_pending") is True and job.get("status") in ("done", "failed", "cancelled")


def repair(jobs):
    for job in jobs:
        if pending(job) and attest(job, "verify"):
            terminal_facts(job, repair=True)
