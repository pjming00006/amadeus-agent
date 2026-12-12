"""Owner decisions for finished dev jobs, from signed submission to scheduling and chat."""

import glob
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import support
from support import FakeGitHub, live_turn

support.stub_boto3()
from chat import dev_chat  # noqa: E402
from devjobs import dev_jobs, dev_job_decision, dev_job_gates, dev_job_steps, dev_job_sync, dev_job_worker, job_failures  # noqa: E402
import ra_common.activity  # noqa: E402
from ra_common import Refused, signed, turn  # noqa: E402
from test_dev_jobs_sessions import FakeAuth, JobHarness, PR_BODY, REVIEW_CHANGES  # noqa: E402
from test_job_failures import OWNER, BridgeBase, failed_job  # noqa: E402

JOB = "abcdef"
KEY = bytes(range(32))
CHECKED_HEAD = "f" * 40
ENV_WITHOUT_KIND = {k: v for k, v in os.environ.items() if k != "RA_TASK_KIND"}
REVIEW_RARE = ('```json\n{"verdict": "changes", "summary": "Still one bug.", "findings": [{"file": "host/x.py", '
               '"line": 9, "severity": "major", "trigger": "rare", "rule": "R7", "issue": "loop ends early"}]}\n```')


def last_event(directory):
    files = sorted(glob.glob(os.path.join(directory, "*.jsonl")))
    return json.loads(pathlib.Path(files[-1]).read_text().splitlines()[-1]) if files else None


def agent_dev(*argv):
    tool = support.load_tool("agent-dev")
    with mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
            mock.patch.object(sys, "argv", ["agent-dev", *argv]), mock.patch("sys.stdout", io.StringIO()) as out:
        tool.main()
    return out.getvalue()


class DecisionAuth(FakeAuth):
    def __init__(self, repo, note):
        self.mode = "pat"


