"""A dev job that waits for the owner's decision survives a worker restart (host/lib/devjobs/dev_job_decision.py
"Worker restart", dev_job_worker.recover_jobs, Runner.resume).

Each test runs a root-signed job until it pauses after review round 2, stops the worker there ("power off": the
jobs directory is put back as it was at that moment) and builds a fresh worker over the saved state:
- (a) the job waits again with the same id, lease, branch, round and root's pause start; no second decision turn
- (b) continue (fix round 2 gets the round-2 findings, then review round 3), accept and stop work as before
- (c) an unsigned or edited decision, or a record edited to another decision state, task, reviewed commit or PR,
  moves nothing on; a saved review edited to "approve" never ends the job approved
- (d) a window that ended while the host was off ends the job with findings left
- (e) a job that had a continue and waited for a slot asks for the decision again
- (f) a missing worktree or a changed PR head fails the job with the reason
- (g) a job interrupted in a dev turn still fails as before
- main() starts the waiting job again before any queued job
- root's side: ra_common/signed.py check_pause/check_resume, `ra-turn pause job` / `resume job`
"""

import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import support

support.stub_boto3()
from devjobs import dev_jobs, dev_job_decision, dev_job_leases, dev_job_routing, dev_job_worker, job_failures  # noqa: E402
import ra_common.activity  # noqa: E402
from ra_common import Refused, signed, turn  # noqa: E402
from test_dev_job_decision import ENV_WITHOUT_KIND, REVIEW_RARE, last_event  # noqa: E402
from test_dev_jobs_sessions import JobHarness, PR_BODY, REVIEW_APPROVE, REVIEW_CHANGES  # noqa: E402

JOB = "rsm001"
KEY = bytes(range(32))
PAUSE = {"job": JOB, "commit": "c" * 40, "pr": 7}  # the runner's `ra-turn pause job` request


class PowerOff(BaseException):
    """The host stops while the job waits (not an Exception: the runner can't catch it)."""


