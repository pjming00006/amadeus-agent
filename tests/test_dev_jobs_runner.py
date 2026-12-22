"""Dev job Runner flow and cleanup (host/lib/devjobs/dev_jobs.py). No network, no GitHub, no real agent.

- Runner.run(): PR opened + review posted with a GitHub identity, compare link without one, no commits
  -> failure, bounded review counts
- run_job(): failed / cancelled status, the job's running marker + cancel marker removed
- cleanup(): worktrees and the job's local branch go (real git, a local bare "origin"); the remote
  branch stays; a branch with unpushed commits is kept
"""

import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import support  # (sys.path, env scrub)
from support import FakeGitHub

support.stub_boto3()
from devjobs import dev_jobs  # noqa: E402
from test_dev_jobs_sessions import PR_BODY, REVIEW_APPROVE, REVIEW_CHANGES, FakeAuth, JobHarness  # noqa: E402


class PatAuth(FakeAuth):
    def __init__(self, repo, note):
        self.mode = "pat"


def no_commits(fake_git):
    """fake_git, except `git rev-list base..HEAD` is empty: the dev agent committed nothing."""
    return lambda cwd, *a, check=True: "" if a[:1] == ("rev-list",) else fake_git(cwd, *a, check=check)


class OwnerControlTest(unittest.TestCase):
    def setUp(self):
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "root"
        rt = self.rt = support.isolated_sub_root(self, path)
        self.enterContext(mock.patch.object(rt.files, "is_root", return_value=True))
        self.enterContext(mock.patch.object(rt.turn, "bridge_main_pid", return_value=202))
        self.kind = self.enterContext(mock.patch.object(rt.turn, "kind_of", return_value=None))
        self.enterContext(mock.patch.object(rt.turn, "detached", return_value=False))
        self.enterContext(mock.patch.object(rt, "in_bridge_turn", return_value=True))
        self.enterContext(mock.patch.object(rt.turn, "unit_main_pid", return_value=101))
        self.trace = self.enterContext(mock.patch.object(rt.trace, "trace"))
        self.record = self.enterContext(mock.patch.object(rt.activity, "record"))
        self.job = {"id": "abcdef", "trace_id": "t_0000000000000001", "status": "queued",
                    "task": "Private task", "max_rounds": 3, "continues": {"branch": "agent/example"}}
        rt.keep_job(self.job, 1)

    def control(self, rounds, cmd="control", **kw):
        data = {"id": self.job["id"], "trace_id": self.job["trace_id"], "rounds": rounds, **kw}
        with mock.patch("builtins.print") as out:
            self.rt.run([cmd, "job"], io.BytesIO(json.dumps(data).encode()), now=123)
        return json.loads(out.call_args.args[0])["rounds"]

    def test_only_owner_chat_and_matching_signed_job_can_replace_or_stop(self):
        for kind in ("jobfail", "prsub", "mail", "task", "quiet"):
            self.kind.return_value = kind
            for n in (1, "stop", "now", "after-round"):
                with self.assertRaises(self.rt.Refused):
                    self.control(n)
        self.kind.return_value = None
        for field in ("detached", "in_bridge_turn"):
            with mock.patch.object(self.rt.turn if field == "detached" else self.rt, field,
                                   return_value=field == "detached"), self.assertRaises(self.rt.Refused):
                self.control(2)
        for bad in (None, True, 0, 6, "3"):
            with self.assertRaises(self.rt.Refused):
                self.control(bad)
        for n in (1, "now", "after-round"):
            with self.assertRaises(self.rt.Refused):
                self.control(n, trace_id="t_0000000000000002")
        for key in ("sync", "review_only"):
            self.rt.keep_job(dict(self.job, **{key: True}), 1)
            with self.assertRaises(self.rt.Refused):
                self.control(1)
        self.record.assert_not_called()
        self.assertEqual(self.control("stop"), "stop")
        self.assertEqual(self.record.call_args.args[:5], ("job", "control", "started", "abcdef", "owner"))
        self.trace.assert_any_call("turn.control_job")
        self.assertNotIn("Private task", str(self.trace.mock_calls))

    def test_live_poll_never_spends_a_round_or_weakens_a_stop(self):
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({"abcdef": 1}))
        for request in (2, "after-round"):
            self.control(request)
            self.assertIsNone(self.control(None, "take", now_only=True))
            self.assertIsNone(self.control(None, "take", stop_only=True))
            self.assertEqual(self.control(None, "take"), request)
        with self.assertRaises(self.rt.Refused):
            self.control(5)
        self.control("now")
        for request in (1, "after-round", "stop"):
            with self.assertRaises(self.rt.Refused):
                self.control(request)
        self.assertEqual(self.control(None, "take", now_only=True), "now")
        self.assertEqual(self.control(None, "take", stop_only=True), "now")
        self.assertEqual([call.args[6]["rounds"] for call in self.record.call_args_list], [2, "after-round", "now"])
        self.trace.assert_any_call(rounds="now")
        self.assertNotIn("Private task", str(self.record.mock_calls))

    def test_immediate_stop_overrides_a_pending_round_stop(self):
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({"abcdef": 1}))
        self.control("after-round")
        self.control("now")
        with mock.patch.object(self.rt.turn, "unit_main_pid", return_value=202), self.assertRaises(self.rt.Refused):
            self.control(None, "take", now_only=True)
        self.assertEqual(self.control(None, "take", now_only=True), "now")

    def test_only_the_worker_can_take_latest_once_for_a_checked_job(self):
        self.control(5)
        self.control(1)
        with self.assertRaises(self.rt.Refused):
            self.control(None, "take")
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({"abcdef": 1}))
        with mock.patch.object(self.rt.turn, "unit_main_pid", return_value=202), self.assertRaises(self.rt.Refused):
            self.control(None, "take")
        self.assertEqual(self.control(None, "take"), 1)
        self.assertIsNone(self.control(None, "take"))
        self.trace.assert_any_call("turn.take_job")

    def test_root_controls_survive_missing_status_files_and_review_reasks(self):
        from devjobs import job_queue
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({"abcdef": 1}))
        path = pathlib.Path(self.rt.SECRETS_DIR).parent / "jobs"
        self.enterContext(mock.patch.object(dev_jobs, "JOBS_DIR", path))
        self.job.update(status="running", review_rounds=5)
        dev_jobs.save_job(self.job)

        def via_root(argv, data, **kwargs):
            with mock.patch("builtins.print") as out:
                self.rt.run(argv, io.BytesIO(json.dumps(data).encode()), now=123)
            return out.call_args.args[0], None, False

        self.enterContext(mock.patch.object(support.turn_record, "_root", via_root))
        self.assertIsNone(job_queue.request_control("abcdef", 1)[1])
        (path / "abcdef.rounds").unlink()
        job_queue.apply_control(self.job, stop_only=True)
        self.assertEqual(self.job["review_rounds"], 5)
        job_queue.apply_control(self.job)
        self.assertEqual(self.job["review_rounds"], 1)
        self.job.update(completed_rounds=4)
        self.assertIsNone(job_queue.request_control("abcdef", 5)[1])
        job_queue.apply_control(self.job)
        self.assertEqual(self.job["review_rounds"], 5)
        self.assertEqual(dev_jobs.dev_job_cards.remaining(self.job), 1)
        self.assertIsNone(job_queue.request_control("abcdef", "stop")[1])
        (path / "abcdef.cancel").unlink()
        with self.assertRaises(self.rt.Refused):
            self.control(5)
        with self.assertRaises(dev_jobs.Cancelled):
            job_queue.apply_control(self.job, stop_only=True)

    def test_control_survives_pruning_and_claim_after_a_long_dependency_wait(self):
        rt = self.rt
        self.job["signed"] = rt.signed.sign_job(support.SIGN_KEY, self.job, None, 1)
        self.control(1)
        for path in pathlib.Path(rt.KEPT_DIR).iterdir():
            os.utime(path, (1, 1))
        late = rt.KEPT_MAX_AGE + 100
        rt.prune_kept_jobs(late)
        with mock.patch.object(rt.turn, "proc_cgroup", return_value=rt.JOBS_CGROUP), mock.patch("builtins.print"):
            rt.run(["check", "job"], io.BytesIO(json.dumps(self.job).encode()), now=late)
        rt.prune_kept_jobs(late + 1)
        self.assertEqual(self.control(None, "take"), 1)
        self.assertIsNone(self.control(None, "take"))

    def test_bridge_can_stop_a_durable_queued_job_after_retry_copy_expires(self):
        rt = self.rt
        job = dict(self.job, signed=rt.signed.sign_job(support.SIGN_KEY, self.job, None, 1))
        pathlib.Path(rt.KEPT_DIR, "abcdef.json").unlink()
        with mock.patch.object(rt.turn, "bridge_main_pid", return_value=101), mock.patch.object(rt, "in_bridge_turn", return_value=False):
            for control in (5, "now", "after-round"):
                with self.assertRaises(rt.Refused):
                    self.control(control, queued=job)
            with self.assertRaises(rt.Refused):
                self.control("stop", queued=dict(job, max_rounds=5))
            self.assertEqual(self.control("stop", queued=job), "stop")
        with self.assertRaisesRegex(rt.Refused, "already ran"):
            rt.signed.check_job(support.SIGN_KEY, job, 123, rt.checked_jobs())

    def test_both_timings_retire_the_queued_signature(self):
        for jid, timing in (("abc001", "now"), ("abc002", "after-round")):
            job = dict(self.job, id=jid)
            job["signed"] = self.rt.signed.sign_job(support.SIGN_KEY, job, None, 1)
            self.assertEqual(self.control(timing, id=jid, queued=job), timing)
            with self.assertRaisesRegex(self.rt.Refused, "already ran"):
                self.rt.signed.check_job(support.SIGN_KEY, job, 123, self.rt.checked_jobs())

    def test_only_worker_can_attest_a_checked_jobs_latest_review(self):
        def review(record, digest):
            req = {"id": "abcdef", "pr_key": "a" * 64, "digest": digest, "record": record}
            self.rt.run(["review", "job"], io.BytesIO(json.dumps(req).encode()))
        with self.assertRaises(self.rt.Refused):
            review(True, "1" * 64)
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({"abcdef": 1}))
        with mock.patch.object(self.rt.turn, "unit_main_pid", return_value=202), self.assertRaises(self.rt.Refused):
            review(True, "1" * 64)
        review(True, "1" * 64)
        review(False, "1" * 64)
        review(True, "2" * 64)
        with self.assertRaises(self.rt.Refused):
            review(False, "1" * 64)
        self.trace.assert_any_call("turn.review_job")
        self.assertNotIn("1" * 64, str(self.trace.mock_calls))

    def test_signed_limits_at_admission_execution_and_deferral(self):
        signed, key = self.rt.signed, support.SIGN_KEY
        for n in (False, 0, 6, "1", None):
            with self.assertRaises(self.rt.Refused):
                signed.sign_job(key, dict(self.job, max_rounds=n), None, 1)
        with self.assertRaises(self.rt.Refused):
            signed.sign_job(key, dict(self.job, review_only=True), None, 1)
        for field in ("timeout_minutes", "hold_minutes", "stop_after_round"):
            with self.assertRaises(self.rt.Refused):
                signed.sign_job(key, dict(self.job, **{field: 10}), None, 1)
        # A valid stamp from an older signer cannot bypass the execution limit.
        invalid = dict(self.job, max_rounds=6)
        with mock.patch.object(signed, "check_rounds"):
            old = signed.sign_job(key, invalid, None, 1)
        with self.assertRaises(self.rt.Refused):
            signed.check_job(key, dict(invalid, signed=old), 2, {})
        stamp = signed.sign_job(key, self.job, None, 1)
        with self.assertRaises(self.rt.Refused):
            signed.check_job(key, dict(self.job, signed=stamp, max_rounds=4), 2, {})
        child = dict(self.job, id="next01", after=["hold01"], continuation_of="abcdef", max_rounds=2)
        signed.check_continuation(self.job, child)
        with self.assertRaises(self.rt.Refused):
            signed.check_continuation(self.job, dict(child, max_rounds=4))
        with self.assertRaises(self.rt.Refused):
            signed.check_continuation(self.job, child, allocation=1)


