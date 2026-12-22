"""Offline tests for the local provider (host/providers/local, docs/architecture/local-provider.md): its Codex
config (the gateway's custom model provider), provider_chat against fake codex/curl/sudo, the "unavailable"
decisions, settings, accounts and memory, /usage, and the bridge's automatic fallback when its model is down.

Nothing talks to a real model, gateway, GPU box, AWS or Telegram.
"""

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import time
import types
import tomllib
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from support import notice_sender
import support
from support import ROOT, FakeTelegram

support.stub_boto3()
import accounts  # noqa: E402
import agent_memory  # noqa: E402
import usage_limits  # noqa: E402
from chat import chat_reply  # noqa: E402
from chat import turn_core as tb  # noqa: E402
from gateway import model_gateway  # noqa: E402
from tracing import tracing  # noqa: E402

HAVE_SHELL = bool(shutil.which("bash") and shutil.which("jq"))
USER = "42"
LOCAL = ROOT / "host/providers/local"


def load_gateway_config():
    import importlib.util
    spec = importlib.util.spec_from_file_location("local_gateway_config", LOCAL / "gateway_config.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gc = load_gateway_config()
BASE = "http://127.0.0.1:39200/v1"


def load_local_mcp():
    spec = importlib.util.spec_from_file_location("local_mcp", LOCAL / "mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class GatewayConfigTest(unittest.TestCase):
    def test_new_file_has_the_responses_provider(self):
        text = gc.render("", BASE)
        p = tomllib.loads(text)["model_providers"]["ra-gateway"]
        self.assertEqual(p["base_url"], BASE)
        self.assertEqual(p["wire_api"], "responses")  # Codex 0.173 refuses "chat"
        self.assertEqual(p["env_key"], "RA_GATEWAY_API_KEY")  # the key never goes into the file
        self.assertEqual(p["env_http_headers"], {"x-ra-trace-id": "RA_TRACE_ID"})
        self.assertNotIn("api_key", text.lower().replace("ra_gateway_api_key", ""))
        self.assertTrue(text.startswith(gc.MARK + "\n"))

    def test_keeps_other_tables_and_is_idempotent(self):
        old = ('model = "x"\n\n# remote-agent MCP server nitan (host/mcp/servers; changes are overwritten)\n'
               '[mcp_servers.nitan]\nurl = "http://127.0.0.1:39101/mcp"\n\n[model_providers.other]\nname = "o"\n')
        once = gc.render(old, BASE)
        self.assertEqual(gc.render(once, BASE), once)
        parsed = tomllib.loads(once)
        self.assertEqual(parsed["model"], "x")
        self.assertEqual(parsed["mcp_servers"]["nitan"]["url"], "http://127.0.0.1:39101/mcp")
        self.assertEqual(parsed["model_providers"]["other"], {"name": "o"})
        self.assertIn("# remote-agent MCP server nitan", once)
        moved = gc.render(once, "http://127.0.0.1:39300/v1")  # a new base URL replaces ours only
        self.assertEqual(tomllib.loads(moved)["model_providers"]["ra-gateway"]["base_url"],
                         "http://127.0.0.1:39300/v1")
        self.assertEqual(moved.count(gc.MARK), 1)

    def test_our_table_in_the_middle_stays_there(self):
        old = gc.render("", BASE) + '\n[mcp_servers.a]\nurl = "u"\n'
        self.assertEqual(gc.render(old, BASE), old)  # no churn with the MCP sync's order
        new = gc.render(old, BASE.replace("39200", "39300"))
        self.assertEqual(tomllib.loads(new)["mcp_servers"]["a"], {"url": "u"})
        self.assertTrue(new.startswith(gc.MARK))
        self.assertTrue(new.rstrip().endswith('url = "u"'))

    def test_own_table_without_its_marker_is_recognised(self):
        # An older MCP sync dropped the marker: the table is still ours (by its name), replaced in place of
        # a second copy; a file that already has two copies (TOML error) is repaired to one.
        ours = gc.render("", BASE).split("\n", 1)[1]  # without the marker line
        old = 'model = "x"\n\n' + ours + '\n[mcp_servers.a]\nurl = "u"\n'
        new = gc.render(old, BASE.replace("39200", "39300"))
        self.assertEqual(new.count("[model_providers.ra-gateway]"), 1)
        parsed = tomllib.loads(new)
        self.assertEqual(parsed["model_providers"]["ra-gateway"]["base_url"], "http://127.0.0.1:39300/v1")
        self.assertEqual((parsed["model"], parsed["mcp_servers"]["a"]), ("x", {"url": "u"}))
        broken = old + "\n" + gc.table(BASE) + "\n"
        with self.assertRaises(tomllib.TOMLDecodeError):
            tomllib.loads(broken)
        fixed = gc.render(broken, BASE)
        self.assertEqual(fixed.count("[model_providers.ra-gateway]"), 1)
        self.assertEqual(tomllib.loads(fixed)["mcp_servers"]["a"], {"url": "u"})

    def test_mcp_sync_and_gateway_config_take_turns(self):
        # Every deploy: agentctl's MCP sync rewrites config.toml, then provider_chat writes the gateway table.
        # Sync -> gateway -> sync (servers changed) -> gateway -> sync: valid TOML with one gateway table.
        mod = load_local_mcp()
        store = {"text": ""}
        ctx = types.SimpleNamespace(account="main", account_dir=pathlib.Path("/x"), log=lambda m: None,
                                    read_text=lambda p: store["text"], write_text=lambda p, t: store.update(text=t))

        def servers(*names, allow=("a",)):
            return [{"name": n, "url": f"http://127.0.0.1:{39100 + i}/mcp", "allow": list(allow), "deny": [],
                     "startup_timeout_sec": None, "headers": {}} for i, n in enumerate(names)]

        everything = {"local_mcp_servers": "all"}
        state = mod.sync(ctx, servers("browser", "nitan"), {}, everything)
        for step, wanted in enumerate((servers("browser", "nitan", allow=("a", "b")), servers("browser"))):
            store["text"] = gc.render(store["text"], BASE)
            state = mod.sync(ctx, wanted, state, everything)
            with self.subTest(step=step):
                parsed = tomllib.loads(store["text"])
                self.assertEqual(store["text"].count("[model_providers.ra-gateway]"), 1)
                self.assertIn(gc.MARK + "\n[model_providers.ra-gateway]", store["text"])
                self.assertEqual(sorted(parsed["mcp_servers"]), sorted(s["name"] for s in wanted))
                self.assertEqual(parsed["model_providers"]["ra-gateway"], gc.provider(BASE))
                self.assertEqual(gc.render(store["text"], BASE), store["text"])  # nothing left to fix

    def test_lean_mcp_set(self):
        mod = load_local_mcp()
        self.assertEqual(mod.chosen({}, "lean"), {"browser"})
        self.assertIsNone(mod.chosen({}, "full"))
        self.assertIsNone(mod.chosen({"local_mcp_servers": "all"}, "lean"))
        self.assertEqual(mod.chosen({"local_mcp_servers": "none"}, "lean"), set())
        self.assertEqual(mod.chosen({"local_mcp_servers": "browser, google-flights"}, "full"),
                         {"browser", "google-flights"})
        store, logs = {"text": ""}, []
        ctx = types.SimpleNamespace(account="main", account_dir=pathlib.Path("/x"), log=logs.append,
                                    read_text=lambda p: store["text"], write_text=lambda p, t: store.update(text=t))
        six = [{"name": n, "url": f"http://127.0.0.1:{39100 + i}/mcp", "allow": ["t"], "deny": [],
                "startup_timeout_sec": None, "headers": {}}
               for i, n in enumerate(("browser", "google-flights", "google-hotels", "laptop-browser", "nitan", "seats-aero"))]
        state = mod.sync(ctx, six, {}, {"local_prompt_profile": "full"})
        self.assertEqual(len(tomllib.loads(store["text"])["mcp_servers"]), 6)
        state = mod.sync(ctx, six, state, {})  # the lean default: the others are removed again
        self.assertEqual(list(tomllib.loads(store["text"])["mcp_servers"]), ["browser"])
        self.assertIn("lean MCP set: browser", logs[-2])

    def test_refusals(self):
        with self.assertRaises(gc.ConfigError):
            gc.render('[model_providers.ra-gateway]\nname = "mine"\n', BASE)  # the owner's own: left alone
        with self.assertRaises(gc.ConfigError):
            gc.render("not = [toml", BASE)
        for bad in ("http://10.0.0.5:8000/v1", "https://127.0.0.1:39200/v1", "http://127.0.0.1:39200",
                    'http://127.0.0.1:1/v1"\nx = "y'):
            with self.assertRaises(gc.ConfigError, msg=bad):
                gc.render("", bad)

    def test_write_goes_through_a_symlink(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "real.toml").write_text('model = "x"\n')
        (tmp / "link.toml").symlink_to(tmp / "real.toml")
        self.assertTrue(gc.write(tmp / "link.toml", BASE))
        self.assertTrue((tmp / "link.toml").is_symlink())
        self.assertIn("ra-gateway", (tmp / "real.toml").read_text())
        self.assertFalse(gc.write(tmp / "link.toml", BASE))  # unchanged: not rewritten
        self.assertEqual(gc.main([str(tmp / "x.toml"), "http://8.8.8.8/v1"]), 1)


class ProviderDeclarationsTest(unittest.TestCase):
    def test_own_account_dir_and_no_login_file(self):
        s = accounts.spec("local")
        self.assertEqual((s["env"], s["dir"], s["credentials"]), ("CODEX_HOME", ".codex-local", None))
        self.assertNotEqual(s["dir"], accounts.spec("codex")["dir"])
        home = pathlib.Path("/h")
        self.assertNotEqual(accounts.config_dir("local", "main", home),
                            accounts.config_dir("codex", "main", home))

    def test_gets_the_shared_memory_section(self):
        self.assertFalse(agent_memory.native_memory("local"))
        self.assertTrue(agent_memory.native_memory("claude"))
        self.assertIn("MEMORY.md", agent_memory.memory_section("local"))
        self.assertIn(agent_memory.memory_section("local"), agent_memory.with_memory("local", "base"))

    def test_chat_agent_but_not_the_default(self):
        self.assertIn("local", tb.chat_agents())
        self.assertEqual(tb.host_config.default_agent({}), "claude")  # local only when picked

    def test_usage_is_not_applicable(self):
        mod = usage_limits.load_provider("local")
        result = usage_limits.query("local", mod, pathlib.Path("/nonexistent"), 0, None)
        lines = usage_limits.block("local", mod.NAME, result, 0, None, "local", ())
        self.assertEqual(lines, ["Local (current chat agent)",
                                 "usage: not applicable (runs on the model gateway, no plan limits)"])

    def test_mcp_registration_is_codex_format(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("local_mcp", LOCAL / "mcp.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertTrue(callable(mod.table))
        self.assertEqual(mod.SHARED, ("config.toml",))

    def test_tool_events_name_the_provider(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("codex_tool_trace", ROOT / "host/providers/codex/tool_trace.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.Tracer(provider="local").provider, "local")
        self.assertEqual(mod.Tracer().provider, "codex")
        self.assertEqual(mod.Tracer(provider="x;y").provider, "codex", "a fixed set: never free text")
        self.assertIn('"${CODEX_TRACE_PROVIDER:-codex}"', (ROOT / "host/providers/codex/provider.sh").read_text())
        self.assertIn("CODEX_TRACE_PROVIDER=$LOCAL_AGENT", (LOCAL / "provider.sh").read_text())
        self.assertIn("\nLOCAL_AGENT=local\n", (LOCAL / "provider.sh").read_text())
        self.assertEqual(mod.Tracer(provider="deepseek").provider, "deepseek")

    def test_dev_jobs_guard_codex_not_local(self):
        from cli_guard import names
        self.assertIn("codex", names())
        self.assertNotIn("local", names())

    def test_client_file_lists_self_hosted_aliases(self):
        resolved = {"local-qwen": {"backend": "vllm", "error": None}, "luna": {"backend": "openai", "error": "x"}}
        doc = model_gateway.client_doc(resolved, "k")
        self.assertEqual(doc["self_hosted"], ["local-qwen"])
        self.assertEqual(doc["aliases"], {"local-qwen": None, "luna": "x"})

    def test_client_file_has_the_real_context_window(self):
        # models.json -> resolve() -> the client file: Codex otherwise assumed 258,400 tokens (live test) and
        # never compacted before vLLM's limit.
        models = model_gateway.load_models()
        self.assertEqual(models["local-qwen"]["context_window"], 45056)
        doc = model_gateway.client_doc(model_gateway.resolve(models, {}, set()), "k")
        self.assertEqual(doc["context_windows"], {"local-qwen": 45056, "deepseek-flash": 262144,
                                                  "deepseek-pro": 262144})
        bad = {"aliases": {"x": {"backend": "openai", "model": "m", "key": "k_key", "context_window": "big"}}}
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "gateway").mkdir()
            (pathlib.Path(tmp) / "gateway/models.json").write_text(json.dumps(bad))
            with self.assertRaisesRegex(model_gateway.GatewayError, "context_window"):
                model_gateway.load_models(pathlib.Path(tmp))


EVENTS_OK = [{"type": "thread.started", "thread_id": "t-new"},
             {"type": "item.completed", "item": {"type": "agent_message", "text": "hi from qwen"}},
             {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}}]


class GatewayChatHarness(unittest.TestCase):
    """Fake codex, sudo and gateway liveness on PATH, for provider_chat of a gateway provider (PROVIDER_DIR;
    tests/test_deepseek_provider.py uses it too). No tests of its own."""
    PROVIDER_DIR = LOCAL
    ACCOUNT_DIR = ".codex-local"

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.fake("codex", 'printf "%s\\n" "$@" >"$HOME/args"; cat >"$HOME/stdin"\n'
                           'printf "%s\\n" "CODEX_HOME=$CODEX_HOME" "KEY=$RA_GATEWAY_API_KEY" >"$HOME/env"\n'
                           'cat "$HOME/events"; exit "${FAKE_CODEX_RC:-0}"\n')
        self.gateway = self.liveness_server()
        # ra-gateway.service's state for `systemctl is-active`: the Nth word of FAKE_GATEWAY_STATES for the Nth
        # call, the last word after that (default inactive: no wait for a gateway that isn't answering).
        self.fake("systemctl", 'printf "%s\\n" "$*" >>"$HOME/systemctl"\n'
                               'read -ra states <<<"${FAKE_GATEWAY_STATES:-inactive}"\n'
                               'i=$(($(wc -l <"$HOME/systemctl") - 1))\n'
                               '[ "$i" -lt "${#states[@]}" ] || i=$((${#states[@]} - 1))\n'
                               'echo "${states[$i]}"; [ "${states[$i]}" = active ]\n')
        self.fake("sudo", 'printf "%s\\n" "$@" >>"$HOME/sudo"\n'
                          '[ "$3" = status ] && printf "%s\\n" "${FAKE_GPU_STATUS:-}"\n'
                          'exit "${FAKE_SUDO_RC:-0}"\n')
        self.gpu = self.tmp / "ra-gpu"
        self.work = self.tmp / "workdir"
        self.work.mkdir()
        self.events(EVENTS_OK)
        self.client({"local-qwen": None, "luna": None})

    def liveness_server(self, answer_after=0, stall=0):
        """A stand-in for LiteLLM's /health/liveliness on a free loopback port. It answers 503 until ANSWER_AFTER
        seconds after its first probe (None: never), then 200; from the second probe on it waits STALL seconds
        before answering. self.probe_hits: the time of each probe."""
        hits = self.probe_hits = []
        gateway = self
        self.gateway_posts = []
        self.gateway_refusal = b"upstream request timed out"

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                gateway.gateway_posts.append(self.path)
                self.send_response(503)
                self.end_headers()
                self.wfile.write(gateway.gateway_refusal)

            def do_GET(self):
                hits.append(time.monotonic())
                if stall and len(hits) > 1:
                    time.sleep(stall)
                ready = answer_after is not None and time.monotonic() - hits[0] >= answer_after
                try:
                    self.send_response(200 if ready and self.path == "/health/liveliness" else 503 if
                                       self.path == "/health/liveliness" else 404)
                    self.end_headers()
                except OSError:
                    pass  # the probe gave up first

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # shutdown() waits for the next poll even when no request was made.
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/v1"

    def fake(self, name, body):
        f = self.bin / name
        f.write_text("#!/bin/bash\n" + body)
        f.chmod(0o755)

    def events(self, events):
        (self.tmp / "events").write_text("".join(json.dumps(e) + "\n" for e in events))

    def client(self, aliases, self_hosted=("local-qwen",), base=None, windows=None, text_only=()):
        (self.tmp / "client.json").write_text(json.dumps(
            {"v": 1, "base_url": base or self.gateway, "api_key": "client-key-1", "aliases": aliases,
             "self_hosted": list(self_hosted), "trace_header": "x-ra-trace-id", "text_only": list(text_only),
             "context_windows": {"local-qwen": 45056} if windows is None else windows}))

    def chat(self, settings=None, session="", prelude="", **env):
        """provider_chat's JSON line (its stderr in self.stderr). PRELUDE: shell lines run after sourcing."""
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"provider": "claude", "settings": {"tool_trace": "off", **(settings or {})}}))
        base = {k: v for k, v in os.environ.items()
                if k not in ("CODEX_HOME", "RA_GATEWAY_API_KEY", "RA_CODEX_SANDBOX")}
        script = (f". '{ROOT}/host/lib/common.sh'; . '{self.PROVIDER_DIR}/provider.sh'; {prelude}\n"
                  f"provider_chat '{session}'")
        p = subprocess.run(["bash", "-c", "set -euo pipefail; " + script], input="hello", capture_output=True,
                           text=True, timeout=60, env=dict(
                               base, HOME=str(self.tmp), PATH=f"{self.bin}:{base.get('PATH', '/usr/bin:/bin')}",
                               RA_CONFIG=str(cfg), RA_WORKDIR=str(self.work), RA_ACCOUNT_DIR=str(self.tmp / self.ACCOUNT_DIR),
                               RA_GATEWAY_CLIENT_FILE=str(self.tmp / "client.json"), RA_GPU_TOOL=str(self.gpu),
                               **env))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.stderr = p.stderr
        return json.loads(p.stdout.strip().splitlines()[-1])

    def args(self):
        return (self.tmp / "args").read_text().splitlines()


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class LocalChatTest(GatewayChatHarness):
    """provider_chat with fake codex, curl and sudo on PATH."""

    def test_turn_goes_to_the_gateway_with_the_alias(self):
        out = self.chat()
        self.assertEqual((out["session_id"], out["text"], out["error"]), ("t-new", "hi from qwen", None))
        self.assertNotIn("unavailable", out)
        args = self.args()
        self.assertEqual(args[args.index("-m") + 1], "local-qwen")
        self.assertIn('model_provider="ra-gateway"', args)
        self.assertEqual(args[args.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(args[-1], "-")
        self.assertEqual((self.tmp / "stdin").read_text().strip(), "hello")
        env = (self.tmp / "env").read_text().splitlines()
        self.assertIn(f"CODEX_HOME={self.tmp / '.codex-local'}", env)  # its own dir, even on main
        self.assertIn("KEY=client-key-1", env)
        conf = tomllib.loads((self.tmp / ".codex-local/config.toml").read_text())
        self.assertEqual(conf["model_providers"]["ra-gateway"]["base_url"], self.gateway)
        self.assertNotIn("client-key-1", (self.tmp / ".codex-local/config.toml").read_text())
        self.assertTrue((self.tmp / ".codex-local/rules/remote-agent.rules").is_file())
        self.assertFalse((self.tmp / ".codex").exists(), "never the codex provider's dir")
        self.assertEqual(out["metrics"]["model"], "local-qwen")

    def test_attempt_header_is_configured_for_one_invocation(self):
        self.chat(RA_ATTEMPT_ID="t_1234432112344321")
        override, = [arg for arg in self.args() if ".env_http_headers=" in arg]
        parsed = tomllib.loads(override)["model_providers"]["ra-gateway"]["env_http_headers"]
        self.assertEqual(parsed, {"x-ra-trace-id": "RA_TRACE_ID", "x-ra-attempt-id": "RA_ATTEMPT_ID"})
        self.chat()
        self.assertFalse(any(".env_http_headers=" in arg for arg in self.args()))

    def test_codex_gets_the_real_context_window_and_compacts_at_two_thirds(self):
        self.chat()
        args = self.args()
        self.assertIn("model_context_window=45056", args)
        self.assertIn("model_auto_compact_token_limit=30037", args)
        self.assertEqual(args[args.index("model_context_window=45056") - 1], "-c")
        self.assertLess(args.index("model_auto_compact_token_limit=30037"), args.index("-"))
        self.chat(settings={"local_model_alias": "luna"})
        self.assertFalse([a for a in self.args() if "context_window" in a or "auto_compact" in a],
                         "no window for luna: Codex's own")
        self.client({"local-qwen": None}, windows={"local-qwen": "45056; rm -rf /"})
        self.chat()
        self.assertFalse([a for a in self.args() if "context_window" in a], "a bad value is left out")

    def box_down_turn(self, state, text=None, **env):
        self.gpu.write_text("#!/bin/sh\n")
        self.gpu.chmod(0o755)
        events = [{"type": "thread.started", "thread_id": "t1"}]
        if text:
            events.append({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
        events.append({"type": "turn.failed", "error": {"message": "We're currently experiencing high demand, "
                                                                   "which may cause temporary errors."}})
        self.events(events)
        return self.chat(RA_GPU_READY="1", FAKE_CODEX_RC="1",
                         FAKE_GPU_STATUS=json.dumps({"state": state}) if state else "", **env)

    def test_box_gone_mid_turn_says_so(self):
        out = self.box_down_turn("stopped")
        self.assertEqual(out["error"], "the local model box is stopped: the model couldn't be reached")
        self.assertEqual(out["unavailable"], "the GPU box is stopped")
        self.assertEqual((self.tmp / "sudo").read_text().split(), ["-n", "ra-gpu", "status", "--json"])
        limit = chat_reply.parse_reply("local", 0, json.dumps(out), "")[2]
        self.assertEqual(limit["unavailable"], "the GPU box is stopped")  # the bridge's fallback line says this

    def test_box_stopped_after_the_reply_keeps_the_reply(self):
        # "Turn yourself off": the model replied, ran `sudo ra-gpu stop` last, and the next model call failed.
        out = self.box_down_turn("stopping", text="Stopping the GPU box now.")
        self.assertIsNone(out["error"])
        self.assertNotIn("unavailable", out)
        self.assertTrue(out["text"].startswith("Stopping the GPU box now."))
        self.assertIn("The local model box is stopping, so this turn ended here.", out["text"])

    def test_box_stopped_note_ends_the_chat_reply_texts_too(self):
        # An owner chat turn (RA_REPLY_TEXTS=1): the note is on the last text, so the joined reply has it once.
        out = self.box_down_turn("stopping", text="Stopping the GPU box now.", RA_REPLY_TEXTS="1")
        self.assertEqual(out["texts"], [out["text"]])
        reply = chat_reply.parse_reply("local", 0, json.dumps(out), "")[1]
        self.assertEqual(reply.count("so this turn ended here"), 1)
        self.assertTrue(reply.startswith("Stopping the GPU box now."))

    def test_healthy_or_unknown_box_keeps_codex_error(self):
        for state in ("healthy", None, "absent"):
            (self.tmp / "sudo").unlink(missing_ok=True)
            out = self.box_down_turn(state)
            self.assertIn("high demand", out["error"], state)
            self.assertNotIn("unavailable", out)
        (self.tmp / "sudo").unlink()
        self.events([{"type": "turn.failed", "error": {"message": "boom"}}])
        self.chat(settings={"local_model_alias": "luna"}, FAKE_CODEX_RC="1")
        self.assertFalse((self.tmp / "sudo").exists(), "luna isn't on the box: no status call")

    def test_luna_alias_and_settings(self):
        self.gpu.write_text("#!/bin/sh\n")
        self.gpu.chmod(0o755)
        self.chat(settings={"local_model_alias": "luna", "local_chat_sandbox": "read-only"})
        args = self.args()
        self.assertEqual(args[args.index("-m") + 1], "luna")
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
        self.assertFalse((self.tmp / "sudo").exists(), "luna isn't self-hosted: no GPU wake")

    def test_resume(self):
        self.chat(session="t-old")
        self.assertEqual(self.args()[-3:], ["resume", "t-old", "-"])

    def test_wakes_the_gpu_box_when_the_tool_exists(self):
        self.chat()
        self.assertFalse((self.tmp / "sudo").exists(), "no ra-gpu installed: just try the gateway")
        self.gpu.write_text("#!/bin/sh\n")
        self.gpu.chmod(0o755)
        self.chat()
        self.assertEqual((self.tmp / "sudo").read_text().split(), ["-n", "ra-gpu", "start", "--wait"])
        out = self.chat(FAKE_SUDO_RC="1")
        self.assertEqual(out["unavailable"], "the GPU box didn't start: ra-gpu couldn't start it")

    def test_skips_its_own_wake_when_the_bridge_woke_the_box(self):
        self.gpu.write_text("#!/bin/sh\n")
        self.gpu.chmod(0o755)
        out = self.chat(RA_GPU_READY="1", FAKE_SUDO_RC="1")
        self.assertFalse((self.tmp / "sudo").exists(), "no second ra-gpu start --wait")
        self.assertNotIn("unavailable", out)
        self.assertEqual(out["text"], "hi from qwen")

    def test_unavailable_before_the_turn(self):
        cases = [
            (lambda: (self.tmp / "client.json").unlink(), {}, "the model gateway is off"),
            (lambda: self.client({"luna": None}), {}, "the model gateway has no alias local-qwen"),
            (lambda: self.client({"local-qwen": "agent_settings.local_model_base_url isn't set"}), {},
             "local-qwen isn't set up: agent_settings.local_model_base_url isn't set"),
            (lambda: self.client({"local-qwen": None}, base="http://127.0.0.1:9/v1"), {},
             "the model gateway isn't answering"),
        ]
        for setup, env, why in cases:
            self.setUp()
            setup()
            out = self.chat(**env)
            self.assertTrue(out["unavailable"].startswith(why), out)
            self.assertIn("isn't available", out["error"])
            self.assertFalse((self.tmp / "args").exists(), "codex never ran")
        out = self.chat(settings={"local_model_alias": "bad alias;x"})
        self.assertIn("isn't a valid alias", out["unavailable"])

    def test_gateway_errors_during_the_turn(self):
        cases = [
            ("unexpected status 503 Service Unavailable: local-qwen isn't set up yet", "(503)"),
            ("unexpected status 502 Bad Gateway", "server error"),
            ("error sending request for url (http://127.0.0.1:39200/v1/responses)", "couldn't be reached"),
            ("stream disconnected before completion", "couldn't be reached"),
        ]
        for message, why in cases:
            self.events([{"type": "thread.started", "thread_id": "t1"}, {"type": "turn.failed", "error": {"message": message}}])
            out = self.chat(FAKE_CODEX_RC="1")
            self.assertIn(why, out.get("unavailable", ""), message)
        self.events([{"type": "turn.failed", "error": {"message": "unexpected status 400 Bad Request: context window"}}])
        out = self.chat(FAKE_CODEX_RC="1")
        self.assertNotIn("unavailable", out, "a 4xx is the turn's own error, not a down model")

    def test_quota_failure_can_be_routed_without_a_local_reset_time(self):
        self.events([{"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again at 9pm."}}])
        out = self.chat(FAKE_CODEX_RC="1", RA_ORDERED_ROUTE="0")
        self.assertNotIn("limited", out)
        self.assertNotIn("resets", out)
        out = self.chat(FAKE_CODEX_RC="1", RA_ORDERED_ROUTE="1")
        self.assertIs(out["limited"], True)
        self.assertEqual(out["safe_retry"], "quota")
        self.assertNotIn("resets", out)

    def test_interactive_gateway_failure_after_work_keeps_only_the_notice(self):
        for message, field in (("unexpected status 429 Too Many Requests: hidden", "limited"),
                               ("error sending request for url (hidden)", "unavailable"),
                               ("unexpected status 507 Insufficient Storage: hidden", "unavailable"),
                               ("unexpected status 400 Bad Request: hidden usage limit (503)", None)):
            with self.subTest(message=message):
                self.events([{"type": "item.completed", "item": {"type": "command_execution", "id": "cmd"}},
                             {"type": "turn.failed", "error": {"message": message}}])
                out = self.chat(FAKE_CODEX_RC="1", RA_ORDERED_ROUTE="1")
                self.assertTrue(out["error"])
                self.assertNotIn("hidden", json.dumps(out) + self.stderr)
                self.assertNotIn("gateway_failure", out)
                self.assertNotIn("safe_retry", out)
                self.assertNotIn("resets", out)
                self.assertEqual(bool(out.get("limited")), field == "limited")
                self.assertEqual(bool(out.get("unavailable")), field == "unavailable")

    def finish(self, line, rc, minutes="15"):
        script = f". '{ROOT}/host/lib/common.sh'; . '{LOCAL}/provider.sh'; local_finish {rc} {minutes}"
        p = subprocess.run(["bash", "-c", script], input=json.dumps(line), capture_output=True, text=True, timeout=30)
        return json.loads(p.stdout)

    def test_timeout_falls_back(self):
        out = self.finish({"session_id": "t", "text": "partial", "error": "codex exited 124 without a reply"}, 124)
        self.assertEqual(out["unavailable"], "the turn took longer than 15 min")
        ok = self.finish({"session_id": "t", "text": "done", "error": None}, 124)
        self.assertNotIn("unavailable", ok, "a finished turn counts even if the kill came right after")

    def test_status_and_login(self):
        def run(fn, **env):
            script = f". '{ROOT}/host/lib/common.sh'; . '{LOCAL}/provider.sh'; {fn}"
            cfg = self.tmp / "config.json"
            cfg.write_text(json.dumps({"settings": {}}))
            return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=dict(
                os.environ, HOME=str(self.tmp), PATH=f"{self.bin}:{os.environ.get('PATH', '')}", RA_CONFIG=str(cfg),
                RA_ACCOUNT_DIR=str(self.tmp / ".codex-local"), RA_GATEWAY_CLIENT_FILE=str(self.tmp / "client.json"),
                **env))
        p = run("provider_status")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "local (local-qwen): ready (no login needed)"))
        self.client({"local-qwen": "its key isn't set"})
        self.assertIn("not set up: its key isn't set", run("provider_status").stdout)
        (self.tmp / "client.json").unlink()
        p = run("provider_status")
        self.assertEqual(p.returncode, 1)
        self.assertIn("model gateway is off", p.stdout)
        self.assertEqual(run("provider_login").returncode, 0)
        self.client({"local-qwen": None, "luna": None})
        self.assertEqual(run("provider_features").stdout.split(), ["images", "documents", "local-model"])

    def test_local_model_feature_only_for_a_self_hosted_alias(self):
        def features(alias):
            cfg = self.tmp / "config.json"
            cfg.write_text(json.dumps({"settings": {"local_model_alias": alias}}))
            script = f". '{ROOT}/host/lib/common.sh'; . '{LOCAL}/provider.sh'; provider_features"
            p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=dict(
                os.environ, HOME=str(self.tmp), RA_CONFIG=str(cfg),
                RA_GATEWAY_CLIENT_FILE=str(self.tmp / "client.json")))
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout.split()
        self.assertIn("local-model", features("local-qwen"))
        self.assertNotIn("local-model", features("luna"))
        self.assertNotIn("local-model", features("bad alias;x"))
        (self.tmp / "client.json").unlink()
        self.assertEqual(features("local-qwen"), ["images", "documents"], "gateway off: nothing to wake")


