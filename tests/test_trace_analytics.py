"""Offline tests for trace analytics (host/analytics SQL models and checks, lib/tracing/trace_analytics.py).

Always run: the report text (bold label -> value lines, no tables), the pinned + hash-locked
requirements, an idempotent install, the build's environment, the agentctl wiring and which models a
selected build runs.
With the analytics venv installed (the host after a deploy, or RA_ANALYTICS_VENV): the build on
small fixture datasets, every table against the golden rows (tests/fixtures/trace_analytics), the
fct/mart numbers, the checks, a missing tools/ (and actions/) dir, no traces at all, CI results with
real-sized test lists in the default memory, and a model after a spill.
CI has no venv, so those skip there.
"""

import contextlib
import datetime
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from support import ROOT

from tracing import trace_analytics as ta
from tracing import tracing

AGENTCTL = ROOT / "host/bin/agentctl"
SCRIPT = ROOT / "host/lib/tracing/trace_analytics.py"
HAVE_DUCKDB = ta.installed()
TODAY = "2026-11-21"


def sample_metrics(**over):
    m = {"days": 7, "start": "2026-11-15", "end": TODAY, "traces": 6, "telegram_traces": 3,
         "scheduled_traces": 1, "dev_job_traces": 1, "turns": 6, "cost_usd": 2.0, "turns_without_cost": 2,
         "processed_input_tokens": 1_250_000, "output_tokens": 340_000, "cache_read_tokens": 999,
         "cache_creation_tokens": 0, "usage_records_expected": 6, "input_records_measured": 4,
         "output_records_measured": 3,
         "ok_turns": 4, "error_turns": 1, "limited_turns": 1, "aborted_turns": 0, "fallback_turns": 1,
         "tool_calls": 6, "tool_errors": 1, "actions": 5, "actions_refused": 1, "actions_failed": 0,
         "emails_sent": 2, "emails_sent_direct": 1, "emails_needing_approval": 1, "files_sent": 1,
         "latency_p50_ms": 40000.0, "latency_p95_ms": 120000.0, "telegram_latency_p50_ms": 10000.0,
         "telegram_latency_p95_ms": 28000.0, "error_rate": 1 / 6, "usage_limit_rate": 1 / 6,
         "fallback_rate": 1 / 6, "tool_failure_rate": 1 / 6, "email_approval_share": 0.5,
         "top_tools": [["Bash", 3, 1], ["Edit", 2, 0]], "action_counts": [["email.send", 2], ["drive.put", 1]],
         "costliest_day": {"date": TODAY, "cost_usd": 1.9, "traces": 3}}
    m.update(over)
    return m


class ReportTextTest(unittest.TestCase):
    def test_bold_label_lines_no_tables(self):
        text = ta.format_report(sample_metrics(), warnings=1)
        lines = text.splitlines()
        self.assertEqual(lines[0], "**Agent traces, last 7 days** (2026-11-15 to 2026-11-21)")
        for line in lines[1:]:
            self.assertRegex(line, r"^\*\*[A-Z][^*]+:\*\* \S")
        self.assertNotIn("|", text)
        self.assertIn("**Requests:** 6 (Telegram 3, scheduled 1, dev jobs 1, other 1)", text)
        self.assertIn("**Cost:** $2.00 (2 calls report no cost, e.g. Codex)", text)
        self.assertIn("**Measured tokens:** 1.2M in, 340k out, 999 cache read, 0 cache write", text)
        self.assertIn("**Token coverage:** Input 4/6, output 3/6 expected usage records", text)
        self.assertIn("**Telegram reply time:** p50 10 s, p95 28 s", text)
        self.assertIn("**All agent calls:** p50 40 s, p95 2.0 min", text)
        self.assertIn("**Usage limits:** 1 calls (16.7%)", text)
        self.assertIn("**Tool calls:** 6, 1 failed (16.7%)", text)
        self.assertIn("**Top tools:** Bash 3, Edit 2", text)
        self.assertIn("**Actions:** 5 (email.send 2, drive.put 1)", text)
        self.assertIn("**Emails needing approval:** 1 of 2 (50.0%)", text)
        self.assertIn("**Costliest day:** 2026-11-21, $1.90 (3 requests)", text)
        self.assertIn("**Data checks:** 1 warning(s)", text)

    def test_empty_window(self):
        m = sample_metrics(turns=0, tool_calls=0, actions=0)
        self.assertEqual(ta.format_report(m).splitlines()[1], "No trace events in this window.")

    def test_no_tools_no_rates(self):
        text = ta.format_report(sample_metrics(tool_calls=0, tool_errors=0, tool_failure_rate=None, top_tools=[],
                                               actions=0, action_counts=[], emails_sent_direct=0,
                                               emails_needing_approval=0, telegram_latency_p50_ms=None))
        self.assertIn("**Tool calls:** 0, 0 failed (n/a)", text)
        self.assertNotIn("denied", text)
        self.assertNotIn("Top tools", text)
        self.assertNotIn("Emails needing approval", text)
        self.assertNotIn("Telegram reply time", text)


class InstallTest(unittest.TestCase):
    def test_requirements_pinned_and_hashed(self):
        reqs = (ROOT / "host/analytics/requirements.txt").read_text()
        pins = re.findall(r"^([a-z0-9][a-z0-9._-]*)==(\S+) \\$", reqs, re.M)
        names = {n for n, _ in pins}
        self.assertEqual(names, {"duckdb"})
        blocks = re.split(r"^(?=[a-z0-9])", reqs, flags=re.M)[1:]
        self.assertEqual(len(blocks), len(pins), "every requirement is a pinned ==")
        for block in blocks:
            self.assertIn("--hash=sha256:", block)

    def test_install_is_idempotent_and_clean_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            venv = pathlib.Path(d) / "venv"
            ver = "3.12"
            py = pathlib.Path(d) / f"python{ver}"  # the system interpreter the venv links to
            py.write_text("")

            def fake_run(argv, check):
                if argv[1:3] == ["-m", "venv"]:
                    (venv / "bin").mkdir(parents=True)
                    (venv / "bin/python").symlink_to(py)
                    (venv / f"lib/python{ver}/site-packages/duckdb").mkdir(parents=True)
                return subprocess.CompletedProcess(argv, 0)

            run = mock.Mock(side_effect=fake_run)
            with mock.patch("sys.stderr"):
                self.assertTrue(ta.install(venv, python="python3", run=run))
            self.assertEqual(run.call_count, 2)
            pip = run.call_args_list[1].args[0]
            for flag in ("--require-hashes", "--no-deps", "--only-binary=:all:"):
                self.assertIn(flag, pip)
            self.assertTrue(ta.installed(venv))
            self.assertTrue(ta.install(venv, python="python3", run=run))
            self.assertEqual(run.call_count, 2, "a current venv isn't rebuilt")

            # The instance was rebuilt with another python3: the venv's link now runs 3.13.
            newer = pathlib.Path(d) / "python3.13"
            newer.write_text("")
            (venv / "bin/python").unlink()
            (venv / "bin/python").symlink_to(newer)
            self.assertFalse(ta.installed(venv), "a venv for another python minor version is rebuilt")
            (venv / "bin/python").unlink()
            (venv / "bin/python").symlink_to(py)
            self.assertTrue(ta.installed(venv))

            (venv / ta.STAMP).write_text("stale\n")
            failing = mock.Mock(side_effect=[subprocess.CompletedProcess([], 0),
                                             subprocess.CalledProcessError(1, "pip")])
            with mock.patch("sys.stderr"):
                self.assertFalse(ta.install(venv, python="python3", run=failing))
            self.assertFalse(venv.exists(), "a failed build leaves no half venv")

    def test_build_env_is_small_and_fixed(self):
        with mock.patch.dict(os.environ, {"RA_TRACES": "/data/traces"}):
            env = ta.build_env({"HOME": "/h", "AWS_SECRET_ACCESS_KEY": "x", "PYTHONPATH": "/x"})
        self.assertEqual(env, {"HOME": "/h", "PATH": "/usr/local/bin:/usr/bin:/bin", "RA_TRACES": "/data/traces",
                               "RA_DUCKDB_MEMORY": "256MB"})
        self.assertEqual(ta.build_env({"RA_DUCKDB_MEMORY": "1GB"})["RA_DUCKDB_MEMORY"], "1GB")

    def test_an_old_venv_without_duckdb_is_rebuilt(self):
        """A venv from the old requirements (or one missing duckdb) isn't current, so install replaces it."""
        with tempfile.TemporaryDirectory() as d:
            venv = pathlib.Path(d) / "venv"
            py = pathlib.Path(d) / "python3.12"
            py.write_text("")
            (venv / "bin").mkdir(parents=True)
            (venv / "bin/python").symlink_to(py)
            (venv / "lib/python3.12/site-packages/old_package").mkdir(parents=True)
            (venv / ta.STAMP).write_text("0" * 64 + " python3.12\n")
            self.assertFalse(ta.installed(venv))
            (venv / ta.STAMP).write_text(ta.stamp_text(venv) + "\n")
            self.assertFalse(ta.installed(venv), "no duckdb package: not installed")
            (venv / "lib/python3.12/site-packages/duckdb").mkdir()
            self.assertTrue(ta.installed(venv))

    def test_agentctl_wiring(self):
        text = AGENTCTL.read_text()
        self.assertRegex(text, r'install -d -m 755 -o "\$AGENT_USER" .*"\$TRACES_DIR/warehouse"')
        body = re.search(r"^cmd_install\(\) \{\n(.*?)^\}", text, re.S | re.M).group(1)
        self.assertIn("ensure_analytics", body)
        self.assertRegex(text, r'traces\) cmd_traces "\$\{@:2\}" ;;')
        self.assertIn('lib/tracing/trace_analytics.py', re.search(r"^cmd_traces\(\) \{\n(.*?)^\}", text, re.S | re.M).group(1))


