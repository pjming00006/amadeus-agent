"""Interrupt a real local Git job. Use ra-turn's real private records, locks and activity serialization."""

import json
import shutil
import subprocess
import time
import unittest
from unittest import mock

import support
from support import FakeGitHub

support.stub_boto3()
from devjobs import dev_job_worker, dev_jobs, job_queue, loop_facts, loop_recovery, pr_subscriptions  # noqa: E402
from devjobs import dev_job_cards, dev_job_routing  # noqa: E402
from chat.notice_format import Detailed  # noqa: E402
from ra_common import agent_profiles  # noqa: E402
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
        def start(agent, account, session, extra, root):
            self.sessions.append(session)
            self.last_route = agent, account, extra["RA_REVIEW_MODEL"]
            return fake([], env=extra)
        loop_facts._pending.clear()  # the worker has lost its in-memory retries
        with mock.patch.object(dev_jobs.accounts, "start_chat", start), \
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
        self.assertEqual(self.sessions, [None, None, None, "s2"])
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
        profile = agent_profiles.Profile("p-" + "1" * 24, "other", "codex", "alt", "dev-model",
                                         {}, review_model="review-model")
        with mock.patch.object(dev_job_routing.named_profiles, "load", return_value={profile.id: profile}), \
                mock.patch.object(dev_job_routing, "route_problem", return_value=(None, None)):
            self.interrupt("developed", after_fix=True, route_id=profile.id)
            self.assertEqual(len(self.calls), 3)
            done = self.restart()
        self.assertEqual((done["verdict"], done["completed_rounds"]), ("approve", 2))
        self.assertEqual(self.sessions[-1], "s2")
        self.assertEqual(self.last_route, ("codex", "alt", "review-model"))
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.origin_log(done["branch"])[:2], ["one fix", "first"])
        self.assertEqual(len(self.gh.comments()), 2)
        self.assertEqual(self.restart(), done)

    def test_original_deadline_is_not_renewed(self):
        saved = self.interrupt("developed")
        with mock.patch.object(loop_recovery, "time", wraps=time) as clock:
            clock.time.return_value = saved["loop_state"]["deadline"] + 1
            done = self.restart()
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("deadline", [e["reason"] for e in support.agent_actions("dev_job.recovery")])

    def test_completed_lease_wait_extends_the_authenticated_deadline(self):
        def wait(_):
            with mock.patch.object(dev_jobs.leases, "time", wraps=time) as clock:
                clock.monotonic.side_effect = [100, 700]
                self.runner.wait_for("holder", "busy", ignore_pr_holds=True)
        self.steps[0].insert(1, wait)
        self.steps[1] = REVIEW_APPROVE
        saved = self.interrupt("developed")
        original = time.time() + saved["timeout_minutes"] * 60
        self.assertGreater(saved["loop_state"]["deadline"], original + 590)
        with mock.patch.object(loop_recovery, "time", wraps=time) as clock:
            clock.time.return_value = original + 60
            self.assertEqual(self.restart()["verdict"], "approve")

    def test_interrupted_pr_edit_keeps_the_confirmed_fix(self):
        with mock.patch.object(FakeGitHub, "update_pr_body", side_effect=Interrupted) as edit:
            with mock.patch.object(turn_record, "note_fact", return_value=(None, "offline", False)):
                saved = self.interrupt("never")
            self.assertEqual(saved["loop_state"]["stage"], "pushed")
            self.assertEqual(len(saved["step_reports"]), 2)
            done = self.restart()
            self.assertEqual(self.restart(), done)
            edit.assert_called_once()
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(len(self.calls), 3)
        fixes = [f for f in self.facts() if f["kind"] == "dev_completed" and f["round"] == 1]
        self.assertEqual([f["head"] for f in fixes], [self.sh(self.origin, "rev-parse", done["branch"])])

    def test_lost_push_response_reconciles_on_the_exact_remote_head(self):
        git = dev_jobs.git
        def lose_ack(cwd, *args, **kwargs):
            result = git(cwd, *args, **kwargs)
            if args[0] == "push" and len(self.calls) == 3:
                raise Interrupted()
            return result
        with mock.patch.object(dev_jobs, "git", lose_ack):
            saved = self.interrupt("never")
        self.assertEqual(saved["loop_state"]["stage"], "push_pending")
        done = self.restart()
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(done["step_reports"][-1]["head"], saved["pending_push"]["head"])
        self.assertEqual(len([f for f in self.facts() if f["kind"] == "dev_completed"]), 2)
        self.assertEqual(self.restart(), done)
        self.assertEqual(len(self.calls), 3)

    def test_push_attestation_before_local_save_keeps_the_pending_evidence(self):
        save = dev_jobs.save_job
        def crash(job):
            if job.get("loop_state", {}).get("stage") == "pushed":
                raise Interrupted()
            save(job)
        with mock.patch.object(dev_jobs, "save_job", crash):
            saved = self.interrupt("never")
        self.assertEqual(saved["loop_state"]["stage"], "push_pending")
        done = self.restart()
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(done["step_reports"][-1]["head"], saved["pending_push"]["head"])
        self.assertEqual(len([f for f in self.facts() if f["kind"] == "dev_completed"]), 2)

    def test_git_timeout_after_remote_acceptance_records_fix_without_edit_or_retry(self):
        git = dev_jobs.git
        attempts = []

        def lose_ack(cwd, *args, **kwargs):
            result = git(cwd, *args, **kwargs)
            if args[0] == "push" and len(self.calls) == 3:
                attempts.append(args)
                raise subprocess.TimeoutExpired("git push", 300)
            return result

        with mock.patch.object(dev_jobs, "git", lose_ack), mock.patch.object(FakeGitHub, "update_pr_body") as edit:
            done = self.run_job(trace_id=self.tid)
            self.assertEqual(self.restart(), done)
            self.assertEqual(self.restart(), done)
            edit.assert_not_called()
        self.assertEqual((done["status"], done["verdict"]), ("done", "needs attention"))
        self.assertEqual((len(self.calls), len(attempts)), (3, 1))
        self.assertNotIn("pending_push", done)
        head = self.sh(self.origin, "rev-parse", done["branch"])
        self.assertEqual(done["step_reports"][-1]["head"], head)
        fixes = [f for f in self.facts() if f["kind"] == "dev_completed" and f["round"] == 1]
        self.assertEqual([f["head"] for f in fixes], [head])
        self.assertEqual(self.facts()[-1]["verdict"], "needs_attention")
        self.assertIn("push_confirmed", [e["reason"] for e in support.agent_actions("dev_job.recovery")
                                         if e["trace_id"] == self.tid])

    def test_git_error_without_remote_acceptance_keeps_intent_for_inspection(self):
        git = dev_jobs.git

        def reject(cwd, *args, **kwargs):
            if args[0] == "push" and len(self.calls) == 3:
                raise dev_jobs.JobError("git push failed")
            return git(cwd, *args, **kwargs)

        with mock.patch.object(dev_jobs, "git", reject), mock.patch.object(FakeGitHub, "update_pr_body") as edit:
            done = self.run_job(trace_id=self.tid)
            self.assertEqual(self.restart(), done)
            edit.assert_not_called()
        self.assertEqual(done["verdict"], "needs attention")
        self.assertNotEqual(done["pending_push"]["head"], self.sh(self.origin, "rev-parse", done["branch"]))
        self.assertEqual(len([f for f in self.facts() if f["kind"] == "dev_completed"]), 1)
        self.assertIn("push_unverified", [e["reason"] for e in support.agent_actions("dev_job.recovery")
                                          if e["trace_id"] == self.tid])

    def test_description_only_fix_attested_before_local_save_repairs_once(self):
        self.steps[2] = PR_BODY.format(what="description only")
        save = dev_jobs.save_job

        def crash(job):
            if job.get("loop_state", {}).get("stage") == "developed" and len(job["step_reports"]) == 2:
                raise Interrupted()
            save(job)

        with mock.patch.object(dev_jobs, "save_job", crash):
            saved = self.interrupt("never")
        self.assertEqual(saved["loop_state"]["stage"], "edit_pending")
        changed = dict(saved, pending_edit=dict(saved["pending_edit"], summary="changed"))
        self.assertFalse(loop_recovery.verify_reports(changed))
        self.assertEqual(len(changed["step_reports"]), 1)
        done = self.restart()
        self.assertEqual(self.restart(), done)
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len([c for c in self.gh.calls if c[0] == "update_pr_body"]), 1)
        self.assertNotIn("pending_edit", done)
        self.assertEqual(done["step_reports"][-1]["summary"], saved["pending_edit"]["summary"])
        fixes = [f for f in self.facts() if f["kind"] == "dev_completed" and f["round"] == 1]
        self.assertEqual([f["head"] for f in fixes], [saved["pending_edit"]["head"]])
        self.assertEqual([f["verdict"] for f in self.facts() if f["kind"] == "job_finish"], ["needs_attention"])

    def test_unconfirmed_description_edit_is_never_repeated_or_reported(self):
        self.steps[2] = PR_BODY.format(what="description only")
        with mock.patch.object(FakeGitHub, "update_pr_body", side_effect=Interrupted) as edit:
            self.interrupt("never")
            done = self.restart()
            self.assertEqual(self.restart(), done)
            edit.assert_called_once()
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(len(done["step_reports"]), 1)
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed", "review_completed", "job_finish"])

    def test_unconfirmed_push_on_a_different_head_cannot_create_a_fix_fact(self):
        git = dev_jobs.git
        def crash(cwd, *args, **kwargs):
            if args[0] == "push" and len(self.calls) == 3:
                raise Interrupted()
            return git(cwd, *args, **kwargs)
        with mock.patch.object(dev_jobs, "git", crash):
            self.interrupt("never")
        done = self.restart()
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(len(done["step_reports"]), 1)
        self.assertEqual(len([f for f in self.facts() if f["kind"] == "dev_completed"]), 1)
        self.assertIn("push_unverified", [e["reason"] for e in support.agent_actions("dev_job.recovery")])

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
        save = dev_jobs.save_job
        def crash(job):
            if job["status"] == "done":
                raise Interrupted()
            save(job)
        with mock.patch.object(dev_jobs, "save_job", crash):
            saved = self.interrupt("never")
        self.assertEqual(saved["loop_state"]["stage"], "settled")
        with mock.patch.object(dev_jobs.Runner, "publish_followups", side_effect=AssertionError("repeated patch")):
            done = self.restart()
        self.assertEqual((done["verdict"], done["completed_rounds"]), ("approve", 1))
        self.assertEqual(len(self.gh.comments()), 1)
        self.assertEqual(self.facts()[-2]["review_status"], "final_published")

    def test_interruption_after_root_close_finds_the_terminal_save(self):
        self.steps[1] = REVIEW_APPROVE
        boundary = turn_record.job_boundary
        def crash(job, stage):
            result = boundary(job, stage)
            if stage == "close":
                self.assertEqual(result, (None, False))
                raise Interrupted()
            return result
        with mock.patch.object(turn_record, "job_boundary", crash):
            saved = self.interrupt("never")
        self.assertEqual(saved["status"], "done")
        self.assertTrue(saved["facts_pending"])
        done = self.restart()
        self.assertEqual(self.restart(), done)
        self.assertEqual(done["verdict"], "approve")
        self.assertEqual([f["kind"] for f in self.facts()][-2:], ["review_completed", "job_finish"])
        self.assertEqual(len(self.calls), 2)

    def test_root_outage_at_close_and_both_writers_uses_settled_evidence(self):
        self.steps[1] = REVIEW_APPROVE
        root = turn_record._root
        offline = False
        def outage(argv, data, *args, **kwargs):
            nonlocal offline
            if argv == ["boundary", "job"] and data["stage"] == "close":
                offline = True
            return (None, "offline", False) if offline else root(argv, data, *args, **kwargs)
        with mock.patch.object(turn_record, "_root", outage):
            saved = self.run_job(trace_id=self.tid)
        self.assertTrue(saved["facts_pending"])
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed"])
        self.assertTrue(turn_record.job_boundary(dict(saved, verdict="changes"), "repair")[1])
        done = self.restart()
        self.assertNotIn("facts_pending", done)
        self.assertEqual(self.restart(), done)
        self.assertEqual([f["kind"] for f in self.facts()][-2:], ["review_completed", "job_finish"])
        self.assertEqual(self.facts()[-1]["verdict"], "approve")
        self.assertEqual(len(self.calls), 2)

    def test_failed_publication_survives_interruption_before_close(self):
        boundary = turn_record.job_boundary
        def crash(job, stage):
            if stage == "close":
                raise Interrupted()
            return boundary(job, stage)
        with mock.patch.object(turn_record, "job_boundary", crash), \
                mock.patch.object(FakeGitHub, "comment", side_effect=OSError("offline")):
            saved = self.interrupt("never")
        self.assertEqual(saved["status"], "failed")
        done = self.restart()
        self.assertEqual(self.restart(), done)
        self.assertEqual(done["status"], "failed")
        self.assertNotIn("facts_pending", done)
        self.assertEqual(self.facts()[-2]["review_status"], "final_local")
        self.assertEqual(self.facts()[-1]["verdict"], "failed")
        self.assertEqual(len(self.calls), 2)

    def fail_before_prepare(self):
        self.steps[1] = REVIEW_APPROVE
        root = turn_record._root
        missed = []

        def outage(argv, data, *args, **kwargs):
            if missed or (argv == ["take", "job"] and data.get("now_only")
                          and self.runner.job["loop_state"]["stage"] == "publication_pending"):
                missed.append(data.get("stage") or data.get("kind") or data.get("event") or "control")
                return None, "offline", False
            return root(argv, data, *args, **kwargs)

        with mock.patch.object(turn_record, "_root", outage):
            saved = self.run_job(trace_id=self.tid)
        self.assertEqual(saved["status"], "failed")
        self.assertTrue(saved["facts_pending"])
        self.assertTrue({"control", "prepare", "close", "review_completed", "failed"} <= set(missed), missed)
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed"])
        return saved

    def assert_needs_attention(self, done, claimed):
        """Every owner-facing view shows the inspection step and never the rejected outcome."""
        self.assertTrue(done["facts_unverified"])
        self.assertNotIn("facts_pending", done)
        self.assertEqual((done["status"], done["verdict"]), ("done", "needs attention"))
        self.assertIn("Check the saved worktree", done["attention"])
        self.assertEqual({k: done["unverified_outcome"].get(k) for k in claimed}, claimed)
        card = dev_job_cards.job_card(done)
        self.assertTrue(card.startswith("⚠️"), card)
        self.assertIn("needs attention · outcome not verified", card)
        self.assertIn("Check: the saved worktree, the PR and its reviews", card)
        listing = dev_jobs.jobs_summary("UTC")
        shown = dev_jobs.describe(done, verbose=True, tz_name="UTC")
        for text in (card, listing, shown.split(Detailed.marker.strip())[0]):
            self.assertNotIn("✅", text)
            self.assertNotIn("❌", text)
            self.assertNotIn("approved", text)
            self.assertNotIn("failed", text)
        self.assertIn("⚠️", listing)
        self.assertIn("Check:", shown)

    def test_failure_root_never_saw_repairs_reports_and_needs_attention(self):
        saved = self.fail_before_prepare()
        for claim in (saved, dict(saved, status="done", verdict="approve")):
            self.assertTrue(turn_record.job_boundary(claim, "repair")[1])
        done = self.restart()
        self.assert_needs_attention(done, {"status": "failed"})
        self.assertEqual(self.restart(), done)
        self.assertEqual(self.gh.comments(), [])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed", "review_completed"])
        self.assertEqual(self.facts()[-1]["review_status"], "final_local")
        self.assertTrue(all(f["trace_id"] == self.tid for f in self.facts()))

    def test_unverified_outcome_can_only_repair_authenticated_reports(self):
        saved = self.fail_before_prepare()
        dev_jobs.save_job(dict(saved, status="done", verdict="approve"))
        done = self.restart()
        self.assert_needs_attention(done, {"status": "done", "verdict": "approve"})
        self.assertEqual(self.restart(), done)
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed", "review_completed"])
        self.assertEqual(self.facts()[-1]["review_status"], "final_local")
        actions = [e for e in support.agent_actions("dev_job.recovery") if e["trace_id"] == self.tid]
        self.assertIn("reports_only", [e["reason"] for e in actions])
        self.assertNotIn(saved["task"], json.dumps(actions))

    def test_running_record_claiming_failure_cannot_finish_as_failed(self):
        saved = self.interrupt("developed")
        claim = dict(saved, status="failed", facts_pending=True, finished=dev_jobs.now_iso())
        self.assertTrue(turn_record.job_boundary(claim, "repair")[1])  # root never saw this failure
        dev_jobs.save_job(claim)
        done = self.restart()
        self.assert_needs_attention(done, {"status": "failed"})
        self.assertEqual(self.restart(), done)
        self.assertNotIn("job_finish", [f["kind"] for f in self.facts()])
        self.assertEqual(len(self.calls), 1)
        actions = [e for e in support.agent_actions("dev_job.recovery") if e["trace_id"] == self.tid]
        self.assertIn("reports_only", [e["reason"] for e in actions])

    def test_root_refuses_an_advance_settlement_at_a_running_boundary(self):
        saved = self.interrupt("developed")
        req = {"id": saved["id"], "trace_id": self.tid, "stage": "record", "digest": "0" * 64,
               "reports": turn_record.report_digest(saved),
               "settlement": turn_record.report_digest(dict(saved, status="failed"))}
        self.assertTrue(turn_record._root(["boundary", "job"], req, trace_id=self.tid)[2])
        self.assertTrue(turn_record.job_boundary(dict(saved, status="failed"), "repair")[1])

    def test_startup_outage_retries_only_the_interrupted_reports(self):
        with mock.patch.object(turn_record, "note_fact", return_value=(None, "offline", False)):
            saved = self.interrupt("published")
        with mock.patch.object(turn_record, "job_boundary", return_value=("offline", False)):
            stopped = self.restart()
        self.assertTrue(stopped["facts_pending"])
        self.assertEqual(stopped["verdict"], "needs attention")
        self.assertEqual(stopped["review_reports"], saved["review_reports"])
        self.assertEqual(self.facts(), [])
        done = self.restart()
        self.assertNotIn("facts_pending", done)
        self.assertEqual(self.restart(), done)
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed", "review_completed", "job_finish"])
        self.assertEqual(self.facts()[-1]["verdict"], "needs_attention")
        self.assertTrue(turn_record.job_boundary(saved, "take")[1])
        self.assertEqual(len(self.calls), 2)
        actions = [e for e in support.agent_actions("dev_job.recovery") if e["trace_id"] == self.tid]
        self.assertIn("root_unavailable", [e["reason"] for e in actions])
        self.assertNotIn("off-by-one", json.dumps(actions))

    def test_tampered_reports_after_an_outage_are_refused_once(self):
        self.interrupt("published")
        with mock.patch.object(turn_record, "job_boundary", return_value=("offline", False)):
            stopped = self.restart()
        stopped["review_reports"][0]["verdict"] = "approve"
        dev_jobs.save_job(stopped)
        done = self.restart()
        self.assertTrue(done["facts_unverified"])
        self.assertNotIn("facts_pending", done)
        with mock.patch.object(turn_record, "job_boundary", side_effect=AssertionError("retried refusal")):
            self.assertEqual(self.restart(), done)
        self.assertEqual([f["kind"] for f in self.facts()], ["job_pr", "dev_completed"])

    def test_unconfirmed_publication_before_post_is_not_retried(self):
        with mock.patch.object(FakeGitHub, "comment", side_effect=Interrupted):
            self.interrupt("never")
        self.assertEqual(self.restart()["verdict"], "needs attention")
        self.assertEqual(self.gh.comments(), [])
        self.assertEqual(self.facts()[-2]["review_status"], "final_local")

    def test_root_attested_review_survives_interruption_before_published_save(self):
        save = dev_jobs.save_job
        def crash(job):
            if job.get("loop_state", {}).get("stage") == "published":
                raise Interrupted()
            save(job)
        with mock.patch.object(dev_jobs, "save_job", crash):
            saved = self.interrupt("never")
        self.assertFalse(saved["review_published"])
        done = self.restart()
        self.assertEqual(self.restart(), done)
        self.assertTrue(done["review_published"])
        self.assertEqual(done["verdict"], "needs attention")
        self.assertEqual(self.facts()[-2]["review_status"], "final_published")
        self.assertEqual(self.facts()[-2]["verdict"], "changes")
        self.assertEqual(len(self.gh.comments()), 1)
        self.assertEqual(len(self.calls), 2)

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
