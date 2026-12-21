"""agent-dev start --continue PR --review-only (host/bin/agent-dev; dev_job_steps.py begin_review_only).
Real git against a local bare "origin"; fake GitHub, Telegram and agent turns (test_dev_jobs_salvage.GitJobTest).

- one review round on the open PR, posted there; the repo check runs once before it and the reviewer gets the
  result (a failure gets no fix turn); no dev, fix or sync turn and no push, whatever the verdict
- approval keeps today's "Merge, then /deploy."; findings: the review is on the PR and its author pushes fixes
- a conflict with main (before the review, or main moving during it): reviewed and reported, "needs
  attention", never ready to merge
- no open PR, or local commits that aren't on origin: the job fails without a turn or a push
- the CLI refuses --review-only without --continue (refusal trace); a later plain --continue doesn't inherit it;
  agent-dev show says "review only"
- the flag survives deferral behind a held PR (and root's continuation check) and the owner's Retry
"""

import os
import shutil
import sys
import unittest
from unittest import mock

import support  # (sys.path, env scrub)
from support import FakeGitHub, notice_sender

support.stub_boto3()
from devjobs import dev_job_gates, dev_jobs, job_failures, pr_sync  # noqa: E402
from ra_common import Refused, signed  # noqa: E402
from tracing import turn_record  # noqa: E402
from test_dev_jobs_checks import review_reply  # noqa: E402
from test_dev_jobs_salvage import ContinueCliTest, GitJobTest  # noqa: E402
from test_dev_jobs_sessions import REVIEW_APPROVE, REVIEW_CHANGES  # noqa: E402
from test_dev_jobs_sync import MainMoves  # noqa: E402
from test_job_failures import JOB, RetryTest, failed_job  # noqa: E402

BRANCH = "agent/outside-work-xyz123"


@unittest.skipUnless(shutil.which("git"), "needs git")
class ReviewOnlyRepo(MainMoves, GitJobTest):
    """An outside author's PR #49 on BRANCH, which changes f.txt."""

    def setUp(self):
        super().setUp()
        self.sh(self.clone, "switch", "--quiet", "-c", BRANCH)
        (self.clone / "f.txt").write_text("branch version\n")
        self.sh(self.clone, "commit", "--quiet", "-am", "outside work")
        self.sh(self.clone, "push", "--quiet", "origin", BRANCH)
        self.sh(self.clone, "switch", "--quiet", "main")
        self.sh(self.clone, "branch", "--quiet", "-D", BRANCH)
        self.pr = {"number": 49, "state": "open", "html_url": "https://github.com/owner/repo/pull/49",
                   "head": {"ref": BRANCH, "repo": {"full_name": "owner/repo"}}, "base": {"ref": "main"},
                   "body": "## Why\nThe author's description."}
        FakeGitHub.prs = {49: self.pr}
        FakeGitHub.by_head = {BRANCH: self.pr}
        self.tip = self.sh(self.origin, "rev-parse", BRANCH)

    def review_only(self, **extra):
        return self.run_job(**{"continues": {"pr": 49}, "review_only": True, **extra})

    def assert_review_only(self, job, turns=1):
        """Only reviewer turns ran, and nothing reached origin."""
        self.assertEqual(len(self.calls), turns)
        self.assertTrue(all(env["RA_READONLY"] == "1" for _, env in self.calls))
        self.assertEqual(self.sh(self.origin, "rev-parse", BRANCH), self.tip)
        self.assertEqual(self.origin_log("main")[-1], "base")
        self.assertFalse([s for s in self.origin_log("main") if s not in ("base", "edit f.txt on main")])
        self.assertEqual([ev for ev in support.agent_actions("dev_job.push")
                          if ev["trace_id"] == job["trace_id"] and ev["outcome"] == "ok"], [])
        self.assertFalse(self.gh.created_prs)
        self.assertFalse([c for c in self.gh.calls if c[0] == "open_pr"])


