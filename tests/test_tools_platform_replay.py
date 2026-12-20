"""The agent's own chat tools, end to end: what agent-tasks asks the wake-bot Lambda for, what the Lambda answers, and
which chat tg-send delivers to. Recorded before the chat platform travelled with the chat (RA_PLATFORM, the requests'
"platform" field, the Lambda's and tg-send's adapter choice), so that change can't move anything for Telegram.

tests/fixtures/tools_platform.json holds, per case:
- agent_tasks: an action x the turn's chat (RA_CHAT_ID private, group or unset) x --chat given or not. "requests":
  each request agent-tasks sends to the Lambda as it built it (a signed one without root's stamp: v, origin_kind, exp,
  nonce, sig, trace_id), "answers": the Lambda's answer to each (src/tasks.py handle_request with a fake Scheduler
  and a fake Telegram Bot API: two groups, one migrated to a supergroup, the owner's private chat), "bot": the Bot
  API calls those answers took (method, chat), "exit": agent-tasks' exit code. agent-tasks' own printed text is not
  kept (its wording may change).
- tg_send: the turn's chat -> the Bot API upload tg-send made (method, chat, field).

Every case also runs with RA_PLATFORM=telegram added where RA_CHAT_ID is set (what a Telegram turn sets) and must
give the same record. The only change the fixture may show after it was recorded is the "platform" field.

Record: RECORD_TOOLS_PLATFORM=1 make test T=tests/test_tools_platform_replay.py (writes the fixture, then fails).
"""

import contextlib
import io
import itertools
import json
import os
import pathlib
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

import support
from botocore.exceptions import ClientError

support.add_wake_bot_src()
for _k, _v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(_k, _v)
support.stub_boto3()
import chats
import eventbridge_schedules
import tasks
import telegram_bot
from chat import chat_titles, telegram_notices
from test_wake_bot_tasks import FakeScheduler

FIXTURE = support.ROOT / "tests/fixtures/tools_platform.json"
RECORD = os.environ.get("RECORD_TOOLS_PLATFORM") == "1"
LA = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 11, 24, 18, 28, tzinfo=LA)  # a Tuesday evening
OWNER = "42"
STAMP = ("v", "origin_kind", "exp", "nonce", "sig", "trace_id")  # root's fields (ra_common.signed.TASK_STAMP)
GROUPS = {-1009: "Team", -1008: "Team 2"}
MOVED = {-1007: -1008}  # a group that became a supergroup
NOT_FOUND = {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}

ENVS = {"private": {"RA_CHAT_ID": OWNER, "RA_USER_ID": OWNER, "RA_CONV_ID": "a1b2c3d4"},
        "group": {"RA_CHAT_ID": "-1009", "RA_USER_ID": OWNER, "RA_CONV_ID": "b2c3d4e5"},
        "unset": {}}
AT = ["--at", "2026-11-25 09:00", "--summary", "Wed Nov 25, 09:00"]
ACTIONS = {
    "create": ["create", *AT, "--prompt", "Check the build"],
    "create-todo": ["create", "--todo", *AT, "--prompt", "Call the dentist"],
    "create-chat-private": ["create", *AT, "--prompt", "Check the build", "--chat", "private"],
    "create-chat-title": ["create", *AT, "--prompt", "Check the build", "--chat", "Team"],
    "create-chat-id": ["create", *AT, "--prompt", "Check the build", "--chat", "-1009"],
    "create-chat-old-id": ["create", *AT, "--prompt", "Check the build", "--chat", "-1007"],
    "create-chat-unknown": ["create", *AT, "--prompt", "Check the build", "--chat", "Nowhere"],
    "followup": ["followup", "--in", "2d", "--reason", "Hotel reply", "--prompt", "Check mail for the hotel"],
    "edit": ["edit", "t0001", "--effort", "low"],
    "cancel": ["cancel", "t0002"],
    "move": ["move", "t0001"],
    "list": ["list"],
    "chats": ["chats"],
}
SENDS = {"owner": {"RA_CHAT_ID": OWNER}, "second-owner": {"RA_CHAT_ID": "43"}, "group": {"RA_CHAT_ID": "-1009"},
         "unset": {}}

agent_tasks = support.load_tool("agent-tasks")
tg_send = support.load_tool("tg-send")


def chat_key(chat):
    text = str(chat) if chat is not None else ""
    return int(text) if text.lstrip("-").isdigit() else text