class DecisionLifecycleTest(JobHarness):
    def setUp(self):
        super().setUp()
        self.heads = iter(f"h{i}" for i in range(50))
        self.remote_head = "review-head"
        self.accept_head = None
        self.pushes = []
        self.spool = self.tmp / "spool"
        self.enterContext(mock.patch.object(job_failures, "SPOOL", self.spool))
        self.enterContext(mock.patch.object(dev_jobs, "GitHubAuth", DecisionAuth))
        self.enterContext(mock.patch.object(dev_jobs, "GitHub", FakeGitHub))
        self.enterContext(mock.patch.object(FakeGitHub, "head_sha", staticmethod(lambda _: "review-head")))
        self.enterContext(mock.patch.object(dev_jobs, "merge_conflicts", return_value=[]))
        self.enterContext(mock.patch.object(dev_job_steps, "merge_conflicts", return_value=[]))
        self.replies = [("dev-1", PR_BODY.format(what="first try")), ("rev-1", REVIEW_CHANGES),
                        ("dev-2", PR_BODY.format(what="fixed")), ("rev-1", REVIEW_RARE)]

    def fake_git(self, cwd, *args, check=True):
        if args[:3] == ("rev-parse", "--verify", "--quiet") and args[3].startswith("refs/heads/"):
            return ""
        if args[:3] == ("rev-parse", "--verify", "--quiet") or (
                args[:1] == ("rev-parse",) and args[1].startswith("refs/remotes/origin/")):
            return self.remote_head
        if args == ("rev-parse", "HEAD") and self.accept_head is not None:
            return self.accept_head
        if args[:1] == ("push",) and self.accept_head is not None:
            self.remote_head = self.accept_head
            self.pushes.append(args)
        return super().fake_git(cwd, *args, check=check)

    def run_saved(self, job):
        with mock.patch.object(dev_jobs.subprocess, "Popen", self.popen(self)):
            worker = dev_job_worker.spawn(job, None, None)
            worker.join(5)
            self.assertFalse(worker.is_alive(), "decisions don't keep a worker thread")
        saved = dev_jobs.load_job(job["id"])
        self.assertNotIn(job["id"], dev_jobs.active_ids())
        self.assertNotEqual(saved["status"], "failed", saved.get("error"))
        return saved

    def early(self, **updates):
        job = {"id": JOB, "repo": "r", "agent": "claude", "task": "Fix the loop.", "status": "queued",
               "created": dev_jobs.now_iso(), "scope": ["host/**"]}
        saved = self.run_saved(dict(job, **updates))
        self.assertEqual((saved["status"], saved["verdict"], saved["decision"]["kind"]), ("done", "needs_decision", "early"))
        return saved

    def select(self, job, choice):
        self.assertIn(f"Decision for job {job['id']}: {choice}", agent_dev("decide", job["id"], choice))
        return dev_job_decision.apply_submission(job["id"])[0]

    def test_early_finishes_keeps_the_lease_and_persists_each_review(self):
        before = self.early()
        d = before["decision"]
        self.assertEqual((d["state"], d["round"]), ("waiting", 2))
        self.assertEqual(d["findings"], ["major · rare · R7 · host/x.py:9: loop ends early"])
        self.assertEqual([r["round"] for r in d["history"]], [1, 2])
        self.assertNotEqual(d["history"][0]["findings"], d["findings"])
        self.assertEqual(d["history"][1]["findings"], d["findings"])
        self.assertEqual(dev_jobs.running_jobs(dev_jobs.list_jobs()), [])
        self.assertEqual(dev_job_gates.held_leases(dev_jobs.list_jobs(), {}), [before])
        self.assertIn("needs decision (early) · waiting 0h 0m", agent_dev("show", JOB))
        self.assertIn("needs decision (early)", agent_dev("list"))
        (entry,) = self.spool.glob("*.decide.json")
        self.assertEqual(json.loads(entry.read_text())["kind"], "early")
        self.assertIn("continue, accept or stop", (self.tmp / f"jobs/{JOB}.log").read_text())
        # A worker restart doesn't recover a finished job as interrupted or touch its decision.
        with mock.patch.object(dev_job_worker.turn_record, "migrate_job", return_value=None):
            dev_job_worker.recover_jobs(dev_jobs.list_jobs(), None, None)
        self.assertEqual(dev_jobs.load_job(JOB), before)
        event = support.agent_actions("dev_job.decision")[-1]
        self.assertEqual((event["reason"], event["meta"]["kind"], event["meta"]["round"]), ("waiting", "early", 2))

    def test_continue_queues_one_fix_and_review_then_final_choices(self):
        parent = self.early()
        pr = dict(FakeGitHub.last.created_prs[7], body=PR_BODY.format(what="the earlier change"))
        dev_jobs.save_job({"id": "normal", "status": "queued", "repo": "r", "created": "2020-01-01T00:00:00Z"})
        source = self.select(parent, "continue")
        child = dev_jobs.load_job(source["decision"]["continuation_id"])
        self.assertEqual((child["max_rounds"], child["continues"], child["scope"]),
                         (1, {"pr": 7, "branch": parent["branch"]}, parent["lease"]))
        self.assertEqual(dev_jobs.next_job(dev_jobs.list_jobs())["id"], child["id"])
        with self.assertRaisesRegex(SystemExit, f"decide on the newer job {child['id']}"):
            agent_dev("decide", JOB, "stop")
        self.replies += [("dev-3", PR_BODY.format(what="new fix")), ("rev-2", REVIEW_RARE)]
        self.heads = iter(["review-head", "review-head", "next-head"])
        with mock.patch.object(FakeGitHub, "prs", {7: pr}), \
                mock.patch.object(dev_jobs, "git", side_effect=lambda cwd, *args, **kw:
                                  "" if args[:1] == ("rev-list",) else self.fake_git(cwd, *args, **kw)):
            final = self.run_saved(child)
        self.assertIn("loop ends early", self.calls[4][1])
        self.assertIn("Review round 1 of 1", self.calls[5][1])
        self.assertEqual(len(self.calls), 6)
        self.assertEqual((final["round"], final["decision"]["kind"]), (1, "final"))
        more = self.select(final, "more3")
        self.assertEqual(dev_jobs.load_job(more["decision"]["continuation_id"])["max_rounds"], 3)

    def final(self, **updates):
        parent = self.early()
        pr = FakeGitHub.last.created_prs[7]
        child = dev_jobs.new_job("r", parent["task"], "", "claude", "main",
                                 continues={"branch": parent["branch"], "pr": 7}, scope=["host/**"], **updates)
        self.replies += [("rev-2", REVIEW_RARE), ("dev-3", PR_BODY.format(what="try again")), ("rev-2", REVIEW_RARE),
                         ("dev-4", PR_BODY.format(what="try again")), ("rev-2", REVIEW_RARE)]
        with mock.patch.object(FakeGitHub, "prs", {7: pr}):
            final = self.run_saved(child)
        self.assertEqual((final["status"], final["verdict"], final["round"], final["decision"]["kind"]),
                         ("done", "needs_decision", 3, "final"))
        return final

    def test_continuation_ending_round_three_has_a_final_decision(self):
        final = self.final()
        self.assertEqual([r["round"] for r in final["decision"]["history"]], [1, 2, 3])
        self.assertIn("more3, more1 or release", (self.tmp / f"jobs/{final['id']}.log").read_text())
        entry, = self.spool.glob(f"*-{final['id']}.decide.json")
        self.assertEqual(json.loads(entry.read_text())["kind"], "final")
        selected = self.select(final, "more1")
        self.assertEqual(dev_jobs.load_job(selected["decision"]["continuation_id"])["max_rounds"], 1)

    def worker_claim(self):
        spawn = mock.Mock(side_effect=StopIteration)
        with mock.patch.object(dev_jobs, "spawn", spawn), \
                mock.patch.object(dev_jobs, "notice_channel", return_value=(None, None)), \
                mock.patch.object(dev_jobs.leases, "mem_available_mb", return_value=8192), \
                mock.patch.object(dev_job_worker, "keep_awake"), \
                self.assertRaises(StopIteration):
            dev_job_worker.main()
        return spawn.call_args.args[0]

    def normal_job(self):
        other = dev_jobs.new_job("r", "Overlapping edit", "", "claude", "main", scope=["host/**"])
        dev_jobs.queue_job(other)
        return other

    def test_four_hour_timeout_unblocks_files_even_with_keep_hold_and_stays_decidable(self):
        final = self.final(keep_hold=True)
        other = self.normal_job()
        self.assertEqual(dev_jobs.startable(dev_jobs.list_jobs())[0], [])
        deadline = dev_job_decision.deadline(final)
        with mock.patch.object(time, "time", return_value=deadline + 10):
            self.assertEqual(self.worker_claim()["id"], other["id"])
            self.assertIn("needs decision · files released", agent_dev("show", final["id"]))
            expired = dev_jobs.load_job(final["id"])
            self.assertEqual(expired["decision"]["state"], "timeout")
            self.assertEqual(support.agent_actions("dev_job.decision")[-1]["reason"], "timeout")
            result = self.select(expired, "more1")
        self.assertEqual(dev_jobs.load_job(result["decision"]["continuation_id"])["max_rounds"], 1)
        self.assertEqual(dev_job_gates.held_leases(dev_jobs.list_jobs(), {}), [])

    def test_worker_respects_verified_submission_time_even_after_deadline(self):
        for offset in (-5, 5):
            with self.subTest(offset=offset):
                final = self.final()
                due = dev_job_decision.deadline(final)
                with mock.patch.object(time, "time", return_value=due + offset):
                    agent_dev("decide", final["id"], "more1")
                with mock.patch.object(time, "time", return_value=due + 10):
                    started = self.worker_claim()
                saved = dev_jobs.load_job(final["id"])
                self.assertEqual(started["continuation_of"], final["id"])
                self.assertEqual(bool(saved["decision"].get("files_released")), offset > 0)
                self.assertEqual(bool(dev_job_gates.held_leases(dev_jobs.list_jobs(), {})), offset < 0)
                for job in dev_jobs.list_jobs():
                    dev_jobs.job_path(job["id"]).unlink()
                self.calls.clear()
                self.replies = self.replies[:4]

    def test_accept_posts_one_comment_and_saves_followups(self):
        parent = self.early()
        pr = FakeGitHub.last.created_prs[7]
        self.accept_head = self.remote_head
        with mock.patch.object(FakeGitHub, "prs", {7: pr}):
            accepted = self.select(parent, "accept")
        self.assertEqual((accepted["verdict"], accepted["decision"]["state"], accepted["followups"]),
                         ("accepted", "accepted", 1))
        self.assertEqual(dev_job_gates.held_leases(dev_jobs.list_jobs(), {}), [])
        (comment,) = FakeGitHub.last.comments()
        self.assertIn("loop ends early", comment)
        ((_, body),) = FakeGitHub.last.bodies()
        self.assertIn("loop ends early", body)
        with self.assertRaisesRegex(SystemExit, "already has a decision"):
            agent_dev("decide", JOB, "accept")

    def test_moved_base_runs_the_shared_sync_and_merge_review_before_acceptance(self):
        for has_pr in (False, True):
            with self.subTest(has_pr=has_pr):
                with mock.patch.object(dev_jobs, "GitHubAuth", DecisionAuth if has_pr else FakeAuth):
                    parent = self.early()
                    prs = FakeGitHub.last.created_prs if has_pr else {}
                    self.accept_head = self.remote_head

                    def prepare(runner, conflicts, stage):
                        self.assertEqual((conflicts, stage), (["host/x.py"], "final"))
                        self.accept_head = CHECKED_HEAD
                        return {"merge": CHECKED_HEAD, "files": conflicts}

                    def review(runner, sync, *, publish):
                        self.assertEqual(sync["merge"], CHECKED_HEAD)
                        self.assertFalse(self.pushes, "publish the branch only after the merge review")
                        self.assertFalse(publish)
                        return {"verdict": "approve"}

                    with mock.patch.object(FakeGitHub, "prs", prs), \
                            mock.patch.object(FakeGitHub, "head_sha", staticmethod(lambda _: self.remote_head)), \
                            mock.patch.object(dev_job_sync, "merge_conflicts", side_effect=(
                                ["host/x.py"], [])) as conflicts, \
                            mock.patch.object(dev_jobs.Runner, "prepare_sync", autospec=True, side_effect=prepare), \
                            mock.patch.object(dev_jobs.Runner, "merge_review", autospec=True, side_effect=review) as merge_review:
                        accepted = self.select(parent, "accept")
                    self.assertEqual(conflicts.call_count, 2)
                    merge_review.assert_called_once()
                    self.assertEqual((accepted["verdict"], accepted["accepted_head"]), ("accepted", CHECKED_HEAD))
                    self.assertEqual(len(self.pushes), 1)
                    if has_pr:
                        comments = [call for call in FakeGitHub.last.calls if call[0] == "comment"]
                        comment, = comments
                        self.assertEqual(comment[3], CHECKED_HEAD)
                self.calls.clear()
                self.pushes.clear()
                self.remote_head, self.accept_head = "review-head", None

    def test_comment_failure_resumes_accept_and_refuses_a_different_choice(self):
        parent = self.early()
        self.accept_head = self.remote_head
        pr = FakeGitHub.last.created_prs[7]
        patch_body = FakeGitHub.update_pr_body

        def save_body(client, number, body):
            patch_body(client, number, body)
            pr["body"] = body

        with mock.patch.object(FakeGitHub, "prs", {7: pr}), \
                mock.patch.object(FakeGitHub, "update_pr_body", autospec=True, side_effect=save_body) as update:
            with mock.patch.object(FakeGitHub, "fail_comments", True):
                underway = self.select(parent, "accept")
            self.assertIn("loop ends early", pr["body"])
            self.assertEqual(underway["decision"]["state"], "accepting")
            with self.assertRaisesRegex(SystemExit, "already has a decision"):
                agent_dev("decide", JOB, "stop")
            with mock.patch.object(time, "time", return_value=underway["decision"]["retry_at"] + 1):
                accepted, _ = dev_job_decision.apply_submission(JOB)
        update.assert_called_once()
        self.assertEqual(accepted["verdict"], "accepted")
        self.assertEqual(len(FakeGitHub.last.comments()), 1)

    def test_signed_choice_cannot_be_redirected_by_editing_the_record(self):
        parent = self.early()
        for field, changed, choice in (("task", "Change another task.", "continue"),
                                       ("repo", "another-clone", "continue"),
                                       ("pr_number", 42, "accept"),
                                       ("review_commit", CHECKED_HEAD, "accept"),
                                       ("decision_findings", [], "accept")):
            with self.subTest(field=field):
                dev_jobs.save_job(parent)
                agent_dev("decide", JOB, choice)
                dev_jobs.save_job(dict(parent, **{field: changed}))
                with mock.patch.object(dev_jobs, "GitHub") as gh:
                    current, notice = dev_job_decision.apply_submission(JOB)
                gh.assert_not_called()
                self.assertIn("saved review point changed", notice[1][1])
                self.assertEqual(current["decision"]["state"], "waiting")
                self.assertEqual(len(dev_jobs.list_jobs()), 1)

    def test_stop_releases_the_lease_without_github_writes(self):
        parent = self.early()
        with mock.patch.object(dev_jobs, "GitHub") as gh:
            stopped = self.select(parent, "stop")
            gh.assert_not_called()
        self.assertEqual((stopped["decision"]["state"], stopped["verdict"]), ("stopped", "changes"))
        self.assertEqual(dev_job_gates.held_leases(dev_jobs.list_jobs(), {}), [])

    def test_release_leaves_a_final_pr_open_without_github_writes(self):
        final = self.final()
        with mock.patch.object(dev_jobs, "GitHub") as gh:
            stopped = self.select(final, "release")
            gh.assert_not_called()
        self.assertEqual((stopped["decision"]["state"], stopped["verdict"]), ("stopped", "changes"))
        self.assertEqual(dev_job_gates.held_leases(dev_jobs.list_jobs(), {}), [])

    def test_worker_applies_a_pending_choice_before_its_next_claim(self):
        self.early()
        agent_dev("decide", JOB, "continue")
        other = self.normal_job()
        started = self.worker_claim()
        self.assertEqual((started["continuation_of"], started["status"], started["review_rounds"]),
                         (JOB, "running", 1))
        self.assertEqual(dev_jobs.load_job(other["id"])["status"], "queued")

    def test_accept_retry_reuses_the_review_already_posted_to_github(self):
        parent = self.early()
        pr = FakeGitHub.last.created_prs[7]
        self.accept_head = self.remote_head
        comment = dev_job_decision.accepted_comment(parent, 2, parent["decision_findings"])
        with mock.patch.object(FakeGitHub, "prs", {7: pr}), mock.patch.object(FakeGitHub, "comment_text", comment):
            accepted = self.select(parent, "accept")
        self.assertEqual(accepted["verdict"], "accepted")
        self.assertEqual(FakeGitHub.last.comments(), [])

    def test_a_newer_manual_continuation_refuses_a_pending_submission(self):
        parent = self.early()
        self.assertIn("Decision for job", agent_dev("decide", JOB, "continue"))
        child = dev_jobs.new_job("r", parent["task"], "", "claude", "main",
                                 continues={"pr": 7, "branch": parent["branch"]})
        dev_jobs.queue_job(child)
        _, notice = dev_job_decision.apply_submission(JOB)
        self.assertIn(f"decide on the newer job {child['id']}", notice[1][1])
        for card in (agent_dev("show", JOB), agent_dev("list")):
            self.assertIn(f"continued as {child['id']}", card)
            self.assertNotIn(f"agent-dev decide {JOB}", card)
            self.assertNotIn("needs decision (early)", card)
        self.assertEqual(dev_jobs.load_job(JOB), parent)

    def test_timeout_does_not_advertise_a_superseded_decision(self):
        parent = self.early()
        child = dev_jobs.new_job("r", parent["task"], "", "claude", "main",
                                 continues={"pr": 7, "branch": parent["branch"]})
        dev_jobs.queue_job(child)
        with mock.patch.object(time, "time", return_value=dev_job_decision.deadline(parent) + 1), \
                mock.patch.object(dev_job_worker, "send_decision") as send:
            self.assertEqual(self.worker_claim()["id"], child["id"])
        send.assert_not_called()
        self.assertEqual(dev_jobs.load_job(JOB)["decision"]["state"], "timeout")

    def test_unsigned_submission_leaves_the_job_waiting(self):
        parent = self.early()
        path = dev_job_decision.decision_path(JOB)
        path.write_text(json.dumps({"job": JOB, "choice": "continue"}))
        _, notice = dev_job_decision.apply_submission(JOB)
        self.assertIn("no root signature", notice[1][1])
        self.assertEqual(dev_jobs.load_job(JOB), parent)
        self.assertFalse(path.exists())


