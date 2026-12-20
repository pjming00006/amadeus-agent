"""An owner chat reply as final answer + process (chat_reply.structured / Reply): the duplicated-final regression
(2026-12-16: the CLI's result text had U+FFFD where the assistant text had a CJK character), each dedupe rule, the
process cap, the Telegram expandable block (telegram_format.process_block, Telegram.send lead), the joined text for
channels without a collapsible block (turn_core.answer_of), the transcript text and the bridge.reply counts."""

import json
import shutil
import tempfile
import unittest
from unittest import mock

import support  # noqa: F401  (host/lib on sys.path)
from chat import chat_reply, reply_prefix, telegram_api, transcript_record, turn_channel
from chat import telegram_format as tf
from chat.telegram_notices import TelegramNotices
from chat.owner_notice import Origin
from test_chat_fallback import jsonl, provider_call

HAVE_SHELL = bool(shutil.which("bash") and shutil.which("jq"))
REMINDER = ("<system-reminder>The user hasn't heard from you in a while — say in a few words what you're doing,"
            " then continue.</system-reminder>")
FINAL = ("好，先聊设计。确认一下：agent 直接读，不需要审批，我已经记下了。\n\n**现状**\n"
         "→ 记录这部分已经在跑了。每个回合都写进 `/srv/agent/transcripts/`。")
BROKEN = FINAL.replace("记录", "���录", 1)  # one 3-byte character cut by the CLI


