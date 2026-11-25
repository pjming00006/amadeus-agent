"""Offline tests for host/lib/idle_stop.py: the task idle clock (task_idle_stop_minutes) that
`agentctl idle-check` asks, and the "last turn" marker transitions the bridge makes.
"""

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

sys.dont_write_bytecode = True  # no __pycache__ inside host/ (Terraform zips it)
LIB = pathlib.Path(__file__).resolve().parent.parent / "host/lib"
sys.path.insert(0, str(LIB))
import idle_stop as ist  # noqa: E402

BOOT = 1_000_000
FIN = BOOT + 300          # task finished 5 min after boot
MIN = 60


def task_marker(**kw):
    return {"kind": "task", "task_id": "daily", "finished_at": FIN, "human_at": 0, **kw}


def clock(marker, now, activity=FIN - 10, busy=False, idle=60, task=10, boot=BOOT):
    return ist.task_clock(marker, now, boot, activity, busy, idle, task)


class TaskClockTest(unittest.TestCase):
    def test_stops_after_task_minutes_when_nothing_happened(self):
        self.assertFalse(clock(task_marker(), FIN + 9 * MIN)["stop"])
        r = clock(task_marker(), FIN + 10 * MIN)
        self.assertTrue(r["applies"])
        self.assertTrue(r["stop"])
        self.assertIn("task daily", r["why"])

    def test_off_when_either_setting_is_zero(self):
        self.assertFalse(clock(task_marker(), FIN + 999 * MIN, task=0)["stop"])
        self.assertFalse(clock(task_marker(), FIN + 999 * MIN, idle=0)["stop"])

    def test_only_a_task_marker_counts(self):
        for m in ({}, {"kind": "chat", "at": FIN}, {"kind": "busy", "task_id": "x", "human_at": 0}):
            self.assertFalse(clock(m, FIN + 999 * MIN)["applies"], m)

    def test_newer_agent_activity_means_normal_clock(self):
        # Remote Control or a chat turn wrote a transcript after the task.
        self.assertFalse(clock(task_marker(), FIN + 30 * MIN, activity=FIN + 5 * MIN)["applies"])
        # Within the grace (transcript mtime vs. bridge clock) it still counts as the task's.
        self.assertTrue(clock(task_marker(), FIN + 30 * MIN, activity=FIN + ist.GRACE)["stop"])

    def test_busy_host_never_stops_on_task_clock(self):
        # SSM session, dev job or load.
        self.assertFalse(clock(task_marker(), FIN + 999 * MIN, busy=True)["stop"])

    def test_marker_from_before_this_boot_is_ignored(self):
        self.assertFalse(clock(task_marker(), FIN + 30 * MIN, boot=FIN + 1)["applies"])

    def test_recent_owner_activity_keeps_the_normal_window(self):
        # The owner chatted 20 min before the task: stay until 60 min after that chat.
        m = task_marker(human_at=FIN - 20 * MIN)
        self.assertFalse(clock(m, FIN + 30 * MIN)["stop"])
        self.assertIn("owner active", clock(m, FIN + 30 * MIN)["why"])
        self.assertTrue(clock(m, FIN + 40 * MIN)["stop"])

    def test_garbage_marker_is_harmless(self):
        for m in ({"kind": "task"}, {"kind": "task", "finished_at": "x", "human_at": None}):
            self.assertFalse(clock(m, FIN + 30 * MIN)["stop"], m)


class MarkerTransitionTest(unittest.TestCase):
    T = FIN

    def test_task_then_nothing_waiting_gives_a_task_marker(self):
        m = ist.on_task_queued({}, "daily", 0, self.T)
        self.assertEqual(m["kind"], "busy")
        m = ist.on_turn_done(m, "task", "daily", True, self.T + 60)
        self.assertEqual(m, {"kind": "task", "task_id": "daily", "finished_at": self.T + 60, "human_at": 0})

    def test_chat_after_task_resets_to_chat(self):
        m = task_marker()
        self.assertEqual(ist.on_owner(m, FIN + 5), {"kind": "chat", "at": FIN + 5})

    def test_owner_during_task_is_remembered(self):
        m = ist.on_task_queued({"kind": "chat", "at": self.T - 600}, "daily", 0, self.T)
        self.assertEqual(m["human_at"], self.T - 600)
        m = ist.on_owner(m, self.T + 30)  # e.g. /host while the task runs
        self.assertEqual((m["kind"], m["human_at"]), ("busy", self.T + 30))
        m = ist.on_turn_done(m, "task", "daily", True, self.T + 60)
        self.assertEqual((m["kind"], m["human_at"]), ("task", self.T + 30))

    def test_second_task_waiting_keeps_busy(self):
        m = ist.on_task_queued({}, "a", 0, self.T)
        m = ist.on_task_queued(m, "b", 0, self.T + 5)
        self.assertEqual(m["task_id"], "a")
        m = ist.on_turn_done(m, "task", "a", False, self.T + 60)  # b still waiting
        self.assertEqual(m["kind"], "busy")
        m = ist.on_turn_done(m, "task", "b", True, self.T + 120)
        self.assertEqual((m["kind"], m["task_id"]), ("task", "b"))

    def test_chat_turn_ending_with_a_task_waiting(self):
        m = ist.on_task_queued({"kind": "chat", "at": self.T}, "daily", 0, self.T + 1)
        m = ist.on_turn_done(m, "chat", None, False, self.T + 90)
        self.assertEqual((m["kind"], m["human_at"]), ("busy", self.T + 90))
        self.assertEqual(ist.on_turn_done(m, "chat", None, True, self.T + 99), {"kind": "chat", "at": self.T + 99})

    def test_restart_turns_a_leftover_busy_marker_into_owner_activity(self):
        busy = {"kind": "busy", "task_id": "old", "since": 1, "human_at": 1}
        self.assertEqual(ist.on_restart(busy, self.T), {"kind": "chat", "at": self.T})
        self.assertEqual(ist.on_restart(task_marker(), self.T), task_marker())

    def test_human_at_uses_agent_activity_but_not_the_previous_tasks_own(self):
        # Remote Control used before the task was queued.
        self.assertEqual(ist.human_at({}, self.T - 100), self.T - 100)
        # Transcripts from the previous task (up to its finish + grace) aren't the owner's.
        prev = task_marker(human_at=5)
        self.assertEqual(ist.human_at(prev, FIN + ist.GRACE), 5)
        self.assertEqual(ist.human_at(prev, FIN + 600), FIN + 600)