WAITING = "waiting for the model gateway to start"
FAST_WAIT = "LOCAL_GATEWAY_POLL_MS=100"


class GatewayStartWaitCases:
    """local_gateway_wait, shared by every gateway provider: a first liveness probe that fails while
    ra-gateway.service is active or activating polls until the gateway answers or the ceiling passes (patched
    small here). Mixed into a GatewayChatHarness (tests/test_deepseek_provider.py runs them for deepseek)."""

    def probe_server(self, answer_after=None, stall=0):
        """GatewayChatHarness.liveness_server with these settings; the client file points at it. Its probe times."""
        client = json.loads((self.tmp / "client.json").read_text())
        client["base_url"] = self.liveness_server(answer_after=answer_after, stall=stall)
        (self.tmp / "client.json").write_text(json.dumps(client))
        return self.probe_hits

    def systemctl_calls(self):
        f = self.tmp / "systemctl"
        return f.read_text().splitlines() if f.exists() else []

    def timed_chat(self, ceiling, states="activating"):
        """provider_chat with a CEILING-second ceiling and a 100 ms poll; (its JSON line, seconds it took)."""
        start = time.monotonic()
        out = self.chat(prelude=f"LOCAL_GATEWAY_START_SECONDS={ceiling}; {FAST_WAIT}", FAKE_GATEWAY_STATES=states)
        return out, time.monotonic() - start

    def baseline(self):
        """Seconds a provider_chat takes that falls back at once (unit down): the cost without any wait."""
        self.probe_server(answer_after=None)
        _, took = self.timed_chat(30, states="inactive")
        self.setUp()
        return took

    def test_waits_for_a_starting_gateway_then_runs_the_turn(self):
        for state in ("activating", "active"):
            self.setUp()
            hits = self.probe_server(answer_after=0.5)
            out, _ = self.timed_chat(30, states=state)
            self.assertEqual((out["text"], out["error"]), ("hi from qwen", None), state)
            self.assertNotIn("unavailable", out)
            self.assertGreater(len(hits), 2, "polled until it answered")
            gaps = [b - a for a, b in zip(hits, hits[1:])]
            self.assertTrue(all(g >= 0.09 for g in gaps), gaps)  # one probe per poll interval, not back to back
            self.assertEqual(self.stderr.count(WAITING), 1, self.stderr)
            self.assertIn("is-active ra-gateway.service", self.systemctl_calls())
            self.assertTrue((self.tmp / "args").exists(), "codex ran")

    def test_gives_up_after_the_ceiling(self):
        hits = self.probe_server(answer_after=None)
        out, _ = self.timed_chat(1)
        self.assertRegex(out["unavailable"], r"^the model gateway isn't answering \(waited 1 s for it to start\)$")
        self.assertEqual(out["error"], f"{self.agent()} isn't available: {out['unavailable']}")
        self.assertGreater(len(hits), 2, "polled until the ceiling")
        self.assertLessEqual(hits[-1] - hits[0], 1.0, "no probe after the ceiling")
        self.assertEqual(self.stderr.count(WAITING), 1, self.stderr)
        self.assertFalse((self.tmp / "args").exists(), "codex never ran")

    def test_a_stalled_probe_ends_at_the_ceiling(self):
        """The first probe gets a quick 503; later ones stall 3 s and then get 200. The stall is cut at the 1 s
        ceiling (not at the probe's own 5 s), and the 200 that comes after the ceiling doesn't count."""
        base = self.baseline()
        self.probe_server(answer_after=0.2, stall=3)
        out, took = self.timed_chat(1)
        self.assertRegex(out["unavailable"], r"^the model gateway isn't answering \(waited 1 s for it to start\)$")
        self.assertFalse((self.tmp / "args").exists(), "codex never ran")
        self.assertLess(took, base + 1.0 + 0.7, f"took {took:.2f} s, {base:.2f} s without a wait")

    def test_no_wait_when_the_unit_is_down(self):
        for state in ("inactive", "failed", "unknown"):
            self.setUp()
            hits = self.probe_server(answer_after=None)
            out, _ = self.timed_chat(30, states=state)
            self.assertEqual(out["unavailable"], "the model gateway isn't answering", state)  # as before
            self.assertEqual(len(hits), 1, "one probe, no wait")
            self.assertNotIn(WAITING, self.stderr)
            self.assertFalse((self.tmp / "args").exists(), "codex never ran")

    def test_no_probe_after_the_unit_goes_down(self):
        """The unit is checked again after each sleep, before the next probe: once it leaves active/activating
        nothing more is sent."""
        for states, probes in (("activating failed", 1), ("activating activating inactive", 2)):
            self.setUp()
            hits = self.probe_server(answer_after=None)
            out, took = self.timed_chat(60, states=states)
            self.assertLess(took, 15, "didn't wait for the ceiling")
            self.assertRegex(out["unavailable"], r"^the model gateway isn't answering \(waited \d+ s for it to start\)$")
            self.assertEqual(len(hits), probes, states)
            self.assertEqual(len(self.systemctl_calls()), len(states.split()), states)


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class LocalGatewayStartWaitTest(GatewayStartWaitCases, GatewayChatHarness):
    def agent(self):
        return "local"

    def test_unit_name_is_the_gateways(self):
        text = (LOCAL / "provider.sh").read_text()
        self.assertIn(f"\nLOCAL_GATEWAY_UNIT={model_gateway.UNIT}\n", text)
        self.assertIn("\nLOCAL_GATEWAY_START_SECONDS=120\n", text)
        self.assertIn("\nLOCAL_GATEWAY_POLL_MS=2000\n", text)


