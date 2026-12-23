"""agent-dev findings: pull a job's full stored review findings behind a one-line Feed or activity event."""

import io
import json
from contextlib import redirect_stderr
from unittest import mock

import support
import test_loop_status as loops
from devjobs import dev_jobs as dj, loop_content

HEAD, NEW, MERGE_A, MERGE_B = "a" * 40, "b" * 40, "c" * 40, "d" * 40
ROUND1 = "1. [major] host/x.py:3: round one finding\n   Suggested fix: guard it"
ROUND2 = "1. [minor] host/y.py:9: round two finding"
REPORTS = [{"round": 1, "head": HEAD, "verdict": "changes", "findings": [ROUND1]},
           {"round": 2, "head": NEW, "verdict": "approve", "findings": [ROUND2]},
           {"round": "merge", "head": MERGE_A, "verdict": "approve", "findings": ["1. [minor] a.py:1: merge A"]},
           {"round": "merge", "head": MERGE_B, "verdict": "changes", "findings": ["1. [major] b.py:2: merge B"]}]


class FindingsTest(loops.LoopCliCase):
    def setUp(self):
        super().setUp()
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.overrides = self.enterContext(mock.patch.object(loop_content, "overrides", return_value=(None, None)))
        self.start_first_job()
        self.finish(review_reports=[dict(r) for r in REPORTS], verdict="changes", round=2)
        self.jobs_before = sorted((p.name, p.read_bytes()) for p in dj.JOBS_DIR.glob("*.json"))

    def findings(self, *args):
        return self.cli_call("findings", *args)

    def refused(self, *args):
        with self.assertRaises(SystemExit) as stop:
            self.findings(*args)
        self.assertNotEqual(stop.exception.code, 0)
        return str(stop.exception.code)

    def trace(self):
        return support.agent_actions("dev_job.findings")[-1]

    def tearDown(self):
        # Read only: the job records are as they were.
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in dj.JOBS_DIR.glob("*.json")), self.jobs_before)

    def test_latest_round_and_later_merge_reviews_by_default(self):
        activity = self.activity()
        out = self.findings("first1")
        self.assertNotIn("round one finding", out)
        for text in ("Job first1 · r PR #7 · round 2 · reviewed head bbbbbbb · verdict: approve", ROUND2,
                     "merge review · reviewed head ccccccc", "merge A", "merge B"):
            self.assertIn(text, out)
        trace = self.trace()
        self.assertEqual((trace["outcome"], trace["meta"]), ("ok", {"round": "latest", "reports": 3, "job_id": "first1"}))
        self.assertNotIn("round two", json.dumps(trace))
        self.assertEqual(self.activity(), activity, "no activity event")

    def test_specific_round(self):
        out = self.findings("first1", "--round", "1")
        self.assertIn("round 1 · reviewed head aaaaaaa · verdict: changes", out)
        self.assertIn(ROUND1, out)
        self.assertNotIn("round two", out)
        self.assertEqual(self.trace()["meta"]["round"], "1")

    def test_merge_review_and_head_selection(self):
        out = self.findings("first1", "--round", "merge")
        self.assertIn("merge B", out)
        self.assertNotIn("merge A", out)
        out = self.findings("first1", "--round", "merge", "--head", "cccccc")
        self.assertIn("merge A", out)
        self.assertNotIn("merge B", out)
        message = self.refused("first1", "--round", "merge", "--head", "eeee")
        self.assertIn("Reviewed heads: ccccccc, ddddddd", message)
        self.assertIn("--round", self.refused("first1", "--head", "cccc"))

    def test_repo_pr_picks_latest_job_with_reviews(self):
        self.assertIn("round two finding", self.findings("--repo", "r", "--pr", "7"))
        review = dict(self.first, id="revw01", loop_id="revw01", review_only=True, created="2026-01-03T00:00:00Z",
                      finished="2026-01-03T01:00:00Z", continues={"pr": 7},
                      review_reports=[{"round": 1, "head": MERGE_B, "verdict": "changes", "findings": ["late"]}])
        dj.save_job(review)
        self.jobs_before = sorted((p.name, p.read_bytes()) for p in dj.JOBS_DIR.glob("*.json"))
        out = self.findings("--repo", "r", "--pr", "7")
        self.assertIn("Job revw01", out)
        self.assertIn("late", out)
        self.assertIn("Job first1", self.findings("first1"))
        dj.save_job(dict(self.first, id="sync01", loop_id="first1", sync=True, review_reports=[],
                         finished="2026-01-04T00:00:00Z"))
        self.jobs_before = sorted((p.name, p.read_bytes()) for p in dj.JOBS_DIR.glob("*.json"))
        self.assertIn("job sync01 has no stored review yet", self.refused("sync01"))
        self.assertIn("No matching loop".lower(), self.refused("--repo", "r", "--pr", "8").lower())

    def test_missing_job_and_round(self):
        self.assertIn("no matching loop", self.refused("zzzzzz"))
        self.assertEqual((self.trace()["outcome"], self.trace()["reason"]), ("refused", "no_job"))
        message = self.refused("first1", "--round", "4")
        self.assertIn("no review round 4. Rounds: 1, 2, merge.", message)
        self.assertNotIn("Traceback", message + self.errors.getvalue())
        self.assertEqual((self.trace()["reason"], self.trace()["meta"]["job_id"]), ("no_round", "first1"))

    def test_legacy_digest_job(self):
        self.first.pop("review_reports")
        self.finish(review_history=[{"round": 1, "findings": ["old"]}, {"round": 2, "findings": ["older digest"]}])
        self.first.pop("review_reports")
        dj.save_job(self.first)
        self.jobs_before = sorted((p.name, p.read_bytes()) for p in dj.JOBS_DIR.glob("*.json"))
        out = self.findings("first1")
        self.assertIn("round 2 · legacy digest · job verdict: approve", out)
        self.assertIn("older digest", out)
        self.assertIn("only its last digest", self.refused("first1", "--round", "1"))

    def test_owner_overrides_follow_the_findings(self):
        record = {"id": "a1b2c3d4", "note": "", "sig": "x",
                  "findings": [{"decision": "followup", "finding": "round two finding"}]}
        self.overrides.return_value = (record, None)
        out = self.findings("first1")
        self.overrides.assert_called_once_with("r", 7, trace_id=loops.TRACE)
        self.assertTrue(out.endswith("Owner decisions (owner overrides a1b2c3d4 on PR #7, not reviewer findings):\n"
                                     "- followup: round two finding\n"))
        data = json.loads(self.findings("first1", "--json"))
        self.assertEqual(data["overrides"], {"id": "a1b2c3d4", "note": "", "findings": record["findings"]})
        self.overrides.return_value = (None, "root unavailable")
        self.assertIn("Owner decisions on PR #7: not readable (root unavailable).", self.findings("first1"))

    def test_json_prints_raw_reports(self):
        data = json.loads(self.findings("first1", "--round", "1", "--json"))
        self.assertEqual((data["job"], data["repo"], data["pr"], data["legacy"]), ("first1", "r", 7, False))
        self.assertEqual(data["reports"], [REPORTS[0]])
        self.assertIsNone(data["overrides"])

    def test_structured_findings_keep_every_field(self):
        finding = {"severity": "major", "file": "host/z.py", "line": 12, "summary": "breaks",
                   "failure_scenario": "input X\nthen Y", "odd_key": {"n": 1}}
        self.first["review_reports"].append({"round": 3, "head": HEAD, "verdict": "changes", "findings": [finding],
                                             "set_aside": ["Set aside by owner override", "- c.py: aside"],
                                             "extra": "kept"})
        dj.save_job(self.first)
        self.jobs_before = sorted((p.name, p.read_bytes()) for p in dj.JOBS_DIR.glob("*.json"))
        out = self.findings("first1", "--round", "3")
        for text in ("1. [major] host/z.py:12: breaks", "   failure_scenario: input X\n      then Y",
                     '   odd_key: {"n": 1}', "- c.py: aside", "extra: kept"):
            self.assertIn(text, out)
