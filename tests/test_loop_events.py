"""Dev jobs and Subscriptions in the activity log (ra_common/loop_events.py), the one layer under the Feed and the
PR Subscription Feed:
- root's path: `ra-turn note job` (queued once from anyone for a job root signed; done / failed from the worker)
  and `note sub` / `end sub` take the origin and the clone from root's own copies, and refuse bad input
- Feed parity: job and Subscription lines read from the log say what the job files and the Subscription digest
  said before (same words, same "where", same conversations left out)
- the content reader (lib/devjobs/loop_content.py): full findings by job, round and reviewed head
- facts: `ra-turn note fact` writes each fact once with its checked fields (job facts: clone, origin and producer
  from root's copy), a re-sign keeps a job's queued mark, and the real turn_record wrappers reach ra-turn
"""

import io
import json
import os
import pathlib
import shutil
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

import support
from chat import chat_decisions, chat_elsewhere as ce  # noqa: E402
from devjobs import dev_jobs, loop_content  # noqa: E402
from ra_common import Refused, activity, activity_event, loop_events, signed  # noqa: E402
from tracing import tracing  # noqa: E402

T0 = 1764900000  # 2025-12-05 02:00 UTC
OWNER, GROUP = "42", "-1009"
HEAD_A, HEAD_B = "a" * 40, "b" * 40


def at(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class RootBase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.rt = support.isolated_sub_root(self, self.tmp)
        # Root's per-run trace state is module-wide: ra-turn's main() starts with a clean one, and so does the next
        # test (a later root tool, like the gateway's, writes its own metadata into the same dict).
        self.addCleanup(self.rt.trace.TRACE.clear)
        self.worker = self.enterContext(mock.patch.object(self.rt.turn, "unit_main_pid", return_value=101))
        self.clock = T0
        self.enterContext(mock.patch.object(activity_event, "now_ts", lambda: at(self.clock)))

    def call(self, command, **req):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(command(io.BytesIO(json.dumps(req).encode())), 0)
        return json.loads(out.getvalue())

    def refused(self, command, **req):
        with self.assertRaises(Refused):
            self.call(command, **req)

    def events(self):
        now = datetime.fromtimestamp(self.clock + 60, timezone.utc)
        return activity.read_local(datetime.fromtimestamp(T0 - 86400, timezone.utc), base=str(self.tmp / "activity"),
                                   owner_uid=os.geteuid(), now=now)

    def keep(self, jid, **fields):
        job = {"id": jid, "repo": "r", "task": "Private task text", "title": "Private title", **fields}
        self.rt.keep_job(job, T0)
        return job

    def ran(self, *jids):
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({j: T0 for j in jids}))

    def signed_job(self, jid, conv, **fields):
        job = {"id": jid, "repo": "r", "task": "Private task text", "title": "Private title", "agent": "claude",
               "account": "main", "chat_id": OWNER, "origin": {"conv_id": conv}, "status": "queued",
               "created": at(T0), "trace_id": tracing.new_trace_id(), **fields}
        job["signed"] = signed.sign_job(support.SIGN_KEY, job, None, T0)
        self.rt.keep_job(job, T0)  # as `ra-turn sign job` does
        return job

    def check(self, job):
        with mock.patch.object(self.rt.turn, "proc_cgroup", return_value=self.rt.JOBS_CGROUP), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(self.rt.cmd_check_job(io.BytesIO(json.dumps(job).encode()), self.clock), 0)
        self.addCleanup(self.rt.trace.TRACE.clear)

    def digest(self, conv, chat=OWNER, since=None):
        st, now = {}, self.clock + 30
        for ev in self.events():
            ce.note(st, ev, chat_decisions.origin_for({"reqs": {}}, ev), [], chat_decisions.epoch(ev["ts"]), now)
        return ce.digest(st.get("elsewhere", []), chat, conv, since or T0 - 3600, "UTC", now)[0]


