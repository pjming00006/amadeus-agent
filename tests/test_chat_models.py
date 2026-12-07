"""Offline tests for per-conversation models in Telegram (/new deepseek flash|pro [message]):
lib/chat/chat_selection.py (CHAT_MODELS from provider.sh, parsing, defaults), the bridge (the model kept in the
conversation, RA_MODEL on every turn of it, the 🆕 notice and /agent), resume (reply-switch, /chats), and the
per-model image check (provider_features with RA_MODEL: flash reads photos, pro doesn't).

Fake Telegram and agent turns; provider_features runs the real deepseek provider.sh against a fake gateway client
file. No network, no AWS, no DeepSeek.
"""

from copy import deepcopy
import json
import os
import pathlib
import re
import shutil
import tempfile
import unittest
from unittest import mock

import support
from support import ROOT, FakeTelegram

support.stub_boto3()
import accounts  # noqa: E402
import host_config  # noqa: E402
from chat import chat_idle  # noqa: E402
from chat import chat_selection as cs  # noqa: E402
from chat import telegram_bridge as tb  # noqa: E402
from chat import telegram_files as tf  # noqa: E402
from test_conversations import FakeBridgeSQS  # noqa: E402
from test_local_provider import HAVE_SHELL  # noqa: E402

USER = "42"
AGENTS = ["claude", "codex", "deepseek"]
FLASH, PRO = "deepseek-flash", "deepseek-pro"


class ConfigMixin:
    """A temporary /etc/remote-agent/config.json (the host's real one must not leak into the defaults)."""

    def use_config(self, settings=None):
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"provider": "claude", "settings": settings or {}}))
        patcher = mock.patch.object(host_config, "HOST_CONFIG", cfg)
        patcher.start()
        self.addCleanup(patcher.stop)
        return cfg


