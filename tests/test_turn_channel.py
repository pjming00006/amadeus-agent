"""Agent turns talk to a chat channel (host/lib/chat/turn_channel.py), not to the Telegram client.

SameAsBeforeTest replays queued messages (tests/turn_replay.py) and compares them with tests/fixtures/chat_turns.json,
which the same script recorded from the code at cefb683. AnotherChannelTest runs turns on a channel that isn't Telegram.
The stateless reply buttons (lib/chat/bridge_buttons.py), then New Conversation and New + Summary, were
re-recorded into it from the code that added them: the reply_markup on each answer's last sendMessage, and the idle and long conversation cases' edits and
saved idle state (no token, nothing to take off later), and the saved reply_msg's "buttons" (whether the answer
carries the pair: false on the failed provider's error reply). Switch model ▸ (lib/chat/chat_handoff.py) was added
to that row later: each recorded row of the pair gained it (the reply_markup rows above, and nothing else). When New +
Summary was removed, its button left each of those rows the same way, and nothing else changed. The
automatic usage-limit fallback (lib/chat/chat_turn.py switch_agent) replaced the four Continue / Wait rows ("usage limit
with a fallback offer", "Continue tap", "Continue tap, and that profile is limited too", "Continue tap on an old
button") with two rows recorded from the code that made it ("usage limit switches profile by itself", "usage limit,
and the next profile is limited too"); the existing interactive profile labels now also show the launch effort.
The default profile's answers then gained the label too (every interactive answer shows it): only answer texts changed.
"""

import json
import tempfile
import unittest
from unittest import mock

import support
import turn_replay
from chat import owner_notice, telegram_api, telegram_notices, turn_channel
from chat import turn_core as tb

FIXTURE = json.loads((support.ROOT / "tests/fixtures/chat_turns.json").read_text())
# The reply buttons on every answer (lib/chat/bridge_buttons.py reply_buttons()) as Telegram draws them.
REPLY_ROW = {"inline_keyboard": [[{"text": "New Conversation", "callback_data": "chat:new"},
                                  {"text": "Switch model ▸", "callback_data": "chat:model"}]]}


class SameAsBeforeTest(unittest.TestCase):
    maxDiff = None

    def test_requests_prompts_and_saved_state_are_what_main_produced(self):
        self.assertEqual(FIXTURE["recorded_from"], turn_replay.BASELINE)
        self.assertEqual(list(FIXTURE["cases"]), list(turn_replay.CASES))
        for name, main_did in FIXTURE["cases"].items():
            with self.subTest(name):
                self.assertEqual(turn_replay.replay(name, support.notice_sender), main_did)

    def test_the_recording_shows_what_each_case_is_about(self):
        """The comparison above can't pass because a case did nothing on both sides."""
        def sent(name):
            return [params for method, params in FIXTURE["cases"][name]["requests"] if method == "sendMessage"]

        def methods(name):
            return [method for method, _ in FIXTURE["cases"][name]["requests"]]

        self.assertEqual([p.get("reply_parameters", {}).get("message_id") for p in sent("answer in three parts")],
                         [10, None, None])
        refused, plain, rest = sent("a Markdown part Telegram refuses")
        self.assertEqual([p.get("parse_mode") for p in (refused, plain, rest)], ["HTML", None, "HTML"])
        self.assertTrue(plain["text"].startswith("[claude-main · default] **First** part"))
        self.assertIn("Switched conversation", sent("a reply switches conversation")[-2]["text"])
        stay = FIXTURE["cases"]["Stay stops the turn and runs it in the previous conversation"]
        self.assertEqual([run["agent"] for run in stay["runs"]], ["claude", "codex", "claude", "codex"])
        self.assertEqual(methods("album").count("download"), 2)
        self.assertEqual(len(FIXTURE["cases"]["album"]["runs"]), 1)
        self.assertIn("File not saved", sent("a file whose download fails")[0]["text"])
        self.assertIn("File saved, not read", sent("a file the profile can't read")[-1]["text"])
        switched, answer = sent("usage limit switches profile by itself")[-2:]
        self.assertTrue(switched["text"].startswith("🔀 Switched profile\nProfile: codex-main"), switched["text"])
        self.assertIn("codex: done", answer["text"])
        self.assertIn("Global chain exhausted", sent("usage limit, and the next profile is limited too")[-1]["text"])
        self.assertIn("Reply failed", sent("failed provider")[0]["text"])
        self.assertNotIn("never sent", json.dumps(FIXTURE["cases"]["turn stopped by /new"]))
        self.assertIn("Daily news", sent("scheduled task result, then a reply to it")[0]["text"])
        self.assertEqual(methods("scheduled task with NO_UPDATE"), [])
        idle = FIXTURE["cases"]["idle notice on the last part, then the next answer"]["requests"]
        edits = [params for method, params in idle if method == "editMessageText"]
        self.assertEqual([p["message_id"] for p in edits], [1002], "the last of the answer's two parts")
        self.assertEqual(edits[0]["reply_markup"], REPLY_ROW, "the edit keeps the answer's pair")
        self.assertNotIn("editMessageReplyMarkup", [method for method, _ in idle], "an older answer keeps its pair")

    def test_the_pair_is_on_the_last_part_of_every_answer_only(self):
        """Not on an answer's other parts, notices, cards, errors or a scheduled task's delivery."""
        def markup(name):
            return [(p["text"].split("\n")[0][:30], p.get("reply_markup") == REPLY_ROW)
                    for method, p in FIXTURE["cases"][name]["requests"] if method == "sendMessage"]

        self.assertEqual([on for _, on in markup("answer in three parts")], [False, False, True])
        self.assertEqual(markup("turn stopped by /new"), [("🆕 New conversation", False),
                                                          ("[claude-main · default] claude", True)])
        self.assertEqual(markup("failed provider"), [("❌ Reply failed", False)])
        self.assertEqual([on for _, on in markup("scheduled task result, then a reply to it")], [False, False, True])
        self.assertEqual([on for _, on in markup("usage limit switches profile by itself")], [True, False, True])
        notices = [p for method, p in FIXTURE["cases"]["usage limit, and the next profile is limited too"]["requests"]
                   if method == "sendMessage"]
        self.assertFalse([p for p in notices if "reply_markup" in p], "no buttons on the usage-limit notices")


