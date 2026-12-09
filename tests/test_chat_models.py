"""Offline tests for per-conversation models in Telegram (/new PROFILE [-- message]):
lib/chat/chat_selection.py (CHAT_MODELS from provider.sh, parsing, defaults), the bridge (the model kept in the
conversation, RA_MODEL on every turn of it, the 🆕 notice and /agent), resume (reply-switch, /chats), and the
per-model image check (provider_features with RA_MODEL: flash reads photos, pro doesn't).

Fake Telegram and agent turns; provider_features runs the real deepseek provider.sh against a fake gateway client
file. No network, no AWS, no DeepSeek.
"""

from contextlib import contextmanager
from copy import deepcopy
import json
import os
import pathlib
import re
import shutil
import tempfile
import threading
import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

import support
from support import ROOT, FakeTelegram

support.stub_boto3()
import accounts  # noqa: E402
import host_config  # noqa: E402
from chat import chat_idle, settings_barrier  # noqa: E402
from chat import chat_selection as cs  # noqa: E402
from chat import telegram_bridge as tb  # noqa: E402
from chat import telegram_files as tf  # noqa: E402
from ra_common import agent_profiles, destinations  # noqa: E402
from test_conversations import FakeBridgeSQS  # noqa: E402
from test_local_provider import HAVE_SHELL  # noqa: E402

USER = "42"
AGENTS = ["claude", "codex", "deepseek"]
FLASH, PRO = "deepseek-flash", "deepseek-pro"
REAL_RUN_AGENT = tb.run_agent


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


    def test_default_model_follows_the_setting(self):
        self.assertEqual(cs.default_model("deepseek", cfg={}), FLASH)
        self.assertEqual(cs.default_model("deepseek", cfg={"settings": {"deepseek_model_alias": PRO}}), PRO)
        self.assertEqual(cs.default_model("deepseek", cfg={"settings": {"deepseek_model_alias": "luna"}}), "luna")
        self.assertIsNone(cs.default_model("claude", cfg={}))
        self.assertIsNone(cs.default_model("local", cfg={"settings": {"local_model_alias": "luna"}}))



class BridgeBase(ConfigMixin, unittest.TestCase):
    """The Bridge with fake turns (no threads: the worker's handle() runs here). No tests of its own."""

    def setUp(self):
        self.enterContext(mock.patch.object(settings_barrier.Change, "threaded", settings_barrier.Change.run))
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.addCleanup(os.environ.__setitem__, "RA_TRACES", os.environ["RA_TRACES"])
        os.environ["RA_TRACES"] = str(self.tmp / "traces")
        self.use_config()
        self.enterContext(mock.patch.object(tb, "STATE_WRITER", settings_barrier.ChatStateWriter()))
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
        self.bridge = tb.Bridge(self.tg, FakeBridgeSQS(), "q", {USER}, self.state, owner=USER)
        self.seq = 0

    def fake_agent(self, agent, session, text, chat_id=None, user_id=None, turn=None, images=(), account=None,
                   trace=None, task_kind=None, conv_id=None, model=None, **options):
        self.calls.append({"agent": agent, "session": session, "model": model, "text": text, "chat": chat_id,
                           "images": list(images)})
        return session or f"{agent}-{len(self.calls)}", f"{agent} answer {len(self.calls)}", None

    def dispatch(self, text, chat=1, **extra):
        self.ingest(text, chat, **extra)
        self.run_pending()

    def ingest(self, text, chat=1, **extra):
        self.seq += 1
        self.bridge.dispatch({"MessageId": f"m{self.seq}", "ReceiptHandle": f"h{self.seq}",
                              "Body": json.dumps({"chat_id": chat, "user_id": USER, "text": text,
                                                  "message_id": 1000 + self.seq, **extra}),
                              "Attributes": {"SentTimestamp": str(10 ** 6 + self.seq)}})

    def run_pending(self):
        while self.bridge.pending:
            item, turn = self.bridge.next_message()
            self.bridge.handle_message(item["body"], turn)
            self.bridge.finished(turn, item["body"])

    def notices(self):
        return [t for t in self.tg.texts() if t.startswith("🆕 New conversation")]


