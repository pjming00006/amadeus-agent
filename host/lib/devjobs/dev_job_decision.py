"""The owner's decision after review round 2 (lib/devjobs/dev_job_steps.py review_rounds).

Review loops don't cut scope on their own, so when review round DECISION_ROUND (2) of a new job still has
blocking findings, the job doesn't start fix round 2. It pauses for the owner instead:

- the job stays "running" with its lease, branch and worktrees, and job["decision"] = {"state": "waiting",
  "since", "round", "findings"} (compact lines, findings_lines()); cards show "needs decision". The job deadline
  stops while it waits. The wait frees a parallel slot (dev_job_leases.blocked) and keeps the lease.
- root keeps when the pause began, the reviewed commit and the PR (`sudo ra-turn pause job`, once per job): the
  24 h window runs on root's wall clock, so time while the host is off counts. The runner saves what a new worker
  needs in JOBS_DIR/<id>.pause (save_pause(): the round's review result, the last dev summary, follow-ups, carried
  diff pieces, the job time left). If root can't record the pause, the job still waits, but a worker restart fails it.
- one read-only decision turn explains the findings and the three choices (lib/devjobs/job_failures.py).
  The bridge tries the conversation that queued the job first, with the investigation route as a fallback.
- the owner answers in chat; the agent runs `agent-dev decide ID continue|accept|stop`. The CLI has root sign
  the decision (`sudo ra-turn sign decision`) and leaves it in JOBS_DIR/<id>.decision. The waiting job has root
  check it (`sudo ra-turn check decision`: this job, signed after the pause began, each one once;
  ra_common/signed.py). The scheduler defers queued jobs while a submitted continue is being checked.
  The worker saves a verified choice before deleting the file. A refusal clears the file and the job keeps waiting.
- continue: reclaim a slot before any queued job, then run fix round 2 and review round 3. While all slots are
  taken, the job stays cancellable in state "slot_wait" with its lease and its deadline paused. The decision
  timeout ends once the choice is taken. accept: the job ends "done", verdict ACCEPTED, the
  findings go into a PR comment and the PR's follow-ups, after the same final check an approval gets.
  stop, or no decision within TIMEOUT: the job ends "findings left", as after round 3.

Continuation jobs (agent-dev start --continue) and sync jobs never pause.

Worker restart (dev_job_worker.recover_jobs, before any queued job starts): a job in state "waiting" or "slot_wait"
has root check it again (`sudo ra-turn resume job`: its stamp, the fields root signed, its branch, that root saw
the pause, and that its reviewed commit and PR are the ones the runner gave root at the pause). Root's answer gives
the task text and the pause start; the agent-owned record and .pause file never stand in for those, and the
resumed round's verdict is always "changes" (load_pause refuses any other). The job then waits again in its own
thread with the same id, lease, branch, PR and round (Runner.resume): the worktree must be on the job branch at the
reviewed commit and the PR open with that head, or the job fails with the reason. No second decision turn: one
notice says it still waits. A "slot_wait" job's continue was used, so it waits for a new decision and the notice
asks again. A window that ended while the host was off ends
the job with findings left. A job in any other state, or one root refuses, fails as before.
Trace: dev_job.decision (pause, resume, slot_wait if needed, then the choice or "timeout", waited_ms, findings count;
error/refused root_unavailable/root_refused with stage pause when root didn't keep the pause), dev_job.decide (the
CLI).
"""

import json
import time

import host_config

from devjobs import dev_job_leases as leases
from devjobs.dev_job_pr import blocking_findings, finding_location
from devjobs.job_queue import job_action, job_claim_lock
from tracing import tracing, turn_record

DECISION_ROUND = 2
TIMEOUT = 24 * 3600
POLL = 10
CHOICES = ("continue", "accept", "stop")
ACCEPTED = "accepted"  # the job's verdict after "accept"
MAX_FINDINGS, LINE_CHARS = 20, 300


def _dj():
    from devjobs import dev_jobs  # lazily: dev_jobs imports this module
    return dev_jobs


def decision_path(job_id):
    return _dj().JOBS_DIR / f"{job_id}.decision"


