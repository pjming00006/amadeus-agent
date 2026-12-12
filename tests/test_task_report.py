"""Expected-run counting (host/lib/task_schedule.py) and the weekly scheduled-task report
(host/lib/tracing/task_report.py): ok vs failed vs missing from trace files. Offline: fake `agent-tasks list`.
"""

import contextlib
import dataclasses
import datetime
import io
import html
import json
import os
import pathlib
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock
from zoneinfo import ZoneInfo

import support

support.stub_boto3()
import task_alerts  # noqa: E402
from tracing import task_report  # noqa: E402
from chat import owner_notice  # noqa: E402
import task_schedule as ts  # noqa: E402
from tracing import tracing  # noqa: E402


def load_lambda_tasks():
    """The wake-bot Lambda's tasks.py, imported and then taken out of sys.modules again (with handler and
    the rest), so test_wake_bot_*.py still import them fresh with their own fake boto3."""
    before, path = set(sys.modules), list(sys.path)
    for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
        os.environ.setdefault(k, v)
    support.add_wake_bot_src()
    try:
        import tasks
        return tasks
    finally:
        for name in set(sys.modules) - before:
            del sys.modules[name]
        sys.path[:] = path


lambda_tasks = load_lambda_tasks()

LA = ZoneInfo("America/Los_Angeles")
START = datetime.datetime(2026, 11, 23, tzinfo=LA)  # Monday
END = datetime.datetime(2026, 11, 30, tzinfo=LA)
NOW = datetime.datetime(2026, 11, 30, 8, 0, tzinfo=LA)  # the timer: Monday 08:00


def at(day, hh, mm=0):
    return datetime.datetime(2026, 11, day, hh, mm, tzinfo=LA)


class ScheduleTest(unittest.TestCase):
    def count(self, expr, start=START, end=END):
        return len(ts.firings(expr, start, end, LA))

    def test_daily_weekdays_weekly_and_one_time(self):
        self.assertEqual(self.count("cron(0 9 * * ? *)"), 7)
        self.assertEqual(self.count("cron(30 7 ? * MON-FRI *)"), 5)
        self.assertEqual(self.count("cron(0 8 ? * MON *)"), 1)
        self.assertEqual(self.count("cron(0 8 ? * 2 *)"), 1)  # AWS: 2 = Monday
        self.assertEqual(self.count("cron(0 9,21 ? * SAT,SUN *)"), 4)
        self.assertEqual(self.count("at(2026-11-25T10:00:00)"), 1)
        self.assertEqual(self.count("at(2026-11-30T10:00:00)"), 0, "end is exclusive")
        self.assertEqual(self.count("cron(0 9 1 * ? *)"), 0)
        self.assertIsNone(ts.firings("rate(1 day)", START, END, LA))
        self.assertEqual(ts.rate_interval("rate(2 hours)"), timedelta(hours=2))

    def test_week_across_dst_end(self):
        start, end = datetime.datetime(2026, 10, 26, tzinfo=LA), datetime.datetime(2026, 11, 2, tzinfo=LA)
        times = ts.firings("cron(0 9 * * ? *)", start, end, LA)
        self.assertEqual(len(times), 7)
        self.assertEqual({t.hour for t in times}, {9})

    def test_next_after_matches_the_lambda(self):
        self.addCleanup(setattr, lambda_tasks, "TZ_NAME", lambda_tasks.TZ_NAME)
        lambda_tasks.TZ_NAME = "America/Los_Angeles"
        now = datetime.datetime(2026, 11, 24, 18, 28, tzinfo=LA)
        for expr in ("at(2026-11-26T04:30:00)", "cron(30 18 * * ? *)", "cron(0 9 ? * MON-FRI *)",
                     "cron(0 9 ? * SAT,SUN *)", "cron(0 9 1 * ? *)", "cron(0 */6 * * ? *)", "cron(15 10 ? * 2 *)",
                     "cron(0 12 25 DEC ? 2026)", "cron(0,30 8-10 ? * TUE-THU *)"):
            with self.subTest(expr=expr):
                self.assertEqual(ts.next_after(expr, now, LA), lambda_tasks.next_run(expr, now))

    def test_describe(self):
        cases = {"cron(0 9 * * ? *)": "every day at 09:00", "cron(30 7 ? * MON-FRI *)": "Mon–Fri at 07:30",
                 "cron(0 8 ? * MON *)": "every Mon at 08:00", "cron(0 10 ? * SAT,SUN *)": "weekends at 10:00",
                 "cron(0 9 1 * ? *)": "on day 1 of the month at 09:00", "rate(1 day)": "every day",
                 "rate(2 hours)": "every 2 hours", "at(2026-12-01T20:30:00)": "once on 2026-12-01 at 20:30",
                 "cron(0 */2 * * ? *)": "cron(0 */2 * * ? *)"}
        for expr, want in cases.items():
            self.assertEqual(ts.describe(expr), want, expr)

    def test_lambda_lists_active_since(self):
        s = lambda_tasks.schedule_store.Schedule(
            "t1", "cron(0 9 * * ? *)", "America/Los_Angeles", enabled=True,
            created=datetime.datetime(2026, 11, 20, 18, 0, tzinfo=datetime.timezone.utc),
            modified=datetime.datetime(2026, 11, 25, 18, 0, tzinfo=datetime.timezone.utc))
        self.addCleanup(setattr, lambda_tasks, "TZ_NAME", lambda_tasks.TZ_NAME)
        lambda_tasks.TZ_NAME = "America/Los_Angeles"
        d = lambda_tasks.as_dict(s, {"id": "t1", "prompt": "p"})
        self.assertEqual(d["active_since"], "2026-11-25T10:00:00-08:00", "the Confirm tap")
        self.assertIsNone(lambda_tasks.as_dict(dataclasses.replace(s, enabled=False), {"id": "t1"})["active_since"])