def stream(result_text):
    """A Claude stream-json turn as the 2026-12-16 ones: a tool call, the mid-turn reminder (a user-role message),
    then the final text and the result event."""
    return jsonl(
        {"type": "system", "subtype": "init", "session_id": "s1"},
        {"type": "assistant", "parent_tool_use_id": None,
         "message": {"model": "claude-opus-5-5", "content": [{"type": "thinking", "thinking": ""},
                                                            {"type": "tool_use", "name": "Bash", "input": {}}]}},
        {"type": "user", "parent_tool_use_id": None,
         "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}},
        {"type": "user", "parent_tool_use_id": None,
         "message": {"role": "user", "content": [{"type": "text", "text": REMINDER}]}},
        {"type": "assistant", "parent_tool_use_id": None,
         "message": {"model": "claude-opus-5-5", "role": "assistant", "id": "m2",
                     "content": [{"type": "text", "text": FINAL}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": result_text, "session_id": "s1",
         "num_turns": 3, "usage": {"input_tokens": 1, "output_tokens": 1}})


class DuplicateFinalTest(unittest.TestCase):
    def test_a_result_with_replacement_characters_is_the_last_text(self):
        reply = chat_reply.structured(BROKEN, [FINAL])
        self.assertEqual(str(reply), FINAL)
        self.assertEqual((reply.final, reply.process), (FINAL, ()))
        self.assertEqual(reply.stats["final_repaired"], 1)

    def test_an_unrelated_broken_result_is_not_replaced(self):
        reply = chat_reply.structured("Something � else.", [FINAL])
        self.assertEqual(reply.final, "Something � else.")
        self.assertNotIn("final_repaired", reply.stats)

    @unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
    def test_claude_stream_with_a_mid_turn_reminder_delivers_the_final_once(self):
        traces = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, traces, True)
        env = {"RA_ORDERED_ROUTE": "1", "RA_UNATTENDED_ROUTE": "", "RA_REPLY_TEXTS": "1", "RA_TRACES": traces}
        out = provider_call("claude", "claude_chat_json", stream(BROKEN), env)
        self.assertEqual(out["texts"], [FINAL], "the reminder is the owner's side, not a text")
        self.assertEqual(out["text"], BROKEN)
        _, reply, limit = chat_reply.parse_reply("claude", 0, json.dumps(out), "")
        self.assertIsNone(limit)
        self.assertEqual(str(reply), FINAL)
        self.assertEqual(reply.count("好，先聊设计"), 1)


class DedupeTest(unittest.TestCase):
    def kept(self, final, texts):
        reply = chat_reply.structured(final, texts)
        return list(reply.process), reply.stats

    def test_equal_after_markup_width_and_invisible_characters(self):
        final = "**结论**：可以，用 `recall` 查。"
        for draft in ("结论:可以,用 recall 查.", "<b>结论</b>：可以，用 recall 查。", "结论：​可以，用 recall 查。",
                      "  结论：可以，\n用 recall 查。  "):
            process, stats = self.kept(final, [draft, final])
            self.assertEqual(process, [], draft)
            self.assertEqual(stats["process_dropped_equal"], 1, draft)

    def test_a_draft_contained_in_the_final_is_dropped(self):
        final = "Here is the plan.\n\n- **Step 1:** read the logs\n- Step 2: fix the parser\n\nShall I start?"
        process, stats = self.kept(final, ["Step 1: read the logs", "I'll look at the logs first.", final])
        self.assertEqual(process, ["I'll look at the logs first."])
        self.assertEqual((stats["process_dropped_contained"], stats["process_kept"]), (1, 1))
        self.assertEqual(stats["process_chars"], len("I'll look at the logs first."))

    def test_similarity_edge(self):
        final = "abcdefghij" * 10  # 100 characters
        close = final[:95] + "XXXXX"  # ratio 0.95: a draft of the final
        far = final[:85] + "Y" * 15  # ratio 0.85: kept
        self.assertGreaterEqual(chat_reply.difflib.SequenceMatcher(None, close, final).ratio(), 0.9)
        process, stats = self.kept(final, [close, far, final])
        self.assertEqual(process, [far])
        self.assertEqual(stats["process_dropped_similar"], 1)
        edge = final[:90] + "Z" * 10  # exactly 0.9 counts as similar
        self.assertEqual(chat_reply.drop_rule(edge, final), "similar")

    def test_consecutive_repeats_collapse_to_one(self):
        process, stats = self.kept("Done.", ["Looking.", "Looking.", "Still looking.", "Done."])
        self.assertEqual(process, ["Looking.", "Still looking."])
        self.assertEqual(stats["process_dropped_repeat"], 1)

    def test_the_final_always_stays_and_comes_last(self):
        reply = chat_reply.structured("Final answer.", ["Checking the logs.", "Final answer."])
        self.assertEqual((reply.final, reply.process), ("Final answer.", ("Checking the logs.",)))
        self.assertEqual(str(reply), "Checking the logs.\n\nFinal answer.")

    def test_no_texts_is_the_final_alone(self):
        self.assertEqual(type(chat_reply.structured("Final.", [])), str)


class CapTest(unittest.TestCase):
    def test_short_process_is_whole(self):
        self.assertEqual(chat_reply.capped_process(["a", "b"]), ("a\n\nb", False))

    def test_long_process_keeps_the_newest_part_from_a_line_start(self):
        texts = [f"line {i:03d} " + "x" * 40 for i in range(60)]
        body, cut = chat_reply.capped_process(texts)
        self.assertTrue(cut)
        self.assertLessEqual(len(body), chat_reply.PROCESS_CAP)
        self.assertTrue(body.endswith(texts[-1]))
        self.assertTrue(body.startswith("line "), body[:20])

    def test_a_cut_inside_a_fenced_block_starts_after_its_closing_fence(self):
        code = "```\n" + "\n".join(f"code {i:03d} " + "y" * 40 for i in range(60)) + "\n```"
        body, cut = chat_reply.capped_process([code, "After the block."])
        self.assertTrue(cut)
        self.assertEqual(body, "After the block.")
        paired = ["intro " + "x" * 2000, "```\nprint(1)\n```", "done"]
        body, cut = chat_reply.capped_process(paired)
        self.assertTrue(cut)
        self.assertTrue(body.endswith("```\nprint(1)\n```\n\ndone"), body[-40:])
        self.assertEqual(body.count("```"), 2)


class FakeClient(telegram_api.Telegram):
    def __init__(self):
        super().__init__("TOKEN")
        self.calls = []

    def call(self, method, **params):
        self.calls.append(params)
        return {"ok": True, "result": {"message_id": 100 + len(self.calls)}}


class TelegramBlockTest(unittest.TestCase):
    def send(self, final, process=None, buttons=None):
        client = FakeClient()
        answer = TelegramNotices(client).send_answer(Origin(1), final, reply_to=7, buttons=buttons, process=process)
        return client.calls, answer

    def test_block_html(self):
        part = tf.process_block("Checking **logs**\n> quoted\n```\na < b\n```", False)
        self.assertEqual(part.html, "<b>Earlier messages</b>\n<blockquote expandable>Checking <b>logs</b>\nquoted\n"
                                    "a &lt; b</blockquote>")
        self.assertTrue(tf.balanced(part.html))
        cut = tf.process_block("newest", True)
        self.assertIn("<blockquote expandable><i>… older part cut</i>\nnewest</blockquote>", cut.html)

    def test_short_answer_is_one_message_block_first(self):
        process = turn_channel.Process(("Checking the logs.",), "Checking the logs.\n\n**Done.**")
        calls, answer = self.send("**Done.**", process, buttons=[("A", "a")])
        (call,) = calls
        self.assertEqual(call["text"], "<b>Earlier messages</b>\n<blockquote expandable>Checking the logs."
                                       "</blockquote>\n\n<b>Done.</b>")
        self.assertEqual(call["parse_mode"], "HTML")
        self.assertEqual(call["reply_parameters"]["message_id"], 7)
        self.assertIn("reply_markup", call)
        self.assertFalse(answer.process_truncated)

    def test_long_final_splits_as_before_with_buttons_on_the_last_part(self):
        final = "\n\n".join(f"para {i} " + "y" * 900 for i in range(10))
        before, _ = self.send(final, buttons=[("A", "a")])
        process = turn_channel.Process(("z" * 3000,), "unused")
        calls, answer = self.send(final, process, buttons=[("A", "a")])
        self.assertTrue(answer.process_truncated)
        self.assertEqual(len(calls), len(before) + 1, "the capped block didn't fit with the first part")
        self.assertIn("<blockquote expandable>", calls[0]["text"])
        self.assertEqual([c["text"] for c in calls[1:]], [c["text"] for c in before])
        self.assertEqual([("reply_markup" in c) for c in calls], [False] * (len(calls) - 1) + [True])
        self.assertIn("reply_parameters", calls[0])
        self.assertNotIn("reply_parameters", calls[1])

    def test_no_process_is_a_final_only_reply(self):
        self.assertEqual(self.send("**Done.**", None)[0], self.send("**Done.**")[0])

    def test_cut_inside_a_destination_drops_the_whole_link(self):
        newest = "新" * 1480
        for path in ("https://example.org/old/destination.md", "</workspace/example/Personal Site Build Brief.md>"):
            process = turn_channel.Process((f"before [Old]({path}){newest}",), "joined")
            calls, answer = self.send("Done", process)
            self.assertTrue(answer.process_truncated)
            self.assertEqual(calls[0]["text"], tf.process_block(newest, True).html + "\n\nDone")

    def test_cut_before_the_last_character_of_a_bare_url_leaves_no_fragment(self):
        newest = " " + "新" * (chat_reply.PROCESS_CAP - 2)
        for ending in ("_", "~", r"\_"):
            process = turn_channel.Process((f"before https://example.org/a{ending}{newest}",), "joined")
            calls, answer = self.send("Done", process)
            self.assertTrue(answer.process_truncated)
            self.assertEqual(calls[0]["text"], tf.process_block(newest, True).html + "\n\nDone")

    def test_earlier_messages_fit_after_html_escaping_and_keep_the_newest(self):
        process = turn_channel.Process(("&" * 1450 + " [Latest](https://example.org)",), "joined")
        calls, answer = self.send("Done", process)
        self.assertTrue(answer.process_truncated)
        self.assertTrue(all(tf.size(c["text"]) <= telegram_api.TG_LIMIT for c in calls))
        self.assertIn(tf.PROCESS_CUT, calls[0]["text"])
        self.assertIn('<a href="https://example.org">Latest</a></blockquote>', calls[0]["text"])

    def test_after_a_cut_in_code_the_next_link_is_outside_the_fence(self):
        for mark in ("```", "~~~"):
            example = mark + "\n" + "x" * 2000 + "\n" + mark
            process = turn_channel.Process((example, "[Brief](/tmp/example.md)"), "joined")
            calls, answer = self.send("Done", process)
            self.assertTrue(answer.process_truncated)
            self.assertEqual(calls[0]["text"], tf.process_block("Brief", True).html + "\n\nDone")

    def test_combined_refusal_has_safe_plain_parts_and_preserves_delivery_records(self):
        client = FakeClient()
        local = "[Brief](</workspace/example/Build Brief.md>)"
        earlier = f"Checking {local}\n```\n[x](/code)\n```"
        process = turn_channel.Process((earlier,), "original joined answer")
        prefix = "🚀" * 1200 + r"\_" * 750
        link = "[Read this](https://example.org/" + "a" * 180 + ")"
        final = f"{local} {prefix}{link}"
        refused = {"ok": False, "error_code": 400, "description": "can't parse entities"}
        with mock.patch.object(client, "call", side_effect=[refused, *(
                {"ok": True, "result": {"message_id": n}} for n in (21, 22))]) as send:
            answer = TelegramNotices(client).send_answer(Origin(1), final, process=process, reply_to=7,
                                                         buttons=[("A", "a")])
        html, first, last = [c.kwargs for c in send.call_args_list]
        self.assertEqual(html["parse_mode"], "HTML")
        self.assertIn("<blockquote expandable>", html["text"])
        self.assertIn('<a href="https://example.org/', html["text"])
        for call in (html, first, last):
            self.assertNotIn("/workspace", call["text"])
            self.assertLessEqual(tf.size(call["text"]), telegram_api.TG_LIMIT)
        self.assertNotIn("parse_mode", first)
        self.assertNotIn("parse_mode", last)
        self.assertEqual(first["text"] + last["text"],
                         f"Earlier messages\nChecking Brief\n```\n[x](/code)\n```\n\nBrief {prefix}{link}")
        self.assertIn(link, last["text"])
        self.assertIn("reply_parameters", first)
        self.assertNotIn("reply_parameters", last)
        self.assertNotIn("reply_markup", first)
        self.assertIn("reply_markup", last)
        self.assertEqual(answer.ids, [21, 22])
        self.assertEqual([p["text"] for p in answer.parts], [first["text"], last["text"]])
        self.assertFalse(any(p["html"] for p in answer.parts))
        self.assertEqual(answer.parts[0]["transcript_text"], f"Brief {prefix}{link}")
        self.assertEqual(transcript_record.delivered_text(answer.parts, final, process), process.joined)


class AnswerTest(unittest.TestCase):
    def setUp(self):
        from chat import turn_core

        self.turn_core = turn_core
        self.reply = chat_reply.structured("Done.", ["Checking.", "Done.", "Done."])

    def test_text_is_the_final_and_joined_the_whole_reply(self):
        display, process = self.turn_core.answer_of(self.reply, reply_prefix.Prefix("main", "high"))
        self.assertEqual(display, "[main · high] Done.")
        self.assertEqual(process, turn_channel.Process(("Checking.",), "[main · high] Checking.\n\nDone."))

    def test_without_process(self):
        display, process = self.turn_core.answer_of("Plain reply.")
        self.assertEqual((display, process), ("Plain reply.", None))

    def test_transcript_keeps_the_joined_text(self):
        _, process = self.turn_core.answer_of(self.reply)
        html_parts = [{"id": 1, "text": "<b>Earlier</b>…", "html": True, "transcript_text": "Done."}]
        self.assertEqual(transcript_record.delivered_text(html_parts, "Done.", process), "Checking.\n\nDone.")
        incomplete = [dict(html_parts[0], transcript_text=None)]
        self.assertIsNone(transcript_record.delivered_text(incomplete, "Done.", process))
        self.assertEqual(transcript_record.delivered_text(html_parts, "Done."), "Done.")


class ReplyEventTest(unittest.TestCase):
    def test_counts_only(self):
        reply = chat_reply.structured(BROKEN, ["Secret draft text.", "Secret draft text.", FINAL])
        with mock.patch("tracing.tracing.write_action") as write:
            chat_reply.reply_event("t_0123456789abcdef", reply, truncated=True)
        (call,) = write.call_args_list
        self.assertEqual(call.args, ("bridge", "bridge.reply", "ok", None, "t_0123456789abcdef"))
        meta = call.kwargs
        self.assertEqual(meta, {"process_kept": 1, "process_dropped_equal": 0, "process_dropped_contained": 0,
                                "process_dropped_similar": 0, "process_dropped_repeat": 1,
                                "process_chars": len("Secret draft text."), "final_repaired": 1,
                                "process_truncated": True})
        self.assertNotIn("Secret", json.dumps(meta))

    def test_nothing_without_earlier_messages(self):
        with mock.patch("tracing.tracing.write_action") as write:
            chat_reply.reply_event("t_0123456789abcdef", chat_reply.structured("Done.", ["Done."]))
            chat_reply.reply_event("t_0123456789abcdef", "a plain reply")
        write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
