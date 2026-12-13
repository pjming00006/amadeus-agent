"""Platform-neutral text of the system's own messages (host/lib/chat/notice_format.py): notice(), the shared button
names, md_escape(). How Telegram draws them is in test_system_messages.py and test_telegram_format.py."""

import unittest

import support  # noqa: F401  (host/lib on sys.path)

from chat import notice_format as nf
from chat import telegram_format as tf


class NoticeFormatTest(unittest.TestCase):
    def test_notice_title_then_label_lines(self):
        text = nf.notice("✅ Task confirmed", ("Task", "t1a2b"), ("Next run", None), ("Agent", ""), "Free text.",
                         None, False)
        self.assertEqual(text, "✅ Task confirmed\nTask: t1a2b\nFree text.")

    def test_buttons_are_plain_title_case(self):
        menu_arrows = {"switch_model": "Switch model ▸", "back": "◂ Back"}  # docs/STYLE.md "Known inconsistencies"
        self.assertEqual({k: nf.BUTTON[k] for k in menu_arrows}, menu_arrows)
        plain = [v for k, v in nf.BUTTON.items() if k not in menu_arrows]
        for label in [*plain, nf.sync_button(12), nf.continue_button("Codex")]:
            self.assertRegex(label, r"^[A-Z][a-z]*( (?:in|with|of|\+|#\d+|[A-Z][a-z]*))*$")
        self.assertEqual(nf.sync_button(12), "Sync #12")
        self.assertEqual(nf.continue_button("claude"), "Continue with claude")

    def test_md_escape_survives_markdown(self):
        label = "⏰ t1a2 · Check *PR* #12 [draft]"
        self.assertEqual(tf.to_html(f"**{nf.md_escape(label)}**"), f"<b>{tf.esc(label)}</b>")
        self.assertEqual(tf.card_html(f"**{nf.md_escape(label)}**"), f"<b>{tf.esc(label)}</b>")

    def test_no_telegram_in_the_neutral_module(self):
        source = (support.LIB / "chat" / "notice_format.py").read_text()
        self.assertNotIn("import html", source)
        self.assertNotRegex(source, r"(?m)^\s*(?:from|import) .*telegram")


if __name__ == "__main__":
    unittest.main()
