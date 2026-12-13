"""The "done" check of the chat-platform-neutral plan: a made-up platform, fakechat (tests/fakechat.py), taken from a
chat message to a scheduled task's result through the real neutral code of the wake-bot Lambda and the host bridge,
with every Telegram module's send path patched to raise.

One process holds both sides (the Lambda's src/ and the host's lib/ have no module names in common). What is fake:
- the platform (tests/fakechat.py: inbound events, the chats and cards adapters, taps, the host's turn channel),
- SQS (Queue: the body handler.py sends is what the host Bridge receives), EC2 (always running),
- the scheduler (Store, behind schedule_store's port) and the clock (Clock: real time, moved forward to fire),
- the agent (Agent: accounts.start_chat; turn_core._run_agent is real, so the env it gets is the turn's). On the turn
  that asks for a reminder it runs the real host/bin/agent-tasks with that env, root's signature is the tests' key
  (support._sign), and its lambda:Invoke goes to handler.handler,
- the activity bucket (S3 from test_tools_platform_replay), as the replay tests fake it.

test_message_to_result's steps (a-h) are the plan's done check. Each coupling in COUPLINGS (also listed in
docs/architecture/chat-channels.md, "Couplings left") is a step that can only pass through Telegram code today, and has
two tests: test_<name>_today, an ordinary test that runs the step's prerequisites and asserts the exact symptom the
coupling causes now, and test_<name>, which asserts what the step should do and is expected to fail only with that
symptom (coupling(): any other failure, a prerequisite's included, fails it). Fixing a coupling makes the first fail
(the symptom is gone) and the second an unexpected success: move the step into the done check then.
"""

import contextlib
import copy
import dataclasses
import functools
import inspect
import io
import json
import os
import pathlib
import _socket
import socket
import sys
import tempfile
import threading
import time
import traceback
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest import mock

import support

support.add_wake_bot_src()
for _k, _v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(_k, _v)
support.stub_boto3()
import cards  # noqa: E402
import chats  # noqa: E402
import eventbridge_schedules  # noqa: E402
import handler as h  # noqa: E402
import schedule_store  # noqa: E402
import tasks  # noqa: E402
import telegram_bot  # noqa: E402
import telegram_cards  # noqa: E402
import telegram_chats  # noqa: E402
from ra_common import instance_switches  # noqa: E402
from chat import chat_bridge  # noqa: E402
from chat import telegram_api, telegram_notices, turn_core as tb  # noqa: E402

import fakechat  # noqa: E402
import turn_replay  # noqa: E402
from test_tools_platform_replay import S3, agent_tasks  # noqa: E402

OWNER, OTHER, STRANGER = "7001", "7002", "7999"  # digits: the owner check still int()s the id (COUPLINGS["owner"])
WAIT = 20

# file:line (on main c3b6552) of what each coupling waits on, and the step it blocks.
COUPLINGS = {
    "firing_platform": "f) a fired task's queue body names no platform: handler.py:601-608 queues the task's bare "
                       "chat_id, so the host can't tell which platform the task belongs to",
    "bridge_one_channel": "f) the host bridge has one channel (chat_bridge.py:68): a fired task is delivered on "
                          "whichever platform the bridge runs, whatever platform its body names",
    "owner": "e) only a numeric owner id can confirm: email_approval.py:142 owner_chat() is int(ALLOWED_USER_IDS[0])",
    "refusal": "a) a message from a user who isn't allowed is answered on Telegram: inbound_rules.py:47 answers the "
               "bare chat id, which cards.py reads as a Telegram chat",
    "waking_note": "a) the waking note (host not running yet) is answered on Telegram: inbound_rules.py:97 answers "
                   "the bare chat id, which cards.py reads as a Telegram chat",
    "switch": "c) agent-tasks refuses every platform when Telegram is switched off: host/bin/agent-tasks:332 "
              "policy.require_telegram()",
}


class TelegramCalled(AssertionError):
    pass


TELEGRAM = []  # every Telegram send path the code under test reached (step h), recorded before it raises
SENT = []      # the same calls with their arguments: (name, args, kwargs)
NETWORK = []   # every socket call it made (step h), recorded before it raises


def telegram_raises(name):
    def run(*args, **kwargs):
        TELEGRAM.append(name)
        SENT.append((name, args, kwargs))
        raise TelegramCalled(f"{name} was called")
    return run


def no_network(name):
    def run(*args, **kwargs):
        NETWORK.append(name)
        raise TelegramCalled(f"socket {name} was called")
    return run


class Clock:
    """The Lambda's clock (tasks.now_utc / now_local, the platform's message dates): real time, moved forward by
    jump() to fire a task (signing reads the real clock, so nothing is moved before then)."""

    def __init__(self):
        self.offset = timedelta()

    def now(self):
        return datetime.now(timezone.utc) + self.offset

    def jump(self, to):
        self.offset = to - datetime.now(timezone.utc)


