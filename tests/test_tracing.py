"""Offline tests for agent tracing (lib/tracing/tracing.py, docs/ARCHITECTURE.md "Tracing").

- trace ids reach provider_chat as RA_TRACE_ID (chat bridge, dev jobs) and each call writes one turn event
- turn events from a sample `claude -p --output-format json` result and a sample `codex exec --json` stream
  (the real provider.sh jq mappings)
- action events of the root tools (ra-email send/propose/refuse, ra-drive put, tg-send) carry metadata only,
  a failing trace write never changes the exit code, and every root tool uses the one writer in
  host/rootlib/ra_common/trace.py
- the sudoers file agentctl writes keeps RA_TRACE_ID for the ra-* tools and still passes visudo
- 90-day retention
"""

import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import support
from support import ROOT

support.stub_boto3()
from devjobs import dev_jobs  # noqa: E402
from chat import turn_core as tb  # noqa: E402
import test_ra_app as tra  # noqa: E402
import test_ra_drive as trd  # noqa: E402  (module, not names: its tests aren't collected twice)
import test_ra_email as tre  # noqa: E402
import test_ra_mail as trm  # noqa: E402
import test_repo_create as trc  # noqa: E402
from tracing import tracing  # noqa: E402
from ra_common import trace as rt  # noqa: E402  (host/rootlib, put on sys.path by support)

HAVE_SHELL = bool(shutil.which("bash") and shutil.which("jq"))
TID = "t_0123456789abcdef"


def events(kind):
    out = []
    for p in sorted((pathlib.Path(support.TRACES) / kind).glob("*.jsonl")):
        out += [json.loads(line) for line in p.read_text().splitlines() if line.strip()]
    return out


def clear_traces():
    for kind in ("turns", "actions"):
        shutil.rmtree(pathlib.Path(support.TRACES) / kind, ignore_errors=True)


def provider_line(provider, snippet, stdin):
    script = f". '{ROOT}/host/lib/common.sh'; . '{ROOT}/host/providers/{provider}/provider.sh'; {snippet}"
    p = subprocess.run(["bash", "-c", "set -euo pipefail; " + script], input=stdin, capture_output=True, text=True,
                       timeout=30)
    if p.returncode:
        raise AssertionError(p.stderr)
    return p.stdout


CLAUDE_RESULT = {
    "type": "result", "subtype": "success", "is_error": False, "duration_ms": 5123, "duration_api_ms": 4000,
    "num_turns": 3, "result": "Done: the secret plan is ready", "session_id": "sess-1", "total_cost_usd": 0.0421,
    "usage": {"input_tokens": 12, "cache_creation_input_tokens": 2048, "cache_read_input_tokens": 30000,
              "output_tokens": 456},
    "modelUsage": {"claude-haiku-5-5": {"costUSD": 0.0011}, "claude-opus-5-5": {"costUSD": 0.041}},
}
CODEX_STREAM = "".join(json.dumps(e) + "\n" for e in (
    {"type": "thread.started", "thread_id": "th-9"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "hello"}},
    {"type": "turn.completed", "usage": {"input_tokens": 1500, "cached_input_tokens": 1000, "output_tokens": 80}},
))


class TraceIdTest(unittest.TestCase):
    def test_format_and_validation(self):
        t = tracing.new_trace_id()
        self.assertRegex(t, r"^t_[0-9a-f]{16}$")
        self.assertNotEqual(t, tracing.new_trace_id())
        for bad in (None, "", "x", "t_XYZ", "t_" + "a" * 40, 't_abc"}', 5):
            self.assertIsNone(tracing.valid_trace_id(bad), bad)
        self.assertEqual(tracing.current_trace_id({"RA_TRACE_ID": TID}), TID)
        self.assertIsNone(tracing.current_trace_id({}))

    def test_timestamp_has_an_offset_and_files_use_the_pt_date(self):
        clear_traces()
        t = datetime.datetime(2026, 11, 28, 23, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=-8)))
        self.assertTrue(tracing.append("turns", {"v": 1}, t))
        self.assertTrue((pathlib.Path(support.TRACES) / "turns/2026-11-28.jsonl").is_file())
        self.assertRegex(tracing.stamp(), r"T\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d$")

    def test_write_failure_only_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = pathlib.Path(tmp) / "file"
            blocker.write_text("")
            with mock.patch.dict(os.environ, {"RA_TRACES": str(blocker)}), \
                    mock.patch("sys.stderr", new_callable=__import__("io").StringIO) as err:
                self.assertFalse(tracing.write_turn(TID, "telegram", "claude", "ok"))
            self.assertIn("tracing: warning", err.getvalue())