class NoteJobTest(RootBase):
    def test_job_feed_parity_with_the_job_records(self):
        """Only the event's verdict and signed origin reach other conversations."""
        self.keep("m1lke7", chat_id=GROUP, origin={"conv_id": "0a0b0c0d"})
        self.keep("abc123", origin={"conv_id": "aaaa0001"})
        self.clock = T0 - 900
        self.call(self.rt.cmd_note_job, id="m1lke7", event="queued", trace_id="t_00000000aaaaaaaa")
        self.ran("m1lke7")
        self.clock = T0 - 60
        self.call(self.rt.cmd_note_job, id="m1lke7", event="done", pr=125, round=2, verdict="approve", findings=0,
                  trace_id="t_00000000aaaaaaaa")
        self.clock = T0 - 30
        self.call(self.rt.cmd_note_job, id="abc123", event="queued")
        self.clock = T0
        self.assertEqual(self.digest("aaaa0001"), "[Feed since 01:00: 01:59 job m1lke7 review approved (r #125) in a group]")
        self.assertEqual(self.digest("other"),
                         "[Feed since 01:00: 01:59 job abc123 queued · 01:59 job m1lke7 review approved (r #125) in a group]")
        done = [ev for ev in self.events() if ev["action"] == "finish"][0]
        self.assertEqual((done["source"], done["outcome"], done["actor"], done["request_id"], done["subject"]),
                         ("job", "done", "system", "m1lke7", "r #125"))
        self.assertEqual(done["details"], {"chat": GROUP, "conv": "0a0b0c0d", "repo": "r", "pr": 125, "round": 2,
                                           "verdict": "approve", "findings": 0, "trace_id": "t_00000000aaaaaaaa"})
        self.assertNotIn("Private", json.dumps(self.events()))

    def test_review_summary_uses_the_event_heads_without_reading_jobs(self):
        self.keep("early1", chat_id=GROUP, origin={"conv_id": "0a0b0c0d"})
        self.ran("early1")
        request = dict(id="early1", event="done", pr=7, round=2, verdict="approve", findings=1,
                       head="b" * 40, reviewed_head="a" * 40, phase="ended")
        for field in ("head", "reviewed_head", "phase"):
            self.refused(self.rt.cmd_note_job, **{**request, field: "private finding"})
        self.call(self.rt.cmd_note_job, **request)
        with mock.patch.object(dev_jobs, "list_jobs", side_effect=AssertionError), \
                mock.patch.object(dev_jobs, "load_job", side_effect=AssertionError):
            text = self.digest("other")
        self.assertIn("job early1 earlier review approved at aaaaaaa (r #7)", text)
        self.assertNotIn("merged", text)
        finish = loop_events.job_finish(self.events()[-1])
        for field in ("head", "reviewed_head", "phase", "round", "findings"):
            self.assertEqual(finish[field], request[field])

    def test_failed_and_continuations(self):
        self.keep("cont01", chat_id=OWNER, origin={"conv_id": "aaaa0001"}, continues={"pr": 9, "branch": "agent/x"})
        self.call(self.rt.cmd_note_job, id="cont01", event="queued")
        self.call(self.rt.cmd_note_job, id="cont01", event="failed", verdict="failed")
        self.call(self.rt.cmd_note_job, id="nosig1", event="failed", verdict="failed")  # never signed: no origin
        queued, failed, unsigned = self.events()
        self.assertEqual(queued["details"]["continues"], 9)
        self.assertNotIn("pr", queued["details"], "the Feed shows a PR once the job has one")
        self.assertEqual((failed["outcome"], unsigned["details"]), ("failed", {"verdict": "failed"}))
        self.assertEqual(self.digest("other"), "[Feed since 01:00: 02:00 job cont01 failed (r #9) here (another conversation)"
                                               " · 02:00 job nosig1 failed]")

    def test_queued_only_once_only_signed_and_only_before_it_ran(self):
        self.keep("once01")
        self.refused(self.rt.cmd_note_job, id="never1", event="queued")
        self.call(self.rt.cmd_note_job, id="once01", event="queued")
        self.refused(self.rt.cmd_note_job, id="once01", event="queued")
        self.keep("ran001")
        self.ran("ran001")
        self.refused(self.rt.cmd_note_job, id="ran001", event="queued")
        self.assertEqual([ev["request_id"] for ev in self.events()], ["once01"])

    def test_done_and_failed_only_from_the_worker(self):
        self.keep("work01")
        self.ran("work01")
        self.worker.return_value = 202  # another process asked
        for event in ("done", "failed"):
            self.refused(self.rt.cmd_note_job, id="work01", event=event)
        self.worker.return_value = 101
        self.keep("idle01")
        self.refused(self.rt.cmd_note_job, id="idle01", event="done")  # it never ran
        self.assertEqual(self.events(), [])

    def test_bad_input_is_refused(self):
        self.keep("good01")
        self.ran("good01")
        for req in ({"id": "../x", "event": "done"}, {"id": "good01", "event": "started"},
                    {"id": "good01", "event": "done", "verdict": "Approved!"},
                    {"id": "good01", "event": "done", "round": "2"}, {"id": "good01", "event": "done", "round": 100},
                    {"id": "good01", "event": "done", "findings": -1}, {"id": "good01", "event": "done", "pr": "7"},
                    {"id": "good01", "event": "done", "trace_id": "abc"},
                    {"id": "good01", "event": "queued", "pr": 7}):
            with self.subTest(req=req):
                self.refused(self.rt.cmd_note_job, **req)
        self.assertEqual(self.events(), [])

    def test_a_refusal_exits_3_and_writes_no_activity(self):
        with mock.patch.object(self.rt.turn, "sudo_caller", return_value=202), \
                mock.patch.object(self.rt.files, "is_root", return_value=True), mock.patch("sys.stderr", io.StringIO()):
            code = self.rt.main(["note", "job"], io.BytesIO(b'{"id": "good01", "event": "done"}'))
        self.assertEqual(code, 3)
        self.assertEqual(self.events(), [])