class Store:
    """schedule_store's port: schedules in memory, created / modified from the clock."""

    def __init__(self, clock):
        self.clock, self.items = clock, {}

    def list_ids(self):
        return list(self.items)

    def list_all(self):
        return [copy.deepcopy(s) for s in self.items.values()]

    def get(self, schedule_id):
        if schedule_id not in self.items:
            raise schedule_store.NotFound(schedule_id)
        return copy.deepcopy(self.items[schedule_id])

    def create(self, schedule, description=""):
        if schedule.id in self.items:
            raise schedule_store.Rejected(f"{schedule.id} exists")
        now = self.clock.now()
        self.items[schedule.id] = dataclasses.replace(copy.deepcopy(schedule), created=now, modified=now)

    def update(self, schedule_id, *, enabled=None, task=None):
        s = self.get(schedule_id)
        change = {"modified": self.clock.now()}
        if enabled is not None:
            change["enabled"] = enabled
        if task is not None:
            change["task"] = copy.deepcopy(task)
        self.items[schedule_id] = dataclasses.replace(s, **change)

    def delete(self, schedule_id):
        if self.items.pop(schedule_id, None) is None:
            raise schedule_store.NotFound(schedule_id)


class Queue:
    """SQS for both sides: send_message (handler.py) and receive / delete (the host Bridge)."""

    def __init__(self):
        self.bodies, self.waiting, self.lock = [], [], threading.Lock()

    def send_message(self, QueueUrl, MessageBody, **_):
        with self.lock:
            n = len(self.bodies) + 1
            self.bodies.append(json.loads(MessageBody))
            self.waiting.append({"MessageId": f"q{n}", "ReceiptHandle": f"r{n}", "Body": MessageBody,
                                 "Attributes": {"SentTimestamp": str(int(time.time() * 1000) + n)}})
        return {"MessageId": f"q{n}"}

    def receive_message(self, **_):
        with self.lock:
            batch, self.waiting = self.waiting, []
        return {"Messages": batch}

    def delete_message(self, **_):
        pass


class EC2:
    """The host's state as the Lambda sees it (running, unless a test says otherwise)."""

    def __init__(self):
        self.state = "running"

    def describe_instances(self, InstanceIds):
        return {"Reservations": [{"Instances": [{"State": {"Name": self.state}}]}]}


class Lambda:
    """host_config.aws_client("lambda") for agent-tasks: lambda:Invoke runs the wake bot's handler."""

    def __init__(self, requests):
        self.requests = requests

    def invoke(self, FunctionName, Payload):
        event = json.loads(Payload)
        self.requests.append(event["task_request"])
        answer = h.handler(event, None)
        return {"Payload": io.BytesIO(json.dumps(answer).encode())}


class Process:
    """The provider process accounts.start_chat would start: communicate() runs the agent with the turn's env."""

    pid, stdin, stdout, stderr = 999999, None, None, None

    def __init__(self, agent, env):
        self.agent, self.env, self.returncode = agent, env, None

    def communicate(self, data=None, timeout=None):
        reply = self.agent(data or "", self.env)
        self.returncode = 0
        return json.dumps({"session_id": f"s-{self.agent.turns}", "text": reply}) + "\n", ""

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class Agent:
    """The scripted agent: asked for a reminder, it runs agent-tasks create (the real tool, in this process, with
    the turn's environment) and says what it did; on a scheduled task's turn it reports the build."""

    def __init__(self, world):
        self.world, self.turns, self.envs, self.requests, self.tool_out = world, 0, [], [], []

    def start(self, agent, account, session, extra, *args, **kwargs):
        env = {k: str(v) for k, v in extra.items() if v is not None}
        return Process(self, env)

    def __call__(self, prompt, env):
        self.turns += 1
        self.envs.append(env)
        if env.get("RA_TASK_KIND") == "task":
            return "The build is green."
        if "remind me" in prompt.lower():
            out = self.agent_tasks(env, "create", "--at", self.world.at.strftime("%Y-%m-%d %H:%M"),
                                   "--summary", self.world.at.strftime("%a %b %-d, %H:%M"),
                                   "--prompt", "Check the build and report")
            return f"I set it up ({out.get('id')}): tap Confirm." if out.get("ok") else f"No: {out.get('error')}"
        return "Hello from the agent."

    def agent_tasks(self, env, *argv):
        cfg = {"telegram_user_ids": [self.world.owner], "function_name": "wake-bot"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(agent_tasks.host_config, "chat_config", lambda *a: cfg), \
                mock.patch.object(agent_tasks.host_config, "env_file_defaults", lambda: None), \
                mock.patch.object(agent_tasks.host_config, "aws_client", lambda name: Lambda(self.requests)), \
                mock.patch.object(agent_tasks.turn_record, "current", lambda *a: None), \
                mock.patch.object(sys, "argv", ["agent-tasks", *argv]), contextlib.redirect_stdout(out):
            agent_tasks.main()
        answer = json.loads(out.getvalue())
        self.tool_out.append(answer)
        return answer


def telegram_send_paths():
    """(target, attribute) of every Telegram send path, on both sides: the Bot API calls, the webhook response
    that carries one (telegram_bot.webhook_call), urlopen, and every function of the Telegram adapters."""
    paths = [(telegram_bot, "telegram_api"), (telegram_bot, "webhook_call"), (urllib.request, "urlopen")]
    assert telegram_api.urllib.request is urllib.request and telegram_bot.urllib.request is urllib.request
    for module in (telegram_cards, telegram_chats):
        paths += [(module, name) for name, f in vars(module).items()
                  if inspect.isfunction(f) and f.__module__ == module.__name__]
    for cls in (telegram_api.Telegram, telegram_notices.TelegramNotices):
        paths += [(cls, name) for name, f in vars(cls).items() if inspect.isfunction(f) and name != "__init__"]
    return paths


SOCKET_CALLS = ("connect", "connect_ex", "send", "sendall", "sendto", "sendmsg", "sendfile")
RESOLVER = ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "getnameinfo")
INTERNET = (socket.AF_INET, socket.AF_INET6)


