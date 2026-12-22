"""Dev jobs: the runner's repo check after a sync turn, and the reviewer's verdict read from the whole review turn
(host/lib/devjobs/dev_job_sync.py check_merge/run_check, dev_jobs.Runner.review_turn, dev_job_pr.find_review, the
providers' "texts" with RA_REPLY_TEXTS=1). Real git and make against a local bare "origin"; fake GitHub,
Telegram and agent turns (test_dev_jobs_salvage.GitJobTest).

- after a sync turn the runner runs `make validate` itself: passes -> review as before (the prompt says so);
  fails -> one fresh fix turn with the failing output, then a second run; fails again -> needs attention, the
  merge never reaches origin; each run's duration in the job log and a dev_job.check trace event
- after a dev or fix turn (turn_check) the runner runs the same check before the push: passes -> review (the prompt
  says so); fails -> one check fix turn, then a second run; still failing -> the reviewer gets the result; a fix turn
  without commits isn't checked again; dev_job.check events carry the stage
- until the check has passed, nothing of the merge reaches origin or stays on the local branch: a usage limit or
  provider error in the fix turn, a timeout in the sync turn, a cancel or the job deadline during a check run
  (which still leaves its duration and a dev_job.check event); uncommitted changes make a pass a failure
- the sync prompt no longer tells the agent to run the check; the rules forbid self-matching pgrep waits
- the verdict: final message; only in an earlier message of the turn (no re-ask); none -> one re-ask in the
  same review session; none after the re-ask -> the job fails; the same for the merge-only review
- claude_chat_json / codex_parse add "texts" (every top-level assistant message) only with RA_REPLY_TEXTS=1
"""

import json
import os
import pathlib
import select
import shutil
import signal
import subprocess
import sys
import unittest
from contextlib import suppress
from os import killpg
from unittest import mock

import support
from support import ROOT

support.stub_boto3()
from devjobs import dev_job_diff, dev_job_pr  # noqa: E402
from devjobs import dev_job_sync  # noqa: E402
from devjobs import dev_jobs, job_queue, pr_subscriptions  # noqa: E402
from test_chat_fallback import HAVE_SHELL, jsonl, provider_call  # noqa: E402
from test_dev_jobs_salvage import LIMITED, TIMEOUT, GitJobTest, read_piece, review_pieces  # noqa: E402
from test_dev_jobs_sessions import PR_BODY, REVIEW_APPROVE, REVIEW_CHANGES  # noqa: E402
from test_dev_jobs_sync import MainMoves, edit_f, merge_main, run  # noqa: E402

# The runner's check gets the shared Terraform provider cache (host_config.tf_plugin_cache, support's temp dir).
MAKEFILE = ("validate:\n\t@test -d \"$$TF_PLUGIN_CACHE_DIR\" || { echo 'check: no TF_PLUGIN_CACHE_DIR'; exit 1; }\n"
            "\t@grep -qx ok check.txt || { echo 'check: check.txt is not ok'; exit 1; }\n")


def set_check(text):
    """An agent step: check.txt := text, committed (the fake repo's `make validate` wants "ok")."""
    def step(cwd):
        (cwd / "check.txt").write_text(text + "\n")
        run(cwd, "add", "check.txt")
        run(cwd, "commit", "--quiet", "-m", f"check.txt: {text}")
    return step


def trace_actions(action):
    out = []
    for p in sorted((pathlib.Path(support.TRACES) / "turns").glob("*.jsonl")):
        out += [e for e in map(json.loads, p.read_text().splitlines())
                if e.get("type") == "action" and e.get("action") == action]
    return out


def checks(stage):
    """The dev_job.check events of the runner's check after `stage` (sync | dev | fix) turns."""
    return [e for e in trace_actions("dev_job.check") if e["meta"].get("stage") == stage]


class ProcessGroupTest(unittest.TestCase):
    def test_pipe_draining_and_reaping_are_bounded_after_kill(self):
        proc = mock.Mock(returncode=None)
        proc.communicate.side_effect = proc.wait.side_effect = subprocess.TimeoutExpired("wrapper", 5)
        with mock.patch.object(os, "killpg") as kill:
            dev_jobs.chat_turn.kill_group(proc, grace=10, wait=True)
        self.assertEqual(kill.call_args_list, [mock.call(proc.pid, signal.SIGTERM), mock.call(proc.pid, signal.SIGKILL)])
        self.assertEqual(proc.communicate.call_args_list, [mock.call(timeout=10), mock.call(timeout=5)])
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            pipe.close.assert_called_once()
        proc.wait.assert_called_once_with(timeout=5)

    def test_now_stops_redirected_child_even_when_wrapper_exits_on_term(self):
        # The child holds a separate pipe so EOF proves it exited even before init reaps it.
        wrapper = """
import os, signal, sys, time
fd = int(sys.argv[1])
if os.fork():
    os.close(fd)
else:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    os.dup2(1, 2)
    os.write(fd, b"1")
time.sleep(30)
"""
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as child, subprocess.Popen(
                [sys.executable, "-c", wrapper, str(writer)], pass_fds=(writer,), start_new_session=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            os.close(writer)
            try:
                self.assertTrue(select.select([child], [], [], 5)[0])
                self.assertEqual(child.read(1), b"1")
                runner = mock.Mock(job={"id": "abcdef"}, deadline=float("inf"))
                with (mock.patch.object(dev_jobs, "cancelled", return_value=True),
                      mock.patch.object(dev_jobs, "immediate_stop", return_value=True),
                      self.assertRaises(dev_jobs.Cancelled)):
                    dev_jobs.Runner.wait_killable(runner, proc)
                self.assertEqual(proc.returncode, -signal.SIGTERM)
                self.assertTrue(select.select([child], [], [], 2)[0], "child survived cancellation")
                self.assertEqual(child.read(1), b"")
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)


class JobTest(MainMoves, GitJobTest):
    def setUp(self):
        super().setUp()
        shutil.rmtree(pathlib.Path(support.TRACES) / "turns", ignore_errors=True)
        (self.clone / "Makefile").write_text(MAKEFILE)
        (self.clone / "check.txt").write_text("ok\n")
        self.sh(self.clone, "add", "Makefile", "check.txt")
        self.sh(self.clone, "commit", "--quiet", "-m", "repo check")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")

    def job_log(self):
        return (self.tmp / "jobs/abcdef.log").read_text()