# ---- the models on a fixture dataset ---------------------------------------------------------------

def turn(ts, tid, entry, provider, outcome="ok", cost=None, wall=None, usage=None, fallback=False, **kw):
    e = {"v": 1, "ts": ts, "trace_id": tid, "type": "turn", "entry": entry, "role": None, "round": None,
         "task_id": None, "job_id": None, "provider": provider, "account": "main", "model": None,
         "session_id": "s-" + (tid or "x"), "duration_ms": wall, "wall_ms": wall, "num_turns": 1,
         "total_cost_usd": cost, "usage": usage or {}, "outcome": outcome, "reason": None, "fallback": fallback,
         "message_chars": 10, "attachments": 0}
    e.update(kw)
    return e


def action(ts, tid, act, outcome="ok", writer="root", **meta):
    family = act.split(".")[0]
    return {"v": 1, "ts": ts, "trace_id": tid, "type": "action", "writer": writer,
            "tool": "tg-send" if family == "tg" else f"ra-{family}", "action": act, "outcome": outcome,
            "reason": None, "meta": meta}


def agent_action(ts, tid, tool_name, act, outcome="ok", reason=None, **meta):
    """An agent action event as lib/tracing/tracing.py write_action writes it to turns/ (written by the real
    function, then read back)."""
    with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"RA_TRACES": d}), \
            mock.patch.object(tracing, "stamp", return_value=ts):
        tracing.write_action(tool_name, act, outcome, reason, tid, **meta)
        [f] = pathlib.Path(d, "turns").glob("*.jsonl")
        [event] = [json.loads(x) for x in f.read_text().splitlines()]
    return event


def tool(ts, tid, name, outcome="ok", kind="shell", reason=None):
    return {"v": 1, "ts": ts, "trace_id": tid, "type": "tool", "provider": "claude", "session_id": "s-" + (tid or "rc"),
            "tool_use_id": "toolu_x", "tool_name": name, "kind": kind, "duration_ms": 5, "outcome": outcome,
            "reason": reason, "input_chars": 1, "response_chars": 2, "meta": {"program": "ls"}}


D1, D2, OLD = "2026-11-20T10:00:00.000-08:00", "2026-11-21T09:00:00.000-08:00", "2026-11-01T08:00:00.000-07:00"


def d1(minute):
    return D1.replace("10:00", f"10:{minute:02d}")


def d2(minute):
    return D2.replace("09:00", f"09:{minute:02d}")


FIXTURE = {
    "turns/2026-11-01.jsonl": [turn(OLD, "t_00000000000000a0", "telegram", "claude", cost=5.0, wall=1000)],
    "turns/2026-11-20.jsonl": [
        turn(d1(0), "t_00000000000000a1", "telegram", "claude", cost=0.10, wall=10000,
             usage={"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 1000,
                    "cache_creation_input_tokens": 10}),
        turn(d1(5), "t_00000000000000a2", "telegram", "claude", outcome="limited", wall=2000),
        turn(d1(6), "t_00000000000000a3", "telegram", "codex", wall=30000, fallback=True, resumed=False,
             usage={"input_tokens": 500, "output_tokens": 40, "cache_read_input_tokens": 200}),
        agent_action(d1(7), "t_00000000000000a3", "git", "git.push_refused", "refused", "protected_branch"),
    ],
    "turns/2026-11-21.jsonl": [
        turn(d2(0), "t_00000000000000a4", "scheduled", "claude", cost=0.50, wall=60000,
             usage={"input_tokens": 10}),
        action(d2(1), "t_00000000000000a4", "tg.send_file", writer="agent", ext=".pdf", bytes=10),
        agent_action(d2(1), "t_00000000000000a4", "agent-tasks", "tasks.create", task="abc123"),
        # housekeeping with its own trace id: an action, but not a request of its own
        agent_action(d2(5), "t_00000000000000b1", "bridge", "overview.refresh", "error", "edit_failed", mode="edit"),
        turn(d2(10), "t_00000000000000a5", "dev_job", "claude", cost=1.0, wall=100000, role="dev", round=0,
             usage={"input_tokens": 10}),
        turn(d2(20), "t_00000000000000a5", "dev_job", "claude", outcome="error", cost=0.4, wall=50000,
             role="review", round=1, usage={"input_tokens": 10}),
    ],
    "actions/2026-11-20.jsonl": [action(d1(1), "t_00000000000000a1", "email.send", recipients=1)],
    "actions/2026-11-21.jsonl": [
        action(d2(2), "t_00000000000000a4", "email.propose", outcome="pending_approval", draft_id="d1"),
        action(d2(30), None, "email.send", via="telegram_approval", recipients=1),
        action(d2(40), "t_00000000000000a6", "drive.put", outcome="refused", ext=".sh"),
    ],
    "tools/2026-11-20.jsonl": [tool(d1(0), "t_00000000000000a1", "Bash"),
                               tool(d1(0), "t_00000000000000a1", "Bash", outcome="error"),
                               tool(d1(0), "t_00000000000000a1", "Read", kind="file")],
    "tools/2026-11-21.jsonl": [tool(d2(11), "t_00000000000000a5", "Edit", kind="file"),
                               tool(d2(12), "t_00000000000000a5", "Edit", kind="file"),
                               tool(d2(50), None, "Bash"),
                               tool(d2(14), "t_00000000000000a5", "Bash", outcome="denied", reason="classifier"),
                               tool(d2(51), None, "Bash", outcome="unfinished", reason="unfinished")],
}


# Lines none of the numbers may count: turns/ and tools/ are agent-writable, so the agent could forge
# root actions there (stg_actions takes only the agent's own families from turns/, and the writer from
# the directory), and a valid-JSON line missing key fields or with an unparsable time must be dropped
# rather than fail the build.
FORGED_AND_BAD = {
    "turns/2026-11-21.jsonl": [
        action(d2(3), "t_00000000000000a4", "email.send", writer="root", recipients=1),
        dict(action(d2(3), "t_00000000000000a4", "email.propose", outcome="pending_approval"), writer=None),
        dict(action(d2(3), "t_00000000000000a4", "email.send"), tool="tg-send"),
        agent_action(d2(3), "t_00000000000000a4", "agent-tasks", "email.send"),
        *(agent_action(d2(3), "t_00000000000000a7", "bridge", a) for a in
          ("mail.archive", "drive.share", "calendar.add", "app.run", "repo.clone", "turn.begin", "homeline.on",
           "github.prs", "unknown.thing")),
        {k: v for k, v in turn(d2(4), "t_00000000000000a4", "scheduled", "claude", cost=9.0).items()
         if k != "outcome"},
        turn("2026-11-21Tnot-a-time", "t_00000000000000a4", "scheduled", "claude", cost=9.0),
    ],
    "tools/2026-11-21.jsonl": [dict(tool(d2(13), "t_00000000000000a5", "Bash"), outcome=None)],
}


def write_fixture(base, skip=(), fixture=FIXTURE):
    for rel, events in fixture.items():
        if rel.split("/")[0] in skip:
            continue
        p = pathlib.Path(base) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(e) for e in events + FORGED_AND_BAD.get(rel, [])]
        if rel == "tools/2026-11-21.jsonl":
            lines.insert(1, '{"v":1,"ts":"2026-11-21T09:1')  # a line cut short: skipped
        p.write_text("\n".join(lines) + "\n")


def run_cli(base, *args):
    env = dict(os.environ, RA_TRACES=str(base), RA_ANALYTICS_VENV=str(ta.venv_dir()))
    env.pop(ta.REEXEC, None)
    return subprocess.run(["python3", "-I", str(SCRIPT), *args], env=env, capture_output=True, text=True,
                          timeout=600)


def query(base, sql):
    """Rows of one query on the built warehouse, as dicts (the venv's python has duckdb)."""
    code = ("import duckdb, json, sys; c = duckdb.connect(sys.argv[1], read_only=True); cur = c.execute(sys.argv[2]);"
            "n = [d[0] for d in cur.description];"
            "print(json.dumps([dict(zip(n, r)) for r in cur.fetchall()], default=str))")
    p = subprocess.run([str(ta.venv_dir() / "bin/python"), "-I", "-c", code,
                        str(pathlib.Path(base) / "warehouse/warehouse.duckdb"), sql],
                       capture_output=True, text=True, check=True)
    return json.loads(p.stdout)


