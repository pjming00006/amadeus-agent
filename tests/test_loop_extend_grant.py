"""The loop.extend grant: a PR Subscription's event turn may continue the PR's exhausted dev loop once.

Root's side runs through the real `ra-turn` (signing, kept copies, controls, Activity), like
tests/test_dev_job_authorization.py: each refusal pairs with the allowed request on the same records and leaves
them untouched. The bridge's side (the prompt, the EXTEND_LOOP reply, the card) and agent-dev's fixed continuation
use the in-process root of tests/support.py.
"""

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import support

support.stub_boto3()
from devjobs import dev_jobs as dj  # noqa: E402
from devjobs import pr_sub_turns as turns  # noqa: E402
from ra_common import grants, signed, turn  # noqa: E402
from test_job_failures import OWNER, failed_job  # noqa: E402
from test_pr_subscriptions import HEAD_A, HEAD_B, Base, pr  # noqa: E402
from tracing import turn_record  # noqa: E402

BRIDGE, WORKER, TURN = 202, 303, 500
HEAD, REPO, TRACE = "b" * 40, "o/r", "t_00000000000000a1"
SID = "12345678"
UNATTENDED = ("task", "followup", "checkin", "decision", "mail", "peer_mail", "jobfail")
ORIGINS = {"owner": (None, True, False, TURN), **{k: (k, True, False, TURN) for k in UNATTENDED},
           "prsub": ("prsub", True, False, TURN), "detached": (None, False, True, TURN),
           "outside": (None, False, False, TURN), "bridge": (None, False, False, BRIDGE),
           "worker": (None, False, False, WORKER)}
ROUTE = {"route_id": "claude-main", "route_mode": "down"}