class AgentDevDecideTest(JobHarness):
    """agent-dev decide outside a running job."""

    def setUp(self):
        super().setUp()
        self.job = {"id": JOB, "repo": "r", "task": "T", "status": "done", "verdict": "needs_decision", "trace_id": None,
                    "decision": {"state": "waiting", "kind": "early", "since": dev_jobs.now_iso(), "round": 2, "findings": []}}
        dev_jobs.save_job(self.job)

    def agent_dev(self, *argv):
        return agent_dev(*argv)

    def test_signed_decision_file(self):
        out = self.agent_dev("decide", JOB, "accept")
        self.assertIn(f"Decision for job {JOB}: accept", out)
        stamp = json.loads(dev_job_decision.decision_path(JOB).read_text())
        self.assertEqual((stamp["job"], stamp["choice"]), (JOB, "accept"))
        req = {"job": JOB, "since": int(time.time()) - 5, "decision": stamp}
        self.assertEqual(signed.check_decision(support.SIGN_KEY, req, int(time.time()), {})[:2], (JOB, "accept"))

    def test_refused_for_the_wrong_kind_and_for_a_duplicate_submission(self):
        with self.assertRaisesRegex(SystemExit, "continue, accept or stop"):
            self.agent_dev("decide", JOB, "more1")
        self.agent_dev("decide", JOB, "accept")
        with self.assertRaisesRegex(SystemExit, "already pending"):
            self.agent_dev("decide", JOB, "stop")

    def test_refused_from_the_decision_turn(self):
        with live_turn("jobfail"), self.assertRaises(SystemExit) as cm:
            self.agent_dev("decide", JOB, "continue")
        self.assertIn("can't start, cancel or decide", str(cm.exception.code))
        self.assertFalse(dev_job_decision.decision_path(JOB).exists())
        self.assertEqual(support.agent_actions("dev_job.decide")[-1]["reason"], "read_only")

    def test_refused_when_root_does_not_sign(self):
        with live_turn("peer_mail"), self.assertRaises(SystemExit) as cm:
            self.agent_dev("decide", JOB, "continue")
        self.assertIn("root didn't sign it", str(cm.exception.code))
        self.assertFalse(dev_job_decision.decision_path(JOB).exists())
        self.assertEqual(support.agent_actions("dev_job.decide")[-1]["reason"], "root_refused")

    def test_refused_for_a_job_that_does_not_wait(self):
        dev_jobs.save_job(dict(self.job, status="running", decision=None))
        with self.assertRaises(SystemExit) as cm:
            self.agent_dev("decide", JOB, "stop")
        self.assertIn("isn't waiting for a decision", str(cm.exception.code))
        self.assertFalse(dev_job_decision.decision_path(JOB).exists())
        with self.assertRaises(SystemExit):
            self.agent_dev("decide", "nojob1", "stop")


