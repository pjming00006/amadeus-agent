"""Interrupt a real local Git job. Use ra-turn's real private records, locks and activity serialization."""

import json
import shutil
import time
import unittest
from unittest import mock

import support
from support import FakeGitHub

support.stub_boto3()
from devjobs import dev_job_worker, dev_jobs, job_queue, loop_facts, loop_recovery, pr_subscriptions  # noqa: E402
from test_dev_jobs_salvage import GitJobTest  # noqa: E402
from test_dev_jobs_sessions import PR_BODY, REVIEW_APPROVE, REVIEW_CHANGES  # noqa: E402
from tracing import tracing, turn_record  # noqa: E402


class Interrupted(BaseException):
    pass


@unittest.skipUnless(shutil.which("git"), "needs git")
class RestartTest(GitJobTest):
    def setUp(self):
        super().setUp()
        support.reset_facts()
        self.addCleanup(support.reset_facts)
        self.enterContext(mock.patch.object(pr_subscriptions, "STATE", self.tmp / "subs.json"))
        self.root = support.root_activity(self, self.tmp / "root")
        self.enterContext(mock.patch.object(turn_record, "_root", support._real_root))
        self.enterContext(mock.patch.object(self.root.trace, "TRACE_DIR", str(self.tmp / "root-traces")))
        self.addCleanup(self.root.trace.TRACE.clear)
        self.tid = tracing.new_trace_id()
        self.enterContext(mock.patch.dict(support.SIGNED_JOBS, {"abcdef": int(time.time())}))
        self.root.keep_job({"id": "abcdef", "trace_id": self.tid, "repo": "r", "agent": "claude",
                            "chat_id": 123, "origin": {"conv_id": "abcd1234"}}, int(time.time()))
        self.root.files.write_private(self.root.CHECKED_FILE, json.dumps(support.SIGNED_JOBS))
        self.steps = [[self.commit("first"), PR_BODY.format(what="first")], REVIEW_CHANGES,
                      [self.commit("one fix"), PR_BODY.format(what="fixed")], REVIEW_APPROVE]

    def facts(self):
        return loop_facts.read("2000-01-01T00:00:00Z")

    def interrupt(self, stage, *, after_fix=False, **kw):
        original = loop_recovery.take

        def crash(job):
            if job["loop_state"]["stage"] == stage and (not after_fix or len(job["step_reports"]) == 2):
                raise Interrupted()
            original(job)

        with mock.patch.object(loop_recovery, "take", crash), \
                mock.patch.object(dev_jobs.Runner, "cleanup", lambda obj: obj.logf.close()), \
                self.assertRaises(Interrupted):
            self.run_job(trace_id=self.tid, **kw)
        self.gh = FakeGitHub.last
        self.enterContext(mock.patch.object(dev_jobs, "GitHub", return_value=self.gh))
        return dev_jobs.load_job("abcdef")

    def restart(self):
        fake = self.popen()
        loop_facts._pending.clear()  # the worker has lost its in-memory retries
        with mock.patch.object(dev_jobs.accounts, "start_chat", side_effect=lambda *a: fake([], env=a[3])), \
                mock.patch.object(turn_record, "check_job", side_effect=AssertionError("replayed claim")):
            dev_job_worker.recover_jobs(dev_jobs.list_jobs(), None, None)
        self.assertEqual(dev_jobs.active_ids(), [])
        return dev_jobs.load_job("abcdef")

    def test_published_changes_resume_once_and_terminal_review_has_its_own_fact(self):
        saved = self.interrupt("published")
        self.assertEqual(len(self.gh.comments()), 1)
        done = self.restart()
        self.assertEqual((done["status"], done.get("verdict"), done.get("completed_rounds")),
                         ("done", "approve", 2), done.get("error") or done.get("attention"))
        self.assertEqual(self.restart(), done)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(self.gh.comments()), 2)
        self.assertEqual(self.origin_log(done["branch"])[:2], ["one fix", "first"])
        self.assertEqual([f["kind"] for f in self.facts()],
                         ["job_pr", "dev_completed", "review_completed", "dev_completed", "review_completed", "job_finish"])
        review = self.facts()[-2]
        self.assertEqual((review["review_status"], review["head"], review["round"], review["verdict"]),
                         ("final_published", done["review_commit"], 2, "approve"))
        self.assertEqual(review["trace_id"], self.tid)
        self.assertNotIn("off-by-one", json.dumps(self.facts()))
        self.assertTrue(turn_record.job_boundary(saved, "take")[1])
        actions = [e for e in support.agent_actions("dev_job.recovery") if e["trace_id"] == self.tid]
        self.assertIn("resumed", [e["reason"] for e in actions])
        self.assertNotIn("off-by-one", json.dumps(actions))

    def test_developed_repair_with_no_subscriber_and_no_second_push(self):
        with mock.patch.object(turn_record, "note_fact", return_value=(None, "offline", False)):
            self.interrupt("developed", max_rounds=1)
        self.assertEqual(self.facts(), [])
        done = self.restart()
        self.assertEqual((done["verdict"], done["completed_rounds"]), ("changes", 1))
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed", "review_completed", "job_finish"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len([c for c in self.gh.calls if c[0] == "open_pr"]), 1)

    def test_published_fix_resumes_with_review_only(self):
        self.interrupt("developed", after_fix=True)
        self.assertEqual(len(self.calls), 3)
        done = self.restart()
        self.assertEqual((done["verdict"], done["completed_rounds"]), ("approve", 2))
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.origin_log(done["branch"])[:2], ["one fix", "first"])
        self.assertEqual(len(self.gh.comments()), 2)
        self.assertEqual(self.restart(), done)

    def test_original_deadline_is_not_renewed(self):
        self.interrupt("developed")
        with mock.patch.object(loop_recovery, "parse_time") as parse:
            parse.return_value.timestamp.return_value = 0
            done = self.restart()
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("deadline", [e["reason"] for e in support.agent_actions("dev_job.recovery")])

    def test_live_refusal_stops_before_dispatch_and_keeps_the_step(self):
        boundary = turn_record.job_boundary
        def refuse(job, stage):
            return ("refused", True) if stage == "take" else boundary(job, stage)
        with mock.patch.object(turn_record, "job_boundary", refuse):
            done = self.run_job(trace_id=self.tid)
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(len(done["step_reports"]), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue((dev_jobs.WORKTREES / "abcdef" / "dev").exists())
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed", "job_finish"])

    def test_report_exception_does_not_stop_resume_or_finish(self):
        self.steps[1] = REVIEW_APPROVE
        self.interrupt("developed")
        with mock.patch.object(loop_facts, "report_facts", side_effect=OSError("offline")):
            done = self.restart()
        self.assertEqual(done["verdict"], "approve")
        self.assertTrue(done["facts_pending"])
        self.assertEqual(self.facts()[-1]["kind"], "job_finish")
        self.assertNotIn("facts_pending", self.restart())
        self.assertEqual(self.facts()[-1]["kind"], "review_completed")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.gh.comments()), 1)

    def test_pending_after_round_stops_before_a_fix(self):
        self.interrupt("published")
        with mock.patch.object(self.root, "owner_chat_turn", return_value=True):
            self.assertIsNone(job_queue.request_control("abcdef", "after-round")[1])
        done = self.restart()
        self.assertEqual((done["verdict"], done["completed_rounds"]), ("changes", 1))
        self.assertTrue(done["stop_after_round"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.facts()[-2]["review_status"], "final_published")

    def test_accepted_exhausted_round_is_not_counted_again(self):
        self.interrupt("accepted", max_rounds=1)
        done = self.restart()
        self.assertEqual((done["verdict"], done["completed_rounds"]), ("changes", 1))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.gh.comments()), 1)
        self.assertEqual(self.facts()[-2]["verdict"], "changes")

    def test_pending_cancel_is_honored_before_the_next_step(self):
        self.interrupt("reviewed")
        with mock.patch.object(self.root, "owner_chat_turn", return_value=True):
            self.assertIsNone(job_queue.request_control("abcdef", "stop")[1])
        self.assertEqual(self.restart()["status"], "cancelled")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.facts()[-1]["kind"], "review_completed")

    def test_a_consumed_fix_is_never_dispatched_again(self):
        saved = self.interrupt("reviewed")
        loop_recovery.take(saved)
        self.assertEqual(self.restart()["verdict"], "needs attention")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.gh.comments()), 1)

    def test_changed_head_never_runs_the_fix(self):
        self.interrupt("reviewed")
        with mock.patch.object(FakeGitHub, "head_sha", return_value="b" * 40):
            done = self.restart()
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.gh.comments()), 1)

    def test_modified_snapshot_and_consumed_step_cannot_dispatch(self):
        saved = self.interrupt("reviewed")
        edited = dict(saved, review_rounds=5, task="do something else")
        dev_jobs.save_job(edited)
        self.assertEqual(self.restart()["verdict"], "needs attention")
        self.assertTrue(turn_record.job_boundary(saved, "take")[1])
        self.assertEqual(len(self.calls), 2)

    def test_lost_ack_never_reposts_or_claims_approval(self):
        self.steps[1] = REVIEW_APPROVE
        comment = FakeGitHub.comment

        def lost(gh, *args, **kw):
            comment(gh, *args, **kw)
            raise Interrupted()

        with mock.patch.object(FakeGitHub, "comment", lost):
            self.interrupt("never")
        done = self.restart()
        self.assertEqual(done["verdict"], "needs attention")
        self.assertFalse(done["review_published"])
        self.assertEqual(self.restart(), done)
        self.assertEqual(len(self.gh.comments()), 1)
        self.assertEqual(self.facts()[-2]["review_status"], "final_local")
        self.assertEqual(self.facts()[-1]["verdict"], "needs_attention")

    def test_settled_approval_before_terminal_save_skips_the_patch_and_review(self):
        self.steps[1] = REVIEW_APPROVE
        with mock.patch.object(dev_jobs.Runner, "end_loop", side_effect=Interrupted):
            saved = self.interrupt("never")
        self.assertEqual(saved["loop_state"]["stage"], "settled")
        with mock.patch.object(dev_jobs.Runner, "publish_followups", side_effect=AssertionError("repeated patch")):
            done = self.restart()
        self.assertEqual((done["verdict"], done["completed_rounds"]), ("approve", 1))
        self.assertEqual(len(self.gh.comments()), 1)
        self.assertEqual(self.facts()[-2]["review_status"], "final_published")

    def test_unconfirmed_publication_before_post_is_not_retried(self):
        with mock.patch.object(FakeGitHub, "comment", side_effect=Interrupted):
            self.interrupt("never")
        self.assertEqual(self.restart()["verdict"], "needs attention")
        self.assertEqual(self.gh.comments(), [])
        self.assertEqual(self.facts()[-2]["review_status"], "final_local")

    def test_root_refuses_nonworker_and_records_only_fixed_metadata(self):
        saved = self.interrupt("developed")
        with mock.patch.object(self.root.turn, "unit_main_pid", return_value=555):
            self.assertTrue(turn_record.job_boundary(saved, "take")[1])
        self.assertEqual(turn_record.job_boundary(saved, "take"), (None, False))
        self.assertTrue(turn_record.job_boundary(saved, "take")[1])
        lines = [json.loads(line) for path in (self.tmp / "root-traces").glob("*.jsonl")
                 for line in path.read_text().splitlines()]
        takes = [e for e in lines if e["action"] == "turn.boundary_job"]
        self.assertEqual([e["outcome"] for e in takes[-3:]], ["refused", "ok", "refused"])
        self.assertTrue(all(e["trace_id"] == self.tid for e in takes))
        self.assertNotIn(saved["task"], json.dumps(takes))
        self.assertNotIn(saved["branch"], json.dumps(takes))
        self.assertNotIn("digest", json.dumps(takes))

    def test_review_only_recovers_the_review_without_new_turns(self):
        branch = "agent/review-only"
        self.sh(self.clone, "switch", "-c", branch)
        self.commit("change")(self.clone)
        self.sh(self.clone, "push", "origin", branch)
        self.sh(self.clone, "switch", "main")
        FakeGitHub.prs[7] = {"number": 7, "html_url": "https://github.com/owner/repo/pull/7", "state": "open",
                             "head": {"ref": branch, "repo": {"full_name": "owner/repo"}}, "base": {"ref": "main"}}
        self.steps = [REVIEW_APPROVE]
        self.interrupt("published", review_only=True, continues={"pr": 7})
        done = self.restart()
        self.assertEqual((done["verdict"], done["completed_rounds"]), ("approve", 1))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "review_completed", "job_finish"])
        self.assertEqual(self.facts()[1]["review_status"], "final_published")

    def test_missing_review_after_finish_and_a_lost_finish_ack(self):
        self.steps[1] = REVIEW_APPROVE
        note = turn_record.note_fact
        def skip_review(kind, **kw):
            return (None, "offline", False) if kind == "review_completed" else note(kind, **kw)
        with mock.patch.object(turn_record, "note_fact", skip_review):
            done = self.run_job(trace_id=self.tid)
        self.assertTrue(done["facts_pending"])
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed", "job_finish"])
        self.assertNotIn("facts_pending", self.restart())
        self.assertEqual(self.facts()[-1]["review_status"], "final_published")
        lines = [json.loads(line) for path in (self.tmp / "root/activity").glob("*.jsonl")
                 for line in path.read_text().splitlines()]
        self.assertEqual(sum(line["action"] == "finish" for line in lines), 1)

    def test_finish_retry_after_terminal_save_never_republishes(self):
        self.steps[1] = REVIEW_APPROVE
        with mock.patch.object(turn_record, "note_job", return_value=(None, "offline", False)):
            done = self.run_job(trace_id=self.tid)
        self.assertTrue(done["facts_pending"])
        self.assertEqual(self.facts()[-1]["kind"], "review_completed")
        repaired = self.restart()
        self.assertNotIn("facts_pending", repaired)
        self.assertEqual(self.restart(), repaired)
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed", "review_completed", "job_finish"])
        self.assertEqual(len(self.gh.comments()), 1)