class RunnerFlowTest(JobHarness):
    def test_approved_first_round_opens_a_pr_and_posts_the_review(self):
        self.replies = [("dev-1", PR_BODY.format(what="the change")), ("rev-1", REVIEW_APPROVE)]
        with mock.patch.object(dev_jobs, "GitHubAuth", PatAuth), mock.patch.object(dev_jobs, "GitHub", FakeGitHub):
            job, verdict = self.run_job()
        self.assertEqual(verdict, "approve")
        self.assertEqual(len(self.calls), 2)
        (kind, head, base, title, body), lookup, (kind2, number, review, commit_id) = FakeGitHub.last.calls
        self.assertEqual(lookup, ("get_pr", 7))
        self.assertEqual((kind, base, kind2, number), ("open_pr", "main", "comment", 7))
        self.assertEqual(head, job["branch"])
        self.assertTrue(head.startswith("agent/make-the-loop-count-right-") and head.endswith("-abcdef"))
        self.assertEqual(title, "Make the loop count right.")
        self.assertIn("- the change", body)
        self.assertIn("round 1/3: ✅ Approve", review)
        self.assertEqual(commit_id, "review-head")
        self.assertEqual((job["pr_number"], job["round"], job["verdict"]), (7, 1, "approve"))
        self.assertNotIn("compare_url", job)

    def test_without_a_github_identity_it_sends_a_compare_link(self):
        self.replies = [("dev-1", PR_BODY.format(what="x")), ("rev-1", REVIEW_APPROVE)]
        job, _ = self.run_job()
        self.assertEqual(job["compare_url"], f"https://github.com/owner/repo/compare/main...{job['branch']}")
        self.assertNotIn("pr_url", job)

    def test_no_commits_fails_the_job(self):
        self.replies = [("dev-1", "I couldn't find anything to change.")]
        with mock.patch.object(dev_jobs, "git", no_commits(self.fake_git)), \
                self.assertRaisesRegex(dev_jobs.JobError, "(?s)made no commits.*anything to change"):
            self.run_job()
        self.assertEqual(len(self.calls), 1)

    def test_uninterrupted_runs_end_with_findings_at_the_requested_limit(self):
        for n in (1, 3, 5):
            with self.subTest(rounds=n):
                self.calls.clear()
                self.heads = iter(str(i) for i in range(30))
                self.replies = [(f"dev-{i}", PR_BODY.format(what="change")) if i % 2 == 0 else ("rev", REVIEW_CHANGES)
                                for i in range(2 * n)]
                job = dict(id="abcdef", agent="claude", repo="r", task="Fix it.", status="queued",
                           max_rounds=n, created=dev_jobs.now_iso())
                with mock.patch.object(dev_jobs.subprocess, "Popen", self.popen(self)):
                    dev_jobs.run_job(job, None, None)
                self.assertEqual((job["status"], job.get("verdict"), job["round"]), ("done", "changes", n))
                self.assertEqual(len(self.calls), 2 * n)
                self.assertNotIn("decision", job)
                self.assertEqual([r["round"] for r in job["review_reports"]], list(range(1, n + 1)),
                                 "every round is kept in full")
                report = job["review_reports"][-1]
                self.assertTrue(report["unpublished"])
                self.assertEqual(report["round"], n)
                self.assertIn("Suggested fix: use range(n)", report["findings"][0])



