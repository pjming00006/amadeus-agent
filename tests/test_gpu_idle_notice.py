"""The GPU box's idle-stop heads-up (host/lib/chat/gpu_idle_notice.py): when it's due, once per idle period, only
for a healthy box, to the owner, with a metadata-only trace event. Offline: fake Telegram, fake ra-gpu status."""

import datetime
import inspect
import json
import os
import pathlib
import tempfile
import types
import unittest
from unittest import mock

import support
from support import notice_sender, FakeTelegram

support.stub_boto3()
from chat import gpu_idle_notice as gin  # noqa: E402
from chat import chat_bridge, telegram_bridge  # noqa: E402

T0 = 1_800_000_000.0


class Bridge:
    def __init__(self, owner="42"):
        self.owner, self.tg = owner, FakeTelegram()

    @property
    def notices(self):
        return notice_sender(self.tg)


class GpuIdleNoticeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.traces = pathlib.Path(tmp.name)
        env = mock.patch.dict(os.environ, {"RA_TRACES": str(self.traces)})
        env.start()
        self.addCleanup(env.stop)
        self.bridge = Bridge()
        gin.start(self.bridge)
        self.client = {"self_hosted": ["local-qwen"]}
        self.state = "healthy"
        self.status_calls = 0

    def call(self, t, alias="local-qwen", outcome="ok"):
        d = self.traces / "models"
        d.mkdir(exist_ok=True)
        ts = datetime.datetime.fromtimestamp(t).astimezone()
        with open(d / f"{ts:%Y-%m-%d}.jsonl", "a") as f:
            f.write(json.dumps({"type": "model_call", "ts": ts.isoformat(timespec="milliseconds"), "alias": alias,
                                "outcome": outcome}) + "\n")

    def status(self):
        self.status_calls += 1
        return {"state": self.state}

    def tick(self, now, settings=None):
        gin.tick(self.bridge, now=now, mono=now, settings=settings or {}, client=self.client, status=self.status,
                 background=False)

    def actions(self):
        out = []
        for f in (self.traces / "turns").glob("*.jsonl"):
            out += [e for e in map(json.loads, f.read_text().splitlines()) if e.get("action") == "bridge.gpu_idle_notice"]
        return out

    def test_lead_time_from_the_idle_setting(self):
        self.assertEqual(gin.lead_minutes(10), 2)
        self.assertEqual(gin.lead_minutes(3), 1)
        self.assertEqual(gin.lead_minutes(30), 6)
        self.assertIsNone(gin.due(T0, T0 + 7 * 60, 10))
        self.assertEqual(gin.due(T0, T0 + 8 * 60, 10), 2)
        self.assertEqual(gin.due(T0, T0 + 9.5 * 60, 10), 1)
        self.assertIsNone(gin.due(T0, T0 + 10 * 60, 10), "already stopped")
        self.assertIsNone(gin.due(None, T0, 10))
        self.assertIsNone(gin.due(T0, T0 + 9 * 60, 0), "0 = off")
        self.assertEqual(gin.idle_minutes({"gpu_idle_stop_minutes": "15"}), 15)
        self.assertEqual(gin.idle_minutes({"gpu_idle_stop_minutes": "x"}), gin.IDLE_STOP_MINUTES)

    def test_warns_once_per_idle_period(self):
        self.call(T0)
        self.call(T0 - 60, alias="luna")  # not on the box
        self.tick(T0 + 5 * 60)
        self.assertEqual(self.bridge.tg.sent, [], "not due yet")
        self.tick(T0 + 8 * 60 + 5)
        self.assertEqual(len(self.bridge.tg.sent), 1)
        sent = self.bridge.tg.sent[0]
        self.assertEqual(sent["chat_id"], "42")
        self.assertTrue(sent["text"].startswith("🧠 Local model stops soon\nStops in: about 2 min (idle 10 min)"))
        self.assertIn("4-5 min", sent["text"])
        self.tick(T0 + 9 * 60)
        self.assertEqual(len(self.bridge.tg.sent), 1, "once per idle period")
        self.assertEqual(self.status_calls, 1)
        self.call(T0 + 9.5 * 60)  # a new request: a new idle period
        self.tick(T0 + 18 * 60)
        self.assertEqual(len(self.bridge.tg.sent), 2)
        ev = self.actions()
        self.assertEqual([e["outcome"] for e in ev], ["ok", "ok"])
        self.assertEqual(ev[0]["meta"], {"idle_min": 10, "lead_min": 2, "left_min": 2, "state": "healthy"})
        self.assertTrue(ev[0]["trace_id"].startswith("t_"))

    def test_nothing_for_a_box_that_is_not_healthy(self):
        self.call(T0)
        self.state = "stopped"  # e.g. `sudo ra-gpu stop` after the last request
        self.tick(T0 + 9 * 60)
        self.assertEqual(self.bridge.tg.sent, [])
        self.assertEqual([(e["outcome"], e["reason"]) for e in self.actions()], [("skipped", "not_healthy")])

    def test_a_failed_send_is_traced(self):
        self.bridge.tg = FakeTelegram(refuse={"42": FakeTelegram.GONE})
        self.call(T0)
        self.tick(T0 + 9 * 60)
        self.assertEqual([(e["outcome"], e["reason"]) for e in self.actions()], [("error", "send_failed")])

    def test_off_cases(self):
        self.call(T0)
        self.tick(T0 + 9 * 60, settings={"gpu_idle_stop_minutes": "0"})
        self.call(T0, outcome="refused")
        self.client = {"self_hosted": []}
        self.tick(T0 + 9 * 60 + 60)
        self.assertEqual((self.bridge.tg.sent, self.status_calls), ([], 0))
        self.client = {"self_hosted": ["local-qwen"]}
        idle = Bridge()  # a bridge main() never started (tests, tools): off
        gin.tick(idle, now=T0 + 9 * 60, mono=T0, settings={}, client=self.client, status=self.status,
                 background=False)
        self.assertEqual((idle.tg.sent, self.status_calls), ([], 0))

    def test_refused_calls_never_reached_the_box(self):
        self.call(T0)
        self.call(T0 + 5 * 60, outcome="refused")
        self.assertEqual(gin.last_call(["local-qwen"], T0 + 6 * 60), round(T0, 3))

    def test_the_bridge_ticks_it(self):
        run = inspect.unwrap(chat_bridge.Bridge.run).__code__
        self.assertIn("gpu_idle_notice", run.co_names + tuple(
            n for c in run.co_consts if isinstance(c, types.CodeType) for n in c.co_names))
        self.assertIn("gpu_idle_notice.start(bridge)", pathlib.Path(telegram_bridge.__file__).read_text())


if __name__ == "__main__":
    unittest.main()
