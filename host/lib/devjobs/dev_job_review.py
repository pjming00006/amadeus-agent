"""Dev jobs (lib/devjobs/dev_jobs.py): review turns and their verdict (a mixin of the Runner).

Every review, the round reviews and the merge-only one (lib/devjobs/dev_job_sync.py), goes through review_turn: the
reviewer's session is resumed with the prompt, and the verdict is the last valid ```json block of the turn's
final message, else of its earlier assistant messages (the provider_chat line's "texts", which the Runner asks
for with RA_REPLY_TEXTS=1 on read-only turns; lib/devjobs/dev_job_pr.py find_review). With none, the same session is
asked once for only the block (lib/prompts/review-verdict.md); none after that fails the job. The job log and a
dev_job.verdict action event (metadata only) say where it was found. Job 13h31h (2026-12-03) is why: the
reviewer wrote its block, then waited on a backgrounded `make validate`, and its final message had none, so
an approved job failed with "couldn't read the reviewer's verdict".

Full reviews also ask once for missing diff receipts. To approve, the latest usable verdict must
have receipts for every piece across the round's replies, including pieces missed in prior rounds.
"""

import time
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory

import agent_memory
import host_config
from devjobs import dev_job_git, loop_controller, loop_recovery, pr_overrides, review_policy
from devjobs.dev_job_cards import MAX_ROUNDS, review_rounds
from devjobs.dev_job_diff import write_piece, write_review_diff
from devjobs.dev_job_pr import (EARLIER, FINAL, REASK, add_followups, blocking_findings, find_review, finding_texts,
                                format_findings, set_aside_texts)
