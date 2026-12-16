"""The "done" check of the chat-platform-neutral plan: a made-up platform, fakechat (tests/fakechat.py), taken from a
chat message to a scheduled task's result through the real neutral code of the wake-bot Lambda and the host bridge,
with every Telegram module's send path patched to raise.

One process holds both sides (the Lambda's src/ and the host's lib/ have no module names in common). What is fake:
- the platform (tests/fakechat.py: inbound events, the chats and cards adapters, taps, the host's turn channel),
- SQS (Queue: the body handler.py sends is what the host Bridge receives), EC2 (always running),
- the scheduler (Store, behind schedule_store's port) and the clock (Clock: real time, moved forward to fire),
- the agent (Agent: accounts.start_chat; turn_core._run_agent is real, so the env it gets is the turn's). On the turn
  that asks for a reminder it runs the real host/bin/agent-tasks with that env, root's signature is the tests' key
  (support._sign), and its lambda:Invoke goes to handler.handler; a provider in Agent.limited answers with the
  adapter's usage-limit error line instead (test_a_limited_turn_switches_profile_by_itself),
- the activity bucket (S3 from test_tools_platform_replay), as the replay tests fake it.

The plan's done check is FakePlatformTest: test_message_to_result's steps (a-h), and one test for each step that went
through Telegram code until the last couplings closed (test_firing_platform, test_bridge_one_channel, test_refusal,
test_waking_note, test_switch; TextOwnerTest.test_owner with text user ids). docs/architecture/chat-channels.md,
"Adding a platform", says what a real platform needs.
"""

import contextlib
import copy
import dataclasses
import inspect
import io
import json
import os
import pathlib
import _socket
import socket
import subprocess
import sys
import tempfile
import threading
import time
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
from chat import bridge_controls, chat_bridge  # noqa: E402
from chat import chat_idle, chat_titles, telegram_api, telegram_notices  # noqa: E402
from chat import turn_core as tb  # noqa: E402

import fakechat  # noqa: E402
import turn_replay  # noqa: E402
from test_tools_platform_replay import S3, agent_tasks  # noqa: E402

OWNER, OTHER, STRANGER = "7001", "7002", "7999"  # digits, like Telegram's; TextOwnerTest uses text ids
WAIT = 20

class TelegramCalled(AssertionError):
    pass


SUMMARY_PROMPT = bridge_controls.SUMMARY_PROMPT.read_text().strip()
# The reply buttons on every agent answer (bridge_buttons.reply_buttons()), as (command, label).
REPLY_ROW = [("new", "New Conversation"), ("new_summary", "New + Summary"), ("switch_menu", "Switch model ▸")]
TELEGRAM = []  # every Telegram send path the code under test reached (step h), recorded before it raises
NETWORK = []   # every socket call it made (step h), recorded before it raises


def telegram_raises(name):
    def run(*args, **kwargs):
        TELEGRAM.append(name)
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
        self.bodies, self.waiting, self.deleted, self.lock = [], [], [], threading.Lock()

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

    def delete_message(self, ReceiptHandle, **_):
        self.deleted.append(ReceiptHandle)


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

    def __init__(self, agent, env, provider=None):
        self.agent, self.env, self.provider, self.returncode = agent, env, provider, None

    def communicate(self, data=None, timeout=None):
        self.agent.provider = self.provider
        reply = self.agent(data or "", self.env)
        if isinstance(reply, dict):  # the adapter's line: a structured error (a usage limit, exit 1) or texts
            self.returncode = 1 if reply.get("error") else 0
            return json.dumps({"session_id": f"s-{self.agent.turns}", **reply}) + "\n", ""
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
        self.prompts, self.providers = [], []
        self.limited = set()  # providers whose turns hit their usage limit
        self.provider = None  # the provider of the turn being answered (Process sets it)

    def start(self, agent, account, session, extra, *args, **kwargs):
        env = {k: str(v) for k, v in extra.items() if v is not None}
        return Process(self, env, agent)

    def __call__(self, prompt, env):
        self.turns += 1
        self.envs.append(env)
        self.prompts.append(prompt)
        self.providers.append(self.provider)
        if self.provider in self.limited:
            return {"error": "You've hit your 5-hour limit · resets 9pm (UTC)", "limited": True,
                    "resets": "9pm (UTC)", "safe_retry": "quota"}
        if env.get("RA_TASK_KIND") == "task":
            return "The build is green."
        if SUMMARY_PROMPT in prompt:  # New + Summary's turn in the current session
            return "We said hello."
        if "[Record of this conversation before the switch" in prompt:  # Switch model ▸ or a fallback
            return "You said hi; I said hello."
        if "answer, then check" in prompt and env.get("RA_REPLY_TEXTS") == "1":  # an answer, a tool, a closing line
            return {"text": "Checked, all good.", "texts": ["The answer is 42.", "Checked, all good."]}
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
                mock.patch.object(agent_tasks.host_config, "chat_config", lambda *a, **k: cfg), \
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