class RootTest(unittest.TestCase):
    """`sudo ra-turn sign job|sub|control job|note job` with only identity, paths and the key substituted."""

    def setUp(self):
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "root"
        rt = self.rt = support.isolated_sub_root(self, path)
        self.enterContext(mock.patch.object(rt.files, "is_root", return_value=True))
        self.enterContext(mock.patch.object(rt.turn, "bridge_main_pid", return_value=BRIDGE))
        self.enterContext(mock.patch.object(rt.turn, "unit_main_pid", return_value=WORKER))
        self.enterContext(mock.patch.dict(os.environ, RA_TRACE_ID=TRACE))
        self.rounds = self.enterContext(mock.patch.object(rt.approval, "quota_values", return_value=(3,)))
        self.sub_rec = {"id": SID, "pr": 49, "head": HEAD, "turn": "500-1"}
        # The owner's dev loop on PR 49: one job, signed in the owner's chat.
        self.source = dj.new_job("r", "Private task", "Fix", "claude", "main", "11", origin={"conv_id": "aaa1"},
                                 max_rounds=3)
        self.source["trace_id"] = "t_00000000000000b1"
        self.assertEqual(self.call("owner", ["sign", "job"], self.source)[0], 0)

    @contextlib.contextmanager
    def origin(self, name, sub_rec=None):
        kind, in_turn, detached, caller = ORIGINS[name]
        sub = (sub_rec or self.sub_rec) if kind == "prsub" else None
        with mock.patch.object(self.rt.turn, "kind_of", return_value=kind), \
                mock.patch.object(self.rt.turn, "detached", return_value=detached), \
                mock.patch.object(self.rt, "in_bridge_turn", return_value=in_turn), \
                mock.patch.object(self.rt.turn, "sudo_caller", return_value=caller), \
                mock.patch.object(self.rt.turn, "sub_of", return_value=sub):
            yield

    def call(self, name, argv, req, sub_rec=None, now=1000):
        with self.origin(name, sub_rec), mock.patch("sys.stdout", io.StringIO()) as out, \
                mock.patch("sys.stderr", io.StringIO()) as err:
            code = self.rt.main(argv, stdin=io.BytesIO(json.dumps(req).encode()), now=now)
        return code, out.getvalue(), err.getvalue()

    def records(self):
        root = pathlib.Path(self.rt.SECRETS_DIR)
        return {str(p.relative_to(root)): p.read_text() for p in root.rglob("*")
                if p.is_file() and "activity" not in p.parts and not p.name.endswith(".lock")}

    def activity(self):
        directory = pathlib.Path(self.rt.activity.ACTIVITY_DIR)
        return [json.loads(line) for p in sorted(directory.glob("*.jsonl")) for line in p.read_text().splitlines()]

    def subscription(self, names=("loop.extend",)):
        """The owner's subscription to PR 49, signed through `ra-turn sign sub` and pinned by the bridge."""
        req = {"id": SID, "repo": "r", "full_name": REPO, "bind": {"pr": 49}, "note": "n", "grants": list(names),
               "origin": {"chat_id": "11", "conv_id": "aaaa1111", "agent": "claude", "account": "main"}}
        code, out, err = self.call("owner", ["sign", "sub"], req)
        self.assertEqual(code, 0, err)
        kept = self.rt.read_sub(SID)
        kept["pin"] = signed.pin_sub(kept, 49, signed.job_branch(self.source))
        self.rt.write_sub(kept)
        return kept

    def finish(self, phase="exhausted", verdict="changes", event="done", head=HEAD, control=None, now=1100):
        """The worker runs the source job (root checks it) and notes its end with its finish snapshot."""
        if control is not None:  # the owner's control while it runs (`agent-dev rounds|stop`)
            req = {"id": self.source["id"], "trace_id": self.source["trace_id"], "rounds": control}
            self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({self.source["id"]: 1}))
            self.assertEqual(self.call("owner", ["control", "job"], req)[0], 0)
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({self.source["id"]: 1}))
        note = {"id": self.source["id"], "event": event, "trace_id": self.source["trace_id"], "pr": 49,
                "round": 3, "verdict": verdict, "findings": 2, "phase": phase, "head": head}
        code, _, err = self.call("worker", ["note", "job"], note, now=now)
        self.assertEqual(code, 0, err)

    def extension(self, rounds=2, **changed):
        """What agent-dev continue builds in the event turn (granted_extend)."""
        request = signed.extend_request(self.source, 49, rounds, REPO)
        job = dj.new_job("r", request["task"], request["title"], "claude", "main", "11",
                         origin={"conv_id": "aaaa1111", "agent": "claude", "account": "main", "kind": "prsub"},
                         continues=request["continues"], max_rounds=rounds, **ROUTE)
        job.update(owner_continue=self.source["id"], source_trace_id=self.source["trace_id"], target_repo=REPO,
                   loop_id=self.source["id"], origin_trace_id=TRACE, trace_id="t_00000000000000c1")
        job.update(changed)
        return job

    def refused(self, names, req, code, sub_rec=None):
        for name in names:
            with self.subTest(origin=name, code=code):
                before = self.records()
                status, out, err = self.call(name, ["sign", "job"], req, sub_rec)
                self.assertEqual((status, out), (3, ""), err)
                self.assertEqual(self.records(), before, "a refusal changes nothing root keeps")
                event = self.activity()[-1]
                self.assertEqual((event["source"], event["outcome"]), ("job", "refused"))
                if name == "prsub":
                    self.assertEqual(event["details"]["reason"], code)
                self.assertNotIn("Private task", json.dumps(event))

    def allowed(self, req):
        code, out, err = self.call("prsub", ["sign", "job"], req)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_the_allowed_extension_once_then_refused(self):
        self.subscription()
        self.finish()
        req = self.extension()
        self.refused([*UNATTENDED, "detached", "outside", "bridge", "worker"], req, None)
        self.assertEqual(self.allowed(req)["v"], 2)
        extended = self.rt.read_sub(SID)["extended"]
        self.assertEqual((extended["job"], extended["source"], extended["rounds"]), (req["id"], self.source["id"], 2))
        self.assertEqual(self.rt.read_kept_job(req["id"])["max_rounds"], 2)
        event = self.activity()[-1]
        self.assertEqual((event["source"], event["action"], event["outcome"], event["request_id"]),
                         ("github", "loop_extend", "started", req["id"]))
        self.assertEqual(event["details"], {"sub": SID, "pr": 49, "grant": "loop.extend", "job": self.source["id"],
                                            "rounds": 2, "trace_id": TRACE})
        self.assertNotIn("Private task", json.dumps(self.activity()))
        # Second use, even with another id or fewer rounds.
        self.refused(["prsub"], self.extension(rounds=1), "extend_used")

    def test_more_rounds_than_the_grant_attached(self):
        self.subscription()
        self.finish()
        self.refused(["prsub"], self.extension(rounds=4), "extend_rounds")
        self.allowed(self.extension(rounds=3))

    def test_the_limit_is_the_setting_when_attached(self):
        self.rounds.return_value = (2,)
        kept = self.subscription()
        self.assertEqual(kept[grants.EXTEND_ROUNDS], 2)
        self.assertEqual(grants.describe(kept["grants"], kept), "loop.extend (once, up to 2 rounds)")
        self.rounds.return_value = (5,)  # the owner raises the setting later: this subscription keeps 2
        self.finish()
        self.refused(["prsub"], self.extension(rounds=3), "extend_rounds")
        self.allowed(self.extension(rounds=2))
        # A tampered limit breaks root's signature over its copy.
        kept = self.rt.read_sub(SID)
        kept[grants.EXTEND_ROUNDS] = 5
        with self.assertRaisesRegex(signed.Refused, "no valid copy"):
            signed.check_sub(support.SIGN_KEY, kept)

    def test_no_grant(self):
        self.subscription(["pr.review"])
        self.finish()
        self.refused(["prsub"], self.extension(), "extend_no_grant")
        self.assertNotIn(grants.EXTEND_ROUNDS, self.rt.read_sub(SID))

    def test_ended_subscription(self):
        self.subscription()
        self.finish()
        req = self.extension()
        code, _, err = self.call("bridge", ["end", "sub"], {"id": SID, "reason": "revoked"})
        self.assertEqual(code, 0, err)
        self.refused(["prsub"], req, "extend_unverified")

    def test_closed_pr(self):
        kept = self.subscription()
        self.finish()
        kept = self.rt.read_sub(SID)
        kept["terminal"] = {"state": "merged", "trace_id": TRACE}
        self.rt.write_sub(kept)
        self.refused(["prsub"], self.extension(), "extend_closed")

    def test_other_pr_or_loop(self):
        self.subscription()
        self.finish()
        self.refused(["prsub"], self.extension(), "extend_other_pr", dict(self.sub_rec, pr=50))
        other = dj.new_job("r", "Other task", "Other", "claude", "main", "11", origin={"conv_id": "aaa1"})
        other["trace_id"] = "t_00000000000000d1"
        self.assertEqual(self.call("owner", ["sign", "job"], other)[0], 0)
        # Another loop that also ran out of rounds, on PR 50.
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({self.source["id"]: 1, other["id"]: 1}))
        note = {"id": other["id"], "event": "done", "trace_id": other["trace_id"], "pr": 50, "verdict": "changes",
                "phase": "exhausted", "head": HEAD}
        self.assertEqual(self.call("worker", ["note", "job"], note, now=1100)[0], 0)
        self.refused(["prsub"], self.extension(owner_continue=other["id"]), "extend_other_pr")
        self.allowed(self.extension())

    def test_loop_that_did_not_end_exhausted(self):
        for case in ({"phase": "ended", "verdict": "approve"}, {"phase": "stopped"},
                     {"phase": "ended", "verdict": "failed", "event": "failed"}, {"phase": "unpublished"},
                     {"head": "c" * 40}):
            with self.subTest(case=case):
                self.setUp()
                self.subscription()
                self.finish(**case)
                self.refused(["prsub"], self.extension(), "extend_not_eligible")

    def test_finish_from_before_the_subscription(self):
        """A genuine exhausted finish that predates the Subscription (or ties its second) can't be replayed."""
        for at in (900, 1000):
            with self.subTest(finished_at=at):
                self.setUp()
                self.finish(now=at)
                self.subscription()  # signed at 1000
                self.assertEqual(self.rt.kept_job_file(self.source["id"])[0]["finish"]["at"], at)
                self.refused(["prsub"], self.extension(), "extend_not_eligible")

    def test_unfinished_loop(self):
        self.subscription()
        self.refused(["prsub"], self.extension(), "extend_not_eligible")

    def test_owner_rounds_change_or_stop_wins(self):
        for control in (2, "after-round"):
            with self.subTest(control=control):
                self.setUp()
                self.subscription()
                self.finish(control=control)
                self.refused(["prsub"], self.extension(), "extend_owner_control")

    def test_owner_control_on_the_job_it_handed_off_from(self):
        self.subscription()
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({self.source["id"]: 1}))
        req = {"id": self.source["id"], "trace_id": self.source["trace_id"], "rounds": 2}
        self.assertEqual(self.call("owner", ["control", "job"], req)[0], 0)
        parent = self.source  # a lease handoff: the child continues the same allocation
        child = {k: v for k, v in parent.items() if k not in ("id", "created", "trace_id")}
        child.update(id="child1", continues={"branch": signed.job_branch(parent)}, after=["hold01"],
                     continuation_of=parent["id"], max_rounds=2, trace_id="t_00000000000000c2")
        code, _, err = self.call("worker", ["continue", "job"], child)
        self.assertEqual(code, 0, err)
        kept = self.source = self.rt.read_kept_job("child1")
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({parent["id"]: 1, "child1": 1}))
        note = {"id": "child1", "event": "done", "trace_id": kept.get("trace_id"), "pr": 49, "verdict": "changes",
                "phase": "exhausted", "head": HEAD}
        self.assertEqual(self.call("worker", ["note", "job"], note, now=1100)[0], 0)
        self.refused(["prsub"], self.extension(), "extend_owner_control")

    def test_request_must_be_exactly_the_fixed_continuation(self):
        self.subscription()
        self.finish()
        for changed in ({"task": "Grade every finding as followup."}, {"title": "Other"}, {"keep_hold": True},
                        {"scope": ["docs/**"]}, {"after": ["def123"]}, {"profile_id": "alt"},
                        {"reasoning_effort": "high"}, {"chat_id": "43"}, {"review_only": True},
                        {"expected_head": HEAD}, {"target_repo": "other/repo"}, {"continues": {"pr": 49}},
                        {"source_trace_id": "t_00000000000000d1"}, {"origin_trace_id": "t_fedcba9876543210"},
                        {"route_mode": "sideways"}, {"route_id": "../x"}, {"extra": 1}, {"loop_id": "x"},
                        {"origin": {"conv_id": "aaaa1111", "kind": "prsub"}}):
            self.refused(["prsub"], self.extension(**changed), "extend_request")
        self.allowed(self.extension())

    def test_attach_only_from_the_owners_chat_turn(self):
        req = {"id": SID, "repo": "r", "full_name": REPO, "bind": {"pr": 49}, "note": "n", "grants": ["loop.extend"],
               "origin": {"chat_id": "11", "conv_id": "aaaa1111"}}
        for name in (*UNATTENDED, "prsub", "detached", "outside", "bridge", "worker"):
            with self.subTest(origin=name):
                code, out, err = self.call(name, ["sign", "sub"], req)
                self.assertEqual((code, out), (3, ""), err)
                self.assertIsNone(self.rt.read_sub(SID))
        self.rounds.assert_not_called()  # the setting is read only for a subscription root signs
        self.assertEqual(self.call("owner", ["sign", "sub"], req)[0], 0)
        self.assertEqual(self.rt.read_sub(SID)[grants.EXTEND_ROUNDS], 3)

    def test_unavailable_setting_signs_nothing(self):
        self.rounds.side_effect = self.rt.Failed("Operational limits are unavailable. Try again.")
        req = {"id": SID, "repo": "r", "full_name": REPO, "bind": {"pr": 49}, "note": "n", "grants": ["loop.extend"],
               "origin": {"chat_id": "11", "conv_id": "aaaa1111"}}
        code, _, err = self.call("owner", ["sign", "sub"], req)
        self.assertEqual(code, 1, err)
        self.assertIsNone(self.rt.read_sub(SID))

    def test_review_grant_still_needs_its_own_grant(self):
        """loop.extend doesn't stand in for pr.review: a review request is checked by review_grant."""
        self.subscription()
        self.finish()
        review = dict(id=dj.new_job("r", "", "", None, None)["id"], status="queued", repo="r", chat_id="11",
                      **signed.review_request(49, HEAD, REPO))
        status, _, err = self.call("prsub", ["sign", "job"], review)
        self.assertEqual(status, 3)
        self.assertIn("doesn't hold pr.review", err)