class ReplyParsingTest(unittest.TestCase):
    def test_unavailable_is_a_limit_with_a_reason(self):
        line = json.dumps({"session_id": None, "text": "", "error": "local isn't available: x",
                           "unavailable": "the model gateway is off"})
        sid, reply, limit = chat_reply.parse_reply("local", 0, line, "")
        self.assertEqual(limit, {"resets": None, "unavailable": "the model gateway is off"})
        self.assertEqual(tb.limit_note("local", limit), "local isn't available (the model gateway is off)")
        self.assertEqual(tracing.reply_outcome(line, True), ("error", "unavailable"))
        ok = json.dumps({"session_id": "s", "text": "hi", "error": None})
        self.assertEqual(tracing.reply_outcome(ok, False), ("ok", None))


class BridgeUnavailableTest(unittest.TestCase):
    real_run_agent = staticmethod(tb.run_agent)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.down = {"local"}
        self.calls = []
        self.logged = True
        patches = {
            "STATE_FILE": pathlib.Path(self.tmp.name) / "chats.json",
            "chat_agents": lambda: ["claude", "codex", "local"],
            "default_agent": lambda: "claude",
            "fallback_agents": lambda: ["claude"],
            "logged_in": lambda agent, account="main": self.logged,
            "run_agent": self.fake_agent,
        }
        for k, v in patches.items():
            self.addCleanup(setattr, tb, k, getattr(tb, k))
            setattr(tb, k, v)
        self.tg = FakeTelegram()
        self.state = {}
        self.enterContext(mock.patch.object(tb.host_config, "chat_fallback", side_effect=lambda: tb.fallback_agents()))
        self.enterContext(mock.patch.object(tb.accounts, "logged_in", side_effect=lambda *a, **kw: self.logged))

    def fake_agent(self, agent, session, text, chat_id=None, user_id=None, turn=None, account=None, trace=None,
                   task_kind=None, **_):
        self.calls.append((agent, session, text, dict(trace or {})))
        if agent in self.down:
            return None, f"{agent} error: local isn't available: the model gateway is off", \
                {"resets": None, "unavailable": "the model gateway is off", "safe_retry": "capacity"}
        return session or f"{agent}-s", f"{agent} says: {text[-20:]}", None

    def say(self, text):
        if text.startswith("/new"):
            tb.new_conversation(self.state, "1", text.removeprefix("/new "))
            return
        tb.handle(notice_sender(self.tg), {USER}, self.state, {"chat_id": 1, "user_id": USER, "text": text, "message_id": 7})

    def test_chat_falls_back_at_once_with_one_line(self):
        self.say("/new local")
        self.say("what is 2+2")
        self.assertEqual([c[0] for c in self.calls], ["local", "claude"])
        self.assertTrue(self.calls[1][2].rstrip().endswith("what is 2+2"), "the message is never lost")
        self.assertFalse(self.calls[0][3].get("fallback"))
        self.assertTrue(self.calls[1][3].get("fallback"))
        self.assertEqual(self.calls[0][3]["trace_id"], self.calls[1][3]["trace_id"])
        line, answer = self.tg.texts()[-2:]
        self.assertIn("Profile: claude-main", line)
        self.assertIn("/new local switches back.", line)
        self.assertTrue(answer.startswith("[claude-main] claude says: "), answer)  # the fallback names its profile
        self.assertEqual(self.tg.last()[1], [("New Conversation", "chat:new"), ("Switch model ▸", "chat:model")],
                         "no fallback offer: only the reply buttons every answer has")
        chat = self.state["1"]
        self.assertEqual((chat["profile_id"], chat["session"]), ("claude-main", "claude-s"))
        self.assertNotIn("stalled", chat)
        self.say("thanks")
        self.assertEqual(self.calls[-1][:3], ("claude", "claude-s", "thanks"))

    def test_automatic_fallback_writes_two_turn_events(self):
        def provider(agent, session, text, *args, **kwargs):
            result = self.fake_agent(agent, session, text)
            unavailable = agent == "local"
            return result, "error" if unavailable else "ok", "unavailable" if unavailable else None, ""

        traces = pathlib.Path(self.tmp.name) / "traces"
        with mock.patch.object(tb, "run_agent", self.real_run_agent), \
                mock.patch.object(tb, "_run_agent", provider), \
                mock.patch.dict(os.environ, {"RA_TRACES": str(traces)}):
            self.say("/new local")
            self.say("Private message")
        turns = [event for f in (traces / "turns").glob("*.jsonl")
                 for event in map(json.loads, f.read_text().splitlines()) if event["type"] == "turn"]
        self.assertEqual([(e["provider"], e["outcome"], e["fallback"]) for e in turns],
                         [("local", "error", False), ("claude", "ok", True)])
        self.assertEqual(turns[0]["trace_id"], turns[1]["trace_id"])
        self.assertNotIn("Private message", json.dumps(turns))

    def test_no_fallback_keeps_the_message_and_says_why(self):
        self.logged = False
        self.say("/new local")
        self.say("hello")
        text, buttons = self.tg.last()
        self.assertIsNone(buttons)
        self.assertTrue(text.startswith("⚠️ Profile unavailable\nProfile: local\nReason: the model gateway is off\n"), text)
        self.assertEqual(self.state["1"]["stalled"]["text"], "hello")

    def background_routes(self):
        return mock.patch.object(tb.job_routes, "load",
                                 return_value={"rules": {}, "chain": ["local", "claude-main"]})

    def test_scheduled_task_runs_on_the_fallback(self):
        with self.background_routes(), mock.patch.object(tb.accounts, "logged_in", return_value=True):
            tb.handle(notice_sender(self.tg), {USER}, self.state, {"chat_id": 1, "user_id": USER, "text": "run it",
                                                    "task": {"id": "t1", "summary": "Daily", "profile_id": None}})
        self.assertEqual([c[0] for c in self.calls], ["local", "claude"])
        self.assertIn("Ran on claude", self.tg.last()[0])


