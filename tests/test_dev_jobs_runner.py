"""Dev job Runner flow and cleanup (host/lib/devjobs/dev_jobs.py). No network, no GitHub, no real agent.

- Runner.run(): PR opened + review posted with a GitHub identity, compare link without one, no commits
  -> failure, at most MAX_ROUNDS reviews
- run_job(): failed / cancelled status, the job's running marker + cancel marker removed
- cleanup(): worktrees and the job's local branch go (real git, a local bare "origin"); the remote
  branch stays; a branch with unpushed commits is kept
"""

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

    def test_stops_after_max_rounds(self):
        self.replies = [("dev-1", PR_BODY.format(what="a")), ("rev-1", REVIEW_CHANGES),
                        ("dev-2", PR_BODY.format(what="b")), ("rev-1", REVIEW_CHANGES),
                        ("dev-3", PR_BODY.format(what="c")), ("rev-1", REVIEW_CHANGES)]
        # The owner says continue after round 2 (lib/devjobs/dev_job_decision.py; tests/test_dev_job_decision.py).
        with mock.patch.object(dev_jobs.Runner, "await_decision", lambda runner, rnd, result: "continue"):
            job, verdict = self.run_job()
        self.assertEqual(verdict, "changes")
        self.assertEqual(len(self.calls), 2 * dev_jobs.MAX_ROUNDS)
        self.assertEqual(job["round"], dev_jobs.MAX_ROUNDS)
        self.assertEqual(job["dev_sessions"], ["dev-1", "dev-2", "dev-3"])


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
