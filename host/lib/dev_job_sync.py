"""Dev jobs stay mergeable with the default branch: the Runner's sync steps (a mixin of lib/dev_jobs.py's Runner).

Fresh base: every check fetches origin first and compares the branch with origin/<default> as it is now
(Runner.base_ref names that ref; the fetch moves it), never with the commit the job started from. The job
record keeps the base commit it last checked (job["base_sha"]).

Inside a job:
  - before every review round (ensure_synced) and before reporting done (final_check), the runner checks
    with `git merge-tree` whether the branch still merges cleanly;
  - if not, a sync turn: a fresh dev session with lib/dev-job-sync.md, the only turn of a job allowed to
    merge the default branch (lib/dev-job-rules.md): `git merge <base_ref>` as a merge commit (never a
    rebase or force-push), conflicts resolved keeping both sides' intent, the repo's check run, committed.
    The runner checks the result itself (the base is an ancestor of HEAD, nothing conflicts, no merge left
    half done) and pushes it; a reply that starts with "NEEDS DECISION:" stops the job for the owner;
  - the next review prompt names the merge commit to check (merge_note); reviewers diff against the fresh
    base and treat a remaining conflict as a blocker (lib/review-rules.md);
  - final_check: if the base moved again after the last review and the branch conflicts, one more sync
    turn plus a review of only the merge resolution (lib/review-merge.md). Still not clean, or findings on
    the merge: NeedsAttention. The job then ends "needs attention" with the conflicting files, never with
    "Merge, then /deploy".
  - agent-dev --continue on a conflicting branch: ensure_synced runs before its first review, so the sync
    turn comes first.

Sync jobs (job["sync"], queued by lib/pr_sync.py when the owner taps Sync on the conflicts card): continue
the PR's branch, then only the sync turn, a review of the merge resolution and final_check (run_sync_job);
no dev round, no full re-review, and the PR description stays as it is.
"""

import re
import time

from dev_job_pr import format_findings  # same directory
from dev_job_recovery import is_ancestor, merge_conflicts, merge_in_progress  # same directory

# A sync turn that leaves the decision to the owner starts its reply with this.
DECISION = re.compile(r"^\s*NEEDS DECISION:", re.IGNORECASE)
REPLY_CHARS = 3000  # of the sync turn's reply in the merge review prompt
FILES_SHOWN = 5  # conflicting files named in a Telegram line
FETCH_RETRY = 5  # s before the one retry of a failed fetch


class NeedsAttention(Exception):
    """The branch can't be made mergeable without the owner: reason, the conflicting files, details
    (the sync turn's questions or the merge review's findings)."""

    def __init__(self, reason, files=None, details=None):
        super().__init__(reason)
        self.files, self.details = list(files or []), details


def files_line(files, shown=FILES_SHOWN):
    """`6 files: a, b, c, d, e, …` for a Telegram line."""
    files = list(files or [])
    head = ", ".join(files[:shown]) + (", …" if len(files) > shown else "")
    return f"{len(files)} file{'s' if len(files) != 1 else ''}: {head}"


def bullets(files):
    return "\n".join(f"- {f}" for f in files) or "- (none listed)"


