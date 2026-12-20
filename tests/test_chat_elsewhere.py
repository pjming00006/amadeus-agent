"""Offline tests for the "[Feed since …]" line (lib/chat/chat_elsewhere.py): what happened in other chats and
conversations, in front of a chat turn.

- end to end: a task confirmed in a group -> one line in the owner's private conversation's next chat turn
  (with the group's cached title), once (watermark); not in the asking conversation
- filtering: the request's own conversation and conversations that got it as a decision line are left out;
  irrelevant events (reads, refusals) never count
- watermark: a fresh conversation looks back FIRST_LOOKBACK; a late-noted event still shows once; gone
  conversations' watermarks are dropped
- cap: newest first, MAX_ITEMS, "+N more"; local time zone; dev jobs from their records
- failure tolerance: a broken digest leaves the prompt as it was and writes an error trace; traces carry counts only
"""

import json
import os
import pathlib
import shutil
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from support import notice_sender
import support  # noqa: F401
from test_chat_decisions import GROUP, OWNER, Base
from chat import chat_decisions as cd  # noqa: E402
from chat import chat_elsewhere as ce  # noqa: E402
from chat import chat_titles  # noqa: E402
from chat import turn_core as tb  # noqa: E402
from ra_common import activity_event, user_settings  # noqa: E402
from tracing import tracing  # noqa: E402

GROUP_ENV = {"RA_CONV_ID": "0a0b0c0d", "RA_CHAT_ID": GROUP, "RA_ACCOUNT": "main"}
T0 = 1764900000  # 2025-12-05 02:00 UTC = 12-04 18:00 in Los Angeles


def item(at, key, conv=None, chat=None, src="task", word="confirmed", noted=None, shown=()):
    return {"at": at, "noted": noted or at, "key": key, "src": src, "rid": key, "word": word, "chat": chat,
            "conv": conv, "shown": list(shown)}


def real_reader(test):
    """Put the digest's real reader back (tests/support.py stubs it for every other test)."""
    patcher = mock.patch.object(ce, "stored", support.ELSEWHERE_STORED)
    patcher.start()
    test.addCleanup(patcher.stop)


def turn(conv):
    return types.SimpleNamespace(conv_id=conv, lock=threading.Lock(), aborted=False)


