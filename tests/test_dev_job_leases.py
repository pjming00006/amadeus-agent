"""Parallel dev jobs on file-scope leases (host/lib/devjobs/dev_job_leases.py, dev_jobs.main()).

- glob overlap (conservative) and coverage of changed files
- scheduler: same repo overlapping / disjoint, different repos, memory gate, sync priority, no head-of-line
  blocking, dev_jobs_parallel = 1 is one job at a time
- the runner's lease check: widen to unheld files, pause while another running job holds them (then resume with
  a sync), never wait for a job that waits for this one
- per-job running markers: dev_jobs, /host, agentctl (idle check, deploy) and ra-sleep see any running job
- the worker: two jobs at once, and the restart after a deploy waits until no job runs
- agent-dev --scope is stored in the signed record; /jobs shows leases and why a queued job waits
- held leases nobody decided on are auto-released (and keep the host awake while a job waits for them)
"""

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from support import notice_sender
import support

support.stub_boto3()
from devjobs import dev_job_cards, dev_job_gates, dev_job_worker, github_auth, pr_sync  # noqa: E402
from devjobs import dev_job_leases as leases  # noqa: E402
from devjobs import dev_jobs  # noqa: E402
from tracing import turn_record  # noqa: E402


def job(jid, status="queued", created="2026-12-04T01:00:00Z", repo="ra", **kw):
    return {"id": jid, "status": status, "created": created, "repo": repo, "title": f"title {jid}", "task": "t",
            "agent": "claude", "account": "main", **kw}


def ids(jobs):
    return [j["id"] for j in jobs]


def lease_events():
    out = []
    for p in sorted((pathlib.Path(support.TRACES) / "turns").glob("*.jsonl")):
        out += [e for e in map(json.loads, p.read_text().splitlines()) if e.get("action") == "dev_job.lease"]
    return out


class GlobTest(unittest.TestCase):
    def test_overlap(self):
        yes = [("**", "a.py"), ("host/lib/**", "host/lib/devjobs/dev_jobs.py"), ("host/lib", "host/lib/x.py"),
               ("host/*/x.py", "host/lib/*.py"), ("docs/*.md", "docs/STYLE.md"), ("a/**/z", "a/b/c/z"),
               ("**/test_*.py", "tests/test_x.py"), ("host/lib/*.py", "host/**"), ("a*b", "ab*"),
               ("x/[ab].py", "x/a.py"), ("a/**", "**/b")]
        no = [("host/lib/**", "docs/**"), ("docs/*.md", "docs/setup/x.md"), ("a.py", "b.py"),
              ("host/lib/a.py", "host/lib/b.py"), ("tests/*.py", "tests/*.sh"), ("x/a*", "x/b*"),
              ("host/lib", "host/library.py")]
        for a, b in yes:
            self.assertTrue(leases.globs_overlap(a, b), (a, b))
            self.assertTrue(leases.globs_overlap(b, a), (b, a))
        for a, b in no:
            self.assertFalse(leases.globs_overlap(a, b), (a, b))
            self.assertFalse(leases.globs_overlap(b, a), (b, a))

    def test_covers(self):
        self.assertTrue(leases.covers(["host/lib/**"], "host/lib/devjobs/dev_jobs.py"))
        self.assertTrue(leases.covers(["host/lib"], "host/lib/x.py"))
        self.assertTrue(leases.covers(["host/lib"], "host/lib"))
        self.assertTrue(leases.covers(["docs/*.md"], "docs/STYLE.md"))
        self.assertFalse(leases.covers(["docs/*.md"], "docs/setup/dev-jobs.md"))
        self.assertTrue(leases.covers(["**"], "anything/at/all"))
        self.assertFalse(leases.covers(["a.py"], "b.py"))

    def test_normalize(self):
        self.assertEqual(leases.normalize("./host//lib/"), "host/lib/**")
        self.assertEqual(leases.normalize("/docs/*.md"), "docs/*.md")
        for bad in ("", "  ", "../x", "a/../b"):
            with self.assertRaises(ValueError):
                leases.normalize(bad)

    def test_short_lease(self):
        self.assertEqual(leases.short_lease(["**"]), "whole repo")
        self.assertEqual(leases.short_lease(["a", "b", "c", "d", "e"]), "a, b, c (+2)")


class ScheduleTest(unittest.TestCase):
    def schedule(self, queued, running, limit=2, mem=4000):
        return leases.schedule(queued, running, limit, mem, 1200)

    def test_same_repo_overlapping_waits(self):
        run = job("run001", "running", lease=["host/lib/**"])
        start, waits = self.schedule([job("q1", scope=["host/lib/devjobs/*.py"])], [run])
        self.assertEqual(start, [])
        self.assertEqual(waits, {"q1": "lease overlap with run001 in ra"})

    def test_whole_repo_never_runs_next_to_the_same_repo(self):
        run = job("run001", "running", lease=["docs/**"])
        _, waits = self.schedule([job("q1")], [run])
        self.assertIn("lease overlap", waits["q1"])

    def test_same_repo_disjoint_starts(self):
        run = job("run001", "running", lease=["host/lib/**"])
        start, waits = self.schedule([job("q1", scope=["docs/**"])], [run])
        self.assertEqual((ids(start), waits), (["q1"], {}))

    def test_different_repos_always_start(self):
        run = job("run001", "running")  # whole repo "ra"
        start, _ = self.schedule([job("q1", repo="exampleApp")], [run])
        self.assertEqual(ids(start), ["q1"])

    def test_memory_gate_only_for_a_second_job(self):
        q = job("q1", repo="other")
        _, waits = self.schedule([q], [job("run001", "running")], mem=800)
        self.assertEqual(waits["q1"], "memory (800 MB free, needs 1200 MB)")
        _, waits = self.schedule([q], [job("run001", "running")], mem=None)
        self.assertIn("memory", waits["q1"])
        start, _ = self.schedule([q], [], mem=100)  # nothing running: no gate
        self.assertEqual(ids(start), ["q1"])

    def test_limit(self):
        running = [job("r1", "running", repo="a"), job("r2", "running", repo="b")]
        _, waits = self.schedule([job("q1", repo="c")], running)
        self.assertEqual(waits["q1"], "2 jobs running (limit 2)")

    def test_review_only_starts_beside_an_overlapping_dev_job(self):
        run = job("run001", "running", lease=["host/lib/**"], pr_number=193, branch="agent/x")
        held = [job("hold01", "done", lease=["**"], pr_number=190)]
        review = job("rev001", review_only=True, pr_number=193, continues={"pr": 193})
        start, waits = leases.schedule([review], [run], 2, 4000, 1200, held=held)
        self.assertEqual((ids(start), waits), (["rev001"], {}))

    def test_dev_job_starts_beside_a_running_review_only_job(self):
        review = job("rev001", "running", review_only=True, pr_number=193, branch="agent/x")
        start, waits = self.schedule([job("q1", continues={"pr": 193})], [review])
        self.assertEqual((ids(start), waits), (["q1"], {}))

    def test_limit_still_counts_review_only_jobs(self):
        running = [job("rev001", "running", review_only=True), job("rev002", "running", review_only=True)]
        _, waits = self.schedule([job("q1", repo="other"), job("rev003", review_only=True)], running)
        self.assertEqual(waits, {"q1": "2 jobs running (limit 2)", "rev003": "2 jobs running (limit 2)"})
        _, waits = self.schedule([job("rev003", review_only=True)], running[:1], mem=800)
        self.assertEqual(waits["rev003"], "memory (800 MB free, needs 1200 MB)")

    def test_parallel_1_is_one_at_a_time(self):
        queued = dev_jobs.queue_order([job("n1", created="1"), job("s1", created="2", sync=True),
                                       job("o1", created="3", repo="other")])
        start, waits = leases.schedule(queued, [], 1, 4000, 1200)
        self.assertEqual(ids(start), ["s1"])  # sync first, and only one
        self.assertEqual(waits, {"n1": "a job is running", "o1": "a job is running"})
        _, waits = leases.schedule(queued, [job("x", "running", repo="zzz")], 1, 4000, 1200)
        self.assertEqual(set(waits), {"s1", "n1", "o1"})

    def test_sync_priority_and_no_head_of_line_blocking(self):
        run = job("run001", "running", lease=["host/**"])
        queued = dev_jobs.queue_order([
            job("old001", created="2026-12-04T00:00:00Z", scope=["host/lib/x.py"]),  # blocked by run001
            job("new001", created="2026-12-04T00:30:00Z", scope=["docs/**"]),  # can start
            job("sync01", created="2026-12-04T00:40:00Z", sync=True, scope=["host/bin/agent-dev"]),  # blocked
        ])
        self.assertEqual(ids(queued), ["sync01", "old001", "new001"])
        start, waits = self.schedule(queued, [run])
        self.assertEqual(ids(start), ["new001"])
        self.assertEqual(set(waits), {"sync01", "old001"})
        # run001 ends: the sync job goes first, then old001 keeps its place ahead of the newer job.
        start, waits = self.schedule(queued, [], limit=2)
        self.assertEqual(ids(start), ["sync01", "old001"])
        self.assertEqual(waits, {"new001": "2 jobs running (limit 2)"})


