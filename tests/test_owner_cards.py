"""Owner cards (wake bot): each card kind sent through the neutral port (cards.py) and rendered by the Telegram
adapter (telegram_cards.py) comes back from a tap on each of its buttons as the same neutral tap."""

import html
import io
import urllib.error
import json
import os
import re
import time
import unittest
from unittest import mock

import support

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()

cards = tg = h = None
SHA = "a" * 40
ID, HASH = "0123456789ab", "f" * 32


def setUpModule():
    global cards, tg, h, telegram_bot
    import cards as cards_module
    import handler
    import telegram_bot
    import telegram_cards
    cards, tg, h = cards_module, telegram_cards, handler


def card_kinds():
    """(name, card) for every card the wake bot sends, built from each producer's own labels."""
    import deploy
    import email_approval as ea
    import repo_create
    import telegram_settings
    from tgfmt import BUTTON
    out = [(kind, cards.Card(42, f"Request {kind}\nPreview line", cards.actions(kind, ea.KINDS[kind]["buttons"], ID, HASH)))
           for kind in ("email", "drive", "app", "calendar", "homeline", "routes")]
    out.append(("sendas", cards.Card(42, ea.sendas_text("Bot"), cards.actions(
        "sendas", [[(m, ea.SENDAS_LABELS[m]) for m in ("bot", "me")]]))))
    out.append(("repo", cards.Card(-100, "Create notes?", cards.actions(
        "repo", [[(a, repo_create.LABELS[a]) for a in ("c", "d")]], ID, HASH))))
    titled = {"task settings": ("t1a2b", "c" * 32, [("ec", BUTTON["confirm"]), ("ex", BUTTON["cancel"])]),
              "task confirm": ("t1a2b", "", [("on", BUTTON["confirm"]), ("del", BUTTON["cancel"])]),
              "follow-up": ("f1a2b", "", [("del", BUTTON["cancel"])]),
              "task move": ("t1a2b", "", [("mv2", BUTTON["confirm"]), ("mvno2", BUTTON["cancel"])])}
    for name, (task_id, token, row) in titled.items():
        out.append((name, cards.Card(-1001, f"⏰ {name}\nTask: {task_id}", cards.actions("task", [row], task_id, token),
                                     cards.TITLED)))
    proposal = {"id": "d" * 32, "expires": int(time.time()) + 60, "current": "UTC", "value": "Europe/Berlin"}
    out.append(("settings", cards.Card(42, telegram_settings.preview("timezone", proposal), (tuple(
        telegram_settings.button(b"k" * 32, action, "timezone", proposal, 42) for action in ("a", "d")),),
        cards.TITLED)))
    out.append(("deploy", cards.Card(42, f"🚀 <b>Deploy main</b>\nCommit: <code>{SHA}</code>\n",
                                     deploy.buttons(SHA, "secret"), cards.HTML)))
    return out


