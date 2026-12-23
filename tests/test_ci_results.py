"""CI result validation and bridge recording with a fake root reader."""

import io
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
from ra_common.text import untrusted_block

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
        self.assertIsNone(doc["passed_tests"])
        doc = ci.parse_summary(json.dumps(dict(summary(), v=2, passed_tests=[CASE])).encode())
        self.assertEqual(doc["passed_tests"], [CASE])

    def test_invalid_summary(self):
        bad = [b" " * (ci.MAX_SUMMARY + 1), b"{}", b"{", b"\xff", b"[" * 2000,
               json.dumps(summary()).replace('"v": 1', '"v": 2, "v": 1').encode()]
        for changes in ({"ran": True}, {"extra": "text"}, {"duration_s": float("nan")},
                        {"failed": ["test_m.T.odd/path"]}, {"errors": ["+2 more"]},
                        {"failed": ["test_m.T.test_💥"]}, {"failed": [CASE, CASE]},
                        {"slowest": [{"id": CASE, "s": 0}]}, {"durations": {CASE: -1}}, {"v": 2},
                        {"v": 2, "passed_tests": []}, {"v": 2, "passed_tests": [CASE], "failed": [CASE]},
                        {"v": 2, "passed_tests": ["test_m.T.odd/path"]}):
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
        frame = untrusted_block([json.dumps(root_data)], "GitHub data", "validate result")
        reply = subprocess.CompletedProcess([], 0, ("\n".join(frame) + "\n").encode(), b"secret")
        with mock.patch.object(ci.subprocess, "run", return_value=reply) as call:
            self.assertIsNone(ci.record_actions(message()))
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

    def test_failed_nightly_validate_on_main_is_recorded_without_a_pr(self):
        nightly = message(event="schedule", branch="main", default_branch="main", pr_numbers=[])
        data = {"summary_status": "ok", "summary": json.dumps(summary([CASE])), "job_status": "ok",
                "job": {"name": "validate", "conclusion": "failure"}}
        with mock.patch.object(ci, "read_actions", return_value=data) as read:
            self.assertIsNone(ci.record_actions(nightly))
        read.assert_called_once_with("Owner/Repo", nightly["run"], TRACE, None)
        event = self.first()
        meta = event["meta"]
        self.assertEqual((event["action"], meta["source"], meta["branch"], meta["pr"]), ("ci.run", "github", "main", None))
        self.assertEqual((meta["head_sha"], meta["conclusion"], meta["tests"]["failed"]), (HEAD, "failure", [CASE]))

    def test_invalid_summary_is_traced_and_fork_pr_can_be_recovered(self):
        with mock.patch.object(ci, "read_actions", return_value={"summary_status": "ok", "summary": "odd",
                                                                "pr_numbers": [9]}) as read:
            self.assertIsNone(ci.record_actions(message(head_repo="other/repo", pr_numbers=[])))
        self.assertEqual(read.call_args.args[-1], "other/repo:agent/change-abc123")
        e = self.first()
        self.assertEqual((e["outcome"], e["reason"], e["meta"]["pr"]), ("error", "summary_invalid", 9))
        self.assertFalse(e["meta"]["dev_job"])
        self.assertIsNone(e["meta"]["tests"])

    def test_refused_message_and_failed_root_read_leave_events(self):
        self.assertIsNone(ci.record_actions(message(attempt=True)))
        self.assertEqual(self.first()["outcome"], "refused")
        with mock.patch.object(ci.subprocess, "run", side_effect=subprocess.TimeoutExpired("ra-github", 45)):
            self.assertEqual(ci.record_actions(message()), "summary_read_failed")
        (path,) = (self.traces / "turns").glob("*.jsonl")
        self.assertEqual([json.loads(line)["reason"] for line in path.read_text().splitlines()],
                         ["invalid_workflow_run", "summary_read_failed"])

    def test_replays_durable_receipt_after_queue_and_artifact_expire(self):
        body = message()
        key = ci.completion_key(body)
        s3 = mock.Mock()
        s3.get_paginator.return_value.paginate.return_value = [{"Contents": [{"Key": key}]}]
        s3.get_object.return_value = {"Body": io.BytesIO(json.dumps(body).encode())}
        ledger = self.traces / "receipts.json"
        received = ci.utc_time(body["run"]["completed_at"]).timestamp() + 8 * 86400
        with mock.patch.object(ci.time, "time", return_value=received), mock.patch.object(ci, "aws_client", return_value=s3), \
                mock.patch.object(ci, "read_actions", return_value={"summary_status": "summary_missing"}) as read:
            ci.CompletionInbox("activity", ledger).replay()
            restarted = ci.CompletionInbox("activity", ledger)
            restarted.replay()
            self.assertTrue(restarted.collect(body))
        read.assert_called_once()
        s3.get_object.assert_called_once_with(Bucket="activity", Key=key)
        event = self.first()
        self.assertEqual((event["action"], event["trace_id"], event["reason"]), ("ci.run", TRACE, "summary_missing"))
        self.assertEqual(event["meta"]["completed_at"], body["run"]["completed_at"])
        self.assertEqual(event["meta"]["conclusion"], body["run"]["conclusion"])

    def test_throttling_and_transient_read_failures_leave_receipt_for_replay(self):
        refused = subprocess.CompletedProcess([], 3, b'{"reason":"rate_limit"}\n', b"rate limited")
        result = untrusted_block([json.dumps({"summary_status": "ok", "summary": json.dumps(summary())})],
                                 "GitHub data", "validate result")
        completed = subprocess.CompletedProcess([], 0, ("\n".join(result) + "\n").encode(), b"")
        body = message()
        key = ci.completion_key(body)
        s3 = mock.Mock()
        s3.get_paginator.return_value.paginate.return_value = [{"Contents": [{"Key": key}]}]
        s3.get_object.side_effect = lambda **_: {"Body": io.BytesIO(json.dumps(body).encode())}
        ledger = self.traces / "receipts.json"
        inbox = ci.CompletionInbox("activity", ledger)
        timeout = subprocess.TimeoutExpired("ra-github", 45)
        with (mock.patch.object(ci.subprocess, "run", side_effect=[refused] * 2 + [timeout] * 3 + [completed]) as read,
              mock.patch.object(ci, "aws_client", return_value=s3), mock.patch.object(ci.time, "monotonic") as clock):
            clock.return_value = 0
            self.assertFalse(inbox.collect(body))
            for when in (60, 120, 240, 480):
                clock.return_value = when
                inbox.replay()
                self.assertNotIn(key, inbox.done)
            clock.return_value = 959
            inbox.replay()
            self.assertEqual(read.call_count, 5)
            self.assertFalse(ledger.exists())
            clock.return_value = 960
            inbox.replay()
            self.assertIn(key, ci.CompletionInbox("activity", ledger).done)
        (path,) = (self.traces / "turns").glob("*.jsonl")
        events = [e for e in map(json.loads, path.read_text().splitlines()) if e["action"] == "ci.run"]
        self.assertEqual([e["reason"] for e in events], ["summary_rate_limited"] * 2 + ["summary_read_failed"] * 3
                         + [None])
        self.assertEqual(events[-1]["meta"]["tests"]["durations"], {CASE: 3.0})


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
