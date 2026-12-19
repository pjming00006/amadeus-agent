"""Owner decisions on finished dev jobs.

New jobs can stop early after round 2. The last allowed review of a new job or
continuation can leave a final decision. A done job keeps the review history and
its PR's lease for four hours. The scheduler checks signed submissions and
expires holds before claiming queued work. Expiry leaves the choice open.
"""

import hashlib
import json
import time

import host_config

from devjobs import dev_job_leases as leases
from devjobs.dev_job_git import JobError
from devjobs.dev_job_pr import FOLLOWUPS_SECTION, add_followups, blocking_findings, finding_location
from devjobs.job_queue import finish_job, job_action, job_claim_lock
from tracing import tracing, turn_record

DECISION_TIMEOUT = 4 * 3600
ACCEPT_RETRY = 60
NEEDS_DECISION = "needs_decision"
ACCEPTED = "accepted"
CHOICES = {"early": ("continue", "accept", "stop"), "final": ("more3", "more1", "release")}
MORE_ROUNDS = {"continue": 1, "more1": 1, "more3": 3}
MAX_FINDINGS, LINE_CHARS = 20, 300


def _dj():
    from devjobs import dev_jobs
    return dev_jobs


def decision_path(job_id):
    return _dj().JOBS_DIR / f"{job_id}.decision"


def review_snapshot(job):
    """All inputs to acceptance and continuation, kept separate from mutable decision state."""
    fields = ("id", "repo", "github_repo", "branch", "base", "pr_number", "pr_url", "compare_url",
              "review_commit", "decision_findings", "task", "title", "agent", "account", "chat_id", "origin",
              "trace_id", "lease", "scope", "keep_hold", "continues", "review_rounds", "followups")
    return {**{key: job.get(key) for key in fields}, **_dj().route_fields(job),
            "decision": {key: job["decision"][key] for key in ("kind", "round", "since", "findings", "history")}}


def attestation(snapshot):
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return {"job": snapshot["id"], "digest": digest}


def attest(job):
    from devjobs.dev_job_cards import parse_time

    req = attestation(review_snapshot(job))
    req["since"] = int(parse_time(job["decision"]["since"]).timestamp())
    return turn_record.attest_decision(req, trace_id=job["trace_id"])


def choice_text(kind):
    first, second, last = CHOICES[kind]
    return f"{first}, {second} or {last}"


def fix_turn_fields(job, session, rnd, stage, summary):
    """Keep a compact report for the decision digest along with the fix turn's session."""
    previous_job = rnd == 0 and stage not in ("dev_check", "sync_check")
    entry = {"round": job["decision_round"] if previous_job else rnd, "stage": stage,
             "summary": summary.strip()[:700], "previous_job": previous_job}
    return {"dev_sessions": [*(job.get("dev_sessions") or []), session],
            "fix_summaries": [*job.get("fix_summaries", []), entry]}


def decision_kind(job, rnd, rounds):
    if job.get("sync") or job.get("review_only"):
        return None
    if rnd == rounds:
        return "final"
    if rnd == 2 and not job.get("continues"):
        return "early"
    return None


def prepare_decision(runner, result, followups):
    """Attest the review point before the runner removes its worktrees."""
    from devjobs.dev_job_cards import review_rounds

    job = runner.job
    rnd = job["round"]
    kind = decision_kind(job, rnd, review_rounds(job))
    history = job["review_history"]
    data = {"state": "waiting", "kind": kind, "round": rnd, "since": _dj().now_iso(),
            "findings": history[-1]["findings"], "history": history}
    point = dict(job, decision=data, decision_findings=blocking_findings(result), github_repo=runner.gh_repo(),
                 followups=followups)
    if problem := attest(point):
        job_action(job, "decision", "error", "attestation_failed", kind=kind, round=rnd)
        raise JobError(f"Could not record the review point ({problem}).")
    return point


def finish_decision(runner, point, target):
    """Publish the waiting decision after the runner frees the branch."""
    from devjobs import job_failures

    job = runner.job
    data = point["decision"]
    found = point["decision_findings"]
    job.pop("review_history")
    finish_job(job, "done", "ok", NEEDS_DECISION, verdict=NEEDS_DECISION, followups=point["followups"],
               decision=data, decision_findings=found, github_repo=point["github_repo"])
    job_action(job, "decision", "ok", "waiting", kind=data["kind"], round=data["round"], findings=len(found))
    job_failures.report_decision(job, runner.note)
    runner.tell("waiting for decision", ("Findings", len(found)), ("Link", target),
                ("Choices", choice_text(data["kind"])),
                f"Files are released after {DECISION_TIMEOUT // 3600} h. You can still decide later.",
                emoji="⚠️", terminal=True)


