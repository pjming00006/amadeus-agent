"""Offline command and Telegram button paths for the read-only provider reports."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

import support
from test_chat_buttons import msg
from test_chat_models import BridgeBase

import host_config
import model_capabilities as caps
from chat import telegram_bridge as tb
from gateway import model_gateway

SENSITIVE = "private-example-do-not-print"
TAP = "chat:capabilities"
REAL_RUN_AGENT = tb.run_agent


class CliTest(unittest.TestCase):
    def invoke(self, *args, alias_error=None, **settings):
        tool = support.load_tool("agent-capabilities")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["agent-capabilities", *args]), redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(host_config, "load", return_value={"settings": {
                    "deepseek_turn_timeout_minutes": "45", "opaque": SENSITIVE, **settings}}), \
                mock.patch.object(model_gateway, "client", return_value={
                    "aliases": {"deepseek-pro": alias_error},
                    "context_windows": {"deepseek-pro": 262_143},
                    "text_only": ["deepseek-pro"], "api_key": SENSITIVE, "base_url": SENSITIVE,
                }), mock.patch.object(tool.tracing, "write_action") as trace:
            code = tool.main()
        self.assertNotIn(SENSITIVE, out.getvalue() + err.getvalue() + repr(trace.call_args))
        return code, out.getvalue(), err.getvalue(), trace.call_args

    def test_gateway_effective_and_configured_are_separate(self):
        code, text, _, trace = self.invoke("deepseek-pro")
        self.assertEqual(code, 0)
        data = json.loads(text)
        self.assertEqual(data["destination"], {
            "id": "deepseek-pro", "provider": "deepseek", "account": None, "alias": "deepseek-pro",
        })
        self.assertEqual(data["selectable_logins"], [])
        self.assertEqual(data["binding"], "gateway")
        self.assertEqual(data["gateway_setup"]["value"], "configured")
        self.assertEqual(data["model_context_limit_tokens"]["value"], 1_048_576)
        fields = data["settings"]
        self.assertEqual(fields["reasoning_effort"]["domain"]["choices"], ["none", "low", "high", "max"])
        self.assertEqual(fields["reasoning_effort"]["effective"]["status"], "unknown")
        self.assertEqual(fields["context_window_tokens"]["provider_default"]["value"], 262_144)
        self.assertEqual(fields["context_window_tokens"]["effective"]["value"], 262_143)
        self.assertEqual(fields["compaction_threshold_tokens"]["effective"]["value"], 174_762)
        self.assertEqual(fields["compaction_window_tokens"]["effective"]["status"], "unsupported")
        self.assertEqual(fields["turn_timeout_seconds"]["runtime_override"]["value"], 2700)
        self.assertEqual(fields["turn_timeout_seconds"]["effective"]["value"], 1800)
        self.assertGreaterEqual(fields["turn_timeout_seconds"]["domain"]["maximum"], 2700)
        self.assertEqual(fields["turn_timeout_seconds"]["domain"]["multiple_of"], 60)
        self.assertEqual(fields["turn_timeout_seconds"]["host_policy"]["maximum"], 1800)
        self.assertNotIn("image_input", data["available_tools"]["value"])
        self.assertEqual(trace.kwargs["destinations"], ["deepseek-pro"])

    def test_setup_error_keeps_configured_settings_private_and_ineffective(self):
        code, text, _, _ = self.invoke("deepseek-pro", alias_error=SENSITIVE)
        self.assertEqual(code, 0)
        data = json.loads(text)
        self.assertEqual(data["gateway_setup"]["value"], "setup_required")
        fields = data["settings"]
        self.assertEqual(fields["context_window_tokens"]["runtime_override"]["value"], 262_143)
        self.assertEqual(fields["compaction_threshold_tokens"]["runtime_override"]["value"], 174_762)
        self.assertEqual(fields["turn_timeout_seconds"]["runtime_override"]["value"], 2700)
        for name in ("context_window_tokens", "compaction_threshold_tokens", "turn_timeout_seconds"):
            self.assertEqual(fields[name]["effective"]["status"], "unavailable")
            self.assertIsNone(fields[name]["effective"]["value"])

    def test_cli_managed_unknowns_and_distinct_logins(self):
        code, text, _, _ = self.invoke()
        self.assertEqual(code, 0)
        reports = {d["destination"]["id"]: d for d in json.loads(text)}
        self.assertTrue({"claude-main", "claude-alt", "codex-main", "codex-alt",
                         "deepseek-flash", "deepseek-pro"}.issubset(reports))
        self.assertEqual(reports["codex-alt"]["alias_source"], "cli_managed")
        work = reports["claude-alt"]
        self.assertEqual(work["destination"]["account"], "alt")
        self.assertEqual(work["selectable_logins"], ["main", "alt"])
        self.assertEqual(work["model_context_limit_tokens"]["status"], "unknown")
        self.assertEqual(work["installed_cli"]["status"], "unknown")
        self.assertEqual(work["settings"]["compaction_window_tokens"]["domain"]["minimum"], 100_000)
        self.assertEqual(work["settings"]["compaction_threshold_percent"]["domain"]["maximum"], 100)
        self.assertEqual(reports["codex-alt"]["settings"]["compaction_threshold_tokens"]["domain"]["status"],
                         "supported")
        self.assertIn("image_input", reports["deepseek-flash"]["available_tools"]["value"])
        self.assertEqual(reports["deepseek-flash"]["settings"]["context_window_tokens"]["effective"]["status"],
                         "unavailable")

    def test_local_ids_keep_their_alias_when_host_default_changes(self):
        expected = {"local-qwen": "local-qwen", "local-luna": "luna",
                    "local-deepseek-flash": "deepseek-flash", "local-deepseek-pro": "deepseek-pro"}
        for default in ("local-qwen", "luna", "deepseek-pro", SENSITIVE):
            with self.subTest(default=default):
                code, text, _, _ = self.invoke(local_model_alias=default)
                self.assertEqual(code, 0)
                destinations = [r["destination"] for r in json.loads(text)]
                self.assertEqual({d["id"]: d["alias"] for d in destinations if d["provider"] == "local"}, expected)
                selected = caps.selected("local", None, None, {"settings": {"local_model_alias": default}})
                self.assertEqual(selected.destination.id, next((i for i, a in expected.items() if a == default), None))
                self.assertEqual(selected.alias_source, "host_setting")

    def test_codex_host_override_and_unallowlisted_alias(self):
        for setting, alias in (("gpt-6.2-sol", "gpt-6.2-sol"), (SENSITIVE, None)):
            with self.subTest(setting=setting):
                code, text, _, _ = self.invoke("codex-alt", codex_model=setting)
                self.assertEqual(code, 0)
                data = json.loads(text)
                self.assertEqual(data["alias_source"], "host_setting")
                self.assertEqual(data["observed_model_alias"], alias)
                self.assertIsNone(data["destination"]["alias"])
        code, text, _, _ = self.invoke("codex-alt-gpt-6-2-sol")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(text)["destination"]["alias"], "gpt-6.2-sol")

    def test_unknown_request_is_refused_without_echo(self):
        code, text, error, trace = self.invoke(SENSITIVE)
        self.assertEqual((code, text, error), (2, "", "agent-capabilities: unknown destination\n"))
        self.assertEqual(trace.args[-2:], ("refused", "unknown_destination"))


class TelegramTest(BridgeBase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(model_gateway, "client", return_value=None)
        patch.start()
        self.addCleanup(patch.stop)

    def agent_card(self):
        # Run /agent's short report thread inline, while using the real dispatch and renderer.
        with mock.patch.object(tb.accounts, "logged_in", return_value=True), \
                mock.patch.object(tb, "agent_features", return_value=set()), \
                mock.patch("chat.bridge_controls.threading", SimpleNamespace(
                    Thread=lambda target, args, **_: mock.Mock(start=lambda: target(*args)))):
            self.dispatch("/agent", chat=42)
        return self.tg.sent[-1]

    def tap(self, card, *, user=42):
        import handler

        tap = {"id": "a", "from": {"id": user}, "message": msg(card["text"], [card["buttons"]]), "data": TAP}
        with mock.patch.object(handler, "queue_for_bridge", return_value=None) as queue, \
                mock.patch.object(handler, "answer_callback"), mock.patch.object(handler, "observe_group"):
            handler.handle_callback_query(tap, {})
        if not queue.called:
            return None
        body = queue.call_args.args[0]
        self.dispatch(body.pop("text"), chat=body.pop("chat_id"), **{k: body[k] for k in ("command", "trace_id")})
        return body["trace_id"]

    def assert_read(self, trace_id, destination):
        events = [json.loads(line) for path in (self.tmp / "traces/turns").glob("*.jsonl")
                  for line in path.read_text().splitlines()]
        event, = [e for e in events if e["trace_id"] == trace_id and e.get("action") == "bridge.capabilities"]
        self.assertEqual(event["meta"], {"destination": destination})
        self.assertEqual(support.LAMBDA_ACTIVITY[-1]["details"]["trace_id"], trace_id)

    def test_old_button_reads_legacy_gateway_binding_after_chat_changes(self):
        work = self.tmp / "alt"
        work.mkdir()
        with mock.patch.object(tb.accounts, "config_dir", return_value=work):
            self.dispatch("/new claude work", chat=42)
        card = self.agent_card()
        self.assertIn("claude (alt)", card["text"])
        self.assert_read(self.tap(card), "claude-alt")
        self.assertIn("Account: alt", self.tg.texts()[-1])
        # Main still inherits Work without an account word. The legacy Personal spelling selects
        # the compatibility binding until the separate routing change ships.
        self.dispatch("/new deepseek pro personal", chat=42)
        self.assertEqual(self.state["42"]["model"], "deepseek-pro")
        # The old button reads the live selection, including the stored compatibility account.
        trace = self.tap(card)
        self.assert_read(trace, "deepseek-pro")
        text = self.tg.texts()[-1]
        self.assertIn("Account: Gateway binding", text)
        self.assertIn("Model: deepseek-pro", text)
        self.assertNotIn("main", text)
        self.assertIn("Agent: deepseek\n", self.agent_card()["text"])

    def test_personal_gateway_fallback_launch_and_capability_trace(self):
        self.use_config({"deepseek_model_alias": "deepseek-pro"})
        self.dispatch("/new claude", chat=42)

        def run(agent, *args, **kwargs):
            if agent == "claude":
                return None, None, {"resets": "later"}
            return REAL_RUN_AGENT(agent, *args, **kwargs)

        def start(agent, account, session, extra, *args, **kwargs):
            env = tb.accounts.env(agent, account)
            self.assertEqual(env["RA_ACCOUNT"], "main")  # adapter sentinel
            self.assertNotIn("CODEX_HOME", env)
            self.assertIsNone(extra["RA_MODEL"])  # provider.sh resolves the configured Pro default
            return SimpleNamespace(returncode=0)

        reply = json.dumps({"session_id": "pro-1", "text": "Pro reply", "error": None, "metrics": {"model": "deepseek-pro"}})
        with mock.patch.object(tb, "fallback_agents", return_value=["deepseek"]), \
                mock.patch.object(tb, "run_agent", side_effect=run), \
                mock.patch.object(tb.accounts, "start_chat", side_effect=start) as launch, \
                mock.patch.object(tb.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(tb.turn_record, "kill_strays"), \
                mock.patch.object(tb, "collect", return_value=(reply, "", False)):
            self.dispatch("hello", chat=42)
            self.dispatch("", chat=42, command="fallback", agent="deepseek")
        launch.assert_called_once()
        self.assertEqual(self.state["42"]["agent"], "deepseek")
        event, = [json.loads(line) for path in (self.tmp / "traces/turns").glob("*.jsonl")
                  for line in path.read_text().splitlines() if json.loads(line).get("type") == "turn"]
        self.assertEqual((event["provider"], event["model"], event["fallback"]), ("deepseek", "deepseek-pro", True))
        self.assert_read(self.tap(self.agent_card()), "deepseek-pro")
        self.assertIn("Account: Gateway binding", self.tg.texts()[-1])

    def test_unknown_alias_and_disallowed_or_mislabeled_taps(self):
        self.use_config({"deepseek_model_alias": SENSITIVE})
        self.state["42"] = {"agent": "deepseek", "account": "main"}
        card = {"text": "🤖 Agents", "buttons": [("View Capabilities", TAP)]}
        self.assertIsNone(self.tap(card, user=9))
        self.assertIsNone(self.tap(dict(card, buttons=[("Continue", TAP)])))
        self.assert_read(self.tap(card), None)
        text = self.tg.texts()[-1]
        self.assertIn("Model: Unknown (host setting)", text)
        self.assertIn("Account: Gateway binding", text)
        self.assertNotIn(SENSITIVE, text)
        self.assertIsNone(caps.selected("deepseek", "main", None, host_config.load()).destination.id)

    def test_stored_gateway_work_binding_is_visible_as_unsupported(self):
        self.state["42"] = {"agent": "deepseek", "account": "alt", "model": "deepseek-pro"}
        card = self.agent_card()
        self.assertIn("deepseek: ▶ stored login binding is unsupported", card["text"])
        self.assert_read(self.tap(card), None)
        self.assertIn("Account: alt (unsupported stored login)", self.tg.texts()[-1])
        self.assertIn("Model: deepseek-pro", self.tg.texts()[-1])

    def test_gateway_availability_uses_the_selected_alias_setup(self):
        self.use_config({"deepseek_model_alias": "deepseek-flash"})
        self.dispatch("/new deepseek pro", chat=42)
        for error, label in ((None, "Configured"), (SENSITIVE, "Setup required")):
            with self.subTest(label=label), mock.patch.object(model_gateway, "client", return_value={
                "aliases": {"deepseek-flash": None, "deepseek-pro": error},
                "base_url": SENSITIVE, "api_key": SENSITIVE, "context_windows": {"deepseek-pro": 262_144},
            }):
                card = self.agent_card()
                self.assertIn(f"deepseek: ▶ {label.lower()}", card["text"])
                self.assert_read(self.tap(card), "deepseek-pro")
                text = self.tg.texts()[-1]
                self.assertIn(f"Gateway setup: {label}", text)
                self.assertIn("CLI context window: " + ("Unavailable · configured " if error else "") + "262,144 tokens",
                              text)
                self.assertNotIn(SENSITIVE, text)

    def test_codex_model_source_through_button(self):
        self.dispatch("/new codex", chat=42)
        for setting, dest, shown in ((None, "codex-main", "CLI-managed"),
                                     ("gpt-6.2-sol", "codex-main-gpt-6-2-sol", "gpt-6.2-sol (host setting)"),
                                     (SENSITIVE, None, "Unknown (host setting)")):
            self.use_config({"codex_model": setting})
            card = self.agent_card()
            self.assertIn(f"Model: {shown}", card["text"])
            self.assert_read(self.tap(card), dest)
            self.assertIn(f"Model: {shown}", self.tg.texts()[-1])
            self.assertNotIn(SENSITIVE, card["text"] + self.tg.texts()[-1])
