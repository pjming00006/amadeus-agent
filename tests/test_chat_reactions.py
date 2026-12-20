"""Offline tests for the owner's emoji reactions (docs/ARCHITECTURE.md "Emoji reactions"):

- the Lambda's reaction event and rule: emoji / custom_emoji / paid labels, removal, owner + private chat or group,
  never wakes the host or answers; ensure_webhook() re-registers a webhook without message_reaction
- lib/chat/chat_reactions.py through the bridge: stored without a turn, the next turn of that conversation gets
  the context line, removal cancels, caps (per conversation, age), unknown messages dropped, a group's
  reaction goes to that group's conversation
"""

import json
import os
import pathlib
import re
import tempfile
import types
import unittest
from datetime import datetime, timezone

import support
from support import ROOT, FakeTelegram, notice_sender

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
from chat import chat_reactions as cr  # noqa: E402
from chat import conversations as cv  # noqa: E402
from chat import chat_bridge, turn_core as tb  # noqa: E402

USER = "42"
DAY = 86400
h = None
telegram_bot = None


def setUpModule():
    # Imported here, after discovery: test_wake_bot_deploy imports handler with its own fake boto3.
    global h, telegram_bot
    import handler
    import telegram_bot
    h = handler


class LambdaReactionTest(unittest.TestCase):
    def setUp(self):
        self.queued, self.started, self.invoked = [], [], []
        patches = [(h, "CHAT_QUEUE_URL", "https://sqs/q"), (h, "ALLOWED_USER_IDS", {USER}),
                   (h, "secret", lambda name: "s3cret"),
                   (h, "sqs", types.SimpleNamespace(
                       send_message=lambda QueueUrl, MessageBody: self.queued.append(json.loads(MessageBody)))),
                   (h, "ec2", types.SimpleNamespace(start_instances=lambda **k: self.started.append(k))),
                   (h, "invoke_self", self.invoked.append),
                   (h, "instance", lambda: {"State": {"Name": "stopped"}, "LaunchTime": datetime.now(timezone.utc)})]
        for mod, k, v in patches:
            self.addCleanup(setattr, mod, k, getattr(mod, k))
            setattr(mod, k, v)

    def react(self, new, old=(), user=42, chat=None):
        update = {"message_reaction": {"chat": chat or {"id": 42, "type": "private"}, "message_id": 9,
                                       "user": {"id": user}, "date": 1700000000,
                                       "old_reaction": list(old), "new_reaction": list(new)}}
        return telegram_bot.handle_telegram({"body": json.dumps(update)}, {"x-telegram-bot-api-secret-token": "s3cret"})

    def test_emoji_queued_without_wake_or_answer(self):
        r = self.react([{"type": "emoji", "emoji": "👍"}])
        self.assertEqual((r["statusCode"], r["body"]), (200, "ok"), "no Bot API call in the webhook response")
        q, = self.queued
        self.assertEqual(q["reaction"], {"message_id": 9, "emoji": ["👍"], "old": [], "date": 1700000000})
        self.assertEqual((q["chat_id"], q["user_id"]), (42, USER))
        self.assertNotIn("text", q)
        self.assertEqual((self.started, self.invoked), ([], []), "a stopped host stays stopped")

    def test_custom_and_paid_labels(self):
        self.react([{"type": "custom_emoji", "custom_emoji_id": "123"}, {"type": "paid"}, {"type": "new_kind"}])
        self.assertEqual(self.queued[0]["reaction"]["emoji"], ["[custom emoji]", "[paid ⭐]"])

    def test_removal_keeps_the_old_reaction(self):
        self.react([], old=[{"type": "emoji", "emoji": "❤️"}])
        self.assertEqual(self.queued[0]["reaction"]["emoji"], [])
        self.assertEqual(self.queued[0]["reaction"]["old"], ["❤️"])

    def test_only_the_owner_in_their_private_chat_or_a_group(self):
        self.react([{"type": "emoji", "emoji": "👍"}], user=7, chat={"id": 7, "type": "private"})
        self.react([{"type": "emoji", "emoji": "👍"}], user=7, chat={"id": -100, "type": "group"})  # someone else
        self.react([{"type": "emoji", "emoji": "👍"}], chat={"id": 7, "type": "private"})  # owner, other chat
        self.react([{"type": "emoji", "emoji": "👍"}], chat={"id": -1001, "type": "channel"})
        self.assertEqual(self.queued, [])

    def test_the_owners_reaction_in_a_group_is_queued(self):
        for chat in ({"id": -100, "type": "group"}, {"id": -1009, "type": "supergroup", "is_forum": True}):
            self.react([{"type": "emoji", "emoji": "👍"}], chat=chat)
        self.assertEqual([(q["chat_id"], q["user_id"]) for q in self.queued], [(-100, USER), (-1009, USER)])
        self.assertEqual((self.started, self.invoked), ([], []), "never wakes the host")

    def test_an_anonymous_group_reaction_is_dropped(self):
        update = {"message_reaction": {"chat": {"id": -100, "type": "supergroup"}, "message_id": 9,
                                       "actor_chat": {"id": -100, "type": "supergroup"}, "date": 1700000000,
                                       "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": "👍"}]}}
        telegram_bot.handle_telegram({"body": json.dumps(update)}, {"x-telegram-bot-api-secret-token": "s3cret"})
        self.assertEqual(self.queued, [])

    def test_wrong_secret_refused(self):
        update = {"message_reaction": {"chat": {"id": 42, "type": "private"}, "message_id": 9, "user": {"id": 42},
                                       "new_reaction": [{"type": "emoji", "emoji": "👍"}]}}
        r = telegram_bot.handle_telegram({"body": json.dumps(update)}, {"x-telegram-bot-api-secret-token": "nope"})
        self.assertEqual(r["statusCode"], 401)
        self.assertEqual(self.queued, [])


class WebhookCheckTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.info = {}
        for mod, k, v in ((h, "secret", lambda name: "s3cret"), (telegram_bot, "telegram_api", self.api)):
            self.addCleanup(setattr, mod, k, getattr(mod, k))
            setattr(mod, k, v)

    def api(self, method, **params):
        self.calls.append((method, params))
        return {"ok": True, "result": self.info} if method == "getWebhookInfo" else {"ok": True, "result": True}

    def test_old_list_is_re_registered_with_same_url_and_secret(self):
        self.info = {"url": "https://x.lambda-url.aws/telegram", "allowed_updates": ["message", "callback_query"]}
        self.assertTrue(telegram_bot.ensure_webhook())
        method, params = self.calls[-1]
        self.assertEqual(method, "setWebhook")
        self.assertEqual(params, {"url": "https://x.lambda-url.aws/telegram", "secret_token": "s3cret",
                                  "allowed_updates": telegram_bot.ALLOWED_UPDATES})
        self.assertNotIn("drop_pending_updates", params)

    def test_current_list_left_alone(self):
        self.info = {"url": "https://x/telegram", "allowed_updates": list(telegram_bot.ALLOWED_UPDATES)}
        self.assertFalse(telegram_bot.ensure_webhook())
        self.assertEqual([m for m, _ in self.calls], ["getWebhookInfo"])

    def test_no_webhook_left_alone(self):
        self.info = {"url": ""}
        self.assertFalse(telegram_bot.ensure_webhook())

    def test_once_per_environment_and_only_in_lambda(self):
        invoked = []
        self.addCleanup(setattr, h, "invoke_self", h.invoke_self)
        self.addCleanup(setattr, telegram_bot, "_webhook_checked", telegram_bot._webhook_checked)
        h.invoke_self = invoked.append
        telegram_bot._webhook_checked = False
        telegram_bot.check_webhook_once()
        self.assertEqual(invoked, [], "not outside a Lambda")
        os.environ["AWS_LAMBDA_FUNCTION_NAME"] = "bot"
        self.addCleanup(os.environ.pop, "AWS_LAMBDA_FUNCTION_NAME")
        telegram_bot.check_webhook_once()
        telegram_bot.check_webhook_once()
        self.assertEqual(invoked, [{"webhook_check": True}])

    def test_setup_script_registers_the_same_list(self):
        script = (ROOT / "scripts/wake-setup.sh").read_text()
        listed = re.search(r'"allowed_updates":(\[[^\]]*\])', script).group(1)
        self.assertEqual(json.loads(listed), telegram_bot.ALLOWED_UPDATES)


class BridgeReactionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []
        patches = {
            "STATE_FILE": pathlib.Path(self.tmp.name) / "chats.json",
            "chat_agents": lambda: ["claude"],
            "default_agent": lambda: "claude",
            "fallback_agents": lambda: [],
            "logged_in": lambda agent, account="main": True,
            "run_agent": self.fake_agent,
            "TIMEZONE": "UTC",
        }
        for k, v in patches.items():
            self.addCleanup(setattr, tb, k, getattr(tb, k))
            setattr(tb, k, v)
        self.addCleanup(os.environ.__setitem__, "RA_TRACES", os.environ["RA_TRACES"])
        os.environ["RA_TRACES"] = str(pathlib.Path(self.tmp.name) / "traces")  # this test's own trace events
        self.tg = FakeTelegram(ids=True)
        self.state = {}
        self.sqs = support.SQSDeletes()
        self.bridge = chat_bridge.Bridge(notice_sender(self.tg), self.sqs, "q", {USER}, self.state)
        self.seq = 0

    def fake_agent(self, agent, session, text, *a, **k):
        self.calls.append(text)
        return session or f"s{len(self.calls)}", "Booked the 9:10 flight to Kyoto, seat 32A, window, " \
                                                 "arriving 13:45 local time.", None

    def say(self, text, chat=1):
        self.seq += 1
        msg = {"chat_id": chat, "user_id": USER, "text": text, "message_id": self.seq}
        tb.handle(notice_sender(self.tg), {USER}, self.state, msg, tb.Turn(str(chat), "chat", None, self.seq * 10, msg))
        return self.tg.sent[-1]["ids"][-1]

    def react(self, mid, emoji, old=(), user=USER, chat=1):
        self.seq += 1
        body = {"chat_id": chat, "user_id": user, "message_id": mid,
                "reaction": {"message_id": mid, "emoji": list(emoji), "old": list(old)}}
        self.bridge.dispatch({"MessageId": f"m{self.seq}", "ReceiptHandle": f"h{self.seq}", "Body": json.dumps(body),
                              "Attributes": {"SentTimestamp": str(self.seq)}})

    def test_reaction_starts_no_turn_and_sends_nothing(self):
        reply = self.say("book it")
        sent = len(self.tg.sent)
        self.react(reply, ["👍"])
        self.assertEqual(self.bridge.pending, {}, "no turn queued")
        self.assertEqual(len(self.tg.sent), sent, "no Telegram reply")
        self.assertEqual(len(self.calls), 1)
        self.assertIn(f"h{self.seq}", self.sqs.deleted)
        self.assertEqual(self.bridge.marker, {}, "not owner activity for the idle clock")

    def test_next_turn_gets_the_line_once(self):
        reply = self.say("book it")
        self.react(reply, ["👍"])
        self.say("thanks")
        when = cr.when(self.state["1"]["msgs"][str(reply)][1], "UTC")
        self.assertEqual(self.calls[-1], f'[owner reacted 👍 to your message from {when}: '
                                         f'"Booked the 9:10 flight to Kyoto, seat 32A, window, arriving…"]'
                                         f'\n\nthanks')
        self.say("again")
        self.assertEqual(self.calls[-1], "again")
        self.assertNotIn("reactions", self.state["1"])

    def test_removal_cancels_a_pending_one(self):
        reply = self.say("book it")
        self.react(reply, ["👍"])
        self.react(reply, [], old=["👍"])
        self.say("ok")
        self.assertEqual(self.calls[-1], "ok")

    def test_change_replaces_and_removal_after_delivery_is_said(self):
        reply = self.say("book it")
        self.react(reply, ["👍"])
        self.react(reply, ["❤️"], old=["👍"])
        self.say("one")
        self.assertTrue(self.calls[-1].startswith("[owner reacted ❤️ to your message"), self.calls[-1])
        self.assertNotIn("👍", self.calls[-1])
        self.react(reply, [], old=["❤️"])
        self.say("two")
        self.assertTrue(self.calls[-1].startswith("[owner removed their ❤️ reaction from your message"))

    def test_others_and_unknown_messages_ignored(self):
        reply = self.say("book it")
        self.react(reply, ["👍"], user="7")
        self.react(99999, ["👍"])  # a notice: not indexed
        self.assertNotIn("reactions", self.state["1"])

    def test_goes_to_the_reacted_message_conversation(self):
        a_reply = self.say("topic A")
        tb.new_conversation(self.state, "1", "claude-main")
        self.say("topic B")
        self.react(a_reply, ["🔥"])
        self.say("more B")
        self.assertEqual(self.calls[-1], "more B", "not in another conversation's turn")
        conv_a = self.state["1"]["msgs"][str(a_reply)][0]
        self.assertEqual(self.state["1"]["reactions"][0]["conv_id"], conv_a)

    def test_a_group_reaction_goes_to_that_groups_conversation(self):
        self.say("private topic")
        group_reply = self.say("group topic", chat=-100)
        self.react(group_reply, ["👍"], chat=-100)
        self.say("private again")
        self.assertEqual(self.calls[-1], "private again", "not in the private chat's turn")
        self.say("group again", chat=-100)
        self.assertIn('[owner reacted 👍 to your message from', self.calls[-1])
        self.assertTrue(self.calls[-1].endswith("group again"))

    def traced(self):
        """The reactions' trace events (bridge actions in turns/)."""
        events = []
        for f in (pathlib.Path(self.tmp.name) / "traces" / "turns").glob("*.jsonl"):
            events += [json.loads(x) for x in f.read_text().splitlines()]
        return [e for e in events if e.get("action") == "chat.reaction"]

    def test_every_reaction_is_traced_with_counts_only(self):
        """Group reactions used to reach only bridge.log: each one is an action event, never its emoji."""
        group_reply = self.say("group topic", chat=-100)
        self.react(group_reply, ["👍", "🔥"], chat=-100)
        self.react(group_reply, [], old=["👍", "🔥"], chat=-100)
        self.react(5, ["👍"], chat=-555)
        self.react(group_reply, ["👍"], user="7", chat=-100)
        events = self.traced()
        self.assertEqual([(e["outcome"], e["reason"], e["meta"]) for e in events], [
            ("ok", None, {"group": True, "emoji": 2, "emoji_before": 0, "kept": True, "removed": False}),
            ("ok", "not_kept", {"group": True, "emoji": 0, "emoji_before": 2, "kept": False, "removed": False}),
            ("ok", "unknown_chat", {"group": True, "emoji": 1, "emoji_before": 0, "kept": False, "removed": False}),
            ("refused", "not_owner", {"group": True, "emoji": 1, "emoji_before": 0}),
        ])
        for e in events:
            self.assertEqual((e["type"], e["writer"], e["tool"]), ("action", "agent", "bridge"))
            self.assertRegex(e["trace_id"], r"^t_[0-9a-f]+$")
            self.assertNotIn("👍", json.dumps(e, ensure_ascii=False))
            self.assertNotIn("group topic", json.dumps(e, ensure_ascii=False))

    def test_a_private_reaction_is_traced_too(self):
        reply = self.say("book it")
        self.react(reply, ["👍"])
        [e] = self.traced()
        self.assertEqual(e["meta"], {"group": False, "emoji": 1, "emoji_before": 0, "kept": True, "removed": False})

    def test_a_group_the_bridge_does_not_know_keeps_nothing(self):
        self.react(5, ["👍"], chat=-555)
        self.assertNotIn("-555", self.state)

    def test_gone_conversation_goes_to_current(self):
        reply = self.say("book it")
        self.state["1"]["msgs"][str(reply)][0] = "gone"
        self.react(reply, ["👍"])
        self.say("next")
        self.assertTrue(self.calls[-1].startswith("[owner reacted 👍 to your message"))

    def test_reaction_to_owner_message_has_no_excerpt(self):
        self.say("book it")
        self.react(1, ["👀"])  # message_id 1: the owner's own message
        self.say("next")
        self.assertTrue(re.match(r"\[owner reacted 👀 to a message from \d\d:\d\d\]\n\nnext", self.calls[-1]),
                        self.calls[-1])