class ResumeTest(JobHarness):
    def setUp(self):
        super().setUp()
        self.heads = iter(f"h{i}" for i in range(50))
        self.dev_heads, self.worktree_branch = [], None
        shutil.rmtree(support.JOB_FAILURES / "spool", ignore_errors=True)
        self.replies = [("dev-1", PR_BODY.format(what="first try")), ("rev-1", REVIEW_CHANGES),
                        ("dev-2", "Fixed.\n\n" + PR_BODY.format(what="fixed")), ("rev-1", REVIEW_RARE)]
        self.enterContext(mock.patch.object(dev_job_decision, "POLL", 0))
        self.final_checks = []
        self.enterContext(mock.patch.object(dev_jobs.Runner, "final_check",
                                            lambda runner: self.final_checks.append(1)))
        for ledger in (support.SIGNED_JOBS, support.PAUSED_JOBS, support.SIGNED_COPIES):
            self.addCleanup(ledger.pop, JOB, None)

    def fake_git(self, cwd, *args, check=True):
        if args == ("symbolic-ref", "--short", "HEAD") and self.worktree_branch:
            return self.worktree_branch
        if args == ("rev-parse", "HEAD") and cwd.name == "dev" and self.dev_heads:
            return self.dev_heads.pop(0)
        return super().fake_git(cwd, *args, check=check)

    def agent_dev(self, *argv):
        tool = support.load_tool("agent-dev")
        with mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                mock.patch.object(sys, "argv", ["agent-dev", *argv]), mock.patch("sys.stdout", io.StringIO()):
            tool.main()

    def spool(self):
        return sorted(p.name for p in job_failures.SPOOL.iterdir()) if job_failures.SPOOL.exists() else []

    def pause_and_power_off(self):
        """A root-signed job runs until it waits for the decision; the host stops. -> the saved record."""
        job = {"id": JOB, "agent": "claude", "repo": "r", "task": "Make the loop count right.",
               "status": "queued", "created": dev_jobs.now_iso()}
        dev_jobs.queue_job(job)
        self.assertTrue(dev_jobs.root_checked(job, None, None))
        snapshot = self.tmp / "at-power-off"

        def sleep(_):
            shutil.copytree(dev_jobs.JOBS_DIR, snapshot)
            raise PowerOff
        with mock.patch.object(dev_job_decision.time, "sleep", sleep), \
                mock.patch.object(dev_jobs.subprocess, "Popen", self.popen(self)), self.assertRaises(PowerOff):
            dev_jobs.run_job(job, None, None)
        shutil.rmtree(dev_jobs.JOBS_DIR)
        shutil.copytree(snapshot, dev_jobs.JOBS_DIR)
        (dev_jobs.WORKTREES / JOB / "dev").mkdir(parents=True, exist_ok=True)
        self.paused_calls = len(self.calls)
        self.assertEqual(self.paused_calls, 4)
        saved = dev_jobs.load_job(JOB)
        self.assertEqual((saved["status"], saved["decision"]["state"]), ("running", "waiting"))
        self.worktree_branch, self.dev_heads = saved["branch"], [saved["review_commit"]]
        return saved

    def restart(self, sleep=None):
        """A fresh worker: recover_jobs, then the resumed job's thread (run here). -> (recovered, final record)."""
        support.ROOT_CALLS.clear()
        recovered = dev_job_worker.recover_jobs(dev_jobs.list_jobs(), None, None)
        for job, since in recovered:
            with mock.patch.object(dev_job_decision.time, "sleep", sleep or self.fail_on_sleep), \
                    mock.patch.object(dev_jobs.subprocess, "Popen", self.popen(self)):
                dev_jobs.run_job(job, None, None, resume=since)
        return recovered, dev_jobs.load_job(JOB)

    def fail_on_sleep(self, _):
        raise AssertionError("the job shouldn't wait")

    def decide(self, choice, seen=None):
        def sleep(_):
            if seen is not None:
                seen.append(dev_jobs.load_job(JOB))
            self.agent_dev("decide", JOB, choice)
        return sleep

    def log(self):
        return (dev_jobs.JOBS_DIR / f"{JOB}.log").read_text()

    def decisions(self):
        trace_id = dev_jobs.load_job(JOB)["trace_id"]  # this test's job only
        return [(e["outcome"], e.get("reason")) for e in support.agent_actions("dev_job.decision")
                if e["trace_id"] == trace_id]

    # (a)
    def test_a_waiting_job_waits_again_after_a_restart(self):
        before = self.pause_and_power_off()
        spool = self.spool()
        seen = []
        recovered, job = self.restart(self.decide("stop", seen))
        ((again, since),) = recovered
        self.assertEqual(since, support.PAUSED_JOBS[JOB]["since"])
        (waiting,) = seen
        for key in ("id", "lease", "branch", "round", "trace_id", "signed", "review_commit"):
            self.assertEqual(waiting[key], before[key], key)
        self.assertEqual((waiting["status"], waiting["decision"]["state"]), ("running", "waiting"))
        self.assertEqual(waiting["decision"]["since_epoch"], before["decision"]["since_epoch"])
        self.assertTrue(dev_job_leases.needs_decision(waiting))
        self.assertEqual(self.spool(), spool, "no second decision turn")
        self.assertIn("still waits for a decision", self.log())
        self.assertEqual(self.log().count("review 2 has findings"), 1, "the question isn't asked again")
        verbs = [verb for verb, _ in support.ROOT_CALLS]
        self.assertIn("resume_job", verbs)
        self.assertNotIn("pause_job", verbs, "the window keeps its original start")
        self.assertIn(("ok", "resume"), self.decisions())
        self.assertEqual((job["status"], job["verdict"], job["decision"]["state"]), ("done", "changes", "stop"))
        self.assertFalse(dev_job_decision.pause_path(JOB).exists())

    # (b)
    def test_continue_runs_fix_round_two_with_the_round_two_findings(self):
        self.pause_and_power_off()
        self.replies += [("dev-3", "Fixed again.\n\n" + PR_BODY.format(what="again")), ("rev-1", REVIEW_APPROVE)]
        _, job = self.restart(self.decide("continue"))
        self.assertEqual((job["status"], job["verdict"], job["round"]), ("done", "approve", 3))
        self.assertEqual(len(self.calls), 6)
        fix = self.calls[4][1]
        self.assertIn("fix round 2", fix)
        self.assertIn("loop ends early", fix, "the round-2 findings saved at the pause")
        self.assertIn("Make the loop count right.", fix)
        self.assertIn("fixed", fix, "the last dev summary")
        self.assertIn("Review round 3", self.calls[5][1])
        self.assertEqual(self.final_checks, [1])

    def test_accept_ends_accepted(self):
        self.pause_and_power_off()
        _, job = self.restart(self.decide("accept"))
        self.assertEqual((job["status"], job["verdict"], len(self.calls)), ("done", "accepted", 4))
        self.assertEqual(self.final_checks, [1])

    def test_stop_ends_with_findings_left(self):
        self.pause_and_power_off()
        _, job = self.restart(self.decide("stop"))
        self.assertEqual((job["status"], job["verdict"], len(self.calls), self.final_checks),
                         ("done", "changes", 4, []))

    def test_a_saved_review_edited_to_approve_never_ends_approved(self):
        for name, sleep in (("stop", self.decide("stop")), ("timeout", None)):
            with self.subTest(name):
                self.pause_and_power_off()
                path = dev_job_decision.pause_path(JOB)
                saved = json.loads(path.read_text())
                saved["result"]["verdict"] = "approve"
                path.write_text(json.dumps(saved))
                _, job = self.restart(sleep)
                self.assertEqual((job["status"], job["verdict"]), ("failed", "changes"))
                self.assertIn("saved review", job["error"])
                self.assertEqual(self.final_checks, [])
                self.tearDown_job()
        # Even if the file got past load_pause, the resumed round's verdict stays "changes".
        self.pause_and_power_off()
        support.PAUSED_JOBS[JOB]["since"] -= dev_job_decision.TIMEOUT + 60
        real = dev_job_decision.load_pause

        def approved(jid):
            saved = real(jid)
            return dict(saved, result=dict(saved["result"], verdict="approve"))
        with mock.patch.object(dev_job_decision, "load_pause", approved):
            _, job = self.restart()
        self.assertEqual((job["status"], job["verdict"], self.final_checks), ("done", "changes", []))

    def test_a_decision_made_while_the_worker_was_down_counts(self):
        self.pause_and_power_off()
        self.agent_dev("decide", JOB, "stop")
        _, job = self.restart()
        self.assertEqual((job["status"], job["decision"]["state"]), ("done", "stop"))

    # (c)
    def test_unsigned_or_edited_decisions_are_refused(self):
        self.pause_and_power_off()
        count = [0]
        path = dev_job_decision.decision_path(JOB)

        def sleep(_):
            count[0] += 1
            if count[0] == 1:
                path.write_text(json.dumps({"job": JOB, "choice": "continue"}))
            elif count[0] == 2:
                stamp = signed.sign_decision(support.SIGN_KEY, {"job": JOB, "choice": "stop"}, None, time.time())
                path.write_text(json.dumps(dict(stamp, choice="continue")))
            elif count[0] == 3:
                self.assertEqual(len(self.calls), self.paused_calls, "nothing moved on")
                self.assertEqual(dev_jobs.load_job(JOB)["decision"]["state"], "waiting")
                self.agent_dev("decide", JOB, "stop")
        _, job = self.restart(sleep)
        self.assertEqual((job["decision"]["state"], len(self.calls)), ("stop", self.paused_calls))
        self.assertEqual(self.decisions().count(("refused", "root_refused")), 2)

    def edit_record(self, **changes):
        job = dev_jobs.load_job(JOB)
        job.update(changes)
        dev_jobs.save_job(job)

    def test_a_record_edited_to_another_decision_state_fails(self):
        for state in ("accept", "continue"):
            with self.subTest(state=state):
                before = self.pause_and_power_off()
                self.edit_record(decision=dict(before["decision"], state=state))
                recovered, job = self.restart()
                self.assertEqual(recovered, [])
                self.assertEqual((job["status"], job["error"]), ("failed", "the job worker restarted mid-job"))
                self.assertEqual(len(self.calls), self.paused_calls)
                self.tearDown_job()

    def tearDown_job(self):
        for ledger in (support.SIGNED_JOBS, support.PAUSED_JOBS, support.SIGNED_COPIES):
            ledger.pop(JOB, None)
        shutil.rmtree(self.tmp / "at-power-off")
        self.calls.clear()
        self.replies = self.replies[:4]

    def test_an_edited_task_or_a_pause_root_never_saw_fails(self):
        cases = (("task", lambda: self.edit_record(task="Something else."), "task"),
                 ("pause", lambda: support.PAUSED_JOBS.pop(JOB), "no record of this job pausing"),
                 ("branch", lambda: self.edit_record(branch="agent/other-rsm001"), "branch"),
                 ("commit", lambda: self.edit_record(review_commit="h40"), "reviewed commit or PR"),
                 ("pr", lambda: self.edit_record(pr_number=999), "reviewed commit or PR"))
        for name, edit, reason in cases:
            with self.subTest(name):
                self.pause_and_power_off()
                edit()
                recovered, job = self.restart()
                self.assertEqual(recovered, [])
                self.assertEqual(job["status"], "failed")
                self.assertIn("root refused to let it wait again", job["error"])
                self.assertIn(reason, job["error"])
                self.assertIn(("refused", "root_refused"), self.decisions())
                self.tearDown_job()

    # (d)
    def test_a_window_that_ended_while_the_host_was_off_ends_with_findings_left(self):
        self.pause_and_power_off()
        support.PAUSED_JOBS[JOB]["since"] -= dev_job_decision.TIMEOUT + 60  # root's clock: the pause began 24 h ago
        _, job = self.restart()
        self.assertEqual((job["status"], job["verdict"], job["decision"]["state"]), ("done", "changes", "timeout"))
        self.assertEqual(len(self.calls), self.paused_calls)
        self.assertNotIn("still waits", self.log())
        self.assertIn("done with findings", self.log())
        self.assertIn(("ok", "timeout"), self.decisions())

    # (e)
    def test_a_job_waiting_for_a_slot_asks_for_the_decision_again(self):
        before = self.pause_and_power_off()
        self.edit_record(decision=dict(before["decision"], state="slot_wait"))
        seen = []

        def sleep(_):
            seen.append(dev_jobs.load_job(JOB))
            self.assertEqual(len(self.calls), self.paused_calls, "no fix turn without a new decision")
            self.agent_dev("decide", JOB, "stop")
        _, job = self.restart(sleep)
        self.assertEqual(seen[0]["decision"]["state"], "waiting")
        self.assertIn("needs your decision again", self.log())
        self.assertEqual((job["status"], job["decision"]["state"]), ("done", "stop"))

    # (f)
    def test_a_missing_worktree_fails_the_job(self):
        self.pause_and_power_off()
        shutil.rmtree(dev_jobs.WORKTREES / JOB / "dev")
        _, job = self.restart()
        self.assertEqual((job["status"], job["error"]), ("failed", "The job's worktree is gone."))
        self.assertIn(("refused", "worktree_missing"), self.decisions())

    def test_a_worktree_off_the_reviewed_commit_fails_the_job(self):
        self.pause_and_power_off()
        self.dev_heads = ["somewhere-else"]
        _, job = self.restart()
        self.assertEqual((job["status"], job["error"]), ("failed", "The job's worktree moved off the reviewed commit."))

    def test_a_changed_pr_head_fails_the_job(self):
        self.pause_and_power_off()
        self.edit_record(pr_number=7, pr_url="https://github.com/owner/repo/pull/7")
        support.PAUSED_JOBS[JOB]["pr"] = 7  # as if the runner had told root about PR 7 at the pause
        test = self

        class Auth:
            mode = "token"

            def __init__(self, repo, note):
                pass

        class GitHub:
            def __init__(self, auth, repo):
                self.repo = repo

            def get_pr(self, number):
                test.assertEqual(number, 7)
                return {"number": 7, "state": "open", "base": {"ref": "main"}, "head": {"sha": "pushed-later"}}

            def comment(self, *a, **k):
                pass

            def update_pr_body(self, *a, **k):
                pass
        with mock.patch.object(dev_jobs, "GitHubAuth", Auth), mock.patch.object(dev_jobs, "GitHub", GitHub):
            _, job = self.restart()
        self.assertEqual(job["status"], "failed")
        self.assertIn("PR #7 has a new head", job["error"])
        self.assertEqual(len(self.calls), self.paused_calls)

    # (g)
    def test_a_job_interrupted_in_a_dev_turn_still_fails(self):
        job = {"id": JOB, "agent": "claude", "repo": "r", "task": "T", "status": "queued", "created": dev_jobs.now_iso()}
        dev_jobs.queue_job(job)
        job.update(status="running", started=dev_jobs.now_iso(), lease=["**"])
        dev_jobs.save_job(job)
        recovered, job = self.restart()
        self.assertEqual(recovered, [])
        self.assertEqual((job["status"], job["error"]), ("failed", "the job worker restarted mid-job"))

    def test_main_starts_the_waiting_job_before_queued_jobs(self):
        self.pause_and_power_off()
        dev_jobs.save_job({"id": "queued", "repo": "other", "task": "T", "status": "queued",
                           "created": dev_jobs.now_iso()})
        started = []

        class Stop(Exception):
            pass

        def spawn(job, tg, chat, resume=None):
            started.append((job["id"], resume))
            if len(started) == 2:
                raise Stop
            return mock.Mock(is_alive=lambda: True)
        with mock.patch.object(dev_jobs, "spawn", spawn), \
                mock.patch.object(dev_jobs, "notice_channel", lambda: (None, None)), \
                mock.patch.object(dev_jobs, "code_hash", lambda: "same"), \
                mock.patch.object(dev_jobs, "root_checked", lambda *a: True), \
                mock.patch.object(dev_job_leases, "START_GAP", 0), \
                mock.patch.object(dev_job_leases, "mem_available_mb", lambda path=None: 9999), \
                mock.patch("devjobs.dev_job_worker.keep_awake"), self.assertRaises(Stop):
            dev_jobs.main()
        self.assertEqual(started, [(JOB, support.PAUSED_JOBS[JOB]["since"]), ("queued", None)])


