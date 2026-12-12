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

    def test_text_only_check_raises_on_other_types(self):
        # callers that only ever have text keep a str method's behaviour: an int or None raises, as before
        self.assertTrue(chat_kind.is_group_text("-5"))
        self.assertFalse(chat_kind.is_group_text("42"))
        for value in (-5, 42, None, True):
            with self.subTest(value=value), self.assertRaises(AttributeError):
                chat_kind.is_group_text(value)

    def test_int_group_by_sign(self):
        self.assertIs(chat_kind.is_group_int(-1001234), True)
        self.assertIs(chat_kind.is_group_int(-(10 ** 5000)), True, "too long for str(), still a group")
        for value in (10 ** 5000, 0, 42, "-5", True, False, None, -1.0):
            with self.subTest(value=value):
                self.assertIs(chat_kind.is_group_int(value), False)

    def test_saved_group_id_takes_ascii_digits_only(self):
        for value in ("-5", "-0", "-1001234"):
            with self.subTest(value=value):
                self.assertEqual(chat_kind.saved_group_id(value), value)
        for value in ("-", "-٣", "-²", "-5 ", " -5", "--5", "-5\n", "42", "None", ""):
            with self.subTest(value=value):
                self.assertIsNone(chat_kind.saved_group_id(value))
        self.assertEqual(chat_kind.group_id("-٣"), "-٣", "the state-key check takes any digits, as chat_titles did")

    def test_the_port_asks_the_telegram_rule(self):
        for value in ("-5", "42", "C0123", None, -7):
            with self.subTest(value=value):
                self.assertEqual(chat_kind.is_group(value), telegram_chat_ids.is_group(value))
                self.assertEqual(chat_kind.is_private(value), telegram_chat_ids.is_private(value))
                self.assertEqual(chat_kind.group_id(value), telegram_chat_ids.group_id(value))
                self.assertEqual(chat_kind.is_group_int(value), telegram_chat_ids.is_group_int(value))
        for value in ("-5", "42", "-٣"):
            with self.subTest(value=value):
                self.assertEqual(chat_kind.is_group_text(value), telegram_chat_ids.is_group_text(value))
                self.assertEqual(chat_kind.saved_group_id(value), telegram_chat_ids.saved_group_id(value))


if __name__ == "__main__":
    unittest.main()
