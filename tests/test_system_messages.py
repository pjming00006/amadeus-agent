"""The system's own Telegram messages (not the agents' replies): English only, one format
(host/lib/chat/notice_format.py, drawn by telegram_format.py "System messages and cards", mirrored by the wake bot's
tgfmt.py). The format itself (notice(), BUTTON, md_escape()) is tested in test_notice_format.py."""

import importlib.util
import re
import unittest

import support

from chat import notice_format as nf
from chat import telegram_format as tf

CJK = re.compile("[　-〿㐀-䶿一-鿿豈-﫿＀-￯]")

# Everything that writes text the owner sees in Telegram (messages, buttons, toasts).
TELEGRAM_FACING = [
    *sorted((support.ROOT / "host/lib").glob("**/*.py")),
    *(support.ROOT / "host/bin" / n for n in ("tg-send", "ra-email", "ra-drive", "ra-calendar", "ra-mail", "agent-tasks",
                                             "agent-dev", "deploy-logs")),
    *sorted(support.WAKE_BOT_SRC.glob("*.py")),
    support.ROOT / "terraform/modules/deployer/deploy.sh",
    support.ROOT / "terraform/modules/deployer/deploy_notice.py",
]


def load_tgfmt():
    spec = importlib.util.spec_from_file_location("wake_bot_tgfmt", support.WAKE_BOT_SRC / "tgfmt.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class EnglishOnlyTest(unittest.TestCase):
    def test_no_cjk_in_telegram_facing_code(self):
        missing = [str(p) for p in TELEGRAM_FACING if not p.exists()]
        self.assertEqual(missing, [], "a listed file moved: update TELEGRAM_FACING")
        hits = []
        for path in TELEGRAM_FACING:
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if CJK.search(line):
                    hits.append(f"{path.relative_to(support.ROOT)}:{n}: {line.strip()[:80]}")
        self.assertEqual(hits, [], "system messages are English only (agent replies aren't checked)")


class FormatTest(unittest.TestCase):
    def test_title_entity_is_the_first_line_in_utf16_units(self):
        self.assertEqual(tf.title_entities("✅ Sent\nTo: a@b.c"), [{"type": "bold", "offset": 0, "length": 6}])
        self.assertEqual(tf.title_entities("📧 Email"), [{"type": "bold", "offset": 0, "length": 8}])  # 📧 = 2
        self.assertEqual(tf.title_entities(""), [])

    def test_send_bolds_the_title_of_system_messages_only(self):
        tg = tf_send_recorder()
        tg.send(1, "🆕 New conversation\nAgent: claude")
        self.assertEqual(tg.calls[-1].get("entities"), [{"type": "bold", "offset": 0, "length": 19}])
        tg.send(1, "**hi**", markdown=True)  # an agent reply: its own Markdown, no title entity
        self.assertNotIn("entities", tg.calls[-1])

    def test_lambda_mirror_matches(self):
        m = load_tgfmt()
        for key, label in m.BUTTON.items():
            self.assertEqual(label, nf.BUTTON[key])
        args = ("⏰ Follow-up set", ("Next run", "Mon"), ("Reason", None), "It will check:")
        self.assertEqual(m.notice(*args), nf.notice(*args))
        self.assertEqual(m.title_entities("📧 Email\nx"), tf.title_entities("📧 Email\nx"))
        msg = {"text": "⏰ A\n https://x", "entities": [{"type": "bold", "offset": 0, "length": 3},
                                                    {"type": "url", "offset": 5, "length": 9}]}
        self.assertEqual(m.result_edit(msg, "✅ Done")["entities"], [{"type": "bold", "offset": 0, "length": 3}])


def tf_send_recorder():
    from chat import telegram_api

    class Recorder(telegram_api.Telegram):
        def __init__(self):
            super().__init__("TOKEN")
            self.calls = []

        def call(self, method, **params):
            self.calls.append(params)
            return {"ok": True, "result": {"message_id": len(self.calls)}}

    return Recorder()


if __name__ == "__main__":
    unittest.main()
