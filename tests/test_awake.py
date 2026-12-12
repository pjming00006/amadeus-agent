"""Keep-awake holds and idle settings (host/rootlib/ra_common/awake.py): the holds' reader limits, the writers
(lib/awake_holds.py, the bridge, the dev-job worker), the one settings reader and writer, root's ra-idle, the
Lambda's /idle, /host and `agentctl idle-check`."""

import contextlib
import glob
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from support import notice_sender
import support
from support import ROOT, load_tool

support.stub_boto3()
for _k, _v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(_k, _v)  # the Lambda's handler reads these at import

from ra_common import awake  # noqa: E402  (host/rootlib, on sys.path through support)
import awake_holds  # noqa: E402
import host_status  # noqa: E402

KEY = b"k" * 32
NOW = 1_800_000_000
BOOT = NOW - 3 * 3600


class TempDir(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.holds = str(self.tmp / "holds")

    def write_hold(self, source, key, until, created=NOW, mtime=NOW, **extra):
        os.makedirs(self.holds, exist_ok=True)
        p = os.path.join(self.holds, f"{source}--{key}.json")
        pathlib.Path(p).write_text(json.dumps(dict({"v": 1, "source": source, "key": key, "reason": "r",
                                                    "created": created, "until": until}, **extra)))
        os.utime(p, (mtime, mtime))
        return p


class HoldReaderTest(TempDir):
    """active(): what agentctl idle-check counts."""

    def active(self, now, cap=240, seen=None):
        return awake.active(awake.holds(self.holds), now, BOOT, cap, seen)

    def test_hold_keeps_the_host_up_until_its_until(self):
        self.write_hold("devjob", "abc123", until=NOW + 600)
        self.assertEqual([h["key"] for h in self.active(NOW + 599)], ["abc123"])
        self.assertEqual(self.active(NOW + 600), [])

    def test_expired_hold_does_not_count(self):
        self.write_hold("bridge", "turns", until=NOW - 1)
        self.assertEqual(self.active(NOW), [])

    def test_over_cap_hold_does_not_count_even_with_a_far_until(self):
        self.write_hold("devjob", "x", until=NOW + 10 ** 6, created=NOW)
        self.assertEqual(len(self.active(NOW + 239 * 60)), 1)
        self.assertEqual(self.active(NOW + 240 * 60), [])

    def test_rewriting_created_cant_move_roots_first_seen(self):
        seen = {"devjob/x": NOW - 300 * 60}  # root saw it 5 h ago
        self.write_hold("devjob", "x", until=NOW + 3600, created=NOW)  # the writer claims "just now"
        self.assertEqual(self.active(NOW, seen=seen), [])

    def test_hold_written_before_this_boot_is_stale(self):
        self.write_hold("devjob", "x", until=NOW + 3600, mtime=BOOT - 1)
        self.assertEqual(self.active(NOW), [])

    def test_odd_files_are_skipped(self):
        os.makedirs(self.holds)
        (pathlib.Path(self.holds) / "bridge--turns.json").write_text("not json")
        (pathlib.Path(self.holds) / "x--y.json").write_text(json.dumps({"source": "a", "key": "b", "until": NOW + 60}))
        secret = self.tmp / "secret.json"
        secret.write_text(json.dumps({"source": "s", "key": "k", "until": NOW + 60}))
        os.symlink(secret, os.path.join(self.holds, "s--k.json"))
        self.assertEqual(awake.holds(self.holds), [])

    def test_check_holds_records_first_seen_and_forgets_released(self):
        seen = str(self.tmp / "run/seen.json")
        self.write_hold("devjob", "x", until=NOW + 3600)
        cfg = {"awake_hold_max_minutes": 60}
        with mock.patch.object(awake.time, "time", lambda: NOW):
            self.assertEqual(len(awake.check_holds(NOW, BOOT, d=self.holds, seen_path=seen, config=cfg)), 1)
        self.assertEqual(json.loads(pathlib.Path(seen).read_text()), {"devjob/x": NOW})
        # a refresh 61 min later: the cap (60 min from first seen) ends it, whatever until says
        self.write_hold("devjob", "x", until=NOW + 7200, mtime=NOW + 61 * 60)
        self.assertEqual(awake.check_holds(NOW + 61 * 60, BOOT, d=self.holds, seen_path=seen, config=cfg), [])
        os.unlink(os.path.join(self.holds, "devjob--x.json"))
        awake.check_holds(NOW + 62 * 60, BOOT, d=self.holds, seen_path=seen, config=cfg)
        self.assertEqual(json.loads(pathlib.Path(seen).read_text()), {})


class HoldWriterTest(TempDir):
    def test_register_refresh_keeps_created_and_release(self):
        self.assertTrue(awake.register("devjob", "abc123", "dev job\nrunning", NOW + 60, now=NOW, d=self.holds))
        self.assertFalse(awake.register("devjob", "abc123", "dev job", NOW + 120, now=NOW + 30, d=self.holds))
        (h,) = awake.holds(self.holds)
        self.assertEqual((h["created"], h["until"], h["reason"]), (NOW, NOW + 120, "dev job"))
        self.assertTrue(awake.release("devjob", "abc123", d=self.holds))
        self.assertFalse(awake.release("devjob", "abc123", d=self.holds))

    def test_bad_names_are_refused(self):
        for source, key in (("Dev", "x"), ("devjob", "../x"), ("devjob", "")):
            with self.assertRaises(ValueError):
                awake.register(source, key, "r", NOW + 60, now=NOW, d=self.holds)

    def test_writer_prunes_expired_holds(self):
        self.write_hold("old", "x", until=NOW - 5)
        awake.register("devjob", "y", "r", NOW + 60, now=NOW, d=self.holds)
        self.assertEqual(sorted(os.listdir(self.holds)), ["devjob--y.json"])

    def test_sync_adds_refreshes_and_releases_and_traces_changes_only(self):
        before = len(trace_actions("awake"))
        self.assertTrue(awake_holds.sync("devjob", {"a1": "dev job running", "BAD KEY": "x"}, d=self.holds))
        self.assertTrue(awake_holds.sync("devjob", {"a1": "dev job running"}, d=self.holds))  # refresh: no event
        self.assertTrue(awake_holds.sync("devjob", {}, d=self.holds))
        self.assertEqual(awake.holds(self.holds), [])
        events = trace_actions("awake")[before:]
        self.assertEqual([(e["action"], e["meta"]) for e in events],
                         [("awake.hold", {"source": "devjob", "holds": 1}),
                          ("awake.release", {"source": "devjob", "holds": 1})])

    def test_sync_failure_is_traced(self):
        pathlib.Path(self.holds).write_text("a file, not a dir")
        before = len(trace_actions("awake"))
        self.assertFalse(awake_holds.sync("bridge", {"turns": "x"}, d=self.holds))
        (e,) = trace_actions("awake")[before:]
        self.assertEqual((e["action"], e["outcome"], e["reason"]), ("awake.sync", "error", "write_failed"))


def trace_actions(tool):
    out = []
    for f in sorted(glob.glob(os.path.join(support.TRACES, "**", "*.jsonl"), recursive=True)):
        for line in pathlib.Path(f).read_text().splitlines():
            e = json.loads(line)
            if e.get("type") == "action" and e.get("tool") == tool:
                out.append(e)
    return out


class MigratedSourcesTest(TempDir):
    """The dev-job worker and the bridge register holds where agentctl used to look at their own markers."""

    def test_running_dev_jobs_hold_the_host_and_release_when_done(self):
        from devjobs import dev_job_worker
        active = ["abc123"]
        dj = types.SimpleNamespace(active_ids=lambda: list(active), log=lambda m: None)
        stop = threading.Event()
        real_sync = awake_holds.sync
        with mock.patch.object(dev_job_worker, "_dj", lambda: dj), \
                mock.patch.object(awake_holds, "sync", lambda s, w, **kw: real_sync(s, w, d=self.holds, **kw)):
            t = threading.Thread(target=dev_job_worker.keep_awake, args=(stop,), daemon=True)
            t.start()
            self.wait_for(lambda: [h["key"] for h in awake.holds(self.holds)] == ["abc123"])
            hold = awake.holds(self.holds)[0]
            self.assertEqual(len(awake.active([hold], int(time.time()), 0, 240)), 1)
            active.clear()
            dev_job_worker.AWAKE.set()
            self.wait_for(lambda: awake.holds(self.holds) == [])
            stop.set()
            dev_job_worker.AWAKE.set()
            t.join(5)

    def wait_for(self, cond):
        for _ in range(200):
            if cond():
                return
            time.sleep(0.02)
        self.fail("condition not reached")

    def test_bridge_holds_while_turns_are_queued_or_running(self):
        from chat import chat_bridge
        calls = []
        bridge = types.SimpleNamespace(keep_awake=True, awake_busy=None, awake_at=0.0, cond=threading.Condition(),
                                       pending={}, running={})
        real_sync = awake_holds.sync
        with mock.patch.object(awake_holds, "sync",
                               lambda s, w: calls.append((s, dict(w))) or real_sync(s, w, d=self.holds)):
            chat_bridge.Bridge.awake_tick(bridge)  # nothing waits: no hold
            bridge.pending["m1"] = {}
            chat_bridge.Bridge.awake_tick(bridge)
            self.assertEqual([(h["source"], h["key"]) for h in awake.holds(self.holds)], [("bridge", "turns")])
            chat_bridge.Bridge.awake_tick(bridge)  # unchanged and fresh: no rewrite
            bridge.pending.clear()
            bridge.running["lane"] = object()
            chat_bridge.Bridge.awake_tick(bridge)  # still busy, not due: same hold
            bridge.running.clear()
            chat_bridge.Bridge.awake_tick(bridge)
        self.assertEqual(awake.holds(self.holds), [])
        self.assertEqual(calls, [("bridge", {}), ("bridge", {"turns": "chat turns queued or running"}), ("bridge", {})])

    def test_bridge_without_keep_awake_writes_nothing(self):
        from chat import chat_bridge
        bridge = types.SimpleNamespace(keep_awake=False)
        with mock.patch.object(awake_holds, "sync", side_effect=AssertionError("no hold in tests")):
            chat_bridge.Bridge.awake_tick(bridge)


class SettingsTest(TempDir):
    def override(self, values, mode=0o644):
        d = self.tmp / "idle"
        d.mkdir(exist_ok=True)
        p = d / "settings.json"
        p.write_text(json.dumps({"v": 1, "changed": NOW, "values": values}))
        os.chmod(p, mode)
        return str(p)

    def test_defaults_come_from_the_host_config(self):
        s = awake.settings(config={"idle_stop_minutes": 60, "task_idle_stop_minutes": 10}, override="/nonexistent")
        self.assertEqual(s, {"idle_stop_minutes": (60, "default"), "task_idle_stop_minutes": (10, "default"),
                             "awake_hold_max_minutes": (240, "default")})
        self.assertEqual(awake.settings(config={}, override="/nonexistent")["idle_stop_minutes"], (0, "default"))

    def test_override_wins_and_only_from_a_trusted_file(self):
        p = self.override({"idle_stop_minutes": 30, "awake_hold_max_minutes": 5})  # 5: out of bounds, ignored
        s = awake.settings(config={"idle_stop_minutes": 60}, override=p, owner=os.getuid())
        self.assertEqual((s["idle_stop_minutes"], s["awake_hold_max_minutes"]), ((30, "override"), (240, "default")))
        os.chmod(p, 0o666)
        self.assertEqual(awake.settings(config={"idle_stop_minutes": 60}, override=p, owner=os.getuid())
                         ["idle_stop_minutes"], (60, "default"))

    def test_bounds(self):
        for name, ok, bad in (("idle_stop_minutes", (0, 15, "60"), (1, 14, -1, "x", True, 10 ** 7)),
                              ("task_idle_stop_minutes", (0, 5, 30), (4, -5)),
                              ("awake_hold_max_minutes", (30, 1440), (0, 29, 1441))):
            for v in ok:
                self.assertEqual(awake.check(name, v), int(v))
            for v in bad:
                with self.assertRaises(ValueError, msg=(name, v)):
                    awake.check(name, v)
        with self.assertRaises(ValueError):
            awake.check("nope", 5)

    def test_change_validates_writes_and_records(self):
        p = str(self.tmp / "idle/settings.json")
        with mock.patch.object(awake, "CONFIG_FILE", "/nonexistent"):
            with self.assertRaises(ValueError):
                awake.change("idle_stop_minutes", 10, by="telegram:1", via="telegram", path=p)
            self.assertFalse(os.path.exists(p))
            self.assertEqual(awake.change("idle_stop_minutes", 45, by="telegram:1", via="telegram", at=NOW, path=p),
                             (0, 45, "override"))
            self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o644")
            self.assertEqual(awake.change("idle_stop_minutes", None, by="telegram:1", via="telegram", path=p),
                             (45, 0, "default"))
        evs = [e for e in activity_events() if e["action"] in ("idle-set", "idle-reset")][-2:]
        self.assertEqual([(e["source"], e["action"], e["outcome"], e["details"]["value"]) for e in evs],
                         [("power", "idle-set", "done", 45), ("power", "idle-reset", "done", 0)])
        acts = [e for e in trace_actions("ra-idle") if e["action"].startswith("power.idle")][-2:]
        self.assertEqual([e["action"] for e in acts], ["power.idle_set", "power.idle_reset"])


def activity_events():
    out = []
    for f in sorted(glob.glob(os.path.join(support.ACTIVITY, "host", "*.jsonl"))):
        out += [json.loads(line) for line in pathlib.Path(f).read_text().splitlines()]
    return out


class AllReadersTest(TempDir):
    """One override changes what agentctl, /host and ra-idle --status read."""

    def setUp(self):
        super().setUp()
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"provider": "claude", "idle_stop_minutes": 60, "task_idle_stop_minutes": 10}))
        over = self.tmp / "idle/settings.json"
        over.parent.mkdir()
        over.write_text(json.dumps({"v": 1, "changed": NOW, "values": {"idle_stop_minutes": 20}}))
        for k, v in (("CONFIG_FILE", str(cfg)), ("OVERRIDE_FILE", str(over)), ("HOLDS_DIR", self.holds)):
            p = mock.patch.object(awake, k, v)
            p.start()
            self.addCleanup(p.stop)
        # the override must be root's; here the tests' user stands in for root
        real = awake.load_override
        p = mock.patch.object(awake, "load_override", lambda path=None, owner=0: real(path, os.getuid()))
        p.start()
        self.addCleanup(p.stop)

    def test_agentctl_get(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            awake.main(["get", "idle_stop_minutes"])
            awake.main(["get", "task_idle_stop_minutes"])
        self.assertEqual(out.getvalue().split(), ["20", "10"])

    def test_host_status(self):
        with mock.patch.object(host_status, "ssm_session_open", lambda: False), \
                mock.patch.object(host_status.os, "getloadavg", lambda: (0, 0, 0)), \
                mock.patch.object(host_status, "owner_activity", lambda: 0), \
                mock.patch.object(host_status, "provider_last_activity", lambda p: 0), \
                mock.patch.object(host_status, "activity_providers", lambda cfg: []):
            awake.register("devjob", "abc123", "dev job running", int(time.time()) + 600, d=self.holds)
            lines = host_status.idle_lines({})
        self.assertEqual(lines[0], "Idle settings: stop 20 min (override) · after a task 10 min (default) · "
                                   "hold max 240 min (default)")
        self.assertEqual(lines[1], "Keep-awake holds: 1")
        self.assertRegex(lines[2], r"^  devjob abc123 · dev job running · ends in (9|10)m$")
        self.assertEqual(lines[3], "Auto-stop: after 20 min idle · busy (hold)")

    def test_ra_idle_status(self):
        rt = load_tool("ra-idle")
        out = io.StringIO()
        with mock.patch.object(rt.files, "is_root", lambda: True), contextlib.redirect_stdout(out):
            self.assertEqual(rt.main(["--status"]), 0)
        self.assertEqual(out.getvalue().splitlines(), ["⏱ Idle settings", "Stop: 20 min (override)",
                                                       "After a task: 10 min (default)", "Hold max: 240 min (default)"])


class RaIdleTest(TempDir):
    """Root's ra-idle --approval with tokens the Lambda's /idle signs."""

    def setUp(self):
        super().setUp()
        support.add_wake_bot_src()
        import idle as lambda_idle
        self.li = lambda_idle
        self.rt = load_tool("ra-idle")
        self.rt.SECRETS_DIR = str(self.tmp)
        self.rt.STATE_DIR = str(self.tmp / "idle-state")
        over = str(self.tmp / "idle/settings.json")
        real_load, real_settings, real_change = awake.load_override, awake.settings, awake.change
        for p in (mock.patch.object(self.rt.files, "is_root", lambda: True),
                  mock.patch.object(self.rt.approval, "load_approval_key", lambda *a, **k: KEY),
                  mock.patch.object(awake, "CONFIG_FILE", "/nonexistent"),
                  mock.patch.object(awake, "load_override", lambda path=None, owner=0: real_load(path or over, os.getuid())),
                  mock.patch.object(awake, "settings",
                                    lambda **kw: real_settings(**dict(kw, override=kw.get("override") or over,
                                                                      owner=os.getuid()))),
                  mock.patch.object(awake, "change", lambda *a, **kw: real_change(*a, **dict(kw, path=over)))):
            p.start()
            self.addCleanup(p.stop)
        self.over = over

    def token(self, text, now=None):
        import telegram_cards
        queued, real_time = [], time.time
        h = self.li.h
        with mock.patch.object(h, "CHAT_QUEUE_URL", "https://sqs/q"), \
                mock.patch.object(self.li, "approval_key", lambda: KEY), \
                mock.patch.object(self.li, "is_owner", lambda u: True), \
                mock.patch.object(h, "queue_for_bridge", lambda body: queued.append(body)), \
                mock.patch.object(telegram_cards, "telegram_reply", lambda chat, text: ("reply", text)), \
                mock.patch.object(h, "http", lambda code, body: ("http", code)), \
                mock.patch.object(self.li.time, "time", lambda: now or real_time()), \
                contextlib.redirect_stdout(io.StringIO()):
            r = self.li.cmd_idle(text, 7, 42)
        self.assertEqual(r, ("http", 200))
        (body,) = queued
        return body["idle_approval"]

    def apply(self, token):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = self.rt.cmd_approval(io.StringIO(json.dumps(token)))
        return code, json.loads(out.getvalue())["text"]

    def current(self):
        return awake.settings()

    def test_set_then_reset(self):
        n = len(support.LAMBDA_ACTIVITY)
        code, text = self.apply(self.token("/idle stop 30"))
        (ev,) = support.LAMBDA_ACTIVITY[n:]
        self.assertEqual((ev["source"], ev["action"], ev["outcome"], ev["details"]["setting"]),
                         ("power", "idle-set", "approved", "stop"))
        self.assertEqual(code, 0, text)
        self.assertEqual(text, "⏱ Idle settings changed\nStop: off → 30 min (override)")
        self.assertEqual(self.current()["idle_stop_minutes"], (30, "override"))
        code, text = self.apply(self.token("/idle reset"))
        self.assertEqual(code, 0, text)
        self.assertEqual(self.current()["idle_stop_minutes"], (0, "default"))

    def test_invalid_value_refused_and_nothing_changed(self):
        code, text = self.apply(self.token("/idle stop 10"))
        self.assertEqual(code, 3)
        self.assertIn("at least 15", text)
        code, text = self.apply(self.token("/idle hold 5000"))
        self.assertEqual(code, 3)
        self.assertFalse(os.path.exists(self.over))

    def test_forged_replayed_and_stale_tokens_refused(self):
        t = self.token("/idle task 30")
        forged = dict(t, value="60")
        self.assertEqual(self.apply(forged)[0], 3)
        self.assertEqual(self.apply(t)[0], 0)
        code, text = self.apply(t)
        self.assertEqual(code, 3)
        self.assertIn("used already", text)
        old = self.token("/idle task 45", now=time.time() - 600)
        code, text = self.apply(old)
        self.assertEqual(code, 3)
        self.assertIn("newer idle change", text)
        self.assertEqual(self.current()["task_idle_stop_minutes"], (30, "override"))

    def test_lambda_refuses_others_and_shows_usage(self):
        import telegram_cards
        h = self.li.h
        with mock.patch.object(h, "CHAT_QUEUE_URL", "https://sqs/q"), \
                mock.patch.object(self.li, "is_owner", lambda u: False), \
                mock.patch.object(telegram_cards, "telegram_reply", lambda chat, text: text):
            n = len(support.LAMBDA_ACTIVITY)
            self.assertIn("Only the owner", self.li.cmd_idle("/idle stop 30", 7, 43))
            (ev,) = support.LAMBDA_ACTIVITY[n:]
            self.assertEqual((ev["action"], ev["outcome"]), ("idle-set", "refused"))
            self.assertIn("/idle stop|task|hold MINUTES", self.li.cmd_idle("/idle", 7, 43))
            self.assertIn("/idle stop|task|hold MINUTES", self.li.cmd_idle("/idle stop soon", 7, 43))
        self.assertEqual(self.li.parse("/idle hold 0300"), ("set", "hold", "300"))
        self.assertEqual(self.li.parse("/idle reset task"), ("reset", "task", ""))

    def test_bridge_relays_to_ra_idle(self):
        from chat import email_relay
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout=b'{"text": "ok", "ok": true}', stderr=b"")

        body = {"idle_approval": {"act": "idle"}, "chat_id": 7}
        self.assertTrue(email_relay.wanted(body))
        tg = types.SimpleNamespace(send=lambda chat, text, **_options: [1])
        email_relay.run_idle_approval(notice_sender(tg), body, runner)
        self.assertEqual(calls, [["sudo", "-n", "/usr/local/bin/ra-idle", "--approval"]])
        relayed = []
        with mock.patch.object(email_relay, "run_idle_approval", lambda tg, body: relayed.append(body)):
            email_relay.relay(notice_sender(tg), body)
        self.assertEqual(relayed, [body])


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class IdleCheckTest(TempDir):
    """agentctl cmd_idle_check with the host stubbed: holds keep the host up; an expired one doesn't."""

    def run_check(self, minutes=60):
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"idle_stop_minutes": minutes, "task_idle_stop_minutes": 0}))
        seen = self.tmp / "seen.json"
        py = (f"import sys; sys.path.insert(0, {str(ROOT / 'host/rootlib')!r}); from ra_common import awake; "
              f"awake.HOLDS_DIR = {self.holds!r}; awake.CONFIG_FILE = {str(cfg)!r}; "
              f"awake.SEEN_FILE = {str(seen)!r}; awake.OVERRIDE_FILE = {str(self.tmp / 'none.json')!r}; "
              "sys.exit(awake.main(sys.argv[1:]))")
        boot = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 5 * 3600))
        script = "\n".join([
            "set -uo pipefail",
            "log() { echo \"LOG $*\"; }", "need_root() { :; }", "pending_restart_check() { :; }",
            "prune_traces() { :; }", "all_agents_last_activity() { echo 0; }", "bridge_turns() { echo 0; }",
            "pgrep() { return 1; }", "systemctl() { return 1; }", f"uptime() {{ echo '{boot}'; }}",
            "cut() { echo 0.00; }", "idle_poweroff() { echo \"POWEROFF $1\"; }",
            f"awake() {{ python3 -I -c {json.dumps(py)} \"$@\"; }}",
            f"LAST_TURN={self.tmp / 'no-marker.json'}", "EVAL_UNIT=x", "AGENT_USER=agent", "RA_ROOT=/nonexistent",
            support.agentctl_function("idle_setting"), support.agentctl_function("idle_minutes"),
            support.agentctl_function("task_idle_minutes"), support.agentctl_function("cmd_idle_check"),
            "cmd_idle_check"])
        p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_active_hold_keeps_the_host_up(self):
        awake.register("devjob", "abc123", "dev job running", int(time.time()) + 600, d=self.holds)
        out = self.run_check()
        self.assertIn("LOG kept awake by devjob/abc123", out)
        self.assertNotIn("POWEROFF", out)

    def test_expired_hold_lets_it_stop(self):
        self.write_hold("devjob", "abc123", until=int(time.time()) - 1, mtime=time.time())
        out = self.run_check()
        self.assertIn("POWEROFF idle_timeout", out)

    def test_off_when_the_setting_is_zero(self):
        self.assertNotIn("POWEROFF", self.run_check(minutes=0))


if __name__ == "__main__":
    unittest.main()