def pause_path(job_id):
    return _dj().JOBS_DIR / f"{job_id}.pause"


def load_pause(job_id):
    """What save_pause() kept for a paused job, or None when it is missing or malformed."""
    try:
        saved = json.loads(pause_path(job_id).read_text())
    except (OSError, ValueError):
        return None
    result = saved.get("result") if isinstance(saved, dict) else None
    # A job pauses only after a "changes" verdict; the agent-owned file never turns it into another one.
    if (saved and saved.get("job") == job_id and saved.get("round") == DECISION_ROUND and isinstance(result, dict)
            and result.get("verdict") == "changes"
            and isinstance(result.get("findings"), list) and isinstance(saved.get("summary"), str)
            and isinstance(saved.get("followups"), list) and isinstance(saved.get("unread_patches"), list)
            and isinstance(saved.get("deadline_left"), (int, float))):
        return saved
    return None


def read_stamp(path):
    with path.open(encoding="utf-8") as file:
        return json.loads(file.read(4096))


def has_slot_priority(job):
    """A submitted continue can delay queued claims. Only root verification lets the job resume."""
    if leases.waiting_for_slot(job):
        return True
    if not leases.needs_decision(job):
        return False
    try:
        stamp = read_stamp(decision_path(job["id"]))
    except (OSError, ValueError):
        return False
    return isinstance(stamp, dict) and stamp.get("job") == job["id"] and stamp.get("choice") == "continue"


def finding_line(f):
    """One finding in one line: "major · normal · rule-id · file:line: issue"."""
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
    lines = [f"**Dev job {job['id']}: accepted with follow-ups**", "",
             f"The owner accepted this change after review round {rnd}. Open findings, left as follow-ups:", ""]
    lines += ["- " + " ".join(f"{finding_location(f)}: {f.get('issue', '')}".split()) for f in findings]
    return "\n".join(lines)


