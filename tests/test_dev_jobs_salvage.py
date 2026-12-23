"""Dev jobs that outlive their deadline, and jobs that continue an existing PR (host/lib/devjobs/dev_jobs.py,
host/bin/agent-dev). Real git against a local bare "origin"; fake GitHub, Telegram and agent turns.

- salvage after a timeout / usage limit: commits since the last push are pushed, uncommitted files are
  never committed (only counted), the PR gets a comment (+ a refreshed description after a fix), the
  Telegram failure says what was saved; a review timeout only comments; a failing salvage never
  replaces the job's own error
- --continue: the existing agent/* branch is checked out (no new branch, no first dev round), its open
  PR is reused (by number or by head branch) or created, and review round 1 says it's a continued PR
  with the PR's last comment (a conflicting branch: test_dev_jobs_sync); non-agent/* branches, the
  default branch, forks and closed PRs are refused; agent-dev defaults --task to the earlier job's
"""

import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import support  # (sys.path, env scrub)
from support import notice_sender
from support import FakeGitHub, FakeTelegram

support.stub_boto3()
from devjobs import dev_job_pr, dev_jobs, job_failures, job_queue  # noqa: E402
from test_dev_jobs_sessions import PR_BODY, REVIEW_APPROVE, REVIEW_CHANGES  # noqa: E402

TIMEOUT, LIMITED, RUNNING = "timeout", "limited", "running"


def review_pieces(checkout):
    return sorted(checkout.parent.glob("review-*/piece-*.txt"))


def read_piece(path):
    patch, receipt = path.read_bytes().decode().rsplit("\nReceipt: ", 1)
    return patch, receipt.strip()


def add_receipts(reply, receipts):
    """The fake reviewer normally returns receipts for the pieces it opened."""
    def add(match):
        verdict = json.loads(match[1])
        if not isinstance(verdict, dict) or "verdict" not in verdict or "receipts" in verdict:
            return match[0]
        verdict["receipts"] = receipts
        return "```json\n" + json.dumps(verdict) + "\n```"

    return re.sub(r"```json\s*(\{.*?\})\s*```", add, reply, flags=re.S)


class PatAuth:
    def __init__(self, repo, note):
        self.mode = "pat"

    def git_identity(self):
        return None


