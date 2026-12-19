"""Offline tests for the wake bot's check of the bridge's chat: buttons (bridge_taps.chat_button_ok, and
handle_reply_callback for the pair on every agent answer): the cards the host really renders
(lib/chat/conversations.py, chat_idle.py, turn_core.py, job_failures.py, pr_sync.py, bridge_buttons.py) pass, with
their real button labels; the same data under another label or message doesn't (an agent's look-alike).
"""

import os
import unittest
from unittest import mock

from support import notice_sender
import support

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()

from chat import chat_idle  # noqa: E402
from chat import conversations as cv  # noqa: E402
from devjobs import job_failures  # noqa: E402
from devjobs import pr_sync  # noqa: E402
from devjobs import pr_sub_turns  # noqa: E402

h = None


def button_ok(message, data, verb, arg):
    """bridge_taps.chat_button_ok on the tap Telegram's callback query becomes."""
    import bridge_taps
    import telegram_cards
    return bridge_taps.chat_button_ok(telegram_cards.parse({"data": data, "message": message}), verb, arg)


def reply_ok(message, data):
    """bridge_taps.handle_reply_callback queues the tap (the answer's New Conversation / Switch model ▸ pair)."""
    import bridge_taps
    import telegram_cards
    queued = []
    with (mock.patch.object(h, "CHAT_QUEUE_URL", "https://sqs.example/q"),
          mock.patch.object(h, "queue_for_bridge", side_effect=lambda body: queued.append(body)),
          mock.patch.object(bridge_taps.activity, "record"),
          mock.patch.object(bridge_taps.cards, "ack")):
        bridge_taps.handle_reply_callback(telegram_cards.parse(
            {"data": data, "message": message, "from": {"id": 42}, "id": "cb1"}))
    return bool(queued)


def rendered(buttons):
    """The host's neutral buttons as the Telegram adapter draws them: [(label, callback data)]."""
    from chat import telegram_notices
    return telegram_notices.rendered(buttons)


def msg(text, rows):
    """A tapped message as Telegram reports it: its text and keyboard ([(label, data)] rows)."""
    return {"message_id": 5, "chat": {"id": 42}, "text": text,
            "reply_markup": {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}}


def verb_arg(data):
    parts = data.split(":")
    return parts[1], parts[2] if len(parts) > 2 else None, parts[3] if len(parts) > 3 else None