class QueueExitTest(RootBase):
    """A queued job leaves the Feed when it starts (root's `check job`) or the owner stops it (root's
    `control job`), and neither shows as an item: the job files said only queued, done or failed."""

    def feed(self, st, seen):
        """Hand the log's new lines to note() as chat_decisions does (one state across reads)."""
        for ev in self.events():
            eid = chat_decisions.event_id(ev)
            if eid not in seen:
                seen.add(eid)
                ce.note(st, ev, chat_decisions.origin_for({"reqs": {}}, ev), [], chat_decisions.epoch(ev["ts"]),
                        self.clock + 30)

    def line(self, st, conv):
        return ce.digest(st.get("elsewhere", []), OWNER, conv, T0 - 3600, "UTC", self.clock + 30)[0]

    def test_queued_then_running(self):
        job = self.signed_job("run001", "aaaa0001")
        st, seen = {}, set()
        self.call(self.rt.cmd_note_job, id="run001", event="queued", trace_id=job["trace_id"])
        self.feed(st, seen)
        self.assertEqual(self.line(st, "early001"), "[Feed since 01:00: 02:00 job run001 queued here (another conversation)]")
        self.clock = T0 + 60
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": job["trace_id"]}):
            self.check(job)
        start = self.events()[-1]
        self.assertEqual((start["source"], start["action"], start["outcome"], start["actor"], start["request_id"],
                          start["subject"]), ("job", "start", "started", "system", "run001", "r"))
        self.assertEqual(start["details"], {"chat": OWNER, "conv": "aaaa0001", "repo": "r",
                                            "trace_id": job["trace_id"]})
        self.feed(st, seen)
        self.assertEqual(self.line(st, "early001"), "", "a conversation that saw it queued")
        self.assertEqual(self.line(st, "late0001"), "", "a conversation that first reads the Feed now")
        self.assertEqual(self.digest("late0002"), "", "every line read at once")
        drops = [e for e in support.agent_actions("elsewhere.drop") if e["trace_id"] == job["trace_id"]]
        self.assertEqual([(e["outcome"], e["meta"]["items"]) for e in drops], [("ok", 1)] * 2, "this state, digest()'s")
        self.clock = T0 + 120
        self.call(self.rt.cmd_note_job, id="run001", event="done", pr=12, trace_id=job["trace_id"])
        self.feed(st, seen)
        self.assertEqual(self.line(st, "late0001"), "[Feed since 01:00: 02:02 job run001 done (r #12) here "
                                                    "(another conversation)]")
        self.assertNotIn("Private", json.dumps(self.events()))

    def test_the_start_line_reads_nothing_after_the_run_once_id_is_spent(self):
        job = self.signed_job("fault1", "aaaa0001")
        real = self.rt.files.read_private

        def read_private(path, *args, **kw):
            if str(path).startswith(self.rt.KEPT_DIR):
                raise OSError("kept copy unreadable")
            return real(path, *args, **kw)

        with mock.patch.object(self.rt.files, "read_private", read_private):
            self.check(job)  # exit 0: the job runs
        self.assertIn("fault1", self.rt.checked_jobs())
        self.assertEqual([(e["action"], e["details"]["conv"]) for e in self.events()], [("start", "aaaa0001")])

    def test_queued_then_cancelled(self):
        job = self.signed_job("stop01", "aaaa0001")
        st, seen = {}, set()
        self.call(self.rt.cmd_note_job, id="stop01", event="queued")
        self.feed(st, seen)
        self.assertIn("job stop01 queued", self.line(st, "early001"))
        self.clock = T0 + 60
        self.call(lambda req: self.rt.cmd_control_job(req, self.clock, take=False), id="stop01", rounds="stop",
                  trace_id=job["trace_id"])
        stop = self.events()[-1]
        self.assertEqual((stop["action"], stop["actor"], stop["details"]["rounds"]), ("control", "owner", "stop"))
        self.feed(st, seen)
        self.assertEqual(self.line(st, "early001"), "")
        self.assertEqual(self.line(st, "late0001"), "")
        self.assertEqual(self.digest("late0002"), "")
        self.assertIn("stop01", self.rt.checked_jobs(), "root retired the stamp: it never runs")

    def test_a_round_change_keeps_it_queued(self):
        job = self.signed_job("more01", "aaaa0001")
        self.call(self.rt.cmd_note_job, id="more01", event="queued")
        with mock.patch.object(self.rt, "owner_chat_turn", return_value=True):
            self.call(lambda req: self.rt.cmd_control_job(req, self.clock, take=False), id="more01", rounds=3,
                      trace_id=job["trace_id"])
        self.assertEqual(self.events()[-1]["details"]["rounds"], 3)
        self.assertIn("job more01 queued", self.digest("other"))


