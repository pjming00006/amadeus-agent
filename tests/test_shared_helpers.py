"""The shared helpers that replaced copy-pasted code, and checks that the copies don't come back.

Host side: host_config.secure_parameter / bot_token / chat_users, accounts.provider_script /
start_chat (every Python call into provider.sh), turn_core.commit_turn and
Bridge.add_pending, email_relay.stderr_tail.
Wake bot: handler.ssm_value, matches_secret, allowed_user_ids, send_to_bridge; telegram_bot.callback_parts,
answer_ok, chat_body, webhook_call, append_result.
Fake SSM/SQS/Telegram. No network, no AWS.
"""

import json
import os
import pathlib
import re
import tempfile
import types
import unittest
from unittest import mock

import support
from support import LIB, ROOT, FakeSSM, ParameterNotFound, notice_sender

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
import accounts  # noqa: E402
from chat import email_relay  # noqa: E402
import host_config  # noqa: E402
from chat import chat_bridge, telegram_bridge, turn_core as tb  # noqa: E402

h = None
telegram_bot = None


def setUpModule():
    # Imported here, after discovery: test_wake_bot_deploy imports handler with its own fake boto3.
    global h, telegram_bot
    import handler
    import telegram_bot
    h = handler


# --- Host --------------------------------------------------------------------

class HostConfigSecretsTest(unittest.TestCase):
    def test_bot_token_and_users(self):
        ssm = FakeSSM({"/ra/secrets/bot": "T0KEN"})
        cfg = {"bot_token_parameter": "/ra/secrets/bot", "telegram_user_ids": [42, "7"]}
        self.assertEqual(host_config.bot_token(cfg, ssm), "T0KEN")
        self.assertEqual(ssm.calls, [("/ra/secrets/bot", {"WithDecryption": True})])
        self.assertEqual(host_config.chat_users(cfg), ["42", "7"])  # strings, order kept
        for empty in (None, {}, {"telegram_user_ids": None}, {"telegram_user_ids": []}):
            self.assertEqual(host_config.chat_users(empty), [])
        with self.assertRaises(ParameterNotFound):
            host_config.secure_parameter("/missing", ssm)

    def test_bridge_config_none_when_not_deployed(self):
        with mock.patch.object(telegram_bridge, "ssm", FakeSSM({})):
            self.assertIsNone(telegram_bridge.load_chat_config())
        with mock.patch.object(telegram_bridge, "ssm", FakeSSM({f"/{host_config.ra_name()}/chat": '{"queue_url": "q"}'})):
            self.assertEqual(telegram_bridge.load_chat_config(), {"queue_url": "q"})

    def test_one_place_reads_the_bot_token(self):
        for path in sorted(LIB.glob("**/*.py")) + [ROOT / "host/bin/tg-send"]:
            if path.name == "host_config.py":
                continue
            with self.subTest(file=path.name):
                self.assertNotIn('["bot_token_parameter"]', path.read_text(), "use host_config.bot_token")


class ProviderScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        (self.root / "lib").mkdir()
        (self.root / "lib/common.sh").write_text("COMMON=loaded\n")
        support.write_provider(self.root, "fake", 'provider_hello() { echo "hi $COMMON $PWD"; }\n'
                               'provider_chat() { read -r line; echo "{\\"text\\": \\"$line|$1|$RA_X\\"}"; }\n')

    def test_script_text(self):
        r = self.root
        self.assertEqual(accounts.provider_script("p", "provider_status", r),
                         f". '{r}/lib/common.sh'; . '{r}/providers/p/provider.sh'; cd ~; provider_status")
        self.assertEqual(accounts.provider_script("p", "provider_features", r, cd_home=False, optional=True),
                         f". '{r}/lib/common.sh'; . '{r}/providers/p/provider.sh'; "
                         "declare -F provider_features >/dev/null && provider_features")
        self.assertTrue(accounts.provider_script("p", "x", r, strict=True).startswith("set -euo pipefail; . '"))

    def test_runs_and_optional_functions(self):
        import subprocess
        run = lambda call, **kw: subprocess.run(  # noqa: E731
            ["bash", "-c", accounts.provider_script("fake", call, self.root, **kw)], capture_output=True, text=True)
        p = run("provider_hello")
        self.assertEqual(p.stdout.strip(), f"hi loaded {pathlib.Path.home()}")
        self.assertNotEqual(run("provider_missing", optional=True).returncode, 0)
        self.assertEqual(run("provider_hello", optional=True, cd_home=False).returncode, 0)

    def test_start_chat(self):
        p = accounts.start_chat("fake", "main", "sess-1", {"RA_X": "extra"}, self.root)
        out, _ = p.communicate("hello\n", timeout=10)
        self.assertEqual(json.loads(out)["text"], "hello|sess-1|extra")
        with self.assertRaises(ValueError):  # no ACCOUNT_ENV in provider.sh: default account only
            accounts.start_chat("fake", "alt", None, {}, self.root)

    def test_no_hand_built_provider_scripts(self):
        for path in sorted(LIB.glob("**/*.py")):
            if path.name == "accounts.py":
                continue
            with self.subTest(file=path.name):
                self.assertIsNone(re.search(r"providers/\{[a-z_]+\}/provider\.sh", path.read_text()),
                                  "build provider.sh calls with accounts.provider_script")