class GitJobTest(unittest.TestCase):
    """A clone (~/workspace/r) of a local bare origin with `main`; jobs run through dev_jobs.run_job."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                                           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                                           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
        env.start()
        self.addCleanup(env.stop)
        test = self

        class Runner(dev_jobs.Runner):
            def __init__(self, *a):
                super().__init__(*a)
                test.runner = self

        for name, value in (("WORKSPACE", self.tmp / "workspace"), ("WORKTREES", self.tmp / "worktrees"),
                            ("JOBS_DIR", self.tmp / "jobs"),
                            ("CLI_GUARD_DIR", self.tmp / "guard"), ("GitHubAuth", PatAuth),
                            ("GitHub", FakeGitHub), ("github_repo", lambda d: "owner/repo"), ("Runner", Runner)):
            p = mock.patch.object(dev_jobs, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (("prs", {}), ("by_head", {}), ("comment_text", None), ("fail_comments", False)):
            p = mock.patch.object(FakeGitHub, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(FakeGitHub, "head_sha",
                              side_effect=lambda branch: self.sh(self.origin, "rev-parse", "--verify", branch, check=False))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(os, "killpg", lambda pid, sig: None)
        p.start()
        self.addCleanup(p.stop)
        # A job's end never scans other PRs for conflicts any more (lib/devjobs/pr_sync.py: GitHub webhook, bridge start).
        p = mock.patch("devjobs.pr_sync.scan", side_effect=AssertionError("a job end scanned for PR conflicts"))
        p.start()
        self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        self.origin, self.clone = self.tmp / "origin.git", self.tmp / "workspace/r"
        self.sh(self.tmp, "init", "--quiet", "--bare", "-b", "main", str(self.origin))
        self.sh(self.tmp, "clone", "--quiet", str(self.origin), str(self.clone))
        (self.clone / "f.txt").write_text("base\n")
        self.sh(self.clone, "add", "f.txt")
        self.sh(self.clone, "commit", "--quiet", "-m", "base")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")
        self.steps, self.calls, self.sessions, self.tg = [], [], [], FakeTelegram()

    def sh(self, cwd, *args, check=True):
        return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True).stdout.strip()

    def origin_log(self, ref):
        return self.sh(self.origin, "log", "--format=%s", ref, check=False).splitlines()

    @staticmethod
    def commit(*messages, dirty=0):
        """An agent step: one commit per message (each changes its own file), then `dirty` uncommitted files."""
        def step(cwd):
            for i, msg in enumerate(messages):
                (cwd / f"c{len(list(cwd.glob('c*.txt')))}-{i}.txt").write_text(msg)
                subprocess.run(["git", "add", "-A"], cwd=cwd, check=True)
                subprocess.run(["git", "commit", "--quiet", "-m", msg], cwd=cwd, check=True)
            for i in range(dirty):
                (cwd / f"wip{i}.txt").write_text("half done")
            return cwd
        return step

    def popen(self):
        test = self

        class FakePopen:
            def __init__(self, argv, env=None, **k):
                self.env, self.pid, self.returncode, self.killed = env, 0, 0, False

            def communicate(self, input=None, timeout=None):
                if self.killed:
                    return "", ""
                actions = test.steps[len(test.calls)]
                test.calls.append((input, self.env))
                reply = None
                for action in actions if isinstance(actions, list) else [actions]:
                    if callable(action):
                        action(pathlib.Path(self.env["RA_WORKDIR"]))
                    else:
                        reply = action
                if reply in (TIMEOUT, RUNNING):
                    self.killed = True
                    if reply == TIMEOUT:
                        test.runner.deadline = 0
                    raise subprocess.TimeoutExpired("agent", timeout)
                if reply == LIMITED:
                    return json.dumps({"session_id": "s", "text": "", "error": "usage limit reached",
                                       "limited": True}) + "\n", ""
                # A dict step: the provider_chat line's fields (e.g. {"text", "texts"}, RA_REPLY_TEXTS).
                fields = reply if isinstance(reply, dict) else {"text": reply}
                if self.env["RA_READONLY"]:
                    pieces = review_pieces(pathlib.Path(self.env["RA_WORKDIR"]))
                    if pieces:
                        receipts = [read_piece(path)[1] for path in pieces]
                        fields = dict(fields)
                        fields["text"] = add_receipts(fields["text"], receipts)
                        if "texts" in fields:
                            fields["texts"] = [add_receipts(text, receipts) for text in fields["texts"]]
                return json.dumps({"session_id": f"s{len(test.calls)}", "error": None, **fields}) + "\n", ""
        return FakePopen

    def run_job(self, *, sign=False, **extra):
        job = {"id": "abcdef", "agent": "claude", "repo": "r", "task": "Make the loop count right.",
               "status": "queued", "created": dev_jobs.now_iso(), "chat_id": 1, **extra}
        if sign:
            dev_jobs.queue_job(job)
        fake = self.popen()
        # Only the agent turn is faked (accounts.start_chat); git runs for real.
        def start_chat(agent, account, session, extra, root):
            self.sessions.append(session)
            return fake([], env=extra)

        with mock.patch.object(dev_jobs.accounts, "start_chat", start_chat):
            dev_jobs.run_job(job, notice_sender(self.tg), None)
        self.gh = FakeGitHub.last
        return json.loads((self.tmp / f"jobs/{job['id']}.json").read_text())

    def telegram_failure(self):
        (msg,) = [m for m in self.tg.texts() if "failed" in m.splitlines()[0]]
        return msg

    def assert_actions(self, job, action, *expected):
        actual = [(ev["outcome"], ev["reason"], ev["meta"]) for ev in support.agent_actions(f"dev_job.{action}")
                  if ev["trace_id"] == job["trace_id"]]
        self.assertEqual(actual, [(outcome, reason, dict(meta, job_id="abcdef")) for outcome, reason, meta in expected])


@unittest.skipUnless(shutil.which("git"), "needs git")
class ControlTest(GitJobTest):
    def request(self, timing):
        def step(cwd):
            self.assertIsNone(job_queue.request_control("abcdef", timing)[1])
        return step

    def test_after_round_during_review_keeps_findings_without_another_fix(self):
        self.steps = [[self.commit("first"), PR_BODY.format(what="first")],
                      [self.request("after-round"), "Missing verdict."], REVIEW_CHANGES]
        job = self.run_job(max_rounds=5, scope=["*.txt"])
        self.assertEqual([bool(env["RA_READONLY"]) for _, env in self.calls], [False, True, True])
        self.assertEqual((job["status"], job["completed_rounds"]), ("done", 1))
        self.assertTrue(job["review_published"])
        self.assertEqual(dev_jobs.dev_job_gates.held_leases([job], {}), [job])
        self.assertEqual(self.runner.loop.phase, "stopped")
        self.assertIn("stopped after round 1", dev_jobs.describe(job))
        self.assertIn("Stopped after round 1 as requested.", self.tg.texts()[-1])
        self.assertIn(job["pr_url"], self.tg.texts()[-1])
        self.assertIn(job["open_findings"][0]["issue"], self.tg.texts()[-1])
        self.assert_actions(job, "cancel", ("ok", "requested", {"timing": "after-round"}),
                            ("ok", "applied", {"timing": "after-round"}))

    def test_after_round_during_fix_publishes_and_reviews_that_fix(self):
        self.steps = [[self.commit("first"), PR_BODY.format(what="first")], REVIEW_CHANGES,
                      [self.request("after-round"), self.commit("fix"), PR_BODY.format(what="fix")], REVIEW_CHANGES]
        job = self.run_job(max_rounds=5)
        self.assertEqual((job["status"], job["completed_rounds"], len(self.calls)), ("done", 2, 4))
        self.assertEqual(self.origin_log(job["branch"])[0], "fix")
        self.assertEqual(job["published_round"], 2)

    def test_after_round_preserves_approval_and_the_merge_notice(self):
        self.steps = [[self.commit("first"), PR_BODY.format(what="first")], [self.request("after-round"), REVIEW_APPROVE]]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"], len(self.calls)), ("done", "approve", 2))
        self.assertIn("Stopped after round 1 as requested.", self.tg.texts()[-1])
        self.assertIn("Merge, then /deploy.", self.tg.texts()[-1])

    def test_now_interrupts_a_fix_and_keeps_only_committed_work(self):
        self.steps = [[self.commit("first"), PR_BODY.format(what="first")], REVIEW_CHANGES,
                      [self.commit("local", dirty=1), self.request("after-round"), self.request("now"), RUNNING]]
        with mock.patch.object(os, "killpg") as kill:
            job = self.run_job(max_rounds=5)
        self.assertEqual(kill.call_args_list, [mock.call(0, signal.SIGTERM), mock.call(0, signal.SIGKILL)])
        self.assertEqual((job["status"], len(self.calls)), ("cancelled", 3))
        self.assertEqual(self.origin_log(job["branch"])[0], "first")
        self.assertEqual(self.sh(self.clone, "log", "-1", "--format=%s", job["branch"]), "local")
        self.assertFalse((self.tmp / "worktrees/abcdef").exists())
        self.assertFalse(dev_jobs.cancelled(job["id"]))
        self.assertFalse(dev_jobs.active_ids())
        self.assertIn(job["pr_url"], self.tg.texts()[-1])
        self.assert_actions(job, "push", ("ok", None, {"stage": "initial"}))

    def test_now_interrupts_review_without_publication_or_retry(self):
        self.steps = [[self.commit("first"), PR_BODY.format(what="first")], [self.request("now"), RUNNING]]
        with mock.patch.object(os, "killpg") as kill:
            job = self.run_job()
        self.assertEqual(kill.call_args_list, [mock.call(0, signal.SIGTERM), mock.call(0, signal.SIGKILL)])
        self.assertEqual((job["status"], len(self.calls)), ("cancelled", 2))
        self.assertFalse(self.gh.comments())
        self.assertIn(job["pr_url"], self.tg.texts()[-1])

    def test_now_during_review_verification_skips_the_comment(self):
        verify = dev_jobs.Runner.verify_pr

        def interrupt(runner, stage, pr=None):
            if stage == "publish":
                self.request("now")(runner.dev_dir)
            return verify(runner, stage, pr)

        self.steps = [[self.commit("first"), PR_BODY.format(what="first")], REVIEW_CHANGES]
        with mock.patch.object(dev_jobs.Runner, "verify_pr", interrupt):
            job = self.run_job()
        self.assertEqual((job["status"], len(self.calls)), ("cancelled", 2))
        self.assertFalse(self.gh.comments())

    def test_now_at_usage_limit_prevents_salvage_even_without_a_hint(self):
        def remove_hint(cwd):
            (self.tmp / "jobs/abcdef.cancel").unlink()
        self.steps = [[self.commit("local"), self.request("now"), remove_hint, LIMITED]]
        # The stop lands after the final live poll but before salvage.
        with mock.patch.object(dev_jobs, "immediate_stop", return_value=False):
            job = self.run_job()
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(self.origin_log(job["branch"]), [])
        self.assert_actions(job, "push")

    def test_now_during_push_leaves_the_remote_commit_and_skips_opening_a_pr(self):
        git = dev_jobs.git

        def push(cwd, *args, **kw):
            if args[0] == "push":
                self.request("now")(cwd)
            return git(cwd, *args, **kw)

        self.steps = [[self.commit("first"), PR_BODY.format(what="first")]]
        with mock.patch.object(dev_jobs, "git", push):
            job = self.run_job()
        self.assertEqual((job["status"], len(self.calls)), ("cancelled", 1))
        self.assertEqual(self.origin_log(job["branch"])[0], "first")
        self.assertFalse(self.gh.created_prs)

    def test_now_interrupts_dev_even_if_the_hint_disappears_and_term_is_ignored(self):
        def interrupt(cwd):
            self.request("now")(cwd)
            (self.tmp / "jobs/abcdef.cancel").unlink()
            proc = mock.Mock(returncode=None)
            proc.communicate.side_effect = [subprocess.TimeoutExpired("agent", 2),
                                            subprocess.TimeoutExpired("agent", 10), ("", "")]
            with (mock.patch.object(dev_jobs, "time", mock.Mock(monotonic=mock.Mock(side_effect=[0, 11]))),
                  mock.patch.object(os, "killpg") as kill, self.assertRaises(dev_jobs.Cancelled)):
                self.runner.wait_killable(proc)
            self.assertEqual(kill.call_args_list, [mock.call(proc.pid, signal.SIGTERM),
                                                   mock.call(proc.pid, signal.SIGKILL)])
        self.steps = [[self.commit("local"), interrupt, "done"]]
        job = self.run_job()
        self.assertEqual(job["status"], "cancelled")
        self.assert_actions(job, "push")

    def test_forged_stop_and_unverified_stop_never_signal_the_process(self):
        def forged(cwd):
            (self.tmp / "jobs/abcdef.cancel").write_text('"now"')
            for reply in (({"rounds": None}, None, False), (None, "no", True), (None, "down", False)):
                proc = mock.Mock()
                proc.communicate.side_effect = [subprocess.TimeoutExpired("agent", 2), ("done", "")]
                with (mock.patch.object(os, "killpg") as kill,
                      mock.patch.object(support.turn_record, "control_job", return_value=reply)):
                    self.assertEqual(self.runner.wait_killable(proc), ("done", ""))
                kill.assert_not_called()
        self.steps = [[self.commit("first"), forged, PR_BODY.format(what="first")], REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))

    def test_replace_after_current_review_and_consume_only_roots_value(self):
        def change(cwd):
            message, error = job_queue.request_control("abcdef", 1)
            self.assertIsNone(error)
            self.assertIn("1 round", message)
            self.assertIn("Rounds requested: 1", dev_jobs.describe(dev_jobs.load_job("abcdef")))
            (self.tmp / "jobs/abcdef.rounds").write_text("5")
        self.steps = [[self.commit("first"), PR_BODY.format(what="first")], [change, "Missing verdict."],
                      REVIEW_CHANGES, [self.commit("fix"), PR_BODY.format(what="fixed")], REVIEW_CHANGES]
        job = self.run_job(max_rounds=1)
        self.assertEqual([bool(env["RA_READONLY"]) for _, env in self.calls], [False, True, True, False, True])
        self.assertEqual((job["status"], job.get("completed_rounds")), ("done", 2))
        self.assertEqual(self.runner.loop.phase, "exhausted")
        self.assert_actions(job, "rounds", ("ok", "requested", {"rounds": 1}), ("ok", "applied", {"rounds": 1}))

    def test_shorten_during_dev_keeps_the_next_review_and_the_same_scope(self):
        def change(cwd):
            self.assertIsNone(job_queue.request_control("abcdef", 1)[1])
            self.assertEqual(dev_jobs.load_job("abcdef")["lease"], ["*.txt"])
            (self.tmp / "jobs/abcdef.rounds").unlink()
        self.steps = [[self.commit("first"), change, PR_BODY.format(what="first")], REVIEW_CHANGES]
        job = self.run_job(max_rounds=5, scope=["*.txt"])
        self.assertEqual((job["status"], job.get("round"), job["lease"]), ("done", 1, ["*.txt"]))
        self.assertIn("done with findings", self.tg.texts()[-1])
        self.assertIn(job["pr_url"], self.tg.texts()[-1])
        self.assertIn(job["open_findings"][0]["issue"], self.tg.texts()[-1])

    def test_owner_stop_prevents_a_verdict_retry(self):
        def stop(cwd):
            self.assertIsNone(job_queue.request_control("abcdef", "stop")[1])
            (self.tmp / "jobs/abcdef.cancel").unlink()
        self.steps = [[self.commit("first"), PR_BODY.format(what="first")], [stop, "Missing verdict."]]
        job = self.run_job(max_rounds=5)
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(len(self.calls), 2)

    def test_owner_stop_finishes_review_and_keeps_lease(self):
        def stop(cwd):
            self.assertIn("stopping", dev_jobs.request_cancel("abcdef"))
            live = dev_jobs.load_job("abcdef")
            self.assertEqual(live["status"], "running")
            self.assertIn("Stopping after", dev_jobs.describe(live))
            (self.tmp / "jobs/abcdef.cancel").unlink()
            proc = mock.Mock(returncode=None)
            proc.communicate.side_effect = [subprocess.TimeoutExpired("agent", 1), ("done", "")]
            with mock.patch.object(os, "killpg") as kill:
                self.assertEqual(self.runner.wait_killable(proc), ("done", ""))
                kill.assert_not_called()
        self.steps = [[self.commit("first"), PR_BODY.format(what="first")], [stop, REVIEW_CHANGES]]
        job = self.run_job(max_rounds=5, scope=["*.txt"])
        self.assertEqual((job["status"], job.get("completed_rounds")), ("cancelled", 1))
        self.assertTrue(job["review_published"])
        self.assertEqual(dev_jobs.dev_job_gates.held_leases([job], {}), [job])
        self.assertIn(job["pr_url"], self.tg.texts()[-1])


class LifecycleTraceTest(GitJobTest):
    def test_new_job_links_origin_start_push_pr_review_and_completion(self):
        self.steps = [[self.commit("private commit text"), PR_BODY.format(what="private PR text")], REVIEW_APPROVE]
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": "t_abcdef0123456789"}):
            job = self.run_job(sign=True)
        self.assert_actions(job, "start", ("ok", None, {"origin_trace_id": "t_abcdef0123456789"}))
        self.assert_actions(job, "push", ("ok", None, {"stage": "initial"}))
        self.assert_actions(job, "open_pr", ("ok", None, {"pr": 7}))
        self.assert_actions(job, "publish_review", ("ok", None, {"pr": 7, "round": "1"}))
        self.assert_actions(job, "comment")
        self.assert_actions(job, "state", ("ok", None, {"status": "done"}))
        self.assert_actions(job, "delete_local_branch", ("ok", None, {}))

    def test_failed_push_keeps_the_local_branch(self):
        self.steps = [[self.commit("private text"), PR_BODY.format(what="x")]]
        hook = self.origin / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\necho private output >&2\nexit 1\n")
        hook.chmod(0o755)
        job = self.run_job()
        self.assertEqual(job["status"], "failed")
        self.assert_actions(job, "push", ("error", "git_error", {"stage": "initial"}))
        self.assert_actions(job, "open_pr")
        self.assert_actions(job, "state", ("error", "job_failed", {"status": "failed"}))
        self.assert_actions(job, "delete_local_branch", ("refused", "unpushed_commits", {}))

    def test_failed_pr_open_is_recorded_after_a_successful_push(self):
        self.steps = [[self.commit("the change"), PR_BODY.format(what="x")]]
        with mock.patch.object(FakeGitHub, "open_pr", side_effect=RuntimeError("private GitHub error")):
            job = self.run_job()
        self.assertEqual(job["status"], "failed")
        self.assert_actions(job, "push", ("ok", None, {"stage": "initial"}))
        self.assert_actions(job, "open_pr", ("error", "github_error", {}))
        self.assert_actions(job, "state", ("error", "job_failed", {"status": "failed"}))


@unittest.skipUnless(shutil.which("git"), "needs git")
class SalvageTest(GitJobTest):
    def test_timeout_in_a_fix_round_pushes_its_commits_and_tells_the_pr(self):
        self.steps = [[self.commit("first try"), PR_BODY.format(what="first try")], REVIEW_CHANGES,
                      [self.commit("fix a", "fix b", dirty=2), TIMEOUT]]
        job = self.run_job()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "job took longer than 120 min")
        branch = job["branch"]
        self.assertEqual(self.origin_log(branch)[:3], ["fix b", "fix a", "first try"])
        # Uncommitted work is never committed for the agent: it's not on origin, only counted.
        files = self.sh(self.origin, "ls-tree", "--name-only", branch).split()
        self.assertFalse([f for f in files if f.startswith("wip")])
        (comment,) = [c for c in self.gh.comments() if "Dev job" in c]
        for text in ("Timed out during fix round 1 after review round 1", f"Pushed 2 commit(s) to {branch}.",
                     "2 uncommitted file(s) discarded.", "agent-dev start --repo r --continue 7",
                     "Last review findings (round 1)", "off-by-one in loop"):
            self.assertIn(text, comment)
        (_, number, body), = [c for c in self.gh.calls if c[0] == "update_pr_body"]
        self.assertEqual(number, 7)
        self.assertTrue(body.startswith("> ⚠️ Dev job abcdef timed out during fix round 1: 2 commit(s)"))
        self.assertIn("- first try", body)
        msg = self.telegram_failure()
        for text in ("Reason: job took longer than 120 min", "Salvaged: Pushed 2 commit(s)",
                     "Comment posted on the PR.", "Link: https://github.com/owner/repo/pull/7", "--continue 7"):
            self.assertIn(text, msg)
        # Everything is on origin, so cleanup drops the local branch.
        self.assertNotIn(branch, self.sh(self.clone, "branch", "--format=%(refname:short)").split())
        self.assert_actions(job, "push", ("ok", None, {"stage": "initial"}), ("ok", None, {"stage": "salvage"}))
        self.assert_actions(job, "comment", ("ok", None, {"stage": "salvage", "pr": 7}))
        self.assert_actions(job, "update_pr_body", ("ok", None, {"stage": "salvage", "pr": 7}))
        self.assert_actions(job, "state", ("error", "timeout", {"status": "failed"}))

    def test_timeout_with_nothing_new_says_so(self):
        self.steps = [[self.commit("first try"), PR_BODY.format(what="x")], REVIEW_CHANGES, [TIMEOUT]]
        self.run_job()
        (comment,) = [c for c in self.gh.comments() if "Dev job" in c]
        self.assertIn("Nothing new to push.", comment)
        self.assertNotIn("uncommitted", comment)
        self.assertFalse([c for c in self.gh.calls if c[0] == "update_pr_body"])

    def test_timeout_in_a_review_only_comments(self):
        self.steps = [[self.commit("first try"), PR_BODY.format(what="x")], REVIEW_CHANGES,
                      [self.commit("fix a"), PR_BODY.format(what="fixed")], TIMEOUT]
        job = self.run_job()
        comment = self.gh.comments()[-1]
        self.assertIn("Timed out during review round 2", comment)
        self.assertIn("Last review findings (round 1)", comment)
        self.assertNotIn("Pushed", comment)
        self.assertEqual(len([c for c in self.gh.calls if c[0] == "update_pr_body"]), 1)  # the fix round's own
        self.assertEqual(self.origin_log(job["branch"])[0], "fix a")

    def test_timeout_in_the_first_dev_round_pushes_the_branch_without_a_pr(self):
        self.steps = [[self.commit("half the task"), TIMEOUT]]
        job = self.run_job()
        self.assertEqual(self.origin_log(job["branch"]), ["half the task", "base"])
        self.assertFalse([c for c in self.gh.calls if c[0] in ("open_pr", "comment")])
        self.assertEqual(job["compare_url"], f"https://github.com/owner/repo/compare/main...{job['branch']}")
        msg = self.telegram_failure()
        self.assertIn("Salvaged: Pushed 1 commit(s)", msg)
        self.assertIn(f"--continue {job['branch']}", msg)

    def test_usage_limit_mid_fix_is_salvaged_too(self):
        self.steps = [[self.commit("first try"), PR_BODY.format(what="x")], REVIEW_CHANGES,
                      [self.commit("fix a"), LIMITED]]
        job = self.run_job()
        self.assertIn("usage limit", job["error"])
        self.assertEqual(self.origin_log(job["branch"])[0], "fix a")
        (comment,) = [c for c in self.gh.comments() if "Dev job" in c]
        self.assertIn("Stopped at the usage limit during fix round 1", comment)

    def test_salvage_failures_never_mask_the_error(self):
        FakeGitHub.fail_comments = True
        self.steps = [[self.commit("first try"), PR_BODY.format(what="x")], REVIEW_CHANGES,
                      [self.commit("fix a"), TIMEOUT]]
        with mock.patch.object(dev_jobs.Runner, "push_unpushed", side_effect=dev_jobs.JobError("push refused")):
            job = self.run_job()
        self.assertEqual((job["status"], job["error"]), ("failed", "job took longer than 120 min"))
        msg = self.telegram_failure()
        self.assertIn("Reason: job took longer than 120 min", msg)
        self.assertIn("Couldn't push", msg)
        # The unpushed fix stays in the clone's local branch.
        self.assertIn(job["branch"], self.sh(self.clone, "branch", "--format=%(refname:short)").split())
        log = (self.tmp / "jobs/abcdef.log").read_text()
        self.assertIn("salvage push failed: push refused", log)
        self.assertIn("couldn't comment on the PR", log)

    def test_a_crashing_salvage_never_masks_the_error(self):
        self.steps = [[self.commit("first try"), TIMEOUT]]
        with mock.patch.object(dev_jobs.Runner, "salvage", side_effect=RuntimeError("boom")):
            job = self.run_job()
        self.assertEqual(job["error"], "job took longer than 120 min")
        self.assertIn("Reason: job took longer than 120 min", self.telegram_failure())
        self.assertIn("salvage failed: boom", (self.tmp / "jobs/abcdef.log").read_text())

    def test_other_failures_are_not_salvaged(self):
        self.steps = [["I found nothing to change."]]
        job = self.run_job()
        self.assertIn("made no commits", job["error"])
        self.assertNotIn("Salvaged", self.telegram_failure())


@unittest.skipUnless(shutil.which("git"), "needs git")
class ContinueTest(GitJobTest):
    BRANCH = "agent/old-work-xyz123"

    def setUp(self):
        super().setUp()
        self.sh(self.clone, "switch", "--quiet", "-c", self.BRANCH)
        (self.clone / "g.txt").write_text("earlier job\n")
        self.sh(self.clone, "add", "g.txt")
        self.sh(self.clone, "commit", "--quiet", "-m", "earlier work")
        self.sh(self.clone, "push", "--quiet", "origin", self.BRANCH)
        self.sh(self.clone, "switch", "--quiet", "main")
        self.sh(self.clone, "branch", "--quiet", "-D", self.BRANCH)
        old = {"id": "xyz123", "task": "Old task."}
        self.pr = {"number": 49, "state": "open", "html_url": "https://github.com/owner/repo/pull/49",
                   "head": {"ref": self.BRANCH, "repo": {"full_name": "owner/repo"}}, "base": {"ref": "main"},
                   "body": dev_jobs.pr_body(PR_BODY.format(what="earlier work"), old)}
        FakeGitHub.prs = {49: self.pr}
        FakeGitHub.comment_text = "**Reviewer agent, round 2/3: 🔁 Changes requested**\n\n1. [major] g.txt: wrong"

    def test_now_during_branch_lookup_prevents_pr_creation_or_comment(self):
        for jid, pr in (("new001", None), ("old001", self.pr)):
            def lookup(branch, jid=jid, pr=pr):
                self.assertIsNone(job_queue.request_control(jid, "now")[1])
                return pr

            with self.subTest(job=jid), mock.patch.object(FakeGitHub, "open_pr_for", side_effect=lookup) as find:
                job = self.run_job(id=jid, continues={"branch": self.BRANCH})
                find.assert_called_once_with(self.BRANCH)
                self.assertEqual(job["status"], "cancelled")
                self.assertFalse(self.gh.created_prs)
                self.assertFalse(self.gh.comments())
                self.assertFalse(self.calls)

    def test_now_during_failed_creation_records_the_attempt_without_a_retry(self):
        def create(*args):
            self.assertIsNone(job_queue.request_control("abcdef", "now")[1])
            raise RuntimeError("lost response")

        with (mock.patch.object(FakeGitHub, "open_pr", side_effect=create),
              mock.patch.object(FakeGitHub, "open_pr_for", return_value=None) as lookup):
            job = self.run_job(continues={"branch": self.BRANCH})
        lookup.assert_called_once_with(self.BRANCH)
        self.assertEqual(job["status"], "cancelled")
        self.assert_actions(job, "open_continued_pr", ("error", "github_error", {}))

    def test_owner_continuation_keeps_lineage_but_gets_its_own_budget(self):
        self.steps = [REVIEW_CHANGES]
        first = self.run_job(continues={"pr": 49}, max_rounds=1)
        self.assertEqual((first["loop_id"], self.runner.loop.phase), ("abcdef", "exhausted"))
        self.calls.clear()
        self.steps = [REVIEW_CHANGES]
        # A review takes minutes; finish it after the first job (review-only jobs have no lease tie-break).
        with mock.patch.object(dev_jobs, "now_iso", return_value="2099-01-01T00:00:00Z"):
            independent = self.run_job(id="review", continues={"pr": 49}, review_only=True)
        self.assertEqual(independent["loop_id"], "review")
        self.calls.clear()
        FakeGitHub.by_head = {self.BRANCH: self.pr}
        self.steps = [[self.commit("fix"), PR_BODY.format(what="fix")], REVIEW_APPROVE]
        job = self.run_job(id="second", continues={"branch": self.BRANCH}, max_rounds=3)
        self.assertEqual((job["loop_id"], job["review_rounds"], job["completed_rounds"]), ("abcdef", 3, 1))
        self.assertEqual([bool(env["RA_READONLY"]) for _, env in self.calls], [False, True])
        self.assertEqual(self.runner.loop.active_job, "second")

    def test_one_round_fixes_matching_review_with_owner_guidance_then_reviews(self):
        self.steps = [REVIEW_CHANGES]
        first = self.run_job(continues={"pr": 49}, review_only=True)
        self.assertTrue(first.get("open_findings"))
        self.calls.clear()
        self.steps = [[self.commit("fix"), PR_BODY.format(what="fix")], REVIEW_APPROVE]
        job = self.run_job(id="second", continues={"pr": 49}, task="Also handle zero.", max_rounds=1)
        self.assertEqual((job["status"], job.get("verdict"), job.get("round")), ("done", "approve", 1))
        self.assertEqual([bool(env["RA_READONLY"]) for _, env in self.calls], [False, True])
        self.assertIn("Also handle zero.", self.calls[0][0])
        self.assertIn(first["open_findings"][0]["issue"], self.calls[0][0])

    def test_edited_or_rejected_review_record_cannot_supply_a_fix(self):
        self.steps = [REVIEW_CHANGES]
        prior = self.run_job(continues={"pr": 49}, max_rounds=1)
        prior["open_findings"][0]["issue"] = "invented finding"
        dev_jobs.save_job(prior)
        for jid in ("second", "third1"):
            if jid == "third1":
                rejected = dict(prior, id="badjob", status="queued")
                dev_jobs.save_job(rejected)
                self.assertFalse(dev_jobs.root_checked(rejected, None, None))
                self.assertEqual(dev_jobs.load_job("badjob")["status"], "failed")
                for old in ("abcdef", "second"):
                    (self.tmp / f"jobs/{old}.json").unlink()
            self.calls.clear()
            self.steps = [REVIEW_APPROVE]
            job = self.run_job(id=jid, continues={"pr": 49}, max_rounds=1)
            self.assertEqual(job.get("verdict"), "approve", job.get("error"))
            self.assertTrue(self.calls[0][1]["RA_READONLY"])
            self.assertNotIn("invented finding", self.calls[0][0])

    def test_moved_head_starts_with_review(self):
        self.steps = [REVIEW_CHANGES]
        self.run_job(continues={"pr": 49}, max_rounds=1)
        self.sh(self.clone, "fetch", "origin", self.BRANCH)
        self.sh(self.clone, "switch", "-c", self.BRANCH, "FETCH_HEAD")
        self.commit("external change")(self.clone)
        self.sh(self.clone, "push", "origin", self.BRANCH)
        self.sh(self.clone, "switch", "main")
        self.calls.clear()
        self.steps = [REVIEW_APPROVE]
        job = self.run_job(id="second", continues={"pr": 49}, max_rounds=1)
        self.assertEqual((job["status"], job.get("verdict")), ("done", "approve"))
        self.assertTrue(self.calls[0][1]["RA_READONLY"])
        self.assertEqual((job["loop_id"], len(self.calls)), ("abcdef", 1))

    def test_continue_a_pr_reuses_it_and_starts_with_a_review(self):
        self.steps = [REVIEW_APPROVE]
        job = self.run_job(continues={"pr": 49})
        self.assertEqual(job["status"], "done")
        self.assertEqual((job["branch"], job["pr_number"], job["pr_url"]), (self.BRANCH, 49, self.pr["html_url"]))
        self.assertEqual(job["continues"], {"pr": 49})
        self.assertFalse([c for c in self.gh.calls if c[0] == "open_pr"])
        (ask, env), = self.calls  # no dev round: the first turn is the reviewer's
        self.assertEqual(env["RA_READONLY"], "1")
        for text in ("This is a continued PR: branch `agent/old-work-xyz123` (PR #49)",
                     "Last comment on the PR:\n**Reviewer agent, round 2/3", "g.txt: wrong",
                     "Current PR description:\n## Why", "- earlier work", "Make the loop count right."):
            self.assertIn(text, ask)
        self.assertNotIn("Opened by the remote-agent", ask)  # the old footer isn't part of the description
        self.assertNotIn("conflicts", ask)
        comments = self.gh.comments()
        self.assertIn("Dev job abcdef continues this PR", comments[0])
        self.assertIn("round 1/3: ✅ Approve", comments[1])
        self.assertIn("Continues: #49", self.tg.texts()[0])
        self.assertIn("· continues #49", dev_jobs.describe(job))
        self.assertIn("continues #49", dev_jobs.jobs_summary())
        self.assert_actions(job, "open_pr")
        self.assert_actions(job, "open_continued_pr")
        self.assert_actions(job, "comment", ("ok", None, {"stage": "continue", "pr": 49}))
        self.assert_actions(job, "publish_review", ("ok", None, {"pr": 49, "round": "1"}))

    def test_fix_rounds_push_to_the_continued_branch(self):
        self.steps = [REVIEW_CHANGES, [self.commit("fix it"), "Fixed.\n\n" + PR_BODY.format(what="fixed")],
                      REVIEW_APPROVE]
        job = self.run_job(continues={"pr": 49})
        self.assertEqual(job["status"], "done")
        self.assertEqual(self.origin_log(self.BRANCH)[:2], ["fix it", "earlier work"])
        (_, number, body), = [c for c in self.gh.calls if c[0] == "update_pr_body"]
        self.assertEqual(number, 49)
        self.assertEqual(body.count("Opened by the remote-agent"), 1)
        self.assertEqual(self.sh(self.origin, "branch", "--format=%(refname:short)").split(), [self.BRANCH, "main"])
        self.assert_actions(job, "push", ("ok", None, {"stage": "fix"}))
        self.assert_actions(job, "update_pr_body", ("ok", None, {"stage": "fix", "pr": 49}))

    def test_continued_review_gets_followups_even_with_an_unrelated_last_comment(self):
        finding = {"severity": "followup", "file": "g.txt", "line": 1,
                   "issue": "A late webhook could be missed."}
        self.pr["body"] = dev_job_pr.add_followups(self.pr["body"], [finding])
        FakeGitHub.comment_text = "Owner: Ready for another look."
        self.steps = ["```json\n" + json.dumps({"verdict": "approve", "findings": [finding]}) + "\n```"]
        job = self.run_job(continues={"pr": 49})
        self.assertEqual((job["status"], job["verdict"], job["followups"]), ("done", "approve", 1))
        self.assertIn(FakeGitHub.comment_text, self.calls[0][0])
        self.assertIn(f"- g.txt:1: {finding['issue']}", self.calls[0][0])
        self.assertEqual(self.gh.bodies(), [])

    def test_continue_a_branch_finds_its_open_pr(self):
        FakeGitHub.by_head = {self.BRANCH: self.pr}
        self.steps = [REVIEW_APPROVE]
        job = self.run_job(continues={"branch": self.BRANCH})
        self.assertEqual(job["continues"], {"branch": self.BRANCH})
        self.assertIn(("open_pr_for", self.BRANCH), self.gh.calls)
        self.assertFalse([c for c in self.gh.calls if c[0] == "open_pr"])
        self.assertTrue(job["review_published"])
        self.assertIn("round 1/3: ✅ Approve", self.gh.comments()[-1])

    def test_continue_refuses_prs_targeting_a_nondefault_branch(self):
        self.sh(self.clone, "switch", "--quiet", "-c", self.BRANCH, f"origin/{self.BRANCH}")
        self.sh(self.clone, "commit", "--quiet", "--allow-empty", "-m", "unpublished work")
        local = self.sh(self.clone, "rev-parse", "HEAD")
        self.sh(self.clone, "switch", "--quiet", "main")
        self.pr["base"]["ref"] = "release"
        FakeGitHub.by_head = {self.BRANCH: self.pr}
        for idx, cont in enumerate(({"pr": 49}, {"branch": self.BRANCH})):
            with self.subTest(continues=cont), mock.patch.object(dev_jobs.tracing, "write_action") as trace:
                job = self.run_job(id=f"test{idx}a", continues=cont)
                self.assertEqual(job["status"], "failed")
                self.assertEqual(job["pr_url"], self.pr["html_url"])
                self.assertIn("PR #49 must target main.", job["error"])
                self.assertEqual(self.calls, [])
                self.assertFalse([c for c in self.gh.calls if c[0] in ("open_pr", "comment")])
                trace.assert_any_call("dev_job", "dev_job.verify_pr", "error", "pr_base_mismatch",
                                      job["trace_id"], job_id=job["id"], pr=49, stage="continue")
        self.assertNotIn("Merge, then /deploy.", "\n".join(self.tg.texts()))
        self.assertEqual(self.origin_log(self.BRANCH)[0], "earlier work")
        self.assertEqual(self.sh(self.clone, "rev-parse", self.BRANCH), local)

    def test_continue_a_branch_opens_a_pr_before_review_and_refreshes_its_body(self):
        def check_pr(_cwd):
            saved = dev_jobs.load_job("abcdef")
            self.assertEqual((saved["pr_number"], self.runner.pr_number), (7, 7))
            self.assertEqual(saved["pr_url"], "https://github.com/owner/repo/pull/7")
            self.assertEqual(FakeGitHub.last.calls[-1][0], "open_pr")

        self.steps = [[check_pr, REVIEW_CHANGES], [self.commit("fix it"), PR_BODY.format(what="fixed")],
                      REVIEW_APPROVE]
        with mock.patch.object(dev_jobs.tracing, "write_action") as trace:
            job = self.run_job(continues={"branch": self.BRANCH})
        self.assertEqual(job["status"], "done")
        self.assertTrue(job["review_published"])
        (_, head, base, title, body), = [c for c in self.gh.calls if c[0] == "open_pr"]
        self.assertEqual((head, base, title), (self.BRANCH, "main", job["task"]))
        for snippet in (self.BRANCH, "earlier work", "g.txt", job["task"], "Earlier validation is unverified."):
            self.assertIn(snippet, body)
        self.assertIn("Current PR description:", self.calls[0][0])
        self.assertIn("earlier work", self.calls[0][0])
        self.assertEqual(self.calls[0][1]["RA_READONLY"], "1")
        self.assertEqual([c[1] for c in self.gh.calls if c[0] == "comment"], [7, 7])
        self.assertIn("round 1/3: 🔁 Changes requested", self.gh.comments()[0])
        self.assertIn("round 2/3: ✅ Approve", self.gh.comments()[1])
        (number, updated), = self.gh.bodies()
        self.assertEqual(number, 7)
        self.assertIn("- fixed", updated)
        self.assertIn("Merge, then /deploy.", self.tg.texts()[-1])
        trace.assert_any_call("dev_job", "dev_job.open_continued_pr", "ok", trace_id=job["trace_id"],
                              job_id=job["id"], reused=False)
        trace.assert_any_call("dev_job", "dev_job.publish_review", "ok", trace_id=job["trace_id"],
                              job_id=job["id"], round="2", pr=7)
        trace.assert_any_call("dev_job", "dev_job.verify_pr", "ok", None, job["trace_id"],
                              job_id=job["id"], pr=7, stage="final")

    def test_open_pr_race_reuses_the_pr_found_after_creation_error(self):
        self.steps = [REVIEW_APPROVE]
        with mock.patch.object(FakeGitHub, "open_pr_for", side_effect=[None, self.pr]) as lookup, \
                mock.patch.object(FakeGitHub, "open_pr", side_effect=RuntimeError("422 already exists")) as create:
            job = self.run_job(continues={"branch": self.BRANCH})
        self.assertEqual(lookup.call_args_list, [mock.call(self.BRANCH), mock.call(self.BRANCH)])
        create.assert_called_once()
        self.assertEqual((job["status"], job["pr_number"], job["pr_url"]), ("done", 49, self.pr["html_url"]))
        self.assertEqual(self.gh.calls[-2][:2], ("comment", 49))
        self.assertIn("earlier work", self.calls[0][0])

    def test_failed_pr_creation_preserves_the_branch_and_can_be_retried(self):
        with mock.patch.object(FakeGitHub, "open_pr", side_effect=RuntimeError("403 access denied")) as create, \
                mock.patch.object(dev_jobs.tracing, "write_action") as trace:
            job = self.run_job(continues={"branch": self.BRANCH})
        create.assert_called_once()
        self.assertEqual(job["status"], "failed")
        self.assertNotIn("pr_url", job)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.origin_log(self.BRANCH)[0], "earlier work")
        msg = self.telegram_failure()
        for snippet in ("Could not open the PR on GitHub", "403 access denied", job["compare_url"],
                        f"--continue {self.BRANCH}"):
            self.assertIn(snippet, msg)
        self.assertNotIn("Merge, then /deploy.", msg)
        trace.assert_any_call("dev_job", "dev_job.open_continued_pr", "error", "github_error", job["trace_id"],
                              job_id=job["id"])

        self.steps = [REVIEW_APPROVE]
        resumed = self.run_job(id="ghijkl", continues={"branch": self.BRANCH})
        self.assertEqual((resumed["status"], resumed["pr_number"]), ("done", 7))
        self.assertEqual(self.origin_log(self.BRANCH)[0], "earlier work")

    def test_failed_approval_publication_links_pr_without_merge_prompt(self):
        self.steps = [REVIEW_CHANGES, [self.commit("fix it"), PR_BODY.format(what="fixed")], REVIEW_APPROVE]
        comment = FakeGitHub.comment

        def publish(gh, number, body, *, commit_id=None):
            if "✅ Approve" in body:
                raise RuntimeError("502 publishing review")
            return comment(gh, number, body, commit_id=commit_id)

        with mock.patch.object(FakeGitHub, "comment", publish), \
                mock.patch.object(dev_jobs.tracing, "write_action") as trace, \
                mock.patch.dict(support.SIGNED_COPIES, clear=True):
            job = self.run_job(sign=True, continues={"branch": self.BRANCH})
            with mock.patch.object(job_failures.accounts, "require_logged_in"):
                retry = job_failures.retry(job["id"])
            new = dev_jobs.load_job(dev_jobs.load_job(job["id"])["retried_as"])
            self.assertIn("queued", retry)
            self.assertEqual((new["status"], new["retry_of"], new["continues"]),
                             ("queued", job["id"], {"branch": self.BRANCH}))
            self.assertEqual(support.SIGNED_COPIES[new["id"]]["job"]["continues"], new["continues"])
        self.assertEqual((job["status"], job["pr_number"]), ("failed", 7))
        self.assertFalse(job["review_published"])
        self.assertIn("Changes requested", self.gh.comments()[0])
        self.assertEqual(self.origin_log(self.BRANCH)[0], "fix it")
        msg = self.telegram_failure()
        for snippet in ("Could not publish review round 2 to GitHub", "502 publishing review",
                        job["pr_url"], "--continue 7"):
            self.assertIn(snippet, msg)
        self.assertNotIn("Merge, then /deploy.", "\n".join(self.tg.texts()))
        trace.assert_any_call("dev_job", "dev_job.publish_review", "error", "github_error",
                              trace_id=job["trace_id"], job_id=job["id"], round="2", pr=7)

    def test_changes_for_a_stale_checkout_neither_spend_a_round_nor_start_a_fix(self):
        def change_checkout(_cwd):
            self.sh(self.runner.dev_dir, "switch", "--detach", "HEAD^")

        self.enterContext(mock.patch.dict(support.JOB_REVIEWS, clear=True))
        self.steps = [[change_checkout, REVIEW_CHANGES]]
        job = self.run_job(continues={"pr": 49})
        self.assertEqual((job["status"], self.runner.loop.phase), ("failed", "failed"))
        self.assertEqual((job.get("completed_rounds", 0), len(self.calls)), (0, 1))
        self.assertEqual(job["review_reports"][0]["verdict"], "changes")
        self.assertTrue(job["review_published"])
        self.assertEqual(job["review_commit"], self.sh(self.origin, "rev-parse", self.BRANCH))
        self.assertFalse(support.JOB_REVIEWS)
        self.calls.clear()
        self.steps = [REVIEW_APPROVE]
        resumed = self.run_job(id="second", continues={"pr": 49})
        self.assertEqual((resumed["status"], resumed.get("verdict")), ("done", "approve"))
        self.assertEqual([bool(env["RA_READONLY"]) for _, env in self.calls], [True])

    def test_remote_push_during_review_keeps_the_verdict_on_the_reviewed_commit(self):
        reviewed = self.sh(self.origin, "rev-parse", self.BRANCH)

        def push(_cwd):
            other = self.tmp / "other"
            self.sh(self.tmp, "clone", "--quiet", "--branch", self.BRANCH, str(self.origin), str(other))
            self.commit("new remote commit")(other)
            self.sh(other, "push", "--quiet", "origin", self.BRANCH)

        self.steps = [[push, REVIEW_APPROVE]]
        with mock.patch.object(dev_jobs.tracing, "write_action") as trace:
            job = self.run_job(continues={"branch": self.BRANCH})
        self.assertNotEqual(self.sh(self.origin, "rev-parse", self.BRANCH), reviewed)
        self.assertEqual((job["status"], job["review_commit"]), ("failed", reviewed))
        self.assertEqual((job.get("completed_rounds", 0), len(self.calls)), (0, 1))
        self.assertTrue(job["review_published"])
        (_, number, review, commit_id), = [c for c in self.gh.calls if c[0] == "comment"]
        self.assertEqual((number, commit_id), (job["pr_number"], reviewed))
        self.assertIn("✅ Approve", review)
        self.assertIn("Run a review of the latest commit.", self.telegram_failure())
        self.assertNotIn("Merge, then /deploy.", "\n".join(self.tg.texts()))
        trace.assert_any_call("dev_job", "dev_job.verify_pr", "error", "pr_head_changed", job["trace_id"],
                              job_id=job["id"], pr=7, stage="final")

    def test_pr_retargeted_during_review_blocks_publication(self):
        def retarget(_cwd):
            self.pr["base"]["ref"] = "release"

        self.steps = [[retarget, REVIEW_APPROVE]]
        with mock.patch.object(dev_jobs.tracing, "write_action") as trace:
            job = self.run_job(continues={"pr": 49})
        self.assertEqual(job["status"], "failed")
        self.assertFalse(job["review_published"])
        self.assertEqual(len(self.gh.comments()), 1)  # just the continuation note
        msg = self.telegram_failure()
        self.assertIn("PR #49 must target main.", msg)
        self.assertIn("--continue 49", msg)
        self.assertNotIn("Merge, then /deploy.", "\n".join(self.tg.texts()))
        trace.assert_any_call("dev_job", "dev_job.verify_pr", "error", "pr_base_mismatch", job["trace_id"],
                              job_id=job["id"], pr=49, stage="publish")

    def test_final_pr_check_traces_failures_after_publication(self):
        get_pr = FakeGitHub.get_pr
        for idx, (reason, message) in enumerate((
            ("pr_base_mismatch", "PR #49 must target main."),
            ("pr_closed", "PR #49 closed during the job."),
            ("pr_lookup", "Could not verify PR #49 on GitHub."),
        )):
            def lookup(gh, number):
                pr = get_pr(gh, number)
                if not any("✅ Approve" in comment for comment in gh.comments()):
                    return pr
                if reason == "pr_base_mismatch":
                    return {**pr, "base": {"ref": "release"}}
                if reason == "pr_closed":
                    return {**pr, "state": "closed"}
                raise RuntimeError("GitHub GET: 502")

            self.steps = [REVIEW_APPROVE]
            self.calls.clear()
            with self.subTest(reason=reason), mock.patch.object(FakeGitHub, "get_pr", lookup), \
                    mock.patch.object(dev_jobs.tracing, "write_action") as trace:
                job = self.run_job(id=f"test{idx}a", continues={"pr": 49})
                self.assertEqual(job["status"], "failed")
                self.assertTrue(job["review_published"])
                self.assertIn(message, job["error"])
                trace.assert_any_call("dev_job", "dev_job.verify_pr", "error", reason, job["trace_id"],
                                      job_id=job["id"], pr=49, stage="final")
        self.assertNotIn("Merge, then /deploy.", "\n".join(self.tg.texts()))

    def test_continue_a_branch_without_a_pr_sends_a_compare_link(self):
        self.steps = [REVIEW_APPROVE]
        with mock.patch.object(dev_jobs, "GitHubAuth", return_value=mock.Mock(mode=None, git_identity=lambda: None)), \
                mock.patch.object(dev_jobs, "GitHub") as github:
            job = self.run_job(continues={"branch": self.BRANCH})
        github.assert_not_called()
        self.assertEqual(job["status"], "done")
        self.assertFalse(job["review_published"])
        self.assertNotIn("pr_url", job)
        self.assertEqual(job["compare_url"], f"https://github.com/owner/repo/compare/main...{self.BRANCH}")
        self.assertIn("There's no PR description yet.", self.calls[0][0])
        msg = self.tg.texts()[-1]
        self.assertIn(job["compare_url"], msg)
        self.assertIn("The review was not published.", msg)
        self.assertNotIn("Merge, then /deploy.", msg)
        self.assert_actions(job, "open_continued_pr", ("refused", "no_github_identity", {}))

    def test_a_local_branch_ahead_of_origin_is_kept_and_pushed(self):
        self.sh(self.clone, "branch", self.BRANCH, f"origin/{self.BRANCH}")
        wt = self.tmp / "side"
        self.sh(self.clone, "worktree", "add", "--quiet", str(wt), self.BRANCH)
        self.sh(wt, "commit", "--quiet", "--allow-empty", "-m", "never pushed")
        self.sh(self.clone, "worktree", "remove", str(wt))
        self.steps = [REVIEW_APPROVE]
        job = self.run_job(continues={"pr": 49})
        self.assertEqual(self.origin_log(self.BRANCH)[0], "never pushed")
        self.assert_actions(job, "push", ("ok", None, {"stage": "continue"}))

    def refused(self, cont, error):
        self.steps = []
        job = self.run_job(continues=cont)
        self.assertEqual(job["status"], "failed")
        self.assertIn(error, job["error"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.origin_log("main")[0], "base")

    def test_refuses_the_default_branch_and_other_prefixes(self):
        self.pr["head"]["ref"] = "main"
        self.refused({"pr": 49}, "'main' isn't a job branch")
        self.pr["head"]["ref"] = "feature/x"
        self.refused({"pr": 49}, "'feature/x' isn't a job branch")

    def test_refuses_forks_and_closed_prs(self):
        self.pr["head"]["repo"] = {"full_name": "someone/repo"}
        self.refused({"pr": 49}, "comes from another repo")
        self.pr["head"]["repo"] = {"full_name": "owner/repo"}
        self.pr["state"] = "closed"
        self.refused({"pr": 49}, "PR #49 is closed")

    def test_refuses_a_branch_that_is_not_on_origin(self):
        self.refused({"branch": "agent/nope-abc123"}, "isn't on origin")


class ContinueCliTest(unittest.TestCase):
    """agent-dev start --continue: ref parsing, refusal, --task / --title defaults from the earlier job."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        for name, value in (("JOBS_DIR", self.tmp / "jobs"), ("WORKSPACE", self.tmp / "workspace")):
            p = mock.patch.object(dev_jobs, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        (self.tmp / "workspace/r/.git").mkdir(parents=True)
        self.agent_dev = support.load_tool("agent-dev")
        self.enterContext(mock.patch.object(dev_jobs.dev_job_git, "git", return_value="git@github.com:example/r.git"))
        p = mock.patch.object(self.agent_dev.job_routes.accounts, "logged_in", lambda *a, **k: True)
        p.start()
        self.addCleanup(p.stop)
        dev_jobs.save_job({"id": "old123", "repo": "r", "task": "The original task.", "title": "Original title",
                           "branch": "agent/original-old123", "pr_number": 49, "status": "failed",
                           "github_repo": "example/r", "trace_id": "t_0000000012345678",
                           "created": "2026-11-29T10:00:00Z", "finished": "2026-11-29T11:00:00Z"})

    def start(self, *extra):
        argv = ["agent-dev", "start", "--repo", "r", "--profile", "claude-main", *extra]
        before = {j["id"] for j in dev_jobs.list_jobs()}
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.print") as out:
            self.agent_dev.main()
        (job,) = [j for j in dev_jobs.list_jobs() if j["id"] not in before]
        return job, out.call_args[0][0]

    def fails(self, *extra):
        with self.assertRaises(SystemExit) as cm:
            self.start(*extra)
        return str(cm.exception.code)

    def test_start_and_continue_rounds_and_bounded_default(self):
        for n in range(1, 6):
            job, _ = self.start("--task", "Fix the count.", "--rounds", str(n))
            self.assertEqual(job["max_rounds"], n)
        job, _ = self.start("--continue", "49", "--rounds", "1", "--task", "Handle zero.")
        self.assertEqual((job["max_rounds"], job["task"]), (1, "Handle zero."))
        dev_jobs.job_path(job["id"]).unlink()  # test the default with no competing run
        with mock.patch.object(dev_jobs.host_config, "operational_limit", return_value=9):
            self.assertEqual(self.start("--continue", "49")[0]["max_rounds"], 5)
        for bad in ("0", "-1", "6", "1.5"):
            self.assertIn("1 to 5", self.fails("--continue", "49", "--rounds", bad))
        self.assertIn("one review", self.fails("--continue", "49", "--review-only", "--rounds", "1"))

    def test_pr_number_takes_the_earlier_jobs_task_and_branch(self):
        job, out = self.start("--continue", "#49")
        self.assertEqual(job["continues"], {"pr": 49, "branch": "agent/original-old123"})
        self.assertEqual((job["task"], job["title"]), ("The original task.", "Original title"))
        self.assertIn("continuing #49", out)
        self.assertIn("continues #49", dev_jobs.describe(job))

    def test_effort_is_signed_and_confirmed_only_when_requested(self):
        earlier = dev_jobs.load_job("old123")
        dev_jobs.save_job(dict(earlier, reasoning_effort="max"))
        chat = {"RA_CHAT_ID": "42", "RA_CONV_ID": "a1b2c3d4", "RA_AGENT": "claude", "RA_ACCOUNT": "main",
                "RA_REASONING_EFFORT": "low"}
        with mock.patch.dict(os.environ, chat):
            for args in (("--task", "Fix the export."), ("--continue", "49"), ("--continue", "49", "--review-only")):
                with self.subTest(args=args):
                    default, out = self.start(*args)
                    self.assertNotIn("reasoning_effort", default)
                    self.assertNotIn("reasoning_effort", support.SIGNED_COPIES[default["id"]]["job"])
                    self.assertNotIn("Requested effort", out)
                    dev_jobs.job_path(default["id"]).unlink()
                    job, out = self.start(*args, "--effort", "high")
                    self.assertIn(f"Queued job {job['id']}", out)
                    self.assertIn("First profile: claude-main. Requested effort: high.", out)
                    self.assertEqual(job["reasoning_effort"], "high")
                    self.assertEqual(support.SIGNED_COPIES[job["id"]]["job"]["reasoning_effort"], "high")
                    for queued in (default, job):
                        signed = support.SIGNED_COPIES[queued["id"]]["job"]
                        self.assertEqual(signed["chat_id"], "42")
                        self.assertEqual(signed["origin"], {"conv_id": "a1b2c3d4", "agent": "claude", "account": "main"})
                        self.assertTrue(dev_jobs.root_checked(queued, None, "42"))

    def test_invalid_and_unsupported_effort_refused_before_signing(self):
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": "t_adc0000000000007"}):
            for effort in ("", "private level", "ultra"):
                with self.subTest(effort=effort):
                    self.assertIn("effort", self.fails("--task", "private prompt", "--effort", effort))
                    event = support.agent_actions("dev_job.start")[-1]
                    self.assertEqual((event["trace_id"], event["outcome"], event["reason"], event["meta"]),
                                     ("t_adc0000000000007", "refused", "unsupported_effort", {}))
                    self.assertNotIn("private", json.dumps(event))
        self.assertEqual([j["id"] for j in dev_jobs.list_jobs()], ["old123"])

    def test_effort_preflight_checks_only_applicable_models(self):
        routing = self.agent_dev.dev_job_routing
        with mock.patch.object(routing.host_config, "load", return_value={"settings": {"review_model": "review-pin"}}), \
                mock.patch.object(routing.execution_settings, "effort_control") as control:
            control.side_effect = lambda report, effort: report.destination.alias != "review-pin"
            self.assertIn("reviewer", self.fails("--continue", "49", "--effort", "max"))
            control.side_effect = lambda report, effort: report.destination.alias == "review-pin"
            self.assertIn("developer", self.fails("--continue", "49", "--effort", "max"))
            job, _ = self.start("--continue", "49", "--review-only", "--effort", "max")
            self.assertEqual(job["reasoning_effort"], "max")

    def test_unavailable_adapter_refusal_is_traced(self):
        with mock.patch.object(self.agent_dev.dev_job_routing.model_capabilities, "adapter", side_effect=FileNotFoundError):
            self.assertIn("Cannot check", self.fails("--task", "Change", "--effort", "high"))
        self.assertEqual(support.agent_actions("dev_job.start")[-1]["reason"], "unsupported_effort")

    def test_branch_and_explicit_task(self):
        job, _ = self.start("--continue", "agent/original-old123", "--task", "Finish the fix round.")
        self.assertEqual(job["continues"], {"pr": 49, "branch": "agent/original-old123"})
        self.assertEqual(job["target_repo"], "example/r")
        self.assertEqual(job["task"], "Finish the fix round.")

    def test_task_required_without_an_earlier_job(self):
        self.assertIn("pass --task", self.fails("--continue", "50"))
        self.assertIn("pass --task", self.fails("--continue", "agent/other-abc123"))
        job, _ = self.start("--continue", "50", "--task", "Do it.")
        self.assertEqual(job["continues"], {"pr": 50})
        self.assertEqual(job["target_repo"], "example/r")

    def test_refuses_non_agent_branches(self):
        for ref in ("main", "feature/x", "agent/../main", "agent/x y"):
            self.assertIn("isn't a job branch", self.fails("--continue", ref))
        self.assertEqual(len(dev_jobs.list_jobs()), 1)

    def test_new_jobs_still_need_a_task(self):
        self.assertIn("--task is required", self.fails())
        job, _ = self.start("--task", "New thing.")
        self.assertNotIn("continues", job)


if __name__ == "__main__":
    unittest.main()