class RoomChannel:
    """A made-up platform: chats and messages have names, answers are one plain message. All it did is in .log."""

    platform, label, download_limit = "rooms", "Roomchat", 1024 * 1024

    def __init__(self, files=None):
        self.files, self.log = files or {}, []

    def post(self, kind, destination, **what):
        chat = destination.chat
        if isinstance(chat, owner_notice.Destination):
            assert chat.platform == self.platform, chat
            chat = chat.chat_id
        message_id = f"msg-{len(self.log) + 1}"
        self.log.append({"kind": kind, "chat": chat, "id": message_id, **what})
        return message_id

    def send_text(self, destination, text, *, reply_to=None, buttons=None, **_):
        return owner_notice.Delivery([self.post("text", destination, text=text, reply_to=reply_to, buttons=buttons)])

    def send_answer(self, destination, text, *, reply_to=None, buttons=None):
        message_id = self.post("answer", destination, text=text, reply_to=reply_to)
        return turn_channel.Answer([message_id], [{"id": message_id, "text": text, "html": False}])

    def edit_text(self, destination, message_id, text, *, html=False, buttons=None):
        self.post("edit", destination, of=message_id, text=text, html=html, buttons=buttons)
        return True

    def typing_while(self, destination, stop):
        stop.wait()

    def download(self, file_id, out):
        if file_id not in self.files:
            raise ValueError("no such file")
        return out.write(self.files[file_id])