def pending(job):
    d = job.get("decision")
    return (job.get("status") == "done" and job.get("verdict") == NEEDS_DECISION and isinstance(d, dict)
            and d.get("kind") in tuple(CHOICES) and d.get("state") in ("waiting", "timeout"))


def deadline(job):
    from devjobs.dev_job_cards import parse_time

    if not pending(job) or job["decision"]["state"] != "waiting":
        return None
    since = parse_time(job["decision"].get("since"))
    return since.timestamp() + DECISION_TIMEOUT if since else None


def newer_continuation(job, jobs):
    """A later continuation that replaces this decision. A subscription review only reports findings."""
    created = job.get("created", "")
    for other in reversed(jobs):
        if other.get("expected_head") or other["id"] in (job["id"], job.get("continuation_of")):
            continue
        if not other.get("continues") or other.get("sync") or not leases.same_pr(job, other):
            continue
        if other.get("continuation_of") == job["id"] or other.get("created", "") > created:
            return other
        if other.get("created") == created:
            # Creation times are stored to the second. Ready or running work on this
            # PR, or a later recorded lease decision, breaks a tie.
            if (other.get("status") in ("queued", "running")
                    or other.get("lease_decided_at", 0) > job.get("lease_decided_at", 0)):
                return other
    return None


def choice_problem(job, jobs, choice):
    """Check both at submission and when taking the signed choice."""
    newer = newer_continuation(job, jobs)
    if newer:
        return "newer_job", f"decide on the newer job {newer['id']}"
    if not pending(job):
        d = job.get("decision")
        if isinstance(d, dict) and d.get("state") not in ("waiting", "timeout"):
            return "already_decided", f"job {job['id']} already has a decision"
        return "not_waiting", f"job {job['id']} isn't waiting for a decision"
    kind = job["decision"]["kind"]
    if choice not in CHOICES[kind]:
        return "wrong_choice", f"job {job['id']} needs a {kind} choice ({choice_text(kind)})"
    from devjobs import dev_job_gates as gates
    if gates.pr_status(gates.load(), gates.pr_key(job)) in ("merged", "closed"):
        return "pr_closed", f"job {job['id']}'s PR is closed"
    return None


def live_pr_status(job):
    """Read the current PR state through the configured GitHub identity."""
    from devjobs.dev_job_gates import github_status, pr_key

    if not (key := pr_key(job)):
        return "no_pr"
    dj = _dj()
    try:
        repo = job.get("github_repo") or dj.github_repo(dj.WORKSPACE / key[0])
        auth = dj.GitHubAuth(repo, host_config.log)
        if auth.mode:
            return github_status(dj.GitHub(auth, repo).get_pr(key[1]))
    except Exception as e:  # noqa: BLE001 (a failed lookup must leave the choice unsubmitted)
        host_config.log(f"job {job['id']}: couldn't verify PR state ({type(e).__name__})")
    return None


def refresh_closed_pr(job_id, trace_id):
    """A tap on a PR cached as closed: ask GitHub and save the answer, so a reopened PR accepts the choice.
    -> the live state when it was read, else None."""
    from devjobs import dev_job_gates as gates

    dj = _dj()
    try:
        job = dj.load_job(job_id)
    except (FileNotFoundError, ValueError):
        return None
    key = gates.pr_key(job)
    if gates.pr_status(gates.load(), key) != "closed":
        return None
    status = live_pr_status(job)
    if status in ("open", "closed", "merged"):
        gates.record_pr_states(key[0], {key[1]: status}, time.time(), trace_id or job.get("trace_id"))
    return status


