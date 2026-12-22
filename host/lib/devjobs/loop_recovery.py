"""Persist one worker-attested step. Only a successful root take can resume execution."""

import time
from dataclasses import asdict

from devjobs import loop_content, loop_controller, loop_facts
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
        return False if refused else None
    return True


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
    if stage == "settled":
        job["settled_at"] = dev_jobs.now_iso()
    if resume:
        job["loop_state"].update(summary=runner.summary, check=runner.check_line, result=runner.result,
                                 followups=runner.followup_findings, first=runner.first_review_commit,
                                 unread=runner.unread_patches, comment=runner.last_comment,
                                 binding=[runner.agent, runner.account],
                                 deadline=time.time() + (runner.deadline - time.monotonic()))
    ok = attest(job, "arm" if resume else "record")
    dev_jobs.save_job(job)
    if resume and not ok:
        raise UnverifiedStep("Could not save the next job step. Check the saved worktree and PR before continuing.")


def take(job):
    """Live dispatch and restart consume the same one-use permission."""
    with job_claim_lock():
        if not attest(job, "take"):
            raise UnverifiedStep("Could not verify the next job step. Check the saved worktree and PR before continuing.")


def matches_tip(pr, job, head):
    tip = pr.get("head") or {}
    return (pr.get("number") == job["pr_number"] and tip.get("ref") == job["branch"] and tip.get("sha") == head
            and (tip.get("repo") or {}).get("full_name", "").lower() == job["github_repo"].lower())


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
    runner.review_session = job.get("review_session")
    runner.pending_review = len(job.get("review_reports", [])) > job.get("progress_reviews", 0)
    # Completed lease waits extended this deadline. Time offline still counts.
    runner.deadline = time.monotonic() + (saved["deadline"] - time.time())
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
    if not matches_tip(pr, job, head):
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
        runner.agent, runner.account = saved["binding"]
    job_action(job, "recovery", "ok", "resumed")
    return None


def verify_reports(job):
    """Root may have attested publication just before the local save. Verify that exact
    transition on a copy. No execution permission or unverified report is carried forward."""
    verified = attest(job, "verify")
    if verified is not False:
        return verified
    candidate = job.copy()
    try:
        if pending := candidate.pop("pending_push", None):
            candidate["step_reports"] = list(job.get("step_reports", []))
            loop_content.add_step(candidate, pending["head"], **pending["step"])
        elif edit := candidate.pop("pending_edit", None):
            candidate["step_reports"] = list(job.get("step_reports", []))
            loop_content.add_step(candidate, **edit)
        elif job.get("review_reports"):
            *earlier, last = job["review_reports"]
            if last.get("unpublished"):
                published = last.copy()
                published.pop("unpublished")
                candidate.update(review_reports=[*earlier, published], review_published=True,
                                 published_round=published["round"])
            else:
                # A progress review is sealed before the worker reports it and starts a fix.
                candidate["progress_reviews"] = len(job["review_reports"])
        else:
            return False
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    verified = attest(candidate, "verify")
    if verified:
        job.clear()
        job.update(candidate)
        job_action(job, "recovery", "ok", "report_confirmed")
    return verified


def confirm_push(job, gh=None):
    """Resolve a lost push response from an authenticated intent. Never repeat the push or edit."""
    from devjobs import dev_jobs as dj

    pending = job.get("pending_push")
    if not pending:
        return
    try:
        if gh is None:
            name = job["github_repo"]
            auth = dj.GitHubAuth(name, dj.log)
            gh = dj.GitHub(auth, name) if auth.mode else None
        pr = gh.get_pr(job["pr_number"]) if gh else {}
        if (pr.get("base") or {}).get("ref") == pending["base"] and matches_tip(pr, job, pending["head"]):
            loop_content.add_step(job, pending["head"], **pending["step"])
            job.pop("pending_push")
            job_action(job, "recovery", "ok", "push_confirmed")
        else:
            job_action(job, "recovery", "refused", "push_unverified")
    except Exception:  # noqa: BLE001 (the interrupted run still needs attention)
        job_action(job, "recovery", "error", "push_lookup_failed")


def write_reports(job, *, repair):
    """A report error must not prevent dispatch or the independent finish write."""
    try:
        if loop_facts.report_facts(job, repair=repair):
            return True
    except Exception:  # noqa: BLE001 (the fact writer is best effort)
        job_action(job, "recovery", "error", "writer_error")
    job["retry_facts"] = True
    return False


UNVERIFIED_ACTION = ("The host could not confirm how this job ended. Check the saved worktree, the PR and its reviews "
                     "before starting a continuation.")
OUTCOME_FIELDS = ("status", "verdict", "finished", "attention", "error")


def flag_unverified(record):
    """Never show a claimed outcome root rejected. Keep the claim apart as evidence for the owner."""
    record["facts_unverified"] = True
    record["unverified_outcome"] = {k: record[k] for k in OUTCOME_FIELDS if k in record}
    record.pop("error", None)
    record.update(status="done", verdict="needs attention", attention=UNVERIFIED_ACTION)


def clear_pending(job, *, refused=False):
    """Retire the marker only for this snapshot. Keep any concurrent Retry fields."""
    from devjobs import dev_jobs as dj

    with job_claim_lock():
        current = dj.load_job(job["id"])
        if current.get("facts_pending") and turn_record.report_digest(current) == turn_record.report_digest(job):
            for record in (current, job):
                record.pop("facts_pending", None)
                record.pop("retry_facts", None)
                if refused:
                    flag_unverified(record)
            dj.save_job(current)


def terminal_facts(job, *, repair=False, closed=True):
    """A failed note leaves the marker in the terminal save. Never repeat an owner delivery here."""
    try:
        ok = write_reports(job, repair=repair or job.get("retry_facts")) and closed
        if job["status"] in ("done", "failed"):
            ok = note_activity(job, job["status"]) and ok
        if ok:
            clear_pending(job)
        if repair or not ok:
            job_action(job, "recovery", "ok" if ok else "error", "facts_repaired" if ok else "writer_error")
    except Exception:  # noqa: BLE001 (no writer can fail the job)
        job_action(job, "recovery", "error", "writer_error")


def pending(job):
    return job.get("facts_pending") is True and job.get("status") in ("done", "failed", "cancelled")


def repair(jobs):
    for job in jobs:
        if not pending(job):
            continue
        verified = attest(job, "repair")
        if verified:
            terminal_facts(job, repair=True)
        elif verified is False:
            # Root has no evidence for this outcome, e.g. a failure it never saw. Repair only the
            # root-confirmed running reports, never send a finish and show the job as needs attention.
            running = dict(job, status="running")
            reports = attest(running, "verify")
            if reports is None:
                continue
            if reports:
                if not write_reports(dict(running, status="failed"), repair=True):
                    continue
                job_action(job, "recovery", "ok", "reports_only")
            try:
                clear_pending(job, refused=True)
            except (OSError, ValueError, TypeError):
                job_action(job, "recovery", "error", "marker_error")