@unittest.skipUnless(HAVE_SHELL, "needs bash and jq (the host has both)")
class TurnEventTest(unittest.TestCase):
    def test_from_a_claude_result(self):
        line = provider_line("claude", "claude_chat_json", json.dumps(CLAUDE_RESULT))
        e = tracing.turn_event(TID, "telegram", "claude", "ok", tracing.metrics_from_reply(line),
                               session_id="sess-1", account="main", message_chars=42, attachments=1)
        self.assertEqual(e["v"], 1)
        self.assertEqual((e["type"], e["trace_id"], e["entry"], e["provider"]), ("turn", TID, "telegram", "claude"))
        self.assertEqual(e["model"], "claude-opus-5-5")
        self.assertEqual((e["duration_ms"], e["num_turns"], e["total_cost_usd"]), (5123, 3, 0.0421))
        self.assertEqual(e["usage"], {"input_tokens": 12, "output_tokens": 456, "cache_read_input_tokens": 30000,
                                      "cache_creation_input_tokens": 2048})
        self.assertEqual((e["session_id"], e["outcome"], e["fallback"], e["message_chars"], e["attachments"]),
                         ("sess-1", "ok", False, 42, 1))
        self.assertNotIn("secret plan", json.dumps(e))  # the reply text never goes in

    def test_from_a_codex_stream(self):
        line = provider_line("codex", "codex_parse '' 0 '' gpt-5.5", CODEX_STREAM)
        e = tracing.turn_event(TID, "scheduled", "codex", "ok", tracing.metrics_from_reply(line), fallback=True,
                               task_id="abc123", session_id=json.loads(line)["session_id"])
        self.assertEqual(e["usage"], {"input_tokens": 1500, "output_tokens": 80, "cache_read_input_tokens": 1000,
                                      "cache_creation_input_tokens": None})
        self.assertEqual((e["model"], e["session_id"], e["fallback"], e["task_id"]), ("gpt-5.5", "th-9", True,
                                                                                       "abc123"))
        self.assertIsNone(e["duration_ms"])
        # list price of the same tokens (host/gateway/model_prices.json): 500 uncached in, 1000 cached, 80 out
        self.assertEqual((e["total_cost_usd"], e["cost_kind"], e["cost_status"]),
                         (0.0054, "subscription_equivalent", "priced"))
        line = provider_line("codex", "codex_parse '' 0 ''", CODEX_STREAM)  # no codex_model set
        self.assertIsNone(tracing.metrics_from_reply(line)["model"])

    def test_bad_values_become_null(self):
        e = tracing.turn_event("nope", "telegram", "x", "weird", {"usage": {"input_tokens": "9"}, "num_turns": -1})
        self.assertEqual((e["trace_id"], e["outcome"], e["usage"]["input_tokens"], e["num_turns"]),
                         (None, "error", None, None))
        self.assertEqual(tracing.metrics_from_reply("not json"), {})


FAKE_PROVIDER = """
provider_chat() {
  cat >/dev/null
  printf '%s' "$RA_TRACE_ID" >"$OUT/trace_id"
  echo '{"session_id": "s-1", "text": "hi", "error": null, "metrics": {"model": "m1", "num_turns": 2,
    "usage": {"input_tokens": 5, "output_tokens": 6}}}' | tr -d '\\n'
  echo
}
"""