class AnotherChannelTest(unittest.TestCase):
    ROOM, OWNER = "room/general", "user/ann"

    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.runs, self.limited, self.out = [], set(), ""
        self.enterContext(turn_replay.offline(home, self.run_agent, self.no_network))
        for target, name in ((telegram_api.Telegram, "__init__"), (telegram_notices.TelegramNotices, "__init__")):
            self.enterContext(mock.patch.object(target, name, side_effect=AssertionError("no Telegram here")))
        self.channel, self.state = RoomChannel({"file/cat": b"\xff\xd8 cat"}), {}

    def no_network(self, *args, **kwargs):
        raise AssertionError("no network here")

    def run_agent(self, agent, session, text, chat_id, user_id, turn, images, *_, **__):
        self.runs.append((agent, session, text, images))
        if agent in self.limited:
            return (session, "limit", {"resets": "9pm", "safe_retry": "quota"}), "error", "usage_limit", ""
        return (session or f"{agent}-session", f"**{agent}** answers", None), "ok", None, self.out

    def say(self, text="", message_id="note-1", **extra):
        msg = {"chat_id": self.ROOM, "user_id": self.OWNER, "text": text, "message_id": message_id, **extra}
        tb.handle(self.channel, {self.OWNER}, self.state, msg)

    def test_text_turn_then_a_reply_to_its_answer(self):
        self.out = json.dumps({"metrics": {"usage": {"input_tokens": 130_000}, "num_turns": 1}})
        self.say("hello")
        answer, edit = self.channel.log
        self.assertEqual(answer, {"kind": "answer", "chat": self.ROOM, "id": "msg-1", "text": "[claude-main · default] **claude** answers",
                                  "reply_to": "note-1"})
        self.assertEqual((edit["kind"], edit["chat"], edit["of"], edit["html"]), ("edit", self.ROOM, "msg-1", False))
        self.assertTrue(edit["text"].startswith("[claude-main · default] **claude** answers\n\n💬 Long conversation"),
                        edit["text"])
        chat = self.state[self.ROOM]
        self.assertEqual((set(chat["msgs"]), chat["reply_msg"]["id"]), ({"note-1", "msg-1"}, "msg-1"))

        tb.new_conversation(self.state, self.ROOM, "codex-main")
        self.say("and then?", "note-2", reply_to={"message_id": "msg-1", "from": "bot", "text": "answers"})
        self.assertEqual(self.runs[-1][:2], ("claude", "claude-session"), "the answer's conversation")
        switched = next(entry for entry in self.channel.log if "Switched conversation" in entry["text"])
        self.assertEqual((switched["chat"], switched["reply_to"]), (self.ROOM, "note-2"))

    def test_file_turn(self):
        self.say("what is it?", file={"kind": "photo", "file_id": "file/cat", "mime": "image/jpeg", "size": 6})
        (_, _, prompt, (image,)), = self.runs
        self.assertIn(f"[owner sent a photo: {image} (image/jpeg, 1 KB)]", prompt)
        with open(image, "rb") as saved:
            self.assertEqual(saved.read(), b"\xff\xd8 cat")
        self.assertEqual([entry["kind"] for entry in self.channel.log], ["answer"])

    def test_file_errors_name_this_platform_and_its_limit(self):
        self.say(file={"kind": "photo", "file_id": "file/dog"})
        self.say(file={"kind": "photo", "file_id": "file/cat", "size": 2 * 1024 * 1024})
        self.assertEqual([(entry["chat"], entry["text"], entry["reply_to"]) for entry in self.channel.log],
                         [(self.ROOM, "❌ File not saved\nReason: couldn't download it (no such file)", "note-1"),
                          (self.ROOM, "❌ File not saved\nReason: it's over Roomchat's 1 MB download limit", "note-1")])
        self.assertEqual(self.runs, [])

    def test_unreadable_file_is_saved_and_reported(self):
        tb.new_conversation(self.state, self.ROOM, "codex-main")
        self.say(file={"kind": "document", "file_id": "file/cat", "name": "cat.pdf", "mime": "application/pdf"})
        (entry,), runs = self.channel.log, self.runs
        self.assertTrue(entry["text"].startswith("📎 File saved, not read\n"), entry["text"])
        self.assertEqual(runs, [])

    def test_usage_limit_switches_profile_on_this_channel(self):
        self.limited.add("claude")
        self.say("plan my day")
        switched, answer = self.channel.log
        self.assertEqual((switched["kind"], switched["chat"], switched["buttons"]), ("text", self.ROOM, None))
        self.assertTrue(switched["text"].startswith("🔀 Switched profile\nProfile: codex-main"), switched["text"])
        self.assertEqual((answer["kind"], answer["chat"], answer["text"], answer["reply_to"]),
                         ("answer", self.ROOM, "[codex-main · default] **codex** answers", None))
        self.assertIn(answer["id"], self.state[self.ROOM]["msgs"])


if __name__ == "__main__":
    unittest.main()