class BotAPI:
    """The Lambda's telegram_bot.telegram_api: groups GROUPS (the owner is a member), MOVED (old -> new id, refused
    like Telegram refuses a migrated group), the owner's private chat; everything else is "chat not found"."""

    def __init__(self):
        self.calls = []
        self.messages = itertools.count(1)

    def __call__(self, method, **params):
        chat = chat_key(params.get("chat_id"))
        self.calls.append([method, params.get("chat_id")])
        if chat in MOVED and method in ("getChat", "getChatMember", "sendMessage"):
            return {"ok": False, "error_code": 400, "description": "Bad Request: group chat was upgraded to a "
                    "supergroup chat", "parameters": {"migrate_to_chat_id": MOVED[chat]}}
        if method == "getChat":
            if chat in GROUPS:
                return {"ok": True, "result": {"id": chat, "type": "supergroup", "title": GROUPS[chat]}}
            return {"ok": True, "result": {"id": chat, "type": "private"}} if str(chat) == OWNER else NOT_FOUND
        if method == "getChatMember":
            if chat not in GROUPS:
                return NOT_FOUND
            status = "member" if str(params.get("user_id")) == OWNER else "left"
            return {"ok": True, "result": {"status": status}}
        if method == "sendMessage":
            if chat not in GROUPS and str(chat) != OWNER:
                return NOT_FOUND
            return {"ok": True, "result": {"message_id": next(self.messages), "date": int(NOW.timestamp()),
                                           "chat": {"id": chat}}}
        return {"ok": True, "result": True}


class S3:
    """The activity bucket for settings_runtime's admission lease and task_settings (edit's proposal): conditional
    writes as S3 does them."""

    def __init__(self):
        self.objects, self.etags = {}, itertools.count(1)

    def list_objects_v2(self, Prefix, **_):
        return {"Contents": [{"Key": k} for k in self.objects if k.startswith(Prefix)]}

    def get_object(self, Key, **_):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        body, etag = self.objects[Key]
        return {"Body": io.BytesIO(body), "ETag": etag}

    def put_object(self, Key, Body, IfMatch=None, IfNoneMatch=None, **_):
        previous = self.objects.get(Key)
        if (previous and IfNoneMatch) or (IfMatch and (not previous or IfMatch != previous[1])):
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = (Body if isinstance(Body, bytes) else str(Body).encode(), f"e{next(self.etags)}")
        return {"ETag": self.objects[Key][1]}


def token_hex():
    """secrets.token_hex (tasks' pysecrets, task_settings', root's nonce), counting per length: task ids t0001, t0002,
    ... in creation order."""
    counters = {}

    def make(n=16):
        counters[n] = counters.get(n, 0) + 1
        return f"{counters[n]:0{2 * n}x}"
    return make


@contextlib.contextmanager
def lambda_world():
    """A fresh Scheduler with three live tasks (t0001 -> the owner's private chat, t0002 -> "Team", t0003 -> the
    migrated group's old id) and the fake Bot API. -> the BotAPI."""
    bot = BotAPI()
    with mock.patch.object(eventbridge_schedules, "sched", FakeScheduler(lambda: NOW)), \
            mock.patch.object(tasks, "TZ_NAME", "America/Los_Angeles"), \
            mock.patch.object(tasks, "now_local", lambda: NOW), \
            mock.patch.object(tasks, "now_utc", lambda: tasks.utc(NOW)), \
            mock.patch.object(tasks.pysecrets, "token_hex", token_hex()), \
            mock.patch.object(tasks.email_approval, "approval_key", lambda: support.SIGN_KEY), \
            mock.patch.object(tasks.activity, "BUCKET", "test"), \
            mock.patch.object(tasks.activity, "s3", return_value=S3()), \
            mock.patch.object(telegram_bot, "telegram_api", bot):
        for chat, summary in ((42, "Daily check"), (-1009, "Team digest"), (-1007, "Old team digest")):
            tasks.create(chats.Destination("telegram", chat), OWNER, f"{summary}: report", summary,
                         "cron(0 9 * * ? *)", enabled=True)
        bot.calls.clear()
        yield bot


@contextlib.contextmanager
def host_world(env):
    """agent-tasks' host side: HOME with the bridge's chat state (the groups it saw), no chat_titles state."""
    with tempfile.TemporaryDirectory() as home:
        state = pathlib.Path(home) / ".local/state/remote-agent"
        state.mkdir(parents=True)
        (state / "telegram-chats.json").write_text(json.dumps({"-1009": {}, "-1011": {}, OWNER: {}}))
        clean = {k: v for k, v in os.environ.items() if not k.startswith("RA_") or k in ("RA_TRACES", "RA_ROOT")}
        with mock.patch.dict(os.environ, dict(clean, HOME=home, **env), clear=True), \
                mock.patch.object(chat_titles, "STATE", pathlib.Path(home) / "titles.json"), \
                mock.patch.object(chat_titles, "_client", []):
            yield


