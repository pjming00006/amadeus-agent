"""The owner's decision after review round 2 (host/lib/devjobs/dev_job_decision.py).

- a job whose round-2 review still has blocking findings pauses ("needs decision") instead of fix round 2, spools
  one decision turn and doesn't count toward the parallel limit; continuations never pause
- agent-dev decide continue / accept / stop: continue runs fix round 2 and review round 3, accept ends it
  "accepted" with the findings as follow-ups (after the final check), stop ends it with findings left
- no decision within the timeout: findings left
- only a decision root signed for this job after the pause counts; agent-dev decide is refused in the read-only
  decision turn, for a job that isn't waiting, and writes nothing when root doesn't sign
- root's side (ra_common/signed.py, ra-turn sign/check decision)
- the bridge's decision turn: read-only (jobfail record), its own prompt with the findings, no Retry button
"""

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
from support import live_turn

support.stub_boto3()
from chat import dev_chat  # noqa: E402
from devjobs import dev_jobs, dev_job_cards, dev_job_decision, dev_job_leases, job_failures  # noqa: E402
from devjobs.job_queue import job_claim_lock  # noqa: E402
import ra_common.activity  # noqa: E402
from ra_common import Refused, signed, turn  # noqa: E402
from test_dev_jobs_sessions import JobHarness, PR_BODY, REVIEW_APPROVE, REVIEW_CHANGES  # noqa: E402
from test_job_failures import OWNER, BridgeBase, failed_job  # noqa: E402

JOB = "abcdef"
KEY = bytes(range(32))
ENV_WITHOUT_KIND = {k: v for k, v in os.environ.items() if k != "RA_TASK_KIND"}
REVIEW_RARE = ('```json\n{"verdict": "changes", "summary": "Still one bug.", "findings": [{"file": "host/x.py", '
               '"line": 9, "severity": "major", "trigger": "rare", "rule": "R7", "issue": "loop ends early"}]}\n```')


def last_event(directory):
    files = sorted(glob.glob(os.path.join(directory, "*.jsonl")))
    return json.loads(pathlib.Path(files[-1]).read_text().splitlines()[-1]) if files else None


