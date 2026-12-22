"""Offline tests for read-only turns (ra_common/turn.py, host/bin/ra-turn, lib/tracing/turn_record.py).

- root's record of a turn: matched by /proc ancestry (and the service cgroup for a read-only kind), lives exactly as
  long as the process, untrusted records fail closed
- ra-turn begin: only the caller's own child, only known kinds; the record is root's 0644 file
- during a jobfail turn, with RA_TASK_KIND stripped from the environment, ra-email, ra-drive, ra-calendar, ra-repo
  and ra-app refuse side effects (their read-only commands and the owner's --approval still run), agent-dev refuses
  start/cancel and agent-tasks refuses everything but list; a follow-up's record stops follow-up chains
- the bridge has the turn recorded before the prompt goes in; a jobfail turn that can't be recorded doesn't run
"""

import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

import support
from support import live_turn

import accounts  # noqa: E402
from tracing import turn_record  # noqa: E402
from ra_common import Failed, Refused, turn  # noqa: E402

ENV_WITHOUT_KIND = {k: v for k, v in os.environ.items() if k != "RA_TASK_KIND"}


def sleeper(test):
    p = subprocess.Popen(["sleep", "60"])
    test.addCleanup(p.wait)
    test.addCleanup(p.kill)
    return p


class FakeProc:
    """A /proc tree: {pid: (ppid, start, cgroup)}, all owned by the test user."""

    def __init__(self, procs, comm=None):
        self.root = pathlib.Path(tempfile.mkdtemp())
        for pid, (ppid, start, cg) in procs.items():
            d = self.root / str(pid)
            d.mkdir()
            (d / "comm").write_text((comm or {}).get(pid, "python3") + "\n")
            rest = ["S", str(ppid)] + ["0"] * 17 + [str(start)] + ["0"] * 5
            (d / "stat").write_text(f"{pid} (some (odd) name) " + " ".join(rest) + "\n")
            (d / "cgroup").write_text(f"0::{cg}\n" if cg else "")

    def record(self, turns, kind, pid):
        st = turn.proc_stat(pid, str(self.root))
        os.makedirs(turns, 0o755, exist_ok=True)
        parent = turn.proc_stat(st[0], str(self.root))
        (pathlib.Path(turns) / f"{pid}-{st[1]}.json").write_text(json.dumps(
            {"v": 1, "kind": kind, "pid": pid, "start": st[1], "cgroup": turn.proc_cgroup(pid, str(self.root)),
             "parent": st[0], "parent_start": parent and parent[1]}))


class TurnRecordsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.turns = str(self.tmp / "turns")
        p = mock.patch.object(turn, "ROOT_UID", os.geteuid())
        p.start()
        self.addCleanup(p.stop)

    def test_no_records_no_kind(self):
        self.assertIsNone(turn.kind_of(os.getpid(), self.turns))  # the dir doesn't exist: only root could make it
        self.assertIsNone(turn_record.current())
        self.assertFalse(turn_record.read_only())

    def test_a_turn_and_everything_it_starts(self):
        with live_turn("jobfail"):
            self.assertEqual(turn.kind_of(), "jobfail")
            child = sleeper(self)
            self.assertEqual(turn.kind_of(child.pid), "jobfail")  # a descendant
            self.assertIsNone(turn.kind_of(os.getppid()))  # the turn's parent (the bridge) isn't part of it
            self.assertTrue(turn_record.read_only())
            with self.assertRaises(Refused) as cm:
                turn.refuse_side_effect("ra-email send")
            self.assertIn("investigates a failed dev job and is read-only: ra-email send", str(cm.exception))
        self.assertIsNone(turn.kind_of())

    def test_a_record_counts_only_while_its_process_lives(self):
        p = sleeper(self)
        with live_turn("jobfail", pid=p.pid) as f:
            child_of_test = os.getpid()
            self.assertIsNone(turn.kind_of(child_of_test))  # not under that turn
            p.kill()
            p.wait()
            self.assertEqual(turn.records(), [])
            self.assertTrue(os.path.exists(f))

    def test_a_reused_pid_does_not_match(self):
        with live_turn("jobfail") as f:
            r = json.loads(pathlib.Path(f).read_text())
            other = os.path.join(os.path.dirname(f), f"{r['pid']}-{r['start'] + 1}.json")
            pathlib.Path(other).write_text(json.dumps(dict(r, start=r["start"] + 1)))
            os.unlink(f)
            pathlib.Path(f).write_text("{}")  # live_turn removes it again
            self.assertEqual(turn.records(), [])
            os.unlink(other)

    def test_records_not_roots_fail_closed(self):
        with live_turn("followup"):
            os.chmod(turn.TURNS_DIR, 0o777)
            try:
                with self.assertRaises(Failed):
                    turn.kind_of()
                self.assertEqual(turn_record.current(), "unknown")
                self.assertTrue(turn_record.read_only())
                with self.assertRaises(Failed):
                    turn.refuse_side_effect("anything")
            finally:
                os.chmod(turn.TURNS_DIR, 0o755)
        with live_turn("followup"):
            with mock.patch.object(turn, "ROOT_UID", os.geteuid() + 1):  # someone else's dir
                with self.assertRaises(Failed):
                    turn.kind_of()

    def test_user_namespace_is_told_apart(self):
        # Codex's sandbox: a user namespace, where root's files show as uid 65534. It only explains a refusal.
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / "self").mkdir()
            self.assertFalse(turn.in_user_namespace(d))  # no uid_map: not told
            for text, want in (("         0          0 4294967295\n", False), ("      2000          0          1\n", True)):
                (pathlib.Path(d) / "self/uid_map").write_text(text)
                self.assertEqual(turn.in_user_namespace(d), want, text)

    def test_detached_children_in_the_service_cgroup(self):
        chat, rc = "/system.slice/remote-agent-chat.service", "/system.slice/remote-agent.service"
        fp = FakeProc({50: (1, 5, chat), 60: (50, 6, chat), 100: (50, 10, chat), 101: (100, 11, chat),
                       200: (1, 20, chat), 300: (1, 30, rc), 400: (1, 40, "/user.slice")})
        self.addCleanup(shutil.rmtree, fp.root)
        proc = str(fp.root)
        fp.record(self.turns, "jobfail", 100)
        kind = {pid: turn.kind_of(pid, self.turns, proc) for pid in (50, 60, 100, 101, 200, 300, 400)}
        # 200 detached itself (setsid) but is still in the chat service: the bridge runs one turn at a time.
        # 50 is the bridge and 60 its own `sudo ra-email` (a task-failure email, an owner's tap): not the turn.
        self.assertEqual(kind, {50: None, 60: None, 100: "jobfail", 101: "jobfail", 200: "jobfail", 300: None,
                                400: None})
        shutil.rmtree(self.turns)
        fp.record(self.turns, "followup", 100)  # a detached child of a follow-up's run counts too (no chains)
        kind = {pid: turn.kind_of(pid, self.turns, proc) for pid in (50, 60, 101, 200, 300)}
        self.assertEqual(kind, {50: None, 60: None, 101: "followup", 200: "followup", 300: None})
        # A concurrent turn (500 under the bridge) next to the follow-up's run isn't part of it.
        fp2 = FakeProc({50: (1, 5, chat), 100: (50, 10, chat), 500: (50, 50, chat), 501: (500, 51, chat)})
        self.addCleanup(shutil.rmtree, fp2.root)
        shutil.rmtree(self.turns)
        fp2.record(self.turns, "followup", 100)
        self.assertEqual({pid: turn.kind_of(pid, self.turns, str(fp2.root)) for pid in (500, 501)},
                         {500: None, 501: None})

    def test_a_user_session_cgroup_is_not_specific_enough(self):
        fp = FakeProc({100: (1, 10, "/user.slice/user-1000.slice/session-3.scope"),
                       200: (1, 20, "/user.slice/user-1000.slice/session-3.scope")})
        self.addCleanup(shutil.rmtree, fp.root)
        fp.record(self.turns, "jobfail", 100)
        self.assertIsNone(turn.kind_of(200, self.turns, str(fp.root)))