def refuse_internet(where, family, fileno):
    """The one check of both socket boundaries: a new internet socket (or the default family, AF_INET) is recorded
    and refused before the real constructor runs, so no socket is opened; a local one (AF_UNIX) is allowed."""
    if fileno is None and (family == -1 or family in INTERNET):
        NETWORK.append(f"{where}({'AF_INET6' if family == socket.AF_INET6 else 'AF_INET'})")
        raise TelegramCalled("an internet socket was created")


def no_internet_sockets(real_init):
    """socket.socket.__init__ behind refuse_internet."""
    def init(sock, family=-1, type=-1, proto=-1, fileno=None):
        refuse_internet("socket", family, fileno)
        real_init(sock, family, type, proto, fileno)
    return init


def no_internet_raw_sockets(base):
    """_socket.socket (socket.SocketType), the C type socket.socket is built on, behind refuse_internet. socket.py's
    own __init__ calls _socket.socket.__init__ on a socket.socket, so this one calls base's explicitly."""
    class Socket(base):
        def __init__(self, family=-1, type=-1, proto=-1, fileno=None):
            refuse_internet("_socket.socket", family, fileno)
            base.__init__(self, family, type, proto, fileno)
    Socket.__name__ = Socket.__qualname__ = base.__name__
    return Socket


def guard_transport(stack):
    """For the life of stack, every Telegram send path, every new internet socket, every socket send or connect and
    every call to the system resolver (socket's and _socket's) raises, recorded first: step h asserts the records
    are empty, so a call the code under test catches still fails the check."""
    TELEGRAM.clear()
    SENT.clear()
    NETWORK.clear()
    for target, name in telegram_send_paths():
        stack.enter_context(mock.patch.object(target, name, telegram_raises(f"{target.__name__}.{name}")))
    stack.enter_context(mock.patch.object(socket.socket, "__init__", no_internet_sockets(socket.socket.__init__)))
    raw = no_internet_raw_sockets(_socket.socket)
    stack.enter_context(mock.patch.object(_socket, "socket", raw))
    stack.enter_context(mock.patch.object(socket, "SocketType", raw))
    for name in SOCKET_CALLS:
        stack.enter_context(mock.patch.object(socket.socket, name, no_network(name)))
    for module in (socket, _socket):
        for name in ("create_connection", *RESOLVER):
            if hasattr(module, name):
                stack.enter_context(mock.patch.object(module, name, no_network(f"{module.__name__}.{name}")))


def open_sockets():
    """The process's open socket descriptors (Linux /proc)."""
    fds = pathlib.Path("/proc/self/fd")
    found = set()
    for fd in fds.iterdir():
        with contextlib.suppress(OSError):
            if os.readlink(fd).startswith("socket:"):
                found.add(fd.name)
    return found


class OtherChannel(fakechat.Channel):
    """A second made-up platform for the host bridge (its own World): where a turn goes when the bridge runs on it."""

    platform, label = "otherchat", "Otherchat"


