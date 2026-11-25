"""Offline tests: the Telegram command list lives in one place and every copy agrees.

  commands.MENU / commands.HELP   bot menu (setMyCommands, made by scripts/wake-setup.sh) and /help
  handler.COMMANDS                where the Lambda routes each command
  telegram_bridge.COMMANDS        what the host's chat bridge answers

Fake SQS/Telegram/EC2. No network, no AWS.
"""

import json
import os
import pathlib
import re
import subprocess
import sys
import types
import unittest
from datetime import datetime, timezone

# No __pycache__ inside src/ or host/: Terraform zips those directories.
sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "terraform/modules/wake-bot/src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(ROOT / "host/lib"))
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda *a, **k: None))
import commands  # noqa: E402
import telegram_bridge as tb  # noqa: E402

h = None


def setUpModule():
    # Imported here, after discovery: test_wake_bot_deploy imports handler with its own fake boto3.
    global h
    import handler
    h = handler


def help_commands():
    return set(re.findall(r"(?:^|\s|\()/([a-z]+)", h.HELP))


class MenuTest(unittest.TestCase):
    def test_handler_uses_the_shared_help(self):
        self.assertIs(h.HELP, commands.HELP)

    def test_every_menu_command_is_routed_and_in_help(self):
        names = [c for c, _ in commands.MENU]
        self.assertEqual(len(names), len(set(names)), "duplicate menu entry")
        for c, desc in commands.MENU:
            self.assertRegex(c, r"^[a-z0-9_]{1,32}$", "Telegram's command name rules")
            self.assertTrue(0 < len(desc) <= 256, c)
            self.assertIn(c, h.COMMANDS, f"/{c} is in MENU but not in the Lambda's COMMANDS")
            self.assertIn(c, help_commands(), f"/{c} is in MENU but not in HELP")

    def test_commands_py_is_dependency_free(self):
        # wake-setup.sh runs it on the laptop with `python3 -I`: stdlib only, no boto3.
        out = subprocess.run([sys.executable, "-I", str(SRC / "commands.py")], check=True,
                             capture_output=True, text=True, env={"PYTHONDONTWRITEBYTECODE": "1"}).stdout
        self.assertEqual(json.loads(out), {"commands": [{"command": c, "description": d}
                                                        for c, d in commands.MENU]})
        self.assertNotRegex((SRC / "commands.py").read_text(), r"(?m)^\s*(import|from)\s+(?!json\b)")

    def test_wake_setup_uses_the_generated_menu(self):
        script = (ROOT / "scripts/wake-setup.sh").read_text()
        self.assertIn("terraform/modules/wake-bot/src/commands.py", script)
        self.assertNotIn('"command":', script, "no hand-written menu JSON")


def help_commands():
    return set(re.findall(r"(?:^|\s|\()/([a-z]+)", h.HELP))


class CommandTableTest(unittest.TestCase):
    """Every command is handled somewhere; none waits in the queue only to hear "Unknown command"."""

    def setUp(self):
        self.queued = []
        state = {"Name": "running"}
        self.state = state
        patches = [(h, "CHAT_QUEUE_URL", "https://sqs/q"), (h, "ALLOWED_USER_IDS", {"42"}),
                   (h, "secret", lambda name: "s3cret"),
                   (h, "sqs", types.SimpleNamespace(
                       send_message=lambda QueueUrl, MessageBody: self.queued.append(json.loads(MessageBody)))),
                   (h, "instance", lambda: {"State": state, "LaunchTime": datetime.now(timezone.utc)})]
        for mod, k, v in patches:
            self.addCleanup(setattr, mod, k, getattr(mod, k))
            setattr(mod, k, v)

    def send(self, text):
        event = {"body": json.dumps({"message": {"message_id": 1, "chat": {"id": 7}, "from": {"id": 42},
                                                 "text": text}})}
        r = h.handle_telegram(event, {"x-telegram-bot-api-secret-token": "s3cret"})
        return json.loads(r["body"]).get("text") if r["body"].startswith("{") else None

    def test_every_help_command_is_routed(self):
        cmds = help_commands()
        self.assertGreaterEqual(cmds, {"new", "agent", "jobs", "job", "stopjob", "tasks", "cancel", "at", "every",
                                       "wake", "status", "host", "usage", "sleep", "deploy", "bill"})
        for c in cmds:
            self.assertIn(c, h.COMMANDS, f"/{c} is in HELP but not in the Lambda's COMMANDS")

    def test_lambda_and_bridge_tables_agree(self):
        to_bridge = {c for c, (where, _) in h.COMMANDS.items() if where in (h.BRIDGE, h.BRIDGE_IF_UP)}
        self.assertEqual(to_bridge, set(tb.COMMANDS),
                         "commands the Lambda queues must be exactly the ones the bridge answers")
        for c, (where, run) in h.COMMANDS.items():
            self.assertIn(where, (h.LAMBDA, h.BRIDGE, h.BRIDGE_IF_UP))
            self.assertEqual(callable(run), where == h.LAMBDA, c)
        for c, how in tb.COMMANDS.items():
            self.assertTrue(callable(getattr(tb.Bridge, f"cmd_{how}", None)), c)

    def test_unknown_command_answered_by_the_lambda(self):
        self.assertEqual(self.send("/frobnicate"), h.UNKNOWN)
        self.assertEqual(self.send("/hostname"), h.UNKNOWN)
        self.assertEqual(self.queued, [])

    def test_routing(self):
        self.assertEqual(self.send("/help"), h.HELP)
        self.assertEqual(self.send("/start"), h.HELP)
        self.assertIn("is running", self.send("/status"))
        for text in ("hello there", "/new codex hi", "/agent", "/jobs", "/host", "/Usage@my_bot"):
            self.send(text)
        self.assertEqual([q["text"] for q in self.queued],
                         ["hello there", "/new codex hi", "/agent", "/jobs", "/host", "/Usage@my_bot"])
        self.queued.clear()
        self.state["Name"] = "stopped"
        self.assertIn("/wake to start it", self.send("/host"))
        self.assertEqual(self.queued, [], "/host doesn't queue or wake a stopped host")


if __name__ == "__main__":
    unittest.main()