class BeginTest(unittest.TestCase):
    """turn.begin (what `sudo ra-turn begin` runs as root)."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.turns = str(self.tmp / "run/turns")
        p = mock.patch.object(turn, "ROOT_UID", os.geteuid())
        p.start()
        self.addCleanup(p.stop)
        self.child = sleeper(self)
        self.bridge = (os.getpid(), os.getpid())  # (bridge_pid, caller): this test process plays the chat bridge

    def test_records_the_callers_child(self):
        r = turn.begin("jobfail", str(self.child.pid), os.geteuid(), *self.bridge, self.turns, now=5)
        self.assertEqual((r["kind"], r["pid"], r["parent"], r["at"]), ("jobfail", self.child.pid, os.getpid(), 5))
        self.assertEqual(r["parent_start"], turn.proc_stat(os.getpid())[1])
        (name,) = os.listdir(self.turns)
        self.assertEqual(name, f"{self.child.pid}-{r['start']}.json")
        self.assertEqual(os.stat(os.path.join(self.turns, name)).st_mode & 0o777, 0o644)
        self.assertEqual(os.stat(self.turns).st_mode & 0o777, 0o755)
        self.assertEqual(turn.kind_of(self.child.pid, self.turns), "jobfail")

    def test_a_peer_mail_turn_carries_its_conversation(self):
        """origin_of(): what ra-email records as where a peer reply goes back, from root's record only."""
        with self.assertRaisesRegex(Refused, "has no origin"):
            turn.begin("followup", self.child.pid, os.geteuid(), *self.bridge, self.turns, origin="42/0a1b2c3d/main/claude")
        with self.assertRaisesRegex(Refused, "CHAT/CONV/ACCOUNT/AGENT"):
            turn.begin("peer_mail", self.child.pid, os.geteuid(), *self.bridge, self.turns, origin="42/../main/claude")
        self.assertIsNone(turn.origin_of(self.child.pid, self.turns))
        turn.begin("peer_mail", self.child.pid, os.geteuid(), *self.bridge, self.turns,
                   origin="-100123/0a1b2c3d/alt/codex")
        self.assertEqual(turn.kind_of(self.child.pid, self.turns), "peer_mail")
        self.assertEqual(turn.origin_of(self.child.pid, self.turns),
                         {"chat": "-100123", "conv": "0a1b2c3d", "account": "alt", "agent": "codex"})
        self.assertIsNone(turn.origin_of(os.getpid(), self.turns), "not under that turn")

    def test_prunes_turns_that_are_over(self):
        old = sleeper(self)
        turn.begin("followup", old.pid, os.geteuid(), *self.bridge, self.turns)
        old.kill()
        old.wait()
        turn.begin("jobfail", self.child.pid, os.geteuid(), *self.bridge, self.turns)
        self.assertEqual([n.split("-")[0] for n in os.listdir(self.turns)], [str(self.child.pid)])

    def test_refusals(self):
        for args, why in ((("nope", self.child.pid, os.geteuid()), "unknown turn kind"),
                          (("jobfail", "x", os.geteuid()), "not a process id"),
                          (("jobfail", 1, os.geteuid()), "no such process"),
                          (("jobfail", self.child.pid, os.geteuid() + 1), "isn't the caller's")):
            with self.subTest(why=why), self.assertRaises(Refused) as cm:
                turn.begin(*args, *self.bridge, turns_dir=self.turns)
            self.assertIn(why, str(cm.exception))
        fp = FakeProc({100: (50, 10, None)})
        self.addCleanup(shutil.rmtree, fp.root)
        with self.assertRaises(Refused) as cm:
            turn.begin("jobfail", 100, os.geteuid(), *self.bridge, self.turns, str(fp.root))
        self.assertIn("isn't a child of the caller", str(cm.exception))
        self.assertFalse(os.path.exists(self.turns))

    def test_only_the_chat_bridge_records(self):
        """A turn can't record itself, a sibling or a detached process and so make the whole service read-only."""
        for bridge, caller, why in ((0, os.getpid(), "the bridge isn't running"),
                                    (os.getpid() + 1, os.getpid(), "the caller isn't the bridge"),
                                    (os.getpid(), os.getpid() + 1, "sudo was run by a turn's process")):
            with self.subTest(why=why), self.assertRaises(Refused) as cm:
                turn.begin("jobfail", self.child.pid, os.geteuid(), bridge, caller, self.turns)
            self.assertIn("only the chat bridge records turns", str(cm.exception))
        # `setsid nohup sleep infinity & sudo ra-turn begin jobfail $!` from a turn: the sleeper's parent is the
        # turn's shell, not the bridge.
        fp = FakeProc({50: (1, 5, None), 100: (50, 10, None), 110: (100, 11, None), 120: (110, 12, None)})
        self.addCleanup(shutil.rmtree, fp.root)
        with mock.patch.object(turn.os, "getpid", lambda: 120), self.assertRaises(Refused) as cm:
            turn.begin("jobfail", 120, os.geteuid(), 50, 110, self.turns, str(fp.root))
        self.assertIn("only the chat bridge", str(cm.exception))
        self.assertFalse(os.path.exists(self.turns))

    def test_sudo_caller_skips_roots_sudo_processes(self):
        fp = FakeProc({50: (1, 5, None), 60: (50, 6, None), 61: (60, 7, None), 70: (61, 8, None)},
                      comm={60: "sudo", 61: "sudo"})
        self.addCleanup(shutil.rmtree, fp.root)
        self.assertEqual(turn.sudo_caller(70, str(fp.root)), 50)
        with mock.patch.object(turn, "ROOT_UID", os.geteuid() + 1):  # an agent process merely named "sudo"
            self.assertEqual(turn.sudo_caller(70, str(fp.root)), 61)

    def test_bridge_main_pid(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "1234\n", ""))
        self.assertEqual(turn.bridge_main_pid(run), 1234)
        self.assertEqual(run.call_args[0][0], ["systemctl", "show", "-p", "MainPID", "--value",
                                               "remote-agent-chat.service"])
        self.assertEqual(turn.bridge_main_pid(mock.Mock(side_effect=OSError())), 0)

    def test_the_ra_turn_tool(self):
        rt = support.load_tool("ra-turn")
        env = dict(os.environ, SUDO_UID=str(os.geteuid()), SUDO_GID=str(os.getegid()))
        # PID 1 can share the test runner's service cgroup in a sandbox.
        with mock.patch.object(turn, "TURNS_DIR", self.turns), mock.patch.object(rt.files, "is_root", lambda: True), \
                mock.patch.object(turn, "bridge_main_pid", os.getpid), \
                mock.patch.object(turn, "proc_cgroup", return_value=None), \
                mock.patch.object(turn, "sudo_caller", lambda pid=None, proc=None: os.getpid()), \
                mock.patch.dict(os.environ, env), mock.patch("sys.stdout", io.StringIO()) as out, \
                mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(rt.main(["begin", "jobfail", str(self.child.pid)]), 0)
            self.assertEqual(rt.main(["status", str(self.child.pid)]), 0)
            self.assertEqual(rt.main(["status", "1"]), 0)
            self.assertEqual(rt.main(["end", str(self.child.pid)]), 2)  # no way to end a live record
        self.assertEqual(out.getvalue().splitlines(),
                         [f"recorded: jobfail turn, process {self.child.pid}", "jobfail", "none"])
        with mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(rt.main(["begin", "jobfail", str(self.child.pid)]), 1)  # not root
        self.assertIn("needs root", err.getvalue())