class DigestTest(unittest.TestCase):
    def test_own_conversation_and_shown_lines_are_left_out(self):
        items = [item(T0 - 60, "t1111", conv="aaaa0001", chat=OWNER),
                 item(T0 - 50, "t2222", conv="bbbb0002", chat=OWNER, shown=["aaaa0001"]),
                 item(T0 - 40, "t3333", conv="bbbb0002", chat=OWNER)]
        line, shown, more, _ = ce.digest(items, OWNER, "aaaa0001", T0 - 3600, "UTC", T0)
        self.assertEqual(line, "[Feed since 01:00: 01:59 task t3333 confirmed here (another conversation)]")
        self.assertEqual((shown, more), (1, 0))
        self.assertEqual(ce.digest(items[:1], OWNER, "aaaa0001", T0 - 3600, "UTC", T0), ("", 0, 0, 0))

    def test_cap_newest_first_and_more(self):
        items = [item(T0 - 600 + i * 60, f"t{i:04d}") for i in range(8)]
        line, shown, more, _ = ce.digest(items, OWNER, "aaaa0001", T0 - 3600, "UTC", T0)
        self.assertEqual((shown, more), (5, 3))
        self.assertTrue(line.startswith("[Feed since 01:00: 01:57 task t0007 confirmed · 01:56 task t0006"))
        self.assertTrue(line.endswith("01:53 task t0003 confirmed · +3 more]"))

    def test_only_shown_subscriptions_count(self):
        items = [item(T0 - i, f"t{i}") for i in range(1, 8)]
        for i in (0, 5, 6):
            items[i].update(src="subscription", pr=21, kind="push")
        line, shown, more, subscriptions = ce.digest(items, OWNER, "other", T0 - 60, "UTC", T0)
        self.assertEqual((shown, more, subscriptions), (5, 2, 1))
        self.assertEqual(line.count("PR #21 new commits"), 1)

    def test_local_time_zone_and_other_days(self):
        items = [item(T0 - 86000, "t1111", noted=T0 - 60), item(T0 - 120, "t2222")]
        line, _, _, _ = ce.digest(items, OWNER, "aaaa0001", T0 - 3600, "America/Los_Angeles", T0)
        self.assertEqual(line, "[Feed since 17:00: 17:58 task t2222 confirmed · 12/03 18:06 task t1111 confirmed]")

    def test_where_names_chats_from_the_cache_only(self):
        chat_titles.STATE.write_text(json.dumps({GROUP: {"title": 'Remi"nders]', "checked": T0, "seen": T0}}))
        self.addCleanup(chat_titles.STATE.unlink)
        tg = mock.Mock()
        chat_titles.set_client(notice_sender(tg).groups)
        self.addCleanup(chat_titles.set_client, None)
        self.assertEqual(ce.where({"chat": GROUP}, OWNER), ' in group (untrusted title) "Reminders"')
        self.assertEqual(ce.where({"chat": "-100555"}, OWNER), " in a group")
        self.assertEqual(ce.where({"chat": "77"}, OWNER), " in private chat")
        self.assertEqual(ce.where({"chat": None}, OWNER), "")
        chat_titles.STATE.write_text(json.dumps({GROUP: {"title": 'x' * 100 + '"'}}))
        self.assertEqual(ce.where({"chat": GROUP}, OWNER), f' in group (untrusted title) "{"x" * chat_titles.MAX_TITLE}"')
        tg.call.assert_not_called()

    def test_only_relevant_events_are_noted(self):
        st = {}
        ev = {"source": "email", "action": "send", "outcome": "approved", "request_id": "d1", "ts": "x"}
        self.assertFalse(ce.note(st, ev, None, [], T0, T0), "approved isn't sent yet")
        self.assertFalse(ce.note(st, dict(ev, outcome="refused"), None, [], T0, T0))
        self.assertTrue(ce.note(st, dict(ev, outcome="sent"), {"conv": "aaaa0001", "chat": OWNER}, ["x"], T0, T0))
        self.assertTrue(ce.note(st, dict(ev, source="task", action="create", outcome="proposed", request_id="t1"),
                                None, [], T0, T0))
        self.assertTrue(ce.note(st, dict(ev, source="task", action="confirm", outcome="confirmed", request_id="t1"),
                                None, [], T0 + 5, T0 + 5))
        self.assertEqual([(i["key"], i["word"]) for i in st["elsewhere"]],
                         [("email:d1", "sent"), ("task:t1", "confirmed")], "a request's newer state replaces it")
        self.assertFalse(ce.note(st, "not an event", None, [], T0, T0), "never raises")
        added = support.agent_actions("elsewhere.add")[-1]
        self.assertEqual(added["meta"], {"sub": None, "item": st["elsewhere"][-1]["id"]})
        self.assertEqual(added["outcome"], "ok")

    def test_cancel_intent_is_hidden_even_when_read_after_the_result(self):
        for outcome in ("failed", "cancelled"):
            with self.subTest(outcome=outcome):
                st = {}
                result = {"source": "task", "action": "cancel", "outcome": outcome, "request_id": "t1234",
                          "ts": "2025-12-05T01:59:00Z"}
                intent = dict(result, action="cancel_intent", outcome="done")
                # The S3 read can return same-second events in either order.
                for ev in (result, intent):
                    ce.note(st, ev, None, [], T0 - 60, T0 - 60)
                line, _, _, _ = ce.digest(st.get("elsewhere", []), OWNER, "aaaa0001", T0 - 3600, "UTC", T0)
                expected = "[Feed since 01:00: 01:59 task t1234 cancelled]" if outcome == "cancelled" else ""
                self.assertEqual(line, expected)

    def test_dev_jobs_from_their_records(self):
        jobs = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, jobs)

        def z(t):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        for job in ({"id": "m1lke7", "status": "done", "created": z(T0 - 900), "finished": z(T0 - 60),
                     "pr_number": 125, "chat_id": GROUP, "origin": {"conv_id": "0a0b0c0d"}},
                    {"id": "abc123", "status": "queued", "created": z(T0 - 30), "origin": {"conv_id": "aaaa0001"}},
                    {"id": "old111", "status": "failed", "created": z(T0 - 9000), "finished": z(T0 - 8000)},
                    {"id": "run111", "status": "running", "created": z(T0 - 100)}):
            (jobs / f"{job['id']}.json").write_text(json.dumps(job))
        items = ce.job_items(T0 - 3600, jobs)
        self.assertEqual(sorted(i["rid"] for i in items), ["abc123", "m1lke7"])
        line, _, _, _ = ce.digest(items, OWNER, "aaaa0001", T0 - 3600, "UTC", T0)
        self.assertEqual(line, '[Feed since 01:00: 01:59 job m1lke7 done (PR #125) in a group]')


