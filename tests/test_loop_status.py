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


class LoopCliCase(unittest.TestCase):
    def setUp(self):
        self.cli = support.load_tool("agent-dev")
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = support.root_activity(self, path / "root")
        self.addCleanup(self.root.trace.TRACE.clear)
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

    def start_first_job(self):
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


class LoopStatusTest(LoopCliCase):
    def setUp(self):
        super().setUp()
        self.start_first_job()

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
        kinds = ("task", "followup", "prsub", "jobfail", "decision", "checkin", "mail", "peer_mail")
        for kind in kinds:
            for args in (("stop", "first1", "now"), ("rounds", "first1", "2")):
                with self.subTest(kind=kind, args=args), support.live_turn(kind), self.assertRaises(SystemExit):
                    self.cli_call(*args)
                with self.subTest(kind=kind, root=args), support.live_turn(kind):
                    self.assertIsNotNone(job_queue.request_control("first1", args[-1])[1], "root refuses too")
        self.assertFalse(dj.cancelled("first1"))
        self.assertIsNone(self.root.job_control("first1")[1].get("rounds"))
        self.finish()
        for args in (("start", "--repo", "r", "--task", "A fresh task."),
                     ("continue", "first1", "--rounds", "1"),
                     ("start", "--repo", "r", "--continue", "7", "--rounds", "1"),
                     ("start", "--repo", "r", "--continue", "7", "--task", "A new task.")):
            support.ROOT_RUNS.clear()
            self.assertIn("Queued job", self.cli_call(*args))
            req, = [req for verb, req in support.ROOT_RUNS if verb == ("sign", "job")]
            self.assertIsNotNone(turn_record.sign("job", req)[0])
            dj.job_path(req["id"]).unlink()
            Path(self.root.KEPT_DIR, req["id"] + ".json").unlink()
            for kind in kinds:
                with self.subTest(args=args, kind=kind), support.live_turn(kind):
                    self.assertEqual(turn_record.current(quiet=True), kind)
                    with self.assertRaises(SystemExit):
                        self.cli_call(*args)
                    self.assertEqual(support.agent_actions(f"dev_job.{args[0]}")[-1]["outcome"], "refused")
                    self.assertTrue(turn_record.sign("job", req)[2])
                    self.assertIsNone(self.root.read_kept_job(req["id"]))
            self.assertEqual(dj.list_jobs(), [self.first])

    def test_legacy_pr_admission_and_expired_copy(self):
        args = ("start", "--repo", "r", "--continue", "7", "--rounds", "2")
        self.finish(status="running")
        with self.assertRaisesRegex(SystemExit, "still active"):
            self.cli_call(*args)
        self.finish()
        dj.save_job(dict(self.first, id="other1", loop_id="other1"))
        with self.assertRaisesRegex(SystemExit, "multiple loops"):
            self.cli_call(*args, "--task", "New task")
        dj.job_path("other1").unlink()
        self.finish(task="private edited task")
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.cli_call(*args)
        self.finish(task="private task")
        Path(self.root.KEPT_DIR, "first1.json").unlink()
        with self.assertRaisesRegex(SystemExit, "specify a new task"):
            self.cli_call(*args)
        self.cli_call(*args, "--task", "New task")
        child = dj.list_jobs()[-1]
        self.assertEqual((child["task"], child["target_repo"]), ("New task", "example/r"))
        with self.assertRaisesRegex(SystemExit, "still active"):
            self.cli_call(*args, "--task", "Duplicate")
        self.assertEqual(len(dj.list_jobs()), 2)

    def test_legacy_pr_uses_signed_source_and_rechecks_after_selection(self):
        self.finish()
        args = ("start", "--repo", "r", "--continue", "#7", "--no-keep-hold", "--title", "New title")
        self.cli_call(*args)
        child = dj.list_jobs()[-1]
        self.assertEqual((child["owner_continue"], child["task"], child["title"]), ("first1", "private task", "New title"))
        self.assertNotIn("keep_hold", child)
        dj.job_path(child["id"]).unlink()

        def race(*_):
            dj.save_job(child)
            return "git@github.com:example/r.git"

        self.remote.side_effect = race
        with self.assertRaisesRegex(SystemExit, "target changed"):
            self.cli_call(*args)
        self.assertEqual(len(dj.list_jobs()), 2)

    def test_branch_alias_rechecks_source_successor_and_push_destination(self):
        self.finish()
        args = ("start", "--repo", "r", "--continue", self.first["branch"])
        good = self.remote.return_value
        self.remote.side_effect = [good, "git@github.com:other/r.git"]
        with self.assertRaisesRegex(SystemExit, "clone changed"):
            self.cli_call(*args)
        self.remote.side_effect = None
        self.cli_call(*args)
        child = dj.list_jobs()[-1]
        self.assertEqual(child["continues"], {"pr": 7, "branch": self.first["branch"]})
        self.assertEqual((child["owner_continue"], child["target_repo"]), ("first1", "example/r"))
        dj.claim(child)
        for extra in ((), ("--task", "Different work")):
            with self.assertRaisesRegex(SystemExit, "still active"):
                self.cli_call(*args, *extra)
        dj.job_path(child["id"]).unlink()
        Path(self.root.KEPT_DIR, "first1.json").unlink()
        with self.assertRaisesRegex(SystemExit, "specify a new task"):
            self.cli_call(*args)
        self.assertEqual(support.agent_actions("dev_job.start")[-1]["outcome"], "refused")
        self.assertEqual(dj.list_jobs(), [self.first])

    def test_branch_reuse_and_branch_only_recovery(self):
        self.finish()
        args = ("start", "--repo", "r", "--continue", self.first["branch"])
        dj.save_job(dict(self.first, id="other1", loop_id="other1", pr_number=8))
        with self.assertRaisesRegex(SystemExit, "multiple PRs"):
            self.cli_call(*args)
        dj.save_job(dict(self.first, id="other1", loop_id="other1", github_repo="other/r"))
        with self.assertRaisesRegex(SystemExit, "multiple repositories"):
            self.cli_call(*args)
        dj.job_path("other1").unlink()
        self.finish(status="failed", pr_number=None)
        self.cli_call(*args)
        child = dj.list_jobs()[-1]
        self.assertEqual(child["continues"], {"branch": self.first["branch"]})
        self.assertEqual(child["task"], self.first["task"])

    def queued(self):
        return [j for j in dj.list_jobs() if j["id"] != "first1"]

    def test_branch_only_recovery_verifies_the_signed_source_and_binds_the_repository(self):
        self.finish(status="failed", pr_number=None)
        branch = self.first["branch"]
        args = ("start", "--repo", "r", "--continue", branch)
        good, wrong = "git@github.com:example/r.git", "git@github.com:other/r.git"
        # The source recorded example/r. A clone that now fetches or pushes elsewhere is refused.
        for fetch, pushes in ((wrong, wrong), (good, wrong), (good, good + "\n" + wrong)):
            self.remote.side_effect = [fetch, pushes]
            with self.subTest(fetch=fetch, pushes=pushes), self.assertRaisesRegex(SystemExit, "clone changed"):
                self.cli_call(*args)
        self.remote.side_effect = None
        self.assertEqual(self.queued(), [])
        # An edited writable record no longer matches root's signed copy.
        self.finish(status="failed", pr_number=None, task="private edited task")
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.cli_call(*args)
        self.assertEqual(self.queued(), [])
        self.finish(status="failed", pr_number=None, task="private task")
        self.cli_call(*args)
        child, = self.queued()
        self.assertEqual(child["continues"], {"branch": branch})
        self.assertEqual((child["owner_continue"], child["source_trace_id"], child["target_repo"], child["task"]),
                         ("first1", self.first["trace_id"], "example/r", "private task"))
        self.assertTrue(self.root.read_kept_job(child["id"]))
        req = [req for verb, req in support.ROOT_RUNS if verb == ("sign", "job")][-1]
        for cont in ({"branch": "agent/other"}, {"pr": 9}, {}):
            with self.subTest(cont=cont):
                self.assertTrue(turn_record.sign("job", dict(req, id="other2", continues=cont))[2])
        # The binding survives until publication: a push destination added later is refused under the Git lock.
        runner = dj.Runner(child, None, None)
        self.addCleanup(runner.logf.close)
        self.remote.side_effect = [good, good + "\n" + wrong]
        with mock.patch.object(runner, "check_cancel"), mock.patch.object(dj.dev_job_git, "vault_git_disabled",
                return_value=False), mock.patch.object(dj.dev_job_git.leases, "repo_name", return_value=None), \
                mock.patch.object(dj.dev_job_git.subprocess, "run") as run, self.assertRaisesRegex(dj.JobError, "clone changed"):
            runner.push_branch(dj.WORKSPACE / "r", branch, "continue")
        run.assert_not_called()
        self.remote.side_effect = None
        # An expired signed copy needs the owner's explicit task, which still gets the repository checks.
        dj.job_path(child["id"]).unlink()
        Path(self.root.KEPT_DIR, "first1.json").unlink()
        with self.assertRaisesRegex(SystemExit, "specify a new task"):
            self.cli_call(*args)
        self.assertEqual(self.queued(), [])
        self.remote.return_value = wrong
        with self.assertRaisesRegex(SystemExit, "clone changed"):
            self.cli_call(*args, "--task", "Recover the branch")
        self.remote.return_value = good
        self.cli_call(*args, "--task", "Recover the branch")
        child, = self.queued()
        self.assertEqual((child["task"], child["target_repo"]), ("Recover the branch", "example/r"))
        self.assertNotIn("owner_continue", child)

    def test_branch_without_history_binds_the_clone_with_an_explicit_task(self):
        args = ("start", "--repo", "r", "--continue", "agent/new-recovery")
        with self.assertRaisesRegex(SystemExit, "pass --task"):
            self.cli_call(*args)
        self.cli_call(*args, "--task", "Recover it")
        child = dj.list_jobs()[-1]
        self.assertEqual((child["continues"], child["target_repo"]), ({"branch": "agent/new-recovery"}, "example/r"))
        self.assertNotIn("owner_continue", child)

    def test_noncanonical_clone_names_are_refused_before_lookup(self):
        self.first["branch"] = dj.job_branch(self.first)
        dj.save_job(self.first)  # an active development job on this branch
        for name in ("r/", "./r", "r/.", "../r"):
            for ref in (self.first["branch"], "7"):
                with self.subTest(name=name, ref=ref), self.assertRaisesRegex(SystemExit, "exact clone name"):
                    self.cli_call("start", "--repo", name, "--continue", ref, "--task", "Different work")
                self.assertEqual(support.agent_actions("dev_job.start")[-1]["reason"], "invalid_repo")
        self.remote.assert_not_called()
        self.assertEqual(dj.list_jobs(), [self.first])

    def test_branch_recovery_rechecks_source_and_repository_under_the_claim_lock(self):
        self.finish(status="failed", pr_number=None)
        args = ("start", "--repo", "r", "--continue", self.first["branch"])
        for extra in ({"github_repo": None}, {"github_repo": "other/r", "status": "done"}):
            def race(*_, extra=extra):
                dj.save_job(dict(self.first, id="other1", loop_id="other1", finished="2026-01-03T00:00:00Z", **extra))
                return "git@github.com:example/r.git"

            self.remote.side_effect = race
            with self.subTest(extra=extra), self.assertRaisesRegex(SystemExit, "target changed|multiple repositories"):
                self.cli_call(*args)
            self.assertEqual(self.queued(), [dj.load_job("other1")])
            dj.job_path("other1").unlink()

    def test_branch_mapping_changes_during_admission(self):
        self.finish()

        def race(*_):
            dj.save_job(dict(self.first, id="other1", loop_id="other1", pr_number=8))
            return "git@github.com:example/r.git"

        self.remote.side_effect = race
        with self.assertRaisesRegex(SystemExit, "multiple PRs"):
            self.cli_call("start", "--repo", "r", "--continue", self.first["branch"])
        self.assertEqual(len(dj.list_jobs()), 2)

    def test_early_end_keeps_the_loop_before_and_after_claim(self):
        for number, cancelled in (("7", True), ("8", False)):
            with self.subTest(cancelled=cancelled):
                self.cli_call("start", "--repo", "r", "--continue", number, "--task", "First task")
                first, = [j for j in dj.list_jobs() if j.get("continues") == {"pr": int(number)}]
                if cancelled:
                    self.cli_call("stop", first["id"], "now")
                else:
                    dj.claim(first)
                    dj.finish_job(first, "failed", "error", "checkout_failed")
                self.assertNotIn("pr_number", dj.load_job(first["id"]))
                self.cli_call("continue", first["id"], "--rounds", "2")
                child, = [j for j in dj.list_jobs() if j.get("owner_continue") == first["id"]]
                for claimed in (False, True):
                    if claimed:
                        dj.claim(child)
                        self.assertEqual(child["loop_id"], first["id"])
                    status = self.cli_call("status", "--repo", "r", "--pr", number)
                    self.assertIn(f"Loop: {first['id']} · Active job: {child['id']}", status)
                    for jid in (first["id"], child["id"]):
                        self.assertEqual(status, self.cli_call("status", jid))

    def test_repeated_cancellation_does_not_create_extra_roots(self):
        self.finish()
        latest = "first1"
        for _ in range(2):
            self.cli_call("continue", latest, "--rounds", "1")
            child, = [j for j in dj.list_jobs() if j["status"] == "queued"]
            latest = child["id"]
            self.cli_call("stop", latest, "now")
        self.cli_call("continue", latest, "--rounds", "1")
        child, = [j for j in dj.list_jobs() if j["status"] == "queued"]
        dj.claim(child)
        self.assertEqual(child["loop_id"], "first1")
        self.assertIn(f"Active job: {child['id']}", self.cli_call("status", "--repo", "r", "--pr", "7"))

    def test_manual_review_alone_supplies_a_verified_task_for_legacy_start(self):
        args = ("start", "--repo", "r", "--continue", "7")
        self.cli_call(*args, "--review-only", "--task", "Check the parser", "--keep-hold")
        review = dj.list_jobs()[-1]
        review.update(status="done", finished=dj.now_iso(), pr_number=7, github_repo="example/r", branch="agent/test")
        dj.save_job(review)
        with self.assertRaisesRegex(SystemExit, "development job"):
            self.cli_call("continue", review["id"], "--rounds", "1")
        dj.save_job(dict(review, task="Edited"))
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.cli_call(*args)
        dj.save_job(review)
        self.cli_call(*args)
        child, = [j for j in dj.list_jobs() if j.get("owner_continue") == review["id"]]
        self.assertEqual((child["task"], child["keep_hold"]), ("Check the parser", True))
        self.assertNotIn("review_only", child)
        self.assertIn(f"Loop: {child['id']}", self.cli_call("status", "--repo", "r", "--pr", "7"))
        dj.job_path(child["id"]).unlink()
        Path(self.root.KEPT_DIR, review["id"] + ".json").unlink()
        with self.assertRaisesRegex(SystemExit, "specify a new task"):
            self.cli_call(*args)
        self.cli_call(*args, "--task", "Fix the parser")

    def test_granted_review_never_supplies_a_task_even_if_the_local_marker_is_removed(self):
        args = ("start", "--repo", "r", "--continue", "7")
        review = dj.new_job("r", agent="claude", account="main", **self.root.signed.review_request(7, HEAD, "example/r"))
        dj.queue_job(review)
        review.update(status="done", finished=dj.now_iso(), pr_number=7, github_repo="example/r", branch="agent/test")
        dj.save_job(review)
        with self.assertRaisesRegex(SystemExit, "pass --task"):
            self.cli_call(*args)
        del review["expected_head"]
        dj.save_job(review)
        with self.assertRaisesRegex(SystemExit, "specify a new task"):
            self.cli_call(*args)
        self.assertEqual(len(dj.list_jobs()), 2)

    def test_mismatched_push_url_blocks_admission_and_publication(self):
        self.finish()
        good = "git@github.com:example/r.git"
        wrong = "git@github.com:other/r.git"
        for pushes in (wrong, good + "\n" + wrong, ""):
            self.remote.side_effect = [good, pushes]
            with self.assertRaisesRegex(SystemExit, "clone changed"):
                self.cli_call("continue", "first1", "--rounds", "1")
            self.assertEqual(self.remote.call_args.args[1:], ("remote", "get-url", "--push", "--all", "origin"))
        self.remote.side_effect = [good, good]
        self.cli_call("continue", "first1", "--rounds", "1")
        runner = dj.Runner(dj.list_jobs()[-1], None, None)
        self.addCleanup(runner.logf.close)
        self.remote.side_effect = [good, good + "\n" + wrong]
        with mock.patch.object(runner, "check_cancel"), mock.patch.object(dj.dev_job_git, "vault_git_disabled",
                return_value=False), mock.patch.object(dj.dev_job_git.leases, "repo_name", return_value=None), \
                mock.patch.object(dj.dev_job_git.subprocess, "run") as run, self.assertRaisesRegex(dj.JobError, "clone changed"):
            runner.push_branch(dj.WORKSPACE / "r", self.first["branch"], "continue")
        run.assert_not_called()
        self.assertEqual(support.agent_actions("dev_job.push")[-1]["outcome"], "error")

    def test_active_review_distinguishes_the_worker_and_observed_heads(self):
        self.finish()
        self.cli_call("continue", "first1", "--rounds", "1")
        child = dj.list_jobs()[-1]
        dj.claim(child)
        child.update(pr_number=7, loop_state={"stage": "started", "step": {"action": "review"},
                                              "state": {"head": HEAD}})
        dj.save_job(child)
        loop_facts.STATE.write_text(json.dumps({"v": 1, "prs": {"r#7": {"head": NEW, "at": 2000000000}}}))
        status = self.cli_call("status", "first1")
        for words in ("Stage: review", "Worker head: aaaaaaa", "Observed PR head: bbbbbbb",
                      "review approved at aaaaaaa (different from observed PR head)"):
            self.assertIn(words, status)
        child["loop_state"]["state"]["head"] = "c" * 40
        dj.save_job(child)
        status = self.cli_call("status", child["id"])
        self.assertIn("Worker head: ccccccc", status)
        self.assertIn("approved at aaaaaaa (older head)", status)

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