class SignedDecisionTest(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())

    def test_refused_where_queuing_a_job_is(self):
        for kind in ("jobfail", "peer_mail"):
            with self.subTest(kind=kind), self.assertRaises(Refused):
                signed.sign_decision(KEY, {"job": JOB, "choice": "accept"}, kind, self.now)
        for bad in ({"job": "x", "choice": "accept"}, {"job": JOB, "choice": "merge"},
                    {"job": JOB, "choice": "stop", "extra": 1}):
            with self.subTest(bad=bad), self.assertRaises(Refused):
                signed.sign_decision(KEY, bad, None, self.now)

    def test_check(self):
        stamp = signed.sign_decision(KEY, {"job": JOB, "choice": "continue"}, "task", self.now)
        req = {"job": JOB, "since": self.now - 60, "decision": stamp}
        jid, choice, nonce = signed.check_decision(KEY, req, self.now, {})
        self.assertEqual((jid, choice), (JOB, "continue"))
        for why, bad, seen in (("already used", req, {nonce: self.now}),
                               ("another job", dict(req, job="zzzzzz"), {}),
                               ("before the job began waiting", dict(req, since=self.now + 3600), {}),
                               ("doesn't match", dict(req, decision=dict(stamp, choice="accept")), {}),
                               ("no root signature", dict(req, decision={"job": JOB, "choice": "accept"}), {})):
            with self.subTest(why=why), self.assertRaisesRegex(Refused, why):
                signed.check_decision(KEY, bad, self.now, seen)
        with self.assertRaisesRegex(Refused, "doesn't match"):
            signed.check_decision(bytes(32), req, self.now, {})