class RunJobTest(JobHarness):
    def setUp(self):
        super().setUp()
        self.job = {"id": "abcdef", "agent": "claude", "repo": "r", "task": "T", "status": "queued",
                    "created": dev_jobs.now_iso()}

    def saved(self):
        return json.loads((self.tmp / "jobs/abcdef.json").read_text())

    def test_failed_job(self):
        self.replies = [("dev-1", "nothing")]
        with mock.patch.object(dev_jobs, "git", no_commits(self.fake_git)), mock.patch.object(dev_jobs.subprocess, "Popen", self.popen(self)):
            dev_jobs.run_job(self.job, None, None)
        saved = self.saved()
        self.assertEqual(saved["status"], "failed")
        self.assertIn("made no commits", saved["error"])
        self.assertIn("finished", saved)
        self.assertEqual(dev_jobs.active_ids(), [])

    def test_cancelled_job(self):
        self.job["created"] = "2026-11-21T08:59:00Z"
        with mock.patch.object(dev_jobs, "now_iso", return_value="2026-11-21T09:00:00Z"):
            self.assertTrue(dev_jobs.claim(self.job))
        outcome = mock.Mock()
        self.assertIn("stopping", dev_jobs.telegram_command("/stopjob abcdef", on_outcome=outcome))
        outcome.assert_called_once_with("ok", "stop_requested")
        with mock.patch.object(dev_jobs.subprocess, "Popen", self.popen(self)), \
                mock.patch.object(dev_jobs, "now_iso", return_value="2026-11-21T09:03:00Z"):
            dev_jobs.run_job(self.job, None, None)
        (timing,) = [e for e in support.agent_actions("dev_job.timing") if e["trace_id"] == self.job["trace_id"]]
        self.assertEqual(timing["outcome"], "ok")
        self.assertEqual(timing["meta"],
                         {"job_id": "abcdef", "status": "cancelled", "queue_ms": 60000, "duration_ms": 180000})
        self.assertEqual(self.saved()["status"], "cancelled")
        self.assertEqual(self.calls, [])  # stopped before the first agent turn
        self.assertFalse((self.tmp / "jobs/abcdef.cancel").exists())
        self.assertEqual(dev_jobs.active_ids(), [])
        for action, reason, meta in (("start", None, {"origin_trace_id": None}), ("cancel", None, {}),
                                      ("state", "cancelled", {"status": "cancelled"})):
            (ev,) = [e for e in support.agent_actions(f"dev_job.{action}") if e["trace_id"] == self.job["trace_id"]]
            self.assertEqual((ev["outcome"], ev["reason"], ev["meta"]), ("ok", reason, dict(meta, job_id="abcdef")))