class CapsTest(unittest.TestCase):
    def chat(self, n):
        t = 1_000_000
        chat = {"conv_id": "c1", "msgs": {}}
        cv.index(chat, list(range(1, n + 1)), "c1", t, "hello")
        return chat, t

    def test_per_conversation_cap_keeps_newest(self):
        chat, t = self.chat(15)
        for mid in range(1, 16):
            cr.note(chat, {"message_id": mid, "emoji": ["👍"], "date": t + mid}, t + mid)
        self.assertEqual([r["mid"] for r in chat["reactions"]], list(range(6, 16)))
        self.assertEqual(len(cr.take(chat, "c1", "UTC", t + 20)), cr.PER_CONV)

    def test_stale_dropped(self):
        chat, t = self.chat(2)
        cr.note(chat, {"message_id": 1, "emoji": ["👍"], "date": t}, t)
        cr.note(chat, {"message_id": 2, "emoji": ["👎"], "date": t + 6 * DAY}, t + 6 * DAY)
        lines = cr.take(chat, "c1", "UTC", t + 8 * DAY)
        self.assertEqual(len(lines), 1)
        self.assertIn("👎", lines[0])

    def test_labels_cleaned(self):
        self.assertEqual(cr.labels(["👍", "a\nb", "👍", "x" * 40, 3, "", "1", "2", "3"]),
                         ["👍", "a b", "x" * cr.LABEL_CHARS, "3", "1"])

    def test_old_two_field_index_entries_still_work(self):
        chat = {"conv_id": "c1", "msgs": {"5": ["c1", 1_000_000]}}
        cv.prune(chat, 1_000_000)
        self.assertEqual(cv.conv_of(chat, 5), "c1")
        self.assertEqual(cv.entry_of(chat, 5), ("c1", 1_000_000, None))


if __name__ == "__main__":
    unittest.main()