class ReviewOnlyJobTest(ReviewOnlyRepo):
    def test_approval_posts_one_review_and_keeps_todays_final_message(self):
        self.steps = [REVIEW_APPROVE]
        job = self.review_only()
        self.assertEqual((job["status"], job["verdict"], job["round"]), ("done", "approve", 1))
        self.assert_review_only(job)
        comments = self.gh.comments()
        self.assertIn("Dev job abcdef reviews this PR once (review only)", comments[0])
        self.assertIn("round 1/1: ✅ Approve", comments[1])
        self.assertTrue(job["review_published"])
        (ask, _), = self.calls
        for text in ("This is a review-only job", "The author's description.",
                     "Merge check: the branch merges cleanly",
                     "The runner's repo check on the branch tip (no dev turn ran): none found"):
            self.assertIn(text, ask)
        texts = self.tg.texts()
        self.assertIn("Review only: one review, no fixes or pushes.", "\n".join(texts))
        self.assertIn("Merge, then /deploy.", texts[-1])
        self.assertIn("approved after 1 round(s)", texts[-1])
        self.assertIn("· review only", dev_jobs.describe(job))

    def test_findings_are_posted_and_left_to_the_author(self):
        # Exceed both limits of the decision digest and put advisory findings after the cutoff.
        findings, expected = [], []
        for i, grade in enumerate(["major"] * 21 + ["minor", "followup"], 1):
            issue = ("A long explanation. " * 30 if i == 1 else "") + f"The loop skips item {i}."
            fix = f"Include item {i} in the range."
            findings.append({"severity": grade, "file": "host/x.py", "line": i, "issue": issue, "fix": fix})
            expected.append(f"{i}. [{grade}] host/x.py:{i}: {issue}\n   Suggested fix: {fix}")
        self.steps = [review_reply(*findings)]
        job = self.review_only()
        self.assertEqual((job["status"], job["verdict"]), ("done", "changes"))
        self.assert_review_only(job)
        published = self.gh.comments()[-1]
        self.assertIn("round 1/1: 🔁 Changes requested", published)
        self.assertIn("\n".join(expected), published)
        self.assertEqual(job["review_reports"], [{"round": 1, "head": job["review_commit"],
                                                  "verdict": "changes", "findings": expected}])
        self.assertLess(len(job["review_history"][0]["findings"][0]), len(findings[0]["issue"]))
        last = self.tg.texts()[-1]
        self.assertIn("review has findings", last.splitlines()[0])
        self.assertIn("The review is on the PR. The PR's author pushes the fixes", last)
        self.assertIn("Findings: 21", last)
        self.assertNotIn("Merge, then /deploy.", last)
        self.assertNotIn("is fixing", "\n".join(self.tg.texts()))

    def test_approval_requires_receipts(self):
        self.steps = [REVIEW_APPROVE.replace('"findings"', '"receipts": [], "findings"')] * 2
        job = self.review_only()
        self.assert_review_only(job, turns=2)
        self.assertEqual(self.sessions, [None, "s1"])
        self.assertEqual((job["status"], job["verdict"], job["unread_files"]), ("done", "needs attention", ["f.txt"]))
        self.assertIn("round 1/1: ⚠️ Needs attention", self.gh.comments()[-1])
        self.assertIn("Diff pieces read: 0 of 1", self.gh.comments()[-1])
        self.assertIn("f.txt", dev_jobs.describe(job, verbose=True))
        self.assertNotIn("Merge, then /deploy.", "\n".join(self.tg.texts()))

    def test_a_failed_check_goes_to_the_reviewer_without_a_fix_turn(self):
        self.sh(self.clone, "switch", "--quiet", "-c", "tmp", f"origin/{BRANCH}")
        (self.clone / "Makefile").write_text("validate:\n\t@echo check-output-here; exit 1\n")
        self.sh(self.clone, "add", "Makefile")
        self.sh(self.clone, "commit", "--quiet", "-m", "add a failing check")
        self.sh(self.clone, "push", "--quiet", "origin", f"HEAD:{BRANCH}")
        self.sh(self.clone, "switch", "--quiet", "main")
        self.sh(self.clone, "branch", "--quiet", "-D", "tmp")
        self.tip = self.sh(self.origin, "rev-parse", BRANCH)
        self.steps = [REVIEW_CHANGES]
        job = self.review_only()
        self.assertEqual(job["status"], "done")
        self.assert_review_only(job)
        (ask, _), = self.calls
        self.assertIn("The runner's repo check on the branch tip (no dev turn ran): `make validate` FAILED.", ask)
        self.assertIn("check-output-here", ask)
        checks = [ev for ev in support.agent_actions("dev_job.check") if ev["trace_id"] == job["trace_id"]]
        self.assertEqual([(ev["outcome"], ev["reason"], ev["meta"]["stage"], ev["meta"]["attempt"]) for ev in checks],
                         [("error", "failed", "review", 1)])

    def test_a_conflict_is_reviewed_and_never_ready_to_merge(self):
        self.move_main()
        self.steps = [REVIEW_APPROVE]
        job = self.review_only()
        self.assertEqual((job["status"], job["verdict"], job["conflicts"]), ("done", "needs attention", ["f.txt"]))
        self.assert_review_only(job)
        self.assertIn("conflicts with `main` in: `f.txt`", self.gh.comments()[0])
        self.assertIn("round 1/1: ✅ Approve", self.gh.comments()[-1])  # the review is still published
        self.assertIn("Merge check: the branch CONFLICTS", self.calls[0][0])
        last = self.tg.texts()[-1]
        self.assertIn("needs attention", last.splitlines()[0])
        self.assertIn("Not ready to merge", last)
        self.assertIn("The PR's author merges main into the branch", last)
        self.assertNotIn("Merge, then /deploy.", "\n".join(self.tg.texts()))

    def test_main_moving_during_the_review_is_never_ready_to_merge(self):
        self.steps = [[self.moves_main(), REVIEW_APPROVE]]
        job = self.review_only()
        self.assertEqual((job["status"], job["verdict"], job["conflicts"]), ("done", "needs attention", ["f.txt"]))
        self.assertIn("Merge check: the branch merges cleanly", self.calls[0][0])  # clean when the review began
        self.assert_review_only(job)
        self.assertNotIn("Merge, then /deploy.", "\n".join(self.tg.texts()))
        self.assertIn("Not ready to merge", self.tg.texts()[-1])

    def test_a_branch_without_an_open_pr_fails_without_opening_one(self):
        FakeGitHub.by_head = {}
        self.steps = []
        job = self.run_job(continues={"branch": BRANCH}, review_only=True)
        self.assertEqual(job["initial_head"], self.tip)
        self.assertEqual(job["status"], "failed")
        self.assertIn(f"{BRANCH} has no open PR", job["error"])
        self.assert_review_only(job, turns=0)
        self.assertEqual(self.gh.comments(), [])

    def test_a_review_only_record_without_continues_runs_no_turn(self):
        self.steps = []
        job = self.run_job(review_only=True)  # agent-dev refuses this; the runner still never starts a dev turn
        self.assertEqual(job["status"], "failed")
        self.assertIn("has no open PR", job["error"])
        self.assert_review_only(job, turns=0)

    def test_local_commits_not_on_origin_fail_the_job(self):
        self.sh(self.clone, "switch", "--quiet", "-c", BRANCH, f"origin/{BRANCH}")
        self.sh(self.clone, "commit", "--quiet", "--allow-empty", "-m", "unpublished work")
        local = self.sh(self.clone, "rev-parse", "HEAD")
        self.sh(self.clone, "switch", "--quiet", "main")
        self.steps = []
        job = self.review_only()
        self.assertEqual(job["status"], "failed")
        self.assertIn("has commits that aren't on origin", job["error"])
        self.assert_review_only(job, turns=0)
        self.assertEqual(self.sh(self.clone, "rev-parse", BRANCH), local)  # kept, never pushed
        self.assert_actions(job, "push", ("refused", "review_only", {"stage": "continue"}))
        self.assertIn("--review-only", self.tg.texts()[-1] + job["error"])

    def test_deferral_keeps_the_flag_and_pushes_nothing(self):
        dev_jobs.save_job({"id": "hold01", "status": "done", "verdict": "changes", "repo": "r",
                           "pr_number": 193, "lease": ["f.txt"]})
        with mock.patch.object(turn_record, "sign_continuation", return_value=({"v": 2}, None, False)), \
                mock.patch.object(pr_sync, "refresh_dependencies"):
            ended = self.review_only(scope=["docs/**"], title="Review outside work")
        self.assertEqual(ended["verdict"], "waiting for #193")
        self.assert_review_only(ended, turns=0)
        (child,) = dev_jobs.queue_order(dev_jobs.list_jobs())
        self.assertTrue(child["review_only"])
        self.assertEqual((child["continues"], child["after"]), ({"branch": BRANCH, "pr": 49}, ["hold01"]))
        # Root's check of the continuation: the flag must stay as the original job had it.
        unsigned = {k: v for k, v in child.items() if k != "signed"}
        signed.check_continuation(ended, unsigned)
        for changed in ({k: v for k, v in unsigned.items() if k != "review_only"}, dict(unsigned, review_only=False)):
            with self.assertRaisesRegex(Refused, "changed the original job"):
                signed.check_continuation(ended, changed)

        # After the holder merges, the continuation is still a review-only job.
        dev_job_gates.record_pr_states("r", {193: "merged"}, 1, None)
        self.calls, self.steps = [], [REVIEW_CHANGES]
        fake = self.popen()
        with mock.patch.object(dev_jobs.accounts, "start_chat",
                               lambda agent, account, session, extra, root: fake([], env=extra)):
            dev_jobs.run_job(child, notice_sender(self.tg), None)
        done = dev_jobs.load_job(child["id"])
        self.assertEqual((done["status"], done["verdict"]), ("done", "changes"))
        self.assert_review_only(done)
        self.assertIn("The PR's author pushes the fixes", self.tg.texts()[-1])

    def test_failure_hint_keeps_the_flag(self):
        self.pr["base"]["ref"] = "release"
        self.steps = []
        job = self.review_only()
        self.assertEqual(job["status"], "failed")
        self.assertIn("agent-dev start --repo r --continue 49 --review-only", self.tg.texts()[-1])