@unittest.skipUnless(shutil.which("git") and shutil.which("make"), "needs git and make")
class RepoCheckAfterSyncTest(JobTest):
    def synced(self, *sync_steps):
        """Steps: dev turn (main moves meanwhile, so round 1 needs a sync turn), then `sync_steps`."""
        return [[edit_f("branch version\n", "the change"), self.moves_main(), PR_BODY.format(what="x")],
                *sync_steps]

    def test_check_passes_and_the_review_hears_about_it(self):
        self.steps = self.synced([merge_main(), "abc1234 merged f.txt"], REVIEW_APPROVE)
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "dev", "review"])
        sync_ask = self.calls[1][0]
        self.assertIn("Don't run the repo's full check", sync_ask)
        self.assertIn("Never write wait or poll loops", sync_ask)
        self.assertNotIn("Run the repo's check", sync_ask)
        self.assertIn("The runner's repo check after the merge: `make validate` passed.", self.calls[2][0])
        self.assertRegex(self.job_log(), r"repo check \(`make validate`, run 1\): passed in \d+ min \d+ s")
        (e,) = checks("sync")
        self.assertEqual((e["tool"], e["outcome"], e["reason"], e["trace_id"]), ("dev_job", "ok", None, job["trace_id"]))
        self.assertEqual((e["meta"]["job_id"], e["meta"]["attempt"], e["meta"]["exit_code"]), ("abcdef", 1, 0))
        self.assertIsInstance(e["meta"]["duration_ms"], int)
        self.assertEqual(self.sh(self.origin, "rev-list", "--merges", "--count", f"main..{job['branch']}"), "1")

    def test_failed_check_gets_one_fix_turn_then_passes(self):
        self.steps = self.synced([merge_main(), set_check("bad"), "merged"],
                                 [set_check("ok"), "Fixed check.txt in 1234567."],
                                 REVIEW_APPROVE)
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "dev", "dev", "review"])
        fix_ask, fix_env = self.calls[2]
        for text in ("Check fix turn", "Command: `make validate`", "check: check.txt is not ok",
                     "Don't run the full check yourself"):
            self.assertIn(text, fix_ask)
        self.assertIn("Background dev job", fix_env["RA_INSTRUCTIONS"])  # the dev rules
        self.assertEqual(job["dev_sessions"], ["s1", "s2", "s3"])  # a fresh session for the fix turn
        self.assertIn("`make validate` passed after a fix turn", self.calls[3][0])
        log = self.job_log()
        self.assertRegex(log, r"run 1\): failed in \d+ min \d+ s\n")
        # Nested make can log its working directory before the check output.
        self.assertIn("\ncheck: check.txt is not ok\n", log)
        self.assertRegex(log, r"run 2\): passed in")
        events = checks("sync")
        self.assertEqual([(e["outcome"], e["reason"], e["meta"]["attempt"]) for e in events],
                         [("error", "failed", 1), ("ok", None, 2)])
        self.assertNotIn("check.txt", json.dumps(events))  # metadata only
        self.assertEqual(self.sh(self.origin, "show", f"{job['branch']}:check.txt"), "ok")

    def test_check_failing_twice_needs_attention_and_nothing_is_pushed(self):
        self.steps = self.synced([merge_main(), set_check("bad"), "merged"], ["Couldn't find it."])
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "needs attention"))
        self.assertEqual(self.roles(), ["dev", "dev", "dev"])  # no review of a branch that fails its check
        self.assertIn("`make validate` still fails after the sync turn and one fix turn", job["attention"])
        msg = self.tg.texts()[-1]
        self.assertTrue(msg.startswith("⚠️ Job abcdef needs attention"), msg)
        self.assertIn("check: check.txt is not ok", msg)
        self.assertNotIn("/deploy", msg)
        self.assertEqual(self.sh(self.origin, "rev-list", "--merges", "--count", f"main..{job['branch']}"), "0")
        self.assertEqual([e["outcome"] for e in checks("sync")], ["error", "error"])

    def assert_merge_kept_off(self, job):
        """Neither origin nor the local branch (if cleanup kept it) has the merge."""
        branch = job["branch"]
        self.assertEqual(self.sh(self.origin, "rev-list", "--merges", "--count", f"main..{branch}"), "0")
        if self.sh(self.clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False):
            self.assertEqual(self.sh(self.clone, "rev-list", "--merges", "--count", f"main..{branch}"), "0")
        self.assertIn("(before the sync turn): a merge that hasn't passed the repo check is never pushed",
                      self.job_log())

    def test_usage_limit_in_the_fix_turn_salvages_nothing_of_the_merge(self):
        self.steps = self.synced([merge_main(), set_check("bad"), "merged"], [set_check("ok"), LIMITED])
        job = self.run_job()
        self.assertEqual(job["status"], "failed")
        self.assertIn("usage limit", job["error"])
        self.assert_merge_kept_off(job)
        self.assertIn("Nothing new to push.", self.job_log())

    def test_provider_error_in_the_fix_turn_keeps_the_merge_off_the_branch(self):
        self.steps = self.synced([merge_main(), set_check("bad"), "merged"],
                                 [set_check("ok"), {"text": "", "error": "boom"}])
        job = self.run_job()
        self.assertEqual(job["status"], "failed")
        self.assertIn("boom", job["error"])
        self.assert_merge_kept_off(job)

    def test_timeout_in_the_sync_turn_itself_pushes_nothing_of_it(self):
        self.steps = self.synced([merge_main(), TIMEOUT])
        job = self.run_job()
        self.assertEqual((job["status"], job["error"]), ("failed", "job took longer than 120 min"))
        self.assert_merge_kept_off(job)
        self.assertEqual(checks("sync"), [])  # never got to the check

    def test_uncommitted_fix_doesnt_count_as_a_pass(self):
        def edit_only(cwd):
            (cwd / "check.txt").write_text("ok\n")
        self.steps = self.synced([merge_main(), set_check("bad"), "merged"], [edit_only, "Fixed it."])
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "needs attention"))
        self.assertIn("still fails", job["attention"])
        self.assertIn("these changes aren't committed", self.job_log())
        self.assertIn(" M check.txt", self.job_log())
        self.assertEqual([(e["outcome"], e["reason"]) for e in checks("sync")],
                         [("error", "failed"), ("error", "uncommitted")])
        self.assert_merge_kept_off(job)

    def slow_check(self, then):
        """A sync turn whose merge makes the check take 3 s, then `then` (cancel / deadline) while it runs."""
        def step(cwd):
            (cwd / "Makefile").write_text("validate:\n\t@sleep 3\n" + MAKEFILE.split("\n", 1)[1])
            run(cwd, "commit", "--quiet", "-am", "slow check")
            then()
        return [merge_main(), step, "merged"]

    def test_stop_after_sync_turn_skips_the_check(self):
        self.steps = self.synced(self.slow_check(lambda: dev_jobs.request_cancel("abcdef")))
        job = self.run_job()
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(checks("sync"), [])
        self.assert_merge_kept_off(job)

    def test_stop_during_a_live_check_records_completion_before_stopping(self):
        self.steps = self.synced(self.slow_check(lambda: None))
        wait = dev_jobs.Runner.wait_killable

        def stop_during_check(runner, proc, text=None, limit=None):
            if limit and runner.phase[0] == "sync":
                dev_jobs.request_cancel("abcdef")
            return wait(runner, proc, text, limit)

        with mock.patch.object(dev_jobs.Runner, "wait_killable", stop_during_check):
            job = self.run_job()
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual([(e["outcome"], e["reason"]) for e in checks("sync")], [("ok", None)])
        self.assert_merge_kept_off(job)

    def test_job_deadline_during_the_check_still_records_it(self):
        self.steps = self.synced(self.slow_check(lambda: setattr(self.runner, "deadline", 0)))
        job = self.run_job()
        self.assertEqual((job["status"], job["error"]), ("failed", "job took longer than 120 min"))
        (e,) = checks("sync")
        self.assertEqual((e["outcome"], e["reason"]), ("error", "job_timeout"))
        self.assert_merge_kept_off(job)

    def test_immediate_stop_interrupts_live_validation_and_rolls_back_sync(self):
        self.steps = self.synced(self.slow_check(lambda: None))
        wait = dev_jobs.Runner.wait_killable

        def interrupt(runner, proc, text=None, limit=None):
            if limit and runner.phase[0] == "sync":
                self.assertIsNone(job_queue.request_control("abcdef", "now")[1])
                with mock.patch.object(os, "killpg", wraps=killpg) as kill:
                    try:
                        return wait(runner, proc, text, limit)
                    finally:
                        kill.assert_any_call(proc.pid, signal.SIGTERM)
                        self.assertIsNotNone(proc.returncode)
            return wait(runner, proc, text, limit)

        with mock.patch.object(dev_jobs.Runner, "wait_killable", interrupt):
            job = self.run_job()
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual([(e["outcome"], e["reason"]) for e in checks("sync")], [("error", "cancelled")])
        self.assert_merge_kept_off(job)

    def test_a_repo_without_the_check_is_noted(self):
        self.sh(self.clone, "rm", "--quiet", "Makefile")
        self.sh(self.clone, "commit", "--quiet", "-m", "no Makefile")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")
        self.steps = self.synced([merge_main(), "merged"], REVIEW_APPROVE)
        job = self.run_job()
        self.assertEqual(job["verdict"], "approve")
        self.assertIn("no repo check found", self.job_log())
        (e,) = checks("sync")
        self.assertEqual((e["outcome"], e["reason"]), ("refused", "no_check"))

    def test_repo_check_finds_the_validate_target_only(self):
        d = self.tmp / "mk"
        d.mkdir()
        self.assertIsNone(dev_job_sync.repo_check(d))
        (d / "Makefile").write_text("validate := 1\nall:\n\ttrue\n")
        self.assertIsNone(dev_job_sync.repo_check(d))
        (d / "Makefile").write_text(".PHONY: validate\nvalidate: lint\n\ttrue\n")
        self.assertEqual(dev_job_sync.repo_check(d), ["make", "validate"])


