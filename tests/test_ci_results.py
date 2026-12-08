"""CI result validation and bridge recording with a fake root reader."""

import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import support  # noqa: F401 (host imports)
from devjobs import ci_results as ci
from tracing import task_report

HEAD = "a" * 40
TRACE = "t_0123456789abcdef"
CASE = "test_m.T.test_both"
FIXTURE_ERROR = "test_m.T.setUpClass"


def summary(failed=(), errors=()):
    return {"v": 1, "started": "2026-12-08T00:01:00.000Z", "python": "3.12.3", "ran": 1,
            "passed": int(not failed), "duration_s": 3.25, "failed": list(failed), "errors": list(errors),
            "skipped": 0, "expected_failures": 0, "unexpected_successes": 0,
            "slowest": [{"id": CASE, "s": 3.0}], "durations": {CASE: 3.0}}


def message(**overrides):
    run = {"run_id": 11, "attempt": 2, "pr_numbers": [7], "head_sha": HEAD, "branch": "agent/change-abc123",
           "head_repo": "owner/repo", "event": "pull_request", "workflow": "validate", "conclusion": "failure",
           "started_at": "2026-12-08T00:00:00Z", "completed_at": "2026-12-08T00:03:00Z"}
    return {"repo": "Owner/Repo", "trace_id": TRACE, "run": dict(run, **overrides)}


class SummaryTest(unittest.TestCase):
    def test_valid_summary_preserves_all_timings_and_fixture_errors(self):
        doc = ci.parse_summary(json.dumps(summary([CASE], [FIXTURE_ERROR])).encode())
        self.assertEqual((doc["ran"], doc["failed_count"], doc["errors_count"]), (1, 1, 1))
        self.assertEqual(doc["durations"], {CASE: 3.0})
        self.assertEqual(doc["errors"], [FIXTURE_ERROR])

    def test_invalid_summary(self):
        bad = [b" " * (ci.MAX_SUMMARY + 1), b"{}", b"{", b"\xff", b"[" * 2000,
               json.dumps(summary()).replace('"v": 1', '"v": 2, "v": 1').encode()]
        for changes in ({"ran": True}, {"extra": "text"}, {"duration_s": float("nan")},
                        {"failed": ["test_m.T.odd/path"]}, {"errors": ["+2 more"]},
                        {"failed": ["test_m.T.test_💥"]}, {"failed": [CASE, CASE]},
                        {"slowest": [{"id": CASE, "s": 0}]}, {"durations": {CASE: -1}}):
            bad.append(json.dumps(dict(summary(), **changes)).encode())
        for raw in bad:
            with self.subTest(raw=raw[:80]):
                self.assertEqual(ci.summary_result(raw), ("summary_invalid", None))

    def test_missing_and_symlink_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            w = pathlib.Path(tmp)
            self.assertEqual(ci.worktree_summary(w), ("summary_missing", None))
            (w / ".build").mkdir()
            (w / "actual.json").write_text(json.dumps(summary()))
            (w / ".build/test-results.json").symlink_to(w / "actual.json")
            self.assertEqual(ci.worktree_summary(w), ("summary_invalid", None))


class ActionsTraceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.traces = pathlib.Path(tmp.name)
        patch = mock.patch.dict(os.environ, {"RA_TRACES": str(self.traces)})
        patch.start()
        self.addCleanup(patch.stop)

    def first(self):
        (path,) = (self.traces / "turns").glob("*.jsonl")
        return json.loads(path.read_text().splitlines()[0])

    def test_records_attempt_and_tests_without_log_content(self):
        root_data = {"summary_status": "ok", "summary": json.dumps(summary([CASE])), "job_status": "ok",
                     "job": {"id": 90, "name": "validate", "conclusion": "failure", "started_at": "2026-12-08T00:01:00Z",
                             "completed_at": "2026-12-08T00:02:00Z"},
                     "step": {"name": "Validate", "started_at": "2026-12-08T00:01:00Z",
                              "completed_at": "2026-12-08T00:01:10Z"}, "log": "Never copy this"}
        reply = subprocess.CompletedProcess([], 0, json.dumps(root_data).encode(), b"secret")
        with mock.patch.object(ci.subprocess, "run", return_value=reply) as call:
            self.assertTrue(ci.record_actions(message()))
        self.assertEqual(call.call_args.kwargs["env"]["RA_TRACE_ID"], TRACE)
        self.assertEqual(call.call_args.args[0][-4:], ["Owner/Repo", "11", "2", HEAD])
        e = self.first()
        self.assertEqual((e["action"], e["trace_id"]), ("ci.run", TRACE))
        m = e["meta"]
        self.assertEqual((m["source"], m["repo"], m["pr"], m["head_sha"], m["dev_job_id"], m["attempt"]),
                         ("github", "owner/repo", 7, HEAD, "abc123", 2))
        self.assertEqual((m["conclusion"], m["failed_step"], m["duration_ms"], m["job_duration_ms"],
                          m["failed_step_duration_ms"]), ("failure", "Validate", 180000, 60000, 10000))
        self.assertEqual(m["tests"]["failed"], [CASE])
        self.assertNotIn("Never copy this", json.dumps(e))

    def test_invalid_summary_is_traced_and_fork_pr_can_be_recovered(self):
        with mock.patch.object(ci, "read_actions", return_value={"summary_status": "ok", "summary": "odd",
                                                                "pr_numbers": [9]}) as read:
            self.assertTrue(ci.record_actions(message(head_repo="other/repo", pr_numbers=[])))
        self.assertEqual(read.call_args.args[-1], "other:agent/change-abc123")
        e = self.first()
        self.assertEqual((e["outcome"], e["reason"], e["meta"]["pr"]), ("error", "summary_invalid", 9))
        self.assertFalse(e["meta"]["dev_job"])
        self.assertIsNone(e["meta"]["tests"])

    def test_refused_message_and_failed_root_read_leave_events(self):
        self.assertTrue(ci.record_actions(message(attempt=True)))
        self.assertEqual(self.first()["outcome"], "refused")
        with mock.patch.object(ci.subprocess, "run", side_effect=subprocess.TimeoutExpired("ra-github", 45)):
            self.assertFalse(ci.record_actions(message(), retry=True))
            self.assertTrue(ci.record_actions(message()))
        (path,) = (self.traces / "turns").glob("*.jsonl")
        self.assertEqual([json.loads(line)["reason"] for line in path.read_text().splitlines()],
                         ["invalid_workflow_run", "summary_read_failed", "summary_read_failed"])


class WeeklyTextTest(unittest.TestCase):
    def test_bold_lines_for_preview_and_email(self):
        lines = task_report.ci_lines({"counts": [{"source": "github", "runs": 5, "failed": 2, "flaky": 1},
                                                {"source": "host", "runs": 1, "failed": 0, "flaky": 0}],
                                      "failing": [{"test_id": CASE, "failures": 2}],
                                      "slowest": [{"test_id": CASE, "seconds": 2.125}]})
        self.assertEqual(task_report.ci_section(lines).splitlines(),
                         ["**CI**", "**Runs** → 6 (GitHub 5, host 1)", "**Failed runs** → 2 (GitHub 2, host 0)",
                          "**Flaky runs** → 1 (GitHub 1, host 0)", f"**Top failing tests** → {CASE} (2)",
                          f"**Slowest tests** → {CASE} (2.12 s)"])
        self.assertIn("<strong>Runs</strong> → 6", task_report.ci_section(lines, as_html=True))
        self.assertIn("&lt;", task_report.ci_section([("Label", "<")], as_html=True))