class FakeLeaseRunner(leases.LeaseSteps):
    """LeaseSteps with a job store in a dict and git diff from self.changed."""

    def __init__(self, me, store, changed):
        self.job, self.store, self.changed = me, store, changed
        self.notes, self.told, self.synced, self.deadline = [], [], 0, 100.0
        self.dev_dir, self.base_ref = "/wt", "origin/main"
        store[me["id"]] = me

    def _git(self, cwd, *args, check=True):
        assert args[:2] == ("diff", "--name-only")
        return "\n".join(self.changed)

    def _list_jobs(self):
        return list(self.store.values())

    def _load_job(self, jid):
        return self.store[jid]

    def note(self, msg):
        self.notes.append(msg)

    def tell(self, title, *lines, emoji=""):
        self.told.append(title)

    def update(self, **kw):
        self.job.update(kw)

    def check_cancel(self):
        pass

    def refresh_conflicts(self):
        self.synced += 1
        return []

    def sync_turn(self, conflicts, rnd):
        raise AssertionError("no conflicts here")


class LeaseCheckTest(unittest.TestCase):
    def test_widens_to_files_no_one_holds(self):
        store = {}
        r = FakeLeaseRunner(job("me0001", "running", lease=["host/lib/**"]), store, ["host/lib/a.py", "docs/x.md"])
        store["oth001"] = job("oth001", "running", lease=["tests/**"])
        store["far001"] = job("far001", "running", repo="other", lease=["**"])  # another repo never holds
        self.assertFalse(r.lease_check("push"))
        self.assertEqual(r.job["lease"], ["host/lib/**", "docs/x.md"])
        self.assertIn("lease widened by 1 file(s)", r.notes[-1])
        e = lease_events()[-1]
        self.assertEqual((e["reason"], e["meta"]["files"], e["meta"]["stage"]), ("widen", 1, "push"))
        self.assertNotIn("docs/x.md", json.dumps(e))  # metadata only

    def test_pauses_while_another_job_holds_files_then_resumes_with_a_sync(self):
        store = {}
        r = FakeLeaseRunner(job("me0001", "running", lease=["host/lib/**"]), store, ["tests/test_x.py"])
        holder = store["oth001"] = job("oth001", "running", lease=["tests/**"])
        seen = []

        def sleep(_):  # the holder ends while we wait
            seen.append(dict(r.job.get("waiting") or {}))
            holder["status"] = "done"

        with mock.patch.object(leases.time, "sleep", sleep):
            self.assertTrue(r.lease_check("push"))
        self.assertEqual(seen[0]["for"], "oth001")
        self.assertIn("tests/test_x.py", seen[0]["reason"])
        self.assertNotIn("waiting", r.job)
        self.assertEqual(r.told, ["paused", "resumed"])
        self.assertEqual(r.synced, 1)  # synced with the fresh default branch after the pause
        self.assertEqual(r.job["lease"], ["host/lib/**", "tests/test_x.py"])  # then widened: no one holds it now
        reasons = [e["reason"] for e in lease_events()[-3:]]
        self.assertEqual(reasons, ["pause", "resume", "widen"])
        self.assertGreater(r.deadline, 100.0 - 1e-9)

    def test_never_waits_for_a_job_that_waits_for_it(self):
        store = {}
        r = FakeLeaseRunner(job("me0001", "running", lease=["host/**"]), store, ["tests/a.py"])
        store["oth001"] = job("oth001", "running", lease=["tests/**"], waiting={"for": "me0001", "reason": "x"})
        with mock.patch.object(leases.time, "sleep", side_effect=AssertionError("waited")):
            self.assertFalse(r.lease_check("sync"))
        self.assertIn("tests/a.py", r.job["lease"])
        self.assertTrue(leases.waits_on("me0001", "oth001", list(store.values())))

    def test_two_jobs_holding_each_others_files_never_both_wait(self):
        # A and B each changed a file in the other's lease. A's check and B's check run back to back, before A
        # starts waiting: A's wait must already be recorded, so B takes the files instead of waiting too.
        store = {}
        a = FakeLeaseRunner(job("jobaaa", "running", lease=["host/**"]), store, ["tests/a.py"])
        b = FakeLeaseRunner(job("jobbbb", "running", lease=["tests/**"]), store, ["host/b.py"])
        holder, why = a._decide("push")
        self.assertEqual(holder, "jobbbb")
        self.assertEqual(a.job["waiting"]["for"], "jobbbb")  # recorded inside the same locked step
        self.assertIn("tests/a.py", why)
        self.assertEqual(b._decide("push"), (None, ""))
        self.assertNotIn("waiting", b.job)
        self.assertIn("host/b.py", b.job["lease"])
        self.assertIn("overlap", [e["reason"] for e in lease_events()[-2:]])

    def test_widened_lease_and_sync_scope_escape_glob_characters(self):
        store = {}
        r = FakeLeaseRunner(job("me0001", "running", lease=["host/**"]), store, ["web/[id].js"])
        self.assertFalse(r.lease_check("push"))
        self.assertEqual(r.job["lease"], ["host/**", "web/[[]id].js"])
        self.assertTrue(leases.covers(r.job["lease"], "web/[id].js"))
        self.assertFalse(leases.covers(r.job["lease"], "web/i.js"))
        self.assertFalse(r.lease_check("push"))  # covered now: no second widen
        self.assertEqual(len(r.job["lease"]), 2)

class GitLockTest(unittest.TestCase):
    def test_exclusive_across_threads(self):
        name = f"test-{id(self)}"
        self.addCleanup(lambda: pathlib.Path(leases.GIT_LOCK.format(name)).unlink(missing_ok=True))
        with leases.git_lock(name):
            with self.assertRaises(TimeoutError):
                with leases.git_lock(name, wait=0.3):
                    pass
        with leases.git_lock(name, wait=0.3):
            pass

    def test_only_shared_git_writes_lock(self):
        self.assertTrue(leases.needs_git_lock(("fetch", "--quiet", "origin")))
        self.assertTrue(leases.needs_git_lock(("worktree", "add")))
        self.assertFalse(leases.needs_git_lock(("diff", "--name-only")))


class JobsDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        for name, value in (("JOBS_DIR", self.tmp / "jobs"), ("WORKSPACE", self.tmp / "workspace")):
            p = mock.patch.object(dev_jobs, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "jobs").mkdir()
        p = mock.patch("host_config.default_agent", return_value="claude")
        p.start()
        self.addCleanup(p.stop)


class MarkerTest(JobsDirTest):
    def shell_fn(self, script, name, call):
        text = (support.ROOT / script).read_text()
        body = text[text.index(f"{name}() {{"):]
        body = body[:body.index("\n}\n") + 3]
        return subprocess.run(["bash", "-c", f"set -euo pipefail\nJOBS_DIR={self.tmp}/jobs\n{body}\n{call}"],
                              capture_output=True, text=True)

    def test_one_marker_per_running_job(self):
        jobs_dir = self.tmp / "jobs"
        self.assertEqual(dev_jobs.active_ids(), [])
        leases.mark_active(jobs_dir, "aaaaaa")
        leases.mark_active(jobs_dir, "bbbbbb")
        self.assertEqual(dev_jobs.active_ids(), ["aaaaaa", "bbbbbb"])
        leases.unmark_active(jobs_dir, "aaaaaa")
        self.assertEqual(dev_jobs.active_ids(), ["bbbbbb"])
        import host_status
        dev_jobs.save_job(job("bbbbbb", "running"))
        text, busy = host_status.jobs_line()
        self.assertTrue(busy)
        self.assertIn("1 running", text)
        leases.clear_active(jobs_dir)
        self.assertEqual(dev_jobs.active_ids(), [])

    def test_shell_readers_see_any_running_job(self):
        jobs_dir = self.tmp / "jobs"
        for script, name in (("host/bin/agentctl", "running_jobs"), ("host/bin/ra-sleep", "jobs_running")):
            leases.clear_active(jobs_dir)
            self.assertEqual(self.shell_fn(script, name, name).returncode, 1, script)
            leases.mark_active(jobs_dir, "aaaaaa")
            leases.mark_active(jobs_dir, "bbbbbb")
            r = self.shell_fn(script, name, name)
            self.assertEqual(r.returncode, 0, (script, r.stderr))
            leases.clear_active(jobs_dir)
            (jobs_dir / "ACTIVE").write_text("cccccc")  # a worker from before parallel jobs
            self.assertEqual(self.shell_fn(script, name, name).returncode, 0, script)
        leases.clear_active(jobs_dir)
        leases.mark_active(jobs_dir, "aaaaaa")
        leases.mark_active(jobs_dir, "bbbbbb")
        self.assertEqual(self.shell_fn("host/bin/agentctl", "running_jobs", "running_jobs").stdout.strip(),
                         "aaaaaa bbbbbb")

    def keep_awake_pass(self, holds):
        """One keep_awake pass of the worker, with the real job list and markers -> the devjob hold keys."""
        import awake_holds
        import host_config
        from devjobs import dev_job_worker
        real_sync = awake_holds.sync
        stop = mock.Mock(is_set=mock.Mock(side_effect=[False, True]))
        with mock.patch.object(awake_holds, "sync", lambda s, w, **kw: real_sync(s, w, d=str(holds), **kw)), \
                mock.patch("devjobs.dev_job_worker.AWAKE"):
            dev_job_worker.keep_awake(stop)
        return sorted(h["key"] for h in host_config.awake().holds(str(holds)) if h["source"] == "devjob")

    def test_a_finished_job_with_findings_has_no_running_hold(self):
        jobs_dir, holds = self.tmp / "jobs", self.tmp / "holds"
        dev_jobs.save_job(job("wait01", "done", verdict="changes"))
        self.assertEqual(self.keep_awake_pass(holds), [])
        dev_jobs.save_job(job("run001", "running", repo="other"))
        leases.mark_active(jobs_dir, "run001")
        self.assertEqual(self.keep_awake_pass(holds), ["run001"])
        self.assertEqual(self.shell_fn("host/bin/agentctl", "running_jobs", "running_jobs").stdout.split(),
                         ["run001"])

    def test_keep_awake_holds_every_running_job_when_the_job_list_fails(self):
        leases.mark_active(self.tmp / "jobs", "wait01")
        with mock.patch.object(dev_jobs, "list_jobs", side_effect=OSError("disk")):
            self.assertEqual(self.keep_awake_pass(self.tmp / "holds"), ["wait01"])

    def test_idle_check_uses_holds_deploy_and_ra_sleep_use_the_markers(self):
        agentctl = (support.ROOT / "host/bin/agentctl").read_text()
        idle = agentctl[agentctl.index("cmd_idle_check() {"):]
        idle = idle[:idle.index("\n}\n")]
        # a running job keeps the host up through its keep-awake hold (lib/devjobs/dev_job_worker.py keep_awake)
        self.assertNotIn("running_jobs", idle)
        self.assertIn('holds=$(awake holds-check --boot "$boot"', idle)
        self.assertIn('if jobs=$(running_jobs) && systemctl is-active --quiet "$JOBS_UNIT"; then', agentctl)
        self.assertNotIn("JOBS_ACTIVE", agentctl)
        sleep = (support.ROOT / "host/bin/ra-sleep").read_text()
        self.assertIn('jobs_running && systemctl is-active --quiet "$JOBS_UNIT"', sleep)
        self.assertNotIn("cat ", sleep[sleep.index("jobs_running() {"):sleep.index("jobs_running() {") + 300])