@unittest.skipUnless(shutil.which("git") and shutil.which("make"), "needs git and make")
class RepoCheckAfterDevTurnTest(JobTest):
    """The runner's check after a dev or fix turn (dev_job_sync.turn_check), before the push and the review."""
    CHECK_LINE = "The runner's repo check after the last dev turn: "

    def dev(self, *more):
        return [edit_f("branch version\n", "the change"), *more, PR_BODY.format(what="x")]

    def test_no_subscriber_or_activity_writes_needed_for_fix_and_approval(self):
        support.reset_facts()
        self.addCleanup(support.reset_facts)
        self.enterContext(mock.patch.object(pr_subscriptions, "STATE", self.tmp / "subscriptions.json"))
        self.assertFalse(pr_subscriptions.snapshot())
        self.steps = [self.dev(), REVIEW_CHANGES, [self.commit("fix"), PR_BODY.format(what="fixed")],
                      REVIEW_APPROVE]
        with mock.patch.object(job_queue.turn_record, "note_fact", return_value=(None, "offline", False)) as fact, \
                mock.patch.object(job_queue.turn_record, "note_job", side_effect=OSError) as activity:
            job = self.run_job()
        self.assertEqual((job["status"], job["loop_id"], job["verdict"]), ("done", "abcdef", "approve"))
        self.assertEqual(self.roles(), ["dev", "review", "dev", "review"])
        self.assertEqual([e["meta"]["stage"] for e in trace_actions("dev_job.check")], ["dev", "fix"])
        self.assertEqual([r["stage"] for r in job["step_reports"]], ["dev", "fix"])
        self.assertEqual([r["verdict"] for r in job["review_reports"]], ["changes", "approve"])
        self.assertIn("off-by-one", job["review_reports"][0]["findings"][0])
        self.assertEqual({c.args[0] for c in fact.call_args_list}, {"job_pr", "dev_completed", "review_completed"})
        activity.assert_called_once()
        self.assertEqual(self.runner.loop.phase, "approved")

    def test_after_round_in_dev_finishes_checks_and_independent_review(self):
        def stop(cwd):
            self.assertIsNone(job_queue.request_control("abcdef", "after-round")[1])
            (self.tmp / "jobs/abcdef.rounds").unlink()
        self.steps = [self.dev(stop, set_check("bad")), [set_check("ok"), "Fixed."], REVIEW_CHANGES]
        job = self.run_job(max_rounds=5)
        self.assertEqual((job["status"], job["completed_rounds"]), ("done", 1))
        self.assertEqual(self.roles(), ["dev", "dev", "review"])
        self.assertEqual([e["outcome"] for e in checks("dev")], ["error", "ok"])
        self.assertTrue(job["review_published"])

    def test_dev_turn_check_passes_then_review(self):
        self.steps = [self.dev(), REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "review"])
        self.assertIn(self.CHECK_LINE + "`make validate` passed", self.calls[1][0])
        self.assertRegex(self.job_log(), r"dev turn: repo check \(`make validate`, run 1\): passed in \d+ min \d+ s")
        (e,) = checks("dev")
        self.assertEqual((e["outcome"], e["reason"], e["trace_id"]), ("ok", None, job["trace_id"]))
        self.assertEqual((e["meta"]["job_id"], e["meta"]["round"], e["meta"]["attempt"]), ("abcdef", "0", 1))
        self.assertIsInstance(e["meta"]["duration_ms"], int)

    def test_dev_turn_check_fails_then_check_fix_turn_then_passes(self):
        self.steps = [self.dev(set_check("bad")), [set_check("ok"), "Fixed check.txt in 1234567."], REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "dev", "review"])
        fix_ask, fix_env = self.calls[1]
        for text in ("Check fix turn", "after the last dev turn", "Command: `make validate`",
                     "check: check.txt is not ok", "Don't run the full check yourself"):
            self.assertIn(text, fix_ask)
        self.assertNotIn("merge commit", fix_ask)
        self.assertIn("Background dev job", fix_env["RA_INSTRUCTIONS"])  # the dev rules
        self.assertEqual(job["dev_sessions"], ["s1", "s2"])  # a fresh session for the check fix turn
        self.assertIn(self.CHECK_LINE + "`make validate` passed after a check fix turn", self.calls[2][0])
        events = checks("dev")
        self.assertEqual([(e["outcome"], e["reason"], e["meta"]["attempt"]) for e in events],
                         [("error", "failed", 1), ("ok", None, 2)])
        self.assertNotIn("check.txt", json.dumps(events))  # metadata only
        self.assertEqual(self.sh(self.origin, "show", f"{job['branch']}:check.txt"), "ok")

    def test_check_still_failing_goes_to_the_reviewer(self):
        self.steps = [self.dev(set_check("bad")), ["Couldn't find it."], REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))  # the reviewer decides, not the runner
        self.assertEqual(self.roles(), ["dev", "dev", "review"])
        review_ask = self.calls[2][0]
        self.assertIn(self.CHECK_LINE + "`make validate` FAILED, also after one check fix turn", review_ask)
        self.assertIn("check: check.txt is not ok", review_ask)
        self.assertEqual([e["outcome"] for e in checks("dev")], ["error", "error"])

    def test_fix_turn_check_fails_then_check_fix_turn_then_passes(self):
        self.steps = [self.dev(), REVIEW_CHANGES,
                      [set_check("bad"), PR_BODY.format(what="fixed")],
                      [set_check("ok"), "Fixed check.txt."],
                      REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"], job["round"]), ("done", "approve", 2))
        self.assertEqual(self.roles(), ["dev", "review", "dev", "dev", "review"])
        self.assertIn("Check fix turn", self.calls[3][0])
        self.assertIn(self.CHECK_LINE + "`make validate` passed after a check fix turn (it failed right after the "
                      "fix turn)", self.calls[4][0])
        self.assertEqual([(e["outcome"], e["meta"]["round"], e["meta"]["attempt"]) for e in checks("fix")],
                         [("error", "1", 1), ("ok", "1", 2)])
        self.assertEqual(len(checks("dev")), 1)
        self.assertEqual(self.sh(self.origin, "show", f"{job['branch']}:check.txt"), "ok")
        self.assertEqual(job["dev_sessions"], ["s1", "s3", "s4"])

    def test_stopped_fix_is_checked_on_resume_before_push(self):
        self.steps = [self.dev(), REVIEW_CHANGES,
                      [self.commit("unpublished fix"), lambda cwd: dev_jobs.request_cancel("abcdef"), "fixed"]]
        stopped = self.run_job()
        self.assertEqual(stopped["status"], "cancelled")
        self.assertFalse(checks("fix"))
        self.assertNotIn("unpublished fix", self.origin_log(stopped["branch"]))
        support.FakeGitHub.prs = self.gh.created_prs
        self.calls.clear()
        self.steps = [REVIEW_APPROVE]
        push = dev_jobs.Runner.push_branch

        def checked_push(runner, *args, **kwargs):
            self.assertEqual([e["outcome"] for e in checks("fix")], ["ok"])
            return push(runner, *args, **kwargs)

        with mock.patch.object(dev_jobs.Runner, "push_branch", checked_push):
            resumed = self.run_job(id="second", continues={"pr": 7}, max_rounds=1)
        self.assertEqual(resumed.get("verdict"), "approve", resumed.get("error"))
        self.assertEqual(self.origin_log(stopped["branch"])[0], "unpublished fix")
        self.assertEqual(self.roles(), ["review"])
        self.assertIn(self.CHECK_LINE + "`make validate` passed", self.calls[0][0])

    def test_fix_turn_without_commits_is_not_checked_again(self):
        self.steps = [self.dev(), REVIEW_CHANGES, PR_BODY.format(what="described"), REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual(job["verdict"], "approve")
        self.assertEqual(checks("fix"), [])
        self.assertIn(self.CHECK_LINE + "not run again (the fix turn made no commits); the last run: "
                      "`make validate` passed", self.calls[3][0])

    def test_a_repo_without_the_check_is_noted(self):
        self.sh(self.clone, "rm", "--quiet", "Makefile")
        self.sh(self.clone, "commit", "--quiet", "-m", "no Makefile")
        self.sh(self.clone, "push", "--quiet", "origin", "HEAD:main")
        self.steps = [self.dev(), REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual(job["verdict"], "approve")
        self.assertIn("nothing run after the dev turn", self.job_log())
        self.assertIn(self.CHECK_LINE + "none found", self.calls[1][0])
        (e,) = checks("dev")
        self.assertEqual((e["outcome"], e["reason"]), ("refused", "no_check"))


class RulesTest(unittest.TestCase):
    def test_rules_say_foreground_and_no_self_matching_waits(self):
        dev = dev_jobs.DEV_RULES_FILE.read_text()
        self.assertIn("in the foreground", dev)
        self.assertIn("`pgrep -f` / `pkill -f`", dev)
        review = dev_jobs.REVIEW_RULES_FILE.read_text()
        self.assertIn("in the foreground", review)
        self.assertIn("pgrep -f", review)
        sync = dev_jobs.PROMPT_FILES["sync"].read_text()
        self.assertIn("the runner runs it right after this", sync)
        self.assertIn("Sync turns and check fix turns", dev)
        # The runner runs the full check after every turn; that overrides the repo's "run it first".
        self.assertIn("Don't run the repo's full check", dev)
        self.assertIn("even where the repo's\n  AGENTS.md says", dev)


EARLIER_APPROVE = "Done reading.\n" + REVIEW_APPROVE
FOLLOWUP = {"severity": "followup", "file": "f.txt", "line": 1, "issue": "A late webhook could be missed."}
MINOR = {"severity": "minor", "issue": "Polish wording."}


def review_reply(*findings, verdict="changes", **fields):
    return "```json\n" + json.dumps({"verdict": verdict, "findings": findings, **fields}) + "\n```"


@unittest.skipUnless(shutil.which("git"), "needs git")
class VerdictTest(JobTest):
    def dev(self):
        return [edit_f("branch version\n", "the change"), PR_BODY.format(what="x")]

    def test_verdict_in_the_final_message(self):
        self.steps = [self.dev(), REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual(job["verdict"], "approve")
        self.assertEqual(self.calls[1][1]["RA_REPLY_TEXTS"], "1")  # reviews ask for every message
        self.assertEqual(self.calls[0][1]["RA_REPLY_TEXTS"], "")  # dev turns don't
        self.assertIn("verdict approve (round 1), found in: final message", self.job_log())
        (e,) = trace_actions("dev_job.verdict")
        self.assertEqual((e["outcome"], e["meta"]["source"], e["meta"]["verdict"]), ("ok", "final", "approve"))
        self.assertEqual((e["meta"]["pieces_read"], e["meta"]["pieces_total"]), (1, 1))
        self.assertIn("Diff pieces read: 1 of 1", self.gh.comments()[-1])

    def test_large_diff_is_complete_and_readable_outside_the_checkout(self):
        def inspect(checkout):
            pieces = review_pieces(checkout)
            self.assertGreaterEqual(len(pieces), 4)
            self.assertEqual(self.sh(checkout, "status", "--porcelain"), "")
            for piece in pieces:
                self.assertEqual(piece.parent.parent, checkout.parent)
                self.assertIn(f"{piece} (f.txt)", self.calls[-1][0])
                self.assertLessEqual(len(piece.read_bytes().decode()), dev_job_diff.MAX_PIECE_CHARS)
            expected = subprocess.check_output(
                ["git", "diff", "origin/main...HEAD", "--", "f.txt"], cwd=checkout).decode()
            patches, receipts = zip(*(read_piece(piece) for piece in pieces), strict=True)
            self.assertEqual("".join(patches), expected)
            self.assertTrue(all(patch.endswith("\n") for patch in patches))
            self.assertEqual(len(set(receipts)), len(pieces))

        content = "".join(f"{index:04} {'x' * 92}é  \r\n" for index in range(600))
        self.steps = [[edit_f(content, "large patch"), PR_BODY.format(what="large")], [inspect, REVIEW_APPROVE]]
        self.assertEqual(self.run_job()["verdict"], "approve")
        self.assertFalse(list(self.runner.review_dir.parent.glob("review-*")))

    def test_receipt_reask_can_complete_an_approval(self):
        first_reply = {"text": ""}
        retry_reply = {"text": ""}

        def first(checkout):
            piece, _ = review_pieces(checkout)
            first_reply["text"] = review_reply(verdict="approve", receipts=[read_piece(piece)[1], "unrelated"],
                                               summary="First verdict.")

        def retry(checkout):
            piece, remaining = review_pieces(checkout)
            prompt = self.calls[-1][0]
            self.assertNotIn(str(piece), prompt)
            self.assertIn(str(remaining), prompt)
            retry_reply["text"] = review_reply(verdict="approve", receipts=[read_piece(remaining)[1]],
                                               summary="Updated verdict.")

        content = "".join(f"{index:03} {'a' * 95}\n" for index in range(210))
        self.steps = [[edit_f(content, "large patch"), PR_BODY.format(what="large")],
                      [first, first_reply], [retry, retry_reply]]
        job = self.run_job()
        self.assertEqual(job["verdict"], "approve")
        self.assertEqual(self.sessions, [None, None, "s2"])
        self.assertIn("Diff pieces read: 2 of 2", self.gh.comments()[-1])
        self.assertIn("Updated verdict.", self.gh.comments()[-1])
        (event,) = trace_actions("dev_job.verdict")
        self.assertEqual(event["meta"]["source"], "reask")
        self.assertEqual((event["meta"]["pieces_read"], event["meta"]["pieces_total"]), (2, 2))

    def test_a_line_longer_than_a_piece_is_preserved(self):
        def inspect(checkout):
            pieces = review_pieces(checkout)
            self.assertTrue(any(len(piece.read_bytes().decode()) == dev_job_diff.MAX_PIECE_CHARS for piece in pieces))
            expected = subprocess.check_output(["git", "diff", "origin/main...HEAD"], cwd=checkout).decode()
            self.assertEqual("".join(read_piece(piece)[0] for piece in pieces), expected)

        self.steps = [[edit_f("a" * 21_000, "one long line"), PR_BODY.format(what="long line")],
                      [inspect, REVIEW_APPROVE]]
        self.assertEqual(self.run_job()["verdict"], "approve")

    def test_unread_approval_needs_attention_with_file_names(self):
        self.steps = [self.dev(), review_reply(verdict="approve", receipts=[]), "Could not open it."]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"], job["unread_files"]), ("done", "needs attention", ["f.txt"]))
        self.assertEqual(self.roles(), ["dev", "review", "review"])
        self.assertIn("Unread files\n- f.txt", self.gh.comments()[-1])
        self.assertIn("Unread files: 1 file: f.txt", self.tg.texts()[-1])
        self.assertNotIn("Approve", self.gh.comments()[-1])
        (e,) = trace_actions("dev_job.verdict")
        self.assertEqual((e["outcome"], e["reason"]), ("error", "missing_receipts"))
        self.assertEqual((e["meta"]["pieces_read"], e["meta"]["pieces_total"]), (0, 1))
        self.assertNotIn("f.txt", json.dumps(e))

    def run_with_unread_changes(self, *, read_carried):
        first = []
        second_reply = {"text": ""}

        def inspect_first(checkout):
            (piece,) = review_pieces(checkout)
            first.extend(read_piece(piece))

        def inspect_second(checkout):
            piece, carried = review_pieces(checkout)
            patch, receipt = read_piece(piece)
            old_patch, old_receipt = read_piece(carried)
            self.assertEqual(old_patch, first[0])
            self.assertNotIn(first[1], (receipt, old_receipt))
            self.assertIn("+add the fix", patch)
            self.assertNotIn("f.txt", patch)
            prompt = self.calls[-1][0]
            self.assertIn(f"Unread pieces from earlier rounds\n- {carried} (f.txt)", prompt)
            second_reply["text"] = review_reply(verdict="approve", receipts=[receipt])

        changes = review_reply({"severity": "major", "issue": "Fix this."}, receipts=[])
        self.steps = [self.dev(), [inspect_first, changes], changes,
                      [self.commit("add the fix"), PR_BODY.format(what="fixed")], [inspect_second, second_reply],
                      REVIEW_APPROVE if read_carried else second_reply]
        job = self.run_job()
        self.assertEqual((job["status"], job["round"]), ("done", 2), job.get("error"))
        self.assertEqual(self.roles(), ["dev", "review", "review", "dev", "review", "review"])
        self.assertEqual(self.sessions, [None, None, "s2", None, "s3", "s5"])
        first_review = next(comment for comment in self.gh.comments() if "round 1/3" in comment)
        self.assertIn("Changes requested", first_review)
        self.assertIn("Unread files\n- f.txt", first_review)
        self.assertIn("Diff pieces read: 0 of 1", first_review)
        return job

    def test_next_round_reads_incremental_diff_and_carried_piece(self):
        self.assertEqual(self.run_with_unread_changes(read_carried=True)["verdict"], "approve")
        self.assertIn("Diff pieces read: 2 of 2", self.gh.comments()[-1])

    def test_missing_carried_piece_prevents_approval_in_next_round(self):
        job = self.run_with_unread_changes(read_carried=False)
        self.assertEqual((job["verdict"], job["unread_files"]), ("needs attention", ["f.txt"]))
        loop = self.runner.loop
        self.assertEqual((loop.phase, loop.reviewed_head, loop.verdict, loop.completed),
                         ("needs_attention", job["review_commit"], "needs attention", 1))
        self.assertIn("Diff pieces read: 1 of 2", self.gh.comments()[-1])

    def test_fixtures_locks_and_binaries_are_listed_with_size_and_need_no_receipt(self):
        def add_samples(checkout):
            (checkout / "tests/fixtures").mkdir(parents=True)
            for path, contents in (("tests/fixtures/record.json", b"{}\n"), ("package-lock.json", b"{}\n"),
                                   ("data.bin", b"\0data")):
                (checkout / path).write_bytes(contents)
            self.sh(checkout, "add", ".")
            self.sh(checkout, "commit", "-m", "record test data")

        def inspect(checkout):
            self.assertFalse(review_pieces(checkout))
            prompt = self.calls[-1][0]
            for label in ("tests/fixtures/record.json (fixture, 3 bytes)", "package-lock.json (lock file, 3 bytes)",
                          "data.bin (binary, 5 bytes)"):
                self.assertIn(label, prompt)

        self.steps = [[add_samples, PR_BODY.format(what="samples")], [inspect, review_reply(verdict="approve")]]
        self.assertEqual(self.run_job()["verdict"], "approve")
        self.assertEqual(self.roles(), ["dev", "review"])
        self.assertIn("Diff pieces read: 0 of 0", self.gh.comments()[-1])

    def test_requirements_document_needs_a_receipt_but_generated_pip_lock_does_not(self):
        def add_text(checkout):
            (checkout / "docs").mkdir()
            (checkout / "docs/business_requirements.txt").write_text("A business requirement.\n")
            (checkout / "requirements-dev.txt").write_text(
                "#\n# This file is autogenerated by pip-compile with Python 3.12\n#\nexample==1.2.3\n")
            self.sh(checkout, "add", ".")
            self.sh(checkout, "commit", "-m", "add requirements")

        def inspect(checkout):
            (piece,) = review_pieces(checkout)
            self.assertIn("docs/business_requirements.txt", read_piece(piece)[0])
            self.assertRegex(self.calls[-1][0], r"requirements-dev\.txt \(lock file, \d+ bytes\)")

        self.steps = [[add_text, PR_BODY.format(what="requirements")], [inspect, REVIEW_APPROVE]]
        self.assertEqual(self.run_job()["verdict"], "approve")
        self.assertIn("Diff pieces read: 1 of 1", self.gh.comments()[-1])

    def test_file_replaced_by_directory_keeps_sample_out_of_parent_patch(self):
        def replace_file(checkout):
            (checkout / "f.txt").unlink()
            (checkout / "f.txt").mkdir()
            (checkout / "f.txt/data.bin").write_bytes(b"\0data")
            self.sh(checkout, "add", "-A")
            self.sh(checkout, "commit", "-m", "replace file with directory")

        def inspect(checkout):
            (piece,) = review_pieces(checkout)
            patch, _ = read_piece(piece)
            self.assertIn("deleted file mode", patch)
            self.assertNotIn("data.bin", patch)
            self.assertIn("f.txt/data.bin (binary, 5 bytes)", self.calls[-1][0])

        self.steps = [[replace_file, PR_BODY.format(what="replace file")], [inspect, REVIEW_APPROVE]]
        self.assertEqual(self.run_job()["verdict"], "approve")

    def test_advisory_findings_approve_and_append_followups(self):
        self.steps = [self.dev(), review_reply(FOLLOWUP, MINOR)]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"], job["followups"]), ("done", "approve", 1))
        self.assertEqual(self.roles(), ["dev", "review"])
        ((number, body),) = self.gh.bodies()
        self.assertEqual(number, 7)
        self.assertTrue(body.startswith("## Why"))
        self.assertIn("## Follow-ups\n", body)
        self.assertTrue(body.endswith("- f.txt:1: A late webhook could be missed."))
        self.assertNotIn(MINOR["issue"], body)
        self.assertIn("Follow-ups: 1", self.tg.texts()[-1])
        self.assertIn("Follow-ups: 1", dev_jobs.job_card(job))

    def test_fix_turn_gets_only_blocking_findings(self):
        mixed = review_reply(FOLLOWUP, MINOR, {"severity": "major", "issue": "Loop count is off."})
        self.steps = [self.dev(), mixed, PR_BODY.format(what="x"), review_reply(FOLLOWUP, verdict="approve")]
        job = self.run_job()
        self.assertEqual((job["verdict"], job["round"], job["followups"]), ("approve", 2, 1))
        self.assertEqual(job["review_reports"], [
            {"round": 1, "head": job["review_commit"], "verdict": "changes",
             "findings": ["1. [followup] f.txt:1: A late webhook could be missed.", "2. [minor] ?: Polish wording.",
                          "3. [major] ?: Loop count is off."]},
            {"round": 2, "head": job["review_commit"], "verdict": "approve",
             "findings": ["1. [followup] f.txt:1: A late webhook could be missed."]}
        ])
        self.assertEqual(self.roles(), ["dev", "review", "dev", "review"])
        fix = self.calls[2][0]
        self.assertIn("Loop count is off.", fix)
        self.assertNotIn(FOLLOWUP["issue"], fix)
        self.assertNotIn(MINOR["issue"], fix)
        self.assertIn("Check the previous fixes and code changed since commit", self.calls[3][0])
        self.assertIn("## Follow-ups", self.gh.bodies()[-1][1])

    def test_fix_turn_usage_limit_publishes_followups_on_the_reviewed_head(self):
        mixed = review_reply(FOLLOWUP, {"severity": "major", "issue": "Loop count is off."})
        self.steps = [self.dev(), mixed, LIMITED]
        job = self.run_job()
        self.assertEqual((job["status"], job["followups"]), ("failed", 1))
        self.assertIn("usage limit", job["error"])
        self.assertIn("Nothing new to push.", self.gh.comments()[-1])
        ((number, body),) = self.gh.bodies()
        self.assertEqual(number, 7)
        self.assertTrue(body.endswith("- f.txt:1: A late webhook could be missed."))
        self.assertIn("Follow-ups: 1", self.telegram_failure())
        self.assert_actions(job, "update_pr_body", ("ok", None, {"stage": "followups", "pr": 7}))

    def test_fix_turn_usage_limit_keeps_followups_off_an_unreviewed_head(self):
        mixed = review_reply(FOLLOWUP, {"severity": "major", "issue": "Loop count is off."})
        self.steps = [self.dev(), mixed, [self.commit("partial fix"), LIMITED]]
        job = self.run_job()
        self.assertEqual(self.origin_log(job["branch"])[0], "partial fix")
        ((_, body),) = self.gh.bodies()
        self.assertNotIn("## Follow-ups", body)
        self.assert_actions(job, "update_pr_body", ("ok", None, {"stage": "salvage", "pr": 7}),
                            ("refused", "pr_changed", {"stage": "followups", "pr": 7}))

    def test_verdict_only_in_an_earlier_message(self):
        # Job 13h31h: the block, then a wait on a backgrounded make validate, then a final message without one.
        final = "`make validate` finished with exit code 0."
        self.steps = [self.dev(), {"text": final, "texts": ["Checking the merge.", EARLIER_APPROVE, final]}]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "review"])  # no re-ask
        self.assertIn("found in: earlier message", self.job_log())
        self.assertTrue(any("round 1/3: ✅ Approve" in c for c in self.gh.comments()))
        self.assertEqual(trace_actions("dev_job.verdict")[0]["meta"]["source"], "earlier")

    def test_no_verdict_asks_the_same_session_once(self):
        self.steps = [self.dev(), {"text": "Still waiting on make validate.", "texts": ["Reading.", "Still waiting."]},
                      REVIEW_CHANGES, [edit_f("fixed\n", "fix"), "Fixed.\n" + PR_BODY.format(what="fixed")], REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["review" if i in (1, 2, 4) else "dev" for i in range(5)])
        reask = self.calls[2][0]
        self.assertIn("ended without a readable verdict block", reask)
        self.assertIn("only one fenced ```json block", reask)
        self.assertEqual(self.calls[2][1]["RA_READONLY"], "1")
        self.assertIn("found in: re-ask", self.job_log())
        self.assertIn("off-by-one in loop", self.calls[3][0])  # the re-asked findings reach the fix round
        self.assertEqual([e["meta"]["source"] for e in trace_actions("dev_job.verdict")], ["reask", "final"])

    def test_no_verdict_after_the_reask_fails_the_job(self):
        self.steps = [self.dev(), "No block.", "Sorry, still thinking."]
        job = self.run_job()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "couldn't read the reviewer's verdict in round 1")
        self.assertEqual(self.roles(), ["dev", "review", "review"])
        (e,) = trace_actions("dev_job.verdict")
        self.assertEqual((e["outcome"], e["reason"], e["meta"]["source"]), ("error", "no_verdict", None))

    def test_merge_review_reasks_too(self):
        self.steps = [self.dev(), [self.moves_main(), REVIEW_APPROVE], [merge_main(), "merged"],
                      "Merge looks fine, checking validate.", REVIEW_APPROVE]
        job = self.run_job()
        self.assertEqual((job["status"], job["verdict"]), ("done", "approve"))
        self.assertEqual(self.roles(), ["dev", "review", "dev", "review", "review"])
        self.assertIn("Review of a merge resolution only", self.calls[3][0])
        self.assertIn("ran it after the sync turn: `make validate` passed", self.calls[3][0])
        self.assertIn("ended without a readable verdict block", self.calls[4][0])
        self.assertIn("verdict approve (the merge review), found in: re-ask", self.job_log())

    def test_merge_review_without_any_verdict_fails(self):
        self.steps = [self.dev(), [self.moves_main(), REVIEW_APPROVE], [merge_main(), "merged"], "Hmm.", "Hmm."]
        job = self.run_job()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], "couldn't read the reviewer's verdict in the merge review")