class Called(Exception):
    pass


def called(*a, **k):
    raise Called()


class RootToolsRefuseTest(unittest.TestCase):
    """Each root tool, as root, with RA_TASK_KIND stripped: during a jobfail turn side effects are refused before
    anything runs; read-only commands get through (to the stubbed command, which raises Called)."""

    def run_tool(self, name, argv, stubs):
        tool = support.load_tool(name)
        patches = [mock.patch.object(tool, "is_root", lambda: True)]
        patches += [mock.patch.object(tool, k, v) for k, v in stubs.items()]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), mock.patch("sys.stdout", io.StringIO()):
            try:
                tool.run(argv, stdin=io.BytesIO(b""))
            except Called:
                return "ran"
            except Refused as e:
                return str(e)
        return "ran"

    CASES = {
        "ra-email": ({"send": called, "cmd_list_pending": called, "cmd_approval": called},
                     [["--to", "x@example.com", "--subject", "s", "--body", "b"]],
                     [["--list-pending"], ["--approval"]]),
        "ra-drive": ({"dispatch": called, "log_event": lambda *a, **k: None, "outcome": lambda *a, **k: None},
                     [["put", "/tmp/f"], ["share", "f", "--to", "x@example.com"], ["link", "f"], ["mkdir", "a"],
                      ["trash", "f"], ["--discard", "abc"]],
                     [["ls"], ["get", "f"], ["--approval"]]),
        "ra-calendar": ({"dispatch": called, "log_event": lambda *a, **k: None, "outcome": lambda *a, **k: None},
                        [["delete", "ev1"], ["move", "ev1", "--start", "tomorrow 9:00"]],
                        [["agenda"], ["--approval"]]),
        "ra-repo": ({"cmd_request": called, "cmd_discard": called, "cmd_list_pending": called},
                    [["request", "newrepo"], ["--discard", "abc"]],
                    [["--list-pending"]]),
        "ra-app": ({"load_manifest": lambda name: {"app": name, "verbs": {"report": {"kind": "read"}}},
                    "dispatch": called, "log_event": lambda *a, **k: None, "outcome": lambda *a, **k: None},
                   [["someapp", "update"], ["someapp", "report"], ["someapp", "put-file", "x"], ["--discard", "a"]],
                   [["--list"], ["someapp"], ["someapp", "status"], ["--approval"]]),
    }

    def test_side_effects_refused_in_a_jobfail_turn_without_the_variable(self):
        with live_turn("jobfail"):
            for name, (stubs, refused, allowed) in self.CASES.items():
                for argv in refused:
                    with self.subTest(tool=name, argv=argv):
                        self.assertIn("investigates a failed dev job and is read-only",
                                      self.run_tool(name, argv, stubs))
                for argv in allowed:
                    with self.subTest(tool=name, argv=argv):
                        self.assertEqual(self.run_tool(name, argv, stubs), "ran")

    def test_nothing_refused_outside_one(self):
        for kind in (None, "followup"):
            with (live_turn(kind) if kind else mock.patch.object(turn, "KINDS", turn.KINDS)):
                for name, (stubs, refused, _) in self.CASES.items():
                    for argv in refused:
                        with self.subTest(kind=kind, tool=name, argv=argv):
                            self.assertEqual(self.run_tool(name, argv, stubs), "ran")

    def test_the_refusal_is_traced_as_such(self):
        from ra_common import trace
        self.assertEqual(trace.trace_reason(Refused(turn.WHY["jobfail"] + ": x is not allowed here")),
                         "read_only_turn")


