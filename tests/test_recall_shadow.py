"""Synthetic first-turn measurements. All stores, providers and channels are offline."""

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import support
import turn_replay
from test_turn_channel import RoomChannel
from chat import board_share, chat_handoff, conversations, recall_shadow as shadow, turn_core
from ra_common import transcript_format

BEFORE = int(datetime(2026, 1, 8, 12, tzinfo=timezone.utc).timestamp())
TRACE = "t_aabbccdd"
ROOM = "room/general"


def record(n, age=1, **fields):
    at = datetime.fromtimestamp(BEFORE - age * 3600, timezone.utc)
    return {"v": 1, "ts": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "trace_id": f"t_{n:08x}",
            "platform": "rooms", "chat_id": "other-room", "conv_id": f"source-{n}",
            "kind": "chat", "outcome": "ok", "user_text": "Garden", "reply_text": "Seeds", **fields}


class ShadowTest(unittest.TestCase):
    def setUp(self):
        self.store = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(chat_handoff, "STORE", self.store))
        self.enterContext(patch.dict(board_share.ADAPTERS, rooms=lambda key: key in (ROOM, "other-room")))
        self.path = self.store / "2026-01-08.jsonl"

    def write(self, *records):
        self.path.write_bytes(b"".join(transcript_format.encode(r) + b"\n" for r in records))

    def docs(self):
        return shadow.earlier(self.store, BEFORE, "current", TRACE)

    def test_bilingual_recency_and_distinct_positive_matches(self):
        self.assertEqual(list(shadow.terms("花园里，种 A7b!")), ["花园", "园里", "a7b"])
        recent = record(5, 0.1, user_text="A7B 花园")
        self.write(record(1, 2, reply_text="花园里"), record(2, 3, user_text="a7b"),
                   record(3, 4, user_text="garden"), recent, recent, record(2, 3, user_text="a7b"))
        hits = shadow.rank("花园里 A7B", self.docs(), BEFORE)
        self.assertEqual([c.source for c in hits], ["recent", "bm25", "bm25"])
        self.assertEqual([c.record["conv_id"] for c in hits], ["source-5", "source-1", "source-2"])
        self.assertTrue(all(c.score > 0 for c in hits))

    def test_exact_scores_decay_ties_and_cap(self):
        self.write(record(4, 48), record(2, 24), record(3, 24), record(1, 1, user_text="Sun"))
        docs = self.docs()
        hits = shadow.rank("garden", docs, BEFORE)
        self.assertEqual([c.record["conv_id"] for c in hits], ["source-1", "source-3", "source-2"])
        self.assertEqual(hits[0].score, 0)
        self.assertAlmostEqual(hits[1].score, math.log(5 / 3.5) / 2)
        self.assertAlmostEqual(shadow.rank("garden", docs, BEFORE, half_life=72)[1].score,
                               math.log(5 / 3.5) * 2 ** (-1 / 3))
        self.assertEqual(hits, shadow.rank("garden", self.docs(), BEFORE))

    def test_term_frequency_and_length_normalization(self):
        self.write(record(1, 1, user_text="Sun"), record(2, 24, user_text="garden garden green"))
        _, hit = shadow.rank("Garden", self.docs(), BEFORE)
        expected = math.log(2) * 2 * 2.2 / (2 + 1.2 * (0.25 + 0.75 * 4 / 3)) / 2
        self.assertAlmostEqual(hit.score, expected)

    def test_earlier_successful_shared_chat_only(self):
        self.write(record(1, age=0), record(2, age=-1), record(3, age=169),
                   record(4, conv_id="current"), record(5, trace_id=TRACE), record(6, platform="unknown"),
                   record(7, chat_id="denied"), record(8, kind="task"), record(9, outcome="delivery_failed"),
                   record(10, user_text=" "), record(11, reply_text=""), record(12, platform=""),
                   record(13, conv_id=None), record(14, ts="bad"), record(15, age=168, chat_id=ROOM),
                   record(16, age=2))
        with self.path.open("ab") as f:
            f.write(b"bad\n\xff\n" + transcript_format.encode(record(17)))  # unfinished append
        self.assertEqual([d["conv_id"] for d in self.docs()], ["source-16", "source-15"])

    def test_tail_limits_skip_partial_records_and_bound_many_lines(self):
        self.write(*(record(n) for n in range(12)))
        with patch.object(shadow, "MAX_BYTES", len(transcript_format.encode(record(11))) + 20):
            self.assertEqual([d["conv_id"] for d in self.docs()], ["source-11"])
        with patch.object(shadow, "MAX_LINES", 4), patch.object(shadow, "MAX_DOCS", 2):
            self.assertEqual(len(list(shadow.lines(self.store, BEFORE, math.inf))), 4)
            self.assertEqual(len(self.docs()), 2)

    def test_outcomes_and_metadata_only(self):
        def measure(query="PrivateQuery"):
            with patch.object(shadow.tracing, "append") as append:
                shadow.measure(query, "rooms", ROOM, "current", TRACE, BEFORE)
            (where, event) = append.call_args.args
            self.assertEqual((where, event["trace_id"], event["action"]), ("turns", TRACE, "bridge.recall_shadow"))
            self.assertEqual(set(event["meta"]) - {"documents"},
                             {"count", "candidates", "elapsed_ms", "estimated_chars", "before"})
            for secret in ("PrivateQuery", "Garden", "Seeds", "other-room", "source-", "t_00000001", "private-error"):
                self.assertNotIn(secret.lower(), json.dumps(event).lower())
            return event["reason"], event["meta"]

        self.assertEqual(measure()[0], "empty")
        self.write(record(1), record(2, 2))
        reason, meta = measure()
        self.assertEqual((reason, meta["count"]), ("no_match", 1))
        self.assertEqual(meta["candidates"], [dict(source="recent", age_hours=1, score=0)])
        reason, meta = measure("garden")
        self.assertEqual((reason, meta["count"], meta["estimated_chars"]), ("matched", 2, 22))
        self.assertGreater(meta["candidates"][1]["score"], 0)
        self.write(record(1))
        self.assertEqual(measure("garden")[0], "recent_only")
        for query in ("", "a" * (shadow.MAX_CHARS + 1), None):
            self.assertEqual(measure(query)[0], "invalid_query")
        with patch.object(shadow, "BUDGET", 0):
            self.assertEqual(measure()[0], "budget")
        with patch.object(chat_handoff, "STORE", self.store / "private-error"):
            self.assertEqual(measure()[0], "store_unreadable")
        with patch.object(shadow, "rank", side_effect=RuntimeError("private-error")):
            self.assertEqual(measure()[0], "failed")

    def test_unshared_destination_never_reads_store(self):
        with patch.object(shadow, "earlier") as read:
            shadow.measure("Hello", "rooms", "denied", "current", TRACE, BEFORE)
            shadow.measure("Hello", "unknown", ROOM, "current", TRACE, BEFORE)
            read.assert_not_called()

    def run_turn(self, state, **extra):
        msg = dict(chat_id=ROOM, user_id="owner", message_id="note", text="Garden", date=BEFORE, trace_id=TRACE)
        channel = RoomChannel()
        turn_core.handle(channel, {"owner"}, state, msg | extra, turn_core.Turn(ROOM, sent=(BEFORE + 10) * 1000))
        return channel.log

    def offline(self):
        provider = Mock(return_value=(("", "Answer", None), "ok", None, ""))
        self.enterContext(turn_replay.offline(self.store, provider, None))
        return provider

    def test_queue_and_new_skip_aborted_turn_and_use_queue_time_without_message_date(self):
        with patch.object(shadow, "measure") as measure:
            turn_replay.replay("turn stopped by /new", support.notice_sender)
        measure.assert_called_once()
        self.assertEqual(measure.call_args.args[0], "something else")
        self.assertEqual(shadow.first_turn({"conv_id": "fresh"}, {}, None, BEFORE * 1000 + 999), BEFORE)

    def test_fresh_chat_uses_raw_message_once_and_does_not_change_delivery(self):
        provider = self.offline()
        self.write(record(1), record(2, 2, user_text="enriched"))
        with (patch.object(turn_core.board_context, "for_turn", side_effect=lambda text, *_: "enriched " + text),
              patch.object(shadow, "rank", wraps=shadow.rank) as rank,
              patch.object(shadow.tracing, "write_action", wraps=shadow.tracing.write_action) as trace):
            state = {ROOM: {"session": ""}}
            log = self.run_turn(state, here=True)  # /new with text
            self.assertFalse(state[ROOM]["session"])
            self.run_turn(state)
            rank.assert_called_once()
            self.assertEqual(rank.call_args.args[0::2], ("Garden", BEFORE))
            actions = [c for c in trace.call_args_list if c.args[1] == "bridge.recall_shadow"]
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0].args[2:], ("ok", "recent_only", TRACE))
            self.assertEqual(provider.call_args_list[0].args[2], "enriched Garden")
            with patch.object(shadow, "measure"):
                self.assertEqual(self.run_turn({}, here=True), log)
            self.assertEqual(provider.call_args.args[2], provider.call_args_list[0].args[2])

    def test_empty_session_is_insufficient_and_reruns_and_tasks_skip(self):
        self.offline()
        with patch.object(shadow, "measure") as measure:
            for saved in (dict(session="resume"), dict(history=[{"role": "user", "text": "prior"}]),
                          dict(stalled={"text": "retry"}), dict(handoff={"from": ["old"]}),
                          dict(handoff={"from": ["old"], "pending": True})):
                self.run_turn({ROOM: dict({"session": "", "conv_id": "current"}, **saved)})
            chat = {"conv_id": "current"}
            conversations.carry(chat, {"message_id": "past", "text": "earlier"})
            self.run_turn({ROOM: chat})
            self.run_turn({}, command="stay", rerun={"prompt": "again", "message": "again"})
            self.run_turn({}, task={"id": "followup1", "kind": "followup", "summary": "Result"})
            measure.assert_not_called()

    def test_fallback_measures_once_and_failures_do_not_break_the_reply(self):
        provider = self.offline()
        limited = (None, "limit", {"resets": "9pm", "safe_retry": "quota"})
        provider.side_effect = [(limited, "error", "usage_limit", ""), provider.return_value]
        with (patch.object(shadow, "earlier", side_effect=OSError("private-error")) as read,
              patch.object(shadow.tracing, "write_action", wraps=shadow.tracing.write_action) as trace):
            log = self.run_turn({})
            self.assertEqual(provider.call_count, 2)
            read.assert_called_once()
            self.assertEqual(log[-1]["kind"], "answer")
            self.assertIn("Answer", log[-1]["text"])
            action, = [c for c in trace.call_args_list if c.args[1] == "bridge.recall_shadow"]
            self.assertEqual(action.args[2:], ("error", "store_unreadable", TRACE))
        with patch.object(shadow.tracing, "write_action", side_effect=OSError):
            shadow.measure("Question", "rooms", ROOM, "current", TRACE, BEFORE)
