"""Offline tests for the deepseek provider (host/providers/deepseek, docs/architecture/deepseek-provider.md): the
local provider under another name with DeepSeek aliases. Its declarations (account dir, gateway provider, full
prompt, MCP servers, skills), the alias setting (default, override, refusals), features per alias, and the
fallback when the alias's key isn't set or the gateway fails.

Nothing talks to DeepSeek, the real gateway, AWS or Telegram: fake codex and gateway from test_local_provider.
"""

import datetime
from concurrent.futures import ThreadPoolExecutor
import json
import os
import pathlib
import subprocess
import tempfile
import time
import types
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

import support
from support import ROOT, notice_sender

support.stub_boto3()
import accounts  # noqa: E402
import agent_memory  # noqa: E402
import prompt_profile  # noqa: E402
import skills  # noqa: E402
import usage_limits  # noqa: E402
from chat import chat_reply  # noqa: E402
from chat import turn_core as tb  # noqa: E402
from cli_guard import names as guarded_names  # noqa: E402
from mcp_host import mcp_registry, mcp_sync  # noqa: E402
from test_local_provider import EVENTS_OK, HAVE_SHELL, GatewayChatHarness, GatewayStartWaitCases  # noqa: E402

DEEPSEEK = ROOT / "host/providers/deepseek"
READY = {"local-qwen": None, "luna": None, "deepseek-flash": None, "deepseek-pro": None}
WINDOWS = {"local-qwen": 45056, "deepseek-flash": 262144, "deepseek-pro": 262144}


