"""The owner's decision after review round 2 (lib/devjobs/dev_job_steps.py review_rounds).

Review loops don't cut scope on their own, so when review round DECISION_ROUND (2) of a new job still has
blocking findings, the job doesn't start fix round 2. It pauses for the owner instead:

- the job stays "running" with its lease, branch and worktrees, and job["decision"] = {"state": "waiting",
  "since", "round", "findings"} (compact lines, findings_lines()); cards show "needs decision". The job deadline
  stops while it waits, and a waiting job doesn't count toward the parallel limit (dev_job_leases.blocked);
  its lease still does.
- the conversation that queued it gets one read-only decision turn (lib/devjobs/job_failures.py
  report_decision(): the failed-job investigation's routing and no-chains rule) that explains the findings
  and the three choices.
- the owner answers in chat; the agent runs `agent-dev decide ID continue|accept|stop`. The CLI has root sign
  the decision (`sudo ra-turn sign decision`, refused where `sign job` is: the decision turn itself, correspondent
  mail, a detached process) and leaves it in JOBS_DIR/<id>.decision. The waiting job reads it, deletes it and
  has root check it (`sudo ra-turn check decision`: this job, signed after the pause began, each one once;
  ra_common/signed.py). An unsigned or refused file is ignored and the job keeps waiting.
- continue: fix round 2, then review round 3 as before. accept: the job ends "done", verdict ACCEPTED, the
  findings go into a PR comment and the PR's follow-ups, after the same final check an approval gets.
  stop, or no decision within TIMEOUT: the job ends "findings left", as after round 3.

Continuation jobs (agent-dev start --continue) and sync jobs never pause. A worker restart while a job waits
fails it like any job mid-run (the wait lives in the worker's thread).
Trace: dev_job.decision (pause, then the choice or "timeout", waited_ms, findings count), dev_job.decide (the CLI).
"""

import json
import time

from devjobs.dev_job_pr import blocking_findings, finding_location
from devjobs.job_queue import job_action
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
        """Pause until the owner decides or TIMEOUT passes. -> "continue", "accept", "stop" or "timeout"."""
        from devjobs import job_failures
        job = self.job
        lines = findings_lines(result)
        started, since = time.monotonic(), int(time.time())
        self.update(decision={"state": "waiting", "since": _dj().now_iso(), "since_epoch": since, "round": rnd,
                              "findings": lines})
        job_action(job, "decision", "ok", "pause", round=rnd, findings=len(blocking_findings(result)))
        decision_path(job["id"]).unlink(missing_ok=True)  # only a decision made from now on counts
        self.tell(f"review {rnd} has findings", ("Findings", len(blocking_findings(result))),
                  "Waiting for your decision: continue, accept or stop. The agent explains the findings in chat.",
                  f"No decision in {TIMEOUT // 3600} h ends it with findings left.", emoji="⚠️")
        job_failures.report_decision(job, self.note)
        choice = None
        try:
            while choice is None:
                self.check_cancel()
                if time.monotonic() - started > TIMEOUT:
                    choice = "timeout"
                    break
                choice = self.read_decision(since)
                if choice is None:
                    time.sleep(POLL)
        finally:
            waited = time.monotonic() - started
            self.deadline += waited
            decision = dict(job.get("decision") or {}, state=choice or "cancelled", decided=_dj().now_iso())
            self.update(decision=decision)
        job_action(job, "decision", "ok", choice, round=rnd, waited_ms=int(waited * 1000))
        self.note(f"decision after review {rnd}: {choice}")
        return choice

    def read_decision(self, since):
        """The owner's choice when a decision file is there and root vouches for it, else None."""
        job, path = self.job, decision_path(self.job["id"])
        try:
            stamp = json.loads(path.read_text(encoding="utf-8")[:4096])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, UnicodeDecodeError):
            stamp = None
        path.unlink(missing_ok=True)
        out, problem, refused = turn_record.check_decision({"job": job["id"], "since": since, "decision": stamp},
                                                          trace_id=tracing.valid_trace_id(job.get("trace_id")))
        if problem or out.get("job") != job["id"] or out.get("choice") not in CHOICES:
            job_action(job, "decision", "refused" if refused else "error",
                       "root_refused" if refused else "root_unavailable")
            self.tell("decision not taken", ("Reason", (problem or "root answered for another job")[:300]),
                      "The job still waits. Run agent-dev decide again.", emoji="❌")
            return None
        return out["choice"]

    def accept_findings(self, rnd, result):
        """accept: the open findings become this PR's follow-ups (description and one comment)."""
        found = blocking_findings(result)
        for f in found:
            if f not in self.followup_findings:
                self.followup_findings.append(f)
        if self.pr_number:
            self.pr_comment(self.pr_number, accepted_comment(self.job, rnd, found), stage="accept")
