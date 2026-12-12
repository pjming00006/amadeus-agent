"""Offline tests for the wake bot's check of the bridge's chat: buttons (bridge_taps.chat_button_ok): the cards the
host really renders (lib/chat/conversations.py, chat_idle.py, turn_core.py, job_failures.py, pr_sync.py) pass,
with their real button labels; the same data under another label or message doesn't (an agent's look-alike).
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
from chat import turn_core as tb  # noqa: E402

h = None


def button_ok(message, data, verb, arg):
    """bridge_taps.chat_button_ok on the tap Telegram's callback query becomes."""
    import bridge_taps
    import telegram_cards
    return bridge_taps.chat_button_ok(telegram_cards.parse({"data": data, "message": message}), verb, arg)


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

    def test_idle_notice(self):
        text = chat_idle.due({"session": "s", "last_reply": 1000}, 1000 + 3600, 30)
        self.assertIsNotNone(text)
        self.ok(text, [chat_idle.buttons("4600")])

    def test_idle_line_on_an_agent_reply(self):
        chat = {"session": "s", "last_reply": 1000, "conv_id": "c1", "ctx": {"tokens": 170_000, "cost": 0.62},
                "reply_msg": {"conv": "c1", "reply": 1000, "id": 9, "text": "<b>Plan</b>\n• book", "html": True}}
        info = chat_idle.idle_info(chat, 1000 + 3600, 30)
        mid, text, html = chat_idle.edit_target(chat, info, 1000 + 3600)
        self.assertEqual((mid, html), (9, True))
        shown = "Plan\n• book\n\n" + chat_idle.line(info)  # as Telegram reports the edited message's text
        self.ok(shown, [chat_idle.buttons("4600")])

    def test_size_nudge_on_reply_and_card(self):
        info = {"tokens": 120_000}
        keyboard = [chat_idle.buttons("a1b2c3d4")]
        self.ok("Plan\n\n" + chat_idle.line(info), keyboard)
        self.ok(chat_idle.card(info), keyboard)

    def test_usage_limit_offer(self):
        tg = support.FakeTelegram()
        tb.offer_fallback(notice_sender(tg), {"chat_id": 42, "message_id": 1}, "main", {"resets": "9pm"},
                          routed={"label": "review", "target": "codex-alt", "offer": "deadbeef"})
        sent = tg.sent[-1]
        self.ok(sent["text"], [sent["buttons"]])

    def test_failed_job_retry(self):
        label = "🛠 Job ab12cd failed · Fix the bot"
        run = job_failures.Run({"id": "ab12cd"})
        tg = support.FakeTelegram()
        run.not_run(notice_sender(tg), 42, label, "usage limit")
        sent = tg.sent[-1]
        self.ok(sent["text"], [sent["buttons"]])
        other = msg(sent["text"].replace("ab12cd", "ffffff"), [sent["buttons"]])
        self.assertFalse(button_ok(other, "chat:retry:ab12cd", "retry", "ab12cd"))

    def test_pr_conflicts_card(self):
        for pr, waiting in (({"number": 7, "title": "One", "files": ["a"]}, 0),
                            ({"number": 7, "title": "One", "files": ["a"], "cause": "#6 x", "overlaps": [8, 9]}, 2)):
            text, rows = pr_sync.card_message("o/r", "main", "f" * 40, pr, "abcd1234", waiting)
            self.ok(text, rows)


if __name__ == "__main__":
    unittest.main()
