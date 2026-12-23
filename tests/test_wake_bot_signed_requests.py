"""Offline tests for root-signed requests (ra_common/signed.py, `ra-turn sign|check`, the wake-bot Lambda's
verify_signed, agent-tasks, the dev-job queue and runner).

- the host and the Lambda sign the same bytes (canonical JSON, domain, key)
- a jobfail turn gets no signature for agent-tasks or a dev job; a follow-up's run none for followup/move;
  root sets origin_kind, whatever the client sent
- the Lambda refuses unsigned, tampered, expired and replayed requests
- the dev-job runner runs only jobs root signed, once, unchanged; only the runner's service may ask root to check
- every refusal leaves a trace action event and an activity event (metadata only)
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

support.add_wake_bot_src()
import owner_decision  # noqa: E402
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
import tasks  # noqa: E402  (the Lambda's)
from ra_common import Refused, agent_profiles, signed, turn  # noqa: E402
import ra_common.activity  # noqa: E402
import ra_common.trace  # noqa: E402
from devjobs import dev_jobs as dj  # noqa: E402
from tracing import turn_record  # noqa: E402

KEY = support.SIGN_KEY
ENV_WITHOUT_KIND = {k: v for k, v in os.environ.items() if k != "RA_TASK_KIND"}


def last_event(directory):
    files = sorted(glob.glob(os.path.join(directory, "*.jsonl")))
    return json.loads(pathlib.Path(files[-1]).read_text().splitlines()[-1]) if files else None


class SameBytesTest(unittest.TestCase):
    def test_host_and_lambda_sign_the_same_bytes(self):
        body = {"action": "create", "prompt": "Erinnere mich: 日本 ✅", "chat_id": "-100", "b": [1, None, True]}
        self.assertEqual(owner_decision.canonical(body), signed.canonical(body))
        self.assertEqual(owner_decision.sign("task_request", KEY, body), signed.mac(KEY, signed.TASK_DOMAIN, signed.canonical(body)))
        self.assertEqual((owner_decision.KINDS["task_request"][0], tasks.REQUEST_TTL, tuple(tasks.SIGNED_ACTIONS)),
                         (signed.TASK_DOMAIN, signed.TASK_TTL, signed.SIGNED_ACTIONS))
        self.assertNotEqual(signed.TASK_DOMAIN, signed.JOB_DOMAIN)

    def test_the_lambda_accepts_what_root_signs(self):
        now = int(time.time())
        req = signed.sign_task(KEY, {"action": "followup", "origin_kind": "followup", "sig": "x", "exp": 1,
                                     "chat_id": "42"}, "task", now)
        self.assertEqual(req["origin_kind"], "task", "root's kind, never the client's")
        with mock.patch.object(tasks.email_approval, "approval_key", lambda: KEY), \
                mock.patch.object(tasks, "list_all", lambda: []):
            self.assertIs(tasks.verify_signed(req, now), req)
            for bad in (dict(req, chat_id="-1"), dict(req, origin_kind=None), {k: v for k, v in req.items()
                                                                                 if k != "sig"}):
                with self.assertRaisesRegex(ValueError, "Not signed by the host's root"):
                    tasks.verify_signed(bad, now)
            with self.assertRaisesRegex(ValueError, "expired"):
                tasks.verify_signed(req, now + signed.TASK_TTL)
        with mock.patch.object(tasks.email_approval, "approval_key", lambda: bytes(32)), \
                mock.patch.object(tasks, "list_all", lambda: []):
            with self.assertRaisesRegex(ValueError, "Not signed"):  # another key
                tasks.verify_signed(req, now)


class RaTurnSignTest(unittest.TestCase):
    """`sudo ra-turn sign task|job` and `ra-turn check job`, as root (is_root patched), key in a temp dir."""

    def setUp(self):
        self.rt = support.load_tool("ra-turn")
        self.enterContext(mock.patch.object(self.rt, "in_bridge_turn", return_value=True))
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        pathlib.Path(self.tmp, "approval.key").write_text(KEY.hex() + "\n")
        os.chmod(os.path.join(self.tmp, "approval.key"), 0o600)
        for k, v in {"SECRETS_DIR": self.tmp, "KEY_FILE": os.path.join(self.tmp, "approval.key"),
                     "CHECKED_FILE": os.path.join(self.tmp, "checked.json"),
                     "CHECKED_LOCK": os.path.join(self.tmp, "checked.lock"),
                     "KEPT_DIR": os.path.join(self.tmp, "dev-jobs-signed")}.items():
            p = mock.patch.object(self.rt, k, v)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(self.rt.files, "is_root", lambda: True)
        p.start()
        self.addCleanup(p.stop)
        self.now = int(time.time())

    def ra_turn(self, argv, obj, cgroup=None):
        stdin = io.BytesIO(json.dumps(obj).encode())
        with mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                mock.patch.object(turn, "proc_cgroup", lambda pid, proc=None: cgroup), \
                mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("sys.stderr", io.StringIO()) as err:
            code = self.rt.main(argv, stdin=stdin, now=self.now)
        return code, out.getvalue(), err.getvalue()

    def followup(self, **kw):
        return dict({"action": "followup", "chat_id": "42", "user_id": "42", "in": "1d", "reason": "r",
                     "prompt": "p"}, **kw)

    def test_a_normal_turn_gets_a_signature(self):
        code, out, _ = self.ra_turn(["sign", "task"], self.followup(origin_kind="task", sig="f" * 64))
        self.assertEqual(code, 0)
        req = json.loads(out)
        self.assertIsNone(req["origin_kind"])
        signed.check_task(KEY, req, self.now)
        self.assertEqual(last_event(ra_common.trace.TRACE_DIR)["action"], "turn.sign_task")

    def test_root_signs_the_approved_name_instead_of_a_caller_label(self):
        pin = "p-" + "a" * 24
        profile = agent_profiles.Profile(pin, "pro", "claude", "main", None, {})
        with mock.patch.object(agent_profiles, "load", return_value={pin: profile}):
            code, out, _ = self.ra_turn(["sign", "task"], self.followup(profile_id=pin, profile_name="fake"))
        self.assertEqual(code, 0)
        req = signed.check_task(KEY, json.loads(out), self.now)
        self.assertEqual((req["profile_id"], req["profile_name"]), (pin, "pro"))

    def test_a_jobfail_turn_gets_no_signature(self):
        support_events = ra_common.activity.ACTIVITY_DIR
        for action in ("create", "followup", "move"):
            with self.subTest(action=action), live_turn("jobfail"):
                code, out, err = self.ra_turn(["sign", "task"], self.followup(action=action))
                self.assertEqual((code, out), (3, ""))
                self.assertIn("investigates a failed dev job and is read-only", err)
                ev = last_event(ra_common.trace.TRACE_DIR)
                self.assertEqual((ev["tool"], ev["action"], ev["outcome"], ev["reason"], ev["meta"]),
                                 ("ra-turn", "turn.sign_task", "refused", "read_only_turn",
                                  {"kind": "jobfail", "request": action}))
                act = last_event(support_events)
                self.assertEqual((act["source"], act["action"], act["outcome"], act["actor"], act["details"]),
                                 ("task", "sign", "refused", "agent",
                                  {"reason": "read_only_turn", "kind": "jobfail", "request": action}))
        with live_turn("jobfail"):
            code, _, err = self.ra_turn(["sign", "job"], dj.new_job("r", "t", "", "claude", "main"))
        self.assertEqual(code, 3)
        self.assertIn("queuing a dev job is not allowed here", err)

    def test_no_followup_or_move_from_a_followups_run(self):
        with live_turn("followup"):
            for action in ("followup", "move"):
                code, out, err = self.ra_turn(["sign", "task"], self.followup(action=action))
                self.assertEqual((code, out), (3, ""), action)
                self.assertIn("no chains", err)
                self.assertEqual(last_event(ra_common.trace.TRACE_DIR)["reason"], "followup_chain")
            code, out, _ = self.ra_turn(["sign", "task"], {"action": "create", "chat_id": "42", "prompt": "p"})
        self.assertEqual(code, 0, "the owner confirms a task, so a follow-up's run may propose one")
        self.assertEqual(json.loads(out)["origin_kind"], "followup")

    def test_only_signed_actions(self):
        for req in ({"action": "list"}, {"action": "cancel", "id": "t1234"}, ["x"]):
            self.assertEqual(self.ra_turn(["sign", "task"], req)[0], 3, req)
        self.assertEqual(self.ra_turn(["sign", "nope"], {})[0], 2)

    def test_jobs_run_once_unchanged_and_only_from_the_runner(self):
        job = dj.new_job("remote-agent", "Fix it", "", "claude", "main")
        code, out, _ = self.ra_turn(["sign", "job"], job)
        self.assertEqual(code, 0)
        job["signed"] = json.loads(out)
        jobs = "/system.slice/remote-agent-jobs.service"
        code, _, err = self.ra_turn(["check", "job"], job, cgroup="/system.slice/remote-agent-chat.service")
        self.assertEqual(code, 3)
        self.assertIn("only the dev-job runner", err)
        for bad, why in ((dict(job, task="Something else"), "changed after it was queued"),
                         ({k: v for k, v in job.items() if k != "signed"}, "no root signature")):
            code, _, err = self.ra_turn(["check", "job"], bad, cgroup=jobs)
            self.assertEqual(code, 3, why)
            self.assertIn(why, err)
        act = last_event(ra_common.activity.ACTIVITY_DIR)
        self.assertEqual((act["source"], act["action"], act["outcome"], act["request_id"], act["actor"]),
                         ("job", "run", "refused", job["id"], "system"))
        self.assertEqual(self.ra_turn(["check", "job"], dict(job, status="running"), cgroup=jobs)[0], 0)
        code, _, err = self.ra_turn(["check", "job"], job, cgroup=jobs)
        self.assertEqual(code, 3)
        self.assertIn("already ran", err)
        self.assertEqual(os.stat(self.rt.CHECKED_FILE).st_mode & 0o777, 0o600)

    def test_wait_inspection_verifies_the_queue_without_consuming_the_job(self):
        job = dj.new_job("ra", "Fix it", "", "claude", "main", after=["first1"])
        job["signed"] = json.loads(self.ra_turn(["sign", "job"], job)[1])
        jobs = self.rt.JOBS_CGROUP
        inspect = ["inspect", "job"]
        self.assertEqual(self.ra_turn(inspect, job)[0], 3)
        self.assertEqual(self.ra_turn(inspect, dict(job, after=["other1"]), jobs)[0], 3)
        self.assertEqual(self.ra_turn(inspect, dict(job, status="running"), jobs)[0], 3)
        self.assertEqual(self.ra_turn(inspect, job, jobs)[0], 0)
        self.assertEqual(last_event(ra_common.trace.TRACE_DIR)["action"], "turn.inspect_job")
        self.assertEqual(self.ra_turn(["check", "job"], job, jobs)[0], 0)
        self.assertEqual(self.ra_turn(inspect, job, jobs)[0], 3)

    def test_worker_continuation_requires_checked_job_and_preserves_authorization(self):
        parent = dj.new_job("remote-agent", "Fix it", "", "claude", "main", scope=["docs/**"], reasoning_effort="high")
        _, stamp, _ = self.ra_turn(["sign", "job"], parent)
        parent["signed"] = json.loads(stamp)
        child = dj.new_job("remote-agent", parent["task"], "", "claude", "main", scope=parent["scope"],
                           continues={"branch": signed.job_branch(parent)}, after=["hold01"],
                           continuation_of=parent["id"], **dj.route_fields(parent))
        with mock.patch.object(turn, "unit_main_pid", return_value=4321), \
                mock.patch.object(turn, "sudo_caller", return_value=999) as caller:
            self.assertEqual(self.ra_turn(["continue", "job"], child)[0], 3)
            caller.return_value = 4321
            self.assertEqual(self.ra_turn(["continue", "job"], child)[0], 3)
            self.assertEqual(self.ra_turn(["check", "job"], parent, cgroup=self.rt.JOBS_CGROUP)[0], 0)
            for field, value in (("task", "Other"), ("repo", "other"), ("scope", ["**"]), ("agent", "codex"),
                                 ("account", "alt"), ("continues", {"branch": "agent/other"}),
                                 ("after", []), ("sync", True), ("reasoning_effort", "low"), ("reasoning_effort", None)):
                with self.subTest(field=field):
                    self.assertEqual(self.ra_turn(["continue", "job"], dict(child, **{field: value}))[0], 3)
            code, stamp, _ = self.ra_turn(["continue", "job"], child)
            self.assertEqual(code, 0)
            child["signed"] = json.loads(stamp)
            event = last_event(ra_common.trace.TRACE_DIR)
            self.assertEqual((event["action"], event["meta"]), ("turn.continue_job", {"job": child["id"]}))
            self.assertEqual(self.ra_turn(["check", "job"], child, cgroup=self.rt.JOBS_CGROUP)[0], 0)
            self.assertEqual(self.ra_turn(["check", "job"], child, cgroup=self.rt.JOBS_CGROUP)[0], 3)

    def test_job_starts_outside_owner_turns_require_bridge_taps(self):
        job = dj.new_job("r", "A change", "", "claude", "main")
        with mock.patch.object(self.rt, "in_bridge_turn", return_value=False), \
                mock.patch.object(turn, "bridge_main_pid", return_value=1234), \
                mock.patch.object(turn, "sudo_caller", return_value=4321) as caller:
            retry = dict(job, retry_of="first1")
            for request in (job, retry):
                self.assertEqual(self.ra_turn(["sign", "job"], request)[0], 3)
            caller.return_value = 1234
            self.assertEqual(self.ra_turn(["sign", "job"], retry)[0], 0)

    def test_sync_continuation_cannot_drop_sync_mode(self):
        target = {"branch": "agent/branch", "pr": 49}
        parent = dj.new_job("r", "Sync", "", "claude", "main", continues=target, sync=True)
        # The bridge queues the Sync tap. The jobs worker continues it later.
        with mock.patch.object(self.rt, "in_bridge_turn", return_value=False), \
                mock.patch.object(turn, "bridge_main_pid", return_value=1234), \
                mock.patch.object(turn, "sudo_caller", return_value=1234):
            code, stamp, err = self.ra_turn(["sign", "job"], parent)
        self.assertEqual(code, 0, err)
        parent["signed"] = json.loads(stamp)
        child = dj.new_job("r", "Sync", "", "claude", "main", continues=target, sync=True,
                           after=["hold01"], continuation_of=parent["id"])
        with mock.patch.object(turn, "unit_main_pid", return_value=4321), \
                mock.patch.object(turn, "sudo_caller", return_value=4321):
            self.assertEqual(self.ra_turn(["check", "job"], parent, cgroup=self.rt.JOBS_CGROUP)[0], 0)
            self.assertEqual(self.ra_turn(["continue", "job"], {k: v for k, v in child.items() if k != "sync"})[0], 3)
            review = {"head": "a" * 40, "merge": "b" * 40, "files": ["f.txt"], "check": "passed", "reply": "merged"}
            self.assertEqual(self.ra_turn(["continue", "job"], dict(child, merge_review=review))[0], 0)
            self.assertEqual(self.ra_turn(["continue", "job"], dict(child, merge_review=dict(review, head="bad")))[0], 3)

    def test_legacy_migration_requires_worker_and_checked_digest_then_removes_digests(self):
        job = dj.new_job("r", "Legacy", "", "claude", "main")
        _, stamp, _ = self.ra_turn(["sign", "job"], job)
        job["signed"] = json.loads(stamp)
        req = {"id": job["id"], "digest": "a" * 64}
        directory = os.path.join(self.tmp, "dev-jobs-parked")
        with mock.patch.object(turn, "unit_main_pid", return_value=4321), \
                mock.patch.object(turn, "sudo_caller", return_value=999) as caller:
            self.assertEqual(self.ra_turn(["migrate", "job"], req)[0], 3)
            caller.return_value = 4321
            self.rt.files.ensure_dir(directory)
            self.rt.files.write_private(os.path.join(directory, job["id"]), req["digest"])
            self.assertEqual(self.ra_turn(["migrate", "job"], req)[0], 3)
            self.assertEqual(self.ra_turn(["check", "job"], job, cgroup=self.rt.JOBS_CGROUP)[0], 0)
            self.assertEqual(self.ra_turn(["migrate", "job"], dict(req, digest="b" * 64))[0], 3)
            self.assertEqual(self.ra_turn(["migrate", "job"], req)[0], 0)
            self.assertEqual(self.ra_turn(["migrate", "job"], {})[0], 0)
            self.assertFalse(os.path.exists(directory))
            self.assertEqual(self.ra_turn(["migrate", "job"], req)[0], 3)

    def verify(self, job, caller=4321, bridge=4321):
        with mock.patch.object(turn, "sudo_caller", lambda pid=None, proc=None: caller), \
                mock.patch.object(turn, "bridge_main_pid", lambda run=None: bridge):
            return self.ra_turn(["verify", "job"], job)

    def test_root_keeps_a_copy_and_retry_verifies_against_it(self):
        job = dj.new_job("remote-agent", "Fix it", "Fix", "claude", "main", "42", origin={"conv_id": "c1"})
        code, out, _ = self.ra_turn(["sign", "job"], job)
        self.assertEqual(code, 0)
        kept = os.path.join(self.rt.KEPT_DIR, f"{job['id']}.json")
        self.assertEqual(os.stat(kept).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.rt.KEPT_DIR).st_mode & 0o777, 0o700)
        # What the runner does to the record later (status, branch, error...) doesn't matter to a Retry.
        ran = dict(job, signed=json.loads(out), status="failed", branch=f"agent/fix-{job['id']}", error="boom")
        code, out, _ = self.verify(ran)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {k: v for k, v in job.items() if k != "status"})
        self.assertFalse(os.path.exists(self.rt.CHECKED_FILE), "verify never uses up the job's run-once id")
        self.assertEqual(last_event(ra_common.trace.TRACE_DIR)["action"], "turn.verify_job")

        for field, value in (("task", "Do something else"), ("repo", "other"), ("agent", "codex"),
                             ("chat_id", "-100999"), ("origin", None), ("continues", {"branch": "agent/x-1"}),
                             ("after", ["first1"])):
            with self.subTest(field=field):
                code, out, err = self.verify(dict(ran, **{field: value}))
                self.assertEqual((code, out), (3, ""))
                self.assertIn(f"changed after it was queued ({field})", err)
                ev = last_event(ra_common.trace.TRACE_DIR)
                self.assertEqual((ev["action"], ev["outcome"], ev["reason"], ev["meta"]),
                                 ("turn.verify_job", "refused", "unsigned", {"job": job["id"]}))
                act = last_event(ra_common.activity.ACTIVITY_DIR)
                self.assertEqual((act["source"], act["action"], act["outcome"], act["request_id"], act["actor"]),
                                 ("job", "retry", "refused", job["id"], "owner"))
                self.assertNotIn("something else", json.dumps(act).lower() + json.dumps(ev).lower())

    def test_verify_only_for_the_bridge_and_only_jobs_root_kept(self):
        job = dj.new_job("remote-agent", "Fix it", "", "claude", "main")
        self.assertEqual(self.ra_turn(["sign", "job"], job)[0], 0)
        code, _, err = self.verify(job, caller=999, bridge=4321)
        self.assertEqual(code, 3)
        self.assertIn("only the chat bridge", err)
        other = dj.new_job("remote-agent", "Never signed", "", "claude", "main")
        code, _, err = self.verify(other)
        self.assertEqual(code, 3)
        self.assertIn("root has no signed copy", err)
        code, _, err = self.verify(dict(job, id="../../x"))
        self.assertEqual(code, 3)
        self.assertEqual(last_event(ra_common.trace.TRACE_DIR)["meta"], {"job": "other"})

    def test_old_copies_are_pruned(self):
        job = dj.new_job("remote-agent", "Fix it", "", "claude", "main")
        self.assertEqual(self.ra_turn(["sign", "job"], job)[0], 0)
        kept = os.path.join(self.rt.KEPT_DIR, f"{job['id']}.json")
        old = self.now - self.rt.KEPT_MAX_AGE - 10
        os.utime(kept, (old, old))
        self.assertEqual(self.ra_turn(["sign", "job"], dj.new_job("r", "t", "", "claude", "main"))[0], 0)
        self.assertFalse(os.path.exists(kept))

    def test_trace_meta_is_validated(self):
        """What the agent sends as the action or job id reaches root's trace and activity only when it is one."""
        self.ra_turn(["sign", "task"], {"action": "list;rm", "chat_id": "42"})
        ev = last_event(ra_common.trace.TRACE_DIR)
        self.assertEqual(ev["meta"]["request"], "other")
        self.assertEqual(last_event(ra_common.activity.ACTIVITY_DIR)["details"]["request"], "other")
        self.ra_turn(["sign", "job"], dict(dj.new_job("r", "t", "", "claude", "main"), id="Evil<b>"))
        ev = last_event(ra_common.trace.TRACE_DIR)
        self.assertEqual((ev["outcome"], ev["meta"]["job"]), ("refused", "other"))
        self.assertIsNone(last_event(ra_common.activity.ACTIVITY_DIR)["request_id"])

    def test_a_detached_process_gets_no_signature(self):
        with mock.patch.object(turn, "detached", lambda pid=None, bridge_pid=None, proc=None: True):
            for argv, req in ((["sign", "task"], self.followup(action="create")),
                              (["sign", "job"], dj.new_job("r", "t", "", "claude", "main"))):
                code, out, err = self.ra_turn(argv, req)
                self.assertEqual((code, out), (3, ""), argv)
                self.assertIn("detached from its chat turn", err)
                self.assertEqual(last_event(ra_common.trace.TRACE_DIR)["reason"], "detached")

    def test_a_legacy_stamp_expires(self):
        job = dj.new_job("remote-agent", "Fix it", "", "claude", "main")
        iat = self.now - signed.JOB_MAX_AGE - 1
        job["signed"] = {"v": 1, "iat": iat, "sig": signed.mac(KEY, signed.JOB_DOMAIN, signed.job_text(job, iat))}
        with self.assertRaisesRegex(Refused, "expired"):
            signed.check_job(KEY, job, self.now, {})
        job["signed"]["v"] = 2
        with self.assertRaisesRegex(Refused, "doesn't match"):
            signed.check_job(KEY, job, self.now, {})

    def test_long_wait_can_run_once_after_its_dependency_merges(self):
        job = dj.new_job("remote-agent", "Fix it", "", "claude", "main", after=["first1"])
        code, out, _ = self.ra_turn(["sign", "job"], job)
        self.assertEqual(code, 0)
        job["signed"] = json.loads(out)
        with mock.patch.object(dj.dev_job_gates, "load", return_value={}):
            self.assertEqual(dj.startable([job], limit=1)[0], [])

        self.now += 2 * self.rt.KEPT_MAX_AGE
        other = dj.new_job("remote-agent", "Other job", "", "claude", "main")
        self.assertEqual(self.ra_turn(["sign", "job"], other)[0], 0)
        self.assertFalse(pathlib.Path(self.rt.KEPT_DIR, f"{job['id']}.json").exists())
        prerequisite = {"id": "first1", "status": "done", "repo": "remote-agent", "pr_number": 193}
        with mock.patch.object(dj.dev_job_gates, "load", return_value={"prs": {"remote-agent": {"193": "merged"}}}):
            (eligible,), _ = dj.startable([job, prerequisite], limit=1)
        jobs = "/system.slice/remote-agent-jobs.service"
        self.assertEqual(self.ra_turn(["check", "job"], eligible, cgroup=jobs)[0], 0)
        self.assertEqual(self.verify(dict(job, status="failed"))[0], 0)
        self.now += 2 * self.rt.KEPT_MAX_AGE
        code, _, err = self.ra_turn(["check", "job"], eligible, cgroup=jobs)
        self.assertEqual(code, 3)
        self.assertIn("already ran", err)