class Fixture:
    """The Lambda and the host bridge in one process, on fakechat, with the agent scripted (see the module's doc)."""

    owner, others = OWNER, (OTHER,)

    def setUp(self):
        self.clock = Clock()
        self.world = fakechat.World(self.owner, self.others, clock=lambda: self.clock.now().timestamp())
        self.webhook = fakechat.Webhook(self.world)
        self.store, self.queue, self.agent, self.ec2 = Store(self.clock), Queue(), Agent(self.world), EC2()
        stack = self.stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(tempfile.TemporaryDirectory())

        def swap(target, **values):
            stack.enter_context(mock.patch.multiple(target, **values))

        guard_transport(stack)
        # The Lambda.
        self.world.install(stack)
        allowed = {self.owner, *self.others}
        stack.enter_context(mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": ",".join([self.owner, *self.others])}))
        swap(h, ALLOWED_USER_IDS=allowed, CHAT_QUEUE_URL="q", sqs=self.queue, ec2=self.ec2)
        swap(schedule_store, _adapter=lambda: self.store)
        swap(eventbridge_schedules, migrate_one_time=lambda *a, **k: None)
        swap(tasks, TZ_NAME="UTC", now_utc=self.clock.now, now_local=self.clock.now)
        swap(tasks.email_approval, approval_key=lambda: support.SIGN_KEY)
        swap(tasks.activity, BUCKET="test", s3=mock.Mock(return_value=S3()))
        # The host: turn_replay.offline's settings with the real turn_core._run_agent, and the agent behind
        # accounts.start_chat (the guard above already blocks the Bot API's urlopen).
        self.log = io.StringIO()  # the bridge's log lines: shown when a wait times out
        stack.enter_context(turn_replay.offline(self.home, None, None, log=self.log))
        swap(tb, instructions=lambda *a, **k: "")
        swap(tb.gpu_wake, before_turn=lambda *a, **k: None)
        swap(tb.accounts, saved_gateway_work=lambda *a, **k: False, start_chat=self.agent.start)
        stack.enter_context(mock.patch.object(tb, "NOTICES", tb.NOTICES))  # Bridge sets it
        self.open_bridge(fakechat.Channel(self.world))

    def open_bridge(self, channel):
        """The host's bridge on channel (a turn_channel.TurnChannel), started."""
        self.channel = channel
        self.bridge = chat_bridge.Bridge(channel, self.queue, "q", {self.owner, *self.others}, {}, owner=self.owner)
        self.bridge.start()

    # Driving it.

    def until(self, ready, what):
        end = time.monotonic() + WAIT
        while not ready():
            self.assertLess(time.monotonic(), end, f"timed out waiting for {what}; bridge log:\n"
                            f"{self.log.getvalue()[-3000:]}\nshown: {self.world.messages}")
            time.sleep(0.01)

    def idle(self):
        with self.bridge.cond:
            return not (self.queue.waiting or self.bridge.pending or self.bridge.running
                        or self.bridge.settings_barrier.lanes)

    def run_bridge(self, what):
        """The bridge takes what is queued (the Lambda's activity events too) until nothing waits or runs."""
        def done():
            if self.queue.waiting:
                self.bridge.poll(0)
            return self.idle()
        self.until(done, what)

    def chat_bodies(self):
        """What the Lambda queued for the bridge, its activity events left out."""
        return [b for b in self.queue.bodies if "activity_event" not in b]

    def say(self, text, user=None, chat=None):
        """The user (the owner by default) writes in the chat; the Lambda takes the platform's event."""
        user = user or self.owner
        chat = chat or self.world.dm(user)
        sent = self.world.show(chat, user, "text", text)
        return self.webhook.handle({"user": user, "chat": chat, "text": text, "id": sent.id, "date": sent.at})

    def tap(self, message, label, user=None):
        return self.webhook.handle({"tap": self.world.tap(message, label, user or self.owner)})

    def fire(self, task_id):
        """EventBridge Scheduler's invocation at the task's time."""
        self.clock.jump(self.world.at + timedelta(seconds=5))
        try:
            h.handler({"scheduled_task": {"id": task_id}}, None)
        finally:
            self.clock.offset = timedelta()  # back to real time: root signs with it

    def cards_shown(self):
        return [m for m in self.world.in_chat(self.world.dm(), "lambda") if m.kind == "card"]

    def ask_for_reminder(self):
        """A chat message that makes the agent create a task. -> (queued body, the agent-tasks request, the card)."""
        self.world.at = (self.clock.now() + timedelta(hours=2)).replace(second=0, microsecond=0)
        before = (len(self.chat_bodies()), len(self.agent.requests), len(self.cards_shown()))
        self.assertEqual(self.say("Remind me to check the build"), h.http(200, "ok"))
        self.assertEqual(len(self.chat_bodies()), before[0] + 1)
        body = self.chat_bodies()[-1]
        self.run_bridge("the reminder turn")
        self.assertEqual(len(self.agent.requests), before[1] + 1, self.agent.tool_out)
        self.assertEqual(len(self.cards_shown()), before[2] + 1)
        return body, self.agent.requests[-1], self.cards_shown()[-1]

    def confirmed_task(self):
        """A task created in the chat and confirmed by the owner. -> its id."""
        _, _, card = self.ask_for_reminder()
        task_id = self.agent.tool_out[-1]["id"]
        self.tap(card.id, tasks.BUTTON["confirm"])
        self.assertTrue(self.store.get(task_id).enabled)
        return task_id

    def tearDown(self):
        # A coupling test (expectedFailure) that failed for another reason than its symptom: fail it here, where
        # unittest doesn't expect a failure (see coupling()).
        if getattr(self, "not_the_coupling", None):
            self.fail(self.not_the_coupling)

    def assert_nothing_reached_telegram(self):
        self.assertEqual((TELEGRAM, NETWORK, self.world.unsupported), ([], [], []))


class FakePlatformTest(Fixture, unittest.TestCase):
    maxDiff = None

    def test_message_to_result(self):
        dm = self.world.dm()
        body, req, card = self.ask_for_reminder()

        # a) one queued job with platform fakechat and the chat id
        self.assertEqual(len(self.chat_bodies()), 1)
        self.assertEqual((body["platform"], body["chat_id"], body["user_id"], body["text"]),
                         ("fakechat", dm, OWNER, "Remind me to check the build"))

        # b) the turn's reply in the fake chat (and the agent ran with the turn's platform and chat)
        env = self.agent.envs[0]
        self.assertEqual((env["RA_PLATFORM"], env["RA_CHAT_ID"], env["RA_USER_ID"]), ("fakechat", dm, OWNER))
        answers = [m for m in self.world.in_chat(dm, "host") if m.kind == "answer"]
        task_id = self.agent.tool_out[0]["id"]
        self.assertEqual([m.text for m in answers], [f"I set it up ({task_id}): tap Confirm."])

        # c) the agent-tasks request names the platform, and root's signature covers it
        self.assertEqual((req["action"], req["platform"], req["chat_id"]), ("create", "fakechat", dm))
        self.assertTrue(self.agent.tool_out[0]["ok"], self.agent.tool_out[0])
        for changed in (dict(req, platform="telegram"), {k: v for k, v in req.items() if k != "platform"}):
            with self.assertRaisesRegex(ValueError, "Not signed by the host's root"):
                tasks.verify_signed(changed)

        # d) the Confirm card in the fake chat, with Confirm and Cancel
        self.assertEqual([[a.label for a in row] for row in card.actions],
                         [[tasks.BUTTON["confirm"], tasks.BUTTON["cancel"]]])
        self.assertEqual((card.chat, card.style, card.buttons_removed), (dm, cards.TITLED, False))
        s = self.store.get(task_id)
        self.assertEqual((s.enabled, s.task["platform"], s.task["chat_id"]), (False, "fakechat", dm))

        # g) part 1: another user's Confirm tap is refused; the task stays pending, the card keeps its buttons
        self.tap(card.id, tasks.BUTTON["confirm"], OTHER)
        self.assertFalse(self.store.get(task_id).enabled)
        self.assertEqual((card.buttons_removed, self.world.toasts[-1]), (False, (card.id, OTHER, "Not allowed.")))

        # e) the owner's Confirm tap -> handler.handle_tap: active, still on fakechat, the card finished
        self.tap(card.id, tasks.BUTTON["confirm"])
        s = self.store.get(task_id)
        self.assertEqual((s.enabled, s.task["platform"], s.task["chat_id"]), (True, "fakechat", dm))
        self.assertTrue(card.buttons_removed)
        self.assertEqual(card.results, [f"✅ Confirmed: /cancel {task_id} stops it"])

        # f) it fires: handler.handle_scheduled -> the queue -> the bridge's unattended turn -> the fake chat
        # (the bridge here runs on fakechat only; COUPLINGS "firing_platform" and "bridge_one_channel" are the rest)
        self.fire(task_id)
        fired = self.chat_bodies()[-1]
        self.assertEqual((fired["chat_id"], fired["task"]["id"]), (dm, task_id))
        self.run_bridge("the task's turn")
        env = self.agent.envs[-1]
        self.assertEqual((env["RA_TASK_KIND"], env["RA_PLATFORM"], env["RA_CHAT_ID"]), ("task", "fakechat", dm))
        result = self.world.in_chat(dm, "host")[-1]
        self.assertIn("The build is green.", result.text)
        self.assertIn(task_id, result.text)
        self.assertNotIn(task_id, self.store.items, "a one-time task is gone once it fired")

        # g) part 2: the owner's Cancel on a second task's card removes it
        _, _, card2 = self.ask_for_reminder()
        task2 = self.agent.tool_out[-1]["id"]
        self.assertIn(task2, self.store.items)
        self.tap(card2.id, tasks.BUTTON["cancel"])
        self.assertNotIn(task2, self.store.items)
        self.assertEqual((card2.buttons_removed, card2.results), (True, ["🗑 Cancelled"]))

        # h) nothing reached a Telegram send path or a socket, even caught, and the fake was asked for nothing it lacks
        self.assert_nothing_reached_telegram()

    def test_the_guard_records_calls_the_code_catches(self):
        """Step h's records: a Telegram path, a socket or a DNS lookup that production code catches is still
        recorded, and the real resolver is never reached."""
        resolver = mock.Mock(side_effect=AssertionError("the system resolver was reached"))
        with mock.patch.object(_socket, "gethostbyname", resolver):
            guard = contextlib.ExitStack()
            with guard:
                guard_transport(guard)  # over the fixture's guard, with a resolver that must stay unreached
                calls = [
                    lambda: telegram_bot.webhook_call("sendMessage", chat_id=1, text="x"),
                    lambda: telegram_bot.telegram_api("sendMessage", chat_id=1, text="x"),
                    lambda: urllib.request.urlopen("https://example.invalid/"),
                    lambda: telegram_cards.reply(cards.Card(1, "x")),
                    lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
                    lambda: socket.socket(),
                    lambda: socket.socket(socket.AF_INET6, socket.SOCK_STREAM),
                    lambda: socket.create_connection(("192.0.2.1", 9)),
                    lambda: socket.gethostbyname("example.invalid"),
                    lambda: socket.getaddrinfo("example.invalid", 443),
                    lambda: _socket.gethostbyname("example.invalid"),
                    lambda: _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM),
                    lambda: _socket.socket(),
                    lambda: socket.SocketType(socket.AF_INET6, socket.SOCK_STREAM),
                ]
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as local:  # local sockets can be made
                    calls.append(lambda: local.sendto(b"x", "/nonexistent"))
                    before = open_sockets()
                    for call in calls:
                        try:
                            call()
                        except TelegramCalled:
                            pass
                    self.assertEqual(open_sockets(), before, "a refused socket was opened anyway")
                telegram, network = list(TELEGRAM), list(NETWORK)
        resolver.assert_not_called()
        self.assertEqual(telegram, ["telegram_bot.webhook_call", "telegram_bot.telegram_api", "urllib.request.urlopen",
                                    "telegram_cards.reply"])
        self.assertEqual(network, ["socket(AF_INET)", "socket(AF_INET)", "socket(AF_INET6)", "socket.create_connection",
                                   "socket.gethostbyname", "socket.getaddrinfo", "_socket.gethostbyname",
                                   "_socket.socket(AF_INET)", "_socket.socket(AF_INET)", "_socket.socket(AF_INET6)",
                                   "sendto"])
        TELEGRAM.clear()
        NETWORK.clear()