class DecisionSteps:
    def needs_decision(self, rnd):
        """True when this review round's blocking findings wait for the owner (module docstring)."""
        return rnd == DECISION_ROUND and not self.job.get("continues") and not self.job.get("sync")

    def await_decision(self, rnd, result):
        """Pause for the decision, then wait_decision(). -> "continue", "accept", "stop" or "timeout"."""
        from devjobs import job_failures
        job = self.job
        lines = findings_lines(result)
        path = decision_path(job["id"])
        kept = self.root_pause()
        since = kept if kept is not None else int(time.time())
        with job_claim_lock():
            path.unlink(missing_ok=True)  # only a decision made from now on counts
            self.update(decision={"state": "waiting", "since": _dj().now_iso(), "since_epoch": since, "round": rnd,
                                  "findings": lines})
        if kept is not None:
            self.save_pause(rnd, result)
        job_action(job, "decision", "ok", "pause", round=rnd, findings=len(blocking_findings(result)))
        self.tell(f"review {rnd} has findings", ("Findings", len(blocking_findings(result))),
                  "Waiting for your decision: continue, accept or stop. The agent explains the findings in chat.",
                  f"No decision in {TIMEOUT // 3600} h ends it with findings left.", emoji="⚠️")
        job_failures.report_decision(job, self.note)
        return self.wait_decision(rnd, since)

    def root_pause(self):
        """Root's start of the pause (module docstring), or None when root didn't keep it."""
        job = self.job
        out, problem, refused = turn_record.pause_job(job["id"], job.get("review_commit"), self.pr_number,
                                                      trace_id=tracing.valid_trace_id(job.get("trace_id")))
        since = out.get("since") if out and out.get("job") == job["id"] else None
        if type(since) is int:
            return since
        job_action(job, "decision", "refused" if refused else "error",
                   "root_refused" if refused else "root_unavailable", stage="pause")
        self.note(f"root didn't keep the pause ({problem or 'answered for another job'}); "
                  "a worker restart fails this job")
        return None

    def save_pause(self, rnd, result):
        """What a new worker needs to go on after a restart (load_pause, Runner.resume)."""
        saved = {"job": self.job["id"], "round": rnd, "result": result, "summary": self.summary or "",
                 "first_review_commit": self.first_review_commit, "followups": self.followup_findings,
                 "unread_patches": [[patch, list(files)] for patch, files in self.unread_patches],
                 "deadline_left": max(0, int(self.deadline - time.monotonic()))}
        try:
            host_config.write_json(pause_path(self.job["id"]), saved, unique_temp=True)
        except (OSError, TypeError, ValueError) as e:
            pause_path(self.job["id"]).unlink(missing_ok=True)
            job_action(self.job, "decision", "error", "state_write_failed", stage="pause")
            self.note(f"couldn't save the paused state ({e.__class__.__name__}); a worker restart fails this job")

    def restore_pause(self, saved):
        """Runner.resume: the in-memory state save_pause() kept."""
        self.summary, self.result = saved["summary"], saved["result"]
        self.first_review_commit = saved.get("first_review_commit")
        self.followup_findings = list(saved["followups"])
        self.unread_patches = [(patch, list(files)) for patch, files in saved["unread_patches"]]
        self.deadline = time.monotonic() + min(max(saved["deadline_left"], 0), _dj().JOB_TIMEOUT)

    def resume(self, since):
        """Wait again for the owner's decision after a worker restart (module docstring). since: root's start of the
        pause. -> (verdict, review) as Runner.run()."""
        dj, job = _dj(), self.job
        saved = load_pause(job["id"])
        if not saved or (job.get("decision") or {}).get("round") != saved["round"]:
            raise dj.JobError("the job's saved review from before the restart is missing or unreadable")
        repo_dir = dj.WORKSPACE / job["repo"]
        if not (repo_dir / ".git").exists():
            raise dj.JobError(f"no git repo at {repo_dir}")
        gh_repo = dj.github_repo(repo_dir)
        root = dj.WORKTREES / job["id"]
        self.repo_dir, self.dev_dir, self.review_dir = repo_dir, root / "dev", root / "review"
        self.base, self.branch, self.pr_number = job["base"], job["branch"], job.get("pr_number")
        self.base_ref = f"origin/{self.base}"
        auth = dj.GitHubAuth(gh_repo, self.note)
        self.gh = dj.GitHub(auth, gh_repo) if auth.mode else None
        self.dev_rules = dj.load_rules(dj.DEV_RULES_FILE, branch=self.branch, repo=gh_repo)
        self.restore_pause(saved)
        self.restore_route()
        self.check_paused_checkout()
        return self.review_rounds(saved["round"], self.summary, paused=(self.result, since))

    def check_paused_checkout(self):
        """Before a resumed job waits again: its worktree is on the job branch at the reviewed commit, and its PR is
        open on the same base with that head (verify_pr). Else the job fails with the reason."""
        dj, job = _dj(), self.job
        commit, problem = job.get("review_commit"), None
        if not self.dev_dir.is_dir():
            problem, reason = "The job's worktree is gone.", "worktree_missing"
        else:
            try:
                branch = dj.git(self.dev_dir, "symbolic-ref", "--short", "HEAD")
                head = dj.git(self.dev_dir, "rev-parse", "HEAD")
            except dj.JobError:
                branch = head = None
            if branch != self.branch:
                problem, reason = f"The job's worktree is no longer on {self.branch}.", "branch_changed"
            elif not commit or head != commit:
                problem, reason = "The job's worktree moved off the reviewed commit.", "head_changed"
        if problem:
            job_action(job, "decision", "refused", reason, stage="resume")
            self.fail(problem)
        if self.pr_number:
            if not self.gh:
                job_action(job, "decision", "refused", "no_github_identity", stage="resume")
                self.fail(f"PR #{self.pr_number} can't be checked without GitHub credentials.", reason="pr_lookup")
            self.verify_pr("resume")

    def resume_decision(self, rnd, since):
        """After a worker restart: wait again for the decision (module docstring). The record's state only says
        what to tell the owner: only a decision root checks moves the job on."""
        job = self.job
        was = (job.get("decision") or {}).get("state")
        with job_claim_lock():
            self.update(decision=dict(job["decision"], state="waiting"))
        job_action(job, "decision", "ok", "resume", round=rnd, was=was)
        left = since + TIMEOUT - time.time()
        if left > 0:
            hours = f"{left / 3600:.0f} h" if left >= 3600 else f"{max(left // 60, 1):.0f} min"
            if was == "slot_wait":
                self.tell("needs your decision again", "The job worker restarted before the job got a free slot.",
                          "Your continue was used up. Decide again: continue, accept or stop.",
                          f"No decision in {hours} ends it with findings left.", emoji="⚠️")
            else:
                self.tell("still waits for a decision", "The job worker restarted. The job kept its place.",
                          f"No decision in {hours} ends it with findings left.", emoji="⏳")
        return self.wait_decision(rnd, since)

    def wait_decision(self, rnd, since):
        """Wait for a checked decision, then a slot if continuing. since: when the pause began (epoch s, wall
        clock). -> "continue", "accept", "stop" or "timeout"."""
        job = self.job
        path = decision_path(job["id"])
        started = time.monotonic()
        choice = None
        try:
            while choice is None:
                picked = self.poll_decision(path, since)
                if picked == "continue":
                    self.await_slot(rnd)
                choice = picked
                if not choice:
                    time.sleep(POLL)
        finally:
            waited = time.monotonic() - started
            self.deadline += waited
            if choice is None:
                with job_claim_lock():
                    self.update(decision=dict(job["decision"], state="cancelled", decided=_dj().now_iso()))
                    path.unlink(missing_ok=True)
        job_action(job, "decision", "ok", choice, round=rnd, waited_ms=int(waited * 1000))
        self.note(f"decision after review {rnd}: {choice}")
        return choice

    def await_slot(self, rnd):
        """Reclaim a slot under the same locks as the worker's queued-job claim."""
        dj, job = _dj(), self.job
        first_wait = True
        while True:
            with leases.LOCK, job_claim_lock():
                self.check_cancel()
                running = dj.running_jobs(dj.list_jobs())
                if leases.slots_in_use(running) < leases.max_parallel():
                    self.update(decision=dict(job["decision"], state="continue"))
                    return
            if first_wait:
                job_action(job, "decision", "ok", "slot_wait", round=rnd)
                first_wait = False
            time.sleep(POLL)

    def poll_decision(self, path, since):
        """Read a submission or expire the pause under the same lock used to submit it."""
        job = self.job
        with job_claim_lock():
            self.check_cancel()
            try:
                stamp = read_stamp(path)
            except FileNotFoundError:
                if time.time() - since <= TIMEOUT:
                    return None
                self.update(decision=dict(job["decision"], state="timeout", decided=_dj().now_iso()))
                return "timeout"
            except (OSError, ValueError):
                stamp = None
        # Leave the submission visible to the scheduler while root checks it.
        out, problem, refused = turn_record.check_decision({"job": job["id"], "since": since, "decision": stamp},
                                                          trace_id=tracing.valid_trace_id(job.get("trace_id")))
        choice = out.get("choice") if not problem and out.get("job") == job["id"] else None
        with job_claim_lock():
            self.check_cancel()
            if choice in CHOICES:
                state = "slot_wait" if choice == "continue" else choice
                self.update(decision=dict(job["decision"], state=state, decided=_dj().now_iso()))
            path.unlink(missing_ok=True)
        if choice not in CHOICES:
            job_action(job, "decision", "refused" if refused else "error",
                       "root_refused" if refused else "root_unavailable")
            self.tell("decision not taken", ("Reason", (problem or "root answered for another job")[:300]),
                      "The job still waits. Run agent-dev decide again.", emoji="❌")
            return None
        return choice

    def accept_findings(self, rnd, result):
        """accept: the open findings become this PR's follow-ups (description and one comment)."""
        found = blocking_findings(result)
        for f in found:
            if f not in self.followup_findings:
                self.followup_findings.append(f)
        if self.pr_number:
            self.pr_comment(self.pr_number, accepted_comment(self.job, rnd, found), stage="accept")