class RestoreRouteTest(unittest.TestCase):
    """A resumed routed job keeps the login its first turn picked, taken from the signed launch order again."""

    def runner(self, **job):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        self.enterContext(mock.patch.object(dev_jobs, "JOBS_DIR", dev_jobs.pathlib.Path(tmp)))
        runner = dev_jobs.Runner(dict({"id": JOB, "repo": "r", "task": "T", "agent": "claude", "route_id": "p1",
                                       "review_session": "rev-1"}, **job), None, None)
        self.addCleanup(runner.logf.close)
        return runner

    def sel(self, cid):
        return mock.Mock(agent="codex", account="alt", candidate=mock.Mock(id=cid),
                         settings=mock.Mock(effective_alias="m"), destination=mock.Mock(review_model="r"))

    def test_the_picked_login_is_restored(self):
        runner = self.runner(run_profile_id="p2")
        with mock.patch.object(dev_job_routing.route_dispatch, "saved", return_value=(self.sel("p1"), self.sel("p2"))):
            runner.restore_route()
        self.assertEqual((runner.agent, runner.account, runner.route_id, runner.model, runner.review_model,
                          runner.route_pending, runner.review_session), ("codex", "alt", "p2", "m", "r", False, "rev-1"))

    def test_a_login_outside_the_order_picks_again(self):
        runner = self.runner(run_profile_id="elsewhere")
        with mock.patch.object(dev_job_routing.route_dispatch, "saved", return_value=(self.sel("p1"),)):
            runner.restore_route()
        self.assertEqual((runner.agent, runner.route_pending, runner.review_session), ("claude", True, None))