class Stop(Exception):
    pass


class WorkerTest(JobsDirTest):
    """dev_jobs.main() with fake threads: each job runs until the test lets it end."""

    def run_main(self, steps, parallel=2, mem=4000, hashes=None, tg=None):
        """steps(n, threads): called at every worker sleep; raise Stop to end."""
        threads = {}
        hashes = iter(hashes or [])

        class FakeThread:
            def __init__(self, j):
                self.job, self.done = j, False

            def is_alive(self):
                return not self.done

        def spawn(j, tg, chat):
            threads[j["id"]] = FakeThread(j)
            return threads[j["id"]]

        n = [0]

        def sleep(_):
            n[0] += 1
            steps(n[0], threads)

        def finish(jid):
            t = threads[jid]
            t.job.update(status="done")
            dev_jobs.save_job(t.job)
            t.done = True

        self.finish = finish
        code = mock.Mock(side_effect=lambda: next(hashes, "same"))
        with mock.patch.object(dev_jobs, "spawn", spawn), \
                mock.patch.object(dev_jobs, "notice_channel", lambda: (notice_sender(tg), 42 if tg else None)), \
                mock.patch.object(dev_jobs, "code_hash", code), \
                mock.patch.object(dev_jobs, "root_checked", lambda *a: True), \
                mock.patch("devjobs.dev_job_worker.turn_record.migrate_job", return_value=None), \
                mock.patch.object(leases, "max_parallel", lambda cfg=None: parallel), \
                mock.patch.object(leases, "mem_available_mb", lambda path=None: mem), \
                mock.patch.object(leases, "START_GAP", 0), \
                mock.patch("devjobs.dev_job_worker.keep_awake"), \
                mock.patch.object(dev_jobs.time, "sleep", sleep):
            try:
                return dev_jobs.main(), threads
            except Stop:
                return None, threads

    def test_missed_webhook_slow_lookup_does_not_block_claims_or_overlap(self):
        dev_jobs.save_job(job("first1", "done", repo="other", pr_number=10, verdict="approve"))
        dev_jobs.queue_job(job("wait01", after=["first1"]))
        entered, finish = threading.Event(), threading.Event()

        def lookup(number):
            entered.set()
            if not finish.wait(5):
                raise TimeoutError
            return {"merged": True}

        def steps(n, threads):
            if n <= 2:
                gh.get_pr.assert_not_called()
                clock.return_value = 29 if n == 1 else 30
            elif n == 3:
                self.assertTrue(entered.wait(2))
                self.assertEqual(threads, {})
                dev_jobs.save_job(job("other1", repo="free"))
                clock.return_value = 60
            elif n == 4:
                self.assertEqual(list(threads), ["other1"])
                self.assertTrue(poll.thread.is_alive())
                finish.set()
                poll.thread.join(2)
            else:
                self.assertEqual(set(threads), {"other1", "wait01"})
                raise Stop

        gh = mock.Mock()
        gh.get_pr.side_effect = lookup
        gh.unmerged_closure_windows.return_value = []
        with mock.patch.object(dev_job_worker.time, "monotonic", return_value=0) as clock, \
                mock.patch.object(dev_jobs, "github_repo", return_value="owner/other"), \
                mock.patch.object(dev_jobs, "GitHubAuth"), mock.patch.object(dev_jobs, "GitHub", return_value=gh):
            poll = dev_job_worker.DependencyPoll()
            with mock.patch.object(dev_job_worker, "DependencyPoll", return_value=poll):
                try:
                    self.run_main(steps)
                finally:
                    finish.set()
                    if poll.thread:
                        poll.thread.join(2)
        gh.get_pr.assert_called_once_with(10)
        gh.unmerged_closure_windows.assert_called_once_with(10)
        gh.open_prs.assert_not_called()

    def test_two_repos_run_at_once_and_overlapping_scope_waits(self):
        dev_jobs.save_job(job("ra0001", created="2026-12-04T01:00:00Z", scope=["host/lib/**"]))
        dev_jobs.save_job(job("pa0001", created="2026-12-04T01:01:00Z", repo="exampleApp"))
        dev_jobs.save_job(job("ra0002", created="2026-12-04T01:02:00Z", scope=["host/lib/devjobs/**"]))
        seen = {}

        def steps(n, threads):
            if n == 1:
                seen["running"] = sorted(threads)
                seen["markers"] = dev_jobs.active_ids()
                seen["list"] = dev_jobs.jobs_summary("UTC")
                raise Stop

        self.run_main(steps)
        self.assertEqual(seen["running"], ["pa0001", "ra0001"])
        self.assertEqual(seen["markers"], ["pa0001", "ra0001"])
        self.assertIn("Waits: 2 jobs running (limit 2)", seen["list"])
        self.assertIn("Lease: host/lib/**", seen["list"])
        self.assertIn("Scope: host/lib/devjobs/**", seen["list"])
        self.assertEqual(dev_jobs.load_job("ra0002")["status"], "queued")

    def test_same_repo_overlap_shows_why(self):
        dev_jobs.save_job(job("ra0001", created="2026-12-04T01:00:00Z", scope=["host/lib/**"]))
        dev_jobs.save_job(job("ra0002", created="2026-12-04T01:02:00Z", scope=["host/lib/devjobs/x.py"]))
        seen = {}

        def steps(n, threads):
            seen.setdefault("running", sorted(threads))
            seen.setdefault("list", dev_jobs.jobs_summary("UTC"))
            if n == 1:
                self.finish("ra0001")
            if n == 3:
                seen["after"] = sorted(t for t, th in threads.items() if th.is_alive())
                raise Stop

        self.run_main(steps)
        self.assertEqual(seen["running"], ["ra0001"])
        self.assertIn("Waits: lease overlap with ra0001 in ra", seen["list"])
        self.assertEqual(seen["after"], ["ra0002"])  # starts once ra0001 ended

    def test_parallel_1_runs_one_job_at_a_time(self):
        dev_jobs.save_job(job("ra0001", created="2026-12-04T01:00:00Z"))
        dev_jobs.save_job(job("pa0001", created="2026-12-04T01:01:00Z", repo="exampleApp"))
        seen = []

        def steps(n, threads):
            seen.append(sorted(t for t, th in threads.items() if th.is_alive()))
            if n == 2:
                self.finish("ra0001")
            if n == 4:
                raise Stop

        self.run_main(steps, parallel=1)
        self.assertEqual(seen[0], ["ra0001"])
        self.assertEqual(seen[-1], ["pa0001"])

    def test_restart_after_deploy_waits_for_every_job(self):
        dev_jobs.save_job(job("ra0001", created="2026-12-04T01:00:00Z"))
        dev_jobs.save_job(job("pa0001", created="2026-12-04T01:01:00Z", repo="exampleApp"))
        dev_jobs.save_job(job("zz0001", created="2026-12-04T01:02:00Z", repo="third"))
        seen = []

        def steps(n, threads):
            seen.append(sorted(t for t, th in threads.items() if th.is_alive()))
            if n == 1:
                self.finish("ra0001")  # new code is deployed by now: code_hash() differs
            if n == 3:
                self.finish("pa0001")
            if n > 10:
                raise Stop

        # started_with, then the check after ra0001 ended: new code.
        result, threads = self.run_main(steps, hashes=["old", "new", "new", "new"])
        self.assertEqual(result, 0)  # exited for systemd to restart it
        self.assertEqual(seen[0], ["pa0001", "ra0001"])
        self.assertEqual(seen[1], ["pa0001"])  # still running: no exit yet, and no new job started
        self.assertNotIn("zz0001", threads)
        self.assertEqual(dev_jobs.load_job("zz0001")["status"], "queued")

    def test_restart_mid_job_fails_every_running_job(self):
        dev_jobs.save_job(job("ra0001", "running", waiting={"for": "pa0001"}))
        dev_jobs.save_job(job("pa0001", "running", repo="exampleApp"))
        leases.mark_active(self.tmp / "jobs", "ra0001")

        def steps(n, threads):
            raise Stop

        with mock.patch.object(dev_jobs.job_failures, "report"):
            self.run_main(steps)
        for jid in ("ra0001", "pa0001"):
            saved = dev_jobs.load_job(jid)
            self.assertEqual(saved["status"], "failed")
            self.assertNotIn("waiting", saved)
        self.assertEqual(dev_jobs.active_ids(), [])