from devjobs.dev_job_sync import NeedsAttention
from devjobs.job_queue import apply_control, job_action
from tracing import tracing, turn_record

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
        """Run a review in the existing session and post its verdict."""
        where = "the merge review" if rnd == "merge" else f"round {rnd}"
        base_ref = base_ref or self.base_ref
        rules = self.review_rules(base_ref)
        base = self._git(self.review_dir, "rev-parse", base_ref)
        policy, selected = self.load_review_policy(base, changed_paths)
        task = self.job.get("task") or ""
        if policy:
            rules += policy.prompt(selected, task)
        overrides = self.owner_overrides()  # every round, manual, granted or merge-only: root's record as it is now
        commit = self._git(self.review_dir, "rev-parse", "HEAD")
        self.phase = ("review", (self.job.get("round") or 0) if rnd == "merge" else rnd)
        full = rnd != "merge"
        step = None
        if self.loop.kind == "development":
            if not full:
                self.loop = self.loop.synced(commit)
            step = loop_controller.Step(self.job["id"], "review" if full else "merge_review", self.phase[1], commit)
            # A sync can move the checkout after the last saved step. Record the new
            # head for status without arming another review on restart.
            saved = (self.job.get("loop_state") or {}).get("state") or {}
            if self.loop.head == commit and saved.get("head") != commit:
                loop_recovery.save(self, "reviewing")
        # A sibling of the checkout keeps git status clean and stays readable by the reviewing user.
        directory = TemporaryDirectory(prefix=f"review-{rnd}-", dir=self.review_dir.parent) if full else nullcontext()
        with directory as path:
            pieces = []
            if full:
                revision = f"{base}...{commit}" if rnd == 1 else f"{self.job['review_commit']}..{commit}"
                directory = Path(path)
                pieces, samples = write_review_diff(self.review_dir, revision, directory)
                carried = [write_piece(directory, number, patch, files)
                           for number, (patch, files) in enumerate(self.unread_patches, len(pieces) + 1)]
                ask += "\n\n" + self.load("review_diff", pieces=piece_list(pieces), carried=piece_list(carried),
                                          samples="\n".join(f"- {sample}" for sample in samples) or "None.")
                pieces.extend(carried)
            if overrides:  # last, after everything the PR's author wrote (review-rules.md)
                ask += "\n\n" + pr_overrides.render(overrides)
            result, found, missing = self.review_verdict(where, ask, rules, pieces)
            if full:
                self.unread_patches = [(piece.patch(), piece.files) for piece in missing]
        result.pop("receipts", None)
        if found and policy:
            policy.apply(result, selected, task, self.note)
        if found and overrides:
            review_policy.apply_overrides(result, overrides, self.note)
        coverage = {}
        incomplete = bool(found and missing and result["verdict"] == "approve")
        if full:
            coverage = {"pieces_read": len(pieces) - len(missing), "pieces_total": len(pieces)}
            result.update(coverage, unread_files=list(dict.fromkeys(file for piece in missing for file in piece.files)))
        if incomplete:
            result["verdict"] = "needs attention"
        reason = "no_verdict" if not found else "missing_receipts" if incomplete else None
        tracing.write_action("dev_job", "dev_job.verdict", "error" if reason else "ok", reason,
                             self.job.get("trace_id"), job_id=self.job.get("id"), round=str(rnd),
                             source=VERDICT_SOURCES.get(found),
                             verdict=result["verdict"] if found else None, **coverage)
        if not found:
            self.fail(f"couldn't read the reviewer's verdict in {where}")
        self.note(f"verdict {result['verdict']} ({where}), found in: {found}")
        pr = self.post_review(rnd, result, commit)
        if pr and self.job["loop_state"]["stage"] == "published":
            loop_recovery.take(self.job)
        return self.accept_review(step, rnd, result, commit, pr)

    def accept_review(self, step, rnd, result, commit, pr):
        if step:
            # Keep the review on the commit it read. A newer tip cannot spend this round or start a fix.
            live = ((pr or {}).get("head") or {}).get("sha")
            if live and live != commit:
                self.verify_pr("fix" if result["verdict"] == "changes" else "final", pr)
            try:
                self.loop = self.loop.complete(step, head=self._git(self.dev_dir, "rev-parse", "HEAD"),
                                               verdict=result["verdict"])
            except ValueError as error:
                self.fail(str(error), reason="pr_head_changed")
        # Publication preserves the report even when the controller rejects the checkout.
        # Only accepted development results can supply evidence for a later fix.
        if pr and not turn_record.review_evidence(self.job, record=True, trace_id=self.job["trace_id"]):
            self.note("Could not verify this review for a future continuation.")
        if result["verdict"] == "needs attention":
            raise NeedsAttention("The reviewer missed part of the diff.", unread_files=result["unread_files"])
        if rnd == "merge":
            self.check_cancel()
        return result

    def ask_reviewer(self, ask, rules, label):
        if self.job.get("expected_head"):
            self.verify_pr("review")
        self.review_session, reply = self.agent_turn(self.review_session, ask, self.review_dir, rules, readonly=True)
        self.update(review_session=self.review_session)
        self.note(f"{label}:\n{reply}")
        return find_review(reply, self.last_texts)

    def review_verdict(self, where, ask, rules, pieces):
        result, found = self.ask_reviewer(ask, rules, where)
        if not found:
            self.note(f"No valid verdict block in {where}. Asking the reviewer once.")
            result, found = self.ask_reviewer(self.load("verdict"), rules, "verdict re-ask")
            found = found and REASK
        receipts = set(result.get("receipts", ()))
        missing = missing_pieces(pieces, receipts)
        if found and missing:
            retry = self.load("review_receipts", pieces=piece_list(missing))
            revised, revised_found = self.ask_reviewer(retry, rules, "receipt re-ask")
            # If the retry has no verdict, keep the original findings and known coverage.
            if revised_found:
                result, found = revised, REASK
                receipts.update(revised.get("receipts", ()))
                missing = missing_pieces(missing, receipts)
        return result, found, missing

    def post_review(self, rnd, result, commit):
        """Keep the review for salvage and return the PR observed at publication, if any."""
        pr = None
        self.result = result
        # Keep every round in full: the activity log points at them (loop_content.report), so a delivery after
        # the next round still finds its own. A job's result reports the latest round and later merge reviews.
        reviews = list(self.job.get("review_reports") or [])
        review = {"round": rnd, "head": commit, "verdict": result["verdict"],
                  "findings": finding_texts(result["findings"])}
        if result.get("set_aside"):
            review["set_aside"] = set_aside_texts(result["set_aside"])
        # Verification or publication can fail after the reviewer has finished.
        self.job.update(review_published=False, review_commit=commit, open_findings=[],
                        review_reports=[*reviews, dict(review, unpublished=True)])
        loop_recovery.save(self, "publication_pending")
        self.pending_review = True
        if self.gh and self.pr_number:
            pr = self.verify_pr("publish")
            # A step stop includes publication of the current verdict. Only "now" interrupts it.
            apply_control(self.job, now_only=True)
            trace = {"trace_id": self.job.get("trace_id"), "job_id": self.job["id"], "round": str(rnd),
                     "pr": self.pr_number}
            try:
                rounds = review_rounds(self.job)
                self.gh.comment(self.pr_number, format_review(rnd, result, rounds), commit_id=commit)
            except Exception as e:  # noqa: BLE001  (HTTP, transport or token refresh)
                tracing.write_action("dev_job", "dev_job.publish_review", "error", "github_error", **trace)
                where = "the merge review" if rnd == "merge" else f"review round {rnd}"
                self.fail(f"Could not publish {where} to GitHub (PR #{self.pr_number}). {str(e)[:300]}",
                          reason="review_publication")
            self.job.update(review_published=True, review_reports=[*reviews, review], published_round=rnd,
                            github_repo=self.gh_repo(), open_findings=blocking_findings(result))
        if rnd != "merge":
            self.followup_findings.clear()  # full reviews report all still-open follow-ups
        for finding in result["findings"]:
            if finding.get("severity") == "followup" and finding not in self.followup_findings:
                self.followup_findings.append(finding)
        if pr:
            live = (pr.get("head") or {}).get("sha")
            stale = self.loop.kind == "development" and live and live != commit
            loop_recovery.save(self, "stale" if stale else "published", resume=not stale)
            tracing.write_action("dev_job", "dev_job.publish_review", "ok", **trace)
        return pr

    def matches_subscription(self, stage, pr):
        """Check the signed grant against GitHub and both worktrees, including after the reviewer returns."""
        job, head = self.job, pr.get("head") or {}
        repo, sha = job["expected_repo"].lower(), job["expected_head"]
        if (pr.get("number") != job["continues"]["pr"] or head.get("sha") != sha or head.get("ref") != self.branch
                or ((head.get("repo") or {}).get("full_name") or "").lower() != repo
                or (((pr.get("base") or {}).get("repo") or {}).get("full_name") or "").lower() != repo
                or self.gh.repo.lower() != repo or job.get("review_commit", sha) != sha):
            return False
        checkouts = (self.dev_dir,) if stage == "continue" else (self.dev_dir, self.review_dir)
        return all(dev_job_git.subscription_repo(path).lower() == repo and self._git(path, "rev-parse", "HEAD") == sha
                   for path in checkouts)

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
            elif self.job.get("expected_head") and not self.matches_subscription(stage, pr):
                reason = "pr_head_changed"
                message = f"PR #{number} or its checkout no longer matches the subscribed commit. Review stopped."
            elif stage in ("fix", "final") and pr.get("head", {}).get("sha") != self.job["review_commit"]:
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
        if self.job.get("expected_head"):
            return len(findings)  # A granted review can post its findings, never edit the PR description.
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