class RootSideTest(unittest.TestCase):
    """ra_common.signed check_pause / check_resume, and `sudo ra-turn pause|resume job` as root."""

    def job(self, **changes):
        job = {"id": JOB, "repo": "r", "task": "T", "title": None, "agent": "claude", "status": "queued"}
        job["signed"] = signed.sign_job(KEY, job, None, 1000)
        kept = signed.kept_copy(job, job["signed"]["iat"])
        job.update(status="running", branch=signed.job_branch(job), lease=["**"], **changes)
        return job, kept

    def test_check_pause_once_for_a_job_that_ran(self):
        req = {"job": JOB, "commit": "a" * 40, "pr": 7}
        self.assertEqual(signed.check_pause(req, {JOB: 1}, {}), (JOB, {"commit": "a" * 40, "pr": 7}))
        self.assertEqual(signed.check_pause(dict(req, pr=None), {JOB: 1}, {})[1]["pr"], None)
        for req, checked, paused in ((req, {}, {}), (req, {JOB: 1}, {JOB: {"since": 5}}),
                                     (dict(req, job="BAD"), {JOB: 1}, {}), (dict(req, since=1), {JOB: 1}, {}),
                                     ({"job": JOB}, {JOB: 1}, {}), (dict(req, commit="../x"), {JOB: 1}, {}),
                                     (dict(req, commit=None), {JOB: 1}, {}), (dict(req, pr=0), {JOB: 1}, {}),
                                     (dict(req, pr="7"), {JOB: 1}, {}), (dict(req, pr=True), {JOB: 1}, {})):
            with self.assertRaises(Refused):
                signed.check_pause(req, checked, paused)

    def test_check_resume(self):
        job, kept = self.job(review_commit="c" * 40, pr_number=7)
        p = {JOB: {"since": 77, "commit": "c" * 40, "pr": 7}}
        body, since = signed.check_resume(KEY, kept, job, {JOB: 1}, p)
        self.assertEqual((body["task"], since), ("T", 77))
        bad = [(dict(job, task="Other"), kept, {JOB: 1}, p),
               (job, kept, {}, p),
               (job, kept, {JOB: 1}, {}),
               (job, kept, {JOB: 1}, {JOB: 77}),
               (dict(job, review_commit="d" * 40), kept, {JOB: 1}, p),
               (dict(job, pr_number=8), kept, {JOB: 1}, p),
               (dict(job, pr_number=None), kept, {JOB: 1}, p),
               (dict(job, branch="agent/x-rsm001"), kept, {JOB: 1}, p),
               (dict(job, signed=dict(job["signed"], sig="0" * 64)), kept, {JOB: 1}, p),
               (job, dict(kept, iat=5), {JOB: 1}, p),
               (job, {"iat": 1000, "job": dict(kept["job"], task="Other")}, {JOB: 1}, p)]
        for i, (j, k, checked, paused) in enumerate(bad):
            with self.subTest(i), self.assertRaises(Refused):
                signed.check_resume(KEY, k, j, checked, paused)
        cont, kept = self.job(review_commit="c" * 40, pr_number=7)
        kept["job"]["continues"] = {"pr": 3}
        with self.assertRaises(Refused):
            signed.check_resume(KEY, kept, dict(cont, continues={"pr": 3}), {JOB: 1}, p)


