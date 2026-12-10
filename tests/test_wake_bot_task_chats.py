"""The wake bot's task destinations (chats.py) and their Telegram adapter (telegram_chats.py)."""

import unittest
from unittest import mock

import test_wake_bot_tasks as twt

import chats  # noqa: E402
import handler as h  # noqa: E402

chat = twt.chat


class ChatsTest(unittest.TestCase):
    def setUp(self):
        self.calls, self.answers = [], {}
        self.enterContext(mock.patch.object(h, "ALLOWED_USER_IDS", {"42", "7"}))
        self.enterContext(mock.patch.object(h, "telegram_answer", self.answer))

    def answer(self, method, **kw):
        self.calls.append((method, kw["chat_id"], kw.get("user_id")))
        return self.answers.get((method, kw["chat_id"]))

    def test_destinations_compare_by_platform_and_id_text(self):
        self.assertEqual(chat(42), chat("42"))
        self.assertEqual(len({chat(-5), chat("-5")}), 1)
        self.assertNotEqual(chat(42), chats.Destination("other", 42))
        self.assertNotEqual(chat(42), "42")

    def test_stored_form_keeps_the_ids_value_and_type(self):
        for value in (42, -5, "42"):
            stored = chats.to_stored(chat(value))
            self.assertEqual(stored, {"platform": "telegram", "chat_id": value})
            self.assertIs(type(stored["chat_id"]), type(value))
            self.assertEqual(chats.from_stored({"chat_id": value}), chat(value), "no platform: Telegram")
        self.assertEqual(str(chats.from_stored({})), "")

    def test_parse(self):
        self.assertEqual([chats.parse(v).chat_id for v in (42, " 42 ", "-5")], [42, 42, -5])
        for bad in (None, "", "x", "4-2", "1" * 21):
            self.assertIsNone(chats.parse(bad), bad)

    def test_owner_in(self):
        self.answers = {("getChatMember", -1): {"ok": True, "result": {"status": "restricted"}},
                        ("getChatMember", -2): {"ok": True, "result": {"status": "left"}}}
        self.assertEqual([chats.owner_in(chat(c)) for c in (42, 99, -1, -2, -3)], [True, False, True, False, False])
        self.assertNotIn(99, [c for _, c, _ in self.calls], "a stranger's private chat isn't asked about")

    def test_state(self):
        refusal = {"ok": False, "description": "moved", "parameters": {"migrate_to_chat_id": -9}}
        self.answers = {("getChat", -1): {"ok": True, "result": {"type": "supergroup", "title": " A\n b "}},
                        ("getChat", -2): refusal, ("getChat", -3): {"ok": True, "result": {"type": "group"}},
                        ("getChatMember", -3): refusal}
        self.assertEqual(chats.state(chat(-1)), chats.State("A b", True))
        self.assertEqual(chats.state(chat(-2)), chats.State(None, False, chat(-9), "moved"))
        self.assertEqual(chats.state(chat(-3)), chats.State(None, False, chat(-9)))
        self.assertEqual(chats.state(chat(-4)), chats.State(), "Telegram couldn't be reached")
        self.calls.clear()
        self.assertEqual(chats.state(chat(-3), follow=False), chats.State(None, True))
        self.assertEqual(chats.state(chat(-2), follow=False), chats.State(None, False, None, "moved"))
        self.assertEqual([m for m, *_ in self.calls], ["getChat", "getChat"])

    def test_parse_move(self):
        pair = (chat(-5), chat(-9))
        self.assertEqual(chats.parse_move({"chat": {"id": -5}, "migrate_to_chat_id": -9}), pair)
        self.assertEqual(chats.parse_move({"chat": {"id": -9}, "migrate_from_chat_id": -5}), pair)
        for bad in ({"chat": {"id": -5}}, {"chat": {"id": -5}, "migrate_to_chat_id": -5},
                    {"chat": {"id": 5}, "migrate_to_chat_id": -9}, {"chat": {"id": -5}, "migrate_to_chat_id": "-9"},
                    {"migrate_to_chat_id": -9}):
            self.assertIsNone(chats.parse_move(bad), bad)


if __name__ == "__main__":
    unittest.main()