class OwnerAtTest(unittest.TestCase):
    """owner_at: the bridge marker's owner activity, counted by agentctl's normal idle rule
    (e.g. a Telegram chat with a chat_fallback agent whose transcripts agentctl can't see)."""

    def test_each_marker_kind(self):
        self.assertEqual(ist.owner_at({"kind": "chat", "at": FIN}), FIN)
        self.assertEqual(ist.owner_at({"kind": "busy", "task_id": "x", "since": FIN, "human_at": FIN - 5}), FIN - 5)
        self.assertEqual(ist.owner_at(task_marker(human_at=FIN - 9)), FIN - 9)

    def test_task_finish_is_not_owner_activity(self):
        self.assertEqual(ist.owner_at(task_marker()), 0)

    def test_missing_or_garbage_is_zero(self):
        for m in ({}, {"kind": "chat"}, {"kind": "chat", "at": "x"}, {"kind": "other", "at": FIN},
                  {"kind": "busy", "human_at": None}, {"kind": "chat", "at": -5}):
            self.assertEqual(ist.owner_at(m), 0, m)


class HostStatusProvidersTest(unittest.TestCase):
    """/host's auto-stop estimate counts the same agents as agentctl idle-check."""

    def test_main_plus_known_fallbacks(self):
        import host_status
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(host_status, "RA_ROOT", pathlib.Path(d)):
            for p in ("claude", "codex"):
                (pathlib.Path(d) / "providers" / p).mkdir(parents=True)
                (pathlib.Path(d) / "providers" / p / "provider.sh").write_text("")
            cfg = {"provider": "claude", "settings": {"chat_fallback": " codex, claude,nope,codex "}}
            self.assertEqual(host_status.activity_providers(cfg), ["claude", "codex"])
            self.assertEqual(host_status.activity_providers({"provider": "codex"}), ["codex"])


class CliTest(unittest.TestCase):
    def owner_cli(self, marker):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "last-turn.json"
            if marker is not None:
                path.write_text(json.dumps(marker) if isinstance(marker, dict) else marker)
            return subprocess.run([sys.executable, "-I", str(LIB / "idle_stop.py"), "owner-at",
                                   "--marker", str(path)], capture_output=True, text=True)

    def test_owner_at_cli(self):
        r = self.owner_cli({"kind": "chat", "at": FIN})
        self.assertEqual((r.returncode, r.stdout.strip()), (0, str(FIN)))
        for bad in (None, "{not json", "[]"):
            r = self.owner_cli(bad)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "0"), bad)

    def run_cli(self, marker, now):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "last-turn.json"
            if marker is not None:
                path.write_text(json.dumps(marker) if isinstance(marker, dict) else marker)
            return subprocess.run(
                [sys.executable, "-I", str(LIB / "idle_stop.py"), "check", "--marker", str(path),
                 "--now", str(now), "--boot", str(BOOT), "--activity", str(FIN), "--busy", "0",
                 "--idle-minutes", "60", "--task-minutes", "10"], capture_output=True, text=True)

    def test_exit_codes(self):
        self.assertEqual(self.run_cli(task_marker(), FIN + 10 * MIN).returncode, 0)
        r = self.run_cli(task_marker(), FIN + 2 * MIN)
        self.assertEqual(r.returncode, 1)
        self.assertIn("task clock: 2/10 min since task daily", r.stdout)
        self.assertEqual(self.run_cli(None, FIN + 99 * MIN).returncode, 1)  # no marker
        self.assertEqual(self.run_cli("{not json", FIN + 99 * MIN).returncode, 1)

    def test_write_then_read(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "sub/last-turn.json"
            ist.write_marker(path, task_marker())
            self.assertEqual(ist.read_marker(path), task_marker())


if __name__ == "__main__":
    unittest.main()