class DeclarationsTest(unittest.TestCase):
    def test_own_account_dir(self):
        s = accounts.spec("deepseek")
        self.assertEqual((s["env"], s["dir"], s["credentials"]), ("CODEX_HOME", ".codex-deepseek", None))
        home = pathlib.Path("/h")
        dirs = {accounts.config_dir(p, "main", home) for p in ("codex", "local", "deepseek")}
        self.assertEqual(len(dirs), 3, "never shares a CODEX_HOME with codex or local")

    def test_chat_agent_on_the_gateway_not_the_default(self):
        self.assertIn("deepseek", tb.chat_agents())
        self.assertEqual(tb.host_config.default_agent({}), "claude")
        text = (DEEPSEEK / "provider.sh").read_text()
        self.assertIn("\nUSES_MODEL_GATEWAY=1\n", text)  # agentctl gateway_providers greps this line

    def test_full_prompt_and_shared_memory(self):
        self.assertEqual(prompt_profile.profile("deepseek", {}), "full")
        self.assertEqual(prompt_profile.profile("deepseek", {"deepseek_prompt_profile": "lean"}), "lean")
        self.assertEqual(prompt_profile.profile("local", {}), "lean", "local keeps its lean default")
        self.assertFalse(agent_memory.native_memory("deepseek"))
        self.assertIn("MEMORY.md", agent_memory.memory_section("deepseek"))

    def test_skills_and_cli_guard(self):
        self.assertEqual(skills.skills_subdir("deepseek"), "skills")
        self.assertIn("codex", guarded_names())
        self.assertNotIn("deepseek", guarded_names(), "its CLI is codex")

    def test_every_mcp_server_meant_for_local_is_meant_for_deepseek(self):
        for server in mcp_registry.load(ROOT / "host"):
            if "local" in server["providers"]:
                self.assertIn("deepseek", server["providers"], server["name"])

    def test_mcp_sync_registers_all_by_default(self):
        mod = mcp_sync.load_provider("deepseek")
        self.assertEqual(mod.PROVIDER, "deepseek")
        self.assertIsNone(mod.chosen({}, "full"))
        self.assertEqual(mod.chosen({"deepseek_mcp_servers": "browser"}, "full"), {"browser"})
        self.assertEqual(mcp_sync.load_provider("local").PROVIDER, "local")
        store = {"text": ""}
        ctx = types.SimpleNamespace(account="main", account_dir=pathlib.Path("/x"), log=lambda m: None,
                                    read_text=lambda p: store["text"], write_text=lambda p, t: store.update(text=t))
        servers = [{"name": n, "url": f"http://127.0.0.1:{39100 + i}/mcp", "allow": ["t"], "deny": [],
                    "startup_timeout_sec": None, "headers": {}} for i, n in enumerate(("browser", "nitan", "seats-aero"))]
        # local_mcp_servers doesn't apply to deepseek: its own setting (unset) and the full profile.
        mod.sync(ctx, servers, {}, {"local_mcp_servers": "none"})
        import tomllib
        self.assertEqual(sorted(tomllib.loads(store["text"])["mcp_servers"]), ["browser", "nitan", "seats-aero"])

    def test_tool_events_name_the_provider(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("codex_tool_trace", ROOT / "host/providers/codex/tool_trace.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertIn("deepseek", mod.PROVIDERS)


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class DeepSeekChatTest(GatewayChatHarness):
    PROVIDER_DIR = DEEPSEEK
    ACCOUNT_DIR = ".codex-deepseek"

    def setUp(self):
        super().setUp()
        self.client(READY, windows=WINDOWS, text_only=("deepseek-pro",))
        self.gpu.write_text("#!/bin/sh\n")  # ra-gpu installed: deepseek still never wakes the box
        self.gpu.chmod(0o755)

    def run_fn(self, fn, settings=None, **env):
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"settings": settings or {}}))
        script = f". '{ROOT}/host/lib/common.sh'; . '{DEEPSEEK}/provider.sh'; {fn}"
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=dict(
            os.environ, HOME=str(self.tmp), PATH=f"{self.bin}:{os.environ.get('PATH', '')}", RA_CONFIG=str(cfg),
            RA_ACCOUNT_DIR=str(self.tmp / self.ACCOUNT_DIR), RA_GATEWAY_CLIENT_FILE=str(self.tmp / "client.json"),
            RA_GPU_TOOL=str(self.gpu), **env))

    def test_default_alias_is_flash_with_its_window(self):
        out = self.chat()
        self.assertEqual((out["text"], out["error"]), ("hi from qwen", None))
        args = self.args()
        self.assertEqual(args[args.index("-m") + 1], "deepseek-flash")
        self.assertIn('model_provider="ra-gateway"', args)
        self.assertIn("model_context_window=262144", args)
        self.assertIn("model_auto_compact_token_limit=174762", args)
        env = (self.tmp / "env").read_text().splitlines()
        self.assertIn(f"CODEX_HOME={self.tmp / '.codex-deepseek'}", env)
        self.assertFalse((self.tmp / "sudo").exists(), "a hosted alias: no GPU wake")
        self.assertFalse((self.tmp / ".codex-local").exists())

    def test_settings_under_its_own_name(self):
        self.chat(settings={"deepseek_model_alias": "deepseek-pro", "deepseek_chat_sandbox": "read-only",
                            "local_model_alias": "luna"})
        args = self.args()
        self.assertEqual(args[args.index("-m") + 1], "deepseek-pro")
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")

    def test_only_deepseek_aliases(self):
        for alias in ("local-qwen", "luna", "bad alias;x"):
            (self.tmp / "args").unlink(missing_ok=True)
            out = self.chat(settings={"deepseek_model_alias": alias})
            self.assertEqual(out["unavailable"], "agent_settings.deepseek_model_alias isn't a valid alias", alias)
            self.assertTrue(out["error"].startswith("deepseek isn't available: "), out)
            self.assertFalse((self.tmp / "args").exists(), "codex never ran")
        p = self.run_fn("provider_status", {"deepseek_model_alias": "luna"})
        self.assertEqual(p.returncode, 1)
        self.assertIn("one of: deepseek-flash deepseek-pro", p.stdout)

    def test_missing_key_falls_back(self):
        why = "its key isn't set (make gateway-secret NAME=deepseek_api_key)"
        self.client(dict(READY, **{"deepseek-flash": why}), windows=WINDOWS, text_only=("deepseek-pro",))
        out = self.chat()
        self.assertEqual(out["unavailable"], f"deepseek-flash isn't set up: {why}")
        self.assertEqual(out["error"], f"deepseek isn't available: deepseek-flash isn't set up: {why}")
        self.assertFalse((self.tmp / "args").exists(), "codex never ran")
        limit = chat_reply.parse_reply("deepseek", 0, json.dumps(out), "")[2]
        self.assertEqual(limit["unavailable"], out["unavailable"])  # the bridge falls back with this line
        self.assertIn("not set up", self.run_fn("provider_status").stdout)

    def test_gateway_off_or_failing_falls_back(self):
        (self.tmp / "client.json").unlink()
        self.assertTrue(self.chat()["unavailable"].startswith("the model gateway is off"))
        self.client(READY, windows=WINDOWS)
        self.events([{"type": "thread.started", "thread_id": "t1"},
                     {"type": "turn.failed", "error": {"message": "unexpected status 502 Bad Gateway"}}])
        out = self.chat(FAKE_CODEX_RC="1")
        self.assertEqual(out["unavailable"], "the model backend failed (server error)")
        self.assertFalse((self.tmp / "sudo").exists(), "no ra-gpu status for a hosted alias")
        self.events(EVENTS_OK)

    def test_features_per_alias(self):
        def features(alias=None):
            p = self.run_fn("provider_features", {"deepseek_model_alias": alias} if alias else {})
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout.split()
        self.assertEqual(features(), ["images", "documents"])  # flash reads images
        self.assertEqual(features("deepseek-pro"), ["documents"])  # pro is text-only
        self.assertNotIn("local-model", features("deepseek-flash"))

    def test_chat_model_overrides_the_setting(self):
        # /new deepseek pro|flash: the bridge's RA_MODEL wins over deepseek_model_alias, for that turn only.
        self.chat(RA_MODEL="deepseek-pro")
        args = self.args()
        self.assertEqual(args[args.index("-m") + 1], "deepseek-pro")
        self.assertIn("model_context_window=262144", args)
        self.chat(settings={"deepseek_model_alias": "deepseek-pro"}, RA_MODEL="deepseek-flash")
        args = self.args()
        self.assertEqual(args[args.index("-m") + 1], "deepseek-flash")
        self.chat(settings={"deepseek_model_alias": "deepseek-pro"}, RA_MODEL="")
        args = self.args()
        self.assertEqual(args[args.index("-m") + 1], "deepseek-pro", "empty: the setting")

    def test_chat_model_must_be_a_deepseek_alias(self):
        for alias in ("local-qwen", "luna", "bad alias;x"):
            (self.tmp / "args").unlink(missing_ok=True)
            out = self.chat(RA_MODEL=alias)
            self.assertEqual(out["unavailable"], "this chat's model isn't a valid alias", alias)
            self.assertFalse((self.tmp / "args").exists(), "codex never ran")

    def test_concurrent_aliases_and_context_options_share_only_the_gateway_config(self):
        self.client(READY, windows={"deepseek-flash": 8192, "deepseek-pro": 16384})
        self.fake("codex", '''alias=
for ((i=1; i<=$#; i++)); do
  if [ "${!i}" = -m ]; then j=$((i+1)); alias=${!j}; break; fi
done
case "$alias" in deepseek-pro|deepseek-flash) ;; *) exit 2 ;; esac
printf '%s\n' "$@" >"$HOME/$alias.args"
cat >/dev/null
touch "$HOME/$alias.started"
for i in {1..200}; do
  if [ -e "$HOME/deepseek-flash.started" ] && [ -e "$HOME/deepseek-pro.started" ]; then
    cat "$HOME/events"
    exit 0
  fi
  sleep .05
done
exit 3
''')
        # The first fake CLI waits for the second while both share the same Codex home.
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.chat, RA_MODEL="deepseek-pro")
            for _ in range(100):
                if (self.tmp / "deepseek-pro.started").exists() or first.done():
                    break
                time.sleep(.05)
            second = pool.submit(self.chat, RA_MODEL="deepseek-flash")
            self.assertIsNone(first.result()["error"])
            self.assertIsNone(second.result()["error"])
        for alias, window, other in (("deepseek-pro", 16384, 8192), ("deepseek-flash", 8192, 16384)):
            args = (self.tmp / f"{alias}.args").read_text().splitlines()
            self.assertEqual(args[args.index("-m") + 1], alias)
            self.assertIn(f"model_context_window={window}", args)
            self.assertNotIn(f"model_context_window={other}", args)
        text = (self.tmp / self.ACCOUNT_DIR / "config.toml").read_text()
        for value in ("deepseek-flash", "deepseek-pro", "model_context_window", "client-key-1"):
            self.assertNotIn(value, text)

    def test_saved_profiles_launch_concurrently_through_deepseek_provider(self):
        from test_profile_execution_contract import HAS_PREDECESSORS

        if not HAS_PREDECESSORS:
            self.skipTest("requires ordered routing, capabilities and execution settings")
        import job_routes
        import named_profiles
        from ra_common import agent_profiles, destinations
        from tracing import tracing

        pro = destinations.install_builtins()[destinations.Ref("deepseek-pro")]
        long = agent_profiles.new_profile("Long", pro, {"turn_timeout_seconds": 90}, {})
        standard = agent_profiles.new_profile("Standard", pro, {"turn_timeout_seconds": 60}, {long.id: long})
        catalog = {p.id: p for p in (long, standard)}
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"settings": {"tool_trace": "off"}}))
        self.fake("codex", r'''printf '%s\n' "$@" >"$HOME/args-$RA_ATTEMPT_ID"
cat >/dev/null
for i in {1..200}; do
  args=("$HOME"/args-t_*)
  if [ "${#args[@]}" -eq 2 ]; then cat "$HOME/events"; exit 0; fi
  sleep .05
done
exit 3
''')
        env = {
            "HOME": str(self.tmp), "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "RA_CONFIG": str(cfg), "RA_WORKDIR": str(self.work), "RA_GATEWAY_CLIENT_FILE": str(self.tmp / "client.json"),
            "RA_GPU_TOOL": str(self.gpu), "RA_TRACES": str(self.tmp / "traces"),
        }
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(job_routes, "load", return_value={"rules": {}, "chain": [long.id, standard.id]}), \
                mock.patch.object(named_profiles, "load", return_value=catalog), \
                mock.patch.object(accounts, "logged_in", return_value=True), \
                mock.patch.object(tb.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(tb, "with_now", side_effect=lambda text, *_: text), \
                mock.patch.object(tb, "instructions", return_value=""), \
                mock.patch.object(tb.turn_record, "kill_strays"), ThreadPoolExecutor(max_workers=2) as pool:
            def run(profile):
                msg = {"chat_id": 42, "user_id": "42", "text": "test", "trace_id": tracing.new_trace_id()}
                tb.run_task(notice_sender(support.FakeTelegram()), ["deepseek"], msg,
                            {"id": "t1234", "agent": profile.id, "account_source": "inherited"})

            list(pool.map(run, catalog.values()))

        events = [json.loads(line) for file in (self.tmp / "traces/turns").glob("*.jsonl")
                  for line in file.read_text().splitlines()]
        turns = {e["destination_id"]: e for e in events if e.get("type") == "turn"}
        for profile, timeout in ((long, 90), (standard, 60)):
            turn = turns[profile.id]
            self.assertEqual(turn["outcome"], "ok")
            self.assertEqual(turn["execution"]["effective"]["bridge_timeout_seconds"], timeout)
            args = (self.tmp / f"args-{turn['attempt_id']}").read_text().splitlines()
            self.assertEqual(args[args.index("-m") + 1], "deepseek-pro")
            self.assertIn(f"model_context_window={WINDOWS['deepseek-pro']}", args)
        self.assertEqual(len(list(self.tmp.glob("args-t_*"))), 2)
        config = (self.tmp / self.ACCOUNT_DIR / "config.toml").read_text()
        for local_value in ("client-key-1", "deepseek-pro", "model_context_window", long.id, standard.id):
            self.assertNotIn(local_value, config)

    def test_features_per_chat_model(self):
        def features(**env):
            p = self.run_fn("provider_features", **env)
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout.split()
        self.assertEqual(features(RA_MODEL="deepseek-pro"), ["documents"])
        self.assertEqual(features(RA_MODEL="deepseek-flash"), ["images", "documents"])
        p = self.run_fn("provider_features", {"deepseek_model_alias": "deepseek-pro"}, RA_MODEL="deepseek-flash")
        self.assertEqual(p.stdout.split(), ["images", "documents"])

    def test_status(self):
        p = self.run_fn("provider_status")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "deepseek (deepseek-flash): ready (no login needed)"))
        self.assertIn("deepseek needs no login", self.run_fn("provider_login").stdout)


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class DeepSeekGatewayStartWaitTest(GatewayStartWaitCases, GatewayChatHarness):
    """The same wait for a starting gateway as local's (one shared path: local_gateway_wait)."""
    PROVIDER_DIR = DEEPSEEK
    ACCOUNT_DIR = ".codex-deepseek"

    def setUp(self):
        super().setUp()
        self.client(READY, windows=WINDOWS, text_only=("deepseek-pro",))

    def agent(self):
        return "deepseek"


