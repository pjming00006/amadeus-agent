"""Offline tests for the chat platform travelling with the chat through the agent's tools (docs/architecture/
chat-channels.md, "How the agent's tools learn the platform").

- a turn sets RA_PLATFORM next to RA_CHAT_ID (the bridge channel's platform), and none without a chat
- the wake-bot Lambda reads a request's chat ids on its "platform"; none is telegram (the same answers as the
  recorded replay, tests/fixtures/tools_platform.json); a platform with no adapter is refused naming it, nothing done
- "platform" is part of what root signs: a changed one is a bad signature
- chats.py: a platform with no adapter has no chats (parse, owner_chats, lookups)
tg-send's refusal of a platform with no notice adapter is in tests/test_chat_files.py (TgSendTest), agent-tasks'
platform field in tests/test_topic_chats.py (AgentTasksTest).
"""

import json
import unittest
from unittest import mock

import support
import test_tools_platform_replay as replay
from chat import turn_core as tb
from ra_common import signed

chats, tasks = replay.chats, replay.tasks
STAMP = replay.STAMP


def lambda_answers(requests, sign=True):
    """Replay requests against a fresh Lambda world (the replay's), signing the signed actions as root does.
    -> (answers, bot calls)."""
    answers = []
    with replay.lambda_world() as bot, mock.patch("time.time", lambda: replay.NOW.timestamp()):
        for req in requests:
            if sign and req.get("action") in signed.SIGNED_ACTIONS:
                req = signed.sign_task(support.SIGN_KEY, req, None, replay.NOW.timestamp())
            answers.append(json.loads(json.dumps(tasks.handle_request(req))))
        return answers, bot.calls


class TurnPlatformTest(unittest.TestCase):
    def run_agent_env(self, chat_id, notices=None):
        seen = {}

        def start(agent, account, session, extra, *a, **k):
            seen.update(extra)
            raise OSError("not started in this test")

        with mock.patch.object(tb, "NOTICES", notices), mock.patch.object(tb, "instructions", return_value=""), \
                mock.patch.object(tb.gpu_wake, "before_turn", return_value=None), \
                mock.patch.object(tb.accounts, "saved_gateway_session", return_value=False), \
                mock.patch.object(tb.accounts, "start_chat", side_effect=start):
            tb._run_agent("claude", None, "hi", chat_id, 42, None, (), None, "t_0123456789abcdef")
        return seen

    def test_ra_platform_goes_with_ra_chat_id(self):
        env = self.run_agent_env(-1009)
        self.assertEqual((env["RA_CHAT_ID"], env["RA_PLATFORM"]), ("-1009", "telegram"))  # no bridge set: telegram
        env = self.run_agent_env(42, mock.Mock(platform="telegram"))
        self.assertEqual((env["RA_CHAT_ID"], env["RA_PLATFORM"]), ("42", "telegram"))
        env = self.run_agent_env("C0123", mock.Mock(platform="slack"))  # the bridge channel's platform
        self.assertEqual((env["RA_CHAT_ID"], env["RA_PLATFORM"]), ("C0123", "slack"))
        env = self.run_agent_env(None, mock.Mock(platform="telegram"))
        self.assertEqual((env["RA_CHAT_ID"], env["RA_PLATFORM"]), ("", None))  # None: unset for the provider


class LambdaPlatformTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads(replay.FIXTURE.read_text())

    def test_a_request_without_platform_is_telegram(self):
        # An older host sends no "platform": every recorded case gets the same answers and Bot API calls.
        for case in self.fixture["agent_tasks"]:
            if not case["requests"]:
                continue
            with self.subTest(case=case["case"]):
                bare = [{k: v for k, v in r.items() if k != "platform"} for r in case["requests"]]
                self.assertEqual(lambda_answers(bare), (case["answers"], case["bot"]))

    def test_a_platform_without_adapter_is_refused(self):
        refusal = "No chat on platform 'slack': the wake bot has no adapter for it, so nothing was done."
        for case in self.fixture["agent_tasks"]:
            if case["exit"] != 0 or not case["requests"]:
                continue
            with self.subTest(case=case["case"]):
                other = [dict(r, platform="slack") for r in case["requests"]]
                answers, bot = lambda_answers(other)
                for req, answer, recorded in zip(other, answers, case["answers"]):
                    if req["action"] in ("list", "cancel"):  # no chat in them: the platform isn't read
                        self.assertEqual(answer, recorded)
                    else:
                        self.assertEqual(answer, {"ok": False, "error": refusal}, req["action"])
                if case["argv"][0] not in ("list", "cancel"):
                    self.assertEqual(bot, [], "no chat asked, no card sent")
        gone = {"action": "chat_gone", "kind": "task", "id": "t0001", "chat_id": "42", "platform": "slack"}
        answers, bot = lambda_answers([gone, {"action": "list"}])
        self.assertEqual(answers[0], {"ok": False, "error": refusal})
        self.assertEqual(([answers[1]], bot), lambda_answers([{"action": "list"}]), "nothing moved")
        for odd in (["slack"], 7, ""):
            answers, _ = lambda_answers([{"action": "chats", "platform": odd}])
            self.assertFalse(answers[0]["ok"], odd)
            self.assertIn("No chat on platform", answers[0]["error"])

    def test_the_platform_is_signed(self):
        req = {"action": "move", "platform": "telegram", "id": "t0001", "chat_id": "-1009", "user_id": "42"}
        with replay.lambda_world(), mock.patch("time.time", lambda: replay.NOW.timestamp()):
            ok = signed.sign_task(support.SIGN_KEY, req, None, replay.NOW.timestamp())
            self.assertIn("platform", {k for k in ok if k not in STAMP})
            for changed in (dict(ok, platform="slack"), {k: v for k, v in ok.items() if k != "platform"}):
                answer = tasks.handle_request(changed)
                self.assertFalse(answer["ok"])
                self.assertIn("Not signed by the host's root", answer["error"])
            self.assertTrue(tasks.handle_request(ok)["ok"])

    def test_chats_without_adapter_have_none(self):
        dest = chats.Destination("slack", "C0123")
        self.assertIsNone(chats.parse("42", "slack"))
        self.assertEqual(chats.parse("42"), chats.Destination("telegram", 42))
        self.assertEqual(chats.parse("42", "telegram"), chats.parse("42"))
        self.assertEqual(chats.owner_chats("slack"), [])
        self.assertEqual((chats.private(dest), chats.title(dest), chats.owner_in(dest)), (False, None, False))
        state = chats.state(dest)
        self.assertEqual((state.reachable, state.moved_to), (None, None))
        self.assertIn("slack", state.error)
        self.assertEqual((chats.supported("telegram"), chats.supported("slack"), chats.supported(None)),
                         (True, False, False))


if __name__ == "__main__":
    unittest.main()