class RootTraceTest(RootBase):
    """`ra-turn note job` run as root runs it (main()): one turn.note_job action event, metadata only."""

    def setUp(self):
        super().setUp()
        self.traces = self.tmp / "traces"
        self.enterContext(mock.patch.object(self.rt.trace, "TRACE_DIR", str(self.traces)))
        self.enterContext(mock.patch.object(self.rt.files, "is_root", return_value=True))
        self.trace_id = tracing.new_trace_id()

    def main(self, raw):
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": self.trace_id}), redirect_stdout(io.StringIO()), \
                mock.patch("sys.stderr", io.StringIO()) as err:
            code = self.rt.main(["note", "job"], io.BytesIO(raw.encode()))
        return code, err.getvalue()

    def traced(self):
        text = "".join(f.read_text() for f in sorted(self.traces.glob("*.jsonl")))
        return text, [json.loads(line) for line in text.splitlines()]

    def test_success_and_refusals(self):
        self.keep("trace1")
        self.assertEqual(self.main(json.dumps({"id": "trace1", "event": "queued", "trace_id": self.trace_id}))[0], 0)
        self.worker.return_value = 202  # not the worker
        self.assertEqual(self.main(json.dumps({"id": "trace1", "event": "done"}))[0], 3)
        raw = json.dumps({"id": "trace1", "event": "<b>drop table</b>", "round": "Private raw round"})
        self.assertEqual(self.main(raw)[0], 3)
        text, events = self.traced()
        self.assertEqual([(e["tool"], e["action"], e["outcome"], e["trace_id"], e["meta"]) for e in events],
                         [("ra-turn", "turn.note_job", "ok", self.trace_id, {"job": "trace1", "event": "queued"}),
                          ("ra-turn", "turn.note_job", "refused", self.trace_id, {"job": "trace1", "event": "done"}),
                          ("ra-turn", "turn.note_job", "refused", self.trace_id, {"job": "trace1", "event": "other"})])
        self.assertTrue(all(e["writer"] == "root" and e["type"] == "action" for e in events))
        for secret in ("Private", "drop table", "<b>"):
            self.assertNotIn(secret, text)

    def test_a_list_or_object_is_refused_not_a_crash(self):
        self.keep("trace2")
        for event in (["queued"], {"queued": 1}):
            with self.subTest(event=event):
                self.assertEqual(self.main(json.dumps({"id": "trace2", "event": event}))[0], 3)
        sid = "0a1b2c3d"
        self.rt.write_sub({"id": sid, "repo": "r", "full_name": "o/r", "bind": {"pr": 7}, "note": "", "grants": [],
                           "origin": {"chat_id": OWNER, "conv_id": "c0ffee01"}})
        for req in ({"id": sid, "event": ["push"], "step": "matched"}, {"id": sid, "event": "push", "step": {"a": 1}}):
            with self.subTest(req=req), mock.patch.dict(os.environ, {"RA_TRACE_ID": self.trace_id}), \
                    redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(self.rt.main(["note", "sub"], io.BytesIO(json.dumps(req).encode())), 3)
        _, events = self.traced()
        self.assertEqual([(e["action"], e["outcome"], e["meta"]) for e in events],
                         [("turn.note_job", "refused", {"job": "trace2", "event": "other"})] * 2
                         + [("turn.note_sub", "refused", {})] * 2)
        self.assertEqual(self.events(), [])

    def test_a_lost_line_is_an_error_and_keeps_the_mark(self):
        self.keep("lost01")
        with mock.patch.object(self.rt.activity, "write_local", side_effect=OSError("disk full")):
            code, err = self.main(json.dumps({"id": "lost01", "event": "queued"}))
        self.assertEqual(code, 1)
        self.assertIn("activity log couldn't be written", err)
        self.assertTrue(self.rt.kept_job_file("lost01")[0]["noted"], "a queued mark isn't undone")
        self.assertEqual(self.traced()[1][-1]["outcome"], "error")
        self.assertEqual(self.events(), [])


