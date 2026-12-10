"""The runner's publish and review steps."""

from chat.telegram_format import shorten
from devjobs.dev_job_cards import MAX_ROUNDS
from devjobs.dev_job_decision import ACCEPTED
from devjobs.dev_job_pr import blocking_findings, extract_pr_body, pr_body
from devjobs.dev_job_recovery import continued_comment, continued_review_prompt, merge_conflicts
from devjobs.job_queue import job_action


class JobSteps:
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

    def review_rounds(self, first, summary, last_comment=None):
        job, branch, base_ref, dev_dir, gh = self.job, self.branch, self.base_ref, self.dev_dir, self.gh
        cont = job.get("continues")
        verdict = None
        first_review_commit = None
        for rnd in range(first, MAX_ROUNDS + 1):
            self.update(round=rnd)
            # The fresh default branch: a sync turn first when the branch conflicts with it (lib/devjobs/dev_job_sync.py).
            sync = self.ensure_synced(rnd)
            self.review_checkout()
            if rnd == 1 and cont:
                ask = continued_review_prompt(job, branch, base_ref, self.pr_number, summary, last_comment, MAX_ROUNDS)
            elif rnd == 1:
                ask = (f"Task the change is for:\n{job['task']}\n\nReview round {rnd} of {MAX_ROUNDS}.\n\n"
                       f"PR description by the dev agent:\n{summary}")
            else:
                previous = job["review_commit"]
                ask = (f"Review round {rnd} of {MAX_ROUNDS}. Check the previous fixes and changed code with "
                       f"`git diff {previous} HEAD`. The task diff is `git diff {base_ref}...HEAD`.")
                if first_review_commit and first_review_commit != previous:
                    ask += f" Round 1 reviewed commit `{first_review_commit}`."
                ask += f" Dev agent says:\n{summary}"
            ask += (f"\n\n{self.merge_note(sync)}" if sync else "") + f"\n\nMerge check: {self.merge_check()}"
            if self.check_line:  # after a dev or fix turn of this job; a continuation's first round has none
                ask += f"\n\nThe runner's repo check after the last dev turn: {self.check_line}"
            result = self.review_turn(rnd, ask)  # JobError when there's no verdict, even after the re-ask
            if rnd == 1:
                first_review_commit = job["review_commit"]
            verdict = result["verdict"]
            self.update(verdict=verdict)
            if verdict == "approve":
                self.tell(f"review {rnd} approved", emoji="✅")
                break
            if rnd == MAX_ROUNDS:
                self.tell(f"review {rnd} has findings", f"Stopping after {MAX_ROUNDS} rounds.", emoji="⚠️")
                break
            if self.needs_decision(rnd):  # the owner decides scope vs completeness (lib/devjobs/dev_job_decision.py)
                choice = self.await_decision(rnd, result)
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
