"""Offline tests for the GPU model box's wake and stop (host/bin/ra-gpu, ra_common/signed.py sign_gpu, the wake-bot
Lambda's src/gpu.py, lib/chat/gpu_wake.py, /host and agentctl's hooks).

- root and the Lambda sign the same bytes; the Lambda refuses unsigned, tampered, expired and unknown requests and
  touches EC2 only for a valid one; a read-only turn or a detached process gets no signed start
- ra-gpu start: a stopped box is started through the Lambda (activity + trace), a healthy one isn't; refused in a
  read-only turn, at the daily cap and without a box; --wait polls /health and times out
- status: EC2 state + /health -> stopped/starting/running/healthy; the runs ledger gives today's hours and cost
- stop --host-shutdown: does nothing unless the system is stopping, never fails or raises, only for root
- the bridge's hook: one warming-up notice, then the turn, or a plain failure line
"""

import glob
import io
import json
import os
import pathlib
import shutil
import tempfile
import time
import unittest
import zoneinfo
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import support
from support import ROOT

support.add_wake_bot_src()
import owner_decision  # noqa: E402
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()
from ra_common import Refused, signed  # noqa: E402
import ra_common.activity  # noqa: E402

KEY = support.SIGN_KEY
BOX = {"instance_id": "i-0123456789abcdef0", "private_ip": "10.42.0.20", "model_port": 8000}
TZ = zoneinfo.ZoneInfo("America/Los_Angeles")


class LazyGpu:
    """The Lambda's src/gpu.py, imported on first use (in a test, after discovery): test_wake_bot_deploy brings
    its own boto3 for handler at import time."""

    def __getattr__(self, name):
        import gpu as mod
        return getattr(mod, name)


gpu = LazyGpu()


def last_action(tool="ra-gpu"):
    files = sorted(glob.glob(os.path.join(support.TRACES, "actions", "*.jsonl")))
    events = [json.loads(line) for f in files for line in pathlib.Path(f).read_text().splitlines()]
    events = [e for e in events if e.get("tool") == tool]
    return events[-1] if events else None


def gpu_activity():
    return [e for e in ra_common.activity.read_local(ra_common.activity.parse_since("1d")) if e["source"] == "gpu"]


class FakeEC2:
    """The Lambda's EC2 client for the box: a state machine plus the calls it got."""

    def __init__(self, state="stopped", launch=None, transition=""):
        self.state, self.launch, self.transition, self.calls = state, launch, transition, []
        self.reason_code = ""

    def describe_instances(self, InstanceIds):
        import datetime
        launch = datetime.datetime.fromtimestamp(self.launch or 1_700_000_000, datetime.timezone.utc)
        return {"Reservations": [{"Instances": [{"State": {"Name": self.state}, "LaunchTime": launch,
                                                 "StateTransitionReason": self.transition,
                                                 "StateReason": {"Code": self.reason_code}}]}]}

    def start_instances(self, InstanceIds):
        self.calls.append(("start", InstanceIds))
        self.state, self.launch = "pending", int(time.time())

    def stop_instances(self, InstanceIds):
        self.calls.append(("stop", InstanceIds))
        self.state = "stopping"


