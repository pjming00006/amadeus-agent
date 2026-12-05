"""Unattended messages to a chat that's gone (host/lib/chat/chat_delivery.py, telegram_api.chat_gone): which refusals
count, the Telegram client stops at the first one, the owner's private chat gets it with a note, a migrated group
gets it at its new id, and the Lambda hears about it. Task runs and their email: test_task_alerts.py; decision
turns: test_chat_decisions.py. No network, no AWS.
"""

import io
import json
import types
import unittest
from unittest import mock

import support
from support import FakeTelegram

support.stub_boto3()
from chat import chat_delivery  # noqa: E402
from devjobs import job_failures  # noqa: E402
from chat import telegram_api  # noqa: E402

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
                reason, moved = telegram_api.chat_gone(answer)
                self.assertTrue(reason)
                self.assertEqual(moved, new)
        for answer in (None, {"ok": True, "result": {"message_id": 1}},
                       {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"},
                       {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 5"}):
            with self.subTest(answer=answer):
                self.assertIsNone(telegram_api.chat_gone(answer))

    def test_the_client_stops_at_a_gone_chat_and_reports_it(self):
        tg = telegram_api.Telegram("TOKEN")
        calls = []
        tg.call = lambda method, **params: calls.append(params) or FakeTelegram.GONE
        errors = []
        self.assertEqual(tg.send(-5, "**Hi**\n\n" + "word " * 2000, markdown=True, errors=errors), [])
        self.assertEqual(len(calls), 1, "no plain-text retry, no further parts")
        self.assertEqual(errors, [FakeTelegram.GONE])

    def test_other_refusals_still_retry_as_plain_text(self):
        tg = telegram_api.Telegram("TOKEN")
        answers = [{"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"},
                   {"ok": True, "result": {"message_id": 7}}]
        tg.call = lambda method, **params: answers.pop(0)
        errors = []
        self.assertEqual(tg.send(-5, "**Hi**", markdown=True, errors=errors), [7])
        self.assertEqual(len(errors), 1)


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.reports = []
        patch = mock.patch.object(chat_delivery, "report", lambda *a, **kw: self.reports.append(a + (kw.get("sent_to"),)))
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_reachable_chat_is_left_alone(self):
        tg = FakeTelegram(ids=True)
        sent = chat_delivery.send(tg, -5, "⏰ Title\nText", OWNER, ("task", "t1"))
        self.assertEqual((sent.chat_id, sent.reason, sent.fell_back, len(sent.ids)), ("-5", None, False, 1))
        self.assertEqual(self.reports, [])

    def test_owner_fallback_with_a_note_after_the_title(self):
        tg = FakeTelegram(ids=True, refuse={"-5": FakeTelegram.GONE})
        sent = chat_delivery.send(tg, -5, "🛠 Job ab12cd not investigated\nReason: x", OWNER, ("jobfail", "ab12cd"),
                                  buttons=[("Retry", "chat:retry:ab12cd")])
        self.assertTrue(sent.fell_back)
        self.assertEqual((sent.chat_id, sent.asked), (OWNER, "-5"))
        self.assertEqual(tg.sent[-1]["text"], "🛠 Job ab12cd not investigated\n↪️ Sent here: job ab12cd's chat isn't "
                                              "reachable (Forbidden: bot was kicked from the group chat).\nReason: x")
        self.assertEqual(tg.sent[-1]["buttons"], [("Retry", "chat:retry:ab12cd")], "the same buttons")
        self.assertEqual(self.reports, [(("jobfail", "ab12cd"), "-5", FakeTelegram.GONE["description"], OWNER)])

    def test_the_owners_own_chat_has_no_fallback(self):
        tg = FakeTelegram(ids=True, refuse={OWNER: FakeTelegram.GONE})
        sent = chat_delivery.send(tg, OWNER, "x", OWNER, ("task", "t1"))
        self.assertEqual((sent.ids, sent.fell_back, len(tg.sent)), ([], False, 1))
        self.assertTrue(sent.reason)

    def test_a_migrated_group_gets_the_same_result_at_its_new_id(self):
        # 2026-12-05 tf234: the old group refuses with migrate_to_chat_id; the result must not be lost.
        tg = FakeTelegram(ids=True, refuse={"-5": MIGRATED})
        with mock.patch.object(chat_delivery.chat_titles, "record_migration") as recorded:
            sent = chat_delivery.send(tg, -5, "⏰ One time: reminder\nRent the car", OWNER, ("task", "tf234"),
                                      markdown=True)
        self.assertEqual([m["chat_id"] for m in tg.sent], [-5, "-1001234"], "straight to the new id, not the owner")
        self.assertEqual(tg.sent[-1]["text"], "⏰ One time: reminder\nRent the car", "the same text, no note")
        self.assertEqual((sent.chat_id, sent.moved_to, sent.fell_back, len(sent.ids)), ("-1001234", "-1001234", False, 1))
        recorded.assert_called_once_with(-5, "-1001234")
        self.assertEqual(self.reports, [(("task", "tf234"), "-5", MIGRATED["description"], "-1001234")])

    def test_a_migrated_group_that_fails_too_falls_back_to_the_owner(self):
        tg = FakeTelegram(ids=True, refuse={"-5": MIGRATED, "-1001234": FakeTelegram.GONE})
        sent = chat_delivery.send(tg, -5, "t", OWNER, ("followup", "f1a2b"))
        self.assertEqual([m["chat_id"] for m in tg.sent], [-5, "-1001234", OWNER])
        self.assertTrue(sent.fell_back)
        self.assertEqual(sent.reason, FakeTelegram.GONE["description"])

    def test_job_failure_notices_fall_back_too(self):
        tg = FakeTelegram(ids=True, refuse={"-5": FakeTelegram.GONE})
        job_failures.Run({"id": "ab12cd"}, OWNER).not_run(tg, "-5", "🛠 Job ab12cd failed", "agent x isn't available")
        self.assertEqual(tg.sent[-1]["chat_id"], OWNER)
        self.assertIn("↪️ Sent here: job ab12cd's chat", tg.sent[-1]["text"])


class ReportTest(unittest.TestCase):
    def test_the_lambda_gets_the_agent_tasks_request(self):
        invoked = []

        def invoke(FunctionName, Payload):
            invoked.append((FunctionName, json.loads(Payload)))
            return {"Payload": io.BytesIO(b'{"ok": true}')}

        with mock.patch.object(chat_delivery.host_config, "chat_config", lambda: {"function_name": "wake"}), \
                mock.patch.object(chat_delivery.host_config, "aws_client",
                                  lambda service: types.SimpleNamespace(invoke=invoke)):
            chat_delivery.report(("task", "t1a2b"), "-5", "Forbidden: bot was kicked")
        self.assertEqual(invoked, [("wake", {"task_request": {"action": "chat_gone", "kind": "task", "id": "t1a2b",
                                                              "chat_id": "-5", "reason": "Forbidden: bot was kicked"}})])

    def test_a_failed_report_never_raises(self):
        with mock.patch.object(chat_delivery.host_config, "chat_config", mock.Mock(side_effect=RuntimeError("no ssm"))):
            chat_delivery.report(("task", "t1"), "-5", "x")


if __name__ == "__main__":
    unittest.main()
