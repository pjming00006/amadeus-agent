"""The wake bot's Telegram webhook, end to end: what each update or webhook check does, recorded before the Bot API
client and the webhook moved out of handler.py into telegram_bot.py.

tests/fixtures/wake_bot_telegram.json holds one case per update: a request with the wrong secret, a message, two
commands, one owner tap and one refusal per CALLBACKS prefix, group taps (one that queues the group observation,
one under a card a chat posted, which doesn't), an unknown prefix, a handler that raises, a tap under a message the
adapter can't parse (it still gets its plain "tap" event), a tap whose callback data isn't text (rejected before any
activity), and the async webhook check with an old and a current allowed_updates list. "main" is what the Lambda did for it at main 975f800, before
the move. "log" lists every Bot API request (its HTTP method, headers and body exactly as sent) and its answer,
chat-queue body (the exact JSON sent), activity event, host start, self-invocation, deploy build, SSM and scheduler
call, in order; "answer" is the Lambda's whole result, its body the exact text returned. Both must stay equal: a
change meant to alter what an update does edits its case.

Owner taps for task and settings: the task card cancels a stored task; the settings card is a settings tap from the
owner whose request is no longer pending (the store has none), so it ends at the handler's own check.

The four chat-prefix cases were usage-limit Continue with / Wait taps; when the chat began to switch profile by itself
and those buttons went away, they were replaced by the same four situations with a job card's Retry tap (owner, someone
else, in a group, in a group under a chat's card) and recorded from that change.

The two routes cases show a neutral profile name (alt); routes owner's approval hash and signature were recorded again
for that text.
"""

import contextlib
import io
import itertools
import json
import os
import types
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest import mock

import support

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()

FIXTURE = support.ROOT / "tests/fixtures/wake_bot_telegram.json"
HOOK = {"X-Telegram-Bot-Api-Secret-Token": "s3cret"}
BOT = "https://api.telegram.org/botT0KEN/"
NOW = 1765513800.5  # 2026-12-12 04:30:00.5 UTC
REPO_PATH = "/bot/repo-proposals"
h = None


def setUpModule():
    # Imported here, after discovery: test_wake_bot_deploy imports handler with its own fake boto3.
    global h
    import handler
    h = handler


class NotFound(Exception):
    pass


class Scheduler:
    """EventBridge Scheduler over a dict of schedules; every call goes to the log."""

    exceptions = types.SimpleNamespace(ResourceNotFoundException=NotFound, ValidationException=ValueError)

    def __init__(self, log, schedules):
        self.log, self.schedules = log, {s["Name"]: s for s in schedules}

    def get_paginator(self, name):
        self.log.append(["scheduler", name])
        return types.SimpleNamespace(paginate=lambda GroupName: [{"Schedules": [{"Name": n} for n in self.schedules]}])

    def get_schedule(self, Name, GroupName):
        self.log.append(["scheduler", "get_schedule", Name])
        if Name not in self.schedules:
            raise NotFound(Name)
        return self.schedules[Name]

    def delete_schedule(self, Name, GroupName):
        self.log.append(["scheduler", "delete_schedule", Name])
        if Name not in self.schedules:
            raise NotFound(Name)
        del self.schedules[Name]

    def update_schedule(self, **kw):
        self.log.append(["scheduler", "update_schedule", kw["Name"]])
        self.schedules[kw["Name"]] = kw


class SSM(support.FakeSSM):
    def __init__(self, log, params):
        super().__init__(params)
        self.log = log

    def get_parameter(self, Name, **kw):
        self.log.append(["ssm", "get_parameter", Name])
        return super().get_parameter(Name, **kw)

    def delete_parameter(self, Name):
        self.log.append(["ssm", "delete_parameter", Name])
        return super().delete_parameter(Name)