class CouplingSymptom(AssertionError):
    """The documented symptom of a coupling (COUPLINGS): the one failure its expectedFailure test may have."""


def coupling(name):
    """expectedFailure for exactly the symptom of COUPLINGS[name]: the test raises CouplingSymptom when it sees it.
    Any other failure, a prerequisite's included, fails the test in tearDown, where unittest expects none; a pass is
    an unexpected success (the coupling is fixed)."""
    def wrap(test):
        @functools.wraps(test)
        def run(self):
            try:
                test(self)
            except CouplingSymptom:
                raise
            except BaseException as e:
                self.not_the_coupling = f"{name}: failed for another reason than {COUPLINGS[name]!r}: {e!r}"
                raise
        return unittest.expectedFailure(run)
    return wrap


class CouplingTest(Fixture, unittest.TestCase):
    """Couplings left. For each: what the step does today (probe), the symptom it shows (is_<name>), an ordinary test
    of that symptom, and the step's expected outcome under coupling(), which expects only that symptom."""

    maxDiff = None

    # f) the fired task's queue body

    def fired_body(self):
        task_id = self.confirmed_task()
        self.fire(task_id)
        fired = self.chat_bodies()[-1]
        self.assertEqual((fired["task"]["id"], fired["chat_id"]), (task_id, self.world.dm()))
        return fired

    @staticmethod
    def is_firing_platform(fired):
        return "platform" not in fired

    def test_firing_platform_today(self):
        self.assertTrue(self.is_firing_platform(self.fired_body()), COUPLINGS["firing_platform"])

    @coupling("firing_platform")
    def test_firing_platform(self):
        fired = self.fired_body()
        if self.is_firing_platform(fired):
            raise CouplingSymptom(COUPLINGS["firing_platform"])
        self.assertEqual(fired["platform"], "fakechat")

    # f) the host delivers a fired task on its own channel, whatever platform its body names

    def deliver_on_otherchat(self):
        """A task's firing, with its body naming fakechat (as handler.py would once it does), taken by a bridge that
        runs on otherchat. -> (what fakechat shows, what otherchat shows), from the host."""
        task_id = self.confirmed_task()
        self.fire(task_id)
        [waiting] = [m for m in self.queue.waiting if "activity_event" not in json.loads(m["Body"])]
        body = json.loads(waiting["Body"])
        self.assertEqual(body["task"]["id"], task_id)
        waiting["Body"] = json.dumps(dict(body, platform="fakechat"))
        other = fakechat.World(self.owner, self.others)
        self.open_bridge(OtherChannel(other))
        before = len(self.world.in_chat(self.world.dm(), "host"))
        self.run_bridge("the task's turn on the otherchat bridge")
        self.assertEqual(self.agent.envs[-1]["RA_TASK_KIND"], "task")
        return self.world.in_chat(self.world.dm(), "host")[before:], other.in_chat(other.dm(), "host")

    @staticmethod
    def is_bridge_one_channel(shown):
        on_fakechat, on_otherchat = shown
        return on_fakechat == [] and len(on_otherchat) == 1 and "The build is green." in on_otherchat[0].text

    def test_bridge_one_channel_today(self):
        shown = self.deliver_on_otherchat()
        self.assertTrue(self.is_bridge_one_channel(shown), f"{COUPLINGS['bridge_one_channel']}: {shown}")

    @coupling("bridge_one_channel")
    def test_bridge_one_channel(self):
        shown = self.deliver_on_otherchat()
        if self.is_bridge_one_channel(shown):
            raise CouplingSymptom(COUPLINGS["bridge_one_channel"])
        on_fakechat, on_otherchat = shown
        self.assertEqual(on_otherchat, [])
        self.assertIn("The build is green.", on_fakechat[-1].text)

    # a) a user who isn't allowed, and the note that the host is starting: answered on Telegram

    def stranger_says_hello(self):
        """-> the Telegram calls the Lambda made, with their arguments (it raises at the first), [] if it answered
        without Telegram."""
        self.world.add_room(self.world.dm(STRANGER), None, {STRANGER})  # their own chat with the bot
        try:
            self.say("hello", user=STRANGER)
        except TelegramCalled:
            pass
        self.assertEqual(self.chat_bodies(), [])
        return list(SENT)

    def hello_while_host_starts(self):
        """-> the Telegram calls the Lambda made, with their arguments (it raises at the first), [] if it answered
        without Telegram."""
        self.ec2.state = "pending"
        try:
            self.say("hello")
        except TelegramCalled:
            pass
        [body] = self.chat_bodies()
        self.assertEqual((body["platform"], body["chat_id"], body["text"]), ("fakechat", self.world.dm(), "hello"))
        return list(SENT)

    @staticmethod
    def is_answered_on_telegram(sent, chat, title):
        """One telegram_cards.reply: the notice titled `title` to the bare chat id `chat` (no platform)."""
        if [name for name, _, _ in sent] != ["telegram_cards.reply"]:
            return False
        (card,), kwargs = sent[0][1], sent[0][2]
        return (not kwargs and isinstance(card, cards.Card) and card.destination == chat
                and card.text.splitlines()[0] == title)

    def is_refusal(self, sent):
        return self.is_answered_on_telegram(sent, self.world.dm(STRANGER), "⛔ Not authorized")

    def is_waking_note(self, sent):
        return self.is_answered_on_telegram(sent, self.world.dm(), "⏳ Host starting")

    def test_refusal_today(self):
        sent = self.stranger_says_hello()
        self.assertTrue(self.is_refusal(sent), f"{COUPLINGS['refusal']}: {sent}")
        TELEGRAM.clear()

    @coupling("refusal")
    def test_refusal(self):
        if self.is_refusal(self.stranger_says_hello()):
            raise CouplingSymptom(COUPLINGS["refusal"])
        self.assertEqual(TELEGRAM, [])
        self.assertIn("Not authorized", self.world.in_chat(self.world.dm(STRANGER), "lambda")[-1].text)

    def test_waking_note_today(self):
        sent = self.hello_while_host_starts()
        self.assertTrue(self.is_waking_note(sent), f"{COUPLINGS['waking_note']}: {sent}")
        TELEGRAM.clear()

    @coupling("waking_note")
    def test_waking_note(self):
        if self.is_waking_note(self.hello_while_host_starts()):
            raise CouplingSymptom(COUPLINGS["waking_note"])
        self.assertEqual(TELEGRAM, [])
        self.assertIn("Host starting", self.world.in_chat(self.world.dm(), "lambda")[-1].text)

    # c) agent-tasks with Telegram switched off

    def agent_tasks_without_telegram(self):
        """-> (agent-tasks' answer, the requests it sent the Lambda)."""
        env = {"RA_CHAT_ID": self.world.dm(), "RA_PLATFORM": "fakechat", "RA_USER_ID": self.owner}
        with mock.patch.object(instance_switches, "load", lambda: {"channels": {"telegram": False}}):
            out = self.agent.agent_tasks(env, "list")
        return out, list(self.agent.requests)

    @staticmethod
    def is_switch(seen):
        return seen == ({"ok": False, "error": "Telegram is disabled on this install"}, [])

    def test_switch_today(self):
        seen = self.agent_tasks_without_telegram()
        self.assertTrue(self.is_switch(seen), f"{COUPLINGS['switch']}: {seen}")

    @coupling("switch")
    def test_switch(self):
        seen = self.agent_tasks_without_telegram()
        if self.is_switch(seen):
            raise CouplingSymptom(COUPLINGS["switch"])
        out, requests = seen
        self.assertTrue(out["ok"], out)
        self.assertEqual([r["action"] for r in requests], ["list"])