class AgentCliTest(unittest.TestCase):
    """agent-dev and agent-tasks read root's record, not RA_TASK_KIND."""

    def test_agent_dev_refuses_start_and_cancel(self):
        agent_dev = support.load_tool("agent-dev")
        for argv in (["start", "--repo", "r", "--task", "Again."], ["cancel", "abc123"]):
            with self.subTest(argv=argv), live_turn("jobfail"), \
                    mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                    mock.patch.object(sys, "argv", ["agent-dev", *argv]), \
                    mock.patch.object(agent_dev, "cmd_start", called), \
                    mock.patch.object(agent_dev.dj, "request_cancel", called), self.assertRaises(SystemExit) as cm:
                agent_dev.main()
            self.assertIn("investigates a failed job", str(cm.exception.code))

    def run_tasks(self, argv, kind):
        agent_tasks = support.load_tool("agent-tasks")
        calls = []

        class Lam:
            def invoke(self, FunctionName, Payload):
                calls.append(json.loads(Payload)["task_request"])
                return {"Payload": io.BytesIO(b'{"ok": true}')}

        cfg = {"telegram_user_ids": ["42"], "function_name": "bot"}
        with live_turn(kind), mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                mock.patch.object(agent_tasks.host_config, "chat_config", lambda **k: cfg), \
                mock.patch.object(agent_tasks.host_config, "env_file_defaults", lambda: None), \
                mock.patch.object(agent_tasks.host_config, "aws_client", lambda name, **kw: Lam()), \
                mock.patch.object(sys, "argv", ["agent-tasks", *argv]), mock.patch("sys.stdout", io.StringIO()) as out:
            code = agent_tasks.main()
        return code, calls, out.getvalue()

    def test_agent_tasks_in_a_jobfail_turn(self):
        followup = ["followup", "--in", "2d", "--reason", "r", "--prompt", "p"]
        for argv in (followup, ["cancel", "t1a2b"]):
            code, calls, out = self.run_tasks(argv, "jobfail")
            self.assertEqual((code, calls), (1, []), argv)
            self.assertIn("investigates a failed dev job", out)
        code, calls, _ = self.run_tasks(["list"], "jobfail")
        self.assertEqual((code, [c["action"] for c in calls]), (0, ["list"]))

    def test_agent_tasks_no_follow_up_chains_from_the_record(self):
        code, calls, out = self.run_tasks(["followup", "--in", "2d", "--reason", "r", "--prompt", "p"], "followup")
        self.assertEqual((code, calls), (1, []))
        self.assertIn("no chains", out)


class SandboxedRefusalTest(unittest.TestCase):
    """Explain sandboxed record and signing failures without changing the refusal."""

    def unknown(self, tool, sandboxed):
        return mock.patch.multiple(tool.turn_record, current=lambda pid=None, quiet=False: "unknown",
                                   sandboxed=lambda: sandboxed)

    def test_agent_tasks(self):
        agent_tasks = support.load_tool("agent-tasks")
        for sandboxed, want, reason in ((True, "inside the agent sandbox", "sandboxed"),
                                        (False, "investigates a failed dev job", "read_only")):
            traced = []
            with self.subTest(sandboxed=sandboxed), self.unknown(agent_tasks, sandboxed), \
                    mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                    mock.patch.object(agent_tasks, "trace", lambda *a, **k: traced.append(k.get("refused"))), \
                    mock.patch.object(sys, "argv", ["agent-tasks", "followup", "--in", "2d", "--reason", "r",
                                                    "--prompt", "p"]), \
                    mock.patch("sys.stdout", io.StringIO()) as out:
                self.assertEqual(agent_tasks.main(), 1)
                self.assertIn(want, out.getvalue())
                self.assertEqual(traced, [reason])

    def test_sandbox_detection_without_a_user_namespace(self):
        for no_new_privs, sudo_owner, expected in ((1, 0, True), (0, 65534, True), (0, 0, False)):
            with self.subTest(no_new_privs=no_new_privs, sudo_owner=sudo_owner), \
                    mock.patch.object(turn, "in_user_namespace", return_value=False), \
                    mock.patch.object(turn_record, "open", mock.mock_open(read_data=f"NoNewPrivs:\t{no_new_privs}\n"),
                                      create=True), \
                    mock.patch.object(turn_record.os, "stat", return_value=types.SimpleNamespace(st_uid=sudo_owner)):
                self.assertEqual(turn_record.sandboxed(), expected)

    def test_agent_tasks_signing_error_keeps_sudo_output(self):
        agent_tasks = support.load_tool("agent-tasks")
        sudo_error = "sudo: /etc/sudo.conf is owned by uid 65534\nsudo: The no new privileges flag is set"
        cfg = {"telegram_user_ids": ["42"], "function_name": "bot"}
        argv = ["agent-tasks", "create", "--at", "2026-12-31 09:00", "--summary", "Tomorrow", "--prompt", "p"]
        for sandboxed in (True, False):
            with self.subTest(sandboxed=sandboxed), \
                    mock.patch.multiple(turn_record, current=lambda: None, sandboxed=lambda: sandboxed), \
                    mock.patch.object(turn_record, "sign", return_value=(None, sudo_error, False)), \
                    mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                    mock.patch.object(agent_tasks.host_config, "env_file_defaults"), \
                    mock.patch.object(agent_tasks.host_config, "chat_config", return_value=cfg), \
                    mock.patch.object(agent_tasks.host_config, "aws_client") as client, \
                    mock.patch.object(agent_tasks, "trace") as trace, \
                    mock.patch.object(sys, "argv", argv), mock.patch("sys.stdout", io.StringIO()) as out:
                self.assertEqual(agent_tasks.main(), 1)
                error = json.loads(out.getvalue())["error"]
                self.assertTrue(error.endswith(f"Not signed by root: {sudo_error}"))
                if sandboxed:
                    for hint in ("inside the agent sandbox", "one-plain-command rule", "without quote concatenation",
                                 "--prompt-file"):
                        self.assertIn(hint, error)
                else:
                    self.assertEqual(error, f"Not signed by root: {sudo_error}")
                client.assert_not_called()
                self.assertEqual(trace.call_args.kwargs["refused"], "sandboxed" if sandboxed else "sign_failed")

    def test_agent_dev(self):
        agent_dev = support.load_tool("agent-dev")
        for sandboxed, want in ((True, "inside a sandbox"), (False, "investigates a failed job")):
            with self.subTest(sandboxed=sandboxed), self.unknown(agent_dev, sandboxed), \
                    mock.patch.dict(os.environ, ENV_WITHOUT_KIND, clear=True), \
                    mock.patch.object(sys, "argv", ["agent-dev", "cancel", "abc123"]), \
                    mock.patch.object(agent_dev.dj, "request_cancel", called), self.assertRaises(SystemExit) as cm:
                agent_dev.main()
            self.assertIn(want, str(cm.exception.code))


