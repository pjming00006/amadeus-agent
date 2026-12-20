"""Scheduled-task failure emails (host/lib/task_alerts.py) from the bridge's run_task: every failure kind
sends one email with all fields, the Telegram notice goes out even when email fails, and the rate limits.
No AWS, no sudo: agent-tasks list and ra-email are fakes.
"""

import datetime
import pathlib
import subprocess
import tempfile
import threading
import types
import unittest
from unittest import mock

import support
from support import FakeTelegram, notice_sender

support.stub_boto3()
from chat import chat_delivery, chat_titles, telegram_notices  # noqa: E402
import task_alerts  # noqa: E402
from chat import turn_core as tb  # noqa: E402

USER = "42"
LABELS = ["Task", "Summary", "Kind", "Schedule", "Scheduled for", "Started", "Profile", "Fallback",
          "Reason", "Next run", "Trace ID", "Host"]
LISTED = [{"id": "t1", "kind": "task", "state": "active", "schedule": "cron(0 9 * * ? *)",
           "timezone": "America/Los_Angeles", "until": None, "summary": "Daily digest", "agent": "auto",
           "account": "main", "prompt": "SECRET PROMPT", "active_since": "2026-11-01T10:00:00-07:00"}]


class AlertTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = pathlib.Path(tmp.name)
        self.emails, self.limited, self.errors = [], set(), {}  # errors: agent -> (reason, text)
        self.listed = LISTED
        patches = [
            (tb, "STATE_FILE", d / "chats.json"), (tb, "chat_agents", lambda: ["claude", "codex"]),
            (tb, "default_agent", lambda: "claude"), (tb, "fallback_agents", lambda: ["codex"]),
            (tb.accounts, "logged_in", lambda *a, **k: True), (tb, "run_agent", self.fake_agent),
            (tb, "TIMEZONE", "America/Los_Angeles"),
            (task_alerts, "RUN_ASYNC", False), (task_alerts, "STATE_DIR", d),
            (task_alerts, "ALERTS", d / "task-alerts.json"), (task_alerts, "REGISTRY", d / "tasks-seen.json"),
            (task_alerts, "send_email", lambda s, b, **kw: self.emails.append((s, b))),
            (task_alerts, "list_tasks", lambda: self.listed),
            (chat_delivery, "claim_report", lambda chat: True),
            (chat_titles, "migrations", lambda: {}),
            (chat_titles, "cached_title", lambda chat: None),
            (chat_delivery, "report", lambda what, chat, reason, sent_to=None, **kw: self.reports.append((what, chat, reason))),
        ]
        support.write_routes({}, chain=["claude-main", "codex-main"])
        self.addCleanup(support.write_routes, {})
        self.reports = []
        for mod, k, v in patches:
            self.addCleanup(setattr, mod, k, getattr(mod, k))
            setattr(mod, k, v)
        self.tg = FakeTelegram(ids=True)

    def fake_agent(self, agent, session, text, chat_id=None, user_id=None, turn=None, account=None, trace=None,
                   task_kind=None, **route):
        """Like run_agent: fills in the caller's trace (trace_id, outcome, reason, error)."""
        trace.setdefault("trace_id", "t_00000000000000aa")
        if agent in self.limited:
            trace.update(outcome="limited", reason=None, error=None)
            return "s", f"{agent} error: limit", {"resets": "9pm", "safe_retry": "quota"}
        if agent in self.errors:
            reason, err = self.errors[agent]
            trace.update(outcome="error", reason=reason, error=err)
            return None, err, None
        trace.update(outcome="ok", reason=None, error=None)
        return "s", "NO_UPDATE" if text == "quiet" else "all good", None

    def task(self, text="run it", chat_id=1, state=None, notices=None, **task):
        task = dict({"id": "t1", "summary": "Daily digest"}, **task)
        tb.handle(notices or notice_sender(self.tg), {USER}, {} if state is None else state,
                  {"chat_id": chat_id, "user_id": USER, "text": text, "task": task})

    def body(self, i=-1):
        subject, body = self.emails[i]
        fields = dict(line.split(": ", 1) for line in body.strip().splitlines())
        return subject, fields

    def assert_one_email(self, reason_part):
        self.assertEqual(len(self.emails), 1, self.emails)
        subject, fields = self.body()
        self.assertEqual(subject, "[remote-agent] ❌ Task t1 failed: Daily digest")
        self.assertEqual(list(fields), LABELS)
        self.assertIn(reason_part, fields["Reason"])
        self.assertNotIn("SECRET PROMPT", self.emails[0][1])
        self.assertNotIn("run it", self.emails[0][1])
        return fields

    # --- each failure kind: one email, all fields ---

    def test_agent_not_available(self):
        support.write_routes({"task": {"ref": "gemini", "mode": "none"}})
        self.task(profile_id="gemini")
        self.assertTrue(self.tg.texts()[-1].startswith("⏰ t1 · Daily digest\n❌ Not run\nReason: Fallback is disabled."))
        f = self.assert_one_email("gemini · profile isn't available")
        self.assertRegex(f["Trace ID"], r"^t_[0-9a-f]{16}$")
        self.assertEqual(f["Profile"], "gemini")
        self.assertEqual(f["Kind"], "task")
        self.assertEqual(f["Schedule"], "cron(0 9 * * ? *) (every day at 09:00, America/Los_Angeles)")
        self.assertRegex(f["Scheduled for"], r"^\w{3} \d{4}-\d{2}-\d{2} 09:00 P[SD]T$")
        self.assertRegex(f["Next run"], r"09:00 P[SD]T$")
        self.assertTrue(f["Host"].startswith("remote-agent ("))

    def test_usage_limit_without_fallback(self):
        self.limited = {"claude"}
        support.write_routes({})
        self.task()
        self.assertIn("❌ Not run", self.tg.texts()[-1])
        f = self.assert_one_email("claude-main hit its usage limit (resets 9pm)")
        self.assertEqual(f["Fallback"], "not tried (Global chain exhausted.)")
        self.assertRegex(f["Trace ID"], r"^t_[0-9a-f]{16}$")
        self.assertEqual(f["Profile"], "default")

    def test_fallback_limited_too(self):
        self.limited = {"claude", "codex"}
        self.task()
        self.assertIn("codex-main hit its usage limit (resets 9pm)", self.tg.texts()[-1])
        f = self.assert_one_email("codex-main hit its usage limit")
        self.assertEqual(f["Fallback"], "tried codex-main: limited")

    def test_start_failure_timeout_and_provider_error(self):
        for reason, err in (("start_failed", "claude couldn't start: [Errno 2] no such file"),
                            ("timeout", "claude took longer than 30 min and was stopped."),
                            ("provider_error", "claude error: Not logged in · Please run /login\nmore")):
            with self.subTest(reason=reason):
                self.emails.clear()
                task_alerts.ALERTS.unlink(missing_ok=True)
                self.errors = {"claude": (reason, err)}
                self.task()
                self.assertTrue(self.tg.texts()[-1].endswith(err), "the error reply still goes to Telegram")
                f = self.assert_one_email(f"{reason}: {err.splitlines()[0]}")
                self.assertNotIn("more", f["Reason"], "only the first line")
                self.assertEqual(f["Fallback"], "not tried (no replay-safe refusal)")

    def test_fallback_error_is_emailed(self):
        self.limited, self.errors = {"claude"}, {"codex": ("provider_error", "codex error: not logged in")}
        self.task()
        f = self.assert_one_email("provider_error: codex error: not logged in")
        self.assertEqual(f["Fallback"], "tried codex-main: error")

    def test_gateway_fallback_error_omits_the_compatibility_account(self):
        tb.chat_agents = lambda: ["claude", "deepseek"]
        support.write_routes({}, chain=["claude-alt", "deepseek-flash"])
        self.limited = {"claude"}
        self.errors = {"deepseek": ("provider_error", "deepseek error: gateway unavailable")}
        self.task(agent="claude", account="alt", account_source="inherited")
        f = self.assert_one_email("provider_error: deepseek error: gateway unavailable")
        self.assertEqual(f["Profile"], "default")
        self.assertEqual(f["Fallback"], "tried deepseek-flash: error")

    # --- the task's chat is gone (lib/chat/chat_delivery.py) ---

    KICKED = "bot was kicked"

    def test_a_gone_chat_sends_the_result_to_the_owner_and_emails(self):
        self.tg.refuse["-1009"] = FakeTelegram.GONE
        state = {}
        self.task(chat_id=-1009, state=state, chat_title="Trips")
        self.assertEqual([m["chat_id"] for m in self.tg.sent], [-1009, USER])
        text = self.tg.sent[-1]["text"]
        self.assertTrue(text.startswith('**⏰ t1 · Daily digest**\n↪️ Sent here: task t1 chat "Trips" is not usable '
                                        r"\(bot removed\); Ask the agent to move the task to the group\."
                                        "\nRan on claude\\-main\\.\n\nall good"), text)
        self.assertEqual(self.reports, [(("task", "t1"), "-1009", self.KICKED)], "the Lambda records it")
        self.assertIn(str(self.tg.sent[-1]["ids"][0]), state[USER]["msgs"], "the owner replies to it to go on")
        self.assertNotIn("-1009", state)
        self.assertEqual(len(self.emails), 1)
        subject, f = self.body()
        self.assertEqual(subject, "[remote-agent] ⚠️ Task t1: chat not reachable: Daily digest")
        self.assertEqual(f["Reason"], "its chat isn't reachable")
        self.assertEqual(f["Chat"], f"-1009 isn't reachable: {self.KICKED}")
        self.assertEqual(f["Delivered to"], "your private chat instead")
        self.assertEqual(f["What to do"], "/cancel t1 in Telegram, then create it again from another chat. "
                                          "Until then its results come to your private chat.")
        self.assertEqual(list(f), LABELS[:9] + ["Chat", "Delivered to", "What to do"] + LABELS[9:])

    def fallback_alert(self, text, *answers):
        from chat import telegram_api

        client = telegram_api.Telegram("offline")
        run = task_alerts.Run({"id": "t1"}, "task", "agent", "main", "UTC", owner=USER)
        with mock.patch.object(client, "_request", side_effect=[FakeTelegram.GONE, *answers]) as request, \
                mock.patch.object(chat_delivery, "report") as report:
            sent = chat_delivery.send(notice_sender(client), -1009, text, USER, ("task", "t1"))
            run.chat_gone(sent)
            report.assert_called_once()
            self.assertIsNone(report.call_args.kwargs["sent_to"])
            self.assertEqual([call.args[1]["chat_id"] for call in request.call_args_list], [-1009] + [USER] * len(answers))
        return task_alerts.load(task_alerts.ALERTS)["failures"][-1]["chat"], self.body()[1]

    def test_partial_private_fallback_preserves_confirmed_ids(self):
        chat, fields = self.fallback_alert("x" * 9000, {"ok": True, "result": {"message_id": 71}}, FakeTelegram.GONE)
        self.assertEqual(chat["ids"], [71])
        self.assertFalse(chat["complete"] or chat["unconfirmed"])
        self.assertEqual(fields["Delivery"], "1 part confirmed in your private chat. The rest was not sent.")

    def test_partial_private_fallback_with_a_lost_acknowledgement(self):
        chat, fields = self.fallback_alert("x" * 9000, {"ok": True, "result": {"message_id": 71}}, None)
        self.assertEqual(chat["ids"], [71])
        self.assertTrue(chat["unconfirmed"])
        self.assertEqual(fields["Delivery"], "1 part confirmed in your private chat. The rest was unconfirmed.")

    def test_lost_private_acknowledgement_is_not_reported_as_nowhere(self):
        chat, fields = self.fallback_alert("result", None)
        self.assertTrue(chat["unconfirmed"])
        self.assertEqual(chat["ids"], [])
        self.assertEqual(fields["Delivery"], "Unconfirmed. Check your private chat.")

    def test_migration_without_confirmation_does_not_claim_a_private_fallback(self):
        from chat import telegram_api

        client = telegram_api.Telegram("offline")
        moved = {"ok": False, "error_code": 400, "parameters": {"migrate_to_chat_id": -1007}}
        with mock.patch.object(client, "_request", side_effect=[moved, None]), mock.patch.object(chat_titles, "record_migration"):
            self.task(chat_id=-1009, notices=notice_sender(client))
        _, fields = self.body()
        self.assertEqual(fields["Delivery"], "Unconfirmed. Check the new group (-1007).")
        self.assertNotIn("What to do", fields)

    def test_a_gone_chat_with_no_update_sends_nothing(self):
        self.tg.refuse["-1009"] = FakeTelegram.GONE
        self.task("quiet", chat_id=-1009)
        self.assertEqual((self.tg.sent, self.emails, self.reports), ([], [], []))

    def test_a_migrated_group_gets_it_without_an_email(self):
        self.tg.refuse["-1009"] = {"ok": False, "error_code": 400, "parameters": {"migrate_to_chat_id": -1001234},
                                   "description": "Bad Request: group chat was upgraded to a supergroup chat"}
        state = {}
        self.task(chat_id=-1009, state=state)
        self.assertEqual([m["chat_id"] for m in self.tg.sent], [-1009, "-1001234"])
        self.assertNotIn("↪️", self.tg.sent[-1]["text"], "the same group: no note")
        self.assertEqual(self.reports, [(("task", "t1"), "-1009",
                                         "group upgraded to a supergroup")])
        self.assertEqual(self.emails, [], "the Lambda moves the task to the new id")
        self.assertIn("-1001234", state)

    def test_not_run_in_a_gone_chat_reaches_the_owner_in_one_email(self):
        self.tg.refuse["-1009"] = FakeTelegram.GONE
        support.write_routes({"task": {"ref": "gemini", "mode": "none"}})
        self.task(chat_id=-1009, profile_id="gemini")
        self.assertEqual(self.tg.sent[-1]["chat_id"], USER)
        self.assertTrue(self.tg.texts()[-1].startswith("⏰ t1 · Daily digest\n↪️ Sent here: task t1 chat is not usable "
                         "(bot removed); Ask the agent to move the task to the group.\n"
                         "❌ Not run\nReason: Fallback is disabled."), self.tg.texts()[-1])
        self.assertEqual(len(self.emails), 1)
        subject, f = self.body()
        self.assertEqual(subject, "[remote-agent] ❌ Task t1 failed: Daily digest")
        self.assertIn("gemini · profile isn't available", f["Reason"])
        self.assertIn("What to do", f)

    def test_a_chat_the_owner_cannot_be_reached_in_either(self):
        self.tg.refuse.update({"-1009": FakeTelegram.GONE, USER: {"ok": False, "error_code": 403,
                                                                  "description": "Forbidden: bot was blocked by the user"}})
        self.task(chat_id=-1009)
        _, f = self.body()
        self.assertEqual(f["Delivered to"], "nowhere")
        self.assertTrue(self.emails[0][0].startswith("[remote-agent] ❌ Task t1: chat not reachable"))

    def test_other_refusals_are_not_a_gone_chat(self):
        self.tg.refuse["-1009"] = {"ok": False, "error_code": 400, "description": "Bad Request: message is too long"}
        self.task(chat_id=-1009)
        self.assertEqual(([m["chat_id"] for m in self.tg.sent], self.reports, self.emails), ([-1009], [], []))

    def test_success_and_no_update_send_no_email(self):
        self.task()
        self.task("quiet")
        self.limited = {"claude"}
        self.task()  # the fallback answered
        self.assertEqual(self.emails, [])
        self.assertEqual(task_alerts.load(task_alerts.ALERTS), {})

    def test_followup_kind_and_unlisted_schedule(self):
        self.listed = []  # follow-ups that fired aren't listed any more
        self.errors = {"claude": ("timeout", "claude took longer than 30 min and was stopped.")}
        tb.run_task(notice_sender(self.tg), ["claude"], {"chat_id": 1, "user_id": USER, "text": "x"},
                    {"id": "fab12", "summary": "Follow-up: hotel " + "x" * 300, "kind": "followup"},
                    queued=1764522000000)
        subject, f = self.body()
        self.assertEqual(f["Kind"], "followup")
        self.assertTrue(f["Schedule"].startswith("unknown"))
        self.assertIn("(queued by the wake bot)", f["Scheduled for"])
        self.assertLessEqual(len(subject), task_alerts.SUBJECT_CHARS)
        self.assertTrue(subject.endswith("…"), subject)

    # --- email trouble never touches the Telegram notice ---

    def test_email_failure_keeps_the_telegram_notice(self):
        def boom(subject, body, **kw):
            raise RuntimeError("ra-email exit 1")
        task_alerts.send_email = boom
        support.write_routes({"task": {"ref": "gemini", "mode": "none"}})
        self.task(profile_id="gemini")
        self.assertIn("❌ Not run", self.tg.texts()[-1])
        self.assertEqual(task_alerts.load(task_alerts.ALERTS)["failures"][0]["emailed"], True)

    def test_list_failure_still_emails_from_the_registry(self):
        task_alerts.remember(LISTED)
        def broken():
            raise RuntimeError("lambda down")
        task_alerts.list_tasks = broken
        support.write_routes({"task": {"ref": "gemini", "mode": "none"}})
        self.task(profile_id="gemini")
        _, f = self.body()
        self.assertTrue(f["Schedule"].startswith("cron(0 9 * * ? *)"))
        self.assertNotIn("prompt", task_alerts.REGISTRY.read_text(), "the registry keeps no prompts")

    def test_email_runs_after_the_notice_on_its_own_thread(self):
        task_alerts.RUN_ASYNC = True
        started, release = threading.Event(), threading.Event()

        def slow(subject, body, **kw):
            started.set()
            release.wait(5)
            self.emails.append((subject, body))
        task_alerts.send_email = slow
        support.write_routes({"task": {"ref": "gemini", "mode": "none"}})
        self.task(profile_id="gemini")
        self.assertIn("❌ Not run", self.tg.texts()[-1], "the notice didn't wait for the email")
        self.assertTrue(started.wait(5))
        self.assertEqual(self.emails, [])
        release.set()
        for t in threading.enumerate():
            if t.name == "task-alert":
                t.join(5)
        self.assertEqual(len(self.emails), 1)

    # --- rate limits ---

    def test_one_email_per_task_per_hour(self):
        clock = [datetime.datetime(2026, 11, 30, 17, 0, tzinfo=datetime.timezone.utc)]
        self.addCleanup(setattr, task_alerts, "now_utc", task_alerts.now_utc)
        task_alerts.now_utc = lambda: clock[0]
        support.write_routes({"task": {"ref": "gemini", "mode": "none"}})
        self.task(profile_id="gemini")
        clock[0] += datetime.timedelta(minutes=59)
        support.write_routes({"task": {"ref": "gemini", "mode": "none"}})
        self.task(profile_id="gemini")
        self.assertEqual(len(self.emails), 1)
        self.assertEqual([f["emailed"] for f in task_alerts.load(task_alerts.ALERTS)["failures"]], [True, "suppressed"])
        clock[0] += datetime.timedelta(minutes=2)
        support.write_routes({"task": {"ref": "gemini", "mode": "none"}})
        self.task(profile_id="gemini")
        self.assertEqual(len(self.emails), 2)
        self.assertEqual(len(self.tg.texts()), 3, "every failure still gets its Telegram notice")

    def test_at_most_five_a_day(self):
        clock = [datetime.datetime(2026, 11, 30, 0, 0, tzinfo=datetime.timezone.utc)]
        self.addCleanup(setattr, task_alerts, "now_utc", task_alerts.now_utc)
        task_alerts.now_utc = lambda: clock[0]
        support.write_routes({"task": {"ref": "gemini", "mode": "none"}})
        notices = telegram_notices.TelegramNotices(self.tg, {"telegram_user_ids": [USER]})
        with mock.patch.object(task_alerts.tracing, "write_action") as write_action:
            for i in range(7):
                clock[0] += datetime.timedelta(minutes=10)
                self.task(id=f"t{i}", profile_id="gemini", notices=notices)
        self.assertEqual(len(self.emails), task_alerts.MAX_PER_DAY)
        failures = task_alerts.load(task_alerts.ALERTS)["failures"]
        self.assertEqual([f["emailed"] for f in failures], [True] * 5 + ["suppressed"] * 2)
        actions = [call.args for call in write_action.call_args_list
                   if call.args[1] == "owner_notice.task_failure_email"]
        self.assertEqual(actions, [("bridge", "owner_notice.task_failure_email", "ok", None, failures[5]["trace_id"])])
        self.assertEqual([msg["chat_id"] for msg in self.tg.sent if "Task emails paused" in msg["text"]], [USER])
        clock[0] += datetime.timedelta(hours=24)
        self.task(id="t9", agent="gemini")
        self.assertEqual(len(self.emails), 6)