class RaTurnDecisionTest(unittest.TestCase):
    """`sudo ra-turn sign decision` / `check decision` as root, key in a temp dir."""

    def setUp(self):
        self.rt = support.load_tool("ra-turn")
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        path = os.path.join(self.tmp, "approval.key")
        with open(path, "w") as f:
            f.write(KEY.hex() + "\n")
        os.chmod(path, 0o600)
        for k, v in {"SECRETS_DIR": self.tmp, "KEY_FILE": path, "CHECKED_LOCK": os.path.join(self.tmp, "c.lock"),
                     "DECISION_DIR": os.path.join(self.tmp, "points")}.items():
            p = mock.patch.object(self.rt, k, v)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(self.rt.files, "is_root", lambda: True)
        p.start()
        self.addCleanup(p.stop)
        self.now = int(time.time())

    def ra_turn(self, argv, obj, worker=False):
        with mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                mock.patch.object(turn, "unit_main_pid", return_value=123), \
                mock.patch.object(turn, "sudo_caller", return_value=123 if worker else 456), \
                mock.patch.object(self.rt, "checked_jobs", return_value={JOB: self.now}), \
                mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("sys.stderr", io.StringIO()) as err:
            code = self.rt.main(argv, stdin=io.BytesIO(json.dumps(obj).encode()), now=self.now)
        return code, out.getvalue(), err.getvalue()

    def attest_review(self):
        req = {"job": JOB, "digest": "b" * 64, "since": self.now - 10}
        self.assertEqual(self.ra_turn(["attest", "decision"], req)[0], 3)
        self.assertEqual(self.ra_turn(["attest", "decision"], req, worker=True)[0], 0)
        return {"job": JOB, "digest": req["digest"]}

    def test_sign_then_check_once_from_the_runner(self):
        choice = {"job": JOB, "choice": "continue"}
        self.assertEqual(self.ra_turn(["sign", "decision"], choice)[0], 3)
        req = self.attest_review()
        code, out, _ = self.ra_turn(["sign", "decision"], choice)
        self.assertEqual(code, 0)
        req["decision"] = json.loads(out)
        code, _, err = self.ra_turn(["check", "decision"], req)
        self.assertEqual(code, 3)
        self.assertIn("only the dev-job worker", err)
        code, _, err = self.ra_turn(["check", "decision"], dict(req, digest="c" * 64), worker=True)
        self.assertEqual(code, 3)
        self.assertIn("saved review point changed", err)
        code, out, _ = self.ra_turn(["check", "decision"], req, worker=True)
        self.assertEqual((code, json.loads(out)["iat"]), (0, self.now))
        act = last_event(ra_common.activity.ACTIVITY_DIR)
        self.assertEqual((act["source"], act["action"], act["outcome"], act["request_id"], act["actor"]),
                         ("job", "decide", "done", JOB, "owner"))
        code, _, err = self.ra_turn(["check", "decision"], req, worker=True)
        self.assertEqual(code, 3)
        self.assertIn("already used", err)

    def test_acceptance_can_resume_only_the_original_choice(self):
        req = self.attest_review()
        stamps = {}
        for choice in ("accept", "stop"):
            code, out, _ = self.ra_turn(["sign", "decision"], {"job": JOB, "choice": choice})
            self.assertEqual(code, 0)
            stamps[choice] = json.loads(out)
        with_accept = dict(req, decision=stamps["accept"])
        self.assertEqual(self.ra_turn(["check", "decision"], with_accept, worker=True)[0], 0)
        self.assertEqual(self.ra_turn(["check", "decision"], dict(req, decision=stamps["stop"]), worker=True)[0], 3)
        self.assertEqual(self.ra_turn(["attest", "decision"], dict(req, head=CHECKED_HEAD), worker=True)[0], 0)
        self.assertEqual(self.ra_turn(["attest", "decision"], dict(req, head=CHECKED_HEAD, followups=1), worker=True)[0], 0)
        self.now += 8 * 86400
        code, out, _ = self.ra_turn(["check", "decision"], with_accept, worker=True)
        self.assertEqual((code, json.loads(out)["head"], json.loads(out)["followups"]), (0, CHECKED_HEAD, 1))

    def test_refused_in_the_decision_turn(self):
        with live_turn("jobfail"):
            code, _, err = self.ra_turn(["sign", "decision"], {"job": JOB, "choice": "accept"})
        self.assertEqual(code, 3)
        self.assertIn("deciding on a dev job is not allowed", err)
        act = last_event(ra_common.activity.ACTIVITY_DIR)
        self.assertEqual((act["action"], act["outcome"]), ("decide", "refused"))


