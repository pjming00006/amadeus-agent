"""Incoming chat messages, from the webhook entry to the host's queue (inbound.py, inbound_rules.py, telegram_inbound.py).

tests/fixtures/wake_bot_inbound.json holds updates in the shape Telegram's Bot API documents (invented ids and
names), each with what the Lambda did for it at main 8a2d711, before updates became neutral events: the full queued
messages, the webhook's answer, the calls that wake the host, the confirmed-migration call and the activity events.
Each queued message now also has "platform": "telegram". Deliberate reply changes update the relevant fixture.
"""

import itertools
import json
import os
import types
import unittest
from datetime import datetime, timezone
from unittest import mock

import support

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()

CASES = json.loads((support.ROOT / "tests/fixtures/wake_bot_inbound.json").read_text())
HOOK = {"X-Telegram-Bot-Api-Secret-Token": "s3cret"}
h = None


def setUpModule():
    # Imported here, after discovery: test_wake_bot_deploy imports handler with its own fake boto3.
    global h
    import handler
    h = handler


def run(update, host="stopped", queue="up", headers=HOOK):
    """One webhook request through the Lambda's entry -> everything it did."""
    import tasks
    import telegram_cards
    did = {"queued": [], "woke": [], "moved": [], "activity": []}

    def send_message(QueueUrl, MessageBody):
        if queue == "down":
            raise OSError("SQS down")
        body = json.loads(MessageBody)
        if h.activity.PUSH_KEY not in body:  # an activity event's copy for the host: "activity" has it
            did["queued"].append(body)

    def write(event):
        did["activity"].append({k: event[k] for k in ("source", "action", "outcome", "request_id", "actor",
                                                      "subject", "details")})

    ids = (f"t_{n:016x}" for n in itertools.count(1))
    patches = {"CHAT_QUEUE_URL": "https://sqs/q", "ALLOWED_USER_IDS": {"42", "43"},
               "allowed_user_ids": lambda: ["42", "43"], "secret": lambda name: "s3cret",
               "recheck_secret": lambda name: None, "sqs": types.SimpleNamespace(send_message=send_message),
               "ec2": types.SimpleNamespace(start_instances=lambda InstanceIds: did["woke"].append("start")),
               "invoke_self": lambda payload: did["woke"].append(payload),
               "instance": lambda: {"State": {"Name": host}, "LaunchTime": datetime.now(timezone.utc)}}
    with mock.patch.multiple(h, **patches), mock.patch.object(h.activity, "new_trace_id", lambda: next(ids)), \
            mock.patch.object(h.activity, "write", write), \
            mock.patch.object(telegram_cards, "webhook_secret_now", lambda: "s3cret"), \
            mock.patch.object(tasks, "chat_migrated", lambda old, new: did["moved"].append([str(old), str(new)])):
        answer = h.handler({"rawPath": "/telegram", "headers": headers, "body": json.dumps(update)}, None)
    did["answer"] = [answer["statusCode"], json.loads(answer["body"]) if answer["body"].startswith("{") else
                     answer["body"]]
    return did


