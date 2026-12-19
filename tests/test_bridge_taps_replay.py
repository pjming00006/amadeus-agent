"""Taps on the bridge's own buttons (chat, joblease, jobdecision, gcard, todo), from the webhook to every effect.

tests/fixtures/bridge_taps.json holds one tap per case (owner taps that work, and refusals: someone else's tap, the
wrong chat, a forged or out-of-date card, the host off, the queue down) with what the Lambda did for it at main
5d30195, before these handlers took the neutral tap (cards.Tap) in bridge_taps.py; the chat:new / chat:newsum rows,
and the idle notice's old chat:idlenew / chat:idlesummary taps now refused as out of date, replaced its five idle rows
(recorded from the stateless reply buttons' change; their queue body is the command envelope only). The chat:newsum
rows were re-recorded when New + Summary was removed: an old card's tap gets the "This button was removed." toast and
queues nothing, and the chat:new rows' current cards show today's New Conversation / Switch model ▸ pair. The
usage-limit card's chat:fallback / chat:wait rows ("chat fallback...", "chat wait...") were re-recorded when the chat began to
switch profile by itself: each old tap is now refused as out of date (the no-message and someone-else rows are as
main recorded them). The chat syncignore rows (plain, queue down, chat not set up) were re-recorded when Ignore
began to send before recording: a failed send now keeps the card and its buttons for a retry. "log" lists
every Bot API request, chat-queue body (the exact JSON sent), activity event, host start and self-invocation, in
order; "answer" is the webhook's whole answer. Both must stay equal: a change meant to alter what a tap does edits its case.
"""

import contextlib
import io
import itertools
import json
import os
import types
import unittest
import urllib.request
from datetime import datetime, timezone
from unittest import mock

import support

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()

FIXTURE = support.ROOT / "tests/fixtures/bridge_taps.json"
CASES = json.loads(FIXTURE.read_text())
HOOK = {"X-Telegram-Bot-Api-Secret-Token": "s3cret"}
BOT = "https://api.telegram.org/botT0KEN/"
PREFIXES = ("chat", "joblease", "jobdecision", "gcard", "todo")
h = None


def setUpModule():
    # Imported here, after discovery: test_wake_bot_deploy imports handler with its own fake boto3.
    global h
    import handler
    h = handler


def run(cq, host="running", queue=True, queue_error=False):
    """One tap through the webhook -> {"log": every effect in order, "answer": the Lambda's whole result}. Any
    request that isn't to the Bot API fails the test."""
    import activity_event
    import telegram_cards
    log = []

    def urlopen(request, timeout=None):
        assert request.full_url.startswith(BOT), request.full_url
        log.append(["bot", request.full_url.removeprefix(BOT), json.loads(request.data)])
        return io.BytesIO(b'{"ok": true, "result": {"message_id": 9}}')

    def send_message(QueueUrl, MessageBody):
        if queue_error:
            raise OSError("SQS down")
        log.append(["sqs", QueueUrl, MessageBody])

    def instance():
        if host == "broken":
            raise RuntimeError("EC2 down")
        return {"State": {"Name": host}, "LaunchTime": datetime(2026, 12, 12, tzinfo=timezone.utc)}

    ec2 = types.SimpleNamespace(start_instances=lambda InstanceIds: log.append(["start", InstanceIds]))
    ids = (f"t_{n:016x}" for n in itertools.count(1))
    patches = {"CHAT_QUEUE_URL": "https://sqs/q" if queue else "", "ALLOWED_USER_IDS": {"42", "43"},
               "allowed_user_ids": lambda: ["42", "43"], "HOST_LABEL": "agent host",
               "secret": {"telegram-webhook-secret": "s3cret", "telegram-bot-token": "T0KEN"}.get,
               "recheck_secret": lambda name: None, "sqs": types.SimpleNamespace(send_message=send_message),
               "INSTANCE_ID": "i-test", "ec2": ec2, "instance": instance,
               "invoke_self": lambda payload: log.append(["invoke", payload])}
    with mock.patch.multiple(h, **patches), mock.patch.object(h.activity, "new_trace_id", lambda: next(ids)), \
            mock.patch.object(h.activity, "write", lambda event: log.append(["activity", event])), \
            mock.patch.object(activity_event, "now_ts", lambda: "2026-12-12T04:30:00Z"), \
            mock.patch.object(h.time, "time", lambda: 1765513800.5), \
            mock.patch.object(urllib.request, "urlopen", urlopen), \
            mock.patch.object(telegram_cards, "webhook_secret_now", lambda: "s3cret"), \
            contextlib.redirect_stdout(io.StringIO()):
        answer = h.handler({"rawPath": "/telegram", "headers": HOOK,
                            "body": json.dumps({"update_id": 7, "callback_query": cq})}, None)
    if isinstance(answer, dict) and answer["headers"]["Content-Type"] == "application/json":
        answer = dict(answer, body=json.loads(answer["body"]))
    return {"log": log, "answer": answer}


class SameAsBeforeTest(unittest.TestCase):
    maxDiff = None

    def test_every_tap_does_what_main_did(self):
        for case in CASES:
            with self.subTest(case["name"]):
                self.assertEqual(run(case["tap"], **case.get("state", {})), case["main"])

    def test_malformed_sync_taps_are_recorded_as_refused_syncs(self):
        for data in ("chat:sync:ab12cd34:", "chat:sync:ab12cd34:12:", "chat:syncignore:ab12cd34:"):
            with self.subTest(data=data):
                label = "Ignore" if data.startswith("chat:syncignore:") else "Sync #12"
                tap = {
                    "id": "cb", "data": data, "from": {"id": 42},
                    "message": {
                        "message_id": 77, "date": 1765400000, "chat": {"id": 42, "type": "private"},
                        "text": "⚠️ PR conflicts with main\n#12 · Fix the bill card",
                        "reply_markup": support.approval_markup(data, label),
                    },
                }
                result = run(tap)
                log = result["log"]
                self.assertEqual(result["answer"]["statusCode"], 200)
                self.assertEqual([entry[1:] for entry in log if entry[0] == "bot"], [
                    ["answerCallbackQuery", {"callback_query_id": "cb", "text": "Not allowed."}],
                ])
                event, = [entry[1] for entry in log if entry[0] == "activity"]
                self.assertEqual((event["source"], event["action"], event["outcome"]), ("job", "sync", "refused"))
                self.assertEqual([json.loads(entry[2]) for entry in log if entry[0] == "sqs"], [
                    {"activity_event": event},
                ])

    def test_the_cases_cover_each_prefix_both_ways(self):
        """Each prefix has taps that reach the host and taps that are refused, so the comparison can't pass by
        both sides doing nothing."""
        for prefix in PREFIXES:
            cases = [c for c in CASES if c["tap"]["data"].split(":", 1)[0] == prefix]
            outcomes = {e[1]["outcome"] for c in cases for e in c["main"]["log"] if e[0] == "activity"}
            with self.subTest(prefix):
                self.assertIn("refused", outcomes)
                self.assertTrue(any(e[0] == "sqs" for c in cases for e in c["main"]["log"]))


if __name__ == "__main__":
    unittest.main()
