"""Offline tests for host/lib/telegram_bridge.py: fake SQS and Telegram, no network, no AWS.

Run: make test   (or: python -m unittest discover -s tests)
"""

import json
import pathlib
import sys
import tempfile
import threading
import time
import types
import unittest

# No __pycache__ inside host/: Terraform zips that directory for the host.
sys.dont_write_bytecode = True
LIB = pathlib.Path(__file__).resolve().parent.parent / "host/lib"
sys.path.insert(0, str(LIB))
# The bridge creates boto3 clients at import time; a stub keeps the test offline.
sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda *a, **k: None))
import telegram_bridge as tb  # noqa: E402

USER = "42"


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

    def send(self, text, **extra):
        with self.lock:
            self.seq += 1
            mid = f"m{self.seq}"
            body = {"chat_id": 1, "user_id": USER, "text": text, "message_id": self.seq, **extra}
            self.messages[mid] = {"body": json.dumps(body), "sent": self.seq, "visible_at": 0}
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


class FakeTelegram:
    def __init__(self):
        self.sent = []  # (monotonic time, chat_id, text)

    def send(self, chat_id, text, reply_to=None, buttons=None):
        self.sent.append((time.monotonic(), chat_id, text))
        self.buttons = buttons

    def typing_while(self, chat_id, stop):
        stop.wait()

    def texts(self):
        return [t for _, _, t in self.sent]


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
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
        self.agent_delay = 1.0
        self.sqs = FakeSQS()
        self.tg = FakeTelegram()
        self.bridge = tb.Bridge(self.tg, self.sqs, "q", {USER}, {})
        self.bridge.start()

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(tb, k, v)
        self.tmp.cleanup()

    def fake_agent(self, agent, session, text, chat_id=None, user_id=None):
        self.agent_log.append(text)
        time.sleep(self.agent_delay)
        return "sess", f"reply to {text}", None

    def pump(self, until, timeout=10):
        """Runs the main loop (short polls) until `until()` is true."""
        end = time.monotonic() + timeout
        while not until():
            self.assertLess(time.monotonic(), end, f"timed out; sent={self.tg.texts()}")
            self.bridge.poll(wait=0.05)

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
        self.assertEqual(self.tg.texts()[1:], ["reply to first", "reply to second", "reply to third"])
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
            while "reply to first" not in self.tg.texts():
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
        self.bridge = tb.Bridge(self.tg, self.sqs, "q", {USER}, {})
        self.bridge.start()
        self.pump(lambda: "second" in self.agent_log and "reply to second" in self.tg.texts())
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
        self.assertNotIn("reply to first", self.tg.texts())

    def test_jobs_commands_use_fast_path(self):
        for cmd in ("/host", "/jobs", "/job abc123", "/stopjob abc123", "/host@my_bot"):
            self.assertTrue(tb.FAST_COMMAND.match(cmd), cmd)
        for cmd in ("/hostname", "/new", "/agent", "hello /host"):
            self.assertFalse(tb.FAST_COMMAND.match(cmd), cmd)


@unittest.skipUnless(pathlib.Path("/proc/meminfo").exists(), "needs Linux /proc (the host is Linux)")
class HostReportTest(unittest.TestCase):
    def test_report_reads_this_machine(self):
        import host_status
        text = host_status.report("Chat: idle")
        for part in ("RAM", "Disk /", "Load", "CPUs", "Dev jobs", "Chat: idle", "Auto-stop"):
            self.assertIn(part, text)
        self.assertLess(len(text), 1000)


if __name__ == "__main__":
    unittest.main()