class PauseTest(JobHarness):
    def setUp(self):
        super().setUp()
        self.heads = iter(f"h{i}" for i in range(20))
        shutil.rmtree(support.JOB_FAILURES / "spool", ignore_errors=True)
        self.replies = [("dev-1", PR_BODY.format(what="first try")), ("rev-1", REVIEW_CHANGES),
                        ("dev-2", "Fixed.\n\n" + PR_BODY.format(what="fixed")), ("rev-1", REVIEW_RARE)]
        for name, value in (("POLL", 0),):
            p = mock.patch.object(dev_job_decision, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.seen, self.final_checks = [], []
        support.SIGNED_JOBS[JOB] = int(time.time())  # root let it run, so root keeps its pause
        self.addCleanup(support.SIGNED_JOBS.pop, JOB, None)
        self.addCleanup(support.PAUSED_JOBS.pop, JOB, None)
        p = mock.patch.object(dev_jobs.Runner, "final_check", lambda runner: self.final_checks.append(1))
        p.start()
        self.addCleanup(p.stop)

    def decide(self, choice, sleeps_first=0):
        """While the job waits: record what it looks like, then the owner's choice through agent-dev decide."""
        count = [0]

        def sleep(_):
            count[0] += 1
            if count[0] == 1:
                self.seen.append(dev_jobs.load_job(JOB))
            if count[0] == sleeps_first + 1 and choice:
                self.agent_dev("decide", JOB, choice)
            if choice == "continue":
                self.assertLessEqual(count[0], sleeps_first + 1, "a free slot needs no further polling")
        return mock.patch.object(dev_job_decision.time, "sleep", sleep)

    def agent_dev(self, *argv, env=None):
        tool = support.load_tool("agent-dev")
        with mock.patch.dict(os.environ, env or ENV_WITHOUT_KIND, clear=True), \
                mock.patch.object(sys, "argv", ["agent-dev", *argv]), mock.patch("sys.stdout", io.StringIO()) as out:
            tool.main()
        return out.getvalue()

    def test_round_two_findings_pause_for_the_owner(self):
        with self.decide("stop"):
            job, verdict = self.run_job()
        (waiting,) = self.seen
        d = waiting["decision"]
        self.assertEqual((waiting["status"], d["state"], d["round"]), ("running", "waiting", 2))
        self.assertEqual(d["findings"], ["major · rare · R7 · host/x.py:9: loop ends early"])
        self.assertTrue(dev_job_leases.needs_decision(waiting))
        card = dev_job_cards.job_card(waiting)
        self.assertIn("needs decision", card)
        self.assertIn(f"agent-dev decide {JOB}", card)
        self.assertIsNone(dev_job_leases.blocked({"id": "q", "repo": "other"}, [waiting], 1, 9999, 0),
                          "a waiting job runs no agent: it doesn't use a slot")
        self.assertEqual(dev_job_leases.blocked({"id": "q", "repo": "r"}, [waiting], 2, 9999, 0),
                         f"lease overlap with {JOB} in r", "its lease still counts")
        spool = sorted(p.name for p in job_failures.SPOOL.iterdir())
        self.assertEqual(len(spool), 1)
        self.assertTrue(spool[0].endswith(f"-{JOB}.decide.json"))
        self.assertEqual(len(self.calls), 4, "no fix round 2 before the decision")
        events = [(e["outcome"], e.get("reason")) for e in support.agent_actions("dev_job.decision")]
        self.assertIn(("ok", "pause"), events)

    def test_continue_runs_fix_round_two_and_review_round_three(self):
        self.replies += [("dev-3", "Fixed again.\n\n" + PR_BODY.format(what="again")), ("rev-1", REVIEW_APPROVE)]
        with self.decide("continue", sleeps_first=2):
            job, verdict = self.run_job()
        self.assertEqual((verdict, job["round"], len(self.calls)), ("approve", 3, 6))
        self.assertIn("fix round 2", self.calls[4][1])
        self.assertEqual(job["decision"]["state"], "continue")
        self.assertEqual(self.final_checks, [1])

    def fill_slots(self):
        self.enterContext(mock.patch.object(dev_job_leases, "max_parallel", return_value=2))
        for job_id, status in (("first1", "running"), ("second", "running"), ("queued", "queued")):
            dev_jobs.save_job({"id": job_id, "repo": job_id, "status": status})

    def test_continue_waits_for_a_slot_and_resumes_ahead_of_queued_jobs(self):
        self.fill_slots()
        self.replies += [("dev-3", "Fixed again.\n\n" + PR_BODY.format(what="again")), ("rev-1", REVIEW_APPROVE)]
        monotonic = time.monotonic
        offset = 0
        polls = 0

        def sleep(_):
            nonlocal polls, offset
            polls += 1
            self.assertEqual(len(self.calls), 4, "fix round must still be paused")
            if polls == 1:
                self.agent_dev("decide", JOB, "continue")
                return
            waiting = dev_jobs.load_job(JOB)
            self.assertEqual((waiting["status"], waiting["decision"]["state"]), ("running", "slot_wait"))
            self.assertEqual(dev_job_leases.lease_of(waiting), ["**"])
            for args in (("list",), ("show", JOB)):
                self.assertIn("waiting for a free slot", self.agent_dev(*args))
            with self.assertRaisesRegex(SystemExit, "isn't waiting for a decision"):
                self.agent_dev("decide", JOB, "stop")
            self.assertFalse(dev_job_decision.decision_path(JOB).exists())
            if polls == 2:
                offset += dev_job_decision.TIMEOUT + 10
                return
            self.assertEqual(polls, 3, "the job resumes when a slot frees")
            dev_jobs.save_job(dict(dev_jobs.load_job("first1"), status="done"))
            # The worker's next scheduling pass comes before the waiting thread polls again.
            start, waits = dev_jobs.startable(dev_jobs.list_jobs(), mem_mb=4000)
            self.assertEqual(start, [])
            self.assertIn("waiting for a free slot", waits["queued"])

        with mock.patch.object(dev_job_decision.time, "sleep", sleep), \
                mock.patch.object(dev_job_decision.time, "monotonic", side_effect=lambda: monotonic() + offset):
            job, verdict = self.run_job()
        self.assertEqual((verdict, job["decision"]["state"], len(self.calls)), ("approve", "continue", 6))
        events = [e.get("reason") for e in support.agent_actions("dev_job.decision")
                  if e["trace_id"] == job["trace_id"]]
        self.assertEqual(events, ["pause", "slot_wait", "continue"])

    def test_submitted_continue_has_priority_before_and_during_verification(self):
        self.fill_slots()
        self.replies += [("dev-3", "Fixed again.\n\n" + PR_BODY.format(what="again")), ("rev-1", REVIEW_APPROVE)]
        check_decision = dev_job_decision.turn_record.check_decision

        def check_queue():
            with dev_job_leases.LOCK, job_claim_lock():
                self.assertTrue(dev_job_leases.needs_decision(dev_jobs.load_job(JOB)))
                start, waits = dev_jobs.startable(dev_jobs.list_jobs(), mem_mb=4000)
            self.assertEqual(start, [])
            self.assertIn("waiting for a free slot", waits["queued"])

        def sleep(_):
            self.assertEqual(len(self.calls), 4)
            self.agent_dev("decide", JOB, "continue")
            dev_jobs.save_job(dict(dev_jobs.load_job("first1"), status="done"))
            check_queue()  # The scheduler runs before the waiting job polls.
            with self.assertRaisesRegex(SystemExit, "already pending"):
                self.agent_dev("decide", JOB, "stop")
            self.assertEqual(support.agent_actions("dev_job.decide")[-1]["reason"], "already_submitted")

        def verify(*args, **kwargs):
            checked = check_decision(*args, **kwargs)
            check_queue()  # Root checked the file, but the runner has yet to claim the slot.
            return checked

        with mock.patch.object(dev_job_decision.time, "sleep", side_effect=sleep) as poll, \
                mock.patch.object(dev_job_decision.turn_record, "check_decision", side_effect=verify):
            job, verdict = self.run_job()
        poll.assert_called_once()
        self.assertEqual((verdict, job["decision"]["state"], len(self.calls)), ("approve", "continue", 6))

    def test_cancel_while_waiting_for_a_slot(self):
        self.check_cancel_while_waiting_for_a_slot(lambda: self.agent_dev("cancel", JOB))

    def test_stopjob_while_waiting_for_a_slot(self):
        self.check_cancel_while_waiting_for_a_slot(lambda: dev_jobs.telegram_command(f"/stopjob {JOB}"))

    def check_cancel_while_waiting_for_a_slot(self, cancel):
        self.fill_slots()
        polls = 0

        def sleep(_):
            nonlocal polls
            polls += 1
            if polls == 1:
                self.agent_dev("decide", JOB, "continue")
            else:
                self.assertEqual(polls, 2, "the runner must stop polling after cancellation")
                self.assertTrue(dev_job_leases.waiting_for_slot(dev_jobs.load_job(JOB)))
                self.assertIn("stopping", cancel())

        with mock.patch.object(dev_job_decision.time, "sleep", sleep), self.assertRaises(dev_jobs.Cancelled):
            self.run_job()
        self.assertEqual((dev_jobs.load_job(JOB)["decision"]["state"], len(self.calls)), ("cancelled", 4))

    def test_accept_ends_accepted_with_followups(self):
        self.fill_slots()
        with self.decide("accept"):
            job, verdict = self.run_job()
        self.assertEqual((verdict, job["verdict"], len(self.calls)), ("accepted", "accepted", 4))
        self.assertEqual(self.final_checks, [1], "the same final check an approval gets")
        self.assertEqual(dev_job_cards.job_state(dict(job, status="done"), dev_jobs.datetime.now(dev_jobs.timezone.utc)),
                         "done · accepted with follow-ups")
        self.assertTrue(dev_jobs.dev_job_gates.full_approval(dict(job, status="done")))
        comment = dev_job_decision.accepted_comment(job, 2, [json.loads(REVIEW_RARE[8:-4])["findings"][0]])
        self.assertIn("accepted with follow-ups", comment)
        self.assertIn("- host/x.py:9: loop ends early", comment)

    def test_accept_posts_the_followups_on_the_pr(self):
        runner = dev_jobs.Runner({"id": JOB, "repo": "r", "task": "T", "agent": "claude"}, None, None)
        self.addCleanup(runner.logf.close)
        runner.pr_number = 7
        posted = []
        runner.pr_comment = lambda number, body, stage: posted.append((number, stage, body))
        result = json.loads(REVIEW_RARE[8:-4])
        runner.accept_findings(2, result)
        self.assertEqual(runner.followup_findings, result["findings"])
        ((number, stage, body),) = posted
        self.assertEqual((number, stage), (7, "accept"))
        self.assertIn("loop ends early", body)

    def test_stop_ends_with_findings_left(self):
        self.fill_slots()
        with self.decide("stop"):
            job, verdict = self.run_job()
        self.assertEqual((verdict, len(self.calls), self.final_checks), ("changes", 4, []))
        self.assertEqual(job["decision"]["state"], "stop")

    def check_keep_awake(self, choice, expected):
        """Every decision state change wakes the worker's keep_awake thread; only "waiting" drops the hold."""
        from devjobs import dev_job_worker
        real_update, seen = dev_jobs.Runner.update, []

        def update(runner, **kw):
            dev_job_worker.AWAKE.clear()
            real_update(runner, **kw)
            if "decision" in kw:
                seen.append((kw["decision"]["state"], dev_job_worker.AWAKE.is_set(),
                             dev_job_worker.awake_job_ids([JOB], [runner.job])))
        if choice == "continue":
            self.replies += [("dev-3", "Fixed again.\n\n" + PR_BODY.format(what="again")), ("rev-1", REVIEW_APPROVE)]
        with self.decide(choice), mock.patch.object(dev_jobs.Runner, "update", update):
            self.run_job()
        self.assertEqual(seen, [("waiting", True, [])] + [(state, True, [JOB]) for state in expected])

    def test_a_waiting_job_holds_the_host_again_after_continue(self):
        self.check_keep_awake("continue", ["slot_wait", "continue"])

    def test_a_waiting_job_holds_the_host_again_after_accept(self):
        self.check_keep_awake("accept", ["accept"])

    def test_a_waiting_job_holds_the_host_again_after_stop(self):
        self.check_keep_awake("stop", ["stop"])

    def test_no_decision_in_time_ends_with_findings_left(self):
        with self.decide(None), mock.patch.object(dev_job_decision, "TIMEOUT", -1):
            job, verdict = self.run_job()
        self.assertEqual((verdict, job["decision"]["state"], len(self.calls)), ("changes", "timeout", 4))
        self.assertIn(("ok", "timeout"), [(e["outcome"], e.get("reason"))
                                          for e in support.agent_actions("dev_job.decision")])

    def test_an_unsigned_decision_is_ignored(self):
        count = [0]

        def sleep(_):
            count[0] += 1
            if count[0] == 1:  # written straight into the queue, no root signature
                dev_job_decision.decision_path(JOB).write_text(json.dumps({"job": JOB, "choice": "continue"}))
            elif count[0] == 2:
                self.agent_dev("decide", JOB, "stop")
        with mock.patch.object(dev_job_decision.time, "sleep", sleep):
            job, verdict = self.run_job()
        self.assertEqual((verdict, job["decision"]["state"]), ("changes", "stop"))
        refused = [e for e in support.agent_actions("dev_job.decision") if e["outcome"] == "refused"]
        self.assertTrue(refused and refused[-1]["reason"] == "root_refused")

    def test_the_pause_is_kept_by_root_with_what_a_new_worker_needs(self):
        with self.decide("stop"):
            self.run_job()
        (waiting,) = self.seen
        kept = support.PAUSED_JOBS[JOB]
        self.assertEqual(waiting["decision"]["since_epoch"], kept["since"])
        self.assertEqual((kept["commit"], kept["pr"]), (waiting["review_commit"], waiting.get("pr_number")))
        self.assertIn("pause_job", [verb for verb, _ in support.ROOT_CALLS])
        saved = dev_job_decision.load_pause(JOB)
        self.assertEqual((saved["round"], saved["result"]["verdict"]), (2, "changes"))
        self.assertIn("fixed", saved["summary"], "the last dev summary: fix round 1's")

    def test_a_pause_root_did_not_keep_still_waits(self):
        support.SIGNED_JOBS.pop(JOB)
        saved = []

        def sleep(_):
            saved.append(dev_job_decision.pause_path(JOB).exists())
            self.agent_dev("decide", JOB, "stop")
        with mock.patch.object(dev_job_decision.time, "sleep", sleep):
            job, verdict = self.run_job()
        self.assertEqual((verdict, job["decision"]["state"], saved), ("changes", "stop", [False]))
        refused = [e for e in support.agent_actions("dev_job.decision")
                   if e["outcome"] == "refused" and e["trace_id"] == job["trace_id"]]
        self.assertEqual((refused[0]["reason"], refused[0]["meta"].get("stage")), ("root_refused", "pause"))

    def test_a_continuation_never_pauses(self):
        self.assertFalse(dev_jobs.Runner.needs_decision(mock.Mock(job={"continues": {"pr": 3}}), 2))
        self.assertFalse(dev_jobs.Runner.needs_decision(mock.Mock(job={"sync": True}), 2))
        self.assertTrue(dev_jobs.Runner.needs_decision(mock.Mock(job={}), 2))
        self.assertFalse(dev_jobs.Runner.needs_decision(mock.Mock(job={}), 1))


class AgentDevDecideTest(PauseTest.__base__):
    """agent-dev decide outside a running job."""

    def setUp(self):
        super().setUp()
        self.job = {"id": JOB, "repo": "r", "task": "T", "status": "running", "trace_id": None,
                    "decision": {"state": "waiting", "since": dev_jobs.now_iso(), "round": 2, "findings": []}}
        dev_jobs.save_job(self.job)

    def agent_dev(self, *argv, env=None):
        return PauseTest.agent_dev(self, *argv, env=env)

    def test_signed_decision_file(self):
        out = self.agent_dev("decide", JOB, "accept")
        self.assertIn(f"Decision for job {JOB}: accept", out)
        stamp = json.loads(dev_job_decision.decision_path(JOB).read_text())
        self.assertEqual((stamp["job"], stamp["choice"]), (JOB, "accept"))
        req = {"job": JOB, "since": int(time.time()) - 5, "decision": stamp}
        self.assertEqual(signed.check_decision(support.SIGN_KEY, req, int(time.time()), {})[:2], (JOB, "accept"))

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
        dev_jobs.save_job(dict(self.job, decision={"state": "continue"}))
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
                               ("before this pause", dict(req, since=self.now + 3600), {}),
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
                     "DECIDED_FILE": os.path.join(self.tmp, "decided.json")}.items():
            p = mock.patch.object(self.rt, k, v)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(self.rt.files, "is_root", lambda: True)
        p.start()
        self.addCleanup(p.stop)
        self.now = int(time.time())

    def ra_turn(self, argv, obj, cgroup=None):
        with mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                mock.patch.object(turn, "proc_cgroup", lambda pid, proc=None: cgroup), \
                mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("sys.stderr", io.StringIO()) as err:
            code = self.rt.main(argv, stdin=io.BytesIO(json.dumps(obj).encode()), now=self.now)
        return code, out.getvalue(), err.getvalue()

    def test_sign_then_check_once_from_the_runner(self):
        code, out, _ = self.ra_turn(["sign", "decision"], {"job": JOB, "choice": "accept"})
        self.assertEqual(code, 0)
        req = {"job": JOB, "since": self.now - 10, "decision": json.loads(out)}
        code, _, err = self.ra_turn(["check", "decision"], req)
        self.assertEqual(code, 3)
        self.assertIn("only the dev-job runner", err)
        code, out, _ = self.ra_turn(["check", "decision"], req, cgroup=self.rt.JOBS_CGROUP)
        self.assertEqual((code, json.loads(out)), (0, {"job": JOB, "choice": "accept"}))
        act = last_event(ra_common.activity.ACTIVITY_DIR)
        self.assertEqual((act["source"], act["action"], act["outcome"], act["request_id"], act["actor"]),
                         ("job", "decide", "done", JOB, "owner"))
        code, _, err = self.ra_turn(["check", "decision"], req, cgroup=self.rt.JOBS_CGROUP)
        self.assertEqual(code, 3)
        self.assertIn("already used", err)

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
        self.paused(**self.set_up_dev_chat())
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
        self.paused(**self.set_up_dev_chat(conversation=False))
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.DEV_CHAT, None))
        self.assertEqual(self.tg.sent[0]["chat_id"], self.DEV_CHAT)

    def test_origin_group_the_owner_left_uses_dev_chat(self):
        self.paused(**self.set_up_dev_chat(origin_member="left"))
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.DEV_CHAT, None))

    def test_origin_membership_is_checked_again_before_resuming(self):
        self.paused(**self.set_up_dev_chat())
        job_failures.tick(self.bridge, self.now)
        self.tg.answers["getChatMember"] = lambda params: {
            "ok": True,
            "result": {"status": "left" if str(params["chat_id"]) == self.ORIGIN_CHAT else "member"},
        }
        self.work_once()
        (call,) = self.calls
        self.assertEqual((call["chat"], call["session"]), (self.DEV_CHAT, None))

    def test_failed_resume_uses_dev_chat(self):
        self.paused(**self.set_up_dev_chat())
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

    def paused(self, **kw):
        job = failed_job(JOB, status="running", finished=None, pr_url="https://github.com/o/r/pull/7",
                         decision={"state": "waiting", "since": dev_jobs.now_iso(), "round": 2,
                                   "findings": ["major · rare · R7 · host/x.py:9: loop ends early"]}, **kw)
        job_failures.report_decision(job, now=self.now)
        return job

    def test_one_read_only_turn_with_the_findings(self):
        self.paused()
        self.chat_with()
        job_failures.tick(self.bridge, self.now)
        job_failures.tick(self.bridge, self.now + 20)
        self.assertEqual(len(self.bridge.pending), 1)
        self.work_once()
        (call,) = self.calls
        self.assertEqual(call["task_kind"], "jobfail", "root records it read-only: agent-dev decide is refused")
        self.assertEqual((call["trace"]["entry"], call["trace"]["task_id"]), ("jobfail", f"jobdecide-{JOB}"))
        for want in (f"Background dev job {JOB} is paused", "major · rare · R7 · host/x.py:9: loop ends early",
                     f"agent-dev decide {JOB} continue|accept|stop", "**accept**", "24 h",
                     "https://github.com/o/r/pull/7"):
            self.assertIn(want, call["text"])
        sent = self.tg.sent[0]
        self.assertTrue(sent["text"].startswith(f"**🛠 Job {JOB} needs a decision · Fix the loop**"))
        self.assertFalse(sent.get("buttons"), "no Retry button")
        job_failures.tick(self.bridge, self.now + 120)
        self.assertEqual(self.bridge.pending, {}, "once per pause")

    def test_not_run_once_the_job_stopped_waiting(self):
        self.paused()
        dev_jobs.save_job(dict(dev_jobs.load_job(JOB), status="done", decision={"state": "timeout"}))
        job_failures.tick(self.bridge, self.now)
        self.assertEqual(self.bridge.pending, {})

    def test_a_failure_of_the_same_job_is_still_investigated(self):
        self.paused()
        job_failures.tick(self.bridge, self.now)
        self.work_once()
        dev_jobs.save_job(dict(dev_jobs.load_job(JOB), status="failed", finished=dev_jobs.now_iso()))
        job_failures.report(dev_jobs.load_job(JOB), now=self.now + 30)
        job_failures.tick(self.bridge, self.now + 60)
        self.assertEqual(len(self.bridge.pending), 1)


if __name__ == "__main__":
    unittest.main()