class LostLineTest(unittest.TestCase):
    """A write failure in root's activity writer reaches the best-effort callers through the real commands."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.rt = support.root_activity(self, self.tmp)
        self.addCleanup(self.rt.trace.TRACE.clear)
        self.enterContext(mock.patch.object(self.rt.activity, "write_local", side_effect=OSError("disk full")))
        self.enterContext(mock.patch.object(dev_jobs, "JOBS_DIR", self.tmp / "jobs"))
        self.enterContext(mock.patch("sys.stderr", io.StringIO()))  # ra-turn's warning

    def test_note_job(self):
        from devjobs import job_queue
        job = {"id": "lost02", "repo": "r", "task": "t", "trace_id": tracing.new_trace_id(), "status": "queued"}
        support.SIGNED_COPIES[job["id"]] = signed.kept_copy(job, T0)
        self.addCleanup(support.SIGNED_COPIES.pop, job["id"], None)
        self.assertFalse(job_queue.note_activity(job, "queued"))
        (event,) = [e for e in support.agent_actions("dev_job.activity") if e["trace_id"] == job["trace_id"]]
        self.assertEqual((event["outcome"], event["reason"], event["meta"]["event"]),
                         ("error", "root_unavailable", "queued"))

    def test_note_sub(self):
        from devjobs import pr_subscriptions as subs
        sid = "2c3d4e5f"
        support.SIGNED_SUBS[sid] = {"id": sid, "repo": "r", "full_name": "o/r", "bind": {"pr": 7}, "note": "",
                                    "origin": {"chat_id": OWNER, "conv_id": "c0ffee01"}, "grants": []}
        self.addCleanup(support.SIGNED_SUBS.pop, sid, None)
        ev = {"kind": "push", "trace_id": tracing.new_trace_id()}
        subs.note({"id": sid, "pr": {"number": 7}}, ev, "delivered")
        (event,) = [e for e in support.agent_actions("pr_sub.note") if e["trace_id"] == ev["trace_id"]]
        self.assertEqual((event["outcome"], event["reason"]), ("error", "root_unavailable"))
        self.assertTrue(support.SIGNED_SUBS[sid]["active"], "the active mark isn't undone")


class VerifyJobTest(unittest.TestCase):
    def test_only_the_retry_fields_go_to_root(self):
        from tracing import turn_record
        sent = []

        def run(argv, input, **kw):
            sent.append(input)
            return mock.Mock(returncode=0, stdout=json.dumps({"id": "big001"}), stderr="")

        job = {"id": "big001", "repo": "r", "task": "t", "status": "failed",
               "review_reports": [{"round": n, "findings": ["x" * 4000] * 20} for n in range(1, 5)]}
        self.assertGreater(len(json.dumps(job)), signed.MAX_REQUEST)
        self.assertEqual(turn_record.verify_job(job, run=run)[0], {"id": "big001"})
        body = json.loads(sent[0])
        self.assertLess(len(sent[0]), signed.MAX_REQUEST)
        self.assertEqual(set(body), {k for k in job if k in signed.RETRY_FIELDS})
        self.assertNotIn("review_reports", body)


class KeptJobTest(RootBase):
    """One reader of root's kept job copies (ra-turn kept_job_file) for note job, control job and verify job."""

    def test_missing_and_unreadable_copies(self):
        self.keep("good01")
        self.assertEqual(self.rt.kept_job_file("good01")[0]["job"]["id"], "good01")
        self.assertEqual(self.rt.read_kept_job("good01")["id"], "good01")
        self.rt.files.write_private(os.path.join(self.rt.KEPT_DIR, "bad001.json"), "not json")
        self.rt.files.write_private(os.path.join(self.rt.KEPT_DIR, "bad002.json"), json.dumps({"job": "x"}))
        for jid, why in (("gone01", "missing"), ("../x", "missing"), ("bad001", "unreadable"),
                         ("bad002", "unreadable")):
            with self.subTest(jid=jid):
                self.assertEqual(self.rt.kept_job_file(jid), (None, why))
                self.assertIsNone(self.rt.read_kept_job(jid))
        for jid, message in (("gone01", "queued before root kept copies"), ("bad001", "its copy is unreadable")):
            with self.subTest(jid=jid), self.assertRaisesRegex(Refused, message):
                self.call(lambda req: self.rt.cmd_verify_job(req, T0), id=jid)
        self.refused(self.rt.cmd_note_job, id="bad001", event="queued")


class NoteSubTest(RootBase):
    def setUp(self):
        super().setUp()
        self.sid = "0a1b2c3d"
        self.rt.write_sub({"id": self.sid, "repo": "r", "full_name": "o/r", "bind": {"pr": 7}, "note": "Private note",
                           "origin": {"chat_id": OWNER, "conv_id": "c0ffee01"}, "grants": []})

    def note(self, event, step, **meta):
        self.call(self.rt.cmd_note_sub, id=self.sid, event=event, step=step, pr=7, **meta)

    def test_subscription_feed_parity(self):
        """Before: the Subscription digest's 'PR #7 subscribed', 'PR #7 new commits', 'PR #7 review round 2:
        2 findings' and one 'PR #7 merged, subscription ended' (the merge and its end share one entry)."""
        self.note("subscribed", "notice", trace_id="t_0000000000000001")
        self.note("push", "matched", trace_id="t_0000000000000002")
        self.note("push", "delivered", trace_id="t_0000000000000002")
        self.note("job", "matched", job="abc123", round=2, verdict="changes", findings=2,
                  trace_id="t_0000000000000003")
        self.note("job", "silent", job="abc123", reason="no_update", trace_id="t_0000000000000004")
        self.note("job", "delivered", job="abc123", round=2, verdict="changes", findings=2,
                  trace_id="t_0000000000000003")
        self.note("review_completed", "delivered", job="abc123", round="merge", verdict="needs_attention",
                  findings=1, trace_id="t_0000000000000005")
        self.note("merged", "delivered", trace_id="t_0000000000000006")
        self.assertTrue(self.rt.read_sub(self.sid)["active"])
        self.call(lambda req: self.rt.cmd_end_sub(req, T0), id=self.sid, reason="merged")
        here = " here (another conversation)"
        self.assertEqual(self.digest("other"), "[Feed since 01:00: " + " · ".join(
            f"02:00 PR #7 {words}{here}" for words in (
                "subscribed", "new commits", "review round 2: 2 findings", "merge review: 1 finding, needs attention",
                "merged, subscription ended")) + "]")
        self.assertEqual(self.digest("c0ffee01"), "", "never in its own conversation")
        line = self.events()[-3]
        self.assertEqual(line["details"], {"event": "review_completed", "step": "delivered", "job": "abc123", "pr": 7,
                                           "trace_id": "t_0000000000000005", "chat": OWNER, "conv": "c0ffee01",
                                           "repo": "r", "round": "merge", "verdict": "needs_attention",
                                           "findings": 1})
        end = self.events()[-1]
        self.assertEqual((end["action"], end["details"]["active"], end["details"]["pr"]), ("unsubscribe", True, 7))
        self.assertNotIn("Private", json.dumps(self.events()))

    def test_an_ending_before_the_card_went_out_is_not_in_the_feed(self):
        self.call(lambda req: self.rt.cmd_end_sub(req, T0), id=self.sid, reason="card_failed")
        self.assertEqual(self.digest("other"), "")
        self.assertNotIn("active", self.events()[-1]["details"])

    def test_a_revoke_by_the_owner_ends_it_in_the_feed(self):
        self.note("subscribed", "notice")
        self.call(lambda req: self.rt.cmd_end_sub(req, T0), id=self.sid, reason="revoked")
        self.assertEqual(self.events()[-1]["actor"], "owner")
        self.assertIn("PR #7 revoked, subscription ended", self.digest("other"))

    def test_the_active_mark_keeps_roots_signature(self):
        sid = "1b2c3d4e"
        req = {"id": sid, "repo": "r", "full_name": "o/r", "bind": {"pr": 7}, "note": "", "grants": [],
               "origin": {"chat_id": OWNER, "conv_id": "c0ffee01"}}
        body = dict(req, v=1, iat=T0)
        kept = dict(body, sig=signed.mac(support.SIGN_KEY, signed.SUB_DOMAIN, signed.canonical(body)))
        self.rt.write_sub(kept)
        self.call(self.rt.cmd_note_sub, id=sid, event="subscribed", step="notice")
        with mock.patch.object(signed, "allowed_repo", return_value=True):
            self.assertTrue(signed.check_sub(support.SIGN_KEY, self.rt.read_sub(sid))["active"])

    def test_delivery_preserves_the_phase_when_heads_are_missing(self):
        self.note("job", "delivered", job="abc123", round=2, verdict="changes", findings=1, phase="exhausted")
        self.assertIn("1 finding, round limit reached", self.digest("other"))

    def test_bad_input_is_refused(self):
        for meta in ({"event": "subscribed", "step": "delivered"}, {"event": "job", "step": "delivered", "round": -1},
                     {"event": "job", "step": "delivered", "verdict": "fine"},
                     {"event": "job", "step": "delivered", "phase": "private text"},
                     {"event": "job", "step": "delivered", "reviewed_head": "private text"},
                     {"event": "push", "step": "delivered", "head": HEAD_A},
                     {"event": "job", "step": "delivered", "findings": "2"}, {"event": "nope", "step": "matched"}):
            with self.subTest(meta=meta):
                self.refused(self.rt.cmd_note_sub, id=self.sid, **meta)
        self.assertEqual(self.events(), [])


