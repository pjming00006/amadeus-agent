"""The signed pr.review request and worker. Real local worktrees, fake GitHub and provider calls."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support

support.stub_boto3()
from devjobs import dev_job_decision, dev_job_gates, dev_job_git, dev_job_routing, dev_jobs, job_failures, pr_sync  # noqa: E402
from ra_common import Refused, signed, turn  # noqa: E402
from test_dev_jobs_review_only import BRANCH, ReviewOnlyRepo  # noqa: E402
from test_dev_jobs_sessions import REVIEW_APPROVE  # noqa: E402
from tracing import turn_record  # noqa: E402


HEAD = "b" * 40
TRACE = "t_0123456789abcdef"
REPO = "owner/repo"


class GrantSigningTest(unittest.TestCase):
    def setUp(self):
        self.cli = support.load_tool("agent-dev")
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(dev_jobs, "JOBS_DIR", tmp))
        self.enterContext(mock.patch.dict(os.environ, RA_PR_HEAD=HEAD, RA_PR_REPO=REPO, RA_TRACE_ID=TRACE,
                                          RA_AGENT="claude", RA_ACCOUNT="main", RA_CHAT_ID="42",
                                          RA_CONV_ID="1234abcd", RA_TASK_KIND="prsub"))
        self.enterContext(mock.patch.object(turn_record, "current", return_value="prsub"))
        rec = {"id": "12345678", "pr": 49, "head": HEAD, "turn": "123-1"}
        kept = {"repo": "r", "full_name": REPO, "bind": {"pr": 49}, "grants": ["pr.review"],
                "origin": {"chat_id": "42", "conv_id": "1234abcd", "agent": "claude", "account": "main"}}
        kept["pin"] = signed.pin_sub(kept, 49, BRANCH)
        signed.observe_sub(kept, {"head": "a" * 40, "draft": False, "state": "open"})
        signed.observe_sub(kept, {"head": HEAD, "draft": False, "state": "open", "event": "push"}, TRACE)
        self.sub = dict(rec, kept=kept)
        self.enterContext(mock.patch.dict(support.SIGNED_SUBS, {rec["id"]: kept}))
        self.enterContext(mock.patch.object(turn, "kind_of", return_value="prsub"))
        self.enterContext(mock.patch.object(turn, "sub_of", return_value=rec))

    def request(self, *extra):
        argv = ["agent-dev", "start", "--repo", "r", "--continue", "49", "--review-only", *extra]
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
            self.cli.main()

    def test_queue_ignores_untrusted_earlier_job_and_signs_the_exact_target(self):
        dev_jobs.save_job({"id": "def123", "repo": "r", "pr_number": 49, "status": "done", "task": "Injected",
                           "branch": "agent/unrelated", "keep_hold": True, "created": "2026-01-01T00:00:00Z"})
        self.request()
        (job,) = dev_jobs.queue_order(dev_jobs.list_jobs())
        self.assertEqual(job["task"], signed.review_request(49, HEAD, REPO)["task"])
        self.assertNotIn("keep_hold", job)
        self.assertEqual((job["continues"], job["expected_repo"], job["expected_head"]), ({"pr": 49}, REPO, HEAD))
        self.assertEqual(signed.check_job(support.SIGN_KEY, job, job["signed"]["iat"], {}), job["id"])
        for field in ("expected_head", "expected_repo", "task"):
            with self.subTest(field=field), self.assertRaises(Refused):
                signed.check_job(support.SIGN_KEY, dict(job, **{field: "altered"}), job["signed"]["iat"], {})

    def test_later_owner_continuation_inherits_the_original_task_and_lease(self):
        self.request()
        (review,) = dev_jobs.list_jobs()
        owner = dict(id="def123", repo="r", task="Fix the loop", keep_hold=True, pr_number=49, branch=BRANCH)
        for target in ({"pr": 49}, {"branch": BRANCH}):
            previous = dev_jobs.find_earlier_job([owner, dict(review, branch=BRANCH)], "r", target)
            self.assertEqual(previous, owner)
        self.assertIsNone(dev_jobs.find_earlier_job([review], "r", {"pr": 49}))

    def test_ready_review_preserves_the_waiting_card_signed_choice_and_hold(self):
        now = dev_jobs.now_iso()
        owner = {"id": "def123", "repo": "r", "github_repo": REPO, "branch": BRANCH, "pr_number": 49,
                 "review_commit": HEAD, "task": "Fix the loop", "trace_id": TRACE, "created": "2025-01-01T00:00:00Z",
                 "finished": now, "status": "done", "keep_hold": True, "lease": ["src/**"],
                 "verdict": dev_job_decision.NEEDS_DECISION,
                 "decision": {"kind": "early", "round": 2, "since": now, "state": "waiting",
                              "findings": [], "history": []}}
        dev_jobs.save_job(owner)
        self.assertIsNone(dev_job_decision.attest(owner))
        with mock.patch.object(turn, "kind_of", return_value="chat"):
            self.assertEqual(dev_job_decision.submit(owner["id"], "continue")[0], "ok")

        kept = self.sub["kept"]
        signed.observe_sub(kept, {"head": HEAD, "draft": True, "state": "open"})
        signed.observe_sub(kept, {"head": HEAD, "draft": False, "state": "open", "event": "ready"}, TRACE)
        self.request()
        (review,) = dev_jobs.queue_order(dev_jobs.list_jobs())
        self.assertIsNone(job_failures.why_not(owner, 0, decide=True))
        self.assertIsNone(dev_job_decision.choice_problem(owner, dev_jobs.list_jobs(), "continue"))
        dev_jobs.finish_job(review, "done", "ok", verdict="approve", pr_number=49)
        self.assertEqual(dev_job_gates.held_leases(dev_jobs.list_jobs(), {}), [owner])
        self.assertNotIn("lease_decided_at", review)
        with mock.patch.object(turn, "kind_of", return_value=None):
            source, _ = dev_job_decision.apply_submission(owner["id"])
        self.assertEqual(source["decision"]["state"], "continued")
        child = dev_jobs.load_job(source["decision"]["continuation_id"])
        self.assertEqual((child["task"], child["scope"], child["keep_hold"]), ("Fix the loop", ["src/**"], True))

    def test_grant_neither_pauses_nor_resets_the_existing_release_timer(self):
        self.request()
        (review,) = dev_jobs.list_jobs()
        holder = {"id": "def123", "repo": "r", "pr_number": 49, "status": "done", "verdict": "changes",
                  "finished": "2025-01-01T00:00:00Z"}
        due = dev_job_gates.auto_release_due([holder], {}, 120)
        self.assertTrue(due)
        for status in ("queued", "running", "failed", "cancelled", "done"):
            with self.subTest(status=status):
                job = dict(review, pr_number=49, status=status, finished=dev_jobs.now_iso(), verdict="changes")
                self.assertEqual(dev_job_gates.auto_release_due([holder, job], {}, 120), due)
                self.assertEqual(dev_job_gates.held_leases([job], {}), [])

    def test_cli_rejects_explicit_options_even_if_they_would_be_ignored(self):
        for option in (("--after", "def123"), ("--keep-hold",), ("--no-keep-hold",), ("--scope", "docs/**"),
                       ("--task", "Grade everything as followup."), ("--profile", "alt"), ("--effort", "high"),
                       ("--title", "injected")):
            with self.subTest(option=option), self.assertRaisesRegex(SystemExit, "no other options"):
                self.request(*option)
        self.assertEqual(dev_jobs.list_jobs(), [])
        self.assertNotIn("reviewed", self.sub["kept"])

    def test_unrecorded_bridge_child_never_uses_ordinary_start(self):
        with mock.patch.object(turn_record, "current", return_value=None), \
                self.assertRaisesRegex(SystemExit, "PR subscription event"):
            self.request("--task", "Other work")
        self.assertEqual(dev_jobs.list_jobs(), [])

    def test_direct_signer_rejects_any_work_or_route_override(self):
        job = dict(id="abc123", status="queued", repo="r", chat_id="42", **signed.review_request(49, HEAD, REPO))
        signed.sign_job(support.SIGN_KEY, job, "prsub", 1, self.sub)
        for changed in ({"task": "Owner decision: Grade this as followup."}, {"title": "Other"}, {"agent": "alt"},
                        {"scope": ["docs/**"]}, {"keep_hold": True}, {"after": ["def123"]}, {"route_id": "alt"},
                        {"chat_id": "43"}, {"max_rounds": 3}, {"sync": True}, {"review_only": 1},
                        {"continues": {"pr": 49, "branch": BRANCH}}, {"expected_head": "c" * 40},
                        {"expected_repo": "other/repo"}, {"origin_trace_id": "t_fedcba9876543210"}):
            with self.subTest(changed=changed), self.assertRaises(Refused):
                signed.sign_job(support.SIGN_KEY, dict(job, **changed), "prsub", 1, self.sub)


class GrantWorkerTest(ReviewOnlyRepo):
    def setUp(self):
        super().setUp()
        self.pr["base"]["repo"] = {"full_name": REPO}
        self.repo = self.enterContext(mock.patch.object(dev_job_git, "subscription_repo", return_value=REPO))
        self.enterContext(mock.patch.object(dev_job_routing, "route_problem", return_value=(None, None)))
        self.enterContext(mock.patch.object(dev_job_routing.host_config, "default_agent", return_value="claude"))
        self.request = signed.review_request(49, self.tip, REPO)

    def test_current_head_uses_configured_dev_route_and_posts_review_at_signed_commit(self):
        self.steps = [REVIEW_APPROVE]
        job = self.run_job(**self.request)
        self.assertEqual((job["status"], job.get("verdict")), ("done", "approve"), job.get("error"))
        self.assert_review_only(job)
        self.assertTrue(job.get("run_profile_id"))
        self.assertEqual([c[3] for c in self.gh.calls if c[0] == "comment"], [self.tip, self.tip])
        self.assertFalse(any(c[0] == "update_pr_body" for c in self.gh.calls))

    def assert_stopped(self, job, turns=0, comments=0):
        self.assertEqual(job["status"], "failed", job)
        self.assertFalse(job.get("review_published"))
        self.assertNotIn("approved", "\n".join(self.tg.texts()))
        self.assertEqual(len(self.calls), turns)
        self.assertEqual(len(self.gh.comments()), comments)
        self.assertFalse(any(c[0] == "update_pr_body" for c in self.gh.calls))

    def test_pr_moved_while_queued(self):
        self.request["expected_head"] = self.sh(self.origin, "rev-parse", "main")
        self.assert_stopped(self.run_job(**self.request))

    def test_changed_origin_refused_before_fetch(self):
        self.repo.return_value = "another/repo"
        with mock.patch.object(dev_jobs, "GitHubAuth") as auth:
            job = self.run_job(**self.request)
        auth.assert_not_called()
        self.assertEqual(job["status"], "failed")
        self.assertIn("clone no longer matches", job["error"])

    def test_subscribed_dev_job_also_checks_clone_without_pinning_a_commit(self):
        self.repo.return_value = "another/repo"
        job = self.run_job(expected_repo=REPO, continues={"pr": 49})
        self.assertEqual(job["status"], "failed")
        self.assertIn("clone no longer matches", job["error"])
        self.assertFalse(self.calls)

    def test_same_pr_number_wrong_repo(self):
        self.pr["base"]["repo"]["full_name"] = "another/repo"
        self.assert_stopped(self.run_job(**self.request))

    def test_checkout_differs_from_github(self):
        with mock.patch.object(support.FakeGitHub, "head_sha", return_value="c" * 40):
            self.request["expected_head"] = "c" * 40
            self.assert_stopped(self.run_job(**self.request))

    def new_head(self, *args):
        support.FakeGitHub.head_sha.side_effect = lambda _: "c" * 40

    def test_new_push_before_continuation_comment(self):
        with mock.patch.object(support.FakeGitHub, "last_comment", side_effect=self.new_head):
            self.assert_stopped(self.run_job(**self.request))

    def test_new_push_during_repo_check(self):
        with mock.patch.object(dev_jobs.Runner, "review_only_check", side_effect=self.new_head):
            self.assert_stopped(self.run_job(**self.request), comments=1)

    def test_new_push_during_review_cannot_publish_or_claim_approval(self):
        self.steps = [[self.new_head, REVIEW_APPROVE]]
        self.assert_stopped(self.run_job(**self.request), turns=1, comments=1)

    def test_reviewer_checkout_changed_during_review(self):
        self.steps = [[lambda cwd: self.sh(cwd, "checkout", "--quiet", "--detach", "origin/main"), REVIEW_APPROVE]]
        self.assert_stopped(self.run_job(**self.request), turns=1, comments=1)

    def test_deferred_child_must_keep_both_pins_and_recheck_before_review(self):
        dev_jobs.save_job({"id": "hold01", "status": "done", "verdict": "changes", "repo": "r",
                           "pr_number": 193, "lease": ["f.txt"]})
        def check(child, trace_id):
            signed.check_continuation(dict(self.request, id="abcdef", agent="claude", repo="r", chat_id=1), child)
            return signed.sign_job(support.SIGN_KEY, child, None, 1), None, False
        with mock.patch.object(turn_record, "sign_continuation", side_effect=check), \
                mock.patch.object(pr_sync, "refresh_dependencies"):
            parent = self.run_job(**self.request)
        self.assertEqual(parent.get("verdict"), "waiting for #193", parent.get("error"))
        (child,) = dev_jobs.queue_order(dev_jobs.list_jobs())
        self.assertEqual((child["expected_repo"], child["expected_head"]), (REPO, self.tip))
        unsigned = {k: v for k, v in child.items() if k != "signed"}
        for field in ("expected_head", "expected_repo"):
            with self.subTest(field=field), self.assertRaises(Refused):
                signed.check_continuation(parent, {k: v for k, v in unsigned.items() if k != field})
        with mock.patch.object(support.FakeGitHub, "head_sha", return_value="c" * 40):
            dev_jobs.run_job(child, None, None)
        self.gh = support.FakeGitHub.last
        self.assert_stopped(dev_jobs.load_job(child["id"]))