class WatermarkTest(unittest.TestCase):
    def setUp(self):
        real_reader(self)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.file = self.dir / "decisions.json"
        self.state = {OWNER: {"conv_id": "aaaa0001", "convs": {"bbbb0002": {}}}}
        self.saved = []

    def run_turn(self, items, now, conv="aaaa0001"):
        self.file.write_text(json.dumps({"elsewhere": items}))
        return ce.for_turn(self.state, OWNER, turn(conv), "hello", "UTC", self.saved.append, now=now,
                           decisions_file=self.file, jobs_dir=self.dir / "jobs")

    def test_fresh_conversation_looks_back_two_hours_then_only_newer(self):
        items = [item(T0 - 3 * 3600, "t0old"), item(T0 - 3600, "t1new")]
        self.assertEqual(self.run_turn(items, T0), "[Feed since 00:00: 01:00 task t1new confirmed]\nhello")
        self.assertEqual(self.state[OWNER]["elsewhere"], {"aaaa0001": T0})
        self.assertEqual(self.run_turn(items, T0 + 60), "hello", "already shown")
        late = items + [item(T0 - 300, "t2late", noted=T0 + 90)]  # an event read late (the bucket's poll)
        self.assertEqual(self.run_turn(late, T0 + 120), "[Feed since 02:01: 01:55 task t2late confirmed]\nhello")

    def test_gone_conversations_lose_their_watermark(self):
        self.state[OWNER]["elsewhere"] = {"gone0000": T0 - 50, "bbbb0002": T0 - 50}
        self.run_turn([], T0)
        self.assertEqual(self.state[OWNER]["elsewhere"], {"bbbb0002": T0 - 50, "aaaa0001": T0})

    def test_never_older_than_lookback(self):
        self.state[OWNER]["elsewhere"] = {"aaaa0001": T0 - 3 * 86400}
        items = [item(T0 - 2 * 86400, "t0old", noted=T0 - 10), item(T0 - 3600, "t1new")]
        self.assertEqual(self.run_turn(items, T0), "[Feed since 12/04 02:00: 01:00 task t1new confirmed]\nhello")

    def test_a_broken_digest_never_fails_the_turn(self):
        traces = self.dir / "traces"
        with mock.patch.dict(os.environ, {"RA_TRACES": str(traces)}), \
                mock.patch.object(ce, "stored", side_effect=RuntimeError("disk")):
            self.assertEqual(self.run_turn([], T0), "hello")
        events = [json.loads(x) for f in (traces / "turns").glob("*.jsonl") for x in f.read_text().splitlines()]
        self.assertEqual([(e["action"], e["outcome"], e["reason"]) for e in events],
                         [("elsewhere.digest", "error", "RuntimeError")])

    def test_trace_has_counts_only(self):
        traces = self.dir / "traces"
        items = [item(T0 - 60 * i, f"t{i:04d}") for i in range(1, 8)]
        with mock.patch.dict(os.environ, {"RA_TRACES": str(traces)}):
            text = self.run_turn(items, T0)
        events = [json.loads(x) for f in (traces / "turns").glob("*.jsonl") for x in f.read_text().splitlines()]
        self.assertEqual([(e["action"], e["outcome"], e["meta"]) for e in events],
                         [("elsewhere.digest", "ok", {"items": 5, "more": 2, "chars": len(text.splitlines()[0]),
                                                      "subscriptions": 0, "chat_kind": "private"})])
        self.assertNotIn("t0001", json.dumps(events))
        self.assertTrue(tracing.valid_trace_id(events[0]["trace_id"]))

    def test_feed_switches_are_independent_and_skips_use_the_turn_trace(self):
        self.file.write_text(json.dumps({"elsewhere": [item(T0 - 10, "t1")]}))
        for disabled in ("feed_private", "feed_non_private"):
            for key, kind in ((OWNER, "private"), (GROUP, "non-private")):
                trace_id = tracing.new_trace_id()
                off = disabled == "feed_" + kind.replace("-", "_")
                snapshot = (user_settings.Store(None, "", {}), {"values": {disabled: "off"}})
                with mock.patch.object(ce.host_config, "owner_settings_snapshot", return_value=snapshot):
                    text = ce.for_turn({}, key, turn("another"), "hi", "UTC", self.saved.append, trace_id,
                                       now=T0, decisions_file=self.file, jobs_dir=self.dir / "jobs")
                self.assertEqual("[Feed since " in text, not off)
                event, = [e for e in support.agent_actions("elsewhere.digest") if e["trace_id"] == trace_id]
                self.assertEqual(event["meta"]["chat_kind"], kind)
                self.assertEqual((event["outcome"], event["reason"]),
                                 ("skipped", "setting_off") if off else ("ok", None))

    def test_unknown_platform_gets_no_feed(self):
        with mock.patch.object(ce, "stored") as read:
            self.assertEqual(ce.for_turn({}, OWNER, turn("a"), "hi", "UTC", None, platform="other"), "hi")
        read.assert_not_called()

    def test_no_conversation_or_aborted_turn_leaves_the_prompt(self):
        t = turn(None)
        self.assertEqual(ce.for_turn(self.state, OWNER, t, "hi", "UTC", self.saved.append, now=T0,
                                     decisions_file=self.file), "hi")
        t = turn("aaaa0001")
        t.aborted = True
        self.assertEqual(ce.for_turn(self.state, OWNER, t, "hi", "UTC", self.saved.append, now=T0,
                                     decisions_file=self.file), "hi")


