"""Offline tests for host/lib/chat/chat_bridge.py and turn_core.py: fake SQS and Telegram, no network, no AWS.

Run: make test   (or: python -m unittest discover -s tests)
"""

import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import support
from support import notice_sender
from support import FakeTelegram

# The bridge creates boto3 clients at import time; a stub keeps the test offline.
support.stub_boto3()
from chat import telegram_api
from chat import bridge_workers, chat_bridge, turn_core as tb  # noqa: E402
from chat.telegram_notices import TelegramNotices  # noqa: E402

USER = "42"
MAIN = "[legacy:fake:main] "  # every interactive reply names its profile


class FakeSQS:
    """Standard-queue semantics that matter here: receive hides a message for
    `visibility` seconds (then it can be received again with a new handle);
    delete needs the handle from a receive."""

    def __init__(self, visibility=0.3):
        self.visibility = visibility
        self.messages = {}  # id -> {"body", "sent", "visible_at"}
        self.handles = {}   # receipt handle -> id
        self.lock = threading.Lock()
        self.seq = 0

    def send(self, text, sent=None, **extra):
        """sent: SentTimestamp override, to simulate SQS delivering out of order."""
        with self.lock:
            self.seq += 1
            mid = f"m{self.seq}"
            body = {"chat_id": 1, "user_id": USER, "text": text, "message_id": self.seq, **extra}
            self.messages[mid] = {"body": json.dumps(body), "sent": sent or self.seq, "visible_at": 0}
            return mid

    def receive_message(self, QueueUrl, MaxNumberOfMessages, WaitTimeSeconds, AttributeNames):
        deadline = time.monotonic() + WaitTimeSeconds
        while True:
            with self.lock:
                now = time.monotonic()
                out = []
                for mid, m in self.messages.items():
                    if m["visible_at"] <= now and len(out) < MaxNumberOfMessages:
                        m["visible_at"] = now + self.visibility
                        self.seq += 1
                        handle = f"{mid}#{self.seq}"
                        self.handles[handle] = mid
                        out.append({"MessageId": mid, "ReceiptHandle": handle, "Body": m["body"],
                                    "Attributes": {"SentTimestamp": str(m["sent"])}})
                if out or now >= deadline:
                    return {"Messages": out}
            time.sleep(0.01)

    def delete_message(self, QueueUrl, ReceiptHandle):
        with self.lock:
            self.messages.pop(self.handles[ReceiptHandle], None)


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.enterContext(patch.object(tb.job_routes, "problem", return_value=None))
        self.patches = {
            "STATE_FILE": pathlib.Path(self.tmp.name) / "chats.json",
            "chat_agents": lambda: ["fake"],
            "default_agent": lambda: "fake",
            "run_agent": self.fake_agent,
            "fast_reply": lambda text, note=None, agent=None: f"HOST REPORT ({note})",
        }
        self.saved = {k: getattr(tb, k) for k in self.patches}
        for k, v in self.patches.items():
            setattr(tb, k, v)
        self.agent_log = []   # prompts in the order the agent ran them
        self.aborted = []     # prompts whose turn /new stopped
        self.agent_delay = 1.0
        self.sqs = FakeSQS()
        self.tg = FakeTelegram()
        self.marker_path = pathlib.Path(self.tmp.name) / "last-turn.json"
        from ra_common import destinations

        real_registry = tb.named_profiles.registry

        def registry(profiles):
            return real_registry(profiles) | {
                dest.ref: dest for dest in (destinations.builtin("other-main", "other", "main", name="other-main"),)
            }

        self.enterContext(patch.object(tb.named_profiles, "registry", side_effect=registry))
        self.bridge = chat_bridge.Bridge(notice_sender(self.tg), self.sqs, "q", {USER}, {}, marker_path=self.marker_path,
                                activity=lambda: 0, owner=USER)
        self.bridge.start()

    def tearDown(self):
        # The worker writes the idle marker into tmp *after* sending a turn's reply, so a
        # test that stops at "reply sent" can race cleanup ("Directory not empty" in CI).
        # Let the worker finish its turn first.
        end = time.monotonic() + 10
        while not self.idle() and time.monotonic() < end:
            time.sleep(0.01)
        for k, v in self.saved.items():
            setattr(tb, k, v)
        self.tmp.cleanup()

    def fake_agent(self, agent, session, text, chat_id=None, user_id=None, turn=None, account=None, trace=None, task_kind=None, **route):
        """Sleeps agent_delay like a slow turn; stops early when /new aborts the turn (as
        killing provider_chat's process group would)."""
        self.agent_log.append(text)
        end = time.monotonic() + self.agent_delay
        while time.monotonic() < end and not (turn and turn.aborted):
            time.sleep(0.01)
        if turn and turn.aborted:
            self.aborted.append(text)
            return None, "", None
        return "sess", f"reply to {text}", None

    def pump(self, until, timeout=10):
        """Runs the main loop (short polls) until `until()` is true."""
        end = time.monotonic() + timeout
        while not until():
            self.assertLess(time.monotonic(), end, f"timed out; sent={self.tg.texts()}")
            self.bridge.poll(wait=0.05)

    def text_turn(self, saved, **payload):
        tb.STATE_FILE.write_text(json.dumps(saved))
        self.bridge.state = tb.load_state()
        transport = FakeTelegram()
        sent_ids = []
        message_ids = iter((1011, 1023, 1055))

        def send_message(_params):
            mid = next(message_ids)
            sent_ids.append(mid)
            return {"ok": True, "result": {"message_id": mid}}

        transport.answers = {"sendMessage": send_message}
        client = telegram_api.Telegram("test-token")
        self.bridge.notices = notice_sender(client)
        client.call = transport.call
        paragraph = " ".join(["More detail."] * 200)
        reply = f"**Answer**\n\n{paragraph}\n\n{paragraph}"
        send = TelegramNotices.send_answer
        with (patch.object(tb, "run_agent", return_value=("resumed", reply, None)) as agent,
              patch.object(tb, "load_route_state", return_value={}),
              patch.object(tb.chat_selection, "check_resume"),
              patch.object(tb, "chat_turn", wraps=tb.chat_turn) as execute,
              patch.object(TelegramNotices, "send_answer", autospec=True, side_effect=send) as port):
            self.sqs.send("  follow up  ", **payload)
            self.pump(lambda: not self.sqs.messages and self.idle())

        _, origin, text = port.call_args.args
        destination = origin.chat
        chat_id = payload["chat_id"]
        self.assertEqual((destination.install_id, destination.platform, destination.chat_id),
                         (tb.RA_NAME, "telegram", str(chat_id)))
        self.assertEqual(port.call_args.kwargs["reply_to"], 23)
        self.assertEqual(text, MAIN + reply)
        inbound = execute.call_args.kwargs["inbound"]
        self.assertEqual((inbound.actor.install_id, inbound.actor.platform, inbound.actor.user_id),
                         (destination.install_id, destination.platform, USER))
        self.assertEqual(inbound.event_id, str(payload["update_id"]) if "update_id" in payload else None)
        self.assertEqual((inbound.message.destination, inbound.message.message_id), (destination, "23"))

        sent = [params for method, params in transport.calls if method == "sendMessage"]
        parts = [part for part in sent if part.get("parse_mode") == "HTML"]
        self.assertEqual(len(parts), 2)
        self.assertEqual([part["chat_id"] for part in parts], [chat_id, chat_id])
        self.assertIn("<b>Answer</b>", parts[0]["text"])
        self.assertEqual(parts[0]["reply_parameters"]["message_id"], 23)
        self.assertNotIn("reply_parameters", parts[1])
        chat = tb.load_state()[str(chat_id)]
        self.assertEqual(chat["msgs"]["23"][0], chat["conv_id"])
        reply_ids = [mid for mid, params in zip(sent_ids, sent) if params.get("parse_mode") == "HTML"]
        self.assertEqual(len(reply_ids), 2)
        for mid in reply_ids:
            self.assertEqual(chat["msgs"][str(mid)][0], chat["conv_id"])
        self.assertEqual(chat["reply_msg"]["id"], reply_ids[-1])
        self.assertEqual(chat["reply_msg"]["text"], parts[-1]["text"])
        self.assertTrue(chat["reply_msg"]["html"])
        return agent.call_args, chat, sent

    def test_private_text_resumes_legacy_session_through_text_reply_port(self):
        call, chat, sent = self.text_turn({"42": {"agent": "fake", "session": "private-s"}},
                                          chat_id=42, message_id=23, date=1730000000)
        self.assertEqual(call.args, ("fake", "private-s", "follow up", 42, USER))
        self.assertEqual(len(sent), 2)
        self.assertEqual(chat["session"], "resumed")

    def test_text_from_unknown_user_never_crosses_the_text_turn_boundary(self):
        with patch.object(tb.chat_quotes, "inbound_text", wraps=tb.chat_quotes.inbound_text) as normalize:
            self.sqs.send("hello", user_id="999", chat_id=-1001234, group_interaction=True)
            self.pump(lambda: not self.sqs.messages and self.idle())
        normalize.assert_not_called()
        self.assertEqual((self.agent_log, self.tg.sent, self.bridge.state), ([], [], {}))

    def test_topic_group_quote_switches_to_saved_conversation_through_text_reply_port(self):
        chat_id = -1001234
        saved = {str(chat_id): {"agent": "fake", "session": "current-s", "conv_id": "current",
                               "convs": {"old": {"agent": "fake", "session": "old-s", "conv_id": "old"}},
                               "msgs": {"19": ["old", int(time.time())]}}}
        trace_id = "t_" + "a" * 16
        call, chat, sent = self.text_turn(
            saved, chat_id=chat_id, message_id=23, date=1730000000, group_interaction=True, update_id=81,
            trace_id=trace_id,
            reply_to={"message_id": 19, "from": "bot", "text": "earlier answer", "partial": True,
                      "name": None, "media": None},
        )
        self.assertEqual(call.args, ("fake", "old-s", "[Replying to part of the bot's message:]\n"
                                    "> earlier answer\n\nfollow up", chat_id, USER))
        self.assertEqual(call.kwargs["trace"]["trace_id"], trace_id)
        self.assertEqual(call.kwargs["trace"]["entry"], "telegram")
        self.assertEqual(chat["conv_id"], "old")
        self.assertEqual(chat["switch"]["message_id"], 23)
        self.assertEqual(sent[0]["reply_parameters"]["message_id"], 23)
        self.assertTrue(sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].startswith("chat:stay:"))

    def test_host_answered_during_slow_agent_turn_and_chat_kept_in_order(self):
        start = time.monotonic()
        self.sqs.send("first")
        self.pump(lambda: self.agent_log == ["first"])  # the slow turn is running
        self.sqs.send("second")
        self.sqs.send("/host")
        self.sqs.send("third")
        self.pump(lambda: any(t.startswith("HOST REPORT") for t in self.tg.texts()))
        host_at = time.monotonic() - start
        self.assertLess(host_at, self.agent_delay, "/host waited for the agent turn")
        # Only the reply to /host so far; "second" waits behind the running turn.
        self.assertEqual(len(self.tg.texts()), 1)
        self.assertIn("Chat: agent turn running 0m", self.tg.texts()[0])

        self.pump(lambda: len(self.tg.texts()) == 4)
        self.assertEqual(self.agent_log, ["first", "second", "third"])
        self.assertEqual(self.tg.texts()[1:], [MAIN + "reply to first", MAIN + "reply to second", MAIN + "reply to third"])
        # Waiting messages were re-received (visibility 0.3 s < 1 s turn) but each ran once,
        # and everything ends up deleted from the queue.
        self.pump(lambda: not self.sqs.messages)
        time.sleep(0.4)
        self.bridge.poll(wait=0.05)
        self.assertEqual(self.agent_log, ["first", "second", "third"])

    def test_sqs_error_mid_turn_does_not_stop_the_bridge(self):
        self.sqs.send("first")
        self.pump(lambda: self.agent_log == ["first"])  # the slow turn is running
        real = self.sqs.receive_message
        calls = []

        def flaky(**kw):
            calls.append(1)
            if len(calls) == 1:
                raise ConnectionError("network blip")
            return real(**kw)

        self.sqs.receive_message = flaky
        self.sqs.send("/host")
        stop = threading.Event()
        loop = threading.Thread(target=self.bridge.run, kwargs={"stop": stop, "wait": 0.05, "backoff": 0.05})
        loop.start()
        try:
            end = time.monotonic() + 10
            while MAIN + "reply to first" not in self.tg.texts():
                self.assertLess(time.monotonic(), end, f"timed out; sent={self.tg.texts()}")
                time.sleep(0.02)
        finally:
            stop.set()
            loop.join()
        self.assertGreater(len(calls), 1, "the loop didn't retry after the error")
        self.assertTrue(any(t.startswith("HOST REPORT") for t in self.tg.texts()))

    def test_waiting_messages_survive_a_bridge_restart(self):
        self.sqs.send("first")
        self.pump(lambda: self.agent_log == ["first"])
        self.sqs.send("second")
        self.pump(lambda: self.bridge.pending)
        # "Crash": a new bridge on the same queue; the old worker's in-flight turn is lost.
        self.bridge = chat_bridge.Bridge(notice_sender(self.tg), self.sqs, "q", {USER}, {})
        self.bridge.start()
        self.pump(lambda: "second" in self.agent_log and MAIN + "reply to second" in self.tg.texts())
        self.assertEqual(self.agent_log.count("first"), 1, "a started turn must not be replayed")

    def test_fast_command_from_unknown_user_is_ignored(self):
        self.sqs.send("/host", user_id="999")
        self.pump(lambda: not self.sqs.messages)
        self.assertEqual(self.tg.texts(), [])

    def test_usage_answered_during_slow_agent_turn(self):
        self.sqs.send("first")
        self.pump(lambda: self.agent_log == ["first"])  # the slow turn is running
        self.sqs.send("/usage")
        self.pump(lambda: any(t.startswith("HOST REPORT") for t in self.tg.texts()))
        self.assertNotIn(MAIN + "reply to first", self.tg.texts())

    def test_command_names(self):
        for cmd, name in (("/host", "host"), ("/job abc123", "job"), ("/Host@my_bot x", "host"),
                          ("/usage", "usage"), ("/new codex hi", "new")):
            self.assertEqual(tb.command_name(cmd), name)
            self.assertIn(name, tb.COMMANDS)
        self.assertNotIn("hostname", tb.COMMANDS)

    # --- /new and the fast path ---

    def chat_state(self):
        with self.bridge.lock:
            return dict(self.bridge.state.get("1") or {})

    def test_new_stops_the_running_turn_and_drops_waiting_messages(self):
        self.agent_delay = 5.0
        self.sqs.send("first")
        self.pump(lambda: self.agent_log == ["first"])  # the slow turn is running
        self.sqs.send("second")  # waits behind it
        self.sqs.send("third", chat_id=2)  # another chat: not affected
        self.sqs.send("do the task", task={"id": "t1", "summary": "Daily"})  # not conversation
        self.pump(lambda: len(self.bridge.pending) == 3)
        start = time.monotonic()
        self.sqs.send("/new")
        self.pump(lambda: any(t.startswith("🆕 New conversation") for t in self.tg.texts()))
        self.assertLess(time.monotonic() - start, 1.0, "/new waited for the running turn")
        self.assertEqual(self.tg.texts()[0],
                         "🆕 New conversation\nProfile: legacy:fake:main\nStopped the unfinished reply.\nDropped 1 waiting message.")
        self.pump(lambda: self.aborted == ["first"])
        self.agent_delay = 0.05
        self.pump(lambda: len(self.tg.texts()) == 3)
        time.sleep(0.2)
        self.assertNotIn("second", self.agent_log)
        self.assertNotIn(MAIN + "reply to first", self.tg.texts(), "a killed turn sends nothing")
        self.assertIn("**⏰ t1 · Daily**\nRan on fake \\(main\\)\\.\n\nreply to do the task", self.tg.texts())
        self.assertIn(MAIN + "reply to third", self.tg.texts())
        chat = self.chat_state()
        self.assertEqual({k: chat.get(k) for k in ("profile_id", "session", "new_at", "history", "title")},
                         {"profile_id": "legacy:fake:main", "session": None, "new_at": 9, "history": None,
                          "title": None}, "nothing saved from the killed turn")
        self.pump(lambda: not self.sqs.messages)

    def test_new_does_not_stop_a_scheduled_task(self):
        self.sqs.send("do the task", task={"id": "t1", "summary": "Daily"})
        self.pump(lambda: self.agent_log == ["do the task"])
        self.sqs.send("/new")
        self.pump(lambda: "🆕 New conversation\nProfile: legacy:fake:main" in self.tg.texts())
        self.pump(lambda: len(self.tg.texts()) == 2)
        self.assertEqual(self.aborted, [])
        self.assertEqual(self.tg.texts()[1], "**⏰ t1 · Daily**\nRan on fake \\(main\\)\\.\n\nreply to do the task")

    def marker(self):
        return json.loads(self.marker_path.read_text())

    def idle(self):
        with self.bridge.cond:
            return not self.bridge.running and not self.bridge.pending

    def test_task_alone_leaves_a_task_marker(self):
        self.agent_delay = 0.3
        self.sqs.send("ping", task={"id": "t1", "summary": "Daily"})
        self.pump(lambda: self.agent_log == ["ping"])
        self.assertEqual(self.marker()["kind"], "busy")  # running: normal clock
        self.pump(lambda: len(self.tg.texts()) == 1 and self.idle())
        m = self.marker()
        self.assertEqual((m["kind"], m["task_id"], m["human_at"]), ("task", "t1", 0))

    def test_chat_after_a_task_resets_to_the_normal_clock(self):
        self.agent_delay = 0.2
        self.sqs.send("ping", task={"id": "t1"})
        self.pump(lambda: len(self.tg.texts()) == 1 and self.idle())
        self.sqs.send("/host")
        self.pump(lambda: len(self.tg.texts()) == 2)
        self.assertEqual(self.marker()["kind"], "chat")

    def test_chat_during_a_task_keeps_the_normal_clock_afterwards(self):
        self.sqs.send("ping", task={"id": "t1"})
        self.pump(lambda: self.agent_log == ["ping"])
        self.sqs.send("hello")
        self.pump(lambda: len(self.tg.texts()) == 2 and self.idle())
        self.assertEqual(self.marker()["kind"], "chat")

    def test_restart_mid_task_does_not_leave_a_stale_busy_marker(self):
        self.agent_delay = 0.1
        stale = {"kind": "busy", "task_id": "old", "since": 1, "human_at": 1}
        self.marker_path.write_text(json.dumps(stale))
        before = int(time.time())
        # A new bridge process (deploy restart) on the same marker; the old one is still idle.
        from ra_common import destinations

        real_registry = tb.named_profiles.registry

        def registry(profiles):
            return real_registry(profiles) | {
                dest.ref: dest for dest in (destinations.builtin("other-main", "other", "main", name="other-main"),)
            }

        self.enterContext(patch.object(tb.named_profiles, "registry", side_effect=registry))
        self.bridge = chat_bridge.Bridge(notice_sender(self.tg), self.sqs, "q", {USER}, {}, marker_path=self.marker_path,
                                activity=lambda: 0, owner=USER)
        self.assertEqual(self.marker()["kind"], "chat")
        self.bridge.start()
        self.sqs.send("ping", task={"id": "t2"})
        self.pump(lambda: len(self.tg.texts()) == 1 and self.idle())
        m = self.marker()
        self.assertEqual((m["kind"], m["task_id"]), ("task", "t2"))
        self.assertGreaterEqual(m["human_at"], before, "the stale human_at must not be reused")

    def test_two_tasks_close_together_stay_busy_until_both_ran(self):
        self.sqs.send("a", task={"id": "ta"})
        self.pump(lambda: self.agent_log == ["a"])
        self.sqs.send("b", task={"id": "tb"})
        self.pump(lambda: len(self.tg.texts()) == 1)
        self.assertEqual(self.marker()["kind"], "busy", "b is waiting or running")
        self.pump(lambda: len(self.tg.texts()) == 2 and self.idle())
        self.assertEqual((self.marker()["kind"], self.marker()["task_id"]), ("task", "tb"))

    def test_new_with_message_runs_it_as_the_next_turn(self):
        self.sqs.send("first")
        self.pump(lambda: self.agent_log == ["first"])
        self.sqs.send("/new -- what now")
        self.pump(lambda: MAIN + "reply to what now" in self.tg.texts())
        self.assertEqual(self.agent_log, ["first", "what now"])
        self.assertEqual(self.tg.texts(), ["🆕 New conversation\nProfile: legacy:fake:main\nStopped the unfinished reply.",
                                           MAIN + "reply to what now"])
        self.assertEqual(self.chat_state()["session"], "sess")
        self.pump(lambda: not self.sqs.messages)
        time.sleep(0.4)  # re-delivery after the visibility timeout must not run it twice
        self.bridge.poll(wait=0.05)
        self.assertEqual(self.agent_log, ["first", "what now"])

    def test_agent_answers_immediately_and_sees_new(self):
        tb.chat_agents = lambda: ["fake", "other"]
        self.sqs.send("first")
        self.pump(lambda: self.agent_log == ["first"])
        self.sqs.send("/agent")
        self.pump(lambda: any(t.startswith("🤖 Chat profile\nProfile: legacy:fake:main") for t in self.tg.texts()))
        self.sqs.send("/new other-main")
        self.sqs.send("/agent")
        self.pump(lambda: any(t.startswith("🤖 Chat profile\nProfile: other-main") for t in self.tg.texts()))
        self.assertNotIn(MAIN + "reply to first", self.tg.texts())
        self.assertIn("🆕 New conversation\nProfile: other-main\nStopped the unfinished reply.", self.tg.texts())

    # --- /new vs SQS reordering (standard queue: no ordering guarantee) ---

    def test_older_new_received_after_a_newer_message_started_reruns_it(self):
        self.agent_delay = 5.0
        self.sqs.send("hello", sent=1000)  # sent after the /new, but received first
        self.pump(lambda: self.agent_log == ["hello"])
        self.agent_delay = 0.05
        self.sqs.send("/new", sent=900)
        self.pump(lambda: MAIN + "reply to hello" in self.tg.texts())
        self.assertEqual(self.tg.texts(), ["🆕 New conversation\nProfile: legacy:fake:main", MAIN + "reply to hello"],
                         "not 'Stopped the unfinished reply': the newer message isn't lost")
        self.assertEqual((self.aborted, self.agent_log), (["hello"], ["hello", "hello"]))
        chat = self.chat_state()
        self.assertEqual((chat["session"], chat["new_at"], len(chat["history"])), ("sess", 900, 2))

    def test_message_sent_before_new_but_received_after_is_dropped(self):
        self.sqs.send("/new", sent=1000)
        self.pump(lambda: "🆕 New conversation\nProfile: legacy:fake:main" in self.tg.texts())
        self.sqs.send("old", sent=900)
        self.sqs.send("fresh", sent=1100)
        self.pump(lambda: MAIN + "reply to fresh" in self.tg.texts())
        self.pump(lambda: not self.sqs.messages)
        self.assertEqual(self.agent_log, ["fresh"])
        self.assertCountEqual(self.tg.texts(), ["🆕 New conversation\nProfile: legacy:fake:main", MAIN + "reply to fresh"])

    def test_older_new_after_a_newer_new_is_ignored(self):
        tb.chat_agents = lambda: ["fake", "other"]
        self.agent_delay = 0.05
        self.sqs.send("/new other-main", sent=1000)
        self.sqs.send("hi", sent=1100)
        self.pump(lambda: "[other-main] reply to hi" in self.tg.texts())
        self.sqs.send("/new", sent=900)  # e.g. its delete failed and SQS redelivered it
        self.pump(lambda: not self.sqs.messages)
        chat = self.chat_state()
        self.assertEqual((chat["profile_id"], chat["session"]), ("other-main", "sess"), "conversation kept")
        self.assertEqual(self.tg.texts().count("🆕 New conversation\nProfile: other-main"), 1)
        self.assertEqual(len(self.tg.texts()), 2)

    def test_repeated_new_with_message_after_restart_queues_it_without_reset(self):
        self.agent_delay = 0.05
        self.bridge.state["1"] = {"agent": "fake", "session": None, "new_at": 1000}
        self.sqs.send("/new -- hello", sent=1000)  # applied before a restart; hello never ran
        self.pump(lambda: MAIN + "reply to hello" in self.tg.texts())
        self.assertEqual(self.tg.texts(), [MAIN + "reply to hello"])
        self.assertEqual(self.agent_log, ["hello"])

    def test_refused_new_stops_and_drops_nothing(self):
        self.sqs.send("first")
        self.pump(lambda: self.agent_log == ["first"])
        self.sqs.send("second")
        self.sqs.send("/new fake alt")  # That profile is unknown or retired.
        self.pump(lambda: "❌ Not changed, still using legacy:fake:main" in self.tg.texts())
        self.pump(lambda: MAIN + "reply to second" in self.tg.texts())
        self.assertEqual((self.aborted, self.agent_log), ([], ["first", "second"]))
        self.assertIn("❌ Not changed, still using legacy:fake:main", self.tg.texts())

    def test_replayed_new_is_not_revalidated(self):
        # Applied before a restart (the account was usable then); its message never ran.
        self.agent_delay = 0.05
        self.bridge.state["1"] = {"agent": "fake", "account": "alt", "session": None, "new_at": 1000}
        self.sqs.send("/new claude-alt -- hello", sent=1000)
        self.sqs.send("/new alt", sent=900)  # older, redelivered
        self.pump(lambda: "[legacy:fake:alt] reply to hello" in self.tg.texts())
        self.pump(lambda: not self.sqs.messages)
        self.assertEqual(self.tg.texts(), ["[legacy:fake:alt] reply to hello"], "no 'Nothing changed' for a replay")

    def test_unknown_command_is_answered_immediately(self):
        self.sqs.send("first")
        self.pump(lambda: self.agent_log == ["first"])
        self.sqs.send("/frobnicate now")
        self.pump(lambda: tb.UNKNOWN in self.tg.texts())
        self.assertNotIn(MAIN + "reply to first", self.tg.texts())
        self.assertEqual(self.agent_log, ["first"])

    def test_new_from_unknown_user_is_ignored(self):
        self.sqs.send("first")
        self.pump(lambda: self.agent_log == ["first"])
        self.sqs.send("/new", user_id="999")
        self.pump(lambda: MAIN + "reply to first" in self.tg.texts())
        self.assertEqual(self.aborted, [])