class SyncSteps:
    """Needs from the Runner: job, repo_dir, dev_dir, review_dir, base, base_ref, branch, dev_rules,
    review_rules, review_session, pr_number, _git(), note(), tell(), update(), agent_turn(), pr_comment(),
    review_checkout(), post_review(), load()."""

    def refresh_conflicts(self):
        """Fetch origin, then the files that conflict with the fresh base ([] when clean, or when this git
        can't tell: noted)."""
        try:
            self._git(self.repo_dir, "fetch", "--quiet", "origin")
        except Exception as e:  # noqa: BLE001  (e.g. lib/pr_sync.py fetching the same clone just now)
            self.note(f"fetch failed, trying once more: {str(e)[:200]}")
            time.sleep(FETCH_RETRY)
            self._git(self.repo_dir, "fetch", "--quiet", "origin")
        sha = self._git(self.repo_dir, "rev-parse", self.base_ref)
        if sha and sha != self.job.get("base_sha"):
            self.update(base_sha=sha)
        files = merge_conflicts(self.dev_dir, self.base_ref)
        if files is None:
            self.note("couldn't check for conflicts (git merge-tree --write-tree needs git >= 2.38)")
            return []
        return files

    def merge_check(self):
        """One line for a review prompt: does the branch merge cleanly into the fresh base right now."""
        files = merge_conflicts(self.dev_dir, self.base_ref)
        sha = (self.job.get("base_sha") or "")[:7]
        where = f"{self.base_ref}" + (f" ({sha})" if sha else "")
        if files is None:
            return f"unknown (this git can't check against {where})."
        if files:
            return f"the branch CONFLICTS with {where} in: {', '.join(files)}."
        return f"the branch merges cleanly into {where}."

    def ensure_synced(self, rnd):
        """Before review round `rnd`: a sync turn when the branch conflicts with the fresh base. -> the
        sync (sync_turn) or None."""
        conflicts = self.refresh_conflicts()
        return self.sync_turn(conflicts, rnd) if conflicts else None

    def sync_turn(self, conflicts, rnd):
        """A fresh dev session merges the fresh base in (module docstring). -> {"merge", "files", "reply"};
        NeedsAttention when it didn't leave a clean merge."""
        job = self.job
        before = self._git(self.dev_dir, "rev-parse", "HEAD")
        self.tell(f"merging {self.base}", ("Branch", self.branch), ("Conflicts", files_line(conflicts)),
                  f"{self.base} moved since the branch started; a dev session merges it in.")
        ask = self.load("sync", branch=self.branch, base=self.base, base_ref=self.base_ref, files=bullets(conflicts),
                        task=job["task"])
        self.phase = ("sync", rnd)
        session, reply = self.agent_turn(None, ask, self.dev_dir, self.dev_rules)
        self.update(dev_sessions=(job.get("dev_sessions") or []) + [session], syncs=(job.get("syncs") or 0) + 1)
        self.note(f"sync:\n{reply}")
        if merge_in_progress(self.dev_dir):
            self._git(self.dev_dir, "merge", "--abort", check=False)
            self.note("aborted the merge the sync turn left unfinished")
        failed = None
        if DECISION.match(reply or ""):
            failed = NeedsAttention(f"merging {self.base} needs your decision", conflicts, reply.strip()[:1500])
        elif not is_ancestor(self.dev_dir, self.base_ref, "HEAD"):
            failed = NeedsAttention(f"the sync turn didn't merge {self.base}", conflicts, (reply or "").strip()[:1500])
        else:
            left = merge_conflicts(self.dev_dir, self.base_ref)
            if left:
                failed = NeedsAttention(f"the branch still conflicts with {self.base} after the sync turn", left)
        if failed:
            # Whatever the turn committed stays off the PR (never pushed, and a later --continue mustn't push it).
            self._git(self.dev_dir, "reset", "--quiet", "--hard", before)
            raise failed
        merge = (self._git(self.dev_dir, "rev-list", "--merges", "--max-count=1", f"{before}..HEAD")
                 or self._git(self.dev_dir, "rev-parse", "HEAD"))
        self._git(self.dev_dir, "push", "--quiet", "origin", self.branch)
        self.pr_comment(self.pr_number, synced_comment(job, self.base, conflicts, merge))
        return {"merge": merge, "files": conflicts, "reply": reply or ""}

    def merge_note(self, sync):
        """The paragraph a review prompt gets after a sync turn."""
        m = sync["merge"]
        return (f"Before this round the runner merged {self.base_ref} into the branch (merge commit {m[:7]}) to "
                f"resolve conflicts in: {', '.join(sync['files'])}. Check that resolution too: `git show --cc {m}`, "
                f"`git diff {m}^1 {m}` and `git diff {m}^2 {m}`.")

    def merge_review(self, sync):
        """A review of only the merge resolution (lib/review-merge.md), resuming the reviewer's session
        when there is one. -> the parsed review."""
        self.review_checkout()
        head = self._git(self.dev_dir, "rev-parse", "HEAD")
        later = "" if head == sync["merge"] else f", followed by commits up to `{head[:7]}` (validate fixes)"
        reply = sync["reply"].strip()
        if len(reply) > REPLY_CHARS:
            reply = reply[:REPLY_CHARS].rstrip() + "\n… (cut)"
        ask = self.load("review_merge", base_ref=self.base_ref, base=self.base, branch=self.branch,
                        files=bullets(sync["files"]), merge=sync["merge"], later=later, check=self.merge_check(),
                        reply=reply or "(nothing)")
        self.phase = ("review", self.job.get("round") or 0)
        self.review_session, review = self.agent_turn(self.review_session, ask, self.review_dir, self.review_rules,
                                                      readonly=True)
        self.update(review_session=self.review_session)
        self.note(f"merge review:\n{review}")
        return self.post_review("merge", review)

    def final_check(self):
        """Before reporting done: the branch must still merge cleanly into the fresh base (module
        docstring). -> True when it had to sync again; NeedsAttention when it can't be made clean."""
        conflicts = self.refresh_conflicts()
        if not conflicts:
            return False
        self.note(f"final check: {self.base} moved; conflicts in {', '.join(conflicts)}")
        sync = self.sync_turn(conflicts, "final")
        result = self.merge_review(sync)
        if result["verdict"] != "approve":
            raise NeedsAttention("the reviewer has findings on the merge resolution", conflicts,
                                 format_findings(result)[:1500])
        left = self.refresh_conflicts()
        if left:
            raise NeedsAttention(f"{self.base} moved again during the sync", left)
        return True

    def run_sync_job(self):
        """A sync job (module docstring). -> ("approve", review) after a sync, ("clean", None) when the
        branch already merges cleanly."""
        self.update(round=1)
        conflicts = self.refresh_conflicts()
        if not conflicts:
            self.note(f"the branch already merges cleanly into {self.base_ref}; nothing to sync")
            return "clean", None
        sync = self.sync_turn(conflicts, 1)
        result = self.merge_review(sync)
        self.result = result
        self.update(verdict=result["verdict"])
        if result["verdict"] != "approve":
            raise NeedsAttention("the reviewer has findings on the merge resolution", conflicts,
                                 format_findings(result)[:1500])
        self.final_check()
        return "approve", result


def synced_comment(job, base, files, merge):
    """PR comment after a sync turn."""
    return "\n".join([f"**Dev job {job['id']} merged `{base}` into this branch**", "",
                      f"Merge commit {merge[:7]} resolves conflicts in: " + ", ".join(f"`{f}`" for f in files[:20])
                      + ". The reviewer checks the resolution next."])
