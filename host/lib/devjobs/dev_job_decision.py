"""Owner decisions on finished dev jobs.

New jobs can stop early after round 2. The last allowed review of a new job or
continuation can leave a final decision. A done job keeps the review history and
its PR's lease for four hours. The scheduler checks signed submissions and
expires holds before claiming queued work. Expiry leaves the choice open.
"""

import json
import time

from devjobs import dev_job_leases as leases
from devjobs.dev_job_pr import FOLLOWUPS_SECTION, add_followups, blocking_findings, finding_location
from devjobs.job_queue import job_action, job_claim_lock
from tracing import tracing, turn_record

DECISION_TIMEOUT = 4 * 3600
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


def choice_text(kind):
    first, second, last = CHOICES[kind]
    return f"{first}, {second} or {last}"


def decision_kind(job, rnd, rounds):
    if job.get("sync") or job.get("review_only"):
        return None
    if rnd == rounds:
        return "final"
    if rnd == 2 and not job.get("continues"):
        return "early"
    return None


def pending(job):
    d = job.get("decision")
    return (job.get("status") == "done" and job.get("verdict") == NEEDS_DECISION and isinstance(d, dict)
            and d.get("kind") in CHOICES and d.get("state") in ("waiting", "timeout"))


def deadline(job):
    from devjobs.dev_job_cards import parse_time

    d = job.get("decision") or {}
    since = parse_time(d.get("since"))
    if pending(job) and d["state"] == "waiting" and since:
        return since.timestamp() + DECISION_TIMEOUT
    return None


def newer_continuation(job, jobs):
    """An explicit child or another continuation of this PR queued after this job."""
    created = job.get("created", "")
    for other in reversed(jobs):
        if other["id"] in (job["id"], job.get("continuation_of")):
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
        if d and d.get("state") not in ("waiting", "timeout"):
            return "already_decided", f"job {job['id']} already has a decision"
        return "not_waiting", f"job {job['id']} isn't waiting for a decision"
    kind = job["decision"]["kind"]
    if choice not in CHOICES[kind]:
        return "wrong_choice", f"job {job['id']} needs a {kind} choice ({choice_text(kind)})"
    from devjobs import dev_job_gates as gates
    if gates.pr_status(gates.load(), gates.pr_key(job)) in ("merged", "closed"):
        return "pr_closed", f"job {job['id']}'s PR is closed"
    return None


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


def accept(job):
    """Publish acceptance for the reviewed head. A retry can reuse an already posted comment."""
    dj = _dj()
    findings = job["decision_findings"]
    if number := job.get("pr_number"):
        repo_dir = dj.WORKSPACE / job["repo"]
        repo = dj.github_repo(repo_dir)
        auth = dj.GitHubAuth(repo, dj.log)
        if not auth.mode:
            raise ValueError("GitHub credentials are needed to accept this PR")
        gh = dj.GitHub(auth, repo)
        pr = gh.get_pr(number)
        if (pr.get("state") != "open" or (pr.get("base") or {}).get("ref") != job.get("base")
                or (pr.get("head") or {}).get("sha") != job.get("review_commit")):
            raise ValueError("the PR changed since the review. Review its latest commit")
        dj.git(repo_dir, "fetch", "--quiet", "origin")
        if dj.merge_conflicts(repo_dir, f"origin/{job['base']}", job["review_commit"]) != []:
            raise ValueError("the reviewed commit could not be verified to merge cleanly. Sync the PR first")
        body = pr.get("body") or ""
        updated = add_followups(body, findings, keep_existing=True)
        if updated != body:
            try:
                gh.update_pr_body(number, updated)
            except Exception:  # noqa: BLE001 (GitHub transport or auth error)
                job_action(job, "update_pr_body", "error", "github_error", stage="accept", pr=number)
                raise
            job_action(job, "update_pr_body", "ok", stage="accept", pr=number)
        comment = accepted_comment(job, job["decision"]["round"], findings)
        try:
            if not gh.has_review(number, comment):
                gh.comment(number, comment, commit_id=job["review_commit"])
        except Exception:  # noqa: BLE001 (GitHub transport or auth error)
            job_action(job, "comment", "error", "github_error", stage="accept", pr=number)
            raise
        job_action(job, "comment", "ok", stage="accept", pr=number)
        job["followups"] = sum(line.startswith("- ") for line in updated.partition(FOLLOWUPS_SECTION)[2].splitlines())
    else:
        job["followups"] = (job.get("followups") or 0) + len(findings)
    job["verdict"] = ACCEPTED