def run_agent_tasks(argv, env):
    """One agent-tasks run against the fake Lambda -> its record (requests, answers, bot, exit)."""
    record = {"requests": [], "answers": [], "bot": []}

    class Lam:
        def invoke(self, FunctionName, Payload):
            req = json.loads(Payload)["task_request"]
            record["requests"].append({k: v for k, v in req.items() if "sig" not in req or k not in STAMP})
            answer = json.loads(json.dumps(tasks.handle_request(req)))
            record["answers"].append(answer)
            return {"Payload": io.BytesIO(json.dumps(answer).encode())}

    cfg = {"telegram_user_ids": [OWNER], "function_name": "bot"}
    with lambda_world() as bot, host_world(env), \
            mock.patch.object(agent_tasks.host_config, "chat_config", lambda *a, **k: cfg), \
            mock.patch.object(agent_tasks.host_config, "env_file_defaults", lambda: None), \
            mock.patch.object(agent_tasks.host_config, "aws_client", lambda name, **kw: Lam()), \
            mock.patch.object(agent_tasks.turn_record, "current", lambda *a: None), \
            mock.patch("time.time", lambda: NOW.timestamp()), \
            mock.patch.object(sys, "argv", ["agent-tasks", *argv]), mock.patch("sys.stdout", io.StringIO()):
        try:
            record["exit"] = agent_tasks.main()
        except SystemExit as e:
            record["exit"] = f"exit:{e.code}"
        record["bot"] = bot.calls
    return record


class Uploader:
    def __init__(self):
        self.calls = []

    def upload(self, method, chat_id, field, filename, data, mime, caption=None):
        self.calls.append([method, chat_id, field])
        return {"ok": True, "result": {"message_id": 7}}


def run_tg_send(env):
    """tg-send with the Telegram adapter's Bot API faked -> [method, chat, field] of each upload, or the refusal."""
    up = Uploader()
    cfg = {"telegram_user_ids": [OWNER, "43"], "bot_token_parameter": "/x/token"}
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(telegram_notices.host_config, "aws_client"), \
            mock.patch.object(telegram_notices.host_config, "chat_config", return_value=cfg), \
            mock.patch.object(telegram_notices, "telegram_channel",
                              return_value=telegram_notices.TelegramNotices(up, cfg)), \
            mock.patch.object(tg_send.host_config, "env_file_defaults", lambda: None):
        path = pathlib.Path(d) / "report.pdf"
        path.write_bytes(b"%PDF-1.4 hello")
        try:
            tg_send.send(str(path), environ=dict(env))
        except tg_send.Refused as e:
            return {"refused": str(e)}
    return {"sent": up.calls}


def with_platform(env):
    """env as a Telegram turn sets it now: RA_PLATFORM next to RA_CHAT_ID."""
    return dict(env, RA_PLATFORM="telegram") if env.get("RA_CHAT_ID") else None


def record_all():
    out = {"agent_tasks": [], "tg_send": []}
    for (action, argv), (where, env) in itertools.product(ACTIONS.items(), ENVS.items()):
        out["agent_tasks"].append(dict(case=f"{action}/{where}", env=env, argv=argv, **run_agent_tasks(argv, env)))
    for where, env in SENDS.items():
        out["tg_send"].append(dict(case=where, env=env, **run_tg_send(env)))
    return out


class ToolsPlatformReplayTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        if RECORD:
            FIXTURE.write_text(json.dumps(record_all(), indent=1, ensure_ascii=False) + "\n")
        cls.fixture = json.loads(FIXTURE.read_text())

    def test_not_recording(self):
        self.assertFalse(RECORD, "fixture written; run again without RECORD_TOOLS_PLATFORM")

    def test_agent_tasks_requests_and_lambda_answers(self):
        cases = self.fixture["agent_tasks"]
        self.assertEqual(len(cases), len(ACTIONS) * len(ENVS))
        for case in cases:
            want = {k: case[k] for k in ("requests", "answers", "bot", "exit")}
            for env in filter(None, (case["env"], with_platform(case["env"]))):
                with self.subTest(case=case["case"], platform=env.get("RA_PLATFORM")):
                    self.assertEqual(json.loads(json.dumps(run_agent_tasks(case["argv"], env))), want)

    def test_tg_send_destination(self):
        cases = self.fixture["tg_send"]
        self.assertEqual(len(cases), len(SENDS))
        for case in cases:
            want = {k: case[k] for k in ("sent", "refused") if k in case}
            for env in filter(None, (case["env"], with_platform(case["env"]))):
                with self.subTest(case=case["case"], platform=env.get("RA_PLATFORM")):
                    self.assertEqual(run_tg_send(env), want)


if __name__ == "__main__":
    unittest.main()