def submit(job_id, choice, *, trace_id=None, verify_pr=False):
    """Sign and queue the owner's choice. Return (outcome, reason, message)."""
    dj = _dj()
    job = None

    def result(outcome, reason, message=None):
        dj.job_action(job or {"id": job_id}, "decide", outcome, reason, choice=choice)
        return outcome, reason, message

    if not dj.ID_RE.fullmatch(job_id):
        return result("refused", "invalid_id", "not a job ID")

    def check():
        nonlocal job
        try:
            job = dj.load_job(job_id)
        except FileNotFoundError:
            return "not_found", "no such job"
        if problem := choice_problem(job, dj.list_jobs(), choice):
            return problem
        if decision_path(job_id).exists():
            return "already_submitted", f"a decision for job {job_id} is already pending"
        return None

    live = refresh_closed_pr(job_id, trace_id) if verify_pr else None
    if problem := check():
        return result("refused", *problem)
    if verify_pr:
        status = live or live_pr_status(job)
        if status in ("merged", "closed"):
            return result("refused", "pr_closed", f"job {job_id}'s PR is closed")
        if status is None:
            return result("error", "pr_unverified", "GitHub couldn't confirm the PR is open.")
    stamp, problem, refused = turn_record.sign("decision", {"job": job_id, "choice": choice},
                                               trace_id=trace_id or tracing.valid_trace_id(job.get("trace_id")))
    if problem:
        return result("refused" if refused else "error", "root_refused" if refused else "root_unavailable",
                      f"the decision wasn't recorded: root didn't sign it ({problem})")
    try:
        with job_claim_lock():
            if problem := check():  # the worker may have taken a decision while root was signing
                return result("refused", *problem)
            host_config.write_json(decision_path(job_id), stamp)
    except OSError:
        result("error", "write_failed")
        raise
    return result("ok", None)


def finding_line(f):
    """One finding per line, for the decision turn and job record."""
    trigger = "rare" if f.get("trigger") in ("rare", "owner_only_rare") else "normal"
    parts = [str(f.get("severity") or "?"), trigger] + ([str(f["rule"])] if f.get("rule") else [])
    text = " ".join(f"{finding_location(f)}: {f.get('issue', '')}".split())
    return (" · ".join(parts) + " · " + text)[:LINE_CHARS]


def findings_lines(result):
    found = blocking_findings(result)
    lines = [finding_line(f) for f in found[:MAX_FINDINGS]]
    if len(found) > MAX_FINDINGS:
        lines.append(f"… and {len(found) - MAX_FINDINGS} more (see the PR's review comment)")
    return lines


def accepted_comment(job, rnd, findings):
    lines = [f"**Dev job {job['id']} accepted with follow-ups**", "",
             f"The owner accepted this change after review round {rnd}. The open findings are follow-ups.", ""]
    lines += ["- " + " ".join(f"{finding_location(f)}: {f.get('issue', '')}".split()) for f in findings]
    return "\n".join(lines)


def publish_acceptance(runner, snapshot):
    """Publish the accepted findings after the branch passes the final check."""
    job, gh, number = runner.job, runner.gh, runner.pr_number
    findings = snapshot["decision_findings"]
    if not number:
        return (snapshot["followups"] or 0) + len(findings)
    pr = runner.verify_pr("final")
    body = pr.get("body") or ""
    updated = add_followups(body, findings, keep_existing=True)
    if updated != body and not runner.patch_pr_body(gh, number, updated, stage="accept"):
        raise OSError("Could not update the PR follow-ups")
    comment = accepted_comment(snapshot, snapshot["decision"]["round"], findings)
    try:
        if not gh.has_review(number, comment):
            gh.comment(number, comment, commit_id=job["review_commit"])
    except Exception:  # noqa: BLE001  (GitHub transport or auth error)
        job_action(job, "comment", "error", "github_error", stage="accept", pr=number)
        raise
    job_action(job, "comment", "ok", stage="accept", pr=number)
    return sum(line.startswith("- ") for line in updated.partition(FOLLOWUPS_SECTION)[2].splitlines())


