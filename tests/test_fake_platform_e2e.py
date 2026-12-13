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

test_message_to_result's steps (a-h) are the plan's done check. Each test_coupling_* is a step that can only pass
through Telegram code today: expectedFailure, its reason in COUPLINGS (also listed in docs/architecture/
chat-channels.md, "Couplings left"). When one starts passing, unittest reports an unexpected success: move it out.
"""

import contextlib
import copy
import dataclasses
import inspect
import io
import json
import os
import pathlib
import socket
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
from chat import chat_album, chat_bridge, chat_files, chat_idle, settings_barrier  # noqa: E402
from chat import telegram_api, telegram_notices, turn_core as tb  # noqa: E402

import fakechat  # noqa: E402
from test_tools_platform_replay import S3, agent_tasks  # noqa: E402

OWNER, OTHER, STRANGER = "7001", "7002", "7999"  # digits: the owner check still int()s the id (COUPLINGS["owner"])
WAIT = 20

# file:line of what each expected failure waits on, and the step it blocks.
COUPLINGS = {
    "firing_platform": "f) the firing names no platform: handler.py:602 queues a task's bare chat_id, and the host "
                       "bridge has one channel (chat_bridge.py:68), so a fired task goes to whichever platform the "
                       "bridge runs, not its own",
    "owner": "e) only a numeric owner id can confirm: email_approval.py:142 owner_chat() is int(ALLOWED_USER_IDS[0])",
    "refusal": "a) a message from a user who isn't allowed is answered on Telegram: inbound_rules.py:47 (and the "
               "waking note at :97) answers the bare chat id, which cards.py reads as a Telegram chat",
    "switch": "c) agent-tasks refuses every platform when Telegram is switched off: host/bin/agent-tasks:332 "
              "policy.require_telegram()",
}


class TelegramCalled(AssertionError):
    pass


TELEGRAM = []  # every Telegram send path the code under test reached (step h)


def telegram_raises(name):
    def run(*args, **kwargs):
        TELEGRAM.append(name)
        raise TelegramCalled(f"{name} was called")
    return run


def no_network(*args, **kwargs):
    raise TelegramCalled("a socket was opened")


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
    def describe_instances(self, InstanceIds):
        return {"Reservations": [{"Instances": [{"State": {"Name": "running"}}]}]}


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
        cfg = {"telegram_user_ids": [OWNER], "function_name": "wake-bot"}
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
    """(target, attribute) of every Telegram send path, on both sides."""
    paths = [(telegram_bot, "telegram_api"), (telegram_api.urllib.request, "urlopen"), (urllib.request, "urlopen")]
    for module in (telegram_cards, telegram_chats):
        paths += [(module, name) for name, f in vars(module).items()
                  if inspect.isfunction(f) and f.__module__ == module.__name__]
    for cls in (telegram_api.Telegram, telegram_notices.TelegramNotices):
        paths += [(cls, name) for name, f in vars(cls).items() if inspect.isfunction(f) and name != "__init__"]
    return paths


class FakePlatformTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        TELEGRAM.clear()
        self.clock = Clock()
        self.world = fakechat.World(OWNER, (OTHER,), clock=lambda: self.clock.now().timestamp())
        self.webhook = fakechat.Webhook(self.world)
        self.store, self.queue, self.agent = Store(self.clock), Queue(), Agent(self.world)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(tempfile.TemporaryDirectory())

        def swap(target, **values):
            stack.enter_context(mock.patch.multiple(target, **values))

        for target, name in telegram_send_paths():
            stack.enter_context(mock.patch.object(target, name, telegram_raises(f"{target.__name__}.{name}")))
        swap(socket.socket, connect=no_network, connect_ex=no_network)
        swap(socket, create_connection=no_network)
        # The Lambda.
        self.world.install(stack)
        stack.enter_context(mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": f"{OWNER},{OTHER}"}))
        swap(h, ALLOWED_USER_IDS={OWNER, OTHER}, CHAT_QUEUE_URL="q", sqs=self.queue, ec2=EC2())
        swap(schedule_store, _adapter=lambda: self.store)
        swap(eventbridge_schedules, migrate_one_time=lambda *a, **k: None)
        swap(tasks, TZ_NAME="UTC", now_utc=self.clock.now, now_local=self.clock.now)
        swap(tasks.email_approval, approval_key=lambda: support.SIGN_KEY)
        swap(tasks.activity, BUCKET="test", s3=mock.Mock(return_value=S3()))
        # The host: turn_replay.offline's settings, and the agent behind the real _run_agent.
        swap(tb, STATE_FILE=pathlib.Path(self.home) / "chats.json", chat_agents=lambda: ["claude"],
             default_agent=lambda: "claude", timezone_name=lambda: "UTC",
             agent_features=lambda agent, model=None, **_: set(), instructions=lambda *a, **k: "")
        swap(tb.job_routes, load=lambda: {"rules": {}}, problem=lambda *args, **kwargs: None)
        swap(tb.host_config, chat_fallback=lambda *args: [])
        swap(tb.gpu_wake, before_turn=lambda *a, **k: None)
        swap(tb.accounts, saved_gateway_work=lambda *a, **k: False, start_chat=self.agent.start)
        swap(chat_files, FILES_DIR=pathlib.Path(self.home) / "files")
        swap(chat_idle, minutes=lambda cfg=None: 30, nudge_tokens=lambda cfg=None: 120_000)
        swap(chat_album, ALBUM_WAIT=0.05)
        swap(settings_barrier.Change, threaded=settings_barrier.Change.run)
        self.log = io.StringIO()  # the bridge's log lines: shown when a wait times out
        stack.enter_context(contextlib.redirect_stdout(self.log))
        self.channel = fakechat.Channel(self.world)
        stack.enter_context(mock.patch.object(tb, "NOTICES", tb.NOTICES))  # Bridge sets it
        self.bridge = chat_bridge.Bridge(self.channel, self.queue, "q", {OWNER, OTHER}, {}, owner=OWNER)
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

    def say(self, text, user=OWNER, chat=None):
        """The user writes in the chat; the Lambda takes the platform's event (fakechat.Webhook)."""
        chat = chat or self.world.dm(user)
        sent = self.world.show(chat, user, "text", text)
        return self.webhook.handle({"user": user, "chat": chat, "text": text, "id": sent.id, "date": sent.at})

    def tap(self, message, label, user=OWNER):
        return self.webhook.handle({"tap": self.world.tap(message, label, user)})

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

    # The done check.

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

        # h) nothing reached a Telegram send path or the network, and the fake was asked for nothing it lacks
        self.assertEqual(TELEGRAM, [])
        self.assertEqual(self.world.unsupported, [])

    # Couplings left: each is a step that can only pass through Telegram code today.

    @unittest.expectedFailure
    def test_coupling_firing_names_its_platform(self):
        _, _, card = self.ask_for_reminder()
        self.tap(card.id, tasks.BUTTON["confirm"])
        self.fire(self.agent.tool_out[0]["id"])
        self.assertEqual(self.chat_bodies()[-1]["task"]["id"], self.agent.tool_out[0]["id"])
        self.assertEqual(self.chat_bodies()[-1].get("platform"), "fakechat", COUPLINGS["firing_platform"])

    @unittest.expectedFailure
    def test_coupling_owner_with_a_platform_id(self):
        _, _, card = self.ask_for_reminder()
        with mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": "U-ann"}):
            try:
                self.tap(card.id, tasks.BUTTON["confirm"], "U-ann")
            except ValueError as e:
                self.fail(f"{COUPLINGS['owner']}: {e}")
        self.assertTrue(self.store.get(self.agent.tool_out[0]["id"]).enabled, COUPLINGS["owner"])

    @unittest.expectedFailure
    def test_coupling_refusal_answered_on_telegram(self):
        self.world.add_room(self.world.dm(STRANGER), None, {STRANGER})  # their own chat with the bot
        try:
            self.say("hello", user=STRANGER)
        except (TelegramCalled, cards.NoAdapter) as e:
            self.fail(f"{COUPLINGS['refusal']}: {e}")
        self.assertIn("Not authorized", self.world.in_chat(self.world.dm(STRANGER), "lambda")[-1].text)

    @unittest.expectedFailure
    def test_coupling_agent_tasks_needs_telegram_switched_on(self):
        env = {"RA_CHAT_ID": self.world.dm(), "RA_PLATFORM": "fakechat", "RA_USER_ID": OWNER}
        with mock.patch.object(instance_switches, "load", lambda: {"channels": {"telegram": False}}):
            out = self.agent.agent_tasks(env, "list")
        self.assertTrue(out["ok"], f"{COUPLINGS['switch']}: {out}")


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
