"""Webhook to busy chat worker and back, with a provider paused on a pipe and no external calls."""

import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import support
import test_wake_bot_telegram_replay as webhook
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
                  "progress Checking now."]:
        os.write(int(write), event.encode())
control = int(sys.argv[1])
if os.read(control, 1) == b"d":
    for event in ("delta First ", "delta answer"):
        os.write(int(write), event.encode())
    os.read(control, 1)
print(json.dumps(dict(session_id="session", text="**Done.**", texts=["Checking now.", "**Done.**"])))
"""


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
        self.settings = {}
        self.store = Store(None, None, {"timezone": "UTC"})
        self.store.read = lambda: ({"values": self.settings.copy()}, None)
        self.enterContext(patch.object(tb.host_config, "owner_settings_store", return_value=self.store))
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
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb"):
            proc = subprocess.Popen([sys.executable, "-c", FAKE, str(reader)], text=True,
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

    def begin(self, chat):
        n = len(self.runs)
        self.queue.send("Please check.", chat_id=chat)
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

    def test_filter_never_offers_control_frames_to_the_adapter(self):
        from unittest.mock import Mock
        import threading

        done, preview = threading.Event(), Mock()
        preview.progress.side_effect = lambda _: done.set()
        reader, writer = socket.socketpair(type=socket.SOCK_DGRAM)
        with writer:
            for frame in (b"reasoning hidden", b"progress NO_UPDATE", b"progress [Now: hidden]",
                          b"progress [DEBUG] hidden", b"progress <system-reminder>hidden",
                          b"progress token=hidden", b"progress Visible note."):
                writer.send(frame)
            timer = threading.Timer(1, done.set)
            timer.start()
            try:
                live_reply.receive(reader, done, preview)
            finally:
                timer.cancel()
        preview.progress.assert_called_once_with("Visible note.")
        preview.answer_delta.assert_not_called()

    def test_group_edits_in_place(self):
        self.begin(-100)
        self.progress()
        final = self.complete()
        self.assertEqual(final["message_id"], 91)
        self.assertEqual([m for m, _, _ in self.client.calls].count("sendMessage"), 1)
        self.assertNotIn("chat:stop:", str(final))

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
        with patch.object(self.client, "preview_call", side_effect=[None, {"error_code": 429}, None]) as call:
            self.assertIsNone(group.replace({"chat_id": -100, "text": "Done."}))
        self.assertEqual([c.args[0] for c in call.call_args_list], ["editMessageText", "editMessageText", "deleteMessage"])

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

    def test_no_preview_for_background_turns_or_cards(self):
        channel = self.bridge.notices
        with patch.object(channel, "preview", side_effect=AssertionError) as preview:
            for name, module, action in (("task", tb, "run_task"), ("mail", tb.mail_turns, "run"),
                                         ("jobfail", tb.job_failures, "run"),
                                         (tb.chat_decisions.KIND, tb.chat_decisions, "run"),
                                         (tb.pr_sub_turns.KIND, tb.pr_sub_turns, "run")):
                with patch.object(module, action) as dispatch:
                    tb.handle(channel, {"42"}, {}, {"chat_id": 42, "user_id": "42", name: {"kind": "followup"}})
                    dispatch.assert_called_once()
            channel.send_text(owner_notice.Origin(42), "Approval", buttons=[("Apply", "card:apply")])
            preview.assert_not_called()
        self.assertIn("card:apply", str(self.client.calls))

    def test_attempt_replacement_discards_pending_updates_and_takes_one_snapshot(self):
        self.enterContext(patch.object(telegram_preview.Private, "interval", 30))
        channel = self.bridge.notices
        turn = chat_turn.Turn("42", body={"chat_id": 42})
        with tb.host_config.turn_settings(), live_reply.interactive(turn, channel, turn.body):
            with live_reply.launch(turn, {}, "t_12345678"):
                old = turn.preview
                old.progress("First attempt.")
                self.wait(lambda: self.client.calls)
                old.progress("Outdated.")
            self.settings["telegram_streaming"] = "off"
            with live_reply.launch(turn, {}, "t_12345678"):
                self.assertFalse(turn.preview.matches(old.target.token, None))
                old.progress("Outdated.")
                turn.preview.progress("Second attempt.")
                self.wait(lambda: len(self.client.calls) > 1)
        self.assertEqual([p["text"] for _, p, _ in self.client.calls], ["First attempt.", "Second attempt."])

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

    def stop(self, chat, params, actor=42):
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
        log = webhook.run({"update_id": 777, **event})["log"]
        self.assertNotIn("Checking now.", str(log))
        records = [e[1] for e in log if e[0] == "activity" and e[1]["action"] == "stop_reply"]
        queued = [e[2] for e in log if e[0] == "sqs" and json.loads(e[2]).get("command")]
        if actor != 42:
            self.assertEqual(records[0]["outcome"], "refused")
            self.assertFalse(queued)
            return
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
        self.assertIsNone(proc.poll())
        self.stop(chat, params)
        self.wait(lambda: not self.bridge.running)
        self.assertLess(proc.returncode, 0)
        self.assertEqual(self.record.call_args.kwargs["outcome"], "aborted")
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
                         ["ok", "refused", "refused"])
        self.assertTrue(any(e.get("meta", {}).get("cancelled") for e in self.events))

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
            def note(text, **extra):
                return {"type": "assistant", "parent_tool_use_id": None, "uuid": "123", "session_id": "s",
                        "message": {"type": "message", "role": "assistant", "model": "model",
                                    "content": [{"type": "thinking", "thinking": "hidden"},
                                                {"type": "text", "text": text},
                                                {"type": "tool_use", "input": {"prompt": "hidden"}}]}, **extra}

            events = [{"type": "system", "subtype": "init", "session_id": "s"},
                      note("hidden", parent_tool_use_id="tool"), note("hidden", agent_id="child"),
                      note("hidden", error="authentication_failed"), note("Visible note.")]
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
                    self.assertTrue(select.select([rx], [], [], 5)[0], proc.poll())
                    self.assertEqual(rx.recv(1024), b"progress Visible note.")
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
