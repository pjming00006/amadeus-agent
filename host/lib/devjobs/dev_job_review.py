"""Dev jobs (lib/devjobs/dev_jobs.py): review turns and their verdict (a mixin of the Runner).

Every review, the round reviews and the merge-only one (lib/devjobs/dev_job_sync.py), goes through review_turn: the
reviewer's session is resumed with the prompt, and the verdict is the last valid ```json block of the turn's
final message, else of its earlier assistant messages (the provider_chat line's "texts", which the Runner asks
for with RA_REPLY_TEXTS=1 on read-only turns; lib/devjobs/dev_job_pr.py find_review). With none, the same session is
asked once for only the block (lib/prompts/review-verdict.md); none after that fails the job. The job log and a
dev_job.verdict action event (metadata only) say where it was found. Job 13h31h (2026-12-03) is why: the
reviewer wrote its block, then waited on a backgrounded `make validate`, and its final message had none, so
an approved job failed with "couldn't read the reviewer's verdict".
"""

import time

from devjobs.dev_job_cards import MAX_ROUNDS
from devjobs.dev_job_pr import EARLIER, FINAL, REASK, find_review, format_findings
from tracing import tracing

# Where review_turn found the verdict -> the dev_job.verdict trace event's "source".
VERDICT_SOURCES = {FINAL: "final", EARLIER: "earlier", REASK: "reask"}


class ReviewSteps:
    """Needs from the Runner: job, gh, pr_number, review_dir, review_rules, review_session, phase, result,
    last_texts, agent_turn(), note(), update(), load(), _git(), fail() (raises the Runner's JobError)."""

    def review_turn(self, rnd, ask, *, base_ref=None):
        """One reviewer turn (resuming its session) and its verdict, posted on the PR. rnd: the review round, or
        "merge" (lib/devjobs/dev_job_sync.py). The verdict comes from the final message, else an earlier message of the
        same turn, else one re-ask in the same session (module docstring); the job log and the
        dev_job.verdict trace event say which. fail() (JobError) when even the re-ask has none."""
        where = "the merge review" if rnd == "merge" else f"round {rnd}"
        rules = self.review_rules(base_ref or self.base_ref)
        commit = self._git(self.review_dir, "rev-parse", "HEAD")
        self.phase = ("review", (self.job.get("round") or 0) if rnd == "merge" else rnd)
        self.review_session, review = self.agent_turn(self.review_session, ask, self.review_dir, rules,
                                                      readonly=True)
        self.update(review_session=self.review_session)
        self.note(f"{'merge review' if rnd == 'merge' else f'review {rnd}'}:\n{review}")
        result, found = find_review(review, self.last_texts)
        if not found:
            self.note(f"no verdict block in {where}; asking the reviewer for it once")
            self.review_session, again = self.agent_turn(self.review_session, self.load("verdict"), self.review_dir,
                                                         rules, readonly=True)
            self.update(review_session=self.review_session)
            self.note(f"verdict re-ask:\n{again}")
            result, found = find_review(again, self.last_texts)
            found = found and REASK
        tracing.write_action("dev_job", "dev_job.verdict", "ok" if found else "error", None if found else "no_verdict",
                             self.job.get("trace_id"), job_id=self.job.get("id"), round=str(rnd),
                             source=VERDICT_SOURCES.get(found),
                             verdict=result["verdict"] if found else None)
        if not found:
            self.fail(f"couldn't read the reviewer's verdict in {where}")
        self.note(f"verdict {result['verdict']} ({where}), found in: {found}")
        return self.post_review(rnd, result, commit)

    def post_review(self, rnd, result, commit):
        """Keep a parsed review for salvage() and post it on the PR. -> the parsed review."""
        self.result = result
        self.update(review_published=False, review_commit=commit)
        if self.gh and self.pr_number:
            self.verify_pr("publish")
            trace = {"trace_id": self.job.get("trace_id"), "job_id": self.job["id"], "round": str(rnd),
                     "pr": self.pr_number}
            try:
                self.gh.comment(self.pr_number, format_review(rnd, result), commit_id=commit)
            except Exception as e:  # noqa: BLE001  (HTTP, transport or token refresh)
                tracing.write_action("dev_job", "dev_job.publish_review", "error", "github_error", **trace)
                where = "the merge review" if rnd == "merge" else f"review round {rnd}"
                self.fail(f"Could not publish {where} to GitHub (PR #{self.pr_number}). {str(e)[:300]}",
                          reason="review_publication")
            self.update(review_published=True)
            tracing.write_action("dev_job", "dev_job.publish_review", "ok", **trace)
        return result

    def verify_pr(self, stage, pr=None):
        """Check the PR's target on reuse and before publication, and also its head before the merge prompt."""
        from devjobs import dev_job_gates as gates

        number = self.pr_number
        observed = time.time()
        reason = None
        try:
            if pr is None:
                pr = self.gh.get_pr(number)
        except Exception as e:  # noqa: BLE001  (HTTP, transport or token refresh)
            reason = "pr_lookup"
            message = f"Could not verify PR #{number} on GitHub. {str(e)[:300]}"
        else:
            key = gates.pr_key(self.job)
            status = gates.github_status(pr)
            if key and (status == "merged" or (status == "open" and gates.pr_status(gates.load(), key) == "closed")):
                # Recover closure history before changing the gate to open or merged.
                # A PR lookup here only verifies whether the runner can still publish a review.
                from devjobs import pr_sync
                pr_sync.refresh_job_prs(key[0], self.gh, self.job["trace_id"], required={key})
            elif key and status == "closed":
                gates.record_pr_states(key[0], {number: status}, observed, self.job["trace_id"])
            if pr.get("state") != "open":
                reason = "pr_closed"
                message = f"PR #{number} closed during the job."
            elif (pr.get("base") or {}).get("ref") != self.base:
                reason = "pr_base_mismatch"
                message = f"PR #{number} must target {self.base}. Check the target branch before retrying."
            elif stage == "final" and pr.get("head", {}).get("sha") != self.job["review_commit"]:
                reason = "pr_head_changed"
                message = f"PR #{number} has a new head. Run a review of the latest commit."
        tracing.write_action("dev_job", "dev_job.verify_pr", "error" if reason else "ok", reason,
                             self.job.get("trace_id"), job_id=self.job["id"], pr=number, stage=stage)
        if reason:
            self.fail(message, reason=reason)


def format_review(rnd, result):
    """rnd: the review round, or "merge" for a review of a merge resolution (lib/devjobs/dev_job_sync.py)."""
    head = {"approve": "✅ Approve", "changes": "🔁 Changes requested"}.get(result["verdict"], "❓ No verdict")
    where = "merge resolution" if rnd == "merge" else f"round {rnd}/{MAX_ROUNDS}"
    return f"**Reviewer agent, {where}: {head}**\n\n" + format_findings(result)
