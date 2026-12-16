"""Offline command and Telegram button paths for the read-only provider reports."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
import io
import os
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
from chat import turn_core as tb
from gateway import model_gateway
from tracing import tracing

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
            try:
                code = tool.main()
            except SystemExit as exc:
                code = exc.code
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
        self.assertEqual(data["model_context_limit_tokens"]["value"], 262_143)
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
        self.assertEqual(set(reports), {"claude-main", "claude-alt", "codex-main", "codex-alt",
                                        "deepseek-flash", "deepseek-pro", "local", "local-qwen", "local-luna",
                                        "local-deepseek-flash", "local-deepseek-pro"})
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

    def test_local_id_follows_the_host_model(self):
        for default in ("local-qwen", "luna", "deepseek-pro", SENSITIVE):
            with self.subTest(default=default):
                code, text, _, _ = self.invoke("local", local_model_alias=default)
                self.assertEqual(code, 0)
                report = json.loads(text)
                self.assertEqual(report["destination"], {
                    "id": "local", "provider": "local", "account": None, "alias": None,
                })
                self.assertEqual(report["observed_model_alias"], default if default != SENSITIVE else None)
                selected = caps.selected("local", None, None, {"settings": {"local_model_alias": default}})
                self.assertEqual(report["destination"], asdict(selected.destination))
                self.assertEqual(report["observed_model_alias"], selected.observed_model_alias)
                self.assertEqual(report["alias_source"], selected.alias_source)

    def test_codex_host_override_and_unallowlisted_alias(self):
        for setting, alias in (("gpt-6.2-sol", "gpt-6.2-sol"), (SENSITIVE, None)):
            with self.subTest(setting=setting):
                code, text, _, _ = self.invoke("codex-alt", codex_model=setting)
                self.assertEqual(code, 0)
                data = json.loads(text)
                self.assertEqual(data["alias_source"], "host_setting")
                self.assertEqual(data["observed_model_alias"], alias)
                self.assertIsNone(data["destination"]["alias"])

    def test_unknown_request_is_refused_without_echo(self):
        code, text, error, trace = self.invoke(SENSITIVE)
        self.assertEqual((code, text), (2, ""))
        self.assertIn("agent-capabilities: error: unknown or ambiguous profile", error)
        self.assertEqual(trace.args[-2:], ("refused", "unknown_destination"))

    def test_report_failure_is_traced_without_exposing_exception_text(self):
        for module, function in ((caps, "describe"), (json, "dumps")):
            with self.subTest(function=function), mock.patch.object(
                module, function, side_effect=ValueError(SENSITIVE)
            ):
                code, text, error, trace = self.invoke("deepseek-pro")
                self.assertEqual((code, text), (1, ""))
                self.assertEqual(error, "agent-capabilities: could not generate the report\n")
                self.assertEqual(trace, mock.call("agent-capabilities", "capabilities.read", "error", "report_failed"))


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
        import telegram_bot

        tap = {"id": "a", "from": {"id": user}, "message": msg(card["text"], [card["buttons"]]), "data": TAP}
        with mock.patch.object(handler, "queue_for_bridge", return_value=None) as queue, \
                mock.patch.object(telegram_bot, "answer_callback"), mock.patch.object(handler, "observe_group"):
            telegram_bot.handle_callback_query(tap, {})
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

    def test_no_chain_checks_local_and_both_deepseek_aliases_from_claude(self):
        self.use_config({"deepseek_model_alias": "deepseek-flash", "local_model_alias": "local-qwen"})
        self.dispatch("/new claude-main", chat=42)
        client = {"aliases": dict.fromkeys(("deepseek-flash", "deepseek-pro", "local-qwen")),
                  "api_key": SENSITIVE, "base_url": SENSITIVE}
        with mock.patch.object(model_gateway, "client", return_value=client), \
                mock.patch.object(tb, "chat_agents", return_value=["claude", "codex", "deepseek", "local"]), \
                mock.patch.object(tb.job_routes, "ui_chain", return_value=None), \
                mock.patch.object(tb.accounts, "logged_in", side_effect=lambda agent, account, root=None, model=None:
                                  agent != "local" and model != "deepseek-flash") as check, \
                mock.patch.object(tb, "agent_features", return_value=set()), \
                mock.patch("chat.bridge_controls.threading", SimpleNamespace(
                    Thread=lambda target, args, **_: mock.Mock(start=lambda: target(*args)))):
            self.dispatch("/agent", chat=42)
        check.assert_any_call("deepseek", "main", tb.job_routes.RA_ROOT, model="deepseek-flash")
        check.assert_any_call("deepseek", "main", tb.job_routes.RA_ROOT, model="deepseek-pro")
        check.assert_any_call("local", "main", tb.job_routes.RA_ROOT)
        check.assert_any_call("local", "main", tb.job_routes.RA_ROOT, model="local-qwen")
        text = self.tg.texts()[-1]
        self.assertIn("▶ claude-main · Ready", text)
        self.assertIn("deepseek-flash · Unavailable\ndeepseek-pro · Ready", text)
        self.assertIn("local · Unavailable", text)

    def test_manual_launch_keeps_saved_gateway_directory_and_new_bindings(self):
        for dirname in (".codex-deepseek-alt", ".claude-alt", ".codex-alt"):
            (self.tmp / dirname).mkdir()
        self.state["42"] = {"agent": "deepseek", "account": "alt", "model": "deepseek-pro",
                            "session": "legacy-session"}
        launches = []

        def popen(argv, *, env, **kwargs):
            launches.append((env, argv[-1]))
            return SimpleNamespace(returncode=0)

        def collect(*args):
            env, resumed = launches[-1]
            reply = {"session_id": resumed or f"session-{len(launches)}", "text": "Reply", "error": None}
            return json.dumps(reply), "", False

        def assert_launch(provider, account, dirname, session, alias=None):
            env, resumed = launches[-1]
            self.assertEqual((env["RA_AGENT"], env["RA_ACCOUNT"], resumed, env.get("RA_MODEL")),
                             (provider, account, session, alias))
            self.assertEqual(env["RA_ACCOUNT_DIR"], str(self.tmp / dirname))
            if account == "alt":
                var = "CLAUDE_CONFIG_DIR" if provider == "claude" else "CODEX_HOME"
                self.assertEqual(env[var], env["RA_ACCOUNT_DIR"])
            else:
                self.assertNotIn("CODEX_HOME", env)  # local_home consumes RA_ACCOUNT_DIR

        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}), \
                mock.patch.object(tb, "run_agent", REAL_RUN_AGENT), \
                mock.patch.object(tb.accounts.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(tb.turn_record, "started", return_value=None), \
                mock.patch.object(tb.turn_record, "kill_strays"), \
                mock.patch.object(tb.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(tb, "collect", side_effect=collect):
            self.dispatch("resume", chat=42)
            assert_launch("deepseek", "alt", ".codex-deepseek-alt", "legacy-session", "deepseek-pro")
            old_reply = self.tg.sent[-1]["ids"][-1]
            card = self.agent_card()
            self.assert_read(self.tap(card), "deepseek-pro")
            self.assertIn("Profile: deepseek-pro", self.tg.texts()[-1])
            self.dispatch("/new claude-alt -- hello", chat=42)
            assert_launch("claude", "alt", ".claude-alt", "")
            self.dispatch("/chats 2", chat=42)
            self.dispatch("resume via menu", chat=42)
            assert_launch("deepseek", "alt", ".codex-deepseek-alt", "legacy-session", "deepseek-pro")
            self.dispatch("/new codex-alt -- hello", chat=42)
            assert_launch("codex", "alt", ".codex-alt", "")
            self.dispatch("resume via reply", chat=42,
                          reply_to={"from": "bot", "text": "Reply", "message_id": old_reply})
            assert_launch("deepseek", "alt", ".codex-deepseek-alt", "legacy-session", "deepseek-pro")
            for cmd, alias in (("/new deepseek-flash", "deepseek-flash"),
                               ("/new deepseek-pro", "deepseek-pro")):
                self.dispatch("/new claude-alt", chat=42)
                self.dispatch(cmd + " -- hello", chat=42)
                assert_launch("deepseek", "main", ".codex-deepseek", "", alias)
            self.state["42"] = {"agent": "deepseek", "account": "alt", "model": "deepseek-pro", "session": None}
            self.dispatch("start from an empty legacy selection", chat=42)
            assert_launch("deepseek", "main", ".codex-deepseek", "", "deepseek-pro")

    def test_old_button_reads_legacy_gateway_binding_after_chat_changes(self):
        work = self.tmp / "alt"
        work.mkdir()
        with mock.patch.object(tb.accounts, "config_dir", return_value=work):
            self.dispatch("/new claude-alt", chat=42)
        card = self.agent_card()
        self.assertIn("claude-alt", card["text"])
        self.assert_read(self.tap(card), "claude-alt")
        self.assertIn("Profile: claude-alt", self.tg.texts()[-1])
        # The legacy Personal spelling selects the same shared credential from a Work chat.
        self.dispatch("/new deepseek-pro", chat=42)
        self.assertEqual(self.state["42"]["profile_id"], "deepseek-pro")
        # The old button reads the live selection, including the stored compatibility account.
        trace = self.tap(card)
        self.assert_read(trace, "deepseek-pro")
        text = self.tg.texts()[-1]
        self.assertIn("Profile: deepseek-pro", text)
        self.assertIn("Model: deepseek-pro", text)
        self.assertNotIn("main", text)
        self.assertIn("Profile: deepseek-pro\n", self.agent_card()["text"])

    def test_personal_gateway_fallback_launch_and_capability_trace(self):
        self.use_config({"deepseek_model_alias": "deepseek-pro"})
        self.dispatch("/new claude-main", chat=42)

        def run(agent, *args, **kwargs):
            if agent == "claude":
                return None, None, {"resets": "later", "safe_retry": "quota"}
            return REAL_RUN_AGENT(agent, *args, **kwargs)

        def start(agent, account, session, extra, *args, **kwargs):
            env = tb.accounts.env(agent, account)
            self.assertEqual(env["RA_ACCOUNT"], "main")  # adapter sentinel
            self.assertNotIn("CODEX_HOME", env)
            self.assertEqual(extra["RA_MODEL"], "deepseek-pro")
            return SimpleNamespace(returncode=0)

        reply = json.dumps({"session_id": "pro-1", "text": "Pro reply", "error": None, "metrics": {"model": "deepseek-pro"}})
        with mock.patch.object(tb.accounts, "logged_in", return_value=True), \
                mock.patch.object(tb.host_config, "chat_fallback", return_value=["deepseek"]), \
                mock.patch.object(tb, "run_agent", side_effect=run), \
                mock.patch.object(tb.accounts, "start_chat", side_effect=start) as launch, \
                mock.patch.object(tb.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(tb.turn_record, "kill_strays"), \
                mock.patch.object(tb, "collect", return_value=(reply, "", False)):
            self.dispatch("hello", chat=42)  # the limit switches to the next profile by itself
        launch.assert_called_once()
        self.assertEqual(self.state["42"]["profile_id"], "deepseek-pro")
        event, = [json.loads(line) for path in (self.tmp / "traces/turns").glob("*.jsonl")
                  for line in path.read_text().splitlines() if json.loads(line).get("type") == "turn"]
        self.assertEqual((event["provider"], event["model"], event["fallback"]), ("deepseek", "deepseek-pro", True))
        attempt_id = launch.call_args.args[3]["RA_ATTEMPT_ID"]
        self.assertTrue(tracing.valid_trace_id(attempt_id))
        self.assertEqual((event["destination_id"], event["account"], event["attempt_id"]),
                         ("deepseek-pro", None, attempt_id))
        self.assert_read(self.tap(self.agent_card()), "deepseek-pro")
        self.assertIn("Profile: deepseek-pro", self.tg.texts()[-1])

    def test_saved_gateway_work_falls_back_to_claude_work(self):
        """The fallback carries the conversation's turns from the transcript store (none here), never the chat-state
        history (tests/test_chat_fallback.py has the carried turns) or a saved previous_summary."""
        self.state["42"] = {
            "agent": "deepseek", "account": "alt", "session": "saved-session",
            "history": [{"role": "user", "text": "Earlier Work message"}],
            "previous_summary": "Work conversation summary",
        }
        gateway_result = json.dumps({"error": "Gateway offline", "unavailable": "Gateway offline", "safe_retry": "capacity"})
        claude_result = json.dumps({"session_id": "claude-alt-session", "text": "Work reply"})

        with mock.patch.object(tb.chat_selection, "check_work_dir"), \
                mock.patch.object(tb.host_config, "chat_fallback", return_value=["claude"]), \
                mock.patch.object(tb.accounts, "logged_in", return_value=True) as ready, \
                mock.patch.object(tb, "run_agent", REAL_RUN_AGENT), \
                mock.patch.object(tb.accounts, "start_chat", side_effect=lambda *a, **kw:
                                  SimpleNamespace(returncode=0)) as launch, \
                mock.patch.object(tb.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(tb.turn_record, "kill_strays"), \
                mock.patch.object(tb, "collect", side_effect=[(gateway_result, "", False),
                                                              (claude_result, "", False)]) as collect:
            self.dispatch("Unanswered Work message", chat=42)

        ready.assert_called_with("claude", "alt", tb.job_routes.RA_ROOT)
        self.assertEqual([call.args[:3] for call in launch.call_args_list],
                         [("deepseek", "alt", "saved-session"), ("claude", "alt", None)])
        prompts = [call.args[1] for call in collect.call_args_list]  # the gateway try, then claude-alt
        self.assertEqual(len(prompts), 2)
        self.assertIn("Unanswered Work message", prompts[-1])
        for prompt in prompts:
            self.assertNotIn("Work conversation summary", prompt)
        self.assertNotIn("Earlier Work message", prompts[-1])
        self.assertEqual(self.state["42"]["profile_id"], "claude-alt")

    def test_unknown_alias_and_disallowed_or_mislabeled_taps(self):
        self.use_config({"deepseek_model_alias": SENSITIVE})
        self.state["42"] = {"agent": "deepseek", "account": "main"}
        card = {"text": "🤖 Agents", "buttons": [("View Capabilities", TAP)]}
        self.assertIsNone(self.tap(card, user=9))
        self.assertIsNone(self.tap(dict(card, buttons=[("Continue", TAP)])))
        self.assert_read(self.tap(card), "deepseek-flash")
        text = self.tg.texts()[-1]
        self.assertIn("Profile: deepseek-flash", text)
        self.assertNotIn(SENSITIVE, text)
        self.assertIsNone(caps.selected("deepseek", "main", None, host_config.load()).destination.id)

    def test_empty_legacy_gateway_selection_uses_the_profile_gateway_login(self):
        self.state["42"] = {"agent": "deepseek", "account": "alt", "model": "deepseek-pro"}
        card = self.agent_card()
        self.assertIn("Login: Gateway", card["text"])
        self.assert_read(self.tap(card), "deepseek-pro")
        self.assertIn("Model: deepseek-pro", self.tg.texts()[-1])

    def test_gateway_availability_uses_the_selected_alias_setup(self):
        self.use_config({"deepseek_model_alias": "deepseek-flash"})
        self.dispatch("/new deepseek-pro", chat=42)
        for error, label in ((None, "Configured"), (SENSITIVE, "Setup required")):
            with self.subTest(label=label), mock.patch.object(model_gateway, "client", return_value={
                "aliases": {"deepseek-flash": None, "deepseek-pro": error},
                "base_url": SENSITIVE, "api_key": SENSITIVE, "context_windows": {"deepseek-pro": 262_144},
            }):
                card = self.agent_card()
                self.assertIn("Profile: deepseek-pro", card["text"])
                self.assert_read(self.tap(card), "deepseek-pro")
                text = self.tg.texts()[-1]
                self.assertIn(f"Gateway setup: {label}", text)
                self.assertIn("CLI context window: " + ("Unavailable · configured " if error else "") + "262,144 tokens",
                              text)
                self.assertNotIn(SENSITIVE, text)

    def test_codex_model_source_through_button(self):
        (self.tmp / ".codex-alt").mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            self.dispatch("/new codex-alt", chat=42)
        for setting, shown in ((None, "CLI-managed"), ("gpt-6.2-sol", "gpt-6.2-sol (host setting)"),
                               (SENSITIVE, "Unknown (host setting)")):
            self.use_config({"codex_model": setting})
            card = self.agent_card()
            self.assert_read(self.tap(card), "codex-alt")
            self.assertIn(f"Model: {shown}", self.tg.texts()[-1])
            self.assertNotIn(SENSITIVE, card["text"] + self.tg.texts()[-1])