FAKE_PROVIDER = r"""
provider_chat() {
  cat >"$OUT/stdin"
  if [ -n "${DETACHED:-}" ]; then
    setsid sleep 60 &   # leaves the process group but keeps stdout/stderr open
    echo $! >"$OUT/child"
    wait
  fi
  if [ -n "${SLOW:-}" ]; then
    sleep 60 &
    echo $! >"$OUT/child"
    wait
  fi
  printf '{"session_id":"s1","text":"[Now: Monday 2026-01-01 00:00 UTC]\\nhello","error":null}\n'
}
"""


class RunAgentTest(unittest.TestCase):
    """run_agent against a fake provider.sh (real bash, real process group)."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp)
        (self.tmp / "lib").mkdir()
        (self.tmp / "lib/common.sh").write_text("")
        support.write_provider(self.tmp, "fake", FAKE_PROVIDER)
        for k, v in {"RA_ROOT": self.tmp, "TIMEZONE": "America/Los_Angeles"}.items():
            self.addCleanup(setattr, tb, k, getattr(tb, k))
            setattr(tb, k, v)
        os.environ["OUT"] = str(self.tmp)
        self.addCleanup(os.environ.pop, "OUT", None)
        self.addCleanup(os.environ.pop, "SLOW", None)
        self.addCleanup(os.environ.pop, "DETACHED", None)

    def wait_for_child(self):
        child, start = self.tmp / "child", time.monotonic()
        while not child.exists() or not child.read_text().strip():
            self.assertLess(time.monotonic() - start, 10)
            time.sleep(0.02)
        pid = int(child.read_text())
        self.addCleanup(lambda: os.kill(pid, 9) if pathlib.Path(f"/proc/{pid}").exists() else None)
        return pid

    def patch(self, **kw):
        for k, v in kw.items():
            self.addCleanup(setattr, tb, k, getattr(tb, k))
            setattr(tb, k, v)

    def test_provider_uses_host_settings_captured_before_preflight(self):
        cfg = self.tmp / "config.json"
        cfg.write_text('{"settings":{"model":"before"}}')
        common = support.ROOT / "host/lib/common.sh"
        (self.tmp / "lib/common.sh").write_text(common.read_text())
        support.write_provider(self.tmp, "fake", """
