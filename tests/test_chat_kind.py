"""chat.chat_kind, the neutral group/private check, answers with the platform's rule (Telegram's today)."""

import unittest

import support  # noqa: F401  (host/lib on sys.path)
from chat import chat_kind, telegram_chat_ids


class ChatKindTest(unittest.TestCase):
    def test_telegram_ids(self):
        self.assertTrue(chat_kind.is_group(-1001234))
        self.assertTrue(chat_kind.is_group("-5"))
        self.assertFalse(chat_kind.is_group(42))
        self.assertTrue(chat_kind.is_private("42"))
        self.assertTrue(chat_kind.is_private(42))
        self.assertFalse(chat_kind.is_private(-5))
        self.assertEqual(chat_kind.group_id(-1001234), "-1001234")
        self.assertEqual(chat_kind.group_id("-0"), "-0")
        self.assertIsNone(chat_kind.group_id("42"))

    def test_edge_values_keep_the_old_answers(self):
        # is_group is the loose check the bridge always used (starts with "-"); group_id the strict one
        for value in ("-", "-C0123", "--5"):
            with self.subTest(value=value):
                self.assertTrue(chat_kind.is_group(value))
                self.assertIsNone(chat_kind.group_id(value))
        for value in (None, "", " ", " -5", "0 ", "+5"):
            with self.subTest(value=value):
                self.assertFalse(chat_kind.is_group(value))
                self.assertFalse(chat_kind.is_private(value))
                self.assertIsNone(chat_kind.group_id(value))
        self.assertFalse(chat_kind.is_private(0), "0 is no chat")
        self.assertIsNone(chat_kind.group_id("-5 "))

    def test_slack_ids_are_neither(self):
        for value in ("C0123", "D0ABC", "G01", "U42"):
            with self.subTest(value=value):
                self.assertFalse(chat_kind.is_group(value))
                self.assertFalse(chat_kind.is_private(value))
                self.assertIsNone(chat_kind.group_id(value))

    def test_the_port_asks_the_telegram_rule(self):
        for value in ("-5", "42", "C0123", None, -7):
            with self.subTest(value=value):
                self.assertEqual(chat_kind.is_group(value), telegram_chat_ids.is_group(value))
                self.assertEqual(chat_kind.is_private(value), telegram_chat_ids.is_private(value))
                self.assertEqual(chat_kind.group_id(value), telegram_chat_ids.group_id(value))


if __name__ == "__main__":
    unittest.main()