class TextOwnerTest(Fixture, unittest.TestCase):
    """The same install with platform user ids that aren't numbers (owner U-ann): COUPLINGS["owner"]."""

    owner, others = "U-ann", ("U-bob",)

    def owner_confirms(self):
        """The owner creates a task in the chat and taps Confirm. -> (the error the tap raised or None, the task)."""
        _, req, card = self.ask_for_reminder()
        self.assertEqual((req["platform"], req["chat_id"]), ("fakechat", self.world.dm()))
        task_id = self.agent.tool_out[-1]["id"]
        self.assertFalse(self.store.get(task_id).enabled)
        try:
            self.tap(card.id, tasks.BUTTON["confirm"])
        except ValueError as e:
            return e, self.store.get(task_id)
        return None, self.store.get(task_id)

    @staticmethod
    def is_owner(seen):
        """owner_chat()'s int() of U-ann, raised from email_approval.py, and the task still pending."""
        error, task = seen
        if not isinstance(error, ValueError) or str(error) != "invalid literal for int() with base 10: 'U-ann'":
            return False
        last = traceback.extract_tb(error.__traceback__)[-1]
        return (pathlib.Path(last.filename).name, last.name) == ("email_approval.py", "owner_chat") and not task.enabled

    def test_owner_today(self):
        seen = self.owner_confirms()
        self.assertTrue(self.is_owner(seen), f"{COUPLINGS['owner']}: {seen}")

    @coupling("owner")
    def test_owner(self):
        seen = self.owner_confirms()
        if self.is_owner(seen):
            raise CouplingSymptom(COUPLINGS["owner"])
        error, task = seen
        self.assertIsNone(error)
        self.assertTrue(task.enabled)