class OwnerCardTest(unittest.TestCase):
    def setUp(self):
        self.sent = []
        p = mock.patch.object(telegram_bot, "telegram_api", lambda method, **kw: self.sent.append((method, kw))
                              or {"ok": True, "result": {"message_id": 5}})
        p.start()
        self.addCleanup(p.stop)

    def shown(self, card):
        """Send the card through the port; the message as Telegram reports it back under a tap."""
        result = cards.send(card)
        self.assertEqual((result.ok, result.message), (True, 5))
        method, kw = self.sent[-1]
        self.assertEqual(method, "sendMessage")
        text = html.unescape(re.sub(r"<[^>]+>", "", kw["text"])) if kw.get("parse_mode") == "HTML" else kw["text"]
        return {"message_id": 5, "date": 1000, "chat": {"id": kw["chat_id"]}, "text": text,
                "entities": kw.get("entities", []), "reply_markup": kw["reply_markup"]}

    def tap(self, msg, data, user=42):
        return cards.parse({"id": "q", "from": {"id": user}, "data": data, "message": msg}, {})

    def test_every_card_kind_round_trips_to_the_same_tap(self):
        for name, card in card_kinds():
            msg = self.shown(card)
            buttons = [b for row in msg["reply_markup"]["inline_keyboard"] for b in row]
            actions = [a for row in card.actions for a in row]
            self.assertEqual(len(buttons), len(actions))
            for button, action in zip(buttons, actions):
                with self.subTest(card=name, action=action.action):
                    self.assertLessEqual(len(button["callback_data"].encode()), 64)
                    tap = self.tap(msg, button["callback_data"])
                    self.assertEqual((tap.kind, tap.action, tap.request_id, tap.token),
                                     (action.kind, action.action, action.request_id, action.token))
                    self.assertEqual((tap.actor, tap.destination, tap.message, tap.shown_at),
                                     ("42", str(card.destination), 5, 1000))
                    self.assertEqual(tap.text, msg["text"])
                    self.assertTrue(tap.label_is(action.label))
                    self.assertEqual(tap.markup, cards.TITLED if card.style == cards.TITLED else cards.PLAIN)

    def test_tap_reports_relabelled_buttons_and_hidden_formatting(self):
        name, card = card_kinds()[0]
        msg = self.shown(card)
        data = msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        relabelled = dict(msg, reply_markup={"inline_keyboard": [[{"text": "Discard", "callback_data": data}]]})
        self.assertFalse(self.tap(relabelled, data).label_is(card.actions[0][0].label))
        self.assertEqual(self.tap(dict(msg, reply_markup={}), data).labels, ())
        spoiler = dict(msg, entities=[{"type": "spoiler", "offset": 0, "length": 3}])
        self.assertEqual(self.tap(spoiler, data).markup, cards.FORMATTED)
        linked = dict(msg, entities=[{"type": "url", "offset": 0, "length": 3}])
        self.assertEqual(self.tap(linked, data).markup, cards.PLAIN)
        bad = self.tap(msg, data + "\n")
        self.assertEqual((bad.action, bad.request_id, bad.token), ("", "", ""))
        self.assertTrue(self.tap(msg, data, user=7).label_is(card.actions[0][0].label))  # who tapped: the producer's check
        self.assertEqual(self.tap(msg, data, user=7).actor, "7")

    def test_tap_responses_finish_clear_and_toast(self):
        _, card = card_kinds()[0]
        msg = self.shown(card)
        tap = cards.parse({"id": "q", "from": {"id": 42}, "message": msg,
                           "data": msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]}, {})
        done = json.loads(cards.finish(tap, "✅ Done")["body"])
        self.assertEqual((done["method"], done["chat_id"], done["message_id"]), ("editMessageText", 42, 5))
        self.assertEqual(done["text"], msg["text"] + "\n\n✅ Done")
        self.assertNotIn("reply_markup", done)
        cleared = json.loads(cards.clear(tap)["body"])
        self.assertEqual((cleared["method"], cleared["reply_markup"]), ("editMessageReplyMarkup", {"inline_keyboard": []}))
        cards.toast(tap, "Approved")
        self.assertEqual(self.sent[-1], ("answerCallbackQuery", {"callback_query_id": "q", "text": "Approved"}))

    def test_refused_entity_retries_plain_with_identical_text_and_actions(self):
        _, base = card_kinds()[0]
        detail = "── Details ──\nLog: <a> & 😀"
        text = "🧾 Run?\n" + detail
        card = cards.Card(42, text, base.actions, detail=detail)
        refused = {"ok": False, "error_code": 400, "description": "can't parse entities"}
        with mock.patch.object(telegram_bot, "telegram_api", side_effect=[refused, {"ok": True, "result": {"message_id": 7}}]) as send:
            self.assertTrue(cards.send(card).ok)
            first, retry = [c.kwargs for c in send.call_args_list]
            self.assertEqual(first.pop("entities")[0]["type"], "expandable_blockquote")
            self.assertEqual(first, retry)
        error = urllib.error.HTTPError("test", 400, "Bad request", {}, io.BytesIO(json.dumps(refused).encode()))
        with mock.patch.object(telegram_bot, "telegram_api", side_effect=[error, {"ok": True, "result": {"message_id": 7}}]) as send:
            self.assertTrue(cards.send(card).ok)
            self.assertNotIn("entities", send.call_args.kwargs)
        with mock.patch.object(telegram_bot, "telegram_api", return_value=None) as send:
            self.assertFalse(cards.send(card).ok)
            self.assertEqual(send.call_count, 1)

    def test_finish_reserves_the_result_even_at_the_utf16_limit(self):
        _, base = card_kinds()[0]
        text = "🧾 Run?\n" + "😀" * 2043
        msg = self.shown(cards.Card(42, text, base.actions))
        data = msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        done = json.loads(cards.finish(self.tap(msg, data), "✅ Done")["body"])
        self.assertTrue(done["text"].endswith("…\n\n✅ Done"))
        self.assertLessEqual(len(done["text"].encode("utf-16-le")), 8192)

    def test_try_send_tells_a_refusal_from_no_answer(self):
        card = cards.Card(42, "⏰ Change task settings?")
        with mock.patch.object(telegram_bot, "telegram_api", return_value={"ok": False, "error_code": 403, "description": "no"}):
            self.assertEqual(cards.try_send(card), cards.Sent(False, None, "cannot post in this chat", True))
        with mock.patch.object(telegram_bot, "telegram_api", side_effect=OSError):
            self.assertEqual(cards.try_send(card), cards.Sent(False, error="outcome unknown"))


if __name__ == "__main__":
    unittest.main()