def missing_pieces(pieces, receipts):
    return [piece for piece in pieces if piece.receipt not in receipts]


def piece_list(pieces):
    return "\n".join(f"- {piece.label()}" for piece in pieces) or "None."


def format_review(rnd, result, rounds=MAX_ROUNDS):
    """rnd: the review round, or "merge" for a review of a merge resolution (lib/devjobs/dev_job_sync.py); rounds: the
    job's most review rounds (1 for a review-only job)."""
    head = {"approve": "✅ Approve", "changes": "🔁 Changes requested",
            "needs attention": "⚠️ Needs attention"}.get(result["verdict"], "❓ No verdict")
    unread = result.get("unread_files")
    where = "merge resolution" if rnd == "merge" else f"round {rnd}/{rounds}"
    lines = [f"**Reviewer agent, {where}: {head}**"]
    if "pieces_total" in result:
        lines.append(f"Diff pieces read: {result['pieces_read']} of {result['pieces_total']}")
    if unread:
        lines.append("Unread files\n" + "\n".join(f"- {path}" for path in unread))
    if lowered := result.get("blockers_lowered"):
        lines.append(f"{lowered} blocker{'s' if lowered != 1 else ''} lowered by owner overrides")
    lines.append(format_findings(result))
    return "\n\n".join(lines)