class FakechatChannelTest(unittest.TestCase):
    """The host-side fake records cards and their edits, with references scoped to fakechat."""

    def test_cards_and_edits(self):
        from chat import owner_notice
        from chat.text_turn import MessageRef

        world = fakechat.World(OWNER)
        channel = fakechat.Channel(world)
        sent = channel.send_card(world.dm(), "**Overview**")
        dest = channel.destination(world.dm())
        self.assertEqual(sent, owner_notice.CardResult(ok=True, message=MessageRef(dest, "m1"), moved_to=None,
                                                       missing=False, definitively_refused=False,
                                                       recheck_permission=False, description=None))
        self.assertEqual(dest.platform, "fakechat")
        edited = channel.edit_card(dest, "m1", "**Overview** v2", buttons=[["Open"]])
        self.assertEqual((edited.ok, edited.message), (True, sent.message))
        self.assertTrue(channel.edit_notice(sent.message, "**Overview** v3"))
        self.assertTrue(channel.finish_card(sent.message, "Done", "by you"))
        shown = world.message("m1")
        self.assertEqual((shown.kind, shown.by, shown.text, shown.actions, shown.buttons_removed),
                         ("card", "host", "Done\n\nby you", (["Open"],), True))
        self.assertEqual(channel.render_card("**x**"), "**x**")
        missing = channel.edit_card(dest, "m9", "x")
        self.assertEqual((missing.ok, missing.missing, missing.definitively_refused), (False, True, True))
        refused = channel.send_card("dm-nobody", "x")
        self.assertEqual((refused.ok, refused.message, refused.description), (False, None, "fakechat has no chat 'dm-nobody'"))
        with self.assertRaises(AssertionError):
            channel.send_card(OtherChannel(world).destination(world.dm()), "x")  # another platform's chat
        self.assertEqual(world.unsupported, [])