def run(update=None, event=None, headers=HOOK, host="running", queue=True, queue_error=False, key="ok",
        webhook=None, schedules=(), params=None):
    """One webhook update (or one direct invocation: event) -> {"log": every effect in order, "answer": the
    Lambda's whole result}. key: the approval key "ok", absent (None) or "raise" (its SSM read fails). webhook:
    the allowed_updates getWebhookInfo reports. Any request that isn't to the Bot API fails the test."""
    import activity_event
    import deploy
    import eventbridge_schedules
    import settings_runtime
    import telegram_cards
    from ra_common.user_settings import Store
    log = []

    def urlopen(request, timeout=None):
        assert request.full_url.startswith(BOT), request.full_url
        method = request.full_url.removeprefix(BOT)
        if method == "getWebhookInfo":
            answer = {"ok": True, "result": {"url": "https://fn.example/telegram", "allowed_updates": webhook}}
        elif method in ("setWebhook", "answerCallbackQuery"):
            answer = {"ok": True, "result": True}
        else:
            answer = {"ok": True, "result": {"message_id": 9}}
        # Raw, as sent: the method, the headers urllib sends with it and the body bytes (decoded only to text).
        log.append(["bot", method, request.get_method(), dict(request.header_items()), request.data.decode(),
                    answer])
        return io.BytesIO(json.dumps(answer).encode())

    def send_message(QueueUrl, MessageBody):
        if queue_error:
            raise OSError("SQS down")
        log.append(["sqs", QueueUrl, MessageBody])

    def instance():
        if host == "broken":
            raise RuntimeError("EC2 down")
        # Relative to the real clock, which /status reads for "Up".
        launched = datetime.now(timezone.utc) - timedelta(hours=3, minutes=5, seconds=20)
        return {"State": {"Name": host}, "LaunchTime": launched}

    def ssm_value(name):
        if key == "raise":
            raise RuntimeError("SSM down")
        return "ab" * 32 if key == "ok" and name.endswith("/email-approval-key") else None

    def client(name):
        assert name == "codebuild", name
        return types.SimpleNamespace(start_build=lambda **kw: log.append(["build", kw]) or {"build": {"id": "b:1"}})

    ec2 = types.SimpleNamespace(start_instances=lambda InstanceIds: log.append(["start", InstanceIds]))
    ids = (f"t_{n:016x}" for n in itertools.count(1))
    nonces = (f"{n:032x}" for n in itertools.count(1))
    patches = {"CHAT_QUEUE_URL": "https://sqs/q" if queue else "", "ALLOWED_USER_IDS": {"42", "43"},
               "allowed_user_ids": lambda: ["42", "43"], "HOST_LABEL": "agent host",
               "OPEN_URL": "https://claude.ai/code", "IDLE_STOP_MINUTES": 0,
               "secret": {"telegram-webhook-secret": "s3cret", "telegram-bot-token": "T0KEN"}.get,
               "recheck_secret": lambda name: None, "ssm_value": ssm_value, "ssm": SSM(log, params or {}),
               "sqs": types.SimpleNamespace(send_message=send_message), "INSTANCE_ID": "i-test", "ec2": ec2,
               "instance": instance, "invoke_self": lambda payload: log.append(["invoke", payload])}
    environ = {k: v for k, v in os.environ.items() if k != "AWS_LAMBDA_FUNCTION_NAME"}
    with mock.patch.multiple(h, **patches), mock.patch.object(h.activity, "new_trace_id", lambda: next(ids)), \
            mock.patch.object(h.activity, "write", lambda event: log.append(["activity", event])), \
            mock.patch.object(activity_event, "now_ts", lambda: "2026-12-12T04:30:00Z"), \
            mock.patch.object(h.time, "time", lambda: NOW), \
            mock.patch("secrets.token_hex", lambda n=None: next(nonces)), \
            mock.patch.object(urllib.request, "urlopen", urlopen), \
            mock.patch.object(telegram_cards, "webhook_secret_now", lambda: "s3cret"), \
            mock.patch.object(deploy, "DEPLOY_PROJECT", "deployer"), \
            mock.patch.object(deploy, "boto3", types.SimpleNamespace(client=client)), \
            mock.patch.object(eventbridge_schedules, "sched", Scheduler(log, schedules)), \
            mock.patch.object(eventbridge_schedules, "_migrated", []), \
            mock.patch.object(settings_runtime, "store", return_value=Store(None, None, {"timezone": "UTC"})), \
            mock.patch.dict(os.environ, {**environ, "REPO_PROPOSALS_PATH": REPO_PATH}, clear=True), \
            contextlib.redirect_stdout(io.StringIO()):
        if event is None:
            event = {"rawPath": "/telegram", "headers": headers, "body": json.dumps(update)}
        answer = h.handler(event, None)
    return {"log": log, "answer": answer}


def replay(case):
    return run(case.get("update"), case.get("event"), **case.get("state", {}))


class SameAsBeforeTest(unittest.TestCase):
    maxDiff = None

    def test_every_update_does_what_main_did(self):
        for case in json.loads(FIXTURE.read_text()):
            with self.subTest(case["name"]):
                # The baseline fake returned a Message for every method. Callbacks return a Boolean.
                for entry in case["main"]["log"]:
                    if entry[:2] == ["bot", "answerCallbackQuery"]:
                        entry[-1] = {"ok": True, "result": True}
                self.assertEqual(replay(case), case["main"])

    def test_the_cases_cover_every_prefix_both_ways(self):
        """An owner tap and a refused one for each CALLBACKS prefix, so the comparison can't pass by both sides
        doing nothing; and the cases the move has to keep (observation, fallback event, webhook check)."""
        cases = json.loads(FIXTURE.read_text())
        taps = [c for c in cases if "callback_query" in (c.get("update") or {})]
        for prefix in h.CALLBACKS:
            mine = [c for c in taps if str(c["update"]["callback_query"]["data"]).split(":", 1)[0] == prefix]
            actors = {e[1]["actor"] for c in mine for e in c["main"]["log"] if e[0] == "activity"}
            outcomes = {e[1]["outcome"] for c in mine for e in c["main"]["log"] if e[0] == "activity"}
            with self.subTest(prefix):
                self.assertIn("owner", actors)
                self.assertIn("refused", outcomes)
        effects = [e for c in cases for e in c["main"]["log"]]
        queued = [json.loads(e[2]) for e in effects if e[0] == "sqs"]
        events = [e[1] for e in effects if e[0] == "activity"]
        self.assertIn("observe", {body.get("group_card_event") for body in queued})
        self.assertIn(("tap", "noop"), {(e["action"], e["outcome"]) for e in events})
        self.assertIn("setWebhook", {e[1] for e in effects if e[0] == "bot"})
        self.assertIn(401, {(c["main"]["answer"] or {}).get("statusCode") for c in cases})
        self.assertIn({"statusCode": 200, "headers": {"Content-Type": "text/plain; charset=utf-8"}, "body": "error"},
                      [c["main"]["answer"] for c in cases])

if __name__ == "__main__":
    unittest.main()