class LambdaTest(unittest.TestCase):
    def setUp(self):
        self.ec2 = FakeEC2()
        for target, value in ((gpu.h, "ec2"), ):
            p = mock.patch.object(target, value, self.ec2)
            p.start()
            self.addCleanup(p.stop)
        for p in (mock.patch.object(gpu.email_approval, "approval_key", lambda: KEY),
                  mock.patch.dict(os.environ, {"GPU_INSTANCE_ID": BOX["instance_id"]})):
            p.start()
            self.addCleanup(p.stop)

    def test_same_domain_and_bytes_as_root(self):
        self.assertEqual((owner_decision.KINDS["gpu_request"][0], gpu.REQUEST_TTL, gpu.ACTIONS),
                         (signed.GPU_DOMAIN, signed.GPU_TTL, signed.GPU_ACTIONS))
        self.assertNotIn(signed.GPU_DOMAIN, (signed.TASK_DOMAIN, signed.JOB_DOMAIN))

    def test_a_signed_start_starts_a_stopped_box(self):
        now = int(time.time())
        r = gpu.handle_request(signed.sign_gpu(KEY, "start", None, now, via="bridge"), now)
        self.assertTrue(r["ok"] and r["changed"])
        self.assertEqual(self.ec2.calls, [("start", [BOX["instance_id"]])])
        r = gpu.handle_request(signed.sign_gpu(KEY, "start", None, now), now)  # pending now: nothing to do
        self.assertEqual((r["ok"], r["changed"], len(self.ec2.calls)), (True, False, 1))

    def test_start_checks_runtime_and_passes_the_admitted_install_cap_to_the_box(self):
        now = int(time.time())
        for cap in (0.5, 0.0):
            self.ec2.state = "stopped"
            self.ec2.calls.clear()
            with (self.subTest(cap=cap), mock.patch.dict(os.environ, {
                    "GPU_RUNTIME_PARAMETER": "/test/gpu-model/runtime-cap",
                    "GPU_RUNTIME_DEFAULT_PARAMETER": "/test/gpu-model/runtime-default"}),
                  mock.patch.object(gpu.h, "ssm") as ssm):
                ssm.get_parameter.return_value = {"Parameter": {"Value": str(cap)}}
                if cap:
                    blocked = gpu.handle_request(signed.sign_gpu(KEY, "start", None, now, runtime=cap), now)
                    self.assertFalse(blocked["ok"])
                    self.assertIn("0.5 h limit", blocked["error"])
                    ssm.put_parameter.assert_not_called()
                    self.assertEqual(self.ec2.calls, [])
                runtime = 0.25 if cap else 5.0
                started = gpu.handle_request(signed.sign_gpu(KEY, "start", None, now, runtime=runtime), now)
                self.assertTrue(started["changed"])
                self.assertEqual(json.loads(ssm.put_parameter.call_args.kwargs["Value"])["hours"], cap)
                gpu.handle_request(signed.sign_gpu(KEY, "start", None, now, runtime=cap), now)
                ssm.put_parameter.assert_called_once()

    def test_stop_and_stopping(self):
        now = int(time.time())
        self.ec2.state = "running"
        self.assertTrue(gpu.handle_request(signed.sign_gpu(KEY, "stop", "jobfail", now), now)["changed"])
        r = gpu.handle_request(signed.sign_gpu(KEY, "start", None, now), now)
        self.assertFalse(r["ok"])
        self.assertIn("still stopping", r["error"])
        self.assertEqual([c[0] for c in self.ec2.calls], ["stop"])

    def test_unsigned_tampered_expired_or_unknown_never_reach_ec2(self):
        now = int(time.time())
        good = signed.sign_gpu(KEY, "start", None, now)
        bad = [None, {}, {k: v for k, v in good.items() if k != "sig"}, dict(good, action="stop"),
               dict(good, sig="0" * 64), signed.sign_gpu(bytes(32), "start", None, now)]
        for req in bad:
            r = gpu.handle_request(req, now)
            self.assertFalse(r["ok"])
            self.assertIn("not signed", r["error"])
        self.assertIn("expired", gpu.handle_request(good, now + signed.GPU_TTL)["error"])
        odd = dict(good, action="terminate")
        odd["sig"] = signed.mac(KEY, signed.GPU_DOMAIN, signed.canonical({k: v for k, v in odd.items() if k != "sig"}))
        self.assertIn("unknown action", gpu.handle_request(odd, now)["error"])
        self.assertEqual(self.ec2.calls, [])

    def test_no_box(self):
        now = int(time.time())
        with mock.patch.dict(os.environ, {"GPU_INSTANCE_ID": ""}):
            r = gpu.handle_request(signed.sign_gpu(KEY, "start", None, now), now)
        self.assertFalse(r["ok"])
        self.assertEqual(self.ec2.calls, [])

    def test_handler_routes_it(self):
        import gpu as mod
        import handler
        with mock.patch.object(mod, "handle_request", lambda req: {"ok": True, "got": req}):
            self.assertEqual(handler.handler({"gpu_request": {"x": 1}}, None), {"ok": True, "got": {"x": 1}})


