"""Offline tests for the deepseek provider (host/providers/deepseek, docs/architecture/deepseek-provider.md): the
local provider under another name with DeepSeek aliases. Its declarations (account dir, gateway provider, full
prompt, MCP servers, skills), the alias setting (default, override, refusals), features per alias, and the
fallback when the alias's key isn't set or the gateway fails.

Nothing talks to DeepSeek, the real gateway, AWS or Telegram: fake codex and gateway from test_local_provider.
"""

import json
import os
import pathlib
import subprocess
import tempfile
import types
import unittest

import support
from support import ROOT

support.stub_boto3()
import accounts  # noqa: E402
import agent_memory  # noqa: E402
import prompt_profile  # noqa: E402
import skills  # noqa: E402
import usage_limits  # noqa: E402
from chat import chat_reply  # noqa: E402
from chat import telegram_bridge as tb  # noqa: E402
from cli_guard import names as guarded_names  # noqa: E402
from mcp_host import mcp_registry, mcp_sync  # noqa: E402
from test_local_provider import EVENTS_OK, HAVE_SHELL, GatewayChatHarness  # noqa: E402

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

    def test_usage_not_applicable(self):
        mod = usage_limits.load_provider("deepseek")
        result = usage_limits.query("deepseek", mod, pathlib.Path("/nonexistent"), 0, None)
        self.assertIn("not_applicable", result)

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
            # local has no CHAT_MODELS: a stray RA_MODEL is refused, never used as its alias.
            p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                               env=dict(os.environ, HOME=d, RA_CONFIG=str(cfg), RA_MODEL="luna"))
            self.assertEqual(p.stdout.split(), ["local"])


if __name__ == "__main__":
    unittest.main()