class SelectionTest(ConfigMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.use_config()

    def test_models_come_from_provider_sh(self):
        self.assertEqual(cs.models_of("deepseek"), {"flash": FLASH, "pro": PRO})
        self.assertEqual(cs.models_of("local"), {"qwen": "local-qwen", "luna": "luna", "flash": FLASH, "pro": PRO})
        for agent in ("claude", "codex", "nope", "../x"):
            self.assertEqual(cs.models_of(agent), {}, agent)

    def test_deepseek_declarations_match_its_aliases(self):
        text = (ROOT / "host/providers/deepseek/provider.sh").read_text()
        aliases = re.search(r'^LOCAL_ALIASES="([^"]*)"', text, re.M).group(1).split()
        default = re.search(r"^LOCAL_ALIAS_DEFAULT=(\S+)", text, re.M).group(1)
        models = list(cs.models_of("deepseek").values())
        self.assertTrue(set(models) <= set(aliases))
        self.assertEqual(models[0], default, "the first model is the provider's own default")
        self.assertIn("\nCHAT_MODEL_SETTING=deepseek_model_alias\n", text)

    def test_parse(self):
        P = lambda t: cs.parse_selection(t, AGENTS)  # noqa: E731
        self.assertEqual(P("/new deepseek flash"), ("deepseek", None, FLASH, ""))
        self.assertEqual(P("/new deepseek pro"), ("deepseek", None, PRO, ""))
        self.assertEqual(P("/new deepseek pro what is 2+2"), ("deepseek", None, PRO, "what is 2+2"))
        self.assertEqual(P("/new DeepSeek PRO work hi"), ("deepseek", "alt", PRO, "hi"))
        self.assertEqual(P("/new work deepseek flash hi"), ("deepseek", "alt", FLASH, "hi"))
        self.assertEqual(P("/new deepseek"), ("deepseek", None, None, ""))
        self.assertEqual(P("/new deepseek hello"), ("deepseek", None, None, "hello"))
        self.assertEqual(P("/new deepseek flash pro"), ("deepseek", None, FLASH, "pro"), "one model word")
        self.assertEqual(P("/new deepseek work pro"), ("deepseek", "alt", None, "pro"), "only right after the agent")
        self.assertEqual(P("/new claude pro tips"), ("claude", None, None, "pro tips"), "claude has no models")
        self.assertEqual(P("/new pro"), (None, None, None, "pro"), "a model needs its agent")
        # The old three-part form stays as it was (the model word is consumed, not part of the message).
        self.assertEqual(cs.parse_new("/new deepseek pro hi", AGENTS), ("deepseek", None, "hi"))
        self.assertEqual(cs.parse_new("/new codex work hi", AGENTS), ("codex", "alt", "hi"))

    def test_default_model_follows_the_setting(self):
        self.assertEqual(cs.default_model("deepseek", cfg={}), FLASH)
        self.assertEqual(cs.default_model("deepseek", cfg={"settings": {"deepseek_model_alias": PRO}}), PRO)
        self.assertEqual(cs.default_model("deepseek", cfg={"settings": {"deepseek_model_alias": "luna"}}), "luna")
        self.assertIsNone(cs.default_model("claude", cfg={}))
        self.assertIsNone(cs.default_model("local", cfg={"settings": {"local_model_alias": "luna"}}))

    def test_choose_model(self):
        chat = {"agent": "deepseek", "model": PRO}
        self.assertEqual(cs.choose_model(chat, "deepseek", "deepseek", FLASH), FLASH)
        self.assertIsNone(cs.choose_model(chat, "deepseek", "deepseek", None), "/new deepseek: the default")
        self.assertEqual(cs.choose_model(chat, "deepseek", None, None), PRO, "a bare /new keeps it")
        self.assertIsNone(cs.choose_model(chat, "claude", "claude", None))
        self.assertIsNone(cs.choose_model({"agent": "claude"}, "claude", None, None))
        with self.assertRaises(ValueError):
            cs.choose_model(chat, "claude", "claude", PRO)
        self.assertIsNone(cs.chat_model({"agent": "deepseek", "model": "luna"}), "a stale value counts as none")

    def test_new_text_round_trips(self):
        text = cs.new_text("deepseek", "main", PRO)
        self.assertEqual(text, "/new deepseek pro")
        self.assertEqual(cs.parse_selection(text, AGENTS), ("deepseek", None, PRO, ""))
        self.assertEqual(cs.new_text("claude", "alt"), "/new claude work")


class BridgeBase(ConfigMixin, unittest.TestCase):
    """The Bridge with fake turns (no threads: the worker's handle() runs here). No tests of its own."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.addCleanup(os.environ.__setitem__, "RA_TRACES", os.environ["RA_TRACES"])
        os.environ["RA_TRACES"] = str(self.tmp / "traces")
        self.use_config()
        self.calls = []  # {"agent", "session", "model", "text", "chat", "images"}
        patches = {"STATE_FILE": self.tmp / "chats.json", "chat_agents": lambda: list(AGENTS),
                   "default_agent": lambda: "claude", "fallback_agents": lambda: [],
                   "logged_in": lambda agent, account="main": True, "run_agent": self.fake_agent}
        for k, v in patches.items():
            self.addCleanup(setattr, tb, k, getattr(tb, k))
            setattr(tb, k, v)
        self.addCleanup(setattr, chat_idle, "nudge_tokens", chat_idle.nudge_tokens)
        chat_idle.nudge_tokens = lambda cfg=None: 0
        self.tg = FakeTelegram(ids=True)
        self.state = {}
        self.bridge = tb.Bridge(self.tg, FakeBridgeSQS(), "q", {USER}, self.state)
        self.seq = 0

    def fake_agent(self, agent, session, text, chat_id=None, user_id=None, turn=None, images=(), account=None,
                   trace=None, task_kind=None, conv_id=None, model=None):
        self.calls.append({"agent": agent, "session": session, "model": model, "text": text, "chat": chat_id,
                           "images": list(images)})
        return session or f"{agent}-{len(self.calls)}", f"{agent} answer {len(self.calls)}", None

    def dispatch(self, text, chat=1, **extra):
        self.seq += 1
        self.bridge.dispatch({"MessageId": f"m{self.seq}", "ReceiptHandle": f"h{self.seq}",
                              "Body": json.dumps({"chat_id": chat, "user_id": USER, "text": text,
                                                  "message_id": 1000 + self.seq, **extra}),
                              "Attributes": {"SentTimestamp": str(10 ** 6 + self.seq)}})
        self.run_pending()

    def run_pending(self):
        while self.bridge.pending:
            item, turn = self.bridge.next_message()
            self.bridge.handle_message(item["body"], turn)
            self.bridge.finished(turn, item["body"])

    def notices(self):
        return [t for t in self.tg.texts() if t.startswith("🆕 New conversation")]


class BridgeModelTest(BridgeBase):
    """/new deepseek flash|pro through the Bridge."""

    def test_new_deepseek_flash(self):
        self.dispatch("/new deepseek flash")
        self.assertEqual(self.notices()[-1], "🆕 New conversation\nAgent: DeepSeek Flash\nModel: deepseek-flash")
        self.assertEqual(self.state["1"]["model"], FLASH)
        self.dispatch("hi")
        self.assertEqual((self.calls[-1]["agent"], self.calls[-1]["model"]), ("deepseek", FLASH))

    def test_new_deepseek_pro_with_a_first_message(self):
        self.dispatch("/new deepseek pro explain monads")
        self.assertEqual(self.notices()[-1], "🆕 New conversation\nAgent: DeepSeek Pro\nModel: deepseek-pro")
        call, = self.calls
        self.assertEqual((call["agent"], call["session"], call["model"]), ("deepseek", None, PRO))
        self.assertTrue(call["text"].endswith("explain monads"), call["text"])
        self.dispatch("and functors?")
        self.assertEqual((self.calls[-1]["session"], self.calls[-1]["model"]), ("deepseek-1", PRO), "resumed, same model")

    def test_flash_with_a_first_message(self):
        self.dispatch("/new deepseek flash pro tips please")
        call, = self.calls
        self.assertEqual(call["model"], FLASH)
        self.assertTrue(call["text"].endswith("pro tips please"), "only one model word is taken")

    def test_bare_new_deepseek_uses_the_configured_default(self):
        self.dispatch("/new deepseek pro")
        self.dispatch("/new deepseek hello")
        self.assertEqual(self.notices()[-1],
                         "🆕 New conversation\nAgent: DeepSeek Flash\nModel: deepseek-flash (default)")
        self.assertNotIn("model", self.state["1"])
        self.assertIsNone(self.calls[-1]["model"], "no RA_MODEL: provider.sh uses deepseek_model_alias")
        self.use_config({"deepseek_model_alias": PRO})
        self.dispatch("/new deepseek")
        self.assertEqual(self.notices()[-1].splitlines()[2], "Model: deepseek-pro (default)")

    def test_other_agents_and_accounts_unchanged(self):
        self.dispatch("/new codex hello")
        self.assertEqual(self.notices()[-1], "🆕 New conversation\nAgent: codex (main)")
        self.assertEqual((self.calls[-1]["agent"], self.calls[-1]["model"]), ("codex", None))
        self.assertTrue(self.calls[-1]["text"].endswith("hello"))
        self.dispatch("/new claude pro tips")
        self.assertEqual((self.calls[-1]["agent"], self.calls[-1]["model"]), ("claude", None))
        self.assertTrue(self.calls[-1]["text"].endswith("pro tips"))

    def test_invalid_default_is_reported_in_confirmation_and_status(self):
        for alias in ("luna", f" {FLASH} "):
            with self.subTest(alias=alias):
                self.use_config({"deepseek_model_alias": alias})
                self.dispatch("/new deepseek")
                expected = f"Model: Invalid default alias {alias!r}"
                self.assertIn(expected, self.notices()[-1].splitlines())
                status = tb.agent_report(self.state["1"], AGENTS, {}, checker=lambda a, acct: True)
                self.assertIn("Model: Unknown", status.splitlines())
                self.assertNotIn("model", self.state["1"])

    def test_work_to_single_binding_and_legacy_personal(self):
        work = accounts.config_dir("claude", "alt")
        work.mkdir(exist_ok=True)
        self.dispatch("/new claude work")
        self.assertEqual(self.state["1"]["account"], "alt")
        self.dispatch("/new deepseek pro")
        self.assertTrue(self.notices()[-1].startswith("🆕 New conversation\nAgent: DeepSeek Pro"))
        self.assertEqual(self.state["1"]["model"], PRO)
        self.dispatch("hello")
        before = deepcopy(self.state)
        for command in ("/new deepseek", "/new deepseek flash", "/new deepseek pro"):
            with self.subTest(command=command):
                self.dispatch(command + " work")
                self.assertEqual(self.tg.texts()[-1].splitlines(), [
                    "❌ Nothing changed", "Reason: deepseek has no selectable account.",
                    "Send this command", command,
                ])
                self.assertEqual(self.state, before)
                self.assertEqual(len(self.calls), 1)
        self.dispatch("/new deepseek pro personal")
        self.assertEqual(self.state["1"]["model"], PRO)

    def test_agent_command_uses_rank_and_marks_current_alias(self):
        support.write_routes({}, chain=["codex-alt", "deepseek-pro", "claude-main"])
        self.addCleanup(support.write_routes, {})
        self.dispatch("/new deepseek pro")
        with mock.patch("chat.bridge_controls.threading.Thread") as worker:
            self.dispatch("/agent")
        called = worker.call_args.kwargs
        with mock.patch.object(accounts, "logged_in", return_value=True):
            called["target"](*called["args"])
        text = self.tg.texts()[-1]
        self.assertIn("Agent: DeepSeek Pro", text)
        self.assertIn("1. codex (alt) · logged in\n▶ 2. DeepSeek Pro · ready\n3. claude (main)", text)
        self.assertIn("Unranked · DeepSeek Flash", text)
        self.assertNotIn("DeepSeek Pro (main)", text)
        self.assertEqual(text.count("▶ 2."), 1)

    def test_private_usage_command_preserves_order_and_separate_alias_data(self):
        import usage_limits

        support.write_routes({}, chain=["deepseek-pro", "deepseek-flash", "claude-main"])
        self.addCleanup(support.write_routes, {})
        self.dispatch("/new deepseek flash")
        with mock.patch("chat.bridge_controls.threading.Thread") as worker:
            self.dispatch("/usage")
        called = worker.call_args.kwargs

        def usage(agent, *args):
            if agent == "deepseek":
                return {"by_alias": {PRO: ["Estimated spend: $1"], FLASH: ["Estimated spend: $2"]},
                        "shared_lines": ["Since: Dec 1"], "lines": ["Spend this month: $3"]}
            return {"windows": [{"label": "5-hour", "used_percent": 5}]}

        with mock.patch.object(usage_limits, "query", side_effect=usage):
            called["target"](*called["args"])
        text = self.tg.texts()[-1]
        self.assertIn("1. DeepSeek Pro\nEstimated spend: $1", text)
        self.assertIn("▶ 2. DeepSeek Flash\nEstimated spend: $2", text)
        self.assertIn("3. claude (main)\n5-hour: 5% used", text)
        self.assertIn("Unranked · codex (main)", text)
        self.assertNotIn("$3", text)
        self.assertEqual(text.count("Since: Dec 1"), 1)

    def test_bare_new_keeps_the_model(self):
        self.dispatch("/new deepseek pro")
        self.dispatch("/new")
        self.assertEqual(self.state["1"]["model"], PRO)
        self.assertIn("Model: deepseek-pro", self.notices()[-1])

    def test_new_keeps_profile_until_an_explicit_destination(self):
        from types import SimpleNamespace
        from unittest import mock

        self.bridge.owner = USER
        profile_id = "p-" + "1" * 24
        profile = SimpleNamespace(id=profile_id, name="Research")
        target = SimpleNamespace(agent="deepseek", account=None, binding="main", alias=PRO)
        with mock.patch.object(tb.named_profiles, "selected", return_value=(profile, target)), \
                mock.patch.object(tb.accounts, "logged_in", return_value=True):
            self.dispatch(f"/new {profile_id}")
            self.dispatch("/new")
            self.assertEqual(self.state["1"]["profile_id"], profile_id)
            self.assertIn("Profile: Research", self.notices()[-1])
            self.assertNotIn("main", self.notices()[-1])
            self.dispatch("/new deepseek pro")
        self.assertNotIn("profile_id", self.state["1"])
        self.assertEqual(self.state["1"]["model"], PRO)

    def test_two_chats_use_two_models_at_once(self):
        self.dispatch("/new deepseek pro", chat=1)
        self.dispatch("/new deepseek flash", chat=2)
        for chat in (1, 2, 1, 2):
            self.dispatch(f"hello from {chat}", chat=chat)
        self.assertEqual([(c["chat"], c["model"]) for c in self.calls], [(1, PRO), (2, FLASH), (1, PRO), (2, FLASH)])
        self.assertEqual(self.state["1"]["model"], PRO)
        self.assertEqual(self.state["2"]["model"], FLASH)
        cfg = json.loads(host_config.HOST_CONFIG.read_text())
        self.assertEqual(cfg["settings"], {}, "no host setting changed")

    def test_reply_switch_back_restores_the_model(self):
        self.dispatch("/new deepseek pro")
        self.dispatch("question for pro")
        pro_reply = self.tg.sent[-1]["ids"][-1]
        self.dispatch("/new deepseek flash")
        self.dispatch("question for flash")
        self.assertEqual(self.calls[-1]["model"], FLASH)
        self.dispatch("back to pro", reply_to={"from": "bot", "name": None, "text": "x", "partial": False,
                                              "media": None, "message_id": pro_reply})
        switched = next(t for t in self.tg.texts() if t.startswith("↩️ Switched conversation"))
        self.assertIn("\nAgent: DeepSeek Pro (was DeepSeek Flash)\nModel: deepseek-pro\n", switched)
        self.assertEqual((self.calls[-1]["session"], self.calls[-1]["model"]), ("deepseek-1", PRO))
        self.assertEqual(self.state["1"]["model"], PRO)
        parked = [c for c in self.state["1"]["convs"].values() if c.get("model") == FLASH]
        self.assertEqual(len(parked), 1, "the flash conversation is parked with its model")

    def test_chats_switch_restores_the_model_and_says_so(self):
        self.dispatch("/new deepseek pro")
        self.dispatch("question for pro")
        self.dispatch("/new claude")
        self.dispatch("question for claude")
        self.dispatch("/chats 2")
        self.assertIn("Agent: DeepSeek Pro (was claude (main))\nModel: deepseek-pro", self.tg.texts()[-1])
        self.dispatch("/where")
        self.assertIn("Agent: DeepSeek Pro\nModel: deepseek-pro", self.tg.texts()[-1])
        self.dispatch("more")
        self.assertEqual((self.calls[-1]["agent"], self.calls[-1]["session"], self.calls[-1]["model"]),
                         ("deepseek", "deepseek-1", PRO))

    def test_agent_report_shows_the_model(self):
        self.dispatch("/new deepseek pro")
        text = tb.agent_report(self.state["1"], AGENTS, {a: set() for a in AGENTS}, checker=lambda a, acct: True)
        self.assertTrue(text.startswith("🤖 Agents\nAgent: deepseek\nModel: deepseek-pro\n"), text)
        self.assertIn("Models: /new deepseek flash | pro", text)
        self.dispatch("/new claude")
        text = tb.agent_report(self.state["1"], AGENTS, {a: set() for a in AGENTS}, checker=lambda a, acct: True)
        self.assertNotIn("Model:", text)

    def test_usage_mentions_models(self):
        self.assertIn("/new deepseek pro", cs.NEW_USAGE)

    def test_idle_new_conversation_keeps_the_model(self):
        self.dispatch("/new deepseek pro")
        chat = self.state["1"]
        self.assertEqual(cs.new_text(chat["agent"], cs.chat_account(chat), cs.chat_model(chat)),
                         "/new deepseek pro")

    def test_fallback_notice_returns_to_the_selected_model(self):
        def unavailable(agent, *args, **kwargs):
            result = self.fake_agent(agent, *args, **kwargs)
            return (None, None, {"unavailable": "the gateway is down"}) if agent == "deepseek" else result

        with mock.patch.object(tb, "fallback_agents", return_value=["claude"]), \
                mock.patch.object(tb, "run_agent", side_effect=unavailable):
            self.dispatch("/new deepseek pro hello")
        self.assertEqual([(c["agent"], c["model"]) for c in self.calls], [("deepseek", PRO), ("claude", None)])
        self.assertTrue(any("/new deepseek pro switches back." in t for t in self.tg.texts()))


class RunAgentEnvTest(ConfigMixin, unittest.TestCase):
    """run_agent hands only a valid model to provider_chat as RA_MODEL, and never inherits one."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.use_config()

    def env_of(self, agent, model=None):
        seen = {}

        class FakePopen:
            def __init__(self, args, *a, env=None, **k):
                if env is not None and "provider_chat" in " ".join(args):
                    seen.update(env)
                raise OSError("stop here")

        with mock.patch.object(accounts.subprocess, "Popen", FakePopen), \
                mock.patch.dict(os.environ, {"RA_MODEL": "inherited"}):
            tb.run_agent(agent, None, "hi", model=model)
        return seen

    def test_model_env(self):
        self.assertEqual(self.env_of("deepseek", PRO)["RA_MODEL"], PRO)
        self.assertEqual(self.env_of("deepseek", FLASH)["RA_MODEL"], FLASH)
        self.assertNotIn("RA_MODEL", self.env_of("deepseek"), "the default: never inherited")
        self.assertNotIn("RA_MODEL", self.env_of("deepseek", "luna"), "not one of its models")
        self.assertNotIn("RA_MODEL", self.env_of("codex", PRO), "codex has no models")


    def test_task_exec_env_uses_the_attempt_alias(self):
        self.use_config({"deepseek_model_alias": FLASH})
        support.write_routes({"task": {"ref": "deepseek-pro"}}, chain=["deepseek-flash", "deepseek-pro"])
        self.addCleanup(support.write_routes, {})
        seen = []

        def start(agent, account, session, extra, root, **kwargs):
            seen.append((agent, account, extra["RA_MODEL"], extra["RA_ORDERED_ROUTE"]))
            raise OSError("start failed")

        task = {"id": "alias-test", "account_source": "inherited", "account": "alt"}
        msg = {"chat_id": 1, "user_id": USER, "text": "check"}
        with mock.patch.object(accounts, "start_chat", side_effect=start), \
                mock.patch.object(accounts, "logged_in", return_value=True), \
                mock.patch.object(tb.gpu_wake, "before_turn", return_value=None):
            tb.run_task(FakeTelegram(), list(AGENTS), msg, task)
        self.assertEqual(seen, [("deepseek", "main", PRO, "1")])
        self.assertEqual(cs.default_model("deepseek"), FLASH)


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class ImagesPerModelTest(BridgeBase):
    """A photo in a deepseek conversation: the real provider_features (RA_MODEL) decides. Flash takes it, pro gets
    the usual "can't read images" reply."""

    def setUp(self):
        super().setUp()
        client = self.tmp / "client.json"
        client.write_text(json.dumps({"v": 1, "base_url": "http://127.0.0.1:9/v1", "api_key": "k",
                                      "aliases": {FLASH: None, PRO: None}, "self_hosted": [],
                                      "text_only": [PRO]}))
        patcher = mock.patch.dict(os.environ, {"RA_GATEWAY_CLIENT_FILE": str(client),
                                               "RA_CONFIG": str(host_config.HOST_CONFIG)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, tf, "FILES_DIR", tf.FILES_DIR)
        tf.FILES_DIR = self.tmp / "files"
        self.tg = FakeTelegram({"p": b"\xff\xd8jpeg"}, ids=True)
        self.bridge.tg = self.tg

    def photo(self, chat=1, **extra):
        self.dispatch("what is this?", chat=chat, file={"kind": "photo", "file_id": "p", "mime": "image/jpeg",
                                                        "size": 6}, **extra)

    def previous_flash_reply(self):
        self.dispatch("/new deepseek flash hello")
        reply = self.tg.sent[-1]["ids"][-1]
        self.dispatch("/new deepseek pro hello")
        self.calls.clear()
        return {"from": "bot", "text": "hello", "message_id": reply}

    def tap_stay(self):
        switch = next(s for s in reversed(self.tg.sent) if s["text"].startswith("↩️ Switched conversation"))
        self.dispatch("", command="stay", token=switch["buttons"][0][1].split(":")[-1])

    def assert_saved_photo_refused_in_pro(self):
        self.assertEqual(self.state["1"]["model"], PRO)
        saved, = tf.FILES_DIR.glob("*/*.jpg")
        reply = self.tg.texts()[-1]
        self.assertTrue(reply.startswith("📎 File saved, not read\n"), reply)
        self.assertIn(f"Saved to: {saved}\nAgent: deepseek can't read images.", reply)

    def test_stay_rerun_checks_saved_photo_in_pro(self):
        self.photo(reply_to=self.previous_flash_reply())
        self.tap_stay()
        self.assertEqual([c["model"] for c in self.calls], [FLASH])
        self.assert_saved_photo_refused_in_pro()

    def test_stay_during_download_checks_saved_photo_in_pro(self):
        reply = self.previous_flash_reply()
        download = self.tg.download

        def stay_and_download(*args):
            self.tap_stay()
            return download(*args)

        with mock.patch.object(self.tg, "download", side_effect=stay_and_download):
            self.photo(reply_to=reply)
        self.assertEqual(self.calls, [])
        self.assert_saved_photo_refused_in_pro()

    def test_auto_return_after_resume_failure_checks_saved_photo_in_pro(self):
        reply = self.previous_flash_reply()

        def missing_session(*args, **kwargs):
            self.fake_agent(*args, **kwargs)
            return None, "deepseek error: no rollout found", None

        with mock.patch.object(tb, "run_agent", side_effect=missing_session):
            self.photo(reply_to=reply)
        self.assertEqual([c["model"] for c in self.calls], [FLASH])
        self.assertTrue(any(t.startswith("↪️ Back to previous conversation") for t in self.tg.texts()))
        self.assert_saved_photo_refused_in_pro()

    def test_flash_reads_the_photo(self):
        self.dispatch("/new deepseek flash")
        self.photo()
        call, = self.calls
        self.assertEqual(call["model"], FLASH)
        self.assertEqual(len(call["images"]), 1)

    def test_pro_says_it_cant_read_images(self):
        self.dispatch("/new deepseek pro")
        self.photo()
        self.assertEqual(self.calls, [], "pro isn't run")
        reply = self.tg.texts()[-1]
        self.assertTrue(reply.startswith("📎 File saved, not read\n"), reply)
        self.assertIn("Agent: deepseek can't read images.", reply)

    def test_default_follows_the_setting_per_chat(self):
        self.dispatch("/new deepseek pro", chat=1)
        self.dispatch("/new deepseek", chat=2)  # default: flash
        self.photo(chat=1)
        self.photo(chat=2)
        self.assertEqual([(c["chat"], c["model"]) for c in self.calls], [(2, None)], "only chat 2's flash runs")

    def test_agent_features_per_model(self):
        self.assertIn("images", tb.agent_features("deepseek", FLASH))
        self.assertNotIn("images", tb.agent_features("deepseek", PRO))
        self.assertIn("images", tb.agent_features("deepseek"), "the default (flash)")
        self.assertIn("documents", tb.agent_features("deepseek", PRO))


if __name__ == "__main__":
    unittest.main()
