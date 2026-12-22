"""Dev job queue order (host/lib/devjobs/dev_jobs.py next_job/queue_order/jobs_ahead): sync jobs (lib/devjobs/pr_sync.py) run
before other queued jobs, oldest first within each group; the running job is never interrupted; /jobs, the
agent-dev start line and the Sync tap answer show that order."""

import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import support

support.stub_boto3()
from devjobs import dev_jobs  # noqa: E402

NOW = datetime(2026, 12, 2, 3, 50, tzinfo=timezone.utc)
LA = "America/Los_Angeles"


def job(jid, status, created, **kw):
    return {"id": jid, "status": status, "created": created, "title": f"title {jid}", "agent": "claude",
            "account": "main", "repo": "r", "task": "task text", **kw}


def ids(jobs):
    return [j["id"] for j in jobs]


class Stop(Exception):
    pass


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        for name, value in (("JOBS_DIR", self.tmp / "jobs"),
                            ("WORKSPACE", self.tmp / "workspace")):
            p = mock.patch.object(dev_jobs, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        p = mock.patch("host_config.default_agent", return_value="claude")
        p.start()
        self.addCleanup(p.stop)

    def save(self, *jobs):
        for j in jobs:
            dev_jobs.save_job(j)

    def test_sync_job_queued_after_two_normal_jobs_runs_next(self):
        self.save(job("norm01", "queued", "2026-12-02T03:00:00Z"), job("norm02", "queued", "2026-12-02T03:10:00Z"),
                  job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True))
        jobs = dev_jobs.list_jobs()
        self.assertEqual(dev_jobs.next_job(jobs)["id"], "sync01")
        self.assertEqual(ids(dev_jobs.queue_order(jobs)), ["sync01", "norm01", "norm02"])

    def test_sync_jobs_keep_fifo_among_themselves(self):
        self.save(job("norm01", "queued", "2026-12-02T03:00:00Z"),
                  job("sync02", "queued", "2026-12-02T03:30:00Z", sync=True),
                  job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True))
        self.assertEqual(ids(dev_jobs.queue_order(dev_jobs.list_jobs())), ["sync01", "sync02", "norm01"])

    def test_continued_jobs_follow_sync_and_precede_new_jobs(self):
        self.save(job("norm01", "queued", "2026-12-02T03:00:00Z"),
                  job("cont02", "queued", "2026-12-02T03:30:00Z", continues={"pr": 7}),
                  job("cont01", "queued", "2026-12-02T03:20:00Z", continues={"pr": 8}),
                  job("sync01", "queued", "2026-12-02T03:40:00Z", sync=True, continues={"pr": 9}))
        self.assertEqual(ids(dev_jobs.queue_order(dev_jobs.list_jobs())), ["sync01", "cont01", "cont02", "norm01"])

    def test_no_queued_job(self):
        self.save(job("run001", "running", "2026-12-02T03:00:00Z"), job("done01", "done", "2026-12-02T02:00:00Z",
                                                                         sync=True))
        self.assertIsNone(dev_jobs.next_job(dev_jobs.list_jobs()))

    def test_jobs_ahead(self):
        self.save(job("run001", "running", "2026-12-02T02:00:00Z"), job("norm01", "queued", "2026-12-02T03:00:00Z"),
                  job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True))
        jobs = dev_jobs.list_jobs()
        self.assertEqual(ids(dev_jobs.jobs_ahead(jobs, "sync01")), ["run001"])
        self.assertEqual(ids(dev_jobs.jobs_ahead(jobs, "norm01")), ["run001", "sync01"])

    def test_running_job_is_not_interrupted(self):
        """A sync job queued while a normal job runs waits for it, then goes before the older normal job."""
        self.save(job("norm01", "queued", "2026-12-02T03:00:00Z"), job("norm02", "queued", "2026-12-02T03:10:00Z"))
        events = []

        def run_job(j, tg, chat):
            events.append(("start", j["id"]))
            j["status"] = "running"
            dev_jobs.save_job(j)
            if j["id"] == "norm01":  # the owner taps Sync while norm01 runs
                self.save(job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True))
            events.append(("end", j["id"]))
            j["status"] = "done"
            dev_jobs.save_job(j)

        def sleep(_):
            if not dev_jobs.next_job(dev_jobs.list_jobs()):
                raise Stop

        def spawn(j, tg, chat):  # synchronously, as a thread that already ended
            run_job(j, tg, chat)
            return mock.Mock(is_alive=lambda: False)

        with mock.patch.object(dev_jobs, "spawn", spawn), mock.patch.object(dev_jobs, "notice_channel",
                                                                                 lambda: (None, None)), \
                mock.patch.object(dev_jobs, "code_hash", lambda: "same"), \
                mock.patch.object(dev_jobs, "root_checked", lambda *a: True), \
                mock.patch("devjobs.dev_job_worker.keep_awake"), \
                mock.patch.object(dev_jobs.time, "sleep", sleep), self.assertRaises(Stop):
            dev_jobs.main()
        self.assertEqual(events, [("start", "norm01"), ("end", "norm01"), ("start", "sync01"), ("end", "sync01"),
                                  ("start", "norm02"), ("end", "norm02")])

    def test_jobs_list_order_and_priority_mark(self):
        self.save(job("run001", "running", "2026-12-02T03:00:00Z", started="2026-12-02T03:00:00Z"),
                  job("norm01", "queued", "2026-12-02T03:10:00Z"),
                  job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True),
                  job("done01", "done", "2026-12-02T01:00:00Z", sync=True, started="2026-12-02T01:00:00Z",
                      finished="2026-12-02T01:10:00Z"))
        lines = [b.split("\n")[0] for b in dev_jobs.jobs_summary(LA, NOW).split("\n\n")]
        self.assertEqual(lines[1:], ["▶️ 19:00 → started 19:00 · run001 · running 50m · claude-main",
                                     "⏳ 19:20 · sync01 · queued (#1 in line) · priority · waiting 30m · claude-main",
                                     "⏳ 19:10 · norm01 · queued (#2 in line) · waiting 40m · claude-main",
                                     "✅ 17:00 → 17:10 · done01 · ran 10m · claude-main"])

    def test_agent_dev_start_counts_the_jobs_ahead(self):
        (self.tmp / "workspace/r/.git").mkdir(parents=True)
        self.save(job("run001", "running", "2026-12-02T02:00:00Z"),
                  job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True),
                  job("norm01", "queued", "2026-12-02T03:00:00Z"))
        agent_dev = support.load_tool("agent-dev")
        argv = ["agent-dev", "start", "--repo", "r", "--profile", "claude-main", "--task", "A change."]
        with mock.patch.object(agent_dev.job_routes.accounts, "logged_in", lambda *a, **k: True), \
                mock.patch.object(sys, "argv", argv), mock.patch("builtins.print") as out, \
                mock.patch.dict(os.environ, {"RA_TRACE_ID": "t_adc0000000000006"}):
            agent_dev.main()
        self.assertIn("(3 job(s) ahead; waits: lease overlap with run001 in r)", out.call_args[0][0])
        ev = support.agent_actions("dev_job.queue")[-1]
        queued = dev_jobs.load_job(ev["meta"]["job_id"])
        self.assertEqual((ev["trace_id"], ev["outcome"], ev["reason"], ev["meta"]),
                         (queued["trace_id"], "ok", None,
                          {"job_id": queued["id"], "origin_trace_id": "t_adc0000000000006"}))

    def test_start_refusal_uses_origin_trace_without_cli_arguments(self):
        agent_dev = support.load_tool("agent-dev")
        argv = ["agent-dev", "start", "--repo", "missing", "--task", "private prompt"]
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, {"RA_TRACE_ID": "t_adc0000000000007"}), \
                self.assertRaises(SystemExit):
            agent_dev.main()
        ev = support.agent_actions("dev_job.start")[-1]
        self.assertEqual((ev["trace_id"], ev["outcome"], ev["reason"], ev["meta"]),
                         ("t_adc0000000000007", "refused", "clone_missing", {}))