class BridgeRecordsTest(unittest.TestCase):
    """accounts.start_chat has root record the turn before the bridge writes the prompt."""

    def popen_cat(self):
        p = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, start_new_session=True)
        self.addCleanup(lambda: p.communicate() if p.poll() is None else None)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p

    def test_runs_sudo_ra_turn_begin(self):
        seen = []

        def run(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, "recorded", "")
        self.assertIsNone(turn_record.record("jobfail", 123, run))
        self.assertEqual(seen, [["sudo", "-n", "/usr/local/bin/ra-turn", "begin", "jobfail", "123"]])

    def test_owner_text_passes_only_the_setting_request_and_trace(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "recorded", ""))
        grant = "chats_recent_count/6/100/3"
        self.assertIsNone(turn_record.record(turn.OWNER_TEXT, 123, run, grant, "t_12345678"))
        self.assertEqual(run.call_args.args[0][-4:], ["begin", "owner_text", "123", grant])
        self.assertEqual(run.call_args.kwargs["env"]["RA_TRACE_ID"], "t_12345678")

    def test_a_peer_mail_turn_passes_its_conversation(self):
        seen = []

        def run(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, "recorded", "")
        env = {"RA_CHAT_ID": "42", "RA_CONV_ID": "0a1b2c3d", "RA_ACCOUNT": "main", "RA_AGENT": "claude"}
        p = types.SimpleNamespace(pid=123)
        self.assertIsNone(turn_record.started(p, "peer_mail", run=run, env=env))
        self.assertIsNone(turn_record.started(p, "peer_mail", run=run, env=dict(env, RA_CONV_ID=None)))
        self.assertIsNone(turn_record.started(p, "followup", run=run, env=env))
        base = ["sudo", "-n", "/usr/local/bin/ra-turn", "begin"]
        self.assertEqual(seen, [base + ["peer_mail", "123", "42/0a1b2c3d/main/claude"],
                                base + ["peer_mail", "123"], base + ["followup", "123"]])

    def test_a_jobfail_turn_that_cannot_be_recorded_does_not_run(self):
        p = self.popen_cat()
        fail = mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "ra-turn: refused: nope\n"))
        problem = turn_record.started(p, "jobfail", 1, run=fail)
        self.assertIn("couldn't record this read-only turn (ra-turn: refused: nope)", problem)
        self.assertIsNotNone(p.poll())  # stopped before it got a prompt

    def test_a_followup_that_cannot_be_recorded_does_not_run_either(self):
        p = self.popen_cat()
        fail = mock.Mock(side_effect=OSError("no sudo"))
        self.assertIn("couldn't record this followup turn", turn_record.started(p, "followup", 1, run=fail))
        self.assertIsNotNone(p.poll())  # no chains: it must not run unrecorded
        q = self.popen_cat()
        self.assertIsNone(turn_record.started(q, None, 1, run=called))  # an owner's chat turn isn't recorded
        self.assertIsNone(q.poll())

    def test_start_chat_records_before_the_prompt(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "lib").mkdir()
        (tmp / "lib/common.sh").write_text("")
        support.write_provider(tmp, "fake", 'provider_chat() { x=$(cat); printf %s "$x" >"$OUT/stdin"; echo \'{"text": "ok"}\'; }\n')
        support.TURN_RECORDS.clear()
        before = []
        real = turn_record.started

        def started(p, kind, *a, **k):
            before.append((tmp / "stdin").exists())
            return real(p, kind, *a, **k)
        with mock.patch.object(turn_record, "started", started):
            p = accounts.start_chat("fake", "main", None, {"RA_TASK_KIND": "jobfail", "OUT": str(tmp)}, tmp)
            p.communicate("hi")
        self.assertEqual(support.TURN_RECORDS, [("jobfail", p.pid)])
        self.assertEqual(before, [False])
        with mock.patch.object(turn_record, "record", lambda kind, pid, run=None, origin=None: "sudo: a password is required"):
            with self.assertRaises(OSError) as cm:
                accounts.start_chat("fake", "main", None, {"RA_TASK_KIND": "jobfail", "OUT": str(tmp)}, tmp)
        self.assertIn("couldn't record this read-only turn", str(cm.exception))


