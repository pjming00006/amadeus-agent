"""Offline tests for the usage-limit fallback: provider limit detection (claude, codex),
the codex JSONL parser and flags, the bridge's automatic profile switch + history handoff, and the
wake-bot Lambda refusing the old usage-limit card's Continue with / Wait buttons as out of date.

Provider tests run the real provider.sh functions with bash + jq and a fake `codex`
on PATH; nothing talks to a real agent, AWS or Telegram.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import time
import types
import unittest
from unittest import mock

import support
import task_alerts
from support import ROOT, FakeTelegram, notice_sender

support.stub_boto3()
from chat import chat_handoff, chat_turn, turn_core as tb  # noqa: E402
from chat.chat_turn import set_current_turn  # noqa: E402
from tracing import tracing  # noqa: E402

USER = "42"
HAVE_SHELL = bool(shutil.which("bash") and shutil.which("jq"))


def provider_call(provider, snippet, stdin="", env=None, *, expected_rc=0):
    script = (f". '{ROOT}/host/lib/common.sh'; . '{ROOT}/host/providers/{provider}/provider.sh'; "
              f"{support.STDLIB_PYTHON}{snippet}")
    p = subprocess.run(["bash", "-c", "set -euo pipefail; " + script], input=stdin, capture_output=True,
                       text=True, env=dict(os.environ, **(env or {})), timeout=30)
    if p.returncode != expected_rc:
        raise AssertionError(f"exit {p.returncode}: {p.stderr}")
    return json.loads(p.stdout.strip().splitlines()[-1])


CODE_MODE_ERROR = {"type": "item.completed", "item": {
    "id": "item_0", "type": "error",
    "message": "Code Mode is unavailable because failed to spawn code-mode host "
               "/srv/agent/home/.local/bin/codex-code-mode-host: host executable was not found."}}


def without_metrics(reply):
    """The provider_chat line minus "metrics" (tests/test_tracing.py checks those)."""
    return {k: v for k, v in reply.items() if k != "metrics"}


def jsonl(*events):
    return "".join(json.dumps(e) + "\n" for e in events)


CLAUDE_INIT = {"type": "system", "subtype": "init", "session_id": "claude-thread"}
CLAUDE_LIMIT = {"type": "result", "subtype": "success", "is_error": True, "permission_denials": [],
                "result": "You've hit your 5-hour limit · resets 9pm (UTC)", "session_id": "claude-thread",
                "num_turns": 1, "usage": {"input_tokens": 0, "output_tokens": 0}, "modelUsage": {}}
CLAUDE_LIMIT_UNQUALIFIED = CLAUDE_LIMIT | {"result": "You've hit your limit · resets 9pm (UTC)"}
CLAUDE_WORK_LIMIT = CLAUDE_LIMIT | {
    "result": "You've hit your team's pooled group budget · resets Mon 9pm (UTC) · ask your admin for a higher limit"}
CLAUDE_RATE_STATUS = {"type": "rate_limit_event", "session_id": "claude-thread",
                      "rate_limit_info": {"status": "rejected", "resetsAt": 1796770800}}
CLAUDE_EXTRA_STATUS = {"type": "system", "subtype": "session_state_changed", "state": "idle",
                       "session_id": "claude-thread"}
CLAUDE_OAUTH = 'API Error: 401 {"type":"error","error":{"type":"authentication_error","message":"OAuth token has expired."}}'
GATEWAY_ADMISSION_REFUSAL = ('unexpected status 503 Service Unavailable: '
                             '{"detail":{"error":"model budget unavailable","by":"ra-gateway"}}')
ROUTE_ENV = {"RA_ORDERED_ROUTE": "1", "RA_UNATTENDED_ROUTE": "1"}


def claude_assistant(text, error=None, **extra):
    return {"type": "assistant", "parent_tool_use_id": None, "error": error,
            "message": {"content": [{"type": "text", "text": text}]}, **extra}


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class EventReaderTest(unittest.TestCase):
    def test_reader_failure_after_a_rejection_blocks_replay(self):
        # Exit 1 can normally carry safe_retry. Simulate the reader failing after writing a valid prefix.
        fail_reader = 'python3() { command python3 "$@"; [[ "$2" != -c ]]; }; '
        failure = {"type": "turn.failed", "error": {"message": "Quota exceeded. Check your plan and billing details."}}
        for provider, command, event in (("claude", "claude_chat_json", CLAUDE_LIMIT),
                                         ("codex", "codex_parse '' 1 ''", failure)):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as tmp:
                env = ROUTE_ENV | {"RA_TRACES": tmp}
                stream = jsonl(event)
                self.assertEqual(provider_call(provider, command, stream, env)["safe_retry"], "quota")
                parsed = provider_call(provider, fail_reader + command, stream, env, expected_rc=1)
                self.assertNotIn("safe_retry", parsed)
                parsed = provider_call(provider, r"{ cat; printf '\xff'; } | " + command, stream, env)
                self.assertNotIn("safe_retry", parsed)


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class ClaudeLimitTest(unittest.TestCase):
    def parse(self, out):
        return provider_call("claude", "claude_chat_json", json.dumps(out))

    def test_five_hour_limit(self):
        r = self.parse({"session_id": "s1", "is_error": True,
                        "result": "You've hit your 5-hour limit · resets 9pm (UTC)"})
        self.assertTrue(r["limited"])
        self.assertEqual(r["resets"], "9pm (UTC)")
        self.assertEqual(r["session_id"], "s1")
        self.assertTrue(r["error"])

    def test_weekly_limit_case_insensitive(self):
        r = self.parse({"session_id": "s1", "is_error": True,
                        "result": "YOU'VE HIT YOUR WEEKLY LIMIT · RESETS Mon 9pm (UTC)"})
        self.assertTrue(r["limited"])
        self.assertEqual(r["resets"], "Mon 9pm (UTC)")

    def test_other_errors_and_success_are_not_limits(self):
        r = self.parse({"session_id": "s1", "is_error": True, "result": "API Error: 500"})
        self.assertNotIn("limited", r)
        r = self.parse({"session_id": "s1", "is_error": False, "result": "You hit your limit, said the user"})
        self.assertEqual((r["error"], r["text"]), (None, "You hit your limit, said the user"))
        self.assertNotIn("limited", r)

    def test_model_refusal_keeps_guidance_when_replay_is_unverified(self):
        refusal = CLAUDE_LIMIT | {"result": "There's an issue with the selected model (sonnet)."}
        env = ROUTE_ENV | {"RA_MODEL": "sonnet"}
        for before, retry in (([CLAUDE_INIT], "model_refused"),
                              ([CLAUDE_INIT, claude_assistant("Already produced output")], None)):
            r = provider_call("claude", "claude_chat_json", jsonl(*before, refusal), env)
            self.assertTrue(r["model_refused"])
            self.assertEqual(r.get("safe_retry"), retry)
            self.assertEqual(r["error"], "This account can't use model sonnet. Change or retire the profile.")
            self.assertEqual(tracing.reply_outcome(json.dumps(r), bool(retry)), ("error", "model_refused"))
        self.assertIn("can't use model sonnet", tb.profile_error("calt-sonnet", "model_refused", "sonnet"))

    def test_ordered_quota_replay_requires_no_tool_or_task_events(self):
        oauth = claude_assistant(CLAUDE_OAUTH, "authentication_failed")
        terminal = CLAUDE_LIMIT | {"result": CLAUDE_OAUTH}
        capacity = 'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'
        status = (CLAUDE_INIT, CLAUDE_RATE_STATUS)
        for stream, expected in (
            (jsonl(*status, CLAUDE_LIMIT), "quota"),
            (jsonl(*status) + "\n \t\n" + jsonl(CLAUDE_LIMIT), "quota"),
            (jsonl(*status, CLAUDE_LIMIT) + '{"type":', None),
            (jsonl(*status, CLAUDE_LIMIT_UNQUALIFIED), "quota"),
            (jsonl(*status, CLAUDE_EXTRA_STATUS, CLAUDE_WORK_LIMIT), "quota"),
            (jsonl(*status, CLAUDE_WORK_LIMIT, CLAUDE_EXTRA_STATUS), "quota"),
            (jsonl(CLAUDE_INIT, {"type": "new_status", "status": "ready"},
                   CLAUDE_RATE_STATUS | {"rate_limit_info": {"status": "new_status"}},
                   CLAUDE_LIMIT | {"result": "You've hit your org's monthly spend limit."}), "quota"),
            (jsonl(*status, {"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 2,
                            "retry_delay_ms": 500, "error_status": 429, "error": "rate_limit"}, CLAUDE_LIMIT), "quota"),
            (jsonl(*status, claude_assistant("New provider quota wording", "rate_limit", is_api_error_message=True),
                   CLAUDE_LIMIT | {"result": "New provider quota wording"}), "quota"),
            (jsonl(*status, CLAUDE_LIMIT | {"result": None, "subtype": "error_during_execution"}), "quota"),
            (jsonl(*status, CLAUDE_RATE_STATUS | {"rate_limit_info": {"status": "allowed"}},
                   CLAUDE_LIMIT | {"result": None, "subtype": "error_during_execution"}), None),
            (jsonl(*status, CLAUDE_LIMIT | {"result": "Task output", "api_error_status": 429}), None),
            (jsonl(*status, oauth, claude_assistant(CLAUDE_LIMIT["result"], "rate_limit"), CLAUDE_LIMIT), "quota"),
            (jsonl(CLAUDE_INIT, {"type": "auth_status", "isAuthenticating": False, "output": []},
                   oauth, terminal), "auth"),
            (jsonl(CLAUDE_INIT, oauth, {"type": "result", "subtype": "error_during_execution",
                                     "is_error": True, "errors": [CLAUDE_OAUTH]}), "auth"),
            (jsonl(CLAUDE_INIT, claude_assistant(capacity, "server_error"), terminal | {"result": capacity}),
             "capacity"),
            (jsonl(*status, terminal | {"result": "API Error: 500 Diagnostic mentioned 401"}), None),
            (jsonl(*status, terminal | {"subtype": "error_max_turns"}), None),
            (jsonl(*status, terminal | {"is_error": False}), None),
            (jsonl(*status, CLAUDE_LIMIT | {"usage": {"output_tokens": 1}}), None),
            (jsonl(*status, CLAUDE_LIMIT | {"modelUsage": {"model": {"outputTokens": 1}}}), None),
            (jsonl(*status, CLAUDE_LIMIT | {"structured_output": {"value": "Task output"}}), None),
            (jsonl(*status, CLAUDE_LIMIT | {"result": {"value": "Task output"}}), None),
            (jsonl(*status, CLAUDE_LIMIT | {"deferred_tool_use": {"name": "Bash"}}), None),
            (jsonl(*status) + "malformed event\n" + jsonl(CLAUDE_LIMIT), None),
            (jsonl(*status, False, CLAUDE_LIMIT), None),
            (jsonl(*status, CLAUDE_LIMIT, CLAUDE_LIMIT), None),
            (jsonl(*status, CLAUDE_LIMIT, {"type": "system", "subtype": "task_started"}), None),
            (jsonl(*status, CLAUDE_LIMIT, CLAUDE_EXTRA_STATUS | {"state": "running"}), None),
            (jsonl(*status, CLAUDE_LIMIT, CLAUDE_EXTRA_STATUS | {"content": "Task output"}), None),
            (jsonl(*status, CLAUDE_EXTRA_STATUS | {"state": "requires_action"}, CLAUDE_LIMIT), None),
        ):
            with self.subTest(stream=stream):
                parsed = provider_call("claude", "claude_chat_json", stream, ROUTE_ENV)
                self.assertEqual(parsed.get("safe_retry"), expected)
        for event in (
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
            {"type": "system", "subtype": "task_started"},
            {"type": "system", "subtype": "hook_started"},
            CLAUDE_EXTRA_STATUS | {"content": "Task output"},
            {"type": "new_status", "event": {"delta": {"type": "text_delta", "text": "Task output"}}},
            {"type": "tool_progress"},
            claude_assistant("Task finished"),
            claude_assistant("Task finished", "rate_limit"),
            claude_assistant(CLAUDE_OAUTH, "authentication_failed", aborted=True),
            claude_assistant(CLAUDE_OAUTH, "authentication_failed", agent_id="subagent"),
        ):
            with self.subTest(event=event):
                parsed = provider_call("claude", "claude_chat_json", jsonl(*status, event, CLAUDE_LIMIT), ROUTE_ENV)
                self.assertTrue(parsed["limited"])
                self.assertNotIn("safe_retry", parsed)

    def test_structured_usage_limit_can_supply_new_wording(self):
        message = "The account cannot start more requests today."
        assistant = claude_assistant(message, "rate_limit", is_api_error_message=True,
                                     api_error="usage_limit_reached")
        assistant["message"].update(stop_reason="stop_sequence", stop_sequence="", usage={"output_tokens": 0})
        terminal = CLAUDE_LIMIT | {"result": message, "terminal_reason": "api_error", "stop_reason": "stop_sequence"}
        for events, expected in (
            ((assistant, terminal), "quota"),
            ((terminal | {"api_error": "usage_limit_reached"},), "quota"),
            ((assistant, terminal | {"result": "Unrelated task output"}), None),
            ((assistant | {"is_api_error_message": False}, terminal), None),
            ((assistant, terminal | {"stop_reason": "max_tokens"}), None),
            ((assistant, terminal | {"usage": {"output_tokens": 2}}), None),
            ((assistant, claude_assistant("Task output"), terminal), None),
        ):
            with self.subTest(events=events):
                parsed = provider_call("claude", "claude_chat_json", jsonl(CLAUDE_INIT, *events), ROUTE_ENV)
                self.assertEqual(parsed.get("safe_retry"), expected)

    def test_terminal_activity_blocks_replay_without_separate_activity_events(self):
        for reason in ("aborted_tools", "hook_stopped", "stop_hook_prevented", "aborted_streaming"):
            with self.subTest(reason=reason):
                terminal = CLAUDE_LIMIT | {"result": None, "subtype": "error_during_execution",
                                           "terminal_reason": reason}
                parsed = provider_call("claude", "claude_chat_json",
                                       jsonl(CLAUDE_INIT, CLAUDE_RATE_STATUS, terminal), ROUTE_ENV)
                self.assertNotIn("safe_retry", parsed)

    def test_server_tool_usage_blocks_replay_without_tool_events(self):
        terminal = CLAUDE_WORK_LIMIT | {"api_error": "usage_limit_reached"}
        for usage, expected in (
            ({"usage": {"output_tokens": 0, "server_tool_use": {"web_search_requests": 1}}}, None),
            ({"usage": {"output_tokens": 0, "server_tool_use": {"web_fetch_requests": 1}}}, None),
            ({"modelUsage": {"model": {"outputTokens": 0, "webSearchRequests": 1}}}, None),
            ({"usage": {"output_tokens": 0, "server_tool_use": {"web_search_requests": 0}},
              "modelUsage": {"model": {"outputTokens": 0, "webSearchRequests": 0}}}, "quota"),
        ):
            with self.subTest(usage=usage):
                parsed = provider_call("claude", "claude_chat_json", jsonl(CLAUDE_INIT, terminal | usage), ROUTE_ENV)
                self.assertTrue(parsed["limited"])
                self.assertEqual(parsed.get("safe_retry"), expected)

    def test_unverified_ordered_failures_write_redacted_event_summaries(self):
        tool = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "private-command"}},
            {"type": "text", "text": "private assistant text"}]}}
        trace_id, attempt_id = "t_0123456789abcdef", "t_9876543210fedcba"
        with tempfile.TemporaryDirectory() as tmp:
            env = ROUTE_ENV | {"RA_TRACES": tmp, "RA_TRACE_ID": trace_id, "RA_ATTEMPT_ID": attempt_id}
            for terminal in (
                CLAUDE_WORK_LIMIT | {"result": CLAUDE_WORK_LIMIT["result"] + " · https://example.com/private"},
                CLAUDE_LIMIT | {"result": "private exception message"},
                CLAUDE_LIMIT | {"result": 'API Error: 401 {"type":"authentication_error","message":"private body"}'},
            ):
                parsed = provider_call("claude", "claude_chat_json",
                                       jsonl(CLAUDE_INIT, CLAUDE_RATE_STATUS, tool, terminal), env)
                self.assertNotIn("safe_retry", parsed)
                self.assertEqual(parsed["error"], terminal["result"])
            provider_call("claude", "claude_chat_json", jsonl(CLAUDE_INIT, CLAUDE_WORK_LIMIT), env)
            rows = [json.loads(line) for path in (pathlib.Path(tmp) / "turns").glob("*.jsonl")
                    for line in path.read_text().splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertNotIn("private", json.dumps(rows))
        for row in rows:
            self.assertEqual((row["action"], row["trace_id"], row["meta"]["attempt_id"]),
                             ("route.claude_rejection", trace_id, attempt_id))
            init, rate, assistant, result = row["meta"]["events"]
            self.assertEqual((init["type"], init["subtype"]), ("system", "init"))
            self.assertEqual(rate["rate_limit_info"], CLAUDE_RATE_STATUS["rate_limit_info"])
            self.assertEqual(assistant, {"type": "assistant", "tool_use_blocks": 1, "assistant_text_blocks": 1})
            self.assertTrue(result["is_error"])
            self.assertEqual(result["subtype"], "success")
        labels = [row["meta"]["events"][-1].get("rejection") for row in rows]
        self.assertEqual(labels, ["quota", None, "auth"])

    def test_redacted_summary_replaces_unknown_event_labels(self):
        stream = jsonl(
            {"type": "private_event", "subtype": "private_subtype"},
            {"type": "rate_limit_event", "rate_limit_info": {
                "status": "private_status", "resetsAt": "private_reset", "extra": "private_value",
            }},
            CLAUDE_LIMIT | {"api_error": "private_error", "terminal_reason": "private_reason"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            parsed = provider_call("claude", "claude_chat_json", stream, ROUTE_ENV | {"RA_TRACES": tmp})
            row, = [json.loads(line) for path in (pathlib.Path(tmp) / "turns").glob("*.jsonl")
                    for line in path.read_text().splitlines()]
        self.assertNotIn("safe_retry", parsed)
        self.assertNotIn("private", json.dumps(row))
        event, rate, result = row["meta"]["events"]
        self.assertEqual((event["type"], event["subtype"]), ("unknown", "unknown"))
        self.assertEqual(rate["rate_limit_info"], {"status": "unknown"})
        self.assertEqual((result["api_error"], result["terminal_reason"]), ("unknown", "unknown"))

    def test_abnormal_cli_exit_traces_an_otherwise_retryable_limit(self):
        trace_id, attempt_id = "t_0123456789abcdef", "t_9876543210fedcba"
        with tempfile.TemporaryDirectory() as tmp:
            env = ROUTE_ENV | {"RA_TRACES": tmp, "RA_TRACE_ID": trace_id, "RA_ATTEMPT_ID": attempt_id}
            stream = jsonl(CLAUDE_INIT, CLAUDE_RATE_STATUS, CLAUDE_LIMIT, CLAUDE_EXTRA_STATUS)
            normal = provider_call("claude", "claude_chat_json bash -c 'cat; exit 1'", stream, env, expected_rc=1)
            self.assertEqual(normal["safe_retry"], "quota")
            parsed = provider_call("claude", "claude_chat_json bash -c 'cat; exit 137'", stream, env, expected_rc=137)
            rows = [json.loads(line) for path in (pathlib.Path(tmp) / "turns").glob("*.jsonl")
                    for line in path.read_text().splitlines()]
        self.assertTrue(parsed["limited"])
        self.assertNotIn("safe_retry", parsed)
        row, = rows
        self.assertEqual((row["action"], row["trace_id"], row["meta"]["attempt_id"], row["meta"]["exit_code"]),
                         ("route.claude_rejection", trace_id, attempt_id, 137))
        self.assertEqual([event["type"] for event in row["meta"]["events"]],
                         ["system", "rate_limit_event", "result", "system"])

    def test_interactive_quota_remains_a_limit_and_auth_stays_a_provider_error(self):
        ordered = {"RA_ORDERED_ROUTE": "1", "RA_UNATTENDED_ROUTE": ""}
        parsed = provider_call("claude", "claude_chat_json", jsonl(CLAUDE_INIT, CLAUDE_RATE_STATUS, CLAUDE_LIMIT), ordered)
        self.assertEqual(tb.parse_reply("claude", 1, json.dumps(parsed), "")[2],
                         {"resets": "9pm (UTC)", "safe_retry": "quota"})
        parsed = provider_call("claude", "claude_chat_json", jsonl(CLAUDE_INIT, CLAUDE_LIMIT | {"result": CLAUDE_OAUTH}),
                               ordered)
        self.assertIsNone(tb.parse_reply("claude", 1, json.dumps(parsed), "")[2])

    def test_bridge_detects_limit_in_raw_stderr(self):
        _, reply, limit = tb.parse_reply("claude", 1, "", "You've hit your weekly limit · resets Mon 9pm (UTC)")
        self.assertIn("weekly limit", reply)
        self.assertEqual(limit, {"resets": "Mon 9pm (UTC)"})

    def test_bridge_detects_limit_in_structured_error_without_flag(self):
        out = json.dumps({"session_id": "s1", "text": "", "error": "You've hit your 5-hour limit · resets 9pm (UTC)"})
        _, _, limit = tb.parse_reply("claude", 1, out, "")
        self.assertEqual(limit, {"resets": "9pm (UTC)"})

    def test_bridge_reports_malformed_output_instead_of_raising(self):
        _, reply, limit = tb.parse_reply("claude", 1, "{not-json", "")
        self.assertIn("invalid JSON", reply)
        self.assertIsNone(limit)


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class CodexParserTest(unittest.TestCase):
    def parse(self, events, resume="", rc=0, stderr=""):
        return provider_call("codex", f"codex_parse '{resume}' {rc} '{stderr}'", events)

    def test_success_with_non_fatal_code_mode_error(self):
        r = self.parse(jsonl({"type": "thread.started", "thread_id": "t-1"}, CODE_MODE_ERROR,
                             {"type": "turn.started"},
                             {"type": "item.completed", "item": {"type": "agent_message", "text": "first"}},
                             {"type": "item.completed", "item": {"type": "agent_message", "text": "ok!"}},
                             {"type": "turn.completed", "usage": {"input_tokens": 1}}))
        self.assertEqual(without_metrics(r), {"session_id": "t-1", "text": "ok!", "error": None})

    def test_ordered_retry_requires_a_terminal_provider_rejection(self):
        def failure(message):
            return {"type": "turn.failed", "error": {"message": message}}

        init = {"type": "thread.started", "thread_id": "t-1"}
        unavailable = failure(GATEWAY_ADMISSION_REFUSAL)
        tool = {"type": "item.started", "item": {"type": "command_execution"}}
        generic = {"type": "error", "message": unavailable["error"]["message"]}
        for events, rc, stderr, expected in (
            (jsonl(init, generic, unavailable), 1, "", "capacity"),
            (jsonl(init) + "\n" + jsonl(unavailable), 1, "", None),
            (jsonl(init, unavailable) + '{"type":', 1, "", None),
            (jsonl(failure("Selected model is at capacity. Please try a different model.")), 1, "", "capacity"),
            (jsonl(failure(GATEWAY_ADMISSION_REFUSAL + ", url: https://example.invalid/v1/responses")), 1, "", "capacity"),
            (jsonl(failure("exceeded retry limit, last status: 503 Service Unavailable")), 1, "", None),
            (jsonl(init, failure("exceeded retry limit, last status: 429 Too Many Requests")), 1, "", "quota"),
            (jsonl(init, failure("You’ve hit your usage limit. Try again at 9:05 PM.")), 1, "", "quota"),
            (jsonl(init, failure("unexpected status 401 Unauthorized: OAuth token expired")), 1, "", "auth"),
            (jsonl(init, tool, unavailable), 1, "", None),
            (jsonl(init, {"type": "error", "message": "stream disconnected"}, unavailable), 1, "", None),
            (jsonl(init, unavailable), 124, "", None),
            ("invalid stream\n" + jsonl(init, unavailable), 1, "", None),
            (jsonl(init, failure("worker 429 could not open record 503")), 1, "", None),
            (jsonl(init, failure("unexpected status 400 Bad Request: upstream diagnostic 503")), 1, "", None),
            (jsonl(init, generic), 1, "", None),
            (jsonl(init, generic, failure("turn failed")), 1, "", None),
            (jsonl(init, {"type": "turn.failed", "error": {}}), 1, generic["message"], None),
            ("", 1, generic["message"], None),
        ):
            with self.subTest(events=events, rc=rc, stderr=stderr):
                parsed = provider_call("codex", f"codex_parse '' {rc} '{stderr}'", events, ROUTE_ENV)
                self.assertEqual(parsed.get("safe_retry"), expected)
                limit = tb.parse_reply("codex", rc, json.dumps(parsed), "")[2]
                self.assertEqual((limit or {}).get("safe_retry"), expected)
        for provider in (None, "local", "deepseek"):
            env = {"RA_ORDERED_ROUTE": "1"}
            if provider:
                env["CODEX_TRACE_PROVIDER"] = provider
            for events, expected in ((jsonl(init, unavailable), "capacity" if provider else None),
                                     (jsonl(init, tool, unavailable), None),
                                     (jsonl(init, failure("unexpected status 503 Service Unavailable: timeout")), None),
                                     (jsonl(init, failure("exceeded retry limit, last status: 503 Service Unavailable")), None)):
                parsed = provider_call("codex", "codex_parse 'saved-thread' 1 ''", events, env)
                self.assertEqual(parsed.get("safe_retry"), expected)

    def test_interactive_exec_reports_quota_separately_from_replay(self):
        quota = {"type": "turn.failed", "error": {"message": "unexpected status 429 Too Many Requests: budget"}}
        tool = {"type": "item.started", "item": {"type": "command_execution"}}
        diagnostic = {"type": "turn.failed", "error": {"message": "unexpected status 503 Service Unavailable: "
                                                                 "usage limit (model_not_found)"}}
        for events, limited, retry in ((jsonl(quota), True, "quota"), (jsonl(tool, quota), True, None),
                                       (jsonl(dict(quota, usage={"output_tokens": 1})), True, None),
                                       (jsonl(diagnostic), False, None)):
            with self.subTest(events=events):
                result = provider_call("codex", "codex_parse '' 1 '' model", events,
                                       {"RA_ORDERED_ROUTE": "1", "RA_MODEL": "model"})
                self.assertEqual(bool(result.get("limited")), limited)
                self.assertEqual(result.get("safe_retry"), retry)

    def test_turn_failed_usage_limit(self):
        msg = "You've hit your usage limit. Upgrade to Plus to continue, or try again at 9:05 PM."
        r = self.parse(jsonl({"type": "thread.started", "thread_id": "t-1"}, CODE_MODE_ERROR,
                             {"type": "error", "message": msg},
                             {"type": "turn.failed", "error": {"message": msg}}), rc=1)
        self.assertEqual(r["error"], msg)
        self.assertTrue(r["limited"])
        self.assertEqual(r["resets"], "at 9:05 PM")

    def test_no_events_uses_stderr_and_keeps_resumed_session(self):
        r = self.parse("", resume="t-9", rc=1, stderr="Error: no rollout found")
        self.assertEqual(without_metrics(r), {"session_id": "t-9", "text": "", "error": "Error: no rollout found"})
        r = self.parse("not json\n", rc=2)
        self.assertEqual(r["error"], "codex exited 2 without a reply")


RULE = 'prefix_rule(pattern=["sudo", ["ra-email", "ra-mail", "ra-drive", "ra-calendar", "ra-repo", "ra-app", "ra-github", "ra-homeline", "ra-gpu", "ra-sleep", "ra-turn", "ra-routes", "ra-settings"]], decision="allow")'
# ra-sandbox (no sudo) runs outside codex's sandbox too: it is its own bwrap sandbox, which can't nest.
SANDBOX_RULE = 'prefix_rule(pattern=["ra-sandbox"], decision="allow")'
# agent-tasks / agent-dev / activity / recall / loops read root-owned state (turn records, activity log, transcript store)
# that codex's user + PID namespaces hide, and the first two run `sudo ra-turn sign`: outside the sandbox too, as
# one plain command.
HOST_RULES = [f'prefix_rule(pattern=["{name}"], decision="allow")'
              for name in ("agent-tasks", "agent-dev", "activity", "recall", "loops", "pr-sub")]
EVAL_TRIGGER = ["/usr/bin/python3", "-I", "/opt/remote-agent/llm-eval/run.py", "start-detached"]
EVAL_RULE = f'prefix_rule(pattern={json.dumps(EVAL_TRIGGER)}, decision="allow")'


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class CodexRulesTest(unittest.TestCase):
    """codex_ensure_rules: the exec-policy rule that lets `sudo ra-*` run outside codex's sandbox."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.rules = self.tmp / ".codex/rules/remote-agent.rules"

    def ensure(self, **env):
        script = (f". '{ROOT}/host/lib/common.sh'; . '{ROOT}/host/providers/codex/provider.sh'; "
                  "codex_ensure_rules; echo ok")
        p = subprocess.run(["bash", "-c", "set -euo pipefail; " + script], capture_output=True, text=True,
                           env=dict({k: v for k, v in os.environ.items() if k not in ("CODEX_HOME", "RA_ACCOUNT_DIR")},
                                    HOME=str(self.tmp), **{"RA_ACCOUNT_DIR": str(self.tmp / ".codex"), **env}),
                           timeout=30)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "ok"), p.stderr)

    def test_writes_exactly_the_rule_idempotently(self):
        self.ensure()
        text = self.rules.read_text()
        rules = [line for line in text.splitlines() if line and not line.startswith("#")]
        self.assertEqual(rules, [RULE, SANDBOX_RULE, *HOST_RULES, EVAL_RULE])
        self.assertEqual(oct(self.rules.stat().st_mode & 0o777), "0o644")
        os.utime(self.rules, (1, 1))
        self.ensure()  # unchanged: not rewritten
        self.assertEqual(self.rules.stat().st_mtime, 1)
        self.rules.write_text("prefix_rule(pattern=[\"sudo\"], decision=\"allow\")\n")  # tampered: restored
        self.ensure()
        self.assertEqual(self.rules.read_text(), text)
        self.assertEqual(sorted(p.name for p in self.rules.parent.iterdir()), ["remote-agent.rules"])

    def test_uses_the_account_dir(self):
        # lib/accounts.py env: RA_ACCOUNT_DIR is the account's CODEX_HOME (alt: ~/.codex-alt).
        self.ensure(RA_ACCOUNT_DIR=str(self.tmp / "ch"), CODEX_HOME=str(self.tmp / "ch"))
        self.assertIn(RULE, (self.tmp / "ch/rules/remote-agent.rules").read_text())
        self.assertFalse(self.rules.exists())

    def test_eval_sandbox_does_not_get_the_detached_trigger_rule(self):
        self.ensure(RA_EVAL_CALLS=str(self.tmp / "calls.jsonl"))
        self.assertNotIn(EVAL_RULE, self.rules.read_text())

    def test_tools_match_agentctl_root_tools(self):
        m = re.search(r"^ROOT_TOOLS=\(([^)]*)\)", (ROOT / "host/bin/agentctl").read_text(), re.M)
        tools = re.search(r'\["sudo", \[([^\]]*)\]\]', RULE).group(1)
        self.assertEqual(sorted(m.group(1).split()), sorted(json.loads(f"[{tools}]")))

    @unittest.skipUnless(shutil.which("codex"), "needs the codex CLI")
    def test_codex_execpolicy_allows_only_the_listed_commands(self):
        self.ensure()
        for cmd, want in ((["sudo", "ra-mail", "list"], "allow"), (["sudo", "rm", "-rf", "/"], None),
                          (["agent-tasks", "create", "--at", "2026-12-07 09:00"], "allow"),
                          (["agent-dev", "start", "--repo", "r"], "allow"), (["activity", "-n", "5"], "allow"),
                          (["recall", "search", "hotel"], "allow"), (["loops", "close", "a1b2c3"], "allow"),
                          (["agentctl", "install"], None), (EVAL_TRIGGER + ["--agents", "claude"], "allow"),
                          (EVAL_TRIGGER[:-1] + ["run"], None), (["/tmp/python3", *EVAL_TRIGGER[1:]], None)):
            p = subprocess.run(["codex", "execpolicy", "check", "--rules", str(self.rules), *cmd],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout or "{}").get("decision"), want, p.stdout)


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class CodexChatFlagsTest(unittest.TestCase):
    """provider_chat with a fake codex that records its arguments and stdin."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / ".local/bin").mkdir(parents=True)
        fake = self.tmp / ".local/bin/codex"
        fake.write_text('#!/bin/bash\nprintf "%s\\n" "$@" >"$HOME/args"; cat >"$HOME/stdin"\n'
                        + "cat <<'EOF'\n"
                        + jsonl({"type": "thread.started", "thread_id": "t-new"}, CODE_MODE_ERROR,
                                {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
                                {"type": "turn.completed"})
                        + "EOF\n")
        fake.chmod(0o755)
        self.work = self.tmp / "workdir"
        self.work.mkdir()

    def chat(self, settings=None, session="", **env):
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"provider": "claude", "settings": settings or {}}))
        out = provider_call("codex", f"provider_chat '{session}'", "hello\nthere",
                            env={"HOME": str(self.tmp), "RA_CONFIG": str(cfg), "RA_WORKDIR": str(self.work),
                                 "RA_MODEL": "", "RA_REASONING_EFFORT": env.get("effort", ""),
                                 "RA_ACCOUNT_DIR": str(self.tmp / ".codex"),
                                 "RA_INSTRUCTIONS": env.get("instr", ""), "RA_READONLY": env.get("ro", ""),
                                 "RA_CODEX_SANDBOX": env.get("sandbox", "")})
        return out, (self.tmp / "args").read_text().splitlines(), (self.tmp / "stdin").read_text()

    def test_one_turn_effort_on_resume(self):
        _, args, _ = self.chat(session="t-old", effort="ultra")
        self.assertIn('model_reasoning_effort="ultra"', args)
        self.assertEqual(args[-3:], ["resume", "t-old", "-"])
        _, args, _ = self.chat(session="t-old")
        self.assertFalse(any("model_reasoning_effort" in arg for arg in args))

    def test_new_chat_default_sandbox_and_instructions(self):
        out, args, stdin = self.chat(instr='Use "agent-tasks".\nTZ: UTC')
        self.assertEqual(without_metrics(out), {"session_id": "t-new", "text": "hi", "error": None})
        self.assertEqual(args[:2], ["exec", "--json"])
        self.assertEqual(args[args.index("-C") + 1], str(self.work))
        self.assertEqual(args[args.index("--sandbox") + 1], "workspace-write")
        self.assertIn("sandbox_workspace_write.network_access=true", args)
        instr = [a for a in args if a.startswith("developer_instructions=")]
        self.assertEqual(len(instr), 1)
        self.assertEqual(json.loads(instr[0].split("=", 1)[1]), 'Use "agent-tasks".\nTZ: UTC\n')
        self.assertNotIn("resume", args)
        self.assertNotIn("--ignore-rules", args)  # chats load the sudo rule
        self.assertEqual(args[-1], "-")
        self.assertEqual(stdin.rstrip("\n"), "hello\nthere")

    def test_chat_writes_the_rule_file(self):
        self.chat()
        self.assertIn(RULE, (self.tmp / ".codex/rules/remote-agent.rules").read_text())

    def test_resume_readonly_and_settings(self):
        _, args, _ = self.chat(session="t-old", ro="1", sandbox="danger-full-access")
        self.assertEqual(args[-3:], ["resume", "t-old", "-"])
        self.assertEqual(args.count("--sandbox"), 1)
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
        self.assertFalse(any("network_access" in a for a in args))
        self.assertLess(args.index("--ignore-rules"), args.index("resume"))  # reviewers: no sudo rule
        _, args, _ = self.chat(settings={"codex_chat_sandbox": "danger-full-access", "codex_model": "gpt-x"})
        self.assertEqual(args[args.index("--sandbox") + 1], "danger-full-access")
        self.assertEqual(args[args.index("-m") + 1], "gpt-x")
        self.assertFalse(any("network_access" in a for a in args))

    def test_profile_sandbox_overrides_legacy_on_new_and_resumed_turns(self):
        for session in ("", "t-old"):
            with self.subTest(session=session):
                _, args, _ = self.chat(session=session, sandbox="danger-full-access",
                                       settings={"codex_chat_sandbox": "workspace-write"})
                self.assertEqual(args[args.index("--sandbox") + 1], "danger-full-access")
                self.assertNotIn("--add-dir", args)
                if session:
                    self.assertLess(args.index("--sandbox"), args.index("resume"))


class BridgeFallbackTest(unittest.TestCase):
    PDF = {"kind": "document", "file_id": "pdf", "name": "report.pdf", "mime": "application/pdf"}
    JPEG = {"kind": "document", "file_id": "jpeg", "name": "scan.jpg", "mime": "image/jpeg"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.limited = set()  # agents currently at their limit
        self.kinds = []       # task_kind of each run_agent call
        self.replies = {}     # prompt -> canned reply
        self.calls = []       # (agent, session, text)
        patches = {
            "STATE_FILE": pathlib.Path(self.tmp.name) / "chats.json",
            "chat_agents": lambda: ["claude", "codex"],
            "default_agent": lambda: "claude",
            "fallback_agents": lambda: ["codex"],
            "logged_in": lambda agent, account="main": True,
            "run_agent": self.fake_agent,
        }
        for k, v in patches.items():
            self.addCleanup(setattr, tb, k, getattr(tb, k))
            setattr(tb, k, v)
        self.tg = FakeTelegram()
        self.state = {}
        self.enterContext(mock.patch.object(tb.job_routes, "load", return_value={"rules": {}}))
        self.enterContext(mock.patch.object(tb.host_config, "chat_fallback", side_effect=lambda: tb.fallback_agents()))
        self.enterContext(mock.patch.object(tb.accounts, "logged_in",
                                         side_effect=lambda a, c, *args, **kwargs: tb.logged_in(a, c)))

    def fake_agent(self, agent, session, text, chat_id=None, user_id=None, turn=None, account=None, trace=None,
                   task_kind=None, **options):
        self.calls.append((agent, session, text))
        self.kinds.append(task_kind)
        if text in self.replies:
            return session or f"{agent}-s", self.replies[text], None
        if agent in self.limited:
            return session or f"{agent}-s", f"{agent} error: You've hit your 5-hour limit · resets 9pm (UTC)", \
                {"resets": "9pm (UTC)", "safe_retry": "quota"}
        return session or f"{agent}-s", f"{agent} says: {text[-20:]}", None

    def say(self, text, **extra):
        if text.startswith("/new"):  # the bridge's main loop handles /new (Bridge.cmd_new)
            selector, _ = tb.chat_selection.parse_new(text)
            tb.new_conversation(self.state, "1", selector or tb.chat_selection.profile_id(self.state.get("1")))
            return
        tb.handle(notice_sender(self.tg), {USER}, self.state, {"chat_id": 1, "user_id": USER, "text": text, **extra})

    def transcripts(self):
        """The protected transcript store as a plain directory: the bridge's records (transcript_record) land in it
        and chat_handoff reads it, so a switch's next turn quotes the turns before it. Replies get message ids: only
        a delivered reply is an ok record."""
        self.tg = FakeTelegram(ids=True)
        support.file_transcripts(self, self.tmp.name)

    def bridge(self):
        """The host Bridge over this chat state (no threads: run_pending takes the worker's part), for taps that go
        through the real queue and worker: Switch model ▸ (bridge_buttons -> bridge_handoff.run_switch_model)."""
        from chat import chat_bridge, chat_idle
        from chat.settings_barrier import Change

        class SQS:
            def delete_message(self, QueueUrl, ReceiptHandle):
                pass

        self.enterContext(mock.patch.object(Change, "threaded", Change.run))
        self.enterContext(mock.patch.object(chat_idle, "minutes", lambda cfg=None: 30))
        self.enterContext(mock.patch.object(chat_idle, "nudge_tokens", lambda cfg=None: 0))
        self.seq = 0
        return chat_bridge.Bridge(notice_sender(self.tg), SQS(), "q", {USER}, self.state, owner=USER)

    def through(self, bridge, body):
        """body queued for the bridge and run by its worker, as a real queue message."""
        self.seq += 1
        bridge.dispatch({"MessageId": f"m{self.seq}", "ReceiptHandle": f"h{self.seq}",
                         "Body": json.dumps(dict({"chat_id": 1, "user_id": USER, "message_id": self.seq}, **body)),
                         "Attributes": {"SentTimestamp": str(10 ** 12 + self.seq)}})
        while bridge.pending:
            item, turn = bridge.next_message()
            bridge.handle_message(item["body"], turn)
            bridge.finished(turn, item["body"])

    def switch_model(self, bridge, profile):
        """The owner's tap on that profile's button in the Switch model ▸ menu."""
        self.through(bridge, {"command": "switch_model", "token": profile, "label": profile,
                              "trace_id": "t_0123456789abcdef"})
        self.assertEqual(self.state["1"]["profile_id"], profile, self.tg.texts()[-3:])

    def handoff_prompts(self):
        """The prompts that quoted a carried history."""
        return [text for _, _, text in self.calls if text.startswith("[Record of this conversation")]

    def test_history_is_rolling_and_truncated(self):
        chat = {}
        for i in range(15):
            tb.remember(chat, "user", f"m{i}" + "x" * 3000)
        self.assertEqual(len(chat["history"]), tb.HISTORY_MAX)
        self.assertTrue(chat["history"][0]["text"].startswith("m5"))
        self.assertLessEqual(len(chat["history"][-1]["text"]), tb.HISTORY_CHARS + 10)

    def test_only_original_attempt_receives_shared_context(self):
        self.limited.add("claude")
        store = tb.board_context.store
        self.enterContext(mock.patch.object(store, "STORE", pathlib.Path(self.tmp.name) / "loops.json"))
        store.Board().add("Ask before merging", "owner", store.Settings())
        now = time.time()
        item = dict(at=now, noted=now, src="task", rid="abc123", word="confirmed")
        with (mock.patch.object(tb.chat_elsewhere, "stored", return_value=[item]),
              mock.patch.object(tb, "run_agent", wraps=self.fake_agent) as run):
            self.say("summarize")
        original, fallback = [call.kwargs["trace"] for call in run.call_args_list]
        self.assertTrue(fallback["fallback"])
        self.assertEqual(original["trace_id"], fallback["trace_id"])
        first, retry = [text for _, _, text in self.calls]
        for action, marker in (("board.context", "[Open loops,"), ("elsewhere.digest", "[Feed since ")):
            event, = [e for e in support.agent_actions(action) if e["trace_id"] == original["trace_id"]]
            start = first.index(marker)
            self.assertEqual(event["meta"]["chars"], first.index("]\n", start) + 1 - start)
            self.assertNotIn(marker, retry)

    def test_limit_switches_by_itself_and_carries_history_once(self):
        """claude-main -> codex-main: the same login (main). The history comes from the transcript store
        through the pointer, once: not also from the chat-state history."""
        self.transcripts()
        self.say("what is 2+2")
        self.say("and 3+3")
        self.assertEqual(self.tg.texts()[-1], "[claude-main] claude says: and 3+3")  # default agent: labeled too
        old = self.state["1"]["conv_id"]
        self.limited.add("claude")
        self.say("now summarize our chat")

        self.assertIsNone(self.tg.sent[-2]["buttons"], "no Continue / Wait buttons")
        self.assertFalse([t for t in self.tg.texts() if t.startswith("⏳")], "no usage-limit card")
        switched, answer = self.tg.texts()[-2], self.tg.texts()[-1]
        self.assertEqual(switched, "🔀 Switched profile\nProfile: codex-main\n"
                                   "Reason: claude-main hit its usage limit (resets 9pm (UTC))\n"
                                   "/new claude-main switches back.")
        self.assertNotIn("Earlier context stays", switched)
        self.assertTrue(answer.startswith("[codex-main] "), answer)
        agent, session, prompt = self.calls[-1]
        self.assertEqual((agent, session), ("codex", None), "fallback starts a new conversation")
        self.assertTrue(prompt.startswith("[Record of this conversation before the switch from claude-main"))
        self.assertNotIn("[Context handoff]", prompt)
        for line in ("> what is 2+2", "> and 3+3", "> [claude-main] claude says: and 3+3"):
            self.assertEqual(prompt.count(line + "\n"), 1, line)
        self.assertNotIn("> now summarize our chat", prompt, "the stalled try isn't a turn")
        self.assertTrue(prompt.endswith("\n\nnow summarize our chat"), prompt)

        chat = self.state["1"]
        self.assertEqual((chat["profile_id"], chat["session"]), ("codex-main", "codex-s"))
        self.assertNotIn("stalled", chat)
        self.assertEqual(chat["handoff"]["from"], [old])
        self.assertNotIn("pending", chat["handoff"], "the answered turn carried it")
        self.assertEqual(chat["history"][0], {"role": "user", "text": "now summarize our chat"})

        # Follow-ups continue with codex, without the history again; /new claude-main switches back.
        self.say("thanks")
        self.assertEqual(self.calls[-1], ("codex", "codex-s", "thanks"))
        self.say("/new claude-main")
        self.assertEqual(self.state["1"]["profile_id"], "claude-main")
        self.assertEqual(json.loads(tb.STATE_FILE.read_text())["1"]["profile_id"], "claude-main")

    def test_cross_account_switch_carries_the_pointer(self):
        """claude-alt -> claude-main: another login still gets the history. A previous_summary saved before New +
        Summary was removed is ignored."""
        self.transcripts()
        self.set_chain(["claude-alt", "claude-main"])
        tb.new_conversation(self.state, "1", "claude-alt")
        self.say("alt question")
        self.state["1"]["previous_summary"] = "alt summary"
        old = self.state["1"]["conv_id"]
        accounts, prompts = [], []
        real = self.fake_agent

        def fake(agent, session, text, *a, account=None, **k):
            accounts.append(account)
            prompts.append(text)
            if account == "alt" and text.endswith("follow-up"):
                return session, "limit", {"resets": "9pm (UTC)", "safe_retry": "quota"}
            return real(agent, session, text, *a, account=account, **k)

        with mock.patch.object(tb, "run_agent", side_effect=fake):
            self.say("follow-up")
        self.assertEqual(accounts, ["alt", "main"])
        for attempt in prompts:  # the original try on claude-alt and the fallback alike
            self.assertNotIn("alt summary", attempt)
        prompt = self.calls[-1][2]
        self.assertIn("> alt question\n", prompt)
        self.assertTrue(prompt.endswith("\n\nfollow-up"), prompt)
        chat = self.state["1"]
        self.assertEqual((chat["profile_id"], chat["handoff"]["from"]), ("claude-main", [old]))
        self.assertIn("/new claude-alt switches back", self.tg.texts()[-2])

    def test_fallback_chains_a_pending_switch_model_pointer(self):
        """Two switches in a row, through the real bridge worker: turns on claude-main -> Switch model ▸ deepseek-flash ->
        a deepseek-flash turn -> Switch model ▸ claude-alt -> its first turn hits its usage limit (its pointer still
        pending) -> the fallback on another account (claude-main) quotes the claude-main and deepseek-flash turns,
        each once."""
        self.transcripts()
        self.set_chain(["claude-alt", "claude-main"])
        tb.chat_agents = lambda: ["claude", "codex", "deepseek"]
        self.enterContext(mock.patch.object(tb.chat_selection, "check_account_dir"))  # the alt login's directory
        bridge = self.bridge()
        self.through(bridge, {"text": "cmain one"})
        self.through(bridge, {"text": "cmain two"})
        cmain = self.state["1"]["conv_id"]
        self.switch_model(bridge, "deepseek-flash")
        self.through(bridge, {"text": "dflash one"})
        dflash = self.state["1"]["conv_id"]
        self.assertEqual(self.calls[-1][0], "deepseek")
        self.assertEqual(len(self.handoff_prompts()), 1, "dflash's turn carried the cmain turns")
        self.switch_model(bridge, "claude-alt")
        calt = self.state["1"]["conv_id"]
        self.assertTrue(chat_handoff.pending(self.state["1"]), "the tap saved a pending pointer")
        self.assertEqual(self.state["1"]["handoff"]["from"], [cmain, dflash])
        real = self.fake_agent

        def fake(agent, session, text, *a, account=None, **k):
            if account == "alt":
                self.calls.append((agent, session, text))
                return session or "calt-s", "limit", {"resets": "9pm (UTC)", "safe_retry": "quota"}
            return real(agent, session, text, *a, account=account, **k)

        with mock.patch.object(tb, "run_agent", side_effect=fake):
            self.through(bridge, {"text": "calt one"})
        self.assertIn("Reason: claude-alt hit its usage limit", self.tg.texts()[-2])
        prompt = self.calls[-1][2]
        self.assertEqual(self.calls[-1][:2], ("claude", None))
        self.assertNotIn("No earlier messages", prompt)
        for owner in ("cmain one", "cmain two", "dflash one"):
            self.assertEqual(prompt.count(f"> --- Owner:\n> {owner}\n"), 1, owner)
        self.assertEqual(prompt.count("> --- Reply (claude-main):\n"), 2)
        self.assertEqual(prompt.count("> --- Reply (deepseek-flash):\n"), 1)
        self.assertNotIn("> calt one", prompt, "calt's failed turn isn't a turn")
        self.assertTrue(prompt.endswith("\n\ncalt one"), prompt)
        chat = self.state["1"]
        self.assertEqual(chat["profile_id"], "claude-main")
        self.assertEqual(chat["handoff"]["from"], [cmain, dflash, calt])
        self.assertNotIn("pending", chat["handoff"])

    def test_fallback_error_keeps_the_pointer_pending(self):
        """The fallback profile answers with an ordinary provider error (no limit): its pointer stays pending, so the
        next message carries the history again, once, and only an answered turn clears it."""
        self.transcripts()
        self.say("before the limit")
        old = self.state["1"]["conv_id"]
        self.limited.add("claude")
        real = self.fake_agent

        def broken(agent, session, text, *a, trace=None, **k):
            if agent == "codex":
                self.calls.append((agent, session, text))
                trace["outcome"], trace["reason"] = "error", None
                return session, "codex error: something broke", None
            return real(agent, session, text, *a, trace=trace, **k)

        with mock.patch.object(tb, "run_agent", side_effect=broken):
            self.say("question")
        chat = self.state["1"]
        self.assertEqual((chat["profile_id"], self.calls[-1][0]), ("codex-main", "codex"))
        self.assertIn("> before the limit\n", self.calls[-1][2])
        self.assertTrue(chat_handoff.pending(chat), "an error turn keeps the pointer pending")
        self.assertEqual(chat["handoff"]["from"], [old])
        calls = len(self.calls)
        self.say("again")
        prompt = self.calls[-1][2]
        self.assertEqual(len(self.calls), calls + 1)
        self.assertEqual(self.calls[-1][0], "codex")
        self.assertEqual(prompt.count("> --- Owner:\n> before the limit\n"), 1)
        self.assertTrue(prompt.endswith("\n\nagain"), prompt)
        self.assertNotIn("pending", self.state["1"]["handoff"], "the answered turn cleared it")
        self.say("thanks")
        self.assertNotIn("[Record of this conversation", self.calls[-1][2])

    def test_walk_a_b_c_chains_from(self):
        """A safe refusal on the fallback walks on: A -> B -> C, and C's pointer covers A and B."""
        self.transcripts()
        self.set_chain(["claude-main", "codex-main", "claude-alt"])
        self.say("on a")
        a = self.state["1"]["conv_id"]
        seen = []
        real = self.fake_agent

        def fake(agent, session, text, *args, account=None, **k):  # every default-account login is at its limit
            seen.append(self.state["1"]["conv_id"])
            if account == "main":
                self.calls.append((agent, session, text))
                return session, "limit", {"resets": "9pm (UTC)", "safe_retry": "quota"}
            return real(agent, session, text, *args, account=account, **k)

        with mock.patch.object(tb, "run_agent", side_effect=fake):
            self.say("question")
        b = seen[1]
        chat = self.state["1"]
        self.assertEqual(chat["profile_id"], "claude-alt")
        self.assertEqual(chat["handoff"]["from"], [a, b])
        self.assertNotIn(b, chat.get("convs", {}), "B never answered: nothing to park")
        switched = [t for t in self.tg.texts() if t.startswith("🔀 Switched profile")]
        self.assertEqual(len(switched), 2)
        self.assertIn("Reason: codex-main hit its usage limit", switched[1])
        self.assertIn("/new claude-main switches back", switched[1])
        prompt = self.calls[-1][2]
        self.assertEqual(prompt.count("> on a\n"), 1)
        self.assertTrue(prompt.endswith("\n\nquestion"), prompt)

    def test_only_agent_replies_are_sent_as_markdown(self):
        self.say("hi")                                   # agent reply
        self.limited.add("claude")
        self.say("more")                                 # "Switched profile" (system), codex reply
        self.assertEqual([s["markdown"] for s in self.tg.sent], [True, False, True])
        self.assertTrue(self.tg.texts()[-1].startswith("[codex-main] "))
        self.fire("codex-main")
        self.assertEqual(self.tg.sent[-1]["markdown"], True, "scheduled-task result")

    def test_successful_turn_clears_stalled(self):
        self.limited.update({"claude", "codex"})
        self.say("first try")
        self.assertEqual(self.state["1"]["stalled"]["text"], "first try")
        self.limited.clear()
        self.say("second try")
        self.assertNotIn("stalled", self.state["1"])
        self.assertNotIn("stalled", json.loads(tb.STATE_FILE.read_text())["1"])

    def test_new_drops_stalled(self):
        self.limited.update({"claude", "codex"})
        self.say("hi")
        self.assertIn("stalled", self.state["1"])
        self.assertIsNone(self.tg.last()[1], "no buttons")
        self.say("/new")
        self.assertNotIn("stalled", self.state["1"])
        self.assertEqual(self.state["1"]["profile_id"], "codex-main", "the last profile tried")

    def test_no_fallback_logged_in(self):
        tb.logged_in = lambda agent, account="main": False
        self.limited.add("claude")
        self.say("hi")
        text, buttons = self.tg.last()
        self.assertIsNone(buttons)
        self.assertTrue(text.startswith("⏳ Usage limit reached\nProfile: claude-main\nResets: 9pm (UTC)\n"), text)
        self.assertIn("Global chain exhausted", text)

    def test_new_during_fallback_check_suppresses_the_offer(self):
        self.limited.add("claude")
        turn = tb.Turn("1")
        tb.logged_in = lambda agent, account="main": (turn.abort(), True)[1]  # /new lands while logged_in runs
        tb.handle(notice_sender(self.tg), {USER}, self.state, {"chat_id": 1, "user_id": USER, "text": "hi"}, turn)
        self.assertEqual(self.tg.sent, [], "no stale 'hit its usage limit' offer after /new")
        self.assertNotIn("stalled", self.state.get("1", {}))

    def test_switch_keeps_the_new_watermark(self):
        tb.new_conversation(self.state, "1", "claude-main", sent=500)
        self.limited.add("claude")
        self.say("hi")
        self.assertEqual((self.state["1"]["profile_id"], self.state["1"]["new_at"]), ("codex-main", 500))

    def set_chain(self, chain, mode=None, profiles=None):
        tb.job_routes.load.return_value = {"chain": chain, "rules": {"chat": {"mode": mode}} if mode else {}}
        self.enterContext(mock.patch.object(tb.named_profiles, "load", return_value=profiles or {}))
        self.enterContext(mock.patch.object(tb.accounts, "logged_in", return_value=True))

    def test_chat_down_retries_verified_preflight_and_runs_same_account(self):
        self.transcripts()
        self.set_chain(["claude-alt", "claude-main", "codex-main"])
        self.say("private history")
        with mock.patch.object(tb.accounts, "logged_in", side_effect=lambda agent, *a, **k: agent != "claude"), \
                mock.patch.object(tb, "run_agent", return_value=("s", "done", None)) as run, \
                mock.patch.object(tb.job_routes, "record", wraps=tb.job_routes.record) as record:
            self.say("answer this")
        args, kwargs = run.call_args
        self.assertEqual(args[:2], ("codex", None))
        self.assertIn("private history", args[2])
        self.assertEqual(kwargs["destination"].ref.id, "codex-main")
        self.assertTrue(kwargs["ordered"])
        self.assertEqual([(call.args[0].candidate.id, call.args[0].mode) for call in record.call_args_list],
                         [("claude-main", "down"), ("codex-main", "down"), ("codex-main", "down")])
        self.assertIn("/new claude-main switches back", "\n".join(self.tg.texts()))
        self.assertEqual(self.state["1"]["profile_id"], "codex-main")
        self.assertEqual(next(iter(self.state["1"]["convs"].values()))["profile_id"], "claude-main")

    def test_photo_intake_defers_capability_check_until_ordered_preflight(self):
        photo = {"kind": "photo", "file_id": "photo", "name": "photo.jpg", "mime": "image/jpeg"}
        for mode, ready in (("top", False), ("none", False), ("top", True), (None, False)):
            with self.subTest(mode=mode, ready=ready):
                self.state["1"] = {"profile_id": "deepseek-pro"}
                self.tg = FakeTelegram(files={"photo": b"test photo"})
                cfg = {"rules": {}}
                if mode:
                    cfg = {"chain": ["claude-main", "codex-main", "deepseek-pro"],
                           "rules": {"chat": {"mode": mode}}}
                saved_dir = pathlib.Path(self.tmp.name) / f"files-{mode}-{ready}"
                with mock.patch.object(tb.job_routes, "load", return_value=cfg), \
                        mock.patch.object(tb.named_profiles, "load", return_value={}), \
                        mock.patch.object(tb, "chat_agents", return_value=["deepseek", "claude", "codex"]), \
                        mock.patch.object(tb.accounts, "logged_in", side_effect=lambda agent, *a, **k:
                                          ready or agent != "deepseek") as login, \
                        mock.patch.object(tb, "agent_features", side_effect=lambda agent, model=None:
                                          {"documents", "images"} if agent == "codex" else {"documents"}), \
                        mock.patch.object(tb.chat_files, "FILES_DIR", saved_dir), \
                        mock.patch.object(tb.job_routes, "record") as record, \
                        mock.patch.object(tb, "run_agent", return_value=("s", "done", None)) as run:
                    self.say("read this", file=photo)

                saved, = saved_dir.glob("*/photo.jpg")
                self.assertEqual(saved.read_bytes(), b"test photo")
                if mode == "top" and not ready:
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[:2], ("codex", None))
                    self.assertEqual(run.call_args.kwargs["images"], [str(saved)])
                    self.assertIn("read this", run.call_args.args[2])
                    self.assertIn("/new deepseek-pro switches back", self.tg.texts()[-2])
                    skipped = [(c.args[0].candidate.id, c.args[2]) for c in record.call_args_list
                               if c.args[1] == "skipped"]
                    self.assertEqual(skipped, [("deepseek-pro", "provider_preflight"),
                                               ("claude-main", "unsupported_attachment")])
                else:
                    run.assert_not_called()
                    if mode == "none":
                        self.assertIn("Fallback is off", self.tg.last()[0])
                    else:
                        self.assertIn("File saved, not read", self.tg.last()[0])
                        self.assertIn(str(saved), self.tg.last()[0])
                    if mode is None:
                        login.assert_not_called()
                    else:
                        login.assert_called_once()

    def test_mixed_document_album_checks_each_saved_file(self):
        self.set_chain(["deepseek-pro", "claude-main", "codex-main"])
        for files in ([self.PDF, self.JPEG], [self.JPEG, self.PDF]):
            for ready, loses_support in ((True, False), (False, False), (False, True)):
                with self.subTest(first=files[0]["file_id"], ready=ready, loses_support=loses_support):
                    self.state["1"] = {"profile_id": "deepseek-pro"}
                    self.tg = FakeTelegram(files={"pdf": b"test PDF", "jpeg": b"test JPEG"})
                    saved_dir = pathlib.Path(self.tmp.name) / f"album-{files[0]['file_id']}-{ready}-{loses_support}"
                    full_support = {"documents", "images"}
                    fallback_features = iter([full_support, {"images"} if loses_support else full_support])
                    with mock.patch.object(tb, "chat_agents", return_value=["deepseek", "claude", "codex"]), \
                            mock.patch.object(tb.accounts, "logged_in", side_effect=lambda agent, *a, **k:
                                              ready or agent != "deepseek"), \
                            mock.patch.object(tb, "agent_features", side_effect=lambda agent, model=None:
                                              next(fallback_features) if agent == "codex" else {"documents"}), \
                            mock.patch.object(tb.chat_files, "FILES_DIR", saved_dir), \
                            mock.patch.object(tb.job_routes, "record") as record, \
                            mock.patch.object(tb, "run_agent", return_value=("s", "done", None)) as run:
                        self.say("read this", files=files)

                    saved_pdf, = saved_dir.glob("*/report.pdf")
                    saved_jpeg, = saved_dir.glob("*/scan.jpg")
                    skipped = [(c.args[0].candidate.id, c.args[2]) for c in record.call_args_list
                               if c.args[1] == "skipped"]
                    if loses_support:
                        run.assert_not_called()
                        self.assertEqual(skipped[-1], ("codex-main", "unsupported_attachment"))
                        self.assertIn("Global chain exhausted", self.tg.last()[0])
                        continue
                    run.assert_called_once()
                    prompt = run.call_args.args[2]
                    self.assertIn("read this", prompt)
                    self.assertIn(str(saved_pdf), prompt)
                    if ready:
                        self.assertEqual(run.call_args.args[0], "deepseek")
                        self.assertNotIn(str(saved_jpeg), prompt)
                        self.assertFalse(run.call_args.kwargs.get("images"))
                        notices = [text for text in self.tg.texts() if "File saved, not read" in text]
                        self.assertEqual(len(notices), 1)
                        self.assertIn(str(saved_jpeg), notices[0])
                        self.assertNotIn(str(saved_pdf), notices[0])
                    else:
                        self.assertEqual(run.call_args.args[0], "codex")
                        self.assertIn(str(saved_jpeg), prompt)
                        self.assertEqual(run.call_args.kwargs["images"], [str(saved_jpeg)])
                        self.assertEqual(skipped, [("deepseek-pro", "provider_preflight"),
                                                   ("claude-main", "unsupported_attachment")])

    def test_legacy_reply_switch_rechecks_images_in_pdf_first_album(self):
        self.state["1"] = dict(tb.new_chat("claude"), session="parked-session")
        chat = tb.conversations.ensure(self.state["1"], "claude")
        tb.conversations.index(chat, [42], chat["conv_id"], text="Earlier reply")
        tb.conversations.start_new(chat, "codex-main")
        chat["session"] = "current-session"
        self.tg = FakeTelegram(files={"pdf": b"test PDF", "jpeg": b"test JPEG"})
        saved_dir = pathlib.Path(self.tmp.name) / "legacy-album"
        features = {"claude": {"documents", "images"}, "codex": {"documents"}}
        with mock.patch.object(tb, "agent_features", side_effect=lambda agent, model=None: features[agent]), \
                mock.patch.object(tb.chat_files, "FILES_DIR", saved_dir), \
                mock.patch.object(tb, "run_agent", return_value=("parked-session", "usage limit",
                                                                 {"resets": None})) as run:
            self.say("read this", files=[self.PDF, self.JPEG],
                     reply_to={"message_id": 42, "from": "bot", "text": "Earlier reply"})

        saved_jpeg, = saved_dir.glob("*/scan.jpg")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[:2], ("claude", "parked-session"))
        self.assertEqual(run.call_args.kwargs["images"], [str(saved_jpeg)])
        self.assertEqual((chat["profile_id"], chat["session"]), ("claude-main", "parked-session"))
        self.assertIn("did not confirm a safe retry", self.tg.last()[0])

    def test_chat_top_skips_original_and_carries_history_to_every_login(self):
        """Mode top: the original refuses, then codex-alt, then codex-main answers. Each new conversation gets
        the history (transcript store), whatever its login; the original try's per-turn context (the reply quote, the
        owner's reactions) isn't carried, as after Switch model ▸. A saved previous_summary is ignored."""
        self.transcripts()
        self.set_chain(["codex-alt", "claude-main", "codex-main"], "top")
        self.replies["main history"] = "Earlier assistant excerpt"
        self.say("main history")
        chat = self.state["1"]
        chat["previous_summary"] = "main summary"
        message_id, = self.tg.sent[-1]["ids"]
        self.assertIsNotNone(tb.chat_reactions.note(chat, {"message_id": message_id, "emoji": ["👍"]}))
        first = ("old-s", "at capacity", {"unavailable": "at capacity", "safe_retry": "capacity"})
        second = (None, "at capacity", {"unavailable": "at capacity", "safe_retry": "capacity"})
        with mock.patch.object(tb, "run_agent", side_effect=[first, second, ("new-s", "done", None)]) as run:
            self.say("answer this", reply_to={"message_id": message_id, "from": "bot", "text": "Quoted main reply"})
        self.assertEqual([(c.args[0], c.kwargs["account"]) for c in run.call_args_list],
                         [("claude", "main"), ("codex", "alt"), ("codex", "main")])
        original = run.call_args_list[0].args[2]
        self.assertIn("reacted 👍", original)
        self.assertIn("Earlier assistant excerpt", original)
        self.assertIn("Quoted main reply", original)
        self.assertNotIn("main summary", original)
        for handoff in run.call_args_list[1:]:
            prompt = handoff.args[2]
            self.assertTrue(prompt.endswith("\n\nanswer this"), prompt)
            self.assertEqual(prompt.count("> main history\n"), 1)
            self.assertEqual(prompt.count("> [claude-main] Earlier assistant excerpt\n"), 1)
            self.assertNotIn("main summary", prompt)
            for context in ("reacted 👍", "Quoted main reply"):
                self.assertNotIn(context, prompt)
        chat = self.state["1"]
        self.assertTrue(chat["history"][0]["text"].endswith("answer this"))
        switched = self.tg.texts()[-2]
        self.assertTrue(switched.startswith("🔀 Switched profile\nProfile: codex-main\nReason: "))
        self.assertIn("/new claude-main switches back", switched)

    def park_alt_conversation(self):
        self.state["1"] = dict(tb.new_chat("claude", "alt"), session="alt-session")
        chat = tb.conversations.ensure(self.state["1"], "claude")
        original = chat["conv_id"]
        tb.conversations.index(chat, [42], original, text="Private alt reply")
        tb.conversations.start_new(chat, "codex-main")
        chat["session"] = "open-session"
        return original

    def test_reply_to_unavailable_parked_destination_obeys_chat_mode(self):
        reply = {"message_id": 42, "from": "bot", "text": "Private alt reply"}
        for mode in ("none", "top"):
            for missing in ("provider", "account directory"):
                with self.subTest(mode=mode, missing=missing):
                    self.state.clear()
                    self.tg = FakeTelegram()
                    original = self.park_alt_conversation()
                    agents = ["codex"] if missing == "provider" else ["claude", "codex"]
                    cfg = {"chain": ["codex-main", "claude-alt"], "rules": {"chat": {"mode": mode}}}
                    with mock.patch.object(tb.job_routes, "load", return_value=cfg), \
                            mock.patch.object(tb, "chat_agents", return_value=agents), \
                            mock.patch.object(tb.accounts, "config_dir", return_value=pathlib.Path(self.tmp.name) / "missing"), \
                            mock.patch.object(tb.accounts, "logged_in",
                                              side_effect=lambda agent, account, *a, **kw:
                                              account != "alt"), \
                            mock.patch.object(tb.job_routes, "record") as record, \
                            mock.patch.object(tb, "run_agent", return_value=("fallback-session", "done", None)) as run:
                        self.say("answer this", reply_to=reply)
                    first = record.call_args_list[0].args
                    self.assertEqual((first[0].candidate.id, first[0].mode, first[1]), ("claude-alt", mode, "skipped"))
                    if mode == "none":
                        run.assert_not_called()
                        self.assertIn("Fallback is off", self.tg.last()[0])
                        self.assertEqual(self.state["1"]["conv_id"], original)
                    else:
                        run.assert_called_once()
                        self.assertEqual(run.call_args.args[:2], ("codex", None))
                        self.assertIn("answer this", run.call_args.args[2])
                        self.assertNotIn("Private alt reply", run.call_args.args[2])
                        self.assertEqual(self.state["1"]["convs"][original]["session"], "alt-session")
                        self.assertIn("/new claude-alt switches back", self.tg.texts()[-2])

    def test_reply_to_unavailable_parked_destination_with_legacy_routing(self):
        self.park_alt_conversation()
        with mock.patch.object(tb, "chat_agents", return_value=["codex"]):
            self.say("answer this", reply_to={"message_id": 42, "from": "bot", "text": "Previous reply"})
        self.assertEqual(self.calls[-1][:2], ("codex", "open-session"))

    def test_chat_quota_advances_to_the_named_profile_by_itself(self):
        from ra_common import agent_profiles, destinations

        original = agent_profiles.new_profile(
            "Main", destinations.resolve(destinations.Ref("claude-main")), {}, {})
        fallback = agent_profiles.new_profile(
            "Alternate", destinations.resolve(destinations.Ref("codex-main")), {"turn_timeout_seconds": 90}, {})
        self.set_chain([original.id, fallback.id], profiles={original.id: original, fallback.id: fallback})
        self.state["1"] = dict(tb.new_chat("claude"), profile_id=original.id, session="old-session")
        failure = ("old-session", "usage limit", {"resets": None, "safe_retry": "quota"})
        with mock.patch.object(tb, "run_agent", side_effect=[failure, ("new-session", "done", None)]) as run:
            self.say("first message")
        self.assertEqual(run.call_count, 2)
        self.assertTrue(run.call_args.args[2].endswith("first message"))
        self.assertEqual(run.call_args.kwargs["execution_defaults"], {"turn_timeout_seconds": 90})
        self.assertEqual(self.state["1"]["profile_id"], fallback.id)
        switched = self.tg.texts()[-2]
        self.assertIn("Profile: Alternate\nReason: Main hit its usage limit", switched)
        self.assertIn(f"/new {original.name} switches back", switched)
        self.assertTrue(all(not s["buttons"] for s in self.tg.sent[:-1]), "no button before the answer")

    def test_chat_stops_at_none_or_exhaustion_and_after_unsafe_errors(self):
        for mode, safe, note in (
            ("none", True, "Fallback is off"),
            ("down", True, "Global chain exhausted"),
            ("top", False, "did not confirm a safe retry"),
        ):
            with self.subTest(mode=mode), \
                    mock.patch.object(tb.job_routes, "load", return_value={
                        "chain": ["codex-main", "claude-main"], "rules": {"chat": {"mode": mode}}}), \
                    mock.patch.object(tb.accounts, "logged_in", return_value=True):
                limit = {"unavailable": "at capacity"}
                if safe:
                    limit["safe_retry"] = "capacity"
                with mock.patch.object(tb, "run_agent", return_value=(None, "error", limit)) as run:
                    self.say("answer this")
                run.assert_called_once()
                self.assertIn(note, self.tg.last()[0])
                self.assertIsNone(self.tg.last()[1])

    # --- Scheduled tasks: agent picked at fire time, automatic fallback ---

    def scheduled(self, task, text="run it"):
        with mock.patch.object(tb.accounts, "logged_in", side_effect=lambda agent, account, *a, **k:
                               tb.logged_in(agent, account)):
            tb.handle(notice_sender(self.tg), {USER}, self.state, {"chat_id": 1, "user_id": USER, "text": text, "task": task})

    def fire(self, profile=None):
        self.scheduled({"id": "t1", "summary": "Daily", "profile_id": profile})
        return self.tg.last()

    def test_auto_task_uses_the_default_agent_at_fire_time(self):
        text, buttons = self.fire()
        self.assertEqual(text, "**⏰ t1 · Daily**\nRan on claude\\-main\\.\n\nclaude says: run it")
        self.assertIsNone(buttons)
        tb.default_agent = lambda: "codex"  # owner switched agent_provider since the task was made
        self.assertEqual(self.fire()[0], "**⏰ t1 · Daily**\nRan on codex\\-main\\.\n\ncodex says: run it")
        self.assertEqual([c[0] for c in self.calls], ["claude", "codex"])
        self.assertEqual(self.state, {}, "tasks don't touch the chat's conversation")

    def test_task_falls_back_automatically_on_a_usage_limit(self):
        self.set_chain(["claude-main", "codex-main"])
        self.limited.add("claude")
        text, buttons = self.fire()
        self.assertIsNone(buttons)
        self.assertIn("Ran on codex", text)
        self.assertIn("claude", text)
        self.assertEqual([(c[0], c[1]) for c in self.calls], [("claude", None), ("codex", None)])

    def test_pinned_task_falls_back_too(self):
        self.set_chain(["codex-main", "claude-main"])
        self.limited.add("codex")
        text = self.fire("codex-main")[0]
        self.assertIn("Ran on claude", text)
        self.assertEqual([c[0] for c in self.calls], ["codex", "claude"])

    def test_task_without_fallback_says_why_it_did_not_run(self):
        self.limited.add("claude")
        text = self.fire()[0]
        self.assertIn("Global chain exhausted.", text)
        self.assertIn("claude-main hit its usage limit", text)

    def test_task_when_fallback_is_limited_too(self):
        self.set_chain(["claude-main", "codex-main"])
        self.limited.update({"claude", "codex"})
        text = self.fire()[0]
        self.assertIn("Global chain exhausted.", text)
        for profile in ("claude-main", "codex-main"):
            self.assertIn(f"{profile} hit its usage limit", text)

    def test_task_runs_get_their_kind_and_chats_none(self):
        self.say("hi")
        self.fire()
        self.scheduled({"id": "fab12", "summary": "Follow-up: x", "kind": "followup"}, "check")
        self.assertEqual(self.kinds, [None, "task", "followup"])
        self.set_chain(["claude-main", "codex-main"])
        self.limited.add("claude")  # the fallback run is a follow-up's run too
        self.scheduled({"id": "fab12", "summary": "Follow-up: x", "kind": "followup"}, "check")
        self.assertEqual(self.kinds[-2:], ["followup", "followup"])

    def test_no_update_reply_sends_nothing(self):
        for reply in ("NO_UPDATE", "  NO_UPDATE\n", "`NO_UPDATE`", "NO_UPDATE."):
            self.replies["check"] = reply
            for kind in ("followup", None):
                task = {"id": "fab12", "summary": "Follow-up: x"}
                if kind:
                    task["kind"] = kind
                self.scheduled(task, "check")
        self.assertEqual(self.tg.sent, [], "nothing changed: nothing sent, for follow-ups and plain tasks")
        for reply in ("NO_UPDATE: the hotel hasn't replied", "No update", "claude error: NO_UPDATE"):
            self.replies["check"] = reply
            self.scheduled({"id": "t1", "summary": "Daily"}, "check")
            self.assertEqual(self.tg.texts()[-1], f"**⏰ t1 · Daily**\nRan on claude\\-main\\.\n\n{reply}")
        self.replies["NO_UPDATE"] = "NO_UPDATE"
        self.say("NO_UPDATE")  # a chat reply is always sent
        self.assertEqual(self.tg.texts()[-1], "[claude-main] NO_UPDATE")

    def test_parse_reply_limit_fields(self):
        out = json.dumps({"session_id": "s", "text": "", "error": "limit!", "limited": True, "resets": "Mon"})
        self.assertEqual(tb.parse_reply("claude", 1, out, ""), ("s", "claude error: limit!", {"resets": "Mon"}))
        out = json.dumps({"session_id": "s", "text": "hi", "error": None})
        self.assertEqual(tb.parse_reply("codex", 0, out, ""), ("s", "hi", None))