class QueueTraceTest(unittest.TestCase):
    """queue_job gives a job its trace id and the queuing turn's, and hands root the trace; root_checked traces a job
    root wouldn't run."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        p = mock.patch.object(dev_jobs, "JOBS_DIR", self.tmp / "jobs")
        p.start()
        self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        support.ROOT_CALLS.clear()

    def test_queue_job_traces(self):
        new = dev_jobs.new_job("r", "Fix it", "", "claude", "main")
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": "t_0123456789abcdef"}):
            dev_jobs.queue_job(new)
        saved = dev_jobs.load_job(new["id"])
        self.assertEqual(saved["origin_trace_id"], "t_0123456789abcdef")
        self.assertRegex(saved["trace_id"], r"^t_[0-9a-f]{16}$")
        self.assertEqual(support.ROOT_CALLS, [("sign_job", "t_0123456789abcdef"), ("note_job", saved["trace_id"])])
        self.assertTrue(dev_jobs.root_checked(saved, None, "42"), "both ids are signed with the rest")
        self.assertEqual(support.ROOT_CALLS[-1], ("check_job", saved["trace_id"]))

    def test_each_published_job_state_goes_to_the_activity_log_once(self):
        for status in ("done", "failed"):
            new = dev_jobs.new_job("r", "Private job task", "", "claude", "main")
            support.JOB_NOTES.clear()
            dev_jobs.queue_job(new)
            new.update(pr_number=12, verdict="changes", round=2,
                       review_reports=[{"round": 2, "head": "a" * 40, "verdict": "changes", "findings": ["x", "y"]}])
            dev_jobs.finish_job(new, status, "ok" if status == "done" else "error")
            expected = [{"job": new["id"], "event": "queued", "trace_id": new["trace_id"]},
                        {"job": new["id"], "event": status, "trace_id": new["trace_id"], "pr": 12,
                         **({"round": 2, "findings": 2, "verdict": "changes"} if status == "done"
                            else {"verdict": "failed"})}]
            self.assertEqual(support.JOB_NOTES, expected)
            events = [e for e in support.agent_actions("dev_job.activity") if e["trace_id"] == new["trace_id"]]
            self.assertEqual([(e["outcome"], e["meta"]) for e in events],
                             [("ok", {"job_id": new["id"], "event": "queued"}),
                              ("ok", {"job_id": new["id"], "event": status})])
            self.assertNotIn("Private job task", json.dumps(events + support.JOB_NOTES))

    def test_the_queued_note_goes_to_root_before_the_worker_can_claim(self):
        """Root notes a queueing only before the job ran, and the worker claims (and has root check) under the
        claim lock: the note goes while queue_job still holds it."""
        import fcntl
        held = []

        def note_job(job_id, event, run=None, trace_id=None, **meta):
            with (dev_jobs.JOBS_DIR / ".claim.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                    fcntl.flock(lock, fcntl.LOCK_UN)
                except BlockingIOError:
                    held.append(True)
            return {"ok": True}, None, False

        new = dev_jobs.new_job("r", "Fix it", "", "claude", "main")
        with mock.patch.object(support.turn_record, "note_job", note_job):
            dev_jobs.queue_job(new)
        self.assertEqual(held, [True])

    def test_a_lock_or_save_failure_is_traced_on_the_job(self):
        from devjobs import job_queue
        for jid, patch in (("lock01", mock.patch.object(job_queue, "job_claim_lock", side_effect=OSError("lock"))),
                           ("save01", mock.patch.object(dev_jobs, "save_job", side_effect=OSError("save")))):
            new = dict(dev_jobs.new_job("r", "Fix it", "", "claude", "main"), id=jid)
            support.JOB_NOTES.clear()
            with self.subTest(jid=jid), patch, self.assertRaises(OSError):
                dev_jobs.queue_job(new)
            (ev,) = [e for e in support.agent_actions("dev_job.queue") if e["meta"].get("job_id") == jid]
            self.assertEqual((ev["outcome"], ev["reason"]), ("error", "queue_write_failed"))
            self.assertEqual(support.JOB_NOTES, [], "nothing noted for a job that isn't in the queue")

    def test_cancelled_jobs_are_not_noted(self):
        new = dev_jobs.new_job("r", "Fix it", "", "claude", "main")
        dev_jobs.queue_job(new)
        support.JOB_NOTES.clear()
        dev_jobs.finish_job(new, "cancelled", "ok", "cancelled")
        self.assertEqual(support.JOB_NOTES, [])

    def test_a_missing_activity_line_never_stops_a_job(self):
        for jid, answer, reason in (("miss01", (None, "ra-turn didn't run (OSError)", False), ("error", "root_unavailable")),
                                    ("miss02", (None, "this job never ran", True), ("refused", "root_refused")),
                                    ("miss03", RuntimeError("boom"), ("error", "root_unavailable"))):
            new = dict(dev_jobs.new_job("r", "Fix it", "", "claude", "main"), id=jid)
            kind = "side_effect" if isinstance(answer, Exception) else "return_value"
            with mock.patch.object(support.turn_record, "note_job", **{kind: answer}):
                dev_jobs.queue_job(new)
                dev_jobs.finish_job(new, "done", "ok")
            self.assertEqual(dev_jobs.load_job(jid)["status"], "done")
            outcomes = [(e["outcome"], e["reason"]) for e in support.agent_actions("dev_job.activity")
                        if e["meta"].get("job_id") == jid]
            self.assertEqual(outcomes, [reason, reason])

    def test_outside_a_turn_the_job_trace_goes_to_root(self):
        env = {k: v for k, v in os.environ.items() if k != "RA_TRACE_ID"}
        new = dev_jobs.new_job("r", "Fix it", "", "claude", "main")
        with mock.patch.dict(os.environ, env, clear=True):
            dev_jobs.queue_job(new)
        self.assertNotIn("origin_trace_id", new)
        self.assertEqual(support.ROOT_CALLS, [("sign_job", new["trace_id"]), ("note_job", new["trace_id"])])

    def test_signer_launch_failure_is_traced_on_the_job(self):
        new = job("sig001", "queued", "", trace_id="t_adc0000000000008")
        origin = "t_adc0000000000009"
        sign = support.turn_record.sign
        sudo = mock.Mock(side_effect=FileNotFoundError("private launch failure"))
        with (mock.patch.object(support.turn_record, "sign", side_effect=lambda *args, **kw: sign(*args, run=sudo, **kw)),
              self.assertRaisesRegex(ValueError, "root didn't sign it")):
            dev_jobs.queue_job(new, trace_id=origin)
        self.assertEqual(sudo.call_args.kwargs["env"]["RA_TRACE_ID"], origin)
        self.assertEqual(dev_jobs.list_jobs(), [])
        (ev,) = [e for e in support.agent_actions("dev_job.queue") if e["trace_id"] == new["trace_id"]]
        self.assertEqual((ev["outcome"], ev["reason"], ev["meta"]),
                         ("error", "root_unavailable", {"job_id": "sig001", "origin_trace_id": origin}))

    def test_root_signing_refusal_does_not_add_a_queue_event(self):
        new = job("sig002", "queued", "", trace_id="t_adc000000000000a")
        with (mock.patch.object(support.turn_record, "sign", return_value=(None, "read-only turn", True)),
              self.assertRaisesRegex(ValueError, "root didn't sign it")):
            dev_jobs.queue_job(new)
        self.assertEqual(dev_jobs.list_jobs(), [])
        self.assertFalse(any(e["trace_id"] == new["trace_id"] for e in support.agent_actions("dev_job.queue")))

    def test_a_refused_job_leaves_a_trace_event(self):
        bad = dict(dev_jobs.new_job("r", "Written straight into the queue", "", "claude", "main"),
                   trace_id="t_00000000dddddddd")
        dev_jobs.save_job(bad)
        with mock.patch.object(dev_jobs.dev_chat, "send"):
            self.assertFalse(dev_jobs.root_checked(bad, object(), "42"))
        self.assertEqual(dev_jobs.load_job(bad["id"])["status"], "failed")
        self.assertEqual(support.JOB_NOTES[-1], {"job": bad["id"], "event": "failed", "trace_id": "t_00000000dddddddd",
                                                 "verdict": "failed"})
        ev = support.agent_actions("dev_job.root_check")[-1]
        self.assertEqual((ev["trace_id"], ev["outcome"], ev["reason"], ev["meta"]),
                         ("t_00000000dddddddd", "refused", "root_refused", {"job_id": bad["id"]}))
        self.assertEqual(support.ROOT_CALLS[-2:], [("check_job", "t_00000000dddddddd"),
                                                    ("note_job", "t_00000000dddddddd")])
        with mock.patch("tracing.turn_record.check_job",
                               lambda job, run=None, trace_id=None: (None, "ra-turn didn't run (OSError)", False)), \
                mock.patch.object(dev_jobs, "save_job"):
            self.assertFalse(dev_jobs.root_checked(dict(bad, id="../x"), None, "42"))
        ev = support.agent_actions("dev_job.root_check")[-1]
        self.assertEqual((ev["outcome"], ev["reason"], ev["meta"]), ("error", "root_unavailable", {"job_id": "other"}))

    def test_worker_refuses_malformed_ids_once_and_starts_the_next_job(self):
        invalid = job("not a job id", "queued", "2026-12-02T03:00:00Z", trace_id="t_adc000000000000d")
        mismatch = job("absent", "queued", "2026-12-02T03:01:00Z", trace_id="t_adc000000000000e")
        valid = job("good01", "queued", "2026-12-02T03:02:00Z", trace_id="t_adc000000000000f")
        for filename, record in (("bad001.json", invalid), ("bad002.json", mismatch)):
            (dev_jobs.JOBS_DIR / filename).write_text(json.dumps(record))
        dev_jobs.queue_job(valid)
        support.ROOT_CALLS.clear()
        root_checked = dev_jobs.root_checked

        def check(record, tg, chat, locked):
            self.assertEqual(record["id"], valid["id"])
            return root_checked(record, tg, chat, locked)

        with (
            mock.patch.object(dev_jobs, "notice_channel", return_value=(None, None)),
            mock.patch.object(dev_jobs, "code_hash", return_value="same"),
            mock.patch.object(dev_jobs.leases, "mem_available_mb", return_value=4096),
            mock.patch.object(support.turn_record, "migrate_job", return_value=None),
            mock.patch.object(dev_jobs.time, "sleep", side_effect=[None, Stop]),
            mock.patch.object(dev_jobs, "root_checked", side_effect=check),
            mock.patch.object(dev_jobs, "spawn") as spawn,
            mock.patch("devjobs.dev_job_worker.keep_awake"),
            self.assertRaises(Stop),
        ):
            dev_jobs.main()
        started = dev_jobs.load_job(valid["id"])
        self.assertEqual(started["status"], "running")
        spawn.assert_called_once_with(started, None, None)
        self.assertEqual(support.ROOT_CALLS, [("check_job", valid["trace_id"])])
        for record in (invalid, mismatch):
            (ev,) = [e for e in support.agent_actions("dev_job.start") if e["trace_id"] == record["trace_id"]]
            self.assertEqual((ev["outcome"], ev["reason"], ev["meta"]), ("refused", "invalid_queue_id", {}))

    def test_root_check_failure_does_not_overwrite_concurrent_cancellation(self):
        queued = job("can004", "queued", "", trace_id="t_adc000000000000b")
        dev_jobs.save_job(queued)

        def cancel_during_check(snapshot, *, trace_id):
            self.assertEqual(trace_id, queued["trace_id"])
            self.assertIn("It hadn't started.", dev_jobs.telegram_command("/stopjob can004"))
            self.assertEqual(snapshot["status"], "queued")
            return None, "private root error", False

        with (mock.patch.object(support.turn_record, "check_job", side_effect=cancel_during_check),
              mock.patch.object(dev_jobs.dev_chat, "send") as send):
            self.assertFalse(dev_jobs.root_checked(queued, object(), "42"))
        send.assert_not_called()
        saved = dev_jobs.load_job("can004")
        self.assertEqual(saved["status"], "cancelled")
        self.assertNotIn("error", saved)
        for action, outcome, reason, meta in (("state", "ok", "cancelled", {"status": "cancelled"}),
                                              ("root_check", "error", "root_unavailable", {})):
            (ev,) = [e for e in support.agent_actions(f"dev_job.{action}") if e["trace_id"] == queued["trace_id"]]
            self.assertEqual((ev["outcome"], ev["reason"], ev["meta"]), (outcome, reason, dict(meta, job_id="can004")))

    def test_queued_cancel_refuses_a_second_request_and_prevents_a_stale_claim(self):
        queued = job("can001", "queued", "", trace_id="t_adc0000000000001")
        dev_jobs.save_job(queued)
        outcome = mock.Mock()
        self.assertIn("cancelled", dev_jobs.telegram_command("/stopjob can001", on_outcome=outcome))
        outcome.assert_called_once_with("ok", "cancelled")
        self.assertFalse(dev_jobs.claim(queued))
        outcome.reset_mock()
        self.assertIn("already cancelled", dev_jobs.telegram_command("/stopjob can001", on_outcome=outcome))
        outcome.assert_called_once_with("noop", "already_finished")
        for action, expected in (("cancel", [("ok", None, {"job_id": "can001"}),
                                             ("refused", "already_finished", {"job_id": "can001"})]),
                                 ("state", [("ok", "cancelled", {"job_id": "can001", "status": "cancelled"})]),
                                 ("start", [])):
            events = [ev for ev in support.agent_actions(f"dev_job.{action}") if ev["trace_id"] == queued["trace_id"]]
            self.assertEqual([(ev["outcome"], ev["reason"], ev["meta"]) for ev in events], expected)

    def test_round_request_never_edits_the_signed_queue_and_a_forged_hint_is_ignored(self):
        queued = job("can005", "queued", "", trace_id="t_adc0000000000005", max_rounds=1)
        dev_jobs.queue_job(queued)
        agent_dev = support.load_tool("agent-dev")
        with (mock.patch.object(agent_dev.turn_record, "control_job", return_value=(None, "no", True)),
              mock.patch.object(sys, "argv", ["agent-dev", "rounds", "can005", "5"]),
              self.assertRaisesRegex(SystemExit, "refused")):
            agent_dev.main()
        self.assertEqual(dev_jobs.load_job("can005"), queued)
        path = dev_jobs.JOBS_DIR / "can005.rounds"
        self.assertFalse(path.exists())
        self.assertTrue(dev_jobs.root_checked(queued, None, None))
        dev_jobs.claim(queued)
        path.write_text("5")
        (dev_jobs.JOBS_DIR / "can005.cancel").touch()
        agent_dev.job_queue.apply_control(queued)
        self.assertFalse(path.exists())
        self.assertEqual(dev_jobs.load_job("can005")["review_rounds"], 1)
        events = [ev for ev in support.agent_actions("dev_job.rounds") if ev["trace_id"] == queued["trace_id"]]
        self.assertEqual([e["reason"] for e in events], ["root_refused"])

    def test_worker_stops_if_it_cannot_verify_controls(self):
        queued = job("can006", "queued", "", trace_id="t_adc0000000000006", max_rounds=5)
        dev_jobs.claim(queued)
        for refused in (False, True):
            with (mock.patch.object(support.turn_record, "control_job", return_value=(None, "error", refused)),
                  self.assertRaisesRegex(dev_jobs.JobError, "verify job controls")):
                dev_jobs.apply_control(queued)

    def test_stop_cli_reports_pending_timing_and_cancels_a_queued_job(self):
        agent_dev = support.load_tool("agent-dev")
        running = job("can007", "queued", "")
        dev_jobs.claim(running)
        for timing, text in (("after-round", "Stop requested after this round"), ("now", "Immediate stop requested")):
            with (mock.patch.object(sys, "argv", ["agent-dev", "stop", "can007", timing]),
                  mock.patch("builtins.print") as out):
                agent_dev.main()
            self.assertIn("request", out.call_args.args[0])
            self.assertIn(text, dev_jobs.describe(dev_jobs.load_job("can007")))
            self.assertEqual(dev_jobs.load_job("can007")["status"], "running")
            event = support.agent_actions("dev_job.cancel")[-1]
            self.assertEqual((event["trace_id"], event["meta"]),
                             (running["trace_id"], {"job_id": "can007", "timing": timing}))
        for jid, timing in (("can008", "after-round"), ("can009", "now")):
            queued = job(jid, "queued", "")
            dev_jobs.queue_job(queued)
            with (mock.patch.object(sys, "argv", ["agent-dev", "stop", jid, timing]),
                  mock.patch("builtins.print") as out):
                agent_dev.main()
            self.assertIn("cancelled", out.call_args.args[0])
            self.assertFalse(dev_jobs.claim(queued))

    def test_feed_cannot_stop_a_job(self):
        agent_dev = support.load_tool("agent-dev")
        running = job("can010", "queued", "")
        dev_jobs.claim(running)
        for timing in ("now", "after-round"):
            with (mock.patch.object(agent_dev.turn_record, "read_only", return_value=True),
                  mock.patch.object(agent_dev.turn_record, "current", return_value=agent_dev.subs.KIND),
                  mock.patch.object(agent_dev.turn_record, "control_job") as control,
                  mock.patch.object(sys, "argv", ["agent-dev", "stop", "can010", timing]),
                  self.assertRaises(SystemExit)):
                agent_dev.main()
            control.assert_not_called()
            event = support.agent_actions("dev_job.cancel")[-1]
            self.assertEqual((event["trace_id"], event["reason"]), (running["trace_id"], "read_only"))

    def test_invalid_stop_timing_never_reaches_root_or_the_trace(self):
        agent_dev = support.load_tool("agent-dev")
        with (mock.patch.object(agent_dev.turn_record, "control_job") as control,
              mock.patch.object(sys, "argv", ["agent-dev", "stop", "can010", "private input"]),
              mock.patch.object(sys, "stderr"), self.assertRaises(SystemExit)):
            agent_dev.main()
        control.assert_not_called()
        event = support.agent_actions("dev_job.cancel")[-1]
        self.assertEqual((event["reason"], event["meta"]), ("invalid_timing", {"job_id": "can010"}))

    def test_cli_refuses_read_only_cancel_on_the_job_trace(self):
        queued = job("can002", "queued", "", trace_id="t_adc0000000000002")
        dev_jobs.save_job(queued)
        agent_dev = support.load_tool("agent-dev")
        with (
            mock.patch.object(agent_dev.turn_record, "read_only", return_value=True),
            mock.patch.object(sys, "argv", ["agent-dev", "cancel", "can002"]),
            self.assertRaises(SystemExit),
        ):
            agent_dev.main()
        ev = support.agent_actions("dev_job.cancel")[-1]
        self.assertEqual((ev["trace_id"], ev["outcome"], ev["reason"], ev["meta"]),
                         (queued["trace_id"], "refused", "read_only", {"job_id": "can002"}))
        self.assertEqual(dev_jobs.load_job("can002"), queued)
        self.assertFalse(dev_jobs.cancelled("can002"))

    def test_invalid_or_unknown_cancel_does_not_trace_arguments(self):
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": "t_adc0000000000003"}):
            for arg, reason, meta in (("private input", "invalid_id", {}), ("can003", "not_found", {"job_id": "can003"})):
                with self.subTest(reason=reason), self.assertRaises((ValueError, FileNotFoundError)):
                    dev_jobs.request_cancel(arg)
                ev = support.agent_actions("dev_job.cancel")[-1]
                self.assertEqual((ev["trace_id"], ev["outcome"], ev["reason"], ev["meta"]),
                                 ("t_adc0000000000003", "refused", reason, meta))

    def test_worker_restart_and_dead_thread_finish_running_jobs_once(self):
        restarted = job("run002", "running", "", trace_id="t_adc0000000000004", waiting="private detail")
        dead = job("run003", "running", "", trace_id="t_adc0000000000005")
        dev_jobs.save_job(restarted)
        with (
            mock.patch.object(dev_jobs, "notice_channel", return_value=(None, None)),
            mock.patch.object(dev_jobs, "code_hash", return_value="same"),
            mock.patch.object(dev_jobs.time, "sleep", side_effect=Stop),
            mock.patch.object(dev_jobs, "remove_checkouts") as cleanup,
            mock.patch.object(dev_jobs.job_failures, "report"),
            mock.patch("devjobs.dev_job_worker.keep_awake"),
        ):
            for _ in range(2):
                with self.assertRaises(Stop):
                    dev_jobs.main()
            dev_jobs.save_job(dead)
            dev_jobs.leases.mark_active(dev_jobs.JOBS_DIR, dead["id"])
            with mock.patch.object(dev_jobs, "run_job", side_effect=RuntimeError("private error")):
                thread = dev_jobs.spawn(dead, None, None)
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
        cleanup.assert_called_once_with(dev_jobs.load_job(restarted["id"]))
        self.assertEqual(dev_jobs.active_ids(), [])
        for record, reason in ((restarted, "worker_restart"), (dead, "thread_died")):
            saved = dev_jobs.load_job(record["id"])
            self.assertEqual(saved["status"], "failed")
            self.assertNotIn("waiting", saved)
            (ev,) = [ev for ev in support.agent_actions("dev_job.state") if ev["trace_id"] == record["trace_id"]]
            self.assertEqual((ev["outcome"], ev["reason"], ev["meta"]),
                             ("error", reason, {"job_id": record["id"], "status": "failed"}))


if __name__ == "__main__":
    unittest.main()