class SignTest(unittest.TestCase):
    def test_no_start_for_a_read_only_turn_or_a_detached_process(self):
        now = int(time.time())
        with self.assertRaisesRegex(Refused, "read-only"):
            signed.sign_gpu(KEY, "start", "jobfail", now)
        with self.assertRaisesRegex(Refused, "detached"):
            signed.sign_gpu(KEY, "start", None, now, detached=True)
        for action in ("status", "stop"):  # reading and lowering the bill are always fine
            self.assertEqual(signed.sign_gpu(KEY, action, "jobfail", now, detached=True)["action"], action)
        self.assertEqual(signed.sign_gpu(KEY, "start", "followup", now)["action"], "start")
        with self.assertRaises(Refused):
            signed.sign_gpu(KEY, "reboot", None, now)
        self.assertIsNone(signed.sign_gpu(KEY, "stop", None, now, via="Robert'); DROP")["via"])


class RaGpuBase(unittest.TestCase):
    """ra-gpu as root (is_root patched), its state in a temp dir, the Lambda in-process with a FakeEC2."""

    def setUp(self):
        self.rt = support.load_tool("ra-gpu")
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        state = os.path.join(self.tmp, "gpu-model")
        for k, v in {"SECRETS_DIR": self.tmp, "STATE_DIR": state, "RUNS_FILE": os.path.join(state, "runs.json"),
                     "STARTS_FILE": os.path.join(state, "starts.json"),
                     "LOCK_FILE": os.path.join(state, "lock")}.items():
            setattr(self.rt, k, v)
        self.ec2 = FakeEC2()
        self.health = False
        self.kind, self.detached = None, False
        self.invoked = []
        self.box = dict(BOX)
        self.real_healthy = self.rt.healthy

        def invoke(payload):
            self.invoked.append(payload["gpu_request"]["action"])
            with redirect_stdout(io.StringIO()):  # the Lambda's own log line
                r = gpu.handle_request(payload["gpu_request"])
            if not r.get("ok"):
                raise Refused(f"the Telegram bot didn't take it: {r.get('error')}")
            return r

        patches = [mock.patch.object(self.rt.files, "is_root", lambda: True),
                   mock.patch.object(self.rt.approval, "load_approval_key", lambda *a, **k: KEY),
                   mock.patch.object(self.rt, "box_config", lambda: self.box),
                   mock.patch.object(self.rt, "invoke", invoke),
                   mock.patch.object(self.rt, "healthy", lambda cfg: self.health),
                   mock.patch.object(self.rt.turn, "kind_of", lambda *a, **k: self.kind),
                   mock.patch.object(self.rt.turn, "detached", lambda *a, **k: self.detached),
                   mock.patch.object(self.rt.owner_tz, "zone", lambda *a: TZ),
                   mock.patch.object(gpu.h, "ec2", self.ec2),
                   mock.patch.object(gpu.email_approval, "approval_key", lambda: KEY),
                   mock.patch.dict(os.environ, {"GPU_INSTANCE_ID": BOX["instance_id"], "SUDO_UID": "1001"})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.rt.caller_via = lambda: "agent"

    def run_it(self, *argv, clock=None, sleep=None):
        out, err = io.StringIO(), io.StringIO()
        kw = {}
        if clock:
            kw.update(clock=clock, sleep=sleep)
        with redirect_stdout(out), redirect_stderr(err):
            code = self.rt.main(list(argv), **kw)
        return code, out.getvalue(), err.getvalue()


class RaGpuStartTest(RaGpuBase):
    def test_start_a_stopped_box(self):
        before = len(gpu_activity())
        code, out, err = self.run_it("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.invoked, ["status", "start"])
        self.assertIn("starting", out)
        ev = last_action()
        self.assertEqual((ev["action"], ev["outcome"], ev["meta"]["started"], ev["meta"]["from_state"]),
                         ("gpu.start", "ok", True, "stopped"))
        acts = gpu_activity()[before:]
        self.assertEqual([(a["action"], a["outcome"], a["actor"]) for a in acts], [("start", "started", "agent")])

    def test_healthy_box_is_not_started_again(self):
        self.ec2.state, self.ec2.launch, self.health = "running", int(time.time()) - 600, True
        code, out, _ = self.run_it("start", "--wait")
        self.assertEqual(code, 0)
        self.assertEqual(self.invoked, ["status"])
        self.assertIn("already healthy", out)

    def test_refused_in_a_read_only_turn(self):
        self.kind = "jobfail"
        before = len(gpu_activity())
        code, _, err = self.run_it("start")
        self.assertEqual(code, 3)
        self.assertIn("read-only", err)
        self.assertEqual(self.ec2.calls, [])
        ev = last_action()
        self.assertEqual((ev["outcome"], ev["reason"]), ("refused", "read_only_turn"))
        self.assertEqual([(a["action"], a["outcome"]) for a in gpu_activity()[before:]], [("start", "refused")])

    def test_refused_without_a_box_and_at_the_daily_cap(self):
        self.box = None
        code, _, err = self.run_it("start")
        self.assertEqual((code, last_action()["reason"]), (3, "not_setup"))
        self.box = dict(BOX)
        now = int(self.rt.datetime.datetime(2026, 12, 4, 1, 0, tzinfo=TZ).timestamp())
        os.makedirs(self.rt.STATE_DIR, 0o700, exist_ok=True)
        pathlib.Path(self.rt.RUNS_FILE).write_text(json.dumps(
            {"runs": [{"start": now - 5 * 3600, "end": now - 3600 + 60, "seen": now - 3600}]}))
        os.chmod(self.rt.RUNS_FILE, 0o600)
        with mock.patch.object(self.rt.time, "time", lambda: now):
            code, _, err = self.run_it("start")
        self.assertEqual(code, 3)
        self.assertIn("daily cap", err)
        self.assertEqual(last_action()["reason"], "daily_cap")
        self.assertEqual(self.ec2.calls, [])
        # Once the old run drops out of the window, the same ledger allows a fresh start.
        with mock.patch.object(self.rt.time, "time", lambda: now + 24 * 3600):
            self.assertEqual(self.run_it("start")[0], 0)

    def test_health_probe_uses_the_root_only_gpu_key(self):
        directory = pathlib.Path(self.rt.SECRETS_DIR) / "model-gateway"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = directory / "vllm_api_key"
        key.write_text("test-gpu-key\n")
        key.chmod(0o600)
        with mock.patch.object(self.rt.http.client, "HTTPConnection") as connect:
            conn = connect.return_value
            conn.getresponse.return_value.status = 200
            self.assertTrue(self.real_healthy(BOX))
            conn.request.assert_called_once_with("GET", "/health", headers={"Authorization": "Bearer test-gpu-key"})
            conn.close.assert_called_once()

    def test_wait_until_healthy(self):
        t = [0.0]
        checks = []

        def healthy(cfg):
            checks.append(t[0])
            return t[0] >= 150

        with mock.patch.object(self.rt, "healthy", healthy):
            code, out, err = self.run_it("start", "--wait", clock=lambda: t[0],
                                         sleep=lambda s: t.__setitem__(0, t[0] + s))
        self.assertEqual(code, 0, err)
        self.assertIn("Waiting for the model server", out)
        self.assertIn("healthy after 2m", out)
        ev = last_action()
        self.assertEqual((ev["meta"]["result"], ev["meta"]["waited_s"]), ("healthy", 150))

    def test_wait_times_out(self):
        t = [0.0]
        code, _, err = self.run_it("start", "--wait", "--timeout", "2", clock=lambda: t[0],
                                   sleep=lambda s: t.__setitem__(0, t[0] + s))
        self.assertEqual(code, 1)
        self.assertIn("wasn't healthy after 2 min", err)
        ev = last_action()
        self.assertEqual((ev["outcome"], ev["reason"], ev["meta"]["result"]), ("error", "timeout", "timeout"))

    def test_start_json_for_the_bridge(self):
        self.ec2.state, self.ec2.launch, self.health = "running", int(time.time()) - 60, True
        code, out, _ = self.run_it("start", "--wait", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["result"], "healthy")

    def test_bad_arguments(self):
        for argv in (["start", "--timeout", "99"], ["start", "--now"], ["status", "--all"], ["frobnicate"]):
            self.assertEqual(self.run_it(*argv)[0], 2, argv)

    def test_needs_root(self):
        with mock.patch.object(self.rt.files, "is_root", lambda: False):
            code, _, err = self.run_it("status")
        self.assertEqual(code, 1)
        self.assertIn("sudo ra-gpu", err)


class RaGpuStatusTest(RaGpuBase):
    def test_classify(self):
        c, now = self.rt.classify, 10_000
        self.assertEqual(c("stopped", False, None, now), "stopped")
        self.assertEqual(c("stopping", False, None, now), "stopping")
        self.assertEqual(c("pending", False, now, now), "starting")
        self.assertEqual(c("running", False, now - 60, now), "starting")
        self.assertEqual(c("running", False, now - 3600, now), "running")
        self.assertEqual(c("running", True, now - 60, now), "healthy")

    def test_transition_time(self):
        self.assertEqual(self.rt.transition_time("User initiated (2026-12-04 18:03:11 GMT)"), 1796407391)
        self.assertIsNone(self.rt.transition_time(""))
        self.assertIsNone(self.rt.transition_time("Server.InternalError"))

    def test_ledger_hours_across_midnight_and_estimates(self):
        now = int(self.rt.datetime.datetime(2026, 12, 4, 2, 0, tzinfo=TZ).timestamp())
        midnight = now - 2 * 3600
        runs, closed = self.rt.observe([], "running", midnight - 3600, None, now - 1800)  # 23:00 yesterday
        self.assertFalse(closed)
        runs, closed = self.rt.observe(runs, "stopped", None, midnight + 1800, now)  # stopped 00:30 (EC2 says)
        self.assertTrue(closed)
        hours, about = self.rt.hours_today(runs, now, TZ)
        self.assertEqual((hours, about), (0.5, False))
        # a new run whose stop EC2 doesn't date ends at the last time it was seen running
        runs, _ = self.rt.observe(runs, "running", now - 1200, None, now - 600)
        runs, _ = self.rt.observe(runs, "stopped", None, None, now)
        hours, about = self.rt.hours_today(runs, now, TZ)
        self.assertEqual((round(hours, 3), about), (round(0.5 + 600 / 3600, 3), True))
        # a later start (new LaunchTime) closes a run that was never seen stopping
        runs, _ = self.rt.observe(runs, "running", now - 300, None, now - 200)
        runs, _ = self.rt.observe(runs, "running", now - 60, None, now)
        self.assertEqual([r["end"] is None for r in runs[-2:]], [False, True])

    def test_status_lines(self):
        self.ec2.state, self.ec2.launch, self.health = "running", int(time.time()) - 1800, True
        code, out, _ = self.run_it("status")
        self.assertEqual(code, 0)
        self.assertIn("State: healthy", out)
        self.assertIn("Up: 30m", out)
        self.assertRegex(out, r"Past 24 h: (about )?0\.5 h of the 4 h daily cap · ~\$0\.40 at \$0\.805/h")
        code, out, _ = self.run_it("status", "--brief")
        self.assertRegex(out, r"^GPU box: healthy · up 30m · past 24 h: ")
        s = json.loads(self.run_it("status", "--json")[1])
        self.assertEqual((s["state"], s["cap_hours"]), ("healthy", 4))
        self.assertEqual(last_action()["action"], "gpu.status")

    def test_no_box(self):
        self.box = None
        self.assertEqual(self.run_it("status", "--brief")[1], "")
        self.assertIn("not set up", self.run_it("status")[1])
        self.assertEqual(json.loads(self.run_it("status", "--json")[1]), {"state": "absent"})
        self.assertEqual(self.invoked, [])

    def test_parse_config(self):
        self.assertEqual(self.rt.parse_config(json.dumps(dict(BOX, region="us-west-2"))), BOX)
        for bad in ("nope", json.dumps(dict(BOX, private_ip="8.8.8.8")), json.dumps(dict(BOX, instance_id="x")),
                    json.dumps(dict(BOX, model_port=0))):
            with self.assertRaises(self.rt.Failed):
                self.rt.parse_config(bad)


class RaGpuStopTest(RaGpuBase):
    def test_stop(self):
        self.ec2.state = "running"
        before = len(gpu_activity())
        code, out, _ = self.run_it("stop")
        self.assertEqual(code, 0)
        self.assertIn("stopping", out)
        self.assertEqual([(a["action"], a["outcome"]) for a in gpu_activity()[before:]], [("stop", "started")])
        code, out, _ = self.run_it("stop")
        self.assertIn("already stopping", out)
        self.assertEqual(last_action()["outcome"], "noop")

    def test_host_shutdown_only_as_root_and_only_when_stopping(self):
        code, _, err = self.run_it("stop", "--host-shutdown")  # SUDO_UID set: the agent
        self.assertEqual(code, 3)
        sent = []
        with mock.patch.dict(os.environ, {"SUDO_UID": ""}), \
                mock.patch.object(self.rt, "invoke_async", lambda payload: sent.append(payload)):
            with mock.patch.object(self.rt, "system_stopping", lambda: False):
                self.assertEqual(self.run_it("stop", "--host-shutdown")[0], 0)
            self.assertEqual(sent, [])
            with mock.patch.object(self.rt, "system_stopping", lambda: True):
                self.assertEqual(self.run_it("stop", "--host-shutdown")[0], 0)
        self.assertEqual(len(sent), 1)
        req = sent[0]["gpu_request"]
        self.assertEqual((req["action"], req["via"]), ("stop", "host_shutdown"))
        self.assertTrue(gpu.verify(req))

    def test_host_shutdown_never_fails(self):
        def boom(payload):
            raise TimeoutError("network down")

        with mock.patch.dict(os.environ, {"SUDO_UID": ""}), \
                mock.patch.object(self.rt, "system_stopping", lambda: True), \
                mock.patch.object(self.rt, "invoke_async", boom):
            code, _, err = self.run_it("stop", "--host-shutdown")
        self.assertEqual(code, 0)
        self.assertIn("stops itself when idle", err)
        self.assertEqual(last_action()["outcome"], "error")
        with mock.patch.dict(os.environ, {"SUDO_UID": ""}), \
                mock.patch.object(self.rt, "system_stopping", lambda: True), \
                mock.patch.object(self.rt, "box_config", lambda: (_ for _ in ()).throw(self.rt.Failed("ssm"))):
            self.assertEqual(self.run_it("stop", "--host-shutdown")[0], 0)

    def test_refresh_closes_an_open_run(self):
        self.ec2.state, self.ec2.launch = "running", int(time.time()) - 900
        self.run_it("status")
        self.ec2.state, self.ec2.transition = "stopped", "User initiated (2026-12-04 18:03:11 GMT)"
        before = len(gpu_activity())
        with mock.patch.dict(os.environ, {"SUDO_UID": ""}):
            self.assertEqual(self.run_it("refresh")[0], 0)
        runs = self.rt.load_runs()
        self.assertIsNotNone(runs[-1]["end"])
        self.assertEqual(last_action()["action"], "gpu.refresh")
        event, = gpu_activity()[before:]
        self.assertEqual((event["actor"], event["action"], event["outcome"]), ("system", "stop", "done"))
        self.assertEqual(event["details"], {"reason": "unknown", "trace_id": last_action()["trace_id"]})
        self.invoked.clear()
        with mock.patch.dict(os.environ, {"SUDO_UID": ""}):
            self.run_it("refresh")
        self.assertEqual(self.invoked, [], "no open run: no AWS call")
        self.assertEqual(gpu_activity()[before:], [event])
        self.assertEqual(self.run_it("refresh")[0], 3, "only root's idle-check")

    def test_stopping_is_accounted_for_before_the_stop_is_observed(self):
        self.ec2.state, self.ec2.launch = "running", int(time.time()) - 900
        self.run_it("status")
        before = len(gpu_activity())
        self.ec2.state = "stopping"
        with mock.patch.dict(os.environ, {"SUDO_UID": ""}):
            self.assertEqual(self.run_it("refresh")[0], 0)
            end = self.rt.load_runs()[-1]["end"]
            self.assertIsNotNone(end, "stopping ends the run for cap accounting")
            self.assertEqual(gpu_activity()[before:], [])
            self.ec2.state = "stopped"
            self.ec2.reason_code = "Client.InstanceInitiatedShutdown"
            self.assertEqual(self.run_it("status")[0], 0)
            self.assertEqual(self.run_it("refresh")[0], 0)
        event, = gpu_activity()[before:]
        self.assertEqual(event["details"]["reason"], "instance_shutdown")
        self.assertEqual(self.rt.load_runs()[-1]["end"], end)

    def test_failed_refresh_leaves_the_run_available_for_retry(self):
        self.ec2.state, self.ec2.launch = "running", int(time.time()) - 900
        self.run_it("status")
        before = len(gpu_activity())
        with mock.patch.dict(os.environ, {"SUDO_UID": ""}), \
                mock.patch.object(self.rt, "ask", side_effect=OSError("private details")):
            self.assertEqual(self.run_it("refresh")[0], 1)
        self.assertEqual(gpu_activity()[before:], [])
        self.assertIsNone(self.rt.load_runs()[-1]["end"])
        event = last_action()
        self.assertEqual((event["action"], event["outcome"], event["reason"]),
                         ("gpu.refresh", "error", "status_failed"))


class GpuWakeTest(unittest.TestCase):
    def setUp(self):
        from chat import gpu_wake
        self.gw = gpu_wake

    def fake_run(self, answers):
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw.get("env", {}).get("RA_TRACE_ID")))
            code, out = answers[argv[3]]
            return mock.Mock(returncode=code, stdout=json.dumps(out))

        return run, calls

    def test_healthy_or_absent_box_sends_nothing(self):
        for state in ("healthy", "absent"):
            run, calls = self.fake_run({"status": (0, {"state": state})})
            sent = []
            self.assertEqual(self.gw.ensure_ready(sent.append, "t_0123abcd", run), (True, None))
            self.assertEqual((sent, [c[0][3] for c in calls]), ([], ["status"]))

    def test_unknown_state_leaves_the_wake_to_the_provider(self):
        for code, out in ((1, {}), (0, {})):
            run, _ = self.fake_run({"status": (code, out)})
            sent = []
            self.assertEqual(self.gw.ensure_ready(sent.append, None, run), (False, None))
            self.assertEqual(sent, [])

    def test_warms_up_with_one_notice(self):
        run, calls = self.fake_run({"status": (0, {"state": "stopped"}), "start": (0, {"result": "healthy"})})
        sent = []
        self.assertEqual(self.gw.ensure_ready(sent.append, "t_0123abcd", run), (True, None))
        self.assertEqual(sent, [self.gw.WARMING])
        self.assertTrue(sent[0].startswith("🧠 Local model warming up\nAbout 3 minutes"))
        self.assertEqual(calls[1][0], ["sudo", "-n", self.gw.RA_GPU, "start", "--wait", "--timeout", "8", "--json"])
        self.assertEqual(calls[1][1], "t_0123abcd", "the turn's trace id reaches ra-gpu")
        ev = support_last_turns_action()
        self.assertEqual((ev["action"], ev["outcome"], ev["meta"]["result"]), ("bridge.gpu_wake", "ok", "healthy"))

    def test_failure_gives_the_unavailable_reason(self):
        run, _ = self.fake_run({"status": (0, {"state": "stopped"}), "start": (1, {"result": "timeout"})})
        ready, why = self.gw.ensure_ready(None, "t_0123abcd", run)
        self.assertFalse(ready)
        self.assertEqual(self.gw.unavailable(why), "the GPU box didn't start: the model server wasn't ready after 8 min")
        run, _ = self.fake_run({"status": (0, {"state": "stopped"}), "start": (3, {})})
        self.assertIn("refused", self.gw.ensure_ready(None, None, run)[1])
        ev = support_last_turns_action()
        self.assertEqual((ev["outcome"], ev["reason"]), ("error", "error"))

    def test_feature_word(self):
        from chat import telegram_files
        self.assertEqual(telegram_files.parse_features("images local-model", known=(self.gw.FEATURE,)),
                         {"local-model"})
        self.assertNotIn("local-model", telegram_files.parse_features("images local-model"))  # not an /agent column

    def test_bridge_reports_unavailable_when_the_box_doesnt_start(self):
        from chat import telegram_bridge as tb
        why = "the GPU box didn't start: it stopped while the model loaded"
        with mock.patch.object(tb.gpu_wake, "needs_gpu", lambda root, agent, model=None: True), \
                mock.patch.object(tb.gpu_wake, "ensure_ready",
                                  lambda send, tid: (False, "it stopped while the model loaded")), \
                mock.patch.object(tb.accounts, "start_chat", side_effect=AssertionError("must not run")):
            result, outcome, reason, _ = tb._run_agent("local", None, "hi", 42, 42, None, (), None, "t_0123abcd")
        self.assertEqual(result, (None, f"local error: local isn't available: {why}",
                                  {"resets": None, "unavailable": why}))
        self.assertEqual((outcome, reason), ("error", "unavailable"), "same reason as the provider's own fallback")

    def test_bridge_passes_gpu_ready_only_when_it_knows(self):
        from chat import telegram_bridge as tb
        for answer, ready in (((True, None), "1"), ((False, None), None)):
            seen = {}

            def start(agent, account, session, extra, root, **kw):
                seen.update(extra)
                raise OSError("stop here")
            with mock.patch.object(tb.gpu_wake, "needs_gpu", lambda root, agent, model=None: True), \
                    mock.patch.object(tb.gpu_wake, "ensure_ready", lambda send, tid: answer), \
                    mock.patch.object(tb.accounts, "start_chat", start):
                tb._run_agent("local", None, "hi", 42, 42, None, (), None, "t_0123abcd")
            self.assertEqual(seen["RA_GPU_READY"], ready, answer)