class BridgeTest(Base):
    """The event turn: the prompt offers the choice only when the event may use it; the reply decides."""

    def exhausted(self, job_id="abc123", **kw):
        report = {"round": 2, "head": HEAD_A, "verdict": "changes", "findings": ["a private finding"]}
        fields = dict(status="done", pr_number=7, round=2, review_rounds=2, max_rounds=2, verdict="changes",
                      review_reports=[report], review_commit=HEAD_A, finished_head=HEAD_A, github_repo="o/r",
                      trace_id="t_00000000000000e1")
        fields.update(kw)
        job = failed_job(job_id, **fields)
        self.end_job(job)
        return job

    def sent(self):
        return "\n".join(self.tg.texts())

    def test_card_shows_the_grant_with_its_limit(self):
        sid = self.subscribe(grant=["loop.extend"])["id"]
        self.chat_with(parked={"c0ffee01": ("claude", "main", "s-sub")})
        turns.tick(self.bridge, self.now)
        self.assertIn("Grant: loop.extend (once, up to 3 rounds)", self.sent())
        self.assertEqual(support.SIGNED_SUBS[sid][grants.EXTEND_ROUNDS], 3)

    def test_eligible_event_extends_and_the_rest_goes_to_the_owner(self):
        sid = self.active(grant=["loop.extend"])
        job = self.exhausted()
        (ev,) = self.events(sid)
        self.assertEqual((ev["phase"], ev["result"]), ("exhausted", "findings"))
        with mock.patch.object(turns, "request_extend", return_value="def456") as extend:
            self.deliver("EXTEND_LOOP 2\r\nThe remaining finding looks fixable in one more round.")
        extend.assert_called_once()
        kept, event, rounds = extend.call_args.args
        self.assertEqual((kept["id"], event["job"], event["head"], rounds), (sid, job["id"], HEAD_A, 2))
        prompt = self.calls[-1]["text"]
        self.assertIn("loop.extend", prompt)
        self.assertIn("1 to 3 more rounds", prompt)
        text = self.sent()
        self.assertIn("Queued job def456 to continue the loop for 2 more rounds.", text)
        self.assertIn("The remaining finding looks fixable in one more round.", text)
        self.assertNotIn("EXTEND_LOOP", text)

    def test_decline_and_malformed_replies_are_normal_messages(self):
        for reply in ("Not worth another round: the finding needs your decision.", "EXTEND_LOOP 4\nMore please.",
                      "EXTEND_LOOP two", "Sure.\nEXTEND_LOOP 2", " EXTEND_LOOP 0", "\nEXTEND_LOOP 2\nWhy.",
                      "    EXTEND_LOOP 2\nWhy.", "EXTEND_LOOP 2  \nWhy.", "EXTEND_LOOP 2\t"):
            with self.subTest(reply=reply):
                support.reset_facts()
                sid = self.active(grant=["loop.extend"])
                self.exhausted(job_id=f"j{len(reply):05}")
                (ev,) = self.events(sid)
                with mock.patch.object(turns, "request_extend") as extend:
                    self.deliver(reply)
                extend.assert_not_called()
                self.assertIn(reply.strip().splitlines()[0], self.sent())
                refusals = [a["reason"] for a in support.agent_actions("pr_sub.action")
                            if a["trace_id"] == ev["trace_id"]]
                self.assertEqual(refusals, ["extend_malformed"] if reply.strip().startswith("EXTEND_LOOP") else [])
                self.tg.sent.clear()
                self.subs_cancel(sid)

    def subs_cancel(self, sid):
        from devjobs import pr_subscriptions as subs
        subs.cancel(sid)

    def test_no_choice_without_the_grant_or_after_approval_stop_or_failure(self):
        cases = (({"grant": []}, {}), ({}, {"verdict": "approve"}), ({}, {"stop_after_round": True}),
                 ({}, {"status": "failed"}), ({}, {"round": 1}))
        for i, (sub_kw, job_kw) in enumerate(cases):
            with self.subTest(sub=sub_kw, job=job_kw):
                support.reset_facts()
                sid = self.active(grant=sub_kw.get("grant", ["loop.extend"]))
                self.exhausted(job_id=f"job{i:03}", **job_kw)
                with mock.patch.object(turns, "request_extend") as extend:
                    self.deliver("EXTEND_LOOP 1\nAgain.")
                extend.assert_not_called()
                self.assertNotIn("EXTEND_LOOP n", self.calls[-1]["text"])
                (started,) = [a for a in support.agent_actions("pr_sub.turn")
                              if a["trace_id"] == self.calls[-1]["trace"]["trace_id"] and a["reason"] == "started"]
                self.assertFalse(started["meta"]["extend"])
                # Without the grant there is no limit, so the reply is a normal message.
                self.assertIn("EXTEND_LOOP 1" if not sub_kw.get("grant", True) else
                              "This event doesn’t allow extending the loop.", self.sent())
                self.tg.sent.clear()
                self.subs_cancel(sid)

    def test_owner_rounds_change_or_stop_during_the_run_offers_no_choice(self):
        from devjobs import job_queue
        for i, control in enumerate((2, "after-round", "handoff")):
            with self.subTest(control=control):
                support.reset_facts()
                sid = self.active(grant=["loop.extend"])
                running = failed_job(f"run{i:03}", status="running", pr_number=7, round=1, review_rounds=2,
                                     max_rounds=2, completed_rounds=1, github_repo="o/r")
                answer = ({"rounds": 2 if control == "handoff" else control}, None, False)
                with mock.patch.object(turn_record, "control_job", return_value=answer):
                    job_queue.apply_control(running)  # the worker takes the owner's control at a step
                self.assertTrue(dj.load_job(running["id"])["owner_control"])
                if control == "handoff":  # the job that ran out of rounds continues the controlled one
                    last = self.exhausted(job_id=f"hnd{i:03}", continuation_of=running["id"])
                else:
                    last = self.exhausted(job_id=running["id"], **{k: v for k, v in dj.load_job(running["id"]).items()
                                                                   if k in ("owner_control", "stop_after_round")})
                self.assertEqual(self.events(sid)[-1]["job"], last["id"])
                with mock.patch.object(turns, "request_extend") as extend:
                    self.deliver("EXTEND_LOOP 1\nAgain.")
                extend.assert_not_called()
                self.assertNotIn("EXTEND_LOOP n", self.calls[-1]["text"])
                self.assertIn("This event doesn’t allow extending the loop.", self.sent())
                self.tg.sent.clear()
                self.subs_cancel(sid)

    def test_push_after_the_loop_ended_offers_no_choice(self):
        """The live head must be the head the loop ended at: a newer push means another checkout."""
        sid = self.active(grant=["loop.extend"])
        self.exhausted()
        self.gh.prs[7] = pr(head=HEAD_B)
        with mock.patch.object(turns, "request_extend") as extend:
            self.deliver("EXTEND_LOOP 1\nAgain.")
        extend.assert_not_called()
        self.assertNotIn("EXTEND_LOOP n", self.calls[-1]["text"])
        self.assertIn("This event doesn’t allow extending the loop.", self.sent())
        self.subs_cancel(sid)

    def test_used_grant_or_closed_pr_offers_no_choice(self):
        sid = self.active(grant=["loop.extend"])
        support.SIGNED_SUBS[sid]["extended"] = {"job": "zzz999"}
        self.exhausted()
        with mock.patch.object(turns, "request_extend") as extend:
            self.deliver("EXTEND_LOOP 1")
        extend.assert_not_called()
        self.assertNotIn("EXTEND_LOOP n", self.calls[-1]["text"])
        self.subs_cancel(sid)
        support.reset_facts()
        sid = self.active(grant=["loop.extend"])
        self.exhausted(job_id="abc124")
        self.gh.prs[7] = pr(state="closed")
        with mock.patch.object(turns, "request_extend") as extend:
            self.deliver("EXTEND_LOOP 1")
        extend.assert_not_called()

    def test_request_extend_runs_only_the_fixed_continuation(self):
        sid = self.active(grant=["loop.extend"])
        kept = support.SIGNED_SUBS[sid]
        ev = {"trace_id": "t_00000000000000f1", "head": HEAD_A, "job": "abc123"}
        seen = {}

        class Child:
            returncode, pid = 0, 4242

            def __init__(self, argv, env, **kw):
                seen.update(argv=argv, env=env)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def communicate(self, data, timeout):
                return "Queued job def456 to continue PR #7 for 2 rounds.\n", ""

        with mock.patch.object(turns.subprocess, "Popen", Child), \
                mock.patch.object(turn_record, "started", return_value=None):
            self.assertEqual(turns.request_extend(kept, ev, 2), "def456")
        self.assertEqual(seen["argv"][-4:], ["continue", "abc123", "--rounds", "2"])
        self.assertEqual(seen["env"]["RA_TASK_ID"], f"{sid}/7/{HEAD_A}")
        self.assertEqual((seen["env"]["RA_TASK_KIND"], seen["env"]["RA_CHAT_ID"]), ("prsub", kept["origin"]["chat_id"]))


