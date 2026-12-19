"""The turn core (lib/chat/turn_core.py) and the queue loop (lib/chat/chat_bridge.py) work without Telegram.

A fresh process refuses to import any module whose name starts with "telegram" (except the shared helpers in
test_repo_tidy.TELEGRAM_SHARED, and the chat id rule that the chat_kind port loads for neutral code; nothing here
imports that rule itself, test_repo_tidy checks), imports both modules and runs one text turn on a made-up channel with non-numeric
chat, user and message ids. No network, no real provider.
"""

import json
import subprocess
import sys
import unittest

import support
from test_repo_tidy import CHAT_ID_RULE_MODULE, TELEGRAM_SHARED

SCRIPT = r'''
import importlib.abc, json, pathlib, sys, tempfile, threading

SHARED = set(json.loads(sys.argv[1]))


def blocked(name):
    last = name.rsplit(".", 1)[-1]
    return last.startswith("telegram") and last not in SHARED


class NoTelegram(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if blocked(name):
            raise ImportError(f"{name} may not be imported here")
        return None


sys.meta_path.insert(0, NoTelegram())
import support  # noqa: E402
from chat import chat_bridge, chat_files, chat_idle, owner_notice, turn_channel, turn_core  # noqa: E402
import host_config, job_routes  # noqa: E402

assert chat_bridge.Bridge.tb is turn_core
loaded = sorted(name for name in sys.modules if blocked(name))
assert not loaded, loaded


class Rooms:
    platform, label, download_limit = "rooms", "Roomchat", 1024 * 1024

    def __init__(self):
        self.log = []

    def post(self, kind, destination, **what):
        chat = destination.chat
        if isinstance(chat, owner_notice.Destination):
            chat = chat.chat_id
        message_id = f"msg-{len(self.log) + 1}"
        self.log.append({"kind": kind, "chat": chat, "id": message_id, **what})
        return message_id

    def send_text(self, destination, text, *, reply_to=None, buttons=None, **_):
        return owner_notice.Delivery([self.post("text", destination, text=text, reply_to=reply_to)])

    def send_answer(self, destination, text, *, reply_to=None, buttons=None):
        message_id = self.post("answer", destination, text=text, reply_to=reply_to)
        return turn_channel.Answer([message_id], [{"id": message_id, "text": text, "html": False}])

    def edit_text(self, destination, message_id, text, *, html=False, buttons=None):
        self.post("edit", destination, of=message_id, text=text)
        return True

    def typing_while(self, destination, stop):
        stop.wait()

    def download(self, file_id, out):
        raise ValueError("no files here")


runs = []


def run_agent(agent, session, text, chat_id, user_id, turn, images, *_, **__):
    runs.append((agent, chat_id, user_id))
    return (session or f"{agent}-session", f"{agent} answers", None), "ok", None, ""


home = pathlib.Path(tempfile.mkdtemp())
turn_core.STATE_FILE = home / "chats.json"
turn_core.chat_agents = lambda: ["claude"]
turn_core.default_agent = lambda: "claude"
turn_core.timezone_name = lambda: "UTC"
turn_core._run_agent = run_agent
turn_core.agent_features = lambda agent, model=None, **_: set()
job_routes.load = lambda: {"rules": {}}
job_routes.problem = lambda *args, **kwargs: None
host_config.chat_fallback = lambda *args: []
chat_files.FILES_DIR = home / "files"
chat_idle.minutes = lambda cfg=None: 30
chat_idle.nudge_tokens = lambda cfg=None: 120_000

channel, state = Rooms(), {}
msg = {"chat_id": "room/general", "user_id": "user/ann", "text": "hello", "message_id": "note-1"}
turn_core.handle(channel, {"user/ann"}, state, msg)
saved = json.loads(turn_core.STATE_FILE.read_text())["room/general"]
print(json.dumps({"runs": runs, "log": channel.log, "msgs": sorted(saved["msgs"]),
                  "loaded": sorted(name for name in sys.modules if blocked(name))}))
'''


class WithoutTelegramTest(unittest.TestCase):
    def test_core_and_loop_run_a_text_turn_without_telegram_modules(self):
        done = subprocess.run([sys.executable, "-c", SCRIPT, json.dumps(sorted(TELEGRAM_SHARED | {CHAT_ID_RULE_MODULE}))],
                              cwd=support.ROOT / "tests", capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        result = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(result["runs"], [["claude", "room/general", "user/ann"]])
        self.assertEqual([(e["kind"], e["chat"], e["text"], e["reply_to"]) for e in result["log"]],
                         [("answer", "room/general", "[claude-main · default] claude answers", "note-1")])
        self.assertEqual(result["msgs"], ["msg-1", "note-1"])
        self.assertEqual(result["loaded"], [])


if __name__ == "__main__":
    unittest.main()
