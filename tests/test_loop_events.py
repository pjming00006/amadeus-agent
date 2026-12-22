"""Dev jobs and Subscriptions in the activity log (ra_common/loop_events.py), the one layer under the Feed and the
PR Subscription Feed:
- root's path: `ra-turn note job` (queued once from anyone for a job root signed; done / failed from the worker)
  and `note sub` / `end sub` take the origin and the clone from root's own copies, and refuse bad input
- Feed parity: job and Subscription lines read from the log say what the job files and the Subscription digest
  said before (same words, same "where", same conversations left out)
- the content reader (lib/devjobs/loop_content.py): full findings by job, round and reviewed head
- `activity --repo NAME --pr N`: where one PR is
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
        self.worker = self.enterContext(mock.patch.object(self.rt.turn, "unit_main_pid", return_value=101))
        self.clock = T0
        self.enterContext(mock.patch.object(activity_event, "now_ts", lambda: at(self.clock)))

    def call(self, command, **req):
        self.addCleanup(self.rt.trace.TRACE.clear)  # ra-turn's main() starts each run with a clean one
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
        """Before: '[Feed since 01:00: 01:59 job m1lke7 done (PR #125) in a group]' from the job files, the queued
        job left out in its own conversation."""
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
        self.assertEqual(self.digest("aaaa0001"), "[Feed since 01:00: 01:59 job m1lke7 done (PR #125) in a group]")
        self.assertEqual(self.digest("other"),
                         "[Feed since 01:00: 01:59 job abc123 queued · 01:59 job m1lke7 done (PR #125) in a group]")
        done = [ev for ev in self.events() if ev["action"] == "finish"][0]
        self.assertEqual((done["source"], done["outcome"], done["actor"], done["request_id"], done["subject"]),
                         ("job", "done", "system", "m1lke7", "r #125"))
        self.assertEqual(done["details"], {"chat": GROUP, "conv": "0a0b0c0d", "repo": "r", "pr": 125, "round": 2,
                                           "verdict": "approve", "findings": 0, "trace_id": "t_00000000aaaaaaaa"})
        self.assertNotIn("Private", json.dumps(self.events()))

    def test_failed_and_continuations(self):
        self.keep("cont01", chat_id=OWNER, origin={"conv_id": "aaaa0001"}, continues={"pr": 9, "branch": "agent/x"})
        self.call(self.rt.cmd_note_job, id="cont01", event="queued")
        self.call(self.rt.cmd_note_job, id="cont01", event="failed", verdict="failed")
        self.call(self.rt.cmd_note_job, id="nosig1", event="failed", verdict="failed")  # never signed: no origin
        queued, failed, unsigned = self.events()
        self.assertEqual(queued["details"]["continues"], 9)
        self.assertNotIn("pr", queued["details"], "the Feed shows a PR once the job has one")
        self.assertEqual((failed["outcome"], unsigned["details"]), ("failed", {"verdict": "failed"}))
        self.assertEqual(self.digest("other"), "[Feed since 01:00: 02:00 job cont01 failed here (another conversation)"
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
        self.assertEqual(self.line(st, "late0001"), "[Feed since 01:00: 02:02 job run001 done (PR #12) here "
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

    def test_bad_input_is_refused(self):
        for meta in ({"event": "subscribed", "step": "delivered"}, {"event": "job", "step": "delivered", "round": -1},
                     {"event": "job", "step": "delivered", "verdict": "fine"},
                     {"event": "job", "step": "delivered", "findings": "2"}, {"event": "nope", "step": "matched"}):
            with self.subTest(meta=meta):
                self.refused(self.rt.cmd_note_sub, id=self.sid, **meta)
        self.assertEqual(self.events(), [])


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


class PrFilterTest(RootBase):
    def test_activity_by_pr(self):
        self.keep("job001", continues={"pr": 7, "branch": "agent/x"})
        self.keep("job002")
        self.keep("job003", repo="other")
        for jid in ("job001", "job002", "job003"):
            self.call(self.rt.cmd_note_job, id=jid, event="queued")
        self.ran("job002", "job003")
        self.call(self.rt.cmd_note_job, id="job002", event="done", pr=7)
        self.call(self.rt.cmd_note_job, id="job003", event="done", pr=7)
        self.rt.write_sub({"id": "0a1b2c3d", "repo": "r", "full_name": "o/r", "bind": {"pr": 7}, "note": "",
                           "origin": {"chat_id": OWNER, "conv_id": "c0ffee01"}, "grants": []})
        self.call(self.rt.cmd_note_sub, id="0a1b2c3d", event="push", step="matched", pr=7)
        self.call(self.rt.cmd_note_sub, id="0a1b2c3d", event="push", step="matched", pr=8)
        found = loop_events.for_pr(self.events(), "r", 7)
        self.assertEqual([(e["request_id"], e["action"]) for e in found],
                         [("job001", "queue"), ("job002", "finish"), ("0a1b2c3d", "pr_event")])

        cli, logged = support.load_tool("activity"), self.events()
        with mock.patch.object(cli.activity, "read_local", lambda since, problems=None, now=None: logged), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["--repo", "r", "--pr", "7"], cfg={}), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("event push, step matched, pr 7, chat 42, conv c0ffee01, repo r"), lines[0])
        for argv in (["--pr", "7"], ["--repo", "r"], ["--repo", "../r", "--pr", "7"], ["--repo", "r", "--pr", "0"]):
            with self.subTest(argv=argv), mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli.main(argv, cfg={}), 2)


class PrStopTest(RootBase):
    """`activity --repo NAME --pr N` ends a stopped job's history at the owner's stop, queued or running."""

    def stop(self, job, rounds):
        self.call(lambda req: self.rt.cmd_control_job(req, self.clock, take=False), id=job["id"], rounds=rounds,
                  trace_id=job["trace_id"])

    def test_stops_in_the_pr_history(self):
        cont = {"pr": 7, "branch": "agent/x"}
        queued = self.signed_job("stopq1", "aaaa0001", continues=cont)
        running = self.signed_job("stopr1", "aaaa0001", continues=cont)
        other = self.signed_job("stopo1", "aaaa0001", repo="other", continues=cont)
        for job in (queued, running, other):
            self.call(self.rt.cmd_note_job, id=job["id"], event="queued")
        self.stop(queued, "stop")
        self.stop(other, "stop")
        self.check(running)
        self.stop(running, "stop")
        found = loop_events.for_pr(self.events(), "r", 7)
        self.assertEqual([(e["request_id"], e["action"], e["details"].get("rounds")) for e in found],
                         [("stopq1", "queue", None), ("stopr1", "queue", None), ("stopq1", "control", "stop"),
                          ("stopr1", "start", None), ("stopr1", "control", "stop")])
        self.assertEqual({k: found[2]["details"][k] for k in ("repo", "continues")}, {"repo": "r", "continues": 7})
        self.assertEqual(found[2]["subject"], "r #7")
        cli, logged = support.load_tool("activity"), self.events()
        with mock.patch.object(cli.activity, "read_local", lambda since, problems=None, now=None: logged), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["--repo", "r", "--pr", "7"], cfg={}), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertTrue(any("job control" in line and "stopr1" in line for line in lines), lines)
        self.assertFalse(any("stopo1" in line for line in lines), "the same PR number in another clone")
        self.assertNotIn("Private", json.dumps(self.events()))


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


if __name__ == "__main__":
    unittest.main()