class ReviewOnlyRetryTest(RetryTest):
    def test_grant_retry_keeps_repo_pr_and_head_even_when_the_branch_exists(self):
        failed_job(**signed.review_request(49, "a" * 40, "owner/repo"), branch=f"agent/fix-{JOB}")
        job_failures.retry(JOB, branch_on_origin=lambda *a: True)
        (new,) = self.new_jobs()
        self.assertEqual((new["continues"], new["expected_repo"], new["expected_head"]),
                         ({"pr": 49}, "owner/repo", "a" * 40))

    def test_retry_keeps_the_flag(self):
        failed_job(continues={"pr": 49}, review_only=True, branch="agent/outside-work-xyz123")
        text = job_failures.retry(JOB, branch_on_origin=lambda repo_dir, branch: False)
        (new,) = self.new_jobs()
        self.assertTrue(new["review_only"])
        self.assertEqual(new["continues"], {"pr": 49})
        self.assertIn("Mode: review only", text)

    def test_a_changed_flag_is_not_retried(self):
        failed_job(continues={"pr": 49}, review_only=True)
        job = dev_jobs.load_job(JOB)
        dev_jobs.save_job({k: v for k, v in job.items() if k != "review_only"})  # after root signed it
        text = job_failures.retry(JOB, branch_on_origin=lambda *a: True)
        self.assertIn("changed after it was queued (review_only)", text)
        self.assertEqual(self.new_jobs(), [])

    def test_a_review_only_job_without_its_pr_is_not_retried(self):
        failed_job(continues={"branch": "agent/gone-xyz123"}, review_only=True, branch="agent/gone-xyz123")
        text = job_failures.retry(JOB, branch_on_origin=lambda *a: False)
        self.assertIn("⚠️ Not retried", text)
        self.assertEqual(self.new_jobs(), [])
        ev = support.agent_actions("dev_job.retry")[-1]
        self.assertEqual((ev["outcome"], ev["reason"]), ("refused", "review_only_no_pr"))


