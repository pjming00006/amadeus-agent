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


class CliTest(unittest.TestCase):
    def invoke(self, *args):
        tool = support.load_tool("agent-capabilities")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["agent-capabilities", *args]), redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(host_config, "load", return_value={"settings": {
                    "deepseek_turn_timeout_minutes": "45", "opaque": SENSITIVE}}), \
                mock.patch.object(model_gateway, "client", return_value={
                    "aliases": {"deepseek-pro": SENSITIVE},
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
        self.assertNotIn("image_input", data["available_tools"]["value"])
        self.assertEqual(trace.kwargs["destinations"], ["deepseek-pro"])

    def test_cli_managed_unknowns_and_distinct_logins(self):
        code, text, _, _ = self.invoke()
        self.assertEqual(code, 0)
        reports = {d["destination"]["id"]: d for d in json.loads(text)}
        self.assertEqual(set(reports), {"claude-main", "claude-alt", "codex-main", "codex-alt",
                                        "deepseek-flash", "deepseek-pro", "local"})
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
                         "unknown")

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

    def test_work_switch_to_legacy_pro_binding_and_click_reads_current(self):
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

    def test_gateway_fallback_uses_its_own_binding_and_default_alias(self):
        self.use_config({"deepseek_model_alias": "deepseek-pro"})
        self.dispatch("/new claude", chat=42)

        def limited(agent, *args, **kwargs):
            if agent == "claude":
                return None, None, {"resets": "later"}
            return self.fake_agent(agent, *args, **kwargs)

        with mock.patch.object(tb, "fallback_agents", return_value=["deepseek"]), \
                mock.patch.object(tb, "run_agent", side_effect=limited) as attempt:
            self.dispatch("hello", chat=42)
            self.dispatch("", chat=42, command="fallback", agent="deepseek")
        self.assertEqual(attempt.call_args.kwargs["account"], "main")  # adapter sentinel
        self.assertEqual(self.state["42"]["agent"], "deepseek")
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
        self.assertIn("Model: Unknown", text)
        self.assertIn("Account: Gateway binding", text)
        self.assertNotIn(SENSITIVE, text)
        self.assertIsNone(caps.selected("deepseek", "main", None, host_config.load()).destination.id)

    def test_read_projection_does_not_borrow_legacy_work(self):
        report = caps.selected("deepseek", "alt", "deepseek-pro", {})
        self.assertEqual(report.destination.id, "deepseek-pro")
        self.assertIsNone(report.destination.account)