class ResignTest(RootBase):
    def test_a_resign_keeps_the_queued_mark(self):
        """keep_job() replaces the kept copy; the "noted" mark survives, so a re-signed job id queues one line."""
        self.keep("again1")
        self.call(self.rt.cmd_note_job, id="again1", event="queued")
        self.keep("again1", title="Signed again")
        self.refused(self.rt.cmd_note_job, id="again1", event="queued")
        self.assertEqual([(e["action"], e["request_id"]) for e in self.events()], [("queue", "again1")])
        self.assertEqual(self.rt.kept_job_file("again1")[0]["job"]["title"], "Signed again")


class NoteFactTest(RootBase):
    """`ra-turn note fact`: PR facts from the bridge, job facts from the worker, each fact once."""

    def setUp(self):
        super().setUp()
        self.trace_id = tracing.new_trace_id()

    def note(self, **req):
        return self.call(lambda stdin: self.rt.cmd_note_fact(stdin, self.clock), **req)

    def refused_fact(self, **req):
        with self.assertRaises(Refused):
            self.note(**req)

    def test_a_pr_fact_is_written_once_with_checked_fields(self):
        first = self.note(kind="pr_push", repo="r", pr=7, head=HEAD_A, job="abc123", trace_id=self.trace_id)
        again = self.note(kind="pr_push", repo="r", pr=7, head=HEAD_A, trace_id=tracing.new_trace_id())
        self.assertEqual((first["duplicate"], again["duplicate"], again["fact"]), (False, True, first["fact"]))
        (ev,) = self.events()
        self.assertEqual((ev["source"], ev["action"], ev["outcome"], ev["actor"], ev["request_id"]),
                         ("github", "pr_push", "done", "system", None))
        self.assertEqual(ev["details"], {"fact": first["fact"], "repo": "r", "pr": 7, "head": HEAD_A, "job": "abc123",
                                         "trace_id": self.trace_id})
        fact = loop_events.fact(ev)
        self.assertEqual((fact["id"], fact["kind"], fact["job"]), (first["fact"], "pr_push", "abc123"))
        self.assertTrue(activity_event.valid_trace_id(loop_events.event_trace(fact["id"], "0a1b2c3d")))
        self.assertNotEqual(loop_events.event_trace(fact["id"], "0a1b2c3d"), loop_events.event_trace(fact["id"], "1"))
        self.note(kind="pr_ready", repo="r", pr=7, head=HEAD_A, opened=True)
        self.assertEqual([loop_events.fact(e)["opened"] for e in self.events()], [False, True])

    def test_job_facts_take_the_clone_origin_and_producer_from_roots_copy(self):
        self.signed_job("fact01", "aaaa0001", repo="r")
        self.note(kind="job_pr", job="fact01", pr=12, repo="forged", trace_id=self.trace_id)
        self.note(kind="review_completed", job="fact01", pr=12, round=2, head=HEAD_B, verdict="changes", findings=3)
        self.note(kind="dev_completed", job="fact01", pr=12, head=HEAD_A)
        link, review, step = self.events()
        self.assertEqual((link["source"], link["action"], link["request_id"]), ("job", "job_pr", "fact01"))
        self.assertEqual(link["details"], {"fact": loop_events.fact_id("job_pr", "r", 12, job="fact01"),
                                           "chat": OWNER, "conv": "aaaa0001", "repo": "r", "pr": 12,
                                           "producer": "claude", "trace_id": self.trace_id})
        self.assertEqual({k: review["details"][k] for k in ("round", "head", "verdict", "findings")},
                         {"round": 2, "head": HEAD_B, "verdict": "changes", "findings": 3})
        self.assertEqual([loop_events.fact(e)["kind"] for e in (link, review, step)],
                         ["job_pr", "review_completed", "dev_completed"])
        self.assertNotIn("Private", json.dumps(self.events()))

    def test_who_may_write_and_bad_input(self):
        self.signed_job("fact02", "aaaa0001", continues={"pr": 5, "branch": "agent/x"})
        self.worker.return_value = 999  # not the worker
        self.refused_fact(kind="job_pr", job="fact02", pr=5)
        self.worker.return_value = 101
        for req in ({"kind": "job_pr", "job": "nojob1", "pr": 5},  # root never signed it
                    {"kind": "job_pr", "job": "fact02", "pr": 6},  # not the PR root signed it to continue
                    {"kind": "dev_completed", "job": "fact02", "pr": 5},  # no head
                    {"kind": "dev_completed", "job": "fact02", "pr": 5, "head": HEAD_A, "round": "merge"},
                    {"kind": "review_completed", "job": "fact02", "pr": 5, "head": HEAD_A},  # no round
                    {"kind": "pr_push", "repo": "r", "pr": 7, "head": "Private"},
                    {"kind": "pr_push", "repo": "../r", "pr": 7, "head": HEAD_A},
                    {"kind": "pr_ready", "repo": "r", "pr": 7, "head": HEAD_A, "job": "abc123"},
                    {"kind": "pr_push", "repo": "r", "pr": 7, "head": HEAD_A, "opened": True},
                    {"kind": "pr_push", "repo": "r", "pr": 0, "head": HEAD_A},
                    {"kind": "pr_push", "repo": "r", "pr": 7, "head": HEAD_A, "trace_id": "Private"},
                    {"kind": "push", "repo": "r", "pr": 7, "head": HEAD_A}):
            with self.subTest(req=req):
                self.refused_fact(**req)
        with mock.patch.object(self.rt.turn, "sudo_caller", return_value=555):  # not the chat bridge
            self.refused_fact(kind="pr_push", repo="r", pr=7, head=HEAD_A)
        self.assertEqual(self.events(), [])

    def test_a_lost_line_is_written_on_the_next_try(self):
        with mock.patch.object(self.rt.activity, "write_local", side_effect=OSError("disk full")), \
                mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(self.rt.Failed):
                self.note(kind="pr_merged", repo="r", pr=7, head=HEAD_A)
        self.assertEqual(self.note(kind="pr_merged", repo="r", pr=7, head=HEAD_A)["duplicate"], False)
        self.assertEqual(len(self.events()), 1)