def accept(snapshot, checked, tg=None, default_chat=None):
    """Reopen the attested target and run the shared final check, including on compare links."""
    dj = _dj()
    job = dict(snapshot)
    job["round"] = snapshot["decision"]["round"]
    runner = dj.Runner(job, tg, job.get("chat_id") or default_chat, default_chat, persist=False)
    previous = snapshot["review_commit"]
    # Keep working during a long sync or merge review. The decision itself has no active marker.
    try:
        dj.leases.mark_active(dj.JOBS_DIR, job["id"])
        branch = snapshot["branch"]
        expected = checked.get("head")
        target = {"branch": branch, "pr": snapshot["pr_number"]}
        pr = runner.prepare(target, expected_repo=snapshot["github_repo"])
        if pr:
            runner.record_pr(pr)
            runner.verify_pr("accept", pr)
        remote = runner._git(runner.dev_dir, "rev-parse", f"refs/remotes/origin/{branch}")
        head = runner._git(runner.dev_dir, "rev-parse", "HEAD")
        if (runner.base != snapshot["base"] or remote not in (previous, expected)
                or head not in (remote, expected) or (pr and pr["head"]["sha"] != remote)):
            raise dj.JobError("The reviewed branch or PR changed. Continue the PR to review its latest commit.")
        restore = head
        try:
            if runner.final_check(publish=False):
                head = runner._git(runner.dev_dir, "rev-parse", "HEAD")
                req = dict(attestation(snapshot), head=head)
                if problem := turn_record.attest_decision(req, trace_id=job["trace_id"]):
                    raise OSError(f"Could not record the checked merge ({problem})")
                restore = head
        finally:
            if runner._git(runner.dev_dir, "rev-parse", "HEAD") != restore:
                runner._git(runner.dev_dir, "reset", "--quiet", "--hard", restore)
        if head != remote:
            runner.push_branch(runner.dev_dir, branch, "accept", head=head)
        job["review_commit"] = head
        return publish_acceptance(runner, snapshot), head
    finally:
        try:
            if runner.repo_dir is not None:
                runner.cleanup()
            else:
                runner.logf.close()
        finally:
            dj.leases.unmark_active(dj.JOBS_DIR, job["id"])


def queue_more(job, rounds):
    dj = _dj()
    target = {"branch": job["branch"]}
    if job.get("pr_number"):
        target["pr"] = job["pr_number"]
    child = dj.new_job(job["repo"], job["task"], job.get("title"), job.get("agent"), dj.job_account(job),
                       job.get("chat_id"), origin=job.get("origin"), continues=target,
                       scope=leases.lease_of(job), keep_hold=job.get("keep_hold"), max_rounds=rounds,
                       continuation_of=job["id"], decision_commit=job["review_commit"], decision_repo=job["github_repo"],
                       decision_round=job["decision"]["round"], initial_findings=job["decision_findings"],
                       **dj.route_fields(job))
    dj.queue_job(child, trace_id=job["trace_id"], locked=True)
    job_action(child, "queue", "ok", "owner_decision", origin_trace_id=job["trace_id"])
    return child["id"]


def expire_one(job):
    expired = dict(job["decision"], state="timeout", files_released=True)
    _dj().save_job(dict(job, decision=expired))
    job["decision"] = expired
    job_action(job, "decision", "ok", "timeout", round=expired["round"])
    if job.get("pr_number"):
        job_action(job, "lease", "ok", "release", pr=job["pr_number"], trigger="decision_timeout")


def expire(jobs, now=None):
    """Release due decision holds under the claim lock, including after the host wakes."""
    now = time.time() if now is None else now
    for job in jobs:
        due = deadline(job)
        if due is None or due > now:
            continue
        try:
            expire_one(job)
        except OSError as error:
            job_action(job, "decision", "error", "timeout_write_failed", round=job["decision"]["round"])
            _dj().log(f"job {job['id']} decision expiry: {error!r}")
            continue
        yield job