@unittest.skipUnless(HAVE_DUCKDB, "trace analytics venv not installed (agentctl traces install)")
class ModelsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = pathlib.Path(cls.tmp.name)
        write_fixture(cls.base)
        cls.report = run_cli(cls.base, "report", "--json", "--days", "7", "--today", TODAY)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_build_and_window_metrics(self):
        self.assertEqual(self.report.returncode, 0, self.report.stderr)
        m = json.loads(self.report.stdout)
        expect = {"traces": 6, "telegram_traces": 3, "scheduled_traces": 1, "dev_job_traces": 1, "turns": 6,
                  "turns_without_cost": 2, "input_tokens": 430, "output_tokens": 90, "cache_read_tokens": 1200,
                  "ok_turns": 4, "error_turns": 1, "limited_turns": 1, "fallback_turns": 1,
                  "tool_calls": 8, "tool_errors": 1, "tool_denied": 1, "tool_unfinished": 1, "actions": 8,
                  "actions_refused": 2, "actions_failed": 1, "emails_sent": 2,
                  "emails_sent_direct": 1, "emails_needing_approval": 1, "files_sent": 1}
        self.assertEqual({k: m[k] for k in expect}, expect)
        self.assertAlmostEqual(m["cost_usd"], 2.0)
        self.assertAlmostEqual(m["usage_limit_rate"], 1 / 6)
        self.assertAlmostEqual(m["fallback_rate"], 1 / 6)
        self.assertAlmostEqual(m["tool_failure_rate"], 1 / 8)
        self.assertAlmostEqual(m["email_approval_share"], 0.5)
        self.assertAlmostEqual(m["telegram_latency_p50_ms"], 10000)
        self.assertAlmostEqual(m["telegram_latency_p95_ms"], 28000)
        self.assertEqual(m["top_tools"][0], ["Bash", 5, 1])
        self.assertEqual(dict(m["action_counts"]), {"email.send": 2, "email.propose": 1, "tg.send_file": 1,
                                                    "drive.put": 1, "tasks.create": 1, "overview.refresh": 1,
                                                    "git.push_refused": 1})
        self.assertEqual(m["costliest_day"], {"date": TODAY, "cost_usd": 1.9, "traces": 3})

    def test_fct_traces(self):
        rows = {r["trace_id"]: r for r in query(self.base, "select * from marts.fct_traces")}
        self.assertEqual(len(rows), 7)  # the old one too: the mart keeps every day
        dev = rows["t_00000000000000a5"]
        self.assertEqual((dev["entry"], dev["turn_count"], dev["outcome"], dev["duration_ms"], dev["tool_calls"]),
                         ("dev_job", 2, "error", 150000, 3))
        self.assertEqual((dev["tool_errors"], dev["tool_denied"]), (0, 1))
        self.assertAlmostEqual(dev["total_cost_usd"], 1.4)
        first = rows["t_00000000000000a1"]
        self.assertEqual((first["tool_errors"], first["emails_sent"], first["action_count"]), (1, 1, 1))
        self.assertTrue(rows["t_00000000000000a2"]["hit_usage_limit"])
        codex = rows["t_00000000000000a3"]
        self.assertEqual((codex["provider"], codex["used_fallback"], codex["input_tokens"]), ("codex", True, 300))
        self.assertEqual((codex["starting_provider"], codex["starting_model"], codex["fallback_kind"]),
                         (None, None, "unlinked"))
        self.assertEqual(rows["t_00000000000000a4"]["emails_pending_approval"], 1)
        self.assertEqual(rows["t_00000000000000a4"]["files_sent"], 1)
        self.assertEqual((rows["t_00000000000000a6"]["outcome"], rows["t_00000000000000a6"]["entry"]),
                         ("no_turn", "unknown"))

    def test_forged_root_actions_in_turns_are_dropped(self):
        """turns/ gives only the agent's own families, always as writer agent; a line there claiming a root
        tool's family (or writer root) counts nowhere."""
        rows = query(self.base, "select writer, tool, action, counts_as_request from staging.stg_actions")
        self.assertEqual(sorted((r["writer"], r["action"], r["counts_as_request"]) for r in rows),
                         [("agent", "git.push_refused", False), ("agent", "overview.refresh", False),
                          ("agent", "tasks.create", True), ("agent", "tg.send_file", True),
                          ("root", "drive.put", True), ("root", "email.propose", True),
                          ("root", "email.send", True), ("root", "email.send", True)])

    def test_housekeeping_actions_join_a_request_but_are_not_one(self):
        rows = {r["trace_id"]: r for r in query(self.base, "select * from marts.fct_traces")}
        self.assertNotIn("t_00000000000000b1", rows, "an overview refresh isn't a request")
        self.assertEqual(rows["t_00000000000000a3"]["actions_refused"], 1, "the refused push counts on its turn")
        self.assertEqual(rows["t_00000000000000a4"]["action_count"], 3)

    def test_daily_mart(self):
        rows = query(self.base, "select metric_date, turns, cost_usd, tool_calls, email_approval_share "
                                "from marts.mart_daily_agent_metrics order by metric_date")
        self.assertEqual([r["metric_date"] for r in rows], ["2026-11-01", "2026-11-20", "2026-11-21"])
        self.assertEqual([r["turns"] for r in rows], [1, 3, 3])
        self.assertEqual([r["tool_calls"] for r in rows], [0, 3, 5])
        self.assertAlmostEqual(rows[2]["cost_usd"], 1.9)
        self.assertEqual(rows[1]["email_approval_share"], 0.0)  # only a direct send: 0 / 1 ...
        self.assertEqual(rows[2]["email_approval_share"], 1.0)  # ... the approved send isn't counted twice

    def test_text_report_and_sql(self):
        p = run_cli(self.base, "report", "--no-build", "--days", "7", "--today", TODAY)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("**Requests:** 6 (Telegram 3, scheduled 1, dev jobs 1, other 1)", p.stdout)
        self.assertIn("**Dev jobs:** 1 · 0/0 completed (1 unknown)", p.stdout)
        self.assertIn("**Tool calls:** 8, 1 failed (12.5%), 1 denied, 1 unfinished", p.stdout)
        p = run_cli(self.base, "sql", "select count(*) as n from staging.stg_tool_calls")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("8", p.stdout)
        p = run_cli(self.base, "sql", "create table x as select 1")
        self.assertNotEqual(p.returncode, 0, "the sql command is read-only")