class SettingsBarrierTest(BridgeBase):
    def setUp(self):
        super().setUp()
        self.threads = []
        self.release = threading.Event()
        self.enterContext(mock.patch.object(settings_barrier.Change, "threaded", self.run_in_thread()))
        self.addCleanup(self.join_threads)

    def run_in_thread(self):
        def start(change, operation):
            thread = threading.Thread(target=change.run, args=(operation,), daemon=True)
            self.threads.append(thread)
            thread.start()
        return start

    def join_threads(self):
        self.release.set()
        for thread in self.threads:
            thread.join(2)
            self.assertFalse(thread.is_alive())

    def test_waits_in_order_and_other_chat_runs(self):
        self.check_new_settings(PRO)

    def test_refusal_sends_one_notice_and_keeps_profile(self):
        self.check_new_settings(FLASH, fail=True)

    def check_new_settings(self, model, *, fail=False):
        entered = threading.Event()
        pick = cs.pick_new

        def select(*args):
            entered.set()
            if not self.release.wait(2):
                raise AssertionError("test did not release the setting change")
            if fail:
                raise ValueError("profile login unavailable")
            return pick(*args)

        self.state["1"] = {"profile_id": FLASH}
        with mock.patch.object(cs, "pick_new", side_effect=select):
            self.ingest("/new deepseek-pro")
            self.assertTrue(entered.wait(1))
            self.ingest("first")
            self.ingest("second")
            self.ingest("independent", chat=2)
            with self.bridge.cond:
                self.assertEqual(self.bridge.pick(), "m4")
            item, turn = self.bridge.next_message()
            self.bridge.handle_message(item["body"], turn)
            self.bridge.finished(turn, item["body"])
            with self.bridge.cond:
                self.assertIsNone(self.bridge.pick())
            self.join_threads()
        self.run_pending()
        self.assertEqual([(c["text"], c["model"]) for c in self.calls],
                         [("independent", None), ("first", model), ("second", model)])
        failures = [msg for msg in self.tg.sent if "Not changed" in msg["text"]]
        if fail:
            self.assertEqual([msg["text"] for msg in failures], ["❌ Not changed, still using deepseek-flash"])
            self.assertEqual(failures[0]["reply_to"], 1001)
        else:
            self.assertEqual(failures, [])
            self.assertEqual(self.notices(), ["🆕 New conversation\nProfile: deepseek-pro"])

    def test_failed_state_write_leaves_old_profile_in_effect(self):
        self.state["1"] = {"profile_id": FLASH}
        with mock.patch.object(host_config, "stage_json", side_effect=OSError("disk write failed")):
            self.ingest("/new deepseek-pro")
            self.join_threads()
        self.dispatch("use the active profile")
        self.assertEqual(self.calls[-1]["model"], FLASH)
        self.assertEqual(self.tg.texts().count("❌ Not changed, still using deepseek-flash"), 1)

    def test_slow_state_write_releases_chat_without_delaying_other_chat(self):
        self.check_slow_state_write(stall_publish=False)

    def test_slow_final_replace_releases_both_chats_and_repairs_disk(self):
        self.check_slow_state_write(stall_publish=True)

    def check_slow_state_write(self, *, stall_publish):
        entered = threading.Event()
        repaired = threading.Event()
        stage = host_config.stage_json
        flush = tb.STATE_WRITER._flush
        self.state["1"] = {"profile_id": FLASH}

        def stall():
            entered.set()
            if not self.release.wait(2):
                raise AssertionError("test did not release persistence")

        def repair(*args):
            try:
                flush(*args)
            finally:
                repaired.set()

        @contextmanager
        def slow_stage(path, state, *args, **kwargs):
            with stage(path, state, *args, **kwargs) as publish:
                is_candidate = state.get("1", {}).get("profile_id") == PRO
                if is_candidate and not stall_publish:
                    stall()

                def replace():
                    if is_candidate and stall_publish:
                        stall()
                    publish()

                yield replace

        with (mock.patch.object(settings_barrier, "WAIT_SECONDS", 0.3),
              mock.patch.object(host_config, "stage_json", slow_stage),
              mock.patch.object(tb.STATE_WRITER, "_flush", side_effect=repair)):
            self.ingest("/new deepseek-pro")
            self.assertTrue(entered.wait(1))
            self.ingest("waiting")
            self.ingest("other chat", chat=2)
            with self.bridge.cond:
                self.assertEqual(self.bridge.pick(), "m3")
                timer = self.bridge.settings_barrier.lanes["1"][0].timer
            item, turn = self.bridge.next_message()
            self.bridge.handle_message(item["body"], turn)
            self.bridge.finished(turn, item["body"])
            with self.bridge.cond:
                self.assertTrue(self.bridge.cond.wait_for(lambda: self.bridge.pick() == "m2", timeout=1))
            self.run_pending()
            self.assertFalse(self.release.is_set())
            self.join_threads()
            if stall_publish:
                self.assertTrue(repaired.wait(1))
            timer.join(1)
        self.assertEqual([(call["text"], call["model"]) for call in self.calls],
                         [("other chat", None), ("waiting", FLASH)])
        self.assertEqual(self.tg.texts().count("❌ Not changed, still using deepseek-flash"), 1)
        self.assertEqual(self.notices(), [])
        self.assertEqual(json.loads(tb.STATE_FILE.read_text()), self.state)
        self.assertEqual(self.state["1"]["profile_id"], FLASH)

    def test_slow_new_conversation_button_validation_releases_both_chats(self):
        entered = threading.Event()
        agents = tb.chat_agents
        self.state["1"] = {"profile_id": FLASH, "session": "kept", "conv_id": "current",
                           "idle": {"token": "notice", "conv": "current", "at": 1000}}

        def validate():
            if settings_barrier.current_change.get():
                entered.set()
                if not self.release.wait(2):
                    raise AssertionError("test did not release button validation")
            return agents()

        with (mock.patch.object(settings_barrier, "WAIT_SECONDS", 0.3),
              mock.patch.object(tb, "chat_agents", side_effect=validate)):
            self.ingest("", command="idle_new", token="notice")
            self.assertTrue(entered.wait(1))
            self.ingest("waiting")
            self.ingest("other chat", chat=2)
            with self.bridge.cond:
                self.assertEqual(self.bridge.pick(), "m3")
                timer = self.bridge.settings_barrier.lanes["1"][0].timer
            self.run_pending()
            self.join_threads()
            timer.join(1)
        self.assertEqual([(call["text"], call["session"]) for call in self.calls],
                         [("other chat", None), ("waiting", "kept")])
        self.assertEqual(self.state["1"]["conv_id"], "current")
        self.assertEqual(self.tg.texts().count("❌ Not changed, still using deepseek-flash"), 1)

    def test_continue_releases_chat_while_attachment_preflight_is_stalled(self):
        checking = threading.Event()
        checked = threading.Event()
        self.state["1"] = {"profile_id": FLASH, "stalled": {
            "needs": ["images"], "route": {"offer": "test", "target": "codex-main",
                                          "remaining": [], "mode": "down", "label": "codex-main"},
        }}
        target = tb.job_routes.problem
        budgets = []

        def readiness(selection, *args, **kwargs):
            if selection.agent == "codex":
                budgets.append(kwargs["login_timeout"])
                return None
            return target(selection, *args, **kwargs)

        def features(agent, model, *, timeout):
            budgets.append(timeout)
            checking.set()
            if not self.release.wait(2):
                raise AssertionError("test did not release preflight")
            return {"images"}

        run_change = settings_barrier.Change.run

        def run(change, operation):
            try:
                run_change(change, operation)
            finally:
                checked.set()

        with (mock.patch.object(settings_barrier, "WAIT_SECONDS", 0.2),
              mock.patch.object(settings_barrier.Change, "run", run),
              mock.patch.object(tb.job_routes, "problem", side_effect=readiness),
              mock.patch.object(tb, "agent_features", side_effect=features)):
            self.ingest("", command="fallback", agent="codex-main", route_offer="test")
            self.ingest("while checking")
            item, turn = self.bridge.next_message()
            timer = turn.change.timer
            worker = threading.Thread(target=self.bridge.handle_message, args=(item["body"], turn), daemon=True)
            worker.start()
            try:
                self.assertTrue(checking.wait(1))
                self.assertTrue(worker.is_alive())
                worker.join(1)
                self.assertFalse(worker.is_alive())
                self.bridge.finished(turn, item["body"])
                self.run_pending()
            finally:
                self.release.set()
                self.assertTrue(checked.wait(1))
                timer.join(1)
        self.assertEqual([(call["text"], call["model"]) for call in self.calls], [("while checking", FLASH)])
        self.assertGreater(budgets[1], 0)
        self.assertLessEqual(budgets[1], budgets[0])
        self.assertEqual(self.tg.texts().count("❌ Not changed, still using deepseek-flash"), 1)

    def test_second_change_keeps_the_message_between_changes(self):
        entered = threading.Event()
        pick = cs.pick_new

        def select(*args):
            entered.set()
            if not self.release.wait(2):
                raise AssertionError("test did not release the first change")
            return pick(*args)

        with mock.patch.object(cs, "pick_new", side_effect=select):
            self.ingest("/new deepseek-pro")
            self.assertTrue(entered.wait(1))
            self.ingest("between")
            self.ingest("/new deepseek-flash")
            self.ingest("after")
            self.release.set()
            with self.bridge.cond:
                self.assertTrue(self.bridge.cond.wait_for(lambda: self.bridge.pick() == "m2", timeout=1))
            item, turn = self.bridge.next_message()
            self.bridge.handle_message(item["body"], turn)
            self.bridge.finished(turn, item["body"])
            self.join_threads()
        self.run_pending()
        self.assertEqual([(c["text"], c["model"]) for c in self.calls], [("between", PRO), ("after", FLASH)])

    def test_chat_reads_one_catalog_and_route_generation(self):
        self.dispatch("/new deepseek-pro")
        support.write_routes({"chat": {"mode": "none"}}, chain=[PRO])
        self.addCleanup(support.write_routes, {})
        provider_file = tb.RA_ROOT / "providers/deepseek/provider.sh"
        read = pathlib.Path.read_text
        generations = []
        launch_metadata = []

        def read_text(path, *args, **kwargs):
            if path == provider_file:
                generations.append(path)
                if len(generations) > 1:
                    return ""
                return read(path, *args, **kwargs) + "\nPROMPT_PROFILE=lean\n"
            return read(path, *args, **kwargs)

        def launch(agent, account, session, extra, root, **kwargs):
            launch_metadata.append((accounts.single_binding(agent, root), cs.models_of(agent), extra["RA_MODEL"]))
            self.assertIn("The full rules:", extra["RA_INSTRUCTIONS"])
            return SimpleNamespace(returncode=0)

        reply = json.dumps({"session_id": "deepseek-1", "text": "Pro reply", "error": None})
        with (mock.patch.object(agent_profiles, "load", wraps=agent_profiles.load) as profiles,
              mock.patch.object(tb.job_routes.routes, "load", wraps=tb.job_routes.routes.load) as routes,
              mock.patch.object(tb, "chat_agents", side_effect=lambda: tb.job_routes.chat_capable(tb.RA_ROOT)) as agents,
              mock.patch.object(pathlib.Path, "read_text", read_text),
              mock.patch.object(tb, "run_agent", REAL_RUN_AGENT),
              mock.patch.object(accounts, "start_chat", side_effect=launch),
              mock.patch.object(tb.gpu_wake, "before_turn", return_value=None),
              mock.patch.object(tb.turn_record, "kill_strays"),
              mock.patch.object(tb, "collect", return_value=(reply, "", False))):
            self.dispatch("launch")
        agents.assert_called_once()
        self.assertEqual(generations, [provider_file])
        self.assertEqual(launch_metadata, [(True, {"flash": FLASH, "pro": PRO}, PRO)])
        profiles.assert_called_once()
        routes.assert_called_once()
        self.assertIn("Pro reply", self.tg.texts()[-1])

    def test_signed_route_approval_uses_same_barrier(self):
        entered = threading.Event()
        apply = tb.email_relay.run_routes_approval

        def runner(*_args, **_kwargs):
            entered.set()
            if not self.release.wait(2):
                raise AssertionError("test did not release the approval")
            support.write_routes({"chat": {"mode": "none"}}, chain=[PRO])
            return subprocess.CompletedProcess([], 0, b'{"ok":true,"text":"Routing changed"}', b"")

        self.addCleanup(support.write_routes, {})
        with mock.patch.object(tb.email_relay, "run_routes_approval",
                               side_effect=lambda *args, **kw: apply(*args, runner=runner, **kw)):
            self.ingest("", routes_approval={"a": "approve"})
            self.assertTrue(entered.wait(1))
            self.ingest("after approval")
            with self.bridge.cond:
                self.assertIsNone(self.bridge.pick())
            self.join_threads()
        with mock.patch.object(tb, "plan_route", wraps=tb.plan_route) as plan:
            self.run_pending()
        self.assertEqual(plan.call_args.args[0]["chain"], [PRO])
        self.assertIn("Routing changed", self.tg.texts())

    def test_timeout_releases_old_profile_and_late_change_applies_to_next_turn(self):
        pick = cs.pick_new
        self.state["1"] = {"profile_id": FLASH}
        self.assertEqual(settings_barrier.WAIT_SECONDS, 10)

        def select(*args):
            if not self.release.wait(2):
                raise AssertionError("test did not release the setting change")
            return pick(*args)

        with mock.patch.object(settings_barrier, "WAIT_SECONDS", 0.05), \
                mock.patch.object(cs, "pick_new", side_effect=select), \
                mock.patch.object(tb.tracing, "write_action", wraps=tb.tracing.write_action) as trace:
            self.ingest("/new deepseek-pro", trace_id="t_0123456789abcdef")
            self.ingest("during")
            with self.bridge.cond:
                timer = self.bridge.settings_barrier.lanes["1"][0].timer
                self.assertTrue(self.bridge.cond.wait_for(lambda: self.bridge.pick() == "m2", timeout=1))
            self.run_pending()
            self.assertEqual(self.calls[-1]["model"], FLASH)
            self.join_threads()
            timer.join(1)
            trace.assert_any_call("bridge", "chat.settings", "error", "timeout", "t_0123456789abcdef",
                                  control="new")
        self.dispatch("after")
        self.assertEqual(self.calls[-1]["model"], PRO)
        self.assertEqual(self.tg.texts().count("❌ Not changed, still using deepseek-flash"), 1)
        self.assertEqual(self.notices(), [])