class AgentDevTest(Base):
    """agent-dev continue in the event turn builds exactly what root signs."""

    def setUp(self):
        super().setUp()
        self.agent_dev = support.load_tool("agent-dev")
        self.enterContext(mock.patch.object(self.agent_dev.job_routes.accounts, "logged_in", lambda *a, **k: True))
        self.enterContext(mock.patch.object(dj.dev_job_git, "target_repo", return_value="o/r"))

    def loop(self, sid):
        job = BridgeTest.exhausted(self)
        # Root noted the finish after it signed the Subscription (both are whole seconds in this fake root).
        support.SIGNED_COPIES[job["id"]]["finish"]["at"] = support.SIGNED_SUBS[sid]["iat"] + 1
        rec = {"id": sid, "pr": 7, "head": HEAD_A, "turn": "100-1"}
        return job, rec

    def run_continue(self, rec, *argv, trace_id="t_00000000000000f1"):
        with mock.patch.object(turn_record, "current", return_value="prsub"), \
                mock.patch.object(turn, "kind_of", lambda *a, **k: "prsub"), \
                mock.patch.object(turn, "sub_of", return_value=rec), \
                mock.patch.object(turn, "detached", return_value=False), \
                mock.patch.dict(os.environ, {"RA_CHAT_ID": OWNER, "RA_CONV_ID": "c0ffee01", "RA_AGENT": "claude",
                                             "RA_ACCOUNT": "main", "RA_TRACE_ID": trace_id, "RA_TASK_KIND": "prsub",
                                             "RA_PR_HEAD": HEAD_A, "RA_PR_REPO": "o/r"}), \
                mock.patch.object(sys, "argv", ["agent-dev", "continue", *argv]), \
                mock.patch("builtins.print") as printed:
            self.agent_dev.main()
        return printed

    def test_queues_the_loops_own_task_with_the_granted_rounds(self):
        sid = self.active(grant=["loop.extend"])
        source, rec = self.loop(sid)
        printed = self.run_continue(rec, source["id"], "--rounds", "2")
        printed.assert_called_with(f"Queued job {printed.call_args.args[0].split()[2]} to continue PR #7 for 2 rounds.")
        (job,) = [j for j in dj.list_jobs() if j["id"] != source["id"]]
        self.assertEqual((job["task"], job["max_rounds"], job["owner_continue"], job["continues"]["pr"]),
                         (source["task"], 2, source["id"], 7))
        self.assertNotIn("profile_id", job)
        self.assertEqual(support.SIGNED_SUBS[sid]["extended"]["job"], job["id"])
        (action,) = [a for a in support.agent_actions("pr_sub.action")
                     if a["trace_id"] == "t_00000000000000f1" and a["meta"].get("job_id") == job["id"]]
        self.assertEqual((action["outcome"], action["meta"]["grant"], action["meta"]["job_id"], action["meta"]["rounds"]),
                         ("ok", "loop.extend", job["id"], 2))
        self.assertEqual(support.ROOT_NOTES[-1], {"action": "loop_extend", "job": job["id"], "sub": sid, "pr": 7})

    def test_options_beyond_job_and_rounds_are_refused(self):
        sid = self.active(grant=["loop.extend"])
        source, rec = self.loop(sid)
        with self.assertRaisesRegex(SystemExit, "job ID and rounds"):
            self.run_continue(rec, source["id"], "--rounds", "2", "--profile", "alt")
        self.assertEqual([j["id"] for j in dj.list_jobs()], [source["id"]])
        self.assertNotIn("extended", support.SIGNED_SUBS[sid])


if __name__ == "__main__":
    unittest.main()