def queue_more(job, rounds):
    dj = _dj()
    target = {"branch": job["branch"]}
    if job.get("pr_number"):
        target["pr"] = job["pr_number"]
    child = dj.new_job(job["repo"], job["task"], job.get("title"), job.get("agent"), dj.job_account(job),
                       job.get("chat_id"), origin=job.get("origin"), continues=target,
                       scope=leases.lease_of(job), keep_hold=job.get("keep_hold"), max_rounds=rounds,
                       continuation_of=job["id"], decision_commit=job["review_commit"],
                       decision_round=job["decision"]["round"], initial_findings=job["decision_findings"],
                       **dj.route_fields(job))
    dj.queue_job(child, trace_id=job["trace_id"], locked=True)
    job_action(child, "queue", "ok", "owner_decision", origin_trace_id=job["trace_id"])
    return child["id"]


def expire(jobs, now=None):
    """Release due decision holds under the claim lock, including after the host wakes."""
    dj = _dj()
    now = time.time() if now is None else now
    for job in jobs:
        due = deadline(job)
        if due is None or due > now:
            continue
        expired = dict(job["decision"], state="timeout", files_released=True)
        try:
            dj.save_job(dict(job, decision=expired))
        except OSError as error:
            job_action(job, "decision", "error", "timeout_write_failed", round=expired["round"])
            dj.log(f"job {job['id']} decision expiry: {error!r}")
            continue
        job["decision"] = expired
        job_action(job, "decision", "ok", "timeout", round=expired["round"])
        yield job


def apply_submission(job_id):
    """Take one checked choice, then return (job, lines) for the worker to notify."""
    from devjobs.dev_job_cards import parse_time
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
        d = job.get("decision") or {}
        try:
            with path.open(encoding="utf-8") as file:
                stamp = json.loads(file.read(4096))
        except (OSError, ValueError):
            stamp = None
        since = parse_time(d.get("since"))
        choice = stamp.get("choice") if isinstance(stamp, dict) else None
        problem = choice_problem(job, jobs, choice)
        if not problem and since:
            out, why, refused = turn_record.check_decision({"job": job_id, "since": int(since.timestamp()),
                                                           "decision": stamp},
                                                          trace_id=tracing.valid_trace_id(job.get("trace_id")))
            if not out or out.get("job") != job_id or out.get("choice") != choice:
                problem = ("root_refused" if refused else "root_unavailable",
                           why or "root could not verify the decision")
        elif not problem:
            problem = ("invalid_record", "the decision record has no valid start time")
        if problem:
            path.unlink(missing_ok=True)
            job_action(job, "decision", "error" if problem[0] == "root_unavailable" else "refused", problem[0])
            return job, ("❌ Decision not taken", ("Reason", problem[1]))

        held = job in held_leases(jobs, load())
        child = None
        try:
            if choice in MORE_ROUNDS:
                child = queue_more(job, MORE_ROUNDS[choice])
                d["state"] = "continued"
                d["continuation_id"] = child
            elif choice == "accept":
                accept(job)
                d["state"] = ACCEPTED
            else:
                d.update(state="stopped", files_released=True)
                job["verdict"] = "changes"
            d.update(choice=choice, decided=dj.now_iso())
            dj.save_job(job)
        except Exception as error:  # noqa: BLE001  (filesystem, signing or GitHub)
            job_action(job, "decision", "error", "apply_failed", choice=choice)
            dj.log(f"job {job_id} decision: {error!r}")
            return job, ("❌ Decision not completed", ("Reason", str(error)[:300]),
                         "Show the job before trying again.")
        finally:
            path.unlink(missing_ok=True)
        job_action(job, "decision", "ok", choice, round=d["round"],
                   waited_ms=max(0, int((time.time() - since.timestamp()) * 1000)))
        if held and (choice == "accept" or d["state"] == "stopped"):
            job_action(job, "lease", "ok", "release", pr=job["pr_number"], trigger="owner")
        if child:
            return job, ("🛠 Continuation queued", ("Continuation", child), ("Review rounds", MORE_ROUNDS[choice]))
        if choice == "accept":
            return job, ("✅ Accepted with follow-ups", ("Link", job.get("pr_url")))
        return job, ("🚫 Files released", ("Link", job.get("pr_url")))