class RootCallsTest(unittest.TestCase):
    """sign/check/verify hand root the trace id (RA_TRACE_ID through sudo) and read its answers."""

    def test_trace_id_goes_to_root(self):
        seen = []

        def run(argv, **kw):
            seen.append((argv[3:], kw["env"].get("RA_TRACE_ID"), json.loads(kw["input"])))
            return subprocess.CompletedProcess(argv, 0, '{"v": 1}', "")
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": "t_0123456789abcdef"}):
            self.assertEqual(turn_record.sign("job", {"id": "abc123"}, run, trace_id="t_00000000aaaaaaaa")[0],
                             {"v": 1})
            self.assertEqual(turn_record.check_job({"id": "abc123"}, run, trace_id="t_00000000bbbbbbbb")[0], True)
            self.assertTrue(turn_record.check_job({"id": "abc123"}, run, inspect_only=True)[0])
            self.assertEqual(turn_record.verify_job({"id": "abc123"}, run)[0], {"v": 1})
        self.assertEqual(seen, [(["sign", "job"], "t_00000000aaaaaaaa", {"id": "abc123"}),
                                (["check", "job"], "t_00000000bbbbbbbb", {"id": "abc123"}),
                                (["inspect", "job"], "t_0123456789abcdef", {"id": "abc123"}),
                                (["verify", "job"], "t_0123456789abcdef", {"id": "abc123"})])

    def test_a_refused_verify(self):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 3, "", "ra-turn: refused: the job record "
                                                                 "changed after it was queued (task), so it isn't "
                                                                 "retried\n"))
        self.assertEqual(turn_record.verify_job({"id": "abc123"}, run),
                         (None, "the job record changed after it was queued (task), so it isn't retried", True))


class DetachedTest(unittest.TestCase):
    """turn.detached() and the bridge's kill_strays(): processes left in the chat service, no longer under the bridge."""

    CHAT = "/system.slice/remote-agent-chat.service"

    def setUp(self):
        # 50 the bridge, 60 its own call, 100 a turn and 101 its child, 500 a concurrent turn, 200 and 201 detached
        # (setsid nohup ... &: parent gone, now under pid 1), 300 another service, 400 root's sudo'd tool, detached
        self.fp = FakeProc({50: (1, 5, self.CHAT), 60: (50, 6, self.CHAT), 100: (50, 10, self.CHAT),
                            101: (100, 11, self.CHAT), 500: (50, 50, self.CHAT), 200: (1, 20, self.CHAT),
                            201: (200, 21, self.CHAT), 300: (1, 30, "/system.slice/remote-agent.service"),
                            400: (1, 40, self.CHAT)})
        self.addCleanup(shutil.rmtree, self.fp.root)
        self.proc = str(self.fp.root)
        cg = self.fp.root / "cgroupfs" / self.CHAT.lstrip("/")
        cg.mkdir(parents=True)
        (cg / "cgroup.procs").write_text("50\n60\n100\n101\n500\n200\n201\n400\n")
        self.cgfs = str(self.fp.root / "cgroupfs")
        uid = os.getuid()
        real_uid = turn.proc_uid
        p = mock.patch.object(turn, "proc_uid", lambda pid, proc=None: 0 if int(pid) == 400 else real_uid(pid, proc))
        p.start()
        self.addCleanup(p.stop)
        self.uid = uid

    def test_detached(self):
        got = {pid: turn.detached(pid, 50, self.proc) for pid in (50, 60, 100, 101, 500, 200, 201, 300)}
        self.assertEqual(got, {50: False, 60: False, 100: False, 101: False, 500: False, 200: True, 201: True,
                               300: False})
        self.assertTrue(turn.detached(101, 0, self.proc), "no known bridge: fail closed")

    def test_strays_only_from_the_bridge_and_only_the_agents(self):
        find = dict(proc=self.proc, cgroup_fs=self.cgfs, uid=self.uid)
        self.assertEqual(turn_record.strays(50, bridge_pid=50, **find), [200, 201])
        self.assertEqual(turn_record.strays(100, bridge_pid=50, **find), [], "only the bridge's main process kills")
        self.assertEqual(turn_record.strays(300, bridge_pid=300, **find), [], "only in the chat service")
        self.assertEqual(turn_record.strays(), [], "tests don't run as the bridge")

    def test_kill_strays_kills_and_traces_a_count(self):
        rounds = [[200, 201], [202], []]
        killed = []
        n = turn_record.kill_strays("t_00000000cccccccc", find=lambda: rounds.pop(0),
                                    kill=lambda pid, sig: killed.append((pid, sig)))
        self.assertEqual(n, 3)
        self.assertEqual(killed, [(200, 9), (201, 9), (202, 9)])
        ev = support.agent_actions("bridge.kill_strays")[-1]
        self.assertEqual((ev["trace_id"], ev["outcome"], ev["meta"]), ("t_00000000cccccccc", "ok", {"count": 3}))
        before = len(support.agent_actions("bridge.kill_strays"))
        self.assertEqual(turn_record.kill_strays(find=lambda: []), 0)
        self.assertEqual(len(support.agent_actions("bridge.kill_strays")), before, "nothing killed: no event")

    def test_the_bridge_kills_strays_after_every_turn(self):
        support.stub_boto3()
        from chat import turn_core as tb
        calls = []
        with mock.patch.object(tb, "_run_agent", lambda *a, **k: ((None, "x", None), "error", "start_failed", "")), \
                mock.patch.object(tb.turn_record, "kill_strays", lambda trace_id=None: calls.append(trace_id)):
            trace = {}
            tb.run_agent("claude", None, "hi", "42", "42", trace=trace)
        self.assertEqual(calls, [trace["trace_id"]])