class ReviewOnlyCliTest(ContinueCliTest):
    def test_refused_without_continue(self):
        before = len(support.agent_actions("dev_job.start"))
        self.assertIn("--review-only needs --continue", self.fails("--review-only", "--task", "Review it."))
        self.assertEqual(len(dev_jobs.list_jobs()), 1)  # only the earlier job
        (ev,) = support.agent_actions("dev_job.start")[before:]
        self.assertEqual((ev["outcome"], ev["reason"]), ("refused", "review_only_needs_continue"))

    def test_flag_is_signed_shown_and_not_inherited(self):
        job, out = self.start("--continue", "49", "--review-only")
        self.assertTrue(job["review_only"])
        self.assertIn("continuing #49 (review only)", out)
        self.assertTrue(turn_record.check_job(dict(job))[0])
        self.assertFalse(turn_record.check_job(dict(job, review_only=False))[0])
        shown = dev_jobs.describe(job, verbose=True)
        self.assertIn("· review only", shown)
        self.assertIn("Mode: review only", shown)
        dev_jobs.save_job(dict(job, status="done", verdict="changes", pr_number=49, finished=dev_jobs.now_iso()))
        plain, out = self.start("--continue", "49")
        self.assertNotIn("review_only", plain)
        self.assertNotIn("review only", out + dev_jobs.describe(plain, verbose=True))


for _case, _base in ((ReviewOnlyRetryTest, RetryTest), (ReviewOnlyCliTest, ContinueCliTest)):
    for _name in unittest.TestLoader().getTestCaseNames(_base):
        setattr(_case, _name, None)  # the base's own tests run in its module, not again here
del RetryTest, ContinueCliTest, _case, _base, _name

if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0], *sys.argv[1:]], verbosity=int(os.environ.get("V", "1")))