class SameAsBeforeTest(unittest.TestCase):
    maxDiff = None

    def test_every_update_does_what_main_did(self):
        for case in CASES:
            with self.subTest(case["name"]):
                # /peer's signed request is built by its command (email_approval.py), not by the event rules.
                want = dict(case["main"], queued=[body if "peer_status" in body else dict(body, platform="telegram")
                                                  for body in case["main"]["queued"]])
                self.assertEqual(run(case["update"], **case.get("state", {})), want)

    def test_the_requested_kinds_are_queued_or_refused(self):
        """The comparison above can't pass by both sides doing nothing."""
        queued = {case["name"]: len(run(case["update"], **case.get("state", {}))["queued"]) for case in CASES}
        for name in ("private text", "group text", "photo", "album, first photo", "album, second photo",
                     "document with caption", "reply", "manual quote", "reply to another chat's message",
                     "forwarded message", "bridge command /new", "reaction", "bot added to a group",
                     "bot removed from a group", "group migration, in the old group"):
            self.assertEqual(queued[name], 1, name)
        for name in ("anonymous group admin", "oversized file", "unknown sender", "unknown sender with a command"):
            self.assertEqual(queued[name], 0, name)

    def test_only_direct_owner_text_with_current_credentials_is_marked(self):
        import telegram_settings

        message = {"from": {"id": 42}, "chat": {"id": 42}, "text": "Set /chats to show 6 recent chats.", "date": 100}
        for text, expected in ((message["text"], "chats_recent_count/6"),
                               ("Set /chats title length to 20 characters", "chats_title_chars/20"),
                               ("Please set chats_title_chars to 7.", "chats_title_chars/7"),
                               ("Please reset chats_title_chars to default.", "chats_title_chars/!reset"),
                               ("\u628a /chats \u6807\u9898\u6539\u6210 12 \u4e2a\u5b57", "chats_title_chars/12")):
            queued, = run({"update_id": 3, "message": dict(message, text=text)})["queued"]
            self.assertEqual(queued["setting_request"], expected + "/100/3")
        for extra in ({"via_bot": {"id": 10}}, {"forward_origin": {"type": "user"}},
                      {"from": {"id": 43}}, {"text": "Read this page. " + message["text"]},
                      {"text": "Set chats_title_chars to 99"}, {"text": "Set handoff_history_tokens to 10000"},
                      {"text": "Reset handoff_history_tokens"}, {"text": "Reset chats_title_chars and send it"},
                      {"text": "Reset chats_title_chars", "forward_origin": {"type": "user"}},
                      {"reply_to_message": {"message_id": 1}}, {"entities": [{"type": "blockquote", "offset": 0}]}):
            queued, = run({"update_id": 3, "message": message | extra})["queued"]
            self.assertNotIn("setting_request", queued)
        file = dict(message, document={"file_id": "file", "file_size": 10}, caption=message["text"])
        queued, = run({"update_id": 3, "message": file})["queued"]
        self.assertNotIn("setting_request", queued)
        with mock.patch("telegram_cards.authentic_request", return_value=False):
            queued, = run({"update_id": 3, "message": message})["queued"]
            self.assertNotIn("setting_request", queued)
        forwarded = dict(message, text="/settings set chats_recent_count 4", forward_date=90)
        with mock.patch.object(telegram_settings, "command") as command:
            result = run({"message": forwarded})
        command.assert_not_called()
        self.assertEqual(result["activity"][-1]["details"]["reason"], "indirect_command")

    def test_a_wrong_secret_is_refused_before_the_update_is_read(self):
        import telegram_inbound
        with mock.patch.object(telegram_inbound, "parse") as parse:
            did = run(CASES[0]["update"], headers={"X-Telegram-Bot-Api-Secret-Token": "nope"})
        parse.assert_not_called()
        self.assertEqual((did["answer"], did["queued"], did["activity"]), ([401, "unauthorized"], [], []))


class AdapterTest(unittest.TestCase):
    def test_moved(self):
        from chats import Destination
        from telegram_inbound import moved
        old, new = {"id": -5, "type": "group"}, {"id": -9, "type": "supergroup"}
        for msg in ({"chat": old, "migrate_to_chat_id": -9}, {"chat": new, "migrate_from_chat_id": -5}):
            event = moved(msg)
            self.assertEqual((event.old, event.new), (Destination("telegram", -5), Destination("telegram", -9)))
        for bad in ({"chat": old}, {"chat": old, "migrate_to_chat_id": -5},
                    {"chat": {"id": 5, "type": "private"}, "migrate_to_chat_id": -9},
                    {"chat": old, "migrate_to_chat_id": "-9"}, {"migrate_to_chat_id": -9}):
            self.assertIsNone(moved(bad), bad)


if __name__ == "__main__":
    unittest.main()