class RunJobLeaseTest(JobsDirTest):
    def test_claim_sets_lease_marker_and_grant_event(self):
        j = job("aaaaaa", scope=["docs/**"])
        dev_jobs.claim(j)
        saved = dev_jobs.load_job("aaaaaa")
        self.assertEqual((saved["status"], saved["lease"]), ("running", ["docs/**"]))
        self.assertEqual(dev_jobs.active_ids(), ["aaaaaa"])
        dev_jobs.claim(j)  # idempotent
        self.assertEqual(dev_jobs.load_job("aaaaaa")["started"], saved["started"])

    def test_review_only_job_takes_no_lease_and_leaves_no_hold(self):
        j = job("rev001", review_only=True, pr_number=193, branch="agent/x", continues={"pr": 193})
        dev_jobs.claim(j)
        self.assertNotIn("lease", dev_jobs.load_job("rev001"))
        review = {"summary": "Findings remain.", "findings": []}
        with mock.patch.object(dev_jobs.Runner, "run", return_value=("changes", review)), \
                mock.patch.object(dev_jobs, "remove_checkouts"), \
                mock.patch.object(dev_jobs.Runner, "lease_check") as lease_check:
            dev_jobs.run_job(j, None, 42)
        saved = dev_jobs.load_job("rev001")
        self.assertEqual((saved["status"], saved.get("verdict")), ("done", "changes"))
        self.assertNotIn("lease", saved)
        lease_check.assert_not_called()
        self.assertEqual([e for e in lease_events() if e["meta"].get("job_id") == "rev001"], [])
        jobs = dev_jobs.list_jobs()
        self.assertEqual(dev_job_gates.held_leases(jobs, dev_job_gates.load()), [])
        dev_jobs.save_job(job("next01", scope=["src/x.py"]))
        self.assertEqual(ids(dev_jobs.startable(dev_jobs.list_jobs(), mem_mb=4000, limit=3)[0]), ["next01"])

    def test_run_job_releases_its_marker(self):
        j = job("aaaaaa", scope=["docs/**"])
        (self.tmp / "jobs/aaaaaa.cancel").touch()
        (self.tmp / "workspace/ra/.git").mkdir(parents=True)
        with mock.patch.object(dev_jobs.Runner, "run", side_effect=dev_jobs.Cancelled()):
            dev_jobs.run_job(j, None, None)
        self.assertEqual(dev_jobs.load_job("aaaaaa")["status"], "cancelled")
        self.assertEqual(dev_jobs.active_ids(), [])
        e = [e for e in lease_events() if e["meta"].get("job_id") == "aaaaaa"]
        self.assertEqual(e[0]["reason"], "grant")
        self.assertEqual(e[0]["meta"]["globs"], 1)

    def test_spawn_runs_in_a_thread(self):
        done = threading.Event()
        with mock.patch.object(dev_jobs, "run_job", lambda j, tg, chat: done.set()):
            t = dev_jobs.spawn(job("aaaaaa"), None, None)
            t.join(5)
        self.assertTrue(done.is_set())