class CommitTurnTest(unittest.TestCase):
    def setUp(self):
        self.saved = []
        p = mock.patch.object(tb, "save_state", lambda state: self.saved.append(json.dumps(state)))
        p.start()
        self.addCleanup(p.stop)

    def test_aborted_turn_saves_nothing(self):
        turn, state = tb.Turn("1"), {}
        turn.aborted = True
        self.assertFalse(tb.commit_turn(state, "1", turn, "claude", "main", "s", "turn",
                                        lambda chat: self.fail("update ran")))
        self.assertEqual((state, self.saved, turn.committed), ({}, [], False))

    def test_commit(self):
        turn, state = tb.Turn("1"), {"1": {"profile_id": "codex-alt", "session": None}}
        self.assertTrue(tb.commit_turn(state, "1", turn, "codex", "alt", "s2", "turn",
                                       lambda chat: chat.update(seen=True)))
        self.assertTrue(turn.committed)
        self.assertEqual(state["1"], {"profile_id": "codex-alt", "session": "s2", "seen": True})
        self.assertEqual(len(self.saved), 1)
        # No conversation ID (the agent failed): session and profile stay as they were.
        tb.commit_turn(state, "1", tb.Turn("1"), "codex", "main", None, "turn", lambda chat: None)
        self.assertEqual((state["1"]["session"], state["1"]["profile_id"]), ("s2", "codex-alt"))

    def test_add_pending_wakes_the_worker(self):
        bridge = chat_bridge.Bridge(notice_sender(types.SimpleNamespace()), None, "q", set(), {})
        bridge.add_pending("m1", "r1", 5, {"chat_id": 1, "text": "x"})
        item = bridge.pending["m1"]
        self.assertEqual((item["handle"], item["sent"], item["body"]), ("r1", 5, {"chat_id": 1, "text": "x"}))
        self.assertIsInstance(item["at"], float, "arrival time: the turn event's queue_ms")


class EmailRelayTailTest(unittest.TestCase):
    def test_stderr_tail(self):
        p = types.SimpleNamespace(stderr=b"0123456789boom\n", returncode=3)
        self.assertEqual(email_relay.stderr_tail(p, 4), "… boom")
        self.assertEqual(email_relay.stderr_tail(p, 14), "0123456789boom")
        self.assertEqual(email_relay.stderr_tail(types.SimpleNamespace(stderr=b" \n", returncode=3), 4), "exit 3")


# --- Wake bot ----------------------------------------------------------------

