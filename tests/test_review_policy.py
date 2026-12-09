"""Offline calibration and decision coverage for structured dev-job reviews."""

import json
import unittest

import support
from devjobs.dev_job_pr import format_findings, parse_review
from devjobs.review_policy import POLICY_PATH, ReviewPolicy

POLICY = ReviewPolicy((support.ROOT / POLICY_PATH).read_text())
CASES = json.loads((support.ROOT / "scripts/llm-eval/review_cases.json").read_text())


class ReviewPolicyTest(unittest.TestCase):
    def test_calibration(self):
        self.assertTrue(20 <= len(CASES) <= 40)
        self.assertEqual(len(CASES), len({case["id"] for case in CASES}))
        self.assertEqual({case["expected"] for case in CASES}, {"followup", "minor", "major", "blocker"})
        for case in CASES:
            with self.subTest(pr=case["pr"], finding=case["id"]):
                facts = case["facts"]
                self.assertEqual(POLICY.grade(facts, case.get("task", "")), case["expected"])
                self.assertIn(facts["rule"], POLICY.select([facts["file"]]) | {"none"})

    def test_selects_multiple_areas_and_keeps_global_rules(self):
        global_rules = {"R-LEGACY-1", "R-STRICT-1", "R-TEST-1"}
        self.assertEqual(POLICY.select([]), global_rules)
        self.assertEqual(POLICY.select(["README.md", "host/bin/activity.bak", "host/lib/prompts/folder/review-fix.md"]),
                         global_rules)
        self.assertEqual(POLICY.select(["host/bin/activity/nested"]), global_rules)
        selected = POLICY.select(["host/lib/chat/bridge.py", "host/lib/devjobs/ci_results.py"])
        self.assertEqual(selected, global_rules | {"R-API-1", "R-CHAT-1", "R-DEV-1", "R-OBS-1"})
        self.assertEqual(POLICY.select(["host/lib/prompts/review-fix.md"]), global_rules | {"R-DEV-1"})
        self.assertEqual(POLICY.select(["host/lib/tracing/nested/reader.py"]), global_rules | {"R-OBS-1"})
        prompt = POLICY.prompt(POLICY.select(["host/lib/chat/bridge.py"]), "")
        self.assertIn("R-STRICT-1", prompt)
        self.assertIn("R-CHAT-1", prompt)
        self.assertNotIn("R-DEV-1", prompt)
        self.assertNotIn("R-OBS-1", prompt)

    def test_external_api_rule_applies_only_to_configured_paths(self):
        for path in ("host/lib/chat/telegram_api.py", "host/bin/ra-app", "terraform/envs/prod/main.tf",
                     "terraform/modules/deployer/deploy.sh", "host/rootlib/ra_common/approval.py",
                     "docs/architecture/chat-channels.md"):
            with self.subTest(path=path):
                self.assertIn("R-API-1", POLICY.prompt(POLICY.select([path]), ""))
        for path in ("README.md", "docs/setup/routing.md", "host/lib/devjobs/review_policy.py"):
            with self.subTest(path=path):
                self.assertNotIn("R-API-1", POLICY.prompt(POLICY.select([path]), ""))

    def test_strict_brief_and_special_cases(self):
        facts = {"effect": "data", "trigger": "rare", "rule": "none", "trigger_reason": "A restart interrupts it."}
        self.assertEqual(POLICY.grade(facts, "Mention Review: strict rare cases in the docs."), "followup")
        self.assertEqual(POLICY.grade(facts, "Task text\nReview: strict rare cases"), "major")
        self.assertEqual(POLICY.grade({**facts, "policy_case": "money_or_owner_data"}, ""), "major")
        self.assertEqual(POLICY.grade({**facts, "policy_case": "owner_data_loss"}, ""), "blocker")
        self.assertEqual(POLICY.grade({**facts, "effect": "functional", "policy_case": "wrong_chat"}, ""), "major")
        self.assertEqual(POLICY.grade({**facts, "effect": "docs", "policy_case": "broken_deploy"}, ""), "blocker")
        self.assertEqual(POLICY.grade({**facts, "effect": "functional", "policy_case": "merge_conflict"}, ""), "blocker")
        self.assertEqual(POLICY.grade({**facts, "effect": "observability", "policy_case": "required_record"}, ""),
                         "followup")

    def test_recomputes_verdict_and_keeps_legacy_severity(self):
        findings = [
            {"effect": "observability", "trigger": "normal", "rule": "R-OBS-1", "severity": "blocker",
             "file": "host/lib/tracing/tracing.py", "issue": "Trace field missing."},
            {"file": "other.py", "issue": "Legacy bug.", "severity": "minor"},
        ]
        result = parse_review("```json\n" + json.dumps({"verdict": "changes", "findings": findings}) + "\n```")
        notes = []
        POLICY.apply(result, POLICY.select(["host/lib/tracing/tracing.py"]), "", notes.append)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual([finding["severity"] for finding in result["findings"]], ["minor", "minor"])
        self.assertEqual([finding["model_severity"] for finding in result["findings"]], ["blocker", "minor"])
        self.assertIn("model blocker, policy minor", notes[0])
        self.assertIn("[minor · R-OBS-1]", format_findings(result))

    def test_invalid_facts_do_not_approve_and_rule_cannot_override_effect(self):
        findings = [
            {"effect": "security", "trigger": "normal", "rule": "R-DEV-1", "severity": "followup"},
            {"effect": "functional", "trigger": "rare", "rule": "none", "severity": "minor"},
        ]
        result = {"verdict": "approve", "findings": findings}
        POLICY.apply(result, POLICY.select(["README.md"]), "", lambda _: None)
        self.assertEqual(result["verdict"], "changes")
        self.assertEqual([finding["severity"] for finding in findings], ["blocker", "major"])
        self.assertEqual(findings[0]["rule"], "none")
