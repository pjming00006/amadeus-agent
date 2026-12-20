"""The pinned overview in the owner's private chat (lib/chat/overview.py): rendering, the change check and debounce,
recreating a deleted message, /overview on|off, and its hooks in the bridge and the Lambda."""

import json
import os
import pathlib
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import support

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
from chat import chat_decisions  # noqa: E402
from chat import overview  # noqa: E402
from chat import chat_bridge, telegram_format, telegram_notices, turn_core as tb  # noqa: E402
from devjobs import dev_jobs, pr_sync  # noqa: E402
import ra_common.activity as activity  # noqa: E402

OWNER = "42"
NOW = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)  # 10:00 in Los Angeles
ZONE = "America/Los_Angeles"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def ev(source, rid, outcome, actor="agent", subject="", at=NOW - timedelta(hours=1)):
    return {"ts": iso(at), "source": source, "action": "request", "request_id": rid, "outcome": outcome,
            "actor": actor, "subject": subject, "details": {}}


def trace_events(prefix="overview."):
    out = []
    for p in sorted(pathlib.Path(support.TRACES, "turns").glob("*.jsonl")):
        out += [e for e in map(json.loads, p.read_text().splitlines()) if str(e.get("action", "")).startswith(prefix)]
    return out


class FakeBridge:
    owner = OWNER
    activity_bucket = None
    tb = tb

    def __init__(self, tg):
        self.tg = tg
        self.notices = support.notice_sender(tg)
        self.groups = self.notices.groups