class BridgeGpuFallbackTest(BridgeUnavailableTest):
    """The bridge's own GPU wake (lib/chat/gpu_wake.py) failing ends the same way as provider_chat's "unavailable":
    the warming-up notice, then the chat_fallback with one line, in chats, tasks, follow-ups and mail turns."""

    REASON = "the GPU box didn't start: the model server wasn't ready after 8 min"

    def setUp(self):
        super().setUp()
        tb.run_agent = self.run_agent
        self.gpu_calls = []
        for name, fn in (("needs_gpu", lambda root, agent, model=None: agent == "local"), ("ra_gpu", self.fake_ra_gpu)):
            self.addCleanup(setattr, tb.gpu_wake, name, getattr(tb.gpu_wake, name))
            setattr(tb.gpu_wake, name, fn)
        self.addCleanup(setattr, tb, "NOTICES", tb.NOTICES)
        tb.NOTICES = notice_sender(self.tg)
        self.addCleanup(setattr, tb.accounts, "start_chat", tb.accounts.start_chat)
        tb.accounts.start_chat = lambda *a, **kw: self.fail("local's provider_chat must not run")

    def fake_ra_gpu(self, args, trace_id, timeout, run=None):
        self.gpu_calls.append(args[0])
        return (0, {"state": "stopped"}) if args[0] == "status" else (1, {"result": "timeout"})

    def run_agent(self, agent, *a, **kw):
        if agent == "local":  # the real run_agent: gpu_wake, the turn event
            trace = kw.setdefault("trace", {})
            out = BridgeGpuFallbackTest._real_run_agent(agent, *a, **kw)
            self.calls.append((agent, None, a[1] if len(a) > 1 else None, dict(trace)))
            return out
        if isinstance(kw.get("trace"), dict):  # as the real run_agent: the fallback's own outcome
            kw["trace"].update(outcome="ok", reason=None)
        return self.fake_agent(agent, *a, **kw)

    def test_chat_falls_back_at_once_with_one_line(self):
        self.say("/new local")
        self.say("what is 2+2")
        self.assertEqual([c[0] for c in self.calls], ["local", "claude"])
        self.assertEqual(self.gpu_calls, ["status", "start"])
        self.assertEqual((self.calls[0][3]["outcome"], self.calls[0][3]["reason"]), ("error", "unavailable"))
        self.assertTrue(self.calls[1][2].rstrip().endswith("what is 2+2"), "the message is never lost")
        warming, line, answer = self.tg.texts()[-3:]
        self.assertTrue(warming.startswith("🧠 Local model warming up"), warming)
        self.assertIn(self.REASON, line)
        self.assertIn("/new local switches back.", line)
        self.assertTrue(answer.startswith("[claude-main] claude says: "), answer)
        self.assertNotIn("didn't start:", "".join(self.tg.texts()[:-2]).replace(warming, ""))

    def test_no_fallback_keeps_the_message_and_says_why(self):
        self.logged = False
        self.say("/new local")
        self.say("hello")
        text, buttons = self.tg.last()
        self.assertTrue(text.startswith(f"⚠️ Profile unavailable\nProfile: local\nReason: {self.REASON}\n"), text)
        self.assertEqual(self.state["1"]["stalled"]["text"], "hello")

    def test_scheduled_task_runs_on_the_fallback(self):
        with self.background_routes(), mock.patch.object(tb.accounts, "logged_in", return_value=True):
            for kind in ("task", "followup"):
                tb.handle(notice_sender(self.tg), {USER}, self.state, {"chat_id": 1, "user_id": USER, "text": "run it", "task": {
                    "id": "t1", "summary": "Daily", "profile_id": None, "kind": kind}})
                self.assertEqual([c[0] for c in self.calls[-2:]], ["local", "claude"], kind)
                self.assertIn("Ran on claude", self.tg.last()[0])

    def test_mail_turn_runs_on_the_fallback(self):
        from chat import mail_turns, unattended_turn
        from tracing import tracing
        batch = {"forwards": [{"id": "m1"}]}
        with self.background_routes(), mock.patch.object(tb.accounts, "logged_in", return_value=True):
            candidates = tb.route_dispatch.plan("email", "claude")
            unattended_turn.run(tb, notice_sender(self.tg), tb.chat_agents(), {"chat_id": 1, "user_id": USER}, mail_turns.Run(batch),
                                "📧 Email", "the note", {"entry": "mail", "trace_id": tracing.new_trace_id()},
                                {"id": "mail-m1"}, "mail", candidates=candidates)
        self.assertEqual([c[0] for c in self.calls], ["local", "claude"])
        self.assertIn("Ran on claude", self.tg.last()[0])


BridgeGpuFallbackTest._real_run_agent = staticmethod(tb.run_agent)


if __name__ == "__main__":
    unittest.main()
