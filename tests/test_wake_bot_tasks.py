"""Offline tests for the wake bot's scheduled tasks (terraform/modules/wake-bot/src/tasks.py)
and the command tables of the Lambda (handler.COMMANDS) and the bridge (telegram_bridge.COMMANDS):
fake EventBridge Scheduler, SQS and Telegram. No network, no AWS.
"""

import json
import os
import pathlib
import re
import sys
import types
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

# No __pycache__ inside src/ or host/: Terraform zips those directories.
sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "terraform/modules/wake-bot/src"))
sys.path.insert(0, str(ROOT / "host/lib"))
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda *a, **k: None))
import handler as h  # noqa: E402
import tasks  # noqa: E402
import telegram_bridge as tb  # noqa: E402

LA = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 11, 24, 18, 28, tzinfo=LA)  # a Tuesday evening


class NotFound(Exception):
    pass


class Invalid(Exception):
    pass


class FakeScheduler:
    exceptions = types.SimpleNamespace(ResourceNotFoundException=NotFound, ValidationException=Invalid)

    def __init__(self):
        self.schedules = {}

    def create_schedule(self, **kw):
        self.schedules[kw["Name"]] = kw

    def get_schedule(self, Name, GroupName):
        if Name not in self.schedules:
            raise NotFound(Name)
        return self.schedules[Name]

    def get_paginator(self, name):
        sched = self
        return types.SimpleNamespace(paginate=lambda GroupName: [
            {"Schedules": [{"Name": n} for n in sched.schedules]}])