class DecisionTurnTest(BridgeBase):
    ORIGIN_CHAT, DEV_CHAT, CONV = "-10011", "-10012", "orig0001"

    def set_up_dev_chat(self, *, origin_member="member", conversation=True):
        self.enterContext(mock.patch.object(dev_chat, "STATE", self.tmp / "dev-chat.json"))
        self.enterContext(mock.patch.object(dev_chat, "_checked", {}))
        dev_chat.save(self.DEV_CHAT, "Dev")
        self.tg.answers = {
            "getChatMember": lambda params: {
                "ok": True,
                "result": {"status": origin_member if str(params["chat_id"]) == self.ORIGIN_CHAT else "member"},
            },
        }
        if conversation:
            self.chat_with(parked={self.CONV: ("codex", "main", "s-orig")})
            self.bridge.state[self.ORIGIN_CHAT] = self.bridge.state.pop(OWNER)
        return {"chat_id": self.ORIGIN_CHAT, "origin": {"conv_id": self.CONV, "agent": "codex", "account": "main"}}

    def test_resumes_the_origin_conversation_instead_of_using_the_dev_chat(self):
        self.decision_job(**self.set_up_dev_chat())
        job_failures.tick(self.bridge, self.now)
        turn = self.work_once()
        (call,) = self.calls
        self.assertEqual(turn.key, self.ORIGIN_CHAT)
        self.assertEqual((call["chat"], call["agent"], call["conv_id"], call["session"]),
                         (self.ORIGIN_CHAT, "codex", self.CONV, "s-orig"))
        (sent,) = self.tg.sent
        self.assertEqual(sent["chat_id"], self.ORIGIN_CHAT)
        self.assertEqual(self.bridge.state[self.ORIGIN_CHAT]["msgs"][str(sent["ids"][0])][0], self.CONV)

    def test_missing_origin_conversation_uses_dev_chat(self):
        self.decision_job(**self.set_up_dev_chat(conversation=False))
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.DEV_CHAT, None))
        self.assertEqual(self.tg.sent[0]["chat_id"], self.DEV_CHAT)

    def test_origin_group_the_owner_left_uses_dev_chat(self):
        self.decision_job(**self.set_up_dev_chat(origin_member="left"))
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.DEV_CHAT, None))

    def test_origin_membership_is_checked_again_before_resuming(self):
        self.decision_job(**self.set_up_dev_chat())
        job_failures.tick(self.bridge, self.now)
        self.tg.answers["getChatMember"] = lambda params: {
            "ok": True,
            "result": {"status": "left" if str(params["chat_id"]) == self.ORIGIN_CHAT else "member"},
        }
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.DEV_CHAT, None))

    def test_failed_resume_uses_dev_chat(self):
        self.decision_job(**self.set_up_dev_chat())
        self.replies = [(None, "The session is gone.", "error")]
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        self.assertEqual([(call["chat"], call["session"]) for call in self.calls],
                         [(self.ORIGIN_CHAT, "s-orig"), (self.DEV_CHAT, None)])
        self.assertEqual([sent["chat_id"] for sent in self.tg.sent], [self.DEV_CHAT])

    def test_failed_job_still_uses_dev_chat(self):
        self.failed(**self.set_up_dev_chat())
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.DEV_CHAT, None))
        self.assertTrue(self.tg.sent[0]["buttons"], "Retry remains available")

    def decision_job(self, kind="early", **kw):
        job = failed_job(JOB, status="done", verdict="needs_decision", pr_url="https://github.com/o/r/pull/7",
                         decision={"state": "waiting", "kind": kind, "since": dev_jobs.now_iso(), "round": 2,
                                   "findings": ["major · rare · R7 · host/x.py:9: loop ends early"]}, **kw)
        job_failures.report_decision(job, now=self.now)
        return job

    def test_one_read_only_turn_with_the_findings(self):
        self.decision_job()
        self.chat_with()
        job_failures.tick(self.bridge, self.now)
        job_failures.tick(self.bridge, self.now + 20)
        self.assertEqual(len(self.bridge.pending), 1)
        self.work_once()
        (call,) = self.calls
        self.assertEqual(call["task_kind"], "jobfail", "root records it read-only: agent-dev decide is refused")
        self.assertEqual((call["trace"]["entry"], call["trace"]["task_id"]), ("jobfail", f"jobdecide-{JOB}"))
        for want in (f"Background dev job {JOB} ended", "major · rare · R7 · host/x.py:9: loop ends early",
                     f"agent-dev decide {JOB} CHOICE", "**accept**", "4 h",
                     "https://github.com/o/r/pull/7"):
            self.assertIn(want, call["text"])
        sent = self.tg.sent[0]
        self.assertTrue(sent["text"].startswith(f"**🛠 Job {JOB} needs a decision · Fix the loop**"))
        self.assertFalse(sent.get("buttons"), "no Retry button")
        job_failures.tick(self.bridge, self.now + 120)
        self.assertEqual(self.bridge.pending, {}, "once per decision")

    def test_final_turn_presents_final_choices_after_timeout(self):
        job = self.decision_job(kind="final")
        job["decision"]["state"] = "timeout"
        dev_jobs.save_job(job)
        self.chat_with()
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (call,) = self.calls
        for want in ("final decision", "**more3**", "**more1**", "**release**", "already released by timeout: yes"):
            self.assertIn(want, call["text"])
        self.assertNotIn("**accept**", call["text"])

    def test_final_fallback_lists_only_final_choices(self):
        job = self.decision_job(kind="final")
        run = job_failures.Run(job, chat=OWNER, decide=True)
        with mock.patch.object(job_failures.chat_delivery, "send") as send:
            run.not_run(None, OWNER, "Job needs a decision", "Usage limit reached")
        message = send.call_args.args[2]
        self.assertIn("more3, more1 or release", message)
        self.assertNotIn("continue, accept or stop", message)

    def test_not_run_once_the_job_stopped_waiting(self):
        self.decision_job()
        dev_jobs.save_job(dict(dev_jobs.load_job(JOB), status="done", verdict="changes", decision={"state": "stopped"}))
        job_failures.tick(self.bridge, self.now)
        self.assertEqual(self.bridge.pending, {})

    def test_a_failure_of_the_same_job_is_still_investigated(self):
        self.decision_job()
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        dev_jobs.save_job(dict(dev_jobs.load_job(JOB), status="failed", finished=dev_jobs.now_iso()))
        job_failures.report(dev_jobs.load_job(JOB), now=self.now + 30)
        job_failures.tick(self.bridge, self.now + 60)
        self.assertEqual(len(self.bridge.pending), 1)


if __name__ == "__main__":
    unittest.main()
