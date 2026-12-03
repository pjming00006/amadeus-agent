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
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
import tasks  # noqa: E402  (the Lambda's)
from ra_common import Refused, signed, turn  # noqa: E402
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
        self.assertEqual(tasks.canonical(body), signed.canonical(body))
        self.assertEqual(tasks.request_mac(KEY, body), signed.mac(KEY, signed.TASK_DOMAIN, signed.canonical(body)))
        self.assertEqual((tasks.SIGN_DOMAIN, tasks.REQUEST_TTL, tuple(tasks.SIGNED_ACTIONS)),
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
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        pathlib.Path(self.tmp, "approval.key").write_text(KEY.hex() + "\n")
        os.chmod(os.path.join(self.tmp, "approval.key"), 0o600)
        for k, v in {"SECRETS_DIR": self.tmp, "KEY_FILE": os.path.join(self.tmp, "approval.key"),
                     "CHECKED_FILE": os.path.join(self.tmp, "checked.json"),
                     "CHECKED_LOCK": os.path.join(self.tmp, "checked.lock")}.items():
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

    def test_an_old_stamp_expires(self):
        job = dj.new_job("remote-agent", "Fix it", "", "claude", "main")
        job["signed"] = signed.sign_job(KEY, job, None, self.now - signed.JOB_MAX_AGE - 1)
        with self.assertRaisesRegex(Refused, "expired"):
            signed.check_job(KEY, job, self.now, {})


class AgentSideTest(unittest.TestCase):
    """agent-tasks and the dev-job queue use root's signature; skipping their own checks doesn't help."""

    def test_agent_tasks_sends_roots_signed_request(self):
        agent_tasks = support.load_tool("agent-tasks")
        calls = []

        class Lam:
            def invoke(self, FunctionName, Payload):
                calls.append(json.loads(Payload)["task_request"])
                return {"Payload": io.BytesIO(b'{"ok": true}')}

        def run(argv, kind=None, skip_own_check=False):
            calls.clear()
            cfg = {"telegram_user_ids": ["42"], "function_name": "bot"}
            with (live_turn(kind) if kind else mock.patch.object(turn, "KINDS", turn.KINDS)), \
                    mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                    mock.patch.object(agent_tasks.host_config, "chat_config", lambda: cfg), \
                    mock.patch.object(agent_tasks.host_config, "env_file_defaults", lambda: None), \
                    mock.patch.object(agent_tasks.host_config, "aws_client", lambda name: Lam()), \
                    mock.patch.object(agent_tasks.turn_record, "current",
                                      (lambda pid=None: None) if skip_own_check else turn_record.current), \
                    mock.patch.object(sys, "argv", ["agent-tasks", *argv]), \
                    mock.patch("sys.stdout", io.StringIO()) as out:
                return agent_tasks.main(), list(calls), out.getvalue()

        followup = ["followup", "--in", "2d", "--reason", "r", "--prompt", "p"]
        code, sent, _ = run(followup)
        self.assertEqual(code, 0)
        signed.check_task(KEY, sent[0], time.time())
        self.assertIsNone(sent[0]["origin_kind"])
        code, sent, out = run(followup, "jobfail", skip_own_check=True)
        self.assertEqual((code, sent), (1, []))
        self.assertIn("Not signed by root", out)
        code, sent, out = run(followup, "followup", skip_own_check=True)
        self.assertEqual((code, sent), (1, []))
        self.assertIn("no chains", out)
        code, sent, _ = run(["list"], "jobfail")
        self.assertEqual((code, [c["action"] for c in sent]), (0, ["list"]))
        self.assertNotIn("sig", sent[0])

    def test_queue_job_is_refused_in_a_jobfail_turn(self):
        job = dj.new_job("remote-agent", "Fix it", "", "claude", "main")
        with live_turn("jobfail"), mock.patch.object(dj, "save_job") as save, \
                self.assertRaisesRegex(ValueError, "root didn't sign it"):
            dj.queue_job(job)
        save.assert_not_called()
        with mock.patch.object(dj, "save_job") as save:
            dj.queue_job(job)
        self.assertEqual(save.call_args[0][0]["signed"]["v"], 1)

    def test_the_runner_skips_a_job_root_did_not_sign(self):
        job = dj.new_job("remote-agent", "Written straight into the queue", "", "claude", "main")
        tg = object()
        with mock.patch.object(dj, "save_job") as save, mock.patch.object(dj.dev_chat, "send") as send:
            self.assertFalse(dj.root_checked(job, tg, "42"))
        self.assertEqual(save.call_args[0][0]["status"], "failed")
        self.assertIn("not run: the job has no root signature", job["error"])
        self.assertIn("not run", send.call_args[0][2])
        job2 = dj.new_job("remote-agent", "Fix it", "", "claude", "main")
        with mock.patch.object(dj, "save_job"), mock.patch.object(dj.dev_chat, "send"):
            dj.queue_job(job2)
            self.assertTrue(dj.root_checked(dict(job2), tg, "42"))
            self.assertFalse(dj.root_checked(dict(job2), tg, "42"), "a signature runs once")

if __name__ == "__main__":
    unittest.main()
