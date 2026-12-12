"""The runner's publish and review steps.

Review only (job["review_only"], agent-dev --continue PR --review-only): begin_review_only instead of
begin_continuation. It needs the open PR (never opens one) and a local branch that isn't ahead of origin, runs the
repo check once on the branch tip (no fix turn), then review_only_round: exactly one review, posted on the PR. No
dev, fix or sync turn runs and nothing is pushed. A conflict with the fresh default branch, before or after the
review, ends the job "needs attention", never "ready to merge".
"""

from chat.telegram_format import shorten
from devjobs.dev_job_cards import followups_line, review_rounds
from devjobs.dev_job_decision import ACCEPTED
from devjobs.dev_job_pr import blocking_findings, extract_pr_body, format_findings, pr_body
from devjobs.dev_job_recovery import continued_comment, continued_review_prompt, merge_conflicts
from devjobs.dev_job_sync import NeedsAttention, files_line
from devjobs.job_queue import finish_job, job_action


class JobSteps:
    def finish_needs_attention(self, error):
        job = self.job
        followups = self.publish_followups()
        coverage = {"unread_files": error.unread_files} if error.unread_files else {}
        finish_job(job, "done", "error", "needs_attention", verdict="needs attention", attention=str(error),
                   conflicts=error.files, followups=followups, **coverage)
        if error.unread_files:
            files = ("Unread files", files_line(error.unread_files))
            next_step = "Run the review again."
        else:
            files = ("Conflicts", files_line(error.files) if error.files else None)
            next_step = "Not ready to merge: the branch must merge cleanly first."
        self.tell("needs attention", ("Reason", str(error)), files, ("Link", job.get("pr_url") or job.get("compare_url")),
                  followups_line(job), error.details, next_step, emoji="⚠️", terminal=True)

    def begin_continuation(self, pr):
        job, dev_dir, branch, gh, base = self.job, self.dev_dir, self.branch, self.gh, self.base
        last_comment = None
        created = False
        if pr is None:
            self.lease_check("push", resync=False)
            pr, created = self.continued_pr()
        if pr:
            self.record_pr(pr)
            self.verify_pr("continue", pr)
        if self._git(dev_dir, "rev-list", f"refs/remotes/origin/{branch}..HEAD"):
            if job.get("sync"):
                self.fail("The branch has unpublished commits. Continue the PR to review them.")
            if not pr:
                self.fail("Verifying the PR is required before publishing recovered commits.", reason="pr_lookup")
            if self.lease_check("push", resync=False):
                self.verify_pr("continue")
            self.push_branch(dev_dir, branch, "continue")
            self.note(f"pushed the commits local branch {branch} had that origin didn't")
        # Review the branch as it stands, after a sync turn if it conflicts with the default branch.
        if pr:
            summary = pr.get("body") or ""
            if not job.get("sync") and not created:
                last_comment = self.pr_last_comment(gh, self.pr_number)
                self.pr_comment(self.pr_number, continued_comment(job, base, merge_conflicts(dev_dir, self.base_ref)),
                                stage="continue")
        else:
            summary = ""
        self.summary = summary
        return self.begin_review(summary, last_comment)

    def begin_review_only(self, pr):
        """A review-only continuation (module docstring): checks, then review_only_round."""
        job, dev_dir, branch, gh = self.job, self.dev_dir, self.branch, self.gh
        pr = pr or self.review_only_pr()
        self.record_pr(pr)
        self.verify_pr("continue", pr)
        if self._git(dev_dir, "rev-list", f"refs/remotes/origin/{branch}..HEAD"):
            job_action(job, "push", "refused", "review_only", stage="continue")
            self.fail(f"Local branch {branch} has commits that aren't on origin, and --review-only never pushes. "
                      "Push them or remove them from the host's clone first.")
        # The lease check may defer the job behind a held PR (dev_jobs.defer_for_pr keeps review_only); no sync turn.
        conflicts = self.sync_conflicts()
        last_comment = self.pr_last_comment(gh, self.pr_number)
        self.pr_comment(self.pr_number, continued_comment(job, self.base, conflicts), stage="continue")
        self.review_only_check()  # the repo check once, for the reviewer (lib/devjobs/dev_job_sync.py)
        self.summary = pr.get("body") or ""
        self.tell("in review", ("Link", job.get("pr_url")), "Review only: one review, no fixes or pushes.")
        return self.review_only_round(self.summary, last_comment)

    def review_only_findings(self, target, followups_detail, result):
        """The final message of a review-only job whose review has findings: they're the PR author's to fix."""
        self.tell("review has findings", ("Review", "1 round, review only"),
                  ("Findings", len(blocking_findings(result))), ("Link", target), followups_detail,
                  "The review is on the PR. The PR's author pushes the fixes, then run the review again.",
                  format_findings(result, blocking_only=True)[:2500], emoji="⚠️", terminal=True)

    def review_only_round(self, summary, last_comment):
        """Exactly one review round, posted on the PR. -> (verdict, review). NeedsAttention when the branch
        conflicts with the fresh default branch after the review (it may have moved during it)."""
        job = self.job
        self.update(round=1)
        self.review_checkout()
        ask = continued_review_prompt(job, self.branch, self.pr_number, summary, last_comment, 1)
        ask += (f"\n\nMerge check: {self.merge_check()}"
                f"\n\nThe runner's repo check on the branch tip (no dev turn ran): {self.check_line}")
        result = self.review_turn(1, ask)
        verdict = result["verdict"]
        self.update(verdict=verdict)
        self.phase = None
        conflicts = self.refresh_conflicts()  # fetches: a default branch that moved during the review counts
        if conflicts:
            review = "approved" if verdict == "approve" else f"{len(blocking_findings(result))} blocking finding(s)"
            raise NeedsAttention(f"the branch conflicts with {self.base}", conflicts,
                                 f"Review (on the PR): {review}. The PR's author merges {self.base} into the "
                                 "branch" + ("" if verdict == "approve" else " and fixes the findings")
                                 + ", pushes, then the review runs again.")
        if verdict == "approve":
            self.tell("review 1 approved", emoji="✅")
        return verdict, result

    def publish_initial(self, summary):
        job, dev_dir, branch, gh = self.job, self.dev_dir, self.branch, self.gh
        self.lease_check("push")  # the changed files inside the lease, or wait (lib/devjobs/dev_job_leases.py)
        self.push_branch(dev_dir, branch, "initial", upstream=True)
        if gh:
            if extract_pr_body(summary) is None:
                self.note("dev reply lacks the PR body headings; wrapping it under ## What")
            try:
                pr = gh.open_pr(branch, self.base, job.get("title") or shorten(job["task"], 70), pr_body(summary, job))
            except Exception:  # noqa: BLE001  (HTTP, transport or token refresh)
                job_action(job, "open_pr", "error", "github_error")
                raise
            job_action(job, "open_pr", "ok", pr=pr["number"])
            self.record_pr(pr)
        else:
            job_action(job, "open_pr", "refused", "no_github_identity")
            self.update(compare_url=f"https://github.com/{self.gh_repo()}/compare/{self.base}...{branch}")
        return self.begin_review(summary, None)

    def begin_review(self, summary, last_comment):
        if self.job.get("sync"):
            return self.run_sync_job()
        self.tell("in review", ("Link", self.job.get("pr_url") or self.job.get("compare_url")))
        return self.review_rounds(1, summary, last_comment)

    def review_rounds(self, first, summary, last_comment=None, *, paused=None):
        """paused: (round `first`'s saved review, when its decision pause began) after a worker restart
        (Runner.resume): wait for the decision again instead of reviewing that round."""
        job, branch, base_ref, dev_dir, gh = self.job, self.branch, self.base_ref, self.dev_dir, self.gh
        cont = job.get("continues")
        verdict = None
        rounds = review_rounds(job)
        for rnd in range(first, rounds + 1):
            if paused and rnd == first:
                result, since = paused
                verdict = "changes"  # a job pauses only after findings; never the saved file's word (load_pause)
                choice = self.resume_decision(rnd, since)
            else:
                self.update(round=rnd)
                # The fresh default branch: a sync turn first when the branch conflicts with it (lib/devjobs/dev_job_sync.py).
                sync = self.ensure_synced(rnd)
                self.review_checkout()
                if rnd == 1 and cont:
                    ask = continued_review_prompt(job, branch, self.pr_number, summary, last_comment, rounds)
                elif rnd == 1:
                    ask = (f"Task the change is for:\n{job['task']}\n\nReview round {rnd} of {rounds}.\n\n"
                           f"PR description by the dev agent:\n{summary}")
                else:
                    previous = job["review_commit"]
                    ask = (f"Review round {rnd} of {rounds}. Check the previous fixes and code changed "
                           f"since commit `{previous}` in the diff pieces.")
                    if self.first_review_commit and self.first_review_commit != previous:
                        ask += f" Round 1 reviewed commit `{self.first_review_commit}`."
                    ask += f" Dev agent says:\n{summary}"
                ask += (f"\n\n{self.merge_note(sync)}" if sync else "") + f"\n\nMerge check: {self.merge_check()}"
                if self.check_line:  # after a dev or fix turn of this job; a continuation's first round has none
                    ask += f"\n\nThe runner's repo check after the last dev turn: {self.check_line}"
                result = self.review_turn(rnd, ask)  # JobError when there's no verdict, even after the re-ask
                if rnd == 1:
                    self.first_review_commit = job["review_commit"]
                verdict = result["verdict"]
                self.update(verdict=verdict)
                if verdict == "approve":
                    self.tell(f"review {rnd} approved", emoji="✅")
                    break
                if rnd == rounds:
                    self.tell(f"review {rnd} has findings", f"Stopping after {rounds} rounds.", emoji="⚠️")
                    break
                # The owner decides scope vs completeness (lib/devjobs/dev_job_decision.py).
                choice = self.await_decision(rnd, result) if self.needs_decision(rnd) else "continue"
            if choice == "accept":
                verdict = ACCEPTED
                self.update(verdict=verdict)
                self.accept_findings(rnd, result)
                break
            if choice != "continue":  # stop or timeout: findings left, as after the last round
                break
            self.tell(f"review {rnd} has findings", ("Findings", len(blocking_findings(result))), "The dev agent is fixing them.",
                      emoji="🔁")
            head = self._git(dev_dir, "rev-parse", "HEAD")
            # A fresh dev session per fix round (module docstring, step 5): the prompt carries everything.
            ask = self.fix_prompt(rnd, dev_dir, base_ref, branch, summary, result)
            self.phase = ("fix", rnd)
            fix_session, summary = self.agent_turn(None, ask, dev_dir, self.dev_rules)
            self.update(dev_sessions=(job.get("dev_sessions") or []) + [fix_session])
            self.note(f"dev fix {rnd}:\n{summary}")
            self.turn_check("fix", rnd, head)  # before the push, like after the dev turn
            self.publish_fix(dev_dir, branch, head, gh, self.pr_number, summary)
            self.summary = summary
        if verdict in ("approve", ACCEPTED):
            self.final_check()
        self.phase = None
        return verdict, result