class PRGateTest(JobsDirTest):
    def startable(self):
        return dev_jobs.startable(dev_jobs.list_jobs(), mem_mb=4000, limit=3)

    def findings_left(self, jid="hold01"):
        holder = job(jid, pr_number=193, branch="agent/change", scope=["src/**"], round=3)
        tg = support.FakeTelegram()
        review = {"summary": "Findings remain.", "findings": []}
        with mock.patch.object(dev_jobs.Runner, "run", return_value=("changes", review)), \
                mock.patch.object(dev_jobs, "remove_checkouts"), mock.patch.object(dev_jobs.dev_chat, "send") as send:
            dev_jobs.run_job(holder, notice_sender(tg), 42)
        self.assertEqual(send.call_args.kwargs["buttons"], [("Release", f"joblease:lease:{jid}")])
        return dev_jobs.load_job(jid)

    def test_long_conflict_card_keeps_release_with_target_and_rejects_rewritten_lease(self):
        from chat import telegram_api, telegram_format
        from devjobs.dev_job_sync import NeedsAttention
        from ra_common.text import Detailed

        support.add_wake_bot_src()
        with mock.patch.dict(os.environ, {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets"}):
            import bridge_taps
            import handler
            import telegram_bot
            import telegram_cards

        holder = job("hold01", status="running", pr_number=193, branch="agent/change", scope=["src/**"])
        client = telegram_api.Telegram("test")
        client.call = mock.Mock(return_value={"ok": True, "result": {"message_id": 17}})
        runner = dev_jobs.Runner(holder, notice_sender(client), 42, 42)
        self.addCleanup(runner.logf.close)
        paths = ["src/😀<&>\n" + "nested/" * 300 + str(i) for i in range(6)]
        with mock.patch.object(runner, "publish_followups", return_value=[]):
            runner.finish_needs_attention(NeedsAttention("Check failed", paths, "Failed check\n" + "😀" * 3200))
        client.call.assert_called_once()
        params = client.call.call_args.kwargs
        text = params["text"]
        self.assertLessEqual(telegram_format.size(text), telegram_api.TG_LIMIT - 350)
        self.assertTrue(text.endswith("…"))
        self.assertIn("Failed check", text)
        self.assertIn("src/😀<&>�nested", text)
        visible = text.partition(Detailed.marker)[0]
        for line in ("⚠️ Job hold01 needs attention", "Conflicts: 6", "Not ready to merge", "Lease: held by PR #193"):
            self.assertIn(line, visible)
        self.assertNotIn("nested", visible)
        button = params["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "Release")

        def tap(shown):
            entities = telegram_format.notice_entities(shown, getattr(Detailed.restore(shown), "detail", ""))
            if shown == text:
                self.assertEqual(entities, params["entities"])
            msg = {"chat": {"id": 42, "type": "private"}, "message_id": 17, "text": shown,
                   "entities": entities, "reply_markup": params["reply_markup"]}
            cq = {"id": "tap", "data": button["callback_data"], "from": {"id": 42}, "message": msg}
            with (mock.patch.object(handler, "ALLOWED_USER_IDS", {"42"}), mock.patch.object(handler, "CHAT_QUEUE_URL", "q"),
                  mock.patch.object(telegram_bot, "answer_callback"), mock.patch.object(handler, "queue_for_bridge",
                                                                                      return_value="") as queue):
                bridge_taps.handle_job_release_callback(telegram_cards.parse(cq))
            body = queue.call_args.args[0]
            return dev_job_gates.request_release(body)

        short_card, _ = dev_job_gates.release_card("hold01")
        for changed in (text.replace("#193", "#194"), text.replace("Not ready to merge", "Ready to merge"), short_card):
            self.assertIn("Card changed", tap(changed))
            self.assertFalse(dev_job_gates.load().get("released_leases"))
        self.assertIn("Lease released", tap(text))
        self.assertEqual(dev_job_gates.load()["released_leases"], {"hold01": "owner"})

    def test_release_on_every_delivered_terminal_card_reaches_the_host(self):
        from chat import telegram_api, telegram_format
        from ra_common.text import Detailed

        support.add_wake_bot_src()
        with mock.patch.dict(os.environ, {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets"}):
            import bridge_taps
            import handler
            import telegram_bot
            import telegram_cards

        # Each card as its call site sends it, after finish_job saved the terminal record.
        cases = (("att001", "needs attention", "⚠️", ("Reason", "Check failed"), {"verdict": "needs attention"}),
                 ("app001", "done", "✅", ("Review", "approved"), {"verdict": "approve"}),
                 ("can001", "cancelled", "🚫", ("Branch", "agent/x"), {"verdict": "changes"}),
                 ("wai001", "waiting for #200", "⏳", ("Continuation", "cont01"),
                  {"verdict": "waiting for #200", "continuation_id": "cont01"}))
        for index, (jid, title, emoji, line, record) in enumerate(cases):
            with self.subTest(title=title):
                dev_jobs.save_job(job(jid, status="cancelled" if title == "cancelled" else "done",
                                      pr_number=193 + index, branch=f"agent/c{index}",
                                      scope=[f"src{index}/**"], **record))
                client = telegram_api.Telegram("test")
                client.call = mock.Mock(return_value={"ok": True, "result": {"message_id": 17 + index}})
                runner = dev_jobs.Runner(dev_jobs.load_job(jid), notice_sender(client), 42, 42)
                self.addCleanup(runner.logf.close)
                runner.tell(title, line, emoji=emoji, terminal=True)
                params = client.call.call_args.kwargs
                self.assertTrue(params["text"].startswith(f"{emoji} Job {jid} {title}"))
                button = params["reply_markup"]["inline_keyboard"][0][0]
                self.assertEqual((button["text"], button["callback_data"]), ("Release", f"joblease:lease:{jid}"))
                shown = params["text"]
                entities = telegram_format.notice_entities(shown, getattr(Detailed.restore(shown), "detail", ""))
                msg = {"chat": {"id": 42, "type": "private"}, "message_id": 17 + index, "text": shown,
                       "entities": entities, "reply_markup": params["reply_markup"]}
                cq = {"id": "tap", "data": button["callback_data"], "from": {"id": 42}, "message": msg}
                with (mock.patch.object(handler, "ALLOWED_USER_IDS", {"42"}),
                      mock.patch.object(handler, "CHAT_QUEUE_URL", "q"),
                      mock.patch.object(telegram_bot, "answer_callback"),
                      mock.patch.object(handler, "queue_for_bridge", return_value="") as queue):
                    bridge_taps.handle_job_release_callback(telegram_cards.parse(cq))
                queue.assert_called_once()
                self.assertIn("Lease released", dev_job_gates.request_release(queue.call_args.args[0]))
                self.assertEqual(dev_job_gates.load()["released_leases"][jid], "owner")

    def test_job_log_from_a_detailed_update_keeps_the_job_card_sections(self):
        from ra_common.text import Detailed

        dev_jobs.save_job(job("log001", status="running", pr_number=193, branch="agent/change", scope=["src/**"]))
        runner = dev_jobs.Runner(dev_jobs.load_job("log001"), None, None, 42)
        runner.tell("needs attention", ("Reason", "Check failed\nline two"), detail="full output", emoji="⚠️")
        runner.logf.close()
        path = dev_jobs.JOBS_DIR / "log001.log"
        self.assertIn("full output", path.read_text())
        self.assertNotIn(Detailed.marker.strip(), path.read_text())
        card = dev_jobs.telegram_command("/job log001")
        self.assertIsInstance(card, Detailed)
        self.assertIn("full output", card.detail)
        self.assertEqual(card.count(Detailed.marker.strip()), 1)
        with path.open("a") as f:  # a log written before delimiters were kept out
            f.write(f"[t] old{Detailed.marker}old detail\n")
        card = dev_jobs.telegram_command("/job log001")
        self.assertIsInstance(card, Detailed)
        self.assertIn("-- Details --", card.detail)

    def test_findings_hold_until_github_merge_or_close(self):
        for index, (merged, reason) in enumerate(((True, "merged"), (False, "closed")), 1):
            with self.subTest(reason=reason):
                holder = self.findings_left(f"hold0{index}")
                dev_jobs.save_job(job("next01", scope=["src/x.py"]))
                dev_jobs.save_job(job("free01", scope=["docs/**"]))
                self.assertEqual(ids(self.startable()[0]), ["free01"])
                self.assertIn("Waits: #193 not merged (held lease)", dev_jobs.jobs_summary())
                self.assertIn("Waits: #193 not merged (held lease)", dev_jobs.describe(dev_jobs.load_job("next01")))
                gh = mock.Mock(unmerged_closure_windows=mock.Mock(return_value=[]))
                gh.get_pr.return_value = {"state": "closed", "merged": merged}
                pr_sync.refresh_job_prs("ra", gh, "t_12345678")
                self.assertEqual(set(ids(self.startable()[0])), {"free01", "next01"})
                events = [e for e in lease_events() if e["trace_id"] == holder["trace_id"]]
                self.assertEqual([e["reason"] for e in events], ["grant", "hold", "release"])
                self.assertEqual(events[-1]["meta"]["trigger"], reason)
                # Use a fresh PR status store for the independent close case.
                dev_job_gates._path().unlink()
                dev_jobs.job_path(holder["id"]).unlink()

    def test_merge_only_approval_keeps_full_review_hold(self):
        holder = self.findings_left()
        sync = job("sync01", "running", sync=True, pr_number=193, lease=["src/**"])
        dev_jobs.finish_job(sync, "done", "ok", verdict="approve")
        dev_jobs.save_job(job("next01", scope=["src/x.py"]))
        self.assertEqual(self.startable()[1]["next01"], "#193 not merged (held lease)")
        self.assertEqual(dev_job_gates.held_leases(dev_jobs.list_jobs(), dev_job_gates.load()), [holder])
        self.assertFalse(any(e["reason"] == "release" and e["trace_id"] == holder["trace_id"] for e in lease_events()))

    def test_merge_scan_checks_history_before_unblocking(self):
        dev_jobs.save_job(job("first1", "done", pr_number=193, verdict="approve"))
        dev_jobs.save_job(job("second", after=["first1"]))
        dev_jobs.save_job(job("later1", after=["first1"], created="2026-12-06T01:00:00Z"))
        gh = mock.Mock()
        gh.get_pr.return_value = {"state": "closed", "merged": True}
        gh.unmerged_closure_windows.return_value = [("2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z")]
        pr_sync.refresh_job_prs("ra", gh, "t_12345678")
        self.assertEqual(ids(self.startable()[0]), ["later1"])
        self.assertEqual(self.startable()[1]["second"], "Blocked: first1 (#193 closed without merging)")

    def test_startup_recovers_missed_close_of_a_reopened_pr(self):
        (dev_jobs.WORKSPACE / "ra" / ".git").mkdir(parents=True)
        holder = job("hold01", "done", pr_number=193, verdict="changes", lease=["src/**"],
                     finished="2026-12-04T02:00:00Z", trace_id="t_0000000000000193")
        newer_hold = job("hold02", "done", pr_number=194, verdict="changes", lease=["tests/**"],
                         finished="2026-12-06T01:00:00Z")
        for record in (holder, newer_hold, job("second", after=["hold01"]), job("next01", scope=["src/**"]),
                       job("later1", after=["hold01"], scope=["docs/**"], created="2026-12-06T01:00:00Z")):
            dev_jobs.save_job(record)
        gh = mock.Mock()
        gh.get_pr.return_value = {"state": "open"}
        gh.unmerged_closure_windows.return_value = [("2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z")]
        with mock.patch.object(pr_sync, "_scan", return_value=(None, {}, {}, [])), \
                mock.patch.object(pr_sync.pr_validate, "request"):
            pr_sync.scan("ra", notice_sender(support.FakeTelegram()), 42, gh=gh, trigger="start")
        self.assertEqual(gh.unmerged_closure_windows.call_args_list, [mock.call(193), mock.call(194)])
        self.assertEqual(dev_job_gates.pr_status(dev_job_gates.load(), ("ra", 193)), "open")
        self.assertEqual(dev_job_gates.held_leases(dev_jobs.list_jobs(), dev_job_gates.load()), [newer_hold])
        starts, waits = self.startable()
        self.assertEqual(ids(starts), ["next01"])
        self.assertEqual(waits, {"second": "Blocked: hold01 (#193 closed without merging)",
                                 "later1": "after hold01 (#193 not merged)"})
        (event,) = [e for e in lease_events() if e["trace_id"] == holder["trace_id"]]
        self.assertEqual((event["reason"], event["meta"]["trigger"]), ("release", "closed"))

    def test_delayed_close_blocks_only_dependencies_queued_at_closure(self):
        from datetime import datetime, timezone

        when = datetime(2026, 12, 5, tzinfo=timezone.utc).timestamp()
        dev_jobs.save_job(job("first1", "done", pr_number=193, verdict="approve"))
        dev_jobs.save_job(job("second", after=["first1"]))
        dev_jobs.save_job(job("later1", after=["first1"], created="2026-12-06T01:00:00Z"))
        dev_job_gates.record_pr_states("ra", {193: "open"}, when + 10, None)
        with mock.patch.object(pr_sync, "local_repo", return_value="ra"):
            pr_sync.record_webhook_close("owner/repo", {"number": 193, "at": when}, "t_12345678")
        self.assertEqual(dev_job_gates.pr_status(dev_job_gates.load(), ("ra", 193)), "open")
        dev_job_gates.record_pr_states("ra", {193: "merged"}, when + 20, None)
        starts, waits = self.startable()
        self.assertEqual(ids(starts), ["later1"])
        self.assertEqual(waits["second"], "Blocked: first1 (#193 closed without merging)")

    def test_gate_state_is_outside_queue_glob(self):
        dev_job_gates.record_pr_states("ra", {193: "merged"}, 1, "t_12345678")
        rejected = set()
        self.assertEqual(dev_jobs.list_jobs(rejected=rejected), [])
        self.assertEqual(rejected, set())

    def test_owner_release_does_not_satisfy_explicit_dependency(self):
        holder = self.findings_left()
        dev_jobs.save_job(job("next01", scope=["src/x.py"]))
        dev_jobs.save_job(job("dep001", scope=["docs/**"], after=[holder["id"]]))
        response = support.release_job(holder["id"], "lease", "t_12345678")
        self.assertIn("Lease released", response)
        self.assertEqual(ids(self.startable()[0]), ["next01"])
        self.assertEqual(self.startable()[1]["dep001"], "after hold01 (#193 not merged)")
        self.assertIn("Nothing to release", support.release_job(holder["id"], "lease", "t_12345678"))
        events = [e for e in lease_events() if e["trace_id"] == holder["trace_id"]]
        self.assertEqual(events[-1]["meta"]["trigger"], "owner")

    def test_continuation_takes_over_and_approval_starts_a_new_hold(self):
        holder = self.findings_left()
        new = job("next01", scope=["src/x.py"])
        continuation = job("cont01", continues={"pr": 193}, scope=["docs/**"])
        dev_jobs.save_job(new)
        dev_jobs.save_job(continuation)
        self.assertEqual(ids(self.startable()[0]), ["cont01"])
        dev_jobs.claim(continuation)
        self.assertEqual(continuation["lease"], ["docs/**", "src/**"])
        self.assertEqual(self.startable()[0], [])
        continuation["pr_number"] = holder["pr_number"]
        dev_jobs.finish_job(continuation, "done", "ok", verdict="approve")
        self.assertEqual(self.startable()[0], [])
        self.assertEqual(dev_job_gates.held_leases(dev_jobs.list_jobs(), {}), [continuation])
        support.release_job("cont01", "lease", "t_12345678")
        self.assertEqual(ids(self.startable()[0]), ["next01"])

    def test_continue_by_branch_inherits_its_held_scope(self):
        self.findings_left()
        dev_jobs.save_job(job("hold02", "done", verdict="changes", pr_number=194, scope=["docs/**"]))
        dev_jobs.save_job(job("cont01", continues={"branch": "agent/change"}, scope=["tests/**"]))
        (continuation,) = self.startable()[0]
        dev_jobs.claim(continuation)
        self.assertEqual(continuation["lease"], ["tests/**", "src/**"])

    def test_all_development_results_hold(self):
        for status, verdict, waits in (("failed", "approve", True), ("done", "needs attention", True),
                                       ("done", "approve", True), ("cancelled", "changes", True)):
            with self.subTest(status=status, verdict=verdict):
                dev_jobs.save_job(job("first1", status, pr_number=193, verdict=verdict))
                dev_jobs.save_job(job("second"))
                self.assertEqual(bool(self.startable()[1]), waits)

    def test_dependencies_require_all_merges_and_block_on_close_or_cancel(self):
        dev_jobs.save_job(job("first1", "done", pr_number=193, verdict="approve"))
        dev_jobs.save_job(job("first2", "done", repo="other", pr_number=193, verdict="approve"))
        dep = job("second", after=["first1", "first2"])
        dev_jobs.save_job(dep)
        self.assertIn("Waits: after first1 (#193 not merged)", dev_jobs.describe(dep))
        gh = mock.Mock(unmerged_closure_windows=mock.Mock(return_value=[]))
        gh.get_pr.return_value = {"state": "closed", "merged": True}
        pr_sync.refresh_job_prs("ra", gh, "t_12345678")
        self.assertEqual(self.startable()[1]["second"], "after first2 (#193 not merged)")
        gh.get_pr.return_value = {"state": "closed", "merged": False}
        pr_sync.refresh_job_prs("other", gh, "t_12345678")
        self.assertIn("Blocked: first2 (#193 closed without merging)", dev_jobs.jobs_summary())
        self.assertEqual(self.startable()[0], [])
        dev_jobs.save_job(job("first2", "cancelled", repo="other"))
        self.assertIn("Blocked: first2 cancelled", dev_jobs.describe(dep))
        self.assertIn("Dependencies released", support.release_job("second", "after", "t_12345678"))
        self.assertEqual(ids(self.startable()[0]), ["second"])
        self.assertEqual(dev_jobs.load_job("second"), dep)

    def test_dependency_starts_after_merge(self):
        dev_jobs.save_job(job("first1", "done", pr_number=193, verdict="approve"))
        dev_jobs.save_job(job("second", after=["first1"]))
        gh = mock.Mock(unmerged_closure_windows=mock.Mock(return_value=[]))
        gh.get_pr.return_value = {"state": "closed", "merged": True}
        pr_sync.refresh_job_prs("ra", gh, "t_12345678")
        self.assertEqual(ids(self.startable()[0]), ["second"])

    def test_reopening_and_merging_a_closed_pr_does_not_clear_the_block(self):
        dev_jobs.save_job(job("first1", "done", pr_number=193, verdict="approve"))
        dev_jobs.save_job(job("second", after=["first1"]))
        observed = dev_job_cards.parse_time("2026-12-05T01:30:00Z").timestamp()
        dev_job_gates.record_pr_states("ra", {193: "closed"}, observed, "t_12345678")
        dev_jobs.save_job(job("later1", after=["first1"], created="2026-12-05T01:45:00Z"))
        windows = {193: [("2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z")]}
        dev_job_gates.record_pr_states("ra", {193: "open"}, observed + 3600, "t_12345678", closures=windows)
        dev_job_gates.record_pr_states("ra", {193: "merged"}, observed + 7200, "t_12345678", closures=windows)
        start, waits = self.startable()
        self.assertEqual(start, [])
        self.assertEqual(waits, {jid: "Blocked: first1 (#193 closed without merging)" for jid in ("second", "later1")})
        support.release_job("second", "after", "t_12345678")
        self.assertEqual(ids(self.startable()[0]), ["second"])


class DependencyPollTest(JobsDirTest):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(support.SIGNED_JOBS, clear=True))
        self.clock = self.enterContext(mock.patch.object(dev_job_worker.time, "monotonic", return_value=0))
        self.poll = dev_job_worker.DependencyPoll()
        self.repo = self.enterContext(mock.patch.object(dev_jobs, "github_repo", side_effect=lambda p: f"owner/{p.name}"))
        self.auth = self.enterContext(mock.patch.object(dev_jobs, "GitHubAuth"))
        self.request = self.enterContext(mock.patch.object(github_auth, "github_request", return_value={"state": "open"}))

    def tick(self, now):
        self.clock.return_value = now
        self.poll.tick(dev_jobs.list_jobs())
        if self.poll.thread:
            self.poll.thread.join(2)
            self.assertFalse(self.poll.thread.is_alive())

    def test_only_active_waits_deduplicated_by_repo_and_pr(self):
        for jid, repo, number in (("first1", "ra", 12), ("first2", "ra", 12), ("first3", "other", 12),
                                  ("first4", "ra", 13), ("first5", "other", None)):
            dev_jobs.save_job(job(jid, "done", repo=repo, pr_number=number, verdict="approve"))
        dev_job_gates.record_pr_states("ra", {13: "merged"}, 1, "t_12345678")
        dev_jobs.queue_job(job("wait01", after=["first1", "first3", "first4", "first5"]))
        dev_jobs.queue_job(job("wait02", after=["first1", "first2"]))
        self.tick(30)
        self.tick(59)
        paths = ["/repos/owner/other/pulls/12", "/repos/owner/ra/pulls/12"]
        self.assertEqual([c.args[1] for c in self.request.call_args_list], paths)
        self.tick(60)
        self.assertEqual([c.args[1] for c in self.request.call_args_list], paths * 2)
        self.assertEqual(self.auth.call_count, 2)
        event = support.agent_actions("pr_sync.dependencies")[-1]
        self.assertEqual((event["outcome"], event["meta"]), ("ok", {"prs": 1, "checked": 1}))
        self.assertIn(("inspect_job", event["trace_id"]), support.ROOT_CALLS)

    def test_idle_and_inactive_waits_skip_auth_and_github(self):
        self.tick(30)
        dev_jobs.save_job(job("first1", "failed", pr_number=1))
        dev_jobs.save_job(job("first2", "running", pr_number=2, after=["first1"]))
        dev_jobs.save_job(job("first3", "cancelled", pr_number=3))
        dev_jobs.save_job(job("first4", "done"))
        dev_jobs.save_job(job("first5", "done", pr_number=5))
        dev_jobs.save_job(job("first6", "done", pr_number=6))
        dev_jobs.save_job(job("ended1", "done", after=["first1"]))
        for i, after in enumerate((["first1"], ["first3"], ["first4"], ["first5"], ["first6"], ["absent"])):
            dev_jobs.queue_job(job(f"wait0{i}", after=after))
        support.release_job("wait00", "after", "t_12345678")
        dev_job_gates.record_pr_states("ra", {5: "merged", 6: "closed"}, 1, "t_12345678")
        self.tick(60)
        dev_jobs.save_job(dict(dev_jobs.load_job("wait02"), after=["first1"]))  # changed after signing
        self.tick(90)
        self.assertEqual(support.agent_actions("pr_sync.dependencies")[-1]["reason"], "queue_check_failed")
        self.repo.assert_not_called()
        self.auth.assert_not_called()
        self.request.assert_not_called()

    def test_close_stays_blocked_and_release_stops_reads(self):
        dev_jobs.save_job(job("first1", "done", pr_number=10, verdict="changes"))
        dev_jobs.queue_job(job("wait01", after=["first1"]))
        support.release_job("first1", "lease", "t_12345678")
        self.request.return_value = {"state": "closed", "merged": False}
        self.tick(30)
        self.assertIn("closed without merging", dev_jobs.startable(dev_jobs.list_jobs())[1]["wait01"])
        self.tick(60)
        support.release_job("wait01", "after", "t_12345678")
        self.tick(90)
        self.assertEqual(ids(dev_jobs.startable(dev_jobs.list_jobs())[0]), ["wait01"])
        self.assertEqual(self.request.call_count, 1)
        self.assertEqual(self.auth.call_count, 1)

    def test_failed_lookup_and_rate_limit_retry_without_consuming_the_job(self):
        dev_jobs.save_job(job("first1", "done", pr_number=10))
        dev_jobs.save_job(job("first2", "done", pr_number=11))
        waiter = job("wait03", after=["first1", "first2"])
        dev_jobs.queue_job(waiter)
        self.request.side_effect = [TimeoutError(), {"merged": True}, []]
        self.tick(30)
        self.assertEqual(support.agent_actions("pr_sync.dependencies")[-1]["reason"], "lookup_failed")
        self.assertEqual(dev_job_gates.load()["prs"]["ra"], {"11": "merged"})
        self.clock.return_value = 60
        self.request.side_effect = [github_auth.GitHubRateLimited("limited", {"Retry-After": "65"}),
                                    {"merged": True}, []]
        self.tick(60)
        self.assertEqual(support.agent_actions("pr_sync.dependencies")[-1]["reason"], "rate_limited")
        self.tick(124)
        self.assertEqual(self.request.call_count, 4)
        self.assertEqual(dev_jobs.startable(dev_jobs.list_jobs())[0], [])
        self.tick(125)
        self.assertEqual(dev_jobs.startable(dev_jobs.list_jobs())[0], [waiter])
        self.assertEqual(self.request.call_count, 6)
        self.assertTrue(dev_jobs.root_checked(waiter, None, None))

    def test_owner_release_during_lookup_survives_the_result(self):
        dev_jobs.save_job(job("first1", "done", pr_number=10))
        dev_jobs.queue_job(job("wait01", after=["first1"]))
        entered, finish = threading.Event(), threading.Event()

        def lookup(*args):
            entered.set()
            if not finish.wait(5):
                raise TimeoutError
            return {"state": "closed", "merged": False}

        self.request.side_effect = lookup
        self.clock.return_value = 30
        self.poll.tick(dev_jobs.list_jobs())
        try:
            self.assertTrue(entered.wait(2))
            support.release_job("wait01", "after", "t_12345678")
        finally:
            finish.set()
            self.poll.thread.join(2)
        self.tick(60)
        self.assertEqual(self.request.call_count, 1)
        self.assertEqual(dev_job_gates.load()["prs"]["ra"], {"10": "closed"})
        self.assertEqual(ids(dev_jobs.startable(dev_jobs.list_jobs())[0]), ["wait01"])


class AgentDevScopeTest(JobsDirTest):
    def start(self, *extra):
        (self.tmp / "workspace/ra/.git").mkdir(parents=True, exist_ok=True)
        agent_dev = support.load_tool("agent-dev")
        argv = ["agent-dev", "start", "--repo", "ra", "--profile", "claude-main", "--task", "A change.", *extra]
        with mock.patch.object(agent_dev.job_routes.accounts, "logged_in", lambda *a, **k: True), \
                mock.patch.object(dev_jobs.dev_job_git, "git", return_value="git@github.com:example/ra.git"), \
                mock.patch.object(sys, "argv", argv), mock.patch("builtins.print") as out:
            agent_dev.main()
        return out.call_args[0][0], dev_jobs.list_jobs()[-1]

    def test_scope_is_stored_and_signed(self):
        _, j = self.start("--scope", "host/lib/devjobs/", "--scope", "docs/*.md")
        self.assertEqual(j["scope"], ["docs/*.md", "host/lib/devjobs/**"])
        ok, _, _ = turn_record.check_job(dict(j))
        self.assertTrue(ok)
        changed = dict(j, scope=["docs/x.md"], id="zzzzzz")  # an edited scope: no longer root's record
        changed["signed"] = j["signed"]
        ok, problem, _ = turn_record.check_job(changed)
        self.assertFalse(ok)

    def test_after_is_repeatable_and_signed(self):
        dev_jobs.save_job(job("first1", "done"))
        dev_jobs.save_job(job("first2", "cancelled"))
        line, queued = self.start("--after", "first1", "--after", "first2")
        self.assertEqual(queued["after"], ["first1", "first2"])
        self.assertIn("Blocked: first2 cancelled", line)
        edited = dict(queued, after=["first1"])
        self.assertFalse(turn_record.check_job(edited)[0])
        self.assertTrue(turn_record.check_job(queued)[0])

    def test_unknown_after_is_refused(self):
        with self.assertRaises(SystemExit) as err:
            self.start("--after", "absent")
        self.assertIn("unknown job ID for --after: absent", str(err.exception))
        self.assertEqual(dev_jobs.list_jobs(), [])

    def test_no_scope_is_the_whole_repo(self):
        _, j = self.start()
        self.assertNotIn("scope", j)
        self.assertEqual(leases.scope_of(j), ["**"])

    def test_plain_continuation_uses_held_lease_and_explicit_whole_repo_waits(self):
        dev_jobs.save_job(job("hold01", "done", verdict="changes", pr_number=193, scope=["src/**"],
                              github_repo="example/ra"))
        dev_jobs.save_job(job("hold02", "done", verdict="changes", pr_number=194, scope=["docs/**"]))
        line, continuation = self.start("--continue", "193")
        self.assertIn("starts within seconds", line)
        self.assertNotIn("scope", continuation)
        dev_jobs.claim(continuation)
        self.assertEqual(continuation["lease"], ["src/**"])
        dev_jobs.job_path(continuation["id"]).unlink()
        line, explicit = self.start("--continue", "193", "--scope", "**")
        self.assertEqual(explicit["scope"], ["**"])
        self.assertIn("#194 not merged (held lease)", line)

    def test_after_queued_after_reopen_can_start_after_merge(self):
        dev_jobs.save_job(job("first1", "done", pr_number=193, verdict="approve"))
        observed = dev_job_cards.parse_time("2026-12-05T01:30:00Z").timestamp()
        dev_job_gates.record_pr_states("ra", {193: "closed"}, observed, "t_12345678")
        gh = mock.Mock()
        gh.get_pr.return_value = {"state": "open"}
        gh.unmerged_closure_windows.return_value = [("2026-12-05T01:00:00Z", "2026-12-05T02:00:00Z")]
        new_job = dev_jobs.new_job

        def make_job(*args, **kwargs):
            return dict(new_job(*args, **kwargs), created="2026-12-05T03:00:00Z")

        with mock.patch.object(dev_jobs, "new_job", side_effect=make_job), \
                mock.patch.object(dev_jobs, "github_repo", return_value="owner/repo"), \
                mock.patch.object(dev_jobs, "GitHubAuth"), mock.patch.object(dev_jobs, "GitHub", return_value=gh), \
                mock.patch.object(pr_sync, "time") as clock:
            clock.time.return_value = observed + 7200
            line, queued = self.start("--after", "first1")
            self.assertIn("after first1 (#193 not merged)", line)
            gh.unmerged_closure_windows.assert_called_once_with(193)
            gh.get_pr.return_value = {"state": "closed", "merged": True}
            clock.time.return_value += 3600
            pr_sync.refresh_job_prs("ra", gh, "t_12345678")
        start, waits = dev_jobs.startable(dev_jobs.list_jobs())
        self.assertEqual(ids(start), [queued["id"]])
        self.assertEqual(waits, {})

    def test_start_line_says_why_it_waits(self):
        dev_jobs.save_job(job("run001", "running", lease=["host/**"]))
        line, _ = self.start("--scope", "host/bin/agent-dev")
        self.assertIn("waits: lease overlap with run001 in ra", line)
        line, _ = self.start("--scope", "docs/**")
        self.assertIn("starts within seconds", line)

    def test_bad_scope_is_refused(self):
        with self.assertRaises(SystemExit) as e:
            self.start("--scope", "../elsewhere")
        self.assertIn("leaves the repo", str(e.exception))


class SyncJobScopeTest(JobsDirTest):
    def test_sync_job_gets_the_prs_changed_files(self):
        from devjobs import pr_sync
        card = {"repo": "ra", "base": "main"}
        pr = {"number": 7, "branch": "agent/x-abcdef", "title": "X"}
        with mock.patch.object(pr_sync, "changed_files", return_value={"b.py", "a.py", "w/[id].js"}) as cf, \
                mock.patch.object(pr_sync.accounts, "require_logged_in"):
            j = pr_sync.queue_sync(card, pr, None)
        self.assertEqual(j["scope"], ["a.py", "b.py", "w/[[]id].js"])  # glob characters escaped
        self.assertEqual(cf.call_args[0][1:], ("origin/main", "refs/remotes/origin/agent/x-abcdef"))


class AutoReleaseTest(JobsDirTest):
    """A held lease with no owner decision for dev_jobs_auto_release_minutes is released like a Release tap."""

    def setUp(self):
        super().setUp()
        self.now = dev_job_cards.parse_time("2026-12-05T03:00:00Z").timestamp()

    def hold(self, finished="2026-12-05T00:48:00Z", **kw):
        kw.setdefault("trace_id", "t_0000000000000229")
        holder = job("hold01", "done", verdict="changes", pr_number=229, lease=["src/**"], finished=finished,
                     chat_id=77, **kw)
        dev_jobs.save_job(holder)
        return holder

    def release(self, minutes=120, now=None):
        return dev_job_gates.auto_release(dev_jobs.list_jobs(), minutes, self.now if now is None else now)

    def startable(self):
        return dev_jobs.startable(dev_jobs.list_jobs(), mem_mb=4000, limit=3)

    def release_events(self):
        out = []
        for p in sorted((pathlib.Path(support.TRACES) / "turns").glob("*.jsonl")):
            out += [e for e in map(json.loads, p.read_text().splitlines()) if e.get("action") == "dev_job.release"]
        return out

    def test_default_hour_expires_before_a_late_continuation_claims(self):
        self.assertEqual(leases.auto_release_minutes({"settings": {}}), 60)
        holder = dict(self.hold(), verdict="approve")
        dev_jobs.save_job(holder)
        dev_jobs.save_job(job("cont01", continues={"pr": 229}, created="2026-12-05T01:48:00Z", scope=["docs/**"]))
        deadline = dev_job_cards.parse_time(holder["finished"]).timestamp() + 3600
        self.assertEqual(self.release(60, deadline - 1), [])
        self.assertEqual(ids(self.release(60, deadline)), ["hold01"])
        cont = dev_jobs.load_job("cont01")
        dev_jobs.claim(cont)
        self.assertEqual(cont["lease"], ["docs/**"])

    def test_expiry_releases_files_and_the_waiting_job_starts(self):
        self.hold(trace_id="t_000000000000a229")
        dev_jobs.save_job(job("next01", scope=["src/x.py"]))
        self.assertEqual(self.release(now=self.now - 3 * 3600), [])  # 00:00: still inside the window
        sent, seen = [], {}

        def steps(n, threads):
            seen["running"] = sorted(threads)
            raise Stop

        with mock.patch.object(dev_jobs.dev_chat, "send", lambda tg, chat, text, *a, **k: sent.append((chat, text))), \
                mock.patch.object(dev_job_gates.time, "time", lambda: self.now), \
                mock.patch.object(leases, "legacy_hold_minutes", return_value=120):
            WorkerTest.run_main(self, steps, tg=support.FakeTelegram())
        self.assertEqual(seen["running"], ["next01"])
        self.assertEqual(dev_job_gates.load()["released_leases"], {"hold01": "auto"})
        ((chat, text),) = sent
        self.assertEqual(chat, 77)
        self.assertEqual(text, "🛠 Job hold01 lease released\nPR #229 held its files for 2h, so overlapping jobs "
                               "may start now. The PR may need a Sync later.")
        (event,) = [e for e in lease_events() if e["reason"] == "release" and e["trace_id"] == "t_000000000000a229"]
        self.assertEqual(event["meta"]["trigger"], "auto")
        (tap,) = [e for e in self.release_events() if e["trace_id"] == "t_000000000000a229"]
        self.assertEqual(tap["meta"], {"job_id": "hold01", "kind": "lease", "actor": "auto"})
        self.assertEqual(self.release(), [])  # once

    def test_keep_awake_hold_only_while_a_job_waits(self):
        self.hold()
        wanted = lambda: dev_job_gates.awake_wanted(dev_jobs.list_jobs(), 120, now=self.now - 3600)  # noqa: E731
        self.assertEqual(wanted(), ({}, {}))  # nothing waits
        dev_jobs.save_job(job("free01", scope=["docs/**"]))
        self.assertEqual(wanted(), ({}, {}))  # a job that doesn't overlap
        dev_jobs.save_job(job("next01", scope=["src/x.py"]))
        release_at = dev_job_cards.parse_time("2026-12-05T02:48:00Z").timestamp()
        self.assertEqual(wanted(), ({"pr-229-ra": "lease auto-release for #229"},
                                    {"pr-229-ra": int(release_at) + dev_job_gates.AWAKE_GRACE}))
        # The worker's keep_awake thread writes it through the central API, and drops it after the release.
        holds = self.tmp / "holds"
        import awake_holds
        real_sync, calls = awake_holds.sync, []

        def sync(source, wanted, **kw):
            calls.append(source)
            return real_sync(source, wanted, d=holds, **kw)

        def one_pass():
            stop = mock.Mock(is_set=mock.Mock(side_effect=[False, True]))
            with mock.patch.object(awake_holds, "sync", sync), \
                    mock.patch("devjobs.dev_job_worker.AWAKE"), \
                    mock.patch.object(dev_job_gates.time, "time", lambda: self.now - 3600), \
                    mock.patch.object(leases, "legacy_hold_minutes", return_value=120), \
                    mock.patch.object(dev_jobs, "active_ids", lambda: []):
                from devjobs import dev_job_worker
                dev_job_worker.keep_awake(stop)
            import host_config
            return [(h["source"], h["key"], h["until"]) for h in host_config.awake().holds(str(holds))]

        with mock.patch("time.time", lambda: self.now - 3600):
            self.assertEqual(one_pass(), [("dev-jobs", "pr-229-ra", int(release_at) + dev_job_gates.AWAKE_GRACE)])
            self.assertEqual(self.release(), [dev_jobs.load_job("hold01")])
            self.assertEqual(one_pass(), [])
        self.assertEqual(wanted(), ({}, {}))

    def test_keep_hold_is_never_released_and_holds_nothing(self):
        self.hold(keep_hold=True)
        dev_jobs.save_job(job("next01", scope=["src/x.py"]))
        self.assertEqual(self.release(now=self.now + 30 * 86400), [])
        self.assertEqual(dev_job_gates.awake_wanted(dev_jobs.list_jobs(), 120, now=self.now - 3600), ({}, {}))
        self.assertEqual(self.startable()[1]["next01"], "#229 not merged (held lease)")
        state, jobs = dev_job_gates.load(), dev_jobs.list_jobs()
        self.assertEqual(dev_job_gates.auto_release_line(dev_jobs.load_job("hold01"), jobs, state),
                         "Auto-release: off for this job (--keep-hold)")
        self.assertIn("Keep hold: yes", dev_jobs.describe(dev_jobs.load_job("hold01"), verbose=True))

    def test_owner_action_in_the_window_supersedes_the_timer(self):
        self.hold()
        dev_jobs.save_job(job("next01", scope=["src/x.py"]))
        # A continuation or Sync of the PR queued (or running): no auto-release, no keep-awake hold.
        dev_jobs.save_job(job("cont01", continues={"pr": 229, "branch": "agent/x"}, created="2026-12-05T01:00:00Z"))
        self.assertEqual(self.release(), [])
        self.assertEqual(dev_job_gates.awake_wanted(dev_jobs.list_jobs(), 120, now=self.now - 3600), ({}, {}))
        # Cancelled at 02:30: the old hold stays and a new window starts then.
        cont = dev_jobs.load_job("cont01")
        dev_jobs.save_job(dict(cont, status="cancelled", finished="2026-12-05T02:30:00Z"))
        self.assertEqual(self.release(), [])
        self.assertEqual(ids(self.release(now=self.now + 90 * 60)), ["hold01"])
        # The owner's Release tap within the window: no auto-release or notice afterwards.
        dev_job_gates._path().unlink()
        dev_jobs.job_path("cont01").unlink()
        support.release_job("hold01", "lease", "t_12345678")
        self.assertEqual(self.release(now=self.now + 86400), [])
        self.assertEqual(dev_job_gates.load()["released_leases"], {"hold01": "owner"})
        self.assertEqual([e["meta"].get("actor") for e in self.release_events() if e["trace_id"] == "t_12345678"],
                         [None])

    def test_merge_or_close_in_the_window_needs_no_auto_release(self):
        self.hold()
        dev_job_gates.record_pr_states("ra", {229: "closed"}, self.now - 3600, "t_12345678")
        self.assertEqual(self.release(), [])

    def test_after_dependents_still_wait_for_the_merge(self):
        self.hold()
        dev_jobs.save_job(job("dep001", after=["hold01"], scope=["docs/**"]))
        dev_jobs.save_job(job("cont02", after=["hold01"], continuation_of="other1", scope=["docs/**"]))
        self.assertEqual(ids(self.release()), ["hold01"])
        _, waits = self.startable()
        self.assertEqual(waits, {"dep001": "after hold01 (#229 not merged)", "cont02": "after hold01 (#229 not merged)"})

    def test_zero_disables(self):
        self.hold()
        dev_jobs.save_job(job("next01", scope=["src/x.py"]))
        self.assertEqual(self.release(minutes=0, now=self.now + 30 * 86400), [])
        self.assertEqual(dev_job_gates.awake_wanted(dev_jobs.list_jobs(), 0, now=self.now), ({}, {}))
        with mock.patch.object(host_config_mod(), "settings", lambda cfg=None: {"dev_jobs_auto_release_minutes": "0"}):
            self.assertEqual(leases.legacy_hold_minutes(), 0)
        with mock.patch.object(host_config_mod(), "settings", lambda cfg=None: {}):
            self.assertEqual(leases.legacy_hold_minutes(), 60)

    def test_keep_hold_flag_is_signed_and_inherited_by_continuations(self):
        def start(*extra):
            before = set(ids(dev_jobs.list_jobs()))
            line, _ = AgentDevScopeTest.start(self, *extra)
            (new,) = [j for j in dev_jobs.list_jobs() if j["id"] not in before]
            return line, new
        _, first = start("--keep-hold")
        self.assertTrue(first["keep_hold"])
        self.assertTrue(turn_record.check_job(dict(first))[0])
        self.assertFalse(turn_record.check_job(dict(first, keep_hold=False))[0])
        dev_jobs.save_job(dict(first, status="done", verdict="changes", pr_number=229, github_repo="example/ra",
                               finished="2026-12-05T00:48:00Z"))
        _, cont = start("--continue", "229")
        self.assertTrue(cont["keep_hold"])
        dev_jobs.job_path(cont["id"]).unlink()
        _, cont2 = start("--continue", "229", "--no-keep-hold")
        self.assertNotIn("keep_hold", cont2)
        _, plain = start()
        self.assertNotIn("keep_hold", plain)


def host_config_mod():
    import host_config
    return host_config


class SettingsTest(unittest.TestCase):
    def test_settings(self):
        self.assertEqual(leases.max_parallel({"settings": {}}), 2)
        self.assertEqual(leases.max_parallel({"settings": {"dev_jobs_parallel": "1"}}), 1)
        self.assertEqual(leases.max_parallel({"settings": {"dev_jobs_parallel": "0"}}), 1)
        self.assertEqual(leases.max_parallel({"settings": {"dev_jobs_parallel": "x"}}), 2)
        self.assertEqual(leases.min_free_mb({"settings": {"dev_jobs_min_free_mb": "900"}}), 900)

    def test_mem_available(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "meminfo").write_text("MemTotal: 4000000 kB\nMemAvailable: 1536000 kB\n")
        self.assertEqual(leases.mem_available_mb(tmp / "meminfo"), 1500)
        self.assertIsNone(leases.mem_available_mb(tmp / "missing"))


if __name__ == "__main__":
    unittest.main()