def support_last_turns_action():
    files = sorted(glob.glob(os.path.join(support.TRACES, "turns", "*.jsonl")))
    events = [json.loads(line) for f in files for line in pathlib.Path(f).read_text().splitlines()]
    return [e for e in events if e.get("type") == "action"][-1]


class HostHooksTest(unittest.TestCase):
    def test_host_line(self):
        import host_status
        with mock.patch.object(host_status.os.path, "exists", lambda p: p == host_status.RA_GPU):
            run = mock.Mock(return_value=mock.Mock(returncode=0, stdout="GPU box: stopped · today 0.0 h\n"))
            self.assertEqual(host_status.gpu_line(run), "GPU box: stopped · today 0.0 h")
            run = mock.Mock(return_value=mock.Mock(returncode=0, stdout=""))
            self.assertIsNone(host_status.gpu_line(run))
            run = mock.Mock(return_value=mock.Mock(returncode=1, stdout=""))
            self.assertIn("unknown", host_status.gpu_line(run))
        self.assertIsNone(host_status.gpu_line(mock.Mock(side_effect=AssertionError)) if not os.path.exists(
            host_status.RA_GPU) else None)

    def test_shutdown_unit(self):
        unit = (ROOT / "host/systemd/remote-agent-gpu-stop.service").read_text()
        self.assertIn("ExecStop=-/usr/local/bin/ra-gpu stop --host-shutdown\n", unit)
        self.assertIn("After=network-online.target", unit)  # stops while the network is still up
        self.assertRegex(unit, r"TimeoutStopSec=([1-9]|1[0-9]|20)\n")
        self.assertIn("RemainAfterExit=yes", unit)
        self.assertLess(self_budget(), 20)

    def test_agentctl_wiring(self):
        text = (ROOT / "host/bin/agentctl").read_text()
        self.assertIn(" ra-gpu ", support.agentctl_function("ensure_sudoers") + " " + text[text.index("ROOT_TOOLS=("):
                                                                                       text.index(")", text.index("ROOT_TOOLS=("))])
        self.assertIn("install_gpu_stop_unit\n", support.agentctl_function("install_unit"))
        self.assertIn("ra-gpu refresh", support.agentctl_function("cmd_idle_check"))
        self.assertIn("gpu_status", support.agentctl_function("cmd_status"))


def self_budget():
    return support.load_tool("ra-gpu").SHUTDOWN_BUDGET


if __name__ == "__main__":
    unittest.main()