class FindReviewTest(unittest.TestCase):
    def test_followup_and_minor_findings_are_nonblocking(self):
        result = dev_job_pr.parse_review(review_reply(FOLLOWUP, MINOR))
        self.assertEqual(result["findings"], [FOLLOWUP, MINOR])
        self.assertEqual(dev_job_pr.blocking_findings(result), [])
        self.assertEqual(result["verdict"], "approve")

    def test_sources(self):
        approve = dev_job_pr.verdict_block(REVIEW_APPROVE)
        self.assertEqual(dev_job_pr.find_review(REVIEW_APPROVE, ["x"]), (approve, dev_job_pr.FINAL))
        self.assertEqual(dev_job_pr.find_review("no block", [REVIEW_CHANGES, EARLIER_APPROVE, "no block"]),
                         (approve, dev_job_pr.EARLIER))  # the last valid one
        result, found = dev_job_pr.find_review("nothing", ["nor here"])
        self.assertIsNone(found)
        self.assertEqual(result["verdict"], "unknown")

    def test_only_real_verdicts_count(self):
        bad = '```json\n{"verdict": "lgtm"}\n```'
        self.assertIsNone(dev_job_pr.verdict_block(bad))
        self.assertIsNone(dev_job_pr.verdict_block('```json\n{"verdict": \n```'))
        self.assertEqual(dev_job_pr.find_review(bad, [REVIEW_CHANGES])[0]["verdict"], "changes")
        self.assertEqual(dev_job_pr.parse_review(bad)["verdict"], "unknown")

    def test_malformed_findings_make_the_whole_verdict_unreadable(self):
        for fields in ({}, {"findings": None}, {"findings": {}}, {"findings": [MINOR, "blocking issue"]}):
            with self.subTest(fields=fields):
                reply = "```json\n" + json.dumps({"verdict": "changes", **fields}) + "\n```"
                self.assertIsNone(dev_job_pr.verdict_block(reply))

    def test_empty_findings_are_valid_only_for_approval(self):
        self.assertEqual(dev_job_pr.verdict_block(REVIEW_APPROVE)["verdict"], "approve")
        self.assertIsNone(dev_job_pr.verdict_block(REVIEW_APPROVE.replace('"approve"', '"changes"')))


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class ReplyTextsTest(unittest.TestCase):
    CLAUDE_STREAM = jsonl(
        {"type": "system", "subtype": "init", "session_id": "s1"},
        {"type": "assistant", "parent_tool_use_id": None,
         "message": {"content": [{"type": "text", "text": "verdict first"}, {"type": "tool_use", "name": "Bash"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
        {"type": "assistant", "parent_tool_use_id": "toolu_1", "message": {"content": [{"type": "text", "text": "sub"}]}},
        {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [{"type": "text", "text": "last"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "last", "session_id": "s1",
         "num_turns": 2})

    def test_claude_stream_with_texts(self):
        r = provider_call("claude", "claude_chat_json", self.CLAUDE_STREAM, env={"RA_REPLY_TEXTS": "1"})
        self.assertEqual((r["session_id"], r["text"], r["error"]), ("s1", "last", None))
        self.assertEqual(r["texts"], ["verdict first", "last"])  # no subagent message
        self.assertEqual(r["metrics"]["num_turns"], 2)

    def test_claude_without_the_flag_is_unchanged(self):
        r = provider_call("claude", "claude_chat_json", self.CLAUDE_STREAM, env={"RA_REPLY_TEXTS": ""})
        self.assertNotIn("texts", r)
        self.assertEqual(r["text"], "last")

    def test_claude_without_a_result_prints_nothing(self):
        script = f". '{ROOT}/host/lib/common.sh'; . '{ROOT}/host/providers/claude/provider.sh'; claude_chat_json"
        p = subprocess.run(["bash", "-c", script], input="not json\n", capture_output=True, text=True, timeout=30)
        self.assertEqual(p.stdout.strip(), "")

    def test_codex_texts(self):
        stream = jsonl({"type": "thread.started", "thread_id": "t-1"},
                       {"type": "item.completed", "item": {"type": "agent_message", "text": "block here"}},
                       {"type": "item.completed", "item": {"type": "command_execution", "command": "make"}},
                       {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
                       {"type": "turn.completed"})
        r = provider_call("codex", "codex_parse '' 0 ''", stream, env={"RA_REPLY_TEXTS": "1"})
        self.assertEqual((r["text"], r["texts"]), ("done", ["block here", "done"]))
        r = provider_call("codex", "codex_parse '' 0 ''", stream, env={"RA_REPLY_TEXTS": ""})
        self.assertNotIn("texts", r)


if __name__ == "__main__":
    unittest.main()