class LambdaCallbackTest(unittest.TestCase):
    """The wake-bot Lambda's "chat:" taps: the old usage-limit card's buttons are out of date."""

    @classmethod
    def setUpClass(cls):
        os.environ.update(INSTANCE_ID="i-1", SECRETS_PREFIX="/ra/secrets", ALLOWED_USER_IDS=USER,
                          CHAT_QUEUE_URL="https://sqs/q")
        support.add_wake_bot_src()
        import bridge_taps
        import handler
        import telegram_bot
        import telegram_cards
        cls.h, cls.bt, cls.tg_cards, cls.tb = handler, bridge_taps, telegram_cards, telegram_bot

    def chat_tap(self, cq):
        """The chat: button handler (bridge_taps) on the tap Telegram's callback query becomes."""
        return self.bt.handle_chat_callback(self.tg_cards.parse(cq))

    def setUp(self):
        self.queued, self.api = [], []
        h = self.h
        self.addCleanup(setattr, self.tb, "telegram_api", self.tb.telegram_api)
        saved = {k: getattr(h, k) for k in ("sqs", "instance", "secret",
                                             "CHAT_QUEUE_URL", "ALLOWED_USER_IDS")}
        self.addCleanup(lambda: [setattr(h, k, v) for k, v in saved.items()])
        # Another test module may have imported handler first with a different env.
        h.CHAT_QUEUE_URL, h.ALLOWED_USER_IDS = "https://sqs/q", {USER}
        h.sqs = types.SimpleNamespace(send_message=lambda QueueUrl, MessageBody: self.queued.append(
            json.loads(MessageBody)))
        h.instance = lambda: {"State": {"Name": "running"}}
        self.tb.telegram_api = lambda method, **kw: self.api.append((method, kw))

    def tap(self, data, user=USER, label=None, text="⏳ Usage limit reached\nAgent: claude"):
        label = label or ("Wait" if data == "chat:wait" else "Continue with codex")
        return self.chat_tap({
            "id": "cb1", "data": data, "from": {"id": int(user)},
            "message": {"message_id": 7, "chat": {"id": 1}, "text": text,
                        "reply_markup": {"inline_keyboard": [[{"text": label, "callback_data": data}]]}}})

    def test_old_continue_and_wait_buttons_are_out_of_date(self):
        """The usage-limit card no longer has buttons (the chat switches by itself): a card sent before the deploy
        queues nothing, from the owner or anyone else."""
        for data in ("chat:fallback:codex", "chat:fallback:codex-alt:deadbeef", "chat:wait"):
            with self.subTest(data=data):
                self.tap(data)
                self.assertEqual(self.api[-1][1]["text"], self.bt.BUTTON_OUT_OF_DATE)
        for data, user in (("chat:fallback:codex", "999"), ("chat:fallback:../x", USER), ("chat:rm", USER)):
            self.tap(data, user)
            self.assertEqual(self.api[-1][1]["text"], "Not allowed.")
        self.assertEqual(self.queued, [])

    def test_usage_limit_notice_with_an_unreadable_history_warning(self):
        """A Switch model ▸ history that couldn't be read ends the usage-limit notice with its warning, so its title
        stays its first line; the notice has no buttons."""
        from chat import chat_handoff
        warning = chat_handoff.UNREADABLE.format(label="Claude (alt)")
        tg = FakeTelegram()
        tb.limit_notice(notice_sender(tg), {"chat_id": 1, "message_id": 3}, "pro", {"resets": "9pm"},
                        note="Global chain exhausted.", last=warning)
        sent = tg.sent[-1]
        self.assertEqual(sent["text"], "⏳ Usage limit reached\nProfile: pro\nResets: 9pm\nGlobal chain exhausted."
                                       "\n\n" + warning)
        self.assertIsNone(sent["buttons"])
        tb.limit_notice(notice_sender(tg), {"chat_id": 1, "message_id": 3}, "pro",
                        {"unavailable": "at capacity", "resets": "9pm"})
        self.assertEqual(tg.sent[-1]["text"], "⚠️ Profile unavailable\nProfile: pro\nReason: at capacity")

    def test_webhook_routes_chat_prefix_but_not_task_buttons(self):
        h = self.h
        h.secret = lambda name: "s3cret"
        called = []
        bt = self.bt
        saved = bt.handle_chat_callback
        self.addCleanup(setattr, bt, "handle_chat_callback", saved)
        bt.handle_chat_callback = lambda tap: called.append(tap.data) or h.http(200, "ok")
        event = {"body": json.dumps({"callback_query": {"id": "c", "data": "chat:new"}})}
        self.tb.handle_telegram(event, {"x-telegram-bot-api-secret-token": "s3cret"})
        self.assertEqual(called, ["chat:new"])


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class UnattendedReplayTest(unittest.TestCase):
    chain = ["claude-alt", "claude-main", "codex-alt"]
    trace_id = "t_0123456789abcdef"

    def execute(self, replies, *, saved=None, rules=None, chain=None, during_attempt=None,
                login_check=None, before_turn=None, prompts=None):
        task = {"id": "t1234", "account": "alt", "account_source": "inherited"} | (saved or {})
        msg = {"chat_id": 1, "user_id": USER, "text": "Private task prompt", "trace_id": self.trace_id}
        state = {"chain": chain or self.chain, "rules": rules or {}}
        calls, events = [], []
        tg = FakeTelegram(ids=True)

        def start(agent, account, session, env, *_args, **_kwargs):
            self.assertIsNone(session)
            self.assertEqual(env["RA_TRACE_ID"], self.trace_id)
            self.assertEqual(env["RA_UNATTENDED_ROUTE"], "1")
            calls.append((agent, account))
            response = replies[agent, account]
            if isinstance(response, OSError):
                raise response
            return types.SimpleNamespace(returncode=response[0] if response else None, response=response,
                                         env={key: value for key, value in env.items() if value is not None})

        def collect(proc, prompt, turn, *_):
            if not prompt:
                return "", "", False
            if prompts is not None:
                prompts.append(calls[-1])
            _, snippet, stream, stderr, timed_out = proc.response
            if turn is not None:
                turn.aborted = True
            parsed = provider_call(calls[-1][0], snippet, stream, proc.env) if snippet else None
            if during_attempt:
                during_attempt()
            return json.dumps(parsed) if parsed else "", stderr, timed_out

        with mock.patch.object(tb.job_routes, "load", return_value=state), \
                mock.patch.object(tb.accounts, "logged_in", side_effect=login_check, return_value=True), \
                mock.patch.object(tb.accounts, "start_chat", side_effect=start), \
                mock.patch.object(tb.gpu_wake, "before_turn", side_effect=before_turn, return_value=None), \
                mock.patch.object(tb, "instructions", return_value=""), \
                mock.patch.object(tb, "collect", side_effect=collect), \
                mock.patch.object(chat_turn, "collect", side_effect=collect), \
                mock.patch.object(chat_turn, "kill_group"), \
                mock.patch.object(tb.turn_record, "kill_strays"), \
                mock.patch.object(task_alerts.Run, "failed") as failed, \
                mock.patch.object(tracing, "append", side_effect=lambda _, event: events.append(event)):
            tb.run_task(notice_sender(tg), ["claude", "codex", "local", "deepseek"], msg, task)
        routed = [e for e in events if e.get("action") == "route.resolve" or e["type"] == "turn"]
        self.assertEqual({e["trace_id"] for e in routed}, {self.trace_id})
        return calls, events, tg.texts(), failed.call_count

    @staticmethod
    def claude(*events, rc=1, timed_out=False, terminal=CLAUDE_LIMIT):
        stream = jsonl(CLAUDE_INIT, CLAUDE_RATE_STATUS, *events, terminal)
        return rc, "claude_chat_json", stream, "", timed_out

    @staticmethod
    def codex(text=None, gateway=False, terminal_only=False):
        events = [] if terminal_only else [{"type": "thread.started", "thread_id": "codex-thread"},
                                           {"type": "turn.started"}]
        if text:
            events.append({"type": "turn.failed", "error": {"message": text}})
        else:
            events.extend([{"type": "item.completed", "item": {"type": "agent_message", "text": "NO_UPDATE"}},
                           {"type": "turn.completed"}])
        snippet = "codex_parse '' 1 ''" if text else "codex_parse '' 0 ''"
        if gateway:
            snippet += " | local_finish 1 15"
        return 0, snippet, jsonl(*events), "", False

    @staticmethod
    def decisions(events):
        return [(e["meta"]["position"], e["meta"]["candidate"], e["outcome"], e["reason"]) for e in events
                if e.get("action") == "route.resolve" and e["outcome"] != "started"]

    def test_alt_limit_then_main_limit_then_codex_alt(self):
        replies = {("claude", "alt"): self.claude(CLAUDE_EXTRA_STATUS,
                                                  claude_assistant(CLAUDE_WORK_LIMIT["result"], "rate_limit"),
                                                  terminal=CLAUDE_WORK_LIMIT),
                   ("claude", "main"): self.claude(), ("codex", "alt"): self.codex()}
        for saved in ({}, {"kind": "followup"}):
            calls, events, notices, failures = self.execute(replies, saved=saved)
            self.assertEqual(calls, list(replies))
            self.assertEqual(self.decisions(events), [(1, "claude-alt", "retry", "quota"),
                                                      (2, "claude-main", "retry", "quota"),
                                                      (3, "codex-alt", "ok", "completed")])
            self.assertEqual([e["outcome"] for e in events if e["type"] == "turn"], ["limited", "limited", "ok"])
            self.assertEqual((notices, failures), ([], 0))

    def test_retries_start_failure_codex_auth_and_gateway_capacity_or_quota(self):
        replies = {("claude", "alt"): FileNotFoundError("private path"),
                   ("codex", "alt"): self.codex("unexpected status 401 Unauthorized: fake credential detail"),
                   ("local", "main"): self.codex(GATEWAY_ADMISSION_REFUSAL, True),
                   ("deepseek", "main"): self.codex("unexpected status 429 Too Many Requests: budget", True),
                   ("codex", "main"): self.codex()}
        calls, events, notices, failures = self.execute(
            replies, chain=["claude-alt", "codex-alt", "local", "deepseek-flash", "codex-main"])
        self.assertEqual(calls, list(replies))
        self.assertEqual(self.decisions(events), [(1, "claude-alt", "retry", "start_failed"),
                                                  (2, "codex-alt", "retry", "auth"),
                                                  (3, "local", "retry", "capacity"),
                                                  (4, "deepseek-flash", "retry", "quota"),
                                                  (5, "codex-main", "ok", "completed")])
        for private in ("private path", "Private task prompt", "fake credential detail"):
            self.assertNotIn(private, json.dumps(events))
        self.assertEqual((notices, failures), ([], 0))

    def test_terminal_503_without_explicit_rejection_stops_each_codex_backed_route(self):
        for route, agent, account in (("codex-alt", "codex", "alt"), ("local", "local", "main"),
                                      ("deepseek-flash", "deepseek", "main")):
            for body in ("upstream request timed out", "stream disconnected", "Service Unavailable",
                         '{"detail":{"error":"model budget unavailable","by":"ra-gateway"},'
                         '"message":"stream disconnected"}',
                         '{"detail":{"error":"upstream timeout","by":"ra-gateway"}}'):
                with self.subTest(route=route, body=body):
                    failure = "unexpected status 503 Service Unavailable: " + body
                    response = self.codex(failure, gateway=agent != "codex", terminal_only=True)
                    calls, events, _, failures = self.execute({(agent, account): response},
                                                              chain=[route, "claude-alt"])
                    self.assertEqual(calls, [(agent, account)])
                    self.assertEqual(self.decisions(events), [(1, route, "error", "replay_unverified")])
                    self.assertEqual(failures, 1)

    def test_native_adapter_reports_workdir_failure_before_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            for agent in ("claude", "codex"):
                with self.subTest(agent=agent):
                    parsed = provider_call(agent, "provider_chat", "prompt",
                                           ROUTE_ENV | {"RA_WORKDIR": tmp + "/missing", "RA_ACCOUNT_DIR": tmp})
                    limit = tb.parse_reply(agent, 0, json.dumps(parsed), "")[2]
                    self.assertEqual(limit["safe_retry"], "start_failed")

    def test_pin_uses_the_kind_mode_after_a_safe_failure(self):
        for mode, called in (
            ("down", [("claude", "main"), ("codex", "alt")]),
            ("top", [("claude", "main"), ("claude", "alt"), ("codex", "alt")]),
            ("none", [("claude", "main")]),
        ):
            with self.subTest(mode=mode):
                rules = {"task": {"ref": "claude-alt", "mode": mode}}
                replies = {key: self.claude() if key[0] == "claude" else self.codex(
                    "Quota exceeded. Check your plan and billing details.") for key in called}
                calls, events, notices, failures = self.execute(
                    replies, saved={"profile_id": "claude-main"}, rules=rules)
                self.assertEqual(calls, called)
                self.assertEqual([outcome for _, _, outcome, _ in self.decisions(events)],
                                 ["retry"] * len(called))
                self.assertEqual(sum(e.get("action") == "route.exhausted" for e in events), 1)
                self.assertIn("Fallback is disabled." if mode == "none" else "Global chain exhausted.", notices[0])
                self.assertEqual(failures, 1)

    def test_activity_timeout_stderr_cutoff_and_task_failure_all_stop(self):
        for response, reason in (
            (self.claude(CLAUDE_EXTRA_STATUS,
                         {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
                         {"type": "user", "message": {"content": [{"type": "tool_result", "content": "done"}]}},
                         terminal=CLAUDE_WORK_LIMIT),
             "replay_unverified"),
            (self.claude(claude_assistant("Saved the report")), "replay_unverified"),
            (self.claude(terminal=CLAUDE_WORK_LIMIT | {"usage": {
                "output_tokens": 0, "server_tool_use": {"web_search_requests": 1}}}), "replay_unverified"),
            (self.claude(rc=137), "replay_unverified"),
            (self.claude(timed_out=True), "timeout"),
            ((1, None, "", CLAUDE_LIMIT["result"], False), "replay_unverified"),
            ((1, None, "", "stream cutoff", False), "provider_error"),
            ((1, "claude_chat_json", jsonl(CLAUDE_INIT, CLAUDE_LIMIT | {
                "subtype": "error_during_execution", "result": "Task failed"}), "", False), "provider_error"),
        ):
            with self.subTest(reason=reason, response=response):
                calls, events, notices, failures = self.execute({("claude", "alt"): response})
                self.assertEqual(calls, [("claude", "alt")])
                self.assertEqual(self.decisions(events)[0][-1], reason)
                self.assertFalse(any(e.get("action") == "route.exhausted" for e in events))
                self.assertEqual((len(notices), failures), (1, 1))

    def test_aborted_turn_never_replays_a_verified_limit(self):
        turn = tb.Turn("1", "task")
        set_current_turn(turn)
        self.addCleanup(set_current_turn, None)
        calls, events, notices, failures = self.execute({("claude", "alt"): self.claude()})
        self.assertEqual(calls, [("claude", "alt")])
        self.assertEqual(self.decisions(events), [(1, "claude-alt", "aborted", "cancelled")])
        self.assertEqual((notices, failures), ([], 0))

    def test_owner_cancel_command_blocks_replay_without_interrupting_the_running_attempt(self):
        from test_wake_bot_tasks import FakeScheduler, eventbridge_schedules, tasks

        for response, decision in ((self.claude(), ("aborted", "cancelled")),
                                   (self.codex("Selected model is at capacity. Please try a different model."),
                                    ("aborted", "cancelled")),
                                   ((0, "claude_chat_json", jsonl(CLAUDE_INIT, CLAUDE_LIMIT | {
                                       "is_error": False, "result": "The report is ready."}), "", False),
                                    ("ok", "completed"))):
            with self.subTest(decision=decision, response=response):
                decisions = tb.chat_decisions
                scheduler = FakeScheduler()
                scheduler.create_schedule(Name="t1234", Target={"Input": '{"scheduled_task":{"id":"t1234"}}'})
                objects = {}
                bucket = "activity-bucket"
                bridge = types.SimpleNamespace(activity_bucket=bucket)

                def paginate(Bucket, Prefix, StartAfter):
                    self.assertEqual(Bucket, bucket)
                    return [{"Contents": [{"Key": key} for key in objects if key.startswith(Prefix)
                                           and key > StartAfter]}]

                def cancel():
                    self.assertIn("Task cancelled", tasks.handle_command("cancel", "/cancel t1234", 1, USER))
                    self.assertNotIn("t1234", scheduler.schedules)
                    self.assertTrue(objects)

                agent = "codex" if response[1].startswith("codex_parse") else "claude"
                chain = ["codex-alt", "claude-alt"] if agent == "codex" else self.chain
                s3 = types.SimpleNamespace(get_paginator=lambda _: types.SimpleNamespace(paginate=paginate))
                activity = tasks.activity
                with mock.patch.object(eventbridge_schedules, "sched", scheduler), \
                        mock.patch.object(activity, "push"), \
                        mock.patch.object(activity, "write", side_effect=lambda ev: objects.update(
                            {activity.event_key(ev): ev})), \
                        mock.patch.object(decisions, "_bridge", [bridge]), \
                        mock.patch.object(decisions, "s3_client", return_value=s3):
                    calls, events, notices, failures = self.execute({(agent, "alt"): response},
                                                                      chain=chain, during_attempt=cancel)
                self.assertEqual(calls, [(agent, "alt")])
                self.assertEqual(self.decisions(events), [(1, f"{agent}-alt", *decision)])
                self.assertEqual(failures, 0)
                if decision[0] == "ok":
                    self.assertIn("The report is ready.", notices[0])
                else:
                    self.assertEqual(notices, [])

    def test_cancellation_read_failure_stops_replay_and_preserves_limit_notice(self):
        decisions = tb.chat_decisions
        bridge = types.SimpleNamespace(activity_bucket="activity-bucket")
        s3 = mock.Mock()
        s3.get_paginator.return_value.paginate.return_value = [{"Contents": []}]
        error = OSError("private diagnostics")
        for reads, expected in (
            ([error], [(1, "claude-alt", "limited", "cancellation_unverified")]),
            ([s3, error], [(1, "claude-alt", "retry", "quota"),
                           (2, "claude-main", "refused", "cancellation_unverified")]),
        ):
            with self.subTest(reads=reads):
                prompts = []
                with mock.patch.object(decisions, "_bridge", [bridge]), \
                        mock.patch.object(decisions, "s3_client", side_effect=reads):
                    _, events, notices, failures = self.execute(
                        {("claude", "alt"): self.claude(), ("claude", "main"): None}, prompts=prompts)
                self.assertEqual(prompts, [("claude", "alt")])
                self.assertEqual(self.decisions(events), expected)
                self.assertEqual((len(notices), failures), (1, 1))
                self.assertIn("claude-alt", notices[0])

    def test_cancel_after_retry_decision_during_login_or_gpu_preflight(self):
        from test_wake_bot_tasks import FakeScheduler, eventbridge_schedules, tasks

        for during in ("login", "gpu"):
            with self.subTest(during=during):
                scheduler = FakeScheduler()
                scheduler.create_schedule(Name="t1234", Target={"Input": '{"scheduled_task":{"id":"t1234"}}'})
                objects = {}
                checked = False
                activity = tasks.activity
                decisions = tb.chat_decisions
                bridge = types.SimpleNamespace(activity_bucket="activity-bucket")

                def cancel():
                    self.assertIn("Task cancelled", tasks.handle_command("cancel", "/cancel t1234", 1, USER))

                def logged_in(agent, account, *_args, **_kwargs):
                    if during == "login" and (agent, account) == ("claude", "main"):
                        cancel()
                    return True

                def warm_up(_root, _agent, _tg, _chat, _trace, _extra):
                    if during == "gpu" and checked:
                        cancel()

                def paginate(Bucket, Prefix, StartAfter):
                    nonlocal checked
                    self.assertEqual(Bucket, bridge.activity_bucket)
                    checked = True
                    keys = [{"Key": key} for key in objects if key.startswith(Prefix) and key > StartAfter]
                    return [{"Contents": keys}]

                s3 = types.SimpleNamespace(get_paginator=lambda _: types.SimpleNamespace(paginate=paginate))
                prompts = []
                with mock.patch.object(eventbridge_schedules, "sched", scheduler), \
                        mock.patch.object(activity, "push"), \
                        mock.patch.object(activity, "write", side_effect=lambda ev: objects.update(
                            {activity.event_key(ev): ev})), \
                        mock.patch.object(decisions, "_bridge", [bridge]), \
                        mock.patch.object(decisions, "s3_client", return_value=s3):
                    calls, events, notices, failures = self.execute(
                        {("claude", "alt"): self.claude(), ("claude", "main"): None},
                        login_check=logged_in, before_turn=warm_up, prompts=prompts)
                self.assertEqual(calls, [("claude", "alt"), ("claude", "main")])
                self.assertEqual(prompts, [("claude", "alt")])
                self.assertEqual(self.decisions(events), [(1, "claude-alt", "retry", "quota"),
                                                          (2, "claude-main", "aborted", "cancelled")])
                self.assertEqual((notices, failures), ([], 0))

    def test_cancellation_orders_storage_before_scheduler_and_blocks_in_flight_replay(self):
        from datetime import datetime, timezone

        from test_wake_bot_tasks import NOW, FakeScheduler, eventbridge_schedules, tasks, telegram_bot

        for entry, task_id, kind in (("command", "t1234", "task"), ("button", "f1234", "followup"),
                                     ("request", "t1234", "task")):
            for failure in (None, "storage", "scheduler"):
                with self.subTest(entry=entry, failure=failure):
                    scheduler = FakeScheduler()
                    task = {"id": task_id, "kind": kind}
                    scheduler.create_schedule(Name=task_id, State="ENABLED", ScheduleExpression="at(2026-11-25T20:30:00)",
                                              Target={"Input": json.dumps({"scheduled_task": task})})
                    activity = tasks.activity
                    decisions = tb.chat_decisions
                    bridge = types.SimpleNamespace(activity_bucket="activity-bucket")
                    since = datetime.now(timezone.utc)
                    objects = {}
                    before_write = []
                    attempts = []
                    prompts = []

                    def paginate(Bucket, Prefix, StartAfter):
                        self.assertEqual(Bucket, bridge.activity_bucket)
                        return [{"Contents": [{"Key": key} for key in objects if key.startswith(Prefix)
                                               and key > StartAfter]}]

                    def write(ev):
                        if ev["action"] == "cancel_intent":
                            # The PUT is still in progress. A healthy reader cannot see its object yet.
                            before_write.append((scheduler.schedules[task_id]["State"],
                                                 decisions.task_cancelled(kind, task_id, since)))
                            if failure == "storage":
                                raise OSError("storage unavailable")
                        objects[activity.event_key(ev)] = ev

                    def mutate(**kwargs):
                        # A replay reading at the Scheduler boundary can already see the intent.
                        self.assertIs(decisions.task_cancelled(kind, task_id, since), True)
                        self.assertFalse(any(ev["outcome"] == "cancelled" for ev in objects.values()))
                        attempts.append(task_id)
                        if failure == "scheduler" and len(attempts) == 1:
                            raise RuntimeError("Scheduler throttled the request")
                        change_schedule(**kwargs)

                    def cancel():
                        if entry == "command":
                            return tasks.handle_command("cancel", f"/cancel {task_id}", 1, USER)
                        if entry == "button":
                            response = telegram_bot.handle_callback_query(
                                {"id": "cq", "from": {"id": USER}, "data": f"task:del:{task_id}",
                                 "message": {"chat": {"id": 1}, "message_id": 5}}, {})
                            if response["body"] == "ok":
                                observe_group.assert_not_called()
                                return toast.call_args.args[1]
                            return json.loads(response["body"])["text"]
                        return tasks.handle_request({"action": "cancel", "id": task_id})

                    def check_result(result, ok):
                        if entry == "request":
                            self.assertIs(result["ok"], ok)
                            if not ok:
                                self.assertIs(result["retryable"], True)
                                self.assertIn("Try again", result["error"])
                                self.assertIn("Scheduler throttled" if failure == "scheduler" else "still in place",
                                              result["error"])
                        elif ok:
                            self.assertRegex(result, r"Task cancelled|Cancelled")
                        else:
                            self.assertIn("Try again", result)
                            self.assertIn("Scheduler" if failure == "scheduler" else "still in place", result)

                    def logged_in(agent, account, *_args, **_kwargs):
                        if (agent, account) == ("claude", "main"):
                            check_result(cancel(), failure is None)
                        return True

                    def outcomes():
                        return [(ev["action"], ev["outcome"]) for ev in objects.values()]

                    s3 = types.SimpleNamespace(get_paginator=lambda _: types.SimpleNamespace(paginate=paginate))
                    method = "update_schedule" if kind == "followup" else "delete_schedule"
                    change_schedule = getattr(scheduler, method)
                    with mock.patch.object(eventbridge_schedules, "sched", scheduler), \
                            mock.patch.object(tasks, "now_local", return_value=NOW), \
                            mock.patch.object(tasks, "is_owner", return_value=True), \
                            mock.patch.object(tasks.h, "observe_group") as observe_group, \
                            mock.patch.object(telegram_bot, "answer_callback") as toast, \
                            mock.patch.object(scheduler, method, side_effect=mutate), \
                            mock.patch.object(activity, "push"), \
                            mock.patch.object(activity, "write", side_effect=write), \
                            mock.patch.object(decisions, "_bridge", [bridge]), \
                            mock.patch.object(decisions, "s3_client", return_value=s3):
                        calls, events, notices, failures = self.execute(
                            {("claude", "alt"): self.claude(),
                             ("claude", "main"): self.claude(rc=0, terminal=CLAUDE_LIMIT | {
                                 "is_error": False, "result": "NO_UPDATE"})},
                            saved=task, login_check=logged_in, prompts=prompts)
                        self.assertEqual(calls, [("claude", "alt"), ("claude", "main")])
                        self.assertEqual((notices, failures), ([], 0))
                        self.assertEqual(before_write, [("ENABLED", False)])
                        if failure:
                            self.assertEqual(scheduler.schedules[task_id]["State"], "ENABLED")
                        if failure == "storage":
                            self.assertEqual(attempts, [])
                            self.assertEqual(outcomes(), [("cancel", "failed")])
                            self.assertEqual(prompts, calls)
                            self.assertIs(decisions.task_cancelled(kind, task_id, since), False)
                            continue
                        self.assertEqual(attempts, [task_id])
                        self.assertEqual(prompts, [("claude", "alt")])
                        self.assertEqual(self.decisions(events), [(1, "claude-alt", "retry", "quota"),
                                                                  (2, "claude-main", "aborted", "cancelled")])
                        if failure == "scheduler":
                            self.assertEqual(outcomes(), [("cancel_intent", "done"), ("cancel", "failed")])
                            self.assertIs(decisions.task_cancelled(kind, task_id, since), True)
                            check_result(cancel(), True)
                            self.assertEqual(before_write, [("ENABLED", False), ("ENABLED", True)])
                            self.assertEqual(attempts, [task_id, task_id])
                        self.assertEqual(outcomes()[-1], ("cancel", "cancelled"))
                        if kind == "followup":
                            self.assertEqual(scheduler.schedules[task_id]["State"], "DISABLED")
                        else:
                            self.assertNotIn(task_id, scheduler.schedules)


if __name__ == "__main__":
    unittest.main()