@unittest.skipUnless(HAVE_DUCKDB, "trace analytics venv not installed (agentctl traces install)")
class MissingDirsTest(unittest.TestCase):
    def test_configured_zone_decides_metric_date(self):
        with tempfile.TemporaryDirectory() as base, mock.patch.dict(os.environ, {"RA_TRACES": base}), \
                mock.patch.object(ta.owner_tz, "installed", return_value="Asia/Tokyo"):
            turns = pathlib.Path(base) / "turns"
            turns.mkdir()
            event = {"v": 1, "type": "turn", "ts": "2026-12-10T20:00:00+00:00", "entry": "telegram",
                     "trace_id": "t_00000000000000a1", "provider": "codex", "outcome": "ok"}
            (turns / "2026-12-10.jsonl").write_text(json.dumps(event) + "\n")
            ok, _, tail = ta.build()
            self.assertTrue(ok, tail)
            self.assertEqual(query(base, "select metric_date from marts.mart_daily_agent_metrics"),
                             [{"metric_date": "2026-12-11"}])

    def test_recall_mart(self):
        """mart_recall_daily: one row per local day of recall use, from the agent's recall.* actions in turns/."""
        d1, d2 = "2026-12-14T10:00:00.000-08:00", "2026-12-15T23:30:00.000-08:00"
        search = dict(filters=[], shown=1, skipped=0)
        events = [
            agent_action(d1, "t_00000000000000a1", "recall", "recall.search", hits=3, oldest_hit_days=40, d0_7=1,
                         d8_30=1, d31_60=1, d61_90=0, result_chars=500, **search),
            agent_action(d1, "t_00000000000000a2", "recall", "recall.search", hits=0, oldest_hit_days=None, d0_7=0,
                         d8_30=0, d31_60=0, d61_90=0, result_chars=20, **search),
            agent_action(d1, "t_00000000000000a3", "recall", "recall.show", records=4, age_days=2, skipped=0,
                         result_chars=1000),
            agent_action(d1, "t_00000000000000a4", "recall", "recall.search", "refused", "bad_args"),
            agent_action(d2, "t_00000000000000a5", "recall", "recall.search", hits=2, oldest_hit_days=88, d0_7=0,
                         d8_30=0, d31_60=0, d61_90=2, result_chars=300, **search),
            agent_action(d2, "t_00000000000000a6", "recall", "recall.show", records=1, age_days=0, skipped=0,
                         result_chars=9),
            agent_action(d2, "t_00000000000000a7", "recall", "recall.day", filters=[], records=3, shown=3,
                         capped=False, skipped=0, result_chars=100),
        ]
        with tempfile.TemporaryDirectory() as base, mock.patch.dict(os.environ, {"RA_TRACES": base}), \
                mock.patch.object(ta.owner_tz, "installed", return_value="America/Los_Angeles"):
            turns = pathlib.Path(base) / "turns"
            turns.mkdir()
            (turns / "2026-12-15.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
            ok, _, tail = ta.build()
            self.assertTrue(ok, tail)
            rows = query(base, "select * from marts.mart_recall_daily order by metric_date")
        self.assertEqual(rows, [
            {"metric_date": "2026-12-14", "searches": 2, "days": 0, "shows": 1, "zero_hit_searches": 1, "hits_d0_7": 1,
             "hits_d8_30": 1, "hits_d31_60": 1, "hits_d61_90": 0, "max_oldest_hit_days": 40, "result_chars": 1520,
             "failed": 1},
            {"metric_date": "2026-12-15", "searches": 1, "days": 1, "shows": 1, "zero_hit_searches": 0, "hits_d0_7": 0,
             "hits_d8_30": 0, "hits_d31_60": 0, "hits_d61_90": 2, "max_oldest_hit_days": 88, "result_chars": 409,
             "failed": 0}])

    def test_memory_files_mart(self):
        """stg_tool_calls.memory_files / memory_op and mart_memory_files: reads, writes and sessions per file."""
        d1, d2 = "2026-12-14T10:00:00.000-08:00", "2026-12-15T23:30:00.000-08:00"

        def mem(ts, tid, files, op):
            e = tool(ts, tid, "Read", kind="file")
            e["meta"] = {"ext": "md", "depth": 5, "memory_files": files, "memory_op": op}
            return e
        events = [mem(d1, "t_00000000000000b1", ["MEMORY.md", "a.md"], "read"),
                  mem(d1, "t_00000000000000b2", ["a.md"], "write"),
                  mem(d2, "t_00000000000000b1", ["MEMORY.md"], "read"),
                  mem(d2, "t_00000000000000b3", ["*", "../x"], "read"),  # agent-writable: a bad name is dropped
                  mem(d2, "t_00000000000000b4", ["b.md"], "delete"),  # an unknown op is not counted
                  tool(d2, "t_00000000000000b5", "Bash")]
        with tempfile.TemporaryDirectory() as base, mock.patch.dict(os.environ, {"RA_TRACES": base}), \
                mock.patch.object(ta.owner_tz, "installed", return_value="America/Los_Angeles"):
            tools = pathlib.Path(base) / "tools"
            tools.mkdir()
            (tools / "2026-12-15.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
            ok, _, tail = ta.build()
            self.assertTrue(ok, tail)
            rows = query(base, "select * from marts.mart_memory_files order by file")
            stg = query(base, "select memory_op, count(*) as n from staging.stg_tool_calls group by 1 order by 1 nulls first")
        self.assertEqual(rows, [
            {"file": "*", "reads": 1, "writes": 0, "sessions": 1, "first_date": "2026-12-15", "last_date": "2026-12-15"},
            {"file": "MEMORY.md", "reads": 2, "writes": 0, "sessions": 1, "first_date": "2026-12-14",
             "last_date": "2026-12-15"},
            {"file": "a.md", "reads": 1, "writes": 1, "sessions": 2, "first_date": "2026-12-14",
             "last_date": "2026-12-14"}])
        self.assertEqual(stg, [{"memory_op": None, "n": 2}, {"memory_op": "read", "n": 3},
                               {"memory_op": "write", "n": 1}])

    def test_missing_tools_and_actions_dirs(self):
        with tempfile.TemporaryDirectory() as d:
            write_fixture(d, skip=("tools", "actions"))
            p = run_cli(d, "report", "--json", "--today", TODAY)
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
            m = json.loads(p.stdout)
            self.assertEqual((m["turns"], m["tool_calls"], m["tool_failure_rate"], m["top_tools"]), (6, 0, None, []))
            self.assertEqual(m["actions"], 4)  # the agent's own, from turns/
            self.assertEqual(m["gateway"]["calls"], 0)

    def test_no_traces_at_all(self):
        with tempfile.TemporaryDirectory() as d:
            p = run_cli(d, "report", "--today", TODAY)
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
            self.assertIn("No trace events in this window.", p.stdout)
            m = json.loads(run_cli(d, "report", "--no-build", "--json", "--today", TODAY).stdout)
            self.assertEqual((m["workloads"], m["processed_input_tokens"], m["output_tokens"]), ([], None, None))
            for relation in ("staging.stg_model_calls", "marts.mart_dev_job_usage", "marts.fct_trace_stages",
                             "marts.mart_turn_start_context"):
                self.assertEqual(query(d, f"select count(*) as n from {relation}"), [{"n": 0}])


LOOKUP = "t_0000000000000003"
JOB_TRACE = "t_0123456789abcdef"
LOCAL_JOB = "t_0000000000000007"
SCHEDULE_REFUSAL = "t_0000000000000016"


def usage(inp, out, read=0, write=0):
    return {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": read,
            "cache_creation_input_tokens": write}


def model_call(ts, tid, inp=None, out=None, latency=None, outcome="ok", **kw):
    return dict(v=1, ts=ts, type="model_call", writer="gateway", trace_id=tid, alias="local-test", backend="vllm",
                call_type="chat", outcome=outcome, usage={"input_tokens": inp, "output_tokens": out},
                latency_ms=latency, **kw)


@unittest.skipUnless(HAVE_DUCKDB, "trace analytics venv not installed (agentctl traces install)")
class TurnStartContextTest(unittest.TestCase):
    def test_first_call_usage_and_coverage(self):
        chat, other_chat, zero_cache, missing, tied, shared, keyed, evaluation, unmatched, overlap, untimed, delayed = [
            f"t_{i:016x}" for i in range(1, 13)
        ]
        dev, review, scheduled = "t_0000000000000010", "t_0000000000000011", "t_0000000000000012"

        def start_epoch(minute):
            return datetime.datetime.fromisoformat(d2(minute)).timestamp()

        turns = [
            *(turn(d2(20), tid, "telegram", "deepseek", model="local-test")
              for tid in (chat, other_chat, zero_cache, missing, tied)),
            turn(d2(20), chat, "telegram", "codex", fallback=True, usage=usage(1000, 5)),
            turn(d2(10), shared, "dev_job", "local", role="dev", wall=600_000),
            turn(d2(21), shared, "dev_job", "local", role="review", wall=600_000),
            turn(d2(10), delayed, "dev_job", "local", role="dev", wall=600_000, model="legacy-shared"),
            turn(d2(21), delayed, "dev_job", "local", role="review", wall=600_000, model="legacy-shared"),
            turn(d2(20), overlap, "dev_job", "local", role="dev", wall=300_000),
            turn(d2(22), overlap, "dev_job", "local", role="review", wall=180_000),
            turn(d2(20), keyed, "dev_job", "local", role="dev", attempt_id=dev),
            turn(d2(21), keyed, "dev_job", "local", role="review", attempt_id=review),
            turn(d2(20), evaluation, "eval", "local"),
            turn(d2(20), unmatched, "scheduled", "local", attempt_id=scheduled),
            turn(d2(20), untimed, "mail", "local"),
            turn(d2(20), None, "scheduled", "claude", model="claude-test", usage=usage(1000, 5)),
        ]
        calls = [
            # The explicit start wins over both completion order and the latency estimate.
            model_call(d2(5), chat, 100, latency=1, start_epoch_s=start_epoch(0)),
            model_call(d2(1), chat, outcome="refused"),
            model_call(d2(2), chat, 800, latency=60_000),
            # Older events can also finish out of start order.
            model_call(d2(4), other_chat, 200, latency=240_000),
            model_call(d2(2), other_chat, 800, latency=60_000),
            model_call(d2(2), zero_cache, 300),
            model_call(d2(2), missing, 0, latency=60_000, outcome="error"),
            model_call(d2(3), missing, 600, latency=60_000),
            model_call(d2(2), tied, 100, latency=60_000),
            model_call(d2(3), tied, 900, latency=120_000),
            model_call(d2(2), shared, 400, start_epoch_s=start_epoch(1)),
            model_call(d2(14), shared, 600, start_epoch_s=start_epoch(13)),
            # A dev callback arrived late enough that subtracting latency puts its
            # inferred start in review, before review's first recorded request.
            model_call(d2(14), delayed, 900, latency=60_000),
            model_call(d2(16), delayed, 700, start_epoch_s=start_epoch(15)),
            model_call(d2(20), overlap, 800, start_epoch_s=start_epoch(19)),
            model_call(d2(21), overlap, 900, start_epoch_s=start_epoch(20)),
            model_call(d2(1), keyed, 999),
            model_call(d1(59), keyed, 500, attempt_id=dev),
            model_call(d2(3), keyed, 700, attempt_id=review),
            model_call(d2(2), evaluation, 900),
            model_call(d2(2), unmatched, 900, attempt_id=review),
            model_call(d2(2), untimed, 900, latency=60_000),
            model_call(d2(3), untimed, 800),
        ]
        calls[0]["usage"]["cache_hit_tokens"] = 50
        calls[2]["usage"]["cache_hit_tokens"] = 800
        calls[5]["usage"]["cache_hit_tokens"] = 0
        with tempfile.TemporaryDirectory() as d:
            context = [agent_action(d2(1), chat, "bridge", "elsewhere.digest", chars=125),
                       agent_action(d2(1), chat, "bridge", "board.context", chars=250),
                       agent_action(d2(1), other_chat, "bridge", "elsewhere.digest", "skipped", "setting_off"),
                       agent_action(d2(1), tied, "bridge", "board.context", chars="bad")]
            write_fixture(d, fixture={"turns/2026-11-21.jsonl": turns + context, "models/fixture.jsonl": calls})
            p = run_cli(d, "build")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            rows = query(d, "select * from marts.mart_turn_start_context")
        self.assertEqual({r["turn_date"] for r in rows}, {TODAY})
        self.assertEqual(sum(r["turns"] for r in rows), len(turns) - 1)
        by_key = {(r["entry"], r["role"], r["provider"], r["model"]): r for r in rows}
        measured = by_key["telegram", None, "deepseek", "local-test"]
        self.assertEqual((measured["turns"], measured["measured_turns"], measured["source"]),
                         (5, 3, "gateway_partial"))
        self.assertEqual((measured["input_tokens_p50"], measured["input_tokens_p90"]), (200, 280))
        self.assertEqual((measured["feed_chars_per_turn"], measured["open_loops_chars_per_turn"]), (25, 50))
        fallback = by_key["telegram", None, "codex", None]
        self.assertEqual((fallback["feed_chars_per_turn"], fallback["open_loops_chars_per_turn"]), (125, 250))
        self.assertEqual(measured["cache_read_measured_turns"], 2)
        self.assertAlmostEqual(measured["cache_read_share"], 50 / 400)
        for role, tokens in (("dev", 450), ("review", 650)):
            row = by_key["dev_job", role, "local", "local-test"]
            self.assertEqual((row["measured_turns"], row["input_tokens_p50"]), (2, tokens))
            self.assertEqual(by_key["dev_job", role, "local", None]["source"], "gateway_unavailable")
            legacy = by_key["dev_job", role, "local", "legacy-shared"]
            self.assertEqual((legacy["measured_turns"], legacy["source"]), (0, "gateway_unavailable"))
            self.assertIsNone(legacy["input_tokens_p50"])
        self.assertEqual(by_key["scheduled", None, "local", None]["source"], "gateway_unavailable")
        self.assertEqual(by_key["mail", None, "local", None]["source"], "gateway_unavailable")
        for key in (("telegram", None, "codex", None), ("scheduled", None, "claude", "claude-test")):
            row = by_key[key]
            self.assertEqual((row["measured_turns"], row["source"]), (0, "cli_turn_only"))
            for column in ("input_tokens_p50", "input_tokens_p90", "cache_read_share"):
                self.assertIsNone(row[column])


WORKLOAD_FIXTURE = {
    "turns/2026-11-21.jsonl": [
        turn(d2(1), "t_0000000000000001", "scheduled", "claude", task_id="abc123", model="claude-test",
             wall=1000, queue_ms=200, slot_wait_ms=50, usage=usage(10, 2)),
        turn(d2(2), "t_0000000000000002", "scheduled", "claude", task_id="abc123", model="claude-test",
             wall=3000, usage=usage(27, 6, 2, 1)),
        turn(d2(3), LOOKUP, "telegram", "local", model="local-test", outcome="error", wall=4000,
             usage=usage(9000, 9000), queue_ms=300),
        action(d2(4), LOOKUP, "bridge.fallback", writer="agent", automatic=True),
        turn(d2(4), LOOKUP, "telegram", "codex", model="codex-test", fallback=True, resumed=False,
             wall=2000, usage=usage(55, 6, 5, None)),
        turn(d2(5), "t_0000000000000004", "telegram", "codex", wall=2000, usage=usage(35, 4), session_id="s-old"),
        turn(d2(6), "t_0000000000000005", "telegram", "codex", resumed=True, usage=usage(350, 40),
             session_id="s-old"),
        turn(d2(10), JOB_TRACE, "dev_job", "claude", job_id="job123", role="dev", wall=20000,
             usage=usage(100, 10, 40, 5)),
        turn(d2(11), JOB_TRACE, "dev_job", "claude", job_id="job123", role="review", wall=10000,
             usage=usage(200, 20, 0, 5)),
        turn(d2(12), JOB_TRACE, "dev_job", "codex", job_id="job123", role="review", resumed=True,
             usage=usage(400, 51)),
        turn(d2(13), JOB_TRACE, "dev_job", "claude", job_id="job123", role="sync", wall=10000,
             usage=usage(50, 5, 10)),
        action(d2(14), JOB_TRACE, "dev_job.check", writer="agent", duration_ms=38000, job_id="job123"),
        action(d2(15), JOB_TRACE, "dev_job.timing", writer="agent", status="done", job_id="job123",
               queue_ms=30000, duration_ms=300000),
        turn(d2(16), LOCAL_JOB, "dev_job", "local", job_id="job456", role="dev", wall=1000, usage=usage(999, 999)),
        turn(d2(17), LOCAL_JOB, "dev_job", "local", job_id="job456", role="review", wall=2000, usage=usage(999, 999)),
        action(d2(18), "t_0000000000000008", "dev_job.timing", writer="agent", status="cancelled",
               job_id="job789", queue_ms=1000, duration_ms=0),
        turn(d2(19), "t_0000000000000009", "telegram", "local", model="local-test",
             outcome="error", usage=usage(9000, 9000)),
        turn(d2(20), "t_0000000000000010", "eval", "local", outcome="error"),
        turn(d2(21), "t_0000000000000011", "peer_mail", "claude"),
        turn(d2(22), "t_0000000000000012", "mail", "claude"),
        action(d2(23), None, "site_ladder.forget", outcome="noop"),
        action(d2(24), None, "mailchat.set"),
        action(d2(25), None, "peer.fallback", outcome="refused"),
        action(d2(26), None, "bridge.gpu_idle_notice", outcome="skipped"),
        turn(d2(27), "t_0000000000000013", "telegram", "codex", model="codex-test", outcome="limited"),
        turn(d2(27), "t_0000000000000013", "telegram", "local", model="local-test", fallback=True),
        action(d2(28), "t_0000000000000014", "bridge.fallback", writer="agent", automatic=False),
        turn(d2(29), "t_0000000000000014", "telegram", "local", model="local-test", fallback=True),
        turn(d2(30), "t_0000000000000015", "dev_job", "claude", job_id="job-old", role="dev"),
        agent_action(d2(31), SCHEDULE_REFUSAL, "bridge", "bridge.scheduled", "refused", "agent_unavailable",
                     task_id="abc123"),
    ],
    "actions/2026-11-21.jsonl": [
        action(d2(20), None, "browser.full_browser"),
        action(d2(20), None, "laptop_browser.call"),
        action(d2(20), None, "gpu.stop", outcome="noop"),
        action(d2(20), None, "gateway.secret"),
        action(d2(20), None, "mail.card_resume", outcome="failed"),
        action(d2(20), None, "turn.verify_job"),
    ],
    "tools/2026-11-21.jsonl": [
        dict(tool(d2(11), JOB_TRACE, "Bash"), duration_ms=8100),
        dict(tool(d2(11), JOB_TRACE, "Read", kind="file", outcome="denied", reason="permission"), duration_ms=None),
        dict(tool(d2(3), LOOKUP, "lookup", kind="mcp"), duration_ms=200),
    ],
    "models/2026-11-21.jsonl": [
        model_call(d2(3), LOOKUP, 100, 9, 1100, cost_usd=0.1, ttft_ms=500),
        model_call(d2(3), LOOKUP, 210, 11, 1900, cost_usd=0.2),
        model_call(d2(3), LOOKUP, outcome="refused", reason="budget"),
        model_call(d2(16), LOCAL_JOB, 10, 3, 500),
        model_call(d2(17), LOCAL_JOB, 10, 4, 1000),
        model_call(d2(20), "t_0000000000000010", outcome="refused", reason="budget"),
        model_call(d2(20), JOB_TRACE, 777, 777, 7000),  # same ID, but no local call on this job
        model_call(d2(20), "t_0000000000000099", 555, 555),
        model_call(d2(20), "invalid-id", 555, 555),
        model_call(d2(20), None, outcome="error", reason="timeout"),
        dict(model_call(d2(20), LOOKUP, 555, 555), type="action", action="gateway.egress"),
        model_call("2026-11-21Tnot-a-time", LOOKUP, 555, 555),
        model_call(d2(20), LOOKUP, 555, 555, outcome=None),
    ],
    "models/2026-11-20.jsonl": [],
}


@unittest.skipUnless(HAVE_DUCKDB, "trace analytics venv not installed (agentctl traces install)")
class WorkloadQueriesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.base = pathlib.Path(cls.tmp.name)
        write_fixture(cls.base, fixture=WORKLOAD_FIXTURE)
        build = run_cli(cls.base, "build")
        if build.returncode or "WARN=0" not in build.stdout:
            raise AssertionError(build.stdout + build.stderr)
        doc = (ROOT / "docs/setup/traces.md").read_text().split("### Tokens and latency by workload")[1]
        cls.examples = re.findall(r'agentctl traces sql --json "\n([^"]+)"', doc)

    def example(self, sql):
        p = run_cli(self.base, "sql", "--json", sql)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_per_run_and_cohort_queries(self):
        runs = {r["trace_id"]: r for r in self.example(self.examples[0])}
        run = runs[LOOKUP]
        self.assertEqual((run["turn_count"], run["model_calls"], run["model_refusals"]), (2, 3, 1))
        self.assertEqual((run["processed_input_tokens"], run["output_tokens"], run["cache_read_tokens"]), (365, 26, 5))
        self.assertEqual((run["providers"], run["models"], run["gateway_aliases"]),
                         ("codex,local", "codex-test,local-test", "local-test"))
        self.assertEqual((run["starting_provider"], run["starting_model"], run["fallback_kind"]),
                         ("local", "local-test", "automatic"))
        self.assertEqual(run["outcome"], "ok")
        self.assertEqual(run["usage_records_expected"], 3)
        refused = runs[SCHEDULE_REFUSAL]
        self.assertEqual((refused["workload"], refused["task_id"], refused["outcome"], refused["run_completed"]),
                         ("scheduled", "abc123", "refused", False))
        self.assertEqual((refused["turn_count"], refused["usage_records_expected"], refused["actions_refused"]),
                         (0, 0, 1))
        for field in ("starting_provider", "starting_model", "processed_input_tokens", "output_tokens"):
            self.assertIsNone(refused[field], field)
        for suffix in ("4", "5", "9"):
            self.assertIsNone(runs["t_000000000000000" + suffix]["processed_input_tokens"])
        raw = query(self.base, "select reported_input_tokens, resumed from staging.stg_turns "
                                "where session_id = 's-old' order by event_at")
        self.assertEqual(raw, [{"reported_input_tokens": 35, "resumed": None},
                               {"reported_input_tokens": 350, "resumed": True}])

        groups = self.example(self.examples[1])
        cohorts = {r["cohort"]: r for r in groups if r["starting_provider"] is not None
                   and r["cohort"] in ("scheduled_simple", "telegram_lookup")}
        [refusal_group] = [r for r in groups if r["cohort"] == "scheduled_simple" and r["starting_provider"] is None]
        self.assertEqual((refusal_group["runs"], refusal_group["known_outcomes"], refusal_group["refused_runs"],
                          refusal_group["completion_rate"]), (1, 1, 1, 0.0))
        self.assertEqual((refusal_group["input_n"], refusal_group["output_n"], refusal_group["wall_n"],
                          refusal_group["queue_n"]), (0, 0, 0, 0))
        self.assertIsNone(refusal_group["turn_wall_ms_p50_p95"])
        self.assertEqual(cohorts["scheduled_simple"]["input_p50_p95"], [20.0, 29.0])
        out_p50, out_p95 = cohorts["scheduled_simple"]["output_p50_p95"]
        self.assertEqual(out_p50, 4.0)
        self.assertAlmostEqual(out_p95, 5.8)
        self.assertEqual(cohorts["scheduled_simple"]["turn_wall_ms_p50_p95"], [2000.0, 2900.0])
        self.assertEqual(cohorts["telegram_lookup"]["automatic_fallback_runs"], 1)
        self.assertEqual(cohorts["telegram_lookup"]["refused_runs"], 1)
        self.assertEqual(cohorts["telegram_lookup"]["completed"], 1)
        self.assertEqual(sum(r["input_n"] for r in groups if r["cohort"] == "telegram"), 0)

    def test_provider_comparison_keeps_start_and_outcome_denominators(self):
        # Treat the labeled lookup as part of the baseline so both local starts share a cohort.
        rows = self.example(self.examples[1].replace(LOOKUP, "unlabeled"))
        by_start = {(r["cohort"], r["run_kind"], r["starting_provider"], r["starting_model"]): r for r in rows}
        local = by_start["telegram", "initial", "local", "local-test"]
        self.assertEqual((local["runs"], local["automatic_fallback_runs"], local["automatic_fallback_rate"]),
                         (2, 1, 0.5))
        self.assertEqual((local["completed"], local["known_outcomes"], local["completion_rate"]), (1, 2, 0.5))
        reverse = by_start["telegram", "initial", "codex", "codex-test"]
        self.assertEqual((reverse["runs"], reverse["automatic_fallback_runs"], reverse["completed"]), (1, 1, 1))
        manual = by_start["telegram", "manual_continuation", "local", "local-test"]
        self.assertEqual((manual["runs"], manual["automatic_fallback_runs"]), (1, 0))
        self.assertEqual(by_start["telegram", "initial", "codex", None]["runs"], 2)
        dev = by_start["dev_job", "initial", "claude", None]
        self.assertEqual((dev["runs"], dev["completed"], dev["known_outcomes"], dev["unknown_outcomes"],
                          dev["completion_rate"]), (2, 1, 1, 1, 1.0))
        unknown = by_start["dev_job", "initial", "local", None]
        self.assertEqual((unknown["completed"], unknown["known_outcomes"], unknown["completion_rate"]), (0, 0, None))
        cancelled = by_start["dev_job", "initial", None, None]
        self.assertEqual((cancelled["runs"], cancelled["known_outcomes"], cancelled["completion_rate"]), (1, 1, 0.0))

    def test_dev_job_phase_and_slowest_queries(self):
        phases = {r["phase"]: r for r in self.example(self.examples[2])}
        self.assertEqual(set(phases), {"all", "dev", "review", "sync"})
        self.assertEqual([phases[p]["processed_input_tokens"] for p in ("all", "dev", "review", "sync")],
                         [410, 145, 205, 60])
        self.assertEqual((phases["all"]["turns"], phases["all"]["observed_total_tokens"]), (4, 445))
        self.assertEqual((phases["all"]["usage_records_expected"], phases["all"]["input_records_measured"]), (4, 3))
        local = {r["phase"]: r for r in self.example(self.examples[2].replace("job123", "job456"))}
        self.assertEqual((local["all"]["turns"], local["all"]["gateway_calls"], local["all"]["observed_total_tokens"]),
                         (2, 2, 27))
        self.assertEqual(local["unattributed_gateway"]["observed_total_tokens"], 27)
        self.assertIsNone(local["dev"]["observed_total_tokens"])
        [cancelled] = self.example(self.examples[2].replace("job123", "job789"))
        self.assertEqual((cancelled["turns"], cancelled["observed_total_tokens"]), (0, None))

        slow = self.example(self.examples[3])
        self.assertEqual((slow[0]["job_id"], slow[0]["queue_ms"], slow[0]["job_execution_ms"]),
                         ("job123", 30000, 300000))
        stages = self.example(self.examples[4])
        self.assertEqual((stages[0]["name"], stages[1]["name"], stages[1]["duration_ms"]),
                         ("dev_job.timing", "dev_job.check", 38000))
        self.assertIn(("tool", "Bash", 8100), [(r["stage"], r["name"], r["duration_ms"]) for r in stages])
        lookup = self.example(self.examples[4].replace(JOB_TRACE, LOOKUP))
        self.assertIn(("model", "local-test", 1900), [(r["stage"], r["model"], r["duration_ms"]) for r in lookup])
        self.assertEqual((lookup[-1]["outcome"], lookup[-1]["reason"], lookup[-1]["duration_ms"]),
                         ("refused", "budget", None))

    def test_report_and_unmatched_calls(self):
        p = run_cli(self.base, "report", "--no-build", "--json", "--today", TODAY)
        self.assertEqual(p.returncode, 0, p.stderr)
        report = json.loads(p.stdout)
        self.assertEqual((report["turns"], report["dev_job_traces"], report["telegram_traces"]), (20, 4, 6))
        self.assertEqual((report["processed_input_tokens"], report["output_tokens"]), (835, 76))
        self.assertEqual((report["gateway"]["calls"], report["gateway"]["unmatched_calls"],
                          report["gateway"]["refusals"], report["gateway"]["priced_calls"]), (10, 3, 2, 2))
        self.assertAlmostEqual(report["gateway"]["priced_cost_usd"], 0.3)
        unmatched = self.example(self.examples[5])
        self.assertEqual(sum(r["calls"] for r in unmatched), 3)
        groups = {r["workload"]: r for r in report["workloads"]}
        self.assertEqual((groups["telegram"]["runs"], groups["telegram"]["input_runs"],
                          groups["telegram"]["runs_missing_gateway"]), (6, 1, 3))
        self.assertEqual((groups["telegram"]["automatic_fallback_runs"], groups["telegram"]["manual_continuations"]),
                         (2, 1))
        dev = groups["dev_job"]
        self.assertEqual((dev["runs"], dev["completed"], dev["known_outcomes"], dev["unknown_outcomes"],
                          dev["completion_rate"]), (4, 1, 2, 2, 0.5))
        scheduled = groups["scheduled"]
        self.assertEqual(report["scheduled_traces"], 3)
        self.assertEqual((scheduled["runs"], scheduled["known_outcomes"], scheduled["unknown_outcomes"],
                          scheduled["completed"], scheduled["runs_with_refusals"]), (3, 3, 0, 2, 1))
        self.assertAlmostEqual(scheduled["completion_rate"], 2 / 3)
        self.assertEqual((scheduled["input_runs"], scheduled["timed_runs"]), (2, 2))
        self.assertEqual((scheduled["input_p50"], scheduled["input_p95"]), (20.0, 29.0))


class FixtureSanityTest(unittest.TestCase):
    def test_fixture_dates_match_file_names(self):
        for rel, events in FIXTURE.items():
            day = pathlib.Path(rel).stem
            for e in events:
                with self.subTest(rel=rel):
                    self.assertEqual(e["ts"][:10], day)
                    datetime.datetime.fromisoformat(e["ts"])


if __name__ == "__main__":
    unittest.main()


STG_ACTIONS = ROOT / "host/analytics/models/02_stg_actions.sql"
# The root tools' families: they reach the warehouse only from the root-owned actions/.
ROOT_FAMILIES = {"email", "mail", "drive", "calendar", "app", "repo", "turn", "homeline", "github",
                 "browser", "laptop_browser", "gpu", "gateway", "power", "routes", "idle"}


def family_list(name):
    """The quoted names in stg_actions' `in (...)` list marked with the comment `-- <name>`."""
    text = STG_ACTIONS.read_text()
    m = re.search(r"in \(\s*--\s*" + name + r"\n([^)]*)\)", text) or re.search(
        r"in \(([^)]*)\)\s*--\s*" + name + r"\n", text)
    return set(re.findall(r"'([a-z_]+)'", m.group(1)))


class ActionFamiliesTest(unittest.TestCase):
    """stg_actions' allowlist for turns/ matches the actions the agent-side code writes there."""

    def written_families(self):
        found = {}
        call = re.compile(r"write_action\(\s*\"[^\"]+\",\s*f?\"([a-z_]+)\.")
        shell = re.compile(r"(?:tracing\.py\"? action \S+|backup_action) ([a-z_]+)\.")
        for p in [*ROOT.glob("host/lib/**/*.py"), *ROOT.glob("host/bin/*"), *ROOT.glob("host/lib/git-hooks/*"),
                  ROOT / "host/lib/memory-backup.sh"]:
            if p.is_file() and "rootlib" not in p.parts:
                text = p.read_text(errors="replace")
                for fam in call.findall(text) + shell.findall(text):
                    found.setdefault(fam, p.name)
        return found

    def test_every_agent_family_is_allowed_and_no_root_family_is(self):
        allowed, written = family_list("agent action families"), self.written_families()
        self.assertTrue({"tg", "tasks", "bridge", "chat", "decision", "pr_sync", "git"} <= set(written), written)
        self.assertEqual(set(written) - allowed, set(), "an agent action family stg_actions would drop")
        self.assertEqual(allowed - set(written), set(), "an allowed family nothing writes")
        self.assertEqual(allowed & ROOT_FAMILIES, set())
        self.assertLessEqual(family_list("agent request families"), allowed)

    def test_the_families_are_documented(self):
        doc = (ROOT / "docs/architecture/tracing.md").read_text()
        for fam in sorted(family_list("agent action families") | ROOT_FAMILIES):
            self.assertIn(f"`{fam}.", doc, fam)


class GatewayProvidersTest(unittest.TestCase):
    """Every `provider in (...)` list in the models names exactly the providers that run on the model gateway
    (USES_MODEL_GATEWAY=1): their usage comes from the gateway's model_call events (fct_usage)."""

    def test_every_list_matches_the_providers(self):
        declared = {p.parent.name for p in (ROOT / "host/providers").glob("*/provider.sh")
                    if re.search(r"^USES_MODEL_GATEWAY=1$", p.read_text(), re.M)}
        lists = [(f.name, set(re.findall(r"'([a-z0-9_-]+)'", body)))
                 for f in sorted((ROOT / "host/analytics/models").glob("*.sql"))
                 for body in re.findall(r"\bprovider (?:not )?in \(([^)]*)\)", ta.strip_comments(f.read_text()))]
        self.assertGreaterEqual(len(lists), 10)
        for name, listed in lists:
            self.assertEqual(listed, declared, name)


class CiWeekTraceTest(unittest.TestCase):
    def test_success_and_build_and_query_failures_are_traced(self):
        trace_id = "t_0123456789abcdef"
        args = ["ci-week", "2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z"]
        with tempfile.TemporaryDirectory() as base, mock.patch.dict(os.environ, {"RA_TRACES": base,
                                            "RA_TRACE_ID": trace_id}), mock.patch.object(ta, "need_duckdb"), \
                mock.patch.object(ta, "build", side_effect=[(True, 0, ""), (False, 0, "build error"), (True, 0, "")]), \
                mock.patch.object(ta, "ci_week_metrics", side_effect=[{}, OSError("query details")]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual([ta.main(args) for _ in range(3)], [0, 1, 1])
            (p,) = (pathlib.Path(base) / "turns").glob("*.jsonl")
            events = [json.loads(line) for line in p.read_text().splitlines()]
        self.assertEqual([(e["action"], e["trace_id"], e["outcome"], e["reason"]) for e in events],
                         [("ci.week", trace_id, "ok", None), ("ci.week", trace_id, "error", "build_failed"),
                          ("ci.week", trace_id, "error", "query_failed")])


@unittest.skipUnless(HAVE_DUCKDB, "trace analytics venv not installed (agentctl traces install)")
class CiModelsTest(unittest.TestCase):
    def test_reruns_duplicates_windows_and_weekly_rankings(self):
        from test_ci_results import CASE, FIXTURE_ERROR, summary
        from devjobs.ci_results import parse_summary

        now = datetime.datetime.now(datetime.timezone.utc)
        yesterday = now - datetime.timedelta(days=1)
        older = now - datetime.timedelta(days=10)

        def run(ts, conclusion, attempt, *, source="github", run_id=50, base_sha="b" * 40, tests=None):
            stamp = ts.isoformat().replace("+00:00", "Z")
            meta = {"source": source, "repo": "owner/repo", "pr": 12, "pr_numbers": [12], "head_sha": "a" * 40,
                    "base_sha": base_sha if source == "host" else None, "workflow": "validate", "job": "validate",
                    "run_id": run_id if source == "github" else None, "attempt": attempt if source == "github" else None,
                    "conclusion": conclusion, "summary_status": "ok" if tests else "summary_missing",
                    "tests": parse_summary(json.dumps(tests).encode()) if tests else None}
            if source == "github":
                meta["completed_at"] = stamp
            return {"v": 1, "type": "action", "writer": "agent", "action": "ci.run", "outcome": "ok",
                    "trace_id": tracing.new_trace_id(), "ts": stamp, "meta": meta}

        failed = run(yesterday, "failure", 1, tests=summary([CASE], [FIXTURE_ERROR]))
        events = [failed, run(yesterday, "failure", 1),  # redelivery without the artifact
                  run(yesterday, "success", 2, tests=dict(summary(), v=2, passed_tests=[CASE])),
                  run(yesterday, "failure", 1, run_id=51, tests=summary([CASE])),
                  run(yesterday, "failure", 1, source="host", tests=summary([CASE])),
                  run(yesterday + datetime.timedelta(seconds=1), "success", 1, source="host", base_sha="c" * 40,
                      tests=summary()),
                  run(older, "failure", 1, run_id=52, tests=summary([CASE]))]
        exclusions = {"test_m.T.test_skip": {"skipped": 1}, "test_m.T.test_expected": {"expected_failures": 1},
                      "test_m.T.test_legacy": {"passed": 1}}
        for run_id, (case, outcome) in enumerate(exclusions.items(), 60):
            timing = {"durations": {case: 5.0}, "slowest": [{"id": case, "s": 5.0}]}
            before = dict(summary([case]), **timing)
            after = dict(summary(), **timing)
            if case != "test_m.T.test_legacy":
                after.update(v=2, passed=0, passed_tests=[])
            after.update(outcome)
            events.extend([run(older, "failure", 1, run_id=run_id, tests=before),
                           run(older, "success", 2, run_id=run_id, tests=after)])
        fixture = {}
        for event in events:
            fixture.setdefault(f"turns/{event['ts'][:10]}.jsonl", []).append(event)
        with tempfile.TemporaryDirectory() as base:
            write_fixture(base, fixture=fixture)
            week = run_cli(base, "ci-week", (now - datetime.timedelta(days=7)).isoformat(), now.isoformat())
            self.assertEqual(week.returncode, 0, week.stderr)
            flags = query(base, "select test_id, flaky from marts.fct_ci_tests where failed and "
                                "test_id in ('test_m.T.test_expected', 'test_m.T.test_skip', 'test_m.T.test_legacy') "
                                "order by test_id")
            self.assertEqual(flags, [{"test_id": "test_m.T.test_expected", "flaky": False},
                                     {"test_id": "test_m.T.test_legacy", "flaky": None},
                                     {"test_id": "test_m.T.test_skip", "flaky": False}])
            metrics = json.loads(week.stdout)
            self.assertEqual(metrics["counts"], [{"source": "github", "runs": 3, "failed": 2, "flaky": 1},
                                                 {"source": "host", "runs": 2, "failed": 1, "flaky": 0}])
            self.assertEqual(metrics["failing"], [{"test_id": CASE, "failures": 3},
                                                  {"test_id": FIXTURE_ERROR, "failures": 1}])
            self.assertEqual(metrics["slowest"], [{"test_id": CASE, "seconds": 3.0}])
            rows = query(base, "select days, failures, flaky_count, p50_s, max_s from marts.mart_ci_tests "
                               f"where source = 'github' and test_id = '{CASE}' order by days")
            self.assertEqual(rows, [{"days": 7, "failures": 2, "flaky_count": 1, "p50_s": 3.0, "max_s": 3.0},
                                    {"days": 30, "failures": 3, "flaky_count": 1, "p50_s": 3.0, "max_s": 3.0}])

    def test_large_test_lists_build_in_the_default_memory(self):
        # Each ci.run carries every test id and duration (~0.5 MB here, like the real ones). Parsing that meta
        # per key, sorting it in the dedupe window or copying the lists into every test row took >256 MB.
        cases = [f"test_big.T.test_case_{i:05d}" for i in range(9000)]
        stamp = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).isoformat()
        stamp = stamp.replace("+00:00", "Z")
        tests = {"v": 2, "ran": len(cases), "passed": len(cases), "failed": [], "errors": [], "skipped": 0,
                 "duration_s": 9.0, "passed_tests": cases, "durations": {c: 0.001 for c in cases},
                 "slowest": [{"id": cases[0], "s": 0.001}]}
        runs = 30
        events = [{"v": 1, "type": "action", "action": "ci.run", "outcome": "ok", "trace_id": tracing.new_trace_id(),
                   "ts": stamp, "meta": {"source": "host", "repo": "owner/repo", "pr": n, "head_sha": f"{n:040x}",
                                         "base_sha": "b" * 40, "workflow": "validate", "job": "validate",
                                         "conclusion": "success", "summary_status": "ok", "tests": tests}}
                  for n in range(runs)]
        with tempfile.TemporaryDirectory() as base:
            write_fixture(base, fixture={f"turns/{stamp[:10]}.jsonl": events})
            self.assertGreater((pathlib.Path(base) / f"turns/{stamp[:10]}.jsonl").stat().st_size, 15_000_000)
            env = dict(os.environ)
            env.pop("RA_DUCKDB_MEMORY", None)
            with mock.patch.dict(os.environ, env, clear=True):
                built = run_cli(base, "build")
            self.assertEqual(built.returncode, 0, built.stdout[-3000:] + built.stderr[-3000:])
            self.assertEqual(query(base, "select count(*) as n, count(slowest) as timed from marts.mart_ci_runs"),
                             [{"n": runs, "timed": runs}])
            columns = {r["column_name"] for r in query(base, "select column_name from information_schema.columns "
                                                              "where table_name = 'mart_ci_runs'")}
            self.assertFalse(columns & {"passed_tests", "failed_tests", "errored_tests", "test_durations"}, columns)
            self.assertEqual(query(base, "select count(*) as n, count_if(duration_s is not null) as timed "
                                         "from marts.fct_ci_tests"), [{"n": runs * len(cases), "timed": runs * len(cases)}])
            self.assertEqual(query(base, "select count(meta) as kept from staging.stg_actions where action = 'ci.run'"),
                             [{"kept": 0}])


# In the build child's place: connect_build, a query that spills, then the next model on the same database.
SPILL_THEN_NEXT_MODEL = r"""
import runpy, sys
ta = runpy.run_path(sys.argv[1])
con = ta["connect_build"]()
temp = con.execute("select current_setting('temp_directory')").fetchone()[0]
print("temp", temp)
con.execute("SET memory_limit = '32MB'")
con.execute("create table t as select i, md5(i::varchar) as s from range(2000000) r(i) order by s")
con.execute("create or replace table u as select count(*) from t").fetchall()
print("next model ok")
"""


class SelectTest(unittest.TestCase):
    def test_models_run_in_file_order(self):
        names = list(ta.model_files())
        self.assertEqual(names[:4], ["stg_turns", "stg_actions", "stg_tool_calls", "stg_model_calls"])
        self.assertEqual(len(names), 17)
        self.assertEqual(ta.selected_models(ta.model_files()), names)
        for name, path in ta.model_files().items():
            with self.subTest(name=name):
                sql = ta.strip_comments(path.read_text())
                (table,) = re.findall(r"create or replace table (\S+) as", sql)
                self.assertIn(table, (f"staging.{name}", f"marts.{name}"))
                for dep in set(ta.TABLE_REF.findall(sql)) - {name}:
                    self.assertLess(names.index(dep), names.index(name), f"{name} reads {dep} before it is built")

    def test_a_selected_model_builds_with_what_it_reads(self):
        self.assertEqual(ta.selected_models(ta.model_files(), "mart_ci_tests"),
                         ["mart_ci_runs", "fct_ci_tests", "mart_ci_tests"])
        self.assertEqual(ta.selected_models(ta.model_files(), "stg_turns"), ["stg_turns"])

    def test_every_check_belongs_to_a_model(self):
        names = {p.name for p in ta.MODELS.glob("*.sql")}
        checks = sorted(p.name for p in ta.CHECKS.glob("*.sql"))
        self.assertEqual(len(checks), 11)
        for name in checks:
            self.assertIn(name, names)


@unittest.skipUnless(HAVE_DUCKDB, "trace analytics venv not installed (agentctl traces install)")
class ConnectionTest(unittest.TestCase):
    def test_temp_directory_is_set_once_and_a_spill_does_not_break_the_next_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, "warehouse").mkdir()  # build() makes it
            p = subprocess.run([str(ta.venv_dir() / "bin/python"), "-I", "-c", SPILL_THEN_NEXT_MODEL, str(SCRIPT)],
                               env=dict(os.environ, RA_TRACES=tmp), capture_output=True, text=True, timeout=300)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        self.assertIn(f"temp {tmp}/warehouse/warehouse.duckdb.tmp", p.stdout)
        self.assertIn("next model ok", p.stdout)


# Runs run_build in the venv's python with CHECKS pointing at a test directory.
BUILD_WITH_CHECKS = r"""
import pathlib, runpy, sys
ta = runpy.run_path(sys.argv[1])
ta["run_build"].__globals__["CHECKS"] = pathlib.Path(sys.argv[2])
sys.exit(ta["run_build"]("UTC", sys.argv[3] or None))
"""


@unittest.skipUnless(HAVE_DUCKDB, "trace analytics venv not installed (agentctl traces install)")
class ChecksTest(unittest.TestCase):
    def build(self, checks, select="stg_turns", models=None):
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp, "checks")
            d.mkdir()
            pathlib.Path(tmp, "warehouse").mkdir()  # build() makes it
            for name, sql in checks.items():
                (d / name).write_text(sql)
            return subprocess.run([str(ta.venv_dir() / "bin/python"), "-I", "-c", BUILD_WITH_CHECKS, str(SCRIPT),
                                   str(d), select], env=dict(os.environ, RA_TRACES=tmp), capture_output=True,
                                  text=True, timeout=300)

    def test_a_failing_error_check_fails_the_build_and_a_warn_check_only_warns(self):
        warn = "select 'w' as check_name, 'warn' as severity, 2 as failures union all select 'ok', 'error', 0"
        p = self.build({"01_stg_turns.sql": warn})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("WARN w: 2 failing", p.stdout)
        self.assertIn("Done. PASS=1 WARN=1 ERROR=0 TOTAL=2", p.stdout)
        p = self.build({"01_stg_turns.sql": warn + " union all select 'e', 'error', 1"})
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("FAIL e: 1 failing", p.stdout)
        self.assertIn("Done. PASS=1 WARN=1 ERROR=1 TOTAL=3", p.stdout)

    def test_the_real_checks_pass_on_an_empty_warehouse(self):
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, "warehouse").mkdir()  # build() makes it
            p = subprocess.run([str(ta.venv_dir() / "bin/python"), "-I", "-c", BUILD_WITH_CHECKS, str(SCRIPT),
                                str(ta.CHECKS), ""], env=dict(os.environ, RA_TRACES=tmp), capture_output=True,
                               text=True, timeout=300)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("Done. PASS=51 WARN=0 ERROR=0 TOTAL=51", p.stdout)


