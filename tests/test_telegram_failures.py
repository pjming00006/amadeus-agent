"""Run the same wire answers through both Telegram adapters. No bot, AWS or network."""

import io
import json
import os
import unittest
import urllib.error
from contextlib import redirect_stdout
from unittest.mock import patch

import support

support.add_wake_bot_src()
support.stub_boto3()
for key, value in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(key, value)

import cards
import email_approval
import handler
import telegram_bot
import telegram_cards
import telegram_chats
from chat import chat_delivery, chat_idle, chat_titles, owner_notice, telegram_api, telegram_failures as policy, telegram_notices
from chat.notice_format import Detailed
from chat.turn_channel import poll_thread

OK = {"ok": True, "result": {"message_id": 71, "chat": {"id": -7, "type": "group"}, "date": 1700000000}}
FORMAT = {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities: private text"}
FLOOD = {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 17",
         "parameters": {"retry_after": 17}}
MOVED = {"ok": False, "error_code": 400, "description": "Bad Request: group chat was upgraded to a supergroup chat",
         "parameters": {"migrate_to_chat_id": -1007}}
KICKED = {"ok": False, "error_code": 403, "description": "Forbidden: bot was kicked from the group chat private text"}
MISSING = {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
UNCHANGED = {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}
UNKNOWN = [(408, dict(FORMAT, error_code=408)), (502, FORMAT), (502, OK), (502, MOVED), (502, KICKED), (403, b"private text"), (400, KICKED),
           TimeoutError("private text"), b"{", [], {"ok": True}, {"ok": True, "result": {"message_id": True}},
           {"ok": False, "description": "chat not found"}, dict(FORMAT, ok=0), dict(MOVED, parameters=[]),
           dict(KICKED, error_code=502), dict(FORMAT, result=True), dict(OK, parameters=FLOOD["parameters"]),
           dict(MOVED, parameters={"migrate_to_chat_id": True}), dict(FORMAT, parameters={"retry_after": 10})]


def response(answer):
    if isinstance(answer, Exception):
        return answer
    code, body = answer if isinstance(answer, tuple) else (200, answer)
    stream = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
    stream.headers = {}
    if code != 200:
        return urllib.error.HTTPError("https://example.invalid/private-token", code, "private text", {}, stream)
    return stream


class TelegramTest(unittest.TestCase):
    def setUp(self):
        self.host = telegram_api.Telegram("private-token")
        self.notices = telegram_notices.TelegramNotices(self.host)
        self.text = Detailed.build("Approve?", "private text")
        self.card = cards.Card(-7, str(self.text), detail=self.text.detail)
        self.enterContext(patch.object(handler, "secret", return_value="private-token"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.log = self.enterContext(patch.object(telegram_api, "log"))
        self.sleep = self.enterContext(patch.object(policy.time, "sleep"))

    def tearDown(self):
        logs = self.output.getvalue() + str(self.log.call_args_list)
        for secret in ("private-token", "private text", "https://"):
            self.assertNotIn(secret, logs)

    def wire(self, *answers):
        return patch.object(policy.urllib.request, "urlopen", side_effect=list(map(response, answers)))

    def test_unknown_never_falls_back_or_confirms_a_send(self):
        for failure in UNKNOWN:
            with self.subTest(failure=failure), self.wire(failure, failure) as http:
                sent = chat_delivery.send(self.notices, -7, self.text, 42, ("task", "t1"))
                self.assertEqual((sent.ids, sent.unconfirmed, sent.failed, sent.failure), ([], True, True, None))
                self.assertFalse(sent.fell_back)
                card = cards.try_send(self.card)
                self.assertFalse(card.ok or card.refused)
                self.assertIsNone(card.message)
                self.assertEqual(http.call_count, 2)
        self.sleep.assert_not_called()

    def test_same_plain_fallback_and_id(self):
        for send in (lambda: self.notices.send_text(owner_notice.Origin(-7), self.text).ids[0],
                     lambda: cards.send(self.card).message):
            with self.wire((400, FORMAT), OK) as http:
                self.assertEqual(send(), 71)
                first, second = [json.loads(c.args[0].data) for c in http.call_args_list]
                self.assertTrue(first.pop("entities"))
                self.assertEqual(first, second)
                self.assertEqual(second["text"], self.text)
        with self.wire((400, dict(FORMAT, description="Bad Request: entity unrelated"))) as http:
            refused = cards.send(self.card)
            self.assertTrue(refused.refused)
            http.assert_called_once()

    def test_partial_delivery_retains_ids_and_stops_routing(self):
        with self.wire(OK, (502, MOVED)) as http:
            sent = chat_delivery.send(self.notices, -7, "x" * 9000, 42, ("task", "t1"))
            self.assertEqual(sent.ids, [71])
            self.assertTrue(sent.failed and sent.unconfirmed)
            self.assertFalse(sent.fell_back)
            self.assertEqual(http.call_count, 2)

    def test_polling_defers_only_the_affected_chat(self):
        with poll_thread(), patch("time.monotonic", return_value=100) as clock, self.wire((429, FLOOD), OK, OK) as http:
            def send(chat):
                return self.notices.send_text(owner_notice.Origin(chat), "hello")

            self.assertEqual(send(-7).retry_after, 17)
            clock.return_value += 5
            self.assertEqual(send(-7).retry_after, 12)
            self.assertTrue(send(-8).ids)
            clock.return_value += 12
            self.assertTrue(send(-7).ids)
            self.assertEqual(http.call_count, 3)
        self.sleep.assert_not_called()

    def test_flood_is_only_retried_for_normal_delivery(self):
        with self.wire((429, FLOOD), OK, (429, FLOOD), (429, FLOOD)) as http:
            self.assertEqual(self.host.send(-7, "text"), [71])
            self.assertEqual((cards.send(self.card).retry_after, http.call_count), (17, 3))
            self.assertFalse(telegram_bot.answer_callback({"id": "q"}, "ok"))
            self.assertEqual(http.call_count, 4)
        self.sleep.assert_called_once_with(17)
        for op in ("read", "setup", "callback", "card", "upload", "pin"):
            self.assertFalse(policy.decide(op, FLOOD).retry)

    def test_chat_checks_only_act_on_definite_refusals(self):
        for answer, target, unavailable in [((400, MOVED), -1007, False), ((400, MISSING), None, True),
                                            ((403, KICKED), None, True), ((502, MOVED), None, False)]:
            with self.subTest(answer=answer), self.wire(answer, answer) as http:
                host = self.notices.groups.chat_info(-7)
                wake = telegram_chats.state(telegram_chats.parse(-7))
                self.assertEqual((host.moved_to, host.unavailable), (target, unavailable))
                self.assertEqual(wake.moved_to, telegram_chats.parse(target))
                self.assertEqual(http.call_count, 2)
        for member in ({"status": "restricted", "is_member": False}, {"status": "restricted"}, []):
            answer = {"ok": True, "result": member}
            with self.wire(answer, answer) as http:
                self.assertIsNotNone(self.notices.groups.private_group_failure(-7, 42))
                self.assertEqual(telegram_cards.route(-7, 42)[0], 42)
                self.assertEqual(http.call_count, 2)

    def test_migrated_timeout_stops_before_private_fallback(self):
        with self.wire((400, MOVED), TimeoutError()) as http, patch.object(chat_titles, "record_migration"):
            sent = chat_delivery.send(self.notices, -7, self.text, 42, ("task", "t1"))
            self.assertTrue(sent.unconfirmed)
            self.assertEqual([json.loads(c.args[0].data)["chat_id"] for c in http.call_args_list], [-7, "-1007"])

    def test_idle_edit_never_creates_a_replacement_when_unconfirmed_or_limited(self):
        for answer in ((502, KICKED), (429, FLOOD), TimeoutError()):
            with self.wire(answer) as http, patch.object(chat_idle.tracing, "write_action") as trace:
                self.assertFalse(chat_idle.show(self.notices, -7, {}, (71, "idle", False, False), None))
                http.assert_called_once()
                self.assertEqual(trace.call_args.args[2:4], ("error", "delivery_unconfirmed"))
        self.sleep.assert_not_called()

    def test_unchanged_is_only_success_for_edits(self):
        with self.wire(*[(400, UNCHANGED)] * 5) as http:
            self.assertTrue(self.host.edit_buttons(-7, 71))
            self.assertTrue(self.notices.groups.edit_card(-7, 71, "x").ok)
            self.assertTrue(telegram_cards.edit_sent(-7, 71, "x"))
            self.assertFalse(self.notices.groups.send_card(-7, "x").ok)
            self.assertFalse(cards.send(self.card).ok)
            self.assertEqual(http.call_count, 5)

    def test_long_reply_stops_at_first_unconfirmed_part(self):
        with self.wire(OK, (502, FORMAT)) as http:
            reply = telegram_cards.answer_long(-7, "\n\n".join(["x" * 3000] * 4))
            self.assertEqual((http.call_count, reply["statusCode"], reply["body"]), (2, 200, "incomplete"))
        with self.wire() as http:
            reply = cards.reply(self.card)
            self.assertEqual(json.loads(reply["body"])["method"], "sendMessage")
            http.assert_not_called()

    def test_no_approval_resend_on_uncertainty_or_limit(self):
        with patch.object(email_approval, "owner_chat", return_value=42):
            for failure in [(502, KICKED), (429, FLOOD), TimeoutError()]:
                with self.wire(failure) as http:
                    self.assertEqual(email_approval.handle_notice({"chat": 42, "text": "result"}), {"ok": False})
                    http.assert_called_once()
            with self.wire((403, KICKED)):
                self.assertTrue(email_approval.handle_notice({"chat": 42, "text": "result"})["fallback_safe"])

    def test_file_errors_are_safe_and_single_shot(self):
        for failure in [TimeoutError("private text"), (502, OK), (429, FLOOD), (403, KICKED), b"private text"]:
            with self.subTest(failure=failure), self.wire(failure, failure) as http:
                with self.assertRaises(owner_notice.DeliveryError) as upload:
                    self.notices.send_file(owner_notice.Origin(-7), "file.pdf", b"private text")
                with self.assertRaises(ValueError) as download:
                    self.host.download("id", io.BytesIO(), 50)
                self.assertEqual(http.call_count, 2)
                for error in (upload.exception, download.exception):
                    self.assertNotIn("private", str(error))
                    self.assertNotIn("https://", str(error))
        info = {"ok": True, "result": {"file_path": "files/a", "file_size": 3}}
        for failure in [(429, FLOOD), (502, FORMAT), OSError("private text"), b"a"]:
            with self.wire(info, failure) as http, self.assertRaises(OSError) as error:
                self.host.download("id", io.BytesIO(), 50)
            self.assertNotIn("private", str(error.exception))
            self.assertEqual(http.call_count, 2)
        with self.wire(OK, info, b"abc"):
            self.assertEqual(self.notices.send_file(owner_notice.Origin(-7), "a.jpg", b"abc"), "photo")
            self.assertEqual(self.host.download("id", io.BytesIO(), 50), 3)
        self.sleep.assert_not_called()

    def test_setup_and_deploy_use_the_same_rules(self):
        for method in ("setWebhook", "setMyCommands", "getMe", "sendMessage"):
            with self.wire((502, OK)) as http:
                self.assertIn("unknown", policy.script(method, io.StringIO("private-token\n{}")))
                http.assert_called_once()
        with self.wire((400, FORMAT), OK) as http:
            body = {"entities": [{"type": "bold", "offset": 0, "length": 1}], "text": "x"}
            self.assertIsNone(policy.script("sendMessage", io.StringIO("private-token\n" + json.dumps(body))))
            self.assertEqual(http.call_count, 2)
        with self.wire({"ok": True, "result": {"url": "https://example.invalid/telegram"}}, (429, FLOOD)) as http:
            self.assertFalse(telegram_bot.ensure_webhook())
            self.assertEqual(http.call_count, 2)
        self.sleep.assert_not_called()
