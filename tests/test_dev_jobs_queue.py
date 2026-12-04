"""Dev job queue order (host/lib/devjobs/dev_jobs.py next_job/queue_order/jobs_ahead): sync jobs (lib/devjobs/pr_sync.py) run
before other queued jobs, oldest first within each group; the running job is never interrupted; /jobs, the
agent-dev start line and the Sync tap answer show that order."""

import pathlib
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import support  # noqa: F401  (host/lib on sys.path)

support.stub_boto3()
from devjobs import dev_jobs  # noqa: E402

NOW = datetime(2026, 12, 2, 3, 50, tzinfo=timezone.utc)
LA = "America/Los_Angeles"


def job(jid, status, created, **kw):
    return {"id": jid, "status": status, "created": created, "title": f"title {jid}", "agent": "claude",
            "account": "main", "repo": "r", "task": "task text", **kw}


def ids(jobs):
    return [j["id"] for j in jobs]


class Stop(Exception):
    pass


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        for name, value in (("JOBS_DIR", self.tmp / "jobs"),
                            ("WORKSPACE", self.tmp / "workspace")):
            p = mock.patch.object(dev_jobs, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        p = mock.patch("host_config.default_agent", return_value="claude")
        p.start()
        self.addCleanup(p.stop)

    def save(self, *jobs):
        for j in jobs:
            dev_jobs.save_job(j)

    def test_sync_job_queued_after_two_normal_jobs_runs_next(self):
        self.save(job("norm01", "queued", "2026-12-02T03:00:00Z"), job("norm02", "queued", "2026-12-02T03:10:00Z"),
                  job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True))
        jobs = dev_jobs.list_jobs()
        self.assertEqual(dev_jobs.next_job(jobs)["id"], "sync01")
        self.assertEqual(ids(dev_jobs.queue_order(jobs)), ["sync01", "norm01", "norm02"])

    def test_sync_jobs_keep_fifo_among_themselves(self):
        self.save(job("norm01", "queued", "2026-12-02T03:00:00Z"),
                  job("sync02", "queued", "2026-12-02T03:30:00Z", sync=True),
                  job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True))
        self.assertEqual(ids(dev_jobs.queue_order(dev_jobs.list_jobs())), ["sync01", "sync02", "norm01"])

    def test_no_queued_job(self):
        self.save(job("run001", "running", "2026-12-02T03:00:00Z"), job("done01", "done", "2026-12-02T02:00:00Z",
                                                                         sync=True))
        self.assertIsNone(dev_jobs.next_job(dev_jobs.list_jobs()))

    def test_jobs_ahead(self):
        self.save(job("run001", "running", "2026-12-02T02:00:00Z"), job("norm01", "queued", "2026-12-02T03:00:00Z"),
                  job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True))
        jobs = dev_jobs.list_jobs()
        self.assertEqual(ids(dev_jobs.jobs_ahead(jobs, "sync01")), ["run001"])
        self.assertEqual(ids(dev_jobs.jobs_ahead(jobs, "norm01")), ["run001", "sync01"])

    def test_running_job_is_not_interrupted(self):
        """A sync job queued while a normal job runs waits for it, then goes before the older normal job."""
        self.save(job("norm01", "queued", "2026-12-02T03:00:00Z"), job("norm02", "queued", "2026-12-02T03:10:00Z"))
        events = []

        def run_job(j, tg, chat):
            events.append(("start", j["id"]))
            j["status"] = "running"
            dev_jobs.save_job(j)
            if j["id"] == "norm01":  # the owner taps Sync while norm01 runs
                self.save(job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True))
            events.append(("end", j["id"]))
            j["status"] = "done"
            dev_jobs.save_job(j)

        def sleep(_):
            if not dev_jobs.next_job(dev_jobs.list_jobs()):
                raise Stop

        def spawn(j, tg, chat):  # synchronously, as a thread that already ended
            run_job(j, tg, chat)
            return mock.Mock(is_alive=lambda: False)

        with mock.patch.object(dev_jobs, "spawn", spawn), mock.patch.object(dev_jobs, "telegram",
                                                                                 lambda: (None, None)), \
                mock.patch.object(dev_jobs, "code_hash", lambda: "same"), \
                mock.patch.object(dev_jobs, "root_checked", lambda *a: True), \
                mock.patch.object(dev_jobs.time, "sleep", sleep), self.assertRaises(Stop):
            dev_jobs.main()
        self.assertEqual(events, [("start", "norm01"), ("end", "norm01"), ("start", "sync01"), ("end", "sync01"),
                                  ("start", "norm02"), ("end", "norm02")])

    def test_jobs_list_order_and_priority_mark(self):
        self.save(job("run001", "running", "2026-12-02T03:00:00Z", started="2026-12-02T03:00:00Z"),
                  job("norm01", "queued", "2026-12-02T03:10:00Z"),
                  job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True),
                  job("done01", "done", "2026-12-02T01:00:00Z", sync=True, started="2026-12-02T01:00:00Z",
                      finished="2026-12-02T01:10:00Z"))
        lines = [b.split("\n")[0] for b in dev_jobs.jobs_summary(LA, NOW).split("\n\n")]
        self.assertEqual(lines[1:], ["▶️ 19:00 → started 19:00 · run001 · running 50m",
                                     "⏳ 19:20 · sync01 · queued (#1 in line) · priority · waiting 30m",
                                     "⏳ 19:10 · norm01 · queued (#2 in line) · waiting 40m",
                                     "✅ 17:00 → 17:10 · done01 · ran 10m"])

    def test_agent_dev_start_counts_the_jobs_ahead(self):
        (self.tmp / "workspace/r/.git").mkdir(parents=True)
        self.save(job("run001", "running", "2026-12-02T02:00:00Z"),
                  job("sync01", "queued", "2026-12-02T03:20:00Z", sync=True),
                  job("norm01", "queued", "2026-12-02T03:00:00Z"))
        agent_dev = support.load_tool("agent-dev")
        argv = ["agent-dev", "start", "--repo", "r", "--agent", "claude", "--task", "A change."]
        with mock.patch.object(agent_dev.accounts, "logged_in", lambda agent, account, root=None: True), \
                mock.patch.object(sys, "argv", argv), mock.patch("builtins.print") as out:
            agent_dev.main()
        self.assertIn("(3 job(s) ahead; waits: lease overlap with run001 in r)", out.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