class WakeBotHelpersTest(unittest.TestCase):
    def setUp(self):
        self.ssm = FakeSSM({"/bot/secrets/wake-token": "old", "/plain": "v"})
        self.queued, self.api = [], []
        self.now = 1000.0
        patches = [(h, "ssm", self.ssm), (h, "_secrets", {}), (h, "_secret_read_at", {}), (h, "_secret_rechecked", {}),
                   (h, "_clock", lambda: self.now), (h, "SECRETS_PREFIX", "/bot/secrets"), (h, "CHAT_QUEUE_URL", "https://sqs/q"),
                   (h, "sqs", types.SimpleNamespace(send_message=lambda **kw: self.queued.append(kw))),
                   (telegram_bot, "telegram_api", lambda method, **kw: self.api.append((method, kw)) or {"ok": True})]
        for mod, k, v in patches:
            p = mock.patch.object(mod, k, v)
            p.start()
            self.addCleanup(p.stop)

    def test_ssm_value(self):
        self.assertEqual(h.ssm_value("/plain", decrypt=False), "v")
        self.assertIsNone(h.ssm_value("/missing"))
        self.assertEqual(self.ssm.calls, [("/plain", {}), ("/missing", {"WithDecryption": True})])

    def test_matches_secret_rereads_once_after_rotation(self):
        self.assertTrue(h.matches_secret("old", "wake-token"))
        self.ssm.params["/bot/secrets/wake-token"] = "new"
        self.assertTrue(h.matches_secret("new", "wake-token"))  # cached "old" dropped, read again
        n = len(self.ssm.calls)
        self.assertFalse(h.matches_secret("wrong", "wake-token"))
        self.assertEqual(len(self.ssm.calls), n)  # re-read moments ago: rate-limited, no SSM call
        self.now += h.SECRET_RECHECK_SECONDS
        self.assertFalse(h.matches_secret("wrong", "wake-token"))
        self.assertEqual(len(self.ssm.calls), n + 1)  # one re-read per window, no loop
        self.assertFalse(h.matches_secret(None, "wake-token"))
        self.assertFalse(h.matches_secret("x", "missing-secret"))

    def test_bad_secret_flood_costs_one_ssm_call_per_window(self):
        self.assertTrue(h.matches_secret("old", "wake-token"))
        n = len(self.ssm.calls)
        for _ in range(100):
            self.assertFalse(h.matches_secret("guess", "wake-token"))
        self.assertEqual(len(self.ssm.calls), n + 1)

    def test_rotated_out_secret_stops_working_after_ttl(self):
        self.assertTrue(h.matches_secret("old", "wake-token"))
        self.ssm.params["/bot/secrets/wake-token"] = "new"
        self.assertTrue(h.matches_secret("old", "wake-token"))  # cached: still accepted within the TTL
        self.now += h.SECRET_TTL
        self.assertFalse(h.matches_secret("old", "wake-token"))
        self.assertTrue(h.matches_secret("new", "wake-token"))

    def test_allowed_user_ids_keep_order(self):
        self.assertEqual(h.allowed_user_ids({"ALLOWED_USER_IDS": " 9, 3 ,,1"}), ["9", "3", "1"])
        self.assertEqual(h.allowed_user_ids({}), [])

    def test_callback_parts_and_answer_ok(self):
        cq = {"id": "c1", "from": {"id": 42}, "message": {"message_id": 5, "chat": {"id": 7}, "text": "t"}}
        self.assertEqual(telegram_bot.callback_parts(cq), ("42", cq["message"], 7))
        self.assertEqual(telegram_bot.callback_parts({}), ("", {}, None))
        self.assertEqual(telegram_bot.answer_ok(cq, "Not allowed."), h.http(200, "ok"))
        self.assertEqual(self.api, [("answerCallbackQuery", {"callback_query_id": "c1", "text": "Not allowed."})])

    def test_bridge_bodies(self):
        msg = {"message_id": 5, "date": 100}
        self.assertEqual(telegram_bot.chat_body(7, "42", msg, "hi", command="fallback"),
                         {"chat_id": 7, "user_id": "42", "text": "hi", "message_id": 5, "date": 100,
                          "command": "fallback"})
        h.send_to_bridge({"a": 1})
        self.assertEqual(self.queued, [{"QueueUrl": "https://sqs/q", "MessageBody": '{"a": 1}'}])

    def test_webhook_edits(self):
        import telegram_cards
        bold = {"type": "bold", "offset": 0, "length": 8}
        msg = {"message_id": 5, "text": "Question", "entities": [bold, {"type": "url", "offset": 0, "length": 1}]}
        r = telegram_bot.append_result(7, msg, "Done.")
        self.assertEqual(r["headers"]["Content-Type"], "application/json")
        self.assertEqual(json.loads(r["body"]), {"method": "editMessageText", "chat_id": 7, "message_id": 5,
                                                 "entities": [bold], "text": "Question\n\nDone."})
        self.assertEqual(json.loads(telegram_cards.telegram_reply(7, "hi", parse_mode="HTML")["body"]),
                         {"method": "sendMessage", "chat_id": 7, "text": "hi", "disable_web_page_preview": True,
                          "parse_mode": "HTML"})
        self.assertEqual(telegram_cards.telegram_send(7, "x", reply_markup={}, title=False), {"ok": True})
        self.assertEqual(self.api[-1], ("sendMessage", {"chat_id": 7, "text": "x", "disable_web_page_preview": True,
                                                        "reply_markup": {}}))
        telegram_cards.telegram_send(7, "✅ Done\nTask: t1")  # system messages get their bold title
        self.assertEqual(self.api[-1][1]["entities"], [{"type": "bold", "offset": 0, "length": 6}])

    def test_callbacks_use_the_shared_helpers(self):
        # Each copy-pasted line now lives only in its helper in handler.py (callback_parts: telegram_bot.py).
        for name in ("deploy.py", "email_approval.py", "tasks.py", "handler.py", "telegram_bot.py"):
            text = (support.WAKE_BOT_SRC / name).read_text()
            want = 1 if name == "handler.py" else 0
            with self.subTest(file=name):
                self.assertEqual(text.count('str((cq.get("from")'), int(name == "telegram_bot.py"),
                                 "use telegram_bot.callback_parts")
                self.assertEqual(text.count("sqs.send_message("), want, "use h.send_to_bridge")
                self.assertEqual(text.count("ssm.get_parameter("), want, "use h.ssm_value")


if __name__ == "__main__":
    unittest.main()
