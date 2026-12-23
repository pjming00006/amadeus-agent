"""Webhook to busy chat worker and back, with a provider paused on a pipe and no external calls."""

import io
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import support
import test_wake_bot_telegram_replay as webhook
from test_chat_fallback import CLAUDE_LIMIT, jsonl, provider_call
from test_telegram_bridge import FakeSQS
from test_local_provider import GatewayChatHarness
from chat import chat_bridge, chat_turn, live_reply, owner_notice, provider_progress, turn_core as tb
from chat import telegram_api, telegram_preview
from ra_common.user_settings import Store
from chat.turn_channel import Process, poll_thread
from chat.notice_format import md_escape
from chat import chat_decisions, chat_files, chat_handoff, chat_quotes, chat_reactions, telegram_failures


def setUpModule():
    webhook.setUpModule()


FAKE = """
import json, os, sys
sys.stdin.read()
write = os.environ.get("RA_PROGRESS_FD")
if write:
    for event in ["unknown hidden", "progress NO_UPDATE", "progress debug: hidden", "progress token=hidden",
                  "progress " + sys.argv[2]]:
        os.write(int(write), event.encode())
control = int(sys.argv[1])
command = os.read(control, 1)
if command == b"p":
    os.write(int(write), b"progress Outdated.")
    command = os.read(control, 1)
if command == b"a":
    os.write(int(write), b"progress **Done.**")
    command = os.read(control, 1)
if command == b"d":
    for event in ("delta 0 First ", "delta 1 answer"):
        os.write(int(write), event.encode())
    os.read(control, 1)
print(json.dumps({
    b"q": dict(error="Quota exceeded.", safe_retry="quota", limited=True),
    b"u": dict(error="Quota exceeded.", limited=True),
    b"e": dict(error="Provider failure"),
    b"f": dict(session_id="session", text="Done.", texts=["Done."]),
    b"s": dict(session_id="session", text="NO_UPDATE")
}.get(command, dict(session_id="session", text="**Done.**", texts=["Checking now.", "**Done.**"]))))
"""

REAL_BEFORE_TURN = tb.gpu_wake.before_turn
FLOOD = {"ok": False, "error_code": 429, "parameters": {"retry_after": 90}}


MARKDOWN_SECRETS = (md_escape("xapp-1-TEST-hidden"), md_escape("ghp_" + "A" * 36),
                    "[report](<https://reader:hidden words@example.invalid/report>)",
                    "[report](https://reader:hidden words@example.invalid/report)",
                    "[report](https://reader:hidden (words)@example.invalid/report)",
                    r"[report](https://reader:hidden \)words@example.invalid/report)",
                    "_Password_: hidden", "__Password__ = hidden", "*Password*: hidden",
                    "[_Password_](https://example.invalid): hidden",
                    "~~Password~~: hidden", "_API" + md_escape("_key") + "_: hidden")


INTERNAL_MESSAGES = (
    '```json\n{"function_call":{"name":"lookup","arguments":"hidden"}}\n```',
    '```json\n{"tool_calls":[{"function":{"name":"lookup","arguments":"hidden"}}]}\n```',
    "> API Error: 401 hidden", "## [DEBUG] hidden",
)


def private_messages():
    reaction = dict(emoji=["👍"], msg_at=70000)
    decision = dict(source="email", rid="d123", subject="hidden", last=70000,
                    parts=[("owner", "approved", None, "approve")])
    return (
        "_https://reader:hidden@example.invalid/path_",
        "//reader:hidden@example.invalid/path",
        '```json\n{"input":{"command":"hidden","arg":"} \\" {"},"type":"tool_use"}\n```',
        chat_quotes.with_reply("Question", {"from": "owner", "text": "hidden"}),
        chat_quotes.with_reply("Question", {"from": "bot", "text": "hidden", "partial": True}),
        chat_reactions.line(reaction, "UTC", 70100),
        chat_reactions.line(dict(reaction, removed=True, excerpt="hidden"), "UTC", 70100),
        chat_decisions.line_of(decision, "UTC", 70100),
        chat_decisions.line_of(decision, "UTC", 170100),
        chat_files.file_line(Path("hidden"), {"name": "file.txt"}),
    )


class Client(telegram_api.Telegram):
    def __init__(self):
        super().__init__("offline")
        self.calls = []
        self.delivered = []
        self.fail = False

    def _request(self, method, params, preview=False):
        if method == "sendChatAction":
            return {"ok": True}
        self.calls.append((method, params, preview))
        if preview and self.fail:
            return {"ok": False, "error_code": 400}
        self.delivered.append(params)
        if method in ("deleteMessage", "sendMessageDraft"):
            return {"ok": True, "result": True}
        return {"ok": True, "result": {"message_id": params.get("message_id", len(self.calls) + 90)}}


def stream(tag, **fields):
    return dict(type="stream_event", session_id="claude-thread", parent_tool_use_id=None,
                uuid="event-id", event=dict(type=tag, **fields))


def message(key, content=()):
    return dict(type="message", role="assistant", id=key, model="model", content=list(content),
                stop_reason=None, stop_sequence=None, usage=dict(input_tokens=10, output_tokens=1))


def start_message(key):
    return stream("message_start", message=message(key)) | {"api_message_id": key, "ttft_ms": 123}


def start_block(index, kind="text", **fields):
    if kind == "text":
        fields["text"] = ""
    return stream("content_block_start", index=index, content_block=dict(type=kind, **fields))


def chunk(text, index=0):
    return stream("content_block_delta", index=index, delta=dict(type="text_delta", text=text))


def completed(key, **block):
    return dict(type="assistant", session_id="claude-thread", parent_tool_use_id=None,
                uuid="assistant-id", message=message(key, [block]))


def finish_message(key, text, index=0):
    return [completed(key, type="text", text=text), stream("content_block_stop", index=index),
            stream("message_delta", delta=dict(stop_reason="end_turn", stop_sequence=None), usage=dict(output_tokens=5)),
            stream("message_stop")]


def result(text):
    return dict(type="result", subtype="success", session_id="claude-thread", is_error=False,
                result=text, num_turns=2, usage=dict(input_tokens=10, output_tokens=5),
                modelUsage={"model": {"contextWindow": 200000}}, duration_ms=420, total_cost_usd=0.01)


class LiveTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = Client()
        self.events, self.runs, self.sessions = [], [], []
        self.launches, self.prompts = [], []
        self.note = "Checking now."
        self.settings = {}
        self.store = Store(None, None, {"timezone": "UTC"})
        self.store.read = lambda: ({"values": self.settings.copy()}, None)
        self.enterContext(patch.object(tb.host_config, "owner_settings_store", return_value=self.store))
        self.enterContext(patch.object(tb.host_config, "chat_fallback", return_value=[]))
        self.enterContext(patch.multiple(tb, STATE_FILE=tmp / "chats.json", instructions=lambda _: "",
                                         default_agent=lambda: "fake", chat_agents=lambda: ["fake"],
                                         load_route_state=lambda _: {}))
        self.enterContext(patch.object(tb.accounts, "start_chat", side_effect=self.start))
        self.enterContext(patch.object(tb.gpu_wake, "before_turn", return_value=None))
        self.enterContext(patch.object(tb.turn_record, "kill_strays"))
        self.enterContext(patch.object(tb.job_routes, "problem", return_value=None))
        self.enterContext(patch.object(tb.tracing, "append", side_effect=lambda _, event: self.events.append(event)))
        self.record = self.enterContext(patch.object(tb.transcript_record, "record"))
        self.queue = FakeSQS()
        self.bridge = chat_bridge.Bridge(support.notice_sender(self.client), self.queue, "q", {"42", "43"},
                                         {}, activity=lambda: 0, owner="42")
        self.enterContext(patch.object(telegram_preview.Group, "interval", 0.03))
        self.enterContext(patch.object(telegram_preview.Private, "interval", 0.03))
        self.bridge.start()
        self.addCleanup(self.cleanup_runs)

    def cleanup_runs(self):
        for proc, control in self.runs:
            os.close(control)
            if proc.poll() is None:
                chat_turn.kill_group(proc)
        self.wait(lambda: not self.bridge.running)

    def start(self, agent, account, session, extra, root, *, pass_fds=(), **kwargs):
        self.sessions.append(session)
        self.launches.append((agent, extra.get("RA_PROGRESS_FD"), pass_fds))
        reader, writer = os.pipe()
        env = {k: v for k, v in extra.items() if v is not None}
        with os.fdopen(reader, "rb"):
            command = [sys.executable, "-c", FAKE, str(reader), self.note]
            if agent == "claude" and hasattr(self, "cli_home"):
                command = self.wrapper_command(reader, session, env)
            proc = subprocess.Popen(command, text=True, pass_fds=(*pass_fds, reader), start_new_session=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        communicate = proc.communicate

        def capture(data, **options):
            if data:
                self.prompts.append((extra["RA_CONV_ID"], data))
            return communicate(data, **options)

        proc.communicate = capture
        self.runs.append((proc, writer))
        return proc

    def wait(self, condition):
        end = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), end, (len(self.runs), self.client.calls))
            time.sleep(0.01)

    def begin(self, chat, sent=None):
        n = len(self.runs)
        self.queue.send("Please check.", chat_id=chat, sent=sent)
        self.bridge.poll(wait=0)
        self.wait(lambda: len(self.runs) > n)
        return self.runs[-1]

    def progress(self):
        self.wait(lambda: any(p.get("text") == "Checking now." for _, p, _ in self.client.calls))
        self.assertIsNone(self.runs[-1][0].poll())
        self.assertNotIn("hidden", str(self.client.calls))
        return self.client.calls[-1][1]

    def complete(self):
        os.write(self.runs[-1][1], b"x")
        self.wait(lambda: not self.bridge.running)
        finals = [p for p in self.client.delivered if "Done." in p.get("text", "")]
        self.assertEqual(len(finals), 1)
        final = finals[0]
        self.assertIn("<b>Done.</b>", final["text"])
        self.assertIn("Earlier messages", final["text"])
        self.assertIn("chat:new", str(final["reply_markup"]))
        self.assertIn("Checking now.", self.record.call_args.kwargs["reply_text"])
        self.assertNotIn("Checking now.", str(self.events))
        return final

    def use_claude(self):
        self.enable_fallback()
        self.cli_home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cli = self.cli_home / "claude"
        cli.write_text("""#!/bin/bash
set -eu
test -z "${RA_PROGRESS_FD:-}"
printf '%s\\n' "$@" >"$HOME/argv"
cat >/dev/null
while IFS= read -r event <&"$CONTROL"; do
    [ "$event" != end ] || break
    printf '%s\\n' "$event"
done
""")
        cli.chmod(0o755)

    def wrapper_command(self, reader, session, env):
        env.update(HOME=str(self.cli_home), RA_TRACES=str(self.cli_home / "traces"), CONTROL=str(reader),
                   RA_MODEL="model", RA_LAUNCH_SETTINGS='{"tool_trace":"off"}',
                   PATH=f"{self.cli_home}:{os.environ['PATH']}")
        script = (f". '{support.ROOT}/host/lib/common.sh'; . '{support.ROOT}/host/providers/claude/provider.sh'; "
                  'provider_chat "$1"')
        return ["bash", "-euo", "pipefail", "-c", script, "fixture", session or ""]

    def emit(self, *events, end=False):
        os.write(self.runs[-1][1], (jsonl(*events) + ("end\n" if end else "")).encode())

    def visible(self, text):
        self.wait(lambda: any(p.get("text") == text for p in self.client.delivered))
        self.assertIsNone(self.runs[-1][0].poll())
        return next(p for p in self.client.delivered if p.get("text") == text)

    def advance_preview_clock(self):
        # Separate message timestamps while keeping the preview worker's interval clock ticking.
        previous = telegram_preview.time.monotonic
        self.enterContext(patch.object(telegram_preview, "time", wraps=time, monotonic=lambda: previous() + 1))

    def test_owner_text_is_recorded_before_the_prompt_with_the_turn_trace(self):
        trace = "t_12345678"
        with patch.object(tb.turn_record, "record") as record:
            record.side_effect = lambda *_args, **_kwargs: self.assertFalse(self.prompts)
            grant = "chats_recent_count/6/100/3"
            self.queue.send("Set /chats to show 6 recent chats.", chat_id=42, trace_id=trace, setting_request=grant)
            self.bridge.poll(wait=0)
            self.wait(lambda: self.prompts)
            record.assert_called_once_with("owner_text", self.runs[0][0].pid, origin=grant, trace_id=trace)
            self.complete()

    def test_claude_partial_before_block_end_then_tool_and_final(self):
        self.use_claude()
        self.begin(42)
        self.emit(dict(type="system", subtype="init", session_id="claude-thread"),
                  start_message("msg_1"), start_block(0), chunk("Checking "))
        draft = self.visible("Checking ")
        self.assertTrue(draft["can_stop"])
        self.assertIn("--output-format stream-json --verbose --include-partial-messages",
                      " ".join((self.cli_home / "argv").read_text().splitlines()))
        self.emit(chunk("now."), completed("msg_1", type="text", text="Checking now."),
                  stream("content_block_stop", index=0), start_block(1, "tool_use", id="tool", name="Read", input={}),
                  stream("content_block_delta", index=1, delta=dict(type="input_json_delta", partial_json="hidden")),
                  completed("msg_1", type="tool_use", id="tool", name="Read", input={"file_path": "hidden"}),
                  stream("content_block_stop", index=1), stream("message_delta", delta=dict(stop_reason="tool_use")),
                  stream("message_stop"))
        self.visible("Checking now.")
        preview = self.bridge.running["42"].preview
        progress_ms = preview.last[1]
        self.advance_preview_clock()
        self.emit(dict(type="user", parent_tool_use_id=None, message=dict(role="user", content=[
                      dict(type="tool_result", tool_use_id="tool", content="hidden")])),
                  start_message("msg_2"), start_block(0, "thinking", thinking=""),
                  stream("content_block_delta", index=0, delta=dict(type="thinking_delta", thinking="hidden")),
                  completed("msg_2", type="thinking", thinking="hidden"), stream("content_block_stop", index=0),
                  start_block(1), chunk("The answer ", 1))
        self.visible("The answer ")
        observed = preview.last[1]
        self.advance_preview_clock()
        self.emit(chunk("is **ready**.", 1))
        self.visible("The answer is **ready**.")
        self.emit(*finish_message("msg_2", "The answer is **ready**.", 1), result("The answer is **ready**."),
                  start_message("late"), start_block(0), chunk("hidden"), end=True)
        self.wait(lambda: not self.bridge.running)
        stats, = self.stats()
        self.assertEqual(stats["first_progress_ms"], progress_ms)
        self.assertLess(stats["first_progress_ms"], observed)
        self.assertEqual(stats["first_answer_ms"], observed)
        finals = [p for m, p, _ in self.client.calls if m == "sendMessage"]
        final, = finals
        self.assertIn("Earlier messages", final["text"])
        self.assertEqual(final["text"].count("Checking now."), 1)
        self.assertEqual(final["text"].count("The answer is <b>ready</b>."), 1)
        self.assertIn("claude", final["text"])
        self.assertNotIn("hidden", str((self.client.calls, self.events, self.record.call_args)))
        self.assertNotIn("The answer", str(self.events))
        self.assertEqual(len(self.runs), 1)

    def test_claude_group_stop_and_new_discard_unfinished_text(self):
        self.use_claude()
        for chat in (-100, 42):
            proc, _ = self.begin(chat)
            self.emit(start_message("msg_1"), start_block(0), chunk("Still writing."))
            partial = self.visible("Still writing.")
            if chat < 0:
                self.stop(chat, self.client.calls[0][1])
            else:
                self.assertTrue(partial["can_stop"])
                self.queue.send("/new", chat_id=chat)
                self.bridge.poll(wait=0)
            self.wait(lambda: not self.bridge.running)
            self.assertLess(proc.returncode, 0)
            self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")
            self.assertNotIn("Still writing.", str(self.record.call_args))
            self.client.delivered.clear()
            self.client.calls.clear()

    def test_claude_off_no_partials_and_resume(self):
        self.use_claude()
        for enabled in (False, True):
            self.settings["telegram_streaming"] = "on" if enabled else "off"
            self.begin(42)
            self.emit(completed("msg", type="text", text="Only result."), result("Only result."), end=True)
            self.wait(lambda: not self.bridge.running)
            argv = (self.cli_home / "argv").read_text().splitlines()
            self.assertEqual("--include-partial-messages" in argv, enabled)
            if enabled:
                self.assertEqual(argv[argv.index("--resume") + 1], "claude-thread")
            else:
                self.assertEqual([m for m, _, _ in self.client.calls], ["sendMessage"])
            self.assertEqual(sum(m == "sendMessage" and "Only result." in p["text"]
                                 for m, p, _ in self.client.calls), 1)
            self.client.calls.clear()

    def test_claude_group_answer_spans_blocks_and_replaces_preview(self):
        self.use_claude()
        self.begin(-100)
        self.emit(start_message("msg"), start_block(0), chunk("One "))
        self.visible("One ")
        observed = self.bridge.running["-100"].preview.last[1]
        self.emit(completed("msg", type="text", text="One "), stream("content_block_stop", index=0),
                  start_block(1), chunk("two.", 1))
        self.visible("One two.")
        self.emit(*finish_message("msg", "two.", 1), result("One two."), end=True)
        self.wait(lambda: not self.bridge.running)
        stats, = self.stats()
        self.assertEqual(stats["first_answer_ms"], observed)
        self.assertNotIn("first_progress_ms", stats)
        self.assertEqual([m for m, _, _ in self.client.calls].count("sendMessage"), 1)
        method, final, _ = self.client.calls[-1]
        self.assertEqual((method, final["message_id"]), ("editMessageText", 91))
        self.assertNotIn("Earlier messages", final["text"])
        self.assertEqual(final["text"].count("One two."), 1)
        self.assertNotIn("One One", str(self.client.calls))

    def test_claude_rejected_block_stays_out_of_completed_progress_and_recovery(self):
        self.use_claude()
        self.begin(42)
        first = [start_message("msg"), start_block(0), chunk("Checking. ")]
        self.emit(*first)
        self.visible("Checking. ")
        rest = [completed("msg", type="text", text="Checking. "), stream("content_block_stop", index=0),
                start_block(1), chunk("Debug: hidden", 1), *finish_message("msg", "Debug: hidden", 1)]
        self.emit(*rest, result("Public answer."), end=True)
        self.wait(lambda: not self.bridge.running)
        final, = [p["text"] for m, p, _ in self.client.calls if m == "sendMessage"]
        self.assertIn("Public answer.", final)
        self.assertNotIn("Earlier messages", final)
        self.assertNotIn("hidden", str((self.client.calls, self.events, self.record.call_args)))
        parsed = provider_call("claude", "claude_chat_json", jsonl(*first, *rest, result("")),
                               dict(RA_REPLY_TEXTS="1", RA_ORDERED_ROUTE="1"))
        self.assertEqual(parsed["texts"], [])
        self.assertNotIn("recovery", parsed)

    def test_claude_waits_for_markdown_destination_before_previewing_it(self):
        self.use_claude()
        self.begin(42)
        bad = "[report](https://reader:hidden words@example.invalid/report)"
        self.emit(start_message("msg"), start_block(0), chunk("Checking. "))
        self.visible("Checking. ")
        self.emit(chunk(bad[:-1]))
        time.sleep(0.12)  # Pause for several draft intervals before closing the destination.
        self.assertNotIn("hidden", str(self.client.calls))
        link = "See [report](https://example.invalid/public report)."
        self.emit(chunk(")"), *finish_message("msg", "Checking. " + bad),
                  start_message("next"), start_block(0), chunk(link[:-2]), chunk(")."))
        self.visible(link)
        self.emit(*finish_message("next", link), result(link), end=True)
        self.wait(lambda: not self.bridge.running)
        self.assertNotIn("hidden", str((self.client.calls, self.events, self.record.call_args)))

    def test_claude_long_answer_keeps_first_fragment_time_after_display_clipping(self):
        self.use_claude()
        self.begin(42)
        first = "Here is the answer. "
        self.emit(start_message("msg"), start_block(0), chunk(first))
        self.visible(first)
        observed = self.bridge.running["42"].preview.last[1]
        tail = "🌍" * 2010 + " Done."
        self.emit(chunk(tail))
        self.visible(telegram_preview.clip_units(first + tail, telegram_api.TG_LIMIT))
        self.emit(*finish_message("msg", first + tail), result(first + tail), end=True)
        self.wait(lambda: not self.bridge.running)
        stats, = self.stats()
        self.assertEqual(stats["first_answer_ms"], observed)
        self.assertNotIn("first_progress_ms", stats)

    def test_claude_partial_failure_never_retries_or_changes_result(self):
        self.use_claude()
        self.begin(42)
        self.emit(start_message("msg"), start_block(0), chunk("Initial "))
        self.visible("Initial ")
        self.client.fail = True
        self.emit(chunk("words."))
        self.wait(lambda: any(p.get("text") == "Initial words." for _, p, _ in self.client.calls))
        self.emit(stream("content_block_delta", index=0, delta=None), chunk("hidden"),
                  result("Corrected result."), end=True)
        self.wait(lambda: not self.bridge.running)
        self.assertEqual(len(self.runs), 1)
        self.assertIn("Corrected result.", self.record.call_args.kwargs["reply_text"])
        self.assertNotIn("Initial words.", str((self.client.delivered, self.events, self.record.call_args)))
        self.assertNotIn("hidden", str((self.client.calls, self.events, self.record.call_args)))

    def test_claude_keepalive_then_safe_switch(self):
        self.use_claude()
        self.begin(42)
        self.emit(stream("ping"), CLAUDE_LIMIT, end=True)
        self.wait(lambda: len(self.runs) == 2)
        self.progress()
        self.complete()
        self.assertEqual([a for a, _, _ in self.launches], ["claude", "codex"])
        self.assertTrue(self.stats()[0]["superseded"])

    def test_private_draft_deltas_then_one_persistent_answer(self):
        _, control = self.begin(42)
        draft = self.progress()
        self.assertTrue(draft["can_stop"])
        os.write(control, b"d")
        self.wait(lambda: self.client.calls[-1][1].get("text") == "First answer")
        self.assertEqual(self.client.calls[-1][1]["draft_id"], draft["draft_id"])
        self.complete()
        self.assertEqual([m for m, _, _ in self.client.calls].count("sendMessage"), 1)
        stats = next(e["meta"] for e in self.events if e.get("action") == "bridge.preview")
        self.assertLessEqual(stats["first_progress_ms"], stats["first_answer_ms"])
        self.assertGreaterEqual(stats["updates"], 2)

    def filtered(self, frames):
        done, preview = threading.Event(), Mock()
        preview.progress.side_effect = lambda text: done.set() if text == "Visible note." else None
        reader, writer = socket.socketpair(type=socket.SOCK_DGRAM)
        with writer:
            sequence = 0
            for frame in [*frames, b"progress Visible note."]:
                if frame == b"gap":
                    sequence += 1
                    continue
                if frame.startswith(b"delta "):
                    frame = f"delta {sequence} ".encode() + frame[6:]
                    sequence += 1
                writer.send(frame)
            timer = threading.Timer(1, done.set)
            timer.start()
            try:
                live_reply.receive(reader, done, preview)
            finally:
                timer.cancel()
        return preview

    def test_partial_snapshots_catch_up_without_repeating_or_reopening_an_old_message(self):
        preview = self.filtered([b"partial 1 First ", b"partial 1 First two words.",
                                 b"progress First two words.", b"partial 2 First again.",
                                 b"partial 1 First two words. stale", b"partial 2 First again.",
                                 b"partial 2 First again. token=hidden", b"partial 3 <analysis>hidden",
                                 b"clear 1", b"clear 2", b"partial 2 First again. stale", b"partial 3 Next."])
        self.assertEqual([(c.args[0], c.kwargs["message"]) for c in preview.answer_delta.call_args_list],
                         [("First ", 1), ("two words.", 1), ("First again.", 2), ("Next.", 3)])
        preview.invalidate.assert_called_once_with(2)
        preview.progress.assert_called_once_with("Visible note.")

    def test_paused_draft_never_refreshes_a_withdrawn_message(self):
        target = telegram_preview.Private(self.client, 42)
        target.interval, target.refresh = .01, .05
        preview = telegram_preview.Preview(target, None, "trace", time.monotonic())
        self.addCleanup(preview.close)
        preview.answer_delta("First.", message=1)
        preview.start()
        self.wait(lambda: self.client.delivered)
        preview.pause()
        preview.invalidate(1)
        before = len(self.client.delivered)
        self.wait(lambda: len(self.client.delivered) >= before + 2)
        for draft in self.client.delivered[before:]:
            self.assertEqual(draft["text"], telegram_preview.WORKING)
            self.assertTrue(draft["can_stop"])

    def test_filter_never_offers_control_frames_to_the_adapter(self):
        preview = self.filtered([b"reasoning hidden", b"progress NO_UPDATE", b"progress [Now: hidden]",
                                 b"progress [DEBUG] hidden", b"progress token=hidden",
                                 b"progress ghp_" + b"a" * 36, b"progress xoxb-123-456-abcdefgh",
                                 b"progress 123456789:" + b"A" * 35])
        preview.progress.assert_called_once_with("Visible note.")
        preview.answer_delta.assert_not_called()

    def test_quoted_credentials_and_unfinished_values_stay_out_of_previews(self):
        for key, value in ((b'{"password":', b'"example-value"}'),
                           (b"{'access_token': ", b"'example-value'}"),
                           (b'{"api_key": ', b'"example-value"}'),
                           (b"**Secret access key** = ", b"example-value"),
                           (b"aws_secret_access_key = ", b"A" * 40),
                           (b"&quot;AWS_SECRET_ACCESS_KEY&quot;: ", b"B" * 40),
                           (b"`aws_secret` ", b"C" * 40),
                           (b"aws_secret<code>", b"D" * 40),
                           (b"Bearer`", b"example-value`")):
            with self.subTest(key=key):
                preview = self.filtered([b"progress " + key + value])
                preview.progress.assert_called_once_with("Visible note.")
                preview = self.filtered([b"delta " + key + value[:-1], b"delta " + value[-1:]])
                preview.answer_delta.assert_not_called()
                preview = self.filtered([b"delta " + key[:3], b"delta " + key[3:] + value[:3],
                                         b"delta " + value[3:]])
                shown = "".join(c.args[0] for c in preview.answer_delta.call_args_list)
                self.assertTrue(key[:3].decode().startswith(shown))
        note = b'Checking the password reset flow. {"status":"pending"}'
        preview = self.filtered([b"progress " + note, b"delta The token ", b"delta count is 42."])
        preview.progress.assert_any_call(note.decode())
        self.assertEqual([c.args[0] for c in preview.answer_delta.call_args_list], ["The token ", "count is 42."])

    def test_deltas_do_not_release_partial_tokens_or_contents_of_control_blocks(self):
        for tag in (b"<system-reminder>", b"&lt;analysis&gt;hidden"):
            preview = self.filtered([b"progress " + tag, b"delta " + tag, b"delta hidden"])
            preview.progress.assert_called_once_with("Visible note.")
            preview.answer_delta.assert_not_called()
        for first, second in ((b"ghp_abc", b"d" * 34), (b"xoxb-123-", b"456-abcdefgh"),
                              (b"123456789:abc", b"A" * 32), (b"<thi", b"nk>"), (b"<analysis>", b"hidden"),
                              (b"<tool_", b"result>"), (b"sk-abc", b"a" * 20), (b"NO_UP", b"DATE"),
                              (b"[DE", b"BUG] hidden")):
            with self.subTest(first=first):
                preview = self.filtered([b"delta " + first, b"delta " + second, b"delta hidden"])
                preview.answer_delta.assert_not_called()
        preview = self.filtered([b"delta The tests ", b"delta passed."])
        self.assertEqual([c.args[0] for c in preview.answer_delta.call_args_list], ["The tests ", "passed."])

    def test_token_families_and_card_groups_never_reach_the_adapter(self):
        for secret in ("xapp-1-TEST-12345-synthetic", "ghs_" + "A" * 36, "ghu_" + "B" * 36, "ghr_" + "C" * 36,
                       "ya29." + "Ab1_" * 10, "AIza" + "abc-_" * 7, "xoxr-12345-67890-abc",
                       "4111 1111 1111 1111", "3782-822463-10005", "4000 0000 0000 0000 006"):
            with self.subTest(prefix=secret[:4]):
                preview = self.filtered([b"progress " + secret.encode()])
                preview.progress.assert_called_once_with("Visible note.")
                preview = self.filtered([b"delta Checking. ", *(b"delta " + c.encode() for c in secret),
                                         b"delta  hidden"])
                preview.answer_delta.assert_called_once_with("Checking. ")
        note = "Checking order 1234 5678 from 2026-12-12."
        preview = self.filtered([b"progress " + note.encode(), b"delta Checking order 1234 ",
                                 b"delta 5678 from 2026-12-12."])
        preview.progress.assert_any_call(note)
        preview.answer_delta.assert_called_once_with(note)

    def test_internal_context_userinfo_and_gaps(self):
        for text in ("https://reader:synthetic-value@example.invalid/", "[Feed since 09:00: hidden]",
                     "[Open loops, shared by the owner's chats (owner items first, 1 of 1): hidden]",
                     chat_handoff.heading("main", False) + " hidden", '```json\n{"type":"tool_result","content":"hidden"}\n```'):
            with self.subTest(text=text):
                preview = self.filtered([b"progress " + text.encode(), *(b"delta " + c.encode() for c in text)])
                preview.progress.assert_called_once_with("Visible note.")
                shown = "".join(c.args[0] for c in preview.answer_delta.call_args_list)
                self.assertTrue(shown in ("https://", "```json\n", "") or "https://".startswith(shown), shown)
        preview = self.filtered([b"delta Checking. ", b"gap", b"delta hidden"])
        preview.answer_delta.assert_called_once_with("Checking. ")
        preview.progress.assert_called_once_with("Visible note.")
        for text in ("See https://example.invalid/guide", "```python\nprint('hello')\n```"):
            preview = self.filtered([b"progress " + text.encode(), *(b"delta " + c.encode() for c in text)])
            preview.progress.assert_any_call(text)
            self.assertEqual("".join(c.args[0] for c in preview.answer_delta.call_args_list), text)

    def test_public_boundaries_across_every_character(self):
        for text in private_messages():
            with self.subTest(text=text):
                preview = self.filtered([b"progress " + text.encode(), *(b"delta " + c.encode() for c in text)])
                preview.progress.assert_called_once_with("Visible note.")
                shown = "".join(c.args[0] for c in preview.answer_delta.call_args_list)
                self.assertTrue(any(start.startswith(shown) for start in ("_https://", "//", "```json\n")), shown)
        for text in ("_https://example.invalid/path_", "//example.invalid/path",
                     r"See [report](https://example.invalid/public \(report).",
                     '```json\n{"example":{"value":"}"},"ok":true}\n```'):
            preview = self.filtered([b"progress " + text.encode(), *(b"delta " + c.encode() for c in text)])
            preview.progress.assert_any_call(text)
            self.assertEqual("".join(c.args[0] for c in preview.answer_delta.call_args_list), text)

    def test_formatted_private_messages_stay_out_at_every_boundary(self):
        for text in (*MARKDOWN_SECRETS, *INTERNAL_MESSAGES):
            with self.subTest(text=text):
                preview = self.filtered([b"progress " + text.encode(), *(b"delta " + c.encode() for c in text)])
                preview.progress.assert_called_once_with("Visible note.")
                shown = "".join(c.args[0] for c in preview.answer_delta.call_args_list)
                if text.startswith(("xapp", "ghp")):
                    self.assertEqual(shown, "")
                else:
                    self.assertTrue(text.partition("hidden")[0].startswith(shown))

    def stats(self):
        return [e["meta"] for e in self.events if e.get("action") == "bridge.preview"]

    def test_final_only_is_answer_latency_and_not_progress(self):
        self.note = "Done."
        _, gate = self.begin(42)
        self.wait(lambda: any(p.get("text") == "Done." for _, p, _ in self.client.calls))
        os.write(gate, b"f")
        self.wait(lambda: not self.bridge.running)
        stats, = self.stats()
        self.assertNotIn("first_progress_ms", stats)
        self.assertIn("first_answer_ms", stats)

    def test_failure_notice_is_not_an_answer(self):
        _, gate = self.begin(42)
        self.progress()
        os.write(gate, b"e")
        self.wait(lambda: not self.bridge.running)
        stats, = self.stats()
        self.assertIn("first_progress_ms", stats)
        self.assertNotIn("first_answer_ms", stats)
        self.assertFalse(stats["cancelled"])

    def test_progress_then_completed_final_uses_observed_answer_time(self):
        _, gate = self.begin(42)
        self.progress()
        preview = self.bridge.running["42"].preview
        progress_ms = preview.last[1]
        self.advance_preview_clock()
        os.write(gate, b"a")
        self.wait(lambda: self.client.calls[-1][1].get("text") == "**Done.**")
        observed = preview.last[1]
        self.advance_preview_clock()
        os.write(gate, b"x")
        self.wait(lambda: not self.bridge.running)
        stats, = self.stats()
        self.assertEqual(stats["first_progress_ms"], progress_ms)
        self.assertLess(stats["first_progress_ms"], observed)
        self.assertEqual(stats["first_answer_ms"], observed)

    def test_group_edits_in_place(self):
        self.begin(-100)
        edit = self.progress()
        create, update = self.client.calls
        self.assertEqual((create[0], create[1]["text"]), ("sendMessage", "⏳ Working…"))
        self.assertIn("chat:stop:", str(create[1]["reply_markup"]))
        self.assertEqual((update[0], edit["message_id"]), ("editMessageText", 91))
        final = self.complete()
        self.assertEqual(final["message_id"], 91)
        self.assertEqual([m for m, _, _ in self.client.calls].count("sendMessage"), 1)
        self.assertNotIn("chat:stop:", str(final))
        stats, = self.stats()
        self.assertLessEqual(stats["first_progress_ms"], stats["first_answer_ms"])

    def test_final_only_group_answer_after_lost_create_ack_without_stop(self):
        self.note = "Done."
        original = self.client.preview_call

        def lost_ack(method, **params):
            original(method, **params)  # accepted by Telegram

        # Queue the whole answer before the first create, regardless of process startup time.
        with patch.object(telegram_preview.Preview, "start"):
            _, gate = self.begin(-100)
            preview = self.bridge.running["-100"].preview
            self.wait(lambda: preview.text == self.note)
        with patch.object(self.client, "preview_call", lost_ack):
            preview.start()
            self.wait(lambda: not preview.worker.is_alive())
            self.assertIsNone(preview.target.message)
            os.write(gate, b"f")
            self.wait(lambda: not self.bridge.running)
        self.assertEqual([method for method, _, _ in self.client.calls], ["sendMessage", "sendMessage"])
        self.assertEqual(sum("Done." in p["text"] for p in self.client.delivered), 1)
        self.assertEqual(self.client.delivered[0]["text"], "⏳ Working…")
        self.assertIn("Done.", self.record.call_args.kwargs["reply_text"])
        self.assertEqual(len(self.runs), 1)

    def test_preview_failure_never_relaunches(self):
        self.client.fail = True
        self.begin(-100)
        self.wait(lambda: self.client.calls)
        self.assertEqual(self.client.calls[0][1]["text"], "⏳ Working…")
        self.complete()
        self.assertEqual(len(self.runs), 1)
        self.assertTrue(any(e.get("reason") == "preview_failed" for e in self.events))

    def test_group_requires_a_confirmed_id_before_editing(self):
        for invalid in (None, 0, True, "91"):
            group = telegram_preview.Group(self.client, -100, 7)
            ack = {"ok": True, "result": {"message_id": invalid}}
            with self.subTest(invalid=invalid), patch.object(self.client, "preview_call", return_value=ack):
                decision, displayed = group.update("Answer")
                self.assertEqual((decision.outcome, decision.retry), ("unknown", False))
                self.assertEqual(displayed, "⏳ Working…")
                self.assertIsNone(group.message)
                self.assertTrue(group.matches(91))  # a verified Stop tap can still supply the ID

    def test_edit_refusal_falls_back_to_a_normal_answer(self):
        self.begin(-100)
        self.progress()
        self.client.fail = True
        self.complete()
        self.assertEqual(self.client.calls[-1][0], "sendMessage")
        self.assertEqual(len(self.runs), 1)
        self.assertTrue(any(e.get("reason") == "preview_failed" for e in self.events))

    def test_lost_edit_response_never_duplicates_a_final(self):
        self.begin(-100)
        self.progress()
        unchanged = {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}
        with patch.object(self.client, "preview_call", side_effect=[None, unchanged]) as edit:
            os.write(self.runs[-1][1], b"x")
            self.wait(lambda: not self.bridge.running)
        self.assertEqual(edit.call_count, 2)
        self.assertEqual(edit.call_args_list[0], edit.call_args_list[1])
        self.assertEqual([m for m, _, _ in self.client.calls], ["sendMessage", "editMessageText"])
        self.assertIn("Done.", self.record.call_args.kwargs["reply_text"])

    def test_refusal_after_ambiguous_edit_does_not_resend(self):
        group = telegram_preview.Group(self.client, -100, 7)
        group.message = 91
        with patch.object(self.client, "preview_call", side_effect=[None, {"error_code": 400}, None]) as call:
            self.assertIsNone(group.replace({"chat_id": -100, "text": "Done."}))
        self.assertEqual([c.args[0] for c in call.call_args_list], ["editMessageText", "editMessageText", "deleteMessage"])

    def test_flood_after_lost_edit_does_not_authorize_a_second_copy(self):
        self.begin(-100)
        self.progress()
        with patch.object(self.client, "preview_call", side_effect=[None, FLOOD, None]) as request, \
                patch.object(telegram_preview, "time", wraps=time) as clock:
            clock.sleep.return_value = None
            os.write(self.runs[-1][1], b"x")
            self.wait(lambda: not self.bridge.running)
        clock.sleep.assert_called_once()
        self.assertEqual([c.args[0] for c in request.call_args_list], ["editMessageText", "editMessageText", "deleteMessage"])
        self.assertEqual([m for m, _, _ in self.client.calls], ["sendMessage", "editMessageText"])
        self.assertEqual(self.record.call_args.kwargs["reply_text"], "")

    def test_rate_limited_final_edit_waits_then_retries_same_message(self):
        self.begin(-100)
        self.progress()
        log = []
        original = self.client.preview_call

        def edit(method, **params):
            log.append((method, params))
            if len(log) == 1:
                return {"ok": False, "error_code": 429, "parameters": {"retry_after": 3}}
            return original(method, **params)

        with patch.object(self.client, "preview_call", edit), patch.object(telegram_preview, "time", wraps=time) as clock:
            clock.sleep.side_effect = lambda delay: log.append(delay)
            final = self.complete()
        self.assertEqual(final["message_id"], 91)
        self.assertEqual(len(log), 3)
        self.assertAlmostEqual(log[1], 3, delta=0.1)
        self.assertEqual(log[0], log[2])
        self.assertEqual(self.stats()[0]["flood_limits"], 1)

    def check_initial_flood(self, chat, method):
        with patch.object(self.client, "preview_call", return_value=FLOOD) as request, \
                patch.object(telegram_preview, "time", wraps=time) as clock:
            clock.monotonic.return_value = math.ceil(time.monotonic())
            clock.sleep.return_value = None
            self.begin(chat)
            preview = self.bridge.running[str(chat)].preview
            self.wait(lambda: not preview.worker.is_alive())
            self.assertEqual(request.call_args.args[0], method)
            self.assertFalse(self.client.calls)
            self.complete()
        clock.sleep.assert_called_once_with(90)
        self.assertEqual([c[0] for c in self.client.calls], ["sendMessage"])
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(self.stats()[0]["flood_limits"], 1)
        self.assertIn("Done.", self.record.call_args.kwargs["reply_text"])

    def test_long_private_draft_cooldown_keeps_final(self):
        self.check_initial_flood(42, "sendMessageDraft")

    def test_long_group_send_cooldown_keeps_final(self):
        self.check_initial_flood(-100, "sendMessage")

    def test_repeated_long_edit_cooldown_falls_back_once_after_waiting(self):
        self.begin(-100)
        self.progress()
        log = []
        original = self.client._request

        def request(method, params, preview=False):
            log.append((method, params.get("message_id")))
            if method == "editMessageText" or (method == "deleteMessage" and log.count(("deleteMessage", 91)) == 1):
                return FLOOD
            return original(method, params, preview)

        def advance(delay):
            log.append(delay)
            clock.monotonic.return_value += delay

        with patch.object(self.client, "_request", request), patch.object(telegram_preview, "time", wraps=time) as clock, \
                patch.object(telegram_api, "time", clock):
            clock.monotonic.return_value = math.ceil(time.monotonic())
            clock.sleep.side_effect = advance
            self.complete()
        self.assertEqual(log, [("editMessageText", 91), 90, ("editMessageText", 91), 90,
                               ("deleteMessage", 91), 90, ("deleteMessage", 91), ("sendMessage", None)])
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(self.stats()[0]["flood_limits"], 3)
        self.assertIn("Done.", self.record.call_args.kwargs["reply_text"])

    def test_flooded_group_update_cleans_only_stopped_message_after_cooldown(self):
        _, gate = self.begin(-100)
        old = self.progress()
        preview = self.bridge.running["-100"].preview
        with patch.object(self.client, "preview_call", return_value=FLOOD) as request, \
                patch.object(telegram_preview, "threading", wraps=threading) as threads, \
                patch.object(telegram_preview, "time", wraps=time) as clock:
            threads.Timer = Mock()
            preview.target.interval = 0
            clock.monotonic.return_value = math.ceil(time.monotonic())
            os.write(gate, b"p")
            self.wait(lambda: not preview.worker.is_alive())
            self.assertEqual(request.call_args.args[0], "editMessageText")
            self.stop(-100, old)
            self.wait(lambda: not self.bridge.running)
            self.assertEqual(request.call_count, 1)
            threads.Timer.return_value.cancel.assert_called_once()
            self.assertEqual(threads.Timer.return_value.start.call_count, 2)
            delay, callback, args = threads.Timer.call_args.args
            self.assertEqual(delay, 90)
        self.note = "Another check."
        self.begin(-100)
        self.wait(lambda: self.client.calls[-1][1].get("text") == self.note)
        with patch.object(telegram_preview, "time", wraps=time) as clock:
            clock.monotonic.return_value = preview.target.cooldown
            callback(*args)
        self.assertEqual(self.client.calls[-1], ("deleteMessage", {"chat_id": -100, "message_id": 91}, True))
        cleanup, = [e for e in self.events if e.get("action") == "bridge.preview_cleanup"]
        self.assertEqual((cleanup["trace_id"], cleanup["outcome"]), (preview.trace_id, "ok"))
        self.assertEqual(self.complete()["message_id"], 93)

    def test_long_group_answer_reuses_first_part_and_keeps_last_buttons(self):
        self.begin(-100)
        self.progress()
        text = "A paragraph. " * 650
        process = Process(("Checking now.",), "Checking now.\n\n" + text)
        with patch.object(tb, "answer_of", return_value=(text, process)):
            os.write(self.runs[-1][1], b"x")
            self.wait(lambda: not self.bridge.running)
        parts = [p for _, p, _ in self.client.calls[2:]]
        self.assertGreater(len(parts), 1)
        self.assertEqual(parts[0]["message_id"], 91)
        self.assertIn("Earlier messages", parts[0]["text"])
        self.assertNotIn("chat:new", str(parts[:-1]))
        self.assertIn("chat:new", str(parts[-1]))
        self.assertEqual(self.record.call_args.kwargs["reply_text"], process.joined)

    def test_rate_limited_part_after_edit_retries_only_that_part(self):
        self.begin(-100)
        self.progress()
        text = "A paragraph. " * 650
        process = Process(("Checking now.",), "Checking now.\n\n" + text)
        log, original = [], self.client.call

        def send(method, **params):
            log.append((method, params))
            if len(log) == 1:
                return FLOOD
            return original(method, **params)

        with patch.object(self.client, "call", send), patch.object(tb, "answer_of", return_value=(text, process)), \
                patch.object(telegram_preview, "time", wraps=time) as clock:
            clock.monotonic.return_value = math.ceil(time.monotonic())
            clock.sleep.side_effect = log.append
            os.write(self.runs[-1][1], b"x")
            self.wait(lambda: not self.bridge.running)
        self.assertEqual(log[0][0], "sendMessage")
        self.assertEqual(log[1:3], [90, log[0]])
        self.assertGreater(len(log), 3)
        self.assertEqual([m for m, _, _ in self.client.calls].count("editMessageText"), 2)
        parts = self.client.delivered[2:]
        self.assertIn("Earlier messages", parts[0]["text"])
        self.assertEqual(parts[0]["message_id"], 91)
        self.assertNotIn("chat:new", str(parts[:-1]))
        self.assertIn("chat:new", str(parts[-1]))
        indexed = self.bridge.state["-100"]["msgs"]
        self.assertIn("91", indexed)
        self.assertTrue(all(str(i + 93) in indexed for i in range(1, len(parts))))
        self.assertEqual(self.record.call_args.kwargs["reply_text"], process.joined)
        self.assertEqual(self.stats()[0]["flood_limits"], 1)
        self.assertEqual(len(self.runs), 1)

    def test_private_persistent_send_retries_after_flood_without_repeating_draft(self):
        self.begin(42)
        self.progress()
        original = self.client.call
        with patch.object(self.client, "call", side_effect=[FLOOD, unittest.mock.DEFAULT], wraps=original) as send, \
                patch.object(telegram_preview, "time", wraps=time) as clock:
            clock.monotonic.return_value = math.ceil(time.monotonic())
            clock.sleep.return_value = None
            self.complete()
        clock.sleep.assert_called_once_with(90)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[0], send.call_args_list[1])
        self.assertEqual([m for m, _, _ in self.client.calls], ["sendMessageDraft", "sendMessage"])
        self.assertEqual(len(self.runs), 1)

    def test_repeated_part_flood_stops_without_plain_retry_or_next_part(self):
        self.begin(-100)
        self.progress()
        with patch.object(self.client, "call", return_value=FLOOD) as send, \
                patch.object(tb, "answer_of", return_value=("A paragraph. " * 650, None)), \
                patch.object(telegram_preview, "time", wraps=time) as clock:
            clock.sleep.return_value = None
            os.write(self.runs[-1][1], b"x")
            self.wait(lambda: not self.bridge.running)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[0], send.call_args_list[1])
        clock.sleep.assert_called_once()
        self.assertEqual(self.stats()[0]["flood_limits"], 2)
        self.assertIsNone(self.record.call_args.kwargs["reply_text"])
        self.assertEqual(len(self.runs), 1)

    def check_http(self, streaming, failure, *, recovered=False):
        self.settings["telegram_streaming"] = "on" if streaming else "off"
        self.client.calls.clear()
        self.client.delivered.clear()
        before = len(self.runs)
        _, gate = self.begin(42)
        if streaming:
            self.progress()
        sent = []

        def http(request, timeout):
            params = json.loads(request.data)
            sent.append(params)
            if len(sent) > 1 and not (recovered and len(sent) == 3):
                if isinstance(failure, Exception):
                    raise failure
                code, body = failure
                raise urllib.error.HTTPError(request.full_url, code, "error", {}, io.BytesIO(body))
            return io.BytesIO(json.dumps({"ok": True, "result": {"message_id": 200 + len(sent)}}).encode())

        text = "First paragraph.\n\n" + "z" * 3999
        client = telegram_api.Telegram("offline")
        with patch.object(self.client, "call", client.call), patch.object(tb, "answer_of", return_value=(text, None)), \
                patch.object(telegram_api.urllib.request, "urlopen", side_effect=http), \
                patch.object(telegram_failures, "time", wraps=time) as clock, \
                patch.object(telegram_preview, "time", wraps=time) as live_clock, \
                patch.object(telegram_api, "time") as client_clock:
            client_clock.monotonic.return_value = 100
            def advance(delay):
                client_clock.monotonic.return_value += math.ceil(delay)
            clock.sleep.side_effect = live_clock.sleep.side_effect = advance
            os.write(gate, b"x")
            self.wait(lambda: not self.bridge.running)
        self.assertEqual(len(self.runs), before + 1)
        self.assertEqual(sent[0]["text"], "First paragraph.")
        self.assertNotIn("reply_markup", sent[0])
        self.assertIn("chat:new", str(sent[1]["reply_markup"]))
        chat = self.bridge.state["42"]
        self.assertIn("201", chat["msgs"])
        self.assertEqual(chat["reply_msg"]["id"], 203 if recovered else 201)
        self.assertEqual(bool(chat["reply_msg"].get("buttons")), recovered)
        if recovered:
            self.assertIn("203", chat["msgs"])
            self.assertIn("First paragraph.", self.record.call_args.kwargs["reply_text"])
        else:
            self.assertIsNone(self.record.call_args.kwargs["reply_text"])
            info = {"minutes": 35}
            target = tb.chat_idle.edit_target(chat, info, float(chat["last_reply"]))
            self.assertEqual((target[0], target[-1]), (201, False))
            tb.chat_idle.show(self.bridge.notices, 42, info, target, None)
            self.assertNotIn("chat:new", str(self.client.calls[-1]))
        return sent, (live_clock if streaming else clock).sleep

    def test_http_unknown_or_nonformat_refusal_never_resends_last_part(self):
        for streaming in (False, True):
            for failure in ((502, b"<html>"), TimeoutError(), urllib.error.URLError("lost"),
                            (400, b'{"ok":false,"error_code":400,"description":"Bad Request: invalid button"}')):
                with self.subTest(streaming=streaming, failure=failure):
                    sent, sleep = self.check_http(streaming, failure)
                    self.assertEqual(len(sent), 2)
                    sleep.assert_not_called()

    def test_http_format_refusal_and_flood_retry_only_the_refused_part(self):
        for streaming in (False, True):
            for failure, recovered in (((400, b"""{"ok":false,"error_code":400,"description":"can't parse entities"}"""), True),
                                       ((429, json.dumps(FLOOD).encode()), True),
                                       ((429, json.dumps(FLOOD).encode()), False)):
                with self.subTest(streaming=streaming, failure=failure, recovered=recovered):
                    sent, sleep = self.check_http(streaming, failure, recovered=recovered)
                    self.assertEqual(len(sent), 3)
                    if failure[0] == 429:
                        sleep.assert_called_once()
                        self.assertAlmostEqual(sleep.call_args.args[0], 90, delta=0.1)
                        self.assertEqual(sent[1], sent[2])
                    else:
                        self.assertEqual(sent[1].pop("parse_mode"), "HTML")
                        self.assertEqual(sent[1], sent[2])
                        sleep.assert_not_called()

    def test_no_preview_for_background_turns_or_cards(self):
        channel = self.bridge.notices
        chat = dict(tb.new_chat(), session="saved", conv_id="c1")
        state = {"42": chat}
        tb.chat_reactions.add_line(chat, "c1", "event", "Decision recorded.")
        self.enterContext(patch.object(tb.job_routes, "load", return_value={"rules": {}}))
        self.enterContext(patch.object(tb.mail_turns, "route", return_value=(42, None)))
        self.enterContext(patch.multiple(tb.job_failures, load=lambda _: {"id": "job1"},
                                         why_not=lambda *_: None, prompt=lambda *a, **kw: "Investigate."))
        self.enterContext(patch.object(tb.job_failures.dev_chat, "get", return_value=None))
        sub = tb.pr_sub_turns
        kept = {"repo": "r", "origin": {"chat_id": "42", "conv_id": "c1"}}
        event = {"kind": "closed", "trace_id": "t_1234567890abcdef"}
        self.enterContext(patch.object(tb.turn_record, "verify_sub", return_value=(kept, None, False)))
        self.enterContext(patch.multiple(sub.feed, take=lambda *_: ({"id": "sub1"}, event), finish=lambda *_: None))
        self.enterContext(patch.multiple(sub, current_pr=lambda *_: (kept, {"number": 1}, None),
                                         prompt=lambda *_, **__: ("Check the PR.", {})))
        self.enterContext(patch.object(sub.core, "note"))
        self.enterContext(patch.object(tb.job_failures, "origin_identity", return_value=("fake", "main")))
        mail = {"id": "m1", "forwards": [{"id": "1", "kind": "direct", "received": "", "path": "mail", "note": ""}]}
        cases = [{"task": {"id": "t1", "kind": kind}} for kind in ("task", "followup", "checkin")]
        cases += [{"mail": mail}, {"jobfail": {"job": "job1"}}, {tb.chat_decisions.KIND: {"conv_id": "c1"}},
                  {sub.KIND: {"sub": "sub1", "event": "event1"}}]
        with patch.object(channel, "preview", wraps=channel.preview) as preview, ThreadPoolExecutor(1) as pool:
            for i, case in enumerate(cases):
                msg = dict(case, chat_id=42, user_id="42", text="Check.")
                future = pool.submit(tb.handle, channel, {"42"}, state, msg)
                self.wait(lambda: len(self.runs) > i or future.done())
                if future.done():
                    self.fail(f"no provider for {case}: {future.result()}")
                proc, gate = self.runs[i]
                try:
                    self.assertIsNone(proc.poll())
                    self.assertEqual(self.launches[i][1:], (None, ()))
                    preview.assert_not_called()
                finally:
                    os.write(gate, b"s")
                future.result(5)
            self.assertFalse(self.client.calls)
            channel.send_text(owner_notice.Origin(42), "Approval", buttons=[("Apply", "card:apply")])
            preview.assert_not_called()
        self.assertIn("card:apply", str(self.client.calls))

    def enable_fallback(self):
        self.enterContext(patch.multiple(tb, default_agent=lambda: "claude", chat_agents=lambda: ["claude", "codex"]))
        self.enterContext(patch.object(tb.host_config, "chat_fallback", return_value=["codex"]))
        self.enterContext(patch.object(tb.chat_handoff, "carry", return_value=("", False)))

    def flooded_attempt(self, chat):
        with patch.object(self.client, "preview_call", return_value=FLOOD):
            _, gate = self.begin(chat)
            turn = self.bridge.running[str(chat)]
            self.wait(lambda: not turn.preview.worker.is_alive())
        return turn, gate

    def test_preview_cooldown_precedes_terminal_limit_notice(self):
        turn, gate = self.flooded_attempt(42)
        before = []
        with patch.object(turn.interrupted, "wait", side_effect=lambda delay: before.append(
                (delay, len(self.client.calls), turn.preview))):
            os.write(gate, b"q")
            self.wait(lambda: not self.bridge.running)
        (delay, calls, preview), = before
        self.assertAlmostEqual(delay, 90, delta=2)
        self.assertEqual((calls, preview), (0, None))
        self.assertEqual(len(self.client.delivered), 1)
        self.assertIn("Usage limit reached", self.client.delivered[0]["text"])
        self.assertEqual(len(self.runs), 1)

    def test_preview_cooldown_precedes_switch_notice_and_new_preview(self):
        self.enable_fallback()
        turn, gate = self.flooded_attempt(-100)
        self.note = "Second attempt."
        before = []
        with patch.object(turn.interrupted, "wait", side_effect=lambda delay: before.append(
                (delay, len(self.client.calls), len(self.runs)))):
            os.write(gate, b"q")
            self.wait(lambda: any(p.get("text") == self.note for p in self.client.delivered))
        (delay, calls, runs), = before
        self.assertAlmostEqual(delay, 90, delta=2)
        self.assertEqual((calls, runs), (0, 1))
        self.assertIn("Switched profile", self.client.delivered[0]["text"])
        self.assertEqual(self.client.delivered[2]["text"], self.note)
        self.complete()
        self.assertEqual([a for a, _, _ in self.launches], ["claude", "codex"])
        self.assertEqual([s["flood_limits"] for s in self.stats()], [1, 0])

    def test_private_stop_interrupts_rate_limited_switch_notice(self):
        self.enable_fallback()
        _, gate = self.begin(42)
        old = self.progress()
        turn = self.bridge.running["42"]
        with patch.object(self.client, "call", return_value=FLOOD) as send, \
                patch.object(turn.interrupted, "wait", wraps=turn.interrupted.wait) as waiting:
            os.write(gate, b"q")
            self.wait(lambda: waiting.called)
            self.stop(42, old)
            self.wait(lambda: not self.bridge.running)
        send.assert_called_once()
        self.assertEqual(turn.abort_reason, "owner_stop")
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(self.client.delivered, [old])
        self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")

    def test_group_control_survives_rate_limited_switch_notice(self):
        self.enable_fallback()
        _, gate = self.begin(-100)
        old = self.progress()
        turn = self.bridge.running["-100"]
        with patch.object(telegram_preview, "threading", wraps=threading) as threads, \
                patch.object(self.client, "call", return_value=FLOOD) as send, \
                patch.object(turn.interrupted, "wait", wraps=turn.interrupted.wait) as waiting:
            os.write(gate, b"q")
            self.wait(lambda: waiting.called)
            threads.Timer = Mock()
            self.assertIn("Switched profile", send.call_args.kwargs["text"])
            self.assertEqual(self.client.delivered[1:], [old])  # no delete or keyboard removal
            self.stop(-100, old)
            self.wait(lambda: not self.bridge.running)
            self.assertEqual(self.client.delivered[1:], [old])
            delay, callback, args = threads.Timer.call_args.args
            self.assertAlmostEqual(delay, 90, delta=2)
            self.assertEqual(args[0].message, 91)
            self.assertIs(callback, telegram_preview.delayed_cleanup)
        send.assert_called_once()
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(turn.abort_reason, "owner_stop")
        self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")
        self.stop(-100, old)
        self.assertTrue(any(e.get("reason") == "stale_reply" for e in self.events))

    def test_stop_on_old_group_button_while_cleanup_is_rate_limited(self):
        self.enable_fallback()
        _, gate = self.begin(-100)
        old = self.progress()
        turn = self.bridge.running["-100"]
        self.note = "Second attempt."
        with patch.object(self.client, "preview_call", return_value=FLOOD) as request, \
                patch.object(turn.interrupted, "wait", wraps=turn.interrupted.wait) as waiting, \
                patch.object(telegram_preview.threading, "Timer") as timer:
            os.write(gate, b"q")
            self.wait(lambda: waiting.called and len(self.runs) == 2)
            request.assert_called_once_with("deleteMessage", chat_id=-100, message_id=91)
            self.assertAlmostEqual(waiting.call_args.args[0], 90, delta=2)
            proc, second = self.runs[-1]
            os.write(second, b"x")
            self.wait(lambda: proc.poll() is not None)
            self.assertFalse(turn.committed)
            self.assertIn("Switched profile", self.client.delivered[-1]["text"])
            self.stop(-100, old)
            self.wait(lambda: not self.bridge.running)
            self.assertEqual(turn.abort_reason, "owner_stop")
            self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")
            self.assertEqual(len(self.client.calls), 3)
            self.assertEqual(request.call_count, 1)
            self.assertIs(timer.call_args.args[1], telegram_preview.delayed_cleanup)
        self.stop(-100, old)
        self.assertTrue(any(e.get("reason") == "stale_reply" for e in self.events))

    def test_cleanup_retry_precedes_replacement_preview_and_answer(self):
        self.enable_fallback()
        _, gate = self.begin(-100)
        old = self.progress()
        self.note = "Next attempt."
        attempts = []
        original = self.client._request

        def request(method, params, preview=False):
            attempts.append((method, time.monotonic()))
            if method == "deleteMessage" and len(attempts) == 2:
                return dict(FLOOD, parameters={"retry_after": 1})
            return original(method, params, preview)

        with patch.object(self.client, "_request", request):
            os.write(gate, b"q")
            self.wait(lambda: any(p.get("text") == self.note for p in self.client.delivered))
            self.assertEqual([method for method, _ in attempts],
                             ["sendMessage", "deleteMessage", "deleteMessage", "sendMessage", "editMessageText"])
            self.assertGreaterEqual(attempts[2][1] - attempts[1][1], 1)
            self.stop(-100, old)
            self.assertTrue(any(e.get("reason") == "stale_reply" for e in self.events))
            self.assertEqual(self.complete()["message_id"], 95)
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(attempts[-1][0], "editMessageText")

    def check_quiet_preflight(self, chat, explicit):
        self.enable_fallback()
        paused, release = threading.Event(), threading.Event()

        def login(selected, *args, **kwargs):
            if selected.agent == "claude":
                return "Login unavailable"
            paused.set()
            release.wait(8)

        route = {"chain": ["claude-main", "codex-main"]} if explicit else {}
        with patch.object(tb, "load_route_state", return_value=route), \
                patch.object(telegram_preview.Private, "refresh", 0.05), \
                patch.object(tb.job_routes, "problem", side_effect=login):
            try:
                self.queue.send("Check.", chat_id=chat)
                self.bridge.poll(wait=0)
                self.wait(lambda: paused.is_set() and self.client.delivered)
                turn = self.bridge.running[str(chat)]
                first = self.client.delivered[0]
                self.assertIn("Working", first["text"])
                if chat > 0:
                    self.wait(lambda: len(self.client.delivered) >= 2)
                    self.assertEqual(first["draft_id"], self.client.delivered[1]["draft_id"])
                self.stop(chat, first)
                self.wait(lambda: not self.bridge.running)
                self.assertEqual(turn.abort_reason, "owner_stop")
                self.assertFalse(self.launches)
                self.assertNotIn("Switched profile", str(self.client.delivered))
            finally:
                release.set()

    def test_private_stop_after_immediate_login_refusal(self):
        self.check_quiet_preflight(42, True)

    def test_group_stop_after_preflight_skip_without_explicit_chain(self):
        self.check_quiet_preflight(-100, False)

    def test_stop_during_fallback_login_keeps_stalled_session(self):
        self.enable_fallback()
        _, gate = self.begin(42)
        old = self.progress()
        turn = self.bridge.running["42"]
        paused, release = threading.Event(), threading.Event()

        def login(*args, **kwargs):
            if "stalled" in self.bridge.state["42"]:
                paused.set()
                release.wait(8)
            return None

        with patch.object(tb.job_routes, "problem", side_effect=login):
            try:
                os.write(gate, b"q")
                self.wait(paused.is_set)
                self.assertFalse(turn.committed)
                self.stop(42, old)
                self.wait(lambda: not self.bridge.running)
                self.assertEqual(turn.abort_reason, "owner_stop")
                self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")
                self.assertEqual(self.client.delivered, [old])
                self.assertEqual(len(self.launches), 1)
                self.assertIn("stalled", self.bridge.state["42"])
            finally:
                release.set()
        self.begin(42)
        self.stop(42, old)
        self.assertTrue(any(e.get("reason") == "stale_reply" for e in self.events))
        self.complete()
        self.assertEqual([run[0] for run in self.launches], ["claude", "claude"])

    def test_private_stop_during_initial_login(self):
        paused, release = threading.Event(), threading.Event()

        def login(*args, **kwargs):
            paused.set()
            release.wait(8)

        with patch.object(tb, "load_route_state", return_value={"chain": []}), \
                patch.object(tb.job_routes, "problem", side_effect=login):
            try:
                self.queue.send("Check.", chat_id=42)
                self.bridge.poll(wait=0)
                self.wait(lambda: paused.is_set() and self.client.delivered)
                self.stop(42, self.client.delivered[0])
                self.wait(lambda: not self.bridge.running)
                self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")
                self.assertFalse(self.launches)
            finally:
                release.set()

    def test_new_interrupts_conversation_notice_before_provider_setup(self):
        self.settings["telegram_streaming"] = "off"
        refused = []
        request = self.client.call

        def send(method, **params):
            if params.get("text") == "Switched conversation":
                refused.append(params)
                return FLOOD
            return request(method, **params)

        with patch.object(tb.chat_quotes, "route_reply", return_value=(None, ("Switched conversation", None))), \
                patch.object(self.client, "call", side_effect=send):
            self.queue.send("Check.", chat_id=42)
            self.bridge.poll(wait=0)
            self.wait(lambda: refused)
            turn = self.bridge.running["42"]
            self.queue.send("/new", chat_id=42)
            self.bridge.poll(wait=0)
            self.wait(lambda: not self.bridge.running)
            self.assertTrue(turn.aborted)
        self.assertEqual(len(refused), 1)
        self.assertFalse(self.launches)
        self.begin(42)
        self.complete()

    def test_new_interrupts_switch_notice_with_streaming_off(self):
        self.enable_fallback()
        self.settings["telegram_streaming"] = "off"
        _, gate = self.begin(42)
        turn = self.bridge.running["42"]
        refused = []
        request = self.client.call

        def send(method, **params):
            if "Switched profile" in params.get("text", ""):
                refused.append(params)
                return FLOOD
            return request(method, **params)

        with patch.object(self.client, "call", side_effect=send), \
                patch.object(turn.interrupted, "wait", wraps=turn.interrupted.wait) as waiting:
            os.write(gate, b"q")
            self.wait(lambda: waiting.called)
            self.queue.send("/new", chat_id=42)
            self.bridge.poll(wait=0)
            self.wait(lambda: not self.bridge.running)
            self.assertTrue(turn.aborted)
            self.assertEqual(len(self.runs), 1)
            self.begin(42)
            self.complete()
        self.assertEqual(len(refused), 1)
        self.assertTrue(all(fd is None for _, fd, _ in self.launches))

    def test_new_interrupts_gpu_readiness_with_streaming_off(self):
        self.settings["telegram_streaming"] = "off"
        paused, release = threading.Event(), threading.Event()

        def status(*args):
            paused.set()
            release.wait(8)
            return 0, {"state": "stopped"}

        with patch.object(tb.gpu_wake, "before_turn", REAL_BEFORE_TURN), \
                patch.object(tb.gpu_wake, "needs_gpu", return_value=True), \
                patch.object(tb.gpu_wake, "ra_gpu", side_effect=status) as gpu:
            try:
                self.queue.send("Check.", chat_id=42)
                self.bridge.poll(wait=0)
                self.wait(paused.is_set)
                self.queue.send("/new", chat_id=42)
                self.bridge.poll(wait=0)
                self.wait(lambda: not self.bridge.running)
                self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")
                self.assertFalse(self.launches)
            finally:
                release.set()
            gpu.assert_called_once()

    def test_ordinary_report_cooldown_does_not_delay_another_chats_stop(self):
        self.begin(42)
        old = self.progress()
        turn = self.bridge.running["42"]
        paused, release = threading.Event(), threading.Event()

        def wait(delay):
            paused.set()
            release.wait(8)

        with poll_thread(), patch.object(telegram_failures, "time") as clock, \
                patch.object(self.client, "call", side_effect=[FLOOD, {"ok": True, "result": {"message_id": 93}}]) as call:
            clock.sleep.side_effect = wait
            self.queue.send("/where", chat_id=-100)
            try:
                self.bridge.poll(wait=0)
                self.wait(paused.is_set)
                self.stop(42, old)
                self.wait(lambda: not self.bridge.running)
                self.assertEqual(turn.abort_reason, "owner_stop")
                self.assertEqual(call.call_count, 1)
                clock.sleep.assert_called_once_with(90)
            finally:
                release.set()
            self.wait(lambda: any(e.get("action") == "bridge.where" and e["outcome"] == "ok" for e in self.events))
            self.assertEqual(call.call_count, 2)
            self.assertEqual(call.call_args_list[0], call.call_args_list[1])

    def delayed_new(self):
        self.queue.send("/new", chat_id=-100, sent=900)
        self.bridge.poll(wait=0)
        self.wait(lambda: self.bridge.state.get("-100", {}).get("new_at") == 900)

    def finish_moved_prompt(self, previous_attempts):
        conv = self.bridge.state["-100"]["conv_id"]
        self.wait(lambda: any(key == conv for key, _ in self.prompts))
        self.complete()
        self.assertEqual(len(self.prompts), previous_attempts + 1)
        moved, = [text for key, text in self.prompts if key == conv]
        self.assertTrue(moved.endswith("Please check."), moved)
        self.assertEqual(self.record.call_args.kwargs["conv_id"], conv)

    def test_delayed_new_during_group_title_lookup_moves_unwritten_prompt_once(self):
        entered, release = threading.Event(), threading.Event()

        def title(*args, **kwargs):
            entered.set()
            release.wait(5)
            return "[Chat: Group]\n"

        with patch.object(tb.chat_titles, "context_line", title):
            try:
                proc, _ = self.begin(-100, sent=1000)
                self.assertTrue(entered.wait(2))
                self.delayed_new()
                self.wait(lambda: proc.poll() is not None)
            finally:
                release.set()
        self.finish_moved_prompt(0)
        self.assertEqual(len(self.runs), 2)

    def check_delayed_new_during_handover(self, safe):
        self.enable_fallback()
        _, gate = self.begin(-100, sent=1000)
        self.progress()
        turn = self.bridge.running["-100"]
        original = self.client.preview_call

        def flood_delete(method, **params):
            if method == "deleteMessage":
                return FLOOD
            return original(method, **params)

        with patch.object(self.client, "preview_call", flood_delete), \
                patch.object(turn.interrupted, "wait", wraps=turn.interrupted.wait) as waiting, \
                patch.object(telegram_preview.threading, "Timer"):
            os.write(gate, b"q")
            self.wait(lambda: waiting.called and len(self.prompts) == 2)
            self.assertAlmostEqual(waiting.call_args.args[0], 90, delta=2)
            with patch.object(turn.handover, "join", wraps=turn.handover.join) as joining:
                os.write(self.runs[-1][1], b"q" if safe else b"u")
                self.wait(lambda: joining.called)
                self.assertFalse(turn.committed)
                self.delayed_new()
                self.wait(lambda: turn.aborted)
            if safe:
                self.finish_moved_prompt(2)
            else:
                self.wait(lambda: not self.bridge.running)
                self.assertFalse(self.bridge.pending)
                self.assertEqual(len(self.runs), 2)

    def test_delayed_new_during_handover_moves_second_safe_refusal_once(self):
        self.check_delayed_new_during_handover(True)

    def test_delayed_new_during_handover_cannot_repeat_unsafe_attempt(self):
        self.check_delayed_new_during_handover(False)

    def test_delayed_new_moves_safely_refused_prompt_during_cooldown_once(self):
        self.enable_fallback()
        _, gate = self.begin(-100, sent=1000)
        self.progress()
        turn = self.bridge.running["-100"]
        with patch.object(self.client, "preview_call", return_value=FLOOD):
            os.write(gate, b"p")
            self.wait(lambda: turn.preview.target.floods)
        with patch.object(turn.interrupted, "wait", wraps=turn.interrupted.wait) as waiting:
            os.write(gate, b"q")
            self.wait(lambda: waiting.called)
            self.queue.send("/new", chat_id=-100, sent=900)
            self.bridge.poll(wait=0)
            self.wait(lambda: len(self.runs) == 2)
        self.assertTrue(turn.aborted)
        self.assertEqual(self.bridge.state["-100"]["new_at"], 900)
        self.complete()
        self.assertEqual(len(self.runs), 2)

    def test_group_stop_during_refusal_cooldown_prevents_switch(self):
        self.enable_fallback()
        _, gate = self.begin(-100)
        old = self.progress()
        turn = self.bridge.running["-100"]
        with patch.object(self.client, "preview_call", return_value=FLOOD), \
                patch.object(turn.interrupted, "wait", wraps=turn.interrupted.wait) as waiting:
            os.write(gate, b"p")
            self.wait(lambda: turn.preview.target.floods)
            os.write(gate, b"q")
            self.wait(lambda: waiting.called)
            self.stop(-100, old)
            self.wait(lambda: not self.bridge.running)
        self.assertEqual(turn.abort_reason, "owner_stop")
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")
        self.assertEqual(self.client.delivered[1:], [old])
        self.stop(-100, old)
        self.assertTrue(any(e.get("reason") == "stale_reply" for e in self.events))

    def test_stop_during_readiness_releases_worker_without_launch(self):
        for chat in (42, -100):
            with self.subTest(chat=chat):
                paused, release = threading.Event(), threading.Event()

                def status(args, *_, paused=paused, release=release, chat=chat):
                    if chat > 0 and args == ["status"]:
                        return 0, {"state": "stopped"}
                    paused.set()
                    release.wait(8)
                    return 0, {"state": "stopped"}

                self.client.calls.clear()
                self.client.delivered.clear()
                with patch.object(tb.gpu_wake, "before_turn", REAL_BEFORE_TURN), \
                        patch.object(tb.gpu_wake, "needs_gpu", return_value=True), \
                        patch.object(tb.gpu_wake, "ra_gpu", side_effect=status) as gpu:
                    self.queue.send("Check.", chat_id=chat)
                    self.bridge.poll(wait=0)
                    try:
                        self.wait(lambda: paused.is_set() and self.client.delivered)
                        params = self.client.delivered[0]
                        self.assertIn("warming up" if chat > 0 else "Working", params["text"])
                        self.stop(chat, params)
                        self.wait(lambda: not self.bridge.running)
                        self.stop(chat, params)
                        self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")
                        self.assertFalse(self.launches)
                    finally:
                        release.set()
                    self.assertEqual([call.args[0][0] for call in gpu.call_args_list],
                                     ["status", "start"] if chat > 0 else ["status"])
        self.begin(42)
        self.complete()

    def test_private_draft_resumes_after_rate_limit(self):
        with patch.object(self.client, "preview_call", wraps=self.client.preview_call,
                          side_effect=[dict(FLOOD, parameters={"retry_after": 1}), unittest.mock.DEFAULT]) as call:
            self.begin(42)
            params = self.progress()
            self.assertEqual(call.call_count, 2)
            self.assertEqual(call.call_args_list[0], call.call_args_list[1])
        self.stop(42, params)
        self.wait(lambda: not self.bridge.running)
        self.assertEqual(len(self.runs), 1)

    def test_new_interrupts_cooldown_before_fallback(self):
        self.enable_fallback()
        turn, gate = self.flooded_attempt(42)
        with patch.object(turn.interrupted, "wait", wraps=turn.interrupted.wait) as waiting:
            os.write(gate, b"q")
            self.wait(lambda: waiting.called)
            self.queue.send("/new", chat_id=42)
            self.bridge.poll(wait=0)
            self.wait(lambda: not self.bridge.running)
        self.assertTrue(turn.aborted)
        self.assertEqual(len(self.runs), 1)
        self.assertNotIn("Switched profile", str(self.client.calls))

    def test_safe_fallback_discards_updates_and_takes_one_snapshot(self):
        self.enable_fallback()
        self.enterContext(patch.object(telegram_preview.Private, "interval", 30))
        _, gate = self.begin(42)
        old = self.progress()
        attempt = self.bridge.running["42"].preview
        os.write(gate, b"p")
        self.wait(lambda: attempt.text == "Outdated.")
        self.settings["telegram_streaming"] = "off"
        self.note = "Second attempt."
        os.write(gate, b"q")
        self.wait(lambda: any(p.get("text") == self.note for _, p, _ in self.client.calls))
        self.assertEqual([a for a, _, _ in self.launches], ["claude", "codex"])
        self.stop(42, old)
        self.assertIsNone(self.runs[-1][0].poll())
        self.complete()
        self.assertNotIn("Outdated.", str(self.client.calls))
        self.assertTrue(any(e.get("reason") == "stale_reply" for e in self.events))
        first, second = self.stats()
        self.assertTrue(first["superseded"])
        self.assertFalse(first["cancelled"])
        self.assertNotIn("first_answer_ms", first)
        self.assertIn("first_answer_ms", second)

    def test_relay_losing_a_tool_event_blocks_automatic_replay(self):
        self.enable_fallback()
        tool = {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution"}}
        failure = {"type": "turn.failed", "error": {"message": "Quota exceeded. Check your plan and billing details."}}
        script = """
        exec 9>/dev/null
        python3() {
          if [[ $2 == */provider_progress.py ]]; then read -r _; return 1; fi
          command python3 "$@"
        }
        run_cli() { provider_live cat; }
        run_cli | codex_parse '' 1 ''
        """
        valid = provider_call("codex", "codex_parse '' 1 ''", json.dumps(failure) + "\n", {"RA_ORDERED_ROUTE": "1"})
        self.assertEqual(valid["safe_retry"], "quota")
        parsed = provider_call("codex", script, json.dumps(tool) + "\n" + json.dumps(failure) + "\n",
                               {"RA_ORDERED_ROUTE": "1", "RA_PROGRESS_FD": "9"})
        self.assertNotIn("safe_retry", parsed)
        self.assertEqual(parsed["error"], valid["error"])
        with patch(__name__ + ".FAKE", f"import sys; sys.stdin.read(); print({json.dumps(parsed)!r})"):
            self.begin(42)
            self.wait(lambda: not self.bridge.running)
        self.assertEqual(len(self.runs), 1)

    def test_delayed_new_cannot_replay_a_stopped_turn(self):
        entered, release = threading.Event(), threading.Event()

        def cleanup(_):
            entered.set()
            release.wait(5)

        with patch.object(tb.turn_record, "kill_strays", cleanup):
            self.begin(42, sent=1000)
            turn = self.bridge.running["42"]
            self.stop(42, self.progress())
            try:
                self.assertTrue(entered.wait(2))
                self.queue.send("/new", chat_id=42, sent=900)
                self.bridge.poll(wait=0)
                self.wait(lambda: self.bridge.state.get("42", {}).get("new_at") == 900)
                with self.bridge.cond:
                    self.assertEqual(turn.abort_reason, "owner_stop")
                    self.assertFalse(self.bridge.pending)
            finally:
                release.set()
            self.wait(lambda: not self.bridge.running)
        self.assertEqual(len(self.runs), 1)

    def check_terminal_notice(self, fallback):
        self.enable_fallback()
        tool = {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution"}}
        failure = {"type": "turn.failed", "error": {"message": "You’ve hit your usage limit. Try again at 9:05 PM."}}
        parsed = provider_call("codex", "codex_parse '' 1 ''", json.dumps(tool) + "\n" + json.dumps(failure) + "\n",
                               {"RA_ORDERED_ROUTE": "1", "RA_REPLY_TEXTS": "1"})
        self.assertNotIn("safe_retry", parsed)
        if fallback:
            _, first = self.begin(42, sent=1000)
            self.progress()
            self.note = "Next attempt."
        fake = FAKE.partition("print(json.dumps(")[0] + f"print({json.dumps(parsed)!r})"
        with patch(__name__ + ".FAKE", fake):
            if fallback:
                os.write(first, b"q")
                self.wait(lambda: any(p.get("text") == self.note for p in self.client.delivered))
                _, gate = self.runs[-1]
            else:
                _, gate = self.begin(42, sent=1000)
                self.progress()
            turn = self.bridge.running["42"]
            with patch.object(self.client, "call", side_effect=[FLOOD, {"ok": True, "result": {"message_id": 92}}]), \
                    patch.object(turn.interrupted, "wait", wraps=turn.interrupted.wait) as waiting:
                os.write(gate, b"x")
                self.wait(lambda: waiting.called)
                self.assertIn("stalled", self.bridge.state["42"])
                self.queue.send("/new", chat_id=42, sent=900)
                self.bridge.poll(wait=0)
                self.wait(lambda: self.bridge.state["42"].get("new_at") == 900)
                self.wait(lambda: not self.bridge.running)
                self.assertFalse(self.bridge.pending)
                self.assertEqual(len(self.runs), 2 if fallback else 1)

    def test_delayed_new_during_terminal_notice_cannot_repeat_tools(self):
        self.check_terminal_notice(False)

    def test_delayed_new_during_fallback_limit_notice_cannot_repeat_tools(self):
        self.check_terminal_notice(True)

    def test_new_stops_and_drops_pending_updates(self):
        proc, _ = self.begin(-100)
        self.progress()
        self.queue.send("/new", chat_id=-100)
        self.bridge.poll(wait=0)
        self.wait(lambda: not self.bridge.running)
        self.assertLess(proc.returncode, 0)
        self.assertNotIn("Done.", str(self.client.calls))
        self.assertIn("deleteMessage", [m for m, _, _ in self.client.calls])

    def test_off_keeps_only_the_answer(self):
        self.settings["telegram_streaming"] = "off"
        self.begin(42)
        self.complete()
        self.assertEqual([m for m, _, _ in self.client.calls], ["sendMessage"])

    def stop(self, chat, params, actor=42, queue_error=False):
        if chat > 0:
            event = {"stopped_message_generation": {"chat": {"id": actor, "type": "private", "first_name": "Test"},
                                                    "draft_id": params["draft_id"]}}
        else:
            button = params["reply_markup"]["inline_keyboard"][0][0]
            event = {"callback_query": {"id": "tap", "from": {"id": actor, "is_bot": False},
                                        "data": button["callback_data"],
                                        "message": {"chat": {"id": chat, "type": "supergroup"}, "message_id": 91,
                                                    "date": 1765513800, "text": params["text"],
                                                    "reply_markup": params["reply_markup"]}}}
        log = webhook.run({"update_id": 777, **event}, queue_error=queue_error)["log"]
        self.assertNotIn("Checking now.", str(log))
        records = [e[1] for e in log if e[0] == "activity" and e[1]["action"] == "stop_reply"]
        queued = [e[2] for e in log if e[0] == "sqs" and json.loads(e[2]).get("command")]
        before = len(self.events)
        state = {"traced": {}}
        for _ in range(2):  # overlapping reads of the activity log
            tb.chat_decisions.traced_taps(state, records)
        if actor != 42 or queue_error:
            self.assertEqual(records[0]["outcome"], "failed" if queue_error else "refused")
            self.assertFalse(queued)
            trace, = self.events[before:]
            self.assertEqual((trace["action"], trace["trace_id"]), ("bridge.stop_reply", records[0]["details"]["trace_id"]))
            self.assertEqual((trace["outcome"], trace["reason"]),
                             ("error", "queue_failed") if queue_error else ("refused", "not_allowed"))
            return
        self.assertFalse(self.events[before:])
        self.assertEqual(records[0]["outcome"], "started")
        self.assertEqual(len(queued), 1)
        mid = self.queue.send("")
        self.queue.messages[mid]["body"] = queued[0]
        self.bridge.poll(wait=0)
        self.assertTrue(any(e.get("action") == "bridge.stop_reply" and
                            e["trace_id"] == records[0]["details"]["trace_id"] for e in self.events))

    def check_stop(self, chat):
        proc, _ = self.begin(chat)
        params = self.progress()
        self.stop(chat, params, actor=43)
        self.stop(chat, params, queue_error=True)
        self.assertIsNone(proc.poll())
        self.stop(chat, params)
        self.wait(lambda: not self.bridge.running)
        self.assertLess(proc.returncode, 0)
        self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")
        stopped, = self.stats()
        self.assertTrue(stopped["cancelled"])
        self.assertFalse(stopped["superseded"])
        self.assertNotIn("first_answer_ms", stopped)
        self.assertFalse(any("Done." in str(p) for _, p, _ in self.client.calls))
        if chat < 0:
            self.assertIn("deleteMessage", [m for m, _, _ in self.client.calls])
        self.stop(chat, params)
        self.client.calls.clear()
        self.client.delivered.clear()
        self.begin(chat)
        self.progress()
        self.stop(chat, params)
        self.complete()
        self.assertEqual(len(self.runs), 2)
        self.assertEqual([e["outcome"] for e in self.events if e.get("action") == "bridge.stop_reply"],
                         ["refused", "error", "ok", "refused", "refused"])

    def check_unconfirmed_group(self, delayed):
        release = threading.Event()
        original = self.client.preview_call

        def deliver(method, **params):
            result = original(method, **params)
            if method == "sendMessage":
                if not delayed:
                    return None
                release.wait(5)
            return result

        with patch.object(self.client, "preview_call", deliver):
            proc, _ = self.begin(-100)
            self.wait(lambda: self.client.delivered)
            params = self.client.delivered[0]
            self.assertEqual(params["text"], "⏳ Working…")
            preview = self.bridge.running["-100"].preview
            if not delayed:
                self.wait(lambda: not preview.worker.is_alive())
            try:
                self.assertIsNone(preview.target.message)
                self.stop(-100, params)
                self.assertEqual(preview.target.message, 91)
                self.wait(lambda: proc.poll() is not None)
            finally:
                release.set()
            self.wait(lambda: not self.bridge.running)
        self.assertEqual([c[0] for c in self.client.calls], ["sendMessage", "deleteMessage"])
        self.assertEqual(self.client.calls[-1][1]["message_id"], 91)

    def test_group_stop_before_send_ack(self):
        self.check_unconfirmed_group(True)

    def test_group_stop_after_lost_send_ack(self):
        self.check_unconfirmed_group(False)

    def test_stop_keeps_the_previous_session_and_another_busy_chat(self):
        self.begin(42)
        self.complete()
        self.client.calls.clear()
        self.client.delivered.clear()
        self.begin(42)
        draft = self.progress()
        other, gate = self.begin(-100)
        self.stop(42, draft)
        self.wait(lambda: "42" not in self.bridge.running)
        self.assertIsNone(other.poll())
        os.write(gate, b"x")
        self.wait(lambda: not self.bridge.running)
        self.client.calls.clear()
        self.client.delivered.clear()
        self.begin(42)
        self.assertEqual(self.sessions[-1], "session")
        self.complete()

    def test_native_stop_accepts_telegram_optional_thread_field(self):
        event = {"chat": {"id": 42, "type": "private"}, "draft_id": 31, "message_thread_id": 12}
        log = webhook.run({"update_id": 9, "stopped_message_generation": event})["log"]
        queued, = [json.loads(e[2]) for e in log if e[0] == "sqs"]
        self.assertEqual((queued["chat_id"], queued["command"], queued["token"]), (42, "stop_reply", "31"))

    def test_private_stop_requires_owner_private_chat_and_valid_draft(self):
        for chat, draft in (({"id": 42, "type": "group"}, 12), ({"id": 42, "type": "private"}, True),
                            ({"id": 42, "type": "private"}, 0), ({"id": 43, "type": "private"}, 12)):
            log = webhook.run({"update_id": 9, "stopped_message_generation": {"chat": chat, "draft_id": draft}})["log"]
            self.assertFalse(any(e[0] == "sqs" for e in log))
            self.assertTrue(any(e[0] == "activity" and e[1]["outcome"] == "refused" for e in log))

    def test_native_stop(self):
        self.check_stop(42)

    def test_stop_rejects_wrong_group_message_chat_and_actor_at_host(self):
        proc, _ = self.begin(-100)
        p = self.progress()
        token = p["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[-1]
        for chat, actor, message in ((-101, "42", 91), (-100, "43", 91), (-100, "42", 99)):
            self.queue.send("", chat_id=chat, user_id=actor, command="stop_reply", token=token, message_id=message)
            self.bridge.poll(wait=0)
        self.assertEqual([e["reason"] for e in self.events if e.get("action") == "bridge.stop_reply"],
                         ["stale_reply", "not_allowed", "stale_reply"])
        self.assertIsNone(proc.poll())
        self.complete()

    def test_group_stop(self):
        self.check_stop(-100)


class ClaudePartialsTest(unittest.TestCase):
    def frames(self, *events):
        messages = provider_progress.Messages(str(support.ROOT / "host/providers/claude/progress.py"))
        return [frame for event in events if (frame := messages.accept(json.dumps(event)))]

    def test_only_main_text_for_the_active_message_and_block(self):
        child = {"parent_tool_use_id": "tool"}
        self.assertEqual(self.frames(
            chunk("hidden"), start_message("msg"), start_block(0, "thinking", thinking=""),
            chunk("hidden"), stream("content_block_stop", index=0),
            start_block(1, "tool_use", name="Read", input={}), chunk("hidden", 1),
            stream("content_block_stop", index=1), start_block(2),
            start_message("child") | child, start_block(0) | child, chunk("hidden", 2) | child,
            chunk("hidden", 2) | {"agent_id": "child"},
            chunk("A public ", 2) | {"api_message_id": "msg"}, chunk("answer.", 2),
            stream("content_block_stop", index=2), chunk("hidden", 2), stream("message_stop"),
            start_message("msg"), start_block(0), chunk("hidden"),
            start_message("next"), start_block(0), chunk("Next."), result("Next."),
            chunk("hidden"), completed("late", type="text", text="hidden")),
            ["partial 1 A public ", "partial 1 A public answer.", "partial 2 Next."])

    def test_private_malformed_or_stale_fragments_never_release_a_suffix(self):
        start = start_message("msg")
        self.assertEqual(self.frames(
            start, start_block(0), chunk("Checking. "), completed("msg", type="text", text="Checking. "),
            stream("content_block_stop", index=0), start_block(1), chunk("Debug: hidden", 1),
            completed("msg", type="text", text="Debug: hidden"), stream("content_block_stop", index=1),
            start_block(2), chunk("hidden suffix", 2), *finish_message("msg", "hidden suffix", 2)),
            ["partial 1 Checking. ", "progress Checking. "])
        for events in (
            [start | {"parent_tool_use_id": "agent"}], [start | {"is_api_error_message": True}],
            [start | {"isMeta": True}], [start | {"error": "server_error"}],
            [stream("message_start", message=message("msg") | {"model": "<synthetic>"})],
            [stream("message_start", message=message("msg") | {"role": "user"})],
            [start, start_block(0), chunk("hidden", 1)],
            [start, start_block(0), chunk("hidden") | {"session_id": "other"}],
            [start, start_block(0), chunk("hidden") | {"api_message_id": "other"}],
            [start, start_block(0), stream("message_stop")],
            [start, start_block(0), stream("content_block_delta", index=0, delta={})],
            [start, start_block(0), stream("content_block_delta", index=0, delta=dict(type="thinking_delta"))],
            [start, start_block(0), dict(type="system", subtype="api_retry")],
            [start, start_block(0), dict(type="system", subtype="compact_boundary")],
            [start, start_block(0), chunk("x" * 4097)],
        ):
            with self.subTest(kind=events[-1]["type"]):
                self.assertFalse(self.frames(*events, chunk("hidden"), start_block(0), chunk("hidden")))
        for first, second in (("<thi", "nk>hidden"), ("[Now", ": hidden]"), ("ghp_", "a" * 36),
                              ("NO_UP", "DATE"), ("[DE", "BUG] hidden"),
                              ('{"input":{"prompt":"hidden"}', ',"type":"tool_use"}')):
            with self.subTest(prefix=first):
                self.assertFalse(self.frames(start, start_block(0), chunk(first), chunk(second), chunk("hidden")))
                self.assertFalse(self.frames(start, start_block(0), chunk(first),
                                             completed("msg", type="text", text=first),
                                             stream("content_block_stop", index=0), start_block(1),
                                             chunk(second, 1), chunk("hidden", 1)))

    def test_partial_activity_or_unknown_stream_shape_blocks_replay(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        env = dict(RA_REPLY_TEXTS="1", RA_ORDERED_ROUTE="1", RA_TRACES=tmp, RA_PROGRESS_FD="9")
        for event in (chunk("hidden"), start_block(0, "tool_use", name="Read", input={"prompt": "hidden"}),
                      stream("ping", content="hidden"), stream("unknown"), stream("ping") | {"agent_id": "child"},
                      stream("ping") | {"subtype": "tool_progress"}):
            with self.subTest(event=event):
                parsed = provider_call("claude", "claude_chat_json", jsonl(event, CLAUDE_LIMIT), env)
                self.assertTrue(parsed["limited"])
                self.assertNotIn("safe_retry", parsed)
        traces = [p.read_text() for p in Path(tmp).rglob("*.jsonl")]
        self.assertIn("route.claude_rejection", str(traces))
        self.assertNotIn("hidden", str(traces))

    def test_partials_leave_completed_reply_accounting_and_recovery_unchanged(self):
        env = dict(RA_REPLY_TEXTS="1", RA_ORDERED_ROUTE="1")
        final = result("")
        ordinary = [completed("msg", type="text", text="Public."), final]
        streamed = [start_message("msg"), start_block(0), chunk("Public."), *finish_message("msg", "Public."), final]
        parsed = provider_call("claude", "claude_chat_json", jsonl(*streamed), env)
        self.assertEqual(parsed, provider_call("claude", "claude_chat_json", jsonl(*ordinary), env))
        self.assertEqual(parsed["metrics"]["context_window"], 200000)
        self.assertEqual(parsed["metrics"]["usage"]["output_tokens"], 5)
        self.assertEqual(parsed["texts"], ["Public."])
        self.assertEqual(tb.parse_reply("claude", 0, json.dumps(parsed), ""), ("claude-thread", "Public.", None))


class WrapperTest(GatewayChatHarness):
    """Exercise real shell pipelines, with the CLI replaced by a paused local fixture."""

    def check_wrapper(self, provider, model):
        if provider == "claude":
            ids = iter(range(100))

            def note(*texts, key=None, **extra):
                return {"type": "assistant", "parent_tool_use_id": None, "uuid": "123", "session_id": "s",
                        "message": {"type": "message", "role": "assistant", "model": "model", "id": key or str(next(ids)),
                                    "content": [{"type": "text", "text": t} for t in texts]}, **extra}

            public = note("Visible ", "note.")
            public["message"]["content"].extend([{"type": "thinking", "thinking": "hidden"},
                                                 {"type": "tool_use", "input": {"prompt": "hidden"}}])
            events = [{"type": "system", "subtype": "init", "session_id": "s"},
                      note("hidden", parent_tool_use_id="tool"), note("hidden", agent_id="child"),
                      note("hidden", error="authentication_failed"),
                      note("Capacity window closed.", is_api_error_message=True, api_error="usage_limit_reached"),
                      note("Account window closed.", is_api_error_message=True),
                      note("Session window closed.", api_error="usage_limit_reached"),
                      note("AKIA" + "AB12" * 4, "hidden."), note("prefix", "xapp-1-TEST-hidden"),
                      note("password = ", "hidden-value"), note("<thi", "nk>hidden"),
                      note("password = ", key="split"), note("hidden-value", key="split"),
                      note("AKIA" + "AB12" * 4, key="blocked"), note("hidden", key="blocked"),
                      note("<system-reminder>", key="control"), note("hidden", key="control"),
                      note("xapp-", key="token"), note("1-test-hidden", key="token"),
                      note("https://reader:", key="url"), note("hidden@example.invalid/", key="url"),
                      note("p" * 18000 + "password = ", key="long"), note("hidden-value", key="long"),
                      note(None, key="malformed"), note("hidden-value", key="malformed"),
                      note("hidden", key="excluded", is_api_error_message=True), note("hidden", key="excluded"),
                      note('```json\n{"input":{"command":"hidden"}')]
            events.extend(note(secret) for secret in (*MARKDOWN_SECRETS, *INTERNAL_MESSAGES))
            events.extend([note("xapp\\", key="escaped"), note("-1-TEST-hidden", key="escaped"),
                           note("_Password_:", key="italic"), note(" hidden", key="italic")])
            for i, text in enumerate(private_messages()):
                split = (text.index("@") if "@" in text else text.index(',"type"') if "type" in text
                         else text.index("]"))
                events.extend([note(text), note(text[:split], key=f"split{i}"), note(text[split:], key=f"split{i}")])
            events.extend([note("Checking ", key="safe"), note("the docs.", key="safe"), public])
            final = [note("Done."), {"type": "result", "subtype": "success", "result": "Done.",
                                     "session_id": "s", "num_turns": 2, "is_error": False}]
        else:
            def item(kind, text):
                return {"type": "item.completed", "item": {"id": "item_1", "type": kind, "text": text}}

            events = [{"type": "thread.started", "thread_id": "s"}, {"type": "turn.started"},
                      item("reasoning", "hidden"), item("command_execution", "hidden"),
                      dict(item("agent_message", "hidden"), agent_id="child"),
                      *(item("agent_message", private) for private in private_messages()),
                      *(item("agent_message", secret) for secret in (*MARKDOWN_SECRETS, *INTERNAL_MESSAGES)),
                      item("agent_message", "https://reader:hidden@example.invalid/"),
                      item("agent_message", "xapp-1-TEST-hidden"), item("agent_message", "[Feed since 9: hidden]"),
                      item("agent_message", "Checking the docs."), item("agent_message", "Visible note.")]
            final = [item("agent_message", "Done."), {"type": "turn.completed"}]
        self.events(events)
        (self.tmp / "final").write_text("".join(json.dumps(e) + "\n" for e in final))
        self.fake("claude" if provider == "claude" else "codex",
                  '[[ " $* " != *" app-server "* ]] || exit 2\n'  # exec-only installation
                  'cat >/dev/null\ntest -z "${RA_PROGRESS_FD:-}" || exit 9\n'
                  'cat "$HOME/events"\nread -r _ <"$HOME/release"\ncat "$HOME/final"\n')
        os.mkfifo(self.tmp / "release")
        gate = os.open(self.tmp / "release", os.O_RDWR)
        self.addCleanup(os.close, gate)
        script = (f". '{support.ROOT}/host/lib/common.sh'; . '{support.ROOT}/host/providers/{provider}/provider.sh'; "
                  "provider_chat")
        rx, tx = socket.socketpair(type=socket.SOCK_DGRAM)
        with rx, tx:
            env = dict(HOME=str(self.tmp), PATH=f"{self.bin}:{os.environ['PATH']}", RA_WORKDIR=str(self.work),
                       RA_LAUNCH_SETTINGS='{"tool_trace":"off"}', RA_ACCOUNT_DIR=str(self.tmp / self.ACCOUNT_DIR),
                       RA_GATEWAY_CLIENT_FILE=str(self.tmp / "client.json"), RA_GPU_TOOL=str(self.gpu),
                       RA_REPLY_TEXTS="1", RA_ORDERED_ROUTE="1", RA_PROGRESS_FD=str(tx.fileno()), RA_MODEL=model,
                       RA_TRACES=str(self.tmp / "traces"))
            with subprocess.Popen(["bash", "-euo", "pipefail", "-c", script], env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(tx.fileno(),),
                                  start_new_session=True) as proc:
                try:
                    if provider == "claude":
                        done, preview = threading.Event(), Mock()
                        preview.progress.side_effect = lambda text: done.set() if text == "Visible note." else None
                        receiver = threading.Thread(target=live_reply.receive, args=(rx, done, preview), daemon=True)
                        receiver.start()
                        receiver.join(5)
                        self.assertFalse(receiver.is_alive(), proc.poll())
                        shown = [c.args[0] for c in preview.progress.call_args_list]
                        self.assertEqual(shown, ["Checking ", "Checking the docs.", "Visible note."])
                        preview.answer_delta.assert_not_called()
                        self.assertIsNone(proc.poll())
                    os.write(gate, b"go\n")
                    out, err = proc.communicate(timeout=10)
                    if provider != "claude":
                        # The exec-only relay has exited. No optional text, even from completions.
                        with self.assertRaises(BlockingIOError):
                            rx.recv(1, socket.MSG_DONTWAIT)
                finally:
                    if proc.poll() is None:
                        chat_turn.kill_group(proc)
                self.assertEqual(proc.returncode, 0, err)
                self.check_rendered(provider, out, err)
            # Streaming disabled uses the same public collector without a preview socket.
            del env["RA_PROGRESS_FD"]
            os.write(gate, b"go\n")
            ordinary = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, input=b"",
                                      capture_output=True, timeout=10, check=True)
            self.check_rendered(provider, ordinary.stdout, ordinary.stderr)

    def check_rendered(self, provider, out, err):
        self.assertEqual(json.loads(out)["text"], "Done.")
        session, reply, limit = tb.parse_reply(provider, 0, out.decode(), err.decode())
        self.assertEqual((session, limit), ("s", None))
        display, process = tb.answer_of(reply)
        self.assertEqual(process.texts, ("Checking the docs.", "Visible note."))
        client = Client()
        answer = support.notice_sender(client).send_answer(owner_notice.Origin(42), display, process=process)
        self.assertIn("Earlier messages", answer.parts[0]["text"])
        self.assertIn("Done.", answer.parts[0]["text"])
        transcript = tb.transcript_record.delivered_text(answer.parts, display, process)
        self.assertEqual(transcript, "Checking the docs.\n\nVisible note.\n\nDone.")
        for forbidden in ("hidden", "window closed", "password", "reader:", "xapp-"):
            self.assertNotIn(forbidden, str((out, err, client.delivered, transcript)))

    def test_lost_datagram_and_malformed_input_cannot_publish_continuations(self):
        def block(key, text):
            return json.dumps({"type": "assistant", "parent_tool_use_id": None,
                               "message": {"role": "assistant", "id": key,
                                           "content": [{"type": "text", "text": text}]}}).encode() + b"\n"

        raw = (block("one", "Checking password") + block("one", " = hidden") + b'{"type":\n'
               + block("other", "uncertain") + block("two", "hidden continuation")
               + b'{"type":"user","parent_tool_use_id":null,"message":{"role":"user","content":[{"type":"tool_result"}]}}\n'
               + block("two", "still hidden") + block("three", "Visible note."))
        source, sink = io.BytesIO(raw), io.BytesIO()
        with patch.object(provider_progress.sys, "stdin", Mock(buffer=source)), \
                patch.object(provider_progress.sys, "stdout", Mock(buffer=sink)), \
                patch.dict(os.environ, RA_PROGRESS_FD="99"), patch.object(os, "set_blocking"), \
                patch.object(os, "write", side_effect=[BlockingIOError(), 1]) as write:
            provider_progress.relay(str(support.ROOT / "host/providers/claude/progress.py"))
        self.assertEqual(sink.getvalue(), raw)
        self.assertEqual([call.args[1] for call in write.call_args_list],
                         [b"progress Checking password", b"progress Visible note."])

    def test_claude_final_recovery_is_independent_of_progress_limits(self):
        def note(key, *texts, **extra):
            return dict(type="assistant", parent_tool_use_id=None, message=dict(
                role="assistant", id=key, content=[dict(type="text", text=t) for t in texts])) | extra

        self.fake("claude", 'cat >/dev/null\ncat "$HOME/events"\n')
        script = (f". '{support.ROOT}/host/lib/common.sh'; . '{support.ROOT}/host/providers/claude/provider.sh'; "
                  f"{support.STDLIB_PYTHON}provider_chat")
        for events in ([note("last", '{"input":{"command":"hidden"}')],
                       [note("last", '{"accessToken":"hidden"}')],
                       [note("last", '{"accessToken":{"type":"main","value":"hidden"}}')],
                       [note("last", '{"properties":{"accessToken":{"type":"main","value":"hidden"}}}')],
                       [note("last", '{"properties":{"accessToken":{"type":"string","value":"hidden"}}}')],
                       [note("last", '{"properties":{"accessToken":{"type":"string"}},"accessToken":"hidden"}')],
                       [note("last", '{"properties":{"token":{"type":"string","description":{"value":"hidden"}}}}')],
                       [note("last", '{"properties":{"token":{"type":"string","description":"**Password**: hidden"}}}')],
                       [note("last", "Checking", "Debug: hidden")],
                       [note("last", "AKIA" + "AB12" * 4, "hidden")],
                       [note("last", '{"properties":{"token":{"type":"string","password":"hidden"}}}')],
                       [note("last", "Debug: hidden")],
                       [note("last", "## [DEBUG] hidden")],
                       [note("last", '{"type":"tool_use","input":"hidden"}')],
                       [note("last", "hidden", parent_tool_use_id="tool"), note("last", "hidden suffix")],
                       [note("last", "_Password_:"), note("other", "Checking."), note("last", "hidden [")],
                       [note("last", "hidden [", is_api_error_message=True)]):
            stream = [*events, dict(type="result", subtype="success", is_error=False, result="", session_id="s")]
            parsed = provider_call("claude", "claude_chat_json", "".join(json.dumps(e) + "\n" for e in stream),
                                   {"RA_ORDERED_ROUTE": "1", "RA_UNATTENDED_ROUTE": "", "RA_REPLY_TEXTS": "1",
                                    "RA_TRACES": str(self.tmp / "traces")})
            self.assertNotIn("recovery", parsed)
            self.assertNotIn("hidden", json.dumps(parsed))
        for count, final in ((256, "Result 界."), (1, "Result " + "example " * 2100 + "界."),
                             (1, '{"type":"object","properties":{}}'),
                             (1, '{"type":"object","properties":{"items":{}, "nextPageToken":{"type":"string"}}}'),
                             (1, json.dumps({"type": "object", "properties": {
                                 "nextPageToken": {"type": "string", "description": 'Say "hello"'}}})),
                             (1, json.dumps({"properties": {
                                 "nextPageToken": {"type": ["string", "null"], "pattern": r"^\d+$"}}})),
                             (1, "Debug logging is disabled."),
                             (1, json.dumps({"role": "editor", "example": 'Say "hello"'})),
                             (1, "The valid range is [0, 10)."), (1, "Use `[` to open a list."),
                             (1, 'Type "[" before the object {"a": 1}.')):
            notes = [note(str(i), "Checking.") for i in range(count)]
            for result in ("", final[:-2] + "�" + final[-1]):
                # Exercise both the selector's block checks and the collector's event checks.
                split = final.index('Token":') + len('Token":') if 'Token":' in final else len(final) - 2
                blocks = (final[:split],) if result else (final[:split - 1], final[split - 1:split])
                self.events([*notes, note("last", *blocks), note("last", final[split:]),
                             note("child", "hidden", parent_tool_use_id="tool"),
                             note("error", "hidden", is_api_error_message=True),
                             dict(type="result", subtype="success", is_error=False, result=result, session_id="s")])
                for live in (False, True):
                    rx, tx = socket.socketpair(type=socket.SOCK_DGRAM)
                    with self.subTest(live=live, count=count, prefix=final[:12], damaged=bool(result)), rx, tx:
                        env = dict(HOME=str(self.tmp), PATH=f"{self.bin}:{os.environ['PATH']}", RA_WORKDIR=str(self.work),
                                   RA_LAUNCH_SETTINGS='{"tool_trace":"off"}', RA_ACCOUNT_DIR=str(self.tmp / self.ACCOUNT_DIR),
                                   RA_REPLY_TEXTS="1", RA_ORDERED_ROUTE="1", RA_MODEL="model")
                        if live:
                            env["RA_PROGRESS_FD"] = str(tx.fileno())
                        proc = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, input="",
                                              pass_fds=(tx.fileno(),) if live else (), text=True, capture_output=True,
                                              timeout=10, check=True)
                        session, reply, limit = tb.parse_reply("claude", 0, proc.stdout, proc.stderr)
                        self.assertEqual((session, limit), ("s", None))
                        self.assertEqual(reply.final, final)
                        self.assertEqual(reply.process, ("Checking.",))
                        self.assertNotIn("hidden", proc.stdout + proc.stderr)

    def test_claude_with_model_override(self):
        self.check_wrapper("claude", "model")

    def test_codex(self):
        self.check_wrapper("codex", "")

    def test_gateway(self):
        self.check_wrapper("local", "local-qwen")
