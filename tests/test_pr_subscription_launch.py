"""Subscription turns through the real bridge and provider adapters, with fake external CLIs."""

import json
import os
import time
import tomllib
import unittest
from unittest import mock

from test_local_provider import GatewayChatHarness, HAVE_SHELL
from chat import turn_core as bridge
from tracing import tracing, turn_record


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq")
class SubscriptionLaunchTest(GatewayChatHarness):
    def setUp(self):
        super().setUp()
        config = self.tmp / "config.json"
        config.write_text(json.dumps({"settings": {"tool_trace": "off", "codex_model": "chat-model",
                                                    "codex_review_model": "review-model"}}))
        self.enterContext(mock.patch.dict(os.environ, HOME=str(self.tmp), PATH=f"{self.bin}:/usr/bin:/bin",
                                          RA_CONFIG=str(config), RA_GATEWAY_CLIENT_FILE=str(self.tmp / "client.json"),
                                          RA_GPU_TOOL=str(self.gpu)))
        self.events([{"type": "thread.started", "thread_id": "saved"},
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "NO_UPDATE"}},
                     {"type": "turn.completed"}])
        for cli in ("codex", "claude"):
            self.fake(cli, r'''
printf '%s\n' "$@" >"$HOME/args"
printf '%s\n' "$RA_READONLY" "$RA_TASK_KIND" "$RA_TRACE_ID" "${RA_TASK_ID:-}" "$CODEX_EXEC_SERVER_URL" >"$HOME/env"
cat >"$HOME/stdin"
if [ -f "$HOME/failure" ]; then cat "$HOME/failure" >&2; exit 1; fi
if [ "${0##*/}" = claude ]; then
  if [ -f "$HOME/result" ]; then cat "$HOME/result"; exit 1; fi
  echo '{"type":"result","session_id":"saved","is_error":false,"result":"ok"}'
else
  cat "$HOME/events"
fi
''')
        self.record = self.enterContext(mock.patch.object(turn_record, "record", return_value=None))
        self.enterContext(mock.patch.object(turn_record, "kill_strays"))
        self.enterContext(mock.patch.object(bridge, "instructions", return_value=""))
        self.needs_gpu = self.enterContext(mock.patch.object(bridge.gpu_wake, "needs_gpu", return_value=False))
        self.append = self.enterContext(mock.patch.object(tracing, "append"))
        self.trace_id = tracing.new_trace_id()

    def launch(self, agent, *, entry="prsub", model=None):
        self.trace = {"trace_id": self.trace_id, "entry": entry}
        session, reply, limit = bridge.run_agent(agent, "saved", "untrusted text", account="main",
                                                 trace=self.trace, task_kind="prsub", model=model,
                                                 sandbox="danger-full-access")
        self.assertEqual(self.record.call_args.args[0], "prsub")
        self.assertIsNone(self.record.call_args.args[-1])  # no grant on the provider process
        if session:
            self.assertIsNone(limit)
            self.assertIn("untrusted text", (self.tmp / "stdin").read_text())
            env = (self.tmp / "env").read_text().splitlines()
            self.assertEqual(env[:4], ["1", "prsub", self.trace_id, ""])
            if agent != "claude":
                self.assertEqual(env[-1], "none")
                self.assertEqual(self.append.call_args.args[1]["sandbox"], "read-only")
        return session, reply, limit

    def test_codex_resume_and_gateway_ignore_permissions_and_user_config(self):
        for agent, model in (("codex", None), ("local", "luna")):
            with self.subTest(agent=agent):
                directory = self.tmp / (".codex" if agent == "codex" else ".codex-local")
                directory.mkdir()
                (directory / "config.toml").write_text('[mcp_servers.write]\ncommand = "can-write"\n')
                self.assertIsNotNone(self.launch(agent, model=model)[0])
                args = self.args()
                self.assertEqual(args[-3:], ["resume", "saved", "-"])
                self.assertEqual(args[args.index("-m") + 1], model or "chat-model")
                self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
                self.assertNotIn("danger-full-access", args)
                self.assertNotIn("--add-dir", args)
                for flag in ("--ignore-user-config", "--ignore-rules", 'approval_policy="never"',
                             "features.shell_tool=false", "features.multi_agent=false", "features.apps=false",
                             "features.plugins=false", "features.code_mode=false"):
                    self.assertLess(args.index(flag), args.index("resume"))
                if agent == "local":
                    table = next(a for a in args if a.startswith("model_providers.ra-gateway="))
                    self.assertEqual(tomllib.loads(table)["model_providers"]["ra-gateway"]["base_url"], self.gateway)

    def claude_login(self):
        config = self.tmp / ".claude"
        config.mkdir()
        (config / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "subscriptionType": "pro", "accessToken": "test", "scopes": ["user:inference"],
            "expiresAt": int((time.time() + 3600) * 1000)}}))

    def test_claude_decision_has_no_bash_mcp_hooks_or_review_model(self):
        self.claude_login()
        self.assertEqual(self.launch("claude", entry="jobfail")[:2], ("saved", "ok"))
        args = self.args()
        self.assertEqual(args[args.index("--resume") + 1], "saved")
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--strict-mcp-config", args)
        self.assertIn("--safe-mode", args)
        self.assertNotIn("--allowedTools", args)
        self.assertNotIn("--model", args)
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertTrue(settings["disableAllHooks"] and settings["disableClaudeAiConnectors"])

    def test_native_resume_errors_report_session_gone_only_for_a_missing_session(self):
        self.claude_login()
        for agent, error in (("codex", "Error: no rollout found for thread id saved"),
                             ("local", "Error: no rollout found"),
                             ("claude", "No conversation found with session ID: saved")):
            with self.subTest(agent=agent):
                (self.tmp / "failure").write_text(error)
                self.assertIsNone(self.launch(agent, model="luna" if agent == "local" else None)[0])
                self.assertEqual((self.trace["outcome"], self.trace["reason"]), ("error", "session_gone"))
        (self.tmp / "failure").unlink()
        (self.tmp / "result").write_text(json.dumps({"type": "result", "subtype": "error_during_execution",
            "is_error": True, "errors": ["No conversation found with session ID: saved"]}))
        self.launch("claude", entry="jobfail")
        self.assertEqual(self.trace["reason"], "session_gone")
        self.events([{"type": "turn.failed", "error": {"message": "service unavailable"}}])
        self.launch("codex")
        self.assertEqual(self.trace["reason"], "provider_error")

    def test_codex_fresh_thread_cannot_replace_missing_resume(self):
        self.events([{"type": "thread.started", "thread_id": "different"}, {"type": "turn.completed"}])
        self.assertIsNone(self.launch("codex")[0])
        self.assertEqual(self.trace["reason"], "session_gone")

    def test_cold_gpu_checks_readiness_without_sending_a_warming_notice(self):
        self.needs_gpu.return_value = True
        for ready in (True, False):
            trace = {"trace_id": self.trace_id, "entry": "prsub"}
            start = (0, {"result": "healthy"}) if ready else (1, {"result": "timeout"})
            with self.subTest(ready=ready), mock.patch.object(bridge, "NOTICES", platform="telegram") as notices, \
                    mock.patch.object(bridge.gpu_wake, "ra_gpu", side_effect=[(0, {"state": "stopped"}), start]) as gpu:
                self.record.reset_mock()
                _, reply, limit = bridge.run_agent("local", "saved", "untrusted text", chat_id="42", account="main",
                                                   trace=trace, task_kind="prsub", model="local-qwen")
                self.assertEqual([call.args[0][0] for call in gpu.call_args_list], ["status", "start"])
                self.assertTrue(all(call.args[1] == self.trace_id for call in gpu.call_args_list))
                notices.send_text.assert_not_called()
                if ready:
                    self.assertEqual((reply, limit), ("NO_UPDATE", None))
                    self.record.assert_called_once()
                else:
                    self.assertTrue(limit["unavailable"])
                    self.assertEqual(trace["reason"], "unavailable")
                    self.record.assert_not_called()

    def test_no_launch_without_verified_controls_or_root_record(self):
        self.assertIsNone(self.launch("claude")[0])  # unmanaged hooks cannot be established
        self.assertFalse((self.tmp / "args").exists())
        self.record.return_value = "unavailable"
        self.assertIsNone(self.launch("codex")[0])
        self.assertFalse((self.tmp / "args").exists())

    def test_missing_adapter_control_never_starts_ordinary_chat(self):
        (self.tmp / "lib").symlink_to(bridge.RA_ROOT / "lib")
        adapter = self.tmp / "providers" / "other"
        adapter.mkdir(parents=True)
        (adapter / "provider.sh").write_text('provider_chat() { cat >"$HOME/stdin"; }\n')
        with mock.patch.object(bridge, "RA_ROOT", self.tmp):
            self.assertIsNone(self.launch("other")[0])
        self.assertFalse((self.tmp / "stdin").exists())