class RaTurnPauseResumeTest(unittest.TestCase):
    def setUp(self):
        self.rt = support.load_tool("ra-turn")
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        path = os.path.join(self.tmp, "approval.key")
        with open(path, "w") as f:
            f.write(KEY.hex() + "\n")
        os.chmod(path, 0o600)
        kept = os.path.join(self.tmp, "kept")
        for k, v in {"SECRETS_DIR": self.tmp, "KEY_FILE": path, "CHECKED_LOCK": os.path.join(self.tmp, "c.lock"),
                     "CHECKED_FILE": os.path.join(self.tmp, "checked.json"), "KEPT_DIR": kept,
                     "PAUSED_FILE": os.path.join(self.tmp, "paused.json")}.items():
            self.enterContext(mock.patch.object(self.rt, k, v))
        self.enterContext(mock.patch.object(self.rt.files, "is_root", lambda: True))
        self.now = int(time.time())

    def ra_turn(self, argv, obj, cgroup=None, main_pid=None):
        with mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                mock.patch.object(turn, "proc_cgroup", lambda pid, proc=None: cgroup), \
                mock.patch.object(turn, "unit_main_pid", lambda unit: main_pid), \
                mock.patch.object(turn, "sudo_caller", lambda: 4242), \
                mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("sys.stderr", io.StringIO()) as err:
            code = self.rt.main(argv, stdin=io.BytesIO(json.dumps(obj).encode()), now=self.now)
        return code, out.getvalue(), err.getvalue()

    def test_pause_then_resume(self):
        job = {"id": JOB, "repo": "r", "task": "T", "agent": "claude", "status": "queued"}
        code, out, _ = self.ra_turn(["sign", "job"], job)
        self.assertEqual(code, 0)
        job["signed"] = json.loads(out)
        code, _, err = self.ra_turn(["pause", "job"], PAUSE, cgroup=self.rt.JOBS_CGROUP)
        self.assertEqual(code, 3)
        self.assertIn("never ran", err)
        code, _, _ = self.ra_turn(["check", "job"], job, cgroup=self.rt.JOBS_CGROUP)
        self.assertEqual(code, 0)
        code, _, err = self.ra_turn(["pause", "job"], PAUSE)
        self.assertEqual(code, 3)
        self.assertIn("only the dev-job runner", err)
        code, out, _ = self.ra_turn(["pause", "job"], PAUSE, cgroup=self.rt.JOBS_CGROUP)
        self.assertEqual((code, json.loads(out)), (0, {"job": JOB, "since": self.now}))
        code, _, err = self.ra_turn(["pause", "job"], PAUSE, cgroup=self.rt.JOBS_CGROUP)
        self.assertEqual(code, 3)
        self.assertIn("pauses once", err)
        running = dict(job, status="running", branch=signed.job_branch(job), lease=["**"],
                       decision={"state": "waiting"}, review_commit="c" * 40, pr_number=7)
        code, _, err = self.ra_turn(["resume", "job"], running, cgroup=self.rt.JOBS_CGROUP)
        self.assertEqual(code, 3)
        self.assertIn("only the dev-job worker", err)
        self.now += 3600
        code, out, _ = self.ra_turn(["resume", "job"], running, main_pid=4242)
        self.assertEqual(code, 0)
        answer = json.loads(out)
        self.assertEqual((answer["since"], answer["job"]["task"]), (self.now - 3600, "T"))
        code, _, err = self.ra_turn(["resume", "job"], dict(running, pr_number=8), main_pid=4242)
        self.assertEqual(code, 3)
        self.assertIn("reviewed commit or PR", err)
        code, _, err = self.ra_turn(["resume", "job"], dict(running, task="Other"), main_pid=4242)
        self.assertEqual(code, 3)
        self.assertIn("task", err)
        act = last_event(ra_common.activity.ACTIVITY_DIR)
        self.assertEqual((act["source"], act["action"], act["outcome"], act["request_id"]), ("job", "run", "refused", JOB))


if __name__ == "__main__":
    unittest.main()