def pin_clock(test, at):
    """Run the test's clock from `at` (time.time and the activity log's event stamps), so the "[Feed since
    HH:MM: …]" line doesn't depend on when the suite runs (near midnight UTC "since" is on the previous day and
    gets its date)."""
    start, real = time.time(), time.time

    def clock():
        return at + (real() - start)

    for patcher in (mock.patch("time.time", clock),
                    mock.patch.object(activity_event, "now_ts",
                                      lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock())))):
        patcher.start()
        test.addCleanup(patcher.stop)


class BridgeTest(Base):
    NOW = T0 + 10 * 3600  # 12:00 UTC: two hours back is the same day

    def setUp(self):
        pin_clock(self, self.NOW)
        super().setUp()
        real_reader(self)
        self.group = self.group_chat()
        chat_titles.STATE.write_text(json.dumps({GROUP: {"title": "Reminders", "checked": self.now,
                                                         "seen": self.now}}))
        self.addCleanup(chat_titles.STATE.unlink)

    def test_a_task_confirmed_in_a_group_shows_once_in_the_private_chat(self):
        self.record("task", "create", "proposed", "t9a1", "agent", "Remind me", None, env=GROUP_ENV)
        self.record("task", "confirm", "confirmed", "t9a1", "owner")
        self.record("email", "request", "proposed", "d1e2", "agent", "to x@y: Hi", None, env=GROUP_ENV)  # no count
        self.tick()
        self.assertEqual(len(self.group_lines(self.group, "0a0b0c0d")), 1, "the asking conversation's own line")
        text = self.say("what's new?")
        first = text.splitlines()[0]
        self.assertRegex(first, r'^\[Feed since \d\d:\d\d: \d\d:\d\d task t9a1 confirmed in group '
                                r'\(untrusted title\) "Reminders"\]$')
        self.assertNotIn("Remind me", first, "metadata only")
        self.assertNotIn("[Feed since ", self.say("and now?"), "once per conversation")

    def test_group_turn_gets_events_from_other_chats(self):
        self.record("task", "create", "proposed", "t9a1", "agent", "Remind me", None, env=GROUP_ENV)
        self.record("task", "confirm", "confirmed", "t9a1", "owner")
        self.tick()
        self.assertIn("t9a1 confirmed", self.say("what's new?"))
        other = "-100555"
        self.group_chat(other)
        msg = {"chat_id": other, "user_id": OWNER, "text": "hello", "message_id": 950}
        tb.handle(notice_sender(self.tg), {OWNER}, self.bridge.state, msg, tb.Turn(other, "chat", None, 1, msg))
        prompt = self.calls[-1]["text"]
        self.assertIn("hello", prompt)
        self.assertIn("[Feed since ", prompt)
        self.assertIn('t9a1 confirmed in group (untrusted title) "Reminders"', prompt)

    def test_a_deploy_line_in_this_conversation_isnt_repeated(self):
        sha = "a" * 40
        self.record("deploy", "result", "done", sha, "system", f"{sha[:7]} deployed")
        self.tick()
        self.assertTrue(any("deploy aaaaaaa" in ln for ln in self.lines("cur00001")), "chat_decisions' own line")
        self.assertNotIn("[Feed since ", self.say("hi"))
        line, _, _, _ = ce.digest(ce.stored(cd.DONE), OWNER, "another", self.now - 3600,
                               "UTC", self.now + 5)
        self.assertIn("deploy aaaaaaa ok", line)


class BridgeJustAfterMidnightTest(BridgeTest):
    """The same turns with the clock at 00:30 UTC (CI's zone): "since" is yesterday, so it carries its date."""
    NOW = T0 - 5400  # 2025-12-05 00:30 UTC

    def test_a_task_confirmed_in_a_group_shows_once_in_the_private_chat(self):
        self.record("task", "create", "proposed", "t9a1", "agent", "Remind me", None, env=GROUP_ENV)
        self.record("task", "confirm", "confirmed", "t9a1", "owner")
        self.tick()
        self.assertRegex(self.say("what's new?").splitlines()[0],
                         r'^\[Feed since 12/04 22:30: 00:30 task t9a1 confirmed in group '
                         r'\(untrusted title\) "Reminders"\]$')


if __name__ == "__main__":
    unittest.main()
