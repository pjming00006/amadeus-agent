"""Decisions for one live, root-checked job. No I/O, job replay or Feed input."""

from dataclasses import dataclass, replace

from devjobs.dev_job_cards import review_rounds
from devjobs.dev_job_leases import same_pr
from ra_common.signed import JOB_ID
from ra_common.user_settings import MAX_DEV_ROUNDS


def mode(job):
    return "review_only" if job.get("review_only") else "sync" if job.get("sync") else "development"


def lineage_key(job):
    """A pinned owner continuation identifies its PR even if checkout never started."""
    from devjobs.dev_job_gates import pr_key
    if not job.get("pr_number") and job.get("target_repo"):
        return pr_key(dict(job, pr_number=(job.get("continues") or {}).get("pr")))
    return pr_key(job)


def lineage(job, jobs):
    """Display reference only. A signed handoff can precede PR creation. An owner continuation
    needs a resolved PR. Never copy a budget, findings or instructions from a related record."""
    jid = job["id"]
    parent = job.get("continuation_of")
    key = lineage_key(job)
    if not job.get("continues") or (not parent and (mode(job) != "development" or not key)):
        return jid
    roots = set()
    for prior in jobs:
        if (prior["id"] == jid or not prior.get("finished") or mode(prior) != mode(job)
                or not isinstance(prior.get("continues", {}), dict)
                or not same_pr(job, prior)):
            continue
        if parent:
            if (prior["id"] != parent or prior.get("continuation_id") != jid
                    or not job.get("origin_trace_id") or job["origin_trace_id"] != prior.get("trace_id")):
                continue
        elif lineage_key(prior) != key:
            continue
        remote = job.get("github_repo") or job.get("target_repo")
        previous = prior.get("github_repo") or prior.get("target_repo")
        if previous and remote and previous.lower() != remote.lower():
            continue
        root = prior.get("loop_id", prior["id"])
        if isinstance(root, str) and JOB_ID(root):
            roots.add(root)
    return roots.pop() if len(roots) == 1 else jid


def control(job, request, *, stop_only=False):
    """Interpret a consumed root control. Counts replace the rounds after the last accepted review."""
    if request in ("stop", "now"):
        return "cancel", None
    if stop_only or request is None:
        return None, None
    if request == "after-round":
        return "stop_after_round", True
    if type(request) is not int or not 1 <= request <= MAX_DEV_ROUNDS or mode(job) != "development":
        raise ValueError("Invalid round change.")
    return "review_rounds", min(MAX_DEV_ROUNDS, job.get("completed_rounds", 0) + request)


@dataclass(frozen=True)
class Step:
    job_id: str
    action: str
    round: int
    head: str | None


@dataclass(frozen=True)
class State:
    loop_id: str
    active_job: str
    phase: str
    kind: str
    limit: int
    completed: int = 0
    stop_after_round: bool = False
    branch: str | None = None
    pr: int | None = None
    head: str | None = None
    reviewed_head: str | None = None
    verdict: str | None = None

    def refresh(self, job):
        """Only the live runner's record, including controls already taken from root."""
        return replace(self, loop_id=job.get("loop_id", self.active_job), branch=job.get("branch"),
                       pr=job.get("pr_number"), limit=review_rounds(job),
                       stop_after_round=bool(job.get("stop_after_round")))

    @property
    def action(self):
        if self.phase == "start":
            return self.kind if self.kind != "development" else "dev"
        if self.phase in ("continue", "resume"):
            return self.phase
        if self.phase in ("dev", "fix", "continued"):
            return "review"
        if self.phase == "open_findings":
            return "fix"
        if self.phase == "final_sync":
            return "merge_review"
        if self.phase == "review":
            if self.verdict == "approve":
                return "final_check"
            if not self.stop_after_round and self.completed < self.limit:
                return "fix"
        return "finish"

    @property
    def step(self):
        return Step(self.active_job, self.action, self.completed + (self.action == "review"), self.head)

    def synced(self, head):
        """A final sync needs a merge-only review. Earlier syncs stay in the full round."""
        phase = "final_sync" if self.action == "final_check" else self.phase
        return replace(self, phase=phase, head=head)

    def complete(self, step, *, head=None, verified_head=None, verdict=None):
        """Consume exactly the dispatched step. A fix may change only the PR body, keeping the SHA."""
        if step != self.step:
            raise ValueError("Unexpected job step.")
        if step.action in ("dev", "fix"):
            return replace(self, phase=step.action, head=head)
        if step.action in ("continue", "resume"):
            if step.action == "continue" and verified_head and verified_head == head:
                return replace(self, phase="open_findings", head=head, reviewed_head=head, verdict="changes")
            return replace(self, phase="continued", head=head)
        if step.action in ("review", "merge_review"):
            if not head or head != self.head:
                raise ValueError("Unexpected review result.")
            if step.action == "review" and verdict == "needs attention":
                # Missing receipts prevent approval and leave this round incomplete.
                return replace(self, phase="needs_attention", reviewed_head=head, verdict=verdict)
            if verdict not in ("approve", "changes"):
                raise ValueError("Unexpected review result.")
            phase = "checked" if step.action == "merge_review" else "review"
            return replace(self, phase=phase, completed=step.round, reviewed_head=head, verdict=verdict)
        if step.action == "final_check":
            return replace(self, phase="checked")
        raise ValueError("Unexpected job step.")

    def end(self, outcome, *, child=None):
        """Close this job. A waiting loop points to the queued child, which needs its own claim."""
        if outcome == "done" and self.kind == "development":
            if self.verdict == "approve":
                outcome = "approved"
            elif self.stop_after_round:
                outcome = "stopped"
            else:
                outcome = "exhausted"
        return replace(self, phase=outcome, active_job=child or self.active_job)

    @property
    def status(self):
        if self.phase in ("failed", "cancelled"):
            return self.phase
        if self.phase in ("done", "approved", "stopped", "exhausted", "waiting", "needs_attention"):
            return "done"
        return "running"

    def handoff_rounds(self, reviewing):
        if self.kind != "development":
            return None
        left = max(0, self.limit - self.completed)
        if self.stop_after_round:
            return 0 if reviewing else min(left, 1)
        return left


def start(job):
    kind = mode(job)
    phase = "start"
    if job.get("continues") and kind == "development":
        phase = "resume" if job.get("continuation_of") else "continue"
    return State(job["id"], job["id"], phase, kind, review_rounds(job),
                 completed=job.get("completed_rounds", 0)).refresh(job)
