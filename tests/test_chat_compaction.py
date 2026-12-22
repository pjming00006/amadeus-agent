"""Chat auto-compaction per profile: observed windows, the owner's compaction point, each CLI's mapping and the
long-chat nudge (lib/model_capabilities.py, providers/*/capabilities.py, lib/common.sh, lib/chat/chat_idle.py)."""

import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from support import ROOT, STDLIB_PYTHON
from test_local_provider import HAVE_SHELL, GatewayChatHarness

import model_capabilities as caps  # noqa: E402
from chat import capability_card, chat_idle  # noqa: E402
from ra_common import user_settings  # noqa: E402

CLAUDE = ROOT / "host/providers/claude"
CODEX = ROOT / "host/providers/codex"
SESSION = "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"


def load_rollout():
    import importlib.util
    spec = importlib.util.spec_from_file_location("codex_rollout", CODEX / "rollout.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def token_count(window, last_input):
    return {"timestamp": "2026-12-15T10:00:00Z", "type": "event_msg",
            "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 900_000, "cached_input_tokens": 800_000},
                "last_token_usage": {"input_tokens": last_input, "cached_input_tokens": last_input - 100},
                "model_context_window": window}}}


def write_rollout(home, session, events, day="2026/12/15"):
    path = pathlib.Path(home) / "sessions" / day / f"rollout-2026-12-15T10-00-00-{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return path


class CompactionPointTest(unittest.TestCase):
    def test_min_of_setting_and_two_thirds_of_the_window(self):
        self.assertEqual(caps.compact_at(200_000, 1_000_000), 200_000)
        self.assertEqual(caps.compact_at(200_000, 258_400), 172_266)
        self.assertEqual(caps.compact_at(500_000, 475_000), 316_666)
        self.assertEqual(caps.compact_at(20_000, 45_056), 20_000)

    def test_unknown_window_caps_at_128k(self):
        self.assertEqual(caps.compact_at(200_000, None), 128_000)
        self.assertEqual(caps.compact_at(100_000, None), 100_000)
        self.assertEqual(caps.compact_at(200_000, 12), 128_000, "not a plausible window")
        self.assertEqual(caps.compact_at(None, 1_000_000), 200_000, "default setting")

    def test_setting_in_the_registry(self):
        spec = user_settings.REGISTRY["chat_compact_at_tokens"]
        self.assertEqual(spec.default, 200_000)
        self.assertEqual(user_settings.parse("chat_compact_at_tokens", "150000"), 150_000)
        for bad in ("19999", "1000001", "1.5e5"):
            with self.assertRaises(ValueError):
                user_settings.parse("chat_compact_at_tokens", bad)
        self.assertEqual(caps.COMPACT_DEFAULT, spec.default)
        self.assertEqual(caps.compact_setting(), 200_000, "tests read the registry default (support.py)")


class ObservedWindowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.path = self.tmp / "windows.json"

    def test_per_profile_not_per_provider(self):
        self.assertIsNone(caps.observed_window("claude", "main", "m-a", self.path))
        self.assertTrue(caps.record_window("claude", "main", "m-a", 1_000_000, self.path, now=1))
        self.assertTrue(caps.record_window("claude", "main", "m-b", 200_000, self.path, now=1))
        self.assertTrue(caps.record_window("claude", "alt", "", 400_000, self.path, now=1))
        self.assertEqual(caps.observed_window("claude", "main", "m-a", self.path), 1_000_000)
        self.assertEqual(caps.observed_window("claude", "main", "m-b", self.path), 200_000)
        self.assertEqual(caps.observed_window("claude", None, "m-a", self.path), 1_000_000, "the default account by default")
        self.assertEqual(caps.observed_window("claude", "alt", None, self.path), 400_000)
        self.assertIsNone(caps.observed_window("codex", "main", "m-a", self.path))
        self.assertFalse(caps.record_window("claude", "main", "m-a", 12, self.path))
        self.assertFalse(caps.record_window("other", "main", "m-a", 200_000, self.path))
        self.path.write_text("not json")
        self.assertIsNone(caps.observed_window("claude", "main", "m-a", self.path))

    def test_claude_env_percent_per_profile(self):
        caps.record_window("claude", "main", "m-a", 1_000_000, self.path)
        caps.record_window("claude", "main", "m-b", 200_000, self.path)
        a = caps.chat_launch("claude", "main", "m-a", setting=200_000, path=self.path)
        b = caps.chat_launch("claude", "main", "m-b", setting=200_000, path=self.path)
        self.assertEqual(a, (200_000, 1_000_000, ["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=20"]))
        self.assertEqual(b, (133_333, 200_000, ["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=67"]))
        self.assertEqual(caps.chat_launch("claude", "main", "m-c", setting=200_000, path=self.path),
                         (128_000, None, []), "window unknown: the CLI's default")
        self.assertEqual(caps.chat_launch("claude", "main", "m-a", setting=1_000, path=self.path)[2],
                         ["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=1"])

    def test_codex_flag_per_profile(self):
        caps.record_window("codex", "alt", "gpt-6.2-sol", 475_000, self.path)
        caps.record_window("codex", "alt", "gpt-6-luna", 258_400, self.path)
        sol = caps.chat_launch("codex", "alt", "gpt-6.2-sol", setting=400_000, path=self.path)
        luna = caps.chat_launch("codex", "alt", "gpt-6-luna", setting=400_000, path=self.path)
        self.assertEqual(sol[2], ["-c", "model_auto_compact_token_limit=316666"])
        self.assertEqual(luna[2], ["-c", "model_auto_compact_token_limit=172266"])
        self.assertEqual(caps.chat_launch("codex", "alt", "new", setting=400_000, path=self.path)[2],
                         ["-c", "model_auto_compact_token_limit=128000"])

    def test_gateway_uses_its_configured_window(self):
        caps.record_window("local", "main", "local-qwen", 999_999, self.path)
        self.assertEqual(caps.chat_launch("local", "main", "local-qwen", 45_056, setting=200_000, path=self.path),
                         (30_037, 999_999, ["-c", "model_context_window=45056",
                                           "-c", "model_auto_compact_token_limit=30037"]))
        self.assertEqual(caps.chat_launch("deepseek", "main", "deepseek-flash", 262_144, setting=100_000,
                                          path=self.path)[2],
                         ["-c", "model_context_window=262144", "-c", "model_auto_compact_token_limit=100000"])

    def test_gateway_without_a_window_override_uses_reported_size_only_for_compaction(self):
        caps.record_window("local", None, "luna", 258_400, self.path)
        client = {"aliases": {"luna": None}, "context_windows": {"luna": 45_056}}
        with mock.patch("gateway.model_gateway.client", return_value=client):
            self.assertEqual(caps.chat_launch("local", None, "luna", 0, setting=200_000, path=self.path),
                             (172_266, 258_400, ["-c", "model_auto_compact_token_limit=172266"]))

    def test_main(self):
        out = self.run_main("launch", "claude", "main", "m-a")
        self.assertEqual(out, (0, "128000\n0\n"))
        self.assertEqual(self.run_main("record", "claude", "main", "m-a", "1000000")[0], 0)
        self.assertEqual(self.run_main("launch", "claude", "main", "m-a"),
                         (0, "200000\n1000000\nCLAUDE_AUTOCOMPACT_PCT_OVERRIDE=20\n"))
        self.assertEqual(self.run_main("record", "claude", "main", "m-a", "x")[0], 2)
        with mock.patch.object(caps.host_config, "write_json", side_effect=OSError):
            self.assertEqual(self.run_main("record", "claude", "main", "m-a", "200000")[0], 1)
        self.assertEqual(self.run_main("launch")[0], 2)
        events = [json.loads(line)
                  for f in (pathlib.Path(os.environ["RA_TRACES"]) / "turns").glob("*.jsonl")
                  for line in f.read_text().splitlines() if '"chat.context_window"' in line]
        self.assertEqual([(e["outcome"], e["reason"], e["meta"]) for e in events[-3:]], [
            ("ok", None, {"provider": "claude", "window": 1_000_000}),
            ("refused", "invalid_window", {"provider": "claude"}),
            ("error", "write_failed", {"provider": "claude"}),
        ], "metadata only: no model or account names")

    def run_main(self, *args):
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(caps, "WINDOWS", self.path), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            code = caps.main(list(args))
        return code, out.getvalue()


class ChatReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.path = self.tmp / "windows.json"

    def report(self, provider, account, alias, cfg=None):
        cfg = cfg or {}
        report = caps.describe(caps.Destination("p1", provider, account, alias), cfg)
        return caps.chat_report(report, setting=200_000, path=self.path, cfg=cfg)

    def test_claude_shows_the_observed_window_and_percent(self):
        unknown = self.report("claude", "main", "m-a")
        self.assertEqual(unknown.model_context_limit_tokens.status, "unknown", "never guessed from the model")
        self.assertEqual(unknown.settings.compaction_threshold_percent.effective.status, "unknown")
        caps.record_window("claude", "main", "m-a", 1_000_000, self.path)
        report = self.report("claude", "main", "m-a")
        self.assertEqual(report.model_context_limit_tokens, caps.known(1_000_000, caps.OBSERVED))
        self.assertEqual(report.settings.context_window_tokens.effective, caps.known(1_000_000, caps.OBSERVED))
        self.assertEqual(report.settings.compaction_threshold_percent.effective.value, 20)
        card = capability_card.render(report, "Claude")
        self.assertIn("Model context limit: 1,000,000 tokens", card)
        self.assertIn("Compaction threshold: 20% of window", card)

    def test_codex_shows_the_compaction_point(self):
        caps.record_window("codex", "alt", "gpt-6-luna", 258_400, self.path)
        report = self.report("codex", "alt", "gpt-6-luna")
        self.assertEqual(report.settings.compaction_threshold_tokens.effective.value, 172_266)
        self.assertEqual(report.settings.context_window_tokens.effective.value, 258_400)
        self.assertEqual(self.report("codex", "main", None).settings.compaction_threshold_tokens.effective.value,
                         128_000)

    def test_tasks_keep_the_plain_report(self):
        caps.record_window("codex", "alt", "gpt-6-luna", 258_400, self.path)
        plain = caps.describe(caps.Destination("p1", "codex", "alt", "gpt-6-luna"), {})
        self.assertEqual(plain.settings.compaction_threshold_tokens.effective.status, "unknown")

    def test_gateway_reports_the_configured_window(self):
        caps.record_window("local", None, "local-qwen", 999_999, self.path)
        for provider, alias, window in (("local", "local-qwen", 45_056), ("deepseek", "deepseek-flash", 262_144)):
            client = {"aliases": {alias: None}, "context_windows": {alias: window},
                      "base_url": "http://localhost", "api_key": "test"}
            with mock.patch("gateway.model_gateway.client", return_value=client), self.subTest(provider=provider):
                report = self.report(provider, None, alias)
                self.assertEqual(report.model_context_limit_tokens, caps.known(window, caps.OBSERVED))
                self.assertEqual(report.settings.context_window_tokens.effective.value, window)
                self.assertEqual(report.settings.compaction_threshold_tokens.effective.value, window * 2 // 3)


class RolloutTest(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.rollout = load_rollout()

    def test_newest_token_count_wins(self):
        write_rollout(self.home, SESSION, [
            {"type": "session_meta", "payload": {"id": SESSION}},
            token_count(258_400, 40_000),
            {"type": "compacted", "payload": {}},
            token_count(475_000, 61_000),
            {"type": "event_msg", "payload": {"type": "agent_message"}},
        ])
        self.assertEqual(self.rollout.observe(self.home, SESSION), {"context_window": 475_000, "context_tokens": 61_000, "model": None, "turn_usage": None})

    def test_unknown(self):
        empty = {"context_window": None, "context_tokens": None, "model": None, "turn_usage": None}
        self.assertEqual(self.rollout.observe(self.home, SESSION), empty)
        self.assertEqual(self.rollout.observe(self.home, "../etc"), empty)
        write_rollout(self.home, SESSION, [{"type": "event_msg", "payload": {"type": "token_count", "info": None}}])
        self.assertEqual(self.rollout.observe(self.home, SESSION), empty)

    def test_latest_usage_can_omit_the_window(self):
        latest = token_count(475_000, 61_000)
        del latest["payload"]["info"]["model_context_window"]
        write_rollout(self.home, SESSION, [token_count(258_400, 40_000), latest])
        self.assertEqual(self.rollout.observe(self.home, SESSION), {"context_window": None, "context_tokens": 61_000, "model": None, "turn_usage": None})

    def test_does_not_read_usage_from_the_previous_turn(self):
        empty = {"context_window": None, "context_tokens": None, "model": None, "turn_usage": None}
        write_rollout(self.home, SESSION, [token_count(258_400, 40_000),
                      {"type": "event_msg", "payload": {"type": "task_started"}}])
        self.assertEqual(self.rollout.observe(self.home, SESSION), empty)

    def test_long_file_reads_further_back(self):
        events = [token_count(249_036, 30_000)] + [{"type": "response_item", "payload": {"text": "x" * 1000}}] * 1500
        write_rollout(self.home, SESSION, events)
        self.assertEqual(self.rollout.observe(self.home, SESSION)["context_window"], 249_036)

    def test_model_from_the_newest_turn_context(self):
        events = [{"type": "turn_context", "payload": {"model": "model-a"}}, token_count(258_400, 40_000),
                  {"type": "event_msg", "payload": {"type": "task_started"}},
                  {"type": "turn_context", "payload": {"model": "model-b"}},
                  {"type": "event_msg", "payload": {"type": "agent_message"}}]
        write_rollout(self.home, SESSION, events)
        self.assertEqual(self.rollout.observe(self.home, SESSION)["model"], "model-b")
        write_rollout(self.home, SESSION, [{"type": "turn_context", "payload": {"model": "bad model\n"}}])
        self.assertIsNone(self.rollout.observe(self.home, SESSION)["model"])

    def test_turn_usage_is_the_newest_turns_own(self):
        def record(turn, n):
            return {"type": "token_usage_record", "payload": {"turn_id": turn, "turn_token_usage": {
                "input_tokens": n, "cached_input_tokens": n // 2, "output_tokens": 7},
                "thread_token_usage": {"input_tokens": 10 * n, "cached_input_tokens": 0, "output_tokens": 70}}}
        first = [{"type": "turn_context", "payload": {"turn_id": "u1", "model": "model-a"}}, record("u1", 100)]
        write_rollout(self.home, SESSION, first + [
            {"type": "turn_context", "payload": {"turn_id": "u2", "model": "model-a"}}, record("u2", 200),
            record("u2", 300), {"type": "event_msg", "payload": {"type": "task_complete"}}])
        self.assertEqual(self.rollout.observe(self.home, SESSION)["turn_usage"],
                         {"input_tokens": 300, "cached_input_tokens": 150, "output_tokens": 7})
        write_rollout(self.home, SESSION, first + [
            {"type": "turn_context", "payload": {"turn_id": "u2", "model": "model-a"}}])
        self.assertIsNone(self.rollout.observe(self.home, SESSION)["turn_usage"], "not the previous turn's")

    def test_long_turn_reads_further_back_for_the_model(self):
        events = [{"type": "turn_context", "payload": {"model": "model-a"}}, token_count(249_036, 30_000)]
        write_rollout(self.home, SESSION, events + [{"type": "response_item", "payload": {"text": "x" * 1000}}] * 1500
                      + [token_count(249_036, 31_000)])
        self.assertEqual(self.rollout.observe(self.home, SESSION)["model"], "model-a")


class NudgeTest(unittest.TestCase):
    def test_context_of_keeps_window_and_point(self):
        metrics = {"usage": {"input_tokens": 5, "cache_read_input_tokens": 100_000}, "num_turns": 1,
                   "context_window": 1_000_000, "compact_at_tokens": 200_000}
        self.assertEqual(chat_idle.context_of(metrics),
                         {"tokens": 100_005, "cost": None, "window": 1_000_000, "compact_at": 200_000})
        codex = {"usage": {"input_tokens": 900_000}, "num_turns": None, "context_tokens": 61_000,
                 "context_window": 475_000}
        self.assertEqual(chat_idle.context_of(codex), {"tokens": 61_000, "cost": None, "window": 475_000},
                         "the last call's input from the rollout")

    def test_fires_only_past_the_point_plus_a_quarter(self):
        ctx = {"compact_at": 200_000, "window": 1_000_000}
        limit = chat_idle.nudge_tokens(ctx)
        self.assertEqual(limit, 250_000)
        self.assertIsNone(chat_idle.nudge_threshold({"ctx": dict(ctx, tokens=249_999)}, limit))
        self.assertEqual(chat_idle.nudge_threshold({"ctx": dict(ctx, tokens=250_000)}, limit), 250_000)
        self.assertEqual(chat_idle.nudge_tokens({"compact_at": 30_037}), 37_547, "small windows too")
        self.assertEqual(chat_idle.nudge_tokens({"window": 258_400}), 215_333, "no point reported: default setting")
        self.assertEqual(chat_idle.nudge_tokens({}), 160_000, "unknown window: 128K + 25%")
        self.assertEqual(chat_idle.nudge_tokens(None), 160_000)

    def test_old_setting_is_ignored(self):
        with mock.patch.object(chat_idle.host_config, "load",
                               return_value={"settings": {"chat_context_nudge_tokens": "0"}}):
            self.assertEqual(chat_idle.nudge_tokens({"compact_at": 100_000}), 125_000)


def chat_env():
    """A chat turn's environment for the real provider.sh, offline (AWS_REGION empty: the setting's default)."""
    return {"RA_CONV_ID": "c0ffee01", "RA_ORDERED_ROUTE": "1", "AWS_REGION": ""}


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class CodexChatTest(GatewayChatHarness):
    PROVIDER_DIR = CODEX
    ACCOUNT_DIR = ".codex"

    def setUp(self):
        super().setUp()
        self.events([{"type": "thread.started", "thread_id": SESSION},
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
                     {"type": "turn.completed", "usage": {"input_tokens": 900_000, "output_tokens": 2}}])

    def windows(self):
        path = self.tmp / ".local/state/remote-agent/context-windows.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def test_chat_turn_compacts_and_observes_the_window(self):
        out = self.chat(RA_MODEL="gpt-6.2-sol", **chat_env())
        self.assertIn("model_auto_compact_token_limit=128000", self.args(), "window unknown yet")
        self.assertEqual(out["metrics"]["compact_at_tokens"], 128_000)
        self.assertNotIn("context_window", out["metrics"], "no rollout")
        write_rollout(self.tmp / ".codex", SESSION, [token_count(475_000, 61_000)])
        out = self.chat(session=SESSION, RA_MODEL="gpt-6.2-sol", **chat_env())
        self.assertEqual((out["metrics"]["context_window"], out["metrics"]["context_tokens"]), (475_000, 61_000))
        self.assertEqual(self.windows()["codex/main/gpt-6.2-sol"]["window"], 475_000)
        self.chat(session=SESSION, RA_MODEL="gpt-6.2-sol", **chat_env())
        args = self.args()
        self.assertIn("model_auto_compact_token_limit=200000", args)
        self.assertLess(args.index("model_auto_compact_token_limit=200000"), args.index("resume"))
        self.chat(RA_MODEL="gpt-6-luna", **chat_env())
        self.assertIn("model_auto_compact_token_limit=128000", self.args(), "another profile: its own window")

    def test_other_turns_keep_the_cli_default(self):
        write_rollout(self.tmp / ".codex", SESSION, [token_count(475_000, 61_000)])
        for extra in ({"RA_TASK_KIND": "task"}, {"RA_CONV_ID": ""}, {"RA_READONLY": "1"}, {"RA_ORDERED_ROUTE": ""}):
            with self.subTest(extra=extra):
                out = self.chat(session=SESSION, **{**chat_env(), **extra})
                self.assertFalse([a for a in self.args() if "auto_compact" in a])
                self.assertNotIn("compact_at_tokens", out["metrics"])
                self.assertNotIn("context_window", out["metrics"])
        self.assertEqual(self.windows(), {})

    def test_every_turn_takes_an_unnamed_model_from_the_rollout(self):
        write_rollout(self.tmp / ".codex", SESSION, [{"type": "turn_context", "payload": {"model": "model-b"}},
                                                     token_count(475_000, 61_000)])
        for extra in ({"RA_TASK_KIND": "task"}, {}):
            with self.subTest(extra=extra):
                out = self.chat(session=SESSION, **{**chat_env(), **extra})
                self.assertEqual(out["metrics"]["model"], "model-b")
        out = self.chat(session=SESSION, RA_MODEL="model-c", **{**chat_env(), "RA_TASK_KIND": "task"})
        self.assertEqual(out["metrics"]["model"], "model-c", "a configured model stays")

    def test_cost_usage_is_the_turns_own_tokens(self):
        out = self.chat(**chat_env())
        self.assertEqual(out["metrics"]["cost_usage"], out["metrics"]["usage"], "a new session: usage is the turn's")
        out = self.chat(session=SESSION, **chat_env())
        self.assertIsNone(out["metrics"]["cost_usage"], "resumed, no rollout: the thread total isn't priced")
        write_rollout(self.tmp / ".codex", SESSION, [
            {"type": "turn_context", "payload": {"turn_id": "u1", "model": "model-b"}},
            {"type": "token_usage_record", "payload": {"turn_id": "u1", "turn_token_usage": {
                "input_tokens": 5000, "cached_input_tokens": 4000, "output_tokens": 2}}}])
        out = self.chat(session=SESSION, **chat_env())
        self.assertEqual(out["metrics"]["cost_usage"], {"input_tokens": 5000, "output_tokens": 2,
                                                         "cache_read_input_tokens": 4000,
                                                         "cache_creation_input_tokens": None})
        self.assertEqual(out["metrics"]["usage"]["input_tokens"], 900_000, "usage stays as the CLI said")

    def test_failed_resume_does_not_read_a_previous_turns_window(self):
        write_rollout(self.tmp / ".codex", SESSION, [token_count(475_000, 61_000)])
        self.events([{"type": "turn.failed", "error": {"message": "session could not start"}}])
        out = self.chat(session=SESSION, FAKE_CODEX_RC="1", **chat_env())
        self.assertNotIn("context_window", out["metrics"])
        self.assertEqual(self.windows(), {})

    def test_host_model_change_with_no_profile_override(self):
        path = self.tmp / ".local/state/remote-agent/context-windows.json"
        write_rollout(self.tmp / ".codex", SESSION, [token_count(475_000, 61_000)])
        with mock.patch.dict(os.environ):
            os.environ.pop("RA_MODEL", None)
            for model, window, point in (("gpt-6.2-sol", 475_000, 200_000), ("other-model", None, 128_000)):
                settings = {"codex_model": model}
                cfg = {"settings": settings}
                dest = caps.Destination("p1", "codex", "main", None)
                if window is None:
                    # The first turn on the new model has no usage to record.
                    write_rollout(self.tmp / ".codex", SESSION, [])
                self.chat(settings=settings, prelude=STDLIB_PYTHON, **chat_env())
                self.assertEqual(self.args()[self.args().index("-m") + 1], model)
                if window is not None:
                    self.chat(settings=settings, prelude=STDLIB_PYTHON, **chat_env())
                self.assertIn(f"model_auto_compact_token_limit={point}", self.args())
                report = caps.chat_report(caps.describe(dest, cfg), setting=200_000, path=path, cfg=cfg)
                self.assertEqual(report.model_context_limit_tokens.value, window)
                self.assertEqual(report.settings.compaction_threshold_tokens.effective.value, point)
        self.assertEqual(set(self.windows()), {"codex/main/gpt-6.2-sol"})
        write_rollout(self.tmp / ".codex", SESSION, [token_count(150_000, 61_000)])
        self.chat(settings=settings, RA_MODEL="", prelude=STDLIB_PYTHON, **chat_env())
        report = caps.chat_report(caps.describe(dest, cfg), setting=200_000, path=path, cfg=cfg)
        self.assertEqual(report.model_context_limit_tokens.value, 150_000)
        self.assertEqual(report.settings.compaction_threshold_tokens.effective.value, 100_000)


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class LocalChatCompactionTest(GatewayChatHarness):
    def test_chat_turn_uses_the_setting_capped_at_two_thirds(self):
        out = self.chat(**chat_env())
        args = self.args()
        self.assertIn("model_context_window=45056", args)
        self.assertIn("model_auto_compact_token_limit=30037", args)
        self.assertEqual(out["metrics"]["compact_at_tokens"], 30_037)
        self.assertEqual(chat_idle.context_of(out["metrics"])["window"], 45_056)
        self.chat(settings={"local_model_alias": "luna"}, **chat_env())
        self.assertIn("model_auto_compact_token_limit=128000", self.args(), "no window: at most 128K")
        self.assertFalse([a for a in self.args() if "context_window" in a])

    def test_configured_window_wins_over_rollout_and_keeps_input_size(self):
        self.events([{"type": "thread.started", "thread_id": SESSION},
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
                     {"type": "turn.completed", "usage": {"input_tokens": 900_000, "output_tokens": 2}}])
        write_rollout(self.tmp / self.ACCOUNT_DIR, SESSION, [token_count(475_000, 41_000)])
        out = self.chat(**chat_env())
        self.assertEqual(chat_idle.context_of(out["metrics"]),
                         {"tokens": 41_000, "cost": None, "window": 45_056, "compact_at": 30_037})
        path = self.tmp / ".local/state/remote-agent/context-windows.json"
        self.assertEqual(caps.observed_window("local", None, "local-qwen", path), 45_056)


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class ClaudeChatTest(unittest.TestCase):
    """provider_chat of the real Claude adapter with a fake claude that reports a window."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "claude").write_text(
            "#!/bin/bash\ncat >/dev/null\n"
            'printf "%s\\n" "${CLAUDE_AUTOCOMPACT_PCT_OVERRIDE:-unset}" >"$HOME/pct"\n'
            'cat "$HOME/result"\n')
        (self.bin / "claude").chmod(0o755)

    def result(self, model, window, ambiguous=False):
        usage = {model: {"costUSD": 0.5, "contextWindow": window, "outputTokens": 3},
                 "helper-model": {"costUSD": 1, "contextWindow": 400_000, "outputTokens": 100}}
        events = [{"type": "assistant", "parent_tool_use_id": None, "message": {"model": model}},
                  {"type": "assistant", "parent_tool_use_id": None if ambiguous else "toolu_1",
                   "message": {"model": "helper-model"}}, {
            "type": "result", "is_error": False, "result": "hi", "session_id": "s1", "num_turns": 2,
            "duration_ms": 10, "total_cost_usd": 1.5, "modelUsage": usage,
            "usage": {"input_tokens": 5, "cache_read_input_tokens": 90_000, "output_tokens": 3}}]
        (self.tmp / "result").write_text("".join(json.dumps(e) + "\n" for e in events))

    def chat(self, model, **env):
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"provider": "claude", "settings": {}}))
        base = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "RA_"))}
        script = f". '{ROOT}/host/lib/common.sh'; . '{CLAUDE}/provider.sh'; provider_chat ''"
        p = subprocess.run(["bash", "-c", "set -euo pipefail; " + script], input="hello", capture_output=True,
                           text=True, timeout=60, env=dict(
                               base, PATH=f"{self.bin}:{base.get('PATH', '/usr/bin:/bin')}", RA_CONFIG=str(cfg),
                               RA_WORKDIR=str(self.tmp), RA_ACCOUNT_DIR=str(self.tmp / ".claude"), RA_MODEL=model, HOME=str(self.tmp),
                               **chat_env(), **env))
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1]), (self.tmp / "pct").read_text().strip()

    def test_window_from_the_result_then_percent_per_profile(self):
        self.result("model-a", 1_000_000)
        out, pct = self.chat("model-a")
        self.assertEqual(pct, "unset", "no window observed yet: the CLI's default")
        self.assertEqual(out["metrics"]["model"], "model-a")
        self.assertEqual(out["metrics"]["context_window"], 1_000_000, "the main model's, not the helper's")
        self.assertEqual(out["metrics"]["compact_at_tokens"], 128_000)
        self.assertEqual(chat_idle.context_of(out["metrics"])["window"], 1_000_000)
        out, pct = self.chat("model-a")
        self.assertEqual((pct, out["metrics"]["compact_at_tokens"]), ("20", 200_000))
        self.result("model-b", 200_000)
        self.chat("model-b")
        out, pct = self.chat("model-b")
        self.assertEqual((pct, out["metrics"]["compact_at_tokens"]), ("67", 133_333))
        _, pct = self.chat("model-a", RA_TASK_KIND="task")
        self.assertEqual(pct, "unset", "chat turns only")

    def test_ambiguous_main_model_leaves_the_window_unknown(self):
        self.result("model-a", 1_000_000, ambiguous=True)
        out, _ = self.chat("model-a")
        self.assertIsNone(out["metrics"]["context_window"])
        self.assertFalse((self.tmp / ".local/state/remote-agent/context-windows.json").exists())

    def test_no_model_usage_keeps_the_line(self):
        (self.tmp / "result").write_text(json.dumps({"type": "result", "is_error": False, "result": "hi",
                                                     "session_id": "s1"}))
        out, pct = self.chat("")
        self.assertEqual(out["text"], "hi")
        self.assertIsNone(out["metrics"]["context_window"])
        self.assertEqual(pct, "unset")


if __name__ == "__main__":
    unittest.main()