class RealCardsTest(unittest.TestCase):
    def setUp(self):
        global h
        import handler as h

    def ok(self, text, rows):
        """Every button on the card passes the Lambda's check."""
        for row in rows:
            for label, data in row:
                verb, a, b = verb_arg(data)
                arg = b if verb == "sync" else a
                with self.subTest(data=data):
                    self.assertTrue(button_ok(msg(text, rows), data, verb, arg), (text, label))

    def test_switch_notice_stay(self):
        conv = {"conv_id": "a1b2c3d4", "agent": "claude", "turns": [{"prompt": "Hotel in Kyoto"}],
                "last_active": 1795954437}
        text = cv.switch_notice(conv, dict(conv, conv_id="b1"))
        self.ok(text, [[(cv.STAY_LABEL, "chat:stay:1795954437")]])
        self.assertFalse(button_ok(msg(text, [[("Send", "chat:stay:1")]]), "chat:stay:1", "stay", "1"))

    def test_chats_report_go(self):
        chat = {}
        with mock.patch.object(cv, "recent", lambda chat: [
                {"conv_id": "a1b2c3d4", "agent": "claude", "turns": [{"prompt": "Hotel"}], "last_active": 1},
                {"conv_id": "e5f6a7b8", "agent": "claude", "turns": [{"prompt": "Taxes"}], "last_active": 2}]):
            text, buttons = cv.chats_report(chat)
        self.ok(text, [buttons])

    def reply_pair_ok(self, text):
        """The two reply buttons pass on this message; each under the other's label (a look-alike) doesn't."""
        from chat import bridge_buttons
        row = rendered(bridge_buttons.reply_buttons())
        self.assertEqual(row, [("New Conversation", "chat:new"), ("Switch model ▸", "chat:model")])
        for label, data in row:
            with self.subTest(data=data):
                self.assertTrue(reply_ok(msg(text, [row]), data), (text, label))
                other = next(lbl for lbl, _ in row if lbl != label)
                self.assertFalse(reply_ok(msg(text, [[(other, data)]]), data))

    def test_reply_buttons_on_any_answer(self):
        self.reply_pair_ok("Sure, here's the plan.")

    def test_the_core_passes_neutral_pairs(self):
        """The core's reply buttons are (command, label) pairs; Telegram's callback data for them is the Telegram
        adapter's (host telegram_*.py) and the Lambda's, and the two agree."""
        import bridge_taps
        from chat import bridge_buttons
        self.assertEqual([(b.command, b.label, b.token) for b in bridge_buttons.reply_buttons()],
                         [("new", "New Conversation", ""), ("switch_menu", "Switch model ▸", "")])
        self.assertEqual([bridge_taps.reply_data(c) for c in ("new", "switch_menu", "switch_back")],
                         ["chat:new", "chat:model", "chat:back"])
        self.assertEqual(bridge_taps.reply_data("switch_model", "codex"), "chat:sw:codex")
        from chat import telegram_notices
        from chat.owner_notice import CommandButton
        longest = CommandButton("x", "switch_model", "a" * 32)  # ra_common.destinations.ID: at most 32
        self.assertEqual(telegram_notices.rendered([longest]), [("x", "chat:sw:" + "a" * 32)])
        with self.assertRaises(ValueError):  # the adapter's 64-byte guard counts UTF-8 bytes, not characters
            telegram_notices.callback(CommandButton("x", "switch_model", "é" * 29))
        for path in sorted((support.LIB / "chat").glob("*.py")):
            if not path.name.startswith("telegram_"):
                with self.subTest(path=path.name):
                    self.assertNotRegex(path.read_text(), r"chat:(?:new(?:sum)?|model|back|sw)\b")

    def test_idle_notice(self):
        text = chat_idle.due({"session": "s", "last_reply": 1000}, 1000 + 3600, 30)
        self.assertIsNotNone(text)
        self.reply_pair_ok(text)

    def test_idle_line_on_an_agent_reply(self):
        chat = {"session": "s", "last_reply": 1000, "conv_id": "c1", "ctx": {"tokens": 170_000, "cost": 0.62},
                "reply_msg": {"conv": "c1", "reply": 1000, "id": 9, "text": "<b>Plan</b>\n• book", "html": True,
                              "buttons": True}}
        info = chat_idle.idle_info(chat, 1000 + 3600, 30)
        mid, text, html, pair = chat_idle.edit_target(chat, info, 1000 + 3600)
        self.assertEqual((mid, html, pair), (9, True, True))
        shown = "Plan\n• book\n\n" + chat_idle.line(info)  # as Telegram reports the edited message's text
        self.reply_pair_ok(shown)

    def test_size_nudge_on_reply_and_card(self):
        info = {"tokens": 120_000}
        self.reply_pair_ok("Plan\n\n" + chat_idle.line(info))
        self.reply_pair_ok(chat_idle.card(info))

    def test_failed_job_retry(self):
        label = "🛠 Job ab12cd failed · Fix the bot"
        run = job_failures.Run({"id": "ab12cd"})
        tg = support.FakeTelegram()
        run.not_run(notice_sender(tg), 42, label, "usage limit")
        sent = tg.sent[-1]
        self.ok(sent["text"], [sent["buttons"]])
        other = msg(sent["text"].replace("ab12cd", "ffffff"), [sent["buttons"]])
        self.assertFalse(button_ok(other, "chat:retry:ab12cd", "retry", "ab12cd"))

    def test_a_pr_subscriptions_failed_job_reply_keeps_retry(self):
        """pr_sub_turns' reply to a subscribed PR's failed job: as Telegram shows it (its bold label, plain)."""
        label = pr_sub_turns.label({"kind": "job", "result": "failed", "job": "ab12cd"}, 7)
        rows = [rendered(job_failures.retry_buttons("ab12cd"))]
        self.ok(f"{label}\n\nIt failed in a deploy; Retry should do.", rows)
        self.assertFalse(button_ok(msg("📡 #7 · dev job ab12cd failed\n\nx", rows), "chat:retry:ab12cd", "retry",
                                   "ab12cd"))

    def test_pr_subscription_revoke(self):
        kept = {"id": "0123abcd", "repo": "r", "bind": {"pr": 7}, "note": "Tell me.", "grants": ["pr.review"]}
        text = pr_sub_turns.card_text({"pr": {"number": 7}}, kept)
        from chat.owner_notice import CommandButton
        rows = [rendered([CommandButton("Revoke", "revoke_pr_sub", "0123abcd")])]
        self.assertEqual(rows, [[("Revoke", "chat:subrevoke:0123abcd")]])
        self.ok(text, rows)
        self.assertFalse(button_ok(msg(text.replace("0123abcd", "ffffffff"), rows), "chat:subrevoke:0123abcd",
                                   "subrevoke", "0123abcd"))
        self.assertFalse(button_ok(msg(text, [[("Got it", "chat:subrevoke:0123abcd")]]), "chat:subrevoke:0123abcd",
                                   "subrevoke", "0123abcd"))

    def test_pr_conflicts_card(self):
        for pr, waiting in (({"number": 7, "title": "One", "files": ["a"]}, 0),
                            ({"number": 7, "title": "One", "files": ["a"], "cause": "#6 x", "overlaps": [8, 9]}, 2)):
            text, rows = pr_sync.card_message("o/r", "main", "f" * 40, pr, "abcd1234", waiting)
            self.ok(text, rows)


if __name__ == "__main__":
    unittest.main()