class LocalUnchangedTest(unittest.TestCase):
    """The parameters default to the local provider's own names."""

    @unittest.skipUnless(HAVE_SHELL, "needs bash and jq")
    def test_local_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = pathlib.Path(d) / "config.json"
            cfg.write_text(json.dumps({"settings": {"deepseek_model_alias": "deepseek-pro"}}))
            script = (f". '{ROOT}/host/lib/common.sh'; . '{ROOT}/host/providers/local/provider.sh'; "
                      'echo "$LOCAL_AGENT"; local_alias')
            p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                               env=dict(os.environ, HOME=d, RA_CONFIG=str(cfg)))
            self.assertEqual(p.stdout.split(), ["local", "local-qwen"])
            # Only a declared conversation or profile alias can override the local default.
            for alias, expected in (("luna", ["local", "luna"]), ("unknown", ["local"])):
                p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                                   env=dict(os.environ, HOME=d, RA_CONFIG=str(cfg), RA_MODEL=alias))
                self.assertEqual(p.stdout.split(), expected)


if __name__ == "__main__":
    unittest.main()


class MonthlySpendTest(unittest.TestCase):
    """/usage: DeepSeek's month-to-date spend from the gateway's model_call events (providers/deepseek/usage.py)."""

    TZ = ZoneInfo("America/Los_Angeles")
    # Mon 2026-12-07 10:00 PST
    NOW = datetime.datetime(2026, 12, 7, 18, 0, tzinfo=datetime.timezone.utc).timestamp()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.models = pathlib.Path(self.tmp.name) / "models"
        self.models.mkdir()
        self.mod = usage_limits.load_provider("deepseek")
        patcher = mock.patch.dict(os.environ, {"RA_TRACES": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def write(self, day, *events):
        with (self.models / f"{day}.jsonl").open("a") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")

    @staticmethod
    def call(ts, alias="deepseek-flash", tokens_in=1_000_000, tokens_out=0, hits="absent", outcome="ok"):
        usage = {"input_tokens": tokens_in, "output_tokens": tokens_out}
        if hits != "absent":
            usage["cache_hit_tokens"] = hits
        return {"v": 1, "ts": ts, "type": "model_call", "writer": "gateway", "alias": alias, "backend": "deepseek",
                "outcome": outcome, "usage": usage, "cost_usd": None}

    def lines(self, tz=TZ):
        result = usage_limits.query("deepseek", self.mod, pathlib.Path("/nonexistent"), self.NOW, None, tz)
        self.assertNotIn("error", result)
        return result["lines"]

    def test_local_month_cutoff(self):
        # 23:59 PST on Nov 30 is Dec 1 07:59 UTC: last month for the owner, so not counted.
        self.write("2026-11-30", self.call("2026-11-30T23:59:00.000-08:00", tokens_in=9_000_000))
        self.write("2026-12-01", self.call("2026-12-01T00:00:00.000-08:00"))  # Tue 08:00 UTC: peak
        lines = self.lines()
        self.assertEqual(lines[:2], ["Spend this month: $0.30 (gateway estimate)", "Since: Dec 1 00:00 PST"])
        self.assertIn("deepseek-flash: $0.30 · 1 call", lines)
        # In UTC the month starts 8 hours later: the Nov 30 call is December there.
        utc = self.lines(datetime.timezone.utc)
        self.assertEqual(utc[0], "Spend this month: $3.00 (gateway estimate)")

    def test_both_aliases_cache_hits_and_off_peak(self):
        self.write("2026-12-02",
                   # Wed 08:00 UTC, peak; 600k hits, 400k misses, 100k output
                   self.call("2026-12-02T00:00:00.000-08:00", tokens_out=100_000, hits=600_000),
                   # Sat 20:00 UTC, off-peak: half
                   self.call("2026-12-05T12:00:00.000-08:00", alias="deepseek-pro", tokens_out=1_000_000, hits=0))
        lines = self.lines()
        flash = 0.6 * 0.006 + 0.4 * 0.30 + 0.1 * 1.20
        pro = (1.32 + 3.96) / 2
        self.assertEqual(lines[0], f"Spend this month: ${flash + pro:,.2f} (gateway estimate)")
        self.assertIn(f"deepseek-flash: ${flash:,.2f} · 1 call", lines)
        self.assertIn(f"deepseek-pro: ${pro:,.2f} · 1 call", lines)
        self.assertFalse([line for line in lines if line.startswith(("Upper bound", "Not counted"))])

    def test_legacy_events_are_an_upper_bound(self):
        self.write("2026-12-03", self.call("2026-12-03T00:00:00.000-08:00"),             # no cache field: legacy
                   self.call("2026-12-03T00:01:00.000-08:00", hits=None),                # backend didn't say
                   self.call("2026-12-03T00:02:00.000-08:00", hits=1_000_000))
        lines = self.lines()
        self.assertIn("Upper bound: $0.60 of it, 2 calls without cache data", lines)
        self.assertIn("deepseek-flash: $0.61 · 3 calls", lines)

    def test_missing_data_is_not_zero(self):
        self.write("2026-12-04",
                   self.call("2026-12-04T00:00:00.000-08:00", tokens_in=None),            # billed, no tokens
                   self.call("2026-12-04T00:01:00.000-08:00", tokens_in=None, outcome="refused"),  # free
                   self.call("2026-12-04T00:02:00.000-08:00", alias="luna"))               # not DeepSeek
        lines = self.lines()
        self.assertEqual(lines[0], "Spend this month: $0.00 (gateway estimate)")
        self.assertIn("Not counted: 1 call without token counts", lines)
        self.assertNotIn("No DeepSeek calls this month.", lines)
        (self.models / "2026-12-04.jsonl").unlink()
        self.assertIn("No DeepSeek calls this month.", self.lines())
        self.models.rmdir()
        self.assertEqual(self.lines()[0], "Spend this month: unavailable (gateway traces not readable)")

    def test_unreadable_file_is_flagged(self):
        self.write("2026-12-05", self.call("2026-12-05T00:00:00.000-08:00"))
        with mock.patch.object(pathlib.Path, "read_text", side_effect=PermissionError):
            lines = self.lines()
        self.assertIn("Not counted: 1 unreadable trace file", lines)

    def test_peak_rates_match_the_gateways_cost_per_mtok(self):
        aliases = json.loads((ROOT / "host/gateway/models.json").read_text())["aliases"]
        for alias, (_, miss, out) in self.mod.PEAK_PER_MTOK.items():
            self.assertEqual(aliases[alias]["cost_per_mtok"], [miss, out], alias)
        self.assertEqual(set(self.mod.PEAK_PER_MTOK),
                         {a for a, v in aliases.items() if v["backend"] == "deepseek"})

    def test_report_block(self):
        self.write("2026-12-01", self.call("2026-12-01T00:00:00.000-08:00"))
        with mock.patch.object(tb, "chat_agents", return_value=["deepseek"]):
            text = usage_limits.report(["deepseek"], current="deepseek", tz_name="America/Los_Angeles",
                                       now=self.NOW, fetcher=None)
        self.assertIn("▶ DeepSeek Flash\nEstimated spend this month: $0.30", text)
        self.assertIn("DeepSeek Pro\nEstimated spend this month: $0.00", text)
        self.assertEqual(text.count("$0.30"), 1)
        self.assertNotIn("no usage windows reported", text)
        self.assertNotIn("not applicable", text)

    def test_group_card_lines(self):
        self.write("2026-12-01", self.call("2026-12-01T00:00:00.000-08:00"))
        cache = usage_limits.AccountCache()
        snap = cache.get("deepseek", "main", self.NOW, self.TZ)
        short = usage_limits.account_lines(snap, self.NOW, self.TZ)
        self.assertEqual(short[1:], ["Spend this month: $0.30 (gateway estimate)"])
        full = usage_limits.account_lines(snap, self.NOW, self.TZ, detailed=True)
        self.assertIn("deepseek-flash: $0.30 · 1 call", full)
        self.assertNotIn("No usage windows reported.", full)