class BridgeTurnsTest(unittest.TestCase):
    """bridge_turns/other_turns: the chat bridge's running turns from /proc (agentctl idle-check, ra-sleep)."""

    def spawn(self, **kw):
        p = subprocess.Popen(["sleep", "60"], **kw)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def test_owner_text_needs_one_record_and_a_live_bridge_session(self):
        child = self.spawn(start_new_session=True)
        helper = self.spawn()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        with (mock.patch.object(turn, "bridge_main_pid", return_value=os.getpid()) as main,
              mock.patch.object(turn, "TURNS_DIR", os.path.join(directory, "turns")),
              mock.patch.object(turn, "ROOT_UID", os.geteuid())):
            def order(pid, key="chats_title_chars", value=20):
                return turn.owner_text_order(key, value, pid)

            for proc in (child, helper):
                turn.begin(turn.OWNER_TEXT, proc.pid, os.geteuid(), os.getpid(), caller=os.getpid(),
                           origin="chats_title_chars/20/100/3")
            self.assertEqual(order(child.pid), [100, 3])
            self.assertIsNone(order(child.pid, value=19))
            self.assertIsNone(order(child.pid, key="chats_recent_count"))
            self.assertIsNone(turn.kind_of(child.pid, quiet=True))
            self.assertIsNone(order(helper.pid))
            with live_turn("mail"):
                self.assertIsNone(order(child.pid), "ambiguous ancestry")
            main.return_value = 0
            self.assertIsNone(order(child.pid))

    def test_counts_children_that_lead_their_own_session(self):
        turn_a, turn_b = self.spawn(start_new_session=True), self.spawn(start_new_session=True)
        helper = self.spawn()  # like a sudo relay or provider_status check: same session as the bridge
        pids = [pid for pid, _ in turn.bridge_turns(os.getpid())]
        self.assertIn(turn_a.pid, pids)
        self.assertIn(turn_b.pid, pids)
        self.assertNotIn(helper.pid, pids)
        self.assertEqual(turn.other_turns(os.getpid(), pid=turn_a.pid), len(pids) - 1, "the caller's own turn")
        self.assertEqual(turn.other_turns(os.getpid(), pid=helper.pid), len(pids), "not inside any turn")

    def test_no_bridge_no_turns(self):
        for main in (0, 1, "", "nope", None):
            self.assertEqual(turn.bridge_turns(main), [], main)

    def test_idle_check_and_ra_sleep_count_them(self):
        agentctl = (support.ROOT / "host/bin/agentctl").read_text()
        idle = agentctl[agentctl.index("cmd_idle_check() {"):]
        idle = idle[:idle.index("\n}\n")]
        self.assertIn('if [ "$(bridge_turns)" -gt 0 ]; then last=$now; busy=1; fi', idle)
        self.assertIn("turn.bridge_turns(", agentctl)
        sleep = (support.ROOT / "host/bin/ra-sleep").read_text()
        self.assertIn("turn.other_turns(", sleep)
        self.assertIn('turns=$(other_chat_turns) && [ "$turns" -gt 0 ]', sleep)


if __name__ == "__main__":
    unittest.main()