class AgentSideTest(unittest.TestCase):
    """agent-tasks and the dev-job queue use root's signature; skipping their own checks doesn't help."""

    def run_tasks(self, argv, kind=None, skip_own_check=False, list_tasks=None):
        agent_tasks = support.load_tool("agent-tasks")
        calls = []

        class Lam:
            def invoke(self, FunctionName, Payload):
                calls.append(json.loads(Payload)["task_request"])
                result = {"ok": True}
                if pin := calls[-1].get("profile_id"):
                    result["profile"] = pin
                if calls[-1]["action"] == "list" and list_tasks is not None:
                    result["tasks"] = list_tasks
                return {"Payload": io.BytesIO(json.dumps(result).encode())}

        cfg = {"telegram_user_ids": ["42"], "function_name": "bot"}
        with (live_turn(kind) if kind else mock.patch.object(turn, "KINDS", turn.KINDS)), \
                mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                mock.patch.object(agent_tasks.host_config, "chat_config", lambda **k: cfg), \
                mock.patch.object(agent_tasks.host_config, "env_file_defaults", lambda: None), \
                mock.patch.object(agent_tasks.host_config, "aws_client", lambda name, **kw: Lam()), \
                mock.patch.object(agent_tasks.turn_record, "current",
                                  (lambda pid=None: None) if skip_own_check else turn_record.current), \
                mock.patch.object(sys, "argv", ["agent-tasks", *argv]), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            return agent_tasks.main(), calls, out.getvalue()

    def test_agent_tasks_sends_roots_signed_request(self):
        followup = ["followup", "--in", "2d", "--reason", "r", "--prompt", "p"]
        code, sent, _ = self.run_tasks(followup)
        self.assertEqual(code, 0)
        signed.check_task(KEY, sent[0], time.time())
        self.assertIsNone(sent[0]["origin_kind"])
        code, sent, out = self.run_tasks(followup, "jobfail", skip_own_check=True)
        self.assertEqual((code, sent), (1, []))
        self.assertIn("Not signed by root", out)
        code, sent, out = self.run_tasks(followup, "followup", skip_own_check=True)
        self.assertEqual((code, sent), (1, []))
        self.assertIn("no chains", out)
        code, sent, _ = self.run_tasks(["list"], "jobfail")
        self.assertEqual((code, [c["action"] for c in sent]), (0, ["list"]))
        self.assertNotIn("sig", sent[0])

    def test_agent_tasks_reports_selected_profile_name(self):
        builtin = agent_profiles.Profile("claude-main", "pro", "claude", "main", None, {})
        actions = (["create", "--at", "2026-12-31 09:00", "--summary", "Tomorrow", "--prompt", "p"],
                   ["followup", "--in", "2d", "--reason", "Reply", "--prompt", "p"],
                   ["edit", "t1234"])
        with mock.patch("named_profiles.load", return_value={builtin.id: builtin}):
            for argv in actions:
                with self.subTest(action=argv[0]):
                    code, sent, out = self.run_tasks([*argv, "--profile", "PRO"])
                    self.assertEqual(code, 0)
                    self.assertEqual(sent[0]["profile_id"], builtin.id)
                    result = json.loads(out)
                    self.assertEqual((result["profile"], result["profile_name"]), (builtin.id, "pro"))

    def test_agent_tasks_list_resolves_current_ids_and_discards_stale_names(self):
        pin, other, retired, missing = ("p-" + letter * 24 for letter in "abcd")
        catalog = {p.id: p for p in (agent_profiles.Profile(pin, "long", "codex", "alt", None, {}),
                                    agent_profiles.Profile(other, "pro", "codex", "alt", None, {}),
                                    agent_profiles.Profile(retired, "old", "codex", "alt", None, {}, retired=True))}
        old_response = [{"profile": id_, "profile_name": "pro"} for id_ in (pin, retired, missing)]
        with mock.patch("named_profiles.load", return_value=catalog):
            code, _, out = self.run_tasks(["list"], list_tasks=old_response)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["tasks"], [{"profile": pin, "profile_name": "long"},
                                                   {"profile": retired, "profile_status": "retired"},
                                                   {"profile": missing, "profile_status": "unavailable"}])

    def test_agent_tasks_reads_prompt_file_into_the_signed_request(self):
        prompt = "Check tomorrow's reply.\n第二行 📅\n"
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory, "task prompt.txt")
            path.write_text(prompt, encoding="utf-8")
            for argv in (["create", "--at", "2026-12-31 09:00", "--summary", "Tomorrow"],
                         ["followup", "--in", "2d", "--reason", "Reply"]):
                with self.subTest(action=argv[0]):
                    code, sent, _ = self.run_tasks([*argv, "--prompt-file", str(path)])
                    self.assertEqual(code, 0)
                    (req,) = sent
                    signed.check_task(KEY, req, time.time())
                    self.assertEqual(req["prompt"], prompt)
                    self.assertNotIn(str(path), json.dumps(req))
                    for options in ([], ["--prompt-file", str(path), "--prompt", "inline"]):
                        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as error:
                            self.run_tasks([*argv, *options])
                        self.assertEqual(error.exception.code, 2)

    def test_agent_tasks_rejects_bad_files_before_signing(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(turn_record, "sign") as sign:
            path = pathlib.Path(directory, "prompt.txt")
            for data, expected in ((None, "Can't read --prompt-file"), (b" \n", "is empty"), (b"\xff", "UTF-8"),
                                   (b"x" * (signed.MAX_REQUEST + 1), "too large")):
                with self.subTest(error=expected):
                    if data is not None:
                        path.write_bytes(data)
                    code, sent, out = self.run_tasks(["followup", "--in", "2d", "--reason", "Reply",
                                                      "--prompt-file", str(path)])
                    self.assertEqual((code, sent), (1, []))
                    self.assertIn(expected, json.loads(out)["error"])
            fifo = pathlib.Path(directory, "prompt.fifo")
            os.mkfifo(fifo)
            code, sent, out = self.run_tasks(["followup", "--in", "2d", "--reason", "Reply",
                                              "--prompt-file", str(fifo)])
            self.assertEqual((code, sent), (1, []))
            self.assertIn("needs a regular file", json.loads(out)["error"])
            sign.assert_not_called()

    def test_queue_job_is_refused_in_a_jobfail_turn(self):
        job = dj.new_job("remote-agent", "Fix it", "", "claude", "main")
        with live_turn("jobfail"), mock.patch.object(dj, "save_job") as save, \
                self.assertRaisesRegex(ValueError, "root didn't sign it"):
            dj.queue_job(job)
        save.assert_not_called()
        with mock.patch.object(dj, "save_job") as save:
            dj.queue_job(job)
        self.assertEqual(save.call_args[0][0]["signed"]["v"], 2)

    def test_the_runner_skips_a_job_root_did_not_sign(self):
        job = dj.new_job("remote-agent", "Written straight into the queue", "", "claude", "main")
        job2 = dj.new_job("remote-agent", "Fix it", "", "claude", "main")
        tg = object()
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.object(dj, "JOBS_DIR", pathlib.Path(directory)),
              mock.patch.object(dj.dev_chat, "send") as send):
            dj.save_job(job)
            self.assertFalse(dj.root_checked(job, tg, "42"))
            saved = dj.load_job(job["id"])
            self.assertEqual(saved["status"], "failed")
            self.assertIn("not run: the job has no root signature", saved["error"])
            self.assertIn("not run", send.call_args[0][2])
            dj.queue_job(job2)
            self.assertTrue(dj.root_checked(dict(job2), tg, "42"))
            self.assertFalse(dj.root_checked(dict(job2), tg, "42"), "a signature runs once")

if __name__ == "__main__":
    unittest.main()