class Paths(unittest.TestCase):
    """Job files, pr-sync.json and the overview's state in a temporary dir."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="ra-overview-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "jobs").mkdir()
        for target, value in ((dev_jobs, "JOBS_DIR"), (pr_sync, "STATE")):
            p = mock.patch.object(target, value, self.tmp / ("jobs" if value == "JOBS_DIR" else "pr-sync.json"))
            p.start()
            self.addCleanup(p.stop)
        overview.STATE.unlink(missing_ok=True)
        self.addCleanup(overview.STATE.unlink, missing_ok=True)
        shutil.rmtree(activity.ACTIVITY_DIR, True)  # no approvals from other tests
        self.addCleanup(shutil.rmtree, activity.ACTIVITY_DIR, True)
        self.tg = support.FakeTelegram()
        self.tasks = []
        self.ov = overview.Overview(FakeBridge(self.tg), tz_name=ZONE, list_tasks=lambda: list(self.tasks))

    def job(self, jid, status, title, **kw):
        dev_jobs.save_job(dict({"id": jid, "status": status, "title": title, "created": iso(NOW)}, **kw))

    def calls(self, method=None):
        return [(m, p) for m, p in getattr(self.tg, "calls", []) if method is None or m == method]


def drawn(data, zone):
    """render() as Telegram shows it: the card's Markdown through the adapter's card_html()."""
    text, body = overview.render(data, NOW, zone)
    return telegram_format.card_html(text), body


class RenderTest(unittest.TestCase):
    zone = overview.host_config.zone(ZONE)

    def test_empty_state(self):
        text, body = drawn({}, self.zone)
        self.assertEqual(text, "📌 <b>Overview</b>\n\n<b>Waiting for you</b> → nothing\n\n<b>Dev jobs</b> → none\n\n"
                               "<b>Next 24 h</b> → no tasks\n\nUpdated 10:00")
        self.assertNotIn("Updated", body, "the change check ignores the clock")
        self.assertNotIn("|", text, "no tables")

    def test_overflow_and_escaping(self):
        data = {"approvals": [{"source": "email", "rid": f"{i:012x}", "subject": f"to a@b.c: <Hi> {i}", "at": 0}
                              for i in range(6)],
                "pending_tasks": [{"id": "t1a2b", "summary": "Weekdays 09:00"}, {"id": "t3c4d", "summary": "Daily"}],
                "pr_cards": [{"repo": "o/remote-agent", "number": 76, "title": "Activity log"}],
                "running": [{"id": "ab12cd", "title": "Pinned overview", "started": iso(NOW - timedelta(minutes=26)),
                             "round": 1}],
                "queued": [{"id": f"q{i}aaaa", "title": f"Job {i}"} for i in range(5)],
                "due": [(NOW + timedelta(hours=h), {"id": "t1a2b", "summary": "Weekdays 09:00"}) for h in range(1, 11)]}
        text, _ = drawn(data, self.zone)
        self.assertIn("<b>Waiting for you</b> → 9", text)
        self.assertIn("📧 Email · to a@b.c: &lt;Hi&gt; 0", text)
        self.assertEqual(text.count("📧"), 6)
        self.assertIn("⏰ Task t1a2b · Weekdays 09:00", text)
        self.assertNotIn("PR #76", text, "past the 8 shown")
        self.assertIn("+1 more", text)
        self.assertIn("<b>Dev jobs</b> → 1 running · 5 queued", text)
        self.assertIn("▶️ ab12cd · review 1/3 · 26m · Pinned overview", text)
        self.assertEqual([ln for ln in text.splitlines() if ln.startswith("⏳")],
                         ["⏳ q0aaaa · Job 0", "⏳ q1aaaa · Job 1", "⏳ q2aaaa · Job 2"])
        self.assertIn("+2 more queued", text)
        self.assertIn("<b>Next 24 h</b> → 10 tasks", text)
        self.assertIn("⏰ 11:00 · t1a2b · Weekdays 09:00", text, "local time")
        self.assertIn("+2 more", text.split("Next 24 h")[1])
        self.assertLessEqual(len(text), telegram_notices.TEXT_LIMIT)

    def test_tasks_unavailable(self):
        text, _ = drawn({"tasks_error": True}, self.zone)
        self.assertIn("<b>Next 24 h</b> → tasks unavailable", text)


class ApprovalsTest(unittest.TestCase):
    def test_waiting_closed_and_expired(self):
        old = NOW - timedelta(hours=30)
        events = [ev("email", "a" * 12, "proposed", subject="to x@y: Hi"),
                  ev("drive", "b" * 12, "proposed", subject="report.pdf x@y"),
                  ev("drive", "b" * 12, "approved", actor="owner"),
                  ev("calendar", "c" * 12, "proposed", at=old),               # past 24 h: dropped by the tool
                  ev("repo", "d" * 12, "discarded", actor="owner"),          # the Lambda's half, read first
                  ev("repo", "d" * 12, "proposed"),
                  ev("app", "e" * 12, "refused", actor="system"),            # a refused tap: still waiting
                  ev("app", "e" * 12, "proposed", at=NOW - timedelta(hours=2)),
                  ev("task", "t1a2b", "proposed")]                            # tasks come from agent-tasks list
        got = overview.pending_approvals(events, NOW.timestamp())
        self.assertEqual([(p["source"], p["rid"][:1]) for p in got], [("app", "e"), ("email", "a")])

    def test_reads_the_activity_log(self):
        shutil.rmtree(activity.ACTIVITY_DIR, True)
        self.addCleanup(shutil.rmtree, activity.ACTIVITY_DIR, True)
        activity.record("email", "request", "proposed", "f" * 12, "agent", "to x@y: Hi")
        activity.record("drive", "request", "proposed", "9" * 12, "agent", "a.pdf")
        activity.record("drive", "send", "sent", "9" * 12, "system", "a.pdf")
        ov = overview.Overview(FakeBridge(support.FakeTelegram()), tz_name=ZONE, list_tasks=lambda: [])
        data, failed = ov.gather(datetime.now(timezone.utc))
        self.assertEqual([a["rid"] for a in data["approvals"]], ["f" * 12])
        self.assertEqual(failed, [])


class RefreshTest(Paths):
    def test_creates_pins_silently_then_skips_unchanged(self):
        before = len(trace_events("overview.refresh"))
        self.assertEqual(self.ov.refresh(now=NOW), "create")
        (m1, send), (m2, pin) = self.calls()
        self.assertEqual((m1, m2), ("sendMessage", "pinChatMessage"))
        self.assertTrue(send["disable_notification"])
        self.assertEqual(send["chat_id"], 42, "the owner's private chat")
        self.assertEqual(send["parse_mode"], "HTML")
        self.assertTrue(pin["disable_notification"])
        mid = overview.load()["message_id"]
        self.assertEqual(pin["message_id"], mid)
        self.assertEqual(self.ov.refresh(now=NOW + timedelta(minutes=3)), "unchanged")
        self.assertEqual(len(self.calls()), 2, "nothing sent: Telegram rejects identical edits")
        self.job("ab12cd", "queued", "A new job")
        self.assertEqual(self.ov.refresh(now=NOW + timedelta(minutes=4)), "edit")
        method, edit = self.calls()[-1]
        self.assertEqual((method, edit["message_id"]), ("editMessageText", mid))
        self.assertIn("⏳ ab12cd · A new job", edit["text"])
        self.assertTrue(edit["text"].endswith("Updated 10:04"))
        self.tg.answers = {"getChat": {"ok": True, "result": {"pinned_message": {"message_id": mid}}}}
        self.assertEqual(self.ov.refresh(safety=True, now=NOW + timedelta(minutes=14)), "edit",
                         "the safety refresh moves the Updated line")
        events = trace_events("overview.refresh")[before:]
        self.assertEqual([e["outcome"] for e in events], ["ok", "ok"])
        self.assertEqual([e["meta"]["mode"] for e in events], ["create", "edit"])

    def test_uncertain_create_stays_unconfirmed_until_explicit_reset(self):
        self.tg.answers = {"sendMessage": lambda _: None}
        self.assertEqual(self.ov.refresh(now=NOW), "error")
        self.assertEqual(self.ov.refresh(safety=True, now=NOW), "error")
        self.assertEqual(len(self.calls("sendMessage")), 1)
        self.assertIn("unconfirmed", self.ov.command("/overview"))
        self.ov.command("/overview off")
        self.ov.command("/overview on")
        self.tg.answers.clear()
        self.assertEqual(self.ov.refresh(now=NOW), "create")
        self.assertEqual(len(self.calls("sendMessage")), 2)

    def test_recreates_a_deleted_message(self):
        self.ov.refresh(now=NOW)
        old = overview.load()["message_id"]
        self.tg.answers = {"editMessageText": {"ok": False, "error_code": 400,
                                               "description": "Bad Request: message to edit not found"}}
        self.job("ab12cd", "queued", "A new job")
        self.assertEqual(self.ov.refresh(now=NOW), "recreate")
        self.assertEqual([m for m, _ in self.calls()][-3:], ["editMessageText", "sendMessage", "pinChatMessage"])
        self.assertNotEqual(overview.load()["message_id"], old)

    def test_not_modified_counts_as_done_and_other_errors_dont_recreate(self):
        self.ov.refresh(now=NOW)
        self.tg.answers = {"editMessageText": {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}}
        self.job("ab12cd", "queued", "A new job")
        self.assertEqual(self.ov.refresh(now=NOW), "edit")
        self.tg.answers = {"editMessageText": None}
        self.tg.answers = {"editMessageText": {"ok": False, "description": "Too Many Requests"}}
        self.job("cd34ef", "queued", "Another")
        self.assertEqual(self.ov.refresh(now=NOW), "error")
        self.assertEqual(len(self.calls("sendMessage")), 1)
        self.assertEqual(trace_events("overview.refresh")[-1]["reason"], "edit_failed")

    def test_safety_refresh_repins_when_nothing_is_pinned(self):
        self.ov.refresh(now=NOW)
        before = len(trace_events("overview.refresh"))
        self.tg.answers = {"getChat": {"ok": True, "result": {"id": 42}}}
        self.ov.refresh(safety=True, now=NOW)
        self.assertEqual([m for m, _ in self.calls()][-2:], ["getChat", "pinChatMessage"])
        self.tg.answers = {"getChat": {"ok": True, "result": {"id": 42, "pinned_message": {"message_id": 7}}}}
        self.ov.refresh(safety=True, now=NOW)
        self.assertEqual(self.calls()[-1][0], "getChat", "another pin the owner made is left alone")
        event, = trace_events("overview.refresh")[before:]
        self.assertEqual((event["outcome"], event["meta"]["mode"]), ("ok", "repin"))

    def test_unchanged_failures_still_trace(self):
        self.ov.refresh(now=NOW)
        self.tg.answers = {"getChat": {"ok": False}}
        self.ov.refresh(safety=True, now=NOW)
        self.assertEqual(trace_events("overview.refresh")[-1]["reason"], "pin_check_failed")
        original, _ = self.ov.gather(NOW)
        with mock.patch.object(self.ov, "gather", return_value=(original, ["approvals"])):
            self.assertEqual(self.ov.refresh(now=NOW), "unchanged")
        e = trace_events("overview.refresh")[-1]
        self.assertEqual((e["outcome"], e["reason"], e["meta"]["mode"]), ("error", "partial", "unchanged"))

    def test_failures_are_caught_and_traced(self):
        def broken(*a, **kw):
            raise RuntimeError("boom")
        self.ov.list_tasks = broken
        self.tg.call = broken
        self.assertEqual(self.ov.refresh(now=NOW), "error")
        self.assertEqual(trace_events("overview.refresh")[-1]["reason"], "refresh_failed")

    def test_tasks_waiting_and_due(self):
        self.tasks = [{"id": "t1a2b", "state": "pending", "summary": "Weekdays 09:00",
                       "schedule": "cron(0 9 ? * MON-FRI *)"},
                      {"id": "t3c4d", "state": "active", "summary": "Daily 11:30", "schedule": "cron(30 11 * * ? *)"},
                      {"id": "t5e6f", "state": "active", "summary": "Next week", "schedule": "at(2026-12-20T09:00:00)"}]
        self.ov.refresh(now=NOW)
        text = self.calls("sendMessage")[-1][1]["text"]
        self.assertIn("⏰ Task t1a2b · Weekdays 09:00", text)
        self.assertIn("<b>Next 24 h</b> → 1 task\n⏰ 11:30 · t3c4d · Daily 11:30", text)
        self.assertNotIn("t5e6f", text)

    def test_pr_card_waiting(self):
        pr_sync.STATE.write_text(json.dumps({
            "repos": {"o/remote-agent": {"live": "c1"}, "o/other": {"live": "c2"}},
            "cards": {"c1": {"status": "open", "prs": [{"number": 76, "title": "Activity log"}]},
                      "c2": {"status": "queued", "prs": [{"number": 3, "title": "Queued already"}]}}}))
        self.ov.refresh(now=NOW)
        text = self.calls("sendMessage")[-1][1]["text"]
        self.assertIn("<b>Waiting for you</b> → 1\n⚠️ PR #76 · remote-agent · Activity log", text)


class TickTest(Paths):
    def setUp(self):
        super().setUp()
        self.started = []
        p = mock.patch.object(overview.threading, "Thread", self.fake_thread)
        p.start()
        self.addCleanup(p.stop)

    def fake_thread(self, target, kwargs=None, daemon=None):
        started = self.started

        class T:
            def start(self):
                started.append(kwargs)

            def is_alive(self):
                return False
        return T()

    def test_change_check_and_debounce(self):
        self.assertTrue(self.ov.tick(mono=1000), "first tick: dirty")
        self.assertFalse(self.ov.tick(mono=1005), "debounced")
        self.assertFalse(self.ov.tick(mono=1030), "nothing changed")
        self.job("ab12cd", "queued", "A new job")
        self.assertTrue(self.ov.tick(mono=1031), "a job file changed")
        self.job("ab12cd", "running", "A new job")
        os.utime(dev_jobs.job_path("ab12cd"), ns=(1, 1))
        self.assertFalse(self.ov.tick(mono=1040), "a change within DEBOUNCE waits")
        self.assertTrue(self.ov.tick(mono=1052), "...for the next tick")
        overview.poke(type("B", (), {"__dict__": {"overview": self.ov}})(), [{"source": "task"}])
        self.assertTrue(self.ov.tasks_stale)
        self.assertTrue(self.ov.tick(mono=1080), "a pushed task event")
        self.assertTrue(self.ov.tick(mono=1000 + overview.SAFETY_EVERY), "safety refresh")
        self.assertEqual([k["safety"] for k in self.started], [True, False, False, False, True])

    def test_bridge_hooks(self):
        bridge = chat_bridge.Bridge(support.notice_sender(self.tg), None, "q", {OWNER}, {}, owner=OWNER)
        overview.tick(bridge)
        self.assertEqual(self.started, [], "a bridge without start() has no overview (tests, no chat config)")
        overview.start(bridge)
        marker = dict(bridge.marker)
        overview.tick(bridge)
        self.assertEqual(len(self.started), 1)
        self.assertEqual(bridge.marker, marker, "never owner activity for idle stop")
        bridge.overview.dirty = False
        with chat_decisions._lock:
            chat_decisions.apply(bridge, chat_decisions.load(0, chat_decisions.DONE.with_name("x.json")),
                                 [ev("task", "t1a2b", "confirmed", actor="owner")], 0)
        self.assertTrue(bridge.overview.dirty and bridge.overview.tasks_stale, "chat_decisions pokes it")


class ToggleTest(Paths):
    def test_off_unpins_and_stops_on_brings_it_back(self):
        self.ov.refresh(now=NOW)
        mid = overview.load()["message_id"]
        reply = self.ov.command("/overview off")
        self.assertTrue(reply.startswith("✅ Overview off"))
        self.assertEqual(self.calls()[-1], ("unpinChatMessage", {"chat_id": 42, "message_id": mid}))
        self.assertEqual(overview.load(), {"on": False})
        self.assertEqual(self.ov.refresh(now=NOW), "off")
        self.assertIn("Status: off", self.ov.command("/overview"))
        self.assertTrue(self.ov.command("/overview on").startswith("✅ Overview on"))
        self.assertTrue(self.ov.dirty)
        self.assertEqual(self.ov.refresh(now=NOW), "create")
        self.assertTrue(self.ov.command("/overview maybe").startswith("❓"))
        got = [(e["action"], e["outcome"], e["reason"]) for e in trace_events()
               if e["action"] != "overview.refresh"][-3:]
        self.assertEqual(got, [("overview.off", "ok", None), ("overview.on", "ok", None),
                               ("overview.set", "refused", "bad_option")])

    def test_bridge_answers_overview(self):
        bridge = chat_bridge.Bridge(support.notice_sender(self.tg), None, "q", {OWNER}, {}, owner=OWNER)

        class Now:  # the handler's thread, run at once
            def __init__(self, target, args=(), daemon=None):
                self.run = lambda: target(*args)

            def start(self):
                self.run()

        with mock.patch("chat.bridge_controls.threading.Thread", Now):
            bridge.command({"chat_id": 42, "user_id": OWNER}, "/overview off", "m1", None, 0)
            self.assertTrue(self.tg.texts()[-1].startswith("✅ Overview off"))
            self.assertFalse(overview.load()["on"])
            bridge.command({"chat_id": 42, "user_id": "99"}, "/overview on", "m2", None, 0)
        self.assertFalse(overview.load()["on"], "someone else's command changes nothing")
        self.assertEqual(tb.COMMANDS["overview"], "overview")


class LambdaTest(unittest.TestCase):
    def test_overview_is_routed_and_its_changes_recorded(self):
        import handler as h
        import inbound
        import inbound_rules
        from chats import Destination

        def recorded(text):
            return inbound_rules.bridge_command_event(inbound.Message("42", Destination("telegram", 42), text))

        self.assertEqual(h.COMMANDS["overview"][0], h.BRIDGE)
        self.assertEqual(recorded("/overview off"),
                         ("overview", "started", None, "pinned overview off", {"set": "off"}))
        self.assertEqual(recorded("/overview ON")[4], {"set": "on"})
        self.assertIsNone(recorded("/overview"), "a status report isn't recorded")


if __name__ == "__main__":
    unittest.main()
