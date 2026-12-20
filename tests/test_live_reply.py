"""Webhook to busy chat worker and back, with a provider paused on a pipe and no external calls."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import support
import test_wake_bot_telegram_replay as webhook
from test_chat_fallback import provider_call
from test_telegram_bridge import FakeSQS
from test_local_provider import GatewayChatHarness
from chat import chat_bridge, chat_turn, live_reply, owner_notice, telegram_api, telegram_preview, turn_core as tb
from ra_common.user_settings import Store
from chat.turn_channel import Process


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
    for event in ("delta First ", "delta answer"):
        os.write(int(write), event.encode())
    os.read(control, 1)
print(json.dumps({
    b"q": dict(error="Quota exceeded.", safe_retry="quota", limited=True),
    b"e": dict(error="Provider failure"),
    b"f": dict(session_id="session", text="Done.", texts=["Done."]),
    b"s": dict(session_id="session", text="NO_UPDATE")
}.get(command, dict(session_id="session", text="**Done.**", texts=["Checking now.", "**Done.**"]))))
"""

FLOOD = {"ok": False, "error_code": 429, "parameters": {"retry_after": 90}}


class Client(telegram_api.Telegram):
    def __init__(self):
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
        return {"ok": True, "result": {"message_id": params.get("message_id", len(self.calls) + 90)}}


class LiveTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = Client()
        self.events, self.runs, self.sessions = [], [], []
        self.launches = []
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
        with os.fdopen(reader, "rb"):
            proc = subprocess.Popen([sys.executable, "-c", FAKE, str(reader), self.note], text=True,
                                    pass_fds=(*pass_fds, reader), start_new_session=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env={k: v for k, v in extra.items() if v is not None})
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
            for frame in [*frames, b"progress Visible note."]:
                writer.send(frame)
            timer = threading.Timer(1, done.set)
            timer.start()
            try:
                live_reply.receive(reader, done, preview)
            finally:
                timer.cancel()
        return preview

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
        self.filtered([b"progress <system-reminder>", b"progress hidden"]).progress.assert_not_called()
        self.filtered([b"progress &lt;analysis&gt;hidden", b"progress hidden"]).progress.assert_not_called()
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
        for secret in ("ghs_" + "A" * 36, "ghu_" + "B" * 36, "ghr_" + "C" * 36,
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
        os.write(gate, b"a")
        self.wait(lambda: self.client.calls[-1][1].get("text") == "**Done.**")
        observed = self.bridge.running["42"].preview.last[1]
        os.write(gate, b"x")
        self.wait(lambda: not self.bridge.running)
        stats, = self.stats()
        self.assertLess(stats["first_progress_ms"], observed)
        self.assertEqual(stats["first_answer_ms"], observed)

    def test_group_edits_in_place(self):
        self.begin(-100)
        self.progress()
        final = self.complete()
        self.assertEqual(final["message_id"], 91)
        self.assertEqual([m for m, _, _ in self.client.calls].count("sendMessage"), 1)
        self.assertNotIn("chat:stop:", str(final))
        stats, = self.stats()
        self.assertLessEqual(stats["first_progress_ms"], stats["first_answer_ms"])

    def test_preview_failure_never_relaunches(self):
        self.client.fail = True
        self.begin(-100)
        self.progress()
        self.complete()
        self.assertEqual(len(self.runs), 1)
        self.assertTrue(any(e.get("reason") == "preview_failed" for e in self.events))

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
        self.assertEqual([m for m, _, _ in self.client.calls], ["sendMessage"])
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
        self.assertEqual([m for m, _, _ in self.client.calls], ["sendMessage"])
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
            clock.monotonic.return_value = time.monotonic()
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

        with patch.object(self.client, "_request", request), patch.object(telegram_preview, "time", wraps=time) as clock:
            clock.monotonic.return_value = time.monotonic()
            clock.sleep.side_effect = log.append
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
            clock.monotonic.return_value = time.monotonic()
            os.write(gate, b"p")
            self.wait(lambda: not preview.worker.is_alive())
            self.assertEqual(request.call_args.args[0], "editMessageText")
            self.stop(-100, old)
            self.wait(lambda: not self.bridge.running)
            self.assertEqual(request.call_count, 1)
            threads.Timer.return_value.start.assert_called_once()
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
        self.assertEqual(self.complete()["message_id"], 92)

    def test_long_group_answer_reuses_first_part_and_keeps_last_buttons(self):
        self.begin(-100)
        self.progress()
        text = "A paragraph. " * 650
        process = Process(("Checking now.",), "Checking now.\n\n" + text)
        with patch.object(tb, "answer_of", return_value=(text, process)):
            os.write(self.runs[-1][1], b"x")
            self.wait(lambda: not self.bridge.running)
        parts = [p for _, p, _ in self.client.calls[1:]]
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
            clock.monotonic.return_value = time.monotonic()
            clock.sleep.side_effect = log.append
            os.write(self.runs[-1][1], b"x")
            self.wait(lambda: not self.bridge.running)
        self.assertEqual(log[0][0], "sendMessage")
        self.assertEqual(log[1:3], [90, log[0]])
        self.assertGreater(len(log), 3)
        self.assertEqual([m for m, _, _ in self.client.calls].count("editMessageText"), 1)
        parts = self.client.delivered[1:]
        self.assertIn("Earlier messages", parts[0]["text"])
        self.assertEqual(parts[0]["message_id"], 91)
        self.assertNotIn("chat:new", str(parts[:-1]))
        self.assertIn("chat:new", str(parts[-1]))
        indexed = self.bridge.state["-100"]["msgs"]
        self.assertIn("91", indexed)
        self.assertTrue(all(str(i + 92) in indexed for i in range(1, len(parts))))
        self.assertEqual(self.record.call_args.kwargs["reply_text"], process.joined)
        self.assertEqual(self.stats()[0]["flood_limits"], 1)
        self.assertEqual(len(self.runs), 1)

    def test_private_persistent_send_retries_after_flood_without_repeating_draft(self):
        self.begin(42)
        self.progress()
        original = self.client.call
        with patch.object(self.client, "call", side_effect=[FLOOD, unittest.mock.DEFAULT], wraps=original) as send, \
                patch.object(telegram_preview, "time", wraps=time) as clock:
            clock.monotonic.return_value = time.monotonic()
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
        kept = {"origin": {"chat_id": "42", "conv_id": "c1"}}
        event = {"kind": "closed", "trace_id": "t_1234567890abcdef"}
        self.enterContext(patch.object(tb.turn_record, "verify_sub", return_value=(kept, None, False)))
        self.enterContext(patch.multiple(sub, take_event=lambda *_: ({"id": "sub1"}, event),
                                         current_pr=lambda *_: (kept, {"number": 1}, None),
                                         prompt=lambda *_: ("Check the PR.", {})))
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
        self.assertEqual(self.client.delivered[1]["text"], self.note)
        self.complete()
        self.assertEqual([a for a, _, _ in self.launches], ["claude", "codex"])
        self.assertEqual([s["flood_limits"] for s in self.stats()], [1, 0])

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
            params = self.progress()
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


class WrapperTest(GatewayChatHarness):
    """Exercise real shell pipelines, with the CLI replaced by a paused local fixture."""

    def check_wrapper(self, provider, model):
        if provider == "claude":
            def note(*texts, **extra):
                return {"type": "assistant", "parent_tool_use_id": None, "uuid": "123", "session_id": "s",
                        "message": {"type": "message", "role": "assistant", "model": "model",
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
                      note("password = ", "hidden-value"), public, note("<thi", "nk>hidden")]
            final = [note("Done."), {"type": "result", "subtype": "success", "result": "Done.",
                                     "session_id": "s", "num_turns": 2, "is_error": False}]
        else:
            def item(kind, text):
                return {"type": "item.completed", "item": {"id": "item_1", "type": kind, "text": text}}

            events = [{"type": "thread.started", "thread_id": "s"}, {"type": "turn.started"},
                      item("reasoning", "hidden"), item("command_execution", "hidden"),
                      item("agent_message", "Visible note.")]
            final = [item("agent_message", "Done."), {"type": "turn.completed"}]
        self.events(events)
        (self.tmp / "final").write_text("".join(json.dumps(e) + "\n" for e in final))
        self.fake("claude" if provider == "claude" else "codex",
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
                       RA_REPLY_TEXTS="1", RA_ORDERED_ROUTE="1", RA_PROGRESS_FD=str(tx.fileno()), RA_MODEL=model)
            with subprocess.Popen(["bash", "-euo", "pipefail", "-c", script], env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(tx.fileno(),),
                                  start_new_session=True) as proc:
                try:
                    done, preview = threading.Event(), Mock()
                    if provider != "claude":
                        preview.progress.side_effect = lambda _: done.set()
                    # Claude's final split control tag closes the reader. No part of it may escape.
                    receiver = threading.Thread(target=live_reply.receive, args=(rx, done, preview), daemon=True)
                    receiver.start()
                    receiver.join(5)
                    self.assertFalse(receiver.is_alive(), proc.poll())
                    preview.progress.assert_called_once_with("Visible note.")
                    preview.answer_delta.assert_not_called()
                    self.assertIsNone(proc.poll())
                    os.write(gate, b"go\n")
                    out, err = proc.communicate(timeout=10)
                finally:
                    if proc.poll() is None:
                        chat_turn.kill_group(proc)
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual(json.loads(out)["text"], "Done.")
                self.assertNotIn(b"hidden", err)

    def test_claude_with_model_override(self):
        self.check_wrapper("claude", "model")

    def test_codex(self):
        self.check_wrapper("codex", "")

    def test_gateway(self):
        self.check_wrapper("local", "local-qwen")
