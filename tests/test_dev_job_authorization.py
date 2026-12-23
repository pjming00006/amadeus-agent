"""Who can request a dev job action, at root's boundary (`ra-turn sign|control|continue job`).

docs/architecture/dev-jobs.md "Who can request a job action" is the matrix. Each test pairs a refused origin with
an allowed one on the same valid payload, so only the origin explains the refusal, and checks that a refusal
leaves root's records (kept copies, run-once IDs, controls, Subscriptions) untouched.
"""

import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

import support

support.stub_boto3()
from devjobs import dev_jobs as dj  # noqa: E402
from ra_common import signed  # noqa: E402

BRIDGE, WORKER, TURN = 202, 303, 500  # the bridge's MainPID, the jobs worker's MainPID, a process in a turn
HEAD, REPO, TRACE = "b" * 40, "o/r", "t_00000000000000a1"
UNATTENDED = ("task", "followup", "checkin", "decision", "mail", "peer_mail", "jobfail")
# origin -> (recorded kind, under a bridge turn, detached, sudo caller)
ORIGINS = {"owner": (None, True, False, TURN), **{k: (k, True, False, TURN) for k in UNATTENDED},
           "prsub": ("prsub", True, False, TURN), "detached": (None, False, True, TURN),
           "outside": (None, False, False, TURN), "bridge": (None, False, False, BRIDGE),
           "worker": (None, False, False, WORKER)}


