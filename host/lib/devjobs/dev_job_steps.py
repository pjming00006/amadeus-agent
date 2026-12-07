"""The runner's publish and review steps, with restart points for a parked PR wait."""

import time

from chat.telegram_format import shorten
from devjobs import dev_job_leases as leases
from devjobs import dev_job_worker
from devjobs.dev_job_cards import MAX_ROUNDS, parse_time
from devjobs.dev_job_pr import extract_pr_body, pr_body
from devjobs.dev_job_recovery import continued_comment, continued_review_prompt, merge_conflicts
from devjobs.job_queue import job_action


class JobSteps:
    """Save the next publish, review or sync step when a lease check parks the runner."""

    def begin_continuation(self, pr):
        job, dev_dir, branch, gh, base = self.job, self.dev_dir, self.branch, self.gh, self.base
        last_comment = None
        self.resume_step = ("continue",)
        created = False
        if pr is None:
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
        self.resume_step = ("initial", summary)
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
            self.resume_step = ("sync",)
            return self.run_sync_job()
        self.tell("in review", ("Link", self.job.get("pr_url") or self.job.get("compare_url")))
        return self.review_rounds(1, summary, last_comment)

    def review_rounds(self, first, summary, last_comment=None):
        job, branch, base_ref, dev_dir, gh = self.job, self.branch, self.base_ref, self.dev_dir, self.gh
        cont = job.get("continues")
        verdict = None
        for rnd in range(first, MAX_ROUNDS + 1):
            self.resume_step = ("review", rnd, summary, last_comment if rnd == 1 else None)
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
                ask = (f"Review round {rnd} of {MAX_ROUNDS}: the dev agent pushed fixes for your findings. "
                       f"Review the whole change again (git diff {base_ref}...HEAD). Dev agent says:\n{summary}")
            ask += (f"\n\n{self.merge_note(sync)}" if sync else "") + f"\n\nMerge check: {self.merge_check()}"
            result = self.review_turn(rnd, ask)  # JobError when there's no verdict, even after the re-ask
            verdict = result["verdict"]
            self.update(verdict=verdict)
            if verdict == "approve":
                self.tell(f"review {rnd} approved", emoji="✅")
                break
            if rnd == MAX_ROUNDS:
                self.tell(f"review {rnd} has findings", f"Stopping after {MAX_ROUNDS} rounds.", emoji="⚠️")
                break
            self.tell(f"review {rnd} has findings", ("Findings", len(result["findings"])), "The dev agent is fixing them.",
                      emoji="🔁")
            head = self._git(dev_dir, "rev-parse", "HEAD")
            # A fresh dev session per fix round (module docstring, step 5): the prompt carries everything.
            ask = self.fix_prompt(rnd, dev_dir, base_ref, branch, summary, result)
            self.phase = ("fix", rnd)
            fix_session, summary = self.agent_turn(None, ask, dev_dir, self.dev_rules)
            self.update(dev_sessions=(job.get("dev_sessions") or []) + [fix_session])
            self.note(f"dev fix {rnd}:\n{summary}")
            self.resume_step = ("fix", rnd, head, summary)
            self.publish_fix(dev_dir, branch, head, gh, self.pr_number, summary)
            self.summary = summary
        return self.complete_review(verdict, result)

    def complete_review(self, verdict, result):
        if verdict == "approve":
            self.resume_step = ("final", verdict, result)
            self.final_check()
        self.phase = None
        return verdict, result

    def park_if_needed(self, resync, remaining):
        waiting = self.job.get("waiting") or {}
        if not waiting.get("pr"):
            return
        checkpoint = dict(step=self.resume_step, phase=self.phase, summary=self.summary, result=self.result,
                          pending_sync=self.pending_sync, resync=resync or self.resyncing,
                          remaining=remaining,
                          head=self._git(self.dev_dir, "rev-parse", "HEAD"))
        saved = dict(self.job, checkpoint=checkpoint)
        problem = dev_job_worker.authorize_checkpoint("park", saved)
        if problem:
            self.fail(f"could not save the paused job: {problem}")
        self.update(checkpoint=checkpoint)
        raise leases.Parked()

    def resume(self, checkpoint):
        self.phase, self.summary, self.result = checkpoint["phase"], checkpoint["summary"], checkpoint["result"]
        self.review_session = self.job.get("review_session")
        self.pr_number = self.job.get("pr_number")
        self.pending_sync, self.resync_on_resume = checkpoint["pending_sync"], checkpoint["resync"]
        self.deadline = time.monotonic() + checkpoint["remaining"]
        step, *args = checkpoint["step"]
        self.resume_step = tuple(checkpoint["step"])
        waiting = self.job.pop("waiting")
        self.job.pop("checkpoint")
        self.update()
        since = parse_time(waiting.get("since"))
        self.lease_event("resume", holder=waiting["for"],
                         waited_ms=max(0, int((time.time() - since.timestamp()) * 1000)) if since else None)
        self.tell("resumed", emoji="▶️")
        self.check_cancel()
        if self.pr_number:
            self.verify_pr("resume")
        if step == "continue":
            cont = self.job["continues"]
            pr = self.gh.get_pr(cont["pr"]) if cont.get("pr") and self.gh else None
            if cont.get("pr") and not pr:
                self.fail(f"Could not verify PR #{cont['pr']} on GitHub.", reason="pr_lookup")
            if pr and (pr.get("head") or {}).get("ref") != self.branch:
                self.fail(f"PR #{cont['pr']} has a different branch.", reason="pr_head_changed")
            if pr:
                self.pr_number = pr["number"]
                self.verify_pr("resume", pr)
            return self.begin_continuation(pr)
        if step == "fix":
            rnd, head, summary = args
            self.publish_fix(self.dev_dir, self.branch, head, self.gh, self.pr_number, summary)
            self.summary = summary
            return self.review_rounds(rnd + 1, summary)
        stages = {"initial": self.publish_initial, "review": self.review_rounds, "sync": self.run_sync_job,
                  "sync_final": self.complete_sync_job, "final": self.complete_review}
        return stages[step](*args)