GOLDEN = ROOT / "tests/fixtures/trace_analytics"
# Every staging and mart table of a built warehouse, normalized for JSON: UTC times, rows sorted.
DUMP = r"""
import datetime, decimal, json, sys, duckdb
con = duckdb.connect(sys.argv[1], read_only=True)
con.execute("set TimeZone = 'UTC'")
def norm(v):
    if isinstance(v, datetime.datetime):
        return v.astimezone(datetime.timezone.utc).isoformat() if v.tzinfo else v.isoformat()
    if isinstance(v, (datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, datetime.timedelta):
        return v.total_seconds()
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, dict):
        return {str(k): norm(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [norm(x) for x in v]
    return v
tables = {}
for schema, name in con.execute(
        "select table_schema, table_name from information_schema.tables where table_schema in ('staging', 'marts') "
        "order by 1, 2").fetchall():
    cols = con.execute("select column_name, data_type from information_schema.columns where table_schema = ? and "
                       "table_name = ? order by ordinal_position", [schema, name]).fetchall()
    rows = [norm(list(r)) for r in con.execute(f"select * from {schema}.{name}").fetchall()]
    rows.sort(key=lambda r: json.dumps(r, sort_keys=True, default=str))
    tables[f"{schema}.{name}"] = {"columns": [list(c) for c in cols], "rows": rows}
print(json.dumps(tables, default=str))
"""