class ExpectedTest(unittest.TestCase):
    def exp(self, schedule, listed=True, **info):
        return task_report.expected(dict({"schedule": schedule, "state": "active"}, **info), START, END, LA, listed)[1]

    def test_until_and_created_mid_week(self):
        self.assertEqual(self.exp("cron(0 9 * * ? *)"), 7)
        self.assertEqual(self.exp("cron(0 9 * * ? *)", until="2026-11-25"), 3, "Mon, Tue, Wed")
        self.assertEqual(self.exp("cron(0 9 * * ? *)", active_since="2026-11-25T10:00:00-08:00"), 4, "Thu..Sun")
        self.assertEqual(self.exp("cron(0 9 * * ? *)", first_seen="2026-11-27T00:00:00+00:00"), 3,
                         "no Lambda timestamp: from when the host first saw it")
        self.assertEqual(self.exp("cron(0 9 * * ? *)", until="2026-11-20"), 0)
        self.assertEqual(self.exp("rate(1 day)"), 7)
        self.assertEqual(self.exp("rate(12 hours)", active_since="2026-11-29T00:00:00-08:00"), 2)

    def test_pending_cancelled_and_one_time(self):
        self.assertEqual(self.exp("cron(0 9 * * ? *)", state="pending"), 0)
        self.assertEqual(self.exp("at(2026-11-25T10:00:00)", listed=False, last_seen="2026-11-24T00:00:00+00:00"), 1,
                         "one-time tasks are deleted after they fire: still expected")
        self.assertEqual(self.exp("cron(0 9 * * ? *)", listed=False, last_seen="2026-11-25T20:00:00+00:00"), 3,
                         "cancelled Wed noon: Mon..Wed")


class ReportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        for k, v in {"STATE_DIR": self.dir, "ALERTS": self.dir / "a.json", "REGISTRY": self.dir / "r.json"}.items():
            self.addCleanup(setattr, task_alerts, k, getattr(task_alerts, k))
            setattr(task_alerts, k, v)
        self.traces = self.dir / "traces"
        self.addCleanup(os.environ.__setitem__, "RA_TRACES", os.environ["RA_TRACES"])
        os.environ["RA_TRACES"] = str(self.traces)
        self.listed = []
        self.addCleanup(setattr, task_report, "ci_metrics", task_report.ci_metrics)
        task_report.ci_metrics = lambda *_: {"counts": [], "failing": [], "slowest": []}
        self.addCleanup(setattr, task_report, "owner_tz", task_report.owner_tz)
        task_report.owner_tz = lambda: ("America/Los_Angeles", LA)  # no SSM

    def run_(self, task_id, when, outcome="ok", reason=None, fallback=None, trace_id=None):
        trace_id = trace_id or tracing.new_trace_id()
        events = [(when, outcome, reason, False)] if fallback is None else \
            [(when, "limited", None, False), (when + timedelta(minutes=2), fallback, reason, True)]
        for t, out, why, fb in events:
            e = tracing.turn_event(trace_id, "scheduled", "claude", out, task_id=task_id, reason=why, fallback=fb, t=t)
            d = self.traces / "turns"
            d.mkdir(parents=True, exist_ok=True)
            with open(d / f"{t:%Y-%m-%d}.jsonl", "a") as f:
                f.write(json.dumps(e) + "\n")
        return trace_id

    def task(self, tid, schedule, **kw):
        self.listed.append(dict({"id": tid, "kind": "task", "state": "active", "schedule": schedule,
                                 "timezone": "America/Los_Angeles", "summary": f"Task {tid}", "agent": "auto",
                                 "account": "main", "active_since": "2026-11-01T00:00:00-07:00"}, **kw))

    def report(self, listed=True):
        out = []
        self.addCleanup(setattr, task_alerts, "send_email", task_alerts.send_email)
        self.addCleanup(setattr, task_alerts, "list_tasks", task_alerts.list_tasks)
        task_alerts.send_email = lambda s, b, **kw: out.append((s, b, kw))

        def lister():
            if not listed:
                raise RuntimeError("lambda down")
            return self.listed
        task_alerts.list_tasks = lister
        self.assertEqual(task_report.main(["--now", NOW.isoformat()]), 0)
        self.assertEqual(len(out), 1)
        subject, body, options = out[0]
        self.assertTrue(options["html"])
        self.assertTrue(tracing.valid_trace_id(options["trace_id"]))
        self.assertIn("<strong>Runs</strong> → 0 (GitHub 0, host 0)", body)
        return subject, html.unescape(body.split("</div>", 1)[0].removeprefix("<div>").replace("<br>", ""))

    def test_quota_blocked_timer_notifies_owner_without_a_turn(self):
        reason = "20 emails per 24 hours already. Next slot after Mon Nov 30 11:00 PST."
        notices = mock.Mock()
        notices.send_text.return_value.ids = [42]
        with (mock.patch.object(task_alerts, "list_tasks", return_value=[]),
              mock.patch.object(task_alerts, "send_email", side_effect=task_alerts.EmailQuotaReached(reason)) as mail,
              mock.patch.object(owner_notice, "worker_channel", return_value=(notices, "42")),
              mock.patch.object(tracing, "write_action") as action,
              mock.patch.object(tracing, "write_turn") as turn):
            self.assertEqual(task_report.main(["--no-wait"]), 0)
        notices.send_text.assert_called_once()
        destination, body = notices.send_text.call_args.args
        self.assertEqual(destination, owner_notice.Private(None))
        self.assertIn(reason, body)
        self.assertNotIn("Scheduled tasks weekly:", body)
        trace_id = mail.call_args.kwargs["trace_id"]
        self.assertEqual(notices.send_text.call_args.kwargs["trace_id"], trace_id)
        action.assert_called_once_with("task_report", "owner_notice.task_report_email", "ok", None, trace_id)
        turn.assert_not_called()

    def test_week_window(self):
        for now in (NOW, at(30, 0, 1), datetime.datetime(2026, 12, 1, 15, tzinfo=LA), at(29, 23)):
            want = (START, END) if now >= END else (START - timedelta(days=7), START)
            self.assertEqual(task_report.week_window(now, LA), want, now)

    def test_ok_failed_missing(self):
        self.task("t1", "cron(0 9 * * ? *)")       # 6 ok, 1 failed
        self.task("t2", "cron(30 7 ? * MON-FRI *)")  # Thu missing; Fri ran late via a stopped host
        self.task("t3", "cron(0 8 ? * MON *)")       # ok via fallback
        for d in range(23, 30):
            self.run_("t1", at(d, 9, 0, ) + timedelta(seconds=20),
                      *(("error", "timeout") if d == 26 else ("ok",)))
        for d in (23, 24, 25):
            self.run_("t2", at(d, 7, 31))
        self.run_("t2", at(27, 10, 45))  # Friday's run, late (the host was busy or starting)
        self.task("t4", "cron(30 23 ? * SUN *)")
        self.run_("t4", at(30, 0, 5))  # Sunday night's run, done after midnight: still last week's
        self.run_("t3", at(23, 8, 1), reason=None, fallback="ok")
        subject, body = self.report()
        self.assertEqual(subject, "[remote-agent] Scheduled tasks weekly: ⚠️ 2 issues")
        blocks = body.split("\n\n")
        self.assertTrue(blocks[0].startswith("Week: Mon 2026-11-23 – Sun 2026-11-29 (America/Los_Angeles)"))
        t1, t2, t3 = blocks[1], blocks[2], blocks[3]
        self.assertTrue(t1.startswith("⚠️ t1 · Task t1"), "issues first")
        self.assertIn("expected 7 · ok 6 · failed 1 · missing 0", t1)
        self.assertIn("- Thu 2026-11-26 09:00 PST: failed: timeout", t1)
        self.assertIn("Schedule: cron(0 9 * * ? *) (every day at 09:00, America/Los_Angeles)", t1)
        self.assertIn("Profile: default", t1)
        self.assertIn("expected 5 · ok 4 · failed 0 · missing 1", t2)
        self.assertIn("- Thu 2026-11-26 07:30 PST: missing: no run recorded", t2)
        self.assertTrue(t3.startswith("✅ t3"), t3)
        self.assertIn("expected 1 · ok 1 · failed 0 · missing 0", t3)
        self.assertIn("expected 1 · ok 1 · failed 0 · missing 0", blocks[4])

    def test_all_ok_one_time_and_alert_records(self):
        self.task("t1", "cron(0 9 ? * SAT *)")
        self.run_("t1", at(28, 9, 0))
        task_alerts.remember([{"id": "fab12", "kind": "followup", "schedule": "at(2026-11-24T15:00:00)",
                               "summary": "Follow-up: hotel"}], at(22, 9))
        self.run_("fab12", at(24, 15))
        subject, body = self.report()
        self.assertEqual(subject, "[remote-agent] Scheduled tasks weekly: all OK")
        self.assertIn("✅ fab12 · Follow-up: hotel", body)
        self.assertIn("Tasks: 2 · issues: 0", body)

        # A run that never started an agent (no trace) is a failure from task_alerts' record.
        task_alerts.record({"ts": task_alerts.stamp(at(25, 9, 0)), "task_id": "t2", "kind": "task",
                            "reason": "agent gemini isn't available here", "trace_id": None}, "suppressed", at(25, 9))
        self.task("t2", "cron(0 9 ? * WED *)", agent="gemini")
        subject, body = self.report()
        self.assertEqual(subject, "[remote-agent] Scheduled tasks weekly: ⚠️ 1 issue")
        self.assertIn("expected 1 · ok 0 · failed 1 · missing 0", body)
        self.assertIn("failed: agent gemini isn't available here", body)
        self.assertIn("- 1 failure email suppressed (rate limit)", body)

    def test_unlisted_one_time_task_missing_and_list_failure(self):
        task_alerts.remember([{"id": "t9", "kind": "task", "schedule": "at(2026-11-27T12:00:00)", "summary": "Once"}],
                             at(20, 9))
        subject, body = self.report()
        self.assertIn("1 issue", subject)
        self.assertIn("missing: no run recorded (not listed any more: cancelled?)", body)
        subject, body = self.report(listed=False)
        self.assertIn("Note: agent-tasks list failed (lambda down)", body)

    def test_task_profile_is_reported_from_list_and_registry(self):
        self.task("t1", "cron(0 9 ? * SAT *)", profile="deepseek-pro")
        task_alerts.remember(self.listed, at(24, 9))
        self.run_("t1", at(28, 9))
        for listed in (True, False):
            _, body = self.report(listed=listed)
            self.assertIn("Profile: deepseek-pro\n", body)

    def test_settle_waits_for_uptime(self):
        up = self.dir / "uptime"
        slept = []
        up.write_text("100.5 200.0\n")
        task_report.settle(600, up, slept.append)
        self.assertEqual(slept, [499.5])
        up.write_text("9000 1\n")
        task_report.settle(600, up, slept.append)
        self.assertEqual(len(slept), 1)

    def test_dry_run_prints(self):
        self.addCleanup(setattr, task_alerts, "list_tasks", task_alerts.list_tasks)
        task_alerts.list_tasks = lambda: []
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            task_report.main(["--dry-run", "--now", NOW.isoformat()])
        self.assertIn("Subject: [remote-agent] Scheduled tasks weekly: all OK", out.getvalue())
        self.assertIn("No scheduled task was due or ran last week.", out.getvalue())


class TimerUnitTest(unittest.TestCase):
    def test_timer_and_agentctl_install(self):
        timer = (support.ROOT / "host/systemd/remote-agent-task-report.timer").read_text()
        self.assertIn("OnCalendar=Mon *-*-* 08:00:00 @OWNER_TIMEZONE@", timer)
        self.assertIn("Persistent=true", timer)
        service = (support.ROOT / "host/systemd/remote-agent-task-report.service").read_text()
        self.assertIn("User=@AGENT_USER@", service)
        self.assertIn("lib/tracing/task_report.py", service)
        agentctl = (support.ROOT / "host/bin/agentctl").read_text()
        self.assertIn("systemctl enable remote-agent-task-report.timer", agentctl)


if __name__ == "__main__":
    unittest.main()
