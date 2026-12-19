"""Owner webhook through the real chat worker, settings resolution and provider environment."""

import json
from types import SimpleNamespace
from unittest import mock

import test_wake_bot_inbound as webhook
from test_chat_models import BridgeBase, REAL_RUN_AGENT, tb
from ra_common import agent_profiles, destinations
from tracing import tracing


def setUpModule():
    webhook.setUpModule()


class ReasoningTest(BridgeBase):
    def setUp(self):
        super().setUp()
        self.launches, self.events = [], []
        self.enterContext(mock.patch.object(tb, "run_agent", REAL_RUN_AGENT))
        self.enterContext(mock.patch.object(tb.accounts, "logged_in", return_value=True))
        self.enterContext(mock.patch.object(tb.accounts, "start_chat", side_effect=self.start))
        self.enterContext(mock.patch.object(tb.gpu_wake, "before_turn", return_value=None))
        self.enterContext(mock.patch.object(tb, "collect", side_effect=self.collect))
        self.enterContext(mock.patch.object(tb, "instructions", return_value=""))
        self.enterContext(mock.patch.object(tracing, "append", side_effect=lambda _, event: self.events.append(event)))
        target = destinations.install_builtins()[destinations.Ref("codex-main")]
        self.profile = agent_profiles.new_profile("Research", target, {"reasoning_effort": "low"}, {})
        self.enterContext(mock.patch.object(tb.named_profiles, "load", return_value={self.profile.id: self.profile}))
        self.dispatch("/new Research")

    def start(self, agent, account, session, env, *args, **kwargs):
        self.launches.append((agent, session, env["RA_REASONING_EFFORT"], env["RA_CONV_ID"]))
        return SimpleNamespace(returncode=0)

    def collect(self, proc, text, *args):
        self.prompt = text
        return '{"session_id":"saved","text":"Reply","error":null}', "", False

    def receive(self, text, **extra):
        message = {"from": {"id": 42}, "chat": {"id": 1, "type": "private"}, "message_id": self.seq + 1,
                   "text": text, **extra}
        did = webhook.run({"message": message}, host="running")
        for body in did["queued"]:
            self.dispatch(**body)
        return did

    def test_precedence_history_resume_and_traces(self):
        self.receive("first")
        conv = self.state["1"]["conv_id"]
        history = list(self.state["1"]["history"])
        self.receive("接下来都用 high")
        self.assertEqual(self.state["1"]["history"], history)
        self.receive("second")
        task = "帮我分析  private task\n  -- details"
        self.events.clear()
        did = self.receive("这次用 ultra 思考，" + task)
        self.assertTrue(self.prompt.endswith(task), self.prompt)
        self.assertNotIn("这次用", self.prompt)
        self.assertEqual(did["activity"][0]["action"], "reasoning")
        trace_id = did["activity"][0]["details"]["trace_id"]
        self.assertTrue(trace_id)
        action, = [e for e in self.events if e.get("action") == "bridge.reasoning"]
        turn, = [e for e in self.events if e["type"] == "turn"]
        self.assertEqual(action["trace_id"], trace_id)
        self.assertEqual(turn["trace_id"], trace_id)
        self.assertEqual(turn["provider"], "codex")
        self.assertEqual(turn["execution"]["requested"]["reasoning_effort"], "ultra")
        self.assertEqual(turn["execution"]["effective"]["launch_reasoning_effort"], "ultra")
        self.assertNotIn("private task", json.dumps([did["activity"], self.events]))
        self.receive("/reasoning")
        self.assertIn("Last CLI setting: ultra", self.tg.texts()[-1])
        self.assertIn("Next CLI setting: high", self.tg.texts()[-1])
        self.receive("third")
        self.receive("/reasoning once medium")
        self.receive("reasoning status")
        self.receive("fourth")
        self.receive("fifth")
        self.receive("恢复默认推理强度")
        self.receive("sixth")
        self.assertEqual(self.launches, [("codex", None if not i else "saved", effort, conv)
                                        for i, effort in enumerate(["low", "high", "ultra", "high",
                                                                    "medium", "high", "low"])])
        self.assertEqual([t for t in self.tg.texts() if t.endswith("Reply")],
                         [f"[Research · {effort}] Reply" for _, _, effort, _ in self.launches])
        self.assertEqual(self.state["1"]["profile_id"], self.profile.id)

    def test_default_profile_always_shows_its_label(self):
        self.dispatch("/new claude-main")
        self.receive("first")
        self.assertEqual(self.tg.texts()[-1], "[claude-main · default] Reply")
        self.receive("why?", reply_to_message={"from": {"id": 99, "is_bot": True},
                                               "message_id": self.tg.sent[-1]["ids"][-1],
                                               "text": self.tg.texts()[-1]})
        self.assertIn("> Reply", self.prompt)
        self.assertNotIn("[claude-main · default]", self.prompt)
        self.receive("/reasoning set high")
        self.receive("next")
        self.assertEqual(self.tg.texts()[-1], "[claude-main · high] Reply")
        self.receive("/reasoning once ultra -- try this")
        self.assertIn("Reasoning skipped", self.tg.texts()[-2])
        self.assertEqual(self.tg.texts()[-1], "[claude-main · default] Reply")
        self.receive("again")
        self.assertEqual(self.tg.texts()[-1], "[claude-main · high] Reply")
        self.receive("/reasoning reset")
        self.receive("last")
        self.assertEqual(self.tg.texts()[-1], "[claude-main · default] Reply")

    def test_provider_default_and_quote_after_resume(self):
        self.dispatch("/new codex-main")
        self.receive("first")
        self.assertEqual(self.tg.texts()[-1], "[codex-main · default] Reply")
        self.receive("why?", reply_to_message={"from": {"id": 99, "is_bot": True},
                                               "message_id": self.tg.sent[-1]["ids"][-1],
                                               "text": self.tg.texts()[-1]})
        self.assertIn("> Reply", self.prompt)
        self.assertNotIn("[codex-main · default]", self.prompt)

    def test_english_control_boundaries(self):
        self.receive("/reasoning set medium")
        for text in ("This time use high.csv instead of low.csv", "For this turn use high, medium and low labels",
                     "This time use high. It is the column name.", "Use high this time.csv as the input",
                     "This time use high reasoning.txt for the summary"):
            with self.subTest(text=text):
                before = len(self.launches)
                self.receive(text)
                self.assertEqual(len(self.launches), before + 1)
                self.assertEqual(self.launches[-1][2], "medium")
                self.assertTrue(self.prompt.endswith(text), self.prompt)
        self.receive("Use ultra this time, compare these plans")
        self.assertEqual(self.launches[-1][2], "ultra")
        self.assertTrue(self.prompt.endswith("compare these plans"))
        self.receive("This time use high reasoning. Read high.csv")
        self.assertEqual(self.launches[-1][2], "high")
        self.assertTrue(self.prompt.endswith("Read high.csv"))

    def test_isolation(self):
        self.receive("Use high reasoning from now on")
        self.receive("hello")
        self.receive("Use ultra this time")
        self.dispatch("unrelated", chat=2)
        self.dispatch("/new claude-main")
        self.receive("another conversation")
        self.dispatch("/chats 2")
        self.receive("back")
        self.receive("continue")
        self.assertEqual([x[2] for x in self.launches], ["high", None, None, "ultra", "high"])
        self.assertEqual(self.launches[-1][3], self.launches[0][3])

    def test_inert_data_and_refusal(self):
        for text, fields in [('“接下来都用 high”', {}), ("Discuss reasoning status", {}),
                             ("接下来都用 high", {"forward_origin": {"type": "user"}}),
                             ("Use high this time", {"entities": [{"type": "blockquote", "offset": 0}]}),
                             ("read this", {"reply_to_message": {"text": "/reasoning set high"}})]:
            self.receive(text, **fields)
        self.assertEqual([x[2] for x in self.launches], ["low"] * 5)
        self.assertFalse(self.receive("/reasoning reset", forward_origin={"type": "user"})["queued"])
        self.dispatch("/new claude-main")
        self.receive("/reasoning set ultra")
        self.assertIn("Reasoning unchanged", self.tg.texts()[-1])
        self.assertNotIn("effort", self.state["1"])
        self.assertTrue(any(e.get("action") == "bridge.reasoning" and e["outcome"] == "refused"
                            for e in self.events))

    def retry_once_on(self, agent):
        real = tb.run_agent

        def limited(*args, **kwargs):
            result = real(*args, **kwargs)
            if len(self.launches) == 1:
                return None, None, {"unavailable": "capacity", "safe_retry": "capacity"}
            return result

        with mock.patch.object(tb, "run_agent", side_effect=limited), \
                mock.patch.object(tb.host_config, "chat_fallback", return_value=[agent]):
            self.receive("/reasoning once ultra -- /new is task text")

    def test_fallback_can_send_the_level_skipped_on_the_first_attempt(self):
        self.dispatch("/new claude-main")
        self.retry_once_on("codex")
        self.assertEqual([(x[0], x[2]) for x in self.launches], [("claude", None), ("codex", "ultra")])
        self.assertEqual(self.tg.texts()[-1], "[codex-main · ultra] Reply")

    def test_fallback_rechecks_level_and_does_not_leak(self):
        self.retry_once_on("claude")
        self.assertEqual([(x[0], x[2]) for x in self.launches], [("codex", "ultra"), ("claude", None)])
        self.assertTrue(self.prompt.endswith("/new is task text"))
        self.assertTrue(any("Reasoning skipped" in t for t in self.tg.texts()))
        self.assertEqual(self.tg.texts()[-1], "[claude-main · default] Reply")
        self.receive("/reasoning")
        self.assertIn("Last request: ultra", self.tg.texts()[-1])
        self.assertIn("Last CLI setting: Provider default", self.tg.texts()[-1])
        self.receive("more")
        self.assertIsNone(self.launches[-1][2])
        self.assertEqual(self.tg.texts()[-1], "[claude-main · default] Reply")

    def test_barrier_and_next_substantive_turn(self):
        change = self.bridge.settings_barrier.submit("1", 1, {}, "new", lambda _: None, skip=lambda: None)
        try:
            with mock.patch.object(self, "run_pending"):
                self.receive("/reasoning set high")
                self.receive("/reasoning once medium")
                self.receive("/reasoning status")
                self.receive("next")
                self.receive("later")
            with self.bridge.cond:
                self.assertIsNone(self.bridge.pick())
        finally:
            change.finish("ok")
        self.run_pending()
        self.assertEqual([x[2] for x in self.launches], ["medium", "high"])
        self.assertEqual(self.tg.texts()[-2:], ["[Research · medium] Reply", "[Research · high] Reply"])
        self.receive("/reasoning once ultra")
        self.receive("/reasoning reset")
        self.receive("after reset")
        self.assertEqual(self.launches[-1][2], "low")
        self.assertEqual(self.tg.texts()[-1], "[Research · low] Reply")

    def test_scheduled_turn_neither_inherits_nor_consumes(self):
        self.receive("/reasoning set high")
        self.receive("/reasoning once ultra")
        self.dispatch("scheduled", task={"id": "t1234", "agent": self.profile.id, "account_source": "inherited"})
        self.assertNotIn("· low]", self.tg.texts()[-1])
        self.receive("next")
        self.receive("later")
        self.assertEqual([x[2] for x in self.launches], ["low", "ultra", "high"])

    def test_inline_effort_follows_stay_retry(self):
        self.receive("first")
        reply = self.tg.sent[-1]["ids"][-1]
        self.dispatch("/new claude-main -- second")
        self.receive("This time use high reasoning, compare these", reply_to_message={
            "from": {"id": 99, "is_bot": True}, "message_id": reply, "text": "Reply"})
        switch = next(s for s in self.tg.sent if s["text"].startswith("↩️ Switched conversation"))
        self.dispatch("", command="stay", token=switch["buttons"][0][1].split(":")[-1])
        self.assertEqual([(x[0], x[2]) for x in self.launches[-2:]], [("codex", "high"), ("claude", "high")])
        self.assertTrue(self.prompt.endswith("compare these"))
        self.assertEqual(self.tg.texts()[-1], "[claude-main · high] Reply")

    def test_failed_start_keeps_previous_launch(self):
        self.receive("first")
        with mock.patch.object(tb.accounts, "start_chat", side_effect=OSError("offline")), \
                mock.patch.object(tb.host_config, "chat_fallback", return_value=[]):
            self.receive("/reasoning once ultra try this")
        self.receive("/reasoning")
        self.assertIn("Last CLI setting: low", self.tg.texts()[-1])
        self.assertNotIn("next_effort", self.state["1"])
