"""Protected transcript records, from bridge delivery through the root writer."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

import support
import turn_replay
from test_turn_channel import RoomChannel

from chat import owner_notice, telegram_api, telegram_notices, transcript_record, turn_channel, turn_core
from ra_common import files, transcript_format, transcript_scrub

TRACE_ID = "t_aabbccdd"
NOW = datetime(2026, 12, 12, 18, 0, tzinfo=ZoneInfo("America/Los_Angeles"))


def record(**fields):
    return dict({"v": 1, "ts": "2026-12-13T02:00:00Z", "platform": "telegram", "chat_id": "-1001",
                 "chat_kind": "group", "kind": "chat", "conv_id": "1abcdef0", "agent": "claude",
                 "profile_id": "claude-main", "trace_id": TRACE_ID, "user_text": "Question",
                 "reply_text": "Answer", "outcome": "ok", "attachments": {"count": 0, "paths": []}},
                **fields)


class ScrubTest(unittest.TestCase):
    def test_token_shapes(self):
        for secret in (
            "AKIA" + "A1" * 8,
            "ASIA" + "A1" * 8,
            "aws_secret = " + "abcD" * 10,
            "aws_secret " + "ABCD" * 10,
            '"AWS_SECRET_ACCESS_KEY": "' + "a+/=" * 10 + '"',
            "ghp_" + "Ab1" * 12,
            "gho_" + "a1B" * 12,
            "ghs_" + "a1B" * 12,
            "ghu_" + "a1B" * 12,
            "ghr_" + "a1B" * 12,
            "AIza" + "abc-_" * 7,
            "ya29." + "Ab1_" * 10,
            "github_pat_" + "a_C" * 25,
            "sk-proj-" + "aA-_" * 12,
            "sk-ant-api03-" + "zZ-_" * 12,
            "xoxb-12345-67890-AbcdefGhiJKL",
            "xoxr-12345-67890-abc",
            "xapp-1-TEST-12345-synthetic",
            "https://reader:synthetic-value@example.invalid/",
            "_https://reader:synthetic-value@example.invalid/path_",
            "//reader:synthetic-value@example.invalid/path",
            "123456789:" + "aB-_" * 8 + "xyz",
            "Authorization: Bearer abc.def_123~456==",
            "Authorization: Bearer short",
            "Bearer abc.def_123~456==",
            "Bearer `abc.def_123~456==`",
            "Bearer `short`",
            "AWS_SECRET_ACCESS_KEY = `" + "abcD" * 10 + "`",
            "-----BEGIN OPENSSH PRIVATE KEY-----\nabcdef\n-----END OPENSSH PRIVATE KEY-----",
            "-----BEGIN PRIVATE KEY-----\nclipped payload",
            "4111 1111 1111 1111",
            "5555-5555-5555-4444",
            "4222222222222",
            "4000000000000000006",
        ):
            with self.subTest(secret=secret):
                value = transcript_scrub.scrub(f"Before {secret}\nAfter")
                self.assertIn("[redacted]", value)
                self.assertNotIn(secret, value)

    def test_ordinary_messages(self):
        for message in (
            "周一下午给我打电话，号码是 415-555-0132。",
            "请查我的订单 1234567890123456，和 FedEx 运单 000000000000。",
            "Let’s meet at 5. Call +1 (650) 555-0123.",
            "Call 650-555-0123 415-555-0132",
            "电话 650 555 0123 415 555 0132",
            "Tracking code 99-4111-1111-1111-1111-99 arrived.",
            "Order #4111 1111 1111 1112 arrived.",
            "The 2026-12-12 report tracks 18 items.",
            "The bearer of this ticket can enter.",
            "Bearer instruments remain transferable.",
        ):
            with self.subTest(message=message):
                self.assertEqual(transcript_scrub.scrub(message), message)

    def test_card_next_to_numeric_fields(self):
        for message, expected in (
            ("Card 4111 1111 1111 1111 12/28", "Card [redacted] 12/28"),
            ("Card 4111 1111 1111 1111 12/2028 123", "Card [redacted] 12/2028 123"),
            ("Card 4111 1111 1111 1111 12345", "Card [redacted] 12345"),
            ("Card 4222222222222 12/28", "Card [redacted] 12/28"),
            ("卡号 02 5555-5555-5555-4444 12/28", "卡号 02 [redacted] 12/28"),
            ("Card 6 4111 1111 1111 1111 12/28", "Card 6 [redacted] 12/28"),
            ("650-555-0123 4111 1111 1111 1111 415-555-0132", "650-555-0123 [redacted] 415-555-0132"),
            ("Card 3782-822463-10005 12/28", "Card [redacted] 12/28"),
            ("Card 4000 0000 0000 0000 006 12/28", "Card [redacted] 12/28"),
        ):
            with self.subTest(message=message):
                self.assertEqual(transcript_scrub.scrub(message), expected)


class WriterTest(unittest.TestCase):
    def setUp(self):
        self.tool = support.load_tool("ra-transcript")
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())) / "transcripts"
        self.day = self.base / "2026-12-12.jsonl"

    def run_store(self, value=None, *, verb="append", now=NOW):
        return self.tool.store(verb, BytesIO(json.dumps(value).encode()), base=self.base, gid=os.getegid(), now=now)

    def test_local_day_modes_schema_and_append(self):
        token = "sk-" + "abc123" * 6
        self.run_store(record(user_text=token, attachments={"count": 1, "paths": [f"/uploads/{token}"]}))
        self.run_store(record(reply_text="Second"))
        self.assertEqual(stat.S_IMODE(self.base.stat().st_mode), 0o750)
        self.assertEqual(stat.S_IMODE(self.day.stat().st_mode), 0o640)
        self.assertEqual(self.base.stat().st_gid, os.getegid())
        self.assertEqual(self.day.stat().st_gid, os.getegid())
        first, second = map(json.loads, self.day.read_text().splitlines())
        self.assertEqual(first, record(user_text="[redacted]",
                                       attachments={"count": 1, "paths": ["/uploads/[redacted]"]}))
        self.assertEqual(second["reply_text"], "Second")

    def test_card_scrubbing_keeps_structural_ids(self):
        self.run_store(record(chat_id="-1001234567896", user_text="My card is 4111 1111 1111 1111 12/28",
                              reply_text="I received 4111 1111 1111 1111 12/28"))
        stored = json.loads(self.day.read_text())
        self.assertEqual(stored["chat_id"], "-1001234567896")
        self.assertEqual(stored["user_text"], "My card is [redacted] 12/28")
        self.assertEqual(stored["reply_text"], "I received [redacted] 12/28")

    def test_writer_scrubs_credentials_in_a_delivered_telegram_reply(self):
        client = telegram_api.Telegram("test")
        channel = telegram_notices.TelegramNotices(client)
        token, aws_key = "abc.def_123", "abcD" * 10
        reply = f"Bearer `{token}`\n\n`AWS_SECRET_ACCESS_KEY` = `{aws_key}`"
        with mock.patch.object(client, "call", return_value={"ok": True, "result": {"message_id": 1}}) as send:
            answer = channel.send_answer(owner_notice.Origin(42), reply)
        self.assertEqual(answer.ids, [1])
        self.assertEqual(send.call_args.kwargs["parse_mode"], "HTML")
        delivered = transcript_record.delivered_text(answer.parts, reply)
        for secret in (token, aws_key):
            self.assertIn(f"<code>{secret}</code>", delivered)
        self.run_store(record(reply_text=delivered))
        stored = json.loads(self.day.read_text())["reply_text"]
        self.assertEqual(stored, delivered.replace(token, "[redacted]").replace(aws_key, "[redacted]"))

    def test_writer_scrubs_both_fragments_of_a_token_split_by_telegram(self):
        client = telegram_api.Telegram("test")
        channel = telegram_notices.TelegramNotices(client)
        left, right = "ghp_ABC123", "ZXY987" * 5
        prefix = "中" * (telegram_api.TG_LIMIT - len(left))
        reply = prefix + left + right + " done"
        for html_accepted, complete in ((True, True), (False, True), (True, False)):
            with self.subTest(html_accepted=html_accepted, complete=complete):
                first = {"ok": True, "result": {"message_id": 1}}
                second = {"ok": True, "result": {"message_id": 2}} if complete else None
                refused = {"ok": False, "error_code": 400, "description": "can't parse entities"}
                responses = [first, second] if html_accepted else [refused, first, refused, second]
                with mock.patch.object(client, "call", side_effect=responses) as send:
                    answer = channel.send_answer(owner_notice.Origin(42), reply)
                payloads = [call.kwargs["text"] for call in send.call_args_list
                            if html_accepted or call.kwargs.get("parse_mode") != "HTML"]
                self.assertEqual(payloads, [prefix + left, right + " done"])
                self.assertEqual(len(answer.ids), 2 if complete else 1)
                # The original payloads are still available for editing the last message.
                self.assertEqual(answer.parts[0]["text"], payloads[0])
                with mock.patch.object(transcript_record, "_append",
                                       side_effect=lambda payload, _: self.run_store(json.loads(payload)) or 0):
                    transcript_record.record(channel, 42, "chat", {"trace_id": TRACE_ID}, "Question",
                                             reply_text=transcript_record.delivered_text(answer.parts, reply),
                                             outcome="ok")
                stored = json.loads(self.day.read_text().splitlines()[-1])
                expected = ("ok", prefix + "[redacted] done") if complete else ("delivery_failed", "")
                self.assertEqual((stored["outcome"], stored["reply_text"]), expected)

    def test_writer_preserves_fallback_markup_with_mixed_telegram_delivery(self):
        client = telegram_api.Telegram("test")
        channel = telegram_notices.TelegramNotices(client)
        left, right = "ghp_ABC123", "ZXY987" * 5
        prefix = "中" * (telegram_api.TG_LIMIT - len(left))
        link = "[Bearer `opaque`](https://example.com)"
        reply = prefix + left + right + " done\n\n" + link
        responses = [{"ok": True, "result": {"message_id": 1}},
                     {"ok": False, "error_code": 400, "description": "can't parse entities"},
                     {"ok": True, "result": {"message_id": 2}}]
        with mock.patch.object(client, "call", side_effect=responses) as send:
            answer = channel.send_answer(owner_notice.Origin(42), reply)
        self.assertEqual(answer.ids, [1, 2])
        self.assertEqual(send.call_args_list[0].kwargs["parse_mode"], "HTML")
        self.assertEqual(send.call_args_list[0].kwargs["text"], prefix + left)
        self.assertEqual(send.call_args_list[1].kwargs["parse_mode"], "HTML")
        self.assertNotIn("parse_mode", send.call_args_list[2].kwargs)
        self.assertEqual(send.call_args_list[2].kwargs["text"], right + " done\n\n" + link)
        self.run_store(record(reply_text=transcript_record.delivered_text(answer.parts, reply)))
        stored = json.loads(self.day.read_text())
        self.assertEqual(stored["reply_text"], prefix + "[redacted] done\n\n"
                         "[Bearer `[redacted]`](https://example.com)")

    def test_writer_rejoins_token_split_inside_a_fenced_block(self):
        client = telegram_api.Telegram("test")
        channel = telegram_notices.TelegramNotices(client)
        left, right = "ghp_ABC123", "ZXY987" * 5
        opening, closing = '<pre><code class="language-text">', "</code></pre>"
        prefix = "中" * (telegram_api.TG_LIMIT - len(opening + left + closing))
        reply = f"```text\n{prefix}{left}{right}\n```"
        responses = [{"ok": True, "result": {"message_id": 1}},
                     {"ok": False, "error_code": 400, "description": "can't parse entities"},
                     {"ok": True, "result": {"message_id": 2}}]
        with mock.patch.object(client, "call", side_effect=responses) as send:
            answer = channel.send_answer(owner_notice.Origin(42), reply)
        self.assertEqual(send.call_args_list[0].kwargs["text"], f"{opening}{prefix}{left}{closing}")
        self.assertEqual(send.call_args_list[2].kwargs["text"], f"```text\n{right}\n```")
        delivered = transcript_record.delivered_text(answer.parts, reply)
        self.assertIn(left + right, delivered)
        self.run_store(record(reply_text=delivered))
        stored = json.loads(self.day.read_text())
        self.assertIn(prefix + "[redacted]", stored["reply_text"])
        self.assertNotIn(right, stored["reply_text"])

    def test_prune_boundary_and_once_per_day(self):
        self.run_store(record())
        dates = [NOW.date() - timedelta(days=i) for i in (90, 91, 92)]
        boundary, expired, older = [self.base / f"{day}.jsonl" for day in dates]
        unrelated = self.base / "notes.jsonl"
        incorrect = self.base / "2026-02-30.jsonl"
        for path in (boundary, expired, unrelated, incorrect):
            path.touch()
        self.run_store(record())
        self.assertTrue(expired.exists(), "automatic pruning already ran on this day")
        self.assertEqual(self.run_store(verb="prune"), 1)
        self.assertTrue(boundary.exists())
        self.assertFalse(expired.exists())
        older.touch()
        self.assertEqual(self.run_store(record(), now=NOW + timedelta(days=1)), 2)
        self.assertFalse(older.exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(incorrect.exists())

    def test_caps_written_bytes_after_scrubbing_and_rejects_oversized_input(self):
        secret = "ghp_" + "z" * 36
        self.run_store(record(user_text=(secret + "\n来") * 18000, reply_text="🍎" * 50000))
        self.assertLessEqual(self.day.stat().st_size, transcript_format.RECORD_BYTES)
        stored = json.loads(self.day.read_bytes())
        self.assertTrue(stored["user_text"].endswith("[truncated]"))
        self.assertTrue(stored["reply_text"].endswith("[truncated]"))
        self.assertNotIn(secret, stored["user_text"])
        with self.assertRaises(files.FileTooLarge):
            self.run_store(record(user_text="a" * transcript_format.INPUT_BYTES))
        self.assertEqual(len(self.day.read_bytes().splitlines()), 1)

    def test_bridge_caps_oversized_turn_after_scrubbing_complete_text(self):
        channel = telegram_notices.TelegramNotices(telegram_api.Telegram("test"))
        # Put an AWS secret near the text budget and use a PEM block to exceed the pipe limit.
        marker = "AWS_SECRET_ACCESS_KEY = "
        prefix = "a" * (transcript_format.RECORD_BYTES // 2 - 300)
        aws_key = "abcd" * 10
        pem = "-----BEGIN PRIVATE KEY-----\n" + "s" * transcript_format.INPUT_BYTES + "\n-----END PRIVATE KEY-----"
        user_text = f"{prefix}\n{marker}{aws_key}\n{pem}\n" + "中" * 50000
        reply = "🍎" * 50000
        self.assertGreater(len(transcript_format.encode(record(user_text=user_text, reply_text=reply))),
                           transcript_format.INPUT_BYTES)

        def append(payload, trace_id):
            self.assertLess(len(payload), transcript_format.RECORD_BYTES)
            self.assertEqual(trace_id, TRACE_ID)
            self.tool.store("append", BytesIO(payload), base=self.base, gid=os.getegid(), now=NOW)
            return 0

        with mock.patch.object(transcript_record, "_append", side_effect=append):
            transcript_record.record(channel, 42, "chat", {"trace_id": TRACE_ID}, user_text, reply_text=reply,
                                     outcome="ok")
        self.assertLessEqual(self.day.stat().st_size, transcript_format.RECORD_BYTES)
        stored = json.loads(self.day.read_bytes())
        self.assertEqual(stored["outcome"], "ok")
        self.assertTrue(stored["user_text"].startswith(f"{prefix}\n{marker}[redacted]\n[redacted]\n"))
        self.assertTrue(stored["user_text"].endswith("[truncated]"))
        self.assertTrue(stored["reply_text"].endswith("[truncated]"))

    def test_rejects_bad_schema_and_symlink_day(self):
        for invalid in (record(v=True), record(kind="dev"), record(ts="bad"), record(ts=NOW.isoformat()),
                        record(ts="2026-02-30T02:00:00Z"), record(trace_id="raw text"),
                        record(outcome="error"), record(tool_calls=[]),
                        record(attachments={"count": 1, "paths": ["relative.txt"]})):
            with self.assertRaises(ValueError):
                self.run_store(invalid)
        self.assertFalse(self.base.exists())
        self.base.mkdir()
        target = self.base.parent / "target"
        target.write_text("Keep this.")
        self.day.symlink_to(target)
        with self.assertRaises(OSError):
            self.run_store(record())
        self.assertEqual(target.read_text(), "Keep this.")

    def test_cli_uses_local_clock_and_traces_metadata_only(self):
        clock = mock.Mock(wraps=datetime)
        clock.now.return_value = NOW
        self.enterContext(mock.patch.object(self.tool, "datetime", clock))
        self.enterContext(mock.patch.object(self.tool, "STORE", self.base))
        self.enterContext(mock.patch.object(self.tool.files, "is_root", return_value=True))
        self.enterContext(mock.patch.object(self.tool.files, "check_private"))
        self.enterContext(mock.patch.object(self.tool.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=os.getegid())))
        self.enterContext(mock.patch.object(self.tool.owner_tz, "zone", return_value=NOW.tzinfo))
        trace = self.enterContext(mock.patch.object(self.tool, "trace_write"))
        activity = self.enterContext(mock.patch.object(self.tool.activity, "record"))

        value = record(user_text="Private question", ts="2026-12-13T01:59:59Z")
        stream = SimpleNamespace(buffer=BytesIO(json.dumps(value).encode()))
        with mock.patch.object(self.tool.sys, "stdin", stream):
            self.assertEqual(self.tool.main(["append"]), 0)
        self.assertEqual(json.loads(self.day.read_text())["ts"], value["ts"])
        written = len(self.day.read_bytes())
        self.assertEqual(self.tool.main(["prune"]), 0)
        self.assertEqual(trace.call_args_list, [
            mock.call("ra-transcript", action="transcript.append",
                      meta={"days_removed": 0, "bytes": written, "scrubbed": 0}),
            mock.call("ra-transcript", action="transcript.prune", meta={"days_removed": 0})])
        activity.assert_called_once_with("chat", "transcript_prune", "done", actor="system",
                                         details={"days_removed": 0}, tool="ra-transcript")

    def test_append_meta_counts_written_bytes_and_every_redaction(self):
        token = "sk-" + "abc123" * 6
        stats = {}
        self.tool.store("append", BytesIO(json.dumps(record(
            conv_id=token, user_text=f"{token} and ghp_{'a' * 30}", reply_text="Card 4111 1111 1111 1111 12/28",
            attachments={"count": 1, "paths": [f"/uploads/{token}"]})).encode()),
            base=self.base, gid=os.getegid(), now=NOW, stats=stats)
        self.assertEqual(stats, {"bytes": len(self.day.read_bytes()), "scrubbed": 5})
        self.assertNotIn(token, self.day.read_text())
        clean = {}
        self.tool.store("append", BytesIO(json.dumps(record()).encode()), base=self.base, gid=os.getegid(), now=NOW,
                        stats=clean)
        self.assertEqual(clean["scrubbed"], 0)
        self.assertEqual(sum(map(len, self.day.read_bytes().splitlines(keepends=True))),
                         stats["bytes"] + clean["bytes"])

    def test_scrub_counted_counts_redactions_not_digit_runs(self):
        self.assertEqual(transcript_scrub.scrub_counted("Order 123456 on 2026-12-12"), ("Order 123456 on 2026-12-12", 0))
        self.assertEqual(transcript_scrub.scrub_counted("4111 1111 1111 1111 and 5555555555554444"),
                         ("[redacted] and [redacted]", 2))
        self.assertEqual(transcript_scrub.scrub_counted("4111111111111111", cards=False), ("4111111111111111", 0))
        text = "Bearer `abcdefghijklmnop1234` AKIAABCDEFGHIJKLMNOP"
        self.assertEqual(transcript_scrub.scrub_counted(text), (transcript_scrub.scrub(text), 2))

    def test_cli_refuses_invalid_input_and_reports_store_failure(self):
        self.enterContext(mock.patch.object(self.tool, "STORE", self.base))
        self.enterContext(mock.patch.object(self.tool.files, "is_root", return_value=True))
        self.enterContext(mock.patch.object(self.tool.files, "check_private"))
        self.enterContext(mock.patch.object(self.tool.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=os.getegid())))
        self.enterContext(mock.patch.object(self.tool.owner_tz, "zone", return_value=NOW.tzinfo))
        trace = self.enterContext(mock.patch.object(self.tool, "trace_write"))
        self.enterContext(mock.patch.object(self.tool.sys, "stderr"))
        self.enterContext(mock.patch.object(self.tool.sys, "stdin", SimpleNamespace(buffer=BytesIO(b"invalid"))))

        self.assertEqual(self.tool.main(["append"]), 3)
        with mock.patch.object(self.tool, "store", side_effect=OSError):
            self.assertEqual(self.tool.main(["append"]), 1)
        self.assertEqual(trace.call_args_list, [
            mock.call("ra-transcript", 3, action="transcript.append", reason="invalid_record"),
            mock.call("ra-transcript", 1, action="transcript.append", reason="store_failed"),
        ])

    def test_writer_waits_for_flock_and_concurrent_appends_are_complete(self):
        entered = threading.Event()
        real_lock = self.tool.fcntl.flock

        def observed_lock(fd, operation):
            entered.set()
            return real_lock(fd, operation)

        with ThreadPoolExecutor(max_workers=4) as executor:
            with self.tool.locked_store(self.base, os.getegid()):
                with mock.patch.object(self.tool.fcntl, "flock", side_effect=observed_lock):
                    blocked = executor.submit(self.run_store, record(user_text="blocked"))
                    self.assertTrue(entered.wait(2))
                    with self.assertRaises(TimeoutError):
                        blocked.result(timeout=0.1)
            blocked.result(timeout=2)
            prompts = [f"{index} " + "A" * 90000 for index in range(12)]
            list(executor.map(self.run_store, [record(user_text=p) for p in prompts]))
        lines = self.day.read_text().splitlines()
        self.assertCountEqual([json.loads(line)["user_text"] for line in lines], ["blocked", *prompts])


class BridgeTest(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.provider_result = ("session", "The final answer", None), "ok", None, '{"tool_output":"private"}'
        self.enterContext(turn_replay.offline(home, lambda *a, **kw: self.provider_result, self.no_network))
        self.channel = RoomChannel({"attachment": b"file contents"})
        self.state = {}
        self.records = []
        self.enterContext(mock.patch.object(transcript_record, "_append", side_effect=self.append))

    def no_network(self, *_args, **_kwargs):
        raise AssertionError("No network in a transcript test")

    def append(self, payload, trace_id):
        parsed = json.loads(payload)
        self.assertEqual(trace_id, parsed["trace_id"])
        self.records.append((parsed, self.channel.log.copy()))
        return 0

    def run_turn(self, text, **extra):
        turn_core.handle(self.channel, {"owner"}, self.state,
                         dict(chat_id="room/general", user_id="owner", message_id="msg-owner",
                              trace_id=TRACE_ID, text=text, **extra))

    def test_chat_records_owner_text_and_delivered_answer_after_send(self):
        self.run_turn("What does this say?", file={"kind": "photo", "mime": "image/jpeg", "file_id": "attachment"})
        (value, deliveries), = self.records
        self.assertEqual(value["user_text"], "What does this say?")
        self.assertEqual(value["platform"], "rooms")
        self.assertEqual(value["chat_kind"], "unknown")
        self.assertEqual(value["kind"], "chat")
        self.assertEqual(value["outcome"], "ok")
        self.assertEqual(value["agent"], "claude")
        self.assertEqual(value["conv_id"], self.state["room/general"]["conv_id"])
        self.assertEqual(deliveries[-1]["kind"], "answer")
        self.assertEqual(value["reply_text"], deliveries[-1]["text"])
        self.assertEqual(value["attachments"]["count"], 1)
        self.assertEqual(Path(value["attachments"]["paths"][0]).read_bytes(), b"file contents")
        self.assertNotIn("tool_output", json.dumps(value))

    def test_chat_records_when_no_attachments_could_be_saved(self):
        attachments = [{"kind": "photo", "file_id": "attachment", "size": self.channel.download_limit + 1},
                       {"kind": "photo", "file_id": "missing"}]
        with (mock.patch.object(turn_core, "_run_agent", side_effect=AssertionError("provider should not run")),
              mock.patch.object(transcript_record.tracing, "write_action", wraps=transcript_record.tracing.write_action) as trace):
            self.run_turn("  Keep my original caption  ", files=attachments)
        (value, deliveries), = self.records
        self.assertEqual([item["kind"] for item in deliveries], ["text", "text"])
        self.assertTrue(all("File not saved" in item["text"] for item in deliveries))
        self.assertEqual(value["kind"], "chat")
        self.assertEqual(value["user_text"], "  Keep my original caption  ")
        self.assertEqual(value["conv_id"], self.state["room/general"]["conv_id"])
        self.assertEqual(value["agent"], "claude")
        self.assertEqual(value["profile_id"], "claude-main")
        self.assertEqual((value["outcome"], value["reply_text"]), ("error", ""))
        self.assertEqual(value["attachments"], {"count": 2, "paths": []})
        trace.assert_any_call("bridge", "bridge.transcript", "ok", None, TRACE_ID)

    def test_chat_records_incoming_count_when_only_one_attachment_saves(self):
        self.run_turn("Check these photos", files=[{"kind": "photo", "file_id": "attachment"},
                                                   {"kind": "photo", "file_id": "missing"}])
        (value, _), = self.records
        self.assertEqual(value["outcome"], "ok")
        self.assertEqual(value["attachments"]["count"], 2)
        (path,) = value["attachments"]["paths"]
        self.assertEqual(Path(path).read_bytes(), b"file contents")

    def test_unattended_followup_records_delivered_destination_and_parked_conversation(self):
        # The fake records the exact body it sent and simulates delivery to a migrated room.
        send = self.channel.send_text

        def deliver(_destination, text, **kwargs):
            dest = owner_notice.Destination("test", "rooms", "room/moved")
            sent = send(owner_notice.Origin(dest), text, **kwargs)
            return owner_notice.Delivery(sent.ids, dest, parts=({"text": text},))

        self.channel.send_text = deliver
        self.run_turn("Check the result", task={"id": "followup1", "kind": "followup", "summary": "Result"})
        (value, deliveries), = self.records
        self.assertEqual(value["kind"], "followup")
        self.assertEqual(value["user_text"], "Check the result")
        self.assertEqual(value["chat_id"], "room/moved")
        self.assertEqual(value["reply_text"], deliveries[-1]["text"])
        self.assertIn("The final answer", value["reply_text"])
        self.assertEqual(value["attachments"], {"count": 0, "paths": []})
        self.assertIn(value["conv_id"], self.state["room/moved"]["convs"])
        self.assertTrue(value["profile_id"])

    def test_failed_reply_and_no_update_have_no_reply_text(self):
        self.provider_result = (None, "raw failure", None), "error", "provider_error", ""
        self.run_turn("Chat prompt")
        self.provider_result = ("session", "NO_UPDATE", None), "ok", None, ""
        self.run_turn("Task prompt", task={"id": "task1", "summary": "Quiet result"})
        self.assertEqual([(r["kind"], r["outcome"], r["reply_text"]) for r, _ in self.records],
                         [("chat", "error", ""), ("task", "no_update", "")])

    def test_automatic_fallback_records_only_the_terminal_reply(self):
        unavailable = (None, "Unavailable", {"unavailable": "offline", "safe_retry": "provider_preflight"})
        with mock.patch.object(turn_core, "_run_agent",
                               side_effect=[(unavailable, "error", "unavailable", ""), self.provider_result]) as run:
            self.run_turn("Question for the bridge")
        self.assertEqual(run.call_count, 2)
        (value, deliveries), = self.records
        self.assertEqual(value["agent"], "codex")
        self.assertEqual(value["profile_id"], "codex-main")
        self.assertEqual(value["user_text"], "Question for the bridge")
        self.assertEqual(value["reply_text"], deliveries[-1]["text"])

    def test_automatic_fallback_keeps_incoming_count_and_saved_paths(self):
        unavailable = (None, "Unavailable", {"unavailable": "offline", "safe_retry": "provider_preflight"})
        with mock.patch.object(turn_core, "_run_agent",
                               side_effect=[(unavailable, "error", "unavailable", ""), self.provider_result]) as run:
            self.run_turn("Check these photos", files=[{"kind": "photo", "file_id": "attachment"},
                                                       {"kind": "photo", "file_id": "missing"}])
        self.assertEqual(run.call_count, 2)
        (value, _), = self.records
        self.assertEqual(value["agent"], "codex")
        self.assertEqual(value["attachments"]["count"], 2)
        (path,) = value["attachments"]["paths"]
        self.assertEqual(Path(path).read_bytes(), b"file contents")

    def test_undelivered_reply_is_empty(self):
        with mock.patch.object(self.channel, "send_answer", return_value=turn_channel.Answer()):
            self.run_turn("Question for the bridge")
        (value, _), = self.records
        self.assertEqual((value["outcome"], value["reply_text"]), ("delivery_failed", ""))

    def test_helper_timeouts_leave_reply_indexed_and_trace_metadata_only(self):
        with mock.patch.object(transcript_record, "_append",
                               side_effect=subprocess.TimeoutExpired("ra-transcript", transcript_record.TIMEOUT)), \
                mock.patch.object(transcript_record.tracing, "write_action", wraps=transcript_record.tracing.write_action) as trace:
            self.run_turn("Owner text")
        chat = self.state["room/general"]
        self.assertIn(self.channel.log[0]["id"], chat["msgs"])
        trace.assert_any_call("bridge", "bridge.transcript", "error", "timeout", TRACE_ID)
