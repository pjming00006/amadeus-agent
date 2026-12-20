"""Owner chat replies carry the assistant messages of the turn: chat_reply.joined_reply / parse_reply with the
provider_chat line's "texts" (RA_REPLY_TEXTS=1), and both providers' parsers giving "texts" on a chat turn
(RA_ORDERED_ROUTE=1, as turn_core.chat_turn launches them). The bridge end to end (delivered reply, transcript
store, tasks without the flag) is in tests/test_fake_platform_e2e.py; the final/process split and its rendering in
tests/test_chat_reply_process.py."""

import json
import shutil
import tempfile
import unittest

import support  # noqa: F401  (host/lib on sys.path)
from chat import chat_reply
from test_chat_fallback import jsonl, provider_call

HAVE_SHELL = bool(shutil.which("bash") and shutil.which("jq"))


def line(**out):
    return json.dumps({"session_id": "s1", "error": None, **out}) + "\n"


class JoinedReplyTest(unittest.TestCase):
    def test_two_texts_in_order(self):
        self.assertEqual(chat_reply.joined_reply("Done.", ["The answer is 42.", "Done."]),
                         "The answer is 42.\n\nDone.")

    def test_a_single_text_is_unchanged(self):
        self.assertEqual(chat_reply.joined_reply("Only this.", ["Only this."]), "Only this.")

    def test_no_texts_fall_back_to_the_final_text(self):
        for texts in ([], ["", "  "], None, "not a list"):
            self.assertEqual(chat_reply.joined_reply("Final.", texts), "Final.", texts)

    def test_repeats_are_not_duplicated(self):
        self.assertEqual(chat_reply.joined_reply("b", ["a", "a", "b", "b"]), "a\n\nb")
        # A final text that already has every earlier text: the final alone, as the provider wrote it.
        self.assertEqual(chat_reply.joined_reply("a\nb", ["a", "b"]), "a\nb")

    def test_the_final_text_is_always_last(self):
        self.assertEqual(chat_reply.joined_reply("closing", ["a", "b"]), "a\n\nb\n\nclosing")
        # An earlier copy of the final adds nothing (process dedupe, tests/test_chat_reply_process.py).
        self.assertEqual(chat_reply.joined_reply("b", ["b", "a"]), "a\n\nb")


class ParseReplyTest(unittest.TestCase):
    def test_success_delivers_the_joined_texts(self):
        out = line(text="Closing line.", texts=["Here is the answer.", "Closing line."])
        self.assertEqual(chat_reply.parse_reply("claude", 0, out, ""),
                         ("s1", "Here is the answer.\n\nClosing line.", None))

    def test_without_texts_the_final_text_as_before(self):
        self.assertEqual(chat_reply.parse_reply("claude", 0, line(text="Final."), "")[1], "Final.")

    def test_an_echoed_now_line_is_still_stripped(self):
        out = line(text="b", texts=["[Now: Wed 2026-12-16 09:00 UTC]\na", "b"])
        self.assertEqual(chat_reply.parse_reply("codex", 0, out, "")[1], "a\n\nb")

    def test_a_failed_run_delivers_none_of_its_texts(self):
        out = line(text="", texts=["Looking into it."], error="boom")
        session, reply, limit = chat_reply.parse_reply("codex", 1, out, "")
        self.assertEqual(reply, "codex error: boom")
        self.assertIsNone(limit)

    def test_a_limited_run_delivers_none_of_its_texts(self):
        out = line(text="", texts=["Starting."], error="You've hit your 5-hour limit · resets 9pm (UTC)",
                   limited=True, resets="9pm (UTC)")
        _, reply, limit = chat_reply.parse_reply("claude", 1, out, "")
        self.assertNotIn("Starting.", reply)
        self.assertEqual(limit["resets"], "9pm (UTC)")


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class ProviderChatTurnTest(unittest.TestCase):
    """Both providers give "texts" with the env an owner chat turn launches them with."""

    def env(self):
        traces = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, traces, True)
        return {"RA_ORDERED_ROUTE": "1", "RA_UNATTENDED_ROUTE": "", "RA_REPLY_TEXTS": "1", "RA_TRACES": traces}

    def test_utf8_across_jq_raw_input_boundaries(self):
        def claude(text):
            return ({"type": "assistant", "parent_tool_use_id": None,
                     "message": {"role": "assistant", "id": "m1", "content": [{"type": "text", "text": text}]}},
                    {"type": "result", "result": text, "is_error": False})

        def codex(text):
            return ({"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                    {"type": "turn.completed"})

        env = self.env()
        for provider, command, events in (("claude", "claude_chat_json", claude),
                                          ("codex", "codex_parse '' 0 ''", codex)):
            # Each copy starts at a different byte in its event. Split characters in both Claude copies.
            starts = [line.index("@") for line in jsonl(*events("@")).splitlines() if "@" in line]
            for prefix in ("abc", "東京 café 🌍"):
                for char, before in (("界", 2), ("界", 1), ("🚀", 3), ("🚀", 2), ("🚀", 1)):
                    with self.subTest(provider=provider, prefix=prefix, char=char, before=before):
                        text = ""
                        for boundary in (4095, 8190):
                            for start in sorted(starts, reverse=True):
                                padding = boundary - before - start - len(text.encode())
                                repeats, extra = divmod(padding, len(prefix.encode()))
                                text += prefix * repeats + "x" * extra + char
                        stream = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events(text))
                        out = provider_call(provider, command, stream, env)
                        self.assertEqual(out["text"], text)
                        self.assertEqual(out["texts"], [text])
                        _, reply, limit = chat_reply.parse_reply(provider, 0, json.dumps(out), "")
                        self.assertIsNone(limit)
                        self.assertEqual(str(reply), text)
                        self.assertEqual(reply.process, ())
                        self.assertNotIn("final_repaired", reply.stats)

    def test_claude(self):
        stream = jsonl(
            {"type": "system", "subtype": "init", "session_id": "s1"},
            {"type": "assistant", "parent_tool_use_id": None,
             "message": {"role": "assistant", "id": "m1",
                         "content": [{"type": "text", "text": "The answer."}, {"type": "tool_use", "name": "Bash"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
            {"type": "assistant", "parent_tool_use_id": None,
             "message": {"role": "assistant", "id": "m2", "content": [{"type": "text", "text": "All set."}]}},
            {"type": "result", "subtype": "success", "is_error": False, "result": "All set.", "session_id": "s1",
             "num_turns": 2})
        r = provider_call("claude", "claude_chat_json", stream, self.env())
        self.assertEqual(r["texts"], ["The answer.", "All set."])
        self.assertEqual(chat_reply.parse_reply("claude", 0, json.dumps(r), "")[1], "The answer.\n\nAll set.")

    def test_codex(self):
        stream = jsonl({"type": "thread.started", "thread_id": "t-1"},
                       {"type": "item.completed", "item": {"type": "agent_message", "text": "The answer."}},
                       {"type": "item.completed", "item": {"type": "command_execution", "command": "ls"}},
                       {"type": "item.completed", "item": {"type": "agent_message", "text": "All set."}},
                       {"type": "turn.completed"})
        r = provider_call("codex", "codex_parse '' 0 ''", stream, self.env())
        self.assertEqual((r["text"], r["texts"]), ("All set.", ["The answer.", "All set."]))
        self.assertEqual(chat_reply.parse_reply("codex", 0, json.dumps(r), "")[1], "The answer.\n\nAll set.")


if __name__ == "__main__":
    unittest.main()