class AuthorizationMatrixTest(unittest.TestCase):
    def setUp(self):
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "root"
        rt = self.rt = support.isolated_sub_root(self, path)
        self.enterContext(mock.patch.object(rt.files, "is_root", return_value=True))
        self.enterContext(mock.patch.object(rt.turn, "bridge_main_pid", return_value=BRIDGE))
        self.enterContext(mock.patch.object(rt.turn, "unit_main_pid", return_value=WORKER))
        self.enterContext(mock.patch.dict(os.environ, RA_TRACE_ID=TRACE))
        # The owner queued the source in conversation aaa1 of chat 11. Later requests come from chat 22.
        self.source = self.job(chat="11", conv="aaa1", trace_id="t_00000000000000b1")
        self.assertEqual(self.call("owner", "sign", self.source)[0], 0)

    @contextlib.contextmanager
    def origin(self, name):
        kind, in_turn, detached, caller = ORIGINS[name]
        sub = {"id": "12345678", "pr": 49, "head": HEAD, "turn": "500-1"} if kind == "prsub" else None
        with mock.patch.object(self.rt.turn, "kind_of", return_value=kind), \
                mock.patch.object(self.rt.turn, "detached", return_value=detached), \
                mock.patch.object(self.rt, "in_bridge_turn", return_value=in_turn), \
                mock.patch.object(self.rt.turn, "sudo_caller", return_value=caller), \
                mock.patch.object(self.rt.turn, "sub_of", return_value=sub):
            yield

    def call(self, name, verb, req):
        with self.origin(name), mock.patch("sys.stdout", io.StringIO()) as out, \
                mock.patch("sys.stderr", io.StringIO()) as err:
            code = self.rt.main([verb, "job"], stdin=io.BytesIO(json.dumps(req).encode()), now=1000)
        return code, out.getvalue(), err.getvalue()

    def records(self):
        """Everything root keeps that a request could change."""
        root = pathlib.Path(self.rt.SECRETS_DIR)
        return {str(p.relative_to(root)): p.read_text() for p in root.rglob("*")
                if p.is_file() and "activity" not in p.parts and not p.name.endswith(".lock")}

    def refused(self, names, verb, req, why=None):
        for name in names:
            with self.subTest(origin=name, verb=verb):
                before = self.records()
                code, out, err = self.call(name, verb, req)
                self.assertEqual((code, out), (3, ""), err)
                if why:
                    self.assertIn(why, err)
                self.assertEqual(self.records(), before, "a refusal has no job or control effect")
                event = self.activity()[-1]
                self.assertEqual((event["outcome"], event["source"]), ("refused", "job"))
                self.assertNotIn("Private task", json.dumps(event))

    def allowed(self, name, verb, req):
        code, out, err = self.call(name, verb, req)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def activity(self):
        directory = pathlib.Path(self.rt.activity.ACTIVITY_DIR)
        return [json.loads(line) for p in sorted(directory.glob("*.jsonl")) for line in p.read_text().splitlines()]

    @staticmethod
    def job(chat="22", conv="bbb2", **extra):
        job = dj.new_job("r", "Private task", "Fix", "claude", "main", chat, origin={"conv_id": conv}, **extra)
        job.setdefault("trace_id", "t_00000000000000c1")
        return job

    def continuation(self, target):
        return self.job(continues=target, owner_continue=self.source["id"], source_trace_id=self.source["trace_id"],
                        target_repo=REPO)

    # -- new jobs (sign job) ----------------------------------------------------------------------------------

    def test_fresh_start_only_from_a_live_owner_turn_in_any_conversation(self):
        req = self.job()
        others = [*UNATTENDED, "prsub", "detached", "outside", "bridge", "worker"]
        self.refused(others, "sign", req)
        self.allowed("owner", "sign", req)
        self.assertEqual(self.rt.read_kept_job(req["id"])["chat_id"], "22")

    def test_both_continuation_forms_from_another_conversation(self):
        branch = signed.job_branch(self.source)
        for target in ({"pr": 7, "branch": branch}, {"branch": branch}):  # continue ID / --continue PR, branch recovery
            req = self.continuation(target)
            self.refused([*UNATTENDED, "prsub", "detached", "outside", "bridge", "worker"], "sign", req)
            self.allowed("owner", "sign", req)
            self.assertEqual(self.rt.read_kept_job(req["id"])["owner_continue"], self.source["id"])
        # The owner's turn still gets every target and task check.
        for changed in ({"task": "Other task"}, {"continues": {"pr": 7, "branch": "agent/other-1"}},
                        {"source_trace_id": "t_00000000000000d1"}, {"repo": "other"}):
            self.refused(["owner"], "sign", dict(self.continuation({"pr": 7, "branch": branch}), **changed),
                         "changed")

    def test_bridge_signs_only_its_retry_and_sync_taps(self):
        retry = self.job(retry_of=self.source["id"])
        sync = self.job(continues={"pr": 7, "branch": signed.job_branch(self.source)}, sync=True)
        for req in (retry, sync):
            self.refused([*UNATTENDED, "prsub", "detached", "outside", "worker"], "sign", req)
            self.allowed("bridge", "sign", req)
        # The bridge can't start ordinary work or an owner continuation.
        self.refused(["bridge"], "sign", self.job())
        self.refused(["bridge"], "sign", self.continuation({"pr": 7, "branch": signed.job_branch(self.source)}))

    def test_no_agent_supplied_flag_confers_authority(self):
        flags = ({"retry_of": self.source["id"]}, {"sync": True}, {"origin": {"conv_id": "bbb2", "kind": None}},
                 {"origin_kind": None}, {"review_only": True, "expected_head": HEAD, "expected_repo": REPO,
                                         "continues": {"pr": 49}})
        for flag in flags:
            req = dict(self.job(), **flag)
            self.refused([*UNATTENDED, "outside", "worker"], "sign", req)
            self.allowed("owner", "sign", req)

    # -- the pr.review grant -----------------------------------------------------------------------------------

    def subscription(self):
        req = {"id": "12345678", "repo": "r", "full_name": REPO, "bind": {"pr": 49}, "note": "n",
               "grants": ["pr.review"], "origin": {"chat_id": "11", "conv_id": "aaaa1111"}}
        kept = signed.sign_sub(lambda: support.SIGN_KEY, req, None, 0, True)
        kept["pin"] = signed.pin_sub(kept, 49, "agent/x")
        signed.observe_sub(kept, {"head": "a" * 40, "draft": False, "state": "open"})
        signed.observe_sub(kept, {"head": HEAD, "draft": False, "state": "open", "event": "push"}, TRACE)
        self.rt.write_sub(kept)

    def review(self, head=HEAD, pr=49):
        return dict(id=dj.new_job("r", "", "", None, None)["id"], status="queued", repo="r", chat_id="11",
                    **signed.review_request(pr, head, REPO))

    def test_subscription_event_gets_one_review_only_job_on_its_pr_and_head(self):
        self.subscription()
        req = self.review()
        self.refused([*UNATTENDED, "outside", "bridge", "worker"], "sign", req)
        # Ordinary work, another head or another PR from the event turn: refused before the grant is used.
        self.refused(["prsub"], "sign", self.job())
        self.refused(["prsub"], "sign", self.review(head="c" * 40))
        self.refused(["prsub"], "sign", self.review(pr=50))
        self.refused(["prsub"], "sign", dict(req, max_rounds=3))
        self.allowed("prsub", "sign", req)
        self.assertEqual(self.rt.read_sub("12345678")["reviewed"], [HEAD])
        self.refused(["prsub"], "sign", self.review(), "already reviewed")  # once per head
        # The review job can't supply a task to an owner continuation.
        self.refused(["owner"], "sign", dict(self.job(continues={"pr": 49}), owner_continue=req["id"],
                                             source_trace_id=TRACE, target_repo=REPO), "specify a new task")

    # -- controls (control job) --------------------------------------------------------------------------------

    def control(self, rounds):
        return {"id": self.source["id"], "trace_id": self.source["trace_id"], "rounds": rounds}

    def test_stop_and_rounds_only_from_a_live_owner_turn_in_any_conversation(self):
        for rounds in (2, "after-round"):
            self.refused([*UNATTENDED, "prsub", "detached", "outside", "bridge", "worker"], "control",
                         self.control(rounds))
            self.assertEqual(self.allowed("owner", "control", self.control(rounds)), {"rounds": rounds})
        self.refused([*UNATTENDED, "prsub", "detached", "outside", "worker"], "control", self.control("now"))
        self.assertEqual(self.allowed("owner", "control", self.control("now")), {"rounds": "now"})
        started = [e for e in self.activity() if e["action"] == "control" and e["outcome"] == "started"]
        self.assertEqual([e["actor"] for e in started], ["owner"] * 3)
        self.assertNotIn("Private task", json.dumps(self.activity()))

    def test_bridge_can_only_request_a_plain_stop(self):
        self.refused([*UNATTENDED, "prsub", "detached", "outside", "worker"], "control", self.control("stop"))
        self.assertEqual(self.allowed("bridge", "control", self.control("stop")), {"rounds": "stop"})

    # -- worker handoffs (continue job, take job) --------------------------------------------------------------

    def test_only_the_worker_hands_off_a_checked_job(self):
        self.rt.files.write_private(self.rt.CHECKED_FILE, json.dumps({self.source["id"]: 1}))
        child = {k: v for k, v in self.source.items() if k not in ("id", "created", "trace_id")}
        child.update(id="child1", continues={"branch": signed.job_branch(self.source)}, after=["hold01"],
                     continuation_of=self.source["id"])
        self.refused(["owner", *UNATTENDED, "prsub", "outside", "bridge"], "continue", child)
        self.allowed("worker", "continue", child)
        take = {"id": self.source["id"], "trace_id": self.source["trace_id"]}
        self.refused(["owner", "bridge", "task"], "take", take)
        self.assertEqual(self.allowed("worker", "take", take), {"rounds": None})


if __name__ == "__main__":
    unittest.main()
