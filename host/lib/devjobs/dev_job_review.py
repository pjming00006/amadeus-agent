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

import agent_memory
import host_config
from devjobs import review_policy
from devjobs.dev_job_cards import MAX_ROUNDS
from devjobs.dev_job_pr import EARLIER, FINAL, REASK, add_followups, find_review, format_findings
from devjobs.job_queue import job_action
from tracing import tracing

# Where review_turn found the verdict -> the dev_job.verdict trace event's "source".
VERDICT_SOURCES = {FINAL: "final", EARLIER: "earlier", REASK: "reask"}


class ReviewSteps:
    """Needs from the Runner: job, gh, pr_number, branch, review_dir, review_session, phase, result,
    last_texts, gh_repo(), agent_turn(), note(), update(), load(), _git(), fail() (raises the Runner's JobError)."""

    def review_rules(self, base_ref):
        rules = self.load("review_rules", branch=self.branch, repo=self.gh_repo(), base_ref=base_ref)
        switches = host_config.instance_policy()
        if switches.memory(switches.load())["enabled"]:
            lookup = self.load("review_memory", memory_index=str(agent_memory.memory_dir() / "MEMORY.md"))
            rules += "\n" + lookup
        return rules

    def load_review_policy(self, base, changed_paths):
        """Read the base policy so a proposed edit cannot change its own review rules."""
        path = review_policy.POLICY_PATH
        if not self._git(self.review_dir, "ls-tree", base, "--", path):
            return None, ()
        source = self._git(self.review_dir, "show", f"{base}:{path}")
        if not review_policy.POLICY_BLOCK.search(source):
            return None, ()  # the base may still have only the prose policy
        try:
            policy = review_policy.ReviewPolicy(source)
        except (ValueError, KeyError, TypeError):
            self.fail("The review policy on the base branch is invalid.")
        if changed_paths is None:
            paths = self._git(self.review_dir, "diff", "--name-only", "--no-renames", "-z", f"{base}...HEAD")
            changed_paths = paths.split("\0")[:-1]
        return policy, policy.select(changed_paths)

    def review_turn(self, rnd, ask, *, base_ref=None, changed_paths=None):
        """One reviewer turn (resuming its session) and its verdict, posted on the PR. rnd: the review round, or
        "merge" (lib/devjobs/dev_job_sync.py). The verdict comes from the final message, else an earlier message of the
        same turn, else one re-ask in the same session (module docstring); the job log and the
        dev_job.verdict trace event say which. fail() (JobError) when even the re-ask has none."""
        where = "the merge review" if rnd == "merge" else f"round {rnd}"
        base_ref = base_ref or self.base_ref
        rules = self.review_rules(base_ref)
        base = self._git(self.review_dir, "rev-parse", base_ref)
        policy, selected = self.load_review_policy(base, changed_paths)
        task = self.job.get("task") or ""
        if policy:
            rules += policy.prompt(selected, task)
        commit = self._git(self.review_dir, "rev-parse", "HEAD")
        self.phase = ("review", (self.job.get("round") or 0) if rnd == "merge" else rnd)
        self.review_session, review = self.agent_turn(self.review_session, ask, self.review_dir, rules,
                                                      readonly=True)
        self.update(review_session=self.review_session)
        self.note(f"{'merge review' if rnd == 'merge' else f'review {rnd}'}:\n{review}")
        result, found = find_review(review, self.last_texts)
        if not found:
            self.note(f"No valid verdict block in {where}. Asking the reviewer once.")
            self.review_session, again = self.agent_turn(self.review_session, self.load("verdict"), self.review_dir,
                                                         rules, readonly=True)
            self.update(review_session=self.review_session)
            self.note(f"verdict re-ask:\n{again}")
            result, found = find_review(again, self.last_texts)
            found = found and REASK
        if found and policy:
            policy.apply(result, selected, task, self.note)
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
                rounds = 1 if self.job.get("review_only") else MAX_ROUNDS
                self.gh.comment(self.pr_number, format_review(rnd, result, rounds), commit_id=commit)
            except Exception as e:  # noqa: BLE001  (HTTP, transport or token refresh)
                tracing.write_action("dev_job", "dev_job.publish_review", "error", "github_error", **trace)
                where = "the merge review" if rnd == "merge" else f"review round {rnd}"
                self.fail(f"Could not publish {where} to GitHub (PR #{self.pr_number}). {str(e)[:300]}",
                          reason="review_publication")
            self.update(review_published=True)
            tracing.write_action("dev_job", "dev_job.publish_review", "ok", **trace)
        if rnd != "merge":
            self.followup_findings.clear()  # full reviews report all still-open follow-ups
        for finding in result["findings"]:
            if finding.get("severity") == "followup" and finding not in self.followup_findings:
                self.followup_findings.append(finding)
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
        return pr

    def publish_followups(self, pr=None):
        """Update the final PR description and return the number of follow-ups from this job."""
        findings = self.followup_findings
        sync = self.job.get("sync")
        if self.gh and self.pr_number and (findings or (self.result and self.job.get("continues") and not sync)):
            if pr is None:
                try:
                    pr = self.gh.get_pr(self.pr_number)
                except Exception as e:  # noqa: BLE001  (HTTP, transport or token refresh)
                    job_action(self.job, "update_pr_body", "error", "github_error", stage="followups", pr=self.pr_number)
                    self.note(f"couldn't read the PR description: {str(e)[:300]}")
                    return len(findings)
            # A review result belongs to the reviewed head and target.
            if (pr.get("state") == "open" and (pr.get("base") or {}).get("ref") == self.base
                    and (pr.get("head") or {}).get("sha") == self.job.get("review_commit")):
                body = pr.get("body") or ""
                updated = add_followups(body, findings, keep_existing=sync)
                if body != updated:
                    self.patch_pr_body(self.gh, self.pr_number, updated, stage="followups")
            else:
                job_action(self.job, "update_pr_body", "refused", "pr_changed", stage="followups", pr=self.pr_number)
        return len(findings)


def format_review(rnd, result, rounds=MAX_ROUNDS):
    """rnd: the review round, or "merge" for a review of a merge resolution (lib/devjobs/dev_job_sync.py); rounds: the
    job's most review rounds (1 for a review-only job)."""
    head = {"approve": "✅ Approve", "changes": "🔁 Changes requested"}.get(result["verdict"], "❓ No verdict")
    where = "merge resolution" if rnd == "merge" else f"round {rnd}/{rounds}"
    return f"**Reviewer agent, {where}: {head}**\n\n" + format_findings(result)