class PropagationTest(unittest.TestCase):
    def setUp(self):
        clear_traces()
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "lib").mkdir()
        (self.tmp / "lib/common.sh").write_text("")
        support.write_provider(self.tmp, "fake", FAKE_PROVIDER)
        self.addCleanup(setattr, tb, "RA_ROOT", tb.RA_ROOT)
        tb.RA_ROOT = self.tmp
        os.environ["OUT"] = str(self.tmp)
        self.addCleanup(os.environ.pop, "OUT", None)
        guard = mock.patch.object(dev_jobs, "CLI_GUARD_DIR", self.tmp / "guard")  # dev-job turns write it
        guard.start()
        self.addCleanup(guard.stop)

    def test_bridge_sets_ra_trace_id_and_writes_the_turn(self):
        trace = {"trace_id": TID, "entry": "telegram", "attachments": 1}
        self.assertEqual(tb.run_agent("fake", None, "hello there", trace=trace), ("s-1", "hi", None))
        self.assertEqual((self.tmp / "trace_id").read_text(), TID)
        (e,) = events("turns")
        self.assertEqual((e["trace_id"], e["entry"], e["provider"], e["outcome"], e["session_id"]),
                         (TID, "telegram", "fake", "ok", "s-1"))
        self.assertEqual((e["model"], e["num_turns"], e["usage"]["output_tokens"]), ("m1", 2, 6))
        self.assertEqual((e["message_chars"], e["attachments"], e["account"]), (len("hello there"), 1, "main"))
        self.assertIsInstance(e["wall_ms"], int)
        self.assertIs(e["resumed"], False)

    def test_queue_wait_and_concurrency_from_the_workers_turn(self):
        """A worker's turn (Bridge.next_message) carries its queue wait; unattended turns don't pass the turn,
        so run_agent finds it on the thread. The waits go with the first call only (a fallback didn't wait)."""
        turn = tb.Turn("1", "task")
        turn.queue = {"queue_ms": 1500, "slot_wait_ms": 1200, "concurrency": 2}
        tb.set_current_turn(turn)
        self.addCleanup(tb.set_current_turn, None)
        tb.run_agent("fake", None, "x")
        tb.run_agent("fake", None, "x again")
        first, second = events("turns")
        self.assertEqual((first["queue_ms"], first["slot_wait_ms"], first["concurrency"]), (1500, 1200, 2))
        self.assertEqual((second["queue_ms"], second["slot_wait_ms"], second["concurrency"]), (None, None, 2))
        tb.set_current_turn(None)
        tb.run_agent("fake", None, "no worker")
        self.assertEqual(events("turns")[2]["concurrency"], None)

    def test_missing_trace_gets_a_fresh_id(self):
        tb.run_agent("fake", None, "x")
        tid = (self.tmp / "trace_id").read_text()
        self.assertRegex(tid, r"^t_[0-9a-f]{16}$")
        self.assertEqual(events("turns")[0]["trace_id"], tid)

    def test_errors_and_limits(self):
        support.write_provider(self.tmp, "fake", "provider_chat() { cat >/dev/null; echo '{\"error\": \"boom\"}'; }")
        tb.run_agent("fake", None, "x")
        support.write_provider(self.tmp, "fake", "provider_chat() { cat >/dev/null; "
                                                 "echo '{\"error\": \"x\", \"limited\": true}'; }")
        tb.run_agent("fake", None, "x", trace={"entry": "scheduled", "task_id": "t1"})
        a, b = events("turns")
        self.assertEqual((a["outcome"], a["reason"]), ("error", "provider_error"))
        self.assertEqual((b["outcome"], b["entry"], b["task_id"]), ("limited", "scheduled", "t1"))

    def test_dev_job_turns_share_the_job_trace_id(self):
        seen = []

        class FakePopen:
            def __init__(self, *a, env=None, **k):
                seen.append(env)
                self.pid, self.returncode = 0, 0

            def communicate(self, input=None, timeout=None):
                return json.dumps({"session_id": "s", "text": "ok", "error": None,
                                   "metrics": {"total_cost_usd": 0.5}}) + "\n", ""

        runner = object.__new__(dev_jobs.Runner)
        runner.job, runner.deadline, runner.check_cancel = ({"id": "abcdef", "agent": "claude", "round": 2},
                                                            float("inf"), lambda: None)
        runner.phase = ("dev", 2)
        runner.init_route(runner.job, dev_jobs.RA_ROOT)
        with mock.patch.object(dev_jobs.subprocess, "Popen", FakePopen):
            runner.agent_turn(None, "task", self.tmp, "rules")
            runner.agent_turn("s", "review it", self.tmp, "rules", readonly=True)
            runner.phase = ("sync", 2)
            runner.agent_turn(None, "sync", self.tmp, "rules")
        tid = runner.job["trace_id"]
        self.assertEqual([env["RA_TRACE_ID"] for env in seen], [tid, tid, tid])
        dev, review, sync = events("turns")
        self.assertEqual((dev["entry"], dev["role"], dev["round"], dev["job_id"], dev["total_cost_usd"]),
                         ("dev_job", "dev", 2, "abcdef", 0.5))
        self.assertEqual((review["role"], review["trace_id"], review["resumed"]), ("review", tid, True))
        self.assertEqual((sync["role"], sync["resumed"]), ("sync", False))


    def test_dev_job_usage_limit_is_limited(self):
        class FakePopen:
            def __init__(self, *a, env=None, **k):
                self.pid, self.returncode = 0, 1

            def communicate(self, input=None, timeout=None):
                return json.dumps({"session_id": "s", "text": "", "error": "You've hit your limit",
                                   "limited": True, "resets": "9pm"}) + "\n", ""

        runner = object.__new__(dev_jobs.Runner)
        runner.job, runner.deadline, runner.check_cancel = ({"id": "abcdef", "agent": "claude"}, float("inf"),
                                                            lambda: None)
        runner.phase = None
        runner.init_route(runner.job, dev_jobs.RA_ROOT)
        with mock.patch.object(dev_jobs.subprocess, "Popen", FakePopen), self.assertRaises(dev_jobs.JobError):
            runner.agent_turn(None, "task", self.tmp, "rules")
        (e,) = events("turns")
        self.assertEqual((e["outcome"], e["reason"], e["session_id"]), ("limited", None, "s"))


