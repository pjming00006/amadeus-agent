"""Offline tests for host/bin/ra-sleep, with shutdown and systemd replaced by shell stubs."""

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

from support import ROOT, agentctl_function


class RaSleepTest(unittest.TestCase):
    """Usage, bad arguments and the root check."""

    SCRIPT = ROOT / "host/bin/ra-sleep"

    def run_it(self, *args):
        return subprocess.run(["bash", str(self.SCRIPT), *args], capture_output=True, text=True)

    def test_help(self):
        r = self.run_it("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("sudo ra-sleep --cancel", r.stdout)

    def test_rejects_unknown_and_extra_args(self):
        self.assertEqual(self.run_it("--now").returncode, 2)
        self.assertEqual(self.run_it("--force", "--cancel").returncode, 2)

    @unittest.skipIf(os.geteuid() == 0, "needs a non-root user")
    def test_needs_root(self):
        r = self.run_it()
        self.assertEqual(r.returncode, 1)
        self.assertIn("sudo ra-sleep", r.stderr)

    def test_power_outcomes_keep_the_callers_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            trace_dir, audit_dir = base / "actions", base / "activity"
            jobs = base / "jobs"
            jobs.mkdir()
            (jobs / "ACTIVE").touch()
            script = self.SCRIPT.read_text().replace(
                "JOBS_DIR=/srv/agent/home/.local/state/remote-agent/jobs", f'JOBS_DIR="{jobs}"'
            ).replace(
                "SCHEDULED=/run/systemd/shutdown/scheduled", f'SCHEDULED="{base / "scheduled"}"'
            ).replace(
                "\nload_rootlib()\n", f"""
sys.path.insert(0, {str(ROOT / "host/rootlib")!r})
from ra_common import activity, trace
activity.ACTIVITY_DIR = {str(audit_dir)!r}
trace.TRACE_DIR = {str(trace_dir)!r}
"""
            )
            stubs = "id() { echo 0; }\nsystemctl() { return 0; }\nshutdown() { return \"$FAKE_RC\"; }\n"
            env = dict(os.environ, RA_TRACE_ID="t_12345678")
            for args, shutdown_rc, expected in (([], "0", 3), (["--force"], "5", 5),
                                                (["--force"], "0", 0), (["--cancel"], "0", 0)):
                r = subprocess.run(["bash", "-c", stubs + script, "ra-sleep", *args],
                                   env=dict(env, FAKE_RC=shutdown_rc), capture_output=True, text=True)
                self.assertEqual(r.returncode, expected, r.stderr)
            events = [json.loads(line) for p in trace_dir.glob("*.jsonl") for line in p.read_text().splitlines()]
            self.assertEqual([(e["outcome"], e["reason"]) for e in events],
                             [("refused", "job_running"), ("error", "schedule_failed"),
                              ("ok", "scheduled"), ("noop", "no_pending")])
            self.assertEqual({e["trace_id"] for e in events}, {"t_12345678"})
            audit = [json.loads(line) for p in audit_dir.glob("*.jsonl") for line in p.read_text().splitlines()]
            self.assertEqual([e["outcome"] for e in audit], ["refused", "failed", "started", "noop"])

    def test_idle_poweroff_audits_the_request_and_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            trace_dir, audit_dir = base / "actions", base / "activity"
            event_source = agentctl_function("idle_stop_event").replace(
                'sys.path.insert(0, "/usr/local/lib/remote-agent")',
                f'sys.path.insert(0, {str(ROOT / "host/rootlib")!r})'
            ).replace("from ra_common import activity, trace", f"""
from ra_common import activity, trace
activity.ACTIVITY_DIR = {str(audit_dir)!r}
trace.TRACE_DIR = {str(trace_dir)!r}""")
            poweroff = agentctl_function("idle_poweroff")
            for trigger, rc in (("idle_timeout", 0), ("task_idle_timeout", 5)):
                script = "\n".join((event_source, poweroff, f"systemctl() {{ return {rc}; }}",
                                    f"idle_poweroff {trigger}"))
                r = subprocess.run(["bash", "-c", script], env=dict(os.environ, RA_TRACE_ID="t_12345678"),
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, rc, r.stderr)
            events = [json.loads(line) for p in trace_dir.glob("*.jsonl") for line in p.read_text().splitlines()]
            audit = [json.loads(line) for p in audit_dir.glob("*.jsonl") for line in p.read_text().splitlines()]
            self.assertEqual([e["meta"]["phase"] for e in events], ["requested", "accepted", "requested", "failed"])
            self.assertEqual([e["outcome"] for e in audit], ["started", "started", "started", "failed"])
            self.assertEqual({e["actor"] for e in audit}, {"system"})
            ids = [e["trace_id"] for e in events]
            self.assertEqual(ids, [e["request_id"] for e in audit])
            self.assertEqual(ids, [ids[0], ids[0], ids[2], ids[2]])
            self.assertEqual(len(set(ids)), 2)
            self.assertNotIn("t_12345678", ids)


if __name__ == "__main__":
    unittest.main()