class TelegramStandIn(fakechat.Channel):
    """A main channel named telegram (its own World, never Telegram's code): a bridge whose main channel is Telegram's,
    as on every host today."""

    platform, label = "telegram", "Telegram"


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

    def open_bridge(self, channels):
        """The host's bridge on channels (a turn_channel.TurnChannel, or a list with the main channel first),
        started."""
        self.bridge = chat_bridge.Bridge(channels, self.queue, "q", {self.owner, *self.others}, {}, owner=self.owner)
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

        # f) it fires: handler.handle_scheduled -> the queue (with the task's platform) -> the bridge's unattended
        # turn -> the fake chat (test_bridge_one_channel: a bridge with another main channel picks fakechat's too)
        self.fire(task_id)
        fired = self.chat_bodies()[-1]
        self.assertEqual((fired["platform"], fired["chat_id"], fired["task"]["id"]), ("fakechat", dm, task_id))
        self.run_bridge("the task's turn")
        env = self.agent.envs[-1]
        self.assertEqual((env["RA_TASK_KIND"], env["RA_PLATFORM"], env["RA_CHAT_ID"]), ("task", "fakechat", dm))
        self.assertNotIn("RA_REPLY_TEXTS", env, "a task keeps its final message only (NO_UPDATE)")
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

    def test_new_summary_tap_on_an_answer(self):
        """The host's answer carries the stateless pair as neutral (command, label) buttons on fakechat; the owner's
        New + Summary tap goes through the Lambda's reply buttons to the bridge (bridge_buttons), which summarizes the
        conversation current then and starts a new one carrying the summary. No Telegram code on either side."""
        dm = self.world.dm()
        self.say("hi")
        self.run_bridge("the chat turn")
        [answer] = [m for m in self.world.in_chat(dm, "host") if m.kind == "answer"]
        self.assertEqual(answer.text, "Hello from the agent.")
        self.assertEqual([[(b.command, b.label) for b in row] for row in answer.actions], [REPLY_ROW])
        before = self.bridge.state[dm]
        old_conv, old_session = before["conv_id"], before["session"]

        with mock.patch.object(chat_bridge.bridge_buttons, "handle", wraps=chat_bridge.bridge_buttons.handle) as routed:
            self.tap(answer.id, "New + Summary")
            body = self.chat_bodies()[-1]
            self.assertEqual(body, {"command": "new_summary", "chat_id": dm, "user_id": OWNER,
                                    "trace_id": body["trace_id"], "platform": "fakechat"}, "the envelope only")
            self.assertEqual(self.world.toasts[-1], (answer.id, OWNER, "⏳ Summarizing the conversation…"))
            self.run_bridge("the summary turn")
        self.assertEqual([c.args[1]["command"] for c in routed.call_args_list], ["new_summary"])
        self.assertEqual(self.agent.turns, 2)
        self.assertIn(SUMMARY_PROMPT, self.agent.prompts[-1])
        self.assertEqual(self.agent.envs[-1]["RA_PLATFORM"], "fakechat")
        self.assertEqual(self.agent.envs[-1]["RA_CONV_ID"], old_conv)
        for env, expected in zip(self.agent.envs, (0, 1), strict=True):
            route_env = {k: v for k, v in os.environ.items() if not k.startswith("RA_")}
            result = subprocess.run(["bash", "-c", '. "$1"; chat_compaction_turn', "bash",
                                     str(support.ROOT / "host/lib/common.sh")],
                                    env={**route_env, **env}, timeout=5)
            self.assertEqual(result.returncode, expected)
        chat = self.bridge.state[dm]
        self.assertNotEqual(chat["conv_id"], old_conv)
        self.assertFalse(chat.get("session"), chat)
        self.assertEqual(chat.get("previous_summary"), "We said hello.")
        self.assertIn(chat["convs"][old_conv]["session"], (old_session, f"s-{self.agent.turns}"))
        notice = self.world.in_chat(dm, "host")[-1]
        self.assertIn("Summarized", notice.text)
        self.assertEqual(notice.actions, ())
        self.assertEqual(answer.actions[0][1].command, "new_summary", "the tapped answer keeps its buttons")
        self.assert_nothing_reached_telegram()

    def test_a_chat_reply_carries_every_message_of_the_turn(self):
        """An owner chat turn where the agent writes an answer, runs a tool, then writes a closing line: one reply
        with both texts in order, and the transcript store records that same reply."""
        day = support.file_transcripts(self, self.home)
        dm = self.world.dm()
        self.say("answer, then check")
        self.run_bridge("the chat turn")
        self.assertEqual(self.agent.envs[-1]["RA_REPLY_TEXTS"], "1")
        [answer] = [m for m in self.world.in_chat(dm, "host") if m.kind == "answer"]
        self.assertIn("The answer is 42.\n\nChecked, all good.", answer.text)
        self.assertEqual(answer.text.count("Checked, all good."), 1)
        [stored] = [json.loads(ln) for ln in day.read_text().splitlines()]
        self.assertIn("The answer is 42.\n\nChecked, all good.", stored["reply_text"])
        self.assert_nothing_reached_telegram()

    def test_switch_model_tap_on_an_answer(self):
        """Switch model ▸ on fakechat: the answer's three buttons, the profile menu drawn on it by the host (the
        current profile marked, then Back), Back and the menu again, then a profile's tap through the Lambda to the
        bridge, which starts a new conversation on that profile and says so, with no provider run; the owner's next
        message goes there with the history from the transcript store quoted before it. No Telegram code on either
        side."""
        support.file_transcripts(self, self.home)
        dm = self.world.dm()
        self.say("hi")
        self.run_bridge("the chat turn")
        [answer] = [m for m in self.world.in_chat(dm, "host") if m.kind == "answer"]
        self.assertEqual([[(b.command, b.label) for b in row] for row in answer.actions], [REPLY_ROW])
        old_conv = self.bridge.state[dm]["conv_id"]

        def menu_shown():
            return len(answer.actions) > 1

        self.tap(answer.id, "Switch model ▸")
        self.assertEqual(self.chat_bodies()[-1], {"command": "switch_menu", "chat_id": dm, "user_id": OWNER,
                                                  "message_id": answer.id, "trace_id": self.chat_bodies()[-1]["trace_id"],
                                                  "platform": "fakechat"})
        self.run_bridge("the menu tap")
        self.until(menu_shown, "the profile menu")
        menu = [[(b.command, b.label, b.token) for b in row] for row in answer.actions]
        self.assertIn([("switch_model", "▶ claude-main", "claude-main")], menu)
        self.assertIn([("switch_model", "codex-main", "codex-main")], menu)
        self.assertEqual(menu[-1], [("switch_back", "◂ Back", "")])
        self.tap(answer.id, "◂ Back")
        self.run_bridge("the back tap")
        self.until(lambda: not menu_shown(), "the reply buttons again")
        self.assertEqual([[(b.command, b.label) for b in row] for row in answer.actions], [REPLY_ROW])
        self.tap(answer.id, "Switch model ▸")
        self.run_bridge("the menu tap")
        self.until(menu_shown, "the profile menu")

        self.tap(answer.id, "codex-main")
        body = self.chat_bodies()[-1]
        self.assertEqual(body, {"command": "switch_model", "chat_id": dm, "user_id": OWNER, "token": "codex-main",
                                "label": "codex-main", "message_id": answer.id, "trace_id": body["trace_id"],
                                "platform": "fakechat"})
        self.assertEqual(self.world.toasts[-1], (answer.id, OWNER, "🔀 Switching to codex-main…"))
        self.run_bridge("the switch tap")
        self.until(lambda: not menu_shown(), "the menu closed after the switch")
        self.assertEqual([[(b.command, b.label) for b in row] for row in answer.actions], [REPLY_ROW])
        self.assertEqual(self.agent.turns, 1, "the tap runs no provider")
        chat = self.bridge.state[dm]
        self.assertNotEqual(chat["conv_id"], old_conv)
        self.assertEqual((chat["profile_id"], chat["handoff"]["from"]), ("codex-main", [old_conv]))
        self.assertIn(old_conv, chat["convs"])
        notice = self.world.in_chat(dm, "host")[-1]
        self.assertEqual(notice.text, "🔀 Switched profile\nProfile: codex-main\nFrom: claude-main\n"
                                      "Carrying: 1 turn\nYour next message goes to codex-main with this history.")
        self.say("what did we say?")
        self.run_bridge("the next message")
        self.assertEqual(self.agent.turns, 2)
        prompt = self.agent.prompts[-1]
        self.assertIn("[Record of this conversation before the switch from claude-main:", prompt)
        self.assertIn("> --- Owner:\n> hi\n> --- Reply (claude-main):\n> Hello from the agent.\n\n", prompt)
        self.assertTrue(prompt.endswith("what did we say?"), prompt)
        self.assertEqual(self.agent.envs[-1]["RA_PLATFORM"], "fakechat")
        self.assertNotIn("pending", self.bridge.state[dm]["handoff"])
        reply = self.world.in_chat(dm, "host")[-1]
        self.assertIn("You said hi; I said hello.", reply.text)
        self.assertEqual([[(b.command, b.label) for b in row] for row in reply.actions], [REPLY_ROW])
        self.say("and then?")
        self.run_bridge("an ordinary turn after it")
        self.assertEqual(self.agent.turns, 3)
        self.assertTrue(self.agent.prompts[-1].endswith("and then?"))
        self.assertNotIn("[Record of this conversation", self.agent.prompts[-1])
        same = lambda env: {k: v for k, v in env.items() if k not in ("RA_TRACE_ID", "RA_ATTEMPT_ID")}  # noqa: E731
        self.assertEqual(same(self.agent.envs[-2]), same(self.agent.envs[-1]),
                         "the history turn launched like an ordinary turn (tools on)")
        self.assertFalse({"RA_READONLY", "RA_SUMMARY_ONLY"} & set(self.agent.envs[-2]))
        self.assert_nothing_reached_telegram()

    def test_a_limited_turn_switches_profile_by_itself(self):
        """The current profile hits its usage limit mid-chat: the bridge switches to the next profile in the plan at
        once, with no buttons, says so, and the same message is answered there with the earlier turns quoted from the
        transcript store. No Telegram code on either side."""
        support.file_transcripts(self, self.home)
        dm = self.world.dm()
        self.say("hi")
        self.run_bridge("the chat turn")
        chat = self.bridge.state[dm]
        old_conv, old_profile = chat["conv_id"], chat["profile_id"]
        self.agent.limited.add(self.agent.providers[-1])

        self.say("what did we say?")
        self.run_bridge("the limited turn and its fallback")
        self.assertEqual(self.agent.turns, 3, "the limited turn, then the same message on the next profile")
        self.assertEqual(self.agent.envs[-1]["RA_REPLY_TEXTS"], "1", "the fallback's hop is an owner chat turn too")
        chat = self.bridge.state[dm]
        self.assertNotEqual((chat["conv_id"], chat["profile_id"]), (old_conv, old_profile))
        self.assertEqual(chat["handoff"]["from"], [old_conv])
        self.assertNotIn("pending", chat["handoff"], "cleared by the answered turn")
        self.assertNotIn("stalled", chat)
        shown = self.world.in_chat(dm, "host")
        notice, reply = shown[-2], shown[-1]
        self.assertTrue(notice.text.startswith(f"🔀 Switched profile\nProfile: {chat['profile_id']}\n"), notice.text)
        self.assertIn(f"Reason: {old_profile} hit its usage limit", notice.text)
        self.assertNotIn("Earlier context stays", notice.text)
        self.assertEqual(notice.actions, (), "no Continue or Wait buttons")
        prompt = self.agent.prompts[-1]
        self.assertIn(f"> --- Owner:\n> hi\n> --- Reply ({old_profile}):\n> Hello from the agent.\n", prompt)
        self.assertEqual(prompt.count("> hi\n"), 1)
        self.assertTrue(prompt.endswith("what did we say?"), prompt)
        self.assertIn("You said hi; I said hello.", reply.text)
        self.assertEqual([[(b.command, b.label) for b in row] for row in reply.actions], [REPLY_ROW])
        self.assertFalse(any("Usage limit reached" in m.text for m in shown))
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

    # The steps that went through Telegram code until the last couplings closed (docs/architecture/chat-channels.md),
    # each on its own.

    def fired_body(self):
        """A confirmed task fires. -> the body handler.handle_scheduled queued."""
        task_id = self.confirmed_task()
        self.fire(task_id)
        fired = self.chat_bodies()[-1]
        self.assertEqual((fired["task"]["id"], fired["chat_id"]), (task_id, self.world.dm()))
        return fired

    def test_firing_platform(self):
        """f) a fired task's queue body names its stored destination's platform."""
        self.assertEqual(self.fired_body()["platform"], "fakechat")

    def otherchat_bridge(self, *also):
        """The host's bridge on otherchat (a second made-up platform) as its main channel, and also on `also`.
        -> otherchat's World."""
        other = fakechat.World(self.owner, self.others)
        self.open_bridge([OtherChannel(other), *also])
        return other

    def test_bridge_one_channel(self):
        """f) a bridge keeps its channels by platform and runs a fired task on the channel its body names, here not
        the main one; the agent's turn gets that platform."""
        task_id = self.confirmed_task()
        self.fire(task_id)
        other = self.otherchat_bridge(fakechat.Channel(self.world))
        before = len(self.world.in_chat(self.world.dm(), "host"))
        self.run_bridge("the task's turn on the bridge's fakechat channel")
        env = self.agent.envs[-1]
        self.assertEqual((env["RA_TASK_KIND"], env["RA_PLATFORM"], env["RA_CHAT_ID"]), ("task", "fakechat", self.world.dm()))
        shown = self.world.in_chat(self.world.dm(), "host")[before:]
        self.assertEqual(len(shown), 1)
        self.assertIn("The build is green.", shown[0].text)
        self.assertIn(task_id, shown[0].text)
        self.assertEqual(other.messages, [])
        self.assert_nothing_reached_telegram()

    def refusals(self, run, what):
        """run() with the bridge's trace events watched. -> its bridge.platform events: (outcome, reason, meta)."""
        with mock.patch.object(chat_bridge.tracing, "write_action", wraps=chat_bridge.tracing.write_action) as action:
            run()
            self.run_bridge(what)
        return [(c.args[2], c.args[3], c.kwargs) for c in action.call_args_list if c.args[1] == "bridge.platform"]

    def test_bridge_refuses_a_platform_it_has_no_channel_for(self):
        """A chat message and a fired task for fakechat, taken by a bridge with no fakechat channel: neither runs nor
        is answered on another platform; each is deleted from the queue with a traced refusal (no_channel)."""
        task_id = self.confirmed_task()
        turns, before = self.agent.turns, len(self.world.in_chat(self.world.dm(), "host"))
        other = self.otherchat_bridge()

        def queue_both():
            self.fire(task_id)
            self.say("hello")

        events = self.refusals(queue_both, "the two dropped messages")
        fired, said = self.chat_bodies()[-2:]
        self.assertEqual((fired["task"]["id"], fired["platform"], said["text"], said["platform"]),
                         (task_id, "fakechat", "hello", "fakechat"))
        self.assertEqual(events, [("refused", "no_channel", {"platform": "fakechat", "task": True}),
                                  ("refused", "no_channel", {"platform": "fakechat", "task": False})])
        self.assertEqual(self.agent.turns, turns)
        self.assertEqual((self.world.in_chat(self.world.dm(), "host")[before:], other.messages), ([], []))
        receipts = [f"r{n}" for n, b in enumerate(self.queue.bodies, 1) if b in (fired, said)]
        self.assertEqual(len(receipts), 2)
        self.assertLessEqual(set(receipts), set(self.queue.deleted))
        self.assert_nothing_reached_telegram()

    def test_bridge_runs_only_turns_on_another_channel(self):
        """A command from fakechat, whose channel isn't the bridge's main one, isn't answered on the main channel's
        platform: dropped (main_channel_only). A chat message from there is a turn on fakechat."""
        other = self.otherchat_bridge(fakechat.Channel(self.world))
        events = self.refusals(lambda: self.say("/where"), "the dropped command")
        self.assertEqual(events, [("refused", "main_channel_only", {"platform": "fakechat", "task": False})])
        self.assertEqual(self.refusals(lambda: self.say("hi"), "the chat turn"), [])
        self.assertEqual([m.text for m in self.world.in_chat(self.world.dm(), "host")], ["Hello from the agent."])
        self.assertEqual(self.agent.envs[-1]["RA_PLATFORM"], "fakechat")
        # Its chat's state names the platform, so the main channel's idle notices leave it alone.
        self.assertEqual(self.bridge.state[self.world.dm()]["platform"], "fakechat")
        with mock.patch.object(chat_idle, "minutes", lambda: 1):
            self.bridge.idle_tick(time.time() + 86400)
        self.assertEqual(len(self.world.in_chat(self.world.dm(), "host")), 1)
        self.assertEqual(other.messages, [])
        self.assert_nothing_reached_telegram()

    def queue_body(self, **body):
        """A body queued for the bridge as the Lambda would (handler.send_to_bridge's message)."""
        self.queue.send_message(QueueUrl="q", MessageBody=json.dumps(body))

    def test_bridge_runs_a_slash_caption_on_another_channel(self):
        """A file whose caption starts with "/" is a chat message, not a command (dispatch never reads a caption as
        one): on a channel that isn't the main one the agent gets the file and the caption as written, on that
        channel. A /here caption is a command: dropped."""
        class Files(fakechat.Channel):
            def download(self, file_id, out):
                data = {"f1": b"127.0.0.1 localhost\n"}[file_id]
                out.write(data)
                return len(data)

        other = self.otherchat_bridge(Files(self.world))
        file = {"kind": "document", "file_id": "f1", "name": "hosts.txt", "mime": "text/plain", "size": 20}
        caption = dict(chat_id=self.world.dm(), platform="fakechat", user_id=self.owner, message_id="m0",
                       date=int(time.time()), file=file)
        events = self.refusals(lambda: self.queue_body(**caption, text="/etc/hosts looks odd"), "the caption turn")
        self.assertEqual(events, [])
        [prompt] = self.agent.prompts
        self.assertIn("/etc/hosts looks odd", prompt)
        self.assertRegex(prompt, r"\[owner sent a file: \S+hosts\.txt \(text/plain, 1 KB\)\]")
        saved = pathlib.Path(prompt.split("[owner sent a file: ")[1].split(" (")[0])
        self.assertEqual(saved.read_bytes(), b"127.0.0.1 localhost\n")
        self.assertEqual(self.agent.envs[0]["RA_PLATFORM"], "fakechat")
        [shown] = self.world.in_chat(self.world.dm(), "host")
        self.assertIn("Hello from the agent.", shown.text)
        events = self.refusals(lambda: self.queue_body(**caption, text="/here look"), "the /here caption")
        self.assertEqual(events, [("refused", "main_channel_only", {"platform": "fakechat", "task": False})])
        self.assertEqual((self.agent.turns, len(self.world.in_chat(self.world.dm(), "host"))), (1, 1))
        self.assertEqual(other.messages, [])
        self.assert_nothing_reached_telegram()

    def test_bridge_refuses_another_platforms_group_migration(self):
        """A group migration names its platform but no chat_id: one for a platform that isn't the main channel's is
        refused (main_channel_only on a bridge with that channel, no_channel on one without) and the group cards
        never see it. One without a platform (every older one) is Telegram's and still reaches them."""
        def migrate(platform=None):
            h.queue_group_event("migration", {"old": "room-a", "new": "room-b", "date": int(time.time()),
                                              "update_id": 1, **({"platform": platform} if platform else {})},
                                migrated=True)

        for also, reason in (((fakechat.Channel(self.world),), "main_channel_only"), ((), "no_channel")):
            with self.subTest(reason):
                self.otherchat_bridge(*also)
                self.bridge.group_cards = mock.Mock()
                events = self.refusals(lambda: migrate("fakechat"), "the migration")
                self.assertEqual(events, [("refused", reason, {"platform": "fakechat", "task": False})])
                self.bridge.group_cards.submit.assert_not_called()
        self.open_bridge([TelegramStandIn(fakechat.World(self.owner, self.others))])
        self.bridge.group_cards = mock.Mock()
        self.assertEqual(self.refusals(migrate, "the Telegram migration"), [])
        [(kind, body, _), _] = self.bridge.group_cards.submit.call_args
        self.assertEqual((kind, body["old"], body["new"]), ("migration", "room-a", "room-b"))
        self.assert_nothing_reached_telegram()

    def test_another_platforms_todo_never_reaches_the_main_group_cards(self):
        """A stored fakechat to-do fires with its platform; a bridge whose main channel is Telegram's refuses it
        (main_channel_only with a fakechat channel, no_channel without) and its group cards get nothing."""
        telegram = fakechat.World(self.owner, self.others)
        for also, reason in (((fakechat.Channel(self.world),), "main_channel_only"), ((), "no_channel")):
            with self.subTest(reason):
                task_id = self.confirmed_task()  # one each: a one-time task is gone once it fired
                self.store.update(task_id, task=dict(self.store.get(task_id).task, kind=tasks.TODO))
                self.open_bridge([TelegramStandIn(telegram), *also])
                self.bridge.group_cards = mock.Mock()
                events = self.refusals(lambda: self.fire(task_id), "the to-do")
                fired = next(b for b in reversed(self.queue.bodies) if b.get("group_card_event") == "todo_fire")
                self.assertEqual((fired["group_card_event"], fired["platform"], fired["todo"]["id"]),
                                 ("todo_fire", "fakechat", task_id))
                self.assertEqual(events, [("refused", reason, {"platform": "fakechat", "task": False})])
                self.bridge.group_cards.submit.assert_not_called()
        self.assertEqual(telegram.messages, [])
        self.assert_nothing_reached_telegram()

    def test_another_channels_chat_is_marked_when_its_turn_commits(self):
        """The platform is saved with the session the turn commits, before its reply goes out: a reply that fails
        to send still leaves no idle notice for the main channel."""
        class Failing(fakechat.Channel):
            def send_answer(self, destination, text, *, reply_to=None, buttons=None):
                raise RuntimeError("the platform is down")

        other = self.otherchat_bridge(Failing(self.world))
        with mock.patch.object(self.bridge, "mark_platform", lambda *a: None):  # only the commit marks it
            self.say("hi")
            self.run_bridge("the turn whose reply fails")
        self.assertEqual(self.agent.turns, 1)
        chat = self.bridge.state[self.world.dm()]
        self.assertEqual(chat["platform"], "fakechat")
        self.assertTrue(chat.get("session") or chat.get("convs"), chat)
        with mock.patch.object(chat_idle, "minutes", lambda: 1):
            self.bridge.idle_tick(time.time() + 86400)
        self.assertEqual(other.messages, [])
        self.assert_nothing_reached_telegram()

    def test_another_channels_turn_never_looks_its_chat_up_on_telegram(self):
        """A bridge with Telegram's group client installed (as telegram_bridge.main does) and a fakechat channel: a
        fakechat turn in a chat whose id looks like a Telegram group's ("-123") names the chat by platform and id in
        the prompt, with no Telegram lookup and nothing in Telegram's title cache."""
        groups = mock.Mock()
        chat_titles.set_client(groups)
        self.addCleanup(chat_titles.set_client, None)
        self.world.add_room("-123", "Ops", {self.owner})
        self.open_bridge([TelegramStandIn(fakechat.World(self.owner, self.others)), fakechat.Channel(self.world)])
        self.queue_body(chat_id="-123", platform="fakechat", user_id=self.owner, message_id="m0",
                        date=int(time.time()), text="hi")
        self.run_bridge("the fakechat turn in -123")
        [prompt] = self.agent.prompts
        self.assertEqual(prompt.split("\n")[1], "[Chat: fakechat chat -123]")
        self.assertEqual(groups.mock_calls, [])
        self.assertIsNone(chat_titles.cached_title("-123"))
        self.assertNotIn("-123", chat_titles.known())
        [shown] = self.world.in_chat("-123", "host")
        self.assertIn("Hello from the agent.", shown.text)
        self.assert_nothing_reached_telegram()

    def test_drain_tells_a_turn_on_its_own_channel(self):
        """Stopping: a running turn whose channel the worker hasn't set yet is told on its body's platform, at the
        chat id as queued: only Telegram's ids become numbers, so another main channel's "00123" stays text."""
        from chat import chat_turn

        def drain(body):
            turn = chat_turn.Turn(str(body["chat_id"]), body=body)
            with self.bridge.cond:
                self.bridge.running[turn.key] = turn
            self.assertEqual(self.bridge.drain(0), 1)
            with self.bridge.cond:
                self.bridge.running.clear()
                self.bridge.stopping = False

        other = self.otherchat_bridge(fakechat.Channel(self.world))
        drain({"chat_id": self.world.dm(), "platform": "fakechat", "user_id": self.owner, "text": "hi",
               "message_id": "m0"})
        [shown] = self.world.in_chat(self.world.dm(), "host")
        self.assertTrue(shown.text.startswith("⚠️ Reply interrupted"), shown.text)
        self.assertEqual(other.messages, [])

        other.add_room("00123", None, {self.owner})  # the main channel (otherchat) with a numeric-looking text id
        drain({"chat_id": "00123", "platform": "otherchat", "user_id": self.owner, "text": "hi", "message_id": "m1"})
        [shown] = other.in_chat("00123", "host")
        self.assertTrue(shown.text.startswith("⚠️ Reply interrupted"), shown.text)
        self.assertEqual(other.unsupported, [])

    def test_a_moved_chat_is_reported_on_its_platform(self):
        """f) a fired task's chat has a new id: the host sends the result there and reports the move to the Lambda
        on fakechat (chat_gone with the platform), and the Lambda moves the chat's other task, so its firing goes
        there (the fired one-time task itself is gone)."""
        task_id, later = self.confirmed_task(), self.confirmed_task()
        old = self.world.dm()
        self.world.add_room("room-new", None, {self.owner})
        self.world.moves[old] = "room-new"
        self.fire(task_id)
        cfg = {"telegram_user_ids": [self.owner], "function_name": "wake-bot"}
        requests = []
        with mock.patch.object(tb.host_config, "chat_config", lambda *a, **k: cfg), \
                mock.patch.object(tb.host_config, "aws_client", lambda name: Lambda(requests)):
            self.run_bridge("the task's turn in the moved chat")
        [shown] = self.world.in_chat("room-new", "host")
        self.assertIn("The build is green.", shown.text)
        [gone] = [r for r in requests if r["action"] == "chat_gone"]
        self.assertEqual((gone["platform"], gone["chat_id"], gone["id"]), ("fakechat", old, task_id))
        self.assertEqual(self.store.get(later).task["chat_id"], "room-new")
        self.fire(later)
        fired = self.chat_bodies()[-1]
        self.assertEqual((fired["platform"], fired["chat_id"]), ("fakechat", "room-new"))
        self.assert_nothing_reached_telegram()

    def test_refusal(self):
        """a) a message from someone not allowed is answered in their own chat, on fakechat."""
        self.world.add_room(self.world.dm(STRANGER), None, {STRANGER})  # their own chat with the bot
        self.assertEqual(self.say("hello", user=STRANGER), h.http(200, "ok"))
        self.assertEqual(self.chat_bodies(), [])
        self.assertEqual(self.world.in_chat(self.world.dm(STRANGER), "lambda")[-1].text.splitlines()[0],
                         "⛔ Not authorized")
        self.assert_nothing_reached_telegram()

    def test_waking_note(self):
        """a) a message while the host starts is queued, and the note that it is starting is answered on fakechat."""
        self.ec2.state = "pending"
        self.assertEqual(self.say("hello"), h.http(200, "ok"))
        [body] = self.chat_bodies()
        self.assertEqual((body["platform"], body["chat_id"], body["text"]), ("fakechat", self.world.dm(), "hello"))
        self.assertEqual(self.world.in_chat(self.world.dm(), "lambda")[-1].text.splitlines()[0], "⏳ Host starting")
        self.assert_nothing_reached_telegram()

    def agent_tasks_with(self, channels, installed=True):
        """agent-tasks list in this fakechat turn, with these channel switches: in a real install file, read and
        validated as on a host, unless installed is False (the policy load itself is replaced). -> (its answer, the
        Lambda requests)."""
        env = {"RA_CHAT_ID": self.world.dm(), "RA_PLATFORM": "fakechat", "RA_USER_ID": self.owner}
        if installed:
            root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
            (root / "instance.json").write_text(json.dumps({"channels": channels}))
            policy = mock.patch.multiple(instance_switches, PATH=root / "instance.json", VAULT_IDENTITY=root / "none",
                                         TELEGRAM_DISABLED=root / "none", _protected=lambda info: True)
        else:
            policy = mock.patch.object(instance_switches, "load", lambda: {"channels": channels})
        with policy:
            out = self.agent.agent_tasks(env, "list")
        return out, list(self.agent.requests)

    def test_switch(self):
        """c) agent-tasks checks the request's platform's switch: Telegram switched off in the install file doesn't
        stop fakechat, which has no switch there (a platform without one is on)."""
        out, requests = self.agent_tasks_with({"telegram": False, "slack": False})
        self.assertTrue(out["ok"], out)
        self.assertEqual([(r["action"], r["platform"]) for r in requests], [("list", "fakechat")])

    def test_switch_off_for_the_requests_platform(self):
        """fakechat switched off: agent-tasks refuses before it asks the Lambda; Telegram on changes nothing. The
        install file can't hold a fakechat switch (it knows telegram and slack only), so the policy is given here."""
        seen = self.agent_tasks_with({"telegram": True, "fakechat": False}, installed=False)
        self.assertEqual(seen, ({"ok": False, "error": "fakechat is disabled on this install"}, []))
        out, requests = self.agent_tasks_with({"telegram": True, "fakechat": False})
        self.assertEqual((out["ok"], requests), (False, []))
        self.assertIn("Unknown switch 'channels.fakechat'", out["error"])


class TextOwnerTest(Fixture, unittest.TestCase):
    """The done check's owner step with platform user ids that aren't numbers (owner U-ann)."""

    owner, others = "U-ann", ("U-bob",)

    def test_owner(self):
        """e) the owner's Confirm tap confirms with a text id: ids are opaque text in neutral code."""
        _, req, card = self.ask_for_reminder()
        self.assertEqual((req["platform"], req["chat_id"]), ("fakechat", self.world.dm()))
        task_id = self.agent.tool_out[-1]["id"]
        self.assertFalse(self.store.get(task_id).enabled)
        self.tap(card.id, tasks.BUTTON["confirm"], "U-bob")  # an allowlisted user who isn't the owner
        self.assertFalse(self.store.get(task_id).enabled)
        self.tap(card.id, tasks.BUTTON["confirm"])
        self.assertTrue(self.store.get(task_id).enabled)
        self.assertEqual(card.results, [f"✅ Confirmed: /cancel {task_id} stops it"])
        self.assert_nothing_reached_telegram()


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