class ActionCliTest(unittest.TestCase):
    """`tracing.py action` (shell writers such as the pre-push guard): names only, RA_TRACE_ID from the env."""

    def run_cli(self, d, *args, trace_id="t_00000000000000c1"):
        env = {**os.environ, "RA_TRACES": d, "RA_TRACE_ID": trace_id}
        return subprocess.run(["python3", "-I", str(ROOT / "host/lib/tracing/tracing.py"), "action", *args],
                              env=env, capture_output=True, text=True)

    def events(self, d):
        return [json.loads(x) for f in pathlib.Path(d, "turns").glob("*.jsonl") for x in f.read_text().splitlines()]

    def test_writes_one_agent_action(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.run_cli(d, "git", "git.push_refused", "refused", "--reason", "protected_branch")
            self.assertEqual(p.returncode, 0, p.stderr)
            [e] = self.events(d)
            self.assertEqual((e["trace_id"], e["writer"], e["tool"], e["action"], e["outcome"], e["reason"], e["meta"]),
                             ("t_00000000000000c1", "agent", "git", "git.push_refused", "refused", "protected_branch",
                              {}))

    def test_refuses_free_text(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertNotEqual(self.run_cli(d, "git", "git.push_refused", "maybe").returncode, 0)
            self.assertEqual(self.run_cli(d, "git", "push to main", "refused").returncode, 2)
            self.assertEqual(self.run_cli(d, "git", "git.x", "ok", "--reason", "a b").returncode, 2)
            self.assertEqual(self.events(d), [])


class ActionWriterTest(unittest.TestCase):
    """host/rootlib/ra_common/trace.py: the one action-event writer of the root tools."""

    def setUp(self):
        clear_traces()
        rt.TRACE.clear()
        self.addCleanup(rt.TRACE.clear)

    def test_every_root_tool_uses_it(self):
        self.assertEqual(rt.TRACE_DIR, os.path.join(support.TRACES, "actions"))  # support points it there
        text = (ROOT / "host/rootlib/ra_common/trace.py").read_text()
        self.assertIn('TRACE_DIR = "/srv/agent/traces/actions"', text)
        self.assertNotIn("environ.get(\"RA_TRACES", text)  # root never takes its log location from the environment
        for mod in (tre.ra, trm.rm, trd.rd, trc.rr, tra.ra):
            self.assertIs(mod.trace_write, rt.trace_write)
            self.assertIs(mod.TRACE, rt.TRACE)
        for tool in ("ra-email", "ra-mail", "ra-drive", "ra-calendar", "ra-repo", "ra-app", "ra-github"):
            src = (ROOT / "host/bin" / tool).read_text()
            self.assertNotIn("def trace_write(", src)
            self.assertNotIn("TRACE_REASONS", src)

    def test_event(self):
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": TID}):
            rt.trace("x.do", n=2)
            rt.trace(outcome="pending_approval")
            rt.trace_write("ra-x", 0)
        (e,) = events("actions")
        self.assertEqual((e["v"], e["type"], e["writer"], e["tool"], e["trace_id"]), (1, "action", "root", "ra-x", TID))
        self.assertEqual((e["action"], e["outcome"], e["reason"], e["meta"]), ("x.do", "pending_approval", None, {"n": 2}))

    def test_no_action_no_event_and_bad_trace_id(self):
        rt.trace_write("ra-x", 0)
        self.assertEqual(events("actions"), [])
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": "t_not hex"}):
            rt.trace("x.do")
            rt.trace_write("ra-x", 3, Exception("rate limit: 30 per day already"))
        (e,) = events("actions")
        self.assertEqual((e["trace_id"], e["outcome"], e["reason"]), (None, "refused", "rate_limit"))

    def test_reason_and_meta_helpers(self):
        # paths, quoted values and addresses are blanked first: they can't steer the code
        self.assertEqual(rt.trace_reason(Exception("'/x/rate limit' not found")), "not_found")
        self.assertEqual(rt.trace_reason(ValueError("something else")), "valueerror")
        self.assertEqual(rt.trace_domains(["a@Example.com", "b@example.com", "x", "c@bad domain"]), ["example.com"])
        self.assertEqual((rt.trace_ext("r.PDF"), rt.trace_ext("noext"), rt.trace_ext("a.toolongext")),
                         (".pdf", None, None))


class EmailActionTest(tre.Base):
    def setUp(self):
        super().setUp()
        clear_traces()
        self.setup_files()
        env = mock.patch.dict(os.environ, {"RA_TRACE_ID": TID})
        env.start()
        self.addCleanup(env.stop)

    def last(self):
        lines = (pathlib.Path(support.TRACES) / "actions").glob("*.jsonl")
        return [json.loads(x) for p in lines for x in p.read_text().splitlines()][-1]

    def assert_no_content(self, event, *secrets):
        text = json.dumps(event)
        for s in secrets:
            self.assertNotIn(s.lower(), text.lower())

    def test_send(self):
        code, _, err = self.main("--subject", "Secret Subject", "--body", "the private body",
                                 "--attach", self.file("report.pdf", b"%PDF-1.4"))
        self.assertEqual(code, 0, err)
        e = self.last()
        self.assertEqual((e["v"], e["type"], e["writer"], e["tool"]), (1, "action", "root", "ra-email"))
        self.assertEqual((e["trace_id"], e["action"], e["outcome"], e["reason"]), (TID, "email.send", "ok", None))
        m = e["meta"]
        self.assertEqual((m["recipients"], m["recipient_domains"], m["external"]), (1, ["example.com"], 0))
        self.assertEqual((m["attachments"], m["attachment_bytes"], m["attachment_exts"]), (1, 8, [".pdf"]))
        self.assertEqual((m["body_bytes"], m["sendas"]), (len("the private body"), "bot"))
        self.assert_no_content(e, "Secret Subject", "private body", tre.OWNER, "report")

    def test_propose(self):
        code, out, err = self.main("--to", "someone@hotel.test", "--subject", "Late check-in", "--body", "quiet room")
        self.assertEqual(code, 0, err)
        e = self.last()
        self.assertEqual((e["action"], e["outcome"]), ("email.propose", "pending_approval"))
        self.assertRegex(e["meta"]["draft_id"], r"^[0-9a-f]{12}$")
        self.assertEqual((e["meta"]["recipient_domains"], e["meta"]["external"]), (["hotel.test"], 1))
        self.assert_no_content(e, "Late check-in", "quiet room", "someone@")

    def test_refused_and_missing_trace_id(self):
        os.environ.pop("RA_TRACE_ID")
        code, _, err = self.main("--to", "a@b.test", "--to", "x\nBcc: evil@evil.test", "--subject", "S", "--body", "B")
        self.assertEqual(code, 3, err)
        e = self.last()
        self.assertEqual((e["action"], e["outcome"], e["trace_id"]), ("email.send", "refused", None))
        self.assertEqual(e["reason"], "recipient")
        self.assert_no_content(e, "evil", "a@b.test")

    def test_discard_and_owner_commands(self):
        self.assertEqual(self.main("--discard", "0123456789ab")[0], 3)
        e = self.last()
        self.assertEqual((e["action"], e["outcome"], e["meta"]["draft_id"]), ("email.discard", "refused",
                                                                            "0123456789ab"))
        self.assertEqual(self.main("--list-recipients")[0], 0)
        self.assertEqual(self.last()["action"], "email.list_recipients")

    def test_reason_codes_ignore_paths_quotes_and_addresses(self):
        cases = {
            "the allowlist /srv/agent/secrets/email-allowlist is empty: the owner adds addresses": "not_setup",
            "no owner address: /srv/agent/secrets/email-allowlist is empty; the owner runs `sudo ra-email --setup`":
                "not_setup",
            "--add-recipient is only for the owner, from an SSM shell": "not_owner",
            "attachment 'tap-secret-script.txt': can't read it (No such file)": "attachment",
            "address 'tap@script.example' contains a newline": "recipient",
            "run.sh: .sh files (executables, scripts) aren't sent": "blocked_file",
            "the /sendas tap's times don't add up": "approval",
            "message m3 isn't a verified forward from the owner; it's not shown": "not_verified",
        }
        for msg, want in cases.items():
            self.assertEqual(rt.trace_reason(tre.ra.Refused(msg)), want, msg)

    def test_domains_only_when_they_look_like_hostnames(self):
        self.assertEqual(tre.ra.trace_domains(["a@Example.COM", "x@evil text here", "b@" + "a" * 120 + ".com",
                                               "nodomain", "c@sub.example.org"]), ["example.com", "sub.example.org"])
        self.assertEqual(self.main("--add-recipient", "x@<script>!!")[0], 3)
        self.assertEqual(self.last()["meta"]["recipient_domains"], [])

    def test_file_is_0644_whatever_the_umask(self):
        old = os.umask(0o077)
        try:
            self.assertEqual(self.main("--list-recipients")[0], 0)
        finally:
            os.umask(old)
        (f,) = (pathlib.Path(support.TRACES) / "actions").glob("*.jsonl")
        self.assertEqual(oct(f.stat().st_mode & 0o777), "0o644")
        self.assertEqual(oct(f.parent.stat().st_mode & 0o777), "0o755")

    def test_failing_trace_write_keeps_the_exit_code(self):
        blocker = pathlib.Path(self.files) / "not-a-dir"
        blocker.write_text("")
        with mock.patch.object(rt, "TRACE_DIR", str(blocker / "actions")):
            code, out, err = self.main("--subject", "x", "--body", "y")
            self.assertEqual(code, 0, err)
            self.assertIn("Sent to", out)
            self.assertIn("ra-email: warning: couldn't write the trace event", err)
            code, _, err = self.main("--to", "bad address", "--subject", "x", "--body", "y")
            self.assertEqual(code, 3)
            self.assertIn("warning: couldn't write the trace event", err)

    def test_not_root_writes_nothing(self):
        with mock.patch.object(tre.ra, "is_root", lambda: False):
            self.assertEqual(self.main("--subject", "x", "--body", "y")[0], 1)
        self.assertFalse(list((pathlib.Path(support.TRACES) / "actions").glob("*.jsonl")))


class DriveActionTest(trd.Base):
    def setUp(self):
        super().setUp()
        clear_traces()

    def test_put_and_share_request(self):
        with mock.patch.dict(os.environ, {"RA_TRACE_ID": TID}):
            self.ok("put", self.file("Quarterly Secret.pdf", b"%PDF-1.7 data"), "--to", "Reports")
            self.ok("share", "Reports/q3.pdf", "--to", "Partner@Corp.example", "--role", "commenter")
        put, share = events("actions")
        self.assertEqual((put["action"], put["outcome"], put["trace_id"], put["tool"]),
                         ("drive.put", "ok", TID, "ra-drive"))
        self.assertEqual((put["meta"]["size"], put["meta"]["ext"], put["meta"]["to_depth"]), (13, ".pdf", 1))
        self.assertEqual((share["action"], share["outcome"]), ("drive.share_request", "pending_approval"))
        self.assertEqual((share["meta"]["recipient_domains"], share["meta"]["role"], share["meta"]["ref_depth"]),
                         (["corp.example"], "commenter", 2))
        text = json.dumps([put, share]).lower()
        for secret in ("quarterly", "secret", "reports", "q3", "partner@", "folderreports"):
            self.assertNotIn(secret, text)

    def test_export_only_when_it_looks_like_a_format(self):
        self.main("get", "Plan", "--export", "x" * 300, "-o", self.files)
        self.main("get", "Plan", "--export", "md", "-o", self.files)
        bad, good = events("actions")
        self.assertNotIn("export", bad["meta"])
        self.assertEqual(good["meta"]["export"], "md")

    def test_refused_upload(self):
        self.assertEqual(self.main("put", self.file("run.sh", b"#!/bin/sh\necho hi\n"))[0], 3)
        (e,) = events("actions")
        self.assertEqual((e["action"], e["outcome"], e["meta"]["ext"]), ("drive.put", "refused", ".sh"))
        self.assertIsNotNone(e["reason"])


class MailActionTest(trm.Base):
    def test_list_and_show_keep_no_subjects_senders_or_names(self):
        clear_traces()
        self.gmail.add("m1", trm.make_raw(files=[("invoice-secret.pdf", "application/pdf", b"%PDF-1.4 x")]))
        self.gmail.add("m3", trm.make_raw(from_="evil@evil.example", subject="secret stuff"))
        self.assertEqual(self.main("list")[0], 0)
        self.assertEqual(self.main("show", "m1")[0], 0)
        self.assertEqual(self.main("show", "m3")[0], 3)
        lst, show, refused = events("actions")
        self.assertEqual((lst["action"], lst["meta"]["shown"], lst["meta"]["ignored"]), ("mail.list", 1, 1))
        self.assertEqual((show["action"], show["outcome"], show["meta"]["id"], show["meta"]["attachments"]),
                         ("mail.show", "ok", "m1", 1))
        self.assertEqual((refused["outcome"], refused["reason"]), ("refused", "not_verified"))
        text = json.dumps([lst, show, refused]).lower()
        for secret in ("booking", "hotel", "invoice", "secret", "evil", trm.OWNER.lower()):
            self.assertNotIn(secret, text)


class TgSendActionTest(unittest.TestCase):
    def test_refusal_is_traced_by_the_agent(self):
        clear_traces()
        tg = support.point_traces(__import__("test_chat_files").tg_send)
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "deploy-secret.sh"
            p.write_text("#!/bin/sh\n")
            with mock.patch.dict(os.environ, {"RA_TRACE_ID": TID}), mock.patch("sys.stderr"):
                self.assertEqual(tg.main([str(p)]), 3)
        (e,) = events("turns")
        self.assertEqual((e["type"], e["writer"], e["action"], e["outcome"], e["trace_id"], e["meta"]["ext"]),
                         ("action", "agent", "tg.send_file", "refused", TID, ".sh"))
        self.assertNotIn("deploy-secret", json.dumps(e))


class SudoersTest(unittest.TestCase):
    """agentctl's ensure_sudoers, run with install/chown stubbed and SUDOERS in a temp dir."""

    def run_ensure(self, visudo=None):
        agentctl = (ROOT / "host/bin/agentctl").read_text()
        fns = ""
        for name in ("ensure_traces", "ensure_activity", "ensure_rootlib", "ensure_sudoers"):
            body = agentctl[agentctl.index(f"{name}() {{"):]
            fns += body[:body.index("\n}\n") + 3]
        roots = re.search(r"^ROOT_TOOLS=\(.*\)$", agentctl, re.M).group(0)
        roots += "\n" + re.search(r"^SERVICE_TOOLS=\(.*\)$", agentctl, re.M).group(0)
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        for d in ("sudoers.d", "secrets", "traces/actions", "traces/turns", "lib", "activity"):  # what the stubbed install would make
            (tmp / d).mkdir(parents=True)
        check = visudo or ("/usr/sbin/visudo" if os.path.exists("/usr/sbin/visudo") else None)
        stub_visudo = "" if check == "/usr/sbin/visudo" else f"visudo() {{ {check or 'return 0'}; }}\n"
        script = (f"set -euo pipefail\ninstall() {{ :; }}\nchown() {{ :; }}\nlog() {{ echo \"$*\" >&2; }}\n"
                  f"{stub_visudo}{roots}\nAGENT_USER=agent RA_ROOT='{ROOT / 'host'}' SECRETS_DIR='{tmp}/secrets'\n"
                  f"TRACES_DIR='{tmp}/traces' ACTIVITY_DIR='{tmp}/activity' SUDOERS='{tmp}/sudoers.d/remote-agent' ROOT_LIB='{tmp}/lib'\n"
                  f"PATH=/usr/sbin:$PATH\n{fns}\nensure_sudoers\n")
        p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        return p, tmp / "sudoers.d/remote-agent"

    def test_keeps_ra_trace_id_and_chat_id_only_for_the_root_tools(self):
        p, f = self.run_ensure()
        self.assertEqual(p.returncode, 0, p.stderr)
        text = f.read_text()
        tools = ("/usr/local/bin/ra-sleep, /usr/local/bin/ra-email, /usr/local/bin/ra-mail, /usr/local/bin/ra-drive, "
                 "/usr/local/bin/ra-calendar, /usr/local/bin/ra-repo, /usr/local/bin/ra-app, /usr/local/bin/ra-github, "
                 "/usr/local/bin/ra-homeline, /usr/local/bin/ra-gpu, "
                 "/usr/local/bin/ra-turn, /usr/local/bin/ra-routes, /usr/local/bin/ra-settings, /usr/local/bin/ra-idle, "
                 "/usr/local/bin/ra-transcript append")
        self.assertIn(f"Cmnd_Alias REMOTE_AGENT_TOOLS = {tools}\n", text)
        self.assertIn('Defaults!REMOTE_AGENT_TOOLS env_keep += "RA_TRACE_ID RA_CHAT_ID RA_PLATFORM RA_CONV_ID RA_ACCOUNT"\n', text)
        self.assertIn("agent ALL=(root) NOPASSWD: REMOTE_AGENT_TOOLS\n", text)
        self.assertIn("%sudo ALL=(agent) NOPASSWD: ALL\n", text)
        self.assertNotRegex(text, r"(?m)^Defaults\s+env_keep")  # never global
        self.assertEqual(oct(f.stat().st_mode & 0o777), "0o440")
        if os.path.exists("/usr/sbin/visudo"):
            r = subprocess.run(["/usr/sbin/visudo", "-cqf", str(f)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_file_visudo_rejects_is_not_installed(self):
        p, f = self.run_ensure(visudo="return 1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(f.exists())
        self.assertIn("failed visudo -c", p.stderr)
        self.assertEqual(os.listdir(f.parent), [])  # the temp file is gone too


class PruneTest(unittest.TestCase):
    def test_keeps_90_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            today = datetime.date(2026, 11, 28)
            for kind in ("turns", "actions"):
                (base / kind).mkdir()
                for days in (0, 90, 91, 400):
                    (base / kind / f"{today - datetime.timedelta(days=days)}.jsonl").write_text("{}\n")
                (base / kind / "notes.txt").write_text("")
            removed = tracing.prune(base, 90, today)
            self.assertEqual(sorted(p.name for p in removed), ["2025-10-24.jsonl", "2025-10-24.jsonl",
                                                               "2026-08-29.jsonl", "2026-08-29.jsonl"])
            self.assertEqual(sorted(os.listdir(base / "turns")), ["2026-08-30.jsonl", "2026-11-28.jsonl", "notes.txt"])

    def test_cli_runs_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run(["python3", "-I", str(ROOT / "host/lib/tracing/tracing.py"), "prune", "--base", tmp],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_agentctl_prunes_on_idle_check_and_install(self):
        agentctl = (ROOT / "host/bin/agentctl").read_text()
        for fn in ("cmd_idle_check() {", "cmd_install() {"):
            body = agentctl[agentctl.index(fn):]
            self.assertIn("prune_traces", body[:body.index("\n}\n")], fn)


if __name__ == "__main__":
    unittest.main()