class BridgeModelTest(BridgeBase):
    """/new PROFILE through the Bridge."""

    def test_new_deepseek_flash(self):
        self.dispatch("/new deepseek-flash")
        self.assertEqual(self.notices()[-1], "🆕 New conversation\nProfile: deepseek-flash")
        self.assertEqual(self.state["1"]["profile_id"], FLASH)
        self.dispatch("hi")
        self.assertEqual((self.calls[-1]["agent"], self.calls[-1]["model"]), ("deepseek", FLASH))

    def test_new_deepseek_pro_with_a_first_message(self):
        self.dispatch("/new deepseek-pro -- explain monads")
        self.assertEqual(self.notices()[-1], "🆕 New conversation\nProfile: deepseek-pro")
        call, = self.calls
        self.assertEqual((call["agent"], call["session"], call["model"]), ("deepseek", None, PRO))
        self.assertTrue(call["text"].endswith("explain monads"), call["text"])
        self.dispatch("and functors?")
        self.assertEqual((self.calls[-1]["session"], self.calls[-1]["model"]), ("deepseek-1", PRO), "resumed, same model")

    def test_flash_with_a_first_message(self):
        self.dispatch("/new deepseek-flash -- pro tips please")
        call, = self.calls
        self.assertEqual(call["model"], FLASH)
        self.assertTrue(call["text"].endswith("pro tips please"), "only one model word is taken")


    def test_other_agents_and_accounts_unchanged(self):
        self.dispatch("/new codex-main -- hello")
        self.assertEqual(self.notices()[-1], "🆕 New conversation\nProfile: codex-main")
        self.assertEqual((self.calls[-1]["agent"], self.calls[-1]["model"]), ("codex", None))
        self.assertTrue(self.calls[-1]["text"].endswith("hello"))
        self.dispatch("/new claude-main -- pro tips")
        self.assertEqual((self.calls[-1]["agent"], self.calls[-1]["model"]), ("claude", None))
        self.assertTrue(self.calls[-1]["text"].endswith("pro tips"))


    def test_invalid_profile_reports_the_current_profile(self):
        self.dispatch("/new deepseek-pro")
        self.dispatch("hello")
        before = deepcopy(self.state)
        self.dispatch("/new deepseek-pro work")
        self.assertEqual(self.state, before)
        self.assertEqual(self.tg.texts()[-1], "❌ Not changed, still using deepseek-pro")
        self.assertEqual(len(self.calls), 1)


    def test_agent_command_shows_profile_and_order(self):
        support.write_routes({}, chain=["codex-alt", "deepseek-pro", "claude-main"])
        self.addCleanup(support.write_routes, {})
        self.dispatch("/new deepseek-pro")
        with mock.patch("chat.bridge_controls.threading.Thread") as worker:
            self.dispatch("/agent")
        called = worker.call_args.kwargs
        with mock.patch.object(accounts, "logged_in", return_value=True):
            called["target"](*called["args"])
        text = self.tg.texts()[-1]
        self.assertIn("Profile: deepseek-pro\nID: deepseek-pro\nProvider: deepseek\nLogin: Gateway", text)
        self.assertIn("Chat fallback (down): claude-main", text)
        self.assertIn("▶ deepseek-pro · Ready", text)
        self.assertIn("deepseek-flash · Ready", text)


    def test_private_usage_command_preserves_order_and_separate_alias_data(self):
        import usage_limits

        support.write_routes({}, chain=["deepseek-pro", "deepseek-flash", "claude-main"])
        self.addCleanup(support.write_routes, {})
        self.dispatch("/new deepseek-flash")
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
        self.dispatch("/new deepseek-pro")
        self.dispatch("/new")
        self.assertEqual(self.state["1"]["profile_id"], PRO)
        self.assertIn("Profile: deepseek-pro", self.notices()[-1])

    def test_new_keeps_profile_until_an_explicit_destination(self):
        base = destinations.BUILTINS[destinations.Ref(PRO)]
        profile = agent_profiles.new_profile("pro-long", base, {}, {})
        with mock.patch.object(tb.named_profiles, "load", return_value={profile.id: profile}), \
                mock.patch.object(accounts, "logged_in", return_value=True) as login:
            self.dispatch("/new PRO-LONG")
            self.dispatch("/new")
            self.assertEqual(self.state["1"]["profile_id"], profile.id)
            self.assertIn("Profile: pro-long", self.notices()[-1])
            self.dispatch("/new deepseek-pro")
        self.assertEqual([call.kwargs["model"] for call in login.call_args_list], [PRO, PRO])
        self.assertEqual(self.state["1"]["profile_id"], PRO)

    def test_unavailable_custom_profile_keeps_running_and_queued_turns(self):
        base = destinations.BUILTINS[destinations.Ref(PRO)]
        profiles = {}
        for dest, name in ((base, "expired"), (destinations.Destination(base.ref, base.agent, None, "missing"),
                                               "missing-model")):
            profile = agent_profiles.new_profile(name, dest, {}, profiles)
            profiles[profile.id] = profile
        self.dispatch("/new deepseek-flash")
        self.dispatch("earlier")
        with self.bridge.cond:
            self.bridge.enqueue("running", {"handle": None, "sent": 1, "body": {"chat_id": 1, "text": "running"}})
        _, turn = self.bridge.next_message()
        with self.bridge.cond:
            self.bridge.enqueue("waiting", {"handle": None, "sent": 2, "body": {"chat_id": 1, "text": "waiting"}})
        before = deepcopy(self.state)
        with mock.patch.object(tb.named_profiles, "load", return_value=profiles), \
                mock.patch.object(accounts, "logged_in", return_value=False) as login:
            for name in ("expired", "missing-model"):
                self.bridge.cmd_new({"chat_id": 1, "user_id": USER}, f"/new {name}", "command", "receipt", 10**7)
                self.assertIn("❌ Nothing changed", self.tg.texts()[-1])
                self.assertEqual(self.state, before)
                self.assertFalse(turn.aborted)
                self.assertEqual(list(self.bridge.pending), ["waiting"])
        login.assert_called_once()
        self.assertEqual(login.call_args.kwargs["model"], PRO)

    def test_runtime_error_uses_renamed_profile(self):
        base = destinations.BUILTINS[destinations.Ref(PRO)]
        profile = agent_profiles.Profile(PRO, "pro", base.agent, base.account, base.alias, {})

        def fail(*args, trace, **kwargs):
            trace.update(outcome="error", reason="provider_error")
            return None, "deepseek failed (exit 1):\nraw diagnostic", None

        with mock.patch.object(tb.named_profiles, "load", return_value={PRO: profile}), \
                mock.patch.object(tb, "run_agent", side_effect=fail):
            self.dispatch("/new pro -- hello")
        self.assertIn("Profile: pro", self.tg.texts()[-1])
        self.assertNotIn("deepseek", self.tg.texts()[-1])
        self.assertNotIn("raw diagnostic", str(self.state["1"]["history"]))

    def test_load_migrates_current_and_parked_sessions(self):
        tb.STATE_FILE.write_text(json.dumps({"1": {"agent": "claude", "account": "alt", "session": "s",
                                                   "convs": {"old": {"agent": "deepseek", "account": "alt",
                                                                     "model": PRO, "session": "d"}}}}))
        chat = tb.load_state()["1"]
        self.assertEqual((chat["profile_id"], chat["session"]), ("claude-alt", "s"))
        self.assertEqual(chat["convs"]["old"], {"profile_id": PRO, "session": "d", "gateway_work": True})
        self.assertTrue({"agent", "account", "model"}.isdisjoint(chat))

    def test_two_chats_use_two_models_at_once(self):
        self.dispatch("/new deepseek-pro", chat=1)
        self.dispatch("/new deepseek-flash", chat=2)
        for chat in (1, 2, 1, 2):
            self.dispatch(f"hello from {chat}", chat=chat)
        self.assertEqual([(c["chat"], c["model"]) for c in self.calls], [(1, PRO), (2, FLASH), (1, PRO), (2, FLASH)])
        self.assertEqual(self.state["1"]["profile_id"], PRO)
        self.assertEqual(self.state["2"]["profile_id"], FLASH)
        cfg = json.loads(host_config.HOST_CONFIG.read_text())
        self.assertEqual(cfg["settings"], {}, "no host setting changed")

    def test_reply_switch_back_restores_the_model(self):
        self.dispatch("/new deepseek-pro")
        self.dispatch("question for pro")
        pro_reply = self.tg.sent[-1]["ids"][-1]
        self.dispatch("/new deepseek-flash")
        self.dispatch("question for flash")
        self.assertEqual(self.calls[-1]["model"], FLASH)
        self.dispatch("back to pro", reply_to={"from": "bot", "name": None, "text": "x", "partial": False,
                                              "media": None, "message_id": pro_reply})
        switched = next(t for t in self.tg.texts() if t.startswith("↩️ Switched conversation"))
        self.assertIn("\nProfile: deepseek-pro (was deepseek-flash)\n", switched)
        self.assertEqual((self.calls[-1]["session"], self.calls[-1]["model"]), ("deepseek-1", PRO))
        self.assertEqual(self.state["1"]["profile_id"], PRO)
        parked = [c for c in self.state["1"]["convs"].values() if c.get("profile_id") == FLASH]
        self.assertEqual(len(parked), 1, "the flash conversation is parked with its model")

    def test_chats_switch_restores_the_model_and_says_so(self):
        self.dispatch("/new deepseek-pro")
        self.dispatch("question for pro")
        self.dispatch("/new claude-main")
        self.dispatch("question for claude")
        self.dispatch("/chats 2")
        self.assertIn("Profile: deepseek-pro (was claude-main)", self.tg.texts()[-1])
        self.dispatch("/where")
        self.assertIn("Profile: deepseek-pro", self.tg.texts()[-1])
        self.dispatch("more")
        self.assertEqual((self.calls[-1]["agent"], self.calls[-1]["session"], self.calls[-1]["model"]),
                         ("deepseek", "deepseek-1", PRO))




    def test_fallback_notice_returns_to_the_selected_model(self):
        def unavailable(agent, *args, **kwargs):
            result = self.fake_agent(agent, *args, **kwargs)
            return (None, None, {"unavailable": "the gateway is down", "safe_retry": "capacity"}) if agent == "deepseek" else result

        with mock.patch.object(tb.host_config, "chat_fallback", return_value=["claude"]), \
                mock.patch.object(tb.accounts, "logged_in", return_value=True), \
                mock.patch.object(tb, "run_agent", side_effect=unavailable):
            self.dispatch("/new deepseek-pro -- hello")
        self.assertEqual([(c["agent"], c["model"]) for c in self.calls], [("deepseek", PRO), ("claude", None)])
        self.assertTrue(any("/new deepseek-pro switches back." in t for t in self.tg.texts()))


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
        self.dispatch("/new deepseek-flash -- hello")
        reply = self.tg.sent[-1]["ids"][-1]
        self.dispatch("/new deepseek-pro -- hello")
        self.calls.clear()
        return {"from": "bot", "text": "hello", "message_id": reply}

    def tap_stay(self):
        switch = next(s for s in reversed(self.tg.sent) if s["text"].startswith("↩️ Switched conversation"))
        self.dispatch("", command="stay", token=switch["buttons"][0][1].split(":")[-1])

    def assert_saved_photo_refused_in_pro(self):
        self.assertEqual(self.state["1"]["profile_id"], PRO)
        saved, = tf.FILES_DIR.glob("*/*.jpg")
        reply = self.tg.texts()[-1]
        self.assertTrue(reply.startswith("📎 File saved, not read\n"), reply)
        self.assertIn(f"Saved to: {saved}\nProfile: deepseek-pro can't read images.", reply)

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

    def test_resume_failure_does_not_replay_a_photo(self):
        reply = self.previous_flash_reply()

        def missing_session(*args, **kwargs):
            self.fake_agent(*args, **kwargs)
            return None, "deepseek error: no rollout found", None

        with mock.patch.object(tb, "run_agent", side_effect=missing_session):
            self.photo(reply_to=reply)
        self.assertEqual([c["model"] for c in self.calls], [FLASH])
        self.assertEqual(self.state["1"]["profile_id"], FLASH)


    def test_flash_reads_the_photo(self):
        self.dispatch("/new deepseek-flash")
        self.photo()
        call, = self.calls
        self.assertEqual(call["model"], FLASH)
        self.assertEqual(len(call["images"]), 1)

    def test_pro_says_it_cant_read_images(self):
        self.dispatch("/new deepseek-pro")
        self.photo()
        self.assertEqual(self.calls, [], "pro isn't run")
        reply = self.tg.texts()[-1]
        self.assertTrue(reply.startswith("📎 File saved, not read\n"), reply)
        self.assertIn("Profile: deepseek-pro can't read images.", reply)

    def test_default_follows_the_setting_per_chat(self):
        self.dispatch("/new deepseek-pro", chat=1)
        self.dispatch("/new deepseek-flash", chat=2)  # default: flash
        self.photo(chat=1)
        self.photo(chat=2)
        self.assertEqual([(c["chat"], c["model"]) for c in self.calls], [(2, FLASH)], "only chat 2's flash runs")

    def test_agent_features_per_model(self):
        self.assertIn("images", tb.agent_features("deepseek", FLASH))
        self.assertNotIn("images", tb.agent_features("deepseek", PRO))
        self.assertIn("images", tb.agent_features("deepseek"), "the default (flash)")
        self.assertIn("documents", tb.agent_features("deepseek", PRO))


if __name__ == "__main__":
    unittest.main()