provider_chat() {
    cat >/dev/null
    [ -z "${RA_LAUNCH_SETTINGS+x}" ] || return 1
    jq -nc --arg model "$(setting model default)" '{session_id:"s1",text:$model,error:null}'
}
""")
        read_text = pathlib.Path.read_text
        reads = []

        def read(path, *args, **kwargs):
            if path == cfg:
                reads.append(path)
            return read_text(path, *args, **kwargs)

        def preflight(*_):
            cfg.write_text('{"settings":{"model":"after"}}')

        with (patch.object(tb.host_config, "HOST_CONFIG", cfg),
              patch.object(pathlib.Path, "read_text", read),
              patch.object(tb.gpu_wake, "before_turn", side_effect=preflight)):
            self.assertEqual(tb.run_agent("fake", None, "first")[1], "before")
            self.assertEqual(reads, [cfg])
            self.assertEqual(tb.run_agent("fake", None, "second")[1], "after")
            self.assertEqual(reads, [cfg, cfg])

    def test_abort_does_not_hang_on_a_detached_descendant(self):
        self.patch(KILL_WAIT=0.3)
        os.environ["DETACHED"] = "1"
        turn, result = tb.Turn("1"), {}
        t = threading.Thread(target=lambda: result.update(r=tb.run_agent("fake", None, "hi", turn=turn)))
        t.start()
        self.wait_for_child()
        start = time.monotonic()
        turn.abort()
        t.join(10)
        self.assertFalse(t.is_alive(), "the worker hung on pipes held by a detached process")
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(result["r"], (None, "", None))

    def test_timeout_kills_and_does_not_hang(self):
        self.patch(KILL_WAIT=0.3, RUN_TIMEOUT=0.5)
        os.environ["DETACHED"] = "1"
        start = time.monotonic()
        session, reply, limit = tb.run_agent("fake", None, "hi")
        self.assertLess(time.monotonic() - start, 5)
        self.assertIsNone(session)
        self.assertIn("took longer than", reply)

    def test_message_starts_with_fresh_now_line_and_reply_has_none(self):
        session, reply, limit = tb.run_agent("fake", None, "remind me at 8:30pm")
        self.assertEqual((session, reply, limit), ("s1", "hello", None))
        first, rest = (self.tmp / "stdin").read_text().split("\n", 1)
        self.assertRegex(first, r"^\[Now: \w+day \d{4}-\d{2}-\d{2} \d{2}:\d{2} America/Los_Angeles\]$")
        self.assertEqual(rest, "remind me at 8:30pm")

    def test_now_line_stays_out_of_history_and_replies(self):
        self.patch(chat_agents=lambda: ["fake"], default_agent=lambda: "fake",
                   STATE_FILE=self.tmp / "chats.json")
        tg, state = FakeTelegram(), {}
        for text in ("one", "two"):
            tb.handle(notice_sender(tg), {USER}, state, {"chat_id": 1, "user_id": USER, "text": text})
        self.assertEqual(tg.texts(), ["[legacy:fake:main · default] hello"] * 2)
        self.assertEqual([h["text"] for h in state["1"]["history"]], ["one", "hello", "two", "hello"])

    def test_abort_kills_the_whole_process_group(self):
        os.environ["SLOW"] = "1"
        turn = tb.Turn("1")
        result = {}
        t = threading.Thread(target=lambda: result.update(r=tb.run_agent("fake", None, "hi", turn=turn)))
        start = time.monotonic()
        t.start()
        child = self.tmp / "child"
        while not child.exists() or not child.read_text().strip():
            self.assertLess(time.monotonic() - start, 10)
            time.sleep(0.02)
        turn.abort()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(result["r"], (None, "", None))
        pid = int(child.read_text())
        end = time.monotonic() + 3
        while pathlib.Path(f"/proc/{pid}").exists() and time.monotonic() < end:  # reaped by init
            time.sleep(0.05)
        alive = pathlib.Path(f"/proc/{pid}/stat").exists() and \
            pathlib.Path(f"/proc/{pid}/stat").read_text().split(")")[1].split()[0] != "Z"
        self.assertFalse(alive, "the provider's child process survived the abort")

    def test_abort_before_start_kills_at_once(self):
        os.environ["SLOW"] = "1"
        turn = tb.Turn("1")
        turn.abort()
        start = time.monotonic()
        self.assertEqual(tb.run_agent("fake", None, "hi", turn=turn), (None, "", None))
        self.assertLess(time.monotonic() - start, 10)


class InstructionsTest(unittest.TestCase):
    """instructions(): lib/prompts/agent-tasks.md with its placeholders filled in."""

    def test_placeholders_filled(self):
        files = pathlib.Path("/srv/agent/home/files")
        for k, v in {"TIMEZONE": "Asia/Shanghai"}.items():
            self.addCleanup(setattr, tb, k, getattr(tb, k))
            setattr(tb, k, v)
        orig = tb.chat_files.FILES_DIR
        self.addCleanup(setattr, tb.chat_files, "FILES_DIR", orig)
        tb.chat_files.FILES_DIR = files
        text = tb.instructions()
        self.assertNotRegex(text, r"\{[A-Z_]+\}")
        self.assertIn("Asia/Shanghai", text)
        self.assertIn(f"`{files}/YYYY-MM-DD/`", text)
        self.assertIn(f"look in `{files}`", text)


@unittest.skipUnless(pathlib.Path("/proc/meminfo").exists(), "needs Linux /proc (the host is Linux)")
class HostReportTest(unittest.TestCase):
    def test_report_reads_this_machine(self):
        import host_status
        text = host_status.report("Chat: idle")
        for part in ("RAM", "Disk /", "Load", "CPUs"):
            self.assertIn(part, text.detail)
        for part in ("Dev jobs", "Chat: idle", "Auto-stop"):
            self.assertIn(part, text.removesuffix(text.detail))
        self.assertLess(len(text), 1000)


class SchedulerTest(unittest.TestCase):
    """Bridge.pick: one turn per chat in order, MAX_TURNS in all, tasks never take the last slot, a read-only
    turn alone. No workers: pending and running are set by hand."""

    def setUp(self):
        self.bridge = chat_bridge.Bridge(notice_sender(FakeTelegram()), None, "q", {USER}, {})
        self.seq = 0

    def add(self, chat, **body):
        self.seq += 1
        mid = f"m{self.seq}"
        with self.bridge.cond:
            self.bridge.enqueue(mid, {"handle": None, "sent": self.seq, "body": {"chat_id": chat, "user_id": USER,
                                                                                  **body}})
        return mid

    def run_one(self, chat, kind="chat", body=None):
        turn = tb.Turn(str(chat), kind, self.bridge.lock, 0, body or {})
        turn.exclusive = bridge_workers.exclusive(body or {})
        self.bridge.running[str(chat)] = turn
        return turn

    def pick(self):
        with self.bridge.cond:
            return self.bridge.pick()

    def test_one_turn_per_chat_and_in_order(self):
        a1, a2 = self.add(1, text="a1"), self.add(1, text="a2")
        b1 = self.add(2, text="b1")
        self.assertEqual(self.pick(), a1)
        del self.bridge.pending[a1]
        self.run_one(1)
        self.assertEqual(self.pick(), b1, "chat 1 is busy: chat 2 runs beside it, a2 waits")
        del self.bridge.pending[b1]
        self.assertIsNone(self.pick(), "a2 waits for a1, never runs beside it")
        self.bridge.running.clear()
        self.assertEqual(self.pick(), a2)

    def test_a_newer_message_never_passes_an_older_one_of_the_same_chat(self):
        self.run_one(9, "task")  # the task slot is taken
        t = self.add(1, text="later", task={"id": "t1"})
        self.add(1, text="chat message after the task")
        self.assertNotEqual(self.pick(), t)
        self.assertIsNone(self.pick(), "chat 1's task is first in its lane and has to wait: so does its chat")

    def test_cap(self):
        self.assertEqual(bridge_workers.MAX_TURNS, 2)
        self.run_one(1)
        self.run_one(2)
        self.add(3, text="c")
        self.assertIsNone(self.pick(), "2 turns run: the third chat waits")
        del self.bridge.running["2"]
        self.assertIsNotNone(self.pick())

    def test_tasks_never_take_the_last_slot(self):
        self.run_one(1, "task")
        task = self.add(2, text="t", task={"id": "t2"})
        self.assertIsNone(self.pick(), "a second task would leave no slot for a chat")
        chat = self.add(3, text="hi")
        self.assertEqual(self.pick(), chat, "the owner's chat gets the free slot")
        del self.bridge.pending[chat]
        self.bridge.running.clear()
        self.run_one(1)  # a chat turn: the other slot may go to a task
        self.assertEqual(self.pick(), task)

    def test_every_task_like_kind_counts_as_a_task(self):
        self.run_one(1, "task")
        for body in ({"mail": {"forwards": []}}, {"jobfail": {"job": "j1"}}, {"decision": {"conv_id": "c"}},
                     {"task": {"id": "t", "kind": "followup"}}):
            mid = self.add(2, **body)
            self.assertIsNone(self.pick(), body)
            del self.bridge.pending[mid]

    def test_read_only_turn_runs_alone(self):
        jobfail = {"jobfail": {"job": "j1"}}
        self.run_one(1)
        mid = self.add(2, **jobfail)
        self.assertIsNone(self.pick(), "it waits until nothing else runs")
        self.bridge.running.clear()
        self.assertEqual(self.pick(), mid)
        del self.bridge.pending[mid]
        self.run_one(2, "task", jobfail)
        self.add(3, text="hi")
        self.assertIsNone(self.pick(), "nothing starts beside it: root counts the whole service as read-only")

    def test_nothing_starts_while_stopping(self):
        self.add(1, text="x")
        self.bridge.stopping = True
        self.assertIsNone(self.pick())


def drain_events():
    """This test's bridge.drain action events, oldest first."""
    out = []
    for f in sorted(pathlib.Path(os.environ["RA_TRACES"], "turns").glob("*.jsonl")):
        out += [e for e in map(json.loads, f.read_text().splitlines()) if e.get("action") == "bridge.drain"]
    return out


