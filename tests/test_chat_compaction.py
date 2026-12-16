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

from support import ROOT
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
        self.assertEqual(caps.observed_window("claude", None, "m-a", self.path), 1_000_000, "personal by default")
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
                         (30_037, 45_056, ["-c", "model_context_window=45056",
                                           "-c", "model_auto_compact_token_limit=30037"]))
        self.assertEqual(caps.chat_launch("deepseek", "main", "deepseek-flash", 262_144, setting=100_000,
                                          path=self.path)[2],
                         ["-c", "model_context_window=262144", "-c", "model_auto_compact_token_limit=100000"])

    def test_main(self):
        out = self.run_main("launch", "claude", "main", "m-a")
        self.assertEqual(out, (0, "128000\n0\n"))
        self.assertEqual(self.run_main("record", "claude", "main", "m-a", "1000000")[0], 0)
        self.assertEqual(self.run_main("launch", "claude", "main", "m-a"),
                         (0, "200000\n1000000\nCLAUDE_AUTOCOMPACT_PCT_OVERRIDE=20\n"))
        self.assertEqual(self.run_main("record", "claude", "main", "m-a", "x")[0], 2)
        self.assertEqual(self.run_main("launch")[0], 2)
        events = [json.loads(line)
                  for f in (pathlib.Path(os.environ["RA_TRACES"]) / "turns").glob("*.jsonl")
                  for line in f.read_text().splitlines() if '"chat.context_window"' in line]
        self.assertEqual([(e["outcome"], e["reason"], e["meta"]) for e in events[-2:]], [
            ("ok", None, {"provider": "claude", "window": 1_000_000}),
            ("refused", "invalid_window", {"provider": "claude"}),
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

    def report(self, provider, account, alias):
        report = caps.describe(caps.Destination("p1", provider, account, alias), {})
        return caps.chat_report(report, setting=200_000, path=self.path)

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
        self.assertEqual(self.rollout.observe(self.home, SESSION), {"context_window": 475_000, "context_tokens": 61_000})

    def test_unknown(self):
        empty = {"context_window": None, "context_tokens": None}
        self.assertEqual(self.rollout.observe(self.home, SESSION), empty)
        self.assertEqual(self.rollout.observe(self.home, "../etc"), empty)
        write_rollout(self.home, SESSION, [{"type": "event_msg", "payload": {"type": "token_count", "info": None}}])
        self.assertEqual(self.rollout.observe(self.home, SESSION), empty)

    def test_long_file_reads_further_back(self):
        events = [token_count(249_036, 30_000)] + [{"type": "response_item", "payload": {"text": "x" * 1000}}] * 1500
        write_rollout(self.home, SESSION, events)
        self.assertEqual(self.rollout.observe(self.home, SESSION)["context_window"], 249_036)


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
    return {"RA_CONV_ID": "c0ffee01", "AWS_REGION": ""}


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
        self.assertEqual(self.windows()["codex/personal/gpt-6.2-sol"]["window"], 475_000)
        self.chat(session=SESSION, RA_MODEL="gpt-6.2-sol", **chat_env())
        args = self.args()
        self.assertIn("model_auto_compact_token_limit=200000", args)
        self.assertLess(args.index("model_auto_compact_token_limit=200000"), args.index("resume"))
        self.chat(RA_MODEL="gpt-6-luna", **chat_env())
        self.assertIn("model_auto_compact_token_limit=128000", self.args(), "another profile: its own window")

    def test_other_turns_keep_the_cli_default(self):
        write_rollout(self.tmp / ".codex", SESSION, [token_count(475_000, 61_000)])
        for extra in ({"RA_TASK_KIND": "task"}, {"RA_CONV_ID": ""}, {"RA_READONLY": "1"}):
            with self.subTest(extra=extra):
                out = self.chat(session=SESSION, **{**chat_env(), **extra})
                self.assertFalse([a for a in self.args() if "auto_compact" in a])
                self.assertNotIn("compact_at_tokens", out["metrics"])
                self.assertNotIn("context_window", out["metrics"])
        self.assertEqual(self.windows(), {})


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class LocalChatCompactionTest(GatewayChatHarness):
    def test_chat_turn_uses_the_setting_capped_at_two_thirds(self):
        out = self.chat(**chat_env())
        args = self.args()
        self.assertIn("model_context_window=45056", args)
        self.assertIn("model_auto_compact_token_limit=30037", args)
        self.assertEqual(out["metrics"]["compact_at_tokens"], 30_037)
        self.chat(settings={"local_model_alias": "luna"}, **chat_env())
        self.assertIn("model_auto_compact_token_limit=128000", self.args(), "no window: at most 128K")
        self.assertFalse([a for a in self.args() if "context_window" in a])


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

    def result(self, model, window):
        usage = {model: {"costUSD": 0.5, "contextWindow": window, "outputTokens": 3},
                 "helper-model": {"costUSD": 0.01, "contextWindow": 200_000, "outputTokens": 1}}
        (self.tmp / "result").write_text(json.dumps({
            "type": "result", "is_error": False, "result": "hi", "session_id": "s1", "num_turns": 2,
            "duration_ms": 10, "total_cost_usd": 0.51, "modelUsage": usage,
            "usage": {"input_tokens": 5, "cache_read_input_tokens": 90_000, "output_tokens": 3}}))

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

    def test_no_model_usage_keeps_the_line(self):
        (self.tmp / "result").write_text(json.dumps({"type": "result", "is_error": False, "result": "hi",
                                                     "session_id": "s1"}))
        out, pct = self.chat("")
        self.assertEqual(out["text"], "hi")
        self.assertIsNone(out["metrics"]["context_window"])
        self.assertEqual(pct, "unset")


if __name__ == "__main__":
    unittest.main()
