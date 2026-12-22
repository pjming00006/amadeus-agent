"""Owner CLI across conversations, with real signing, controls and local Activity."""

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import support

support.stub_boto3()
from devjobs import dev_jobs as dj, job_queue, loop_facts, pr_subscriptions  # noqa: E402
from tracing import turn_record  # noqa: E402

HEAD, NEW = "a" * 40, "b" * 40
TRACE = "t_0000000000000003"


class LoopStatusTest(unittest.TestCase):
    def setUp(self):
        self.cli = support.load_tool("agent-dev")
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = support.root_activity(self, path / "root")
        self.addCleanup(self.root.trace.TRACE.clear)
        self.kind = self.patch(self.root.turn, "kind_of", None)
        self.patch(self.root.turn, "detached", False)
        self.patch(self.root.turn, "bridge_main_pid", 202)
        self.patch(self.root, "in_bridge_turn", True)
        self.patch(turn_record, "in_bridge_turn", True)
        self.patch(self.cli.job_routes.accounts, "logged_in", True)
        self.patch(self.cli.host_config, "default_agent", "claude")
        self.remote = self.patch(dj.dev_job_git, "git", "git@github.com:example/r.git")
        for module, field, value in ((dj, "JOBS_DIR", path / "jobs"), (dj, "WORKSPACE", path / "workspace"),
                                     (loop_facts, "STATE", path / "facts"), (turn_record, "sign", support._real_sign),
                                     (turn_record, "_root", support._real_root)):
            self.enterContext(mock.patch.object(module, field, value))
        (dj.WORKSPACE / "r/.git").mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, RA_TRACE_ID=TRACE, RA_CONV_ID="bbb2", RA_CHAT_ID="22"))
        self.subscribe = self.patch(pr_subscriptions, "subscribe", None)
        self.first = dj.new_job("r", "private task", "private title", "claude", "main", "11",
                                origin={"conv_id": "aaa1"}, max_rounds=3, keep_hold=True)
        self.first.update(id="first1", created="2026-01-01T00:00:00Z")
        dj.queue_job(self.first)
        self.root.files.write_private(self.root.CHECKED_FILE, json.dumps({"first1": 1}))
        self.first.update(status="running", loop_id="first1", review_rounds=3,
                          loop_state={"stage": "started", "step": {"action": "dev"}, "state": {}})
        dj.save_job(self.first)

    def patch(self, obj, name, value):
        return self.enterContext(mock.patch.object(obj, name, return_value=value))

    def cli_call(self, *args):
        with mock.patch.object(sys, "argv", ["agent-dev", *args]), redirect_stdout(io.StringIO()) as out:
            self.cli.main()
        return out.getvalue()

    def finish(self, **extra):
        self.first.update(status="done", finished="2026-01-02T00:00:00Z", pr_number=7, github_repo="example/r",
                          branch=dj.job_branch(self.first), verdict="approve", review_commit=HEAD, finished_head=HEAD,
                          review_reports=[{"head": HEAD, "round": 1, "verdict": "approve",
                                           "findings": ["private finding"]}], round=1)
        self.first.update(extra)
        dj.save_job(self.first)

    def activity(self):
        return "".join(p.read_text() for p in Path(self.root.activity.ACTIVITY_DIR).glob("*.jsonl"))

    def test_two_chats_pre_pr_pending_controls_and_trace(self):
        with mock.patch.dict(os.environ, RA_CHAT_ID="11", RA_CONV_ID="aaa1"):
            first = self.cli_call("status", "first1")
        self.assertEqual(first, self.cli_call("status", "first1"))
        for text in ("Loop: first1", "Active job: first1", "no PR yet", "development", "round 1/3", "developer"):
            self.assertIn(text, first)
        self.assertNotIn("private", first)
        self.cli_call("rounds", "first1", "2")
        self.assertIn("Rounds requested: 2", self.cli_call("status", "first1"))
        job_queue.apply_control(self.first)
        self.assertIn("round 1/2", self.cli_call("status", "first1"))
        for timing, words in (("after-round", "Stop requested after this round"), ("now", "Immediate stop requested")):
            self.cli_call("stop", "first1", timing)
            self.assertIn(words, self.cli_call("status", "first1"))
        self.assertIn('"control"', self.activity())
        self.assertNotIn("private", self.activity())
        trace = support.agent_actions("dev_job.status")[-1]
        self.assertEqual((trace["trace_id"], trace["outcome"]), (TRACE, "ok"))
        self.subscribe.assert_not_called()

    def test_gone_origin_new_profile_stable_loop_and_stale_job(self):
        self.finish()
        with mock.patch.object(pr_subscriptions, "snapshot", side_effect=AssertionError):
            self.cli_call("continue", "first1", "--rounds", "2", "--profile", "claude-main")
        child = dj.list_jobs()[-1]
        self.assertEqual((child["max_rounds"], child["profile_id"], child["target_repo"], child["keep_hold"]),
                         (2, self.cli.named_profiles.resolve_pin("claude-main", self.cli.named_profiles.load()).ref.id,
                          "example/r", True))
        self.assertEqual((child["chat_id"], child["origin"]["conv_id"], child["owner_continue"]), ("22", "bbb2", "first1"))
        self.assertEqual(child["continues"], {"pr": 7, "branch": dj.job_branch(self.first)})
        self.assertEqual(self.root.read_kept_job(child["id"])["profile_id"], child["profile_id"])
        sub = dict(id="abcd1234", status="active", repo="r", full_name="example/r", bind={"job": "first1"},
                   pr={"number": 7}, origin={"chat_id": "11", "conv_id": "aaa1"})
        self.assertTrue(pr_subscriptions.covers(sub, child, progress=True))
        self.assertFalse(pr_subscriptions.covers(dict(sub, full_name="another/r"), child, progress=True))
        self.assertIn(child["id"], self.activity())
        self.assertNotIn("private", self.activity())
        self.assertEqual(dj.load_job("first1"), self.first)
        self.subscribe.assert_not_called()
        status = self.cli_call("status", "--repo", "r", "--pr", "7")
        self.assertEqual(status, self.cli_call("status", "first1"))
        self.assertEqual(status, self.cli_call("status", child["id"]))
        self.assertIn(f"Active job: {child['id']}", status)
        self.assertIn("review approved at aaaaaaa", status)
        self.assertNotIn("private", status)
        for args in (("stop", "first1", "now"), ("continue", "first1", "--rounds", "1")):
            with self.assertRaisesRegex(SystemExit, "status"):
                self.cli_call(*args)
        self.assertEqual(dj.load_job(child["id"]), child)
        self.assertEqual(support.agent_actions("dev_job.continue")[-1]["outcome"], "refused")
        dj.claim(child)
        self.assertEqual(child["loop_id"], "first1")
        child.update(status="done", pr_number=7, finished="2026-12-22T21:30:00Z")
        dj.save_job(child)
        self.cli_call("continue", child["id"], "--rounds", "1")
        self.assertEqual(self.cli_call("status", child["id"]), self.cli_call("status", "first1"))
        self.assertEqual(len(dj.list_jobs()), 3)

    def test_older_approval_other_repo_and_recovery(self):
        self.finish()
        dj.save_job(dict(self.first, id="other1", loop_id="other1", repo="s", github_repo="example/s"))
        loop_facts.STATE.write_text(json.dumps({"v": 1, "prs": {"r#7": {"head": NEW, "at": 2000000000,
                                                                       "state": "open"}}}))
        status = self.cli_call("status", "--repo", "r", "--pr", "7")
        self.assertIn("bbbbbbb", status)
        self.assertIn("aaaaaaa (older head)", status)
        self.assertNotIn("merged", status)
        self.assertIn("other1", self.cli_call("status", "--repo", "s", "--pr", "7"))
        self.finish(facts_unverified=True, attention="private diagnostics")
        status = self.cli_call("status", "first1")
        self.assertIn("outcome not verified", status)
        self.assertIn("worktree", status)
        self.assertNotIn("approved", status)
        self.assertNotIn("private", status)

    def test_worker_rechecks_the_repo_and_pr_before_checkout(self):
        self.finish()
        self.cli_call("continue", "first1", "--rounds", "1")
        child = dj.list_jobs()[-1]
        runner = dj.Runner(child, None, None)
        self.addCleanup(runner.logf.close)
        self.remote.return_value = "git@github.com:another/r.git"
        with self.assertRaisesRegex(dj.JobError, "clone changed"):
            runner.prepare(child["continues"])
        gh = mock.Mock(repo="example/r")
        gh.get_pr.return_value = {"number": 7, "head": {"ref": "agent/wrong"}}
        with self.assertRaisesRegex(dj.JobError, "branch changed"):
            runner.checkout_continued(dj.WORKSPACE / "r", gh, "main", None, child["continues"])

    def test_merge_and_queued_lease_handoff(self):
        self.finish()
        loop_facts.STATE.write_text(json.dumps({"v": 1, "prs": {"r#7": {"state": "merged"}}}))
        self.assertIn("PR merged", self.cli_call("status", "first1"))
        with self.assertRaisesRegex(SystemExit, "closed"):
            self.cli_call("continue", "first1", "--rounds", "1")
        self.first.update(continuation_id="child1", verdict="waiting for #8")
        dj.save_job(self.first)
        dj.save_job(dict(id="child1", status="queued", repo="r", after=["other1"], continuation_of="first1",
                         origin_trace_id=self.first["trace_id"], continues={"pr": 7}, max_rounds=1))
        text = self.cli_call("status", "first1")
        self.assertIn("Active job: child1", text)
        self.assertIn("Blocked: other1 is missing", text)

    def test_conflicting_active_jobs_and_ambiguous_roots(self):
        self.finish()
        dj.save_job(dict(self.first, id="other1", loop_id="other1"))
        with self.assertRaisesRegex(SystemExit, "multiple loops"):
            self.cli_call("status", "--repo", "r", "--pr", "7")
        with self.assertRaisesRegex(SystemExit, "multiple loops"):
            self.cli_call("continue", "first1", "--rounds", "1")
        for jid in ("job001", "job002"):
            dj.save_job(dict(self.first, id=jid, status="running"))
        with self.assertRaisesRegex(SystemExit, "conflicting"):
            self.cli_call("stop", "job001", "now")
        self.assertFalse(dj.cancelled("job001"))

    def test_changed_target_during_admission_and_wrong_clone(self):
        self.finish()
        self.remote.return_value = "another/r"
        with self.assertRaisesRegex(SystemExit, "clone changed"):
            self.cli_call("continue", "first1", "--rounds", "1")

        def race(*_):
            dj.save_job(dict(self.first, id="child1", status="queued", continues={"pr": 7}))
            return "https://github.com/example/r.git"

        self.remote.side_effect = race
        with self.assertRaisesRegex(SystemExit, "target changed"):
            self.cli_call("continue", "first1", "--rounds", "1")
        self.assertEqual(len(dj.list_jobs()), 2)

    def test_root_refuses_unattended_changes_even_with_owner_environment(self):
        for kind in ("task", "prsub", "jobfail", "quiet"):
            self.kind.return_value = kind
            with self.assertRaises(SystemExit):
                self.cli_call("stop", "first1", "now")
            with self.assertRaises(SystemExit):
                self.cli_call("continue", "first1", "--rounds", "1")
            req = dict(self.first, status="queued", id="unsafe", owner_continue="first1", continues={"pr": 7})
            self.assertTrue(turn_record.sign("job", req)[2])
        self.assertFalse(dj.cancelled("first1"))
        self.assertFalse(self.root.read_kept_job("unsafe"))

    def test_invalid_input_and_changed_task_are_refused_without_trace_content(self):
        self.finish(task="private edited task")
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.cli_call("continue", "first1", "--rounds", "1")
        for args in (("status", "--pr", "7"), ("status", "private argument"), ("status", "--repo", "r", "--pr", "-1"),
                     ("continue", "first1", "--rounds", "6")):
            with self.assertRaises(SystemExit):
                self.cli_call(*args)
        trace = support.agent_actions("dev_job.status")[-1]
        self.assertEqual((trace["trace_id"], trace["outcome"]), (TRACE, "refused"))
        self.assertNotIn("private", json.dumps(trace))
        self.assertEqual(len(dj.list_jobs()), 1)