class TasksTest(unittest.TestCase):
    def setUp(self):
        self.sched = FakeScheduler()
        self.sent = []
        patches = [(tasks, "sched", self.sched), (tasks, "TZ_NAME", "America/Los_Angeles"),
                   (tasks, "now_local", lambda: NOW),
                   (h, "telegram_api", lambda method, **kw: self.sent.append((method, kw)) or {"ok": True})]
        for mod, k, v in patches:
            self.addCleanup(setattr, mod, k, getattr(mod, k))
            setattr(mod, k, v)

    # --- local times, no UTC ---

    def test_at_value_is_local_time(self):
        self.assertEqual(tasks.at_expression("2026-11-24 20:30"), "at(2026-11-24T20:30:00)")
        self.assertEqual(tasks.at_expression(" 2026-11-24T8:05 "), "at(2026-11-24T08:05:00)")
        self.assertEqual(tasks.at_expression("2026-11-24 20:30:00"), "at(2026-11-24T20:30:00)")
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD HH:MM"):
            tasks.at_expression("tonight 8:30pm")

    def test_utc_and_offsets_are_rejected(self):
        for v in ("2026-11-25T04:30:00Z", "2026-11-25 04:30Z", "2026-11-24 20:30-08:00", "2026-11-24 20:30 +0000",
                  "2026-11-25T04:30 UTC"):
            with self.assertRaisesRegex(ValueError, "local America/Los_Angeles, not UTC"):
                tasks.at_expression(v)
        for expr in ("at(2026-11-26T04:30:00Z)", "at(2026-11-26T04:30:00+00:00)", "at(2026-11-26T04:30:00-0800)"):
            with self.assertRaisesRegex(ValueError, "not UTC"):
                tasks.validate_expression(expr)
        tasks.validate_expression("at(2026-11-26T04:30:00)")  # still fine (compatibility)

    # --- next run ---

    def test_next_run_text(self):
        cases = {
            "at(2026-11-24T20:30:00)": "Tue Nov 24 20:30 PST (in 2h 2m)",
            "at(2026-11-26T04:30:00)": "Thu Nov 26 04:30 PST (in 1d 10h)",
            "cron(30 18 * * ? *)": "Tue Nov 24 18:30 PST (in 2m)",
            "cron(0 9 ? * MON-FRI *)": "Wed Nov 25 09:00 PST (in 14h 32m)",
            "cron(0 9 ? * SAT,SUN *)": "Sat Nov 28 09:00 PST (in 3d 14h)",
            "cron(0 9 1 * ? *)": "Tue Dec 1 09:00 PST (in 6d 14h)",
            "cron(0 */6 * * ? *)": "Wed Nov 25 00:00 PST (in 5h 32m)",
            "cron(15 10 ? * 2 *)": "Mon Nov 30 10:15 PST (in 5d 15h)",  # AWS: 2 = Monday
            "cron(0 12 25 DEC ? 2026)": "Fri Dec 25 12:00 PST (in 30d 17h)",
        }
        for expr, want in cases.items():
            self.assertEqual(tasks.next_run_text(expr), want, expr)
        self.assertEqual(tasks.next_run_text("rate(6 hours)"), "6 hours after it's switched on, then every 6 hours")
        self.assertIsNone(tasks.next_run_text("cron(0 9 L * ? *)"))  # unusual syntax: just not shown

    def test_next_run_respects_until(self):
        end = tasks.end_of_day_utc("2026-11-24")  # until today, after today's 09:00 has passed
        self.assertEqual(tasks.next_run_text("cron(0 9 ? * MON-FRI *)", end=end),
                         "none: the next time (Wed Nov 25 09:00 PST) is after the until date 2026-11-24")
        end = tasks.end_of_day_utc("2026-11-30")
        self.assertEqual(tasks.next_run_text("cron(0 9 ? * MON-FRI *)", end=end), "Wed Nov 25 09:00 PST (in 14h 32m)")
        reply = tasks.handle_command("every", "/every weekday 09:00 until 2026-11-24: x", 7, "42")
        self.assertIn("Next run: none:", reply)
        out = self.create(schedule="cron(0 9 1 * ? *)", summary="Monthly", until="2026-11-30")
        self.assertTrue(out["next_run"].startswith("none: the next time (Tue Dec 1 09:00 PST)"), out)

    def test_relative_time_across_dst(self):
        now = datetime(2026, 10, 31, 12, 0, tzinfo=LA)  # PDT; DST ends Sun Nov 1 at 02:00
        self.assertEqual(tasks.next_run_text("at(2026-11-01T12:00:00)", now), "Sun Nov 1 12:00 PST (in 1d 1h)")

    def test_mismatch_warning(self):
        warn = tasks.mismatch_warning
        # The 2026-11-24 bug: "8:30pm PT" converted to UTC, so it would have run Thursday morning.
        w = warn("Today 20:30 PT", "at(2026-11-26T04:30:00)")
        self.assertIn('says "today"', w)
        self.assertIn("Thu Nov 26 04:30 PST", w)
        self.assertTrue(w.startswith("⚠️"))
        self.assertIsNone(warn("Today 20:30 PT", "at(2026-11-24T20:30:00)"))
        self.assertIsNone(warn("Tonight 20:30", "at(2026-11-24T20:30:00)"))
        self.assertIn('"tonight"', warn("tonight at 8:30pm", "at(2026-11-25T20:30:00)"))
        self.assertIsNone(warn("Tomorrow 09:00", "at(2026-11-25T09:00:00)"))
        self.assertIn('"tomorrow"', warn("Tomorrow 09:00", "at(2026-11-24T21:00:00)"))
        self.assertIsNone(warn("Weekdays 09:00", "at(2026-11-30T09:00:00)"))
        self.assertIsNone(warn("Today", "cron(0 9 ? * MON-FRI *)"))  # recurring: not checked

    # --- agent-tasks create (host request) ---

    def create(self, **req):
        return tasks.handle_request({"action": "create", "chat_id": "7", "user_id": "42",
                                     "prompt": "Remind the owner to call mom", **req})

    def test_create_with_at_shows_next_run_and_defaults_to_auto(self):
        out = self.create(at="2026-11-24 20:30", summary="Today 20:30")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["next_run"], "Tue Nov 24 20:30 PST (in 2h 2m)")
        self.assertEqual((out["schedule"], out["agent"]), ("at(2026-11-24T20:30:00)", "auto"))
        self.assertNotIn("warning", out)
        s = self.sched.schedules[out["id"]]
        self.assertEqual((s["State"], s["ScheduleExpressionTimezone"]), ("DISABLED", "America/Los_Angeles"))
        self.assertEqual(json.loads(s["Target"]["Input"])["scheduled_task"]["agent"], "auto")
        method, msg = self.sent[-1]
        self.assertEqual(method, "sendMessage")
        lines = msg["text"].split("\n")
        self.assertEqual(lines[:3], ["⏰ New task (needs your OK)", "", "Next run: Tue Nov 24 20:30 PST (in 2h 2m)"])
        self.assertIn("default agent when it runs", msg["text"])
        self.assertEqual(msg["text"].count("Next run:"), 1)

    def test_create_flags_summary_time_mismatch(self):
        out = self.create(schedule="at(2026-11-26T04:30:00)", summary="Today 20:30 PT")
        self.assertTrue(out["ok"], out)
        self.assertIn("don't match", out["warning"])
        text = self.sent[-1][1]["text"]
        self.assertIn("Next run: Thu Nov 26 04:30 PST (in 1d 10h)\n⚠️ The summary says \"today\"", text)

    def test_create_keeps_an_explicit_agent(self):
        out = self.create(at="2026-11-30 09:00", summary="Mon 09:00", agent="codex")
        self.assertEqual(out["agent"], "codex")

    def test_create_rejects_utc(self):
        for req in ({"at": "2026-11-25T04:30:00Z"}, {"schedule": "at(2026-11-25T04:30:00Z)"}):
            out = self.create(summary="Today 20:30", **req)
            self.assertFalse(out["ok"])
            self.assertIn("Times are local America/Los_Angeles, not UTC", out["error"])
        self.assertEqual(self.sched.schedules, {})
        self.assertEqual(self.sent, [])

    def test_list_shows_next_run(self):
        self.create(schedule="cron(0 9 ? * MON-FRI *)", summary="Weekdays 09:00")
        out = tasks.handle_request({"action": "list"})
        self.assertEqual(out["tasks"][0]["next_run"], "Wed Nov 25 09:00 PST (in 14h 32m)")
        self.assertIn("Next run: Wed Nov 25 09:00 PST", tasks.describe(out["tasks"][0]))

    def test_old_tasks_keep_their_agent(self):
        d = tasks.as_dict({"State": "ENABLED", "ScheduleExpression": "cron(0 9 ? * MON-FRI *)"},
                          {"id": "t1", "summary": "x", "prompt": "p", "agent": "claude"})
        self.assertEqual(d["agent"], "claude")

    # --- /at and /every ---

    def test_strict_commands_create_auto_tasks(self):
        reply = tasks.handle_command("at", "/at tomorrow 18:00: check CI", 7, "42")
        self.assertIn("Next run: Wed Nov 25 18:00 PST (in 23h 32m)", reply)
        self.assertNotIn("runs with", reply)
        reply = tasks.handle_command("every", "/every weekday 09:00: summarize", 7, "42")
        self.assertIn("Next run: Wed Nov 25 09:00 PST", reply)
        for s in self.sched.schedules.values():
            self.assertEqual(json.loads(s["Target"]["Input"])["scheduled_task"]["agent"], "auto")
            self.assertEqual(s["State"], "ENABLED")