class RunAgentWriteBackTest(unittest.TestCase):
    def test_real_run_agent_reports_start_failure_to_the_caller(self):
        def cant_start(*a, **k):
            raise OSError("no provider.sh")
        self.addCleanup(setattr, tb.accounts, "start_chat", tb.accounts.start_chat)
        tb.accounts.start_chat = cant_start
        trace = {"entry": "scheduled", "task_id": "t1"}
        _, reply, limit = tb.run_agent("claude", None, "x", trace=trace)
        self.assertEqual((trace["outcome"], trace["reason"]), ("error", "start_failed"))
        self.assertEqual(trace["error"], reply)
        self.assertTrue(trace["trace_id"].startswith("t_"))


class SendEmailTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(setattr, task_alerts, "STATE_DIR", task_alerts.STATE_DIR)
        task_alerts.STATE_DIR = pathlib.Path(tmp.name)

    def test_one_plain_sudo_command_with_a_body_file(self):
        calls = []

        def runner(cmd, **kw):
            calls.append((cmd, pathlib.Path(cmd[-1]).read_text(), kw["env"]))
            return types.SimpleNamespace(returncode=0, stderr="")
        tid = "t_0123456789abcdef"
        task_alerts.send_email("[remote-agent] x", "Task: t1\n", runner=runner, trace_id=tid)
        cmd, body, env = calls[0]
        self.assertEqual(env["RA_TRACE_ID"], tid)
        self.assertEqual(cmd[:6], ["sudo", "-n", "/usr/local/bin/ra-email", "--subject", "[remote-agent] x",
                                   "--body-file"])
        self.assertEqual(body, "Task: t1\n")
        self.assertFalse(pathlib.Path(cmd[-1]).exists(), "temp body file removed")

    def test_failure_raises(self):
        with self.assertRaisesRegex(RuntimeError, "ra-email exit 1"):
            task_alerts.send_email("s", "b", runner=lambda cmd, **kw: types.SimpleNamespace(returncode=1,
                                                                                         stderr="limit"))

    def test_list_tasks_parses_agent_tasks_json(self):
        out = '{"ok": true, "timezone": "UTC", "tasks": [{"id": "t1"}, {"x": 1}]}'
        ok = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, out, "")  # noqa: E731
        self.assertEqual(task_alerts.list_tasks(runner=ok), [{"id": "t1"}])
        bad = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, '{"ok": false, "error": "nope"}', "")  # noqa: E731
        with self.assertRaisesRegex(RuntimeError, "nope"):
            task_alerts.list_tasks(runner=bad)


if __name__ == "__main__":
    unittest.main()