@unittest.skipUnless(shutil.which("git"), "needs git")
class CleanupTest(unittest.TestCase):
    """Runner.cleanup() against a real clone whose origin is a local bare repo."""

    BRANCH = "agent/thing-abcdef"

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                                           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                                           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
        env.start()
        self.addCleanup(env.stop)
        for name, value in (("WORKSPACE", self.tmp / "workspace"), ("WORKTREES", self.tmp / "worktrees"),
                            ("JOBS_DIR", self.tmp / "jobs")):
            p = mock.patch.object(dev_jobs, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        self.origin, self.clone = self.tmp / "origin.git", self.tmp / "workspace/r"
        self.sh(self.tmp, "init", "--quiet", "--bare", "-b", "main", str(self.origin))
        self.sh(self.tmp, "clone", "--quiet", str(self.origin), str(self.clone))
        self.sh(self.clone, "commit", "--quiet", "--allow-empty", "-m", "base")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")
        self.dev = self.tmp / "worktrees/abcdef/dev"
        self.sh(self.clone, "worktree", "add", "--quiet", "-b", self.BRANCH, str(self.dev), "main")
        self.sh(self.dev, "commit", "--quiet", "--allow-empty", "-m", "the change")

    def sh(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def local_branches(self):
        return self.sh(self.clone, "branch", "--format=%(refname:short)").split()

    def cleanup(self, job):
        runner = dev_jobs.Runner(job, None, None)
        runner.cleanup()
        return (self.tmp / "jobs/abcdef.log").read_text()

    def test_pushed_branch_is_deleted_locally_but_stays_on_origin(self):
        self.sh(self.dev, "push", "--quiet", "-u", "origin", self.BRANCH)
        log = self.cleanup({"id": "abcdef", "repo": "r", "branch": self.BRANCH})
        self.assertFalse((self.tmp / "worktrees/abcdef").exists())
        self.assertEqual(self.local_branches(), ["main"])
        self.assertIn(self.BRANCH, self.sh(self.origin, "branch", "--format=%(refname:short)").split())
        self.assertIn(f"deleted local branch {self.BRANCH}", log)

    def test_unpushed_commits_keep_the_branch(self):
        log = self.cleanup({"id": "abcdef", "repo": "r", "branch": self.BRANCH})
        self.assertFalse(self.dev.exists())
        self.assertIn(self.BRANCH, self.local_branches())
        self.assertIn("aren't on origin", log)

    def test_job_without_a_branch(self):
        self.cleanup({"id": "abcdef", "repo": "r"})  # failed before the worktree: nothing to delete
        self.assertIn(self.BRANCH, self.local_branches())

    def test_missing_clone_does_not_raise(self):
        shutil.rmtree(self.clone)
        self.cleanup({"id": "abcdef", "repo": "r", "branch": self.BRANCH})


if __name__ == "__main__":
    unittest.main()