def help_commands():
    return set(re.findall(r"(?:^|\s|\()/([a-z]+)", h.HELP))


class CommandTableTest(unittest.TestCase):
    """Every command is handled somewhere; none waits in the queue only to hear "Unknown command"."""

    def setUp(self):
        self.queued = []
        state = {"Name": "running"}
        self.state = state
        patches = [(h, "CHAT_QUEUE_URL", "https://sqs/q"), (h, "ALLOWED_USER_IDS", {"42"}),
                   (h, "secret", lambda name: "s3cret"),
                   (h, "sqs", types.SimpleNamespace(
                       send_message=lambda QueueUrl, MessageBody: self.queued.append(json.loads(MessageBody)))),
                   (h, "instance", lambda: {"State": state, "LaunchTime": datetime.now(LA)})]
        for mod, k, v in patches:
            self.addCleanup(setattr, mod, k, getattr(mod, k))
            setattr(mod, k, v)

    def send(self, text):
        event = {"body": json.dumps({"message": {"message_id": 1, "chat": {"id": 7}, "from": {"id": 42},
                                                 "text": text}})}
        r = h.handle_telegram(event, {"x-telegram-bot-api-secret-token": "s3cret"})
        return json.loads(r["body"]).get("text") if r["body"].startswith("{") else None

    def test_every_help_command_is_routed(self):
        cmds = help_commands()
        self.assertGreaterEqual(cmds, {"new", "agent", "jobs", "job", "stopjob", "tasks", "cancel", "at", "every",
                                       "wake", "status", "host", "usage", "sleep", "deploy", "bill"})
        for c in cmds:
            self.assertIn(c, h.COMMANDS, f"/{c} is in HELP but not in the Lambda's COMMANDS")

    def test_lambda_and_bridge_tables_agree(self):
        to_bridge = {c for c, (where, _) in h.COMMANDS.items() if where in (h.BRIDGE, h.BRIDGE_IF_UP)}
        self.assertEqual(to_bridge, set(tb.COMMANDS),
                         "commands the Lambda queues must be exactly the ones the bridge answers")
        for c, (where, run) in h.COMMANDS.items():
            self.assertIn(where, (h.LAMBDA, h.BRIDGE, h.BRIDGE_IF_UP))
            self.assertEqual(callable(run), where == h.LAMBDA, c)
        for c, how in tb.COMMANDS.items():
            self.assertTrue(callable(getattr(tb.Bridge, f"cmd_{how}", None)), c)

    def test_unknown_command_answered_by_the_lambda(self):
        self.assertEqual(self.send("/frobnicate"), h.UNKNOWN)
        self.assertEqual(self.send("/hostname"), h.UNKNOWN)
        self.assertEqual(self.queued, [])

    def test_routing(self):
        self.assertEqual(self.send("/help"), h.HELP)
        self.assertEqual(self.send("/start"), h.HELP)
        self.assertIn("is running", self.send("/status"))
        for text in ("hello there", "/new codex hi", "/agent", "/jobs", "/host", "/Usage@my_bot"):
            self.send(text)
        self.assertEqual([q["text"] for q in self.queued],
                         ["hello there", "/new codex hi", "/agent", "/jobs", "/host", "/Usage@my_bot"])
        self.queued.clear()
        self.state["Name"] = "stopped"
        self.assertIn("/wake to start it", self.send("/host"))
        self.assertEqual(self.queued, [], "/host doesn't queue or wake a stopped host")


if __name__ == "__main__":
    unittest.main()
