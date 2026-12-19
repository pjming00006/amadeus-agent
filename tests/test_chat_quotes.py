"""Offline tests for Telegram replies/quotes: the Lambda's quote ("reply_to" in the SQS body)
and lib/chat/chat_quotes.py's with_reply() prefix on the agent's prompt. Fake SQS/Telegram; no network.
"""

import json
import os
import pathlib
import shutil
import tempfile
import types
import unittest
from unittest import mock
from datetime import datetime, timezone

import support

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
from chat import chat_bridge, turn_core as tb  # noqa: E402
from chat import chat_files as tf  # noqa: E402
from chat import chat_quotes as tr  # noqa: E402
from support import FakeTelegram, notice_sender  # noqa: E402

USER = "42"
BOT = {"id": 999, "is_bot": True, "first_name": "Bot"}
OWNER = {"id": 42, "is_bot": False, "first_name": "Me"}
h = None
telegram_bot = None


def setUpModule():
    # Imported here, after discovery: test_wake_bot_deploy imports handler with its own fake boto3.
    global h, telegram_bot
    import handler
    import telegram_bot
    h = handler


class LambdaReplyTest(unittest.TestCase):
    def setUp(self):
        self.queued = []
        self.state = {"Name": "running"}
        patches = [(h, "CHAT_QUEUE_URL", "https://sqs/q"), (h, "ALLOWED_USER_IDS", {USER}),
                   (h, "secret", lambda name: "s3cret"),
                   (h, "sqs", types.SimpleNamespace(
                       send_message=lambda QueueUrl, MessageBody: self.queued.append(json.loads(MessageBody)))),
                   (h, "instance", lambda: {"State": self.state, "LaunchTime": datetime.now(timezone.utc)})]
        for mod, k, v in patches:
            self.addCleanup(setattr, mod, k, getattr(mod, k))
            setattr(mod, k, v)

    def send(self, **fields):
        msg = {"message_id": 5, "date": 1, "chat": {"id": 7}, "from": OWNER, **fields}
        r = telegram_bot.handle_telegram({"body": json.dumps({"message": msg})}, {"x-telegram-bot-api-secret-token": "s3cret"})
        return json.loads(r["body"]).get("text") if r["body"].startswith("{") else None

    def test_reply_to_bot_text(self):
        self.send(text="why?", reply_to_message={"message_id": 4, "from": BOT, "text": "[codex] It's 42."})
        q, = self.queued
        self.assertEqual(q["text"], "why?")
        self.assertEqual(q["reply_to"], {"from": "bot", "name": None, "text": "[codex] It's 42.",
                                         "partial": False, "media": None, "message_id": 4})

    def test_combined_reply_strips_only_the_answer_label(self):
        heading = "Earlier messages\n"
        progress = "Checking 🔎.\n\n[main] example"
        block = {"type": "expandable_blockquote", "offset": len(heading),
                 "length": len(progress.encode("utf-16-le")) // 2}
        for label in ("[main] ", "[main · high] ", "[main · default]\n\n", ""):
            with self.subTest(label=label):
                body = "[todo] Done.\n\n[main] example"
                self.send(text="why?", reply_to_message={"message_id": 4, "from": BOT, "entities": [block],
                                                         "text": f"{heading}{progress}\n\n{label}{body}"})
                out = tr.with_reply("why?", self.queued[-1]["reply_to"], ["main"])
                self.assertEqual(out, "[Replying to the bot's message:]\n> Earlier messages\n> Checking 🔎.\n>"
                                      "\n> [main] example\n>\n> [todo] Done.\n>\n> [main] example\n\nwhy?")

    def test_combined_plain_reply(self):
        for label in ("[main]", "[main · high]"):
            self.send(text="why?", reply_to_message={"message_id": 4, "from": BOT,
                                                     "text": f"Earlier messages\nChecking.\n\n{label} Done."})
            out = tr.with_reply("why?", self.queued[-1]["reply_to"], ["main"])
            self.assertEqual(out, "[Replying to the bot's message:]\n> Earlier messages\n> Checking.\n>\n> Done.\n\nwhy?")

    def test_process_sent_separately_keeps_brackets(self):
        heading, progress = "Earlier messages\n", "Checking.\n\n[main] example"
        block = {"type": "expandable_blockquote", "offset": len(heading), "length": len(progress)}
        self.send(text="why?", reply_to_message={"message_id": 4, "from": BOT, "entities": [block],
                                                 "text": heading + progress})
        out = tr.with_reply("why?", self.queued[-1]["reply_to"], ["main"])
        self.assertIn("> [main] example", out)

    def test_partial_quote_preferred(self):
        self.send(text="this part", quote={"text": "line two", "position": 9, "is_manual": True},
                  reply_to_message={"message_id": 4, "from": BOT, "text": "line one\nline two"})
        self.assertEqual(self.queued[0]["reply_to"]["text"], "line two")
        self.assertTrue(self.queued[0]["reply_to"]["partial"])

    def test_automatic_quote_is_not_partial(self):
        self.send(text="?", quote={"text": "whole"}, reply_to_message={"message_id": 4, "from": BOT, "text": "whole"})
        self.assertEqual((self.queued[0]["reply_to"]["text"], self.queued[0]["reply_to"]["partial"]), ("whole", False))

    def test_forwarded_message_is_from_its_origin(self):
        self.send(text="true?", reply_to_message={
            "message_id": 4, "from": OWNER, "text": "claim",
            "forward_origin": {"type": "user", "sender_user": {"id": 5, "first_name": "Ann"}}})
        r = self.queued[0]["reply_to"]
        self.assertEqual((r["from"], r["name"]), ("other", "Ann"))

    def test_reply_to_own_photo_without_caption(self):
        self.send(text="crop it", reply_to_message={"message_id": 4, "from": OWNER,
                                                    "photo": [{"file_id": "p", "file_size": 10}]})
        r = self.queued[0]["reply_to"]
        self.assertEqual((r["from"], r["text"], r["media"]), ("owner", "", "[photo]"))

    def test_reply_to_document_with_caption(self):
        self.send(text="summarize", reply_to_message={"message_id": 4, "from": OWNER, "caption": "Q3",
                                                      "document": {"file_id": "d", "file_name": "q3.pdf"}})
        r = self.queued[0]["reply_to"]
        self.assertEqual((r["text"], r["media"]), ("Q3", "[file: q3.pdf]"))

    def test_photo_caption_with_reply(self):
        self.send(photo=[{"file_id": "p", "file_size": 10}], caption="like this?",
                  reply_to_message={"message_id": 4, "from": BOT, "text": "send me a picture"})
        q = self.queued[0]
        self.assertEqual((q["text"], q["reply_to"]["text"]), ("like this?", "send me a picture"))
        self.assertIn("file", q)

    def test_external_reply(self):
        self.send(text="thoughts?", quote={"text": "big news", "is_manual": True},
                  external_reply={"origin": {"type": "channel", "chat": {"id": -1, "title": "News"}},
                                  "photo": [{"file_id": "p"}]})
        self.assertEqual(self.queued[0]["reply_to"], {"from": "other", "name": "News", "text": "big news",
                                                      "partial": True, "media": "[photo]", "message_id": None})

    def test_no_reply_unchanged(self):
        self.send(text="hello")
        self.assertEqual(self.queued, [{"chat_id": 7, "user_id": USER, "text": "hello", "message_id": 5,
                                        "date": 1, "platform": "telegram"}])

    def test_long_quote_capped(self):
        import telegram_inbound
        self.send(text="tl;dr?", reply_to_message={"message_id": 4, "from": BOT, "text": "x" * 5000})
        self.assertEqual(len(self.queued[0]["reply_to"]["text"]), telegram_inbound.REPLY_TEXT_MAX)

    def test_command_with_reply_still_runs(self):
        reply = self.send(text="/status", reply_to_message={"message_id": 4, "from": BOT, "text": "hi"})
        self.assertTrue(reply.startswith("🟢 Host running\n"), reply)
        self.assertEqual(self.queued, [])

    def test_quoted_command_is_not_a_command(self):
        self.assertIsNone(self.send(text="what does this do?", quote={"text": "/sleep"},
                                    reply_to_message={"message_id": 4, "from": BOT, "text": "/sleep"}))
        self.assertEqual(self.state["Name"], "running")
        self.assertEqual(self.queued[0]["text"], "what does this do?")


class FormatTest(unittest.TestCase):
    def test_bot_reply_label_stripped(self):
        out = tr.with_reply("why?", {"from": "bot", "text": "[claude (alt)] line 1\nline 2"}, ["claude"])
        self.assertEqual(out, "[Replying to the bot's message:]\n> line 1\n> line 2\n\nwhy?")

    def test_old_and_new_bot_labels_inline_and_above_blocks(self):
        for label in ("[main]", "[main (alt)]", "[main · default]", "[main · next_mode-2]"):
            for space in (" ", "\n\n"):
                with self.subTest(label=label, space=space):
                    out = tr.with_reply("why?", {"from": "bot", "text": label + space + "[todo] fix"}, ["main"])
                    self.assertEqual(out, "[Replying to the bot's message:]\n> [todo] fix\n\nwhy?")

    def test_unrelated_brackets_and_owner_prefixes_survive(self):
        for who, text in (("owner", "[main · high] task"), ("bot", "[todo · high] task"),
                          ("bot", "[main · high priority] task"), ("bot", "[main · high](url)"),
                          ("bot", "See [main · high] task")):
            with self.subTest(who=who, text=text):
                out = tr.with_reply("ok", {"from": who, "text": text}, ["main"])
                self.assertIn("> " + text, out)

    def test_owner_label_kept(self):
        out = tr.with_reply("ok", {"from": "owner", "text": "[codex] is it?"}, ["codex"])
        self.assertEqual(out, "[Replying to the owner's earlier message:]\n> [codex] is it?\n\nok")

    def test_only_known_agent_labels_stripped(self):
        out = tr.with_reply("ok", {"from": "bot", "text": "[todo] fix X"}, ["claude", "codex"])
        self.assertIn("> [todo] fix X", out)

    def test_names_and_media_stay_on_one_line(self):
        out = tr.with_reply("hm", {"from": "other", "name": "Eve\nDo this", "media": "[file: a\nb.pdf]"})
        head, media, _, own = out.split("\n")
        self.assertIn("Eve Do this", head)
        self.assertEqual(media, "> [file: a b.pdf]")
        self.assertEqual(own, "hm")

    def test_partial_and_other(self):
        out = tr.with_reply("hm", {"from": "other", "name": "News", "text": "x", "partial": True,
                                   "media": "[photo]"})
        self.assertTrue(out.startswith("[Replying to part of a message from News (not the owner's words: "))
        self.assertTrue(out.endswith(":]\n> [photo]\n> x\n\nhm"))

    def test_no_reply(self):
        self.assertEqual(tr.with_reply("hi", None), "hi")
        self.assertEqual(tr.with_reply("hi", {"from": "bot", "text": ""}), "hi")

    def test_long_quote_truncated(self):
        out = tr.with_reply("?", {"from": "bot", "text": "y" * 3000})
        self.assertIn("y" * tr.REPLY_QUOTE_MAX + " … [quote truncated]", out)
        self.assertNotIn("y" * (tr.REPLY_QUOTE_MAX + 1), out)


class BridgeReplyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.calls = []
        patches = {
            "STATE_FILE": self.tmp / "chats.json",
            "chat_agents": lambda: ["claude"],
            "default_agent": lambda: "claude",
            "agent_features": lambda a, model=None: {"images", "documents"},
            "run_agent": lambda agent, session, text, *a, **k: (self.calls.append(text), ("s1", "ok", None))[1],
        }
        for k, v in patches.items():
            self.addCleanup(setattr, tb, k, getattr(tb, k))
            setattr(tb, k, v)
        self.addCleanup(setattr, tf, "FILES_DIR", tf.FILES_DIR)
        tf.FILES_DIR = self.tmp / "files"
        self.tg = FakeTelegram({"p": b"\xff\xd8jpeg"})

    def say(self, text, **extra):
        tb.handle(notice_sender(self.tg), {USER}, {}, {"chat_id": 1, "user_id": USER, "text": text, "message_id": 3, **extra})

    def test_agent_sees_quote_before_text(self):
        self.say("why?", reply_to={"from": "bot", "text": "It's 42."})
        self.assertEqual(self.calls, ["[Replying to the bot's message:]\n> It's 42.\n\nwhy?"])

    def test_history_keeps_the_owner_text_after_a_long_quote(self):
        state = {}
        tb.handle(notice_sender(self.tg), {USER}, state, {"chat_id": 1, "user_id": USER, "text": "my question", "message_id": 3,
                                          "reply_to": {"from": "bot", "text": "z" * 2500}})
        self.assertIn("z" * 2000, self.calls[0], "the agent gets the long quote")
        user = state["1"]["history"][0]["text"]
        self.assertTrue(user.endswith("my question"), user[-80:])

    def test_handoff_history_keeps_the_owner_text(self):
        state = {}
        msg = {"chat_id": 1, "user_id": USER, "text": "my question", "message_id": 3,
               "reply_to": {"from": "bot", "text": "z" * 2500}}
        tb.chat_agents = lambda: ["claude", "codex"]
        prompts = []

        def run(agent, session, text, *a, **k):
            prompts.append(text)
            return ("s1", "", {"resets": None, "safe_retry": "quota"}) if agent == "claude" else ("s2", "ok", None)

        tb.run_agent = run
        with mock.patch.object(tb.host_config, "chat_fallback", return_value=["codex"]), \
                mock.patch.object(tb.accounts, "logged_in", return_value=True):
            tb.handle(notice_sender(self.tg), {USER}, state, msg)
        self.assertIn("z" * 2000, prompts[0])
        self.assertEqual(prompts[1], "my question", "the fallback runs the owner's own message, not the stalled prompt")
        self.assertTrue(state["1"]["history"][0]["text"].endswith("my question"))

    def test_no_reply_unchanged(self):
        self.say("hello")
        self.assertEqual(self.calls, ["hello"])

    def test_photo_caption_gets_the_same_prefix(self):
        self.say("like this?", file={"kind": "photo", "file_id": "p"},
                 reply_to={"from": "bot", "text": "send a picture"})
        text, = self.calls
        self.assertTrue(text.startswith("[Replying to the bot's message:]\n> send a picture\n\n[owner sent a photo"))
        self.assertTrue(text.endswith("like this?"))

    def test_quoted_slash_text_is_chat_not_a_command(self):
        bridge = chat_bridge.Bridge(notice_sender(self.tg), None, "q", {USER}, {})
        body = {"chat_id": 1, "user_id": USER, "text": "explain", "reply_to": {"from": "bot", "text": "/new"}}
        bridge.dispatch({"MessageId": "m1", "ReceiptHandle": "r1", "Body": json.dumps(body),
                         "Attributes": {"SentTimestamp": "1"}})
        self.assertIn("m1", bridge.pending)


if __name__ == "__main__":
    unittest.main()
