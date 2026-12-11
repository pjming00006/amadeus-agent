"""Command replies and plain notices, from the Lambda's entry to the chat platform (cards.py, telegram_cards.py).

tests/fixtures/wake_bot_replies.json holds one command (or one message the bot refuses, or one direct invocation)
per case, with what the Lambda did for it at main 559d100, before replies went through the neutral port: the whole
webhook answer and every Bot API request, in order. Both must stay equal. "$HELP" stands for commands.HELP, so a new
command doesn't have to edit the fixture; a deliberate change to another text edits its case.
"""

import contextlib
import io
import itertools
import json
import os
import types
import unittest
import urllib.request
from datetime import date, datetime, timezone
from unittest import mock

import support

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()

CASES = json.loads((support.ROOT / "tests/fixtures/wake_bot_replies.json").read_text())
HOOK = {"X-Telegram-Bot-Api-Secret-Token": "s3cret"}
BOT = "https://api.telegram.org/botT0KEN/"
h = None


def setUpModule():
    # Imported here, after discovery: test_wake_bot_deploy imports handler with its own fake boto3.
    global h
    import handler
    h = handler


def message(text, user=42, **fields):
    return {"update_id": 7, "message": {"message_id": 5, "date": 1765400000, "from": {"id": user},
                                        "chat": {"id": user, "type": "private"}, "text": text, **fields}}


def task_cards(count):
    """/tasks cards whose emoji count double in Telegram's UTF-16 units."""
    return [(f"⏰ 12/01 09:00 · t{n:04x} · active\n  {'📝 water the plants ' * 8}{n}\n  Next run: 12/12 09:00", None)
            for n in range(count)]


class CostExplorer:
    def get_cost_and_usage(self, **kw):
        return {"ResultsByTime": [{"Groups": [{"Keys": ["Amazon Simple Storage Service"], "Metrics": {
            "UnblendedCost": {"Amount": "6.25", "Unit": "USD"}}}]}]}

    def get_cost_forecast(self, **kw):
        return {"Total": {"Amount": "12.5", "Unit": "USD"}}


def run(event, host="stopped", queue=True, queue_error=False, key=False, deploys=True, tasks_listed=0,
        boots=True):
    """One invocation -> {"calls": every Bot API request, "answer": the Lambda's whole result}. event: an update for
    the webhook, or a direct invocation. Any request that isn't to the Bot API fails the test."""
    import bill
    import deploy
    import settings_runtime
    import tasks
    import telegram_cards
    calls = []

    def urlopen(request, timeout=None):
        assert request.full_url.startswith(BOT), request.full_url
        calls.append([request.full_url.removeprefix(BOT), json.loads(request.data)])
        return io.BytesIO(b'{"ok": true, "result": {"message_id": 9}}')

    def send_message(QueueUrl, MessageBody):
        if queue_error:
            raise OSError("SQS down")

    def wait(**kw):
        if not boots:
            raise TimeoutError("Max attempts exceeded")

    ec2 = types.SimpleNamespace(start_instances=lambda InstanceIds: None, stop_instances=lambda InstanceIds: None,
                                get_waiter=lambda name: types.SimpleNamespace(wait=wait))
    ids = (f"t_{n:016x}" for n in itertools.count(1))
    report = bill.report
    patches = {"CHAT_QUEUE_URL": "https://sqs/q" if queue else "", "ALLOWED_USER_IDS": {"42", "43"},
               "allowed_user_ids": lambda: ["42", "43"], "HOST_LABEL": "agent host",
               "OPEN_URL": "https://claude.ai/code", "IDLE_STOP_MINUTES": 0,
               "secret": {"telegram-webhook-secret": "s3cret", "telegram-bot-token": "T0KEN"}.get,
               "recheck_secret": lambda name: None, "ssm_value": lambda name: "ab" * 32 if key else None,
               "sqs": types.SimpleNamespace(send_message=send_message), "ec2": ec2,
               "invoke_self": lambda payload: None,
               "instance": lambda: {"State": {"Name": host}, "LaunchTime": datetime.now(timezone.utc)}}
    with mock.patch.multiple(h, **patches), mock.patch.object(h.activity, "new_trace_id", lambda: next(ids)), \
            mock.patch.object(h.activity, "write", lambda event: None), \
            mock.patch.object(h.time, "sleep", lambda seconds: None), \
            mock.patch.object(urllib.request, "urlopen", urlopen), \
            mock.patch.object(telegram_cards, "webhook_secret_now", lambda: "s3cret"), \
            mock.patch.object(deploy, "DEPLOY_PROJECT", "deployer" if deploys else ""), \
            mock.patch.object(deploy, "full_sha", lambda sha: (None, True)), \
            mock.patch.object(bill, "_ce", CostExplorer()), \
            mock.patch.object(bill, "report", lambda: report(date(2026, 12, 11))), \
            mock.patch.object(settings_runtime, "store", lambda *a: types.SimpleNamespace(
                snapshot=lambda: {"timezone": ("UTC", "default")})), \
            mock.patch.object(tasks, "list_cards", lambda: ("⏰ Tasks\nTime zone for new tasks: UTC",
                                                            task_cards(tasks_listed))), \
            contextlib.redirect_stdout(io.StringIO()):
        if "update_id" in event:
            event = {"rawPath": "/telegram", "headers": HOOK, "body": json.dumps(event)}
        answer = h.handler(event, None)
    if isinstance(answer, dict) and answer["headers"]["Content-Type"] == "application/json":
        answer = dict(answer, body=json.loads(answer["body"]))
    return {"calls": calls, "answer": answer}


def main_did(case):
    from commands import HELP
    return json.loads(json.dumps(case["main"]).replace('"$HELP"', json.dumps(HELP)))


class SameAsBeforeTest(unittest.TestCase):
    maxDiff = None

    def test_every_reply_and_notice_is_what_main_sent(self):
        for case in CASES:
            with self.subTest(case["name"]):
                self.assertEqual(run(case["event"], **case.get("state", {})), main_did(case))

    def test_a_command_is_answered_without_a_request(self):
        """The comparison above can't pass by both sides staying silent."""
        for case in CASES:
            calls, answer = case["main"]["calls"], case["main"]["answer"]
            with self.subTest(case["name"]):
                if "follow_up_chat_id" in case["event"]:
                    self.assertEqual(([method for method, _ in calls], answer), (["sendMessage"], None))
                    continue
                self.assertEqual(answer["body"]["method"], "sendMessage")
                self.assertEqual(len(calls), 2 if case["name"] == "/tasks in three parts" else 0)

    def test_the_parts_of_a_long_list_fit_and_keep_their_order(self):
        did = run(message("/tasks"), tasks_listed=40)
        parts = [params for _, params in did["calls"]] + [did["answer"]["body"]]
        self.assertEqual(len(parts), 3)
        text = "\n\n".join(part["text"] for part in parts)
        for n in range(40):
            self.assertEqual(text.count(f"· t{n:04x} ·"), 1)
        self.assertEqual(sorted(text.index(f"· t{n:04x} ·") for n in range(40)),
                         [text.index(f"· t{n:04x} ·") for n in range(40)])
        self.assertTrue(all(len(part["text"].encode("utf-16-le")) // 2 <= 4000 for part in parts))
        self.assertEqual(["entities" in part for part in parts], [True, False, False], "one title, on the first part")


if __name__ == "__main__":
    unittest.main()