def apply_submission(job_id, *, can_accept=True, dispatch_accept=None, tg=None, default_chat=None):
    """Check the submission before using the review record or touching the PR."""
    from devjobs.dev_job_gates import held_leases, load

    dj = _dj()
    path = decision_path(job_id)
    with job_claim_lock():
        if not path.exists():
            return None
        jobs = dj.list_jobs()
        job = next((j for j in jobs if j["id"] == job_id), None)
        if not job:
            path.unlink(missing_ok=True)
            job_action({"id": job_id}, "decision", "refused", "not_found")
            return None
        d = job["decision"] if isinstance(job.get("decision"), dict) else {}
        try:
            with path.open(encoding="utf-8") as file:
                stamp = json.loads(file.read(4096))
        except (OSError, ValueError):
            stamp = None
        choice = stamp.get("choice") if isinstance(stamp, dict) else None
        resuming = d.get("state") == "accepting" and choice == "accept"
        if resuming and (not can_accept or d.get("retry_at", 0) > time.time()):
            return None
        problem = None if resuming else choice_problem(job, jobs, choice)
        if not problem:
            try:
                snapshot = review_snapshot(job)
            except KeyError:
                problem = ("invalid_record", "the saved review point is incomplete")
            else:
                req = dict(attestation(snapshot), decision=stamp)
                out, why, refused = turn_record.check_decision(req, trace_id=tracing.valid_trace_id(job.get("trace_id")))
                if not out or out.get("job") != job_id or out.get("choice") != choice or type(out.get("iat")) is not int:
                    problem = ("root_refused" if refused else "root_unavailable",
                               why or "root could not verify the decision")
        if problem:
            if problem[0] != "root_unavailable":
                path.unlink(missing_ok=True)
            job_action(job, "decision", "error" if problem[0] == "root_unavailable" else "refused", problem[0])
            return job, ("❌ Decision not taken", ("Reason", problem[1]))

        due = deadline(job)
        late = due is not None and out["iat"] >= due
        if late:
            expire_one(job)
            d = job["decision"]
        held = job in held_leases(jobs, load())
        if choice == "accept":
            if not resuming:
                d.update(state="accepting", choice=choice, decided=dj.now_iso())
                dj.save_job(job)
            if not can_accept:
                return None
        else:
            try:
                if choice in MORE_ROUNDS:
                    child = queue_more(snapshot, MORE_ROUNDS[choice])
                    d.update(state="continued", continuation_id=child)
                    title = ("🛠 Continuation queued", ("Continuation", child), ("Review rounds", MORE_ROUNDS[choice]))
                else:
                    d.update(state="stopped", files_released=True)
                    job["verdict"] = "changes"
                    title = ("🚫 Files released", ("Link", job.get("pr_url")))
                if late and choice in MORE_ROUNDS:
                    title += ("The previous hold expired before this choice.",)
                d.update(choice=choice, decided=dj.now_iso())
                dj.save_job(job)
            except Exception as error:  # noqa: BLE001  (filesystem or signing)
                job_action(job, "decision", "error", "apply_failed", choice=choice)
                dj.log(f"job {job_id} decision: {error!r}")
                return job, ("❌ Decision not completed", ("Reason", str(error)[:300]))
            finally:
                path.unlink(missing_ok=True)
            return applied(job, held, title)

    # The final check can take agent turns and acquire lease or PR locks.
    def complete():
        return finish_acceptance(job, snapshot, out, held, path, tg, default_chat)

    return dispatch_accept(job, complete) if dispatch_accept else complete()


def applied(job, held, title):
    d = job["decision"]
    job_action(job, "decision", "ok", d["choice"], round=d["round"])
    if held and d["state"] in (ACCEPTED, "stopped"):
        job_action(job, "lease", "ok", "release", pr=job["pr_number"], trigger="owner")
    return job, title


def finish_acceptance(job, snapshot, checked, held, path, tg, default_chat):
    from devjobs.dev_job_sync import NeedsAttention

    dj = _dj()
    d = job["decision"]
    try:
        followups, head = checked.get("followups"), checked.get("head")
        if followups is None:
            followups, head = accept(snapshot, checked, tg, default_chat)
            req = dict(attestation(snapshot), head=head, followups=followups)
            if problem := turn_record.attest_decision(req, trace_id=job["trace_id"]):
                raise OSError(f"Could not record the completed acceptance ({problem})")
    except (dj.JobError, NeedsAttention, leases.PRHeld) as error:
        # A changed target or a failed merge review requires a new review. The choice stays taken.
        if getattr(error, "reason", None) != "pr_lookup":
            d["state"] = "accept_failed"
            job.update(verdict="needs attention", attention=str(error)[:300])
            dj.save_job(job)
            path.unlink(missing_ok=True)
            job_action(job, "decision", "error", "accept_needs_attention")
            return job, ("❌ Acceptance needs attention", ("Reason", job["attention"]))
        return retry_acceptance(job, error)
    except Exception as error:  # noqa: BLE001  (filesystem, signing or GitHub transport)
        return retry_acceptance(job, error)

    d.pop("retry_at", None)
    d["state"] = ACCEPTED
    job.update(verdict=ACCEPTED, followups=followups, accepted_head=head)
    dj.save_job(job)
    path.unlink(missing_ok=True)
    return applied(job, held, ("✅ Accepted with follow-ups", ("Link", job.get("pr_url") or job.get("compare_url"))))


def retry_acceptance(job, error):
    d = job["decision"]
    first = "retry_at" not in d
    d["retry_at"] = time.time() + ACCEPT_RETRY
    _dj().save_job(job)
    job_action(job, "decision", "error", "accept_retry")
    _dj().log(f"job {job['id']} acceptance: {error!r}")
    if first:
        return job, ("⏳ Acceptance will retry", ("Reason", str(error)[:300]))
    return None