class CardAdapterTest(unittest.TestCase):
    """cards.py picks the card adapter by the destination's platform: Telegram's stays telegram_cards, a platform
    with no adapter is refused, never sent to Telegram."""

    def test_telegram_is_telegram_cards(self):
        self.assertIs(cards.adapter(), telegram_cards)
        self.assertIs(cards.adapter("telegram"), telegram_cards)
        sent = []
        with mock.patch.object(telegram_cards, "send", lambda card: sent.append(card) or cards.Sent(True, 1)):
            cards.send(cards.Card(chats.Destination("telegram", 42), "hi"))
            cards.send(cards.Card(42, "hi"))  # a bare chat id is a Telegram chat
        self.assertEqual([c.destination for c in sent], [42, 42])

    def test_unknown_platform_is_refused(self):
        card = cards.Card(chats.Destination("slack", "C1"), "hi")
        with mock.patch.object(telegram_cards, "send", telegram_raises("telegram_cards.send")), \
                mock.patch.object(telegram_cards, "try_send", telegram_raises("telegram_cards.try_send")):
            with self.assertRaisesRegex(cards.NoAdapter, "no card adapter for platform 'slack'"):
                cards.send(card)
            self.assertEqual(cards.try_send(card), cards.Sent(False, error="no card adapter for platform 'slack'",
                                                              refused=True))
            tap = cards.Tap("task", "on", "t0001", "", OWNER, "C1", "m1", "x", 0, ("Confirm",), cards.TITLED,
                            "task:on:t0001", platform="slack")
            with self.assertRaises(cards.NoAdapter):
                cards.ack(tap, "x")
        self.assertIsInstance(cards.NoAdapter("x"), ValueError)


if __name__ == "__main__":
    unittest.main()
