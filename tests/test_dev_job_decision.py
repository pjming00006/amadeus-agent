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
from chat import dev_chat, transcript_record, turn_core  # noqa: E402
import route_dispatch  # noqa: E402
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
                        ("dev-2", "Fixed the loop.\n\n" + PR_BODY.format(what="fixed")), ("rev-1", REVIEW_RARE)]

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
        self.assertEqual(before["fix_summaries"],
                         [{"round": 1, "stage": "review", "summary": "Fixed the loop.", "previous_job": False}])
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
        # Outside the chat bridge's service (cgroup None), so turn.detached() is False wherever the suite runs: from
        # inside remote-agent-chat.service (pr-validate) a real cgroup lookup would refuse everything as detached.
        with mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                mock.patch.object(turn, "proc_cgroup", lambda pid, proc=None: None), \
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

    def test_starts_a_fresh_conversation_in_the_origin_chat(self):
        self.decision_job(route_id="codex-main", route_mode="none", **self.set_up_dev_chat())
        self.enterContext(mock.patch.object(turn_core, "chat_agents", return_value=["claude", "codex", "deepseek"]))
        self.enterContext(mock.patch.object(turn_core.accounts, "logged_in", return_value=True))
        job_failures.tick(self.bridge, self.now)
        turn = self.work_once()
        (call,) = self.calls
        self.assertEqual(turn.key, self.ORIGIN_CHAT)
        self.assertEqual((call["chat"], call["agent"], call["session"]), (self.ORIGIN_CHAT, "deepseek", None))
        (sent,) = self.tg.sent
        self.assertEqual(sent["chat_id"], self.ORIGIN_CHAT)
        cid = self.bridge.state[self.ORIGIN_CHAT]["msgs"][str(sent["ids"][0])][0]
        self.assertNotEqual(cid, self.CONV)
        self.assertEqual(self.bridge.state[self.ORIGIN_CHAT]["convs"][cid]["session"], "deepseek-new")

    def test_missing_origin_conversation_still_uses_origin_chat(self):
        self.decision_job(**self.set_up_dev_chat(conversation=False))
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.ORIGIN_CHAT, None))
        self.assertEqual(self.tg.sent[0]["chat_id"], self.ORIGIN_CHAT)

    def test_origin_group_the_owner_left_uses_dev_chat(self):
        self.decision_job(**self.set_up_dev_chat(origin_member="left"))
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.DEV_CHAT, None))

    def test_origin_membership_is_checked_again_before_the_turn(self):
        self.decision_job(**self.set_up_dev_chat())
        job_failures.tick(self.bridge, self.now)
        self.tg.answers["getChatMember"] = lambda params: {
            "ok": True,
            "result": {"status": "left" if str(params["chat_id"]) == self.ORIGIN_CHAT else "member"},
        }
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.DEV_CHAT, None))

    def test_origin_send_refused_parks_conversation_in_dev_chat(self):
        self.decision_job(**self.set_up_dev_chat())
        self.tg.refuse[self.ORIGIN_CHAT] = {
            "ok": False, "error_code": 403, "description": "Forbidden: not enough rights to send text messages",
        }
        self.replies = [("card-session", "Open findings remain.\nDECISION: continue", "ok")]
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        first, card = self.tg.sent
        self.assertEqual((first["chat_id"], first["ids"], card["chat_id"]), (self.ORIGIN_CHAT, [], self.DEV_CHAT))
        self.assertTrue(support.agent_actions("bridge.job_decision_card")[-1]["meta"]["rerouted"])
        turn_core.handle(support.notice_sender(self.tg), self.bridge.allowed, self.bridge.state,
                         {"chat_id": self.DEV_CHAT, "user_id": OWNER, "text": "What will the fix change?",
                          "reply_to": {"message_id": card["ids"][0]}})
        self.assertEqual(self.calls[-1]["session"], "card-session")

    def test_card_goes_private_when_a_fresh_check_finds_the_owner_left_the_dev_chat(self):
        self.decision_job(**self.set_up_dev_chat())
        self.tg.refuse[self.ORIGIN_CHAT] = self.tg.GONE
        self.replies = [("card-session", "Open findings remain.\nDECISION: continue", "ok")]
        job_failures.tick(self.bridge, self.now)
        self.assertTrue(dev_chat._checked[(self.DEV_CHAT, OWNER)][1], "the cached answer says member")
        self.tg.answers["getChatMember"] = lambda params: {
            "ok": True,
            "result": {"status": "member" if str(params["chat_id"]) == self.ORIGIN_CHAT else "left"},
        }
        self.work_once()
        self.assertNotIn(self.DEV_CHAT, [str(m["chat_id"]) for m in self.tg.sent])
        self.assertEqual(str(self.tg.sent[-1]["chat_id"]), OWNER)
        self.assertTrue(self.tg.sent[-1]["ids"])

    def test_plain_card_also_uses_dev_chat_when_origin_send_is_refused(self):
        self.decision_job(**self.set_up_dev_chat())
        self.tg.refuse[self.ORIGIN_CHAT] = self.tg.GONE
        self.replies = [("empty", "", "ok")]
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        first, card = self.tg.sent
        self.assertEqual((first["chat_id"], first["ids"], card["chat_id"]), (self.ORIGIN_CHAT, [], self.DEV_CHAT))
        self.assertIn("No recommendation: agent unavailable", card["text"])
        self.assertEqual([label for label, _ in card["buttons"]], ["Continue", "Accept", "Stop"])
        body = {"token": f"{JOB}:continue", "trace_id": "t_1234567812345678", "chat_id": card["chat_id"],
                "message_id": card["ids"][0], "card_text": card["text"], "card_label": "Continue"}
        self.assertIn("Sent here", card["text"])
        with mock.patch.object(dev_job_decision, "submit", return_value=("ok", None, None)) as submit:
            for altered in (dict(body, chat_id=self.ORIGIN_CHAT), dict(body, card_label="⭐ Continue"),
                            dict(body, card_text=first["text"])):
                self.assertEqual(job_failures.tap_decision(self.bridge.notices, altered), ("refused", "wrong_card"))
            submit.assert_not_called()
            self.assertEqual(job_failures.tap_decision(self.bridge.notices, body), ("ok", None))
            submit.assert_called_once()

    def test_failed_job_still_uses_dev_chat(self):
        self.failed(**self.set_up_dev_chat())
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.DEV_CHAT, None))
        self.assertTrue(self.tg.sent[0]["buttons"], "Retry remains available")

    def decision_job(self, kind="early", **kw):
        finding = "major · rare · R7 · host/x.py:9: loop ends early"
        job = failed_job(JOB, status="done", verdict="needs_decision", pr_url="https://github.com/o/r/pull/7",
                         fix_summaries=[{"round": 1, "summary": "Added a missing check."}],
                         decision={"state": "waiting", "kind": kind, "since": dev_jobs.now_iso(), "round": 2,
                                   "findings": [finding], "history": [{"round": 1, "findings": ["Missing check."]},
                                                                     {"round": 2, "findings": [finding]}]}, **kw)
        job_failures.report_decision(job, now=self.now)
        return job

    def test_one_read_only_card_reply_and_followup_in_its_session(self):
        self.decision_job()
        self.chat_with()
        job_failures.tick(self.bridge, self.now)
        job_failures.tick(self.bridge, self.now + 20)
        self.assertEqual(len(self.bridge.pending), 1)
        sections = ("**What the job builds**", "**Earlier rounds**", "**Open now**", "**Recommendation**")
        reply = ("**What the job builds**\nFix the loop.\n**Earlier rounds**\nThe missing check was added.\n"
                 "**Open now**\nThe loop ends early.\nOne case exits too soon.\n"
                 "**Recommendation**\nContinue to fix the early exit.\nDECISION: continue")
        self.replies = [("card-session", reply, "ok")]
        self.work_once()
        (call,) = self.calls
        self.assertEqual(call["task_kind"], "jobfail")
        self.assertEqual((call["trace"]["entry"], call["trace"]["task_id"]), ("decision", f"jobdecide-{JOB}"))
        for want in (*sections, f"Background dev job {JOB} ended", "Missing check.", "Added a missing check.",
                     "major · rare · R7 · host/x.py:9: loop ends early", "Brief:",
                     f"agent-dev decide {JOB} CHOICE", "**accept**", "4 h", "https://github.com/o/r/pull/7"):
            self.assertIn(want, call["text"])
        (sent,) = self.tg.sent
        for want in sections:
            self.assertIn(want, sent["text"])
        self.assertNotIn("DECISION:", sent["text"])
        self.assertEqual(sent["buttons"], [("⭐ Continue", f"jobdecision:{JOB}:continue"),
                                          ("Accept", f"jobdecision:{JOB}:accept"), ("Stop", f"jobdecision:{JOB}:stop")])
        self.assertEqual(support.agent_actions("bridge.job_decision_card")[-1]["outcome"], "ok")
        job_failures.tick(self.bridge, self.now + 120)
        self.assertEqual(self.bridge.pending, {}, "once per decision")

        turn_core.handle(support.notice_sender(self.tg), self.bridge.allowed, self.bridge.state,
                         {"chat_id": OWNER, "user_id": OWNER, "text": "What will the fix change?",
                          "reply_to": {"message_id": sent["ids"][0]}})
        self.assertEqual(self.calls[-1]["session"], "card-session")
        self.assertIsNone(self.calls[-1]["task_kind"])

    def test_final_turn_presents_final_choices_after_timeout(self):
        job = self.decision_job(kind="final")
        job["decision"]["state"] = "timeout"
        dev_jobs.save_job(job)
        self.replies = [("card", "Open findings remain.\nDECISION: more1", "ok")]
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (call,) = self.calls
        for want in ("final decision", "**more3**", "**more1**", "**release**", "already released by timeout: yes"):
            self.assertIn(want, call["text"])
        self.assertNotIn("**accept**", call["text"])
        self.assertEqual(self.tg.sent[0]["buttons"], [("+3 Rounds", f"jobdecision:{JOB}:more3"),
                                                     ("⭐ +1 Round", f"jobdecision:{JOB}:more1"),
                                                     ("Release", f"jobdecision:{JOB}:release")])

    def test_decision_transcript_uses_owner_task_without_diagnostics(self):
        job = self.decision_job()
        diagnostics = ("CHECK_OUTPUT_SENTINEL", "REVIEW_FINDING_SENTINEL")
        job["fix_summaries"][0]["summary"] += f"\n{diagnostics[0]}"
        job["decision"]["history"][0]["findings"].append(diagnostics[1])
        dev_jobs.save_job(job)
        self.replies = [("card", "Fix the exit condition.\nDECISION: continue", "ok")]
        job_failures.tick(self.bridge, self.now)
        with mock.patch.object(transcript_record, "_append", return_value=0) as append:
            self.work_once()
        append.assert_called_once()
        record = json.loads(append.call_args.args[0])
        self.assertEqual(record["kind"], "decision")
        self.assertEqual(record["outcome"], "ok")
        self.assertIn(job["task"], record["user_text"])
        self.assertIn(JOB, record["user_text"])
        for text in diagnostics:
            self.assertIn(text, self.calls[0]["text"])
            self.assertNotIn(text, record["user_text"])

    def test_owner_tap_queues_one_round_and_second_tap_marks_card_stale(self):
        support.add_wake_bot_src()
        with mock.patch.dict(os.environ, {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets"}):
            import handler
            import telegram_bot

        job = self.decision_job(kind="final", pr_number=7, github_repo="o/r", review_commit=CHECKED_HEAD,
                                decision_findings=[{"file": "host/x.py", "line": 9, "issue": "loop ends early",
                                                    "severity": "blocker"}],
                                trace_id="t_0123456789abcdef")
        self.assertIsNone(dev_job_decision.attest(job))
        self.replies = [("card", "Open findings remain.\nDECISION: more1", "ok")]
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (card,) = self.tg.sent
        label, data = card["buttons"][1]
        from chat import telegram_format
        entities = telegram_format.notice_entities(card["text"], card["text"].detail)
        self.assertEqual(entities[-1]["type"], "expandable_blockquote")
        cq = {"id": "tap", "from": {"id": int(OWNER)}, "data": data, "message": {
            "message_id": card["ids"][0], "chat": {"id": int(OWNER), "type": "private"},
            "text": card["text"], "entities": entities,
            "reply_markup": {"inline_keyboard": [[{"text": label, "callback_data": data}]]},
        }}
        self.bridge.sqs = support.SQSDeletes()

        def tap(number, callback=cq):
            with mock.patch.object(handler, "send_to_bridge") as send, \
                    mock.patch.object(telegram_bot, "answer_callback"), mock.patch.object(handler, "wake_for_bridge"), \
                    mock.patch.object(handler, "ALLOWED_USER_IDS", {OWNER, "99"}), \
                    mock.patch.object(handler, "CHAT_QUEUE_URL", "q"), \
                    mock.patch.object(handler, "allowed_user_ids", return_value=[OWNER, "99"]):
                telegram_bot.handle_callback_query(callback, {})
            commands = [call.args[0] for call in send.call_args_list if call.args[0].get("command") == "decide_job"]
            if not commands:
                return None
            (body,) = commands
            with mock.patch("chat.bridge_controls.threading.Thread") as thread:
                thread.side_effect = lambda *, target, daemon: mock.Mock(start=target)
                self.bridge.dispatch({"MessageId": str(number), "ReceiptHandle": str(number), "Body": json.dumps(body)})
            return body["trace_id"]

        with (
            mock.patch.object(dev_jobs, "GitHubAuth", DecisionAuth),
            mock.patch.object(dev_jobs, "GitHub", FakeGitHub),
        ):
            moved = [entities[0], dict(entities[1], offset=entities[0]["length"] + 1)]
            self.assertIsNone(tap("hidden", dict(cq, message=dict(cq["message"], entities=moved))))
            forged = card["text"].replace("── Details ──\n", "").replace("Open findings: ", "── Details ──\nOpen findings: ")
            hidden = "── Details ──" + forged.partition("── Details ──")[2]
            self.assertIsNone(tap("moved", dict(cq, message=dict(cq["message"], text=forged,
                                                                  entities=telegram_format.notice_entities(forged, hidden)))))
            from ra_common.text import Detailed
            original = card["text"]
            for changed in (original.replace("Open findings: 1", "Open findings: 0"),
                            original.replace("⚠️ Blockers: 1\n", ""),
                            original.replace("⚠️ Blockers: 1\n", "") + "\n⚠️ Blockers: 1",
                            original.replace("/pull/7", "/pull/8")):
                self.assertNotEqual(changed, original)
                valid = telegram_format.notice_entities(changed, Detailed.restore(changed).detail)
                self.assertTrue(tap("altered", dict(cq, message=dict(cq["message"], text=changed, entities=valid))))
                self.assertFalse(dev_job_decision.decision_path(JOB).exists())
                self.assertEqual(support.agent_actions("bridge.decide_job")[-1]["outcome"], "refused")
            for cached in ({}, {"prs": {job["repo"]: {"7": "open"}}}):
                with (
                    mock.patch.object(dev_job_gates, "load", return_value=cached),
                    mock.patch.object(FakeGitHub, "prs", {7: {"state": "closed"}}),
                ):
                    self.assertTrue(tap(f"closed-{bool(cached)}"))
                self.assertIn(("get_pr", 7), FakeGitHub.last.calls)
                self.assertIn("⚠️ Card out of date: job abcdef's PR is closed", self.tg.text_edits[-1]["text"])
                self.assertFalse(dev_job_decision.decision_path(JOB).exists())
                self.assertEqual(len(dev_jobs.list_jobs()), 1)
            with mock.patch.object(FakeGitHub, "get_pr", side_effect=OSError):
                self.assertTrue(tap("unverified", dict(cq, message=dict(cq["message"], entities=[]))))
            self.assertIn("GitHub couldn't confirm the PR is open", self.tg.sent[-1]["text"])
            self.assertFalse(dev_job_decision.decision_path(JOB).exists())
            self.assertEqual(len(self.tg.text_edits), 2, "keep the buttons after a temporary lookup failure")
            # A reopened PR still cached as closed: the tap asks GitHub and saves the fresh state.
            dev_job_gates._path().parent.mkdir(parents=True, exist_ok=True)
            dev_job_gates._path().write_text(json.dumps({"prs": {job["repo"]: {"7": "closed"}},
                                                         "observed": {job["repo"]: {"7": 1}}}))
            with mock.patch.object(FakeGitHub, "prs", {7: {"state": "open"}}):
                trace_id = tap(1)
        self.assertTrue(trace_id)
        self.assertEqual(dev_job_gates.pr_status(dev_job_gates.load(), (job["repo"], 7)), "open")
        event = next(e for e in support.LAMBDA_ACTIVITY if e["details"].get("trace_id") == trace_id
                     and e["action"] == "decide")
        self.assertEqual((event["actor"], event["outcome"], event["details"]["choice"]), ("owner", "started", "more1"))
        tap_event = support.agent_actions("bridge.decide_job")[-1]
        self.assertEqual((tap_event["trace_id"], tap_event["outcome"]), (trace_id, "ok"))
        edit_event = support.agent_actions("bridge.job_decision_card_edit")[-1]
        self.assertEqual((edit_event["trace_id"], edit_event["outcome"]), (trace_id, "ok"))
        edit = self.tg.text_edits[-1]
        self.assertEqual((str(edit["chat_id"]), edit["message_id"]), (OWNER, card["ids"][0]))
        self.assertRegex(edit["text"].splitlines()[-1], r"✅ \+1 Round \(\d{2}:\d{2}\)")
        self.assertTrue(edit["text"].startswith(cq["message"]["text"] + "\n\n"))
        self.assertEqual(edit["entities"], entities)
        self.assertIsNone(edit["buttons"])
        decided, _ = dev_job_decision.apply_submission(JOB)
        child = dev_jobs.load_job(decided["decision"]["continuation_id"])
        self.assertEqual((child["status"], child["max_rounds"], child["continuation_of"]), ("queued", 1, JOB))
        self.assertEqual(len(self.calls), 1, "the tap never runs another agent turn")

        trace_id = tap(2)
        self.assertIn("⚠️ Card out of date: decide on the newer job", self.tg.text_edits[-1]["text"])
        tap_event = support.agent_actions("bridge.decide_job")[-1]
        self.assertEqual((tap_event["trace_id"], tap_event["outcome"]), (trace_id, "refused"))
        self.assertEqual(len(dev_jobs.list_jobs()), 2)

        self.assertIsNone(tap(3, dict(cq, **{"from": {"id": 99}})))
        wrong = dict(cq["message"], reply_markup={"inline_keyboard": [[{"text": "Release", "callback_data": data}]]})
        self.assertIsNone(tap(4, dict(cq, message=wrong)))

    def test_exhausted_decision_route_sends_the_plain_digest(self):
        self.decision_job(kind="final")
        self.replies = [(None, "API error containing private details", "error")] * 2

        def refused(*args, **kwargs):
            session, reply, _ = self.fake_agent(*args, **kwargs)
            return session, reply, {"safe_retry": "quota"}

        self.enterContext(mock.patch.object(turn_core, "run_agent", side_effect=refused))
        self.enterContext(mock.patch.object(turn_core, "chat_agents", return_value=["claude", "deepseek"]))
        self.enterContext(mock.patch.object(turn_core.accounts, "logged_in", return_value=True))
        self.enterContext(mock.patch.object(route_dispatch.job_routes, "load", return_value={"rules": {}}))
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        self.assertEqual([call["agent"] for call in self.calls], ["deepseek", "claude"])
        (sent,) = self.tg.sent
        self.assertFalse(sent["markdown"])
        for want in ("Fix the loop", "https://github.com/o/r/pull/7", "loop ends early",
                     "No recommendation: agent unavailable"):
            self.assertIn(want, sent["text"])
        self.assertNotIn("private details", sent["text"])
        self.assertEqual([label for label, _ in sent["buttons"]], ["+3 Rounds", "+1 Round", "Release"])
        self.assertTrue(support.agent_actions("route.exhausted"))
        self.assertTrue(support.agent_actions("bridge.job_decision_card")[-1]["meta"]["fallback"])

    def test_ambiguous_provider_error_sends_plain_card_without_replay(self):
        self.decision_job(kind="final")
        self.replies = [("failed-session", "Provider error with private details", "error")]
        self.enterContext(mock.patch.object(turn_core, "chat_agents", return_value=["claude", "deepseek"]))
        self.enterContext(mock.patch.object(turn_core.accounts, "logged_in", return_value=True))
        self.enterContext(mock.patch.object(route_dispatch.job_routes, "load", return_value={"rules": {}}))
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        self.assertEqual([call["agent"] for call in self.calls], ["deepseek"])
        (sent,) = self.tg.sent
        self.assertIn("No recommendation: agent unavailable", sent["text"])
        self.assertNotIn("private details", sent["text"])
        self.assertEqual([label for label, _ in sent["buttons"]], ["+3 Rounds", "+1 Round", "Release"])

    def test_missing_or_wrong_kind_recommendations_leave_buttons_unmarked(self):
        for reply in ("Open findings remain.", "Open findings remain.\nDECISION: more1",
                      "Open findings remain.\n**DECISION: continue**"):
            text, recommended = job_failures.card_reply(reply, "early")
            self.assertEqual(text, "Open findings remain.")
            self.assertIsNone(recommended)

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
