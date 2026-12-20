"""Unattended messages to a chat that's gone (host/lib/chat/chat_delivery.py, telegram_failures.decide): which refusals
count, the Telegram client stops at the first one, the owner's private chat gets it with a note, a migrated group
gets it at its new id, and the Lambda hears about it. Task runs and their email: test_task_alerts.py; decision
turns: test_chat_decisions.py. No network, no AWS.
"""

import io
import json
import types
import tempfile
from pathlib import Path
import unittest
from unittest import mock

from support import notice_sender
import support
from support import FakeTelegram

support.stub_boto3()
from chat import chat_delivery, chat_titles  # noqa: E402
import host_config  # noqa: E402
from tracing import tracing  # noqa: E402
from devjobs import job_failures  # noqa: E402
from chat import telegram_api, telegram_failures  # noqa: E402

OWNER = "42"
MIGRATED = {"ok": False, "error_code": 400, "parameters": {"migrate_to_chat_id": -1001234},
            "description": "Bad Request: group chat was upgraded to a supergroup chat"}


class ChatGoneTest(unittest.TestCase):
    def test_which_refusals_mean_the_chat_is_gone(self):
        gone = [({"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}, None),
                (FakeTelegram.GONE, None),
                ({"ok": False, "error_code": 403, "description": "Forbidden: bot is not a member of the supergroup chat"},
                 None),
                ({"ok": False, "error_code": 400, "description": "Bad Request: not enough rights to send text messages "
                                                                 "to the chat"}, None),
                ({"ok": False, "error_code": 403}, None),
                (MIGRATED, "-1001234")]
        for answer, new in gone:
            with self.subTest(answer=answer):
                status = telegram_failures.decide("create", answer)
                self.assertTrue(status.chat_reason)
                self.assertEqual(status.moved_to, int(new) if new else None)
        for answer in (None, {"ok": True, "result": {"message_id": 1}},
                       {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"},
                       {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 5"}):
            with self.subTest(answer=answer):
                self.assertFalse(telegram_failures.decide("create", answer).chat_reason)

    def test_the_client_stops_at_a_gone_chat_and_reports_it(self):
        tg = telegram_api.Telegram("TOKEN")
        calls = []
        tg.call = lambda method, **params: calls.append(params) or FakeTelegram.GONE
        errors = []
        self.assertEqual(tg.send(-5, "**Hi**\n\n" + "word " * 2000, markdown=True, errors=errors), [])
        self.assertEqual(len(calls), 1, "no plain-text retry, no further parts")
        self.assertEqual(errors, [telegram_failures.decide("create", FakeTelegram.GONE)])

    def test_recovered_format_refusal_leaves_no_terminal_error(self):
        tg = telegram_api.Telegram("TOKEN")
        answers = [{"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"},
                   {"ok": True, "result": {"message_id": 7}}]
        tg.call = lambda method, **params: answers.pop(0)
        errors = []
        self.assertEqual(tg.send(-5, "**Hi**", markdown=True, errors=errors), [7])
        self.assertEqual(errors, [])


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.reports = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(mock.patch.object(chat_delivery, "REPORT_STATE", Path(tmp.name) / "reports.json"))
        self.enterContext(mock.patch.object(chat_titles, "migrations", return_value={}))
        self.enterContext(mock.patch.object(chat_titles, "cached_title", return_value=None))
        patch = mock.patch.object(chat_delivery, "report", lambda *a, **kw: self.reports.append(a + (kw.get("sent_to"),)))
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_reachable_chat_is_left_alone(self):
        tg = FakeTelegram(ids=True)
        sent = chat_delivery.send(notice_sender(tg), -5, "⏰ Title\nText", OWNER, ("task", "t1"))
        self.assertEqual((sent.chat_id, sent.reason, sent.fell_back, len(sent.ids)), ("-5", None, False, 1))
        self.assertEqual(self.reports, [])
        self.assertEqual(tg.texts(), ["⏰ Title\nText"])

    def test_owner_fallback_with_a_note_after_the_title(self):
        tg = FakeTelegram(ids=True, refuse={"-5": FakeTelegram.GONE})
        sent = chat_delivery.send(notice_sender(tg), -5, "🛠 Job ab12cd not investigated\nReason: x", OWNER, ("jobfail", "ab12cd"),
                                  buttons=[("Retry", "chat:retry:ab12cd")])
        self.assertTrue(sent.fell_back)
        self.assertEqual((sent.chat_id, sent.asked), (OWNER, "-5"))
        self.assertEqual(tg.sent[-1]["text"], "🛠 Job ab12cd not investigated\n"
                         "↪️ Sent here: job ab12cd chat is not usable (bot removed); "
                         "Run /devchat here in the group for future job messages.\nReason: x")
        self.assertEqual(tg.sent[-1]["buttons"], [("Retry", "chat:retry:ab12cd")], "the same buttons")
        self.assertEqual(self.reports, [(("jobfail", "ab12cd"), "-5", "bot was kicked", OWNER)])

    def test_the_owners_own_chat_has_no_fallback(self):
        tg = FakeTelegram(ids=True, refuse={OWNER: FakeTelegram.GONE})
        sent = chat_delivery.send(notice_sender(tg), OWNER, "x", OWNER, ("task", "t1"))
        self.assertEqual((sent.ids, sent.fell_back, len(tg.sent)), ([], False, 1))
        self.assertTrue(sent.reason)

    def test_a_migrated_group_gets_the_same_result_at_its_new_id(self):
        # 2026-12-05 tf234: the old group refuses with migrate_to_chat_id; the result must not be lost.
        tg = FakeTelegram(ids=True, refuse={"-5": MIGRATED})
        with mock.patch.object(chat_titles, "record_migration") as recorded:
            sent = chat_delivery.send(notice_sender(tg), -5, "⏰ One time: reminder\nRent the car", OWNER, ("task", "tf234"),
                                      markdown=True)
        self.assertEqual([m["chat_id"] for m in tg.sent], [-5, "-1001234"], "straight to the new id, not the owner")
        self.assertEqual(tg.sent[-1]["text"], "⏰ One time: reminder\nRent the car", "the same text, no note")
        self.assertEqual((sent.chat_id, sent.moved_to, sent.fell_back, len(sent.ids)), ("-1001234", "-1001234", False, 1))
        recorded.assert_called_once_with(-5, "-1001234")
        self.assertEqual(self.reports, [(("task", "tf234"), "-5", "group upgraded to a supergroup", "-1001234")])

    def test_a_migrated_group_that_fails_too_falls_back_to_the_owner(self):
        tg = FakeTelegram(ids=True, refuse={"-5": MIGRATED, "-1001234": FakeTelegram.GONE})
        sent = chat_delivery.send(notice_sender(tg), -5, "t", OWNER, ("followup", "f1a2b"))
        self.assertEqual([m["chat_id"] for m in tg.sent], [-5, "-1001234", OWNER])
        self.assertTrue(sent.fell_back)
        self.assertEqual(sent.reason, "bot was kicked")
        self.assertEqual(tg.texts()[-1].splitlines()[1], "↪️ Sent here: follow-up f1a2b chat is not usable "
                         "(group moved to a new id); Ask the agent to move the follow-up to the new group.")

    def test_job_failure_notices_fall_back_too(self):
        tg = FakeTelegram(ids=True, refuse={"-5": FakeTelegram.GONE})
        job_failures.Run({"id": "ab12cd"}, OWNER).not_run(notice_sender(tg), "-5", "🛠 Job ab12cd failed", "agent x isn't available")
        self.assertEqual(tg.sent[-1]["chat_id"], OWNER)
        self.assertIn("↪️ Sent here: job ab12cd chat", tg.sent[-1]["text"])


    def test_each_fallback_has_one_line_and_daily_reporting_is_per_destination(self):
        tg = FakeTelegram(ids=True)
        kinds = [("task", "task t1", "move the task"), ("followup", "follow-up t1", "move the follow-up"),
                 ("todo", "to-do t1", "move the to-do"), ("mail", "mail", "/mailchat here"),
                 ("peer_mail", "mail", "/mailchat here"), ("devchat", "dev", "/devchat here"),
                 ("jobfail", "job t1", "/devchat here"), ("decision", "conversation t1", "Continue in")]
        with mock.patch.object(tracing, "write_action") as events:
            for kind, noun, hint in kinds:
                with self.subTest(kind=kind):
                    sent = chat_delivery.send(notice_sender(tg), OWNER, "Title", OWNER, (kind, "t1"),
                                              fallback=chat_delivery.Fallback("-5", "owner_absent", "Inbox\nName"))
                    self.assertTrue(sent.fell_back)
                    self.assertEqual(tg.texts()[-1].count("↪️ Sent here:"), 1)
                    self.assertIn(f'{noun} chat "Inbox Name" is not usable (owner not in it);', tg.texts()[-1])
                    self.assertIn(hint, tg.texts()[-1])
            self.assertEqual(len(self.reports), 1)
            self.assertEqual([e.args[3] for e in events.call_args_list], ["owner_absent"] * len(kinds))
            self.assertEqual([e.kwargs for e in events.call_args_list], [{"kind": kind} for kind, _, _ in kinds])
        self.assertTrue(chat_delivery.claim_report("-6"))
        self.assertFalse(chat_delivery.claim_report("-6"))
        host_config.write_json(chat_delivery.REPORT_STATE, {"day": "2000-01-01", "chats": ["-6"]})
        self.assertTrue(chat_delivery.claim_report("-6"))

    def test_repeated_refusals_report_once_but_each_private_message_has_a_note(self):
        for chat, migrations, reason, group in [
            (-5, {}, "bot removed", "the group"),
            (-6, {"-6": "-7"}, "group moved to a new id", "the new group"),
        ]:
            with self.subTest(chat=chat), mock.patch.object(chat_titles, "migrations", return_value=migrations):
                tg = FakeTelegram(ids=True, refuse={str(chat): FakeTelegram.GONE})
                with mock.patch.object(chat_delivery, "report") as report:
                    for body in ("First", "Second"):
                        sent = chat_delivery.send(notice_sender(tg), chat, body, OWNER, ("mail", "t1"))
                        self.assertTrue(sent.fell_back)
                    report.assert_called_once_with(("mail", "t1"), str(chat), "bot was kicked",
                                                   sent_to=OWNER, notice_only=False, daily_fallback=True,
                                                   platform="telegram")
                self.assertEqual([s["chat_id"] for s in tg.sent], [chat, OWNER, chat, OWNER])
                for message in tg.sent[1::2]:
                    self.assertEqual(message["text"].count("↪️ Sent here:"), 1)
                    self.assertIn(f"({reason}); Run /mailchat here in {group}", message["text"])

    def test_mail_report_does_not_block_a_later_task_migration_check(self):
        tg = FakeTelegram(ids=True, refuse={"-5": MIGRATED, "-1001234": FakeTelegram.GONE})
        with mock.patch.object(chat_delivery, "report") as report, mock.patch.object(chat_titles, "record_migration"):
            chat_delivery.send(notice_sender(tg), OWNER, "Mail", OWNER, ("mail", "mail1"),
                               fallback=chat_delivery.Fallback("-5", "check_failed"))
            sent = chat_delivery.send(notice_sender(tg), -5, "Task", OWNER, ("task", "t1"))
        self.assertTrue(sent.fell_back)
        self.assertEqual(report.call_args_list, [
            mock.call(("mail", "mail1"), "-5", "check_failed", sent_to=OWNER, notice_only=True, daily_fallback=True,
                  platform="telegram"),
            mock.call(("task", "t1"), "-5", "bot was kicked", sent_to=OWNER, notice_only=False,
                      daily_fallback=True, platform="telegram"),
        ])


class ReportTest(unittest.TestCase):
    def test_the_lambda_gets_the_agent_tasks_request(self):
        invoked = []

        def invoke(FunctionName, Payload):
            invoked.append((FunctionName, json.loads(Payload)))
            return {"Payload": io.BytesIO(b'{"ok": true}')}

        switches = []

        def chat_config(platform="telegram"):
            switches.append(platform)
            return {"function_name": "wake"}

        with mock.patch.object(host_config, "chat_config", chat_config), \
                mock.patch.object(host_config, "aws_client",
                                  lambda service: types.SimpleNamespace(invoke=invoke)):
            chat_delivery.report(("task", "t1a2b"), "-5", "Forbidden: bot was kicked")
            # Another platform's report names it, and checks that platform's switch.
            chat_delivery.report(("task", "t1a2b"), "dm-ann", "gone", platform="fakechat")
        self.assertEqual(invoked, [("wake", {"task_request": {"action": "chat_gone", "kind": "task", "id": "t1a2b",
                                                              "chat_id": "-5", "reason": "Forbidden: bot was kicked"}}),
                                   ("wake", {"task_request": {"action": "chat_gone", "kind": "task", "id": "t1a2b",
                                                              "chat_id": "dm-ann", "reason": "gone",
                                                              "platform": "fakechat"}})])
        self.assertEqual(switches, ["telegram", "fakechat"])

    def test_a_failed_report_never_raises(self):
        with mock.patch.object(host_config, "chat_config", mock.Mock(side_effect=RuntimeError("no ssm"))):
            chat_delivery.report(("task", "t1"), "-5", "x")


if __name__ == "__main__":
    unittest.main()