class ConcurrencyTest(unittest.TestCase):
    """Two chats at once through the real workers (fake SQS/Telegram/agent)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.enterContext(patch.object(tb.job_routes, "problem", return_value=None))
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(patch.dict(os.environ, RA_TRACES=self.tmp.name))
        patches = {"STATE_FILE": pathlib.Path(self.tmp.name) / "chats.json", "chat_agents": lambda: ["fake"],
                   "default_agent": lambda: "fake", "run_agent": self.fake_agent}
        for k, v in patches.items():
            self.addCleanup(setattr, tb, k, getattr(tb, k))
            setattr(tb, k, v)
        self.lock = threading.Lock()
        self.running, self.peak, self.log, self.aborted, self.queues = set(), 0, [], [], {}
        self.release = threading.Event()
        self.sqs, self.tg = FakeSQS(), FakeTelegram()
        self.bridge = chat_bridge.Bridge(notice_sender(self.tg), self.sqs, "q", {USER}, {})
        self.bridge.start()
        self.addCleanup(self.finish_turns)

    def finish_turns(self):
        # An interrupted task keeps running after drain returns. Finish it before restoring
        # the shared mocks and removing this test's state and traces.
        self.release.set()
        with self.bridge.cond:
            self.assertTrue(self.bridge.cond.wait_for(lambda: not self.bridge.running, timeout=10))

    def fake_agent(self, agent, session, text, chat_id=None, user_id=None, turn=None, account=None, trace=None,
                   task_kind=None, **route):
        turn = turn or tb.current_turn()
        with self.lock:
            self.running.add(text)
            self.peak = max(self.peak, len(self.running))
            self.log.append(("start", text))
            self.queues[text] = tb.Turn.queue_of(turn)
        while not self.release.is_set() and not turn.aborted:
            time.sleep(0.01)
        with self.lock:
            self.running.discard(text)
            self.log.append(("end", text))
            if turn.aborted:
                self.aborted.append(text)
        return (None, "", None) if turn.aborted else ("sess", f"reply to {text}", None)

    def pump(self, until, timeout=10):
        end = time.monotonic() + timeout
        while not until():
            self.assertLess(time.monotonic(), end, f"timed out; log={self.log} sent={self.tg.texts()}")
            self.bridge.poll(wait=0.05)

    def started(self, *texts):
        with self.lock:
            return all(("start", t) in self.log for t in texts)

    def idle(self):
        with self.bridge.cond:
            return not self.bridge.running and not self.bridge.pending

    def test_two_chats_run_at_once_one_chat_stays_in_order(self):
        self.sqs.send("a1", chat_id=1)
        self.sqs.send("a2", chat_id=1)
        self.sqs.send("b1", chat_id=2)
        self.pump(lambda: self.started("a1", "b1"))
        self.assertNotIn(("start", "a2"), self.log, "a2 waits behind a1")
        self.release.set()
        self.pump(lambda: len(self.tg.texts()) == 3 and self.idle())
        self.assertEqual(self.peak, 2)
        self.assertLess(self.log.index(("end", "a1")), self.log.index(("start", "a2")))
        q = self.queues["b1"]
        self.assertEqual(q["concurrency"], 2)
        self.assertGreaterEqual(q["queue_ms"], 0)
        self.assertGreaterEqual(self.queues["a2"]["queue_ms"], self.queues["a2"]["slot_wait_ms"],
                                "a2 waited for its own chat, not for a slot")

    def test_cap_holds_with_three_chats(self):
        for chat in (1, 2, 3):
            self.sqs.send(f"c{chat}", chat_id=chat)
        self.pump(lambda: len(self.running) == 2)
        time.sleep(0.2)
        self.bridge.poll(wait=0.05)
        self.assertEqual(len(self.running), 2, "the third chat waits for a slot")
        self.assertIn("Chat: 2 agent turns running", self.bridge.bridge_note())
        self.release.set()
        self.pump(lambda: len(self.tg.texts()) == 3 and self.idle())
        self.assertEqual(self.peak, 2)
        waits = sorted(self.queues[t]["slot_wait_ms"] for t in ("c1", "c2", "c3"))
        self.assertGreater(waits[-1], 100, "the third chat's wait was for a slot (traced as slot_wait_ms)")

    def test_task_turns_leave_a_slot_for_chat(self):
        self.sqs.send("task a", chat_id=1, task={"id": "ta"})
        self.sqs.send("task b", chat_id=2, task={"id": "tb"})
        self.pump(lambda: self.started("task a"))
        self.sqs.send("owner chat", chat_id=3)
        self.pump(lambda: self.started("owner chat"))
        self.assertNotIn(("start", "task b"), self.log, "only one task at a time")
        self.release.set()
        self.pump(lambda: len(self.tg.texts()) == 3 and self.idle())

    def test_new_stops_only_its_own_chat(self):
        self.sqs.send("a1", chat_id=1)
        self.sqs.send("b1", chat_id=2)
        self.pump(lambda: self.started("a1", "b1"))
        self.sqs.send("/new", chat_id=2)
        self.pump(lambda: self.aborted == ["b1"])
        self.assertIn("a1", self.running, "chat 1's turn goes on")
        self.release.set()
        self.pump(lambda: MAIN + "reply to a1" in self.tg.texts() and self.idle())
        self.assertNotIn(MAIN + "reply to b1", self.tg.texts())

    def test_drain_waits_then_reports_interrupted_turns(self):
        self.sqs.send("a1", chat_id=1)
        self.sqs.send("t1", chat_id=2, task={"id": "t1"})
        self.pump(lambda: self.started("a1", "t1"))
        self.sqs.send("later", chat_id=3)
        self.assertEqual(self.bridge.drain(0.2), 2)
        notes = [s for s in self.tg.sent if s["text"].startswith("⚠️ Reply interrupted")]
        self.assertEqual(sorted(n["chat_id"] for n in notes), [1, 2])
        self.assertIn("Send your message again.", next(n["text"] for n in notes if n["chat_id"] == 1))
        end = time.monotonic() + 5
        while "a1" not in self.aborted and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(self.aborted, ["a1"], "the chat turn is stopped; the task ends with the process")
        event = [e for e in drain_events() if e["reason"] == "interrupted"][-1]
        self.assertEqual((event["outcome"], event["reason"]), ("ok", "interrupted"))
        self.assertEqual({k: event["meta"][k] for k in ("running", "interrupted", "chat", "task")},
                         {"running": 2, "interrupted": 2, "chat": 1, "task": 1})
        self.bridge.poll(wait=0.05)
        time.sleep(0.1)
        self.assertNotIn(("start", "later"), self.log, "nothing new starts while stopping; it stays in SQS")
        self.release.set()

    def test_drain_with_nothing_running_returns_at_once(self):
        start = time.monotonic()
        self.assertEqual(self.bridge.drain(5), 0)
        self.assertLess(time.monotonic() - start, 1)
        event, = drain_events()
        self.assertEqual((event["reason"], event["meta"]["running"]), (None, 0))


if __name__ == "__main__":
    unittest.main()