def close(a, b):
    """Equal, with floats compared to 1e-9 (relative): sums can add up in another order."""
    if isinstance(a, float) or isinstance(b, float):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and \
            abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(close(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(close(a[k], b[k]) for k in a)
    return a == b


def build_lines(tail):
    """{check name: (status, failures)} from the build output: only failing checks are printed."""
    return {m[1]: ("warn" if m[0] == "WARN" else "fail", int(m[2]))
            for m in re.findall(r"^(WARN|FAIL) (\S+(?: \S+)*?): (\d+) failing$", tail, re.M)}


@unittest.skipUnless(HAVE_DUCKDB, "trace analytics venv not installed (agentctl traces install)")
class GoldenTest(unittest.TestCase):
    """Each dataset's tables and checks equal the rows captured from the earlier build of these tables
    (tests/fixtures/trace_analytics/README.md). RA_UPDATE_GOLDEN=1 rewrites them from this build."""

    def build(self, name, expected):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp, "traces")
            shutil.copytree(GOLDEN / name, base)
            with mock.patch.dict(os.environ, {"RA_TRACES": str(base)}), \
                    mock.patch.object(ta.owner_tz, "installed", return_value=expected["owner_timezone"]):
                ok, warnings, tail = ta.build()
            self.assertTrue(ok, tail)
            p = subprocess.run([str(ta.venv_dir() / "bin/python"), "-I", "-c", DUMP, str(base / "warehouse/warehouse.duckdb")],
                               capture_output=True, text=True, check=True)
        return warnings, tail, json.loads(p.stdout)

    def test_every_table_matches_the_captured_rows(self):
        for path in sorted(GOLDEN.glob("*.expected.json")):
            name = path.name.removesuffix(".expected.json")
            with self.subTest(dataset=name):
                expected = json.loads(path.read_text())
                warnings, tail, tables = self.build(name, expected)
                failing = build_lines(tail)
                self.assertIn(f"PASS={len(expected['checks']) - warnings} WARN={warnings} ERROR=0 "
                              f"TOTAL={len(expected['checks'])}", tail)
                if os.environ.get("RA_UPDATE_GOLDEN"):
                    expected.update(warnings=warnings, tables=tables, checks={
                        c: {"status": failing.get(c, ("pass", 0))[0], "failures": failing.get(c, ("pass", 0))[1]}
                        for c in expected["checks"]})
                    write_golden(path, expected)
                    continue
                self.assertEqual(warnings, expected["warnings"])
                self.assertEqual(failing, {c: (v["status"], v["failures"]) for c, v in expected["checks"].items()
                                           if v["status"] != "pass"})
                self.assertEqual(sorted(tables), sorted(expected["tables"]))
                for table, want in expected["tables"].items():
                    got = tables[table]
                    self.assertEqual(got["columns"], want["columns"], table)
                    self.assertEqual(len(got["rows"]), len(want["rows"]), table)
                    for i, (g, w) in enumerate(zip(got["rows"], want["rows"])):
                        self.assertTrue(close(g, w), f"{table} row {i}:\n got {g}\nwant {w}")


def write_golden(path, data):
    """One row per line, so a model change shows as a readable diff."""
    out = ["{", f' "owner_timezone": {json.dumps(data["owner_timezone"])},', f' "warnings": {data["warnings"]},',
           ' "checks": {']
    items = list(data["checks"].items())
    out += [f'  {json.dumps(k)}: {json.dumps(v)}' + ("," if i < len(items) - 1 else "") for i, (k, v) in enumerate(items)]
    out += [" },", ' "tables": {']
    tables = list(data["tables"].items())
    for i, (name, table) in enumerate(tables):
        out.append(f'  {json.dumps(name)}: {{')
        out.append(f'   "columns": {json.dumps(table["columns"])},')
        rows = table["rows"]
        if rows:
            out.append('   "rows": [')
            out += ['    ' + json.dumps(r) + ("," if j < len(rows) - 1 else "") for j, r in enumerate(rows)]
            out.append('   ]')
        else:
            out.append('   "rows": []')
        out.append('  }' + ("," if i < len(tables) - 1 else ""))
    out += [" }", "}"]
    path.write_text("\n".join(out) + "\n")