class RealWrapperTest(unittest.TestCase):
    """support.root_activity runs the real turn_record wrappers: only sudo is faked, and the command and the exact
    request reach ra-turn."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.rt = support.root_activity(self, self.tmp)
        self.addCleanup(self.rt.trace.TRACE.clear)
        self.enterContext(mock.patch.object(dev_jobs, "JOBS_DIR", self.tmp / "jobs"))

    def test_note_job_note_sub_and_note_fact(self):
        from devjobs import job_queue, loop_facts
        from devjobs import pr_subscriptions as subs
        job = {"id": "wrap01", "repo": "r", "task": "t", "trace_id": tracing.new_trace_id(), "status": "queued",
               "agent": "claude"}
        support.SIGNED_COPIES[job["id"]] = signed.kept_copy(job, T0)
        self.addCleanup(support.SIGNED_COPIES.pop, job["id"], None)
        sid = "3c4d5e6f"
        support.SIGNED_SUBS[sid] = {"id": sid, "repo": "r", "full_name": "o/r", "bind": {"pr": 7}, "note": "",
                                    "origin": {"chat_id": OWNER, "conv_id": "c0ffee01"}, "grants": []}
        self.addCleanup(support.SIGNED_SUBS.pop, sid, None)
        self.assertTrue(job_queue.note_activity(job, "queued"))
        ev = {"kind": "push", "trace_id": tracing.new_trace_id()}
        subs.note({"id": sid, "pr": {"number": 7}}, ev, "delivered")
        self.assertEqual(loop_facts.write("pr_push", job["trace_id"], repo="r", pr=7, head=HEAD_A)[:2], "f_")
        self.assertEqual(support.ROOT_RUNS, [
            (("note", "job"), {"id": "wrap01", "event": "queued", "trace_id": job["trace_id"]}),
            (("note", "sub"), {"id": sid, "event": "push", "step": "delivered", "trace_id": ev["trace_id"], "pr": 7}),
            (("note", "fact"), {"kind": "pr_push", "trace_id": job["trace_id"], "repo": "r", "pr": 7,
                                "head": HEAD_A})])
        self.assertEqual([(e["source"], e["action"]) for e in activity.read_local(
            datetime.fromtimestamp(time.time() - 86400, timezone.utc), base=str(self.tmp / "activity"),
            owner_uid=os.geteuid())], [("job", "queue"), ("github", "pr_event"), ("github", "pr_push")])


class ContentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.enterContext(mock.patch.object(dev_jobs, "JOBS_DIR", self.tmp))
        r1 = {"round": 1, "head": HEAD_A, "verdict": "changes", "findings": ["first " * 200]}
        m1 = {"round": "merge", "head": HEAD_A, "verdict": "approve", "findings": []}
        r2 = {"round": 2, "head": HEAD_B, "verdict": "changes", "findings": ["second"]}
        m2 = {"round": "merge", "head": HEAD_B, "verdict": "changes", "findings": ["merge two"]}
        self.job = {"id": "abc123", "status": "done", "verdict": "changes", "review_reports": [r1, m1, r2, m2]}
        dev_jobs.save_job(self.job)

    def test_full_findings_by_round_and_head(self):
        self.assertEqual(loop_content.report("abc123", 1)["findings"], ["first " * 200], "no cap")
        self.assertEqual(loop_content.report("abc123", "merge", HEAD_A)["verdict"], "approve")
        self.assertEqual(loop_content.report("abc123", "merge")["findings"], ["merge two"])

    def test_a_result_reports_its_latest_round_and_later_merge_reviews(self):
        reviews, legacy = loop_content.reviews(self.job)
        self.assertEqual(([r["round"] for r in reviews], legacy), ([2, "merge"], False))
        self.assertEqual(loop_content.summary(self.job), {"outcome": "changes", "round": "merge", "findings": 1})
        self.assertEqual(loop_content.reviews({"review_reports": [{"round": "merge"}]})[0], [{"round": "merge"}])
        self.assertEqual(loop_content.reviews({"review_history": [{"findings": ["a"]}, {"findings": ["b"]}]}),
                         ([{"findings": ["b"]}], True))

    def test_missing_content_is_logged_and_traced_never_raised(self):
        trace_id = tracing.new_trace_id()
        self.assertIsNone(loop_content.report("abc123", 3, trace_id=trace_id))
        self.assertIsNone(loop_content.report("gone01", 1, trace_id=trace_id))
        with mock.patch.object(loop_content, "load", side_effect=OSError("disk")):
            self.assertIsNone(loop_content.report("abc123", 1, trace_id=trace_id))
        events = [e for e in support.agent_actions("dev_job.content") if e["trace_id"] == trace_id]
        self.assertEqual([(e["outcome"], e["reason"]) for e in events],
                         [("error", "no_round"), ("error", "no_job"), ("error", "OSError")])


class SubscriptionNoteFailureTest(unittest.TestCase):
    def test_a_missing_line_is_logged_and_traced(self):
        from devjobs import pr_subscriptions as subs
        sub = {"id": "0a1b2c3d", "pr": {"number": 7}}
        ev = {"kind": "job", "trace_id": tracing.new_trace_id(), "job": "abc123", "outcome": "needs attention",
              "round": "merge", "findings": 1}
        with mock.patch.object(subs.turn_record, "note_sub", return_value=(None, "ra-turn didn't run", False)) as note:
            subs.note(sub, ev, "delivered")
        self.assertEqual(note.call_args.kwargs | {}, dict(note.call_args.kwargs, verdict="needs_attention",
                                                          round="merge", findings=1, pr=7, job="abc123"))
        (event,) = [e for e in support.agent_actions("pr_sub.note") if e["trace_id"] == ev["trace_id"]]
        self.assertEqual((event["outcome"], event["reason"]), ("error", "root_unavailable"))

    def test_a_malformed_queued_kind_never_reaches_the_trace(self):
        """The queue is the agent's to write: only a known event code goes into the bridge's trace."""
        from devjobs import pr_subscriptions as subs
        for kind in ("Private raw kind", {"Private": "object"}, ["Private list"], "push"):
            ev = {"kind": kind, "trace_id": tracing.new_trace_id()}
            with self.subTest(kind=kind), mock.patch.object(
                    subs.turn_record, "note_sub", return_value=(None, "not a subscription event note", True)):
                subs.note({"id": "0a1b2c3d", "pr": {"number": 7}}, ev, "delivered")
            (event,) = [e for e in support.agent_actions("pr_sub.note") if e["trace_id"] == ev["trace_id"]]
            self.assertEqual((event["outcome"], event["reason"], event["meta"]["event"]),
                             ("refused", "root_refused", "push" if kind == "push" else "other"))
            self.assertNotIn("Private", json.dumps(event))


if __name__ == "__main__":
    unittest.main()
